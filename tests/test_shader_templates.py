# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.mat_utils.shader_templates module

Tests for ShaderTemplates functionality including:
- Graph collection and saving
- Graph restoration
- Texture map handling and resolution
- Complex network round-trips
- Attribute filtering and type conversion
- The document a template is (``ptk.MaterialGraph``): a rich network saved,
  rebuilt in a new scene and read back off the REBUILT nodes, and the older
  form of a saved template still read
"""

import logging
import unittest
from unittest import mock
import os
import tempfile
import shutil
from base_test import MayaTkTestCase
import maya.cmds as cmds

import pythontk as ptk

from mayatk.mat_utils.shader_templates._shader_templates import ShaderTemplates
from mayatk.mat_utils.shader_templates.graph_collector import GraphCollector
from mayatk.mat_utils.shader_templates.graph_restorer import GraphRestorer


class TestTemplateStore(unittest.TestCase):
    """Saved templates live in the user tier of a ``ptk.PresetStore`` (like
    blendertk's), the shipped ones in the read-only package tier: a template
    saved into the INSTALLED package was lost on every upgrade. A template an
    older version saved there moves to the user tier. Added: 2026-10-13"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="shader_tpl_store_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_store_saves_to_the_user_config_not_the_package(self):
        import pythontk as ptk

        store = ShaderTemplates.store()
        root = os.path.normcase(
            os.path.realpath(str(ptk.UserConfig.user_config_root()))
        )
        user = os.path.normcase(os.path.realpath(str(store.user_dir)))
        self.assertTrue(user.startswith(root), user)
        self.assertEqual(
            os.path.normcase(os.path.realpath(str(store.builtin_dir))),
            os.path.normcase(os.path.realpath(ShaderTemplates.BUILTIN_DIR)),
        )
        self.assertIn("glTF 2.0", store.list())
        self.assertEqual(store.source("glTF 2.0"), "builtin")

    def test_every_shipped_template_is_declared(self):
        """The migration tells a user's file from a shipped one by name: a new
        built-in must join SHIPPED_TEMPLATES or the first run moves it."""
        shipped = {
            os.path.splitext(f)[0]
            for f in os.listdir(ShaderTemplates.BUILTIN_DIR)
            if f.endswith(".yaml")
        }
        self.assertEqual(shipped - set(ShaderTemplates.SHIPPED_TEMPLATES), set())

    def test_a_template_saved_into_the_package_moves_to_the_user_tier(self):
        import pythontk as ptk

        package = os.path.join(self.tmp, "package")
        os.makedirs(package)
        for name in ("glTF 2.0", "My Template"):
            with open(os.path.join(package, f"{name}.yaml"), "w") as fh:
                fh.write("node: {}\n")
        store = ptk.PresetStore(
            "shader_templates",
            builtin_dir=package,
            user_dir=os.path.join(self.tmp, "user"),
            codec=ShaderTemplates.YAML_CODEC,
        )
        moved = ShaderTemplates.migrate_package_templates(store)
        self.assertEqual(moved, ["My Template"])
        self.assertEqual(store.source("My Template"), "user")
        self.assertFalse(os.path.exists(os.path.join(package, "My Template.yaml")))
        self.assertEqual(store.source("glTF 2.0"), "builtin", "shipped stays")
        self.assertEqual(ShaderTemplates.migrate_package_templates(store), [])


class TestShaderTemplatesApi(unittest.TestCase):
    """What tentacle's Shader Templates panel asks of ``ShaderTemplates`` beyond
    save / restore: the name it offers, what a capture leaves out, and the
    plug-ins a restore loads. (The panel's own cases moved with it to tentacle's
    ``test_shader_templates_panel.py``.) Added: 2026-10-28"""

    _MOD = "mayatk.mat_utils.shader_templates._shader_templates"

    def test_the_suggested_name_is_the_first_nodes_leaf(self):
        """Namespace colons become underscores: a template name is a file name."""
        self.assertEqual(
            ShaderTemplates.suggested_name(["|grp|ns:brick_MAT", "other"]),
            "ns_brick_MAT",
        )
        self.assertEqual(ShaderTemplates.suggested_name("lambert2"), "lambert2")
        self.assertEqual(ShaderTemplates.suggested_name([]), "")

    def test_a_capture_leaves_the_scene_around_the_material_out(self):
        self.assertIn("shadingEngine", ShaderTemplates.EXCLUDE_TYPES)
        self.assertIn("mesh", ShaderTemplates.EXCLUDE_TYPES)
        self.assertNotIn("file", ShaderTemplates.EXCLUDE_TYPES)

    def test_plugins_load_only_for_a_type_maya_lacks(self):
        """mtoa boots the whole Arnold renderer: a template of known types must
        not load it (the old panel loaded both plug-ins on every Create)."""
        logger = logging.getLogger("test_shader_templates_plugins")
        with mock.patch(
            f"{self._MOD}.cmds.allNodeTypes", return_value=["lambert", "file"]
        ), mock.patch(f"{self._MOD}.Plugins.load") as load:
            ShaderTemplates._load_plugins_for({"lambert", "file"}, logger)
            load.assert_not_called()
            ShaderTemplates._load_plugins_for({"aiStandardSurface"}, logger)
        self.assertEqual(
            [c.args[0] for c in load.call_args_list],
            list(ShaderTemplates.SHADER_PLUGINS),
        )

    def test_a_plugin_that_fails_to_load_is_not_fatal(self):
        from mayatk.core_utils.plugins._plugins import Plugins

        with mock.patch(f"{self._MOD}.cmds.allNodeTypes", return_value=[]), mock.patch(
            f"{self._MOD}.Plugins.load", side_effect=Plugins.LoadError("no mtoa")
        ) as load:
            ShaderTemplates._load_plugins_for(
                {"aiStandardSurface"},
                logging.getLogger("test_shader_templates_plugins"),
            )
        self.assertEqual(load.call_count, len(ShaderTemplates.SHADER_PLUGINS))


class TestShaderTemplates(MayaTkTestCase):
    """Comprehensive tests for ShaderTemplates class."""

    def setUp(self):
        """Set up test environment.

        Overrides the base scene reset: a forced new-file here can kill the
        test-runner connection in some environments, so nodes are tracked and
        deleted in tearDown instead.
        """
        self.temp_dir = tempfile.mkdtemp()
        self.template_path = os.path.join(self.temp_dir, "test_template.yaml")
        self.nodes_to_delete = []

    def tearDown(self):
        """Clean up test environment."""
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

        if self.nodes_to_delete:
            cmds.delete([n for n in self.nodes_to_delete if cmds.objExists(n)])

    # -------------------------------------------------------------------------
    # Core Functionality Tests
    # -------------------------------------------------------------------------

    def test_collect_and_save_graph(self):
        """Test collecting and saving a simple shader graph."""
        # Create a simple graph
        shader = cmds.shadingNode("lambert", asShader=True, name="test_lambert")
        file_node = cmds.shadingNode("file", asTexture=True, name="test_file")
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.color")
        self.nodes_to_delete.extend([shader, file_node])

        # Collect graph
        document = GraphCollector.collect([shader, file_node])

        self.assertEqual(ptk.MaterialGraph.problems(document), [])
        self.assertEqual(
            {node["id"]: node["type"] for node in document["nodes"]},
            {"test_lambert": "lambert", "test_file": "file"},
        )
        self.assertIn(
            {"source": "test_file", "output": "outColor", "target": "test_lambert", "input": "color"},
            document["links"],
        )

        # Save graph
        ShaderTemplates.save_template([shader, file_node], self.template_path)
        self.assertTrue(os.path.exists(self.template_path))

    def test_save_omits_map_type_texture_paths(self):
        """A file node whose texture resolves to a map_type is a user-supplied
        slot resolved at restore time, so its path must NOT be baked into the
        template. A file node with no resolvable map_type (e.g. a fixed
        Maya-install default like the StingrayPBS cube maps) keeps its path.

        Regression: templates shipped with machine-specific, project-relative
        '../../..' absolute paths captured from a test run.
        """
        map_file = cmds.shadingNode("file", asTexture=True, name="rgs_map_file")
        default_file = cmds.shadingNode("file", asTexture=True, name="rgs_default_file")
        self.nodes_to_delete.extend([map_file, default_file])

        # Resolves to Base_Color -> path must be dropped on save.
        cmds.setAttr(
            f"{map_file}.fileTextureName",
            "C:/some/machine/path/MyAsset_Base_Color.png",
            type="string",
        )
        # No resolvable map_type -> path must be preserved.
        default_path = (
            "C:/Program Files/Autodesk/Maya2025/presets/ShaderFX/Images/"
            "PBS/ibl_brdf_lut.png"
        )
        cmds.setAttr(f"{default_file}.fileTextureName", default_path, type="string")

        document = GraphCollector.collect([map_file, default_file])
        images = dict(ptk.MaterialGraph.images(document))

        self.assertEqual(images["rgs_map_file"].get("map_type"), "Base_Color")
        self.assertNotIn(
            "file",
            images["rgs_map_file"],
            "map_type file node must not bake a fileTextureName into the template",
        )
        self.assertNotIn("C:/some/machine", str(document))
        self.assertEqual(
            images["rgs_default_file"].get("file"),
            default_path,
            "file node with no map_type should retain its path",
        )

    def test_restore_drops_stale_map_path_when_no_texture(self):
        """Restoring a (legacy) template whose map_type slot still carries a
        baked path, with no matching texture supplied, must leave the file node
        empty rather than applying the stale machine-specific path.

        Regression hardening for the '../../..' mashup warning: this guards
        templates produced before the saver fix (or hand-edited) that the data
        scrub of the shipped set can't reach.
        """
        import yaml

        stale = (
            "O:/some/project/scenes/../../../../elsewhere/repo/tests/"
            "temp_textures/Legacy_Base_Color.png"
        )
        legacy = {
            "{{NODE_file_1}}": {
                "type": "file",
                "attributes": {"fileTextureName": stale},
                "connections": [],
                "metadata": {
                    "connected_to_shading_engine": False,
                    "map_type": "Base_Color",
                },
            }
        }
        legacy_path = os.path.join(self.temp_dir, "legacy_template.yaml")
        with open(legacy_path, "w") as fh:
            yaml.dump(legacy, fh, default_flow_style=False)

        # No texture_paths -> nothing can resolve for the Base_Color slot.
        restored = ShaderTemplates.restore_template(legacy_path, texture_paths=[])
        self.nodes_to_delete.extend(restored.values())

        file_node = restored["{{NODE_file_1}}"]
        self.assertTrue(cmds.objExists(file_node))
        self.assertEqual(
            cmds.getAttr(f"{file_node}.fileTextureName") or "",
            "",
            "stale baked map_type path must not be applied when unresolved",
        )

    def test_shipped_templates_have_no_baked_map_paths(self):
        """Guard the committed templates: no file node with a resolved map_type
        may carry a fileTextureName, and no path may contain a relative '..'
        mashup (machine/project-specific leakage)."""
        import glob
        import yaml
        from mayatk.mat_utils.shader_templates import _shader_templates as st_mod

        templates_dir = os.path.join(os.path.dirname(st_mod.__file__), "templates")
        template_files = glob.glob(os.path.join(templates_dir, "*.yaml"))
        self.assertTrue(template_files, "No shipped templates found.")

        offenders = []
        for path in template_files:
            base = os.path.basename(path)
            with open(path, encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
            for node_name, info in data.items():
                if not isinstance(info, dict) or info.get("type") != "file":
                    continue
                attrs = info.get("attributes", {}) or {}
                ftn = attrs.get("fileTextureName")
                map_type = (info.get("metadata", {}) or {}).get("map_type")
                if map_type and ftn is not None:
                    offenders.append(
                        f"{base}:{node_name} map_type={map_type} baked path: {ftn}"
                    )
                if ftn and ".." in ftn.replace("\\", "/").split("/"):
                    offenders.append(f"{base}:{node_name} '..' mashup: {ftn}")

        self.assertEqual(
            offenders,
            [],
            "Stale baked texture paths in shipped templates:\n" + "\n".join(offenders),
        )

    def test_restore_graph(self):
        """Test restoring a saved graph."""
        # Create a template file manually or via save
        shader = cmds.shadingNode("blinn", asShader=True, name="original_blinn")
        file_node = cmds.shadingNode("file", asTexture=True, name="original_file")
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.color")

        ShaderTemplates.save_template([shader, file_node], self.template_path)

        # Clear scene
        cmds.delete(shader, file_node)
        self.assertFalse(cmds.objExists("original_blinn"))

        # Restore graph
        restored = ShaderTemplates.restore_template(
            self.template_path, [], name="restored_shader"
        )

        # Track restored nodes for cleanup
        self.nodes_to_delete.extend(restored.values())
        self.assertEqual(restored["original_blinn"], "restored_shader")
        self.assertEqual(restored["original_file"], "original_file", "a node keeps its name")

        # Verify nodes are created
        blinns = cmds.ls(type="blinn")
        files = cmds.ls(type="file")

        self.assertTrue(len(blinns) > 0)
        self.assertTrue(len(files) > 0)

        # Verify connection
        connected = False
        for blinn in blinns:
            inputs = (
                cmds.listConnections(f"{blinn}.color", source=True, destination=False)
                or []
            )
            if inputs and inputs[0] in files:
                connected = True
                break
        self.assertTrue(connected)

    def test_complex_network_roundtrip(self):
        """Test saving and restoring a complex network with multiple node types."""
        # Create nodes
        shader = cmds.shadingNode("lambert", asShader=True, name="test_lambert")
        tex = cmds.shadingNode("file", asTexture=True, name="test_file")
        place = cmds.shadingNode("place2dTexture", asUtility=True, name="test_place2d")
        bump = cmds.shadingNode("bump2d", asUtility=True, name="test_bump")

        # Set some values
        cmds.setAttr(f"{shader}.color", 1, 0, 0, type="double3")
        cmds.setAttr(f"{place}.rotateUV", 45)
        cmds.setAttr(f"{bump}.bumpDepth", 0.5)

        # Connect
        cmds.connectAttr(f"{place}.outUV", f"{tex}.uvCoord")
        cmds.connectAttr(f"{place}.outUvFilterSize", f"{tex}.uvFilterSize")
        cmds.connectAttr(f"{tex}.outAlpha", f"{bump}.bumpValue")
        cmds.connectAttr(f"{bump}.outNormal", f"{shader}.normalCamera")

        # Save
        template_path = os.path.join(self.temp_dir, "complex_test.yaml")
        nodes = [shader, tex, place, bump]

        ShaderTemplates.save_template(nodes, template_path)

        # Clear scene
        cmds.delete(nodes)

        # Restore
        restored_nodes = ShaderTemplates.restore_template(template_path)
        self.nodes_to_delete.extend(restored_nodes.values())

        # Verify
        self.assertTrue(len(restored_nodes) >= 4, "Should restore at least 4 nodes.")

        # Check if place2d rotation is preserved
        place_node = next(
            (
                n
                for n in restored_nodes.values()
                if cmds.nodeType(n) == "place2dTexture"
            ),
            None,
        )
        self.assertIsNotNone(place_node, "place2dTexture node should be restored.")

        rot = cmds.getAttr(f"{place_node}.rotateUV")
        self.assertAlmostEqual(
            rot, 45.0, delta=1e-5, msg="Attribute value (rotateUV) should be preserved."
        )

    # -------------------------------------------------------------------------
    # Texture and File Node Tests
    # -------------------------------------------------------------------------

    def test_file_node_attributes_and_connections(self):
        """Test that file nodes retain their attributes and connections after restore."""
        # Create a file node with specific settings
        file_node = cmds.shadingNode("file", asTexture=True, name="attr_test_file")
        shader = cmds.shadingNode("lambert", asShader=True, name="attr_test_shader")

        # Set attributes
        test_path = os.path.join(self.temp_dir, "test_texture.png").replace("\\", "/")
        # Create a dummy file so it's valid
        with open(test_path, "w") as f:
            f.write("dummy")

        cmds.setAttr(f"{file_node}.fileTextureName", test_path, type="string")
        cmds.setAttr(f"{file_node}.alphaGain", 0.5)

        # Connect
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.color")

        # Save
        ShaderTemplates.save_template([shader, file_node], self.template_path)

        # Delete
        cmds.delete(shader, file_node)

        # Restore
        restored_nodes = ShaderTemplates.restore_template(self.template_path)
        self.nodes_to_delete.extend(restored_nodes.values())

        # Find restored file node
        restored_file = None
        for node in restored_nodes.values():
            if cmds.nodeType(node) == "file":
                restored_file = node
                break

        self.assertIsNotNone(restored_file, "File node should be restored")

        # Verify attributes
        restored_path = cmds.getAttr(f"{restored_file}.fileTextureName")
        # Normalize paths for comparison
        self.assertEqual(os.path.normpath(restored_path), os.path.normpath(test_path))

        self.assertAlmostEqual(cmds.getAttr(f"{restored_file}.alphaGain"), 0.5)

        # Verify connection
        outputs = (
            cmds.listConnections(
                f"{restored_file}.outColor", source=False, destination=True
            )
            or []
        )
        self.assertTrue(len(outputs) > 0, "File node should be connected to shader")
        self.assertEqual(cmds.nodeType(outputs[0]), "lambert")

    # -------------------------------------------------------------------------
    # Utility and Edge Case Tests
    # -------------------------------------------------------------------------

    def test_exclude_types(self):
        """Test excluding specific node types during save."""
        shader = cmds.shadingNode("lambert", asShader=True, name="test_lambert")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="testSG")
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader")
        self.nodes_to_delete.extend([shader, sg])

        ShaderTemplates.save_template(
            [shader, sg], self.template_path, exclude_types=["shadingEngine"]
        )

        # Read the file back to check
        import yaml

        with open(self.template_path, "r") as f:
            data = yaml.safe_load(f)

        self.assertEqual([node["type"] for node in data["nodes"]], ["lambert"])
        # The group it was on is said, so a rebuild gives the shader one.
        self.assertEqual(data["nodes"][0]["settings"], {"shading_group": True})

    def test_a_document_is_plain_data(self):
        """A compound is stated by its components, each a plain number: the
        file is written by ``yaml.safe_dump``, which takes nothing else."""
        import json

        node = cmds.createNode("lambert")
        cmds.setAttr(f"{node}.color", 0.1, 0.2, 0.3, type="double3")
        self.nodes_to_delete.append(node)

        document = GraphCollector.collect([node])
        values = document["nodes"][0]["values"]
        for component, expected in (("colorR", 0.1), ("colorG", 0.2), ("colorB", 0.3)):
            self.assertIsInstance(values[component], float)
            self.assertAlmostEqual(values[component], expected, places=6)
        self.assertEqual(json.loads(json.dumps(document)), document)

    def test_list_attr_keyable_behavior(self):
        """listAttr without the ``keyable`` filter still lists a non-keyable child
        (``colorR``) -- the attribute set ``NodeUtils.get_node_attributes`` reads."""
        node = cmds.createNode("lambert")
        cmds.setAttr(f"{node}.color", 0.5, 0.5, 0.5, type="double3")
        self.nodes_to_delete.append(node)

        # Default kwargs in NodeUtils.get_node_attributes
        kwargs = {
            "read": True,
            "hasData": True,
            "settable": True,
            "scalarAndArray": True,
            "keyable": False,
            "multi": True,
        }

        kwargs.pop("keyable")
        attrs_all = cmds.listAttr(node, **kwargs)

        self.assertIn(
            "colorR",
            attrs_all,
            "'colorR' should be present when keyable arg is removed.",
        )

    def test_logger_injection_receives_feedback(self):
        """A caller-supplied logger (e.g. the panel's redirected LoggingMixin
        logger) must receive save/restore feedback.

        Regression: the saver printed and the restorer logged to its own
        detached stdlib logger ('ShaderTemplateManager'), so texture-resolution
        and save messages never reached the panel's text-widget handler.
        """
        import logging

        shader = cmds.shadingNode("lambert", asShader=True, name="log_test_lambert")
        self.nodes_to_delete.append(shader)

        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("test_shader_templates_capture")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = _Capture()
        logger.addHandler(handler)
        try:
            ShaderTemplates.save_template([shader], self.template_path, logger=logger)
            self.assertTrue(
                any("saved to" in m for m in records),
                f"save feedback missing from injected logger: {records}",
            )

            records.clear()
            restored = ShaderTemplates.restore_template(
                self.template_path,
                texture_paths=["C:/nowhere/Foo_Base_Color.png"],
                logger=logger,
            )
            self.nodes_to_delete.extend(restored.values())
            self.assertTrue(
                any("Resolved" in m for m in records),
                f"restore feedback missing from injected logger: {records}",
            )
        finally:
            logger.removeHandler(handler)

    def test_a_restore_announces_what_it_built(self):
        """The ONE announcement of a restore, as of a save: the node count and the
        surface shader (the summary the panel used to build). Added: 2026-10-28"""
        shader = cmds.shadingNode("lambert", asShader=True, name="announce_lambert")
        self.nodes_to_delete.append(shader)
        ShaderTemplates.save_template([shader], self.template_path)

        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("test_shader_templates_announce")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = _Capture()
        logger.addHandler(handler)
        try:
            restored = ShaderTemplates.restore_template(self.template_path, logger=logger)
            self.nodes_to_delete.extend(restored.values())
        finally:
            logger.removeHandler(handler)
        summary = [m for m in records if m.startswith("Network created")]
        self.assertEqual(len(summary), 1, records)
        self.assertIn(f"Nodes created : {len(restored)}", summary[0])
        self.assertIn("Shader : ", summary[0])

        # A quiet logger gets no summary.
        records.clear()
        logger.setLevel(logging.WARNING)
        logger.addHandler(handler)
        try:
            restored = ShaderTemplates.restore_template(self.template_path, logger=logger)
            self.nodes_to_delete.extend(restored.values())
        finally:
            logger.removeHandler(handler)
        self.assertFalse([m for m in records if m.startswith("Network created")])

    def test_full_restoration_with_maps(self):
        """
        Extensive test to verify full graph restoration with correct map connections
        and no duplicate graphs.
        """
        from mayatk.mat_utils.game_shader import GameShader

        # 1. Setup Test Textures
        # We need to create dummy files that match the naming convention expected by TextureMapFactory
        tex_names = {
            "Base_Color": "Test_Base_Color.png",
            "Normal": "Test_Normal.png",
            "Metallic": "Test_Metallic.png",
            "Roughness": "Test_Roughness.png",
            "Ambient_Occlusion": "Test_AmbientOcclusion.png",
        }

        texture_paths = []
        try:
            from PIL import Image
        except ImportError:
            Image = None

        for map_type, name in tex_names.items():
            path = os.path.join(self.temp_dir, name).replace("\\", "/")
            # Create dummy image content
            if Image:
                img = Image.new("RGB", (32, 32), color="red")
                img.save(path)
            else:
                with open(path, "wb") as f:
                    f.write(
                        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
                    )
            texture_paths.append(path)

        # 2. Create Initial Network (Simulation of Generation)
        shader_gen = GameShader()
        result_node = shader_gen.create_network(textures=texture_paths)

        # result_node is likely the Shading Engine. Find the StingrayPBS node.
        original_pbs = None
        nodes_to_save = []

        if cmds.nodeType(result_node) == "shadingEngine":
            # Find surface shader
            connections = cmds.listConnections(f"{result_node}.surfaceShader")
            if connections:
                original_pbs = connections[0]
            nodes_to_save.append(result_node)
        else:
            original_pbs = result_node

        if original_pbs:
            nodes_to_save.extend(cmds.listHistory(original_pbs))

        self.nodes_to_delete.extend(nodes_to_save)

        # 3. Save Template
        ShaderTemplates.save_template(
            nodes_to_save,
            self.template_path,
            exclude_types=[
                "aiStandardSurface",
                "aiImage",
                "aiNormalMap",
                "aiSkyDomeLight",
            ],
        )

        # 4. Clear Scene
        cmds.delete(cmds.ls(type="StingrayPBS"))
        cmds.delete(cmds.ls(type="file"))
        cmds.delete(cmds.ls(type="shadingEngine"))
        cmds.delete(cmds.ls(type="place2dTexture"))

        # 5. Restore Template
        restored_nodes = ShaderTemplates.restore_template(
            self.template_path, texture_paths=texture_paths
        )
        self.nodes_to_delete.extend(restored_nodes.values())

        # 6. Verification

        # A. Check for single StingrayPBS node
        pbs_nodes = cmds.ls(type="StingrayPBS")
        self.assertEqual(len(pbs_nodes), 1, "Should have exactly one StingrayPBS node.")
        pbs_node = pbs_nodes[0]

        # B. Check for absence of Arnold nodes
        arnold_nodes = cmds.ls(type="aiStandardSurface")
        self.assertEqual(
            len(arnold_nodes), 0, "Should have no aiStandardSurface nodes."
        )

        # C. Check Connections
        expected_connections = {
            "TEX_color_map": "Test_Base_Color.png",
            "TEX_normal_map": "Test_Normal.png",
            "TEX_metallic_map": "Test_Metallic.png",
            "TEX_roughness_map": "Test_Roughness.png",
            "TEX_ao_map": "Test_AmbientOcclusion.png",
        }

        pbs_node_name = str(pbs_node)
        for attr_name, tex_name in expected_connections.items():
            # cmds.attributeQuery is the migration-safe replacement for
            # PyMEL's hasattr-on-string anti-pattern.
            if not cmds.attributeQuery(attr_name, node=pbs_node_name, exists=True):
                self.fail(f"StingrayPBS node missing attribute: {attr_name}")

            plug = f"{pbs_node_name}.{attr_name}"
            inputs = cmds.listConnections(plug, source=True, destination=False) or []

            # Compound attrs may carry connections only on their children.
            if not inputs:
                children = (
                    cmds.attributeQuery(
                        attr_name, node=pbs_node_name, listChildren=True
                    )
                    or []
                )
                for child in children:
                    inputs.extend(
                        cmds.listConnections(
                            f"{pbs_node_name}.{child}", source=True, destination=False
                        )
                        or []
                    )

            self.assertTrue(
                inputs,
                f"Attribute {attr_name} should have an input connection.",
            )
            input_node = inputs[0]
            self.assertEqual(
                cmds.nodeType(input_node),
                "file",
                f"Input to {attr_name} should be a file node.",
            )

            # Check file path
            file_path = cmds.getAttr(f"{input_node}.fileTextureName")

            # Allow ORM packed map for Metallic, Roughness, AO
            is_orm_packed = "ORM" in file_path and attr_name in [
                "TEX_metallic_map",
                "TEX_roughness_map",
                "TEX_ao_map",
            ]

            self.assertTrue(
                file_path.replace("\\", "/").endswith(tex_name) or is_orm_packed,
                f"File node for {attr_name} should point to {tex_name}, got {file_path}",
            )

    def test_partial_restoration_and_attributes(self):
        """
        Test restoring a template with only a subset of textures provided.
        Verifies that provided textures are assigned, and shader attributes are restored.
        """
        from mayatk.mat_utils.game_shader import GameShader

        # 1. Setup Test Textures (Full Set for Template Generation)
        tex_names = {
            "Base_Color": "Test_Base_Color.png",
            "Normal": "Test_Normal.png",
            "Metallic": "Test_Metallic.png",
            "Roughness": "Test_Roughness.png",
        }
        texture_paths = []
        try:
            from PIL import Image
        except ImportError:
            Image = None

        for name in tex_names.values():
            path = os.path.join(self.temp_dir, name).replace("\\", "/")
            if Image:
                img = Image.new("RGB", (32, 32), color="red")
                img.save(path)
            else:
                with open(path, "wb") as f:
                    f.write(
                        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
                    )
            texture_paths.append(path)

        # 2. Generate and Save Template
        shader_gen = GameShader()
        result_node = shader_gen.create_network(textures=texture_paths)

        original_pbs = None
        nodes_to_save = []
        if cmds.nodeType(result_node) == "shadingEngine":
            connections = cmds.listConnections(f"{result_node}.surfaceShader")
            if connections:
                original_pbs = connections[0]
            nodes_to_save.append(result_node)
        else:
            original_pbs = result_node

        if original_pbs:
            nodes_to_save.extend(cmds.listHistory(original_pbs))
            # Set a specific attribute value to test restoration.
            # (attributeQuery, not hasattr-on-string — the PyMel-migration
            # leftover hasattr was always False, so these never ran.)
            for attr in ("use_color_map", "use_metallic_map"):
                if cmds.attributeQuery(attr, node=str(original_pbs), exists=True):
                    cmds.setAttr(f"{original_pbs}.{attr}", 1.0)

        self.nodes_to_delete.extend(nodes_to_save)

        ShaderTemplates.save_template(
            nodes_to_save, self.template_path, exclude_types=["aiStandardSurface"]
        )

        # 3. Clear Scene
        cmds.delete(nodes_to_save)

        # 4. Restore with PARTIAL textures (Only Base Color)
        partial_textures = [p for p in texture_paths if "Base_Color" in p]

        restored_nodes = ShaderTemplates.restore_template(
            self.template_path, texture_paths=partial_textures
        )
        self.nodes_to_delete.extend(restored_nodes.values())

        # 5. Verify
        pbs_nodes = cmds.ls(type="StingrayPBS")
        self.assertEqual(len(pbs_nodes), 1)
        pbs_node = pbs_nodes[0]

        # Check Base Color Connection (Should be updated). These were vacuous
        # before: getattr/hasattr on a node-name *string* is always falsy, a
        # PyMel-migration leftover — the assertions below never executed.
        pbs_name = str(pbs_node)
        self.assertTrue(
            cmds.attributeQuery("TEX_color_map", node=pbs_name, exists=True),
            "StingrayPBS node missing TEX_color_map (Standard.sfx not loaded?)",
        )
        inputs = (
            cmds.listConnections(
                f"{pbs_name}.TEX_color_map", source=True, destination=False
            )
            or []
        )
        if not inputs:
            # Compound attrs may carry connections only on their children.
            children = (
                cmds.attributeQuery("TEX_color_map", node=pbs_name, listChildren=True)
                or []
            )
            for child in children:
                inputs.extend(
                    cmds.listConnections(
                        f"{pbs_name}.{child}", source=True, destination=False
                    )
                    or []
                )
        self.assertTrue(inputs, "Base Color should be connected")
        file_node = inputs[0]
        path = cmds.getAttr(f"{file_node}.fileTextureName")
        self.assertIn("Test_Base_Color.png", path, "Base Color path should be updated")

        # Check Attributes
        self.assertTrue(
            cmds.attributeQuery("use_color_map", node=pbs_name, exists=True),
            "StingrayPBS node missing use_color_map",
        )
        self.assertEqual(
            cmds.getAttr(f"{pbs_name}.use_color_map"),
            1.0,
            "use_color_map should be 1.0",
        )

        # Check Shading Engine Connection
        outputs = (
            cmds.listConnections(
                f"{pbs_node}.outColor",
                source=False,
                destination=True,
                type="shadingEngine",
            )
            or []
        )
        self.assertTrue(
            len(outputs) > 0, "StingrayPBS should be connected to a Shading Engine"
        )



class TestOlderForm(unittest.TestCase):
    """A template saved before the document had a version is published data:
    ``GraphRestorer.upgrade`` states it as a document (no Maya needed), and the
    shipped templates are that form. Added: 2026-12-02"""

    OLDER = {
        "{{NODE_lambert_1}}": {
            "type": "lambert",
            "attributes": {"diffuse": 0.5},
            "connections": [],
            "metadata": {"connected_to_shading_engine": True},
        },
        "{{NODE_file_1}}": {
            "type": "file",
            "attributes": {"alphaGain": 0.5, "fileTextureName": "C:/old/machine/Rock_Base_Color.png"},
            "connections": [{"source": "{{NODE_file_1}}.outColor", "target": "{{NODE_lambert_1}}.color"}],
            "metadata": {"connected_to_shading_engine": False, "map_type": "Base_Color"},
        },
        "{{NODE_file_2}}": {
            "type": "file",
            "attributes": {"fileTextureName": "C:/Program Files/Autodesk/Maya2025/presets/lut.png"},
            "connections": [],
            "metadata": {"connected_to_shading_engine": False, "map_type": None},
        },
    }

    def test_it_is_a_sound_document(self):
        document = GraphRestorer.upgrade(self.OLDER)
        self.assertEqual(ptk.MaterialGraph.problems(document), [])
        self.assertEqual((document["version"], document["app"]), (ptk.MaterialGraph.VERSION, "maya"))

    def test_placeholders_stay_the_ids(self):
        document = GraphRestorer.upgrade(self.OLDER)
        self.assertEqual(
            [node["id"] for node in document["nodes"]],
            ["{{NODE_lambert_1}}", "{{NODE_file_1}}", "{{NODE_file_2}}"],
        )
        self.assertEqual(
            document["links"],
            [{"source": "{{NODE_file_1}}", "output": "outColor", "target": "{{NODE_lambert_1}}", "input": "color"}],
        )

    def test_attributes_are_values_and_the_group_a_setting(self):
        by_id = {node["id"]: node for node in GraphRestorer.upgrade(self.OLDER)["nodes"]}
        self.assertEqual(by_id["{{NODE_lambert_1}}"]["values"], {"diffuse": 0.5})
        self.assertEqual(by_id["{{NODE_lambert_1}}"]["settings"], {"shading_group": True})
        self.assertEqual(by_id["{{NODE_file_1}}"]["values"], {"alphaGain": 0.5})

    def test_an_image_of_a_map_type_keeps_no_machine_path(self):
        by_id = {node["id"]: node for node in GraphRestorer.upgrade(self.OLDER)["nodes"]}
        self.assertEqual(by_id["{{NODE_file_1}}"]["image"], {"map_type": "Base_Color"})
        self.assertEqual(
            by_id["{{NODE_file_2}}"]["image"],
            {"file": "C:/Program Files/Autodesk/Maya2025/presets/lut.png"},
        )

    def test_every_shipped_template_reads_as_a_sound_document(self):
        for name in ShaderTemplates.SHIPPED_TEMPLATES:
            with self.subTest(template=name):
                document = ShaderTemplates.load_template(
                    os.path.join(ShaderTemplates.BUILTIN_DIR, f"{name}.yaml")
                )
                self.assertEqual(ptk.MaterialGraph.problems(document), [])
                self.assertTrue(any(node["type"] == "StingrayPBS" for node in document["nodes"]))
                self.assertTrue(
                    any((node.get("image") or {}).get("map_type") == "Base_Color" for node in document["nodes"])
                )


class TestGraphRoundTrip(MayaTkTestCase):
    """A network of the nodes artists reach for, saved as a document, rebuilt
    in a NEW scene, and read back off the rebuilt nodes: each thing a round
    trip once lost is a check here (an image's color space, the attributes a
    person added, a string, a second image of a map type), beside what was
    always kept. Added: 2026-12-02"""

    def setUp(self):
        super().setUp()
        self.store = ptk.TempArtifacts("mtk_shader_templates", policy="scoped")
        self.addCleanup(self.store.cleanup)
        self.folder = self.store.dir_path().replace("\\", "/")

    def png(self, name, sub=""):
        folder = f"{self.folder}/{sub}" if sub else self.folder
        os.makedirs(folder, exist_ok=True)
        path = f"{folder}/{name}"
        with open(path, "wb") as handle:
            handle.write(ptk.MaterialCorpus._png(bytes((200, 100, 50, 255)), 4))
        return path

    def file_node(self, name, image, space=None):
        node = cmds.shadingNode("file", asTexture=True, isColorManaged=True, name=name)
        place = cmds.shadingNode("place2dTexture", asUtility=True, name=f"{name}_place")
        cmds.connectAttr(f"{place}.outUV", f"{node}.uvCoord")
        cmds.connectAttr(f"{place}.outUvFilterSize", f"{node}.uvFilterSize")
        cmds.setAttr(f"{node}.fileTextureName", self.png(image), type="string")
        if space:
            cmds.setAttr(f"{node}.ignoreColorSpaceFileRules", True)
            cmds.setAttr(f"{node}.colorSpace", space, type="string")
        return node, place

    def audit(self):
        """One of everything the audit measured, wired into one network."""
        surface = cmds.shadingNode("standardSurface", asShader=True, name="audit_surface")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="audit_surfaceSG")
        cmds.connectAttr(f"{surface}.outColor", f"{group}.surfaceShader")
        cmds.setAttr(f"{surface}.coat", 0.5)
        cmds.addAttr(surface, longName="wearAmount", attributeType="double", minValue=0.0, maxValue=2.0,
                     defaultValue=0.25, keyable=True)
        cmds.setAttr(f"{surface}.wearAmount", 1.5)
        cmds.addAttr(surface, longName="owner", dataType="string")
        cmds.setAttr(f"{surface}.owner", "art", type="string")
        cmds.addAttr(surface, longName="finish", attributeType="enum", enumName="matte:satin:gloss", keyable=True)
        cmds.setAttr(f"{surface}.finish", 2)
        cmds.addAttr(surface, longName="tintColor", attributeType="float3", usedAsColor=True)
        for channel in "RGB":
            cmds.addAttr(surface, longName=f"tintColor{channel}", attributeType="float", parent="tintColor")
        cmds.setAttr(f"{surface}.tintColor", 0.1, 0.2, 0.3, type="float3")

        albedo, albedo_place = self.file_node("albedo", "Rock_BaseColor.png")
        cmds.setAttr(f"{albedo_place}.repeatU", 3)
        cmds.setAttr(f"{albedo}.alphaGain", 0.5)
        decal, _ = self.file_node("decal", "Decal_BaseColor.png")
        normal, _ = self.file_node("normal", "Rock_Normal.png", "Raw")
        self.png("Tile_Roughness.1002.png")
        rough, _ = self.file_node("rough", "Tile_Roughness.1001.png", "Raw")
        cmds.setAttr(f"{rough}.uvTilingMode", 3)

        over = cmds.shadingNode("layeredTexture", asTexture=True, name="over")
        cmds.connectAttr(f"{decal}.outColor", f"{over}.inputs[0].color")
        cmds.connectAttr(f"{albedo}.outColor", f"{over}.inputs[1].color")
        cmds.setAttr(f"{over}.inputs[0].blendMode", 6)
        cmds.setAttr(f"{over}.inputs[0].alpha", 0.5)
        cmds.connectAttr(f"{over}.outColor", f"{surface}.baseColor")

        bump = cmds.shadingNode("bump2d", asUtility=True, name="bump")
        cmds.setAttr(f"{bump}.bumpInterp", 1)
        cmds.connectAttr(f"{normal}.outAlpha", f"{bump}.bumpValue")
        cmds.connectAttr(f"{bump}.outNormal", f"{surface}.normalCamera")

        ramp = cmds.shadingNode("ramp", asTexture=True, name="ramp")
        cmds.setAttr(f"{ramp}.colorEntryList[0].color", 1, 0, 0, type="double3")
        cmds.setAttr(f"{ramp}.colorEntryList[1].position", 0.4)
        cmds.setAttr(f"{ramp}.colorEntryList[1].color", 1, 0.5, 0, type="double3")
        cmds.setAttr(f"{ramp}.colorEntryList[2].position", 0.9)
        cmds.setAttr(f"{ramp}.interpolation", 4)
        cmds.connectAttr(f"{ramp}.outColor", f"{surface}.coatColor")

        remap = cmds.shadingNode("remapValue", asUtility=True, name="remap")
        cmds.setAttr(f"{remap}.value[2].value_Position", 0.5)
        cmds.setAttr(f"{remap}.value[2].value_FloatValue", 0.8)
        cmds.setAttr(f"{remap}.value[2].value_Interp", 3)
        cmds.connectAttr(f"{rough}.outColorR", f"{remap}.inputValue")
        cmds.connectAttr(f"{remap}.outValue", f"{surface}.specularRoughness")
        return surface

    def capture(self, files):
        surface = self.audit()
        network = GraphCollector.network([surface], ShaderTemplates.EXCLUDE_TYPES)
        return GraphCollector.collect(network, files=files)

    # ------------------------------------------------------------ the document
    def test_the_capture_is_a_sound_document_of_plain_data(self):
        import json

        document = self.capture(files=False)
        self.assertEqual(ptk.MaterialGraph.problems(document), [])
        self.assertEqual((document["version"], document["app"]), (ptk.MaterialGraph.VERSION, "maya"))
        self.assertEqual(document["name"], "audit_surface")
        self.assertEqual(json.loads(json.dumps(document)), document)

    def test_every_image_is_stated_and_a_template_names_no_file(self):
        document = self.capture(files=False)
        images = dict(ptk.MaterialGraph.images(document))
        self.assertEqual(
            {node: image.get("map_type") for node, image in images.items()},
            {"albedo": "Base_Color", "decal": "Base_Color", "normal": "Normal", "rough": "Roughness"},
        )
        self.assertEqual(
            {node: image.get("colorspace") for node, image in images.items()},
            {"albedo": "sRGB", "decal": "sRGB", "normal": "Raw", "rough": "Raw"},
        )
        self.assertEqual(images["rough"].get("tiles"), [1001, 1002])
        self.assertFalse(any("file" in image for image in images.values()))
        self.assertNotIn(self.folder, str(document))

    def test_a_value_another_node_drives_is_not_stated(self):
        """``baseColor`` is fed by the layered texture: its components are the
        connection's, not values a person set."""
        document = self.capture(files=False)
        surface = next(node for node in document["nodes"] if node["id"] == "audit_surface")
        self.assertNotIn("baseColorR", surface["values"])
        self.assertNotIn("normalCameraX", surface["values"])
        self.assertEqual(surface["values"].get("coat"), 0.5)

    def test_an_added_attribute_is_declared(self):
        document = self.capture(files=False)
        surface = next(node for node in document["nodes"] if node["id"] == "audit_surface")
        declared = {entry["long_name"]: entry for entry in surface["settings"]["custom"]}
        self.assertEqual(set(declared), {"wearAmount", "owner", "finish", "tintColor"})
        self.assertEqual(
            (declared["wearAmount"]["attribute_type"], declared["wearAmount"]["min_value"], declared["wearAmount"]["max_value"]),
            ("double", 0.0, 2.0),
        )
        self.assertEqual(declared["finish"]["enum_names"], ["matte", "satin", "gloss"])
        self.assertTrue(declared["tintColor"]["used_as_color"])
        self.assertEqual(surface["values"].get("owner"), "art")

    # ------------------------------------------------- built again, same files
    def rebuilt(self):
        kept = self.capture(files=True)
        cmds.file(new=True, force=True)
        made = GraphRestorer.restore(kept)
        return kept, made

    def test_the_rebuilt_network_captures_as_the_one_that_was_saved(self):
        kept, made = self.rebuilt()
        self.assertEqual(sorted(made), sorted(node["id"] for node in kept["nodes"]))
        self.assertEqual(
            {node_id: node for node_id, node in made.items() if node_id != node}, {}, "nodes keep their names"
        )
        again = GraphCollector.collect(list(made.values()), files=True)
        self.assertEqual(ptk.MaterialGraph.diff(kept, again), [])

    def test_an_images_color_space_is_kept(self):
        """Maya's own rule reads every PNG as sRGB: a normal or packed map
        rebuilt without its color space is read wrong."""
        _, made = self.rebuilt()
        self.assertEqual(cmds.getAttr(f"{made['normal']}.colorSpace"), "Raw")
        self.assertEqual(cmds.getAttr(f"{made['rough']}.colorSpace"), "Raw")
        self.assertEqual(cmds.getAttr(f"{made['albedo']}.colorSpace"), "sRGB")

    def test_added_attributes_come_back_with_their_values(self):
        _, made = self.rebuilt()
        surface = made["audit_surface"]
        added = [
            attr
            for attr in cmds.listAttr(surface, userDefined=True) or []
            if not cmds.attributeQuery(attr, node=surface, listParent=True)
        ]
        self.assertEqual(sorted(added), ["finish", "owner", "tintColor", "wearAmount"])
        self.assertAlmostEqual(cmds.getAttr(f"{surface}.wearAmount"), 1.5)
        self.assertEqual(cmds.attributeQuery("wearAmount", node=surface, maximum=True), [2.0])
        self.assertEqual(cmds.getAttr(f"{surface}.owner"), "art")
        self.assertEqual(cmds.getAttr(f"{surface}.finish", asString=True), "gloss")
        for got, expected in zip(cmds.getAttr(f"{surface}.tintColor")[0], (0.1, 0.2, 0.3)):
            self.assertAlmostEqual(got, expected, places=6)

    def test_values_entries_and_links_are_kept(self):
        kept, made = self.rebuilt()
        self.assertAlmostEqual(cmds.getAttr(f"{made['audit_surface']}.coat"), 0.5)
        self.assertAlmostEqual(cmds.getAttr(f"{made['albedo_place']}.repeatU"), 3.0)
        self.assertAlmostEqual(cmds.getAttr(f"{made['albedo']}.alphaGain"), 0.5)
        self.assertEqual(cmds.getAttr(f"{made['ramp']}.colorEntryList", multiIndices=True), [0, 1, 2])
        self.assertAlmostEqual(cmds.getAttr(f"{made['ramp']}.colorEntryList[1].position"), 0.4, places=6)
        self.assertEqual(cmds.getAttr(f"{made['ramp']}.interpolation"), 4)
        self.assertAlmostEqual(cmds.getAttr(f"{made['remap']}.value[2].value_FloatValue"), 0.8, places=6)
        self.assertEqual(cmds.getAttr(f"{made['over']}.inputs[0].blendMode"), 6)
        self.assertEqual(
            cmds.listConnections(f"{made['audit_surface']}.baseColor", source=True, destination=False), [made["over"]]
        )
        self.assertEqual(
            cmds.listConnections(f"{made['over']}.inputs[0].color", source=True, destination=False), [made["decal"]]
        )
        groups = cmds.listConnections(made["audit_surface"], type="shadingEngine") or []
        self.assertEqual(len(set(groups)), 1, "the surface shader gets its shading group")
        self.assertEqual(len(kept["links"]), 16)

    def test_a_tiled_image_is_tiled_again(self):
        _, made = self.rebuilt()
        self.assertEqual(cmds.getAttr(f"{made['rough']}.uvTilingMode"), 3)
        self.assertTrue(cmds.getAttr(f"{made['rough']}.fileTextureName").endswith("Tile_Roughness.1001.png"))

    # ----------------------------------------------- built on a fresh texture set
    def test_two_images_of_one_map_type_take_two_files(self):
        """A base color and a decal are both a Base_Color: they once collapsed
        to one file."""
        document = self.capture(files=False)
        cmds.file(new=True, force=True)
        fresh = [
            self.png("Hull_BaseColor.png", "fresh"),
            self.png("Stripe_BaseColor.png", "fresh"),
            self.png("Hull_Normal.png", "fresh"),
            self.png("Hull_Roughness.png", "fresh"),
        ]
        made = GraphRestorer.restore(document, textures=fresh)
        names = {
            node_id: os.path.basename(cmds.getAttr(f"{made[node_id]}.fileTextureName") or "")
            for node_id in ("decal", "albedo", "normal", "rough")
        }
        # Images take a type's files in document order: the decal is saved first.
        self.assertEqual(
            names,
            {
                "decal": "Hull_BaseColor.png",
                "albedo": "Stripe_BaseColor.png",
                "normal": "Hull_Normal.png",
                "rough": "Hull_Roughness.png",
            },
        )
        self.assertEqual(cmds.getAttr(f"{made['normal']}.colorSpace"), "Raw")
        self.assertEqual(cmds.getAttr(f"{made['rough']}.uvTilingMode"), 0, "a lone fresh file is one image")
        self.assertEqual(made["audit_surface"], "Hull", "the shader is named for the fresh set")

    def test_a_fresh_tile_set_is_tiled(self):
        document = self.capture(files=False)
        cmds.file(new=True, force=True)
        fresh = [self.png("Deck_Roughness.1001.png", "tiled"), self.png("Deck_Roughness.1002.png", "tiled")]
        made = GraphRestorer.restore(document, textures=fresh)
        self.assertEqual(cmds.getAttr(f"{made['rough']}.uvTilingMode"), 3)
        self.assertTrue(cmds.getAttr(f"{made['rough']}.fileTextureName").endswith("Deck_Roughness.1001.png"))

    # --------------------------------------------------------- the older form
    def test_an_older_template_takes_its_map_types_color_space(self):
        """The older form held no color space: an image bound to a fresh file
        takes its map type's, never Maya's sRGB for every PNG."""
        older = {
            "{{NODE_lambert_1}}": {"type": "lambert", "attributes": {}, "connections": [],
                                    "metadata": {"connected_to_shading_engine": True}},
            "{{NODE_file_1}}": {"type": "file", "attributes": {},
                                 "connections": [{"source": "{{NODE_file_1}}.outColor",
                                                  "target": "{{NODE_lambert_1}}.color"}],
                                 "metadata": {"connected_to_shading_engine": False, "map_type": "Base_Color"}},
            "{{NODE_file_2}}": {"type": "file", "attributes": {}, "connections": [],
                                 "metadata": {"connected_to_shading_engine": False, "map_type": "Normal"}},
        }
        fresh = [self.png("Hull_BaseColor.png", "older"), self.png("Hull_Normal.png", "older")]
        made = GraphRestorer.restore(older, textures=fresh)
        self.assertEqual(sorted(made), sorted(older), "placeholders stay the keys")
        self.assertEqual(cmds.getAttr(f"{made['{{NODE_file_2}}']}.colorSpace"), "Raw")
        self.assertEqual(cmds.getAttr(f"{made['{{NODE_file_1}}']}.colorSpace"), "sRGB")
        self.assertEqual(
            cmds.listConnections(f"{made['{{NODE_lambert_1}}']}.color", source=True, destination=False),
            [made["{{NODE_file_1}}"]],
        )

    def test_every_shipped_template_builds_its_network_on_fresh_textures(self):
        """Each shipped template, still on disk in the older form, builds
        every node it names, and each image bound to a fresh file takes its
        map type's color space (each came back sRGB before, a normal or a
        packed map read as color)."""
        maps = ("Base_Color", "Normal", "Metallic", "Roughness", "Ambient_Occlusion", "Emissive", "Opacity", "Height")
        registry = ptk.MapRegistry()
        for name in ShaderTemplates.SHIPPED_TEMPLATES:
            with self.subTest(template=name):
                cmds.file(new=True, force=True)
                path = os.path.join(ShaderTemplates.BUILTIN_DIR, f"{name}.yaml")
                document = ShaderTemplates.load_template(path)
                sub = name.replace(" ", "_")
                fresh = [self.png(f"Crate_{map_type}.png", sub) for map_type in maps]
                made = ShaderTemplates.restore_template(path, texture_paths=fresh, name="Crate_MAT")
                self.assertEqual(sorted(made), sorted(node["id"] for node in document["nodes"]))
                spaces = set()
                for node in document["nodes"]:
                    built = made[node["id"]]
                    self.assertEqual(cmds.nodeType(built), node["type"], node["id"])
                    map_type = (node.get("image") or {}).get("map_type")
                    if not map_type or f"/{sub}/" not in (cmds.getAttr(f"{built}.fileTextureName") or ""):
                        continue
                    wanted = "sRGB" if registry.get(map_type).color_space == "sRGB" else "Raw"
                    self.assertEqual(cmds.getAttr(f"{built}.colorSpace"), wanted, f"{node['id']} ({map_type})")
                    spaces.add(wanted)
                self.assertEqual(spaces, {"sRGB", "Raw"}, "a color map and a data map were both bound")
                shader = next(made[n["id"]] for n in document["nodes"] if n["type"] == "StingrayPBS")
                self.assertTrue(cmds.listConnections(shader, type="shadingEngine"))

    def test_a_document_of_another_version_is_refused(self):
        document = dict(self.capture(files=False), version=ptk.MaterialGraph.VERSION + 1)
        with self.assertRaises(ValueError):
            GraphRestorer.restore(document)
        path = os.path.join(self.folder, "later.yaml")
        import yaml

        with open(path, "w", encoding="utf-8") as handle:
            yaml.safe_dump(document, handle)
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("test_shader_templates_later")
        logger.propagate = False
        logger.addHandler(_Capture())
        self.assertEqual(ShaderTemplates.restore_template(path, logger=logger), {})
        self.assertTrue(any("version" in message for message in records), records)


class TestGraphOutline(MayaTkTestCase):
    """``GraphCollector.outline``: a network as a reader walks it -- its node
    types, the values asked for, its images and its links -- without the cost
    of a capture (every value of every node)."""

    def setUp(self):
        super().setUp()
        self.shader = cmds.shadingNode("standardSurface", asShader=True, name="ol_mat")
        self.tex = cmds.shadingNode("file", asTexture=True, isColorManaged=True, name="ol_file")
        cmds.setAttr(f"{self.tex}.fileTextureName", "C:/x/T_ORM.png", type="string")
        cmds.setAttr(f"{self.tex}.alphaIsLuminance", True)

    @staticmethod
    def _links(document):
        return sorted(document["links"], key=lambda link: (link["source"], link["output"], link["input"]))

    def test_it_is_a_sound_document_of_types_images_and_links(self):
        cmds.connectAttr(f"{self.tex}.outColor", f"{self.shader}.baseColor")
        document = GraphCollector.outline([self.shader, self.tex])
        self.assertEqual(ptk.MaterialGraph.problems(document), [])
        self.assertEqual(document["app"], GraphCollector.APP)
        self.assertEqual(document["name"], self.shader)
        surface, image = document["nodes"]
        self.assertEqual(surface, {"id": "ol_mat", "type": "standardSurface"})
        self.assertEqual((image["id"], image["type"], image["image"]["file"]), ("ol_file", "file", "C:/x/T_ORM.png"))
        self.assertEqual(
            document["links"],
            [{"source": "ol_file", "output": "outColor", "target": "ol_mat", "input": "baseColor"}],
        )

    def test_only_the_values_asked_for_are_stated(self):
        cmds.setAttr(f"{self.shader}.specularRoughness", 0.7)
        plain = GraphCollector.outline([self.shader, self.tex])
        self.assertFalse(any("values" in node for node in plain["nodes"]))
        asked = GraphCollector.outline([self.shader, self.tex], values=("alphaIsLuminance", "bumpInterp"))
        self.assertEqual(
            {node["id"]: node.get("values") for node in asked["nodes"]},
            {"ol_mat": None, "ol_file": {"alphaIsLuminance": True}},
        )

    def test_a_component_plug_names_the_plug_it_is_a_component_of(self):
        reverse = cmds.shadingNode("reverse", asUtility=True, name="ol_reverse")
        cmds.connectAttr(f"{self.tex}.outColorG", f"{reverse}.inputX")
        cmds.connectAttr(f"{reverse}.outputX", f"{self.shader}.opacityR")
        cmds.connectAttr(f"{self.tex}.outAlpha", f"{self.shader}.metalness")
        document = GraphCollector.outline([self.shader, self.tex, reverse])
        self.assertEqual(ptk.MaterialGraph.problems(document), [])
        self.assertEqual(
            self._links(document),
            [
                {"source": "ol_file", "output": "outAlpha", "target": "ol_mat", "input": "metalness"},
                {
                    "source": "ol_file",
                    "output": "outColorG",
                    "output_of": ["outColor", 1],
                    "target": "ol_reverse",
                    "input": "inputX",
                    "input_of": ["input", 0],
                },
                {
                    "source": "ol_reverse",
                    "output": "outputX",
                    "output_of": ["output", 0],
                    "target": "ol_mat",
                    "input": "opacityR",
                    "input_of": ["opacity", 0],
                },
            ],
        )

    def test_a_capture_names_them_too(self):
        cmds.connectAttr(f"{self.tex}.outColorG", f"{self.shader}.specularRoughness")
        cmds.connectAttr(f"{self.tex}.outColor", f"{self.shader}.baseColor")
        self.assertEqual(
            self._links(GraphCollector.collect([self.shader, self.tex])),
            self._links(GraphCollector.outline([self.shader, self.tex])),
        )

    def test_a_link_to_a_node_outside_is_left_out_and_none_is_no_document(self):
        cmds.connectAttr(f"{self.tex}.outColor", f"{self.shader}.baseColor")
        self.assertEqual(GraphCollector.outline([self.tex])["links"], [])
        self.assertEqual(GraphCollector.outline([]), {})
