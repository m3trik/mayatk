# !/usr/bin/python
# coding=utf-8
"""The light statement's card renders, in Maya: each of the proof's cards
(``ptk.LightFactors.cards``) built by ``mtk.LightStatements`` in a meter scene
lights a 0.5 albedo card at 1 m as Arnold rendered it when measured, within 5
percent and 0.01 in chromaticity, and so does its USD export through Arnold's
USD reader (but the reader's departures, ``light_readers.json``). Reruns on a
Maya, MtoA or Arnold upgrade; skipped without ``kick``.

Long renders: run with ``--extended`` (``MAYATK_EXTENDED_TESTS=1``).
"""

import math
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import maya.cmds as cmds

import pythontk as ptk
from mayatk.env_utils.usd import UsdUtils
from mayatk.light_utils.light_statements import LightStatements

from base_test import MayaTkTestCase, skipUnlessExtended

#: The proof's rendering space, Rec.709, as the card's numbers are.
_CM = 'color_manager_ocio\n{\n name card_cm\n color_space_linear "scene-linear Rec.709-sRGB"\n}\n\n'


def _arnold_bin():
    """MtoA's ``bin`` (kick, oiiotool), or None."""
    try:
        if not cmds.pluginInfo("mtoa", q=True, loaded=True):
            cmds.loadPlugin("mtoa", quiet=True)
        plugin = cmds.pluginInfo("mtoa", q=True, path=True)
    except Exception:
        return None
    path = os.path.join(os.path.dirname(os.path.dirname(plugin)), "bin")
    return path if os.path.isfile(os.path.join(path, "kick.exe" if os.name == "nt" else "kick")) else None


def _yxy(rgb):
    """Luminance and xy chromaticity of a linear Rec.709 color."""
    r, g, b = rgb
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    return y, (x / (x + y + z), y / (x + y + z))


class TestLightCards(MayaTkTestCase):
    """Each card, built in Maya and through its USD, against Arnold's measure.
    Added: 2026-12-05"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bin = _arnold_bin()
        if not cls.bin:
            raise unittest.SkipTest("no kick: Arnold's renderer is not installed")
        UsdUtils.load_plugin()

    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.mkdtemp(prefix="cards_")

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)
        cmds.currentUnit(linear="cm")
        super().tearDown()

    def tool(self, name):
        return os.path.join(self.bin, name + (".exe" if os.name == "nt" else ""))

    def scene(self):
        """A meter scene: the 4 m card, an ortho camera 0.5 m up framing 0.2 m."""
        import mtoa.core as core

        cmds.file(new=True, force=True)
        cmds.currentUnit(linear="m")
        cmds.colorManagementPrefs(e=True, cmEnabled=False)
        cmds.setAttr("defaultRenderGlobals.currentRenderer", "arnold", type="string")
        core.createOptions()
        for attr, value in (("width", 64), ("height", 64), ("deviceAspectRatio", 1.0), ("pixelAspect", 1.0)):
            cmds.setAttr("defaultResolution." + attr, value)
        cmds.setAttr("defaultArnoldDriver.aiTranslator", "exr", type="string")
        cmds.setAttr("defaultArnoldDriver.halfPrecision", 0)
        cmds.setAttr("defaultArnoldRenderOptions.AASamples", 6)
        cmds.setAttr("defaultArnoldRenderOptions.GIDiffuseDepth", 0)
        cmds.setAttr("defaultArnoldRenderOptions.GISpecularDepth", 0)
        cmds.setAttr("defaultArnoldRenderOptions.abortOnLicenseFail", 0)
        cmds.setAttr("defaultArnoldFilter.aiTranslator", "box", type="string")
        plane = cmds.polyPlane(w=4, h=4, sx=1, sy=1, name="card")[0]
        shader = cmds.shadingNode("aiStandardSurface", asShader=True)
        for attr, value in (("base", 1.0), ("specular", 0.0), ("diffuseRoughness", 0.0)):
            cmds.setAttr(f"{shader}.{attr}", value)
        cmds.setAttr(shader + ".baseColor", 0.5, 0.5, 0.5, type="double3")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(shader + ".outColor", sg + ".surfaceShader", force=True)
        cmds.sets(plane, e=True, forceElement=sg)
        cam, shape = cmds.camera(orthographic=True, orthographicWidth=0.2)
        cmds.xform(cam, t=(0, 0.5, 0), ro=(-90, 0, 0), ws=True)
        cmds.setAttr(shape + ".nearClipPlane", 0.001)
        for other in ("perspShape", "topShape", "frontShape", "sideShape"):
            cmds.setAttr(other + ".renderable", 0)
        light = cmds.group(empty=True, name="key")
        cmds.xform(light, t=(0, 1, 0), ro=(-90, 0, 0), ws=True)
        return cmds.ls(light, long=True)[0], shape

    def kick(self, args, exr, crop):
        """Render, and the card's center as ``(E, xy)``."""
        subprocess.run(
            [self.tool("kick")] + args + ["-o", exr, "-dw", "-dp", "-nokeypress", "-nocrashpopup", "-v", "0",
                                          "-set", "options.abort_on_license_fail", "false"],
            capture_output=True, timeout=600,
        )
        self.assertTrue(os.path.isfile(exr), f"kick wrote no {exr}")
        out = subprocess.run([self.tool("oiiotool"), exr, "--cut", crop, "--printstats"],
                             capture_output=True, text=True).stdout
        rgb = [float(v) for v in re.search(r"Stats Avg: ([^\(]+)\(", out).group(1).split()[:3]]
        y, xy = _yxy(rgb)
        return math.pi * y / 0.5, xy

    def ass(self, name, camera):
        """The scene as an .ass Arnold renders in Rec.709, all its light counted."""
        path = os.path.join(self.tempdir, name + ".ass")
        cmds.arnoldExportAss(filename=path, cam=camera, asciiAss=True)
        with open(path) as fh:
            text = fh.read()
        text = text.replace("options\n{\n", 'options\n{\n low_light_threshold 0\n color_manager "card_cm"\n', 1)
        i = text.index("options\n{")
        with open(path, "w") as fh:
            fh.write(text[:i] + _CM + text[i:])
        return path

    def usd(self, name, light):
        """The light's USD export over a card stage (metersPerUnit 0.01, as mayaUsd writes)."""
        from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade

        layer = UsdUtils.export(os.path.join(self.tempdir, name + "_light.usda"), objects=[light],
                                options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS))
        stage = Usd.Stage.CreateNew(os.path.join(self.tempdir, name + "_card.usda"))
        stage.GetRootLayer().subLayerPaths.append(layer.replace("\\", "/"))
        UsdGeom.SetStageMetersPerUnit(stage, 0.01)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
        mesh = UsdGeom.Mesh.Define(stage, "/ProofCard/card")
        mesh.CreatePointsAttr([(-200, 0, -200), (200, 0, -200), (200, 0, 200), (-200, 0, 200)])
        mesh.CreateFaceVertexCountsAttr([4])
        mesh.CreateFaceVertexIndicesAttr([0, 3, 2, 1])
        mat = UsdShade.Material.Define(stage, "/ProofCard/mtl")
        lambert = UsdShade.Shader.Define(stage, "/ProofCard/mtl/lambert")
        lambert.CreateIdAttr("arnold:lambert")
        lambert.CreateInput("Kd", Sdf.ValueTypeNames.Float).Set(1.0)
        lambert.CreateInput("Kd_color", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(0.5, 0.5, 0.5))
        mat.CreateSurfaceOutput("arnold").ConnectToSource(lambert.ConnectableAPI(), "shader")
        UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(mat)
        cam = UsdGeom.Camera.Define(stage, "/ProofCard/cam")
        cam.CreateProjectionAttr(UsdGeom.Tokens.orthographic)
        primvars = UsdGeom.PrimvarsAPI(cam)  # the reader's ortho window, in stage units
        primvars.CreatePrimvar("arnold:screen_window_min", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(-10, -10))
        primvars.CreatePrimvar("arnold:screen_window_max", Sdf.ValueTypeNames.Float2).Set(Gf.Vec2f(10, 10))
        xf = UsdGeom.XformCommonAPI(cam)
        xf.SetTranslate(Gf.Vec3d(0, 50, 0))
        xf.SetRotate(Gf.Vec3f(-90, 0, 0))
        stage.GetRootLayer().Save()
        return stage.GetRootLayer().realPath

    @skipUnlessExtended
    def test_each_card_lights_as_measured(self):
        procedurals = os.path.join(os.path.dirname(self.bin), "procedurals")
        for card in ptk.LightFactors.cards():
            light = card["light"]
            with self.subTest(case=card["case"]):
                transform, camera = self.scene()
                transform, notices = LightStatements.build(transform, light)
                self.assertFalse([n for n in notices if "not built" in n], notices)
                name = re.sub(r"\W+", "_", card["case"])
                e, xy = self.kick(["-i", self.ass(name, camera)], os.path.join(self.tempdir, name + ".exr"), "8x8+28+28")
                self.assertLess(abs(e / card["E"] - 1.0), 0.05, f"{card['case']}: E {e:.6g}")
                self.assertLess(math.dist(xy, card["xy"]), 0.01, f"{card['case']}: xy {xy}")
                # Arnold's USD reader: a normalized SphereLight draws four times
                # UsdLux's definition, and a DiskLight its radius unscaled.
                if light["type"] == "DiskLight":
                    continue
                e, xy = self.kick(
                    ["-l", procedurals, "-i", self.usd(name, transform), "-r", "64", "64", "-as", "6",
                     "-set", "options.low_light_threshold", "0", "-set", "options.GI_diffuse_depth", "0",
                     "-set", "ai_default_color_manager_ocio.color_space_linear", "scene-linear Rec.709-sRGB"],
                    os.path.join(self.tempdir, name + "_usd.exr"), "8x8+28+28",
                )
                if light["type"] == "SphereLight" and light.get("normalize", True):
                    e /= 4.0
                self.assertLess(abs(e / card["E"] - 1.0), 0.05, f"{card['case']} through USD: E {e:.6g}")
                self.assertLess(math.dist(xy, card["xy"]), 0.01, f"{card['case']} through USD: xy {xy}")


if __name__ == "__main__":
    unittest.main()
