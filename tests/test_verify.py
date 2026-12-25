"""Automatic datasheet checks: Claude extracts, partslib compares, and only positive evidence passes.

The Claude API is replaced by a fake that returns fixed extractions, so no test spends money."""

import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from partslib import verify
from partslib.check import check_library
from partslib.cli import main
from partslib.web.app import create_app
from test_check import RESISTOR, edit, library, write  # noqa: F401 - library is a fixture
from test_edit import commits, git, last_commit_files, make_draft, repo  # noqa: F401 - repo is a fixture

PDF = b"%PDF-1.7 fake datasheet"


def package(**overrides) -> dict:
    """The fixture resistor's 0603 outline: L 1.6±0.1, W 0.8±0.1, terminals 0.2–0.5 mm."""
    base = {"stated": True, "page": 4, "quote": "L 1.60±0.10", "terminal_count": 2,
            "lead_span_min_mm": 1.5, "lead_span_max_mm": 1.7,
            "lead_span_2_stated": False, "lead_span_2_min_mm": 0, "lead_span_2_max_mm": 0,
            "terminal_length_min_mm": 0.2, "terminal_length_max_mm": 0.5,
            "terminal_width_min_mm": 0.7, "terminal_width_max_mm": 0.9,
            "pitch_stated": False, "pitch_mm": 0}
    base.update(overrides)
    return base


def facts(**overrides) -> dict:
    """What a correct reading of the fixture resistor's datasheet would return."""
    base = {
        "covers_part": True, "covers_part_page": 1, "covers_part_quote": "0603WAF1001T5E",
        "values": [
            {"param": "resistance_ohm", "stated": True, "value": "1kΩ", "page": 2, "quote": "1001 = 1kΩ"},
            {"param": "tolerance_pct", "stated": True, "value": "±1%", "page": 2, "quote": "F = ±1%"},
            {"param": "power_w", "stated": True, "value": "1/10W", "page": 3, "quote": "0603 1/10W"},
            {"param": "voltage_v", "stated": True, "value": "75V", "page": 3, "quote": "Max working voltage 75V"},
            {"param": "package", "stated": True, "value": "0603", "page": 1, "quote": "0603"},
            {"param": "technology", "stated": True, "value": "Thick film", "page": 1, "quote": "Thick Film Chip Resistors"},
        ],
        "pins": {"stated": False, "page": 0, "pins": []},
        "land_pattern": {"stated": True, "page": 5, "pads": [{"count": 2, "width_mm": 0.9, "length_mm": 0.9}],
                         "spacing_stated": True, "center_spacing_mm": 1.6, "gap_stated": False, "gap_mm": 0,
                         "pitch_stated": False, "pitch_mm": 0, "notes": ""},
        "package": package(),
    }
    base.update(overrides)
    return base


class FakeClaude:
    def __init__(self, answer: dict | None = None, stop_reason: str = "end_turn", model: str = verify.MODEL):
        self.requests = []
        self.answer, self.stop_reason, self.model = answer or facts(), stop_reason, model
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **request):
        self.requests.append(request)
        message = SimpleNamespace(stop_reason=self.stop_reason, model=self.model,
                                  content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])

        class Stream:
            def __enter__(self):
                return SimpleNamespace(get_final_message=lambda: message)

            def __exit__(self, *exc):
                return False

        return Stream()


@pytest.fixture
def draft(repo, monkeypatch):
    make_draft(repo)
    monkeypatch.setattr(verify, "fetch_datasheet", lambda root, url: PDF)
    return repo


def outcomes(result) -> dict[str, str]:
    return {c.name: c.outcome for c in result.checks}


def test_a_part_that_matches_its_datasheet_is_released_with_its_evidence(draft):
    before = commits(draft)
    result = verify.verify(draft, "RES-000123", client=FakeClaude())
    assert result.passed and result.released
    assert commits(draft) == before + 1
    assert sorted(last_commit_files(draft)) == [RESISTOR, "verification/RES-000123.yaml"]
    part = yaml.safe_load((draft / RESISTOR).read_text(encoding="utf-8"))
    assert part["status"] == "released" and part["checked_by"].startswith("datasheet-check (claude-haiku-5-5)")
    evidence = yaml.safe_load((draft / "verification/RES-000123.yaml").read_text(encoding="utf-8"))
    assert evidence["model"] == "claude-haiku-5-5" and all(c["outcome"] == "pass" for c in evidence["checks"])
    assert check_library(draft, include_build_dir=False)[1] == []


def test_haiku_reads_the_datasheet_by_default_without_fallback(draft):
    claude = FakeClaude()
    result = verify.verify(draft, "RES-000123", client=claude, release=False)
    [request] = claude.requests
    assert request["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in request and "betas" not in request, "Haiku 5.5 rejects a fallback list and ignores the default"
    assert result.model == "claude-haiku-5-5"


def test_the_request_asks_for_structured_facts_with_fallback_and_caching(draft):
    claude = FakeClaude(model="claude-opus-5-5")
    verify.verify(draft, "RES-000123", client=claude, release=False, model="claude-opus-5-5")
    [request] = claude.requests
    assert request["model"] == "claude-opus-5-5"
    assert request["fallbacks"] == "default" and request["betas"] == ["server-side-fallback-2026-07-01"]
    assert request["output_config"]["format"]["type"] == "json_schema"
    document, question = request["messages"][0]["content"]
    assert document["type"] == "document" and document["cache_control"] == {"type": "ephemeral"}
    assert "0603WAF1001T5E" in question["text"] and "tolerance_pct" in question["text"]


def test_a_value_that_differs_is_a_mismatch_and_nothing_is_released(draft):
    wrong = facts(values=[*facts()["values"][:1], {"param": "tolerance_pct", "stated": True, "value": "5%", "page": 2, "quote": "J"}, *facts()["values"][2:]])
    before = commits(draft)
    result = verify.verify(draft, "RES-000123", client=FakeClaude(wrong))
    assert outcomes(result)["value tolerance_pct"] == "fail" and not result.released
    assert commits(draft) == before and "status: draft" in (draft / RESISTOR).read_text(encoding="utf-8")


def test_a_value_the_datasheet_does_not_state_is_unknown_and_blocks_release(draft):
    missing = facts(values=[v if v["param"] != "power_w" else {**v, "stated": False} for v in facts()["values"]])
    result = verify.verify(draft, "RES-000123", client=FakeClaude(missing))
    assert outcomes(result)["value power_w"] == "unknown" and not result.released


def test_no_land_pattern_and_no_package_means_the_footprint_cannot_be_confirmed(draft):
    result = verify.verify(draft, "RES-000123", client=FakeClaude(facts(
        land_pattern={**facts()["land_pattern"], "stated": False}, package=package(stated=False))))
    assert outcomes(result)["footprint"] == "unknown" and outcomes(result)["package fit"] == "unknown"
    assert not result.released


def test_without_a_land_pattern_a_package_that_fits_releases_the_footprint(draft):
    result = verify.verify(draft, "RES-000123", client=FakeClaude(facts(land_pattern={**facts()["land_pattern"], "stated": False})))
    assert result.released
    by_name = {c.name: c for c in result.checks}
    assert by_name["footprint"].outcome == "unknown" and not by_name["footprint"].counts  # shown, not deciding
    assert all(by_name[n].outcome == "pass" and by_name[n].counts for n in
               ("package fit terminal count", "package fit terminal tips", "package fit terminal contact", "package fit pad width"))
    evidence = yaml.safe_load((draft / "verification/RES-000123.yaml").read_text(encoding="utf-8"))
    assert {c["name"]: c["counts"] for c in evidence["checks"]}["footprint"] is False


@pytest.mark.parametrize("change, check", [
    ({"pads": [{"count": 2, "width_mm": 1.4, "length_mm": 1.6}]}, "footprint pad size"),
    ({"center_spacing_mm": 2.5}, "footprint pad spacing"),
    ({"pads": [{"count": 3, "width_mm": 0.9, "length_mm": 0.9}]}, "footprint pad count"),
])
def test_a_footprint_that_differs_from_the_land_pattern_is_a_mismatch(draft, change, check):
    result = verify.verify(draft, "RES-000123", client=FakeClaude(facts(
        land_pattern={**facts()["land_pattern"], **change}, package=package(stated=False))))
    assert outcomes(result)[check] == "fail" and not result.released


def test_a_datasheet_for_another_part_fails(draft):
    result = verify.verify(draft, "RES-000123", client=FakeClaude(facts(covers_part=False)))
    assert outcomes(result)["datasheet covers the MPN"] == "fail" and not result.released


def test_a_refusal_is_an_error_not_a_pass(draft):
    with pytest.raises(verify.VerifyError, match="declined"):
        verify.verify(draft, "RES-000123", client=FakeClaude(stop_reason="refusal"))


def test_a_released_part_is_not_checked_again(repo):
    with pytest.raises(verify.VerifyError, match="only drafts"):
        verify.verify(repo, "RES-000123", client=FakeClaude())


def test_pins_are_compared_for_parts_with_more_than_two():
    pins = {str(n) for n in range(1, 9)}
    good = {"pins": {"stated": True, "page": 4, "pins": [{"number": str(n), "name": f"P{n}"} for n in range(1, 9)]}}
    assert verify.compare_pins(pins, good).outcome == "pass"
    short = {"pins": {"stated": True, "page": 4, "pins": [{"number": str(n), "name": ""} for n in range(1, 8)]}}
    assert verify.compare_pins(pins, short).outcome == "fail"
    assert verify.compare_pins(pins, {"pins": {"stated": False, "page": 0, "pins": []}}).outcome == "unknown"
    assert verify.compare_pins({"1", "2"}, good) is None


def test_pitch_is_compared_for_multi_pin_footprints():
    pads = [verify.Pad(str(i + 1), i * 0.5, 0, 0.3, 1.5) for i in range(8)]
    land = {"stated": True, "page": 9, "pads": [{"count": 8, "width_mm": 0.3, "length_mm": 1.5}],
            "spacing_stated": False, "center_spacing_mm": 0, "gap_stated": False, "gap_mm": 0,
            "pitch_stated": True, "pitch_mm": 0.5, "notes": ""}
    assert {c.name: c.outcome for c in verify.compare_footprint(pads, {"land_pattern": land})}["footprint pitch"] == "pass"
    wrong = {**land, "pitch_mm": 0.65}
    assert {c.name: c.outcome for c in verify.compare_footprint(pads, {"land_pattern": wrong})}["footprint pitch"] == "fail"


def test_an_lcsc_viewer_page_is_followed_to_the_pdf(tmp_path, monkeypatch):
    pages = {
        "https://www.lcsc.com/datasheet/x.pdf": b'<html><a href="https://datasheet.lcsc.com/datasheet/pdf/0a97.pdf?productCode=C22939">pdf</a></html>',
        "https://datasheet.lcsc.com/datasheet/pdf/0a97.pdf?productCode=C22939": PDF,
    }
    monkeypatch.setattr(verify, "_get", lambda url: pages[url])
    assert verify.fetch_datasheet(tmp_path, "https://www.lcsc.com/datasheet/x.pdf") == PDF
    monkeypatch.setattr(verify, "_get", lambda url: pytest.fail("cached, so not downloaded again"))
    assert verify.fetch_datasheet(tmp_path, "https://www.lcsc.com/datasheet/x.pdf") == PDF


def test_a_page_without_a_pdf_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_get", lambda url: b"<html>no file here</html>")
    with pytest.raises(verify.VerifyError, match="web page"):
        verify.fetch_datasheet(tmp_path, "https://example.com/d")


def test_the_dashboard_button_checks_and_shows_the_evidence(draft, monkeypatch):
    claude = FakeClaude()
    monkeypatch.setattr("anthropic.Anthropic", lambda: claude)
    client = TestClient(create_app(draft, allowed_hosts=("testserver",)))
    page = client.get("/parts/RES-000123").text
    assert "Check datasheet automatically" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    result = client.post("/parts/RES-000123/verify", data={"csrf": token, "reader": "api"}).text
    assert "is released" in result and "p.5" in result
    assert "Checked by datasheet-check" in client.get("/parts/RES-000123").text


def test_cli_checks_every_draft_and_says_what_needs_you(draft, monkeypatch, capsys):
    monkeypatch.setattr("anthropic.Anthropic", lambda: FakeClaude(facts(covers_part=False)))
    assert main(["--root", str(draft), "verify"]) == 1
    out = capsys.readouterr().out
    assert "RES-000123: needs you" in out and "0 released, 1 need you" in out


# --- Facts read by Claude Code instead of the API ----------------------------------------------------

def no_api(*_args, **_kwargs):
    pytest.fail("the API must not be called when facts are given")


def test_facts_from_a_file_release_the_part_without_the_api(draft, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("anthropic.Anthropic", no_api)
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(facts()), encoding="utf-8")
    assert main(["--root", str(draft), "verify", "RES-000123", "--facts", str(path),
                 "--read-by", "claude-code (claude-opus-5-5)"]) == 0
    assert "RES-000123: released (read by claude-code (claude-opus-5-5))" in capsys.readouterr().out
    part = yaml.safe_load((draft / RESISTOR).read_text(encoding="utf-8"))
    assert part["checked_by"].startswith("datasheet-check (claude-code (claude-opus-5-5))")
    evidence = yaml.safe_load((draft / "verification/RES-000123.yaml").read_text(encoding="utf-8"))
    assert evidence["model"] == "claude-code (claude-opus-5-5)"
    assert evidence["method"] == "datasheet-check: claude-code (claude-opus-5-5) extracts, partslib compares"


def test_facts_without_a_reader_are_refused(draft):
    with pytest.raises(verify.VerifyError, match="read-by"):
        verify.verify(draft, "RES-000123", facts=facts(), read_by=" ")


def test_facts_compare_exactly_as_the_api_does(draft):
    wrong = facts(values=[{**facts()["values"][0], "value": "10kΩ"}, *facts()["values"][1:]])
    result = verify.verify(draft, "RES-000123", facts=wrong, read_by="claude-code (claude-opus-5-5)")
    assert outcomes(result)["value resistance_ohm"] == "fail" and not result.released


@pytest.mark.parametrize("broken, problem", [
    (lambda f: f.pop("land_pattern"), "missing 'land_pattern'"),
    (lambda f: f.update(verdict="pass"), "unexpected 'verdict'"),
    (lambda f: f.update(covers_part="yes"), "covers_part should be a boolean"),
    (lambda f: f.update(covers_part_page=True), "covers_part_page should be an integer"),
    (lambda f: f["land_pattern"]["pads"][0].update(width_mm="0.9"), r"pads\[0\].width_mm should be a number"),
    (lambda f: f["land_pattern"]["pads"][0].update(width_mm=float("nan")), r"pads\[0\].width_mm should be a number"),
    (lambda f: f["values"][0].pop("quote"), r"values\[0\] is missing 'quote'"),
    (lambda f: f["pins"].update(pins={}), "pins.pins should be an array"),
])
def test_a_facts_file_that_breaks_the_schema_is_refused_whole(tmp_path, broken, problem):
    bad = facts()
    broken(bad)
    path = tmp_path / "facts.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(verify.VerifyError, match=problem):
        verify.load_facts(path)


def test_a_facts_file_that_is_not_json_is_refused(draft, tmp_path, capsys):
    path = tmp_path / "facts.json"
    path.write_text("{covers_part: true", encoding="utf-8")
    assert main(["--root", str(draft), "verify", "RES-000123", "--facts", str(path), "--read-by", "claude-code"]) == 1
    assert "not valid JSON" in capsys.readouterr().err
    assert yaml.safe_load((draft / RESISTOR).read_text(encoding="utf-8"))["status"] == "draft"


def test_question_prints_what_to_report_and_where_the_datasheet_is(draft, monkeypatch, capsys):
    monkeypatch.setattr("anthropic.Anthropic", no_api)
    assert main(["--root", str(draft), "verify", "RES-000123", "--question"]) == 0
    out = capsys.readouterr().out
    assert str(draft / "build/datasheets") in out and "resistance_ohm" in out and '"land_pattern"' in out


def test_facts_and_question_take_exactly_one_part(draft, capsys):
    assert main(["--root", str(draft), "verify", "--question"]) == 2
    assert "exactly one IPN" in capsys.readouterr().err


# --- Pad gap and loose text matching -----------------------------------------------------------------

def two_pad_land(**overrides) -> dict:
    land = {"stated": True, "page": 5, "pads": [{"count": 2, "width_mm": 0.9, "length_mm": 0.95}],
            "spacing_stated": False, "center_spacing_mm": 0, "gap_stated": False, "gap_mm": 0,
            "pitch_stated": False, "pitch_mm": 0, "notes": ""}
    return {"land_pattern": {**land, **overrides}}


C_0603 = [verify.Pad("1", -0.775, 0, 0.9, 0.95, 0.9, 0.95), verify.Pad("2", 0.775, 0, 0.9, 0.95, 0.9, 0.95)]


def footprint_outcomes(pads, facts) -> dict[str, str]:
    return {c.name: c.outcome for c in verify.compare_footprint(pads, facts)}


def test_a_stated_pad_gap_is_compared_with_the_gap_between_the_footprint_pads():
    assert verify.pad_gap(*C_0603) == pytest.approx(0.65)
    assert footprint_outcomes(C_0603, two_pad_land(gap_stated=True, gap_mm=0.7))["footprint pad gap"] == "pass"
    assert footprint_outcomes(C_0603, two_pad_land(gap_stated=True, gap_mm=1.2))["footprint pad gap"] == "fail"
    assert footprint_outcomes(C_0603, two_pad_land())["footprint pad spacing"] == "unknown"


def test_a_stated_centre_spacing_still_wins_over_a_gap():
    facts = two_pad_land(spacing_stated=True, center_spacing_mm=1.55, gap_stated=True, gap_mm=5.0)
    outcomes = footprint_outcomes(C_0603, facts)
    assert outcomes["footprint pad spacing"] == "pass" and "footprint pad gap" not in outcomes


def test_the_gap_uses_each_pads_extent_after_rotation():
    text = """(footprint "X" (pad "1" smd rect (at 0 -1 90) (size 1.5 0.5) (layers "F.Cu"))
                              (pad "2" smd rect (at 0 1 270) (size 1.5 0.5) (layers "F.Cu")))"""
    pads = verify.footprint_pads(text)
    assert [(p.size_x, p.size_y) for p in pads] == [(0.5, 1.5), (0.5, 1.5)]
    assert verify.pad_gap(*pads) == pytest.approx(0.5)  # 2 mm apart, each 1.5 mm long along y


def test_unequal_pads_give_the_gap_between_their_facing_edges():
    big, small = verify.Pad("1", -1.26, 0, 2.54, 2.67, 2.67, 2.54), verify.Pad("2", 1.26, 0, 0.762, 1.27, 0.762, 1.27)
    assert verify.pad_gap(big, small) == pytest.approx(2.52 - 2.67 / 2 - 0.762 / 2)


@pytest.mark.parametrize("ours, theirs, same", [
    ("SOT-23-5", "SOT23-5", True),
    ("SOT23-5", "SOT-23-5", True),
    ("SOT-23-5", "DDC 封装 SOT23-5（顶视图）", True),
    ("0603", "0603 (1608)", True),
    ("0603", "06031608", False),
    ("SOT-23-5", "SOT-23-6", False),
    ("SOT-23-5", "SOT-235", False),
    ("QFN-13-3EP 3.5X5MM", "QFN 3.5 X 5 MM", False),
])
def test_text_values_match_with_or_without_separators(ours, theirs, same):
    pattern = rf"(?<![0-9A-Z]){verify._loose(ours)}(?![0-9A-Z])"
    assert (re.search(pattern, theirs.upper()) is not None) is same


# --- Claude Code reading the datasheet headless, on the user's Claude login -------------------------

class FakeClaudeCode:
    """Stands in for `claude -p`: records the command and answers like its JSON output."""

    def __init__(self, answer=None, is_error: bool = False, returncode: int = 0, stdout: str | None = None):
        self.calls = []
        self.answer, self.is_error, self.returncode, self.stdout = answer or facts(), is_error, returncode, stdout

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        out = self.stdout if self.stdout is not None else json.dumps({
            "type": "result", "is_error": self.is_error, "result": "boom" if self.is_error else "",
            "structured_output": None if self.is_error else self.answer,
            "modelUsage": {"claude-haiku-5-5": {"outputTokens": 900}, "claude-haiku-4-5": {"outputTokens": 10}},
        })
        return SimpleNamespace(returncode=self.returncode, stdout=out, stderr="")


@pytest.fixture
def claude_code(monkeypatch):
    fake = FakeClaudeCode()
    monkeypatch.setattr("anthropic.Anthropic", no_api)
    monkeypatch.setattr(verify, "_claude_executable", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(verify, "_run_claude_code", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-be-passed")
    return fake


def test_claude_code_reads_the_datasheet_and_partslib_releases_the_part(draft, claude_code):
    result = verify.verify(draft, "RES-000123", reader="claude-code")
    assert result.released and result.model == "claude-code (claude-haiku-5-5)"
    evidence = yaml.safe_load((draft / "verification/RES-000123.yaml").read_text(encoding="utf-8"))
    assert evidence["model"] == "claude-code (claude-haiku-5-5)"
    command, kwargs = claude_code.calls[0]
    assert command[command.index("--tools") + 1] == "Read" and "--bare" not in command
    assert json.loads(command[command.index("--json-schema") + 1]) == verify.SCHEMA
    assert command[command.index("--add-dir") + 1] == str(draft / "build/datasheets")  # the PDF's folder only
    assert "--strict-mcp-config" in command  # no MCP servers, so only Read is available
    assert "ANTHROPIC_API_KEY" not in kwargs["env"]  # an API key would bill the API instead of the plan
    assert not Path(kwargs["cwd"]).is_relative_to(draft)


def test_claude_code_facts_that_break_the_schema_are_refused(draft, claude_code):
    claude_code.answer = {**facts(), "extra": 1}
    with pytest.raises(verify.VerifyError, match="unexpected 'extra'"):
        verify.verify(draft, "RES-000123", reader="claude-code")
    assert not (draft / "verification/RES-000123.yaml").exists()


@pytest.mark.parametrize("change, problem", [
    ({"is_error": True}, "Claude Code failed: boom"),
    ({"stdout": "", "returncode": 1}, "Claude Code failed"),
    ({"answer": None, "stdout": json.dumps({"is_error": False, "structured_output": None})}, "no facts"),
])
def test_a_claude_code_failure_is_an_error_not_a_pass(draft, claude_code, change, problem):
    for key, value in change.items():
        setattr(claude_code, key, value)
    with pytest.raises(verify.VerifyError, match=problem):
        verify.verify(draft, "RES-000123", reader="claude-code")


def test_the_dashboard_reads_with_claude_code_by_default(draft, claude_code):
    client = TestClient(create_app(draft, allowed_hosts=("testserver",)))
    page = client.get("/parts/RES-000123").text
    assert '<option value="claude-code" selected>' in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    result = client.post("/parts/RES-000123/verify", data={"csrf": token}).text
    assert "is released" in result and "claude-code (claude-haiku-5-5)" in result
    assert claude_code.calls


def test_the_dashboard_refuses_an_unknown_reader(draft, claude_code):
    client = TestClient(create_app(draft, allowed_hosts=("testserver",)))
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/parts/RES-000123").text).group(1)
    response = client.post("/parts/RES-000123/verify", data={"csrf": token, "reader": "shell"})
    assert response.status_code == 422 and not claude_code.calls


def test_cli_reader_claude_code(draft, claude_code, capsys, monkeypatch):
    monkeypatch.chdir(draft)  # a relative --root must still give Claude Code an absolute PDF path
    assert main(["--root", ".", "verify", "RES-000123", "--reader", "claude-code"]) == 0
    assert "released (read by claude-code (claude-haiku-5-5))" in capsys.readouterr().out
    command = claude_code.calls[0][0]
    assert Path(command[command.index("--add-dir") + 1]).is_absolute()


# --- Package fit: do the terminals land on the pads? ------------------------------------------------

def chip_pads(centre: float, along: float, across: float) -> list:
    return [verify.Pad("1", -centre, 0, min(along, across), max(along, across), along, across),
            verify.Pad("2", centre, 0, min(along, across), max(along, across), along, across)]


def fit(pads, **change) -> dict[str, str]:
    return {c.name: c.outcome for c in verify.compare_package_fit(pads, {"package": package(**change)})}


def test_a_0603_package_fits_kicads_0603_footprint():
    assert set(fit(chip_pads(0.775, 0.9, 0.95)).values()) == {"pass"}


@pytest.mark.parametrize("pads, check", [
    (chip_pads(0.48, 0.56, 0.62), "package fit terminal tips"),     # an 0402 footprint: the 0603's tips overhang
    (chip_pads(1.4, 1.15, 1.8), "package fit terminal contact"),    # a 1206 footprint: short terminals miss the pads
    (chip_pads(0.775, 0.9, 0.5), "package fit pad width"),          # pads narrower than the terminals
])
def test_a_package_that_does_not_fit_is_a_mismatch(pads, check):
    assert fit(pads)[check] == "fail"


def test_a_package_dimension_read_as_zero_is_unknown_not_a_mismatch():
    assert fit(chip_pads(0.775, 0.9, 0.95), terminal_length_min_mm=0) == {"package fit": "unknown"}
    assert fit(chip_pads(0.775, 0.9, 0.95), lead_span_min_mm=1.8) == {"package fit": "unknown"}  # min above max


def test_a_wrong_terminal_count_is_a_mismatch():
    assert fit(chip_pads(0.775, 0.9, 0.95), terminal_count=3)["package fit terminal count"] == "fail"


def qfp_pads(count_per_side: int, pitch: float, centre: float, along: float, across: float, exposed: bool = False) -> list:
    pads, n = [], 1
    offsets = [(i - (count_per_side - 1) / 2) * pitch for i in range(count_per_side)]
    for side in range(4):
        for o in offsets:
            x, y = [(-centre, o), (o, centre), (centre, -o), (-o, -centre)][side]
            sx, sy = (along, across) if side in (0, 2) else (across, along)
            pads.append(verify.Pad(str(n), x, y, min(along, across), max(along, across), sx, sy))
            n += 1
    if exposed:
        pads.append(verify.Pad(str(n), 0, 0, 5, 5, 5, 5))
    return pads


LQFP64 = dict(terminal_count=64, lead_span_min_mm=11.8, lead_span_max_mm=12.2, terminal_length_min_mm=0.45,
              terminal_length_max_mm=0.75, terminal_width_min_mm=0.17, terminal_width_max_mm=0.27, pitch_stated=True, pitch_mm=0.5)


def test_an_lqfp_fits_its_ipc_footprint_even_with_longer_pads_than_the_manufacturers():
    assert set(fit(qfp_pads(16, 0.5, 5.675, 1.55, 0.3), **LQFP64).values()) == {"pass"}


def test_the_wrong_pitch_is_a_mismatch():
    assert fit(qfp_pads(16, 0.4, 5.675, 1.55, 0.3), **LQFP64)["package fit pitch"] == "fail"


def test_an_exposed_pad_is_left_out_of_the_fit_and_named():
    checks = verify.compare_package_fit(qfp_pads(16, 0.5, 5.675, 1.55, 0.3, exposed=True), {"package": package(**LQFP64)})
    assert {c.outcome for c in checks} == {"pass"}
    assert any("pads 65 cross the centre" in c.detail for c in checks)


def test_when_neither_test_passes_both_decide_and_nothing_is_released(draft):
    result = verify.verify(draft, "RES-000123", client=FakeClaude(facts(
        land_pattern={**facts()["land_pattern"], "center_spacing_mm": 2.5}, package=package(lead_span_max_mm=3.0))))
    assert not result.released and all(c.counts for c in result.checks)


def test_a_land_pad_size_read_as_zero_is_unknown_not_a_mismatch():
    land = {**facts()["land_pattern"], "pads": [{"count": 2, "width_mm": 0.0, "length_mm": 1.65}]}
    checks = verify.compare_footprint(chip_pads(0.95, 1.0, 1.45), {"land_pattern": land})
    assert [(c.name, c.outcome) for c in checks] == [("footprint", "unknown")]


def test_a_dc_rated_voltage_matches(draft):
    stated = [dict(v, value="DC 75V") if v["param"] == "voltage_v" else v for v in facts()["values"]]
    result = verify.verify(draft, "RES-000123", client=FakeClaude(facts(values=stated)), release=False)
    assert outcomes(result)["value voltage_v"] == "pass"
