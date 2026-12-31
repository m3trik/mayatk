# !/usr/bin/python
# coding=utf-8
"""Test suite for EditUtils.separate_objects.

Covers the two failure modes that motivated the rewrite:

1. A connected mesh with multiple materials must split per-material when
   ``by_material=True`` (the legacy implementation short-circuited on the
   first ``polySeparate`` call, which only splits disjoint shells).

2. A mesh with disjoint shells where each shell carries multiple materials
   must split into one transform *per material per shell*, not per shell.

Also covers ``group_by_material=True`` regrouping (the mirror of
``combine_objects(group_by_material=True)``) and a combine→separate
round-trip.
"""

import re
import unittest
from typing import List
from unittest import mock

import maya.api.OpenMaya as om
import numpy as np
import mayatk as mtk
from mayatk.edit_utils._edit_utils import EditUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils._shape_record import ShapeRecord
from mayatk.node_utils._skin_record import SkinRecord
from mayatk.rig_utils.skinning import SkinUtils

from base_test import MayaTkTestCase
import maya.cmds as cmds


def _short(node: str) -> str:
    return str(node).split("|")[-1]


def _mats_on(node: str) -> List[str]:
    return MatUtils.get_mats(node) or []


class SkinnedMeshes:
    """Skinned meshes, and those with blend shapes, held to where these take them, as they come apart or
    together: a mixin of a test case."""

    @staticmethod
    def _pose(joints, angle):
        cmds.setAttr(f"{joints[1]}.rotateZ", angle)
        cmds.setAttr(f"{joints[0]}.translateY", angle / 10)

    @staticmethod
    def _corners(*meshes):
        """Where the meshes' face corners are in the world."""
        found = [mtk.CoreUtils.get_mfn_mesh(mesh) for mesh in meshes]
        return np.concatenate([np.array(fn.getPoints(4))[np.array(fn.getVertices()[1])][:, :3] for fn in found])

    @staticmethod
    def _offset(skin, driver="offset"):
        """Have a locator *driver*, made where there is none, move the second joint's bind, as a face rig does to
        take out what its parent moved."""
        node = f"{driver}_bind"
        if not cmds.objExists(driver):
            cmds.spaceLocator(name=driver)
            cmds.createNode("multMatrix", name=node)
            cmds.connectAttr(f"{driver}.worldInverseMatrix[0]", f"{node}.matrixIn[0]")
            cmds.setAttr(f"{node}.matrixIn[1]", cmds.getAttr(f"{skin}.bindPreMatrix[1]"), type="matrix")
        cmds.connectAttr(f"{node}.matrixSum", f"{skin}.bindPreMatrix[1]")

    @staticmethod
    def _shape(mesh, name, ways, node, at=1.0, **kwargs):
        """Give *mesh* a shape *name* that takes vertices by *ways*, ``{vertex: way}``, on its blendShape *node*,
        which is made where it is not there. *at* less than 1 is an in-between of the last one."""
        target = cmds.duplicate(mesh, name=name)[0]
        fn = mtk.CoreUtils.get_mfn_mesh(target)
        for vertex, way in ways.items():
            fn.setPoint(vertex, fn.getPoint(vertex) + om.MVector(way))
        if cmds.objExists(node):
            last = max(cmds.getAttr(f"{node}.weight", multiIndices=True))
            entry = (mesh, last + (at == 1), target, at)
            cmds.blendShape(node, edit=True, inBetween=at != 1, target=entry)
        else:
            cmds.blendShape(target, mesh, name=node, **kwargs)
        plug = f"{node}.{cmds.listAttr(f'{node}.weight', multi=True)[-1]}"
        cmds.setAttr(plug, 1)
        mtk.CoreUtils.get_mfn_mesh(mesh).getPoints()  # shown once: the node has the shape for itself from then on
        cmds.setAttr(plug, 0)
        cmds.delete(target)

    @staticmethod
    def _combine(boxes, **kwargs):
        """The combined mesh, and all that was warned of."""
        with mock.patch.object(cmds, "warning") as warned:
            combined = EditUtils.combine_objects(boxes, **kwargs)
        return combined, " ".join(str(call.args[0]) for call in warned.call_args_list)

    @staticmethod
    def _deformers(mesh):
        """What deforms *mesh*, the first one first."""
        return NodeUtils.get_deformers(mesh)[::-1]

    def _through(self, meshes, plugs):
        """The corners of *meshes* with each of *plugs* in turn off, half on and on, the others off. Nothing of it
        is on the undo queue."""
        with mtk.CoreUtils.undo_disabled():
            had, found = {plug: cmds.getAttr(plug) for plug in plugs}, {}
            for plug, weight in ((plug, weight) for plug in plugs for weight in (0, 0.5, 1)):
                for each in plugs:
                    cmds.setAttr(each, weight if each == plug else 0)
                found[plug, weight] = self._corners(*meshes)
            for plug, weight in had.items():
                cmds.setAttr(plug, weight)
        return found

    def assertGoThrough(self, meshes, through):
        """*meshes* go where :meth:`_through` found those they were made of."""
        now = self._through(meshes, list(dict.fromkeys(plug for plug, _ in through)))
        self.assertGreater(np.ptp([*now.values()], axis=0).max(), 0.2)
        for key, corners in through.items():
            with self.subTest(key=key):
                self.assertSameCorners(now[key], corners)

    def assertInPlace(self, meshes, corners, within=1e-4):
        """However the faces are shared out among *meshes*, each corner is where one of *corners* was."""
        self.assertSameCorners(self._corners(*meshes), corners, within)

    def assertSameCorners(self, now, corners, within=1e-4):
        self.assertEqual(len(now), len(corners))
        away = np.linalg.norm(now[:, None] - corners[None], axis=2)
        self.assertLess(max(away.min(axis=0).max(), away.min(axis=1).max()), within)


class TestSeparateObjects(SkinnedMeshes, MayaTkTestCase):
    """Exercises EditUtils.separate_objects across the supported modes."""

    def setUp(self):
        super().setUp()
        self.mat1 = mtk.MatUtils.create_mat("lambert", name="mat_red")
        self.mat2 = mtk.MatUtils.create_mat("lambert", name="mat_green")
        self.mat3 = mtk.MatUtils.create_mat("lambert", name="mat_blue")

    # ---- Skinned meshes -----------------------------------------------------

    @staticmethod
    def _body():
        """Three shells of one mesh, of 26 vertices each."""
        shells = [cmds.polyCube(sx=2, sy=2, sz=2)[0] for _ in range(3)]
        for x, shell in enumerate(shells):
            cmds.move(3 * x, 0, 0, shell)
        body = cmds.polyUnite(shells, ch=False, name="body")[0]
        cmds.move(0, 1, 0, body)
        return body

    def _skinned_body(self, posed=True):
        """The body on three joints, each vertex weighted its own way, the rig off its bind."""
        body = self._body()
        cmds.select(clear=True)
        joints = [cmds.joint(name=f"bone{x}", position=(3 * x, 0, 0)) for x in range(3)]
        skin = cmds.skinCluster(joints, body, toSelectedBones=True, name="body_skin")[0]
        count = cmds.polyEvaluate(body, vertex=True)
        rows = np.random.default_rng(3).random((count, 3))
        SkinUtils.set_weights(skin, (rows / rows.sum(axis=1, keepdims=True)).ravel(), normalize=False)
        cmds.setAttr(f"{skin}.skinningMethod", 2)  # each vertex goes by dual quaternions as far as it says
        SkinRecord.write_blend(skin, np.linspace(0, 1, count))
        if posed:
            self._pose(joints, 40)
        return body, joints, skin

    def test_the_parts_of_a_skinned_mesh_are_skinned_as_it_was(self):
        """polySeparate drops the skin: the parts stood still, in the pose they were cut in."""
        body, joints, skin = self._skinned_body()
        cmds.setAttr(f"{skin}.maintainMaxInfluences", True)
        binds = [cmds.getAttr(f"{skin}.bindPreMatrix[{i}]") for i in range(3)]
        pose = cmds.listConnections(f"{skin}.bindPose")
        stood = self._corners(body)
        self._pose(joints, -25)
        moved = self._corners(body)
        self._pose(joints, 40)

        parts = EditUtils.separate_objects([body])

        self.assertEqual(len(parts), 3)
        self.assertInPlace(parts, stood)
        self._pose(joints, -25)
        self.assertInPlace(parts, moved)
        for part in parts:
            cluster = self.assertSkinIntact(part)
            self.assertEqual([cmds.getAttr(f"{cluster}.bindPreMatrix[{i}]") for i in range(3)], binds)
            self.assertEqual(cmds.listConnections(f"{cluster}.bindPose"), pose)
            self.assertEqual(cmds.getAttr(f"{cluster}.skinningMethod"), 2)
            self.assertTrue(cmds.getAttr(f"{cluster}.maintainMaxInfluences"))

    def test_what_drives_a_skin_drives_that_of_each_part(self):
        """A keyed envelope, and a bind that a node moves: both stood still at what they were."""
        body, _joints, skin = self._skinned_body()
        self._offset(skin)
        for time, value in ((1, 1), (10, 0.25)):
            cmds.setKeyframe(skin, attribute="envelope", time=time, value=value)

        def went(meshes):
            cmds.currentTime(10)
            cmds.setAttr("offset.translateX", 0.8)
            there = self._corners(*meshes)
            cmds.currentTime(1)
            cmds.setAttr("offset.translateX", 0)
            return there

        there = went([body])
        cmds.undoInfo(state=True, infinity=True)
        self.assertEqual(len(EditUtils.separate_objects([body])), 3)
        cmds.undo()
        self.assertEqual(cmds.ls(type="skinCluster"), [skin])
        parts = went([body])
        np.testing.assert_allclose(parts, there, atol=1e-5)
        parts = EditUtils.separate_objects([body])
        cmds.currentTime(10)
        cmds.setAttr("offset.translateX", 0.8)
        self.assertInPlace(parts, there)

    def test_a_skinned_mesh_that_was_moved_since_its_bind_still_moves_alike(self):
        body, joints, _skin = self._skinned_body(posed=False)
        cmds.setAttr(f"{body}.translateX", lock=False)
        cmds.setAttr(f"{body}.translateX", 7)
        cmds.parent(body, cmds.group(empty=True, name="stage"))
        cmds.setAttr("stage.scale", 2, 2, 2)
        self._pose(joints, 40)
        stood = self._corners(body)
        self._pose(joints, 0)
        parts = EditUtils.separate_objects([body])
        self._pose(joints, 40)
        self.assertInPlace(parts, stood)

    def test_a_skin_over_the_material_split_goes_to_each_part(self):
        body, joints, _skin = self._skinned_body()
        mtk.MatUtils.assign_mat(f"{body}.f[0:3]", self.mat1)
        mtk.MatUtils.assign_mat(f"{body}.f[4:71]", self.mat2)
        stood = self._corners(body)
        parts = EditUtils.separate_objects([body], by_material=True)
        self.assertEqual(len(parts), 4)
        self.assertInPlace(parts, stood)
        for part in parts:
            self.assertSkinIntact(part)

    def test_what_else_deforms_a_skinned_mesh_is_named_as_it_goes(self):
        body, joints, skin = self._skinned_body(posed=False)
        mush = cmds.deltaMush(body, name="mush")[0]
        cmds.setAttr(f"{mush}.envelope", 0)
        self._pose(joints, 40)
        stood = self._corners(body)
        cmds.setAttr(f"{mush}.envelope", 1)
        with mock.patch.object(cmds, "warning") as warned:
            parts = EditUtils.separate_objects([body])
        said = " ".join(str(call.args[0]) for call in warned.call_args_list)
        self.assertIn("mush (deltaMush)", said)
        self.assertInPlace(parts, stood)

    def test_a_separated_skin_comes_back_with_one_undo_and_goes_again_with_a_redo(self):
        cmds.undoInfo(state=True, infinity=True)
        body, joints, skin = self._skinned_body()
        stood = self._corners(body)
        parts = EditUtils.separate_objects([body])
        for _ in range(2):
            cmds.undo()
            self.assertEqual(cmds.ls(type="skinCluster"), [skin])
            self.assertInPlace([body], stood)
            cmds.redo()
            self.assertInPlace(parts, stood)
            cmds.undoInfo(stateWithoutFlush=False)
            self._pose(joints, 10)
            self._pose(joints, 40)
            cmds.undoInfo(stateWithoutFlush=True)
            self.assertInPlace(parts, stood)

    def test_a_skinned_mesh_whose_faces_were_deleted_comes_apart(self):
        body, joints, _skin = self._skinned_body()
        cmds.delete(f"{body}.f[0:3]", f"{body}.f[30:33]")
        self._pose(joints, -25)
        moved = self._corners(body)
        self._pose(joints, 40)
        parts = EditUtils.separate_objects([body])
        self.assertEqual(len(parts), 3)
        self._pose(joints, -25)
        self.assertInPlace(parts, moved)

    def test_a_skinned_mesh_in_one_piece_is_left_as_it_is(self):
        mesh, _joints, skin = self.create_skinned_mesh("whole")
        self.assertEqual(EditUtils.separate_objects([mesh]), [mesh])
        self.assertEqual(self.assertSkinIntact(mesh), skin)

    # ---- Standard (disjoint shells) -----------------------------------------

    # ---- Blend shapes -------------------------------------------------------

    def _smiling(self, body, node="face", **kwargs):
        """Give *body* a blendShape: ``smile`` moves its first shell and some of its second, by way of an
        in-between, ``frown`` its first alone. Half on."""
        self._shape(body, "smile", {v: (0, 0.02 * v, 0.2) for v in range(5, 35)}, node, **kwargs)
        self._shape(body, "half", {v: (0.4, 0, 0) for v in range(5, 35)}, node, at=0.5)
        self._shape(body, "frown", {v: (0.3, 0, -0.1 * v) for v in range(10)}, node)
        for name in ("smile", "frown"):
            cmds.setAttr(f"{node}.{name}", 0.5)
        return body

    def test_each_part_keeps_the_shapes_that_move_it(self):
        """One node goes on moving them all, with the keys, drivers and settings it had."""
        for by_material in (False, True):
            with self.subTest(by_material=by_material):
                cmds.file(new=True, force=True)
                body = self._smiling(self._body())
                cmds.setAttr("face.envelope", 0.8)
                some = np.random.default_rng(5)
                for plug in ("weightList[0].weights", "inputTarget[0].inputTargetGroup[1].targetWeights"):
                    ShapeRecord.write_painted(f"face.{plug}", some.uniform(0.3, 1, 78))
                for time, value in ((1, 0), (10, 1)):
                    cmds.setKeyframe("face.smile", time=time, value=value)
                cmds.connectAttr(cmds.spaceLocator(name="handle")[0] + ".translateX", "face.frown")
                if by_material:
                    for number, faces in enumerate(("0:9", "10:71")):
                        MatUtils.assign_mat(f"{body}.f[{faces}]", MatUtils.create_mat("lambert", name=f"m{number}"))
                plugs, had = ("face.smile", "handle.translateX"), cmds.aliasAttr("face", query=True)
                through, stood = self._through([body], plugs), self._corners(body)
                parts = EditUtils.separate_objects([body], by_material=by_material)
                self.assertInPlace(parts, stood)
                self.assertGoThrough(parts, through)
                self.assertEqual(
                    [self._deformers(part) for part in parts], [["face"]] * (3 if by_material else 2) + [[]]
                )
                self.assertEqual(cmds.ls(type="blendShape"), ["face"])
                self.assertEqual(cmds.aliasAttr("face", query=True), had)
                self.assertEqual(cmds.getAttr("face.envelope"), np.float32(0.8))
                self.assertEqual(cmds.keyframe("face.smile", query=True, valueChange=True), [0, 1])
                for at in cmds.getAttr("face.inputTarget", multiIndices=True):
                    items = f"face.inputTarget[{at}].inputTargetGroup[0].inputTargetItem"
                    self.assertEqual(cmds.getAttr(items, multiIndices=True), [5500, 6000])
                    self.assertTrue(cmds.connectionInfo(f"face.outputGeometry[{at}]", isSource=True))

    def test_the_parts_of_a_skinned_mesh_keep_its_shapes_too(self):
        """Those the skin moves on, and those that come after it."""
        body, joints, skin = self._skinned_body(posed=False)
        cmds.setAttr(f"{body}.translateY", lock=False)
        self._smiling(body, frontOfChain=True)
        self._shape(body, "wrinkle", {v: (0.2, 0.2, 0) for v in range(8)}, "last", after=True)
        self.assertEqual(self._deformers(body), ["face", skin, "last"])
        plugs = ("face.smile", "face.frown", "last.wrinkle")
        self._pose(joints, 40)
        posed = self._through([body], plugs)
        self._pose(joints, -20)
        through = self._through([body], plugs)
        with mock.patch.object(cmds, "warning") as warned:
            parts = EditUtils.separate_objects([body])
        warned.assert_not_called()
        self.assertGoThrough(parts, through)
        self._pose(joints, 40)
        self.assertGoThrough(parts, posed)
        kinds = [[cmds.nodeType(node) for node in self._deformers(part)] for part in parts]
        self.assertEqual(
            kinds, [["blendShape", "skinCluster", "blendShape"], ["blendShape", "skinCluster"], ["skinCluster"]]
        )

    def test_a_skinned_mesh_under_one_that_comes_apart_keeps_its_skin(self):
        """Maya deletes the history of a mesh with that of what is under it."""
        for skinned in (True, False):
            with self.subTest(skinned=skinned):
                cmds.file(new=True, force=True)
                if skinned:
                    body = self._skinned_body(posed=False)[0]
                else:
                    body = self._body()
                cmds.select(clear=True)
                bones = [cmds.joint(name=f"hat_bone{y}", position=(0, y, 0)) for y in (0, 1)]
                hat = cmds.polyCube(name="hat", sy=4, ch=False)[0]
                skin = cmds.skinCluster(bones, hat, toSelectedBones=True)[0]
                for channel in ("translate", "rotate", "scale"):
                    for axis in "XYZ":
                        cmds.setAttr(f"{hat}.{channel}{axis}", lock=False)
                uid = cmds.ls(cmds.parent(hat, body, relative=True), uuid=True)
                self.assertGreater(len(EditUtils.separate_objects([body])), 1)
                (hat,) = cmds.ls(uid, long=True)
                self.assertEqual(self._deformers(hat), [skin])
                stood = self._corners(hat)
                cmds.setAttr("hat_bone1.rotateZ", 50)
                self.assertGreater(np.abs(self._corners(hat) - stood).max(), 0.1)

    def test_shapes_that_move_no_part_stay_on_the_first(self):
        body = self._body()
        self._shape(body, "still", {}, "face")
        parts = EditUtils.separate_objects([body])
        self.assertEqual([self._deformers(part) for part in parts], [["face"], [], []])

    def test_an_instance_of_a_mesh_with_shapes_keeps_them_and_so_do_the_parts(self):
        body = self._smiling(self._body())
        twin = cmds.instance(body, name="twin")[0]
        cmds.move(0, 0, 9, twin)
        plugs = ("face.smile", "face.frown")
        through, beside = self._through([body], plugs), self._through([twin], plugs)
        parts = EditUtils.separate_objects([body])
        self.assertGoThrough(parts, through)
        self.assertGoThrough([twin], beside)

    def test_shapes_that_came_apart_come_back_with_one_undo(self):
        cmds.undoInfo(state=True, infinity=True)
        body, joints, skin = self._skinned_body()
        self._smiling(body, frontOfChain=True)
        ShapeRecord.write_painted("face.weightList[0].weights", np.linspace(0.3, 1, 78))
        plugs = ("face.smile", "face.frown")
        through, stood = self._through([body], plugs), self._corners(body)
        cmds.flushUndo()
        parts = EditUtils.separate_objects([body])
        for _ in range(2):
            cmds.undo()
            self.assertEqual(self._deformers(body), ["face", skin])
            self.assertInPlace([body], stood)
            self.assertGoThrough([body], through)
            cmds.redo()
            self.assertInPlace(parts, stood)
            self.assertGoThrough(parts, through)

    def test_separate_disjoint_shells(self):
        """Default mode splits a polyUnite of N cubes into N transforms."""
        c1 = cmds.polyCube()[0]
        c2 = cmds.polyCube()[0]
        cmds.move(5, 0, 0, c2)
        combined = cmds.polyUnite(c1, c2, ch=False)[0]

        res = EditUtils.separate_objects([combined], by_material=False)
        self.assertEqual(len(res), 2)
        for r in res:
            self.assertTrue(cmds.objExists(r))

    def test_separate_single_shell_is_noop(self):
        """A single-shell mesh comes back unchanged when by_material is False."""
        c = cmds.polyCube(n="solo")[0]
        res = EditUtils.separate_objects([c], by_material=False)
        self.assertEqual(len(res), 1)
        self.assertTrue(cmds.objExists(res[0]))

    # ---- by_material on connected meshes ------------------------------------

    def test_separate_by_material_splits_connected_mesh(self):
        """Connected mesh with 2 materials → 2 transforms, one material each."""
        c = cmds.polyCube(sx=2, n="biMat")[0]
        mtk.MatUtils.assign_mat(c, self.mat1)
        cmds.select(f"{c}.f[0:3]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat2)

        res = EditUtils.separate_objects([c], by_material=True)
        self.assertEqual(len(res), 2, "Expected one transform per material")

        per_mat_counts = {self.mat1: 0, self.mat2: 0}
        for r in res:
            mats = _mats_on(r)
            self.assertEqual(
                len(mats),
                1,
                f"Result {r} should have exactly one material, got {mats}",
            )
            per_mat_counts[mats[0]] += 1
        self.assertEqual(per_mat_counts[self.mat1], 1)
        self.assertEqual(per_mat_counts[self.mat2], 1)

    def test_separate_by_material_disjoint_shells_with_multiple_mats(self):
        """Bug case: disjoint shells each with 2 mats → 4 single-material results.

        The legacy implementation hit ``polySeparate`` first and returned 2
        transforms (one per shell), each still carrying both materials.
        """
        # Build two disjoint cubes, each face-painted with two materials.
        c1 = cmds.polyCube(sx=2, n="left")[0]
        mtk.MatUtils.assign_mat(c1, self.mat1)
        cmds.select(f"{c1}.f[0:3]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat2)

        c2 = cmds.polyCube(sx=2, n="right")[0]
        cmds.move(10, 0, 0, c2)
        mtk.MatUtils.assign_mat(c2, self.mat1)
        cmds.select(f"{c2}.f[0:3]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat3)

        combined = cmds.polyUnite(c1, c2, n="dual", ch=False)[0]

        res = EditUtils.separate_objects([combined], by_material=True)

        self.assertEqual(
            len(res),
            4,
            f"Expected 4 single-material transforms, got {len(res)}: {res}",
        )
        for r in res:
            mats = _mats_on(r)
            self.assertEqual(
                len(mats),
                1,
                f"Result {r} should have exactly one material, got {mats}",
            )

    # ---- group_by_material (mirror of combine) ------------------------------

    def test_separate_group_by_material_creates_groups(self):
        """``group_by_material=True`` parents results under per-material groups
        named after the source object."""
        c = cmds.polyCube(sx=2, n="triMat")[0]
        mtk.MatUtils.assign_mat(c, self.mat1)
        cmds.select(f"{c}.f[0:1]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat2)
        cmds.select(f"{c}.f[2:3]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat3)

        groups = EditUtils.separate_objects(
            [c], by_material=True, group_by_material=True
        )

        self.assertEqual(len(groups), 3)
        for grp in groups:
            self.assertTrue(cmds.objExists(grp))
            self.assertEqual(cmds.nodeType(grp), "transform")
            children = cmds.listRelatives(grp, children=True) or []
            self.assertGreaterEqual(len(children), 1)
            for child in children:
                mats = _mats_on(child)
                self.assertEqual(len(mats), 1)

        # Group names must be derived from the source object name, not the
        # material name, with a single-letter disambiguator + _grp suffix.
        group_names = sorted(_short(g) for g in groups)
        self.assertEqual(
            group_names,
            ["triMat_A_grp", "triMat_B_grp", "triMat_C_grp"],
        )

        # Single-child groups should rename their child to ``source_<suffix>``.
        for grp in groups:
            children = cmds.listRelatives(grp, children=True) or []
            if len(children) == 1:
                short = _short(children[0])
                self.assertTrue(
                    short.startswith("triMat_") and not short.endswith("_grp"),
                    f"Expected child named after source object, got {short!r}",
                )

    def test_group_by_material_alone_groups_existing_objects(self):
        """``group_by_material=True`` without ``by_material`` still groups by mat."""
        a = cmds.polyCube(n="a")[0]
        b = cmds.polyCube(n="b")[0]
        cmds.move(5, 0, 0, b)
        d = cmds.polyCube(n="d")[0]
        cmds.move(10, 0, 0, d)

        mtk.MatUtils.assign_mat(a, self.mat1)
        mtk.MatUtils.assign_mat(b, self.mat1)
        mtk.MatUtils.assign_mat(d, self.mat2)

        groups = EditUtils.separate_objects(
            [a, b, d], by_material=False, group_by_material=True
        )

        # Three sources, but ``a`` and ``b`` share a material with their own
        # source so each source produces only one group.
        self.assertEqual(len(groups), 3)
        for grp in groups:
            children = cmds.listRelatives(grp, children=True) or []
            self.assertEqual(len(children), 1)
            mats = _mats_on(children[0])
            self.assertEqual(len(mats), 1)

        # Groups should derive their name from each source.
        group_names = sorted(_short(g) for g in groups)
        self.assertEqual(group_names, ["a_A_grp", "b_A_grp", "d_A_grp"])

    def test_group_by_material_multi_member_uses_inner_lowercase_suffix(self):
        """A bucket with multiple members names children ``source_<X>_<a/b>``."""
        # Build 4 disjoint cubes so the combined source has 4 shells:
        # three painted with mat1 and one with mat2.
        cubes = []
        for i in range(4):
            c = cmds.polyCube(n=f"piece{i}")[0]
            cmds.move(i * 5, 0, 0, c)
            cubes.append(c)
        combined = cmds.polyUnite(*cubes, n="src", ch=False)[0]
        # Rename in case Maya disambiguated "src" → "src1".
        combined = cmds.rename(combined, "src")
        # 6 faces per cube, 4 cubes → faces 0-17 are mat1, 18-23 are mat2.
        cmds.select(f"{combined}.f[0:17]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat1)
        cmds.select(f"{combined}.f[18:23]")
        mtk.MatUtils.assign_mat(cmds.ls(selection=True), self.mat2)

        groups = EditUtils.separate_objects(
            [combined], by_material=True, group_by_material=True
        )
        self.assertEqual(len(groups), 2)

        children_per_group = {
            _short(g): sorted(
                _short(c) for c in (cmds.listRelatives(g, children=True) or [])
            )
            for g in groups
        }
        # Big bucket (mat1, 3 members) uses lowercase inner suffix; small
        # bucket (mat2, 1 member) collapses to ``source_<X>`` with no inner.
        big = next(c for c in children_per_group.values() if len(c) == 3)
        small = next(c for c in children_per_group.values() if len(c) == 1)
        self.assertTrue(
            all(re.fullmatch(r"src_[AB]_[abc]", n) for n in big),
            f"Expected source_<X>_<a-c> names, got {big}",
        )
        self.assertRegex(small[0], r"^src_[AB]$")

    def test_group_by_material_inner_suffix_falls_back_to_numeric(self):
        """A single bucket with >26 members switches inner suffix to numerics."""
        # 28 disjoint cubes, all sharing the same material → one bucket of 28.
        cubes = []
        for i in range(28):
            c = cmds.polyCube(n=f"slab{i}")[0]
            cmds.move(i * 3, 0, 0, c)
            cubes.append(c)
        combined = cmds.polyUnite(*cubes, n="slab", ch=False)[0]
        combined = cmds.rename(combined, "slab")
        mtk.MatUtils.assign_mat(combined, self.mat1)

        groups = EditUtils.separate_objects(
            [combined], by_material=True, group_by_material=True
        )
        self.assertEqual(len(groups), 1)
        children = sorted(
            _short(c) for c in (cmds.listRelatives(groups[0], children=True) or [])
        )
        self.assertEqual(len(children), 28)
        # Group still gets a single 'A' letter (only one bucket); inner suffix
        # is numeric because the bucket has >26 members.
        for name in children:
            self.assertRegex(name, r"^slab_A_\d{2}$")

    def test_group_by_material_falls_back_to_numeric_above_26(self):
        """When the bucket count exceeds 26, the suffix scheme switches to
        zero-padded numerics."""
        # Build 27 cubes, each with its own unique material.
        cubes = []
        mats = []
        for i in range(27):
            c = cmds.polyCube(n=f"piece{i}")[0]
            cmds.move(i * 3, 0, 0, c)
            m = mtk.MatUtils.create_mat("lambert", name=f"matX{i}")
            mtk.MatUtils.assign_mat(c, m)
            cubes.append(c)
            mats.append(m)
        combined = cmds.polyUnite(*cubes, n="big", ch=False)[0]

        groups = EditUtils.separate_objects(
            [combined], by_material=True, group_by_material=True
        )
        self.assertEqual(len(groups), 27)
        names = sorted(_short(g) for g in groups)
        # All names should match the numeric pattern when count > 26.
        for n in names:
            self.assertRegex(n, r"^big_\d{2}_grp$")

    # ---- Round-trip with combine_objects ------------------------------------

    def test_combine_then_separate_round_trip(self):
        """combine(group_by_material) → separate(by_material, group_by_material).

        Material assignments and topology counts should round-trip.
        """
        cubes = []
        mats = [self.mat1, self.mat2, self.mat3]
        for i, mat in enumerate(mats):
            for j in range(2):  # two cubes per material
                cube = cmds.polyCube(n=f"src_{i}_{j}")[0]
                cmds.move(i * 5, 0, j * 5, cube)
                mtk.MatUtils.assign_mat(cube, mat)
                cubes.append(cube)

        before_mats = sorted({m for c in cubes for m in _mats_on(c)})
        before_face_total = sum(cmds.polyEvaluate(c, face=True) or 0 for c in cubes)

        combined = EditUtils.combine_objects(cubes, group_by_material=True)
        self.assertEqual(len(combined), 3)

        groups = EditUtils.separate_objects(
            combined, by_material=True, group_by_material=True
        )
        self.assertEqual(len(groups), 3)

        leaves: List[str] = []
        for grp in groups:
            leaves.extend(
                cmds.listRelatives(grp, allDescendents=True, type="transform") or []
            )

        after_mats = sorted({m for leaf in leaves for m in _mats_on(leaf)})
        after_face_total = sum(
            cmds.polyEvaluate(leaf, face=True) or 0 for leaf in leaves
        )

        self.assertEqual(before_mats, after_mats)
        self.assertEqual(before_face_total, after_face_total)

    # ---- Pivot / rename behavior --------------------------------------------

    def test_separate_centers_pivots_by_default(self):
        """Each result's pivot should sit at its bounding-box center."""
        c1 = cmds.polyCube()[0]
        c2 = cmds.polyCube()[0]
        cmds.move(7, 0, 0, c2)
        combined = cmds.polyUnite(c1, c2, ch=False)[0]

        res = EditUtils.separate_objects([combined])
        for r in res:
            bb = cmds.exactWorldBoundingBox(r)
            center = (
                (bb[0] + bb[3]) / 2.0,
                (bb[1] + bb[4]) / 2.0,
                (bb[2] + bb[5]) / 2.0,
            )
            pivot = cmds.xform(r, q=True, ws=True, rp=True)
            for c, p in zip(center, pivot):
                self.assertAlmostEqual(c, p, places=4)

    def test_separate_with_rename_uses_original_name(self):
        """``rename=True`` produces names derived from the original transform."""
        c1 = cmds.polyCube()[0]
        c2 = cmds.polyCube()[0]
        cmds.move(8, 0, 0, c2)
        combined = cmds.polyUnite(c1, c2, n="MyComp", ch=False)[0]

        res = EditUtils.separate_objects([combined], rename=True)
        self.assertEqual(len(res), 2)
        for r in res:
            self.assertTrue(_short(r).startswith("MyComp"))

    # ---- uninstance guard ---------------------------------------------------

    def _make_instanced_two_shell(self):
        """A two-shell mesh plus one instance of it; return (master, inst)."""
        a = cmds.polyCube(n="shellA")[0]
        b = cmds.polyCube(n="shellB")[0]
        cmds.move(5, 0, 0, b)
        master = cmds.polyUnite(a, b, ch=False, n="twoShell")[0]
        inst = cmds.instance(master, n="twoShell_inst")[0]
        cmds.move(0, 5, 0, inst)
        return master, inst

    def test_separate_uninstance_preserves_sibling(self):
        """Separating an instanced mesh with ``uninstance=True`` must leave the
        sibling instance intact.

        ``polySeparate`` on instanced geometry silently deletes the sibling
        (verified in Maya 2025); forking to a unique shape first isolates it.
        """
        master, _inst = self._make_instanced_two_shell()

        res = EditUtils.separate_objects([master], uninstance=True)

        self.assertEqual(len(res), 2, "master should still split into two shells")
        self.assertTrue(
            cmds.objExists("twoShell_inst"),
            "uninstance=True must preserve the sibling instance",
        )

    def test_separate_without_uninstance_destroys_sibling(self):
        """Characterization: separating instanced geometry without the guard
        destroys the sibling instance — the hazard ``uninstance`` fixes.
        """
        master, _inst = self._make_instanced_two_shell()

        EditUtils.separate_objects([master], uninstance=False)

        self.assertFalse(
            cmds.objExists("twoShell_inst"),
            "documents that separate without uninstance deletes the sibling; "
            "if this ever passes, Maya's polySeparate behavior changed",
        )

    def test_separate_uninstance_noop_on_non_instanced(self):
        """``uninstance=True`` (the tentacle default) must be a no-op on plain,
        non-instanced geometry: a two-shell mesh still splits into two.
        """
        c1 = cmds.polyCube()[0]
        c2 = cmds.polyCube()[0]
        cmds.move(5, 0, 0, c2)
        combined = cmds.polyUnite(c1, c2, ch=False)[0]

        res = EditUtils.separate_objects([combined], uninstance=True)
        self.assertEqual(len(res), 2)
        for r in res:
            self.assertTrue(cmds.objExists(r))


if __name__ == "__main__":
    unittest.main()
