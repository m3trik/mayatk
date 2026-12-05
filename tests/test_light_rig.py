# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk.light_utils.light_rig -- save, manage, swap and restore named light rigs."""

import json
import math
import os
import unittest
from pathlib import Path

import maya.cmds as cmds
import pythontk as ptk

from base_test import MayaTkTestCase


def _arnold_loadable() -> bool:
    """True when mtoa loads, so Arnold light types and attributes are registered."""
    try:
        if not cmds.pluginInfo("mtoa", q=True, loaded=True):
            cmds.loadPlugin("mtoa")
        return bool(cmds.pluginInfo("mtoa", q=True, loaded=True))
    except Exception:
        return False


# A 1x1 PNG, so a gobo's texture is a real file.
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c4944415408d763f8ffff3f0005fe02fea7d6a0f90000000049454e44ae426082"
)

#: A Maya point or spot light of intensity 1 is 4e-4 nits (the factor table).
_SPOT_NITS = 4e-4
#: The two library rigs' shapes, private names replaced (pythontk's fixtures).
_RIGS = Path(ptk.__file__).resolve().parents[1] / "tests" / "fixtures" / "light_rigs"


def _sphere(name, translate=(0.0, 0.0, 0.0), **values):
    """A version 2 point light at *translate* (meters)."""
    return dict(
        {"name": name, "type": "SphereLight", "normalize": True, "translate": list(translate)},
        **values,
    )


def _rig(*lights, **sections):
    return dict({"version": 2, "group": "TEST_RIG", "lights": list(lights)}, **sections)


def _v1_maya() -> dict:
    """The version 1 upgrade's Maya maps (``light_rig_v1.json``, beside the payload)."""
    import sys

    here = Path(sys.modules[ptk.LightRigPayload.__module__].__file__)
    data = json.loads(here.with_name("light_rig_v1.json").read_text(encoding="utf-8"))
    return data["hosts"]["maya"]


def _emits(rotate_xyz):
    """Where a light turned by *rotate_xyz* emits: its local -Z."""
    m = ptk.Quaternion.to_matrix(ptk.Quaternion.from_euler("xyz", rotate_xyz))
    return [-row[2] for row in m]


class TestLightRigPayload(unittest.TestCase):
    """The scene-free half: the binding's tables, the door, and comparing two rigs."""

    @classmethod
    def setUpClass(cls):
        from mayatk.light_utils.light_rig import LightRig, MayaLightRigHost

        cls.LightRig = LightRig
        cls.Host = MayaLightRigHost

    def test_the_override_vocabulary_is_pythontks(self):
        """A light is a statement (Maya's light statement adapter builds it);
        the binding maps only what an override may name."""
        self.assertEqual(set(self.LightRig.FRIENDLY), set(ptk.LightRigLight.SETTINGS))
        for name in ("HOST_TYPES", "TYPES", "KELVIN_ATTRS", "NOTES"):
            self.assertFalse(hasattr(self.LightRig, name), name)
        for name in ("defaults", "gobo_filter"):
            self.assertFalse(hasattr(self.Host, name), name)
        self.assertIsInstance(self.LightRig.HOST, ptk.LightRigHost)

    def test_a_fixture_lights_the_room_one_way_at_a_time(self):
        """A fixture's mode is plain overrides on its meshes and lamps; what
        the rig names outright wins over the mode's."""
        fixture = {"name": "PANELS", "meshes": ["PANEL_MESH"], "lamps": {"PANEL_LAMP": 4.0}}
        seen = lambda mode, **rig: self.LightRig.normalize(  # noqa: E731
            dict({"version": 2, "lights": [], "fixtures": [dict(fixture, mode=mode)]}, **rig)
        )["existing"]
        vis = ("aiVisibleInDiffuseReflection", "aiVisibleInDiffuseTransmission")
        glow, emissive, lamp = seen("glow"), seen("emissive"), seen("lamp")
        self.assertEqual([glow["PANEL_MESH"][a] for a in vis], [False, False])
        self.assertEqual([emissive["PANEL_MESH"][a] for a in vis], [True, True])
        self.assertEqual([lamp["PANEL_MESH"][a] for a in vis], [False, False])
        self.assertEqual(
            [glow["PANEL_LAMP"], emissive["PANEL_LAMP"], lamp["PANEL_LAMP"]],
            [{"intensity": 0.0}, {"intensity": 0.0}, {"intensity": 4.0}],
        )
        named = seen("lamp", existing={"PANEL_LAMP": {"intensity": 2.5}})
        self.assertEqual(named["PANEL_LAMP"], {"intensity": 2.5})
        with self.assertRaises(ValueError):
            seen("lit")
        self.assertEqual(set(self.LightRig.FIXTURE_MODES), set(ptk.LightRigFixture.MODES))

    def test_the_default_library_is_the_one_every_host_shares(self):
        from pythontk.core_utils.user_config import CONFIG_ROOT_ENV_VAR

        temp = ptk.TempArtifacts("mayatk_rig_library_test", policy="scoped")
        self.addCleanup(temp.cleanup, force=True)
        root = str(temp.dir_path())
        prev = os.environ.get(CONFIG_ROOT_ENV_VAR)
        os.environ[CONFIG_ROOT_ENV_VAR] = root
        self.addCleanup(
            lambda: os.environ.pop(CONFIG_ROOT_ENV_VAR, None)
            if prev is None
            else os.environ.__setitem__(CONFIG_ROOT_ENV_VAR, prev)
        )
        self.assertEqual(
            self.LightRig().store.user_dir, ptk.LightRigPayload.library().user_dir
        )

    def test_a_version_1_lookdev_spec_reads_as_version_2(self):
        spec = {
            "lights": [
                {
                    "name": "L",
                    "type": "spot",
                    "pos": [0, 10, 0],
                    "aim": [0, 0, 0],
                    "cone": 30,
                    "exposure": 2,
                    "kelvin_note": 3200,
                    "up": [0, 1, 0],
                }
            ]
        }
        with self.assertRaises(ValueError) as ctx:  # neutral, and no host named
            self.LightRig.normalize(spec)
        self.assertIn('"host": "maya"', str(ctx.exception))
        rig = self.LightRig.normalize(dict(spec, host="maya"))
        (light,) = rig["lights"]
        self.assertEqual(rig["version"], 2)
        self.assertEqual(rig["source"]["host"], "maya")
        self.assertEqual(light["type"], "SphereLight")
        self.assertAlmostEqual(light["shaping:cone:angle"], 15.0)  # a half angle
        self.assertEqual(light["exposure"], 2)
        self.assertEqual(light["translate"], [0.0, 0.1, 0.0])  # meters
        for got, want in zip(_emits(light["rotateXYZ"]), (0, -1, 0)):  # at its aim
            self.assertAlmostEqual(got, want, places=6)

    def test_unknown_light_keys_are_named(self):
        """A version 1 light with a key version 1 does not declare is left
        out of the upgrade and named; a version 2 light with one is refused."""
        with self.assertLogs(self.LightRig.logger, "WARNING") as upgraded:
            normalized = self.LightRig.normalize(
                {"host": "maya", "lights": [{"name": "L_KONUS", "type": "spot", "konus": 30}]},
                name="unknown_key",
            )
        self.assertEqual(normalized["lights"], [])
        self.assertTrue(any("L_KONUS" in line and "konus" in line for line in upgraded.output), upgraded.output)
        with self.assertRaises(ValueError) as ctx:
            self.LightRig.normalize(_rig(_sphere("L", konus=30)))
        self.assertIn("konus", str(ctx.exception))

    def test_a_newer_payload_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            self.LightRig.normalize({"version": 99, "lights": []})
        self.assertIn("99", str(ctx.exception))
        self.assertIn("update mayatk", str(ctx.exception))

    def test_diff_names_what_changed(self):
        a = _rig(_sphere("L1", intensity=1.0))
        b = _rig(_sphere("L1", intensity=2.0), dict(_sphere("L2"), type="DistantLight"))
        b["lights"][1].pop("normalize")
        changes = self.LightRig.diff(a, b)
        self.assertIn("L1: intensity 1 -> 2", changes)
        self.assertIn("+ L2 (DistantLight)", changes)
        self.assertEqual(self.LightRig.diff(a, a), [])

    def test_diff_reads_two_eulers_of_one_orientation_as_the_same(self):
        # Maya queries an aimed light back as another solution of the same rotation (production MOODY rig)
        a = _rig(_sphere("L", rotateXYZ=[135.1, 37.41, -180]))
        b = _rig(_sphere("L", rotateXYZ=[-44.9, 142.59, 0]))
        self.assertEqual(self.LightRig.diff(a, b), [])
        c = _rig(_sphere("L", rotateXYZ=[-44.9, 142.59, 10]))
        self.assertEqual(len(self.LightRig.diff(a, c)), 1)

    def test_diff_ignores_float_noise(self):
        a = _rig(_sphere("L", (0.01, 0.02, 0.03), intensity=4e-4))
        b = _rig(_sphere("L", (0.0100000001, 0.02, 0.03), intensity=4e-4 * (1 + 1e-7)))
        self.assertEqual(self.LightRig.diff(a, b), [])


class TestTheVersion1UpgradeReadsThisBinding(MayaTkTestCase):
    """A version 1 rig upgrades as this binding built it: the upgrade's Maya
    override names are the binding's, and each default it assumes is a fresh
    Maya light's."""

    def test_its_settings_are_the_bindings_override_names(self):
        from mayatk.light_utils.light_rig import LightRig

        self.assertEqual(_v1_maya()["neutral_settings"], LightRig.HOST_SETTINGS)

    @unittest.skipUnless(_arnold_loadable(), "Arnold (mtoa) plugin not available")
    def test_each_default_it_assumes_is_a_fresh_lights(self):
        maya = _v1_maya()
        checked = 0
        for kind in maya["neutral_types"].values():
            if kind == "aiPhotometricLight":
                continue  # refused by the upgrade: its defaults are never read
            shape = cmds.listRelatives(
                cmds.shadingNode(kind, asLight=True), shapes=True, fullPath=True
            )[0]
            for attr, default in maya["inputs"].values():
                if not cmds.attributeQuery(attr, node=shape, exists=True):
                    continue
                value = cmds.getAttr(f"{shape}.{attr}")
                value = list(value[0]) if isinstance(value, list) else value
                with self.subTest(light=kind, attr=attr):
                    if isinstance(default, list):
                        for got, want in zip(value, default):
                            self.assertAlmostEqual(got, want, places=6)
                    else:
                        self.assertAlmostEqual(float(value), float(default), places=6)
                checked += 1
            temperature = cmds.getAttr(f"{shape}.{maya['kelvin']['temperature']}")
            self.assertAlmostEqual(temperature, maya["kelvin"]["default"])
        self.assertGreater(checked, 20)

    @unittest.skipUnless(_arnold_loadable(), "Arnold (mtoa) plugin not available")
    def test_what_it_carries_of_maya_is_what_maya_states(self):
        """The upgrade's ``attrs["maya"]`` is what ``LightStatements`` reads: its
        own attributes on each light type, each left unsaid at its default, and
        the node type where the statement builds another."""
        from mayatk.light_utils.light_statements import LightStatements

        maya = _v1_maya()
        self.assertEqual(maya["node_type"], LightStatements.NODE_TYPE)
        self.assertEqual(
            maya["builds"],
            {k: v for k, v in LightStatements.BUILDS.items() if k != "SphereLight"},
        )
        self.assertEqual(set(maya["unsaid"]), set(maya["neutral_types"].values()) - {"aiPhotometricLight"})
        for kind, unsaid in maya["unsaid"].items():
            shape = cmds.listRelatives(
                cmds.shadingNode(kind, asLight=True), shapes=True, fullPath=True
            )[0]
            held = [a for a in LightStatements.MAYA_ATTRS if cmds.attributeQuery(a, node=shape, exists=True)]
            with self.subTest(light=kind):
                self.assertEqual(sorted(unsaid), sorted(held))
                for attr in held:
                    default = cmds.attributeQuery(attr, node=shape, listDefault=True)
                    if default is None:  # a string: the read leaves "default" unsaid
                        self.assertEqual(unsaid[attr], "default")
                    elif len(default) > 1:
                        self.assertEqual([float(v) for v in unsaid[attr]], [float(v) for v in default])
                    else:
                        self.assertAlmostEqual(float(unsaid[attr]), float(default[0]))


class _SceneCase(MayaTkTestCase):
    """A rig in a fresh scene, its library a temporary store."""

    def setUp(self):
        super().setUp()
        from mayatk.light_utils.light_rig import LightRig

        self.LightRig = LightRig
        self.LightRig._said.clear()
        self.temp = ptk.TempArtifacts("mayatk_light_rig_test", policy="scoped")
        self.dir = str(self.temp.dir_path())
        self.store = ptk.PresetStore(
            "light_rigs", user_dir=os.path.join(self.dir, "rigs")
        )
        self.rig = LightRig(group="TEST_RIG", store=self.store)
        self._aces()

    def tearDown(self):
        self.temp.cleanup(force=True)
        super().tearDown()

    def _aces(self):
        """The scene renders in ACEScg, Maya's default: what a version 1 rig's
        colors are read in (it does not record its own)."""
        found = (
            cmds.colorManagementPrefs(query=True, cmEnabled=True),
            cmds.colorManagementPrefs(query=True, renderingSpaceName=True),
        )
        try:
            cmds.colorManagementPrefs(edit=True, cmEnabled=True)
            cmds.colorManagementPrefs(edit=True, renderingSpaceName="ACEScg")
        except RuntimeError as error:
            self.skipTest(f"no ACEScg rendering space here: {error}")
        self.addCleanup(cmds.colorManagementPrefs, edit=True, cmEnabled=found[0])
        if found[1]:
            self.addCleanup(cmds.colorManagementPrefs, edit=True, renderingSpaceName=found[1])

    def _light(self, kind, name, pos, rot=(0, 0, 0), scale=(1, 1, 1), **attrs):
        tf = cmds.shadingNode(kind, asLight=True)
        tf = cmds.rename(tf, name)
        shape = cmds.listRelatives(tf, shapes=True, fullPath=True)[0]
        cmds.xform(tf, ws=True, t=pos, ro=rot)
        cmds.xform(tf, s=scale)
        for attr, value in attrs.items():
            if isinstance(value, (list, tuple)):
                cmds.setAttr(f"{shape}.{attr}", *value, type="double3")
            else:
                cmds.setAttr(f"{shape}.{attr}", value)
        return tf

    def _shape(self, light, group="TEST_RIG"):
        return cmds.listRelatives(f"{group}|{light}", shapes=True, fullPath=True)[0]


@unittest.skipUnless(_arnold_loadable(), "Arnold (mtoa) plugin not available")
class TestLightRig(_SceneCase):
    """The scene half: capture, apply, swap back, the library."""

    # ------------------------------------------------------------------ helpers
    def _build_rig(self, group="TEST_RIG"):
        lights = [
            self._light(
                "spotLight",
                "L_SPOT",
                (10, 200, 30),
                (-30, 45, 0),
                intensity=4.5,
                color=(1, 0.5, 0.25),
                coneAngle=33,
                penumbraAngle=5,
                dropoff=2,
                aiExposure=3,
            ),
            self._light(
                "pointLight", "L_POINT", (-50, 150, 0), intensity=2, aiRadius=2.0
            ),
            self._light(
                "areaLight",
                "L_AREA",
                (0, 300, 0),
                (-90, 0, 0),
                (60, 30, 1),
                aiSpecular=0,
                aiNormalize=0,
            ),
            self._light(
                "aiAreaLight", "L_AIAREA", (80, 100, -40), aiSpread=0.4, aiExposure=5
            ),
        ]
        return cmds.group(lights, name=group, world=True)

    def _gobo(self, light):
        """An ``aiGobo`` on *light*'s filters, its slide a file texture."""
        png = os.path.join(self.dir, "gobo.png")
        with open(png, "wb") as f:
            f.write(_PNG)
        shape = cmds.listRelatives(light, shapes=True, fullPath=True)[0]
        gobo = cmds.shadingNode("aiGobo", asUtility=True)
        tex = cmds.shadingNode("file", asTexture=True)
        cmds.setAttr(tex + ".fileTextureName", png, type="string")
        cmds.connectAttr(tex + ".outColor", gobo + ".slidemap", force=True)
        cmds.connectAttr(gobo + ".message", shape + ".aiFilters[0]", force=True)
        return gobo, tex

    def _units(self, linear, angle):
        """Switch the scene's working units; the test's end puts back the ones it found."""
        found = (
            cmds.currentUnit(query=True, linear=True),
            cmds.currentUnit(query=True, angle=True),
        )
        self.addCleanup(cmds.currentUnit, linear=found[0], angle=found[1])
        cmds.currentUnit(linear=linear, angle=angle)

    def _placement(self):
        """``{light: (world matrix, cone degrees, aiRadius)}`` for the rig's
        lights, read in Maya's internal units: the same numbers whatever units
        the scene works in."""
        from mayatk.core_utils.units import Units

        out = {}
        for tf in cmds.listRelatives("TEST_RIG", children=True, fullPath=True) or []:
            shape = cmds.listRelatives(tf, shapes=True, fullPath=True)[0]
            cone = radius = None
            if cmds.attributeQuery("coneAngle", node=shape, exists=True):
                cone = Units.angle(cmds.getAttr(shape + ".coneAngle"), "working", "deg")
            if cmds.attributeQuery("aiRadius", node=shape, exists=True):
                radius = cmds.getAttr(shape + ".aiRadius")
            matrix = cmds.xform(tf, query=True, worldSpace=True, matrix=True)
            out[tf.split("|")[-1]] = (matrix, cone, radius)
        return out

    def _assert_same_placement(self, got, want):
        self.assertEqual(sorted(got), sorted(want))
        for name, (matrix, cone, radius) in want.items():
            got_matrix, got_cone, got_radius = got[name]
            for g, w in zip(got_matrix, matrix):
                self.assertAlmostEqual(
                    g, w, places=3, msg=f"{name}: matrix {got_matrix} != {matrix}"
                )
            for g, w, what in ((got_cone, cone, "cone"), (got_radius, radius, "radius")):
                if w is None:
                    self.assertIsNone(g, f"{name}: {what}")
                else:
                    self.assertAlmostEqual(g, w, places=4, msg=f"{name}: {what}")

    # ------------------------------------------------------------------ capture / apply
    def test_capture_round_trips_every_light_type(self):
        self._build_rig()
        placed = self._placement()
        before = self.rig.capture()
        self.assertEqual(
            sorted(light["name"] for light in before["lights"]),
            ["L_AIAREA", "L_AREA", "L_POINT", "L_SPOT"],
        )
        self.rig.remove()
        self.assertFalse(cmds.objExists("TEST_RIG"))
        report = self.rig.apply(before, snapshot=False)
        self.assertEqual(report["notices"], [])
        self.assertEqual(self.LightRig.diff(before, self.rig.capture()), [])
        self._assert_same_placement(self._placement(), placed)
        self.assertEqual(cmds.nodeType(self._shape("L_AIAREA")), "aiAreaLight")

    def test_capture_states_each_light_in_usdlux_terms(self):
        """Each light is Maya's light statement adapter's statement of it, and
        where it stands: meters, +Y up, rotateXYZ (``ptk.LightRigStatement``)."""
        self._build_rig()
        payload = self.rig.capture()
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["source"]["host"], "maya")
        self.assertEqual(payload["source"]["table"], ptk.LightFactors.VERSION)
        self.assertEqual(
            payload["source"]["version"], cmds.pluginInfo("mtoa", query=True, version=True)
        )
        lights = {light["name"]: light for light in payload["lights"]}
        spot = lights["L_SPOT"]
        self.assertEqual(spot["type"], "SphereLight")
        self.assertAlmostEqual(spot["shaping:cone:angle"], 16.5, places=4)
        self.assertAlmostEqual(spot["exposure"], 3.0, places=4)
        self.assertAlmostEqual(spot["intensity"], 4.5 * _SPOT_NITS, places=9)
        for got, want in zip(spot["translate"], (0.1, 2.0, 0.3)):
            self.assertAlmostEqual(got, want, places=6)
        self.assertTrue(
            self.LightRig._same_rotation(spot["rotateXYZ"], 0, [-30, 45, 0], 0, 1e-6),
            spot["rotateXYZ"],
        )
        maya = spot["attrs"]["maya"]
        self.assertEqual((maya["penumbraAngle"], maya["dropoff"]), (5.0, 2.0))
        area = lights["L_AREA"]
        self.assertEqual((area["type"], area["normalize"]), ("RectLight", False))
        self.assertAlmostEqual(area["width"], 1.2, places=6)  # 2 cm by its scale, in meters
        self.assertAlmostEqual(area["height"], 0.6, places=6)
        self.assertEqual(area["specular"], 0.0)
        aiarea = lights["L_AIAREA"]
        self.assertEqual(aiarea["attrs"]["maya"]["nodeType"], "aiAreaLight")
        self.assertAlmostEqual(aiarea["attrs"]["maya"]["aiSpread"], 0.4, places=6)

    def test_a_version_1_lookdev_spec_builds_the_light_it_describes(self):
        report = self.rig.apply(
            {
                "version": 1,
                "host": "maya",
                "group": "TEST_RIG",
                "lights": [
                    {
                        "name": "L_KEY",
                        "type": "spot",
                        "pos": [0, 100, 100],
                        "aim": [0, 0, 0],
                        "cone": 40,
                        "penumbra": 4,
                        "exposure": 12,
                        "intensity": 2,
                        "color": [1, 0.8, 0.6],
                        "radius": 1,
                        "kelvin_note": 3200,
                    }
                ],
            },
            snapshot=False,
        )
        self.assertIn("version 1 to 2", report["notices"][0])
        shape = self._shape("L_KEY")
        self.assertEqual(cmds.nodeType(shape), "spotLight")
        self.assertAlmostEqual(cmds.getAttr(shape + ".coneAngle"), 40, places=4)
        self.assertAlmostEqual(cmds.getAttr(shape + ".penumbraAngle"), 4, places=4)
        self.assertAlmostEqual(cmds.getAttr(shape + ".aiExposure"), 12, places=4)
        self.assertAlmostEqual(cmds.getAttr(shape + ".intensity"), 2, places=4)
        self.assertAlmostEqual(cmds.getAttr(shape + ".aiRadius"), 1, places=4)
        for got, want in zip(cmds.getAttr(shape + ".color")[0], (1, 0.8, 0.6)):
            self.assertAlmostEqual(got, want, places=4)  # read in ACEScg, set in ACEScg
        m = cmds.xform("TEST_RIG|L_KEY", q=True, ws=True, matrix=True)
        forward = (-m[8], -m[9], -m[10])  # a Maya light shines down its -Z
        for got, want in zip(forward, (0, -1 / math.sqrt(2), -1 / math.sqrt(2))):
            self.assertAlmostEqual(got, want, places=3)

    def test_a_gobo_is_said_and_left_out(self):
        """A version 2 light holds no filter: a save names the light whose
        gobo it leaves out, and a version 1 rig with one upgrades without it,
        naming it with its cure."""
        tf = self._light("spotLight", "L_GOBO", (0, 100, 0), (-90, 0, 0))
        cmds.group(tf, name="TEST_RIG", world=True)
        self._gobo("TEST_RIG|L_GOBO")
        with self.assertLogs(self.LightRig.logger, "WARNING") as said:
            self.rig.save("G")
        self.assertTrue(
            any("L_GOBO" in line and "aiGobo" in line for line in said.output), said.output
        )
        (light,) = self.store.load("G")["lights"]
        self.assertNotIn("filters", light)
        with self.assertLogs(self.LightRig.logger, "WARNING") as upgraded:
            normalized = self.LightRig.normalize(
                {
                    "version": 1,
                    "host": "maya",
                    "lights": [
                        {"name": "L_PATTERN", "type": "spot", "gobo": "C:/g.png"},
                        {"name": "L_KEY", "type": "point"},
                    ],
                },
                name="gobo_left_out",
            )
        self.assertEqual([light["name"] for light in normalized["lights"]], ["L_KEY"])
        self.assertTrue(
            any("L_PATTERN" in line and "gobo" in line for line in upgraded.output), upgraded.output
        )

    def test_replacing_a_rig_leaves_no_orphaned_filters(self):
        """A rig built by version 1 may hold a gobo: replacing it takes its
        filter and texture too."""
        tf = self._light("spotLight", "L_GOBO", (0, 100, 0))
        cmds.group(tf, name="TEST_RIG", world=True)
        gobo, tex = self._gobo("TEST_RIG|L_GOBO")
        self.rig.apply(_rig(), snapshot=False)
        self.assertFalse(cmds.objExists(gobo))
        self.assertFalse(cmds.objExists(tex))

    def test_an_override_wins_over_a_connection_and_swap_back_reconnects_it(self):
        """Portable: a scene may drive what a rig sets (an office's emission
        from its texture's alpha, where the rig was baked with it off). The
        override breaks the connection -- reported -- and swap back and undo
        restore it."""
        mat = cmds.shadingNode("blinn", asShader=True, name="TEST_MAT")
        driver = cmds.shadingNode("multiplyDivide", asUtility=True)
        cmds.connectAttr(driver + ".outputX", mat + ".eccentricity")
        cmds.connectAttr(driver + ".output", mat + ".color")  # a whole compound
        cmds.setAttr(mat + ".reflectivity", lock=True)
        rig = _rig(
            materials={
                "TEST_MAT": {
                    "eccentricity": 0.9,
                    "specularRollOff": 0.2,
                    "reflectivity": 0.1,
                    "color": [0.25, 0.5, 0.75],
                }
            },
        )
        report = self.rig.apply(rig)
        self.assertFalse(
            cmds.listConnections(mat + ".eccentricity", source=True, destination=False)
        )
        self.assertAlmostEqual(cmds.getAttr(mat + ".eccentricity"), 0.9, places=5)
        self.assertAlmostEqual(cmds.getAttr(mat + ".specularRollOff"), 0.2, places=5)
        self.assertFalse(cmds.listConnections(mat + ".color", source=True, destination=False))
        self.assertEqual([round(v, 4) for v in cmds.getAttr(mat + ".color")[0]], [0.25, 0.5, 0.75])
        self.assertTrue(
            any(driver in line and "TEST_MAT.eccentricity" in line for line in report["disconnected"]),
            report,
        )
        self.assertTrue(  # a locked plug is still the scene's
            any("TEST_MAT.reflectivity" in line for line in report["skipped"]), report
        )
        self.rig.swap_back()
        self.assertEqual(
            cmds.listConnections(mat + ".eccentricity", source=True, destination=False),
            [driver],
        )
        self.assertEqual(
            cmds.listConnections(mat + ".color", source=True, destination=False, plugs=True),
            [driver + ".output"],
        )
        self.rig.apply(rig)  # and undo puts it back too
        cmds.undo()
        self.assertEqual(
            cmds.listConnections(mat + ".eccentricity", source=True, destination=False),
            [driver],
        )

    def _bridged_panel(self):
        """A standardSurface panel glowing from its emissive map, and its Arnold bridge."""
        from mayatk.mat_utils.arnold_bridge import ArnoldBridge

        path = os.path.join(self.dir, "panel_Emissive.png")
        with open(path, "wb") as f:
            f.write(_PNG)
        mat = cmds.shadingNode("standardSurface", asShader=True, name="PANEL_MAT")
        tex = cmds.shadingNode("file", asTexture=True, name="panel_emissive_file")
        cmds.setAttr(tex + ".fileTextureName", path, type="string")
        cmds.connectAttr(tex + ".outColor", mat + ".emissionColor")
        cmds.setAttr(mat + ".emission", 0.5)
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="PANEL_SG")
        cmds.connectAttr(mat + ".outColor", sg + ".surfaceShader")
        cmds.sets(cmds.polyCube(name="panel_geo")[0], edit=True, forceElement=sg)
        (bridge,) = ArnoldBridge().add(materials=mat)
        return mat, bridge

    def test_an_override_on_a_bridges_emission_lands_on_its_material(self):
        """The export ships the material and the bridge renders it through the
        link: set on the bridge, a rig set the bake apart from the deliverable
        (2026-10-18: a MOODY room baked its panels lit and shipped them dark)."""
        mat, bridge = self._bridged_panel()
        rig = _rig(materials={bridge: {"emission": 2.0}})
        report = self.rig.apply(rig)
        self.assertAlmostEqual(cmds.getAttr(mat + ".emission"), 2.0, places=5)
        self.assertTrue(  # the bridge still follows its map, and its map its material
            cmds.listConnections(bridge + ".emission", source=True, destination=False)
        )
        self.assertFalse(report["disconnected"], report)
        self.assertEqual(self.rig.compare(rig), [])
        self.rig.swap_back()
        self.assertAlmostEqual(cmds.getAttr(mat + ".emission"), 0.5, places=5)

    def test_a_bridge_override_yields_to_its_materials_own(self):
        mat, bridge = self._bridged_panel()
        rig = _rig(materials={mat: {"emission": 0.75}, bridge: {"emission": 0.0}})
        report = self.rig.apply(rig)
        self.assertAlmostEqual(cmds.getAttr(mat + ".emission"), 0.75, places=5)
        self.assertTrue(
            any(line.startswith(bridge) and "0.75" in line for line in report["skipped"]),
            report,
        )
        self.assertEqual(self.rig.compare(rig), [])  # no phantom difference after

    def test_a_compound_with_a_driven_child_is_left_alone_and_the_apply_goes_on(self):
        """A color whose red channel alone is driven: setting the color would
        fail, so the override is reported and the rest of the rig applies."""
        mat = cmds.shadingNode("blinn", asShader=True, name="TEST_MAT")
        driver = cmds.shadingNode("multiplyDivide", asUtility=True)
        cmds.connectAttr(driver + ".outputX", mat + ".colorR")
        report = self.rig.apply(
            _rig(materials={"TEST_MAT": {"color": [0.5, 0.5, 0.5], "eccentricity": 0.7}})
        )
        self.assertTrue(any("TEST_MAT.color" in line for line in report["skipped"]), report)
        self.assertEqual(
            cmds.listConnections(mat + ".colorR", source=True, destination=False), [driver]
        )
        self.assertAlmostEqual(cmds.getAttr(mat + ".eccentricity"), 0.7, places=5)

    def test_a_rig_of_overrides_alone_upgrades_with_no_host(self):
        """A version 1 rig with no lights names no host and needs none."""
        office = self._light("pointLight", "OFFICE_LIGHT", (0, 250, 0), intensity=5)
        report = self.rig.apply(
            {"version": 1, "group": "TEST_RIG", "lights": [], "existing": {"OFFICE_LIGHT": {"intensity": 0}}}
        )
        self.assertIn("no lights", report["notices"][0])
        shape = cmds.listRelatives(office, shapes=True, fullPath=True)[0]
        self.assertEqual(cmds.getAttr(shape + ".intensity"), 0)

    def test_a_rig_stays_where_its_group_lives(self):
        # a scene keeps its rig under a group the exporter skips (TEMP): a swap must not move it out
        cmds.group(empty=True, name="TEMP", world=True)
        self._build_rig()
        cmds.parent("TEST_RIG", "TEMP")
        self.rig.apply(_rig(_sphere("L_B", (0, 0.05, 0))), snapshot=False)
        self.assertEqual(cmds.ls("TEST_RIG", long=True), ["|TEMP|TEST_RIG"])
        self.assertAlmostEqual(
            cmds.xform("|TEMP|TEST_RIG|L_B", q=True, ws=True, t=True)[1], 5, places=4
        )

    def test_one_undo_reverts_a_swap(self):
        self._build_rig()
        before = self.rig.capture()
        cmds.undoInfo(state=True, infinity=True)
        cmds.flushUndo()
        self.rig.apply(_rig(_sphere("L_B")), snapshot=False)
        cmds.undo()
        self.assertEqual(self.LightRig.diff(before, self.rig.capture()), [])

    def test_compare_finds_nothing_in_the_rig_just_applied(self):
        office = self._light("pointLight", "OFFICE_LIGHT", (0, 250, 0), intensity=5)
        rig = {
            "version": 1,
            "host": "maya",
            "group": "TEST_RIG",
            "existing": {"OFFICE_LIGHT": {"intensity": 0}},
            "lights": [
                {
                    "name": "L_KEY",
                    "type": "spot",
                    "pos": [0, 100, 100],
                    "aim": [0, 0, 0],
                    "cone": 40,
                    "penumbra": 0,
                    "intensity": 1,
                    "color": [1, 1, 1],
                    "exposure": 12,
                }
            ],
        }  # penumbra, intensity, color: Maya's defaults
        self.rig.apply(rig, snapshot=False)
        self.assertEqual(self.rig.compare(rig), [])
        cmds.setAttr(self._shape("L_KEY") + ".coneAngle", 25)
        cmds.setAttr(
            cmds.listRelatives(office, shapes=True, fullPath=True)[0] + ".intensity", 2
        )
        changes = self.rig.compare(rig)
        self.assertIn("L_KEY: shaping:cone:angle 12.5 -> 20", changes)
        self.assertTrue(any("OFFICE_LIGHT.intensity" in c for c in changes), changes)
        self.assertEqual(len(changes), 2, changes)

    # ------------------------------------------------------------------ units and axes
    def test_a_rig_saved_in_centimetres_lands_in_place_in_a_metre_scene(self):
        """A light stands in meters and turns in degrees whatever the scene
        works in (``ptk.LightRigStatement``): every light lands where it was
        saved, at its cone and radius, and the scene keeps its own units
        (2026-10-19: positions rode the working unit, 100x off in a meter
        scene, while ``aiRadius`` -- a plain float, always cm -- stayed right)."""
        self._build_rig()
        placed = self._placement()
        self.rig.save("A")
        self.rig.remove()
        self._units("m", "rad")
        self.rig.apply("A")
        self._assert_same_placement(self._placement(), placed)
        self.assertEqual(self.LightRig.diff(self.rig.load("A"), self.rig.capture()), [])
        self.assertEqual(self.rig.compare("A"), [])
        self.assertEqual(self.rig.applied(), ("A", False))
        self.assertEqual(
            (
                cmds.currentUnit(query=True, linear=True),
                cmds.currentUnit(query=True, angle=True),
            ),
            ("m", "rad"),
        )

    def test_a_rig_saved_in_a_metre_scene_is_meters_and_degrees(self):
        self._build_rig()  # L_SPOT at (10, 200, 30) cm, rotated (-30, 45, 0), cone 33
        placed = self._placement()
        self._units("m", "rad")
        self.rig.save("A")
        spot = next(
            light for light in self.rig.load("A")["lights"] if light["name"] == "L_SPOT"
        )
        for got, want in zip(spot["translate"], (0.1, 2.0, 0.3)):
            self.assertAlmostEqual(got, want, places=5)
        self.assertTrue(
            self.LightRig._same_rotation(spot["rotateXYZ"], 0, [-30, 45, 0], 0, 1e-5),
            spot["rotateXYZ"],
        )
        self.assertAlmostEqual(spot["shaping:cone:angle"], 16.5, places=3)
        self.rig.remove()
        self._units("cm", "deg")
        self.rig.apply("A")
        self._assert_same_placement(self._placement(), placed)

    def test_a_rig_saved_y_up_lands_in_place_in_a_z_up_scene(self):
        """+Y up is the rig's, whatever the scene's up axis: a light saved
        2 m above the floor is 2 m above it in a Z-up scene, emitting down."""
        self.rig.apply(
            _rig(_sphere("L_UP", (0.1, 2.0, 0.3), rotateXYZ=[-90.0, 0.0, 0.0])),
            snapshot=False,
        )
        saved = self.rig.capture()
        self.rig.remove()
        self.addCleanup(cmds.upAxis, axis="y", rotateView=True)
        cmds.upAxis(axis="z", rotateView=True)
        self.rig.apply(saved, snapshot=False)
        m = cmds.xform("TEST_RIG|L_UP", q=True, ws=True, matrix=True)
        for got, want in zip(m[12:15], (10.0, -30.0, 200.0)):  # cm, Z up
            self.assertAlmostEqual(got, want, places=3)
        for got, want in zip((-m[8], -m[9], -m[10]), (0.0, 0.0, -1.0)):  # down
            self.assertAlmostEqual(got, want, places=5)
        self.assertEqual(self.LightRig.diff(saved, self.rig.capture()), [])

    def test_swap_back_reconnects_a_driver_as_the_scene_made_it(self):
        """An override is centimeters, but a driver it took over is
        reconnected in the scene's own units: Maya sizes the unit conversion
        it inserts from the working unit at connect time, so a link made in a
        meter scene and put back under centimeters would come back 100x off."""
        self._units("m", "deg")
        lamp = self._light("pointLight", "OFFICE_LIGHT", (0, 0, 0))
        driver = cmds.shadingNode("multiplyDivide", asUtility=True)
        cmds.setAttr(driver + ".input1X", 2.5)  # meters, through a unit conversion
        cmds.connectAttr(driver + ".outputX", lamp + ".translateY")

        def height():  # internal centimeters
            return cmds.xform(lamp, query=True, worldSpace=True, matrix=True)[13]

        self.assertAlmostEqual(height(), 250.0, places=3)
        report = self.rig.apply(_rig(existing={"OFFICE_LIGHT": {"translateY": 120}}))
        self.assertTrue(report["disconnected"], report)
        self.assertAlmostEqual(height(), 120.0, places=3)  # the rig's centimeters
        self.rig.swap_back()
        self.assertEqual(
            cmds.listConnections(
                lamp + ".translateY",
                source=True,
                destination=False,
                skipConversionNodes=True,
            ),
            [driver],
        )
        self.assertAlmostEqual(height(), 250.0, places=3)

    # ------------------------------------------------------------------ swap / restore
    def test_apply_replaces_the_rig_and_swap_back_returns_to_it(self):
        self._build_rig()
        self.rig.save("A")
        a = self.rig.capture()
        self.rig.apply(_rig(_sphere("L_B", (0, 0.5, 0), intensity=7 * _SPOT_NITS)))
        self.assertEqual(
            [light["name"] for light in self.rig.capture()["lights"]], ["L_B"]
        )
        self.assertAlmostEqual(cmds.getAttr(self._shape("L_B") + ".intensity"), 7, places=4)
        self.assertFalse(cmds.objExists("L_SPOT"))
        self.rig.swap_back()
        self.assertEqual(self.LightRig.diff(a, self.rig.capture()), [])
        self.assertEqual(self.rig.applied(), ("A", False))
        self.rig.swap_back()  # a toggle: back to B
        self.assertEqual(
            [light["name"] for light in self.rig.capture()["lights"]], ["L_B"]
        )

    def test_swap_back_restores_what_a_rig_overrode(self):
        office = self._light("pointLight", "OFFICE_LIGHT", (0, 250, 0), intensity=5)
        shape = cmds.listRelatives(office, shapes=True, fullPath=True)[0]
        self.rig.apply(_rig(existing={"OFFICE_LIGHT": {"intensity": 0}}))
        self.assertEqual(cmds.getAttr(shape + ".intensity"), 0)
        self.rig.swap_back()
        self.assertAlmostEqual(cmds.getAttr(shape + ".intensity"), 5, places=5)
        self.assertTrue(
            cmds.objExists("OFFICE_LIGHT")
        )  # a rig never deletes a light it does not own

    def test_a_fixtures_mode_lands_and_swap_back_returns_the_last(self):
        mesh = cmds.polyPlane(name="PANEL_MESH")[0]
        mesh_shape = cmds.listRelatives(mesh, shapes=True, fullPath=True)[0]
        lamp = self._light("areaLight", "PANEL_LAMP", (0, 280, 0), intensity=1)
        lamp_shape = cmds.listRelatives(lamp, shapes=True, fullPath=True)[0]

        def rig(mode):
            return _rig(
                fixtures=[{"name": "PANELS", "mode": mode, "meshes": [mesh], "lamps": {lamp: 6.0}}]
            )

        self.rig.apply(rig("lamp"))
        self.assertFalse(cmds.getAttr(mesh_shape + ".aiVisibleInDiffuseReflection"))
        self.assertAlmostEqual(cmds.getAttr(lamp_shape + ".intensity"), 6.0, places=5)
        self.rig.apply(rig("emissive"))
        self.assertTrue(cmds.getAttr(mesh_shape + ".aiVisibleInDiffuseReflection"))
        self.assertTrue(cmds.getAttr(mesh_shape + ".aiVisibleInDiffuseTransmission"))
        self.assertEqual(cmds.getAttr(lamp_shape + ".intensity"), 0)
        self.assertEqual(self.rig.compare(rig("emissive")), [])  # nothing left to change
        self.rig.swap_back()  # to the lamp mode
        self.assertFalse(cmds.getAttr(mesh_shape + ".aiVisibleInDiffuseReflection"))
        self.assertAlmostEqual(cmds.getAttr(lamp_shape + ".intensity"), 6.0, places=5)

    def test_swap_back_with_nothing_to_return_to_says_so(self):
        with self.assertRaises(LookupError):
            self.rig.swap_back()

    def test_applied_names_the_rig_and_notices_an_edit(self):
        self._build_rig()
        self.rig.save("A")
        self.rig.remove()
        self.assertEqual(self.rig.applied(), (None, False))
        self.rig.apply("A")
        self.assertEqual(self.rig.applied(), ("A", False))
        cmds.setAttr(self._shape("L_POINT") + ".intensity", 9)
        self.assertEqual(self.rig.applied(), ("A", True))

    # ------------------------------------------------------------------ library
    def test_the_library_saves_lists_renames_locks_and_deletes(self):
        self._build_rig()
        self.rig.save("moody", description="first cut")
        self.assertEqual(self.rig.names(), ["moody"])
        self.assertEqual(self.store.info("moody").get("description"), "first cut")
        self.assertEqual(
            self.LightRig.diff(self.rig.load("moody"), self.rig.capture()), []
        )
        self.assertTrue(self.rig.rename("moody", "moody_v2"))
        self.assertEqual(self.rig.names(), ["moody_v2"])
        self.store.set_info("moody_v2", read_only=True)
        with self.assertRaises(PermissionError):
            self.rig.save("moody_v2")
        self.store.set_info("moody_v2", read_only=None)
        self.assertTrue(self.rig.delete("moody_v2"))
        self.assertEqual(self.rig.names(), [])

    def test_a_saved_rig_is_version_2_naming_its_reader(self):
        self._build_rig()
        self.rig.save("A")
        saved = self.store.load("A")
        self.assertEqual(saved["version"], 2)
        self.assertEqual(
            saved["source"],
            {
                "host": "maya",
                "version": cmds.pluginInfo("mtoa", query=True, version=True),
                "table": ptk.LightFactors.VERSION,
            },
        )
        for light in saved["lights"]:
            checked = ptk.LightRigStatement.validate(light)
            self.assertEqual((checked.errors, checked.warnings), ([], []), light["name"])

    def test_a_version_1_library_rig_applies_and_saves_as_version_2(self):
        """A rig the library holds from before stays usable: it is read as
        version 2 at the door, its notice said once, and it becomes version 2
        when it is saved."""
        v1 = json.loads((_RIGS / "v1_rigs.json").read_text(encoding="utf-8"))["first_host"]
        self.store.save("old", v1)
        with self.assertLogs(self.LightRig.logger, "WARNING") as said:
            report = self.rig.apply("old")
            self.rig.compare("old")
        self.assertEqual(len([o for o in said.output if "version 1 to 2" in o]), 1)
        self.assertIn("version 1 to 2", report["notices"][0])
        self.assertEqual(self.store.load("old")["version"], 1)  # the file as it was
        self.assertEqual(self.rig.compare("old"), [])
        self.rig.save("old", group=v1["group"])
        self.assertEqual(self.store.load("old")["version"], 2)
        self.assertEqual(self.rig.applied(v1["group"]), ("old", False))

    def test_saving_over_the_applied_rig_records_its_lineage(self):
        self._build_rig()
        self.rig.save("A")
        cmds.setAttr(self._shape("L_POINT") + ".intensity", 9)
        self.rig.save("B")
        self.assertEqual(self.store.info("B").get("parent"), "A")
        self.assertEqual(self.rig.applied(), ("B", False))

    def test_a_rig_group_carries_no_rig_state(self):
        # a node attribute rides every FBX as a user property: the state lives in the scene record
        self._build_rig()
        self.rig.save("A")
        self.rig.apply(_rig(_sphere("L_B")))
        self.assertIsNone(cmds.listAttr("TEST_RIG", userDefined=True))
        self.assertEqual(self.rig.applied(), (None, False))
        self.rig.swap_back()
        self.assertIsNone(cmds.listAttr("TEST_RIG", userDefined=True))
        self.assertEqual(self.rig.applied(), ("A", False))

    def test_a_lights_user_attributes_ride_with_it(self):
        tf = self._light("pointLight", "L_TAGGED", (0, 100, 0))
        shape = cmds.listRelatives(tf, shapes=True, fullPath=True)[0]
        cmds.addAttr(shape, longName="geoLightSource", dataType="string")
        cmds.setAttr(shape + ".geoLightSource", "LAMP_A", type="string")
        cmds.group(tf, name="TEST_RIG", world=True)
        saved = self.rig.capture()
        self.assertEqual(
            saved["lights"][0]["user_attrs"],
            {"geoLightSource": {"type": "string", "value": "LAMP_A"}},
        )
        self.rig.remove()
        self.rig.apply(saved, snapshot=False)
        self.assertEqual(cmds.getAttr(self._shape("L_TAGGED") + ".geoLightSource"), "LAMP_A")

    def test_another_hosts_user_attributes_build_by_their_value(self):
        """Blender spells a user attribute's type as Python does (int, str):
        Maya builds it as the attribute its value is."""
        user = {
            "count": {"type": "int", "value": 3},
            "label": {"type": "str", "value": "LAMP_B"},
            "gain": {"type": "float", "value": 0.5},
            "on": {"type": "bool", "value": True},
        }
        self.rig.apply(_rig(_sphere("L_BLENDER", user_attrs=user)), snapshot=False)
        shape = self._shape("L_BLENDER")
        for attr, spec in user.items():
            with self.subTest(attr=attr):
                self.assertEqual(cmds.getAttr(f"{shape}.{attr}"), spec["value"])

    def test_a_swap_adds_nothing_to_the_library(self):
        self._build_rig()
        self.rig.save("A")
        self.rig.apply(_rig())
        self.rig.swap_back()
        self.assertEqual(self.store.list(), ["A"])

    def test_swap_back_belongs_to_its_scene(self):
        self._build_rig()
        self.rig.apply(_rig())
        cmds.file(new=True, force=True)
        with self.assertRaises(LookupError):
            self.rig.swap_back()

    def test_one_undo_restores_the_rig_the_scene_records(self):
        self._build_rig()
        self.rig.save("A")
        cmds.undoInfo(state=True, infinity=True)
        cmds.flushUndo()
        self.rig.apply(_rig(_sphere("L_B")))
        cmds.undo()
        self.assertEqual(self.rig.applied(), ("A", False))

    def test_a_saved_rig_keeps_the_overrides_and_viewer_settings_it_was_applied_with(
        self,
    ):
        office = self._light("pointLight", "OFFICE_LIGHT", (0, 250, 0), intensity=5)
        self.rig.apply(
            _rig(
                _sphere("L_B"),
                existing={"OFFICE_LIGHT": {"intensity": 0}},
                viewer={"panel_glow": 0.3},
            ),
            snapshot=False,
        )
        cmds.setAttr(
            cmds.listRelatives(office, shapes=True, fullPath=True)[0] + ".intensity",
            0.5,
        )  # a hand edit is kept
        self.rig.save("C")
        saved = self.rig.load("C")
        self.assertAlmostEqual(
            saved["existing"]["OFFICE_LIGHT"]["intensity"], 0.5, places=5
        )
        self.assertEqual(saved["viewer"], {"panel_glow": 0.3})


@unittest.skipUnless(_arnold_loadable(), "Arnold (mtoa) plugin not available")
class TestTheLibraryRigsRebuildAsVersion2(_SceneCase):
    """Each library rig's shape, applied as version 1 built it, is the light its
    version 2 rebuild is, within 5 percent.

    Measured on the host's values through the light factor table: each light,
    as version 1 built it (its neutral spelling mapped onto Maya by
    ``light_rig_v1.json``'s tables, as ``mtk.LightRig`` did) and as the version
    2 door rebuilds it, is read by Maya's light statement adapter, and the two
    are compared by what reaches the room -- each channel of intensity times
    2 to the exposure times color (times the area where normalize is off) --
    and by where it stands, where it emits and its cone. The table is the
    renderer's own measurement (a white card, within 0.03 percent), so this
    holds the render's agreement without a render's noise or license.
    """

    TOLERANCE = 0.05

    def _build_v1(self, light, group):
        """*light* (version 1, neutral spelling) built as version 1's ``mtk.LightRig`` built it."""
        from mayatk.core_utils.units import Units

        maya = _v1_maya()
        kind = maya["neutral_types"].get(light["type"], light["type"])
        made = cmds.shadingNode(kind, asLight=True)
        tf = cmds.rename(
            made if cmds.nodeType(made) == "transform" else cmds.listRelatives(made, parent=True)[0],
            light["name"],
        )
        tf = cmds.ls(cmds.parent(tf, group)[0], long=True)[0]  # the v2 rebuild shares its name
        shape = cmds.listRelatives(tf, shapes=True, fullPath=True)[0]
        rot = light.get("rot")
        if rot is None and light.get("aim"):
            rot = ptk.LightRig.aim_rotation(light["pos"], light["aim"])
        with Units.working_as("cm", "deg"):
            cmds.xform(tf, worldSpace=True, translation=light.get("pos") or (0, 0, 0))
            if rot:
                cmds.xform(tf, worldSpace=True, rotation=rot)
            if light.get("scale"):
                cmds.xform(tf, scale=light["scale"])
            attrs = dict(light.get("attrs") or {})
            for setting, attr in maya["neutral_settings"].items():
                if setting in light:
                    attrs[attr] = light[setting]
            for attr, value in attrs.items():
                if isinstance(value, (list, tuple)):
                    cmds.setAttr(f"{shape}.{attr}", *value, type="double3")
                else:
                    cmds.setAttr(f"{shape}.{attr}", value)
        return tf

    @staticmethod
    def _reach(statement):
        """What reaches the room, per channel: intensity * 2^exposure * color,
        times the area where normalize is off (a size's own power)."""
        s = ptk.LightStatement.resolved(statement)
        scale = float(s["intensity"]) * 2.0 ** float(s["exposure"])
        if not s["normalize"]:
            if s["type"] == "RectLight":
                scale *= float(s["width"]) * float(s["height"])
            elif s["type"] == "DiskLight":
                scale *= math.pi * float(s["radius"]) ** 2
        return [scale * float(c) for c in s["color"]]

    def _worst(self, a, b, tf_a, tf_b):
        """The largest relative difference between two lights' measures."""
        reach_a, reach_b = self._reach(a), self._reach(b)
        peak = max(max(abs(v) for v in reach_a), 1e-30)
        worst = max(abs(x - y) / peak for x, y in zip(reach_a, reach_b))
        ma = cmds.xform(tf_a, q=True, ws=True, matrix=True)
        mb = cmds.xform(tf_b, q=True, ws=True, matrix=True)
        where = math.dist(ma[12:15], mb[12:15]) / max(1.0, math.dist(ma[12:15], (0, 0, 0)))
        za = [-v for v in ma[8:11]]
        zb = [-v for v in mb[8:11]]
        na = math.sqrt(sum(v * v for v in za)) or 1.0
        nb = math.sqrt(sum(v * v for v in zb)) or 1.0
        facing = 1.0 - sum(x * y for x, y in zip(za, zb)) / (na * nb)
        cone = 0.0
        if "shaping:cone:angle" in a or "shaping:cone:angle" in b:
            ca = float(a.get("shaping:cone:angle", 90.0))
            cb = float(b.get("shaping:cone:angle", 90.0))
            cone = abs(ca - cb) / max(ca, cb)
        size = 0.0
        for key in ("width", "height", "radius"):
            if key in a and key in b and max(a[key], b[key]) > 0:
                size = max(size, abs(a[key] - b[key]) / max(a[key], b[key]))
        return {"reach": worst, "where": where, "facing": facing, "cone": cone, "size": size}

    def _agreement(self, name):
        from mayatk.light_utils.light_statements import LightStatements

        v1 = json.loads((_RIGS / f"{name}_v1.json").read_text(encoding="utf-8"))
        group = cmds.group(empty=True, name="V1_RIG", world=True)
        built = {light["name"]: self._build_v1(light, group) for light in v1["lights"]}
        report = self.rig.apply(v1, group="V2_RIG", name=name, snapshot=False)
        self.assertIn("version 1 to 2", report["notices"][0])
        self.assertEqual(sorted(report["lights"]), sorted(built))
        worst = {}
        for light, tf_v1 in built.items():
            tf_v2 = f"|V2_RIG|{light}"
            (pair_1,), _ = LightStatements.read(tf_v1)
            (pair_2,), _ = LightStatements.read(tf_v2)
            got = self._worst(pair_1[1], pair_2[1], tf_v1, tf_v2)
            for key, value in got.items():
                worst[key] = max(worst.get(key, 0.0), value)
                with self.subTest(rig=name, light=light, measure=key):
                    self.assertLessEqual(value, self.TOLERANCE)
        print(
            f"[v1 -> v2, Maya] {name}: {len(built)} lights; worst "
            + ", ".join(f"{k} {v:.2e}" for k, v in sorted(worst.items()))
        )
        return worst

    def test_the_first_library_rig_rebuilds_as_version_1_built_it(self):
        self._agreement("rig_h4")

    def test_the_second_library_rig_rebuilds_as_version_1_built_it(self):
        self._agreement("rig_p6")

    def test_a_library_rig_compares_clean_once_applied(self):
        """A version 1 rig that states one of Maya's own settings at its
        default (an area light's spread 1) compares clean once applied: Maya
        states only what differs from a fresh light, so the upgrade carries
        no more."""
        for name in ("rig_h4", "rig_p6"):
            with self.subTest(rig=name):
                v1 = json.loads((_RIGS / f"{name}_v1.json").read_text(encoding="utf-8"))
                for section in ("existing", "materials"):  # nodes this scene lacks
                    v1.pop(section, None)
                self.store.save(name, v1)
                self.rig.apply(name)
                self.assertEqual(self.rig.compare(name), [])


if __name__ == "__main__":
    unittest.main(exit=False)
