# !/usr/bin/python
# coding=utf-8
"""MayaTk in-session suite driver.

Executes a list of test modules inside a live Maya session and appends one
result block per module to ``config["results_file"]``.  Owned by
``run_tests.py`` — both of its execution paths load this exact file:

- Headless (default): ``mayapy _suite_driver.py <config.json>`` per chunk;
  ``__main__`` initializes ``maya.standalone`` first.
- Headless, reused (``--reuse``): :func:`run_job` per chunk, called in a
  mayapy pythontk's ``SessionOperationHost`` keeps between runs.
- GUI: a small script imports this module in a whole Maya of the run's own (or in
  the Maya whose Script Editor runs it) and calls :func:`run_suite`.

The driver only APPENDS module blocks; the orchestrator owns the results
header and the final SUMMARY.  Progress markers (``INIT_DONE`` / ``STARTED``
/ ``FINISHED`` / ``DONE``) stream to ``config["progress_file"]`` so the
orchestrator can attribute native crashes to a module and resume the
remaining modules in a fresh process.

Config keys:
    modules (list[str]):    Ordered test module names (``test_*``).
    module_paths (dict):    name -> absolute file path.
    results_file (str):     File to append per-module result blocks to.
    progress_file (str):    Marker stream (optional).
    temp_dir (str):         Scratch dir for sandboxes (optional).
    extended (bool):        Sets ``MAYATK_EXTENDED_TESTS=1`` for the run.
    reload (bool):          Reload pythontk/mayatk before running (only
                            meaningful in long-lived GUI sessions; fresh
                            processes skip it).
    launched (bool):        A Maya the runner launched (a mayapy chunk, a GUI
                            pass): the run's sandbox stays up for good. Absent
                            or False -- the user's own Maya -- it is up for
                            the run only (see :func:`_sandbox`).
"""

import contextlib
import functools
import importlib.util
import io
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
SCRIPTS_ROOT = TEST_DIR.parents[1]

# Final line appended to the results file when every module has run —
# run_tests.py polls for it (and strips it when merging chunk files).
SUITE_COMPLETE_MARKER = "# SUITE COMPLETE"

# Real Maya modules snapshotted before each test module and restored after,
# so a test that mocks sys.modules can't poison later modules.  A key missing
# from the snapshot can never be restored, so the core ones are force-imported
# first (see _snapshot_real_maya_modules).
_REAL_MODULE_KEYS = (
    "maya",
    "maya.cmds",
    "maya.mel",
    "maya.OpenMaya",
    "maya.OpenMayaUI",
    "maya.api",
    "maya.api.OpenMaya",
    "maya.api.OpenMayaAnim",
    "maya.utils",
    "maya.app",
)

_sandbox_store = None  # shots-prefs sandbox (a session store); cleaned as a chunk ends (os._exit skips atexit)
_qapp = None


class _TeeStream:
    """Stand in for ``sys.stdout`` / ``sys.stderr``, recording as it passes text on.

    ``unittest`` reports through the stream it bound at construction, so its own
    output never needed this -- but a bare ``print()``, or the
    ``traceback.print_exc()`` of an exception the product swallowed, goes to the
    real console and was absent from the results file, which is the only
    artifact that outlives the run. A failure whose sole explanation was printed
    therefore reached the reader as a bare assertion diff.

    Delegates anything it does not define to the real stream, so product code
    asking ``isatty()`` mid-test does not raise, and swallows the cp1252
    ``UnicodeEncodeError`` the console raises on an em-dash rather than letting
    one glyph abort the module.

    ``pythontk`` carries the canonical version of this (``ptk.TeeStream``), and
    the pythontk / tentacle / uitk runners all use it. This module deliberately
    does NOT: its GUI entry point is a generated script that exec's it and calls
    ``run_suite`` directly, WITHOUT the ``_ensure_sys_path`` that puts the
    ecosystem packages on the path (see run_tests.py's driver template), so an
    import here would rest on whatever the host session happens to have. Every
    module in the run would fail together if that assumption ever broke, which
    is too much to stake on a 30-line helper. ``run_tests.py``'s own copy, for
    the LAUNCHER's output, stays for the same reason in reverse: it runs before
    any of that path setup exists.
    """

    def __init__(self, stream, buffer):
        self._stream = stream
        self._buffer = buffer

    def write(self, text):
        self._buffer.write(text)
        try:
            self._stream.write(text)
        except UnicodeEncodeError:
            encoding = getattr(self._stream, "encoding", None) or "ascii"
            self._stream.write(text.encode(encoding, "replace").decode(encoding))
        except Exception:
            pass
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _reconfigure_streams():
    """Degrade unicode gracefully on cp1252 consoles (see run_tests.py)."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass


def _ensure_sys_path():
    """Add the test dirs and ecosystem package roots to sys.path."""
    paths = [
        str(TEST_DIR),
        str(TEST_DIR / "extended"),
        str(TEST_DIR / "mock_tests"),
        str(SCRIPTS_ROOT),
        *(
            str(SCRIPTS_ROOT / pkg)
            for pkg in ("mayatk", "pythontk", "uitk", "tentacle")
        ),
    ]
    for p in paths:
        if p not in sys.path:
            sys.path.insert(0, p)


def _progress(progress_file, marker):
    """Append a flushed marker line to the progress stream."""
    if not progress_file:
        return
    try:
        with open(progress_file, "a", encoding="utf-8") as f:
            f.write(marker + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        pass


def _append_results(results_file, text):
    with open(results_file, "a", encoding="utf-8") as f:
        f.write(text)


def _reload_packages():
    """Reload pythontk + mayatk (long-lived GUI sessions only)."""
    try:
        from pythontk import ModuleReloader

        reloader = ModuleReloader(include_submodules=True)
        import pythontk

        reloader.reload(pythontk)
        import mayatk

        reloaded = reloader.reload(mayatk)
        print(f"[ModuleReloader] Reloaded pythontk + {len(reloaded)} mayatk modules")
        # Force base_test to re-import against the reloaded packages.
        sys.modules.pop("base_test", None)
    except Exception as e:
        cleared = [k for k in list(sys.modules) if "mayatk" in k.lower()]
        for k in cleared:
            del sys.modules[k]
        print(
            f"[Fallback] Reloader failed ({e}); cleared {len(cleared)} cached mayatk modules"
        )


@contextlib.contextmanager
def _sandbox(launched):
    """Process-level isolation for the whole run: no real browser launch or
    trash, one throwaway temp root, and uitk's QSettings and preset stores
    redirected into that root (``uitk.testing.TestSandbox``).

    A panel a test builds persists its widget state through QSettings, and
    with pythontk's guards alone every run wrote it into the developer's live
    store (measured 2026-10-04: a GUI pass of ``test_articulated_rig_panel``
    rewrote ``articulated_rig`` under ``HKCU\\Software\\uitk\\shared\\switchboard``).

    For good in a Maya the runner *launched*. For the run only in the user's
    own (the in-session harness, ``--reuse``): ``activated()`` puts every guard
    back on the way out, an exception included, where a permanent sandbox left
    their session refusing browser launches and writing its settings, presets
    and temp files into a root deleted when Maya exits. Entered before any
    module loads -- a store built earlier keeps the real class.

    Without uitk (a minimal env) the run keeps pythontk's guards, and says so.
    Yields the sandbox class, for :meth:`~pythontk.TestSandbox.rearm` after a
    reload.
    """
    with contextlib.ExitStack() as stack:
        try:
            from uitk.testing import TestSandbox

            if launched:
                qsettings_dir, _presets_dir = TestSandbox.activate()
            else:
                qsettings_dir, _presets_dir = stack.enter_context(
                    TestSandbox.activated()
                )
            print(f"[Sandbox] uitk settings -> {qsettings_dir}")
        except Exception as e:
            print(
                f"[Sandbox] uitk settings sandbox unavailable ({e}); "
                "pythontk's guards only"
            )
            from pythontk.core_utils.test_sandbox import TestSandbox

            if launched:
                TestSandbox.activate()
            else:
                stack.enter_context(TestSandbox.activated())
        yield TestSandbox


@contextlib.contextmanager
def _session_state_kept(launched):
    """In the user's own Maya, give back what the per-module reset takes down.

    :func:`_reset_session_globals` disables every FBX export producer and
    stager, the explicit auto-takes and the active ShotStore before each
    module; in the in-session harness those are the USER's, and their next
    export after a run lost its shot takes. Read before the run (and before
    any reload, so these are their own class objects) and put back after it,
    an exception included, with ``MAYATK_EXTENDED_TESTS``. Not restorable,
    and so not restored: the FBX plug-in's export and take options
    (``FBXResetExport`` has no full getter) and mayatk's script jobs.
    A Maya the runner *launched* is left as the reset left it.
    """
    if launched:
        yield
        return
    env = os.environ.get("MAYATK_EXTENDED_TESTS")
    fbx = shots = None
    try:
        from mayatk.env_utils.fbx_utils import FbxUtils

        fbx = (
            FbxUtils,
            set(FbxUtils._session_producers),
            dict(FbxUtils._session_stagers),
            FbxUtils._explicit_auto_takes,
        )
    except Exception:  # a test env without the fbx module
        pass
    try:
        from mayatk.anim_utils.shots._shots import ShotStore

        shots = (ShotStore, ShotStore._active, ShotStore._auto_export_disabled)
    except Exception:
        pass
    try:
        yield
    finally:
        if env is None:
            os.environ.pop("MAYATK_EXTENDED_TESTS", None)
        else:
            os.environ["MAYATK_EXTENDED_TESTS"] = env
        if fbx is not None:
            cls, producers, stagers, explicit = fbx
            try:
                cls._session_producers.clear()
                cls._session_producers.update(producers)
                cls._session_stagers.clear()
                cls._session_stagers.update(stagers)
                cls._explicit_auto_takes = explicit
                cls._sync_auto_export_hook()
            except Exception as e:
                print(f"[Sandbox] export hooks not restored: {e}")
        if shots is not None:
            cls, active, disabled = shots
            if active is None:
                cls.clear_active()
            else:
                cls.set_active(active)
            cls._auto_export_disabled = disabled


@contextlib.contextmanager
def _sandbox_shots_prefs(temp_dir):
    """Redirect ShotStore prefs writes away from the user's cloud-synced store
    for the run, and give the override back on the way out -- in the user's own
    Maya (the in-session harness) their prefs would otherwise go on landing in
    a folder deleted when Maya exits.

    Set AFTER any reload so the override lands on the final class object.
    """
    global _sandbox_store
    store = previous = None
    try:
        import pythontk as ptk
        from pythontk.core_utils.engines.shots.shot_model import ShotStore

        # A session store: removed at exit (the mayapy path also as its chunk
        # ends, since os._exit skips atexit). In the run's own folder (temp_dir),
        # what a crashed chunk left goes with that folder, RUN_DAYS on.
        _sandbox_store = ptk.TempArtifacts("shots_prefs_test", policy="session", dir=temp_dir or None)
        sandbox = _sandbox_store.dir_path()
        previous = ShotStore._prefs_dir_override
        ShotStore._prefs_dir_override = sandbox
        store = ShotStore
        print(f"[Sandbox] shots prefs -> {sandbox}")
    except Exception as e:
        print(f"[Sandbox] shots prefs override failed: {e}")
    try:
        yield
    finally:
        if store is not None:
            store._prefs_dir_override = previous


@contextlib.contextmanager
def _sandbox_fbx_presets():
    """Point the FBX preset root at a throwaway folder for the run
    (``FbxUtils.PRESET_ROOT_ENV``), and give the name back on the way out.

    A Scene Exporter run with no preset chosen loads the shipped default
    preset, which it writes when absent and a person may edit: under Maya's
    own user app directory a test would write that file into their preset
    folder and, once they had edited it, be shaped by their edit. An
    environment name, so it outlives the module loop's purge of mayatk and a
    spawned mayapy inherits it.
    """
    name = previous = None
    try:
        import pythontk as ptk
        from mayatk.env_utils.fbx_utils import FbxUtils

        root = ptk.TempArtifacts("maya_fbx_presets", policy="session").dir_path()
        name, previous = FbxUtils.PRESET_ROOT_ENV, os.environ.get(FbxUtils.PRESET_ROOT_ENV)
        os.environ[name] = root
        print(f"[Sandbox] fbx presets -> {root}")
    except Exception as e:
        print(f"[Sandbox] fbx presets override failed: {e}")
    try:
        yield
    finally:
        if name and previous is None:
            os.environ.pop(name, None)
        elif name:
            os.environ[name] = previous


@contextlib.contextmanager
def _sandbox_workspace():
    """Run the block in a throwaway Maya project, inside the sandbox temp root,
    and reopen the project the run found on the way out.

    A tool that names no path writes into the CURRENT project: a mask into its
    sourceimages, a bake beside it. mayapy opens the user's default project and
    a GUI-pass Maya restores the one they last had open -- measured: a test
    fixture's ``untitled_EMask.png`` in a production project's sourceimages.
    Entered after ``TestSandbox.activate()``, so the store lands in the run's
    temp root and goes with it.

    The way out matters as much: the in-session harness (Script Editor,
    ``MayaTestRunner().run_tests``) runs the suite inside the USER's Maya, and
    the throwaway project left open there is deleted when Maya exits -- with
    whatever they saved into its default folders in between.

    Both ways the project is OPENED (``workspace -openWorkspace``), never set
    as File > Set Project sets one (``EnvUtils.set_current_workspace`` in a
    GUI Maya): MEL ``setProject`` writes it to the person's recent-projects
    list at once -- measured: eight runs, eight deleted ``maya_workspace_*``
    folders there and none of their projects.
    """
    previous = None
    try:
        import maya.cmds as cmds
        import pythontk as ptk
        from mayatk.env_utils._env_utils import EnvUtils

        previous = EnvUtils.workspace_root()
        root = ptk.TempArtifacts("maya_workspace", policy="session").dir_path()
        EnvUtils.create_workspace(root)
        cmds.workspace(root, openWorkspace=True)
        print(f"[Sandbox] maya workspace -> {root}")
    except Exception as e:
        print(f"[Sandbox] maya workspace override failed: {e}")
    try:
        yield
    finally:
        if previous:
            try:
                cmds.workspace(previous, openWorkspace=True)
                print(f"[Sandbox] maya workspace restored -> {previous}")
            except Exception as e:
                print(f"[Sandbox] maya workspace restore failed: {e}")


def _snapshot_real_maya_modules():
    for key in ("maya.cmds", "maya.mel", "maya.api.OpenMaya", "maya.api.OpenMayaAnim"):
        try:
            __import__(key)
        except Exception:
            pass
    return {k: sys.modules[k] for k in _REAL_MODULE_KEYS if k in sys.modules}


def _restore_real_maya_modules(snapshot):
    """Undo any sys.modules mocking a test module leaked.

    Also restores the parent-package ATTRIBUTES: ``import maya.cmds as cmds``
    resolves via ``getattr(maya, 'cmds')`` BEFORE falling back to sys.modules,
    so a leaked attribute mock would reroute every later import even after
    sys.modules is restored.
    """
    for key in _REAL_MODULE_KEYS:
        if key in snapshot:
            sys.modules[key] = snapshot[key]
        else:
            sys.modules.pop(key, None)
    for key, real_mod in snapshot.items():
        if "." in key:
            parent_name, child_name = key.rsplit(".", 1)
            parent_mod = snapshot.get(parent_name)
            if parent_mod is not None:
                setattr(parent_mod, child_name, real_mod)


_CONFTESTS = {}  # folder -> its conftest module, while what it set up stands


def _load_test_module(module_name, module_path):
    """Import a test module by path, its ``import conftest`` resolving to the
    conftest nearest its own folder -- as pytest resolves it.

    The run's ``sys.path`` holds ``tests/``, ``extended/`` and ``mock_tests/``
    (:func:`_ensure_sys_path`), ``mock_tests/`` ahead, so a root module's
    ``from conftest import ...`` loaded the MOCK conftest, which plants mocked
    ``maya`` modules unconditionally, in a real Maya.

    A conftest loads once per run, unless loading it touched the ``maya``
    modules: the loop restores those after every module
    (:func:`_restore_real_maya_modules`), so such a conftest -- the mock one --
    runs again for each module beside it, as a cached copy would leave every
    mock module after a chunk's first on the real ``maya``. Its load also
    purges mayatk: the copy :func:`_reset_session_globals` imported just
    before is bound to the real ``maya``, and the module must import mayatk
    against the mocks it planted.
    """
    folder = Path(module_path).resolve().parent
    for candidate in (folder, *folder.parents):
        conftest = candidate / "conftest.py"
        if conftest.is_file():
            module = _CONFTESTS.get(candidate)
            if module is None:
                before = [sys.modules.get(k) for k in _REAL_MODULE_KEYS]
                spec = importlib.util.spec_from_file_location("conftest", conftest)
                module = importlib.util.module_from_spec(spec)
                sys.modules["conftest"] = module
                spec.loader.exec_module(module)
                after = [sys.modules.get(k) for k in _REAL_MODULE_KEYS]
                if all(a is b for a, b in zip(after, before)):
                    _CONFTESTS[candidate] = module
                else:
                    _purge_mayatk_modules()
            sys.modules["conftest"] = module
            break
        if candidate == TEST_DIR:
            break
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    test_module = importlib.util.module_from_spec(spec)
    # Registered as an import would: unittest runs setUpModule /
    # tearDownModule only for a module it finds in sys.modules
    # (``TestSuite._handleModuleFixture``) and skipped them silently.
    sys.modules[module_name] = test_module
    spec.loader.exec_module(test_module)
    return test_module


def _purge_mayatk_modules():
    """Drop cached mayatk modules so the next test module re-imports fresh."""
    for key in [k for k in list(sys.modules) if k.startswith("mayatk")]:
        del sys.modules[key]


def _module_skip_reason(test_module):
    """The reason a test module skips ITSELF, or ``None``.

    A pytest-only suite marks the whole module (``pytestmark =
    pytest.mark.skip(reason=...)``); unittest's loader knows nothing of the
    mark, so run here the module's tests executed -- or silently no-op'd --
    and were counted as passes.  Measured 2026-08-29: ``run_tests.py
    --mocks`` printed ``test_sequencer_controller: PASS (188 tests)`` for a
    suite ``pytest -rs`` reports as SKIPPED [188].
    """
    marks = getattr(test_module, "pytestmark", None)
    if marks is None:
        return None
    if not isinstance(marks, (list, tuple)):
        marks = [marks]
    for mark in marks:
        if getattr(mark, "name", "") == "skip":
            kwargs = getattr(mark, "kwargs", {}) or {}
            args = getattr(mark, "args", ()) or ()
            return str(kwargs.get("reason") or (args[0] if args else "module-skipped"))
    return None


def _reset_session_globals():
    """Clear the process-global FBX export hooks between modules.

    ``cmds.file(new=True)`` cannot reach a registry that lives on a CLASS, and
    ``MayaTkTestCase.tearDown`` cannot either when the registration is
    DEFERRED: a ShotStore flush schedules its save with ``evalDeferred``, so
    the preparer it installs lands during a LATER test -- already inside the
    next test's baseline, where the per-test guard reads it as pre-existing
    and leaves it. Measured 2026-08-31: ``test_shot_plan`` handed
    ``['shots']`` plus auto-takes to ``test_shot_export_view``, whose
    assertions on the export view then failed in a chunk and passed alone.
    Module boundaries are where a stale hook actually does damage, and they
    are the one place no suite legitimately holds one across.
    """
    try:
        from mayatk.env_utils.fbx_utils import FbxUtils
    except Exception:  # a test env without the fbx module still runs
        return
    # A registration scheduled with evalDeferred by the module that just
    # finished lands at the next idle -- in GUI Maya that would be INSIDE the
    # next module, after this reset ran. Flush idle work first so it lands
    # here and is cleared with the rest (no-op in batch).
    try:
        import maya.utils

        maya.utils.processIdleEvents()
    except Exception:
        pass
    for key in list(FbxUtils._session_producers):
        FbxUtils.disable_export_producer(key)
    for name in list(FbxUtils._session_stagers):
        FbxUtils.unregister_export_stager(name)
    try:
        FbxUtils.disable_auto_takes()
    except Exception:
        pass
    # A module that died inside an export bracket would leave the process-wide
    # depth raised and every later hook standing down.
    try:
        FbxUtils._bracket_state()["depth"] = 0
    except Exception:
        pass
    # The plug-in's export options are process-global too: a module that set
    # ASCII (or armed a split) left every later module's write that way --
    # measured 2026-10-04, a test reading the file binary failed after
    # test_fbx_export_preparers in one chunk and passed alone. Only when the
    # plug-in is loaded: resetting must not load it.
    try:
        import maya.cmds as cmds

        if cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            FbxUtils.reset_takes()
            FbxUtils.reset_export()
    except Exception:
        pass
    # Everything this copy of mayatk registered with Maya: the manager is a
    # per-class singleton, so the next copy's instance cannot reach it.
    try:
        from mayatk.core_utils.script_job_manager import ScriptJobManager

        ScriptJobManager.reset()
    except Exception:
        pass
    # The active ShotStore is the other half of the same leak: the preparer is
    # ``ShotStore.refresh_export_view``, which republishes from whatever
    # ``_active`` happens to be.  A store left active by an earlier module has
    # no shots in THIS scene, and republishing an empty store CLEARS the export
    # channels -- which is how an export-view assertion reads None mid-run.
    try:
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        ShotStore._auto_export_disabled = False
    except Exception:
        pass


def format_totals(totals):
    return (
        f"Total: {totals['tests']} tests, {totals['failures']} failures, "
        f"{totals['errors']} errors, {totals['skipped']} skipped"
    )


def _iter_test_ids(suite):
    """Every test id in *suite*, depth first, in collection order.

    Capture this BEFORE running: ``TestSuite.run`` drops each test as it
    completes to free memory, so enumerating afterwards reports an empty suite
    no matter what happened and any comparison against it is vacuous.
    """
    for item in suite:
        # A suite that has already run holds None in place of each completed
        # test: TestSuite._removeTestAtIndex nulls the slot rather than
        # shrinking the list, so this must tolerate them -- iterating a run
        # suite would otherwise raise on None.id().
        if item is None:
            continue
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_ids(item)
        else:
            yield item.id()


#: How ``unittest`` names a fixture-level skip: ``setUpClass (pkg.mod.Class)``
#: or ``setUpModule (pkg.mod)``. The parenthesised part is the scope whose
#: tests were legitimately never started.
_FIXTURE_SKIP = re.compile(r"^setUp(?:Class|Module) \((?P<scope>[^)]+)\)$")


def _skipped_scopes(result):
    """Class/module paths whose tests unittest never started ON PURPOSE.

    A ``setUpClass`` that raises ``SkipTest`` is reported ONCE, against a
    holder named ``setUpClass (<module>.<Class>)``, and ``startTest`` is called
    for none of that class's methods -- so a collected-vs-started comparison
    sees every one of them as missing. That is the same shape as a truncation
    and must not be read as one: it is the NORMAL state of any checkout without
    the production assets some classes need. Measured 2026-09-10, a full mayatk
    run reported ``0 failures, 1 errors`` and exited 1 on nothing but
    ``TestAnimUtilsRealWorld`` skipping for a missing FBX -- which fails every
    release gate for a suite with nothing wrong with it.

    Read off the SKIP list rather than inferred, so only a scope unittest
    actually said it skipped is forgiven: a class that stopped starting tests
    for any other reason is still a truncation.
    """
    scopes = set()
    for test, _reason in getattr(result, "skipped", ()) or ():
        identify = getattr(test, "id", None)
        name = identify() if callable(identify) else str(test)
        match = _FIXTURE_SKIP.match(str(name))
        if match:
            scopes.add(match.group("scope"))
    return scopes


def _missing_tests(collected_ids, started_ids, result=None):
    """Ids collected but never STARTED -- a silently truncated module.

    Observed 2026-08-31 on ``test_sequencer``: 400 methods collected, runs
    reporting ``PASS (381 tests)`` and ``PASS (399 tests)`` at the same wall
    time, so tests were not merely failing, they never ran -- and the module
    was still counted as a pass. Comparing ids rather than counts names them.

    Extra started ids (subtests, dynamically added cases) are not a truncation
    and must not mask one, so the comparison is one-directional.

    Tests under a scope unittest reported as a FIXTURE-LEVEL skip are excluded
    (:func:`_skipped_scopes`); pass *result* to enable that. The exclusion is
    per SCOPE rather than per module, so a genuine truncation elsewhere in a
    module that also holds a skipped class is still reported.
    """
    started = set(started_ids)
    scopes = _skipped_scopes(result) if result is not None else set()
    return [
        test_id
        for test_id in collected_ids
        if test_id not in started
        and not any(test_id.startswith(f"{scope}.") for scope in scopes)
    ]


class _RecordingResult(unittest.TextTestResult):
    """A result that remembers which tests actually started.

    ``testsRun`` is a count, and a count cannot say WHICH test went missing.
    Each start is also a ``TEST <id>`` heartbeat on *progress_file*: the
    runner's stall clocks read it, so a module longer than the stall window
    (``test_sequencer`` in the GUI pass, 2026-10-10) is not taken for a hung one.
    """

    def __init__(self, *args, progress_file=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []
        self.progress_file = progress_file

    def startTest(self, test):
        self.started.append(test.id())
        _progress(self.progress_file, f"TEST {test.id()}")
        super().startTest(test)


def run_suite(config):
    """Run the configured test modules; return a totals dict.

    Appends one result block per module to ``config["results_file"]`` as it
    goes, so a native crash loses at most the in-flight module.
    """
    _ensure_sys_path()

    # Process-level isolation for the whole chunk -- no real browser launch,
    # one throwaway temp root, no live settings store -- before any module
    # allocates; in the user's own Maya, for this run only. Here rather than
    # only in conftest.py: most modules never import that file.
    with (
        _sandbox(config.get("launched")) as sandbox,
        _session_state_kept(config.get("launched")),
    ):
        if config.get("extended"):
            os.environ["MAYATK_EXTENDED_TESTS"] = "1"
        else:
            os.environ.pop("MAYATK_EXTENDED_TESTS", None)

        if config.get("reload"):
            _reload_packages()
            # The reload re-executed pythontk: its new FileUtils trashes for
            # real until the standing guards are carried over to it.
            sandbox.rearm()

        prefs = _sandbox_shots_prefs(config.get("temp_dir"))
        with prefs, _sandbox_workspace(), _sandbox_fbx_presets():
            return _run_modules(config)


def _module_suite(test_module, patterns=()):
    """Every ``TestCase`` in *test_module* as one suite; *patterns* (``-k``,
    unittest's own semantics: no ``*`` = substring of the test id) narrows it.

    A fresh loader, never ``unittest.defaultTestLoader``: a filter set on the
    shared one would stay on for every later module of the chunk.
    """
    loader = unittest.TestLoader()
    if patterns:
        loader.testNamePatterns = [p if "*" in p else f"*{p}*" for p in patterns]
    suite = unittest.TestSuite()
    for attr_name in dir(test_module):
        attr = getattr(test_module, attr_name)
        if (
            isinstance(attr, type)
            and issubclass(attr, unittest.TestCase)
            and attr is not unittest.TestCase
        ):
            suite.addTest(loader.loadTestsFromTestCase(attr))
    return suite


def _run_modules(config):
    """The module loop :func:`run_suite` runs inside its sandbox: one result
    block per module, appended as it goes, then the completion marker. Returns
    the totals dict."""
    import maya.cmds as cmds

    results_file = config["results_file"]
    progress_file = config.get("progress_file")
    module_paths = config.get("module_paths", {})
    modules = config["modules"]

    snapshot = _snapshot_real_maya_modules()
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "modules": 0}

    for module_name in modules:
        module_path = module_paths.get(module_name, str(TEST_DIR / f"{module_name}.py"))
        _progress(progress_file, f"STARTED {module_name}")
        print(f"\n{'-' * 70}\nTesting: {module_name}\n{'-' * 70}", flush=True)

        start = time.monotonic()
        # One scene reset per module; per-test resets are MayaTkTestCase.setUp's job.
        try:
            cmds.file(new=True, force=True)
        except Exception:
            pass
        _reset_session_globals()

        try:
            test_module = _load_test_module(module_name, module_path)

            skip_reason = _module_skip_reason(test_module)
            if skip_reason is not None:
                # Skips are not passes: report the module the way the runner
                # already reports a deferred GUI module, so it lands in the
                # NOT RUN section instead of padding the pass count.
                elapsed = time.monotonic() - start
                print(f"[DEFERRED] {module_name}: module-skipped -- {skip_reason}")
                totals["modules"] += 1
                _append_results(
                    results_file,
                    f"\n{module_name}: DEFERRED (module-skipped: {skip_reason}) "
                    f"[{elapsed:.1f}s]\n",
                )
            else:
                suite = _module_suite(test_module, config.get("patterns") or ())

                # Construct the runner BEFORE the redirect: TextTestRunner binds
                # sys.stderr at __init__, so this keeps its report on the real
                # console and out of `printed` -- which then holds ONLY what the
                # module itself printed, with no duplicate of the tracebacks the
                # result block already lists.
                # Ids first: the suite empties itself as it runs (see
                # _iter_test_ids), so this is the only moment the full
                # collection exists.
                collected_ids = list(_iter_test_ids(suite))
                runner = unittest.TextTestRunner(
                    verbosity=2,
                    resultclass=functools.partial(
                        _RecordingResult, progress_file=progress_file
                    ),
                )
                printed = io.StringIO()
                saved_out, saved_err = sys.stdout, sys.stderr
                sys.stdout = _TeeStream(saved_out, printed)
                sys.stderr = _TeeStream(saved_err, printed)
                try:
                    result = runner.run(suite)
                finally:
                    # In a finally: a module that dies mid-run must not leave every
                    # later module writing into a buffer nobody reads.
                    sys.stdout, sys.stderr = saved_out, saved_err
                elapsed = time.monotonic() - start

                # @skipUnlessExtended skips are an opt-in marker, not a real skip —
                # subtract them so the main run reports 0 skipped.
                extended_skips = [
                    (t, r) for (t, r) in result.skipped if "Extended test" in r
                ]
                real_skipped = [
                    (t, r) for (t, r) in result.skipped if "Extended test" not in r
                ]
                real_run = result.testsRun - len(extended_skips)

                # A module that ran fewer tests than it collected is NOT a
                # pass, whatever `wasSuccessful` says: the tests that never
                # started cannot have an opinion. Name them, so the next run
                # has something reproducible instead of a count that moved.
                missing = _missing_tests(
                    collected_ids, getattr(result, "started", []), result
                )
                # ONE number, used by the block and the totals alike: counting
                # the truncation only into the totals left a module printing
                # "Errors: 0" while the suite total said 1, and the
                # orchestrator parses those blocks.
                # An UNEXPECTED SUCCESS is a fixed defect nobody was told about:
                # `wasSuccessful` already fails the module for it, but the block
                # printed "Errors: 0" beside that FAIL and the orchestrator parses
                # these blocks -- the same mismatch the truncation count above was
                # added to close. Counted and named here for the same reason.
                unexpected = list(getattr(result, "unexpectedSuccesses", []) or [])
                error_count = (
                    len(result.errors) + (1 if missing else 0) + len(unexpected)
                )
                if unexpected:
                    names = ", ".join(str(t).split(" ")[0] for t in unexpected[:8])
                    note = (
                        f"UNEXPECTED SUCCESS: {len(unexpected)} test(s) marked "
                        f"expectedFailure now PASS ({names}). The defect is fixed -- "
                        "delete the decorator and keep the assertion, or the suite "
                        "goes on guarding a hole that is no longer there."
                    )
                    _append_results(results_file, f"\n  [ERROR] {note}\n")
                    print(f"[ERROR] {module_name}: {note}", flush=True)
                if missing:
                    shown = ", ".join(m.rsplit(".", 1)[-1] for m in missing[:8])
                    if len(missing) > 8:
                        shown += f", +{len(missing) - 8} more"
                    truncation = (
                        f"SILENT TRUNCATION: collected {len(collected_ids)} test(s), "
                        f"{len(missing)} never started ({shown}). Reported as a "
                        "failure because an unrun test cannot pass."
                    )
                    _append_results(results_file, f"\n  [ERROR] {truncation}\n")
                    print(f"[ERROR] {module_name}: {truncation}", flush=True)

                totals["tests"] += real_run
                totals["failures"] += len(result.failures)
                totals["errors"] += error_count
                totals["skipped"] += len(real_skipped)
                totals["modules"] += 1

                status = "PASS" if (result.wasSuccessful() and not missing) else "FAIL"
                block = [
                    f"\n{module_name}: {status} [{elapsed:.1f}s]\n",
                    f"  Tests: {real_run}, Failures: {len(result.failures)}, "
                    f"Errors: {error_count}, Skipped: {len(real_skipped)}",
                ]
                if extended_skips:
                    block.append(f", Extended-deferred: {len(extended_skips)}")
                block.append("\n")
                for test, trace in result.failures:
                    block.append(f"\n  FAILURE: {test}\n  {trace}\n")
                for test, trace in result.errors:
                    block.append(f"\n  ERROR: {test}\n  {trace}\n")
                for test, reason in real_skipped:
                    block.append(f"  SKIP: {test} | {reason}\n")
                # Only on failure, and only the tail: a passing module's chatter
                # would bury the report (the full suite is 5000+ tests), while a
                # failing one's last words are usually the explanation.
                if not result.wasSuccessful():
                    tail = printed.getvalue().strip().splitlines()[-40:]
                    if tail:
                        block.append("\n  CAPTURED OUTPUT (tail):\n")
                        block.extend(f"    {ln}\n" for ln in tail)
                _append_results(results_file, "".join(block))

        except Exception as e:
            elapsed = time.monotonic() - start
            print(f"[ERROR] Error loading {module_name}: {e}")
            totals["modules"] += 1
            _append_results(
                results_file,
                f"\n{module_name}: LOAD ERROR [{elapsed:.1f}s]\n  {e}\n",
            )
        finally:
            # On the copy that is about to be purged: its OpenMaya callbacks
            # and scriptJobs would otherwise outlive it and run its stale
            # registries on every later export (measured 2026-09-05: a hook
            # armed by test_sequencer minted data_export inside the RizomUV
            # bridge's bracket six modules later).
            _reset_session_globals()
            _restore_real_maya_modules(snapshot)
            _purge_mayatk_modules()
            sys.modules.pop(module_name, None)

        _progress(progress_file, f"FINISHED {module_name}")

    _append_results(
        results_file, f"\n{SUITE_COMPLETE_MARKER} ({totals['modules']} modules)\n"
    )
    return totals


def _run_chunk(config):
    """One chunk, Maya's standalone session already up: the markers around
    :func:`run_suite`, its totals printed and returned."""
    progress_file = config.get("progress_file")
    _progress(progress_file, "INIT_DONE")

    # Some test modules construct Qt widgets; give them an application object.
    global _qapp
    try:
        from qtpy import QtWidgets

        if QtWidgets.QApplication.instance() is None:
            _qapp = QtWidgets.QApplication([])
    except Exception:
        pass

    totals = run_suite(config)
    _progress(progress_file, "DONE")
    print("MAYATK_CHUNK_RESULT:" + json.dumps(totals), flush=True)

    if _sandbox_store is not None:
        _sandbox_store.cleanup()
    return totals


def run_job(config: str, log: str = "") -> dict:
    """Run one chunk in a mayapy the runner keeps (``run_tests.py --reuse``).

    The call pythontk's ``SessionOperationHost`` makes for each chunk, in a
    mayapy whose standalone session its ``MayaSceneFiles`` started: the chunk
    a fresh mayapy runs from ``main``, but the process stays for the next
    one, so nothing here exits. The instance imports this module, mayatk and
    the test modules afresh for every chunk (the session reloads the mayatk
    checkout), so each chunk runs the code as it is on disk.

    Parameters:
        config: The chunk's config file (see the module docstring).
        log: A file the chunk's output also goes to, as a fresh chunk's does.

    Returns:
        The chunk's totals: tests, failures, errors, skipped, modules.
    """
    with open(config, encoding="utf-8") as f:
        settings = json.load(f)
    _reconfigure_streams()
    if not log:
        return _run_chunk(settings)
    # Line-buffered: a chunk that crashes leaves its last lines in the log.
    with open(log, "a", encoding="utf-8", errors="replace", buffering=1) as handle:
        saved_out, saved_err = sys.stdout, sys.stderr
        sys.stdout = _TeeStream(saved_out, handle)
        sys.stderr = _TeeStream(saved_err, handle)
        try:
            return _run_chunk(settings)
        finally:
            sys.stdout, sys.stderr = saved_out, saved_err


def main(argv):
    if len(argv) < 2:
        print("Usage: mayapy _suite_driver.py <config.json>")
        return 2

    with open(argv[1], encoding="utf-8") as f:
        config = json.load(f)

    _reconfigure_streams()

    # Initialize standalone only if we aren't already inside a Maya session.
    try:
        import maya.cmds as cmds

        cmds.about(version=True)
    except Exception:
        import maya.standalone

        maya.standalone.initialize(name="python")

    totals = _run_chunk(config)
    sys.stdout.flush()
    sys.stderr.flush()
    code = 0 if (totals["failures"] == 0 and totals["errors"] == 0) else 1
    # Hard-exit: standalone teardown (scriptJob/OpenMaya callbacks, stacked
    # native libs) segfaults at interpreter shutdown, which would masquerade
    # as a mid-run crash.  Results are already on disk.
    #
    # ``os._exit`` is NOT that exit on Windows: it routes to ``ExitProcess``,
    # which still runs every DLL's ``DLL_PROCESS_DETACH`` -- and Maya's own
    # static destructors fault there, so each chunk filed a crash minidump AND
    # an ``untitled[Recovered-...].ma`` on an ordinary GREEN exit.  Measured
    # 2026-09-10 under mayapy with the same status either way: os._exit -> one
    # dump + one recovery scene, TerminateProcess -> neither.  One day of test
    # running left 28 dumps and 7 recovery files in the system temp dir, and a
    # backlog entry was opened reading that litter as live-session crashes.
    #
    # Imported HERE, not at module scope, and guarded: only the headless
    # ``__main__`` path reaches main(), and run_tests.py pins PYTHONPATH to the
    # ecosystem roots for it.  The GUI entry point exec's this module and calls
    # run_suite() directly without that path setup, so it never arrives here --
    # and a missing pythontk must not take down a run that already finished.
    try:
        from pythontk import ProcessExit
    except Exception:
        os._exit(code)
    ProcessExit.hard_exit(code)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
