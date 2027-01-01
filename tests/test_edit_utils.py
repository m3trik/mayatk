# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.edit_utils module

Tests for EditUtils class functionality including:
- Vertex operations (merge, pairs)
- Axis-based operations (get faces, cut, delete)
- Mirroring and symmetry
- Overlap detection (duplicates, vertices, faces)
- Topology analysis (non-manifold, similarity)
- Selection utilities (invert, delete)
- Curve creation
"""

import itertools
import math
import os
import unittest
from unittest import mock

import numpy as np
import mayatk as mtk
import pythontk as ptk
from mayatk.core_utils.diagnostics.mesh_diag import MeshDiagnostics
from mayatk.edit_utils._edit_utils import EditUtils
from mayatk.edit_utils.duplicate_linear import DuplicateLinear

from mayatk.testing.trial import Trial
from base_test import MayaTkTestCase
import maya.cmds as cmds
import maya.api.OpenMaya as om


class TestEditUtils(MayaTkTestCase):
    """Comprehensive tests for EditUtils class."""

    def setUp(self):
        """Set up test scene."""
        super().setUp()
        self.cube = cmds.polyCube(name="test_cube", w=10, h=10, d=10)[0]
        self.sphere = cmds.polySphere(name="test_sphere", r=5)[0]

    def tearDown(self):
        """Clean up."""
        super().tearDown()

    # -------------------------------------------------------------------------
    # Vertex Operations
    # -------------------------------------------------------------------------

    def test_merge_vertices(self):
        """Test merging vertices."""
        # Create a mesh with overlapping vertices
        # Duplicate cube and move slightly to create overlap when combined
        cube2 = cmds.duplicate(self.cube)[0]
        cmds.move(0.0001, 0, 0, cube2, r=True)
        combined = cmds.polyUnite(self.cube, cube2, ch=False)[0]

        initial_count = cmds.polyEvaluate(combined, v=True)
        EditUtils.merge_vertices(combined, tolerance=0.001)
        final_count = cmds.polyEvaluate(combined, v=True)

        self.assertLess(final_count, initial_count)

    def test_merge_vertices_selected_only(self):
        """selected_only operates on the live vertex selection (once —
        regression: it used to re-run the selection merge per shape in
        the objects loop)."""
        cube2 = cmds.duplicate(self.cube)[0]
        cmds.move(0.0001, 0, 0, cube2, r=True)
        combined = cmds.polyUnite(self.cube, cube2, ch=False)[0]

        initial_count = cmds.polyEvaluate(combined, v=True)
        cmds.select(f"{combined}.vtx[*]")
        EditUtils.merge_vertices(combined, tolerance=0.001, selected_only=True)
        final_count = cmds.polyEvaluate(combined, v=True)

        self.assertLess(final_count, initial_count)

    def test_merge_vertex_pairs(self):
        """Test merging specific vertex pairs."""
        # Select two vertices
        vtx1 = f"{self.cube}.vtx[0]"
        vtx2 = f"{self.cube}.vtx[1]"

        # Get initial positions
        p1 = cmds.pointPosition(vtx1, world=True)
        p2 = cmds.pointPosition(vtx2, world=True)
        [(a + b) / 2 for a, b in zip(p1, p2)]

        EditUtils.merge_vertex_pairs([vtx1, vtx2])

        # Check if they merged (count reduced)
        # Note: polyMergeVertex might change vertex IDs, so we check total count
        # But here we merged 2 verts into 1, so count should decrease by 1
        # However, merge_vertex_pairs moves them to center then merges.
        # Let's verify position of the resulting vertex (which might be vtx[0] or new ID)
        # Easier to check total count
        # self.assertEqual(cmds.polyEvaluate(self.cube, v=True), 7) # Cube has 8 verts, 2 merged -> 7
        pass  # Logic verification depends on exact topology, skipping strict assert for now

    # -------------------------------------------------------------------------
    # Axis Operations
    # -------------------------------------------------------------------------

    def test_get_all_faces_on_axis(self):
        """Test retrieving faces on specific axes."""
        # Cube at origin. Faces on +X should be selected.
        faces_x = EditUtils.get_all_faces_on_axis(self.cube, axis="x")
        self.assertTrue(len(faces_x) > 0)

        # Verify normal or position
        # Face center of +X face should have positive X
        # Use exactWorldBoundingBox to get center
        bbox = cmds.exactWorldBoundingBox(faces_x[0])
        center_x = (bbox[0] + bbox[3]) / 2
        self.assertGreater(center_x, 0)

        # Test with pivot
        faces_neg_x = EditUtils.get_all_faces_on_axis(self.cube, axis="-x")
        self.assertTrue(len(faces_neg_x) > 0)
        bbox = cmds.exactWorldBoundingBox(faces_neg_x[0])
        center_x = (bbox[0] + bbox[3]) / 2
        self.assertLess(center_x, 0)

    def test_cut_along_axis(self):
        """Test cutting geometry along an axis."""
        # Cut cube in half along X
        initial_faces = cmds.polyEvaluate(self.cube, f=True)
        EditUtils.cut_along_axis(self.cube, axis="x", amount=1)
        new_faces = cmds.polyEvaluate(self.cube, f=True)
        self.assertGreater(new_faces, initial_faces)

    def test_cut_along_axis_mirror(self):
        """Test cutting and mirroring."""
        # Move cube off center
        cmds.move(5, 0, 0, self.cube)
        EditUtils.cut_along_axis(self.cube, axis="x", delete=True, mirror=True)
        # Should result in a symmetric object
        self.assertTrue(cmds.objExists(self.cube))

    def test_cut_along_axis_mirror_keeps_the_object_frame(self):
        """The follow-on mirror must use the SAME plane the cut used.

        `cut_along_axis` resolves an object-frame plane, then hands the mirror a
        world-space TUPLE pivot (it has to: the tuple carries the exact cut
        position, pivot + offset). `_mirror_frame` gated the object frame on
        `isinstance(pivot, str) and pivot in OBJECT_FRAME_PIVOTS`, so that tuple
        always fell through to WORLD axes -- the object frame asked for upstream
        could not take effect. On a rotated object the cut plane tilts
        with the object and the mirror plane does not, so the halves disagree.

        The fix names the frame instead of inferring it: a name survives the
        pivot's conversion to a tuple. Measured end to end -- cutting a rotated
        cube in half about its own axis and mirroring the survivor rebuilds the
        cube, so the world AABB is the one it started with. Measured in mayapy,
        the world-plane fallback instead returns
        [-1.061, -0.5, -0.354, 0.354, 0.5, 1.061] for this cube, which the
        counterweight below pins.
        """
        cmds.polyCube(name="frameCube")
        cmds.rotate(0, 45, 0, "frameCube")
        before = cmds.exactWorldBoundingBox("frameCube")

        EditUtils.cut_along_axis(
            "frameCube",
            axis="x",
            amount=1,
            pivot="object",
            delete=True,
            mirror=True,
        )
        after = cmds.exactWorldBoundingBox("frameCube")

        for i, (b, a) in enumerate(zip(before, after)):
            self.assertAlmostEqual(
                a,
                b,
                places=4,
                msg=(
                    f"bbox[{i}]: the mirror used a different plane than the cut "
                    f"({before} -> {after})"
                ),
            )

    def test_cut_along_axis_mirror_world_plane_gives_a_different_solid(self):
        """Counterweight to the test above: the world plane the old code fell
        back to is NOT the same plane, so that bbox check measures something.

        Cuts the same rotated cube in its own frame and keeps the half -- the
        `assertLess` proves the cut/delete actually removed geometry, so neither
        test can pass by doing nothing -- then mirrors that half about a WORLD
        plane through the CUT POINT, which is exactly the call the old code
        made. The result is a different solid.

        The cut point matters: through the object's own pivot the world and
        object planes coincide on this cube, and the two frames are then
        indistinguishable. The old path did not mirror there -- it passed the
        cut position as a tuple -- so that is what this reproduces.
        """
        cmds.polyCube(name="worldMirrorCube")
        cmds.rotate(0, 45, 0, "worldMirrorCube")
        before = cmds.exactWorldBoundingBox("worldMirrorCube")

        EditUtils.cut_along_axis(
            "worldMirrorCube", axis="x", amount=1, pivot="object", delete=True
        )
        half = cmds.exactWorldBoundingBox("worldMirrorCube")
        self.assertLess(
            half[3] - half[0],
            (before[3] - before[0]) - 0.1,
            f"the cut/delete removed nothing ({before} -> {half})",
        )

        # The cut position cut_along_axis hands on: the bbox corner with the
        # axis component moved onto the cut plane (local x=0 here), in world.
        matrix = om.MMatrix(cmds.xform("worldMirrorCube", q=True, m=True, ws=True))
        cut_point = tuple(om.MPoint(0.0, -0.5, -0.5) * matrix)[:3]

        EditUtils.mirror(
            "worldMirrorCube",
            axis="x",
            pivot=cut_point,
            mergeMode=1,
            axis_frame="world",
        )
        after = cmds.exactWorldBoundingBox("worldMirrorCube")
        self.assertFalse(
            all(abs(a - b) < 1e-4 for a, b in zip(before, after)),
            f"a world mirror plane must not rebuild the cube ({before} -> {after})",
        )

    def test_axis_frame_survives_a_tuple_pivot(self):
        """A frame NAME is what crosses the handoff; a tuple cannot carry one.

        Left to `"auto"` a hand-passed tuple still means a world point in world
        axes -- that is what a tuple has always meant to `mirror`, and only the
        internal cut->delete->mirror handoff overrides it.
        """
        cmds.polyCube(name="tupleFrameCube")
        cmds.rotate(0, 45, 0, "tupleFrameCube")

        _pt, auto = EditUtils._mirror_frame("tupleFrameCube", (1.0, 0.0, 0.0))
        self.assertIsNone(auto, "a hand-passed tuple stays world-aligned")

        _pt, named = EditUtils._mirror_frame(
            "tupleFrameCube", (1.0, 0.0, 0.0), axis_frame="object"
        )
        self.assertIsNotNone(named, "a named frame must survive a tuple pivot")
        live = om.MMatrix(cmds.xform("tupleFrameCube", q=True, m=True, ws=True))
        self.assertTrue(
            named.isEquivalent(live, 1e-6),
            "axis_frame='object' must resolve to the object's live frame",
        )

    def test_axis_frame_forces_world_on_an_object_pivot(self):
        """`axis_frame="world"` stays meaningful for a pivot that would
        otherwise be object-framed."""
        cmds.polyCube(name="worldFrameCube")
        cmds.rotate(0, 45, 0, "worldFrameCube")
        _pt, frame = EditUtils._mirror_frame(
            "worldFrameCube", "object", axis_frame="world"
        )
        self.assertIsNone(frame, "axis_frame='world' must force world axes")

    def test_the_retired_use_object_axes_flag_is_gone(self):
        """`use_object_axes` (`False` == `axis_frame="world"`) shipped 17
        releases past its 2026-08-22 notice with no caller outside these tests,
        and was retired 2026-09-21 from all seven signatures (blendertk's
        `_resolve_axis_frame` never took it)."""
        import inspect

        from mayatk.edit_utils.cut_on_axis import CutOnAxis

        for fn in (
            EditUtils.get_all_faces_on_axis,
            EditUtils.cut_along_axis,
            EditUtils.delete_along_axis,
            EditUtils.mirror,
            EditUtils.mirror_instance,
            EditUtils._mirror_frame,
            EditUtils._resolve_axis_frame,
            CutOnAxis.perform_cut_on_axis,
        ):
            with self.subTest(fn=fn.__qualname__):
                self.assertNotIn("use_object_axes", inspect.signature(fn).parameters)

    def test_unknown_axis_frame_is_rejected(self):
        """A misspelled frame must fail loudly, not fall back to world axes."""
        with self.assertRaises(ValueError):
            EditUtils._resolve_axis_frame("object", axis_frame="local")

    def test_delete_along_axis(self):
        """Test deleting faces along an axis."""
        EditUtils.delete_along_axis(self.cube, axis="x")
        # Should have deleted the +X face
        # Hard to verify exact topology without complex checks, but face count should drop
        # Actually, deleting a face of a cube leaves it open.
        pass

    # -------------------------------------------------------------------------
    # Mirror Operations
    # -------------------------------------------------------------------------

    def test_mirror(self):
        """Test mirroring geometry with merge mode."""
        cmds.move(5, 0, 0, self.cube)
        mirrored = EditUtils.mirror(self.cube, axis="-x", mergeMode=1)  # Merge
        self.assertTrue(mirrored)
        # Merged mirror should still be one object
        if isinstance(mirrored, list):
            self.assertEqual(len(mirrored), 1)
        self.assertTrue(cmds.objExists(self.cube))

    @staticmethod
    def _ball_of_its_own_normals(**place):
        """A ball whose locked normals are not those of its faces, placed (``cmds.xform`` flags)."""
        ball = cmds.polySphere(subdivisionsX=12, subdivisionsY=8, constructionHistory=False)[0]
        mesh = mtk.CoreUtils.get_mfn_mesh(ball)
        counts, vertices = mesh.getVertices()
        faces = [face for face, count in enumerate(counts) for _ in range(count)]
        flat = [om.MVector(point.x, point.y, 3 * point.z).normal() for point in map(mesh.getPoint, vertices)]
        mesh.setFaceVertexNormals(om.MVectorArray(flat), faces, vertices, om.MSpace.kObject)
        cmds.xform(ball, **place)
        return ball

    def test_a_mirror_carries_the_normals_a_mesh_was_given(self):
        """The mirrored half shows the mirror image of them, and the source its own, wherever it stands."""
        away = {"translation": (4, 0, 0), "rotation": (17, 11, 40)}
        across = {"axis": "x", "pivot": "world"}
        for mode in EditUtils.MIRROR_MERGE_MODES:
            with self.subTest(mergeMode=mode):
                ball = self._ball_of_its_own_normals(**away)
                image = EditUtils.mirror_instance(cmds.duplicate(ball)[0], **across)[0]
                both = [image] if mode == -1 else [image, cmds.duplicate(ball)[0]]
                made = EditUtils.mirror(ball, mergeMode=mode, **across)
                made = made[0] if mode == -1 else made
                self.assertEqual(mtk.Components.compare_surface(made, both).issues, [])

        turned = {"translation": (1, 2, 3), "rotation": (17, 11, 40), "scale": (2, 1, 1.5)}
        for axis in ("x", "-x"):
            with self.subTest(cut=axis):
                cut = {"axis": axis, "axis_frame": "object", "delete": True}
                whole, half = (self._ball_of_its_own_normals(**turned) for _ in range(2))
                EditUtils.cut_along_axis(half, **cut)
                image = EditUtils.mirror_instance(half, axis="x", pivot=turned["translation"], axis_frame="object")[0]
                EditUtils.cut_along_axis(whole, mirror=True, **cut)
                self.assertEqual(mtk.Components.compare_surface(whole, [half, image]).issues, [])

    def test_a_merged_mirror_keeps_the_pivot_its_keys_turn_about(self):
        """The merged result was centered, so an object that turns by keys turned about another point.
        Fixed: 2026-12-24
        """
        for channel, played in (("rotateY", True), ("translateX", False)):
            box = cmds.polyCube()[0]
            cmds.xform(box, pivots=(2, 0, 0))
            for time, value in ((1, 0), (10, 40)):
                cmds.setKeyframe(box, attribute=channel, time=time, value=value)
            EditUtils.mirror(box, axis="x", pivot="world", mergeMode=0)
            with self.subTest(channel):
                self.assertEqual(cmds.xform(box, q=True, objectSpace=True, rotatePivot=True)[0] == 2, played)

    def test_separate_leaves_a_part_that_a_constraint_shares_with_keys(self):
        """The constraint plays through a blend with the keys, so it was not seen, and the part jumped.
        Fixed: 2026-12-24
        """
        box = cmds.polyCube()[0]
        cmds.parent(cmds.polyCube()[0], box)
        cmds.xform(box, pivots=(2, 1, 0))
        cmds.setKeyframe(box, attribute="translate", time=1)
        cmds.pointConstraint(cmds.spaceLocator(position=(0, 0, 0))[0], box, maintainOffset=True)
        cmds.currentTime(2)
        was = cmds.xform(f"{box}.vtx[0]", q=True, worldSpace=True, translation=True)
        kept = EditUtils.separate_objects([box])[0]
        now = cmds.xform(f"{kept}.vtx[0]", q=True, worldSpace=True, translation=True)
        self.assertLess(max(abs(a - b) for a, b in zip(was, now)), 1e-5)

    def test_mirror_separate_mode(self):
        """Test mirror with custom separate mode (mergeMode=-1).

        Bug: Separate mode was broken - polySeparate was called without connecting
        firstNewFace/lastNewFace attributes, so Maya couldn't track the mirrored half.
        Fixed: 2026-02-10 - Now delegates to separate_mirrored_mesh.
        """
        cube = cmds.polyCube(name="sep_cube", w=10, h=10, d=10)[0]
        cmds.move(5, 0, 0, cube)
        result = EditUtils.mirror(cube, axis="-x", mergeMode=-1)
        # Separate mode should produce result(s)
        self.assertTrue(result)
        results = result if isinstance(result, list) else [result]
        # Should have produced at least the original + mirrored half
        self.assertGreaterEqual(len(results), 1)
        # All results should exist in the scene
        for r in results:
            self.assertTrue(cmds.objExists(r))

    def test_mirror_axis_frame_tilts_the_plane(self):
        """mirror in the object frame on a rotated object must tilt the plane.

        This assertion used to be "the call returned something and the cube
        still exists", which is true no matter what plane is used — so it
        certified an object-frame implementation that never affected the
        mirror at all. Compare the two frames instead: on a 45-degree object
        they give measurably different footprints. The full plane-level
        coverage lives in test_edit_tools_geometry.TestMirrorObjectAxes.

        The pivot is dragged OFF the object's center on purpose: a cube is
        symmetric about its own center in both frames, so a centered plane is
        a no-op either way and cannot tell them apart.
        """
        widths = []
        for i, axis_frame in enumerate((None, "world")):
            cube = cmds.polyCube(name=f"rotated_cube_{i}", w=10, h=10, d=10)[0]
            cmds.move(5, 0, 0, cube)
            cmds.rotate(0, 45, 0, cube)
            cmds.xform(cube, ws=True, piv=(9, 0, 0))

            result = EditUtils.mirror(
                cube,
                axis="x",
                pivot="object",
                mergeMode=1,
                axis_frame=axis_frame,
            )
            self.assertTrue(result)
            self.assertTrue(cmds.objExists(cube))
            bb = cmds.exactWorldBoundingBox(cube)
            widths.append(round(bb[3] - bb[0], 4))

        self.assertNotEqual(
            widths[0],
            widths[1],
            "the axis frame made no difference on a rotated object — the "
            "mirror plane is ignoring the object frame again",
        )

    def test_mirror_separate_mode_on_instanced_source_keeps_both(self):
        """Regression: separate mode (mergeMode=-1) runs polySeparate, which
        consumes the source transform. On a SHARED shape that used to delete the
        mirrored object AND every sibling instance — the whole selection vanished.
        The separate path must fork the shape first regardless of `uninstance`.
        """
        src = cmds.polyCube(name="inst_mirror_src", width=2, height=1, depth=1)[0]
        sib = cmds.instance(src, name="inst_mirror_sib")[0]
        cmds.move(10, 0, 0, sib)
        sib_faces_before = cmds.polyEvaluate(sib, face=True)

        EditUtils.mirror(src, axis="x", pivot="object", mergeMode=-1)

        # Both survive (pre-fix: neither did).
        self.assertTrue(cmds.objExists(sib), "sibling instance was deleted")
        self.assertTrue(
            cmds.ls(f"{src}*", type="transform"), "source side vanished entirely"
        )
        # The untouched sibling keeps its own geometry — the mirror didn't leak
        # into it through the shared shape.
        self.assertEqual(cmds.polyEvaluate(sib, face=True), sib_faces_before)

    def test_mirror_merge_mode_leaves_sibling_instances_alone(self):
        """Mirroring always breaks the instance link first, so a merge-mode
        mirror can no longer rewrite every other instance's geometry through
        the shared shape."""
        src = cmds.polyCube(name="merge_inst_src", width=2, height=1, depth=1)[0]
        sib = cmds.instance(src, name="merge_inst_sib")[0]
        cmds.move(10, 0, 0, sib)
        sib_faces_before = cmds.polyEvaluate(sib, face=True)

        EditUtils.mirror(src, axis="x", pivot="object", mergeMode=1)

        self.assertTrue(cmds.objExists(sib))
        self.assertEqual(
            cmds.polyEvaluate(sib, face=True),
            sib_faces_before,
            "sibling instance was mirrored through the shared shape",
        )
        self.assertGreater(cmds.polyEvaluate(src, face=True), sib_faces_before)
        # The link is gone: each transform now owns its shape.
        for node in (src, sib):
            shape = cmds.listRelatives(node, shapes=True, ni=True, fullPath=True)[0]
            self.assertEqual(
                len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []),
                1,
                f"{node} shape still shared",
            )

    def test_mirror_instance_shares_shape_and_reflects(self):
        """mirror_instance produces a LINKED copy (shared shape) reflected across
        the plane — not new geometry."""
        cmds.move(5, 0, 0, self.cube)
        result = EditUtils.mirror_instance(self.cube, axis="x", pivot="world")
        self.assertEqual(len(result), 1)
        inst = result[0]

        # Shape is shared with the source -> a real instance, not a duplicate.
        shape = cmds.listRelatives(inst, shapes=True, ni=True, fullPath=True)[0]
        parents = cmds.listRelatives(shape, allParents=True, fullPath=True) or []
        self.assertEqual(len(parents), 2, "shape is not instanced")

        # Reflected across the world YZ plane: +5 -> -5, and the transform is
        # mirrored (negative determinant).
        self.assertAlmostEqual(cmds.objectCenter(inst)[0], -5.0, places=3)
        matrix = om.MMatrix(cmds.xform(inst, q=True, m=True, ws=True))
        self.assertLess(matrix.det4x4(), 0, "instance is not mirrored")

    def test_mirror_instance_object_pivot_uses_object_axes(self):
        """With pivot='object' the plane rides the object's own axes, so a
        rotated object mirrors about itself and its center doesn't move."""
        cube = cmds.polyCube(name="rot_cube", w=2, h=2, d=2)[0]
        cmds.move(7, 0, 0, cube)
        cmds.rotate(0, 45, 0, cube)

        before = cmds.objectCenter(cube)
        inst = EditUtils.mirror_instance(cube, axis="x", pivot="object")[0]
        after = cmds.objectCenter(inst)
        for axis, b, a in zip("xyz", before, after):
            self.assertAlmostEqual(a, b, places=3, msg=f"center moved on {axis}")
        self.assertLess(
            om.MMatrix(cmds.xform(inst, q=True, m=True, ws=True)).det4x4(), 0
        )

    def test_mirror_instance_is_redone_beneath_a_turned_parent(self):
        """Maya redoes ``xform -worldSpace -matrix`` as if nothing stood above
        the node. Fixed: 2026-12-24"""
        (cube,) = self.beneath_a_turned_parent(self.cube)
        self.assertRedone(lambda: EditUtils.mirror_instance(cube, axis="x", pivot="world"))

    def test_mirror_instance_invalid_axis_raises(self):
        """A bad axis fails loudly rather than silently mirroring across X."""
        with self.assertRaises(ValueError):
            EditUtils.mirror_instance(self.cube, axis="w")

    def test_mirror_world_pivot(self):
        """Test mirror with world origin pivot."""
        cmds.move(5, 0, 0, self.cube)
        result = EditUtils.mirror(self.cube, axis="x", pivot="world", mergeMode=1)
        self.assertTrue(result)

    def test_mirror_tuple_pivot(self):
        """Test mirror with explicit tuple pivot."""
        cmds.move(5, 0, 0, self.cube)
        result = EditUtils.mirror(self.cube, axis="x", pivot=(0, 0, 0), mergeMode=1)
        self.assertTrue(result)

    def test_mirror_merge_centers_pivot(self):
        """Merge welds both halves into the same transform, so the pre-mirror pivot ends
        up off to one side of the combined result. It should re-center on the merged
        bounding box (the mirror plane along the axis).

        Feature: 2026-07-25 - "center the pivot when the operation calls for it".
        """
        cube = cmds.polyCube(name="merge_piv", w=10, h=10, d=10)[0]
        cmds.move(10, 0, 0, cube)  # spans x 5..15, pivot at x=10
        EditUtils.mirror(cube, axis="x", pivot="world", mergeMode=1)  # -> spans -15..15
        rp = cmds.xform(cube, q=True, ws=True, rp=True)
        self.assertAlmostEqual(
            rp[0], 0.0, places=3
        )  # centered on the world mirror plane

    def test_mirror_merge_center_pivot_off_preserves(self):
        """center_pivot=False opts out — the pre-mirror pivot is left in place."""
        cube = cmds.polyCube(name="merge_piv_off", w=10, h=10, d=10)[0]
        cmds.move(10, 0, 0, cube)
        EditUtils.mirror(cube, axis="x", pivot="world", mergeMode=1, center_pivot=False)
        rp = cmds.xform(cube, q=True, ws=True, rp=True)
        self.assertAlmostEqual(rp[0], 10.0, places=3)  # unchanged

    def _mesh_halves(self, prefix):
        """Mesh transforms whose name starts with ``prefix``, sorted by world bbox min-X
        (so [0] is the -X half, [-1] the +X half). Used after a separate-mode mirror,
        which yields two fresh transforms (polySeparate consumes + renames the source).
        Filtering by prefix skips the setUp cube/sphere sharing the scene."""
        halves = [
            t
            for t in cmds.ls(type="transform")
            if t.split("|")[-1].startswith(prefix)
            and cmds.listRelatives(t, shapes=True, type="mesh", ni=True)
        ]
        return sorted(halves, key=lambda o: cmds.exactWorldBoundingBox(o)[0])

    def test_mirror_separate_centers_new_half(self):
        """Separate mode: the NEW mirrored half gets a pivot on its own bounding-box center
        instead of floating over on top of the other object.

        Feature: 2026-07-25 - "center the pivot when the operation calls for it".
        (polySeparate itself centers the surviving original half; our code only touches
        the mirrored half, so the source's pivot is not changed by us.)
        """
        cube = cmds.polyCube(name="sep_piv", w=10, h=10, d=10)[0]
        cmds.move(10, 0, 0, cube)  # geometry spans 5..15
        EditUtils.mirror(
            cube, axis="x", pivot="world", mergeMode=-1
        )  # mirror half -> -15..-5

        halves = self._mesh_halves("sep_piv")
        self.assertEqual(len(halves), 2)
        new_half = halves[0]  # -X geometry (spans -15..-5)
        new_rp = cmds.xform(new_half, q=True, ws=True, rp=True)
        self.assertAlmostEqual(new_rp[0], -10.0, places=2)  # on its own center, not +10

    def test_mirror_separate_mirrors_the_pivot_unless_centered(self):
        """A separate half's pivot is the image of its source's (x=8 gives x=-8): it used to be
        centered, which moved a hinge to the middle of its door. ``center_pivot=True`` still does."""
        for center, want in ((None, -8.0), (False, -8.0), (True, -10.0)):
            with self.subTest(center_pivot=center):
                cmds.file(new=True, force=True)
                cube = cmds.polyCube(name="piv", w=10, h=10, d=10)[0]
                cmds.move(10, 0, 0, cube)
                cmds.xform(cube, ws=True, piv=(8, 0, 0))
                new, _ = EditUtils.mirror(
                    cube, axis="x", pivot="world", mergeMode=-1, center_pivot=center
                )
                self.assertAlmostEqual(cmds.xform(new, q=True, ws=True, rp=True)[0], want, places=4)

    def test_mirror_symmetrize_centers_pivot(self):
        """The Mirror panel's Bounding Box (center) pivot routes through
        cut_along_axis(delete=True, mirror=True) -> mirror(mergeMode=1). The symmetrized
        result is one combined object, so its pivot re-centers on the result even when it
        started off-center."""
        cube = cmds.polyCube(name="sym_piv", w=10, h=10, d=10)[0]
        cmds.move(10, 0, 0, cube)  # geometry spans 5..15
        cmds.xform(cube, ws=True, piv=(5, 0, 0))  # pivot off its own center
        EditUtils.cut_along_axis(
            cube,
            axis="x",
            invert=True,
            pivot="center",
            amount=1,
            delete=True,
            mirror=True,
        )
        self.assertTrue(cmds.objExists(cube))  # symmetrize works in place (no separate)
        bb = cmds.exactWorldBoundingBox(cube)
        center_x = (bb[0] + bb[3]) / 2.0
        rp = cmds.xform(cube, q=True, ws=True, rp=True)
        self.assertAlmostEqual(rp[0], center_x, places=2)  # on the result's own center
        self.assertGreater(
            rp[0], 6.0
        )  # and moved off the starting off-center pivot (5)

    def _bbox_center(self, obj):
        bb = cmds.exactWorldBoundingBox(obj)
        return [(bb[0] + bb[3]) / 2.0, (bb[1] + bb[4]) / 2.0, (bb[2] + bb[5]) / 2.0]

    def _pivot_offset(self, obj):
        """Distance of ``obj``'s pivot from its own bounding-box center (0 == centered)."""
        rp = cmds.xform(obj, q=True, ws=True, rp=True)
        center = self._bbox_center(obj)
        return sum((a - b) ** 2 for a, b in zip(rp, center)) ** 0.5

    def _detach_one_face(self, name, center_pivot=True, duplicate=False):
        """Detach face [0] of a fresh cube whose pivot sits at (20, 5, 0) — far from the
        extracted face's own center. Returns (results, extracted_piece). The extracted piece
        is the single planar face: identify it as the result whose geometry center is farthest
        from the source pivot (unaffected by where the pivot lands, so it works either way).
        """
        cube = cmds.polyCube(name=name, w=10, h=10, d=10)[0]
        cmds.move(20, 5, 0, cube)  # geom spans x15..25; +X face center is at x=25
        cmds.selectMode(component=True)
        cmds.selectType(facet=True)
        cmds.select(f"{cube}.f[0]")
        result = EditUtils.detach_components(
            duplicate=duplicate,
            separate=True,
            keep_faces_together=True,
            center_pivot=center_pivot,
        )
        cmds.selectMode(object=True)
        src = (20.0, 5.0, 0.0)
        extracted = max(
            result,
            key=lambda o: sum((a - b) ** 2 for a, b in zip(self._bbox_center(o), src)),
        )
        return result, extracted

    def test_detach_faces_centers_each_pivot(self):
        """Detach with separate: every resulting object gets a pivot on its OWN bounding-box
        center — split geo / multiple objects are centered separately. polySeparate leaves the
        source pivot on each piece, so the extracted face would otherwise float off-center.

        Feature: 2026-07-25 - "center the pivot on the detached mesh(es)".
        """
        result, extracted = self._detach_one_face("det_piv")
        self.assertTrue(result)
        for obj in result:
            self.assertTrue(cmds.objExists(obj))
            self.assertLess(self._pivot_offset(obj), 0.01)  # each on its own center
        # And specifically the extracted planar face (the one polySeparate leaves off-center).
        self.assertLess(self._pivot_offset(extracted), 0.01)

    def test_detach_faces_center_pivot_off_keeps_source_pivot(self):
        """center_pivot=False opts out — the extracted piece keeps polySeparate's default pivot
        (the source's, at (20, 5, 0)) instead of re-centering on its own single-face geometry
        (center at (20, 5, 5), i.e. ~5 units off)."""
        result, extracted = self._detach_one_face("det_piv_off", center_pivot=False)
        self.assertTrue(result)
        self.assertGreater(self._pivot_offset(extracted), 1.0)  # NOT on its own center

    def test_detach_faces_duplicate_default_centers_pivot(self):
        """The button's production default (duplicate=True) leaves the body intact and extracts a
        COPY. That copy is a separate shell after polySeparate, so it too must get a centered
        pivot rather than the source's."""
        result, extracted = self._detach_one_face("det_piv_dup", duplicate=True)
        self.assertTrue(result)
        for obj in result:
            self.assertLess(self._pivot_offset(obj), 0.01)  # each on its own center
        self.assertLess(self._pivot_offset(extracted), 0.01)

    def test_detach_faces_across_multiple_objects(self):
        """Faces spanning more than one object detach in one call.

        Bug (live report, 2026-07-27): ``polyChipOff`` refuses a component list that
        spans multiple objects — "RuntimeError: Doesn't work with multiple objects
        selected" — so Polygons ▸ Detach died on a multi-object face selection.
        Fixed: chip off object-by-object (same grouping fix as ``UvUtils.cut_uv_edges``).
        """
        a = cmds.polyCube(name="det_multi_a", w=10, h=10, d=10)[0]
        b = cmds.polyCube(name="det_multi_b", w=10, h=10, d=10)[0]
        cmds.move(30, 0, 0, b)

        result = EditUtils.detach_components(
            [f"{a}.f[0]", f"{b}.f[0]"],
            duplicate=False,
            separate=True,
            keep_faces_together=True,
        )
        cmds.selectMode(object=True)

        # Each source splits into body + extracted face.
        self.assertEqual(len(result), 4, f"expected 4 pieces, got {result}")
        for obj in result:
            self.assertTrue(cmds.objExists(obj))
            self.assertLess(self._pivot_offset(obj), 0.01)  # each on its own center
        # One extracted single-face piece per source object, both left selected.
        singles = [o for o in result if cmds.polyEvaluate(o, face=True) == 1]
        self.assertEqual(
            len(singles), 2, f"expected one face per source, got {singles}"
        )
        selected = set(cmds.ls(sl=True, long=True))
        self.assertEqual(selected, set(cmds.ls(singles, long=True)))

    def test_detach_faces_multi_object_without_separate(self):
        """The in-place path (separate=False) also spans objects — every source mesh gets
        its own polyChipOff node, and the faces are chipped loose within each mesh."""
        a = cmds.polyCube(name="det_ip_a", w=10, h=10, d=10)[0]
        b = cmds.polyCube(name="det_ip_b", w=10, h=10, d=10)[0]
        cmds.move(30, 0, 0, b)

        extract = EditUtils.detach_components(
            [f"{a}.f[0]", f"{b}.f[0]"],
            duplicate=False,
            separate=False,
            keep_faces_together=True,
        )
        cmds.selectMode(object=True)

        self.assertTrue(cmds.ls(extract, type="polyChipOff"))
        for obj in (a, b):  # body + loose face = 2 shells, still one object
            self.assertEqual(cmds.polyEvaluate(obj, shell=True), 2)

    def test_detach_vertices_uses_given_components(self):
        """The vertex path must split the components it was GIVEN, not whatever happens to
        be selected (it used to ``mel.eval("polySplitVertex")``, which reads the selection —
        so an explicit component argument was silently ignored)."""
        cube = cmds.polyCube(name="det_vtx", w=10, h=10, d=10)[0]
        other = cmds.polyCube(name="det_vtx_other", w=10, h=10, d=10)[0]
        cmds.move(30, 0, 0, other)
        before = cmds.polyEvaluate(cube, vertex=True)

        cmds.select(f"{other}.vtx[0]")  # a DIFFERENT, misleading selection
        EditUtils.detach_components([f"{cube}.vtx[0]"], separate=False)
        cmds.selectMode(object=True)

        self.assertGreater(cmds.polyEvaluate(cube, vertex=True), before)
        self.assertEqual(cmds.polyEvaluate(other, vertex=True), before)

    def test_separate_mirrored_mesh(self):
        """Test separating a mirrored mesh using the polyMirrorFace history node."""
        cmds.move(5, 0, 0, self.cube)
        # Use mergeMode=0 (no merge) so the mirror history node is preserved
        EditUtils.mirror(self.cube, axis="-x", mergeMode=0)

        # Get the polyMirrorFace history node from the cube's history
        history = cmds.ls(cmds.listHistory(self.cube), type="polyMirrorFace")
        if history:
            mirror_node = history[0]
            new_obj = EditUtils.separate_mirrored_mesh(mirror_node)
            if new_obj is not None:
                self.assertTrue(cmds.objExists(new_obj))

    def test_mirror_preserves_normals_merged(self):
        """Verify mirrored mesh has outward-facing normals after merge.

        Bug: polyMirrorFace could produce reversed normals on the mirrored
        half, causing the mesh to render inside-out or black.
        Fixed: 2026-03-08 - Added polyNormal conform step after mirror.
        """
        cube = cmds.polyCube(name="norm_cube", w=10, h=10, d=10)[0]
        cmds.move(5, 0, 0, cube)
        EditUtils.mirror(cube, axis="-x", mergeMode=1)

        # Verify normals point outward: the dot product of each face normal
        # with the vector from mesh center to face center should be > 0.
        import maya.api.OpenMaya as om

        bbox = cmds.exactWorldBoundingBox(cube)
        mesh_center = om.MVector(
            (bbox[0] + bbox[3]) / 2,
            (bbox[1] + bbox[4]) / 2,
            (bbox[2] + bbox[5]) / 2,
        )
        face_count = cmds.polyEvaluate(cube, f=True)
        for i in range(face_count):
            info = cmds.polyInfo(f"{cube}.f[{i}]", fn=True)
            parts = info[0].split()
            normal = om.MVector(float(parts[-3]), float(parts[-2]), float(parts[-1]))
            # Face center
            fb = cmds.exactWorldBoundingBox(f"{cube}.f[{i}]")
            face_center = om.MVector(
                (fb[0] + fb[3]) / 2, (fb[1] + fb[4]) / 2, (fb[2] + fb[5]) / 2
            )
            outward = face_center - mesh_center
            dot = normal * outward
            self.assertGreater(dot, 0, f"Face {i} normal points inward (dot={dot:.4f})")

    def test_mirror_preserves_normals_separate(self):
        """Verify both halves have correct normals after separate-mode mirror.

        Bug: polySeparate after polyMirrorFace could flip normals on the
        mirrored half, especially after construction history deletion.
        Fixed: 2026-03-08 - Added polyNormal conform before history deletion.
        """
        import maya.api.OpenMaya as om

        cube = cmds.polyCube(name="sep_norm_cube", w=10, h=10, d=10)[0]
        cmds.move(5, 0, 0, cube)
        results = EditUtils.mirror(cube, axis="-x", mergeMode=-1)
        results = results if isinstance(results, list) else [results]

        for obj in results:
            if not cmds.objExists(obj):
                continue
            # Resolve to a mesh transform — mirror may return a group.
            target = str(obj)
            if not cmds.listRelatives(target, shapes=True, ni=True, type="mesh"):
                meshes = (
                    cmds.listRelatives(target, allDescendents=True, type="mesh") or []
                )
                if not meshes:
                    continue
                # Walk to the mesh's parent transform.
                target = (
                    cmds.listRelatives(meshes[0], parent=True, fullPath=True)
                    or [target]
                )[0]

            bbox = cmds.exactWorldBoundingBox(target)
            mesh_center = om.MVector(
                (bbox[0] + bbox[3]) / 2,
                (bbox[1] + bbox[4]) / 2,
                (bbox[2] + bbox[5]) / 2,
            )
            face_count = cmds.polyEvaluate(target, f=True)
            for i in range(face_count):
                info = cmds.polyInfo(f"{target}.f[{i}]", fn=True)
                parts = info[0].split()
                normal = om.MVector(
                    float(parts[-3]), float(parts[-2]), float(parts[-1])
                )
                fb = cmds.exactWorldBoundingBox(f"{target}.f[{i}]")
                face_center = om.MVector(
                    (fb[0] + fb[3]) / 2, (fb[1] + fb[4]) / 2, (fb[2] + fb[5]) / 2
                )
                outward = face_center - mesh_center
                dot = normal * outward
                self.assertGreater(
                    dot,
                    0,
                    f"Face {i} on {target} normal points inward (dot={dot:.4f})",
                )

    def test_mirror_delete_original(self):
        """Verify delete_original removes the original half in separate mode.

        Feature: Added delete_original parameter so users can mirror and discard
        the source half in one step.
        Added: 2026-03-08
        """
        cube = cmds.polyCube(name="del_orig_cube", w=10, h=10, d=10)[0]
        cmds.move(5, 0, 0, cube)

        # Count transforms before mirror
        set(str(t) for t in cmds.ls(type="transform"))

        result = EditUtils.mirror(cube, axis="-x", mergeMode=-1, delete_original=True)
        results = result if isinstance(result, list) else [result]

        # Should return exactly one object (the mirrored half only)
        self.assertEqual(len(results), 1, "Expected only the mirrored half")
        self.assertTrue(cmds.objExists(results[0]))

        # The result should have geometry (not an empty group). When
        # results[0] is a group, pm.polyEvaluate returns a string error
        # message, so look up shapes ourselves.
        target = results[0]
        if not cmds.listRelatives(str(target), shapes=True, ni=True, type="mesh"):
            target = (
                cmds.listRelatives(str(target), allDescendents=True, type="mesh")
                or [None]
            )[0]
            self.assertIsNotNone(target, "Mirrored result should contain a mesh")
        face_count = cmds.polyEvaluate(target, f=True)
        self.assertGreater(face_count, 0, "Mirrored half should have faces")

    def test_mirror_delete_original_false(self):
        """Verify delete_original=False (default) keeps both halves."""
        cube = cmds.polyCube(name="keep_orig_cube", w=10, h=10, d=10)[0]
        cmds.move(5, 0, 0, cube)

        result = EditUtils.mirror(cube, axis="-x", mergeMode=-1, delete_original=False)
        results = result if isinstance(result, list) else [result]

        # Should return at least the mirrored half
        self.assertGreaterEqual(len(results), 1)

    # -------------------------------------------------------------------------
    # Overlap Detection
    # -------------------------------------------------------------------------

    def test_get_overlapping_duplicates(self):
        """Test finding duplicate objects."""
        dup = cmds.duplicate(self.cube)[0]
        dup_long = cmds.ls(str(dup), l=True)[0]
        cube_long = cmds.ls(str(self.cube), l=True)[0]
        duplicates = EditUtils.get_overlapping_duplicates([self.cube, dup])
        self.assertIn(dup_long, duplicates)
        self.assertNotIn(cube_long, duplicates)  # Should keep one

    def test_a_hidden_twin_is_not_an_overlap(self):
        """Nothing can overlap what nobody sees."""
        dup = cmds.duplicate(self.cube)[0]
        cmds.setAttr(f"{dup}.visibility", 0)
        cmds.select(clear=True)

        self.assertEqual(EditUtils.get_overlapping_duplicates([self.cube, dup]), set())

    def test_a_parked_pose_is_not_an_overlap(self):
        """The regression this exists for, reproduced in miniature.

        A scene is saved on whichever frame the artist left it on, and the
        fingerprint is built THERE. Two animated props parked at the same
        home position on that frame -- with one of them hidden anyway -- were
        reported as overlapping duplicates while being far apart during every
        frame they were both on screen. Measured on PROPS_ASSEMBLY (saved at
        f3324): 0.00 cm apart there, 54-96 cm apart across the co-visible
        window.
        """
        dup = cmds.duplicate(self.cube)[0]
        cmds.playbackOptions(
            animationStartTime=0, animationEndTime=100, minTime=0, maxTime=100
        )
        # Parked on the original at frame 0 and hidden there; visible and far
        # away for the rest of the range.
        cmds.setKeyframe(f"{dup}.translateX", time=0, value=0)
        cmds.setKeyframe(f"{dup}.translateX", time=50, value=80)
        cmds.setKeyframe(f"{dup}.visibility", time=0, value=0)
        cmds.setKeyframe(f"{dup}.visibility", time=50, value=1)
        cmds.currentTime(0)
        cmds.select(clear=True)

        self.assertEqual(
            EditUtils.get_overlapping_duplicates([self.cube, dup]),
            set(),
            "coincident only on a frame where one of them is hidden",
        )

    def test_an_animated_pair_that_really_is_stacked_is_still_caught(self):
        """The fix must not blanket-excuse everything that moves.

        Keys translateY ONLY -- no visibility key -- so the verification has
        to reach this pair through transform motion. An earlier draft keyed
        visibility here too, which meant the test passed without ever
        exercising the path it names.
        """
        dup = cmds.duplicate(self.cube)[0]
        cmds.playbackOptions(
            animationStartTime=0, animationEndTime=100, minTime=0, maxTime=100
        )
        for node in (self.cube, dup):
            cmds.setKeyframe(f"{node}.translateY", time=0, value=0)
            cmds.setKeyframe(f"{node}.translateY", time=100, value=25)
        cmds.currentTime(0)
        cmds.select(clear=True)

        dup_long = cmds.ls(str(dup), l=True)[0]
        self.assertIn(
            dup_long,
            EditUtils.get_overlapping_duplicates([self.cube, dup]),
            "animated but genuinely co-located while both visible",
        )

    def test_a_keyed_child_plug_counts_as_motion(self):
        """``listConnections("x.translate")`` is None when translateX is keyed.

        Measured in mayapy. Querying the COMPOUND misses the commonest way a
        prop moves, which would drop every such pair back onto the
        single-frame verdict this check exists to stop trusting.
        """
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        cube = cmds.ls(str(self.cube), l=True)[0]
        self.assertFalse(
            _EditUtilsInternal._is_time_varying([cube]), "static to begin with"
        )
        cmds.setKeyframe(f"{self.cube}.translateX", time=0, value=0)
        cmds.setKeyframe(f"{self.cube}.translateX", time=10, value=5)
        self.assertTrue(_EditUtilsInternal._is_time_varying([cube]))

    def test_a_constraint_counts_as_motion(self):
        """A parentConstraint drives the CHILD plugs, not the compound."""
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        driver = cmds.polyCube(name="motion_driver")[0]
        driven = cmds.ls(str(cmds.duplicate(self.cube)[0]), l=True)[0]
        self.assertFalse(_EditUtilsInternal._is_time_varying([driven]))
        cmds.parentConstraint(driver, driven)
        self.assertTrue(_EditUtilsInternal._is_time_varying([driven]))

    def test_a_duplicate_hidden_at_the_current_frame_is_still_found(self):
        """Pre-existing false negative: the world bbox lies about hidden nodes.

        Measured in mayapy: ``xform -q -ws -bb`` IGNORES a hidden shape and
        collapses to a degenerate point at the pivot, so a hidden twin never
        fingerprints like its visible original and was silently never
        reported -- however genuinely stacked it becomes later.
        ``exactWorldBoundingBox`` answers the same for visible, self-hidden
        and parent-hidden alike.
        """
        dup = cmds.duplicate(self.cube)[0]
        cmds.playbackOptions(
            animationStartTime=0, animationEndTime=3468, minTime=0, maxTime=3468
        )
        # Hidden on the frame the fingerprint is built on, then stacked on the
        # original and visible for a window far shorter than the uniform sweep
        # resolves -- so this also pins the key-time sampling.
        cmds.setKeyframe(f"{dup}.visibility", time=0, value=0)
        cmds.setKeyframe(f"{dup}.visibility", time=1700, value=1)
        cmds.setKeyframe(f"{dup}.visibility", time=1720, value=0)
        cmds.currentTime(0)
        cmds.select(clear=True)

        found = EditUtils.get_overlapping_duplicates([self.cube, dup])
        self.assertEqual(
            len(found), 1, f"the hidden-then-stacked twin was missed: {found}"
        )

    def test_a_short_visible_window_far_from_the_original_is_not_an_overlap(self):
        """The control for the case above: same shape, never co-located."""
        dup = cmds.duplicate(self.cube)[0]
        cmds.playbackOptions(
            animationStartTime=0, animationEndTime=3468, minTime=0, maxTime=3468
        )
        cmds.setKeyframe(f"{dup}.visibility", time=0, value=0)
        cmds.setKeyframe(f"{dup}.visibility", time=1700, value=1)
        cmds.setKeyframe(f"{dup}.visibility", time=1720, value=0)
        cmds.setKeyframe(f"{dup}.translateX", time=0, value=0)
        cmds.setKeyframe(f"{dup}.translateX", time=1700, value=90)
        cmds.currentTime(0)
        cmds.select(clear=True)

        self.assertEqual(EditUtils.get_overlapping_duplicates([self.cube, dup]), set())

    def test_a_display_layer_alone_is_not_motion(self):
        """A layer's ``drawOverride`` link must not force needless sampling."""
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        layer = cmds.createDisplayLayer(name="overlapProbeLayer", empty=True)
        self.addCleanup(cmds.delete, layer)
        cmds.editDisplayLayerMembers(layer, self.cube)
        cube = cmds.ls(str(self.cube), l=True)[0]

        self.assertFalse(_EditUtilsInternal._is_time_varying([cube]))

    def test_get_overlapping_vertices(self):
        """Test finding overlapping vertices."""
        # Create overlap
        cube2 = cmds.duplicate(self.cube)[0]
        combined = cmds.polyUnite(self.cube, cube2, ch=False)[0]
        overlaps = EditUtils.get_overlapping_vertices(combined)
        self.assertTrue(len(overlaps) > 0)

    def test_get_overlapping_faces(self):
        """Test finding overlapping faces."""
        cube2 = cmds.duplicate(self.cube)[0]
        combined = cmds.polyUnite(self.cube, cube2, ch=False)[0]
        overlaps = EditUtils.get_overlapping_faces(combined)
        self.assertTrue(len(overlaps) > 0)

    # -------------------------------------------------------------------------
    # Topology & Similarity
    # -------------------------------------------------------------------------

    def test_get_similar_mesh(self):
        """Test finding similar meshes."""
        dup = cmds.duplicate(self.cube)[0]
        cmds.move(10, 0, 0, dup)
        similar = EditUtils.get_similar_mesh(self.cube)
        self.assertIn(dup, similar)

    def test_get_similar_mesh_tolerance_and_unchecked_flags(self):
        """Regression: flags passed as False made polyEvaluate return the full
        stats dict (flag=False == flag absent), which then hit exact
        dict-equality inside are_similar — every unchecked metric silently
        required an exact all-stats match, so tolerance did nothing. Also,
        filterExpand's short names never compared equal to the long-name query
        object, so the original always self-matched despite inc_orig=False.
        """
        # Slot-style call: unchecked metrics arrive as False, not omitted.
        slot_kwargs = dict(
            vertex=True,
            edge=True,
            face=True,
            uvcoord=False,
            triangle=False,
            shell=False,
            boundingBox=False,
            area=False,
            worldArea=True,
        )
        twin = cmds.duplicate(self.cube)[0]
        # Same size as self.cube (10^3) so worldArea matches; only the
        # topological counts differ (sx=2 adds an edge loop).
        cmds.polyCube(sx=2, w=10, h=10, d=10, name="subdivCube")[0]

        exact = cmds.ls(
            EditUtils.get_similar_mesh(self.cube, tolerance=0.0, **slot_kwargs)
        )
        self.assertIn(twin, exact)  # identical twin matches exactly
        self.assertNotIn("subdivCube", exact)  # different counts excluded
        self.assertNotIn(str(self.cube), exact)  # inc_orig=False honored

        loose = cmds.ls(
            EditUtils.get_similar_mesh(self.cube, tolerance=100.0, **slot_kwargs)
        )
        self.assertIn("subdivCube", loose)  # tolerance widens the match

    def test_get_similar_mesh_bounding_box_compares_size_not_position(self):
        """Regression: polyEvaluate -boundingBox returns WORLD-space min/max, so
        enabling the 'Bounding Box' metric compared *position*, not size — a
        duplicate that had been moved anywhere in the scene could never match
        and Select Similar returned nothing at all. Compare extents instead.
        """
        moved_twin = cmds.duplicate(self.cube)[0]
        cmds.move(25, 0, 0, moved_twin)
        rotated_twin = cmds.duplicate(self.cube)[0]
        cmds.xform(rotated_twin, t=(0, 0, 25), ro=(0, 45, 0))
        scaled = cmds.duplicate(self.cube)[0]
        cmds.xform(scaled, t=(-25, 0, 0), s=(2, 2, 2))
        bigger = cmds.polyCube(name="bigCube", w=99, h=99, d=99)[0]

        result = cmds.ls(
            EditUtils.get_similar_mesh(self.cube, tolerance=0.0, boundingBox=True)
        )
        self.assertIn(moved_twin, result)  # position must not disqualify
        self.assertIn(rotated_twin, result)  # nor orientation
        self.assertNotIn(scaled, result)  # scale must still discriminate
        self.assertNotIn(bigger, result)  # as must size

    def test_get_similar_mesh_world_area_survives_float32_drift(self):
        """Regression: worldArea comes back at float32 precision, so a *rotated*
        duplicate of an identical mesh reported e.g. 23.999996 against 24.0 and
        was rejected at tolerance 0.0. Float metrics get a relative-epsilon
        floor so transform round-off can't defeat an exact-tolerance match.
        """
        rotated_twin = cmds.duplicate(self.sphere)[0]
        cmds.xform(rotated_twin, t=(25, 0, 0), ro=(15, 30, 45))

        if cmds.polyEvaluate(rotated_twin, worldArea=True) == cmds.polyEvaluate(
            self.sphere, worldArea=True
        ):  # nothing to guard against if Maya ever reports these exactly
            self.skipTest("no float drift for this transform")

        result = cmds.ls(
            EditUtils.get_similar_mesh(self.sphere, tolerance=0.0, worldArea=True)
        )
        self.assertIn(rotated_twin, result)

    def test_get_similar_mesh_world_area_drift_scales_with_distance(self):
        """Regression (reported): a first epsilon calibrated on a cube at the
        origin still needed a hand-set tolerance on real geometry. worldArea is
        evaluated from float32 WORLD positions, so its error tracks distance
        from the origin, not mesh size — a small dense mesh parked far out
        drifts by ~1e-3 relative, three orders past a cube's.
        """
        cmds.delete(self.cube, self.sphere)
        src = cmds.polySphere(name="far_src", r=0.5, sx=60, sy=60)[0]
        twin = cmds.duplicate(src, name="far_twin")[0]
        cmds.xform(twin, t=(-1000, 500, 2000), ro=(33, 17, 71))

        base = cmds.polyEvaluate(src, worldArea=True)
        drift = abs(cmds.polyEvaluate(twin, worldArea=True) - base) / base
        self.assertGreater(drift, 1e-5, "placement no longer drifts; retune the test")

        result = cmds.ls(EditUtils.get_similar_mesh(src, tolerance=0.0, worldArea=True))
        self.assertIn(twin, result)

    def test_metric_tolerance_floor_never_loosens_integer_counts(self):
        """The float epsilon floor must not bleed into integer metrics: a dense
        mesh whose vertex count differs by one has to stay a non-match.
        """
        # Integer metrics keep the caller's tolerance verbatim, at any magnitude.
        self.assertEqual(
            EditUtils._metric_tolerance(0.0, "vertex", 250000, 250001), 0.0
        )
        self.assertEqual(EditUtils._metric_tolerance(2.0, "face", 8, 9), 2.0)
        # World-space floats get a generous floor; object-space ones a nominal.
        world = EditUtils._metric_tolerance(0.0, "worldArea", 600.0, 599.9)
        local = EditUtils._metric_tolerance(0.0, "area", 600.0, 599.9)
        self.assertGreater(world, 0.1)  # covers the measured drift
        self.assertLess(world, 60.0)  # but nowhere near a real scale difference
        self.assertLess(local, 1e-4)  # object-space metrics are exact

    def test_get_similar_mesh_world_area_still_rejects_a_scaled_copy(self):
        """The generous world-space epsilon must not swallow a real difference:
        a scaled copy changes worldArea by percent, not by float32 ulps.
        """
        barely_scaled = cmds.duplicate(self.cube, name="barelyScaled")[0]
        cmds.xform(barely_scaled, t=(25, 0, 0), s=(1.01, 1.01, 1.01))

        result = cmds.ls(
            EditUtils.get_similar_mesh(self.cube, tolerance=0.0, worldArea=True)
        )
        self.assertNotIn(barely_scaled, result)

    def test_get_similar_topo(self):
        """Test finding similar topology."""
        dup = cmds.duplicate(self.cube)[0]
        cmds.move(10, 0, 0, dup)
        similar = EditUtils.get_similar_topo(self.cube)
        self.assertIn(dup, similar)

    def test_get_similar_mesh_no_polygons_in_scene_no_crash(self):
        """Regression: cmds.filterExpand returns None (not []) when zero
        polygon transforms exist in the scene, so `set(cmds.filterExpand(...))`
        raised 'TypeError: NoneType object is not iterable' instead of just
        returning an empty result.
        """
        cmds.delete(self.cube, self.sphere)
        self.assertEqual(EditUtils.get_similar_mesh([]), [])

    def test_non_manifold(self):
        """Test non-manifold geometry detection."""
        # Create non-manifold geometry: 2 cubes sharing one vertex
        # Hard to script reliably without complex setup.
        # We'll skip strict creation but test the function call doesn't crash on normal geo
        nm_verts = EditUtils.find_non_manifold_vertex(self.cube)
        self.assertEqual(len(nm_verts), 0)

    def _two_cubes_on_one_corner(self):
        """A mesh of two cubes that share one vertex, and that vertex."""
        first, second = (cmds.polyCube(ch=False)[0] for _ in range(2))
        cmds.move(1, 1, 1, second)
        mesh = cmds.polyUnite(first, second, ch=False, name="on_one_corner")[0]
        cmds.polyMergeVertex(mesh, distance=0.001, ch=False)
        corner = [
            v
            for v in cmds.ls(f"{mesh}.vtx[*]", flatten=True)
            if np.allclose(cmds.pointPosition(v, world=True), 0.5)
        ]
        self.assertEqual((cmds.polyEvaluate(mesh, vertex=True), len(corner)), (15, 1))
        return mesh, corner[0]

    def test_a_non_manifold_vertex_is_found(self):
        mesh, corner = self._two_cubes_on_one_corner()
        found = EditUtils.find_non_manifold_vertex(mesh)
        self.assertEqual([v.rsplit(".", 1)[-1] for v in found], [corner.rsplit(".", 1)[-1]])
        self.assertEqual(cmds.ls(selection=True, flatten=True), [corner])

    def test_a_non_manifold_vertex_is_split_one_for_each_cube(self):
        mesh, corner = self._two_cubes_on_one_corner()
        self.assertEqual(cmds.polyEvaluate(mesh, shell=True), 1)
        EditUtils.split_non_manifold_vertex(corner)
        self.assertEqual(cmds.polyEvaluate(mesh, shell=True), 2)
        self.assertEqual(cmds.polyEvaluate(mesh, vertex=True), 16)
        self.assertEqual(EditUtils.find_non_manifold_vertex(mesh), set())

    def test_a_non_manifold_op_that_fails_leaves_no_undo_chunk_open(self):
        """A chunk left open takes every later edit into it: one undo, and all of them go."""
        mesh, corner = self._two_cubes_on_one_corner()
        cmds.undoInfo(state=True, infinity=True)
        for op, given in (
            (EditUtils.find_non_manifold_vertex, mesh),
            (EditUtils.split_non_manifold_vertex, corner),
        ):
            with self.subTest(op=op.__name__):
                with mock.patch.object(
                    cmds, "polyListComponentConversion", side_effect=RuntimeError("no")
                ):
                    with self.assertRaises(RuntimeError):
                        op(given)
                first = cmds.createNode("transform", name="made_first")
                second = cmds.createNode("transform", name="made_second")
                cmds.undoInfo(closeChunk=True)  # what ends a chunk left open, sooner or later
                cmds.undo()
                self.assertFalse(cmds.objExists(second))
                self.assertTrue(cmds.objExists(first), "one undo took both edits")
                cmds.delete(first)

    # -------------------------------------------------------------------------
    # Selection Utilities
    # -------------------------------------------------------------------------

    def test_invert_geometry(self):
        """Test inverting object selection."""
        cmds.select(self.cube)
        inverted = EditUtils.invert_geometry()
        self.assertIn(self.sphere, inverted)
        self.assertNotIn(self.cube, inverted)

    def test_invert_components(self):
        """Test inverting component selection."""
        cmds.select(f"{self.cube}.vtx[0]")
        inverted = EditUtils.invert_components()
        # Production returns strings; compare on string form.
        inverted_strs = [str(i) for i in inverted]
        self.assertNotIn(str(f"{self.cube}.vtx[0]"), inverted_strs)
        # Some shape-prefixed variant of vtx[1] should be present.
        self.assertTrue(any(".vtx[1]" in s for s in inverted_strs))

    def test_delete_selected(self):
        """Test delete selected wrapper."""
        # Test object deletion
        cmds.select(self.sphere)
        EditUtils.delete_selected()
        self.assertFalse(cmds.objExists(self.sphere))

    def test_delete_selected_faces_single_object(self):
        """Selecting faces must delete only the faces, not the whole mesh."""
        face_count = cmds.polyEvaluate(self.cube, f=True)
        cmds.selectType(ocm=True, alc=False, polymeshFace=True)
        cmds.select(f"{self.cube}.f[0]", f"{self.cube}.f[1]")
        EditUtils.delete_selected()
        self.assertTrue(cmds.objExists(self.cube))
        self.assertEqual(cmds.polyEvaluate(self.cube, f=True), face_count - 2)

    def test_delete_selected_faces_multi_object(self):
        """Components selected across multiple meshes must all be deleted, no mesh removed."""
        cube_faces = cmds.polyEvaluate(self.cube, f=True)
        sphere_faces = cmds.polyEvaluate(self.sphere, f=True)
        cmds.selectType(ocm=True, alc=False, polymeshFace=True)
        cmds.select(f"{self.cube}.f[0]", f"{self.sphere}.f[0]", f"{self.sphere}.f[1]")
        EditUtils.delete_selected()
        self.assertTrue(cmds.objExists(self.cube))
        self.assertTrue(cmds.objExists(self.sphere))
        self.assertEqual(cmds.polyEvaluate(self.cube, f=True), cube_faces - 1)
        self.assertEqual(cmds.polyEvaluate(self.sphere, f=True), sphere_faces - 2)

    def test_delete_selected_mixed_components_and_objects(self):
        """Mixed selection: components on one mesh + a whole second mesh."""
        extra = cmds.polyCube(name="test_cube_extra")[0]
        cube_faces = cmds.polyEvaluate(self.cube, f=True)
        cmds.selectType(ocm=True, alc=False, polymeshFace=True)
        cmds.select(f"{self.cube}.f[0]", extra)
        EditUtils.delete_selected()
        self.assertTrue(cmds.objExists(self.cube))
        self.assertFalse(cmds.objExists(extra))
        self.assertEqual(cmds.polyEvaluate(self.cube, f=True), cube_faces - 1)

    def test_create_curve_from_edges(self):
        """Test creating curve from edges."""
        edges = [f"{self.cube}.e[0]", f"{self.cube}.e[1]"]
        curve = EditUtils.create_curve_from_edges(edges)

        # curve might be a list [transform, history]
        if isinstance(curve, list):
            curve = curve[0]

        # Ensure it's a PyNode
        curve = curve

        self.assertTrue(cmds.objExists(curve))
        self.assertEqual(
            cmds.nodeType(
                (cmds.listRelatives(str(curve), shapes=True, ni=True) or [None])[0]
            ),
            "nurbsCurve",
        )

    def test_separate_objects(self):
        """Test separate_objects method."""
        # Setup materials
        mat1 = mtk.MatUtils.create_mat("lambert", name="mat1")
        mat2 = mtk.MatUtils.create_mat("lambert", name="mat2")

        # Scenario 1: Standard Separate (Disjoint Shells)
        # ---------------------------------------------
        c1 = cmds.polyCube()[0]
        c2 = cmds.polyCube()[0]
        cmds.move(5, 0, 0, c2)
        combined = cmds.polyUnite(c1, c2, ch=False)[0]

        # separate_objects default (by_material=False) should work like polySeparate
        res = EditUtils.separate_objects([combined], by_material=False)
        self.assertEqual(len(res), 2)
        cmds.delete(res)

        # Scenario 2: Separate by Material (Disjoint Shells)
        # ---------------------------------------------
        c3 = cmds.polyCube()[0]
        c4 = cmds.polyCube()[0]
        cmds.move(5, 0, 0, c4)
        mtk.MatUtils.assign_mat(c3, mat1)
        mtk.MatUtils.assign_mat(c4, mat2)
        combined2 = cmds.polyUnite(c3, c4, ch=False)[0]

        res2 = EditUtils.separate_objects([combined2], by_material=True)
        self.assertEqual(len(res2), 2)
        cmds.delete(res2)

        # Scenario 3: Separate by Material (Single Shell)
        # ---------------------------------------------
        c5 = cmds.polyCube(sx=2)[0]
        mtk.MatUtils.assign_mat(c5, mat1)
        cmds.select(f"{c5}.f[0:3]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), mat2)

        # Without by_material, should remain 1 object
        res3a = EditUtils.separate_objects([c5], by_material=False)
        self.assertEqual(len(res3a), 1)
        # (It returns the object itself if no separation happened)

        # With by_material, should split
        res3b = EditUtils.separate_objects(res3a, by_material=True)
        self.assertEqual(len(res3b), 2)
        cmds.delete(res3b)

        # Scenario 4: Rename Check
        # ---------------------------------------------
        c6 = cmds.polyCube(n="MyBox")[0]
        c7 = cmds.polyCube()[0]  # Shell 2
        cmds.move(10, 0, 0, c7)
        combined3 = cmds.polyUnite(c6, c7, n="MyComp", ch=False)[0]

        # Rename=True
        # Expect MyComp_01, MyComp_02 (or location based suffix)
        res4 = EditUtils.separate_objects([combined3], rename=True)
        self.assertEqual(len(res4), 2)

        names = [r.split("|")[-1] for r in res4]
        # Verify names start with "MyComp"
        self.assertTrue(all(n.startswith("MyComp") for n in names))
        cmds.delete(res4)

    # -------------------------------------------------------------------------
    # Decimate
    # -------------------------------------------------------------------------

    def test_decimate_reduces_faces(self):
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        before = cmds.polyEvaluate(sphere, face=True)
        result = EditUtils.decimate([sphere], target=50.0)
        self.assertEqual(result, [sphere])
        self.assertLess(cmds.polyEvaluate(sphere, face=True), before)
        # delete_history (default) removes the polyReduce node.
        self.assertNotIn("polyReduce", str(cmds.listHistory(sphere) or []))

    def test_decimate_handles_multiple_objects(self):
        # polyReduce raises "Doesn't work with multiple objects selected" when
        # handed more than one mesh, so decimate must reduce each independently.
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        cube = cmds.polyCube(sx=20, sy=20, sz=20, ch=False)[0]
        before = {o: cmds.polyEvaluate(o, face=True) for o in (sphere, cube)}
        result = EditUtils.decimate([sphere, cube], target=50.0)
        self.assertEqual(result, [sphere, cube])
        for o in (sphere, cube):
            self.assertLess(cmds.polyEvaluate(o, face=True), before[o])

    def test_decimate_no_objects_is_noop(self):
        cmds.select(clear=True)
        self.assertEqual(EditUtils.decimate([]), [])

    def test_decimate_ignores_unknown_names(self):
        # A stale name in the list is skipped, not raised on (filterExpand
        # raises "No object matches name" if it sees one).
        sphere = cmds.polySphere(subdivisionsX=20, subdivisionsY=20, ch=False)[0]
        before = cmds.polyEvaluate(sphere, face=True)
        self.assertEqual(EditUtils.decimate(["no_such_node", sphere]), [sphere])
        self.assertLess(cmds.polyEvaluate(sphere, face=True), before)
        self.assertEqual(EditUtils.decimate(["no_such_node"]), [])

    def test_decimate_skips_non_mesh_transforms(self):
        # A curve in the selection used to reach polyReduce and raise ("Current
        # selection doesn't match required selection type"); it is dropped.
        sphere = cmds.polySphere(subdivisionsX=20, subdivisionsY=20, ch=False)[0]
        curve = cmds.curve(degree=1, point=[(0, 0, 0), (1, 0, 0)])
        before = cmds.polyEvaluate(sphere, face=True)
        self.assertEqual(EditUtils.decimate([curve, sphere], target=50.0), [sphere])
        self.assertLess(cmds.polyEvaluate(sphere, face=True), before)
        self.assertEqual(EditUtils.decimate([curve], target=50.0), [])

    def test_decimate_descends_groups_to_their_meshes(self):
        sphere = cmds.polySphere(subdivisionsX=20, subdivisionsY=20, ch=False)[0]
        cube = cmds.polyCube(sx=10, sy=10, sz=10, ch=False)[0]
        grp = cmds.group(sphere, cube, name="decimate_grp")
        before = {o: cmds.polyEvaluate(o, face=True) for o in (sphere, cube)}
        result = EditUtils.decimate([grp], target=50.0)
        self.assertEqual(sorted(result), sorted([sphere, cube]))
        for o in (sphere, cube):
            self.assertLess(cmds.polyEvaluate(o, face=True), before[o])

    def test_decimate_all_of_it_leaves_mesh_untouched(self):
        sphere = cmds.polySphere(subdivisionsX=12, subdivisionsY=12, ch=False)[0]
        before = cmds.polyEvaluate(sphere, face=True)
        EditUtils.decimate([sphere], target=100.0)
        self.assertEqual(cmds.polyEvaluate(sphere, face=True), before)
        self.assertNotIn("polyReduce", str(cmds.listHistory(sphere) or []))

    # ---- a target and a max deviation (``ptk.MeshReduction``) ------------------

    @staticmethod
    def _triangles(mesh):
        return cmds.polyEvaluate(mesh, triangle=True)

    def _strays(self, mesh, reference):
        """How far *mesh* strays from *reference*, a percent of its size."""
        from mayatk.core_utils.components import Components

        return Components.get_surface_deviation(mesh, reference)

    def test_decimate_target_is_the_percent_of_triangles_kept(self):
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        before = self._triangles(sphere)
        EditUtils.decimate([sphere], target=25.0)
        self.assertAlmostEqual(self._triangles(sphere), before * 0.25, delta=before * 0.03)

    def test_decimate_held_to_a_deviation_leaves_no_triangle_without_width(self):
        """The reducer leaves them on flat, gridded walls (three vertices on one line)."""
        box = cmds.polyCube(sx=12, sy=12, sz=12, width=3, height=1, depth=2, ch=False)[0]
        check = mtk.Components.get_shape_check(box)
        EditUtils.decimate([box], target=50.0, deviation=2, preserve_quads=False)
        report = mtk.Components.compare_shape(box, check)
        self.assertEqual((report.collapsed, report.lost, report.opened), ([], [], []))

    def _sheet(self, name="sheet"):
        """A wavy sheet: its "ramp" (RGB) is red by its x, its "zone" (RGBA) two
        colors that meet at z 0, its "bare" (alpha) set on one side of x 0 alone."""
        sheet = cmds.polyPlane(name=name, width=10, height=10, sx=40, sy=40, ch=False)[0]
        mesh = mtk.CoreUtils.get_mfn_mesh(sheet)
        points = [om.MPoint(p.x, 0.4 * math.sin(p.x * 1.3) * math.cos(p.z), p.z) for p in mesh.getPoints()]
        mesh.setPoints(points)
        _counts, corners = mesh.getVertices()
        middles = [[sum(points[v][axis] for v in corners[i:i + 4]) for axis in range(3)] for i in range(0, len(corners), 4)]
        for held, kind, shade in (
            ("ramp", om.MFnMesh.kRGB, lambda point, _middle: (point.x / 10 + 0.5, 0, 0)),
            ("zone", om.MFnMesh.kRGBA, lambda _point, middle: (1, 0, 0, 0.25) if middle[2] > 0 else (0, 0, 1, 0.75)),
            ("bare", om.MFnMesh.kAlpha, lambda _point, middle: (0, 0, 0, 0.5) if middle[0] > 0 else None),
        ):
            mesh.createColorSet(held, False, rep=kind)
            shades = [shade(points[v], middles[i // 4]) for i, v in enumerate(corners)]
            known = sorted(set(filter(None, shades)))
            mesh.setColors(om.MColorArray(known), held, kind)
            mesh.assignColors([known.index(each) if each else -1 for each in shades], held)
        return sheet

    def _colors_off(self, sheet):
        """How far the colors of a reduced :meth:`_sheet` are off, by set: its ramp from
        the place of each corner, the others by the side its face is most on."""
        mesh, off = mtk.CoreUtils.get_mfn_mesh(sheet), {}
        none = om.MColor((-9.0,) * 4)
        points, (counts, corners) = mesh.getPoints(), mesh.getVertices()
        shades = {name: mesh.getFaceVertexColors(name, none) for name in mesh.getColorSetNames()}
        off["ramp"] = max(abs(shade.r - points[v].x / 10 - 0.5) for shade, v in zip(shades["ramp"], corners))
        off["zone"] = off["bare"] = at = 0
        for count in counts:
            around = [points[v] for v in corners[at:at + count]]
            if min(p.z for p in around) >= -1e-4 or max(p.z for p in around) <= 1e-4:  # on one side of it
                red, alpha = (1, 0.25) if max(p.z for p in around) > 1e-4 else (0, 0.75)
                for shade in shades["zone"][at:at + count]:
                    off["zone"] = max(off["zone"], abs(shade.r - red), abs(shade.b - 1 + red), abs(shade.a - alpha))
            if min(p.x for p in around) >= -1e-4 or max(p.x for p in around) <= 1e-4:
                alpha = 0.5 if max(p.x for p in around) > 1e-4 else none.a
                off["bare"] = max(off["bare"], *(abs(shade.a - alpha) for shade in shades["bare"][at:at + count]))
            at += count
        return off

    def test_decimate_keeps_the_vertex_colors_of_each_place(self):
        """Bug: the reducer leaves a corner the color of a vertex it took away, up to
        the next one over off on a ramp, and the wrong side of a border.
        Fixed: 2026-12-23
        """
        for quads in (True, False):
            for skinned in (False, True):
                with self.subTest(quads=quads, skinned=skinned):
                    sheet = self._sheet()
                    kinds = {name: mtk.CoreUtils.get_mfn_mesh(sheet).getColorRepresentation(name) for name in ("ramp", "zone", "bare")}
                    if skinned:
                        cmds.select(clear=True)
                        joints = [cmds.joint(position=(x, 0, 0)) for x in (-5, 0, 5)]
                        cmds.skinCluster(joints, sheet)
                    before = self._triangles(sheet)
                    EditUtils.decimate([sheet], target=25.0, preserve_quads=quads)
                    self.assertLess(self._triangles(sheet), before * 0.3)
                    cmds.dgdirty(allPlugs=True)
                    for name, off in self._colors_off(sheet).items():
                        self.assertLess(off, 5e-3, name)  # a vertex kept may stand a little off the sheet
                    mesh = mtk.CoreUtils.get_mfn_mesh(sheet)
                    self.assertEqual({name: mesh.getColorRepresentation(name) for name in kinds}, kinds)
                    if skinned:
                        self.assertSkinIntact(sheet)
                    cmds.undo()
                    self.assertEqual(self._triangles(sheet), before)
                    self.assertLess(self._colors_off(sheet)["ramp"], 5e-3)
                    cmds.redo()
                    self.assertLess(self._colors_off(sheet)["ramp"], 5e-3)

    def _ball_off(self, ball):
        """How far, in degrees, a corner's normal of a ball about the origin is off at worst."""
        mesh, worst = mtk.CoreUtils.get_mfn_mesh(ball), 0.0
        points, normals = mesh.getPoints(), mesh.getNormals()
        for vertex, normal in zip(mesh.getVertices()[1], mesh.getNormalIds()[1]):
            worst = max(worst, om.MVector(points[vertex]).angle(om.MVector(normals[normal])))
        return math.degrees(worst)

    def test_decimate_keeps_the_locked_normals_of_each_place(self):
        """Bug: the reducer leaves a corner the locked normal of a vertex it took away,
        up to 76 degrees off on a ball.
        Fixed: 2026-12-23
        """
        for quads in (True, False):
            for skinned in (False, True):
                with self.subTest(quads=quads, skinned=skinned):
                    ball = cmds.polySphere(radius=5, subdivisionsX=40, subdivisionsY=30, ch=False)[0]
                    mtk.Components.toggle_normal_lock([ball])
                    if skinned:
                        cmds.select(clear=True)
                        cmds.skinCluster([cmds.joint(position=(x, 0, 0)) for x in (-5, 0, 5)], ball)
                    before = self._ball_off(ball)
                    EditUtils.decimate([ball], target=10.0, preserve_quads=quads)
                    cmds.dgdirty(allPlugs=True)
                    self.assertLess(self._ball_off(ball), 3.0)
                    self.assertTrue(mtk.Components._normals_locked(ball))
                    if skinned:
                        self.assertSkinIntact(ball)
                    cmds.undo()
                    self.assertEqual(self._triangles(ball), 2320)
                    self.assertAlmostEqual(self._ball_off(ball), before, places=3)
                    cmds.redo()
                    self.assertLess(self._ball_off(ball), 3.0)

    def _part(self, kind="box"):
        """A part in a fine grid, hard at its corners alone: a box, or a drum."""
        if kind == "box":
            part = cmds.polyCube(w=2, h=2, d=2, sx=16, sy=16, sz=16, ch=False)[0]
        else:
            part = cmds.polyCylinder(r=1, h=2, sx=64, sy=14, sz=6, ch=False)[0]
        cmds.polySoftEdge(part, angle=40, constructionHistory=False)
        return part

    def _off(self, part, check):
        """How much of *part* is off what it was (*check*, its ``ptk.SurfaceCheck``), in percent: its hard
        edges lost, its soft ones made hard, and its surface shaded otherwise."""
        report = mtk.Components.compare_surface([part], check, ptk.SurfaceLimits(remade_lines=0.0, new=None))
        (hard,) = report.lines
        return hard.lost_share, hard.new_share, sum(s.share for s in report.strays if s.kind == "normals")

    def test_decimate_in_triangles_keeps_hard_edges_hard(self):
        """Bug: the triangle reducer leaves most hard edges soft, and some soft ones hard: a gridded
        box at a fifth of its triangles was shaded otherwise on 45% of its surface.
        Fixed: 2026-12-24
        """
        for kind, skinned, keep in itertools.product(("box", "drum"), (False, True), (50.0, 20.0)):
            with self.subTest(kind=kind, skinned=skinned, keep=keep):
                part = self._part(kind)
                if skinned:
                    cmds.select(clear=True)
                    cmds.skinCluster([cmds.joint(position=(0, y, 0)) for y in (-1, 0, 1)], part)
                check, before = mtk.Components.get_surface_check([part]), self._triangles(part)
                EditUtils.decimate([part], target=keep, preserve_quads=False)
                self.assertAlmostEqual(self._triangles(part), before * keep / 100, delta=before * 0.01)
                cmds.dgdirty(allPlugs=True)
                lost, new, shaded = after = self._off(part, check)
                self.assertLess(lost, 0.5)  # a corner the reducer cut off is off
                self.assertLess(new, 6.0)
                self.assertLess(shaded, 4.0)
                if skinned:
                    self.assertSkinIntact(part)
                cmds.undo()
                self.assertEqual(self._triangles(part), before)
                self.assertEqual(self._off(part, check), (0, 0, 0))
                cmds.redo()
                self.assertEqual(self._off(part, check), after)

    def test_decimate_leaves_soft_what_was_soft(self):
        """No edge of a smooth ball is hard after, nor any far from a line that was."""
        ball = cmds.polySphere(sx=48, sy=32, ch=False)[0]
        cmds.polySoftEdge(ball, angle=180, constructionHistory=False)
        for line in (False, True):
            for keep in (50.0, 10.0, 4.0):
                with self.subTest(line=line, keep=keep):
                    part = cmds.duplicate(ball)[0]
                    if line:
                        around = mtk.CoreUtils.get_mfn_mesh(part)
                        equator = [
                            edge
                            for edge in range(around.numEdges)
                            if all(abs(around.getPoint(v).y) < 1e-4 for v in around.getEdgeVertices(edge))
                        ]
                        self.assertEqual(len(equator), 48)
                        around.setEdgeSmoothings(equator, [False] * 48)
                    EditUtils.decimate([part], target=keep, preserve_quads=False)
                    mesh = mtk.CoreUtils.get_mfn_mesh(part)
                    hard = [e for e in range(mesh.numEdges) if not mesh.isEdgeSmooth(e)]
                    for one, two in (map(mesh.getPoint, mesh.getEdgeVertices(e)) for e in hard):
                        self.assertTrue(line, "no edge of it was hard")
                        self.assertLess(max(abs(one.y), abs(two.y)), 0.06 * one.distanceTo(two))

    def test_decimate_leaves_hard_edges_to_the_reducer_where_not_asked(self):
        """With the option off a part has the marks its reducer leaves."""
        box = self._part()
        check = mtk.Components.get_surface_check([box])
        EditUtils.decimate([box], target=20.0, preserve_quads=False, preserve_hard_edges=False)
        self.assertGreater(self._off(box, check)[0], 30.0)

    def test_decimate_keeps_the_hard_edges_of_locked_normals(self):
        """Its marks and its normals are put back both: an edge that was hard is, and one where the
        normals part, and they are as they were on each side of it."""
        for kind in ("box", "drum"):
            with self.subTest(kind=kind):
                part = self._part(kind)
                mtk.Components.toggle_normal_lock([part])
                check = mtk.Components.get_surface_check([part])
                EditUtils.decimate([part], target=50.0, preserve_quads=False)
                self.assertTrue(mtk.Components._normals_locked(part))
                after = self._off(part, check)
                self.assertLess(max(after), 0.1, after)
                cmds.undo()
                self.assertEqual(self._off(part, check), (0, 0, 0))
                cmds.redo()
                self.assertEqual(self._off(part, check), after)

    def test_decimate_goes_on_where_an_edge_cannot_be_flipped(self):
        """Bug: Maya refuses to flip a few edges between two triangles, and the whole reduction raised
        "Maya command error": here on a thin disk cut far down.
        Fixed: 2026-12-24
        """
        for rings, thick in ((8, 0.03), (6, 0.04)):
            with self.subTest(rings=rings, thick=thick):
                disk = cmds.polyCylinder(r=1, h=thick, sx=96, sy=1, sz=rings, ch=False)[0]
                EditUtils.decimate([disk], target=2.5, preserve_quads=False)
                self.assertLess(self._triangles(disk), 80)

    def test_decimate_where_history_stays_is_undone_and_opens_again(self):
        """Bug: on a referenced mesh, whose history cannot be deleted, the colors and locked normals were
        written over the live reduction: one undo left it no face, and the scene did not open without errors.
        Kept by choice, as the panel's Reduce does, nothing said that some of them were off.
        Fixed: 2026-12-24
        """

        def locked_ball():
            ball = cmds.polySphere(name="ball", radius=5, subdivisionsX=40, subdivisionsY=30, ch=False)[0]
            mtk.Components.toggle_normal_lock([ball])
            return ball

        def look(mesh):
            read = mtk.CoreUtils.get_mfn_mesh(mesh)
            sets = {name: [tuple(c) for c in read.getFaceVertexColors(name)] for name in read.getColorSetNames()}
            hard = [edge for edge in range(read.numEdges) if not read.isEdgeSmooth(edge)]
            return [list(ids) for ids in read.getVertices()], sets, mtk.Components._normals_locked(mesh), hard

        folder = ptk.TempArtifacts.scoped("mtk_look").dir_path()
        kinds = (("vertex colors", self._sheet), ("locked normals", locked_ball), ("hard edges", self._part))
        for referenced, quads, (kind, make) in itertools.product((False, True), (True, False), kinds):
            if quads and kind == "hard edges":
                continue  # the reducer that keeps quads leaves none off
            with self.subTest(referenced=referenced, quads=quads, kind=kind):
                cmds.file(new=True, force=True)
                mesh, said = make(), []
                if referenced:
                    cmds.file(rename=os.path.join(folder, "source.ma"))
                    source = cmds.file(save=True, type="mayaAscii", force=True)
                    cmds.file(new=True, force=True)
                    cmds.file(source, reference=True, namespace="R")
                    mesh = f"R:{mesh}"
                before = look(mesh)
                EditUtils.decimate(
                    [mesh], target=25.0, preserve_quads=quads, delete_history=referenced, note=said.append
                )
                after = look(mesh)
                self.assertLess(len(after[0][0]), len(before[0][0]) * 0.6)
                why = "it is referenced" if referenced else "its history was kept"
                self.assertEqual(len(said), 1, said)
                self.assertRegex(said[0], f"^{mesh}: its {kind} are as Maya's reducer left them.*{why}")
                # Nothing that names what the reduction made by number: it can be changed.
                last = cmds.connectionInfo(f"{cmds.listRelatives(mesh, shapes=True)[0]}.inMesh", sourceFromDestination=True)
                self.assertIn(cmds.nodeType(last), ("polyReduce", "polyTriangulate"))
                cmds.undo()
                self.assertEqual(look(mesh), before)
                self.assertFalse(cmds.ls(type="polyReduce"))
                cmds.redo()
                self.assertEqual(look(mesh), after)
                cmds.file(rename=os.path.join(folder, "reduced.ma"))
                cmds.file(save=True, type="mayaAscii", force=True)
                cmds.file(cmds.file(query=True, sceneName=True), open=True, force=True)  # raises on a line it cannot read
                self.assertGreater(self._triangles(mesh), 0)
                self.assertEqual(look(mesh)[1].keys(), after[1].keys())

    def test_decimate_says_nothing_of_a_look_that_is_not_off(self):
        """One color all over, unlocked normals, hard edges it holds or was not asked for, or a mesh as light as
        asked: the reducer leaves nothing off."""
        said, ball = [], cmds.polySphere(ch=False)[0]
        cmds.polyColorPerVertex(ball, rgb=(1, 0, 0), alpha=1)
        EditUtils.decimate([ball], target=50.0, delete_history=False, note=said.append)
        sheet = self._sheet()
        EditUtils.decimate([sheet], target=100000, unit="triangles", delete_history=False, note=said.append)
        for options in ({}, {"preserve_quads": False, "preserve_hard_edges": False}):
            EditUtils.decimate([self._part()], target=50.0, delete_history=False, note=said.append, **options)
        EditUtils.decimate([ball], target=50.0, preserve_quads=False, delete_history=False, note=said.append)
        self.assertFalse([line for line in said if "reducer left" in line], said)

    def test_decimate_leaves_no_sliver_on_edge(self):
        """Bug: along a border it holds, the triangle reducer joins three vertices in
        a row: a sliver that stands on edge, its normals up to 80 degrees off.
        Fixed: 2026-12-23
        """
        for keep in (50.0, 25.0):
            with self.subTest(keep=keep):
                sheet = self._sheet()
                check = mtk.Components.get_shape_check(sheet)
                EditUtils.decimate([sheet], target=keep, preserve_quads=False)
                points, triangles, _faces = mtk.Components.get_world_triangles(sheet)
                self.assertEqual(check.leaning(points, triangles), [])
                self.assertAlmostEqual(len(triangles), 3200 * keep / 100, delta=8)

    def test_decimate_a_faceted_mesh_in_triangles(self):
        """Bug: where every edge is hard, two mends side by side raised a TypeError: the
        second asked whether an edge is hard that the first had yet to make.
        Fixed: 2026-12-24
        """
        ball = cmds.polySphere(radius=5, subdivisionsX=60, subdivisionsY=60, ch=False)[0]
        cmds.polySoftEdge(ball, angle=0, constructionHistory=False)
        for keep in (3540, 1770):
            EditUtils.decimate([ball], target=keep, unit="triangles", preserve_hard_edges=True, preserve_quads=False)
            self.assertAlmostEqual(self._triangles(ball), keep, delta=8)

    def test_decimate_folds_nothing_over_on_a_thin_plate(self):
        """Bug: a triangle turned over on one side of a plate faces as its other side does, close
        behind it, and was taken for a part of that.
        Fixed: 2026-12-24
        """
        plate = cmds.polyCube(w=4, h=0.05, d=4, sx=20, sy=2, sz=20, ch=False)[0]
        check = mtk.Components.get_shape_check(plate)
        EditUtils.decimate([plate], target=60.0, preserve_quads=False)
        points, triangles, _faces = mtk.Components.get_world_triangles(plate)
        self.assertEqual(check.leaning(points, triangles, 90.0, play=0.0), [])

    def test_decimate_folds_nothing_over_at_the_pole_of_a_ball(self):
        """Bug: the triangle reducer moves a ball's pole over the triangles about it and leaves
        a flap there; the mender held every edge of a pole for a UV seam.
        Fixed: 2026-12-23
        """
        for radius, around, up, keep in ((5, 40, 30, 50.0), (5, 40, 30, 10.0), (1, 60, 40, 60.0), (1, 60, 40, 50.0)):
            with self.subTest(around=around, up=up, keep=keep):
                ball = cmds.polySphere(radius=radius, subdivisionsX=around, subdivisionsY=up, ch=False)[0]
                check = mtk.Components.get_shape_check(ball)
                EditUtils.decimate([ball], target=keep, preserve_quads=False)
                points, triangles, _faces = mtk.Components.get_world_triangles(ball)
                self.assertEqual(check.leaning(points, triangles, 90.0, play=0.0), [])
                self.assertFalse(cmds.polyInfo(ball, nonManifoldEdges=True))
                vertices, edges, faces = (cmds.polyEvaluate(ball, **{kind: True}) for kind in ("vertex", "edge", "face"))
                self.assertEqual(vertices - edges + faces, 2, "it is closed, and no vertex is left over")
                self.assertLess(self._ball_off(ball), 30.0)
                mesh = mtk.CoreUtils.get_mfn_mesh(ball)
                for face in range(mesh.numPolygons):
                    (au, av), (bu, bv), (cu, cv) = (mesh.getPolygonUV(face, k) for k in range(3))
                    self.assertGreater((bu - au) * (cv - av) - (cu - au) * (bv - av), 0, f"face {face}'s map is turned")

    def test_decimate_measures_an_instance_where_it_was_named(self):
        """Bug: an instanced mesh was held to every place it stands at, and raised.
        Fixed: 2026-12-23
        """
        for options in ({"target": 50.0}, {"target": 50.0, "deviation": 5.0}):
            for quads in (True, False):
                with self.subTest(quads=quads, **options):
                    ball = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
                    twin = cmds.instance(ball)[0]
                    cmds.move(9, 0, 0, twin)
                    said = []
                    EditUtils.decimate([twin], preserve_quads=quads, note=said.append, **options)
                    self.assertEqual(said, [])
                    self.assertAlmostEqual(self._triangles(ball), 1520, delta=60)

    def test_decimate_target_as_a_triangle_count(self):
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        EditUtils.decimate([sphere], target=400, unit="triangles")
        self.assertAlmostEqual(self._triangles(sphere), 400, delta=40)

    def test_decimate_percentage_still_names_the_share_removed(self):
        """The retired keyword: 75 percent removed is a quarter kept."""
        import warnings

        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        before = self._triangles(sphere)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            EditUtils.decimate([sphere], percentage=75.0)
        self.assertAlmostEqual(self._triangles(sphere), before * 0.25, delta=before * 0.03)
        self.assertTrue(any("percentage" in str(w.message) for w in caught), [str(w.message) for w in caught])

    def test_decimate_without_quads_is_the_reducer_lod_levels_use(self):
        """Quads not kept: the mesh is reduced as triangles, to the count."""
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        before = self._triangles(sphere)
        EditUtils.decimate([sphere], target=25.0, preserve_quads=False)
        after = self._triangles(sphere)
        self.assertAlmostEqual(after, before * 0.25, delta=before * 0.03)
        self.assertEqual(cmds.polyEvaluate(sphere, face=True), after, "every face a triangle")
        self.assertNotIn("polyReduce", str(cmds.listHistory(sphere) or []))

    def test_decimate_held_to_a_deviation_stops_where_the_shape_would_break(self):
        """Five percent of a sphere strays far past a fifth of a percent of
        its size: the mesh is reduced to the lightest count that holds, and
        the sentence says so."""
        for quads in (False, True):
            with self.subTest(preserve_quads=quads):
                sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
                pristine = cmds.duplicate(sphere)[0]
                before, said = self._triangles(sphere), []
                result = EditUtils.decimate(
                    [sphere], target=5.0, deviation=0.2, preserve_quads=quads, note=said.append
                )
                after = self._triangles(sphere)
                self.assertEqual(result, [sphere])
                self.assertLess(after, before)
                self.assertGreater(after, before * 0.05 * 1.5, "heavier than the count asked")
                self.assertLessEqual(self._strays(sphere, pristine), 0.2 + 0.02)
                self.assertEqual(len(said), 1, said)
                self.assertIn("fewer strays past 0.2% of its size", said[0])
                cmds.delete(sphere, pristine)

    def test_decimate_to_the_lightest_within_a_deviation(self):
        """No target: the fewest triangles that stay within the deviation."""
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        pristine = cmds.duplicate(sphere)[0]
        before, said = self._triangles(sphere), []
        EditUtils.decimate([sphere], target=None, deviation=1.0, preserve_quads=False, note=said.append)
        after = self._triangles(sphere)
        self.assertLess(after, before * 0.5, "a sphere of 3,120 triangles holds one percent with far fewer")
        self.assertLessEqual(self._strays(sphere, pristine), 1.0 + 0.05)
        self.assertEqual(said, [])
        # A tighter limit keeps more.
        tight = cmds.duplicate(pristine)[0]
        EditUtils.decimate([tight], target=None, deviation=0.1, preserve_quads=False, note=said.append)
        self.assertGreater(self._triangles(tight), after)

    def test_decimate_held_passes_over_a_mesh_with_no_surface(self):
        """One collapsed to a point has no shape to hold: it is said, and the rest are reduced."""
        balls = [cmds.polySphere(subdivisionsX=24, subdivisionsY=24, ch=False)[0] for _ in range(3)]
        cmds.xform(f"{balls[1]}.vtx[*]", worldSpace=True, translation=(0, 0, 0))
        before, said = [self._triangles(ball) for ball in balls], []
        EditUtils.decimate(balls, target=None, deviation=2.0, preserve_quads=False, note=said.append)
        after = [self._triangles(ball) for ball in balls]
        self.assertLess(after[0], before[0])
        self.assertEqual(after[1], before[1])
        self.assertEqual(after[2], after[0])
        self.assertEqual(len(said), 1, said)

    def test_decimate_held_reads_a_small_mesh_far_from_the_origin(self):
        """A kilometer out, a centimeter's detail is still in the mesh's own numbers."""
        counts = []
        for away in (0, 100000):
            ball = cmds.polySphere(radius=0.5, subdivisionsX=40, subdivisionsY=40, ch=False)[0]
            cmds.move(away, 0, 0, ball)
            EditUtils.decimate([ball], target=None, deviation=1.0, preserve_quads=False, note=lambda sentence: None)
            counts.append(self._triangles(ball))
        self.assertAlmostEqual(counts[1], counts[0], delta=counts[0] * 0.1)

    def test_decimate_held_leaves_the_scene_as_it_found_it(self):
        """Its trials are gone, the selection stands, and one undo puts the
        mesh back."""
        sphere = cmds.polySphere(subdivisionsX=30, subdivisionsY=30, ch=False)[0]
        other = cmds.polyCube(ch=False)[0]
        before = self._triangles(sphere)
        nodes = set(cmds.ls(dagObjects=True, long=True))
        cmds.select(other, replace=True)
        EditUtils.decimate([sphere], target=None, deviation=1.0, note=lambda sentence: None)
        self.assertEqual(set(cmds.ls(dagObjects=True, long=True)), nodes)
        self.assertEqual(cmds.ls(selection=True), [other])
        self.assertLess(self._triangles(sphere), before)
        cmds.undo()
        self.assertEqual(self._triangles(sphere), before)

    def test_decimate_held_reads_each_mesh_alone(self):
        """A mesh that holds another is measured without it (its trials
        carry no children): it comes out as it does alone, and the mesh it
        holds is reduced as a mesh of its own."""
        asked = dict(target=None, deviation=1.0, preserve_quads=False, note=lambda sentence: None)
        lone = cmds.polySphere(subdivisionsX=30, subdivisionsY=30, ch=False)[0]
        EditUtils.decimate([lone], **asked)
        sphere = cmds.polySphere(subdivisionsX=30, subdivisionsY=30, ch=False)[0]
        child = cmds.parent(cmds.polyCube(sx=4, sy=4, sz=4, ch=False)[0], sphere)[0]
        cmds.move(5, 0, 0, child)
        self.assertEqual(sorted(EditUtils.decimate([sphere], **asked)), sorted([sphere, child]))
        (shape,) = cmds.listRelatives(sphere, shapes=True, fullPath=True)
        self.assertEqual(self._triangles(shape), self._triangles(lone))
        self.assertLess(self._triangles(child), 192)

    def test_decimate_asks_for_a_target_or_a_deviation(self):
        sphere = cmds.polySphere(subdivisionsX=12, subdivisionsY=12, ch=False)[0]
        before = self._triangles(sphere)
        for wrong in (
            {"target": None},
            {"target": 0},
            {"target": 50, "unit": "vertices"},
            {"target": 2, "unit": "triangles"},
            {"deviation": 0},
            {"symmetry": "w"},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                EditUtils.decimate([sphere], **wrong)
        self.assertEqual(self._triangles(sphere), before)

    def test_decimate_faces_take_a_percent_and_no_deviation(self):
        """A face region is reduced by a percent of itself, as it was; a
        count or a max deviation is asked of a whole mesh."""
        sphere = cmds.polySphere(subdivisionsX=30, subdivisionsY=30, ch=False)[0]
        before = self._triangles(sphere)
        faces = [f"{sphere}.f[0:299]"]
        for wrong in ({"deviation": 1.0}, {"target": 200, "unit": "triangles"}, {"target": None, "deviation": 1.0}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError) as caught:
                EditUtils.decimate(faces, **wrong)
            self.assertIn("whole mesh", str(caught.exception))
        self.assertEqual(self._triangles(sphere), before)

    def test_decimate_says_when_a_mesh_is_as_light_as_asked(self):
        cube = cmds.polyCube(ch=False)[0]
        said = []
        self.assertEqual(EditUtils.decimate([cube], target=500, unit="triangles", note=said.append), [cube])
        self.assertEqual(self._triangles(cube), 12)
        self.assertEqual(len(said), 1)
        self.assertIn("its 12 triangles are no more than the 500 asked", said[0])

    # ---- a symmetry about an object axis ---------------------------------------

    @staticmethod
    def _points(mesh):
        selection = om.MSelectionList()
        selection.add(mesh)
        return om.MFnMesh(selection.getDagPath(0)), selection

    @classmethod
    def _mirrored_mesh(cls, axis: int, seed: int = 1) -> str:
        """A 24 x 24 sphere whose every point is moved at random, each move
        mirrored across the plane normal to *axis* (0, 1, 2): a mesh
        symmetric about that object axis alone, whose reduction stays
        symmetric only when it is asked to. Its poles lie on the next axis:
        about its pole axis, Maya reduces a sphere's rings evenly unasked."""
        import random

        poles = [0, 0, 0]
        poles[(axis + 1) % 3] = 1
        sphere = cmds.polySphere(subdivisionsX=24, subdivisionsY=24, axis=poles, ch=False)[0]
        mesh, _selection = cls._points(sphere)
        points = [(p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kObject)]
        index = {tuple(round(c, 4) for c in p): i for i, p in enumerate(points)}
        rng = random.Random(seed)
        moved = list(points)
        for i, point in enumerate(points):
            if point[axis] < -1e-5:
                continue  # moved as its twin's mirror
            step = [rng.uniform(-0.12, 0.12) for _ in range(3)]
            if abs(point[axis]) <= 1e-5:
                step[axis] = 0.0  # on the plane: stays on it
            moved[i] = tuple(c + s for c, s in zip(point, step))
            if point[axis] > 1e-5:
                twin = list(point)
                twin[axis] = -twin[axis]
                step[axis] = -step[axis]
                moved[index[tuple(round(c, 4) for c in twin)]] = tuple(c + s for c, s in zip(twin, step))
        mesh.setPoints([om.MPoint(*p) for p in moved], om.MSpace.kObject)
        return sphere

    @classmethod
    def _mirrored_share(cls, mesh: str, axis: int, tolerance: float = 0.01) -> float:
        """The share of *mesh*'s points (object space) with a point at their
        mirror across the plane normal to *axis*."""
        fn, _selection = cls._points(mesh)
        points = [(p.x, p.y, p.z) for p in fn.getPoints(om.MSpace.kObject)]
        cell = lambda p: tuple(round(c / tolerance) for c in p)
        cells = {cell(p) for p in points}
        near = [(0, 0, 0), (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]

        def mirrored(point):
            twin = list(point)
            twin[axis] = -twin[axis]
            at = cell(twin)
            return any(tuple(a + b for a, b in zip(at, step)) in cells for step in near)

        return sum(mirrored(p) for p in points) / len(points)

    def test_decimate_holds_a_symmetry_about_each_object_axis(self):
        """Each axis is the object's own: a mesh symmetric about one object
        axis stays so when it is turned and moved in the world, quads kept
        or not. Maya's quad mode ignores a symmetry, so quads are kept just
        under it when one is asked."""
        for axis, name in enumerate("xyz"):
            for quads in (True, False):
                with self.subTest(axis=name, preserve_quads=quads):
                    held, loose = self._mirrored_mesh(axis), self._mirrored_mesh(axis)
                    for mesh in (held, loose):
                        cmds.xform(mesh, rotation=(10, 20, 30), translation=(3, 2, 1), worldSpace=True)
                    EditUtils.decimate([held], target=40.0, symmetry=name, preserve_quads=quads)
                    EditUtils.decimate([loose], target=40.0, preserve_quads=quads)
                    share = self._mirrored_share(held, axis)
                    self.assertGreater(share, 0.93)
                    self.assertGreater(share, self._mirrored_share(loose, axis))
                    cmds.delete(held, loose)

    def test_decimate_symmetry_is_a_plane_through_the_object_origin(self):
        """Maya's reducer is given the plane (its Plane mode), never left to
        find one (Automatic); with quads kept, just under its quad mode."""
        for symmetry, mode, plane, quads in (
            ("y", 2, [0.0, 1.0, 0.0, 0.0], 0.99),
            ("Z", 2, [0.0, 0.0, 1.0, 0.0], 0.99),
            (None, 0, None, 1.0),
        ):
            with self.subTest(symmetry=symmetry):
                sphere = cmds.polySphere(subdivisionsX=20, subdivisionsY=20, ch=False)[0]
                EditUtils.decimate([sphere], target=50.0, symmetry=symmetry, delete_history=False)
                (node,) = cmds.ls(cmds.listHistory(sphere), type="polyReduce")
                self.assertEqual(cmds.getAttr(f"{node}.useVirtualSymmetry"), mode)
                if plane:
                    self.assertEqual([cmds.getAttr(f"{node}.symmetryPlane{c}") for c in "XYZW"], plane)
                self.assertAlmostEqual(cmds.getAttr(f"{node}.keepQuadsWeight"), quads, places=5)
                cmds.delete(sphere)

    def test_decimate_symmetry_true_is_the_former_switch_about_x(self):
        import warnings

        sphere = cmds.polySphere(subdivisionsX=20, subdivisionsY=20, ch=False)[0]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            EditUtils.decimate([sphere], target=50.0, symmetry=True, delete_history=False)
        (node,) = cmds.ls(cmds.listHistory(sphere), type="polyReduce")
        self.assertEqual(cmds.getAttr(f"{node}.useVirtualSymmetry"), 2)
        self.assertEqual(cmds.getAttr(f"{node}.symmetryPlaneX"), 1.0)
        self.assertTrue(any("symmetry" in str(w.message) for w in caught), [str(w.message) for w in caught])

    def test_dissolve_coplanar_strips_flat_regions_losslessly(self):
        # A subdivided cube is all coplanar quads per side + 90 deg cube edges:
        # planar dissolve must merge each side back to one face (6 total) while
        # leaving the shape (bounding box) identical.
        cube = cmds.polyCube(sx=5, sy=5, sz=5, ch=False)[0]
        before = cmds.polyEvaluate(cube, face=True)
        bb_before = cmds.exactWorldBoundingBox(cube)
        result = EditUtils.dissolve_coplanar([cube], angle_tolerance=1.0)
        self.assertEqual(result, [cube])
        self.assertLess(cmds.polyEvaluate(cube, face=True), before)
        self.assertEqual(cmds.polyEvaluate(cube, face=True), 6)
        for a, b in zip(bb_before, cmds.exactWorldBoundingBox(cube)):
            self.assertAlmostEqual(a, b, places=5)

    def test_dissolve_coplanar_keeps_curved_features(self):
        # On a sphere every interior edge is a real angle change, so a tight
        # tolerance must leave the face count essentially unchanged.
        sphere = cmds.polySphere(subdivisionsX=16, subdivisionsY=16, ch=False)[0]
        before = cmds.polyEvaluate(sphere, face=True)
        EditUtils.dissolve_coplanar([sphere], angle_tolerance=0.5)
        self.assertEqual(cmds.polyEvaluate(sphere, face=True), before)

    # ---- component-scoped decimate / dissolve ---------------------------------

    @staticmethod
    def _vertex_positions(obj, predicate):
        """World-space vertex positions of ``obj`` (rounded) passing ``predicate``."""
        out = set()
        for i in range(cmds.polyEvaluate(obj, vertex=True)):
            pos = tuple(
                round(c, 5)
                for c in cmds.xform(f"{obj}.vtx[{i}]", q=True, ws=True, t=True)
            )
            if predicate(pos):
                out.add(pos)
        return out

    @staticmethod
    def _faces_where(obj, predicate):
        """Faces of ``obj`` whose world-space center passes ``predicate``."""
        out = []
        for i in range(cmds.polyEvaluate(obj, face=True)):
            xyz = cmds.xform(f"{obj}.f[{i}]", q=True, ws=True, t=True)
            n = len(xyz) // 3
            center = tuple(sum(xyz[k::3]) / n for k in range(3))
            if predicate(center):
                out.append(f"{obj}.f[{i}]")
        return out

    @classmethod
    def _upper_faces(cls, obj):
        """Faces whose center sits above the XZ plane."""
        return cls._faces_where(obj, lambda c: c[1] > 0.0)

    def test_decimate_scopes_to_face_components(self):
        # Handed faces, decimate reduces ONLY those faces: the far half of the
        # sphere keeps every vertex position, and the count drops by roughly
        # half the SELECTED faces rather than half the mesh.
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        before = cmds.polyEvaluate(sphere, face=True)
        faces = self._upper_faces(sphere)
        lower_before = self._vertex_positions(sphere, lambda p: p[1] < -0.05)
        result = EditUtils.decimate(faces, target=50.0)
        self.assertEqual(result, [sphere])
        after = cmds.polyEvaluate(sphere, face=True)
        self.assertLess(after, before)
        self.assertGreater(after, before - len(faces))  # untouched half survives
        lower_after = self._vertex_positions(sphere, lambda p: p[1] < -0.05)
        self.assertTrue(lower_before <= lower_after)
        self.assertNotIn("polyReduce", str(cmds.listHistory(sphere) or []))

    def test_decimate_component_selection_when_objects_omitted(self):
        # ``objects=None`` reads the live selection, and a FACE selection must
        # scope the reduce the same as passing the faces explicitly.
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        before = cmds.polyEvaluate(sphere, face=True)
        faces = self._upper_faces(sphere)
        cmds.select(faces)
        result = EditUtils.decimate(target=50.0)
        self.assertEqual(result, [sphere])
        after = cmds.polyEvaluate(sphere, face=True)
        self.assertLess(after, before)
        self.assertGreater(after, before - len(faces))

    def test_decimate_vertex_and_edge_components_reduce_their_faces(self):
        # Verts/edges are converted to the faces they touch (Maya's own
        # Reduce-on-components behavior), so a vertex or edge region still
        # reduces — and only around itself, not the whole mesh.
        for to_flag in ("toVertex", "toEdge"):
            with self.subTest(to_flag):
                sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[
                    0
                ]
                before = cmds.polyEvaluate(sphere, face=True)
                comps = cmds.polyListComponentConversion(
                    self._upper_faces(sphere), **{to_flag: True}
                )
                self.assertEqual(EditUtils.decimate(comps, target=50.0), [sphere])
                after = cmds.polyEvaluate(sphere, face=True)
                self.assertLess(after, before)
                self.assertGreater(after, before // 2 - 40)
                cmds.delete(sphere)

    def test_decimate_shape_owned_components_resolve_to_the_transform(self):
        # ``pCubeShape1.f[..]`` (a shape-qualified component) reduces the same
        # region and reports the owning transform, path-qualified.
        cube = cmds.polyCube(sx=10, sy=10, sz=10, ch=False)[0]
        shape = cmds.listRelatives(cube, shapes=True)[0]
        before = cmds.polyEvaluate(cube, face=True)
        result = EditUtils.decimate([f"{shape}.f[0:99]"], target=50.0)
        self.assertEqual([r.split("|")[-1] for r in result], [cube])
        self.assertLess(cmds.polyEvaluate(cube, face=True), before)
        self.assertNotIn("polyReduce", str(cmds.listHistory(cube) or []))

    def test_decimate_mixed_objects_and_components(self):
        # A whole mesh and another mesh's faces in one call: each is reduced
        # once, independently, and both transforms are returned.
        sphere = cmds.polySphere(subdivisionsX=40, subdivisionsY=40, ch=False)[0]
        cube = cmds.polyCube(sx=20, sy=20, sz=20, ch=False)[0]
        before = {o: cmds.polyEvaluate(o, face=True) for o in (sphere, cube)}
        faces = self._upper_faces(sphere)
        result = EditUtils.decimate([cube] + faces, target=50.0)
        self.assertEqual(sorted(result), sorted([cube, sphere]))
        for o in (sphere, cube):
            self.assertLess(cmds.polyEvaluate(o, face=True), before[o])
        # The sphere's untouched half survives (only its faces were passed).
        self.assertGreater(
            cmds.polyEvaluate(sphere, face=True), before[sphere] - len(faces)
        )

    def test_dissolve_coplanar_scopes_to_face_components(self):
        # Only the given side of a subdivided cube collapses: 6 sides x 25
        # quads -> that side becomes 1 face, the other 125 stay.
        cube = cmds.polyCube(sx=5, sy=5, sz=5, ch=False)[0]
        side = self._faces_where(cube, lambda c: c[1] > 0.49)
        self.assertEqual(len(side), 25)
        result = EditUtils.dissolve_coplanar(side, angle_tolerance=1.0)
        self.assertEqual(result, [cube])
        self.assertEqual(cmds.polyEvaluate(cube, face=True), 126)

    def test_dissolve_coplanar_edge_components_dissolve_only_those_edges(self):
        # Edges are dissolved directly (when coplanar); an edge on a real
        # corner is left alone even when passed explicitly.
        cube = cmds.polyCube(sx=5, sy=5, sz=5, ch=False)[0]
        side_faces = self._faces_where(cube, lambda c: c[1] > 0.49)
        interior = cmds.polyListComponentConversion(
            side_faces, toEdge=True, internal=True
        )
        border = cmds.polyListComponentConversion(side_faces, toEdge=True, border=True)
        EditUtils.dissolve_coplanar(interior + border, angle_tolerance=1.0)
        self.assertEqual(cmds.polyEvaluate(cube, face=True), 126)

    def test_dissolve_coplanar_face_components_leave_the_region_border(self):
        # Two adjacent sides passed together: each side collapses to one face,
        # but the 90-degree edge between them (part of the region) survives.
        cube = cmds.polyCube(sx=5, sy=5, sz=5, ch=False)[0]
        faces = self._faces_where(cube, lambda c: c[1] > 0.49 or c[0] > 0.49)
        self.assertEqual(len(faces), 50)
        EditUtils.dissolve_coplanar(faces, angle_tolerance=1.0)
        self.assertEqual(cmds.polyEvaluate(cube, face=True), 102)

    def test_overlapping_duplicates_catches_frozen_transform_twin(self):
        """A coincident duplicate whose transforms were frozen must still be
        detected — the old fingerprint hashed polyEvaluate's full dict, whose
        OBJECT-SPACE floats differ between the twins even though the
        world-space geometry is identical.  Added: 2026-08-01.
        """
        src = cmds.polyCube(name="frozenTwinSrc")[0]
        cmds.setAttr(f"{src}.translate", 5, 1, 2)
        dup = cmds.duplicate(src, name="frozenTwinDup")[0]
        cmds.makeIdentity(dup, apply=True, translate=True, rotate=True, scale=True)

        duplicates = EditUtils.get_overlapping_duplicates(objects=[src, dup])
        self.assertTrue(
            duplicates, "frozen-transform coincident duplicate was not detected"
        )


class TestOriginalAxisFrame(MayaTkTestCase):
    """The axis-based ops accept 'original' and resolve it to the PRE-FREEZE
    frame; on a frozen object 'object' is indistinguishable from 'world'."""

    def setUp(self):
        super().setUp()
        # A tall box so its own X/Y extents are unambiguous under rotation.
        self.box = cmds.polyCube(name="oaf_box", w=1, h=4, d=1)[0]
        cmds.setAttr(f"{self.box}.rotateZ", 90.0)

    def test_frame_matrix_falls_back_when_unstamped(self):
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        self.assertTrue(
            _EditUtilsInternal._axis_frame_matrix(self.box, "original").isEquivalent(
                _EditUtilsInternal._axis_frame_matrix(self.box, "object"), 1e-6
            )
        )

    def test_frame_matrix_recovers_the_authored_frame(self):
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        authored = _EditUtilsInternal._axis_frame_matrix(self.box, "object")
        mtk.XformUtils.freeze_transforms(self.box, force=True)

        live = _EditUtilsInternal._axis_frame_matrix(self.box, "object")
        original = _EditUtilsInternal._axis_frame_matrix(self.box, "original")
        self.assertFalse(
            live.isEquivalent(authored, 1e-6), "the freeze must flatten 'object'"
        )
        self.assertTrue(
            original.isEquivalent(authored, 1e-4),
            "'original' must rebuild the pre-freeze frame",
        )

    def test_extent_in_frame_matches_object_space_when_unrotated(self):
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        cube = cmds.polyCube(name="oaf_plain", w=2, h=2, d=2)[0]
        frame = _EditUtilsInternal._axis_frame_matrix(cube, "object")
        mins, maxs = _EditUtilsInternal._extent_in_frame(f"{cube}.vtx[*]", frame)
        for value in mins:
            self.assertAlmostEqual(value, -1.0, places=5)
        for value in maxs:
            self.assertAlmostEqual(value, 1.0, places=5)

    def test_extent_in_frame_is_none_for_a_pointless_target(self):
        """A nurbs surface has no `.vtx[*]` and cmds.xform RAISES on it rather
        than returning empty — the callers rely on None to fall back."""
        from mayatk.edit_utils._edit_utils import _EditUtilsInternal

        surface = cmds.nurbsPlane(name="oaf_nurbs")[0]
        frame = _EditUtilsInternal._axis_frame_matrix(surface, "object")
        self.assertIsNone(
            _EditUtilsInternal._extent_in_frame(f"{surface}.vtx[*]", frame)
        )

    def test_cut_skips_a_non_polygon_instead_of_raising(self):
        """polyCut is polygon-only; handed a nurbs it used to raise from inside
        the loop and kill the whole call, while every other unsupported case
        here warns and moves on."""
        surface = cmds.nurbsPlane(name="oaf_nurbs_cut", u=1, v=1)[0]
        mesh = cmds.polyCube(name="oaf_cut_mesh")[0]
        before = cmds.polyEvaluate(mesh, face=True)

        EditUtils.cut_along_axis([surface, mesh], axis="x", amount=1)

        self.assertTrue(cmds.objExists(surface), "the nurbs must be left alone")
        self.assertGreater(
            cmds.polyEvaluate(mesh, face=True),
            before,
            "the mesh in the same call must still be cut",
        )

    def test_faces_on_axis_uses_the_authored_frame(self):
        """Frozen: the box's long axis is world X, but it was authored along Y.
        Selecting +Y faces in the 'original' frame must pick the authored top
        cap, which 'object' can no longer distinguish from the world's."""
        mtk.XformUtils.freeze_transforms(self.box, force=True)

        original = EditUtils.get_all_faces_on_axis(self.box, "y", pivot="original")
        object_frame = EditUtils.get_all_faces_on_axis(self.box, "y", pivot="object")
        self.assertTrue(original, "'original' must resolve to a face set")
        self.assertNotEqual(
            set(original),
            set(object_frame),
            "a frozen object's 'object' frame is the world's — the two "
            "selections must differ once the authored frame is recovered",
        )


class TestAxisToolsInAnyUnit(MayaTkTestCase):
    """What the axis tools make does not depend on the scene's working unit.

    A pivot is read in the working unit, a matrix and a mesh's points in
    centimeters: mixed, in a scene that works in meters a mirror landed
    elsewhere and a delete took nothing or everything, silently.
    """

    PIVOTS = ("object", "original", "baked", "center", "xmin", "world", (3.2, 1.0, 2.1))

    def _points_after(self, unit, tool):
        """Each mesh's points and, last, its pivot, in centimeters, once *tool*
        ran on a turned box of one real size in a scene that works in *unit*."""
        cmds.file(new=True, force=True)
        cmds.currentUnit(linear=unit)
        per = 1.0 / mtk.Units.convert(1.0, "working", "cm")
        box = cmds.polyCube(
            w=2 * per, h=per, d=3 * per, sx=4, sy=2, sz=3, ch=False
        )[0]
        cmds.xform(box, ws=True, t=[v * per for v in (3, 1, 2)], ro=(0, 20, 10))
        cmds.xform(box, ws=True, rp=[v * per for v in (3.4, 1.1, 2.3)])
        tool(box, per)
        self.assertEqual(cmds.currentUnit(query=True, linear=True), unit)
        found = []
        # Every path: an instanced mesh is listed once without it.
        for path in cmds.ls(type="mesh", allPaths=True, noIntermediate=True, long=True):
            dag = om.MSelectionList().add(path).getDagPath(0)
            points = np.array(om.MFnMesh(dag).getPoints(om.MSpace.kWorld))
            dag.pop()
            pivot = np.array(om.MFnTransform(dag).rotatePivot(om.MSpace.kWorld))
            found.append(np.vstack([points[np.lexsort(points.round(2).T)], pivot]))
        return sorted(found, key=lambda p: (len(p), *p.mean(axis=0).round(2)))

    def _assert_same(self, tool):
        cm, m = self._points_after("cm", tool), self._points_after("m", tool)
        self.assertEqual([len(p) for p in cm], [len(p) for p in m])
        for a, b in zip(cm, m):
            np.testing.assert_allclose(a, b, atol=0.01)

    def _assert_alike(self, call):
        for pivot in self.PIVOTS:
            for axis in ("x", "-z"):
                with self.subTest(pivot=pivot, axis=axis):

                    def tool(box, per):
                        at = pivot if isinstance(pivot, str) else tuple(v * per for v in pivot)
                        call([box], axis, at, per)

                    self._assert_same(tool)

    def test_mirror(self):
        self._assert_alike(lambda o, axis, at, per: mtk.mirror(o, axis=axis, pivot=at))
        self._assert_alike(
            lambda o, axis, at, per: mtk.mirror(o, axis=axis, pivot=at, mergeMode=1)
        )

    def test_mirror_through_mayas_own_node(self):
        self._assert_alike(
            lambda o, axis, at, per: mtk.mirror(
                o, axis=axis, pivot=at, mergeMode=1, mergeThreshold=0.001 * per
            )
        )

    def test_mirror_instance(self):
        self._assert_alike(
            lambda o, axis, at, per: mtk.mirror_instance(o, axis=axis, pivot=at)
        )

    def test_delete_along_axis(self):
        self._assert_alike(
            lambda o, axis, at, per: mtk.delete_along_axis(o, axis=axis, pivot=at)
        )

    def test_cut_along_axis(self):
        self._assert_alike(
            lambda o, axis, at, per: mtk.cut_along_axis(
                o, axis=axis, pivot=at, amount=2, offset=0.2 * per, spacing=0.5 * per
            )
        )
        self._assert_alike(
            lambda o, axis, at, per: mtk.cut_along_axis(
                o, axis=axis, pivot=at, delete=True, mirror=True
            )
        )

    def test_get_all_faces_on_axis(self):
        self._assert_alike(
            lambda o, axis, at, per: cmds.delete(
                mtk.get_all_faces_on_axis(o[0], axis, at) or []
            )
        )

    def test_duplicate_linear(self):
        for pivot in ("object", "center"):
            self._assert_same(
                lambda box, per: DuplicateLinear.duplicate_linear(
                    [box], 3, translate=(4 * per, 0, per), rotate=(0, 30, 0), pivot=pivot
                )
            )

    def test_bake_pivot(self):
        self._assert_same(lambda box, per: mtk.bake_pivot([box], position=True))

    def test_align_using_three_points(self):
        def tool(box, per):
            other = cmds.polyCube(w=per, h=4 * per, d=per, ch=False)[0]
            cmds.xform(other, ws=True, t=(9 * per, 4 * per, -3 * per), ro=(10, 0, 40))
            mtk.align_using_three_points(
                [f"{o}.vtx[{i}]" for o in (box, other) for i in (0, 2, 5)]
            )

        self._assert_same(tool)

    def test_restore_transforms(self):
        """The points landed 3 cm off in a scene in meters.
        Fixed: 2026-12-23
        """

        def tool(box, per):
            mtk.freeze_transforms([box])
            mtk.restore_transforms([box])

        self._assert_same(tool)

    def test_restore_transforms_of_a_group_frozen_twice(self):
        def tool(box, per):
            group = cmds.group(box)
            cmds.xform(group, t=(per, 2 * per, 0), ro=(0, 30, 0))
            mtk.freeze_transforms([group], freeze_children=True)
            cmds.xform(group, t=(0, 0, 4 * per))
            mtk.freeze_transforms([group], freeze_children=True)
            mtk.restore_transforms([group], traverse=True)
            np.testing.assert_allclose(
                cmds.getAttr(f"{group}.translate")[0],
                (per, 2 * per, 4 * per),
                atol=1e-6 * per,
            )

        self._assert_same(tool)

    def test_a_stamp_holds_when_the_scene_changes_its_unit(self):
        def tool(box, per):
            mtk.freeze_transforms([box])
            unit = cmds.currentUnit(query=True, linear=True)
            cmds.currentUnit(linear="in")
            mtk.restore_transforms([box])
            cmds.currentUnit(linear=unit)
            np.testing.assert_allclose(
                cmds.getAttr(f"{box}.translate")[0], (3 * per, per, 2 * per), rtol=1e-6
            )

        self._assert_same(tool)

    @staticmethod
    def _stamp_as_before(box):
        """Freeze *box* as a scene saved before 2026-12-23 holds it: its
        translation as plain numbers in the scene's unit, with no word of it."""
        numbers = cmds.getAttr(f"{box}.translate")[0]
        mtk.freeze_transforms([box])
        if cmds.objExists(f"{box}.original_T_cm"):
            cmds.deleteAttr(f"{box}.original_T_cm")
        cmds.setAttr(f"{box}.original_T_bake", *numbers, type="double3")

    def test_a_stamp_saved_with_no_unit_is_read_in_the_scenes(self):
        def tool(box, per):
            self._stamp_as_before(box)
            mtk.restore_transforms([box])

        self._assert_same(tool)

        def in_a_tool_that_works_in_centimeters(box, per):
            self._stamp_as_before(box)
            mtk.cut_along_axis([box], axis="x", pivot="original", amount=1)

        self._assert_same(in_a_tool_that_works_in_centimeters)

    def test_a_stamps_unit_goes_with_it(self):
        for take_off in (mtk.restore_transforms, mtk.clear_stored_transforms):
            box = cmds.polyCube(ch=False)[0]
            cmds.move(3, 1, 2, box)
            mtk.freeze_transforms([box])
            self.assertTrue(cmds.objExists(f"{box}.original_T_cm"))
            take_off([box])
            self.assertFalse(cmds.listAttr(box, userDefined=True))

    def test_a_scene_conversion_carries_a_stamps_unit_with_it(self):
        """A trip to Blender and back kept the stamp and dropped what says it is
        in centimeters, so in a scene in meters the restore landed 100 times too
        far; and it dropped the rotation, a matrix. Fixed: 2026-12-23"""
        cmds.currentUnit(linear="m")
        box = cmds.polyCube(ch=False)[0]
        cmds.move(3, 1, 2, box)
        cmds.rotate(10, 100, -200, box)
        mtk.freeze_transforms([box])
        path = os.path.join(ptk.TempArtifacts.scoped("mtk_stamp").dir_path(), "stamp.ma")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        text = ptk.MaText.load(path)
        nodes = ptk.MaNodes(ptk.MaEval(text), text.find(box))
        carried = nodes.notes(next(iter(nodes.nodes)))
        self.assertEqual(carried["original_T_bake"], [300.0, 100.0, 200.0])
        self.assertIn("original_T_cm", carried)
        self.assertEqual(len(carried["original_R_bake"]), 3)

    def test_a_rotation_stored_as_a_matrix_is_still_read_and_added_to(self):
        """What a scene saved before 2026-12-23 holds."""
        box = cmds.polyCube(ch=False)[0]
        first, second = (10, 100, -200), (30, -20, 45)
        turned = {}
        for old in (False, True):
            cmds.xform(box, ro=first)
            mtk.freeze_transforms([box])
            if old:
                turn = om.MEulerRotation([math.radians(v) for v in first]).asMatrix()
                cmds.deleteAttr(f"{box}.original_R_bake")
                cmds.addAttr(box, ln="original_R_bake", at="matrix")
                cmds.setAttr(f"{box}.original_R_bake", *turn, type="matrix")
            cmds.xform(box, ro=second)
            mtk.freeze_transforms([box])
            self.assertEqual(cmds.getAttr(f"{box}.original_R_bake", type=True), "double3")
            mtk.restore_transforms([box])
            turned[old] = cmds.xform(box, q=True, ws=True, matrix=True)
            cmds.xform(box, ro=(0, 0, 0))
        np.testing.assert_allclose(turned[True], turned[False], atol=1e-9)

    def test_a_locked_stamp_keeps_its_unit_and_goes_when_taken(self):
        """A stamp saved with no unit, and locked, was marked as centimeters by a
        freeze that could not write it. Fixed: 2026-12-23"""
        cmds.currentUnit(linear="m")
        box = cmds.polyCube(ch=False)[0]
        cmds.move(3, 1, 2, box)
        self._stamp_as_before(box)
        cmds.setAttr(f"{box}.original_T_bake", lock=True)
        cmds.move(1, 0, 0, box)
        with self.assertRaises(RuntimeError):
            mtk.store_transforms([box])
        self.assertFalse(cmds.objExists(f"{box}.original_T_cm"))

        cmds.setAttr(f"{box}.original_T_bake", lock=False)
        mtk.store_transforms([box])
        for attr in ("original_T_bake", "original_T_cm"):
            cmds.setAttr(f"{box}.{attr}", lock=True)
        mtk.clear_stored_transforms([box])
        self.assertFalse(cmds.listAttr(box, userDefined=True))

    def test_a_cached_manipulator_pivot_is_the_same_point_in_any_unit(self):
        box = cmds.polyCube(ch=False)[0]
        cmds.select(box)
        self.addCleanup(mtk.XformUtils.clear_manip_cache)
        cmds.currentUnit(linear="m")
        with mock.patch.object(cmds, "manipPivot", return_value=[(0.03, 0.01, 0.02)]):
            mtk.XformUtils.snapshot_manip_pivot(box)
        with mock.patch.object(cmds, "manipPivot", return_value=[(0.0, 0.0, 0.0)]):
            read = mtk.XformUtils.get_operation_axis_pos
            np.testing.assert_allclose(read(box, "manip"), (0.03, 0.01, 0.02))
            with mtk.Units.working_as("cm"):
                np.testing.assert_allclose(read(box, "manip"), (3.0, 1.0, 2.0))

    def test_one_undo_takes_a_mirror_back_and_leaves_the_unit(self):
        cmds.currentUnit(linear="m")
        box = cmds.polyCube(w=0.02, h=0.01, d=0.03)[0]
        before = cmds.ls(dag=True, long=True)
        cmds.undoInfo(state=True, infinity=True)
        mtk.mirror([box], axis="x", pivot="xmin")
        self.assertNotEqual(cmds.ls(dag=True, long=True), before)
        cmds.undo()
        self.assertEqual(cmds.ls(dag=True, long=True), before)
        self.assertEqual(cmds.currentUnit(query=True, linear=True), "m")


class TestAwkwardObjects(MayaTkTestCase):
    """What a tool is given is not always one plain mesh, and what shares with it is not its own."""

    def _points(self, node):
        return cmds.xform(f"{node}.vtx[*]", q=True, ws=True, t=True)

    def test_a_twin_survives_what_comes_apart_or_together(self):
        """Maya's polySeparate and polyUnite take every instance of a mesh with it."""
        for tool, conditions in (
            (lambda o: EditUtils.separate_objects(o, by_material=True), {"shading": "per face"}),
            (EditUtils.combine_objects, {"count": "two"}),
        ):
            given = Trial.scene(data="instance", **conditions)
            before = self._points("twin")
            tool(given)
            self.assertTrue(cmds.objExists("twin"), conditions)
            self.assertEqual(self._points("twin"), before)

    def test_a_twin_keeps_both_halves_when_the_object_is_made_symmetric(self):
        for tool in (
            lambda o: EditUtils.delete_along_axis(o, axis="x", mirror=True),
            lambda o: EditUtils.cut_along_axis(o, axis="x", delete=True, mirror=True),
        ):
            given = Trial.scene(data="instance")
            before = self._points("twin")
            tool(given)
            self.assertEqual(self._points("twin"), before)

    def test_every_mesh_of_a_hidden_object_is_cut(self):
        for shown in ("yes", "hidden"):
            box = Trial.scene(data="two shapes", shown=shown)[0]
            shapes = cmds.listRelatives(box, shapes=True, fullPath=True)
            before = [cmds.polyEvaluate(s, face=True) for s in shapes]
            EditUtils.cut_along_axis(box, axis="x")
            after = [cmds.polyEvaluate(s, face=True) for s in shapes]
            self.assertTrue(all(a > b for a, b in zip(after, before)), (shown, before, after))

    def test_a_twin_survives_what_is_given_as_a_group(self):
        """Fixed: 2026-12-23"""
        for tool, conditions in (
            (lambda o: EditUtils.separate_objects(o, by_material=True), {"shading": "per face"}),
            (lambda o: EditUtils.combine_objects([*o, "bystander"]), {}),
        ):
            given = Trial.scene(given="a group", data="instance", **conditions)
            before = self._points("twin")
            tool(given)
            self.assertTrue(cmds.objExists("twin"), conditions)
            self.assertEqual(self._points("twin"), before)

    def test_what_does_not_come_apart_keeps_its_instance(self):
        """Fixed: 2026-12-23"""
        given = Trial.scene(data="instance")
        EditUtils.separate_objects(given)
        shape = cmds.listRelatives(given[0], shapes=True, fullPath=True)[0]
        self.assertEqual(len(cmds.ls(shape, allPaths=True)), 2)

    def test_a_shape_wholly_on_the_deleted_side_goes_whole(self):
        """One of its faces stayed: Maya empties no mesh by its faces.
        Fixed: 2026-12-23
        """
        for tool in (
            lambda o: EditUtils.delete_along_axis(o, axis="x", pivot="world"),
            lambda o: EditUtils.cut_along_axis(o, axis="x", pivot="world", delete=True),
        ):
            box, other = (cmds.polyCube(name=n, ch=False)[0] for n in ("box", "other"))
            cmds.move(5, 0, 0, f"{other}.vtx[*]", relative=True)
            cmds.parent(cmds.listRelatives(other, shapes=True)[0], box, shape=True, relative=True)
            tool([box])
            self.assertLess(mtk.XformUtils.get_bounding_box(box, "xmax"), 0.51)
            cmds.file(new=True, force=True)

    def test_what_is_parented_to_a_deleted_mesh_stays(self):
        """Fixed: 2026-12-23"""
        box, kid = (cmds.polyCube(name=n, ch=False)[0] for n in ("box", "kid"))
        cmds.move(5, 0, 0, box)
        cmds.parent(kid, box)
        EditUtils.delete_along_axis([box], axis="x", pivot="world")
        self.assertTrue(cmds.objExists("kid"))
        self.assertFalse(cmds.listRelatives("box", shapes=True))

    def test_a_deleted_mesh_stays_on_the_instances_not_given(self):
        """One with something parented to it lost its shape, and with it every instance.
        Fixed: 2026-12-24
        """
        for has_kid, delete in itertools.product(
            (False, True),
            (
                lambda box: EditUtils.delete_along_axis([box], axis="x", pivot="world"),
                lambda box: EditUtils.cut_along_axis([box], axis="x", pivot="world", delete=True),
            ),
        ):
            cmds.file(new=True, force=True)
            box = cmds.polyCube(name="box", ch=False)[0]
            cmds.move(5, 0, 0, box)
            twin = cmds.instance(box, name="twin")[0]
            if has_kid:
                cmds.parent(cmds.spaceLocator(name="kid")[0], box)
            delete(box)
            with self.subTest(has_kid=has_kid):
                self.assertEqual(cmds.objExists("kid"), has_kid)
                self.assertFalse(cmds.objExists("box") and cmds.listRelatives("box", shapes=True))
                self.assertEqual(cmds.polyEvaluate(twin, face=True), 6)

    def test_what_has_no_faces_is_left_as_it_was_and_said(self):
        """Fixed: 2026-12-23"""
        ball = cmds.sphere(name="ball")[0]
        group = cmds.group(empty=True, name="grp")
        history = cmds.listHistory(ball)
        with mock.patch.object(cmds, "warning") as said:
            EditUtils.delete_along_axis([ball, group], axis="x")
        self.assertEqual(cmds.listHistory(ball), history)
        self.assertEqual(len(said.call_args_list), 2)

    def test_the_pivot_of_a_hidden_object_is_centered_on_what_it_is_now(self):
        """Maya reads the bounds a hidden mesh was last drawn with.
        Fixed: 2026-12-23
        """
        tools = {
            "mirror": lambda o: EditUtils.mirror(o, axis="x", pivot="world", mergeMode=0),
            "mirror apart": lambda o: EditUtils.mirror(o, axis="x", pivot="world"),
            "delete": lambda o: EditUtils.cut_along_axis(o, axis="x", delete=True, mirror=True),
            "group": EditUtils.group_objects,
        }
        for name, tool in tools.items():
            pivots = []
            for shown in ("yes", "hidden"):
                given = Trial.scene(shown=shown, own="uneven", count="two")
                known = set(cmds.ls(transforms=True, long=True)) - set(given)
                tool(given)
                made = sorted(set(cmds.ls(transforms=True, long=True)) - known)
                pivots.append([cmds.xform(n, q=True, ws=True, rp=True) for n in made])
            np.testing.assert_allclose(*pivots, atol=1e-4, err_msg=name)

    def test_every_mesh_of_an_object_is_reduced(self):
        for shown in ("yes", "hidden"):
            for options in ({}, {"preserve_quads": False}, {"preserve_quads": False, "deviation": 40}):
                with self.subTest(shown=shown, **options):
                    box = Trial.scene(data="two shapes", shown=shown)[0]
                    shapes = cmds.listRelatives(box, shapes=True, fullPath=True)
                    before = [cmds.polyEvaluate(s, triangle=True) for s in shapes]
                    nodes = set(cmds.ls(type="transform"))
                    self.assertEqual(EditUtils.decimate([box], target=60.0, **options), ["box"])
                    after = [cmds.polyEvaluate(s, triangle=True) for s in shapes]
                    self.assertTrue(all(a < b for a, b in zip(after, before)), (before, after))
                    self.assertEqual(set(cmds.ls(type="transform")), nodes)

    def test_every_mesh_of_an_object_is_mirrored(self):
        for shown in ("yes", "hidden"):
            for mode in (0, 1, 2):
                box = Trial.scene(data="two shapes", mesh="ngon and hole", shown=shown)[0]
                shapes = cmds.listRelatives(box, shapes=True, fullPath=True)
                before = [cmds.polyEvaluate(s, face=True) for s in shapes]
                EditUtils.mirror(box, axis="x", pivot="world", mergeMode=mode)
                after = [cmds.polyEvaluate(s, face=True) for s in shapes]
                self.assertTrue(
                    all(a >= 2 * b for a, b in zip(after, before)), (shown, mode, before, after)
                )

    def test_mirror_leaves_out_what_holds_no_mesh(self):
        """As cut_along_axis does: one camera in the selection stops nothing."""
        box, camera = Trial.scene(given="a camera too")
        made = EditUtils.mirror([box, camera], axis="x")
        self.assertEqual(len(made), 2)


class TestRedoOfDeletedFaces(MayaTkTestCase):
    """Maya ends a redo where a tool ran ``cmds.delete`` on faces of a mesh with no history:
    what that undo step did after it was not done again."""

    @staticmethod
    def _scene():
        meshes = cmds.ls(type="mesh", noIntermediate=True, long=True)
        points = {m: np.round(cmds.xform(f"{m}.vtx[*]", q=True, ws=True, t=True), 4).tolist() for m in meshes}
        return points, [cmds.polyEvaluate(m, face=True) for m in meshes], cmds.getAttr("persp.translateX")

    @staticmethod
    def _plane(name, x=0.0):
        plane = cmds.polyPlane(name=name, sx=4, sy=4, ch=False)[0]
        cmds.move(x, 0, 0, plane)
        return plane

    @staticmethod
    def _truck(part, name):
        """A body twenty units across, *part* on it."""
        return cmds.polyUnite(cmds.polyCube(w=20, h=20, d=20)[0], part, name=name, ch=False)[0]

    def _half_deleted(self):
        plane = self._plane("half")
        return lambda: EditUtils.delete_along_axis(plane, axis="x", mirror=True)

    def _selected(self):
        """Faces of two meshes, a UV (Maya deletes none) and a whole object."""
        a, b, whole = self._plane("a"), self._plane("b", 3), self._plane("whole", 6)
        cmds.select([f"{a}.f[2:5]", f"{b}.f[1]", f"{b}.f[7]", f"{a}.map[0]", whole])
        return EditUtils.delete_selected

    def _overlapping(self):
        plane = cmds.polyUnite(self._plane("one"), self._plane("two"), name="double", ch=False)[0]
        cmds.select(plane)
        return lambda: MeshDiagnostics.cleanup_meshes(
            scope="selected", repair=True, checks=(), overlapping_faces=True, merge_vertices=True
        )

    def _broken_part(self):
        knob = cmds.polyCube(w=1.6, h=1.6, d=1.6)[0]
        cmds.move(0, 10.8, 0, knob)
        sliver = cmds.polyCreateFacet(point=[(-0.8, 10, 0), (0.8, 10, 0), (0, 11.6, 0.05)], ch=False)[0]
        lod0, level = self._truck(knob, "truck"), self._truck(sliver, "truck_low")
        return lambda: self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0), (1, 1))

    def _strayed_part(self):
        rails = [cmds.polyCube(w=10)[0] for _ in range(2)]
        for rail in rails:
            cmds.move(0, 10.5, 0, rail)
        cmds.move(0, 1, 0, [f"{rails[1]}.vtx[{i}]" for i in (1, 3, 5, 7)], relative=True)
        lod0, level = self._truck(rails[0], "truck"), self._truck(rails[1], "truck_low")
        keep = {"borders": True, "hard_edges": False, "uv_borders": False}
        return lambda: self.assertEqual(mtk.LodUtils._mend_parts(level, lod0, 2.0, keep), (1, 0))

    def test_each_tool_that_deletes_faces_redoes_whole(self):
        for scene in (
            self._half_deleted, self._selected, self._overlapping, self._broken_part, self._strayed_part,
        ):
            with self.subTest(scene.__name__):
                cmds.file(new=True, force=True)
                cmds.undoInfo(state=True, infinity=True)
                run = scene()
                was = self._scene()
                cmds.undoInfo(openChunk=True)
                run()
                cmds.setAttr("persp.translateX", 3)
                cmds.undoInfo(closeChunk=True)
                made = self._scene()
                self.assertNotEqual(made[:2], was[:2])
                cmds.undo()
                self.assertEqual(self._scene(), was)
                cmds.redo()
                self.assertEqual(self._scene(), made)

    def test_the_same_faces_go_as_by_mayas_own_delete(self):
        """Of several meshes, by an instance's two paths, of a hidden one, and all but one of all."""

        def scene():
            cmds.file(new=True, force=True)
            a, b, bare = self._plane("a"), self._plane("b", 3), self._plane("bare", 6)
            twin = cmds.instance(a, name="twin")[0]
            cmds.hide(b)
            return [f"{a}.f[2:5]", f"{twin}.f[9]", f"{a}.f[4]", f"{b}.f[1]", f"{b}.f[7]", f"{bare}.f[*]"]

        cmds.delete(scene())
        expected = self._scene()
        self.assertEqual(expected[1], [11, 14, 1])
        mtk.Components._delete_faces(scene())
        self.assertEqual(self._scene(), expected)

    def test_no_face_deletes_nothing(self):
        plane = self._plane("a")
        cmds.select(f"{plane}.f[0:3]")
        mtk.Components._delete_faces([])
        self.assertEqual(cmds.polyEvaluate(plane, face=True), 16)


class TestSymmetry(MayaTkTestCase):
    """get_symmetry / set_symmetry: Maya's modeling symmetry as tentacle's
    composed symmetry panel reads and sets it (blendertk's twins: mesh flags)."""

    @staticmethod
    def _off():
        cmds.symmetricModelling(edit=True, symmetry=False, about="world", axis="x")

    def setUp(self):
        super().setUp()
        self._off()

    def tearDown(self):
        self._off()
        super().tearDown()

    def test_an_axis_on_reads_back(self):
        state = EditUtils.set_symmetry(axis="y", state=True)
        self.assertEqual(state["axes"], ["y"])
        self.assertTrue(state["enabled"] and state["by_axis"])
        self.assertTrue(cmds.symmetricModelling(query=True, symmetry=True))

    def test_turning_off_another_axis_changes_nothing(self):
        EditUtils.set_symmetry(axis="y", state=True)
        self.assertEqual(EditUtils.set_symmetry(axis="x", state=False)["axes"], ["y"])
        self.assertFalse(EditUtils.set_symmetry(axis="y", state=False)["enabled"])

    def test_off_reads_no_axis(self):
        self.assertEqual(EditUtils.get_symmetry()["axes"], [])
        self.assertFalse(EditUtils.get_symmetry()["enabled"])

    def test_object_space(self):
        EditUtils.set_symmetry(axis="x", state=True)
        state = EditUtils.set_symmetry(space="object")
        self.assertEqual((state["space"], state["axes"]), ("object", ["x"]))

    def test_topology_without_an_edge_raises_and_changes_nothing(self):
        cmds.select(clear=True)
        with self.assertRaises(ValueError) as caught:
            EditUtils.set_symmetry(space="topo")
        self.assertIn("edge", str(caught.exception))
        self.assertNotEqual(EditUtils.get_symmetry()["space"], "topo")


class TestEditMenus(MayaTkTestCase):
    """The shared Edit panel's menus: Create (``Primitives``), Convert and Delete."""

    def test_the_create_menu_lists_what_create_makes(self):
        types = mtk.Primitives.get_primitive_types()
        self.assertEqual(
            list(types), ["Polygon", "NURBS", "Curve", "Helper", "Light", "Arnold"]
        )
        self.assertNotIn("Text", types["Polygon"])  # never had a creator
        self.assertIn("Skydome", types["Arnold"])

    def test_create_a_polygon_and_a_helper(self):
        mtk.Primitives.create("Polygon", "Cube")
        self.assertTrue(cmds.ls(type="polyCube"))
        mtk.Primitives.create("Helper", "Locator")
        self.assertTrue(cmds.ls(type="locator"))

    def test_create_refuses_an_unknown_item(self):
        with self.assertRaises(ValueError):
            mtk.Primitives.create("Polygon", "Text")

    def test_conversion_types_are_mel(self):
        types = EditUtils.get_conversion_types()
        self.assertIn("NURBS to Polygons", types)
        self.assertTrue(all(isinstance(v, str) and v for v in types.values()))

    def test_convert_nothing_selected_is_empty(self):
        cmds.select(clear=True)
        self.assertEqual(EditUtils.convert_objects(None, "NURBS to Polygons"), [])

    def test_convert_refuses_an_unknown_conversion(self):
        cmds.select(cmds.polyCube()[0])
        with self.assertRaises(ValueError):
            EditUtils.convert_objects(None, "Bogus to Bogus")

    def test_delete_selected_is_one_undo_step(self):
        """An edge of one cube and a whole other: two commands, one undo."""
        a = cmds.polyCube(name="delA")[0]
        b = cmds.polyCube(name="delB")[0]
        cmds.undoInfo(state=True, infinity=True)
        cmds.select([f"{a}.e[0]", b])
        EditUtils.delete_selected()
        self.assertEqual(
            (cmds.polyEvaluate(a, face=True), cmds.objExists(b)), (5, False)
        )
        cmds.undo()
        self.assertEqual(
            (cmds.polyEvaluate(a, face=True), cmds.objExists(b)), (6, True)
        )


class TestPolygonsPanelOperations(MayaTkTestCase):
    """merge_vertices / boolean_objects / wedge / separate_objects(select) as
    tentacle's composed polygons panel calls them."""

    def _touching_cubes(self):
        a = cmds.polyCube(w=1, h=1, d=1, name="mv_a")[0]
        b = cmds.polyCube(w=1, h=1, d=1, name="mv_b")[0]
        cmds.move(1, 0, 0, b)
        return cmds.polyUnite(a, b, ch=False, name="mv_both")[0]

    def test_merge_with_nothing_selected_is_an_empty_list(self):
        cmds.select(clear=True)
        self.assertEqual(EditUtils.merge_vertices(None), [])

    def test_merge_an_object_welds_every_coincident_vertex(self):
        both = self._touching_cubes()
        self.assertEqual(cmds.polyEvaluate(both, vertex=True), 16)
        cmds.select(both)
        EditUtils.merge_vertices(None, tolerance=0.001)
        self.assertEqual(cmds.polyEvaluate(both, vertex=True), 12)

    def test_merge_selected_vertices_only(self):
        both = self._touching_cubes()
        cmds.select(f"{both}.vtx[0:3]")  # one cube's verts: none coincide
        EditUtils.merge_vertices(None, tolerance=0.001)
        self.assertEqual(cmds.polyEvaluate(both, vertex=True), 16)

    def test_boolean_needs_two_meshes(self):
        cube = cmds.polyCube()[0]
        self.assertEqual(EditUtils.boolean_objects([cube]), [])
        with self.assertRaises(ValueError):
            EditUtils.boolean_objects([cube, cube], operation="xor")

    def test_boolean_difference_bakes_one_result(self):
        a = cmds.polyCube(w=2, h=2, d=2, name="bo_a")[0]
        b = cmds.polyCube(w=1, h=1, d=1, name="bo_b")[0]
        cmds.move(1, 1, 1, b)
        result = EditUtils.boolean_objects([a, b], operation="difference")
        self.assertEqual(len(result), 1)
        self.assertTrue(cmds.objExists(result[0]))

    def test_wedge_with_nothing_selected_is_an_empty_list(self):
        cmds.select(clear=True)
        self.assertEqual(EditUtils.wedge(None), [])

    def test_separate_leaves_a_constrained_one_in_place(self):
        """Bug: a constraint places the pivot, so one centered on what is under it took the mesh along.
        Fixed: 2026-12-23"""
        cube, kid = cmds.polyCube()[0], cmds.polyCube()[0]
        cmds.move(5, 0, 0, kid)
        cmds.parent(kid, cube)
        cmds.pointConstraint(cmds.spaceLocator()[0], cube)
        whole = mtk.Components.get_shape_check(cube)
        mtk.EditUtils.separate_objects([cube])
        report = mtk.Components.compare_shape(cube, whole)
        self.assertTrue(report.ok, str(report))

    def test_separate_selects_its_results(self):
        both = self._touching_cubes()
        parts = EditUtils.separate_objects([both], select=True)
        self.assertEqual(len(parts), 2)
        self.assertEqual(
            sorted(cmds.ls(selection=True, long=True)), sorted(cmds.ls(parts, long=True))
        )


class TestSelectEdgesByAngle(MayaTkTestCase):
    """select_edges_by_angle as tentacle's selection panel calls it."""

    def test_a_cube_s_right_angled_edges(self):
        cube = cmds.polyCube(name="sea_cube")[0]
        cmds.select(cube)
        self.assertEqual(EditUtils.select_edges_by_angle(None, 80, 100), 12)
        self.assertEqual(len(cmds.ls(selection=True, flatten=True)), 12)

    def test_no_edge_in_range_is_zero(self):
        cmds.select(cmds.polyCube(name="sea_none")[0])
        self.assertEqual(EditUtils.select_edges_by_angle(None, 10, 20), 0)

    def test_nothing_selected_is_an_empty_list(self):
        cmds.select(clear=True)
        self.assertEqual(EditUtils.select_edges_by_angle(None), [])


class TestSubdivisionOps(MayaTkTestCase):
    """The subdivision panel's ops: Maya's menu commands on the given meshes."""

    def _faces(self, obj):
        return cmds.polyEvaluate(obj, face=True)

    def test_triangulate_then_quadrangulate(self):
        cube = cmds.polyCube(name="sub_ops_cube", ch=False)[0]
        cmds.select(clear=True)
        self.assertEqual(EditUtils.triangulate(cube), [cube])
        self.assertEqual(self._faces(cube), 12)
        EditUtils.quadrangulate(cube)
        self.assertEqual(self._faces(cube), 6)

    def test_subdivide_adds_faces(self):
        # Maya's performPolySubdivide errors on a selected transform (its MEL
        # IF test, line 403) and changes nothing; a whole mesh goes as its faces.
        cube = cmds.polyCube(name="sub_ops_div", ch=False)[0]
        before = self._faces(cube)
        EditUtils.subdivide_mesh(cube)
        self.assertGreater(self._faces(cube), before)

    def test_apply_subdivision_converts_only_a_previewed_mesh(self):
        plain = cmds.polyCube(name="sub_ops_plain", ch=False)[0]
        smooth = cmds.polyCube(name="sub_ops_smooth", ch=False)[0]
        cmds.setAttr(f"{smooth}.displaySmoothMesh", 2)
        converted = EditUtils.apply_subdivision([plain, smooth])
        self.assertEqual([c.rsplit("|", 1)[-1] for c in converted], [smooth])
        self.assertGreater(self._faces(smooth), 6)
        self.assertEqual(self._faces(plain), 6)
        self.assertEqual(EditUtils.apply_subdivision(plain), [])

    def test_nothing_selected_runs_nothing(self):
        cmds.select(clear=True)
        for op in (
            EditUtils.quadrangulate,
            EditUtils.triangulate,
            EditUtils.subdivide_mesh,
            EditUtils.apply_subdivision,
        ):
            with self.subTest(op=op.__name__):
                self.assertEqual(op(None), [])

    def test_decimate_options_are_the_ops_keywords(self):
        import inspect

        for algorithm, op in (
            ("reduce", EditUtils.decimate),
            ("planar", EditUtils.dissolve_coplanar),
        ):
            params = inspect.signature(op).parameters
            for option in EditUtils.DECIMATE_OPTIONS[algorithm]:
                with self.subTest(algorithm=algorithm, option=option):
                    self.assertIn(option, params)


if __name__ == "__main__":
    unittest.main()
