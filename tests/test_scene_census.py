# !/usr/bin/python
# coding=utf-8
"""What the open scene holds (``mtk.SceneCensus``), and a scene of every common kind held to
itself after a trip to Blender and back.

Run with mayapy:
    & $MAYAPY mayatk/tests/run_tests.py scene_census

Added: 2026-12-21.
"""

import unittest
from unittest import mock

import maya.cmds as cmds
import pythontk as ptk
from base_test import MayaTkTestCase

from mayatk.env_utils.blender_bridge._blender_bridge import BlenderBridge
from mayatk.env_utils.scene_census import SceneCensus, _MayaCensusHost


def _scene():
    """One of each common kind: grouped, shaded, keyed, limited, lit, skinned, posed by IK."""
    cmds.file(new=True, force=True)
    cmds.currentUnit(time="film")
    cmds.playbackOptions(minTime=1, maxTime=24, animationStartTime=1, animationEndTime=24)
    rig = cmds.group(empty=True, name="rig_GRP")
    crate = cmds.parent(cmds.polyCube(name="crate", constructionHistory=False)[0], rig)[0]
    steel = cmds.shadingNode("standardSurface", asShader=True, name="steel")
    group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="steelSG")
    cmds.connectAttr(f"{steel}.outColor", f"{group}.surfaceShader")
    cmds.setAttr(f"{steel}.baseColor", 0.5, 0.4, 0.3, type="double3")
    cmds.setAttr(f"{steel}.metalness", 1)
    cmds.sets(crate, forceElement=group)
    cmds.setAttr("crate.overrideEnabled", 1)
    cmds.setAttr("crate.overrideColor", 13)
    cmds.transformLimits("crate", translationX=(-2, 5), enableTranslationX=(True, False))
    cmds.setAttr("crate.translateY", lock=True)
    ctl = cmds.parent(cmds.circle(name="ctl", constructionHistory=False, normal=(0, 1, 0))[0], rig)[0]
    cmds.addAttr(ctl, longName="stretch", attributeType="double", min=0, max=1, defaultValue=0.5, keyable=True)
    cmds.orientConstraint(ctl, crate, maintainOffset=True)
    for frame, value in ((1, 0), (24, 90)):
        cmds.setKeyframe(ctl, attribute="rotateY", time=frame, value=value)
    cmds.xform(cmds.camera(focalLength=50, name="shotCam")[0], translation=(0, 2, 20))
    cmds.directionalLight(name="sun", intensity=2)
    cmds.select(clear=True)
    joints = [cmds.joint(name=f"j{i}", position=(i * 2, 0, 0)) for i in range(4)]
    cmds.setAttr("j1.preferredAngleZ", 30)
    cmds.ikHandle(startJoint="j0", endEffector="j2", name="arm_IK", solver="ikRPsolver")
    tube = cmds.polyCylinder(name="tube", axis=(1, 0, 0), height=6, subdivisionsHeight=6, constructionHistory=False)[0]
    cmds.xform(tube, translation=(3, 0, 0))
    cmds.skinCluster(joints, tube, name="tubeSkin", toSelectedBones=True)
    cmds.sets([ctl, "arm_IK"], name="controls_SET")
    layer = cmds.createDisplayLayer(name="geo_LYR", empty=True)
    cmds.editDisplayLayerMembers(layer, crate, tube)
    cmds.setAttr(f"{layer}.displayType", 2)
    cmds.spaceLocator(name="aim")
    cmds.setAttr("aimShape.localScale", 3, 3, 3)
    cmds.xform("aim", pivots=(1, 0, 0))
    cmds.currentTime(1)


class TestSceneCensus(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        _scene()
        self.was = SceneCensus.of_scene()

    def test_what_a_scene_holds(self):
        nodes = self.was.nodes
        self.assertEqual(nodes["rig_GRP|crate"]["parent"], "rig_GRP")
        self.assertEqual(nodes["rig_GRP|ctl"]["keyed"], ["rotateY"])
        self.assertEqual(nodes["rig_GRP|ctl"]["attributes"], ["stretch"])
        self.assertEqual(nodes["controls_SET"]["links"], ["holds>arm_IK", "holds>rig_GRP|ctl"])
        crate = nodes["rig_GRP|crate"]["channels"]
        self.assertEqual(crate["minTransXLimit"], -2.0)
        self.assertNotIn("overrideColor", crate, "its layer drives it: the layer's to hold")
        self.assertEqual(nodes["geo_LYR"]["channels"]["displayType"], 2.0)
        self.assertLessEqual({"holds>rig_GRP|crate", "holds>tube"}, set(nodes["geo_LYR"]["links"]))
        self.assertNotIn("maxTransXLimit", crate, "a limit that is off holds nothing")
        self.assertNotIn("lodVisibility", crate, "what holds what its type is made with is unsaid")
        self.assertEqual(nodes["steel"]["channels"]["metalness"], 1.0)
        self.assertNotIn("persp", nodes)
        self.assertEqual(SceneCensus.from_dict(self.was.to_dict()).differences(self.was), [])

    def test_a_locked_node_counts(self):
        cmds.lockNode("aim", lock=True)
        try:
            self.assertIn("aim", SceneCensus.of_scene().nodes)
        finally:
            cmds.lockNode("aim", lock=False)

    def test_a_scene_counts_as_it_plays(self):
        """A handle whose share of its solve is 0 stands at its chain's end once Maya works
        the scene out (as its file opens): a census of it unworked read it where it was put,
        and its trip told it moved. Fixed: 2026-12-21"""
        cmds.select(clear=True)
        joints = [cmds.joint(name=f"snap_j{k}", position=p) for k, p in enumerate(((0, 0, 9), (2, 0, 9.3), (4, 0, 9)))]
        handle = cmds.ikHandle(startJoint=joints[0], endEffector=joints[2], solver="ikRPsolver", name="snap_ik")[0]
        cmds.move(2.5, 1.5, 1.0, handle, relative=True)
        cmds.setKeyframe(handle, attribute=["tx", "ty", "tz"], time=1)
        cmds.setAttr(f"{handle}.ikBlend", 0)
        moved = SceneCensus.of_scene().nodes["snap_ik"]["channels"]["translate"]
        self.assertEqual([round(v, 3) for v in moved], [4.0, 0.0, 9.0])

    def test_each_change_is_told(self):
        changes = (
            (lambda: cmds.setAttr("aim.translateX", 2), ("channel", "aim")),
            (lambda: cmds.setAttr("tubeSkin.maxInfluences", 3), ("channel", "tubeSkin")),
            (lambda: cmds.addAttr("aim", longName="mine", attributeType="bool"), ("attribute", "aim")),
            (lambda: cmds.parent("aim", "rig_GRP"), ("reparented", "rig_GRP|aim")),
        )
        for change, told in changes:
            was = SceneCensus.of_scene()
            change()
            found = SceneCensus.of_scene().differences(was)
            self.assertIn(told, [(d.kind, d.node) for d in found])
            self.assertEqual({d.node.split("|")[-1] for d in found} - {"aimShape"}, {told[1].split("|")[-1]}, found)

    def test_a_wire_with_nothing_between_is_told_where_it_is_lost(self):
        """A control that sets a channel, or a shape's own switch, as it is."""
        cmds.connectAttr("ctl.translateY", "aim.translateZ")
        cmds.connectAttr("ctl.visibility", "aimShape.visibility")
        was = SceneCensus.of_scene()
        cmds.disconnectAttr("ctl.translateY", "aim.translateZ")
        cmds.disconnectAttr("ctl.visibility", "aimShape.visibility")
        found = SceneCensus.of_scene().differences(was)
        self.assertEqual(sorted((d.kind, d.node.split("|")[-1], d.detail) for d in found if d.kind == "driven"), [("driven", "aim", "-translateZ"), ("driven", "aimShape", "-visibility")], found)

    def test_a_type_of_thousands_of_attributes_is_read_at_once(self):
        """Maya's commands answer for one attribute at a time, each later in the list slower:
        a HumanIK character's two types took 20 minutes and more. Added: 2026-12-24"""
        cmds.loadPlugin("mayaHIK", quiet=True)
        host, node, ask, asked = _MayaCensusHost(), cmds.createNode("HIKState2SK"), cmds.attributeQuery, []

        def counted(*args, **kwargs):
            asked.append(args)
            self.assertLess(len(asked), 100, "the attributes are asked for one by one")
            return ask(*args, **kwargs)

        with mock.patch.object(cmds, "attributeQuery", counted):
            host._settings(node, "HIKState2SK")
        self.assertGreater(len(host._declared["HIKState2SK"]), 1000)

    def test_what_a_type_is_made_with_is_what_the_commands_say(self):
        """Each setting of a type, the attribute it is a part of and its default, in the
        scene's own units; a second name of an attribute is read as that one's."""

        def told(node):
            for name in cmds.listAttr(node, scalar=True, settable=True, multi=False):
                if name in host.UNSET or name in host.CHANNELS or "." in name:
                    continue
                query = lambda **flag: cmds.attributeQuery(name, node=node, **flag)  # noqa: B023, E731
                above = query(listParent=True) or [""]
                if query(hidden=True) or query(multi=True) or not query(storable=True) or above[0] in host.CHANNELS:
                    continue
                if not (above[0] and cmds.attributeQuery(above[0], node=node, multi=True)):
                    yield name, above[0], (query(listDefault=True) or [None])[0]

        host = _MayaCensusHost()
        self.addCleanup(cmds.currentUnit, linear="cm", angle="deg")
        for units in ({"linear": "cm", "angle": "deg"}, {"linear": "m", "angle": "rad"}):
            cmds.currentUnit(**units)
            for kind in ("camera", "spotLight", "joint", "locator", "ikHandle", "aimConstraint", "airField", "fourByFourMatrix"):
                node = cmds.createNode(kind)
                if kind == "camera":
                    cmds.aliasAttr("lens", f"{node}.focalLength")
                with self.subTest(kind, **units):
                    want, rows = list(told(node)), host._settable(node)
                    self.assertEqual([row[:2] for row in rows], [row[:2] for row in want])
                    for (name, _above, made), (_name, _part, default) in zip(rows, want):
                        self.assertAlmostEqual(float(made or 0), float(default or 0), 5, name)

    def test_a_scene_is_back_from_blender_as_it_was(self):
        """All but the tag of its control: a drawn control is one in the file, by rule."""
        bridge = BlenderBridge()
        if not bridge.blender_path:
            self.skipTest("no Blender here")
        left = bridge.check_trip()
        self.assertEqual([(d.kind, d.node, d.detail) for d in left], [("added", "ctl_tag", "controller")], ptk.SceneCensus.report(left))
        self.assertEqual(SceneCensus.of_scene().differences(self.was), [], "the open scene was left alone")


if __name__ == "__main__":
    unittest.main()
