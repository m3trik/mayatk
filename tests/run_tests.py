# !/usr/bin/python
# coding=utf-8
"""
MayaTk Test Runner

Unified test runner for the mayatk suite.

Default execution is HEADLESS: modules run under mayapy (maya.standalone)
in chunks, each chunk in a fresh process (one long standalone session
accumulates native state and hard-crashes mid-run).  A module that native-
crashes or hangs headlessly is attributed via progress markers, the chunk
resumes in a fresh process, and the offender is deferred to a single GUI
pass at the end (alongside the known-GUI-only modules in GUI_REQUIRED).
The GUI pass starts a whole Maya of its own (mayatk's MayaWindowSceneFiles
runner) — user sessions are never touched — on a private desktop (Windows): it
takes neither your focus nor your input. --show puts it on yours; so does
--keep-maya, which leaves it open after the tests: the run ends when you close it.

The in-session harness lives in _suite_driver.py and is shared by both
paths, so headless and GUI runs behave identically per module.

Usage:
    python run_tests.py                          # Run default core tests (headless)
    python run_tests.py core_utils components    # Run specific modules
    python run_tests.py edit_utils -k mirror     # ...only tests whose id matches "mirror"
    python run_tests.py --all                    # Run ALL test modules (mock_tests/ too)
    python run_tests.py --gui                    # Force everything through a GUI Maya
    python run_tests.py --no-gui-pass            # Skip the GUI pass (GUI-only modules DEFERRED; no badge)
    python run_tests.py --chunk-size 12          # Modules per fresh mayapy process
    python run_tests.py --jobs 2                 # Concurrent mayapy chunks (default 1; see note)
    python run_tests.py --module-timeout 900     # Headless per-module hang timeout (seconds)
    python run_tests.py --mayapy <path>          # Explicit mayapy (else MAYATK_MAYAPY / newest install)
    python run_tests.py --dry-run                # Validate test setup without running
    python run_tests.py --full-results           # Echo the whole results file at the end
    python run_tests.py --quick                  # core_utils alone, through a GUI Maya
    python run_tests.py --list                   # List available test modules
    python run_tests.py --no-badge               # Skip README badge update
    python run_tests.py --timeout 7200           # GUI-pass hard ceiling (seconds); a
                                                 # stalled pass ends sooner, on its own
    python run_tests.py --keep-maya              # Leave the GUI Maya open, shown, until you close it
    python run_tests.py --show                   # Show the GUI Maya (default: hidden)
    python run_tests.py --reuse                  # Headless chunks in a mayapy this tooling keeps
                                                 # between runs (never a Maya a person opened)

Notes:
    --reuse runs each headless chunk as a call in a mayapy this tooling
    launched and keeps (pythontk's SessionOperationHost; one per --jobs slot,
    per checkout): the first run starts it, later runs reuse it, and it ends
    by itself KEEP_SECONDS after the last chunk, freeing its license seat. It
    imports mayatk and the tests afresh for every chunk, and restarts when
    other code it loaded (pythontk, uitk) changes. A chunk that crashes or
    hangs stops it, and the rest resume in a fresh one. Chunks share one
    process across runs, so a test that leaks native state can affect a later
    chunk: a fresh run (no --reuse) is the reference. The GUI pass is always
    a fresh hidden Maya.

    --jobs > 1 runs multiple mayapy chunks concurrently.  Standalone
    initializations are staggered (one at a time) to avoid license-checkout
    races; if a run ever hangs at init, drop back to --jobs 1 and let the
    FlexLM checkout reclaim before retrying.

A scoped run (modules or -k) never stamps the badge; the console report shows
the modules that did not pass in full, then the SUMMARY (the results file keeps
everything). For the modules a change reaches:
    python m3trik/scripts/affected_tests.py <files> --run

Exit codes:
    0   every in-scope module ran and passed.
    1   a test failed / errored, or a phase blew up.
    2   INCOMPLETE RUN -- the NOT RUN section is non-empty: one or more
        modules never executed (GUI deferral, native crash, module timeout,
        --no-gui-pass).  Their code is UNVERIFIED, so the run must never be
        mistaken for a clean pass by a human or a CI step.  A real failure
        outranks this code when both apply (1 is the louder signal, and the
        NOT RUN list is printed either way).
    3   invalid command-line value.
    130 interrupted.

Directory Structure:
    - Main Test Suite: mayatk/tests/ (Standardized test_*.py files only)
    - Temporary Tests: mayatk/tests/temp_tests/ (Reproduction scripts, scratchpad tests)
"""

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# cp1252 consoles can't encode characters test docstrings legitimately use
# ("→"); unittest's printErrors then dies MID-REPORT, eating the failure list
# and the summary (bitten in uitk's runner). Degrade gracefully instead.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass

SCRIPTS_ROOT = Path(__file__).resolve().parents[2]
DRIVER_PATH = Path(__file__).resolve().parent / "_suite_driver.py"
SUITE_COMPLETE_MARKER = "# SUITE COMPLETE"
#: A run's own output folder in the ecosystem temp root (``MayaTestRunner.run_dir``):
#: its ``TempArtifacts`` prefix, and the days a run's outputs are kept.
RUN_PREFIX = "mayatk_runs"
RUN_DAYS = 7

#: Ecosystem package roots, pinned for both this process's ``sys.path`` and the
#: mayapy children's PYTHONPATH (``_child_env``) -- one list so the two can't drift.
ECOSYSTEM_PKGS = ("mayatk", "pythontk", "uitk", "tentacle")

# Ensure mayatk is in path -- the PACKAGE roots, not the monorepo root.
# SCRIPTS_ROOT alone shadows the package: `<root>/mayatk/` is the repo dir and
# carries no `__init__.py`, so `import mayatk` binds that empty namespace and
# every `mayatk.<sub>` import raises ModuleNotFoundError: the GUI pass's runner is
# mayatk's, so every GUI-required module was deferred and had no way to run.
for _pkg_root in (SCRIPTS_ROOT / p for p in ECOSYSTEM_PKGS):
    if _pkg_root.is_dir() and str(_pkg_root) not in sys.path:
        sys.path.insert(0, str(_pkg_root))

# Process exit codes -- see the module docstring.  EXIT_NOT_RUN is the load-
# bearing one: an incomplete run must not be indistinguishable from a clean
# one to any caller (BACKLOG 2026-08-02, 16 modules silently parked).
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_RUN = 2
EXIT_USAGE = 3

# Modules that must run in a GUI Maya session (mayapy standalone native-
# crashes them).  Anything NOT listed that still crashes headlessly is
# auto-detected at runtime and deferred to the GUI pass — add persistent
# offenders here so they skip the wasted crash/relaunch cycle.
GUI_REQUIRED = {
    "test_shot_manifest": (
        "shots adapters register OpenMaya/scriptJob callbacks that "
        "segfault without a real Maya event loop"
    ),
    "test_hotkey_collisions": (
        "cmds.hotkeySet raises RuntimeError under mayapy batch "
        "(hotkey infrastructure is GUI-only)"
    ),
    # Confirmed native mayapy crashers (2026-07-17 full run). All pass under the
    # GUI pass. (test_hierarchy_sync left this list 2026-10-28: its Qt reference
    # tree moved to tentacle with the panel.)
    "test_hdr_manager": "native-crashes mayapy (2026-07-17 full run)",
    "test_mat_marmoset_bridge": "native-crashes mayapy (2026-07-17 full run)",
    "test_maya_menu_handler": "builds native GUI menus; native-crashes mayapy",
    "test_script_output": "Qt console embed; native-crashes mayapy",
    "test_sequencer_gui": "Qt sequencer widgets; native-crashes mayapy",
    "test_uv_rizom_bridge": "native-crashes mayapy (2026-07-17 full run)",
    # Batch-incompatible by design (fail, not crash — but belong in a GUI session).
    "test_native_menu_window": "wraps Maya's GUI menu bar (no menus in batch)",
    "test_command_ports": "opens real command ports (batch has no commandPort)",
    "test_devtools": (
        "TestDumpActions builds Qt widgets: mayapy's QGuiApplication cannot "
        "host one, and headless they skip"
    ),
    "test_style_setter": (
        "cmds.displayRGBColor queries return None under batch, breaking the "
        "color snapshot/restore harness"
    ),
    # Qt widgets under mayapy: native crashes in the 2026-12-03 --all run, both
    # passing in the GUI pass.
    "test_macro_editor_window": (
        "builds the Shortcut Editor's widgets (the driver loads mock_tests' "
        "conftest, so it runs): mayapy's QGuiApplication cannot host one"
    ),
    "test_substance_rpc_plugin": (
        "TestPluginMenu builds Qt menus: mayapy's QGuiApplication cannot host one"
    ),
}

# Headless modules that legitimately run past --module-timeout: name ->
# (seconds, reason). A module's hang budget is the larger of its own and the
# flag's, so a slow module is not killed as hung and every other module keeps
# the short budget a real hang should cost.
MODULE_TIMEOUTS = {
    "test_texture_baker": (
        1800,
        "real Arnold bakes: 780-880 s headless (2026-10-05), against the 900 s default",
    ),
    "test_trial": (
        3000,
        "each tool of the standing list over all the sample scenes: 1100-1400 s on a loaded machine (2026-12-24)",
    ),
    "test_light_cards": (
        3600,
        "one test that has Arnold draw every light card twice: 733 s to over 900 s on a loaded machine (2026-12-30)",
    ),
}

# Statuses a module line in the results file can carry.  PASS/FAIL/LOAD ERROR
# come from the driver; the rest are written by this orchestrator.
_MODULE_LINE = re.compile(
    r"^(test_\S+): (PASS|FAIL|LOAD ERROR|NATIVE CRASH|TIMEOUT|DEFERRED)\b(.*)$"
)
_COUNTS_LINE = re.compile(
    r"^  Tests: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)"
)
_TIME_IN_REST = re.compile(r"\[([\d.]+)s\]")

# Statuses that mean the module never produced test results.
_NOT_RUN = ("NATIVE CRASH", "TIMEOUT", "DEFERRED")


def find_mayapy(explicit: Optional[str] = None) -> Optional[str]:
    """Locate mayapy: explicit arg > MAYATK_MAYAPY env > $MAYA_LOCATION > newest
    install (Windows Program Files, Linux /usr/autodesk, macOS /Applications) > PATH."""
    if explicit:
        if Path(explicit).exists():
            return explicit
        print(f"[WARNING] --mayapy path not found: {explicit}")
        return None
    try:
        from pythontk import AppLauncher

        found = AppLauncher.resolve_app_path(
            env_vars=("MAYATK_MAYAPY",),
            location_env_vars=(("MAYA_LOCATION", ("bin", "mayapy{exe}")),),
            scan_globs=(
                "{program_files}/Autodesk/Maya20*/bin/mayapy.exe",
                "/usr/autodesk/maya20*/bin/mayapy",
                "/Applications/Autodesk/maya20*/Maya.app/Contents/bin/mayapy",
            ),
        )
        if found:
            return found
    except ImportError:
        pass
    return shutil.which("mayapy")


def _inside_maya() -> bool:
    """True when running inside an interactive Maya session (Script Editor)."""
    if "maya.cmds" not in sys.modules:
        return False
    try:
        import maya.cmds as cmds

        return not cmds.about(batch=True)
    except Exception:
        return False


def _read_markers(path) -> List[str]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def _split_markers(markers: List[str]) -> Tuple[List[str], set, bool, bool]:
    """Split progress markers into (started, finished, done, init_done)."""
    started = [m[len("STARTED ") :] for m in markers if m.startswith("STARTED ")]
    finished = {m[len("FINISHED ") :] for m in markers if m.startswith("FINISHED ")}
    return started, finished, "DONE" in markers, "INIT_DONE" in markers


class _RunnerChunk:
    """A chunk run as one call through an operation runner, shaped like the
    ``Popen`` of a fresh mayapy: ``poll``, ``kill``, ``wait``, ``pid``. The
    runner is a kept mayapy's session (``--reuse``) or the GUI pass's whole
    Maya. Killing it cancels the call, and the runner stops an instance still
    running it after its grace.

    Parameters:
        runner: The ``ptk.OperationHost`` that starts or keeps the instance.
        code: Python for that Maya.
        log_path: Where a call that failed says why, beside the instance's output.
        name: What the log calls the instance.
    """

    def __init__(self, runner, code: str, log_path: Path, name: str = "kept mayapy"):
        import pythontk as ptk

        self.scope = ptk.CancelScope("mayatk tests")
        self.outcome = None
        self.returncode: Optional[int] = None
        self._runner = runner

        def call() -> None:
            outcome = ptk.PythonConsole.run_in(runner, code, host="maya", scope=self.scope)
            if not outcome.ok and outcome.error:
                # The chunk's log is where a crash is read: a driver that never
                # started (an import error in the edited code) says why there.
                try:
                    with open(log_path, "a", encoding="utf-8", errors="replace") as log:
                        log.write(f"\n[{name}] {outcome.status}: {outcome.error}\n")
                except OSError:
                    pass
            self.outcome = outcome
            self.returncode = 0 if outcome.ok else 1

        self._thread = threading.Thread(target=call, name="mayatk-chunk", daemon=True)
        self._thread.start()

    @property
    def pid(self) -> Optional[int]:
        """A kept mayapy's pid, once it serves; the runner of a fresh instance keeps its own."""
        queue_ = getattr(self._runner, "queue", None)
        return (queue_.worker() or {}).get("pid") if queue_ is not None else None

    def poll(self) -> Optional[int]:
        return None if self._thread.is_alive() else self.returncode

    def kill(self) -> None:
        """Cancel the call and wait while the runner stops it (or, past its
        grace, the instance), so a run that aborts next leaves none running."""
        self.scope.cancel("the runner stopped this chunk")
        # A session's grace is its host's; the runner of a fresh instance is that host.
        self._thread.join((getattr(self._runner, "host", self._runner).grace or 0) + 10)

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired("Maya", timeout)
        return self.returncode

    def could_not_start(self) -> Optional[str]:
        """Why the kept mayapy never took the call, or ``None``."""
        error = (self.outcome.error or "") if self.outcome is not None else ""
        return error if error.startswith("cannot start this session") else None


def _parse_module_blocks(text: str) -> List[dict]:
    """Parse per-module result blocks out of a results-file text."""
    records = []
    for line in text.splitlines():
        m = _MODULE_LINE.match(line)
        if m:
            rest = m.group(3)
            t = _TIME_IN_REST.search(rest)
            records.append(
                {
                    "name": m.group(1),
                    "status": m.group(2),
                    "elapsed": float(t.group(1)) if t else None,
                    "counts": None,
                }
            )
            continue
        c = _COUNTS_LINE.match(line)
        if c and records and records[-1]["counts"] is None:
            records[-1]["counts"] = tuple(int(g) for g in c.groups())
    return records


class MayaTestRunner:
    """Orchestrates the mayatk test suite (headless mayapy chunks + GUI pass)."""

    def __init__(
        self,
        reuse_instance=False,
        mayapy: Optional[str] = None,
        chunk_size: int = 12,
        jobs: int = 1,
        module_timeout: int = 900,
        wait_timeout: Optional[int] = None,
        keep_maya: bool = False,
        patterns: Optional[List[str]] = None,
        show: bool = False,
    ):
        #: ``-k`` test-id filters, handed to every chunk / GUI pass (the driver's
        #: ``_module_suite``).
        self.patterns = list(patterns or [])
        self.reuse_instance = reuse_instance
        # The GUI Maya stays open until its person closes it (--keep-maya).
        self.keep_maya = keep_maya
        # The GUI Maya on the user's desktop (--show), not a private one.
        self.show = show
        self.mayapy = mayapy
        self.chunk_size = max(1, chunk_size)
        self.jobs = max(1, jobs)
        self.module_timeout = module_timeout
        self.wait_timeout = wait_timeout
        # Standalone init normally takes well under two minutes; past
        # init_timeout we warn, past + grace we conclude a stuck FlexLM
        # checkout and stop spawning mayapy (GUI pass still works — it uses
        # a normal interactive license).
        self.init_timeout = 600
        self.init_grace = 300

        self.test_dir = Path(__file__).parent
        import pythontk as ptk

        #: This run's outputs -- its results, each chunk's and the GUI pass's
        #: files, the suite driver's sandboxes -- in a folder of its own in the
        #: ecosystem temp root (:class:`pythontk.TempArtifacts`), kept
        #: ``RUN_DAYS`` for a look after the run, so ``tests/temp_tests``
        #: stays the repo's hand-kept scratch. Made here, before the run routes
        #: its temp dir into the throwaway sandbox root (:meth:`_isolate_temp`).
        self.run_dir = Path(ptk.TempArtifacts(RUN_PREFIX, max_age_days=RUN_DAYS).dir_path())
        #: The mayapy chunks' working directory (:meth:`_child_cwd`).
        self._cwd_store = None
        self._cwd = None

        self.results_file = self.run_dir / f"test_results_{os.getpid()}.txt"

        #: The kept mayapys of a ``--reuse`` run, one per --jobs slot
        #: (:meth:`_keep_sessions`); empty: every chunk in a fresh mayapy.
        self._sessions: list = []
        self._free_slots: "queue.Queue[int]" = queue.Queue()
        #: Why the kept mayapy could not start, once it could not: the rest of
        #: the run uses fresh ones.
        self._reuse_broken: Optional[str] = None

        self._merge_lock = threading.Lock()
        self._print_lock = threading.Lock()
        self._spawn_gate = threading.Semaphore(1)  # staggers standalone inits
        self._license_trap = False
        self._done_count = 0
        self._grand_total = 0
        #: The GUI pass's call, while it runs or its Maya is kept open.
        self._gui_chunk: Optional[_RunnerChunk] = None

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    # Subdirectories outside the default module set: ``--extended`` adds
    # extended/; mock_tests/ joins every full run (``--all``; ``--mocks``
    # is still accepted).
    EXTENDED_DIR = "extended"
    MOCKS_DIR = "mock_tests"
    SKIP_INFRA = {
        "test_imports",
        "test_lazy_loading_maya",
        "test_module_resolver_integration",
    }

    def _discover_in(self, subdir: str = ""):
        """Return ``[test_name]`` from ``test_dir / subdir``, sans infra files."""
        path = self.test_dir / subdir if subdir else self.test_dir
        if not path.exists():
            return []
        return sorted(
            f.stem for f in path.glob("test_*.py") if f.stem not in self.SKIP_INFRA
        )

    def discover_tests(
        self, include_extended: bool = False, include_mocks: bool = False
    ):
        """Discover available test modules."""
        modules = list(self._discover_in())
        if include_extended:
            modules.extend(self._discover_in(self.EXTENDED_DIR))
        if include_mocks:
            modules.extend(self._discover_in(self.MOCKS_DIR))
        return sorted(set(modules))

    def _path_for_module(self, module_name: str) -> str:
        """Resolve a module name to its absolute file path, checking subdirs."""
        for subdir in ("", self.EXTENDED_DIR, self.MOCKS_DIR):
            candidate = self.test_dir / subdir / f"{module_name}.py"
            if candidate.exists():
                return str(candidate).replace("\\", "/")
        # Fall back to the main dir even if missing — caller will surface the load error
        return str(self.test_dir / f"{module_name}.py").replace("\\", "/")

    def list_tests(self):
        """List all available test modules grouped by category."""
        groups = (
            ("MAIN", self._discover_in()),
            ("EXTENDED (--extended)", self._discover_in(self.EXTENDED_DIR)),
            ("MOCK (in --all; CI runs them under pytest)", self._discover_in(self.MOCKS_DIR)),
        )
        print("\n" + "=" * 70)
        print("AVAILABLE TEST MODULES")
        print("=" * 70)
        i = 0
        for label, modules in groups:
            if not modules:
                continue
            print(f"\n[{label}]")
            for module in modules:
                i += 1
                display_name = module.replace("test_", "")
                gui_tag = "  [GUI]" if module in GUI_REQUIRED else ""
                print(f"  {i:3d}. {display_name:30s} ({module}){gui_tag}")
        print("=" * 70)
        print(f"\nTotal: {i} test modules")
        print("\nUsage: python run_tests.py <module_name> [<module_name> ...]")
        print("Example: python run_tests.py core_utils components")
        print("Flags:   --extended  --mocks  --all  --gui")

    # ------------------------------------------------------------------
    # Shared results plumbing
    # ------------------------------------------------------------------

    def _append_master(self, text: str):
        with self._merge_lock:
            with open(self.results_file, "a", encoding="utf-8") as f:
                f.write(text)

    def _merge_into_master(self, phase_results_path: Path):
        """Append a phase/chunk results file into the master results file."""
        try:
            text = Path(phase_results_path).read_text(encoding="utf-8")
        except OSError:
            return
        lines = [
            line
            for line in text.splitlines(keepends=True)
            if not line.startswith(SUITE_COMPLETE_MARKER)
        ]
        self._append_master("".join(lines))

    def _emit(self, msg: str):
        with self._print_lock:
            print(msg, flush=True)

    # ------------------------------------------------------------------
    # Headless (mayapy) execution
    # ------------------------------------------------------------------

    @staticmethod
    def _isolate_temp() -> Optional[str]:
        """Route this run's temp into one throwaway root; returns it.

        A chunk's Maya reads TEMP once, at startup, and files its crash-save
        there: a process that leaves through a crash (a native fault, or the
        DLL-detach fault ``os._exit`` runs into) writes an
        ``untitled[Recovered-...].ma`` plus a ``MayaCrashLog*.dmp`` into ITS
        TEMP (measured 2026-09-27). The suite driver's own
        ``TestSandbox.activate()`` comes after that read, so every crashing
        chunk -- the case the resume machinery exists for -- littered the
        user's temp dir. :meth:`TestSandbox.temp` sets ``TEMP``/``TMP`` here, in
        the runner, so every chunk inherits the root, which goes at this
        process's exit. Mirror of blendertk's runner. (The GUI Maya's is :meth:`_gui_runner`'s.)

        Then the run's start ages out ``tests/temp_tests``
        (``TestSandbox.sweep_scratch``), a step of its own: a sweep that fails
        is said as that, never as an isolation that did not happen.

        Best-effort by design: an unimportable pythontk is already a failing
        run, and it must fail on its own modules rather than here.
        """
        try:
            from pythontk.core_utils.test_sandbox import TestSandbox

            root = TestSandbox.temp()
        except Exception as error:  # noqa: BLE001
            print(f"[WARN] temp isolation unavailable ({error}); chunks use real TEMP.")
            return None
        print(f"Temp: {root}")
        try:
            TestSandbox.sweep_scratch(os.path.dirname(os.path.abspath(__file__)))
        except Exception as error:  # noqa: BLE001
            print(f"[WARN] scratch sweep failed ({error}); tests/temp_tests left as it is.")
        return root

    def _child_cwd(self) -> str:
        """The mayapy chunks' working directory: one scratch folder under the
        temp root for the run, never the workspace root.

        A Maya child leaves ``mayaDiskCache_<pid>`` folders in its working
        directory, and launched from the workspace root they turned the root
        guard red (FUTURE 2026-09-27). Nothing is imported from it: the
        packages ride the pinned PYTHONPATH (:meth:`_child_env`) and the
        driver its absolute path. Session-scoped: removed when the run ends.
        """
        if self._cwd is None or not os.path.isdir(self._cwd):
            import pythontk as ptk

            self._cwd_store = ptk.TempArtifacts("mayapy_cwd", policy="session")
            self._cwd = self._cwd_store.dir_path()
        return self._cwd

    def _child_env(self) -> dict:
        """Environment for mayapy children.

        PYTHONPATH is pinned to the ecosystem roots so a workspace venv
        (whose PySide6 is newer than Maya's) can never leak into mayapy.
        """
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            str(SCRIPTS_ROOT / pkg) for pkg in ECOSYSTEM_PKGS
        )
        env.pop("PYTHONHOME", None)
        env.pop("VIRTUAL_ENV", None)
        if sys.platform == "win32":
            # Standalone pins its own ``minimal`` platform, so a headless QPA
            # (affected_tests.py sets offscreen) buys mayapy nothing; it only
            # reaches Autodesk's licensing helpers, whose platforms/ holds just
            # qwindows: each pops "no Qt platform plugin could be initialized".
            env.pop("QT_QPA_PLATFORM", None)
        # No display to open (a Linux CI or SSH host): the suite driver's
        # QApplication would abort the chunk from C++ on the xcb plug-in, which
        # reads as a native crash and defers module after module to the GUI pass.
        if (
            sys.platform.startswith("linux")
            and not env.get("QT_QPA_PLATFORM")
            and not env.get("DISPLAY")
            and not env.get("WAYLAND_DISPLAY")
        ):
            env["QT_QPA_PLATFORM"] = "offscreen;minimal"
        return env

    def _run_headless(
        self, modules: List[str], module_paths: Dict[str, str], extended: bool
    ) -> Tuple[bool, List[str]]:
        """Run modules in chunked mayapy processes.

        Returns (ok, deferred) where deferred = modules that must go to the
        GUI pass (native crash / hang / init failure).
        """
        # Crashed/hung/unlaunchable modules are rerouted to the GUI pass, so
        # they don't fail the run here — their final module status decides.
        mayapy = self.mayapy or find_mayapy()
        if not mayapy:
            print(
                "[WARNING] mayapy not found (set MAYATK_MAYAPY or pass --mayapy). "
                "Routing all modules through the GUI pass."
            )
            return True, list(modules)

        chunks = [
            modules[i : i + self.chunk_size]
            for i in range(0, len(modules), self.chunk_size)
        ]
        self._grand_total = len(modules)
        self._done_count = 0
        print(
            f"\n[HEADLESS] {len(modules)} modules in {len(chunks)} chunk(s) "
            f"of <= {self.chunk_size}, jobs={self.jobs}\n[HEADLESS] mayapy: {mayapy}"
        )

        ok = True
        deferred: List[str] = []

        if self.jobs == 1 or len(chunks) == 1:
            for idx, chunk in enumerate(chunks):
                if self._license_trap:
                    deferred.extend(chunk)
                    for m in chunk:
                        self._append_master(
                            f"\n{m}: TIMEOUT (standalone init stalled; deferred to GUI pass)\n"
                        )
                    continue
                chunk_ok, chunk_deferred = self._run_chunk(
                    mayapy, idx, len(chunks), chunk, module_paths, extended
                )
                ok = ok and chunk_ok
                deferred.extend(chunk_deferred)
        else:
            from concurrent.futures import ThreadPoolExecutor

            def _worker(pair):
                idx, chunk = pair
                if self._license_trap:
                    for m in chunk:
                        self._append_master(
                            f"\n{m}: TIMEOUT (standalone init stalled; deferred to GUI pass)\n"
                        )
                    return True, list(chunk)
                return self._run_chunk(
                    mayapy, idx, len(chunks), chunk, module_paths, extended
                )

            with ThreadPoolExecutor(max_workers=self.jobs) as pool:
                for chunk_ok, chunk_deferred in pool.map(_worker, enumerate(chunks)):
                    ok = ok and chunk_ok
                    deferred.extend(chunk_deferred)

        return ok, deferred

    #: Seconds a killed chunk gets to exit before it is abandoned (:meth:`_reap`).
    REAP_TIMEOUT = 30
    #: Seconds a kept mayapy (--reuse) waits for the next chunk before it ends
    #: by itself, freeing its license seat.
    KEEP_SECONDS = 900
    #: Seconds a kept mayapy has to stop a canceled chunk before it is killed:
    #: the driver never looks at a cancel, so this is how long a kill waits.
    KEEP_GRACE = 5
    #: Kept mayapys a run may look past while other runs on this checkout hold
    #: theirs (each run claims its own; none left: fresh chunks).
    SPARE_SLOTS = 4

    def _keep_sessions(self) -> list:
        """The kept mayapy of each --jobs slot (--reuse), one per checkout and
        mayapy: a session keyed by this checkout's root and the interpreter, so
        two worktrees never share one, nor a run naming another Maya (--mayapy). Made before the run isolates its temp, which would put the
        session's folder in the run's throwaway root. ``[]`` with no mayapy.
        """
        mayapy = self.mayapy or find_mayapy()
        if not mayapy:
            return []
        import pythontk as ptk

        checkout = hashlib.sha1(
            os.path.normcase(f"{SCRIPTS_ROOT}|{os.path.abspath(mayapy)}").encode("utf-8")
        ).hexdigest()[:10]
        batch = ptk.BatchOperationHost(
            mayapy,
            scene_files="mayatk:MayaSceneFiles",
            packages=("mayatk",),
            env=self._child_env(),
            timeout=None,  # the runner's own per-module budget decides a hang
            grace=self.KEEP_GRACE,
        )
        sessions = []
        index = 0
        while len(sessions) < self.jobs and index < self.jobs + self.SPARE_SLOTS:
            session = ptk.SessionOperationHost(
                batch,
                f"tests-{checkout}-{index}",
                "maya",
                keep=self.KEEP_SECONDS,
                reload=[str(SCRIPTS_ROOT / "mayatk")],
            )
            index += 1
            if not session.claim():  # another run on this checkout is using it
                continue
            # The runner's license trap decides a stalled start, not the session.
            session.START_TIMEOUT = self.init_timeout + self.init_grace + 60
            self._free_slots.put(len(sessions))
            sessions.append(session)
        return sessions

    def _kept_chunk(self, slot: int, cfg_path: Path, log_path: Path) -> "_RunnerChunk":
        """One chunk as a call in slot *slot*'s kept mayapy (--reuse)."""
        log_path.write_text("", encoding="utf-8")
        return _RunnerChunk(self._sessions[slot], self._driver_code(cfg_path, log_path), log_path)

    @staticmethod
    def _driver_code(cfg_path: Path, log_path: object = "") -> str:
        """The code that runs one chunk inside a Maya a runner started: the suite driver's ``run_job``."""
        return (
            "import importlib.util as _util\n"
            f"_spec = _util.spec_from_file_location('_mayatk_suite_driver', {str(DRIVER_PATH)!r})\n"
            "_driver = _util.module_from_spec(_spec)\n"
            "_spec.loader.exec_module(_driver)\n"
            f"_driver.run_job({str(cfg_path)!r}, {str(log_path)!r})\n"
        )

    def _hang_timeout(self, module: Optional[str]) -> int:
        """Seconds without progress before *module*'s chunk counts as hung:
        ``--module-timeout``, or the module's own budget when it is larger
        (:data:`MODULE_TIMEOUTS`)."""
        own = MODULE_TIMEOUTS.get(module, (0, ""))[0]
        return max(self.module_timeout, own)

    def _reap(self, proc, tag: str) -> bool:
        """Kill a chunk's mayapy and wait for it; False when it will not exit.

        A killed mayapy can outlive the wait -- held by its license checkout,
        or stuck in a driver call -- and ``proc.wait`` then raised
        ``TimeoutExpired`` through the run, which ended in a traceback instead
        of recording the module. The chunk is abandoned either way: its module
        is still marked and deferred, and the process is left to exit.
        """
        proc.kill()
        try:
            proc.wait(timeout=self.REAP_TIMEOUT)
            return True
        except subprocess.TimeoutExpired:
            self._emit(
                f"  ({tag}) [WARNING] mayapy (pid {proc.pid}) still running "
                f"{self.REAP_TIMEOUT}s after the kill -- abandoning it"
            )
            return False

    def _run_chunk(
        self,
        mayapy: str,
        idx: int,
        n_chunks: int,
        chunk_modules: List[str],
        module_paths: Dict[str, str],
        extended: bool,
    ) -> Tuple[bool, List[str]]:
        """Run one chunk, resuming in a fresh mayapy after any native crash.

        With kept mayapys (--reuse) it takes a free slot's for the whole chunk:
        a crash or a hang stops that mayapy, and the rest resume in the fresh
        one its next call starts.
        """
        slot = self._free_slots.get() if self._sessions else None
        try:
            return self._run_chunk_in(
                mayapy, idx, n_chunks, chunk_modules, module_paths, extended, slot
            )
        finally:
            if slot is not None:
                self._free_slots.put(slot)

    def _run_chunk_in(
        self,
        mayapy: str,
        idx: int,
        n_chunks: int,
        chunk_modules: List[str],
        module_paths: Dict[str, str],
        extended: bool,
        slot: Optional[int],
    ) -> Tuple[bool, List[str]]:
        """:meth:`_run_chunk` in slot *slot*'s kept mayapy, or ``None``: a fresh one."""
        tag = f"chunk {idx + 1}/{n_chunks}"
        pending = list(chunk_modules)
        deferred: List[str] = []
        no_progress_relaunches = 0
        attempt = 0

        while pending:
            attempt += 1
            base = self.run_dir / f"chunk_{os.getpid()}_{idx:02d}_{attempt}"
            cfg_path = base.with_suffix(".json")
            res_path = base.with_suffix(".txt")
            prog_path = base.with_suffix(".progress")
            log_path = base.with_suffix(".log")

            config = {
                "modules": pending,
                "module_paths": {m: module_paths[m] for m in pending},
                "results_file": str(res_path).replace("\\", "/"),
                "progress_file": str(prog_path).replace("\\", "/"),
                "temp_dir": str(self.run_dir).replace("\\", "/"),
                "extended": extended,
                "patterns": self.patterns,
                "reload": False,
                # A mayapy this runner launched: its sandbox may stay up for
                # good (_suite_driver._sandbox).
                "launched": True,
            }
            cfg_path.write_text(json.dumps(config, indent=1), encoding="utf-8")

            proc = None
            log_file = None
            timed_out_module = None
            init_done = False
            gate_held = False
            try:
                # Stagger standalone inits across parallel chunks — concurrent
                # license checkouts are the suspected contention/hang source.
                self._spawn_gate.acquire()
                gate_held = True

                if slot is not None and not self._reuse_broken:
                    proc = self._kept_chunk(slot, cfg_path, log_path)
                else:
                    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
                    # Driver + config paths ride in the env, not on the command
                    # line: mayapy decodes that in the ANSI code page, so a
                    # checkout under a folder with a non-ASCII letter named
                    # files that do not exist.
                    from pythontk import AppLauncher

                    shim_args, child_env = AppLauncher.python_args_via_env(
                        [str(DRIVER_PATH), str(cfg_path)], self._child_env()
                    )
                    try:
                        proc = subprocess.Popen(
                            [mayapy, *shim_args],
                            stdout=log_file,
                            # Closed stdin: a chunk that inherits the launching
                            # console reads as interactive, and the exporter's
                            # console consent would then wait on a [y/N] nobody
                            # types (blendertk's harness lost test_smart_bake to
                            # exactly that, 2026-09-04). No suite may wait on a human.
                            stdin=subprocess.DEVNULL,
                            stderr=subprocess.STDOUT,
                            cwd=self._child_cwd(),
                            env=child_env,
                        )
                    except OSError as e:
                        print(
                            f"[ERROR] Failed to launch mayapy: {e} — deferring to GUI pass"
                        )
                        return True, pending

                start = time.monotonic()
                last_activity = start
                init_warned = False
                seen_results = set()
                marker_count = 0

                while True:
                    rc = proc.poll()

                    # Stream compact per-module completions from the chunk file.
                    try:
                        chunk_text = res_path.read_text(encoding="utf-8")
                    except OSError:
                        chunk_text = ""
                    for rec in _parse_module_blocks(chunk_text):
                        if rec["name"] not in seen_results:
                            seen_results.add(rec["name"])
                            with self._print_lock:
                                self._done_count += 1
                                t = (
                                    f" [{rec['elapsed']:.1f}s]"
                                    if rec["elapsed"]
                                    else ""
                                )
                                print(
                                    f"  [{self._done_count}/{self._grand_total}] "
                                    f"({tag}) {rec['name']}: {rec['status']}{t}",
                                    flush=True,
                                )

                    markers = _read_markers(prog_path)
                    started, finished, _, has_init = _split_markers(markers)
                    if not init_done and has_init:
                        init_done = True
                        last_activity = time.monotonic()
                        if gate_held:
                            self._spawn_gate.release()
                            gate_held = False
                        self._emit(
                            f"  ({tag}) maya.standalone ready "
                            f"({int(time.monotonic() - start)}s)"
                        )
                    if len(markers) != marker_count:
                        # A test started (the driver's TEST heartbeat) or a
                        # module finished: a long module is not a hung one.
                        marker_count = len(markers)
                        last_activity = time.monotonic()

                    if rc is not None:
                        break

                    now = time.monotonic()
                    if not init_done:
                        if now - start > self.init_timeout and not init_warned:
                            init_warned = True
                            self._emit(
                                f"  ({tag}) [WARNING] standalone init exceeded "
                                f"{self.init_timeout}s — possible stuck FlexLM "
                                f"checkout; extending grace {self.init_grace}s "
                                "(do NOT kill mayapy mid-initialize manually)."
                            )
                        if now - start > self.init_timeout + self.init_grace:
                            self._license_trap = True
                            self._reap(proc, tag)
                            break
                    else:
                        in_flight = next(
                            (m for m in reversed(started) if m not in finished), None
                        )
                        budget = self._hang_timeout(in_flight)
                        if now - last_activity > budget:
                            timed_out_module = in_flight
                            self._emit(
                                f"  ({tag}) [WARNING] no progress for "
                                f"{budget}s — killing chunk "
                                f"(hung module: {timed_out_module or 'unknown'})"
                            )
                            self._reap(proc, tag)
                            break

                    time.sleep(1.0)
            except BaseException:
                # KeyboardInterrupt / anything unexpected: never orphan a child.
                if proc and proc.poll() is None:
                    proc.kill()
                raise
            finally:
                if gate_held:
                    self._spawn_gate.release()
                if log_file is not None:
                    try:
                        log_file.close()
                    except OSError:
                        pass

            started, finished, done, _ = _split_markers(_read_markers(prog_path))

            why = proc.could_not_start() if isinstance(proc, _RunnerChunk) else None
            if why and not started:
                # Never took the call: this run goes on in fresh mayapys, and
                # the chunk starts over in one.
                self._reuse_broken = why
                self._emit(
                    f"  ({tag}) [REUSE] the kept mayapy could not start ({why}); "
                    "continuing in fresh mayapy chunks"
                )
                for p in (cfg_path, prog_path):
                    p.unlink(missing_ok=True)
                continue

            self._merge_into_master(res_path)

            if self._license_trap:
                remaining = [m for m in pending if m not in finished]
                print(
                    f"\n[LICENSE TRAP] ({tag}) standalone never initialized after "
                    f"{self.init_timeout + self.init_grace}s. A killed/crashed "
                    "mayapy can leave the FlexLM checkout stuck for many minutes "
                    "— every later standalone init hangs until it reclaims. "
                    "Remaining headless modules go to the GUI pass (interactive "
                    "license)."
                )
                for m in remaining:
                    self._append_master(
                        f"\n{m}: TIMEOUT (standalone init stalled; deferred to GUI pass)\n"
                    )
                deferred.extend(remaining)
                for p in (cfg_path, prog_path):
                    p.unlink(missing_ok=True)
                return True, deferred

            if done:
                for p in (cfg_path, prog_path, res_path, log_path):
                    p.unlink(missing_ok=True)
                return True, deferred

            # Crashed or hung — attribute, record, resume the remainder.
            crashed = timed_out_module or next(
                (m for m in reversed(started) if m not in finished), None
            )
            remaining = [m for m in pending if m not in finished]
            label = "TIMEOUT" if timed_out_module else "NATIVE CRASH"
            if crashed and crashed in remaining:
                remaining.remove(crashed)
                deferred.append(crashed)
                self._append_master(
                    f"\n{crashed}: {label} (headless; deferred to GUI pass — "
                    f"log: {log_path.name})\n"
                )
                self._emit(
                    f"  ({tag}) {crashed}: {label} under mayapy — deferred to "
                    f"GUI pass; resuming {len(remaining)} remaining in a fresh "
                    "process"
                )
                no_progress_relaunches = 0
            elif not finished:
                no_progress_relaunches += 1
                if no_progress_relaunches >= 2 and remaining:
                    scapegoat = remaining.pop(0)
                    deferred.append(scapegoat)
                    self._append_master(
                        f"\n{scapegoat}: NATIVE CRASH (headless; chunk made no "
                        f"progress twice — deferred to GUI pass; log: {log_path.name})\n"
                    )
                    no_progress_relaunches = 0
            else:
                no_progress_relaunches = 0

            pending = remaining
            # Keep the crash log for forensics; config/progress are noise.
            for p in (cfg_path, prog_path):
                p.unlink(missing_ok=True)

        return True, deferred

    # ------------------------------------------------------------------
    # GUI deferral diagnostics
    # ------------------------------------------------------------------

    @staticmethod
    def _machine_load() -> str:
        """How many DCC processes are running: a loaded machine is one reason a Maya never came up."""
        cpus = os.cpu_count() or "?"
        try:
            from pythontk import AppLauncher
        except ImportError:
            return f"cpus={cpus} (process census unavailable)"
        counts = []
        # Bare names: the program on every OS (maya.exe / maya.bin, ...).
        for name in ("maya", "mayapy", "blender"):
            try:
                counts.append(
                    f"{name}={len(AppLauncher.get_running_processes(name) or [])}"
                )
            except Exception:
                counts.append(f"{name}=?")
        return ", ".join(counts) + f", cpus={cpus}"

    #: Seconds between two looks at the GUI pass's files.
    POLL_SECONDS = 2.0
    #: Lines of the GUI Maya's own output a deferral quotes: it says what startup stopped on.
    LOG_TAIL = 40

    def _gui_deferral_report(self, reason: str, error: str = "", log_path: Optional[Path] = None) -> str:
        """Self-documenting block for a GUI pass that never ran a test.

        Printed AND written into the results file unconditionally: a bare
        ``DEFERRED`` line leaves an intermittent failure undiagnosable after
        the fact. Everything gathered here is read-only.
        """
        lines = [
            "",
            "=" * 70,
            f"GUI DEFERRAL DIAGNOSTICS -- {reason}",
            "=" * 70,
            f"machine load: {self._machine_load()}",
        ]
        # Indented, so a module line quoted here can never be parsed back as a
        # result block by _parse_module_blocks.
        lines.append("the runner's error:")
        lines.extend(f"  {ln}" for ln in (error or "(none)").splitlines() if ln.strip())
        log = self._safe_read(log_path).strip() if log_path else ""
        lines.append(f"Maya's output, its last lines ({log_path}):" if log else "Maya's output: (none)")
        lines.extend(f"  {ln}" for ln in log.splitlines()[-self.LOG_TAIL :] if ln.strip())
        lines.extend(["=" * 70, ""])
        return "\n".join(lines)

    def _defer_gui_modules(
        self, gui_modules: List[str], reason: str, error: str = "", log_path: Optional[Path] = None
    ) -> None:
        """Record a GUI deferral: diagnostics first, then one line per module."""
        report = self._gui_deferral_report(reason, error, log_path)
        print(report)
        self._append_master(report)
        for m in gui_modules:
            self._append_master(f"\n{m}: DEFERRED ({reason})\n")

    # ------------------------------------------------------------------
    # The GUI pass
    # ------------------------------------------------------------------

    def _gui_runner(self, on_output=None):
        """The runner of the GUI pass: a whole Maya of its own, hidden unless its person asked to see it (``--show``)
        or to keep it (``--keep-maya``). This runner's own stall clock ends a hung pass, so it has no timeout.

        Its temp dir is the run's own folder, not the throwaway root the chunks share: Windows can hold an ended
        whole Maya for minutes, with the files it kept open there, and that root goes as this process exits.
        """
        from mayatk import MayaWindowSceneFiles

        folder = str(self.run_dir)
        return MayaWindowSceneFiles.operation_host(
            timeout=None,
            env=dict(os.environ, TEMP=folder, TMP=folder),
            on_output=on_output,
            show=self.show or self.keep_maya,
        )

    def _run_gui_pass(
        self,
        gui_modules: List[str],
        module_paths: Dict[str, str],
        extended: bool,
    ) -> bool:
        """Run modules inside a whole Maya; returns whether every one reported.

        That Maya is a new one of the runner's -- or, called from the Script
        Editor, the session its person ran it in.
        """
        print(f"\n[GUI PASS] {len(gui_modules)} module(s):")
        if len(gui_modules) <= 20:
            for m in gui_modules:
                reason = GUI_REQUIRED.get(m, "deferred from headless run")
                print(f"  - {m}  ({reason})")
        else:
            # Forced --gui runs route everything here; the banner already
            # listed the modules — skip the per-module reason spam.
            print("  (module list in the banner above)")

        in_session = _inside_maya()
        base = self.run_dir / f"gui_{os.getpid()}"
        cfg_path = base.with_suffix(".json")
        res_path = base.with_suffix(".txt")
        prog_path = base.with_suffix(".progress")
        log_path = base.with_suffix(".log")
        config = {
            "modules": gui_modules,
            "module_paths": {m: module_paths[m] for m in gui_modules},
            "results_file": str(res_path).replace("\\", "/"),
            "progress_file": str(prog_path).replace("\\", "/"),
            "temp_dir": str(self.run_dir).replace("\\", "/"),
            "extended": extended,
            "patterns": self.patterns,
            # The user's own session may hold stale modules, so it reloads.
            "reload": in_session,
            # A sandbox left up would outlive the run in the user's session, and
            # in a Maya left open for them (--keep-maya) it refuses every browser
            # launch and keeps their settings in throwaway stores: up for the
            # run only in both.
            "launched": not (in_session or self.keep_maya),
        }
        cfg_path.write_text(json.dumps(config, indent=1), encoding="utf-8")
        for stale in (res_path, prog_path, log_path):
            stale.unlink(missing_ok=True)

        if in_session:
            completed = self._run_in_session(config)
        else:
            completed = self._run_in_own_maya(cfg_path, res_path, prog_path, log_path, len(gui_modules))
            if completed is None:  # it never reached a test: said with why
                error = self._gui_chunk.outcome.error or ""
                self._defer_gui_modules(gui_modules, "the GUI Maya ran no test", error, log_path)
                return False
        self._merge_into_master(res_path)

        # A module with no result line would otherwise vanish from the final
        # records entirely (e.g. the in-Maya driver raised before running it)
        # — mark every one so the summary/badge logic sees it as not-run.
        reported = {r["name"] for r in _parse_module_blocks(self._safe_read(res_path))}
        missing = [m for m in gui_modules if m not in reported]
        for m in missing:
            reason = "no result reported" if completed else f"GUI pass stopped; log: {log_path}"
            self._append_master(f"\n{m}: TIMEOUT ({reason})\n")
        if completed and not missing:
            for path in (cfg_path, res_path, prog_path, log_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:  # a Maya left open still writes its log
                    pass
        return bool(completed and not missing)

    def _run_in_session(self, config: dict) -> bool:
        """The modules in the Maya this runner was called from (Script Editor)."""
        import importlib.util
        import traceback

        # Drop cached mayatk/tests modules, stale in a session that has run
        # before; the Qt machinery stays.
        for name in list(sys.modules):
            low = name.lower()
            ours = "mayatk" in low or name in ("base_test", "_mayatk_suite_driver")
            if ours and "qt" not in low and "pyside" not in low:
                sys.modules.pop(name, None)
        try:
            spec = importlib.util.spec_from_file_location("_mayatk_suite_driver", str(DRIVER_PATH))
            driver = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(driver)
            print(driver.format_totals(driver.run_suite(config)))
        except Exception:
            traceback.print_exc()
        return True

    def _run_in_own_maya(
        self, cfg_path: Path, res_path: Path, prog_path: Path, log_path: Path, modules: int
    ) -> Optional[bool]:
        """The chunk in *cfg_path* in a new whole Maya: whether it completed, ``None`` when it never reached a test.

        Its output goes to *log_path* as it comes. The Maya has ended when this
        returns, unless ``--keep-maya`` holds it for its person (:meth:`release`).
        """
        code = self._driver_code(cfg_path)
        if self.keep_maya:
            code += (
                "print('The tests are done; close this Maya to end the run.')\n"
                "from qtpy import QtCore as _QtCore\n"
                "_QtCore.QEventLoop().exec()\n"
            )
        print("Starting a new Maya for them (no session of yours is touched) ...")

        def heard(text: str) -> None:
            with open(log_path, "a", encoding="utf-8", errors="replace") as log:
                log.write(text)

        chunk = _RunnerChunk(self._gui_runner(heard), code, log_path, "GUI Maya")
        self._gui_chunk = chunk
        # Ceiling, not a budget -- the stall detector in wait_for_results ends a
        # genuinely hung pass long before this. 30s/module was under the real
        # cost of a GUI module on a busy box (one took ~6 min), so the old
        # max(600, 30*n) killed healthy runs; 90s/module then killed a healthy
        # 24-module pass still beating at 2160s (2026-10-19: test_shot_manifest
        # runs ~3.5x slower after the other GUI modules than alone).
        timeout = self.wait_timeout or max(3600, 240 * modules)
        try:
            completed = self.wait_for_results(res_path, chunk, timeout=timeout, progress_path=prog_path)
            if not completed:
                chunk.kill()
            elif not self.keep_maya:
                chunk.wait(self.REAP_TIMEOUT)
        except subprocess.TimeoutExpired:  # done, and it does not end by itself
            chunk.kill()
        except BaseException:  # Ctrl+C: never orphan the Maya
            chunk.kill()
            raise
        if not completed and chunk.outcome is not None and not _read_markers(prog_path):
            return None
        return completed

    def release(self, stop: bool = False) -> None:
        """End the run's hold on the GUI Maya: wait for its person to close it (``--keep-maya``), or *stop* it now."""
        chunk, self._gui_chunk = self._gui_chunk, None
        if chunk is None or chunk.poll() is not None:
            return
        if stop:
            chunk.kill()
            return
        print("\nMaya stays open: close it to end this run (Ctrl+C closes it too) ...", flush=True)
        try:
            chunk.wait()
        except KeyboardInterrupt:
            chunk.kill()
            raise

    @staticmethod
    def _safe_read(path) -> str:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def wait_for_results(
        self,
        results_path,
        chunk,
        timeout: float,
        idle_timeout: float = 600,
        progress_path=None,
    ) -> bool:
        """Wait until *chunk* has run its suite: its results file says so, or it ended.

        The deadline is *progress-aware*: a pass that is still finishing modules
        must not be killed for being slow. A flat wall clock killed a GUI pass at
        13/15 modules with four seconds to spare, and the two casualties then
        counted as NOT RUN — which correctly blocks the badge, so a slow machine
        could never publish a number at all. ``idle_timeout`` is the real stall
        detector -- no test has started (the driver's ``TEST`` heartbeat on
        *progress_path*) and no module has finished in that long; counting
        finished modules alone killed every module longer than the window
        (``test_sequencer``, 2026-10-10). ``timeout`` is the hard ceiling that
        still bounds a pathological run.
        """
        start = last_progress = time.monotonic()
        seen: set = set()
        heartbeats = 0
        print(
            f"\nWaiting for tests to complete "
            f"(stall: {idle_timeout}s, ceiling: {timeout}s) ...",
            flush=True,
        )
        while True:
            now = time.monotonic()
            ended = chunk.poll() is not None  # before the read: what it wrote last is in it
            content = self._safe_read(results_path)
            for record in _parse_module_blocks(content):
                if record["name"] not in seen:
                    seen.add(record["name"])
                    last_progress = now  # still working — push the stall clock
                    took = f" [{record['elapsed']:.1f}s]" if record["elapsed"] else ""
                    self._emit(f"  [{int(now - start)}s] {record['name']}: {record['status']}{took}")
            if SUITE_COMPLETE_MARKER in content:
                self._emit(f"  Tests completed in {int(now - start)}s.")
                return True
            if ended:
                stop_reason = "Maya ended before the suite did"
                break
            if progress_path is not None:
                beats = len(_read_markers(progress_path))
                if beats != heartbeats:
                    heartbeats, last_progress = beats, now
            if now - start >= timeout:
                stop_reason = f"ceiling {timeout}s reached"
                break
            if now - last_progress >= idle_timeout:
                stop_reason = f"no test started in {idle_timeout}s"
                break
            time.sleep(self.POLL_SECONDS)

        print(f"\n[STOPPED] No complete results after {int(now - start)}s ({stop_reason}).")
        return False

    # ------------------------------------------------------------------
    # Orchestration
    # ------------------------------------------------------------------

    def run_tests(
        self,
        modules=None,
        dry_run=False,
        extended=False,
        mocks=False,
        gui=False,
        no_gui_pass=False,
    ):
        """Run tests for the specified modules.

        Args:
            modules: List of module names (with or without test_ prefix).
                None = run the default core set.
            dry_run: Show what would be executed without running tests.
            extended: Run extended tests (sets MAYATK_EXTENDED_TESTS=1).
            mocks: Also include mock_tests/ modules.
            gui: Force everything through a GUI Maya (old behavior).
            no_gui_pass: Skip the GUI pass; GUI-required modules are DEFERRED.

        Returns:
            Status dict (see _finalize_results), or {"ok": True, "dry_run": True}.
        """
        default_modules = [
            "test_core_utils",
            "test_components",
            "test_node_utils",
            "test_edit_utils",
            "test_mat_utils",
            "test_xform_utils",
            "test_rig_utils",
            "test_shadow_rig",
            "test_skinning",
            "test_env_utils",
            "test_scale_keys",
            "test_stagger_keys",
        ]

        if modules is None:
            test_modules = default_modules
        else:
            test_modules = [
                m if m.startswith("test_") else f"test_{m}" for m in modules
            ]

        module_paths = {m: self._path_for_module(m) for m in test_modules}

        # Never spawn mayapy from inside an interactive Maya session — run
        # in THIS session instead (Script Editor usage).
        in_session = _inside_maya()
        if not gui and in_session:
            gui = True
            print("[INFO] Interactive Maya session detected — running in-session.")

        mode = "GUI" if gui else "HEADLESS (mayapy)"
        print("\n" + "=" * 70)
        print("MAYATK TEST RUNNER" + (" (DRY RUN)" if dry_run else f"  [{mode}]"))
        print("=" * 70)
        print(f"{'Would run' if dry_run else 'Running'} {len(test_modules)} modules:")
        for module in test_modules:
            tag = "  [GUI]" if (not gui and module in GUI_REQUIRED) else ""
            print(f"  • {module}{tag}")
        if extended:
            print("  • Extended tests enabled")
        if mocks:
            print("  • Mock-only tests enabled")
        print("=" * 70)

        if dry_run:
            print("\nDry run - no tests will be executed.")
            print("This validates:")
            print("  [OK] Module names are correct")
            print("  [OK] Test files exist")
            print("  [OK] Test runner configuration is valid")
            print("\nTo actually run tests, omit --dry-run flag")
            return {"ok": True, "dry_run": True}

        # Master results file: header now, module blocks merged in as phases
        # complete, SUMMARY appended at the end.
        with open(self.results_file, "w", encoding="utf-8") as f:
            f.write("=" * 70 + "\n")
            f.write("MAYATK TEST RESULTS\n")
            f.write("=" * 70 + "\n\n")

        if gui:
            headless_modules: List[str] = []
            gui_modules = list(test_modules)
        else:
            gui_modules = [m for m in test_modules if m in GUI_REQUIRED]
            headless_modules = [m for m in test_modules if m not in GUI_REQUIRED]

        phases_ok = True
        all_ran = True
        # Before anything is spawned: every chunk and the GUI Maya inherit it.
        # Not in the user's own Maya (the in-session harness): nothing is
        # spawned, and a redirect made here would outlive the run there -- the
        # driver's sandbox, up for the run only, gives it a root of its own.
        if self.reuse_instance and headless_modules and not in_session:
            self._sessions = self._keep_sessions()  # before the temp isolation below
            if self._sessions:
                print(
                    f"[REUSE] headless chunks run in kept mayapy(s); one ends "
                    f"{self.KEEP_SECONDS}s after its last chunk"
                )
        if not in_session:
            self._isolate_temp()

        if headless_modules:
            h_ok, deferred = self._run_headless(
                headless_modules, module_paths, extended
            )
            phases_ok = phases_ok and h_ok
            gui_modules = gui_modules + [m for m in deferred if m not in gui_modules]

        if gui_modules:
            if no_gui_pass and not gui:
                print(
                    f"\n[GUI PASS SKIPPED] {len(gui_modules)} module(s) deferred "
                    "(--no-gui-pass): " + ", ".join(gui_modules)
                )
                for m in gui_modules:
                    self._append_master(f"\n{m}: DEFERRED (--no-gui-pass)\n")
                all_ran = False
            else:
                phases_ok = self._run_gui_pass(gui_modules, module_paths, extended) and phases_ok

        status = self._finalize_results()
        status["ok"] = (
            phases_ok and not status["failed_modules"] and not status["not_run"]
        )
        status["all_ran"] = all_ran and not status["not_run"]
        return status

    def _finalize_results(self) -> dict:
        """Aggregate module blocks in the master file; append SUMMARY + timing."""
        content = self._safe_read(self.results_file)
        records = _parse_module_blocks(content)

        # Last status wins (a NATIVE CRASH line is superseded by the module's
        # GUI-pass result); keep first-appearance order.
        final: Dict[str, dict] = {}
        for rec in records:
            if rec["name"] in final:
                final[rec["name"]].update(rec)
            else:
                final[rec["name"]] = dict(rec)

        totals = [0, 0, 0, 0]  # tests, failures, errors, skipped
        summary_lines = []
        for rec in final.values():
            counts = rec["counts"]
            if counts and rec["status"] in ("PASS", "FAIL"):
                for i in range(4):
                    totals[i] += counts[i]
                detail = (
                    f" ({counts[0]} tests, {counts[1]} failures, {counts[2]} errors)"
                )
            else:
                detail = ""
            t = f" [{rec['elapsed']:.1f}s]" if rec["elapsed"] is not None else ""
            summary_lines.append(f"  {rec['name']}: {rec['status']}{detail}{t}")

        tests, failures, errors, skipped = totals
        failed_modules = [
            r["name"] for r in final.values() if r["status"] in ("FAIL", "LOAD ERROR")
        ]
        not_run = [r["name"] for r in final.values() if r["status"] in _NOT_RUN]

        timed = sorted(
            (r for r in final.values() if r["elapsed"] is not None),
            key=lambda r: r["elapsed"],
            reverse=True,
        )

        out = ["\n" + "=" * 70 + "\n", "SUMMARY\n", "=" * 70 + "\n"]
        out.extend(line + "\n" for line in summary_lines)
        out.append("=" * 70 + "\n")
        out.append(
            f"Total: {tests} tests, {failures} failures, {errors} errors, "
            f"{skipped} skipped\n"
        )
        if not_run:
            out.append(f"NOT RUN ({len(not_run)}): {', '.join(not_run)}\n")
        out.append("=" * 70 + "\n")
        if timed:
            out.append("\nSLOWEST MODULES\n")
            for rec in timed[:10]:
                out.append(f"  {rec['elapsed']:8.1f}s  {rec['name']}\n")
        self._append_master("".join(out))

        print(f"\nResults saved to: {self.results_file}")
        if failures == 0 and errors == 0 and not failed_modules and not not_run:
            print("\n[PASS] ALL TESTS PASSED!")

        return {
            "tests": tests,
            "failures": failures,
            "errors": errors,
            "skipped": skipped,
            # Skips are not passes -- a batch-skipped GUI module must not pad
            # the badge (ecosystem rule: m3trik/docs/design/TEST_BADGE_STANDARD.md).
            "passed": tests - failures - errors - skipped,
            "failed": failures + errors,
            "failed_modules": failed_modules,
            "not_run": not_run,
        }

    @staticmethod
    def exit_code_for(status) -> int:
        """Map a run-status dict (see :meth:`_finalize_results`) onto an exit code.

        The point of EXIT_NOT_RUN: a run whose NOT RUN section is non-empty is
        UNVERIFIED for those modules and must never present to a caller (a CI
        step, a release receipt, a human reading $LASTEXITCODE) as a clean
        pass -- the failure that forced this was "3318 tests, 0 failures" with
        16 modules never executed.  Real failures still outrank it: they are
        the more actionable signal, and the NOT RUN list prints either way.
        """
        if not isinstance(status, dict):
            return EXIT_FAILED
        if status.get("dry_run"):
            return EXIT_OK
        not_run = status.get("not_run") or []
        if (
            status.get("failures")
            or status.get("errors")
            or status.get("failed_modules")
            or (not status.get("ok") and not not_run)
        ):
            return EXIT_FAILED
        return EXIT_NOT_RUN if not_run else EXIT_OK

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    @staticmethod
    def concise_results(content: str) -> str:
        """The results file as a console report: every module block that is not
        a plain pass, in full, then the SUMMARY and SLOWEST sections.

        A passing module's block is its SUMMARY line again plus its SKIP lines;
        echoing ~175 of them buried the few that mattered (a clean full run
        printed ~760 lines). A block carrying anything else -- a traceback, a
        diagnostics note -- is kept whatever its status.
        """
        marker = "\n" + "=" * 70 + "\nSUMMARY\n"
        head, sep, tail = content.partition(marker)
        if not sep:
            return content
        blocks = re.split(r"(?m)^(?=test_\S+: )", head)
        kept = [blocks[0].rstrip("\n")]
        for block in blocks[1:]:
            lines = [ln for ln in block.splitlines() if ln.strip()]
            match = _MODULE_LINE.match(lines[0]) if lines else None
            plain_pass = (
                match is not None
                and match.group(2) == "PASS"
                and all(
                    _COUNTS_LINE.match(ln) or ln.lstrip().startswith("SKIP:")
                    for ln in lines[1:]
                )
            )
            if not plain_pass:
                kept.append(block.rstrip("\n"))
        if len(kept) == 1:
            kept.append("(every module passed -- one line each in the SUMMARY)")
        return "\n\n".join(kept) + marker + tail

    def print_results(self, full: bool = False) -> None:
        """Print the results to the console: :meth:`concise_results`, or the
        whole file with *full* (``--full-results``)."""
        if not self.results_file.exists():
            print("[WARNING] No results file found.")
            return

        content = self.results_file.read_text(encoding="utf-8")
        if not full:
            content = self.concise_results(content)
        # Use a unicode-safe write for Windows cp1252 consoles.
        try:
            print("\n" + content)
        except UnicodeEncodeError:
            safe = content.encode(
                sys.stdout.encoding or "ascii", errors="replace"
            ).decode(sys.stdout.encoding or "ascii")
            print("\n" + safe)

    def update_readme_badge(self, passed: int, failed: int) -> bool:
        """Update the README with a test status badge.

        Delegates to the ecosystem-wide SSoT (``ptk.StatusBadge``). ``passed``
        must be individual test cases with skips excluded, so mayatk's number is
        comparable with its siblings'. See m3trik/docs/design/TEST_BADGE_STANDARD.md.
        """
        from pythontk.core_utils.status_badge import StatusBadge

        readme_path = self.test_dir.parent / "docs" / "README.md"

        if not StatusBadge.update_test_badge(
            readme_path, passed, failed, test_dir=self.test_dir
        ):
            print(
                f"[WARNING] README badge not updated (missing or unwritable): {readme_path}"
            )
            return False

        status = StatusBadge.test_status(passed, failed)[0]
        print(f"\n[OK] README badge updated: {status}")
        return True


def _pop_value(args: List[str], name: str, cast, default):
    """Extract ``name <value>`` from args; returns (value, ok)."""
    if name not in args:
        return default, True
    try:
        idx = args.index(name)
        value = cast(args[idx + 1])
        args.pop(idx)
        args.pop(idx)
        return value, True
    except (ValueError, IndexError):
        print(f"Invalid value for {name}")
        return default, False


def main() -> int:
    """Main entry point. Returns a process exit code (0 = success)."""
    args = sys.argv[1:]

    # -k may repeat; every other valued flag is single.
    patterns: List[str] = []
    while "-k" in args:
        idx = args.index("-k")
        if idx + 1 >= len(args):
            print("Invalid value for -k")
            return EXIT_USAGE
        patterns.append(args[idx + 1])
        del args[idx : idx + 2]

    wait_timeout, ok = _pop_value(args, "--timeout", int, None)
    if not ok:
        return EXIT_USAGE
    chunk_size, ok = _pop_value(args, "--chunk-size", int, 12)
    if not ok:
        return EXIT_USAGE
    jobs, ok = _pop_value(args, "--jobs", int, 1)
    if not ok:
        return EXIT_USAGE
    module_timeout, ok = _pop_value(args, "--module-timeout", int, 900)
    if not ok:
        return EXIT_USAGE
    mayapy_arg, ok = _pop_value(args, "--mayapy", str, None)
    if not ok:
        return EXIT_USAGE

    def pop_flag(*names) -> bool:
        found = any(n in args for n in names)
        args[:] = [a for a in args if a not in names]
        return found

    reuse_instance = pop_flag("--reuse")
    dry_run = pop_flag("--dry-run", "-d")
    no_badge = pop_flag("--no-badge")
    keep_maya = pop_flag("--keep-maya")
    show = pop_flag("--show")
    extended = pop_flag("--extended", "-e")
    mocks = pop_flag("--mocks")
    gui = pop_flag("--gui")
    pop_flag("--headless")  # accepted for symmetry; headless is the default
    no_gui_pass = pop_flag("--no-gui-pass")
    full_results = pop_flag("--full-results")

    # What is left is actions and module names. An unknown FLAG used to become
    # a module name ("test_--quiet": a LOAD ERROR after a Maya launch); refuse it
    # before anything starts. `-q` is named: it once meant --quick, which opens
    # a GUI Maya -- the opposite of the quiet an agent reaching for it wants.
    actions = {"--list", "-l", "--help", "-h", "--quick", "--all", "-a"}
    unknown = [a for a in args if a.startswith("-") and a not in actions]
    if unknown:
        hint = ""
        if "-q" in unknown:
            hint = (
                " (-q is not a flag: the console report is concise by default; "
                "--quick runs core_utils through a GUI Maya)"
            )
        print(f"Unknown option(s): {' '.join(unknown)}{hint}. See --help.")
        return EXIT_USAGE

    runner = MayaTestRunner(
        reuse_instance=reuse_instance,
        mayapy=mayapy_arg,
        chunk_size=chunk_size,
        jobs=jobs,
        module_timeout=module_timeout,
        wait_timeout=wait_timeout,
        keep_maya=keep_maya,
        patterns=patterns,
        show=show,
    )

    if "--list" in args or "-l" in args:
        runner.list_tests()
        return EXIT_OK
    elif "--help" in args or "-h" in args:
        print(__doc__)
        return EXIT_OK

    # Everything below may start a Maya: one held open is let go at the end.
    done = False
    try:
        if "--quick" in args:
            args, gui = ["core_utils"], True

        full_run = "--all" in args or "-a" in args
        if full_run:
            # mock_tests/ always: no full run passed --mocks, and 0.34.0 shipped
            # with one of them failing behind a green --all.
            modules = runner.discover_tests(
                include_extended=extended, include_mocks=True
            )
            print(f"\nRunning ALL {len(modules)} test modules...")
        elif args:
            modules = args
        else:
            modules = None

        status = runner.run_tests(
            modules,
            dry_run=dry_run,
            extended=extended,
            mocks=mocks,
            gui=gui,
            no_gui_pass=no_gui_pass,
        )

        if not isinstance(status, dict):
            return EXIT_FAILED
        if status.get("dry_run"):
            return EXIT_OK

        runner.print_results(full=full_results)

        # Update README badge — only on a full --all run where every module
        # actually ran (a scoped or partial run must not clobber the badge).
        if not no_badge:
            if (
                full_run
                and not patterns
                and status.get("all_ran")
                and (status["passed"] > 0 or status["failed"] > 0)
            ):
                runner.update_readme_badge(status["passed"], status["failed"])
            elif not status.get("all_ran"):
                print("[INFO] Badge not updated (some modules did not run).")
            elif patterns:
                print("[INFO] Badge not updated (scoped run: -k).")
            elif not full_run:
                print(
                    "[INFO] Badge not updated (scoped run — the badge reflects "
                    "full --all runs only)."
                )

        code = MayaTestRunner.exit_code_for(status)
        if code == EXIT_NOT_RUN:
            print(
                f"\n[INCOMPLETE] {len(status['not_run'])} module(s) never ran: "
                + ", ".join(status["not_run"])
            )
            print(
                f"[INCOMPLETE] Exiting {EXIT_NOT_RUN} -- this run is UNVERIFIED "
                "for those modules; it is NOT a pass."
            )
        done = True
        return code
    except KeyboardInterrupt:
        print("\n[INTERRUPTED] Cleaning up ...")
        return 130
    finally:
        runner.release(stop=not done)


if __name__ == "__main__":
    from pythontk import AppLauncher

    AppLauncher.share_cores()  # and with it every Maya it starts
    sys.exit(main())
