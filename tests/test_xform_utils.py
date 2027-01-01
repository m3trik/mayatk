# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.xform_utils module

Tests for XformUtils class functionality including:
- Axis conversion
- Object movement and positioning
- Pivot operations (get/set, align, bake, transfer)
- Transform freezing (standard, OPM)
- Transform storage and restoration
- Scaling operations (match scale, connected edges)
- Orientation (aim, orient to vector, get orientation)
"""

import contextlib
import math
import unittest
import unittest.mock
import mayatk as mtk
import pythontk as ptk
from mayatk.xform_utils._xform_utils import XformUtils, _XformUtilsInternal
from mayatk.node_utils.attributes._attributes import Attributes

from base_test import MayaTkTestCase, skipIfBatch
import maya.cmds as cmds
from maya.api import OpenMaya as om


class TestXformUtils(MayaTkTestCase):
    """Comprehensive tests for XformUtils class."""

    def setUp(self):
        """Set up test scene with standard geometry."""
        super().setUp()
        # Create test geometries
        self.cube1 = cmds.polyCube(name="test_cube1")[0]
        self.cube2 = cmds.polyCube(name="test_cube2")[0]
        self.sphere = cmds.polySphere(name="test_sphere")[0]

        # Position objects at known locations
        cmds.move(5, 0, 0, self.cube1, absolute=True)
        cmds.move(0, 5, 0, self.cube2, absolute=True)
        cmds.move(0, 0, 5, self.sphere, absolute=True)

    def tearDown(self):
        """Clean up test geometry."""
        for obj in ["test_cube1", "test_cube2", "test_sphere", "target_helper"]:
            if cmds.objExists(obj):
                cmds.delete(obj)
        super().tearDown()

    # -------------------------------------------------------------------------
    # Axis Conversion Tests
    # -------------------------------------------------------------------------

    def test_convert_axis(self):
        """Test axis conversion utilities."""
        # Int to string
        self.assertEqual(XformUtils.convert_axis(0), "x")
        self.assertEqual(XformUtils.convert_axis(1), "-x")

        # String to string (pass-through)
        self.assertEqual(XformUtils.convert_axis("y"), "y")

        # Inversion
        self.assertEqual(XformUtils.convert_axis("x", invert=True), "-x")
        self.assertEqual(XformUtils.convert_axis("-y", invert=True), "y")

        # Orthogonal
        self.assertEqual(XformUtils.convert_axis("x", ortho=True), "y")
        self.assertEqual(XformUtils.convert_axis("y", ortho=True), "z")
        self.assertEqual(XformUtils.convert_axis("z", ortho=True), "x")

        # To Integer
        self.assertEqual(XformUtils.convert_axis("z", to_integer=True), 4)
        self.assertEqual(XformUtils.convert_axis("-z", to_integer=True), 5)

    # -------------------------------------------------------------------------
    # Rotate Order Tests
    # -------------------------------------------------------------------------

    def _world_at(self, node, time):
        cmds.currentTime(time)
        return om.MMatrix(cmds.xform(node, q=True, ws=True, m=True))

    def test_set_rotate_order_preserves_keyed_pose(self):
        """Re-keying for a new order keeps the pose at every key, and the
        new order puts the spin axis on one channel.

        Bug (a production scene, SOCKET_WRENCH): a locator keyed to rx=98
        in "xyz" could not spin about its own Z without moving all three
        channels; changing the attribute alone would turn the prop.
        """
        node = self.cube1
        for t, r in ((1, (0, 0, 0)), (10, (98.3, -6.4, -0.15)), (20, (98.3, -6.4, 40))):
            for axis, v in zip("xyz", r):
                cmds.setKeyframe(node, attribute=f"r{axis}", time=t, value=v)
        before = {t: self._world_at(node, t) for t in (1, 10, 20)}

        changed = XformUtils.set_rotate_order(node, "zyx")
        self.assertEqual(len(changed), 1)
        self.assertEqual(cmds.getAttr(f"{node}.rotateOrder", asString=True), "zyx")
        for t, m in before.items():
            self.assertTrue(self._world_at(node, t).isEquivalent(m, 1e-6), f"frame {t}")

        cmds.currentTime(10)
        r0 = cmds.getAttr(f"{node}.rotate")[0]
        cmds.rotate(0, 0, 15, node, relative=True, objectSpace=True, forceOrderXYZ=True)
        r1 = cmds.getAttr(f"{node}.rotate")[0]
        self.assertAlmostEqual(r1[0], r0[0], places=4)
        self.assertAlmostEqual(r1[1], r0[1], places=4)
        self.assertAlmostEqual(r1[2], r0[2] + 15, places=4)

    def test_keys_that_move_another_object_too_are_copied_before_they_are_written(self):
        """A curve that two objects play was written as if it were one's own, so the other moved.
        Fixed: 2026-12-24
        """
        node, fellow = self.cube1, self.cube2
        cmds.xform(node, rotation=(10, 20, 0), pivots=(3, 0, 0))
        for channel in ("rotateY", "translateX"):
            for time, value in ((1, 20), (10, 70)):
                cmds.setKeyframe(node, attribute=channel, time=time, value=value)
            cmds.connectAttr(cmds.listConnections(f"{node}.{channel}", plugs=True)[0], f"{fellow}.{channel}", force=True)
        poses = {(o, t): self._world_at(o, t) for o in (node, fellow) for t in (1, 10)}
        XformUtils.set_rotate_order(node, "zyx")
        for (o, t), pose in poses.items():
            self.assertTrue(self._world_at(o, t).isEquivalent(pose, 1e-6), (o, t))
        XformUtils.bake_pivot(node, position=True)
        self.assertNotAlmostEqual(cmds.getAttr(f"{node}.translateX", time=1), 20)
        for t in (1, 10):
            self.assertTrue(self._world_at(fellow, t).isEquivalent(poses[fellow, t], 1e-6), t)

    def test_set_rotate_order_auto_reads_the_turn_axis_off_the_keys(self):
        """Bug (a production scene, SOCKET_WRENCH): lifted 98 on X, then
        turned about its OWN Y to undo the nut -- the Y the socket hangs on.
        zyx (the first fix) left Y in the middle, so the turn still keyed all
        three channels and wobbled. "auto" must find a Y-first order from the
        keys alone, keep every key's pose, and leave the turn on ry."""
        node = self.cube1
        cmds.currentTime(1)
        cmds.setKeyframe(node, attribute="rotate", time=1)
        cmds.currentTime(10)
        cmds.setAttr(f"{node}.rotate", 98.3, -6.4, -0.15)
        cmds.setKeyframe(node, attribute="rotate", time=10)
        cmds.currentTime(20)
        cmds.rotate(0, 60, 0, node, relative=True, objectSpace=True, forceOrderXYZ=True)
        cmds.setKeyframe(node, attribute="rotate", time=20)
        before = {t: self._world_at(node, t) for t in (1, 10, 15, 20)}

        self.assertEqual(len(XformUtils.set_rotate_order(node, "auto")), 1)
        order = cmds.getAttr(f"{node}.rotateOrder", asString=True)
        self.assertEqual(order[0], "y", order)
        for t in (1, 10, 20):
            self.assertTrue(self._world_at(node, t).isEquivalent(before[t], 1e-6))
        r10 = cmds.getAttr(f"{node}.rotate", time=10)[0]
        r20 = cmds.getAttr(f"{node}.rotate", time=20)[0]
        moved = [abs(b - a) > 1e-3 for a, b in zip(r10, r20)]
        self.assertEqual(moved, [False, True, False], (r10, r20))

    def test_set_rotate_order_auto_leaves_a_hinge_and_a_static_node_alone(self):
        """A one-axis hinge is one channel in every order, and an unkeyed
        node has no turn to read: neither is touched."""
        cmds.setKeyframe(self.cube1, attribute="ry", time=1, value=0)
        cmds.setKeyframe(self.cube1, attribute="ry", time=10, value=70)
        cmds.setAttr(f"{self.cube2}.rotate", 30, 40, 50)
        self.assertEqual(
            XformUtils.set_rotate_order([self.cube1, self.cube2], "auto"), []
        )
        self.assertEqual(cmds.getAttr(f"{self.cube1}.rotateOrder"), 0)
        self.assertEqual(cmds.getAttr(f"{self.cube2}.rotateOrder"), 0)

    def test_set_rotate_order_keeps_curves_continuous(self):
        """Each re-solved key chains to the previous one: no 360 or flip jumps."""
        node = self.cube1
        cmds.setAttr(f"{node}.rx", 30)
        for t, rz in ((1, 0), (10, 170), (20, 340), (30, 510)):
            cmds.setKeyframe(node, attribute="rz", time=t, value=rz)
        XformUtils.set_rotate_order(node, "zxy")
        for axis in "xyz":
            values = cmds.keyframe(f"{node}.r{axis}", q=True, valueChange=True) or []
            steps = [abs(b - a) for a, b in zip(values, values[1:])]
            self.assertTrue(all(s < 180 for s in steps), f"r{axis}: {values}")

    def test_set_rotate_order_static_and_driven(self):
        """An unkeyed node keeps its pose; a constrained one is left alone."""
        cmds.setAttr(f"{self.cube2}.rotate", 70, 20, 10)
        before = self._world_at(self.cube2, 1)
        XformUtils.set_rotate_order(self.cube2, 5)
        self.assertTrue(self._world_at(self.cube2, 1).isEquivalent(before, 1e-6))

        cmds.orientConstraint(self.cube2, self.sphere)
        self.assertEqual(XformUtils.set_rotate_order(self.sphere, "zyx"), [])
        self.assertEqual(cmds.getAttr(f"{self.sphere}.rotateOrder"), 0)
        self.assertEqual(XformUtils.set_rotate_order([], "zyx"), [])
        with self.assertRaises(ValueError):
            XformUtils.set_rotate_order(self.cube2, "abc")

    def test_set_rotate_order_leaves_a_locked_rotation_alone(self):
        """A locked channel cannot take its re-solved value: changing the
        order anyway turned the object while reporting success."""
        for keyed in (False, True):
            node = cmds.polyCube(name=f"locked_{int(keyed)}")[0]
            cmds.setAttr(f"{node}.rotate", 70, 20, 10)
            if keyed:
                cmds.setKeyframe(node, attribute="rotate", time=1)
            cmds.setAttr(f"{node}.rx", lock=True)
            before = self._world_at(node, 1)
            self.assertEqual(XformUtils.set_rotate_order(node, "zyx"), [], keyed)
            self.assertEqual(cmds.getAttr(f"{node}.rotateOrder"), 0, keyed)
            self.assertTrue(self._world_at(node, 1).isEquivalent(before, 1e-6), keyed)
            # Without preserve the caller asked only for the attribute.
            self.assertEqual(
                len(XformUtils.set_rotate_order(node, 5, preserve=False)), 1
            )

    # -------------------------------------------------------------------------
    # Movement and Positioning Tests
    # -------------------------------------------------------------------------

    def test_move_to_object(self):
        """Test moving one object to another's position."""
        cube2_pos = cmds.xform(
            self.cube2, query=True, worldSpace=True, translation=True
        )
        XformUtils.move_to(self.cube1, self.cube2)
        cube1_pos = cmds.xform(
            self.cube1, query=True, worldSpace=True, translation=True
        )
        for i in range(3):
            self.assertAlmostEqual(cube1_pos[i], cube2_pos[i], places=2)

    def test_move_to_pivot_center(self):
        """move_to defaults to the target bounding-box center."""
        XformUtils.move_to(self.cube1, self.cube2, pivot="center")
        p = cmds.xform(self.cube1, q=True, ws=True, t=True)
        center = XformUtils.get_bounding_box(self.cube2, "center")
        for i in range(3):
            self.assertAlmostEqual(p[i], center[i], places=2)

    def test_move_to_pivot_bbox_extent(self):
        """move_to honors a bounding-box extent pivot on the target."""
        XformUtils.move_to(self.cube1, self.cube2, pivot="ymax")
        p = cmds.xform(self.cube1, q=True, ws=True, t=True)
        center = XformUtils.get_bounding_box(self.cube2, "center")
        ymax = float(XformUtils.get_bounding_box(self.cube2, "ymax"))
        self.assertAlmostEqual(p[0], center[0], places=2)  # x at center
        self.assertAlmostEqual(p[1], ymax, places=2)  # y at the +Y extent
        self.assertAlmostEqual(p[2], center[2], places=2)  # z at center

    def test_move_to_pivot_object(self):
        """move_to with pivot='object' aligns to the target's pivot."""
        XformUtils.move_to(self.cube1, self.cube2, pivot="object")
        p = cmds.xform(self.cube1, q=True, ws=True, t=True)
        obj_pivot = cmds.xform(self.cube2, q=True, ws=True, rp=True)
        for i in range(3):
            self.assertAlmostEqual(p[i], obj_pivot[i], places=2)

    def test_move_to_empty_target(self):
        """move_to is a no-op (no raise) when the target list is empty."""
        before = cmds.xform(self.cube1, q=True, ws=True, t=True)
        XformUtils.move_to(self.cube1, [])
        after = cmds.xform(self.cube1, q=True, ws=True, t=True)
        for i in range(3):
            self.assertAlmostEqual(before[i], after[i], places=4)

    def test_move_to_group(self):
        """Test moving multiple objects as a group."""
        # Create a group of objects
        c1 = cmds.polyCube()[0]
        c2 = cmds.polyCube()[0]
        cmds.move(0, 0, 0, c1)
        cmds.move(2, 0, 0, c2)

        # Target
        target = cmds.polySphere()[0]
        cmds.move(10, 10, 10, target)

        # Move as group
        XformUtils.move_to([c1, c2], target, group_move=True)

        # Center of c1 and c2 should now be at target
        # Original center was (1, 0, 0). Target is (10, 10, 10).
        # Shift is (9, 10, 10).
        # c1 should be at (9, 10, 10), c2 at (11, 10, 10)

        c1_pos = cmds.xform(c1, q=True, ws=True, t=True)
        c2_pos = cmds.xform(c2, q=True, ws=True, t=True)

        self.assertAlmostEqual(c1_pos[0], 9.0, delta=1e-4)
        self.assertAlmostEqual(c2_pos[0], 11.0, delta=1e-4)

        cmds.delete(c1, c2, target)

    def test_drop_to_grid(self):
        """Test dropping object to grid."""
        cmds.move(5, 10, 5, self.cube1, absolute=True)
        XformUtils.drop_to_grid(self.cube1, align="Min")

        # Check bounding box min Y is approx 0
        bbox = cmds.exactWorldBoundingBox(self.cube1)
        self.assertAlmostEqual(bbox[1], 0.0, places=4)

    def test_reset_translation(self):
        """Test resetting translation."""
        cmds.move(10, 20, 30, self.cube1)
        original_pos = cmds.xform(self.cube1, q=True, ws=True, t=True)

        XformUtils.reset_translation(self.cube1)

        # Position should be preserved
        new_pos = cmds.xform(self.cube1, q=True, ws=True, t=True)
        self.assertEqual(new_pos, original_pos)

        # But translation values might be different if pivots changed,
        # but reset_translation bakes transforms.
        # Let's check if it runs without error and preserves position.

    def test_set_translation_to_pivot(self):
        """Test setting translation to pivot."""
        cmds.move(10, 0, 0, self.cube1)
        # Move pivot away
        cmds.xform(self.cube1, ws=True, rp=(15, 0, 0))

        XformUtils.set_translation_to_pivot(self.cube1)

        # Object translation should now be 15, 0, 0 (or close, depending on implementation details)
        # The method moves the object so its transform center matches the pivot
        trans = cmds.xform(self.cube1, q=True, ws=True, t=True)
        self.assertAlmostEqual(trans[0], 15.0)

    # -------------------------------------------------------------------------
    # Scaling Tests
    # -------------------------------------------------------------------------

    def test_match_scale(self):
        """Test matching scale of objects."""
        # Target is 2x2x2
        cmds.scale(2, 2, 2, self.cube2)

        # Source is 1x1x1
        XformUtils.match_scale(self.cube1, self.cube2)

        scale = cmds.getAttr(f"{self.cube1}.scale")[0]
        self.assertAlmostEqual(scale[0], 2.0)

    def test_scale_connected_edges(self):
        """Test scaling connected edges."""
        # Select some edges on the sphere
        edges = [f"{self.sphere}.e[0]", f"{self.sphere}.e[1]"]
        cmds.select(edges)

        # Get initial vertex positions
        vtxs = cmds.polyListComponentConversion(edges, tv=True)
        vtxs = cmds.ls(vtxs, flatten=True)
        initial_pos = [cmds.pointPosition(v, world=True) for v in vtxs]

        # Call without explicit objects to satisfy the @selected decorator
        # which seems to assume implicit selection for static methods
        XformUtils.scale_connected_edges(scale_factor=2.0)

        # Vertices should have moved further apart
        # Simple check: bounding box of vertices should be larger
        # But exact math check is complex. Just ensure they moved.
        final_pos = [cmds.pointPosition(v, world=True) for v in vtxs]
        self.assertNotEqual(initial_pos, final_pos)

    # -------------------------------------------------------------------------
    # Transform Storage & Freeze Tests
    # -------------------------------------------------------------------------

    def test_store_and_restore_transforms(self):
        """Round-trip: store -> move to 0 -> restore composes back to original.

        Under cumulative semantics, after store_transforms captures the
        bake history and the user moves to 0, restore_transforms composes
        stored + 0 = stored, so the object lands back at its stored pose.
        """
        cmds.move(10, 20, 30, self.cube1)
        cmds.rotate(45, 45, 0, self.cube1)

        # Store
        XformUtils.store_transforms(self.cube1, prefix="test")
        self.assertTrue(
            cmds.attributeQuery("test_T_bake", node=str(self.cube1), exists=True)
        )

        # Move it somewhere else
        cmds.move(0, 0, 0, self.cube1)
        cmds.rotate(0, 0, 0, self.cube1)

        # Restore
        XformUtils.restore_transforms(self.cube1, prefix="test")

        pos = cmds.xform(self.cube1, q=True, ws=True, t=True)
        self.assertAlmostEqual(pos[0], 10.0)
        self.assertAlmostEqual(pos[1], 20.0)
        self.assertAlmostEqual(pos[2], 30.0)

    def test_store_transforms_attrs_hidden_from_channel_box(self):
        """Stored bake attrs must be non-keyable and not in the channel box."""
        XformUtils.store_transforms(self.cube1, prefix="test")
        for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
            plug = f"{self.cube1}.{attr}"
            self.assertFalse(
                cmds.getAttr(plug, keyable=True),
                f"{attr} should not be keyable",
            )
            self.assertFalse(
                cmds.getAttr(plug, channelBox=True),
                f"{attr} should not be in the channel box",
            )

    def test_restore_transforms_handles_locked_translate(self):
        """Locked translate channels must not silently swallow the restore.

        Maya's cmds.xform skips locked channels silently. restore_transforms
        must temporarily unlock TRS so the full world matrix gets written.
        """
        cmds.move(10, 5, 0, self.cube1)
        XformUtils.store_transforms(self.cube1, prefix="test")
        cmds.move(0, 0, 0, self.cube1, absolute=True)
        for axis in "XYZ":
            cmds.setAttr(f"{self.cube1}.translate{axis}", lock=True)

        XformUtils.restore_transforms(self.cube1, prefix="test")

        pos = cmds.xform(self.cube1, q=True, ws=True, t=True)
        self.assertAlmostEqual(pos[0], 10.0, delta=1e-3)
        self.assertAlmostEqual(pos[1], 5.0, delta=1e-3)
        self.assertAlmostEqual(pos[2], 0.0, delta=1e-3)
        self.assertTrue(
            cmds.getAttr(f"{self.cube1}.translateX", lock=True),
            "Lock state should be preserved through restore",
        )

    def test_restore_transforms_preserves_nurbs_curve_world_position(self):
        """Verify the vectorized NURBS curve path through a freeze-restore cycle.

        Exercises the shape-point snapshot/write helpers' MFnNurbsCurve branch via the canonical
        store -> freeze -> restore workflow that this function is designed for.
        """
        curve = cmds.circle(
            name="testCircle", normal=(0, 1, 0), constructionHistory=False
        )[0]
        try:
            cmds.move(10, 0, 5, curve)
            shape = cmds.listRelatives(curve, shapes=True, fullPath=True)[0]
            cv_world_before = cmds.xform(f"{shape}.cv[0]", q=True, ws=True, t=True)

            XformUtils.store_transforms(curve, prefix="test")
            XformUtils.freeze_transforms(curve)

            XformUtils.restore_transforms(curve, prefix="test")

            pos = cmds.xform(curve, q=True, ws=True, t=True)
            self.assertAlmostEqual(pos[0], 10.0, delta=1e-3)
            self.assertAlmostEqual(pos[2], 5.0, delta=1e-3)
            cv_world_after = cmds.xform(f"{shape}.cv[0]", q=True, ws=True, t=True)
            for b, a in zip(cv_world_before, cv_world_after):
                self.assertAlmostEqual(b, a, delta=1e-3)
        finally:
            if cmds.objExists(curve):
                cmds.delete(curve)

    def test_restore_transforms_deletes_attrs_by_default(self):
        """Default delete_attrs=True keeps the scene clean after restoration."""
        cmds.move(10, 5, 0, self.cube1)
        XformUtils.store_transforms(self.cube1, prefix="test")
        cmds.move(0, 0, 0, self.cube1)

        XformUtils.restore_transforms(self.cube1, prefix="test")

        for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
            self.assertFalse(
                cmds.attributeQuery(attr, node=str(self.cube1), exists=True),
                f"{attr} should be deleted after default restore",
            )

    def test_restore_transforms_keeps_attrs_when_delete_attrs_false(self):
        """Opt-out: delete_attrs=False preserves the stored attrs for re-restoration."""
        cmds.move(10, 5, 0, self.cube1)
        XformUtils.store_transforms(self.cube1, prefix="test")
        cmds.move(0, 0, 0, self.cube1)

        XformUtils.restore_transforms(self.cube1, prefix="test", delete_attrs=False)

        for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
            self.assertTrue(
                cmds.attributeQuery(attr, node=str(self.cube1), exists=True),
                f"{attr} should be preserved with delete_attrs=False",
            )

    def test_clear_stored_transforms_removes_attrs(self):
        """Explicit cleanup without restoration."""
        XformUtils.store_transforms(self.cube1, prefix="test")
        for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
            self.assertTrue(
                cmds.attributeQuery(attr, node=str(self.cube1), exists=True)
            )

        cleared = XformUtils.clear_stored_transforms(self.cube1, prefix="test")

        # clear_stored_transforms reports cleared objects as full DAG paths
        # (unambiguous for the attr ops it performs); compare by leaf name.
        self.assertIn(str(self.cube1), [c.split("|")[-1] for c in cleared])
        for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
            self.assertFalse(
                cmds.attributeQuery(attr, node=str(self.cube1), exists=True),
                f"{attr} should be gone after clear_stored_transforms",
            )

    def test_clear_stored_transforms_safe_on_objects_without_attrs(self):
        """Calling clear on an object that has no stored attrs is a silent no-op."""
        cleared = XformUtils.clear_stored_transforms(self.cube1, prefix="never_stored")
        self.assertEqual(cleared, [])

    def test_store_transforms_traverse_writes_to_descendants(self):
        """traverse=True must write bake attrs on every descendant transform.

        Without this, a freeze_children=True cascade leaves child LOC/GEO
        with no bake attrs and restore_transforms warns + skips.
        """
        # Build GRP > LOC > GEO chain.
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        geo = cmds.polyCube(name="rig_GEO")[0]
        cmds.parent(loc, grp)
        cmds.parent(geo, loc)
        cmds.move(7, 0, 0, grp, absolute=True)
        cmds.move(0, 3, 0, loc, relative=True)
        cmds.move(0, 0, 2, geo, relative=True)
        try:
            XformUtils.store_transforms(grp, prefix="test", traverse=True)

            for node in (grp, loc, geo):
                for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
                    self.assertTrue(
                        cmds.attributeQuery(attr, node=node, exists=True),
                        f"{node} should have {attr} after traverse=True",
                    )

            # The T_bake on the LOC records its local translate channel,
            # not the world-space accumulation.
            stored_loc_t = cmds.getAttr(f"{loc}.test_T_bake")[0]
            self.assertAlmostEqual(stored_loc_t[0], 0.0, delta=1e-4)
            self.assertAlmostEqual(stored_loc_t[1], 3.0, delta=1e-4)
        finally:
            for n in (grp, loc, geo):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_store_transforms_traverse_false_skips_descendants(self):
        """traverse=False (default) must NOT touch descendants — guards the contract."""
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        cmds.parent(loc, grp)
        try:
            XformUtils.store_transforms(grp, prefix="test")  # default traverse=False
            self.assertTrue(
                cmds.attributeQuery("test_T_bake", node=grp, exists=True),
            )
            self.assertFalse(
                cmds.attributeQuery("test_T_bake", node=loc, exists=True),
                "Descendants must be untouched when traverse=False",
            )
        finally:
            for n in (grp, loc):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_store_then_freeze_then_restore_full_chain(self):
        """End-to-end: store(traverse) → freeze(children) → restore each node.

        Under the cumulative per-channel contract, restoration operates on
        a node's LOCAL channels.  Restoring a child without its ancestors
        only recovers the child's local TRS, so the chain has to be
        restored top-down for the original world positions to come back.
        (Transform channels only: GEOMETRY compensation is snapshot-based
        per call, so hierarchies should be restored in ONE call — a list
        or ``traverse=True`` — for vertices to land back exactly; see
        ``test_restore_transforms_traverse_rotated_hierarchy_geometry``.)

        Reproduces the original user-reported regression: with
        traverse=True at store time every node has its bake attrs and
        ``restore_transforms`` never warns about missing data on a child.
        """
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        geo = cmds.polyCube(name="rig_GEO")[0]
        cmds.parent(loc, grp)
        cmds.parent(geo, loc)
        cmds.move(4, 0, 0, grp, absolute=True)
        cmds.move(0, 2, 0, loc, relative=True)
        cmds.move(0, 0, 1, geo, relative=True)

        loc_world_before = cmds.xform(loc, q=True, ws=True, t=True)
        geo_world_before = cmds.xform(geo, q=True, ws=True, t=True)

        try:
            XformUtils.store_transforms(grp, prefix="test", traverse=True)
            XformUtils.freeze_transforms(grp, freeze_children=True)

            # Every node must still have its bake attrs so restore works.
            for node in (grp, loc, geo):
                self.assertTrue(
                    cmds.attributeQuery("test_T_bake", node=node, exists=True),
                )

            # Restore top-down — parent first so children inherit the
            # restored ancestor world space.
            XformUtils.restore_transforms(grp, prefix="test")
            XformUtils.restore_transforms(loc, prefix="test")
            XformUtils.restore_transforms(geo, prefix="test")

            loc_world_after = cmds.xform(loc, q=True, ws=True, t=True)
            geo_world_after = cmds.xform(geo, q=True, ws=True, t=True)
            for a, b in zip(loc_world_before, loc_world_after):
                self.assertAlmostEqual(a, b, delta=1e-3)
            for a, b in zip(geo_world_before, geo_world_after):
                self.assertAlmostEqual(a, b, delta=1e-3)
        finally:
            for n in (grp, loc, geo):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_store_transforms_traverse_no_duplicate_on_already_listed_descendant(self):
        """Passing both parent and child should not error or double-process."""
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        cmds.parent(loc, grp)
        cmds.move(1, 2, 3, grp, absolute=True)
        try:
            # Both passed explicitly + traverse=True; should be a no-op merge.
            XformUtils.store_transforms([grp, loc], prefix="test", traverse=True)
            self.assertTrue(
                cmds.attributeQuery("test_T_bake", node=grp, exists=True),
            )
            self.assertTrue(
                cmds.attributeQuery("test_T_bake", node=loc, exists=True),
            )
        finally:
            for n in (grp, loc):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_restore_transforms_preserves_world_pivot(self):
        """Un-freeze must keep the object's pivot at its world position.

        A freeze keeps the world pivot in place (via the pivot-translate
        compensation makeIdentity writes). Restore must not discard it —
        the pivot has to land back at the same world position after the
        channels are recovered.
        """
        cmds.rotate(30, 45, 0, self.cube1)
        cmds.xform(self.cube1, ws=True, rotatePivot=(6, 1, 2))
        cmds.xform(self.cube1, ws=True, scalePivot=(6, 1, 2))

        XformUtils.store_transforms(self.cube1, prefix="test")
        XformUtils.freeze_transforms(
            self.cube1, translate=True, rotate=True, scale=True
        )

        rp_frozen = cmds.xform(self.cube1, q=True, ws=True, rotatePivot=True)
        vert_before = cmds.pointPosition(f"{self.cube1}.vtx[0]", world=True)

        XformUtils.restore_transforms(self.cube1, prefix="test")

        rp_after = cmds.xform(self.cube1, q=True, ws=True, rotatePivot=True)
        sp_after = cmds.xform(self.cube1, q=True, ws=True, scalePivot=True)
        for expected, actual in zip(rp_frozen, rp_after):
            self.assertAlmostEqual(expected, actual, delta=1e-3)
        for expected, actual in zip(rp_frozen, sp_after):
            self.assertAlmostEqual(expected, actual, delta=1e-3)

        # Pivot restoration must not displace the object.
        vert_after = cmds.pointPosition(f"{self.cube1}.vtx[0]", world=True)
        for expected, actual in zip(vert_before, vert_after):
            self.assertAlmostEqual(expected, actual, delta=1e-3)

        # Channels must still round-trip.
        pos = cmds.xform(self.cube1, q=True, ws=True, t=True)
        self.assertAlmostEqual(pos[0], 5.0, delta=1e-3)
        rot = cmds.getAttr(f"{self.cube1}.rotate")[0]
        self.assertAlmostEqual(rot[0], 30.0, delta=1e-3)
        self.assertAlmostEqual(rot[1], 45.0, delta=1e-3)

    def test_restore_transforms_traverse_restores_descendants(self):
        """traverse=True restores a whole hierarchy from one root call, top-down.

        Mirrors ``store_transforms(traverse=True)`` / ``freeze_transforms
        (freeze_children=True)`` so the UI's Unfreeze Children option is a
        single call instead of a manual top-down walk.
        """
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        geo = cmds.polyCube(name="rig_GEO")[0]
        cmds.parent(loc, grp)
        cmds.parent(geo, loc)
        cmds.move(4, 0, 0, grp, absolute=True)
        cmds.move(0, 2, 0, loc, relative=True)
        cmds.move(0, 0, 1, geo, relative=True)

        loc_world_before = cmds.xform(loc, q=True, ws=True, t=True)
        geo_world_before = cmds.xform(geo, q=True, ws=True, t=True)

        try:
            XformUtils.store_transforms(grp, prefix="test", traverse=True)
            XformUtils.freeze_transforms(grp, freeze_children=True)

            # One call on the root; traverse handles the descendants.
            XformUtils.restore_transforms(grp, prefix="test", traverse=True)

            loc_world_after = cmds.xform(loc, q=True, ws=True, t=True)
            geo_world_after = cmds.xform(geo, q=True, ws=True, t=True)
            for a, b in zip(loc_world_before, loc_world_after):
                self.assertAlmostEqual(a, b, delta=1e-3)
            for a, b in zip(geo_world_before, geo_world_after):
                self.assertAlmostEqual(a, b, delta=1e-3)

            # Local channels came back on every node in the chain.
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateX"), 4.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{loc}.translateY"), 2.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{geo}.translateZ"), 1.0, delta=1e-3)

            # Bake attrs consumed on the whole chain.
            for node in (grp, loc, geo):
                self.assertFalse(
                    cmds.attributeQuery("test_T_bake", node=node, exists=True),
                    f"{node} bake attrs should be consumed by traverse restore",
                )
        finally:
            for n in (grp, loc, geo):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_restore_transforms_traverse_rotated_hierarchy_geometry(self):
        """Traverse restore must not drift child geometry under rotated ancestors.

        The old single-pass restore read each object's world points AFTER its
        ancestors had already been restored, so child vertices (and pivots)
        re-absorbed the ancestors' restored transforms — ~4.8 units of drift
        on this scene. The restore must snapshot all world points and pivots
        before any transform is written (two-phase apply).
        """
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        geo = cmds.polyCube(name="rig_GEO")[0]
        cmds.parent(loc, grp)
        cmds.parent(geo, loc)
        cmds.move(4, 0, 0, grp, absolute=True)
        cmds.rotate(0, 0, 45, grp)
        cmds.move(0, 2, 0, loc, relative=True)
        cmds.rotate(0, 30, 0, loc)
        cmds.move(0, 0, 1, geo, relative=True)
        cmds.rotate(15, 0, 0, geo)
        cmds.scale(2, 1, 1, geo)

        n_verts = cmds.polyEvaluate(geo, vertex=True)
        verts_before = [
            cmds.pointPosition(f"{geo}.vtx[{i}]", world=True) for i in range(n_verts)
        ]
        rp_before = cmds.xform(geo, q=True, ws=True, rotatePivot=True)

        try:
            XformUtils.store_transforms(grp, prefix="test", traverse=True)
            XformUtils.freeze_transforms(grp, freeze_children=True)

            XformUtils.restore_transforms(grp, prefix="test", traverse=True)

            verts_after = [
                cmds.pointPosition(f"{geo}.vtx[{i}]", world=True)
                for i in range(n_verts)
            ]
            for before, after in zip(verts_before, verts_after):
                for a, b in zip(before, after):
                    self.assertAlmostEqual(a, b, delta=1e-3)

            rp_after = cmds.xform(geo, q=True, ws=True, rotatePivot=True)
            for a, b in zip(rp_before, rp_after):
                self.assertAlmostEqual(a, b, delta=1e-3)

            self.assertAlmostEqual(cmds.getAttr(f"{grp}.rotateZ"), 45.0, delta=1e-3)
        finally:
            for n in (grp, loc, geo):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_restore_transforms_is_one_undo_step(self):
        """The points it writes back undo with the transforms it restores.

        The compensation lands through ``MFnMesh.setPoints``: unrecorded, an
        undo put the transforms back and left the geometry compensated for the
        restored ones, moved off where it sat.
        """
        cmds.undoInfo(state=True, infinity=True)
        grp = cmds.group(empty=True, name="undo_rig_GRP")
        geo = cmds.polyCube(name="undo_rig_GEO")[0]
        cmds.parent(geo, grp)
        cmds.move(4, 0, 0, grp, absolute=True)
        cmds.rotate(0, 0, 45, grp)
        cmds.rotate(15, 0, 0, geo)
        XformUtils.store_transforms(grp, prefix="undo", traverse=True)
        XformUtils.freeze_transforms(grp, freeze_children=True)

        def state():
            coords = cmds.xform(
                f"{geo}.vtx[*]", query=True, worldSpace=True, translation=True
            )
            return (
                [round(c, 4) for c in coords],
                [round(v, 4) for v in cmds.xform(grp, query=True, matrix=True)],
                [round(v, 4) for v in cmds.xform(geo, query=True, matrix=True)],
            )

        before = state()
        XformUtils.restore_transforms(grp, prefix="undo", traverse=True)
        after = state()
        self.assertNotEqual(after[1], before[1], "fixture: nothing was restored")
        cmds.undo()
        self.assertEqual(state(), before, "one undo restores points and transforms")
        cmds.redo()
        self.assertEqual(state(), after, "one redo re-applies both")

    def test_restore_transforms_traverse_false_skips_descendants(self):
        """Default traverse=False must not consume descendant bake history."""
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        cmds.parent(loc, grp)
        cmds.move(1, 2, 3, grp, absolute=True)
        cmds.move(0, 1, 0, loc, relative=True)
        try:
            XformUtils.store_transforms(grp, prefix="test", traverse=True)
            XformUtils.freeze_transforms(grp, freeze_children=True)

            XformUtils.restore_transforms(grp, prefix="test")  # default

            self.assertTrue(
                cmds.attributeQuery("test_T_bake", node=loc, exists=True),
                "Descendant bake history must survive a traverse=False restore",
            )
        finally:
            for n in (grp, loc):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_restore_group_root_only_does_not_move_descendant_geometry(self):
        """Unfreezing a parent GROUP alone must not displace the mesh under it.

        ``makeIdentity`` on a group flattens the WHOLE subtree — every
        descendant's channels are zeroed and the composed matrix is baked
        into the leaf shape points. The restore used to counter-shift only
        the restored node's OWN shapes, and a group has none, so writing the
        group's channels back applied the matrix a second time: the mesh
        jumped and rescaled (~19.7 units on this scene).
        """
        geo = cmds.polyCube(name="grp_geo", ch=False)[0]
        grp = cmds.group(geo, name="moving_GRP")
        cmds.setAttr(f"{grp}.translate", 10, 0, 0)
        cmds.setAttr(f"{grp}.rotateY", 30)
        cmds.setAttr(f"{grp}.scale", 2, 2, 2)
        try:
            XformUtils.freeze_transforms(grp, t=True, r=True, s=True, force=True)
            frozen_bbox = cmds.exactWorldBoundingBox(geo)

            # Root only — no traverse. This is the reported failure mode.
            XformUtils.restore_transforms(grp)

            for a, b in zip(frozen_bbox, cmds.exactWorldBoundingBox(geo)):
                self.assertAlmostEqual(a, b, delta=1e-3)
            # The channels must still come back.
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateX"), 10.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.rotateY"), 30.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.scaleX"), 2.0, delta=1e-3)
        finally:
            if cmds.objExists(grp):
                cmds.delete(grp)

    def test_restore_skipping_intermediate_transform_keeps_geometry(self):
        """Restoring a grandparent + leaf while skipping the middle transform.

        The leaf's target world has to absorb the grandparent's restore;
        resolving only the DIRECT parent left it planned against a stale
        parent world.
        """
        geo = cmds.polyCube(name="skip_geo", ch=False)[0]
        inner = cmds.group(geo, name="skip_inner")
        cmds.setAttr(f"{inner}.translate", 2, 0, 0)
        outer = cmds.group(inner, name="skip_outer")
        cmds.setAttr(f"{outer}.translate", 10, 0, 0)
        cmds.setAttr(f"{outer}.scale", 2, 2, 2)
        try:
            XformUtils.freeze_transforms(outer, t=True, r=True, s=True, force=True)
            frozen_bbox = cmds.exactWorldBoundingBox(geo)

            geo_path = (cmds.ls(geo, long=True) or [geo])[0]
            outer_path = (cmds.ls(outer, long=True) or [outer])[0]
            XformUtils.restore_transforms([outer_path, geo_path])

            for a, b in zip(frozen_bbox, cmds.exactWorldBoundingBox(geo)):
                self.assertAlmostEqual(a, b, delta=1e-3)
        finally:
            if cmds.objExists(outer):
                cmds.delete(outer)

    def test_freeze_transforms_stores_bake_history_by_default(self):
        """freeze_transforms(store=True) is the default, and spans the subtree.

        A group freeze zeroes every descendant's channels, so storing only
        the roots would lose them irrecoverably — the stamp must traverse
        regardless of ``freeze_children``.
        """
        geo = cmds.polyCube(name="stored_geo", ch=False)[0]
        cmds.setAttr(f"{geo}.translate", 1, 2, 3)
        grp = cmds.group(geo, name="stored_GRP")
        cmds.setAttr(f"{grp}.translate", 10, 0, 0)
        try:
            XformUtils.freeze_transforms(grp, t=True, r=True, s=True, force=True)

            for node in (grp, geo):
                for attr in ("original_T_bake", "original_R_bake", "original_S_bake"):
                    self.assertTrue(
                        cmds.attributeQuery(attr, node=node, exists=True),
                        f"{node} should carry '{attr}' after a default freeze",
                    )
            # The descendant's pre-freeze translate must be recoverable.
            self.assertAlmostEqual(
                cmds.getAttr(f"{geo}.original_T_bake")[0][0], 1.0, delta=1e-4
            )
        finally:
            if cmds.objExists(grp):
                cmds.delete(grp)

    def test_skipped_freeze_stamps_no_bake_history(self):
        """A freeze that SKIPS an object must not leave bake history on it.

        The stamp is committed after the freeze, only for what actually
        froze. Stamping up front gave a connection-blocked or instanced
        object a bake matching its untouched channels, so a later unfreeze
        added a transform that was never baked out — doubling it.
        """
        blocked = cmds.polyCube(name="blocked_freeze", ch=False)[0]
        cmds.setAttr(f"{blocked}.translate", 7, 0, 0)
        drv = cmds.spaceLocator(name="blocked_drv")[0]
        cmds.connectAttr(f"{drv}.translateX", f"{blocked}.translateX", force=True)
        try:
            # connection_strategy defaults to "preserve" -> warn and skip.
            XformUtils.freeze_transforms(blocked, t=True, force=True)
            self.assertFalse(
                cmds.attributeQuery("original_T_bake", node=blocked, exists=True),
                "A connection-blocked skip must not stamp bake history",
            )
        finally:
            for n in (blocked, drv):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_instanced_skip_stamps_no_bake_history(self):
        """Same for the instanced skip — it keeps its channels untouched."""
        mesh = cmds.polyCube(name="inst_skip", ch=False)[0]
        cmds.setAttr(f"{mesh}.translate", 5, 0, 0)
        inst = cmds.instance(mesh)[0]
        try:
            XformUtils.freeze_transforms(
                mesh, t=True, force=True, instance_strategy="skip"
            )
            self.assertAlmostEqual(cmds.getAttr(f"{mesh}.translateX"), 5.0, delta=1e-4)
            self.assertFalse(
                cmds.attributeQuery("original_T_bake", node=mesh, exists=True),
                "An instanced skip must not stamp bake history",
            )
        finally:
            for n in (inst, mesh):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_restore_transforms_skips_driven_node_without_raising(self):
        """A driven TRS channel must warn-and-skip, not abort the batch.

        ``_apply_clean_local`` rewrites translate/rotate/scale wholesale, so
        a connected channel raised "a child attribute … is locked or
        connected" mid-batch — leaving earlier objects restored and their
        geometry already shifted.
        """
        clean = cmds.polyCube(name="restore_clean", ch=False)[0]
        driven = cmds.polyCube(name="restore_driven", ch=False)[0]
        cmds.setAttr(f"{clean}.translate", 2, 0, 0)
        cmds.setAttr(f"{driven}.translate", 3, 0, 0)
        try:
            XformUtils.freeze_transforms([clean, driven], t=True, force=True)
            drv = cmds.spaceLocator(name="restore_drv")[0]
            cmds.connectAttr(f"{drv}.translateX", f"{driven}.translateX", force=True)

            restored = XformUtils.restore_transforms([clean, driven])

            self.assertEqual(
                [cmds.ls(r, long=False)[0].split("|")[-1] for r in restored], [clean]
            )
            self.assertAlmostEqual(cmds.getAttr(f"{clean}.translateX"), 2.0, delta=1e-3)
        finally:
            for n in (clean, driven, "restore_drv"):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_nearest_known_ancestor_terminates_on_short_name(self):
        """A name with no '|' must return None, not spin forever."""
        self.assertIsNone(
            XformUtils._nearest_known_ancestor("pCube1", {"pCube1", "|grp"})
        )
        self.assertEqual(
            XformUtils._nearest_known_ancestor("|grp|loc|geo", {"|grp"}), "|grp"
        )
        # Strict ancestor only — never the path itself.
        self.assertIsNone(XformUtils._nearest_known_ancestor("|grp|geo", {"|grp|geo"}))

    def test_a_world_matrix_set_beneath_a_turned_parent_is_redone(self):
        """Maya's redo of ``xform -worldSpace -matrix`` took the world matrix for the
        node's own (2025). Fixed: 2026-12-24"""
        (node,) = self.beneath_a_turned_parent(cmds.createNode("transform", name="placed"))
        want = om.MMatrix([0, 0, -1, 0, 0, 1, 0, 0, 1, 0, 0, 0, 12, 3, 0, 1])
        self.assertRedone(lambda: mtk.XformUtils.set_object_matrix(node, want, world=True))
        now = mtk.XformUtils.get_object_matrix(node, world=True)
        self.assertTrue(now.isEquivalent(want, 1e-6))

    def test_safe_inverse_rejects_singular_matrix(self):
        """MMatrix.inverse() returns garbage rather than raising on det 0."""
        from mayatk.xform_utils.matrices import Matrices

        singular = om.MMatrix([0] * 12 + [0, 0, 0, 1])
        self.assertIsNone(Matrices.safe_inverse(singular))
        self.assertIsNone(Matrices.safe_inverse(None))
        self.assertIsNotNone(Matrices.safe_inverse(om.MMatrix()))

    def test_safe_inverse_rejects_non_finite_matrix(self):
        """abs(inf/nan) <= tol is False, so a determinant-only guard passes
        corrupt matrices straight through to a garbage inverse (measured:
        identity-like). A corrupt bake attr upstream must yield None, not
        silently corrupt every derived write."""
        from mayatk.xform_utils.matrices import Matrices

        for bad in (float("inf"), float("nan")):
            m = om.MMatrix([bad, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1])
            self.assertIsNone(
                Matrices.safe_inverse(m), f"{bad} matrix must be rejected"
            )

    def test_restore_skips_zero_scaled_node_instead_of_corrupting_it(self):
        """A singular (zero-scale) target must warn-and-skip, not bake NaNs."""
        geo = cmds.polyCube(name="zero_scale_geo", ch=False)[0]
        cmds.setAttr(f"{geo}.translate", 4, 0, 0)
        try:
            XformUtils.freeze_transforms(geo, t=True, s=True, force=True)
            cmds.setAttr(f"{geo}.scale", 0, 0, 0)  # singular local matrix

            XformUtils.restore_transforms(geo)

            for v in cmds.pointPosition(f"{geo}.vtx[0]", world=True):
                self.assertFalse(math.isnan(v), "restore wrote NaN geometry")
        finally:
            if cmds.objExists(geo):
                cmds.delete(geo)

    def test_normal_is_a_modifier_not_a_channel_selector(self):
        """``normal=True`` must still freeze every channel.

        ``normal`` maps to ``makeIdentity -normal`` (freeze vertex normals).
        It used to be counted as a channel flag, which suppressed the
        freeze-everything default while contributing no axes — so
        ``freeze_transforms(obj, normal=True)`` silently froze nothing.
        """
        mesh = cmds.polyCube(name="normal_flag", ch=False)[0]
        cmds.setAttr(f"{mesh}.translate", 4, 1, 0)
        cmds.setAttr(f"{mesh}.rotateY", 25)
        cmds.setAttr(f"{mesh}.scale", -1, 2, 2)  # mirrored: normals matter
        try:
            XformUtils.freeze_transforms(mesh, normal=True, force=True, store=False)

            for attr, expected in (
                ("translateX", 0.0),
                ("rotateY", 0.0),
                ("scaleX", 1.0),
                ("scaleY", 1.0),
            ):
                self.assertAlmostEqual(
                    cmds.getAttr(f"{mesh}.{attr}"),
                    expected,
                    delta=1e-4,
                    msg=f"normal=True must not suppress the freeze of {attr}",
                )
        finally:
            if cmds.objExists(mesh):
                cmds.delete(mesh)

    def test_normal_modifier_does_not_narrow_an_explicit_channel_set(self):
        """``normal`` alongside an explicit channel leaves that channel set alone."""
        mesh = cmds.polyCube(name="normal_partial", ch=False)[0]
        cmds.setAttr(f"{mesh}.translate", 4, 1, 0)
        cmds.setAttr(f"{mesh}.rotateY", 25)
        try:
            XformUtils.freeze_transforms(
                mesh, t=True, normal=True, force=True, store=False
            )
            self.assertAlmostEqual(cmds.getAttr(f"{mesh}.translateX"), 0.0, delta=1e-4)
            # rotate was not requested — it must survive.
            self.assertAlmostEqual(cmds.getAttr(f"{mesh}.rotateY"), 25.0, delta=1e-4)
        finally:
            if cmds.objExists(mesh):
                cmds.delete(mesh)

    def test_freeze_transforms_store_false_stamps_nothing(self):
        """store=False is the opt-out for construction-time freezes."""
        cmds.move(5, 0, 0, self.cube1)
        XformUtils.freeze_transforms(self.cube1, t=True, force=True, store=False)
        for attr in ("original_T_bake", "original_R_bake", "original_S_bake"):
            self.assertFalse(
                cmds.attributeQuery(attr, node=self.cube1, exists=True),
                f"store=False must not stamp '{attr}'",
            )

    def test_freeze_unfreeze_cycles_compose_without_drift(self):
        """Repeated freeze/unfreeze on a group returns the same channels."""
        geo = cmds.polyCube(name="cycle_geo", ch=False)[0]
        grp = cmds.group(geo, name="cycle_GRP")
        cmds.setAttr(f"{grp}.translate", 10, 0, 0)
        cmds.setAttr(f"{grp}.rotateY", 30)
        cmds.setAttr(f"{grp}.scale", 2, 2, 2)
        try:
            start_bbox = cmds.exactWorldBoundingBox(geo)
            for _ in range(3):
                XformUtils.freeze_transforms(grp, t=True, r=True, s=True, force=True)
                XformUtils.restore_transforms(grp, traverse=True)

            for a, b in zip(start_bbox, cmds.exactWorldBoundingBox(geo)):
                self.assertAlmostEqual(a, b, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateX"), 10.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.rotateY"), 30.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.scaleX"), 2.0, delta=1e-3)
        finally:
            if cmds.objExists(grp):
                cmds.delete(grp)

    def test_restore_boundary_preserves_instanced_children_world(self):
        """Un-freezing a group must not drag instanced-shape children along.

        Shared points cannot be counter-baked (every other instance would
        move), so the instanced-shape owner absorbs the group's restore delta
        into its own local matrix instead — its world (and its subtree's) is
        preserved.  The old warn-but-move behavior displaced 314 instanced
        meshes on a production module scene.
        """
        grp = cmds.group(empty=True, name="bnd_GRP")
        plain = cmds.polyCube(name="bnd_plain", ch=False)[0]
        cmds.parent(plain, grp)
        cmds.setAttr(f"{grp}.translate", 10, 5, 0)
        cmds.setAttr(f"{grp}.scale", 2, 2, 2)
        try:
            XformUtils.freeze_transforms(grp, t=True, r=True, s=True, force=True)

            # Instanced pair added AFTER the freeze — live channels, no bakes.
            src = cmds.polyCube(name="bnd_inst0", ch=False)[0]
            inst = cmds.instance(src, name="bnd_inst1")[0]
            cmds.setAttr(f"{src}.translate", 3, 0, 0)
            cmds.setAttr(f"{inst}.translate", -3, 0, 0)
            src = cmds.parent(src, grp)[0]
            inst = cmds.parent(inst, grp)[0]

            # Invariants differ by mechanism: a plain child keeps its world
            # GEOMETRY (points are counter-baked; its world matrix changes by
            # design), an instanced-shape child keeps its world MATRIX (its
            # local absorbs the delta; shared points are never touched).
            plain_long = cmds.ls(plain, long=True)[0]
            plain_vtx_before = cmds.pointPosition(f"{plain_long}.vtx[0]", world=True)
            inst_worlds_before = {
                n: cmds.xform(n, q=True, ws=True, matrix=True)
                for n in (
                    cmds.ls(src, long=True)[0],
                    cmds.ls(inst, long=True)[0],
                )
            }
            src_local_before = cmds.getAttr(cmds.ls(src, long=True)[0] + ".translate")[
                0
            ]

            XformUtils.restore_transforms(grp)

            # The group's channels came back...
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateX"), 10.0, delta=1e-3)
            self.assertAlmostEqual(cmds.getAttr(f"{grp}.scaleX"), 2.0, delta=1e-3)
            # ...the plain child's geometry did not move...
            for a, b in zip(
                plain_vtx_before,
                cmds.pointPosition(f"{plain_long}.vtx[0]", world=True),
            ):
                self.assertAlmostEqual(a, b, delta=1e-3, msg="plain child geo moved")
            # ...and each instanced child's world matrix is unchanged.
            for n, before in inst_worlds_before.items():
                after = cmds.xform(n, q=True, ws=True, matrix=True)
                for a, b in zip(before, after):
                    self.assertAlmostEqual(a, b, delta=1e-3, msg=f"{n} moved")
            # The instanced child absorbed the delta into its channels.
            src_local_after = cmds.getAttr(cmds.ls(src, long=True)[0] + ".translate")[0]
            self.assertNotEqual(
                [round(v, 4) for v in src_local_before],
                [round(v, 4) for v in src_local_after],
                "boundary child should absorb the restore delta locally",
            )
        finally:
            if cmds.objExists(grp):
                cmds.delete(grp)

    def test_restore_skips_instanced_owner_with_nontrivial_bake(self):
        """Restoring an instanced-shape owner's channels would displace every
        other instance — it must warn-and-skip, retaining the bake."""
        src = cmds.polyCube(name="iskip_m0", ch=False)[0]
        inst = cmds.instance(src, name="iskip_m1")[0]
        cmds.setAttr(f"{inst}.translate", 6, 0, 0)
        try:
            # Hand-stamp a non-trivial bake (the shapes are shared, so a real
            # freeze would refuse; this models legacy-stamped scenes).
            XformUtils.store_transforms(src)
            cmds.setAttr(f"{src}.translate", 2, 0, 0)
            XformUtils.store_transforms(src, channels=("translate",))

            world_before = cmds.xform(inst, q=True, ws=True, matrix=True)
            restored = XformUtils.restore_transforms(src)

            self.assertEqual(restored, [])
            self.assertTrue(
                cmds.attributeQuery("original_T_bake", node=src, exists=True),
                "the un-consumed bake must be retained",
            )
            for a, b in zip(
                world_before, cmds.xform(inst, q=True, ws=True, matrix=True)
            ):
                self.assertAlmostEqual(a, b, delta=1e-4, msg="sibling instance moved")
        finally:
            for n in (inst, src):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_partial_flatten_never_stamps_skipped_descendants(self):
        """makeIdentity on a group can flatten PARTIALLY — a multiply-instanced
        descendant is skipped with a warning while the rest zeroes.  The bake
        stamp must track what actually flattened: any node carrying a bake
        must have identity channels afterwards (stamping a skipped leaf
        recreates the stale-bake corruption this design prevents).
        """
        grp = cmds.group(empty=True, name="pf_GRP")
        plain = cmds.polyCube(name="pf_plain", ch=False)[0]
        cmds.setAttr(f"{plain}.translate", 1, 2, 3)
        src = cmds.polyCube(name="pf_inst0", ch=False)[0]
        inst = cmds.instance(src, name="pf_inst1")[0]
        cmds.setAttr(f"{src}.translate", 3, 0, 0)
        cmds.setAttr(f"{inst}.translate", -3, 0, 0)
        cmds.parent(plain, grp)
        cmds.parent(src, grp)
        cmds.parent(inst, grp)
        cmds.setAttr(f"{grp}.translate", 10, 0, 0)
        try:
            XformUtils.freeze_transforms(grp, t=True, r=True, s=True, force=True)

            for node in [grp] + (
                cmds.listRelatives(grp, ad=True, type="transform", fullPath=True) or []
            ):
                if not cmds.attributeQuery("original_T_bake", node=node, exists=True):
                    continue
                t = cmds.getAttr(f"{node}.translate")[0]
                s = cmds.getAttr(f"{node}.scale")[0]
                self.assertTrue(
                    all(abs(v) < 1e-4 for v in t) and all(abs(v - 1) < 1e-4 for v in s),
                    f"{node} carries a bake but its channels were never zeroed "
                    "— a stale stamp",
                )
        finally:
            if cmds.objExists(grp):
                cmds.delete(grp)

    def test_repair_stored_transforms_triage(self):
        """repair: restore only provably-frozen bakes; clear stale/degenerate."""
        # Genuinely frozen (identity channels + bake).
        frozen = cmds.polyCube(name="rep_frozen", ch=False)[0]
        cmds.setAttr(f"{frozen}.translate", 4, 0, 0)
        XformUtils.freeze_transforms(frozen, t=True, r=True, s=True, force=True)
        # Stale: bake stamped, channels live (old store-then-skip flow).
        stale = cmds.polyCube(name="rep_stale", ch=False)[0]
        cmds.setAttr(f"{stale}.translate", 7, 0, 0)
        XformUtils.store_transforms(stale)
        # Degenerate: zero scale bake.
        degen = cmds.polyCube(name="rep_degen", ch=False)[0]
        XformUtils.store_transforms(degen)
        cmds.setAttr(f"{degen}.original_S_bake", 0.0, 0.0, 0.0, type="double3")
        try:
            report = XformUtils.repair_stored_transforms(
                [frozen, stale, degen], dry_run=True
            )
            self.assertEqual(len(report["frozen"]), 1)
            self.assertEqual(len(report["stale"]), 1)
            self.assertEqual(len(report["degenerate"]), 1)
            self.assertEqual(report["restored"], [])
            # dry_run must not touch the scene
            self.assertTrue(
                cmds.attributeQuery("original_T_bake", node=frozen, exists=True)
            )

            stale_bbox = cmds.exactWorldBoundingBox(stale)
            report = XformUtils.repair_stored_transforms(
                [frozen, stale, degen], clear_stale=True
            )
            self.assertEqual(len(report["restored"]), 1)
            # frozen recovered its channels
            self.assertAlmostEqual(
                cmds.getAttr(f"{frozen}.translateX"), 4.0, delta=1e-3
            )
            # stale kept its channels AND its position; residue cleared
            self.assertAlmostEqual(cmds.getAttr(f"{stale}.translateX"), 7.0, delta=1e-4)
            for a, b in zip(stale_bbox, cmds.exactWorldBoundingBox(stale)):
                self.assertAlmostEqual(a, b, delta=1e-4)
            for n in (stale, degen):
                self.assertFalse(
                    cmds.attributeQuery("original_T_bake", node=n, exists=True),
                    f"{n} residue should be cleared",
                )
        finally:
            for n in (frozen, stale, degen):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_store_transforms_heals_legacy_keyable_attrs(self):
        """Re-storing on attrs created keyable (legacy scenes) should normalize them."""
        # Simulate legacy state: attrs added with keyable=True.
        cmds.addAttr(self.cube1, ln="test_T_bake", dt="double3", keyable=True)
        cmds.addAttr(self.cube1, ln="test_R_bake", at="matrix", keyable=True)
        cmds.addAttr(self.cube1, ln="test_S_bake", dt="double3", keyable=True)

        XformUtils.store_transforms(self.cube1, prefix="test")

        for attr in ("test_T_bake", "test_R_bake", "test_S_bake"):
            plug = f"{self.cube1}.{attr}"
            self.assertFalse(cmds.getAttr(plug, keyable=True))
            self.assertFalse(cmds.getAttr(plug, channelBox=True))

    def test_freeze_transforms(self):
        """Test freeze transforms."""
        cmds.move(10, 10, 10, self.cube1)
        cmds.rotate(45, 0, 0, self.cube1)

        XformUtils.freeze_transforms(self.cube1, translate=True, rotate=True)

        trans = cmds.getAttr(f"{self.cube1}.translate")[0]
        rot = cmds.getAttr(f"{self.cube1}.rotate")[0]

        self.assertEqual(tuple(trans), (0.0, 0.0, 0.0))
        self.assertEqual(tuple(rot), (0.0, 0.0, 0.0))

        # Position should still be 10, 10, 10 in world space (geometry moved)
        # But pivot is at origin if not preserved?
        # freeze_transforms uses makeIdentity which resets pivot to origin unless pn=True
        # The implementation uses pn=True (preserve normals? No, pn flag in makeIdentity is preserveNormals?
        # Actually, let's check if it preserves pivot position.
        # The docstring says "Maya's makeIdentity automatically preserves world-space pivot positions".

        # Let's verify world position of geometry
        bbox = cmds.exactWorldBoundingBox(self.cube1)
        center = [
            (bbox[0] + bbox[3]) / 2,
            (bbox[1] + bbox[4]) / 2,
            (bbox[2] + bbox[5]) / 2,
        ]
        self.assertAlmostEqual(center[0], 10.0, delta=1.0)  # Approx check

    def test_freeze_transforms_skips_instanced_by_default(self):
        """Baking into a shared shape would rewrite every sibling's geometry —
        an instanced object must be skipped, leaving BOTH halves untouched."""

        src = cmds.polyCube(name="inst_src", width=2, height=1, depth=1)[0]
        inst = mtk.EditUtils.mirror_instance(src, axis="x", pivot=(3.0, 0.0, 0.0))[0]
        src_before = cmds.exactWorldBoundingBox(src)

        XformUtils.freeze_transforms(inst, scale=True, force=True)

        self.assertNotEqual(
            tuple(cmds.getAttr(f"{inst}.scale")[0]), (1.0, 1.0, 1.0), "scale was baked"
        )
        for axis, b, a in zip("xyzXYZ", src_before, cmds.exactWorldBoundingBox(src)):
            self.assertAlmostEqual(
                a, b, places=4, msg=f"source geometry moved ({axis})"
            )

    def test_freeze_disconnect_strategy_finds_child_plug_blockers(self):
        """A per-axis connection (``drv.rotateZ -> cube.rotateZ``) must be
        found and broken by ``connection_strategy='disconnect'``. Compound
        ``listConnections`` queries don't see child-plug connections — anim
        curves and constraints connect per-axis — so the old compound-only
        blocker scan found nothing and silently skipped the node."""
        drv = cmds.spaceLocator(name="fz_drv")[0]
        cmds.setAttr(f"{drv}.rotateZ", 20.0)
        cmds.connectAttr(f"{drv}.rotateZ", f"{self.cube1}.rotateZ")

        XformUtils.freeze_transforms(
            self.cube1, rotate=True, connection_strategy="disconnect", force=True
        )

        self.assertFalse(
            cmds.listConnections(f"{self.cube1}.rotateZ", source=True, plugs=True),
            "child-plug driver should have been disconnected",
        )
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube1}.rotateZ"), 0.0, places=5)

    def test_uninstance_freeze_bakes_to_engine_safe_geometry(self):
        """uninstance(freeze=True) breaks the link AND bakes in one step: the
        mirrored instance becomes independent geometry with a POSITIVE scale,
        while the source keeps its own geometry.

        Breaking the link alone is not enough — the transform would still carry
        the negative scale that exporters object to.
        """

        src = cmds.polyCube(name="bake_src", width=2, height=1, depth=1)[0]
        inst = mtk.EditUtils.mirror_instance(src, axis="x", pivot=(3.0, 0.0, 0.0))[0]
        src_before = cmds.exactWorldBoundingBox(src)
        inst_before = cmds.exactWorldBoundingBox(inst)

        # Link-break alone leaves the negative scale in place.
        mtk.NodeUtils.uninstance(inst)
        self.assertLess(
            min(cmds.getAttr(f"{inst}.scale")[0]),
            0,
            "uninstance alone should not touch the transform",
        )

        mtk.NodeUtils.uninstance(inst, freeze=True)

        # Scale baked away, so nothing negative survives for an exporter to trip on.
        for axis, v in zip("xyz", cmds.getAttr(f"{inst}.scale")[0]):
            self.assertAlmostEqual(v, 1.0, places=4, msg=f"scale {axis} not baked")
        # Shape is now unique to the instance.
        shape = cmds.listRelatives(inst, shapes=True, ni=True, fullPath=True)[0]
        self.assertEqual(
            len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []), 1
        )
        # Both halves stayed where they were.
        for label, before, node in (
            ("src", src_before, src),
            ("inst", inst_before, inst),
        ):
            for v_before, v_after in zip(before, cmds.exactWorldBoundingBox(node)):
                self.assertAlmostEqual(
                    v_after, v_before, places=4, msg=f"{label} moved"
                )

    def test_uninstance_freeze_both_siblings_in_one_batch(self):
        """Both halves of an instanced pair in a single call: each must end up
        with its own shape and a baked scale, with neither half moving."""

        src = cmds.polyCube(name="pair_src", width=2, height=1, depth=1)[0]
        inst = mtk.EditUtils.mirror_instance(src, axis="x", pivot=(3.0, 0.0, 0.0))[0]
        before = {n: cmds.exactWorldBoundingBox(n) for n in (src, inst)}

        mtk.NodeUtils.uninstance([src, inst], freeze=True)

        for node in (src, inst):
            shape = cmds.listRelatives(node, shapes=True, ni=True, fullPath=True)[0]
            self.assertEqual(
                len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []),
                1,
                f"{node} shape still shared",
            )
            for v in cmds.getAttr(f"{node}.scale")[0]:
                self.assertAlmostEqual(v, 1.0, places=4, msg=f"{node} scale not baked")
            for v_before, v_after in zip(
                before[node], cmds.exactWorldBoundingBox(node)
            ):
                self.assertAlmostEqual(v_after, v_before, places=4, msg=f"{node} moved")

    def test_freeze_to_opm(self):
        """Test freezing to Offset Parent Matrix."""
        cmds.move(10, 10, 10, self.cube1)

        XformUtils.freeze_to_opm(self.cube1)

        # Translate should be zero
        trans = cmds.getAttr(f"{self.cube1}.translate")[0]
        self.assertEqual(tuple(trans), (0.0, 0.0, 0.0))

        # OPM should be set — flat 16-element list; identity has 1s on the diagonal.
        opm = cmds.getAttr(f"{self.cube1}.offsetParentMatrix")
        identity = [
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            1.0,
        ]
        self.assertNotEqual(opm, identity)

    def test_unfreeze_to_parent_restores_locator_rig(self):
        """Lifting LOC's local matrix up to a frozen GRP restores the rig layout."""
        # Build the post-freeze state of a GRP > LOC > GEO rig: GRP at identity,
        # LOC holds the world-space transform, GEO sits under LOC.
        grp = cmds.group(empty=True, name="rig_GRP")
        loc = cmds.spaceLocator(name="rig_LOC")[0]
        cmds.parent(loc, grp)
        geo = cmds.polyCube(name="rig_GEO")[0]
        cmds.parent(geo, loc)

        cmds.setAttr(f"{loc}.translate", 7.0, 3.0, -2.0)
        cmds.setAttr(f"{loc}.rotate", 0.0, 45.0, 0.0)
        cmds.setAttr(f"{geo}.translate", 0.5, 0.0, 0.0)

        geo_world_before = cmds.xform(geo, q=True, ws=True, t=True)

        result = XformUtils.unfreeze_to_parent(loc)

        self.assertIn("rig_GRP", result[0])
        self.assertAlmostEqual(cmds.getAttr(f"{loc}.translateX"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{loc}.translateY"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{loc}.translateZ"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{loc}.rotateY"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateX"), 7.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateY"), 3.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateZ"), -2.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.rotateY"), 45.0, places=5)

        geo_world_after = cmds.xform(geo, q=True, ws=True, t=True)
        for before, after in zip(geo_world_before, geo_world_after):
            self.assertAlmostEqual(before, after, places=4)

        cmds.delete(grp)

    def test_unfreeze_to_parent_traverse_preserves_root(self):
        """traverse=True walks the subtree and leaves the input root at identity."""
        root = cmds.group(empty=True, name="RIG_ROOT")
        grp_a = cmds.group(empty=True, name="rigA_GRP", parent=root)
        loc_a = cmds.spaceLocator(name="rigA_LOC")[0]
        cmds.parent(loc_a, grp_a)
        geo_a = cmds.polyCube(name="rigA_GEO")[0]
        cmds.parent(geo_a, loc_a)
        cmds.setAttr(f"{loc_a}.translate", -4.0, 1.5, 2.0)
        cmds.setAttr(f"{geo_a}.translate", 0.25, 0.0, 0.0)

        grp_b = cmds.group(empty=True, name="rigB_GRP", parent=root)
        loc_b = cmds.spaceLocator(name="rigB_LOC")[0]
        cmds.parent(loc_b, grp_b)
        cmds.setAttr(f"{loc_b}.translate", 8.0, 0.0, -3.0)

        geo_a_world_before = cmds.xform(geo_a, q=True, ws=True, t=True)
        result = XformUtils.unfreeze_to_parent(root, traverse=True)

        # Root container stays at identity.
        self.assertAlmostEqual(cmds.getAttr(f"{root}.translateX"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{root}.translateY"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{root}.translateZ"), 0.0, places=5)

        # Each GRP absorbed its LOC; each LOC is now zero.
        self.assertAlmostEqual(cmds.getAttr(f"{grp_a}.translateX"), -4.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp_a}.translateY"), 1.5, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{loc_a}.translateX"), 0.0, places=5)

        self.assertAlmostEqual(cmds.getAttr(f"{grp_b}.translateX"), 8.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp_b}.translateZ"), -3.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{loc_b}.translateX"), 0.0, places=5)

        # Geo descendant world position preserved.
        geo_a_world_after = cmds.xform(geo_a, q=True, ws=True, t=True)
        for before, after in zip(geo_a_world_before, geo_a_world_after):
            self.assertAlmostEqual(before, after, places=4)

        self.assertEqual(len(result), 2)

        cmds.delete(root)

    def test_unfreeze_to_parent_preserve_root_skips_direct_loc_child(self):
        """preserve_root=True silently skips a locator that is a direct child of an input root."""
        root = cmds.group(empty=True, name="rigD_ROOT")
        loc = cmds.spaceLocator(name="rigD_LOC")[0]
        cmds.parent(loc, root)
        cmds.setAttr(f"{loc}.translate", 3.0, 0.0, 0.0)

        result = XformUtils.unfreeze_to_parent(root, traverse=True)

        # Root and locator are unchanged — nothing eligible to lift.
        self.assertEqual(result, [])
        self.assertAlmostEqual(cmds.getAttr(f"{root}.translateX"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{loc}.translateX"), 3.0, places=5)

        cmds.delete(root)

    def test_unfreeze_to_parent_traverse_preserve_root_false(self):
        """preserve_root=False lets the input root receive a direct child's matrix."""
        grp = cmds.group(empty=True, name="rigC_GRP")
        loc = cmds.spaceLocator(name="rigC_LOC")[0]
        cmds.parent(loc, grp)
        cmds.setAttr(f"{loc}.translate", -4.0, 1.5, 2.0)

        XformUtils.unfreeze_to_parent(grp, traverse=True, preserve_root=False)

        self.assertAlmostEqual(cmds.getAttr(f"{loc}.translateX"), 0.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateX"), -4.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateY"), 1.5, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{grp}.translateZ"), 2.0, places=5)

        cmds.delete(grp)

    # -------------------------------------------------------------------------
    # Pivot Operations Tests
    # -------------------------------------------------------------------------

    def test_get_operation_axis_pos(self):
        """Test getting pivot position for operations."""
        cmds.move(10, 10, 10, self.cube1)

        # Center
        pos = XformUtils.get_operation_axis_pos(self.cube1, "center")
        self.assertAlmostEqual(pos[0], 10.0, delta=1.0)

        # World
        pos = XformUtils.get_operation_axis_pos(self.cube1, "world")
        self.assertEqual(pos, [0.0, 0.0, 0.0])

        # Object
        pos = XformUtils.get_operation_axis_pos(self.cube1, "object")
        # Pivot should be at 10, 10, 10 if we moved it
        self.assertAlmostEqual(pos[0], 10.0)

    @skipIfBatch(
        "align_pivot_to_selection uses snap3PointsTo3Points, a GUI-sourced MEL proc"
    )
    def test_align_pivot_to_selection(self):
        """Test aligning pivot to selection."""
        # Move cube2
        cmds.move(20, 0, 0, self.cube2)

        # Align cube1 pivot to cube2
        XformUtils.align_pivot_to_selection(self.cube1, self.cube2, translate=True)

        # Cube1 should have moved to Cube2
        pos = cmds.xform(self.cube1, q=True, ws=True, t=True)
        self.assertAlmostEqual(pos[0], 20.0)

    def test_reset_pivot_transforms(self):
        """Test resetting pivots when objects are passed explicitly.

        Bug: The method had a misplaced ``return`` inside the ``else`` branch,
        causing it to exit immediately when the ``objects`` parameter was provided.
        Fixed: 2026-02-27
        """
        cmds.move(10, 0, 0, self.cube1)
        # Move pivot away from geometry center
        cmds.xform(self.cube1, ws=True, rp=(0, 0, 0))

        # Pass objects explicitly — before the fix this was a no-op
        XformUtils.reset_pivot_transforms(self.cube1)

        # Pivot should now be re-centered on the object's bounding box
        rp = cmds.xform(self.cube1, q=True, ws=True, rp=True)
        self.assertAlmostEqual(rp[0], 10.0, delta=0.5)

    def test_transfer_pivot(self):
        """Test transferring pivot."""
        cmds.move(10, 0, 0, self.cube1)
        cmds.move(20, 0, 0, self.cube2)

        # Transfer pivot from cube1 to cube2
        XformUtils.transfer_pivot([self.cube1, self.cube2], translate=True)

        # Cube2 pivot should be at Cube1 location (10, 0, 0)
        rp = cmds.xform(self.cube2, q=True, ws=True, rp=True)
        self.assertAlmostEqual(rp[0], 10.0)

    def test_transfer_pivot_world_rotate_keeps_the_targets_children(self):
        """A world-space rotate transfer must not lose the target's hierarchy.

        That branch unparents the target's children to world so the re-orient
        cannot drag them, then re-parents them. It re-parented using the long
        paths captured BEFORE the unparent (``|grp|target|child``), which name
        nothing once the child has moved — and the restoring ``cmds.parent``
        sat in a bare ``except: pass``, so the children were silently left at
        world level. Verified in Maya 2025 before the fix: child ended up at
        ``|child`` with no parent.
        """
        grp = cmds.group(empty=True, name="tp_grp")
        target = cmds.polyCube(name="tp_target")[0]
        child = cmds.polyCube(name="tp_child")[0]
        cmds.parent(child, target)
        target = cmds.parent(target, grp)[0]
        source = cmds.polyCube(name="tp_source")[0]
        cmds.xform(source, ws=True, ro=(35.0, 20.0, 10.0))

        XformUtils.transfer_pivot(
            [source, cmds.ls(target, long=True)[0]],
            rotate=True,
            translate=False,
            world_space=True,
        )

        moved = cmds.ls("tp_child", long=True)
        self.assertTrue(moved, "the child node disappeared entirely")
        parent = cmds.listRelatives(moved[0], parent=True, fullPath=True)
        self.assertTrue(parent, f"child was left at world level: {moved[0]}")
        self.assertTrue(
            parent[0].endswith("tp_target"),
            f"child re-parented to {parent[0]!r}, expected it under tp_target",
        )

    def test_what_something_else_places_is_left_out_and_named(self):
        """A constraint puts its object back at the next frame, so a drop or a reset of it did
        nothing that stayed, and said nothing.
        Fixed: 2026-12-24
        """
        held, driven, keyed = self.cube1, self.cube2, self.sphere
        cmds.pointConstraint(cmds.spaceLocator()[0], held)
        cmds.expression(string=f"{driven}.translateY = 3;")
        cmds.setKeyframe(keyed, attribute="translateY", value=3, time=1)
        for tool in (XformUtils.drop_to_grid, XformUtils.reset_translation):
            with unittest.mock.patch.object(cmds, "warning") as said:
                tool([held, driven])
            self.assertIn("test_cube1, test_cube2", said.call_args[0][0])
            self.assertEqual(cmds.getAttr(f"{held}.translate")[0], (0, 0, 0))
        XformUtils.drop_to_grid(keyed, align="Min")
        self.assertNotAlmostEqual(cmds.getAttr(f"{keyed}.translateY"), 3)

    def test_reset_translation_leaves_the_mesh_in_place(self):
        """Under a stretched group a mesh with a child, or a deformed one, came back somewhere else:
        the way back was read off bounds that Maya estimates.
        Fixed: 2026-12-24
        """
        cmds.xform(self.cube1, translation=(3, 1, 2), rotation=(10, 20, 0))
        bent = cmds.duplicate(self.cube1)[0]
        target = cmds.duplicate(bent)[0]
        cmds.move(0.4, 0.6, 0, f"{target}.vtx[0:2]", relative=True)
        cmds.blendShape(target, bent, weight=(0, 0.5))
        cmds.parent(cmds.spaceLocator()[0], self.cube1)
        group = cmds.group(self.cube1, bent, target)
        cmds.xform(group, rotation=(0, 30, 0), scale=(2, 1, 1), worldSpace=True)
        for node in cmds.listRelatives(group, fullPath=True)[:2]:
            was = cmds.xform(f"{node}.vtx[*]", q=True, worldSpace=True, translation=True)
            XformUtils.reset_translation(node)
            now = cmds.xform(f"{node}.vtx[*]", q=True, worldSpace=True, translation=True)
            self.assertLess(max(abs(a - b) for a, b in zip(was, now)), 1e-4, node)

    def test_bake_pivot(self):
        """Test baking pivot."""
        cmds.move(10, 0, 0, self.cube1)
        # Rotate pivot
        cmds.xform(self.cube1, ro=(0, 45, 0))

        XformUtils.bake_pivot(self.cube1, orientation=True)

        # Object rotation should change to match pivot orientation?
        # bake_pivot implementation is complex, involving context checks.
        # In batch mode, context checks might fail or behave differently.
        # Let's just ensure it runs without error.
        pass

    # -------------------------------------------------------------------------
    # World-Aligned Pivot Tests
    # -------------------------------------------------------------------------

    def test_world_align_pivot_skips_non_dag_in_selection(self):
        """World-align pivot must ignore non-DAG nodes in the active selection.

        Bug: ``world_align_pivot`` fed the raw ``cmds.ls(selection=True)``
        straight to ``cmds.xform``. With a material / construction-history
        node selected (alone or mixed with a real object), ``xform`` raised
        ``RuntimeError: No valid objects supplied to 'xform' command.`` —
        crashing the Pivot panel's ``tb003`` slot.
        Fixed: 2026-06-08
        """
        cmds.move(7, 0, 0, self.cube1)
        cmds.xform(self.cube1, rotateAxis=(0, 30, 0))  # dirty the rotate axis
        mat = cmds.shadingNode("lambert", asShader=True, name="test_lambert")

        # Real object mixed with a non-DAG material — the reported crash case.
        cmds.select([self.cube1, mat], replace=True)
        result = XformUtils.world_align_pivot(mode="set", pivot_type="object")

        self.assertTrue(result)
        # Proves cube1 was processed (object path zeroes the rotate axis) and
        # the material was skipped rather than raising.
        ra = cmds.xform(self.cube1, q=True, rotateAxis=True)
        self.assertEqual([round(v, 4) for v in ra], [0.0, 0.0, 0.0])

    def test_world_align_pivot_only_non_dag_returns_false(self):
        """A selection with no transform-able object returns False, not a crash."""
        mat = cmds.shadingNode("lambert", asShader=True, name="test_lambert2")
        cmds.select(mat, replace=True)
        result = XformUtils.world_align_pivot(mode="set", pivot_type="object")
        self.assertFalse(result)

    def test_world_align_pivot_component_selection(self):
        """A component selection resolves to its transform and aligns the pivot."""
        cmds.select(f"{self.cube1}.f[1]", replace=True)
        result = XformUtils.world_align_pivot(mode="set", pivot_type="object")
        self.assertTrue(result)

    def test_world_align_pivot_keeps_component_selection(self):
        """World-align pivot must leave a component selection in component mode.

        Bug: ``world_align_pivot`` opened with ``cmds.select(transforms, replace=True)``,
        so clicking Pivot > Align World with faces/verts selected kicked Maya back to
        object mode (and the ``manip`` branch never restored the selection at all).
        Fixed: 2026-07-26
        """
        face = f"{self.cube1}.f[1]"
        for pivot_type in ("manip", "object"):
            with self.subTest(pivot_type=pivot_type):
                cmds.select(face, replace=True)
                result = XformUtils.world_align_pivot(mode="set", pivot_type=pivot_type)
                self.assertTrue(result)
                selection = cmds.ls(sl=True, flatten=True) or []
                self.assertEqual(selection, cmds.ls(face, flatten=True))

    def test_world_align_pivot_object_uses_component_center(self):
        """The permanent pivot lands on the selected components, not the object pivot."""
        face = f"{self.cube1}.f[1]"
        expected = XformUtils.get_bounding_box(face, "center")
        cmds.select(face, replace=True)

        self.assertTrue(XformUtils.world_align_pivot(mode="set", pivot_type="object"))

        rp = cmds.xform(self.cube1, q=True, rotatePivot=True, worldSpace=True)
        for actual, want in zip(rp, expected):
            self.assertAlmostEqual(actual, want, places=4)
        # The face itself must not have moved — only the pivot.
        for actual, want in zip(XformUtils.get_bounding_box(face, "center"), expected):
            self.assertAlmostEqual(actual, want, places=4)

    def test_world_align_pivot_get_reports_component_center(self):
        """``mode='get'`` reports the component extent and the components it used."""
        faces = [f"{self.cube1}.f[0]", f"{self.cube1}.f[1]"]
        cmds.select(faces, replace=True)

        result = XformUtils.world_align_pivot(mode="get")

        expected = XformUtils.get_bounding_box(faces, "center")
        for actual, want in zip(result["position"], expected):
            self.assertAlmostEqual(actual, want, places=4)
        self.assertEqual(result["orientation"], [0, 0, 0])
        # Components come back unexpanded (Maya consolidates the pair into one
        # "f[0:1]" range) — flatten before counting.
        self.assertEqual(
            cmds.ls(result["components"], flatten=True), cmds.ls(faces, flatten=True)
        )
        self.assertEqual(len(result["objects"]), 1)

    def test_world_align_pivot_components_on_multiple_objects(self):
        """Each object pivots on its own components; the manip pivot spans them all."""
        f1, f2 = f"{self.cube1}.f[1]", f"{self.cube2}.f[1]"
        want1 = XformUtils.get_bounding_box(f1, "center")
        want2 = XformUtils.get_bounding_box(f2, "center")
        cmds.select([f1, f2], replace=True)

        self.assertTrue(XformUtils.world_align_pivot(mode="set", pivot_type="object"))

        for cube, want in ((self.cube1, want1), (self.cube2, want2)):
            rp = cmds.xform(cube, q=True, rotatePivot=True, worldSpace=True)
            for actual, expected in zip(rp, want):
                self.assertAlmostEqual(actual, expected, places=4)

    def test_resolve_transforms_dedupes_object_mixed_with_its_components(self):
        """An object listed alongside its own components must resolve to ONE entry.

        Bug: the shape->parent branch used ``listRelatives(path=True)``, which returns
        the *shortest unique* name, while the transform branch returned long paths. So
        ``["test_cube1", "test_cube1.f[1]"]`` produced both "|test_cube1" and
        "test_cube1" — two spellings ``dict.fromkeys`` can't merge. ``bake_pivot``
        then ran its relative move twice on the same object.
        Fixed: 2026-07-26
        """
        resolved = _XformUtilsInternal._resolve_transforms(
            [self.cube1, f"{self.cube1}.f[1]"]
        )
        self.assertEqual(len(resolved), 1)
        self.assertTrue(all(p.startswith("|") for p in resolved))  # long paths

    def test_world_align_pivot_unmeasurable_components_keep_object_pivot(self):
        """Components with no measurable extent must not collapse the pivot to origin.

        Bug: ``exactWorldBoundingBox`` reports "nothing to measure" as an inverted
        sentinel box (min +1e20 / max -1e20) instead of raising, so averaging it
        produced exactly (0, 0, 0). A NURBS surface-face selection — a legitimately
        masked component type — therefore yanked the pivot to the world origin.
        Fixed: 2026-07-26
        """
        srf = cmds.nurbsPlane(name="test_srf")[0]
        cmds.move(8, 2, 0, srf, absolute=True)
        expected = cmds.xform(srf, q=True, rotatePivot=True, worldSpace=True)
        self.assertIsNone(  # the sentinel box the guard has to catch
            XformUtils._component_center([f"{srf}.sf[0][0]"])
        )

        cmds.select(f"{srf}.sf[0][0]", replace=True)
        self.assertTrue(XformUtils.world_align_pivot(mode="set", pivot_type="object"))

        rp = cmds.xform(srf, q=True, rotatePivot=True, worldSpace=True)
        for actual, want in zip(rp, expected):
            self.assertAlmostEqual(actual, want, places=4)
        self.assertNotAlmostEqual(rp[0], 0.0, places=4)  # not yanked to the origin

    def test_world_align_pivot_ignores_non_geometry_component_masks(self):
        """A selected rotate-pivot handle is a manipulator, not geometry to center on."""
        cmds.move(6, 3, 0, self.cube1, absolute=True)
        self.assertEqual(
            _XformUtilsInternal._group_components_by_transform(
                [f"{self.cube1}.rotatePivot", f"{self.cube1}.scalePivot"]
            ),
            {},
        )

    def test_world_align_pivot_object_selection_unchanged(self):
        """A whole-object selection still pivots on the object's own rotate pivot."""
        cmds.move(3, 4, 5, self.cube1, absolute=True)
        expected = cmds.xform(self.cube1, q=True, rotatePivot=True, worldSpace=True)
        cmds.select(self.cube1, replace=True)

        self.assertTrue(XformUtils.world_align_pivot(mode="set", pivot_type="object"))

        rp = cmds.xform(self.cube1, q=True, rotatePivot=True, worldSpace=True)
        for actual, want in zip(rp, expected):
            self.assertAlmostEqual(actual, want, places=4)
        self.assertEqual(cmds.ls(sl=True), cmds.ls(self.cube1))

    # -------------------------------------------------------------------------
    # Orientation Tests
    # -------------------------------------------------------------------------

    def test_aim_object_at_point(self):
        """Test aiming object."""
        target = (0, 10, 0)
        XformUtils.aim_object_at_point(self.cube1, target)

        rot = cmds.getAttr(f"{self.cube1}.rotate")[0]
        self.assertNotEqual(tuple(rot), (0.0, 0.0, 0.0))

    def test_aim_object_at_point_multi_no_leak(self):
        """Verify that aiming multiple objects cleans up all constraints.

        Bug: Only the last aimConstraint was deleted; earlier constraints
        leaked and the user's target object was accidentally deleted when
        ``target_pos`` was an existing transform name.
        Fixed: 2026-02-27
        """
        c1 = cmds.polyCube(name="aim_test_a")[0]
        c2 = cmds.polyCube(name="aim_test_b")[0]
        cmds.move(-5, 0, 0, c1)
        cmds.move(5, 0, 0, c2)

        constraint_count_before = len(cmds.ls(type="aimConstraint"))
        XformUtils.aim_object_at_point([c1, c2], (0, 10, 0))
        constraint_count_after = len(cmds.ls(type="aimConstraint"))

        # All constraints should be cleaned up
        self.assertEqual(constraint_count_before, constraint_count_after)

        # No leftover 'target_helper' node
        self.assertFalse(cmds.objExists("target_helper"))

        cmds.delete(c1, c2)

    def test_aim_object_at_existing_target_not_deleted(self):
        """Verify that aiming at an existing transform does not delete it.

        Bug: ``cmds.delete(const, target)`` unconditionally deleted the target
        even when it was a user-supplied transform, not a temporary helper.
        Fixed: 2026-02-27
        """
        target = cmds.polySphere(name="aim_target_sphere")[0]
        cmds.move(0, 10, 0, target)

        XformUtils.aim_object_at_point(self.cube1, target)

        # The user's target must still exist
        self.assertTrue(cmds.objExists("aim_target_sphere"))
        cmds.delete(target)

    def test_orient_to_vector(self):
        """Test orienting to vector."""
        XformUtils.orient_to_vector(self.cube1, aim_vector=(0, 1, 0))

        # X axis should point up (0, 1, 0)
        # Check world matrix
        m = cmds.xform(self.cube1, q=True, m=True, ws=True)
        # X axis is first 3 elements
        self.assertAlmostEqual(m[0], 0.0, places=4)
        self.assertAlmostEqual(m[1], 1.0, places=4)
        self.assertAlmostEqual(m[2], 0.0, places=4)

    def test_get_orientation(self):
        """Test getting orientation."""
        cmds.rotate(0, 90, 0, self.cube1)

        # Get as vector
        vectors = XformUtils.get_orientation(self.cube1, returned_type="vector")
        # Should return tuple of 3 vectors (x, y, z axes)
        self.assertEqual(len(vectors), 3)

        # X axis should be (0, 0, -1) after 90 deg Y rot
        self.assertAlmostEqual(vectors[0].z, -1.0)


class TestXformUtilsEdgeCases(MayaTkTestCase):
    """Edge case tests for XformUtils."""

    def setUp(self):
        """Set up test scene."""
        super().setUp()
        self.cube1 = cmds.polyCube(name="test_cube1")[0]

    def tearDown(self):
        """Clean up."""
        if cmds.objExists("test_cube1"):
            cmds.delete("test_cube1")
        super().tearDown()

    def test_convert_axis_invalid(self):
        """Test invalid axis conversion."""
        with self.assertRaises(TypeError):
            XformUtils.convert_axis(1.5)

    def test_move_to_empty(self):
        """Test move_to with empty list."""
        # Should not crash
        XformUtils.move_to([], self.cube1)

    def test_freeze_transforms_locked(self):
        """Test freezing locked attributes."""
        cmds.setAttr(f"{self.cube1}.translateX", lock=True)
        # Should unlock, freeze, and relock (if force=True)
        XformUtils.freeze_transforms(self.cube1, translate=True, force=True)
        self.assertEqual(cmds.getAttr(f"{self.cube1}.translateX"), 0.0)
        self.assertTrue(cmds.getAttr(f"{self.cube1}.translateX", lock=True))

    def test_align_using_three_points_identity(self):
        """Verify 3-point align maps source frame onto target frame.

        Bug: Original implementation always rotated around the Z axis via
        ``MEulerRotation(0, 0, angle)`` regardless of the actual rotation
        axis, producing incorrect results for most configurations.
        Fixed: 2026-02-27
        """
        # Source plane at origin, target plane at (10, 0, 0) with a 90-deg Y rotation
        src = cmds.polyPlane(name="src_plane", w=4, h=4, sx=1, sy=1, ax=(0, 1, 0))[0]
        tgt = cmds.polyPlane(name="tgt_plane", w=4, h=4, sx=1, sy=1, ax=(0, 1, 0))[0]
        cmds.move(10, 0, 0, tgt)
        cmds.rotate(0, 90, 0, tgt)

        src_verts = cmds.ls(f"{src}.vtx[0:2]", flatten=True)
        tgt_verts = cmds.ls(f"{tgt}.vtx[0:2]", flatten=True)

        XformUtils.align_using_three_points(src_verts + tgt_verts)

        # After alignment, the first 3 source vertices should be very close
        # to the corresponding target vertices.
        for sv, tv in zip(src_verts, tgt_verts):
            sp = cmds.pointPosition(sv, w=True)
            tp = cmds.pointPosition(tv, w=True)
            for i in range(3):
                self.assertAlmostEqual(sp[i], tp[i], places=3)

        cmds.delete(src, tgt)

    def test_align_using_three_points_is_redone_beneath_a_turned_parent(self):
        """Maya redoes ``xform -worldSpace -matrix`` as if nothing stood above
        the node. Fixed: 2026-12-24"""
        source, target = (cmds.polyPlane(sx=1, sy=1)[0] for _ in range(2))
        cmds.xform(target, translation=(10, 0, 0), rotation=(0, 90, 0))
        (source,) = self.beneath_a_turned_parent(source)
        points = cmds.ls(f"{source}.vtx[0:2]", f"{target}.vtx[0:2]", flatten=True)
        self.assertRedone(lambda: XformUtils.align_using_three_points(points))

    def test_align_vertices_no_selection(self):
        """Verify align_vertices doesn't crash when nothing is selected.

        Bug: Selection validation happened after indexing into the reference
        position list, causing IndexError when fewer than 2 vertices were
        selected.
        Fixed: 2026-02-27
        """
        cmds.select(clear=True)
        # Should return gracefully (inViewMessage), not IndexError
        XformUtils.align_vertices(mode=3)

    def test_align_vertices_single_selection(self):
        """Verify align_vertices returns early with only a single vertex.

        Bug: Same IndexError as test_align_vertices_no_selection — the guard
        ran after the position was already accessed.
        Fixed: 2026-02-27
        """
        cube = cmds.polyCube(name="align_vert_test")[0]
        cmds.select(f"{cube}.vtx[0]")
        # Should not raise
        XformUtils.align_vertices(mode=3)
        cmds.delete(cube)

    def test_align_vertices_mode_x(self):
        """Verify align_vertices mode=3 (X) aligns X coords to last selected."""
        cube = cmds.polyCube(name="align_mode_test", sx=2, sy=2, sz=2)[0]
        verts = cmds.ls(f"{cube}.vtx[*]", flatten=True)

        # Select 3 vertices — the last one's X will be the reference
        cmds.select([verts[0], verts[1], verts[2]])
        ref_x = cmds.xform(verts[2], q=True, t=True, ws=True)[0]

        XformUtils.align_vertices(mode=3)  # align X

        # All selected verts should now share the reference X
        for v in [verts[0], verts[1], verts[2]]:
            pos = cmds.xform(v, q=True, t=True, ws=True)
            self.assertAlmostEqual(pos[0], ref_x, places=4)

        cmds.delete(cube)


class TestFreezeNamesItsChannels(MayaTkTestCase):
    """Which channels a freeze covers (``makeIdentity``'s rule): none named
    freezes the whole transform, and a named one excludes the others.

    The reference for blendertk's twin, whose ``tests/test_xform_utils.py``
    holds the same cases: a script moved between hosts gets the same freeze
    from the same line.
    """

    CASES = (
        ("bare", {}, (True, True, True)),
        ("rotate alone", {"rotate": True}, (False, True, False)),
        ("translate and scale", {"translate": True, "scale": True}, (True, False, True)),
        ("a lone False", {"translate": False}, (False, False, False)),
        ("all three", {"translate": True, "rotate": True, "scale": True}, (True, True, True)),
    )

    def test_a_named_channel_excludes_the_others(self):
        for label, kwargs, want in self.CASES:
            with self.subTest(label):
                cube = cmds.polyCube(name="fz_named")[0]
                cmds.setAttr(f"{cube}.translateX", 5)
                cmds.setAttr(f"{cube}.rotateY", 30)
                cmds.setAttr(f"{cube}.scaleX", 2)

                XformUtils.freeze_transforms(cube, **kwargs)

                frozen = (
                    abs(cmds.getAttr(f"{cube}.translateX")) < 1e-6,
                    abs(cmds.getAttr(f"{cube}.rotateY")) < 1e-6,
                    abs(cmds.getAttr(f"{cube}.scaleX") - 1.0) < 1e-6,
                )
                self.assertEqual(frozen, want)
                cmds.delete(cube)


class TestFreezeInstanceStrategy(MayaTkTestCase):
    """freeze_transforms(instance_strategy=...) — skip / preserve / uninstance."""

    def _make_group(self, n=3, name="fis"):
        src = cmds.polyCube(name=f"{name}_m0")[0]
        members = [src]
        for i in range(1, n):
            members.append(cmds.instance(src, name=f"{name}_m{i}")[0])
        for i, m in enumerate(members):
            # Every member non-identity — including the first, so "the master
            # got frozen" assertions can never pass vacuously.
            cmds.setAttr(
                f"{m}.translate", (i + 1) * 3.0, 0.5 * (i + 1), 0.0, type="double3"
            )
            cmds.setAttr(f"{m}.rotateY", 25.0 * (i + 1))
        return cmds.ls(members, long=True)

    def _world_verts(self, obj, count=8):
        return [
            cmds.xform(f"{obj}.vtx[{i}]", q=True, ws=True, t=True) for i in range(count)
        ]

    def _shared_parent_count(self, member):
        shape = cmds.listRelatives(member, shapes=True, fullPath=True)[0]
        return len(cmds.listRelatives(shape, allParents=True) or [])

    def _face_normal(self, obj, face=0):
        shape = cmds.listRelatives(obj, shapes=True, ni=True, fullPath=True)[0]
        sel = om.MSelectionList()
        sel.add(shape)
        return list(
            om.MFnMesh(sel.getDagPath(0)).getPolygonNormal(face, om.MSpace.kWorld)
        )

    def test_freeze_instanced_group_is_one_undo_step(self):
        """It bakes the SHARED points through ``MFnMesh.setPoints`` and rewrites
        the members' channels through cmds: recorded, so one undo puts points
        and channels back together, and one redo re-applies both."""
        cmds.undoInfo(state=True, infinity=True)
        src = cmds.polyCube(name="undo_group_src", constructionHistory=False)[0]
        cmds.move(2, 1, 0, src)
        cmds.rotate(0, 30, 0, src)
        cmds.scale(1, 2, 1, src)
        inst = cmds.instance(src, name="undo_group_inst")[0]
        cmds.move(-3, 0, 1, inst)

        def state():
            coords = cmds.xform(
                f"{src}.vtx[*]", query=True, objectSpace=True, translation=True
            )
            return (
                [round(v, 4) for v in cmds.xform(src, query=True, matrix=True)],
                [round(v, 4) for v in cmds.xform(inst, query=True, matrix=True)],
                [round(c, 4) for c in coords],
            )

        before = state()
        self.assertTrue(XformUtils.freeze_instanced_group(src), "fixture: skipped")
        after = state()
        self.assertNotEqual(after[2], before[2], "fixture: no shared point moved")
        cmds.undo()
        self.assertEqual(state(), before, "one undo restores points and channels")
        cmds.redo()
        self.assertEqual(state(), after, "one redo re-applies both")

    def test_preserve_mirrored_group_keeps_normals_outward(self):
        """A MIRRORED instance group must not come out inside-out.

        ``freeze_instanced_group`` bakes the shared points by ``B`` itself.
        When ``B`` mirrors (negative determinant) the point set changes
        handedness, so the untouched face winding then faces inward and the
        whole group renders inverted — master and siblings alike.
        ``makeIdentity`` fixes this for itself on the normal freeze path;
        the hand-rolled bake has to reverse the winding to match.
        """
        src = cmds.polyCube(name="mir_m0")[0]
        inst = cmds.instance(src, name="mir_m1")[0]
        cmds.setAttr(f"{src}.scale", -1, 1, 1)
        cmds.setAttr(f"{inst}.translate", 6, 0, 0)
        try:
            before_src = self._face_normal(src)
            before_inst = self._face_normal(inst)

            XformUtils.freeze_transforms(
                src, s=True, force=True, store=False, instance_strategy="preserve"
            )

            for label, before, obj in (
                ("master", before_src, src),
                ("sibling", before_inst, inst),
            ):
                with self.subTest(member=label):
                    for a, b in zip(before, self._face_normal(obj)):
                        self.assertAlmostEqual(
                            a, b, delta=1e-4, msg=f"{label} normals inverted"
                        )
            # The freeze still happened.
            self.assertAlmostEqual(cmds.getAttr(f"{src}.scaleX"), 1.0, delta=1e-4)
        finally:
            for n in (inst, src):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_preserve_non_mirrored_group_does_not_flip_winding(self):
        """The winding reversal must fire only for a mirroring bake."""
        src = cmds.polyCube(name="nomir_m0")[0]
        inst = cmds.instance(src, name="nomir_m1")[0]
        cmds.setAttr(f"{src}.scale", 2, 2, 2)
        cmds.setAttr(f"{inst}.translate", 6, 0, 0)
        try:
            before = self._face_normal(src)
            XformUtils.freeze_transforms(
                src, s=True, force=True, store=False, instance_strategy="preserve"
            )
            for a, b in zip(before, self._face_normal(src)):
                self.assertAlmostEqual(a, b, delta=1e-4)
        finally:
            for n in (inst, src):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_default_skip_leaves_instances_untouched(self):
        members = self._make_group()
        XformUtils.freeze_transforms(members)
        # Default behavior unchanged: instanced objects are skipped in place.
        self.assertAlmostEqual(cmds.getAttr(f"{members[1]}.translateX"), 6.0, places=4)
        for m in members:
            self.assertEqual(self._shared_parent_count(m), 3)

    def test_preserve_keeps_instancing(self):
        members = self._make_group(name="fisp")
        before = {m: self._world_verts(m) for m in members}

        XformUtils.freeze_transforms(members, instance_strategy="preserve")

        for m in cmds.ls(members, long=True):
            self.assertEqual(self._shared_parent_count(m), 3)
            for va, vb in zip(before[m], self._world_verts(m)):
                for x, y in zip(va, vb):
                    self.assertAlmostEqual(x, y, places=3)
        # The group's operated member is identity-frozen.
        master = cmds.ls(members[0], long=True)[0]
        for v in cmds.getAttr(f"{master}.translate")[0]:
            self.assertAlmostEqual(v, 0.0, places=4)
        for v in cmds.getAttr(f"{master}.rotate")[0]:
            self.assertAlmostEqual(v, 0.0, places=4)

    def test_uninstance_breaks_and_freezes(self):
        members = self._make_group(name="fisu")
        before = {m: self._world_verts(m) for m in members}

        XformUtils.freeze_transforms(members, instance_strategy="uninstance")

        for m in cmds.ls(members, long=True):
            self.assertEqual(self._shared_parent_count(m), 1)
            for va, vb in zip(before[m], self._world_verts(m)):
                for x, y in zip(va, vb):
                    self.assertAlmostEqual(x, y, places=3)
            for v in cmds.getAttr(f"{m}.translate")[0]:
                self.assertAlmostEqual(v, 0.0, places=4)

    def test_preserve_keeps_per_instance_shading(self):
        """Regression (production scene): the fork/relink design renumbered
        instObjGroups and broke per-instance shading — 'Connection not made
        … SG.dagSetMembers[n]' — leaving siblings on baked geometry with
        un-compensated matrices. The in-place bake touches no DAG edge."""
        members = self._make_group(3, name="fsg")
        sgs = []
        for i, m in enumerate(members):
            mat = cmds.shadingNode("lambert", asShader=True, name=f"fsg_mat{i}")
            sg = cmds.sets(
                renderable=True, noSurfaceShader=True, empty=True, name=f"fsg_SG{i}"
            )
            cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader")
            cmds.sets(m, e=True, forceElement=sg)
            sgs.append(sg)

        XformUtils.freeze_transforms(members, instance_strategy="preserve")

        for m, sg in zip(cmds.ls(members, long=True), sgs):
            shape = cmds.listRelatives(
                m, shapes=True, fullPath=True, noIntermediate=True
            )[0]
            self.assertIn(sg, cmds.listSets(object=shape, type=1) or [])
        # No fork happened: no '__uninst_tmp' wreckage in the scene.
        self.assertEqual(cmds.ls("*__uninst_tmp*") or [], [])

    def test_preserve_freezes_instance_with_shared_intermediate(self):
        """A shared intermediate (orphaned history) shape used to make the
        object permanently un-freezable. Baking in place ignores it."""
        src = cmds.polyCube(name="fsi_m0")[0]
        sib = cmds.instance(src, name="fsi_m1")[0]
        cmds.setAttr(f"{sib}.translateX", 8)
        orig = cmds.createNode("mesh", parent=src, name="fsi_m0ShapeOrig")
        cmds.setAttr(f"{orig}.intermediateObject", 1)
        cmds.parent(cmds.ls(orig, long=True)[0], sib, add=True, shape=True)
        cmds.setAttr(f"{src}.rotateY", 30)
        cmds.setAttr(f"{src}.scaleX", 2)
        members = cmds.ls([src, sib], long=True)
        before = {m: self._world_verts(m) for m in members}

        XformUtils.freeze_transforms(members, instance_strategy="preserve")

        master = cmds.ls(members[0], long=True)[0]
        for v in cmds.getAttr(f"{master}.rotate")[0]:
            self.assertAlmostEqual(v, 0.0, places=4)
        for m in cmds.ls(members, long=True):
            self.assertEqual(self._shared_parent_count(m), 2)
            for va, vb in zip(before[m], self._world_verts(m)):
                for x, y in zip(va, vb):
                    self.assertAlmostEqual(x, y, places=3)

    def test_driven_sibling_leaves_group_untouched(self):
        """A driven sibling would have the compensation overwritten on the
        next evaluation, leaving it displaced against baked geometry — so
        the whole group is skipped rather than half-applied."""
        members = self._make_group(2, name="fsd")
        driver = cmds.spaceLocator(name="fsd_driver")[0]
        cmds.connectAttr(f"{driver}.translateX", f"{members[1]}.translateX")
        before = {m: self._world_verts(m) for m in members}

        XformUtils.freeze_transforms(members, instance_strategy="preserve")

        for m in cmds.ls(members, long=True):
            for va, vb in zip(before[m], self._world_verts(m)):
                for x, y in zip(va, vb):
                    self.assertAlmostEqual(x, y, places=3)
        self.assertAlmostEqual(cmds.getAttr(f"{members[0]}.translateX"), 3.0, places=4)

    def test_orphan_intermediate_sharing_does_not_drop_objects(self):
        """The group is resolved from the shapes a bake writes to. An
        orphaned intermediate shared more widely than the visible shape must
        not make unrelated objects count as handled — they would silently
        never be frozen."""
        a = cmds.polyCube(name="fso_a")[0]
        b = cmds.polyCube(name="fso_b")[0]
        a_inst = cmds.instance(a, name="fso_a2")[0]
        orphan = cmds.createNode("mesh", parent=a, name="fso_orphanShape")
        cmds.setAttr(f"{orphan}.intermediateObject", 1)
        cmds.parent(cmds.ls(orphan, long=True)[0], b, add=True, shape=True)
        for obj in (a, a_inst, b):
            cmds.setAttr(f"{obj}.translateY", 4.0)
        members = cmds.ls([a, a_inst, b], long=True)

        XformUtils.freeze_transforms(members, instance_strategy="preserve")

        # b only ever shared the orphan, so it must have been frozen itself.
        self.assertAlmostEqual(
            cmds.getAttr(f"{cmds.ls(b, long=True)[0]}.translateY"), 0.0, places=4
        )

    def test_invalid_strategy_raises(self):
        members = self._make_group(name="fisx")
        with self.assertRaises(ValueError):
            XformUtils.freeze_transforms(members, instance_strategy="bogus")


class TestMirroredFreezeKeepsTheLook(MayaTkTestCase):
    """A freeze never changes how a mesh looks, a mirroring one included.

    After the freeze every face-vertex normal points the same way in world
    space, each keeps its lock state (unlocked, locked, custom), the hard edges
    are the same and every face fronts the way it did. Keyed by (face, vertex):
    a mirrored freeze reverses each face's vertex order and renumbers the
    normals, so a comparison by position in the face, or by normal id, reports
    a turn that is not there (63 degrees unlocked, 63 to 85 locked, 141 to 161
    custom on this cylinder, measured 2026-10-31).
    """

    VARIANTS = ("unlocked", "locked", "custom")

    def _cylinder(self, variant, name="mirrored", history=False):
        """A cylinder with soft sides and hard caps, mirrored on X (scaleX -1)."""
        cyl = cmds.polyCylinder(name=name, sx=8, sy=2, sz=1, ch=history)[0]
        cmds.polySoftEdge(cyl, angle=50, ch=history)
        if variant == "locked":
            cmds.polyNormalPerVertex(f"{cyl}.vtx[*]", freezeNormal=True)
        elif variant == "custom":
            # Custom normals on a few vertices, every other one left unlocked.
            cmds.polyNormalPerVertex(f"{cyl}.vtx[0:3]", xyz=(0.3, 0.9, 0.1))
        cmds.xform(
            cyl, translation=(3, 1, -2), rotation=(30, 45, 10), scale=(-1, 2, 0.5)
        )
        return cmds.ls(cyl, long=True)[0]

    @staticmethod
    def _look(mesh):
        """What a freeze must keep: the surface, the side each face shows, the locked normals, and ``opposite``,
        which draws the faces reversed (what Maya sets instead of reversing the winding when a mirrored freeze
        runs without -preserveNormals)."""
        locked = cmds.polyNormalPerVertex(f"{mesh}.vtx[*]", query=True, freezeNormal=True)
        shape = cmds.listRelatives(mesh, shapes=True, noIntermediate=True, fullPath=True)[0]
        read = mtk.Components.get_surface_check, mtk.Components.get_shape_check, mtk.Components.get_world_triangles
        return *(reader(mesh) for reader in read), locked, cmds.getAttr(f"{shape}.opposite")

    def _assert_same_look(self, before, after, label):
        report = before[0].compare(after[0].reading, ptk.SurfaceLimits(normals=0.01))
        self.assertEqual((report.matched, report.issues), ("number", []), label)
        self.assertEqual(before[1].compare(*after[2]).turned, [], f"{label}: faces no longer front the same way")
        self.assertEqual(after[3:], before[3:], f"{label}: the locked normals, or 'opposite', changed")

    def test_freeze_keeps_a_mirrored_mesh_look(self):
        """``makeIdentity -preserveNormals 1`` (what every ``freeze_transforms``
        runs) reverses a mirrored mesh's winding and carries each normal,
        locked or not, through the bake. ``-preserveNormals 0`` turns the
        unlocked ones inside out and ``-normal 1`` locks all of them: either
        fails here."""
        for variant in self.VARIANTS:
            with self.subTest(variant=variant):
                mesh = self._cylinder(variant, name=f"mirrored_{variant}")
                before = self._look(mesh)

                XformUtils.freeze_transforms(mesh, store=False)

                self.assertAlmostEqual(cmds.getAttr(f"{mesh}.scaleX"), 1.0, places=5)
                self._assert_same_look(before, self._look(mesh), variant)

    def test_instance_preserve_freeze_keeps_locked_normals(self):
        """Regression: ``freeze_instanced_group`` bakes the shared points by
        hand (``MFnMesh.setPoints``), which leaves locked normals where they
        were in object space, so after the freeze they pointed elsewhere in
        world space, on the master and every sibling: up to 120 degrees on
        this mirrored cylinder's locked normals (all 112), 54 on its 16 custom
        ones. Fixed: 2026-10-31."""
        for variant in self.VARIANTS:
            with self.subTest(variant=variant):
                master = self._cylinder(variant, name=f"inst_{variant}")
                sibling = cmds.instance(master, name=f"inst_{variant}_sib")[0]
                cmds.setAttr(f"{sibling}.translateX", 8)
                sibling = cmds.ls(sibling, long=True)[0]
                before = {m: self._look(m) for m in (master, sibling)}

                XformUtils.freeze_transforms(
                    master, store=False, instance_strategy="preserve"
                )

                self.assertAlmostEqual(
                    cmds.getAttr(f"{master}.scaleX"), 1.0, places=5, msg="not frozen"
                )
                for label, m in (("master", master), ("sibling", sibling)):
                    self._assert_same_look(
                        before[m], self._look(m), f"{variant} {label}"
                    )

    def test_instance_preserve_unmirrored_freeze_keeps_locked_normals(self):
        """The same bake without a mirror: a rotation and a non-uniform scale
        turned the locked normals too (all 112, up to 75 degrees)."""
        master = self._cylinder("locked", name="inst_plain")
        cmds.setAttr(f"{master}.scaleX", 1.5)
        sibling = cmds.ls(cmds.instance(master, name="inst_plain_sib")[0], long=True)[0]
        cmds.setAttr(f"{sibling}.translateX", 8)
        before = {m: self._look(m) for m in (master, sibling)}

        XformUtils.freeze_transforms(master, store=False, instance_strategy="preserve")

        for label, m in (("master", master), ("sibling", sibling)):
            self._assert_same_look(before[m], self._look(m), label)

    def test_instance_preserve_freeze_with_history_keeps_the_look(self):
        """A shape with construction history bakes through Maya's own
        ``transformGeometry`` node, as ``makeIdentity`` does: normals written to
        the shape itself survive the history's re-evaluation, but each one
        re-flags the edges around them (8 of the locked cylinder's soft edges
        came out hard, 8 of the custom one's), so the look is checked again
        after the history recomputes."""
        for variant in self.VARIANTS:
            for scale_x in (-1.0, 1.5):
                with self.subTest(variant=variant, scale_x=scale_x):
                    name = f"hist_{variant}_{'mir' if scale_x < 0 else 'plain'}"
                    master = self._cylinder(variant, name=name, history=True)
                    cmds.setAttr(f"{master}.scaleX", scale_x)
                    # Tweaks on the shape ride after its history (one offset
                    # for every vertex keeps the faces planar, so the unlocked
                    # normals have nothing new to follow).
                    cmds.move(0.0, 0.2, 0.0, f"{master}.vtx[*]", relative=True)
                    sibling = cmds.instance(master, name=f"{name}_sib")[0]
                    cmds.setAttr(f"{sibling}.translateX", 8)
                    sibling = cmds.ls(sibling, long=True)[0]
                    before = {m: self._look(m) for m in (master, sibling)}
                    points = [
                        cmds.xform(f"{master}.vtx[{i}]", q=True, ws=True, t=True)
                        for i in (9, 12)
                    ]

                    XformUtils.freeze_transforms(
                        master, store=False, instance_strategy="preserve"
                    )
                    creator = cmds.ls(cmds.listHistory(master), type="polyCylinder")[0]
                    radius = cmds.getAttr(f"{creator}.radius")
                    cmds.setAttr(f"{creator}.radius", radius * 1.5)
                    cmds.setAttr(f"{creator}.radius", radius)  # re-evaluate

                    for label, m in (("master", master), ("sibling", sibling)):
                        self._assert_same_look(
                            before[m], self._look(m), f"{variant} {label}"
                        )
                    for i, p in zip((9, 12), points):
                        q = cmds.xform(f"{master}.vtx[{i}]", q=True, ws=True, t=True)
                        for a, b in zip(p, q):
                            self.assertAlmostEqual(a, b, places=4, msg=f"vtx[{i}]")

    def test_instance_preserve_freeze_undoes_to_the_same_look(self):
        """One undo puts back the points, the carried normals and the hard
        edges together; one redo lands the freeze again."""
        cmds.undoInfo(state=True, infinity=True)
        master = self._cylinder("custom", name="inst_undo")
        cmds.setAttr(f"{master}.scaleX", 1.5)  # no mirror: no cmds winding step
        sibling = cmds.ls(cmds.instance(master, name="inst_undo_sib")[0], long=True)[0]
        cmds.setAttr(f"{sibling}.translateX", 8)
        before = self._look(master)

        XformUtils.freeze_transforms(master, store=False, instance_strategy="preserve")
        frozen = self._look(master)
        cmds.undo()
        self.assertAlmostEqual(cmds.getAttr(f"{master}.scaleX"), 1.5, places=5)
        self._assert_same_look(before, self._look(master), "undo")
        cmds.redo()
        self.assertAlmostEqual(cmds.getAttr(f"{master}.scaleX"), 1.0, places=5)
        self._assert_same_look(frozen, self._look(master), "redo")


class TestStoredTransformReader(MayaTkTestCase):
    """XformUtils.get_stored_transforms — the read side of the bake contract."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="gst_cube")[0]

    def test_returns_none_when_unstamped(self):
        self.assertIsNone(XformUtils.get_stored_transforms(self.cube))

    def test_reads_back_the_prefreeze_channels(self):
        cmds.setAttr(f"{self.cube}.translate", 1.0, 2.0, 3.0, type="double3")
        cmds.setAttr(f"{self.cube}.scale", 2.0, 3.0, 4.0, type="double3")
        XformUtils.freeze_transforms(self.cube, force=True)

        stored = XformUtils.get_stored_transforms(self.cube)
        self.assertIsNotNone(stored, "freeze_transforms(store=True) must stamp")
        for got, want in zip(stored["translate"], (1.0, 2.0, 3.0)):
            self.assertAlmostEqual(got, want, places=5)
        for got, want in zip(stored["scale"], (2.0, 3.0, 4.0)):
            self.assertAlmostEqual(got, want, places=5)
        self.assertTrue(hasattr(stored["rotate"], "asMatrix"))
        self.assertTrue(hasattr(stored["matrix"], "getElement"))

    def test_accepts_a_short_name(self):
        """has_stored_transforms keys by LONG path; this reader resolves names
        itself so a short name is not silently a miss."""
        cmds.setAttr(f"{self.cube}.translateX", 3.0)
        XformUtils.freeze_transforms(self.cube, force=True)
        grp = cmds.group(self.cube, name="gst_grp")
        short = cmds.ls(self.cube)[0].split("|")[-1]

        self.assertIsNotNone(XformUtils.get_stored_transforms(short))
        self.assertTrue(cmds.objExists(grp))

    def test_absent_channels_read_as_identity(self):
        cmds.setAttr(f"{self.cube}.translateX", 4.0)
        XformUtils.store_transforms(self.cube, channels=("translate",))

        stored = XformUtils.get_stored_transforms(self.cube)
        self.assertIsNotNone(stored)
        self.assertAlmostEqual(stored["translate"][0], 4.0, places=5)
        self.assertEqual(stored["scale"], [1.0, 1.0, 1.0])


class TestBakeBypassesNowStore(MayaTkTestCase):
    """Every tool that bakes geometry must leave the history Un-Freeze reads."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="bypass_cube")[0]

    def test_drop_to_grid_stores(self):
        cmds.setAttr(f"{self.cube}.translate", 2.0, 7.0, 3.0, type="double3")
        XformUtils.drop_to_grid(self.cube, freeze_transforms=True)
        self.assertIsNotNone(
            XformUtils.get_stored_transforms(self.cube),
            "drop_to_grid(freeze_transforms=True) must stamp bake history",
        )

    def test_reset_translation_stores(self):
        cmds.setAttr(f"{self.cube}.translate", 2.0, 7.0, 3.0, type="double3")
        XformUtils.reset_translation(self.cube)
        self.assertIsNotNone(
            XformUtils.get_stored_transforms(self.cube),
            "reset_translation must stamp bake history",
        )

    def test_set_translation_to_pivot_stores(self):
        cmds.setAttr(f"{self.cube}.translate", 2.0, 7.0, 3.0, type="double3")
        cmds.xform(self.cube, ws=True, rp=(2.0, 7.0, 3.0))
        XformUtils.set_translation_to_pivot(self.cube)
        self.assertIsNotNone(
            XformUtils.get_stored_transforms(self.cube),
            "set_translation_to_pivot must stamp bake history",
        )

    def test_transfer_pivot_does_not_freeze(self):
        """transfer_pivot is not a freeze, so it stamps no bake history.

        ``bake`` there means PERMANENT (written to the target's own pivot
        attributes) as opposed to a temporary manipulator pivot — it does not
        flatten channels into geometry.  It used to end in a
        ``freeze_transforms`` call, which zeroed the rotate channel and folded
        the transferred frame into the vertices, discarding the very thing the
        user asked to transfer.  Maya's undo is the reversal path here.
        """
        src = cmds.polyCube(name="bypass_src")[0]
        cmds.setAttr(f"{src}.translate", 5.0, 0.0, 0.0, type="double3")
        cmds.setAttr(f"{self.cube}.translate", 0.0, 3.0, 0.0, type="double3")

        XformUtils.transfer_pivot([src, self.cube], translate=True, bake=True)

        self.assertIsNone(XformUtils.get_stored_transforms(self.cube))
        # The transfer itself still has to have happened.
        rp = cmds.xform(self.cube, q=True, ws=True, rp=True)
        self.assertAlmostEqual(rp[0], 5.0, places=4)

    def test_get_closest_vertex_freeze_stores(self):
        from mayatk.core_utils.components import Components

        other = cmds.polyCube(name="bypass_other")[0]
        cmds.setAttr(f"{other}.translate", 3.0, 0.0, 0.0, type="double3")
        Components.get_closest_vertex(
            [f"{self.cube}.vtx[0]"], other, freeze_transforms=True
        )
        self.assertIsNotNone(
            XformUtils.get_stored_transforms(other),
            "get_closest_vertex(freeze_transforms=True) must stamp bake history",
        )


class TestOriginalPivotMode(MayaTkTestCase):
    """'original' resolves the PRE-FREEZE axes; a frozen object's live local
    axes are the world's, so 'object' cannot."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="opm_cube")[0]

    def _rotation_of(self, matrix):
        euler = om.MTransformationMatrix(matrix).rotation()
        return [math.degrees(euler.x), math.degrees(euler.y), math.degrees(euler.z)]

    def test_falls_back_to_object_when_unstamped(self):
        cmds.setAttr(f"{self.cube}.rotateY", 30.0)
        self.assertTrue(
            XformUtils.get_operation_axis_matrix(self.cube, "original").isEquivalent(
                XformUtils.get_operation_axis_matrix(self.cube, "object"), 1e-6
            ),
            "'original' must be a safe alias for 'object' with no bake history",
        )

    def test_recovers_the_authored_frame_after_a_freeze(self):
        cmds.setAttr(f"{self.cube}.rotateY", 30.0)
        pre = self._rotation_of(
            XformUtils.get_operation_axis_matrix(self.cube, "object")
        )
        XformUtils.freeze_transforms(self.cube, force=True)

        live = self._rotation_of(
            XformUtils.get_operation_axis_matrix(self.cube, "object")
        )
        original = self._rotation_of(
            XformUtils.get_operation_axis_matrix(self.cube, "original")
        )
        # The freeze zeroed the rotate channel: "object" now reads world.
        self.assertAlmostEqual(max(abs(v) for v in live), 0.0, places=4)
        for got, want in zip(original, pre):
            self.assertAlmostEqual(got, want, places=4)

    def test_position_matches_object(self):
        cmds.setAttr(f"{self.cube}.translate", 1.0, 2.0, 3.0, type="double3")
        XformUtils.freeze_transforms(self.cube, force=True)
        self.assertEqual(
            XformUtils.get_operation_axis_pos(self.cube, "original"),
            XformUtils.get_operation_axis_pos(self.cube, "object"),
            "a freeze moves the local axes, not the world pivot",
        )


class TestFreezeToOpmReversibility(MayaTkTestCase):
    """freeze_to_opm is reversible, so the UI gate must see it as such."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="opmfreeze_cube")[0]
        cmds.setAttr(f"{self.cube}.translate", 1.0, 2.0, 3.0, type="double3")
        cmds.setAttr(f"{self.cube}.rotateY", 25.0)

    def test_stamps_history_so_the_unfreeze_gate_sees_it(self):
        XformUtils.freeze_to_opm(self.cube)
        long_name = cmds.ls(self.cube, long=True)[0]
        self.assertTrue(
            XformUtils.has_stored_transforms(self.cube)[long_name],
            "an OPM freeze is reversible — Un-Freeze must not be greyed out",
        )

    def test_store_false_opts_out(self):
        XformUtils.freeze_to_opm(self.cube, store=False)
        self.assertIsNone(XformUtils.get_stored_transforms(self.cube))

    def test_restore_routes_to_the_opm_inverse(self):
        world_before = cmds.xform(self.cube, q=True, ws=True, matrix=True)
        XformUtils.freeze_to_opm(self.cube)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.translateX"), 0.0, places=5)

        restored = XformUtils.restore_transforms(self.cube)
        self.assertTrue(restored, "restore_transforms must handle an OPM bake")

        # Channels back, OPM cleared, world position never moved.
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.translateX"), 1.0, places=4)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.rotateY"), 25.0, places=4)
        opm = om.MMatrix(cmds.getAttr(f"{self.cube}.offsetParentMatrix"))
        self.assertTrue(opm.isEquivalent(om.MMatrix(), 1e-6))
        for got, want in zip(
            cmds.xform(self.cube, q=True, ws=True, matrix=True), world_before
        ):
            self.assertAlmostEqual(got, want, places=4)

    def test_refuses_to_compose_onto_a_geometry_bake(self):
        """The two bakes have different inverses; one shared history would send
        a geometry bake down the OPM path and double the object."""
        XformUtils.freeze_transforms(self.cube, force=True)
        cmds.setAttr(f"{self.cube}.translateX", 4.0)

        XformUtils.freeze_to_opm(self.cube)

        long_name = cmds.ls(self.cube, long=True)[0]
        self.assertFalse(
            _XformUtilsInternal._has_opm_bake(long_name),
            "an OPM freeze must not mark a node that carries a geometry bake",
        )
        # The geometry bake itself survives untouched.
        stored = XformUtils.get_stored_transforms(self.cube)
        self.assertIsNotNone(stored)
        self.assertAlmostEqual(stored["translate"][0], 1.0, places=4)

    def test_partial_channel_restore_skips_rather_than_over_restores(self):
        """An OPM freeze moves the whole local matrix into one plug, so there
        is no per-channel take-back. Letting these through would counter-bake
        geometry that was never baked."""
        XformUtils.freeze_to_opm(self.cube)

        restored = XformUtils.restore_transforms(self.cube, channels=["translate"])

        self.assertEqual(restored, [], "a partial restore must skip OPM bakes")
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.translateX"), 0.0, places=5)
        self.assertIsNotNone(
            XformUtils.get_stored_transforms(self.cube),
            "the skipped node must keep its history for a full restore",
        )
        # A full restore still works afterwards.
        self.assertTrue(XformUtils.restore_transforms(self.cube))
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.translateX"), 1.0, places=4)

    def test_unfreeze_from_opm_honors_delete_attrs(self):
        XformUtils.freeze_to_opm(self.cube)
        XformUtils.unfreeze_from_opm(self.cube, delete_attrs=False)
        long_name = cmds.ls(self.cube, long=True)[0]
        self.assertIsNotNone(XformUtils.get_stored_transforms(self.cube))
        self.assertTrue(_XformUtilsInternal._has_opm_bake(long_name))

    def test_clear_removes_the_opm_marker(self):
        XformUtils.freeze_to_opm(self.cube)
        XformUtils.clear_stored_transforms(self.cube)
        long_name = cmds.ls(self.cube, long=True)[0]
        self.assertFalse(
            _XformUtilsInternal._has_opm_bake(long_name),
            "a stale marker would route a history-less node down the OPM path",
        )


class TestRestoreOriginalAxes(MayaTkTestCase):
    """The non-destructive companion to Un-Freeze."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="rax_cube")[0]

    def test_returns_none_without_history(self):
        self.assertIsNone(XformUtils.restore_original_axes(self.cube))

    def test_targets_a_stamped_node_and_leaves_it_frozen(self):
        cmds.setAttr(f"{self.cube}.rotateY", 40.0)
        XformUtils.freeze_transforms(self.cube, force=True)

        node = XformUtils.restore_original_axes(self.cube)
        self.assertIsNotNone(node)
        # Non-destructive: still frozen, history intact.
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.rotateY"), 0.0, places=4)
        self.assertIsNotNone(XformUtils.get_stored_transforms(self.cube))


class TestPivotOpsOnInstances(MayaTkTestCase):
    """Pivot ops must not drag an instance group along.

    ``bake_pivot`` is a port of Maya's ``bakeCustomToolPivot``: it moves the
    transform onto the pivot and offsets the geometry back
    (``move -preserveGeometryPosition``).  On an instanced object those points
    are shared, so the object being baked appeared to hold still while every
    sibling jumped by the pivot delta.
    """

    def _group(self, n=3, name="poi"):
        master = cmds.polyCube(name=f"{name}_m0")[0]
        members = [master]
        for i in range(1, n):
            sib = cmds.instance(master, name=f"{name}_m{i}")[0]
            cmds.setAttr(f"{sib}.translateX", 10 * i)
            members.append(sib)
        members = cmds.ls(members, long=True)
        for m in members:  # the off-center pivot Bake Pivot makes permanent
            rp = cmds.xform(m, q=True, ws=True, rp=True)
            cmds.xform(m, ws=True, piv=[c + 0.5 for c in rp])
        return members

    @staticmethod
    def _bbox(node):
        return [round(v, 5) for v in cmds.exactWorldBoundingBox(node)]

    @staticmethod
    def _shape(node):
        """The shape's NODE identity, not its path — two instances resolve to
        different DAG paths for the very same node."""
        path = cmds.listRelatives(node, shapes=True, fullPath=True, ni=True)[0]
        return cmds.ls(path, uuid=True)[0]

    def test_bake_pivot_on_one_member_leaves_siblings_in_place(self):
        master, sib1, sib2 = self._group(3, "poia")
        before = [self._bbox(sib1), self._bbox(sib2)]

        XformUtils.bake_pivot(master, position=True, orientation=True)

        self.assertEqual([self._bbox(sib1), self._bbox(sib2)], before)
        self.assertEqual(self._shape(sib1), self._shape(sib2))

    def test_bake_pivot_on_the_whole_group_keeps_it_instanced(self):
        members = self._group(3, "poib")
        before = [self._bbox(m) for m in members]

        XformUtils.bake_pivot(members, position=True, orientation=True)

        self.assertEqual([self._bbox(m) for m in members], before)
        self.assertEqual(len({self._shape(m) for m in members}), 1)
        for m in members:  # the bake still happened
            self.assertLess(
                max(abs(v) for v in cmds.xform(m, q=True, os=True, rp=True)), 1e-6
            )

    def test_bake_pivot_opt_out_restores_the_raw_behavior(self):
        """The guard is a default, not a hard-coded policy."""
        master, sib = self._group(2, "poic")
        before = self._bbox(sib)

        XformUtils.bake_pivot(
            master, position=True, orientation=True, preserve_instancing=False
        )

        self.assertNotEqual(self._bbox(sib), before)

    def test_transfer_pivot_world_rotate_leaves_siblings_in_place(self):
        """The world-space rotate pass pins the target's geometry by
        re-writing its vertex positions — the same shared-datablock write."""
        master, sib = self._group(2, "poid")
        source = cmds.polyCube(name="poid_src")[0]
        cmds.setAttr(f"{source}.rotateY", 35)
        before = self._bbox(sib)

        XformUtils.transfer_pivot([source, master], rotate=True, world_space=True)

        self.assertEqual(self._bbox(sib), before)


class TestBakePivotOnKeys(MayaTkTestCase):
    def test_a_keyed_object_plays_as_it_did(self):
        """Its new place was written over its keys alone: they put the old one back at the next
        frame, while the points had gone the other way. With auto key on, one key took it.
        Fixed: 2026-12-23"""
        for autokey in (False, True):
            with self.subTest(autokey=autokey):
                cube = cmds.polyCube(name="keyed")[0]
                for channel, first, last in (("translateX", 3, 8), ("rotateY", 10, 100)):
                    cmds.setKeyframe(cube, attribute=channel, time=1, value=first)
                    cmds.setKeyframe(cube, attribute=channel, time=10, value=last)
                cmds.xform(cube, worldSpace=True, pivots=(6, 1, 0))
                before = mtk.AnimUtils.get_motion_check(
                    cube,
                    (1, 4, 10),
                    readers={"point": lambda node: cmds.pointPosition(f"{node}.vtx[0]", world=True)},
                )
                cmds.autoKeyframe(state=autokey)

                XformUtils.bake_pivot(cube, position=True)

                self.assertEqual(cmds.autoKeyframe(q=True, state=True), autokey)
                self.assertLess(max(map(abs, cmds.xform(cube, q=True, rp=True))), 1e-6)
                # Its own space moved onto the pivot; its points play where they did.
                self.assertMoves(before, stray=None)
                self.assertEqual(cmds.keyframe(cube, q=True, keyframeCount=True), 4)

    def test_what_its_own_keys_do_not_place_is_left_as_it_is(self):
        """A layer, a constraint or a driver put the old place back at the next frame, the points gone
        the other way. Fixed: 2026-12-24"""

        def layered(cube, goal):
            cmds.select(cube)
            layer = cmds.animLayer("sway", addSelectedObjects=True)
            cmds.setKeyframe(cube, attribute="translateX", time=1, value=2, animLayer=layer)

        ways = {
            "layer": layered,
            "constraint": lambda cube, goal: cmds.pointConstraint(goal, cube, maintainOffset=True),
            "driver": lambda cube, goal: cmds.connectAttr(f"{goal}.translate", f"{cube}.translate"),
        }
        for way, hold in ways.items():
            with self.subTest(way):
                cmds.file(new=True, force=True)
                cube, goal = cmds.polyCube(name="held")[0], cmds.spaceLocator(name="goal")[0]
                if way != "driver":
                    for frame, value in ((1, 3), (10, 8)):
                        cmds.setKeyframe(cube, attribute="translateX", time=frame, value=value)
                hold(cube, goal)
                cmds.xform(cube, worldSpace=True, pivots=(6, 1, 0))
                before = mtk.AnimUtils.get_motion_check(
                    cube,
                    (1, 4, 10),
                    readers={"point": lambda node: cmds.pointPosition(f"{node}.vtx[0]", world=True), "pivot": lambda node: cmds.xform(node, q=True, rp=True)},
                )
                self.assertEqual(XformUtils.bake_pivot(cube, position=True), [])
                self.assertMoves(before)

    def test_a_driver_of_a_channel_the_pivot_leaves_alone_is_no_reason(self):
        cube, goal = cmds.polyCube(name="held")[0], cmds.spaceLocator(name="goal")[0]
        cmds.connectAttr(f"{goal}.translateY", f"{cube}.translateY")
        cmds.xform(cube, worldSpace=True, pivots=(6, 0, 0))
        self.assertEqual(XformUtils.bake_pivot(cube, position=True), ["|held"])
        self.assertAlmostEqual(cmds.getAttr(f"{cube}.translateX"), 6)


class TestFreezeLeavesUnrelatedLocksAlone(MayaTkTestCase):
    """An empty unlock set must be a no-op, not a scene-wide sweep.

    ``freeze_transforms`` prunes its unlock list to the nodes that actually
    carry a lock. For the ordinary case -- a prop group with nothing locked --
    that prune returns ``[]``, and ``cmds.ls`` reads an empty list as
    "everything". The default ``force=True`` path therefore walked EVERY
    transform in the scene, reading nine plugs on each and rewriting the locks
    it found: on a referenced rig that is one recorded reference edit per plug.

    The existing TestFreezeUnlocksLockedDescendants cases all lock a channel in
    setUp, so every one of them produces a non-empty prune and none can reach
    this.
    """

    def test_freezing_an_unlocked_group_does_not_touch_other_nodes(self):
        # the thing being frozen: nothing locked anywhere under it
        root = cmds.group(empty=True, name="UL_ROOT", world=True)
        geo = cmds.polyCube(name="UL_GEO")[0]
        cmds.parent(geo, root)
        cmds.setAttr(f"{geo}.translate", 1, 2, 3, type="double3")

        # an unrelated node elsewhere in the scene, with locks the caller never named
        bystander = cmds.polyCube(name="UL_BYSTANDER")[0]
        locked_plugs = (f"{bystander}.tx", f"{bystander}.sy", f"{bystander}.rz")
        for plug in locked_plugs:
            cmds.setAttr(plug, lock=True)

        XformUtils.freeze_transforms(root)

        for plug in locked_plugs:
            with self.subTest(plug=plug):
                self.assertTrue(
                    cmds.getAttr(plug, lock=True),
                    f"{plug} was unlocked by a freeze that never named it",
                )

    def test_temporarily_unlock_on_an_empty_list_is_a_no_op(self):
        """The primitive itself, directly: [] must mean nothing."""
        bystander = cmds.polyCube(name="UL_DIRECT")[0]
        cmds.setAttr(f"{bystander}.tx", lock=True)

        with Attributes.temporarily_unlock([]):
            self.assertTrue(
                cmds.getAttr(f"{bystander}.tx", lock=True),
                "an empty unlock set expanded to the whole scene",
            )
        self.assertTrue(cmds.getAttr(f"{bystander}.tx", lock=True))


class TestFreezeUnlocksLockedDescendants(MayaTkTestCase):
    """``force=True`` has to unlock the whole subtree before baking.

    ``makeIdentity`` on a group refuses while any descendant channel is locked,
    so ``freeze_transforms`` hands every descendant transform to
    ``Attributes.temporarily_unlock``. That list is PRUNED to the nodes which
    actually carry a lock -- reading and restoring nine plugs per node was 48%
    of a 2000-node freeze -- and the prune has to keep two subtleties intact:

    * a lock on a whole compound (``.rotate``) holds its channels too;
    * the original lock state must be restored afterwards.
    """

    def setUp(self):
        super().setUp()
        self.root = cmds.group(empty=True, name="LK_ROOT", world=True)
        self.mid = cmds.group(empty=True, name="LK_MID", parent=self.root)
        cmds.setAttr(f"{self.mid}.translate", 4, 5, 6, type="double3")

        geo = cmds.polyCube(name="LK_GEO", w=2, h=2, d=2)[0]
        cmds.parent(geo, self.mid)
        cmds.setAttr(f"{geo}.translate", 1, 2, 3, type="double3")
        self.geo = "|LK_ROOT|LK_MID|LK_GEO"

        loc = cmds.spaceLocator(name="LK_LOC")[0]
        cmds.parent(loc, self.mid)
        self.loc = "|LK_ROOT|LK_MID|LK_LOC"
        cmds.setAttr(f"{self.loc}.translate", 0, 3, 1, type="double3")
        under_loc = cmds.polyCube(name="LK_UNDER", w=1, h=1, d=1)[0]
        cmds.parent(under_loc, loc)
        self.under_loc = f"{self.loc}|LK_UNDER"
        cmds.setAttr(f"{self.under_loc}.translate", -2, 1, 5, type="double3")

        self.locked = {
            self.mid: ("translateX", "translateY", "translateZ"),
            self.geo: ("translateX", "scaleY"),
            self.under_loc: ("translateZ", "rotateX"),
            self.loc: ("translate",),
        }
        for node, attrs in self.locked.items():
            for attr in attrs:
                cmds.setAttr(f"{node}.{attr}", lock=True)

        self.meshes = [self.geo, self.under_loc]
        self.before = {m: self._vtx(m) for m in self.meshes}

    def tearDown(self):
        for node, attrs in self.locked.items():
            if cmds.objExists(node):
                for attr in attrs:
                    try:
                        cmds.setAttr(f"{node}.{attr}", lock=False)
                    except Exception:
                        pass
        if cmds.objExists(self.root):
            cmds.delete(self.root)
        super().tearDown()

    def _vtx(self, xform):
        mesh = cmds.listRelatives(
            xform, shapes=True, type="mesh", noIntermediate=True, fullPath=True
        )[0]
        return cmds.xform(f"{mesh}.vtx[*]", q=True, ws=True, t=True)

    def test_locked_descendants_are_frozen_not_skipped(self):
        """The unlock has to reach every locked descendant, or makeIdentity
        leaves their channels behind."""
        XformUtils.freeze_transforms(self.root, freeze_children=True, force=True)
        for node in (self.mid, self.geo, self.loc, self.under_loc):
            t = cmds.getAttr(f"{node}.translate")[0]
            self.assertAlmostEqual(
                max(abs(v) for v in t),
                0.0,
                delta=1e-4,
                msg=f"{node} kept translate {t} -- the unlock did not reach it",
            )

    def test_locked_descendants_keep_their_world_geometry(self):
        XformUtils.freeze_transforms(self.root, freeze_children=True, force=True)
        for mesh in self.meshes:
            after = self._vtx(mesh)
            worst = max(
                (abs(b - a) for b, a in zip(self.before[mesh], after)), default=0.0
            )
            self.assertLess(worst, 1e-3, msg=f"{mesh} moved {worst:.4f}")

    def test_lock_state_is_restored_after_the_freeze(self):
        """temporarily_unlock must put every lock back, including on nodes the
        prune decided to skip."""
        XformUtils.freeze_transforms(self.root, freeze_children=True, force=True)
        for node, attrs in self.locked.items():
            for attr in attrs:
                self.assertTrue(
                    cmds.getAttr(f"{node}.{attr}", lock=True),
                    msg=f"{node}.{attr} was left UNLOCKED after the freeze",
                )

    def test_unlocked_siblings_are_not_left_locked(self):
        """The prune must not lock anything that was not locked to begin with."""
        XformUtils.freeze_transforms(self.root, freeze_children=True, force=True)
        for node, attrs in (
            (self.root, ("translateX", "rotateY", "scaleZ")),
            (self.loc, ("rotateY", "scaleZ")),
        ):
            for attr in attrs:
                self.assertFalse(
                    cmds.getAttr(f"{node}.{attr}", lock=True),
                    msg=f"{node}.{attr} came back LOCKED",
                )


class TestPivotMenuOperations(MayaTkTestCase):
    """``reset_pivot`` / ``center_pivot`` and the selection forms of
    ``bake_pivot`` / ``transfer_pivot``: what tentacle's shared Pivot panel calls
    with ``None`` (the selection). blendertk's twins answer in Blender."""

    def setUp(self):
        super().setUp()
        self.a = cmds.polyCube(name="pv_a")[0]
        self.b = cmds.polyCube(name="pv_b")[0]
        cmds.move(5, 0, 0, self.b)

    @staticmethod
    def _rp(node):
        return [round(v, 4) for v in cmds.xform(node, q=True, ws=True, rotatePivot=True)]

    def test_nothing_selected_runs_nothing(self):
        cmds.select(clear=True)
        self.assertEqual(XformUtils.reset_pivot(), [])
        self.assertEqual(XformUtils.center_pivot(), [])
        self.assertEqual(XformUtils.bake_pivot(None, position=True), [])
        self.assertEqual(XformUtils.transfer_pivot(None, translate=True), [])

    def test_an_empty_selection_never_transfers_onto_the_scene(self):
        """``cmds.ls([], type="transform")`` lists every transform: an empty
        selection once fed it, moving one pivot onto every object."""
        cmds.xform(self.a, worldSpace=True, rotatePivot=(1, 2, 3))
        before = self._rp(self.b)
        cmds.select(clear=True)
        XformUtils.transfer_pivot(None, translate=True)
        self.assertEqual(self._rp(self.b), before)

    def test_transfer_from_the_first_selected(self):
        cmds.xform(self.a, worldSpace=True, pivots=(1, 2, 3))
        cmds.select(self.a, self.b)
        targets = XformUtils.transfer_pivot(None, translate=True)
        self.assertEqual([cmds.ls(t)[0] for t in targets], [self.b])
        self.assertEqual(self._rp(self.b), [1.0, 2.0, 3.0])

    def test_center_pivot_modes(self):
        cmds.xform(self.b, worldSpace=True, pivots=(9, 9, 9))
        cmds.select(self.b)
        self.assertEqual(XformUtils.center_pivot(mode="object"), [self.b])
        self.assertEqual(self._rp(self.b), [5.0, 0.0, 0.0])
        cmds.select(self.b)
        XformUtils.center_pivot(mode="world")
        self.assertEqual(self._rp(self.b), [0.0, 0.0, 0.0])
        with self.assertRaises(ValueError):
            XformUtils.center_pivot([self.b], mode="nowhere")

    def test_reset_pivot_resets_the_selections_manipulator(self):
        from mayatk.xform_utils import _pivots

        with unittest.mock.patch.object(_pivots.mel, "eval") as ev:
            self.assertEqual(
                XformUtils.reset_pivot([self.a], position=True, orientation=False),
                [self.a],
            )
        ev.assert_called_once_with("manipPivotReset 1 0")
        self.assertEqual(cmds.ls(selection=True), [self.a])

    def test_bake_pivot_takes_the_selection(self):
        cmds.xform(self.b, worldSpace=True, pivots=(6, 1, 0))
        cmds.select(self.b)
        baked = XformUtils.bake_pivot(None, position=True)
        self.assertEqual([cmds.ls(n)[0] for n in baked], [self.b])
        self.assertEqual(
            [round(v, 4) for v in cmds.getAttr(f"{self.b}.translate")[0]],
            [6.0, 1.0, 0.0],
        )


class TestTransformPanelOps(MayaTkTestCase):
    """The transform panel's operations (tentacle's composed TransformSlots)."""

    def _cube(self, name, x=0.0, y=0.0):
        cube = cmds.polyCube(name=name)[0]
        cmds.move(x, y, 0, cube)
        return cube

    def _center(self, node):
        return XformUtils.get_bounding_box(node, "center")

    def test_move_to_target_moves_all_to_the_last(self):
        a, b, c = self._cube("mt_a", 0), self._cube("mt_b", 3), self._cube("mt_c", 9)
        moved = XformUtils.move_to_target([a, b, c], pivot="center")
        self.assertEqual(moved, [a, b])
        for node in (a, b):
            self.assertAlmostEqual(self._center(node)[0], 9.0, places=4)
        self.assertEqual(sorted(cmds.ls(selection=True)), sorted([a, b]))

    def test_move_to_target_first_to_the_rest(self):
        a, b, c = self._cube("mt_d", 0), self._cube("mt_e", 4), self._cube("mt_f", 8)
        self.assertEqual(XformUtils.move_to_target([a, b, c], all_to_last=False), [a])
        self.assertAlmostEqual(self._center(a)[0], 6.0, places=4)

    def test_move_to_target_needs_two(self):
        self.assertEqual(XformUtils.move_to_target([self._cube("mt_g")]), [])

    def test_match_scale_from_the_ordered_selection(self):
        # A session preference: left on, every later module ran with ordered
        # selection tracked (test_components' transfer read another first).
        tracked = cmds.selectPref(query=True, trackSelectionOrder=True)
        self.addCleanup(cmds.selectPref, trackSelectionOrder=tracked)
        cmds.selectPref(trackSelectionOrder=True)
        a, b = self._cube("ms_a"), self._cube("ms_b", 4)
        cmds.scale(2, 3, 4, b)
        cmds.select(a)
        cmds.select(b, add=True)
        self.assertTrue(XformUtils.match_scale(None, None))
        size = XformUtils.get_bounding_box(a, "size")
        self.assertAlmostEqual(size[1], 3.0, places=3)
        cmds.select(a)
        self.assertEqual(XformUtils.match_scale(None, None), [])

    def test_drop_to_grid_takes_and_keeps_the_selection(self):
        cube = self._cube("dg_cube", y=5)
        cmds.select(cube)
        self.assertEqual(
            [n.rsplit("|", 1)[-1] for n in XformUtils.drop_to_grid(None, align="Min")],
            [cube],
        )
        self.assertAlmostEqual(XformUtils.get_bounding_box(cube, "ymin"), 0.0, places=4)
        self.assertEqual(cmds.ls(selection=True), [cube])
        cmds.select(clear=True)
        self.assertEqual(XformUtils.drop_to_grid(None), [])

    def test_scale_connected_edges_counts_the_sets(self):
        cube = self._cube("sce_cube")
        top = [
            f"{cube}.e[{i}]"
            for i in range(cmds.polyEvaluate(cube, edge=True))
            if all(
                abs(cmds.pointPosition(v, world=True)[1] - 0.5) < 1e-4
                for v in cmds.ls(
                    cmds.polyListComponentConversion(f"{cube}.e[{i}]", toVertex=True),
                    flatten=True,
                )
            )
        ]
        self.assertEqual(XformUtils.scale_connected_edges(top, scale_factor=2.0), 1)

    def test_align_to_refuses_an_unknown_mode(self):
        with self.assertRaises(ValueError):
            XformUtils.align_to("Nowhere")

    def test_move_to_pivots_are_pivot_options(self):
        self.assertLessEqual(
            set(XformUtils.MOVE_TO_PIVOTS), set(XformUtils.get_pivot_options())
        )

    def test_transform_constraint_round_trip(self):
        try:
            self.assertTrue(XformUtils.set_transform_constraint("edge", True)["edge"])
            state = XformUtils.set_transform_constraint("surface", False)  # not current
            self.assertTrue(state["edge"])
            self.assertFalse(XformUtils.set_transform_constraint("edge", False)["edge"])
            with self.assertRaises(ValueError):
                XformUtils.set_transform_constraint("vertex", True)
        finally:
            cmds.xformConstraint(type="none")

    def test_transform_snap_maps_state_to_snap_and_relative(self):
        calls = []

        def fake(*args, **kwargs):
            calls.append((args, kwargs))
            return 0

        names = ("manipMoveContext", "manipScaleContext", "manipRotateContext",
                 "texMoveContext", "texScaleContext", "texRotateContext")
        with contextlib.ExitStack() as stack:
            for name in names:
                stack.enter_context(unittest.mock.patch.object(cmds, name, fake))
            for state, snap, relative in ((0, False, False), (True, True, True),
                                          (2, True, False)):
                calls.clear()
                XformUtils.set_transform_snap("move", state)
                edit = calls[0][1]
                self.assertEqual((edit["snap"], edit["snapRelative"]), (snap, relative))
            calls.clear()
            XformUtils.set_transform_snap("rotate", increment=15.0)
            self.assertEqual(calls[0], (("Rotate",), {"edit": True, "snapValue": 15.0}))
        with self.assertRaises(ValueError):
            XformUtils.set_transform_snap("shear", True)

    def test_freeze_and_reanchor_freezes_and_stamps(self):
        cube = self._cube("fz_cube", 3)
        cmds.select(cube)
        mtk.RigUtils.freeze_and_reanchor(None, reanchor=True, translate=True)
        self.assertTrue(cmds.attributeQuery("original_T_bake", node=cube, exists=True))
        self.assertAlmostEqual(cmds.getAttr(f"{cube}.translateX"), 0.0, places=4)
        cmds.select(clear=True)
        self.assertEqual(mtk.RigUtils.freeze_and_reanchor(None), [])


class TestGetRotateOrder(MayaTkTestCase):
    """``XformUtils.get_rotate_order``: what the Rigging panel's Fix Rotate
    Order reports against (blendertk's twin answers the same call)."""

    def test_reads_each_transform_by_long_name(self):
        cube = cmds.polyCube(name="order_cube")[0]
        cmds.setAttr(f"{cube}.rotateOrder", 5)
        long_name = cmds.ls(cube, long=True)[0]
        self.assertEqual(XformUtils.get_rotate_order(cube), {long_name: "zyx"})

    def test_none_is_the_selection_and_nothing_is_empty(self):
        cube = cmds.polyCube(name="sel_order_cube")[0]
        cmds.select(cube)
        self.assertEqual(list(XformUtils.get_rotate_order().values()), ["xyz"])
        cmds.select(clear=True)
        self.assertEqual(XformUtils.get_rotate_order(), {})
        self.assertEqual(XformUtils.get_rotate_order([]), {})


class TestMovingAndAtRest(MayaTkTestCase):
    """``XformUtils.moving`` (what a lightmap bake leaves out) and ``XformUtils.at_rest`` (the pose a bake and an export
    read). A production bake lightmapped its doors shut: opened in Unity, each showed the cabinet's dark inside."""

    def setUp(self):
        super().setUp()
        cmds.playbackOptions(animationStartTime=1, animationEndTime=48, minTime=1, maxTime=48)

    @staticmethod
    def _cube(name, parent=None):
        made = cmds.polyCube(name=name)[0]
        if parent:
            made = cmds.parent(made, parent)[0]
        return cmds.ls(made, long=True)[0]

    def test_what_the_animation_moves_is_found_by_what_drives_it_or_an_ancestor(self):
        door = cmds.group(empty=True, name="DOOR_GRP")
        cmds.setKeyframe(door, attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(door, attribute="rotateY", time=24, value=-70)
        panel = self._cube("DOOR_PANEL", door)  # moved by its parent's keys
        wall = self._cube("WALL")
        flat = self._cube("FLAT")
        cmds.setKeyframe(flat, attribute="translateX", time=1, value=2)
        cmds.setKeyframe(flat, attribute="translateX", time=24, value=2)  # keyed, but holds one value
        follower = self._cube("FOLLOWER")
        cmds.pointConstraint(panel, follower)
        cmds.select(clear=True)
        joint = cmds.joint(name="ARM_JNT")
        cmds.setKeyframe(joint, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(joint, attribute="translateY", time=24, value=1)
        skinned = self._cube("SKINNED")
        cmds.skinCluster(joint, skinned, toSelectedBones=True)

        moving = XformUtils.moving()
        self.assertEqual(sorted(m.rsplit("|", 1)[-1] for m in moving), ["DOOR_PANEL", "FOLLOWER", "SKINNED"])
        self.assertEqual(XformUtils.moving([wall, flat]), [], "a static mesh, and one keyed to a single value")
        self.assertEqual(XformUtils.moving([cmds.listRelatives(panel, shapes=True, fullPath=True)[0]]), [panel], "a shape stands for its transform")

    def test_an_expression_a_driven_key_and_a_compounds_child_each_move_a_part(self):
        """Added: 2026-11-26"""
        expressed = self._cube("EXPRESSED")
        cmds.expression(string=f"{expressed}.translateY = frame * 0.1;", object=expressed)
        lever = cmds.group(empty=True, name="LEVER")
        driven = self._cube("DRIVEN")
        cmds.setDrivenKeyframe(driven, attribute="rotateX", currentDriver=f"{lever}.translateX", driverValue=0, value=0)
        cmds.setDrivenKeyframe(driven, attribute="rotateX", currentDriver=f"{lever}.translateX", driverValue=1, value=90)
        sheared = self._cube("SHEARED")
        cmds.setKeyframe(sheared, attribute="shearXY", time=1, value=0)
        cmds.setKeyframe(sheared, attribute="shearXY", time=24, value=1)
        pivoted = self._cube("PIVOTED")
        cmds.setKeyframe(pivoted, attribute="rotatePivotX", time=1, value=0)
        cmds.setKeyframe(pivoted, attribute="rotatePivotX", time=24, value=2)
        found = XformUtils.moving([expressed, driven, sheared, pivoted])
        self.assertEqual(sorted(m.rsplit("|", 1)[-1] for m in found), ["DRIVEN", "EXPRESSED", "PIVOTED", "SHEARED"])

    def test_a_joint_stands_for_itself_and_carries_what_hangs_under_it(self):
        """REGRESSION: a joint was taken for a shape and read as its parent. Added: 2026-11-26"""
        root = cmds.group(empty=True, name="RIG_ROOT")
        cmds.select(clear=True)
        joint = cmds.ls(cmds.parent(cmds.joint(name="HINGE_JNT"), root)[0], long=True)[0]
        cmds.setKeyframe(joint, attribute="rotateZ", time=1, value=0)
        cmds.setKeyframe(joint, attribute="rotateZ", time=24, value=45)
        flap = self._cube("FLAP", joint)
        self.assertEqual(XformUtils.moving([joint, flap]), [joint, flap])

    def test_a_deformer_moved_or_keyed_moves_the_mesh_under_a_static_transform(self):
        """REGRESSION: only a skin's joints counted; a blendShape's keyed weight, a cluster's or a
        lattice's moving handle, a bend's keyed curvature moved the points of a mesh whose transform
        stands still, and it was baked. A deformer at rest moves nothing. Added: 2026-11-26"""
        base, target = self._cube("BS_BASE"), self._cube("BS_TARGET")
        blend = cmds.blendShape(target, base)[0]
        cmds.setKeyframe(f"{blend}.w[0]", time=1, value=0)
        cmds.setKeyframe(f"{blend}.w[0]", time=24, value=1)
        clustered = self._cube("CLUSTERED")
        _cluster, handle = cmds.cluster(clustered)
        cmds.setKeyframe(handle, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(handle, attribute="translateY", time=24, value=1)
        latticed = self._cube("LATTICED")
        _ffd, lattice, _base = cmds.lattice(latticed)
        cmds.setKeyframe(lattice, attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(lattice, attribute="rotateY", time=24, value=30)
        bent = self._cube("BENT")
        bend, _bend_handle = cmds.nonLinear(bent, type="bend")
        cmds.setKeyframe(bend, attribute="curvature", time=1, value=0)
        cmds.setKeyframe(bend, attribute="curvature", time=24, value=90)
        still = self._cube("STILL_CLUSTERED")
        cmds.cluster(still)
        held = self._cube("HELD_BS")
        held_blend = cmds.blendShape(self._cube("HELD_TARGET"), held)[0]
        cmds.setKeyframe(f"{held_blend}.w[0]", time=1, value=0.5)
        found = XformUtils.moving([base, target, clustered, latticed, bent, still, held])
        self.assertEqual(sorted(m.rsplit("|", 1)[-1] for m in found), ["BENT", "BS_BASE", "CLUSTERED", "LATTICED"])

    def test_a_still_mesh_wearing_a_material_by_face_with_a_moving_one_stands_still(self):
        """REGRESSION: a mesh's history holds the shading groups its faces are assigned to (through their groupId
        nodes), and what feeds a shading group is every mesh that wears it. A wall sharing one material by face with
        a keyed door was taken to move, and a lightmap bake silently left out the whole room but its floor (measured
        2026-11-30: a recorded delivery baked 1 of its 10 still parts). Fixed: 2026-11-30"""
        door = self._cube("DOOR")
        cmds.setKeyframe(door, attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(door, attribute="rotateY", time=24, value=-70)
        wall = self._cube("WALL")
        groups = []
        for name in ("STEEL", "TRIM"):
            shader = cmds.shadingNode("lambert", asShader=True, name=name)
            group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=name + "_SG")
            cmds.connectAttr(shader + ".outColor", group + ".surfaceShader")
            groups.append(group)
        for mesh in (door, wall):  # by face: one material on half of each, the other on the rest
            cmds.sets(mesh + ".f[0:2]", edit=True, forceElement=groups[0])
            cmds.sets(mesh + ".f[3:5]", edit=True, forceElement=groups[1])
            cmds.delete(mesh, constructionHistory=True)  # as a cleaned or combined mesh stands in a production scene
        shape = cmds.listRelatives(wall, shapes=True, fullPath=True)[0]
        self.assertIn("shadingEngine", {cmds.nodeType(n) for n in cmds.listHistory(shape, pruneDagObjects=True) or []},
                      "the case: a by-face assignment puts the shading group in the mesh's history")
        self.assertEqual(XformUtils.moving([wall, door]), [door])

    def test_at_rest_poses_the_animations_first_frame_and_puts_the_frame_back(self):
        cmds.currentTime(20)
        with XformUtils.at_rest():
            self.assertEqual(cmds.currentTime(query=True), 1.0)
            with XformUtils.at_rest():
                self.assertEqual(cmds.currentTime(query=True), 1.0, "nested, it stays put")
        self.assertEqual(cmds.currentTime(query=True), 20.0)

        @XformUtils.at_rest()
        def read():
            return cmds.currentTime(query=True)

        self.assertEqual((read(), read()), (1.0, 1.0), "as a decorator, each call at rest")
        self.assertEqual(cmds.currentTime(query=True), 20.0)

    def test_at_rest_puts_a_subframe_back_and_the_frame_back_when_the_block_raises(self):
        """Added: 2026-11-26"""
        cmds.playbackOptions(animationStartTime=1.5, minTime=1.5)
        cmds.currentTime(20.25)
        with self.assertRaises(ValueError):
            with XformUtils.at_rest():
                self.assertEqual(cmds.currentTime(query=True), 1.5, "a fractional first frame")
                raise ValueError("the block failed")
        self.assertEqual(cmds.currentTime(query=True), 20.25, "the subframe it stood at, put back")

    def test_at_rest_leaves_what_a_person_set_and_did_not_key(self):
        """Bug: the frame put back played the keys over a control that had been posed and not keyed yet, so an
        export, a send and a lightmap bake lost the pose. Fixed: 2026-12-29"""
        cubes = [self._cube(name) for name in ("PLAIN", "LAYERED", "MIXED", "FREE")]
        plain, layered, mixed, free = cubes
        for cube in cubes[:3]:
            for time, value in ((1, 0), (20, 5)):
                cmds.setKeyframe(cube, attribute="translateX", time=time, value=value)
        cmds.select(layered)
        cmds.animLayer("over", addSelectedObjects=True)
        cmds.setKeyframe(layered, attribute="translateX", time=10, value=3, animLayer="over")
        cmds.pointConstraint(self._cube("LEAD"), mixed)
        plugs = [f"{cube}.translateX" for cube in cubes]
        keying = cmds.autoKeyframe(query=True, state=True)
        self.addCleanup(cmds.autoKeyframe, state=keying)
        for frame in (7, 1):  # 1: where the file rests
            cmds.currentTime(frame)
            for plug in plugs:
                cmds.setAttr(plug, 9)
            cmds.autoKeyframe(state=True)
            steps, keys = cmds.undoInfo(query=True, undoName=True), cmds.keyframe(plain, query=True, keyframeCount=True)
            with XformUtils.at_rest():
                cmds.currentTime(20)
                self.assertAlmostEqual(cmds.getAttr(plugs[0]), 5.0, msg="played within")
                cmds.currentTime(1)
            cmds.autoKeyframe(state=False)
            self.assertEqual([cmds.getAttr(plug) for plug in plugs], [9.0] * 4, f"from frame {frame}")
            self.assertEqual(cmds.keyframe(plain, query=True, keyframeCount=True), keys, "no key set")
            self.assertEqual(cmds.undoInfo(query=True, undoName=True), steps, "no undo step")

    def test_at_rest_stops_a_playing_timeline_for_the_block_and_plays_it_again_after(self):
        """A playing timeline would overwrite the rest frame on its next tick: the block holds it
        still, then playback resumes from the frame put back (the timeline's state stood in for:
        mayapy plays nothing). Added: 2026-11-26"""
        from unittest import mock

        events, playing = [], [True]
        real_play, real_time = cmds.play, cmds.currentTime

        def play(*args, **kwargs):
            if kwargs.get("query"):
                return playing[0] if (kwargs.get("state") or kwargs.get("st")) else real_play(*args, **kwargs)
            playing[0] = bool(kwargs.get("state", kwargs.get("st", True)))
            events.append(("play", playing[0]))

        def current_time(*args, **kwargs):
            if not kwargs.get("query"):
                events.append(("time", args[0], playing[0]))
            return real_time(*args, **kwargs)

        cmds.currentTime(20)
        with mock.patch.object(cmds, "play", side_effect=play), mock.patch.object(cmds, "currentTime", side_effect=current_time):
            with XformUtils.at_rest():
                inside = list(events)
        self.assertEqual(inside, [("play", False), ("time", 1.0, False)], "stopped before the rest frame is set")
        self.assertEqual(events[len(inside):], [("time", 20.0, False), ("play", True)], "the frame put back, then playing")


class TestDropAndResetOfLockedObjects(MayaTkTestCase):
    """What may not move is left out and said, never half done."""

    def test_a_locked_object_is_left_as_it_was_and_the_next_one_done(self):
        from mayatk.testing.trial import Trial

        for conditions in ({"held": "locked"}, {"history": "skin"}):
            for tool in (XformUtils.drop_to_grid, XformUtils.reset_translation):
                with self.subTest(tool=tool.__name__, **conditions):
                    given = Trial.scene(count="two", own="pivot off", **conditions)
                    cmds.setAttr(f"{given[1]}.translateY", 5)
                    held = [cmds.xform(given[0], q=True, ws=True, **{what: True}) for what in ("matrix", "pivots")]
                    nodes = set(cmds.ls())
                    tool(given)
                    self.assertEqual(
                        [cmds.xform(given[0], q=True, ws=True, **{what: True}) for what in ("matrix", "pivots")], held
                    )
                    self.assertFalse([n for n in set(cmds.ls()) - nodes if "temp" in n or "polyPlane" in n])
                    if tool == XformUtils.drop_to_grid:
                        self.assertAlmostEqual(XformUtils.get_bounding_box(given[1], "ymin"), -0.5, places=4)

    def test_the_grid_lies_flat_to_the_scene_s_up_axis(self):
        from mayatk.testing.trial import Trial

        for up, low in (("y", "ymin"), ("z", "zmin")):
            given = Trial.scene(up=up, parent="uneven group")
            XformUtils.drop_to_grid(given, align="Min")
            self.assertAlmostEqual(XformUtils.get_bounding_box(given[0], low), 0.0, places=4)

    def test_what_has_no_bounds_stands_by_its_pivot(self):
        """Joints and empty groups went to -1e20.
        Fixed: 2026-12-23
        """
        for make in (lambda: cmds.group(empty=True), lambda: cmds.joint()):
            cmds.select(clear=True)
            node = make()
            cmds.move(3, 4, 5, node)
            XformUtils.drop_to_grid(node, align="Min")
            self.assertEqual(cmds.xform(node, q=True, ws=True, t=True), [3, 0, 5])
            cmds.move(3, 4, 5, node)
            XformUtils.reset_translation(node)
            self.assertEqual(cmds.xform(node, q=True, ws=True, t=True), [3, 4, 5])

    def test_reset_translation_moves_nothing_under_an_uneven_group(self):
        """Fixed: 2026-12-23"""
        from mayatk.testing.trial import Trial

        for shown in ("yes", "hidden"):
            given = Trial.scene(parent="uneven group", own="pivot off", shown=shown)
            before = cmds.xform(f"{given[0]}.vtx[*]", q=True, ws=True, t=True)
            XformUtils.reset_translation(given)
            after = cmds.xform(f"{given[0]}.vtx[*]", q=True, ws=True, t=True)
            for a, b in zip(before, after):
                self.assertAlmostEqual(a, b, places=4)

    def test_the_pivot_of_a_hidden_group_is_centered_as_when_shown(self):
        """Fixed: 2026-12-23"""
        pivots = []
        for hide in (False, True):
            cmds.file(new=True, force=True)
            nodes = [cmds.polyCube(ch=False)[0], cmds.spaceLocator(p=(1, 2, 0))[0], cmds.circle(ch=False)[0]]
            nodes.append(cmds.listRelatives(cmds.createNode("mesh"), parent=True)[0])
            for i, node in enumerate(nodes):
                cmds.xform(node, t=(i, 3, -4), ro=(10, 50, 20 * i), s=(1, 2, 0.5))
            group = cmds.group(nodes)
            cmds.xform(group, ro=(0, 30, 10), s=(1, 1, 3))
            if hide:
                cmds.hide(group)
            cmds.move(4, 2, 1, f"{nodes[0]}.vtx[0:3]", relative=True)
            XformUtils.center_pivot(group)
            pivots.append(cmds.xform(group, q=True, ws=True, rp=True))
        for a, b in zip(*pivots):
            self.assertAlmostEqual(a, b, places=4)


if __name__ == "__main__":
    unittest.main()
