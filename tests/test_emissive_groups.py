# !/usr/bin/python
# coding=utf-8
"""mayatk's Emissive Groups (``mat_utils/emissive_groups.py``): pythontk's model
over the Maya half, in a fresh mayapy. A group is materials: its faces wear a
copy of their shader made for the group, sharing the base's maps, its emission
weight keyed by the group's weight. The model alone is pythontk's
``test_emissive_groups.py``.
"""

import json
import os
import unittest

import pythontk as ptk

import maya.cmds as cmds
import maya.mel as mel

from base_test import MayaTkTestCase
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.mat_utils.emissive_groups import EmissiveGroups
from mayatk.node_utils.data_nodes import DataNodes


class _GroupsCase(MayaTkTestCase):
    """A hull (Standard Surface, its emission colour mapped, weight 2) and a
    panel (Standard Surface, a uniform blue emission, weight 1)."""

    def setUp(self):
        super().setUp()
        cmds.file(new=True, force=True)  # drops the data nodes with the scene
        cmds.currentUnit(time="film")
        self.hull = cmds.polyCube(name="hull", subdivisionsX=2)[0]
        self.panel = cmds.polyCube(name="panel")[0]
        cmds.move(3, 0, 0, self.panel)
        self.hull_mat = cmds.shadingNode("standardSurface", asShader=True, name="hullMat")
        cmds.setAttr(f"{self.hull_mat}.emission", 2.0)
        self.tex = cmds.shadingNode("file", asTexture=True, name="hullGlow")
        cmds.connectAttr(f"{self.tex}.outColor", f"{self.hull_mat}.emissionColor")
        self.panel_mat = cmds.shadingNode("standardSurface", asShader=True, name="panelMat")
        cmds.setAttr(f"{self.panel_mat}.emission", 1.0)
        cmds.setAttr(f"{self.panel_mat}.emissionColor", 0.2, 0.6, 1.0, type="double3")
        MatUtils.assign_mat([self.hull], self.hull_mat)
        MatUtils.assign_mat([self.panel], self.panel_mat)

    PLUGINS = {"aiStandardSurface": "mtoa", "StingrayPBS": "shaderFXPlugin"}

    def _available(self, node_type):
        """Whether this instance can make *node_type* (its plug-in loaded)."""
        plugin = self.PLUGINS.get(node_type)
        if plugin and not cmds.pluginInfo(plugin, query=True, loaded=True):
            try:
                cmds.loadPlugin(plugin, quiet=True)
            except Exception:
                return False
        return node_type in (cmds.allNodeTypes() or [])

    def wears(self, obj, index):
        """The shader face *index* of *obj* wears (whole-object membership too)."""
        long = cmds.ls(obj, long=True)[0]
        found = EmissiveGroups.HOST.face_materials({long: [index]})
        return next(iter(found), None)


class TestGroupsAreMaterials(_GroupsCase):
    def test_a_group_gives_its_faces_a_copy_sharing_the_maps(self):
        copies = EmissiveGroups.add_group(
            "signal", [f"{self.hull}.f[0:1]", f"{self.panel}.f[0]"], weight=0.5
        )
        self.assertEqual(copies, ["hullMat_signal", "panelMat_signal"])
        self.assertEqual(self.wears(self.hull, 0), "hullMat_signal")
        self.assertEqual(self.wears(self.hull, 2), "hullMat")
        self.assertEqual(self.wears(self.panel, 0), "panelMat_signal")
        self.assertEqual(
            cmds.listConnections("hullMat_signal.emissionColor", source=True), [self.tex],
            "the copy shares its base's map",
        )
        self.assertAlmostEqual(cmds.getAttr("hullMat_signal.emission"), 1.0)
        self.assertAlmostEqual(cmds.getAttr("panelMat_signal.emission"), 0.5)
        self.assertEqual(
            cmds.listConnections("hullMat_signal.emissiveGroupBase", source=True), ["hullMat"]
        )

    def test_selection_in_and_one_undo_chunk(self):
        cmds.select(f"{self.panel}.f[1:2]", replace=True)
        EmissiveGroups.add_group("sel")
        self.assertEqual(self.wears(self.panel, 2), "panelMat_sel")
        cmds.undo()
        self.assertEqual(self.wears(self.panel, 2), "panelMat", "one Ctrl+Z undoes the whole add")
        self.assertFalse(cmds.objExists("panelMat_sel"))

    def test_a_shader_without_an_emission_weight_is_refused(self):
        lambert = cmds.shadingNode("lambert", asShader=True, name="plain")
        MatUtils.assign_mat([self.panel], lambert)
        with self.assertRaises(ValueError) as raised:
            EmissiveGroups.add_group("x", [f"{self.panel}.f[0]"])
        self.assertIn("plain", str(raised.exception))

    def test_removing_restores_the_base_and_deletes_the_copy(self):
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0:3]"])
        sg = cmds.listConnections("hullMat_signal.outColor", type="shadingEngine")[0]
        EmissiveGroups.remove_group("signal")
        self.assertEqual([self.wears(self.hull, i) for i in range(4)], ["hullMat"] * 4)
        self.assertFalse(cmds.objExists("hullMat_signal"))
        self.assertFalse(cmds.objExists(sg))
        self.assertEqual(EmissiveGroups.list_groups(), {})

    def test_moving_faces_between_groups(self):
        EmissiveGroups.add_group("a", [f"{self.hull}.f[0]"])
        EmissiveGroups.add_group("b", [f"{self.hull}.f[0]"])
        self.assertEqual(self.wears(self.hull, 0), "hullMat_b")
        self.assertFalse(cmds.objExists("hullMat_a"), "an emptied copy goes")

    def test_the_viewport_plays_the_keyed_weight(self):
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0]"])
        EmissiveGroups.key_weight("signal", 0.0, frame=1)
        EmissiveGroups.key_weight("signal", 1.0, frame=24)
        self.assertAlmostEqual(cmds.getAttr("hullMat_signal.emission", time=1), 0.0)
        self.assertAlmostEqual(cmds.getAttr("hullMat_signal.emission", time=24), 2.0)
        self.assertTrue(EmissiveGroups.list_groups()["signal"]["keyed"])
        self.assertEqual(cmds.keyframe("hullMat.emission", query=True, keyframeCount=True), 0, "the base is not keyed")

    def test_an_instanced_mesh_counts_its_faces_once(self):
        """Review (2026-11-26): the host's face count names a face several
        objects show once (Blender dedupes linked duplicates by mesh); Maya
        counted each instance's faces."""
        twin = cmds.instance(self.panel, name="panelTwin")[0]
        EmissiveGroups.add_group("signal", [self.panel, twin])
        worn = EmissiveGroups.HOST.material_faces("panelMat_signal")
        self.assertEqual(len(worn), 2, f"both instances wear the copy: {worn}")
        self.assertEqual(EmissiveGroups.list_groups()["signal"]["faces"], 6)


class TestInStep(_GroupsCase):
    def test_a_changed_base_value_and_map_reach_the_copy_on_sync(self):
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0]"])
        cmds.setAttr(f"{self.hull_mat}.baseColor", 0.9, 0.1, 0.1, type="double3")
        other = cmds.shadingNode("file", asTexture=True, name="roughMap")
        cmds.connectAttr(f"{other}.outAlpha", f"{self.hull_mat}.specularRoughness")
        found = EmissiveGroups.sync(check_only=True)
        self.assertEqual(len(found), 1, found)
        self.assertIn("baseColorR", found[0])
        self.assertIn("specularRoughness", found[0])
        EmissiveGroups.sync()
        self.assertAlmostEqual(cmds.getAttr("hullMat_signal.baseColorR"), 0.9)
        self.assertEqual(cmds.listConnections("hullMat_signal.specularRoughness"), [other])
        self.assertEqual(EmissiveGroups.sync(check_only=True), [])

    def test_a_changed_base_strength_rescales_the_copy(self):
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0]"], weight=0.5)
        cmds.setAttr(f"{self.hull_mat}.emission", 4.0)
        EmissiveGroups.sync()
        self.assertAlmostEqual(cmds.getAttr("hullMat_signal.emission"), 2.0)
        self.assertAlmostEqual(EmissiveGroups.list_groups()["signal"]["weight"], 0.5)

    def test_a_setting_that_is_not_keyable_is_kept_in_step(self):
        """Reviewed 2026-11-24: only keyable attributes were compared, so
        standardSurface's thinWalled never reached a copy."""
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0]"])
        cmds.setAttr(f"{self.hull_mat}.thinWalled", True)
        found = EmissiveGroups.sync(check_only=True)
        self.assertTrue(any("thinWalled" in f for f in found), found)
        EmissiveGroups.sync()
        self.assertTrue(cmds.getAttr("hullMat_signal.thinWalled"))

    def test_an_arnold_base_is_compared_at_all(self):
        """An aiStandardSurface keys 3 attributes: a changed base colour was
        never seen."""
        if not cmds.pluginInfo("mtoa", query=True, loaded=True):
            try:
                cmds.loadPlugin("mtoa", quiet=True)
            except Exception:
                self.skipTest("mtoa not available")
        base = cmds.shadingNode("aiStandardSurface", asShader=True, name="arnoldMat")
        cmds.setAttr(f"{base}.emission", 1.0)
        MatUtils.assign_mat([self.panel], base)
        EmissiveGroups.add_group("signal", [f"{self.panel}.f[0]"])
        cmds.setAttr(f"{base}.baseColor", 0.9, 0.1, 0.1, type="double3")
        found = EmissiveGroups.sync(check_only=True)
        self.assertTrue(any("baseColorR" in f for f in found), found)

    def test_the_shading_groups_displacement_is_kept_in_step(self):
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0]"])
        disp = cmds.shadingNode("displacementShader", asShader=True, name="bumps")
        base_sg = cmds.listConnections(f"{self.hull_mat}.outColor", type="shadingEngine")[0]
        cmds.connectAttr(f"{disp}.displacement", f"{base_sg}.displacementShader", force=True)
        found = EmissiveGroups.sync(check_only=True)
        self.assertTrue(any("displacementShader" in f for f in found), found)
        EmissiveGroups.sync()
        copy_sg = cmds.listConnections("hullMat_signal.outColor", type="shadingEngine")[0]
        self.assertEqual(cmds.listConnections(f"{copy_sg}.displacementShader"), [disp])


class TestConvertLegacy(_GroupsCase):
    """A scene the old tool authored: objectSets of faces, a slot registry on
    the internal carrier, a keyed weight on the export carrier, the
    ``emissiveGroups`` colour set and the ``emissive_groups`` record."""

    def _old_scene(self):
        hull = cmds.ls(self.hull, long=True)[0]
        cmds.sets([f"{self.hull}.f[0:2]"], name="emissiveGroup_headlights")
        cmds.sets([f"{self.hull}.f[2:3]", f"{self.panel}.f[0:1]"], name="emissiveGroup_signal")
        registry = {
            "schema": 1,
            "encoding": "vertex-color",
            "groups": {
                "headlights": {"slot": 0, "default": 1.0},
                "signal": {"slot": 1, "default": 0.5, "attr": "emissiveGroup_signal"},
            },
            "retired_slots": [],
        }
        DataNodes.write(ptk.Scope.PRIVATE, "emissive_registry", json.dumps(registry))
        export = str(DataNodes.ensure_export())
        DataNodes.write(ptk.Scope.DELIVERABLE, "emissive_groups", json.dumps({"version": 2, "groups": []}))
        cmds.addAttr(export, longName="emissiveGroup_signal", attributeType="float", keyable=True)
        cmds.setKeyframe(f"{export}.emissiveGroup_signal", time=1, value=0.0)
        cmds.setKeyframe(f"{export}.emissiveGroup_signal", time=24, value=1.0)
        cmds.polyColorSet(self.hull, create=True, colorSet="emissiveGroups", representation="RGBA")
        return hull

    def test_an_old_scene_converts_in_one_action(self):
        self._old_scene()
        report = EmissiveGroups.convert_legacy()
        self.assertEqual(report["converted"], {"headlights": 3, "signal": 3})
        self.assertEqual([self.wears(self.hull, i) for i in range(4)], ["hullMat_headlights"] * 3 + ["hullMat_signal"])
        self.assertEqual(self.wears(self.panel, 1), "panelMat_signal")
        self.assertAlmostEqual(cmds.getAttr("hullMat_signal.emission", time=24), 2.0)
        self.assertAlmostEqual(cmds.getAttr("panelMat_signal.emission", time=24), 1.0)
        self.assertTrue(any("headlights" in r and "signal" in r for r in report["reported"]), report)
        self.assertFalse(cmds.ls("emissiveGroup_*", type="objectSet"))
        self.assertFalse(cmds.attributeQuery("emissiveGroup_signal", node=DataNodes.EXPORT, exists=True))
        self.assertNotIn("emissiveGroups", cmds.polyColorSet(self.hull, query=True, allColorSets=True) or [])
        self.assertIsNone(DataNodes.read(ptk.Scope.PRIVATE, "emissive_registry"))
        self.assertIsNone(DataNodes.read(ptk.Scope.DELIVERABLE, "emissive_groups"))
        cmds.undo()
        self.assertTrue(cmds.ls("emissiveGroup_*", type="objectSet"), "one undo step puts the old scene back")


class _ExportCase(_GroupsCase):
    """The FBX plug-in and an output folder of the run's own; the readback."""

    def setUp(self):
        super().setUp()
        if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            try:
                cmds.loadPlugin("fbxmaya")
            except Exception:
                self.skipTest("fbxmaya plugin not available")
        cmds.playbackOptions(minTime=1, maxTime=48)
        self.artifacts = ptk.TempArtifacts("emissive_groups_export", policy="scoped")
        self.addCleanup(self.artifacts.cleanup)
        self.out = self.artifacts.dir_path()

    def _shots(self, *ranges):
        """Declare the scene's shots, ``(name, start, end)`` each: the takes a
        write splits and the record's clips."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        for name, start, end in ranges:
            store.define_shot(name, start, end)

    def _write(self, fbx, nodes, ctx=None):
        """One bracketed write of *nodes* and the carrier to *fbx*, split into
        the declared shots' takes, as the WebXR preview and the hand-offs
        write it: the bracket publishes the records and stages nothing."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        self.addCleanup(mel.eval, "FBXResetExport")
        with FbxUtils.export_prepared(ctx or FbxUtils.export_context()):
            self.assertEqual(cmds.ls("*__emission", "*__tint_*"), [], "nothing staged")
            FbxUtils.apply_takes_from_node()
            try:
                cmds.select(list(nodes) + [DataNodes.EXPORT], replace=True)
                mel.eval("FBXExportInAscii -v false")
                mel.eval(f'FBXExport -f "{fbx.replace(chr(92), "/")}" -s')
            finally:
                FbxUtils.reset_takes()
        return fbx

    def _read(self, fbx):
        record = ptk.FbxMedia.record(fbx, ptk.SceneRecords.VISIBILITY.key)
        curves = ptk.MeshConvert.record_curves(record)
        targets = {target for by_clip in curves.values() for target, _channel in by_clip}
        glb = fbx[:-4] + ".glb"
        if not os.path.isfile(glb):
            ptk.MeshConvert.fbx_to_glb(fbx, dst=glb, overwrite=True, prompt=False, lightmaps=False)
        with ptk.MeshConvert.open_glb(glb) as edit:
            gltf = edit.gltf
        names = [m.get("name") for m in gltf["materials"]]
        played = {
            note["material"]
            for animation in gltf.get("animations", [])
            for channel in animation["channels"]
            for note in [(channel.get("extras") or {}).get("render_effects") or {}]
            if note.get("material")
        }
        verdict = ptk.ExportVerifier(fbx=fbx, sidecar=None).run(["check_fbx_render_effects"])
        return record, targets, names, played, verdict


class TestKeyClipboard(_GroupsCase):
    def test_publishing_an_export_leaves_the_users_key_clipboard(self):
        """Reviewed 2026-11-24: every export's proxy staging went through
        copyKey / pasteKey, replacing whatever the user had copied. The
        record's publish reads the keys and copies none."""
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0]"])
        EmissiveGroups.key_weight("signal", 0.0, frame=1)
        EmissiveGroups.key_weight("signal", 1.0, frame=24)
        mine = cmds.spaceLocator(name="mine")[0]
        cmds.setKeyframe(mine, attribute="translateX", time=5, value=7.0)
        cmds.copyKey(mine, attribute="translateX")
        self.assertTrue(RenderEffects.export_record(ptk.ExportContext(animated=True)))
        target = cmds.spaceLocator(name="target")[0]
        cmds.pasteKey(target, attribute="translateX")
        self.assertEqual(
            cmds.keyframe(f"{target}.translateX", query=True, valueChange=True), [7.0]
        )


class TestRealExport(_ExportCase):
    """A group keyed over two shots, exported for real (the WebXR preview's
    write: the export bracket and its producers), read back from the file's
    record and in the GLB the conversion builds. Added: 2026-11-07"""

    def _export(self):
        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0:1]", f"{self.panel}.f[0]"])
        for frame, value in ((1, 0.0), (24, 1.0), (25, 1.0), (48, 0.0)):
            EmissiveGroups.key_weight("signal", value, frame=frame)
        self._shots(("ShotA", 1, 24), ("ShotB", 25, 48))
        return self._write(os.path.join(self.out, "groups.fbx"), [self.hull, self.panel])

    def test_a_glow_keyed_past_the_motion_ships_whole(self):
        """A scene with no shots ships one take as long as its keys, and a
        weight is keyed in its material, which the file holds no curve of: the
        take covers the glow as well, and the record states it whole."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        EmissiveGroups.add_group("signal", [f"{self.hull}.f[0:1]"])
        for frame, value in ((1, 0.0), (48, 1.0)):
            EmissiveGroups.key_weight("signal", value, frame=frame)
        cmds.setKeyframe(self.hull, attribute="translateX", time=10, value=0)
        cmds.setKeyframe(self.hull, attribute="translateX", time=20, value=5)
        fbx = os.path.join(self.out, "glow_past_motion.fbx")
        self.addCleanup(mel.eval, "FBXResetExport")
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            FbxUtils.export(fbx, objects=[self.hull, DataNodes.EXPORT], selection_only=True)
        fps = mel.eval("currentTimeUnitToFPS")
        ((start, end),) = ptk.FbxFile.load(fbx).take_windows().values()
        self.assertEqual((round(start * fps, 3), round(end * fps, 3)), (1.0, 48.0))
        curves = ptk.MeshConvert.record_curves(ptk.FbxMedia.record(fbx, ptk.SceneRecords.VISIBILITY.key))
        keys = curves[""][("hullMat_signal", "emission")]
        self.assertEqual((keys[0][0], round(keys[0][1], 4)), (0.0, 0.0))
        self.assertEqual((round(keys[-1][0] * fps, 2), round(keys[-1][1], 4)), (47.0, 1.0))

    def test_each_animated_copy_rides_the_record_per_take(self):
        fbx = self._export()
        record = ptk.FbxMedia.record(fbx, ptk.SceneRecords.VISIBILITY.key)
        self.assertEqual(
            record["materials"],
            [
                {"material": "hullMat_signal", "emission_color": [1.0, 1.0, 1.0], "emission_strength": 2.0},
                {"material": "panelMat_signal", "emission_color": [0.2, 0.6, 1.0], "emission_strength": 1.0},
            ],
        )
        file = ptk.FbxFile.load(fbx)
        self.assertNotIn("emissive_groups", [k for _o, k, _v in file.user_property_items()])
        curves = ptk.MeshConvert.record_curves(record)
        for take in ("ShotA", "ShotB"):
            self.assertLessEqual({("hullMat_signal", "emission"), ("panelMat_signal", "emission")}, set(curves[take]), take)
        peak = max(v for _t, v, _i in curves["ShotA"][("hullMat_signal", "emission")])
        self.assertAlmostEqual(peak, 1.0, places=4, msg="the record carries the weight, 0..1")
        verdict = ptk.ExportVerifier(fbx=fbx, sidecar=None).run(["check_fbx_render_effects", "check_fbx_records"])
        self.assertTrue(verdict.ok, verdict.summary())

        glb = os.path.join(self.out, "groups.glb")
        ptk.MeshConvert.fbx_to_glb(fbx, dst=glb, overwrite=True, prompt=False, lightmaps=False)
        with ptk.MeshConvert.open_glb(glb) as edit:
            gltf = edit.gltf
        names = [m.get("name") for m in gltf["materials"]]
        self.assertLessEqual({"hullMat", "hullMat_signal", "panelMat", "panelMat_signal"}, set(names))
        index = names.index("hullMat_signal")
        for animation in gltf["animations"]:
            pointers = [
                c["target"]["extensions"]["KHR_animation_pointer"]["pointer"]
                for c in animation["channels"]
                if c["target"].get("path") == "pointer"
            ]
            self.assertIn(f"/materials/{index}/emissiveFactor", pointers, animation["name"])
        self.assertEqual(
            gltf["materials"][index]["extensions"]["KHR_materials_emissive_strength"]["emissiveStrength"], 2.0
        )
        self.assertFalse([n for n in gltf.get("nodes", []) if "__emission" in (n.get("name") or "")])
        # Parity: the old vertex-colour mask reached the GLB as COLOR_0, which
        # the WebXR page multiplied into the base colour (LOST); the mask
        # texture never reached it (SAME).
        attributes = {a for m in gltf["meshes"] for p in m["primitives"] for a in p["attributes"]}
        self.assertNotIn("COLOR_0", attributes)
        self.assertFalse([i for i in gltf.get("images", []) if "EMask" in json.dumps(i)])


class TestScopedPush(_ExportCase):
    """A two-prop scene with a group on each: a push of one prop carries the
    copies its faces wear and no other -- the record's entries and curves
    alike -- through both shapes a writer takes: a bracket opened with the
    write's context (the hand-offs, the WebXR preview), and the Scene
    Exporter, which stages before it publishes its scoped records. Read back
    from the file's record and the GLB. Added: 2026-11-07"""

    def _two_props(self):
        EmissiveGroups.add_group("a", [f"{self.hull}.f[0:1]"])
        EmissiveGroups.add_group("b", [f"{self.panel}.f[0]"])
        for name in ("a", "b"):
            for frame, value in ((1, 0.0), (24, 1.0), (25, 1.0), (48, 0.0)):
                EmissiveGroups.key_weight(name, value, frame=frame)

    def assertOnlyThePanelsCopy(self, fbx):
        record, targets, names, played, verdict = self._read(fbx)
        self.assertEqual([e["material"] for e in record["materials"]], ["panelMat_b"])
        self.assertIn("panelMat_b", targets)
        self.assertNotIn("hullMat_a", targets, "the unshipped copy's curve stayed out")
        self.assertNotIn("hullMat_a", names)
        self.assertEqual(played, {"panelMat_b"})
        self.assertTrue(verdict.ok, verdict.summary())

    def test_a_bracket_opened_with_the_writes_scope(self):
        from mayatk.env_utils.fbx_utils import FbxUtils

        self._two_props()
        self._shots(("ShotA", 1, 24), ("ShotB", 25, 48))
        panel = cmds.ls(self.panel, long=True)[0]
        ctx = FbxUtils.export_context(mode=ptk.ExportContext.HANDOFF, scope=(panel,))
        self.assertOnlyThePanelsCopy(self._write(os.path.join(self.out, "bracket.fbx"), [panel], ctx))

    def test_the_scene_exporter_which_stages_before_it_publishes(self):
        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        self._two_props()
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("ShotA", 1, 24, objects=[self.hull, self.panel])
        store.define_shot("ShotB", 25, 48, objects=[self.hull, self.panel])
        exporter = SceneExporter(log_level="WARNING")
        exporter.confirm = lambda question: False
        written = exporter.perform_export(
            export_dir=self.out,
            objects=[self.panel],
            output_name="scoped",
            tasks={"output_format": "fbx_glb", "export_data_node": True},
        )
        self.assertTrue(written)
        self.assertOnlyThePanelsCopy(os.path.join(self.out, "scoped.fbx"))


class TestColourEmission(_GroupsCase):
    """Lambert, Blinn and Phong glow by their incandescence (the materials
    record exports it as the glTF emissive colour): a copy's incandescence is
    its base's times the weight, keyed per channel, and its entry states the
    base's colour at strength 1. Added: 2026-11-07"""

    BASE = (0.2, 0.4, 0.8)

    def _base(self, kind="lambert", colour=BASE):
        shader = cmds.shadingNode(kind, asShader=True, name=f"{kind}Base")
        cmds.setAttr(f"{shader}.incandescence", *colour, type="double3")
        MatUtils.assign_mat([self.panel], shader)
        return shader

    def test_each_colour_shader_groups_and_keys_its_incandescence(self):
        for kind in ("lambert", "blinn", "phong"):
            with self.subTest(kind=kind):
                base = self._base(kind)
                (copy,) = EmissiveGroups.add_group(f"g_{kind}", [f"{self.panel}.f[0]"], weight=0.5)
                self.assertEqual(copy, f"{base}_g_{kind}")
                self.assertEqual(cmds.nodeType(copy), kind)
                got = cmds.getAttr(f"{copy}.incandescence")[0]
                for have, want in zip(got, self.BASE):
                    self.assertAlmostEqual(have, want * 0.5, places=5)
                EmissiveGroups.key_weight(f"g_{kind}", 0.0, frame=1)
                EmissiveGroups.key_weight(f"g_{kind}", 1.0, frame=24)
                for channel, want in zip("RGB", self.BASE):
                    plug = f"{copy}.incandescence{channel}"
                    self.assertAlmostEqual(cmds.getAttr(plug, time=1), 0.0, places=5)
                    self.assertAlmostEqual(cmds.getAttr(plug, time=24), want, places=5)
                self.assertTrue(EmissiveGroups.list_groups()[f"g_{kind}"]["keyed"])
                (entry,) = [e for e in EmissiveGroups.render_effect_materials() if e["material"] == copy]
                self.assertEqual(entry["emission_strength"], 1.0)
                for have, want in zip(entry["emission_color"], self.BASE):
                    self.assertAlmostEqual(have, want, places=5)
                EmissiveGroups.remove_group(f"g_{kind}")

    def test_a_push_with_animation_off_states_the_weight(self):
        """The curves a write with no take states for its build
        (``RenderEffects.effect_curves``) carry a colour copy's weight, 0..1,
        as an animated write's record does -- never the colour's channel
        values."""
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        self._base()
        (copy,) = EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        EmissiveGroups.key_weight("led", 0.0, frame=1)
        EmissiveGroups.key_weight("led", 1.0, frame=24)
        curves = RenderEffects.effect_curves().get("curves") or []
        (emission,) = [c for c in curves if c["target"] == copy and c["channel"] == "emission"]
        self.assertAlmostEqual(max(k[1] for k in emission["keys"]), 1.0, places=5)

    def test_a_black_incandescence_is_refused_by_name(self):
        self._base(colour=(0.0, 0.0, 0.0))
        with self.assertRaises(ValueError) as raised:
            EmissiveGroups.add_group("x", [f"{self.panel}.f[0]"])
        self.assertIn("lambertBase", str(raised.exception))

    def test_a_changed_base_colour_reaches_the_copy_on_sync(self):
        base = self._base()
        (copy,) = EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        EmissiveGroups.key_weight("led", 1.0, frame=10)
        cmds.setAttr(f"{base}.incandescence", 1.0, 0.0, 0.0, type="double3")
        self.assertTrue(EmissiveGroups.sync(check_only=True))
        EmissiveGroups.sync()
        self.assertAlmostEqual(cmds.getAttr(f"{copy}.incandescenceR", time=10), 1.0, places=5)
        self.assertAlmostEqual(cmds.getAttr(f"{copy}.incandescenceB", time=10), 0.0, places=5)
        self.assertEqual(EmissiveGroups.sync(check_only=True), [])

    def test_an_old_group_on_a_lambert_converts(self):
        self._base()
        cmds.sets([f"{self.panel}.f[0:1]"], name="emissiveGroup_old")
        DataNodes.write(
            ptk.Scope.PRIVATE,
            "emissive_registry",
            json.dumps({"schema": 1, "groups": {"old": {"slot": 0, "default": 0.5}}}),
        )
        report = EmissiveGroups.convert_legacy()
        self.assertEqual(report["converted"], {"old": 2}, report)
        self.assertAlmostEqual(EmissiveGroups.list_groups()["old"]["weight"], 0.5, places=5)


class TestColourExport(_ExportCase):
    """A Lambert copy delivered: its entry states the base's incandescence at
    strength 1, its curve the weight, its GLB channel the colour times it."""

    def test_a_lambert_copy_rides_the_record_and_the_glb(self):
        lamb = cmds.shadingNode("lambert", asShader=True, name="lambBase")
        cmds.setAttr(f"{lamb}.incandescence", 0.2, 0.4, 0.8, type="double3")
        MatUtils.assign_mat([self.panel], lamb)
        EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        for frame, value in ((1, 0.0), (24, 1.0), (25, 1.0), (48, 0.0)):
            EmissiveGroups.key_weight("led", value, frame=frame)
        self._shots(("ShotA", 1, 24), ("ShotB", 25, 48))
        fbx = self._write(os.path.join(self.out, "lambert.fbx"), [self.panel])
        record, targets, names, played, verdict = self._read(fbx)
        (entry,) = record["materials"]
        self.assertEqual(entry["material"], "lambBase_led")
        self.assertEqual(entry["emission_strength"], 1.0)
        for have, want in zip(entry["emission_color"], (0.2, 0.4, 0.8)):
            self.assertAlmostEqual(have, want, places=4)
        curve = ptk.MeshConvert.record_curves(record)["ShotA"][("lambBase_led", "emission")]
        self.assertAlmostEqual(max(v for _t, v, _i in curve), 1.0, places=4, msg="the weight, 0..1")
        self.assertEqual(played, {"lambBase_led"})
        self.assertIn("lambBase_led", names)
        self.assertTrue(verdict.ok, verdict.summary())


class TestPublishedStrength(_GroupsCase):
    """Weight 1 is the base's own glow as the delivery states it: for every
    shader in ``ShaderAttributeMap.EMISSION_WEIGHT_ATTRS`` this instance can
    make, a copy's entry colour times its strength is its base's emissive
    factor in the ``materials`` record. Bug: an openPBR copy stated its
    luminance (1000 nits) as its strength, so the GLB gave it
    KHR_materials_emissive_strength 1000 beside a base the record states at
    weight 1 -- glowing 1000 times brighter. Fixed: 2026-11-07
    (``MayaEmissiveGroups.published_strength``)."""

    #: Each family's emission scalar, far from 1 so a wrong rule shows.
    SCALARS = {"standardSurface": 3.0, "aiStandardSurface": 3.0, "openPBRSurface": 1000.0, "StingrayPBS": 3.0}

    def test_every_weight_family_ships_its_base_glow_at_weight_1(self):
        from mayatk.env_utils.material_records import MaterialRecords
        from mayatk.mat_utils.shader_attribute_map import ShaderAttributeMap

        ran = []
        for node_type, attr in sorted(ShaderAttributeMap.EMISSION_WEIGHT_ATTRS.items()):
            if not self._available(node_type):
                continue
            scale = ShaderAttributeMap.emission_weight_scale(node_type)
            with self.subTest(shader=node_type, scale=scale):
                obj = cmds.polyCube(name=f"obj_{node_type}")[0]
                if node_type == "StingrayPBS":  # its attributes are its graph's
                    base = MatUtils.create_stingray_shader(f"base_{node_type}")
                    if not cmds.attributeQuery(attr, node=base, exists=True):
                        continue
                else:
                    base = cmds.shadingNode(node_type, asShader=True, name=f"base_{node_type}")
                colour_attr = ShaderAttributeMap.constant_attr(node_type, "emission")
                cmds.setAttr(f"{base}.{colour_attr}", 1.0, 0.5, 0.25, type="double3")
                cmds.setAttr(f"{base}.{attr}", self.SCALARS[node_type])
                MatUtils.assign_mat([obj], base)
                (copy,) = EmissiveGroups.add_group(f"g_{node_type}", [f"{obj}.f[0]"])
                EmissiveGroups.key_weight(f"g_{node_type}", 0.0, frame=1)
                EmissiveGroups.key_weight(f"g_{node_type}", 1.0, frame=24)
                (entry,) = [e for e in EmissiveGroups.render_effect_materials() if e["material"] == copy]
                (stated,) = [e for e in MaterialRecords.entries([obj]) if e["name"] == base]
                delivered = [c * entry["emission_strength"] for c in entry["emission_color"]]
                for have, want in zip(delivered, stated["emissiveFactor"]):
                    self.assertAlmostEqual(have, want, places=4, msg=f"{node_type}: weight 1 is the base's glow")
                self.assertAlmostEqual(
                    entry["emission_strength"], self.SCALARS[node_type] * scale, places=6
                )
                if scale != 1.0:  # a scalar in another unit: openPBR's nits
                    peak = max(v for _f, v in EmissiveGroups.HOST.emission_keys(copy))
                    self.assertAlmostEqual(peak, self.SCALARS[node_type], places=3, msg="the copy keys its nits")
                    curves = EmissiveGroups.weight_curves(
                        lambda c: [[f, v, "linear"] for f, v in EmissiveGroups.HOST.emission_keys(c)]
                    )
                    (curve,) = [c for c in curves if c["target"] == copy]
                    self.assertAlmostEqual(max(k[1] for k in curve["keys"]), 1.0, places=5, msg="its curve the weight")
                ran.append(node_type)
        self.assertIn("openPBRSurface", ran, "the scaled family must be exercised")
        self.assertIn("standardSurface", ran)

    def test_a_dimmed_luminance_ships_as_the_weight_it_renders_at(self):
        """An openPBR base at 200 nits renders at a fifth of 1000 (Arnold reads
        1000 nits as a weight of 1, ``ShaderAttributeMap.VALUE_SCALES``), so its
        copy states strength 0.2 and the record its base at 0.2. Bug: both read
        the luminance as a gate and shipped it at 1, full glow. Fixed: 2026-12-09"""
        from mayatk.env_utils.material_records import MaterialRecords

        if not self._available("openPBRSurface"):
            self.skipTest("openPBRSurface is not available")
        obj = cmds.polyCube(name="obj_dim")[0]
        base = cmds.shadingNode("openPBRSurface", asShader=True, name="base_dim")
        cmds.setAttr(f"{base}.emissionColor", 1.0, 0.5, 0.25, type="double3")
        cmds.setAttr(f"{base}.emissionLuminance", 200.0)
        MatUtils.assign_mat([obj], base)
        (copy,) = EmissiveGroups.add_group("g_dim", [f"{obj}.f[0]"])
        EmissiveGroups.key_weight("g_dim", 0.0, frame=1)
        EmissiveGroups.key_weight("g_dim", 1.0, frame=24)
        (entry,) = [e for e in EmissiveGroups.render_effect_materials() if e["material"] == copy]
        self.assertAlmostEqual(entry["emission_strength"], 0.2, places=6)
        (stated,) = [e for e in MaterialRecords.entries([obj]) if e["name"] == base]
        for have, want in zip(stated["emissiveFactor"], (0.2, 0.1, 0.05)):
            self.assertAlmostEqual(have, want, places=4)


class TestStates(_GroupsCase):
    """An indicator light's states in Maya: each a tint (multiplying the
    base's emission colour, keyed per channel on the copy's colour) and a
    weight, keyed stepped; the base colour kept on the copy, so the copy is
    in step while tinted. Added: 2026-11-24"""

    def _states(self):
        EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        EmissiveGroups.set_states("led")
        for frame, state in ((1, "off"), (10, "green"), (20, "amber")):
            EmissiveGroups.key_state("led", state, frame=frame)
        return "panelMat_led"

    def test_a_state_keys_the_base_colour_times_its_tint_stepped(self):
        copy = self._states()
        colour = lambda t: [cmds.getAttr(f"{copy}.emissionColor{c}", time=t) for c in "RGB"]
        for have, want in zip(colour(15), [0.0, 0.6, 0.0]):
            self.assertAlmostEqual(have, want, places=5, msg="green over the base's blue-white")
        for have, want in zip(colour(25), [0.2, 0.3, 0.0]):
            self.assertAlmostEqual(have, want, places=5, msg="amber")
        self.assertAlmostEqual(cmds.getAttr(f"{copy}.emission", time=5), 0.0, msg="off")
        self.assertAlmostEqual(cmds.getAttr(f"{copy}.emission", time=15), 1.0)
        self.assertEqual(set(cmds.keyTangent(f"{copy}.emissionColorG", query=True, outTangentType=True)), {"step"})
        self.assertEqual(set(cmds.keyTangent(f"{copy}.emission", query=True, outTangentType=True)), {"step"})
        keys = EmissiveGroups.HOST.emission_tint_keys(copy)
        self.assertEqual([k[0] for k in keys], [1.0, 10.0, 20.0])
        for have, want in zip(keys[2][1], [1.0, 0.5, 0.0]):
            self.assertAlmostEqual(have, want, places=5)
        self.assertTrue(all(k[2] for k in keys))
        for have, want in zip(EmissiveGroups.HOST.emission_color(copy), [0.2, 0.6, 1.0]):
            self.assertAlmostEqual(have, want, places=5, msg="the base's colour, kept")
        self.assertEqual(EmissiveGroups.HOST.emission_states(copy), EmissiveGroups.states("led"))
        cmds.currentTime(25)
        self.assertEqual(EmissiveGroups.list_groups()["led"]["state"], "amber")
        self.assertEqual(EmissiveGroups.sync(check_only=True), [], "a tinted copy is in step")
        for have, want in zip([cmds.getAttr(f"{self.panel_mat}.emissionColor{c}") for c in "RGB"], [0.2, 0.6, 1.0]):
            self.assertAlmostEqual(have, want, places=5, msg="the base keeps its colour")
        self.assertFalse(cmds.keyframe(self.panel_mat, query=True, keyframeCount=True), "the base is not keyed")

    def test_a_changed_base_colour_rekeys_the_tint_on_sync(self):
        copy = self._states()
        cmds.setAttr(f"{self.panel_mat}.emissionColor", 1.0, 1.0, 1.0, type="double3")
        (found,) = EmissiveGroups.sync(check_only=True)
        self.assertIn("emission colour", found)
        EmissiveGroups.sync()
        for have, want in zip([cmds.getAttr(f"{copy}.emissionColor{c}", time=25) for c in "RGB"], [1.0, 0.5, 0.0]):
            self.assertAlmostEqual(have, want, places=5, msg="amber, against the new colour")
        self.assertEqual(set(cmds.keyTangent(f"{copy}.emissionColorR", query=True, outTangentType=True)), {"step"})
        self.assertEqual(EmissiveGroups.sync(check_only=True), [])

    def test_a_rested_tint_and_its_keys_removed(self):
        EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        EmissiveGroups.set_tint("led", [0.0, 1.0, 0.0])
        for have, want in zip([cmds.getAttr(f"panelMat_led.emissionColor{c}") for c in "RGB"], [0.0, 0.6, 0.0]):
            self.assertAlmostEqual(have, want, places=5)
        for have, want in zip(EmissiveGroups.HOST.emission_tint("panelMat_led"), [0.0, 1.0, 0.0]):
            self.assertAlmostEqual(have, want, places=5)
        EmissiveGroups.key_tint("led", [1.0, 0.0, 0.0], frame=5)
        EmissiveGroups.remove_keys("led")
        self.assertEqual(EmissiveGroups.HOST.emission_tint_keys("panelMat_led"), [])
        self.assertEqual(cmds.keyframe("panelMat_led", query=True, keyframeCount=True), 0)

    def test_a_mapped_colour_and_a_lambert_are_refused_a_tint_by_name(self):
        EmissiveGroups.add_group("lamp", [f"{self.hull}.f[0]"])
        with self.assertRaises(ValueError) as raised:
            EmissiveGroups.set_tint("lamp", [1.0, 0.0, 0.0])
        self.assertIn("map", str(raised.exception))
        lambert = cmds.shadingNode("lambert", asShader=True, name="lamb")
        cmds.setAttr(f"{lambert}.incandescence", 1.0, 1.0, 1.0, type="double3")
        MatUtils.assign_mat([self.panel], lambert)
        EmissiveGroups.add_group("glow", [f"{self.panel}.f[0]"])
        with self.assertRaises(ValueError) as raised:
            EmissiveGroups.set_tint("glow", [1.0, 0.0, 0.0])
        self.assertIn("incandescence", str(raised.exception))

    def test_a_crossing_lands_the_states_and_tint_against_the_base_colour(self):
        """Review (2026-11-24): a bridge crossing dropped the states and tint
        keys and landed the weight's keys linear. The copy arrives as an
        interchange file brings it -- showing the tinted colour, no tags, no
        keys -- and lands whole, its tint against its base's colour."""
        copy = self._states()
        payload = EmissiveGroups.transfer_out(ptk.TransferContext())
        cmds.currentTime(15)  # green: the colour the file carries
        for attr in cmds.listAttr(copy, userDefined=True) or []:
            if cmds.attributeQuery(attr, node=copy, exists=True):  # a compound's children go with it
                cmds.deleteAttr(f"{copy}.{attr}")
        cmds.delete(cmds.listConnections(copy, type="animCurve"))
        EmissiveGroups.transfer_in(json.loads(json.dumps(payload)), ptk.TransferContext())
        keys = EmissiveGroups.HOST.emission_tint_keys(copy)
        self.assertEqual([k[0] for k in keys], [1.0, 10.0, 20.0])
        for have, want in zip(keys[2][1], [1.0, 0.5, 0.0]):
            self.assertAlmostEqual(have, want, places=5, msg="amber, against the base's colour")
        for have, want in zip(EmissiveGroups.HOST.emission_color(copy), [0.2, 0.6, 1.0]):
            self.assertAlmostEqual(have, want, places=5)
        self.assertEqual(EmissiveGroups.HOST.stepped_emission_frames(copy), [1.0, 10.0, 20.0])
        self.assertEqual(sorted(EmissiveGroups.HOST.emission_states(copy)), sorted(EmissiveGroups.DEFAULT_STATES))
        self.assertEqual(EmissiveGroups.sync(check_only=True), [])

    def test_a_colour_with_a_black_channel_is_refused_a_tint_and_rests_by_weight(self):
        """Review (2026-11-24): over an amber base (1, 0.5, 0) a tint's blue
        was stored as 0 and read back as 1, so a group showed no state and a
        joining copy glowed cyan. No tint lights a black channel: refused by
        name, the group's states its weight's."""
        cmds.setAttr(f"{self.panel_mat}.emissionColor", 1.0, 0.5, 0.0, type="double3")
        EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        with self.assertRaises(ValueError) as raised:
            EmissiveGroups.set_tint("led", [0.0, 1.0, 0.0])
        self.assertIn("black channel", str(raised.exception))
        self.assertEqual(sorted(EmissiveGroups.set_states("led")), ["off", "on"])
        EmissiveGroups.set_state("led", "off")
        self.assertEqual(EmissiveGroups.list_groups()["led"]["state"], "off")
        self.assertAlmostEqual(cmds.getAttr("panelMat_led.emission"), 0.0)

    def test_the_exports_duplicate_merge_keeps_each_groups_copy(self):
        """Bug (production export, 2026-11-24): two LEDs' copies of one base,
        alike at rest (both off), were merged by the Scene Exporter's
        ``reassign_duplicate_materials`` -- one LED then shipped no copy and
        switched with the other. Their group tags differ: never one. (A
        texture makes them merge candidates at all, as the lenses' shared
        cube maps did.)"""
        albedo = cmds.shadingNode("file", asTexture=True, name="panelAlbedo")
        cmds.setAttr(f"{albedo}.fileTextureName", "panel_albedo.png", type="string")
        cmds.connectAttr(f"{albedo}.outColor", f"{self.panel_mat}.baseColor")
        EmissiveGroups.add_group("led_a", [f"{self.panel}.f[0]"])
        EmissiveGroups.add_group("led_b", [f"{self.panel}.f[1]"])
        for group in ("led_a", "led_b"):
            EmissiveGroups.set_states(group)
            EmissiveGroups.set_state(group, "off")
        copies = ["panelMat_led_a", "panelMat_led_b"]
        self.assertEqual(MatUtils.find_duplicate_materials(copies), {})
        MatUtils.reassign_duplicate_materials(copies, delete=True)
        self.assertTrue(all(cmds.objExists(c) for c in copies))
        self.assertEqual(self.wears(self.panel, 1), "panelMat_led_b")

    def test_a_stingray_lens_takes_its_states(self):
        """The game shader indicator lenses wear: its ``emissive`` colour."""
        if not self._available("StingrayPBS"):
            self.skipTest("shaderFXPlugin not available")
        lens = MatUtils.create_stingray_shader("lensMat")
        if not cmds.attributeQuery("emissive", node=lens, exists=True):
            self.skipTest("StingrayPBS graph without an emissive colour")
        cmds.setAttr(f"{lens}.emissive", 1.0, 1.0, 1.0, type="double3")
        cmds.setAttr(f"{lens}.emissive_intensity", 4.0)
        MatUtils.assign_mat([self.panel], lens)
        EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        EmissiveGroups.set_states("led")
        EmissiveGroups.key_state("led", "off", frame=1)
        EmissiveGroups.key_state("led", "blue", frame=10)
        self.assertEqual([cmds.getAttr(f"lensMat_led.emissive{c}", time=12) for c in "RGB"], [0.0, 0.0, 1.0])
        self.assertAlmostEqual(cmds.getAttr("lensMat_led.emissive_intensity", time=12), 4.0)
        self.assertAlmostEqual(cmds.getAttr("lensMat_led.emissive_intensity", time=5), 0.0)
        self.assertEqual(EmissiveGroups.sync(check_only=True), [])


class TestStatesExport(_ExportCase):
    """A group keyed through its states, exported for real: the record names
    the states and the tint the delivered material shows; its curves carry
    the weight and each tint channel as the tint; the GLB plays weight x
    tint on the copy's one emissiveFactor. Added: 2026-11-24"""

    def test_a_states_group_ships_its_tint_and_plays_in_the_glb(self):
        EmissiveGroups.add_group("led", [f"{self.panel}.f[0]"])
        EmissiveGroups.set_states("led")
        for frame, state in ((1, "off"), (12, "green"), (30, "amber")):
            EmissiveGroups.key_state("led", state, frame=frame)
        cmds.currentTime(1)
        self._shots(("ShotA", 1, 48))
        fbx = self._write(os.path.join(self.out, "states.fbx"), [self.panel])
        record, targets, names, played, verdict = self._read(fbx)
        (entry,) = record["materials"]
        self.assertNotIn("channels", entry, "the curves name the channels")
        curves = ptk.MeshConvert.record_curves(record)["ShotA"]
        self.assertEqual(
            sorted(channel for target, channel in curves if target == "panelMat_led"),
            ["emission", "tint_b", "tint_g", "tint_r"],
        )
        self.assertEqual([s["name"] for s in entry["states"]], ["off", "green", "blue", "amber", "red"])
        self.assertEqual([round(c, 4) for c in entry["emission_color"]], [0.2, 0.6, 1.0])
        self.assertEqual(entry["tint"], [1.0, 1.0, 1.0], "off shows white at frame 1")
        self.assertTrue(verdict.ok, verdict.summary())
        green = sorted({round(v, 3) for _t, v, _i in curves[("panelMat_led", "tint_g")]})
        self.assertEqual(green, [0.5, 1.0], "the tint, not the colour")
        self.assertEqual(played, {"panelMat_led"})
        glb = fbx[:-4] + ".glb"
        with ptk.MeshConvert.open_glb(glb) as edit:
            gltf = edit.gltf
        index = names.index("panelMat_led")
        per_clip = {
            a.get("name"): [
                c["target"]["extensions"]["KHR_animation_pointer"]["pointer"]
                for c in a["channels"]
                if c["target"].get("path") == "pointer"
            ].count(f"/materials/{index}/emissiveFactor")
            for a in gltf["animations"]
        }
        # Maya's writer keeps its default take beside the split one.
        self.assertEqual(per_clip.get("ShotA"), 1, per_clip)
        self.assertEqual(set(per_clip.values()), {1}, f"one factor channel per clip: {per_clip}")


class TestNamespacedExport(_ExportCase):
    """A group's copy under a namespace, exported for real: the FBX and the
    GLB carry the material as ``ns:panelMat_signal`` (measured 2026-11-07),
    and the record names it so, its curve too, which every reader joins to
    the material. Bug: the GLB pass found no curve for ``ns:panelMat_signal``
    -- the weight animation was dropped without a word -- and the verifier
    failed a pair that was there. Fixed: 2026-11-07; since 2026-12-06 the
    curve names the material as the file does (a namespace's twin copies
    stay two)."""

    def test_a_namespaced_copy_plays_in_the_glb(self):
        EmissiveGroups.add_group("signal", [f"{self.panel}.f[0]"])
        for frame, value in ((1, 0.0), (24, 1.0)):
            EmissiveGroups.key_weight("signal", value, frame=frame)
        src = os.path.join(self.out, "source.ma")
        cmds.file(rename=src)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.currentUnit(time="film")
        cmds.playbackOptions(minTime=1, maxTime=24)
        cmds.file(src, i=True, namespace="ns")
        self.assertEqual(sorted(EmissiveGroups.HOST.copies()), ["ns:panelMat_signal"])
        fbx = self._write(os.path.join(self.out, "namespaced.fbx"), ["ns:panel"])
        record, targets, names, played, verdict = self._read(fbx)
        self.assertEqual([e["material"] for e in record["materials"]], ["ns:panelMat_signal"])
        self.assertEqual(targets, {"ns:panelMat_signal"}, "the curve, named as the file names it")
        self.assertIn("ns:panelMat_signal", names, "the GLB names it as the FBX does")
        self.assertEqual(played, {"ns:panelMat_signal"}, "its weight plays")
        self.assertTrue(verdict.ok, verdict.summary())


if __name__ == "__main__":
    unittest.main()
