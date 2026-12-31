# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils._scene_text: a scene file of any format as a ``.ma``, read
by a Maya of the tool's own when the open one would have to import it."""

import os
import tempfile
import types
import unittest
from unittest import mock

import maya.cmds as cmds
import pythontk as ptk

from mayatk.env_utils._env_utils import EnvUtils
from mayatk.env_utils._reference_file import ReferenceFile
from mayatk.env_utils._scene_text import SceneText
from mayatk.env_utils.ma_saving import MaSaving

from base_test import MayaTkTestCase

#: A plug-in with one node type, which no Maya finds by its name.
_PLUGIN = """
import maya.api.OpenMaya as om

def maya_useNewAPI(): pass

class Ghost(om.MPxNode): pass

TYPE = om.MTypeId(0x7F123)

def fill():
    Ghost.addAttribute(om.MFnNumericAttribute().create("amount", "am", om.MFnNumericData.kDouble, 3.0))

def initializePlugin(plugin):
    om.MFnPlugin(plugin).registerNode("mtkTestGhost", TYPE, Ghost, fill)

def uninitializePlugin(plugin):
    om.MFnPlugin(plugin).deregisterNode(TYPE)
"""


class _Files(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)
        self.folder = folder.name.replace("\\", "/")

    def _save(self, name):
        """The open scene as *name* in the folder; a new one is open after it."""
        path = f"{self.folder}/{name}"
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaBinary" if name.endswith(".mb") else "mayaAscii", force=True)
        cmds.file(new=True, force=True)
        return path

    def _boxed(self, name, group="IN"):
        """A file of a box in a group."""
        cmds.parent(cmds.polyCube(name="BOX")[0], cmds.group(empty=True, name=group))
        return self._save(name)

    def _told(self, path, **options):
        """The file at *path* read, and what the log announced and warned of."""
        said = []
        with mock.patch.object(SceneText.logger, "notice", lambda text, *_: said.append(text)):
            with mock.patch.object(SceneText.logger, "warning", lambda text, *_: said.append(text)):
                return ReferenceFile(path, **options), said

    @staticmethod
    def _kept():
        """The files in the store of kept texts."""
        store = ptk.UserConfig.cache_dir("scene_text")
        return sorted(os.listdir(store)) if os.path.isdir(store) else []


class TestWhatIsKeptOfAFile(_Files):
    """What is read again, and what is said of it. The Maya that reads is this one here."""

    def setUp(self):
        super().setUp()
        self.runs = 0

        def here(work, *args, artifact, **_run):
            self.runs += 1
            warnings = work(*args)
            cmds.file(new=True, force=True)
            return types.SimpleNamespace(warnings=warnings)

        patched = mock.patch.object(MaSaving, "_apart", here)
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_ma_that_is_all_of_its_scene_is_read_as_it_stands(self):
        path = self._boxed("one.ma")
        kept = self._kept()
        self.assertEqual(os.path.normcase(SceneText(path).path), os.path.normcase(os.path.abspath(path)))
        self.assertEqual((self.runs, self._kept()), (0, kept))

    def test_no_other_format(self):
        with self.assertRaisesRegex(RuntimeError, "rig.obj is none of .ma, .mb, .fbx, .blend"):
            SceneText("rig.obj")

    def test_references(self):
        """What the file changed of one is in its text, and what is not loaded or not
        there is said, each time. One that changes has it read again."""
        for name, group in (("inner.ma", "IN"), ("off.ma", "OFF"), ("gone.ma", "GONE")):
            self._boxed(name, group)
        for name in ("inner", "off", "gone"):
            cmds.file(f"{self.folder}/{name}.ma", reference=True, namespace=name)
        cmds.setAttr("inner:BOX.translateX", 7)
        cmds.parent("inner:IN", cmds.group(empty=True, name="OWN"))
        cmds.file(unloadReference="offRN")
        outer = self._save("outer.ma")
        os.remove(f"{self.folder}/gone.ma")
        there = {name: SceneText._stamp(f"{self.folder}/{name}") for name in os.listdir(self.folder)}

        reference, said = self._told(outer)
        box = "|OWN|inner:IN|inner:BOX"
        self.assertIn(box, reference.nodes)
        with reference.part([box], below=False) as part, open(part) as file:
            self.assertRegex(file.read(), r'setAttr ".t" -type "double3" 7 0 0')
        self.assertIn("Reading outer.ma in a Maya with no window", said[0])
        self.assertEqual(len(said), 3)
        self.assertRegex("|".join(said), r"outer\.ma: Left out: [^|]*/off\.ma, which it references, is not loaded in it")
        self.assertRegex("|".join(said), r"outer\.ma: Left out: [^|]*/gone\.ma, which it references, is not there")
        self.assertEqual(
            {name: SceneText._stamp(f"{self.folder}/{name}") for name in os.listdir(self.folder)}, there
        )

        again, said_again = self._told(outer)
        self.assertEqual((again.nodes, said_again, self.runs), (reference.nodes, said[1:], 1))

        self.assertTrue(reference.stands())
        cmds.group(empty=True, name="LATER")
        self._save("inner.ma")
        self.assertFalse(reference.stands())
        changed, _said = self._told(outer)
        self.assertIn("|inner:LATER", changed.nodes)
        self.assertEqual(self.runs, 2)

    def test_a_scene_the_file_is_saved_from_anew(self):
        path = self._boxed("one.mb")
        self.assertIn("|IN|BOX", self._told(path)[0].nodes)
        self._boxed("one.mb", "ANOTHER")
        self.assertIn("|ANOTHER|BOX", self._told(path)[0].nodes)
        self.assertEqual(self.runs, 2)


class TestAMayaOfTheToolsOwn(_Files):
    """The Maya with no window itself."""

    @unittest.skipUnless(cmds.about(batch=True), "a Maya with a window asks before it loads a plug-in of a temp folder")
    def test_a_plugin_that_only_the_open_maya_has(self):
        """A node of one that is not loaded is left out and named; once it is loaded here,
        that Maya loads it too."""
        plugin = f"{self.folder}/mtk_test_ghost.py"
        with open(plugin, "w") as file:
            file.write(_PLUGIN)

        def unload():
            cmds.file(new=True, force=True)
            if cmds.pluginInfo("mtk_test_ghost.py", query=True, loaded=True):
                cmds.unloadPlugin("mtk_test_ghost.py")

        self.addCleanup(unload)
        cmds.loadPlugin(plugin, quiet=True)
        cmds.connectAttr(
            f"{cmds.createNode('mtkTestGhost', name='GHOST')}.amount", f"{cmds.polyCube(name='BOX')[0]}.translateY"
        )
        path = self._save("ghost.mb")
        unload()

        def drives(reference):
            with reference.part(["|BOX"]) as part, open(part) as file:
                return 'createNode mtkTestGhost -n "GHOST"' in file.read()

        without, said = self._told(path)
        self.assertFalse(drives(without))
        self.assertIn("GHOST", said[1])
        self.assertIn("To have them, load mtk_test_ghost", said[2])
        cmds.loadPlugin(plugin, quiet=True)
        having, said = self._told(path)
        self.assertTrue(drives(having))
        self.assertEqual(len(said), 1)  # that it is read again, and nothing left out

    def test_a_file_it_cannot_read(self):
        path = self._boxed("half.mb")
        with open(path, "rb") as file:
            data = file.read()
        with open(path, "wb") as file:
            file.write(data[: len(data) // 2])
        kept = self._kept()
        with self.assertRaisesRegex(RuntimeError, r"^half\.mb is read by a Maya with no window.*Save it as a \.ma file"):
            self._told(path)
        self.assertEqual(self._kept(), kept)

    def test_one_that_does_not_start(self):
        """The file to save instead is one with nothing left for a Maya to look up."""
        self._boxed("inner.ma")
        cmds.file(f"{self.folder}/inner.ma", reference=True, namespace="inner")
        for path, wanted in (
            (self._save("outer.ma"), r"could not: .+\. Save it as a \.ma file with its references imported"),
            (self._boxed("one.mb"), r"could not: .+\. Save it as a \.ma file and choose that instead"),
        ):
            with mock.patch.object(EnvUtils, "python_executable", return_value=f"{self.folder}/none.exe"):
                with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, wanted):
                    self._told(path)

    def test_a_cancel(self):
        path, kept, told = self._boxed("one.mb"), self._kept(), []

        def stop(_current, _total, message):
            told.append(message)
            return len(told) < 5

        with self.assertRaises(ptk.OperationCancelled):
            self._told(path, progress=stop)
        self.assertEqual(told[0], "Starting a Maya with no window")
        self.assertEqual(self._kept(), kept)


if __name__ == "__main__":
    unittest.main()
