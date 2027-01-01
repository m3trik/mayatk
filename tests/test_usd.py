# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils.usd module.

Covers UsdUtils — plugin loading, export (usd/usda/usdz, selection and
whole-scene), and the namespace-isolated import round-trip over the native
``mayaUsd`` runtime.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import maya.cmds as cmds

import pythontk as ptk
from mayatk.env_utils.upstream_patches import LAYER_FRAME
from mayatk.env_utils.usd import UsdUtils
from mayatk.rig_utils.skinning import SkinUtils

from base_test import MayaTkTestCase


class TestUsdPlugin(MayaTkTestCase):
    """load_plugin should be idempotent."""

    def test_load_plugin_idempotent(self):
        UsdUtils.load_plugin()
        self.assertTrue(cmds.pluginInfo("mayaUsdPlugin", query=True, loaded=True))
        UsdUtils.load_plugin()
        self.assertTrue(cmds.pluginInfo("mayaUsdPlugin", query=True, loaded=True))

    def test_is_usd_file_delegates(self):
        self.assertTrue(UsdUtils.is_usd_file("anything.usdz"))
        self.assertFalse(UsdUtils.is_usd_file("anything.fbx"))
        self.assertEqual(UsdUtils.EXTENSIONS, ptk.USD_EXTENSIONS)


class TestUsdExportImport(MayaTkTestCase):
    """End-to-end export + namespace-isolated import round-trip."""

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="usd_test_")

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    def test_materials_are_named_after_their_shader_and_bindings_follow(self):
        """mayaUSDExport names a Material after the SHADING GROUP; every other
        carrier and consumer names it after the shader. The export renames the
        prim and fixes up what points at it (Sdf's rename fixes nothing)."""
        from pxr import Usd, UsdShade

        cube = cmds.polyCube(name="usd_mat_cube")[0]
        shader = cmds.shadingNode("standardSurface", asShader=True, name="crate_mat")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="crate_matSG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        out = os.path.join(self.tempdir, "mat_names.usda")
        UsdUtils.export(out, objects=[cube])
        stage = Usd.Stage.Open(out)
        materials = [p for p in stage.Traverse() if p.GetTypeName() == "Material"]
        self.assertEqual([p.GetName() for p in materials], ["crate_mat"])
        bound = UsdShade.MaterialBindingAPI(stage.GetPrimAtPath("/usd_mat_cube"))
        self.assertEqual(
            bound.GetDirectBinding().GetMaterialPath(), materials[0].GetPath()
        )
        surface = UsdShade.Material(materials[0]).GetSurfaceOutput()
        source = surface.GetConnectedSource()
        self.assertTrue(
            source and str(source[0].GetPath()).startswith(str(materials[0].GetPath()))
        )
        # opt out keeps mayaUSDExport's own spelling
        out2 = os.path.join(self.tempdir, "mat_sg.usda")
        UsdUtils.export(out2, objects=[cube], material_names="shading_group")
        stage2 = Usd.Stage.Open(out2)  # held: a temporary stage expires mid-traversal
        self.assertEqual(
            [p.GetName() for p in stage2.Traverse() if p.GetTypeName() == "Material"],
            ["crate_matSG"],
        )

    def test_a_shader_of_several_shading_groups_is_one_material(self):
        """``mayaUSDExport`` writes a Material per shading group. Every one after the
        first kept its group's name, which nothing knows it by, so the materials
        record named none of them, and what they cover shipped with no surface. FBX
        and GLB hold one material per shader.
        A group that adds a displacement is another material. Fixed: 2026-12-07"""
        from pxr import Usd, UsdShade

        shader = cmds.shadingNode("standardSurface", asShader=True, name="crate_mat")

        def group(name, members):
            sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=name)
            cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
            cmds.sets(members, edit=True, forceElement=sg)
            return sg

        cubes = [cmds.polyCube(name=f"usd_part_{i}")[0] for i in range(4)]
        roots = [cmds.group(cubes[0], cubes[1], name="usd_moving"), cmds.group(cubes[2], cubes[3], name="usd_still")]
        paths = cmds.ls(cubes, long=True)
        group("crate_matSG", [paths[0]])
        group("secondSG", [f"{paths[1]}.f[0:2]"])
        group("thirdSG", [f"{paths[1]}.f[3:5]", paths[2]])
        bumped = group("raisedSG", [paths[3]])
        cmds.connectAttr(cmds.shadingNode("displacementShader", asShader=True) + ".displacement", f"{bumped}.displacementShader")
        out = os.path.join(self.tempdir, "one_mat.usda")
        UsdUtils.export(out, objects=roots)
        stage = Usd.Stage.Open(out)
        materials = {p.GetName(): p for p in stage.Traverse() if p.GetTypeName() == "Material"}
        self.assertEqual(sorted(materials), ["crate_mat", "raisedSG"])
        bound = {}
        for prim in stage.Traverse():
            targets = prim.GetRelationship("material:binding").GetTargets() if prim.HasRelationship("material:binding") else []
            for target in targets:
                self.assertTrue(UsdShade.Material(stage.GetPrimAtPath(target)).ComputeSurfaceSource()[0], str(target))
                bound.setdefault(target.name, set()).add(prim.GetName())
        self.assertEqual(bound.pop("raisedSG"), {"usd_part_3"})
        self.assertEqual(list(bound), ["crate_mat"])
        self.assertLessEqual({"usd_part_0", "usd_part_2"}, bound["crate_mat"])
        self.assertEqual(len(bound["crate_mat"]), 4, "both halves of the split part as well")

    def test_namespaced_materials_rename_as_the_exporter_spells_them(self):
        """``ns:crate_matSG`` exports as ``ns_crate_matSG`` (the namespace sanitized,
        not stripped) -- the mapping must be spelled the same way to match; and two
        shaders that sanitize alike keep the SG name rather than failing the pass."""
        from pxr import Usd

        cmds.namespace(add="ns")
        cube = cmds.polyCube(name="ns:usd_ns_cube")[0]
        shader = cmds.shadingNode("standardSurface", asShader=True, name="ns:crate_mat")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="ns:crate_matSG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        out = os.path.join(self.tempdir, "ns_mat.usda")
        UsdUtils.export(out, objects=[cube])
        stage = Usd.Stage.Open(out)
        self.assertEqual(
            [p.GetName() for p in stage.Traverse() if p.GetTypeName() == "Material"],
            ["ns_crate_mat"],
        )
        # a mapping that would send two prims to one name: second one skipped, not fatal
        out2 = os.path.join(self.tempdir, "clash.usda")
        UsdUtils.export(out2, objects=[cube], material_names="shading_group")
        renamed = UsdUtils.name_materials_after_shaders(
            out2, {"ns_crate_matSG": "taken", "never_there": "taken"}
        )
        self.assertEqual(renamed, 1)

    def _cube(self, name="usd_export_cube"):
        cube = cmds.polyCube(name=name)[0]
        cmds.select(cube)
        return cube

    def test_export_selection_with_no_selection_raises(self):
        cmds.select(clear=True)
        with self.assertRaises(RuntimeError):
            UsdUtils.export(
                os.path.join(self.tempdir, "noselection.usd"),
                selection_only=True,
            )

    def test_export_appends_usd_extension(self):
        cube = self._cube()
        result = UsdUtils.export(os.path.join(self.tempdir, "noext"), objects=[cube])
        self.assertTrue(result.lower().endswith(".usd"))
        self.assertTrue(os.path.isfile(result))
        self.assertGreater(os.path.getsize(result), 0)

    def test_export_usda_is_text(self):
        cube = self._cube()
        result = UsdUtils.export(
            os.path.join(self.tempdir, "layer.usda"), objects=[cube]
        )
        self.assertEqual(ptk.UsdFile.sniff(result), "usda")

    def test_import_round_trip_returns_new_nodes(self):
        cube = self._cube("usd_rt_cube")
        out = UsdUtils.export(os.path.join(self.tempdir, "rt.usdc"), objects=[cube])
        cmds.delete(cube)
        new_nodes = UsdUtils.import_scene(out)
        self.assertTrue(new_nodes)
        transforms = cmds.ls(new_nodes, type="transform")
        self.assertTrue(
            any("usd_rt_cube" in t for t in transforms),
            f"expected the exported cube among {transforms}",
        )

    def test_the_import_says_what_a_reader_says_of_the_file(self):
        """A reader reports, it never guesses (``ptk.UsdDelivery.report``),
        as the FBX import does: a plain stage is said at DEBUG alone, and a
        record the stage's note names and it lacks is a warning naming it.
        Added: 2026-12-06"""
        from pxr import Sdf

        name = "mayatk.env_utils.usd"
        cube = self._cube("usd_said_cube")
        out = UsdUtils.export(os.path.join(self.tempdir, "said.usda"), objects=[cube])
        cmds.delete(cube)
        with self.assertLogs(name, "DEBUG") as logs:
            UsdUtils.import_scene(out, namespace="plain")
        self.assertIn(f"DEBUG:{name}:USD said.usda: {ptk.HandoffRecord.PLAIN}.", logs.output)
        self.assertFalse([line for line in logs.output if line.startswith("WARNING")])
        layer = Sdf.Layer.FindOrOpen(out)
        note = ptk.HandoffRecord.block("usd", {"audio": {"version": 1}})
        layer.customLayerData = dict(layer.customLayerData, handoff=json.dumps(note))
        layer.Save()
        with self.assertLogs(name, "WARNING") as logs:
            UsdUtils.import_scene(out, namespace="noted")
        self.assertIn(
            f"WARNING:{name}:USD said.usda: audio: {ptk.HandoffRecord.MISSING}.",
            logs.output,
        )

    def test_import_into_namespace_isolates_nodes(self):
        cube = self._cube("usd_ns_cube")
        out = UsdUtils.export(os.path.join(self.tempdir, "ns.usdc"), objects=[cube])
        cmds.delete(cube)
        new_nodes = UsdUtils.import_scene(out, namespace="usd_test_ns")
        self.assertTrue(new_nodes)
        namespaced = [
            n for n in cmds.ls(new_nodes, type="transform") if "usd_test_ns:" in n
        ]
        self.assertTrue(namespaced, f"no transform under the namespace in {new_nodes}")
        # Active namespace restored.
        self.assertEqual(
            cmds.namespaceInfo(currentNamespace=True, absoluteName=True), ":"
        )

    def test_import_reads_animation_by_default(self):
        # The translator's own default is readAnimData=0 -- every animated prim
        # imported static (measured on the pull bridge). The helper flips it on,
        # and an explicit options entry still wins.
        cube = cmds.polyCube(name="usd_anim_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=24, v=3)
        cmds.select(cube)
        path = os.path.join(self.tempdir, "anim.usda")
        cmds.mayaUSDExport(file=path, selection=True, frameRange=(1, 24))
        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path)
        self.assertTrue(cmds.keyframe("usd_anim_cube", q=True, timeChange=True))
        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path, read_animation=False)
        self.assertFalse(cmds.keyframe("usd_anim_cube", q=True, timeChange=True))

    def test_import_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            UsdUtils.import_scene(os.path.join(self.tempdir, "ghost.usd"))

    def test_interchange_import_options_serialize_to_the_templates_literal(self):
        """The bridge templates carry the string itself (they run without
        mayatk); both sides pin this one literal. Lists take the translator's
        bracket grammar, bools 0/1."""
        self.assertEqual(
            UsdUtils.options_string(UsdUtils.INTERCHANGE_IMPORT_OPTIONS),
            "readAnimData=1;remapUVSetsTo=[[st,map1]]",
        )
        self.assertEqual(
            UsdUtils.options_string({"a": False, "b": [1, "x"], "c": "s"}),
            "a=0;b=[1,x];c=s",
        )
        for table in (
            UsdUtils.INTERCHANGE_EXPORT_OPTIONS,
            UsdUtils._DEFAULT_EXPORT_OPTIONS,
        ):
            self.assertIs(table.get("preserveUVSetNames"), True)

    def test_a_deliverable_names_its_uv_sets_as_usds_readers_know_them(self):
        """``st``, ``st1`` by the set's place: a reader that knows UV sets by those names alone (Unity's) read none of
        a second set named ``lightmap``, so a delivered room was lit by no map (2026-12-07)."""
        from pxr import Usd, UsdGeom

        cube = cmds.polyCube(name="uv_room")[0]
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="lightmap")
        cmds.select(cube)
        out = UsdUtils.export(
            os.path.join(self.tempdir, "uv_room.usda"),
            options=UsdUtils.DELIVERABLE_EXPORT_OPTIONS,
            selection_only=True,
            single_root=True,
        )
        stage = Usd.Stage.Open(out)
        mesh = next(p for p in stage.Traverse() if p.GetTypeName() == "Mesh")
        names = [v.GetPrimvarName() for v in UsdGeom.PrimvarsAPI(mesh).GetPrimvars() if v.GetTypeName().role == "TextureCoordinate"]
        self.assertEqual(sorted(names), ["st", "st1"])

    def test_primary_uv_set_travels_by_name_and_invisible_prims_land_hidden(self):
        """Production pull 2026-08-22: a Blender layer landed every mesh on UV set
        ``st`` (Blender names its render-active map so) and a Maya export had
        rewritten ``map1`` to ``st`` -- USD stores primvars alphabetically, so a
        second set sorts ahead and the primary is unknowable by position.
        Export keeps ``map1``; import remaps ``st`` to it and honors
        ``visibility = invisible`` (Blender's hidden objects) as Maya visibility."""
        from pxr import Sdf, Usd, UsdGeom

        cube = cmds.polyCube(name="uv_cube")[0]
        cmds.polyUVSet(cube, create=True, uvSet="lightmap")
        cmds.select(cube)
        out = os.path.join(self.tempdir, "uv_export.usda")
        UsdUtils.export(out, selection_only=True)
        stage = Usd.Stage.Open(out)
        mesh = next(p for p in stage.Traverse() if p.GetTypeName() == "Mesh")
        names = [
            v.GetPrimvarName()
            for v in UsdGeom.PrimvarsAPI(mesh).GetPrimvars()
            if v.GetTypeName().role == "TextureCoordinate"
        ]
        self.assertIn("map1", names, names)
        del stage

        src = os.path.join(self.tempdir, "blender_like.usda")
        stage = Usd.Stage.CreateNew(src)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
        quad = UsdGeom.Mesh.Define(stage, "/grp/quad")
        quad.CreatePointsAttr([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)])
        quad.CreateFaceVertexCountsAttr([4])
        quad.CreateFaceVertexIndicesAttr([0, 1, 2, 3])
        for name in ("st", "lightmap"):
            pv = UsdGeom.PrimvarsAPI(quad.GetPrim()).CreatePrimvar(
                name, Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.faceVarying
            )
            pv.Set([(0, 0), (1, 0), (1, 1), (0, 1)])
        UsdGeom.Imageable(quad.GetPrim()).CreateVisibilityAttr().Set(
            UsdGeom.Tokens.invisible
        )
        stage.GetRootLayer().Save()
        del stage

        cmds.file(new=True, force=True)
        UsdUtils.import_scene(src)
        shape = cmds.ls("quad", dag=True, type="mesh", long=True)[0]
        self.assertEqual(
            sorted(cmds.polyUVSet(shape, q=True, allUVSets=True)), ["lightmap", "map1"]
        )
        self.assertFalse(cmds.getAttr("quad.visibility"))

    def test_export_usdz_is_spec_valid_package(self):
        cube = self._cube("usd_z_cube")
        out = UsdUtils.export(os.path.join(self.tempdir, "pkg.usdz"), objects=[cube])
        self.assertTrue(out.endswith(".usdz"))
        self.assertEqual(ptk.UsdFile.sniff(out), "usdz")
        report = ptk.UsdzPackager.verify(out)
        self.assertTrue(report["valid"], report["issues"])
        self.assertIsNotNone(ptk.UsdFile.default_layer(out))
        # And it round-trips back through the importer.
        created = UsdUtils.import_scene(out, namespace="usdz_rt")
        self.assertTrue(cmds.ls(created, type="transform"))


class TestUsdExportStatesTheScene(MayaTkTestCase):
    """What every USD write states: the scene's geometry in its own unit and
    up axis, no ``data_export`` carrier (its records ride the FBX; mayaUsd
    wrote it as an empty Xform no USD reader reads, 2026-12-04), and a layer
    ``usdchecker`` passes."""

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="usd_states_")
        self.addCleanup(shutil.rmtree, self.tempdir, ignore_errors=True)
        unit, up = cmds.currentUnit(query=True, linear=True), cmds.upAxis(query=True, axis=True)
        self.addCleanup(cmds.upAxis, axis=up, rotateView=True)
        self.addCleanup(cmds.currentUnit, linear=unit)

    @staticmethod
    def _carrier(name, parent=None):
        """A ``data_export``-shaped carrier: a transform over a locator."""
        node = cmds.createNode("transform", name=name, parent=parent) if parent else cmds.createNode("transform", name=name)
        cmds.createNode("locator", parent=node)
        return node

    @staticmethod
    def _prims(path):
        from pxr import Usd

        stage = Usd.Stage.Open(path)
        return sorted(str(p.GetPath()) for p in stage.Traverse())

    def _scene_with_carriers(self):
        """A group (moved) of two cubes holding a referenced module's carrier,
        and the scene's own carrier at the root."""
        from mayatk.node_utils.data_nodes import DataNodes

        group = cmds.group(empty=True, name="kit")
        cmds.setAttr(f"{group}.translate", 5, 0, 0)
        for name in ("part_a", "part_b"):
            cmds.parent(cmds.polyCube(name=name)[0], group)
        cmds.namespace(add="MOD")
        self._carrier("MOD:data_export", parent=group)
        DataNodes.ensure_export()
        self.assertEqual(len(DataNodes.get_export_nodes()), 2)
        return group

    def test_a_locator_is_its_transform_and_no_empty_object_under_it(self):
        """USD has no locator: mayaUsd wrote its shape as an empty Xform beside the
        transform's children, an empty object under each pivot of a real delivery in
        every importer (40 of them), where its FBX has none. Added: 2026-12-06"""
        pin = cmds.spaceLocator(name="pin")[0]
        cmds.parent(cmds.polyCube(name="cube")[0], pin)
        cmds.spaceLocator(name="alone")
        for name in ("loc.usda", "loc.usdz"):
            with self.subTest(name):
                cmds.select([pin, "alone"])
                prims = self._prims(UsdUtils.export(os.path.join(self.tempdir, name)))
                self.assertEqual(
                    [p for p in prims if p.rsplit("/", 1)[-1] in ("pin", "cube", "alone", "pinShape", "aloneShape")],
                    ["/alone", "/pin", "/pin/cube"],
                )

    def test_a_selected_carrier_is_left_out_of_every_container(self):
        from mayatk.node_utils.data_nodes import DataNodes

        cube = cmds.polyCube(name="crate")[0]
        carrier = DataNodes.ensure_export()
        for ext in (".usda", ".usdz"):
            out = UsdUtils.export(os.path.join(self.tempdir, f"sel{ext}"), objects=[cube, carrier])
            prims = self._prims(out)
            self.assertIn("/crate", prims, ext)
            self.assertFalse([p for p in prims if "data_export" in p], f"{ext}: {prims}")
            self.assertEqual(sorted(cmds.ls(selection=True)), sorted([cube, carrier]), "the selection is put back")

    def test_a_whole_scene_export_writes_what_it_would_without_the_carriers(self):
        from pxr import Usd, UsdGeom

        group = self._scene_with_carriers()
        out = UsdUtils.export(os.path.join(self.tempdir, "whole.usda"), selection_only=False)
        written = self._prims(out)
        self.assertFalse([p for p in written if "data_export" in p], written)
        stage = Usd.Stage.Open(out)
        translate = UsdGeom.Xformable(stage.GetPrimAtPath("/kit")).GetLocalTransformation().ExtractTranslation()
        self.assertEqual(tuple(translate), (5.0, 0.0, 0.0), "the group a carrier sat under keeps its transform")
        cmds.delete(cmds.ls("data_export", "*:data_export", type="transform"))
        bare = UsdUtils.export(os.path.join(self.tempdir, "bare.usda"), selection_only=False)
        self.assertEqual(written, self._prims(bare))
        self.assertTrue(cmds.objExists(group))

    def test_a_selected_group_holding_a_carrier_ships_the_rest_of_it(self):
        group = self._scene_with_carriers()
        written = self._prims(UsdUtils.export(os.path.join(self.tempdir, "group.usda"), objects=[group]))
        self.assertFalse([p for p in written if "data_export" in p], written)
        self.assertTrue({"/kit/part_a", "/kit/part_b"} <= set(written), written)
        cmds.delete("MOD:data_export")
        bare = UsdUtils.export(os.path.join(self.tempdir, "group_bare.usda"), objects=[group])
        self.assertEqual(written, self._prims(bare))

    def test_the_stage_states_the_scenes_unit_and_up_axis(self):
        """A one-meter cube is one meter by extent x metersPerUnit, whatever
        the working unit and up axis. Maya's internal unit is the centimeter,
        and mayaUsd writes it (0.01) in a meter scene too: converting would
        leave skeleton bind transforms and camera clipping in centimeters
        (measured, mayaUsd 0.30), so the stage keeps one unit throughout."""
        from pxr import Usd, UsdGeom

        for unit, size, up in (("cm", 100.0, "y"), ("m", 1.0, "y"), ("cm", 100.0, "z")):
            cmds.file(new=True, force=True)
            cmds.currentUnit(linear=unit)
            cmds.upAxis(axis=up, rotateView=True)
            cube = cmds.polyCube(name="meter", width=size, height=size, depth=size)[0]
            out = UsdUtils.export(os.path.join(self.tempdir, f"unit_{unit}_{up}.usda"), objects=[cube])
            stage = Usd.Stage.Open(out)
            mpu = UsdGeom.GetStageMetersPerUnit(stage)
            box = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_]).ComputeWorldBound(stage.GetPrimAtPath("/meter"))
            for edge in box.ComputeAlignedRange().GetSize():
                self.assertAlmostEqual(edge * mpu, 1.0, places=6, msg=f"{unit} {up}")
            self.assertEqual(UsdGeom.GetStageUpAxis(stage), up.upper(), f"{unit} {up}")

    def test_usdchecker_passes_each_export(self):
        """``usdchecker`` (Maya 2025's USD has no UsdValidation: its
        ComplianceChecker) finds no error in a deliverable or a payload."""
        from pxr import UsdUtils as PxrUsdUtils

        cube = cmds.polyCube(name="crate")[0]
        shader = cmds.shadingNode("standardSurface", asShader=True, name="crate_mat")
        cmds.select(cube)
        cmds.hyperShade(assign=shader)
        cmds.setKeyframe(cube, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(cube, attribute="translateY", time=10, value=5)
        exports = {
            "deliverable.usda": dict(options=dict(UsdUtils.DELIVERABLE_EXPORT_OPTIONS, frameRange=(1, 10)), single_root=True),
            "deliverable.usdz": dict(options=dict(UsdUtils.DELIVERABLE_EXPORT_OPTIONS), single_root=True),
            "payload.usdc": dict(options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 10))),
        }
        for name, kwargs in exports.items():
            out = UsdUtils.export(os.path.join(self.tempdir, name), objects=[cube], **kwargs)
            checker = PxrUsdUtils.ComplianceChecker()
            checker.CheckCompliance(out)
            self.assertEqual(checker.GetErrors() + checker.GetFailedChecks(), [], name)


class TestBridgeUsdFastPath(MayaTkTestCase):
    """import_blender_scene(.usd) must import natively — no headless Blender."""

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="usd_fastpath_")

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    def test_usd_source_short_circuits_conversion(self):
        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        cube = cmds.polyCube(name="usd_bridge_cube")[0]
        out = UsdUtils.export(
            os.path.join(self.tempdir, "fastpath.usdc"), objects=[cube]
        )
        cmds.delete(cube)
        # A bogus blender_path proves the point: if the bridge tried to
        # convert, require_blender would fail — USD must never reach it.
        engine = BlenderSceneImport(
            blender_path="X:/definitely/not/blender.exe", log_level="WARNING"
        )
        imported = engine.import_scene(out)
        self.assertTrue(imported)
        self.assertTrue(cmds.ls(imported, type="transform"))

    def test_missing_usd_source_raises(self):
        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        engine = BlenderSceneImport(
            blender_path="X:/definitely/not/blender.exe", log_level="WARNING"
        )
        with self.assertRaises(FileNotFoundError):
            engine.import_scene(os.path.join(self.tempdir, "ghost.usdz"))

class TestUsdRootRegistration(MayaTkTestCase):
    def test_symbol_resolves_from_package_root(self):
        import mayatk as mtk

        self.assertIs(mtk.UsdUtils, UsdUtils)


class TestDualQuaternionImportGuard(MayaTkTestCase):
    """Maya SEGFAULTS when its USD import wires a ``dualQuaternion`` skin onto a
    mesh it has just given a normal per face corner -- which is what its own
    exporter writes for every polygon mesh (:meth:`UsdUtils.dq_safe_source`).

    Maya dies; nothing raises, so nothing can catch it and no test can assert on
    the crash without taking the process down. What IS assertable is the guard:
    the source handed to the importer must never carry the value, the caller's
    own file must never be touched, and the real method must be restored after;
    and the real case, end to end: the file Maya's own import dies on comes in
    with its skin, its method and its normals.
    """

    def test_a_dual_quaternion_skin_with_normals_comes_in_whole(self):
        # The file Maya 2025's own import dies on (a skinned cylinder a plain
        # mayaUSDExport wrote crashes a plain mayaUSDImport): were the guard
        # gone, this test would take the process down, not fail.
        try:
            from pxr import Usd, UsdGeom, UsdSkel
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        cmds.file(new=True, force=True)
        limb = cmds.polyCylinder(height=4, subdivisionsHeight=6, name="limb")[0]
        cmds.select(clear=True)
        joints = [
            cmds.joint(position=(0, y, 0), name=f"limb_jnt_{i}")
            for i, y in enumerate((-2, 0, 2))
        ]
        cluster = cmds.skinCluster(*joints, limb, toSelectedBones=True)[0]
        cmds.setAttr(f"{cluster}.skinningMethod", 1)
        rig = cmds.group(limb, joints[0], name="rig")
        path = os.path.join(self.tmp, "dq_with_normals.usda")
        UsdUtils.export(path, objects=[rig], options=UsdUtils.INTERCHANGE_EXPORT_OPTIONS)

        # The premise, read from the file: both halves of what crashes.
        stage = Usd.Stage.Open(path)
        skinned = [
            prim
            for prim in stage.Traverse()
            if UsdSkel.BindingAPI(prim).GetSkinningMethodAttr().Get() == "dualQuaternion"
        ]
        self.assertEqual(len(skinned), 1, "the export states no dual-quaternion skin")
        mesh = UsdGeom.Mesh(skinned[0])
        self.assertEqual(mesh.GetNormalsInterpolation(), "faceVarying")
        self.assertEqual(
            len(mesh.GetNormalsAttr().Get() or []),
            len(mesh.GetFaceVertexIndicesAttr().Get()),
            "the export states no normal per face corner",
        )
        del stage

        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path)
        clusters = cmds.ls(type="skinCluster") or []
        self.assertEqual(len(clusters), 1, "the skin did not come in")
        self.assertEqual(
            cmds.getAttr(f"{clusters[0]}.skinningMethod"), 1, "the method was lost"
        )
        shape = cmds.ls(type="mesh", noIntermediate=True, long=True)[0]
        self.assertEqual(
            cmds.polyNormalPerVertex(
                f"{shape}.vtxFace[0][0]", query=True, freezeNormal=True
            ),
            [True],
            "the authored normals were dropped",
        )
        # The skin recomputes under its real method: the crash's own trigger.
        tip = f"{shape}.vtx[{cmds.polyEvaluate(shape, vertex=True) - 1}]"
        rest = cmds.xform(tip, query=True, worldSpace=True, translation=True)
        bend = sorted(cmds.ls(type="joint"))[1]
        cmds.setAttr(f"{bend}.rotateZ", 55)
        bent = cmds.xform(tip, query=True, worldSpace=True, translation=True)
        moved = sum((a - b) ** 2 for a, b in zip(rest, bent)) ** 0.5
        self.assertGreater(moved, 0.5, "the imported skin does not deform")

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="mtk_usd_dq_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _stage(self, method):
        from pxr import Usd, UsdGeom, UsdSkel

        path = os.path.join(self.tmp, f"skin_{method}.usda")
        stage = Usd.Stage.CreateNew(path)
        prim = UsdGeom.Mesh.Define(stage, "/grp/skin").GetPrim()
        UsdSkel.BindingAPI.Apply(prim)
        UsdSkel.BindingAPI(prim).CreateSkinningMethodAttr().Set(method)
        stage.GetRootLayer().Save()
        return path

    def test_a_dual_quaternion_stage_is_never_handed_to_maya_as_is(self):
        try:
            from pxr import Usd, UsdSkel
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        src = self._stage("dualQuaternion")
        before = open(src, encoding="utf-8").read()
        safe, methods = UsdUtils.dq_safe_source(src)

        self.assertNotEqual(safe, src, "the crashing stage was passed through")
        self.assertEqual(
            methods, {"/grp/skin": "dualQuaternion"}, "the real method is lost"
        )
        composed = Usd.Stage.Open(safe)
        attr = UsdSkel.BindingAPI(
            composed.GetPrimAtPath("/grp/skin")
        ).GetSkinningMethodAttr()
        self.assertEqual(str(attr.Get()), "classicLinear")
        self.assertEqual(
            open(src, encoding="utf-8").read(),
            before,
            "the caller's own file was modified",
        )

    def test_a_stage_with_nothing_dangerous_is_passed_straight_through(self):
        try:
            import pxr  # noqa: F401
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        src = self._stage("classicLinear")
        safe, methods = UsdUtils.dq_safe_source(src)
        self.assertEqual(safe, src, "an overlay was allocated for nothing")
        self.assertEqual(methods, {"/grp/skin": "classicLinear"})

    def test_the_real_method_is_restored_onto_the_skin_cluster(self):
        # The point of neutralizing: the SKIN must not silently become linear.
        cmds.file(new=True, force=True)
        joint = cmds.joint(position=(0, 0, 0))
        mesh = cmds.polyCube()[0]
        cluster = cmds.skinCluster(joint, mesh)[0]
        cmds.setAttr(f"{cluster}.skinningMethod", 0)
        shape = cmds.listRelatives(mesh, shapes=True, fullPath=True)[0]
        prim = "/" + mesh

        self.assertEqual(
            UsdUtils.apply_skinning_methods([shape], {prim: "dualQuaternion"}), 1
        )
        self.assertEqual(cmds.getAttr(f"{cluster}.skinningMethod"), 1)
        # Idempotent: nothing left to change on a second pass.
        self.assertEqual(
            UsdUtils.apply_skinning_methods([shape], {prim: "dualQuaternion"}), 0
        )

    def test_restoring_dual_quaternion_also_enables_non_rigid_support(self):
        # Dual quaternions are RIGID transforms. On a SCALED chain, the method
        # without this flag does not degrade -- it destroys: measured 1264.97 mm
        # on a production module against 4.08 mm for plain linear, and 0.06 mm
        # once the flag is on.
        cmds.file(new=True, force=True)
        joint = cmds.joint(position=(0, 0, 0))
        mesh = cmds.polyCube()[0]
        cluster = cmds.skinCluster(joint, mesh)[0]
        shape = cmds.listRelatives(mesh, shapes=True, fullPath=True)[0]
        self.assertEqual(cmds.getAttr(f"{cluster}.dqsSupportNonRigid"), 0, "premise")

        UsdUtils.apply_skinning_methods([shape], {"/" + mesh: "dualQuaternion"})
        self.assertEqual(cmds.getAttr(f"{cluster}.skinningMethod"), 1)
        self.assertEqual(cmds.getAttr(f"{cluster}.dqsSupportNonRigid"), 1)

    def test_non_rigid_support_is_inert_on_a_rigid_skin(self):
        # Enabling it unconditionally is only safe if it changes NOTHING when the
        # joints do not scale -- otherwise restoring the method would alter a rig
        # that never needed the flag. Measured rather than assumed.
        cmds.file(new=True, force=True)
        root = cmds.joint(position=(0, 0, 0))
        cmds.joint(position=(0, 2, 0))
        mesh = cmds.polyCylinder(height=4, subdivisionsY=6)[0]
        cluster = cmds.skinCluster(root, mesh)[0]
        turned = {"turned": lambda: cmds.setAttr(f"{root}.rotateZ", 35)}  # rotation only: rigid
        cmds.setAttr(f"{cluster}.skinningMethod", 1)
        cmds.setAttr(f"{cluster}.dqsSupportNonRigid", 0)
        check = SkinUtils.get_deform_check(mesh, turned)
        cmds.setAttr(f"{root}.rotateZ", 0)
        cmds.setAttr(f"{cluster}.dqsSupportNonRigid", 1)
        report = SkinUtils.compare_deform(mesh, check, ptk.DeformLimits(stray=2e-5), turned)
        self.assertTrue(report.ok, report)

    def test_a_prim_that_matches_no_imported_mesh_changes_nothing(self):
        cmds.file(new=True, force=True)
        joint = cmds.joint(position=(0, 0, 0))
        mesh = cmds.polyCube()[0]
        cluster = cmds.skinCluster(joint, mesh)[0]
        shape = cmds.listRelatives(mesh, shapes=True, fullPath=True)[0]
        self.assertEqual(
            UsdUtils.apply_skinning_methods(
                [shape], {"/somewhere/else": "dualQuaternion"}
            ),
            0,
        )
        self.assertEqual(cmds.getAttr(f"{cluster}.skinningMethod"), 0)

    def test_the_overlay_resolves_a_source_whose_path_has_spaces(self):
        """The overlay writes its sublayer path by hand, so awkward paths matter.

        Real scenes sit under sync-folder directories carrying spaces, parentheses
        and punctuation, while every other test here builds in a space-free temp
        dir -- so the resolver was never exercised on one. This fails SILENTLY if
        it ever breaks: an unresolvable sublayer composes to an empty stage rather
        than raising, and the import then brings in nothing at all.
        """
        try:
            from pxr import Usd, UsdGeom, UsdSkel
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        for sub in ("plain", "synced (paren) dir", "odd #1, dir"):
            with self.subTest(directory=sub):
                folder = os.path.join(self.tmp, sub)
                os.makedirs(folder, exist_ok=True)
                src = os.path.join(folder, "skin.usda")
                stage = Usd.Stage.CreateNew(src)
                mesh = UsdGeom.Mesh.Define(stage, "/grp/skin")
                mesh.CreatePointsAttr([(0, 0, 0), (1, 0, 0), (0, 1, 0)])
                UsdSkel.BindingAPI.Apply(mesh.GetPrim())
                UsdSkel.BindingAPI(mesh.GetPrim()).CreateSkinningMethodAttr().Set(
                    "dualQuaternion"
                )
                stage.GetRootLayer().Save()
                del stage

                safe, methods = UsdUtils.dq_safe_source(src)
                self.assertNotEqual(safe, src, "the crashing stage was passed through")
                # Held in a name: a temporary stage is collected and its prims go
                # invalid ("Accessed schema on invalid prim").
                composed = Usd.Stage.Open(safe)
                prim = composed.GetPrimAtPath("/grp/skin")
                self.assertTrue(prim.IsValid(), "the overlay lost the source")
                self.assertEqual(
                    len(UsdGeom.Mesh(prim).GetPointsAttr().Get() or []),
                    3,
                    "the source geometry did not compose through the overlay",
                )
                self.assertEqual(
                    UsdSkel.BindingAPI(prim).GetSkinningMethodAttr().Get(),
                    "classicLinear",
                )


class TestUsdLiveRead(MayaTkTestCase):
    """A reference or an open reads the layer LIVE -- from its path, on every load.

    Two consequences, both measured on Maya 2025 / mayaUsd 0.30. The translator must
    be NAMED: left to pick one by extension, Maya reads with ``readAnimData`` at its
    OFF default, and a keyed stage referenced static. And a skin the reader crashes on
    cannot be neutralized the way :meth:`UsdUtils.import_scene` does it -- that
    overlay is a session temp file, which a saved scene would go on pointing at -- so
    a live read of one is refused (a raw reference took mayapy down with an access
    violation, exactly like the import).
    """

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="usd_live_")

    def tearDown(self):
        cmds.file(new=True, force=True)
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    def _skinned_stage(self, name, **methods):
        """``<name>.usda`` holding one mesh prim ``/grp/<prim>`` per ``prim=method``."""
        from pxr import Usd, UsdGeom, UsdSkel

        path = os.path.join(self.tempdir, f"{name}.usda")
        stage = Usd.Stage.CreateNew(path)
        for prim_name, method in methods.items():
            prim = UsdGeom.Mesh.Define(stage, f"/grp/{prim_name}").GetPrim()
            UsdSkel.BindingAPI.Apply(prim)
            UsdSkel.BindingAPI(prim).CreateSkinningMethodAttr().Set(method)
        stage.GetRootLayer().Save()
        return path

    def _layer(self, name, meters, up):
        """``<name>.usda`` of one empty prim ``/part`` in that unit and up axis."""
        from pxr import Usd, UsdGeom

        path = os.path.join(self.tempdir, f"{name}.usda")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageMetersPerUnit(stage, meters)
        UsdGeom.SetStageUpAxis(stage, up)
        UsdGeom.Xform.Define(stage, "/part")
        stage.GetRootLayer().Save()
        return path

    def test_a_live_read_states_the_readers_own_conform_off_in_every_version(self):
        """A scene stores how it references a layer. Saved under mayaUsd 0.30, which
        converts nothing, one that said nothing was converted twice when opened under
        0.32, by its reader and by our group. A layer nothing converts says nothing:
        the older reader prints an error for an option it lacks. Added: 2026-12-26"""
        off = "upAxis=0;unit=0"
        for here in ("0.30.0", "0.32.0"):
            with self.subTest(here), mock.patch.object(LAYER_FRAME, "version", lambda: here):
                meter = UsdUtils.live_read_options(self._layer(f"meter_{here[2:4]}", 1.0, "Z"))
                self.assertIn(off, meter["options"])
                own = UsdUtils.live_read_options(self._layer(f"own_{here[2:4]}", 0.01, "Y"))
                self.assertEqual("upAxis" in own["options"], here == "0.32.0")

    def test_the_readers_own_conform_is_off_where_it_has_one(self):
        """Maya 2025.3.1's reader turns and sizes a layer itself, and ours did it
        again; 2025.3's has no such option and prints an error for one.
        Added: 2026-12-26"""
        with mock.patch.object(LAYER_FRAME, "version", lambda: "0.32.0"):
            self.assertIn("upAxis=0;unit=0", UsdUtils.file_options()["options"])
            # A caller that wants the reader's own says so.
            self.assertIn("unit=1", UsdUtils.file_options({"unit": True})["options"])
        with mock.patch.object(LAYER_FRAME, "version", lambda: "0.30.0"):
            self.assertNotIn("upAxis", UsdUtils.file_options()["options"])

        cmds.file(self._layer("meter_z", 1.0, "Z"), i=True, **UsdUtils.file_options())
        self.assertEqual(cmds.getAttr("|part.scale")[0], (1.0, 1.0, 1.0), "sized by the reader")
        self.assertEqual(cmds.getAttr("|part.rotate")[0], (0.0, 0.0, 0.0), "turned by the reader")

    def test_file_options_name_a_registered_reader(self):
        options = dict(UsdUtils.INTERCHANGE_IMPORT_OPTIONS)
        if not LAYER_FRAME.needed:
            options.update(UsdUtils.READER_CONFORM_OFF)
        self.assertEqual(
            UsdUtils.file_options(),
            {
                "type": UsdUtils.IMPORT_TRANSLATOR,
                "options": UsdUtils.options_string(options),
            },
        )
        self.assertTrue(
            cmds.translator(UsdUtils.IMPORT_TRANSLATOR, q=True, readSupport=True)
        )

    def test_file_options_honor_the_animation_flag_and_explicit_entries(self):
        self.assertIn(
            "readAnimData=0", UsdUtils.file_options(read_animation=False)["options"]
        )
        # An explicit entry wins over the flag -- import_scene's contract.
        self.assertIn(
            "readAnimData=0",
            UsdUtils.file_options({"readAnimData": False}, read_animation=True)[
                "options"
            ],
        )
        self.assertIn(
            "primPath=/grp", UsdUtils.file_options({"primPath": "/grp"})["options"]
        )

    def test_crashing_skins_names_only_the_dual_quaternion_prims(self):
        mixed = self._skinned_stage(
            "mixed", b_dq="dualQuaternion", a_lin="classicLinear", c_dq="dualQuaternion"
        )
        self.assertEqual(UsdUtils.crashing_skins(mixed), ["/grp/b_dq", "/grp/c_dq"])
        safe = self._skinned_stage("safe", limb="classicLinear")
        self.assertEqual(UsdUtils.crashing_skins(safe), [])

    def test_live_read_options_refuse_a_stage_the_reader_crashes_on(self):
        from mayatk.env_utils.usd import UsdReadRefused

        path = self._skinned_stage("dq", limb="dualQuaternion")
        with self.assertRaises(UsdReadRefused) as ctx:
            UsdUtils.live_read_options(path)
        self.assertEqual(ctx.exception.prims, ["/grp/limb"])
        self.assertIn("/grp/limb", str(ctx.exception))
        self.assertIn("import", str(ctx.exception).lower(), "no way forward named")

    def test_live_read_options_refuse_a_layer_pxr_cannot_read(self):
        """Measured: handed to the translator, a damaged or empty layer does not fail
        -- it leaves an EMPTY reference node behind. Refused instead, as a plain
        failure (not UsdReadRefused: the import cannot read it either), with pxr's
        C++ source location stripped from the reason."""
        from mayatk.env_utils.usd import UsdReadRefused

        for name, data in (
            ("garbage.usda", b"#usda 1.0\n(\n this is not usd {{{\n"),
            ("empty.usd", b""),
        ):
            with self.subTest(layer=name):
                path = os.path.join(self.tempdir, name)
                with open(path, "wb") as fh:
                    fh.write(data)
                with self.assertRaises(RuntimeError) as ctx:
                    UsdUtils.live_read_options(path)
                self.assertNotIsInstance(ctx.exception, UsdReadRefused)
                message = str(ctx.exception)
                self.assertIn(f"{name} is not a readable USD layer", message)
                self.assertNotIn("Error in '", message)

    def test_live_read_options_pass_a_safe_stage_through(self):
        path = self._skinned_stage("linear", limb="classicLinear")
        self.assertEqual(UsdUtils.live_read_options(path), UsdUtils.file_options())

    def test_live_read_options_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            UsdUtils.live_read_options(os.path.join(self.tempdir, "ghost.usda"))

    def test_a_reference_read_through_them_keeps_its_animation(self):
        cube = cmds.polyCube(name="usd_live_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=24, v=3)
        cmds.select(cube)
        path = os.path.join(self.tempdir, "live.usda")
        cmds.mayaUSDExport(file=path, selection=True, frameRange=(1, 24))
        cmds.file(new=True, force=True)
        cmds.file(
            path, reference=True, namespace="live", **UsdUtils.live_read_options(path)
        )
        self.assertTrue(
            cmds.keyframe("live:usd_live_cube", q=True, timeChange=True),
            "the referenced stage arrived static",
        )


class TestSampledExport(MayaTkTestCase):
    """An animated export writes what ONE ``mayaUSDExport`` pass writes -- pinned
    against mayaUsd itself, prim for prim and sample for sample.

    mayaUsd 0.30 runs every prim writer at every sampled frame, and two interchange
    flags make that real work on prims that never move (``_maya_usd_export`` says
    which), so a sampled export is split: a one-frame pass with every flag, then
    the sampled pass without visibility (and, with ``prune_static``, without the
    static subtrees), merged back with visibility resampled -- mayaUsd's visibility
    rule restated. Production module, 2026-09-27: the export went 944 s -> 638 s
    with the layer unchanged. The scene here holds every visibility shape that pass
    treats differently, each one probed against its own single pass.
    """

    FRAMES = (1.0, 30.0)

    #: The mayaUsds ``UsdUtils._animated_visibility`` restates, on which the split
    #: export was proven equal to one pass: 0.30.0 by these tests and a production
    #: pull diffed sample for sample; 0.32.0 (Maya 2025.3.1) by these tests, its
    #: ``primWriter.cpp`` being 0.30.0's to the byte.
    PROVEN_MAYAUSD = ("0.30.0", "0.32.0")

    def test_a_pose_never_keyed_is_in_no_frame(self):
        """A value set over a driven channel and never keyed shows until the time
        changes, and a saved file opens with it. mayaUsd writes its first frame
        without a change of time where the scene stands on it, so a real rig's part
        was written 130 degrees round on that frame alone (2026-12-07)."""
        from pxr import Usd, UsdGeom

        cube = cmds.polyCube(name="driven_part")[0]
        for frame, value in ((1, 0.0), (30, 29.0)):
            cmds.setKeyframe(cube, attribute="translateX", time=frame, value=value, itt="linear", ott="linear")
        cmds.currentTime(1)
        for flags in ({}, {"frameStride": 1.0}):  # the split export, and one pass
            cmds.setAttr(cube + ".translateX", 50.0)
            path = os.path.join(self.out, "posed.usd")
            UsdUtils.export(
                path,
                options=dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=self.FRAMES, **flags),
                selection_only=False,
            )
            stage = Usd.Stage.Open(path)
            part = UsdGeom.Xformable(next(p for p in stage.Traverse() if p.GetName() == "driven_part"))
            across = [part.GetLocalTransformation(t).ExtractTranslation()[0] for t in (1, 2, 30)]
            self.assertEqual([round(x, 4) for x in across], [0.0, 1.0, 29.0], flags)

    def test_the_visibility_rule_was_proven_on_the_loaded_mayausd(self):
        """A tripwire, not a feature test: the restated visibility writer can only
        be checked at the first frame, and a prim it misses whose first value
        equals the fallback would slip through. So a different mayaUsd fails HERE
        rather than exporting a quietly different layer."""
        loaded = cmds.pluginInfo("mayaUsdPlugin", query=True, version=True)
        self.assertIn(
            loaded,
            self.PROVEN_MAYAUSD,
            f"mayaUsd {loaded} is loaded, but UsdUtils._animated_visibility restates "
            f"UsdMayaPrimWriter::Write of mayaUsd {' and '.join(self.PROVEN_MAYAUSD)}. "
            "Re-read its visibility code (primWriter.cpp), re-run the split-export "
            "equivalence proof (TestSampledExport, and, where that code changed, a "
            "production pull diffed against ONE mayaUSDExport pass: 0 differences), "
            "then add it to PROVEN_MAYAUSD.",
        )

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.out = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "temp_tests",
            "usd_sampled_" + self._testMethodName,
        )
        shutil.rmtree(self.out, ignore_errors=True)
        os.makedirs(self.out)
        self.addCleanup(shutil.rmtree, self.out, True)

    # ---- the scene ----------------------------------------------------------
    @staticmethod
    def _keys(node, attr, pairs, step=True):
        for time, value in pairs:
            cmds.setKeyframe(node, attribute=attr, time=time, value=value)
        if step:
            cmds.keyTangent(node, attribute=attr, outTangentType="step")

    @staticmethod
    def _shape(node):
        return cmds.listRelatives(node, shapes=True, fullPath=True)[0]

    @staticmethod
    def _cube(name, parent):
        node = cmds.polyCube(name=name, constructionHistory=False)[0]
        return cmds.parent(node, parent)[0]

    def _visibility_cases(self):
        """One of every visibility shape mayaUsd 0.30 writes differently, a mover
        with static children, a skinned mesh beside a static prop, a static block."""
        keys, shape, cube = self._keys, self._shape, self._cube
        cmds.playbackOptions(
            animationStartTime=1, animationEndTime=30, minTime=1, maxTime=30
        )
        root = cmds.group(empty=True, name="root")
        # a group: samples only, the fallback-equal default never authored
        blink = cmds.group(empty=True, name="blink_grp", parent=root)
        keys(blink, "visibility", [(1, 1), (10, 0), (20, 1)])
        cube("blink_child", blink)
        # a merged mesh keyed on its TRANSFORM, then on its SHAPE: shape AND parent
        keys(cube("xvis_mesh", root), "visibility", [(1, 0), (8, 1)])
        keys(shape(cube("svis_mesh", root)), "visibility", [(1, 1), (15, 0)])
        hidden = cube("hidden_shape_mesh", root)
        cmds.setAttr(shape(hidden) + ".visibility", 0)
        keys(hidden, "visibility", [(1, 1), (25, 0)])
        # driven through a set-driven key (a node between curve and plug)
        driver = cmds.group(empty=True, name="driver", parent=root)
        keys(driver, "translateX", [(1, 0), (30, 10)], step=False)
        sdk = cmds.group(empty=True, name="sdk_grp", parent=root)
        for value, visible in ((0, 1), (5, 0)):
            cmds.setDrivenKeyframe(
                sdk + ".visibility",
                currentDriver=driver + ".translateX",
                driverValue=value,
                value=visible,
            )
        # an expression: NOT animated to mayaUsd; a flat curve: animated to it
        expr = cmds.group(empty=True, name="expr_grp", parent=root)
        cmds.expression(string="%s.visibility = (frame %% 10) < 5;" % expr)
        keys(
            cmds.group(empty=True, name="flat_hidden", parent=root),
            "visibility",
            [(1, 0), (30, 0)],
        )
        # an unmerged transform (a child beside its shape): a prim per shape
        unmerged = cube("unmerged_mesh", root)
        cmds.group(empty=True, name="um_child", parent=unmerged)
        keys(unmerged, "visibility", [(1, 1), (5, 0), (9, 1)])
        # an instanced shape: both instances
        source = cube("inst_src", root)
        cmds.instance(source, name="inst_dup")
        keys(shape(source), "visibility", [(1, 1), (22, 0)])
        # a curve control, a camera, a locator -- merged shapes of other writers
        for node, pairs in (
            (cmds.circle(name="ctl_crv")[0], [(1, 0), (6, 1)]),
            (cmds.camera(name="cam_vis")[0], [(1, 1), (8, 0)]),
            (cmds.spaceLocator(name="loc_vis")[0], [(1, 1), (12, 0)]),
        ):
            keys(cmds.parent(node, root)[0], "visibility", pairs)
        cmds.setAttr(
            cmds.group(empty=True, name="static_hidden", parent=root) + ".visibility", 0
        )
        mover = cmds.group(empty=True, name="mover", parent=root)
        keys(mover, "translateY", [(1, 0), (30, 5)], step=False)
        for i in range(6):
            cube("static%d" % i, mover if i % 2 else root)
        # a keyed skeleton skinning a cylinder, a static prop in the same SkelRoot
        # (a SkelRoot's extent is written by whichever mesh last changed), and a
        # keyed joint's visibility (the skeleton writer writes none)
        rig = cmds.group(empty=True, name="rig_grp", parent=root)
        cmds.select(clear=True)
        joints = [
            cmds.joint(name="rig_jnt%d" % i, position=(0, i * 2, 0)) for i in range(3)
        ]
        cylinder = cmds.polyCylinder(
            name="rig_skin", height=4, subdivisionsY=4, constructionHistory=False
        )[0]
        cmds.move(0, 2, 0, cylinder)
        cmds.skinCluster(joints, cylinder, toSelectedBones=True)
        cmds.parent(joints[0], rig)
        cmds.parent(cylinder, rig)
        cube("rig_prop", rig)
        self._keys(joints[1], "rotateZ", [(1, 0), (30, 45)], step=False)
        keys(joints[0], "visibility", [(1, 1), (17, 0)])
        block = cmds.group(empty=True, name="static_block", parent=root)
        for i in range(4):
            cmds.move(i, 0, 0, cube("block%d" % i, block))
        cmds.currentTime(12)  # defaults are read HERE, not at frame one

    # ---- the export and its reference ---------------------------------------
    def _export(self, selection_only=False, prune_static=False, **flags):
        """``(path, calls)``: the split export, every ``mayaUSDExport`` recorded as
        ``(flags, {static node: intermediateObject at the call})``."""
        from unittest import mock

        real = cmds.mayaUSDExport
        calls = []
        watched = [n for n in ("static_block", "rig_prop") if cmds.objExists(n)]

        def record(**kwargs):
            calls.append(
                (
                    {k: v for k, v in kwargs.items() if k != "file"},
                    {n: cmds.getAttr(n + ".intermediateObject") for n in watched},
                )
            )
            return real(**kwargs)

        path = os.path.join(self.out, "sampled.usd")
        options = dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=self.FRAMES)
        options.update(flags)
        with mock.patch("maya.cmds.mayaUSDExport", side_effect=record):
            UsdUtils.export(
                path,
                options=options,
                selection_only=selection_only,
                material_names="shading_group",
                prune_static=prune_static,
            )
        return path, calls

    def _one_pass(self, selection_only=False, **flags):
        path = os.path.join(self.out, "one_pass.usd")
        options = dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, **flags)
        cmds.mayaUSDExport(
            file=path, selection=selection_only, frameRange=self.FRAMES, **options
        )
        return path

    @staticmethod
    def _usd_state(path):
        """Every prim's type and child order, every attribute's authored default,
        time samples and connections, every relationship's targets, and the layer's
        time range, keyed by path. Property ORDER is not compared: Usd never
        exposes it (a prim lists its properties by name), and a spec grafted in
        lands last."""
        from pxr import Sdf

        def plain(value):
            if isinstance(value, str) or not hasattr(value, "__len__"):
                return value
            return tuple(plain(v) for v in value)

        layer = Sdf.Layer.FindOrOpen(str(path))
        layer.Reload()
        found = []
        layer.Traverse(layer.pseudoRoot.path, found.append)
        state = {"<range>": (layer.startTimeCode, layer.endTimeCode)}
        for p in found:
            spec = layer.GetObjectAtPath(p)
            if p.IsPrimPath():
                state[str(p)] = (spec.typeName, tuple(spec.nameChildren.keys()))
            elif isinstance(spec, Sdf.AttributeSpec):
                state[str(p)] = (
                    plain(spec.default) if spec.HasDefaultValue() else None,
                    tuple(
                        (t, plain(layer.QueryTimeSample(p, t)))
                        for t in layer.ListTimeSamplesForPath(p)
                    ),
                    tuple(spec.connectionPathList.GetAddedOrExplicitItems()),
                )
            elif isinstance(spec, Sdf.RelationshipSpec):
                state[str(p)] = tuple(spec.targetPathList.GetAddedOrExplicitItems())
        return state

    def _assert_one_pass(self, mine, theirs, tracks_at_least=11):
        """*mine* is *theirs*, which samples at least *tracks_at_least* attributes
        (a value that never changes is a default); returns ``(sampled attributes,
        samples)``."""
        a, b = self._usd_state(mine), self._usd_state(theirs)
        self.assertEqual(sorted(set(a) ^ set(b)), [], "prims/properties differ")
        self.assertEqual(
            {k: (a[k], b[k]) for k in b if a[k] != b[k]}, {}, "values differ"
        )
        tracks = [v for v in b.values() if isinstance(v, tuple) and len(v) == 3]
        tracks = [v for v in tracks if v[1]]
        self.assertGreaterEqual(len(tracks), tracks_at_least, "the scene must sample for real")
        return len(tracks), sum(len(v[1]) for v in tracks)

    def _sampled_visibility(self, path):
        state = self._usd_state(path)
        return sorted(k for k, v in state.items() if k.endswith(".visibility") and v[1])

    # ---- the tests ----------------------------------------------------------
    def test_a_sampled_export_writes_what_one_pass_writes(self):
        self._visibility_cases()
        path, calls = self._export()
        self.assertEqual(cmds.currentTime(query=True), 12)
        shared = dict(
            UsdUtils.INTERCHANGE_EXPORT_OPTIONS,
            exportBlendShapes=False,
            staticSingleSample=False,
        )
        self.assertEqual(
            [flags for flags, _ in calls],
            [
                dict(shared, selection=False, frameRange=(1.0, 1.0)),
                dict(
                    shared,
                    selection=False,
                    frameRange=self.FRAMES,
                    exportVisibility=False,
                ),
            ],
            "a one-frame pass with every flag, then the sampled pass without "
            "visibility (and without blendshapes: the scene has none); lone "
            "samples are made defaults in the merge, never in a pass",
        )
        self.assertEqual(sorted(os.listdir(self.out)), ["sampled.usd"])
        attrs, samples = self._assert_one_pass(path, self._one_pass())
        # 12 sampled visibility tracks: blink, xvis, svis, hidden-shape, sdk, the
        # unmerged transform AND its shape's own prim, both instances, curve,
        # camera, locator (flat_hidden: a default only; the expression and the
        # joint: nothing).
        self.assertEqual(len(self._sampled_visibility(path)), 12)
        print(f"  split == one pass: {attrs} sampled attributes, {samples} samples")

    def test_a_selection_export_samples_its_own_scope(self):
        """Visibility keyed OUTSIDE the selection must not stop the split; inside
        it, the selected node, its descendants and its ancestors all count."""
        self._visibility_cases()
        cmds.select(["|root|blink_grp", "|root|unmerged_mesh", "|root|mover"])
        path, calls = self._export(selection_only=True)
        self.assertEqual(len(calls), 2, [flags for flags, _ in calls])
        cmds.select(["|root|blink_grp", "|root|unmerged_mesh", "|root|mover"])
        # The three visibility tracks below and the mover's translate.
        self._assert_one_pass(path, self._one_pass(selection_only=True), tracks_at_least=4)
        self.assertEqual(
            self._sampled_visibility(path),
            [
                "/root/blink_grp.visibility",
                "/root/unmerged_mesh.visibility",
                "/root/unmerged_mesh/unmerged_meshShape.visibility",
            ],
        )

    def test_prune_static_leaves_static_subtrees_out_and_writes_one_pass(self):
        """The sampled pass runs without the subtrees that never move -- here a
        static block and a static prop inside the SkelRoot, whose extent follows
        the last mesh written -- and every flag is back afterwards."""
        self._visibility_cases()
        path, calls = self._export(prune_static=True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], {"static_block": False, "rig_prop": False})
        self.assertEqual(
            calls[1][1],
            {"static_block": True, "rig_prop": True},
            "the sampled pass must run with the static subtrees left out",
        )
        self.assertFalse(cmds.getAttr("static_block.intermediateObject"))
        self.assertFalse(cmds.getAttr("rig_prop.intermediateObject"))
        self._assert_one_pass(path, self._one_pass())

    def test_blendshapes_stay_where_the_scene_has_one(self):
        """The blendshape flag is dropped only when NO mesh could export one."""
        cmds.playbackOptions(
            animationStartTime=1, animationEndTime=30, minTime=1, maxTime=30
        )
        group = cmds.group(empty=True, name="bs_grp")
        base = cmds.polyPlane(name="bs_base", constructionHistory=False)[0]
        target = cmds.polyPlane(name="bs_target", constructionHistory=False)[0]
        cmds.move(0, 1, 0, target + ".vtx[0]", relative=True)
        blend = cmds.blendShape(target, base, name="bs")[0]
        cmds.delete(target)
        cmds.parent(base, group)
        cmds.setKeyframe(blend, attribute="w[0]", time=1, value=0.0)
        cmds.setKeyframe(blend, attribute="w[0]", time=30, value=1.0)
        self._keys(group, "visibility", [(1, 1), (10, 0)])
        cmds.currentTime(1)
        path, calls = self._export()
        self.assertTrue(all(flags["exportBlendShapes"] for flags, _ in calls), calls)
        state = self._usd_state(path)
        weights = [k for k in state if k.endswith(".blendShapeWeights")]
        self.assertTrue(weights and all(len(state[k][1]) > 1 for k in weights))
        a, b = self._usd_state(path), self._usd_state(self._one_pass())
        self.assertEqual(
            {k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)},
            {},
        )

    def test_a_verdict_that_misses_falls_back_to_one_pass(self):
        """The restated visibility rule is checked against mayaUsd's own on the
        first frame. Should it miss a prim (a newer mayaUsd, a node kind never
        probed), the export runs as ONE pass -- slower, never different."""
        from unittest import mock

        self._visibility_cases()
        with mock.patch.object(UsdUtils, "_animated_visibility", return_value={}):
            path, calls = self._export(prune_static=True)
        self.assertEqual(len(calls), 3, [flags for flags, _ in calls])
        self.assertEqual(calls[-1][0]["frameRange"], self.FRAMES)
        self.assertTrue(calls[-1][0]["exportVisibility"])
        self.assertFalse(any(calls[-1][1].values()), "a fallback prunes nothing")
        self._assert_one_pass(path, self._one_pass())

    def test_an_attribute_that_never_changes_is_a_default_maya_reads(self):
        """REGRESSION (2026-12-05, the test course): mayaUsd's sparse writer
        gives an attribute it samples, whose value never changes, one sample at
        the first frame and no default -- here a mesh whose history is keyed
        flat and a group keyed in place -- and Maya's own import then assigns
        the mesh no UV set ("Unable to retrieve and assign data for UV set
        <map1>"). Every USD written from Maya states such an attribute as a
        default, the split export too (``staticSingleSample``, held equal to
        one pass of it). Added: 2026-12-09"""
        import maya.api.OpenMaya as om
        from pxr import Sdf

        cmds.playbackOptions(animationStartTime=1, animationEndTime=10, minTime=1, maxTime=10)
        cube, make = cmds.polyCube(name="still_cube")
        group = cmds.group(empty=True, name="still_grp")
        mover = cmds.polyCube(name="mover", constructionHistory=False)[0]
        for frame in (1, 10):
            cmds.setKeyframe(make, attribute="width", time=frame, value=2.0)
            cmds.setKeyframe(group, attribute="translateX", time=frame, value=3.0)
        self._keys(mover, "translateY", [(1, 0), (10, 5)], step=False)
        cmds.currentTime(1)
        path, calls = self._export()
        self.assertEqual(len(calls), 2, "the split export, not one pass")
        layer = Sdf.Layer.FindOrOpen(path)
        layer.Reload(True)
        found = []
        layer.Traverse(layer.pseudoRoot.path, found.append)
        lone = [
            str(p)
            for p in found
            if p.IsPropertyPath() and layer.GetNumTimeSamplesForPath(p) == 1
        ]
        self.assertEqual(lone, [])
        self.assertTrue(layer.GetAttributeAtPath("/still_cube.primvars:map1").HasDefaultValue())
        self.assertEqual(len(layer.ListTimeSamplesForPath("/mover.xformOp:translate")), 10)
        a, b = self._usd_state(path), self._usd_state(self._one_pass())
        self.assertEqual({k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)}, {})
        cmds.file(new=True, force=True)
        said = []
        callback = om.MCommandMessage.addCommandOutputCallback(lambda message, *_: said.append(message))
        try:
            UsdUtils.import_scene(path)
        finally:
            om.MMessage.removeCallback(callback)
        self.assertEqual([m for m in said if "UV set" in m], [])
        mesh = cmds.ls("still_cube*", type="mesh", long=True)[0]
        self.assertEqual(cmds.polyEvaluate(mesh, uvcoord=True, uvSetName="map1"), 14)

    def test_a_flag_that_moves_prims_exports_in_one_pass(self):
        """The split finds prims by DAG path: a flag that puts them elsewhere
        (here namespaces stripped) sends the export through one plain pass."""
        self._visibility_cases()
        _, calls = self._export(stripNamespaces=True)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0]["exportVisibility"])

    def test_lone_samples_are_made_defaults_after_the_passes(self):
        """``staticSingleSample`` in the one-frame pass would write its lone
        samples as defaults, so that pass would no longer show what moves: an
        expression-driven transform (not animated to ``MAnimUtil``) read as
        static, sat out the sampled pass under ``prune_static``, and shipped
        frozen (measured: its translate a default where one pass samples 30
        frames). So both passes run without it and the merge takes it."""
        cmds.playbackOptions(
            animationStartTime=1, animationEndTime=30, minTime=1, maxTime=30
        )
        group = cmds.group(empty=True, name="quiet_grp")
        cube = cmds.parent(cmds.polyCube(name="expr_cube", ch=False)[0], group)[0]
        cmds.expression(string="%s.translateY = frame * 0.5;" % cube)
        mover = cmds.group(empty=True, name="mover")
        self._keys(mover, "translateX", [(1, 0), (30, 5)], step=False)
        path, calls = self._export(prune_static=True, staticSingleSample=True)
        self.assertEqual(
            [flags["staticSingleSample"] for flags, _ in calls], [False, False]
        )
        a = self._usd_state(path)
        b = self._usd_state(self._one_pass(staticSingleSample=True))
        self.assertEqual(
            {k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)},
            {},
        )
        self.assertEqual(len(a["/quiet_grp/expr_cube.xformOp:translate"][1]), 30)


class _AuthoredLayers(MayaTkTestCase):
    """Layers written with pxr alone: what a file neither DCC wrote looks like."""

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="usd_authored_")

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    def _default_tangents(self, in_type, out_type):
        """Set the session's default key tangents for this test; what they were
        comes back after it (they outlive a new scene, and later modules key
        with them)."""
        prior = (
            cmds.keyTangent(query=True, g=True, inTangentType=True)[0],
            cmds.keyTangent(query=True, g=True, outTangentType=True)[0],
        )
        self.addCleanup(
            cmds.keyTangent, g=True, inTangentType=prior[0], outTangentType=prior[1]
        )
        cmds.keyTangent(g=True, inTangentType=in_type, outTangentType=out_type)

    def _new_stage(self, name):
        """A fresh stage at ``<tempdir>/<name>``; mayaUsd keeps a read layer
        alive, so a path this session already holds is cleared, not re-created."""
        from pxr import Sdf, Usd

        path = os.path.join(self.tempdir, name).replace("\\", "/")
        layer = Sdf.Layer.Find(path)
        if layer is not None:
            layer.Clear()
            return path, Usd.Stage.Open(layer)
        return path, Usd.Stage.CreateNew(path)

    @staticmethod
    def _quad(stage, path):
        from pxr import UsdGeom

        mesh = UsdGeom.Mesh.Define(stage, path)
        mesh.CreatePointsAttr([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)])
        mesh.CreateFaceVertexCountsAttr([4])
        mesh.CreateFaceVertexIndicesAttr([0, 1, 2, 3])
        mesh.CreateSubdivisionSchemeAttr("none")
        return mesh

    @staticmethod
    def _material(stage, path, shader="surface"):
        from pxr import Gf, Sdf, UsdShade

        material = UsdShade.Material.Define(stage, path)
        node = UsdShade.Shader.Define(stage, f"{path}/{shader}")
        node.CreateIdAttr("UsdPreviewSurface")
        node.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(
            Gf.Vec3f(0.4, 0.4, 0.45)
        )
        material.CreateSurfaceOutput().ConnectToSource(node.ConnectableAPI(), "surface")
        return material

    def _kit(self, name, materials):
        """``/kit`` holding one quad per ``{material prim: shader prim}`` entry,
        each bound to its material under ``/kit/mtl``."""
        from pxr import UsdShade

        path, stage = self._new_stage(name)
        stage.DefinePrim("/kit", "Xform")
        for index, (material, shader) in enumerate(materials.items()):
            mesh = self._quad(stage, f"/kit/part{index}")
            bound = self._material(stage, f"/kit/mtl/{material}", shader)
            UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(bound)
        stage.GetRootLayer().defaultPrim = "kit"
        stage.GetRootLayer().Save()
        return path

    @staticmethod
    def _shading(nodes):
        """``{shading group: its surface shader}`` among *nodes*."""
        pairs = {}
        for group in cmds.ls(nodes, exactType="shadingEngine") or []:
            shaders = cmds.listConnections(
                f"{group}.surfaceShader", source=True, destination=False
            )
            pairs[group] = shaders[0] if shaders else None
        return pairs


class TestForeignLayerImport(_AuthoredLayers):
    """What ``import_scene`` owes a layer neither DCC wrote: the motion the file
    states between its samples, and each material under its own name."""

    def test_a_light_lands_as_its_prim_states_it(self):
        """Bug: mayaUsd reads a light its own way, so a plain import landed each
        one wrong -- on a meter stage an intensity 10,000 times low, an area's
        size and a sun's angle its own defaults, a disk as nothing (measured
        2026-12-15, 0.30); only the Blender bridge put its lights right. A root
        Maya renames on a clash is its prim's still. Fixed: 2026-12-15"""
        import mayatk as mtk

        path, stage = self._new_stage("lights.usda")
        from pxr import UsdGeom, UsdLux

        UsdGeom.SetStageMetersPerUnit(stage, 1.0)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
        UsdGeom.Xform.Define(stage, "/rig")
        stated = {
            "area": {"type": "RectLight", "intensity": 38.0, "normalize": True, "width": 0.8, "height": 0.4},
            "disk": {"type": "DiskLight", "intensity": 12.0, "normalize": True, "radius": 0.3},
            "sun": {"type": "DistantLight", "intensity": 3.0, "angle": 2.0, "normalize": True},
        }
        for index, (name, statement) in enumerate(stated.items()):
            light = getattr(UsdLux, statement["type"]).Define(stage, f"/rig/{name}")
            UsdGeom.XformCommonAPI(light).SetTranslate((index, 0.0, 3.0))
        UsdGeom.Xform.Define(stage, "/rig/disk/flag")  # what hangs under one lands too
        stage.GetRootLayer().Save()
        ptk.UsdLightPass.apply(path, [ptk.LightTransfer.entry(["rig", n], s) for n, s in stated.items()])

        def landed(nodes):
            pairs, _said = mtk.LightStatements.read(cmds.ls(nodes, long=True))
            return {
                n.split("|")[-2 if cmds.objectType(n, isAType="shape") else -1]: ptk.LightStatement.resolved(s)
                for n, s in pairs
            }

        cmds.group(empty=True, name="rig")  # Maya renames the file's
        new = UsdUtils.import_scene(path)
        self.assertEqual([n for n in new if not cmds.objExists(n)], [])
        # The name it takes is the file's, never a copy's the import read.
        self.assertTrue(cmds.ls("lights_rig"), new)
        got = landed(new)
        self.assertEqual(sorted(got), sorted(stated))
        for name, statement in stated.items():
            for key, value in statement.items():
                with self.subTest(light=name, key=key):
                    if isinstance(value, float):
                        self.assertAlmostEqual(got[name][key] / value, 1.0, places=3)
                    else:
                        self.assertEqual(got[name][key], value)
        self.assertTrue([n for n in new if n.endswith("|disk|flag")])
        lit = set(new).intersection(cmds.ls(mtk.LightUtils.all_lights(), long=True))
        self.assertEqual(len(lit), 3, "the list holds the lights it built")
        area = next(n for n in cmds.ls(new, type="transform", long=True) if n.endswith("|area"))
        self.assertAlmostEqual(cmds.xform(area, query=True, worldSpace=True, translation=True)[1], 300.0, places=2)

    def test_a_light_that_does_not_build_never_costs_the_import(self):
        """Each light's build stands alone: one that raises is named in the log,
        and the rest of the file lands, the other lights as stated."""
        from unittest import mock

        import mayatk as mtk

        path, stage = self._new_stage("one_bad_light.usda")
        from pxr import UsdGeom, UsdLux

        UsdGeom.Xform.Define(stage, "/rig")
        UsdLux.SphereLight.Define(stage, "/rig/bad")
        UsdLux.SphereLight.Define(stage, "/rig/good")
        stage.GetRootLayer().Save()
        build = mtk.LightStatements.build

        def failing(node, *args, **kwargs):
            if node.endswith("bad"):
                raise RuntimeError("no such light")
            return build(node, *args, **kwargs)

        with mock.patch.object(mtk.LightStatements, "build", side_effect=failing) as built:
            with self.assertLogs("mayatk.env_utils.usd", level="INFO") as said:
                new = UsdUtils.import_scene(path)
        self.assertEqual(built.call_count, 2)
        self.assertIn("was left as imported: no such light", "\n".join(said.output))
        self.assertEqual(
            {n.rsplit("|", 1)[-1] for n in cmds.ls(new, type="transform", long=True)},
            {"rig", "bad", "good"},
        )

    def test_a_packages_textures_come_out_into_the_project(self):
        """mayaUsd reads a ``.usdz``'s textures out of it only when asked: left
        to its default every file node named ``./textures/<map>``, a file that
        is nowhere (measured 2026-12-05, mayaUsd 0.30: a delivery of 25 maps
        came in with none on disk). ``import_scene`` asks, into the project's
        folder for that file's media."""
        self._assert_package_textures_come_out()

    def test_a_package_read_through_a_copy_brings_its_textures_too(self):
        """A package whose LOD variant sets are expanded is imported from the
        expanded copy (``UsdLayers.expand_lod_variants``), a layer that is no
        package: the copy names each map by its path in the package, so mayaUsd
        still finds it there and brings it out into the project (measured
        2026-12-06, mayaUsd 0.30, against a review's suspicion that it would
        not). Added: 2026-12-06"""
        self._assert_package_textures_come_out(lod=True)

    def test_a_driver_nothing_animates_samples_no_frame(self):
        """A constraint in a scene where nothing reads time holds one pose, so
        the USD export samples none (the template asks ``_reads_time`` before
        its copy; the engine asks itself). Measured on a real rig with no
        animation, on the FBX route: 595 objects on 11,251 frames, a 166 MB
        file that is 4.7 MB as a still. Added: 2026-12-06 (review)"""
        from mayatk.env_utils.usd import UsdUtils

        cmds.playbackOptions(
            animationStartTime=1, animationEndTime=50, minTime=1, maxTime=50
        )
        target, follower = cmds.spaceLocator()[0], cmds.polyCube()[0]
        cmds.parentConstraint(target, follower)
        self.assertIsNone(UsdUtils.sampling_frame_range())
        self.assertIsNone(UsdUtils.sampling_frame_range([follower]))

    def _assert_package_textures_come_out(self, lod=False):
        """Package a textured quad (*lod*: beside a ``LOD`` variant set) and
        import it into a project: its file node names a map on disk, in the
        project's folder for that file's media."""
        from pxr import Sdf, UsdGeom, UsdShade

        project = os.path.join(self.tempdir, "project")
        ptk.Workspace.create(project)
        previous = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, previous, openWorkspace=True)
        cmds.workspace(project.replace(os.sep, "/"), openWorkspace=True)

        os.makedirs(os.path.join(self.tempdir, "crate", "textures"))
        with open(os.path.join(self.tempdir, "crate", "textures", "wood.png"), "wb") as fh:
            fh.write(
                ptk.ImgUtils.encode_png(bytes((255, 255, 255, 255)), 1, 1)
            )
        path, stage = self._new_stage("crate/crate.usdc")
        stage.DefinePrim("/crate", "Xform")
        mesh = self._quad(stage, "/crate/box")
        UsdGeom.PrimvarsAPI(mesh).CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.faceVarying
        ).Set([(0, 0), (1, 0), (1, 1), (0, 1)])
        material = self._material(stage, "/crate/mtl/wood")
        reader = UsdShade.Shader.Define(stage, "/crate/mtl/wood/uv")
        reader.CreateIdAttr("UsdPrimvarReader_float2")
        reader.CreateInput("varname", Sdf.ValueTypeNames.Token).Set("st")
        texture = UsdShade.Shader.Define(stage, "/crate/mtl/wood/map")
        texture.CreateIdAttr("UsdUVTexture")
        texture.CreateInput("file", Sdf.ValueTypeNames.Asset).Set("./textures/wood.png")
        texture.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(
            reader.ConnectableAPI(), "result"
        )
        UsdShade.Shader.Get(stage, "/crate/mtl/wood/surface").CreateInput(
            "diffuseColor", Sdf.ValueTypeNames.Color3f
        ).ConnectToSource(texture.ConnectableAPI(), "rgb")
        UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(material)
        if lod:
            levels = stage.DefinePrim("/crate/lid", "Xform").GetVariantSets().AddVariantSet("LOD")
            for level in ("LOD0", "LOD1"):
                levels.AddVariant(level)
                levels.SetVariantSelection(level)
                with levels.GetVariantEditContext():
                    self._quad(stage, f"/crate/lid/{level.lower()}")
            levels.SetVariantSelection("LOD0")
        stage.GetRootLayer().defaultPrim = "crate"
        stage.GetRootLayer().Save()
        del stage, mesh, material, reader, texture
        package = ptk.UsdDelivery.package(
            path, os.path.join(self.tempdir, "out", "crate.usdz")
        )["path"]
        self.assertIn("textures/wood.png", ptk.UsdFile.list_package(package))
        if lod:
            self.assertTrue(ptk.UsdLayers.expand_lod_variants(package))

        nodes = UsdUtils.import_scene(package)
        (file_node,) = cmds.ls(nodes, type="file")
        named = os.path.normpath(cmds.getAttr(file_node + ".fileTextureName"))
        self.assertTrue(os.path.isfile(named), named)
        home = os.path.join(ptk.Workspace.load(project).source_images_dir, "crate")
        self.assertEqual(
            os.path.normcase(os.path.dirname(named)), os.path.normcase(os.path.normpath(home))
        )

    def test_a_stage_lands_at_the_size_it_states_by_default(self):
        """mayaUsd converts no unit: a meter stage read as Maya's centimeters
        landed 100x small (measured 2026-12-02: a CAD master's screw at 0.005
        for 0.5 cm). ``import_scene`` conforms by default."""
        from pxr import Gf, UsdGeom

        path, stage = self._new_stage("metres.usda")
        UsdGeom.SetStageMetersPerUnit(stage, 1.0)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
        UsdGeom.Xform.Define(stage, "/marker").AddTranslateOp().Set(Gf.Vec3d(1, 0, 0))
        stage.GetRootLayer().Save()

        UsdUtils.import_scene(path)
        (marker,) = cmds.ls("marker", long=True)
        self.assertAlmostEqual(cmds.xform(marker, q=True, ws=True, t=True)[0], 100.0, places=4)

    def test_ctrl_z_after_the_import_finds_nothing_to_unpick(self):
        """Maya's import clears the undo queue and cannot be undone, so the
        conform recorded after it was a Ctrl+Z that put the stage back at a
        hundredth of its size."""
        from pxr import Gf, UsdGeom

        path, stage = self._new_stage("metres_undo.usda")
        UsdGeom.SetStageMetersPerUnit(stage, 1.0)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
        UsdGeom.Xform.Define(stage, "/marker").AddTranslateOp().Set(Gf.Vec3d(1, 0, 0))
        stage.GetRootLayer().Save()
        prior = cmds.undoInfo(q=True, state=True)
        cmds.undoInfo(state=True, infinity=True)
        self.addCleanup(cmds.undoInfo, state=prior)

        UsdUtils.import_scene(path)

        with self.assertRaises(RuntimeError):  # There are no more commands to undo.
            cmds.undo()
        (marker,) = cmds.ls("marker", long=True)
        self.assertAlmostEqual(cmds.xform(marker, q=True, ws=True, t=True)[0], 100.0, places=4)

    def test_sparse_samples_read_as_usd_interpolates_them(self):
        """USD is linear between samples. mayaUsd's reader keys with Maya's
        GLOBAL default tangent, so under the stock ``auto`` a two-sample move
        eased (measured 2026-11-13: 103.429 at frame 2 where the file says
        111.111). The import reads linear and puts the default back."""
        from pxr import Gf, UsdGeom

        path, stage = self._new_stage("sparse.usda")
        stage.SetStartTimeCode(1)
        stage.SetEndTimeCode(10)
        mover = UsdGeom.Xform.Define(stage, "/mover")
        move = mover.AddTranslateOp()
        move.Set(Gf.Vec3d(0, 100, 0), 1)
        move.Set(Gf.Vec3d(0, 200, 0), 10)
        stage.GetRootLayer().Save()
        stated = stage.GetPrimAtPath("/mover").GetAttribute("xformOp:translate").Get(2)

        self._default_tangents("auto", "spline")
        UsdUtils.import_scene(path)
        self.assertAlmostEqual(
            cmds.getAttr("mover.translateY", time=2), stated[1], places=3
        )
        self.assertEqual(
            (
                cmds.keyTangent(query=True, g=True, inTangentType=True),
                cmds.keyTangent(query=True, g=True, outTangentType=True),
            ),
            (["auto"], ["spline"]),
            "the user's default tangents are theirs: back as they were",
        )

    def test_the_default_tangents_come_back_when_the_read_fails(self):
        from unittest import mock

        path = self._kit("fails.usda", {"steel": "surface"})
        self._default_tangents("spline", "spline")
        with mock.patch.object(cmds, "file", side_effect=RuntimeError("no read")):
            with self.assertRaises(RuntimeError):
                UsdUtils.import_scene(path)
        self.assertEqual(
            cmds.keyTangent(query=True, g=True, inTangentType=True), ["spline"]
        )

    def test_an_imported_material_is_named_on_its_shader_and_survives_an_export(self):
        """mayaUsd puts the Material prim's name on the shading group and the
        Shader prim's on the shader (``surface``, ``surface1``); the export names
        a Material after its SHADER, so the round trip wrote ``surface`` and
        ``surface1`` (measured 2026-11-13). The import gives the shader the
        material's name and the group ``<name>SG``, Maya's own spelling."""
        from pxr import Usd

        path = self._kit("named.usda", {"steel": "surface", "rubber": "surface"})
        new_nodes = UsdUtils.import_scene(path)
        self.assertEqual(
            self._shading(new_nodes), {"steelSG": "steel", "rubberSG": "rubber"}
        )
        self.assertTrue(
            all(cmds.objExists(n) for n in new_nodes), "the returned names are live"
        )
        self.assertTrue({"steel", "steelSG"} <= set(new_nodes))

        out = UsdUtils.export(
            os.path.join(self.tempdir, "named_out.usda"), objects=["kit"]
        )
        stage = Usd.Stage.Open(out)
        self.assertEqual(
            sorted(p.GetName() for p in stage.Traverse() if p.GetTypeName() == "Material"),
            ["rubber", "steel"],
        )

    def test_the_reader_s_own_names_stay_on_request(self):
        path = self._kit("raw.usda", {"steel": "surface"})
        new_nodes = UsdUtils.import_scene(path, material_names="shading_group")
        self.assertEqual(self._shading(new_nodes), {"steel": "surface"})

    def test_a_material_named_as_its_shader_keeps_the_name(self):
        """Our own export writes ``Material steel`` holding ``Shader steel``.
        Maya cannot name both nodes ``steel``: the shader takes it and the group
        arrives ``steel1``, which is no material's name."""
        path = self._kit("same.usda", {"steel": "steel"})
        self.assertEqual(
            self._shading(UsdUtils.import_scene(path)), {"steelSG": "steel"}
        )

    def test_a_material_whose_own_name_ends_in_a_digit_keeps_it(self):
        """``Material steel1`` holding ``Shader steel`` reads exactly like the
        clash above (group ``steel1``, shader ``steel``); the layer tells them
        apart, and here the material really is ``steel1``."""
        path = self._kit("digit.usda", {"steel1": "steel"})
        self.assertEqual(
            self._shading(UsdUtils.import_scene(path)), {"steel1SG": "steel1"}
        )

    def test_a_layer_in_maya_s_own_spelling_is_left_as_it_reads(self):
        path = self._kit("maya_spelled.usda", {"steelSG": "steel"})
        self.assertEqual(
            self._shading(UsdUtils.import_scene(path)), {"steelSG": "steel"}
        )

    def test_an_unknown_material_names_is_refused(self):
        """A misspelt value would pass for ``"shading_group"`` and say nothing."""
        path = self._kit("typo.usda", {"steel": "surface"})
        with self.assertRaises(ValueError):
            UsdUtils.import_scene(path, material_names="shaders")
        cube = cmds.polyCube(name="typo_cube")[0]
        with self.assertRaises(ValueError):
            UsdUtils.export(
                os.path.join(self.tempdir, "typo_out.usda"),
                objects=[cube],
                material_names="shadingGroup",
            )
        self.assertFalse(os.path.exists(os.path.join(self.tempdir, "typo_out.usda")))

    def test_names_stay_inside_the_import_s_namespace(self):
        """``cmds.rename`` with a bare name moves a node OUT of its namespace
        (measured): the new names carry the node's own."""
        path = self._kit("spaced.usda", {"steel": "surface"})
        new_nodes = UsdUtils.import_scene(path, namespace="kit_ns")
        self.assertEqual(self._shading(new_nodes), {"kit_ns:steelSG": "kit_ns:steel"})


class TestSingleRoot(_AuthoredLayers):
    """A deliverable another stage can reference whole: a reference takes the
    default prim alone, so several roots (or materials beside the root) are lost
    through it (measured 2026-11-13: 1 of 2 meshes, no material)."""

    @staticmethod
    def _through_a_reference(path):
        """``(meshes, meshes whose bound material arrives)`` on a stage that
        references *path* the way an assembly would."""
        from pxr import Usd, UsdShade

        stage = Usd.Stage.CreateInMemory()
        stage.DefinePrim("/placed").GetReferences().AddReference(path)
        meshes = [p for p in stage.Traverse() if p.GetTypeName() == "Mesh"]
        bound = [
            m
            for m in meshes
            if UsdShade.MaterialBindingAPI(m).ComputeBoundMaterial()[0]
        ]
        return len(meshes), len(bound)

    def test_a_skeleton_or_a_skinned_mesh_at_the_scenes_root_is_written(self):
        """mayaUsd makes a parent of the skin the SkelRoot, and refused the
        whole export where the scene's root holds it: a character beside its
        joints, the commonest layout there is. The delivery's one root prim is
        that parent. Added: 2026-12-06"""
        from pxr import Usd

        for grouped in ((), ("root_jnt",), ("body",)):
            with self.subTest(grouped=grouped):
                cmds.file(new=True, force=True)
                root = cmds.joint(position=(0, 0, 0), name="root_jnt")
                tip = cmds.joint(position=(0, 2, 0), name="tip_jnt")
                body = cmds.polyCube(name="body", constructionHistory=False)[0]
                cmds.skinCluster(root, tip, body, toSelectedBones=True)
                for frame, angle in ((1, 0), (10, 45)):
                    cmds.setKeyframe(tip, attribute="rotateZ", time=frame, value=angle)
                for each in grouped:
                    cmds.group(each, name=f"{each}_grp")
                path = UsdUtils.export(
                    os.path.join(self.tempdir, f"char{len(grouped)}{''.join(grouped)}.usdc"),
                    objects=cmds.ls(assemblies=True, long=True)[-2:],
                    options=dict(UsdUtils.DELIVERABLE_EXPORT_OPTIONS, frameRange=(1, 10)),
                    single_root=True,
                )
                stage = Usd.Stage.Open(path)
                roots = [str(p.GetPath()) for p in stage.GetPseudoRoot().GetChildren()]
                name = os.path.splitext(os.path.basename(path))[0]
                self.assertEqual(roots, [f"/{name}"])
                self.assertEqual(stage.GetDefaultPrim().GetPath(), f"/{name}")
                kinds = {p.GetName(): str(p.GetTypeName()) for p in stage.Traverse()}
                self.assertEqual((kinds["root_jnt"], kinds["body"], kinds[name]), ("Skeleton", "Mesh", "SkelRoot"))
                (skinned,) = [p for p in stage.Traverse() if p.GetName() == "body"]
                self.assertTrue(skinned.GetAttribute("primvars:skel:jointIndices").HasAuthoredValue())

    def test_blend_shapes_at_the_scenes_root_are_written(self):
        """Blend shapes are a skeleton's in USD, and need the same parent: a mesh with
        them and no skin, at the scene's root, refused the whole export, skins
        written or not. Added: 2026-12-17"""
        from pxr import Usd

        target = cmds.polyCube(name="target")[0]
        cmds.move(0, 2, 0, f"{target}.vtx[0]", relative=True)
        base = cmds.polyCube(name="shaped")[0]
        cmds.blendShape(target, base, name="shapes")
        for name, options in (("skels", {}), ("no_skins", dict(exportSkin="none"))):
            with self.subTest(name=name):
                path = UsdUtils.export(
                    os.path.join(self.tempdir, f"{name}.usda"),
                    options=dict(UsdUtils.DELIVERABLE_EXPORT_OPTIONS, **options),
                    selection_only=False,
                    single_root=True,
                )
                stage = Usd.Stage.Open(path)
                kinds = [str(p.GetTypeName()) for p in stage.Traverse()]
                self.assertEqual((kinds.count("Mesh"), kinds.count("BlendShape")), (2, 1), kinds)

    def test_an_export_of_two_roots_is_kept_whole_through_a_reference(self):
        from pxr import Usd

        left = cmds.polyCube(name="left_part")[0]
        right = cmds.polyCube(name="right_part")[0]
        shader = cmds.shadingNode("standardSurface", asShader=True, name="shared_mat")
        group = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="shared_matSG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader", force=True)
        cmds.sets([left, right], edit=True, forceElement=group)

        flat = UsdUtils.export(
            os.path.join(self.tempdir, "flat.usda"), objects=[left, right]
        )
        self.assertEqual(
            self._through_a_reference(flat), (1, 0), "the loss this pass repairs"
        )

        out = UsdUtils.export(
            os.path.join(self.tempdir, "wall_kit.usda"),
            objects=[left, right],
            single_root=True,
        )
        self.assertEqual(self._through_a_reference(out), (2, 2))
        stage = Usd.Stage.Open(out)
        self.assertEqual(
            [p.GetName() for p in stage.GetPseudoRoot().GetChildren()], ["wall_kit"]
        )
        self.assertEqual(str(stage.GetDefaultPrim().GetPath()), "/wall_kit")
        self.assertTrue(stage.GetPrimAtPath("/wall_kit/left_part"))

    def test_roots_in_a_namespace_are_kept_whole_through_a_reference(self):
        """mayaUsd states the first root by its node's own name as the layer's
        default prim (``n:a``), where the root it writes is ``n_a`` (measured
        on 0.30): no path, so joining the roots raised."""
        cmds.namespace(add="n")
        cmds.namespace(add="deep", parent="n")
        for name in ("n:a", "n:b", "n:deep:a", "n:deep:b", "a"):
            cmds.polyCube(name=name)
        source = os.path.join(self.tempdir, "asset.ma")
        cmds.file(rename=source)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(source, reference=True, namespace="held")
        for name in ("a", "n:a"):
            cmds.polyCube(name=name)
        cases = {
            "referenced": {"|held:a": "held_a", "|held:n:b": "held_n_b"},
            "nested": {"|held:n:deep:a": "held_n_deep_a", "|held:n:deep:b": "held_n_deep_b"},
            "beside_a_plain_one": {"|held:a": "held_a", "|a": "a", "|n:a": "n_a"},
        }
        from pxr import Usd

        for name, roots in cases.items():
            for extension in ("usda", "usdz"):
                with self.subTest(roots=name, extension=extension):
                    out = UsdUtils.export(
                        os.path.join(self.tempdir, f"{name}.{extension}"), objects=list(roots), single_root=True
                    )
                    stage = Usd.Stage.Open(out)
                    self.assertEqual(str(stage.GetDefaultPrim().GetPath()), f"/{name}")
                    for prim in roots.values():
                        self.assertEqual(stage.GetPrimAtPath(f"/{name}/{prim}").GetTypeName(), "Mesh")
                    self.assertEqual(self._through_a_reference(out), (len(roots), len(roots)))

    def test_an_animated_export_under_one_root_keeps_its_split_passes(self):
        """``rootPrim`` would do this inside mayaUsd, at the cost of the sampled
        export (the flag moves prims, so it takes one slow pass); the re-root
        runs after the write, on the layer the split passes made."""
        from unittest import mock

        left = cmds.polyCube(name="left_part")[0]
        right = cmds.polyCube(name="right_part")[0]
        cmds.setKeyframe(left, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(left, attribute="translateX", time=5, value=4)
        with mock.patch.object(
            UsdUtils, "_split_export", wraps=UsdUtils._split_export
        ) as split:
            out = UsdUtils.export(
                os.path.join(self.tempdir, "moving_kit.usda"),
                objects=[left, right],
                options={"frameRange": (1, 5)},
                single_root=True,
            )
        self.assertTrue(split.called, "the sampled export still ran split")
        from pxr import Usd

        stage = Usd.Stage.Open(out)
        moved = stage.GetPrimAtPath("/moving_kit/left_part")
        self.assertEqual(
            moved.GetAttribute("xformOp:translate").GetTimeSamples(),
            [1.0, 2.0, 3.0, 4.0, 5.0],
        )

    def test_a_usdz_takes_its_root_s_name_from_the_package(self):
        from pxr import Usd

        left = cmds.polyCube(name="left_part")[0]
        right = cmds.polyCube(name="right_part")[0]
        out = UsdUtils.export(
            os.path.join(self.tempdir, "boxed.usdz"),
            objects=[left, right],
            single_root=True,
        )
        stage = Usd.Stage.Open(out)
        self.assertEqual(
            [p.GetName() for p in stage.GetPseudoRoot().GetChildren()], ["boxed"]
        )

    def test_every_path_in_the_layer_follows_the_move(self):
        """Every path that pointed at a moved prim follows it: bindings, shader
        connections, internal references, and the ones inside a variant, which
        no composed stage shows at once. The root here already bears the file's
        name, the hardest case: a path into it reads like a path already moved,
        and so does one into its child named as another root."""
        from pxr import Sdf, Usd, UsdGeom, UsdShade

        path, stage = self._new_stage("crate.usda")
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
        body = self._quad(stage, "/crate/body")
        steel = self._material(stage, "/mtl/steel")
        UsdShade.MaterialBindingAPI.Apply(body.GetPrim()).Bind(steel)
        self._quad(stage, "/crate/mtl")
        other = stage.DefinePrim("/other", "Xform")
        other.CreateRelationship("into_crate").SetTargets(["/crate/body"])
        stage.GetPrimAtPath("/mtl").CreateRelationship("into_namesake").SetTargets(
            ["/crate/mtl"]
        )
        # An internal reference naming no prim means the layer's default prim,
        # which becomes the new root: left so, it would reference its own parent.
        stage.OverridePrim("/other/as_default").GetReferences().AddInternalReference(
            Sdf.Path.emptyPath
        )
        self._quad(stage, "/Prototypes/screw/mesh")
        stage.OverridePrim("/crate/screw_1").GetReferences().AddInternalReference(
            "/Prototypes/screw"
        )
        lods = stage.DefinePrim("/crate/lods", "Xform").GetVariantSets().AddVariantSet("LOD")
        for name in ("LOD0", "LOD1"):
            lods.AddVariant(name)
            lods.SetVariantSelection(name)
            with lods.GetVariantEditContext():
                level = self._quad(stage, f"/crate/lods/{name}")
                UsdShade.MaterialBindingAPI.Apply(level.GetPrim()).Bind(steel)
        stage.GetRootLayer().defaultPrim = "crate"
        stage.GetRootLayer().Save()
        del stage

        self.assertEqual(UsdUtils.single_root(path), "/crate")
        layer = Sdf.Layer.FindOrOpen(path)
        self.assertEqual([spec.name for spec in layer.rootPrims], ["crate"])
        self.assertEqual(layer.defaultPrim, "crate")
        stage = Usd.Stage.Open(layer)
        material = "/crate/mtl/steel"
        self.assertEqual(
            str(
                UsdShade.MaterialBindingAPI(stage.GetPrimAtPath("/crate/crate/body"))
                .GetDirectBinding()
                .GetMaterialPath()
            ),
            material,
        )
        surface = UsdShade.Material(stage.GetPrimAtPath(material)).GetSurfaceOutput()
        self.assertEqual(
            str(surface.GetConnectedSource()[0].GetPath()), f"{material}/surface"
        )
        self.assertTrue(
            stage.GetPrimAtPath("/crate/crate/screw_1/mesh"),
            "the internal reference still reaches its prototype",
        )
        self.assertEqual(
            [
                str(t)
                for t in stage.GetPrimAtPath("/crate/other")
                .GetRelationship("into_crate")
                .GetTargets()
            ],
            ["/crate/crate/body"],
            "a path into the root that bears the file's name",
        )
        self.assertEqual(
            [
                str(t)
                for t in stage.GetPrimAtPath("/crate/mtl")
                .GetRelationship("into_namesake")
                .GetTargets()
            ],
            ["/crate/crate/mtl"],
            "a path into that root's child named as another root",
        )
        self.assertTrue(
            stage.GetPrimAtPath("/crate/other/as_default/body"),
            "the default-prim reference still brings the old default prim's content",
        )
        self.assertEqual(
            str(UsdGeom.GetStageUpAxis(stage)), "Z", "the layer's own metadata stays"
        )
        holder = stage.GetPrimAtPath("/crate/crate/lods")
        for name in ("LOD0", "LOD1"):
            holder.GetVariantSets().GetVariantSet("LOD").SetVariantSelection(name)
            level = stage.GetPrimAtPath(f"/crate/crate/lods/{name}")
            self.assertEqual(
                str(
                    UsdShade.MaterialBindingAPI(level)
                    .GetDirectBinding()
                    .GetMaterialPath()
                ),
                material,
                f"the binding inside variant {name}",
            )

    def test_a_layer_already_under_one_root_is_left_as_written(self):
        from pxr import Sdf

        path = self._kit("whole.usda", {"steel": "surface"})
        before = Sdf.Layer.FindOrOpen(path).ExportToString()
        self.assertIsNone(UsdUtils.single_root(path))
        after = Sdf.Layer.FindOrOpen(path)
        after.Reload()
        self.assertEqual(after.ExportToString(), before)

    def test_a_held_layer_is_read_again_from_the_file(self):
        """The writer replaces the file under a layer this session may hold. An
        unforced reload trusts the file's time stamp, so a replacement within
        its resolution kept the old content, and the pass wrapped and saved
        that over the new file (2026-11-13 review, measured in pxr)."""
        from pxr import Sdf

        path, stage = self._new_stage("held.usda")
        self._quad(stage, "/a")
        self._quad(stage, "/b")
        stage.GetRootLayer().Save()
        held = stage.GetRootLayer()
        with open(path, "w") as handle:
            handle.write(
                '#usda 1.0\n\ndef Xform "x"\n{\n}\n\ndef Xform "y"\n{\n}\n\ndef Xform "z"\n{\n}\n'
            )
        self.assertEqual(UsdUtils.single_root(path), "/held")
        self.assertEqual(
            sorted(held.GetPrimAtPath("/held").nameChildren.keys()), ["x", "y", "z"]
        )
        del stage
        fresh = Sdf.Layer.FindOrOpen(path)
        self.assertEqual([spec.name for spec in fresh.rootPrims], ["held"])

    def test_a_one_root_layer_keeps_a_default_prim_under_its_root(self):
        """A default prim BELOW the root is the author's choice of what a
        reference receives: not ours to move up."""
        from pxr import Sdf

        path = os.path.join(self.tempdir, "nested.usda").replace("\\", "/")
        with open(path, "w") as handle:
            handle.write(
                '#usda 1.0\n(\n    defaultPrim = "World/Geo"\n)\n\n'
                'def Xform "World"\n{\n    def Xform "Geo"\n    {\n    }\n}\n'
            )
        self.assertIsNone(UsdUtils.single_root(path))
        layer = Sdf.Layer.FindOrOpen(path)
        self.assertEqual(layer.defaultPrim, "World/Geo")

    def test_a_layer_that_composes_sublayers_is_refused(self):
        """A sublayer's prims are not this layer's to move: paths into them
        would be rewritten to where nothing arrives."""
        base_path, base = self._new_stage("base.usda")
        self._quad(base, "/from_base")
        base.GetRootLayer().Save()
        path, stage = self._new_stage("over_base.usda")
        self._quad(stage, "/a")
        self._quad(stage, "/b")
        stage.GetRootLayer().subLayerPaths.append("./base.usda")
        stage.GetRootLayer().Save()
        del stage, base
        with self.assertRaises(ValueError):
            UsdUtils.single_root(path)

    def test_a_lone_root_that_is_not_the_default_prim_becomes_it(self):
        from pxr import Sdf

        path, stage = self._new_stage("undeclared.usda")
        self._quad(stage, "/only/mesh")
        stage.GetRootLayer().Save()
        del stage
        self.assertEqual(UsdUtils.single_root(path), "/only")
        self.assertEqual(Sdf.Layer.FindOrOpen(path).defaultPrim, "only")

    def test_a_lone_root_the_writer_states_by_no_prims_name_becomes_the_default(self):
        """Bug (2026-12-29): mayaUsd states the first root by its node's name, ``ns:fan``,
        which was left as the default prim of a layer of that root alone: no path, so the
        delivery of one namespaced object stopped."""
        from pxr import Sdf

        path, stage = self._new_stage("spaced.usda")
        self._quad(stage, "/ns_fan/mesh")
        stage.GetRootLayer().defaultPrim = "ns:fan"
        stage.GetRootLayer().Save()
        del stage
        self.assertEqual(UsdUtils.single_root(path), "/ns_fan")
        self.assertEqual(Sdf.Layer.FindOrOpen(path).defaultPrim, "ns_fan")

    def test_the_root_s_name_is_spelled_as_a_prim_may_be(self):
        from pxr import Sdf

        path, stage = self._new_stage("2 wall-kit.usda")
        self._quad(stage, "/a")
        self._quad(stage, "/b")
        stage.GetRootLayer().Save()
        del stage
        self.assertEqual(UsdUtils.single_root(path), "/_2_wall_kit")
        self.assertEqual(
            UsdUtils.single_root(path), None, "a second pass has nothing to do"
        )
        layer = Sdf.Layer.FindOrOpen(path)  # held: a temporary layer expires mid-read
        self.assertEqual([spec.name for spec in layer.rootPrims], ["_2_wall_kit"])


class TestOneObjectOnePrim(MayaTkTestCase):
    """A transform and its shape stay one object through USD, whatever hangs under
    the transform (``ptk.UsdObjects``): mayaUsd writes the shape of one with
    children as a prim of its own, and reads that back as an object of its own."""

    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.mkdtemp(prefix="usd_objects_")
        UsdUtils.load_plugin()
        self.group = cmds.group(empty=True, name="GRP")

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    def cube(self, name, parent="GRP"):
        node = cmds.polyCube(name=name, constructionHistory=False)[0]
        cmds.setAttr(node + ".translate", 1, 2, 3)
        return cmds.ls(cmds.parent(node, parent, relative=True), long=True)[0]

    def held(self, node, name):
        """*node* in the group as *name*, with a mesh of its own under it."""
        node = cmds.parent(cmds.rename(node, name), self.group)[0]
        self.cube(name + "_kid", node)
        return node

    def export(self, name="out.usda", **options):
        path = os.path.join(self.tempdir, name)
        options = dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS, frameRange=(1, 8), **options)
        return UsdUtils.export(path, objects=[self.group], options=options)

    @staticmethod
    def prims(path):
        """``{path: (type, whether it says it is its parent's data)}`` of the group's objects."""
        from pxr import Usd, UsdGeom

        stage = Usd.Stage.Open(path)
        return {
            str(p.GetPath()).replace("/GRP/", ""): (p.GetTypeName(), bool(p.GetCustomDataByKey("dataOfParent")))
            for p in stage.Traverse()
            if p.IsA(UsdGeom.Imageable) and str(p.GetPath()).startswith("/GRP/") and not p.IsA(UsdGeom.Scope)
        }

    @staticmethod
    def tree():
        """``{DAG path under the group: node type}``."""
        nodes = cmds.ls("|GRP", dag=True, long=True)[1:]
        return {n.replace("|GRP|", ""): cmds.nodeType(n) for n in nodes}

    def test_a_mesh_a_light_and_a_camera_with_children_come_back_as_they_were(self):
        pin = self.cube("pin")
        for frame, value in ((1, 0.0), (8, 90.0)):
            cmds.setKeyframe(pin, attribute="rotateY", time=frame, value=value)
        self.cube("clip", self.cube("arm", pin))
        self.held(cmds.camera()[0], "eye")
        self.held(cmds.listRelatives(cmds.spotLight(), parent=True)[0], "lamp")
        before = self.tree()
        for name in ("out.usda", "out.usdz"):
            with self.subTest(file=name):
                path = self.export(name)
                prims = self.prims(path)
                self.assertEqual(prims["pin"], ("Xform", False))
                self.assertEqual(
                    {p for p, (_type, data) in prims.items() if data},
                    {"pin/pinShape", "pin/arm/armShape", "eye/eyeShape", "lamp/lampShape"},
                )
                cmds.file(new=True, force=True)
                UsdUtils.import_scene(path)
                self.assertEqual(self.tree(), before)
                self.assertAlmostEqual(cmds.getAttr("pin.rotateY", time=8), 90.0, places=3)
                self.assertAlmostEqual(cmds.getAttr("arm.translateY"), 2.0, places=5)

    def test_a_shape_hidden_alone_hides_alone(self):
        self.cube("still_kid", self.cube("still"))
        cmds.setAttr("stillShape.visibility", False)
        self.cube("blink_kid", self.cube("blink"))
        for frame, value in ((1, 1), (4, 0), (7, 1)):
            cmds.setKeyframe("blinkShape", attribute="visibility", time=frame, value=value, outTangentType="step")
        path = self.export()
        rate = cmds.currentUnit(query=True, time=True)
        for unit, scale in ((rate, 1.0), ("ntscf" if rate != "ntscf" else "film", None)):
            with self.subTest(unit=unit):
                cmds.file(new=True, force=True)
                cmds.currentUnit(time=unit)
                UsdUtils.import_scene(path)
                if scale is None:  # the stage's seconds hold, whatever the scene's rate
                    scale = ptk.VidUtils.get_frame_rate(unit) / ptk.VidUtils.get_frame_rate(rate)
                self.assertFalse(cmds.getAttr("stillShape.visibility"))
                self.assertTrue(cmds.getAttr("still.visibility") and cmds.getAttr("still_kidShape.visibility"))
                shown = [bool(cmds.getAttr("blinkShape.visibility", time=f * scale)) for f in (1, 3, 4, 6, 7, 8)]
                self.assertEqual(shown, [True, True, False, False, True, True])
                self.assertTrue(all(cmds.getAttr("blink.visibility", time=f * scale) for f in range(1, 9)))

    def test_what_is_no_part_of_the_scene_leaves_one_prim(self):
        """A constraint under a mesh makes mayaUsd write the mesh apart; it goes, so the two are one again."""
        pin = self.cube("pin")
        cmds.setKeyframe(pin, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(pin, attribute="translateX", time=8, value=5)
        cmds.parentConstraint(pin, self.cube("rider"), maintainOffset=True)
        path = self.export()
        self.assertEqual(self.prims(path), {"pin": ("Mesh", False), "rider": ("Mesh", False)})
        world = cmds.xform("rider", query=True, matrix=True, worldSpace=True)
        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path)
        for a, b in zip(world, cmds.xform("rider", query=True, matrix=True, worldSpace=True)):
            self.assertAlmostEqual(a, b, places=4)

    def test_a_group_and_the_one_object_in_it_stay_two(self):
        """mayaUsd writes no transform that does nothing, so the layer alone cannot tell the two from one."""
        node = self.cube("inner", cmds.group(empty=True, name="outer", parent=self.group))
        cmds.setAttr(node + ".translate", 0, 0, 0)
        path = self.export()
        self.assertEqual(self.prims(path), {"outer": ("Xform", False), "outer/inner": ("Mesh", False)})

    def test_unmerged_prims_are_written_as_asked_and_still_read_as_one(self):
        self.cube("pin")
        before = self.tree()
        path = self.export(mergeTransformAndShape=False)
        self.assertEqual(self.prims(path), {"pin": ("Xform", False), "pin/pinShape": ("Mesh", True)})
        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path)
        self.assertEqual(self.tree(), before)

    def test_a_dual_quaternion_skin_with_a_child_keeps_its_method(self):
        cmds.select(self.group)
        joints = [cmds.joint(name=f"bone{i}", relative=True, position=(0, 5 if i else 0, 0)) for i in range(2)]
        mesh = cmds.polyCylinder(name="hose", height=10, subdivisionsY=6, constructionHistory=False)[0]
        mesh = cmds.parent(mesh, self.group)[0]
        cmds.skinCluster(joints, mesh, toSelectedBones=True, skinMethod=1)
        self.cube("clip", mesh)
        path = self.export()
        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path)
        shapes = [s for s in cmds.ls(type="mesh", noIntermediate=True) if "hose" in s]
        self.assertEqual(len(shapes), 1)
        cluster = cmds.ls(cmds.listHistory(shapes[0]), type="skinCluster")
        self.assertEqual([cmds.getAttr(c + ".skinningMethod") for c in cluster], [1])

    def test_a_mesh_with_a_keyed_blend_shape_comes_back_with_it_and_no_joint(self):
        """USD states a blend shape through a skeleton that carries it alone, which the
        import made a joint of (``ptk.UsdJoints.blend_shapes_alone``). Fixed: 2026-12-09"""
        base = self.cube("shaped")
        target = cmds.polyCube(name="bulge", constructionHistory=False)[0]
        cmds.scale(1.5, 1.5, 1.5, target + ".vtx[*]")
        blend = cmds.blendShape(target, base, name="shapes")[0]
        cmds.delete(target)
        cmds.setKeyframe(blend, attribute="w[0]", time=1, value=0.0)
        cmds.setKeyframe(blend, attribute="w[0]", time=8, value=1.0)
        weight = cmds.getAttr(blend + ".w[0]", time=4)

        def tree():
            nodes = cmds.ls("|GRP", dag=True, long=True, noIntermediate=True)[1:]
            return {n.replace("|GRP|", ""): cmds.nodeType(n) for n in nodes}

        before = tree()
        path = self.export()
        cmds.file(new=True, force=True)
        UsdUtils.import_scene(path)
        self.assertEqual(tree(), before)
        self.assertEqual(cmds.ls(type=("joint", "skinCluster")), [])
        blends = cmds.ls(cmds.listHistory("|GRP|shaped"), type="blendShape")
        self.assertEqual(len(blends), 1)
        self.assertTrue(cmds.keyframe(blends[0], query=True, keyframeCount=True))
        self.assertAlmostEqual(cmds.getAttr(blends[0] + ".w[0]", time=4), weight, places=4)

    def test_a_keyed_shape_from_blender_is_one_transform_its_shape_still_keyed(self):
        """Blender writes an object with shape keys as a ``SkelRoot`` (the object, its
        transform) over its mesh (its data, ``dataOfParent``); mayaUsd reads blend shapes
        under a ``SkelRoot`` alone, so the two are not joined before the read and came
        in as a group over the mesh (``shaped|Cube_001``). Fixed: 2026-12-09"""
        from pxr import Gf, Sdf, Usd, UsdGeom, UsdSkel

        cmds.delete(self.group)
        path = os.path.join(self.tempdir, "from_blender.usda").replace("\\", "/")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageMetersPerUnit(stage, 0.01)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
        stage.SetStartTimeCode(1)
        stage.SetEndTimeCode(8)
        root = UsdSkel.Root.Define(stage, "/shaped")
        root.AddTranslateOp().Set(Gf.Vec3d(1, 2, 3))
        root.AddRotateXYZOp().Set(Gf.Vec3f(30, 0, 0))
        root.GetPrim().CreateAttribute("userProperties:blender:object_name", Sdf.ValueTypeNames.String).Set("shaped")
        mesh = UsdGeom.Mesh.Define(stage, "/shaped/Cube_001")
        corners = [(x, y, z) for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]
        mesh.CreatePointsAttr(corners)
        mesh.CreateFaceVertexCountsAttr([4] * 6)
        mesh.CreateFaceVertexIndicesAttr([0, 1, 3, 2, 2, 3, 7, 6, 6, 7, 5, 4, 4, 5, 1, 0, 2, 6, 4, 0, 7, 3, 1, 5])
        mesh.CreateSubdivisionSchemeAttr("none")
        data = mesh.GetPrim()
        data.SetCustomDataByKey("dataOfParent", True)
        data.CreateAttribute("userProperties:blender:data_name", Sdf.ValueTypeNames.String).Set("Cube.001")
        shape = UsdSkel.BlendShape.Define(stage, "/shaped/Cube_001/bulge")
        shape.CreateOffsetsAttr([Gf.Vec3f(*c) * 0.5 for c in corners])
        shape.CreatePointIndicesAttr(list(range(8)))
        binding = UsdSkel.BindingAPI.Apply(data)
        binding.CreateBlendShapesAttr(["bulge"])
        binding.CreateBlendShapeTargetsRel().SetTargets([shape.GetPath()])
        binding.CreateSkeletonRel().SetTargets(["/shaped/Skel"])
        binding.CreateJointIndicesPrimvar(constant=False, elementSize=1).Set([0] * 8)
        binding.CreateJointWeightsPrimvar(constant=False, elementSize=1).Set([1.0] * 8)
        skeleton = UsdSkel.Skeleton.Define(stage, "/shaped/Skel")
        skeleton.CreateJointsAttr(["joint1"])
        skeleton.CreateBindTransformsAttr([Gf.Matrix4d(1)])
        skeleton.CreateRestTransformsAttr([Gf.Matrix4d(1)])
        anim = UsdSkel.Animation.Define(stage, "/shaped/Skel/Anim")
        anim.CreateBlendShapesAttr(["bulge"])
        weights = anim.CreateBlendShapeWeightsAttr()
        for frame in range(1, 9):
            weights.Set([(frame - 1) / 7.0], frame)
        UsdSkel.BindingAPI.Apply(skeleton.GetPrim()).CreateAnimationSourceRel().SetTargets([anim.GetPath()])
        stage.SetDefaultPrim(root.GetPrim())
        stage.GetRootLayer().Save()

        UsdUtils.import_scene(path)
        held = [p for p in cmds.ls(type="mesh", long=True, noIntermediate=True) if "Cube_001" in p or "shaped" in p]
        self.assertEqual(held, ["|shaped|shapedShape"])
        self.assertEqual(cmds.ls(type=("joint", "skinCluster")), [])
        self.assertEqual(
            [round(v, 4) for v in cmds.xform("|shaped", query=True, translation=True, worldSpace=True)],
            [1.0, 2.0, 3.0],
        )
        self.assertAlmostEqual(cmds.getAttr("|shaped.rotateX"), 30.0, places=4)
        blends = cmds.ls(cmds.listHistory(held[0]), type="blendShape")
        self.assertEqual(len(blends), 1)
        self.assertTrue(cmds.keyframe(blends[0], query=True, keyframeCount=True))
        self.assertAlmostEqual(cmds.getAttr(blends[0] + ".w[0]", time=4), 3 / 7.0, places=4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
