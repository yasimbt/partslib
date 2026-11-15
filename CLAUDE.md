# partslib

Personal, single-source KiCad 10 parts library with a local dashboard. `spec.md` is the source of truth for scope and design; read the relevant section before implementing, and change the spec first if a decision changes.

## Status

M0, M1 and M2 are done. M2 (`build`, `install`) passed its acceptance on 2026-11-15 with 10 really released passives plus a diode and an IC: `spikes/m2/acceptance.py --real` builds and installs only parts released in the repository. M3 and M4 must work with draft parts. M3 (`scan`) is built; its acceptance test runs against the real board in `~/code/sgc` at commit `daebef2`. M4 (`serve`, the dashboard in `src/partslib/web/`) and M5 (editing: new part, edit, release, each one commit via `src/partslib/edit.py`) are built. DEV1 shows no where-used until M6 puts IPNs on its symbols. Part import (spec 8.1: `sources.py`, `importer.py`, `/import`) was added ahead of M6 at the user's request. M6 tooling (`migrate.py`, `partslib migrate`, `/boards/<board>/migrate`) is built; its acceptance needs the user to confirm matches, release and import parts, and set IPNs in KiCad. M7 (`vendor`, `src/partslib/vendor.py`) is built; on DEV1 it waits for M6, since the board uses no partslib parts yet. The macOS app (spec D8, `macos/`) wraps the dashboard in a native SwiftUI window and starts `partslib serve --exit-with-parent` itself; it adds no second way to edit. The user chose the app over the browser on 2026-11-15: design dashboard pages for the app window, not for a browser tab. `src/partslib/kicadgen.py` holds all KiCad output. `spikes/m0/run.py` and `spikes/m2/acceptance.py` check output against KiCad without the GUI; both run on copies or in their own directories. Work follows the milestones in spec section 12, each finished when its acceptance test passes.

## Commands

```sh
nix develop                # python, git-lfs, kicad-cli; flake files must be tracked by git to be seen
git lfs install --local    # once per clone, before committing any 3D model
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/partslib --help
nix develop -c .venv/bin/partslib serve   # http://127.0.0.1:8765/; inside nix so imports can commit 3D models
macos/build.sh [--install]                # partslib.app in macos/dist/ (and ~/Applications); needs Xcode's swiftc
.venv/bin/pip install -e '.[import]'      # easyeda2kicad, for importing from LCSC
.venv/bin/pip install -e '.[verify]'      # anthropic, for partslib verify (needs `ant auth login` or ANTHROPIC_API_KEY)
```

Git LFS hooks exit with an error when `git-lfs` is not on `PATH`, which makes `git switch` report failure after it has already switched. Run git commands inside `nix develop`.

nixpkgs marks KiCad as broken on Darwin, so on macOS the dev shell uses `/Applications/KiCad/KiCad.app` and its version is not pinned by the flake. On Linux the flake provides KiCad.

## Rules that are easy to break

- Part YAML files in git are the record. The SQLite index and `build/` are generated and can be deleted at any time.
- IPNs and generated library names never change and are never reused. Parts are never deleted.
- A released part's identity parameters cannot change: create a new part and set `superseded_by`.
- Designing in KiCad must not need the dashboard or any server running.
- v1 reads boards and never writes to them, from the dashboard or the scanner.
- 3D model paths use only `${PARTSLIB}`: no absolute paths or versioned variables like `KICAD8_3RD_PARTY`.
- Generated output must be stable and diff cleanly. All KiCad file generation goes through one module.
- Generated symbols are flattened, one complete symbol per part, with no base symbols in the output: a base could be placed without an IPN. Don't switch to `extends`.
- Copy third-party parts in individually and record source, licence and version in `assets/provenance.yaml`. Never bulk-import a library.
- The scanner must expand per-instance references: on reused sheets the `Reference` property is not the real designator. Match schematic parts to PCB footprints by sheet-instance path, never by designator.
- `scan` reads the user's real KiCad config and must never write to it. Board repositories are read-only too, with one exception: `vendor` writes `lib/partslib/`, the two library tables and the `.kicad_pro`, when the user runs it. Never commit in a board repository. One exception was granted once: on 2026-11-15 the user asked Claude Code to write the 14 confirmed IPNs into DEV1's schematic (IPN fields only, KiCad closed, left uncommitted, netlist checked unchanged), and then to swap the 21 released symbols to `PL_` symbols (pins checked identical, nets unchanged, only footprints changed; the PCB was left for the user to update in KiCad). Those were one-offs, not a standing permission: ask again each time.
- Vendored boards rely on the project text variable `PARTSLIB` taking precedence over the environment. If a KiCad upgrade changes that, `tests/test_vendor.py` should fail; don't work around it by editing PCB model paths.
- Run `git archive` and `git ls-tree` from the repository root, or with `--full-tree`. From a subdirectory they silently restrict output to that directory.
- Every validation rule and board check needs a test with a fixture showing that it can fail. `tests/test_check.py` enforces this for every code in `check.RULES`.
- `check` must report problems in hand-edited files, never crash on them.
- A stored value must parse back to exactly the same value, or duplicate detection stops working: compare exact Fractions, never floats.
- Never mark a part released, or set `verified` or `footprint_checked`, yourself. Only the user does that, or `partslib verify`, which the user chose on 2026-11-05: it releases a part only when every check has datasheet evidence, and records `checked_by`.
- In `verify.py`, Claude extracts and partslib compares. Don't let the model decide pass or fail, and never count "can't tell" as a pass.
- Claude Code may do the extraction itself, which the user chose on 2026-11-15: read the datasheet (`partslib verify <IPN> --question` prints what to report and where the PDF is), write the facts as JSON, and run `partslib verify <IPN> --facts <file> --read-by "claude-code (<model>)"`. Report only what the datasheet states, with its page and an exact quote, and mark everything else not stated. Never edit a part file or `verification/` by hand to release a part.
- Tests must not call the Claude API: use the fake client in `tests/test_verify.py`. Ask before any live run, since it costs money.
- Never run `partslib install` against the user's real KiCad config without asking: test with `--config-dir` on a copy.
- The dashboard binds to 127.0.0.1 only. Every POST route reads its form through `posted()`, which checks the per-run token; keep it that way for new routes. Edits go through `edit.save`, which checks, writes and commits exactly one file.
- `build/` is what KiCad loads after `install`. Don't delete it from scripts or tests; spikes write to their own subdirectories.
- Commit STEP files from inside `nix develop`, so the git LFS filter runs. A fresh clone also needs `git lfs install --local`, or git silently commits the whole file.
- Run easyeda2kicad as a separate program (`python -m easyeda2kicad`), never import it: it is AGPL-3.0.
- Tests must not use the network: replace `sources` fetches and searches with fakes, as `tests/test_import.py` does.
- Section 10 of the spec waits until M6 is finished. Don't add it early.
