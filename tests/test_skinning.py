# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk.rig_utils.skinning (SkinUtils + CurveWeights).

Run with mayapy:
    & $MAYAPY mayatk\\tests\\run_tests.py skinning
"""

import math
import os
import shutil
from functools import partial
from unittest import mock

import maya.cmds as cmds
import maya.api.OpenMaya as om
import numpy as np
import pythontk as ptk

from base_test import MayaTkTestCase
from rig_metrics import BindPoseMetrics

from mayatk.node_utils._skin_record import SkinRecord
from mayatk.rig_utils.skinning import CurveWeights, SkinUtils
from mayatk.nurbs_utils._nurbs_utils import NurbsUtils


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _make_cylinder(name="skinTestTube", sx=12, sy=10, h=10.0, r=1.0):
    """A frozen polyCylinder along +X spanning x in [-h/2, h/2]."""
    obj = cmds.polyCylinder(name=name, height=h, sx=sx, sy=sy, r=r, axis=(1, 0, 0))[0]
    cmds.makeIdentity(obj, apply=True, t=True, r=True, s=True)
    return obj


def _make_chain(positions, prefix="skinTestJnt"):
    """A parented joint chain through *positions*."""
    cmds.select(clear=True)
    joints = []
    for i, p in enumerate(positions):
        joints.append(cmds.joint(p=p, name=f"{prefix}{i + 1}"))
    return joints


def _make_loose_joints(positions, prefix="looseJnt"):
    """Unparented joints at *positions*."""
    joints = []
    for i, p in enumerate(positions):
        cmds.select(clear=True)
        joints.append(cmds.joint(p=p, name=f"{prefix}{i + 1}"))
    return joints


def _vertex_positions(mesh):
    flat = cmds.xform(f"{mesh}.vtx[*]", q=True, ws=True, t=True) or []
    return [
        (flat[i * 3], flat[i * 3 + 1], flat[i * 3 + 2]) for i in range(len(flat) // 3)
    ]


def _rings_by_x(mesh, decimals=3):
    """Group vertex indices into cross-section rings keyed by rounded x."""
    rings = {}
    for i, (x, _, _) in enumerate(_vertex_positions(mesh)):
        rings.setdefault(round(x, decimals), []).append(i)
    return rings


def _row(weights, n_inf, vertex):
    return weights[vertex * n_inf : (vertex + 1) * n_inf]


# ----------------------------------------------------------------------
# Binding
# ----------------------------------------------------------------------


class TestSkinBind(MayaTkTestCase):
    def _bound_cylinder(self, **bind_kwargs):
        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints, **bind_kwargs)
        return tube, joints, sc

    def test_get_skin_cluster(self):
        tube = _make_cylinder()
        self.assertIsNone(SkinUtils.get_skin_cluster(tube))
        joints = _make_chain([(-5, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints)
        self.assertEqual(SkinUtils.get_skin_cluster(tube), sc)
        # Resolves from the shape as well as the transform.
        shape = cmds.listRelatives(tube, shapes=True)[0]
        self.assertEqual(SkinUtils.get_skin_cluster(shape), sc)

    def test_bind_maps_skinning_method(self):
        for method, expected in (("classic", 0), ("dqs", 1), ("blended", 2)):
            cmds.file(new=True, force=True)
            _, _, sc = self._bound_cylinder(skinning_method=method)
            self.assertEqual(cmds.getAttr(f"{sc}.skinningMethod"), expected)

    def test_bind_maps_max_influences(self):
        _, _, sc = self._bound_cylinder(max_influences=3)
        self.assertEqual(cmds.getAttr(f"{sc}.maxInfluences"), 3)
        self.assertTrue(cmds.getAttr(f"{sc}.maintainMaxInfluences"))

    def test_bind_method_names(self):
        # heatmap/geodesic may take the documented closest-distance fallback
        # headless — assert a live cluster either way.
        for method in ("closest", "hierarchy", "heatmap", "geodesic"):
            cmds.file(new=True, force=True)
            tube, joints, sc = self._bound_cylinder(bind_method=method)
            self.assertTrue(
                cmds.objExists(sc), f"bind_method={method} produced no skinCluster"
            )
            self.assertEqual(cmds.nodeType(sc), "skinCluster")

    def test_bind_invalid_args_raise(self):
        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (5, 0, 0)])
        with self.assertRaises(ValueError):
            SkinUtils.bind(tube, joints, bind_method="bogus")
        with self.assertRaises(ValueError):
            SkinUtils.bind(tube, joints, skinning_method="bogus")
        with self.assertRaises(ValueError):
            SkinUtils.bind(tube, ["no_such_joint"])
        SkinUtils.bind(tube, joints)
        with self.assertRaises(ValueError):  # already bound
            SkinUtils.bind(tube, joints)

    def test_unbind(self):
        tube, joints, sc = self._bound_cylinder()
        self.assertTrue(SkinUtils.unbind(tube))
        self.assertIsNone(SkinUtils.get_skin_cluster(tube))
        self.assertFalse(SkinUtils.unbind(tube))  # nothing left to unbind
        SkinUtils.bind(tube, joints)  # re-bindable

    def test_get_influences_order_and_count(self):
        tube, joints, sc = self._bound_cylinder()
        influences = SkinUtils.get_influences(sc)
        self.assertEqual(len(influences), 3)
        self.assertEqual(
            [i.split("|")[-1] for i in influences],
            [j.split("|")[-1] for j in joints],
        )


class TestBindKeepsOtherSkinsPose(MayaTkTestCase):
    """A second skin bound to joints another skin already uses must leave that
    skin's dagPose alone and record its own at the pose it binds at.

    ``cmds.skinCluster`` decides from the joints' LOCAL transforms whether they
    still stand at the existing bind pose. When they do it deletes that pose
    and hands both clusters one new one: at rest only the first pose's node
    and name are lost, but after the skeleton's ANCESTOR moved (a rig riding
    its module) the shared pose keeps the old world matrices, so the new
    cluster's pose disagrees with its bindPreMatrix (58.7 units on the
    production plug rig) and Go to Bind Pose is wrong for it.
    """

    def _rig(self):
        module = cmds.createNode("transform", name="module_GRP")
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)], prefix="sharedJnt")
        cmds.parent(joints[0], module)
        first = _make_cylinder("firstMesh")
        sc = SkinUtils.bind(first, joints, name="first_skin")
        second = _make_cylinder("secondMesh")
        cmds.move(0, 0, 3, second)
        return module, joints, first, sc, second

    @staticmethod
    def _move(module, joints, how):
        if how == "module":
            cmds.setAttr(f"{module}.translateY", 2)
            cmds.setAttr(f"{module}.rotateZ", 20)
        elif how == "joint":
            cmds.setAttr(f"{joints[1]}.rotateZ", 35)

    @staticmethod
    def _points(mesh):
        return [om.MPoint(p) for p in SkinUtils._world_points(mesh)]

    def _assert_both_poses_true(self, how, bind, shared=False):
        module, joints, first, sc, second = self._rig()
        record = BindPoseMetrics.record("first_skin_pose")
        self._move(module, joints, how)
        sc2 = bind(second, joints)
        self.assertEqual(BindPoseMetrics.pose(sc), "first_skin_pose")
        self.assertEqual(BindPoseMetrics.record("first_skin_pose"), record)
        self.assertIsNotNone(BindPoseMetrics.pose(sc2))
        self.assertEqual(BindPoseMetrics.pose(sc2) == "first_skin_pose", shared)
        self.assertLess(BindPoseMetrics.error(sc), 1e-6)
        self.assertLess(BindPoseMetrics.error(sc2), 1e-6)
        return sc2

    def test_a_moved_module_keeps_the_first_pose_and_records_the_second(self):
        self._assert_both_poses_true("module", SkinUtils.bind)

    def test_a_posed_joint_keeps_the_first_pose_and_records_the_second(self):
        self._assert_both_poses_true("joint", SkinUtils.bind)

    def test_at_rest_each_skin_names_only_its_own_pose(self):
        sc2 = self._assert_both_poses_true(
            "rest", lambda mesh, joints: SkinUtils.bind(mesh, joints, name="second")
        )
        self.assertEqual(BindPoseMetrics.pose(sc2), "second_pose")

    def test_a_copy_of_the_weights_shares_the_source_pose_and_leaves_it_as_it_was(self):
        """It is bound as the source is, wherever the rig stands, so the source's pose is true of it too."""
        self._assert_both_poses_true(
            "module", lambda mesh, joints: SkinUtils.copy_weights("firstMesh", mesh), shared=True
        )

    def test_go_to_bind_pose_restores_each_mesh_where_it_was_bound(self):
        module, joints, first, sc, second = self._rig()
        first_rest, second_rest = self._points(first), self._points(second)
        self._move(module, joints, "module")
        sc2 = SkinUtils.bind(second, joints)
        for sc_, mesh, rest in ((sc2, second, second_rest), (sc, first, first_rest)):
            cmds.dagPose(BindPoseMetrics.pose(sc_), restore=True, g=True)
            worst = max(p.distanceTo(q) for p, q in zip(self._points(mesh), rest))
            self.assertLess(worst, 1e-4, mesh)

    def test_undo_restores_the_first_pose(self):
        module, joints, _, sc, second = self._rig()
        record = BindPoseMetrics.record("first_skin_pose")
        self._move(module, joints, "module")
        cmds.undoInfo(state=True, infinity=True)
        cmds.flushUndo()
        SkinUtils.bind(second, joints)
        cmds.undo()
        self.assertIsNone(SkinUtils.get_skin_cluster(second))
        self.assertEqual(cmds.ls(type="dagPose"), ["first_skin_pose"])
        self.assertEqual(BindPoseMetrics.pose(sc), "first_skin_pose")
        self.assertEqual(BindPoseMetrics.record("first_skin_pose"), record)


# ----------------------------------------------------------------------
# Batch weight I/O
# ----------------------------------------------------------------------


class TestWeightIO(MayaTkTestCase):
    def _bound(self):
        tube = _make_cylinder(sx=8, sy=6)
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints)
        return tube, joints, sc

    def test_get_set_weights_roundtrip(self):
        _, _, sc = self._bound()
        weights, influences = SkinUtils.get_weights(sc)
        n = len(influences)
        self.assertEqual(len(weights) % n, 0)
        for v in range(len(weights) // n):
            self.assertAlmostEqual(sum(_row(weights, n, v)), 1.0, places=9)
        # Reverse each row's columns, write, read back exactly.
        flipped = []
        for v in range(len(weights) // n):
            flipped.extend(reversed(_row(weights, n, v)))
        SkinUtils.set_weights(sc, flipped, normalize=False, undoable=False)
        after, _ = SkinUtils.get_weights(sc)
        for a, b in zip(after, flipped):
            self.assertAlmostEqual(a, b, places=9)

    def test_set_weights_returns_old(self):
        _, _, sc = self._bound()
        before, influences = SkinUtils.get_weights(sc)
        n = len(influences)
        uniform = [1.0 / n] * len(before)
        old = SkinUtils.set_weights(sc, uniform, normalize=False, undoable=False)
        for a, b in zip(old, before):
            self.assertAlmostEqual(a, b, places=9)
        # Manual restore from the returned snapshot.
        SkinUtils.set_weights(sc, old, normalize=False, undoable=False)
        restored, _ = SkinUtils.get_weights(sc)
        for a, b in zip(restored, before):
            self.assertAlmostEqual(a, b, places=9)

    def test_set_weights_undoable_undo(self):
        _, _, sc = self._bound()
        # Full-suite runs inherit unknown undo state (a chunk leaked open or a
        # flushed/disabled queue from an earlier module makes cmds.undo() a
        # silent no-op). Toggling state off discards the queue and any
        # dangling chunk; re-enabling starts deterministic and clean without
        # altering the session's queue-length settings.
        cmds.undoInfo(state=False)
        cmds.undoInfo(state=True)
        before, influences = SkinUtils.get_weights(sc)
        n = len(influences)
        uniform = [1.0 / n] * len(before)
        SkinUtils.set_weights(sc, uniform, undoable=True)
        changed, _ = SkinUtils.get_weights(sc)
        self.assertTrue(any(abs(a - b) > 1e-4 for a, b in zip(changed, before)))
        cmds.undo()
        restored, _ = SkinUtils.get_weights(sc)
        for a, b in zip(restored, before):
            self.assertAlmostEqual(a, b, places=6)

    def test_set_weights_batched_write_is_one_undo_step(self):
        """The batched ``MFnSkinCluster.setWeights`` write is recorded: one undo
        restores every influence's weights, leaves the edit before it alone,
        and one redo writes them again -- for all influences and for a subset."""
        _, joints, sc = self._bound()
        cmds.undoInfo(state=False)
        cmds.undoInfo(state=True, infinity=True)
        prior = cmds.spaceLocator(name="weights_prior")[0]
        before, influences = SkinUtils.get_weights(sc)
        uniform = [1.0 / len(influences)] * len(before)
        writes = (
            lambda: SkinUtils.set_weights(sc, uniform, normalize=False),
            lambda: SkinUtils.set_weights(
                sc, [1.0], influences=[joints[1]], vertices=[0], normalize=True
            ),
        )
        # A different value on each pass: were the second to set the 9.0 the
        # first one left, an undo that also reverted it would read as untouched.
        for value, write in zip((9.0, 11.0), writes):
            cmds.setAttr(f"{prior}.translateZ", value)
            write()
            written, _ = SkinUtils.get_weights(sc)
            self.assertTrue(any(abs(a - b) > 1e-4 for a, b in zip(written, before)))
            cmds.undo()
            for a, b in zip(SkinUtils.get_weights(sc)[0], before):
                self.assertAlmostEqual(a, b, places=9)
            self.assertEqual(cmds.getAttr(f"{prior}.translateZ"), value)
            cmds.redo()
            for a, b in zip(SkinUtils.get_weights(sc)[0], written):
                self.assertAlmostEqual(a, b, places=9)
            cmds.undo()

    def test_influence_indexing_after_removal(self):
        """Physical-index regression trap: logical plug indices diverge from
        physical order once an influence is removed."""
        _, joints, sc = self._bound()
        cmds.skinCluster(sc, edit=True, removeInfluence=joints[1])
        influences = SkinUtils.get_influences(sc)
        self.assertEqual(len(influences), 2)
        weights, _ = SkinUtils.get_weights(sc)
        n = len(influences)
        for v in range(len(weights) // n):
            self.assertAlmostEqual(sum(_row(weights, n, v)), 1.0, places=6)
        # Roundtrip still consistent through the physical mapping.
        SkinUtils.set_weights(sc, weights, normalize=False, undoable=False)
        after, _ = SkinUtils.get_weights(sc)
        for a, b in zip(after, weights):
            self.assertAlmostEqual(a, b, places=9)

    def test_set_weights_by_influence_subset(self):
        _, joints, sc = self._bound()
        # Weight vertex 0 fully to the middle joint via a single-influence column.
        SkinUtils.set_weights(
            sc, [1.0], influences=[joints[1]], vertices=[0], normalize=True
        )
        weights, influences = SkinUtils.get_weights(sc, vertices=[0])
        row = dict(zip([i.split("|")[-1] for i in influences], weights))
        self.assertAlmostEqual(row[joints[1].split("|")[-1]], 1.0, places=6)

    def test_set_weights_length_mismatch_raises(self):
        _, _, sc = self._bound()
        with self.assertRaises(ValueError):
            SkinUtils.set_weights(sc, [0.5, 0.5], undoable=False)

    def test_set_vertex_weights_redistribution(self):
        _, joints, sc = self._bound()
        j1, j2, j3 = [j.split("|")[-1] for j in joints]
        SkinUtils.set_weights(
            sc, [0.5, 0.3, 0.2], vertices=[0], normalize=False, undoable=False
        )
        for undoable in (False, True):
            with self.subTest(undoable=undoable):
                SkinUtils.set_weights(
                    sc, [0.5, 0.3, 0.2], vertices=[0], normalize=False, undoable=False
                )
                SkinUtils.set_vertex_weights(sc, {0: {j1: 0.6}}, undoable=undoable)
                weights, _ = SkinUtils.get_weights(sc, vertices=[0])
                self.assertAlmostEqual(weights[0], 0.6, places=6)
                self.assertAlmostEqual(weights[1], 0.24, places=6)
                self.assertAlmostEqual(weights[2], 0.16, places=6)

    def test_set_vertex_weights_overshoot_normalizes(self):
        """Specified weights summing past 1 must renormalize (skinPercent
        semantics) instead of writing a >1 row."""
        _, joints, sc = self._bound()
        j1, j2, _ = [j.split("|")[-1] for j in joints]
        SkinUtils.set_weights(
            sc, [0.5, 0.3, 0.2], vertices=[0], normalize=False, undoable=False
        )
        SkinUtils.set_vertex_weights(sc, {0: {j1: 0.9, j2: 0.6}}, undoable=False)
        weights, _ = SkinUtils.get_weights(sc, vertices=[0])
        self.assertAlmostEqual(weights[0], 0.6, places=6)  # 0.9 / 1.5
        self.assertAlmostEqual(weights[1], 0.4, places=6)  # 0.6 / 1.5
        self.assertAlmostEqual(weights[2], 0.0, places=6)
        self.assertAlmostEqual(sum(weights), 1.0, places=6)

    def test_prune_and_normalize(self):
        _, _, sc = self._bound()
        SkinUtils.set_weights(
            sc, [0.795, 0.2, 0.005], vertices=[0], normalize=False, undoable=False
        )
        SkinUtils.prune_weights(sc, below=0.01)
        weights, _ = SkinUtils.get_weights(sc, vertices=[0])
        self.assertEqual(weights[2], 0.0)
        SkinUtils.normalize_weights(sc)
        weights, _ = SkinUtils.get_weights(sc, vertices=[0])
        self.assertAlmostEqual(sum(weights), 1.0, places=6)

    def test_set_max_influences_enforces(self):
        _, _, sc = self._bound()
        SkinUtils.set_weights(
            sc, [0.5, 0.3, 0.2], vertices=[0], normalize=False, undoable=False
        )
        SkinUtils.set_max_influences(sc, 2)
        self.assertEqual(cmds.getAttr(f"{sc}.maxInfluences"), 2)
        weights, _ = SkinUtils.get_weights(sc, vertices=[0])
        for actual, expected in zip(sorted(weights), sorted([0.625, 0.375, 0.0])):
            self.assertAlmostEqual(actual, expected, places=6)

    def test_set_skinning_method(self):
        _, _, sc = self._bound()
        SkinUtils.set_skinning_method(sc, "dqs")
        self.assertEqual(cmds.getAttr(f"{sc}.skinningMethod"), 1)
        SkinUtils.set_skinning_method(sc, "classic")
        self.assertEqual(cmds.getAttr(f"{sc}.skinningMethod"), 0)


# ----------------------------------------------------------------------
# Transfer / persistence
# ----------------------------------------------------------------------


class TestWeightTransfer(MayaTkTestCase):
    def test_copy_weights_auto_binds_target(self):
        source = _make_cylinder("copySrc")
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        SkinUtils.bind_to_curve(
            source, joints, centerline=[(-5, 0, 0), (0, 0, 0), (5, 0, 0)]
        )
        target = cmds.duplicate(source, name="copyDst")[0]
        target_sc = SkinUtils.copy_weights(source, target)
        self.assertTrue(cmds.objExists(target_sc))
        report = SkinUtils.compare_deform(target, source, ptk.DeformLimits(stray=0.01))
        self.assertTrue(report.ok, report)

    @staticmethod
    def _sheet(name, height, turned=False, divisions=8):
        """A square sheet lying at *height*, looking up, or down when *turned*."""
        plane = cmds.polyPlane(name=name, w=8, h=8, sx=divisions, sy=divisions, ch=False)[0]
        if turned:
            cmds.polyNormal(plane, normalMode=0, constructionHistory=False)
        cmds.xform(plane, translation=(0, height, 0))
        cmds.makeIdentity(plane, apply=True)
        return plane

    @staticmethod
    def _weights(skin_cluster):
        flat, influences = SkinUtils.get_weights(skin_cluster)
        return np.array(flat).reshape(-1, len(influences))

    def _face(self, name="face", reach=0.0, divisions=8):
        """Two lips 0.2 apart, looking at each other, as one mesh; *reach* lifts a few of the lower one's
        vertices by that share of the gap. The lower lip's vertices come first."""
        low, high = self._sheet("low", 0, divisions=divisions), self._sheet("high", 0.2, True, divisions)
        middle = (divisions + 1) ** 2 // 2
        cmds.move(0, 0.2 * reach, 0, [f"{low}.vtx[{middle + step}]" for step in (0, 1)], relative=True)
        face = cmds.polyUnite(low, high, ch=False, name=name)[0]
        return face, (divisions + 1) ** 2

    def test_a_lip_nearer_the_other_one_keeps_its_own_weights(self):
        """What a reduction leaves: the nearest place alone gave it the other lip's, and it went with that jaw."""
        source, count = self._face()
        skin = SkinUtils.bind(source, _make_loose_joints([(0, -5, 0), (0, 5, 0)]))
        lower = np.arange(2 * count) < count
        SkinUtils.set_weights(skin, np.stack([lower, ~lower], axis=1).astype(float).ravel(), normalize=False)
        for bound in (False, True):
            target, few = self._face(f"reduced{bound}", reach=0.8, divisions=4)
            if bound:
                SkinUtils.bind(target, SkinUtils.get_influences(skin))
            copied = self._weights(SkinUtils.copy_weights(source, target))
            self.assertEqual(np.flatnonzero(copied[:, 0] > 0.5).tolist(), list(range(few)))
            np.testing.assert_allclose(copied.sum(axis=1), 1)

    def _posed_source(self, method="dqs"):
        source = _make_cylinder("copySrc")
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        skin = SkinUtils.bind(source, joints, skinning_method=method)
        self._bend(joints, 50)
        return source, joints, skin

    @staticmethod
    def _bend(joints, angle):
        cmds.setAttr(f"{joints[1]}.rotateZ", angle)
        cmds.setAttr(f"{joints[0]}.translateY", angle / 10)

    def assertGoAlike(self, source, target, joints):
        poses = {str(angle): partial(self._bend, joints, angle) for angle in (-30, 0, 50)}
        report = SkinUtils.compare_deform(target, source, ptk.DeformLimits(stray=0.01), poses)
        self.assertTrue(report.ok, report)

    def test_a_copy_bound_while_the_rig_is_posed_joins_the_sources_own_bind(self):
        """Bound at the pose it stood in, it left the source as soon as the rig moved on."""
        for method in ("classic", "dqs"):
            for association in ("closestPoint", "closestComponent"):
                with self.subTest(method=method, association=association):
                    cmds.file(new=True, force=True)
                    source, joints, skin = self._posed_source(method)
                    target = cmds.duplicate(source, name="copyDst")[0]
                    copied = SkinUtils.copy_weights(source, target, association)
                    self.assertGoAlike(source, target, joints)
                    for i in range(3):
                        bind = f"bindPreMatrix[{i}]"
                        self.assertEqual(cmds.getAttr(f"{copied}.{bind}"), cmds.getAttr(f"{skin}.{bind}"))
                    self.assertEqual(
                        cmds.listConnections(f"{copied}.bindPose"), cmds.listConnections(f"{skin}.bindPose")
                    )
                    self.assertTrue(cmds.getAttr(f"{target}.translateX", lock=True), "held, as the source is")

    def test_a_copy_blends_the_two_methods_as_its_source_does(self):
        """A "blended" skin says of each vertex how much of it goes by dual quaternions."""
        for bound in (False, True):
            cmds.file(new=True, force=True)
            source, joints, skin = self._posed_source("blended")
            shares = np.linspace(0, 1, len(self._weights(skin)))
            SkinRecord.write_blend(skin, shares)
            target = cmds.duplicate(source, name="copyDst")[0]
            if bound:
                self._bend(joints, 0)
                cmds.delete(target)
                target = cmds.duplicate(source, name="copyDst")[0]
                SkinUtils.bind(target, joints, skinning_method="blended")
            copied = SkinUtils.copy_weights(source, target)
            np.testing.assert_allclose(SkinRecord.read_blend(copied), shares, atol=1e-6)
            self.assertGoAlike(source, target, joints)

    def test_a_copy_goes_with_a_source_moved_since_its_bind(self):
        source, joints, _skin = self._posed_source()
        stage = cmds.group(source, name="stage")
        cmds.setAttr(f"{stage}.scale", 2, 2, 2)
        cmds.setAttr(f"{stage}.translateX", 9)
        target = cmds.duplicate(source, name="copyDst")[0]
        SkinUtils.copy_weights(source, target)
        self.assertGoAlike(source, target, joints)
        cmds.setAttr(f"{stage}.rotateY", 30)
        self.assertGoAlike(source, target, joints)

    def test_a_source_modeled_on_over_its_skin_gives_the_weights_of_the_mesh_under_that(self):
        """An edit still in the history has other vertices than the skin has weights for."""
        for kind, tool in (
            ("split", lambda mesh: cmds.polyChipOff(f"{mesh}.f[0:20]", duplicate=False, keepFacesTogether=True)),
            ("deleted", lambda mesh: cmds.delete(f"{mesh}.f[0:20]")),
        ):
            with self.subTest(kind=kind):
                cmds.file(new=True, force=True)
                source, joints, skin = self._posed_source("blended")
                SkinRecord.write_blend(skin, np.linspace(0, 1, len(self._weights(skin))))
                tool(source)
                self._bend(joints, 0)
                target = cmds.duplicate(source, name="copyDst")[0]
                self._bend(joints, 50)
                stood = np.array(SkinUtils._world_points(source))
                self._bend(joints, 0)
                SkinUtils.copy_weights(source, target)
                self._bend(joints, 50)
                there = np.array(SkinUtils._world_points(target))
                self.assertLess(np.linalg.norm(there - stood, axis=1).max(), 1e-3)

    def test_of_two_vertices_in_one_place_each_keeps_its_own_weights(self):
        """A sleeve's edge against the hand's, a card against the scalp: a copy has both, too."""
        left, right = self._sheet("left", 0), self._sheet("right", 0)
        cmds.move(8, 0, 0, f"{right}.vtx[*]", relative=True)
        source = cmds.polyUnite(left, right, ch=False, name="source")[0]
        skin = SkinUtils.bind(source, _make_loose_joints([(0, -5, 0), (8, -5, 0)]))
        first = np.arange(162) < 81
        SkinUtils.set_weights(skin, np.stack([first, ~first], axis=1).astype(float).ravel(), normalize=False)
        target = cmds.duplicate(source, name="target")[0]
        np.testing.assert_array_equal(self._weights(SkinUtils.copy_weights(source, target)), self._weights(skin))

    def test_a_copy_of_another_size_and_topology_takes_the_weights_beside_it(self):
        source, _joints, skin = self._posed_source()
        self._bend(["skinTestJnt1", "skinTestJnt2"], 0)
        target = _make_cylinder("sleeve", sx=9, sy=31, r=1.3)
        copied, given = self._weights(SkinUtils.copy_weights(source, target)), self._weights(skin)
        along, across = (np.array([p[0] for p in _vertex_positions(mesh)]) for mesh in (source, target))
        spots = np.unique(along.round(4))
        body = np.abs(across) < 4.9  # the caps have a middle vertex of their own
        for influence in range(3):
            rings = [given[np.abs(along - x) < 1e-3, influence][:12].mean() for x in spots]
            np.testing.assert_allclose(
                copied[body, influence], np.interp(across[body], spots, rings), atol=0.05
            )

    def test_a_target_with_other_influences_takes_them_as_maya_matches_them(self):
        """The rig stands posed, which moves what is compared but not whose weight it is. By default too
        the target's joints each get their share: Maya's "oneToOne" gives the first one everything where
        the two skins have not as many."""
        source, _joints, skin = self._posed_source()
        other = _make_loose_joints([(-5, 0, 0), (-2, 0, 0), (2, 0, 0), (5, 3, 0)], prefix="other")

        def bound():
            target = cmds.duplicate(source, name="target#")[0]
            return target, SkinUtils.bind(target, other)

        _target, cluster = bound()
        cmds.copySkinWeights(ss=skin, ds=cluster, noMirror=True, sa="closestPoint", ia="closestJoint")
        wanted = self._weights(cluster)
        self.assertGreater(np.count_nonzero(wanted.max(axis=0) > 0.2), 1, "fixture: one joint took it all")
        for how in ({"influence_association": ("closestJoint",)}, {}, {"surface_association": "closestComponent"}):
            target, cluster = bound()
            self.assertEqual(SkinUtils.copy_weights(source, target, **how), cluster)
            np.testing.assert_allclose(self._weights(cluster), wanted, atol=1e-5, err_msg=str(how))
        self.assertEqual(cmds.ls("pPlane*"), [])

    def test_a_copy_keeps_to_as_many_influences_as_its_skin_may_have(self):
        source, _joints, skin = self._posed_source()
        cmds.setAttr(f"{skin}.maxInfluences", 2)
        cmds.setAttr(f"{skin}.maintainMaxInfluences", True)
        SkinUtils.set_weights(skin, np.tile([0.5, 0.3, 0.2], len(self._weights(skin))), normalize=False)
        copied = self._weights(SkinUtils.copy_weights(source, _make_cylinder("other", sx=7)))
        self.assertEqual(np.count_nonzero(copied, axis=1).max(), 2)
        np.testing.assert_allclose(copied.sum(axis=1), 1)

    def test_a_target_with_a_shape_of_its_own_keeps_it(self):
        source, joints, _skin = self._posed_source()
        self._bend(joints, 0)
        target = cmds.duplicate(source, name="copyDst")[0]
        smile = cmds.duplicate(source, name="smile")[0]
        cmds.move(0, 1, 0, f"{smile}.vtx[0:20]", relative=True)
        blend = cmds.blendShape(smile, target, name="faces")[0]
        SkinUtils.copy_weights(source, target)
        self.assertIn(blend, cmds.listHistory(target))
        self.assertGoAlike(source, target, joints)
        cmds.setAttr(f"{blend}.smile", 1)
        moved = [round(p.y - q.y, 3) for p, q in zip(SkinUtils._world_points(target), SkinUtils._world_points(source))]
        self.assertEqual(moved, [1.0] * 21 + [0.0] * (len(moved) - 21))
        # Off its bind pose the shape cannot be taken back under it: said, and never dropped.
        late = cmds.duplicate(source, name="late")[0]
        blend = cmds.blendShape(smile, late, name="lateFaces")[0]
        with mock.patch.object(cmds, "warning") as warned:
            SkinUtils.copy_weights(source, late)
        self.assertIn("lateFaces", str(warned.call_args_list))
        self.assertIn(blend, cmds.listHistory(late))

    def test_a_copy_is_one_undo_step(self):
        cmds.undoInfo(state=True, infinity=True)
        source, joints, skin = self._posed_source()
        target = cmds.duplicate(source, name="copyDst")[0]
        SkinUtils.copy_weights(source, target)
        cmds.undo()
        self.assertEqual(cmds.ls(type="skinCluster"), [skin])
        cmds.redo()
        self.assertGoAlike(source, target, joints)

    def test_mirror_weights(self):
        tube = _make_cylinder(sx=8, sy=10)
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints)
        influences = SkinUtils.get_influences(sc)
        n = len(influences)
        positions = _vertex_positions(tube)
        # Author an asymmetric state: +X side fully on the end joint, the rest
        # on the middle joint.
        weights = []
        for x, _, _ in positions:
            weights.extend([0.0, 0.0, 1.0] if x > 0.1 else [0.0, 1.0, 0.0])
        SkinUtils.set_weights(sc, weights, normalize=False, undoable=False)
        SkinUtils.mirror_weights(
            tube, axis="YZ", influence_association=("closestJoint",)
        )
        mirrored, _ = SkinUtils.get_weights(sc)
        neg_verts = [i for i, (x, _, _) in enumerate(positions) if x < -0.1]
        self.assertTrue(neg_verts)
        j1_mean = sum(_row(mirrored, n, v)[0] for v in neg_verts) / len(neg_verts)
        self.assertGreater(j1_mean, 0.9)

    def test_default_export_path_is_a_fresh_temp_artifact(self):
        """No path: the XML goes to a fresh ``ptk.TempArtifacts`` folder (aged
        out by its sweep), under the mesh's own name -- never a fixed
        ``<maya tmp>/skin_weights/<mesh>.xml`` that a second export, or
        another mesh of that name, overwrote. Added: 2026-10-13"""
        import pythontk as ptk

        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        SkinUtils.bind_to_curve(
            tube, joints, centerline=[(-5, 0, 0), (0, 0, 0), (5, 0, 0)]
        )
        first = SkinUtils.export_weights(tube)
        second = SkinUtils.export_weights(tube)
        root = os.path.normcase(os.path.realpath(ptk.TempArtifacts.root()))
        for path in (first, second):
            self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
            self.assertTrue(os.path.isfile(path), path)
            self.assertTrue(
                os.path.normcase(os.path.realpath(path)).startswith(root), path
            )
            self.assertEqual(os.path.basename(path), f"{tube}.xml")
        self.assertNotEqual(os.path.dirname(first), os.path.dirname(second))

    def test_a_weight_file_gives_back_the_weights_it_was_given(self):
        """Maya writes three decimals, and leaves out what is under a thousandth."""
        tube = _make_cylinder()
        skin = SkinUtils.bind(tube, _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)]))
        given = np.random.default_rng(2).random((len(self._weights(skin)), 3)) * [1, 1, 0.001]
        given /= given.sum(axis=1, keepdims=True)
        scramble = np.tile([1.0, 0.0, 0.0], len(given))
        folder = self._weight_folder()
        SkinUtils._write_exact(skin, given.ravel())
        path = SkinUtils.export_weights(tube, os.path.join(folder, "exact.xml"))
        cmds.deformerWeights("old.xml", path=folder, export=True, deformer=skin, vertexConnections=True)
        for name, within in ((path, 1e-7), (os.path.join(folder, "old.xml"), 2e-3)):
            SkinUtils._write_exact(skin, scramble)
            SkinUtils.import_weights(tube, name)
            read = self._weights(skin)
            np.testing.assert_allclose(read, given, atol=within, err_msg=name)
            np.testing.assert_allclose(read.sum(axis=1), 1, atol=1e-12)

    def _weight_folder(self):
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "temp_tests", "skin_weights")
        os.makedirs(folder, exist_ok=True)
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    def test_export_import_roundtrip(self):
        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind_to_curve(
            tube, joints, centerline=[(-5, 0, 0), (0, 0, 0), (5, 0, 0)]
        )
        path = SkinUtils.export_weights(tube, os.path.join(self._weight_folder(), "roundtrip.xml"))
        self.assertTrue(os.path.isfile(path))
        check, close = SkinUtils.get_deform_check(tube), ptk.DeformLimits(stray=1e-4)
        SkinUtils.set_weights(  # everything onto the first joint
            sc, [1.0, 0.0, 0.0] * check.count, normalize=False, undoable=False
        )
        self.assertFalse(SkinUtils.compare_deform(tube, check, close).ok)
        SkinUtils.import_weights(tube, path, method="index")
        report = SkinUtils.compare_deform(tube, check, close)
        self.assertTrue(report.ok, report)


# ----------------------------------------------------------------------
# Parametric curve solver
# ----------------------------------------------------------------------


class TestBindToCurveIsQuiet(MayaTkTestCase):
    """``bind_to_curve`` writes rows the solve already pinned to sum to 1.

    Regression: the new cluster's INTERACTIVE normalization re-normalizes on
    every ``setWeights`` -- whatever its normalize flag -- and warned
    "Specified weights required modification for normalization" on every
    tube-rig build, though no weight changed.
    """

    def test_bind_writes_the_solve_exactly_without_a_warning(self):
        from maya.api import OpenMaya as om

        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (-2, 0, 0), (1, 0, 0), (5, 0, 0)])
        centerline = [(-5, 0, 0), (0, 0, 0), (5, 0, 0)]
        solved, influences = CurveWeights.solve(tube, joints, centerline=centerline)
        messages = []
        callback = om.MCommandMessage.addCommandOutputCallback(
            lambda message, _kind, _data: messages.append(message)
        )
        try:
            skin = SkinUtils.bind_to_curve(tube, joints, centerline=centerline)
        finally:
            om.MMessage.removeCallback(callback)
        self.assertFalse([m for m in messages if "normalization" in m], messages)
        written, _ = SkinUtils.get_weights(skin)
        self.assertLess(max(abs(a - b) for a, b in zip(written, solved)), 1e-12)
        # The cluster keeps Maya's default (interactive) normalization.
        self.assertEqual(cmds.getAttr(f"{skin}.normalizeWeights"), 1)


class TestCurveWeights(MayaTkTestCase):
    CENTERLINE = [(-5, 0, 0), (0, 0, 0), (5, 0, 0)]

    def _solved(
        self, profile="smoothstep", sy=10, sx=12, joints_at=None, **solve_kwargs
    ):
        tube = _make_cylinder(sx=sx, sy=sy)
        joints = _make_chain(joints_at or self.CENTERLINE)
        weights, influences = CurveWeights.solve(
            tube, joints, centerline=self.CENTERLINE, profile=profile, **solve_kwargs
        )
        return tube, joints, weights, influences

    def test_get_arc_lengths(self):
        curve = cmds.curve(ep=[(-5, 0, 0), (5, 0, 0)], d=1)
        lengths = NurbsUtils.get_arc_lengths(
            curve, [(-5, 0, 0), (0, 0, 0), (2.5, 0, 0), (99, 3, 4)]
        )
        self.assertAlmostEqual(lengths[0], 0.0, places=6)
        self.assertAlmostEqual(lengths[1], 5.0, places=6)
        self.assertAlmostEqual(lengths[2], 7.5, places=6)
        self.assertAlmostEqual(lengths[3], 10.0, places=6)  # clamped past the end
        self.assertAlmostEqual(NurbsUtils.get_curve_length(curve), 10.0, places=6)

    def test_ring_uniformity(self):
        # STRAIGHT centerline: per-vertex projection is exact here. The bent
        # case — where it is not — is test_rings_share_one_station below.
        tube, joints, weights, influences = self._solved()
        n = len(influences)
        for x, verts in _rings_by_x(tube).items():
            for i in range(n):
                column = [_row(weights, n, v)[i] for v in verts]
                self.assertLess(
                    max(column) - min(column),
                    1e-6,
                    f"ring x={x} influence {i} is not uniform",
                )

    def test_weights_sum_to_one(self):
        _, _, weights, influences = self._solved()
        n = len(influences)
        for v in range(len(weights) // n):
            self.assertAlmostEqual(sum(_row(weights, n, v)), 1.0, places=9)

    def test_degree_one_max_two_influences(self):
        _, _, weights, influences = self._solved(degree=1)
        n = len(influences)
        for v in range(len(weights) // n):
            nonzero = [w for w in _row(weights, n, v) if w > 1e-9]
            self.assertLessEqual(len(nonzero), 2)

    def test_influence_support_bounded_by_degree(self):
        # 6 joints, default cubic: at most degree + 1 = 4 influences.
        joints_at = [(x, 0, 0) for x in (-5, -3, -1, 1, 3, 5)]
        _, _, weights, influences = self._solved(joints_at=joints_at)
        n = len(influences)
        for v in range(len(weights) // n):
            nonzero = [w for w in _row(weights, n, v) if w > 1e-9]
            self.assertLessEqual(len(nonzero), 4)

    def test_quadratic_basis_values(self):
        # 3 joints clamp the default cubic to degree 2 — a single Bezier
        # segment over the [0, 10] arc: at the mid ring (u = 0.5) the basis
        # is exactly ((1-u)^2, 2u(1-u), u^2) = (0.25, 0.5, 0.25).
        tube, joints, weights, influences = self._solved(sy=4)
        n = len(influences)
        for v in _rings_by_x(tube)[0.0]:
            row = _row(weights, n, v)
            self.assertAlmostEqual(row[0], 0.25, places=4)
            self.assertAlmostEqual(row[1], 0.50, places=4)
            self.assertAlmostEqual(row[2], 0.25, places=4)

    def test_smooth_basis_spreads_station_rings(self):
        # The smooth basis must NOT rigidly pin interior joint-station rings
        # to their joint (the degree-1 hinge-crease behavior): weight spreads
        # across neighbors while the end stations stay pinned (clamped knots).
        joints_at = [(x, 0, 0) for x in (-5, -2.5, 0, 2.5, 5)]
        tube, joints, weights, influences = self._solved(sy=4, joints_at=joints_at)
        n = len(influences)
        rings = _rings_by_x(tube)
        for v in rings[0.0]:  # interior station: blended, not rigid
            row = _row(weights, n, v)
            self.assertLess(max(row), 1.0 - 1e-3)
            self.assertGreaterEqual(len([w for w in row if w > 0.05]), 2)
        for v in rings[-5.0]:  # end station: fully pinned
            self.assertAlmostEqual(_row(weights, n, v)[0], 1.0, places=6)

    def test_caps_clamp_to_end_joints(self):
        tube, joints, weights, influences = self._solved()
        n = len(influences)
        for v, (x, _, _) in enumerate(_vertex_positions(tube)):
            if x <= -5 + 1e-4:
                self.assertAlmostEqual(_row(weights, n, v)[0], 1.0, places=6)
            elif x >= 5 - 1e-4:
                self.assertAlmostEqual(_row(weights, n, v)[-1], 1.0, places=6)

    def test_profile_values(self):
        # 2 joints spanning [-5, 5]; sy=4 puts a ring exactly at x=-2.5,
        # i.e. t=0.25 along the single joint segment:
        # linear -> 0.25, smoothstep -> 3t^2 - 2t^3 = 0.15625.
        tube = _make_cylinder(sx=8, sy=4)
        joints = _make_chain([(-5, 0, 0), (5, 0, 0)])
        for profile, expected in (("linear", 0.25), ("smoothstep", 0.15625)):
            weights, influences = CurveWeights.solve(
                tube, joints, centerline=[(-5, 0, 0), (5, 0, 0)], profile=profile
            )
            n = len(influences)
            ring = _rings_by_x(tube)[-2.5]
            for v in ring:
                self.assertAlmostEqual(_row(weights, n, v)[1], expected, places=6)

    def test_curve_node_equals_centerline(self):
        tube = _make_cylinder()
        joints = _make_chain(self.CENTERLINE)
        curve = cmds.curve(ep=self.CENTERLINE, d=1)
        via_curve, _ = CurveWeights.solve(tube, joints, curve=curve)
        via_centerline, _ = CurveWeights.solve(tube, joints, centerline=self.CENTERLINE)
        for a, b in zip(via_curve, via_centerline):
            self.assertAlmostEqual(a, b, places=6)

    def test_unordered_joints_raise(self):
        tube = _make_cylinder()
        joints = _make_loose_joints([(0, 0, 0), (-5, 0, 0), (5, 0, 0)])
        with self.assertRaises(ValueError):
            CurveWeights.solve(tube, joints, centerline=self.CENTERLINE)

    def test_solve_arg_validation(self):
        tube = _make_cylinder()
        joints = _make_chain(self.CENTERLINE)
        with self.assertRaises(ValueError):  # neither curve nor centerline
            CurveWeights.solve(tube, joints)
        with self.assertRaises(ValueError):  # both
            curve = cmds.curve(ep=self.CENTERLINE, d=1)
            CurveWeights.solve(tube, joints, curve=curve, centerline=self.CENTERLINE)
        with self.assertRaises(ValueError):  # unknown profile
            CurveWeights.solve(
                tube, joints, centerline=self.CENTERLINE, profile="bogus"
            )

    def test_temp_curve_cleanup(self):
        tube = _make_cylinder()
        joints = _make_chain(self.CENTERLINE)
        curves_before = set(cmds.ls(type="nurbsCurve"))
        CurveWeights.solve(tube, joints, centerline=self.CENTERLINE)
        self.assertEqual(set(cmds.ls(type="nurbsCurve")), curves_before)

    def test_rings_share_one_station(self):
        # Ring grouping must give every member of a ring byte-identical
        # weights. Asserted against a BENT centerline: on a straight tube
        # per-vertex projection is already uniform, so a straight fixture
        # (test_ring_uniformity above) cannot tell the two apart.
        tube = _make_cylinder(sx=8, sy=6)
        joints = _make_chain(self.CENTERLINE)
        rings = list(_rings_by_x(tube).values())
        bent = [(-5, 0, 0), (-2, 2.5, 0), (2, 2.5, 0), (5, 0, 0)]
        n = len(joints)

        ringed, _ = CurveWeights.solve(tube, joints, centerline=bent, rings=rings)
        for ring in rings:
            rows = [_row(ringed, n, v) for v in ring]
            for row in rows[1:]:
                self.assertEqual(row, rows[0])

        # ...and without the rings the same bend visibly skews a ring: the
        # inside of the cross-section projects short of the outside.
        plain, _ = CurveWeights.solve(tube, joints, centerline=bent)
        worst = 0.0
        for ring in rings:
            for i in range(n):
                column = [_row(plain, n, v)[i] for v in ring]
                worst = max(worst, max(column) - min(column))
        self.assertGreater(
            worst, 1e-3, "fixture is too gentle to exercise the ring grouping"
        )

    def test_rings_out_of_range_ids_are_ignored(self):
        # Partial / stale ring maps must degrade to per-vertex projection
        # rather than raising or shifting weights.
        tube = _make_cylinder(sx=8, sy=6)
        joints = _make_chain(self.CENTERLINE)
        plain, _ = CurveWeights.solve(tube, joints, centerline=self.CENTERLINE)
        junk, _ = CurveWeights.solve(
            tube, joints, centerline=self.CENTERLINE, rings=[[10**6, -1], []]
        )
        for a, b in zip(plain, junk):
            self.assertAlmostEqual(a, b, places=9)


# ----------------------------------------------------------------------
# Curve geometry: weighting a NURBS curve's CVs (the IK logic curve)
# ----------------------------------------------------------------------


class TestCurveGeometryWeights(MayaTkTestCase):
    """The tube rig skins its IK curve to driver joints through the SAME
    parametric path as the mesh — CV stations come from Greville abscissae.
    """

    CENTERLINE = [(-5, 0, 0), (-1, 2, 0), (3, 2, 0), (5, 0, 0)]

    def _curve_and_drivers(self):
        curve = cmds.curve(ep=self.CENTERLINE, d=3, name="axisCurve")
        drivers = _make_loose_joints(
            [cmds.pointPosition(f"{curve}.ep[{i}]", w=True) for i in range(4)],
            prefix="drvJnt",
        )
        return curve, drivers

    def test_greville_pins_ends_and_increases(self):
        curve, _ = self._curve_and_drivers()
        lengths = NurbsUtils.get_greville_arc_lengths(curve)
        n_cvs = len(cmds.ls(f"{curve}.cv[*]", flatten=True))
        self.assertEqual(len(lengths), n_cvs)
        # Clamped curve: first/last CV sit exactly at the curve's ends.
        # The end compares with a relative tolerance because Maya's
        # findLengthFromParam (numeric integration) and MFnNurbsCurve.length()
        # disagree at ~1e-6 relative; production stations all come from
        # findLengthFromParam, so the two are never mixed.
        total = NurbsUtils.get_curve_length(curve)
        self.assertAlmostEqual(lengths[0], 0.0, places=6)
        self.assertAlmostEqual(lengths[-1], total, delta=total * 1e-4)
        for a, b in zip(lengths, lengths[1:]):
            self.assertLessEqual(a, b + 1e-9, "greville stations must not go backward")

    def test_greville_matches_projection_on_a_degree_one_curve(self):
        # A degree-1 curve's CVs lie ON the curve, so the exact (Greville)
        # and approximate (projected) stations must agree — this pins the
        # off-by-one knot-slice convention Maya's knots() array imposes.
        curve = cmds.curve(p=[(0, 0, 0), (3, 0, 0), (3, 4, 0)], d=1)
        greville = NurbsUtils.get_greville_arc_lengths(curve)
        projected = NurbsUtils.get_arc_lengths(curve, [(0, 0, 0), (3, 0, 0), (3, 4, 0)])
        for a, b in zip(greville, projected):
            self.assertAlmostEqual(a, b, places=6)

    def test_solve_on_curve_geometry(self):
        curve, drivers = self._curve_and_drivers()
        weights, influences = CurveWeights.solve(curve, drivers, curve=curve)
        n = len(influences)
        n_cvs = len(cmds.ls(f"{curve}.cv[*]", flatten=True))
        self.assertEqual(len(weights), n_cvs * n)
        dominant = []
        for v in range(n_cvs):
            row = _row(weights, n, v)
            self.assertAlmostEqual(sum(row), 1.0, places=9)
            self.assertLessEqual(len([w for w in row if w > 1e-9]), 4)
            dominant.append(max(range(n), key=lambda i: row[i]))
        # Influence order must follow the curve: a CV may never be dominated
        # by a driver BEHIND the previous CV's driver (the closest-distance
        # failure that kinked posed tubes).
        for a, b in zip(dominant, dominant[1:]):
            self.assertLessEqual(a, b, f"dominance goes backward: {dominant}")

    def test_bind_to_curve_on_curve_geometry(self):
        curve, drivers = self._curve_and_drivers()
        sc = SkinUtils.bind_to_curve(curve, drivers, curve=curve, name="curveSkin")
        self.assertTrue(cmds.objExists(sc))
        self.assertEqual(SkinUtils.get_skin_cluster(curve), sc)
        weights, influences = SkinUtils.get_weights(sc)
        n = len(influences)
        n_cvs = len(cmds.ls(f"{curve}.cv[*]", flatten=True))
        self.assertEqual(len(weights) // n, n_cvs)
        for v in range(n_cvs):
            self.assertAlmostEqual(sum(_row(weights, n, v)), 1.0, places=5)

    def test_failed_weight_write_leaves_geometry_unbound(self):
        """A weight write that fails must roll the cluster back.

        Callers (TubeRig.skin_mesh / skin_curve_to_drivers) catch a failed
        parametric bind and fall back to a plain bind. A half-written
        cluster left behind makes that fallback raise 'already bound', so
        the geometry would keep DEFAULT weights while the caller reports
        failure — worse than never having tried.
        """
        curve, drivers = self._curve_and_drivers()
        original = SkinUtils.set_weights

        def boom(*args, **kwargs):
            raise RuntimeError("simulated weight-write failure")

        SkinUtils.set_weights = staticmethod(boom)
        try:
            with self.assertRaises(RuntimeError):
                SkinUtils.bind_to_curve(curve, drivers, curve=curve, name="failSkin")
        finally:
            SkinUtils.set_weights = original
        self.assertIsNone(
            SkinUtils.get_skin_cluster(curve), "partial skinCluster was not rolled back"
        )
        # ...and the geometry is genuinely re-bindable afterwards.
        self.assertTrue(SkinUtils.bind_to_curve(curve, drivers, curve=curve))

    def test_curve_skin_weight_io_uses_cv_components(self):
        # get/set/prune/normalize must address .cv[] on a skinned curve;
        # a hardcoded .vtx[] selector raises or silently misses.
        curve, drivers = self._curve_and_drivers()
        sc = SkinUtils.bind_to_curve(curve, drivers, curve=curve, name="curveSkin2")
        before, influences = SkinUtils.get_weights(sc)
        n = len(influences)
        flat = [1.0 if i % n == 0 else 0.0 for i in range(len(before))]
        SkinUtils.set_weights(sc, flat, normalize=False, undoable=True)
        after, _ = SkinUtils.get_weights(sc)
        self.assertAlmostEqual(after[0], 1.0, places=6)
        SkinUtils.prune_weights(sc, below=0.001)
        SkinUtils.normalize_weights(sc)
        final, _ = SkinUtils.get_weights(sc)
        for v in range(len(final) // n):
            self.assertAlmostEqual(sum(_row(final, n, v)), 1.0, places=5)


# ----------------------------------------------------------------------
# Quality: the candy-wrapper metric
# ----------------------------------------------------------------------


class TestSkinQuality(MayaTkTestCase):
    """The two failure modes of naive tube skinning, asserted separately:

    - candy-wrapper: linear blending collapses a ring's radius under twist
      (fixed by dual quaternion skinning);
    - dead twist: Maya's closest-distance bind weights mid-tube rings to the
      bone segment, so an end joint's twist never propagates down the tube
      (fixed by parametric arc-length weights).
    """

    CENTERLINE = [(-5, 0, 0), (0, 0, 0), (5, 0, 0)]

    def _min_ring_radius(self, mesh, verts):
        cmds.refresh()
        positions = _vertex_positions(mesh)
        return min(math.hypot(positions[v][1], positions[v][2]) for v in verts)

    def _mean_ring_twist_deg(self, mesh, verts, rest_positions):
        """Mean angular displacement of ring verts around the +X tube axis."""
        cmds.refresh()
        positions = _vertex_positions(mesh)
        deltas = []
        for v in verts:
            before = math.atan2(rest_positions[v][2], rest_positions[v][1])
            after = math.atan2(positions[v][2], positions[v][1])
            delta = math.degrees(after - before)
            while delta > 180:
                delta -= 360
            while delta < -180:
                delta += 360
            deltas.append(abs(delta))
        return sum(deltas) / len(deltas)

    def test_dqs_preserves_ring_radius_under_twist(self):
        """Identical parametric weights, classic vs DQS blending: at the ring
        weighted 0.5/0.5 a 90-deg twist collapses classic to ~cos(45deg) while
        DQS holds the radius (candy-wrapper metric)."""
        results = {}
        for method in ("classic", "dqs"):
            tube = _make_cylinder(f"quality_{method}", sx=16, sy=4)
            joints = _make_chain(self.CENTERLINE, prefix=f"quality_{method}Jnt")
            SkinUtils.bind_to_curve(
                tube, joints, centerline=self.CENTERLINE, skinning_method=method
            )
            ring = _rings_by_x(tube)[2.5]
            cmds.setAttr(f"{joints[-1]}.rotateX", 90)
            results[method] = self._min_ring_radius(tube, ring)
        self.assertLess(
            results["classic"],
            0.85,
            f"expected classic linear blending to candy-wrap ({results['classic']:.3f})",
        )
        self.assertGreater(
            results["dqs"],
            0.97,
            f"parametric+DQS ring collapsed to {results['dqs']:.3f} (candy-wrapper)",
        )
        self.assertGreater(results["dqs"], results["classic"] + 0.1)

    def test_parametric_twist_distribution(self):
        """A 90-deg end twist must reach the ring halfway down the last
        segment substantially (~51 deg under the quadratic basis; a linear
        blend would give 45). Parametric weights deliver it; the raw
        closest-distance bind leaves the ring nearly rigid."""
        tube_raw = _make_cylinder("twistRaw", sx=16, sy=4)
        joints_raw = _make_chain(self.CENTERLINE, prefix="twistRawJnt")
        cmds.skinCluster(joints_raw, tube_raw, toSelectedBones=True)

        tube_par = _make_cylinder("twistPar", sx=16, sy=4)
        joints_par = _make_chain(self.CENTERLINE, prefix="twistParJnt")
        SkinUtils.bind_to_curve(tube_par, joints_par, centerline=self.CENTERLINE)

        rest_raw = _vertex_positions(tube_raw)
        rest_par = _vertex_positions(tube_par)
        ring_raw = _rings_by_x(tube_raw)[2.5]
        ring_par = _rings_by_x(tube_par)[2.5]

        cmds.setAttr(f"{joints_raw[-1]}.rotateX", 90)
        cmds.setAttr(f"{joints_par[-1]}.rotateX", 90)

        twist_raw = self._mean_ring_twist_deg(tube_raw, ring_raw, rest_raw)
        twist_par = self._mean_ring_twist_deg(tube_par, ring_par, rest_par)
        self.assertGreater(
            twist_par, 35.0, f"parametric twist too low: {twist_par:.1f}"
        )
        self.assertLess(twist_par, 55.0, f"parametric twist too high: {twist_par:.1f}")
        self.assertLess(
            twist_raw,
            15.0,
            "expected the raw closest-distance bind to strand the twist "
            f"(got {twist_raw:.1f} deg)",
        )


# ----------------------------------------------------------------------
# Procedural falloff / deformers
# ----------------------------------------------------------------------


class TestApplyFalloff(MayaTkTestCase):
    def _setup(self):
        tube = _make_cylinder(sx=8, sy=10)
        joints = _make_chain([(-5, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints)
        cmds.select(clear=True)
        anchor = cmds.joint(p=(5, 0, 0), name="falloffAnchorJnt")
        return tube, joints, sc, anchor

    def test_linear_matches_legacy_formula(self):
        tube, joints, sc, anchor = self._setup()
        radius = 3.0
        count = SkinUtils.apply_falloff(
            sc,
            target_influence=anchor,
            source_influence=joints[-1],
            center=(5, 0, 0),
            radius=radius,
            profile="linear",
        )
        self.assertGreater(count, 0)
        influences = SkinUtils.get_influences(sc)
        anchor_idx = [i.split("|")[-1] for i in influences].index(anchor)
        weights, _ = SkinUtils.get_weights(sc)
        n = len(influences)
        for v, (x, y, z) in enumerate(_vertex_positions(tube)):
            d = math.sqrt((x - 5) ** 2 + y**2 + z**2)
            actual = _row(weights, n, v)[anchor_idx]
            if d <= radius:
                self.assertAlmostEqual(actual, 1.0 - d / radius, places=4)
            else:
                self.assertAlmostEqual(actual, 0.0, places=6)

    def test_adds_influence(self):
        tube, joints, sc, anchor = self._setup()
        self.assertNotIn(
            anchor, [i.split("|")[-1] for i in SkinUtils.get_influences(sc)]
        )
        SkinUtils.apply_falloff(sc, anchor, center=(5, 0, 0), radius=2.0)
        self.assertIn(anchor, [i.split("|")[-1] for i in SkinUtils.get_influences(sc)])

    def test_center_from_node(self):
        tube, joints, sc, anchor = self._setup()
        count = SkinUtils.apply_falloff(sc, anchor, center=anchor, radius=2.0)
        self.assertGreater(count, 0)


class TestAddInfluence(MayaTkTestCase):
    """``add_influence`` — the late-influence primitive behind the tube rig's
    end anchors (2026-08-30): an influence can be registered at an explicit
    bind pose instead of wherever it happens to stand."""

    def _setup(self):
        tube = _make_cylinder(sx=8, sy=10)
        joints = _make_chain([(-5, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints)
        cmds.select(clear=True)
        anchor = cmds.joint(p=(5, 0, 0), name="addInfluenceJnt")
        return tube, joints, sc, anchor

    def test_returns_physical_index_and_is_idempotent(self):
        tube, joints, sc, anchor = self._setup()
        idx = SkinUtils.add_influence(sc, anchor)
        leaves = [i.split("|")[-1] for i in SkinUtils.get_influences(sc)]
        self.assertEqual(leaves[idx], anchor)
        self.assertEqual(SkinUtils.add_influence(sc, anchor), idx)
        self.assertEqual(len(SkinUtils.get_influences(sc)), 3, "added twice")

    def test_bind_matrix_registers_the_bind_pose_elsewhere(self):
        """Registered 4 units below where it stands, the influence contributes
        a +4 lift to the vertices it fully drives — the deformation is measured
        from the given pose, not from the joint's current one."""
        tube, joints, sc, anchor = self._setup()
        before = _vertex_positions(tube)
        end_verts = [v for v, (x, _, _) in enumerate(before) if x > 4.9]
        self.assertTrue(end_verts)
        bind_below = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 5, -4, 0, 1]

        SkinUtils.add_influence(sc, anchor, bind_matrix=bind_below)
        SkinUtils.set_vertex_weights(sc, {v: {anchor: 1.0} for v in end_verts})

        after = _vertex_positions(tube)
        for v in end_verts:
            self.assertAlmostEqual(after[v][1] - before[v][1], 4.0, places=3)
            self.assertAlmostEqual(after[v][0] - before[v][0], 0.0, places=3)


class TestDeltaMush(MayaTkTestCase):
    def test_add_delta_mush(self):
        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (5, 0, 0)])
        SkinUtils.bind(tube, joints)
        node = SkinUtils.add_delta_mush(
            tube, smoothing_iterations=7, smoothing_step=0.4, pin_border_vertices=False
        )
        self.assertEqual(cmds.nodeType(node), "deltaMush")
        self.assertEqual(cmds.getAttr(f"{node}.smoothingIterations"), 7)
        self.assertAlmostEqual(cmds.getAttr(f"{node}.smoothingStep"), 0.4, places=6)
        self.assertFalse(cmds.getAttr(f"{node}.pinBorderVertices"))


class TestSampleLocalsReusesRepeatedMatrices(MayaTkTestCase):
    """A flatten samples its joints at every frame of the export
    range, and on a production module 86% of those rows repeated the previous one.
    ``WorldFitBake.sample_locals`` now repeats the previous row for a local matrix
    EQUAL to the previous one instead of decomposing it again -- so what is pinned
    is that the rows are the ones a decomposition of every frame gives, on a rig
    that holds still for stretches (an animated ancestor, an IK handle constrained
    to a locator whose parent moves) beside a decoy that moves on every frame.

    Skipping the still frames outright (no time change, no matrix pull) was tried
    first and REFUSED: on the production module it changed three sampled tracks
    (a frame that evaluates identically inputs-wise need not evaluate identically),
    so the evaluation stays and only its decomposition is reused."""

    FRAMES = [float(f) for f in range(1, 41)]

    @staticmethod
    def _key(node, attr, pairs):
        for time, value in pairs:
            cmds.setKeyframe(
                node,
                attribute=attr,
                time=time,
                value=value,
                inTangentType="linear",
                outTangentType="linear",
            )

    def _build(self):
        cmds.playbackOptions(
            animationStartTime=1, animationEndTime=40, minTime=1, maxTime=40
        )
        world = cmds.group(empty=True, name="ss_world")
        top = cmds.group(empty=True, name="ss_top")  # moves on 11-20 and 31-40
        self._key(top, "translateX", [(1, 0), (10, 0), (20, 5), (30, 5), (40, 9)])
        cmds.select(clear=True)
        first = [cmds.joint(name="ss_a%d" % i, position=(0, i, 0)) for i in range(3)]
        cmds.parent(first[0], top)
        rig = cmds.group(empty=True, name="ss_rig")
        cmds.select(clear=True)
        second = [
            cmds.joint(name="ss_b%d" % i, position=(4, i * 2, 1 - i % 2))
            for i in range(3)
        ]
        cmds.parent(second[0], rig)
        handle = cmds.ikHandle(
            startJoint="ss_b0", endEffector="ss_b2", solver="ikRPsolver", name="ss_ik"
        )[0]
        driver = cmds.group(empty=True, name="ss_ctl_grp")  # moves on 6-8
        target = cmds.spaceLocator(name="ss_ctl")[0]
        cmds.parent(target, driver)
        cmds.xform(target, worldSpace=True, translation=(4, 4, 0))
        cmds.pointConstraint(target, handle)
        self._key(driver, "translateY", [(1, 0), (5, 0), (8, -1)])
        decoy = cmds.polyCube(name="ss_decoy", constructionHistory=False)[0]
        self._key(decoy, "translateZ", [(1, 0), (40, 39)])
        cmds.currentTime(1)
        return [
            (path, cmds.ls(path, uuid=True)[0], cmds.ls(world, long=True)[0], True)
            for path in cmds.ls(
                ["ss_a0", "ss_a1", "ss_a2", "ss_b0", "ss_b1", "ss_b2"], long=True
            )
        ]

    def test_a_repeated_matrix_repeats_the_row_it_would_have_decomposed_to(self):
        from unittest import mock

        import maya.api.OpenMaya as om2

        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        plan = self._build()
        real = om2.MTransformationMatrix
        with mock.patch(
            "maya.api.OpenMaya.MTransformationMatrix", side_effect=real
        ) as spy:
            rows = WorldFitBake.sample_locals(plan, self.FRAMES)
        decomposed = spy.call_count
        # Every frame on its own -- nothing to repeat -- is the reference (the
        # rotations here stay far from the euler wrap, which a lone frame skips).
        reference = {key: [] for key in rows}
        for frame in self.FRAMES:
            for key, value in WorldFitBake.sample_locals(plan, [frame]).items():
                reference[key].extend(value)
        self.assertEqual(rows, reference)
        total = len(plan) * len(self.FRAMES)
        self.assertLess(decomposed, total // 2, f"{decomposed} of {total}")
        moving = [key for key, value in rows.items() if value[0] != value[-1]]
        self.assertEqual(len(moving), 6, "every influence must really move")


class TestGeometryDag(MayaTkTestCase):
    def test_a_transform_resolves_to_its_visible_shape_not_the_orig(self):
        """A bound mesh's transform also parents its intermediate orig; the
        path must name the deformed shape (MDagPath.hasFn answered True for
        the transform, so the transform's own path came back)."""
        tube = _make_cylinder()
        SkinUtils.bind(tube, _make_chain([(-5, 0, 0), (5, 0, 0)]))
        dag = CurveWeights._geometry_dag(tube)
        self.assertTrue(dag.node().hasFn(om.MFn.kMesh))
        self.assertFalse(om.MFnDagNode(dag).isIntermediateObject)
        self.assertEqual(
            dag.fullPathName(),
            cmds.listRelatives(tube, shapes=True, noIntermediate=True, fullPath=True)[
                0
            ],
        )


# ----------------------------------------------------------------------
# add_to_skin: extra geometry onto an existing bind, at any pose
# ----------------------------------------------------------------------


class TestAddToSkin(MayaTkTestCase):
    """A part modeled against a POSED rig joins the skin where it sits, under
    the cluster's existing bind (the production case: a connector modeled
    inside a tube-rigged plug while the rig stood away from its bind pose)."""

    def _posed_rig(self, skinning_method="dqs"):
        tube = _make_cylinder()
        joints = _make_chain([(-5, 0, 0), (0, 0, 0), (5, 0, 0)])
        sc = SkinUtils.bind(tube, joints, skinning_method=skinning_method)
        # Move the rig off its bind pose before the part is modeled.
        cmds.setAttr(f"{joints[1]}.rotateZ", 35)
        cmds.setAttr(f"{joints[0]}.translateY", 2)
        tip = cmds.xform(joints[2], q=True, ws=True, t=True)
        insert = cmds.polyCube(name="insertGeo", w=0.6, h=0.6, d=0.6)[0]
        cmds.xform(insert, ws=True, t=tip)
        cmds.rotate(0, 0, 35, insert)
        return tube, joints, sc, insert

    @staticmethod
    def _points(mesh):
        return [om.MPoint(p) for p in SkinUtils._world_points(mesh)]

    @staticmethod
    def _worst(a, b):
        return max((p - q).length() for p, q in zip(a, b))

    @staticmethod
    def _spans(points):
        return [(a - b).length() for a in points for b in points]

    def test_combine_lands_in_place_and_keeps_the_bind(self):
        tube, joints, sc, insert = self._posed_rig()
        base_before = self._points(tube)
        insert_points = self._points(insert)
        bind_before = [
            cmds.getAttr(f"{sc}.bindPreMatrix[{i}]") for i in range(len(joints))
        ]

        result = SkinUtils.add_to_skin(tube, insert)

        self.assertEqual(result, cmds.ls(tube, long=True))
        self.assertFalse(cmds.objExists(insert))
        self.assertEqual(SkinUtils.get_skin_cluster(tube), sc)
        points = self._points(tube)
        n = len(base_before)
        self.assertEqual(len(points), n + len(insert_points))
        self.assertLess(self._worst(points[:n], base_before), 1e-6)
        self.assertLess(self._worst(points[n:], insert_points), 1e-3)
        self.assertEqual(
            [cmds.getAttr(f"{sc}.bindPreMatrix[{i}]") for i in range(len(joints))],
            bind_before,
        )
        self.assertEqual(cmds.ls("addToSkin_tmp*"), [])

    def test_a_rig_bound_the_older_way_takes_a_part_too(self):
        """Its skin is fed through group nodes and a tweak, names no original shape, and deforms only the
        vertices those list: a new one would have stood still."""
        old = {"deformationUseComponentTags": 0, "deformationCreateTweak": 1}
        for name, value in old.items():
            was = cmds.optionVar(query=name) if cmds.optionVar(exists=name) else None
            self.addCleanup(
                cmds.optionVar, **({"remove": name} if was is None else {"intValue": (name, was)})
            )
            cmds.optionVar(intValue=(name, value))
        tube, joints, sc, insert = self._posed_rig()
        feeds = cmds.ls(cmds.listHistory(tube, pruneDagObjects=True), type=("groupParts", "tweak"))
        parts = cmds.ls(feeds, type="groupParts")
        self.assertTrue(parts and len(feeds) > len(parts), "fixture: not bound the older way")
        for plug in cmds.listConnections(f"{sc}.originalGeometry", plugs=True, connections=True) or []:
            if plug.startswith(sc):
                cmds.disconnectAttr(cmds.connectionInfo(plug, sourceFromDestination=True), plug)
        count = cmds.polyEvaluate(tube, vertex=True)
        for part in parts:  # as an older file lists them
            cmds.setAttr(f"{part}.inputComponents", 1, f"vtx[0:{count - 1}]", type="componentList")
        cmds.move(0, 0.25, 0, f"{tube}.vtx[3]", relative=True)  # and a vertex the tweak holds
        stood, added = self._points(tube), self._points(insert)

        self.assertEqual(SkinUtils.add_to_skin(tube, insert), cmds.ls(tube, long=True))

        points = self._points(tube)
        self.assertEqual(len(points), count + len(added))
        self.assertLess(self._worst(points[:count], stood), 1e-4)
        self.assertLess(self._worst(points[count:], added), 1e-3)
        cmds.setAttr(f"{joints[0]}.translateY", 12)
        lifted = self._points(tube)
        self.assertGreater(min((a - b).length() for a, b in zip(lifted[count:], points[count:])), 9)

    def test_combine_sweeps_only_the_cut_off_history(self):
        tube, joints, sc, insert = self._posed_rig()
        # The tube's polyCylinder still feeds the bind's original shape.
        maker = cmds.listConnections(
            f"{SkinUtils._skin_orig_shape(sc)}.inMesh", source=True
        )
        self.assertTrue(maker)
        bystander = cmds.polySphere(name="bystander")[1]
        key = cmds.setKeyframe(joints[0], attribute="rotateY", value=5)

        SkinUtils.add_to_skin(tube, insert)

        self.assertFalse(cmds.objExists(maker[0]))
        self.assertTrue(cmds.objExists(bystander))
        self.assertTrue(cmds.listConnections(f"{joints[0]}.rotateY", type="animCurve"))
        self.assertEqual(key, 1)
        self.assertEqual(SkinUtils.get_skin_cluster(tube), sc)

    def test_combine_keeps_what_the_source_parents(self):
        tube, _, _, insert = self._posed_rig()
        child = cmds.spaceLocator(name="insertChild")[0]
        cmds.parent(child, insert)
        SkinUtils.add_to_skin(tube, insert)
        self.assertTrue(cmds.objExists(child))
        self.assertFalse(cmds.listRelatives(insert, shapes=True))

    def test_rigid_insert_moves_as_a_solid(self):
        tube, joints, sc, insert = self._posed_rig()
        n = len(self._points(tube))
        SkinUtils.add_to_skin(tube, insert, rigid=True)
        placed = self._points(tube)[n:]
        start = self._spans(placed)
        cmds.setAttr(f"{joints[1]}.rotateZ", -20)
        moved = self._points(tube)[n:]
        self.assertGreater(moved[0].distanceTo(placed[0]), 1.0)  # it follows
        worst = max(abs(a - b) for a, b in zip(self._spans(moved), start))
        self.assertLess(worst, 1e-4)
        weights, influences = SkinUtils.get_weights(sc, vertices=[n, n + 1])
        k = len(influences)
        self.assertEqual(weights[:k], weights[k:])

    def test_combine_keeps_a_differing_material_per_face(self):
        from mayatk.mat_utils._mat_utils import MatUtils

        tube, _, _, insert = self._posed_rig()
        faces = cmds.polyEvaluate(tube, face=True)
        shader = cmds.shadingNode("lambert", asShader=True, name="insertMat")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader")
        cmds.sets(insert, edit=True, forceElement=sg)

        SkinUtils.add_to_skin(tube, insert)

        assignments = MatUtils.get_shading_assignments(tube)
        self.assertEqual(sorted(assignments[sg]), list(range(faces, faces + 6)))
        self.assertEqual(sorted(assignments["initialShadingGroup"]), list(range(faces)))

    def test_separate_shares_the_bind_pose(self):
        tube, joints, sc, insert = self._posed_rig(skinning_method="classic")
        pose = cmds.listConnections(f"{sc}.bindPose", source=True)
        insert_points = self._points(insert)

        result = SkinUtils.add_to_skin(tube, insert, combine=False)

        self.assertEqual(result, cmds.ls(insert, long=True))
        new_sc = SkinUtils.get_skin_cluster(insert)
        self.assertNotEqual(new_sc, sc)
        # The existing pose survives (cmds.skinCluster would replace it) and
        # is the new cluster's too; bindPreMatrix matches per influence.
        self.assertEqual(cmds.listConnections(f"{sc}.bindPose", source=True), pose)
        self.assertEqual(cmds.listConnections(f"{new_sc}.bindPose", source=True), pose)
        self.assertEqual(SkinUtils.get_influences(new_sc), SkinUtils.get_influences(sc))
        for i in range(len(joints)):
            self.assertEqual(
                cmds.getAttr(f"{new_sc}.bindPreMatrix[{i}]"),
                cmds.getAttr(f"{sc}.bindPreMatrix[{i}]"),
            )
        self.assertLess(self._worst(self._points(insert), insert_points), 1e-3)

    def test_undo_restores_both_meshes(self):
        tube, _, _, insert = self._posed_rig()
        n = len(self._points(tube))
        cmds.undoInfo(state=True, infinity=True)
        cmds.flushUndo()
        SkinUtils.add_to_skin(tube, insert)
        cmds.undo()
        self.assertTrue(cmds.objExists(insert))
        self.assertEqual(len(self._points(tube)), n)

    def test_invalid_input_raises(self):
        tube, _, _, insert = self._posed_rig()
        with self.assertRaises(ValueError):
            SkinUtils.add_to_skin(insert, tube)  # target not skinned
        with self.assertRaises(ValueError):
            SkinUtils.add_to_skin(tube, tube)
        cmds.select(clear=True)
        locator = cmds.spaceLocator()[0]
        with self.assertRaises(ValueError):
            SkinUtils.add_to_skin(tube, locator)


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
