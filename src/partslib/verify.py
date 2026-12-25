"""Check a part against its datasheet automatically, and release it if every check passes.

Claude only *extracts*: what the datasheet states about this part, each with a page and a quote.
partslib then *compares*, deterministically, against the part file, the symbol's pins and the
footprint's pad geometry. A fact the datasheet does not state is "unknown", which never passes,
so a part is released only when every check has positive evidence. The evidence is committed with
the release in verification/<IPN>.yaml, and the part records `checked_by`, so it stays clear which
parts a tool checked rather than a person.
"""

from dataclasses import asdict, dataclass, field
from datetime import date
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request

import yaml

from partslib import edit, kicadgen, sexpr
from partslib.check import Assets, check_records
from partslib.library import Category, load_categories, part_paths

MODEL = "claude-haiku-5-5"  # the cheapest; the user chose it as the default on 2026-11-15
MODELS = ("claude-haiku-5-5", "claude-opus-5-5")
# Models the API can reroute to another model when they decline; Haiku 5.5 has no fallback.
FALLBACK_MODELS = {"claude-opus-5-5"}
PAD_TOLERANCE_MM = 0.25  # pad size and pad-to-pad spacing: manufacturer and IPC patterns differ a little
PITCH_TOLERANCE_MM = 0.02  # pitch must match: a wrong pitch means a wrong package
MAX_PDF_BYTES = 24 * 1024 * 1024  # base64 grows it by a third; the request limit is 32 MB
READERS = ("api", "claude-code")  # who extracts: the Claude API, or Claude Code on the user's subscription
CLAUDE_CODE_TIMEOUT_S = 15 * 60  # a long datasheet is read 20 pages at a time

SYSTEM = (
    "You read electronic component datasheets and report exactly what they state about one part. "
    "Report only what the datasheet itself states. If it does not state something, mark it as not "
    "stated rather than inferring it from typical values, the part number or other parts. Give the "
    "page number and a short verbatim quote for everything you report."
)

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["covers_part", "covers_part_page", "covers_part_quote", "values", "pins", "land_pattern", "package"],
    "properties": {
        "covers_part": {"type": "boolean", "description": "Does this datasheet cover the exact manufacturer part number asked about?"},
        "covers_part_page": {"type": "integer"},
        "covers_part_quote": {"type": "string"},
        "values": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["param", "stated", "value", "page", "quote"],
                "properties": {
                    "param": {"type": "string"},
                    "stated": {"type": "boolean"},
                    "value": {"type": "string", "description": "The value with its unit, as the datasheet gives it for this part"},
                    "page": {"type": "integer"},
                    "quote": {"type": "string"},
                },
            },
        },
        "pins": {
            "type": "object",
            "additionalProperties": False,
            "required": ["stated", "page", "pins"],
            "properties": {
                "stated": {"type": "boolean"},
                "page": {"type": "integer"},
                "pins": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["number", "name"],
                        "properties": {"number": {"type": "string"}, "name": {"type": "string"}},
                    },
                },
            },
        },
        "land_pattern": {
            "type": "object",
            "additionalProperties": False,
            "required": ["stated", "page", "pads", "spacing_stated", "center_spacing_mm", "gap_stated", "gap_mm", "pitch_stated", "pitch_mm", "notes"],
            "properties": {
                "stated": {"type": "boolean", "description": "Does the datasheet give a recommended land pattern (PCB pads) for this package?"},
                "page": {"type": "integer"},
                "pads": {
                    "type": "array",
                    "description": "Each distinct pad size in the recommended land pattern, in millimetres",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["count", "width_mm", "length_mm"],
                        "properties": {"count": {"type": "integer"}, "width_mm": {"type": "number"}, "length_mm": {"type": "number"}},
                    },
                },
                "spacing_stated": {"type": "boolean"},
                "center_spacing_mm": {"type": "number", "description": "For two-pad parts: distance between the two pad centres"},
                "gap_stated": {"type": "boolean"},
                "gap_mm": {"type": "number", "description": "For two-pad parts: edge-to-edge gap between the two pads, as the datasheet gives it"},
                "pitch_stated": {"type": "boolean"},
                "pitch_mm": {"type": "number", "description": "For multi-pin parts: centre-to-centre distance between adjacent pins"},
                "notes": {"type": "string"},
            },
        },
        "package": {
            "type": "object",
            "additionalProperties": False,
            "description": "The package's own mechanical dimensions, from its outline drawing, in millimetres. "
                           "Where only a nominal is given, use it as both min and max.",
            "required": ["stated", "page", "quote", "terminal_count", "lead_span_min_mm", "lead_span_max_mm",
                         "lead_span_2_stated", "lead_span_2_min_mm", "lead_span_2_max_mm",
                         "terminal_length_min_mm", "terminal_length_max_mm", "terminal_width_min_mm", "terminal_width_max_mm",
                         "pitch_stated", "pitch_mm"],
            "properties": {
                "stated": {"type": "boolean", "description": "Does the datasheet give this package's outline dimensions?"},
                "page": {"type": "integer"},
                "quote": {"type": "string"},
                "terminal_count": {"type": "integer", "description": "Terminals or leads on the package edges, not counting an exposed pad"},
                "lead_span_min_mm": {"type": "number", "description": "Tip-to-tip span across two opposite rows of terminals: a chip's length L, a gull-wing package's overall width E including leads"},
                "lead_span_max_mm": {"type": "number"},
                "lead_span_2_stated": {"type": "boolean", "description": "Four-sided packages only: is the span across the other pair of rows different and given?"},
                "lead_span_2_min_mm": {"type": "number"},
                "lead_span_2_max_mm": {"type": "number"},
                "terminal_length_min_mm": {"type": "number", "description": "Length of each terminal's solderable contact, measured inward from its tip: a chip's band width, a gull-wing lead's foot length L"},
                "terminal_length_max_mm": {"type": "number"},
                "terminal_width_min_mm": {"type": "number", "description": "Width of each terminal across the row: a chip's body width W, a lead's width b"},
                "terminal_width_max_mm": {"type": "number"},
                "pitch_stated": {"type": "boolean"},
                "pitch_mm": {"type": "number", "description": "Multi-terminal packages: centre-to-centre distance between adjacent terminals in a row"},
            },
        },
    },
}


class VerifyError(Exception):
    pass


@dataclass
class Check:
    name: str
    outcome: str  # pass | fail | unknown
    detail: str
    page: int | None = None
    quote: str = ""
    counts: bool = True  # False: an alternative test that was not needed, shown and recorded but not deciding


@dataclass
class Result:
    ipn: str
    checks: list[Check] = field(default_factory=list)
    model: str = ""
    datasheet: str = ""
    datasheet_sha256: str = ""
    released: str | None = None  # commit, if it was released

    @property
    def passed(self) -> bool:
        deciding = [c for c in self.checks if c.counts]
        return bool(deciding) and all(c.outcome == "pass" for c in deciding)


# --- Datasheet download ---------------------------------------------------------------------------

def datasheet_path(root: Path, url: str) -> Path:
    return root / "build/datasheets" / f"{hashlib.sha256(url.encode()).hexdigest()[:24]}.pdf"


def fetch_datasheet(root: Path, url: str) -> bytes:
    """Download a datasheet PDF, following LCSC's viewer page to the file itself. Cached by URL."""
    cache = datasheet_path(root, url)
    if cache.is_file():
        return cache.read_bytes()
    data = _get(url)
    if not data.startswith(b"%PDF"):
        link = re.search(rb'https://datasheet\.lcsc\.com/datasheet/pdf/[0-9a-f]+\.pdf(?:\?productCode=C\d+)?', data)
        if link is None:
            raise VerifyError(f"the datasheet link gives a web page, not a PDF: {url}")
        data = _get(link.group(0).decode())
        if not data.startswith(b"%PDF"):
            raise VerifyError(f"the datasheet link does not lead to a PDF: {url}")
    if len(data) > MAX_PDF_BYTES:
        raise VerifyError(f"the datasheet is {len(data) // 1_000_000} MB, over the {MAX_PDF_BYTES // 1_000_000} MB that fits in one request")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(data)
    return data


def _get(url: str) -> bytes:
    if not url.startswith(("https://", "http://")):
        raise VerifyError(f"not a web link: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (partslib datasheet check)"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - http(s) checked above
            return response.read()
    except (urllib.error.URLError, TimeoutError) as error:
        raise VerifyError(f"could not download the datasheet: {error}") from None


# --- What the library says ------------------------------------------------------------------------

@dataclass
class Pad:
    number: str
    x: float
    y: float
    width: float
    length: float  # sorted: width <= length, so rotation does not matter
    size_x: float = 0.0  # the pad's extent along the footprint's x and y axes, after its rotation
    size_y: float = 0.0


def footprint_pads(footprint_text: str) -> list[Pad]:
    pads = []
    for node in sexpr.children(sexpr.parse(footprint_text), "pad"):
        number = node[1] if len(node) > 1 and isinstance(node[1], str) else ""
        at, size = sexpr.child(node, "at"), sexpr.child(node, "size")
        if not number or at is None or size is None:
            continue
        a, b = float(size[1]), float(size[2])
        angle = float(at[3]) % 180 if len(at) > 3 else 0.0
        sx, sy = (b, a) if angle == 90 else (a, b)
        pads.append(Pad(number, float(at[1]), float(at[2]), min(a, b), max(a, b), sx, sy))
    return pads


def _question(record, category: Category, pin_count: int) -> str:
    mpn = record.mpns[0]
    lines = [
        f"Part: {mpn.get('manufacturer', '')} {mpn.get('mpn', '')}",
        f"Category: {category.name}. Package: {record.raw.get('params', {}).get('package', 'not given')}.",
        "",
        "Report what this datasheet states for exactly this part number:",
        "1. Whether the datasheet covers this exact part number (decode the part-numbering scheme if it is a series datasheet).",
        "2. These values, one entry each, using these names for `param`:",
    ]
    for name, param in category.params.items():
        if name in record.raw.get("params", {}):
            hint = {"quantity": f"a value in {param.unit}", "choice": f"one of {', '.join(param.choices)}"}.get(param.kind, "text")
            lines.append(f"   - {name} ({hint})")
    if pin_count > 2:
        lines.append(f"3. The pin table: every pin number and name for this package ({pin_count} pins expected).")
    else:
        lines.append("3. Pins: report stated=false; a two-terminal part has no pin table to check.")
    lines.append(
        "4. The recommended land pattern (PCB pad layout) for this package, if the datasheet gives one: "
        "each distinct pad size in mm, and for two pads the centre-to-centre spacing or the edge-to-edge gap between them, "
        "whichever the datasheet states, or for more pins the pin pitch."
    )
    lines.append(
        "5. The package's own outline dimensions, from its mechanical drawing, each as a min and max "
        "(a nominal alone is both): the terminal count on its edges, the tip-to-tip lead span, each terminal's "
        "contact length measured in from its tip and its width across the row, and for more than two terminals the pitch."
    )
    return "\n".join(lines)


def extract(client, pdf: bytes, question: str, model: str = MODEL) -> tuple[dict, str]:
    """Ask Claude what the datasheet states. Returns the facts and the model that answered."""
    import anthropic

    try:
        # On a policy decline the API reroutes to a fallback model inside the same call.
        fallback = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"} if model in FALLBACK_MODELS else {}
        with client.beta.messages.stream(
            model=model,
            max_tokens=16000,
            **fallback,
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEM,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf",
                                   "data": base64.standard_b64encode(pdf).decode("ascii")},
                        # Several parts often share a datasheet; checking them in a row reuses it.
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": question},
                ],
            }],
        ) as stream:
            message = stream.get_final_message()
    except anthropic.AuthenticationError:
        raise VerifyError("the Claude API rejected the credentials: run `ant auth login` or set ANTHROPIC_API_KEY") from None
    except anthropic.PermissionDeniedError as error:
        raise VerifyError(f"these credentials cannot use {model}: {error.message}") from None
    except anthropic.BadRequestError as error:
        raise VerifyError(f"the Claude API refused the request: {error.message}") from None
    except anthropic.RateLimitError:
        raise VerifyError("the Claude API is rate limiting; try again in a minute") from None
    except anthropic.APIStatusError as error:
        raise VerifyError(f"the Claude API failed ({error.status_code}); try again later") from None
    except anthropic.APIConnectionError:
        raise VerifyError("could not reach the Claude API; check the network") from None
    if message.stop_reason == "refusal":
        raise VerifyError("Claude declined to read this datasheet")
    if message.stop_reason == "max_tokens":
        raise VerifyError("the answer was cut off; the datasheet may be too large to check in one go")
    text = next((block.text for block in message.content if block.type == "text"), None)
    if text is None:
        raise VerifyError("Claude returned no answer")
    try:
        return json.loads(text), message.model
    except ValueError:
        raise VerifyError("Claude's answer was not valid JSON") from None


_run_claude_code = subprocess.run  # tests replace this, never a real run


def _claude_executable() -> str:
    found = shutil.which("claude") or next(
        (str(p) for p in (Path.home() / ".local/bin/claude", Path.home() / ".claude/local/claude") if p.is_file()), None)
    if found is None:
        raise VerifyError("Claude Code is not installed: the `claude` command was not found")
    return found


def extract_with_claude_code(pdf_path: Path, question: str, model: str = MODEL) -> tuple[dict, str]:
    """Have Claude Code read the datasheet headless, on the user's own Claude login rather than the API.
    It gets only the Read tool, confined to the datasheet's folder, and must answer in SCHEMA; the answer
    is still validated here as strictly as a --facts file. Returns the facts and who read them."""
    pdf_path = pdf_path.resolve()  # Claude Code runs in a temporary folder
    prompt = (
        f"{question}\n\nThe datasheet is the PDF at {pdf_path}. Read it with the Read tool, using the pages "
        "parameter for long PDFs, and look at every page that could hold these facts before answering. "
        "Answer only from this datasheet. In each `value` put only the value and its unit as the datasheet "
        "prints them, such as 2.2µF, ±10%, 16V or X5R; any decoding or explanation belongs in the quote."
    )
    command = [
        _claude_executable(), "-p", prompt, "--model", model, "--tools", "Read", "--allowedTools", "Read",
        "--add-dir", str(pdf_path.parent), "--append-system-prompt", SYSTEM, "--no-session-persistence",
        "--strict-mcp-config", "--output-format", "json", "--json-schema", json.dumps(SCHEMA),
    ]
    # With an API key in its environment Claude Code would bill the API; the point is the subscription.
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    with tempfile.TemporaryDirectory(prefix="partslib-verify-") as cwd:  # outside any repository and its CLAUDE.md
        try:
            done = _run_claude_code(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=CLAUDE_CODE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise VerifyError(f"Claude Code took longer than {CLAUDE_CODE_TIMEOUT_S // 60} minutes") from None
        except OSError as error:
            raise VerifyError(f"could not start Claude Code: {error.strerror}") from None
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        detail = (done.stderr or done.stdout).strip().splitlines()[-1:] or ["no output"]
        raise VerifyError(f"Claude Code failed: {detail[0]}") from None
    if not isinstance(answer, dict) or answer.get("is_error") or done.returncode != 0:
        message = answer.get("result") if isinstance(answer, dict) else None
        raise VerifyError(f"Claude Code failed: {message or 'exit status ' + str(done.returncode)}")
    facts = answer.get("structured_output")
    if facts is None:
        raise VerifyError("Claude Code returned no facts")
    validate_facts(facts)
    usage = answer.get("modelUsage")
    used = max(usage, key=lambda m: (usage[m] or {}).get("outputTokens", 0)) if isinstance(usage, dict) and usage else model
    return facts, f"claude-code ({used})"


# --- Facts read by someone else ------------------------------------------------------------------

def validate_facts(facts, schema: dict = SCHEMA, where: str = "facts") -> None:
    """Check facts written outside the API (by Claude Code) against SCHEMA, as strictly as structured
    outputs would. Raises VerifyError naming the first problem, so a bad file is refused, never partly used."""
    kind = schema["type"]
    types = {"object": dict, "array": list, "string": str, "boolean": bool}
    if kind in types:
        ok = isinstance(facts, types[kind])
    elif kind == "integer":
        ok = isinstance(facts, int) and not isinstance(facts, bool)
    else:  # number
        ok = isinstance(facts, (int, float)) and not isinstance(facts, bool) and math.isfinite(facts)
    if not ok:
        raise VerifyError(f"{where} should be {'an' if kind[0] in 'aeiou' else 'a'} {kind}, not {facts!r}")
    if kind == "object":
        properties = schema["properties"]
        for key in schema.get("required", []):
            if key not in facts:
                raise VerifyError(f"{where} is missing {key!r}")
        for key, value in facts.items():
            if key not in properties:
                raise VerifyError(f"{where} has an unexpected {key!r}")
            validate_facts(value, properties[key], f"{where}.{key}")
    elif kind == "array":
        for i, item in enumerate(facts):
            validate_facts(item, schema["items"], f"{where}[{i}]")


def load_facts(path: Path) -> dict:
    try:
        facts = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise VerifyError(f"cannot read {path}: {error.strerror}") from None
    except ValueError as error:
        raise VerifyError(f"{path} is not valid JSON: {error}") from None
    validate_facts(facts)
    return facts


# --- Comparing ------------------------------------------------------------------------------------

def _clean(value: str) -> str:
    value = value.replace("±", "").replace("+/-", "").strip()
    return re.sub(r"^DC\s*", "", value, flags=re.IGNORECASE)  # rated voltages are often written "DC 100V"


def _loose(text: str) -> str:
    """A pattern for `text` that also matches it with hyphens or spaces added or left out between its
    parts, so SOT-23-5 matches SOT23-5. Two numbers stay apart: SOT-23-5 never matches SOT-235."""
    tokens = re.findall(r"[A-Z]+|[0-9]+(?:\.[0-9]+)?|[^A-Z0-9\s_-]", text.upper())
    pattern = ""
    for i, token in enumerate(tokens):
        if i:
            both_numbers = token[0].isdigit() and tokens[i - 1][0].isdigit()
            pattern += r"[\s_-]+" if both_numbers else r"[\s_-]?"
        pattern += re.escape(token)
    return pattern


def pad_gap(a: Pad, b: Pad) -> float:
    """Edge-to-edge gap between two pads along the line joining their centres."""
    distance = math.dist((a.x, a.y), (b.x, b.y))
    ux, uy = abs(b.x - a.x) / distance, abs(b.y - a.y) / distance
    return distance - (ux * a.size_x + uy * a.size_y) / 2 - (ux * b.size_x + uy * b.size_y) / 2


def compare_values(record, category: Category, facts: dict) -> list[Check]:
    stated = {v.get("param"): v for v in facts.get("values", []) if isinstance(v, dict)}
    checks = []
    for name, param in category.params.items():
        if name not in record.normalised:
            continue
        ours = record.normalised[name]
        fact = stated.get(name)
        if not fact or not fact.get("stated"):
            checks.append(Check(f"value {name}", "unknown", "the datasheet does not state it"))
            continue
        page, quote, theirs_text = fact.get("page"), fact.get("quote", ""), str(fact.get("value", ""))
        try:
            if param.kind == "text":
                theirs = theirs_text.strip().upper()
                same = str(ours) == theirs or re.search(rf"(?<![0-9A-Z]){_loose(str(ours))}(?![0-9A-Z])", theirs) is not None
            elif param.kind == "choice":
                theirs = param.normalise(re.sub(r"[\s-]+", "_", theirs_text.strip()))
                same = theirs == ours
            else:
                theirs = param.normalise(_clean(theirs_text))
                same = theirs == ours
        except ValueError:
            checks.append(Check(f"value {name}", "unknown", f"cannot read the datasheet's {theirs_text!r}", page, quote))
            continue
        shown = record.raw.get("params", {}).get(name)
        if same:
            checks.append(Check(f"value {name}", "pass", f"{shown} matches {theirs_text!r}", page, quote))
        else:
            checks.append(Check(f"value {name}", "fail", f"part says {shown}, datasheet says {theirs_text!r}", page, quote))
    return checks


def compare_pins(pins: set[str], facts: dict) -> Check | None:
    if len(pins) <= 2:
        return None  # two-terminal parts: nothing to get wrong that the footprint check misses
    table = facts.get("pins") or {}
    if not table.get("stated"):
        return Check("pins", "unknown", "the datasheet has no pin table for this package")
    theirs = {str(p.get("number", "")).strip() for p in table.get("pins", []) if str(p.get("number", "")).strip()}
    page = table.get("page")
    if theirs == pins:
        return Check("pins", "pass", f"all {len(pins)} pin numbers match", page)
    missing, extra = sorted(pins - theirs), sorted(theirs - pins)
    return Check("pins", "fail", f"symbol pins not in the datasheet: {missing or 'none'}; datasheet pins not in the symbol: {extra or 'none'}", page)


def compare_footprint(pads: list[Pad], facts: dict) -> list[Check]:
    land = facts.get("land_pattern") or {}
    if not land.get("stated"):
        return [Check("footprint", "unknown", "the datasheet gives no recommended land pattern")]
    page, checks = land.get("page"), []
    sizes = [(min(float(p["width_mm"]), float(p["length_mm"])), max(float(p["width_mm"]), float(p["length_mm"])), int(p.get("count", 1)))
             for p in land.get("pads", []) if isinstance(p, dict)]
    if not sizes:
        return [Check("footprint", "unknown", "the land pattern gives no pad sizes", page)]
    if any(w <= 0 or count <= 0 for w, _l, count in sizes):
        return [Check("footprint", "unknown", "the land pattern was read with a zero pad size or count", page)]
    numbered = len({p.number for p in pads})
    expected = sum(count for _w, _l, count in sizes)
    if expected not in (len(pads), numbered):
        checks.append(Check("footprint pad count", "fail", f"footprint has {len(pads)} pads, datasheet {expected}", page))
    else:
        checks.append(Check("footprint pad count", "pass", f"{expected} pads", page))
    for width, length, count in sizes:
        near = [p for p in pads if abs(p.width - width) <= PAD_TOLERANCE_MM and abs(p.length - length) <= PAD_TOLERANCE_MM]
        if len(near) >= count:
            checks.append(Check("footprint pad size", "pass", f"{count} × {width}×{length} mm within {PAD_TOLERANCE_MM} mm", page))
        else:
            ours = sorted({(round(p.width, 3), round(p.length, 3)) for p in pads})
            checks.append(Check("footprint pad size", "fail", f"datasheet {count} × {width}×{length} mm; footprint pads {ours}", page))
    if len(pads) == 2:
        if land.get("spacing_stated"):
            ours = math.dist((pads[0].x, pads[0].y), (pads[1].x, pads[1].y))
            theirs = float(land.get("center_spacing_mm", 0))
            if theirs <= 0:
                checks.append(Check("footprint pad spacing", "unknown", "the spacing was read as zero", page))
                return checks
            outcome = "pass" if abs(ours - theirs) <= PAD_TOLERANCE_MM else "fail"
            checks.append(Check("footprint pad spacing", outcome, f"footprint {ours:.3f} mm, datasheet {theirs} mm", page))
        elif land.get("gap_stated"):
            ours = pad_gap(pads[0], pads[1])
            theirs = float(land.get("gap_mm", 0))
            if theirs <= 0:
                checks.append(Check("footprint pad gap", "unknown", "the gap was read as zero", page))
                return checks
            outcome = "pass" if abs(ours - theirs) <= PAD_TOLERANCE_MM else "fail"
            checks.append(Check("footprint pad gap", outcome, f"footprint {ours:.3f} mm, datasheet {theirs} mm", page))
        else:
            checks.append(Check("footprint pad spacing", "unknown", "the datasheet gives neither the pad spacing nor the gap", page))
    elif land.get("pitch_stated"):
        distances = [math.dist((a.x, a.y), (b.x, b.y)) for i, a in enumerate(pads) for b in pads[i + 1:]]
        ours = min(d for d in distances if d > 0.01)
        theirs = float(land.get("pitch_mm", 0))
        if theirs <= 0:
            checks.append(Check("footprint pitch", "unknown", "the pitch was read as zero", page))
            return checks
        outcome = "pass" if abs(ours - theirs) <= PITCH_TOLERANCE_MM else "fail"
        checks.append(Check("footprint pitch", outcome, f"footprint {ours:.3f} mm, datasheet {theirs} mm", page))
    else:
        checks.append(Check("footprint pitch", "unknown", "the datasheet does not give the pin pitch", page))
    return checks


FIT_EPSILON_MM = 0.01  # rounding in datasheets and footprints


@dataclass
class RowPad:
    pad: Pad
    axis: str  # "x" or "y": the direction from the package centre out through this pad's row
    centre: float  # distance of the pad's centre from the package centre along that axis
    half_along: float  # half the pad's extent along the axis
    across: float  # the pad's full extent across the row


def _rows(pads: list[Pad]) -> tuple[list[RowPad], list[Pad]]:
    """Sort pads into rows on the package edges, and pads that cross the centre (exposed pads)."""
    cx = (min(p.x for p in pads) + max(p.x for p in pads)) / 2
    cy = (min(p.y for p in pads) + max(p.y for p in pads)) / 2
    rows, central = [], []
    for pad in pads:
        dx, dy = pad.x - cx, pad.y - cy
        if abs(dx) >= abs(dy):
            row = RowPad(pad, "x", abs(dx), pad.size_x / 2, pad.size_y)
        else:
            row = RowPad(pad, "y", abs(dy), pad.size_y / 2, pad.size_x)
        (central.append(pad) if row.centre - row.half_along <= 0 else rows.append(row))
    return rows, central


def compare_package_fit(pads: list[Pad], facts: dict) -> list[Check]:
    """Do the package's terminals land on the footprint's pads at its worst-case tolerances?"""
    pkg = facts.get("package") or {}
    if not pkg.get("stated"):
        return [Check("package fit", "unknown", "the datasheet gives no package dimensions")]
    page, quote = pkg.get("page"), pkg.get("quote", "")

    def span(prefix):
        return float(pkg.get(f"{prefix}_min_mm", 0)), float(pkg.get(f"{prefix}_max_mm", 0))

    spans = {"lead span": span("lead_span"), "terminal length": span("terminal_length"), "terminal width": span("terminal_width")}
    if pkg.get("lead_span_2_stated"):
        spans["second lead span"] = span("lead_span_2")
    for name, (low, high) in spans.items():
        if low <= 0 or high <= 0 or low > high:
            return [Check("package fit", "unknown", f"the {name} was read as {low}–{high} mm, which cannot be used", page, quote)]
    if not pads:
        return [Check("package fit", "unknown", "the footprint has no pads")]
    rows, central = _rows(pads)
    if not rows:
        return [Check("package fit", "unknown", "the footprint's pads are not in rows on the package edges", page, quote)]
    near_edge = {axis: max((r.centre for r in rows if r.axis == axis), default=0) for axis in ("x", "y")}
    if any(r.centre < near_edge[r.axis] * 0.8 for r in rows):
        return [Check("package fit", "unknown", "some pads are neither on a package edge nor across its centre, so the fit cannot be checked", page, quote)]

    span_for = {axis: spans["lead span"] for axis in ("x", "y")}
    if "second lead span" in spans and near_edge["x"] and near_edge["y"]:
        wide, narrow = sorted((spans["lead span"], spans["second lead span"]), key=lambda s: s[1], reverse=True)
        outer = "x" if near_edge["x"] >= near_edge["y"] else "y"
        span_for = {outer: wide, ("y" if outer == "x" else "x"): narrow}
    (t_min, _t_max), (w_min, _w_max) = spans["terminal length"], spans["terminal width"]
    note = f"; pads {', '.join(sorted({p.number for p in central}))} cross the centre and are not part of the fit" if central else ""
    checks = []

    count, numbered = int(pkg.get("terminal_count", 0)), len({r.pad.number for r in rows})
    if count <= 0:
        checks.append(Check("package fit terminal count", "unknown", "the terminal count was read as zero", page, quote))
    elif count in (len(rows), numbered):
        checks.append(Check("package fit terminal count", "pass", f"{count} terminals on {numbered} edge pads", page, quote))
    else:
        checks.append(Check("package fit terminal count", "fail", f"datasheet {count} terminals, footprint {len(rows)} edge pads", page, quote))

    # The tip: at the largest span no terminal reaches past its pad's outer edge.
    tip = min(rows, key=lambda r: r.centre + r.half_along - span_for[r.axis][1] / 2)
    margin = tip.centre + tip.half_along - span_for[tip.axis][1] / 2
    checks.append(Check("package fit terminal tips", "pass" if margin >= -FIT_EPSILON_MM else "fail",
                        f"pad {tip.pad.number} outer edge {tip.centre + tip.half_along:.3f} mm from centre, terminal tip at most "
                        f"{span_for[tip.axis][1] / 2:.3f} mm{note}", page, quote))
    # The inner end: the shortest terminal at the smallest span still lies wholly on its pad.
    heel = max(rows, key=lambda r: (r.centre - r.half_along) - (span_for[r.axis][0] / 2 - t_min))
    inner = span_for[heel.axis][0] / 2 - t_min
    margin = inner - (heel.centre - heel.half_along)
    checks.append(Check("package fit terminal contact", "pass" if margin >= -FIT_EPSILON_MM else "fail",
                        f"pad {heel.pad.number} inner edge {heel.centre - heel.half_along:.3f} mm from centre, shortest terminal "
                        f"reaches in to {inner:.3f} mm", page, quote))
    narrowest = min(rows, key=lambda r: r.across)
    checks.append(Check("package fit pad width", "pass" if narrowest.across >= w_min - FIT_EPSILON_MM else "fail",
                        f"narrowest pad {narrowest.pad.number} is {narrowest.across:.3f} mm across, terminals at least {w_min} mm wide",
                        page, quote))
    if len(rows) > 2:
        if not pkg.get("pitch_stated") or float(pkg.get("pitch_mm", 0)) <= 0:
            checks.append(Check("package fit pitch", "unknown", "the datasheet does not give the terminal pitch", page, quote))
        else:
            theirs = float(pkg["pitch_mm"])
            ours = min(math.dist((a.pad.x, a.pad.y), (b.pad.x, b.pad.y))
                       for i, a in enumerate(rows) for b in rows[i + 1:]
                       if a.axis == b.axis and math.dist((a.pad.x, a.pad.y), (b.pad.x, b.pad.y)) > 0.01) if numbered > 2 else 0
            outcome = "pass" if abs(ours - theirs) <= PITCH_TOLERANCE_MM else "fail"
            checks.append(Check("package fit pitch", outcome, f"footprint {ours:.3f} mm, datasheet {theirs} mm", page, quote))
    return checks


def footprint_checks(pads: list[Pad], facts: dict) -> list[Check]:
    """The footprint passes if it matches the recommended land pattern or if the package fits it.
    Both are shown and recorded; when one passes, the other is marked as not needed."""
    land, fit = compare_footprint(pads, facts), compare_package_fit(pads, facts)
    for winner, other in ((land, fit), (fit, land)):
        if winner and all(c.outcome == "pass" for c in winner):
            for check in other:
                check.counts = False
            return winner + other
    return land + fit


# --- The whole check ------------------------------------------------------------------------------

@dataclass
class Prepared:
    record: object
    pins: set[str]
    pads: list[Pad]
    pdf: bytes
    pdf_path: Path
    question: str


def prepare(root: Path, ipn: str) -> Prepared:
    """Everything a check needs before anyone reads the datasheet, which is downloaded and cached."""
    categories = load_categories(root)
    sources = {p.as_posix(): (root / p).read_bytes() for p in part_paths(root)}
    records, _ = check_records(root, sources, categories)
    record = next((r for r in records if r.ipn == ipn), None)
    if record is None:
        raise VerifyError(f"no part {ipn}")
    if record.status != "draft":
        raise VerifyError(f"{ipn} is {record.status}; only drafts are checked for release")
    if record.category is None or not record.mpns:
        raise VerifyError(f"{ipn} needs a category and an MPN first")
    raw = record.raw
    for key in ("datasheet", "symbol", "footprint"):
        if not raw.get(key):
            raise VerifyError(f"{ipn} has no {key}")
    assets = Assets(root)
    try:
        pins = kicadgen.pin_numbers(assets.symbol_block(raw["symbol"]))
        pads = footprint_pads(assets.footprint_text(raw["footprint"]))
    except (KeyError, ValueError) as error:
        raise VerifyError(f"{ipn}: {error}") from None

    pdf = fetch_datasheet(root, raw["datasheet"])
    return Prepared(record, pins, pads, pdf, datasheet_path(root, raw["datasheet"]), _question(record, record.category, len(pins)))


def verify(root: Path, ipn: str, client=None, release: bool = True, model: str = MODEL,
           facts: dict | None = None, read_by: str = "", reader: str = "api") -> Result:
    """Check a draft. With `facts` (already validated, from load_facts) nobody calls the API:
    `read_by` names who read the datasheet, and partslib compares exactly as it does for the API.
    Otherwise `reader` picks who extracts: the API, or Claude Code on the user's subscription."""
    if facts is not None and not read_by.strip():
        raise VerifyError("facts read outside the API need --read-by, to record who read the datasheet")
    if reader not in READERS:
        raise VerifyError(f"unknown reader {reader!r}; use one of {', '.join(READERS)}")
    prepared = prepare(root, ipn)
    record, pins, pads, pdf, raw = prepared.record, prepared.pins, prepared.pads, prepared.pdf, prepared.record.raw
    if facts is None and reader == "claude-code":
        facts, model = extract_with_claude_code(prepared.pdf_path, prepared.question, model)
    elif facts is None:
        if client is None:
            try:
                import anthropic
            except ImportError:
                raise VerifyError("datasheet checks need the Anthropic SDK: .venv/bin/pip install -e '.[verify]'") from None
            client = anthropic.Anthropic()
        facts, model = extract(client, pdf, prepared.question, model)
    else:
        model = read_by.strip()

    result = Result(ipn, model=model, datasheet=raw["datasheet"], datasheet_sha256=hashlib.sha256(pdf).hexdigest())
    covers = facts.get("covers_part") is True
    result.checks.append(Check("datasheet covers the MPN", "pass" if covers else "fail",
                               f"{record.mpns[0].get('mpn')}", facts.get("covers_part_page"), facts.get("covers_part_quote", "")))
    result.checks += compare_values(record, record.category, facts)
    pin_check = compare_pins(pins, facts)
    if pin_check:
        result.checks.append(pin_check)
    result.checks += footprint_checks(pads, facts)

    if release and result.passed:
        evidence_path = f"verification/{ipn}.yaml"
        evidence = {
            "ipn": ipn,
            "checked": date.today(),
            "method": f"datasheet-check: {model} extracts, partslib compares",
            "model": model,
            "datasheet": result.datasheet,
            "datasheet_sha256": result.datasheet_sha256,
            "tolerances_mm": {"pad": PAD_TOLERANCE_MM, "pitch": PITCH_TOLERANCE_MM},
            "checks": [asdict(c) for c in result.checks],
        }
        text = yaml.safe_dump(evidence, sort_keys=False, allow_unicode=True, width=1000).encode("utf-8")
        result.released = edit.release(
            root, ipn, str(record.mpns[0].get("lifecycle") or "unknown"), date.today(),
            checked_by=f"datasheet-check ({model}), evidence in {evidence_path}",
            extra={evidence_path: text},
        )
    return result
