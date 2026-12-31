# !/usr/bin/python
# coding=utf-8
"""``UvUtils.get_uv_check`` / ``compare_uvs`` and the one rule a lightmap's layout is held to
(``UvDiagnostics.is_bakeable_lightmap``), on meshes whose answer is known. What the check itself
says is pythontk's to prove (``pythontk/tests/test_uv_check.py``); this proves Maya hands it the
layout Maya draws. Blender's half: ``blendertk/tests/test_uv_check.py``."""

import os
import sys
from unittest import mock

import maya.api.OpenMaya as om
import maya.cmds as cmds
import numpy as np
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics
from mayatk.edit_utils._edit_utils import EditUtils
from mayatk.testing.trial_host import MayaTrialHost
from mayatk.uv_utils._uv_pack import _UvPackInternal
from mayatk.uv_utils._uv_utils import UvUtils

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "pythontk", "tests", "fixtures"))
import uv_layouts  # noqa: E402


def made(points, faces, uvs, name="layout"):
    """A mesh of *faces* (vertex numbers, any lengths) with *uvs* a corner of each, as its shape."""
    corners = [int(v) for face in faces for v in face]
    mesh = om.MFnMesh()
    node = mesh.create([om.MPoint(*map(float, p)) for p in points], [len(f) for f in faces], corners)
    node = cmds.rename(om.MFnDagNode(node).fullPathName(), name)
    shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
    mesh = om.MFnMesh(om.MSelectionList().add(shape).getDagPath(0))
    rows = [np.asarray(row, dtype=float) for row in uvs]
    laid = [bool(np.isfinite(row).all()) for row in rows]
    # An application keeps one UV where corners of one vertex share it.
    flat = np.c_[np.nan_to_num(np.concatenate(rows)), corners]
    unique, ids = np.unique(np.round(flat, 12), axis=0, return_inverse=True)
    mesh.setUVs(unique[:, 0].tolist(), unique[:, 1].tolist(), "map1")
    used = np.repeat(laid, [len(row) for row in rows])
    mesh.assignUVs(
        [len(row) if has else 0 for row, has in zip(rows, laid)], ids.reshape(-1)[used].tolist(), "map1"
    )
    return shape


class TestTheLightmapRule(MayaTkTestCase):
    def test_every_known_layout_is_told_for_what_it_is(self):
        for layout in uv_layouts.cases():
            with self.subTest(layout.name):
                shape = made(layout.points, layout.faces, layout.uvs)
                self.assertEqual(UvDiagnostics.is_bakeable_lightmap(shape, "map1"), not layout.fault)
                report = UvUtils.get_uv_check(shape, "map1").report(ptk.UvLimits.lightmap())
                self.assertEqual([i.code for i in report.issues], [layout.fault] if layout.fault else [])

    def test_asking_leaves_the_current_set_alone(self):
        cube = cmds.polyCube(ch=False)[0]
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="lightmap")
        cmds.polyUVSet(cube, currentUVSet=True, uvSet="map1")
        UvDiagnostics.is_bakeable_lightmap(cube, "lightmap")
        self.assertEqual(cmds.polyUVSet(cube, query=True, currentUVSet=True), ["map1"])

    def test_the_limit_is_a_texel_of_the_map_asked_for(self):
        """Half a texel over at 1024 is two at 4096."""
        layout = next(row for row in uv_layouts.cases() if row.name == "over by half a texel")
        shape = made(layout.points, layout.faces, layout.uvs)
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "map1", 1024))
        self.assertFalse(UvDiagnostics.is_bakeable_lightmap(shape, "map1", 4096))

    def test_an_artists_layout_a_hair_over_itself_is_kept_and_a_collapsed_one_is_remade(self):
        """A layout refused is replaced: one half a texel over was, one collapsed was kept."""
        rows = {row.name: row for row in uv_layouts.cases()}
        for name, map_size, kept in (
            ("over by half a texel", 1024, True),
            ("over by half a texel", 4096, False),
            ("one island of two on one point", 1024, False),
        ):
            with self.subTest(name, map_size=map_size):
                layout = rows[name]
                shape = made(layout.points, layout.faces, layout.uvs)
                cmds.polyUVSet(shape, copy=True, uvSet="map1", newUVSet="lightmap")
                before = UvUtils.get_uv_check(shape, "lightmap")
                UvUtils.create_lightmap_uvs([shape], map_size=map_size, quiet=True)
                self.assertEqual(UvUtils.compare_uvs(shape, before, "lightmap").ok, kept)
                self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "lightmap"))

    def test_a_made_layout_that_does_not_bake_is_named_with_what_is_wrong_with_it(self):
        cube, faults = cmds.polyCube(name="slid", ch=False)[0], UvDiagnostics._lightmap_faults

        def slid(shape, uv_set, map_size):
            """What is wrong with the layout, had the projection laid it a square aside."""
            cmds.polyEditUV(f"{shape}.map[*]", uvSetName=uv_set, uValue=1, relative=True)
            return faults(shape, uv_set, map_size)

        with (
            mock.patch.object(UvDiagnostics, "_lightmap_faults", side_effect=slid),
            mock.patch.object(cmds, "warning") as warned,
        ):
            (made_,) = UvUtils.create_lightmap_uvs([cube], quiet=True).values()
        self.assertFalse(made_["bakeable"])
        (said,) = [str(call.args[0]) for call in warned.call_args_list]
        self.assertIn("slid", said)
        self.assertRegex(said, "6 faces reach outside the 0-1 square, by up to [0-9.]+")
        self.assertNotIn("lie on others", said)

    def test_a_set_that_is_not_there_does_not_bake(self):
        cube = cmds.polyCube(ch=False)[0]
        self.assertFalse(UvDiagnostics.is_bakeable_lightmap(cube, "lightmap"))
        self.assertFalse(UvDiagnostics.is_bakeable_lightmap(cube, ""))


class TestTheLayoutMayaDraws(MayaTkTestCase):
    """A face is cut as Maya cuts it. A fan from its first corner reaches outside a concave one."""

    #: An L whose first corner does not see its last arm, and a square in its notch.
    ELL = [(0, 0), (2, 0), (2, 2), (1, 2), (1, 1), (0, 1)]
    NOTCH = [(0, 1), (1, 1), (1, 2), (0, 2)]

    def pair(self):
        """The two as one mesh, the square standing off the L in space."""
        flat = np.array(self.ELL[1:] + self.ELL[:1] + self.NOTCH, dtype=float)
        points = np.c_[flat, np.r_[np.zeros(6), np.ones(4)]]
        return made(points, [range(6), range(6, 10)], [flat[:6] / 2, flat[6:] / 2], "ell")

    @staticmethod
    def area(rows):
        one, two = rows[:, 1] - rows[:, 0], rows[:, 2] - rows[:, 0]
        return float(np.abs(one[:, 0] * two[:, 1] - one[:, 1] * two[:, 0]).sum() / 2)

    def test_a_concave_face_covers_itself_and_no_more(self):
        shape = self.pair()
        self.assertAlmostEqual(self.area(UvUtils.get_uv_triangles(shape)), 1.0, places=6)
        uvs, points = UvUtils.get_uv_world_triangles(shape)
        self.assertAlmostEqual(self.area(uvs), 1.0, places=6)
        self.assertAlmostEqual(self.area(points[..., :2]), 4.0, places=6)

    def test_an_island_in_anothers_notch_lies_on_nothing(self):
        shape = self.pair()
        self.assertEqual(UvUtils.get_uv_check(shape).overlap().faces, [])
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "map1"))
        self.assertEqual(_UvPackInternal._island_overlaps([(shape, None)]), 0)

    def test_a_packs_areas_are_the_concave_faces_own(self):
        areas = _UvPackInternal._uv_arrays(self.pair(), areas=True)[4]
        self.assertAlmostEqual(float(areas.sum()), 4.0, places=6)


class TestTheHalves(MayaTkTestCase):
    def test_faces_keep_their_numbers_past_one_with_no_uvs(self):
        plane = cmds.polyPlane(sx=3, sy=2, ch=False)[0]
        cmds.polyMapDel(f"{plane}.f[1]", ch=False)
        check = UvUtils.get_uv_check(plane)
        self.assertEqual((check.faces, check.report().unmapped), (6, [1]))
        before = UvUtils.get_uv_check(plane)
        cmds.polyEditUV(cmds.polyListComponentConversion(f"{plane}.f[3]", toUV=True), uValue=0.01, relative=True)
        moved = UvUtils.compare_uvs(plane, before).moved
        self.assertIn(3, moved)
        self.assertNotIn(1, moved)

    def test_a_layout_is_kept_through_a_move_and_a_new_order_of_faces(self):
        ball = cmds.polySphere(sx=8, sy=6, ch=False)[0]
        cmds.xform(ball, translation=(5, 1, 2), rotation=(10, 20, 30))
        before = UvUtils.get_uv_check(ball)
        cut = cmds.duplicate(ball)[0]
        cmds.polyTriangulate(cut, ch=False)
        change = UvUtils.compare_uvs(cut, before)
        self.assertEqual((change.ok, change.matched), (True, "place"))
        cmds.xform(ball, translation=(-5, 0, 0))
        change = UvUtils.compare_uvs(ball, before)
        self.assertEqual((change.ok, change.matched), (True, "number"))

    def test_faces_turned_over_keep_their_uvs_wherever_the_mesh_went(self):
        ball, kid = cmds.polySphere(sx=8, sy=6, ch=False)[0], cmds.polyCube(ch=False)[0]
        cmds.parent(kid, ball)
        for node in (ball, kid):  # the kid's mirror undoes its parent's, so a freeze turns one over
            cmds.setAttr(f"{node}.scaleX", -1)
        before = UvUtils.get_uv_check(ball)
        cmds.polyNormal(f"{ball}.f[3:9]", normalMode=0, userNormalMode=1, ch=False)
        self.assertEqual(UvUtils.compare_uvs(ball, before)[2:], ([], [], "number"))
        cmds.move(0, 4, 0, ball)
        cmds.makeIdentity(ball, apply=True)
        change = UvUtils.compare_uvs(ball, before)
        self.assertEqual((change.ok, change.matched), (True, "number"), change.issues)

    def test_the_set_named_is_the_one_read(self):
        cube = cmds.polyCube(ch=False)[0]
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="second")
        first = UvUtils.get_uv_check(cube, "map1")
        cmds.polyUVSet(cube, currentUVSet=True, uvSet="second")  # polyEditUV writes the current one
        cmds.polyEditUV(f"{cube}.map[*]", uValue=0.5, relative=True)
        self.assertTrue(UvUtils.compare_uvs(cube, first, "map1").ok)
        change = UvUtils.compare_uvs(cube, first, "second")
        self.assertEqual((change.moved, round(change.drift, 5)), (list(range(6)), 0.5))

    def test_several_are_one_layout_with_the_faces_numbered_on(self):
        cube, ball = cmds.polyCube(ch=False)[0], cmds.polySphere(sx=8, sy=6, ch=False)[0]
        cmds.move(5, 0, 0, ball)
        before = UvUtils.get_uv_check([cube, ball])
        self.assertEqual(before.faces, 6 + cmds.polyEvaluate(ball, face=True))
        self.assertEqual(UvUtils.get_uv_check(ball).overlap().faces, [])
        self.assertGreater(max(before.overlap().faces), 5, "they lie on one map, so on each other")
        change = UvUtils.compare_uvs(cmds.polyUnite(cube, ball, ch=False)[0], before)
        self.assertEqual((change.ok, change.matched), (True, "number"))

    def test_one_split_among_several_is_held_by_place(self):
        cube = cmds.polyCube(ch=False)[0]
        before = UvUtils.get_uv_check(cube)
        part = cmds.duplicate(cube)[0]
        cmds.delete(f"{cube}.f[0:1]", f"{part}.f[2:5]")
        change = UvUtils.compare_uvs([cube, part], before)
        self.assertEqual((change.ok, change.matched, change.new), (True, "place", []))
        cmds.polyEditUV(f"{part}.map[*]", uValue=0.1, relative=True)
        self.assertEqual(UvUtils.compare_uvs([cube, part], before).moved, [4, 5])

    def test_a_transform_is_read_with_what_it_holds_and_its_shape_alone(self):
        cube, kid = cmds.polyCube(ch=False)[0], cmds.polyCube(ch=False)[0]
        cmds.parent(kid, cube)
        shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
        self.assertEqual([UvUtils.get_uv_check(node).faces for node in (cube, shape)], [12, 6])
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="lightmap")
        self.assertFalse(UvUtils.get_uv_check(cube, "lightmap").report().ok)
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(cube, "lightmap"), "of its own mesh alone")

    def test_two_under_one_transform(self):
        """Bug: the first one stood for both. Fixed: 2026-12-24"""
        cube, ball = cmds.polyCube(ch=False)[0], cmds.polySphere(sx=8, sy=6, ch=False)[0]
        cmds.parent(cmds.listRelatives(ball, shapes=True, fullPath=True)[0], cube, shape=True, relative=True)
        self.assertEqual(6 + 8 * 6, UvUtils.get_uv_check(cube).faces)

    def test_an_instance_is_read_once_and_those_in_a_group_each(self):
        plane = cmds.polyPlane(sx=2, sy=2, ch=False)[0]
        other = cmds.instance(plane)[0]
        cmds.move(3, 0, 0, other)
        shape = cmds.listRelatives(other, shapes=True, fullPath=True)[0]
        for name in (plane, other, shape, f"{shape}.f[1]"):
            check = UvUtils.get_uv_check(name)
            self.assertEqual((check.faces, check.overlap().faces), (4, []), name)
        self.assertGreater(UvUtils.get_uv_check(shape).points[..., 0].min(), 2)
        group = cmds.group(plane, other)
        check = UvUtils.get_uv_check([cmds.listRelatives(other, shapes=True, fullPath=True)[0], group])
        self.assertEqual((check.faces, len(check.overlap().faces)), (8, 8))

    def test_a_mesh_without_the_set_has_no_uvs_in_it(self):
        cube, ball = cmds.polyCube(ch=False)[0], cmds.polySphere(sx=8, sy=6, ch=False)[0]
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="second")
        report = UvUtils.get_uv_check([ball, cube], "second").report()
        self.assertEqual((report.mapped, report.unmapped), (6, list(range(cmds.polyEvaluate(ball, face=True)))))

    def test_what_has_no_layout_to_read(self):
        cube, group = cmds.polyCube(ch=False)[0], cmds.group(empty=True)
        self.assertIsNone(UvUtils.get_uv_check(group))
        self.assertIsNone(UvUtils.get_uv_check(cube, "gone"))
        for pair in ((cube, group), (group, cube)):
            with self.assertRaises(ValueError):
                UvUtils.compare_uvs(*pair)
        with self.assertRaises(ValueError):
            UvUtils.compare_uvs(cube, cube, "gone")


class TestWhatATrialIsTold(MayaTkTestCase):
    """``mayatk.Trial(..., keeps=["uvs"])``: a sentence of its own for each way a tool loses UVs."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="box", ch=False)[0]
        cmds.polyUVSet(self.cube, copy=True, uvSet="map1", newUVSet="second")
        cmds.move(9, 0, 0, cmds.polyCube(name="bystander", ch=False)[0])
        self.said = MayaTrialHost.CHECKS["uvs"]([self.cube])

    def test_what_keeps_them_says_nothing(self):
        cmds.rename(self.cube, "other")
        cmds.move(0, 3, 0, "other")
        self.assertEqual(self.said(), [])

    def test_a_face_that_moved_in_one_set(self):
        cmds.polyUVSet(self.cube, currentUVSet=True, uvSet="second")  # polyEditUV writes the current one
        cmds.polyEditUV(f"{self.cube}.map[*]", uValue=0.25, relative=True)
        self.assertEqual([i.sentence for i in self.said()], ["second: 6 faces have other UVs than the original, by up to 0.25."])

    def test_a_face_that_lost_them(self):
        cmds.polyMapDel(f"{self.cube}.f[2]", ch=False)  # of the current set, map1
        self.assertEqual([i.sentence for i in self.said()], ["map1: 1 face has lost its UVs."])

    def test_a_set_that_is_gone(self):
        cmds.polyUVSet(self.cube, delete=True, uvSet="second")
        self.assertEqual([i.sentence for i in self.said()], ["the UV set second is gone"])

    def test_faces_that_are_another_objects_now(self):
        kid = cmds.polySphere(name="kid", ch=False)[0]  # what the object still holds is not them
        cmds.parent(kid, self.cube)
        cmds.move(0, 0, 7, kid)
        one = cmds.duplicate(self.cube, renameChildren=True)[0]
        shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]
        cmds.delete(shape)
        self.assertEqual(self.said(), [])
        cmds.polyEditUV(f"{one}.map[*]", uValue=0.25, relative=True)
        self.assertEqual([i.sentence for i in self.said()], ["map1: 6 faces have other UVs than the original, by up to 0.25."])

    def test_faces_taken_off_an_object_are_asked_for_where_they_are(self):
        """Some of its faces go to a new object, and the UVs of those alone are ruined."""
        part = cmds.duplicate(self.cube)[0]
        cmds.delete(f"{self.cube}.f[0:1]", f"{part}.f[2:5]")
        self.assertEqual(self.said(), [])
        cmds.polyEditUV(f"{part}.map[*]", uValue=0.25, relative=True)
        self.assertEqual([i.sentence for i in self.said()], ["map1: 2 faces have other UVs than the original, by up to 0.25."])

    def test_faces_of_several_given_that_are_one_object_now(self):
        more = cmds.polyCube(name="more", ch=False)[0]
        cmds.move(0, 4, 0, more)
        said = MayaTrialHost.CHECKS["uvs"]([self.cube, more])
        EditUtils.combine_objects([self.cube, more])
        self.assertEqual(said(), [])

    def test_a_mirrored_instance_leaves_the_object_its_own(self):
        shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]
        cmds.setAttr(f"{cmds.instance(self.cube)[0]}.scaleX", -1)
        self.assertEqual((self.said(), len(cmds.ls(shape, allPaths=True))), ([], 2))

    def test_an_object_that_is_gone_or_has_no_faces_left(self):
        cmds.polyExtrudeFacet(f"{self.cube}.f[0]", ch=False)
        cmds.delete(f"{self.cube}.f[*]")
        self.assertEqual([i.sentence for i in self.said()], ["its UVs are gone"])
        cmds.delete(self.cube)
        self.assertEqual([i.sentence for i in self.said()], ["its UVs are gone"])

    def test_faces_that_went_to_a_given_object_that_had_no_mesh(self):
        bare = cmds.group(empty=True, name="bare")
        said = MayaTrialHost.CHECKS["uvs"]([bare, self.cube])
        shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]
        cmds.parent(shape, bare, shape=True, relative=True)
        cmds.delete(self.cube)
        self.assertEqual(said(), [])


if __name__ == "__main__":
    import unittest

    unittest.main()
