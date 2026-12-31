# !/usr/bin/python
# coding=utf-8
"""``ShadowPreview`` (``rig_utils/shadow_rig/shadow_preview.py``), the device-free half.

A ``GLSLShader`` / ``dx11Shader`` only compiles on a Viewport 2.0 device, and
mayapy has none, so what runs here is everything AROUND the effect: the
device classifier against real ``ogs`` report shapes, the assembled effect
text for both languages (the shared body inside Maya's prologue, the texel
hook declared before it), the headless refusal, and the one rule the whole
design rests on -- a plane wearing a preview still reports its real
material, so the export record never changes.

The preview is ``attach``'s own, on a stand-in effect: a ``surfaceShader``
wearing the effect's uniforms (:class:`_StandInEffect`). The compiled effect,
the live uniforms and the rendered pixels are
``shadow_preview_device_check.py``'s, which launches a fresh GUI Maya per
device and cannot run in this harness.
"""

import json
import math
import os
import shutil
import struct
import tempfile
import unittest
import zlib
from unittest import mock

import maya.cmds as cmds
import numpy as np

try:
    from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview
    from mayatk.rig_utils.shadow_rig import ShadowRig
except ImportError:
    import sys

    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview
    from mayatk.rig_utils.shadow_rig import ShadowRig

import pythontk as ptk
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.script_job_manager import ScriptJobManager
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.rig_utils.shadow_rig import shadow_preview as preview_module
from base_test import MayaTkTestCase


class _StandInEffect:
    """``maya.cmds`` for ``ShadowPreview.attach`` with no viewport: the
    hardware shader it asks for is a ``surfaceShader`` wearing the uniforms
    ``_bind`` writes; every other command is Maya's own."""

    VECTORS = ("gHorizonTex", "gOrigin", "gAxisA", "gAxisB", "gAxisUp", "gSource")
    NUMBERS = (
        "gSourceW gSourceDiameter gSourceAngle gGround gSize gSpans gLevels "
        "gBoundsA0 gBoundsA1 gBoundsB0 gBoundsB1 gHeightScale gRectSX gRectSY "
        "gRectOX gRectOY gOpacity"
    ).split()

    def __getattr__(self, name):
        return getattr(cmds, name)

    def shadingNode(self, _node_type, **flags):
        node = cmds.shadingNode("surfaceShader", **flags)
        cmds.addAttr(node, longName="shader", dataType="string")
        cmds.addAttr(node, longName="techniques", dataType="stringArray")
        cmds.setAttr(f"{node}.techniques", 1, "Main", type="stringArray")
        for name in self.VECTORS:
            cmds.addAttr(node, longName=name, attributeType="double3")
            for axis in "XYZ":
                cmds.addAttr(
                    node, longName=name + axis, attributeType="double", parent=name
                )
        for name in self.NUMBERS:
            cmds.addAttr(node, longName=name, attributeType="double")
        return node


class TestDeviceClassifier(unittest.TestCase):
    """``classify_device`` over the report shapes ``cmds.ogs`` produces."""

    def test_directx_11(self):
        info = ["Adapter : NVIDIA GeForce RTX 3070 Ti", "API : DirectX 11.0"]
        self.assertEqual(ShadowPreview.classify_device(info), "dx11")

    def test_opengl_core_profile_is_pixel_shader_5(self):
        info = ["API : OpenGL V.4.6", "Shader versions : Vertex 5, Pixel 5"]
        self.assertEqual(ShadowPreview.classify_device(info), "glcore")

    def test_legacy_opengl_is_pixel_shader_4(self):
        """The device the effect fails on SILENTLY (techniques == []), so it
        must be told apart from Core Profile up front."""
        info = ["API : OpenGL V.4.6", "Shader versions : Vertex 4, Pixel 4"]
        self.assertEqual(ShadowPreview.classify_device(info), "gl")

    def test_nothing_is_none(self):
        self.assertIsNone(ShadowPreview.classify_device([]))
        self.assertIsNone(ShadowPreview.classify_device(None))
        self.assertIsNone(ShadowPreview.classify_device(["Adapter : software"]))

    def test_each_device_names_its_language_or_its_refusal(self):
        self.assertEqual(ShadowPreview.LANGUAGE_BY_DEVICE["dx11"], "hlsl")
        self.assertEqual(ShadowPreview.LANGUAGE_BY_DEVICE["glcore"], "glsl")
        self.assertEqual(ShadowPreview.refusal("dx11"), "")
        self.assertIn("legacy OpenGL", ShadowPreview.refusal("gl"))
        self.assertIn("Viewport 2.0", ShadowPreview.refusal(None))


class TestEffectText(unittest.TestCase):
    """The assembled effects: Maya's prologue around the shared body."""

    def test_both_languages_carry_the_shared_body_after_the_hook(self):
        for language in ("glsl", "hlsl"):
            text = ShadowPreview.effect_text(language)
            body = ptk.ShadowHorizon.shader_source(language)
            self.assertIn(body, text, language)
            # SH_Fetch is the host's and the body calls it: declared first.
            self.assertLess(
                text.index("SH_Fetch(int tile"), text.index("float ShAlpha("), language
            )
            self.assertIn("technique", text)
            self.assertIn('Transparency = "Transparent"', text)

    def test_the_ogsfx_speaks_mayas_dialect(self):
        """The two traps that each cost a compile cycle: an ``attribute``
        block takes NO trailing semicolon, and only known semantics."""
        text = ShadowPreview.effect_text("glsl")
        self.assertTrue(text.startswith("#version 410"))
        for block in (
            "attribute vs_input",
            "attribute vs_to_ps",
            "attribute ps_output",
        ):
            start = text.index(block)
            close = text.index("}", start)
            self.assertNotEqual(text[close : close + 2], "};", block)
        self.assertNotIn(": Position", text)

    def test_the_fx_is_hlsl_spelled(self):
        text = ShadowPreview.effect_text("hlsl")
        self.assertIn("#define SH_HLSL 1", text)
        self.assertIn("technique11 Main", text)
        self.assertIn("gHorizonTex.Load(", text)

    def test_every_uniform_the_binder_writes_is_declared(self):
        """``_bind`` sets and connects these by name; a rename on one side
        would surface as a connectAttr error in a live Maya only."""
        names = (
            "gOrigin",
            "gAxisA",
            "gAxisB",
            "gAxisUp",
            "gSource",
            "gSourceW",
            "gSourceDiameter",
            "gSourceAngle",
            "gGround",
            "gSize",
            "gSpans",
            "gLevels",
            "gBoundsA0",
            "gBoundsA1",
            "gBoundsB0",
            "gBoundsB1",
            "gHeightScale",
            "gRectSX",
            "gRectSY",
            "gRectOX",
            "gRectOY",
            "gOpacity",
            "gHorizonTex",
        )
        for language in ("glsl", "hlsl"):
            text = ShadowPreview.effect_text(language)
            for name in names:
                self.assertIn(f" {name}", text, f"{language}: {name}")


class TestPreviewLifecycle(MayaTkTestCase):
    """The plane-side contract, with a stand-in shader for the effect."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="Box", width=2, height=2, depth=2)[0]
        self.rig = ShadowRig.create(
            [self.cube],
            light_pos=(5, 10, 5),
            texture_res=64,
            rig_type="horizon",
            horizon_size=32,
            horizon_spans=2,
        )
        self.plane = self.rig.shadow_plane
        self._paths = [self.rig.texture_path, self.rig.horizon_path]
        self._saved = None

    def tearDown(self):
        ScriptJobManager.instance().unsubscribe_all(ShadowPreview._OWNER)
        FbxUtils.disable_export_producer(ptk.SceneRecords.SHADOWS)
        ShadowPreview._held = []
        for path in self._paths:
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
        super().tearDown()

    def test_the_layout_states_the_pyramid_levels_its_size_implies(self):
        """The record states a map's layout, not what follows from it: the
        pyramid's levels are log2(size), derived here as every reader
        derives them -- read off the record, they went to 0 once it
        stopped carrying them. Added: 2026-10-20"""
        horizon = ShadowRig.plane_record(self.plane)["horizon"]
        constants = ShadowPreview._layout_constants(horizon)
        self.assertEqual(constants["gSize"], horizon["size"])
        self.assertEqual(constants["gLevels"], round(math.log2(horizon["size"])))

    #: What the effect measures in the unit of a world matrix, a centimeter whatever the scene's.
    LENGTHS = ("gBoundsA0", "gBoundsA1", "gBoundsB0", "gBoundsB1", "gHeightScale", "gGround", "gSourceDiameter")

    def test_the_effect_is_given_the_records_meters_in_centimeters(self):
        """The record states meters since its version 4, and the effect's positions come from world matrices:
        given as they were, the map lay a hundredth of its size about the contact and no shadow drew.
        Added: 2026-12-29"""
        horizon = ShadowRig.plane_record(self.plane)["horizon"]
        constants = ShadowPreview._layout_constants(horizon)
        said = [constants[name] for name in self.LENGTHS[:4]]
        for value, meters in zip(said, horizon["bounds"]):
            self.assertAlmostEqual(value, 100 * meters, 6)
        self.assertAlmostEqual(constants["gHeightScale"], 100 * horizon["height_scale"], 6)
        for low, high in (said[:2], said[2:]):  # the box is 2 wide, and stands on its contact
            self.assertLess(low, -0.9)
            self.assertGreater(high, 0.9)

    def test_a_rig_built_in_meters_reaches_the_effect_at_the_same_size(self):
        """The light's size and the ground's height are the rig's own numbers, in the unit it was built in.
        Added: 2026-12-29"""

        def given(scale):
            """What the effect is given of a rig of one size, its numbers *scale* to a centimeter."""
            cmds.file(new=True, force=True)
            cmds.currentUnit(linear="cm" if scale == 1 else "m")
            box = cmds.polyCube(name="Box", width=200 * scale, height=200 * scale, depth=200 * scale)[0]
            cmds.move(0, 150 * scale, 0, box)
            rig = ShadowRig.create(
                [box], light_pos=(500 * scale, 1000 * scale, 500 * scale), texture_res=64,
                rig_type="horizon", horizon_size=32, horizon_spans=2, ground_height=20 * scale,
            )
            self.plane = rig.shadow_plane
            cmds.setAttr(f"{self.plane}.sourceSize", 30 * scale)
            self._paths += [rig.texture_path, rig.horizon_path]
            fx, _sg, _snapshot = self._simulate_attach()
            values = {name: cmds.getAttr(f"{fx}.{name}") for name in self.LENGTHS}
            points = {name + axis: cmds.getAttr(f"{fx}.{name}{axis}") for name in ("gOrigin", "gSource") for axis in "XYZ"}
            ShadowPreview.detach(self.plane)
            self.assertEqual(self._preview_nodes(), {}, "what the preview built is gone with it")
            return {**values, **points}

        in_centimeters, in_meters = given(1), given(0.01)
        self.assertAlmostEqual(in_centimeters["gSourceDiameter"], 30, 4)
        self.assertAlmostEqual(in_centimeters["gOriginY"], 50, 4)
        self.assertAlmostEqual(in_centimeters["gSourceY"], 1000, 3)
        for name, value in in_centimeters.items():
            self.assertAlmostEqual(in_meters[name], value, 2, name)

    def _simulate_attach(self):
        """``attach`` on the stand-in effect: ``(shader, shading group, the
        assignment it stands in for)``."""
        with (
            mock.patch.object(preview_module, "cmds", _StandInEffect()),
            mock.patch.object(preview_module.Plugins, "load"),
        ):
            fx = ShadowPreview.attach(self.plane, language="glsl")
        (sg,) = cmds.listConnections(fx, type="shadingEngine")
        return fx, sg, ShadowPreview.restore_snapshot(self.plane)

    def _worn(self, plane=None):
        """The shading groups *plane* (the test's own) is a member of now."""
        shape = cmds.listRelatives(plane or self.plane, shapes=True, fullPath=True)[0]
        return sorted(set(cmds.listConnections(shape, type="shadingEngine") or []))

    @staticmethod
    def _preview_nodes():
        """``{uuid: name}`` of every node a preview built."""
        names = cmds.ls(f"*{ShadowPreview.INFIX}*") or []
        return dict(zip(cmds.ls(names, uuid=True), names)) if names else {}

    def _fresh_undo(self):
        """An empty undo queue that records, as a person's session has."""
        was = cmds.undoInfo(query=True, state=True)
        self.addCleanup(cmds.undoInfo, state=was)
        cmds.undoInfo(state=False)
        cmds.undoInfo(state=True, infinity=True)

    def _exports(self):
        """Every way a write goes out, each a callable: a bracket (the Scene
        Exporter's, a hand-off's) and Maya's own File > Export commands."""
        path = self.temp_path("previewed_{}.fbx").format

        def bracket():
            with FbxUtils.export_prepared(FbxUtils.export_context()):
                pass

        def export_all():
            cmds.file(path("all"), force=True, type="FBX export", exportAll=True)

        def export_selected():
            with CoreUtils.undo_disabled():  # the person's own step, not the export's
                cmds.select(self.cube, self.plane)
            cmds.file(path("some"), force=True, type="FBX export", exportSelected=True)

        cmds.loadPlugin("fbxmaya", quiet=True)
        return {"bracket": bracket, "all": export_all, "selected": export_selected}

    def test_preview_files_cache_in_the_scene_project_not_beside_the_map(self):
        """The effect file and the 16-bit texture are viewport-only: they go
        to the scene project's ``cache/preview`` (``Workspace.cache_dir``),
        never into the texture folder beside the map, where they read as
        deliverable maps. Added: 2026-10-13"""
        import shutil
        import tempfile

        root = os.path.realpath(tempfile.mkdtemp(prefix="shadow_preview_cache_"))
        self.addCleanup(shutil.rmtree, root, True)
        ptk.Workspace.create(root, create_dirs=False)
        textures = os.path.join(root, "sourceimages")
        os.makedirs(textures)
        os.makedirs(os.path.join(root, "scenes"))
        cmds.file(rename=os.path.join(root, "scenes", "shot.ma"))
        png = os.path.join(textures, "Box_horizon.png")
        shutil.copy2(self.rig.horizon_path, png)

        texture = ShadowPreview._write_texture(png)
        effect = ShadowPreview._write_effect(ShadowPreview.preview_dir(), "glsl")
        cache = os.path.normcase(os.path.join(root, "cache", "preview"))
        for path in (texture, effect):
            self.assertTrue(os.path.isfile(path), path)
            self.assertEqual(
                os.path.normcase(os.path.dirname(os.path.normpath(path))), cache
            )
        self.assertEqual(os.listdir(textures), ["Box_horizon.png"])

    def test_headless_has_no_device_and_attach_refuses_with_the_reason(self):
        self.assertIsNone(ShadowPreview.device())
        language, refusal = ShadowPreview.language()
        self.assertIsNone(language)
        self.assertIn("Viewport 2.0", refusal)
        with self.assertRaises(ValueError) as caught:
            ShadowPreview.attach(self.plane)
        self.assertIn("Viewport 2.0", str(caught.exception))
        self.assertFalse(ShadowPreview.is_attached(self.plane))

    def test_a_projected_plane_is_refused_before_the_device_is_asked(self):
        projected = ShadowRig.create(
            [self.cube], light_pos=(5, 10, 5), texture_res=64, source_name="other"
        )
        self._paths.append(projected.texture_path)
        with self.assertRaises(ValueError) as caught:
            ShadowPreview.attach(projected.shadow_plane, language="glsl")
        self.assertIn("not a horizon", str(caught.exception))

    def test_the_effect_file_lands_beside_the_map_and_is_rewritten_only_on_change(self):
        folder = os.path.dirname(self.rig.horizon_path)
        path = ShadowPreview._write_effect(folder, "glsl")
        self._paths.append(path)
        self.assertEqual(os.path.dirname(path), folder.replace("\\", "/"))
        self.assertTrue(path.endswith("shadow_horizon_preview.ogsfx"))
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), ShadowPreview.effect_text("glsl"))
        mtime = os.path.getmtime(path)
        self.assertEqual(ShadowPreview._write_effect(folder, "glsl"), path)
        self.assertEqual(os.path.getmtime(path), mtime, "rewritten unchanged")

    def test_same_named_maps_keep_their_own_promotions(self):
        """Pre-release review 2026-10-13: the promotion was named by the map's
        stem alone in one project folder, so two scenes' ``Box_horizon.png``
        overwrote each other's -- each preview showed the other's shadow."""
        with mock.patch.object(
            ShadowPreview, "preview_dir", return_value="C:/proj/cache/preview"
        ):
            first = ShadowPreview.texture_path("C:/proj/sourceimages/a/Box_horizon.png")
            second = ShadowPreview.texture_path(
                "C:/proj/sourceimages/b/Box_horizon.png"
            )
            again = ShadowPreview.texture_path("C:/proj/sourceimages/a/Box_horizon.png")
        self.assertNotEqual(first, second)
        self.assertEqual(first, again, "one map, one promotion")

    def test_the_bound_texture_is_the_maps_16_bit_promotion(self):
        """VP2's OpenGL path sRGB-decodes an 8-bit texture a GLSLShader
        samples (measured by the device check: R came back as the sRGB decode
        of its byte, A untouched, and the floating layer vanished), so the
        preview binds a 16-bit promotion of the map instead -- every sample
        the map's byte times 257 -- written once, refreshed after a re-bake,
        in the project's ``cache/preview`` (:meth:`ShadowPreview.texture_path`)."""
        png = self.rig.horizon_path
        path = ShadowPreview._write_texture(png)
        self._paths.append(path)
        self.assertEqual(path, ShadowPreview.texture_path(png))
        self.assertRegex(
            os.path.basename(path),
            r"^Box_horizon_[0-9a-f]{8}"
            + ShadowPreview.TEXTURE_SUFFIX.replace(".", r"\.")
            + "$",
        )
        with open(path, "rb") as fh:
            data = fh.read()
        width, height, depth, colour = struct.unpack(">IIBB", data[16:26])
        self.assertEqual((depth, colour), (16, 6), "16-bit RGBA")
        idat, pos = b"", 8
        while pos < len(data):
            length, kind = struct.unpack(">I4s", data[pos : pos + 8])
            if kind == b"IDAT":
                idat += data[pos + 8 : pos + 8 + length]
            pos += 12 + length
        rows = np.frombuffer(zlib.decompress(idat), np.uint8)
        rows = rows.reshape(height, 1 + width * 8)
        promoted = rows[:, 1:].copy().view(">u2").reshape(height, width, 4)
        original = np.asarray(
            ptk.ImgUtils.load_image(png).convert("RGBA"), dtype=np.uint16
        )
        np.testing.assert_array_equal(promoted.astype(np.uint16), original * 257)

        mtime = os.path.getmtime(path)
        self.assertEqual(ShadowPreview._write_texture(png), path)
        self.assertEqual(os.path.getmtime(path), mtime, "rewritten while current")
        os.utime(path, (mtime - 10, mtime - 10))  # now older than the map
        ShadowPreview._write_texture(png)
        self.assertGreater(
            os.path.getmtime(path), mtime - 10, "refreshed after a re-bake"
        )

    def test_the_record_and_the_accessors_see_through_a_preview(self):
        """THE guard: a plane wearing a preview reports its real material.

        Without it ``plane_record`` published no silhouette image -- the
        silhouette's file node is found by walking the plane's shading
        groups, which the preview's membership swap replaces -- and the R6
        fallback silently vanished from ``shadows``.
        """
        before = ShadowRig.plane_record(self.plane)
        node_before = ShadowRig._plane_texture_node(self.plane)
        shading_before = ShadowRig._plane_shading(self.plane)
        self.assertTrue(before["silhouette"]["texture"])
        self.assertIsNotNone(node_before)

        fx, sg, snapshot = self._simulate_attach()
        self.assertTrue(ShadowPreview.is_attached(self.plane))
        self.assertEqual(ShadowPreview.shader_node(self.plane), fx)
        self.assertEqual(ShadowPreview.restore_snapshot(self.plane), snapshot)
        self.assertEqual(ShadowPreview.attached_planes(), [self.plane])
        # The LIVE membership is the preview's...
        shape = cmds.listRelatives(self.plane, shapes=True, fullPath=True)[0]
        self.assertEqual(cmds.listConnections(shape, type="shadingEngine"), [sg])
        # ...and every accessor still answers from the real network.
        self.assertEqual(ShadowRig._plane_shading_groups(self.plane), list(snapshot))
        self.assertEqual(ShadowRig._plane_texture_node(self.plane), node_before)
        self.assertEqual(ShadowRig._plane_shading(self.plane), shading_before)
        self.assertEqual(ShadowRig.plane_record(self.plane), before)

        self.assertTrue(ShadowPreview.detach(self.plane))
        self.assertFalse(ShadowPreview.is_attached(self.plane))
        self.assertEqual(
            sorted(cmds.listConnections(shape, type="shadingEngine")), sorted(snapshot)
        )
        self.assertFalse(cmds.objExists(fx))
        self.assertFalse(cmds.objExists(sg))
        for attr in (ShadowPreview.SHADER_ATTR, ShadowPreview.RESTORE_ATTR):
            self.assertFalse(cmds.attributeQuery(attr, node=self.plane, exists=True))
        self.assertEqual(ShadowRig.plane_record(self.plane), before)
        self.assertFalse(ShadowPreview.detach(self.plane), "nothing left to detach")

    def test_file_export_ships_a_planes_presence_with_its_record(self):
        """Bug: a preview opted in the ``shadows`` record alone, so File >
        Export of an old bake stated its fade there and kept the visibility
        keys that hide the plane, with nothing to say it is shown.
        Added: 2026-12-25"""
        self._simulate_attach()
        for record in (ptk.SceneRecords.SHADOWS, ptk.SceneRecords.VISIBILITY):
            self.assertIn(record.key, FbxUtils._session_producers)

    def test_the_export_stager_detaches_before_the_producer_republishes(self):
        """The ``"shadow_preview"`` stager and the SHADOWS producer the preview
        opts in: an export bracket stands every preview down BEFORE any
        producer runs, so the record is produced from the real materials,
        and puts it back once the write is done -- once, though the exporter
        stages twice (its publishing task, then the bracket)."""
        from mayatk.node_utils.data_nodes import DataNodes

        self._simulate_attach()
        self.assertIn(ptk.SceneRecords.SHADOWS.key, FbxUtils._session_producers)
        worn = self._worn()
        # stagers=(): the known stagers stand aside, the preview's never does.
        FbxUtils.stage(())
        with FbxUtils.export_prepared(
            FbxUtils.export_context(), only=[ptk.SceneRecords.SHADOWS], stagers=()
        ):
            self.assertFalse(ShadowPreview.is_attached(self.plane))
            self.assertNotEqual(self._worn(), worn)
            payload = json.loads(
                cmds.getAttr(f"{DataNodes.EXPORT}.{ptk.SceneRecords.SHADOWS.key}")
            )
        self.assertTrue(ShadowPreview.is_attached(self.plane))
        self.assertEqual(self._worn(), worn)
        self.assertEqual(ShadowPreview._held, [])
        (record,) = [p for p in payload["planes"] if p["name"] == "Box_shadow"]
        self.assertTrue(
            record["silhouette"]["texture"], "the silhouette must be in the record"
        )
        self.assertFalse(record["silhouette"]["draw"], "a horizon rig's fallback")

    def test_a_scene_with_no_preview_is_not_read_node_by_node(self):
        """An export and an opened scene ask for the previews by their nodes'
        names: a wildcard over attributes reads every node of the scene (0.3 s
        for 20,000, twice each time). Added: 2026-12-24"""
        asked, listed = [], cmds.ls

        def ls(*args, **options):
            asked.extend(args)
            return listed(*args, **options)

        with mock.patch.object(cmds, "ls", ls):
            ShadowPreview._after_open()
            ShadowPreview.hold_previews()
            ShadowPreview.release_previews()
        self.assertTrue(asked)
        self.assertNotIn(f"*.{ShadowPreview.SHADER_ATTR}", asked)

    def test_merging_another_scenes_records_puts_the_preview_back(self):
        """An imported reference's deliverables are produced again from the
        merged scene (``SceneStoreBase._settle_carriers``): a publish with no write
        after it, which stood the preview down and left it down until the
        next export. Added: 2026-12-24"""
        from mayatk.node_utils.data_nodes import DataNodes

        self._simulate_attach()
        foreign = cmds.createNode("transform", name="data_export1", skipSelect=True)
        key = ptk.SceneRecords.LIGHTMAPS.key
        cmds.addAttr(foreign, longName=key, dataType="string")
        cmds.setAttr(f"{foreign}.{key}", '{"version": 1}', type="string")
        worn = self._worn()
        DataNodes.merge_carriers({ptk.Scope.DELIVERABLE: foreign}, source="MOD")
        self.assertTrue(ShadowPreview.is_attached(self.plane))
        self.assertEqual(self._worn(), worn)
        self.assertEqual(ShadowPreview._held, [])

    def _reopen(self):
        """The scene saved with the preview standing and opened again, as a
        session that turned no preview on has it: nothing registered."""
        # A folder of its own: another run's start sweeps ``temp_tests``.
        if not self._saved:
            folder = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, folder, True)
            cmds.file(rename=os.path.join(folder, "reopened.ma"))
            self._saved = cmds.file(save=True, force=True, type="mayaAscii")
        path = self._saved
        cmds.file(new=True, force=True)
        for name in list(FbxUtils._session_stagers):
            FbxUtils.unregister_export_stager(name)
        for key in list(FbxUtils._session_producers):
            FbxUtils.disable_export_producer(key)
        cmds.file(path, open=True, force=True)

    def _assert_the_planes_own_material(self, path):
        if path.endswith(".fbx"):
            with open(path, "rb") as fh:
                data = fh.read()
        else:
            from pxr import Usd

            data = Usd.Stage.Open(path).Flatten().ExportToString().encode()
        self.assertIn(b"Box_shadow", data)
        self.assertFalse(ShadowPreview.INFIX.encode() in data, "the preview shipped")

    def test_a_reopened_scene_ships_the_planes_own_material(self):
        """Only turning a preview on registered its stager, so a scene saved with
        one on and opened in another session shipped the preview's shader on the
        plane, by every route. Added: 2026-12-24"""
        from mayatk.env_utils.handoff_export import MayaExportMixin
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        class Bridge(MayaExportMixin, ptk.HandoffBridge):
            carriers = ("fbx", "usd")

        def exported(output_format):
            exporter = SceneExporter(log_level="ERROR")
            self.assertTrue(
                exporter.perform_export(
                    export_dir=os.path.dirname(self.temp_path("reopened")),
                    objects=[self.cube, self.plane],
                    output_name=f"reopened_{output_format}",
                    tasks={"output_format": output_format},
                )
            )
            return exporter.export_path

        def sent(extension):
            path = self.temp_path(f"reopened_sent.{extension}")
            Bridge()._export_payload([self.cube, self.plane], path, {})
            return path

        self._simulate_attach()
        nodes, worn = self._preview_nodes(), self._worn()
        for route, write, value in (
            ("exporter fbx", exported, "fbx"),
            ("exporter usd", exported, "usd"),
            ("hand-off fbx", sent, "fbx"),
            ("hand-off usd", sent, "usda"),
        ):
            with self.subTest(route):
                self._reopen()
                self.assertTrue(ShadowPreview.is_attached(self.plane))
                self._assert_the_planes_own_material(write(value))
                self.assertEqual(self._worn(), worn)
                self.assertEqual(self._preview_nodes(), nodes)

    def test_file_export_of_a_reopened_scene_ships_the_planes_own_material(self):
        """The same of Maya's own File > Export, whose hook a session installs
        when something asks for it: a scene opened with a preview on does, once
        the UI handler has installed the preview. Added: 2026-12-24"""
        from mayatk.ui_utils.maya_ui_handler import MayaUiHandler

        self._simulate_attach()
        self.assertTrue(MayaUiHandler._install_shadow_preview())
        exports = self._exports()
        for name in ("all", "selected"):
            with self.subTest(name):
                self._reopen()
                exports[name]()
                path = {"all": "previewed_all.fbx", "selected": "previewed_some.fbx"}
                self._assert_the_planes_own_material(self.temp_path(path[name]))
                self.assertTrue(ShadowPreview.is_attached(self.plane))
        # and one that holds none asks for nothing
        cmds.file(new=True, force=True)
        FbxUtils.disable_export_producer(ptk.SceneRecords.SHADOWS)
        self._paths.append(self.temp_path("bare.ma"))
        cmds.file(rename=self.temp_path("bare.ma"))
        cmds.file(save=True, force=True, type="mayaAscii")
        cmds.file(self.temp_path("bare.ma"), open=True, force=True)
        self.assertNotIn(ptk.SceneRecords.SHADOWS.key, FbxUtils._session_producers)

    def test_a_preview_whose_plane_was_deleted_is_gone_once_the_scene_is_opened(self):
        """Maya's own Delete takes the plane and leaves its preview's 11 nodes.
        No export ships them, but every save kept them, for good. They stay
        while an undo of the delete needs them, and go as the scene is opened,
        which is no change to save. One something wears stays.
        Added: 2026-12-24"""
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        self._simulate_attach()
        nodes = self._preview_nodes()
        self._fresh_undo()
        cmds.delete(self.plane)
        self.assertEqual(self._preview_nodes(), nodes)
        cmds.undo()
        self.assertTrue(ShadowPreview.is_attached(self.plane))
        cmds.delete(self.plane)
        exporter = SceneExporter(log_level="ERROR")
        self.assertTrue(
            exporter.perform_export(
                export_dir=os.path.dirname(self.temp_path("orphans")),
                objects=[self.cube],
                output_name="orphans",
            )
        )
        with open(exporter.export_path, "rb") as fh:
            self.assertFalse(ShadowPreview.INFIX.encode() in fh.read())

        ShadowPreview.install()
        self._reopen()
        self.assertEqual(self._preview_nodes(), {})
        self.assertFalse(cmds.file(query=True, modified=True))

        rig = ShadowRig.create([self.cube], light_pos=(5, 10, 5), rig_type="horizon")
        self.plane, self._saved = rig.shadow_plane, None
        self._paths += [rig.texture_path, rig.horizon_path]
        _fx, sg, _ = self._simulate_attach()
        copy = cmds.duplicate(self.cube)[0]
        cmds.sets(copy, edit=True, forceElement=sg)
        cmds.delete(self.plane)
        self._reopen()
        self.assertTrue(cmds.sets(sg, query=True), "a copy lost its material")

    def test_a_referenced_plane_ships_its_own_material(self):
        """A file saved with its preview on, referenced twice: the assignment
        was looked up without the reference's namespace, so the plane kept the
        preview in every write, and its record named no silhouette. Two
        references share their uuids; each plane gets its own preview back.
        Added: 2026-12-24"""
        self._simulate_attach()
        own = sorted(ShadowPreview.restore_snapshot(self.plane))
        self._reopen()
        path = cmds.file(query=True, sceneName=True)
        cmds.file(new=True, force=True)
        for space in ("a", "b"):
            cmds.file(path, reference=True, namespace=space)
        planes = [f"{space}:{self.plane}" for space in ("a", "b")]
        self.assertEqual(ShadowPreview.attached_planes(), planes)

        def worn():
            shapes = [cmds.listRelatives(p, shapes=True, fullPath=True)[0] for p in planes]
            return [sorted(set(cmds.listConnections(s, type="shadingEngine"))) for s in shapes]

        before = worn()
        for plane in planes:
            self.assertTrue(ShadowRig._plane_texture_node(plane), plane)
        with self.assertNoLogs(ShadowPreview.logger, "WARNING"):
            with FbxUtils.export_prepared(FbxUtils.export_context()):
                self.assertEqual(worn(), [[f"{s}:{sg}" for sg in own] for s in ("a", "b")])
        self.assertEqual(worn(), before)
        self.assertEqual(ShadowPreview.attached_planes(), planes)

    def test_a_copy_of_a_previewed_plane_ships_its_own_material(self):
        """Duplicate takes the preview's shading group along and not the link
        that said so: every write shipped the preview's shader on the copy,
        and turning the preview off deleted the material the copy wore.
        Added: 2026-12-24"""
        self._simulate_attach()
        original, worn = self.plane, self._worn()
        own = sorted(ShadowPreview.restore_snapshot(original))
        self.plane = cmds.duplicate(original)[0]
        self.assertEqual(self._worn(), worn)
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            self.assertEqual(self._worn(), own)
        self.assertEqual(self._worn(), worn)
        self.assertFalse(ShadowPreview.is_attached(self.plane))
        ShadowPreview.detach(original)
        self.assertEqual(self._worn(), own)
        self.assertEqual(self._preview_nodes(), {})

    def test_one_previewed_plane_never_keeps_the_next_in_its_preview(self):
        """The stager's prepare stopped at the first plane it could not take out
        of its preview, and every plane after it shipped the preview's shader.
        Added: 2026-12-24"""
        second = self._second_plane()
        first, self.plane = self.plane, second
        self._simulate_attach()
        own = sorted(ShadowPreview.restore_snapshot(self.plane))
        worn = self._worn()
        real = MatUtils.apply_shading_assignments

        def refuses(plane, snapshot):
            if plane == first:
                raise RuntimeError("no")
            return real(plane, snapshot)

        self.plane = first
        self._simulate_attach()
        self.plane = second
        self.assertLess(first, self.plane, "the one that fails comes first")
        with mock.patch.object(MatUtils, "apply_shading_assignments", refuses):
            with FbxUtils.export_prepared(FbxUtils.export_context()):
                self.assertEqual(self._worn(), own)
        self.assertEqual(self._worn(), worn)

    def _second_plane(self):
        """Another horizon rig's plane beside the test's own."""
        other = cmds.polyCube(name="Other", width=2, height=2, depth=2)[0]
        second = ShadowRig.create(
            [other],
            light_pos=(5, 10, 5),
            texture_res=64,
            rig_type="horizon",
            horizon_size=32,
            horizon_spans=2,
            source_name="other_source",
        )
        self._paths += [second.texture_path, second.horizon_path]
        return second.shadow_plane

    def test_a_cancel_never_leaves_a_plane_out_of_its_preview(self):
        """Ctrl+C while the previews were taken off, or put back, left the
        plane at hand and those after it out of theirs: each was noted once it
        was out, and the note of all went before the first was back.
        Added: 2026-12-24"""
        planes = [self.plane, self._second_plane()]
        for self.plane in reversed(planes):
            self._simulate_attach()
        self.assertEqual(ShadowPreview.attached_planes(), planes)

        def look():
            return {p: (ShadowPreview.shader_node(p), self._worn(p)) for p in planes}

        before = look()
        self.assertTrue(all(fx for fx, _worn in before.values()), before)

        def stopping(real, nth, when):
            calls = []

            def run(*args, **kwargs):
                if ShadowPreview.SHADER_ATTR in str(args) or when == "show":
                    calls.append(args)
                    if len(calls) == nth:
                        raise KeyboardInterrupt
                return real(*args, **kwargs)

            return run

        cases = {
            "taken off": (cmds, "disconnectAttr", "attr"),
            "put back": (cmds, "connectAttr", "attr"),
            "shown again": (ShadowPreview, "_show_map", "show"),
        }
        for name, (owner, attr, when) in cases.items():
            for nth in (1, 2):
                stop = stopping(getattr(owner, attr), nth, when)
                with self.subTest(cancel=name, plane=nth):
                    with mock.patch.object(owner, attr, stop):
                        with self.assertRaises(KeyboardInterrupt):
                            with FbxUtils.export_prepared(FbxUtils.export_context()):
                                pass
                    self.assertEqual(look(), before)
                    self.assertEqual(ShadowPreview._held, [])

    def test_an_export_puts_the_same_preview_back(self):
        """An export deleted the preview's nodes and built them again after
        the write: recorded for undo where the export was a hand-off (29
        steps of nothing the user did), onto nodes the queue no longer had
        where it was not. It takes the plane out of the preview's shading
        group and puts it back. Added: 2026-12-24"""
        self._simulate_attach()
        before, worn, real = (
            self._preview_nodes(),
            self._worn(),
            sorted(ShadowPreview.restore_snapshot(self.plane)),
        )
        for name, export in self._exports().items():
            during = []
            FbxUtils.register_export_stager(
                "probe", prepare=lambda: during.append(self._worn())
            )
            self.addCleanup(FbxUtils.unregister_export_stager, "probe")
            self._fresh_undo()
            with CoreUtils.undo_chunk("the edit"):
                cmds.setAttr(f"{self.cube}.scaleX", 2)
            with self.subTest(name):
                export()
                self.assertEqual(during[-1], real, "the write saw the preview")
                self.assertEqual(self._preview_nodes(), before)
                self.assertEqual(self._worn(), worn)
                self.assertTrue(ShadowPreview.is_attached(self.plane))
                self.assertEqual(cmds.undoInfo(query=True, undoName=True), "the edit")

    def test_undoing_back_past_an_export_never_meets_a_node_it_made(self):
        """The review of 2026-12-24: the preview turned on, one edit, an
        export, Ctrl+Z twice crashed Maya (``TsetCmd::undoIt``): undo
        replayed the preview's first shading group onto the plane, and the
        export had deleted it. Added: 2026-12-24"""
        real = self._worn()
        for name, export in self._exports().items():
            self._fresh_undo()
            with CoreUtils.undo_chunk("preview on"):
                self._simulate_attach()
            up = self._preview_nodes()
            cmds.setAttr(f"{self.cube}.scaleY", 2)
            export()
            with self.subTest(name):
                cmds.undo()  # the edit
                self.assertEqual(cmds.getAttr(f"{self.cube}.scaleY"), 1.0)
                cmds.undo()  # the preview
                self.assertEqual(self._worn(), real)
                self.assertEqual(self._preview_nodes(), {})
                self.assertFalse(ShadowPreview.is_attached(self.plane))
                cmds.redo()
                self.assertEqual(self._preview_nodes(), up)
                self.assertTrue(ShadowPreview.is_attached(self.plane))
            ShadowPreview.detach(self.plane)

    def test_an_export_that_bakes_the_map_again_refreshes_the_preview(self):
        """A write bakes a stale map before it ships it: the preview that
        comes back samples the new one. Added: 2026-12-24"""
        fx, _sg, _snapshot = self._simulate_attach()
        promoted = ShadowPreview.texture_path(self.rig.horizon_path)
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            cmds.setAttr(f"{self.cube}.scaleX", 3)
            ShadowRig.refresh_silhouette([self.plane])
            self.assertFalse(ShadowPreview.is_attached(self.plane))
            os.utime(promoted, (1, 1))
        horizon = ShadowRig.plane_record(self.plane)["horizon"]
        for name, value in ShadowPreview._layout_constants(horizon).items():
            self.assertAlmostEqual(cmds.getAttr(f"{fx}.{name}"), value, 5, name)
        self.assertGreater(os.path.getmtime(promoted), 1, "the old map's promotion")

    def test_the_map_stays_raw_through_an_export(self):
        """The map is data: Maya's color rules made it sRGB as the preview that
        came back set its path again, so the shadow drawn after an export was
        another one. Added: 2026-12-24"""
        fx, _sg, _snapshot = self._simulate_attach()
        (node,) = cmds.listConnections(f"{fx}.gHorizonTex", type="file")
        self.assertEqual(cmds.getAttr(f"{node}.colorSpace"), "Raw")
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            pass
        self.assertTrue(ShadowPreview.is_attached(self.plane))
        self.assertEqual(cmds.getAttr(f"{node}.colorSpace"), "Raw")

    def test_nothing_of_a_preview_is_in_a_written_file(self):
        """Neither its nodes nor what the plane's preview remembers, for a
        scene saved when the plane itself remembered it included.
        Added: 2026-12-24"""
        fx, _sg, snapshot = self._simulate_attach()
        ShadowPreview._ensure_string_attr(  # as a scene saved before had it
            self.plane, ShadowPreview.RESTORE_ATTR, json.dumps(snapshot)
        )
        cmds.deleteAttr(f"{fx}.{ShadowPreview.RESTORE_ATTR}")
        self.assertEqual(ShadowPreview.restore_snapshot(self.plane), snapshot)
        self._exports()["all"]()
        with open(self.temp_path("previewed_all.fbx"), "rb") as fh:
            data = fh.read()
        self.assertIn(b"Box_shadow", data)
        for word in (
            ShadowPreview.INFIX,
            ShadowPreview.RESTORE_ATTR,
            ShadowPreview.SHADER_ATTR,
        ):
            self.assertNotIn(word.encode(), data)
        self.assertEqual(ShadowPreview.restore_snapshot(self.plane), snapshot)

    def test_a_material_assigned_over_a_preview_is_kept(self):
        """A material given to a previewed plane is the plane's own from then
        on: neither an export nor turning the preview off puts the one before
        it back. Added: 2026-12-24"""
        self._simulate_attach()
        shader = cmds.shadingNode("lambert", asShader=True)
        own = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{shader}.outColor", f"{own}.surfaceShader")
        cmds.sets(self.plane, edit=True, forceElement=own)
        self.assertEqual(ShadowRig._plane_shading_groups(self.plane), [own])
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            self.assertEqual(self._worn(), [own])
        self.assertEqual(self._worn(), [own])
        ShadowPreview.detach(self.plane)
        self.assertEqual(self._worn(), [own])
        self.assertEqual(self._preview_nodes(), {})

    def test_an_export_checks_a_previewed_planes_own_material(self):
        """The Scene Exporter stood the preview down in its publishing task,
        after the material checks and tasks, which read the preview's shader
        in the plane's place: a plane whose own map is missing passed Check
        Valid Paths. Both formats. Added: 2026-12-24"""
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        self._simulate_attach()
        node = ShadowRig._plane_texture_node(self.plane)
        cmds.setAttr(f"{node}.fileTextureName", "no_such_map.png", type="string")
        for output_format in ("fbx", "usd"):
            exporter = SceneExporter(log_level="ERROR")
            with self.subTest(output_format=output_format):
                self.assertFalse(
                    exporter.perform_export(
                        export_dir=os.path.dirname(self.temp_path("previewed")),
                        objects=[self.cube, self.plane],
                        output_name="previewed",
                        tasks={"output_format": output_format, "check_valid_paths": True},
                    ),
                    "the plane's own missing map was not seen",
                )
                # a stopped run puts the preview back
                self.assertTrue(ShadowPreview.is_attached(self.plane))
            self.assertEqual(ShadowPreview._held, [])

    def test_a_visible_only_send_takes_a_previewed_plane(self):
        """A preview here swaps the plane's shading group and hides nothing, so
        a bridge's Visible Only scope, read before the write stands it down,
        holds the plane (Blender's preview hides its plane). Added: 2026-12-24"""
        from mayatk.env_utils.handoff_export import MayaExportMixin

        self._simulate_attach()
        plane = cmds.ls(self.plane, long=True)[0]
        self.assertIn(plane, MayaExportMixin._visible_objects())

    def test_deleting_a_previewed_rig_leaves_no_preview_node_behind(self):
        """The preview's nodes are not in the rig's manifest (display state,
        never rig content), so a delete that did not stand the preview down
        first left its shader, shading group and drivers orphaned."""
        self._simulate_attach()
        ShadowRig.delete_rigs([self.plane])
        self.assertFalse(cmds.objExists(self.plane))
        self.assertEqual(cmds.ls(f"*{ShadowPreview.INFIX}*"), [])
        self.assertEqual(ShadowPreview.attached_planes(), [])

    def test_a_recalculate_rebinds_a_standing_preview_or_only_warns(self):
        """Recalculate re-bakes the map; a standing preview is re-attached so
        it samples the new file. Headless the re-attach is refused (no
        viewport) and that is a WARNING: the recalculate itself succeeds."""
        self._simulate_attach()
        refreshed = ShadowRig.refresh_silhouette([self.plane])
        self.assertEqual(refreshed, [self.plane])
        self.assertTrue(os.path.exists(self.rig.horizon_path))
        # nothing could rebind it here, and nothing tore the stand-in down
        self.assertTrue(ShadowPreview.is_attached(self.plane))

    def test_a_rebuild_carries_the_preview_state_and_only_warns_headless(self):
        """Rebuild deletes and re-creates the plane: the preview follows the
        rig (re-attached on the new plane where a viewport exists, refused
        with a warning here) and never blocks the rebuild."""
        self._simulate_attach()
        rebuilt = ShadowRig.rebuild(self.plane)
        self.assertIsNotNone(rebuilt)
        self._paths.extend([rebuilt.texture_path, rebuilt.horizon_path])
        self.assertEqual(rebuilt.rig_type, "horizon")
        self.assertEqual(cmds.ls(f"*{ShadowPreview.INFIX}*"), [])
        self.assertEqual(ShadowPreview.attached_planes(), [])

    def test_toggle_reports_per_plane_and_never_stops_at_a_failure(self):
        done, failed = ShadowPreview.toggle([self.plane, "no_such_plane"], on=False)
        self.assertEqual(done, [self.plane])
        self.assertEqual(len(failed), 1)
        self.assertIn("no_such_plane", failed[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
