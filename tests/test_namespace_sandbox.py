# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils.namespace_sandbox module: a file's objects
imported into a namespace of their own, and gone again."""

import os
import tempfile
import unittest
from unittest import mock

import maya.cmds as cmds
import maya.mel as mel

from mayatk.env_utils.namespace_sandbox import NamespaceSandbox

from base_test import MayaTkTestCase


class TestABlenderSceneAsAReference(MayaTkTestCase):
    """A ``.blend`` is compared with the open scene as any other reference is: converted as
    the Reference Manager converts one, once for as long as the file stays as it is, and
    imported under a namespace of its own."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.blend = os.path.join(folder.name, "master.blend")
        with open(self.blend, "wb") as fh:
            fh.write(b"BLENDER")
        self.converted = []

        def convert_file(_importer, src, out, **_options):
            self.converted.append(src)
            with open(out, "w") as fh:
                fh.write(
                    '//Maya ASCII 2025 scene\nrequires maya "2025";\n'
                    'createNode transform -n "Grp";\ncreateNode transform -n "Kid" -p "Grp";\n'
                )
            return out

        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        patched = mock.patch.object(BlenderSceneImport, "convert_file", convert_file)
        patched.start()
        self.addCleanup(patched.stop)

    def test_it_lands_in_a_namespace_beside_its_like(self):
        cmds.createNode("transform", name="Kid", parent=cmds.createNode("transform", name="Grp"))
        sandbox = NamespaceSandbox(dry_run=False)
        self.addCleanup(sandbox.cleanup_all_namespaces)
        landed = sandbox.import_with_namespace(self.blend)
        self.assertEqual(sorted(n.rsplit("|", 1)[-1].split(":")[-1] for n in landed["transforms"]), ["Grp", "Kid"])
        self.assertTrue(all(":" in n for n in landed["transforms"]))
        self.assertTrue(cmds.objExists("|Grp|Kid"))

    def test_converted_once_until_the_file_changes(self):
        for _ in range(2):  # the compare, then a pull, each in a sandbox of its own
            sandbox = NamespaceSandbox(dry_run=False)
            self.assertTrue(sandbox.import_with_namespace(self.blend))
            sandbox.cleanup_all_namespaces()
        self.assertEqual(len(self.converted), 1)
        with open(self.blend, "ab") as fh:
            fh.write(b" changed")
        sandbox = NamespaceSandbox(dry_run=False)
        self.assertTrue(sandbox.import_with_namespace(self.blend))
        sandbox.cleanup_all_namespaces()
        self.assertEqual(len(self.converted), 2)

    def test_a_dry_run_converts_nothing(self):
        self.assertEqual(NamespaceSandbox(dry_run=True).import_with_namespace(self.blend)["transforms"], [])
        self.assertEqual(self.converted, [])


class TestNamespaceCleanup(MayaTkTestCase):
    """What is removed of an import, and of none other."""

    def test_an_undone_import_is_freed_with_the_undo_queue(self):
        """Maya crashes on the removal of a namespace that is freed once the next scene is
        open, so nothing in the undo of an import may keep it."""
        import gc

        from mayatk.env_utils.namespace_sandbox import _ImportRemoval

        def alive():
            return sum(isinstance(one, _ImportRemoval) for one in gc.get_objects())

        gc.collect()
        before = alive()
        gc.disable()
        self.addCleanup(gc.enable)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "part.ma")
            with open(path, "w", encoding="utf-8") as file:
                file.write('//Maya ASCII 2025 scene\ncreateNode transform -n "Grp";\n')
            NamespaceSandbox(dry_run=False).import_with_namespace(path)
        self.assertEqual(alive(), before + 1)
        cmds.undo()
        cmds.redo()
        cmds.undo()
        cmds.flushUndo()
        self.assertEqual(alive(), before)

    def test_cleanup_unmanaged_namespace_returns_false(self):
        sb = NamespaceSandbox(dry_run=False)
        # Not in active_namespaces → returns False
        self.assertFalse(sb.cleanup_import("never_tracked"))

    def test_cleanup_actual_namespace_removes_it(self):
        sb = NamespaceSandbox(dry_run=False)
        cmds.namespace(add="real_ns_for_cleanup")
        sb._active_namespaces.append("real_ns_for_cleanup")
        sb.cleanup_import("real_ns_for_cleanup")
        self.assertFalse(cmds.namespace(exists="real_ns_for_cleanup"))

    def test_a_locked_node_does_not_keep_an_import(self):
        """Added: 2026-12-23"""
        sb = NamespaceSandbox(dry_run=False)
        cmds.namespace(add="locked_import")
        for name in "abc":
            node = cmds.group(empty=True, name=f"locked_import:{name}")
            cmds.lockNode(node, lock=name == "b")
        sb._active_namespaces.append("locked_import")
        sb.cleanup_all_namespaces()
        self.assertFalse(cmds.namespace(exists="locked_import"))

    def test_the_sweep_takes_every_import_and_nothing_else(self):
        """Bug: Hierarchy Sync's own sweep took a namespace with the prefix
        anywhere in its name, a person's too, moved what an import had in a
        namespace of its own into the scene, and kept a locked node; the
        sandbox's missed an import below another namespace and wanted an
        instance. Fixed: 2026-12-23"""
        for namespace in (
            "temp_import_1",
            "temp_import_1:char",
            "mine",
            "mine:temp_import_2",
            "my_temp_import_rig",
            "temp_import_mine",
        ):
            cmds.namespace(add=namespace)
            node = cmds.group(empty=True, name=f"{namespace}:node")
            cmds.lockNode(node, lock=namespace.startswith("temp_import_1"))
        NamespaceSandbox.cleanup_all_temp_namespaces_force()
        self.assertEqual(
            sorted(cmds.ls("*node", type="transform", recursive=True)),
            ["mine:node", "my_temp_import_rig:node", "temp_import_mine:node"],
        )
        spaces = cmds.namespaceInfo(":", listOnlyNamespaces=True, recurse=True)
        self.assertEqual(
            sorted(set(spaces) - {"UI", "shared"}),
            ["mine", "my_temp_import_rig", "temp_import_mine"],
        )
        NamespaceSandbox().cleanup_all_temp_namespaces_force()  # an instance's too


class TestImportRoundTrip(MayaTkTestCase):
    """Files imported and removed again."""

    def setUp(self):
        super().setUp()
        cmds.loadPlugin("fbxmaya", quiet=True)
        self.tempdir = tempfile.mkdtemp(prefix="ns_roundtrip_")
        root = cmds.group(em=True, name="RT_ROOT")
        child = cmds.polyCube(name="RT_BOX")[0]
        cmds.parent(child, root)
        self.ma_path = os.path.join(self.tempdir, "rt.ma")
        self.fbx_path = os.path.join(self.tempdir, "rt.fbx")
        cmds.select("RT_ROOT", replace=True)
        cmds.file(self.ma_path, exportSelected=True, type="mayaAscii", force=True)
        mel.eval("FBXResetExport")
        mel.eval('FBXExport -f "{}" -s'.format(self.fbx_path.replace("\\", "/")))
        cmds.file(new=True, force=True)

    def tearDown(self):
        for f in os.listdir(self.tempdir):
            try:
                os.remove(os.path.join(self.tempdir, f))
            except Exception:
                pass
        try:
            os.rmdir(self.tempdir)
        except Exception:
            pass
        super().tearDown()

    def _broken_scene(self):
        """The scene again, with an error at its end."""
        broken = os.path.join(self.tempdir, "broken.ma")
        with open(self.ma_path) as src, open(broken, "w") as dst:
            dst.write(
                src.read().replace(
                    "// End of",
                    'createNode transform -n "AFTER";\nsetAttr ".noSuchAttr" 5;\n// End of',
                )
            )
        return broken

    def test_an_import_that_fails_leaves_nothing_behind(self):
        """Bug: Maya brings in what it read of a file before an error, in a
        namespace nobody tracked. Fixed: 2026-12-23"""
        spaces = cmds.namespaceInfo(listOnlyNamespaces=True, recurse=True)
        nodes = cmds.ls(dag=True)
        sandbox = NamespaceSandbox(dry_run=False)
        with mock.patch.object(sandbox.logger, "error") as error:
            self.assertIsNone(sandbox.import_with_namespace(self._broken_scene()))
        self.assertIn("broken.ma", str(error.call_args_list))
        self.assertEqual(cmds.namespaceInfo(listOnlyNamespaces=True, recurse=True), spaces)
        self.assertEqual(cmds.ls(dag=True), nodes)

    def test_an_undo_after_an_import_that_fails_brings_none_of_it_back(self):
        """The import empties Maya's undo queue, an error or not, so nothing of
        a person's is lost with the removal's own steps. Added: 2026-12-23"""
        broken = self._broken_scene()
        cmds.undoInfo(state=True, infinity=True)
        cmds.group(empty=True, name="MINE")
        with self.assertRaises(RuntimeError):
            cmds.file(broken, i=True, namespace="raw", mergeNamespacesOnClash=False)
        self.assertTrue(cmds.undoInfo(query=True, undoQueueEmpty=True))
        cmds.namespace(removeNamespace="raw", deleteNamespaceContent=True)

        cmds.undoInfo(openChunk=True)
        try:
            self.assertIsNone(NamespaceSandbox(dry_run=False).import_with_namespace(broken))
        finally:
            cmds.undoInfo(closeChunk=True)
        cmds.group(empty=True, name="NEXT")
        cmds.undo()
        self.assertFalse(cmds.objExists("NEXT"))
        self.assertTrue(cmds.objExists("MINE"))
        while not cmds.undoInfo(query=True, undoQueueEmpty=True):
            cmds.undo()
        self.assertFalse(cmds.ls("*:RT_ROOT", recursive=True))

    def _temp_spaces(self):
        spaces = cmds.namespaceInfo(":", listOnlyNamespaces=True, recurse=True)
        return [ns for ns in spaces if ns.startswith("temp_import_")]

    def test_an_import_is_an_undo_step_of_its_own(self):
        """Bug: an undo of what was done with an import brought it into the scene
        again, and nothing removed it. Fixed: 2026-12-24"""
        cmds.undoInfo(state=True, infinity=True)
        sb = NamespaceSandbox(dry_run=False)
        info = sb.import_with_namespace(self.ma_path)
        box = next(t for t in info["transforms"] if t.endswith(":RT_BOX"))
        taken = cmds.rename(cmds.parent(box, world=True)[0], ":TAKEN")
        sb.cleanup_all_namespaces()
        for _round in range(2):
            for _step in range(8):  # what it was made of, last of all
                if not cmds.undoInfo(query=True, undoQueueEmpty=True):
                    cmds.undo()
            self.assertFalse(cmds.ls("*RT_*", taken, recursive=True))
            self.assertEqual(self._temp_spaces(), [])
            while not cmds.undoInfo(query=True, redoQueueEmpty=True):
                cmds.redo()
            self.assertEqual(cmds.ls("*RT_*", type="transform", recursive=True), [])
            self.assertEqual(self._temp_spaces(), [])
            self.assertEqual(cmds.polyEvaluate(taken, vertex=True), 8)

    def test_an_import_leaves_the_selection_and_the_frame(self):
        """Bug: an FBX's import moved the current frame. Fixed: 2026-12-24"""
        cmds.polyCube(name="MINE")
        for source in (self.ma_path, self.fbx_path):
            with self.subTest(source=os.path.basename(source)):
                cmds.currentTime(7)
                cmds.select("MINE.f[1]")
                self.assertTrue(NamespaceSandbox(dry_run=False).import_with_namespace(source))
                self.assertEqual(cmds.currentTime(query=True), 7)
                self.assertEqual(cmds.ls(selection=True), ["MINE.f[1]"])

    def test_an_import_has_no_note_that_a_gui_maya_rewires(self):
        """Bug: a GUI Maya rewires the ``materialInfo`` of a material at each change
        of it, so the undo of a pull, and its redo, stopped halfway and left the
        import in the scene (``test_hierarchy_sync`` shows it in a GUI Maya only).
        Fixed: 2026-12-24"""
        box = cmds.polyCube(name="RT_WORN")[0]
        shader = cmds.shadingNode("lambert", asShader=True, name="RT_MAT")
        group = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="RT_SG"
        )
        cmds.sets(box, edit=True, forceElement=group)
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        mine = cmds.ls(type="materialInfo")
        self.assertTrue(mine)
        cmds.lockNode(mine, lock=True)
        worn = os.path.join(self.tempdir, "worn.ma")
        cmds.select(box)
        cmds.file(worn, exportSelected=True, type="mayaAscii", force=True)
        with open(worn) as file:
            self.assertIn("createNode materialInfo", file.read())
        self.assertTrue(NamespaceSandbox(dry_run=False).import_with_namespace(worn))
        self.assertTrue(cmds.ls("temp_import_*:RT_SG"))
        self.assertEqual(cmds.ls(type="materialInfo"), mine)

    def test_an_import_brings_no_manager(self):
        """Bug: in a batch Maya, which has none of its own, the import's became the
        scene's, which nothing deletes: the whole import stayed. Every file a GUI
        Maya saves with a blend shape has them. Fixed: 2026-12-24"""
        kinds = ("shapeEditorManager", "poseInterpolatorManager")
        managed = os.path.join(self.tempdir, "managed.ma").replace("\\", "/")
        with open(self.ma_path) as src, open(managed, "w") as dst:
            made = "".join(f'createNode {kind} -n "{kind}";\n' for kind in kinds)
            dst.write(src.read().replace("// End of", f"{made}// End of"))
        sb = NamespaceSandbox(dry_run=False)
        self.assertTrue(sb.import_with_namespace(managed))
        self.assertFalse(cmds.ls("temp_import_*:*", type=kinds))
        sb.cleanup_all_namespaces()
        self.assertEqual(self._temp_spaces(), [])

    def test_a_node_of_a_plugin_that_is_not_loaded_is_left_out(self):
        """And named: Maya would save the scene in one format alone with it in."""
        with open(self.ma_path) as src, open(os.path.join(self.tempdir, "ghost.ma"), "w") as dst:
            needs = 'requires -nodeType "mtkNoSuchType" "mtkNoSuchPlugin" "1.0";\ncurrentUnit'
            made = 'createNode mtkNoSuchType -n "GHOST";\nconnectAttr "GHOST.a" "RT_BOX.ty";\n'
            text = src.read().replace("currentUnit", needs, 1)
            dst.write(text.replace("// End of", f"{made}// End of"))
        sandbox = NamespaceSandbox(dry_run=False)
        with mock.patch.object(sandbox.logger, "warning") as warning:
            brought = sandbox.import_with_namespace(dst.name)
        self.assertIn("GHOST", str(warning.call_args_list))
        self.assertTrue([node for node in brought["all_nodes"] if node.endswith(":RT_BOX")])
        self.assertFalse(cmds.ls("*GHOST*", recursive=True))
        self.assertFalse(cmds.ls(type="unknown"))

    def test_an_import_goes_though_what_is_used_of_it_cannot_be_told(self):
        from mayatk.env_utils._borrowed_nodes import BorrowedNodes

        sb = NamespaceSandbox(dry_run=False)
        self.assertTrue(sb.import_with_namespace(self.ma_path))
        with mock.patch.object(BorrowedNodes, "keep", side_effect=RuntimeError("no luck")):
            with mock.patch.object(BorrowedNodes.logger, "error") as error:
                sb.cleanup_all_namespaces()
        self.assertIn("no luck", str(error.call_args_list))
        self.assertEqual(self._temp_spaces(), [])

    def test_an_import_that_is_canceled_leaves_nothing(self):
        real = cmds.file

        def cancel(*args, **kwargs):
            answer = real(*args, **kwargs)
            if kwargs.get("i"):
                raise KeyboardInterrupt
            return answer

        with mock.patch.object(cmds, "file", cancel):
            with self.assertRaises(KeyboardInterrupt):
                NamespaceSandbox(dry_run=False).import_with_namespace(self.ma_path)
        self.assertEqual(self._temp_spaces(), [])
        self.assertFalse(cmds.ls("*RT_*", recursive=True))

    def test_an_fbx_with_namespaces_of_its_own(self):
        """Bug: what had one was not among the transforms it brought.
        Fixed: 2026-12-24"""
        spaced = os.path.join(self.tempdir, "spaced.fbx").replace("\\", "/")
        cmds.namespace(add="RIG")
        cmds.group(empty=True, name="RIG:RT_HAND", parent=cmds.group(empty=True, name="RT_TOP"))
        mel.eval("FBXResetExport")
        mel.eval(f'FBXExport -f "{spaced}"')
        cmds.file(new=True, force=True)
        info = NamespaceSandbox(dry_run=False).import_with_namespace(spaced)
        leaves = {t.split("|")[-1].split(":", 1)[-1] for t in info["transforms"]}
        self.assertLessEqual({"RT_TOP", "RIG:RT_HAND"}, leaves)

    def test_the_only_animation_layer_goes_with_its_import(self):
        """Bug: Maya crashed at the next new scene once an import that brought
        the scene's only animation layers was released. Fixed: 2026-12-24"""
        layered = os.path.join(self.tempdir, "layered.ma").replace("\\", "/")
        box = cmds.polyCube(name="RT_LAYERED")[0]
        cmds.setKeyframe(box, attribute="translateX", time=1, value=0)
        cmds.select(box)
        layer = cmds.animLayer("RT_LAYER", addSelectedObjects=True)
        cmds.setKeyframe(box, attribute="translateX", time=5, value=3, animLayer=layer)
        cmds.file(rename=layered)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        sb = NamespaceSandbox(dry_run=False)
        self.assertTrue(sb.import_with_namespace(layered))
        self.assertTrue(cmds.ls("*:RT_LAYER", type="animLayer"))
        sb.cleanup_all_namespaces()
        self.assertFalse(cmds.ls(type="animLayer"))
        for _ in range(3):
            cmds.file(new=True, force=True)
            cmds.polyCube()

    def test_a_persons_current_namespace_is_left_as_it_is(self):
        """Bug: with a namespace of the person's current, the import landed in
        it, was taken for it, and the cleanup asked for theirs.
        Fixed: 2026-12-24"""
        for source in (self.ma_path, self.fbx_path):
            with self.subTest(source=os.path.basename(source)):
                cmds.file(new=True, force=True)
                cmds.namespace(add="mine")
                cmds.namespace(setNamespace=":mine")
                cmds.group(empty=True, name="KEPT")
                sb = NamespaceSandbox(dry_run=False)
                info = sb.import_with_namespace(source)
                self.assertIn(info["namespace"], self._temp_spaces())
                self.assertEqual(
                    cmds.namespaceInfo(currentNamespace=True, absoluteName=True), ":mine"
                )
                sb.cleanup_all_namespaces()
                self.assertFalse(cmds.ls("*RT_*", recursive=True))
                self.assertEqual(self._temp_spaces(), [])
                self.assertTrue(cmds.objExists(":mine:KEPT"))

    def test_some_of_a_files_objects(self):
        """Each comes under its own parents, and nothing beside it."""
        cmds.parent(cmds.group(empty=True, name="KID"), cmds.group(empty=True, name="TOP"))
        cmds.parent(cmds.group(empty=True, name="LEAF"), "KID")
        cmds.group(empty=True, name="BESIDE")
        path = os.path.join(self.tempdir, "some.ma").replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        for below, wanted in ((False, ["KID", "TOP"]), (True, ["KID", "LEAF", "TOP"])):
            with self.subTest(below=below), NamespaceSandbox(dry_run=False) as sandbox:
                info = sandbox.import_with_namespace(path, ["|TOP|KID"], below=below)
                self.assertEqual(sorted(n.rpartition(":")[2] for n in info["transforms"]), wanted)
        self.assertEqual(self._temp_spaces(), [])

    def test_maya_import_namespaced(self):
        sb = NamespaceSandbox(dry_run=False)
        info = sb.import_with_namespace(self.ma_path)
        self.assertIsNotNone(info)
        ns = info["namespace"]
        leaves = {t.split("|")[-1].split(":")[-1] for t in info["transforms"]}
        self.assertIn("RT_ROOT", leaves)
        self.assertIn("RT_BOX", leaves)
        self.assertTrue(all(":" in t for t in info["transforms"]))
        sb.cleanup_all_namespaces()
        self.assertFalse(cmds.namespace(exists=ns))

    def test_fbx_import_namespaced_and_survives_clash(self):
        clash = cmds.polyCube(name="RT_BOX")[0]  # collides with FBX contents
        clash_uuid = cmds.ls(clash, uuid=True)[0]

        sb = NamespaceSandbox(dry_run=False)
        info = sb.import_with_namespace(self.fbx_path)
        self.assertIsNotNone(info)
        ns = info["namespace"]
        self.assertTrue(info["transforms"])
        self.assertTrue(all(f"{ns}:" in t for t in info["transforms"]))
        # The pre-existing root clash object is untouched (native isolation,
        # no shelving).
        self.assertEqual(cmds.ls(clash_uuid, long=True), ["|RT_BOX"])
        self.assertFalse(cmds.ls("_temp_import_conflict_*"))

        sb.cleanup_all_namespaces()
        self.assertFalse(cmds.namespace(exists=ns))
        self.assertTrue(cmds.ls(clash_uuid), "clash object lost during cleanup")

    def test_fbx_import_takeless_file(self):
        """A static (zero-take) FBX — every animation-off asset export — must
        import through the sandbox. Regression 2026-08-17: the FBX importer's
        take re-selection by fixed index made such files abort with ``take
        not found`` and ``cmds.file`` returned no nodes without raising, so
        the hierarchy-sync reference tree came back "Failed to load
        reference" for any static FBX."""
        static_fbx = os.path.join(self.tempdir, "rt_static.fbx")
        cmds.group(em=True, name="RT_STATIC_ROOT")
        cmds.parent(cmds.polyCube(name="RT_STATIC_BOX")[0], "RT_STATIC_ROOT")
        cmds.select("RT_STATIC_ROOT", replace=True)
        mel.eval("FBXResetExport")
        mel.eval("FBXProperty Export|IncludeGrp|Animation -v false")
        try:
            mel.eval('FBXExport -f "{}" -s'.format(static_fbx.replace("\\", "/")))
        finally:
            mel.eval("FBXResetExport")
        mel.eval('FBXRead -f "{}"'.format(static_fbx.replace("\\", "/")))
        try:
            self.assertEqual(mel.eval("FBXGetTakeCount"), 0, "fixture must be takeless")
        finally:
            mel.eval("FBXClose")
        cmds.file(new=True, force=True)

        sb = NamespaceSandbox(dry_run=False)
        info = sb.import_with_namespace(static_fbx)
        self.assertIsNotNone(info)
        leaves = {t.split("|")[-1].split(":")[-1] for t in info["transforms"]}
        self.assertEqual(
            leaves, {"RT_STATIC_ROOT", "RT_STATIC_BOX"}, info["transforms"]
        )
        sb.cleanup_all_namespaces()


if __name__ == "__main__":
    unittest.main()
