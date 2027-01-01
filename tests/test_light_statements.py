# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk.light_utils.light_statements -- Maya's light read and build
in UsdLux's terms (pythontk.LightStatement), through the factor table."""

import unittest

import maya.cmds as cmds
import pythontk as ptk

from base_test import MayaTkTestCase


def _arnold_loadable() -> bool:
    try:
        if not cmds.pluginInfo("mtoa", q=True, loaded=True):
            cmds.loadPlugin("mtoa")
        return bool(cmds.pluginInfo("mtoa", q=True, loaded=True))
    except Exception:
        return False


REC709 = "scene-linear Rec.709-sRGB"


class _LightCase(MayaTkTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not _arnold_loadable():
            raise unittest.SkipTest("mtoa does not load: Arnold's light attributes are absent")
        from mayatk.light_utils.light_statements import LightStatements

        cls.LS = LightStatements

    def setUp(self):
        super().setUp()
        cmds.colorManagementPrefs(edit=True, cmEnabled=True)
        cmds.colorManagementPrefs(edit=True, renderingSpaceName=REC709)

    def tearDown(self):
        cmds.colorManagementPrefs(edit=True, renderingSpaceName="ACEScg")
        super().tearDown()

    def light(self, kind, name="lt", scale=None, parent=None, **attrs):
        tf = cmds.shadingNode(kind, asLight=True)
        tf = cmds.rename(tf, name)
        if parent:
            tf = cmds.parent(tf, parent)[0]
        tf = cmds.ls(tf, long=True)[0]
        shape = cmds.listRelatives(tf, shapes=True, fullPath=True)[0]
        if scale:
            cmds.setAttr(tf + ".scale", *scale)
        for attr, value in attrs.items():
            if isinstance(value, (list, tuple)):
                cmds.setAttr(f"{shape}.{attr}", *value, type="double3")
            elif isinstance(value, str):
                cmds.setAttr(f"{shape}.{attr}", value, type="string")
            else:
                cmds.setAttr(f"{shape}.{attr}", value)
        return tf

    def stated(self, node):
        pairs, notices = self.LS.read([node])
        self.assertEqual(len(pairs), 1, notices)
        self.assertEqual(pairs[0][0], cmds.ls(node, long=True)[0])
        statement = pairs[0][1]
        self.assertTrue(ptk.LightStatement.validate(statement).ok, statement)
        return statement, notices

    def assertClose(self, a, b, rel=1e-6, msg=None):
        if isinstance(a, (list, tuple)):
            self.assertEqual(len(a), len(b), msg)
            for x, y in zip(a, b):
                self.assertClose(x, y, rel, msg)
            return
        self.assertLessEqual(abs(a - b), rel * max(1.0, abs(b)), msg or f"{a} != {b}")


class TestRead(_LightCase):
    """Each Maya light, stated through the factor table, unfolded, in meters."""

    def test_a_point_is_a_sphere_light_at_the_tables_factor(self):
        s, _ = self.stated(self.light("pointLight", intensity=3.0))
        self.assertEqual(s["type"], "SphereLight")
        self.assertTrue(s["normalize"])
        self.assertClose(s["intensity"], 3.0 * 4e-4)
        self.assertEqual((s["radius"], s["treatAsPoint"]), (0.0, True))
        self.assertNotIn("shaping:cone:angle", s)

    def test_a_point_with_normalize_off_states_its_radiance_and_radius(self):
        # Measured: Arnold's point at 5 cm, normalize off, is a sphere of that radiance.
        s, _ = self.stated(self.light("pointLight", intensity=2.0, aiNormalize=0, aiRadius=5.0))
        self.assertFalse(s["normalize"])
        self.assertClose(s["intensity"], 2.0)
        self.assertClose(s["radius"], 0.05)
        self.assertNotIn("treatAsPoint", s)

    def test_a_points_radius_ignores_its_scale(self):
        s, _ = self.stated(self.light("pointLight", scale=(2, 2, 2), aiRadius=5.0))
        self.assertClose(s["radius"], 0.05)

    def test_exposure_is_carried_not_folded(self):
        s, _ = self.stated(self.light("pointLight", intensity=2.0, aiExposure=3.0))
        self.assertClose(s["intensity"], 2.0 * 4e-4)
        self.assertEqual(s["exposure"], 3.0)

    def test_a_spot_states_its_half_cone_and_its_edge_rides_mayas_attrs(self):
        tf = self.light(
            "spotLight", coneAngle=50.0, penumbraAngle=10.0, dropoff=5.0, aiRadius=2.0
        )
        s, notices = self.stated(tf)
        self.assertEqual(s["type"], "SphereLight")
        self.assertClose(s["shaping:cone:angle"], 25.0)
        self.assertClose(s["radius"], 0.02)
        maya = s["attrs"]["maya"]
        self.assertClose(maya["penumbraAngle"], 10.0)
        self.assertClose(maya["dropoff"], 5.0)
        self.assertNotIn("shaping:cone:softness", s)
        self.assertTrue(any("cone edge" in n for n in notices), notices)

    def test_an_area_lights_plate_is_its_world_scale_in_meters(self):
        group = cmds.group(empty=True, name="rig")
        cmds.setAttr(group + ".scale", 2, 2, 2)
        s, _ = self.stated(self.light("areaLight", scale=(3, 2, 1), parent=group, intensity=5.0))
        self.assertEqual(s["type"], "RectLight")
        # The plate Arnold renders: 2 cm by the world scale (measured).
        self.assertClose(s["width"], 2 * 3 * 2 * 0.01)
        self.assertClose(s["height"], 2 * 2 * 2 * 0.01)
        self.assertTrue(s["normalize"])
        self.assertClose(s["intensity"], 5.0 * 1e-4)

    def test_an_area_light_with_normalize_off_is_its_radiance(self):
        s, _ = self.stated(self.light("areaLight", intensity=5.0, aiNormalize=0))
        self.assertFalse(s["normalize"])
        self.assertClose(s["intensity"], 5.0)

    def test_an_arnold_disk_states_its_radius_and_a_quad_its_node_type(self):
        disk = self.light("aiAreaLight", name="disk", scale=(25, 25, 25), aiTranslator="disk")
        quad = self.light("aiAreaLight", name="quad", scale=(3, 2, 1))
        d, _ = self.stated(disk)
        q, _ = self.stated(quad)
        self.assertEqual(d["type"], "DiskLight")
        self.assertClose(d["radius"], 0.25)  # 1 cm by the world X scale (measured)
        self.assertEqual(d["attrs"], {"maya": {"nodeType": "aiAreaLight"}})  # not Maya's own plate, marked a disk
        self.assertEqual(q["type"], "RectLight")
        self.assertClose((q["width"], q["height"]), (0.06, 0.04))
        self.assertEqual(q["attrs"]["maya"]["nodeType"], "aiAreaLight")

    def test_a_directional_is_a_distant_light(self):
        s, _ = self.stated(self.light("directionalLight", intensity=2.0, aiAngle=3.0))
        self.assertEqual(s["type"], "DistantLight")
        self.assertClose(s["intensity"], 2.0)
        self.assertClose(s["angle"], 3.0)

    def test_specular_and_diffuse_fold_maya_and_arnold_switches(self):
        s, _ = self.stated(self.light("pointLight", emitSpecular=0, aiDiffuse=0.5))
        self.assertEqual(s["specular"], 0.0)
        self.assertEqual(s["diffuse"], 0.5)

    def test_no_shadow_is_stated(self):
        s, _ = self.stated(self.light("pointLight", aiCastShadows=0))
        self.assertIs(s["shadow:enable"], False)

    def test_decay_rides_mayas_attrs(self):
        s, _ = self.stated(self.light("pointLight", decayRate=2))
        self.assertEqual(s["attrs"]["maya"]["decayRate"], 2)

    def test_a_kelvin_light_states_usds_blackbody_at_its_level(self):
        s, _ = self.stated(
            self.light("pointLight", aiUseColorTemperature=1, aiColorTemperature=4500.0)
        )
        self.assertIs(s["enableColorTemperature"], True)
        self.assertEqual(s["colorTemperature"], 4500.0)
        level = 1.0 / max(ptk.ImgUtils.blackbody_rgb(4500))
        self.assertClose(s["intensity"], 4e-4 * level)
        self.assertClose(s["color"], [1.0, 1.0, 1.0])

    def test_a_kelvin_light_in_acescg_states_what_arnold_renders(self):
        # Measured: MtoA writes the Rec.709 blackbody triple as ACEScg primaries.
        cmds.colorManagementPrefs(edit=True, renderingSpaceName="ACEScg")
        s, _ = self.stated(
            self.light("pointLight", aiUseColorTemperature=1, aiColorTemperature=4500.0)
        )
        bb = ptk.ImgUtils.blackbody_rgb(4500)
        rendered = ptk.ImgUtils.convert_scene_linear(__import__("numpy").array(bb), "ACEScg")
        self.assertClose([c * b for c, b in zip(s["color"], bb)], list(rendered), rel=1e-6)

    def test_a_kelvin_whose_blackbody_has_no_blue_is_stated_in_acescg(self):
        # At or below about 1500 K USD's blackbody carries no blue: that
        # channel multiplies zero, so it is stated as 1.0, never divided by.
        cmds.colorManagementPrefs(edit=True, renderingSpaceName="ACEScg")
        s, _ = self.stated(
            self.light("pointLight", aiUseColorTemperature=1, aiColorTemperature=1000.0)
        )
        bb = ptk.ImgUtils.blackbody_rgb(1000)
        self.assertEqual(bb[2], 0.0)
        rendered = ptk.ImgUtils.convert_scene_linear(__import__("numpy").array(bb), "ACEScg")
        self.assertClose([c * b for c, b in zip(s["color"][:2], bb[:2])], list(rendered[:2]), rel=1e-6)
        self.assertEqual(s["color"][2], 1.0)

    def test_a_light_no_statement_holds_is_named_and_not_stated(self):
        # A driven intensity gone to infinity: a sender's entry would refuse
        # it and abort the send, so the read leaves it out by name. (A plate
        # scaled to 0 is no case here: Maya's matrix clamps it to 1e-12.)
        kept = self.light("pointLight", name="kept")
        hot = self.light("pointLight", name="hot", intensity=float("inf"))
        pairs, notices = self.LS.read([kept, hot])
        self.assertEqual([p for p, _ in pairs], [cmds.ls(kept, long=True)[0]], notices)
        self.assertTrue(any("hot" in n and "not stated" in n for n in notices), notices)

    def test_a_color_outside_rec709_is_kept_unclamped_and_named(self):
        cmds.colorManagementPrefs(edit=True, renderingSpaceName="ACEScg")
        s, notices = self.stated(self.light("pointLight", name="redLight", color=(1, 0, 0)))
        self.assertGreater(s["color"][0], 1.0)
        self.assertLess(s["color"][1], 0.0)
        self.assertTrue(any("redLight" in n and "Rec.709" in n for n in notices), notices)

    def test_lights_it_cannot_state_are_named_never_dropped(self):
        self.light("pointLight", name="kept")
        sky = cmds.shadingNode("aiSkyDomeLight", asLight=True)
        sky = cmds.rename(sky, "sky")
        cmds.rename(cmds.shadingNode("aiPhotometricLight", asLight=True), "ies")
        cyl = self.light("aiAreaLight", name="tube", aiTranslator="cylinder")
        cmds.rename(cmds.shadingNode("ambientLight", asLight=True), "amb")
        pairs, notices = self.LS.read()
        self.assertEqual([p[0].rsplit("|", 1)[-1] for p in pairs], ["kept"])
        for name in ("sky", "ies", "tube", "amb"):
            self.assertTrue(any(name in n for n in notices), (name, notices))
        self.assertTrue(cyl)

    def test_a_transform_without_a_light_is_passed_over(self):
        mesh = cmds.polyCube(name="box")[0]
        pairs, notices = self.LS.read([mesh])
        self.assertEqual((pairs, notices), ([], []))


class TestBuild(_LightCase):
    """A statement made a node's light, whatever the node is now."""

    POINT = {"type": "SphereLight", "intensity": 4e-4, "exposure": 0.0,
             "color": [1.0, 1.0, 1.0], "normalize": True, "radius": 0.0, "treatAsPoint": True}

    def shape_of(self, node):
        shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
        return shapes

    def test_an_empty_transform_becomes_the_light(self):
        empty = cmds.createNode("transform", name="hook")
        node, notices = self.LS.build(empty, self.POINT)
        self.assertEqual(notices, [])
        shapes = self.shape_of(node)
        self.assertEqual([cmds.nodeType(s) for s in shapes], ["pointLight"])
        self.assertClose(cmds.getAttr(shapes[0] + ".intensity"), 1.0)
        self.assertIn(node.rsplit("|", 1)[-1], cmds.sets("defaultLightSet", q=True) or [])

    def test_a_locator_becomes_the_light(self):
        loc = cmds.spaceLocator(name="marker")[0]
        sun = {"type": "DistantLight", "intensity": 2.0, "angle": 1.0}
        for normalize in (False, True):  # UsdLux's is off unless stated
            node, notices = self.LS.build(loc, dict(sun, normalize=normalize))
            self.assertEqual(notices, [])
            shape, *others = self.shape_of(node)
            self.assertEqual((cmds.nodeType(shape), others), ("directionalLight", []))
            self.assertClose(cmds.getAttr(shape + ".intensity"), 2.0)
            self.assertEqual(cmds.getAttr(shape + ".aiNormalize"), normalize)

    def test_the_open_scene_answers_all_a_light_is_read_by(self):
        """In the shared reader's own words: what feeds a plug is a node and its attribute."""
        from mayatk.light_utils.light_statements import _OpenScene

        self.assertIsInstance(_OpenScene(), ptk.MaLightScene)
        shape = cmds.listRelatives(self.light("pointLight", name="lamp"), shapes=True, fullPath=True)[0]
        self.assertIsNone(_OpenScene.source(shape, "intensity"))
        driver = cmds.createNode("multDoubleLinear", name="dimmer")
        cmds.connectAttr(driver + ".output", shape + ".intensity")
        self.assertEqual(_OpenScene.source(shape, "intensity"), (driver, "output"))

    def test_mayas_own_plate_marked_a_disk_is_one(self):
        """What a file of another application's disk light holds without Arnold
        (``ptk.MaLightTable.OUTLINES``). Added: 2026-12-21"""
        plate = self.light("areaLight", name="plate", scale=(25, 25, 25))
        cmds.addAttr(cmds.listRelatives(plate, shapes=True, fullPath=True)[0], longName="shape", dataType="string")
        cmds.setAttr(cmds.listRelatives(plate, shapes=True, fullPath=True)[0] + ".shape", "DISK", type="string")
        stated, _ = self.stated(plate)
        self.assertEqual((stated["type"], stated["attrs"]), ("DiskLight", {"maya": {"nodeType": "areaLight"}}))
        node, notices = self.LS.build(cmds.createNode("transform", name="again"), stated)
        self.assertEqual(notices, [])
        shape = self.shape_of(node)[0]
        self.assertEqual((cmds.nodeType(shape), cmds.getAttr(shape + ".shape")), ("areaLight", "DISK"))

    def test_a_light_of_another_type_is_replaced(self):
        tf = self.light("pointLight", name="swap")
        node, _ = self.LS.build(tf, {"type": "RectLight", "intensity": 1e-4, "normalize": True,
                                     "width": 0.02, "height": 0.02})
        self.assertEqual(node, tf)
        self.assertEqual([cmds.nodeType(s) for s in self.shape_of(node)], ["areaLight"])

    def test_a_rect_sets_its_scale_so_the_world_plate_holds(self):
        group = cmds.group(empty=True, name="rig")
        cmds.setAttr(group + ".scale", 2, 2, 2)
        empty = cmds.createNode("transform", name="panel", parent=group)
        statement = {"type": "RectLight", "intensity": 5e-4, "normalize": True,
                     "width": 0.12, "height": 0.08}
        node, _ = self.LS.build(empty, statement)
        self.assertClose(list(cmds.getAttr(node + ".scale")[0][:2]), [3.0, 2.0])
        s, _ = self.stated(node)
        self.assertClose((s["width"], s["height"]), (0.12, 0.08))
        self.assertClose(s["intensity"], 5e-4)

    def test_a_light_with_children_is_said_to_scale_them(self):
        empty = cmds.createNode("transform", name="panel")
        cmds.createNode("transform", name="child", parent=empty)
        _, notices = self.LS.build(empty, {"type": "RectLight", "width": 0.1, "height": 0.1})
        self.assertTrue(any("child transform" in n for n in notices), notices)

    def test_a_type_maya_has_no_light_for_is_named_and_not_built(self):
        empty = cmds.createNode("transform", name="tube")
        _, notices = self.LS.build(empty, {"type": "CylinderLight", "radius": 0.1, "length": 1.0})
        self.assertEqual(self.shape_of(empty), [])
        self.assertTrue(any("CylinderLight" in n and "tube" in n for n in notices), notices)

    def test_geometry_is_never_made_a_light(self):
        mesh = cmds.polyCube(name="box")[0]
        _, notices = self.LS.build(mesh, self.POINT)
        self.assertEqual([cmds.nodeType(s) for s in self.shape_of(mesh)], ["mesh"])
        self.assertTrue(any("box" in n for n in notices), notices)

    def test_a_tinted_kelvin_light_folds_into_its_color(self):
        empty = cmds.createNode("transform", name="warm")
        statement = dict(self.POINT, color=[1.0, 0.5, 0.5], enableColorTemperature=True,
                         colorTemperature=4500.0)
        node, notices = self.LS.build(empty, statement)
        shape = self.shape_of(node)[0]
        self.assertFalse(cmds.getAttr(shape + ".aiUseColorTemperature"))
        bb = ptk.ImgUtils.blackbody_rgb(4500)
        self.assertClose(list(cmds.getAttr(shape + ".color")[0]),
                         [1.0 * bb[0], 0.5 * bb[1], 0.5 * bb[2]], rel=1e-5)
        self.assertClose(cmds.getAttr(shape + ".intensity"), 1.0)
        self.assertTrue(any("folded" in n for n in notices), notices)

    def test_a_kelvin_whose_blackbody_has_no_blue_builds_as_arnolds_own(self):
        # The statement Maya's read makes of a 1000 K light in ACEScg builds
        # back as Arnold's own temperature, never divided by its zero blue.
        cmds.colorManagementPrefs(edit=True, renderingSpaceName="ACEScg")
        empty = cmds.createNode("transform", name="ember")
        own = ptk.LightFactors.kelvin_color(1000.0, "ACEScg")
        statement = dict(self.POINT, color=own, enableColorTemperature=True,
                         colorTemperature=1000.0)
        node, _ = self.LS.build(empty, statement)
        shape = self.shape_of(node)[0]
        self.assertTrue(cmds.getAttr(shape + ".aiUseColorTemperature"))
        self.assertClose(cmds.getAttr(shape + ".aiColorTemperature"), 1000.0)

    def test_a_color_below_zero_in_the_rendering_space_is_named_with_the_cure(self):
        empty = cmds.createNode("transform", name="vivid")
        _, notices = self.LS.build(empty, dict(self.POINT, color=[1.7, -0.13, -0.02]))
        shape = self.shape_of(empty)[0]
        self.assertGreaterEqual(min(cmds.getAttr(shape + ".color")[0]), 0.0)
        self.assertTrue(any("vivid" in n and "ACEScg or Rec.2020" in n for n in notices),
                        notices)

    def test_another_hosts_attrs_are_named(self):
        empty = cmds.createNode("transform", name="spot")
        statement = {"type": "SphereLight", "shaping:cone:angle": 20.0,
                     "attrs": {"blender": {"spot_blend": 0.2}}}
        _, notices = self.LS.build(empty, statement)
        self.assertEqual([cmds.nodeType(s) for s in self.shape_of(empty)], ["spotLight"])
        self.assertClose(cmds.getAttr(self.shape_of(empty)[0] + ".coneAngle"), 40.0)
        self.assertTrue(any("blender" in n for n in notices), notices)

    def test_a_build_leaves_the_selection_as_it_was(self):
        """REGRESSION (2026-12-05 review): the light shape a build made was
        left selected, so each bridge import changed the person's selection."""
        mine = cmds.polyCube(name="mine")[0]
        cmds.select(mine, replace=True)
        for kind, statement in (
            ("pointLight", self.POINT),
            ("aiAreaLight", {"type": "DiskLight", "intensity": 1e-4, "normalize": True, "radius": 0.1}),
        ):
            with self.subTest(kind=kind):
                empty = cmds.createNode("transform", name="bare", skipSelect=True)
                self.LS.build(empty, statement)
                self.assertEqual(cmds.ls(selection=True, long=True), ["|mine"])

    def test_a_build_is_one_undo_step(self):
        cmds.undoInfo(state=True)
        empty = cmds.createNode("transform", name="once")
        cmds.undoInfo(stateWithoutFlush=True)
        self.LS.build(empty, self.POINT)
        cmds.undo()
        self.assertEqual(self.shape_of(empty), [])

    def test_a_rebuild_reads_back_the_same_statement(self):
        made = [
            self.light("pointLight", name="a", intensity=3.0, aiExposure=1.0, color=(1, 0.5, 0.25)),
            self.light("pointLight", name="b", aiNormalize=0, aiRadius=5.0, decayRate=2),
            self.light("spotLight", name="c", coneAngle=60.0, penumbraAngle=5.0, aiRadius=1.0,
                       emitSpecular=0),
            self.light("areaLight", name="d", scale=(4, 2, 1), aiNormalize=0, aiCastShadows=0),
            self.light("aiAreaLight", name="e", scale=(3, 3, 3), aiTranslator="disk"),
            self.light("aiAreaLight", name="f", scale=(2, 1, 1)),
            self.light("directionalLight", name="g", intensity=2.0, aiAngle=0.5),
            self.light("pointLight", name="h", aiUseColorTemperature=1, aiColorTemperature=2700.0),
        ]
        pairs, _ = self.LS.read(made)
        self.assertEqual(len(pairs), len(made))
        for node, statement in pairs:
            with self.subTest(light=node):
                empty = cmds.createNode("transform", name=node.rsplit("|", 1)[-1] + "_again")
                built, _ = self.LS.build(empty, statement)
                again, _ = self.stated(built)
                self.assertEqual(set(again), set(statement))
                for key, value in statement.items():
                    if isinstance(value, (int, float, list)) and not isinstance(value, bool):
                        self.assertClose(again[key], value, rel=1e-5, msg=key)
                    else:
                        self.assertEqual(again[key], value, key)


class TestAnimated(_LightCase):
    """``_animated``: whether a light's statement may move over time, what the
    USD pass samples at each frame and the FBX pass names. Added: 2026-12-09"""

    def test_it_is_what_changes_the_light_over_time(self):
        """REGRESSION (2026-12-09): a key on an animation layer reaches the
        light through a blend node and one on a utility node's input through
        that node, so neither was seen (read off the light's own inputs); a
        driven key whose driver holds still was taken for one that moves."""

        def key(plug, values, layer=None):
            node, attr = plug.rsplit(".", 1)
            if layer:
                cmds.animLayer(layer, edit=True, attribute=plug)
            for frame, value in zip((1, 10), values):
                extra = {"animLayer": layer} if layer else {}
                cmds.setKeyframe(node, attribute=attr, time=frame, value=value, **extra)

        def drive(plug, driver):
            for value in (0.0, 10.0):
                cmds.setDrivenKeyframe(plug, currentDriver=driver, driverValue=value, value=value)

        layer = cmds.animLayer("lift")
        cases = []
        for name, attr, expected in (
            ("keyed", "intensity", True),
            ("layered", "intensity", True),
            ("layered_color", "colorG", True),
            ("layered_exposure", "aiExposure", True),
            ("through_a_utility", "intensity", True),
            ("driven_by_a_keyed_driver", "intensity", True),
            ("expression_of_time", "intensity", True),
            ("driven_by_a_still_driver", "intensity", False),
            ("moving", "intensity", False),
            ("still", "intensity", False),
        ):
            node = self.light("pointLight", name=name)
            plug = f"{cmds.listRelatives(node, shapes=True, fullPath=True)[0]}.{attr}"
            cases.append((node, plug, expected))
            if name == "keyed":
                key(plug, (0.0, 10.0))
            elif name.startswith("layered"):
                key(plug, (0.0, 1.0), layer)
            elif name == "through_a_utility":
                util = cmds.createNode("multiplyDivide", name="gain")
                key(f"{util}.input1X", (0.0, 10.0))
                cmds.connectAttr(f"{util}.outputX", plug)
            elif name.startswith("driven"):
                driver = cmds.spaceLocator(name=f"{name}_driver")[0]
                drive(plug, f"{driver}.translateX")
                if "keyed" in name:
                    key(f"{driver}.translateX", (0.0, 10.0))
                else:
                    cmds.setAttr(f"{driver}.translateX", 3.0)
            elif name == "expression_of_time":
                cmds.expression(string=f"{plug} = frame;")
            elif name == "moving":
                key(f"{node}.translateX", (0.0, 5.0))
        for node, plug, expected in cases:
            cmds.currentTime(1)
            first = cmds.getAttr(plug)
            cmds.currentTime(10)
            with self.subTest(node):
                self.assertEqual(cmds.getAttr(plug) != first, expected, "the case moves as named")
                self.assertEqual(self.LS._animated(node), expected)

    def test_a_layer_that_cannot_move_the_value_moves_nothing(self):
        """REGRESSION (2026-12-09): every time curve in a light's history
        counted, so one keyed only on a muted layer, or on a layer whose
        weight is 0 and unkeyed, was logged animated while it held still. A
        layer counts while it can move the value: not muted, its weight not
        0 or keyed."""
        cases = []
        for name, expected in (("muted", False), ("weightless", False), ("weight_keyed", True), ("layered", True)):
            node = self.light("pointLight", name=name)
            plug = f"{cmds.listRelatives(node, shapes=True, fullPath=True)[0]}.intensity"
            layer = cmds.animLayer(f"{name}_layer")
            cmds.animLayer(layer, edit=True, attribute=plug)
            for frame, value in ((1, 0.0), (10, 5.0)):
                cmds.setKeyframe(plug, time=frame, value=value, animLayer=layer)
            if name == "muted":
                cmds.animLayer(layer, edit=True, mute=True)
            elif name.startswith("weight"):
                cmds.animLayer(layer, edit=True, weight=0.0)
            if name == "weight_keyed":
                for frame, value in ((1, 0.0), (10, 1.0)):
                    cmds.setKeyframe(layer, attribute="weight", time=frame, value=value)
            cases.append((node, plug, expected))
        for node, plug, expected in cases:
            cmds.currentTime(1)
            first = cmds.getAttr(plug)
            cmds.currentTime(10)
            with self.subTest(node):
                self.assertEqual(cmds.getAttr(plug) != first, expected, "the case moves as named")
                self.assertEqual(self.LS._animated(node), expected)


if __name__ == "__main__":
    unittest.main()
