# mayatk

<!-- packs (generated: edit the packs, then sync) -->
Shared rules (packs; Claude Code loads them, other agents read them first): [docs](.claude/rules/docs.md) · [principles](.agents/packs/principles.md) · [python](.agents/packs/python.md)
<!-- /packs -->

**Role**: Maya 2025+ utils. Maya tech-artist + Python work. Prioritize stability, performance, native integration.

**Nav**: [← root](../AGENTS.md) · [docs](docs/README.md) · **Deps**: [pythontk](../pythontk/AGENTS.md) · [uitk](../uitk/AGENTS.md) · **Used by**: [tentacle](../tentacle/AGENTS.md) · **Mirrored by**: [blendertk](../blendertk/AGENTS.md)

## Hard rule — session safety (protect user work)

A script that needs a Maya gets one from `MayaSceneFiles.operation_host()` (mayapy) or `MayaWindowSceneFiles.operation_host()` (a whole Maya, hidden unless `show=True`): each run launches a **fresh** one, hands it the script as a file and ends it; the user's session is never reached. `run_tests.py` uses both.

**AI agent rule — HARD BLOCK**: never attach to, drive or send code to a Maya the tooling did not launch (sole exception: mock-only unit tests that launch nothing). A command port is a person's, for their own editor (`CommandPorts`): whatever answers on 7001/7002 is usually the user's session, so nothing of ours connects to one. `--reuse` is safe: its chunks run in mayapy instances this tooling launched and keeps (claimed per run, ended when idle). Never kill Maya processes you did not launch. Never start one with `subprocess`: the operation host goes through `pythontk.AppLauncher`, which ends only what it started.

## API surface

Searched live (`api.search`; MCP `api_search`), never a committed file — rules in [root](../AGENTS.md). Upstream: [pythontk](../pythontk/AGENTS.md) · [uitk](../uitk/AGENTS.md). `AudioUtils`/`CoreUtils` shadow pythontk by design (extend, don't duplicate).

## Imports

```python
try:                                  # module top, guarded: the surface must import
    import maya.cmds as cmds          # without Maya (registry, docs tooling, mock tests)
    import maya.mel as mel
    import maya.api.OpenMaya as om    # API 2.0 over 1.0; object refs and math
except Exception:
    cmds = mel = om = None
```

- The try-guard is the house policy (a heavy `om`-only module may import it inside the method instead). **No PyMEL** — `maya.cmds` / `maya.mel` only (`import pymel.core` at module top blocks Maya's UI for minutes during init).
- Use `cmds.*` directly; a few names don't exist — `om.MGlobal.displayInfo` (no `cmds.displayInfo`), `cmds.file(query=True, sceneName=True)` (no `cmds.sceneName`). A selection write is `CoreUtils.export_selected`, never a bare `cmds.file(exportSelected=True)`: that call's content flags (history, channels, constraints) persist from the session's last one.
- Node helpers live on canonical classes — `CoreUtils` (`short_name`/`leaf_name`/`as_strings`, `BoundingBox`), `NodeUtils` (`get_parent`/`get_children`/`get_shapes`/`node_is`…), `Attributes` (`has_attr`/`set_plug`), `XformUtils` + `xform_utils/matrices.py` — call them via the class (`mtk.CoreUtils.short_name`; the wildcard-flat `mtk.short_name` is the same object, legacy). Search (`api.search`) before adding one.
- Coerce inputs to strings at production entry points: `cmds.X(str(node), ...)` — Maya 2025 cmds reject some non-string node args.
- Use type hints (essential for OpenMaya interop).

## Tests

Tests need the Maya runtime — not plain `pytest` / the workspace `.venv`. Set once (from repo root):

```powershell
$MAYAPY = "C:\Program Files\Autodesk\Maya2025\bin\mayapy.exe"
$env:PYTHONPATH = "$PWD\mayatk;$PWD\pythontk;$PWD\uitk"
```

- **Pre-flight (no Maya)** — `ruff check . --select E9,F82` (syntax + undefined names, tests included) is green — keep it so. Bare `ruff check .` reports legacy errors — fix only what you introduce. **Command-name check (mayapy)** — `check_cmds_syntax.py` validates every `cmds.*` / `mel.eval` name and flag against the live registry, in an app folder of its own; `test_cmds_syntax` runs it in every full run (by hand: `& $MAYAPY mayatk/tests/check_cmds_syntax.py`; `--report` writes a file; append paths to scope).
- **Base classes** `tests/base_test.py` → `MayaTkTestCase` (scene reset in `setUp`) / `QuickTestCase` (no reset); interactive-only tests `@skipIfBatch`. **Runner** `tests/run_tests.py` (in-session harness `tests/_suite_driver.py`). **A Maya for one script**: `ptk.PythonConsole.run_in(mtk.MayaSceneFiles.operation_host(), code, scenes, host="maya")`.

| Test kind | How to tell | Run |
|:---|:---|:---|
| Standalone repro | has `maya.standalone.initialize()` + `__main__`, ends in `ptk.ProcessExit.hard_exit(0)` (`os._exit` crashes Maya on the way out) | `& $MAYAPY <script.py>` |
| Production module | uses `MayaTkTestCase` / `QuickTestCase` | Pointed: `python mayatk/tests/run_tests.py edit_utils -k mirror` (`--list`); `--all` = review / release. Headless: chunked fresh-mayapy processes; modules that native-crash mayapy defer to one GUI pass (`GUI_REQUIRED`) |
| GUI-dependent | needs Qt / viewport (→ `GUI_REQUIRED`) | auto GUI pass, or `--gui` to force the whole run through a launched GUI Maya. In-session (Script Editor), `mayatk/tests` on `sys.path`: `import run_tests as r; r.MayaTestRunner().run_tests(['core_utils'])` |

Runner notes: the console shows non-passing modules + SUMMARY + `SLOWEST MODULES` (`--full-results`: all); the badge only updates on a full `--all`; `--jobs N` runs chunks concurrently — drop to 1 if a run stalls at init (FlexLM reclaim after a killed mayapy).

## Tool panels — tentacle's

Every tool's panel is tentacle's (`ui/tools/<tool>.ui` + one shared Slots class in `slots/tools/<tool>.py`; [CODE_STANDARD](../m3trik/docs/design/CODE_STANDARD.md) §3, §14). mayatk holds each tool's API half (its operations and record rows) and no UI: no `.ui`, no `*Slots` class. A scene call the panel makes is a method on the tool's class or its host facade (`SequencerHost`, `ManifestHost`, `BridgeHost`), named as blendertk names it. `MayaUiHandler` registers no UI source of its own; it wraps Maya's native menus and names `sb.tk`.

**Host bindings**: a mayatk class keeping its own name for a shared pythontk class (`SceneDataSidecar`, `WorkspaceMap`, `CurtainMesh`, `ProbePlacement`) configures it (its host adapter, class attributes) and adds Maya-only methods; it never overrides a shared method (CODE_STANDARD §0; `check_dcc_twins.py` `HOST_BINDINGS`).

See [CHANGELOG.md](CHANGELOG.md) for history.
