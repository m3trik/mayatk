# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.mat_utils.mat_manifest.MatManifest.

The manifest is used to survive destructive shader operations
(``shaderfx loadGraph`` and similar). Build captures texture paths;
restore reconnects file nodes from those paths.

Audit flagged this as untested. Only `MatManifest.build` was previously
exercised via the marmoset_bridge mock tests — `restore`, the
file-node lookup/create helper, and the structural contract weren't.
"""

import os
import tempfile
import unittest

import maya.cmds as cmds

import pythontk as ptk

from mayatk.mat_utils.mat_manifest import MatManifest

from base_test import MayaTkTestCase


def _connect_file_to(mat, attr_name, file_path):
    """Helper: create a file node pointing at file_path and connect to mat.attr."""
    fn = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
    cmds.setAttr(f"{fn}.fileTextureName", file_path, type="string")
    cmds.connectAttr(f"{fn}.outColor", f"{mat}.{attr_name}", force=True)
    return fn


class TestBuild(MayaTkTestCase):
    """MatManifest.build — read texture connections off assigned materials."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="mm_cube")[0]
        self.mat = cmds.shadingNode("lambert", asShader=True, name="mm_lambert")
        self.sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="mm_lambertSG"
        )
        cmds.connectAttr(f"{self.mat}.outColor", f"{self.sg}.surfaceShader", force=True)
        cmds.sets(self.cube, edit=True, forceElement=self.sg)

        self.tex_path = os.path.join(
            tempfile.gettempdir(), "mm_test_diffuse.png"
        ).replace("\\", "/")

    def test_empty_objects_returns_empty_materials(self):
        manifest = MatManifest.build([])
        self.assertIn("materials", manifest)
        self.assertEqual(manifest["materials"], {})

    def test_structure_has_materials_key(self):
        """Even with no textures connected, build() returns the expected shape."""
        manifest = MatManifest.build([self.cube])
        self.assertIn("materials", manifest)
        self.assertIsInstance(manifest["materials"], dict)

    def test_captures_connected_texture_path(self):
        # Lambert.baseColor (mapped as 'color' in the shader_attribute_map)
        _connect_file_to(self.mat, "color", self.tex_path)

        manifest = MatManifest.build([self.cube])

        # Material should be registered.
        mat_key = self.mat
        self.assertIn(mat_key, manifest["materials"])

        # Path should be present under the 'baseColor' logical slot.
        slots = manifest["materials"][mat_key]
        self.assertIn("baseColor", slots)
        # Compare normalized paths to handle slash direction.
        self.assertEqual(
            os.path.normpath(slots["baseColor"]).lower(),
            os.path.normpath(self.tex_path).lower(),
        )

    def test_skips_unmapped_shader_types(self):
        """Shaders not in ShaderAttributeMap.SHADER_ATTRS should be skipped."""
        # Create a shader of an unmapped type.
        # useBackground is a basic shader not in the SHADER_ATTRS mapping.
        weird_mat = cmds.shadingNode(
            "useBackground", asShader=True, name="mm_unknown_shader"
        )
        weird_sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="mm_unknown_sg"
        )
        cmds.connectAttr(
            f"{weird_mat}.outColor", f"{weird_sg}.surfaceShader", force=True
        )
        cube2 = cmds.polyCube(name="mm_weird_cube")[0]
        cmds.sets(cube2, edit=True, forceElement=weird_sg)

        manifest = MatManifest.build([cube2])
        # surfaceShader isn't in the mapping — material entry should be absent
        # OR present but empty. Either is acceptable; just no crash.
        self.assertIn("materials", manifest)


class TestPhongEMaps(MayaTkTestCase):
    """A textured phongE names its maps. The materials record states phongE
    (legacy family), and a map the record leaves out is CLEARED from the GLB
    and from the materials Unity's import writes -- an undeclared shader type named none,
    so a textured phongE shipped flat colour."""

    def test_colour_and_normal_maps_reach_the_manifest_and_the_record(self):
        cube = cmds.polyCube(name="pe_cube")[0]
        mat = cmds.shadingNode("phongE", asShader=True, name="pe_mat")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="pe_SG")
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)

        root = cmds.workspace(query=True, rootDirectory=True)
        color = os.path.join(root, "maps", "pe_BaseColor.png").replace("\\", "/")
        normal = os.path.join(root, "maps", "pe_Normal.png").replace("\\", "/")
        _connect_file_to(mat, "color", color)
        normal_file = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{normal_file}.fileTextureName", normal, type="string")
        bump = cmds.shadingNode("bump2d", asUtility=True)
        cmds.setAttr(f"{bump}.bumpInterp", 1)  # tangent-space normals
        cmds.connectAttr(f"{normal_file}.outAlpha", f"{bump}.bumpValue")
        cmds.connectAttr(f"{bump}.outNormal", f"{mat}.normalCamera")

        slots = MatManifest.build([cube])["materials"].get(mat, {})
        self.assertEqual(
            {k: os.path.basename(v) for k, v in slots.items()},
            {"baseColor": "pe_BaseColor.png", "normal": "pe_Normal.png"},
        )

        from mayatk.env_utils.material_records import MaterialRecords

        (entry,) = MaterialRecords.entries([cube])
        self.assertEqual(entry.get("baseColorTexture"), "pe_BaseColor.png")
        self.assertEqual(entry.get("normalTexture"), "pe_Normal.png")


class TestReading(MayaTkTestCase):
    """``MatManifest.reading``: a material read by the one walk every reader
    shares (``ptk.MaterialWalk``), over a listing of its network. Each case is
    wired as Maya's own tools, and this toolkit's, wire it."""

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="rd_mat")
        self.root = cmds.workspace(query=True, rootDirectory=True)

    def _file(self, name, **attrs):
        node = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        path = os.path.join(self.root, "maps", name).replace("\\", "/")
        cmds.setAttr(f"{node}.fileTextureName", path, type="string")
        for attr, value in attrs.items():
            cmds.setAttr(f"{node}.{attr}", value)
        return node

    def _maps(self, mat=None):
        reading = MatManifest.reading(mat or self.mat)
        self.assertEqual(ptk.MaterialReading.check(reading), [])
        return {
            stated["channel"]: dict(
                {k: v for k, v in stated.items() if k not in ("channel", "file")},
                file=os.path.basename(stated["file"]),
            )
            for stated in reading["maps"]
        }

    def test_it_names_the_material_and_states_absolute_files(self):
        cmds.connectAttr(f"{self._file('T_BaseColor.png')}.outColor", f"{self.mat}.baseColor")
        reading = MatManifest.reading(self.mat)
        self.assertEqual((reading["name"], reading["family"]), ("rd_mat", "pbr"))
        (stated,) = reading["maps"]
        self.assertEqual(stated["channel"], "baseColor")
        self.assertTrue(os.path.isabs(stated["file"]), stated["file"])
        self.assertEqual(MatManifest._process_material(self.mat), {"baseColor": stated["file"]})

    def test_a_surface_shader_is_stated_unlit_and_no_other_is(self):
        flat = cmds.shadingNode("surfaceShader", asShader=True, name="rd_flat")
        cmds.connectAttr(f"{self._file('T_Sign.png')}.outColor", f"{flat}.outColor")
        reading = MatManifest.reading(flat)
        self.assertIs(reading.get("unlit"), True)
        self.assertEqual(ptk.MaterialReading.check(reading), [])
        self.assertNotIn("unlit", MatManifest.reading(self.mat))

    def test_a_scalar_read_from_red_is_the_whole_image(self):
        cmds.connectAttr(f"{self._file('T_Roughness.png')}.outColorR", f"{self.mat}.specularRoughness")
        cmds.connectAttr(f"{self._file('T_Metallic.png')}.outColorR", f"{self.mat}.metalness")
        self.assertEqual(
            self._maps(), {"roughness": {"file": "T_Roughness.png"}, "metallic": {"file": "T_Metallic.png"}}
        )

    def test_a_packed_map_states_the_component_each_channel_reads(self):
        packed = self._file("T_ORM.png")
        cmds.connectAttr(f"{packed}.outColorG", f"{self.mat}.specularRoughness")
        cmds.connectAttr(f"{packed}.outColorB", f"{self.mat}.metalness")
        self.assertEqual(
            self._maps(),
            {"roughness": {"file": "T_ORM.png", "output": "g"}, "metallic": {"file": "T_ORM.png", "output": "b"}},
        )

    def test_one_lane_of_a_reverse_inverts_its_map(self):
        gloss = self._file("T_Gloss.png", alphaIsLuminance=True)
        reverse = cmds.shadingNode("reverse", asUtility=True)
        cmds.connectAttr(f"{gloss}.outAlpha", f"{reverse}.inputX")
        cmds.connectAttr(f"{reverse}.outputX", f"{self.mat}.specularRoughness")
        self.assertEqual(self._maps(), {"roughness": {"file": "T_Gloss.png", "scale": -1.0, "bias": 1.0}})

    def test_a_reverse_inverts_two_maps_a_lane_each(self):
        reverse = cmds.shadingNode("reverse", asUtility=True)
        cmds.connectAttr(f"{self._file('T_Gloss.png')}.outColorR", f"{reverse}.inputX")
        cmds.connectAttr(f"{self._file('T_CoatGloss.png')}.outColorR", f"{reverse}.inputY")
        cmds.connectAttr(f"{reverse}.outputX", f"{self.mat}.specularRoughness")
        cmds.connectAttr(f"{reverse}.outputY", f"{self.mat}.coatRoughness")
        self.assertEqual(
            self._maps(),
            {
                "roughness": {"file": "T_Gloss.png", "scale": -1.0, "bias": 1.0},
                "coatRoughness": {"file": "T_CoatGloss.png", "scale": -1.0, "bias": 1.0},
            },
        )

    def test_opacity_is_the_images_alpha_or_a_gray_image_whole(self):
        cutout = self._file("T_Cutout.png")
        for axis in "RGB":
            cmds.connectAttr(f"{cutout}.outAlpha", f"{self.mat}.opacity{axis}")
        self.assertEqual(self._maps(), {"opacity": {"file": "T_Cutout.png", "output": "a"}})
        cmds.setAttr(f"{cutout}.alphaIsLuminance", True)
        self.assertEqual(self._maps(), {"opacity": {"file": "T_Cutout.png"}})

    def test_a_classic_shaders_transparency_is_its_opacity(self):
        lambert = cmds.shadingNode("lambert", asShader=True, name="rd_lambert")
        cmds.connectAttr(f"{self._file('T_Cutout.png')}.outTransparency", f"{lambert}.transparency")
        self.assertEqual(self._maps(lambert), {"opacity": {"file": "T_Cutout.png", "output": "a"}})

    def test_a_color_into_a_classic_transparency_is_an_inverted_opacity(self):
        lambert = cmds.shadingNode("lambert", asShader=True, name="rd_lambert")
        cmds.connectAttr(f"{self._file('T_Clear.png')}.outColor", f"{lambert}.transparency")
        self.assertEqual(self._maps(lambert), {"opacity": {"file": "T_Clear.png", "scale": -1.0, "bias": 1.0}})

    def test_a_tangent_normal_map_is_the_whole_image(self):
        bump = cmds.shadingNode("bump2d", asUtility=True)
        cmds.setAttr(f"{bump}.bumpInterp", 1)
        cmds.connectAttr(f"{self._file('T_Normal.png')}.outAlpha", f"{bump}.bumpValue")
        cmds.connectAttr(f"{bump}.outNormal", f"{self.mat}.normalCamera")
        self.assertEqual(self._maps(), {"normal": {"file": "T_Normal.png"}})

    def test_a_height_map_is_the_bump_channel_never_the_normal(self):
        bump = cmds.shadingNode("bump2d", asUtility=True)
        cmds.connectAttr(f"{self._file('T_Height.png', alphaIsLuminance=True)}.outAlpha", f"{bump}.bumpValue")
        cmds.connectAttr(f"{bump}.outNormal", f"{self.mat}.normalCamera")
        self.assertEqual(self._maps(), {"bump": {"file": "T_Height.png"}})
        self.assertEqual(list(MatManifest._process_material(self.mat)), ["bump"])

    def test_a_bump_over_a_normal_map_is_both(self):
        """A height map detailing a baked normal, as Maya chains it: the normal
        map's ``bump2d`` into the bump's ``normalCamera``."""
        under = cmds.shadingNode("bump2d", asUtility=True)
        cmds.setAttr(f"{under}.bumpInterp", 1)
        cmds.connectAttr(f"{self._file('T_Normal.png')}.outAlpha", f"{under}.bumpValue")
        over = cmds.shadingNode("bump2d", asUtility=True)
        cmds.connectAttr(f"{self._file('T_Height.png', alphaIsLuminance=True)}.outAlpha", f"{over}.bumpValue")
        cmds.connectAttr(f"{under}.outNormal", f"{over}.normalCamera")
        cmds.connectAttr(f"{over}.outNormal", f"{self.mat}.normalCamera")
        self.assertEqual(self._maps(), {"bump": {"file": "T_Height.png"}, "normal": {"file": "T_Normal.png"}})

    def test_a_map_through_a_correction_or_a_tint_is_still_its_map(self):
        gamma = cmds.shadingNode("gammaCorrect", asUtility=True)
        tint = cmds.shadingNode("multiplyDivide", asUtility=True)
        cmds.connectAttr(f"{self._file('T_BaseColor.png')}.outColor", f"{gamma}.value")
        cmds.connectAttr(f"{gamma}.outValue", f"{tint}.input1")
        cmds.connectAttr(f"{tint}.output", f"{self.mat}.baseColor")
        self.assertEqual(self._maps(), {"baseColor": {"file": "T_BaseColor.png"}})
        cmds.setAttr(f"{tint}.operation", 2)  # a divide is no tint
        reading = MatManifest.reading(self.mat)
        self.assertEqual(reading["maps"], [])
        self.assertIn("multiplyDivide", " ".join(reading["unread"]))

    def test_two_images_blended_state_no_map_and_say_why(self):
        blend = cmds.shadingNode("blendColors", asUtility=True)
        cmds.connectAttr(f"{self._file('T_A.png')}.outColor", f"{blend}.color1")
        cmds.connectAttr(f"{self._file('T_B.png')}.outColor", f"{blend}.color2")
        cmds.connectAttr(f"{blend}.output", f"{self.mat}.baseColor")
        reading = MatManifest.reading(self.mat)
        self.assertEqual(reading["maps"], [])
        self.assertEqual(len(reading["unread"]), 1)
        self.assertTrue(reading["unread"][0].startswith("baseColor:"), reading["unread"])

    def test_a_tiled_image_is_stated_by_its_pattern_and_tiles(self):
        folder = os.path.join(tempfile.gettempdir(), "mm_reading_tiles")
        written = ptk.MaterialCorpus.write_images(ptk.MaterialCorpus.case("tiled"), folder)
        self.addCleanup(__import__("shutil").rmtree, folder, True)
        tiled = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{tiled}.uvTilingMode", 3)
        cmds.setAttr(f"{tiled}.fileTextureName", sorted(written.values())[0].replace("\\", "/"), type="string")
        cmds.connectAttr(f"{tiled}.outColor", f"{self.mat}.baseColor")
        (stated,) = MatManifest.reading(self.mat)["maps"]
        self.assertEqual(os.path.basename(stated["file"]), "T_Tiled.<UDIM>.png")
        self.assertEqual(
            os.path.normcase(os.path.dirname(stated["file"])), os.path.normcase(os.path.abspath(folder))
        )

    def test_the_file_node_behind_each_map_is_named(self):
        color, packed = self._file("T_BaseColor.png"), self._file("T_ORM.png")
        cmds.connectAttr(f"{color}.outColor", f"{self.mat}.baseColor")
        cmds.connectAttr(f"{packed}.outColorG", f"{self.mat}.specularRoughness")
        self.assertEqual(MatManifest._channel_file_nodes(self.mat), {"baseColor": color, "roughness": packed})

    def test_a_shader_no_table_row_names_reads_as_no_maps(self):
        weird = cmds.shadingNode("useBackground", asShader=True, name="rd_weird")
        self.assertEqual(MatManifest.reading(weird)["maps"], [])
        self.assertEqual(MatManifest.reading("definitely_not_here")["maps"], [])

    def test_the_table_names_every_slot_the_attribute_map_declares(self):
        from mayatk.mat_utils.shader_attribute_map import ShaderAttributeMap

        def held(answer):
            """The channel a slot holds where no selector says otherwise: the
            first of a slot that holds two, a choice's ``else``."""
            if isinstance(answer, list):
                answer = answer[0]
            if isinstance(answer, dict) and "by" in answer:
                answer = answer["else"]
            return answer["name"] if isinstance(answer, dict) else answer

        for node_type, attrs in ShaderAttributeMap.SHADER_ATTRS.items():
            row = MatManifest.NODE_TABLE[node_type]
            self.assertEqual(row["kind"], "shader")
            for channel, slot in attrs._asdict().items():
                if slot is None:
                    continue
                self.assertEqual(held(row["inputs"][slot[0]]), channel, (node_type, slot))
        for (node_type, channel), slots in ShaderAttributeMap.SLOT_ALTERNATES.items():
            for attr, _ in slots:
                self.assertEqual(held(MatManifest.NODE_TABLE[node_type]["inputs"][attr]), channel)
        # A channel sampled off another slot's image: that slot holds it too,
        # where the selector says so, and the channel's own slots pass by.
        for (node_type, channel), (selector, selects, slot, output) in ShaderAttributeMap.SELECTED_SOURCES.items():
            inputs = MatManifest.NODE_TABLE[node_type]["inputs"]
            self.assertEqual(
                inputs[slot][1], {"by": selector, "when": {str(selects): {"name": channel, "output": output}}}
            )
            own = [attr for attr, answer in inputs.items() if attr != slot and held(answer) == channel]
            self.assertTrue(own)
            for attr in own:
                self.assertEqual(inputs[attr], {"by": selector, "when": {str(selects): None}, "else": channel})
            self.assertIn(selector, MatManifest._ASKED)


class TestTheDeliveryStatesHowAMapIsRead(MayaTkTestCase):
    """``MaterialRecords.entries`` states a material's reading: a packed or an
    inverted map with how it is read, and a height map never as a normal."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="dl_cube")[0]
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="dl_mat")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="dl_matSG")
        cmds.connectAttr(f"{self.mat}.outColor", f"{group}.surfaceShader", force=True)
        cmds.sets(self.cube, edit=True, forceElement=group)
        self.root = cmds.workspace(query=True, rootDirectory=True)

    def _file(self, name, **attrs):
        node = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        path = os.path.join(self.root, "maps", name).replace("\\", "/")
        cmds.setAttr(f"{node}.fileTextureName", path, type="string")
        for attr, value in attrs.items():
            cmds.setAttr(f"{node}.{attr}", value)
        return node

    def _entry(self, notes=None):
        from mayatk.env_utils.material_records import MaterialRecords

        (entry,) = MaterialRecords.entries([self.cube], notes=notes)
        return entry

    def test_a_packed_map_is_stated_with_each_roles_component(self):
        packed = self._file("T_Packed.png")
        cmds.connectAttr(f"{packed}.outColorG", f"{self.mat}.specularRoughness")
        cmds.connectAttr(f"{packed}.outColorB", f"{self.mat}.metalness")
        entry = self._entry()
        self.assertEqual((entry["roughnessTexture"], entry["metallicTexture"]), ("T_Packed.png", "T_Packed.png"))
        self.assertEqual(entry["reads"], {"roughness": {"output": "g"}, "metallic": {"output": "b"}})

    def test_a_plain_scalar_map_states_no_read(self):
        cmds.connectAttr(f"{self._file('T_Roughness.png')}.outColorR", f"{self.mat}.specularRoughness")
        entry = self._entry()
        self.assertEqual(entry["roughnessTexture"], "T_Roughness.png")
        self.assertNotIn("reads", entry)

    def test_an_inverted_map_is_stated_inverted(self):
        reverse = cmds.shadingNode("reverse", asUtility=True)
        cmds.connectAttr(f"{self._file('T_Gloss.png')}.outColorR", f"{reverse}.inputX")
        cmds.connectAttr(f"{reverse}.outputX", f"{self.mat}.specularRoughness")
        entry = self._entry()
        self.assertEqual(entry["roughnessTexture"], "T_Gloss.png")
        self.assertEqual(entry["reads"], {"roughness": {"scale": -1.0, "bias": 1.0}})

    def test_a_height_map_is_no_normal_texture(self):
        bump = cmds.shadingNode("bump2d", asUtility=True)
        cmds.connectAttr(f"{self._file('T_Height.png', alphaIsLuminance=True)}.outAlpha", f"{bump}.bumpValue")
        cmds.connectAttr(f"{bump}.outNormal", f"{self.mat}.normalCamera")
        self.assertNotIn("normalTexture", self._entry())

    def test_the_placement_of_its_maps_is_still_stated(self):
        color = self._file("T_BaseColor.png")
        place = cmds.shadingNode("place2dTexture", asUtility=True)
        cmds.connectAttr(f"{place}.outUV", f"{color}.uvCoord")
        cmds.setAttr(f"{place}.repeatUV", 2.0, 3.0, type="double2")
        cmds.connectAttr(f"{color}.outColor", f"{self.mat}.baseColor")
        self.assertEqual(self._entry()["uvTransform"]["scale"], [2.0, 3.0])


class TestProcessMaterial(MayaTkTestCase):
    """_process_material — single-material introspection used by MatSnapshot."""

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("lambert", asShader=True, name="pm_lambert")

    def test_unmapped_shader_returns_empty(self):
        weird = cmds.shadingNode("useBackground", asShader=True, name="pm_weird")
        self.assertEqual(MatManifest._process_material(weird), {})

    def test_no_textures_connected_returns_empty(self):
        # Lambert exists but no file nodes are wired.
        self.assertEqual(MatManifest._process_material(self.mat), {})

    def test_nonexistent_material_returns_empty(self):
        """Operating on a deleted/never-existed material must not crash."""
        # Module catches RuntimeError from cmds.nodeType.
        self.assertEqual(MatManifest._process_material("definitely_not_here"), {})


class TestRestore(MayaTkTestCase):
    """MatManifest.restore — reconnect file nodes from manifest entries."""

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("lambert", asShader=True, name="rs_lambert")
        self.tex_path = os.path.join(tempfile.gettempdir(), "rs_test.png").replace(
            "\\", "/"
        )

    def test_restore_empty_manifest_returns_zero(self):
        result = MatManifest.restore(self.mat, {"materials": {}})
        self.assertEqual(result, 0)

    def test_restore_missing_entry_returns_zero(self):
        # Manifest has SOME material but not the one we're restoring onto.
        result = MatManifest.restore(
            self.mat, {"materials": {"other_mat": {"baseColor": "x.png"}}}
        )
        self.assertEqual(result, 0)

    def test_restore_unmapped_shader_returns_zero(self):
        """Restore on a shader type not in the mapping returns 0 cleanly."""
        weird = cmds.shadingNode("useBackground", asShader=True, name="rs_weird")
        result = MatManifest.restore(
            weird, {"materials": {weird: {"baseColor": "x.png"}}}
        )
        self.assertEqual(result, 0)

    def test_restore_creates_file_node_and_connects(self):
        manifest = {
            "materials": {
                self.mat: {"baseColor": self.tex_path},
            }
        }
        result = MatManifest.restore(self.mat, manifest)
        self.assertEqual(result, 1)

        # baseColor on lambert maps to .color — should now be driven by a file node.
        conns = (
            cmds.listConnections(
                f"{self.mat}.color", source=True, plugs=False, type="file"
            )
            or []
        )
        self.assertEqual(len(conns), 1)
        # Path should match what we asked for.
        actual_path = cmds.getAttr(f"{conns[0]}.fileTextureName")
        self.assertEqual(
            os.path.normpath(actual_path).lower(),
            os.path.normpath(self.tex_path).lower(),
        )

    def test_a_height_map_is_restored_through_a_bump_node(self):
        """``bump`` is the manifest's word for a height map (``reading``): it
        drives the normal input through a ``bump2d`` in bump mode, and reads
        back as the height map it is."""
        self.assertEqual(MatManifest.restore(self.mat, {"materials": {self.mat: {"bump": self.tex_path}}}), 1)
        (bump,) = cmds.listConnections(f"{self.mat}.normalCamera", source=True, destination=False)
        self.assertEqual((cmds.nodeType(bump), cmds.getAttr(f"{bump}.bumpInterp")), ("bump2d", 0))
        self.assertEqual(list(MatManifest._process_material(self.mat)), ["bump"])

    def test_a_bump_and_a_normal_map_are_restored_one_over_the_other(self):
        """Stated together, the bump perturbs the normal map, whichever the
        manifest lists first; alone, a bump replaces what drove the input."""
        slots = {"bump": self.tex_path, "normal": self.tex_path.replace("rs_test", "rs_normal")}
        for first in ("bump", "normal"):
            with self.subTest(first=first):
                mat = cmds.shadingNode("lambert", asShader=True, name=f"rs_both_{first}")
                ordered = {key: slots[key] for key in sorted(slots, key=lambda k: k != first)}
                self.assertEqual(MatManifest.restore(mat, {"materials": {mat: ordered}}), 2)
                read = {k: os.path.basename(v) for k, v in MatManifest._process_material(mat).items()}
                self.assertEqual(read, {"bump": "rs_test.png", "normal": "rs_normal.png"})
        self.assertEqual(MatManifest.restore(mat, {"materials": {mat: {"bump": self.tex_path}}}), 1)
        self.assertEqual(list(MatManifest._process_material(mat)), ["bump"])

    def test_restore_source_mat_name_aliases_lookup(self):
        """When the material was renamed after manifest capture, source_mat_name
        provides the original key to look up."""
        manifest = {
            "materials": {
                "original_name": {"baseColor": self.tex_path},
            }
        }
        # The new material doesn't match the key directly — but source_mat_name does.
        result = MatManifest.restore(
            self.mat, manifest, source_mat_name="original_name"
        )
        self.assertEqual(result, 1)


class TestWire(MayaTkTestCase):
    """``MatManifest.wire``: a reading's maps built on a shader with nodes, so
    that what ``reading`` then states of it is the maps it was given."""

    INVERTED = {"scale": -1.0, "bias": 1.0}

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="wr_mat")
        self.root = os.path.join(tempfile.gettempdir(), "wr_maps").replace("\\", "/")

    def _map(self, channel, name, **read):
        return dict({"channel": channel, "file": f"{self.root}/{name}"}, **read)

    def _read_back(self, mat=None):
        reading = MatManifest.reading(mat or self.mat)
        return [
            dict(stated, file=stated["file"].replace("\\", "/")) for stated in reading["maps"]
        ], reading.get("unread")

    def _round_trip(self, maps, mat=None):
        self.assertEqual(MatManifest.wire(mat or self.mat, maps), [])
        read, unread = self._read_back(mat)
        key = lambda stated: stated["channel"]  # noqa: E731
        self.assertEqual(sorted(read, key=key), sorted(maps, key=key))
        self.assertIsNone(unread)

    def test_a_whole_image_drives_its_channel(self):
        self._round_trip([self._map("baseColor", "crate.png"), self._map("roughness", "rough.png")])

    def test_a_component_is_read_from_the_file_nodes_own_plug(self):
        maps = [
            self._map("roughness", "pack.png", output="g"),
            self._map("metallic", "pack.png", output="b"),
        ]
        self._round_trip(maps)
        self.assertEqual(len(cmds.ls(type="file")), 1, "one file node for one image")
        self.assertEqual(cmds.ls(type="reverse"), [])

    def test_an_inversion_is_a_reverse_node_never_a_new_image(self):
        self._round_trip([self._map("roughness", "gloss.png", **self.INVERTED)])
        self.assertEqual(len(cmds.ls(type="reverse")), 1)

    def test_a_component_inverted_is_both(self):
        self._round_trip(
            [
                self._map("metallic", "mask.png"),
                self._map("roughness", "mask.png", output="a", **self.INVERTED),
            ]
        )

    def test_opacity_is_the_alpha_where_stated_else_the_gray_image(self):
        self._round_trip([self._map("baseColor", "leaf.png"), self._map("opacity", "leaf.png", output="a")])
        cmds.file(new=True, force=True)
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="wr_mat")
        self._round_trip([self._map("opacity", "mask.png")])

    def test_a_classic_shaders_opacity_is_built_on_its_transparency(self):
        lambert = cmds.shadingNode("lambert", asShader=True, name="wr_lambert")
        self._round_trip([self._map("opacity", "leaf.png", output="a")], lambert)
        cmds.file(new=True, force=True)
        lambert = cmds.shadingNode("lambert", asShader=True, name="wr_lambert")
        self._round_trip([self._map("opacity", "pack.png", output="g")], lambert)

    def test_a_normal_map_is_a_tangent_space_bump_node(self):
        self._round_trip([self._map("normal", "crate_n.png")])
        (bump,) = cmds.listConnections(f"{self.mat}.normalCamera", source=True, destination=False)
        self.assertEqual((cmds.nodeType(bump), cmds.getAttr(f"{bump}.bumpInterp")), ("bump2d", 1))

    def test_a_usd_preview_surfaces_normal_is_the_image_unpacked(self):
        """Its normal input takes the tangent-space normal itself: the image's
        color through the file node's gain 2 and offset -1, as mayaUsd's
        import builds it -- never a bump node. Added: 2026-12-09"""
        cmds.loadPlugin("mayaUsdPlugin", quiet=True)
        preview = cmds.shadingNode("usdPreviewSurface", asShader=True, name="wr_preview")
        self._round_trip([self._map("baseColor", "crate.png"), self._map("normal", "crate_n.png")], preview)
        (file_node,) = cmds.listConnections(f"{preview}.normal", source=True, destination=False)
        self.assertEqual(cmds.nodeType(file_node), "file")
        self.assertEqual(cmds.getAttr(f"{file_node}.colorGain")[0], (2.0, 2.0, 2.0))
        self.assertEqual(cmds.getAttr(f"{file_node}.colorOffset")[0], (-1.0, -1.0, -1.0))
        self.assertEqual(cmds.ls(type="bump2d"), [])
        # A height map is no tangent-space normal: refused, nothing built.
        height = self._map("bump", "height.png")
        self.assertFalse(MatManifest.builds("usdPreviewSurface", height))
        (why,) = MatManifest.wire(preview, [height])
        self.assertIn("never a height", why)
        self.assertEqual(cmds.ls(type="bump2d"), [])

    def test_a_bump_goes_over_the_normal_map_whichever_is_listed_first(self):
        self._round_trip([self._map("bump", "height.png"), self._map("normal", "crate_n.png")])

    def test_a_data_channels_new_file_node_reads_raw_values(self):
        MatManifest.wire(self.mat, [self._map("roughness", "rough.png"), self._map("baseColor", "crate.png")])
        spaces = {
            os.path.basename(cmds.getAttr(f"{node}.fileTextureName")): cmds.getAttr(f"{node}.colorSpace")
            for node in cmds.ls(type="file")
        }
        self.assertEqual(spaces["rough.png"], "Raw")
        self.assertNotEqual(spaces["crate.png"], "Raw")

    def test_a_material_of_its_own_nodes_takes_none_another_material_reads(self):
        """A hand-off into a scene that reads the same image: its material took
        the node already there, with that one's tiling and color space (a
        roughness read as color), and an edit to either then changed both.
        Added: 2026-12-07"""
        shared = {}
        for attr, name in (("baseColor", "crate.png"), ("specularRoughness", "pack.png")):
            node = shared[name] = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
            cmds.setAttr(f"{node}.fileTextureName", self._map("baseColor", name)["file"], type="string")
            cmds.setAttr(f"{node}.colorSpace", "sRGB", type="string")
        other = cmds.shadingNode("standardSurface", asShader=True, name="wr_other")
        cmds.connectAttr(f"{shared['crate.png']}.outColor", f"{other}.baseColor")
        cmds.connectAttr(f"{shared['pack.png']}.outColorR", f"{other}.specularRoughness")
        maps = [
            self._map("baseColor", "crate.png"),
            self._map("opacity", "crate.png", output="a"),
            self._map("roughness", "pack.png", output="g"),
            self._map("metallic", "pack.png", output="b"),
        ]
        self.assertEqual(MatManifest.wire(self.mat, maps, own_nodes=True), [])
        read, unread = self._read_back()
        self.assertEqual({m["channel"] for m in read}, {m["channel"] for m in maps})
        self.assertIsNone(unread)
        own = set(cmds.ls(cmds.listHistory(self.mat), type="file"))
        self.assertFalse(own & set(shared.values()))
        self.assertEqual(len(own), 2, "one node for one image")
        spaces = {os.path.basename(cmds.getAttr(f"{n}.fileTextureName")): cmds.getAttr(f"{n}.colorSpace") for n in own}
        self.assertEqual(spaces["pack.png"], "Raw")
        # A graph put back on its own scene takes the nodes that are there.
        self.assertEqual(MatManifest.wire(self.mat, maps[:1]), [])
        self.assertEqual(len(cmds.ls(type="file")), 4)

    def test_a_channel_the_shader_has_no_input_for_is_said_with_who_takes_it(self):
        lambert = cmds.shadingNode("lambert", asShader=True, name="wr_lambert")
        refused = MatManifest.wire(lambert, [self._map("coat", "coat.png"), self._map("baseColor", "crate.png")])
        self.assertEqual(len(refused), 1)
        self.assertTrue(refused[0].startswith("coat:"), refused)
        self.assertIn("lambert", refused[0])
        self.assertIn("standardSurface", refused[0])
        self.assertEqual([stated["channel"] for stated in self._read_back(lambert)[0]], ["baseColor"])

    def test_a_map_the_input_refuses_leaves_nothing_behind(self):
        """Its file, the file's placement and an inversion were made before the
        input refused the map (a locked plug), and stayed in the scene."""
        made = ("file", "place2dTexture", "reverse", "bump2d")
        for channel, read in (("roughness", self.INVERTED), ("baseColor", {}), ("normal", {})):
            with self.subTest(channel):
                attr = {"roughness": "specularRoughness", "baseColor": "baseColor", "normal": "normalCamera"}[channel]
                cmds.setAttr(f"{self.mat}.{attr}", lock=True)
                before = set(cmds.ls(type=made))
                refused = MatManifest.wire(self.mat, [self._map(channel, f"{channel}_locked.png", **read)])
                self.assertEqual(len(refused), 1, refused)
                self.assertEqual(set(cmds.ls(type=made)), before)
                cmds.setAttr(f"{self.mat}.{attr}", lock=False)

    def test_any_scale_and_bias_is_built_and_read_back(self):
        """A gain is a multiply by one number, before or after an inversion: every
        scale and bias is some such chain (``ptk.MaterialFamilies.turn_of``)."""
        reads = (
            {"scale": 0.5},
            {"scale": 2.0, "bias": 0.5},
            {"scale": -0.5, "bias": 1.0},
            {"output": "g", "scale": 3.0},
        )
        for read in reads:
            with self.subTest(read=read):
                cmds.file(new=True, force=True)
                self.mat = cmds.shadingNode("standardSurface", asShader=True, name="wr_mat")
                self._round_trip([self._map("roughness", "rough.png", **read)])
        cmds.file(new=True, force=True)
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="wr_mat")
        self._round_trip([self._map("baseColor", "crate.png", scale=0.5)])
        (gain,) = cmds.ls(type="multiplyDivide")
        self.assertEqual(cmds.getAttr(f"{gain}.input2")[0], (0.5, 0.5, 0.5), "a color's gain is on all three")

    def test_a_gain_on_a_slot_that_holds_the_inverse_is_built_under_its_inversion(self):
        lambert = cmds.shadingNode("lambert", asShader=True, name="wr_lambert")
        self._round_trip([self._map("opacity", "leaf.png", output="a", scale=0.5)], lambert)
        self.assertEqual(len(cmds.ls(type="reverse")), 1, "a transparency is one minus the gained alpha")

    def test_a_refused_gain_leaves_nothing_behind(self):
        made = ("file", "place2dTexture", "reverse", "multiplyDivide")
        cmds.setAttr(f"{self.mat}.specularRoughness", lock=True)
        before = set(cmds.ls(type=made))
        refused = MatManifest.wire(self.mat, [self._map("roughness", "rough.png", scale=2.0, bias=0.5)])
        self.assertEqual(len(refused), 1, refused)
        self.assertEqual(set(cmds.ls(type=made)), before)
        cmds.setAttr(f"{self.mat}.specularRoughness", lock=False)

    def test_a_texture_slot_takes_a_whole_image_and_says_what_it_cannot(self):
        from mayatk.mat_utils._mat_utils import MatUtils

        try:
            shader = MatUtils.create_stingray_shader("wr_stingray")
        except RuntimeError as error:  # no shaderFX plugin on this install
            self.skipTest(f"StingrayPBS unavailable: {error}")
        refused = MatManifest.wire(
            shader,
            [self._map("baseColor", "crate.png"), self._map("roughness", "pack.png", output="g")],
        )
        self.assertEqual(len(refused), 1)
        self.assertTrue(refused[0].startswith("roughness:"), refused)
        self.assertIn("StingrayPBS", refused[0])
        self.assertIn("standardSurface", refused[0])
        self.assertEqual([stated["channel"] for stated in self._read_back(shader)[0]], ["baseColor"])

    def test_a_surface_shader_builds_any_read_it_has_an_input_for(self):
        """``builds``: what ``wire`` builds on a type, asked before any shader
        is there, so a receiver knows which maps need nothing prepared."""
        cases = [
            self._map("baseColor", "crate.png"),
            self._map("roughness", "pack.png", output="g"),
            self._map("roughness", "gloss.png", **self.INVERTED),
            self._map("normal", "crate_n.png"),
            self._map("bump", "height.png"),
            self._map("opacity", "leaf.png", output="a"),
            self._map("coat", "coat.png"),
        ]
        for stated in cases:
            self.assertTrue(MatManifest.builds("standardSurface", stated), stated)
            self.assertTrue(MatManifest.builds("openPBRSurface", stated), stated)
            # and ``wire`` does build it
            cmds.file(new=True, force=True)
            shader = cmds.shadingNode("standardSurface", asShader=True, name="wr_built")
            self.assertEqual(MatManifest.wire(shader, [stated]), [], stated)

    def test_what_a_shader_does_not_build_is_left_to_its_engine_or_refused(self):
        refusals = [
            self._map("normal", "crate_n.png", output="g"),  # a normal map is read whole
            self._map("normal", "crate_n.png", scale=0.5),  # and as it is
        ]
        for stated in refusals:
            self.assertFalse(MatManifest.builds("standardSurface", stated), stated)
            cmds.file(new=True, force=True)
            shader = cmds.shadingNode("standardSurface", asShader=True, name="wr_built")
            self.assertEqual(len(MatManifest.wire(shader, [stated])), 1, stated)
        # A ShaderFX input binds one whole image: anything else is its engine's to prepare.
        whole = [
            self._map("baseColor", "crate.tga"),
            self._map("metallic", "metal.png", output="r"),
            self._map("ambientOcclusion", "ao.png"),
            self._map("normal", "crate_n.png"),
        ]
        for stated in whole + [self._map("opacity", "crate.tga", output="a")]:
            self.assertTrue(MatManifest.builds("StingrayPBS", stated), stated)
        parts = [
            self._map("roughness", "pack.png", output="g"),
            self._map("roughness", "gloss.png", **self.INVERTED),
            self._map("opacity", "cutout.png"),
            self._map("bump", "height.png"),
            self._map("baseColor", "crate.tga", scale=0.5),
        ]
        for stated in parts:
            self.assertFalse(MatManifest.builds("StingrayPBS", stated), stated)
        self.assertTrue(MatManifest.builds("standardSurface", self._map("roughness", "rough.png", scale=2.0, bias=0.5)))
        self.assertFalse(MatManifest.builds("useBackground", self._map("baseColor", "crate.png")))
        # An occlusion has no input of its own there: it is multiplied into the base color.
        occlusion = self._map("ambientOcclusion", "ao.png")
        self.assertTrue(MatManifest.builds("standardSurface", occlusion))
        self.assertFalse(MatManifest.builds("useBackground", occlusion))
        cmds.file(new=True, force=True)
        shader = cmds.shadingNode("standardSurface", asShader=True, name="wr_built")
        self.assertEqual(MatManifest.wire(shader, [occlusion]), [])

    def test_a_shader_of_no_known_type_refuses_every_map(self):
        weird = cmds.shadingNode("useBackground", asShader=True, name="wr_weird")
        self.assertEqual(len(MatManifest.wire(weird, [self._map("baseColor", "crate.png")])), 1)
        self.assertEqual(len(MatManifest.wire("definitely_not_here", [self._map("baseColor", "crate.png")])), 1)


class TestWhatTheSceneGives(MayaTkTestCase):
    """A material's network ends where the scene begins: what a rig or keys give it is
    one number a frame (``ptk.MaMaterials.of_scene``'s rule, asked of live nodes), and
    a map that number multiplies is that map with a gain."""

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="sg_mat")
        self.tex = cmds.shadingNode("file", asTexture=True, isColorManaged=True, name="sg_tex")
        self.path = os.path.join(tempfile.gettempdir(), "sg_maps", "shadow.png").replace("\\", "/")
        cmds.setAttr(f"{self.tex}.fileTextureName", self.path, type="string")
        self.over = cmds.shadingNode("multiplyDivide", asUtility=True, name="sg_over")
        for axis in "XYZ":
            cmds.connectAttr(f"{self.tex}.outAlpha", f"{self.over}.input1{axis}")
        cmds.connectAttr(f"{self.over}.output", f"{self.mat}.opacity")

    def _rig(self):
        """A control's attribute times a keyed number, into the gain: a fade as a rig wires it."""
        control = cmds.spaceLocator(name="sg_control")[0]
        cmds.addAttr(control, longName="fade", attributeType="double", keyable=True, defaultValue=0.5)
        cube = cmds.polyCube(name="sg_driven")[0]
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0.5)
        fade = cmds.createNode("multDoubleLinear", name="sg_fade")
        cmds.connectAttr(f"{control}.fade", f"{fade}.input1")
        cmds.connectAttr(f"{cube}.translateX", f"{fade}.input2")
        for axis in "XYZ":
            cmds.connectAttr(f"{fade}.output", f"{self.over}.input2{axis}")
        return control

    def _maps(self):
        reading = MatManifest.reading(self.mat)
        return {m["channel"]: dict(m, file=m["file"].replace("\\", "/")) for m in reading["maps"]}, reading.get("unread")

    def test_a_map_the_scene_multiplies_is_that_map_with_a_gain(self):
        self._rig()
        maps, unread = self._maps()
        self.assertIsNone(unread)
        named = {"image": "sg_tex", "multiply": "sg_over"}  # the names its two nodes were given
        self.assertEqual(
            maps, {"opacity": {"channel": "opacity", "file": self.path, "output": "a", "scale": 0.25, "names": named}}
        )
        self.assertTrue(MatManifest.driven(self.mat))

    def test_the_network_ends_where_the_scene_begins(self):
        self._rig()
        nodes = {node["id"] for node in MatManifest._graph(self.mat)["nodes"]}
        self.assertFalse({"sg_control", "sg_driven", "sg_drivenShape", "sg_fade"} & nodes, nodes)

    def test_a_number_the_material_holds_is_none_of_the_scenes(self):
        cmds.setAttr(f"{self.over}.input2", 0.5, 0.5, 0.5, type="double3")
        maps, _unread = self._maps()
        self.assertEqual(maps["opacity"].get("scale"), 0.5)
        self.assertFalse(MatManifest.driven(self.mat))

    def test_a_keyed_input_of_the_shader_keeps_its_value(self):
        # It went missing from the values, the key's curve standing in its place. Added: 2026-12-19
        cmds.setKeyframe(self.mat, attribute="specularRoughness", time=1, value=0.2)
        cmds.currentTime(1)
        reading = MatManifest.reading(self.mat)
        self.assertAlmostEqual(reading["props"].get("roughness"), 0.2, places=6)
        self.assertIsNone(reading.get("unread"))

    def test_keys_on_any_of_its_nodes_drive_it(self):
        self.assertFalse(MatManifest.driven(self.mat))
        cmds.setKeyframe(self.mat, attribute="specularRoughness", time=1, value=0.2)
        self.assertTrue(MatManifest.driven(self.mat))
        cmds.file(new=True, force=True)
        self.setUp()
        placed = cmds.shadingNode("place2dTexture", asUtility=True, name="sg_placed")
        cmds.connectAttr(f"{placed}.outUV", f"{self.tex}.uvCoord")
        self.assertFalse(MatManifest.driven(self.mat))
        cmds.setKeyframe(placed, attribute="offsetU", time=1, value=0.0)
        self.assertTrue(MatManifest.driven(self.mat), "a scrolling image is the scene's too")


class TestWhatAHostFeedsForItself(MayaTkTestCase):
    """A shader input the host or this toolkit's engine feeds for itself is no
    map of the material that nobody could place: the reading does not say it."""

    def test_the_engines_holder_of_a_packed_map_is_not_said(self):
        from mayatk.mat_utils.game_shader import GameShader

        mat = cmds.shadingNode("standardSurface", asShader=True, name="hf_mat")
        packed = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{packed}.fileTextureName", "C:/t/Crate_ORM.png", type="string")
        cmds.connectAttr(f"{packed}.outColorG", f"{mat}.specularRoughness")
        engine = GameShader(log_level="WARNING")
        for holder in ("ORM_Map", "MSAO_Map", "MRAO_Map", "Metallic_Smoothness_Map"):
            engine._ensure_fbx_safe_connection(packed, mat, holder)
        reading = MatManifest.reading(mat)
        self.assertEqual([stated["channel"] for stated in reading["maps"]], ["roughness"])
        self.assertNotIn("unread", reading)

    def test_a_stingrays_own_lookups_are_not_said(self):
        from mayatk.mat_utils._mat_utils import MatUtils

        try:
            shader = MatUtils.create_stingray_shader("hf_stingray")
        except RuntimeError as error:  # no shaderFX plugin on this install
            self.skipTest(f"StingrayPBS unavailable: {error}")
        for lookup in ("TEX_global_diffuse_cube", "TEX_global_specular_cube", "TEX_brdf_lut"):
            if not cmds.attributeQuery(lookup, node=shader, exists=True):
                continue
            if not cmds.listConnections(f"{shader}.{lookup}", source=True, destination=False):
                node = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
                cmds.setAttr(f"{node}.fileTextureName", f"C:/t/{lookup}.dds", type="string")
                cmds.connectAttr(f"{node}.outColor", f"{shader}.{lookup}", force=True)
        self.assertNotIn("unread", MatManifest.reading(shader))


class TestRestoreOpacityWiring(MayaTkTestCase):
    """Opacity must be driven by the image's ALPHA, never by its color.

    Regression (live report, Blender->Maya bridge): every PBR shader here
    declares ``opacity`` as ``outAlpha``, but the attribute is a float3
    (``standardSurface.opacity``), so the declared connection failed on type and
    restore's old blanket fallback retried on ``outColor`` -- wiring the
    texture's RGB into opacity, so color drove transparency on every rebuilt
    cutout material.
    """

    def setUp(self):
        super().setUp()
        # Scoped TempArtifacts, not a fixed name in the temp dir: the runner can
        # execute modules concurrently (--jobs), and two processes sharing one
        # hard-coded path would race on the very bytes under test.
        self.artifacts = ptk.TempArtifacts("mtk_opacity_tex", policy="scoped")
        self.rgba = self._png(self.artifacts.path(extension=".png"), alpha=True)
        self.gray = self._png(self.artifacts.path(extension=".png"), alpha=False)

    def tearDown(self):
        self.artifacts.cleanup()
        super().tearDown()

    @staticmethod
    def _png(path, alpha):
        """A real on-disk PNG; ``alpha`` decides whether it has an alpha channel.

        Written for real because the behavior under test reads ``fileHasAlpha``,
        which only a loadable image reports honestly.
        """
        path = path.replace("\\", "/")
        pixel = bytes((128, 128, 128, 128) if alpha else (128, 128, 128))
        with open(path, "wb") as fh:
            fh.write(ptk.ImgUtils.encode_png(pixel * 64, 8, 8, channels=len(pixel)))
        return path

    @staticmethod
    def _driven_by(node, attr):
        """Source plugs on ``node.attr`` -- the parent's, else its children's.

        ``listConnections`` on a compound PARENT reports nothing when only the
        children are connected (verified live), so a broadcast must be read per
        child or the assertion measures the query, not the wiring.
        """
        direct = (
            cmds.listConnections(
                f"{node}.{attr}", source=True, destination=False, plugs=True
            )
            or []
        )
        if direct:
            return direct
        found = []
        for child in cmds.attributeQuery(attr, node=node, listChildren=True) or []:
            found.extend(
                cmds.listConnections(
                    f"{node}.{child}", source=True, destination=False, plugs=True
                )
                or []
            )
        return found

    def test_opacity_is_driven_by_alpha_not_color(self):
        mat = cmds.shadingNode("standardSurface", asShader=True, name="op_ss")
        MatManifest.restore(
            mat, {"materials": {mat: {"baseColor": self.rgba, "opacity": self.rgba}}}
        )

        opacity = self._driven_by(mat, "opacity")
        self.assertTrue(opacity, "opacity was left unconnected")
        for plug in opacity:
            self.assertTrue(
                plug.endswith(".outAlpha"),
                f"opacity must come from outAlpha, got {plug}",
            )
        # float3 destination: every child driven, or the shader reads a partial.
        self.assertEqual(len(opacity), 3, opacity)

    def test_base_color_and_opacity_share_one_file_node(self):
        """A color-with-alpha map feeds both channels off ONE node, per socket."""
        mat = cmds.shadingNode("standardSurface", asShader=True, name="op_ss_share")
        MatManifest.restore(
            mat, {"materials": {mat: {"baseColor": self.rgba, "opacity": self.rgba}}}
        )
        base = self._driven_by(mat, "baseColor")
        opacity = self._driven_by(mat, "opacity")
        self.assertEqual([p.split(".")[-1] for p in base], ["outColor"])
        self.assertEqual(
            base[0].split(".")[0],
            opacity[0].split(".")[0],
            "baseColor and opacity must ride the same file node",
        )

    def test_stingray_cutout_reads_the_colour_alpha_in_any_key_order(self):
        """A transparent StingrayPBS takes the cutout off the colour map's ALPHA.

        Its ``opacity`` is a scalar uniform, never a write target
        (``ShaderAttributeMap.UNIFORM_SLOTS``); the per-pixel route is the
        ``use_opacity_map`` selector at 1, which ``select_color_alpha`` sets only
        once that file already drives ``TEX_color_map``. Key order is the
        producer's -- the Blender send's slot trace keys a manifest by node
        order -- so an ``opacity`` listed before ``baseColor`` found no colour
        map yet, was refused on the uniform, and the cutout rendered opaque
        while still in the transparent queue.
        """
        from mayatk.mat_utils._mat_utils import MatUtils

        for order in (("baseColor", "opacity"), ("opacity", "baseColor")):
            with self.subTest(order=order):
                try:
                    shader = MatUtils.create_stingray_shader(
                        f"op_sr_{order[0]}", opacity_mode="transparent"
                    )
                except RuntimeError as error:  # no shaderFX plugin on this install
                    self.skipTest(f"StingrayPBS unavailable: {error}")
                restored = MatManifest.restore(
                    shader,
                    {"materials": {shader: {field: self.rgba for field in order}}},
                )
                self.assertEqual(restored, 2)
                colour = self._driven_by(shader, "TEX_color_map")
                self.assertEqual([p.split(".")[-1] for p in colour], ["outColor"])
                self.assertEqual(cmds.getAttr(f"{shader}.use_opacity_map"), 1)
                self.assertEqual(self._driven_by(shader, "opacity"), [])

    def test_grayscale_opacity_map_gets_alpha_is_luminance(self):
        """Without it ``outAlpha`` is a constant 1 and the map does NOTHING."""
        mat = cmds.shadingNode("standardSurface", asShader=True, name="op_ss_gray")
        MatManifest.restore(mat, {"materials": {mat: {"opacity": self.gray}}})
        opacity = self._driven_by(mat, "opacity")
        self.assertTrue(opacity)
        file_node = opacity[0].split(".")[0]
        self.assertFalse(cmds.getAttr(f"{file_node}.fileHasAlpha"))
        self.assertTrue(cmds.getAttr(f"{file_node}.alphaIsLuminance"))

    def test_real_alpha_channel_is_not_overridden(self):
        mat = cmds.shadingNode("standardSurface", asShader=True, name="op_ss_real")
        MatManifest.restore(mat, {"materials": {mat: {"opacity": self.rgba}}})
        file_node = self._driven_by(mat, "opacity")[0].split(".")[0]
        self.assertTrue(cmds.getAttr(f"{file_node}.fileHasAlpha"))
        self.assertFalse(cmds.getAttr(f"{file_node}.alphaIsLuminance"))

    def test_scalar_channels_still_connect_directly(self):
        """Roughness/metalness ARE scalar attrs -- no broadcast, no regression.
        Read off ``outColorR``: a packed map's alpha is another channel."""
        mat = cmds.shadingNode("standardSurface", asShader=True, name="op_ss_scalar")
        MatManifest.restore(
            mat, {"materials": {mat: {"roughness": self.gray, "metallic": self.gray}}}
        )
        self.assertEqual(
            [p.split(".")[-1] for p in self._driven_by(mat, "specularRoughness")],
            ["outColorR"],
        )
        self.assertEqual(
            [p.split(".")[-1] for p in self._driven_by(mat, "metalness")],
            ["outColorR"],
        )

    def test_lambert_opacity_drives_transparency_from_alpha(self):
        """The classic shaders invert the channel, so they read outTransparency.

        Previously declared as ``outColor``, which wired the image's RGB into
        ``transparency`` -- the alpha was ignored and a white opacity map made
        the surface fully see-through instead of fully opaque.
        """
        mat = cmds.shadingNode("lambert", asShader=True, name="op_lambert")
        MatManifest.restore(mat, {"materials": {mat: {"opacity": self.rgba}}})
        self.assertEqual(
            [p.split(".")[-1] for p in self._driven_by(mat, "transparency")],
            ["outTransparency"],
        )

    def test_blinn_opacity_drives_transparency_from_alpha(self):
        mat = cmds.shadingNode("blinn", asShader=True, name="op_blinn")
        MatManifest.restore(mat, {"materials": {mat: {"opacity": self.rgba}}})
        self.assertEqual(
            [p.split(".")[-1] for p in self._driven_by(mat, "transparency")],
            ["outTransparency"],
        )

    def test_classic_opacity_promotes_luminance_on_alphaless_image(self):
        """outTransparency is 1-alpha, so it needs the same no-alpha rescue.

        Without it a grayscale mask reads a constant 1.0 alpha -> constant 0
        transparency, i.e. the connection exists and does nothing.
        """
        mat = cmds.shadingNode("lambert", asShader=True, name="op_lambert_gray")
        MatManifest.restore(mat, {"materials": {mat: {"opacity": self.gray}}})
        source = self._driven_by(mat, "transparency")[0].split(".")[0]
        self.assertTrue(cmds.getAttr(f"{source}.alphaIsLuminance"))


class TestLiveSlotCapture(MayaTkTestCase):
    """build / restore read the slot the NODE has, not only the declared one.

    ``ShaderAttributeMap.resolve_live_slot``: openPBR's normal is declared on
    the spec's ``geometryNormal`` while Maya 2025's node exposes the classic
    ``normalCamera``, and a masked StingrayPBS keeps its opacity on
    ``TEX_mask_map`` -- read off the declaration alone, both were dropped.
    """

    def setUp(self):
        super().setUp()
        self.tex_path = os.path.join(tempfile.gettempdir(), "ls_test.png").replace(
            "\\", "/"
        )
        self.cube = cmds.polyCube(name="ls_cube")[0]

    def _wear(self, shader):
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(self.cube, edit=True, forceElement=sg)

    def _same_path(self, path):
        return os.path.normpath(path).lower() == os.path.normpath(self.tex_path).lower()

    def test_an_openpbr_normal_round_trips(self):
        try:
            shader = cmds.shadingNode("openPBRSurface", asShader=True, name="ls_opbr")
        except RuntimeError as error:
            self.skipTest(f"openPBRSurface unavailable: {error}")
        if cmds.nodeType(shader) != "openPBRSurface":  # an `unknown` placeholder
            self.skipTest("openPBRSurface unavailable in this session")
        slot = next(
            a
            for a in ("geometryNormal", "normalCamera")
            if cmds.attributeQuery(a, node=shader, exists=True)
        )
        file_node = _connect_file_to(shader, slot, self.tex_path)
        self._wear(shader)

        manifest = MatManifest.build([self.cube])
        self.assertTrue(self._same_path(manifest["materials"][shader]["normal"]))

        cmds.delete(file_node)  # what a graph reload does to every input
        self.assertEqual(MatManifest.restore(shader, manifest), 1)
        # A surface shader's normal input takes a tangent-space bump node, as
        # the engine wires it; the file drives that.
        (bump,) = cmds.listConnections(f"{shader}.{slot}", source=True, destination=False)
        self.assertEqual((cmds.nodeType(bump), cmds.getAttr(f"{bump}.bumpInterp")), ("bump2d", 1))
        (driver,) = cmds.listConnections(
            f"{bump}.bumpValue", source=True, destination=False, type="file"
        )
        self.assertTrue(self._same_path(cmds.getAttr(f"{driver}.fileTextureName")))

    def test_a_masked_stingray_mask_map_is_captured_as_opacity(self):
        from mayatk.mat_utils._mat_utils import MatUtils

        try:
            shader = MatUtils.create_stingray_shader("ls_masked", opacity_mode="masked")
        except RuntimeError as error:  # no shaderFX plugin on this install
            self.skipTest(f"StingrayPBS unavailable: {error}")
        mask = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{mask}.fileTextureName", self.tex_path, type="string")
        cmds.connectAttr(f"{mask}.outColor", f"{shader}.TEX_mask_map", force=True)
        self._wear(shader)

        manifest = MatManifest.build([self.cube])
        self.assertTrue(self._same_path(manifest["materials"][shader]["opacity"]))

    def test_a_stingray_that_takes_its_opacity_off_the_color_maps_alpha_reads_it(self):
        """With ``use_opacity_map`` at 1 a ShaderFX opacity graph samples the
        color map's alpha and passes its own opacity slot by. No link says
        so, and a cutout built that way read back as no opacity map, so the
        next hop and a delivery carried it opaque (2026-12-03). With the
        selector at 0 the graph's own slot is read; the opaque graph has no
        selector."""
        from mayatk.mat_utils._mat_utils import MatUtils

        def channels(shader):
            reading = MatManifest.reading(shader)
            self.assertNotIn("unread", reading)
            return {stated["channel"]: stated for stated in reading["maps"]}

        for mode in ("transparent", "masked", None):
            with self.subTest(mode=mode):
                try:
                    shader = MatUtils.create_stingray_shader(f"ls_alpha_{mode}", opacity_mode=mode)
                except RuntimeError as error:  # no shaderFX plugin on this install
                    self.skipTest(f"StingrayPBS unavailable: {error}")
                _connect_file_to(shader, "TEX_color_map", self.tex_path)
                self.assertEqual(list(channels(shader)), ["baseColor"])
                if mode is None:
                    self.assertFalse(cmds.attributeQuery("use_opacity_map", node=shader, exists=True))
                    continue
                cmds.setAttr(f"{shader}.use_opacity_map", 1)
                read = channels(shader)
                self.assertEqual(list(read), ["baseColor", "opacity"])
                self.assertTrue(self._same_path(read["opacity"]["file"]))
                self.assertEqual(read["opacity"].get("output"), "a")
                self.assertEqual(read["baseColor"]["file"], read["opacity"]["file"])

        # The masked graph's own sampler, bound and passed by: the selector
        # reads the color map's alpha, and the mask map is no second opacity.
        mask_path = self.tex_path.replace("ls_test", "ls_mask")
        shader = "ls_alpha_masked"
        mask = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{mask}.fileTextureName", mask_path, type="string")
        cmds.connectAttr(f"{mask}.outColor", f"{shader}.TEX_mask_map", force=True)
        self.assertTrue(self._same_path(channels(shader)["opacity"]["file"]))
        cmds.setAttr(f"{shader}.use_opacity_map", 0)
        self.assertFalse(self._same_path(channels(shader)["opacity"]["file"]))


class TestFindOrCreateFileNode(MayaTkTestCase):
    """_find_or_create_file_node — dedupe before creating new file nodes."""

    def setUp(self):
        super().setUp()
        self.tex_path = os.path.join(tempfile.gettempdir(), "fc_test.png").replace(
            "\\", "/"
        )

    def test_creates_new_file_node_when_none_match(self):
        # Empty scene — should create one.
        fn = MatManifest._find_or_create_file_node(self.tex_path)
        self.assertTrue(cmds.objExists(fn))
        self.assertEqual(cmds.nodeType(fn), "file")
        path = cmds.getAttr(f"{fn}.fileTextureName")
        self.assertEqual(
            os.path.normpath(path).lower(),
            os.path.normpath(self.tex_path).lower(),
        )

    def test_reuses_existing_file_node_with_same_path(self):
        existing = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{existing}.fileTextureName", self.tex_path, type="string")

        result = MatManifest._find_or_create_file_node(self.tex_path)
        self.assertEqual(result, existing)

    def test_different_paths_create_separate_file_nodes(self):
        a = MatManifest._find_or_create_file_node(self.tex_path)
        other = self.tex_path.replace("fc_test", "fc_other")
        b = MatManifest._find_or_create_file_node(other)
        self.assertNotEqual(a, b)


class TestAnOcclusionMultipliedIntoBaseColor(MayaTkTestCase):
    """A surface shader has no occlusion input: this toolkit's engine gives it
    one by multiplying the occlusion into the base color (a ``multiplyDivide``).
    Read back, that left the base color unread ("two images mixed into one
    channel"), or, from a packed set, the occlusion unseen: the image Maya
    reads as data (``Raw``) is the occlusion, the other the base color.
    Fixed: 2026-12-04."""

    def setUp(self):
        super().setUp()
        self.artifacts = ptk.TempArtifacts("mtk_occlusion_tex", policy="scoped")

    def tearDown(self):
        self.artifacts.cleanup()
        super().tearDown()

    def _set(self, case):
        """The images of a corpus *case* on disk: ``{name: path}``."""
        folder = os.path.join(self.artifacts.dir_path(), case).replace("\\", "/")
        written = ptk.MaterialCorpus.write_images(ptk.MaterialCorpus.case(case), folder)
        return {name: path.replace("\\", "/") for name, path in written.items()}

    def _built(self, case, shader_type, only=None, **config):
        """The shader the engine builds of *case*'s images (*only*: those
        named), by *config* of the engine's."""
        from mayatk.mat_utils.game_shader import GameShader

        files = self._set(case)
        name = f"occ_{case}_{shader_type}_{len(only or files)}_{len(config)}"
        GameShader(log_level="WARNING").create_network(
            [path for file, path in files.items() if only is None or file in only],
            name=name,
            shader_type=shader_type,
            **config,
        )
        self.assertTrue(cmds.objExists(name), f"the engine built no {name}")
        return name, files

    @staticmethod
    def _image(path):
        """An image's name as the tests compare it: the engine writes a map
        it prepares under its type's own spelling (``Base_Color``)."""
        return os.path.basename(path).replace("_", "").lower()

    def _channels(self, reading):
        return {stated["channel"]: (self._image(stated["file"]), stated.get("output")) for stated in reading["maps"]}

    def test_the_table_reads_a_multiply_and_an_images_color_space(self):
        row = MatManifest.NODE_TABLE["multiplyDivide"]
        self.assertEqual(row["kind"], {"by": "operation", "when": {"1": "multiply"}})
        self.assertEqual(row["values"], {"input1": "a", "input2": "b"})
        self.assertEqual(MatManifest.NODE_TABLE["file"]["data"], {"by": "colorspace", "when": {"Raw": True}})
        arnold = MatManifest.NODE_TABLE["aiMultiply"]
        self.assertEqual(arnold["kind"], "multiply")
        self.assertEqual((arnold["inputs"], arnold["outputs"]), ({"input1": "a", "input2": "b"}, {"outColor": "out"}))
        self.assertEqual(arnold["values"], row["values"])
        for asked in ("operation", "input1", "input2"):
            self.assertIn(asked, MatManifest._ASKED)

    def test_the_engines_occlusion_reads_back_beside_its_base_color(self):
        for shader_type in ("standard_surface", "open_pbr"):
            with self.subTest(shader_type):
                mat, _ = self._built("occlusion_into_base_color", shader_type)
                reading = MatManifest.reading(mat)
                self.assertEqual(
                    self._channels(reading),
                    {
                        "baseColor": ("toccludedbasecolor.png", None),
                        "ambientOcclusion": ("toccludedao.png", None),
                    },
                )
                self.assertNotIn("unread", reading)
                self.assertEqual(ptk.MaterialReading.check(reading), [])

    def test_the_engines_packed_occlusion_reads_back_too(self):
        """The engine feeds a packed image's red into each component of the
        multiply's second input: one input, fed whole."""
        for shader_type in ("standard_surface", "open_pbr"):
            with self.subTest(shader_type):
                mat, _ = self._built("packed_occlusion", shader_type, orm_map=True)
                reading = MatManifest.reading(mat)
                self.assertEqual(
                    self._channels(reading),
                    {
                        "baseColor": ("tlitbasecolor.png", None),
                        "roughness": ("tlitorm.png", "g"),
                        "metallic": ("tlitorm.png", "b"),
                        "ambientOcclusion": ("tlitorm.png", "r"),
                    },
                )
                self.assertNotIn("unread", reading)

    def test_a_packed_set_the_engine_takes_apart_reads_back_map_for_map(self):
        """By default the engine writes a packed image's channels out as
        images of their own: four maps, the occlusion among them."""
        mat, _ = self._built("packed_occlusion", "standard_surface")
        reading = MatManifest.reading(mat)
        self.assertEqual(
            sorted(stated["channel"] for stated in reading["maps"]),
            ["ambientOcclusion", "baseColor", "metallic", "roughness"],
        )
        self.assertNotIn("unread", reading)

    def test_a_delivery_states_both_textures(self):
        mat, _ = self._built("occlusion_into_base_color", "standard_surface")
        statement = ptk.MaterialFamilies.statement(MatManifest.reading(mat))
        self.assertEqual(self._image(statement["baseColorTexture"]), "toccludedbasecolor.png")
        self.assertEqual(self._image(statement["occlusionTexture"]), "toccludedao.png")

    def test_a_flat_color_under_an_occlusion_is_the_base_colors_value(self):
        """The color the surface shows is on the multiply, the shader's own
        base color being fed: it is read there, and set there. It was not set
        (a fed attribute is left as it is), so a color crossed white, and the
        occlusion image read back as the base color map."""
        for shader_type in ("standard_surface", "open_pbr"):
            with self.subTest(shader_type):
                mat, _ = self._built("occlusion_into_base_color", shader_type, only=("T_Occluded_AO.png",))
                reading = MatManifest.reading(mat)
                self.assertEqual(self._channels(reading), {"ambientOcclusion": ("toccludedao.png", None)})
                self.assertEqual(reading["props"]["base_color"], [1.0, 1.0, 1.0])
                self.assertNotIn("unread", reading)

                done = MatManifest.set_values(mat, {"base_color": [0.2, 0.4, 0.6], "metallic": 0.35})
                multiply = cmds.listConnections(f"{mat}.baseColor", source=True, destination=False)[0]
                self.assertEqual(cmds.nodeType(multiply), "multiplyDivide")
                self.assertIn(f"{multiply}.input1", done)
                for held, wanted in zip(cmds.getAttr(f"{multiply}.input1")[0], (0.2, 0.4, 0.6)):
                    self.assertAlmostEqual(held, wanted, delta=1e-6)
                after = MatManifest.reading(mat)
                self.assertEqual(self._channels(after), {"ambientOcclusion": ("toccludedao.png", None)})
                for held, wanted in zip(after["props"]["base_color"], (0.2, 0.4, 0.6)):
                    self.assertAlmostEqual(held, wanted, delta=1e-6)
                self.assertAlmostEqual(after["props"]["metallic"], 0.35, delta=1e-6)

    def test_a_base_color_a_map_drives_under_an_occlusion_is_not_set(self):
        mat, _ = self._built("occlusion_into_base_color", "standard_surface")
        multiply = cmds.listConnections(f"{mat}.baseColor", source=True, destination=False)[0]
        before = cmds.listConnections(f"{multiply}.input1", plugs=True)
        done = MatManifest.set_values(mat, {"base_color": [0.2, 0.4, 0.6]})
        self.assertEqual(done, [])
        self.assertEqual(cmds.listConnections(f"{multiply}.input1", plugs=True), before)

    def test_two_color_images_multiplied_stay_unread(self):
        """Never by position: with nothing to tell them by, neither is stated."""
        mat = cmds.shadingNode("standardSurface", asShader=True)
        multiply = cmds.shadingNode("multiplyDivide", asUtility=True)
        for index, name in enumerate(("one", "two"), 1):
            tex = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
            cmds.setAttr(f"{tex}.fileTextureName", f"C:/maps/{name}.png", type="string")
            cmds.connectAttr(f"{tex}.outColor", f"{multiply}.input{index}")
        cmds.connectAttr(f"{multiply}.output", f"{mat}.baseColor")
        reading = MatManifest.reading(mat)
        self.assertEqual(reading["maps"], [])
        self.assertIn("baseColor", reading["unread"][0])

    # -- wired: a stated occlusion no name places ---------------------------

    def _wired(self, mat, maps):
        """*maps* wired on *mat* (a shader, or the type of a new one): the
        shader, once its reading states the maps it was given, and no more."""
        if not cmds.objExists(mat):
            mat = cmds.shadingNode(mat, asShader=True)
        self.assertEqual(MatManifest.wire(mat, maps), [])
        reading = MatManifest.reading(mat)
        self.assertNotIn("unread", reading)
        by_channel = lambda stated: stated["channel"]  # noqa: E731
        read = [dict(stated, file=stated["file"].replace("\\", "/")) for stated in reading["maps"]]
        self.assertEqual(sorted(read, key=by_channel), sorted(maps, key=by_channel))
        return mat, reading

    def test_a_stated_occlusion_is_multiplied_into_the_base_color(self):
        """On a shader with no occlusion input a stated occlusion was refused
        by name ("this standardSurface has no input for it"), so one whose
        file no name places did not cross. It is wired as the engine builds a
        named one, whichever map comes first. Decided: 2026-12-04."""
        files = self._set("occlusion_into_base_color")
        base = {"channel": "baseColor", "file": files["T_Occluded_BaseColor.png"]}
        occlusion = {"channel": "ambientOcclusion", "file": files["T_Occluded_AO.png"]}
        for node_type in ("standardSurface", "openPBRSurface"):
            for maps in ([base, occlusion], [occlusion, base]):
                with self.subTest(node_type, first=maps[0]["channel"]):
                    cmds.file(new=True, force=True)
                    mat, _ = self._wired(node_type, maps)
                    self.assertEqual(len(cmds.ls(type="multiplyDivide")), 1)

    def test_a_stated_packed_occlusion_is_wired_from_its_component(self):
        files = self._set("packed_occlusion")
        packed = files["T_Lit_ORM.png"]
        maps = [
            {"channel": "baseColor", "file": files["T_Lit_BaseColor.png"]},
            {"channel": "roughness", "file": packed, "output": "g"},
            {"channel": "metallic", "file": packed, "output": "b"},
            {"channel": "ambientOcclusion", "file": packed, "output": "r"},
        ]
        for node_type in ("standardSurface", "openPBRSurface"):
            with self.subTest(node_type):
                cmds.file(new=True, force=True)
                self._wired(node_type, maps)

    def test_an_occlusion_wired_alone_is_over_white(self):
        """Never times the multiply's default black; a color set after it goes
        under it (``set_values``)."""
        files = self._set("occlusion_into_base_color")
        occlusion = {"channel": "ambientOcclusion", "file": files["T_Occluded_AO.png"]}
        mat, reading = self._wired("standardSurface", [occlusion])
        self.assertEqual(reading["props"]["base_color"], [1.0, 1.0, 1.0])
        MatManifest.set_values(mat, {"base_color": [0.2, 0.4, 0.6]})
        for held, wanted in zip(MatManifest.reading(mat)["props"]["base_color"], (0.2, 0.4, 0.6)):
            self.assertAlmostEqual(held, wanted, delta=1e-6)

    def test_an_occlusion_whose_image_the_scene_reads_as_color_is_wired_on_a_node_of_its_own(self):
        """A scene that already holds the occlusion's image on a file node
        read as color (the usual state of one on a StingrayPBS's occlusion
        slot): ``wire`` reused that node, so the multiply held two color
        images, which nothing tells apart, and neither read back. Found on a
        real project's scene, 2026-12-04."""
        files = self._set("occlusion_into_base_color")
        held = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{held}.fileTextureName", files["T_Occluded_AO.png"], type="string")
        cmds.setAttr(f"{held}.colorSpace", "sRGB", type="string")
        maps = [
            {"channel": "baseColor", "file": files["T_Occluded_BaseColor.png"]},
            {"channel": "ambientOcclusion", "file": files["T_Occluded_AO.png"]},
        ]
        self._wired("standardSurface", maps)
        self.assertEqual(cmds.getAttr(f"{held}.colorSpace"), "sRGB", "the scene's own node is left as it was")
        # One that is there and read as data is the node used: no second one.
        cmds.setAttr(f"{held}.colorSpace", "Raw", type="string")
        count = len(cmds.ls(type="file"))
        self._wired("standardSurface", maps)
        self.assertEqual(len(cmds.ls(type="file")), count)

    def test_a_map_wired_onto_what_the_engine_placed_keeps_both(self):
        """A hand-off places by name what a name tells, then wires the rest:
        an occlusion over the base color the engine placed, and a base color
        under the occlusion it placed, never in its place."""
        both = {"baseColor": ("toccludedbasecolor.png", None), "ambientOcclusion": ("toccludedao.png", None)}
        for placed, wired in (("T_Occluded_BaseColor.png", "ambientOcclusion"), ("T_Occluded_AO.png", "baseColor")):
            with self.subTest(wired=wired):
                cmds.file(new=True, force=True)
                mat, files = self._built("occlusion_into_base_color", "standard_surface", only=(placed,))
                (other,) = (path for file, path in files.items() if file != placed)
                self.assertEqual(MatManifest.wire(mat, [{"channel": wired, "file": other}]), [])
                reading = MatManifest.reading(mat)
                self.assertEqual(self._channels(reading), both)
                self.assertNotIn("unread", reading)
                self.assertEqual(len(cmds.ls(type="multiplyDivide")), 1)

    def test_the_arnold_bridges_occlusion_reads_back_too(self):
        """The Arnold bridge gives its ``aiStandardSurface`` the occlusion the
        same way, by Arnold's own node (``aiMultiply``). The table had no row
        for it, so a bridge read no base color ("it passes through a node this
        reading has no kind for")."""
        from mayatk.mat_utils.arnold_bridge import ArnoldBridge

        try:
            cmds.loadPlugin("mtoa", quiet=True)
        except RuntimeError:
            pass
        if not cmds.pluginInfo("mtoa", query=True, loaded=True):
            self.skipTest("mtoa (Arnold) is not available in this session")
        mat, _ = self._built("occlusion_into_base_color", "stingray")
        if cmds.nodeType(mat) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        (bridge,) = ArnoldBridge().add(materials=mat)
        (multiply,) = cmds.listConnections(f"{bridge}.baseColor", source=True, destination=False)
        self.assertEqual(cmds.nodeType(multiply), "aiMultiply")
        reading = MatManifest.reading(bridge)
        self.assertEqual(
            {channel: self._channels(reading).get(channel) for channel in ("baseColor", "ambientOcclusion")},
            {
                "baseColor": ("toccludedbasecolor.png", None),
                "ambientOcclusion": ("toccludedao.png", None),
            },
        )
        self.assertFalse([said for said in reading.get("unread") or () if "baseColor" in said])


class TestValues(MayaTkTestCase):
    """A material's values: read into the reading's ``props`` off the
    attributes ``ShaderAttributeMap`` names, and set by
    ``MatManifest.set_values``, by one row of the table."""

    #: Every value a hand-off carries, each off every shader's default.
    PROPS = {
        "base_color": [0.2, 0.4, 0.6],
        "base_weight": 0.75,
        "metallic": 0.35,
        "roughness": 0.45,
        "emission_color": [1.0, 0.5, 0.25],
        "emission_weight": 2.0,
        "opacity": 0.5,
        "transmission": 0.15,
        "specular_weight": 0.65,
        "specular_color": [0.9, 0.8, 0.7],
        "specular_ior": 1.33,
        "coat_weight": 0.55,
        "coat_color": [0.6, 0.7, 0.8],
        "coat_roughness": 0.12,
        "coat_ior": 1.45,
        "diffuse_roughness": 0.22,
        "anisotropy": 0.32,
        "sheen_weight": 0.42,
        "sheen_color": [0.5, 0.4, 0.3],
        "sheen_roughness": 0.52,
    }
    #: A shader attribute is a 32-bit float.
    TOLERANCE = 1e-6

    def _assert_values(self, got, want):
        self.assertEqual(sorted(got), sorted(want))
        for name, number in want.items():
            held = got[name]
            if name == "opacity":  # a color on one shader, a number on another
                held = ptk.MaterialFamilies.opacity_scalar(held)
            held, number = list(ptk.make_iterable(held)), list(ptk.make_iterable(number))
            self.assertEqual(len(held), len(number), name)
            for a, b in zip(held, number):
                self.assertAlmostEqual(a, b, delta=self.TOLERANCE, msg=name)

    def test_the_table_holds_the_attribute_maps_values(self):
        from mayatk.mat_utils.shader_attribute_map import ShaderAttributeMap

        for node_type in ShaderAttributeMap.SHADER_ATTRS:
            held = ShaderAttributeMap.value_attrs(node_type)
            scales = ShaderAttributeMap.VALUE_SCALES.get(node_type, {})
            rows = {
                attr: {"name": value, "scale": scales[value]} if value in scales else value
                for attr, value in held.items()
            }
            if rows:  # a classic shader has no map: its values are the table's own
                self.assertEqual(MatManifest.NODE_TABLE[node_type]["values"], rows, node_type)
            for attr in held:
                self.assertIn(attr, MatManifest._ASKED, "a listing states it")

    def test_a_surface_shader_states_what_it_is_set(self):
        film = {"thin_film_thickness": 320.0, "thin_film_ior": 1.6}  # an OpenPBR's is in another unit, behind a weight
        for node_type, props in (("standardSurface", {**self.PROPS, **film}), ("openPBRSurface", self.PROPS)):
            with self.subTest(node_type):
                mat = cmds.shadingNode(node_type, asShader=True)
                self.assertEqual(len(MatManifest.set_values(mat, props)), len(props))
                reading = MatManifest.reading(mat)
                self.assertEqual(ptk.MaterialReading.check(reading), [])
                self._assert_values(reading["props"], props)

    def test_an_openpbr_luminance_is_stated_as_the_weight_it_renders(self):
        """OpenPBR's emission luminance is in nits, and Arnold renders 1000 of
        them as a Standard Surface's emission weight of 1 (measured 2026-12-03,
        mtoa 5.4.5, a white emitter baked to a texture: 0.979 at luminance
        1000 and at weight 1, 0.00098 at luminance 1). The number crossed as
        it was, so the 1000 nits this toolkit's own engine gives an emissive
        map arrived in Blender as an Emission Strength of 1000.
        Fixed: 2026-12-03."""
        mat = cmds.shadingNode("openPBRSurface", asShader=True)
        cmds.setAttr(f"{mat}.emissionLuminance", 1000.0)
        self.assertAlmostEqual(
            MatManifest.reading(mat)["props"]["emission_weight"], 1.0, delta=self.TOLERANCE
        )
        MatManifest.set_values(mat, {"emission_weight": 2.0})
        self.assertAlmostEqual(cmds.getAttr(f"{mat}.emissionLuminance"), 2000.0, delta=1e-3)
        # A Standard Surface's weight is the number as it is.
        mat = cmds.shadingNode("standardSurface", asShader=True)
        MatManifest.set_values(mat, {"emission_weight": 2.0})
        self.assertAlmostEqual(cmds.getAttr(f"{mat}.emission"), 2.0, delta=self.TOLERANCE)

    def test_an_untouched_shader_states_its_defaults(self):
        props = MatManifest.reading(cmds.shadingNode("standardSurface", asShader=True))["props"]
        self._assert_values(
            {name: props[name] for name in ("base_color", "base_weight", "roughness", "emission_weight", "coat_weight")},
            {"base_color": [0.8, 0.8, 0.8], "base_weight": 1.0, "roughness": 0.2, "emission_weight": 0.0, "coat_weight": 0.0},
        )

    def test_a_value_a_map_drives_is_neither_stated_nor_set(self):
        mat = cmds.shadingNode("standardSurface", asShader=True)
        tex = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{tex}.fileTextureName", "C:/maps/T_BaseColor.png", type="string")
        cmds.connectAttr(f"{tex}.outColor", f"{mat}.baseColor")
        cmds.connectAttr(f"{tex}.outColorR", f"{mat}.specularRoughness")
        props = MatManifest.reading(mat)["props"]
        self.assertNotIn("base_color", props)
        self.assertNotIn("roughness", props)
        self.assertIn("base_weight", props, "a weight stands beside its map")
        set_ = MatManifest.set_values(mat, self.PROPS)
        self.assertNotIn("baseColor", set_)
        self.assertNotIn("specularRoughness", set_)
        self.assertEqual(cmds.listConnections(f"{mat}.baseColor", plugs=True), [f"{tex}.outColor"])

    def test_an_attribute_a_node_feeds_is_left_as_it_is(self):
        # The reading names no map on it, yet something drives it in this scene.
        mat = cmds.shadingNode("standardSurface", asShader=True)
        ramp = cmds.shadingNode("ramp", asTexture=True)
        cmds.connectAttr(f"{ramp}.outColor", f"{mat}.baseColor")
        self.assertNotIn("baseColor", MatManifest.set_values(mat, self.PROPS))
        self.assertEqual(cmds.listConnections(f"{mat}.baseColor", plugs=True), [f"{ramp}.outColor"])

    def test_a_stingray_takes_what_its_graph_holds(self):
        from mayatk.mat_utils._mat_utils import MatUtils

        try:
            mat = MatUtils.create_stingray_shader("vl_stingray")
        except RuntimeError as error:  # no shaderFX plugin on this install
            self.skipTest(f"StingrayPBS unavailable: {error}")
        set_ = MatManifest.set_values(mat, self.PROPS)
        self.assertEqual(
            sorted(set(set_) - {"opacity"}), ["base_color", "emissive", "emissive_intensity", "metallic", "roughness"]
        )
        props = MatManifest.reading(mat)["props"]
        props.pop("opacity", None)  # only its transparent graph holds one
        # It has no base weight: the color it shows is the product.
        self._assert_values(
            props,
            {
                "base_color": [0.15, 0.3, 0.45],
                "metallic": 0.35,
                "roughness": 0.45,
                "emission_color": [1.0, 0.5, 0.25],
                "emission_weight": 2.0,
            },
        )

    def test_a_classic_shader_holds_values_as_the_file_reads_them(self):
        mat = cmds.shadingNode("lambert", asShader=True)
        self.assertEqual(sorted(MatManifest.set_values(mat, self.PROPS)), ["color", "diffuse", "incandescence", "transparency"])
        self._assert_values(
            MatManifest.reading(mat)["props"],
            {
                "base_color": [0.2, 0.4, 0.6],
                "base_weight": 0.75,
                "emission_color": [2.0, 1.0, 0.5],  # it has no weight of its own: the product
                "emission_weight": 1.0,
                "opacity": 0.5,
                "specular_weight": 0.0,
            },
        )

    def test_a_shader_that_is_not_there_is_set_nothing(self):
        self.assertEqual(MatManifest.set_values("definitely_not_here", self.PROPS), [])


class TestNamesAPersonGave(MayaTkTestCase):
    """A name a person gave a node of a material is stated by ``reading`` and
    built by ``wire``; a name Maya makes up is none a reading states
    (``ptk.MaMaterials.given_name``, the rule a ``.ma``'s reader tells one by)."""

    INVERTED = {"scale": -1.0, "bias": 1.0}

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="nm_mat")
        self.group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="nm_matSG")
        cmds.connectAttr(f"{self.mat}.outColor", f"{self.group}.surfaceShader")
        self.root = os.path.join(tempfile.gettempdir(), "nm_maps").replace("\\", "/")

    def _map(self, channel, name, **read):
        return dict({"channel": channel, "file": f"{self.root}/{name}"}, **read)

    def _names(self):
        reading = MatManifest.reading(self.mat)
        self.assertEqual(ptk.MaterialReading.check(reading), [])
        return {stated["channel"]: stated.get("names") for stated in reading["maps"]}, reading.get("group")

    def test_the_names_a_material_states_are_its_nodes(self):
        given = {"image": "wood_rough_tex", "placement": "wood_tiled", "invert": "wood_flip"}
        maps = [
            self._map("roughness", "gloss.png", names=given, **self.INVERTED),
            self._map("normal", "dents.png", names={"normal_map": "wood_dents"}),
        ]
        self.assertEqual(MatManifest.wire(self.mat, maps), [])
        self.assertEqual(MatManifest.name_group(self.mat, "wood_set"), "wood_set")  # what it named
        made = {
            "wood_rough_tex": "file",
            "wood_tiled": "place2dTexture",
            "wood_flip": "reverse",
            "wood_dents": "bump2d",
            "wood_set": "shadingEngine",
        }
        self.assertEqual({name: cmds.ls(name, type=node_type) for name, node_type in made.items()}, {n: [n] for n in made})
        names, group = self._names()
        self.assertEqual(names, {"roughness": given, "normal": {"normal_map": "wood_dents"}})
        self.assertEqual(group, "wood_set")

    def test_a_gain_a_bump_and_an_occlusion_multiply_take_their_names(self):
        maps = [
            self._map("baseColor", "crate.png"),
            self._map("ambientOcclusion", "crate_ao.png", names={"multiply": "crate_shade"}),
            self._map("roughness", "rough.png", scale=0.5, names={"multiply": "rough_half"}),
            self._map("bump", "ridges.png", names={"bump": "ridge_bump"}),
        ]
        self.assertEqual(MatManifest.wire(self.mat, maps), [])
        self.assertEqual(sorted(cmds.ls("crate_shade", "rough_half", type="multiplyDivide")), ["crate_shade", "rough_half"])
        self.assertEqual(cmds.ls("ridge_bump", type="bump2d"), ["ridge_bump"])
        names, _group = self._names()
        self.assertIsNone(names["baseColor"])
        self.assertEqual(names["ambientOcclusion"], {"multiply": "crate_shade"})
        self.assertEqual(names["roughness"], {"multiply": "rough_half"})
        self.assertEqual(names["bump"], {"bump": "ridge_bump"})

    def test_a_name_maya_makes_up_is_none_a_reading_states(self):
        self.assertEqual(MatManifest.wire(self.mat, [self._map("roughness", "gloss.png", **self.INVERTED)]), [])
        MatManifest.name_group(self.mat, None)
        names, group = self._names()
        self.assertEqual(names, {"roughness": None})
        self.assertIsNone(group)
        self.assertTrue(cmds.objExists("nm_matSG"), "a reading that states no group leaves Maya's own name")

    def test_given_name_tells_a_persons_name_from_mayas_own(self):
        made = cmds.shadingNode("file", asTexture=True)
        named = cmds.shadingNode("file", asTexture=True, name="crate_tex")
        self.assertIsNone(MatManifest.given_name(made))
        self.assertEqual(MatManifest.given_name(named), "crate_tex")
        self.assertIsNone(MatManifest.given_name(self.group), "a shader's name and SG is Maya's own")
        self.assertEqual(MatManifest.given_name(cmds.rename(self.group, "crates")), "crates")

    def test_two_images_of_one_file_named_apart_stay_two(self):
        maps = [
            self._map("roughness", "pack.png", output="g", names={"image": "rough_tex"}),
            self._map("metallic", "pack.png", output="b", names={"image": "metal_tex"}),
        ]
        self.assertEqual(MatManifest.wire(self.mat, maps), [])
        self.assertEqual(sorted(cmds.ls(type="file")), ["metal_tex", "rough_tex"])

    def test_one_named_image_is_one_node_when_its_name_was_taken(self):
        """A material rebuilt while the one it replaces still holds its nodes' names: the
        image's node gets Maya's clash spelling of its name, and a second map of the same
        named image is read from that node, never from a new one."""
        cmds.shadingNode("file", asTexture=True, name="leaf_tex")  # the replaced material's
        maps = [
            self._map("baseColor", "leaf.png", names={"image": "leaf_tex"}),
            self._map("roughness", "leaf.png", output="a", names={"image": "leaf_tex"}),
        ]
        self.assertEqual(MatManifest.wire(self.mat, maps, own_nodes=True), [])
        self.assertEqual(sorted(cmds.ls(type="file")), ["leaf_tex", "leaf_tex1"])

    def test_a_name_is_spelled_as_maya_takes_one(self):
        maps = [self._map("roughness", "rough.png", names={"image": "Rough Tex.001"})]
        self.assertEqual(MatManifest.wire(self.mat, maps), [])
        self.assertEqual(cmds.ls(type="file"), [ptk.MaText.spelled("Rough Tex.001")])


if __name__ == "__main__":
    unittest.main()
