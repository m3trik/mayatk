# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk's operations: the ``maya`` host (MayaSceneFiles) and its declarations.

The round trip launches a FRESH mayapy per call, never this session: that is
the batch runner's contract, so it is what the test exercises (an MCP session
keeps one instance instead: pythontk's ``test_session_operation_host.py``).
"""

import os
import unittest
from unittest import mock

import maya.cmds as cmds
import pythontk as ptk

import mayatk.operations as declarations
from mayatk.env_utils.maya_scene_files import MayaSceneFiles, MayaWindowSceneFiles

from base_test import MayaTkTestCase


class TestMayaOperations(MayaTkTestCase):
    def test_the_committed_catalog_is_current(self):
        self.assertEqual(ptk.OperationProvider.problems(declarations.__name__), [])

    def test_find_mayapy_finds_an_interpreter(self):
        path = MayaSceneFiles.find_mayapy()
        self.assertTrue(path and os.path.isfile(path), path)
        self.assertTrue(ptk.AppLauncher.looks_like_python(path), path)

    def test_an_instance_works_in_a_scratch_project(self):
        """mayapy opens the project the user's preferences name, so a write by a
        relative name landed there. Added: 2026-12-23"""
        catalog = ptk.OperationCatalog.discover(
            ["mayatk.operations"], hosts={"maya": MayaSceneFiles.operation_host()}
        )
        code = "import maya.cmds as cmds\ncmds.workspace(query=True, rootDirectory=True)"
        done = catalog.run("maya.python.exec", {"code": code}, apply=True)
        self.assertTrue(done.ok, done.error)
        temp = os.path.realpath(ptk.TempArtifacts.root()).replace("\\", "/")
        self.assertIn(temp.lower(), str(done.result).replace("\\", "/").lower())

    def test_the_scratch_project_is_not_kept_as_the_last_one(self):
        """Maya records the current project as the last one each time it saves its
        preferences, and the user's next Maya opens it: here in a folder that stands
        in for theirs."""
        catalog = ptk.OperationCatalog.discover(
            ["mayatk.operations"], hosts={"maya": MayaSceneFiles.operation_host()}
        )
        code = (
            "import maya.cmds as cmds, maya.mel as mel\n"
            "try: mel.eval('syncGlobalOptVars')\n"
            "except RuntimeError: pass  # its last lines read a window, and here is none\n"
            "cmds.internalVar(userPrefDir=True), cmds.optionVar(query='lastLocalWS')"
        )
        with ptk.TempArtifacts.scoped("maya_app_dir") as store:
            home = store.dir_path()
            with mock.patch.dict(os.environ, MAYA_APP_DIR=home):
                done = catalog.run("maya.python.exec", {"code": code}, apply=True)
        self.assertTrue(done.ok, done.error)
        said = str(done.result["value"]).replace("\\\\", "/").replace("\\", "/")
        self.assertIn(os.path.basename(home), said, "not the stand-in's preferences")
        self.assertNotIn("maya_workspace", said)

    def test_an_instance_opens_a_panel_unseen_and_hands_back_its_picture(self):
        catalog = ptk.OperationCatalog.discover(
            ["mayatk.operations"], hosts={"maya": MayaSceneFiles.operation_host()}
        )
        code = (
            "from qtpy import QtWidgets\nfrom uitk.testing import PanelStage\n"
            "with PanelStage.open(lambda: QtWidgets.QPushButton('Go')) as stage:\n"
            "    stage.click('Go')\n    path = stage.picture()\npath"
        )
        done = catalog.run("maya.python.exec", {"code": code}, apply=True)
        self.assertTrue(done.ok, done.error)
        self.assertTrue(os.path.isfile(done.result["value"]), done.result)

    def test_code_runs_in_a_fresh_mayapy_saves_what_it_saves_and_is_never_planned(self):
        store = ptk.TempArtifacts.scoped("mtk_ops_test")
        scene = os.path.join(store.dir_path(), "ops_scene.ma")
        cmds.file(new=True, force=True)
        cmds.shadingNode("lambert", asShader=True, name="M_old")
        cmds.file(rename=scene)
        cmds.file(save=True, type="mayaAscii")
        catalog = ptk.OperationCatalog.discover(
            ["mayatk.operations"], hosts={"maya": MayaSceneFiles.operation_host()}
        )
        args = {"code": 'import maya.cmds as cmds\ncmds.rename("M_old", "M_new")'}

        plan = catalog.run("maya.python.exec", args, scenes=[scene])
        self.assertEqual(plan.status, "failed")
        self.assertIn("no dry run", plan.error)  # code has no plan: apply runs it
        cmds.file(scene, open=True, force=True)
        self.assertTrue(cmds.objExists("M_old"), "a refused plan touched the scene")

        left = catalog.run("maya.python.exec", args, apply=True, scenes=[scene])
        self.assertTrue(left.ok, left.error)
        cmds.file(scene, open=True, force=True)
        self.assertTrue(cmds.objExists("M_old"), "code that saved nothing changed the file")
        saved = {"code": args["code"] + "\ncmds.file(save=True)"}
        done = catalog.run("maya.python.exec", saved, apply=True, scenes=[scene])
        self.assertTrue(done.ok, done.error)
        cmds.file(scene, open=True, force=True)
        self.assertEqual((cmds.objExists("M_new"), cmds.objExists("M_old")), (True, False))
        cmds.file(new=True, force=True)
        store.cleanup()


class TestOnAnotherMachine(MayaTkTestCase):
    """``run_on``: what it hands the remote runner, and what it does to the open scene. No machine is reached here:
    pythontk's ``test_remote_workspace.py`` holds the trip itself."""

    def setUp(self):
        super().setUp()
        self.store = ptk.TempArtifacts.scoped("mtk_run_on")
        self.addCleanup(self.store.cleanup)
        self.scene = os.path.join(self.store.dir_path(), "far.ma")
        cmds.file(new=True, force=True)
        self.calls = []
        self.outcome = ptk.Outcome(op="maya.python.exec", status="done")
        test = self

        class Runner:
            def __init__(self, host, remote, name, packages=(), on_output=None):
                self.told = dict(host=host, name=name, packages=tuple(packages))

            def run(self, entry, request, scope=None, on_progress=None):
                test.calls.append(dict(self.told, op=entry["id"], request=request))
                return test.outcome

        machine = mock.MagicMock()
        for target, stand_in in (("RemoteWorkspace", machine), ("RemoteOperationHost", Runner)):
            patch = mock.patch.object(ptk, target, stand_in)
            patch.start()
            self.addCleanup(patch.stop)
        self.machine = machine

    def _saved(self):
        cmds.file(rename=self.scene)
        cmds.file(save=True, type="mayaAscii")

    def test_the_open_scene_goes_with_the_code(self):
        self._saved()
        MayaWindowSceneFiles.run_on("farm", "1 + 1", packages=("demos",), timeout=60)
        call = self.calls[0]
        self.machine.named.assert_called_once_with("farm")
        self.assertEqual((call["op"], call["name"], call["packages"]), ("maya.python.exec", "maya_window", ("demos",)))
        self.assertEqual(call["request"].args, {"code": "1 + 1"})
        self.assertEqual([os.path.normcase(s) for s in call["request"].scenes], [os.path.normcase(os.path.abspath(self.scene))])
        self.assertEqual(call["host"].timeout, 60)

    def test_a_scene_with_unsaved_changes_does_not_go(self):
        self._saved()
        cmds.polyCube()
        with self.assertRaisesRegex(RuntimeError, "save the scene first"):
            MayaSceneFiles.run_on("farm", "1")
        self.assertEqual(self.calls, [])

    def test_a_scene_never_saved_does_not_go(self):
        with self.assertRaisesRegex(RuntimeError, "save the scene first"):
            MayaSceneFiles.run_on("farm", "1")

    def test_the_open_scene_is_read_again_only_when_the_run_changed_it(self):
        self._saved()
        there = cmds.polyCube(name="made_there")[0]
        cmds.file(save=True)
        cmds.file(new=True, force=True)
        cmds.file(self.scene, open=True, force=True)
        cmds.delete(there)
        cmds.file(modified=False)
        MayaSceneFiles.run_on("farm", "1")
        self.assertFalse(cmds.objExists(there), "read again with nothing changed")
        self.outcome.changes.append(ptk.Change("write", self.scene))
        MayaSceneFiles.run_on("farm", "1")
        self.assertTrue(cmds.objExists(there), "the scene that came back was not opened")

    def test_work_done_here_during_the_run_is_never_opened_over(self):
        """A run takes hours; the scene that came back was opened with force, whatever had been done in it here."""
        self._saved()
        self.outcome.changes.append(ptk.Change("write", self.scene))
        run = ptk.RemoteOperationHost.run

        def meanwhile(*args, **kwargs):
            cmds.polyCube(name="made_here")
            return run(*args, **kwargs)

        with mock.patch.object(ptk.RemoteOperationHost, "run", meanwhile):
            outcome = MayaSceneFiles.run_on("farm", "1")
        self.assertTrue(cmds.objExists("made_here"))
        self.assertEqual([issue.code for issue in outcome.issues], ["scene.not_reopened"])

    def test_a_scene_finds_its_files_where_they_are_now(self):
        self.addCleanup(lambda: cmds.dirmap(enable=False))
        self.addCleanup(lambda: cmds.dirmap(unmapDirectory="Q:/away"))
        MayaSceneFiles.moved(mock.Mock(), [("Q:/away", "R:/here")])
        self.assertEqual(cmds.dirmap(convertDirectory="Q:/away/maps/wall.png"), "R:/here/maps/wall.png")


class TestMayaWindow(MayaTkTestCase):
    """The whole Maya a runner starts. None is started here: a run's GUI pass is one."""

    def test_it_is_hidden_unless_someone_asks_to_see_it(self):
        """Nobody asked to see a Maya a test or a recording starts, and its window took the person's focus."""
        self.assertTrue(MayaWindowSceneFiles.operation_host().hidden)
        heard = []
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            shown = MayaWindowSceneFiles.operation_host("maya.exe", timeout=9, on_output=heard.append, show=True)
        self.assertFalse(shown.hidden)
        self.assertEqual((shown.app, shown.timeout, shown.on_output), ("maya.exe", 9, heard.append))
        self.assertNotIn("QT_QPA_PLATFORM", shown.env)  # a test run's own: this Maya draws
        # Another machine's run takes a runner's environment as what to add there: this machine's stays here.
        self.assertIsNone(MayaWindowSceneFiles.operation_host().env)

    def test_a_script_is_let_in_once_a_viewport_shows(self):
        """The panes come up as Maya idles, up to 30 s after a loaded machine's Maya lets a script in, and not while the
        script runs: one let in at once worked to its end in a window whose viewports drew nothing."""
        import maya.cmds as cmds

        shown = [[], [], ["modelPanel4", "outlinerPanel1"]]
        with mock.patch.object(cmds, "getPanel", side_effect=lambda **k: ["modelPanel4"] if "type" in k else shown.pop(0)):
            self.assertTrue(MayaWindowSceneFiles._await_viewport())
        self.assertEqual(shown, [])
        with mock.patch.object(cmds, "getPanel", return_value=None), mock.patch.object(
            MayaWindowSceneFiles, "VIEWPORT_TIMEOUT", 0.1
        ), mock.patch("builtins.print") as said:
            self.assertFalse(MayaWindowSceneFiles._await_viewport())  # a layout without one is used as it is
        self.assertIn("no viewport", said.call_args[0][0])

    def test_find_maya_finds_the_program_not_its_python(self):
        path = MayaWindowSceneFiles.find_maya()
        self.assertTrue(path and os.path.isfile(path), path)
        self.assertFalse(ptk.AppLauncher.looks_like_python(path), path)

    def test_the_script_runs_and_the_end_follows_even_a_script_that_fails(self):
        """The line Maya is started with, run in this Maya with the end stood in for.

        Bug (2026-12-27): the script ran inside the line's own MEL command, which is one undo step until it ends:
        ``cmds.undo()`` in a script, a window suite's tests included, undid nothing."""
        import maya.mel as mel
        import maya.utils

        base = ptk.TempArtifacts.scoped("mtk_window").dir_path()
        for name in ("plain", "Bob's jobs", "a `b` $c %d"):  # a machine's folder is whatever its owner named it
            with self.subTest(folder=name):
                folder = os.path.join(base, name)
                os.makedirs(folder)
                ran, script = os.path.join(folder, "it ran.txt"), os.path.join(folder, "serve.py")
                with open(script, "w", encoding="utf-8") as f:
                    f.write("open(%r, 'w').close()\nraise RuntimeError('a run that fails')\n" % ran)
                queued = []
                flag, line = MayaWindowSceneFiles._launch_args(script)
                self.assertEqual(flag, "-command")
                self.assertNotIn("\n", line)
                deferred = 'evalDeferred -lowestPriority '
                self.assertTrue(line.startswith(deferred), line)
                with mock.patch.object(MayaWindowSceneFiles, "_end") as end, mock.patch(
                    "mayatk.MayaWindowSceneFiles", MayaWindowSceneFiles
                ), mock.patch.object(maya.utils, "executeDeferred", queued.append):
                    mel.eval("eval " + line[len(deferred):])
                    self.assertFalse(os.path.isfile(ran), "the script ran inside the MEL command")
                    exec(queued.pop(), {})
                self.assertTrue(os.path.isfile(ran), "the script did not run")
                end.assert_called_once_with()

    def test_it_ends_the_one_way_a_whole_maya_ends_at_once(self):
        """``os._exit`` after a kill of its own runs what the kill was to skip (``ptk.ProcessExit``'s module docstring)."""
        with mock.patch.object(ptk.ProcessExit, "hard_exit") as gone, mock.patch("os._exit") as raced, mock.patch(
            "ctypes.windll", create=True
        ):
            MayaWindowSceneFiles._end()
        gone.assert_called_once_with(0)
        raced.assert_not_called()


if __name__ == "__main__":
    unittest.main()
