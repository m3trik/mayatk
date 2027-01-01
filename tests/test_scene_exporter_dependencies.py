# !/usr/bin/python
# coding=utf-8
"""Scene Exporter: an FBX deliverable is self-contained.

The user's rule (2026-10-05): "all dependencies should be embedded into the
fbx. 0 sidecar." So an FBX deliverable carries its material textures (Embed
Media, pinned over a preset too), every file a scene record names (pythontk
``FbxMedia.embed_dependencies``) and the audio its events play, while the
texture passes stage their processed maps in scratch and the exporter keeps
its own records off the export folder: nothing ships beside the FBX. The
Unity half -- only the FBX copied into a project, every map resolved -- is
the Unity package's samples' Edit Mode tests (``<F>SampleTests``, on the
samples this exporter writes) and their twins' (``m3trik/tests/unity_e2e/``:
each sample delivered again by another producer or route).
"""

import json
import os
import unittest
from unittest.mock import patch

import maya.cmds as cmds
import maya.mel as mel
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter


class _DeliveryCase(MayaTkTestCase):
    """A saved scene in a project of its own, an export folder and an
    exporter: what each deliverable's tests start from."""

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("mtk_self_contained_fbx", policy="scoped")
        self.addCleanup(store.cleanup)
        root = store.dir_path().replace("\\", "/")
        self.project = f"{root}/proj"
        self.images = f"{self.project}/sourceimages"
        self.out = f"{root}/out"
        for folder in (f"{self.project}/scenes", self.images, self.out):
            os.makedirs(folder, exist_ok=True)
        with open(f"{self.project}/workspace.mel", "w") as fh:
            fh.write("//Maya 2025 Project Definition\n")
        original = cmds.workspace(q=True, rootDirectory=True)
        self.addCleanup(lambda: cmds.workspace(original, openWorkspace=True))
        cmds.workspace(self.project, openWorkspace=True)
        cmds.file(rename=f"{self.project}/scenes/self_contained.ma")
        cmds.file(save=True, type="mayaAscii", force=True)
        self.addCleanup(cmds.file, new=True, force=True)
        cmds.loadPlugin("fbxmaya", quiet=True)
        # The plug-in's flags are session-sticky MEL state the tests below set
        # (a stubbed preset turns Cameras on): put them back for the next module.
        flags = {
            flag: bool(mel.eval(f"{flag} -q"))
            for flag in ("FBXExportEmbeddedTextures", "FBXExportCameras")
        }
        self.addCleanup(
            lambda: [
                mel.eval(f"{flag} -v {'true' if on else 'false'}")
                for flag, on in flags.items()
            ]
        )
        self.exporter = SceneExporter(log_level="WARNING")
        self.exporter.confirm = lambda question: False

    def _textured_cube(self):
        """A cube whose lambert reads a PNG from the project's sourceimages."""
        png = f"{self.images}/Crate_Base_color.png"
        with open(png, "wb") as fh:
            fh.write(ptk.ImgUtils.encode_png(bytes((128, 64, 32)) * 16, 4, 4, channels=3))
        cube = cmds.polyCube(name="Crate")[0]
        mat = cmds.shadingNode("lambert", asShader=True, name="Crate_mat")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        tex = cmds.shadingNode("file", asTexture=True, name="Crate_file")
        cmds.setAttr(f"{tex}.fileTextureName", png, type="string")
        cmds.connectAttr(f"{tex}.outColor", f"{mat}.color", force=True)
        return cube, png

    def _export(self, objects, name, **tasks):
        ok = self.exporter.perform_export(
            export_dir=self.out,
            objects=objects,
            output_name=name,
            tasks={"export_data_node": True, **tasks},
        )
        return ok, os.path.join(self.out, f"{name}.fbx")


class TestSelfContainedFbx(_DeliveryCase):
    """What an FBX deliverable carries, and what is left beside it."""

    def test_material_textures_ride_inside_an_fbx(self):
        """A loose-media FBX needed its maps copied beside it; an FBX
        deliverable now carries them like a GLB does (Embed Media on)."""
        cube, png = self._textured_cube()
        ok, fbx = self._export([cube], "plain")
        self.assertTrue(ok and os.path.isfile(fbx))
        embedded = {row["name"]: row["bytes"] for row in ptk.FbxMedia.embedded(fbx)}
        self.assertEqual(embedded.get(os.path.basename(png)), os.path.getsize(png))

    def test_two_maps_of_one_name_ship_under_two(self):
        """A delivered file knows a map by its file name -- an FBX's media, a
        USD's textures folder, the materials record -- so two folders' maps of
        one name were one map in it, and a material wore the other's. Each has
        a name of its own for the write, and the scene keeps its paths.
        Added: 2026-12-07"""
        import io
        import zipfile

        from PIL import Image

        colors, nodes, cubes = {"Oak": (200, 60, 20), "Pine": (20, 90, 160)}, {}, []
        for look, color in colors.items():
            png = f"{self.images}/{look.lower()}/Wood_Base_color.png"
            os.makedirs(os.path.dirname(png))
            Image.new("RGB", (16, 16), color).save(png)
            cube = cmds.polyCube(name=look)[0]
            mat = cmds.shadingNode("lambert", asShader=True, name=f"{look}_mat")
            sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
            cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
            cmds.sets(cube, edit=True, forceElement=sg)
            node = cmds.shadingNode("file", asTexture=True, name=f"{look}_file")
            cmds.setAttr(f"{node}.fileTextureName", png, type="string")
            cmds.connectAttr(f"{node}.outColor", f"{mat}.color", force=True)
            cubes.append(cube)
            nodes[node] = cmds.getAttr(f"{node}.fileTextureName")

        def pixel(data):
            with Image.open(io.BytesIO(data)) as image:
                return image.convert("RGB").getpixel((4, 4))

        wanted = {
            "Oak_mat": ("Wood_Base_color.png", colors["Oak"]),
            "Pine_mat": ("pine_Wood_Base_color.png", colors["Pine"]),
        }
        both = {"output_format": "fbx_glb", "texture_file_type": "png"}
        for tasks in (both, {"optimize_textures": True}, {"output_format": "usd"}):
            with self.subTest(**tasks):
                name = "_".join(["wood", *map(str, tasks.values())])
                ok, path = self._export(cubes, name, **tasks)
                self.assertTrue(ok)
                inside = os.path.join(self.out, f"{name}_media")
                glb = os.path.join(self.out, f"{name}.glb")
                if os.path.isfile(glb):
                    worn = {}
                    with ptk.MeshConvert.open_glb(glb) as edit:
                        for material in edit.materials:
                            image = edit.images[edit.base_color_image(material)]
                            worn[material["name"]] = pixel(edit.image_bytes(image))
                    self.assertEqual(worn, {m: c for m, (_f, c) in wanted.items()})
                if tasks.get("output_format") == "usd":
                    path = os.path.join(self.out, f"{name}.usdz")
                    record = ptk.UsdDelivery.records(path)["materials"]
                    with zipfile.ZipFile(path) as package:
                        files = {os.path.basename(n): package.read(n) for n in package.namelist()}
                else:
                    record = ptk.FbxMedia.record(path, "materials")
                    os.makedirs(inside)
                    files = {}
                    for file in ptk.FbxMedia.extract(path, inside, names=[f for f, _c in wanted.values()]):
                        with open(os.path.join(inside, os.path.basename(file)), "rb") as fh:
                            files[os.path.basename(file)] = fh.read()
                    slots = {m["name"]: sorted(m["textures"].values()) for m in ptk.FbxFile.load(path).materials()}
                    self.assertEqual(slots, {m: [f] for m, (f, _c) in wanted.items()})
                read = {}
                for material in record["materials"]:
                    texture = material["pbrMetallicRoughness"]["baseColorTexture"]["index"]
                    uri = record["images"][record["textures"][texture]["source"]]["uri"]
                    read[material["name"]] = (uri, pixel(files[uri]))
                self.assertEqual(read, wanted)
                self.assertEqual({n: cmds.getAttr(f"{n}.fileTextureName") for n in nodes}, nodes)

    def test_a_shot_that_only_fades_is_a_clip_with_the_data_node_off_too(self):
        """The node holds still over a take that moves nothing, so an importer
        makes a clip of it; off, the hold went with the node, and the gate
        that finds it had no shots to hold the takes to. Added: 2026-12-07"""
        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        cube, _png = self._textured_cube()
        lamp = cmds.polyCube(name="Lamp")[0]
        cmds.parent(lamp, cmds.group(empty=True, name="Room"))
        cmds.move(4, 5, 6, lamp)
        RenderEffects.create(objects=[cube], mode="attribute")
        for frame, value in ((1, 0.0), (30, 1.0), (60, 0.0)):
            cmds.setKeyframe(cube, attribute="opacity", time=frame, value=value)
        cmds.playbackOptions(minTime=1, maxTime=60)
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("FadeIn", 1, 30)
        store.define_shot("FadeOut", 31, 60)
        reports, verify = [], TaskManager.verify_deliverables

        def kept(manager, *paths, **options):
            reports.append(verify(manager, *paths, **options))
            return reports[-1]

        with patch.object(TaskManager, "verify_deliverables", kept):
            for name, on in (("whole", True), ("plain", False)):
                ok, fbx = self._export([cube, "Room"], name, export_data_node=on, verify_deliverables=True)
                self.assertTrue(ok and os.path.isfile(fbx))
        for name, report in zip(("whole", "plain"), reports):
            with self.subTest(file=name):
                rows = {row.check: (row.status, row.detail) for row in report.rows}
                self.assertEqual([rows[c][0] for c in ("fbx_takes", "fbx_take_channels")], ["PASS"] * 2, rows)
        loaded = ptk.FbxFile.load(fbx, span_arrays=("KeyTime",))
        held = {take: {key[0] for key in curves if key[1] == "Lcl Translation"} for take, curves in loaded.take_curves().items()}
        self.assertEqual(held, {"FadeIn": {"Lamp"}, "FadeOut": {"Lamp"}})

    def test_the_fbx_names_no_folder_of_this_machine(self):
        """Bug: the delivered FBX carried the producer's user name and
        folders -- the staging file under the user's temp folder in its
        document URLs, Maya's project folder, each map's absolute source --
        to whoever opened it. The deliverable names none (pythontk
        ``FbxMedia.strip_machine_paths``), and its embedded map still
        resolves: re-imported from a copy elsewhere, the file node reads the
        map Maya extracted. Fixed: 2026-11-08"""
        cube, png = self._textured_cube()
        ok, fbx = self._export([cube], "portable")
        self.assertTrue(ok and os.path.isfile(fbx))
        with open(fbx, "rb") as fh:
            data = fh.read().lower()
        for folder in (os.path.expanduser("~"), self.project, self.images):
            for spelling in (folder.replace("\\", "/"), folder.replace("/", "\\")):
                self.assertFalse(spelling.lower().encode("utf-8") in data, spelling)
        self.assertFalse(b"appdata" in data, "the user's AppData folder")
        name = os.path.basename(png)
        self.assertIn(name, [row["name"] for row in ptk.FbxMedia.embedded(fbx)])
        self.assertIn(
            name,
            [n for m in ptk.FbxFile.load(fbx).materials() for n in m["textures"].values()],
        )
        # A reader finds the map with nothing beside the file.
        elsewhere = os.path.join(self.out, "client")
        os.makedirs(elsewhere)
        copy = os.path.join(elsewhere, "portable.fbx")
        with open(fbx, "rb") as src, open(copy, "wb") as dst:
            dst.write(src.read())
        os.remove(png)
        cmds.file(new=True, force=True)
        cmds.file(copy, i=True, type="FBX", ignoreVersion=True, options="fbx")
        read = [cmds.getAttr(f"{node}.fileTextureName") for node in cmds.ls(type="file")]
        self.assertTrue(read, "the import made no file node")
        for path in read:
            self.assertEqual(os.path.basename(path), name)
            self.assertTrue(os.path.isfile(path), path)

    def test_nothing_ships_beside_the_fbx(self):
        """The deliverable is the FBX alone: its maps ride inside it, and the
        exporter's own record of what shipped (``.scene_data.json``) lives in
        the per-user store (``SceneDataSidecar.store_dir``)."""
        from mayatk.env_utils.hierarchy_sync.scene_data_sidecar import (
            SceneDataSidecar,
        )

        cube, _png = self._textured_cube()
        # The hierarchy check is what makes a run record its baseline.
        ok, fbx = self._export([cube], "alone", check_hierarchy_vs_existing_fbx=True)
        self.assertTrue(ok and os.path.isfile(fbx))
        self.assertEqual(os.listdir(self.out), [os.path.basename(fbx)])
        self.assertTrue(os.path.isfile(SceneDataSidecar.manifest_path_for(fbx)))

    def test_a_preset_cannot_leave_an_fbx_s_media_outside(self):
        """A preset owns content choices, never whether the deliverable carries
        its media: what Maya's own ``fbxexport`` preset leaves (Embed Media
        off) is pinned back on, the preset's content choices standing.

        ``run_tasks`` is stubbed: it reads the options and stops the run right
        after the preset, for a run puts the session's own back at its end."""
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager

        cube = cmds.polyCube(name="preset_probe")[0]
        preset = os.path.join(self.out, "p.fbxexportpreset")
        with open(preset, "w") as fh:
            fh.write("; preset\n")

        def _load(*_args, **_kwargs):
            mel.eval("FBXExportEmbeddedTextures -v false")
            mel.eval("FBXExportCameras -v true")

        seen = {}

        def _read(*_args, **_kwargs):
            for flag in ("FBXExportEmbeddedTextures", "FBXExportCameras"):
                seen[flag] = bool(mel.eval(f"{flag} -q"))
            return False

        with (
            patch.object(SceneExporter, "load_fbx_export_preset", side_effect=_load),
            patch.object(TaskManager, "run_tasks", side_effect=_read),
        ):
            self.exporter.perform_export(
                export_dir=self.out,
                objects=[cube],
                preset_file=preset,
                tasks={"output_format": "fbx", "smart_bake": False},
            )
        self.assertTrue(seen["FBXExportEmbeddedTextures"])
        self.assertTrue(seen["FBXExportCameras"], "a content choice was lost")

    def test_the_shipped_audio_rides_inside_under_its_event_names(self):
        """Unity matches an AudioClip to an ``audio`` cue by its sound, the
        file name the delivery carries -- the track id with its file's
        extension, whatever the source file is called: the file goes in under
        it."""
        import wave

        from mayatk.audio_utils._audio_utils import AudioUtils

        sound = f"{self.project}/sound"
        os.makedirs(sound, exist_ok=True)
        wav = f"{sound}/footstep_take3.wav"
        with wave.open(wav, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(22050)
            out.writeframes(b"\x00\x10" * 2205)
        cube = cmds.polyCube(name="Crate")[0]
        track = AudioUtils.add_clip(wav, 1, name="footstep")
        ok, fbx = self._export([cube], "audio")
        self.assertTrue(ok and os.path.isfile(fbx))
        embedded = {row["name"]: row["bytes"] for row in ptk.FbxMedia.embedded(fbx)}
        self.assertEqual(embedded.get(f"{track}.wav"), os.path.getsize(wav), embedded)
        # The record's digest of the track is the SHA-256 of the bytes inside
        # -- what Unity hashes an extracted or library clip to before it
        # stands in for the track (ptk.AudioUtils.media_digests). Added:
        # 2026-10-31
        import hashlib

        inside = os.path.join(self.out, "inside")
        os.makedirs(inside)
        written = ptk.FbxMedia.extract(fbx, inside, names=[f"{track}.wav"])
        with open(written[f"{track}.wav"], "rb") as fh:
            self.assertEqual(
                ptk.FbxMedia.record(fbx, ptk.SceneRecords.AUDIO.key)["media"],
                {f"{track}.wav": hashlib.sha256(fh.read()).hexdigest()},
            )

    def test_processed_textures_stage_in_scratch_for_every_format(self):
        """The texture passes' copies are read by the write and carried inside
        the deliverable -- embedded in an FBX, packaged in a USD: a
        ``textures/`` folder beside either was a sidecar."""
        tm = self.exporter.task_manager
        mel.eval("FBXExportEmbeddedTextures -v false")  # whatever the session says
        for name, output_format in (("staged.fbx", "fbx"), ("staged.usdz", "usd")):
            with self.subTest(output_format=output_format):
                tm.begin_run(
                    ptk.ExportRun(
                        export_path=os.path.join(self.out, name),
                        output_format=output_format,
                    )
                )
                staging = tm._texture_staging_dir("convert")
                self.assertFalse(
                    os.path.normcase(os.path.abspath(staging)).startswith(
                        os.path.normcase(os.path.abspath(self.out))
                    ),
                    staging,
                )
                self.assertFalse(os.path.exists(os.path.join(self.out, "textures")))


class TestSelfContainedUsd(_DeliveryCase):
    """A USD deliverable is one ``.usdz`` package: the layer mayaUsd writes,
    the scene's records on the prim ``data_export`` and every file either
    names inside, as the FBX of the same scene carries them. Added: 2026-12-05"""

    def setUp(self):
        super().setUp()
        try:
            cmds.loadPlugin("mayaUsdPlugin", quiet=True)
            from pxr import Usd  # noqa: F401 -- bundled with mayaUsd
        except Exception:  # noqa: BLE001
            self.skipTest("mayaUsdPlugin not available")

    def _scene(self):
        """A textured cube and a sound its one cue plays; the track's id."""
        import wave

        from mayatk.audio_utils._audio_utils import AudioUtils

        sound = f"{self.project}/sound"
        os.makedirs(sound, exist_ok=True)
        wav = f"{sound}/footstep_take3.wav"
        with wave.open(wav, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(22050)
            out.writeframes(b"\x00\x10" * 2205)
        cube, png = self._textured_cube()
        return cube, png, wav, AudioUtils.add_clip(wav, 1, name="footstep")

    def _export_usd(self, objects, name, **tasks):
        ok = self.exporter.perform_export(
            export_dir=self.out,
            objects=objects,
            output_name=name,
            tasks={"export_data_node": True, "output_format": "usd", **tasks},
        )
        return ok, os.path.join(self.out, f"{name}.usdz")

    def test_the_package_carries_the_records_and_the_files_they_name(self):
        import hashlib
        import zipfile

        from pxr import Usd

        cube, png, wav, track = self._scene()
        ok, usdz = self._export_usd([cube], "crate")
        self.assertTrue(ok and os.path.isfile(usdz), usdz)
        # One file, and nothing beside it.
        self.assertEqual(os.listdir(self.out), ["crate.usdz"])
        self.assertEqual(ptk.UsdzPackager.verify(usdz)["issues"], [])
        entries = ptk.UsdFile.list_package(usdz)
        self.assertEqual(entries[:2], ["crate.usda", "crate.usdc"])
        self.assertIn(f"audio/{track}.wav", entries)
        self.assertIn(os.path.basename(png), [os.path.basename(e) for e in entries])
        # The records ride one prim under the default prim, each as JSON text.
        stage = Usd.Stage.Open(usdz)
        carrier = stage.GetDefaultPrim().GetChild("data_export")
        self.assertTrue(carrier.IsValid(), [str(p.GetPath()) for p in stage.Traverse()])
        self.assertEqual(
            [p.GetName() for p in stage.Traverse() if ptk.SceneStoreBase.is_carrier(p.GetName())],
            ["data_export"],
        )
        records = ptk.UsdDelivery.records(usdz)
        audio = ptk.SceneRecords.AUDIO.key
        self.assertIn(audio, records)
        # The note is at the stage's head (its root layer's customLayerData),
        # never among the records it describes.
        self.assertNotIn(ptk.SceneRecords.HANDOFF.key, records)
        self.assertEqual(ptk.UsdDelivery.note(usdz)["version"], ptk.SceneRecords.HANDOFF.version)
        self.assertEqual(
            json.loads(carrier.GetAttribute(f"userProperties:{audio}").Get()), records[audio]
        )
        # The cue's sound is the file inside, by the digest the record states.
        with zipfile.ZipFile(usdz) as package:
            inside = package.read(f"audio/{track}.wav")
        with open(wav, "rb") as fh:
            self.assertEqual(inside, fh.read())
        self.assertEqual(
            records[audio]["media"], {f"{track}.wav": hashlib.sha256(inside).hexdigest()}
        )
        # Every map the stage names resolves inside the package.
        from pxr import Sdf, UsdShade

        named = [
            attr.Get()
            for prim in stage.Traverse()
            if prim.IsA(UsdShade.Shader)
            for attr in prim.GetAttributes()
            if isinstance(attr.Get(), Sdf.AssetPath) and attr.Get().path
        ]
        self.assertTrue(named, "the stage names no map")
        for asset in named:
            self.assertIn("crate.usdz[", asset.resolvedPath, asset)

    def test_the_package_states_the_records_the_fbx_of_the_scene_carries(self):
        """One read returns the same records from either file: every record
        but the note (which describes its own file) and the materials (whose
        images each file names its own way) is the FBX's, value for value."""
        cube, _png, _wav, _track = self._scene()
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(cube, attribute="translateX", time=20, value=5)
        ok, fbx = self._export([cube], "crate_fbx")
        self.assertTrue(ok and os.path.isfile(fbx))
        ok, usdz = self._export_usd([cube], "crate_usd")
        self.assertTrue(ok and os.path.isfile(usdz))
        from_fbx, from_usd = ptk.FbxMedia.records(fbx), ptk.UsdDelivery.records(usdz)
        self.assertEqual(sorted(from_usd), sorted(from_fbx))
        own = {ptk.SceneRecords.HANDOFF.key, ptk.SceneRecords.MATERIALS.key}
        for key in sorted(set(from_fbx) - own):
            with self.subTest(record=key):  # each file draws its own ids
                usd, fbx = (ptk.SceneRecords.by_key(key).without_ids(each[key]) for each in (from_usd, from_fbx))
                self.assertEqual(usd, fbx)

    def test_the_probe_holds_the_lights_the_fbxs_does(self):
        """A baked bench, its probe and the light that lit it: the USD shipped
        the bake's own probe, where the FBX of the same scene ships it with
        the light's highlight drawn in, and a copy for the bench. The two hold
        the same files, each record naming the bench as its file does.
        Added: 2026-12-07"""
        try:
            import cv2  # noqa: F401 -- it reads the probe
            import numpy as np
        except ImportError as error:
            self.skipTest(str(error))
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        bench, _png = self._textured_cube()
        cmds.polyUVSet(bench, copy=True, uvSet="map1", newUVSet="lightmap")
        maps = {}
        for name, shape in (("Bench_Lightmap.exr", (8, 8, 3)), ("Bench_Probe.exr", (32, 64, 3))):
            maps[name] = f"{self.images}/{name}"
            with open(maps[name], "wb") as fh:
                fh.write(ptk.ImgUtils.encode_hdr_exr_pixels(np.full(shape, 0.2, np.float32)))
        LightmapRecords.commit({bench: maps["Bench_Lightmap.exr"]})
        LightmapRecords.commit_probe(maps["Bench_Probe.exr"], (0, 120, 50), [(-200, -100, -200), (200, 250, 200)])
        lamp = cmds.listRelatives(cmds.pointLight(name="Lamp", intensity=5.0), parent=True)[0]
        cmds.move(30, 100, 20, lamp)
        shipped = {}
        for ok, path in (self._export([bench], "bench_fbx"), self._export_usd([bench], "bench_usd")):
            self.assertTrue(ok and os.path.isfile(path), path)
            reader = ptk.UsdDelivery if path.endswith(".usdz") else ptk.FbxMedia
            probe = reader.records(path)["lightmaps"]["probe"]
            folder = os.path.join(self.project, reader.__name__)
            os.makedirs(folder)
            files = reader.extract(path, folder, [probe["map"], probe["environment"], *(c["map"] for c in probe["highlights"])])
            shipped[path] = {name: ptk.ImgUtils.cv2_read(each, -1) for name, each in files.items()}
            self.assertEqual([[o["name"] for o in c["objects"]] for c in probe["highlights"]], [[bench]])
        from_fbx, from_usd = shipped.values()
        self.assertEqual(sorted(from_usd), ["Bench_Probe_Environment.exr", "Bench_Probe_Highlight1.exr", "Bench_Probe_Lights.exr"])
        self.assertEqual(sorted(from_fbx), sorted(from_usd))
        for name, image in from_usd.items():
            with self.subTest(file=name):
                np.testing.assert_allclose(image, from_fbx[name], rtol=1e-2, atol=1e-3)
        lit, captured = (float(from_usd[f"Bench_Probe_{which}.exr"].max()) for which in ("Lights", "Environment"))
        self.assertGreater(lit, 1.2 * captured, "the light is in it")

    def test_a_map_is_the_exported_objects_own_whatever_else_the_scene_baked(self):
        """The folders a USD's files were looked for in were the whole
        scene's, most-read first, so the folder two objects outside the export
        read came first, and an old copy of the exported one's map in it
        shipped; an FBX looks in the export's own. Added: 2026-12-07"""
        try:
            import numpy as np
        except ImportError as error:
            self.skipTest(str(error))
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        bench, _png = self._textured_cube()
        others = [cmds.polyCube(name=name)[0] for name in ("Stool", "Shelf")]
        own, old = (ptk.ImgUtils.encode_hdr_exr_pixels(np.full((8, 8, 3), v, np.float32)) for v in (0.2, 0.8))
        for name, baked, other in (("Bench", [bench], "Room"), ("Room", others, "Bench")):
            folder = f"{self.images}/{name}"
            os.makedirs(folder)
            for which, content in ((name, own), (other, old)):
                with open(f"{folder}/{which}_Lightmap.exr", "wb") as fh:
                    fh.write(content)
            for each in baked:
                cmds.polyUVSet(each, copy=True, uvSet="map1", newUVSet="lightmap")
            LightmapRecords.commit({each: f"{folder}/{name}_Lightmap.exr" for each in baked})
        for ok, path in (self._export([bench], "bench_fbx"), self._export_usd([bench], "bench_usd")):
            self.assertTrue(ok and os.path.isfile(path), path)
            reader = ptk.UsdDelivery if path.endswith(".usdz") else ptk.FbxMedia
            folder = os.path.join(self.project, reader.__name__)
            os.makedirs(folder)
            with self.subTest(reader=reader.__name__):
                inside = reader.extract(path, folder, ["Bench_Lightmap.exr"])["Bench_Lightmap.exr"]
                with open(inside, "rb") as fh:
                    self.assertEqual(fh.read(), own)

    def test_the_data_node_turned_off_leaves_the_formats_own_scene(self):
        """Export Scene Data Node off, the same scene as with it on but for
        the node: its takes, its map and its sound stay where the format has
        a place of its own for them. The row only left the node out of the
        export set, so a scene with shots (or an All export) shipped it, in
        every format. Added: 2026-12-07"""
        from pxr import Usd

        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.env_utils.fbx_utils import FbxUtils
        from mayatk.node_utils.data_nodes import DataNodes

        cube, png, _wav, track = self._scene()
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(cube, attribute="translateX", time=20, value=5)
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("Intro", 1, 10, objects=[cube])
        store.define_shot("Outro", 11, 20, objects=[cube])
        FbxUtils.publish(FbxUtils.export_context(mode=ptk.ExportContext.AUTHORING))
        own = DataNodes.dump_export_nodes()  # what the scene itself holds
        self.assertTrue(own)
        stated = {}
        for name, on in (("whole", True), ("plain", False)):
            ok, fbx = self._export([cube], name, output_format="fbx_glb", export_data_node=on)
            self.assertTrue(ok and os.path.isfile(fbx))
            ok, usdz = self._export_usd([cube], f"{name}_usd", export_data_node=on)
            self.assertTrue(ok and os.path.isfile(usdz))
            with open(fbx, "rb") as fh:
                sounds = fh.read().count(b"RIFF")
            loaded = ptk.FbxFile.load(fbx)
            stage = Usd.Stage.Open(usdz)
            stated[name] = {
                "nodes": {r["props"][1] for r in loaded.iter_objects() if r["name"] == "Model"},
                "takes": loaded.take_names(),
                "media": {row["name"] for row in ptk.FbxMedia.embedded(fbx)},
                "sounds": sounds,
                "prims": {p.GetName() for p in stage.Traverse()},
                "entries": [os.path.basename(arc) for arc in ptk.UsdFile.list_package(usdz)[2:]],
            }
            held = [ptk.FbxMedia.records(fbx), ptk.UsdDelivery.records(usdz)]
            notes = [ptk.FbxMedia.note(fbx), ptk.UsdDelivery.note(usdz)]
            glb = os.path.splitext(fbx)[0] + ".glb"
            if os.path.isfile(glb):
                with ptk.MeshConvert.open_glb(glb) as edit:
                    held.append(ptk.SceneRecords.glb_held(edit.gltf))
                    stated[name]["glb"] = {n["name"] for n in edit.gltf["nodes"]}
                    stated[name]["clips"] = [a["name"] for a in edit.gltf["animations"]]
                notes.append(ptk.MeshConvert.read_glb_handoff(glb))
            for records, note in zip(held, notes):
                self.assertEqual(bool(records), on, sorted(records))
                self.assertEqual(sorted(note["records"]), sorted(records))
                said = [line for line in note["left_out"] if line.startswith("records (animation")]
                self.assertEqual(len(said), 0 if on else 1, note["left_out"])
        whole, plain = stated["whole"], stated["plain"]
        self.assertEqual({n.split(b"\x00")[0] for n in whole["nodes"] - plain["nodes"]}, {b"data_export"})
        self.assertEqual(whole["prims"] - {"whole_usd"}, plain["prims"] - {"plain_usd"} | {"data_export"})
        self.assertEqual(plain["takes"], ["Intro", "Outro"])
        self.assertIn(os.path.basename(png), plain["media"] & set(plain["entries"]))
        self.assertIn(f"{track}.wav", plain["entries"])
        self.assertEqual((whole["sounds"], plain["sounds"]), (1, 1), "the FBX's own sound")
        self.assertEqual(whole.get("glb", set()) - plain.get("glb", set()), {"data_export"} if "glb" in whole else set())
        self.assertEqual(whole.get("clips"), plain.get("clips"))
        # The scene is as it was, its node with it, and so is the next export's baseline.
        self.assertEqual(DataNodes.dump_export_nodes(), own)
        paths = self.exporter.task_manager._build_full_hierarchy_set()
        self.assertFalse([p for p in paths if ptk.SceneStoreBase.is_carrier(p)], paths)

    def test_a_map_of_a_type_a_package_does_not_take_stops_the_export_by_name(self):
        """Rule: a file of a type the container's standard does not list stops
        the write, naming the file and the types it takes; nothing is
        converted or renamed silently, and no partial package is left."""
        cube, png = self._textured_cube()
        tga = f"{self.images}/Crate_Base_color.tga"
        os.replace(png, tga)
        cmds.setAttr("Crate_file.fileTextureName", tga, type="string")
        with self.assertRaises(RuntimeError) as refused:
            self._export_usd([cube], "refused")
        self.assertEqual(os.listdir(self.out), [])
        self.assertIn("Crate_Base_color.tga", str(refused.exception))
        self.assertIn(".png", str(refused.exception))


if __name__ == "__main__":
    unittest.main()
