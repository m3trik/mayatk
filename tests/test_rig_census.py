# !/usr/bin/python
# coding=utf-8
"""What of the open scene is a rig (``mtk.RigCensus``).

Run with mayapy:
    & $MAYAPY mayatk\tests\run_tests.py rig_census
"""

import maya.cmds as cmds
from base_test import MayaTkTestCase


def _apparatus_scene():
    """A skinned body, the rig that drives it, and the scene's own furniture.

    Content: ``body`` skinned to ``skel_root``/``skel_tip``. The rig: ``ctrl``
    in its offset group orient-drives the tip and point-drives ``driver_jnt``,
    which deforms only the rig's own ``ik_curve``; ``aimed`` aims at the control
    with ``up_loc`` as its up object. Furniture: an empty group, a marker
    locator and a camera no rig names.
    """
    cmds.file(new=True, force=True)
    cmds.select(clear=True)
    root = cmds.joint(position=(0, 0, 0), name="skel_root")
    tip = cmds.joint(position=(0, 2, 0), name="skel_tip")
    body = cmds.polyCube(name="body", constructionHistory=False)[0]
    cmds.skinCluster(root, tip, body, name="body_skin", toSelectedBones=True)
    rig = cmds.group(empty=True, name="rig")
    ctrl_grp = cmds.group(empty=True, name="ctrl_GRP", parent=rig)
    ctrl = cmds.circle(name="ctrl", constructionHistory=False)[0]
    ctrl = cmds.parent(ctrl, ctrl_grp)[0]
    cmds.orientConstraint(ctrl, tip, maintainOffset=True)
    cmds.select(clear=True)
    driver = cmds.parent(cmds.joint(position=(0, 0, 3), name="driver_jnt"), rig)[0]
    curve = cmds.curve(name="ik_curve", degree=1, point=[(0, 0, 3), (0, 2, 3)])
    curve = cmds.parent(curve, rig)[0]
    cmds.skinCluster(driver, curve, name="curve_skin", toSelectedBones=True)
    cmds.pointConstraint(ctrl, driver, maintainOffset=True)
    up = cmds.parent(cmds.spaceLocator(name="up_loc")[0], rig)[0]
    aimed = cmds.group(empty=True, name="aimed", parent=rig)
    cmds.aimConstraint(ctrl, aimed, worldUpType="object", worldUpObject=up)
    cmds.group(empty=True, name="artist_null")
    cmds.spaceLocator(name="marker_loc")
    cmds.camera(name="shot_cam")


class TestRigLogic(MayaTkTestCase):
    def test_rig_logic_is_found_where_it_moves_the_scope(self):
        """A send asks how its rig travels only when one moves what it ships:
        a constraint under the scope, an IK chain in it (a solver wires no
        plug into its joints), a driver outside reaching in. A skin binding
        alone, and a rig beside the scope, are not asked about."""
        from mayatk.env_utils.rig_census import RigCensus

        probe = RigCensus()
        prop = cmds.polyCube(name="prop")[0]
        bone = cmds.joint(name="bone", position=(0, 0, 0))
        cmds.select(clear=True)
        cmds.skinCluster(bone, prop)
        self.assertFalse(probe.has_rig_logic())
        driven = cmds.group(empty=True, name="driven")
        ctrl = cmds.spaceLocator(name="ctrl")[0]
        cmds.pointConstraint(ctrl, driven)
        self.assertTrue(probe.has_rig_logic())
        self.assertTrue(probe.has_rig_logic(scope=[driven]))
        self.assertFalse(probe.has_rig_logic(scope=[prop]))
        cmds.select(clear=True)
        root = cmds.joint(name="root", position=(0, 0, 0))
        cmds.joint(name="tip", position=(0, 2, 0))
        cmds.ikHandle(startJoint=root, endEffector="tip", name="ik")
        chain = cmds.group(root, name="chain")
        self.assertTrue(probe.has_rig_logic(scope=[chain]))
        cmds.delete("ik")
        self.assertFalse(probe.has_rig_logic(scope=[chain]))

    def test_a_plain_wire_into_a_switch_or_a_shape_is_rig_logic(self):
        """What a control sets by a wire alone is a rig's whatever it is: the switch that
        shows a node of any kind, or how a shape is drawn. A joint chain's own plumbing is none."""
        from mayatk.env_utils.rig_census import RigCensus

        probe = RigCensus()
        shown, drawn, plain = (cmds.polyCube(name=name, constructionHistory=False)[0] for name in ("shown", "drawn", "plain"))
        level = cmds.createNode("lodGroup", name="level")
        cmds.select(clear=True)
        chain = cmds.joint(name="chain", position=(0, 0, 0))
        cmds.joint(name="chain_tip", position=(0, 2, 0))
        cmds.connectAttr("chain.scale", "chain_tip.inverseScale", force=True)
        dial = cmds.spaceLocator(name="dial")[0]
        cmds.addAttr(dial, longName="show", attributeType="bool", keyable=True)
        self.assertFalse(probe.has_rig_logic())
        shape = cmds.listRelatives(drawn, shapes=True)[0]
        for wired, node in ((f"{shown}.visibility", shown), (f"{shape}.overrideDisplayType", drawn), (f"{level}.visibility", level)):
            with self.subTest(wired):
                self.assertFalse(probe.has_rig_logic(scope=[node]))
                cmds.connectAttr(f"{dial}.show", wired)
                self.assertTrue(probe.has_rig_logic(scope=[node]))
        for left in (plain, chain):
            self.assertFalse(probe.has_rig_logic(scope=[left]))

    def test_a_rig_that_sets_a_worn_materials_number_is_rig_logic(self):
        """What sets a number of a material the scope wears is its rig too: a control
        beside the scope wired into a map's gain, which no node of the scope is moved
        by. Keys over time on it are none, and neither is a material nothing in the
        scope wears. Blender's twin says so of a driver on a worn tree. Added: 2026-12-19."""
        from mayatk.env_utils.rig_census import RigCensus

        probe = RigCensus()
        worn = cmds.polyPlane(name="worn")[0]
        bare = cmds.polyPlane(name="bare")[0]
        shader = cmds.shadingNode("lambert", asShader=True, name="faded")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="fadedSG")
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets(worn, edit=True, forceElement=group)
        gain = cmds.shadingNode("multiplyDivide", asUtility=True, name="fade")
        cmds.connectAttr(f"{gain}.outputX", f"{shader}.diffuse")
        self.assertFalse(probe.has_rig_logic(scope=[worn]))
        cmds.setKeyframe(gain, attribute="input2X", time=1, value=0.0)
        cmds.setKeyframe(gain, attribute="input2X", time=10, value=1.0)
        self.assertFalse(probe.has_rig_logic(scope=[worn]))  # keyed over time
        cmds.cutKey(gain, attribute="input2X")
        ctrl = cmds.spaceLocator(name="fader")[0]
        cmds.addAttr(ctrl, longName="fade", attributeType="double", keyable=True)
        cmds.connectAttr(f"{ctrl}.fade", f"{gain}.input2X")
        self.assertTrue(probe.has_rig_logic(scope=[worn]))
        self.assertFalse(probe.has_rig_logic(scope=[bare]))


class TestMachinery(MayaTkTestCase):
    """``RigCensus.machinery`` -- the rig apparatus a bake leaves inert.

    The Maya facts behind ``ptk.RigMachinery``'s rule, shared by the Scene Exporter's
    Exclude Rig Helpers row and the WebXR preview (which drop it from their files).
    What it must NOT name is the half that matters: "draws nothing" is not "is a
    rig", or a scene's own marker goes with the controls.
    """

    RIG = {
        "|rig": "group",
        "|rig|ctrl_GRP": "group",
        "|rig|ctrl_GRP|ctrl": "control",
        "|rig|driver_jnt": "joint",
        "|rig|driver_jnt|driver_jnt_pointConstraint1": "constraint",
        "|rig|ik_curve": "control",
        "|rig|up_loc": "locator",
        "|rig|aimed": "group",
        "|rig|aimed|aimed_aimConstraint1": "constraint",
        "|skel_root|skel_tip|skel_tip_orientConstraint1": "constraint",
    }

    def setUp(self):
        super().setUp()
        from mayatk.env_utils.rig_census import RigCensus

        _apparatus_scene()
        self.census = RigCensus()

    def test_the_rig_apparatus_is_named_by_kind_wrappers_included(self):
        kinds, kept = self.census.machinery()
        self.assertEqual(kinds, self.RIG)
        self.assertEqual(kept, ())

    def test_content_influences_and_the_scenes_own_nulls_are_kept(self):
        kinds, _kept = self.census.machinery()
        for survivor in (
            "|skel_root",
            "|skel_root|skel_tip",
            "|body",
            "|artist_null",
            "|marker_loc",
            "|shot_cam",
        ):
            self.assertNotIn(survivor, kinds)

    def test_a_short_name_a_survivor_shares_is_kept(self):
        """A carrier keeps names and loses paths, so the consumer matches by
        leaf -- and a mirrored rig repeats short names. Ambiguity resolves where
        the paths still exist, in favor of keeping."""
        keep = cmds.group(empty=True, name="keepme")
        cmds.parent(cmds.spaceLocator(name="up_loc")[0], keep)
        kinds, kept = self.census.machinery()
        self.assertNotIn("|rig|up_loc", kinds)
        self.assertNotIn("|keepme|up_loc", kinds)
        self.assertEqual(kept, ("|rig|up_loc",))
        self.assertIn("|rig|ctrl_GRP|ctrl", kinds)

    def test_a_controller_wired_straight_into_a_joint_is_apparatus(self):
        """No constraint and no utility node: only the controller tag says the
        curve is a control -- and a tagged transform holding a mesh is still
        content."""
        cmds.select(clear=True)
        joint = cmds.joint(name="wired_jnt")
        part = cmds.polyCube(name="wired_part", constructionHistory=False)[0]
        cmds.parent(part, joint)
        ctrl = cmds.circle(name="wired_CTRL", constructionHistory=False)[0]
        cmds.connectAttr(f"{ctrl}.rotateZ", f"{joint}.rotateZ")
        cmds.controller(ctrl)
        prop = cmds.polySphere(name="tagged_prop", constructionHistory=False)[0]
        cmds.controller(prop)
        kinds, _kept = self.census.machinery()
        self.assertEqual(kinds.get("|wired_CTRL"), "control")
        for survivor in ("|wired_jnt", "|wired_jnt|wired_part", "|tagged_prop"):
            self.assertNotIn(survivor, kinds)

    def test_a_scope_limits_the_answer_to_what_ships(self):
        kinds, _kept = self.census.machinery(scope=["rig"])
        self.assertEqual(
            kinds, {p: k for p, k in self.RIG.items() if p.startswith("|rig")}
        )
        self.assertEqual(self.census.machinery(scope=["body"]), ({}, ()))
        self.assertEqual(self.census.machinery(scope=["no_such_node"]), ({}, ()))
