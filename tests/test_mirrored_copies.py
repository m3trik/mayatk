# !/usr/bin/python
# coding=utf-8
"""A mirrored copy is the mirror image of its source: its points, pivots, axes and channels, so it plays
as the image of it. ``EditUtils.mirror`` (Merge off) and ``EditUtils.mirror_instance``.
Added: 2026-12-26
"""

import unittest
from unittest import mock

import maya.api.OpenMaya as om
import maya.cmds as cmds
import numpy as np

from base_test import MayaTkTestCase
from mayatk.edit_utils._edit_utils import EditUtils

WORLD = np.diag([-1.0, 1.0, 1.0])  # the mirror across x = 0


class MirroredCopyCase(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        cmds.file(new=True, force=True)

    @staticmethod
    def rig(turn=(0, 0, 0)):
        """``(GRP, LOC, DOOR)``: a door hung on a locator at its hinge, x = 3, its group turned by *turn*."""
        door = cmds.polyCube(name="DOOR", w=2, h=3, d=0.2, ch=False)[0]
        cmds.move(4, 1, 0, door)
        loc = cmds.spaceLocator(name="LOC")[0]
        cmds.xform(loc, ws=True, t=(3, 1, 0))
        group = cmds.group(empty=True, name="GRP")
        cmds.xform(group, ws=True, t=(3, 1, 0))
        cmds.parent(loc, group)
        cmds.parent(door, "|GRP|LOC")
        cmds.xform("|GRP|LOC|DOOR", ws=True, piv=(3, 1, 0))
        cmds.xform(group, ro=turn)
        return ["|GRP", "|GRP|LOC", "|GRP|LOC|DOOR"]

    @staticmethod
    def points(mesh):
        return np.array(cmds.xform(f"{mesh}.vtx[*]", q=True, ws=True, t=True)).reshape(-1, 3)

    @staticmethod
    def pivots(node):
        return np.array([cmds.xform(node, q=True, ws=True, **{flag: True}) for flag in ("rp", "sp")])

    def assertImage(self, source, copy, image=WORLD, tol=1e-4, msg=None):
        """*copy*'s points are those of *source* across the plane, each its own."""
        np.testing.assert_allclose(self.points(copy), self.points(source) @ image, atol=tol, err_msg=msg or "")

    @staticmethod
    def made(before):
        return sorted(set(cmds.ls(type="transform", long=True)) - set(before))


class TestTheCopyIsTheImage(MirroredCopyCase):
    def test_the_pivot_is_mirrored_not_centered(self):
        """The hinge of a mirrored door went to the middle of the door."""
        door = cmds.polyCube(name="door", ch=False)[0]
        cmds.xform(door, t=(4, 1, 0), ro=(10, 20, 30))
        cmds.xform(door, ws=True, rp=(3, 1, 2))
        cmds.xform(door, ws=True, sp=(5, 0, 1))
        copy, _ = EditUtils.mirror(door, axis="x", pivot="world")
        self.assertImage(door, copy)
        np.testing.assert_allclose(self.pivots(copy), self.pivots(door) @ WORLD, atol=1e-4)

    def test_a_door_opens_as_the_image_of_its_source(self):
        """Its axes are mirrored with its pivot, so a turn plays mirrored wherever the rig stands."""
        for turn in ((0, 0, 0), (10, 25, 40)):
            for axis, image in (("x", WORLD), ("y", np.diag([1.0, -1, 1])), ("z", np.diag([1.0, 1, -1]))):
                for linked in (False, True):
                    with self.subTest(turn=turn, axis=axis, linked=linked):
                        cmds.file(new=True, force=True)
                        rig = self.rig(turn)
                        tool = EditUtils.mirror_instance if linked else EditUtils.mirror
                        copy = tool(rig, axis=axis, pivot="world")[0]
                        copy = cmds.ls(copy, long=True)[0]
                        cmds.setAttr("|GRP|LOC.rotate", 50, 20, -35)
                        signs = [1 if linked or a == axis else -1 for a in "xyz"]
                        cmds.setAttr(f"{copy}|LOC.rotate", *(v * s for v, s in zip((50, 20, -35), signs)))
                        self.assertImage(rig[2], f"{copy}|LOC|DOOR", image)

    def test_its_channels_are_mirrored(self):
        box = cmds.polyCube(name="box", ch=False)[0]
        cmds.xform(box, t=(3, 1, 2), ro=(10, 20, 30), s=(1, 2, 3))
        copy, _ = EditUtils.mirror(box, axis="x", pivot="world")
        for channel, want in (("translate", (-3, 1, 2)), ("rotate", (10, -20, -30)), ("scale", (1, 2, 3))):
            np.testing.assert_allclose(cmds.getAttr(f"{copy}.{channel}")[0], want, atol=1e-6, err_msg=channel)

    def test_about_its_own_axes_it_keeps_its_turn(self):
        box = cmds.polyCube(name="box", ch=False)[0]
        cmds.xform(box, t=(3, 1, 2), ro=(10, 20, 30), s=(1, 2, 3))
        copy, _ = EditUtils.mirror(box, axis="x", pivot="object")
        for channel in ("translate", "rotate", "scale"):
            np.testing.assert_allclose(
                cmds.getAttr(f"{copy}.{channel}")[0], cmds.getAttr(f"{box}.{channel}")[0], atol=1e-5
            )

    def test_a_frozen_object_gives_a_frozen_copy(self):
        for pivot in ("object", "world", "xmax"):
            with self.subTest(pivot=pivot):
                cmds.file(new=True, force=True)
                box = cmds.polyCube(name="box", ch=False)[0]
                cmds.move(5, 1, 0, box)
                cmds.makeIdentity(box, apply=True, t=1, r=1, s=1)
                cmds.xform(box, ws=True, piv=(6, 1, 0))
                copy, _ = EditUtils.mirror(box, axis="x", pivot=pivot)
                np.testing.assert_allclose(cmds.xform(copy, q=True, m=True), np.eye(4).ravel(), atol=1e-6)
                across = {"object": 6, "world": 0, "xmax": 5.5}[pivot]
                self.assertAlmostEqual(cmds.xform(copy, q=True, ws=True, rp=True)[0], 2 * across - 6, places=4)

    def test_awkward_transforms(self):
        """A sheared parent, a joint, an offset parent matrix, an own rotate order and axis, a negative scale."""

        def sheared(box):
            group = cmds.group(empty=True, name="over")
            cmds.xform(group, t=(1, 2, 0), ro=(0, 30, 10), s=(2, 1, 1))
            return cmds.parent(box, group, relative=True)[0]

        def on_a_joint(box):
            joint = cmds.createNode("joint", name="arm")
            cmds.setAttr(f"{joint}.jointOrient", 10, 20, 30)
            cmds.setAttr(f"{joint}.translate", 1, 2, 3)
            return cmds.parent(box, joint, relative=True)[0]

        def offset(box):
            matrix = om.MEulerRotation(0.3, 0.2, 0.1).asMatrix()
            cmds.setAttr(f"{box}.offsetParentMatrix", *matrix, type="matrix")
            return box

        def ordered(box):
            cmds.setAttr(f"{box}.rotateOrder", 4)
            cmds.setAttr(f"{box}.rotateAxis", 5, 15, 25)
            cmds.setAttr(f"{box}.scaleY", -2)
            cmds.setAttr(f"{box}.shear", 0.1, 0.2, 0.3)
            return box

        for place in (sheared, on_a_joint, offset, ordered):
            for pivot in ("world", "object", (1, 0, 0)):
                for linked in (False, True):
                    with self.subTest(place.__name__, pivot=pivot, linked=linked):
                        cmds.file(new=True, force=True)
                        box = cmds.polyCube(name="box", ch=False)[0]
                        cmds.xform(box, t=(3, 1, 2), ro=(10, 20, 30))
                        box = cmds.ls(place(box), long=True)[0]
                        cmds.xform(box, ws=True, rp=(1, 2, 3))
                        given = box if place is not on_a_joint else ["|arm", "|arm|box"]
                        top = box if place is not on_a_joint else "|arm"
                        plane = EditUtils._mirror_frame(top, pivot, None)
                        across = np.array(EditUtils._mirror_reflection(0, *plane)).reshape(4, 4)
                        tool = EditUtils.mirror_instance if linked else EditUtils.mirror
                        copy = cmds.ls(tool(given, axis="x", pivot=pivot)[0], long=True)[0]
                        copy = copy if place is not on_a_joint else f"{copy}|box"
                        for read in (self.points, self.pivots):
                            want = read(box) @ across[:3, :3] + across[3, :3]
                            np.testing.assert_allclose(read(copy), want, atol=1e-3)

    def test_locked_channels_are_mirrored_and_stay_locked(self):
        _, loc, _ = self.rig()
        cmds.setAttr(f"{loc}.translate", 1, 0, 0)
        for channel in ("tx", "ry", "rotatePivot"):
            cmds.setAttr(f"{loc}.{channel}", lock=True)
        copy, _ = EditUtils.mirror(loc, axis="x", pivot="world")
        self.assertAlmostEqual(cmds.xform(copy, q=True, ws=True, rp=True)[0], -4, places=4)
        for channel in ("tx", "ry", "rotatePivot"):
            self.assertTrue(cmds.getAttr(f"{copy}.{channel}", lock=True), channel)

    def test_limits_are_mirrored(self):
        """A door that opens from 0 to 90 has a mirrored one that opens from -90 to 0."""
        _, loc, _ = self.rig()
        cmds.transformLimits(loc, ry=(0, 90), ery=(True, True), tx=(-1, 5), etx=(False, True))
        copy, _ = EditUtils.mirror(loc, axis="x", pivot=(1, 0, 0))
        self.assertEqual(cmds.transformLimits(copy, q=True, ry=True), [-90, 0])
        self.assertEqual(cmds.transformLimits(copy, q=True, ery=True), [True, True])
        self.assertEqual(cmds.transformLimits(copy, q=True, etx=True), [True, False])
        now, was = (cmds.getAttr(f"{n}.tx") for n in (copy, loc))
        self.assertAlmostEqual(now - cmds.transformLimits(copy, q=True, tx=True)[0], 5 - was)

    def test_in_a_scene_of_meters(self):
        cmds.currentUnit(linear="m")
        try:
            box = cmds.polyCube(name="box", ch=False)[0]
            cmds.move(3, 1, 0, box)
            cmds.xform(box, ws=True, piv=(2, 1, 0))
            copy, _ = EditUtils.mirror(box, axis="x", pivot=(1, 0, 0))
            self.assertAlmostEqual(cmds.xform(copy, q=True, ws=True, rp=True)[0], 0, places=4)
            self.assertAlmostEqual(cmds.getAttr(f"{copy}.tx"), -1, places=4)
        finally:
            cmds.currentUnit(linear="cm")

    def test_the_pivot_is_centered_where_asked(self):
        door = cmds.polyCube(name="door", ch=False)[0]
        cmds.move(4, 0, 0, door)
        cmds.xform(door, ws=True, piv=(3, 0, 0))
        copy, _ = EditUtils.mirror(door, axis="x", pivot="world", center_pivot=True)
        self.assertAlmostEqual(cmds.xform(copy, q=True, ws=True, rp=True)[0], -4, places=4)


class TestWhatIsMirrored(MirroredCopyCase):
    def test_only_what_is_selected(self):
        """A group alone, a locator alone or a door alone: nothing under it, nothing over it."""
        rig = self.rig()
        for tool in (EditUtils.mirror, EditUtils.mirror_instance):
            for node in rig:
                with self.subTest(tool=tool.__name__, node=node):
                    before = cmds.ls(type="transform", long=True)
                    copy = cmds.ls(tool(node, axis="x", pivot="world")[0], long=True)
                    self.assertEqual(self.made(before), copy)
                    self.assertEqual(
                        [cmds.nodeType(s) for s in cmds.listRelatives(copy, shapes=True) or []],
                        [cmds.nodeType(s) for s in cmds.listRelatives(node, shapes=True) or []],
                    )

    def test_mirror_children_takes_all_that_is_under_it(self):
        for tool in (EditUtils.mirror, EditUtils.mirror_instance):
            with self.subTest(tool=tool.__name__):
                cmds.file(new=True, force=True)
                rig = self.rig()
                copy = cmds.ls(tool(rig[0], axis="x", pivot="world", children=True)[0], long=True)[0]
                under = cmds.listRelatives(copy, ad=True, type="transform", fullPath=True)
                self.assertEqual(sorted(p[len(copy) :] for p in under), ["|LOC", "|LOC|DOOR"])
                self.assertEqual(cmds.nodeType(cmds.listRelatives(f"{copy}|LOC", shapes=True, f=True)[0]), "locator")
                self.assertImage(rig[2], f"{copy}|LOC|DOOR")

    def test_a_part_left_unselected_is_passed_over(self):
        """The copy of a part goes under the copy of the nearest selected object over it."""
        group, _, door = self.rig((10, 25, 40))
        cmds.setAttr("|GRP|LOC.rotate", 5, 6, 7)
        copy = cmds.ls(EditUtils.mirror([door, group], axis="x", pivot="world")[0], long=True)[0]
        self.assertEqual(copy, "|GRP1|DOOR")
        self.assertImage(door, copy)

    def test_a_selected_tree_has_one_plane(self):
        """Each part went across its own pivot, so the parts came apart."""
        rig = self.rig()
        cmds.xform(rig[0], ws=True, rp=(1, 0, 0))
        copy = cmds.ls(EditUtils.mirror(rig, axis="x", pivot="object")[0], long=True)[0]
        np.testing.assert_allclose(
            np.sort(self.points(f"{copy}|LOC|DOOR")[:, 0]), np.sort(2 - self.points(rig[2])[:, 0]), atol=1e-4
        )

    def test_helpers_alone(self):
        def control():
            curve = cmds.curve(name="helper", degree=1, point=[(0, 0, 0), (1, 0, 0), (1, 2, 0)])
            cmds.xform(curve, t=(3, 0, 0), ro=(0, 0, 30))
            return curve

        def joint():
            cmds.select(clear=True)
            made = cmds.joint(name="helper", position=(3, 1, 0), orientation=(10, 20, 30))
            cmds.setAttr(f"{made}.rotate", 5, 6, 7)
            return made

        def locator():
            made = cmds.spaceLocator(name="helper")[0]
            cmds.setAttr(f"{made}.localPosition", 3, 1, 0)
            return made

        for make in (control, joint, locator):
            with self.subTest(make.__name__):
                cmds.file(new=True, force=True)
                source = make()
                copy, kept = EditUtils.mirror(source, axis="x", pivot="world")
                self.assertEqual(kept, f"|{source}")
                if make is control:
                    read = lambda n: np.array([cmds.pointPosition(f"{n}.cv[{i}]", world=True) for i in range(3)])
                elif make is locator:
                    read = lambda n: np.array(cmds.getAttr(f"{n}Shape.worldPosition[0]"))
                    copy = "helper1"
                    copy = cmds.rename(copy, "image")
                else:
                    read = lambda n: np.array(cmds.xform(n, q=True, ws=True, m=True)).reshape(4, 4)[:3, :3]
                    np.testing.assert_allclose(read(copy), WORLD @ read(source) @ WORLD, atol=1e-5)
                    read = self.pivots
                np.testing.assert_allclose(read(copy), read(source) @ WORLD, atol=1e-4)

    def test_what_cannot_be_mirrored_is_named_and_the_rest_done(self):
        rig = self.rig()
        aim = cmds.spaceLocator(name="AIM")[0]
        cmds.pointConstraint(aim, rig[1], maintainOffset=True)
        camera = cmds.parent(cmds.camera(name="cam")[0], rig[0])[0]
        with mock.patch.object(cmds, "warning") as said:
            copy = cmds.ls(EditUtils.mirror(rig[0], axis="x", pivot="world", children=True)[0], long=True)[0]
        said = " ".join(str(call) for call in said.call_args_list)
        self.assertIn(cmds.ls(camera)[0], said)
        self.assertIn("LOC_pointConstraint1", said)
        under = cmds.listRelatives(copy, ad=True, type="transform", fullPath=True)
        self.assertEqual(sorted(p[len(copy) :] for p in under), ["|LOC", "|LOC|DOOR"])

    def test_a_skinned_mesh_is_mirrored_as_posed_and_its_skin_named(self):
        arm = cmds.polyCube(height=4, subdivisionsY=4, name="ARM")[0]
        cmds.move(5, 0, 0, arm)
        cmds.select(clear=True)
        joints = [cmds.joint(position=(5, y, 0), name=f"J{y + 2}") for y in (-2, 0)]
        skin = cmds.skinCluster(*joints, arm, toSelectedBones=True)[0]
        cmds.setAttr(f"{joints[1]}.rotateZ", 40)

        def points(node):
            count = range(cmds.polyEvaluate(node, vertex=True))
            return np.array([cmds.pointPosition(f"{node}.vtx[{i}]", world=True) for i in count])

        for mirror, named in ((EditUtils.mirror, True), (EditUtils.mirror_instance, False)):
            with mock.patch.object(cmds, "warning") as said:
                copy = mirror(arm, axis="x", pivot="world")
            copy = copy[0] if isinstance(copy, (list, tuple)) else copy
            self.assertEqual(skin in " ".join(map(str, said.call_args_list)), named)  # an instance shares it
            np.testing.assert_allclose(points(copy), points(arm) * [-1, 1, 1], atol=1e-3)

    def test_the_source_replaced_with_the_whole_tree(self):
        """What was not selected stands where it did, under the copy that took the place."""
        rig = self.rig()
        kid = cmds.parent(cmds.spaceLocator(name="kid")[0], rig[1])[0]
        was = cmds.xform(kid, q=True, ws=True, t=True)
        made = EditUtils.mirror(rig, axis="x", pivot="world", delete_original=True)
        self.assertEqual(cmds.ls(made, long=True), rig)
        self.assertEqual(cmds.listRelatives("kid", parent=True, fullPath=True), ["|GRP|LOC"])
        np.testing.assert_allclose(cmds.xform("kid", q=True, ws=True, t=True), was, atol=1e-5)
        self.assertLess(cmds.exactWorldBoundingBox("|GRP|LOC|DOOR")[3], 0)

    def test_it_is_one_undo_step(self):
        rig = self.rig((10, 20, 30))
        cmds.setKeyframe(rig[1], attribute="rotateY", time=1, value=0)
        nodes = set(cmds.ls(long=True))
        for tool in (EditUtils.mirror, EditUtils.mirror_instance):
            with self.subTest(tool=tool.__name__):
                cmds.undoInfo(state=True)
                tool(rig, axis="x", pivot="world", keys=True)
                cmds.undo()
                self.assertEqual(set(cmds.ls(long=True)), nodes)


class TestMirroredKeys(MirroredCopyCase):
    CHANNELS = {"rotateY": 1, "rotateZ": 0.5, "translateX": 0.02, "scaleY": 0.01, "visibility": 1}

    def keyed(self, node):
        for time, value in ((1, 20), (8, 70), (20, -30)):
            for channel, share in self.CHANNELS.items():
                cmds.setKeyframe(node, attribute=channel, time=time, value=value * share or 1)
        cmds.keyTangent(node, attribute="rotateY", time=(8, 8), inAngle=40, outAngle=40)
        cmds.currentTime(5)

    def assertPlays(self, source, copy, times=range(1, 21), image=None):
        image = np.vstack([np.hstack([WORLD, np.zeros((3, 1))]), [0, 0, 0, 1]]) if image is None else image
        for time in times:
            cmds.currentTime(time)
            want = self.points(source) @ image[:3, :3] + image[3, :3]
            np.testing.assert_allclose(self.points(copy), want, atol=1e-3, err_msg=f"frame {time}")

    def test_the_copy_plays_mirrored_between_the_keys_too(self):
        for linked in (False, True):
            for turn in ((0, 0, 0), (10, 25, 40)):
                with self.subTest(linked=linked, turn=turn):
                    cmds.file(new=True, force=True)
                    rig = self.rig(turn)
                    self.keyed(rig[1])
                    tool = EditUtils.mirror_instance if linked else EditUtils.mirror
                    copy = cmds.ls(tool(rig, axis="x", pivot="world", keys=True)[0], long=True)[0]
                    self.assertPlays(rig[2], f"{copy}|LOC|DOOR")

    def test_a_keyed_object_alone(self):
        for linked in (False, True):
            with self.subTest(linked=linked):
                cmds.file(new=True, force=True)
                box = cmds.polyCube(name="box", ch=False)[0]
                cmds.xform(box, ws=True, piv=(1, 0, 0))
                self.keyed(box)
                tool = EditUtils.mirror_instance if linked else EditUtils.mirror
                copy = tool(box, axis="x", pivot=(4, 0, 0), keys=True)[0]
                image = np.diag([-1.0, 1, 1, 1])
                image[3, 0] = 8
                self.assertPlays(box, copy, image=image)

    def test_beneath_a_turned_parent_each_key_is_the_image(self):
        """The plane is square to no channel there: every key is solved again, what is between them eased.
        (An ``offsetParentMatrix`` would hold the plane at every frame, and Maya's FBX export drops it.)"""
        rig = self.rig((10, 25, 40))
        self.keyed(rig[1])
        cmds.currentTime(8)
        copy, _ = EditUtils.mirror(rig[1], axis="x", pivot="world", keys=True)
        door, _ = EditUtils.mirror(rig[2], axis="x", pivot="world")
        door = cmds.parent(door, copy)[0]
        self.assertImage(rig[2], door, msg="before the time changes")
        door = cmds.ls(door, long=True)[0]
        self.assertPlays(rig[2], door, times=(1, 8, 20))

    def test_no_keys_unless_asked(self):
        rig = self.rig()
        self.keyed(rig[1])
        copy, _ = EditUtils.mirror(rig[1], axis="x", pivot="world")
        self.assertFalse(cmds.keyframe(copy, q=True))

    def test_the_source_keeps_its_own_keys(self):
        rig = self.rig()
        self.keyed(rig[1])
        before = cmds.keyframe(rig[1], q=True, valueChange=True, timeChange=True)
        copy, _ = EditUtils.mirror(rig[1], axis="x", pivot="world", keys=True)
        cmds.cutKey(copy, clear=True)
        self.assertEqual(cmds.keyframe(rig[1], q=True, valueChange=True, timeChange=True), before)

    def test_a_channel_played_by_something_else_is_named(self):
        rig = self.rig()
        cmds.setDrivenKeyframe(f"{rig[1]}.rotateY", currentDriver="persp.translateX", driverValue=0, value=0)
        cmds.setDrivenKeyframe(f"{rig[1]}.rotateY", currentDriver="persp.translateX", driverValue=9, value=9)
        with mock.patch.object(cmds, "warning") as said:
            EditUtils.mirror(rig[1], axis="x", pivot="world", keys=True)
        self.assertIn("LOC.rotateY", str(said.call_args_list))


if __name__ == "__main__":
    unittest.main()
