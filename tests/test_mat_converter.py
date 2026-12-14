# !/usr/bin/python
# coding=utf-8
"""Test Suite for mat_utils.mat_converter.

The texture pipeline itself is pinned upstream (pythontk's MapFactory) and the
wiring by ``test_game_shader``; what is this class's own is *which materials a
run acts on* -- and, since the Shader Type option, the retype it runs before
wiring them. A legacy blinn has no connector, so it used to be dropped by the
run that most needed it.
"""

import os
import unittest

import maya.cmds as cmds
import pythontk as ptk

from mayatk.mat_utils.mat_converter import MatConverter
from mayatk.mat_utils.game_shader import GameShader
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.mat_utils.shader_converter import ShaderConverter

from base_test import MayaTkTestCase


class _MaterialSceneMixin:
    """A textured blinn on a plane -- the legacy material the retype targets."""

    def build_blinn(self, name="legacy_blinn"):
        self.artifacts = ptk.TempArtifacts("mtk_mat_converter", policy="scoped")
        self.base_map = self._png(self.artifacts.dir_path(), "WALL_Base_Color")

        mat = cmds.shadingNode("blinn", asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        node = cmds.shadingNode("file", asTexture=True, name=f"{name}_color")
        cmds.setAttr(f"{node}.fileTextureName", self.base_map, type="string")
        cmds.connectAttr(f"{node}.outColor", f"{mat}.color", force=True)

        self.plane = cmds.polyPlane(name="WALL", constructionHistory=False)[0]
        cmds.sets(self.plane, edit=True, forceElement=sg)
        return mat

    @staticmethod
    def _png(directory, stem):
        """A real 8x8 RGBA PNG, named so the map-type resolver classifies it."""
        import os
        import struct
        import zlib

        path = os.path.join(directory, f"{stem}.png").replace("\\", "/")

        def chunk(tag, data):
            return (
                struct.pack(">I", len(data))
                + tag
                + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
            )

        raw = (b"\x00" + bytes((128, 128, 128, 255)) * 8) * 8
        ihdr = struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0)
        with open(path, "wb") as fh:
            fh.write(
                b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(raw))
                + chunk(b"IEND", b"")
            )
        return path


class TestRetypeMaterials(MayaTkTestCase, _MaterialSceneMixin):
    """``MatConverter._retype_materials`` -- the pick, not the conversion.

    The conversion is ``ShaderConverter``'s and is pinned by
    ``test_shader_converter``; what this owns is which materials go into it and
    what the caller gets back to carry forward.
    """

    def setUp(self):
        super().setUp()
        self.mat = self.build_blinn()

    def tearDown(self):
        self.artifacts.cleanup()
        super().tearDown()

    def test_a_converted_material_is_replaced_in_the_list(self):
        # By UUID, not by name: the converter RECLAIMS the source's name, so
        # the entry that comes back reads identical while naming a new node.
        was = cmds.ls(self.mat, uuid=True)[0]
        out = MatConverter._retype_materials([self.mat], "standard_surface")
        self.assertEqual(len(out), 1)
        self.assertEqual(cmds.nodeType(out[0]), "standardSurface")
        self.assertNotEqual(cmds.ls(out[0], uuid=True)[0], was)
        self.assertFalse(cmds.ls(was, uuid=True), "the blinn should be retired")
        # And the geometry came with it -- a retyped material nothing wears
        # would be a silent loss of the assignment. Read through
        # get_shading_assignments: a shading engine connects to the SHAPE, so
        # querying the transform finds nothing whether or not the move worked.
        from mayatk.mat_utils._mat_utils import MatUtils

        shaders = [
            (cmds.listConnections(f"{sg}.surfaceShader") or [None])[0]
            for sg in MatUtils.get_shading_assignments(self.plane)
        ]
        self.assertIn(out[0], shaders)

    def test_a_material_already_of_the_target_type_is_left_alone(self):
        already = cmds.shadingNode("standardSurface", asShader=True, name="pbr_mat")
        out = MatConverter._retype_materials([already], "standard_surface")
        self.assertEqual(out, [already])
        self.assertTrue(cmds.objExists(already))

    def test_dry_run_retypes_nothing(self):
        out = MatConverter._retype_materials([self.mat], "stingray", dry_run=True)
        self.assertEqual(out, [self.mat])
        self.assertEqual(cmds.nodeType(self.mat), "blinn")

    def test_an_unknown_target_is_refused_before_anything_is_touched(self):
        """Including on a dry run, which never reaches the conversion's own
        validation -- so it would otherwise report a plan that cannot run."""
        for dry in (False, True):
            with self.assertRaises(ValueError):
                MatConverter._retype_materials([self.mat], "not_a_shader", dry_run=dry)
        self.assertEqual(cmds.nodeType(self.mat), "blinn")

    def test_an_unconvertible_material_keeps_its_place(self):
        """``convert`` reports None for a type it cannot read; the caller must
        carry the original forward rather than a hole in the list."""
        surface = cmds.shadingNode("useBackground", asShader=True, name="raw_surface")
        out = MatConverter._retype_materials([surface], "standard_surface")
        self.assertEqual(out, [surface])
        self.assertTrue(cmds.objExists(surface))


class TestUpdateMaterialsRetype(MayaTkTestCase, _MaterialSceneMixin):
    """The integration claim: a retype run WIRES the material it converted.

    Without the retype the blinn is dropped by the connector filter -- so this
    pins the ordering (retype first, filter second), not just the conversion.
    """

    def setUp(self):
        super().setUp()
        self.mat = self.build_blinn()
        # Reconfiguration only: the image factory is off, so the run wires the
        # textures already on the material instead of processing files. Keeps
        # the test about the routing, and off pythontk's pipeline.
        self.config = {
            "convert": False,
            "optimize": False,
            "convert_format": False,
            "convert_type": False,
            "resize": False,
            "pack": False,
        }

    def tearDown(self):
        self.artifacts.cleanup()
        super().tearDown()

    def test_a_legacy_material_is_retyped_then_updated(self):
        was = cmds.ls(self.mat, uuid=True)[0]
        results = MatConverter.convert_materials(
            materials=[self.mat],
            config=dict(self.config),
            shader_type="standard_surface",
        )
        # The blinn NODE is gone; its name lives on, reclaimed by the shader
        # that replaced it (ShaderConverter._claim_name), which is why this
        # checks the uuid rather than objExists.
        self.assertFalse(cmds.ls(was, uuid=True), "the blinn should be retired")
        updated = list(results)
        self.assertEqual(len(updated), 1, results)
        self.assertEqual(cmds.nodeType(updated[0]), "standardSurface")
        self.assertTrue(
            cmds.listConnections(f"{updated[0]}.baseColor", type="file"),
            "the retyped material reached the wiring stage",
        )

    def test_a_retype_to_open_pbr_is_updated_too(self):
        """openPBRSurface had no connector: the retype converted the material
        and deleted the source, then the wireable filter dropped the result as
        "no connector" -- the texture update never ran."""
        was = cmds.ls(self.mat, uuid=True)[0]
        try:
            results = MatConverter.convert_materials(
                materials=[self.mat],
                config=dict(self.config),
                shader_type="open_pbr",
            )
        except RuntimeError as error:
            self.skipTest(f"openPBRSurface unavailable: {error}")
        self.assertFalse(cmds.ls(was, uuid=True), "the blinn should be retired")
        updated = list(results)
        self.assertEqual(len(updated), 1, results)
        if cmds.nodeType(updated[0]) != "openPBRSurface":
            self.skipTest("openPBRSurface unavailable in this session")
        self.assertTrue(
            cmds.listConnections(f"{updated[0]}.baseColor", type="file"),
            "the retyped material reached the wiring stage",
        )

    def test_without_a_shader_type_the_legacy_material_is_skipped(self):
        """The pre-existing behavior, pinned so the widening above is visibly
        the thing that changes it."""
        results = MatConverter.convert_materials(
            materials=[self.mat], config=dict(self.config)
        )
        self.assertEqual(results, {})
        self.assertEqual(cmds.nodeType(self.mat), "blinn")


class TestUnclassifiedTexturesAreLeftAlone(MayaTkTestCase, _MaterialSceneMixin):
    """A material none of whose textures names a map type is left as authored.

    The Scene Exporter's template conversion (``convert_textures``) rebuilds
    each material from the maps it classifies BY NAME. A projected shadow's
    silhouette (``BODY_shadow.png``, no map-type token) classifies as nothing,
    so the rebuild wired nothing back: the shadow plane exported with no
    texture and opaque, a white quad in WebXR (production, 2026-10-15).
    """

    def setUp(self):
        super().setUp()
        self.artifacts = ptk.TempArtifacts(
            "mtk_mat_converter_unclassified", policy="scoped"
        )
        self.addCleanup(self.artifacts.cleanup)
        folder = self.artifacts.dir_path()
        self.png = self._png(folder, "BODY_shadow")
        self.staging = os.path.join(folder, "staging")
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="shadowMat")
        self.tex = cmds.shadingNode("file", asTexture=True, name="shadowTex")
        cmds.setAttr(f"{self.tex}.fileTextureName", self.png, type="string")
        cmds.connectAttr(f"{self.tex}.outColor", f"{self.mat}.baseColor")
        mult = cmds.shadingNode("multiplyDivide", asUtility=True, name="shadowMult")
        for axis in "XYZ":
            cmds.connectAttr(f"{self.tex}.outAlpha", f"{mult}.input1{axis}")
        cmds.connectAttr(f"{mult}.output", f"{self.mat}.opacity")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{self.mat}.outColor", f"{sg}.surfaceShader")
        cmds.sets(cmds.polyPlane(name="shadowPlane")[0], forceElement=sg)

    def test_the_exporters_template_conversion_keeps_the_silhouette(self):
        MatConverter.convert_materials(
            materials=[self.mat],
            config={
                "preset": "glTF 2.0",
                "move_to_folder": self.staging,
                "transfer_mode": "copy",
            },
        )
        self.assertEqual(
            cmds.listConnections(f"{self.mat}.baseColor", type="file"), [self.tex]
        )
        self.assertEqual(cmds.getAttr(f"{self.tex}.fileTextureName"), self.png)
        self.assertTrue(cmds.listConnections(f"{self.mat}.opacity"), "fade kept")


class TestMaterialsThatShareNames(MayaTkTestCase):
    """Two materials may read different maps under one file name, from two
    folders, beside a map they share. The maps were converted by name alone, so
    one material shipped wearing the other's metal and roughness, and which one
    varied from run to run (production, 2026-12-07)."""

    GRAYS = {
        "clean": {"Metallic": 10, "Roughness": 60, "AO": 250, "Normal_OpenGL": 128},
        "worn": {"Metallic": 200, "Roughness": 140, "AO": 30, "Normal_OpenGL": 100},
    }
    PLUGS = {
        "Base_Color": "baseColor",
        "Metallic": "metalness",
        "Roughness": "specularRoughness",
        "AO": "base",
        "Normal_OpenGL": "normalCamera",
    }

    def setUp(self):
        from PIL import Image

        super().setUp()
        self.artifacts = ptk.TempArtifacts("mtk_mat_converter_names", policy="scoped")
        self.addCleanup(self.artifacts.cleanup)
        self.root = self.artifacts.dir_path()
        folders = {"clean": self.root, "worn": os.path.join(self.root, "worn")}
        os.makedirs(folders["worn"])
        shared = os.path.join(self.root, "rock_Base_Color.png")
        Image.new("RGB", (16, 16), (90, 80, 70)).save(shared)
        self.mats = {}
        for look, grays in self.GRAYS.items():
            files = {"Base_Color": shared}
            for map_type, gray in grays.items():
                files[map_type] = os.path.join(folders[look], f"rock_{map_type}.png")
                normal = map_type == "Normal_OpenGL"
                Image.new("RGB" if normal else "L", (16, 16), (gray, 128, 255) if normal else gray).save(files[map_type])
            mat = cmds.shadingNode("standardSurface", asShader=True, name=f"{look}Mat")
            for map_type, path in files.items():
                node = cmds.shadingNode("file", asTexture=True, name=f"{look}_{map_type}")
                cmds.setAttr(f"{node}.fileTextureName", path.replace("\\", "/"), type="string")
                out = "outColor" if map_type in ("Base_Color", "Normal_OpenGL") else "outAlpha"
                cmds.connectAttr(f"{node}.{out}", f"{mat}.{self.PLUGS[map_type]}", force=True)
            self.mats[look] = mat

    def _convert(self, **config):
        """``{look: {map type: (file name, pixel)}}`` after the run."""
        from PIL import Image

        out = os.path.join(self.root, "staged")
        config = {"preset": "glTF 2.0", "move_to_folder": out, "max_workers": 4, **config}
        results = MatConverter.convert_materials(materials=list(self.mats.values()), config=config)
        read = {}
        for look, mat in self.mats.items():
            read[look] = {}
            for map_type, path in results[mat]["connected"].items():
                self.assertEqual(os.path.normcase(os.path.dirname(os.path.abspath(path))), os.path.normcase(out))
                with Image.open(path) as image:
                    read[look][map_type] = (os.path.basename(path), image.convert("RGB").getpixel((4, 4)))
        return read

    def test_each_material_wears_its_own_maps(self):
        read = self._convert(transfer_mode="copy")
        self.assertEqual(read["clean"]["ORM"], ("rock_ORM.png", (250, 60, 10)))
        self.assertEqual(read["worn"]["ORM"], ("worn_rock_ORM.png", (30, 140, 200)))
        # A map the conversion leaves as it is takes a name of its own too, and
        # one both read stays one file.
        self.assertEqual(read["clean"]["Normal_OpenGL"], ("rock_Normal_OpenGL.png", (128, 128, 255)))
        self.assertEqual(read["worn"]["Normal_OpenGL"], ("worn_rock_Normal_OpenGL.png", (100, 128, 255)))
        self.assertEqual(read["clean"]["Base_Color"], ("rock_Base_Color.png", (90, 80, 70)))
        self.assertEqual(read["worn"]["Base_Color"], read["clean"]["Base_Color"])

    def test_a_run_over_one_leaves_the_others_maps_alone(self):
        """A later run over one of them, into the same folder, took the plain
        name back and wrote over the map the other reads."""
        self._convert(transfer_mode="copy")
        clean = self.mats.pop("clean")
        for node in cmds.ls("worn_*", type="file"):
            name = node.split("worn_", 1)[1]
            if name in self.GRAYS["worn"]:
                path = os.path.join(self.root, "worn", f"rock_{name}.png")
                cmds.setAttr(f"{node}.fileTextureName", path.replace("\\", "/"), type="string")
        worn = cmds.shadingNode("standardSurface", asShader=True, name="wornAgain")
        for map_type in self.GRAYS["worn"]:
            node = cmds.shadingNode("file", asTexture=True)
            path = os.path.join(self.root, "worn", f"rock_{map_type}.png")
            cmds.setAttr(f"{node}.fileTextureName", path.replace("\\", "/"), type="string")
            out = "outColor" if map_type == "Normal_OpenGL" else "outAlpha"
            cmds.connectAttr(f"{node}.{out}", f"{worn}.{self.PLUGS[map_type]}", force=True)
        self.mats = {"worn": worn}
        read = self._convert(transfer_mode="copy")
        self.assertEqual(read["worn"]["ORM"][1], (30, 140, 200))
        from PIL import Image

        files = [cmds.getAttr(f"{n}.fileTextureName") for n in cmds.listHistory(clean) if cmds.nodeType(n) == "file"]
        orm = next(f for f in files if "ORM" in os.path.basename(f))
        with Image.open(orm) as image:
            self.assertEqual(image.convert("RGB").getpixel((4, 4)), (250, 60, 10))

    def test_a_moved_map_both_read_reaches_both(self):
        """Moved for the first, it was gone for the second, which lost the map."""
        read = self._convert(transfer_mode="move")
        self.assertEqual(read["worn"]["Base_Color"], ("rock_Base_Color.png", (90, 80, 70)))
        self.assertEqual(read["worn"]["Base_Color"], read["clean"]["Base_Color"])
        self.assertEqual(read["worn"]["Normal_OpenGL"], ("worn_rock_Normal_OpenGL.png", (100, 128, 255)))

    def test_a_moved_map_spelled_two_ways_reaches_both(self):
        path, folder = os.path.join(self.root, "rock_Base_Color.png"), os.path.join(self.root, "staged")
        os.makedirs(folder)
        run = {"folder": folder, "copied": (), "held": {}, "landed": {}}
        first = MatConverter._transfer([path.replace("\\", "/")], **run)
        self.assertEqual(MatConverter._transfer([path.replace("/", "\\")], **run), first)


class TestUpdateNetworkKeepsOpacity(MayaTkTestCase):
    """``update_network`` has to settle the opacity the way a build does.

    StingrayPBS has no sampler for a SEPARATE opacity map -- the alpha rides
    the color map (`GameShader.OPACITY_SLOTS`). A build packs the two before
    wiring; the rewire did not, so a set the factory had split into a
    `Base_Color` + an `Opacity` (what every preset with ``albedo_transparency``
    off produces) disconnected the material's working alpha and reported the
    replacement as "no slot for Opacity; skipped". The transparency was gone,
    and the run reported success.
    """

    def setUp(self):
        super().setUp()
        from PIL import Image

        self.artifacts = ptk.TempArtifacts("mtk_converter_opacity", policy="scoped")
        directory = self.artifacts.dir_path()

        self.base_map = os.path.join(directory, "DECAL_Base_Color.png")
        Image.new("RGB", (16, 16), (200, 40, 40)).save(self.base_map)
        self.opacity_map = os.path.join(directory, "DECAL_Opacity.png")
        alpha = Image.new("L", (16, 16), 255)
        alpha.putpixel((0, 0), 40)
        alpha.save(self.opacity_map)

        # The material the user's run hit: the transparent graph, already
        # wearing an alpha, being re-pointed at a freshly processed set.
        self.mat = MatUtils.create_stingray_shader(
            "DECAL_MAT", opacity_mode="transparent"
        )
        self.assertEqual(
            MatUtils.get_stingray_opacity_mode(self.mat),
            "transparent",
            "premise: the graph under test is the one with no opacity sampler",
        )

    def test_a_standalone_opacity_map_reaches_the_colour_map_alpha(self):
        connected = MatConverter.update_network(
            self.mat, [self.base_map, self.opacity_map], {}
        )

        self.assertNotIn(
            "Opacity",
            connected,
            "a separate Opacity map has no slot here -- it must be folded in, "
            "not reported as connected",
        )
        self.assertIn(
            "Albedo_Transparency",
            connected,
            "the Base_Color and the Opacity must arrive as one packed map",
        )
        self.assertEqual(
            cmds.getAttr(f"{self.mat}.use_opacity_map"),
            1.0,
            "the selector must point the graph at the color map's alpha",
        )
        wired = cmds.listConnections(
            f"{self.mat}.TEX_color_map", source=True, destination=False
        )
        self.assertTrue(wired, "a color map must be wired")
        packed = cmds.getAttr(f"{wired[0]}.fileTextureName")
        self.assertTrue(
            GameShader()._carries_alpha(packed),
            f"the wired color map must carry the opacity in its alpha: {packed}",
        )

    def test_a_uniformly_opaque_opacity_map_is_retired_not_wired(self):
        """The other half of the shared resolution: an inert source.

        Painter's default templates ship a solid-white ``_Opacity`` beside
        every opaque set. Packing it would rewrite the color map and put the
        meshes through the transparent queue for nothing.
        """
        from PIL import Image

        inert = os.path.join(self.artifacts.dir_path(), "SOLID_Opacity.png")
        Image.new("L", (16, 16), 255).save(inert)
        base = os.path.join(self.artifacts.dir_path(), "SOLID_Base_Color.png")
        Image.new("RGB", (16, 16), (40, 90, 200)).save(base)

        connected = MatConverter.update_network(self.mat, [base, inert], {})

        self.assertNotIn("Opacity", connected)
        self.assertNotIn(
            "Albedo_Transparency",
            connected,
            "nothing to make transparent -- the color map must not be rewritten",
        )
        self.assertEqual(connected.get("Base_Color"), base)


class TestRunScopeAcceptsWhatItCanRetype(MayaTkTestCase):
    """The run's scope is filtered BEFORE ``convert_materials`` sees it.

    So what counts as supported has to widen with the Shader Type, or the
    option is unreachable for every material it exists for.
    """

    def test_keep_current_type_accepts_only_the_wireable_types(self):
        self.assertEqual(
            MatConverter._acceptable_types(), tuple(sorted(MatConverter.SUPPORTED_MAT_TYPES))
        )
        blinn = cmds.shadingNode("blinn", asShader=True)
        self.assertEqual(MatConverter._filter_supported([blinn]), [])

    def test_a_retype_target_accepts_what_the_converter_can_read(self):
        types = MatConverter._acceptable_types("stingray")
        self.assertIn("blinn", types)
        for node_type in ShaderConverter.CONVERTIBLE:
            self.assertIn(node_type, types)
        blinn = cmds.shadingNode("blinn", asShader=True)
        self.assertEqual(MatConverter._filter_supported([blinn], "stingray"), [blinn])


class TestSelectedMaterials(MayaTkTestCase):
    """``MatConverter.selected_materials``: the panel's Selected Objects scope."""

    @staticmethod
    def _assigned(node_type, name):
        """A *node_type* material on its own plane."""
        mat = cmds.shadingNode(node_type, asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        plane = cmds.polyPlane(name=f"{name}_geo", constructionHistory=False)[0]
        cmds.sets(plane, edit=True, forceElement=sg)
        return mat, plane

    def test_the_selected_geometrys_material(self):
        mat, plane = self._assigned("standardSurface", "sel_ss")
        cmds.select(plane, replace=True)
        self.assertEqual(MatConverter.selected_materials(), [mat])

    def test_a_material_node_selected_directly_counts_too(self):
        mat, _plane = self._assigned("standardSurface", "sel_node")
        cmds.select(mat, replace=True)
        self.assertEqual(MatConverter.selected_materials(), [mat])

    def test_nothing_selected_is_said(self):
        cmds.select(clear=True)
        with self.assertLogs(MatConverter.logger, level="WARNING") as logs:
            self.assertEqual(MatConverter.selected_materials(), [])
        self.assertIn("Nothing selected", logs.output[0])

    def test_an_unsupported_type_is_named_and_a_retype_brings_it_in(self):
        blinn, plane = self._assigned("blinn", "sel_blinn")
        cmds.select(plane, replace=True)
        with self.assertLogs(MatConverter.logger, level="WARNING") as logs:
            self.assertEqual(MatConverter.selected_materials(), [])
        self.assertIn("sel_blinn (blinn)", logs.output[0])
        self.assertEqual(MatConverter.selected_materials(shader_type="stingray"), [blinn])


class TestMaterialsUsingTextures(MayaTkTestCase, _MaterialSceneMixin):
    """``MatConverter.materials_using_textures``: the panel's Browse... scope."""

    def setUp(self):
        super().setUp()
        self.mat = self.build_blinn()

    def tearDown(self):
        self.artifacts.cleanup()
        super().tearDown()

    def test_the_material_reading_a_picked_texture_once_the_run_can_act_on_it(self):
        # A blinn has no connector: only a retype brings it into the run.
        self.assertEqual(MatConverter.materials_using_textures([self.base_map]), [])
        self.assertEqual(
            MatConverter.materials_using_textures([self.base_map], shader_type="stingray"),
            [self.mat],
        )

    def test_unreferenced_or_no_paths_find_nothing(self):
        ghost = os.path.join(self.artifacts.dir_path(), "ghost_Base_Color.png")
        self.assertEqual(MatConverter.materials_using_textures([ghost], "stingray"), [])
        self.assertEqual(MatConverter.materials_using_textures([], "stingray"), [])


class TestWhatThePanelOffers(unittest.TestCase):
    """The choices the shared Material Converter panel builds its options from."""

    def test_shader_type_choices_are_the_converters_targets_in_order(self):
        """The panel's Shader Type combo saves its INDEX: TARGETS order rules."""
        choices = MatConverter.shader_type_choices()
        self.assertEqual([key for _, key in choices], list(ShaderConverter.TARGETS))
        self.assertEqual(
            [label for label, _ in choices],
            [ShaderConverter.TARGET_LABELS[key] for key in ShaderConverter.TARGETS],
        )

    def test_transfer_modes_are_the_ones_the_run_applies(self):
        self.assertEqual(MatConverter.TRANSFER_MODES, ("copy", "move"))

    def test_texture_root_is_the_projects_sourceimages(self):
        from unittest.mock import patch

        with patch(
            "mayatk.mat_utils.mat_converter.EnvUtils.get_env_info",
            return_value="C:/project/sourceimages",
        ) as env:
            self.assertEqual(MatConverter.texture_root(), "C:/project/sourceimages")
        env.assert_called_once_with("sourceimages")


if __name__ == "__main__":
    unittest.main()
