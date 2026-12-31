# !/usr/bin/python
# coding=utf-8
"""``SkinUtils.get_deform_check`` / ``compare_deform``, on skins whose answer is known. What the check itself
says is pythontk's to prove (``pythontk/tests/test_deform_check.py``); this proves Maya hands it what holds
the mesh, and where. Blender's half: ``blendertk/tests/test_deform_check.py``."""

import maya.api.OpenMayaAnim as oma
import maya.cmds as cmds
import numpy as np
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.rig_utils._deform_check import _DeformCheckInternal
from mayatk.rig_utils.skinning import SkinUtils
from mayatk.testing.trial_host import MayaTrialHost
from mayatk.xform_utils._xform_utils import XformUtils


class DeformCheckCase(MayaTkTestCase):
    """A leg: a tube on a hip, a knee and a foot, 4 units apart, each vertex held by three."""

    def setUp(self):
        super().setUp()
        cmds.select(clear=True)
        self.joints = [cmds.joint(position=(0, 4 * i, 0), name=name) for i, name in enumerate(("hip", "knee", "foot"))]
        self.leg = self.tube("leg")
        self.skin = SkinUtils.bind(self.leg, self.joints, max_influences=3)

    @staticmethod
    def tube(name, around=16, along=24):
        node = cmds.polyCylinder(radius=1, height=12, sx=around, sy=along, sz=1, ch=False, name=name)[0]
        cmds.move(0, 6, 0, node)
        return node

    @staticmethod
    def bend(degrees=60):
        cmds.setAttr("knee.rotateX", degrees)

    def hold(self, vertex, name="hip"):
        """Gives a vertex to one joint."""
        cmds.skinPercent(self.skin, f"{self.leg}.vtx[{vertex}]", transformValue=[(name, 1)])

    @staticmethod
    def codes(report):
        return [issue.code.partition(".")[2] for issue in report.issues]


class TestWhatIsRead(DeformCheckCase):
    def reading(self, *objects):
        (reading,) = _DeformCheckInternal._deform_readings([objects or self.leg], None)
        return reading

    def test_what_each_joint_does_adds_up_to_what_is_drawn(self):
        """Bound where it does not stand now, under a joint scaled unevenly, the mesh moved off its bind."""
        group = cmds.group(self.leg, name="body")
        cmds.setAttr(f"{group}.scale", 1, 1.5, 2)
        cmds.setAttr("hip.scale", 1, 1.2, 0.8)
        cmds.setAttr("foot.rotateZ", 30)
        cmds.rotate(0, 20, 5, self.leg)
        cmds.move(3, 1, 0, self.leg, relative=True)
        self.bend()
        reading = self.reading()
        skin, drawn = reading.skin, reading.poses["as it stands"]
        added = [np.bincount(skin.vertices, skin.weights * skin.alone[:, k], len(drawn)) for k in range(3)]
        self.assertLess(np.abs(np.stack(added, axis=1) - drawn).max(), 1e-5)
        self.assertEqual((skin.influences, skin.parents), (["|hip", "|hip|knee", "|hip|knee|foot"], [-1, 0, 1]))

    def test_where_a_joint_turns_is_where_it_stands(self):
        self.bend()
        stands = [cmds.xform(joint, q=True, worldSpace=True, translation=True) for joint in self.joints]
        np.testing.assert_allclose(self.reading().skin.pivots, stands, atol=1e-9)

    def test_weights_stay_each_with_its_joint_once_one_is_removed(self):
        """Then the place of a joint among them and the slot it is wired to part ways."""
        cmds.skinCluster(self.skin, edit=True, removeInfluence="hip")
        skin = self.reading().skin
        self.assertEqual((skin.influences, skin.parents), (["|hip|knee", "|hip|knee|foot"], [-1, 0]))
        self.bend()
        skin = self.reading().skin
        added = [np.bincount(skin.vertices, skin.weights * skin.alone[:, k]) for k in range(3)]
        drawn = self.reading().poses["as it stands"]
        self.assertLess(np.abs(np.stack(added, axis=1) - drawn).max(), 1e-5)

    def test_how_it_is_blended(self):
        check = SkinUtils.get_deform_check(self.leg)
        for method in (0, 1):
            cmds.setAttr(f"{self.skin}.skinningMethod", method)
            self.assertEqual(self.reading().skin.dual, method)
        self.assertEqual(self.codes(SkinUtils.compare_deform(self.leg, check)), ["method"])
        cmds.setAttr(f"{self.skin}.skinningMethod", 2)  # both, by a map that is empty
        self.assertEqual(self.codes(SkinUtils.compare_deform(self.leg, check)), [])
        cmds.setAttr(f"{self.skin}.blendWeights[136]", 0.7)
        self.assertEqual(self.reading().skin.dual[[135, 136]].tolist(), [0, 0.7])
        self.assertEqual(SkinUtils.compare_deform(self.leg, check).blended, [136])
        cmds.delete(f"{self.leg}.f[384:399]")  # and since an edit
        self.assertAlmostEqual(self.reading().skin.dual.max(), 0.7, places=5)

    def test_a_skin_that_is_part_on(self):
        check = SkinUtils.get_deform_check(self.leg)
        cmds.setAttr(f"{self.skin}.envelope", 0.5)
        report = SkinUtils.compare_deform(self.leg, check)
        self.assertEqual((set(self.codes(report)), len(report.uneven)), ({"weights", "uneven"}, check.count))
        self.assertTrue(SkinUtils.compare_deform(self.leg, self.leg).ok)

    def test_weights_made_to_add_up_as_it_deforms(self):
        """Stored as they were painted: Maya deforms by each one's share of them all."""
        check = SkinUtils.get_deform_check(self.leg)
        cmds.setAttr(f"{self.skin}.normalizeWeights", 2)
        for vertex in range(0, check.count, 7):
            for index in cmds.getAttr(f"{self.skin}.weightList[{vertex}].weights", multiIndices=True):
                plug = f"{self.skin}.weightList[{vertex}].weights[{index}]"
                cmds.setAttr(plug, 2 * cmds.getAttr(plug))
        report = SkinUtils.compare_deform(self.leg, check)
        self.assertEqual(report.issues, [], report)
        cmds.setAttr(f"{self.skin}.normalizeWeights", 0)
        self.assertEqual(len(SkinUtils.compare_deform(self.leg, check).uneven), len(range(0, check.count, 7)))

    def test_several_in_any_order(self):
        """One moved since both were bound, so that a joint turns it about another place."""
        other = self.tube("other")
        SkinUtils.bind(other, self.joints, max_influences=3)
        cmds.move(5, 0, 0, cmds.group(other))
        for pair in ([self.leg, other], [other, self.leg]):
            report = SkinUtils.compare_deform(pair, [self.leg, other])
            self.assertEqual(report.issues, [], report)
        check = SkinUtils.get_deform_check([self.leg, other])
        self.hold(200)
        alone = SkinUtils.compare_deform([other, self.leg], check)
        self.assertEqual((alone.past, alone.turns[0].gained), ([check.count // 2 + 200], "hip"))

    def test_what_a_group_holds_and_several_are_read_as_one(self):
        ball = cmds.polySphere(ch=False)[0]
        cmds.move(9, 0, 0, ball)
        group = cmds.group(self.leg, ball)
        reading, vertices = self.reading(group), cmds.polyEvaluate(self.leg, vertex=True)
        self.assertEqual(len(reading.poses["as it stands"]), vertices + cmds.polyEvaluate(ball, vertex=True))
        self.assertLess(reading.skin.vertices.max(), vertices)

    def test_a_mesh_no_skin_holds(self):
        self.assertIsNone(self.reading(self.tube("bare")).skin)

    def test_what_holds_no_mesh(self):
        for pair in (("hip", self.leg), (self.leg, "hip"), ([], self.leg)):
            with self.subTest(pair), self.assertRaisesRegex(ValueError, "is a mesh"):
                SkinUtils.compare_deform(*pair)


class TestASkinEditedSince(DeformCheckCase):
    """An edit made once a mesh is bound: Maya keeps the skin as it was, below the edit in the history."""

    def freeze(self):
        cmds.rotate(0, 20, 5, self.leg)
        XformUtils.freeze_transforms([self.leg])

    def delete(self):
        """The lowest ring and the cap under it: 17 vertices."""
        cmds.delete(f"{self.leg}.f[0:15]", f"{self.leg}.f[384:399]")

    def poke(self):
        cmds.polyPoke(f"{self.leg}.f[100:116]")

    def replace(self):
        """As many vertices as there were, and not the same ones."""
        self.delete()
        self.poke()

    def smooth(self):
        cmds.polySmooth(self.leg, divisions=1)

    def read(self):
        (reading,) = _DeformCheckInternal._deform_readings([self.leg], None)
        return reading, reading.poses["as it stands"]

    def test_a_joint_turned_takes_each_vertex_where_the_reading_says(self):
        # A poke's vertex is the mean of a face's four corners, and by its place that of the two on its diagonal.
        edits = ((self.freeze, 0, 1e-5), (self.delete, -17, 1e-5), (self.poke, 17, 0.02), (self.replace, 0, 0.02))
        for edit, made, most in edits:
            self.setUp()
            with self.subTest(edit.__name__):
                count = cmds.polyEvaluate(self.leg, vertex=True)
                edit()
                reading, _ = self.read()
                self.assertEqual(cmds.polyEvaluate(self.leg, vertex=True) - count, made)
                skin, turn = reading.skin, np.radians(60)
                under = np.isin(skin.which, [skin.influences.index(name) for name in ("|hip|knee", "|hip|knee|foot")])
                about = np.array([[1, 0, 0], [0, np.cos(turn), -np.sin(turn)], [0, np.sin(turn), np.cos(turn)]])
                goes = np.where(under[:, None], (skin.alone - (0, 4, 0)) @ about.T + (0, 4, 0), skin.alone)
                self.bend()
                _, drawn = self.read()
                added = [np.bincount(skin.vertices, skin.weights * goes[:, k], len(drawn)) for k in range(3)]
                self.assertLess(np.abs(np.stack(added, axis=1) - drawn).max(), most)

    def test_it_is_the_same_skin(self):
        for edit in (self.delete, self.poke, self.replace, self.smooth):
            self.setUp()
            check = SkinUtils.get_deform_check(self.leg)
            with self.subTest(edit.__name__):
                edit()
                report = SkinUtils.compare_deform(self.leg, check)
                self.assertTrue(report.ok, report)
                self.assertEqual(report.judged, cmds.polyEvaluate(self.leg, vertex=True))

    def test_what_was_wrong_is_wrong_after_it(self):
        check = SkinUtils.get_deform_check(self.leg)
        self.hold(200)
        self.delete()
        self.assertEqual(self.codes(SkinUtils.compare_deform(self.leg, check)), ["weights"])


class TestWhatIsSaid(DeformCheckCase):
    def test_a_vertex_held_wrong_is_named_in_a_mesh_edited_in_place(self):
        check = SkinUtils.get_deform_check(self.leg)
        self.assertTrue(SkinUtils.compare_deform(self.leg, check).ok)
        self.hold(200)
        report = SkinUtils.compare_deform(self.leg, check)
        self.assertEqual((self.codes(report), report.past), (["weights"], [200]))
        self.assertEqual((report.turns[0].gained, report.turns[0].now), ("hip", 0))
        let = SkinUtils.compare_deform(self.leg, check, ptk.DeformLimits(most=1))
        self.assertEqual((let.ok, [i.code for i in let.allowed]), (True, ["deform.weights"]))

    def test_weights_copied_onto_other_faces(self):
        for along, faults in ((24, 0), (12, 0), (31, 0)):
            copy = self.tube("copy", along=along)
            SkinUtils.copy_weights(self.leg, copy)
            report = SkinUtils.compare_deform(copy, self.leg)
            self.assertEqual(
                (len(report.issues), report.judged), (faults, cmds.polyEvaluate(copy, vertex=True)), report
            )
            cmds.delete(copy)

    def test_a_joint_lost_and_a_skin_lost(self):
        copy = self.tube("copy")
        SkinUtils.bind(copy, self.joints[:2], max_influences=3)
        report = SkinUtils.compare_deform(copy, self.leg)
        self.assertEqual(self.codes(report)[-1], "lost")
        self.assertEqual(list(report.lost), ["foot"])
        cmds.delete(copy, constructionHistory=True)
        self.assertEqual(self.codes(SkinUtils.compare_deform(copy, self.leg)), ["unbound"])

    def test_parts_are_held_to_the_whole(self):
        copy = cmds.duplicate(self.leg)[0]
        SkinUtils.bind(copy, self.joints, max_influences=3)
        SkinUtils.copy_weights(self.leg, copy)
        half = self.tube("half")
        cmds.delete(f"{half}.f[0:191]")
        SkinUtils.copy_weights(self.leg, half)
        self.assertTrue(SkinUtils.compare_deform(half, self.leg).ok)
        self.assertTrue(SkinUtils.compare_deform([half, copy], self.leg).ok)


class TestThePoses(DeformCheckCase):
    def setUp(self):
        super().setUp()
        for frame, degrees in ((1, 0), (10, 90)):
            cmds.setKeyframe("knee", attribute="rotateX", time=frame, value=degrees)

    def add_shape(self):
        """A shape that comes in with the frames, before the skin."""
        target = cmds.duplicate(self.leg)[0]
        cmds.move(0, 0, 1, f"{target}.vtx[100]", relative=True)
        shape = cmds.blendShape(target, self.leg, frontOfChain=True)[0]
        cmds.delete(target)
        for frame, much in ((1, 0), (10, 1)):
            cmds.setKeyframe(f"{shape}.w[0]", time=frame, value=much)
        return shape

    def test_what_no_weight_shows_the_frames_do(self):
        shape = self.add_shape()
        check, still = (SkinUtils.get_deform_check(self.leg, poses) for poses in ([1, 5.5, 10], None))
        self.assertEqual(check.poses, ["frame 1", "frame 5.5", "frame 10"])
        self.assertTrue(SkinUtils.compare_deform(self.leg, check).ok)
        cmds.delete(shape)
        report = SkinUtils.compare_deform(self.leg, check)
        self.assertEqual((self.codes(report), report.stray.vertex, report.stray.pose), (["strayed"], 100, "frame 10"))
        self.assertTrue(SkinUtils.compare_deform(self.leg, still).ok)

    def test_other_frames_are_compared_in_order(self):
        check = SkinUtils.get_deform_check(self.leg, [1, 10])
        cmds.keyframe("knee", edit=True, relative=True, timeChange=100)
        self.assertEqual(self.codes(SkinUtils.compare_deform(self.leg, check)), ["strayed"])
        self.assertTrue(SkinUtils.compare_deform(self.leg, check, poses=[101, 110]).ok)

    def test_the_time_the_undo_queue_and_what_is_posed_by_hand_stay(self):
        cmds.undoInfo(state=True)
        cmds.currentTime(4)
        cmds.setAttr("foot.rotateZ", 33)
        self.bend(12)  # over its key
        last = cmds.undoInfo(q=True, undoName=True)
        SkinUtils.compare_deform(self.leg, self.leg)
        self.assertAlmostEqual(cmds.getAttr("knee.rotateX"), 12)
        SkinUtils.compare_deform(self.leg, self.leg, poses=[1, 10])
        self.assertEqual((cmds.currentTime(q=True), cmds.undoInfo(q=True, undoName=True)), (4, last))
        self.assertAlmostEqual(cmds.getAttr("foot.rotateZ"), 33)

    def test_to_read_it_is_no_change_of_the_scene(self):
        for changed in (False, True):
            for poses in (None, [1, 10]):
                with self.subTest(changed=changed, poses=poses):
                    cmds.file(modified=changed)
                    SkinUtils.compare_deform(self.leg, self.leg, poses=poses)
                    self.assertEqual(cmds.file(query=True, modified=True), changed)
        cmds.file(modified=False)
        SkinUtils.compare_deform(self.leg, self.leg, poses={"bent": self.bend})  # which the caller changed
        self.assertTrue(cmds.file(query=True, modified=True))

    def test_a_pose_of_the_callers_is_made_once_for_both(self):
        self.add_shape()
        cmds.cutKey("knee")
        copy, made = cmds.duplicate(self.leg)[0], []
        SkinUtils.bind(copy, self.joints, max_influences=3)
        SkinUtils.copy_weights(self.leg, copy)

        def shown():
            made.append(oma.MAnimControl.currentTime().value)
            self.bend()
            cmds.setAttr("blendShape1.envelope", 1)
            cmds.cutKey("blendShape1")
            cmds.setAttr("blendShape1.w[0]", 1)

        report = SkinUtils.compare_deform(copy, self.leg, poses={"shape on": shown})
        self.assertEqual((made, self.codes(report)), ([1], ["strayed"]))
        self.assertEqual((report.stray.pose, report.stray.vertex), ("shape on", 100))


class TestWhatATrialIsTold(DeformCheckCase):
    """``mayatk.Trial(..., keeps=["deform"])``."""

    def setUp(self):
        super().setUp()
        cmds.move(9, 0, 0, cmds.polyCube(name="bystander", ch=False)[0])
        self.said = MayaTrialHost.CHECKS["deform"]([self.leg])

    def test_what_keeps_it_says_nothing(self):
        cmds.rename(self.leg, "other")
        cmds.polyCube(name="added", ch=False)
        cmds.move(30, 0, 0, "added")
        self.assertEqual(self.said(), [])

    def test_a_weight_changed_and_the_limits_of_the_line(self):
        loose = MayaTrialHost.CHECKS["deform"]([self.leg], ptk.DeformLimits(stray=90))
        self.hold(200)
        (said,) = self.said()
        self.assertRegex(said.sentence, "^(knee|foot): 1 vertex, up to .*vertex 200: ")
        self.assertEqual(loose(), [])

    def test_a_skin_lost_and_a_mesh_gone(self):
        cmds.delete(self.leg, constructionHistory=True)
        self.assertEqual([i.sentence for i in self.said()], ["No skin holds its vertices; 3 influences held the original there."])
        cmds.delete(self.leg)
        self.assertEqual([i.sentence for i in self.said()], ["its mesh is gone"])

    def test_faces_that_are_another_objects_now(self):
        copy = cmds.duplicate(self.leg)[0]
        SkinUtils.bind(copy, self.joints, max_influences=3)
        SkinUtils.copy_weights(self.leg, copy)
        cmds.delete(self.leg)
        self.assertEqual(self.said(), [])

    def test_an_object_with_no_skin_has_nothing_to_keep(self):
        self.assertEqual(MayaTrialHost.CHECKS["deform"](["bystander"])(), [])
        self.assertEqual(MayaTrialHost.CHECKS["deform"]([])(), [])


if __name__ == "__main__":
    import unittest

    unittest.main()
