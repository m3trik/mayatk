# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.mat_utils.material_converter module

Tests for MatConverter class functionality including:
- API flexibility (string presets, dicts, objects)
- Configuration overrides
- Integration with MapFactory
"""

import os
import unittest
from unittest.mock import patch
import maya.cmds as cmds
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.mat_utils.mat_converter import MatConverter


def _made(*files):
    """A stand-in ``prepare_maps``: every set it is handed comes back as *files*."""
    return lambda sets, **_config: {key: list(files) for key in sets}


class TestMatConverter(MayaTkTestCase):
    """Tests for MatConverter class."""

    def setUp(self):
        super().setUp()
        # Load Stingray plugin if available (optional, but good for completeness)
        try:
            if not cmds.pluginInfo("shaderFXPlugin", query=True, loaded=True):
                cmds.loadPlugin("shaderFXPlugin")
        except Exception:
            pass

        # Create a dummy material and texture
        # We need a valid file path for os.path.exists check in MatConverter
        # Typed: a material none of whose textures names a map type is left
        # as authored and never reaches the factory.
        self.temp_tex = os.path.join(os.environ["TEMP"], "test_texture_BaseColor.png")
        with open(self.temp_tex, "w") as f:
            f.write("dummy")

        # Use standardSurface which is always available and supported
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="test_mat")
        self.file_node = cmds.shadingNode("file", asTexture=True, name="test_file")
        cmds.setAttr(f"{self.file_node}.fileTextureName", self.temp_tex, type="string")

        # Connect to baseColor
        if cmds.attributeQuery("baseColor", node=self.mat, exists=True):
            cmds.connectAttr(f"{self.file_node}.outColor", f"{self.mat}.baseColor")

        self.converter = MatConverter()

    def tearDown(self):
        super().tearDown()
        if os.path.exists(self.temp_tex):
            try:
                os.remove(self.temp_tex)
            except OSError:
                pass

    @patch("pythontk.MapFactory.prepare_maps")
    def test_preset_string_config(self, mock_prepare):
        """Test passing a preset string to convert_materials."""
        mock_prepare.side_effect = _made(self.temp_tex)

        self.converter.convert_materials(
            materials=[self.mat], config="Unity HDRP", verbose=False
        )

        # Verify config passed to factory
        if mock_prepare.call_count == 0:
            self.fail("MapFactory.prepare_maps was not called")

        args, kwargs = mock_prepare.call_args
        config_obj = kwargs

        self.assertIsInstance(config_obj, dict)
        # Unity HDRP preset has mask_map=True and albedo_transparency=True
        self.assertTrue(
            config_obj.get("mask_map"), "Unity HDRP should have mask_map=True"
        )
        self.assertTrue(
            config_obj.get("albedo_transparency"),
            "Unity HDRP should have albedo_transparency=True",
        )

    @patch("pythontk.MapFactory.prepare_maps")
    def test_dict_config(self, mock_prepare):
        """Test passing a dictionary to convert_materials."""
        mock_prepare.side_effect = _made(self.temp_tex)

        self.converter.convert_materials(
            materials=[self.mat],
            config={"mask_map": True, "max_size": 1024},
            verbose=False,
        )

        args, kwargs = mock_prepare.call_args
        config_obj = kwargs

        self.assertTrue(config_obj.get("mask_map"))
        self.assertEqual(config_obj.get("max_size"), 1024)

    @patch("pythontk.MapFactory.prepare_maps")
    def test_explicit_args_override(self, mock_prepare):
        """Test explicit args overriding preset."""
        mock_prepare.side_effect = _made(self.temp_tex)

        self.converter.convert_materials(
            materials=[self.mat],
            config={"preset": "Unity HDRP", "max_size": 512},
            verbose=False,
        )

        args, kwargs = mock_prepare.call_args
        config_obj = kwargs

        self.assertEqual(
            config_obj.get("max_size"), 512, "Explicit arg should override preset"
        )

    @patch("pythontk.MapFactory.prepare_maps")
    def test_dry_run(self, mock_prepare):
        """Test dry_run flag."""
        mock_prepare.side_effect = _made(self.temp_tex)

        self.converter.convert_materials(
            materials=[self.mat],
            config={"dry_run": True},
            verbose=False,
        )

        args, kwargs = mock_prepare.call_args
        config_obj = kwargs
        self.assertTrue(config_obj.get("dry_run"))

    @patch("pythontk.MapFactory.prepare_maps")
    def test_optimize_flag(self, mock_prepare):
        """Test optimize flag propagation."""
        mock_prepare.side_effect = _made(self.temp_tex)

        self.converter.convert_materials(
            materials=[self.mat], config={"optimize": False}, verbose=False
        )

        args, kwargs = mock_prepare.call_args
        config_obj = kwargs

        self.assertFalse(config_obj.get("optimize"))

    @patch("pythontk.MapFactory.prepare_maps")
    def test_return_value(self, mock_prepare):
        """Test return value structure."""
        mock_prepare.side_effect = _made(self.temp_tex)

        results = self.converter.convert_materials(materials=[self.mat], verbose=False)

        self.assertIsInstance(results, dict)
        # Production keys results dict by material name (string), not PyNode.
        mat_key = str(self.mat).split("|")[-1].split(":")[-1]
        self.assertIn(mat_key, results)
        self.assertIn("textures", results[mat_key])
        self.assertIn("connected", results[mat_key])
        self.assertEqual(results[mat_key]["textures"], [self.temp_tex])

    def test_relative_path_resolution(self):
        """Test that relative move_to_folder paths are resolved to sourceimages."""
        relative_path = "SubFolder/Textures"
        fake_sourceimages = "C:/Maya/Project/sourceimages"
        expected_path = os.path.join(
            fake_sourceimages, "SubFolder", "Textures"
        ).replace("\\", "/")

        # Mock EnvUtils.get_env_info
        with patch("mayatk.mat_utils.mat_converter.EnvUtils.get_env_info") as mock_env:
            mock_env.return_value = fake_sourceimages

            # Mock MapFactory.prepare_maps to verify the config passed to it
            with patch(
                "pythontk.core_utils.engines.textures.map_factory.MapFactory.prepare_maps"
            ) as mock_prepare:
                mock_prepare.return_value = {}

                config = {
                    "move_to_folder": relative_path,
                    "dry_run": True,  # Skip actual processing
                }

                self.converter.convert_materials(materials=[self.mat], config=config)

                # Verify prepare_maps was called with resolved path
                args, kwargs = mock_prepare.call_args
                self.assertEqual(
                    kwargs.get("move_to_folder").replace("\\", "/"), expected_path
                )

    @patch("pythontk.MapFactory.prepare_maps")
    def test_materials_none(self, mock_prepare):
        """Test materials=None behavior."""
        mock_prepare.side_effect = _made(self.temp_tex)

        # Ensure we have at least one material (self.mat)
        results = self.converter.convert_materials(materials=None, verbose=False)

        self.assertIsInstance(results, dict)
        # Production keys results dict by material name (string), not PyNode.
        mat_key = str(self.mat).split("|")[-1].split(":")[-1]
        self.assertIn(mat_key, results)

    def test_move_to_folder_behavior(self):
        """Test if unmodified files are moved to the output folder."""
        output_folder = os.path.join(os.environ["TEMP"], "test_output")
        if not os.path.exists(output_folder):
            os.makedirs(output_folder)

        # The shared self.temp_tex is named generically; swap in a properly-
        # named texture so MapFactory.resolve_map_type can classify it.
        named_tex = os.path.join(os.environ["TEMP"], "asset_BaseColor.png")
        with open(named_tex, "w") as f:
            f.write("dummy")
        self.addCleanup(lambda: os.path.exists(named_tex) and os.remove(named_tex))
        cmds.setAttr(f"{self.file_node}.fileTextureName", named_tex, type="string")

        config = {
            "move_to_folder": output_folder,
            "convert": False,
            "optimize": False,
            "resize": False,
            "rename": False,  # Default behavior
        }

        # Run without mocking prepare_maps to test real file system logic
        results = self.converter.convert_materials(
            materials=[self.mat], config=config, verbose=False
        )

        # Production keys results dict by material short name (string), not PyNode.
        mat_key = str(self.mat).split("|")[-1].split(":")[-1]
        self.assertIn(
            mat_key, results, f"Expected key '{mat_key}' in results: {list(results)}"
        )
        connected = results[mat_key].get("connected", {})

        self.assertTrue(connected, "Expected at least one connected map")
        # With move_to_folder set (transfer_mode defaults to 'move'), the file
        # should now live in the output folder under its original basename.
        for _map_type, path in connected.items():
            self.assertEqual(
                os.path.normpath(path),
                os.path.normpath(os.path.join(output_folder, "asset_BaseColor.png")),
            )

    @patch("mayatk.mat_utils.mat_converter.MatConverter.disconnect_associated_attributes")
    @patch("mayatk.mat_utils.mat_converter.MatConverter.update_network")
    @patch("pythontk.MapFactory.prepare_maps")
    def test_max_size_resize_logic(self, mock_prepare, mock_update, mock_disconnect):
        """Test that resize flag is correctly derived from max_size."""
        mock_prepare.side_effect = _made(self.temp_tex)

        # Case 1: max_size is None -> resize should be False
        self.converter.convert_materials(
            materials=[self.mat],
            config={"max_size": None},
            verbose=False,
        )
        args, kwargs = mock_prepare.call_args
        config_obj = kwargs
        self.assertFalse(
            config_obj.get("resize"), "resize should be False when max_size is None"
        )
        self.assertIsNone(config_obj.get("max_size"), "max_size should be None")

        # Case 2: max_size is 1024 -> resize should be True
        self.converter.convert_materials(
            materials=[self.mat],
            config={"max_size": 1024},
            verbose=False,
        )
        args, kwargs = mock_prepare.call_args
        config_obj = kwargs
        self.assertTrue(
            config_obj.get("resize"), "resize should be True when max_size is 1024"
        )
        self.assertEqual(config_obj.get("max_size"), 1024, "max_size should be 1024")

    @patch("mayatk.mat_utils.mat_converter.MatConverter.disconnect_associated_attributes")
    @patch("mayatk.mat_utils.mat_converter.MatConverter.update_network")
    @patch("pythontk.MapFactory.prepare_maps")
    def test_copy_all_parameter_passing(
        self, mock_prepare, mock_update, mock_disconnect
    ):
        """Test that 'rename' parameter is passed to MapFactory when set in config."""
        mock_prepare.side_effect = _made(self.temp_tex)

        # Test with rename=True (Copy All)
        self.converter.convert_materials(
            materials=[self.mat],
            config={"rename": True},
            verbose=False,
        )

        args, kwargs = mock_prepare.call_args
        self.assertTrue(kwargs.get("rename"), "rename=True should be passed to factory")

        # Test with rename=False
        self.converter.convert_materials(
            materials=[self.mat],
            config={"rename": False},
            verbose=False,
        )

        args, kwargs = mock_prepare.call_args
        self.assertFalse(
            kwargs.get("rename"), "rename=False should be passed to factory"
        )

    @patch("mayatk.mat_utils.mat_converter.EnvUtils.get_env_info")
    @patch("pythontk.MapFactory.prepare_maps")
    def test_discover_sourceimages_resolves_to_discover_dir(
        self, mock_prepare, mock_env
    ):
        """The mayatk flag resolves sourceimages and forwards discover_dir."""
        mock_prepare.side_effect = _made(self.temp_tex)
        fake_sourceimages = os.path.dirname(self.temp_tex)
        mock_env.return_value = fake_sourceimages

        self.converter.convert_materials(
            materials=[self.mat],
            config={"discover_sourceimages": True},
            verbose=False,
        )

        discover_dirs = [
            c.kwargs.get("discover_dir") for c in mock_prepare.call_args_list
        ]
        self.assertTrue(
            any(
                d and os.path.normcase(d) == os.path.normcase(fake_sourceimages)
                for d in discover_dirs
            ),
            f"discover_dir not forwarded to factory; saw: {discover_dirs}",
        )
        # The mayatk-level flag must not leak through as a factory kwarg.
        for c in mock_prepare.call_args_list:
            self.assertNotIn("discover_sourceimages", c.kwargs)

    @patch("mayatk.mat_utils.mat_converter.EnvUtils.get_env_info")
    @patch("pythontk.MapFactory.prepare_maps")
    def test_discover_disabled_no_discover_dir(self, mock_prepare, mock_env):
        """With discovery off, discover_dir is never passed to the factory."""
        mock_prepare.side_effect = _made(self.temp_tex)

        self.converter.convert_materials(
            materials=[self.mat],
            config={"discover_sourceimages": False},
            verbose=False,
        )

        for c in mock_prepare.call_args_list:
            self.assertIsNone(c.kwargs.get("discover_dir"))


class TestMatConverterStingray(MayaTkTestCase):
    """Tests for MatConverter with StingrayPBS shader."""

    def setUp(self):
        super().setUp()
        # Load Stingray plugin
        try:
            if not cmds.pluginInfo("shaderFXPlugin", query=True, loaded=True):
                cmds.loadPlugin("shaderFXPlugin")
        except Exception:
            pass

        # Create Stingray Material
        self.mat = cmds.shadingNode(
            "StingrayPBS", asShader=True, name="test_stingray_mat"
        )
        try:
            cmds.setAttr(f"{self.mat}.initgraph", True)
        except Exception:
            pass

        # Create dummy files
        self.temp_dir = os.path.join(os.environ["TEMP"], "mat_converter_test_stingray")
        if not os.path.exists(self.temp_dir):
            os.makedirs(self.temp_dir)

        self.textures = {
            "Base_Color": os.path.join(self.temp_dir, "test_BaseColor.png"),
            "Metallic": os.path.join(self.temp_dir, "test_Metallic.png"),
            "Roughness": os.path.join(self.temp_dir, "test_Roughness.png"),
            "AO": os.path.join(self.temp_dir, "test_AO.png"),
        }

        # Real images, not text files with a .png name. The packed-map path now
        # genuinely OPENS the texture to split its channels, so a stub that PIL
        # cannot identify makes extraction correctly return None.
        for path in self.textures.values():
            ptk.ImgUtils.save_image(
                ptk.ImgUtils.create_image("RGBA", (16, 16), (200, 128, 0, 64)), path
            )
        # A material is rebuilt from the maps it reads; the environment maps
        # its graph brings are not its set.
        node = cmds.shadingNode("file", asTexture=True, name="test_stingray_color")
        cmds.setAttr(
            f"{node}.fileTextureName", self.textures["Base_Color"], type="string"
        )
        cmds.connectAttr(f"{node}.outColor", f"{self.mat}.TEX_color_map", force=True)

    def tearDown(self):
        import shutil

        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)
        super().tearDown()

    def test_explicit_args_mapping(self):
        """Test that explicit arguments 'convert' and 'optimize' are handled."""
        converter = MatConverter()

        with patch("pythontk.MapFactory.prepare_maps") as mock_prepare:
            mock_prepare.side_effect = _made(*self.textures.values())

            converter.convert_materials(
                materials=[self.mat],
                config={"preset": "Unity HDRP", "convert": True, "optimize": True},
                verbose=True,
            )

            self.assertTrue(mock_prepare.called)
            args, kwargs = mock_prepare.call_args
            config_obj = kwargs

            self.assertTrue(
                config_obj.get("convert"),
                "Explicit 'convert=True' did not enable 'convert'",
            )
            self.assertTrue(
                config_obj.get("optimize"),
                "Explicit 'optimize=True' did not enable 'optimize'",
            )

    def test_msao_connection(self):
        """Test that MSAO map is connected correctly for Unity HDRP."""
        converter = MatConverter()

        msao_path = os.path.join(self.temp_dir, "test_texture_MSAO.png")
        # A real packed RGBA map: R=metallic, G=AO, A=smoothness (Unity HDRP).
        ptk.ImgUtils.save_image(
            ptk.ImgUtils.create_image("RGBA", (16, 16), (200, 128, 0, 64)), msao_path
        )

        processed_files = [
            self.textures["Base_Color"],
            msao_path,
            self.textures["Roughness"],
        ]

        with patch("pythontk.MapFactory.prepare_maps", side_effect=_made(*processed_files)):
            converter.convert_materials(materials=[self.mat], config="Unity HDRP")

            # Check Metallic (R of MSAO)
            conn_metal = cmds.listConnections(
                f"{self.mat}.TEX_metallic_map", plugs=True, source=True
            )
            if not conn_metal:
                conn_metal = cmds.listConnections(
                    f"{self.mat}.TEX_metallic_mapX", plugs=True, source=True
                )

            self.assertTrue(
                conn_metal, "Nothing connected to TEX_metallic_map or TEX_metallic_mapX"
            )
            # StingrayPBS binds one image per TEX_* slot, so the packed map is
            # SPLIT into loose per-channel files and the slot is driven by the
            # derived "..._Metallic" map -- not by the MSAO file itself.
            self.assertIn(
                "Metallic",
                cmds.getAttr(f"{conn_metal[0].split('.')[0]}.fileTextureName"),
                "metallic slot is not driven by the extracted Metallic channel",
            )

            # Check AO (G of MSAO)
            conn_ao = cmds.listConnections(
                f"{self.mat}.TEX_ao_map", plugs=True, source=True
            )
            if not conn_ao:
                conn_ao = cmds.listConnections(
                    f"{self.mat}.TEX_ao_mapX", plugs=True, source=True
                )
            self.assertTrue(conn_ao, "Nothing connected to TEX_ao_map")
            self.assertIn(
                "Ambient_Occlusion",
                cmds.getAttr(f"{conn_ao[0].split('.')[0]}.fileTextureName"),
                "AO slot is not driven by the extracted Ambient_Occlusion channel",
            )

            # Check Roughness (Reverse of Alpha of MSAO)
            conn_rough = cmds.listConnections(
                f"{self.mat}.TEX_roughness_map", plugs=True, source=True
            )
            if not conn_rough:
                conn_rough = cmds.listConnections(
                    f"{self.mat}.TEX_roughness_mapX", plugs=True, source=True
                )
            self.assertTrue(conn_rough, "Nothing connected to TEX_roughness_map")


class TestMatConverterMoveLogic(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("standardSurface", asShader=True, name="test_mat")
        self.temp_dir = os.path.normpath(
            os.path.join(os.environ["TEMP"], "test_move_logic")
        )
        if not os.path.exists(self.temp_dir):
            os.makedirs(self.temp_dir)

        self.source_file = os.path.join(self.temp_dir, "source_BaseColor.png")
        with open(self.source_file, "w") as f:
            f.write("dummy")

        self.file_node = cmds.shadingNode("file", asTexture=True, name="test_file")
        cmds.setAttr(
            f"{self.file_node}.fileTextureName", self.source_file, type="string"
        )
        if cmds.attributeQuery("baseColor", node=self.mat, exists=True):
            cmds.connectAttr(f"{self.file_node}.outColor", f"{self.mat}.baseColor")

    def tearDown(self):
        super().tearDown()
        import shutil

        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    @patch("pythontk.MapFactory.prepare_maps")
    @patch("pythontk.FileUtils.move_file")
    def test_skip_move_if_in_target(self, mock_move, mock_prepare):
        """Test that files already in target folder are NOT moved."""
        # Setup: processed file is SAME as source file (already in target)
        mock_prepare.side_effect = _made(self.source_file)

        # Config: move_to_folder is the temp dir (where source file is)
        config = {"move_to_folder": self.temp_dir, "copy_all": True}

        MatConverter.convert_materials([self.mat], config=config)

        # Verify move_file was NOT called because file is already there
        mock_move.assert_not_called()

    @patch("pythontk.MapFactory.prepare_maps")
    @patch("pythontk.FileUtils.move_file")
    def test_move_if_not_in_target(self, mock_move, mock_prepare):
        """Test that files NOT in target folder ARE moved."""
        # Setup: processed file is in a different folder
        other_dir = os.path.join(self.temp_dir, "other")
        os.makedirs(other_dir, exist_ok=True)
        other_file = os.path.join(other_dir, "other_BaseColor.png")
        with open(other_file, "w") as f:
            f.write("dummy")

        mock_prepare.side_effect = _made(other_file)
        mock_move.return_value = os.path.join(self.temp_dir, "other_BaseColor.png")

        # Config: move_to_folder is the temp dir
        config = {"move_to_folder": self.temp_dir, "copy_all": True}

        MatConverter.convert_materials([self.mat], config=config)

        # Verify move_file WAS called
        mock_move.assert_called()
        args, _ = mock_move.call_args
        self.assertEqual(other_file, args[0])
        self.assertEqual(args[1], self.temp_dir)


if __name__ == "__main__":
    unittest.main()
