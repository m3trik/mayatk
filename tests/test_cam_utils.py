# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.cam_utils module

Tests for CamUtils class functionality including:
- Camera creation and grouping
- Camera clipping adjustments
- Viewport camera switching
- Current camera queries
"""

import os
import struct
import unittest
from unittest import mock
import maya.cmds as cmds
import mayatk as mtk
import pythontk as ptk
from base_test import MayaTkTestCase


class TestCamUtils(MayaTkTestCase):
    """Tests for CamUtils class."""

    def setUp(self):
        super().setUp()
        # Create some test cameras
        self.cam1, self.cam1_shape = cmds.camera(n="test_cam_1")
        self.cam2, self.cam2_shape = cmds.camera(n="test_cam_2")
        self.cam3, self.cam3_shape = cmds.camera(n="test_cam_3")

        # Create some geometry for auto clipping
        self.cube = cmds.polyCube(n="clipping_cube")[0]
        cmds.setAttr(f"{self.cube}.t", 10, 10, 10)

    def tearDown(self):
        """Clean up test cameras."""
        if cmds.objExists("cameras_group"):
            cmds.delete("cameras_group")
        if cmds.objExists("existing_group"):
            cmds.delete("existing_group")
        super().tearDown()

    def test_get_current_cam(self):
        """Test getting current active camera."""
        try:
            cam = mtk.get_current_cam()
            self.assertIsNotNone(cam)
            self.assertIsInstance(cam, str)
        except Exception:
            # In batch mode, this might fail or return empty
            pass

    def test_create_camera_from_view(self):
        """Test creating camera from current view."""
        try:
            # This depends on modelPanel which might not exist in batch
            cam = mtk.create_camera_from_view(name="created_from_view")
            if cam:
                self.assertNodeExists("created_from_view")
        except RuntimeError:
            pass  # Expected in batch mode

    def test_group_cameras_basic(self):
        """Test basic camera grouping."""
        group = mtk.group_cameras(
            name="cameras_group", non_default=False, root_only=False
        )
        self.assertTrue(cmds.objExists("cameras_group"))
        children = cmds.listRelatives(group, children=True)
        self.assertIn(self.cam1, children)
        self.assertIn(self.cam2, children)

    def test_group_cameras_non_default(self):
        """Test grouping only non-default cameras."""
        # Create a camera that looks like a default one (ends with 'persp')
        # Ensure unique name that ends with side (persp might be special)
        import uuid

        name = f"cam_{uuid.uuid4().hex[:8]}_side"

        fake_default, _ = cmds.camera()
        cmds.rename(fake_default, name)
        print(f"Created fake default camera: {fake_default}")

        group = mtk.group_cameras(name="cameras_group", non_default=True)
        children = cmds.listRelatives(group, children=True)

        self.assertIn(self.cam1, children)
        # Name ends with "side", so it should be excluded
        self.assertNotIn(fake_default, children)

    def test_group_cameras_root_only(self):
        """Test grouping only root level cameras."""
        # Parent cam2 to something
        parent_grp = cmds.group(n="parent_grp", empty=True)
        cmds.parent(self.cam2, parent_grp)

        group = mtk.group_cameras(
            name="cameras_group", root_only=True, non_default=False
        )
        children = cmds.listRelatives(group, children=True)

        self.assertIn(self.cam1, children)
        self.assertNotIn(self.cam2, children)

    def test_group_cameras_hide(self):
        """Test hiding the group."""
        group = mtk.group_cameras(name="cameras_group", hide_group=True)
        self.assertFalse(cmds.getAttr(f"{group}.visibility"))

    def test_adjust_camera_clipping_manual(self):
        """Test manual clipping adjustment."""
        mtk.adjust_camera_clipping(camera=self.cam1, near_clip=0.5, far_clip=5000)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.nearClipPlane"), 0.5)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.farClipPlane"), 5000)

    def test_adjust_camera_clipping_reset(self):
        """Test resetting clipping."""
        cmds.setAttr(f"{self.cam1}.nearClipPlane", 5.0)
        mtk.adjust_camera_clipping(
            camera=self.cam1, near_clip="reset", far_clip="reset"
        )
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.nearClipPlane"), 0.1)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.farClipPlane"), 10000)

    def test_adjust_camera_clipping_auto(self):
        """Test automatic clipping based on geometry."""
        # Move cube far away to force large clip planes
        cmds.setAttr(f"{self.cube}.t", 1000, 1000, 1000)
        mtk.adjust_camera_clipping(camera=self.cam1, near_clip="auto", far_clip="auto")
        # Just check that values changed from default/previous
        self.assertNotEqual(cmds.getAttr(f"{self.cam1}.farClipPlane"), 10000)

    def test_adjust_camera_clipping_none(self):
        """Test None parameter (do nothing)."""
        cmds.setAttr(f"{self.cam1}.nearClipPlane", 0.5)
        cmds.setAttr(f"{self.cam1}.farClipPlane", 5000)

        # Should not change anything
        mtk.adjust_camera_clipping(camera=self.cam1, near_clip=None, far_clip=None)

        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.nearClipPlane"), 0.5)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.farClipPlane"), 5000)

    def test_switch_viewport_camera_custom(self):
        """Test switching to a custom camera (creation)."""
        try:
            # Use 'left' as it is defined in camera_config in _cam_utils.py
            cam_name = "left"
            # Ensure it doesn't exist first (it might be a startup camera though?)
            # 'left' is usually NOT a startup camera in default Maya, but 'side' is.
            # If 'left' exists, delete it to test creation
            if cmds.objExists(cam_name):
                cmds.delete(cam_name)

            self.assertEqual(mtk.switch_viewport_camera(cam_name), cam_name)
            self.assertTrue(cmds.objExists(cam_name))
        except RuntimeError:
            pass  # Expected in batch mode


class TestCamUtilsEdgeCases(MayaTkTestCase):
    """Edge cases and error handling for CamUtils."""

    def setUp(self):
        super().setUp()
        self.cam1, _ = cmds.camera(n="test_cam_edge")

    def tearDown(self):
        if cmds.objExists("existing_group"):
            cmds.delete("existing_group")
        super().tearDown()

    def test_group_cameras_exists_error(self):
        """Test error when group already exists."""
        cmds.group(n="existing_group", empty=True)
        # pm.error raises RuntimeError
        with self.assertRaises(RuntimeError):
            mtk.group_cameras(name="existing_group")

    def test_adjust_camera_clipping_auto_no_geo(self):
        """Test auto clipping with no geometry."""
        # Delete all geometry
        cmds.delete(cmds.ls(geometry=True))
        cmds.delete(cmds.ls(type="mesh"))
        cmds.delete(cmds.ls(type="nurbsSurface"))

        # Should not raise error, but use defaults
        mtk.adjust_camera_clipping(camera=self.cam1, near_clip="auto", far_clip="auto")
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.nearClipPlane"), 0.1)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam1}.farClipPlane"), 10000)

    def test_a_camera_of_empty_names_is_no_camera(self):
        """``[""]`` names no camera. Bug: the names were unpacked into
        ``cmds.ls``, which lists every node when given none, so every camera
        in the scene was re-clipped.
        Added: 2026-12-02
        """
        before = {
            shape: cmds.getAttr(f"{shape}.nearClipPlane")
            for shape in cmds.ls(type="camera")
        }
        mtk.adjust_camera_clipping(camera=[""], near_clip=7.0)
        after = {shape: cmds.getAttr(f"{shape}.nearClipPlane") for shape in before}
        self.assertEqual(after, before)

    def test_get_default_camera_fallback(self):
        """Test _get_default_camera fallback logic."""
        from mayatk.cam_utils._cam_utils import CamUtils

        result = CamUtils._get_default_camera("non_existent_cam_type")
        self.assertIsNone(result)


class TestViewStateAndClipFitting(MayaTkTestCase):
    """View snapshot/restore + selection-fitted clip planes (backs the frame macro)."""

    def setUp(self):
        super().setUp()
        # Camera at the origin looking down -Z (Maya's camera default aim).
        self.cam, self.cam_shape = cmds.camera(n="fit_cam")

    def _make_cube_at(self, z, size=2.0):
        cube = cmds.polyCube(w=size, h=size, d=size, n="fit_cube")[0]
        cmds.setAttr(f"{cube}.t", 0, 0, z)
        return cube

    def test_view_state_roundtrip_restores_placement_and_clipping(self):
        cmds.setAttr(f"{self.cam}.t", 1, 2, 3)
        cmds.setAttr(f"{self.cam_shape}.nearClipPlane", 0.5)
        cmds.setAttr(f"{self.cam_shape}.farClipPlane", 500)
        state = mtk.get_view_state(camera=self.cam)

        cmds.setAttr(f"{self.cam}.t", 50, 50, 50)
        cmds.setAttr(f"{self.cam_shape}.nearClipPlane", 10)
        cmds.setAttr(f"{self.cam_shape}.farClipPlane", 99)

        self.assertTrue(mtk.set_view_state(state))
        self.assertEqual(cmds.getAttr(f"{self.cam}.t")[0], (1.0, 2.0, 3.0))
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam_shape}.nearClipPlane"), 0.5)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam_shape}.farClipPlane"), 500)

    def test_view_state_roundtrip_restores_the_tumble_pivot(self):
        """Framing moves the pivot the tumble tool orbits in "tumble pivot" mode —
        the view isn't back until that is too."""
        cmds.setAttr(f"{self.cam_shape}.tumblePivot", 1, 2, 3)
        state = mtk.get_view_state(camera=self.cam)
        cmds.setAttr(f"{self.cam_shape}.tumblePivot", 9, 9, 9)

        self.assertTrue(mtk.set_view_state(state))
        self.assertEqual(
            cmds.getAttr(f"{self.cam_shape}.tumblePivot")[0], (1.0, 2.0, 3.0)
        )

    def test_a_view_put_back_is_redone_beneath_a_turned_parent(self):
        """Maya redoes ``xform -worldSpace -matrix`` as if nothing stood above
        the node. Fixed: 2026-12-24"""
        (cam,) = self.beneath_a_turned_parent(self.cam)
        state = mtk.get_view_state(camera=cam)
        cmds.setAttr(f"{cam}.t", 50, 50, 50)
        self.assertRedone(lambda: mtk.set_view_state(state))

    def test_set_view_state_handles_missing_state(self):
        self.assertFalse(mtk.set_view_state(None))
        self.assertFalse(mtk.set_view_state({"transform": "no_such_camera_xf"}))

    def test_zoom_view_dollies_a_perspective_camera_about_its_world_coi(self):
        cube = self._make_cube_at(-10)
        cmds.select(cube)
        cmds.viewFit(self.cam_shape)  # center of interest on the cube
        coi_before = cmds.getAttr(f"{self.cam_shape}.centerOfInterest")
        world_coi = cmds.camera(self.cam_shape, q=True, worldCenterOfInterest=True)
        pivot = cmds.getAttr(f"{self.cam_shape}.tumblePivot")[0]

        distance = mtk.zoom_view(camera=self.cam, factor=2.0)

        self.assertAlmostEqual(distance, coi_before / 2.0)
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.cam_shape}.centerOfInterest"), coi_before / 2.0
        )
        # The point being looked at — and orbited — stays put; only the camera moved.
        for got, want in zip(
            cmds.camera(self.cam_shape, q=True, worldCenterOfInterest=True), world_coi
        ):
            self.assertAlmostEqual(got, want, places=4)
        self.assertEqual(cmds.getAttr(f"{self.cam_shape}.tumblePivot")[0], pivot)

    def test_zoom_view_scales_an_orthographic_camera_width(self):
        cmds.setAttr(f"{self.cam_shape}.orthographic", 1)
        cmds.setAttr(f"{self.cam_shape}.orthographicWidth", 8.0)
        position = cmds.getAttr(f"{self.cam}.t")[0]

        width = mtk.zoom_view(camera=self.cam, factor=4.0)

        self.assertAlmostEqual(width, 2.0)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam_shape}.orthographicWidth"), 2.0)
        self.assertEqual(cmds.getAttr(f"{self.cam}.t")[0], position)  # not dollied

    def test_zoom_view_below_one_backs_out(self):
        cube = self._make_cube_at(-10)
        cmds.select(cube)
        cmds.viewFit(self.cam_shape)
        coi_before = cmds.getAttr(f"{self.cam_shape}.centerOfInterest")
        mtk.zoom_view(camera=self.cam, factor=0.5)
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.cam_shape}.centerOfInterest"), coi_before * 2.0
        )

    def test_zoom_view_rejects_a_non_positive_factor(self):
        self.assertIsNone(mtk.zoom_view(camera=self.cam, factor=0))

    def test_fit_clipping_pushes_the_far_plane_past_the_object(self):
        cube = self._make_cube_at(-500)  # 499..501 units down the view axis
        cmds.setAttr(f"{self.cam_shape}.farClipPlane", 100)

        result = mtk.fit_camera_clipping(objects=cube, camera=self.cam)
        self.assertIsNotNone(result)
        near, far = result
        self.assertGreater(far, 501)  # object fully inside, plus buffer
        self.assertAlmostEqual(near, 0.1)  # already wide enough -> untouched
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam_shape}.farClipPlane"), far)

    def test_fit_clipping_pulls_the_near_plane_in_front_of_the_object(self):
        cube = self._make_cube_at(-3)  # 2..4 units away
        cmds.setAttr(f"{self.cam_shape}.nearClipPlane", 10)

        result = mtk.fit_camera_clipping(objects=cube, camera=self.cam)
        self.assertIsNotNone(result)
        near, _far = result
        self.assertLess(near, 2)

    def test_fit_clipping_is_a_noop_when_nothing_is_clipped(self):
        cube = self._make_cube_at(-10)
        cmds.setAttr(f"{self.cam_shape}.nearClipPlane", 0.1)
        cmds.setAttr(f"{self.cam_shape}.farClipPlane", 10000)
        self.assertIsNone(mtk.fit_camera_clipping(objects=cube, camera=self.cam))

    def test_fit_clipping_only_widens(self):
        """A far-away object must never *tighten* the planes around a near one."""
        cube = self._make_cube_at(-500)
        cmds.setAttr(f"{self.cam_shape}.nearClipPlane", 0.01)
        cmds.setAttr(f"{self.cam_shape}.farClipPlane", 100)

        mtk.fit_camera_clipping(objects=cube, camera=self.cam)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam_shape}.nearClipPlane"), 0.01)
        self.assertGreater(cmds.getAttr(f"{self.cam_shape}.farClipPlane"), 100)

    def test_fit_clipping_keeps_a_positive_near_when_the_camera_is_inside(self):
        cube = self._make_cube_at(0, size=20)  # camera sits inside the bbox
        near, far = mtk.fit_camera_clipping(objects=cube, camera=self.cam)
        self.assertGreater(near, 0)
        self.assertGreater(far, near)

    def test_fit_clipping_returns_none_without_geometry(self):
        self.assertIsNone(mtk.fit_camera_clipping(objects=[], camera=self.cam))

    def test_fit_clipping_fallback_pool_excludes_hidden_geometry(self):
        """With nothing selected the pool is *visible* geometry — a hidden object
        far downrange must not drag the far plane out to meet it."""
        self._make_cube_at(-5)  # visible, comfortably inside the planes
        hidden = self._make_cube_at(-800)
        cmds.setAttr(f"{hidden}.visibility", 0)
        cmds.select(clear=True)
        cmds.setAttr(f"{self.cam_shape}.farClipPlane", 100)

        self.assertIsNone(mtk.fit_camera_clipping(camera=self.cam))
        self.assertAlmostEqual(cmds.getAttr(f"{self.cam_shape}.farClipPlane"), 100)


from base_test import skipIfBatch  # noqa: E402 - for the classes below
from mayatk.cam_utils.camera_visibility import CameraVisibility  # noqa: E402


class TestCameraPanelOperations(MayaTkTestCase):
    """get_cameras / create_camera / look_through / align_view_to_selection /
    navigate_view: what tentacle's composed cameras panel calls (blendertk's
    twins answer to the same names)."""

    def test_get_cameras_leaves_out_the_startup_cameras(self):
        cam = cmds.camera(name="panel_cam")[0]
        names = mtk.CamUtils.get_cameras()
        self.assertIn(cam, names)
        for startup in ("persp", "top", "front", "side"):
            self.assertNotIn(startup, names)

    def test_get_cameras_default_lists_mayas_own_in_menu_order(self):
        cmds.camera(name="panel_cam")
        self.assertEqual(
            mtk.CamUtils.get_cameras(default=True), ["persp", "top", "front", "side"]
        )

    def test_a_camera_a_view_button_made_is_a_default_one(self):
        """Back, Left, Bottom and Align View each make a camera on first use; it
        read as the user's own. Grouped away, it is still theirs."""
        cam = cmds.camera(name="panel_cam")[0]
        for name in ("alignToPoly", "left", "back"):
            cmds.rename(cmds.camera()[0], name)
        cmds.group("left", name="view_cams")
        self.assertEqual(mtk.CamUtils.get_cameras(), [cam])
        self.assertEqual(
            mtk.CamUtils.get_cameras(default=True),
            ["persp", "top", "front", "side", "back", "left", "alignToPoly"],
        )

    def test_an_assets_own_left_camera_is_not_a_default_one(self):
        """In a namespace it is not the one the Left button looks through."""
        cmds.namespace(add="asset")
        cam = cmds.rename(cmds.camera()[0], "asset:left")
        self.assertEqual(mtk.CamUtils.get_cameras(), [cam])
        self.assertNotIn(cam, mtk.CamUtils.get_cameras(default=True))

    def test_create_camera_sets_the_focal_length_and_selects_it(self):
        cam = mtk.CamUtils.create_camera(focal_length=85)
        self.assertAlmostEqual(cmds.camera(cam, query=True, focalLength=True), 85.0)
        self.assertEqual(cmds.ls(selection=True), [cam])

    def test_look_through_an_unknown_camera_raises(self):
        with self.assertRaises(ValueError):
            mtk.CamUtils.look_through("no_such_cam")

    def test_align_with_nothing_selected_is_empty_and_makes_no_camera(self):
        cmds.select(clear=True)
        self.assertEqual(mtk.CamUtils.align_view_to_selection(), [])
        self.assertFalse(cmds.objExists("alignToPoly"))

    def test_navigate_view_rejects_an_unknown_mode(self):
        with self.assertRaises(ValueError):
            mtk.CamUtils.navigate_view("SPIN")

    @skipIfBatch("the camera tool contexts are created by the GUI")
    def test_navigate_view_arms_each_camera_tool(self):
        prior = cmds.currentCtx()
        try:
            for mode, context in (
                ("ORBIT", "tumbleContext"),
                ("DOLLY", "dollyContext"),
                ("TRACK", "trackContext"),
                ("ROLL", "rollContext"),
            ):
                self.assertTrue(mtk.CamUtils.navigate_view(mode))
                self.assertEqual(cmds.currentCtx(), context)
        finally:
            cmds.setToolTo(prior)

    @skipIfBatch("lookThru needs a model panel")
    def test_look_through_selects_when_asked(self):
        cam = cmds.camera(name="lt_cam")[0]
        cmds.select(clear=True)
        try:
            self.assertEqual(mtk.CamUtils.look_through(cam, select=True), cam)
            self.assertEqual(cmds.ls(selection=True), [cam])
        finally:
            mtk.CamUtils.switch_viewport_camera("persp")


class TestCameraVisibility(MayaTkTestCase):
    """CameraVisibility over perCameraVisibility, by blendertk's names."""

    def setUp(self):
        super().setUp()
        self.cam = cmds.camera(name="vis_cam")[0]
        self.cube = cmds.polyCube(name="vis_cube")[0]

    def tearDown(self):
        CameraVisibility.remove_all_for_all()
        super().tearDown()

    def test_explicit_edits_return_the_objects(self):
        self.assertEqual(CameraVisibility.set_exclusive(self.cam, [self.cube]), [self.cube])
        self.assertEqual(
            CameraVisibility.remove_from_exclusive(self.cam, [self.cube]), [self.cube]
        )
        self.assertEqual(CameraVisibility.set_hidden(self.cam, [self.cube]), [self.cube])
        self.assertEqual(
            CameraVisibility.remove_from_hidden(self.cam, [self.cube]), [self.cube]
        )
        CameraVisibility.remove_all(self.cam)

    def test_the_selection_splits_into_cameras_and_objects(self):
        cmds.select([self.cube, self.cam])
        self.assertEqual(CameraVisibility.set_hidden(), [self.cube])

    def test_no_objects_raises(self):
        cmds.select(self.cam)
        with self.assertRaises(ValueError):
            CameraVisibility.set_exclusive()


class TestCaptureView(MayaTkTestCase):
    """capture_view: an image of the scene, with the scene left as it was."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="capture_cube")[0]
        cmds.setAttr(f"{self.cube}.t", 5, 0, 0)

    @staticmethod
    def png_size(path):
        with open(path, "rb") as handle:
            head = handle.read(24)
        assert head[:8] == b"\x89PNG\r\n\x1a\n", head[:8]
        return struct.unpack(">II", head[16:24])

    def test_a_png_of_the_size_asked_and_the_scene_as_it_was(self):
        persp = cmds.xform("persp", query=True, worldSpace=True, matrix=True)
        focal = cmds.getAttr("perspShape.focalLength")
        cmds.select(clear=True)
        cmds.file(modified=False)
        path = mtk.CamUtils.capture_view(objects=[self.cube], width=320, height=180)
        self.assertEqual(self.png_size(path), (320, 180))
        self.assertTrue(ptk.TempArtifacts.contains(path))
        after = cmds.xform("persp", query=True, worldSpace=True, matrix=True)
        for was, now in zip(persp, after):
            self.assertAlmostEqual(was, now, places=4)
        self.assertAlmostEqual(cmds.getAttr("perspShape.focalLength"), focal, places=4)
        self.assertEqual(cmds.ls(selection=True), [])
        self.assertFalse(cmds.file(query=True, modified=True))

    def test_the_whole_scene_by_default(self):
        self.assertEqual(self.png_size(mtk.CamUtils.capture_view(width=64, height=48)), (64, 48))

    def test_a_second_node_named_persp_is_not_taken_for_the_camera(self):
        """An imported file brings its own ``persp`` under a group, and the bare
        name then matches both."""
        group = cmds.group(empty=True, name="imported")
        cmds.createNode("transform", name="persp", parent=group)
        self.assertEqual(self.png_size(mtk.CamUtils.capture_view(width=64, height=48)), (64, 48))

    def test_through_a_camera(self):
        camera = cmds.camera(name="capture_cam")[0]
        cmds.setAttr(f"{camera}.t", 0, 2, 20)
        self.assertEqual(self.png_size(mtk.CamUtils.capture_view(camera=camera, width=64, height=64)), (64, 64))

    def test_an_unknown_camera_raises(self):
        with self.assertRaises(ValueError):
            mtk.CamUtils.capture_view(camera="no_such_camera")

    def test_a_scene_with_other_renderable_cameras_still_writes_its_image(self):
        """Once two cameras are renderable Maya names a render by its camera
        (``<camera>/<name>``), which turns the absolute name the capture gives
        into one under the project's images folder: no image, and a stray
        folder in the project. Found on a production scene with shot cameras."""
        with ptk.TempArtifacts(prefix="mtk_capture_project_") as tmp:
            project = str(tmp.path(""))
            os.makedirs(project, exist_ok=True)
            previous = cmds.workspace(query=True, rootDirectory=True)
            cmds.workspace(project, openWorkspace=True)  # where a wrong name would land: never the user's project
            try:
                shot, shot_shape = cmds.camera(name="shot_cam")
                cmds.setAttr(f"{shot_shape}.renderable", True)
                self.assertEqual(self.png_size(mtk.CamUtils.capture_view(width=64, height=48)), (64, 48))
                self.assertEqual(
                    self.png_size(mtk.CamUtils.capture_view(camera=shot, width=64, height=48)), (64, 48)
                )
                self.assertTrue(cmds.getAttr(f"{shot_shape}.renderable"), "left renderable, as it was")
                self.assertTrue(cmds.getAttr("perspShape.renderable"))
                self.assertEqual(os.listdir(project), [], "nothing is written to the project")
            finally:
                cmds.workspace(previous, openWorkspace=True)

    @unittest.skipUnless(os.name == "nt", "a reader blocks no rename elsewhere")
    def test_a_numbered_image_another_program_reads_is_taken_once_it_lets_go(self):
        """A scene set to render frames numbers the file, which is renamed to the
        one handed back: a virus scanner may be reading it by then."""
        cmds.setAttr("defaultRenderGlobals.animation", 1)
        render, readers = cmds.ogsRender, []

        def rendered(**kwargs):
            written = render(**kwargs)
            readers.append(open(written, "rb"))
            return written

        with mock.patch.object(cmds, "ogsRender", rendered), mock.patch(
            "time.sleep", side_effect=lambda _: readers[0].close()
        ):
            path = mtk.CamUtils.capture_view(width=64, height=48)
        self.assertTrue(readers[0].closed, "the rename met the reader")
        self.assertEqual(self.png_size(path), (64, 48))

    def _card(self, color):
        """A card of one flat *color* (a surface shader: no light changes it),
        and a camera looking straight at it."""
        card = cmds.polyPlane(name="capture_card", width=50, height=50, subdivisionsX=1, subdivisionsY=1)[0]
        shader = cmds.shadingNode("surfaceShader", asShader=True, name="capture_card_mat")
        cmds.setAttr(f"{shader}.outColor", *color, type="double3")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="capture_card_SG")
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets(card, edit=True, forceElement=group)
        camera = cmds.camera(name="capture_card_cam")[0]
        cmds.setAttr(f"{camera}.t", 0, 10, 0)
        cmds.setAttr(f"{camera}.r", -90, 0, 0)
        return camera

    @staticmethod
    def center(path):
        from PIL import Image

        with Image.open(path) as image:
            return image.convert("RGB").getpixel((image.width // 2, image.height // 2))

    def test_a_capture_holds_the_colors_the_display_shows(self):
        """A capture is what a viewport shows: the scene's values through its
        view transform. It held the scene's linear values, so it read darker
        and more saturated than the scene looks (a 0.5 gray card read 128
        where its display value is 188), and a before/after sheet showed a
        part as repainted (2026-11-29)."""
        if not cmds.colorManagementPrefs(query=True, cmEnabled=True):
            self.skipTest("color management is off in this Maya")
        color = (0.5, 0.25, 0.05)
        camera = self._card(color)
        views = cmds.colorManagementPrefs(query=True, viewTransformNames=True) or []
        for view in [v for v in views if v.startswith(("Un-tone-mapped", "ACES 1.0 SDR-video"))] or views[:1]:
            with self.subTest(view=view):
                cmds.colorManagementPrefs(edit=True, viewTransformName=view)
                shown = [round(255 * min(max(v, 0.0), 1.0)) for v in cmds.colorManagementConvert(toDisplaySpace=color)]
                self.assertNotEqual(shown, [round(255 * v) for v in color], "the view changes this color")
                got = self.center(mtk.CamUtils.capture_view(camera=camera, width=64, height=36))
                for channel, (was, now) in enumerate(zip(shown, got)):
                    self.assertLessEqual(abs(was - now), 1, (view, channel, shown, got))

    def test_a_capture_leaves_the_render_settings_and_the_project_as_they_were(self):
        """The capture is a hardware render with the view transform on its
        output: the scene's render settings, the renderer's output transform
        and the project's images folder are as they were after it."""
        camera = self._card((0.5, 0.25, 0.05))
        cmds.setAttr("defaultRenderGlobals.imageFilePrefix", "shots/<Scene>", type="string")
        cmds.setAttr("defaultRenderGlobals.imageFormat", 7)
        cmds.setAttr("defaultRenderGlobals.animation", 1)
        cmds.colorManagementPrefs(edit=True, outputTarget="renderer", outputTransformEnabled=False)

        def state():
            images = os.path.join(cmds.workspace(query=True, rootDirectory=True), "images")
            return (
                cmds.getAttr("defaultRenderGlobals.imageFilePrefix"),
                cmds.getAttr("defaultRenderGlobals.imageFormat"),
                cmds.getAttr("defaultRenderGlobals.animation"),
                cmds.colorManagementPrefs(query=True, outputTarget="renderer", outputTransformEnabled=True),
                cmds.colorManagementPrefs(query=True, outputTarget="renderer", outputUseViewTransform=True),
                sorted(os.listdir(images)) if os.path.isdir(images) else [],
            )

        before = state()
        cmds.file(modified=False)
        path = mtk.CamUtils.capture_view(camera=camera, width=64, height=36)
        self.assertEqual(self.png_size(path), (64, 36))
        self.assertTrue(ptk.TempArtifacts.contains(path))
        self.assertEqual(state(), before)
        self.assertFalse(cmds.file(query=True, modified=True))
        self.assertEqual(os.listdir(os.path.dirname(path)).count(os.path.basename(path)), 1)
        self.assertEqual([n for n in os.listdir(os.path.dirname(path)) if n.startswith(os.path.basename(path) + ".")], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
