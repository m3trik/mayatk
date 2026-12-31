# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.mat_utils.marmoset_bridge.

Regression coverage for the Maya-side of the bridge -- export, manifest and
template rendering. The Toolbag invocation itself is intentionally not
exercised here (it needs the external executable);
``tests/mock_tests/test_marmoset_bridge.py`` covers the pure-Python layers. The
panel is tentacle's shared Marmoset Bridge (its ``test_marmoset_bridge_panel.py``).

Tests run inside a live Maya session via ``run_tests.py`` and catch:

- ``fbxmaya`` plugin not pre-loaded in interactive Maya.
- A real shading graph survives the MatManifest -> JSON round-trip.
- Every bundled template renders to valid Python with no placeholder tokens
  surviving.
"""

import ast
import json
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import maya.cmds as cmds

from mayatk.mat_utils.marmoset_bridge._marmoset_bridge import (
    MarmosetEngine,
    MarmosetBridge,
    SEND_TO,
    ROUND_TRIP,
)
from mayatk.mat_utils.marmoset_bridge import parameters as _params
from mayatk.mat_utils.marmoset_bridge.marmoset_bake import MarmosetBake

from base_test import MayaTkTestCase


class TestMarmosetBridgeRender(MayaTkTestCase):
    """No Toolbag needed: render every template against a real Maya scene."""

    def setUp(self):
        super().setUp()
        self.out_dir = tempfile.mkdtemp(prefix="marmoset_test_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.out_dir, ignore_errors=True)
        super().tearDown()

    def test_every_template_mode_renders_and_parses(self):
        """Every declared (template, mode) pair must render to valid Python."""
        bridge = MarmosetBridge()
        pairs = MarmosetEngine.list_template_modes()
        self.assertTrue(pairs, "No bundled templates found.")

        for stem, mode in pairs:
            with self.subTest(template=stem, mode=mode):
                rendered = bridge.render_template(
                    template=stem,
                    mode=mode,
                    model_path=os.path.join(self.out_dir, "x.fbx"),
                    manifest_path=os.path.join(self.out_dir, "x.materials.json"),
                    output_dir=self.out_dir,
                )
                self.assertIsNotNone(rendered, f"{stem} ({mode}) did not render.")
                try:
                    ast.parse(rendered)
                except SyntaxError as e:
                    self.fail(f"{stem} ({mode}) produced invalid Python: {e}")

                for key in _params.PARAMS:
                    self.assertNotIn(
                        f"__{key}__",
                        rendered,
                        f"Placeholder __{key}__ leaked into {stem}.py ({mode})",
                    )

    def test_roundtrip_mode_forces_save_and_quit(self):
        """Roundtrip mode wires SAVE_PATH + SHOULD_QUIT into the rendered script."""
        bridge = MarmosetBridge()
        rendered = bridge.render_template(
            template="bake",
            mode=ROUND_TRIP,
            model_path=os.path.join(self.out_dir, "scene.fbx"),
            manifest_path=os.path.join(self.out_dir, "scene.materials.json"),
            output_dir=self.out_dir,
        )
        self.assertIn("SHOULD_QUIT = True", rendered)
        self.assertIn("scene.tbscene", rendered)


class TestMarmosetBridgeExport(MayaTkTestCase):
    """Validate the export half end-to-end against a live Maya session.

    AppLauncher.launch is mocked across this suite so a Toolbag install on
    the test machine cannot accidentally pop a real Toolbag window when the
    bridge falls through to PATH candidates.
    """

    def setUp(self):
        super().setUp()
        self.out_dir = tempfile.mkdtemp(prefix="marmoset_test_")
        self._launch_patch = unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.launch",
            return_value=None,
        )
        self._launch_patch.start()

    def tearDown(self):
        import shutil

        self._launch_patch.stop()
        shutil.rmtree(self.out_dir, ignore_errors=True)
        super().tearDown()

    def test_the_fbx_write_takes_nothing_from_the_sessions_last_export(self):
        """Measured 2026-12-12: a bake sent after an export that set Z up,
        meters and instances wrote a Z-up file, a meter a unit, its two
        instances one mesh; sent first in the session, Y up, centimeters, two."""
        import pythontk as ptk
        from mayatk.env_utils.fbx_utils import FbxUtils

        def written(path):
            fbx = ptk.FbxFile.load(path)
            rows = [
                row["props"]
                for block in fbx.section("GlobalSettings")["children"]
                if block["name"] == "Properties70"
                for row in block["children"]
            ]
            up = next(int(p[4]) for p in rows if p[0] == b"UpAxis")
            return up, fbx.meters_per_unit(), fbx.objects_census().get("Geometry", 0)

        cube = cmds.polyCube(name="marmoset_sticky_cube")[0]
        copy = cmds.instance(cube)[0]
        self.addCleanup(FbxUtils.reset_export)
        FbxUtils.set_fbx_options(
            {
                "FBXExportUpAxis": "z",
                "FBXExportConvertUnitString": "m",
                "FBXExportInstances": True,
            }
        )
        path = os.path.join(self.out_dir, "sticky.fbx")
        MarmosetBridge(toolbag_path="not-used.exe")._export_model_fbx(path, [cube, copy], {})
        self.assertEqual(written(path), (1, 0.01, 2))

    def test_send_loads_fbx_plugin_and_writes_artefacts(self):
        """send() must load fbxmaya, write the FBX, and emit a valid script."""
        if cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            try:
                cmds.unloadPlugin("fbxmaya", force=True)
            except RuntimeError:
                self.skipTest("fbxmaya cannot be unloaded in this session.")

        cube = cmds.polyCube(name="marmoset_test_cube")[0]

        bridge = MarmosetBridge(toolbag_path="not-used.exe")
        result = bridge.send(
            objects=[cube],
            output_dir=self.out_dir,
            output_name="scene",
            template="bake",
            mode=SEND_TO,
            toolbag_exe=None,  # blocked: launch returns None via patched AppLauncher
        )

        # send_to with a launch that returns None counts as a failure --
        # the bridge surfaces that as result=None. Even so, FBX and
        # manifest should have been written *before* the launch attempt.
        self.assertTrue(
            cmds.pluginInfo("fbxmaya", query=True, loaded=True),
            "Bridge should have loaded fbxmaya before exporting.",
        )

        fbx_path = Path(self.out_dir) / "scene.fbx"
        manifest_path = Path(self.out_dir) / "scene.materials.json"
        script_path = Path(self.out_dir) / "scene_bake_send_to.py"

        self.assertTrue(fbx_path.is_file(), f"FBX not written: {fbx_path}")
        self.assertGreater(fbx_path.stat().st_size, 0, "FBX is empty.")
        self.assertTrue(manifest_path.is_file(), f"Manifest missing: {manifest_path}")
        self.assertTrue(script_path.is_file(), f"Script missing: {script_path}")

        with open(manifest_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertIn("materials", payload)

        rendered = script_path.read_text(encoding="utf-8")
        ast.parse(rendered)
        for key in _params.PARAMS:
            self.assertNotIn(f"__{key}__", rendered)

        # result is None when launch fails -- that's expected for this mock.
        self.assertIsNone(result)

    @staticmethod
    def _fake_toolbag_bake(*map_stems):
        """An ``AppLauncher.run`` stand-in that writes *map_stems* as bake maps.

        Toolbag writes into the ``OUTPUT_DIR`` the rendered script declares --
        a local scratch dir, since the engine stages roundtrip bakes off the
        (possibly cloud-synced) destination and relocates them afterwards.
        """

        def fake_run(exe, args=None, cwd=None, timeout=None, **kwargs):
            import re

            script_body = Path(args[-1]).read_text(encoding="utf-8")
            bake_root = Path(re.search(r'OUTPUT_DIR = r"(.*)"', script_body).group(1))
            for stem in map_stems:
                (bake_root / f"bake_{stem}.tga").write_bytes(b"")
            r = unittest.mock.MagicMock()
            r.returncode = 0
            r.stdout = ""
            r.stderr = ""
            return r

        return fake_run

    def _temp_workspace(self):
        """Open a throwaway Maya project; reopen the previous one on cleanup.

        Opened, never set (``EnvUtils.set_current_workspace``): in the GUI
        pass that is File > Set Project, which writes the folder to the
        person's recent-projects list."""
        import shutil

        previous = cmds.workspace(query=True, rootDirectory=True)
        root = tempfile.mkdtemp(prefix="marmoset_ws_")
        cmds.workspace(root, openWorkspace=True)

        def _restore():
            if previous and os.path.isdir(previous):
                cmds.workspace(previous, openWorkspace=True)
            shutil.rmtree(root, ignore_errors=True)

        self.addCleanup(_restore)
        return root

    def test_roundtrip_reports_newly_generated_maps(self):
        """Roundtrip should diff the bake scratch dir and surface the new files.

        ``texture_dir`` is named explicitly so this stays a test of the
        relocation itself; where an *unset* one resolves to is the subject of
        :meth:`test_bake_maps_land_in_the_project_texture_folder`.
        """
        cube = cmds.polyCube(name="marmoset_roundtrip_cube")[0]

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("Normal", "AmbientOcclusion"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_dir=self.out_dir,
                texture_dir=self.out_dir,
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        self.assertEqual(result["mode"], ROUND_TRIP)
        outputs = result.get("outputs") or []
        leaf_names = sorted(os.path.basename(p) for p in outputs)
        # Relocation strips the template's constant 'bake_' stem so the
        # production files carry only the texture-set / material identity.
        self.assertIn("Normal.tga", leaf_names)
        self.assertIn("AmbientOcclusion.tga", leaf_names)
        for p in outputs:
            self.assertEqual(
                Path(p).resolve().parent,
                Path(self.out_dir).resolve(),
                "Roundtrip outputs must be relocated into the texture dir.",
            )

    def test_the_roundtrip_runs_toolbag_hidden(self):
        """Toolbag has no headless mode: a roundtrip runs it where no one sees
        it (``AppLauncher.run(hidden=True)``); ``ROUNDTRIP_HIDDEN = False`` shows
        it. Added: 2026-10-19"""
        engine = "mayatk.mat_utils.marmoset_bridge._marmoset_engine"
        cube = cmds.polyCube(name="marmoset_hidden_cube")[0]
        for hidden in (True, False):
            with self.subTest(hidden=hidden), unittest.mock.patch(
                f"{engine}.MarmosetEngine.ROUNDTRIP_HIDDEN", hidden
            ), unittest.mock.patch(
                f"{engine}.AppLauncher.run",
                side_effect=self._fake_toolbag_bake("Normal"),
            ) as run:
                result = MarmosetBridge(toolbag_path="fake_toolbag.exe").send(
                    objects=[cube],
                    output_dir=self.out_dir,
                    texture_dir=self.out_dir,
                    output_name="rt",
                    template="bake",
                    mode=ROUND_TRIP,
                )
                self.assertIsNotNone(result)
                self.assertIs(run.call_args.kwargs.get("hidden"), hidden)

    def test_a_timed_out_hidden_roundtrip_names_what_shows_toolbag(self):
        """A dialog Toolbag opened would have waited unseen: the error says so,
        only where the run really was hidden. Added: 2026-10-19"""
        import subprocess

        from mayatk.mat_utils.marmoset_bridge._marmoset_engine import (
            AppLauncher,
            MarmosetEngine,
        )

        def timing_out(exe, args=None, timeout=None, **kwargs):
            raise subprocess.TimeoutExpired(exe, timeout)

        for hides in (True, False):
            engine = MarmosetEngine(toolbag_path="fake_toolbag.exe")
            with self.subTest(hides=hides), unittest.mock.patch.object(
                AppLauncher, "run", staticmethod(timing_out)
            ), unittest.mock.patch.object(
                AppLauncher, "can_hide", staticmethod(lambda: hides)
            ), unittest.mock.patch.object(engine.logger, "error") as error:
                self.assertIsNone(engine._run_roundtrip("bake.py", self.out_dir))
                message = error.call_args.args[0]
                self.assertIn("timed out", message)
                self.assertEqual("ROUNDTRIP_HIDDEN = False" in message, hides)
                self.assertEqual("Show App Window" in message, hides)

    def test_show_app_window_shows_toolbag_for_the_roundtrip(self):
        """The panel's Show App Window (``SHOW_APP_WINDOW``, off by default)
        shows Toolbag for the roundtrip it rides in, as ``ROUNDTRIP_HIDDEN =
        False`` does: a hidden app waiting on a dialog can't be answered. The
        bake template -- the one with a roundtrip -- exposes its row.
        Added: 2026-10-19"""
        from mayatk.mat_utils.marmoset_bridge import template_params
        from mayatk.mat_utils.marmoset_bridge._marmoset_engine import _TEMPLATE_DIR

        spec = _params.PARAMS["SHOW_APP_WINDOW"]
        self.assertEqual((spec.kind, spec.default), ("bool", False))
        self.assertIn("dialog", spec.tooltip)
        self.assertIs(template_params.DEFAULTS["SHOW_APP_WINDOW"], False)
        bake = (_TEMPLATE_DIR / "bake.py").read_text(encoding="utf-8")
        self.assertIn("SHOW_APP_WINDOW", _params.Parameters.referenced_keys(bake))

        engine = "mayatk.mat_utils.marmoset_bridge._marmoset_engine"
        cube = cmds.polyCube(name="marmoset_show_cube")[0]
        for params, hidden in (
            ({}, True),
            ({"SHOW_APP_WINDOW": False}, True),
            ({"SHOW_APP_WINDOW": True}, False),
        ):
            with self.subTest(params=params), unittest.mock.patch(
                f"{engine}.AppLauncher.run",
                side_effect=self._fake_toolbag_bake("Normal"),
            ) as run:
                result = MarmosetBridge(toolbag_path="fake_toolbag.exe").send(
                    objects=[cube],
                    output_dir=self.out_dir,
                    texture_dir=self.out_dir,
                    output_name="rt",
                    template="bake",
                    mode=ROUND_TRIP,
                    params=params,
                )
                self.assertIsNotNone(result)
                self.assertIs(run.call_args.kwargs.get("hidden"), hidden)

    def test_a_cancelled_roundtrip_returns_at_once_and_says_so(self):
        """Esc held during a hidden bake (the ambient CancelScope the panel's
        ``@Cancelable`` Send activates, which a real hidden run polls) ends
        Toolbag: the log says the roundtrip was cancelled, ``OperationCancelled``
        reaches the caller -- never swallowed into an ordinary failure -- and no
        maps are collected. Added: 2026-10-19"""
        import pythontk as ptk

        engine = "mayatk.mat_utils.marmoset_bridge._marmoset_engine"
        cube = cmds.polyCube(name="marmoset_cancel_cube")[0]

        def cancelled(exe, args=None, timeout=None, **kwargs):
            ptk.CancelScope.check()  # the checkpoint a hidden run polls
            raise AssertionError("the run never reached its checkpoint")

        bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
        scope = ptk.CancelScope("Toolbag")
        scope.cancel("escape")
        with unittest.mock.patch(
            f"{engine}.AppLauncher.run", side_effect=cancelled
        ), unittest.mock.patch.object(bridge.logger, "warning") as warned:
            with scope.activate(), self.assertRaises(ptk.OperationCancelled):
                bridge.send(
                    objects=[cube],
                    output_dir=self.out_dir,
                    texture_dir=self.out_dir,
                    output_name="rt",
                    template="bake",
                    mode=ROUND_TRIP,
                )
        logged = " ".join(str(call.args[0]) for call in warned.call_args_list)
        self.assertIn("cancelled", logged)
        self.assertEqual(
            [p for p in os.listdir(self.out_dir) if p.endswith((".png", ".tga"))], []
        )

    def test_bake_maps_land_in_the_project_texture_folder(self):
        """Baked maps go to ``sourceimages/baked``, not beside the handoff files.

        Regression: with the maps written next to the scene, every one of them
        was external to sourceimages, so the exporter's texture consolidation
        copied them in -- straight onto the name of the SOURCE map that fed the
        bake. Refusing to clobber it, staging renamed each map ``_1``, ``_2``,
        ... and the scene ended up referencing the numbered copies. Landing
        them in the project's texture folder to begin with leaves that pass
        nothing to copy and nothing to rename.  Added: 2026-08-18
        """
        root = self._temp_workspace()
        cube = cmds.polyCube(name="marmoset_texdir_cube")[0]

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("MAT_Base_Color"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_dir=self.out_dir,
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        expected = Path(root) / "sourceimages" / MarmosetBake.HOST.TEXTURE_SUBDIR
        self.assertEqual(
            Path(result["texture_dir"]).resolve(),
            expected.resolve(),
            "Bake maps must be destined for the project's texture folder.",
        )
        outputs = result.get("outputs") or []
        self.assertTrue(outputs, "Roundtrip produced no maps")
        for p in outputs:
            self.assertEqual(Path(p).resolve().parent, expected.resolve())
            self.assertTrue(os.path.isfile(p), f"{p} was not written")
        # The handoff artifacts stay where the caller put them.
        self.assertEqual(
            Path(result["output_dir"]).resolve(), Path(self.out_dir).resolve()
        )
        self.assertFalse(
            [f for f in os.listdir(self.out_dir) if f.lower().endswith(".tga")],
            "Maps must not also be left beside the handoff artifacts.",
        )

    def test_rebake_files_its_maps_under_the_source_material_name(self):
        """A second roundtrip overwrites the first's maps instead of stacking.

        After bake 1 the target meshes wear ``<mat>_BAKED``, and Toolbag names
        each output after the FBX material -- so the run must file them under
        the source material or the project collects a whole second generation
        of maps that differ only by a suffix.  Added: 2026-08-18
        """
        root = self._temp_workspace()
        cube = cmds.polyCube(name="marmoset_rebake_cube")[0]
        shader = cmds.shadingNode("lambert", asShader=True, name="REBAKE_BAKED")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="REBAKE_BAKEDSG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("REBAKE_BAKED_Base_Color"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_dir=self.out_dir,
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
                # The assignment half needs readable images; this test is about
                # where the FILES land, which is settled before that runs.
                params={"ASSIGN_MATERIAL": False},
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        baked = Path(root) / "sourceimages" / MarmosetBake.HOST.TEXTURE_SUBDIR
        landed = sorted(p.name for p in baked.iterdir())
        self.assertEqual(
            landed,
            ["REBAKE_Base_Color.tga"],
            "a re-bake's map must be filed under the source material name",
        )
        self.assertFalse(
            [n for n in landed if "BAKED" in n],
            "no map file may carry the material's _BAKED marker",
        )

    def test_explicit_texture_dir_wins_over_the_project_default(self):
        """A caller that names ``texture_dir`` keeps it, project or no project.

        Added: 2026-08-18
        """
        import shutil

        self._temp_workspace()
        chosen = tempfile.mkdtemp(prefix="marmoset_texdir_")
        self.addCleanup(shutil.rmtree, chosen, True)
        cube = cmds.polyCube(name="marmoset_texdir_explicit")[0]

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("MAT_Roughness"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_dir=self.out_dir,
                texture_dir=chosen,
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        self.assertEqual(Path(result["texture_dir"]).resolve(), Path(chosen).resolve())
        for p in result.get("outputs") or []:
            self.assertEqual(Path(p).resolve().parent, Path(chosen).resolve())

    def test_roundtrip_stages_its_handoff_in_temp_and_cleans_up(self):
        """With no Output Dir named, a bake roundtrip must not write beside the scene.

        Regression: the panel's blank Output Dir resolved to the scene/workspace
        dir, so every roundtrip left ``<scene>.fbx`` / ``.materials.json`` /
        ``.bake_pairs.json`` / the rendered script / ``.tbscene`` in the
        project next to the scene file. A roundtrip runs Toolbag BLOCKING and
        relocates its only durable output (the maps) into the texture folder,
        so those artifacts are intermediates the run itself consumes: they
        belong in a swept temp dir that the successful run then removes.
        Added: 2026-08-18
        """
        root = self._temp_workspace()
        cube = cmds.polyCube(name="marmoset_scratch_cube")[0]

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("MAT_Base_Color"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        handoff = Path(result["output_dir"]).resolve()
        # Not in the project, and not beside the scene file.
        self.assertFalse(
            str(handoff).lower().startswith(str(Path(root).resolve()).lower()),
            f"Hand-off artifacts landed inside the project: {handoff}",
        )
        temp_root = str(Path(tempfile.gettempdir()).resolve()).lower()
        self.assertTrue(
            str(handoff).lower().startswith(temp_root),
            f"Hand-off dir is not under the system temp dir: {handoff}",
        )
        # ... and the successful run took it away with it.
        self.assertFalse(
            handoff.exists(), f"Hand-off scratch dir survived the run: {handoff}"
        )
        # The maps -- the run's only durable output -- are untouched.
        outputs = result.get("outputs") or []
        self.assertTrue(outputs, "Roundtrip produced no maps")
        for p in outputs:
            self.assertTrue(os.path.isfile(p), f"{p} did not survive the cleanup")

    def test_roundtrip_keeps_an_explicit_output_dir(self):
        """A caller/user that NAMES an Output Dir keeps its files. Added: 2026-08-18"""
        self._temp_workspace()
        cube = cmds.polyCube(name="marmoset_explicit_out")[0]

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("MAT_Base_Color"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_dir=self.out_dir,
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        self.assertEqual(
            Path(result["output_dir"]).resolve(), Path(self.out_dir).resolve()
        )
        self.assertTrue(
            (Path(self.out_dir) / "rt.fbx").is_file(),
            "An explicitly named Output Dir must keep its hand-off artifacts.",
        )

    def test_a_roundtrip_with_no_output_dir_saves_its_scene_in_the_project(self):
        """The saved ``.tbscene`` is the one artifact of a roundtrip a user
        opens again: with the hand-off in scratch it goes to the scene
        project's ``<FBX export rule>/marmoset`` (``data/marmoset``), never
        into the scratch the run then deletes. Added: 2026-10-13"""
        import re

        root = self._temp_workspace()
        cube = cmds.polyCube(name="marmoset_tbscene_cube")[0]
        saved = {}
        bake = self._fake_toolbag_bake("MAT_Base_Color")

        def fake_run(exe, args=None, cwd=None, timeout=None, **kwargs):
            body = Path(args[-1]).read_text(encoding="utf-8")
            saved["path"] = re.search(r'SAVE_PATH = r"(.*)"', body).group(1)
            return bake(exe, args=args, cwd=cwd, timeout=timeout)

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=fake_run,
        ):
            result = MarmosetBridge(toolbag_path="fake_toolbag.exe").send(
                objects=[cube], output_name="rt", template="bake", mode=ROUND_TRIP
            )
        self.assertIsNotNone(result)
        expected = Path(root) / "data" / "marmoset" / "rt.tbscene"
        self.assertEqual(
            os.path.normcase(os.path.normpath(saved["path"])),
            os.path.normcase(os.path.normpath(str(expected))),
        )

    def test_a_send_to_with_no_output_dir_hands_off_from_its_own_scratch(self):
        """Blank Output Dir: a send_to's hand-off goes to temp scratch, a fresh
        folder per send -- never the scene folder, and never one shared folder
        a second send rewrites while the first Toolbag still reads it.
        Added: 2026-10-13"""
        import pythontk as ptk

        root = self._temp_workspace()
        cube = cmds.polyCube(name="marmoset_send_scratch")[0]
        bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
        dirs = []
        with (
            unittest.mock.patch.object(
                bridge.deliverer,
                "_launch_toolbag",
                return_value=unittest.mock.MagicMock(),
            ),
            unittest.mock.patch.object(
                type(bridge.deliverer), "toolbag_log_path", None
            ),
        ):
            for _ in range(2):
                result = bridge.send(
                    objects=[cube], output_name="scene", template="import", mode=SEND_TO
                )
                self.assertIsNotNone(result)
                dirs.append(os.path.normcase(os.path.realpath(result["output_dir"])))
        temp_root = os.path.normcase(os.path.realpath(ptk.TempArtifacts.root()))
        for d in dirs:
            self.assertTrue(d.startswith(temp_root), d)
            self.assertFalse(d.startswith(os.path.normcase(os.path.realpath(root))), d)
        self.assertNotEqual(dirs[0], dirs[1], "two sends shared one hand-off folder")

    def test_the_maps_follow_the_scenes_project_not_the_active_one(self):
        """A scene saved in project A while B is active bakes into A's
        ``sourceimages/baked``. Added: 2026-10-13"""
        import shutil

        self._temp_workspace()  # B: the active project
        other = os.path.realpath(tempfile.mkdtemp(prefix="marmoset_scene_proj_"))
        self.addCleanup(shutil.rmtree, other, True)
        import pythontk as ptk

        ptk.Workspace.create(other, create_dirs=False)
        os.makedirs(os.path.join(other, "scenes"))
        cmds.file(rename=os.path.join(other, "scenes", "shot.ma"))
        self.assertEqual(
            os.path.normcase(os.path.normpath(MarmosetBake.HOST.texture_dir())),
            os.path.normcase(os.path.join(other, "sourceimages", "baked")),
        )

    def test_the_panel_reads_its_registry_templates_and_modes_off_the_engine(self):
        """tentacle's shared Marmoset Bridge builds its rows from
        ``MarmosetBridge.params_registry()``, describes templates from
        ``TEMPLATE_DIR`` and fills its combo from ``list_template_modes()``, all
        off the class; the engine's defaults read the same registry."""
        self.assertIs(MarmosetBridge.params_registry(), _params.Parameters)
        self.assertEqual(
            MarmosetBridge().params_defaults(), _params.Parameters.defaults()
        )
        self.assertTrue((MarmosetBridge.TEMPLATE_DIR / "bake.py").is_file())
        modes = MarmosetBridge.list_template_modes()
        self.assertEqual(modes, MarmosetEngine.list_template_modes())
        self.assertIn(("bake", ROUND_TRIP), modes)

    def test_roundtrip_keeps_the_scratch_when_the_maps_land_in_it(self):
        """No project texture folder -> the maps ARE the scratch dir; keep it.

        The cleanup is guarded on where the delivered files actually landed:
        with no workspace, ``texture_dir`` falls back to the hand-off dir, and
        deleting it would destroy the bake.  Added: 2026-08-18
        """
        import shutil

        cube = cmds.polyCube(name="marmoset_no_project_cube")[0]

        # No project texture folder -> the engine keeps the maps in the run's
        # own output dir, which here IS the scratch.
        no_project = unittest.mock.patch.object(
            MarmosetBake.HOST, "texture_dir", lambda: ""
        )
        no_project.start()
        self.addCleanup(no_project.stop)

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run",
            side_effect=self._fake_toolbag_bake("MAT_Base_Color"),
        ):
            bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
            result = bridge.send(
                objects=[cube],
                output_name="rt",
                template="bake",
                mode=ROUND_TRIP,
            )

        self.assertIsNotNone(result, "Roundtrip returned None unexpectedly")
        handoff = Path(result["output_dir"]).resolve()
        # The run root is the parent (``<prefix>_<tag>/handoff``); remove all of
        # it, and assert the shape rather than assuming it -- an rmtree on a
        # wrongly-derived parent would be a very bad way to find out.
        root = handoff.parent
        self.assertTrue(root.name.startswith(f"{MarmosetBridge.payload_prefix}_"))
        self.addCleanup(shutil.rmtree, str(root), True)
        outputs = result.get("outputs") or []
        self.assertTrue(outputs, "Roundtrip produced no maps")
        self.assertTrue(
            handoff.is_dir(),
            "The scratch dir holds the only copy of the maps; it must survive.",
        )
        for p in outputs:
            self.assertTrue(os.path.isfile(p), f"{p} was swept away with the scratch")

    def test_send_to_keeps_its_handoff_artifacts(self):
        """send_to is read by a DETACHED Toolbag; its files must outlive us.

        Added: 2026-08-18
        """
        cube = cmds.polyCube(name="marmoset_send_to_keep")[0]

        bridge = MarmosetBridge(toolbag_path="not-used.exe")
        bridge.send(
            objects=[cube],
            output_dir=self.out_dir,
            output_name="scene",
            template="bake",
            mode=SEND_TO,
        )
        self.assertTrue(
            (Path(self.out_dir) / "scene.fbx").is_file(),
            "send_to must leave its hand-off FBX on disk for Toolbag to read.",
        )

    def test_send_with_explicit_material_path_propagates_to_manifest(self):
        """A textured standardSurface gets baseColor recorded in the manifest."""
        cube = cmds.polyCube(name="marmoset_textured")[0]

        shader = cmds.shadingNode("standardSurface", asShader=True, name="M_Test")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{shader}SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)

        # Bind a real file node with a path to baseColor.
        tex_path = (Path(self.out_dir) / "test_diffuse.png").as_posix()
        Path(tex_path).write_bytes(b"")  # empty stub is fine for path serialization
        file_node = cmds.shadingNode("file", asTexture=True, name="file_M_Test_BC")
        cmds.setAttr(f"{file_node}.fileTextureName", tex_path, type="string")
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.baseColor", force=True)

        bridge = MarmosetBridge(toolbag_path="not-used.exe")
        bridge.send(
            objects=[cube],
            output_dir=self.out_dir,
            output_name="scene",
            template="import",
            mode=SEND_TO,
        )

        manifest = json.loads(
            (Path(self.out_dir) / "scene.materials.json").read_text(encoding="utf-8")
        )
        self.assertIn("materials", manifest)
        mat_entry = manifest["materials"].get(shader)
        self.assertIsNotNone(
            mat_entry,
            f"Expected '{shader}' in manifest, got {list(manifest['materials'])}",
        )
        # MatManifest preserves Maya's native path separator (\\ on Windows);
        # normalize both sides before comparing so the test is OS-portable.
        self.assertEqual(
            os.path.normpath(mat_entry.get("baseColor", "")),
            os.path.normpath(tex_path),
        )


class TestBakeClassification(MayaTkTestCase):
    """High Poly set splitting + pairs-sidecar collision handling.

    Regression source: a retopo/UV-transfer scene whose source and target
    hierarchies reuse identical mesh names (|STATIC|HAMMER vs |HIGH|HAMMER).
    The leaf-keyed pairs sidecar silently let one side win, and suffix
    pairing had nothing to match -- the explicit High Poly set flow is the
    fix, with the sidecar collision now dropped loudly instead.
    """

    def tearDown(self):
        from mayatk.mat_utils.bake_sets import BakeSourceSet

        BakeSourceSet.clear()
        super().tearDown()

    @staticmethod
    def _grouped_cube(group_name, cube_name):
        grp = cmds.group(empty=True, name=group_name)
        cube = cmds.polyCube()[0]
        cube = cmds.parent(cube, grp)[0]
        cmds.rename(cube, cube_name)
        return cmds.ls(grp, long=True)[0]

    @staticmethod
    def _pairs(objects, high, low, **kwargs):
        """The sides of the meshes the model of *objects* holds."""
        return MarmosetBake.pairs([names for _, names in MarmosetBake.HOST.meshes(objects)], high, low, **kwargs)

    def test_pairs_manifest_drops_colliding_leaf_names(self):
        src = self._grouped_cube("pairs_src_high", "pairs_part")
        tgt = self._grouped_cube("pairs_tgt_low", "pairs_part")
        pairs = self._pairs([src, tgt], "_high", "_low")
        self.assertEqual(
            pairs,
            {},
            "Identical leaf names on both sides must be dropped, not "
            "silently overwritten.",
        )

    def test_pairs_manifest_classifies_distinct_names(self):
        src = self._grouped_cube("pairs2_src_high", "pairs2_a")
        tgt = self._grouped_cube("pairs2_tgt_low", "pairs2_b")
        pairs = self._pairs([src, tgt], "_high", "_low")
        self.assertEqual(pairs, {"pairs2_a": "source", "pairs2_b": "target"})

    def test_pairs_manifest_tags_group_children_by_default(self):
        """Name the GROUP root once: every mesh under it inherits the suffix.

        Real Maya DAG (not the mocked chain walk) -- this is what the
        SUFFIX_INCLUDE_CHILDREN default buys the user, and the sidecar is the
        only thing that carries it past Toolbag's transform-flattening import.
        """
        src = self._grouped_cube("pairs3_src_source", "pairs3_a")
        tgt = self._grouped_cube("pairs3_tgt", "pairs3_b")
        pairs = self._pairs([src, tgt], "_source", "")
        self.assertEqual(pairs, {"pairs3_a": "source"})

    def test_the_suffix_fallback_and_bake_source_rows_are_registered(self):
        """The rows tentacle's Marmoset Bridge grays while a Bake Source set
        exists (its ``SUFFIX_FALLBACK_KEYS``), and the Bake Source row whose
        three buttons its bridge base answers by name. ``set_param_enabled``
        ignores an unknown key, so a row renamed here would silently stay live
        there."""
        for key in ("HIGH_SUFFIX", "LOW_SUFFIX", "SUFFIX_INCLUDE_CHILDREN"):
            self.assertIn(key, _params.Parameters.PARAMS)
        actions = [c[1] for c in _params.PARAMS["BAKE_SOURCE_SET"].choices]
        self.assertEqual(
            actions,
            [
                "set_bake_source_from_selection",
                "select_bake_source",
                "clear_bake_source",
            ],
        )

    def test_pairs_manifest_include_children_off_needs_own_suffix(self):
        """With the flag off, a suffixed group no longer adopts its meshes."""
        src = self._grouped_cube("pairs4_src_source", "pairs4_a")
        own = self._grouped_cube("pairs4_plain", "pairs4_b_source")
        pairs = self._pairs(
            [src, own], "_source", "", include_children=False
        )
        self.assertEqual(pairs, {"pairs4_b_source": "source"})

    def test_the_split_sends_the_sets_members_to_the_source(self):
        from mayatk.mat_utils.bake_sets import BakeSourceSet

        src = self._grouped_cube("split_src", "split_src_mesh")
        tgt = self._grouped_cube("split_tgt", "split_tgt_mesh")
        BakeSourceSet.define([src])

        log = unittest.mock.MagicMock()
        targets, sources = MarmosetBake.HOST.split([tgt, src], {}, log)
        self.assertEqual(targets, [tgt])
        self.assertEqual(sources, [src])
        log.warning.assert_not_called()

        # A group above a source would carry it into the targets' file.
        above = cmds.ls(cmds.group(src, name="split_above"), long=True)[0]
        targets, sources = MarmosetBake.HOST.split([tgt, above], {}, log)
        self.assertEqual((targets, sources), ([tgt], [f"{above}|split_src"]))
        self.assertIn("contains Bake Source set members", log.warning.call_args[0][0])

    def test_cage_measurement_warns_when_source_is_the_target_surface(self):
        """A UV re-layout send (source == target geometry) is not a high->low
        bake: the measurement sees a zero standoff and must say so, pointing
        at the UV Transfer tool, instead of letting the ray-cast bleed."""
        import logging

        src = self._grouped_cube("coinc_src", "coinc_mesh")
        tgt = self._grouped_cube("coinc_tgt", "coinc_mesh")  # identical cube
        bridge = MarmosetBridge(toolbag_path="not-used.exe")
        with self.assertLogs(bridge.logger, level=logging.WARNING) as logs:
            measured = MarmosetBake(bridge)._cage([src], [tgt])
        self.assertIn("CAGE_STANDOFFS", measured)
        self.assertTrue(any("COINCIDENT" in m for m in logs.output))
        self.assertTrue(any("Transfer Textures" in m for m in logs.output))

    def test_cage_measurement_is_quiet_for_a_real_standoff(self):
        import logging

        src = self._grouped_cube("stand_src", "stand_mesh")
        tgt = self._grouped_cube("stand_tgt", "stand_mesh")
        cmds.scale(2.0, 2.0, 2.0, src)  # source stands 0.5 off the target cube
        bridge = MarmosetBridge(toolbag_path="not-used.exe")
        with self.assertNoLogs(bridge.logger, level=logging.WARNING):
            measured = MarmosetBake(bridge)._cage([src], [tgt])
        self.assertGreater(max(measured["CAGE_STANDOFFS"].values()), 0.4)

    def test_bake_produce_exports_high_companion(self):
        """With the set defined, the bake export splits into two FBX files."""
        from mayatk.mat_utils.bake_sets import BakeSourceSet

        src = self._grouped_cube("comp_src", "comp_mesh")
        tgt = self._grouped_cube("comp_tgt", "comp_mesh")
        BakeSourceSet.define([src])

        out_dir = tempfile.mkdtemp(prefix="marmoset_test_")
        self.addCleanup(__import__("shutil").rmtree, out_dir, ignore_errors=True)
        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.launch",
            return_value=None,
        ):
            bridge = MarmosetBridge(toolbag_path="not-used.exe")
            bridge.send(
                objects=[tgt],
                output_dir=out_dir,
                output_name="scene",
                template="bake",
                mode=SEND_TO,
            )

        self.assertTrue((Path(out_dir) / "scene.fbx").is_file())
        self.assertTrue(
            (Path(out_dir) / "scene_source.fbx").is_file(),
            "High Poly set must export as a companion FBX.",
        )
        self.assertFalse(
            (Path(out_dir) / "scene.bake_pairs.json").exists(),
            "Two-file mode needs no pairs sidecar.",
        )
        rendered = (Path(out_dir) / "scene_bake_send_to.py").read_text(encoding="utf-8")
        self.assertIn("scene_source.fbx", rendered)

    def test_manifest_includes_materials_from_group_selection(self):
        """A group root selection must resolve its descendants' materials."""
        from mayatk.mat_utils.mat_manifest import MatManifest

        grp = cmds.group(empty=True, name="manifest_grp")
        cube = cmds.polyCube(name="manifest_cube")[0]
        cube = cmds.parent(cube, grp)[0]
        shader = cmds.shadingNode(
            "standardSurface", asShader=True, name="M_ManifestGrp"
        )
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{shader}SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        # A textured slot is required: textureless materials are (rightly)
        # dropped from the manifest, and this test is about hierarchy
        # expansion, not the empty-material filter.
        tex_dir = tempfile.mkdtemp(prefix="marmoset_test_")
        self.addCleanup(__import__("shutil").rmtree, tex_dir, ignore_errors=True)
        tex_path = (Path(tex_dir) / "grp_diffuse.png").as_posix()
        Path(tex_path).write_bytes(b"")
        file_node = cmds.shadingNode("file", asTexture=True, name="file_M_GrpBC")
        cmds.setAttr(f"{file_node}.fileTextureName", tex_path, type="string")
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.baseColor", force=True)

        manifest = MatManifest.build([cmds.ls(grp, long=True)[0]])
        self.assertIn(
            shader,
            manifest["materials"],
            "Group selection produced an empty manifest (get_mats reads "
            "direct shapes only; build must expand the hierarchy).",
        )


class TestBakedMaterialAssignment(MayaTkTestCase):
    """The way back of the bake tool against real shading groups (Toolbag stubbed).

    The mock suite's stand-ins answered what the code expected: a reclaim that
    renames nothing, a shading group with no members left, a whole-mesh
    target. Measured in a fresh mayapy (2026-09-27), all three were wrong:

    - every re-bake that replaced its previous material RAISED after deleting
      it (``_retire_previous_network`` read the shading group under the name
      the reclaim had just changed), aborting the remaining texture sets;
    - a partial re-bake deleted the earlier ``<mat>_BAKED`` while meshes
      outside the bake still wore it, leaving them with NO shading group;
    - a target wearing two materials per face came back wearing the LAST
      set whole, the other set's faces clobbered.
    """

    def setUp(self):
        super().setUp()
        import shutil

        self.maps = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "temp_tests",
            "marmoset_assign_maps",
        )
        shutil.rmtree(self.maps, ignore_errors=True)
        os.makedirs(self.maps)
        self.addCleanup(shutil.rmtree, self.maps, ignore_errors=True)
        self.bridge = MarmosetBridge(toolbag_path="unused.exe")
        self.warnings = []
        self.bridge.logger = unittest.mock.MagicMock()
        self.bridge.logger.warning.side_effect = lambda msg, *a: self.warnings.append(
            str(msg) % a if a else str(msg)
        )

    def _landed(self, maps, worn, aliases=None):
        """``{material: the one made of its maps}`` once a bake has brought *maps* back."""
        import pythontk as ptk

        extras = {"bake_assignments": worn, "texture_set_aliases": aliases or {}}
        request = ptk.HandoffRequest(template="bake", mode=ROUND_TRIP, extras=extras)
        result = {"outputs": maps, "texture_dir": self.maps}
        return self.bridge._tool(request).land(result, [], None, request).get("materials", {})

    def _png(self, name, rgb):
        from PIL import Image

        path = os.path.join(self.maps, name).replace("\\", "/")
        Image.new("RGB", (4, 4), rgb).save(path)
        return path

    @staticmethod
    def _material(name):
        shader = cmds.shadingNode("standardSurface", asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        return shader, sg

    @staticmethod
    def _shaders_on(mesh):
        """``{surface shader: faces}`` on *mesh* (``None`` = the whole mesh)."""
        from mayatk.mat_utils._mat_utils import MatUtils

        out = {}
        for sg, faces in MatUtils.get_shading_assignments(mesh).items():
            for shader in cmds.listConnections(f"{sg}.surfaceShader") or []:
                out[shader] = sorted(faces) if faces else None
        return out

    def test_a_rebake_replaces_its_previous_material_without_raising(self):
        cube = cmds.ls(cmds.polyCube(name="rebake_cube")[0], long=True)[0]
        _, sg = self._material("N_BAKED")
        cmds.sets(cube, edit=True, forceElement=sg)
        created = self._landed(
            [self._png("N_Base_Color.png", (40, 40, 200))],
            {"N_BAKED": [cube]},
            aliases={"N_BAKED": "N"},
        )
        self.assertEqual(created, {"N_BAKED": "N_BAKED"})
        self.assertEqual(self._shaders_on(cube), {"N_BAKED": None})
        self.assertFalse(cmds.objExists("N_BAKED1"))

    def test_a_partial_rebake_keeps_the_material_another_mesh_wears(self):
        baked = cmds.ls(cmds.polyCube(name="partial_baked")[0], long=True)[0]
        other = cmds.ls(cmds.polyCube(name="partial_other")[0], long=True)[0]
        _, sg = self._material("M_BAKED")
        cmds.sets([baked, other], edit=True, forceElement=sg)
        created = self._landed(
            [self._png("M_Base_Color.png", (200, 40, 40))],
            {"M_BAKED": [baked]},
            aliases={"M_BAKED": "M"},
        )
        self.assertEqual(self._shaders_on(other), {"M_BAKED": None})
        self.assertTrue(created.get("M_BAKED"))
        self.assertEqual(self._shaders_on(baked), {created["M_BAKED"]: None})
        self.assertNotEqual(created["M_BAKED"], "M_BAKED")
        self.assertTrue(any("still worn" in w for w in self.warnings), self.warnings)

    def test_a_multi_material_target_gets_each_set_on_its_own_faces(self):
        cube = cmds.ls(cmds.polyCube(name="multi_target")[0], long=True)[0]
        _, sg_a = self._material("MA")
        _, sg_b = self._material("MB")
        cmds.sets(f"{cube}.f[0:2]", edit=True, forceElement=sg_a)
        cmds.sets(f"{cube}.f[3:5]", edit=True, forceElement=sg_b)
        created = self._landed(
            [
                self._png("MA_Base_Color.png", (200, 40, 40)),
                self._png("MB_Base_Color.png", (40, 200, 40)),
            ],
            {"MA": [cube], "MB": [cube]},
        )
        self.assertEqual(created, {"MA": "MA_BAKED", "MB": "MB_BAKED"})
        self.assertEqual(
            self._shaders_on(cube), {"MA_BAKED": [0, 1, 2], "MB_BAKED": [3, 4, 5]}
        )


class TestWhatABakeSends(MayaTkTestCase):
    """A whole bake send, as a person sees it: the files staged and what they
    hold, the lines the panel shows and the maps wired back. Toolbag alone is
    stood in for. Read through ``send`` only, so the pins hold wherever the
    bake's steps are kept."""

    def setUp(self):
        import logging
        import shutil

        super().setUp()
        cmds.file(new=True, force=True)
        previous = cmds.workspace(query=True, rootDirectory=True)
        self.root = tempfile.mkdtemp(prefix="marmoset_pin_")
        cmds.workspace(self.root, openWorkspace=True)

        def restore():
            if previous and os.path.isdir(previous):
                cmds.workspace(previous, openWorkspace=True)
            shutil.rmtree(self.root, ignore_errors=True)

        self.addCleanup(restore)
        self.out = os.path.join(self.root, "out")
        self.staged = {}
        self.script = ""
        self.lines = []
        self.bridge = MarmosetBridge(toolbag_path="fake_toolbag.exe")
        test = self

        class Said(logging.Handler):
            def emit(self, record):
                test.lines.append(f"{record.levelname}: {record.getMessage()}")

        handler, level = Said(level=logging.INFO), self.bridge.logger.level
        self.bridge.logger.addHandler(handler)
        self.bridge.logger.setLevel("INFO")
        self.addCleanup(self.bridge.logger.setLevel, level)
        self.addCleanup(self.bridge.logger.removeHandler, handler)

    # -- the scene
    def _png(self, name, size=4):
        from PIL import Image

        path = os.path.join(self.root, name).replace("\\", "/")
        Image.new("RGB", (size, size), (255, 128, 0)).save(path)
        return path

    def _cube(self, name, material, scale=1.0, parent=None):
        cube = cmds.polyCube(name=name)[0]
        cmds.scale(scale, scale, scale, cube)
        if parent:
            if not cmds.objExists(parent):
                cmds.group(empty=True, name=parent)
            cube = cmds.parent(cube, parent)[0]
        if not cmds.objExists(material):
            cmds.shadingNode("standardSurface", asShader=True, name=material)
            cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{material}SG")
            cmds.connectAttr(f"{material}.outColor", f"{material}SG.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=f"{material}SG")
        return cmds.ls(cube, long=True)[0]

    def _packed(self, material):
        """*material* reading its roughness out of a packed ORM."""
        node = cmds.shadingNode("file", asTexture=True, name=f"{material}_file")
        cmds.setAttr(f"{node}.fileTextureName", self._png("PinSrc_ORM.png"), type="string")
        cmds.connectAttr(f"{node}.outColorG", f"{material}.specularRoughness", force=True)

    # -- the send
    def _send(self, objects, *maps, **kwargs):
        def toolbag(exe, args=None, **_):
            import re

            self.script = Path(args[-1]).read_text(encoding="utf-8")
            manifest = Path(self._stated("MANIFEST_FILE")).read_text(encoding="utf-8")
            for slots in json.loads(manifest)["materials"].values():
                for path in slots.values():
                    self.assertTrue(os.path.isfile(path), path)
                    folder = os.path.dirname(path.replace("\\", "/"))
                    if folder != self.root.replace("\\", "/"):
                        self.staged[re.sub(r".*/", "", folder)] = sorted(os.listdir(folder))
            for name in maps:
                os.replace(self._png(name), os.path.join(self._stated("OUTPUT_DIR"), name))
            return unittest.mock.MagicMock(returncode=0, stdout="", stderr="")

        with unittest.mock.patch(
            "mayatk.mat_utils.marmoset_bridge._marmoset_engine.AppLauncher.run", side_effect=toolbag
        ):
            return self.bridge.send(
                objects=objects, output_dir=self.out, output_name="scene", mode=ROUND_TRIP, **kwargs
            )

    def _stated(self, name):
        """What the script Toolbag was handed states *name* as."""
        line = next(ln for ln in self.script.splitlines() if ln.startswith(f"{name} = "))
        return ast.literal_eval(line.split(" = ", 1)[1])

    def _json(self, name):
        with open(os.path.join(self.out, name), encoding="utf-8") as fh:
            return json.load(fh)

    def _said(self):
        """The lines of the log as a person reads them: no markup, and the run's
        folders by what they are."""
        import re

        lines = [re.sub(r"<[^>]+>", "", line).replace("\\", "/") for line in self.lines]
        lines = [line.replace(self.root.replace("\\", "/"), "PROJECT") for line in lines]
        return [re.sub(r"\S+/maya_marmoset_bridge_\w+", "SCRATCH", line) for line in lines]

    def _bake_with_a_source_set(self, template="bake"):
        """A bake of a target worn by an earlier bake, from a source set whose
        roughness is packed, with *template*; the result."""
        from mayatk.mat_utils.bake_sets import BakeSourceSet

        self._cube("pin_src_mesh", "PIN_SRC", scale=2.0, parent="pin_src")
        self._packed("PIN_SRC")
        target = self._cube("pin_tgt", "PIN_BAKED")
        BakeSourceSet.define(["pin_src"])
        self.addCleanup(BakeSourceSet.clear)
        cmds.select(target)
        return self._send([target], "bake_PIN_BAKED_Base_Color.png", template=template)

    def _assert_the_bake_went_whole(self, result, template="bake"):
        """What :meth:`_bake_with_a_source_set` sends and brings back."""
        self.assertIsNotNone(result, self.lines)
        self.assertEqual(
            sorted(os.listdir(self.out)),
            sorted(["scene.fbx", "scene.materials.json", "scene_source.fbx", f"scene_{template}_round_trip.py"]),
        )
        materials = self._json("scene.materials.json")["materials"]
        self.assertEqual(list(materials), ["PIN_SRC"])
        self.assertTrue(materials["PIN_SRC"]["roughness"].endswith("/scene_staging/PinSrc_Roughness.png"), materials)
        self.assertEqual(
            self.staged, {"scene_staging": ["PinSrc_AO.png", "PinSrc_Metallic.png", "PinSrc_Roughness.png"]}
        )
        self.assertTrue(self._stated("SOURCE_MODEL_FILE").endswith("/out/scene_source.fbx"))
        self.assertEqual(self._stated("PAIRS_FILE"), "")
        self.assertEqual(list(self._stated("CAGE_STANDOFFS")), ["pin_src_mesh"])
        self.assertAlmostEqual(self._stated("CAGE_STANDOFFS")["pin_src_mesh"], 0.75**0.5)
        self.assertAlmostEqual(self._stated("CAGE_HOST_DIAGONAL"), 3**0.5)
        self.assertEqual(result["materials"], {"PIN_BAKED": "PIN_BAKED"})
        self.assertEqual(
            [os.path.relpath(path, self.root).replace("\\", "/") for path in result["outputs"]],
            ["sourceimages/baked/PIN_Base_Color.png"],
        )
        self.assertEqual(
            self._said(),
            [
                "INFO: Exporting FBX ...",
                "INFO: FBX written: PROJECT/out/scene.fbx",
                "INFO: Exporting bake source (1 object(s)) ...",
                "INFO: Bake source written: PROJECT/out/scene_source.fbx",
                "INFO: Building material manifest ...",
                "INFO: Unpacked packed maps: 1 material slot(s) now point at single-channel components.",
                "INFO: Manifest written: PROJECT/out/scene.materials.json",
                "INFO: Cage measured over 1 source mesh(es): the furthest stands 0.866 off the bake target (pin_src_mesh).",
                "INFO: Auto Maps: baking AO, Normal_OpenGL, Roughness, from the source materials' wired textures; "
                "the per-map toggles are not read (pass AUTO_MAPS=False to choose the roster by hand).",
                f"INFO: Toolbag script written: PROJECT/out/scene_{template}_round_trip.py",
                "INFO: Running Toolbag hidden (timeout 1800s) ...",
                "INFO: \nRoundtrip generated 1 map file(s): PROJECT/sourceimages/baked\n\u258e PIN_Base_Color.png",
                "INFO: Restoring source texture template 'ORM' for 'PIN_BAKED' (baked components repack on wire).",
                "INFO: Building standard_surface 'PIN_BAKED' from 1 baked map(s) ...",
                "INFO: Replaced the previous bake's 'PIN_BAKED' (re-bakes overwrite rather than accumulate).",
                "INFO: Assigned 'PIN_BAKED' to 1 mesh(es) (was 'PIN_BAKED').",
                "INFO: Staged hand-off artifacts cleaned up: SCRATCH",
            ],
        )

    def test_a_bake_with_a_source_set(self):
        self._assert_the_bake_went_whole(self._bake_with_a_source_set())

    def test_a_bake_paired_by_name(self):
        self._cube("pin_part", "PIN_SRC", scale=2.0, parent="pin_source")
        self._cube("pin_low_target", "PIN_LOW", parent="pin_low")
        result = self._send(
            ["|pin_source", "|pin_low"], "bake_PIN_LOW_Base_Color.png", template="bake", params={"LOW_SUFFIX": "_target"}
        )
        self.assertIsNotNone(result, self.lines)
        self.assertEqual(
            sorted(os.listdir(self.out)),
            ["scene.bake_pairs.json", "scene.fbx", "scene.materials.json", "scene_bake_round_trip.py"],
        )
        self.assertEqual(self._json("scene.bake_pairs.json"), {"pin_part": "source", "pin_low_target": "target"})
        self.assertEqual(list(self._stated("CAGE_STANDOFFS")), ["pin_part"])
        self.assertAlmostEqual(self._stated("CAGE_HOST_DIAGONAL"), 3**0.5)
        self.assertEqual(result["materials"], {"PIN_LOW": "PIN_LOW_BAKED"})
        self.assertEqual(
            self._said()[2:6],
            [
                "INFO: Building material manifest ...",
                "INFO: Manifest written: PROJECT/out/scene.materials.json",
                "INFO: Bake-pairs sidecar (2 mesh(es) pre-classified) written: PROJECT/out/scene.bake_pairs.json",
                "INFO: Cage measured over 1 source mesh(es): the furthest stands 0.866 off the bake target (pin_part).",
            ],
        )

    def test_a_bake_of_nothing_but_the_source_is_refused(self):
        from mayatk.mat_utils.bake_sets import BakeSourceSet

        self._cube("pin_src_mesh", "PIN_SRC", parent="pin_src")
        BakeSourceSet.define(["pin_src"])
        self.addCleanup(BakeSourceSet.clear)
        self.assertIsNone(self._send(["|pin_src"], template="bake"))
        self.assertEqual(
            self._said(),
            [
                "ERROR: The export scope resolved to Bake Source set members only -- there is no bake target. "
                "Select the target geometry (the source set rides along automatically)."
            ],
        )
        self.assertFalse(os.path.exists(self.out) and os.listdir(self.out))

    def _own_script(self, name, header=""):
        """A person's own script called *name*: the bundled bake's text, its header's
        own ``Tool`` line replaced by *header*."""
        from mayatk.mat_utils.marmoset_bridge._marmoset_bridge import _TEMPLATE_DIR

        folder = os.path.join(self.root, "scripts")
        os.makedirs(folder)
        text = (Path(_TEMPLATE_DIR) / "bake.py").read_text(encoding="utf-8")
        text = "\n".join(line for line in text.splitlines() if not line.startswith("# Tool:"))
        (Path(folder) / f"{name}.py").write_text(f"{header}\n{text}\n", encoding="utf-8")
        dirs = (Path(folder), Path(_TEMPLATE_DIR))
        patched = unittest.mock.patch.object(MarmosetEngine, "template_dirs", staticmethod(lambda: dirs))
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_persons_own_copy_of_the_bake_from_before_it_named_its_tool(self):
        self._own_script("bake")
        self._assert_the_bake_went_whole(self._bake_with_a_source_set())

    def test_a_persons_own_script_names_the_same_tool(self):
        self._own_script("my_bake", "# Tool: bake")
        self._assert_the_bake_went_whole(self._bake_with_a_source_set("my_bake"), "my_bake")

    def test_a_script_that_names_no_tool_sends_the_model_and_its_materials(self):
        from mayatk.mat_utils.bake_sets import BakeSourceSet

        source = self._cube("pin_src_mesh", "PIN_SRC")
        self._packed("PIN_SRC")
        BakeSourceSet.define([source])
        self.addCleanup(BakeSourceSet.clear)
        self._own_script("plain")
        self.assertIsNotNone(self._send([source], template="plain"), self.lines)
        self.assertEqual(
            sorted(os.listdir(self.out)), ["scene.fbx", "scene.materials.json", "scene_plain_round_trip.py"]
        )
        sent = self._json("scene.materials.json")["materials"]["PIN_SRC"]["roughness"]
        self.assertEqual(os.path.basename(sent), "PinSrc_ORM.png")
        self.assertEqual(self.staged, {})
        self.assertEqual(self._stated("CAGE_STANDOFFS"), {})


if __name__ == "__main__":
    unittest.main()
