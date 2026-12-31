# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils.blender_bridge._scene_import.

Maya-side coverage for the pull-direction engine (``mtk.import_blender_scene`` --
the mirror of blendertk's ``btk.import_maya_scene``): template hygiene, script
rendering, discovery, input validation, FBX-name matching, and the convert ->
import -> rebuild -> cleanup orchestration with the Blender run, the FBX import,
and the GameShader build stubbed (a real conversion needs a Blender install; the
gated ``scene_import_live_e2e.py`` covers it end to end).

The manifest APPLY logic runs against REAL Maya nodes: shading-group member
transfer (the Maya analogue of blendertk's slot-level swap) must preserve
per-face assignments on multi-material meshes, and orphan purge must remove the
replaced material without touching anything still assigned.

Run inside a live Maya session via ``run_tests.py`` (``run_tests.py scene_import``).
"""

import ast
import contextlib
import io
import re
import glob
import json
import logging
import math
import os
import runpy
import shutil
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import maya.cmds as cmds

import pythontk as ptk
from mayatk.env_utils.blender_bridge import _blender_bridge as bb
from mayatk.env_utils.blender_bridge import _scene_import as si
from mayatk.env_utils.blender_bridge._carrier_landing import _CarrierLanding
from mayatk.env_utils.blender_bridge._material_landing import _MaterialLanding
from mayatk.anim_utils.key_stash._key_stash import KeyStash
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.env_utils.blender_bridge._scene_import import (
    BlenderSceneImport,
    _IMPORT_TEMPLATE,
)

from base_test import MayaTkTestCase
from mayatk.env_utils.fbx_utils import FbxUtils as _FbxReader
from mayatk.env_utils.scene_import import SceneImport
from pythontk.file_utils.ma_file.ma_records import MaRecords


def _clean_residue(imported, new_nodes):
    """The FBX reader's cleanup of *new_nodes*; *imported* as they are named after it."""
    import maya.cmds as cmds

    ids = cmds.ls(imported, uuid=True) or []
    _FbxReader._clean_import_residue(new_nodes, logging.getLogger(__name__))
    return (cmds.ls(ids) or []) if ids else imported


def _template_text(path):
    """A template's text as it stands, its per-run values still to be filled in."""
    return Path(path).read_text(encoding="utf-8")


class _ConversionScript:
    """A rendered conversion script, run here in place of a background Blender: the
    toolkit's writer is a stand-in, the exit is recorded."""

    class Left(Exception):
        """The script left; its argument is the exit code."""

    def __init__(self, folder):
        self.source = os.path.join(folder, "scene.blend")
        self.out = os.path.join(folder, "out.ma")
        self.asked, self.said = [], ""
        self.saved_by = (5, 0, 0)  # the release that saved the scene; 5.0.1 reads it

    def _leave(self, code):
        raise self.Left(code)

    def run(self, convert=None, **options):
        """The exit code of the script rendered with *options*; *convert* stands for
        ``MayaBridge.convert_scene``, None where blendertk is not to be found."""
        import contextlib
        import io
        import logging as log
        import sys
        import types

        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = engine.render_script(self.source, self.out, **options)
        name = "blendertk.env_utils.maya_bridge._maya_bridge"
        bridge = types.ModuleType(name)
        if convert:
            bridge.MayaBridge = type(
                "MayaBridge",
                (),
                {"convert_scene": lambda _self, *a, **k: self.asked.append((a, k)) or convert(*a, **k)},
            )

        blender = types.ModuleType("bpy")
        blender.ops = SimpleNamespace(wm=SimpleNamespace(open_mainfile=lambda **_: None))
        blender.app, blender.data = SimpleNamespace(version=(5, 0, 1)), SimpleNamespace(version=self.saved_by)
        root, out = log.getLogger(), io.StringIO()
        handlers, level = root.handlers[:], root.level
        modules = {"bpy": blender, name: bridge}
        for package in ("blendertk", "blendertk.env_utils", "blendertk.env_utils.maya_bridge"):
            modules[package] = types.ModuleType(package)
        try:
            with mock.patch.dict(sys.modules, modules), mock.patch.object(
                ptk.ProcessExit, "hard_exit", side_effect=self._leave
            ), mock.patch.object(sys, "path", sys.path[:]), contextlib.redirect_stdout(
                out
            ), contextlib.redirect_stderr(out):
                exec(compile(script, "_import_scene_rendered.py", "exec"), {"__name__": "__main__"})
        except self.Left as left:
            return left.args[0]
        finally:
            root.handlers[:], self.said = handlers, out.getvalue()
            root.setLevel(level)


class TestSceneImportTemplate(unittest.TestCase):
    """The conversion script a background Blender runs: it asks blendertk's one writer
    for the transfer file, and is judged by the file it leaves."""

    def setUp(self):
        folder = tempfile.mkdtemp(prefix="mtk_conversion_")
        self.addCleanup(shutil.rmtree, folder, True)
        self.script = _ConversionScript(folder)

    def _write(self, _src, out, **_):
        Path(out).write_bytes(b"//Maya ASCII")
        return out

    def test_template_exists_and_is_hidden(self):
        self.assertTrue(_IMPORT_TEMPLATE.is_file())
        # Underscore-prefixed: never a user-pickable send recipe in the panel.
        self.assertNotIn(
            "_import_scene", {p.stem for p in bb.BlenderBridge.list_templates()}
        )

    def test_the_toolkits_writer_makes_the_transfer_file(self):
        code = self.script.run(self._write, rig_mode="rig", texture_dir=r"C:\tmp\tex")
        self.assertEqual(code, 0)
        ((asked, options),) = self.script.asked
        self.assertEqual(asked, (self.script.source.replace("\\", "/"), self.script.out.replace("\\", "/")))
        self.assertEqual(
            options,
            {
                "params": {  # each choice of a transfer Blender's side acts on, as a whole scene crosses
                    "RIG_MODE": "rig",
                    "INCLUDE_ANIMATION": True,
                    "INCLUDE_MATERIALS": True,
                    "INCLUDE_LIGHTS": True,
                    "INCLUDE_SCENE_DATA": True,
                    "APPLY_UNIT_SCALE": True,
                    "TRIANGULATE": False,
                    "UP_AXIS": "y",
                },
                "media_dir": "C:/tmp/tex",
            },
        )
        self.assertIn("::progress:: 2/2", self.script.said)  # the parent's footer follows these

    def test_a_scene_of_a_newer_blender_is_read_and_said(self):
        """Blender's module is the newest one Maya's Python runs, not the newest there is."""
        for saved_by, warned in (((4, 5, 9), 0), ((5, 0, 9), 0), ((5, 1, 0), 1)):
            self.script.saved_by = saved_by
            self.assertEqual(self.script.run(self._write), 0)
            said = ptk.ScriptRunResult("x", 0, self.script.said, 0.0, "s.py").warnings
            self.assertEqual(len(said), warned, saved_by)
        self.assertIn("5.1", said[0])

    def test_a_failed_conversion_says_why(self):
        """The writer leaves no file when it fails (pythontk's ``test_bridge``); the
        script says the failure in its output and its exit code."""

        def refused(*_, **__):
            return None

        def broke(*_, **__):
            raise RuntimeError("disk full")

        for convert, said in ((refused, "nothing was written"), (broke, "disk full")):
            with self.subTest(said=said):
                self.assertEqual(self.script.run(convert), 1)
                self.assertFalse(os.path.isfile(self.script.out))
                self.assertIn(said, self.script.said)

    def test_a_blender_without_the_toolkit_says_how_to_get_it(self):
        self.assertEqual(self.script.run(None), 1)
        self.assertFalse(os.path.isfile(self.script.out))
        self.assertIn("toolkit.fetch()", self.script.said)

    def test_bake_template_adopts_the_clock(self):
        txt = _template_text(si._BAKE_TEMPLATE)
        # The clock is adopted by the ONE payload consumer (a bake is a fresh scene).
        self.assertIn("scene_settings=True", txt)
        self.assertIn("import_payload(", txt)


class TestSceneImportRendering(unittest.TestCase):
    """render_script substitution -- pure."""

    def test_render(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = eng.render_script(
            r"C:\scenes\test scene.blend",
            r"C:\tmp\out.ma",
            include_animation=True,
        )
        self.assertIsNone(re.search(r"__[A-Z_]+__", script.replace("__TOOLKITS__", "x")), "a token left")
        self.assertIn('r"C:/scenes/test scene.blend"', script)
        self.assertIn("C:/tmp/out.ma", script)
        self.assertIn('MEDIA_DIR = r""', script)  # given none, beside the transfer file
        compile(script, "_import_scene_rendered.py", "exec")  # valid Python

    def test_the_child_is_handed_the_toolkit_packages_by_name(self):
        """Never the folders that hold them: those offer the child all they hold, a
        site-packages of another Python's builds included."""
        script = BlenderSceneImport().render_script("C:/s.blend", "C:/o.fbx")
        roots = ptk.HandoffBridge.package_roots("pythontk", "blendertk")
        self.assertIn(ptk.ScriptTemplate.import_text(roots), script)

    def test_a_rig_mode_of_no_meaning_is_refused(self):
        engine = BlenderSceneImport()
        with self.assertRaises(ValueError):
            engine.render_script("C:/s.blend", "C:/o.fbx", rig_mode="sideways")
        with self.assertRaises(ValueError):
            engine.import_scene("C:/s.blend", rig_mode="sideways")
        with self.assertRaisesRegex(TypeError, "'include_light'.*lights"):  # misspelled, never passed over
            engine.import_scene("C:/s.blend", include_light=False)

    def test_launch_args_are_headless_factory(self):
        # The conversion Blender must be headless AND factory-startup (skips
        # the user's addons/config -- including any tentacle autostart).
        self.assertEqual(
            BlenderSceneImport.APP_ARGS, ("--background", "--factory-startup", "--python")
        )

    def test_the_bake_hands_mayapy_its_script_off_the_command_line(self):
        """mayapy decodes its command line in the ANSI code page, and the bake
        script lives under %TEMP%, which holds the user's name: the bake takes the
        runner's interpreter default, which carries the path in the child env
        (``AppLauncher.python_args_via_env``). A ``[script]`` argv here reopens
        "can't open file" for a user whose name has an accented letter."""
        from unittest import mock

        seen = {}

        def fake_run(app_exe, script_text, **kwargs):
            seen.update(kwargs)
            return "ran"

        with mock.patch.object(
            ptk.ScriptRunner, "run_script_to_artifact", side_effect=fake_run
        ):
            BlenderSceneImport._run_bake_script(
                "mayapy", "pass", artifact="x.ma", timeout=None
            )
        self.assertIsNone(seen.get("launch_args"))

    def test_the_bake_paths_are_ones_maya_can_open(self):
        """Maya opens and saves through the ANSI code page: under a TEMP folder
        that page cannot hold (Cyrillic on cp1252) the bake's ``cmds.file`` said
        "File not found" / "An invalid path was specified". The intermediate and
        the ``.ma`` reach the template in their 8.3 form, names kept."""
        where = self._non_ansi_dir()
        src = os.path.join(where, "conv.fbx")
        with open(src, "w") as fh:
            fh.write("fbx")
        out = os.path.join(where, "baked.ma")
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = eng.render_bake_script(src, out)
        got_src = re.search(r'SRC_FILE = r"(.*)"', script).group(1)
        got_out = re.search(r'OUT_MA = r"(.*)"', script).group(1)
        for path in (got_src, got_out):  # one component: its 8.3 name is ASCII
            self.assertTrue(path.isascii(), ascii(path))
        self.assertTrue(os.path.samefile(got_src, src))
        self.assertTrue(os.path.samefile(os.path.dirname(got_out), where))
        self.assertEqual(os.path.basename(got_out), "baked.ma")

    def _non_ansi_dir(self):
        """A folder cp1252 cannot hold, or a skip where 8.3 names are unavailable."""
        if os.name != "nt":
            self.skipTest("the ANSI code page is Windows'")
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.join(here, "temp_tests", f"host {os.getpid()}")
        where = os.path.join(root, "Zo\u00eb \u2605")
        os.makedirs(where)
        self.addCleanup(shutil.rmtree, root, True)
        if not (ptk.AppLauncher._short_name(where) or "").isascii():
            self.skipTest("no 8.3 short names on this volume")
        return where

    def test_the_host_imports_the_payload_through_a_path_maya_can_open(self):
        """The HOST Maya reads the Blender conversion's payload from %TEMP% too:
        with TEMP under a Cyrillic name its ``cmds.file`` import said "File not
        found" (measured, fresh mayapy host). It is handed the 8.3 form."""
        from unittest import mock

        where = self._non_ansi_dir()
        payload = os.path.join(where, "conv.fbx")
        with open(payload, "w") as fh:
            fh.write("fbx")
        seen = []
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        with mock.patch.object(
            _FbxReader,
            "import_scene",
            side_effect=lambda p, **_k: seen.append(p) or [],
        ):
            eng.import_payload(payload)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].isascii(), ascii(seen[0]))
        self.assertTrue(os.path.samefile(seen[0], payload))

    def test_the_bake_returns_a_path_the_host_can_reference(self):
        """``bake_scene`` returns the ``.ma`` the host passes to
        ``cmds.file(reference=True)``; under a folder named outside the ANSI
        code page that reference loaded nothing (measured). It returns the 8.3
        form -- of the project bake, wherever the project is."""
        where = self._non_ansi_dir()
        src = os.path.join(where, "scene.fbx")
        with open(src, "w") as fh:
            fh.write("x")
        result = _StubBake().bake_scene(src, project=where)
        self.assertTrue(result.isascii(), ascii(result))
        self.assertTrue(
            os.path.samefile(result, BlenderSceneImport.bake_slot(src, project=where))
        )


class TestConversionCacheKey(unittest.TestCase):
    """What a cached conversion is known by: its source, what it was asked, and the
    code that makes it."""

    def test_the_conversions_cache_key_reads_the_code_it_runs(self):
        """The writer and every call it makes are outside the script, and a fix to
        any of them can keep the manifest's shape: it must miss a payload cached
        before it. The key reads the code itself, never a version a release may
        or may not bump."""
        before = si.BlenderSceneImport._cache_key(__file__, {})
        with mock.patch.object(BlenderSceneImport, "conversion_code", lambda app=True, at=None: "fixed"):
            self.assertNotEqual(si.BlenderSceneImport._cache_key(__file__, {}), before)
        with mock.patch.object(ptk, "__version__", "999.0.0"):
            self.assertEqual(si.BlenderSceneImport._cache_key(__file__, {}), before)

    def test_the_code_key_reads_each_package_a_conversion_runs(self):
        """pythontk and mayatk, and blendertk only where Blender converts; every
        template a conversion or a bake renders lies inside what it reads."""
        read = []
        with mock.patch.object(
            ptk.CachedArtifact, "code_key", lambda *folders, **_: read.append(folders) or "k"
        ):
            BlenderSceneImport.conversion_code()
            BlenderSceneImport.conversion_code(app=False)
        self.assertEqual(
            [[os.path.basename(f) for f in folders] for folders in read],
            [["pythontk", "mayatk", "blendertk"], ["pythontk", "mayatk"]],
        )
        for text in (si._IMPORT_TEMPLATE, si._BAKE_TEMPLATE):
            with self.subTest(text=text.name):
                self.assertTrue(
                    any(ptk.FileUtils.is_under(str(text), folder) for folder in read[0]),
                    text,
                )

    def test_the_manifests_version_changes_the_conversions_cache_key(self):
        """Raised whenever an entry's shape changes, it must miss a payload cached
        before it."""
        before = si.BlenderSceneImport._cache_key(__file__, {})
        with mock.patch.object(
            ptk.HandoffManifest, "VERSION", ptk.HandoffManifest.VERSION + 1
        ):
            self.assertNotEqual(
                si.BlenderSceneImport._cache_key(__file__, {}), before
            )

    def test_how_the_rig_travels_is_part_of_the_key(self):
        self.assertNotEqual(
            si.BlenderSceneImport._cache_key(__file__, {"rig_mode": "rig"}),
            si.BlenderSceneImport._cache_key(__file__, {"rig_mode": "bake"}),
        )


class TestOneTextLandsAPayload(unittest.TestCase):
    """A send and a save_as run in a Blender mayatk launches, and land the payload
    through the one text ``BlenderBridge.render_context`` gives both."""

    def _rendered(self, stem):
        bridge = bb.BlenderBridge()
        params = {**bb.DEFAULTS, "PAYLOAD_PATH": "C:/t/x.fbx"}
        context = {**bridge.render_context(params), "OUT_FILE": "C:/t/x.blend", "OUT_PART": "C:/t/x.part.blend"}
        context["PAYLOAD_PATH"] = "C:/t/x.fbx"
        return ptk.ScriptTemplate.render_template(bb.BlenderBridge.TEMPLATE_DIR / f"{stem}.py", context)

    def test_both_scripts_hold_it_and_nothing_else_imports(self):
        landing = _template_text(bb.BlenderBridge.TEMPLATE_DIR / "_landing.py").strip()
        for stem in ("import", "_save_scene"):
            with self.subTest(stem):
                text = self._rendered(stem)
                ast.parse(text)
                self.assertEqual(re.findall(r"__[A-Z0-9]+(?:_[A-Z0-9]+)*__", text), [])
                self.assertEqual(text.count(landing), 1)
                self.assertNotIn("fbx_import(", text.replace(landing, ""))

    def test_how_a_bone_lands_is_the_consumers_to_say(self):
        """The send turned off what the import does for every other route, so a
        sent rig's bones stood across their chain and an imported one's along
        it. Fixed: 2026-12-15"""
        for stem in ("import", "_save_scene"):
            tree = ast.parse(self._rendered(stem))
            stated = [key.value for node in ast.walk(tree) if isinstance(node, ast.Dict) for key in node.keys]
            self.assertIn("rig_mode", stated)
            self.assertEqual([key for key in stated if "bone" in key], [])


def _write_stub_bake(artifact, script_text):
    """What the bake template saves, as far as the parent reads it back: a
    ``.ma`` whose header carries the rendered ``BAKE_INFO`` as fileInfo."""
    found = re.search(r"^BAKE_INFO = (.*)$", script_text, re.M)
    info = ast.literal_eval(found.group(1)) if found else {}
    with open(artifact, "w", encoding="utf-8") as fh:
        fh.write("//Maya ASCII 2025 scene\n")
        for key, value in info.items():
            fh.write(f'fileInfo "{key}" "{value}";\n')
        fh.write('createNode transform -n "stub";\n')


class _StubBake(BlenderSceneImport):
    """Both headless runs stubbed: the conversion writes a payload, the bake a
    ``.ma`` carrying what the template would record (:func:`_write_stub_bake`).
    Counts each child it would have launched."""

    #: What Blender writes of the scene.
    written = b'//Maya ASCII 2025 scene\ncreateNode transform -n "stub";\n'

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.conversions, self.bakes, self.scripts = [], [], []

    def _run_script(
        self, app_exe, script_text, *, artifact, timeout, env=None, on_output=None
    ):
        self.conversions.append(artifact)
        for line in (
            "a line that is not a marker",
            "::progress:: 1/2 Opening the scene",
            "::progress:: 2/2 Writing the FBX",
        ):
            if on_output is not None and on_output(line) is False:
                raise ptk.OperationCancelled("stub child stopped")
        with open(artifact, "wb") as fh:
            fh.write(self.written)
        return ptk.ScriptRunResult(artifact, 0, "", 0.1, "s.py")

    def _run_bake_script(
        self, app_exe, script_text, *, artifact, timeout, env=None, on_output=None
    ):
        self.bakes.append(artifact)
        self.scripts.append(script_text)
        if on_output is not None:
            on_output("::progress:: 1/2 Importing the intermediate")
        _write_stub_bake(artifact, script_text)
        return ptk.ScriptRunResult(artifact, 0, "", 0.1, "s.py")

    def require_blender(self):
        return "stub_blender"

    def require_mayapy(self):
        return "stub_mayapy"


class TestSceneImportProgress(unittest.TestCase):
    """bake_scene streams its children's progress markers into ONE bar, and a stop
    request ends the run (pure: both headless runs stubbed)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mtk_progress_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.src = os.path.join(self.dir, "scene.blend")
        with open(self.src, "wb") as fh:
            fh.write(b"BLENDER")

    @staticmethod
    def _stub():
        return _StubBake()

    def test_each_child_reports_on_one_bar(self):
        for options, by_maya in (({}, False), ({"reduce_keys": "extremes"}, True)):
            reports = []
            self._stub().bake_scene(
                self.src,
                use_cache=False,
                project=self.dir,
                progress=lambda c, t, m: reports.append((c, t, m)),
                **options,
            )
            self.assertIn((50, 100, "Blender: Opening the scene"), reports)
            self.assertEqual("Maya: Importing the intermediate" in [text for _, _, text in reports], by_maya)
            values = [c for c, _, _ in reports if c is not None]
            self.assertEqual(values, sorted(values))
            self.assertEqual(values[-1], 100)

    def test_a_false_progress_stops_the_run(self):
        import pythontk as ptk

        with self.assertRaises(ptk.OperationCancelled):
            self._stub().bake_scene(
                self.src,
                use_cache=False,
                project=self.dir,
                progress=lambda c, t, m: False,
            )

    def test_no_default_timeout(self):
        # A production scene converts for minutes; a fixed budget killed one that was
        # still working. A caller with a UI stops a run through progress instead.
        import inspect

        for fn in (
            ptk.ForeignSceneImport.convert,
            BlenderSceneImport.bake,
            BlenderSceneImport.bake_scene,
            BlenderSceneImport.import_scene,
        ):
            with self.subTest(fn=fn.__name__):
                self.assertIsNone(inspect.signature(fn).parameters["timeout"].default)


class TestProjectBakeStore(unittest.TestCase):
    """A scene bake is a PROJECT file: a saved scene references it.

    Maintainer-decided 2026-10-13 (file-handling audit): bakes lived in
    ``%TEMP%`` (``CachedArtifact("blender_bake_mtk")``, age-swept), so a saved
    scene's reference pointed at a file the temp sweep reclaimed; every
    re-export of an FBX source minted a new slot and orphaned the old one; the
    key covered the engine's own files, so a package upgrade re-baked every
    reference; a ``.source.json`` sidecar sat beside each bake. Now: one slot per
    source in ``<project>/cache/bridge/``, replaced on re-bake, never age-swept,
    keyed on the source + the content of the code that bakes it
    (``conversion_code``: a touch keeps it, a change re-bakes; the format
    number a fix had to bump by hand was missed twice), recorded inside the bake.
    """

    def setUp(self):
        self.project = tempfile.mkdtemp(prefix="mtk_bake_store_")
        self.addCleanup(shutil.rmtree, self.project, True)
        os.makedirs(os.path.join(self.project, "scenes"))
        self.src = os.path.join(self.project, "scenes", "shots.fbx")
        with open(self.src, "wb") as fh:
            fh.write(b"fbx v1")

    def _home(self):
        return os.path.join(self.project, "cache", "bridge")

    def test_the_bake_lives_in_the_project_cache_never_temp(self):
        baked = _StubBake().bake_scene(self.src, project=self.project)

        self.assertTrue(
            ptk.FileUtils.is_under(baked, self._home()), f"{baked} not in cache/bridge"
        )
        # Not in the temp root's bake stores (the project itself is in the
        # sandboxed temp dir here, so "in temp" alone cannot tell).
        for store in (si.BlenderSceneImport.BAKE_STORE, "blender_bake_mtk_cache"):
            self.assertFalse(
                ptk.FileUtils.is_under(
                    baked, os.path.join(ptk.TempArtifacts.root(), store)
                ),
                baked,
            )
        self.assertRegex(
            os.path.basename(baked), r"^mtk_bake_cache_shots_[0-9a-f]{8}\.ma$"
        )

    def test_a_rebake_replaces_the_one_slot(self):
        """For an .fbx source the bake intermediate is the user's FBX itself:
        every re-export got a new slot, and the old one piled up."""
        stub = _StubBake()
        first = stub.bake_scene(self.src, project=self.project)
        with open(self.src, "ab") as fh:
            fh.write(b" v2")  # the re-export
        second = stub.bake_scene(self.src, project=self.project)

        self.assertEqual(len(stub.bakes), 2, "a changed source bakes again")
        self.assertTrue(ptk.FileUtils.is_same_file(first, second))
        self.assertEqual(
            [n for n in os.listdir(self._home()) if n.endswith(".ma")],
            [os.path.basename(second)],
        )

    def test_an_unchanged_source_reuses_its_bake_with_no_child(self):
        stub = _StubBake()
        first = stub.bake_scene(self.src, project=self.project)
        self.assertEqual(stub.bake_scene(self.src, project=self.project), first)
        self.assertEqual(len(stub.bakes), 1)

    def test_a_current_bake_of_a_blend_needs_no_conversion(self):
        """The key is the SOURCE's: a current bake answers without Blender --
        the key over the temp intermediate re-converted once the conversion
        cache aged out, and re-baked because the new intermediate's mtime moved."""
        blend = os.path.join(self.project, "scenes", "room.blend")
        with open(blend, "wb") as fh:
            fh.write(b"BLENDER")
        stub = _StubBake()
        first = stub.bake_scene(blend, project=self.project)

        self.assertEqual(stub.bake_scene(blend, project=self.project), first)
        self.assertEqual(len(stub.conversions), 1, "a current bake must not convert again")
        # Bug, fixed 2026-12-24: the panel asked for it by another key than it was made with.
        self.assertTrue(ptk.FileUtils.is_same_file(stub._current_bake(blend, self.project), first))

    def test_a_bake_is_kept_by_the_level_its_keys_are_reduced_at(self):
        """One slot per source: what a bake with every key left is told by."""
        stub = _StubBake()
        stub.bake_scene(self.src, project=self.project)
        self.assertIsNotNone(stub._current_bake(self.src, self.project))
        self.assertIsNone(stub._current_bake(self.src, self.project, reduce_keys="extremes"))
        with self.assertRaises(ValueError):
            stub.bake_scene(self.src, project=self.project, reduce_keys="no-such-level")
        for level, said in (("extremes", "'reduce_keys': 'extremes'"), (False, "'reduce_keys': None")):
            self.assertIn(said, stub.render_bake_script(self.src, "C:/t/x.ma", reduce_keys=level))

    def test_a_touched_engine_keeps_the_bake_and_changed_code_rebakes(self):
        """The key reads the code that bakes by content: a touch that leaves it
        as it was keeps the bake; a change to it re-bakes, with no number for
        a fix to bump."""
        from unittest import mock

        stub = _StubBake()
        stub.bake_scene(self.src, project=self.project)
        engine = si.__file__
        stat = os.stat(engine)
        try:
            os.utime(engine, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
            stub.bake_scene(self.src, project=self.project)
        finally:
            os.utime(engine, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(len(stub.bakes), 1, "an engine file's mtime re-baked")
        with mock.patch.object(BlenderSceneImport, "conversion_code", lambda app=True, at=None: "changed"):
            stub.bake_scene(self.src, project=self.project)
        self.assertEqual(len(stub.bakes), 2, "changed code must re-bake")

    def test_the_bake_records_its_source_and_key_inside_no_sidecar(self):
        stub = _StubBake()
        baked = stub.bake_scene(self.src, project=self.project)

        info = BlenderSceneImport.bake_info(baked)
        self.assertEqual(
            info.get(si.BAKE_INFO_SOURCE), "../../scenes/shots.fbx", "project-relative"
        )
        self.assertTrue(info.get(si.BAKE_INFO_KEY))
        self.assertTrue(
            ptk.FileUtils.is_same_file(BlenderSceneImport.bake_source(baked), self.src)
        )
        self.assertFalse(os.path.exists(baked + si.BlenderSceneImport.BAKE_SOURCE_SUFFIX))

    def test_a_legacy_sidecar_still_maps_an_old_bake_back(self):
        old = os.path.join(self.project, "blender_bake_mtk_cache_abc.ma")
        with open(old, "w") as fh:
            fh.write("//Maya ASCII\n")
        with open(old + si.BlenderSceneImport.BAKE_SOURCE_SUFFIX, "w") as fh:
            json.dump({"source": self.src}, fh)
        self.assertEqual(BlenderSceneImport.bake_source(old), self.src)

    def test_no_project_refuses_and_writes_nothing(self):
        from unittest import mock

        from mayatk.node_utils.data_nodes import DataNodes

        stub = _StubBake()
        with mock.patch.object(DataNodes, "scene_project_root", return_value=None):
            with self.assertRaises(RuntimeError):
                stub.bake_scene(self.src)
        self.assertEqual(stub.bakes, [], "no bake ran")

    def test_an_uncached_bake_leaves_no_scratch(self):
        """``use_cache=False`` bakes lived in a scoped scratch nothing released."""
        stub = _StubBake()
        baked = stub.bake_scene(self.src, project=self.project, use_cache=False)

        self.assertTrue(ptk.FileUtils.is_under(baked, self._home()), baked)
        self.assertFalse(os.path.exists(stub.bakes[0]), "the scratch bake was left")

    def test_purge_removes_only_the_bakes_no_scene_references(self):
        stub = _StubBake()
        used = stub.bake_scene(self.src, project=self.project)
        other = os.path.join(self.project, "scenes", "props.fbx")
        with open(other, "wb") as fh:
            fh.write(b"fbx")
        unused = stub.bake_scene(other, project=self.project)
        with open(unused + si.BlenderSceneImport.BAKE_SOURCE_SUFFIX, "w") as fh:
            fh.write("{}")  # named for the bake: goes with it
        rel = os.path.relpath(used, self.project).replace("\\", "/")
        with open(os.path.join(self.project, "scenes", "host.ma"), "w") as fh:
            fh.write("//Maya ASCII 2025 scene\n")
            fh.write(f'file -rdi 1 -ns "shots" -rfn "shotsRN" "{rel}";\n')
            fh.write('createNode transform -n "x";\n')

        dry = BlenderSceneImport().purge_unused_bakes(self.project, dry_run=True)
        self.assertTrue(os.path.isfile(unused), "a dry run removes nothing")
        removed = BlenderSceneImport().purge_unused_bakes(self.project)

        self.assertEqual(sorted(dry), sorted(removed))
        self.assertEqual(
            sorted(os.path.basename(p) for p in removed),
            sorted(
                [os.path.basename(unused), os.path.basename(unused) + ".source.json"]
            ),
        )
        self.assertTrue(os.path.isfile(used), "a referenced bake stays")

    def test_purge_stops_when_the_open_scenes_references_cannot_be_read(self):
        """The open scene's references count as live (a scene not saved since
        an import names its bake nowhere on disk); a failure reading them in a
        running Maya stops the purge, as Blender's does, never purging as if
        the scene read nothing."""
        from unittest import mock

        import maya.cmds as cmds

        stub = _StubBake()
        unread = stub.bake_scene(self.src, project=self.project)
        with mock.patch.object(cmds, "file", side_effect=RuntimeError("no query")):
            with self.assertRaises(RuntimeError):
                BlenderSceneImport().purge_unused_bakes(self.project)
        self.assertTrue(os.path.isfile(unread), "nothing was purged")

    def test_a_temp_bake_is_rehomed_into_the_project(self):
        """A scene saved before 2026-10-13 references a bake in temp; the panel
        moves it into the project slot with its source recorded inside."""
        store = ptk.TempArtifacts("mtk_bake_rehome_test", policy="scoped")
        self.addCleanup(store.cleanup)
        old = store.path(extension=".ma")
        with open(old, "w") as fh:
            fh.write('//Maya ASCII 2025 scene\ncreateNode transform -n "old";\n')
        with open(old + si.BlenderSceneImport.BAKE_SOURCE_SUFFIX, "w") as fh:
            json.dump({"source": self.src}, fh)

        moved = BlenderSceneImport().rehome_bake(old, project=self.project)

        self.assertTrue(
            ptk.FileUtils.is_same_file(
                moved, BlenderSceneImport.bake_slot(self.src, project=self.project)
            )
        )
        self.assertTrue(
            ptk.FileUtils.is_same_file(BlenderSceneImport.bake_source(moved), self.src)
        )
        with open(moved) as fh:
            self.assertIn('createNode transform -n "old"', fh.read())

    def _cp1252_bake(self):
        """A bake a Maya on a cp1252 locale wrote: its header names the codeset,
        and a non-ASCII name sits in it as one cp1252 byte."""
        path = os.path.join(self.project, "mtk_bake_cache_room_0123abcd.ma")
        text = (
            "//Maya ASCII 2025 scene\r\n"
            "//Codeset: 1252\r\n"
            f'fileInfo "{si.BAKE_INFO_SOURCE}" "../../scenes/caf\u00e9.blend";\r\n'
            'createNode transform -n "caf\u00e9_root";\r\n'
        )
        with open(path, "wb") as fh:
            fh.write(text.encode("cp1252"))
        return path

    def test_a_cp1252_bake_is_stamped_byte_for_byte(self):
        """Pre-release review 2026-10-13: the stamp read the file with
        surrogateescape and wrote it as strict UTF-8, so a cp1252 ``.ma``
        holding a non-ASCII byte raised UnicodeEncodeError (a ValueError the
        panel's refresh did not catch) -- and a write would have turned its
        CRLF lines into LF ones."""
        path = self._cp1252_bake()
        with open(path, "rb") as fh:
            before = fh.read()

        BlenderSceneImport.stamp_bake_info(path, {si.BAKE_INFO_KEY: "k1"})

        with open(path, "rb") as fh:
            after = fh.read()
        stamped = f'fileInfo "{si.BAKE_INFO_KEY}" "k1";\r\n'.encode("ascii")
        self.assertIn(stamped, after)
        self.assertEqual(after.replace(stamped, b""), before, "only the record added")

    def test_bake_info_reads_values_in_the_files_codeset(self):
        self.assertEqual(
            BlenderSceneImport.bake_info(self._cp1252_bake())[si.BAKE_INFO_SOURCE],
            "../../scenes/caf\u00e9.blend",
        )

    def test_a_rehomed_bake_names_no_texture_in_temp(self):
        """Pre-release review 2026-10-13: a temp bake was re-homed byte for
        byte, so its file nodes still named textures in temp -- which the age
        sweep deletes, leaving the project bake's materials blank."""
        store = ptk.TempArtifacts("mtk_bake_rehome_media_test", policy="scoped")
        self.addCleanup(store.cleanup)
        old = store.path(extension=".ma")
        texture = store.path(extension=".png")
        with open(texture, "wb") as fh:
            fh.write(b"png")
        spelled = texture.replace("\\", "/")
        with open(old, "w", newline="\n") as fh:
            fh.write("//Maya ASCII 2025 scene\n")
            fh.write('createNode file -n "file1";\n')
            fh.write(f'\tsetAttr ".ftn" -type "string" "{spelled}";\n')
        with open(old + si.BlenderSceneImport.BAKE_SOURCE_SUFFIX, "w") as fh:
            json.dump({"source": self.src}, fh)

        moved = BlenderSceneImport().rehome_bake(old, project=self.project)

        home = os.path.join(
            BlenderSceneImport._media_home(self.src, self.project),
            os.path.basename(texture),
        )
        with open(moved) as fh:
            text = fh.read()
        self.assertNotIn(spelled, text)
        self.assertIn(
            f'setAttr ".ftn" -type "string" "{home.replace(os.sep, "/")}";', text
        )
        self.assertTrue(os.path.isfile(home), "the texture was copied into the project")

    def test_the_bake_child_opens_the_host_project_before_it_imports(self):
        """Pre-release review 2026-10-13: the child never opened the host's
        project, so everything it resolved from "the scene's project" (an
        FBX's embedded media) went to the user's default Maya project."""
        txt = _template_text(si._BAKE_TEMPLATE)
        self.assertLess(
            txt.index("cmds.workspace(PROJECT, openWorkspace=True)"),
            txt.index("BlenderSceneImport().import_payload("),
        )
        spelled = ptk.ScriptTemplate.child_path(self.project)
        script = BlenderSceneImport().render_bake_script(
            self.src, os.path.join(self.project, "o.ma"), project=self.project
        )
        self.assertIn(f'PROJECT = r"{spelled}"', script)
        stub = _StubBake()
        stub.bake_scene(self.src, project=self.project)
        self.assertIn(f'PROJECT = r"{spelled}"', stub.scripts[0])

    def test_the_bake_template_records_the_info_before_the_save(self):
        txt = _template_text(si._BAKE_TEMPLATE)
        record = txt.index("cmds.fileInfo(key, value)")
        self.assertLess(record, txt.index("cmds.file(save=True"))
        self.assertIn("media_home=MEDIA_HOME or None", txt)
        script = BlenderSceneImport().render_bake_script(
            self.src, os.path.join(self.project, "o.ma"), info={"k": "v"}
        )
        self.assertIn("BAKE_INFO = {'k': 'v'}", script)


class TestTheFileBlenderWritesIsMayasOwn(unittest.TestCase):
    """A ``.blend`` as a ``.ma``, to keep or to reference, is the file Blender writes: Maya
    runs for what it alone makes, and never only to save it again (2026-12-24)."""

    def setUp(self):
        self.project = tempfile.mkdtemp(prefix="mtk_written_")
        self.addCleanup(shutil.rmtree, self.project, True)
        Path(self.project, "workspace.mel").write_text("", encoding="utf-8")
        os.makedirs(os.path.join(self.project, "scenes"))
        self.src = os.path.join(self.project, "scenes", "my room.blend")
        Path(self.src).write_bytes(b"BLENDER")
        self.stub, self.media = _StubBake(), []
        real = self.stub.render_script
        self.stub.render_script = lambda *a, texture_dir="", **k: self.media.append(texture_dir) or real(*a, texture_dir=texture_dir, **k)

    STINGRAY = (
        b'//Maya ASCII 2025 scene\ncreateNode standardSurface -n "crate";\n'
        b'\taddAttr -ci true -k true -sn "sourceShader" -ln "sourceShader" -dt "string";\n'
        b'\tsetAttr -k on ".sourceShader" -type "string" "%s";\n'
    )

    def test_the_reference_is_that_file_with_its_record(self):
        baked = self.stub.bake_scene(self.src, project=self.project)
        self.assertEqual((len(self.stub.conversions), self.stub.bakes), (1, []))
        self.assertIn(b'createNode transform -n "stub"', Path(baked).read_bytes())
        self.assertTrue(ptk.FileUtils.is_same_file(BlenderSceneImport.bake_source(baked), self.src))
        # Written where it stands, since it names what it reads by its place in the project.
        self.assertEqual(os.path.dirname(self.stub.conversions[0]), os.path.dirname(baked))
        self.assertEqual(self.media, [os.path.join(self.project, "sourceimages", "my_room")])

    def test_a_file_kept_needs_no_maya_on_the_machine(self):
        out = os.path.join(self.project, "scenes", "copy.ma")
        with mock.patch.object(self.stub, "require_mayapy", side_effect=FileNotFoundError("no Maya")):
            self.stub.convert_file(self.src, out)
            with self.assertLogs(self.stub.logger, "WARNING") as logged:
                self.stub.convert_file(self.src, out, shader_type="stingray")
        self.assertIn("No Maya on this machine to make another shader of its materials", logged.output[-1])
        self.assertTrue(os.path.isfile(out))
        self.assertEqual((self.stub.bakes, self.media[0]), ([], os.path.join(self.project, "sourceimages", "copy")))

    def test_a_shader_only_a_running_maya_makes_is_made_in_a_reference_as_in_an_import(self):
        """A StingrayPBS's graph is its plug-in's to fill (32 KB of it, Autodesk's): a file that
        states the node without it opens as a shader with no inputs."""
        self.stub.written = self.STINGRAY % b"StingrayPBS"
        self.stub.bake_scene(self.src, project=self.project)
        self.assertEqual(len(self.stub.bakes), 1)
        self.stub.convert_file(self.src)  # as a Save As from Blender leaves it, Maya here or not
        self.assertEqual(len(self.stub.bakes), 1)
        self.stub.written = self.STINGRAY % b"aiStandardSurface"  # an import leaves this one too
        self.stub.bake_scene(self.src, project=self.project, use_cache=False)
        self.assertEqual(len(self.stub.bakes), 1)

    def test_an_import_states_no_default_of_its_own(self):
        import inspect

        stated = ptk.TransferOptions.read()
        for door in (BlenderSceneImport.import_scene, BlenderSceneImport.import_payload):
            for name, parameter in inspect.signature(door).parameters.items():
                if name in stated:
                    self.assertEqual(parameter.default, stated[name], f"{door.__name__}: {name}")


class _TempTextureCase(MayaTkTestCase):
    """An image in the temp root, and a crate wearing it written to an FBX."""

    def setUp(self):
        super().setUp()
        self.store = ptk.TempArtifacts("mtk_media_rehome_test", policy="scoped")
        self.addCleanup(self.store.cleanup)
        self.project = tempfile.mkdtemp(prefix="mtk_media_home_")
        self.addCleanup(shutil.rmtree, self.project, True)
        self.png = os.path.join(self.store.dir_path(), "crate_BaseColor.png")
        with open(self.png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")

    def _crate_fbx(self) -> str:
        """Write a cube whose lambert reads the temp image to an FBX in the temp
        store, then start a new scene; return the FBX's path."""
        cube = cmds.polyCube(name="crate")[0]
        shader = cmds.shadingNode("lambert", asShader=True)
        tex = cmds.shadingNode("file", asTexture=True)
        cmds.setAttr(f"{tex}.fileTextureName", self.png, type="string")
        cmds.connectAttr(f"{tex}.outColor", f"{shader}.color")
        cmds.select(cube)
        cmds.hyperShade(assign=shader)
        from mayatk.env_utils.fbx_utils import FbxUtils

        FbxUtils.load_plugin()
        fbx = os.path.join(self.store.dir_path(), "crate.fbx")
        cmds.select(cube)
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        cmds.file(new=True, force=True)
        return fbx

    def assertTexturesUnder(self, home: str) -> None:
        paths = [
            cmds.getAttr(f"{n}.fileTextureName") for n in cmds.ls(type="file") or []
        ]
        self.assertTrue(paths, "the import brought no texture")
        for path in paths:
            self.assertTrue(ptk.FileUtils.is_under(path, home), path)


class TestImportMovesTexturesOutOfTemp(_TempTextureCase):
    """A glTF's unpacked images and an FBX's extracted media sit in the temp
    root, so the imported file nodes -- and a bake saved from them -- named
    files the temp sweep reclaims (TEMP-REF, file-handling audit 2026-10-13)."""

    def test_a_temp_texture_is_copied_home_and_repointed(self):
        node = cmds.shadingNode("file", asTexture=True)
        cmds.setAttr(f"{node}.fileTextureName", self.png, type="string")
        home = os.path.join(self.project, "sourceimages", "crate")

        moved = SceneImport.rehome_temp_media([node], home)

        self.assertEqual(moved, 1)
        path = cmds.getAttr(f"{node}.fileTextureName")
        self.assertTrue(ptk.FileUtils.is_under(path, home), path)
        self.assertTrue(os.path.isfile(path))

    def test_the_import_moves_what_it_brought_in(self):
        fbx = self._crate_fbx()
        home = os.path.join(self.project, "sourceimages", "crate")

        SceneImport().import_scene(fbx, media_home=home)

        self.assertTexturesUnder(home)

    def test_the_transfers_class_reads_a_plain_file_as_any_caller_does(self):
        """A file Maya reads itself is the neutral importer's, whole: the transfer's
        class hands it down with what it was asked and adds no step of its own."""
        fbx = self._crate_fbx()
        home = os.path.join(self.project, "sourceimages", "crate")
        cmds.namespace(add="work")
        cmds.namespace(set=":work")
        self.addCleanup(cmds.namespace, set=":")
        bridge = BlenderSceneImport()

        with mock.patch.object(SceneImport, "import_scene", return_value=["crate"]) as plain, mock.patch.object(
            _CarrierLanding, "settle"
        ) as settle, mock.patch.object(bridge, "_said") as document:
            landed = bridge.import_payload(fbx, media_home=home, reduce_keys="flat", scene_settings=False)

        self.assertEqual(landed, ["crate"])
        plain.assert_called_once_with(
            fbx, scene_settings=False, reduce_keys="flat", progress=None, fbx_options=None, media_home=home
        )
        settle.assert_not_called()
        document.assert_not_called()
        self.assertEqual(cmds.namespaceInfo(currentNamespace=True), "work", "the namespace was the transfer's to set")

    def test_a_carrier_the_file_brought_is_settled_by_the_plain_import(self):
        """What every import needs is the neutral importer's own: the records carriers
        are settled there, not by the class that handed the file down."""
        from mayatk.node_utils.data_nodes import DataNodes

        fbx = self._crate_fbx()
        with mock.patch.object(DataNodes, "migrate", return_value=[]) as settle:
            SceneImport().import_scene(fbx)

        settle.assert_called_once_with()


class _PayloadAt(BlenderSceneImport):
    """The conversion stubbed: every source converts to the payload *payload*."""

    def __init__(self, payload: str, **kwargs):
        super().__init__(**kwargs)
        self.payload = payload

    def _cached_conversion(self, src, **_):
        return SimpleNamespace(path=self.payload, scratch=None, hit=True)


class TestImportLandsWhole(_TempTextureCase):
    """Maya's import clears the undo queue and cannot be undone, so the landing
    is one file operation, as Maya's own import is: nothing it does is recorded for undo,
    and once the payload lands, neither a stop nor a failing step leaves half
    of it in the scene."""

    def setUp(self):
        super().setUp()
        self.fbx = self._crate_fbx()
        self.src = os.path.join(self.project, "crate.blend")  # the stub never reads it
        self.home = BlenderSceneImport._media_home(self.src, self.project)
        prior = cmds.undoInfo(q=True, state=True)
        cmds.undoInfo(state=True, infinity=True)
        self.addCleanup(cmds.undoInfo, state=prior)

    def _pull(self, progress=None):
        """``import_scene`` of the crate, its media sent to the test project."""
        from mayatk.node_utils.data_nodes import DataNodes

        with mock.patch.object(
            DataNodes, "scene_project_root", return_value=self.project
        ):
            return _PayloadAt(self.fbx).import_scene(self.src, progress=progress)

    def test_ctrl_z_finds_nothing_to_unpick(self):
        """Each edit the replay recorded after the import was a Ctrl+Z that
        unpicked it: here, the texture pointed back into temp."""
        self._pull()

        with self.assertRaises(RuntimeError):  # There are no more commands to undo.
            cmds.undo()
        self.assertTexturesUnder(self.home)
        self.assertTrue(cmds.undoInfo(q=True, state=True), "recording is back on")

    def test_a_stop_once_the_payload_lands_finishes_the_landing(self):
        """A stop honored after the FBX landed left it in the scene, its texture
        in temp and no later step run: half an import, with no undo."""

        def progress(current, total, message):
            landing = (message or "").startswith("Maya: ")
            return not landing or message == "Maya: Importing the FBX"

        imported = self._pull(progress)

        self.assertEqual(len(imported), 1)
        self.assertTexturesUnder(self.home)

    def test_a_stop_before_the_payload_lands_imports_nothing(self):
        with self.assertRaises(ptk.OperationCancelled):
            self._pull(lambda _done, _total, text: text != "Maya: Importing the FBX")
        self.assertFalse(cmds.ls("crate*", type="transform"))

    def test_a_step_failing_after_the_landing_is_reported_not_raised(self):
        """The clock adoption and the FBX reader's group restore raised after the
        file had landed: the panel reported a failed import the scene held."""
        for owner, name, label in (
            (SceneImport, "adopt_clock", "Adopting the scene clock"),
            (_FbxReader, "_restore_empty_groups", "Restoring empty groups"),
        ):
            with self.subTest(step=name):
                cmds.file(new=True, force=True)
                said = []
                # The fixture stands for a file Blender wrote: the group restore is its alone.
                with mock.patch.object(owner, name, side_effect=RuntimeError("broken")), mock.patch.object(
                    ptk.FbxFile, "creator", return_value="Blender (stable FBX IO)"
                ), mock.patch.object(
                    SceneImport.logger, "warning", side_effect=lambda text, *a, **k: said.append(str(text))
                ):
                    imported = BlenderSceneImport().import_payload(
                        self.fbx, scene_settings=True
                    )
                self.assertEqual(len(imported), 1)
                self.assertTrue(any(text.startswith(f"{label} failed (broken)") for text in said), said)


class TestImportIntoASceneHoldingItsNames(_TempTextureCase):
    """Every node whose name the scene already held arrived with the payload's
    own name before it (``blender_to_mtk_<id>_wood``), which no by-name step
    reads: the material was rebuilt over the whole object, its per-face look
    gone, and the one it replaced stayed in the scene with its texture. A
    scene holding Maya's default ``standardSurface1`` was enough.
    Added: 2026-12-07"""

    def _payload(self):
        """A cube of two materials, three faces each, both reading an image."""
        import maya.api.OpenMaya as om

        from mayatk.env_utils.fbx_utils import FbxUtils

        image = om.MImage()
        image.create(4, 4, 4, om.MImage.kByte)
        image.setPixels(bytearray(bytes((200, 120, 60, 255)) * 16), 4, 4)
        image.writeToFile(self.png, "png")
        cube = cmds.polyCube(name="crate")[0]
        for name, faces in (("standardSurface1", "f[0:2]"), ("wood", "f[3:5]")):
            if not cmds.objExists(name):
                cmds.shadingNode("standardSurface", asShader=True, name=name)
            tex = cmds.shadingNode("file", asTexture=True, name=f"{name}_tex")
            cmds.setAttr(f"{tex}.fileTextureName", self.png, type="string")
            cmds.connectAttr(f"{tex}.outColor", f"{name}.baseColor")
            sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{name}_SG")
            cmds.connectAttr(f"{name}.outColor", f"{sg}.surfaceShader")
            cmds.sets(f"{cube}.{faces}", edit=True, forceElement=sg)
        FbxUtils.load_plugin()
        fbx = os.path.join(self.store.dir_path(), "blender_to_mtk_0123.fbx")
        cmds.select(cube)
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        cmds.file(new=True, force=True)
        ptk.HandoffManifest.build(
            version=ptk.HandoffManifest.VERSION,
            materials=[
                {
                    "name": name,
                    "family": "pbr",
                    "maps": [{"channel": "baseColor", "file": self.png}],
                    "objects": ["crate"],
                }
                for name in ("standardSurface1", "wood")
            ],
        ).write(fbx)
        return fbx

    def _faces_by_material(self, cube):
        found = {}
        for sg in cmds.ls(type="shadingEngine"):
            faces = cmds.ls([m for m in cmds.sets(sg, query=True) or [] if m.startswith(f"{cube}.")], flatten=True)
            if faces:
                found[cmds.listConnections(f"{sg}.surfaceShader")[0]] = len(faces)
        return found

    def test_each_import_is_numbered_rebuilt_by_face_and_leaves_nothing(self):
        fbx = self._payload()
        for trip, cube in enumerate(("crate", "crate1")):
            with self.subTest(trip=trip):
                before = set(cmds.ls(materials=True) + cmds.ls(type=("file", "shadingEngine")))
                (landed,) = BlenderSceneImport().import_payload(fbx)
                self.assertEqual(landed, cube)
                self.assertFalse([n for n in cmds.ls() if "blender_to_mtk" in n])
                self.assertEqual(sorted(self._faces_by_material(cube).values()), [3, 3])
                # Maya's own default keeps its look: the importer hung the sent
                # material's shading groups and texture on it.
                self.assertIsNone(cmds.listConnections("standardSurface1", source=True, destination=False))
                self.assertNotIn("standardSurface1", self._faces_by_material(cube))
                # Two materials, two images, two shading groups: what it replaced is gone.
                made = set(cmds.ls(materials=True) + cmds.ls(type=("file", "shadingEngine"))) - before
                kinds = sorted(cmds.nodeType(n) for n in made if "/presets/" not in self._read(n))
                self.assertEqual(kinds.count("shadingEngine"), 2, sorted(made))
                self.assertEqual(kinds.count("file"), 2, sorted(made))
                self.assertEqual(len(kinds), 6, sorted(made))

    def test_a_name_that_begins_as_its_file_does_is_kept(self):
        """What Maya puts before a clashing name is the file's, and that was taken off
        every name beginning so: ``crate.fbx`` gave ``crate_lid`` as ``lid``, and no
        material found the object it is on. Fixed: 2026-12-07"""
        from mayatk.env_utils.fbx_utils import FbxUtils

        FbxUtils.load_plugin()
        fbx = os.path.join(self.store.dir_path(), "crate.fbx")
        for name in ("crate_lid", "crate_hinge"):
            cube = cmds.polyCube(name=name)[0]
            shader = cmds.shadingNode("lambert", asShader=True, name=f"{name}_mat")
            sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{name}_SG")
            cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader")
            cmds.sets(cube, edit=True, forceElement=sg)
        cmds.select("crate_lid", "crate_hinge")
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        for held, landed in (
            ((), ["crate_hinge", "crate_lid"]),
            (("crate_lid",), ["crate_hinge", "crate_lid1"]),
            (("lid",), ["crate_hinge", "crate_lid"]),  # another object, whose name ends this one's
        ):
            with self.subTest(held=held):
                cmds.file(new=True, force=True)
                for name in held:
                    cmds.polyCube(name=name)
                self.assertEqual(sorted(BlenderSceneImport().import_payload(fbx)), landed)
                self.assertTrue(cmds.objExists("crate_lid_mat"))

    @staticmethod
    def _read(node):
        if cmds.nodeType(node) != "file":
            return ""
        return (cmds.getAttr(f"{node}.fileTextureName") or "").replace(os.sep, "/").lower()


class TestTheSendersTexturesAreOnlyRead(_TempTextureCase):
    """A transfer names the sending scene's own images and writes nothing beside
    them: an import wrote 15 converted maps into the shared folder the source's
    textures live in. An image a chosen shader needs written goes to the
    receiving project.
    Added: 2026-12-07"""

    #: material: (the maps its reading states, the files its source left unread)
    INVERTED = {"output": "a", "scale": -1.0, "bias": 1.0}
    SENT = {
        "crate": (
            [
                {"channel": "baseColor", "file": "crate_color.tga"},
                {"channel": "metallic", "file": "crate_MSAO.png", "output": "r"},
                {"channel": "roughness", "file": "crate_MSAO.png", **INVERTED},
            ],
            [],
        ),
        "stairs": ([{"channel": "baseColor", "file": "stairs_color.tga"}], []),
        "knob": (
            [
                {"channel": "baseColor", "file": "knob_AlbedoTransparency.png"},
                {"channel": "opacity", "file": "knob_AlbedoTransparency.png", "output": "a"},
            ],
            [],
        ),
        "tag": ([], ["tag_Base_color.png", "tag_MetallicSmoothness.png", "tag_Mixed_AO.png"]),
    }

    def setUp(self):
        super().setUp()
        import maya.api.OpenMaya as om

        self.sender = tempfile.mkdtemp(prefix="mtk_sender_")
        self.addCleanup(shutil.rmtree, self.sender, True)
        # The test's temp folders are scratch to the import; a sender's is not.
        in_temp = ptk.TempArtifacts.contains
        outside = mock.patch.object(
            ptk.TempArtifacts,
            "contains",
            lambda path: in_temp(path) and not ptk.FileUtils.is_under(path, self.sender),
        )
        outside.start()
        self.addCleanup(outside.stop)
        names = {m["file"] for maps, _files in self.SENT.values() for m in maps}
        names.update(f for _maps, files in self.SENT.values() for f in files)
        for name in names:
            image = om.MImage()
            image.create(8, 8, 4, om.MImage.kByte)
            image.setPixels(bytearray(bytes((200, 120, 60, 90)) * 64), 8, 8)
            image.writeToFile(os.path.join(self.sender, name), name.rsplit(".", 1)[1])

    def _payload(self):
        """A ``.ma`` of a triangle for each material, as a hand-off writes one."""

        def at(name):
            return os.path.join(self.sender, name)

        entries = [
            {
                "name": f"{name}_mat",
                "family": "pbr",
                "maps": [{**m, "file": at(m["file"])} for m in maps],
                "files": [at(f) for f in files],
                "objects": [f"{name}_geo"],
            }
            for name, (maps, files) in self.SENT.items()
        ]
        ma = ptk.MaText.new()
        parts, shading = ptk.MaParts(ma), ptk.MaShading(ma)
        for entry in entries:
            node = ma.make("transform", entry["objects"][0])
            shape = ma.make("mesh", f"{node.name}Shape", node)
            parts.mesh(shape, [(0, 0, 0), (1, 0, 0), (0, 1, 0)], *parts.edges([0, 1, 2], [3]), [3])
            parts.wear(node, shape, [(shading.material(entry["name"], entry), 0)], [0])
        sent = ma.write(os.path.join(self.store.dir_path(), "sent.ma"))
        ptk.HandoffManifest.build(version=ptk.HandoffManifest.VERSION, materials=entries).write(sent)
        return sent

    def _held(self):
        """What the sender's folder holds: each file's name, size and write time."""
        return {f.name: (f.stat().st_size, f.stat().st_mtime_ns) for f in os.scandir(self.sender)}

    def _named(self):
        """The images the scene's file nodes read, Maya's own presets aside."""
        paths = [cmds.getAttr(f"{n}.fileTextureName") for n in cmds.ls(type="file") or []]
        return {os.path.normcase(os.path.abspath(p)) for p in paths if "/presets/" not in p.replace(os.sep, "/").lower()}

    def test_no_shader_choice_writes_there(self):
        payload = self._payload()
        sent = self._held()
        for shader in ("auto", "standard_surface", "open_pbr", "stingray"):
            with self.subTest(shader=shader):
                cmds.file(new=True, force=True)
                BlenderSceneImport().import_payload(payload, shader_type=shader, media_home=self.project)
                self.assertEqual(self._held(), sent)
                named = self._named()
                theirs = {os.path.normcase(os.path.join(self.sender, f)) for f in sent}
                if shader != "stingray":
                    # A shader with nodes, or Auto's pick: the sender's own, all of them.
                    self.assertEqual(named, theirs)
                    self.assertEqual(os.listdir(self.project), [])
                written = named - theirs
                self.assertEqual(bool(written), shader == "stingray")
                self.assertTrue(named & theirs)
                self.assertEqual(
                    {p for p in written if not ptk.FileUtils.is_under(p, self.project)}, set()
                )
                # An image used as it is, is the sender's: the project holds no copy of one.
                # A map the shader needed written may keep its source's name (an RGB slot's
                # alpha flattened: tag_Base_Color from tag_Base_color); its bytes are its own.
                sent_bytes = {Path(p).read_bytes() for p in theirs}
                self.assertFalse({p for p in written if Path(p).read_bytes() in sent_bytes})
                self.assertEqual({os.path.normcase(f) for f in os.listdir(self.project)}, {os.path.basename(p) for p in written})


    def test_a_directx_normal_map_known_by_name_is_turned_over_in_the_project(self):
        """Its source turned the green over (a reading states no such map, so
        the file is all that crosses) and no node here does: the one image a
        surface shader needs written."""
        import maya.api.OpenMaya as om

        path = os.path.join(self.sender, "wall_Normal_DirectX.png")
        image = om.MImage()
        image.create(8, 8, 4, om.MImage.kByte)
        image.setPixels(bytearray(bytes((128, 90, 255, 255)) * 64), 8, 8)
        image.writeToFile(path, "png")
        sent = self._held()
        sg = _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material(
            [path], "wall_mat", shader_type="standard_surface", media_home=self.project
        )
        self.assertTrue(sg)
        self.assertEqual(self._held(), sent)
        (named,) = self._named()
        self.assertTrue(ptk.FileUtils.is_under(named, self.project), named)
        self.assertEqual(ptk.MapFactory.resolve_map_types([named])[named], "Normal_OpenGL")
        self.assertFalse([p for p in (e.name for e in os.scandir(self.project)) if "DirectX" in p])

    def test_the_engine_is_handed_each_copy_as_it_is_spelled(self):
        """The copies were handed to the engine as their lookup keys, which
        ``os.path.normcase`` lowercases on Windows, so a node and what the engine
        wrote were named in lower case. Added: 2026-12-09"""
        handed = []

        class _Engine:
            def create_network(self, files, name=None, **_kwargs):
                handed.extend(files)

        path = os.path.join(self.sender, "knob_AlbedoTransparency.png")
        _MaterialLanding._engine_network(_Engine(), [path], "knob_mat", self.project)
        self.assertEqual([os.path.basename(f) for f in handed], ["knob_AlbedoTransparency.png"])

    def test_one_tile_stands_for_its_set(self):
        for tile in ("1001", "1002"):
            shutil.copy2(os.path.join(self.sender, "tag_Base_color.png"), os.path.join(self.sender, f"t_Base_color.{tile}.png"))
        stated = [{"channel": "baseColor", "file": os.path.join(self.sender, "t_Base_color.1001.png")}]
        self.assertTrue(_MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "tiled_mat", stated, shader_type="standard_surface"))
        (node,) = cmds.ls(type="file")
        self.assertEqual(cmds.getAttr(f"{node}.uvTilingMode", asString=True), "UDIM (Mari)")


class TestSceneImportGltfSource(unittest.TestCase):
    """glTF containers in the headless-Blender conversion (``convert``).

    Neither ``import_scene`` nor ``convert`` takes a glTF through Blender (it
    converts through pythontk's built-in converter: ``TestGltfWithoutBlender``),
    and the conversion script holds no glTF branch. What stays: a .blend's packed
    images with no file on disk go to a persistent SOURCE-keyed dir (not the
    conversion scratch, which the cache promotion discards), and the browse listing
    still answers "which files are Blender *scenes*" with .blend alone.
    """

    def setUp(self):
        self.eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        self._dirs = []

    def tearDown(self):
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)

    def _glb(self, name="mtk_scene_import_fixture.glb"):
        path = os.path.join(tempfile.gettempdir(), name)
        with open(path, "wb") as fh:
            fh.write(b"glTF")
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    # ------------------------------------------------------------- constants
    def test_gltf_is_convertible_but_not_a_blender_scene(self):
        # SUPPORTED_EXTENSIONS drives find_scenes (the Reference Manager's
        # browse), which asks "is this a Blender SCENE" -- a glTF is a delivery
        # container, so widening that tuple would change an unrelated listing.
        self.assertEqual(si.SUPPORTED_EXTENSIONS, (".blend",))
        self.assertEqual(si.GLTF_EXTENSIONS, (".glb", ".gltf"))
        for ext in si.GLTF_EXTENSIONS:
            self.assertIn(ext, si.CONVERTIBLE_EXTENSIONS)
        self.assertIn(".blend", si.CONVERTIBLE_EXTENSIONS)

    def test_find_scenes_still_lists_blend_only(self):
        root = tempfile.mkdtemp(prefix="mtk_find_scenes_")
        self._dirs.append(root)
        for name in ("a.blend", "b.glb", "c.gltf"):
            open(os.path.join(root, name), "w").close()
        self.assertEqual(
            [os.path.basename(p) for p in self.eng.find_scenes(root)], ["a.blend"]
        )
        # ...but a caller that wants every convertible source can ask for one.
        self.assertEqual(
            sorted(
                os.path.basename(p)
                for p in self.eng.find_scenes(
                    root, extensions=si.CONVERTIBLE_EXTENSIONS
                )
            ),
            ["a.blend", "b.glb", "c.gltf"],
        )

    # ------------------------------------------------------------- validation
    def test_convert_refuses_a_gltf_and_never_looks_for_blender(self):
        # A Maya operation never relies on a Blender install: a glTF comes in
        # through pythontk's converter alone (import_scene), so the headless-Blender
        # conversion refuses one before it looks for Blender, naming that converter.
        src = self._glb()
        with mock.patch.object(
            BlenderSceneImport, "require_blender", side_effect=AssertionError("looked")
        ):
            with self.assertRaises(ValueError) as ctx:
                self.eng.convert(src, os.path.join(tempfile.gettempdir(), "o.fbx"))
        self.assertIn("gltf_to_ma", str(ctx.exception))

    # ------------------------------------------------------------ texture dir
    def test_texture_dir_is_source_keyed_and_stable(self):
        a, b = self._glb("mtk_tex_key_a.glb"), self._glb("mtk_tex_key_b.glb")
        first = self.eng._texture_dir(a)
        self._dirs += [first]
        # Stable across calls: a cache HIT skips production, so the payload's
        # recorded texture paths must still resolve on the next pull.
        self.assertEqual(first, self.eng._texture_dir(a))
        second = self.eng._texture_dir(b)
        self._dirs.append(second)
        self.assertNotEqual(first, second)
        # Allocated through TempArtifacts (prefix-namespaced + age-swept), never raw.
        self.assertIn("blender_to_mtk_tex", os.path.basename(first))

    def test_is_gltf(self):
        self.assertTrue(self.eng._is_gltf("a.GLB"))
        self.assertTrue(self.eng._is_gltf("a.gltf"))
        self.assertFalse(self.eng._is_gltf("a.blend"))

    def test_the_template_imports_no_gltf(self):
        # A Maya operation never relies on a Blender install: no glTF comes here
        # (``convert`` refuses one), so nothing imports one.
        self.assertNotIn("gltf", _template_text(si._IMPORT_TEMPLATE))

    def test_a_blend_gets_a_texture_dir_too(self):
        """REGRESSION (2026-12-02): an image stored in a .blend, its file not on
        disk, crossed as nothing: the unpack ran for a glTF alone, and a .blend's
        conversion was handed no folder to write into."""
        with tempfile.TemporaryDirectory() as folder:
            src = os.path.join(folder, "scene.blend")
            with open(src, "w") as fh:
                fh.write("x")
            rendered = {}

            def render(opened, out_path, **kwargs):
                rendered.update(kwargs)
                return "pass"

            with mock.patch.object(self.eng, "require_blender", return_value="blender"), \
                    mock.patch.object(self.eng, "render_script", side_effect=render), \
                    mock.patch.object(
                        self.eng,
                        "_run_script",
                        return_value=ptk.ScriptRunResult(src, 0, "", 0.0, "stub.py"),
                    ):
                self.eng.convert(src, os.path.join(folder, "out.fbx"))
            self.assertEqual(rendered.get("texture_dir"), self.eng._texture_dir(src))

    def test_what_only_the_child_saw_is_said_to_whoever_pulled(self):
        """A conversion that succeeds says nothing else of what it printed."""
        with tempfile.TemporaryDirectory() as folder:
            src = os.path.join(folder, "scene.blend")
            with open(src, "w") as fh:
                fh.write("x")
            said = "noise\n::WARNING:: cloth: left as it stands\n::INFO:: done\n"
            with mock.patch.object(self.eng, "require_blender", return_value="blender"), \
                    mock.patch.object(self.eng, "render_script", return_value="pass"), \
                    mock.patch.object(
                        self.eng,
                        "_run_script",
                        return_value=ptk.ScriptRunResult(src, 0, said, 0.0, "stub.py"),
                    ), mock.patch.object(self.eng.logger, "warning") as warned:
                self.eng.convert(src, os.path.join(folder, "out.fbx"))
            warned.assert_called_once_with("scene.blend: cloth: left as it stands")

class TestRigModeMayaSide(unittest.TestCase):
    """rig_mode on the Blender -> Maya pull: the mirror of blendertk's seams."""

    def setUp(self):
        self.eng = si.BlenderSceneImport()

    def test_import_scene_and_the_bake_template_share_one_payload_consumer(self):
        got = ptk.CachedArtifact.Result("X:/made.ma", True, None)
        with mock.patch.object(self.eng, "_cached_conversion", return_value=got):
            with mock.patch.object(self.eng, "import_payload", return_value=["|a"]) as payload:
                self.assertEqual(self.eng.import_scene("X:/scene.blend"), ["|a"])
        self.assertEqual(payload.call_args.args, ("X:/made.ma",))
        bake = _template_text(bb.BlenderBridge.TEMPLATE_DIR / "_bake_scene.py")
        self.assertIn("import_payload(", bake)
        # A folder that is no project stays none: Maya makes one of any it opens as one.
        self.assertIn("if PROJECT and ptk.Workspace(PROJECT).is_marked:", bake)

class TestSceneImportDiscovery(unittest.TestCase):
    """Executable discovery -- pure."""

    def test_blender_path_no_raise(self):
        eng = BlenderSceneImport()
        self.assertTrue(eng.blender_path is None or isinstance(eng.blender_path, str))

    def test_explicit_path_wins(self):
        self.assertEqual(
            BlenderSceneImport("Y:/blender.exe").blender_path, "Y:/blender.exe"
        )


class TestSceneImportValidation(unittest.TestCase):
    """convert() input validation -- runs before any executable is required."""

    def test_missing_scene_raises(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        with self.assertRaises(FileNotFoundError):
            eng.convert("no_such_scene.blend", "out.fbx")

    def test_wrong_extension_raises(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        bad = os.path.join(tempfile.gettempdir(), "mtk_scene_import_bad.ma")
        open(bad, "w").close()
        try:
            with self.assertRaises(ValueError):
                eng.convert(bad, "out.fbx")
        finally:
            os.remove(bad)


class TestSkeletonWrapperCollapse(MayaTkTestCase):
    """The transform a round trip leaves around a skeleton's root joint, one level
    more on every pass until the pull folds it (``collapse_nested_levels``)."""

    @staticmethod
    def _collapse():
        return BlenderSceneImport.collapse_nested_levels(cmds.ls(type="transform", long=True))

    def test_the_flatten_group_around_a_skeleton_root_is_left_alone(self):
        """The FBX export flatten deliberately builds ``<mesh>_skeleton_GRP``
        holding ``<mesh>_skeleton``; collapsing that would delete a real group."""
        group = cmds.ls(cmds.group(empty=True, name="rt_skeleton_GRP"), long=True)[0]
        cmds.select(clear=True)
        joint = cmds.joint(name="rt_skeleton")
        cmds.parent(joint, group)

        self.assertEqual(self._collapse(), 0)
        self.assertTrue(cmds.objExists(group))

    def _skeleton_wrapper(self, name, wrapper_motion=0.0):
        """``<name>`` (transform) holding ``<name>`` (root joint) holding a bound
        chain -- what the USD return leg makes of a Blender armature OBJECT and its
        root bone. Both levels keyed, as measured on the production module: the
        wrapper with float noise (``+-3e-5`` cm over the range, scale
        ``1.0000001``), the root joint with a constant pose off its default.
        *wrapper_motion* > 0 gives the wrapper REAL motion instead.
        """
        grandparent = cmds.ls(cmds.group(empty=True, name="rt_looms"), long=True)[0]
        cmds.setAttr(f"{grandparent}.translateZ", 7)
        wrapper = cmds.ls(
            cmds.group(empty=True, name=name, parent=grandparent), long=True
        )[0]
        cmds.setAttr(f"{wrapper}.scaleX", 1.0000001192092896)
        for frame, value in ((1, -3.05e-5), (12, 3.05e-5), (24, wrapper_motion)):
            cmds.setKeyframe(wrapper, attribute="translateX", time=frame, value=value)
        cmds.select(clear=True)
        root = cmds.joint(name=name + "_j")
        root = cmds.ls(cmds.parent(root, wrapper, relative=True)[0], long=True)[0]
        for frame in (1, 24):
            cmds.setKeyframe(root, attribute="translateX", time=frame, value=-47.37)
        cmds.select(clear=True)
        leaf = cmds.joint(name=name + "_jnt_1", position=(0, 2, 0))
        cmds.parent(leaf, root, relative=True)
        mesh = cmds.polyCube(name=name + "_geo")[0]
        skin = cmds.skinCluster([root + "|" + leaf, root], mesh, toSelectedBones=True)[
            0
        ]
        root = cmds.ls(cmds.rename(root, name), long=True)[0]
        return grandparent, wrapper, root, skin

    def test_the_pull_folds_a_noise_keyed_wrapper_around_a_skeleton_root(self):
        """The skeleton half of the round-trip accretion (BACKLOG 2026-09-21, S1),
        folded where it is CREATED: the pull's scratch scene.
        Blender's importer would turn the pair into an Empty holding an armature
        renamed ``.001``, one level deeper every round trip. The wrapper's keys
        are float noise, not motion (measured on the production module: translate
        within 3e-5 cm, rotate within 3.4e-6 deg), so removing it moves nothing --
        no bake needed.
        """
        grandparent, wrapper, root, skin = self._skeleton_wrapper("rt_loom_skeleton")
        wrapper_id = cmds.ls(wrapper, uuid=True)
        root_id = cmds.ls(root, uuid=True)
        wrapper_curves = cmds.listConnections(wrapper, type="animCurve") or []
        cmds.currentTime(12)
        before = cmds.xform(root, query=True, matrix=True, worldSpace=True)

        removed = self._collapse()

        self.assertEqual(removed, 1)
        self.assertEqual(cmds.ls(wrapper_id), [], "the noise-keyed level is gone")
        moved = f"{grandparent}|rt_loom_skeleton"
        self.assertEqual(cmds.ls(moved, uuid=True), root_id)
        self.assertEqual(cmds.nodeType(moved), "joint")
        after = cmds.xform(moved, query=True, matrix=True, worldSpace=True)
        for a, b in zip(before, after):
            self.assertAlmostEqual(a, b, places=3)
        self.assertEqual(
            cmds.keyframe(f"{moved}.translateX", query=True, valueChange=True),
            [-47.37, -47.37],
            "the root joint keeps its own keys",
        )
        self.assertEqual(
            [c for c in wrapper_curves if cmds.objExists(c)],
            [],
            "the wrapper's noise curves go with it, not left as orphans",
        )
        self.assertIn(
            "rt_loom_skeleton",
            cmds.skinCluster(skin, query=True, influence=True),
            "the skin is still bound to the root",
        )

    def test_a_hidden_level_is_never_inert(self):
        """A statically hidden level hides its whole subtree -- that is a
        contribution, not nothing: removing it would UNHIDE what it holds."""
        _, wrapper, root, _ = self._skeleton_wrapper("rt_hidden_skeleton")
        cmds.setAttr(f"{wrapper}.visibility", False)

        self.assertEqual(self._collapse(), 0)
        self.assertFalse(cmds.getAttr(f"{wrapper}.visibility"))

    def test_a_level_placed_by_anything_but_its_keys_is_left_alone(self):
        """``xform -m -os`` reads the local TRS alone: a level zeroed through its
        offset parent matrix, one that ignores its parent, or one an expression
        drives passed as inert -- and removing it MOVED what it held."""
        cases = {
            "rt_opm": lambda n: cmds.setAttr(
                f"{n}.offsetParentMatrix",
                [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 5, 0, 0, 1],
                type="matrix",
            ),
            "rt_world": lambda n: cmds.setAttr(f"{n}.inheritsTransform", False),
            # The object flag names it: its short name is shared with its joint.
            "rt_driven": lambda n: cmds.expression(string="translateY = 0;", object=n),
        }
        for name, place in cases.items():
            with self.subTest(case=name):
                grandparent, wrapper, _root, _skin = self._skeleton_wrapper(name)
                place(wrapper)
                self.assertEqual(self._collapse(), 0)
                self.assertTrue(cmds.objExists(wrapper), f"{name}: the level went")
                cmds.delete(grandparent)

    def test_a_transform_pair_is_authored_structure(self):
        """Maya allows a group and the object in it one name, and an import makes
        no such pair (``ptk.UsdObjects``), so dissolving one loses a real group."""
        outer = cmds.ls(cmds.group(empty=True, name="rt_twin"), long=True)[0]
        inner = cmds.ls(cmds.group(empty=True, name="rt_inner", parent=outer), long=True)[0]
        cmds.polyCube(name="rt_geo")
        cmds.parent("rt_geo", inner)
        cmds.rename(inner, "rt_twin")

        self.assertEqual(self._collapse(), 0)
        self.assertTrue(cmds.objExists(outer + "|rt_twin|rt_geo"))

    def test_a_wrapper_with_real_motion_around_a_skeleton_root_is_left_alone(self):
        """Motion past the noise floor has to be composed, not dropped."""
        self._skeleton_wrapper("rt_moving_skeleton", wrapper_motion=2.0)

        self.assertEqual(
            self._collapse(),
            0,
        )

    def test_an_inert_root_joint_is_never_dissolved_into_its_wrapper(self):
        """Only the WRAPPER may go. Removing the joint instead would lift the
        chain under a transform and take the skeleton's root with it."""
        grandparent = cmds.ls(cmds.group(empty=True, name="rt_bare"), long=True)[0]
        wrapper = cmds.ls(
            cmds.group(empty=True, name="rt_bare_skeleton", parent=grandparent),
            long=True,
        )[0]
        cmds.setAttr(f"{wrapper}.translateX", 3)
        cmds.select(clear=True)
        root = cmds.joint(name="rt_bare_skeleton_j")
        cmds.parent(root, wrapper, relative=True)
        cmds.rename(f"{wrapper}|{root}", "rt_bare_skeleton")

        self.assertEqual(
            self._collapse(),
            0,
        )
        self.assertEqual(cmds.nodeType(f"{wrapper}|rt_bare_skeleton"), "joint")

    def _keyed_visibility(self, node, hidden_at):
        for frame in (1, 24):
            cmds.setKeyframe(
                node,
                attribute="visibility",
                time=frame,
                value=0 if frame in hidden_at else 1,
            )

    def test_a_wrappers_show_hide_track_moves_to_its_joint(self):
        """The visibility replay keys the armature transform; its joint inherits
        that show/hide, so folding the wrapper hands the TRACK down rather than
        refusing -- a keyed wrapper would otherwise never fold."""
        grandparent, wrapper, root, _ = self._skeleton_wrapper("rt_blink_skeleton")
        self._keyed_visibility(wrapper, hidden_at=(24,))

        self.assertEqual(
            self._collapse(),
            1,
        )
        joint = f"{grandparent}|rt_blink_skeleton"
        self.assertEqual(
            cmds.keyframe(f"{joint}.visibility", query=True, valueChange=True),
            [1.0, 0.0],
            "the joint carries the wrapper's show/hide now",
        )

    def test_a_constant_visible_track_is_not_handed_down(self):
        """A show/hide that never hides is noise like any static-at-default
        curve: it goes with the wrapper instead of landing on the joint."""
        grandparent, wrapper, root, _ = self._skeleton_wrapper("rt_steady_skeleton")
        self._keyed_visibility(wrapper, hidden_at=())

        self.assertEqual(
            self._collapse(),
            1,
        )
        self.assertIsNone(
            cmds.listConnections(
                f"{grandparent}|rt_steady_skeleton.visibility",
                source=True,
                destination=False,
            ),
            "nothing to hand down",
        )

    def test_an_identical_track_on_the_joint_lets_the_wrapper_go(self):
        """The replay keys EVERY node of a name, so the pair usually arrives with
        the same track twice: the wrapper's copy goes with it."""
        grandparent, wrapper, root, _ = self._skeleton_wrapper("rt_twin_skeleton")
        self._keyed_visibility(wrapper, hidden_at=(24,))
        self._keyed_visibility(root, hidden_at=(24,))

        self.assertEqual(
            self._collapse(),
            1,
        )
        self.assertEqual(
            cmds.keyframe(
                f"{grandparent}|rt_twin_skeleton.visibility",
                query=True,
                valueChange=True,
            ),
            [1.0, 0.0],
        )

    def test_a_different_track_on_the_joint_keeps_the_wrapper(self):
        """Two different show/hides compose (both must be on); dropping either
        would change what is drawn."""
        grandparent, wrapper, root, _ = self._skeleton_wrapper("rt_split_skeleton")
        self._keyed_visibility(wrapper, hidden_at=(24,))
        self._keyed_visibility(root, hidden_at=(1,))

        self.assertEqual(
            self._collapse(),
            0,
        )
        self.assertTrue(cmds.objExists(wrapper))


class TestAMaKeepsItsNames(MayaTkTestCase):
    """Maya renames a shape as it imports a ``.ma``, into an empty scene too, where the
    shape's name runs on from its parent's: a skin's ``tubeShape1Orig`` under ``tube1``
    landed as ``tubeShape1Orig1``."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "sent.ma").replace(os.sep, "/")
        cmds.file(new=True, force=True)
        mesh = cmds.polyCylinder(name="tube1", constructionHistory=False)[0]
        cmds.rename(cmds.listRelatives(mesh, shapes=True)[0], "tubeShape1")  # as a person's second tube has it
        cmds.select(clear=True)
        cmds.skinCluster(cmds.joint(name="bone"), mesh)
        self.names = sorted(cmds.ls(type="mesh"))
        self.assertIn("tubeShape1Orig", self.names)
        cmds.file(rename=self.path)
        cmds.file(save=True, type="mayaAscii", force=True)

    def test_into_an_empty_scene_under_the_files_names(self):
        cmds.file(new=True, force=True)
        nodes = BlenderSceneImport()._import_ma(self.path)
        self.assertEqual(sorted(cmds.ls(type="mesh")), self.names)
        self.assertEqual(len(cmds.ls(nodes)), len(nodes))  # each still found under what it is called now

    def test_beside_its_like_under_names_of_its_own(self):
        nodes = BlenderSceneImport()._import_ma(self.path)
        self.assertEqual(len(cmds.ls(type="mesh")), 4)
        self.assertTrue(set(self.names) <= {n.rsplit("|", 1)[-1] for n in cmds.ls(type="mesh")})  # its own keep theirs
        self.assertFalse([n for n in cmds.ls(nodes) if "sent_" in n])

class TestAFileThatBringsNothing(MayaTkTestCase):
    """A file that adds no node lands nothing: what the scene already held is not
    returned as what landed, and none of its keys are thinned."""

    def test_the_scene_that_was_there_is_not_what_landed(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "nothing.ma").replace(os.sep, "/")
        with open(path, "w", encoding="utf-8", newline="\n") as out:
            out.write('//Maya ASCII 2025 scene\nrequires maya "2025";\n')
        cmds.file(new=True, force=True)
        mine = cmds.polyCube(name="mine")[0]
        for frame in (1, 2, 3):  # three keys of one value: a thinning drops them
            cmds.setKeyframe(mine, attribute="translateX", time=frame, value=1.0)

        landed = BlenderSceneImport().import_payload(path, reduce_keys="flat", scene_settings=False)

        self.assertEqual(landed, [])
        self.assertEqual(cmds.keyframe(mine, attribute="translateX", query=True, keyframeCount=True), 3)


@unittest.skipUnless(ptk.UsdLayers.available(), "pxr is not here")
class TestAStagesClockIsReadOnce(unittest.TestCase):
    """A USD stage's time setup has one reading (``ptk.UsdLayers.clock``), which every
    application's importer answers with: Maya's own read only ``timeCodesPerSecond``,
    so a stage stating its rate as frames a second kept Maya's, and Blender took it."""

    def _stage(self, metadata):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "stage.usda")
        with open(path, "w", encoding="utf-8", newline="\n") as out:
            out.write(f"#usda 1.0\n(\n{metadata}\n)\n")
        return path

    def test_a_rate_stated_as_frames_a_second_is_the_files(self):
        path = self._stage("    framesPerSecond = 30\n    startTimeCode = 5\n    endTimeCode = 48")
        self.assertEqual(SceneImport.stated_settings(path), {"fps": 30.0, "anim_start": 5.0, "anim_end": 48.0})

    def test_a_rate_of_zero_is_no_rate(self):
        self.assertEqual(SceneImport.stated_settings(self._stage("    timeCodesPerSecond = 0")), {})

    def test_a_file_with_no_reader_states_nothing(self):
        self.assertEqual(SceneImport.stated_settings("somewhere/scene.fbx"), {})


class TestDataOfAMissingPlugin(MayaTkTestCase):
    """What comes home may hold nodes of a plug-in this Maya lacks: Maya keeps such a node
    as it found it, and refuses to save the scene in another format than that file's, which a
    new scene has ("This file contains unknown data")."""

    def test_it_is_left_out_and_the_scene_can_be_saved(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "sent.ma").replace(os.sep, "/")
            with open(path, "w") as fh:
                fh.write(
                    '//Maya ASCII 2025 scene\nrequires maya "2025";\nrequires "noSuchPlugin" "1.0";\n'
                    'createNode transform -n "kept";\ncreateNode noSuchNode -n "strange";\n'
                    'connectAttr "strange.msg" "kept.v";\n'
                )
            cmds.file(new=True, force=True)
            importer = BlenderSceneImport()
            with self.assertLogs(importer.logger, "WARNING") as said:
                nodes = importer._import_ma(path)
            self.assertEqual([n for n in nodes if not cmds.objExists(n)], [])
            self.assertIn("kept", nodes)
            self.assertFalse(cmds.objExists("strange"))
            self.assertIn("strange", " ".join(said.output))
            out = os.path.join(folder, "saved.ma").replace(os.sep, "/")
            cmds.file(rename=out)
            cmds.file(save=True, type="mayaAscii", force=True)
            self.assertTrue(os.path.isfile(out))
            cmds.file(new=True, force=True)

class TestTheRecordsOfTheSceneThatCame(MayaTkTestCase):
    """A ``.ma`` brings the records of the scene it was made of. A new scene is that scene
    again, and has them; a scene with content of its own is another, whose own stand."""

    SENT = """//Maya ASCII 2025 scene
requires maya "2025";
createNode transform -n "crate";
createNode network -n "data_internal";
	addAttr -ci true -sn "hierarchy_baseline" -ln "hierarchy_baseline" -dt "string";
	addAttr -ci true -sn "key_stash" -ln "key_stash" -dt "string";
	setAttr ".hierarchy_baseline" -type "string" "{\\"paths\\": [\\"crate\\"]}";
	setAttr ".key_stash" -type "string" "{\\"schema\\": 1, \\"scene_fps\\": 24.0, \\"preview\\": null, \\"clips\\": []}";
createNode transform -n "data_export";
	addAttr -ci true -sn "animation" -ln "animation" -dt "string";
	setAttr ".animation" -type "string" "{\\"fps\\": 24.0}";
"""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "sent.ma").replace(os.sep, "/")
        with open(self.path, "w") as fh:
            fh.write(self.SENT)
        cmds.file(new=True, force=True)

    def carriers(self):
        return sorted(cmds.ls("data_internal*", "data_export*", type=("network", "transform")))

    def test_a_new_scene_has_them(self):
        BlenderSceneImport().import_payload(self.path)
        self.assertEqual(self.carriers(), ["data_export", "data_internal"])
        self.assertEqual(json.loads(DataNodes.read(ptk.Scope.PRIVATE, "hierarchy_baseline")), {"paths": ["crate"]})
        self.assertTrue(cmds.lockNode("data_internal", query=True, lockName=True)[0])
        self.assertTrue(cmds.getAttr("data_export.translateX", lock=True))
        self.assertTrue(cmds.listRelatives("data_export", shapes=True))

    def test_what_its_owners_land_is_here_once(self):
        """The shots and sounds in the file are read of it and land by their owners, beside
        the records a new scene keeps: no second track, and no curve left of the first."""
        track = """	addAttr -ci true -sn "shot_store" -ln "shot_store" -dt "string";
	addAttr -ci true -k true -sn "audio_clip_knock" -ln "audio_clip_knock" -min 0 -max 1 -en "off:on" -at "enum";
	addAttr -ci true -sn "audio_file_map" -ln "audio_file_map" -dt "string";
	setAttr ".shot_store" -type "string" "{\\"shots\\": [{\\"shot_id\\": 0, \\"name\\": \\"open\\", \\"start\\": 1.0, \\"end\\": 24.0, \\"objects\\": [\\"|crate\\"]}]}";
	setAttr ".audio_file_map" -type "string" "{\\"knock\\": \\"X:/gone/knock.wav\\"}";
createNode animCurveTU -n "knock_keys";
	setAttr -s 2 ".ktv[0:1]"  10 1 34 0;
	setAttr -s 2 ".kot[0:1]"  5 5;
connectAttr "knock_keys.o" "data_internal.audio_clip_knock";
"""
        with open(self.path, "w") as fh:
            fh.write(self.SENT.replace('createNode transform -n "data_export";', track + 'createNode transform -n "data_export";'))
        BlenderSceneImport().import_payload(self.path)
        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.audio_utils._audio_utils import AudioUtils

        self.assertEqual([(s.name, s.objects) for s in ShotStore.active().shots], [("open", ["|crate"])])
        self.assertEqual(AudioUtils.read_keys("knock"), [(10.0, 1.0), (34.0, 0.0)])
        self.assertEqual(len(cmds.ls(type="animCurve")), 1, cmds.ls(type="animCurve"))
        self.assertEqual(json.loads(DataNodes.read(ptk.Scope.PRIVATE, "hierarchy_baseline")), {"paths": ["crate"]})

    def test_another_scene_keeps_its_own(self):
        cmds.polyCube(name="here")
        DataNodes.write(ptk.Scope.PRIVATE, "hierarchy_baseline", '{"paths": ["here"]}')
        imported = BlenderSceneImport().import_payload(self.path)
        self.assertEqual(self.carriers(), ["data_internal"])
        self.assertEqual(json.loads(DataNodes.read(ptk.Scope.PRIVATE, "hierarchy_baseline")), {"paths": ["here"]})
        self.assertEqual([n.rsplit("|", 1)[-1] for n in imported], ["crate"])

    def test_another_scene_with_none_stays_without(self):
        cmds.polyCube(name="here")
        BlenderSceneImport().import_payload(self.path)
        self.assertEqual(self.carriers(), [])

    def test_what_a_delivery_states_of_its_objects_joins_another_scenes_own(self):
        """Bug, fixed 2026-12-30: the node of a delivery's records went with them, so its lightmaps,
        shadows and rig were in no export of the scene it was brought into, and nothing said so."""
        lit = """	addAttr -ci true -sn "lightmaps" -ln "lightmaps" -dt "string";
	setAttr ".lightmaps" -type "string" "%s";
"""
        spec = ptk.SceneRecords.LIGHTMAPS
        uid = "8d0e4a52-7c1b-4f0e-9a43-5b2f6f3d1c77"
        entry = lambda name, map_, **more: {"name": name, "hierarchy": [name], "map": map_, "scaleOffset": [1, 1, 0, 0], **more}  # noqa: E731
        stated = json.dumps({"version": spec.version, "objects": [entry("crate", "crate.exr", name_id=uid)]}).replace('"', '\\"')
        crate = f'createNode transform -n "crate";\n\taddAttr -ci true -sn "{ptk.SceneRecords.OBJECT_ID}" -ln "{ptk.SceneRecords.OBJECT_ID}" -dt "string";\n\tsetAttr ".{ptk.SceneRecords.OBJECT_ID}" -type "string" "{uid}";\n'
        with open(self.path, "w") as fh:
            fh.write(self.SENT.replace('createNode transform -n "crate";\n', crate) + lit % stated)

        def maps():
            held = spec.load(DataNodes) or {}
            return sorted((e["name"], e["map"]) for e in held.get(spec.nodes[0]) or [])

        for own in (False, True):
            with self.subTest(records_of_its_own=own):
                cmds.file(new=True, force=True)
                cmds.polyCube(name="crate")  # which has the name already
                if own:
                    DataNodes.write(spec.scope, spec.key, spec.encode({"version": spec.version, "objects": [entry("crate", "here.exr")]}))
                BlenderSceneImport().import_payload(self.path)
                here = [("crate", "here.exr")] if own else []
                self.assertEqual(maps(), [*here, ("crate1", "crate.exr")])
                self.assertEqual(self.carriers(), ["data_export"])
                BlenderSceneImport().import_payload(self.path)  # the file a second time
                self.assertEqual(maps(), [*here, ("crate1", "crate.exr"), ("crate2", "crate.exr")])
                self.assertEqual(self.carriers(), ["data_export"])


class TestImportedNameCleanup(MayaTkTestCase):
    """``FbxUtils._clean_import_residue``: what Maya's FBX importer escapes, undone.

    Measured over a production ``.ma -> .blend -> .ma`` round trip, where the
    source scene contained no ``FBXASC`` at all: 786 DAG nodes came back spelled
    ``<name>FBXASC046001`` (Blender's duplicate-suffix dot) and every mesh gained
    three keyable ``FBXASC032`` render-stat attributes -- 13 063 occurrences after
    one round trip, 13 683 after two, so it compounds.
    """

    def test_the_three_carrier_render_stats_are_stripped(self):
        node = cmds.polyCube(name="rt_cube")[0]
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
        for attr in (
            "PrimaryFBXASC032Visibility",
            "CastsFBXASC032Shadows",
            "ReceiveFBXASC032Shadows",
        ):
            cmds.addAttr(shape, ln=attr, at="bool", keyable=True)
        # An attribute an artist DID author must survive the sweep.
        cmds.addAttr(shape, ln="myFBXASC032prop", at="bool", keyable=True)

        _clean_residue([node], [node, shape])

        for attr in (
            "PrimaryFBXASC032Visibility",
            "CastsFBXASC032Shadows",
            "ReceiveFBXASC032Shadows",
        ):
            self.assertFalse(
                cmds.attributeQuery(attr, node=shape, exists=True), f"{attr} survived"
            )
        self.assertTrue(
            cmds.attributeQuery("myFBXASC032prop", node=shape, exists=True),
            "an authored custom property must not be swept with them",
        )

    def test_blenders_node_type_stamp_is_stripped(self):
        """A Blender scene stamps each Empty with the Maya node type it stands for,
        and its FBX writer ships the stamp as an attribute; here the node is that
        type. Left, a returning records carrier held more than the scene's own, and
        stayed beside it. The FBX reader takes it off, whoever imports the file."""
        key = ptk.HandoffManifest.NODE_TYPE_KEY
        node = cmds.spaceLocator(name="rt_loc")[0]
        cmds.addAttr(node, ln=key, dt="string")
        cmds.setAttr(f"{node}.{key}", "locator", type="string")
        kept = cmds.spaceLocator(name="rt_kept")[0]  # not of this import
        cmds.addAttr(kept, ln=key, dt="string")

        _clean_residue([node], [node])

        self.assertFalse(cmds.attributeQuery(key, node=node, exists=True))
        self.assertTrue(cmds.attributeQuery(key, node=kept, exists=True), "a node the scene held was stripped")

    def test_escaped_names_are_repaired_and_the_paths_come_back_fresh(self):
        parent = cmds.group(empty=True, name="rt_GRP")
        node = cmds.polyCube(name="tmp_cube")[0]
        node = cmds.ls(cmds.parent(node, parent)[0], long=True)[0]
        node = cmds.ls(cmds.rename(node, "HOSESFBXASC046001"), long=True)[0]
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]

        out = _clean_residue([node], [parent, node, shape])

        self.assertFalse(cmds.objExists(node), "the escaped path is gone")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].rsplit("|", 1)[-1], "HOSES_001")
        self.assertEqual(
            cmds.listRelatives(out[0], shapes=True)[0],
            # Maya's own spelling (``pCube1`` -> ``pCubeShape1``): the trailing
            # digits stay last, which is what ``Naming.conform_shape_names`` writes.
            "HOSES_Shape001",
            "the shape is conformed off the repaired transform",
        )

    def test_dead_remap_nodes_the_import_created_are_swept(self):
        """The 478 ``_purge_orphans`` provably cannot reach: born reaching no
        shader, so they are in no material's history."""
        dead = cmds.shadingNode("setRange", asUtility=True, name="rt_dead")
        live = cmds.shadingNode("setRange", asUtility=True, name="rt_live")
        # What fed the dead one alone is the importer's as well: three roughness
        # files a production scene's materials had been rebuilt without (2026-12-07).
        fed = {}
        for name, ranges in (("rt_only", (dead,)), ("rt_both", (dead, live))):
            fed[name] = cmds.shadingNode("file", asTexture=True, name=name)
            place = cmds.shadingNode("place2dTexture", asUtility=True, name=name + "_uv")
            cmds.connectAttr(f"{place}.outUV", f"{fed[name]}.uvCoord")
            for axis, target in zip("XY", ranges):
                cmds.connectAttr(f"{fed[name]}.outAlpha", f"{target}.value{axis if name == 'rt_only' else 'Z'}")
        loose = cmds.shadingNode("file", asTexture=True, name="rt_loose")  # nobody's leftover
        textures = cmds.ls("rt_only*", "rt_both*", loose)
        sink = cmds.shadingNode("multiplyDivide", asUtility=True, name="rt_sink")
        cmds.connectAttr(f"{live}.outValueX", f"{sink}.input1X")
        node = cmds.polyCube(name="rt_swept")[0]

        _clean_residue([node], [node, dead, live, sink, *textures])
        self.assertEqual(
            sorted(cmds.ls("rt_only*", "rt_both*", "rt_loose")), ["rt_both", "rt_both_uv", "rt_loose"]
        )

        self.assertFalse(cmds.objExists(dead), "the orphaned remap survived")
        self.assertTrue(cmds.objExists(live), "a wired remap must not be swept")

    # -- channels only float noise moves, and baked keys (2026-12-07) ----------
    def _dense(self, plug, value_at, frames=range(1, 101)):
        for frame in frames:
            cmds.setKeyframe(plug, time=frame, value=value_at(frame), inTangentType="linear", outTangentType="linear")

    def _keys(self, plug):
        return cmds.keyframe(plug, query=True, keyframeCount=True) or 0

    def test_baked_keys_are_reduced_within_one_bound_whatever_the_scenes_unit(self):
        """A key on every frame is what the conversion samples; each curve keeps
        its shape within a tenth of a millimeter (1e-4 m, the mirror's bound)."""
        ease = lambda frame: 500.0 * (1 - math.cos(math.pi * (frame - 1) / 99.0)) / 2  # noqa: E731
        for unit, centimeters in (("cm", 1.0), ("m", 100.0)):
            with self.subTest(unit=unit):
                cmds.file(new=True, force=True)
                cmds.currentUnit(linear=unit)
                part = cmds.polyCube(name="eased")[0]
                self._dense(f"{part}.translateX", lambda frame: ease(frame) / centimeters)
                self._dense(f"{part}.rotateY", lambda frame: ease(frame) / 5.0)
                SceneImport.thin_keys([part], "extremes")
                for attr in ("translateX", "rotateY"):
                    self.assertLess(self._keys(f"{part}.{attr}"), 34, attr)  # of 100
                for frame in range(1, 101):
                    moved = cmds.getAttr(f"{part}.translateX", time=frame) * centimeters
                    self.assertAlmostEqual(moved, ease(frame), delta=0.0105, msg=f"frame {frame}")
                    self.assertAlmostEqual(
                        cmds.getAttr(f"{part}.rotateY", time=frame), ease(frame) / 5.0, delta=0.006
                    )

    def test_render_stats_are_stripped_inside_a_namespace_too(self):
        """The strip finds its attributes by PLUG PATTERN, and ``*`` matches the root
        namespace only unless ``ls`` is asked recursively. An import that landed in a
        namespace would otherwise keep every one of them -- silently, and faster,
        which is how a sweep that stopped working looks like one with nothing to do.
        """
        cmds.namespace(add="rt_ns")
        cmds.namespace(set="rt_ns")
        node = cmds.polyCube(name="ns_cube")[0]
        cmds.namespace(set=":")
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
        for attr in (
            "PrimaryFBXASC032Visibility",
            "CastsFBXASC032Shadows",
            "ReceiveFBXASC032Shadows",
        ):
            cmds.addAttr(shape, ln=attr, at="bool", keyable=True)

        _clean_residue([node], [node, shape])

        for attr in (
            "PrimaryFBXASC032Visibility",
            "CastsFBXASC032Shadows",
            "ReceiveFBXASC032Shadows",
        ):
            self.assertFalse(
                cmds.attributeQuery(attr, node=shape, exists=True),
                f"{attr} survived inside a namespace",
            )

    def test_a_same_named_attribute_outside_the_import_is_left_alone(self):
        """The plug query is scene-wide, so the result is intersected with what the
        import created. A node that was already in the scene keeps its attribute."""
        mine = cmds.polyCube(name="rt_mine")[0]
        theirs = cmds.polyCube(name="rt_theirs")[0]
        for node in (mine, theirs):
            cmds.addAttr(node, ln="PrimaryFBXASC032Visibility", at="bool", keyable=True)

        _clean_residue([mine], [mine])

        self.assertFalse(
            cmds.attributeQuery("PrimaryFBXASC032Visibility", node=mine, exists=True)
        )
        self.assertTrue(
            cmds.attributeQuery("PrimaryFBXASC032Visibility", node=theirs, exists=True),
            "a node this import did not create must not be swept",
        )

    def test_authored_names_the_repair_could_rename_are_left_alone(self):
        """Scope. ``MANGLED_NAME_RE`` also matches ``_{3,}`` (and Maya's own
        ``__uninst`` / ``__RZTMP`` scratch tokens), because the Scene Exporter's
        check wants all of them gone before a deliverable ships. An IMPORT owes
        the opposite: a Blender object an artist named ``FOO___BAR`` is content,
        not carrier damage, and must come through spelled as authored. Only the
        importer's own ``FBXASC`` escape is the bridge's business.
        """
        authored = cmds.group(empty=True, name="FOO___BAR")
        mangled = cmds.group(empty=True, name="BAZFBXASC046001")
        shape_owner = cmds.polyCube(name="tmp")[0]
        shape_owner = cmds.ls(cmds.rename(shape_owner, "QUXFBXASC046001"), long=True)[0]
        shape = cmds.listRelatives(shape_owner, shapes=True, fullPath=True)[0]

        _clean_residue(
            [authored, mangled, shape_owner], [authored, mangled, shape_owner, shape]
        )

        self.assertTrue(
            cmds.objExists("FOO___BAR"), "an authored name was rewritten by an import"
        )
        self.assertFalse(cmds.objExists("BAZFBXASC046001"), "the escape survived")
        self.assertTrue(cmds.objExists("BAZ_001"))
        self.assertTrue(
            cmds.objExists("QUX_001"), "a mangled node is repaired via its transform"
        )

    def test_the_repair_never_reaches_below_or_beyond_the_escape(self):
        """Handed the escaped nodes as ROOTS, the repair walked every descendant
        with the full mangled-name pattern and cleaned what it renamed: an
        authored ``Sword___Blade`` under an escaped bone became ``Sword_Blade``,
        and an escaped ``DEF__spine.001`` came back ``DEF_spine_001``."""
        bone = cmds.group(empty=True, name="handFBXASC046L")
        blade = cmds.group(empty=True, name="Sword___Blade", parent=bone)
        spine = cmds.group(empty=True, name="DEF__spineFBXASC046001")
        nodes = cmds.ls([bone, blade, spine], long=True)

        _clean_residue(nodes, nodes)

        self.assertTrue(cmds.objExists("hand_L"), "the escape survived")
        self.assertTrue(
            cmds.objExists("Sword___Blade"), "an authored child name was rewritten"
        )
        self.assertTrue(
            cmds.objExists("DEF__spine_001"), "the author's own __ was collapsed"
        )

    def test_a_clean_import_is_left_alone(self):
        node = cmds.polyCube(name="already_clean")[0]
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
        before = cmds.ls(dag=True, long=True)
        out = _clean_residue([node], [node, shape])
        self.assertEqual(cmds.ls(dag=True, long=True), before)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in out], ["already_clean"])


class TestPurgeOrphanedUtilityNodes(MayaTkTestCase):
    """``_purge_orphans``: a replaced network's utility nodes go with it.

    Maya's FBX importer builds one ``setRange`` per imported mesh to remap a
    roughness map onto specular power. The manifest rebuild drops the phong that
    consumed it, and the remap was immortal: its one surviving connection is the
    ``.message`` plug Maya wires into ``defaultRenderUtilityList1`` for every
    utility node, which the purge read as "still in use". 486 of them survived a
    single production round trip.
    """

    def test_message_only_connections_do_not_count_as_wired(self):
        from mayatk.node_utils._node_utils import NodeUtils

        node = cmds.shadingNode("setRange", asUtility=True, name="rt_setRange")
        self.assertFalse(
            NodeUtils.drives(node),
            "a utility node wired only into the default render list is unused",
        )
        target = cmds.shadingNode("multiplyDivide", asUtility=True, name="rt_mult")
        cmds.connectAttr(f"{node}.outValueX", f"{target}.input1X")
        self.assertTrue(NodeUtils.drives(node))

    def test_an_unassigned_replaced_network_takes_its_remap_with_it(self):
        phong = cmds.shadingNode("phong", asShader=True, name="rt_phong")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="rt_phongSG"
        )
        cmds.connectAttr(f"{phong}.outColor", f"{sg}.surfaceShader", force=True)
        rough = cmds.shadingNode("file", asTexture=True, name="rt_rough")
        rng = cmds.shadingNode("setRange", asUtility=True, name="rt_range")
        cmds.connectAttr(f"{rough}.outAlpha", f"{rng}.valueX")
        cmds.connectAttr(f"{rng}.outValueX", f"{phong}.cosinePower")

        _MaterialLanding(BlenderSceneImport().logger)._purge_orphans([phong])

        self.assertFalse(cmds.objExists(phong))
        self.assertFalse(cmds.objExists(rng), "the orphaned remap survived the purge")
        self.assertFalse(cmds.objExists(rough))

    def test_what_folds_the_occlusion_into_the_color_goes_too(self):
        """A material stated as a standardSurface and rebuilt as another shader left the
        multiply, and the images behind it (a delivered GLB of a production module)."""
        shader = cmds.shadingNode("standardSurface", asShader=True, name="rt_surface")
        over = cmds.shadingNode("multiplyDivide", asUtility=True, name="rt_over")
        color = cmds.shadingNode("file", asTexture=True, name="rt_color")
        cmds.connectAttr(f"{color}.outColor", f"{over}.input1")
        cmds.connectAttr(f"{over}.output", f"{shader}.baseColor")
        _MaterialLanding(BlenderSceneImport().logger)._purge_orphans([shader])
        self.assertEqual(cmds.ls("rt_*"), [])


class _StubbedImport(BlenderSceneImport):
    """Blender's run, Maya's import of what it made and GameShader stubbed; manifest apply is REAL."""

    calls = {}

    @classmethod
    def stand_in(cls, case) -> None:
        """Put the stub rebuild in the materials part's place for *case*'s run."""
        patch = mock.patch.object(_MaterialLanding, "_rebuild_material", staticmethod(cls._rebuild_material))
        patch.start()
        case.addCleanup(patch.stop)

    @staticmethod
    def _run_script(
        app_exe, script_text, *, artifact, timeout, env=None, on_output=None
    ):
        calls = _StubbedImport.calls
        calls["runs"] = calls.get("runs", 0) + 1
        with open(artifact, "wb") as fh:  # the Blender side "produces" the payload
            fh.write(b"//Maya ASCII 2025 scene\n")
        return ptk.ScriptRunResult(artifact, 0, "stub", 0.1, "stub.py")

    def _said(self, payload_path):
        """What a file of the scene would say: the test's own document."""
        return ptk.HandoffManifest.of(self.calls["manifest"])

    def require_blender(self):
        return "stub_blender"

    def _import_ma(self, ma_path, options=None):
        calls = _StubbedImport.calls
        calls["payload"] = ma_path
        calls["options"] = options
        return calls["import_result"]()

    @staticmethod
    def _rebuild_material(files, name, maps=None, shader_type="stingray", props=None, media_home=None):
        calls = _StubbedImport.calls
        if props:  # the values the entry states, by material
            calls.setdefault("values", {})[name] = props
        # ``maps`` and ``shader_type`` are recorded in the SAME tuple, not
        # parallel lists: the entry's stated maps are what let a texture whose
        # filename says no map type be rebuilt at all, and the shader type is
        # what the panel's Rebuild Shader choice actually controls. A signature
        # change at this seam fails only at RUNTIME (the applier's per-entry
        # except swallows it), so the call must be asserted whole.
        calls.setdefault("created", []).append((tuple(files), name, maps, shader_type))
        if name == calls.get("unclassified"):
            return None  # "nothing classified" -- keep the material that arrived
        # Cheap stand-in for the GameShader network: shader + SG, no textures.
        shader = cmds.shadingNode("standardSurface", asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        return sg


class TestApplySceneManifest(MayaTkTestCase):
    """The clock a document states (``_apply_scene_manifest``), and the one a USD stage or
    a ``.ma`` states itself (``SceneImport.stated_settings``)."""

    def setUp(self):
        super().setUp()
        self._unit = cmds.currentUnit(q=True, time=True)
        self.tmp = tempfile.mkdtemp(prefix="mtk_scene_manifest_")

    def tearDown(self):
        cmds.currentUnit(time=self._unit)
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def test_manifest_record_applied(self):
        manifest = os.path.join(self.tmp, "x.fbx.manifest.json")
        with open(manifest, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": ptk.HandoffManifest.VERSION,
                    "scene": {
                        "fps": 30.0,
                        "frame_start": 10,
                        "frame_end": 90,
                        "anim_start": 5,
                        "anim_end": 100,
                        "frame_current": 42,
                    },
                },
                fh,
            )
        got = BlenderSceneImport()._apply_scene_manifest(manifest)
        self.assertEqual(got["fps"], 30.0)
        self.assertEqual(cmds.currentUnit(q=True, time=True), "ntsc")
        q = lambda **k: cmds.playbackOptions(q=True, **k)  # noqa: E731
        self.assertEqual(
            (q(min=True), q(max=True), q(ast=True), q(aet=True)),
            (10.0, 90.0, 5.0, 100.0),
        )
        self.assertEqual(cmds.currentTime(q=True), 42.0)

    #: What :meth:`_timed` states.
    TIMED = {"fps": 30.0, "frame_start": 10.0, "frame_end": 90.0, "anim_start": 5.0, "anim_end": 100.0, "frame_current": 42.0, "linear_unit": "in", "angular_unit": None, "image_size": None, "color_management": None}

    def _timed(self):
        """A ``.ma`` that states its clock and its unit, with no document beside it to restate them."""
        scene = ptk.MaText.new(linear="centimeter", angle="degree", time="ntsc")
        scene.make("transform", "post")
        ptk.MaLanding(scene, {}).clock({key: value for key, value in self.TIMED.items() if key != "fps"})
        return scene.write(os.path.join(self.tmp, "timed.ma"))

    def test_a_ma_states_its_own_clock(self):
        self.assertEqual(SceneImport.stated_settings(self._timed()), self.TIMED)

    def test_a_sent_scene_brings_the_clock_its_file_states(self):
        """Maya takes a clock only from a file it opens: one it adds a ``.ma`` to takes the
        file's where it adopts, read of the file itself."""
        sent = self._timed()
        for adopts, want in ((False, ("cm", "film", 2.0, 20.0, 2.0, 20.0)), (True, ("in", "ntsc", 10.0, 90.0, 5.0, 100.0))):
            with self.subTest(adopts=adopts):
                cmds.file(new=True, force=True)
                cmds.currentUnit(time="film")
                cmds.playbackOptions(ast=2, aet=20, min=2, max=20)
                BlenderSceneImport().import_payload(sent, scene_settings=adopts)
                self.assertTrue(cmds.objExists("post"))
                q = lambda **k: cmds.playbackOptions(q=True, **k)  # noqa: E731
                units = cmds.currentUnit(q=True, linear=True), cmds.currentUnit(q=True, time=True)
                self.assertEqual((*units, q(min=True), q(max=True), q(ast=True), q(aet=True)), want)

    def test_missing_everything_is_a_silent_noop(self):
        self.assertEqual(BlenderSceneImport()._apply_scene_manifest(None), {})
        self.assertEqual(
            BlenderSceneImport()._apply_scene_manifest(os.path.join(self.tmp, "nope.json")),
            {},
        )

    def test_usd_stage_fallback(self):
        from mayatk.env_utils.usd import UsdUtils

        UsdUtils.load_plugin()
        cmds.currentUnit(time="ntsc")
        cmds.playbackOptions(ast=10, aet=90, min=10, max=90)
        cube = cmds.polyCube(name="clock_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", t=10, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=90, v=1)
        usd = os.path.join(self.tmp, "clock.usda")
        cmds.select(cube)
        cmds.mayaUSDExport(file=usd, selection=True, frameRange=(10, 90))
        cmds.file(new=True, force=True)
        cmds.currentUnit(time="film")
        got = SceneImport().adopt_clock(usd)  # a plain file's clock is the neutral importer's
        self.assertEqual(got.get("fps"), 30.0)
        self.assertEqual((got.get("anim_start"), got.get("anim_end")), (10.0, 90.0))
        self.assertEqual(cmds.currentUnit(q=True, time=True), "ntsc")
        self.assertEqual(cmds.playbackOptions(q=True, aet=True), 90.0)


class _ShotsCase(MayaTkTestCase):
    """Shot-store isolation for the tests that rebuild shots from a manifest."""

    def setUp(self):
        super().setUp()
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        ShotStore._auto_export_disabled = False
        self.tmp = tempfile.mkdtemp(prefix="mtk_shots_manifest_")

    def tearDown(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.disable_auto_export()
        ShotStore._auto_export_disabled = False
        ShotStore.clear_active()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    @staticmethod
    def _section(objects, keys=None):
        """A ``shots`` section as blendertk's producer writes it (Blender names)."""
        return {
            "version": 1,
            "store": {
                "shots": [
                    {
                        "shot_id": 0,
                        "name": "Intro",
                        "start": 1.0,
                        "end": 24.0,
                        "objects": list(objects),
                        "metadata": {},
                        "locked": False,
                        "description": "",
                    }
                ],
                "hidden_objects": [],
                "pinned_objects": [],
                "markers": [],
                "gap": 0.0,
                "locked_gaps": [],
                "scene_fps": 24.0,
                "snap_whole_frames": True,
            },
            "ledger": {"steps": {}, "keys": keys or {}},
        }

    def _manifest(self, data):
        path = os.path.join(self.tmp, "x.fbx.manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path


class TestApplySceneData(_ShotsCase):
    """``_apply_scene_data``: names as the file has them, scoped to
    the imported nodes, claims only where the receiving curve has a key -- and
    every other portable record through the same engine."""

    def test_a_name_maya_renamed_on_a_clash_still_resolves(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        # "Cube_001" arrives under its name; "Lamp" arrives clash-renamed: a
        # bystander named exactly "Lamp" was already in the scene (not imported).
        dotted = cmds.polyCube(name="Cube_001")[0]
        for f in (1, 24):
            cmds.setKeyframe(dotted, attribute="translateX", t=f, v=f)
        cmds.polyCube(name="Lamp")
        clash = cmds.polyCube(name="Lamp1")[0]
        path = self._manifest(
            {
                "version": ptk.HandoffManifest.VERSION,
                "shots": self._section(
                    ["Cube_001", "Lamp", "Ghost"],
                    keys={
                        "Cube_001": {"translateX": [[24.0, 0, "end"], [7.0, 0, "end"]]}
                    },
                ),
            }
        )
        BlenderSceneImport()._apply_scene_data(path, [dotted, clash])
        store = ShotStore.active()
        self.assertEqual(len(store.shots), 1)
        self.assertEqual(store.shots[0].objects, cmds.ls([dotted, clash], long=True))
        curve = cmds.listConnections(f"{dotted}.translateX", type="animCurve")[0]
        self.assertEqual(store.edit_ledger.key_times(curve), [24.0])

    def test_two_that_share_a_name_are_told_by_their_paths(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        # Two nodes the file keeps under one name, each under its own parent: what goes
        # with the file names each by its path there. The first parent arrives renamed
        # on a clash, the second under an import namespace.
        cmds.group(empty=True, name="first")  # a bystander, in the scene before the import
        first = cmds.group(empty=True, name="first1")
        cmds.namespace(add="came")
        second = cmds.group(empty=True, name="came:second")
        one = cmds.parent(cmds.polyCube(name="twin")[0], first)[0]
        two = cmds.parent(cmds.polyCube(name="came:twin")[0], second)[0]
        landed = cmds.ls([first, second, one, two], long=True)
        path = self._manifest(
            {
                "version": ptk.HandoffManifest.VERSION,
                "shots": self._section(["second|twin", "first|twin", "twin", "third|twin"]),
            }
        )
        BlenderSceneImport()._apply_scene_data(path, landed)
        store = ShotStore.active()
        self.assertEqual(len(store.shots), 1)
        self.assertEqual(store.shots[0].objects, [landed[3], landed[2]])  # a bare name two share is neither's

    def test_a_root_swaps_its_up_axis_channels_a_child_does_not(self):
        """The exporter puts ROOT objects through the Z-up -> Y-up crossing
        (measured on the pull): a Blender root's ``location[2]``
        claim names Maya's translateY; a child's names translateZ."""
        from mayatk.anim_utils.shots._shots import ShotStore

        root = cmds.polyCube(name="Root")[0]
        cmds.setKeyframe(root, attribute="translateY", t=24, v=1)
        child = cmds.polyCube(name="Child")[0]
        cmds.parent(child, root)
        child = cmds.ls("Root|Child", long=True)[0]
        cmds.setKeyframe(child, attribute="translateZ", t=24, v=1)
        path = self._manifest(
            {
                "version": ptk.HandoffManifest.VERSION,
                "shots": self._section(
                    ["Root", "Child"],
                    keys={
                        "Root": {"translateZ": [[24.0, 0, "end"]]},
                        "Child": {"translateZ": [[24.0, 0, "end"]]},
                    },
                ),
            }
        )
        BlenderSceneImport()._apply_scene_data(path, [root, child])
        led = ShotStore.active().edit_ledger
        root_ty = cmds.listConnections(f"{root}.translateY", type="animCurve")[0]
        child_tz = cmds.listConnections(f"{child}.translateZ", type="animCurve")[0]
        self.assertEqual(led.key_times(root_ty), [24.0])
        self.assertEqual(led.key_times(child_tz), [24.0])
        self.assertEqual(led.curves, {root_ty, child_tz})

    def test_an_emissive_group_lands_through_the_importer_spelling(self):
        """Every portable record rides the generic ``records`` section; its owner
        tags the copies the FBX brought as plain materials, and keys them."""
        from mayatk.mat_utils._mat_utils import MatUtils
        from mayatk.mat_utils.emissive_groups import EmissiveGroups

        dotted = cmds.polyCube(name="CubeFBXASC046001")[0]
        base = cmds.shadingNode("standardSurface", asShader=True, name="glowMat")
        copy = cmds.shadingNode("standardSurface", asShader=True, name="glowMat_glow")
        cmds.setAttr(f"{base}.emission", 2.0)
        MatUtils.assign_mat([dotted], base)
        MatUtils.assign_mat([f"{dotted}.f[0]", f"{dotted}.f[2]"], copy)
        path = self._manifest(
            {
                "version": ptk.HandoffManifest.VERSION,
                "records": {
                    ptk.SceneRecords.EMISSIVE_REGISTRY.key: {
                        "copies": {
                            "glowMat_glow": {
                                "group": "glow",
                                "base": "glowMat",
                                "strength": 2.0,
                                "keys": [[1.0, 0.0], [10.0, 2.0]],
                            }
                        }
                    }
                },
            }
        )
        ctx = BlenderSceneImport()._apply_scene_data(path, [dotted])
        self.assertEqual(EmissiveGroups.list_groups()["glow"]["faces"], 2, ctx.notes)
        self.assertTrue(EmissiveGroups.list_groups()["glow"]["keyed"])

class TestSceneImportShots(_ShotsCase):
    """import_scene rebuilds the conversion's shots, unless told not to."""

    def setUp(self):
        super().setUp()
        _StubbedImport.calls = {}
        _StubbedImport.stand_in(self)
        self.src = os.path.join(self.tmp, "with_shots.blend")
        with open(self.src, "wb") as f:
            f.write(b"BLENDER-v500")

    def tearDown(self):
        for stale in glob.glob(
            os.path.join(tempfile.gettempdir(), "blender_to_mtk_cache_*")
        ):
            os.remove(stale)
        super().tearDown()

    def _keyed_import(self):
        cube = cmds.polyCube(name="objS")[0]
        for f in (1, 24):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=f)
        return [cube]

    def test_shots_are_rebuilt_from_the_sidecar(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [],
            "shots": self._section(
                ["objS"], keys={"objS": {"translateX": [[24.0, 0, "end"]]}}
            ),
        }
        _StubbedImport.calls["import_result"] = self._keyed_import
        imported = _StubbedImport().import_scene(self.src, use_cache=False)
        store = ShotStore.active()
        self.assertEqual(
            [(s.name, s.objects) for s in store.shots],
            [("Intro", cmds.ls(imported, long=True))],
        )
        curve = cmds.listConnections("objS.translateX", type="animCurve")[0]
        self.assertEqual(store.edit_ledger.key_times(curve), [24.0])

    def test_the_caller_can_decline_the_shots(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [],
            "shots": self._section(["objS"]),
        }
        _StubbedImport.calls["import_result"] = self._keyed_import
        _StubbedImport().import_scene(self.src, use_cache=False, scene_data=False)
        self.assertEqual(ShotStore.active().shots, [])


class TestRestoreEmptyGroups(MayaTkTestCase):
    """Imported parent Empties (FBX nulls -> locators) become plain groups.

    Regression: every Blender Empty arrived as a locator, so a sent/pulled group
    hierarchy read as locators all the way down (live production report). Parent
    Empties are groups; childless ones stay locators (point markers).
    """

    def _locator(self, name, parent=None):
        transform = cmds.spaceLocator(name=name)[0]
        if parent:
            transform = cmds.parent(transform, parent)[0]
        return transform

    def test_parent_locators_become_groups_leaves_stay(self):
        grp = self._locator("grp")
        sub = self._locator("sub", grp)
        self._locator("leaf_marker", grp)
        cube = cmds.polyCube(name="cubeA")[0]
        cube = cmds.parent(cube, sub)[0]
        new_nodes = cmds.ls("grp", "sub", "leaf_marker", cube, dag=True, long=True)

        stripped = _FbxReader._restore_empty_groups(new_nodes)

        self.assertEqual(stripped, 2)
        self.assertEqual(cmds.listRelatives("grp", shapes=True), None)
        self.assertEqual(cmds.listRelatives("sub", shapes=True), None)
        self.assertEqual(
            cmds.nodeType((cmds.listRelatives("leaf_marker", shapes=True) or [""])[0]),
            "locator",
        )

    def test_out_of_scope_and_multi_shape_locators_untouched(self):
        # A pre-existing user locator outside new_nodes must never be touched...
        keep = self._locator("user_locator")
        cmds.parent(cmds.polyCube(name="kid")[0], keep)
        # ...nor a transform whose locator is not its only shape.
        multi = self._locator("multi")
        cmds.createNode("locator", name="multiShape2", parent=multi)
        cmds.parent(cmds.polyCube(name="kid2")[0], multi)

        stripped = _FbxReader._restore_empty_groups(
            cmds.ls("multi", dag=True, long=True)
        )

        self.assertEqual(stripped, 0)
        self.assertEqual(len(cmds.listRelatives(keep, shapes=True) or []), 1)
        self.assertEqual(len(cmds.listRelatives(multi, shapes=True) or []), 2)

    def test_an_fbx_blender_did_not_write_keeps_its_locators(self):
        """The repair undoes what Blender's FBX writer does. A locator made in another
        program, with what it holds, arrives as the locator it is, as Maya's own import
        brings it."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        marker = self._locator("marker")
        cmds.parent(cmds.polyCube(name="part")[0], marker)
        FbxUtils.load_plugin()
        store = ptk.TempArtifacts("mtk_fbx_locator_test", policy="scoped")
        self.addCleanup(store.cleanup)
        fbx = os.path.join(store.dir_path(), "authored.fbx")
        cmds.select(marker)
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        cmds.file(new=True, force=True)

        BlenderSceneImport().import_scene(fbx, scene_data=False)

        shapes = cmds.listRelatives("marker", shapes=True) or [""]
        self.assertEqual(cmds.nodeType(shapes[0]) if shapes[0] else None, "locator")

    def test_a_file_is_blenders_by_its_header(self):
        """The same file, its header naming Blender: the reader gives its groups back,
        whoever imports it (the neutral importer, with no step of the transfer)."""
        marker = self._locator("marker")
        cmds.parent(cmds.polyCube(name="part")[0], marker)
        _FbxReader.load_plugin()
        store = ptk.TempArtifacts("mtk_fbx_creator_test", policy="scoped")
        self.addCleanup(store.cleanup)
        fbx = os.path.join(store.dir_path(), "authored.fbx")
        cmds.select(marker)
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        self.assertNotIn("blender", ptk.FbxFile.load(fbx, raw_payloads=False).creator().lower())
        cmds.file(new=True, force=True)

        with mock.patch.object(ptk.FbxFile, "creator", return_value="Blender (stable FBX IO) - 5.1.0"):
            imported = SceneImport(log_level="WARNING").import_scene(fbx)

        self.assertIn("marker", [node.rsplit("|", 1)[-1] for node in imported])
        self.assertFalse(cmds.listRelatives("marker", shapes=True))


class TestRebuildMaterialShaderType(MayaTkTestCase):
    """_rebuild_material — the panel's shader choice, and its degradation path.

    The fallback fires only where the requested shader CANNOT be built (openPBR
    needs a recent Maya 2025+, Stingray needs the ShaderFX plugin) — i.e. exactly
    the installs this suite never runs on — so a stubbed engine is the only way
    to pin it. Without that, a silent regression here would surface as "the send
    ignored my shader choice" on someone else's machine.
    """

    class _Engine:
        """Stands in for GameShader: records requests, refuses non-default ones."""

        def __init__(self, refuse=("open_pbr", "stingray"), **_):
            self.refuse = refuse
            self.requested = []

        def create_network(self, files, name=None, **kwargs):
            wanted = kwargs.get("shader_type")
            self.requested.append(wanted)
            if wanted in self.refuse:
                raise RuntimeError(f"{wanted} node type unavailable")
            return cmds.shadingNode("standardSurface", asShader=True, name=name)

    def _run(self, engine, **kwargs):
        """Rebuild against the stubbed engine; *kwargs* omitted exercises the default."""
        from unittest import mock

        handle, color = tempfile.mkstemp(suffix="_Base_Color.png")
        os.close(handle)
        self.addCleanup(os.remove, color)
        with mock.patch("mayatk.mat_utils.game_shader.GameShader", return_value=engine):
            _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([color], "M_x", None, **kwargs)

    def test_requested_shader_type_reaches_the_engine(self):
        engine = self._Engine(refuse=())
        self._run(engine, shader_type="open_pbr")
        self.assertEqual(engine.requested, ["open_pbr"])

    def test_unavailable_shader_type_retries_as_standard_surface(self):
        engine = self._Engine()
        self._run(engine, shader_type="open_pbr")
        self.assertEqual(engine.requested, ["open_pbr", "standard_surface"])

    def test_standard_surface_failure_is_not_swallowed(self):
        """Only a SHADER-TYPE fallback is tolerated; the default failing is real."""
        engine = self._Engine(refuse=("standard_surface",))
        with self.assertRaises(RuntimeError):
            self._run(engine, shader_type="standard_surface")

    def test_default_is_the_game_shader(self):
        """Stingray by default: these hand-offs feed a game engine, and it is
        the only family that declares its texture slots, so its maps survive
        the trip back out instead of being re-guessed from filenames."""
        engine = self._Engine(refuse=())
        self._run(engine)
        self.assertEqual(engine.requested, ["stingray"])

    def test_unavailable_default_still_degrades_to_standard_surface(self):
        """A Maya without the ShaderFX plugin must not lose the material."""
        engine = self._Engine(refuse=("stingray",))
        self._run(engine)
        self.assertEqual(engine.requested, ["stingray", "standard_surface"])


class TestRebuildMaterialRescue(MayaTkTestCase):
    def test_a_rescued_normal_lands_on_the_slot_the_node_has(self):
        """The rescue gate read the DECLARED slot (openPBR ``geometryNormal``;
        Maya 2025's node has ``normalCamera``), so a product-named normal map was
        dropped. Fixed: 2026-10-04 (``resolve_live_slot``)."""
        from PIL import Image

        store = ptk.TempArtifacts("scene_import_rescue", policy="scoped")
        self.addCleanup(store.cleanup)
        path = os.path.join(store.dir_path(), "panel.png").replace("\\", "/")
        Image.new("RGB", (4, 4)).save(path)
        sg = _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material(
            [], "M_rescue", [{"channel": "normal", "file": path}], shader_type="open_pbr"
        )
        (shader,) = cmds.listConnections(f"{sg}.surfaceShader")
        if cmds.nodeType(shader) != "openPBRSurface":
            self.skipTest("openPBRSurface unavailable in this session")
        slot = next(
            a
            for a in ("geometryNormal", "normalCamera")
            if cmds.attributeQuery(a, node=shader, exists=True)
        )
        self.assertTrue(
            cmds.listConnections(f"{shader}.{slot}", source=True, destination=False)
        )

    def _image(self, name):
        from PIL import Image

        store = ptk.TempArtifacts("scene_import_stated", policy="scoped")
        self.addCleanup(store.cleanup)
        path = os.path.join(store.dir_path(), name).replace("\\", "/")
        Image.new("RGBA", (4, 4)).save(path)
        return path

    def _shader(self, sg):
        (shader,) = cmds.listConnections(f"{sg}.surfaceShader")
        return shader

    def _read_back(self, shader):
        from mayatk.mat_utils.mat_manifest import MatManifest

        return [
            dict(stated, file=stated["file"].replace("\\", "/"))
            for stated in MatManifest.reading(shader)["maps"]
        ]

    def test_stated_maps_alone_build_the_default_shader(self):
        """No file named for a map type, so the engine builds nothing by name:
        the stated maps go on a bare shader of the type asked for. The bare
        StingrayPBS was called with an argument it does not take, so the whole
        entry was skipped. Fixed: 2026-12-03."""
        path = self._image("crate.png")
        maps = [
            {"channel": "baseColor", "file": path},
            {"channel": "opacity", "file": path, "output": "a"},
        ]
        shader = self._shader(_MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_bare", maps))
        if cmds.nodeType(shader) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        self.assertEqual(self._read_back(shader), maps)  # the opacity is the color map's alpha, by its selector
        self.assertEqual(cmds.getAttr(f"{shader}.use_opacity_map"), 1)

    def test_no_file_to_place_by_name_is_no_error(self):
        """A material of stated maps or values alone has no file for the
        engine to place by name, so the engine is not asked to: it logged an
        ERROR for each such material before the bare shader was built."""
        from mayatk.mat_utils.game_shader import GameShader

        maps = [{"channel": "baseColor", "file": self._image("crate.png")}]
        for name, stated, props in (("M_maps", maps, None), ("M_values", None, {"metallic": 0.35})):
            with self.subTest(name), self.assertNoLogs(GameShader.logger, level=logging.ERROR):
                self.assertTrue(_MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], name, stated, props=props))

    def test_a_stated_component_and_an_inversion_are_built_with_nodes(self):
        path = self._image("pack.png")
        maps = [
            {"channel": "roughness", "file": path, "output": "a", "scale": -1.0, "bias": 1.0},
            {"channel": "metallic", "file": path, "output": "b"},
        ]
        shader = self._shader(
            _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_stated", maps, shader_type="standard_surface")
        )
        self.assertEqual(self._read_back(shader), maps)

    # -- values (2026-12-03) ----------------------------------------------------
    PROPS = {
        "base_color": [0.2, 0.4, 0.6],
        "base_weight": 0.75,
        "metallic": 0.35,
        "roughness": 0.45,
        "emission_color": [1.0, 0.5, 0.25],
        "emission_weight": 2.0,
        "opacity": 0.5,
        "specular_weight": 0.65,
        "coat_weight": 0.55,
        "coat_roughness": 0.12,
        "specular_ior": 1.33,
    }

    def _assert_values(self, got, want):
        self.assertEqual(sorted(got), sorted(want))
        for name, number in want.items():
            held = got[name]
            if name == "opacity":  # a color on one shader, a number on another
                held = ptk.MaterialFamilies.opacity_scalar(held)
            for a, b in zip(ptk.make_iterable(held), ptk.make_iterable(number)):
                self.assertAlmostEqual(a, b, delta=1e-6, msg=name)

    def _values(self, shader, names):
        from mayatk.mat_utils.mat_manifest import MatManifest

        props = MatManifest.reading(shader).get("props") or {}
        return {name: props[name] for name in names if name in props}

    def test_values_alone_build_the_shader_asked_for(self):
        """An entry of values and no image built nothing (``None``: "keeping
        the FBX-carried material"), so a flat material arrived as FBX's
        approximation of it. Fixed: 2026-12-03."""
        shader = self._shader(
            _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_flat", [], shader_type="standard_surface", props=self.PROPS)
        )
        self.assertEqual(cmds.nodeType(shader), "standardSurface")
        self._assert_values(self._values(shader, self.PROPS), self.PROPS)
        # A number makes nothing a cutout: thin walls are an opacity MAP's.
        self.assertFalse(cmds.getAttr(f"{shader}.thinWalled"))

    def test_values_alone_build_the_default_shader_with_what_its_graph_holds(self):
        shader = self._shader(_MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_flat_game", [], props=self.PROPS))
        if cmds.nodeType(shader) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        # It has no base weight (the color is the product), and an opacity
        # only on its transparent graph, which a value under 1 asks for.
        self._assert_values(
            self._values(shader, self.PROPS),
            {
                "base_color": [0.15, 0.3, 0.45],
                "metallic": 0.35,
                "roughness": 0.45,
                "emission_color": [1.0, 0.5, 0.25],
                "emission_weight": 2.0,
                "opacity": 0.5,
            },
        )

    def test_an_opaque_value_keeps_the_default_shaders_opaque_graph(self):
        from mayatk.mat_utils._mat_utils import MatUtils

        opaque = dict(self.PROPS, opacity=1.0)
        shader = self._shader(_MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_solid", [], props=opaque))
        if cmds.nodeType(shader) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        self.assertEqual(MatUtils.get_stingray_opacity_mode(shader), "none")

    def test_a_value_is_set_beside_a_map_never_over_it(self):
        path = self._image("crate.png")
        maps = [{"channel": "baseColor", "file": path}]
        shader = self._shader(
            _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material(
                [], "M_mapped", maps, shader_type="standard_surface", props=self.PROPS
            )
        )
        self.assertEqual(self._read_back(shader), maps)
        rest = {name: number for name, number in self.PROPS.items() if name != "base_color"}
        self._assert_values(self._values(shader, self.PROPS), rest)

    def test_a_value_is_set_beside_a_named_files_map_never_over_it(self):
        """A file placed by its name feeds the attribute the name says: the
        value the source held under an unwired image leaves it fed."""
        named = self._image("crate_Roughness.png")
        shader = self._shader(
            _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material(
                [named], "M_named", [], shader_type="standard_surface", props=self.PROPS
            )
        )
        self.assertTrue(cmds.listConnections(f"{shader}.specularRoughness", source=True, destination=False))
        self.assertAlmostEqual(cmds.getAttr(f"{shader}.metalness"), 0.35, places=6)

    def test_nothing_to_place_and_no_value_builds_nothing(self):
        self.assertIsNone(_MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_none", [], props={}))

    def test_a_map_the_shader_cannot_take_is_said_with_who_can(self):
        path = self._image("pack.png")
        maps = [{"channel": "roughness", "file": path, "output": "g"}]
        with self.assertLogs(si.BlenderSceneImport.logger, level=logging.WARNING) as caught:
            sg = _MaterialLanding(si.BlenderSceneImport.logger)._rebuild_material([], "M_refused", maps)
        if cmds.nodeType(self._shader(sg)) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        said = " ".join(caught.output)
        self.assertIn("M_refused: roughness:", said)
        self.assertIn("standardSurface", said)


class TestARebuiltMaterialKeepsItsNames(MayaTkTestCase):
    """A material rebuilt on another shader is built while the one it replaces still
    holds its nodes' names, so each new node got Maya's clash spelling of its own
    (``crate_rough_tex1``), as the material's did before ``_claim_material_name``:
    a round trip returned a renamed ``file``, ``place2dTexture`` and shading group.
    Added: 2026-12-20"""

    NAMES = {"image": "crate_rough_tex", "placement": "crate_tiled", "invert": "crate_flip"}

    def _arrived(self, path):
        """The material as a ``.ma`` brings it (``ptk.MaShading``): a standardSurface
        whose nodes have the names its entry states."""
        from mayatk.mat_utils.mat_manifest import MatManifest

        cube = cmds.polyCube(name="crate")[0]
        mat = cmds.shadingNode("standardSurface", asShader=True, name="M_crate")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="crate_set")
        cmds.connectAttr(f"{mat}.outColor", f"{group}.surfaceShader", force=True)
        stated = {"channel": "roughness", "file": path, "scale": -1.0, "bias": 1.0, "names": dict(self.NAMES)}
        self.assertEqual(MatManifest.wire(mat, [stated]), [])
        cmds.sets(cube, forceElement=group)
        return [cube, mat, group] + cmds.ls(*self.NAMES.values()), stated

    def test_each_node_and_the_group_come_back_under_the_names_stated(self):
        from mayatk.mat_utils.mat_manifest import MatManifest

        path = os.path.join(tempfile.gettempdir(), "mtk_named_crate.png").replace("\\", "/")
        with open(path, "wb") as fh:
            fh.write(b"png-bytes")
        self.addCleanup(os.remove, path)
        nodes, stated = self._arrived(path)
        entry = {"name": "M_crate", "family": "pbr", "maps": [stated], "group": "crate_set", "objects": ["crate"]}
        artifacts = ptk.TempArtifacts("mtk_named_rebuild", policy="scoped")
        self.addCleanup(artifacts.cleanup)
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, fh)
        _MaterialLanding(si.BlenderSceneImport.logger).rebuild(manifest_path, nodes, shader_type="open_pbr")
        shader = cmds.listConnections("crate_set.surfaceShader", source=True, destination=False)[0]
        self.assertEqual(shader, "M_crate")
        self.assertNotEqual(cmds.nodeType(shader), "standardSurface", "rebuilt on the shader asked for, or this test proves nothing")
        made = dict(zip(self.NAMES.values(), ("file", "place2dTexture", "reverse")), crate_set="shadingEngine")
        self.assertEqual({name: cmds.ls(f"{name}*", type=kind) for name, kind in made.items()}, {n: [n] for n in made})
        reading = MatManifest.reading(shader)
        self.assertEqual([m.get("names") for m in reading["maps"]], [self.NAMES])
        self.assertEqual(reading.get("group"), "crate_set")
        self.assertTrue(cmds.sets("crate_set", query=True), "and its faces still wear it")


class TestSceneImportOrchestration(MayaTkTestCase):
    """convert -> import -> manifest rebuild -> cleanup, against real nodes."""

    def setUp(self):
        super().setUp()
        _StubbedImport.calls = {}
        _StubbedImport.stand_in(self)
        self.src = os.path.join(tempfile.gettempdir(), "mtk_scene_import_src.blend")
        with open(self.src, "wb") as f:
            f.write(b"BLENDER-v500")
        self.tex = os.path.join(tempfile.gettempdir(), "mtk_scene_import_BaseColor.png")
        with open(self.tex, "wb") as f:
            f.write(b"png-bytes")

    def tearDown(self):
        for path in (self.src, self.tex):
            if os.path.exists(path):
                os.remove(path)
        for stale in glob.glob(
            os.path.join(tempfile.gettempdir(), "blender_to_mtk_cache_*")
        ):
            os.remove(stale)
        super().tearDown()

    def _build_imported_scene(self):
        """Real nodes mimicking what a ``.ma`` brings: a two-material cube (per-face
        split), an object of one material, and one that wears none of its own."""
        cube = cmds.polyCube(name="objA")[0]
        mat_a = cmds.shadingNode("phong", asShader=True, name="M_test")
        sg_a = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="M_testSG"
        )
        cmds.connectAttr(f"{mat_a}.outColor", f"{sg_a}.surfaceShader", force=True)
        mat_b = cmds.shadingNode("phong", asShader=True, name="M_keep")
        sg_b = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="M_keepSG"
        )
        cmds.connectAttr(f"{mat_b}.outColor", f"{sg_b}.surfaceShader", force=True)
        cmds.sets(f"{cube}.f[0:2]", forceElement=sg_a)
        cmds.sets(f"{cube}.f[3:5]", forceElement=sg_b)

        obj_b = cmds.polyCube(name="objB")[0]
        mat_r = cmds.shadingNode("phong", asShader=True, name="M_whole")
        sg_r = cmds.sets(
            renderable=True,
            noSurfaceShader=True,
            empty=True,
            name="M_wholeSG",
        )
        cmds.connectAttr(f"{mat_r}.outColor", f"{sg_r}.surfaceShader", force=True)
        cmds.sets(obj_b, forceElement=sg_r)

        obj_c = cmds.polyCube(name="objC")[0]
        return [cube, obj_b, obj_c, mat_a, sg_a, mat_b, sg_b, mat_r, sg_r]

    def test_full_orchestration(self):
        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [
                # Primary path: SG-level member transfer (per-face preserved).
                {
                    "name": "M_test",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objA"],
                },
                {
                    "name": "M_whole",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objB"],
                },
                # No material of that name came -> named warning, nothing touched.
                {
                    "name": "M_gone",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objC"],
                },
            ],
        }
        _StubbedImport.calls["import_result"] = self._build_imported_scene

        imported = _StubbedImport().import_scene(self.src, use_cache=False, shader_type="stingray")

        # Returns the transform subset (behavior parity with blendertk).
        self.assertEqual(sorted(imported), ["objA", "objB", "objC"])

        # Rebuilt from the on-disk file only for entries whose files exist.
        # Asserted WHOLE (files, name, maps, shader_type): the shader type must
        # reach the rebuilder, or the panel's choice is ignored.
        self.assertEqual(
            _StubbedImport.calls["created"],
            [
                ((), "M_test", [{"channel": "baseColor", "file": self.tex}], "stingray"),
                ((), "M_whole", [{"channel": "baseColor", "file": self.tex}], "stingray"),
            ],
        )

        # The swap: faces 0-2 moved to the rebuilt SG; faces 3-5 untouched.
        sg_new = "M_testSG1" if cmds.objExists("M_testSG1") else "M_testSG"
        members = cmds.sets(sg_new, query=True) or []
        self.assertTrue(any("f[0:2]" in m for m in members), members)
        keep_members = cmds.sets("M_keepSG", query=True) or []
        self.assertTrue(any("f[3:5]" in m for m in keep_members), keep_members)
        # The replaced phong (and its emptied SG) purged; the keeper stays.
        self.assertFalse(
            cmds.objExists("M_test") and cmds.nodeType("M_test") == "phong"
        )
        self.assertTrue(cmds.objExists("M_keep"))

        # Maya records renderable-set membership by SHAPE, not transform.
        members = cmds.sets("M_wholeSG", query=True) or []
        self.assertTrue(any(m.split("|")[-1].startswith("objB") for m in members), members)

        # Intermediate payload removed on success.
        self.assertFalse(os.path.exists(_StubbedImport.calls["payload"]))

    def _apply(self, document, prepare=None, **kwargs):
        """Apply *document* as a sidecar to the scene ``_build_imported_scene``
        makes (after *prepare*, where the test adds to it); the receiver's log lines."""
        nodes = self._build_imported_scene()
        if prepare:
            prepare()
        artifacts = ptk.TempArtifacts("mtk_entry_apply", policy="scoped")
        self.addCleanup(artifacts.cleanup)
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(document, fh)
        engine = _StubbedImport()
        with self.assertLogs(engine.logger, level=logging.INFO) as caught:
            engine.logger.info("Applying")  # a run may have nothing to say
            _MaterialLanding(engine.logger).rebuild(manifest_path, nodes, **kwargs)
        return caught.output

    def _files(self, *names):
        paths = []
        for name in names:
            path = os.path.join(tempfile.gettempdir(), name)
            with open(path, "wb") as fh:
                fh.write(b"png-bytes")
            self.addCleanup(os.remove, path)
            paths.append(path)
        return paths

    def test_a_readings_entry_is_placed_as_stated(self):
        """The entry a hand-off writes (``ptk.MaterialReading.entry``): each
        map is handed over as stated, whatever its file is named; a loose file
        named for a channel a stated map drives is left, and said; so is what
        the source's reader could not place."""
        silent, loose = self._files("mtk_entry_crate.png", "mtk_entry_Roughness.png")
        color = {"channel": "baseColor", "file": self.tex}
        stated = {"channel": "roughness", "file": silent, "output": "g"}
        said = self._apply(
            {
                "version": ptk.HandoffManifest.VERSION,
                "materials": [
                    {
                        "name": "M_test",
                        "family": "pbr",
                        "maps": [color, stated],
                        "files": [loose],
                        "objects": ["objA"],
                        "unread": ["emission: two images mixed into one channel"],
                    }
                ],
            },
            shader_type="stingray",
        )
        self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", [color, stated], "stingray")])
        log = "\n".join(said)
        self.assertIn(os.path.basename(loose), log)
        self.assertIn("emission: two images mixed into one channel", log)
        # The carrier's material is the entry's own name where it states no other.
        self.assertTrue(cmds.sets("M_testSG1" if cmds.objExists("M_testSG1") else "M_testSG", q=True))

    def test_every_route_keeps_every_key_unless_told_to_thin_them(self):
        """A transfer lands every key it carries; asked, a pull and a payload a person
        sends are thinned alike (mirror of blendertk's). 2026-12-18: thinned at
        "extremes" by default before."""
        from unittest import mock

        _StubbedImport.calls["manifest"] = {"version": ptk.HandoffManifest.VERSION}
        _StubbedImport.calls["import_result"] = self._build_imported_scene
        with mock.patch.object(SceneImport, "thin_keys") as reduce:
            _StubbedImport().import_scene(self.src, use_cache=False, cleanup=False)
            payload = _StubbedImport.calls["payload"]
            _StubbedImport().import_payload(payload)
            reduce.assert_not_called()
            _StubbedImport().import_scene(self.src, use_cache=False, reduce_keys="extremes")
            _StubbedImport().import_payload(payload, reduce_keys="extremes")
            self.assertEqual([call.args[1] for call in reduce.call_args_list], ["extremes"] * 2)
            _StubbedImport.calls["runs"] = 0
            with self.assertRaises(ValueError):
                _StubbedImport().import_scene(self.src, use_cache=False, reduce_keys="no-such-level")
            self.assertEqual(_StubbedImport.calls["runs"], 0, "said before anything ran")

    # -- values (2026-12-03) ----------------------------------------------------
    VALUES = {"base_color": [0.2, 0.4, 0.6], "metallic": 0.35, "roughness": 0.45}

    def test_an_entry_of_values_alone_is_rebuilt_and_warns_of_nothing(self):
        """A material that never had an image got the "no texture paths
        resolved ... may be packed into the file" warning, or (having no entry)
        was left as the carrier's. Its values are the material. Fixed: 2026-12-03."""
        engine_log = _StubbedImport().logger
        entry = {"name": "M_test", "family": "pbr", "props": self.VALUES, "maps": [], "objects": ["objA"]}
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", [], "stingray")])
        self.assertEqual(_StubbedImport.calls["values"], {"M_test": self.VALUES})
        log = "\n".join(said)
        self.assertNotIn("WARNING", log)
        self.assertIn("Rebuilt material M_test from its values", log)
        self.assertTrue(cmds.sets("M_testSG1" if cmds.objExists("M_testSG1") else "M_testSG", q=True))
        self.assertIsNotNone(engine_log)

    def test_an_entry_whose_images_cannot_be_placed_is_built_from_its_values_and_said(self):
        unread = ["baseColor: its image is not there to open (X:/gone/crate.png)"]
        entry = {
            "name": "M_test",
            "family": "pbr",
            "props": self.VALUES,
            "maps": [],
            "objects": ["objA"],
            "unread": unread,
        }
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", [], "stingray")])
        warned = "\n".join(line for line in said if line.startswith("WARNING"))
        self.assertIn("M_test", warned)
        self.assertIn("X:/gone/crate.png", warned)
        self.assertIn("its values", warned)

    def test_an_image_that_is_not_on_disk_is_named_all_the_same_and_said(self):
        """The material names the file its source's does, where it was left out and
        the person had nothing to relink. Fixed: 2026-12-07."""
        gone = [{"channel": "baseColor", "file": "X:/missing/crate.png"}]
        for props in ({}, self.VALUES):
            with self.subTest(values=bool(props)):
                _StubbedImport.calls.clear()
                cmds.file(new=True, force=True)
                entry = {"name": "M_test", "family": "pbr", "maps": gone, "objects": ["objA"], "props": props}
                said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
                self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", gone, "stingray")])
                warned = [line for line in said if line.startswith("WARNING")]
                self.assertEqual(len(warned), 1, warned)
                self.assertIn("X:/missing/crate.png", warned[0])
                self.assertIn("not on disk", warned[0])

    def test_a_lost_image_its_name_alone_places_is_named_too(self):
        """A packed image its stated read hides (a game shader's metal input reads
        it whole) is built as its name tells it, on disk or not; a name that tells
        nothing leaves the material untextured, as before."""
        pack = "X:/missing/crate_MSAO.png"
        entry = {
            "name": "M_test", "family": "pbr", "objects": ["objA"],
            "maps": [{"channel": "metallic", "file": pack}], "files": [],
        }
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="open_pbr")
        ((files, _name, maps, shader),) = _StubbedImport.calls["created"]
        self.assertEqual((files, shader), ((), "open_pbr"))
        self.assertEqual({m["file"] for m in maps}, {pack})
        self.assertIn(("metallic", "r"), {(m["channel"], m.get("output")) for m in maps})
        self.assertIn("not on disk", "\n".join(said))

    def test_a_chosen_shaders_engine_gets_the_files_that_are_there(self):
        """The engine opens what it prepares: a lost image is wired by its path
        beside what it made, never handed to it."""
        (there,) = self._files("crate_MSAO.png")
        lost = "X:/missing/crate_Emissive.png"
        entry = {
            "name": "M_test", "family": "pbr", "objects": ["objA"], "maps": [], "files": [there, lost],
        }
        self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        ((files, _name, maps, _shader),) = _StubbedImport.calls["created"]
        self.assertEqual([os.path.basename(f) for f in files], ["crate_MSAO.png"])
        self.assertEqual([(m["channel"], m["file"]) for m in maps], [("emission", lost)])

    def test_a_material_the_scene_drives_is_kept_as_it_arrived(self):
        """A rebuild replaces the material, and what drives it (a rig, keys) would end
        at the one replaced."""
        entry = {
            "name": "M_test", "family": "pbr", "maps": [{"channel": "baseColor", "file": self.tex}], "objects": ["objA"],
        }
        document = {"version": ptk.HandoffManifest.VERSION, "materials": [entry]}
        said = self._apply(document, prepare=lambda: cmds.setKeyframe("M_test", attribute="reflectivity", time=1, value=0.2))
        self.assertNotIn("created", _StubbedImport.calls)
        self.assertIn("M_test: the scene drives it", "\n".join(said))
        self.assertEqual(cmds.nodeType("M_test"), "phong")

    def test_a_shader_the_file_made_as_its_own_is_kept(self):
        """The file makes a Phong or a Lambert the shader it is; a rebuild made it another.
        Added: 2026-12-22"""
        entry = {
            "name": "M_test", "family": "pbr", "maps": [{"channel": "baseColor", "file": self.tex}], "objects": ["objA"],
            "shader_type": "phong",
        }
        document = {"version": ptk.HandoffManifest.VERSION, "materials": [entry]}
        said = self._apply(document)
        self.assertNotIn("created", _StubbedImport.calls)
        self.assertEqual(cmds.nodeType("M_test"), "phong")
        self.assertNotIn("M_test", "\n".join(line for line in said if "WARNING" in line))

    def test_a_shader_asked_for_replaces_the_one_that_arrived(self):
        entry = {
            "name": "M_test", "family": "pbr", "maps": [{"channel": "baseColor", "file": self.tex}], "objects": ["objA"],
            "shader_type": "phong",
        }
        self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        self.assertEqual(len(_StubbedImport.calls["created"]), 1)

    def test_an_entry_with_nothing_to_place_and_no_value_keeps_the_carriers_material(self):
        entry = {"name": "M_test", "family": "pbr", "maps": [], "objects": ["objA"]}
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        self.assertNotIn("created", _StubbedImport.calls)
        self.assertIn("no texture paths resolved", "\n".join(said))
        self.assertEqual(cmds.nodeType("M_test"), "phong")

    def test_values_cross_beside_the_maps_of_an_entry(self):
        entry = {
            "name": "M_test",
            "family": "pbr",
            "props": self.VALUES,
            "maps": [{"channel": "baseColor", "file": self.tex}],
            "objects": ["objA"],
        }
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", entry["maps"], "stingray")])
        self.assertEqual(_StubbedImport.calls["values"], {"M_test": self.VALUES})
        self.assertIn("Rebuilt material M_test from 1 file(s) and its values", "\n".join(said))

    def test_a_shader_that_builds_a_map_with_nodes_takes_it_as_stated_whatever_its_name(self):
        """On a surface shader a stated map is built from its image where it
        lives: the engine prepares (writes) nothing for a file because of its
        name, so a hop there and back names the same images. An occlusion,
        which such a shader has no input for, is multiplied into the base
        color from the packed file it is in."""
        packed, gloss = self._files("mtk_entry_ORM.png", "mtk_entry_Glossiness.png")
        color = {"channel": "baseColor", "file": self.tex}
        inverted = {"channel": "roughness", "file": gloss, "scale": -1.0, "bias": 1.0}
        entry = {"name": "M_test", "family": "pbr", "maps": [color, inverted], "objects": ["objA"]}
        self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="standard_surface")
        self.assertNotIn("created", _StubbedImport.calls)  # it arrived as one, its maps built so
        cmds.file(new=True, force=True)
        self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="open_pbr")
        self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", [color, inverted], "open_pbr")])
        # Stingray binds whole images, so its engine prepares the set: by name.
        _StubbedImport.calls.pop("created")
        cmds.file(new=True, force=True)
        self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="stingray")
        self.assertEqual(
            _StubbedImport.calls["created"], [((self.tex, gloss), "M_test", [], "stingray")]
        )
        _StubbedImport.calls.pop("created")
        cmds.file(new=True, force=True)
        occluded = dict(
            entry,
            maps=[
                color,
                {"channel": "ambientOcclusion", "file": packed, "output": "r"},
                {"channel": "roughness", "file": packed, "output": "g"},
                {"channel": "metallic", "file": packed, "output": "b"},
            ],
        )
        self._apply(
            {"version": ptk.HandoffManifest.VERSION, "materials": [occluded]}, shader_type="open_pbr"
        )
        self.assertEqual(_StubbedImport.calls["created"], [((), "M_test", occluded["maps"], "open_pbr")])

    def test_with_no_shader_chosen_a_material_stays_the_one_the_file_holds(self):
        """The file holds each material whole, so nothing is guessed from what its images are
        named: one is built again only where it stands for a game shader a file does not hold
        (``ptk.MaShaders.SOURCE``), as that one. Changed: 2026-12-22, from the shader its
        images fitted."""
        packed, metal = self._files("mtk_entry_MetallicSmoothness.png", "mtk_entry_Metallic.png")
        color = {"channel": "baseColor", "file": self.tex}
        whole = [color, {"channel": "metallic", "file": metal}]
        mixed = [color, {"channel": "roughness", "file": packed, "output": "a", "scale": -1.0, "bias": 1.0}]
        for stated, source, chosen, built in (
            (whole, None, {}, None),
            (mixed, None, {}, None),
            (whole, "phong", {}, None),
            (whole, "StingrayPBS", {}, "stingray"),
            (whole, None, {"shader_type": "stingray"}, "stingray"),
        ):
            with self.subTest(channels=[m["channel"] for m in stated], source=source, **chosen):
                _StubbedImport.calls.pop("created", None)
                cmds.file(new=True, force=True)
                entry = {"name": "M_test", "family": "pbr", "maps": stated, "objects": ["objA"], **({"shader_type": source} if source else {})}
                self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, **chosen)
                if built is None:
                    self.assertNotIn("created", _StubbedImport.calls)
                    self.assertEqual(cmds.nodeType("M_test"), "phong")
                    continue
                ((files, _name, wired, shader_type),) = _StubbedImport.calls["created"]
                self.assertEqual(shader_type, built)
                # Every image is one the entry names.
                self.assertEqual({m["file"] for m in stated}, {*files, *(m["file"] for m in wired)})

    def test_a_material_no_face_wears_never_takes_the_object(self):
        """A slot an object does not use arrives as a shading group with no
        member; its entry was then assigned to the whole object by name, in
        place of the material the faces wear. Fixed: 2026-12-07"""
        build = self._build_imported_scene

        def with_an_unused_slot():
            shader = cmds.shadingNode("phong", asShader=True, name="M_unused")
            group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="objASG1")
            cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader", force=True)
            return build() + [shader, group]

        self._build_imported_scene = with_an_unused_slot
        entries = [
            {"name": name, "family": "pbr", "maps": [{"channel": "baseColor", "file": self.tex}], "objects": ["objA"]}
            for name in ("M_test", "M_unused")
        ]
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": entries})
        worn = {
            cmds.listConnections(f"{group}.surfaceShader")[0]
            for group in cmds.ls(type="shadingEngine")
            if any(member.startswith("objA") for member in cmds.sets(group, query=True) or ())
        }
        self.assertEqual(worn, {"M_test", "M_keep"})
        self.assertEqual(cmds.ls("M_unused*", "objASG1"), [])
        self.assertNotIn("WARNING", "\n".join(said))
        self.assertIn("M_unused", "\n".join(said))

    def test_shader_type_choice_reaches_the_rebuilder(self):
        """The panel's Rebuild Shader choice must survive to GameShader.

        The default is asserted by ``test_full_orchestration``; this pins the
        NON-default, which is the half that silently no-ops if the applier drops
        the argument (the per-entry except would hide a signature mismatch).
        """
        nodes = self._build_imported_scene()
        artifacts = ptk.TempArtifacts("mtk_shader_choice", policy="scoped")
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": ptk.HandoffManifest.VERSION,
                    "materials": [
                        {
                            "name": "M_test",
                            "family": "pbr",
                            "maps": [],
                            "files": [self.tex],
                            "objects": ["objA"],
                        }
                    ],
                },
                fh,
            )
        try:
            _MaterialLanding(_StubbedImport().logger).rebuild(
                manifest_path, nodes, shader_type="open_pbr"
            )
        finally:
            artifacts.cleanup()

        self.assertEqual(
            [call[3] for call in _StubbedImport.calls.get("created", [])],
            ["open_pbr"],
        )

    def test_rebuilt_material_reclaims_the_source_name(self):
        """The rebuild must not leave the material renamed.

        The network is built while the FBX-carried material still OWNS the
        name, so Maya hands the rebuild "M_test1"; the FBX one is purged a
        moment later and the name is free again. Nothing reclaimed it, so every
        sent material landed suffixed ("MAT_PROPS_instruments1" -- live
        production report). For a Unity-bound asset the material name IS the
        binding, which makes a silent rename a destructive transfer, and the
        digit compounds on every re-send.
        """
        nodes = self._build_imported_scene()
        artifacts = ptk.TempArtifacts("mtk_rebuild_name", policy="scoped")
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": ptk.HandoffManifest.VERSION,
                    "materials": [
                        {
                            "name": "M_test",
                            "family": "pbr",
                            "maps": [],
                            "files": [self.tex],
                            "objects": ["objA"],
                        }
                    ],
                },
                fh,
            )
        try:
            _MaterialLanding(_StubbedImport().logger).rebuild(manifest_path, nodes, shader_type="stingray")
        finally:
            artifacts.cleanup()

        self.assertTrue(cmds.objExists("M_test"), cmds.ls(materials=True))
        # The REBUILT network under the original name, not the purged phong.
        self.assertEqual(cmds.nodeType("M_test"), "standardSurface")
        self.assertFalse(cmds.objExists("M_test1"), "clash suffix left behind")
        # The shading group follows its shader so the pair stays legible.
        self.assertTrue(cmds.objExists("M_testSG"), cmds.ls(type="shadingEngine"))
        self.assertFalse(cmds.objExists("M_testSG1"))

    def test_unclassified_entry_keeps_the_material_that_arrived(self):
        _StubbedImport.calls["unclassified"] = "M_test"
        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [
                {
                    "name": "M_test",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objA"],
                },
            ],
        }
        _StubbedImport.calls["import_result"] = self._build_imported_scene
        _StubbedImport().import_scene(self.src, use_cache=False)
        # _rebuild_material returned None -> the phong that arrived survives.
        self.assertTrue(cmds.objExists("M_test"))
        self.assertEqual(cmds.nodeType("M_test"), "phong")

    def test_suffix_match_never_steals_a_sibling_entry(self):
        """A clash-renamed match ("M_test" -> importer's "M_test1") must not
        also claim "M_test2" -- that name is ANOTHER entry's exact target."""
        cmds.shadingNode("phong", asShader=True, name="M_test")  # the scene's own: it holds the name

        def build():
            nodes = []
            for obj_name, mat_name in (("objA", "M_test1"), ("objD", "M_test2")):
                obj = cmds.polyCube(name=obj_name)[0]
                mat = cmds.shadingNode("phong", asShader=True, name=mat_name)
                sg = cmds.sets(
                    renderable=True,
                    noSurfaceShader=True,
                    empty=True,
                    name=f"{mat_name}SG",
                )
                cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
                cmds.sets(obj, forceElement=sg)
                nodes += [obj, mat, sg]
            return nodes

        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [
                # No exact SG match ("M_test1" only) -> suffix path, which must
                # skip "M_test2" (a sibling entry's exact target).
                {
                    "name": "M_test",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objA"],
                },
                {
                    "name": "M_test2",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objD"],
                },
            ],
        }
        _StubbedImport.calls["import_result"] = build
        eng = _StubbedImport()
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        eng.logger.addHandler(_Capture())
        eng.import_scene(self.src, use_cache=False, shader_type="stingray")

        def shape_of(sg_members):
            return {m.split("|")[-1] for m in sg_members}

        self.assertTrue(
            any(
                s.startswith("objA")
                for s in shape_of(cmds.sets("M_testSG", query=True) or [])
            ),
            "entry M_test should claim the clash-renamed M_test1",
        )
        self.assertTrue(
            any(
                s.startswith("objD")
                for s in shape_of(cmds.sets("M_test2SG", query=True) or [])
            ),
            "entry M_test2 keeps its own SG",
        )
        self.assertEqual(sum("into 1 shading group(s)" in m for m in records), 2, records)

    def test_suffix_match_never_steals_an_untextured_scene_material(self):
        """An UNTEXTURED .blend sibling ("M_test2", no manifest entry) must not
        be claimed by "M_test"'s clash-rename suffix match: the manifest's
        ``scene_materials`` list marks it as its own real material."""
        cmds.shadingNode("phong", asShader=True, name="M_test")  # the scene's own: it holds the name

        def build():
            nodes = []
            # M_test1 = the importer's clash-rename of textured "M_test";
            # M_test2 = an untextured sibling imported under its OWN name.
            for obj_name, mat_name in (("objA", "M_test1"), ("objD", "M_test2")):
                obj = cmds.polyCube(name=obj_name)[0]
                mat = cmds.shadingNode("phong", asShader=True, name=mat_name)
                sg = cmds.sets(
                    renderable=True,
                    noSurfaceShader=True,
                    empty=True,
                    name=f"{mat_name}SG",
                )
                cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
                cmds.sets(obj, forceElement=sg)
                nodes += [obj, mat, sg]
            return nodes

        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [
                {
                    "name": "M_test",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objA"],
                },
            ],
            # Untextured materials get no entry, but they ARE listed here.
            "scene_materials": ["M_test", "M_test2"],
        }
        _StubbedImport.calls["import_result"] = build
        _StubbedImport().import_scene(self.src, use_cache=False, shader_type="stingray")

        def shapes(sg):
            return {m.split("|")[-1] for m in (cmds.sets(sg, query=True) or [])}

        self.assertTrue(
            any(s.startswith("objA") for s in shapes("M_testSG")),
            "entry M_test should still claim the clash-renamed M_test1",
        )
        self.assertTrue(
            any(s.startswith("objD") for s in shapes("M_test2SG")),
            "untextured M_test2 must keep its own members — not be repainted "
            "with M_test's rebuilt textures",
        )
        self.assertTrue(
            cmds.objExists("M_test2") and cmds.nodeType("M_test2") == "phong",
            "the untextured sibling's FBX-carried material must survive",
        )

    def test_conversion_cache(self):
        _StubbedImport.calls["manifest"] = {"version": ptk.HandoffManifest.VERSION, "materials": []}
        _StubbedImport.calls["import_result"] = lambda: []

        _StubbedImport().import_scene(self.src)
        self.assertEqual(_StubbedImport.calls["runs"], 1)
        _StubbedImport().import_scene(self.src)
        self.assertEqual(
            _StubbedImport.calls["runs"],
            1,
            "second identical import must NOT relaunch Blender",
        )
        _StubbedImport().import_scene(self.src, use_cache=False)
        self.assertEqual(
            _StubbedImport.calls["runs"],
            2,
            "use_cache=False must force a fresh conversion",
        )

    def test_failure_keeps_the_payload(self):
        _StubbedImport.calls["manifest"] = {"version": ptk.HandoffManifest.VERSION, "materials": []}

        def boom():
            raise RuntimeError("import boom")

        _StubbedImport.calls["import_result"] = boom
        with self.assertRaises(RuntimeError):
            _StubbedImport().import_scene(self.src, use_cache=False)
        kept = _StubbedImport.calls["payload"]
        self.assertTrue(os.path.exists(kept), "the payload is kept on failure")
        os.remove(kept)

    def test_import_fbx_resets_sticky_plugin_state(self):
        """The FBX plugin's import options are global + sticky: whatever the
        user's last interactive import set (verified live: a poisoned mode
        persists across calls) silently shapes cmds.file imports. The importer
        must reset and pin mode to "add" — the factory default "merge" can
        retarget animation onto same-named pre-existing scene nodes."""
        import maya.mel as mel

        cube = cmds.polyCube(name="fbx_state_probe")[0]
        fbx = os.path.join(
            tempfile.gettempdir(), "mtk_scene_import_state_probe.fbx"
        ).replace("\\", "/")
        if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            cmds.loadPlugin("fbxmaya", quiet=True)
        cmds.select(cube)
        mel.eval(f'FBXExport -f "{fbx}" -s')
        try:
            mel.eval("FBXImportMode -v exmerge")  # poison: "update animation"
            new_nodes = SceneImport(log_level="WARNING").import_scene(fbx)
            self.assertEqual(mel.eval("FBXImportMode -q"), "add")
            self.assertTrue(new_nodes, "the import must ADD nodes")
        finally:
            os.remove(fbx)


class TestImportFbxImportsEveryTake(MayaTkTestCase):
    """The bridge's FBX import lands the WHOLE timeline of a pushed scene.

    A Blender push carries the scene's whole timeline as one stack and a
    windowed stack per shot after it (blendertk ``_split_animation_takes``,
    Maya's ``Take 001`` layout), and Maya plays the LAST take: a cube keyed
    1-100 with shots 1-30 / 50-70 reached the saved .ma as 21 keys, 50-70
    (measured 2026-10-10, real push). Every import of an FBX goes through
    ``FbxUtils.import_scene``, which picks the covering take. The layout is
    written here by Maya's own exporter.
    """

    KEYS = ((1, 0.0), (10, 5.0), (40, -3.0), (60, 8.0), (90, 2.0), (100, 10.0))
    SHOTS = (
        {"name": "early", "start": 1, "end": 30},
        {"name": "late", "start": 50, "end": 70},
    )

    def setUp(self):
        super().setUp()
        import maya.mel as mel

        from mayatk.env_utils.fbx_utils import FbxUtils

        self.fbx = FbxUtils
        FbxUtils.load_plugin()
        ascii_ = FbxUtils.export_flag("FBXExportInAscii")
        self.addCleanup(
            mel.eval, f"FBXExportInAscii -v {'true' if ascii_ else 'false'}"
        )
        mel.eval("FBXExportInAscii -v false")
        self.addCleanup(mel.eval, "FBXImportSetTake -ti -1")
        self.artifacts = ptk.TempArtifacts("scene_import_takes", policy="scoped")
        self.addCleanup(self.artifacts.cleanup)

    def _pushed(self):
        """``(path, {frame: source value})`` of a pushed-layout file."""
        cube = cmds.polyCube(name="PUSHED")[0]
        for t, v in self.KEYS:
            cmds.setKeyframe(f"{cube}.translateX", t=t, v=v)
        frames = [*range(1, 71), 90, 100]
        expected = {f: cmds.getAttr(f"{cube}.translateX", time=f) for f in frames}
        path = os.path.join(self.artifacts.dir_path(), "pushed.fbx")
        self.fbx.apply_takes(self.SHOTS)
        try:
            self.fbx.export(path, objects=[cube])
        finally:
            self.fbx.reset_takes()
        cmds.file(new=True, force=True)
        return path, expected

    def _assert_plays(self, expected):
        self.assertTrue(expected, "nothing sampled is no pass")
        wrong = {
            f: (v, cmds.getAttr("PUSHED.translateX", time=f))
            for f, v in expected.items()
            if abs(cmds.getAttr("PUSHED.translateX", time=f) - v) > 1e-3
        }
        self.assertEqual(wrong, {}, f"{len(wrong)} of {len(expected)} frames off")

    def test_a_pushed_scene_imports_its_whole_timeline(self):
        path, expected = self._pushed()

        SceneImport(log_level="WARNING").import_scene(path, reduce_keys=False)

        self._assert_plays(expected)

class TestConversionRoutes(unittest.TestCase):
    """A ``.blend`` crosses as an FBX and as nothing else: USD is a file Maya
    reads and writes, never a second road for the same scene (2026-12-15)."""

    def test_no_entry_point_takes_a_format(self):
        import inspect

        for fn in (
            BlenderSceneImport.import_scene,
            BlenderSceneImport.import_payload,
            BlenderSceneImport.bake_scene,
            BlenderSceneImport.render_script,
            BlenderSceneImport.convert,
        ):
            with self.subTest(fn=fn.__name__):
                self.assertNotIn("via", inspect.signature(fn).parameters)

    def test_bake_template_is_source_generalized(self):
        txt = _template_text(si._BAKE_TEMPLATE)
        self.assertIn("__" + "SRC_FILE" + "__", txt)
        self.assertNotIn("SRC_FBX", txt)

    def test_another_machine_s_blender_reads_it_where_one_is_named(self):
        """With no Blender here: the scene and blendertk go there, and what an image packed in it becomes comes home."""
        from mayatk.env_utils.reference_manager._reference_manager import ReferenceManager

        machines = {"desktop": {"programs": {"blender": "blender.exe"}}}
        with tempfile.TemporaryDirectory() as where, mock.patch.object(
            ptk.RemoteWorkspace, "hosts", return_value=machines
        ), mock.patch.object(ptk.SSHClient, "available", return_value=True):
            self.assertEqual(BlenderSceneImport.machines(), ["desktop"])
            ran = self._read_through(where, None, held=False, run_on="desktop", texture_dir=os.path.join(where, "tex"))
            app = ran["exe"]
            self.assertEqual((ran["by"], app.machine, app.name, list(app.packages)), ("blender", "desktop", "blender", ["blendertk", "pythontk"]))
            self.assertEqual([[os.path.basename(p) for p in held] for held in (app.reads, app.writes)], [["scene.blend"], ["tex"]])
            for name in ("bake_scene", "import_scene"):
                used = []
                with mock.patch.object(BlenderSceneImport, name, autospec=True, side_effect=lambda own, *a, **k: used.append((own.run_on, k))):
                    getattr(ReferenceManager, name)(ReferenceManager.__new__(ReferenceManager), "x.blend", run_on="desktop", rig_mode="rig")
                self.assertEqual(used, [("desktop", {"rig_mode": "rig"})])

    def _read_through(self, where, blender_path, held=True, run_on="", **options):
        """``(what ran the conversion, its script, its environment)`` for a .blend."""
        src = os.path.join(where, "scene.blend")
        with open(src, "wb") as fh:
            fh.write(b"BLENDER")
        ran = {}

        def runner(by):
            def run(exe, script, *, artifact, env=None, **_kwargs):
                ran.update(by=by, exe=exe, script=script, env=env)
                with open(artifact, "wb") as fh:
                    fh.write(b"fbx")
                return ptk.ScriptRunResult(artifact, 0, "", 0.1, "s.py")

            return staticmethod(run)

        for name in ("bpy", "numpy"):
            os.makedirs(os.path.join(where, name), exist_ok=True)
            if held:
                open(os.path.join(where, name, "__init__.py"), "w").close()
        module = ptk.ChildModule
        with mock.patch.multiple(
            BlenderSceneImport,
            _run_script=runner("blender"),
            _run_read_script=runner("maya"),
            toolkit=mock.Mock(roots=lambda: {"blendertk": "X:/pkgs", "pythontk": "X:/pkgs"}),
        ), mock.patch.object(
            type(bb.BlenderBridge.spec.app), "resolve", lambda _self: blender_path
        ), mock.patch.object(ptk, "ChildModule", lambda *a, **k: module(*a, at=where, **k)):
            engine = BlenderSceneImport()
            engine.run_on = run_on
            engine.convert(src, src + ".fbx", **options)
        return ran

    def test_an_installed_blender_reads_its_own_file(self):
        with tempfile.TemporaryDirectory() as where:
            ran = self._read_through(where, "X:/fake/blender.exe")
        self.assertEqual((ran["by"], ran["exe"]), ("blender", "X:/fake/blender.exe"))
        self.assertNotIn("'bpy'", ran["script"])

    def test_with_no_blender_mayas_python_reads_it_with_blenders_module(self):
        """Both applications were needed on one computer (Verified: 2026-12-16)."""
        theirs = os.path.join(os.environ.get("MAYA_LOCATION", "C:/Maya"), "resources", "config.ocio")
        with tempfile.TemporaryDirectory() as where, mock.patch.dict(os.environ, {"OCIO": theirs}):
            ran = self._read_through(where, None)
        self.assertEqual(ran["by"], "maya")
        for name in ("'bpy'", "'numpy'", "'blendertk'"):
            self.assertIn(name, ran["script"])
        self.assertNotIn("OCIO", ran["env"])

    def test_with_neither_the_error_names_the_download(self):
        with tempfile.TemporaryDirectory() as where:
            with self.assertRaises(FileNotFoundError) as caught:
                self._read_through(where, None, held=False)
        self.assertIn("module.fetch()", str(caught.exception))

    def test_convert_scrubs_the_ocio_handoff(self):
        """The conversion Blender is launched FROM Maya and inherits its env; an
        OCIO pointing inside Maya's install would override Blender's color
        management. The send path strips it via the spec helper -- so must the
        pull path, through the SAME helper rather than a second copy."""
        theirs = os.path.join(os.environ.get("MAYA_LOCATION", "C:/Maya"), "resources", "config.ocio")
        with mock.patch.dict(os.environ, {"OCIO": theirs}):
            self.assertNotIn("OCIO", BlenderSceneImport()._app_env())
            self.assertEqual(BlenderSceneImport()._app_env(), bb.BlenderBridge.spec.launch_env())


class TestSceneImportSurface(unittest.TestCase):
    """Public registration on the mtk root."""

    def test_registered(self):
        import mayatk as mtk

        self.assertIs(mtk.BlenderSceneImport, BlenderSceneImport)


class TestWhatAFileSays(MayaTkTestCase):
    """What every landing reads first, of the file itself. Added: 2026-12-16"""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="mtk_file_says_")
        self.path = os.path.join(self.tmp, "room.ma")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _payload(self, shaded=True):
        """A scene, *shaded*: of one plate that wears ``wall_a``."""
        cmds.file(new=True, force=True)
        plate = cmds.polyPlane(name="plate")[0]
        if shaded:
            shader = cmds.shadingNode("lambert", asShader=True, name="wall_a")
            cmds.select(plate)
            cmds.hyperShade(assign=shader)
        cmds.file(rename=self.path)
        cmds.file(save=True, type="mayaAscii")
        return self.path

    def test_its_materials_and_nothing_its_nodes_land_with(self):
        """What lands with the nodes (its clock, its lights) is not said again."""
        said = si.BlenderSceneImport._said(self._payload())
        self.assertIn("wall_a", [entry["name"] for entry in said["materials"]])
        self.assertFalse({"scene", "lights", "shots", "records"} & {*said})

    def test_a_note_of_a_newer_release_never_costs_the_scene(self):
        """The scene is the file's own, which any release reads. Changed: 2026-12-22, from an
        import refused."""
        path = self._payload()
        ptk.MaText.set_document(path, ptk.HandoffManifest.SPEC.key, {ptk.HandoffManifest.VERSION_KEY: 9999})
        with self.assertLogs(ptk.MaReading.logger, level="WARNING") as logged:
            said = si.BlenderSceneImport._said(path)
        self.assertIn("9999", "\n".join(logged.output))
        self.assertIn("wall_a", [entry["name"] for entry in said["materials"]])

    def test_a_scene_of_bare_nodes_has_nothing_to_say(self):
        said = si.BlenderSceneImport._said(self._payload(shaded=False))
        self.assertFalse(said.carries("shots") or said.carries("records"))


class TestPayloadSectionPlan(MayaTkTestCase):
    """``import_payload``'s scene sections are a declared plan, not a hand-run chain.

    The file's import is stubbed -- the point under test is which sections the
    plan admits, in what order, and how they are counted for progress -- so the
    steps run against an empty import and report without touching a real file.
    """

    def setUp(self):
        super().setUp()
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        self.tmp = tempfile.mkdtemp(prefix="mtk_payload_plan_")
        self.payload = os.path.join(self.tmp, "payload.ma")
        with open(self.payload, "wb") as fh:
            fh.write(b"//Maya ASCII 2025 scene\n")
        self.engine = si.BlenderSceneImport()
        self.engine._import_ma = lambda path, opts: []

    def tearDown(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _says(self, data):
        """Have the file say *data*, as its reader finds it there."""
        self.engine._said = lambda _path: ptk.HandoffManifest.of(data)

    def _reports(self, **kwargs):
        """What an import asked for nothing but its payload's sections reports."""
        asked = {"scene_settings": False, "reduce_keys": False, **kwargs}
        seen = []
        self.engine.import_payload(
            self.payload, progress=lambda d, t, m: seen.append((d, t, m)), **asked
        )
        return seen

    @staticmethod
    def _shots_section():
        return {"version": 2, "shots": [], "scene_fps": 24.0}

    def test_no_manifest_runs_only_the_files_own_steps(self):
        # A step a section admits (the materials) is not counted where no document
        # carries it; the carriers are settled after every import.
        seen = self._reports()
        self.assertEqual(
            [m for _, _, m in seen], ["Importing the scene", "Settling the records carriers", "Imported"]
        )
        self.assertEqual([(d, t) for d, t, _ in seen], [(0, 2), (1, 2), (2, 2)])

    def test_an_fbx_says_nothing_beside_its_nodes(self):
        """A transfer crosses as a ``.ma``, so a document beside an FBX is another tool's."""
        self.payload = os.path.join(self.tmp, "room.fbx")
        with open(self.payload, "wb") as fh:
            fh.write(b"stub")
        self._says({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})
        self.assertEqual(
            [m for _, _, m in self._reports()], ["Importing the FBX", "Settling the records carriers", "Imported"]
        )

    def test_a_carried_section_is_admitted_and_counted(self):
        self._says({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})
        seen = self._reports()
        # The shots section lands through the scene-data step (shots and every
        # other portable record, 2026-09-19), before the carriers are settled.
        self.assertEqual(
            [m for _, _, m in seen][-3:], ["Landing the scene data", "Settling the records carriers", "Imported"]
        )
        self.assertTrue(
            all(t == 3 for _, t, _ in seen),
            "the progress total must count the steps that will really run",
        )

    def test_an_absent_section_is_not_counted(self):
        self._says({"version": ptk.HandoffManifest.VERSION, "materials": []})
        seen = self._reports()
        self.assertTrue(all(t == 2 for _, t, _ in seen))

    def test_the_option_gate_drops_a_carried_section(self):
        self._says({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})
        self.assertIn(
            "Landing the scene data", [m for _, _, m in self._reports()]
        )  # the label this gate must remove -- a vacuous check otherwise
        labels = [m for _, _, m in self._reports(scene_data=False)]
        self.assertNotIn("Landing the scene data", labels)

    def test_the_clock_is_not_section_gated(self):
        """With no ``scene`` section the applier falls back to the payload's own
        time setup, so *scene_settings* alone must admit the step."""
        self._says({"version": ptk.HandoffManifest.VERSION, "materials": []})
        labels = [m for _, _, m in self._reports(scene_settings=True)]
        self.assertIn("Adopting the scene clock", labels)

    def test_sections_run_in_the_declared_order(self):
        # ``ptk.HandoffManifest.LANDING``, which blendertk's importer follows too:
        # the records name what came before them.
        self._says(
            {
                "version": ptk.HandoffManifest.VERSION,
                "shots": self._shots_section(),
            }
        )
        labels = [m for _, _, m in self._reports(scene_settings=True)]
        self.assertEqual(
            labels[1:],
            [
                "Adopting the scene clock",
                "Landing the scene data",
                "Settling the records carriers",
                "Imported",
            ],
        )

    def test_a_failed_section_is_logged_and_never_costs_the_import(self):
        self._says({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})

        def boom(*a, **k):
            raise RuntimeError("section blew up")

        self.engine._apply_scene_data = boom
        with self.assertLogs(self.engine.logger, level=logging.WARNING) as caught:
            self.engine.import_payload(self.payload)
        self.assertTrue(
            any("Landing the scene data failed" in m for m in caught.output),
            caught.output,
        )

    def test_a_note_of_another_release_never_costs_the_import(self):
        """The scene is the file's own, which any release reads: what its writer says beside
        it is left unread, and said. Changed: 2026-12-22, from an import refused."""
        ptk.HandoffManifest.build(version=ptk.HandoffManifest.VERSION + 1).write(self.payload)
        with self.assertLogs(ptk.MaReading.logger, level=logging.WARNING) as caught:
            seen = self._reports()
        self.assertEqual([m for _, _, m in seen][0], "Importing the scene")
        self.assertIn("left unread", "\n".join(caught.output))

class TestBlendRigLogicProbe(unittest.TestCase):
    """``scene_has_complex_animation`` reads a REAL ``.blend``'s block headers
    against its own DNA catalog -- the gate for the Reference Manager's
    Transfer-rig / Bake prompt, so a miss silently bakes a rig and a false hit
    asks a pointless question. Fixtures are written by the installed Blender
    (the bridge's own discovery), so every header layout and struct name is
    the real one; skipped where no Blender is installed."""

    _MAKE = r"""
import os, sys, bpy
out = sys.argv[sys.argv.index("--") + 1]
def fresh():
    bpy.ops.wm.read_factory_settings(use_empty=True)
def save(name, compress=False):
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(out, name), compress=compress)
fresh(); bpy.ops.mesh.primitive_cube_add(); c = bpy.context.object
c.keyframe_insert("location", frame=1); c.location.x = 5
c.keyframe_insert("location", frame=10)
save("keyed.blend")
fresh(); bpy.ops.mesh.primitive_cube_add(); c = bpy.context.object
bpy.ops.object.empty_add(); c.constraints.new("COPY_LOCATION").target = bpy.context.object
save("constraint.blend"); save("constraint_compressed.blend", compress=True)
fresh(); bpy.ops.mesh.primitive_cube_add()
bpy.context.object.driver_add("location", 0).driver.expression = "frame * 0.1"
save("driver.blend")
fresh(); bpy.ops.object.armature_add(); a = bpy.context.object
bpy.ops.object.mode_set(mode="EDIT")
b = a.data.edit_bones.new("b2"); b.head = (0, 0, 1); b.tail = (0, 0, 2)
b.parent = a.data.edit_bones[0]
bpy.ops.object.mode_set(mode="POSE")
a.pose.bones["b2"].constraints.new("IK").chain_count = 2
bpy.ops.object.mode_set(mode="OBJECT")
save("pose_ik.blend")
"""

    @classmethod
    def setUpClass(cls):
        import subprocess

        blender = BlenderSceneImport().blender_path
        if not blender or not os.path.isfile(blender):
            raise unittest.SkipTest("no Blender installed to write .blend fixtures")
        cls._store = ptk.TempArtifacts("blend_rig_probe", policy="scoped")
        cls.dir = cls._store.dir_path()
        script = os.path.join(cls.dir, "make.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(cls._MAKE)
        subprocess.run(
            [blender, "-b", "--factory-startup", "--python", script, "--", cls.dir],
            check=True,
            capture_output=True,
            timeout=300,
        )

    @classmethod
    def tearDownClass(cls):
        cls._store.cleanup()

    def _path(self, name):
        path = os.path.join(self.dir, name)
        self.assertTrue(os.path.isfile(path), f"Blender did not write {name}")
        return path

    def test_rig_logic_is_detected(self):
        for name in ("constraint.blend", "driver.blend", "pose_ik.blend"):
            self.assertTrue(
                BlenderSceneImport.scene_has_complex_animation(self._path(name)), name
            )

    def test_plain_keys_are_not_rig_logic(self):
        """Keys bake exactly: asking rig-vs-bake about them would be noise."""
        path = self._path("keyed.blend")
        self.assertFalse(BlenderSceneImport.scene_has_complex_animation(path))
        # ...and the False is a real read, not a parse failure passing as "none".
        structs = ptk.BlendFile.block_structs(path)
        self.assertTrue({"Object", "Mesh", "FCurve"} <= structs, structs)

    def test_gzip_wrapped_blend_reads_like_the_raw_one(self):
        """Blender <= 2.9 compressed with gzip; the stdlib undoes it."""
        import gzip

        raw = self._path("constraint.blend")
        wrapped = os.path.join(self.dir, "gz.blend")
        with open(raw, "rb") as src, gzip.open(wrapped, "wb") as dst:
            shutil.copyfileobj(src, dst)
        self.assertEqual(
            ptk.BlendFile.block_structs(wrapped),
            ptk.BlendFile.block_structs(raw),
        )

    def test_unreadable_compression_asks_rather_than_guesses(self):
        """zstd needs Python 3.14's ``compression.zstd``; where it is missing
        the scene counts as rigged -- one extra question, never a silent bake."""
        path = self._path("constraint_compressed.blend")
        self.assertTrue(BlenderSceneImport.scene_has_complex_animation(path))

    def test_non_blend_and_missing_paths_are_not_probed(self):
        self.assertFalse(
            BlenderSceneImport.scene_has_complex_animation(
                os.path.join(self.dir, "missing.blend")
            )
        )
        self.assertFalse(BlenderSceneImport.scene_has_complex_animation(__file__))


class TestUsdFastPathConform(MayaTkTestCase):
    """A foreign USD through the import's native fast path lands at size and
    upright in ANY working unit, and the import names its nodes where they land.

    mayaUsd writes every distance in Maya's INTERNAL unit, the centimetre,
    whatever unit the scene works in -- in its own words, "All distance values
    will be imported in Maya's internal distance unit" (mayaUsd 0.30) -- so the
    conform is read against that, never against the unit the scene displays:
    read against the working unit, a Maya-shaped cm layer would shrink 100x in a
    metre scene and a metre layer stay 100x small there. The group's rotate goes
    through ``setAttr``, which reads the working ANGULAR unit. And the conform
    re-parents the imported roots, so the DAG paths the import captured before
    it no longer name them after.
    """

    def setUp(self):
        super().setUp()
        from mayatk.env_utils.usd import UsdUtils

        UsdUtils.load_plugin()
        self._store = ptk.TempArtifacts("mtk_usd_conform_test", policy="scoped")
        self.addCleanup(self._store.cleanup)
        self.root = self._store.dir_path()
        # The next test's scene reset takes the working units from the
        # preferences; put back what this test found either way.
        self.addCleanup(
            cmds.currentUnit,
            linear=cmds.currentUnit(query=True, linear=True),
            angle=cmds.currentUnit(query=True, angle=True),
        )

    def _box_stage(self, name, metres_per_unit, up_axis):
        """A 0.2 x 0.2 x 1 m box standing on its stage's *up_axis* (``"Y"`` /
        ``"Z"``), written in the stage's own unit; its path."""
        from pxr import Gf, Usd, UsdGeom

        path = os.path.join(self.root, f"{name}.usda")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageMetersPerUnit(stage, metres_per_unit)
        UsdGeom.SetStageUpAxis(
            stage, UsdGeom.Tokens.z if up_axis == "Z" else UsdGeom.Tokens.y
        )
        half, height = 0.1 / metres_per_unit, 1.0 / metres_per_unit
        corners = [(-half, -half), (half, -half), (half, half), (-half, half)]
        points = [
            Gf.Vec3f(a, b, h) if up_axis == "Z" else Gf.Vec3f(a, h, b)
            for h in (0.0, height)
            for a, b in corners
        ]
        mesh = UsdGeom.Mesh.Define(stage, f"/{name}")
        mesh.CreatePointsAttr(points)
        mesh.CreateFaceVertexCountsAttr([4] * 6)
        mesh.CreateFaceVertexIndicesAttr(
            [0, 3, 2, 1, 4, 5, 6, 7, 0, 1, 5, 4, 1, 2, 6, 5, 2, 3, 7, 6, 3, 0, 4, 7]
        )
        stage.SetDefaultPrim(mesh.GetPrim())
        stage.GetRootLayer().Save()
        return path

    @staticmethod
    def _world_box(name):
        """*name*'s world bounds, in the scene's working unit."""
        box = cmds.exactWorldBoundingBox(cmds.ls(name, long=True))
        return [round(v, 3) for v in box]

    def test_the_conform_is_read_against_the_internal_centimetre(self):
        from mayatk.env_utils.usd import UsdUtils

        metre = self._box_stage("tall", 1.0, "Z")
        maya_shaped = self._box_stage("crate", 0.01, "Y")
        for unit in ("cm", "m", "mm"):
            cmds.currentUnit(linear=unit)
            self.assertEqual(UsdUtils.stage_conform(metre), (100.0, -90.0), unit)
            self.assertIsNone(UsdUtils.stage_conform(maya_shaped), unit)

    def test_a_metre_z_up_layer_lands_at_size_in_a_metre_scene(self):
        cmds.currentUnit(linear="m")
        BlenderSceneImport().import_scene(self._box_stage("tall", 1.0, "Z"))
        # 1 m tall, standing on Y -- in the metres this scene works in.
        self.assertEqual(self._world_box("tall"), [-0.1, 0.0, -0.1, 0.1, 1.0, 0.1])

    def test_a_maya_shaped_layer_is_left_as_written_in_a_metre_scene(self):
        """cm / Y up: what mayaUsd writes, and what the bridge writes for Maya."""
        cmds.currentUnit(linear="m")
        BlenderSceneImport().import_scene(self._box_stage("crate", 0.01, "Y"))
        self.assertFalse(cmds.ls("*_conform"), "a cm layer was rescaled")
        self.assertEqual(self._world_box("crate"), [-0.1, 0.0, -0.1, 0.1, 1.0, 0.1])

    def test_the_up_axis_turn_holds_in_a_radian_scene(self):
        cmds.currentUnit(angle="rad")
        BlenderSceneImport().import_scene(self._box_stage("tall", 1.0, "Z"))
        self.assertEqual(
            self._world_box("tall"), [-10.0, 0.0, -10.0, 10.0, 100.0, 10.0]
        )

    def test_the_import_returns_its_nodes_where_they_landed(self):
        """The list the import returns -- and every "Imported N object(s)" count
        built on it -- follows the conformed roots under their group."""
        imported = BlenderSceneImport().import_scene(self._box_stage("tall", 1.0, "Z"))
        self.assertIn("tall", [node.rsplit("|", 1)[-1] for node in imported])
        self.assertIn("tall_conform", imported)
        self.assertTrue(all(cmds.objExists(node) for node in imported), imported)


class TestAnFbx(MayaTkTestCase):
    """An ``.fbx`` lands as a pull does, with no Blender looked for. Added: 2026-12-16"""

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("mtk_fbx_file", policy="scoped")
        self.addCleanup(store.cleanup)
        self.home = store.dir_path()
        cmds.file(new=True, force=True)

    def test_it_lands_as_a_pull_does_with_no_blender(self):
        from mayatk.env_utils.fbx_utils import FbxUtils

        cube, src = cmds.polyCube(name="crate")[0], os.path.join(self.home, "room.fbx")
        cmds.setKeyframe(f"{cube}.translateX", time=1, value=0)
        cmds.setKeyframe(f"{cube}.translateX", time=30, value=5)
        FbxUtils.export(src, objects=[cube], selection_only=True)
        cmds.file(new=True, force=True)
        engine = BlenderSceneImport()
        with mock.patch.object(engine, "convert", side_effect=AssertionError("Blender was asked for")):
            imported = engine.import_scene(src)
        self.assertIn("crate", [node.rsplit("|", 1)[-1] for node in imported])
        self.assertEqual(cmds.keyframe("crate.translateX", query=True, valueChange=True)[-1], 5.0)
        self.assertTrue(os.path.isfile(src), "a person's file is read and stays")

    def test_one_that_is_not_there_says_so(self):
        with self.assertRaises(FileNotFoundError):
            BlenderSceneImport().import_scene(os.path.join(self.home, "gone.fbx"))


def _triangle_glb(path):
    """A one-triangle .glb: node "Tri" 1 m up, one untextured material."""
    positions = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    indices = struct.pack("<3H", 0, 1, 2) + b"\x00\x00"
    blob = positions + indices
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "Tri", "mesh": 0, "translation": [0, 1, 0]}],
        "meshes": [
            {
                "name": "TriMesh",
                "primitives": [
                    {"attributes": {"POSITION": 0}, "indices": 1, "material": 0}
                ],
            }
        ],
        "materials": [{"name": "Flat"}],
        "buffers": [{"byteLength": len(blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(positions)},
            {"buffer": 0, "byteOffset": len(positions), "byteLength": 6},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [1, 1, 0],
            },
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
    }
    payload = json.dumps(gltf).encode("utf-8")
    payload += b" " * ((4 - len(payload) % 4) % 4)
    rest = struct.pack("<I4s", len(blob), b"BIN\x00") + blob
    with open(path, "wb") as fh:
        fh.write(struct.pack("<4sII", b"glTF", 2, 20 + len(payload) + len(rest)))
        fh.write(struct.pack("<I4s", len(payload), b"JSON") + payload)
        fh.write(rest)
    return path


def _told_gltf(path, clips=("Near", "Far")):
    """A .gltf with what a triangle alone does not test: a spot light 1 m up, turned to
    look along X, with a mesh 2 m down its aim; a map on the mesh's second UV set; and
    *clips* that move one node each its own way (1 m, 3 m, 5 m ...)."""
    import base64

    numbers, views, accessors = b"", [], []

    def held(rows, kind, component="f"):
        nonlocal numbers
        flat = [value for row in rows for value in (row if isinstance(row, (list, tuple)) else [row])]
        data = struct.pack(f"<{len(flat)}{component}", *flat)
        views.append({"buffer": 0, "byteOffset": len(numbers), "byteLength": len(data)})
        numbers += data + b"\x00" * (-len(data) % 4)
        stated = {"bufferView": len(views) - 1, "componentType": {"f": 5126, "H": 5123}[component]}
        if kind == "VEC3":
            stated.update(min=[min(c) for c in zip(*rows)], max=[max(c) for c in zip(*rows)])
        elif kind == "SCALAR":
            stated.update(min=[min(rows)], max=[max(rows)])
        accessors.append(dict(stated, count=len(rows), type=kind))
        return len(accessors) - 1

    red = ptk.ImgUtils.encode_png(bytes((255, 0, 0)), 1, 1, channels=3)
    half = 0.5**0.5
    mesh = {
        "attributes": {
            "POSITION": held([(0, 0, 0), (1, 0, 0), (0, 1, 0)], "VEC3"),
            "TEXCOORD_0": held([(0, 0), (1, 0), (0, 1)], "VEC2"),
            "TEXCOORD_1": held([(0, 0), (0.5, 0), (0, 0.5)], "VEC2"),
        },
        "indices": held([0, 1, 2], "SCALAR", "H"),
        "material": 0,
    }
    seconds = held([0.0, 1.0], "SCALAR")

    def clip(name, far):
        sampler = {"input": seconds, "output": held([(0, 0, 0), (far, 0, 0)], "VEC3"), "interpolation": "LINEAR"}
        channel = {"sampler": 0, "target": {"node": 2, "path": "translation"}}
        return {"name": name, "samplers": [sampler], "channels": [channel]}

    gltf = {
        "asset": {"version": "2.0"},
        "extensionsUsed": ["KHR_lights_punctual"],
        "extensions": {"KHR_lights_punctual": {"lights": [{"type": "spot", "intensity": 10.0, "name": "Beam"}]}},
        "scenes": [{"nodes": [0, 2]}],
        "nodes": [
            {"name": "Lamp", "translation": [0, 1, 0], "rotation": [0, -half, 0, half], "children": [1],
             "extensions": {"KHR_lights_punctual": {"light": 0}}},
            {"name": "Shade", "mesh": 0, "translation": [0, 0, -2]},
            {"name": "Box", "mesh": 0},
        ],
        "meshes": [{"name": "Tri", "primitives": [mesh]}],
        "materials": [{"name": "Painted", "pbrMetallicRoughness": {"baseColorTexture": {"index": 0, "texCoord": 1}}}],
        "textures": [{"source": 0}],
        "images": [{"name": "paint", "uri": "data:image/png;base64," + base64.b64encode(red).decode()}],
        "animations": [clip(name, 1 + 2 * k) for k, name in enumerate(clips)],
        "bufferViews": views,
        "accessors": accessors,
    }
    gltf["buffers"] = [{"byteLength": len(numbers), "uri": "data:application/octet-stream;base64," + base64.b64encode(numbers).decode()}]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(gltf, fh)
    return path


class _NoBlender(BlenderSceneImport):
    """An engine on a machine with no Blender install."""

    @property
    def blender_path(self):
        return None


class _BlenderInstalled(BlenderSceneImport):
    """An engine on a machine WITH a Blender install that records each look for
    it (``blender_path``) and each start of it (``convert``) in ``reached``."""

    def __init__(self):
        self.reached = []
        super().__init__(blender_path="X:/fake/blender.exe")

    @property
    def blender_path(self):
        self.reached.append("looked")
        return self._blender_path

    def convert(self, *_, **__):
        self.reached.append("started")
        raise RuntimeError("Blender refused the file")


class TestGltfWithoutBlender(unittest.TestCase):
    """A glTF reaches Maya through the built-in converter alone, whatever is
    installed: a Maya operation never relies on a Blender install.

    REGRESSION (2026-10-09): Blender was the ONLY route, so a machine without it
    could not import a .glb at all, and Blender 5.1 refuses every KTX2
    deliverable ("Extension KHR_texture_basisu is not available on this addon
    version") -- the import failed with a 1 200 character message box.
    REGRESSION (2026-12-09): Blender stayed preferred where installed, so the
    result depended on the install; ``ptk.MeshConvert.gltf_to_ma`` is now the
    one way in.
    """

    def setUp(self):
        self.temp = ptk.TempArtifacts("mtk_gltf_conversion", policy="scoped")
        self.addCleanup(self.temp.cleanup)
        self.glb = _triangle_glb(self.temp.path(extension=".glb"))
        self.payload = []

    def _route(self, engine, **kw):
        """Run import_scene with the conversion and the import stubbed;
        return the extension of the payload that was imported."""
        made = self.temp.path(extension=".ma")
        open(made, "wb").close()
        result = ptk.CachedArtifact.Result(made, True, None)
        engine._cached_gltf_conversion = lambda src, **_: (
            self.payload.append(src) or result
        )

        def imported(path, **_):
            self.landed = os.path.splitext(path)[1]
            return ["|Tri"]

        engine.import_payload = imported
        engine.import_scene(self.glb, scene_settings=False, **kw)
        return self.landed

    def test_no_blender_converts_with_the_built_in_converter(self):
        self.assertEqual(self._route(_NoBlender()), ".ma")
        self.assertEqual(self.payload, [os.path.abspath(self.glb)])

    def test_an_installed_blender_is_never_looked_for_or_started(self):
        """REGRESSION (2026-12-09): with Blender installed a glTF went through it,
        so what a Maya import made depended on whether Blender was installed.
        The built-in converter is the one way in."""
        engine = _BlenderInstalled()
        self.assertEqual(self._route(engine), ".ma")
        self.assertEqual(self.payload, [os.path.abspath(self.glb)])
        self.assertEqual(engine.reached, [])

    def test_a_blend_failure_is_raised_as_it_is(self):
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        blend = self.temp.path(extension=".blend")
        open(blend, "wb").close()

        def refused(*_, **__):
            raise RuntimeError("broken scene")

        engine._cached_conversion = refused
        engine._cached_gltf_conversion = lambda *a, **k: self.fail("a glTF route")
        with self.assertRaisesRegex(RuntimeError, "broken scene"):
            engine.import_scene(blend, scene_settings=False)

    def test_a_converter_failure_is_raised_as_it_is(self):
        engine = _BlenderInstalled()

        def failed(*_, **__):
            raise ValueError("converter-reason")

        engine._cached_gltf_conversion = failed
        with self.assertRaisesRegex(ValueError, "converter-reason"):
            engine.import_scene(self.glb, scene_settings=False)
        self.assertEqual(engine.reached, [])

    def test_a_failed_run_reports_one_line(self):
        """Each stage's: the conversion in Blender and the bake in Maya."""
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        engine.require_blender = engine.require_mayapy = lambda: "app"

        def failed(*_, **__):
            error = RuntimeError("app did not produce ... Output tail:\n" + "x" * 900)
            error.output, error.returncode = "x" * 900, 1
            error.summary = "[Errno 28] No space left on device"
            error.script_path = "s.py"
            raise error

        engine._run_script = engine._run_bake_script = failed
        folder = tempfile.mkdtemp(prefix="one_line_")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for name, run, said in (
            ("asset.blend", engine.convert, "asset.blend could not be read by Blender"),
            ("asset.fbx", engine.bake, "Maya could not convert asset.fbx"),
        ):
            with self.subTest(stage=said):
                src = os.path.join(folder, name)
                open(src, "wb").close()
                with self.assertRaises(RuntimeError) as ctx:
                    run(src, src + ".out")
                self.assertEqual(
                    str(ctx.exception), said + ": [Errno 28] No space left on device"
                )
                self.assertEqual(ctx.exception.script_path, "s.py")

    def test_a_stub_failure_is_raised_as_it_is(self):
        """An error that is not the runner's passes through -- never chained to
        itself as its own cause."""
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")

        def fail(*_, **__):
            raise RuntimeError("stub")

        engine._run_script = fail
        blend = self.temp.path(extension=".blend")  # Blender converts a scene alone
        with open(blend, "wb") as fh:
            fh.write(b"BLENDER")
        with self.assertRaises(RuntimeError) as ctx:
            engine.convert(blend, self.temp.path(extension=".fbx"))
        self.assertEqual(str(ctx.exception), "stub")
        self.assertIsNot(ctx.exception.__cause__, ctx.exception)

class TestGltfFallbackImportsInMaya(MayaTkTestCase):
    """The built-in converter's payload through the REAL importer and manifest
    replay: what every Maya gets for a .glb (verified 2026-10-09 on
    a production KTX2 assembly and a skinned, animated rig as well)."""

    def test_a_glb_lands_without_blender(self):
        temp = ptk.TempArtifacts("mtk_gltf_conversion_live", policy="scoped")
        self.addCleanup(temp.cleanup)
        glb = _triangle_glb(temp.path(extension=".glb"))
        imported = _NoBlender().import_scene(glb, use_cache=False, scene_settings=False)
        tri = [n for n in imported if n.rsplit("|", 1)[-1] == "Tri"]
        self.assertEqual(len(tri), 1, imported)
        # Metres in the file, centimetres in Maya.
        self.assertEqual(
            [round(v, 4) for v in cmds.xform(tri[0], q=True, ws=True, t=True)],
            [0.0, 100.0, 0.0],
        )
        bbox = cmds.exactWorldBoundingBox(tri[0])
        self.assertAlmostEqual(bbox[3] - bbox[0], 100.0, places=3)
        self.assertEqual(cmds.polyEvaluate(tri[0], face=True), 1)

    def test_the_session_is_left_as_it_was(self):
        """The shading of what came was made in whatever namespace was current, and the last
        material built was left selected."""
        temp = ptk.TempArtifacts("mtk_gltf_conversion_live", policy="scoped")
        self.addCleanup(temp.cleanup)
        glb = _triangle_glb(temp.path(extension=".glb"))
        ball = cmds.polySphere(name="ball")[0]
        cmds.namespace(add="work")
        cmds.namespace(set=":work")
        self.addCleanup(cmds.namespace, set=":")
        cmds.select(f"{ball}.f[3]")
        for shader in ("auto", "open_pbr"):  # as stated, and rebuilt
            _NoBlender().import_scene(glb, use_cache=False, scene_settings=False, shader_type=shader)
            self.assertEqual(cmds.namespaceInfo(currentNamespace=True), "work")
            self.assertEqual(cmds.ls("work:*"), [])
            self.assertEqual(cmds.ls(selection=True), [f"{ball}.f[3]"])

    def _told(self, clips=("Near", "Far"), **asked):
        temp = ptk.TempArtifacts("mtk_gltf_conversion_live", policy="scoped")
        self.addCleanup(temp.cleanup)
        src = _told_gltf(temp.path(extension=".gltf"), clips)
        return _NoBlender().import_scene(src, use_cache=False, **asked)

    def test_what_hangs_under_a_light_stands_where_the_file_puts_it(self):
        """A Maya light aims down its node's own -Z turned by the importer, and the FBX this
        route once went through turned what hung under it too. Fixed: 2026-12-17"""
        imported = self._told()
        leaves = {node.rsplit("|", 1)[-1]: node for node in imported}
        place = cmds.xform(leaves["Shade"], q=True, ws=True, t=True)
        self.assertEqual([round(v, 3) for v in place], [200.0, 100.0, 0.0])
        light = cmds.ls(imported, dag=True, type="spotLight", long=True)
        self.assertEqual(len(light), 1, imported)
        turned = cmds.xform(cmds.listRelatives(light[0], parent=True, fullPath=True)[0], q=True, ws=True, matrix=True)
        self.assertEqual([round(-v, 4) for v in turned[8:11]], [1.0, 0.0, 0.0])  # it looks along X

    def test_the_first_clip_plays_and_the_second_waits_in_the_key_stash(self):
        self.addCleanup(KeyStash.invalidate)
        before = set(cmds.ls(type="network"))
        self._told()
        self.assertEqual(cmds.keyframe("Box.translateX", q=True, valueChange=True), [0.0, 100.0])
        stash = KeyStash.active()
        self.assertEqual([clip.label for clip in stash.clips], ["Far"])
        left = [n for n in set(cmds.ls(type="network")) - before if cmds.ls(f"{n}.gltfClip")]
        self.assertEqual(left, [], "what held the clip in the file has gone")
        cmds.cutKey("Box", clear=True)
        self.assertGreater(stash.retrieve(stash.clips[0].clip_id, mode="replace"), 0)
        self.assertAlmostEqual(cmds.keyframe("Box.translateX", q=True, valueChange=True)[-1], 300.0, places=3)

    def test_the_key_stash_lists_the_clips_in_the_files_order(self):
        """The eleventh came right after the second: Maya lists nodes by name. Fixed: 2026-12-17"""
        self.addCleanup(KeyStash.invalidate)
        clips = [f"Step_{number}" for number in range(1, 14)]
        self._told(clips)
        self.assertEqual([clip.label for clip in KeyStash.active().clips], clips[1:])

    def test_a_map_reads_the_uv_set_its_file_says(self):
        for shader in ("auto", "open_pbr"):  # as stated, and rebuilt
            with self.subTest(shader=shader):
                cmds.file(new=True, force=True)
                imported = self._told(shader_type=shader)
                mesh = next(m for m in cmds.ls(imported, dag=True, type="mesh", long=True) if "Shade" in m)
                sets = cmds.polyUVSet(mesh, q=True, allUVSets=True)
                file_node = next(n for n in cmds.ls(type="file") if "paint" in cmds.getAttr(f"{n}.fileTextureName").lower())
                self.assertEqual(len(sets), 2)
                linked = cmds.uvLink(q=True, texture=file_node, queryObject=mesh)
                self.assertEqual([plug.partition(".")[2] for plug in linked], ["uvSet[1].uvSetName"])

    def test_the_images_last_as_long_as_the_payload_that_names_them(self):
        """A payload used again was kept, and the folder of the images it names was swept
        under it, seven days after they were unpacked."""
        temp = ptk.TempArtifacts("mtk_gltf_conversion_live", policy="scoped")
        self.addCleanup(temp.cleanup)
        glb, engine = _triangle_glb(temp.path(extension=".glb")), _NoBlender()
        engine.import_scene(glb, scene_settings=False)
        folder = engine._texture_dir(glb)
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        days_ago = time.time() - 5 * 86400
        os.utime(folder, (days_ago, days_ago))
        engine.import_scene(glb, scene_settings=False)  # a hit: nothing is unpacked again
        self.assertGreater(os.path.getmtime(folder), days_ago + 86400)  # a folder is as fresh as its time says


class TestParkedKeysOfAFile(MayaTkTestCase):
    """The keys a file keeps parked beside what plays (``ptk.MaKeyStash``) are the open
    scene's Key Stash's own, whatever it holds already."""

    def setUp(self):
        super().setUp()
        self.temp = ptk.TempArtifacts("mtk_parked_keys", policy="scoped")
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(KeyStash.invalidate)
        KeyStash.invalidate()

    @staticmethod
    def _line(*keys):
        return ptk.KeyCurve([ptk.CurveKey(float(time), float(value), interpolation="linear") for time, value in keys])

    def _file(self):
        """A ``.ma`` of a keyed ``ball`` with one clip parked on a channel that plays and on
        one that does not."""
        path = self.temp.path(extension=".ma")
        text = ptk.MaText.new()
        ball = text.make("transform", "ball")
        live = text.make("animCurveTL", "ball_translateX")
        ptk.MaParts(text).key(live, self._line((1, 0.0), (20, 5.0)))
        text.wire(live, "o", ball, "translateX")
        curves = [{"node": ball, "plug": "translateX", "curve": self._line((5, 1.0), (9, 2.0))}, {"node": ball, "plug": "rotateZ", "curve": self._line((5, 30.0), (7, 60.0))}]
        clip = ptk.StashedClip(1, "kept", [], curves, created="2026-12-01T10:00:00", source_shot_id=4)
        ptk.MaKeyStash.write(ptk.MaTextScene(text), path, [clip], 24.0)
        text.write(path)
        return path

    def test_what_a_scenes_tools_keep_for_it_alone_lands_where_it_takes_its_place(self):
        """Held for the other app as it came, and this one's its own again; none of it in a
        scene with a life of its own."""
        path, private = self._file(), ptk.Scope.PRIVATE
        text = ptk.MaText.load(path)
        store = MaRecords.of(ptk.MaTextScene(text), path)
        kept = {"light_rigs": '{"key": {"rig":  "studio"}}', "held_records": '{"blender": {"lightmap_probe": "{\\"probe\\": 1}"}}'}
        for key, said in kept.items():
            store.write(private, key, said)
        text.write(path)
        self._pull(path)
        self.assertEqual(DataNodes.read(private, "light_rigs"), kept["light_rigs"])
        self.assertEqual(json.loads(DataNodes.read(private, "held_records")), json.loads(kept["held_records"]))
        cmds.file(new=True, force=True)
        KeyStash.invalidate()
        cmds.polyCube(name="mine")
        self._pull(path)
        self.assertEqual([DataNodes.read(private, key) for key in kept], [None, None])
        self.assertEqual([clip.label for clip in KeyStash.active().clips], ["kept"])

    def _pull(self, path, **asked):
        KeyStash.active().flush_pending()
        return BlenderSceneImport().import_payload(path, scene_settings=False, **asked)

    def _keys(self, plug):
        frames, values = (cmds.keyframe(plug, query=True, **{word: True}) or [] for word in ("timeChange", "valueChange"))
        return [(round(frame, 4), round(value, 4)) for frame, value in zip(frames, values)]

    def _copies(self):
        return cmds.ls(f"*{KeyStash.STASH_SUFFIX}*")

    def test_an_empty_scene_has_the_files_clips(self):
        self._pull(self._file())
        stash = KeyStash.active()
        self.assertEqual([(clip.label, clip.created, clip.objects, clip.source_shot_id) for clip in stash.clips], [("kept", "2026-12-01T10:00:00", ["|ball"], None)])
        self.assertEqual(self._keys("ball.translateX"), [(1, 0), (20, 5)])
        stash.retrieve(stash.clips[0].clip_id)
        self.assertEqual(self._keys("ball.translateX"), [(1, 0), (5, 1), (9, 2), (20, 5)])
        self.assertEqual(self._keys("ball.rotateZ"), [(5, 30), (7, 60)])
        self.assertEqual(self._copies(), [])

    def test_a_scene_with_clips_of_its_own_gains_the_files(self):
        """The file is brought in twice, beside a ``ball`` with a clip: each clip goes back to
        the node it came with."""
        ball = cmds.group(empty=True, name="ball")
        for time, value in ((1, 0.0), (10, 3.0), (30, 9.0)):
            cmds.setKeyframe(ball, attribute="translateX", time=time, value=value)
            cmds.setKeyframe(ball, attribute="rotateZ", time=time, value=value)
        KeyStash.active().stash(objects=[ball], time_range=(5, 15), label="mine")
        path = self._file()
        self._pull(path)
        self._pull(path)
        stash = KeyStash.active()
        self.assertEqual([clip.label for clip in stash.clips], ["mine", "kept", "kept"])
        self.assertEqual(len({clip.clip_id for clip in stash.clips}), 3)
        self.assertEqual(stash.clips[0].objects, ["|ball"])
        landed = [clip.objects for clip in stash.clips[1:]]
        self.assertEqual(len({name for names in landed for name in names} - {"|ball"}), 2, landed)
        self.assertEqual(len(cmds.ls("stash_registry*")), 1)
        own = self._keys("ball.translateX"), self._keys("ball.rotateZ")
        for clip, (node,) in zip(list(stash.clips[1:]), landed):
            stash.retrieve(clip.clip_id)
            self.assertEqual(self._keys(f"{node}.translateX"), [(1, 0), (5, 1), (9, 2), (20, 5)])
            self.assertEqual(self._keys(f"{node}.rotateZ"), [(5, 30), (7, 60)])
        self.assertEqual((self._keys("ball.translateX"), self._keys("ball.rotateZ")), own)
        stash.retrieve(stash.clips[0].clip_id)
        self.assertEqual(self._keys("ball.translateX"), [(1, 0), (10, 3), (30, 9)])
        self.assertEqual(self._copies(), [])

    def test_left_out_with_the_scenes_other_data(self):
        cmds.polyCube(name="mine")
        self._pull(self._file(), scene_data=False)
        self.assertEqual(KeyStash.active().clips, [])
        self.assertEqual(self._copies(), [])


class TestCommand(unittest.TestCase):
    def test_one_file_is_written_from_another(self):
        said = io.StringIO()
        with mock.patch.object(
            BlenderSceneImport, "convert_file", lambda _self, src, out=None, **k: f"{src} {out} {k['rig_mode']}"
        ), mock.patch.object(BlenderSceneImport, "toolkit", None), mock.patch.object(
            BlenderSceneImport, "module", None
        ), mock.patch.object(sys, "argv", ["mayatk", "a.blend", "b.ma", "--rig-mode", "rig"]), contextlib.redirect_stdout(said):
            with self.assertRaises(SystemExit) as left:
                runpy.run_module("mayatk", run_name="__main__")
        self.assertEqual((left.exception.code, said.getvalue()), (0, "a.blend b.ma rig\n"))


class TestTheConversionAFrontEndLists(unittest.TestCase):
    """What mayatk adds to any file converter: ``.blend`` to ``.ma``, declared by an
    entry point (``ptk.FileConversions``)."""

    def _table(self):
        """The table the entry point in this checkout's ``pyproject.toml`` names."""
        from importlib.metadata import EntryPoint

        text = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        group = ptk.FileConversions.GROUP
        name, value = re.search(rf'entry-points\."{re.escape(group)}"\]\n(\w+) = "([^"]+)"', text).groups()
        return EntryPoint(name, value, group).load()()

    def test_a_blender_scene_becomes_a_maya_one(self):
        planner = ptk.FileConversions(self._table())
        (step,) = planner.route("blend", "ma")
        self.assertEqual((step.method, planner.formats["ma"].extensions), ("blend_to_ma", (".ma",)))
        self.assertEqual([planner.formats[n].label for n in ("blend", "ma")], [".blend", ".ma"])
        self.assertEqual([s["key"] for s in step.settings], ["rig", "overwrite"])

    def test_the_persons_choices_reach_the_conversion(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        src = os.path.join(folder, "shot.blend")
        planner, calls = ptk.FileConversions(self._table()), []
        with mock.patch.object(
            BlenderSceneImport, "convert_file", lambda _self, s, out=None, **k: calls.append(k) or out
        ):
            out = planner.convert(src, "ma", blend_to_ma={"rig": "bake_optimize"})
        self.assertEqual(out, os.path.join(folder, "shot.ma"))
        self.assertEqual((calls[0]["rig_mode"], calls[0]["reduce_keys"]), ("bake", "extremes"))


class TestTheNodesANameStandsFor(MayaTkTestCase):
    """What a manifest names is the one node the import made under that name."""

    def test_a_name_several_share_stands_for_none_of_them(self):
        for parent in "LR":
            cmds.createNode("transform", name="pin", parent=cmds.group(empty=True, name=parent))
        resolve = BlenderSceneImport.SCENE_HOST.resolver(cmds.ls("pin", "L", "R", long=True))
        self.assertEqual([resolve(n) for n in ("pin", "L", "gone")], [None, "|L", None])

    def test_the_shots_list_what_the_pull_landed(self):
        from mayatk import ShotStore

        self.addCleanup(ShotStore.clear_active)
        cmds.createNode("transform", name="pin", parent=cmds.group(empty=True, name="L"))
        before = BlenderSceneImport._standing()
        # A landed node of the same name: the one that was there is now named
        # ``L|pin``, and still is no node the pull made.
        pin = cmds.ls(cmds.createNode("transform", name="pin", parent=cmds.group(empty=True, name="R")), long=True)[0]
        store = ptk.ShotStore()
        store.define_shot("Intro", 1, 20, objects=["R|pin"])
        landed = BlenderSceneImport._landed(before)
        self.assertEqual(landed, ["|R", pin])
        manifest = {"version": ptk.HandoffManifest.VERSION, "shots": ptk.ShotTransfer.encode(store.to_dict())}
        BlenderSceneImport()._apply_scene_data(manifest, landed)
        self.assertEqual([cmds.ls(o, long=True) for o in ShotStore.active().shots[0].objects], [[pin]])


class TestPullLandsTheScenesUnit(MayaTkTestCase):
    """A Blender scene lands at its size whatever its unit: a 1 m box 1 m up, and
    a light 1 m over and 2 m up, land so in Maya at ``scale_length`` 1 and 0.01."""

    _MAKE = r"""
import sys
import bpy
out = sys.argv[sys.argv.index("--") + 1]
for scale in (1.0, 0.01):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    units = bpy.context.scene.unit_settings
    units.system, units.scale_length = "METRIC", scale
    bu = 1.0 / scale
    bpy.ops.mesh.primitive_cube_add(size=bu, location=(0.0, 0.0, bu))
    bpy.context.active_object.name = "box"
    light = bpy.data.objects.new("key", bpy.data.lights.new("key", "POINT"))
    bpy.context.scene.collection.objects.link(light)
    light.location = (bu, 0.0, 2.0 * bu)
    bpy.ops.wm.save_as_mainfile(filepath=out + "/units_%g.blend" % scale)
"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import subprocess

        blender = BlenderSceneImport().blender_path
        if not blender or not os.path.isfile(blender):
            raise unittest.SkipTest("no Blender installed to write .blend fixtures")
        cls._store = ptk.TempArtifacts("mtk_pull_units", policy="scoped")
        cls.dir = cls._store.dir_path()
        script = os.path.join(cls.dir, "make.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(cls._MAKE)
        subprocess.run(
            [blender, "-b", "--factory-startup", "--python", script, "--", cls.dir],
            check=True,
            capture_output=True,
            timeout=300,
        )

    @classmethod
    def tearDownClass(cls):
        cls._store.cleanup()
        super().tearDownClass()

    def test_a_meter_lands_as_a_meter_at_every_scale_length(self):
        for scale in (1.0, 0.01):
            with self.subTest(scale_length=scale):
                cmds.file(new=True, force=True)
                cmds.currentUnit(linear="cm")
                BlenderSceneImport().import_scene(
                    os.path.join(self.dir, "units_%g.blend" % scale),
                    use_cache=False,
                    scene_settings=False,
                )
                box = cmds.exactWorldBoundingBox("|box")
                self.assertAlmostEqual(box[3] - box[0], 100.0, places=2)
                self.assertAlmostEqual((box[1] + box[4]) / 2.0, 100.0, places=2)
                key = cmds.xform("|key", query=True, worldSpace=True, translation=True)
                for got, want in zip(key, (100.0, 200.0, 0.0)):
                    self.assertAlmostEqual(got, want, places=2)

    def test_it_stands_up_in_a_z_up_maya(self):
        """Maya turns no ``.ma`` it opens, and one says nothing of its up axis."""
        self.addCleanup(cmds.upAxis, axis="y")
        cmds.file(new=True, force=True)
        cmds.upAxis(axis="z")
        BlenderSceneImport().import_scene(os.path.join(self.dir, "units_1.blend"), use_cache=False)
        self.assertEqual(cmds.upAxis(query=True, axis=True), "z")
        box = cmds.exactWorldBoundingBox("|box")
        for got, want in zip(box, (-50.0, -50.0, 50.0, 50.0, 50.0, 150.0)):
            self.assertAlmostEqual(got, want, places=2)
        key = cmds.xform("|key", query=True, worldSpace=True, translation=True)
        for got, want in zip(key, (100.0, 0.0, 200.0)):
            self.assertAlmostEqual(got, want, places=2)

    def test_an_empty_maya_takes_the_axis_a_sent_scene_was_written_in(self):
        self.addCleanup(cmds.upAxis, axis="y")
        sent = os.path.join(self.dir, "sent.ma")
        scene = ptk.MaText.new(linear="centimeter", angle="degree", time="film")
        scene.file_info[ptk.MaEval.UP] = "y"
        scene.make("transform", "post")
        scene.write(sent)
        for settings, up in ((True, "y"), (False, "z")):
            with self.subTest(adopts=settings):
                cmds.file(new=True, force=True)
                cmds.upAxis(axis="z")
                BlenderSceneImport().import_payload(sent, scene_settings=settings)
                self.assertTrue(cmds.objExists("post"))
                self.assertEqual(cmds.upAxis(query=True, axis=True), up)


if __name__ == "__main__":
    unittest.main(verbosity=2)
