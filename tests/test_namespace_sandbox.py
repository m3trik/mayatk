# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils.namespace_sandbox module.

Covers headless-safe surfaces:
    - FBXImporter / MayaImporter.is_supported_file (file type dispatch)
    - CameraTracker (camera-state diffing)
    - NamespaceSandbox public API: get_supported_formats, _track_namespace,
      _create_unique_namespace, _clean_namespace_name, find_objects_in_namespace,
      cleanup_namespace, get_namespace_hierarchy

Skips: actual file imports (would require fixture .ma/.mb/.fbx files and
side-effect-heavy import paths).
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import logging

import maya.cmds as cmds
import maya.mel as mel

from mayatk.env_utils.namespace_sandbox import (
    NamespaceSandbox,
    FBXImporter,
    MayaImporter,
    CameraTracker,
)

from base_test import MayaTkTestCase, QuickTestCase


_LOG = logging.getLogger("nstest")


class TestImporterFileTypeDispatch(QuickTestCase):
    """is_supported_file is pure path inspection."""

    def setUp(self):
        super().setUp()
        self.fbx = FBXImporter(_LOG, dry_run=True)
        self.maya = MayaImporter(_LOG, dry_run=True)

    def test_fbx_importer_accepts_fbx(self):
        self.assertTrue(self.fbx.is_supported_file("foo.fbx"))
        self.assertTrue(self.fbx.is_supported_file(Path("a/b/c.FBX")))

    def test_fbx_importer_rejects_others(self):
        self.assertFalse(self.fbx.is_supported_file("foo.ma"))
        self.assertFalse(self.fbx.is_supported_file("foo.mb"))
        self.assertFalse(self.fbx.is_supported_file("foo.txt"))

    def test_maya_importer_accepts_ma_mb(self):
        self.assertTrue(self.maya.is_supported_file("scene.ma"))
        self.assertTrue(self.maya.is_supported_file("scene.mb"))
        self.assertTrue(self.maya.is_supported_file("SCENE.MA"))

    def test_maya_importer_rejects_fbx(self):
        self.assertFalse(self.maya.is_supported_file("scene.fbx"))


class TestFbxImporterLeavesTheKeyStashAlone(QuickTestCase):
    """A sandbox import is deleted after the compare, so it must not park a
    file's conflicting takes in the user's Key Stash: it asks
    ``FbxUtils.import_scene`` for the playing takes only (``stash=False``) and
    hands over its own logger, so the warning naming the takes it left out
    reaches the hierarchy-sync log (``test_fbx_utils`` pins that warning)."""

    def test_both_imports_opt_out_through_the_sandbox_logger(self):
        from unittest import mock

        from mayatk.env_utils.fbx_utils import FbxUtils

        importer = FBXImporter(_LOG, dry_run=False)
        with mock.patch.object(FbxUtils, "import_scene", return_value=[]) as imp:
            importer.import_with_namespace(Path("C:/x/clips.fbx"), "ns_opt", "temp_")
            importer.import_for_analysis(Path("C:/x/clips.fbx"), "ns_opt")
        self.assertEqual(imp.call_count, 2)
        for call in imp.call_args_list:
            self.assertIs(call.kwargs.get("stash"), False)
            self.assertIs(call.kwargs.get("logger"), _LOG)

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


class TestCameraTracker(MayaTkTestCase):
    """CameraTracker — diffs camera state across import boundaries."""

    def setUp(self):
        super().setUp()
        self.tracker = CameraTracker(_LOG)

    def test_initial_state_empty(self):
        self.assertEqual(self.tracker.pre_import_cameras, set())
        self.assertEqual(self.tracker.post_import_cameras, set())
        self.assertEqual(self.tracker.new_cameras, set())

    def test_capture_pre_import_state_returns_existing_cameras(self):
        before = self.tracker.capture_pre_import_state()
        self.assertIsInstance(before, set)
        # Default Maya scene includes persp/top/front/side
        for default in ("persp", "top", "front", "side"):
            self.assertIn(default, before)

    def test_diff_detects_new_cameras(self):
        self.tracker.capture_pre_import_state()
        # Add a new camera — Maya may suffix the name to keep it unique
        new_cam = cmds.camera(name="ns_imported_cam")[0]

        self.tracker.capture_post_import_state()
        self.assertIn(new_cam, self.tracker.new_cameras)

    def test_get_imported_cameras_with_namespace_filter(self):
        self.tracker.capture_pre_import_state()
        cmds.namespace(add="my_ns")
        cmds.namespace(set="my_ns")
        cmds.camera()
        cmds.namespace(set=":")

        self.tracker.capture_post_import_state()
        filtered = self.tracker.get_imported_cameras(namespace_filter="my_ns")
        # All filtered cameras must have the namespace prefix
        for c in filtered:
            self.assertIn("my_ns", c)

    def test_reset_clears_all_state(self):
        self.tracker.pre_import_cameras = {"a"}
        self.tracker.post_import_cameras = {"b"}
        self.tracker.new_cameras = {"c"}
        self.tracker.reset()
        self.assertEqual(self.tracker.pre_import_cameras, set())
        self.assertEqual(self.tracker.post_import_cameras, set())
        self.assertEqual(self.tracker.new_cameras, set())


class TestNamespaceSandboxBasics(QuickTestCase):
    """Basic state and helpers — no Maya scene required."""

    def test_supported_formats(self):
        sb = NamespaceSandbox()
        self.assertEqual(sb.get_supported_formats(), [".ma", ".mb", ".fbx", ".blend"])

    def test_track_namespace_appends(self):
        sb = NamespaceSandbox()
        sb._track_namespace("ns_a")
        self.assertIn("ns_a", sb._active_namespaces)

    def test_track_namespace_dedupes(self):
        sb = NamespaceSandbox()
        sb._track_namespace("ns_b")
        sb._track_namespace("ns_b")
        self.assertEqual(sb._active_namespaces.count("ns_b"), 1)

    def test_create_unique_namespace_uses_default_prefix(self):
        sb = NamespaceSandbox()
        ns = sb._create_unique_namespace()
        self.assertTrue(ns.startswith(NamespaceSandbox.TEMP_NAMESPACE_PREFIX))

    def test_create_unique_namespace_custom_prefix(self):
        sb = NamespaceSandbox()
        ns = sb._create_unique_namespace(prefix="custom_")
        self.assertTrue(ns.startswith("custom_"))

    def test_clean_namespace_name_strips_namespace(self):
        self.assertEqual(NamespaceSandbox._clean_namespace_name("ns:obj"), "obj")
        self.assertEqual(NamespaceSandbox._clean_namespace_name("a:b:obj"), "obj")
        self.assertEqual(NamespaceSandbox._clean_namespace_name("obj"), "obj")


class TestImporterDispatch(QuickTestCase):
    """_get_importer_for_file dispatches by file extension."""

    def setUp(self):
        super().setUp()
        self.sb = NamespaceSandbox()

    def test_dispatches_fbx_to_fbx_importer(self):
        importer = self.sb._get_importer_for_file("foo.fbx")
        self.assertIsInstance(importer, FBXImporter)

    def test_dispatches_ma_to_maya_importer(self):
        importer = self.sb._get_importer_for_file("foo.ma")
        self.assertIsInstance(importer, MayaImporter)

    def test_unknown_extension_returns_none(self):
        self.assertIsNone(self.sb._get_importer_for_file("foo.txt"))


class TestNamespaceCleanup(MayaTkTestCase):
    """cleanup_import / cleanup_namespace — namespace removal logic."""

    def test_cleanup_unmanaged_namespace_returns_false(self):
        sb = NamespaceSandbox(dry_run=False)
        # Not in active_namespaces → returns False
        self.assertFalse(sb.cleanup_import("never_tracked"))

    def test_cleanup_dry_run_returns_true_without_action(self):
        sb = NamespaceSandbox(dry_run=True)
        sb._track_namespace("dry_run_test")
        self.assertTrue(sb.cleanup_import("dry_run_test"))

    def test_cleanup_namespace_alias_for_cleanup_import(self):
        sb = NamespaceSandbox(dry_run=False)
        sb._track_namespace("aliasable")
        # Alias should match cleanup_import behavior — namespace doesn't exist in Maya
        self.assertTrue(sb.cleanup_namespace("aliasable"))

    def test_cleanup_actual_namespace_removes_it(self):
        sb = NamespaceSandbox(dry_run=False)
        cmds.namespace(add="real_ns_for_cleanup")
        sb._track_namespace("real_ns_for_cleanup")

        sb.cleanup_import("real_ns_for_cleanup")
        self.assertFalse(cmds.namespace(exists="real_ns_for_cleanup"))


class TestFindObjectsInNamespace(MayaTkTestCase):
    """find_objects_in_namespace — exact and fuzzy matching."""

    def test_finds_exact_match(self):
        cmds.namespace(add="find_ns")
        cmds.namespace(set="find_ns")
        cmds.polyCube(name="find_cube")
        cmds.namespace(set=":")

        sb = NamespaceSandbox(fuzzy_matching=False)
        result = sb.find_objects_in_namespace("find_ns", ["find_cube"])
        self.assertEqual(len(result), 1)
        self.assertIn("find_cube", result[0])

    def test_returns_empty_when_no_matches(self):
        cmds.namespace(add="empty_ns")
        sb = NamespaceSandbox(fuzzy_matching=False)
        result = sb.find_objects_in_namespace("empty_ns", ["nothing"])
        self.assertEqual(result, [])


class TestImportRoundTrip(MayaTkTestCase):
    """Real (synthetic) import round-trips through NamespaceSandbox.

    Locks two regressions that the extended real-scene tests were silently
    skipping (broken skip guards) and no unit test covered:
      * MayaImporter must pass ``i=True`` to ``cmds.file`` — the
        ``pm.importFile`` → ``cmds.file`` migration dropped it, so every
        ``.ma/.mb`` import returned None.
      * FBXImporter must isolate the import into the namespace natively,
        without disturbing a clashing root-scene object.
    """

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

    def test_maya_import_namespaced(self):
        # Would return None before the i=True fix.
        sb = NamespaceSandbox(dry_run=False)
        info = sb.import_with_namespace(self.ma_path)
        self.assertIsNotNone(info, "MayaImporter returned None (missing i=True?)")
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
        info = sb.import_with_namespace(static_fbx, force_complete_import=True)
        self.assertIsNotNone(info)
        leaves = {t.split("|")[-1].split(":")[-1] for t in info["transforms"]}
        self.assertEqual(
            leaves, {"RT_STATIC_ROOT", "RT_STATIC_BOX"}, info["transforms"]
        )
        sb.cleanup_all_namespaces()


if __name__ == "__main__":
    unittest.main()
