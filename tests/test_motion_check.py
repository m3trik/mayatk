# !/usr/bin/python
# coding=utf-8
"""``AnimUtils.get_motion_check`` and ``compare_motion`` over real scenes: a scene left alone is ok however
its objects are driven, and each change to one is told with the curve and the key. The check itself is
pythontk's (``tests/test_motion_check.py`` there).
"""

import math

import maya.api.OpenMaya as om
import maya.api.OpenMayaAnim as oma
import maya.cmds as cmds
import numpy as np
import pythontk as ptk

import mayatk as mtk
from base_test import MayaTkTestCase

EVERY = ptk.MotionLimits(curve=1e-6, keys=1e-6, added=0)


class MotionCheckCase(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        cmds.playbackOptions(minTime=1, maxTime=24, animationStartTime=1, animationEndTime=24)

    @staticmethod
    def key(node, **channels):
        for channel, rows in channels.items():
            for frame, value in rows:
                cmds.setKeyframe(node, attribute=channel, time=frame, value=value)
        return node

    def cube(self, name, **channels):
        return self.key(cmds.polyCube(name=name, constructionHistory=False)[0], **channels)

    @staticmethod
    def chain(name):
        cmds.select(clear=True)
        return [cmds.joint(position=at, name=f"{name}{i}") for i, at in enumerate(((0, 10, 0), (0, 5, 1), (0, 0, 0)))]

    def rig(self):
        """A leg on an IK goal, which a switch takes off it, over to an FK leg, from frame 12 to 18."""
        ik, fk, bind = (self.chain(name) for name in ("ik", "fk", "bind"))
        handle = cmds.ikHandle(startJoint=ik[0], endEffector=ik[2], solver="ikRPsolver", name="handle")[0]
        goal = cmds.spaceLocator(name="goal")[0]
        cmds.parent(handle, goal)
        switch = cmds.spaceLocator(name="ctrl")[0]
        cmds.addAttr(switch, longName="ikfk", keyable=True)
        turned = cmds.createNode("reverse")
        cmds.connectAttr(f"{switch}.ikfk", f"{turned}.inputX")
        for one, other, bone in zip(ik, fk, bind):
            hold = cmds.parentConstraint(one, other, bone)[0]
            weights = cmds.parentConstraint(hold, query=True, weightAliasList=True)
            cmds.connectAttr(f"{switch}.ikfk", f"{hold}.{weights[0]}")
            cmds.connectAttr(f"{turned}.outputX", f"{hold}.{weights[1]}")
        self.key(goal, tx=((1, 0), (12, 3), (24, -1)), tz=((1, 0), (12, 2), (24, 4)))
        self.key(fk[0], rx=((1, 0), (12, 50), (24, 10)))
        self.key(switch, ikfk=((1, 1), (12, 1), (18, 0)))
        return goal, switch, bind

    @staticmethod
    def check(*objects, **asked):
        return mtk.AnimUtils.get_motion_check(objects, **asked)

    @staticmethod
    def compare(check, limits=EVERY, objects=None, **given):
        return mtk.AnimUtils.compare_motion(objects, check, limits, **given)

    def codes(self, *args, **given):
        return [(i.code.partition(".")[2], i.location) for i in self.compare(*args, **given).issues]


class TestLeftAlone(MotionCheckCase):
    """Nothing done to it, every scene is the one it was, and stands as it stood."""

    def _alone(self, *objects, **asked):
        cmds.currentTime(7)
        cmds.flushUndo()
        check = self.check(*objects, **asked)
        report = self.compare(check)
        self.assertTrue(report.ok, report)
        self.assertLess(report.stray, 1e-9)
        self.assertEqual((cmds.currentTime(query=True), cmds.undoInfo(query=True, undoName=True)), (7, ""))
        self.assertEqual(len(check.frames), 24)
        return {track.name: track for track in check.tracks}

    def test_a_rig_that_switches(self):
        goal, switch, bind = self.rig()
        tracks = self._alone(goal, switch, bind[0], attributes="ikfk")
        self.assertEqual(sorted(tracks), ["|bind0", "|bind0|bind1", "|bind0|bind1|bind2", "|ctrl", "|goal"])
        # Each goes with the IK leg, then with the FK leg.
        for frame, leg in ((5, "ik"), (24, "fk")):
            cmds.currentTime(frame)
            at = om.MGlobal.getSelectionListByName(f"{leg}2").getDagPath(0).inclusiveMatrix()
            np.testing.assert_allclose(tracks["|bind0|bind1|bind2"].matrices[frame - 1].T.ravel(), list(at), atol=1e-9)

    def test_what_asks_the_time_itself(self):
        """An expression that asks the current time plays another where a frame is only asked about."""
        box = self.cube("box")
        cmds.expression(string=f"{box}.tz = `currentTime -q` * 0.1 + frame * 0;")
        track = self._alone(box)["|box"]
        np.testing.assert_allclose(track.matrices[:, 2, 3], 0.1 * np.arange(1, 25), atol=1e-9)

    def test_a_layer_a_skin_and_a_chain_that_is_scaled(self):
        joints = self.chain("j")
        self.key(joints[0], sx=((1, 1), (24, 2)))
        self.key(joints[1], rz=((1, 0), (24, 70)))
        tube = cmds.polyCylinder(height=10, constructionHistory=False, name="tube")[0]
        cmds.move(0, 5, 0, tube)
        cmds.skinCluster(joints, tube)
        box = self.cube("box", tx=((1, 0), (24, 4)))
        cmds.select(box)
        layer = cmds.animLayer("sway", addSelectedObjects=True)
        for frame, value in ((1, 0), (24, 9)):
            cmds.setKeyframe(box, attribute="tx", time=frame, value=value, animLayer=layer)
        tracks = self._alone(joints[0], tube, box)
        self.assertAlmostEqual(tracks["|box"].matrices[-1, 0, 3], 9)
        self.assertEqual(len([name for name in tracks["|box"].curves if name.startswith("translateX (")]), 2)

    def test_the_scene_is_left_at_its_time_as_its_keys_play_it(self):
        """A channel keyed at another time shows an older value until the time is set, and a tool that
        reads it next would work from that: the reading must not bring it back, on a locked channel
        too, nor where a reader fails halfway."""
        cmds.currentTime(7)
        box = self.cube("box", tx=((1, 2), (12, 4), (24, 6)), ry=((1, 0), (24, 90)))
        cmds.setAttr(f"{box}.ry", lock=True)
        cmds.flushUndo()

        def fails(node):
            if cmds.currentTime(query=True) == 12:
                raise RuntimeError("no more")
            return 0

        def left():
            self.assertEqual((cmds.currentTime(query=True), cmds.undoInfo(query=True, undoName=True)), (7, ""))
            for channel in ("tx", "ry"):
                curve = cmds.listConnections(f"{box}.{channel}", type="animCurve")
                (played,) = cmds.keyframe(curve, query=True, eval=True, time=(7, 7))
                self.assertAlmostEqual(cmds.getAttr(f"{box}.{channel}"), played, msg=channel)

        self.check(box)
        left()
        with self.assertRaisesRegex(RuntimeError, "no more"):
            self.check(box, readers={"fails": fails})
        left()

    def test_what_each_channel_plays_or_holds(self):
        """A curve of its own, the number a channel without one holds, and none where no key drives it."""
        cmds.currentUnit(linear="m")
        box, goal = self.cube("box", tx=((1, 0), (24, 4))), cmds.spaceLocator(name="goal")[0]
        cmds.addAttr(box, longName="mode", attributeType="enum", enumName="a:b:c", keyable=True, defaultValue=2)
        cmds.setAttr(f"{box}.ty", 3)
        cmds.setAttr(f"{box}.rx", 30)
        cmds.orientConstraint(goal, self.cube("held"), maintainOffset=True)
        cmds.connectAttr(f"{goal}.translate", "held.translate")
        curves = {t.name: t.curves for t in self.check(box, "held", frames=(1,)).tracks}
        self.assertIsInstance(curves["|box"]["translateX"], ptk.KeyCurve)
        numbers = {name: round(held, 6) for name, held in curves["|box"].items() if isinstance(held, float)}
        still = dict(translateZ=0, rotateY=0, rotateZ=0, scaleX=1, scaleY=1, scaleZ=1, visibility=1)
        self.assertEqual(numbers, {**still, "translateY": 3, "rotateX": 30, "mode": 2, "shape.visibility": 1})
        self.assertTrue(math.isnan(curves["|held"]["rotateX"]))
        self.assertTrue(math.isnan(curves["|held"]["translateX"]))
        self.assertEqual(curves["|held"]["scaleX"], 1)

    def test_a_curve_behind_a_blend_is_listed_where_it_plays(self):
        """A layer turns three channels in one node, a constraint blends six, a character set holds all."""
        spin = dict(rx=((1, 0), (24, 9)), ry=((1, 0), (24, 5)))
        box, hung, cast = self.cube("box", **spin), self.cube("hung", tx=((1, 0), (24, 9)), **spin), self.cube("cast", **spin)
        cmds.select(box)
        layer = cmds.animLayer("sway", addSelectedObjects=True)
        cmds.setKeyframe(box, attribute="rx", time=1, value=3, animLayer=layer)
        cmds.parentConstraint(cmds.spaceLocator(name="goal")[0], hung, maintainOffset=True)
        cmds.character(cast, name="hero")
        tracks = {t.name: t for t in self.check(box, hung, cast, frames=(1,)).tracks}

        def listed(name):
            curves = [key for key, held in tracks[name].curves.items() if isinstance(held, ptk.KeyCurve)]
            return sorted(key.partition(" (")[0] for key in curves if key.startswith(("rotate", "translate")))

        self.assertEqual(listed("|box"), ["rotateX", "rotateX", "rotateY"])
        self.assertEqual(listed("|hung"), ["rotateX", "rotateY", "translateX"])
        self.assertEqual(listed("|cast"), ["rotateX", "rotateY"])

    def test_two_objects_of_one_name(self):
        """Keyed, behind a layer, constrained and instanced: each is asked about by more than its name."""
        for top in ("one", "other"):
            cmds.group(empty=True, name=top)
            cmds.parent(self.cube("box", tx=((1, 0), (24, 4)), v=((1, 1), (9, 0))), top)
            cmds.parent(self.cube("hung", ry=((1, 0), (24, 4))), top)
            cmds.parentConstraint(f"|{top}|box", f"|{top}|hung", maintainOffset=True)
        cmds.select("|one|box")
        layer = cmds.animLayer("sway", addSelectedObjects=True)
        cmds.setKeyframe("|one|box", attribute="tx", time=1, value=3, animLayer=layer)
        cmds.instance("|other", name="third")
        tracks = self._alone("one", "other", "third", attributes="translate", readers={"at": lambda node: cmds.getAttr(f"{node}.ty")})
        self.assertEqual(len([name for name in tracks if name.endswith("|box")]), 3)
        self.assertEqual(self.codes(self.check("|other|box"), objects="|other|box"), [])

    def test_lengths_are_centimeters_and_a_box_its_own(self):
        cmds.currentUnit(linear="m")
        box = self.key(cmds.polyCube(width=2, height=1, depth=1)[0], tx=((1, 3), (24, 4)))
        track = self._alone(box)[f"|{box}"]
        self.assertAlmostEqual(track.matrices[0, 0, 3], 300)
        self.assertAlmostEqual(track.points.max(), 100)


class TestChanged(MotionCheckCase):
    def test_a_tangent_is_told_by_what_it_moves_and_named(self):
        goal, switch, bind = self.rig()
        check = self.check(goal, switch, bind[0], attributes="ikfk")
        cmds.keyTangent(goal, attribute="tz", edit=True, lock=False)
        cmds.keyTangent(goal, attribute="tz", edit=True, time=(12, 12), outAngle=40)
        report = self.compare(check, ptk.MotionLimits())
        told = {i.location: i.message for i in report.issues}
        self.assertIn("the out tangent of key 12.", told["goal"])
        self.assertIn("Its translateZ is", told["goal"])
        self.assertIn("bind1", told)
        self.assertGreaterEqual(min(s.first for s in report.strays if s.frames), 13)
        cmds.keyframe(switch, attribute="ikfk", edit=True, time=(18, 18), relative=True, timeChange=1)
        (issue,) = [i for i in self.compare(check, ptk.MotionLimits()).issues if i.location == "ctrl.ikfk"]
        self.assertIn("key 18 is at 19.", issue.message)

    def test_a_tool_that_keys_every_frame_is_right_at_them_and_its_curves_are_not(self):
        box = self.cube("box", tx=((1, 0), (12, 30), (24, 0)))
        check = self.check(box)
        cmds.bakeResults(box, time=(1, 24), simulation=True)
        cmds.keyTangent(box, inTangentType="linear", outTangentType="linear")
        self.assertEqual(self.codes(check, ptk.MotionLimits()), [])
        (gap,) = [c.gap for c in self.compare(check, ptk.MotionLimits(curve=0.0)).curves if c.channel == "translateX"]
        self.assertTrue(0.01 < gap.distance < 0.5, gap)
        self.assertEqual({code for code, _where in self.codes(check)}, {"curve", "keys"})

    def test_a_channel_that_lost_its_curve_is_the_number_it_holds(self):
        """In degrees, as the graph editor shows a turn."""
        box = self.cube("box", rx=((1, 0), (24, 45)))
        check = self.check(box)
        cmds.cutKey(box, attribute="rx")
        cmds.setAttr(f"{box}.rx", 0)
        report = self.compare(check, ptk.MotionLimits(stray=None, curve=0.1))
        self.assertEqual([i.location for i in report.issues], ["box.rotateX"])
        self.assertAlmostEqual(report.curves[0].gap.distance, 45)

    def test_a_channel_keyed_since_is_held_to_what_it_held(self):
        box = self.cube("box")
        cmds.setAttr(f"{box}.ty", 3)
        check = self.check(box)
        self.key(box, ry=((1, 0), (24, 0), (40, 90)), ty=((1, 3), (24, 3)))
        report = self.compare(check, ptk.MotionLimits(curve=0.1))
        self.assertEqual([(i.code, i.location) for i in report.issues], [("motion.curve", "box.rotateY")])
        self.assertAlmostEqual(report.curves[0].gap.distance, 90)

    def test_a_shapes_own_channels(self):
        """Its visibility is another than its transform's, whichever of them is keyed or hidden."""
        self.cube("box")
        for node, rows in (("box", ((1, 1), (12, 0))), ("boxShape", ((1, 1), (20, 1)))):
            for frame, value in rows:
                cmds.setKeyframe(node, attribute="visibility", time=frame, value=value, shape=False)
        check = self.check("box", attributes="visibility")
        self.assertEqual(self.codes(check), [])
        curves = check.tracks[0].curves
        self.assertEqual([len(curves[name].keys) for name in ("visibility", "shape.visibility")], [2, 2])
        self.assertEqual(curves["visibility"].evaluate(15), 0)
        cmds.cutKey("boxShape", attribute="visibility")
        self.assertEqual(self.codes(check, ptk.MotionLimits(curve=0)), [])
        cmds.setAttr("boxShape.visibility", 0)
        self.assertEqual(self.codes(check, ptk.MotionLimits(curve=0)), [("value", "box.visibility"), ("curve", "box.shape.visibility")])

    def test_what_is_read_beside_the_place(self):
        """A camera's own number, a blend shape's weight, and whatever a reader answers."""
        camera, lens = cmds.camera(name="cam")
        self.key(lens, focalLength=((1, 35), (24, 50)))
        box, target = self.cube("box"), self.cube("target")
        cmds.blendShape(target, box, name="face")
        self.key("face", target=((1, 0), (24, 1)))
        readers = {"smile": lambda node: cmds.getAttr("face.target") if node == "|box" else None}
        check = self.check(camera, box, attributes=["focalLength", "rotate"], readers=readers)
        self.assertEqual(self.codes(check), [])
        tracks = {t.name: t for t in check.tracks}
        self.assertEqual(sorted(tracks[f"|{camera}"].values), ["focalLength", "rotate", "visibility"])
        self.assertEqual(sorted(tracks["|box"].values), ["rotate", "smile", "visibility"])
        self.key(lens, focalLength=((24, 51),))
        self.key("face", target=((24, 0.5),))
        cmds.setAttr("box.ry", 10)
        told = {i.location: i.message for i in self.compare(check, ptk.MotionLimits(stray=None)).issues}
        self.assertEqual(sorted(told), ["box.rotate[1]", "box.smile", f"{camera}.focalLength"])
        self.assertIn("Its curve is 1 off at frame 24: the value of key 24.", told[f"{camera}.focalLength"])
        self.assertIn("10 at frame 1, where it was 0.", told["box.rotate[1]"])
        with self.assertRaises(ValueError):
            self.check(box, attributes="focalLenght")

    def test_a_reader_with_nothing_to_read_at_first(self):
        box, late = self.cube("box"), {"late": lambda node: cmds.currentTime(query=True) if cmds.currentTime(query=True) > 5 else None}
        check = self.check(box, readers=late)
        self.assertEqual(self.codes(check), [])
        late["late"] = lambda node: 9
        check.asked["readers"].update(late)
        self.assertEqual(self.codes(check), [("value", "box.late")])
        with self.assertRaisesRegex(ValueError, "never"):
            self.check(box, readers={"never": lambda node: None})

    def test_a_layers_curve_is_named(self):
        box = self.cube("box", tx=((1, 0), (24, 4)))
        cmds.select(box)
        layer = cmds.animLayer("sway", addSelectedObjects=True)
        for frame, value in ((1, 0), (24, 4)):  # what the two play together
            cmds.setKeyframe(box, attribute="tx", time=frame, value=value, animLayer=layer)
        curve = cmds.animLayer(layer, query=True, findCurveForPlug=f"{box}.tx")[0]
        check = self.check(box)
        cmds.keyframe(curve, edit=True, time=(24, 24), valueChange=2)
        (issue,) = self.compare(check, ptk.MotionLimits()).issues
        self.assertIn(f"Its translateX ({curve}) is 2 off at frame 24: the value of key 24.", issue.message)

    def test_who_is_who_through_a_rename_a_parent_and_an_instance(self):
        top, box = cmds.group(empty=True, name="top"), self.cube("box", tx=((1, 0), (24, 4)))
        twin = cmds.instance(box, name="twin")[0]
        check = self.check(box, twin)
        cmds.rename(cmds.parent(box, top)[0], "other")
        self.assertEqual(self.codes(check), [])
        cmds.delete(twin)
        self.assertEqual(self.codes(check), [("missing", "twin")])
        with self.assertRaises(ptk.MotionCheck.NothingPlaced):
            self.check("nobody")

    def test_an_instance_is_itself_when_another_goes(self):
        """Maya counts the paths of an instance, and counts again when one is deleted."""
        tops = [cmds.group(empty=True, name="g0")]
        cmds.parent(self.cube("box", tx=((1, 0), (24, 4))), "g0")
        for i in (1, 2):
            tops.append(cmds.instance("g0", name=f"g{i}")[0])
            cmds.setAttr(f"g{i}.ty", 10 * i)
        check = self.check(*tops)
        self.assertEqual(self.codes(check), [])
        cmds.delete("g0")
        self.assertEqual(self.codes(check), [("missing", "g0")])
        cmds.delete("g1")
        report = self.compare(check)
        self.assertEqual((sorted(report.missing), report.stray), (["|g0", "|g0|box", "|g1", "|g1|box"], 0))
        alone = self.check("|g2|box")
        cmds.instance("g2", name="g3")
        self.assertEqual(self.codes(alone), [])
        self.assertEqual(self.compare(check, objects=["g2", "g3"]).added, ["|g3", "|g3|box"])

    def test_a_test_that_holds_nothing_to_it_fails(self):
        """``assertMoves`` on one that is gone, or was renamed: not asked for the missing, all was well."""
        box, other = self.cube("box"), self.cube("other")
        check = self.check(box, other)
        self.assertMoves(check, box, missing=None)
        for gone in ("nobody", [box, "nobody"]):
            with self.assertRaisesRegex(AssertionError, "nobody"):
                self.assertMoves(check, gone, missing=None)
        cmds.delete(box, other)
        with self.assertRaisesRegex(AssertionError, "nothing to compare"):
            self.assertMoves(check, missing=None)

    def test_one_moved_in_time_is_read_at_its_own_frames(self):
        box = self.cube("box", tx=((1, 0), (12, 9), (24, 4)))
        check = self.check(box)
        cmds.keyframe(box, edit=True, relative=True, timeChange=30)
        self.assertEqual([code for code, _where in self.codes(check, ptk.MotionLimits())], ["strayed"])
        self.assertEqual(self.codes(check, frames=range(31, 55)), [])


class TestWeightedTangents(MotionCheckCase):
    """The gap between two curves is the one Maya plays, a tangent's weight and all."""

    def test_the_farthest_is_where_maya_plays_it(self):
        unit = om.MTime.uiUnit()

        def played(node, frames):
            curve = cmds.listConnections(f"{node}.tx", type="animCurve")[0]
            curve = oma.MFnAnimCurve(om.MGlobal.getSelectionListByName(curve).getDependNode(0))
            return np.array([curve.evaluate(om.MTime(float(frame), unit)) for frame in frames])

        was = self.cube("was", tx=((1, 0), (9, 5), (24, -3)))
        cmds.keyTangent(was, edit=True, weightedTangents=True)
        cmds.keyTangent(was, edit=True, weightLock=False)
        for name, change in (("weight", dict(outWeight=9)), ("angle", dict(outAngle=-60)), ("both", dict(outWeight=0.5, outAngle=50))):
            with self.subTest(name):
                now = cmds.duplicate(was, name=name, inputConnections=False, upstreamNodes=True)[0]
                cmds.keyTangent(now, edit=True, lock=False)
                cmds.keyTangent(now, edit=True, time=(9, 9), **change)
                one, other = (
                    mtk.AnimUtils.get_key_curves(cmds.listConnections(f"{n}.tx", type="animCurve"))[0] for n in (was, now)
                )
                gap = other.gap_from(one)
                frames = np.linspace(1, 24, 4601)
                apart = np.abs(played(now, frames) - played(was, frames))
                self.assertAlmostEqual(gap.distance, apart.max(), 4)
                self.assertAlmostEqual(gap.time, frames[apart.argmax()], 1)
                self.assertEqual(gap.cause, "the out tangent of key 9")


if __name__ == "__main__":
    import unittest

    unittest.main()
