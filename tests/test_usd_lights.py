# !/usr/bin/python
# coding=utf-8
"""Tests for the lights of mayatk's USD export.

Every write of :meth:`mayatk.UsdUtils.export` runs ``ptk.UsdLightPass`` on the
file it wrote: each light the layer holds is set, prim by prim, to the
statement ``mtk.LightStatements`` reads, keyed by the prim path mayaUsd wrote
for it. :class:`TestWhatMayaUsdWrites` pins what mayaUsd itself writes for a
light, the values the pass replaces: an upgrade that changes them fails here
until the pass's mapping is checked again.
"""

import logging
import os
import shutil
import tempfile
import unittest
from unittest import mock

import maya.cmds as cmds

import pythontk as ptk
from mayatk.env_utils.usd import UsdUtils

from base_test import MayaTkTestCase

#: Each size key's local axes, per type: the prim's world scale along them.
AXES = {
    "SphereLight": {"radius": (0, 1, 2)},
    "DiskLight": {"radius": (0, 1)},
    "RectLight": {"width": (0,), "height": (1,)},
    "DistantLight": {},
}


def _arnold_loadable() -> bool:
    try:
        if not cmds.pluginInfo("mtoa", q=True, loaded=True):
            cmds.loadPlugin("mtoa")
        return bool(cmds.pluginInfo("mtoa", q=True, loaded=True))
    except Exception:
        return False


class _LightScene(MayaTkTestCase):
    """A scene holding one light of each kind the statement holds."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not _arnold_loadable():
            raise unittest.SkipTest("mtoa does not load: Arnold's light attributes are absent")
        UsdUtils.load_plugin()

    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.mkdtemp(prefix="usd_")

    def tearDown(self):
        cmds.currentUnit(linear="cm")
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    @staticmethod
    def light(kind, name, parent=None, scale=None, **attrs):
        """A light named *name* (its shape ``<name>Shape``) under *parent*;
        its transform's full path."""
        if kind == "aiAreaLight":
            import mtoa.utils as mutils

            tf = mutils.createLocator("aiAreaLight", asLight=True)[1]
        else:
            tf = cmds.shadingNode(kind, asLight=True)
        if parent:
            tf = cmds.parent(tf, parent)[0]
        uuid = cmds.ls(tf, uuid=True)[0]
        cmds.rename(cmds.ls(uuid, long=True)[0], name)  # a shared leaf name stays addressable
        tf = cmds.ls(uuid, long=True)[0]
        if scale:
            cmds.setAttr(tf + ".scale", *scale)
        shape = cmds.listRelatives(tf, shapes=True, fullPath=True)[0]
        for attr, value in attrs.items():
            if isinstance(value, str):
                cmds.setAttr(f"{shape}.{attr}", value, type="string")
            elif isinstance(value, (list, tuple)):
                cmds.setAttr(f"{shape}.{attr}", *value, type="double3")
            else:
                cmds.setAttr(f"{shape}.{attr}", value)
        return tf

    def build(self):
        """``{transform: the prim path mayaUsd writes for its light}``.

        Lengths are set in centimeters (Arnold's unit, whatever the scene's)."""
        with _Cm():
            lgt = cmds.group(empty=True, name="lgt")
            key = self.light("pointLight", "key", parent=lgt, intensity=2.5, aiRadius=5.0)
            cmds.setAttr(key + ".translateY", 100.0)
            cmds.namespace(add="ns")
            rim = self.light("spotLight", "ns:rim", intensity=3.0, coneAngle=40.0, aiExposure=1.0,
                             color=(1.0, 0.5, 0.25))
            fill = self.light("areaLight", "fill", scale=(25.0, 10.0, 1.0), intensity=4.0)
            dim = self.light("areaLight", "dim", scale=(25.0, 25.0, 1.0), intensity=0.5, aiNormalize=0)
            disk = self.light("aiAreaLight", "disk", scale=(20.0, 20.0, 20.0), intensity=5.0,
                              aiTranslator="disk")
            sun = self.light("directionalLight", "sun", intensity=1.5, aiAngle=0.5)
            warm = self.light("pointLight", "warm", intensity=1.0, aiUseColorTemperature=1,
                              aiColorTemperature=4500.0)
            # A light whose transform holds another: mayaUsd writes its shape apart.
            hub = self.light("pointLight", "hub", intensity=1.0)
            cmds.group(empty=True, name="hub_child", parent=hub)
            # An aiAreaLight's too: mayaUsd writes it a typeless prim, which the pass types.
            ring = self.light("aiAreaLight", "ring", scale=(10.0, 10.0, 10.0), intensity=2.0,
                              aiTranslator="disk")
            cmds.group(empty=True, name="ring_child", parent=ring)
            # Two lights sharing a leaf name under different parents.
            a = cmds.group(empty=True, name="a")
            b = cmds.group(empty=True, name="b")
            twin_a = self.light("pointLight", "twin", parent=a, intensity=1.0)
            twin_b = self.light("pointLight", "twin", parent=b, intensity=2.0)
            cmds.polyCube(name="crate")
        return {
            key: "/lgt/key",
            rim: "/ns_rim",
            fill: "/fill",
            dim: "/dim",
            disk: "/disk",
            sun: "/sun",
            warm: "/warm",
            hub: "/hub/hubShape",
            ring: "/ring/ringShape",
            twin_a: "/a/twin",
            twin_b: "/b/twin",
        }

    def assertStates(self, usd_path, expected, root=""):
        """Each light's prim states, key by key, what the read adapter states."""
        from pxr import Usd, UsdGeom

        from mayatk.light_utils.light_statements import LightStatements

        pairs, _notices = LightStatements.read(list(expected))
        self.assertEqual(sorted(t for t, _ in pairs), sorted(expected))
        stage = Usd.Stage.Open(usd_path)
        mpu = UsdGeom.GetStageMetersPerUnit(stage)
        for transform, statement in pairs:
            path = root + expected[transform]
            prim = stage.GetPrimAtPath(path)
            with self.subTest(light=transform, prim=path):
                self.assertTrue(prim, f"no prim at {path}")
                self.assertEqual(prim.GetTypeName(), statement["type"])
                m = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
                world = [m.GetRow3(i).GetLength() for i in range(3)]
                for key, value in statement.items():
                    if key in ("type", "attrs"):
                        continue
                    got = prim.GetAttribute(ptk.LightStatement.usd_attribute(key)).Get()
                    self.assertIsNotNone(got, f"{path} states no {key}")
                    if key == "intensity":
                        got = got / ptk.UsdLightPass.intensity_scale(statement, mpu)
                    elif key in AXES[statement["type"]]:
                        along = AXES[statement["type"]][key]
                        got = got * mpu * sum(world[a] for a in along) / len(along)
                    if isinstance(value, bool):
                        self.assertIs(bool(got), value, key)
                    elif isinstance(value, (list, tuple)):
                        for g, v in zip(got, value):
                            self.assertAlmostEqual(g, v, delta=1e-5 * max(1e-6, abs(v)), msg=key)
                    else:
                        self.assertAlmostEqual(got, value, delta=1e-5 * max(1e-6, abs(value)), msg=key)
                if "color" in statement:
                    self.assertEqual(prim.GetAttribute("inputs:color").GetColorSpace(), ptk.UsdLightPass.COLOR_SPACE)


class _Cm(object):
    """Lengths in centimeters for the block, the scene's unit put back after."""

    def __enter__(self):
        self.unit = cmds.currentUnit(query=True, linear=True)
        cmds.currentUnit(linear="cm")

    def __exit__(self, *exc):
        cmds.currentUnit(linear=self.unit)


class TestUsdExportStatesEachLight(_LightScene):
    """A USD export states each light as its statement: type, every input,
    sizes through metersPerUnit and the prim's scale, intensity at the stage's
    convention. Added: 2026-12-05"""

    def test_a_centimeter_and_a_meter_scene_state_each_light(self):
        for unit in ("cm", "m"):
            with self.subTest(unit=unit):
                cmds.file(new=True, force=True)
                cmds.currentUnit(linear=unit)
                expected = self.build()
                out = UsdUtils.export(
                    os.path.join(self.tempdir, f"lights_{unit}.usda"),
                    selection_only=False,
                    options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS),
                )
                self.assertStates(out, expected)

    def test_a_selection_states_only_its_lights(self):
        expected = self.build()
        out = UsdUtils.export(os.path.join(self.tempdir, "sel.usda"), objects=["|lgt", "|fill"])
        self.assertStates(out, {t: p for t, p in expected.items() if t in ("|lgt|key", "|fill")})

    def test_the_selection_as_it_shipped_is_stated(self):
        """MtoA's export chaser, on a session's first write holding an Arnold
        light, leaves its own options node selected after the write (measured
        on MtoA 5.4): the lights stated are the selection as it shipped."""
        expected = self.build()
        write = UsdUtils._maya_usd_export

        def chaser_selects(*args, **kwargs):
            result = write(*args, **kwargs)
            cmds.select(cmds.createNode("transform", name="tmpOptions"), replace=True)
            return result

        with mock.patch.object(UsdUtils, "_maya_usd_export", side_effect=chaser_selects):
            out = UsdUtils.export(os.path.join(self.tempdir, "shipped.usda"), objects=["|disk"])
        self.assertStates(out, {t: p for t, p in expected.items() if t == "|disk"})

    def test_a_deliverable_and_a_package_state_them_too(self):
        """Under the deliverable's one root, and inside a ``.usdz``."""
        expected = self.build()
        out = UsdUtils.export(
            os.path.join(self.tempdir, "deliv.usda"),
            selection_only=False,
            options=dict(UsdUtils.DELIVERABLE_EXPORT_OPTIONS),
            single_root=True,
        )
        self.assertStates(out, expected, root="/deliv")
        out = UsdUtils.export(os.path.join(self.tempdir, "pkg.usdz"), selection_only=False)
        self.assertStates(out, expected)

    def test_an_animated_export_states_them(self):
        """The sampled export's merged layer is the one the pass sets."""
        expected = self.build()
        cmds.setKeyframe("|crate", attribute="translateY", time=1, value=0)
        cmds.setKeyframe("|crate", attribute="translateY", time=10, value=5)
        out = UsdUtils.export(
            os.path.join(self.tempdir, "anim.usda"),
            selection_only=False,
            options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 10)),
        )
        self.assertStates(out, expected)

    def test_an_animated_light_keeps_its_samples(self):
        """A keyed intensity is stated at each frame, converted as its value is."""
        from pxr import Usd, UsdGeom

        from mayatk.light_utils.light_statements import LightStatements

        self.build()
        shape = cmds.listRelatives("|fill", shapes=True, fullPath=True)[0]
        cmds.setKeyframe(shape, attribute="intensity", time=1, value=4.0)
        cmds.setKeyframe(shape, attribute="intensity", time=5, value=8.0)
        out = UsdUtils.export(
            os.path.join(self.tempdir, "keyed.usda"),
            selection_only=False,
            options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 5)),
        )
        stage = Usd.Stage.Open(out)
        mpu = UsdGeom.GetStageMetersPerUnit(stage)
        attr = stage.GetPrimAtPath("/fill").GetAttribute("inputs:intensity")
        self.assertEqual(attr.GetTimeSamples(), [1.0, 2.0, 3.0, 4.0, 5.0])
        for frame in (1, 3, 5):
            cmds.currentTime(frame)
            statement = dict(LightStatements.read(["|fill"])[0])["|fill"]
            got = attr.Get(Usd.TimeCode(frame)) / ptk.UsdLightPass.intensity_scale(statement, mpu)
            self.assertAlmostEqual(got, statement["intensity"], delta=1e-5 * statement["intensity"])
        still = stage.GetPrimAtPath("/sun").GetAttribute("inputs:intensity")
        self.assertEqual(still.GetTimeSamples(), [])  # a light that holds still has none

    def test_a_light_keyed_in_an_arnold_control_keeps_its_samples(self):
        """REGRESSION (2026-12-08): ``cmds.keyframe`` lists no curve of an
        Arnold control (``aiExposure`` is not keyable, measured on MtoA 5.4),
        so a light keyed in its exposure alone was stated at one frame for
        every frame."""
        from pxr import Usd

        self.build()
        shape = cmds.listRelatives("|fill", shapes=True, fullPath=True)[0]
        cmds.setKeyframe(shape, attribute="aiExposure", time=1, value=0.0)
        cmds.setKeyframe(shape, attribute="aiExposure", time=5, value=2.0)
        out = UsdUtils.export(
            os.path.join(self.tempdir, "exposed.usda"),
            selection_only=False,
            options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 5)),
        )
        stage = Usd.Stage.Open(out)
        attr = stage.GetPrimAtPath("/fill").GetAttribute("inputs:exposure")
        self.assertEqual(attr.GetTimeSamples(), [1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertAlmostEqual(attr.Get(Usd.TimeCode(5)), 2.0, places=6)

    def test_a_light_keyed_on_an_animation_layer_keeps_its_samples(self):
        """REGRESSION (2026-12-09): a key on an animation layer reaches the
        light through a blend node, which the read of the light's own inputs
        did not see past, so the light was stated at one frame for every
        frame."""
        from pxr import Usd, UsdGeom

        from mayatk.light_utils.light_statements import LightStatements

        self.build()
        shape = cmds.listRelatives("|fill", shapes=True, fullPath=True)[0]
        layer = cmds.animLayer("lift")
        cmds.animLayer(layer, edit=True, attribute=f"{shape}.intensity")
        cmds.setKeyframe(shape, attribute="intensity", time=1, value=4.0, animLayer=layer)
        cmds.setKeyframe(shape, attribute="intensity", time=5, value=8.0, animLayer=layer)
        out = UsdUtils.export(
            os.path.join(self.tempdir, "layered.usda"),
            selection_only=False,
            options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 5)),
        )
        stage = Usd.Stage.Open(out)
        mpu = UsdGeom.GetStageMetersPerUnit(stage)
        attr = stage.GetPrimAtPath("/fill").GetAttribute("inputs:intensity")
        self.assertEqual(attr.GetTimeSamples(), [1.0, 2.0, 3.0, 4.0, 5.0])
        for frame in (1, 5):
            cmds.currentTime(frame)
            statement = dict(LightStatements.read(["|fill"])[0])["|fill"]
            got = attr.Get(Usd.TimeCode(frame)) / ptk.UsdLightPass.intensity_scale(statement, mpu)
            self.assertAlmostEqual(got, statement["intensity"], delta=1e-5 * statement["intensity"])

    def test_an_area_plate_scaled_over_the_range_keeps_its_size_at_each_frame(self):
        """REGRESSION (2026-12-05 review): a Maya area light's plate is its world
        scale, so a scale keyed 1 to 2 (on the light or an ancestor) grows it;
        the export wrote frame 1's size at every frame (the pass holds a still
        size's world size under an animated scale). Its sizes are stated at
        each frame, so the written world size grows with the scale."""
        from pxr import Usd, UsdGeom

        from mayatk.light_utils.light_statements import LightStatements

        with _Cm():
            plate = self.light("areaLight", "plate", intensity=4.0)
            rig = cmds.group(empty=True, name="rig")
            disk = self.light("aiAreaLight", "spin", parent=rig, scale=(5.0, 5.0, 5.0),
                              intensity=2.0, aiTranslator="disk")
            for node in (plate, rig):
                for attr in ("scaleX", "scaleY", "scaleZ"):
                    cmds.setKeyframe(node, attribute=attr, time=1, value=1.0)
                    cmds.setKeyframe(node, attribute=attr, time=10, value=2.0)
        cmds.currentTime(1)
        out = UsdUtils.export(
            os.path.join(self.tempdir, "plates.usda"),
            selection_only=False,
            options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 10)),
        )
        stage = Usd.Stage.Open(out)
        mpu = UsdGeom.GetStageMetersPerUnit(stage)
        for transform, path, key in ((plate, "/plate", "width"), (disk, "/rig/spin", "radius")):
            prim = stage.GetPrimAtPath(path)
            along = AXES[prim.GetTypeName()][key]
            for frame in (1, 5, 10):
                with self.subTest(light=path, frame=frame):
                    cmds.currentTime(frame)
                    stated = dict(LightStatements.read([transform])[0])[transform][key]
                    time = Usd.TimeCode(frame)
                    m = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(time)
                    scale = sum(m.GetRow3(a).GetLength() for a in along) / len(along)
                    got = prim.GetAttribute(f"inputs:{key}").Get(time) * mpu * scale
                    self.assertAlmostEqual(got, stated, delta=1e-5 * stated)
            cmds.currentTime(1)

    def test_what_it_cannot_state_is_said_once_per_file(self):
        """A sky dome is named in one warning for the file."""
        self.build()
        dome = self.light("aiSkyDomeLight", "sky")
        records = []

        class _Keep(logging.Handler):
            def emit(self, record):
                records.append(record)

        log = logging.getLogger("mayatk.env_utils.usd")
        handler = _Keep(level=logging.WARNING)
        log.addHandler(handler)
        try:
            UsdUtils.export(os.path.join(self.tempdir, "dome.usda"), selection_only=False)
        finally:
            log.removeHandler(handler)
        said = [r.getMessage() for r in records if "light" in r.getMessage().lower()]
        self.assertEqual(len(said), 1, said)
        self.assertIn(dome.lstrip("|"), said[0])


class TestWhatMayaUsdWrites(_LightScene):
    """What mayaUsd itself writes for a light, before the pass: the values the
    pass replaces (measured 2026-12-04 on mayaUsd 0.30.0, 2026-12-26 on 0.32.0,
    every one off UsdLux's definition). A mayaUsd upgrade that changes one fails here.
    Added: 2026-12-05"""

    def test_mayausd_writes_mayas_numbers(self):
        from pxr import Usd

        self.assertIn(
            cmds.pluginInfo("mayaUsdPlugin", query=True, version=True),
            ("0.30.0", "0.32.0"),
            "mayaUsd changed: check what it writes for a light, then the pass's mapping",
        )
        self.build()
        out = os.path.join(self.tempdir, "raw.usda")
        UsdUtils._mayausd(out, False, dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS))
        stage = Usd.Stage.Open(out)

        def attr(path, name):
            return stage.GetPrimAtPath(path).GetAttribute(name).Get()

        key = stage.GetPrimAtPath("/lgt/key")
        self.assertEqual(key.GetTypeName(), "SphereLight")
        self.assertEqual(attr("/lgt/key", "inputs:intensity"), 2.5)  # Maya's number, unscaled
        self.assertEqual(attr("/lgt/key", "inputs:radius"), 0.0)  # aiRadius 5 dropped
        self.assertTrue(attr("/lgt/key", "treatAsPoint"))
        self.assertFalse(key.GetAttribute("inputs:normalize").HasAuthoredValue())
        rim = stage.GetPrimAtPath("/ns_rim")
        self.assertEqual(attr("/ns_rim", "inputs:shaping:cone:angle"), 20.0)  # the half angle
        self.assertFalse(rim.GetAttribute("inputs:exposure").HasAuthoredValue())  # aiExposure dropped
        self.assertEqual(stage.GetPrimAtPath("/fill").GetTypeName(), "RectLight")
        self.assertEqual(attr("/fill", "inputs:intensity"), 4.0)
        self.assertFalse(stage.GetPrimAtPath("/fill").GetAttribute("inputs:width").HasAuthoredValue())
        self.assertEqual(tuple(attr("/fill", "xformOp:scale")), (25.0, 10.0, 1.0))  # half Arnold's plate
        self.assertTrue(attr("/dim", "inputs:normalize"))  # aiNormalize 0, written on
        self.assertEqual(stage.GetPrimAtPath("/disk").GetTypeName(), "Xform")  # aiAreaLight: no light
        self.assertEqual(attr("/sun", "inputs:intensity"), 1.5)
        self.assertFalse(stage.GetPrimAtPath("/warm").GetAttribute("inputs:enableColorTemperature").Get())
        self.assertEqual(stage.GetPrimAtPath("/hub/hubShape").GetTypeName(), "SphereLight")
        ring = stage.GetPrimAtPath("/ring/ringShape")  # aiAreaLight beside a child: typeless
        self.assertTrue(ring.IsDefined())
        self.assertEqual(ring.GetTypeName(), "")


if __name__ == "__main__":
    unittest.main()
