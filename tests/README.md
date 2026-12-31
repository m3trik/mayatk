# mayatk Test Suite

Run mayatk's suites in a Maya of the tooling's own, and write a new one.

## Before you start

- **Never a Maya a person opened** ([AGENTS.md](../AGENTS.md)): a run uses fresh `mayapy` processes, and its GUI
  pass launches a new, hidden Maya; with `--reuse`, mayapys this tooling launched and keeps. Nothing here connects to a
  command port: what answers on one is a person's session.
- **A Maya install.** `mayapy` comes from `--mayapy`, else `MAYATK_MAYAPY`, else the newest install, else `PATH`. The
  GUI pass needs `mayatk` importable by the runner's own Python (the repo roots on `PYTHONPATH`).
- **`MAYATK_TEST_ASSETS`** for the extended suites' scene assets; unset, they skip.

| Path | What | How it runs |
|:---|:---|:---|
| `tests/test_*.py` | the main suite, one module per production module | `run_tests.py`, found by glob |
| `tests/extended/` | tests that need real scene assets | `run_tests.py --extended` |
| `tests/mock_tests/` | `maya.cmds` mocked, no Maya | `python -m pytest tests/mock_tests/ -q` |
| `tests/*_live_e2e.py` | live checks that need Blender and a Maya license, minutes each: `scene_import_live_e2e.py` (Blender to Maya), `scene_roundtrip_live_e2e.py` (the `.ma`, `.blend`, `.ma`, `.blend` fixed point) | by hand; never found |
| `tests/temp_tests/` | scratch: repro, probe and verify scripts | ad hoc; a run's start removes what sat untouched for `TestSandbox.SCRATCH_DAYS` unless the folder's `.keep` names it |
| `tests/test_assets/` | fixture files | read-only inputs |

## Steps

**Run the suites:**

```powershell
python run_tests.py                          # the default core modules
python run_tests.py core_utils components    # named modules (the test_ prefix optional)
python run_tests.py edit_utils -k mirror     # only tests whose id matches
python run_tests.py --all                    # every module, mock_tests/ too
python run_tests.py --all --extended         # and extended/
python run_tests.py --reuse                  # headless chunks in a kept mayapy (a fresh run is the reference)
python run_tests.py --list                   # the modules it finds
python run_tests.py --dry-run                # check names and paths, run nothing
python run_tests.py --help                   # every flag
```

Modules run headless under `mayapy` in chunks (`--chunk-size`, `--jobs`), each in a fresh process, since one long
standalone session gathers native state and crashes. A module listed in `GUI_REQUIRED`, or one that crashes or hangs
headless (`--module-timeout`), is deferred to one GUI pass at the end, in a new Maya
(`--no-gui-pass` skips it; `--show` shows it, and `--keep-maya` shows it and leaves it open until you close it). Both
paths run the same harness, `_suite_driver.py`.

**The static checks**, no Maya session: `test_static_analysis.py` (pyflakes over `mayatk/`, skipped without
pyflakes); `check_cmds_syntax.py` (every `cmds.*` and `mel.eval` command and flag against Maya's registry, needs
`mayapy`; `test_cmds_syntax.py` runs it in a full run); `check_cmds_naming.py` (naming pitfalls in `cmds` use, needs
`mayapy`).

**Write a test** on a base class from `base_test.py`:

```python
import maya.cmds as cmds
from base_test import MayaTkTestCase

class TestSomething(MayaTkTestCase):
    def test_basic_behavior(self):
        cube = cmds.polyCube(name="test_cube")[0]
        self.assertNodeExists(cube)
```

| Base | For |
|:---|:---|
| `MayaTkTestCase` | anything that touches the scene: a new scene in `setUp` (the driver also resets between modules). `assertMoves(original)`: objects still move as `AnimUtils.get_motion_check` read them |
| `QuickTestCase` | tests that need no clean scene |
| `skipUnlessExtended` | a test behind `MAYATK_EXTENDED_TESTS=1`, which `--extended` sets |
| `skipIfBatch` | a test that runs only in the GUI pass |
| `asset_path()` | a scene asset under `MAYATK_TEST_ASSETS`; a folder's `legacy_aliases.json` (`TestAssets.ALIASES_FILE`, kept with the private fixtures) resolves the old names of files being renamed |

One test file per production module, found with no registration; `maya.cmds` only, no `pymel`. A test that writes
project files opens a project of its own under its temp folder (`cmds.workspace(path, openWorkspace=True)`, restored
through `addCleanup`, the temp delete registered first so it runs last), never the active one.

**Probe by hand** ([CODE_STANDARD §9](../../m3trik/docs/design/CODE_STANDARD.md#9-tests)):

- A probe launches its own Maya and is run by whoever is debugging.
- A one-off `mayapy` script leaves through `ptk.ProcessExit.hard_exit`: `os._exit` still runs Maya's faulting DLL
  detach, which files a crash dump and an `untitled[Recovered]` scene. A GUI Maya's `-command` script leaves the same
  way: after `os._exit(0)` a hidden Maya sat in its own exit until its launcher's timeout.
- A probe that needs a window runs in a Maya of its own: `ptk.PythonConsole.run_in` over
  `mtk.MayaWindowSceneFiles.operation_host()`, hidden unless `show=True`. One that waits on Maya's events (a playback,
  a panel's timers) holds a `QtCore.QEventLoop` until it is done, since Maya ends with the script.
- A panel probe that edits widgets sandboxes first: launch with `MAYA_SKIP_USERSETUP_PY=1` and call
  `uitk.testing.TestSandbox.activate()` before opening the panel.
- A visual or material claim needs pixels: grab the widget (`viewport().grab()`), or playblast with a marker object
  in frame so the image's orientation reads.

## Check it worked

- **The results** append to `test_results_<pid>.txt` in the run's own folder,
  `<temp root>/mayatk_runs/mayatk_runs_<tag>/` (`MayaTestRunner.run_dir`), kept `RUN_DAYS` and then swept.
- **Each module ends** PASS, FAIL or LOAD ERROR, or NATIVE CRASH, TIMEOUT or DEFERRED (not run).
- **The badge** in `docs/README.md` moves only on a full `--all` run where every module ran.
- **Only a Maya whose PID your run logged** (`Maya launched (PID: N)`) is yours. After an aborted run, confirm nothing
  it started is left before the next, and report any other Maya rather than closing it.

## Links

- [blendertk's test suite](https://github.com/m3trik/blendertk/blob/main/tests/README.md), whose suites mirror these.
