# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils.fbx_utils module.

Covers FbxUtils — plugin loading, preset application, option setting,
and the ``export`` driver.
"""

import json
import os
import re
import logging
import shutil
import struct
import unittest
import tempfile
from unittest.mock import patch

import maya.api.OpenMaya as om
import maya.cmds as cmds
import maya.mel as mel
import numpy as np

import pythontk as ptk
from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.env_utils.fbx_utils import FbxUtils

from base_test import MayaTkTestCase, QuickTestCase


class TestFbxUtilsPlugin(MayaTkTestCase):
    """load_plugin should be idempotent."""

    def test_load_plugin_idempotent(self):
        # First call may or may not have loaded already
        FbxUtils.load_plugin()
        self.assertTrue(cmds.pluginInfo("fbxmaya", query=True, loaded=True))

        # Second call should not raise
        FbxUtils.load_plugin()
        self.assertTrue(cmds.pluginInfo("fbxmaya", query=True, loaded=True))


class TestFbxUtilsLoadPreset(MayaTkTestCase):
    """load_preset validates path existence."""

    def test_missing_preset_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            FbxUtils.load_preset(r"C:/__nonexistent__/no.fbxexportpreset")


class TestKnownProducers(MayaTkTestCase):
    """Every ``FbxUtils.PRODUCERS`` / ``STAGERS`` entry must resolve to a real
    callable.

    The tables name module/class/method as strings resolved lazily, and
    ``FbxUtils.producers`` skips an unresolvable entry with only a debug log
    -- so a rename anywhere in those modules would silently stop that
    record shipping. This pins each entry to the code.
    """

    def test_all_entries_resolve(self):
        """Every METHOD column, not only the first: a stager's ``finish`` is
        the column a misspelling would silently drop."""
        import importlib

        entries = {spec.key: row for spec, row in FbxUtils.PRODUCERS.items()}
        # Its fifth column is the record its result rides.
        entries.update((name, row[:4]) for name, row in FbxUtils.STAGERS.items())
        for name, (module_path, class_name, *methods) in entries.items():
            cls = getattr(importlib.import_module(module_path), class_name)
            # An empty column is declared, not misspelt: a one-way stager.
            for method_name in filter(None, methods):
                with self.subTest(entry=name, method=method_name):
                    self.assertTrue(
                        callable(getattr(cls, method_name, None)),
                        f"{name}: {module_path}.{class_name}.{method_name} "
                        "is not callable",
                    )

    def test_every_stager_puts_the_scene_back(self):
        """An export leaves the scene as it was: the one row with nothing to put
        back moves old data to its new home, once. Added: 2026-12-24"""
        for name, (prepare, finish) in FbxUtils.stagers().items():
            with self.subTest(stager=name):
                self.assertTrue(callable(prepare))
                self.assertEqual(finish is None, name == "lightmap_folder_hints")

    def test_a_misspelt_method_warns_rather_than_vanishing(self):
        """``stagers()`` used to resolve a misspelt ``finish`` to None with no
        word, so the stager staged and never finished.
        Added: 2026-09-18
        """
        from unittest import mock

        row = ("mayatk.rig_utils.shadow_rig.shadow_preview", "ShadowPreview")
        with mock.patch.dict(
            FbxUtils.STAGERS,
            {"probe": (*row, "hold_previews", "finsh_export")},
            clear=True,
        ):
            with self.assertLogs("mayatk.env_utils.fbx_utils", "WARNING") as logs:
                prepare, finish = FbxUtils.stagers(["probe"])["probe"]
        self.assertTrue(callable(prepare))
        self.assertIsNone(finish)
        self.assertIn("finsh_export", "\n".join(logs.output))

    def test_a_one_way_stager_declares_its_empty_finish_quietly(self):
        """A ``None`` finish is DECLARED, not misspelt, so it resolves to None
        without the misspelling warning, and its prepare still resolves.
        Added: 2026-09-23
        """
        from unittest import mock

        row = ("mayatk.light_utils.lightmap_baker.lightmap_records", "LightmapRecords")
        with mock.patch.dict(
            FbxUtils.STAGERS,
            {"probe": (*row, "migrate_folder_hints", None)},
            clear=True,
        ):
            with self.assertNoLogs("mayatk.env_utils.fbx_utils", "WARNING"):
                prepare, finish = FbxUtils.stagers(["probe"])["probe"]
        self.assertTrue(callable(prepare))
        self.assertIsNone(finish)


class TestRecordUnits(MayaTkTestCase):
    """Every record with a length states it in glTF's frame -- meters, no
    ``unit_scale`` (lightmaps v4, shadows v4, articulation v2) -- whatever unit
    the scene's tools ran in and whatever the export works in (the Scene
    Exporter's Units row switches the working unit before the producers run).

    A value read in one unit and labeled with another shipped a meter
    export's lights 100x too far (2026-10-17). Each measured producer's
    fixture builds one physical scene, runs its tool under (cm, deg) and under
    (m, rad), and produces the record under both: the four records are the
    same. Its fixtures also build the scene every producer's record is
    checked against its declaration on.
    Added: 2026-10-17
    """

    #: The producers whose records carry no length or angle, and what they
    #: carry instead. A new producer belongs here or in :meth:`_fixtures`.
    UNITLESS = {
        ptk.SceneRecords.SHOTS.key: "clip names, descriptions and metadata",
        ptk.SceneRecords.VISIBILITY.key: "frames with their fps, and colours",
        ptk.SceneRecords.AUDIO.key: "seconds and file names",
        ptk.SceneRecords.MATERIALS.key: "factors and file names",
        ptk.SceneRecords.LODS.key: "node names and screen-height fractions",
    }
    UNITS = (("cm", "deg"), ("m", "rad"))

    def setUp(self):
        super().setUp()
        self.addCleanup(cmds.currentUnit, linear="cm", angle="deg")
        self.tmp = ptk.TempArtifacts("record_units", policy="session").dir_path()

    def _fixtures(self):
        return {
            ptk.SceneRecords.LIGHTMAPS.key: self._lightmaps,
            ptk.SceneRecords.SHADOWS.key: self._shadows,
            ptk.SceneRecords.ARTICULATION.key: self._articulation,
        }

    def test_every_producer_is_measured_or_declared_unitless(self):
        produced = {spec.key for spec in FbxUtils.PRODUCERS}
        self.assertEqual(produced, set(self.UNITLESS) | set(self._fixtures()))

    def test_the_lightmap_record_states_meters_whatever_the_units(self):
        self._assert_invariant(ptk.SceneRecords.LIGHTMAPS.key)

    def test_the_shadow_record_states_meters_whatever_the_units(self):
        self._assert_invariant(ptk.SceneRecords.SHADOWS.key)

    def test_the_articulation_record_states_meters_whatever_the_units(self):
        self._assert_invariant(ptk.SceneRecords.ARTICULATION.key)

    def test_every_record_a_producer_makes_is_one_its_declaration_reads(self):
        """The shared reader gate (``MeshConvert.glb_record``) refuses
        what a record's declared shape refuses, so a producer drifting from
        its shape ships a record nothing applies -- which a test pinning a copy
        of the producer's own dict never sees. Every producer runs, through
        the pipeline's own publish, on one small scene that gives each
        something to say -- these fixtures' scene plus a shot, a fade, an
        emissive group and an audio cue -- and each record, the handoff the
        commit stamps too, is checked against its declaration
        (``ptk.SceneRecords.problems``) -- and none writes a field its
        shape does not declare (pruned as it is made, with a warning) or
        calls a retired API. Mirror of blendertk's.
        Added: 2026-10-20
        """
        import logging
        import warnings

        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.audio_utils._audio_utils import AudioUtils
        from mayatk.mat_utils.emissive_groups import EmissiveGroups
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects
        from mayatk.node_utils.data_nodes import DataNodes

        cmds.file(new=True, force=True)
        cmds.currentUnit(linear="cm", angle="deg")
        for fixture in self._fixtures().values():
            fixture(self.UNITS[0])
        # A horizon plane too: its block is the one a shadow record's shape
        # trims most.
        from mayatk.rig_utils.shadow_rig import ShadowRig

        crate = cmds.polyCube(name="EvCrate", width=40, height=60, depth=30)[0]
        cmds.move(400, 30, 0, crate)
        horizon = ShadowRig.create(
            [crate],
            light_pos=self._here((4.6, 2.0, 0.4)),
            texture_res=64,
            rig_type="horizon",
            horizon_size=32,
            horizon_spans=2,
        )
        for path in (horizon.texture_path, horizon.horizon_path):
            if path:
                self.addCleanup(lambda p=path: os.path.exists(p) and os.remove(p))
        cmds.playbackOptions(min=1, max=40)
        from mayatk.edit_utils.lods import LodUtils

        rock = cmds.polySphere(name="EvRock", sx=32, sy=32)[0]
        cmds.move(0, 50, -600, rock)
        LodUtils.generate([rock])
        cube = cmds.polyCube(name="EvCube")[0]
        cmds.move(0, 50, 600, cube)
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("Intro", 1, 20, objects=[cube])
        RenderEffects.create(objects=[cube], mode="attribute")
        cmds.setKeyframe(cube, attribute="opacity", time=8, value=0.0)
        cmds.setKeyframe(cube, attribute="opacity", time=15, value=1.0)
        from mayatk.mat_utils._mat_utils import MatUtils

        glow = cmds.shadingNode("standardSurface", asShader=True, name="EvGlow")
        cmds.setAttr(f"{glow}.emission", 1.0)
        MatUtils.assign_mat([cube], glow)
        EmissiveGroups.add_group("glow", [f"{cube}.f[0]"])
        EmissiveGroups.key_weight("glow", 0.0, frame=1)
        EmissiveGroups.key_weight("glow", 1.0, frame=10)
        AudioUtils.write_key("tone", frame=5, value=1)
        AudioUtils.write_key("tone", frame=9, value=0)

        class _Pruned(logging.Handler):
            """The shape-pruning warnings a publish logs."""

            def __init__(self):
                super().__init__(logging.WARNING)
                self.messages = []

            def emit(self, record):
                message = record.getMessage()
                if "left out what its shape does not declare" in message:
                    self.messages.append(message)

        pruned = _Pruned()
        log = logging.getLogger(ptk.SceneRecords.__module__)
        log.addHandler(pruned)
        self.addCleanup(log.removeHandler, pruned)
        with warnings.catch_warnings(record=True) as warned:
            warnings.simplefilter("always")
            snapshot = FbxUtils.publish()
        log.removeHandler(pruned)
        retired = sorted(
            {
                str(w.message)
                for w in warned
                if issubclass(w.category, DeprecationWarning)
                and "will be removed in" in str(w.message)
            }
        )
        self.assertEqual(
            pruned.messages, [], "a producer wrote what its shape does not declare"
        )
        self.assertEqual(retired, [], "a producer called a retired API")
        made = {key for key, record in snapshot.produced.items() if record is not None}
        self.assertLessEqual(
            {spec.key for spec in FbxUtils.PRODUCERS},
            made,
            "a producer made no record on a scene giving it something to say",
        )
        self.assertEqual(snapshot.failed, set(), "a producer raised")
        problems = {
            key: ptk.SceneRecords.problems(record.spec, record.payload)
            for key, record in snapshot.produced.items()
            if record is not None
        }
        problems[ptk.SceneRecords.HANDOFF.key] = ptk.SceneRecords.problems(
            ptk.SceneRecords.HANDOFF, ptk.SceneRecords.HANDOFF.load(DataNodes)
        )
        self.assertEqual({key: found for key, found in problems.items() if found}, {})

    # ------------------------------------------------------------- harness
    def _assert_invariant(self, key):
        import json

        payloads = {}
        for authored in self.UNITS:
            cmds.file(new=True, force=True)
            cmds.currentUnit(linear="cm", angle="deg")
            self._fixtures()[key](authored)
            for produced in self.UNITS:
                cmds.currentUnit(linear=produced[0], angle=produced[1])
                (producer,) = FbxUtils.producers([key]).values()
                record = producer(FbxUtils.export_context())
                self.assertIsNotNone(record, f"{key}: the fixture made no record")
                payload = json.loads(record.text)
                self._assert_no_unit_scale(payload, f"{key} {authored + produced}")
                payloads[authored + produced] = payload
        reference = payloads[("cm", "deg", "cm", "deg")]
        for units, payload in payloads.items():
            self._assert_same(reference, payload, f"{key} {units}")
        return reference

    def _assert_no_unit_scale(self, payload, where):
        """*payload* states no ``unit_scale``: its lengths are meters."""
        if isinstance(payload, dict):
            self.assertNotIn("unit_scale", payload, where)
            for k, v in payload.items():
                self._assert_no_unit_scale(v, f"{where}.{k}")
        elif isinstance(payload, list):
            for i, v in enumerate(payload):
                self._assert_no_unit_scale(v, f"{where}[{i}]")

    def _assert_same(self, want, got, where):
        if isinstance(want, dict):
            self.assertIsInstance(got, dict, where)
            self.assertEqual(sorted(want), sorted(got), where)
            for k in want:
                self._assert_same(want[k], got[k], f"{where}.{k}")
        elif isinstance(want, list):
            self.assertIsInstance(got, list, where)
            self.assertEqual(len(want), len(got), where)
            for i, (a, b) in enumerate(zip(want, got)):
                self._assert_same(a, b, f"{where}[{i}]")
        elif isinstance(want, float) or isinstance(got, float):
            self.assertLessEqual(
                abs(float(want) - float(got)),
                2e-6 + 1e-6 * abs(float(want)),
                f"{where}: {want} vs {got}",
            )
        else:
            self.assertEqual(want, got, where)

    @staticmethod
    def _here(metres):
        """A position given in metres, in the working unit cmds takes."""
        from mayatk.core_utils.units import Units

        return Units.convert(list(metres), "m", "working")

    @staticmethod
    def _deg(degrees):
        from mayatk.core_utils.units import Units

        return Units.angle(degrees, "deg", "working")

    def _set_units(self, units):
        cmds.currentUnit(linear=units[0], angle=units[1])

    # ------------------------------------------------------------ fixtures
    def _lightmaps(self, units):
        """A marked bench and a recorded probe (a v4 record states no light:
        the highlight pass is handed the export's lights)."""
        import os

        from mayatk.light_utils.lightmap_baker.lightmap_records import (
            LightmapRecords,
        )

        bench = cmds.polyCube(name="Bench", width=200, height=90, depth=80)[0]
        self._set_units(units)
        lightmap = os.path.join(self.tmp, "Bench_Lightmap.exr")
        open(lightmap, "wb").close()
        # The set its marker names, at UV index 1: one an object lacks is
        # refused, never published on faith (lightmaps v3, 2026-11-07).
        cmds.polyUVSet(bench, copy=True, uvSet="map1", newUVSet="lightmap")
        LightmapRecords.commit({bench: lightmap})
        probe = os.path.join(self.tmp, "Bench_Probe.exr")
        open(probe, "wb").close()
        LightmapRecords.commit_probe(
            probe,
            self._here((0.0, 1.2, 0.5)),
            [self._here((-2.0, 0.0, -1.0)), self._here((2.0, 2.5, 1.5))],
        )

    def _shadows(self, units):
        """A shadow rig on a box, lit from above and to the side. The last
        build's maps go first: its scene is gone, and to this one they are
        another scene's, which a rig never writes over
        (``ShadowRig._free_path``) -- a ``_1`` name, a record unlike the last."""
        from mayatk.rig_utils.shadow_rig import ShadowRig

        for path in getattr(self, "_shadow_maps", ()):
            if os.path.exists(path):
                os.remove(path)
        box = cmds.polyCube(name="Box", width=40, height=60, depth=30)[0]
        cmds.move(0, 30, 0, box)
        self._set_units(units)
        rig = ShadowRig.create(
            [box], light_pos=self._here((0.6, 2.0, 0.4)), texture_res=64
        )
        self._shadow_maps = [p for p in (rig.texture_path, rig.horizon_path) if p]
        for path in self._shadow_maps:
            self.addCleanup(lambda p=path: os.path.exists(p) and os.remove(p))

    def _articulation(self, units):
        """The test arm, rigged: a turn and a slide limit typed in (the plan's
        degrees and centimeters, as the panel passes them), then each taken
        from a pose the user made in the scene's own units."""
        from test_articulated_rig import build_arm
        from mayatk.core_utils.units import Units
        from mayatk.rig_utils.articulated_rig._articulated_rig import ArticulatedRig

        arm = build_arm()
        self._set_units(units)
        plan = ArticulatedRig.analyze(arm)
        rig = ArticulatedRig.create(plan["links"], plan["joints"])
        posed = set()
        for joint, entry in zip(rig.spec["joints"], rig.record()["joints"]):
            channels = [c["channel"] for c in entry["channels"]]
            turn = next((c for c in channels if c.startswith("r")), None)
            slide = next((c for c in channels if c.startswith("t")), None)
            ctrl = rig.control(joint["id"])
            if turn and "turn" not in posed:
                rig.set_limits(joint["id"], turn, -30.0, 45.0)
                cmds.setAttr(f"{ctrl}.{turn}", self._deg(20.0))
                rig.set_limit_from_pose(joint["id"], turn, "max")
                posed.add("turn")
            if slide and "slide" not in posed:
                rig.set_limits(joint["id"], slide, -1.0, 2.0)
                cmds.setAttr(f"{ctrl}.{slide}", Units.convert(0.015, "m", "working"))
                rig.set_limit_from_pose(joint["id"], slide, "max")
                posed.add("slide")
        self.assertEqual(posed, {"turn", "slide"}, "the fixture posed no limit")


class TestFbxUtilsExport(MayaTkTestCase):
    """End-to-end export path."""

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="fbx_test_")

    def tearDown(self):
        # Best-effort cleanup
        for f in os.listdir(self.tempdir):
            try:
                os.remove(os.path.join(self.tempdir, f))
            except Exception:
                pass
        try:
            os.rmdir(self.tempdir)
        except Exception:
            pass
        super().tearDown()

    def test_export_selection_with_no_selection_raises(self):
        cmds.select(clear=True)
        with self.assertRaises(RuntimeError):
            FbxUtils.export(
                os.path.join(self.tempdir, "noselection.fbx"),
                selection_only=True,
            )

    def test_export_appends_fbx_extension(self):
        cube = cmds.polyCube(name="fbx_export_cube")[0]
        cmds.select(cube)
        out = os.path.join(self.tempdir, "noext")
        result = FbxUtils.export(out, objects=[cube], selection_only=True)
        self.assertTrue(result.lower().endswith(".fbx"))
        self.assertTrue(os.path.isfile(result))

    def test_export_creates_intermediate_directories(self):
        cube = cmds.polyCube(name="fbx_dir_cube")[0]
        cmds.select(cube)
        nested = os.path.join(self.tempdir, "a", "b", "c", "out.fbx")
        result = FbxUtils.export(nested, objects=[cube], selection_only=True)
        self.assertTrue(os.path.isfile(result))

    def test_export_ships_no_null_normal_for_a_zero_area_face(self):
        """Regression: an extrude never moved leaves hard-edged zero-area
        faces, Maya writes their corners' normals (and tangents) as (0, 0, 0),
        and Substance Painter's FBX reader then drops the mesh's whole normal
        layer -- every hard edge lost (reported; USD kept them).
        Fixed: 2026-10-31."""
        cube = cmds.polyCube(name="sliver_cube")[0]
        cmds.polyExtrudeFacet(f"{cube}.f[1]", localTranslateZ=0)
        cmds.polySoftEdge(cube, angle=0)
        out = FbxUtils.export(
            os.path.join(self.tempdir, "sliver.fbx"),
            objects=[cube],
            selection_only=True,
            options={"FBXExportTangents": True, "FBXExportSmoothingGroups": True},
        )

        nulls = {}

        def walk(nodes):
            for node in nodes:
                if node["name"] in ("Normals", "Binormals", "Tangents"):
                    values = list(node["props"][0])
                    nulls[node["name"]] = nulls.get(node["name"], 0) + sum(
                        1
                        for k in range(0, len(values) - 2, 3)
                        if not any(values[k : k + 3])
                    )
                walk(node["children"])

        walk(ptk.FbxFile.load(out, decode_arrays=True).roots)
        self.assertTrue(nulls, "the FBX carried no normal layer to check")
        self.assertEqual(set(nulls.values()), {0}, f"null vectors shipped: {nulls}")

    def test_the_substance_bridge_ships_the_base_cage_of_a_smooth_preview_mesh(self):
        """Regression: the bridge wrote ``FBXExportSmoothMesh False``, which
        exports the SUBDIVIDED mesh of an object with Smooth Mesh Preview on (a
        cube shipped 98 vertices), while its USD carrier and the Scene Exporter
        ship the base cage. Fixed: 2026-10-31."""
        from mayatk.mat_utils.substance_bridge._substance_bridge import (
            _DEFAULT_FBX_OPTIONS,
        )

        cube = cmds.polyCube(name="cage_cube")[0]
        cmds.setAttr(f"{cube}Shape.displaySmoothMesh", 2)
        out = FbxUtils.export(
            os.path.join(self.tempdir, "cage.fbx"),
            objects=[cube],
            selection_only=True,
            options=dict(_DEFAULT_FBX_OPTIONS),
        )

        def vertices(nodes):
            for node in nodes:
                if node["name"] == "Vertices":
                    return len(node["props"][0]) // 3
                found = vertices(node["children"])
                if found is not None:
                    return found
            return None

        self.assertEqual(vertices(ptk.FbxFile.load(out, decode_arrays=True).roots), 8)

    def test_export_all_does_not_require_selection(self):
        cmds.polyCube(name="fbx_all_cube")
        cmds.select(clear=True)

        out = os.path.join(self.tempdir, "all.fbx")
        # Should not raise even though selection is empty
        result = FbxUtils.export(out, selection_only=False)
        self.assertTrue(os.path.isfile(result))

    def test_export_embeds_relative_texture_despite_foreign_cwd(self):
        """Embed media + project-relative texture + foreign CWD must embed.

        FbxUtils.export is the bridges' shared write path (handoff_export
        defaults FBXExportEmbeddedTextures=True); the fbxmaya plugin locates
        embed sources against the process CWD, never the workspace — the
        export must write from the workspace root (embed_media_write_cwd)
        or every relative texture silently drops from the FBX.
        Added: 2026-08-04
        """
        import shutil
        import maya.api.OpenMaya as om

        proj = os.path.join(self.tempdir, "proj")
        si = os.path.join(proj, "sourceimages")
        os.makedirs(si, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(proj, ignore_errors=True))
        payload = os.urandom(1024 * 1024)  # incompressible — size is the tell
        with open(os.path.join(si, "emb.png"), "wb") as f:
            f.write(payload)

        original_ws = cmds.workspace(q=True, rd=True)
        self.addCleanup(lambda: cmds.workspace(original_ws, openWorkspace=True))
        cmds.workspace(proj, openWorkspace=True)

        cube = cmds.polyCube(name="embed_cwd_cube")[0]
        shader = cmds.shadingNode("lambert", asShader=True)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{shader}SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        file_node = cmds.shadingNode("file", asTexture=True)
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.color")
        # Verbatim relative path — cmds.setAttr auto-expands a resolvable one.
        sel = om.MSelectionList()
        sel.add(file_node)
        om.MFnDependencyNode(sel.getDependNode(0)).findPlug(
            "fileTextureName", False
        ).setString("sourceimages/emb.png")

        out = os.path.join(self.tempdir, "embed_cwd.fbx")
        original_cwd = os.getcwd()
        elsewhere = os.path.join(self.tempdir, "elsewhere")
        os.makedirs(elsewhere, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(elsewhere, ignore_errors=True))
        os.chdir(elsewhere)  # foreign CWD — the failure state
        try:
            FbxUtils.export(
                out,
                objects=[cube],
                options={"FBXExportEmbeddedTextures": True},
                selection_only=True,
            )
            self.assertEqual(os.getcwd(), elsewhere, "export must restore the CWD")
        finally:
            os.chdir(original_cwd)

        self.assertGreater(
            os.path.getsize(out),
            len(payload),
            "embedded texture payload missing — the plugin could not locate "
            "the project-relative path",
        )


class TestASelectionWriteStatesWhatItCarries(MayaTkTestCase):
    """``file -exportSelected``'s content flags (construction history,
    channels, constraints, expressions, shaders) persist from the session's
    last such call. Measured on Maya 2025: after one write with
    ``constructionHistory=False`` every later FBX selection write shipped no
    skin (no deformer, no bind pose) until a call turned it back on. A tool's
    earlier export (a kit's ``.ma`` written without history) sent a Tube Rig
    hose to Blender without its skin, and its whole rig failed there.
    Fixed: 2026-12-14."""

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.folder = tempfile.mkdtemp(prefix="fbx_selection_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(self._restore_session)

    def _restore_session(self):
        """Maya's own defaults put back for the tests after this one: the
        flags this case turns off would outlive it."""
        cube = cmds.polyCube(name="restore_cube")[0]
        cmds.select(cube, replace=True)
        cmds.file(
            os.path.join(self.folder, "restore.ma"),
            force=True,
            type="mayaAscii",
            exportSelected=True,
            constructionHistory=True,
            channels=True,
            constraints=True,
            expressions=True,
            shader=True,
        )
        cmds.delete(cube)

    def _strip_session(self):
        """An earlier selection write that leaves every content flag off."""
        cube = cmds.polyCube(name="stripped_cube")[0]
        cmds.select(cube, replace=True)
        cmds.file(
            os.path.join(self.folder, "stripped.ma"),
            force=True,
            type="mayaAscii",
            exportSelected=True,
            constructionHistory=False,
            channels=False,
            constraints=False,
            expressions=False,
        )
        cmds.delete(cube)

    @staticmethod
    def _skinned():
        limb = cmds.polyCylinder(height=4, subdivisionsHeight=4, name="limb")[0]
        cmds.select(clear=True)
        root = cmds.joint(position=(0, -2, 0), name="root_jnt")
        tip = cmds.joint(position=(0, 2, 0), name="tip_jnt")
        cmds.skinCluster([root, tip], limb, toSelectedBones=True)
        return cmds.group(limb, root, name="rig")

    @staticmethod
    def _deformers(path):
        with open(path, "rb") as handle:
            return handle.read().count(b"Deformer")

    def test_an_fbx_write_ships_its_skin_whatever_the_last_selection_write_left(self):
        self._strip_session()
        rig = self._skinned()
        written = FbxUtils.export(
            os.path.join(self.folder, "rig.fbx"), objects=[rig], selection_only=True
        )
        self.assertGreater(self._deformers(written), 0, "the skin was not written")

    def test_a_selection_write_states_mayas_defaults_and_takes_an_override(self):
        from mayatk.core_utils._core_utils import CoreUtils

        self._strip_session()
        rig = self._skinned()
        cmds.select(rig, replace=True)
        full = os.path.join(self.folder, "full.fbx")
        CoreUtils.export_selected(full, "FBX export", options="v=0;")
        self.assertGreater(self._deformers(full), 0, "the skin was not written")
        bare = os.path.join(self.folder, "bare.fbx")
        CoreUtils.export_selected(
            bare, "FBX export", options="v=0;", constructionHistory=False
        )
        self.assertEqual(self._deformers(bare), 0, "the override was not honored")


class TestAWrittenFbxStatesItsLights(MayaTkTestCase):
    """Maya's FBX writer states a plain light's type, intensity and cone by
    the reading the stock FBX importers share (``ptk.MeshConvert.
    FBX_LIGHT_CONVENTION``), and the GLB converted from it states the
    statements' lights. What it does not know (Arnold's exposure and color
    temperature) a delivery's pass sets: :class:`TestStateLights`.

    Measured (2026-12-08): a point, a spot and a sun, each ``Intensity`` 100
    times the statement's candela over the file unit squared, or its lux.
    """

    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.mkdtemp(prefix="mtk_fbx_lights_")
        self.addCleanup(shutil.rmtree, self.tempdir, ignore_errors=True)

    def _lit(self):
        """A point light under a group, a spot and a sun, written to an FBX:
        ``(fbx, {name: statement})``."""
        from mayatk.light_utils.light_statements import LightStatements

        made = [
            cmds.pointLight(name="LAMP", intensity=2.0),
            cmds.spotLight(name="SPOT", coneAngle=40.0, intensity=3.0),
            cmds.directionalLight(name="SUN", intensity=1.5),
        ]
        nodes = [cmds.listRelatives(shape, parent=True, fullPath=True)[0] for shape in made]
        nodes[0] = cmds.parent(nodes[0], cmds.group(empty=True, name="rig"))[0]
        nodes = cmds.ls(nodes, long=True)
        cmds.setAttr(f"{nodes[1]}.rotateX", -60.0)
        pairs, _notices = LightStatements.read(nodes)
        fbx = FbxUtils.export(
            os.path.join(self.tempdir, "lit.fbx"), objects=nodes, selection_only=True
        )
        return fbx, {transform.rsplit("|", 1)[-1]: statement for transform, statement in pairs}

    def test_each_light_of_the_fbx_is_its_statement(self):
        fbx, statements = self._lit()
        self.assertEqual(sorted(statements), ["LAMP", "SPOT", "SUN"])
        read = ptk.FbxFile.load(fbx, raw_payloads=False)
        rows = {light["name"]: light for light in read.lights()}
        for name, statement in statements.items():
            want = ptk.MeshConvert.fbx_light_values(
                ptk.LightStatement.punctual(statement), read.meters_per_unit()
            )
            with self.subTest(name):
                self.assertEqual(rows[name]["type"], want["LightType"])
                self.assertAlmostEqual(
                    rows[name]["rows"]["Intensity"] / want["Intensity"], 1.0, places=6
                )
                if "OuterAngle" in want:
                    self.assertAlmostEqual(rows[name]["rows"]["OuterAngle"], want["OuterAngle"], places=3)

    def test_the_glb_converted_from_it_states_the_same_lights(self):
        """The FBX's lights, read by the stock converter and stated as glTF
        means them, are the statements' punctual lights, each shining where
        the Maya light does."""
        if not ptk.MeshConvert.resolve_binary(required=False, auto_install=False):
            self.skipTest("FBX2glTF is not installed")
        fbx, statements = self._lit()
        aims = {}
        for name in statements:
            node = cmds.ls(name, long=True)[0]
            matrix = cmds.xform(node, query=True, matrix=True, worldSpace=True)
            aims[name] = [-matrix[8], -matrix[9], -matrix[10]]
        glb = ptk.MeshConvert.fbx_to_glb(fbx, lightmaps=False)
        with ptk.MeshConvert.open_glb(glb) as edit:
            gltf = edit.gltf
        lights = gltf["extensions"]["KHR_lights_punctual"]["lights"]
        nodes = gltf["nodes"]
        above = {child: i for i, node in enumerate(nodes) for child in node.get("children") or []}

        def shines(index):
            """A node's -Z in the world, through the rotations above it."""
            aim = [0.0, 0.0, -1.0]
            while index is not None:
                x, y, z, w = nodes[index].get("rotation") or [0.0, 0.0, 0.0, 1.0]
                ax, ay, az = aim
                tx, ty, tz = 2 * (y * az - z * ay), 2 * (z * ax - x * az), 2 * (x * ay - y * ax)
                aim = [ax + w * tx + y * tz - z * ty, ay + w * ty + z * tx - x * tz, az + w * tz + x * ty - y * tx]
                index = above.get(index)
            return aim

        held = {
            nodes[above[i]]["name"]: (lights[node["extensions"]["KHR_lights_punctual"]["light"]], shines(i))
            for i, node in enumerate(nodes)
            if "KHR_lights_punctual" in (node.get("extensions") or {})
        }
        self.assertEqual(sorted(held), ["LAMP", "SPOT", "SUN"])
        for name, statement in statements.items():
            want = ptk.LightStatement.punctual(statement)
            got, aim = held[name]
            with self.subTest(name):
                self.assertEqual(got["type"], want["type"])
                self.assertAlmostEqual(got["intensity"] / want["intensity"], 1.0, places=4)
                if "spot" in want:
                    self.assertAlmostEqual(
                        got["spot"]["outerConeAngle"], want["spot"]["outerConeAngle"], places=4
                    )
                if want["type"] != "point":
                    for a, b in zip(aim, aims[name]):
                        self.assertAlmostEqual(a, b, places=4)


class TestStateLights(MayaTkTestCase):
    """``FbxUtils.state_lights``: each light of a written FBX set from its
    statement (``ptk.MeshConvert.state_fbx_lights``), mirror of blendertk's.

    Maya's writer knows neither Arnold's exposure nor its color temperature:
    it wrote ``Intensity`` 1000 for each light of intensity 10, no ``Color``
    and no ``DecayType``, and keyed a light's intensity and color but no
    Arnold control (measured 2026-12-08). Added: 2026-12-08
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cmds.loadPlugin("mtoa", quiet=True)
        except RuntimeError:
            raise unittest.SkipTest("mtoa does not load: Arnold's light attributes are absent")

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("fbx_state_lights", policy="scoped")
        self.addCleanup(store.cleanup)
        self.out = store.dir_path()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)

    @staticmethod
    def _light(kind, name, parent=None, **attrs):
        node = cmds.rename(cmds.shadingNode(kind, asLight=True), name)
        if parent:
            node = cmds.parent(node, parent)[0]
        node = cmds.ls(node, long=True)[0]
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
        cmds.setAttr(f"{shape}.intensity", 10.0)
        for attr, value in attrs.items():
            cmds.setAttr(f"{shape}.{attr}", value)
        return node

    @staticmethod
    def _rows(fbx):
        """``({light name: its rows}, the file's unit in meters)``."""
        read = ptk.FbxFile.load(fbx, raw_payloads=False)
        return {light["name"]: light["rows"] for light in read.lights()}, read.meters_per_unit()

    def assertStated(self, rows, statement, unit):
        want = ptk.MeshConvert.fbx_light_values(ptk.LightStatement.punctual(statement), unit)
        self.assertEqual(rows.get("LightType", 0), want["LightType"])
        self.assertAlmostEqual(rows["Intensity"], want["Intensity"], delta=1e-6 * want["Intensity"])
        self.assertEqual(rows.get("DecayType"), want["DecayType"])
        for got, wanted in zip(rows.get("Color", (1.0, 1.0, 1.0)), want["Color"]):
            self.assertAlmostEqual(got, wanted, places=6)

    def test_each_light_is_its_statement_joined_by_its_path(self):
        """Exposure and color temperature, under a group and a namespace
        (the writer spells the DAG path, each name with its namespace), each
        instance of one light (the writer gives each its own), a hidden light
        and one at intensity 0; a light outside the write that shares a leaf
        name with one in it is not joined to it."""
        from mayatk.light_utils.light_statements import LightStatements

        rig = cmds.group(empty=True, name="rig")
        key = self._light("pointLight", "key", parent=rig, aiExposure=2.0)
        cmds.namespace(add="lgt")
        cmds.namespace(set="lgt")
        try:
            spot_rig = cmds.ls(cmds.group(empty=True, name="rig"), long=True)[0]
            spot = self._light("spotLight", "spot", parent=spot_rig, aiExposure=1.0)
        finally:
            cmds.namespace(set=":")
        warm = self._light("pointLight", "warm", aiUseColorTemperature=1, aiColorTemperature=3200.0)
        warm_copy = cmds.ls(cmds.instance(warm, name="warm_copy")[0], long=True)[0]
        sun = self._light("directionalLight", "sun", aiExposure=1.0)
        hidden = self._light("pointLight", "hidden", aiExposure=1.0)
        cmds.setAttr(f"{hidden}.visibility", 0)
        dark = self._light("pointLight", "dark", intensity=0.0)
        self._light("pointLight", "key", parent=cmds.group(empty=True, name="other"), aiExposure=5.0)
        roots = [rig, spot_rig, warm, warm_copy, sun, hidden, dark]
        fbx = FbxUtils.export(os.path.join(self.out, "lit.fbx"), objects=roots, selection_only=True)

        report = FbxUtils.state_lights(fbx, roots)

        rows, unit = self._rows(fbx)
        statements = dict(LightStatements.read([key, spot, warm, sun, hidden, dark])[0])
        for name, node in (
            ("key", key), ("lgt:spot", spot), ("warm", warm), ("warm_copy", warm),
            ("sun", sun), ("hidden", hidden), ("dark", dark),
        ):
            with self.subTest(name):
                self.assertStated(rows[name], statements[node], unit)
        self.assertEqual(
            sorted(report["stated"]),
            sorted(["|rig|key", "|lgt:rig|lgt:spot", "|warm", "|warm_copy", "|sun", "|hidden", "|dark"]),
        )

    def test_what_it_cannot_state_is_left_as_written_and_named(self):
        """A light with a surface (no punctual form), a light whose intensity
        is keyed (the writer keys it: its curve plays in the writer's
        numbers) and one the read states nothing of (an ambient light, which
        the writer writes as a point) are left as written. A light keyed only
        in what the writer does not key (Arnold's exposure) is stated at the
        scene's frame and named once."""
        from mayatk.light_utils.light_statements import LightStatements

        ambient = self._light("ambientLight", "ambient")
        plate = self._light("areaLight", "plate")
        pulse = self._light("pointLight", "pulse")
        flare = self._light("pointLight", "flare")
        for node, attr, values in ((pulse, "intensity", (0.0, 10.0)), (flare, "aiExposure", (0.0, 4.0))):
            shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
            for frame, value in zip((1, 10), values):
                cmds.setKeyframe(shape, attribute=attr, time=frame, value=value)
        cmds.playbackOptions(minTime=1, maxTime=10)
        cmds.currentTime(5)
        roots = [ambient, plate, pulse, flare]
        fbx = FbxUtils.export(os.path.join(self.out, "kept.fbx"), objects=roots, selection_only=True)
        written, _unit = self._rows(fbx)
        log = logging.getLogger("test_state_lights")

        with self.assertLogs(log, level="INFO") as caught:
            report = FbxUtils.state_lights(fbx, roots, logger=log)

        rows, unit = self._rows(fbx)
        self.assertEqual(
            {key: sorted(paths) for key, paths in report.items()},
            {"stated": ["|flare"], "unstated": ["|plate"], "ambiguous": [], "animated": ["|pulse"]},
        )
        for name in ("ambient", "plate", "pulse"):
            self.assertEqual(rows[name], written[name], name)
        self.assertStated(rows["flare"], LightStatements.read([flare])[0][0][1], unit)
        named = [line for line in caught.output if "flare" in line]
        self.assertEqual(len(named), 1, caught.output)
        self.assertIn("frame 5", named[0])
        self.assertTrue([line for line in caught.output if "ambient left as written" in line], caught.output)


class TestDropRigApparatus(MayaTkTestCase):
    """``FbxUtils.drop_rig_apparatus`` -- the census named in the scene, dropped
    from the written file, the scene untouched."""

    def setUp(self):
        super().setUp()
        from test_rig_census import _apparatus_scene

        FbxUtils.load_plugin()
        _apparatus_scene()
        self.tempdir = tempfile.mkdtemp(prefix="fbx_rig_test_")
        self.addCleanup(self._clean)

    def _clean(self):
        for name in os.listdir(self.tempdir):
            try:
                os.remove(os.path.join(self.tempdir, name))
            except OSError:
                pass
        try:
            os.rmdir(self.tempdir)
        except OSError:
            pass

    def _models(self, path):
        import pythontk as ptk

        return set(ptk.FbxFile.load(path, raw_payloads=False).object_names("Model"))

    def test_the_written_file_loses_the_rig_and_keeps_what_it_drove(self):
        roots = ["skel_root", "body", "rig", "artist_null", "marker_loc"]
        path = FbxUtils.export(
            os.path.join(self.tempdir, "rigged.fbx"),
            objects=roots,
            options={"FBXExportCameras": False},
        )
        before = self._models(path)
        self.assertLessEqual({"rig", "ctrl", "driver_jnt", "up_loc"}, before)

        report = FbxUtils.drop_rig_apparatus(path, cmds.ls(roots, long=True))

        after = self._models(path)
        self.assertTrue(
            {
                "rig",
                "ctrl_GRP",
                "ctrl",
                "driver_jnt",
                "ik_curve",
                "up_loc",
                "aimed",
            }.isdisjoint(after),
            sorted(after),
        )
        self.assertLessEqual(
            {"skel_root", "skel_tip", "body", "artist_null", "marker_loc"}, after
        )
        self.assertEqual(report["models"], len(before) - len(after))
        # Named, never deleted: the scene still has the rig that drove the bake.
        self.assertTrue(cmds.objExists("|rig|ctrl_GRP|ctrl"))

    def test_a_written_usd_layer_loses_the_same_rig(self):
        """A USD holds the nodes the same scene's FBX does: it shipped the
        controls, locators and dead joints. Added: 2026-12-06"""
        from mayatk.env_utils.usd import UsdUtils
        from pxr import Usd

        def nodes(path):
            stage = Usd.Stage.Open(path)
            return {p.GetName() for p in stage.TraverseAll()}

        roots = ["skel_root", "body", "rig", "artist_null", "marker_loc"]
        cmds.select(roots)
        path = UsdUtils.export(
            os.path.join(self.tempdir, "rigged.usdc"),
            options=UsdUtils.DELIVERABLE_EXPORT_OPTIONS,
            single_root=True,
        )
        before = nodes(path)
        self.assertLessEqual({"rig", "ctrl", "up_loc", "driver_jnt"}, before)
        report = FbxUtils.drop_rig_apparatus(path, cmds.ls(roots, long=True))
        after = nodes(path)
        self.assertTrue(
            {"rig", "ctrl_GRP", "ctrl", "driver_jnt", "ik_curve", "up_loc", "aimed"}.isdisjoint(after),
            sorted(after),
        )
        self.assertLessEqual({"skel_root", "body", "artist_null", "marker_loc"}, after)
        self.assertGreater(report["models"], 0)

    def test_a_failure_keeps_the_file_and_never_raises(self):
        junk = os.path.join(self.tempdir, "not_an.fbx")
        with open(junk, "wb") as fh:
            fh.write(b"not an fbx" * 40)
        with self.assertLogs("mayatk.env_utils.fbx_utils", level="WARNING"):
            self.assertIsNone(FbxUtils.drop_rig_apparatus(junk))
        with open(junk, "rb") as fh:
            self.assertEqual(fh.read(), b"not an fbx" * 40)


class TestFbxUtilsSetOptions(MayaTkTestCase):
    """set_fbx_options should accept bool/int/float/str types via the ``-v`` flag."""

    def setUp(self):
        super().setUp()
        # The options are sticky: left set, every later write in the session was
        # ASCII, which pythontk's reader passes over, its quaternions Euler.
        self.addCleanup(FbxUtils.reset_export)

    def test_set_bool_options_do_not_raise(self):
        FbxUtils.load_plugin()
        FbxUtils.set_fbx_options(
            {
                "FBXExportSmoothingGroups": True,
                "FBXExportSmoothMesh": False,
                "FBXExportInAscii": True,
            }
        )

    def test_set_string_option_does_not_raise(self):
        FbxUtils.load_plugin()
        FbxUtils.set_fbx_options({"FBXExportUpAxis": "y"})

    def test_set_quaternion_string_does_not_raise(self):
        # FBXExportQuaternion strictly requires the ``-v`` flag.
        FbxUtils.load_plugin()
        FbxUtils.set_fbx_options({"FBXExportQuaternion": "euler"})

    def test_set_int_option_does_not_raise(self):
        FbxUtils.load_plugin()
        FbxUtils.set_fbx_options({"FBXExportBakeComplexStart": 1})

    def test_set_float_option_does_not_raise(self):
        FbxUtils.load_plugin()
        FbxUtils.set_fbx_options({"FBXExportScaleFactor": 1.0})


class TestAWritesOptionsAreItsOwn(MayaTkTestCase):
    """The plug-in's options outlive the call that sets them. Bug: Export Scene
    with *Skins* off left them off, so the next export of the session that did not
    state them, a person's own included, shipped no skin and said nothing.
    Fixed: 2026-12-26"""

    def setUp(self):
        super().setUp()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)
        store = ptk.TempArtifacts("mtk_fbx_own_options", policy="scoped")
        self.addCleanup(store.cleanup)
        self.path = os.path.join(store.dir_path(), "own.fbx")
        self.cube = cmds.polyCube(name="own_cube")[0]
        FbxUtils.set_fbx_options({"FBXExportCameras": True, "FBXExportInstances": False})
        self.before = self._session()

    NAMES = (
        *("Skins", "Cameras", "Instances", "Shapes", "Tangents", "EmbeddedTextures", "ReferencedAssetsContent"),
        *("BakeComplexAnimation", "BakeComplexStart", "BakeComplexEnd", "BakeComplexStep", "BakeResampleAnimation"),
        *("UpAxis", "Quaternion", "InAscii", "FileVersion", "ScaleFactor"),
    )
    UNITS = "Export|AdvOptGrp|UnitsGrp|"

    @classmethod
    def _session(cls):
        import maya.mel as mel

        asked = {n: f"FBXExport{n} -q" for n in cls.NAMES}
        asked.update((n, f'FBXProperty "{cls.UNITS}{n}" -q') for n in ("DynamicScaleConversion", "UnitsSelector"))
        return {n: mel.eval(command) for n, command in asked.items()} | {
            "Animation": FbxUtils.animation_export_enabled()
        }

    def _a_persons(self):
        """Every kind of option off its factory value, as a person leaves them."""
        import maya.mel as mel

        for command in (
            *("FBXExportSkins -v 0", "FBXExportTangents -v 1", "FBXExportQuaternion -v resample", "FBXExportUpAxis z"),
            *("FBXExportBakeComplexAnimation -v 1", "FBXExportBakeComplexStart -v 7", "FBXExportBakeComplexEnd -v 33"),
            *("FBXExportBakeComplexStep -v 2", "FBXExportFileVersion -v FBX201400", "FBXExportScaleFactor 2.5"),
            f'FBXProperty "{self.UNITS}DynamicScaleConversion" -v 0',
            f'FBXProperty "{self.UNITS}UnitsSelector" -v "Meters"',
            "FBXExportConvertUnitString m",
            f"FBXProperty {FbxUtils.ANIMATION_INCLUDE_PROPERTY} -v 0",
        ):
            mel.eval(command)
        return self._session()

    def _routes(self):
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.env_utils.handoff_export import MayaExportMixin
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        class Bridge(MayaExportMixin, ptk.HandoffBridge):
            pass

        folder, cube = os.path.dirname(self.path), f"|{self.cube}"
        tasks = {"output_format": "fbx", "export_data_node": True}
        return {
            "export": lambda: FbxUtils.export(self.path, objects=[cube], reset=True),
            "Export Scene": lambda: EnvUtils.export_scene(self.path, "fbx"),
            "hand-off": lambda: Bridge()._export_payload([cube], self.path, {"INCLUDE_ANIMATION": True}),
            "Scene Exporter": lambda: SceneExporter(log_level="ERROR").perform_export(
                export_dir=folder, objects=[cube], output_name="own", tasks=tasks
            ),
        }

    def test_every_route_leaves_each_option_as_it_was(self):
        """Bug: a hand-off and the Scene Exporter left theirs to the session. The unit is
        in no option that can be read, so a file of the person's own says it."""
        for name, route in self._routes().items():
            with self.subTest(name):
                FbxUtils.reset_export()
                before = self._a_persons()
                route()
                self.assertEqual(self._session(), before)
                cmds.select(self.cube)
                cmds.file(self.path, force=True, options="v=0;", type="FBX export", exportSelected=True)
                self.assertEqual(ptk.FbxFile.load(self.path).meters_per_unit(), 1.0)

    def test_a_write_keeps_them_in_no_file(self):
        """Bug: the plug-in's own push and pop go through one file every Maya of the
        account shares, so two that wrote at once took each other's options, and the
        person's next export could ship without animation. Fixed: 2026-12-27"""
        folder = os.path.join(cmds.internalVar(userAppDir=True), "FBX", "Presets", "PushPop")

        def written():
            names = os.listdir(folder) if os.path.isdir(folder) else ()
            return {name: os.stat(os.path.join(folder, name)).st_mtime_ns for name in names}

        for name, route in self._routes().items():
            with self.subTest(name):
                before = written()
                route()
                self.assertEqual(written(), before)

    def test_a_write_puts_the_sessions_options_back(self):
        options = {"FBXExportSkins": False, "FBXExportCameras": False, "FBXExportInstances": True}
        for given in ({"options": options}, {"reset": True}, {"reset": True, "options": options}):
            with self.subTest(sorted(given)):
                FbxUtils.export(self.path, objects=[self.cube], **given)
                self.assertEqual(self._session(), self.before)

    def test_a_write_that_fails_does_too(self):
        from mayatk.core_utils._core_utils import CoreUtils

        with patch.object(CoreUtils, "export_selected", side_effect=RuntimeError("full")):
            with self.assertRaises(RuntimeError):
                FbxUtils.export(self.path, objects=[self.cube], options={"FBXExportSkins": False})
        self.assertEqual(self._session(), self.before)

    def test_the_first_write_after_a_file_was_read(self):
        """Bug: the plug-in's list of its options ended Maya, in most sessions, while its
        import take was "the file's last" (-1), as every read of ours leaves it: one import,
        then the session's first export. Fixed: 2026-12-27"""
        import maya.mel as mel

        evaluate, asked = mel.eval, []
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=30, value=5)
        moving = os.path.join(os.path.dirname(self.path), "moving.fbx")
        cmds.file(moving, force=True, options="v=0;", type="FBX export", exportAll=True)
        for name, route in self._routes().items():
            with self.subTest(name), patch.object(FbxUtils, "_option_commands", ()):  # as in a new session
                cmds.file(new=True, force=True)
                FbxUtils.import_scene(moving)
                with patch.object(mel, "eval", lambda line, *a, **k: (asked.append(line), evaluate(line, *a, **k))[1]):
                    route()
                at = asked.index("FBXProperties")
                self.assertEqual(asked[at - 1:at + 2:2], ["FBXImportSetTake -ti 0", "FBXImportSetTake -ti -1"])
                asked.clear()
                cmds.file(new=True, force=True)
                FbxUtils.import_scene(moving)
                self.assertEqual(cmds.keyframe(self.cube, query=True, valueChange=True)[-1], 5, "its take plays")

    def test_export_scene_does_too(self):
        from mayatk.env_utils._env_utils import EnvUtils

        for file_format in ("fbx", "glb"):
            with self.subTest(file_format):
                path = f"{os.path.splitext(self.path)[0]}.{file_format}"
                EnvUtils.export_scene(path, file_format, include_animation=False)
                self.assertEqual(self._session(), self.before)


class TestAReferencedAssetsObjectsShip(MayaTkTestCase):
    """Bug: with Maya's "Referenced Asset Content" off, a write leaves the objects of a
    referenced asset out, and the session's next selection write of a referenced node
    crashes Maya: Export Scene and a send to Painter turned it off for each write, and a
    person's own File > Export can. No FBX is written with it off. A crash here ends the
    run. Fixed: 2026-12-26, 2026-12-27"""

    FLAG = "FBXExportReferencedAssetsContent"
    OBJECTS = ("|REF:Loose", "|REF:Part")

    def setUp(self):
        super().setUp()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)
        store = ptk.TempArtifacts.scoped("mtk_fbx_asset_content")
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)
        self.folder = store.dir_path()
        self.path, self.own, module, self.other = (
            os.path.join(self.folder, name) for name in ("out.fbx", "own.fbx", "module.ma", "other.fbx")
        )
        cmds.file(new=True, force=True)
        cmds.polyCube(name="Loose"), cmds.polyCube(name="Part")
        cmds.file(self.other, force=True, options="v=0;", type="FBX export", exportAll=True)
        cmds.container(name="Asset", addNode=["Part"], includeHierarchyBelow=True)
        cmds.file(rename=module)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(module, reference=True, namespace="REF")

    def _routes(self):
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.env_utils.handoff_export import MayaExportMixin
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        class Bridge(MayaExportMixin, ptk.HandoffBridge):
            pass

        objects = list(self.OBJECTS)
        return {
            "export": lambda: FbxUtils.export(self.path, objects=objects),
            "Export Scene": lambda: EnvUtils.export_scene(self.path, "fbx"),
            "hand-off": lambda: Bridge()._export_payload(objects, self.path, {"INCLUDE_ANIMATION": True}),
            "Scene Exporter": lambda: SceneExporter(log_level="ERROR").perform_export(
                export_dir=self.folder, objects=objects, output_name="out", tasks={"output_format": "fbx"}
            ),
        }

    def _ships_both(self, write, path=None):
        write()
        self.assertLessEqual({"REF:Loose", "REF:Part"}, set(ptk.FbxFile.load(path or self.path).object_names("Model")))

    def _persons_own(self):
        cmds.file(self.own, force=True, options="v=0;", type="FBX export", exportAll=True)

    def test_in_a_scene_exported(self):
        self._ships_both(self._routes()["Export Scene"])

    def test_in_a_send_to_painter(self):
        from mayatk.mat_utils.substance_bridge._substance_bridge import SubstanceBridge

        given = {"objects": list(self.OBJECTS), "options": SubstanceBridge.DEFAULT_FBX_OPTIONS}
        self._ships_both(lambda: FbxUtils.export(self.path, **given))

    def test_whatever_the_session_says_and_that_is_put_back(self):
        for name, route in self._routes().items():
            with self.subTest(name):
                FbxUtils.set_fbx_options({self.FLAG: False})
                self._ships_both(route)
                self.assertFalse(FbxUtils.export_flag(self.FLAG))

    def test_a_persons_own_write_and_every_one_after_it(self):
        """No tool's export hook is in, the option is off, or was, and the scene holds a
        referenced FBX, whose plug-in must stay the one that read it: a new load of it,
        the cure before this one, crashed the next save."""
        self.assertFalse(FbxUtils.is_auto_takes_enabled())
        cmds.file(self.other, reference=True, namespace="F", type="FBX")
        cmds.file(rename=os.path.join(self.folder, "scene.ma"))
        for name, route in self._routes().items():
            for stays_off in (True, False):
                with self.subTest(name, stays_off=stays_off):
                    FbxUtils.set_fbx_options({self.FLAG: False})
                    self._ships_both(self._persons_own, self.own)
                    self.assertTrue(FbxUtils.export_flag(self.FLAG), "it stays on")
                    FbxUtils.set_fbx_options({self.FLAG: not stays_off})
                    self._ships_both(route)
                    self._ships_both(route)
                    self.assertEqual(FbxUtils.export_flag(self.FLAG), not stays_off)
                    cmds.file(save=True, type="mayaAscii", force=True)
        reference = cmds.referenceQuery("F:Loose", referenceNode=True)
        cmds.file(unloadReference=reference)
        cmds.file(loadReference=reference)
        self.assertTrue(cmds.objExists("F:Loose"))

    def test_in_a_scene_opened_from_an_fbx(self):
        """Bug: after the new load Maya ended at the first question for the scene's type,
        which Edit > Copy asks."""
        cmds.file(self.other, open=True, force=True)
        FbxUtils.set_fbx_options({self.FLAG: False})
        FbxUtils.export(self.path, objects=["|Loose"])
        self.assertEqual(cmds.file(query=True, type=True), ["FBX"])

    def test_under_a_name_without_the_extension(self):
        """Maya adds it to the file, after the check before the export."""
        FbxUtils.set_fbx_options({self.FLAG: False})
        bare = {"force": True, "options": "v=0;", "type": "FBX export", "exportAll": True}
        self._ships_both(lambda: cmds.file(os.path.splitext(self.own)[0], **bare), self.own)

    def test_a_write_another_check_refuses(self):
        import maya.api.OpenMaya as om

        FbxUtils.set_fbx_options({self.FLAG: False})
        refusing = om.MSceneMessage.addCheckFileCallback(om.MSceneMessage.kBeforeExportCheck, lambda *_: False)
        try:
            with self.assertRaises(RuntimeError):
                FbxUtils.export(self.path, objects=list(self.OBJECTS))
            self.assertFalse(FbxUtils.export_flag(self.FLAG))
            self._persons_own()
        finally:
            om.MMessage.removeCallback(refusing)
        self.assertFalse(os.path.exists(self.own))

    def test_where_another_check_exports_a_file_of_its_own(self):
        """Bug: that file's end put the option back before the person's own was written."""
        import maya.api.OpenMaya as om

        inside = []

        def exports(*_):
            if not inside:
                inside.append(True)
                cmds.file(self.path, force=True, options="v=0;", type="FBX export", exportAll=True)
                inside.pop()
            return True

        FbxUtils.set_fbx_options({self.FLAG: False})
        message = om.MSceneMessage
        heard = message.addCheckFileCallback(message.kBeforeExportCheck, exports)
        try:
            self._ships_both(self._persons_own, self.own)
        finally:
            om.MMessage.removeCallback(heard)

    def test_the_log_says_so_once(self):
        FbxUtils._bracket_state().pop("asset_content_said", None)  # as in a new session
        FbxUtils.set_fbx_options({self.FLAG: False})
        with self.assertLogs("mayatk.env_utils.fbx_utils", level="WARNING") as said:
            self._persons_own()
            self._persons_own()
        self.assertEqual(len([line for line in said.output if "Referenced Asset Content" in line]), 1, said.output)

    def test_whatever_the_scene_exporters_preset_says(self):
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        def preset(*_args, **_kwargs):
            FbxUtils.set_fbx_options({self.FLAG: False})

        with patch.object(SceneExporter, "load_fbx_export_preset", preset):
            self._ships_both(self._routes()["Scene Exporter"])

    def test_from_the_start_of_a_session(self):
        """A person's own export may come before any tool of ours writes one."""
        from mayatk.ui_utils.maya_ui_handler import MayaUiHandler

        with patch.object(FbxUtils, "install_asset_content") as install:
            MayaUiHandler._install_asset_content()
        install.assert_called_once_with()


class TestFbxUtilsExportWithOptions(MayaTkTestCase):
    """Combined preset/options/objects export path."""

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.addCleanup(FbxUtils.reset_export)  # the options it writes with are sticky
        self.tempdir = tempfile.mkdtemp(prefix="fbx_opts_test_")

    def tearDown(self):
        for f in os.listdir(self.tempdir):
            try:
                os.remove(os.path.join(self.tempdir, f))
            except Exception:
                pass
        try:
            os.rmdir(self.tempdir)
        except Exception:
            pass
        super().tearDown()

    def test_export_with_options_applied(self):
        """export() should accept inline options without preset."""
        cube = cmds.polyCube(name="fbx_opts_cube")[0]
        cmds.select(cube)
        out = os.path.join(self.tempdir, "with_options.fbx")
        result = FbxUtils.export(
            out,
            objects=[cube],
            options={"FBXExportSmoothingGroups": True, "FBXExportInAscii": True},
            selection_only=True,
        )
        self.assertTrue(os.path.isfile(result))

    @staticmethod
    def _written(path):
        """``(up axis, meters per unit, meshes)`` as *path* states them."""
        fbx = ptk.FbxFile.load(path)
        rows = [
            row["props"]
            for block in fbx.section("GlobalSettings")["children"]
            if block["name"] == "Properties70"
            for row in block["children"]
        ]
        up = next(int(p[4]) for p in rows if p[0] == b"UpAxis")
        return up, fbx.meters_per_unit(), fbx.objects_census().get("Geometry", 0)

    STICKY = {
        "FBXExportUpAxis": "z",
        "FBXExportConvertUnitString": "m",
        "FBXExportInstances": True,
    }

    def _instanced_cube(self, name):
        cube = cmds.polyCube(name=name)[0]
        return [cube, cmds.instance(cube)[0]]

    def test_a_reset_write_starts_from_the_factory_axis_and_switches(self):
        """Export options are sticky: a write that asks for a reset starts from
        the plug-in's factory options, then its own. Measured 2026-12-12: after
        an export set Z up and instances, the next write was Z-up, its two
        instances one mesh."""
        objects = self._instanced_cube("fbx_reset_cube")
        FbxUtils.set_fbx_options(self.STICKY)
        kept = FbxUtils.export(os.path.join(self.tempdir, "kept.fbx"), objects=objects)
        self.assertEqual(self._written(kept)[::2], (2, 1), "the session's last export")
        fresh = FbxUtils.export(
            os.path.join(self.tempdir, "fresh.fbx"), objects=objects, reset=True
        )
        self.assertEqual(self._written(fresh)[::2], (1, 2))

    def test_a_reset_writes_options_are_set_over_the_factory_ones(self):
        out = FbxUtils.export(
            os.path.join(self.tempdir, "options.fbx"),
            objects=self._instanced_cube("fbx_reset_options_cube"),
            options={"FBXExportInstances": True},
            reset=True,
        )
        self.assertEqual(self._written(out)[::2], (1, 1))

    def test_a_reset_puts_back_the_unit_an_earlier_export_chose(self):
        """Bug: the plug-in's own reset leaves the unit an earlier export
        chose, so a write that reset still stated meters and scaled every
        root node by 0.01 (measured 2026-12-12, Maya 2025 / FBX 2020.3.6).
        ``reset_export`` now states the factory unit, centimeters: what the
        plug-in's Automatic writes whatever the scene works in."""
        objects = self._instanced_cube("fbx_reset_unit_cube")
        FbxUtils.set_fbx_options(self.STICKY)
        kept = FbxUtils.export(os.path.join(self.tempdir, "kept.fbx"), objects=objects)
        self.assertEqual(self._written(kept)[1], 1.0, "the session's last export")
        fresh = FbxUtils.export(
            os.path.join(self.tempdir, "fresh.fbx"), objects=objects, reset=True
        )
        self.assertEqual(self._written(fresh), (1, 0.01, 2))

    def test_a_reset_writes_centimeters_in_a_scene_that_works_in_meters(self):
        """The factory unit is Maya's internal one, not the working unit: a
        fresh session's file states centimeters in a meter scene, and so does
        a reset write after an export that chose meters."""
        cmds.currentUnit(linear="m")
        self.addCleanup(cmds.currentUnit, linear="cm")
        objects = self._instanced_cube("fbx_reset_meter_cube")
        FbxUtils.set_fbx_options(self.STICKY)
        FbxUtils.export(os.path.join(self.tempdir, "kept.fbx"), objects=objects)
        fresh = FbxUtils.export(
            os.path.join(self.tempdir, "fresh.fbx"), objects=objects, reset=True
        )
        self.assertEqual(self._written(fresh)[1], 0.01)

    def test_a_reset_puts_back_the_scale_factor(self):
        """The plug-in's reset leaves ``FBXExportScaleFactor`` too."""
        mel.eval("FBXExportScaleFactor 10")
        FbxUtils.reset_export()
        self.assertEqual(mel.eval("FBXExportScaleFactor -q"), 1.0)

    def _preset(self, name, unit=None):
        """The factory preset as a file of the test's, its units Automatic or,
        with *unit*, naming one."""
        path = os.path.join(self.tempdir, name + ".fbxexportpreset")
        self.assertTrue(FbxUtils.write_export_preset(path, {"Instances": False}))
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        if unit:
            with open(path, "r", encoding="utf-8", newline="") as f:
                text = f.read()
            text, automatic = re.subn(
                r'(<DynamicScaleConversion\b[^>]*\bv=")1(")', r"\g<1>0\g<2>", text
            )
            index = re.search(rf'enumItem_(\d+)="{unit}"', text.split("<UnitsSelector")[1])
            text, named = re.subn(
                r'(<UnitsSelector\b[^>]*enumSelected=")[A-Za-z]+("\s+v=")\d+(")',
                rf"\g<1>{unit}\g<2>{index.group(1)}\g<3>",
                text,
            )
            self.assertEqual((automatic, named), (1, 1))
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        return path

    def test_a_preset_load_puts_back_the_unit_where_its_units_are_automatic(self):
        """Bug: a preset load leaves the earlier export's unit as a reset did,
        so a run that loaded a preset still stated meters. ``load_preset``
        states the factory unit where the preset's units are Automatic."""
        objects = self._instanced_cube("fbx_preset_unit_cube")
        FbxUtils.set_fbx_options(self.STICKY)
        FbxUtils.export(os.path.join(self.tempdir, "kept.fbx"), objects=objects)
        FbxUtils.load_preset(self._preset("automatic"))
        out = FbxUtils.export(os.path.join(self.tempdir, "loaded.fbx"), objects=objects)
        self.assertEqual(self._written(out)[1], 0.01)

    def test_a_preset_that_names_a_unit_keeps_it(self):
        """A preset whose units name one is the person's choice: the load
        sets it, and nothing is stated over it."""
        objects = self._instanced_cube("fbx_preset_meters_cube")
        FbxUtils.load_preset(self._preset("meters", unit="Meters"))
        out = FbxUtils.export(os.path.join(self.tempdir, "meters.fbx"), objects=objects)
        self.assertEqual(self._written(out)[1], 1.0)
        os.remove(out)

    def test_the_stated_axis_and_unit_hold_over_a_reset(self):
        """A writer whose reader measures in the file's units states its axis
        and unit over the reset (``AXIS_UNIT_OPTIONS``)."""
        objects = self._instanced_cube("fbx_axis_unit_cube")
        FbxUtils.set_fbx_options(self.STICKY)
        FbxUtils.export(os.path.join(self.tempdir, "kept.fbx"), objects=objects)
        out = FbxUtils.export(
            os.path.join(self.tempdir, "stated.fbx"),
            objects=objects,
            options=FbxUtils.AXIS_UNIT_OPTIONS,
            reset=True,
        )
        self.assertEqual(self._written(out), (1, 0.01, 2))

    def test_export_with_nonexistent_preset_raises(self):
        """preset_file pointing to a missing path should raise FileNotFoundError."""
        cube = cmds.polyCube(name="fbx_bad_preset_cube")[0]
        cmds.select(cube)
        out = os.path.join(self.tempdir, "with_bad_preset.fbx")
        with self.assertRaises(FileNotFoundError):
            FbxUtils.export(
                out,
                objects=[cube],
                preset_file=r"C:/__nonexistent__/bad.fbxexportpreset",
                selection_only=True,
            )


class TestFbxUtilsImport(MayaTkTestCase):
    """import_scene — round-trip and native namespace isolation."""

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="fbx_import_test_")
        # Build and export a small hierarchy, then start from an empty scene.
        root = cmds.group(em=True, name="IMP_ROOT")
        child = cmds.polyCube(name="IMP_BOX")[0]
        cmds.parent(child, root)
        self.fbx_path = os.path.join(self.tempdir, "roundtrip.fbx")
        FbxUtils.export(self.fbx_path, objects=["IMP_ROOT"], selection_only=True)
        cmds.file(new=True, force=True)

    def tearDown(self):
        for f in os.listdir(self.tempdir):
            try:
                os.remove(os.path.join(self.tempdir, f))
            except Exception:
                pass
        try:
            os.rmdir(self.tempdir)
        except Exception:
            pass
        super().tearDown()

    def test_import_into_namespace_isolates(self):
        new_nodes = FbxUtils.import_scene(self.fbx_path, namespace="imp_ns")
        self.assertTrue(new_nodes)
        leaves = {
            t.split(":")[-1] for t in (cmds.ls("imp_ns:*", type="transform") or [])
        }
        self.assertIn("IMP_ROOT", leaves)
        self.assertIn("IMP_BOX", leaves)
        # Nothing leaked to the root namespace.
        self.assertFalse(cmds.ls("IMP_ROOT") or cmds.ls("IMP_BOX"))

    def test_a_shared_mesh_brings_no_attribute_nobody_made(self):
        """Maya's importer gives every node after the first that shares a mesh each
        setting FBX keeps on a node as an attribute (124, Maya 2025 / FBX 2020.3.6).
        The next file states them as a person's properties, and through Blender such
        a part came back at the world's origin. A person's own attribute stays.
        Added: 2026-12-07"""
        group = cmds.group(empty=True, name="shared_grp")
        first = cmds.parent(cmds.polyCube(name="shared_a")[0], group)[0]
        second = cmds.instance(first, name="shared_b")[0]
        cmds.setAttr(f"{second}.translate", 5, 0, 0)
        cmds.addAttr(second, longName="part_number", dataType="string")
        cmds.setAttr(f"{second}.part_number", "A-12", type="string")
        path = os.path.join(self.tempdir, "shared.fbx")
        FbxUtils.export(path, objects=[group], selection_only=True, options={"FBXExportInstances": True})

        raw = None
        for imported in (False, True):
            cmds.file(new=True, force=True)
            if imported:
                FbxUtils.import_scene(path)
            else:  # the plug-in alone, so the test fails if it stops doing this
                mel.eval("FBXResetImport")
                mel.eval("FBXImportMode -v add")
                mel.eval('FBXImport -f "{}"'.format(path.replace(os.sep, "/")))
                raw = {a for n in ("shared_a", "shared_b") for a in cmds.listAttr(n, userDefined=True) or []}
        self.assertIn("InheritType", raw)
        self.assertEqual(
            [cmds.listAttr(n, userDefined=True) for n in ("shared_a", "shared_b")],
            # The UV set in use, which a fresh mesh's node gets from the importer too.
            [["currentUVSet"], ["currentUVSet", "part_number"]],
        )
        self.assertEqual(cmds.getAttr("shared_b.part_number"), "A-12")
        self.assertEqual(cmds.xform("shared_b", query=True, worldSpace=True, translation=True), [5, 0, 0])

    def test_import_without_namespace_at_root(self):
        FbxUtils.import_scene(self.fbx_path)
        self.assertTrue(cmds.ls("IMP_ROOT"))

    def test_a_rename_that_renames_nothing_still_imports_the_file(self):
        """A material named as one of Maya's own is imported from a renamed copy
        (``_default_named_materials``). A rename that renames nothing writes no
        copy, and the import loaded the copy it never wrote. Added: 2026-12-09"""
        cube = cmds.polyCube(name="default_look_cube")[0]  # wears Maya's default
        out = os.path.join(self.tempdir, "default_look.fbx")
        # Binary, whatever an earlier write left sticky: pythontk reads binary only.
        FbxUtils.export(out, objects=[cube], selection_only=True, options={"FBXExportInAscii": False})
        self.assertTrue(ptk.FbxFile.is_fbx(out), "the fixture must be binary")
        cmds.file(new=True, force=True)
        name = "mayatk.env_utils.fbx_utils"
        with patch.object(ptk.FbxMedia, "rename_materials", return_value=0) as rename, self.assertLogs(
            name, "WARNING"
        ) as logs:
            FbxUtils.import_scene(out)
        rename.assert_called_once()
        self.assertTrue(cmds.objExists(cube))
        self.assertTrue([line for line in logs.output if "may take this file's look" in line], logs.output)

    def test_the_import_says_what_a_reader_says_of_the_file(self):
        """A reader reports, it never guesses (``ptk.FbxMedia.report``): a
        plain file is said at DEBUG alone, and a record the file's note names
        and the file lacks is a warning naming it. Added: 2026-12-06"""
        import pythontk as ptk

        name = "mayatk.env_utils.fbx_utils"
        with self.assertLogs(name, "DEBUG") as logs:
            FbxUtils.import_scene(self.fbx_path, namespace="plain")
        said = f"FBX roundtrip.fbx: {ptk.HandoffRecord.PLAIN}."
        self.assertIn(f"DEBUG:{name}:{said}", logs.output)
        self.assertFalse([line for line in logs.output if line.startswith("WARNING")])
        ptk.FbxMedia.set_note(
            self.fbx_path, ptk.HandoffRecord.block("fbx", {"audio": {"version": 1}})
        )
        with self.assertLogs(name, "WARNING") as logs:
            FbxUtils.import_scene(self.fbx_path, namespace="noted")
        self.assertIn(
            f"WARNING:{name}:FBX roundtrip.fbx: audio: {ptk.HandoffRecord.MISSING}.",
            logs.output,
        )

    def test_import_restores_active_namespace(self):
        before = cmds.namespaceInfo(currentNamespace=True, absoluteName=True)
        FbxUtils.import_scene(self.fbx_path, namespace="imp_ns2")
        after = cmds.namespaceInfo(currentNamespace=True, absoluteName=True)
        self.assertEqual(before, after)

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            FbxUtils.import_scene(r"C:/__nonexistent__/missing.fbx")

    def test_import_resets_sticky_plugin_state(self):
        """Import options are global + sticky: a poisoned mode persists across
        calls (probe-verified) and would silently shape this import. The
        reset must run even with caller options -- ``options={}`` applies
        nothing, so only ``reset_import`` explains the mode changing."""
        import maya.mel as mel

        mel.eval("FBXImportMode -v exmerge")  # sticky poison
        FbxUtils.import_scene(self.fbx_path, options={})
        self.assertNotEqual(mel.eval("FBXImportMode -q"), "exmerge")

    def test_reset_export_returns_sticky_flags_to_the_factory_state(self):
        """Export options are global + sticky exactly as import options are, and
        the flags that decide a deliverable's STRUCTURE are among them.

        ``FBXExportInstances`` is the measured case: the substance bridge turns
        it off for its own exports, and the hand-off mixin PINS it back for
        that reason. A writer that pins nothing inherits whatever ran before
        it, so the same scene exported twice in one session ships a different
        mesh count. This only makes the state KNOWN -- probed 2026-08-29, the
        factory values are instancing OFF, smoothing groups OFF and embedded
        media OFF, so a caller relying on the reset alone gets a determinstic
        but degraded export; see the Scene Exporter, which pins over it.
        """
        import maya.mel as mel

        mel.eval("FBXExportInstances -v true")
        mel.eval("FBXExportSmoothingGroups -v true")
        FbxUtils.reset_export()
        self.assertFalse(mel.eval("FBXExportInstances -q"))
        self.assertFalse(mel.eval("FBXExportSmoothingGroups -q"))

    def test_reset_export_is_idempotent(self):
        """Called on an already-clean session it must still be a no-op, since
        the caller cannot know whether anything poisoned the state."""
        FbxUtils.reset_export()
        FbxUtils.reset_export()

    def test_reset_import_keeps_animation_takes(self):
        """``FBXResetImport``'s Maya-2025 factory state selects the "No
        Animation" import take (``Import|IncludeGrp|Animation|ExtraGrp|Take``,
        probed 2026-08-14) — every later raw ``cmds.file(i=True)`` FBX import
        then silently drops its animCurves while the attrs themselves land.
        ``reset_import`` must repair the selector, or any ``import_scene``
        call poisons the whole session's raw imports (the mechanism behind a
        cross-module keyed-curve round-trip failure)."""
        cube = cmds.polyCube(name="anim_take_cube")[0]
        cmds.setKeyframe(f"{cube}.translateX", t=1, v=0)
        cmds.setKeyframe(f"{cube}.translateX", t=10, v=5)
        out = os.path.join(self.tempdir, "anim_take.fbx")
        FbxUtils.export(out, objects=[cube], selection_only=True)

        cmds.file(new=True, force=True)
        FbxUtils.reset_import()  # must leave animation import enabled
        cmds.file(out, i=True, type="FBX", ignoreVersion=True)
        self.assertEqual(
            cmds.keyframe(f"{cube}.translateX", q=True, keyframeCount=True), 2
        )

    def _export_takeless(self, name: str) -> str:
        """Export *name* as a static FBX with NO animation takes.

        ``FBXExportBakeComplexAnimation`` etc. still leave the exporter
        writing a default "Take 001"; only the ``Animation`` include group
        yields a truly takeless file (the shape every static-asset export
        from a preset with animation disabled has). The exporter property is
        sticky, so it is restored afterward.
        """
        import maya.mel as mel

        out = os.path.join(self.tempdir, f"{name}.fbx")
        mel.eval("FBXProperty Export|IncludeGrp|Animation -v false")
        try:
            FbxUtils.export(out, objects=[name], selection_only=True)
        finally:
            mel.eval("FBXProperty Export|IncludeGrp|Animation -v true")
        # Prove the fixture is what the test needs: zero takes.
        mel.eval('FBXRead -f "{}"'.format(out.replace("\\", "/")))
        try:
            self.assertEqual(mel.eval("FBXGetTakeCount"), 0)
        finally:
            mel.eval("FBXClose")
        return out

    def test_import_scene_takeless_fbx(self):
        """A takeless FBX (any static-asset export) must still import.

        Regression (2026-08-17): ``reset_import`` re-selected the animation
        take by index (``FBXImportSetTake -ti 1``) to undo the factory "No
        Animation" state, but a fixed index is a hard requirement at import
        time — a file with zero takes aborts with ``FBXImport error: take
        not found`` and ``cmds.file`` returns NO nodes without raising, so
        every ``import_scene`` of a static FBX (the hierarchy-sync reference
        path, NamespaceSandbox) came back empty."""
        cube = cmds.polyCube(name="static_takeless_cube")[0]
        out = self._export_takeless(cube)
        cmds.file(new=True, force=True)

        new_nodes = FbxUtils.import_scene(out)
        self.assertTrue(new_nodes, "takeless FBX imported no nodes")
        self.assertTrue(cmds.objExists(cube))

    def test_reset_import_does_not_poison_takeless_raw_import(self):
        """Twin of the animation-take test: after ``reset_import`` a raw
        ``cmds.file(i=True)`` of a takeless FBX must import too — the take
        selector it leaves behind must fit ANY file, with or without takes."""
        cube = cmds.polyCube(name="static_raw_cube")[0]
        out = self._export_takeless(cube)
        cmds.file(new=True, force=True)

        FbxUtils.reset_import()
        cmds.file(out, i=True, type="FBX", ignoreVersion=True)
        self.assertTrue(cmds.objExists(cube), "takeless FBX dropped after reset_import")

    def test_reset_import_keeps_animation_of_multi_take_file(self):
        """With several takes, the selector ``reset_import`` leaves must
        still land animation (fresh-session parity: Maya imports the LAST
        take of the file, probed 2026-08-17 on Maya 2025 / FBX 2020.3.6)."""
        import maya.mel as mel

        cube = cmds.polyCube(name="multi_take_cube")[0]
        for t, v in ((1, 0), (10, 5), (20, 0), (30, -5)):
            cmds.setKeyframe(f"{cube}.translateX", t=t, v=v)
        out = os.path.join(self.tempdir, "multi_take.fbx")
        mel.eval('FBXExportSplitAnimationIntoTakes -v "TakeA" 1 10')
        mel.eval('FBXExportSplitAnimationIntoTakes -v "TakeB" 20 30')
        try:
            FbxUtils.export(out, objects=[cube], selection_only=True)
        finally:
            mel.eval("FBXExportSplitAnimationIntoTakes -c")
        cmds.file(new=True, force=True)

        FbxUtils.reset_import()
        cmds.file(out, i=True, type="FBX", ignoreVersion=True)
        times = cmds.keyframe(f"{cube}.translateX", q=True, timeChange=True) or []
        # Last take (TakeB, 20-30) — the same take a fresh session imports.
        self.assertEqual((min(times), max(times)), (20.0, 30.0), times)


class TestImportSceneSkinsAStretchedJoint(MayaTkTestCase):
    """A dual quaternion holds no scale, and no FBX states Maya's switch for it.

    Added: 2026-12-16 (a hose whose joints stretch, pulled into Blender and back,
    stood up to 9 cm off its own joints).
    """

    def points(self, mesh):
        return np.array(om.MFnMesh(om.MSelectionList().add(mesh).getDagPath(0)).getPoints(om.MSpace.kWorld))[:, :3]

    def test_a_dual_quaternion_skin_follows_its_joints_scale(self):
        cmds.select(clear=True)
        joints = [cmds.joint(name=f"limb_{i}", position=(0, 5 * i, 0)) for i in range(3)]
        limb = cmds.polyCylinder(name="limb", height=10, subdivisionsY=8, ch=False)[0]
        cmds.move(0, 5, 0, limb)
        cmds.makeIdentity(limb, apply=True)
        cluster = cmds.skinCluster(joints, limb, toSelectedBones=True)[0]
        cmds.setAttr(f"{cluster}.skinningMethod", 1)
        cmds.setAttr(f"{cluster}.dqsSupportNonRigid", 1)
        cmds.setAttr("limb_1.scale", 1.0, 1.4, 1.0)  # along the limb
        cmds.setAttr("limb_1.rotate", 0, 0, 50)
        want = self.points(limb)
        path = self.temp_path("stretched.fbx")
        FbxUtils.export(path, objects=["limb_0", limb], selection_only=True)
        cmds.file(new=True, force=True)
        FbxUtils.import_scene(path)
        self.assertLess(np.abs(self.points("limb") - want).max(), 1e-3)


class TestBakeRange(MayaTkTestCase):
    """``bake_range`` reads what the write will actually bake.

    Whoever describes the exported stack's ORIGIN needs this rather than
    ``playbackOptions``: the bake writes a key on every frame of the range, so
    its start is the stack's first key -- the frame a glTF converter rebases
    onto. Reading the playback range instead published an origin the file
    never had and slid every shot in a production deliverable by 33 frames.
    """

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.addCleanup(mel.eval, "FBXResetExport")

    def test_it_reports_the_bake_range_not_the_playback_range(self):
        cmds.playbackOptions(
            animationStartTime=0, animationEndTime=500, minTime=0, maxTime=500
        )
        mel.eval("FBXExportBakeComplexAnimation -v true")
        mel.eval("FBXExportBakeComplexStart -v 33")
        mel.eval("FBXExportBakeComplexEnd -v 1989")

        self.assertEqual(FbxUtils.bake_range(), (33.0, 1989.0))

    def test_the_bake_flag_is_parsed_not_truth_tested(self):
        """The plugin answers this query with a STRING, and every non-empty
        string is truthy in Python.

        ``bool(mel.eval("FBXExportBakeComplexAnimation -q"))`` therefore read
        as True even when baking was OFF, which made
        ``set_bake_animation_range``'s skip branch unreachable and made the
        take-apply capture restore a bake flag the user had turned off as ON.
        """
        mel.eval("FBXExportBakeComplexAnimation -v false")
        raw = mel.eval("FBXExportBakeComplexAnimation -q")
        self.assertTrue(bool(raw), "the trap: the raw answer is truthy")
        self.assertFalse(FbxUtils.baking_enabled())

        mel.eval("FBXExportBakeComplexAnimation -v true")
        self.assertTrue(FbxUtils.baking_enabled())

    def test_no_range_when_the_write_will_not_bake(self):
        """Without a bake the file carries the scene's own keys instead."""
        mel.eval("FBXExportBakeComplexAnimation -v false")

        self.assertIsNone(FbxUtils.bake_range())

    def test_it_reads_back_what_the_scene_setter_wrote(self):
        """The getter's counterpart, so the pair cannot drift apart."""
        cmds.playbackOptions(
            animationStartTime=12, animationEndTime=340, minTime=12, maxTime=340
        )
        mel.eval("FBXExportBakeComplexAnimation -v true")
        wrote = FbxUtils.set_bake_range_from_scene()

        self.assertEqual(FbxUtils.bake_range(), wrote)


class TestApplyTakesGuaranteesAnimation(MayaTkTestCase):
    """``apply_takes`` must make its own bake override MEAN something.

    Measured on a production assembly (2026-08-30): the panel's FBX preset
    (``game_export``) carries ``Export|IncludeGrp|Animation`` OFF, a preset
    bypasses the exporter's default-pinning entirely, and with that include
    group off the plugin writes ZERO AnimationStacks no matter what the bake
    flags say. So ``apply_takes`` configured 12 takes, logged that it had, and
    the 70 MB deliverable shipped with no animation while its own handoff
    declared 12 shots. Proven by export, not by reading the flag back: the
    flag being on is not the claim -- the file carrying takes is.
    """

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="fbx_takes_test_")
        self.cube = cmds.polyCube(name="TAKES_CUBE")[0]
        cmds.setKeyframe(f"{self.cube}.translateX", t=1, v=0)
        cmds.setKeyframe(f"{self.cube}.translateX", t=30, v=10)

    def tearDown(self):
        import maya.mel as mel

        FbxUtils.reset_takes()
        FbxUtils.set_animation_export(True)
        mel.eval("FBXExportSplitAnimationIntoTakes -c")
        for f in os.listdir(self.tempdir):
            try:
                os.remove(os.path.join(self.tempdir, f))
            except Exception:
                pass
        try:
            os.rmdir(self.tempdir)
        except Exception:
            pass
        super().tearDown()

    def _stacks(self, name):
        """AnimationStack count of an export of the keyed cube."""
        out = os.path.join(self.tempdir, f"{name}.fbx")
        cmds.select(self.cube, replace=True)
        with FbxUtils.embed_media_write_cwd():
            cmds.file(out, force=True, options="v=0;", type="FBX export", es=True)
        return open(out, "rb").read().count(b"AnimationStack")

    def test_a_preset_that_excludes_animation_cannot_void_the_declared_takes(self):
        """The production failure, end to end."""
        FbxUtils.set_animation_export(False)  # what the preset did
        self.assertEqual(self._stacks("before"), 0, "fixture is not the failing state")

        FbxUtils.apply_takes([{"name": "T1", "start": 1, "end": 10}])

        self.assertTrue(FbxUtils.animation_export_enabled())
        self.assertGreater(self._stacks("after"), 0, "takes still ship no animation")

    def test_the_users_setting_is_restored_afterwards(self):
        """It is sticky global state: the repair may not outlive the export."""
        FbxUtils.set_animation_export(False)
        FbxUtils.apply_takes([{"name": "T1", "start": 1, "end": 10}])
        self.assertTrue(FbxUtils.animation_export_enabled())

        FbxUtils.reset_takes()

        self.assertFalse(
            FbxUtils.animation_export_enabled(),
            "reset_takes left the include group flipped for every later export",
        )

    def test_an_export_that_already_includes_animation_is_left_alone(self):
        """No flip, no warning, and the user's ON stays ON through the restore."""
        FbxUtils.set_animation_export(True)
        FbxUtils.apply_takes([{"name": "T1", "start": 1, "end": 10}])
        FbxUtils.reset_takes()
        self.assertTrue(FbxUtils.animation_export_enabled())


class TestApplyTakesShipsEveryChannel(MayaTkTestCase):
    """Every declared take carries every animated channel across its window.

    Maya's ``FBXExportSplitAnimationIntoTakes`` restricts each curve to a
    take's window before writing it, so a curve with no key inside a take
    contributes NO channel to it -- the node plays its rest pose for that whole
    shot -- and a take's keys stop at its last in-window key rather than at its
    end. Unity plays those takes as the shot clips: measured in Unity 6000.3, a
    50-frame shot imported 40 frames long with two of its three nodes frozen,
    and the shot after it as a clip with no curves at all. Only the
    whole-timeline take was right. With every curve resampled
    (``FBXExportBakeResampleAnimation``) each take is an exact slice, which is
    what :meth:`FbxUtils.apply_takes` arms. Proven on the written file.
    """

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        self.artifacts = ptk.TempArtifacts("fbx_take_channels", policy="scoped")
        self.addCleanup(self.artifacts.cleanup)
        door = cmds.polyCube(name="DOOR")[0]
        cmds.setKeyframe(f"{door}.translateY", t=1, v=0)
        cmds.setKeyframe(f"{door}.translateY", t=100, v=5)
        # Keyed only inside A01, so A02 is where a lossy split shows.
        lift = cmds.polyCube(name="LIFT")[0]
        cmds.setKeyframe(f"{lift}.translateY", t=10, v=0)
        cmds.setKeyframe(f"{lift}.translateY", t=40, v=10)
        blinker = cmds.polyCube(name="BLINKER")[0]
        cmds.setKeyframe(f"{blinker}.visibility", t=20, v=1)
        cmds.setKeyframe(f"{blinker}.visibility", t=30, v=0)
        self.nodes = [door, lift, blinker]
        self.takes = [
            {"name": "A01", "start": 1, "end": 50},
            {"name": "A02", "start": 51, "end": 100},
        ]

    def tearDown(self):
        FbxUtils.reset_takes()
        super().tearDown()

    def _export(self, resample=True):
        path = os.path.join(self.artifacts.dir_path(), "takes.fbx")
        mel.eval("FBXExportInAscii -v false")  # read back by the binary reader
        FbxUtils.apply_takes(self.takes, resample=resample)
        cmds.select(self.nodes, replace=True)
        cmds.file(path, force=True, options="v=0;", type="FBX export", es=True)
        return ptk.FbxFile.load(path, decode_arrays=("KeyTime",), raw_payloads=False)

    def test_every_take_carries_every_channel_over_its_window(self):
        curves = self._export().take_curves()
        tick = ptk.FbxFile.TICKS_PER_SECOND / 24.0
        whole = set(curves["Take 001"])
        self.assertTrue(whole, "the whole-timeline take animates nothing")
        compared = 0
        for take in self.takes:
            name = take["name"]
            missing = sorted(whole - set(curves.get(name, {})))
            self.assertEqual(missing, [], f"{name} lost these channels to the split")
            for key, (first, last, count) in curves[name].items():
                self.assertEqual(
                    (round(first / tick), round(last / tick)),
                    (take["start"], take["end"]),
                    f"{name} {key} does not span the take",
                )
                compared += 1
        # 2 takes x (3 nodes' animated channels): nothing compared is no pass.
        self.assertGreaterEqual(compared, 2 * len(self.nodes))

    def test_drop_undeclared_takes_leaves_one_take_per_shot(self):
        """Maya writes ``Take 001`` beside the split; the scene's shots
        declare A01 and A02, so the file is left exactly those two takes,
        their curves intact. A scene with no shots keeps its file as written.
        Added: 2026-11-05
        """
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        path = self._export().path
        self.assertIn("Take 001", ptk.FbxFile.load(path, raw_payloads=False).take_names())
        self.assertIsNone(FbxUtils.drop_undeclared_takes(path), "no shots: as written")
        for take in self.takes:
            store.define_shot(take["name"], take["start"], take["end"])

        report = FbxUtils.drop_undeclared_takes(path)

        self.assertEqual(report["takes"], ["Take 001"])
        fbx = ptk.FbxFile.load(path, decode_arrays=("KeyTime",), raw_payloads=False)
        self.assertEqual(fbx.take_names(), ["A01", "A02"])
        self.assertTrue(all(fbx.take_curves().get(t["name"]) for t in self.takes))
        self.assertIsNone(FbxUtils.drop_undeclared_takes(path), "idempotent")

    def test_reset_takes_restores_the_resample_flag(self):
        """Sticky global state: the export's resample may not outlive it."""
        mel.eval("FBXExportBakeResampleAnimation -v false")
        FbxUtils.apply_takes(self.takes)
        self.assertTrue(FbxUtils.export_flag("FBXExportBakeResampleAnimation"))

        FbxUtils.reset_takes()

        self.assertFalse(
            FbxUtils.export_flag("FBXExportBakeResampleAnimation"),
            "reset_takes left Resample All on for every later export",
        )

    def test_resample_off_overrules_a_preset_that_resamples(self):
        """``resample=False`` is the write's decision, not a request: a loaded
        preset with Resample All on would keep it on. Off for the write -- the
        authored keys ship -- and the preset's ON back after it."""
        prior = FbxUtils.export_flag(FbxUtils.RESAMPLE_ALL)
        self.addCleanup(
            mel.eval, f"{FbxUtils.RESAMPLE_ALL} -v {'true' if prior else 'false'}"
        )
        mel.eval(f"{FbxUtils.RESAMPLE_ALL} -v true")  # what the preset did

        curves = self._export(resample=False).take_curves()["Take 001"]

        tick = ptk.FbxFile.TICKS_PER_SECOND / 24.0
        lift = [span[0] for key, span in curves.items() if key[0] == "LIFT"]
        self.assertTrue(lift, "the whole-timeline take does not animate LIFT")
        self.assertEqual(
            min(round(first / tick) for first in lift),
            10,
            "LIFT's curve was resampled from the bake range, not shipped as keyed",
        )
        FbxUtils.reset_takes()
        self.assertTrue(
            FbxUtils.export_flag(FbxUtils.RESAMPLE_ALL),
            "the preset's Resample All was not given back after the write",
        )


class TestSessionHookWarnsOfAnAsciiCarrier(MayaTkTestCase):
    """A File > Export writes in the format its dialog chose; the Scene
    Exporter's binary pin (``SceneExporter._pin_carrier_requirements``) never
    reaches it. Unity's ASCII FBX reader loses a carrier channel past ~6 KB,
    so a write in ASCII that states records is warned about, not overruled."""

    LOGGER = "mayatk.env_utils.fbx_utils"

    def setUp(self):
        super().setUp()
        from mayatk.node_utils.data_nodes import DataNodes

        self.data_nodes = DataNodes
        FbxUtils.load_plugin()
        ascii_ = FbxUtils.export_flag("FBXExportInAscii")
        self.addCleanup(
            mel.eval, f"FBXExportInAscii -v {'true' if ascii_ else 'false'}"
        )
        self.addCleanup(FbxUtils.reset_takes)

    def _before_export(self, ascii_):
        mel.eval(f"FBXExportInAscii -v {'true' if ascii_ else 'false'}")
        # Called alone, the hook reads the scope of whatever export ran last.
        with patch.object(FbxUtils, "_raw_export_scope", return_value=None):
            FbxUtils._on_before_export()
        self.addCleanup(FbxUtils._unstage_raw_export)

    def test_an_ascii_write_that_states_records_is_warned(self):
        ptk.SceneRecords.AUDIO.save(self.data_nodes, {"cues": []})
        with self.assertLogs(self.LOGGER, "WARNING") as logs:
            self._before_export(ascii_=True)
        said = " ".join(logs.output)
        for word in ("ASCII", self.data_nodes.EXPORT, "Unity", "binary"):
            self.assertIn(word, said)

    def test_a_binary_write_says_nothing(self):
        ptk.SceneRecords.AUDIO.save(self.data_nodes, {"cues": []})
        with self.assertNoLogs(self.LOGGER, "WARNING"):
            self._before_export(ascii_=False)


class _TakeFilesCase(MayaTkTestCase):
    """FBX files whose animation Maya's own exporter splits across takes.

    Each is written as the Scene Exporter writes one -- ``FbxUtils.apply_takes``
    then ``FbxUtils.export`` -- and a deliverable is that file less its
    whole-timeline take (``ptk.FbxMedia.drop_takes``, what
    ``FbxUtils.drop_undeclared_takes`` does to it after every export).
    """

    #: A cube's translateX keys; Maya's default (spline) tangents.
    KEYS = ((1, 0.0), (10, 5.0), (40, -3.0), (60, 8.0), (90, 2.0), (100, 10.0))
    EARLY_LATE = (
        {"name": "early", "start": 1, "end": 30},
        {"name": "late", "start": 50, "end": 70},
    )
    TEXTURE = os.path.join(
        os.path.dirname(__file__), "test_assets", "model_BaseColor.png"
    )
    LOGGER = "mayatk.env_utils.fbx_utils"

    def setUp(self):
        super().setUp()
        FbxUtils.load_plugin()
        ascii_ = FbxUtils.export_flag("FBXExportInAscii")
        self.addCleanup(
            mel.eval, f"FBXExportInAscii -v {'true' if ascii_ else 'false'}"
        )
        mel.eval("FBXExportInAscii -v false")
        embed = FbxUtils.export_flag("FBXExportEmbeddedTextures")  # sticky
        self.addCleanup(
            mel.eval, f"FBXExportEmbeddedTextures -v {'true' if embed else 'false'}"
        )
        self.artifacts = ptk.TempArtifacts("fbx_import_takes", policy="scoped")
        self.addCleanup(self.artifacts.cleanup)
        self.folder = self.artifacts.dir_path()

    def tearDown(self):
        FbxUtils.reset_takes()
        super().tearDown()

    def _cube(self, name="CUBE", keys=KEYS):
        cube = cmds.polyCube(name=name)[0]
        for t, v in keys:
            cmds.setKeyframe(f"{cube}.translateX", t=t, v=v)
        return cube

    def _write(
        self,
        name,
        nodes,
        takes,
        resample=True,
        drop=("Take 001",),
        folder=None,
        **options,
    ):
        path = os.path.join(folder or self.folder, f"{name}.fbx")
        FbxUtils.apply_takes(takes, resample=resample)
        try:
            FbxUtils.export(path, objects=nodes, options=options or None)
        finally:
            FbxUtils.reset_takes()
        if drop:
            ptk.FbxMedia.drop_takes(path, names=list(drop))
        return path

    @staticmethod
    def _sample(plug, frames):
        return {f: cmds.getAttr(plug, time=f) for f in frames}

    @staticmethod
    def _keys(plug):
        return cmds.keyframe(plug, query=True, timeChange=True) or []

    @staticmethod
    def _curve_keys(curve_or_plug):
        times = cmds.keyframe(curve_or_plug, query=True, timeChange=True) or []
        values = cmds.keyframe(curve_or_plug, query=True, valueChange=True) or []
        return [(round(t, 4), round(v, 4)) for t, v in zip(times, values)]

    def _assert_plays(self, plug, expected, tolerance=1e-3):
        self.assertTrue(expected, "nothing sampled is no pass")
        wrong = {}
        for frame, value in expected.items():
            got = cmds.getAttr(plug, time=frame)
            if abs(got - value) > tolerance:
                wrong[frame] = (value, got)
        self.assertEqual(
            wrong, {}, f"{plug}: {len(wrong)} of {len(expected)} frames off the source"
        )

    @staticmethod
    def _textured_cube(texture, name="TEX_CUBE"):
        cube = cmds.polyCube(name=name)[0]
        for t, v in ((1, 0.0), (10, 5.0), (40, -3.0), (60, 8.0)):
            cmds.setKeyframe(f"{cube}.translateX", t=t, v=v)
        shader = cmds.shadingNode("lambert", asShader=True, name="texMat")
        tex = cmds.shadingNode("file", asTexture=True, name="texFile")
        cmds.setAttr(f"{tex}.fileTextureName", texture, type="string")
        cmds.connectAttr(f"{tex}.outColor", f"{shader}.color")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="texSG")
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader")
        cmds.sets(cube, edit=True, forceElement=sg)
        return cube

    @staticmethod
    def _texture_paths():
        return [
            os.path.normcase(os.path.normpath(cmds.getAttr(f"{n}.fileTextureName")))
            for n in cmds.ls(type="file")
        ]


class TestImportSceneImportsEveryTake(_TakeFilesCase):
    """``import_scene`` lands ALL of a multi-take file's animation.

    Maya plays the one take ``FBXImportSetTake`` names (``reset_import``'s
    ``-1``: the LAST), so a Shots Only file imported its last shot alone -- a
    cube keyed 1-100 and split 1-30 / 50-70 came back as 21 keys, 50-70 -- and
    a file whose whole timeline is its FIRST take (Maya's ``Take 001``, a
    Blender push's scene stack) imported one slice of it. No importer flag
    merges takes. ``ptk.FbxFile.take_layout`` sorts them: a covering take is
    imported alone, takes that agree are merged into one
    (``ptk.FbxMedia.merge_takes``, written to a scoped copy), and a take that
    disagrees is parked in Key Stash (:class:`TestImportSceneParksAConflictingTake`).
    """

    def test_a_shots_only_file_imports_every_shot(self):
        cube = self._cube()
        expected = self._sample(f"{cube}.translateX", [*range(1, 31), *range(50, 71)])
        path = self._write("shots", [cube], self.EARLY_LATE)
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(path)

        self._assert_plays("CUBE.translateX", expected)
        self.assertEqual(len(self._keys("CUBE.translateX")), 51)

    def test_a_seam_two_shots_share_is_imported_once(self):
        cube = self._cube()
        expected = self._sample(f"{cube}.translateX", range(1, 61))
        takes = (
            {"name": "early", "start": 1, "end": 30},
            {"name": "late", "start": 30, "end": 60},
        )
        path = self._write("seam", [cube], takes)
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(path)

        self._assert_plays("CUBE.translateX", expected)
        self.assertEqual(len(self._keys("CUBE.translateX")), 60)

    def test_a_whole_timeline_take_is_imported_whole(self):
        """Maya writes ``Take 001`` first and its shot slices after it; the
        last take -- what a plain import plays -- is one slice. The authored
        keys past the shots (90, 100) are only in ``Take 001``."""
        cube = self._cube()
        expected = self._sample(f"{cube}.translateX", [*range(1, 71), 90, 100])
        path = self._write("both", [cube], self.EARLY_LATE, drop=())
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(path)

        self._assert_plays("CUBE.translateX", expected)
        self.assertIn(100.0, self._keys("CUBE.translateX"))

    def test_a_node_only_a_later_take_animates_keeps_its_keys(self):
        """Without Resample All a take carries only the curves keyed inside
        it, so each cube here is animated in ONE take: the merge re-wires the
        later take's curve onto the take it keeps."""
        early = self._cube("EARLY_CUBE", ((1, 0.0), (10, 5.0)))
        late = self._cube("LATE_CUBE", ((55, 0.0), (65, 4.0)))
        path = self._write("split", [early, late], self.EARLY_LATE, resample=False)
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(path)

        self.assertEqual(self._curve_keys("EARLY_CUBE.translateX"), [(1, 0), (10, 5)])
        self.assertEqual(self._curve_keys("LATE_CUBE.translateX"), [(55, 0), (65, 4)])

    def test_an_ascii_file_imports_its_covering_take(self):
        """pythontk reads binary FBX only, so an ASCII file is judged by the
        spans the importer itself reports: the take covering every other is
        imported, not the last slice."""
        cube = self._cube()
        expected = self._sample(f"{cube}.translateX", [*range(1, 71), 90, 100])
        mel.eval("FBXExportInAscii -v true")
        try:
            path = self._write("both_ascii", [cube], self.EARLY_LATE, drop=())
        finally:
            mel.eval("FBXExportInAscii -v false")
        self.assertFalse(ptk.FbxFile.is_fbx(path), "the fixture must be ASCII")
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(path)

        self._assert_plays("CUBE.translateX", expected)

    def test_the_take_selector_is_left_per_file(self):
        """The importer's take selector is sticky: the take an import pins
        would shape every later raw import. ``reset_import``'s per-file ``-1``
        must be back afterwards (pin: a raw import of a two-take file plays
        its last take, as a fresh session does)."""
        cube = self._cube()
        both = self._write("both", [cube], self.EARLY_LATE, drop=())
        shots = self._write("shots", [cube], self.EARLY_LATE)
        cmds.file(new=True, force=True)
        FbxUtils.import_scene(both)  # covered: its FIRST take is pinned
        cmds.file(new=True, force=True)

        cmds.file(shots, i=True, type="FBX", ignoreVersion=True)

        times = self._keys("CUBE.translateX")
        self.assertEqual((min(times), max(times)), (50.0, 70.0), times)


class TestImportSceneKeepsAMergedImportsFiles(_TakeFilesCase):
    """A merged file is imported from a scoped COPY, and Maya's FBX importer
    places and finds files relative to the file it reads: embedded media is
    extracted to ``<fbx folder>/<fbx name>.fbm`` and a texture whose recorded
    path is gone resolves its relative path against the FBX's folder
    (measured, Maya 2025: a copy elsewhere left the texture nodes on a folder
    that is deleted, or on the stale absolute path). The import of the copy
    must leave the scene as an import of the file itself does."""

    def test_embedded_media_lands_beside_the_source(self):
        cube = self._textured_cube(self.TEXTURE)
        src = os.path.join(self.folder, "src")
        os.makedirs(src)
        path = self._write(
            "textured",
            [cube],
            self.EARLY_LATE,
            folder=src,
            FBXExportEmbeddedTextures=True,
        )
        self.assertTrue(ptk.FbxMedia.embedded(path), "the fixture must embed")
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(path)

        expected = os.path.join(src, "textured.fbm", os.path.basename(self.TEXTURE))
        self.assertEqual(self._texture_paths(), [os.path.normcase(expected)])
        self.assertTrue(os.path.isfile(expected))

    def test_ctrl_z_after_the_import_finds_nothing_to_unpick(self):
        """Maya's FBX import clears the undo queue and cannot be undone, so the
        repointing recorded after it was a Ctrl+Z that sent each texture back to
        the deleted copy's folder."""
        cube = self._textured_cube(self.TEXTURE)
        src = os.path.join(self.folder, "src")
        os.makedirs(src)
        path = self._write(
            "textured",
            [cube],
            self.EARLY_LATE,
            folder=src,
            FBXExportEmbeddedTextures=True,
        )
        cmds.file(new=True, force=True)
        prior = cmds.undoInfo(q=True, state=True)
        cmds.undoInfo(state=True, infinity=True)
        self.addCleanup(cmds.undoInfo, state=prior)

        FbxUtils.import_scene(path)
        landed = self._texture_paths()

        with self.assertRaises(RuntimeError):  # There are no more commands to undo.
            cmds.undo()
        self.assertEqual(self._texture_paths(), landed)

    def test_media_that_cannot_land_beside_the_source_goes_to_the_project(self):
        """A read-only delivery folder: the media went to a temp folder the
        sweep reclaims, and a saved scene's file nodes named it (TEMP-REF,
        file-handling audit 2026-10-13). It goes to the open scene's project,
        ``<sourceimages>/<source stem>`` -- the one folder a source's media
        takes (``FbxUtils._source_media_dir``)."""
        from unittest import mock

        from mayatk.node_utils.data_nodes import DataNodes

        cube = self._textured_cube(self.TEXTURE)
        src = os.path.join(self.folder, "src")
        os.makedirs(src)
        path = self._write(
            "textured",
            [cube],
            self.EARLY_LATE,
            folder=src,
            FBXExportEmbeddedTextures=True,
        )
        # A FILE where the media folder would go: it cannot be written there.
        with open(os.path.join(src, "textured.fbm"), "w") as fh:
            fh.write("in the way")
        project = os.path.join(self.folder, "project")
        os.makedirs(project)
        cmds.file(new=True, force=True)

        with mock.patch.object(
            DataNodes, "scene_workspace", return_value=ptk.Workspace.load(project)
        ):
            FbxUtils.import_scene(path)

        expected = os.path.join(
            project, "sourceimages", "textured", os.path.basename(self.TEXTURE)
        )
        self.assertEqual(self._texture_paths(), [os.path.normcase(expected)])
        self.assertTrue(os.path.isfile(expected))

    def test_a_relative_texture_resolves_against_the_source_folder(self):
        src = os.path.join(self.folder, "src")
        os.makedirs(os.path.join(src, "textures"))
        texture = os.path.join(src, "textures", "a.png")
        shutil.copy(self.TEXTURE, texture)
        cube = self._textured_cube(texture)
        self._write(
            "relative",
            [cube],
            self.EARLY_LATE,
            folder=src,
            FBXExportEmbeddedTextures=False,
        )
        moved = os.path.join(self.folder, "moved")
        # The recorded absolute path is gone; the relative one is not.
        shutil.move(src, moved)
        cmds.file(new=True, force=True)

        FbxUtils.import_scene(os.path.join(moved, "relative.fbx"))

        expected = os.path.join(moved, "textures", "a.png")
        self.assertEqual(self._texture_paths(), [os.path.normcase(expected)])


def _reset_key_stash():
    """Forget the active Key Stash AND its backend (``test_key_stash``'s reset)."""
    from mayatk.anim_utils.key_stash._key_stash import KeyStash

    backend = KeyStash._persistence
    if backend is not None and hasattr(backend, "remove_callbacks"):
        backend.remove_callbacks()
    KeyStash._active = None
    KeyStash.set_persistence(None)


class TestImportSceneParksAConflictingTake(_TakeFilesCase):
    """Takes that key the same channel over the same frames differently are
    alternatives -- a clip library -- and no single curve holds both. The
    file's current take plays; every other is parked WHOLE as a Key Stash
    clip named after it: export-inert, previewable, retrievable onto the
    imported objects.
    """

    def setUp(self):
        super().setUp()
        _reset_key_stash()
        self.addCleanup(_reset_key_stash)

    def _clip_library(self):
        """``walk`` and ``run`` keying CLIP.translateX over frames 1-30.

        Maya's exporter cannot write one -- every take it writes is a window
        of one timeline -- so ``run`` is keyed at 101-130, written without
        Resample All (two keys a take, stored uncompressed) and its times are
        moved onto 1-30 in place: same-size int64 swaps, every offset kept.
        """
        clip = cmds.polyCube(name="CLIP")[0]
        for t, v in ((1, 0.0), (30, 10.0), (101, 5.0), (130, -5.0)):
            cmds.setKeyframe(f"{clip}.translateX", t=t, v=v)
        cmds.keyTangent(
            f"{clip}.translateX", inTangentType="linear", outTangentType="linear"
        )
        takes = (
            {"name": "walk", "start": 1, "end": 30},
            {"name": "run", "start": 101, "end": 130},
        )
        path = self._write("clips", [clip], takes, resample=False)
        tick = ptk.FbxFile.TICKS_PER_SECOND // 24
        with open(path, "rb") as fh:
            data = fh.read()
        for old, new in ((101, 1), (130, 30)):
            old, new = struct.pack("<q", old * tick), struct.pack("<q", new * tick)
            self.assertTrue(data.count(old), "no key time to move")
            data = data.replace(old, new)
        with open(path, "wb") as fh:
            fh.write(data)
        layout = ptk.FbxFile.load(
            path, decode_arrays=ptk.FbxFile.CURVE_ARRAYS, raw_payloads=False
        ).take_layout()
        self.assertEqual(
            (layout["kind"], layout["live"], layout["stash"]),
            ("conflicted", ["walk"], ["run"]),
        )
        return path

    def _take_alone(self, path, index):
        """What the importer makes of take *index* on its own (the oracle)."""
        cmds.file(new=True, force=True)
        FbxUtils.reset_import()
        mel.eval("FBXImportMode -v add")
        mel.eval(f"FBXImportSetTake -ti {index}")
        try:
            cmds.file(path, i=True, type="FBX", ignoreVersion=True)
        finally:
            mel.eval("FBXImportSetTake -ti -1")
        keys = self._curve_keys("CLIP.translateX")
        cmds.file(new=True, force=True)
        _reset_key_stash()
        return keys

    def test_the_current_take_plays_and_the_other_is_parked_whole(self):
        from mayatk.anim_utils.key_stash._key_stash import KeyStash
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        path = self._clip_library()
        walk, run = self._take_alone(path, 1), self._take_alone(path, 2)
        self.assertEqual(len(run), 2)
        self.assertNotEqual(walk, run)

        FbxUtils.import_scene(path)

        self.assertEqual(self._curve_keys("CLIP.translateX"), walk)
        store = KeyStash.active()
        self.assertEqual([c.label for c in store.clips], ["run"])
        clip = store.clips[0]
        self.assertEqual(
            clip.metadata, {"source": "fbx", "path": "clips.fbx", "take": "run"}
        )
        parked = [BakeSessionStore.resolve_ref(rec["stash"]) for rec in clip.curves]
        self.assertEqual([self._curve_keys(n) for n in parked], [run])
        # The take's own import is gone: no namespace, no second cube.
        self.assertEqual(cmds.ls("CLIP*", type="transform"), ["CLIP"])
        self.assertEqual(
            [
                n
                for n in cmds.namespaceInfo(":", listOnlyNamespaces=True) or []
                if "take" in n.lower()
            ],
            [],
        )
        # The record names the live curve, as a stash of the live animation
        # would: the retrieve pastes onto it and leaves its name alone.
        live = cmds.listConnections("CLIP.translateX", source=True, type="animCurve")
        store.retrieve(clip.clip_id, mode="replace")
        self.assertEqual(self._curve_keys("CLIP.translateX"), run)
        self.assertEqual(
            cmds.listConnections("CLIP.translateX", source=True, type="animCurve"),
            live,
        )

    def test_a_failed_merge_plays_a_live_take_never_a_parked_one(self):
        """Bug: when the live takes could not be merged the import fell back
        to the importer's own pick, the file's LAST take -- here the one the
        layout parks -- so the alternative played live and was parked too.
        Fixed: 2026-10-12"""
        from unittest.mock import patch

        path = self._clip_library()
        walk = self._take_alone(path, 1)
        fbx, layout = FbxUtils._take_layout(path, logging.getLogger(__name__))
        layout = dict(layout, live=["walk", "walk_too"])  # two takes to merge
        with (
            patch.object(FbxUtils, "_take_layout", return_value=(fbx, layout)),
            patch.object(ptk.FbxMedia, "merge_takes", side_effect=ValueError("no")),
        ):
            FbxUtils.import_scene(path)

        self.assertEqual(self._curve_keys("CLIP.translateX"), walk)

    def test_an_import_that_opts_out_names_the_takes_it_left_out(self):
        """A sandbox import that is deleted afterwards (hierarchy sync's
        compare) must not write Key Stash records into the user's scene: it
        passes ``stash=False`` and is told what it did not get."""
        from mayatk.anim_utils.key_stash._key_stash import KeyStash

        path = self._clip_library()
        walk = self._take_alone(path, 1)

        logger = logging.getLogger("fbx_take_opt_out")  # the caller's own log
        with self.assertLogs(logger, "WARNING") as logs:
            FbxUtils.import_scene(path, stash=False, logger=logger)

        self.assertIn("'run'", " ".join(logs.output))
        self.assertEqual(self._curve_keys("CLIP.translateX"), walk)
        self.assertTrue(KeyStash.active().is_empty())


class TestNativeReadGap(_TakeFilesCase):
    """What Maya's OWN reader of a file misses that ``import_scene`` imports.

    A reference re-reads its file through the FBX plugin at every load, reload
    and scene open, and plays the ONE take the session's sticky
    ``FBXImportSetTake`` names -- never a merge. ``-1`` (the last take) is the
    selector a session keeps, so a file reads whole natively only when its last
    take is the one the import plays and nothing is parked; the Reference
    Manager bakes any other (BACKLOG 2026-10-10: a Shots Only reference played
    its last shot alone).
    """

    LOG = logging.getLogger(__name__)

    def test_a_file_its_last_take_reads_whole_has_no_gap(self):
        cube = self._cube()
        whole = {"name": "whole", "start": 1, "end": 100}
        cases = {
            "one take": self._write("single", [cube], (whole,)),
            "a cover listed last": self._write(
                "cover_last", [cube], (*self.EARLY_LATE, whole)
            ),
        }
        for case, path in cases.items():
            with self.subTest(case=case):
                self.assertIsNone(FbxUtils._native_read_gap(path, self.LOG))

    def test_a_file_no_one_take_reads_whole_names_what_is_missed(self):
        cube = self._cube()
        cases = {
            "merged": self._write("shots", [cube], self.EARLY_LATE),
            "covered": self._write("both", [cube], self.EARLY_LATE, drop=()),
        }
        for kind, path in cases.items():
            with self.subTest(kind=kind):
                gap = FbxUtils._native_read_gap(path, self.LOG)
                self.assertTrue(gap and gap.startswith(f"{kind}:"), gap)

    def test_a_parked_take_is_a_gap(self):
        path = TestImportSceneParksAConflictingTake._clip_library(self)

        gap = FbxUtils._native_read_gap(path, self.LOG)

        self.assertTrue(gap and gap.startswith("conflicted:"), gap)
        self.assertIn("'run'", gap)

    def test_an_ascii_file_is_judged_by_the_importer_s_own_spans(self):
        """pythontk reads binary FBX only, so an ASCII file is judged by the
        spans the importer reports: its whole-timeline take, listed FIRST, is
        not the last take a native read plays."""
        cube = self._cube()
        mel.eval("FBXExportInAscii -v true")
        try:
            path = self._write("both_ascii", [cube], self.EARLY_LATE, drop=())
        finally:
            mel.eval("FBXExportInAscii -v false")
        self.assertFalse(ptk.FbxFile.is_fbx(path), "the fixture must be ASCII")

        gap = FbxUtils._native_read_gap(path, self.LOG)

        self.assertIn("'Take 001'", gap or "")


class TestNativeReadMemo(_TakeFilesCase):
    """``_native_read`` reads a version of a file's takes once: a large FBX's
    take layout takes seconds (~19 s measured on a 133 MB, 13-take file), and
    every add, Open and ``reference_scene`` read it again."""

    LOG = logging.getLogger(__name__)

    def test_a_version_of_a_file_is_read_once(self):
        from unittest.mock import patch

        path = self._write("shots", [self._cube()], self.EARLY_LATE)
        real = ptk.FbxFile.load
        with patch.object(ptk.FbxFile, "load", side_effect=real) as load:
            first = FbxUtils._native_read(path, self.LOG)
            reads = load.call_count
            self.assertEqual(FbxUtils._native_read(path, self.LOG), first)
            self.assertEqual(load.call_count, reads, "an unchanged file was read again")
            stat = os.stat(path)  # a re-export: a new version of the file
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
            self.assertEqual(FbxUtils._native_read(path, self.LOG), first)
            self.assertGreater(load.call_count, reads, "a changed file was not read")
        self.assertTrue(first and first.startswith("merged:"), first)


class TestWritePlan(MayaTkTestCase):
    """``FbxUtils.write_plan`` -- THE plan of one write: bakes, why, over what,
    resampled -- and its application, the bake flag FIRST: any write of
    ``FBXExportBakeComplexAnimation`` (on, off, or the value it holds) resets
    the bake range to the scene's animation range (measured on Maya 2025 /
    FBX 2020.3.6), so a range set before the flag is lost.
    Added: 2026-10-17
    """

    def setUp(self):
        super().setUp()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)
        cmds.playbackOptions(min=5, max=60, ast=2, aet=310)

    def test_a_flag_write_resets_the_range_so_the_plan_writes_it_second(self):
        mel.eval("FBXExportBakeComplexAnimation -v true")
        mel.eval("FBXExportBakeComplexStart -v 7")
        mel.eval("FBXExportBakeComplexEnd -v 9")
        mel.eval("FBXExportBakeComplexAnimation -v true")
        self.assertEqual(FbxUtils.bake_range(), (2.0, 310.0), "the trap is gone?")

        FbxUtils.apply_write_plan(FbxUtils.write_plan(takes=(7, 9)))

        self.assertEqual(FbxUtils.bake_range(), (7.0, 9.0))
        self.assertTrue(FbxUtils.export_flag(FbxUtils.RESAMPLE_ALL))

    def test_the_settings_decide_when_the_writer_does_not(self):
        plan = FbxUtils.write_plan()
        self.assertFalse(plan.bakes)
        self.assertIsNone(plan.range)

        mel.eval("FBXExportBakeComplexAnimation -v true")
        mel.eval("FBXExportBakeComplexStart -v 11")
        mel.eval("FBXExportBakeComplexEnd -v 22")
        plan = FbxUtils.write_plan()
        self.assertEqual(
            (plan.bakes, plan.range, plan.resample_all), (True, (11.0, 22.0), False)
        )

    def test_a_split_bakes_over_at_least_its_takes(self):
        plan = FbxUtils.write_plan(bakes=False, takes=(11, 40), span=(1, 30))
        self.assertEqual(
            (plan.bakes, plan.range, plan.resample_all), (True, (1, 40), True)
        )
        self.assertFalse(
            FbxUtils.write_plan(takes=(11, 40), resample_all=False).resample_all
        )

    def test_the_planned_range_and_the_brackets_plan_are_gone(self):
        """``planned_bake_range`` and the bracket's ``plan=`` went when their
        window closed (retired 2026-11-08, due in 0.32.0): the name is gone,
        each bracket refuses the keyword before it opens, and a bracket opened
        without it -- every caller's -- warns nothing. Removed: 2026-12-08"""
        import warnings

        self.assertFalse(hasattr(FbxUtils, "planned_bake_range"))
        retired = FbxUtils.write_plan(bakes=False)
        with self.assertRaises(TypeError):
            FbxUtils.begin_export(plan=retired)
        with self.assertRaises(TypeError):
            with FbxUtils.export_prepared(plan=retired):
                pass
        self.assertEqual(FbxUtils._export_depth, 0, "a refused bracket opened")
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            with FbxUtils.export_prepared():
                self.assertEqual(FbxUtils._export_depth, 1)
        self.assertEqual(FbxUtils._export_depth, 0)


class TestOffsetsFolded(MayaTkTestCase):
    """An FBX write that does not bake ships each offsetParentMatrix folded into
    its node's own channels (``FbxUtils.offsets_folded``, inside
    ``FbxUtils.export``) -- a static node as plain values, no key -- and hands
    the scene back. Unfolded, the plug-in drops the offset: a static
    translate-3 offset shipped at world 0 (Maya 2025 / FBX 2020.3.6).
    Added: 2026-10-17
    """

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("fbx_offsets_folded", policy="scoped")
        self.addCleanup(store.cleanup)
        self.out = store.dir_path()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)

    def _offset_cube(self, name="offset_cube"):
        import math
        import maya.api.OpenMaya as om2

        cube = cmds.ls(cmds.polyCube(name=name)[0], long=True)[0]
        xform = om2.MTransformationMatrix()
        xform.setTranslation(om2.MVector(3, 0, 1), om2.MSpace.kTransform)
        xform.setRotation(om2.MEulerRotation(0, math.radians(30), 0))
        cmds.setAttr(
            f"{cube}.offsetParentMatrix", list(xform.asMatrix()), type="matrix"
        )
        return cube

    def test_an_unbaked_write_ships_a_static_offset_exactly_and_keyless(self):
        cube = self._offset_cube()
        world = cmds.getAttr(f"{cube}.worldMatrix[0]")
        offset = cmds.getAttr(f"{cube}.offsetParentMatrix")
        path = os.path.join(self.out, "static_offset.fbx")

        FbxUtils.export(path, [cube])

        self.assertEqual(cmds.getAttr(f"{cube}.offsetParentMatrix"), offset)
        cmds.file(new=True, force=True)
        cmds.file(path, i=True, type="FBX", ignoreVersion=True)
        (shipped,) = cmds.ls("offset_cube", long=True, type="transform")
        got = cmds.getAttr(f"{shipped}.worldMatrix[0]")
        self.assertLess(max(abs(a - b) for a, b in zip(world, got)), 1e-4)
        self.assertFalse(cmds.keyframe(shipped, query=True, keyframeCount=True))

    def test_a_write_that_bakes_folds_nothing(self):
        cube = self._offset_cube()
        offset = cmds.getAttr(f"{cube}.offsetParentMatrix")

        with FbxUtils.offsets_folded([cube], FbxUtils.write_plan(bakes=True)) as done:
            self.assertEqual(done, [])
            self.assertEqual(cmds.getAttr(f"{cube}.offsetParentMatrix"), offset)

    def test_the_fold_is_undone_when_the_write_raises(self):
        cube = self._offset_cube()
        offset = cmds.getAttr(f"{cube}.offsetParentMatrix")
        matrix = cmds.getAttr(f"{cube}.matrix")

        with self.assertRaises(RuntimeError):
            with FbxUtils.offsets_folded(
                [cube], FbxUtils.write_plan(bakes=False)
            ) as done:
                self.assertEqual(done, [cube])
                self.assertNotEqual(cmds.getAttr(f"{cube}.offsetParentMatrix"), offset)
                raise RuntimeError("the write failed")

        self.assertEqual(cmds.getAttr(f"{cube}.offsetParentMatrix"), offset)
        self.assertEqual(cmds.getAttr(f"{cube}.matrix"), matrix)

    def test_what_cannot_fold_is_named(self):
        """A locked channel cannot take the fold: the write ships that node
        displaced, and says so by name."""
        cube = self._offset_cube("locked_cube")
        cmds.setAttr(f"{cube}.rotateX", lock=True)

        with self.assertLogs("mayatk.env_utils.fbx_utils", level="WARNING") as caught:
            with FbxUtils.offsets_folded([cube], FbxUtils.write_plan(bakes=False)):
                pass

        (message,) = [m for m in caught.output if "offsetParentMatrix" in m]
        self.assertIn("locked_cube", message)
        self.assertIn("locked", message)

    def test_an_ancestor_the_write_carries_along_is_folded_too(self):
        """The plug-in writes the parent chain of what it is handed: a child
        exported alone ships its group, and the group's offset with it."""
        group = cmds.group(empty=True, name="offset_group")
        cmds.xform(group, translation=(3, 0, 1), rotation=(0, 30, 0))
        from mayatk.xform_utils._xform_utils import XformUtils

        XformUtils.freeze_to_opm([group])
        cube = cmds.polyCube(name="carried_cube")[0]
        cube = cmds.ls(cmds.parent(cube, group)[0], long=True)[0]
        cmds.setAttr(f"{cube}.translateY", 2)
        world = cmds.getAttr(f"{cube}.worldMatrix[0]")
        path = os.path.join(self.out, "carried.fbx")

        FbxUtils.export(path, [cube])

        cmds.file(new=True, force=True)
        cmds.file(path, i=True, type="FBX", ignoreVersion=True)
        (shipped,) = cmds.ls("carried_cube", long=True, type="transform")
        got = cmds.getAttr(f"{shipped}.worldMatrix[0]")
        self.assertLess(max(abs(a - b) for a, b in zip(world, got)), 1e-4)


class TestAWriteShipsTheMeshDrawn(MayaTkTestCase):
    """Maya's plug-in writes a node's first mesh shape. An edit's input is a hidden
    mesh that instancing or unparenting can leave before the drawn one, and the part
    shipped as it was before the edit. Fixed: 2026-12-07."""

    def test_history_listed_first_ships_the_drawn_mesh_and_is_put_back(self):
        part = cmds.polyCube(name="edited", constructionHistory=False)[0]
        cmds.polyExtrudeFacet(f"{part}.f[0]", localTranslateZ=1)
        child = cmds.parent(cmds.group(empty=True, name="held"), part)[0]
        drawn = cmds.listRelatives(part, shapes=True, noIntermediate=True)[0]
        cmds.reorder(f"{part}|{drawn}", back=True)
        order = cmds.listRelatives(part, children=True)
        self.assertNotEqual(order[0], drawn)
        points = cmds.polyEvaluate(drawn, vertex=True)
        store = ptk.TempArtifacts("fbx_drawn_mesh", policy="scoped")
        self.addCleanup(store.cleanup)
        path = FbxUtils.export(store.path(extension=".fbx"), objects=[part])
        self.assertEqual(cmds.listRelatives(part, children=True), order)
        self.assertIn(child, order)
        cmds.file(new=True, force=True)
        FbxUtils.import_scene(path)
        self.assertEqual(cmds.polyEvaluate("edited", vertex=True), points)

    def test_a_mesh_that_cannot_be_put_back_hides_neither_the_writes_error_nor_the_others(self):
        parts = []
        for name in ("edited_a", "edited_b"):
            part = cmds.polyCube(name=name, constructionHistory=False)[0]
            cmds.polyExtrudeFacet(f"{part}.f[0]", localTranslateZ=1)
            drawn = cmds.listRelatives(part, shapes=True, noIntermediate=True)[0]
            cmds.reorder(f"{part}|{drawn}", back=True)
            parts.append(part)
        order = cmds.listRelatives("edited_b", children=True)
        with self.assertRaisesRegex(RuntimeError, "the write's own"):
            with FbxUtils._drawn_meshes_first(parts):
                cmds.delete("edited_a")
                raise RuntimeError("the write's own")
        self.assertEqual(cmds.listRelatives("edited_b", children=True), order)


class TestAnInstanceShipsItsOwnMaterial(MayaTkTestCase):
    """Maya's plug-in finds an instance's material by the start of its path, so one
    whose name begins an earlier instance's of the same mesh (``bolt_10``, then
    ``bolt_1``) shipped in that one's, its own left out of the file. Fixed: 2026-12-15.
    """

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("fbx_instance_material", policy="scoped")
        self.addCleanup(store.cleanup)
        self.path = store.path(extension=".fbx")

    def _instances(self, *names):
        """One cube's instances in this order, each in a lambert of its own."""
        first = cmds.polyCube(name=names[0], constructionHistory=False)[0]
        made = [first] + [cmds.instance(first, name=name)[0] for name in names[1:]]
        for node in made:
            self._wear(node, f"{node}_mat")
        return made

    @staticmethod
    def _wear(members, material):
        cmds.shadingNode("lambert", asShader=True, name=material)
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{material}SG")
        cmds.connectAttr(f"{material}.outColor", f"{group}.surfaceShader")
        cmds.sets(members, edit=True, forceElement=group)

    def _worn(self, *objects):
        """``{model: its materials}`` in the file a write of *objects* makes."""
        FbxUtils.export(self.path, objects=list(objects))
        fbx = ptk.FbxFile.load(self.path)
        named = {r["props"][0]: (r["name"], fbx.object_name(r)) for r in fbx.iter_objects()}
        worn = {}
        for _kind, child, parent, _prop in fbx.connections():
            if named.get(child, ("",))[0] == "Material":
                worn.setdefault(named[parent][1], []).append(named[child][1])
        return {model: sorted(materials) for model, materials in worn.items()}

    def test_each_ships_its_own_whatever_the_order_and_the_scene_is_put_back(self):
        for names in (
            ("bolt_10", "bolt_1"),
            ("bolt_11", "bolt_10", "bolt_1"),
            ("bolt_100", "bolt_1", "bolt_10", "nut"),
        ):
            with self.subTest(names):
                cmds.file(new=True, force=True)
                cmds.group([*self._instances(*names), cmds.group(empty=True, name="last")], name="bolts")
                order = cmds.listRelatives("bolts", children=True)
                self.assertEqual(self._worn("bolts"), {name: [f"{name}_mat"] for name in names})
                self.assertEqual(cmds.listRelatives("bolts", children=True), order)
                self.assertEqual(cmds.listSets(object="bolts|bolt_1", extendToShape=True), ["bolt_1_matSG"])

    def test_at_the_top_of_the_scene_with_only_one_of_them_handed_over(self):
        """The plug-in ships every instance of a mesh it is handed one of."""
        self._instances("bolt_10", "bolt_1")
        order = cmds.ls(assemblies=True)
        self.assertEqual(self._worn("bolt_1"), {"bolt_1": ["bolt_1_mat"], "bolt_10": ["bolt_10_mat"]})
        self.assertEqual(cmds.ls(assemblies=True), order)

    def test_where_the_longer_name_is_a_group_holding_the_other(self):
        first, second = self._instances("inner", "bolt")
        cmds.group(first, name="bolts")
        cmds.reorder(second, back=True)
        cmds.group(["bolts", second], name="rig")
        self.assertEqual(self._worn("rig"), {"inner": ["inner_mat"], "bolt": ["bolt_mat"]})

    def test_the_materials_of_its_faces(self):
        self._instances("bolt_10", "bolt_1")
        self._wear(["bolt_1.f[0:2]"], "faces_mat")
        self.assertEqual(
            self._worn("bolt_10", "bolt_1"), {"bolt_10": ["bolt_10_mat"], "bolt_1": ["bolt_1_mat", "faces_mat"]}
        )

    def test_instances_in_one_material_are_left_where_they_stand(self):
        first = cmds.polyCube(name="bolt_10", constructionHistory=False)[0]
        cmds.instance(first, name="bolt_1")
        order = cmds.ls(assemblies=True)
        with FbxUtils._instances_told_apart([first]):
            self.assertEqual(cmds.ls(assemblies=True), order)


class TestAShotlessTakeDeclaresWhatItHolds(MayaTkTestCase):
    """A file with no shots ships Maya's one take, and the writer declares its
    window (``LocalTime``) as the playback range while the take holds the keys
    of what it ships, widened by the range a resampling write bakes. Unity's
    model importer cuts its default clip by that window: measured in Unity
    6000.3 (2026-11-05), keys 0-100 under a 20-80 playback range imported as a
    clip of frames 20-80 (``TakeInfo.bakeStartTime``) while the GLB, converted
    from the keys, ran 0-100 -- two readers, one file, two clips. Every write
    now declares the take over exactly what it holds, as Blender's does:
    measured off the written file and fitted there
    (``FbxUtils.drop_undeclared_takes`` -> ``ptk.FbxMedia.fit_take_windows``),
    the scene's playback range never moved. Added: 2026-11-05
    """

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("fbx_shotless_take", policy="scoped")
        self.addCleanup(store.cleanup)
        self.out = store.dir_path()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)
        cmds.currentUnit(time="film")
        self.cube = cmds.polyCube(name="held_cube")[0]
        cmds.setKeyframe(self.cube, attribute="translateX", time=0, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=100, value=10)
        cmds.playbackOptions(animationStartTime=20, animationEndTime=80, min=20, max=80)

    def _frames(self, path):
        fbx = ptk.FbxFile.load(path, raw_payloads=False, span_arrays=("KeyTime",))
        def frames(spans):
            return {k: tuple(round(t * 24, 3) for t in v) for k, v in spans.items()}

        return frames(fbx.take_windows()), frames(fbx.take_spans())

    def _playback(self):
        return tuple(
            cmds.playbackOptions(q=True, **{flag: True})
            for flag in ("min", "max", "animationStartTime", "animationEndTime")
        )

    def test_a_write_that_ships_the_keys_declares_their_extent(self):
        path = FbxUtils.export(os.path.join(self.out, "keys.fbx"), [self.cube])
        windows, spans = self._frames(path)
        self.assertEqual(spans, {"Take 001": (0.0, 100.0)}, "the take holds the keys")
        self.assertEqual(windows, spans, "and declares what it holds, not the playback range")
        self.assertEqual(self._playback(), (20.0, 80.0, 20.0, 80.0), "the scene's range is never moved")

    def test_a_resampled_bake_past_the_keys_declares_the_bake(self):
        plan = FbxUtils.write_plan(bakes=True, span=(-10.0, 120.0), resample_all=True)
        FbxUtils.apply_write_plan(plan)
        path = FbxUtils.export(os.path.join(self.out, "bake.fbx"), [self.cube], plan=plan)
        windows, spans = self._frames(path)
        self.assertEqual(spans, {"Take 001": (-10.0, 120.0)})
        self.assertEqual(windows, spans)
        self.assertEqual(self._playback(), (20.0, 80.0, 20.0, 80.0))

    def test_a_write_of_shots_keeps_their_windows(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("ShotA", 10, 40, objects=[self.cube])
        FbxUtils.apply_takes_from_node()
        self.addCleanup(FbxUtils.reset_takes)
        path = FbxUtils.export(os.path.join(self.out, "shots.fbx"), [self.cube])
        windows, _spans = self._frames(path)
        self.assertEqual(windows.get("ShotA"), (10.0, 40.0), "a shot's take is its own window")


class TestWriteExportPreset(QuickTestCase):
    """``FbxUtils.write_export_preset``: a preset of ours is the plug-in's own
    factory preset with its switches set, written on this machine from this
    plug-in (the plug-in has no command that saves one). Measured 2026-12-12,
    Maya 2025 / FBX 2020.3.6: loaded over a session another writer left Z-up,
    triangulated and ASCII with no cameras, the file put each flag read back
    to its factory value and its own switches on."""

    SWITCHES = {"Instances": True, "SmoothingGroups": True, "EmbedTexture": True}

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("fbx_write_preset", policy="scoped")
        self.addCleanup(store.cleanup)
        self.path = os.path.join(store.dir_path(), "made", "ours.fbxexportpreset")
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)

    def test_the_preset_loads_to_the_factory_state_with_its_switches_on(self):
        self.assertTrue(FbxUtils.write_export_preset(self.path, self.SWITCHES))
        factory = {
            flag: mel.eval(f"{flag} -q")
            for flag in ("FBXExportCameras", "FBXExportLights", "FBXExportTriangulate")
        }
        for left in (
            "FBXExportInstances -v false",
            "FBXExportUpAxis z",
            "FBXExportTriangulate -v true",
            "FBXExportInAscii -v true",
            "FBXExportCameras -v false",
        ):
            mel.eval(left)

        FbxUtils.load_preset(self.path)

        for flag in (
            "FBXExportInstances",
            "FBXExportSmoothingGroups",
            "FBXExportEmbeddedTextures",
        ):
            self.assertTrue(mel.eval(f"{flag} -q"), flag)
        self.assertEqual(mel.eval("FBXExportUpAxis -q"), "y")
        self.assertFalse(mel.eval("FBXExportInAscii -q"))
        for flag, value in factory.items():
            self.assertEqual(mel.eval(f"{flag} -q"), value, flag)

    def test_a_switch_can_be_turned_off_as_well(self):
        self.assertTrue(FbxUtils.write_export_preset(self.path, {"Camera": False}))
        FbxUtils.load_preset(self.path)
        self.assertFalse(mel.eval("FBXExportCameras -q"))

    def test_a_switch_the_factory_preset_does_not_state_writes_nothing(self):
        self.assertFalse(
            FbxUtils.write_export_preset(self.path, {"NoSuchSwitch": True})
        )
        self.assertFalse(os.path.exists(self.path))

    def test_the_presets_folder_is_the_plug_in_versions_export_one(self):
        """Where the plug-in's own editor lists a version's export presets,
        under ``FBX/Presets`` of Maya's user app directory."""
        version = cmds.pluginInfo("fbxmaya", query=True, version=True)
        self.assertEqual(
            FbxUtils.export_preset_subdir(), os.path.join(version, "export")
        )


class TestNonInheritingWrite(MayaTkTestCase):
    """FBX has no "do not inherit": Maya's writer ships a node with
    ``inheritsTransform`` off as though it inherited -- a baking write keys its
    WORLD matrix as its local, a plain one its TRS alone -- so it lands its
    parent's world away. Measured 2026-10-17 through the shared write the
    Unity, Blender and WebXR hand-offs use: a pinned, locked cube under an
    animated module 121.6 cm off baked and 98.7 plain, a pinned skin 160.8 and
    105.4. Every FBX write re-anchors such a node under its parent, inheriting,
    for the write only (``FbxUtils.offsets_folded`` ->
    ``SmartBake.fold_offsets``), and hands the scene back.
    Added: 2026-10-17
    """

    FRAMES = (1, 9, 16, 24)
    LOCKED = tuple(f"{a}{x}" for a in ("translate", "rotate", "scale") for x in "XYZ")

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("fbx_non_inheriting", policy="scoped")
        self.addCleanup(store.cleanup)
        self.out = store.dir_path()
        FbxUtils.reset_export()
        self.addCleanup(FbxUtils.reset_export)

    def _pinned(self, animated=True, skinned=False, parent_scale=None):
        """A module group and a cube pinned under it
        (``Matrices.pin_world_matrix``), every t/r/s locked; *skinned* adds a
        tube pinned beside a joint chain that rides the module. The module
        moves AFTER the pin -- keyed, or once -- so even a static one holds the
        cube away from where its parent would put it. Returns
        ``(module, cube, tube or None)``."""
        from mayatk.xform_utils.matrices import Matrices

        cmds.playbackOptions(min=1, max=24, animationStartTime=1, animationEndTime=24)
        cmds.currentTime(1)
        root = cmds.group(empty=True, name="module_GRP")
        cmds.xform(root, translation=(20, 4, 0), rotation=(0, 10, 0))
        cube = cmds.polyCube(name="PIN_CUBE")[0]
        cube = cmds.ls(cmds.parent(cube, root)[0], long=True)[0]
        cmds.xform(cube, translation=(3, 2, 1), rotation=(0, 20, 0))
        self.assertTrue(Matrices.pin_world_matrix(cube))
        tube = None
        if skinned:
            tube = cmds.polyCylinder(
                name="LOOM", axis=(1, 0, 0), height=20, radius=1, subdivisionsHeight=10
            )[0]
            tube = cmds.ls(cmds.parent(tube, root)[0], long=True)[0]
            cmds.xform(tube, translation=(0, 5, 0), rotation=(0, -90, 0))
            matrix = cmds.xform(tube, query=True, worldSpace=True, matrix=True)
            rig = cmds.group(empty=True, name="rig_GRP", parent=root)
            cmds.select(rig)
            joints = [
                cmds.joint(
                    name=f"loom_jnt_{i + 1}",
                    position=[matrix[12 + k] + matrix[k] * along for k in range(3)],
                )
                for i, along in enumerate((-10, 0, 10))
            ]
            cmds.select(clear=True)
            self.assertTrue(Matrices.pin_world_matrix(tube))
            cmds.skinCluster(joints, tube, toSelectedBones=True)
            cmds.setKeyframe(joints[1], attribute="rotateZ", time=1, value=0)
            cmds.setKeyframe(joints[1], attribute="rotateZ", time=24, value=40)
        if animated:
            for attr, (first, last) in (
                ("translateX", (50, 150)),
                ("translateY", (10, 10)),
                ("rotateY", (30, 75)),
            ):
                cmds.setKeyframe(root, attribute=attr, time=1, value=first)
                cmds.setKeyframe(root, attribute=attr, time=24, value=last)
        else:
            cmds.xform(root, translation=(50, 10, 0), rotation=(0, 30, 0))
        if parent_scale:
            cmds.xform(root, scale=parent_scale)
        for node in [cube] + ([tube] if tube else []):
            for attr in self.LOCKED:
                cmds.setAttr(f"{node}.{attr}", lock=True)
        return cmds.ls(root, long=True)[0], cube, tube

    def _points(self, node):
        out = []
        for frame in self.FRAMES:
            cmds.currentTime(frame)
            out.append(
                cmds.xform(
                    f"{node}.vtx[*]", query=True, worldSpace=True, translation=True
                )
            )
        cmds.currentTime(1)
        return out

    def _point_miss(self, source, shipped):
        worst = 0.0
        for a, b in zip(source, shipped):
            self.assertEqual(len(a), len(b), "the shipped mesh lost vertices")
            for i in range(0, len(a), 3):
                worst = max(
                    worst, sum((a[i + k] - b[i + k]) ** 2 for k in range(3)) ** 0.5
                )
        return worst

    def _state(self, nodes):
        """Everything the write may touch, to the bit: inheritance, offset and
        its input, every t/r/s value, lock and curve, the node set, the frame."""
        state = {"nodes": sorted(cmds.ls(long=True)), "time": cmds.currentTime(q=True)}
        for node in nodes:
            state[node] = {
                "inherits": cmds.getAttr(f"{node}.inheritsTransform"),
                "opm": cmds.getAttr(f"{node}.offsetParentMatrix"),
                "opm_in": cmds.listConnections(
                    f"{node}.offsetParentMatrix", source=True, destination=False
                ),
                "shear": cmds.getAttr(f"{node}.shear"),
            }
            for attr in self.LOCKED:
                plug = f"{node}.{attr}"
                state[node][attr] = (
                    cmds.getAttr(plug),
                    cmds.getAttr(plug, lock=True),
                    cmds.listConnections(plug, source=True, destination=False),
                )
        return state

    def _write(self, root, name, bakes):
        path = os.path.join(self.out, f"{name}.fbx")
        FbxUtils.reset_export()
        plan = FbxUtils.write_plan(bakes=bakes, span=(1, 24))
        FbxUtils.apply_write_plan(plan)
        FbxUtils.export(path, [root], plan=plan)
        return path, plan

    def _reimport(self, path, *leaves):
        cmds.file(new=True, force=True)
        FbxUtils.import_scene(path)
        return [cmds.ls(leaf, long=True, type="transform")[0] for leaf in leaves]

    def test_a_pinned_node_ships_where_maya_draws_it_through_either_write(self):
        """A pinned, locked cube and a pinned skin under an animated module
        re-import where Maya draws them at every frame, through a baking write
        and a plain one -- and the scene is handed back to the bit."""
        for bakes in (True, False):
            with self.subTest(bakes=bakes):
                cmds.file(new=True, force=True)
                root, cube, tube = self._pinned(skinned=True)
                motion = AnimUtils.get_motion_check(cube, frames=self.FRAMES)
                points = self._points(tube)
                state = self._state([cube, tube])

                path, _ = self._write(root, f"pinned_{int(bakes)}", bakes)

                self.assertEqual(self._state([cube, tube]), state)
                cube, tube = self._reimport(path, "PIN_CUBE", "LOOM")
                self.assertMoves(motion, cube)
                self.assertLess(self._point_miss(points, self._points(tube)), 1e-3)

    def test_a_static_pinned_node_ships_static(self):
        """Nothing moves: the write sets plain values, no key -- in the scene
        while it writes, and in the file a plain write leaves."""
        real = cmds.file
        for bakes in (True, False):
            with self.subTest(bakes=bakes):
                cmds.file(new=True, force=True)
                root, cube, _ = self._pinned(animated=False)
                world = cmds.getAttr(f"{cube}.worldMatrix[0]")
                seen = {}

                def spy(*args, **kwargs):
                    if kwargs.get("exportSelected"):
                        seen["inherits"] = cmds.getAttr(f"{cube}.inheritsTransform")
                        seen["keys"] = cmds.keyframe(
                            cube, query=True, keyframeCount=True
                        )
                    return real(*args, **kwargs)

                with patch.object(cmds, "file", side_effect=spy):
                    path, _ = self._write(root, f"static_{int(bakes)}", bakes)

                self.assertEqual(seen, {"inherits": True, "keys": 0})
                (cube,) = self._reimport(path, "PIN_CUBE")
                got = cmds.getAttr(f"{cube}.worldMatrix[0]")
                self.assertLess(max(abs(a - b) for a, b in zip(world, got)), 1e-3)
                if not bakes:
                    self.assertFalse(
                        cmds.keyframe(cube, query=True, keyframeCount=True)
                    )

    def test_a_static_pinned_skin_ships_where_maya_draws_it(self):
        """A static SKINNED node takes one key per channel, not plain values:
        Maya's FBX importer places an unanimated skinned mesh from its bind
        pose (its bind world relative to its parent's), so plain values --
        right in the file -- re-imported 30 cm off here, and 78.4 cm on four
        production wire looms whose module moved after the bind."""
        for bakes in (True, False):
            with self.subTest(bakes=bakes):
                cmds.file(new=True, force=True)
                root, cube, tube = self._pinned(animated=False, skinned=True)
                motion = AnimUtils.get_motion_check(tube, frames=self.FRAMES)
                state = self._state([cube, tube])
                seen = {}
                real = cmds.file

                def spy(*args, **kwargs):
                    if kwargs.get("exportSelected"):
                        seen["keys"] = cmds.keyframe(
                            tube, query=True, keyframeCount=True
                        )
                    return real(*args, **kwargs)

                with patch.object(cmds, "file", side_effect=spy):
                    path, _ = self._write(root, f"static_skin_{int(bakes)}", bakes)

                self.assertEqual(self._state([cube, tube]), state)
                (tube,) = self._reimport(path, "LOOM")
                self.assertMoves(motion, tube)
                self.assertEqual(seen, {"keys": 9}, "one key per channel")

    def test_the_re_anchor_is_undone_when_the_write_raises(self):
        root, cube, _ = self._pinned()
        state = self._state([cube])

        with self.assertRaises(RuntimeError):
            with FbxUtils.offsets_folded(
                [root], FbxUtils.write_plan(bakes=True, span=(1, 24))
            ) as done:
                self.assertEqual(done, [cube])
                self.assertTrue(cmds.getAttr(f"{cube}.inheritsTransform"))
                raise RuntimeError("the write failed")

        self.assertEqual(self._state([cube]), state)

    def test_a_re_anchor_that_cannot_be_exact_is_named(self):
        """Under a stretched, turned parent the pinned cube's local shears: no
        t/r/s holds it, so it ships displaced and the write says so by name."""
        root, cube, _ = self._pinned(parent_scale=(2.5, 1, 1))
        state = self._state([cube])

        with self.assertLogs("mayatk.env_utils.fbx_utils", level="WARNING") as caught:
            with FbxUtils.offsets_folded(
                [root], FbxUtils.write_plan(bakes=True, span=(1, 24))
            ) as done:
                self.assertEqual(done, [])
                self.assertEqual(self._state([cube]), state)

        (message,) = [m for m in caught.output if "inheritsTransform" in m]
        self.assertIn("PIN_CUBE", message)
        self.assertIn("shears", message)
        self.assertEqual(self._state([cube]), state)


class TestFinishDeliverable(QuickTestCase):
    """``finish_deliverable``: every pass a written FBX deliverable takes."""

    def test_a_scene_whose_files_are_not_resolved_still_finishes(self):
        """The scene's folders and audio are the embed's alone: a failure to
        resolve them skipped the pivot split, the highlight copies and the
        host-lighting drop as well, and the FBX shipped unfinished.
        Added: 2026-10-19"""
        from pythontk.file_utils.mesh_convert.fbx_file import FBX_MAGIC

        store = ptk.TempArtifacts("test_fbx_utils_finish", policy="scoped")
        self.addCleanup(store.cleanup)
        path = os.path.join(store.dir_path(), "room.fbx")
        with open(path, "wb") as fh:
            fh.write(FBX_MAGIC)
        seen = {}

        def embed(fbx, search_dirs=(), walk_root="", files=(), logger=None):
            seen.update(fbx=fbx, search_dirs=search_dirs, walk_root=walk_root, files=files)
            return {"embedded": []}

        # The guard is pythontk's (``finish_fbx_deliverable(inputs=)``), run
        # with this host's resolver and said on this module's logger.
        with (
            patch.object(
                FbxUtils, "_dependency_inputs", side_effect=RuntimeError("no scene")
            ),
            patch.object(ptk.FbxMedia, "embed_dependencies", side_effect=embed),
            self.assertLogs("mayatk.env_utils.fbx_utils", level="WARNING") as logs,
        ):
            report = FbxUtils.finish_deliverable(path, search_dirs=["D:/maps"])
        self.assertIn("dependencies", report)
        self.assertEqual(seen["fbx"], path)
        self.assertEqual(
            (seen["search_dirs"], seen["walk_root"], list(seen["files"])),
            (["D:/maps"], "", []),
        )
        self.assertTrue(any("files not resolved (no scene)" in line for line in logs.output))

    def test_the_export_lights_reach_the_highlight_pass(self):
        """The lights a delivery draws into its probe are handed over in
        memory (lightmaps 4: the record carries none). Added: 2026-12-05"""
        lights = [{"name": "key", "light": {"type": "SphereLight"}, "matrix": [0.0] * 16}]
        with patch.object(ptk.MeshConvert, "finish_fbx_deliverable", return_value={}) as finish:
            FbxUtils.finish_deliverable("room.fbx", lights=lights)
        self.assertEqual(finish.call_args.kwargs.get("lights"), lights)


class TestAnAuthoringPublishNeverRaises(MayaTkTestCase):
    """A tool's authoring publish of a record JSON cannot carry: the commit
    names it once and keeps the stored text, and the publish returns what
    the commit stored. Each read its record's ``text`` again, which raised
    out of the bake or export that published it. Added: 2026-12-09"""

    def test_a_record_json_cannot_carry_publishes_nothing_left_as_stored(self):
        import json

        from mayatk.audio_utils.audio_clips._audio_clips import AudioClips
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects
        from mayatk.node_utils.data_nodes import DataNodes
        from mayatk.rig_utils.articulated_rig._articulated_rig import ArticulatedRig
        from mayatk.rig_utils.shadow_rig._shadow_rig import ShadowRig

        S = ptk.SceneRecords
        cases = (
            (AudioClips, "export_record", S.AUDIO, "prepare_for_export", ""),
            (LightmapRecords, "_record", S.LIGHTMAPS, "refresh_export_metadata", None),
            (RenderEffects, "export_record", S.VISIBILITY, "refresh_export_metadata", None),
            (ArticulatedRig, "export_record", S.ARTICULATION, "refresh_export_metadata", None),
            (ShadowRig, "export_record", S.SHADOWS, "refresh_export_metadata", None),
        )
        for tool, producer, spec, publish, nothing in cases:
            with self.subTest(tool=tool.__name__):
                stored = json.dumps({"version": spec.version})
                spec.write_text(DataNodes, stored)
                empty = {spec.nodes[0]: []} if spec.nodes else {}
                nan = ptk.Record(spec, {"version": spec.version, **empty, "value": float("nan")})
                try:
                    with (
                        patch.object(tool, producer, classmethod(lambda cls, *a, _r=nan, **k: _r)),
                        self.assertLogs(
                            "pythontk.core_utils.engines.scene_export.export_snapshot", "WARNING"
                        ) as logs,
                    ):
                        got = getattr(tool, publish)()
                finally:
                    FbxUtils.disable_export_producer(spec)
                self.assertEqual(got, nothing)
                self.assertEqual(spec.read_text(DataNodes), stored)
                said = [line for line in logs.output if spec.key in line]
                self.assertEqual(len(said), 1, logs.output)
                self.assertIn("not finite", said[0])
                spec.write_text(DataNodes, None)



class TestApplyTakesFromANodeNeedsItsAttr(MayaTkTestCase):
    """``apply_takes_from_node(node=X)`` read the retired ``fbx_takes`` channel
    when *attr* was left out; it now reads only an explicit ``attr=`` -- a
    changed behavior on a public signature, so the node-alone call says why it
    armed nothing rather than returning 0 silently (CODE_STANDARD §8).
    Added: 2026-10-24"""

    def test_a_node_alone_warns_and_arms_nothing(self):
        import json

        from mayatk.node_utils.data_nodes import DataNodes

        takes = json.dumps([{"name": "intro", "start": 1, "end": 12}])
        DataNodes.write(ptk.Scope.DELIVERABLE, "fbx_takes", takes)
        self.addCleanup(FbxUtils.reset_takes)
        with self.assertLogs("mayatk.env_utils.fbx_utils", "WARNING") as logs:
            armed = FbxUtils.apply_takes_from_node(node=DataNodes.EXPORT)
        self.assertEqual(armed, 0)
        self.assertTrue(any("attr=" in line for line in logs.output), logs.output)
        self.assertEqual(
            FbxUtils.apply_takes_from_node(node=DataNodes.EXPORT, attr="fbx_takes"),
            1,
            "an explicit attr still reads the list it names",
        )


class TestAHandOffLeavesNothingToUndo(MayaTkTestCase):
    """A hand-off's records are no edit of the scene. They were stored on its
    carrier and taken back after the write, their ``addAttr`` / ``setAttr`` in
    the undo queue and the carrier's deletion out of it: Ctrl+Z on the send
    replayed them onto the dead node and crashed Maya
    (``TsetAttrCmd::undoIt``, measured 2026-10-24, mayapy 2025).
    Added: 2026-10-24"""

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("mtk_fbx_handoff_undo", policy="scoped")
        self.addCleanup(store.cleanup)
        self.path = os.path.join(store.dir_path(), "sent.fbx")
        was = cmds.undoInfo(query=True, state=True)
        cmds.undoInfo(state=True)
        self.addCleanup(cmds.undoInfo, stateWithoutFlush=was)
        mat = cmds.shadingNode("phong", asShader=True, name="LENS")
        self.cube = cmds.polyCube(name="LENS_geo")[0]
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="LENSSG")
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(self.cube, edit=True, forceElement=sg)

    def test_undoing_a_send_never_replays_onto_a_carrier(self):
        """The send makes none: its records are written into the file."""
        from mayatk.node_utils.data_nodes import DataNodes

        cmds.undoInfo(openChunk=True, chunkName="Probe Send")
        try:
            ctx = FbxUtils.export_context()
            with FbxUtils.export_prepared(ctx, only=[ptk.SceneRecords.MATERIALS]):
                FbxUtils.export(self.path, objects=[self.cube])
        finally:
            cmds.undoInfo(closeChunk=True)
        self.assertFalse(cmds.objExists(DataNodes.EXPORT), "a carrier was made")
        self.assertTrue(ptk.FbxMedia.record(self.path, "materials"), "fixture")
        cmds.undo()  # crashed Maya before the fix
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))
        self.assertTrue(cmds.objExists(self.cube))


class TestNoPrivateRecordShips(MayaTkTestCase):
    """The private carrier is a ``network`` node, which no FBX holds; an import
    of a file another host left its own in makes a transform of that name, whose
    every record -- the folders of the machine it came from -- then rode each
    FBX and GLB written from the scene. Added: 2026-12-25"""

    FOLDER = "C:/a/private/folder"

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("mtk_fbx_private", policy="scoped")
        self.addCleanup(store.cleanup)
        self.dir = store.dir_path()

    def _hold(self, node):
        for spec in ptk.SceneRecords.private():
            cmds.addAttr(node, longName=spec.key, dataType="string")
            cmds.setAttr(f"{node}.{spec.key}", self.FOLDER, type="string")

    def test_no_private_record_is_in_an_fbx_or_a_glb(self):
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.node_utils.data_nodes import DataNodes

        cube = cmds.polyCube(name="pv_box")[0]
        # A bake's marker from before its map's folder moved to the private
        # record; no write edits a referenced object's.
        marker = {"map": "pv_box.exr", "uv_set": "map1", "dir": self.FOLDER}
        cmds.addAttr(cube, longName="lightmapInfo", dataType="string")
        cmds.setAttr(f"{cube}.lightmapInfo", json.dumps(marker), type="string", lock=True)
        FbxUtils.enable_auto_takes()  # File > Export's hook
        self.addCleanup(FbxUtils.disable_auto_takes)
        self._hold(DataNodes.ensure_internal())
        landed = [
            cmds.createNode("transform", name="pv_module"),
            cmds.createNode("transform", name=f"{DataNodes.INTERNAL}1"),
        ]
        landed.append(cmds.createNode("transform", name=DataNodes.INTERNAL, parent=landed[0]))
        for node in landed[1:]:
            self._hold(cmds.ls(node, long=True)[0])
        for name, write in (
            ("whole.fbx", lambda p: FbxUtils.export(p, selection_only=False)),
            ("named.fbx", lambda p: FbxUtils.export(p, objects=[cube, *landed])),
            ("scene.fbx", lambda p: EnvUtils.export_scene(p, "fbx")),
            ("scene.glb", lambda p: EnvUtils.export_scene(p, "glb")),
            ("file.fbx", lambda p: cmds.file(p, force=True, type="FBX export", exportAll=True)),
        ):
            with self.subTest(file=name):
                path = os.path.join(self.dir, name)
                write(path)
                with open(path, "rb") as fh:
                    data = fh.read()
                self.assertIn(b"pv_box", data)
                self.assertNotIn(self.FOLDER.encode(), data)
                held = [s.key for s in ptk.SceneRecords.private() if s.key.encode() in data]
                self.assertEqual(held, [])
        for node in landed[1:]:
            plug = f"{cmds.ls(node, long=True)[0]}.shot_store"
            self.assertEqual(cmds.getAttr(plug), self.FOLDER, "the scene keeps it")
        self.assertEqual(json.loads(cmds.getAttr(f"{cube}.lightmapInfo")), marker)


class TestARigsMapsAreFoundInItsOwnProject(MayaTkTestCase):
    """A referenced shadow rig's images stay in its own file's project. Bug: an
    export looked in the open scene's project alone, so the file shipped without
    the rigs' own silhouettes and their horizon atlas -- or, with no word said,
    with other images of those names found there. Fixed: 2026-12-25"""

    def setUp(self):
        super().setUp()
        from PIL import Image

        from mayatk.rig_utils.shadow_rig import ShadowRig

        store = ptk.TempArtifacts("mtk_fbx_shadow_projects", policy="scoped")
        previous = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(store.cleanup)
        self.addCleanup(FbxUtils.reset_export)  # Export Scene leaves its options standing
        self.addCleanup(cmds.workspace, previous, openWorkspace=True)
        self.addCleanup(cmds.file, new=True, force=True)
        self.dir = store.dir_path()
        first, second = (f"{self.dir}/{n}".replace("\\", "/") for n in ("First", "Second"))
        for root in (first, second):
            os.makedirs(f"{root}/scenes")
            os.makedirs(f"{root}/sourceimages")
            ptk.Workspace.create(root)
        cmds.workspace(first, openWorkspace=True)
        source = f"{first}/scenes/source.ma"
        cmds.file(rename=source)
        for x, name in enumerate(("Box", "Tall")):
            cube = cmds.polyCube(name=name, width=2, height=2 + x, depth=2)[0]
            cmds.move(6 * x, 1 + x / 2.0, 0, cube)
            ShadowRig.create(
                cube, texture_res=32, rig_type="horizon", horizon_size=16, horizon_spans=2
            )
        ShadowRig.pack_atlas()
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.workspace(second, openWorkspace=True)
        cmds.file(rename=f"{second}/scenes/shot.ma")
        cmds.file(source, reference=True, namespace="ref")
        self.images, self.stale = f"{first}/sourceimages", f"{second}/sourceimages"
        self.maps = {}
        #: What each plane's record names: its silhouette and both atlases.
        for name in os.listdir(self.images):
            if name.endswith("_shadow.png") or "atlas" in name:
                with open(f"{self.images}/{name}", "rb") as fh:
                    self.maps[name] = fh.read()
        self.assertEqual(len(self.maps), 4, sorted(os.listdir(self.images)))
        self._other = Image.new("RGBA", (8, 8), (255, 0, 0, 255))

    def _routes(self):
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        def finished(folder):
            path = f"{folder}/x.fbx"
            with FbxUtils.export_prepared(FbxUtils.export_context()):
                FbxUtils.export(path, selection_only=False)
            FbxUtils.finish_deliverable(path)
            return path

        def panel(folder):
            SceneExporter().perform_export(
                folder,
                lambda: cmds.ls(assemblies=True, long=True),
                output_name="x",
                tasks={"output_format": "fbx", "export_data_node": True},
                log_level="ERROR",
            )
            return f"{folder}/x.fbx"

        return {"finished": finished, "panel": panel}

    def test_a_file_holds_the_images_the_referenced_rig_reads(self):
        for others in (False, True):
            for name in self.maps if others else ():
                self._other.save(f"{self.stale}/{name}")
            for route, write in self._routes().items():
                with self.subTest(route, others_of_those_names_here=others):
                    folder = f"{self.dir}/{route}_{others}"
                    os.makedirs(folder)
                    with open(write(folder), "rb") as fh:
                        data = fh.read()
                    lost = [name for name, held in self.maps.items() if held not in data]
                    self.assertEqual(lost, [])
                    self.assertEqual(os.listdir(folder), ["x.fbx"], "nothing ships beside it")

    def test_a_map_made_for_the_write_is_the_one_a_file_holds(self):
        """The shot changed a target of a referenced rig, so each write bakes its map
        for the file alone. Bug: it was put in the shot's project and joined by its
        name, so a file held the map another shot had left under that name in the
        rig's own project. Fixed: 2026-12-26"""
        from mayatk.rig_utils.shadow_rig import ShadowRig

        cmds.setAttr("ref:Box.scaleX", 3)
        planes = ShadowRig.export_record(ptk.ExportContext()).payload["planes"]
        (name,) = [p["horizon"]["texture"] for p in planes if "Box" in p["name"]]
        (box,) = [p for p in ShadowRig.find_shadow_planes() if "Box" in p]
        fresh, _key = ShadowRig.from_plane(box)._baked_map(16, 2, False)
        self._other.save(f"{self.images}/{name}")
        folders = (self.images, self.stale)
        here = [sorted(os.listdir(each)) for each in folders]
        for route, write in self._routes().items():
            with self.subTest(route):
                folder = f"{self.dir}/{route}"
                os.makedirs(folder)
                held = ptk.FbxMedia.extract(write(folder), self.dir, [name])[name]
                shown = ShadowRig.HOST.read_png(held)
                self.assertEqual(shown.shape, fresh.to_rgba().shape)
                self.assertTrue((shown == fresh.to_rgba()).all())
                self.assertEqual([sorted(os.listdir(each)) for each in folders], here)

    def test_export_scene_states_a_rig_another_file_holds_as_it_is_now(self):
        """Bug: Export Scene's GLB published the materials alone, so it held the
        shadow the rig's own file last stored, or none where the scene's data node
        had none, beside geometry the shot had changed. Fixed: 2026-12-26"""
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.node_utils.data_nodes import DataNodes
        from mayatk.rig_utils.shadow_rig import ShadowRig

        cmds.setAttr("ref:Box.scaleX", 3)
        now = ShadowRig.export_record(ptk.ExportContext()).payload["planes"]
        stored = json.loads(cmds.getAttr("ref:data_export.shadows"))["planes"]
        self.assertNotEqual([p["horizon"] for p in stored], [p["horizon"] for p in now], "fixture")
        path = f"{self.dir}/x.glb"
        for node in ("none", "empty", "cleared"):
            if node != "none":
                DataNodes.get_export_node(create=True)
            if node == "cleared":  # what an earlier write put back
                with FbxUtils.export_prepared(FbxUtils.export_context()):
                    pass
            for selection_only in (False, True):
                with self.subTest(own_data_node=node, selection_only=selection_only):
                    cmds.select("ref:Box", "ref:Box_shadow_grp", "ref:Tall", "ref:Tall_shadow_grp")
                    picked = cmds.ls(selection=True)
                    before = cmds.ls("*data_export*", "ref:data_export*")
                    EnvUtils.export_scene(path, "glb", selection_only=selection_only)
                    self.assertEqual(cmds.ls(selection=True), picked)
                    self.assertEqual(cmds.ls("*data_export*", "ref:data_export*"), before)
                    with ptk.MeshConvert.open_glb(path) as edit:
                        planes = edit.gltf["extras"]["shadows"]["planes"]
                        self.assertEqual([p["name"] for p in planes], [p["name"] for p in now])
                        for plane, live in zip(planes, now):
                            self.assertEqual(plane["horizon"]["texture"], live["horizon"]["texture"])
                            for got, want in zip(plane["horizon"]["bounds"], live["horizon"]["bounds"]):
                                self.assertAlmostEqual(got, want, places=5)
                            media = ptk.SceneRecords.GLB_MEDIA
                            self.assertTrue(media.views(edit.gltf, plane["horizon"]["texture"]))

    def test_every_route_looks_there_first(self):
        """The GLB conversion and a hand-off join names to these folders."""
        from mayatk.env_utils.handoff_export import MayaExportMixin
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager

        for name in self.maps:
            self._other.save(f"{self.stale}/{name}")
        for route, dirs in {
            "a hand-off": MayaExportMixin().lightmap_search_dirs(),
            "the Scene Exporter": TaskManager(logging.getLogger())._lightmap_search_dirs(),
            "its two rigs named": FbxUtils.dependency_dirs(cmds.ls("ref:*_shadow_grp")),
            "the scene": FbxUtils.dependency_dirs(),
        }.items():
            with self.subTest(route):
                spelled = [os.path.normcase(os.path.abspath(d)) for d in dirs]
                want = [os.path.normcase(os.path.abspath(d)) for d in (self.images, self.stale)]
                self.assertEqual(spelled[:1], want[:1])
                self.assertIn(want[1], spelled)
        box = cmds.polyCube(name="Own")[0]
        only = [os.path.normcase(os.path.abspath(d)) for d in FbxUtils.dependency_dirs([box])]
        self.assertNotIn(want[0], only, "a write without the rig does not look there")


if __name__ == "__main__":
    unittest.main()
