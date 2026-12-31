# coding=utf-8
"""Unit tests for the mayatk test RUNNER (``mayatk/tests/run_tests.py``).

Maya is never launched here: the runner module is loaded by path and driven
against synthetic status dicts / results files with the GUI pass's runner
stubbed out, so these tests run under plain python as well as inside the suite.

Covers the contract that a run which did not run everything must be
distinguishable from a clean one: a non-empty NOT RUN section gets its own exit
code, and a GUI deferral records WHY its Maya never came up.
"""

import contextlib
import importlib.util
import io
import os
import sys
import unittest
from unittest import mock
from pathlib import Path

TEST_DIR = Path(__file__).resolve().parent
RUN_TESTS_PATH = TEST_DIR / "run_tests.py"

# Load by path, not by package import: the runner is a script that the suite
# itself may already have imported under a different name.
_SPEC = importlib.util.spec_from_file_location(
    "_mayatk_run_tests_under_test", RUN_TESTS_PATH
)
rt = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rt)


class TestRunnerExitCodes(unittest.TestCase):
    """A run that did not run everything must not look like a clean run."""

    @staticmethod
    def _status(**overrides):
        """A green full-run status dict, overridable per case."""
        status = {
            "tests": 3318,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "passed": 3318,
            "failed": 0,
            "failed_modules": [],
            "not_run": [],
            "ok": True,
            "all_ran": True,
        }
        status.update(overrides)
        return status

    def test_exit_codes_are_distinct_and_documented(self):
        codes = (rt.EXIT_OK, rt.EXIT_FAILED, rt.EXIT_NOT_RUN, rt.EXIT_USAGE)
        self.assertEqual(len(set(codes)), len(codes), "exit codes collide")
        self.assertEqual(rt.EXIT_OK, 0)
        for code in codes[1:]:
            self.assertNotEqual(code, 0)
        doc = rt.__doc__ or ""
        self.assertIn("Exit codes", doc)
        self.assertIn(f"{rt.EXIT_NOT_RUN}", doc)
        self.assertIn("NOT RUN", doc)

    def test_clean_run_exits_zero(self):
        self.assertEqual(rt.MayaTestRunner.exit_code_for(self._status()), rt.EXIT_OK)

    def test_not_run_section_gets_its_own_exit_code(self):
        """The dangerous case: 0 failures, yet modules never executed."""
        status = self._status(
            not_run=["test_preview", "test_sequencer"], ok=False, all_ran=False
        )
        code = rt.MayaTestRunner.exit_code_for(status)
        self.assertEqual(code, rt.EXIT_NOT_RUN)
        self.assertNotEqual(code, rt.EXIT_OK)
        self.assertNotEqual(code, rt.EXIT_FAILED)

    def test_no_gui_pass_deferral_is_incomplete_not_clean(self):
        status = self._status(
            not_run=["test_sequencer", "test_hdr_manager"], ok=False, all_ran=False
        )
        self.assertEqual(rt.MayaTestRunner.exit_code_for(status), rt.EXIT_NOT_RUN)

    def test_failures_outrank_not_run(self):
        status = self._status(
            failures=2,
            failed=2,
            failed_modules=["test_core_utils"],
            not_run=["test_preview"],
            ok=False,
            all_ran=False,
        )
        self.assertEqual(rt.MayaTestRunner.exit_code_for(status), rt.EXIT_FAILED)

    def test_errors_without_failed_modules_exit_failed(self):
        status = self._status(errors=1, failed=1, ok=False)
        self.assertEqual(rt.MayaTestRunner.exit_code_for(status), rt.EXIT_FAILED)

    def test_phase_failure_without_counts_exits_failed(self):
        # A phase blew up but every module still reported: not "incomplete".
        status = self._status(ok=False)
        self.assertEqual(rt.MayaTestRunner.exit_code_for(status), rt.EXIT_FAILED)

    def test_a_dry_run_exits_zero(self):
        self.assertEqual(
            rt.MayaTestRunner.exit_code_for({"ok": True, "dry_run": True}), rt.EXIT_OK
        )

    def test_non_dict_status_exits_failed(self):
        self.assertEqual(rt.MayaTestRunner.exit_code_for(None), rt.EXIT_FAILED)
        self.assertEqual(rt.MayaTestRunner.exit_code_for(False), rt.EXIT_FAILED)

    def test_deferred_module_in_results_file_maps_to_incomplete_exit(self):
        """End-to-end over the real parser: green counts + one DEFERRED module."""
        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        runner.results_file.write_text(
            "test_core_utils: PASS [1.0s]\n"
            "  Tests: 10, Failures: 0, Errors: 0, Skipped: 0\n"
            "\ntest_preview: DEFERRED (the GUI Maya ran no test)\n",
            encoding="utf-8",
        )
        status = runner._finalize_results()
        status["ok"] = not status["failed_modules"] and not status["not_run"]

        self.assertEqual(status["not_run"], ["test_preview"])
        self.assertEqual(status["failures"] + status["errors"], 0)
        self.assertEqual(rt.MayaTestRunner.exit_code_for(status), rt.EXIT_NOT_RUN)


class _GuiHost:
    """The GUI pass's runner, faked: what its Maya would do with the call it is given.

    Parameters:
        play: Called with the pass's config (read back from disk) and the code; it
            writes what the driver would. It returns the outcome (default: done).
        said: What its Maya prints first.
    """

    grace = 1

    def __init__(self, play=None, said=""):
        self.play, self.said = play, said
        self.heard, self.config, self.code, self.entry = None, None, None, None

    def __call__(self, on_output=None):  # in place of MayaTestRunner._gui_runner
        self.heard = on_output
        return self

    def run(self, entry, request, scope=None, on_progress=None):
        import json
        import re as _re

        import pythontk as ptk

        self.entry, self.code = entry, request.args["code"]
        path = _re.search(r"run_job\('(.+?)'", self.code).group(1).replace("\\\\", "\\")
        self.config = json.loads(Path(path).read_text(encoding="utf-8"))
        if self.said:
            self.heard(self.said)
        outcome = self.play(self.config, scope) if self.play else None
        return outcome or ptk.Outcome(op=entry["id"], status="done")

    @staticmethod
    def passes(config, _scope=None):
        """Every module ran and passed, as the suite driver writes it."""
        with open(config["progress_file"], "a", encoding="utf-8") as f:
            f.write("INIT_DONE\n")
        with open(config["results_file"], "a", encoding="utf-8") as f:
            for name in config["modules"]:
                f.write(f"\n{name}: PASS [0.1s]\n  Tests: 1, Failures: 0, Errors: 0, Skipped: 0\n")
            f.write(f"\n{rt.SUITE_COMPLETE_MARKER} (1 modules)\n")


def _gui_pass(case, runner, host, modules=("test_x",)):
    """Drive *runner*'s GUI pass with *host*; returns ``(result, console text)``."""
    case.addCleanup(runner.results_file.unlink, True)
    runner.run_dir.mkdir(exist_ok=True)

    def clean():
        for stale in runner.run_dir.glob(f"gui_{os.getpid()}.*"):
            stale.unlink(missing_ok=True)

    case.addCleanup(clean)
    with (
        mock.patch.object(runner, "_gui_runner", host),
        mock.patch.object(rt, "_inside_maya", return_value=False),
        mock.patch.object(runner, "POLL_SECONDS", 0.01),
        contextlib.redirect_stdout(io.StringIO()) as out,
    ):
        result = runner._run_gui_pass(list(modules), {m: m + ".py" for m in modules}, False)
    return result, out.getvalue()


class TestGuiDeferralDiagnostics(unittest.TestCase):
    """A GUI deferral must be self-documenting (why its Maya never ran a test)."""

    def setUp(self):
        self.runner = rt.MayaTestRunner()

    def _defer(self, said="", error="the instance ended (exit code 1) without an outcome"):
        """Drive the GUI pass with a Maya that never reaches the tests."""
        import pythontk as ptk

        refused = ptk.Outcome.refused("maya.python.exec", error, False)
        host = _GuiHost(lambda config, scope: refused, said)
        return _gui_pass(self, self.runner, host, ["test_preview"])

    def test_a_maya_that_never_ran_a_test_says_why(self):
        result, out = self._defer(said="Error: a startup plug-in failed\n")

        self.assertIs(result, False)
        self.assertIn("without an outcome", out)
        self.assertIn("a startup plug-in failed", out)
        self.assertIn("machine load", out)

    def test_deferral_diagnostics_are_persisted_in_the_results_file(self):
        self._defer(error="Maya was not found")

        recorded = self.runner.results_file.read_text(encoding="utf-8")
        self.assertIn("test_preview: DEFERRED", recorded)
        self.assertIn("Maya was not found", recorded)

    def test_diagnostics_block_does_not_corrupt_module_parsing(self):
        report = self.runner._gui_deferral_report("why", "test_preview: PASS\n  Tests: 9, Failures: 0")
        self.assertEqual(rt._parse_module_blocks(report), [])

    def test_a_maya_that_ends_mid_suite_leaves_its_modules_not_run(self):
        """A native crash in the GUI Maya: the module it was in is named, and its log is kept."""
        import pythontk as ptk

        def crash(config, scope):
            with open(config["progress_file"], "a", encoding="utf-8") as f:
                f.write("INIT_DONE\nSTARTED test_x\n")
            return ptk.Outcome(op="maya.python.exec", status="failed", error="it crashed")

        result, out = _gui_pass(self, self.runner, _GuiHost(crash, "the last thing it said\n"))
        self.assertIs(result, False)
        self.assertIn("Maya ended before the suite did", out)
        recorded = self.runner.results_file.read_text(encoding="utf-8")
        self.assertIn("test_x: TIMEOUT (GUI pass stopped; log: ", recorded)
        log = self.runner.run_dir / f"gui_{os.getpid()}.log"
        self.assertIn("the last thing it said", log.read_text(encoding="utf-8"))
        self.assertIn("it crashed", log.read_text(encoding="utf-8"))


class TestChunkChildStdin(unittest.TestCase):
    """A mayapy chunk must never be able to wait on a human.

    ``SceneExporter.confirm`` answers a ``[y/N]`` on the console whenever
    ``sys.stdin.isatty()`` is true, and a child that inherits the launching
    console reads as interactive -- blendertk's twin harness lost
    ``test_smart_bake`` to exactly that (2026-09-04: its deliberate
    failed-check export sat on ``readline()`` until the kill timer fired).
    The chunk launch therefore hands mayapy a closed stdin.
    """

    def test_mayapy_chunk_gets_a_closed_stdin(self):
        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        runner.run_dir.mkdir(exist_ok=True)
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            raise OSError("launch refused by the test")

        buf = io.StringIO()
        with mock.patch.object(rt.subprocess, "Popen", side_effect=fake_popen):
            with contextlib.redirect_stdout(buf):
                ok, deferred = runner._run_chunk(
                    "mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False
                )
        for stale in runner.run_dir.glob(f"chunk_{os.getpid()}_00_*"):
            self.addCleanup(stale.unlink, True)
        # A refused launch defers the chunk to the GUI pass, as documented.
        self.assertEqual((ok, deferred), (True, ["test_x"]), buf.getvalue())
        self.assertEqual(len(calls), 1, "one mayapy per chunk attempt")
        self.assertIs(calls[0][1].get("stdin"), rt.subprocess.DEVNULL)

    def test_mayapy_chunk_runs_in_a_scratch_cwd_not_the_workspace_root(self):
        """A Maya child drops ``mayaDiskCache_<pid>`` folders in its working
        directory: launched from the workspace root, they turned the root
        guard red. The chunk runs in a temp-root scratch folder instead (its
        packages come from the pinned PYTHONPATH). Added: 2026-10-13"""
        import pythontk as ptk

        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        runner.run_dir.mkdir(exist_ok=True)
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append(kwargs)
            raise OSError("launch refused by the test")

        with mock.patch.object(rt.subprocess, "Popen", side_effect=fake_popen):
            with contextlib.redirect_stdout(io.StringIO()):
                runner._run_chunk(
                    "mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False
                )
        for stale in runner.run_dir.glob(f"chunk_{os.getpid()}_00_*"):
            self.addCleanup(stale.unlink, True)
        cwd = os.path.normcase(os.path.realpath(calls[0]["cwd"]))
        self.assertNotEqual(cwd, os.path.normcase(os.path.realpath(rt.SCRIPTS_ROOT)))
        self.assertTrue(
            cwd.startswith(
                os.path.normcase(os.path.realpath(ptk.TempArtifacts.root()))
            ),
            cwd,
        )
        self.assertTrue(os.path.isdir(cwd))

    def test_the_chunk_command_line_carries_no_path(self):
        """mayapy decodes its command line in the ANSI code page (measured on Maya
        2025: "\\u00e9" arrived as the lone surrogate "\\udce9", Cyrillic as
        "???"), so a checkout under such a folder handed it a driver that does not
        exist. The driver and its config ride in the env instead
        (``AppLauncher.python_args_via_env``)."""
        import json

        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        runner.run_dir.mkdir(exist_ok=True)
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            raise OSError("launch refused by the test")

        driver = Path("X:/Zo\u00eb \u2605/_suite_driver.py")
        popen = mock.patch.object(rt.subprocess, "Popen", side_effect=fake_popen)
        with mock.patch.object(rt, "DRIVER_PATH", driver), popen:
            with contextlib.redirect_stdout(io.StringIO()):
                runner._run_chunk(
                    "mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False
                )
        for stale in runner.run_dir.glob(f"chunk_{os.getpid()}_00_*"):
            self.addCleanup(stale.unlink, True)
        cmd, kwargs = calls[0]
        self.assertTrue(all(str(part).isascii() for part in cmd), cmd)
        from pythontk import AppLauncher

        argv = json.loads(kwargs["env"][AppLauncher.PYTHON_ARGV_VAR])
        self.assertEqual(argv[0], str(driver))
        self.assertTrue(argv[1].endswith(".json"), argv)
        self.assertEqual(
            kwargs["env"].get("PYTHONPATH"), runner._child_env()["PYTHONPATH"]
        )

    @unittest.skipUnless(sys.platform == "win32", "Autodesk's helpers are Windows")
    def test_a_chunk_never_inherits_an_offscreen_qpa(self):
        """Measured 2026-10-21: ``affected_tests.py --run`` sets
        ``QT_QPA_PLATFORM=offscreen``; a Maya child hands it to Autodesk's
        licensing helpers, whose private ``platforms/`` holds only qwindows, and
        each one pops "no Qt platform plugin could be initialized". Standalone
        pins its own ``minimal`` platform, so the variable buys mayapy nothing."""
        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            env = runner._child_env()
        self.assertNotIn("QT_QPA_PLATFORM", env)


class TestChunkTempIsolation(unittest.TestCase):
    """A chunk's Maya reads TEMP once, at startup, and files its crash-save there.

    Measured 2026-09-27 (fresh mayapy, TEMP = a counting dir): a process that
    leaves through a crash -- ``os._exit``, which runs Maya's faulting DLL
    detach, or a native crash -- writes ``untitled[Recovered-...].ma``, a
    ``MayaCrashLog*.dmp`` and its log into ITS TEMP. The runner handed chunks
    the real TEMP (``os.environ.copy()``): the suite driver's own
    ``TestSandbox.activate()`` runs after Maya has read it, so a crashing chunk
    -- the case the resume machinery exists for -- littered the user's temp
    dir. The runner now isolates TEMP before it spawns anything, like
    blendertk's runner, so every chunk inherits the throwaway root.

    Hermetic: the "real" TEMP here is a test-owned folder, and the process-wide
    sandbox state is restored afterwards.
    """

    def setUp(self):
        import shutil
        import tempfile

        from pythontk.core_utils.test_sandbox import TestSandbox

        self.real = str(TEST_DIR / "temp_tests" / f"realtemp_{os.getpid()}")
        os.makedirs(self.real, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.real, True)
        for patcher in (
            mock.patch.dict(os.environ, {"TEMP": self.real, "TMP": self.real}),
            mock.patch.object(tempfile, "tempdir", self.real),
            mock.patch.dict(TestSandbox._state, {"temp_dir": None, "temp_store": None}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # The isolation step also sweeps the scratch folder: never the real one here.
        sweep = mock.patch.object(TestSandbox, "sweep_scratch", return_value=[])
        self.sweep = sweep.start()
        self.addCleanup(sweep.stop)
        self.runner = rt.MayaTestRunner()
        self.addCleanup(self.runner.results_file.unlink, True)

    def test_the_run_sweeps_its_scratch_folder_and_a_failed_sweep_keeps_the_isolation(self):
        """Added: 2026-11-26. The sweep sat inside the isolation's try, so its
        failure read "temp isolation unavailable" while TEMP was redirected."""
        root = self.runner._isolate_temp()
        ((tests,), _) = self.sweep.call_args
        self.assertTrue(os.path.samefile(tests, TEST_DIR), tests)
        self.sweep.side_effect = OSError("held")
        self.assertEqual(self.runner._isolate_temp(), root, "the sweep failing keeps the root")

    def test_a_runs_outputs_live_in_the_temp_root_never_in_the_scratch_folder(self):
        """Added: 2026-11-26. ``tests/temp_tests`` is scratch only: a run's
        results go to its own folder under the ecosystem temp root."""
        import pythontk as ptk

        run_dir = os.path.normcase(str(self.runner.run_dir))
        self.assertTrue(run_dir.startswith(os.path.normcase(ptk.TempArtifacts.root())), run_dir)
        self.assertIn(rt.RUN_PREFIX, run_dir)
        self.assertFalse(run_dir.startswith(os.path.normcase(str(TEST_DIR / "temp_tests"))), run_dir)
        self.assertEqual(os.path.normcase(str(self.runner.results_file.parent)), run_dir)

    def test_a_chunk_is_handed_the_sandbox_temp(self):
        root = self.runner._isolate_temp()
        env = self.runner._child_env()
        self.assertTrue(root and os.path.isdir(root), root)
        self.assertNotEqual(os.path.normcase(root), os.path.normcase(self.real))
        for key in ("TEMP", "TMP"):
            self.assertEqual(os.path.normcase(env[key]), os.path.normcase(root))

    def test_a_crashing_chunk_files_its_recovered_scene_inside_the_sandbox(self):
        import glob
        import subprocess

        mayapy = rt.find_mayapy()
        if not mayapy:
            self.skipTest("mayapy not installed")
        self.runner._isolate_temp()
        env = self.runner._child_env()
        script = os.path.join(self.real, "crash_like_a_chunk.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os\n"
                "import maya.standalone\n"
                "maya.standalone.initialize(name='python')\n"
                "import maya.cmds as cmds\n"
                "cmds.polyCube()\n"
                "os._exit(0)  # the teardown crash a native-crashing chunk also takes\n"
            )
        env.update(
            MAYA_SKIP_USERSETUP_PY="1", MAYA_DISABLE_CIP="1", MAYA_DISABLE_CER="1"
        )
        subprocess.run([mayapy, script], env=env, capture_output=True, timeout=600)

        def crash_files(folder):
            # The recovered scene, and the crash log + dump written beside it. The
            # scene copy is not written on every crash (measured: skipped in one of
            # two identical runs); the crash log always is.
            return glob.glob(os.path.join(folder, "*[[]Recovered-*")) + glob.glob(
                os.path.join(folder, "MayaCrashLog*")
            )

        child_temp = env["TEMP"]
        self.assertEqual(crash_files(self.real), [], "landed in the real TEMP")
        self.assertTrue(crash_files(child_temp), os.listdir(child_temp))


class TestTheConfigNamesALaunchedMaya(unittest.TestCase):
    """The driver's config says whether its Maya is one this runner launched.

    ``launched`` lets the suite driver's sandbox -- uitk's QSettings + preset
    redirect with pythontk's guards (``test_suite_driver``) -- stay up for
    good, which suits a mayapy chunk or a GUI Maya the run closes. The user's
    own session -- the in-session harness (Script Editor) or ``--reuse`` --
    gets it for the run only, since it would outlive the run; so does a GUI
    Maya left open for its person (``--keep-maya``), where a permanent sandbox refused every browser launch (the WebXR preview's tab)
    and kept the user's settings in throwaway stores.

    No Maya: the chunk launch is refused and the GUI pass's runner faked, and
    the config the driver would have read is read back from disk.
    """

    def setUp(self):
        self.runner = rt.MayaTestRunner()
        self.addCleanup(self.runner.results_file.unlink, True)
        self.runner.run_dir.mkdir(exist_ok=True)

    def _read_config(self, path):
        import json

        self.addCleanup(path.unlink, True)
        return json.loads(path.read_text(encoding="utf-8"))

    def _chunk_config(self):
        refused = mock.patch.object(
            rt.subprocess, "Popen", side_effect=OSError("launch refused by the test")
        )
        with refused, contextlib.redirect_stdout(io.StringIO()):
            self.runner._run_chunk(
                "mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False
            )
        for stale in self.runner.run_dir.glob(f"chunk_{os.getpid()}_00_*"):
            self.addCleanup(stale.unlink, True)
        return self._read_config(
            self.runner.run_dir / f"chunk_{os.getpid()}_00_1.json"
        )

    def _gui_config(self, reuse=False, keep_maya=False):
        self.runner.reuse_instance = reuse
        self.runner.keep_maya = keep_maya
        host = _GuiHost(_GuiHost.passes)
        result, out = _gui_pass(self, self.runner, host)
        self.assertIs(result, True, out)
        return host.config

    def test_a_mayapy_chunk_is_launched(self):
        self.assertIs(self._chunk_config().get("launched"), True)

    def test_a_gui_maya_the_run_closes_is_launched(self):
        self.assertIs(self._gui_config().get("launched"), True)

    def test_a_gui_maya_left_open_for_its_person_is_not(self):
        self.assertIs(self._gui_config(keep_maya=True).get("launched"), False)

    def test_the_users_own_session_is_not(self):
        """The in-session harness (Script Editor): the suite runs right there, on modules read again from disk."""
        driver = self.runner.run_dir / f"driver_{os.getpid()}.py"
        driver.write_text(
            "import json\n"
            "def run_suite(config):\n"
            "    open(config['results_file'], 'w').write(json.dumps(config))\n"
            "    return {}\n"
            "def format_totals(totals):\n"
            "    return 'SUITE RAN'\n",
            encoding="utf-8",
        )
        self.addCleanup(driver.unlink, True)
        results = self.runner.run_dir / f"gui_{os.getpid()}.txt"
        self.addCleanup(results.unlink, True)
        self.addCleanup(results.with_suffix(".json").unlink, True)
        with (
            mock.patch.object(rt, "_inside_maya", return_value=True),
            mock.patch.object(rt, "DRIVER_PATH", driver),
            mock.patch.object(self.runner, "_gui_runner", side_effect=AssertionError("started a Maya")),
            mock.patch.dict(sys.modules),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.runner._run_gui_pass(["test_x"], {"test_x": "test_x.py"}, False)
        self.assertIn("SUITE RAN", out.getvalue())
        config = self._read_config(results)
        self.assertEqual((config["launched"], config["reload"]), (False, True))

    def test_a_reuse_runs_gui_pass_is_a_maya_it_launched(self):
        """``--reuse`` keeps headless mayapys only: its GUI pass is a new Maya."""
        self.assertIs(self._gui_config(reuse=True).get("launched"), True)

    def test_k_reaches_the_chunk_and_the_gui_pass(self):
        """``-k`` narrows inside the driver, so both phases must be handed it."""
        self.runner.patterns = ["mirror"]
        self.assertEqual(self._chunk_config().get("patterns"), ["mirror"])
        self.assertEqual(self._gui_config().get("patterns"), ["mirror"])


class TestTheConsoleReport(unittest.TestCase):
    """The end-of-run console report is the modules that did not pass, then the
    SUMMARY -- not the whole results file, whose passing blocks repeat the
    SUMMARY's lines (a clean full run printed ~760 of them)."""

    RESULTS = (
        "=" * 70 + "\nMAYATK TEST RESULTS\n" + "=" * 70 + "\n\n"
        "\ntest_quiet: PASS [1.0s]\n  Tests: 3, Failures: 0, Errors: 0, Skipped: 1\n"
        "  SKIP: test_x (m.T.test_x) | needs a GUI\n"
        "\ntest_broken: FAIL [2.0s]\n  Tests: 2, Failures: 1, Errors: 0, Skipped: 0\n"
        "\n  FAILURE: test_y (m.T.test_y)\n  Traceback ... PROBE-TRACE\n"
        "\ntest_noted: PASS [1.5s]\n  Tests: 1, Failures: 0, Errors: 0, Skipped: 0\n"
        "  [ERROR] UNEXPECTED SUCCESS: PROBE-NOTE\n"
        "\n" + "=" * 70 + "\nSUMMARY\n" + "=" * 70 + "\n"
        "  test_quiet: PASS (3 tests, 0 failures, 0 errors) [1.0s]\n"
        "  test_broken: FAIL (2 tests, 1 failures, 0 errors) [2.0s]\n"
        "Total: 6 tests, 1 failures, 0 errors, 1 skipped\n"
    )

    def setUp(self):
        self.report = rt.MayaTestRunner.concise_results(self.RESULTS)

    def test_a_failing_module_is_shown_in_full(self):
        self.assertIn("PROBE-TRACE", self.report)

    def test_a_plain_pass_is_left_to_its_summary_line(self):
        self.assertNotIn("SKIP: test_x", self.report)
        self.assertEqual(self.report.count("test_quiet: PASS"), 1)  # the SUMMARY's

    def test_a_pass_carrying_a_note_is_kept(self):
        self.assertIn("PROBE-NOTE", self.report)

    def test_the_summary_survives_whole(self):
        self.assertIn("Total: 6 tests, 1 failures", self.report)

    def test_text_without_a_summary_is_returned_unchanged(self):
        self.assertEqual(rt.MayaTestRunner.concise_results("partial"), "partial")


class TestTheCommandLine(unittest.TestCase):
    """A flag the runner does not know is refused before anything launches."""

    def _main(self, *argv):
        with mock.patch.object(rt.sys, "argv", ["run_tests.py", *argv]), \
                mock.patch.object(rt, "MayaTestRunner") as built, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = rt.main()
        return code, built, out.getvalue()

    def test_an_unknown_flag_is_a_usage_error_not_a_module(self):
        code, built, out = self._main("--quiet", "core_utils")
        self.assertEqual(code, rt.EXIT_USAGE)
        built.assert_not_called()  # no runner, so no Maya
        self.assertIn("--quiet", out)

    def test_dash_q_is_refused_with_its_history(self):
        """`-q` once meant --quick, which starts a GUI Maya."""
        code, built, out = self._main("-q")
        self.assertEqual(code, rt.EXIT_USAGE)
        built.assert_not_called()
        self.assertIn("--quick", out)

    def test_show_is_handed_to_the_runner(self):
        for argv, wanted in ((["--list"], False), (["--show", "--list"], True)):
            with mock.patch.object(rt.sys, "argv", ["run_tests.py", *argv]),                     mock.patch.object(rt, "MayaTestRunner") as built,                     contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rt.main(), rt.EXIT_OK)
            self.assertIs(built.call_args.kwargs["show"], wanted)

    def test_k_is_collected_and_handed_to_the_runner(self):
        with mock.patch.object(rt.sys, "argv", ["run_tests.py", "--list", "-k", "a", "-k", "b"]), \
                mock.patch.object(rt, "MayaTestRunner") as built, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rt.main(), rt.EXIT_OK)
        self.assertEqual(built.call_args.kwargs["patterns"], ["a", "b"])

    def test_a_full_run_includes_the_mock_tests(self):
        """``mock_tests/`` ran only with ``--mocks``, which no full run passed:
        0.34.0 shipped with one of them failing behind a green ``--all``
        (BACKLOG 2026-11-14). The driver loads their conftest and restores the
        real ``maya`` modules after each, as for any named mock module."""
        with mock.patch.object(rt.sys, "argv", ["run_tests.py", "--all"]), \
                mock.patch.object(rt, "MayaTestRunner") as built, \
                contextlib.redirect_stdout(io.StringIO()):
            rt.main()
        self.assertIs(built.return_value.discover_tests.call_args.kwargs.get("include_mocks"), True)


class TestEveryModuleIsReachedByName(unittest.TestCase):
    """The runner keys a module by its name and resolves it main folder first,
    so a mock module named like a main one never ran (three did: 31 tests)."""

    def test_no_two_test_folders_share_a_module_name(self):
        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        names = [
            name
            for folder in ("", runner.EXTENDED_DIR, runner.MOCKS_DIR)
            for name in runner._discover_in(folder)
        ]
        self.assertEqual(sorted({n for n in names if names.count(n) > 1}), [])


class TestTheGuiMaya(unittest.TestCase):
    """The GUI pass's Maya is a new one, hidden: it takes neither the user's
    focus nor their input. ``--show`` shows it, and ``--keep-maya`` shows it and
    leaves it open for its person until they close it."""

    def _runner(self, **kwargs):
        runner = rt.MayaTestRunner(**kwargs)
        self.addCleanup(runner.results_file.unlink, True)
        return runner

    def test_it_is_mayatks_whole_maya_runner_hidden_unless_asked(self):
        for kwargs, hidden in (({}, True), ({"show": True}, False), ({"keep_maya": True}, False)):
            with self.subTest(**kwargs):
                host = self._runner(**kwargs)._gui_runner()
                self.assertEqual(host.scene_files, "mayatk:MayaWindowSceneFiles")
                self.assertIs(host.hidden, hidden)
                self.assertIsNone(host.timeout, "the runner's own stall clock ends a hung pass")

    def test_a_pass_is_one_call_of_the_suite_driver(self):
        runner, host = self._runner(), _GuiHost(_GuiHost.passes)
        result, out = _gui_pass(self, runner, host)
        self.assertIs(result, True, out)
        self.assertEqual(host.entry["id"], "maya.python.exec")
        self.assertNotIn("QEventLoop", host.code)
        self.assertIn("test_x: PASS", out)
        self.assertIn("test_x: PASS", runner.results_file.read_text(encoding="utf-8"))

    def test_a_maya_left_open_is_waited_for_until_its_person_closes_it(self):
        import threading

        closed = threading.Event()

        def play(config, scope):
            _GuiHost.passes(config)
            closed.wait(20)

        runner, host = self._runner(keep_maya=True), _GuiHost(play)
        result, out = _gui_pass(self, runner, host)
        self.assertIs(result, True, out)  # the results are in while it is still open
        self.assertIn("QEventLoop", host.code)
        self.assertIsNone(runner._gui_chunk.poll())
        threading.Timer(0.2, closed.set).start()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            runner.release()
        self.assertIn("close it to end this run", out.getvalue())
        self.assertTrue(closed.is_set())

    def test_an_interrupted_run_stops_the_maya_it_left_open(self):
        import time

        import pythontk as ptk

        def play(config, scope):
            _GuiHost.passes(config)
            while not scope.poll():
                time.sleep(0.01)
            return ptk.Outcome(op="maya.python.exec", status="cancelled")

        runner = self._runner(keep_maya=True)
        _gui_pass(self, runner, _GuiHost(play))
        chunk = runner._gui_chunk
        runner.release(stop=True)
        self.assertEqual(chunk.outcome.status, "cancelled")

    def test_quick_is_core_utils_through_it(self):
        runner = mock.MagicMock()
        runner.run_tests.return_value = {"dry_run": True}
        with mock.patch.object(rt.sys, "argv", ["run_tests.py", "--quick"]), \
                mock.patch.object(rt, "MayaTestRunner", return_value=runner), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rt.main(), rt.EXIT_OK)
        self.assertEqual(runner.run_tests.call_args.args, (["core_utils"],))
        self.assertIs(runner.run_tests.call_args.kwargs["gui"], True)


class TestReuseKeepsOnlyMayapysThisToolingLaunched(unittest.TestCase):
    """``--reuse`` runs the headless chunks in mayapys this tooling launched and
    keeps between runs (pythontk's ``SessionOperationHost``); it never attaches
    to a Maya. Its old meaning attached to whatever Maya held the port --
    usually the user's -- and reset their scene.

    No Maya: the kept mayapy is a stub session, or the chunk handle a fake.
    """

    def _runner(self, **kwargs):
        runner = rt.MayaTestRunner(reuse_instance=True, **kwargs)
        self.addCleanup(runner.results_file.unlink, True)
        runner.run_dir.mkdir(exist_ok=True)
        return runner

    def _cleanup_chunk_files(self, runner):
        def clean():
            for stale in runner.run_dir.glob(f"chunk_{os.getpid()}_00_*"):
                stale.unlink(missing_ok=True)

        self.addCleanup(clean)

    def test_the_gui_pass_still_launches_a_new_maya(self):
        import pythontk as ptk

        self.assertIs(type(self._runner()._gui_runner()), ptk.BatchOperationHost)  # one instance per call

    def test_reuse_no_longer_routes_the_run_through_the_gui(self):
        runner = mock.MagicMock()
        runner.run_tests.return_value = {"dry_run": True}
        with mock.patch.object(rt.sys, "argv", ["run_tests.py", "--reuse", "core_utils"]), \
                mock.patch.object(rt, "MayaTestRunner", return_value=runner) as built, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rt.main(), rt.EXIT_OK)
        self.assertIs(built.call_args.kwargs["reuse_instance"], True)
        self.assertIs(runner.run_tests.call_args.kwargs["gui"], False)

    def test_the_kept_sessions_are_made_before_the_runs_temp_is_isolated(self):
        """The session's folder must outlive the run: made in the run's
        throwaway temp root, the next run would find no instance to reuse."""
        runner = self._runner()
        order = []
        status = {"failed_modules": [], "not_run": []}
        with mock.patch.object(rt, "_inside_maya", return_value=False), \
                mock.patch.object(runner, "_keep_sessions", side_effect=lambda: order.append("keep") or []), \
                mock.patch.object(runner, "_isolate_temp", side_effect=lambda: order.append("isolate")), \
                mock.patch.object(runner, "_run_headless", return_value=(True, [])), \
                mock.patch.object(runner, "_finalize_results", return_value=status), \
                contextlib.redirect_stdout(io.StringIO()):
            runner.run_tests(["test_x"])
        self.assertEqual(order, ["keep", "isolate"])

    def test_a_chunk_runs_as_a_call_in_its_slots_kept_mayapy(self):
        import json

        runner = self._runner()
        self._cleanup_chunk_files(runner)
        runner._sessions = ["slot-0"]
        runner._free_slots.put(0)
        calls = []

        def kept_chunk(slot, cfg_path, log_path):
            # What the driver does in the kept mayapy, written at once.
            config = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
            with open(config["progress_file"], "w", encoding="utf-8") as f:
                f.write("INIT_DONE\nSTARTED test_x\nFINISHED test_x\nDONE\n")
            with open(config["results_file"], "w", encoding="utf-8") as f:
                f.write("\ntest_x: PASS [0.1s]\n  Tests: 1, Failures: 0, Errors: 0, Skipped: 0\n")
            calls.append(slot)
            return mock.Mock(poll=mock.Mock(return_value=0), pid=4321)

        with mock.patch.object(runner, "_kept_chunk", side_effect=kept_chunk), \
                mock.patch.object(rt.subprocess, "Popen") as fresh, \
                contextlib.redirect_stdout(io.StringIO()):
            result = runner._run_chunk("mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False)
        self.assertEqual(result, (True, []))
        self.assertEqual(calls, [0])
        fresh.assert_not_called()
        self.assertEqual(runner._free_slots.get_nowait(), 0)  # the slot is free again

    def test_a_kept_mayapy_that_cannot_start_hands_the_run_to_fresh_ones(self):
        import pythontk as ptk

        runner = self._runner()
        self._cleanup_chunk_files(runner)
        session = mock.Mock()
        session.queue.worker.return_value = {}
        session.run.return_value = ptk.Outcome.refused(
            "maya.python.exec", "cannot start this session's maya instance: no licence", False
        )
        runner._sessions = [session]
        runner._free_slots.put(0)
        refused = mock.patch.object(
            rt.subprocess, "Popen", side_effect=OSError("launch refused by the test")
        )
        with refused as fresh, contextlib.redirect_stdout(io.StringIO()) as out:
            ok, deferred = runner._run_chunk(
                "mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False
            )
        self.assertIn("no licence", runner._reuse_broken)
        self.assertEqual(fresh.call_count, 1)  # the chunk started over in a fresh one
        self.assertEqual(deferred, ["test_x"])  # which this test refused
        self.assertIn("[REUSE]", out.getvalue())

    def test_killing_a_kept_chunk_cancels_its_call(self):
        import time

        import pythontk as ptk

        session = mock.Mock()
        session.queue.worker.return_value = {"pid": 99}

        def run(entry, request, scope=None, on_progress=None):
            self.assertEqual(entry["id"], "maya.python.exec")
            self.assertIn("run_job", request.args["code"])
            while not scope.poll():
                time.sleep(0.01)
            return ptk.Outcome(op=entry["id"], status="cancelled", error=scope.reason)

        session.run.side_effect = run
        session.host.grace = 1
        log = Path(self._runner().run_dir, f"kept_{os.getpid()}.log")
        self.addCleanup(log.unlink, True)
        chunk = rt._RunnerChunk(session, "_driver.run_job('c', 'l')", log)
        self.assertIsNone(chunk.poll())
        chunk.kill()
        # Back only once the call ended: a run that aborts next leaves none running.
        self.assertEqual((chunk.pid, chunk.poll()), (99, 1))
        self.assertEqual(chunk.wait(10), 1)
        self.assertIsNone(chunk.could_not_start())
        # Why it ended is in the chunk's log, where a crash is read.
        self.assertIn("[kept mayapy] cancelled", log.read_text(encoding="utf-8"))

    def test_a_second_run_on_this_checkout_takes_other_kept_mayapys(self):
        first, second = self._runner(), self._runner()
        first.mayapy = second.mayapy = sys.executable  # never launched here
        mine = first._keep_sessions()
        self.addCleanup(lambda: [s.close() for s in mine])
        theirs = second._keep_sessions()
        self.addCleanup(lambda: [s.close() for s in theirs])
        self.assertEqual(len(mine), first.jobs)
        self.assertTrue(theirs, "every slot was refused")
        self.assertFalse({s.session for s in mine} & {s.session for s in theirs})


class TestAnInSessionRunLeavesTheUsersTempAlone(unittest.TestCase):
    """The runner redirects TEMP for the processes it spawns -- not in-session.

    In the Script Editor (``MayaTestRunner().run_tests``) the runner runs in
    the user's own Maya and spawns nothing; its ``TestSandbox.temp()`` there
    left their session's temp dir in a root deleted when Maya exits, and the
    driver's sandbox, up for the run only, found that guard standing and left
    it standing. The driver gives an in-session run a root of its own.

    No Maya: the session check and the GUI pass are stubbed.
    """

    def _isolations(self, inside_maya):
        runner = rt.MayaTestRunner()
        self.addCleanup(runner.results_file.unlink, True)
        status = {"failed_modules": [], "not_run": []}
        with (
            mock.patch.object(rt, "_inside_maya", return_value=inside_maya),
            mock.patch.object(runner, "_isolate_temp") as isolate,
            mock.patch.object(runner, "_run_gui_pass", return_value=True),
            mock.patch.object(runner, "_finalize_results", return_value=status),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            runner.run_tests(["test_x"], gui=True)
        return isolate.call_count

    def test_in_session_the_temp_dir_is_left_alone(self):
        self.assertEqual(self._isolations(inside_maya=True), 0)

    def test_a_run_the_runner_hosts_still_isolates_its_temp(self):
        self.assertEqual(self._isolations(inside_maya=False), 1)


class _FakeChunk:
    """A mayapy chunk that initializes, starts ``test_x`` and never finishes it;
    it exits on its own after *exits_after* polls (never, by default), and a
    kill does not end it within any wait (*wait_raises*)."""

    def __init__(self, progress, exits_after=None, wait_raises=False):
        progress.write_text("INIT_DONE\nSTARTED test_x\n", encoding="utf-8")
        self.polls = 0
        self.exits_after = exits_after
        self.wait_raises = wait_raises
        self.killed = False
        self.pid = 4242

    def poll(self):
        self.polls += 1
        if self.exits_after is not None and self.polls > self.exits_after:
            return 0
        return None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        if self.wait_raises:
            raise rt.subprocess.TimeoutExpired("mayapy", timeout)
        return 0


class TestAHungChunk(unittest.TestCase):
    """A hung chunk is killed on its module's own budget, and a kill that does
    not take never ends the run.

    ``test_texture_baker`` runs 780-880 s headless against the 900 s default
    ``--module-timeout``: one slow day from being killed as hung, and raising
    the default for every module would make every real hang cost as much. It
    gets its own budget (``MODULE_TIMEOUTS``); the flag stays the floor.

    A killed mayapy that will not exit (held by its license checkout, or stuck
    in a driver call) made ``proc.wait(timeout=30)`` raise ``TimeoutExpired``
    through the run, which then ended with a traceback instead of recording
    the module.
    """

    def setUp(self):
        self.runner = rt.MayaTestRunner()
        self.addCleanup(self.runner.results_file.unlink, True)
        self.runner.run_dir.mkdir(exist_ok=True)
        self.progress = self.runner.run_dir / f"chunk_{os.getpid()}_00_1.progress"
        self.addCleanup(self._remove_chunk_files)

    def _remove_chunk_files(self):
        for stale in self.runner.run_dir.glob(f"chunk_{os.getpid()}_00_*"):
            stale.unlink(missing_ok=True)

    def _run(self, chunk):
        popen = mock.patch.object(rt.subprocess, "Popen", return_value=chunk)
        with popen, contextlib.redirect_stdout(io.StringIO()) as out:
            result = self.runner._run_chunk(
                "mayapy.exe", 0, 1, ["test_x"], {"test_x": "test_x.py"}, False
            )
        return result, out.getvalue()

    def test_a_module_gets_its_own_budget_and_the_flag_stays_the_floor(self):
        self.runner.module_timeout = 900
        self.assertEqual(self.runner._hang_timeout("test_texture_baker"), 1800)
        self.assertEqual(self.runner._hang_timeout("test_x"), 900)
        self.assertEqual(self.runner._hang_timeout(None), 900)
        self.runner.module_timeout = 3000
        self.assertEqual(self.runner._hang_timeout("test_texture_baker"), 3000)

    def test_a_slow_module_within_its_budget_is_not_killed(self):
        self.runner.module_timeout = 0  # any other module would be killed at once
        chunk = _FakeChunk(self.progress, exits_after=2)
        with mock.patch.dict(rt.MODULE_TIMEOUTS, {"test_x": (3600, "slow")}):
            self._run(chunk)
        self.assertFalse(chunk.killed)

    def test_a_kill_that_does_not_take_still_records_and_defers_the_module(self):
        self.runner.module_timeout = 0
        chunk = _FakeChunk(self.progress, wait_raises=True)

        (ok, deferred), out = self._run(chunk)

        self.assertTrue(chunk.killed)
        self.assertEqual((ok, deferred), (True, ["test_x"]), out)
        self.assertIn("test_x: TIMEOUT", self.runner.results_file.read_text())


class TestTheGuiWaitFollowsTests(unittest.TestCase):
    """A GUI pass is stalled only when no TEST has started for the window.

    Bug: the stall clock moved only when a whole module finished, so every
    module longer than the 600 s window was killed while healthy --
    ``test_sequencer`` timed out twice and could never be verified ("no
    module finished in 600s").  The driver's ``TEST <id>`` heartbeat on the
    progress stream now keeps it alive; a real hang still stops it.
    Fixed: 2026-10-10
    """

    def setUp(self):
        self.runner = rt.MayaTestRunner()
        self.addCleanup(self.runner.results_file.unlink, True)
        self.runner.run_dir.mkdir(exist_ok=True)
        stem = self.runner.run_dir / f"gui_wait_{os.getpid()}"
        self.results = stem.with_suffix(".results")
        self.progress = stem.with_suffix(".progress")
        for path in (self.results, self.progress):
            self.addCleanup(path.unlink, True)
        self.progress.write_text("STARTED test_long\n", encoding="utf-8")

    def _wait(self, beat):
        """Wait with a clock that moves 400 s per poll; *beat* starts a test
        on each poll, and the suite completes after the sixth."""
        clock = {"now": 0.0, "polls": 0}

        def sleep(_seconds):
            clock["now"] += 400.0
            clock["polls"] += 1
            if beat:
                with open(self.progress, "a", encoding="utf-8") as fh:
                    fh.write(f"TEST t{clock['polls']}\n")
            if clock["polls"] == 6:
                self.results.write_text(rt.SUITE_COMPLETE_MARKER, encoding="utf-8")

        with (
            mock.patch.object(rt.time, "monotonic", lambda: clock["now"]),
            mock.patch.object(rt.time, "sleep", sleep),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            done = self.runner.wait_for_results(
                self.results,
                mock.Mock(poll=mock.Mock(return_value=None)),
                timeout=99999,
                idle_timeout=600,
                progress_path=self.progress,
            )
        return done, out.getvalue()

    def test_a_long_module_whose_tests_keep_starting_is_waited_for(self):
        done, out = self._wait(beat=True)
        self.assertTrue(done, out)

    def test_no_test_starting_for_the_window_is_still_a_stall(self):
        done, out = self._wait(beat=False)
        self.assertFalse(done)
        self.assertIn("no test started in 600s", out)

    def test_a_maya_that_ended_is_not_waited_for(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            done = self.runner.wait_for_results(
                self.results, mock.Mock(poll=mock.Mock(return_value=1)), timeout=99999
            )
        self.assertFalse(done)
        self.assertIn("Maya ended before the suite did", out.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
