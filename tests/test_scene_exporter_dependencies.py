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
import struct
import unittest
import zlib
from unittest.mock import patch

import maya.cmds as cmds
import maya.mel as mel
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter


def png_bytes(width: int = 4, height: int = 4) -> bytes:
    """A small RGB PNG, written without an imaging library."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    rows = b"".join(b"\x00" + b"\x80\x40\x20" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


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
            fh.write(png_bytes())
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

        ``run_tasks`` is stubbed to stop the run right after the preset."""
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager

        cube = cmds.polyCube(name="preset_probe")[0]
        preset = os.path.join(self.out, "p.fbxexportpreset")
        with open(preset, "w") as fh:
            fh.write("; preset\n")

        def _load(*_args, **_kwargs):
            mel.eval("FBXExportEmbeddedTextures -v false")
            mel.eval("FBXExportCameras -v true")

        with (
            patch.object(SceneExporter, "load_fbx_export_preset", side_effect=_load),
            patch.object(TaskManager, "run_tasks", return_value=False),
        ):
            self.exporter.perform_export(
                export_dir=self.out,
                objects=[cube],
                preset_file=preset,
                tasks={"output_format": "fbx", "smart_bake": False},
            )
        self.assertTrue(mel.eval("FBXExportEmbeddedTextures -q"))
        self.assertTrue(mel.eval("FBXExportCameras -q"), "a content choice was lost")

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
            with self.subTest(record=key):
                self.assertEqual(from_usd[key], from_fbx[key])

    def test_a_write_without_the_data_node_states_no_prim(self):
        cube, _png = self._textured_cube()
        ok, usdz = self._export_usd([cube], "plain", export_data_node=False)
        self.assertTrue(ok and os.path.isfile(usdz))
        self.assertEqual(ptk.UsdDelivery.records(usdz), {})
        from pxr import Usd

        stage = Usd.Stage.Open(usdz)
        self.assertFalse(
            [p.GetName() for p in stage.Traverse() if ptk.SceneStoreBase.is_carrier(p.GetName())]
        )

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
