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
import re
import glob
import json
import logging
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import maya.cmds as cmds

import pythontk as ptk
from mayatk.env_utils.blender_bridge import _blender_bridge as bb
from mayatk.env_utils.blender_bridge import _scene_import as si
from mayatk.env_utils.blender_bridge._scene_import import (
    BlenderSceneImport,
    _IMPORT_TEMPLATE,
)

from base_test import MayaTkTestCase


def _template_text(path):
    """A conversion template's text with the texts both templates share placed in
    it (``BlenderSceneImport._shared_texts``): the script's source, its per-run
    values aside. A template that shares none reads as it is."""
    return ptk.StrUtils.replace_delimited(
        Path(path).read_text(encoding="utf-8"), BlenderSceneImport._shared_texts()
    )


def _function_text(path, name):
    """The text of *name*, a top-level function of a conversion template."""
    text = _template_text(path)
    node = next(n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef) and n.name == name)
    return ast.get_source_segment(text, node)


def _template_function(path, name, deps=()):
    """*name* lifted out of a conversion template and executed in isolation.

    The templates carry ``__PLACEHOLDER__`` tokens at module scope, so they cannot be
    imported at all; a drift guard over one of their definitions has to compile just
    that definition (plus the *deps* it closes over) into a namespace of its own.
    """
    src = _template_text(path)
    wanted = set(deps) | {name}
    picked = [
        node
        for node in ast.parse(src).body
        if (isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in wanted)
        or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in wanted for t in node.targets)
        )
    ]
    missing = wanted - {
        getattr(n, "name", None) or n.targets[0].id
        for n in picked  # type: ignore[union-attr]
    }
    if missing:
        raise AssertionError(f"{path.name} no longer defines {sorted(missing)}")
    namespace = {"re": re}
    exec(
        compile(ast.Module(body=picked, type_ignores=[]), str(path), "exec"), namespace
    )
    return namespace[name]


class TestSceneImportTemplate(unittest.TestCase):
    """Template hygiene -- text-level pins on the Blender-side conversion script."""

    @classmethod
    def setUpClass(cls):
        cls.txt = _template_text(_IMPORT_TEMPLATE)

    def test_template_exists_and_is_hidden(self):
        self.assertTrue(_IMPORT_TEMPLATE.is_file())
        # Underscore-prefixed: never a user-pickable send recipe in the panel.
        self.assertNotIn(
            "_import_scene", {p.stem for p in bb.BlenderBridge.list_templates()}
        )

    def test_judged_by_artifact_contract(self):
        # A hard exit makes the exit code honest (blender --background exits 0 even
        # after a --python script raises): ProcessExit when pythontk imports in the
        # child, os._exit otherwise.
        self.assertIn("_exit(0)", self.txt)
        self.assertIn("_exit(1)", self.txt)
        self.assertIn("ProcessExit.hard_exit(code)", self.txt)
        self.assertIn("os._exit(code)", self.txt)
        self.assertIn("export_scene.fbx", self.txt)

    def test_progress_markers_stream_to_the_parent(self):
        # ProgressRelay marker lines, flushed, so the Maya panel's footer follows the
        # conversion while it runs.
        self.assertIn(
            '"::progress:: {}/{} {}".format(done, total, text), flush=True', self.txt
        )
        self.assertIn('_progress(3, 5, "Writing the FBX")', self.txt)

    def test_absolute_texture_paths(self):
        # The FBX lands in the temp dir: relative texture paths would be
        # unresolvable in Maya (the mirror of the pink-materials fix).
        self.assertIn('"ABSOLUTE"', self.txt)

    def test_per_kwarg_tolerance(self):
        # A renamed/removed exporter parameter must be dropped and retried,
        # not kill the conversion (bpy.ops rejects the whole call on one).
        self.assertIn("FBX kwarg skipped", self.txt)
        self.assertIn("TypeError", self.txt)

    def test_full_fidelity_flags(self):
        for flag in (
            "use_mesh_modifiers",
            "use_tspace",
            "use_custom_props",
            "add_leaf_bones",
            "bake_anim",
        ):
            self.assertIn(flag, self.txt)

    def test_manifest_written_with_fileless_entries(self):
        # File-less entries are written too -- a packed/broken-link material
        # must surface as a NAMED warning Maya-side, not silently gray.
        self.assertIn("write_texture_manifest", self.txt)
        self.assertIn(".manifest.json", self.txt)
        self.assertIn('"materials": entries', self.txt)
        # The sidecar also lists EVERY scene material (textured or not) so the
        # importer's rename-suffix match can never claim a real sibling's name.
        self.assertIn('"scene_materials": scene_materials', self.txt)

    def test_node_group_recursion(self):
        # Textures nested in node groups must reach the manifest.
        self.assertIn("ShaderNodeGroup", self.txt)
        self.assertIn("ShaderNodeTexImage", self.txt)

    def test_tiled_images_resolve_to_a_real_tile(self):
        # A <UDIM>/<UVTILE> token is not an on-disk file: it must resolve to the
        # set's first existing tile (flattened, logged) instead of producing a
        # misleading "packed or needs relinking" file-less entry.
        self.assertIn("_TILE_TOKENS", self.txt)
        self.assertIn("<UDIM>", self.txt)
        self.assertIn("<UVTILE>", self.txt)
        self.assertIn("glob.escape", self.txt)  # paths may hold glob-special chars

    def test_manifest_scopes_to_the_active_scene(self):
        # The FBX exporter writes the ACTIVE scene's objects; bpy.data.objects
        # would drag in other scenes / unlinked objects and produce manifest
        # entries nothing Maya-side can ever match.
        self.assertIn("for obj in bpy.context.scene.objects", self.txt)
        for name in ("collect_instance_groups", "collect_empties", "collect_visibility"):
            text = _function_text(_IMPORT_TEMPLATE, name)
            self.assertNotIn("bpy.data.objects", text, name)

    def test_scene_clock_recorded_and_absolute_timing(self):
        # The manifest's ``scene`` section (fps / ranges / current frame) is what
        # lets the Maya side adopt the source's clock; and the exporter's default
        # per-action stacks are start-ZEROED (a 10-90 clip landed at 0-80 --
        # measured), so both multi-stack modes are pinned off.
        self.assertIn("def scene_settings(bpy)", self.txt)
        self.assertIn('"scene": scene', self.txt)
        self.assertIn('"bake_anim_use_nla_strips": False', self.txt)
        self.assertIn('"bake_anim_use_all_actions": False', self.txt)

    def test_usd_template_records_the_clock_before_narrowing(self):
        # _narrow_frame_range rewrites the scene range to the sampled span before
        # the export; the record must be read BEFORE that, or the manifest carries
        # the narrowed range as the author's.
        txt = _template_text(si._IMPORT_TEMPLATE_USD)
        self.assertIn("def scene_settings(bpy)", txt)
        self.assertLess(
            txt.index("scene = scene_settings(bpy)"), txt.index("export_usd(bpy)\n")
        )
        # ...and that record is what the manifest gets. By AST, not by text: the
        # call's layout changes whenever it gains a section.
        main = next(
            n
            for n in ast.parse(txt).body
            if isinstance(n, ast.FunctionDef) and n.name == "main"
        )
        call = next(
            n
            for n in ast.walk(main)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "write_manifest"
        )
        self.assertEqual(ast.unparse(call.args[1]), "scene")

    def test_bake_template_adopts_the_clock_and_reads_usd_animation(self):
        txt = _template_text(si._BAKE_TEMPLATE)
        # The clock is adopted by the ONE payload consumer (a bake is a fresh scene).
        self.assertIn("adopt_scene=True", txt)
        self.assertIn("import_payload(", txt)
        # mayaUsd's translator defaults readAnimData OFF: every animated prim
        # baked static (measured). The options literal is pinned in
        # TestUsdPullRouteContracts alongside the other readers.
        self.assertIn("options=USD_IMPORT_OPTIONS,", txt)
        self.assertIn('USD_IMPORT_OPTIONS = "readAnimData=1;', txt)


class TestSceneImportRendering(unittest.TestCase):
    """render_script substitution -- pure."""

    def test_render(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = eng.render_script(
            r"C:\scenes\test scene.blend",
            r"C:\tmp\out.fbx",
            via="fbx",
            embed_textures=False,
            include_animation=True,
        )
        self.assertNotIn("__" + "SRC_PATH" + "__", script)
        self.assertIn('r"C:/scenes/test scene.blend"', script)
        self.assertIn("C:/tmp/out.fbx", script)
        self.assertIn("EMBED_TEXTURES = False", script)
        self.assertIn("INCLUDE_ANIMATION = True", script)
        compile(script, "_import_scene_rendered.py", "exec")  # valid Python

    def test_launch_args_are_headless_factory(self):
        # The conversion Blender must be headless AND factory-startup (skips
        # the user's addons/config -- including any tentacle autostart).
        self.assertEqual(
            si._LAUNCH_ARGS, ("--background", "--factory-startup", "--python")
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
            BlenderSceneImport,
            "_import_fbx",
            side_effect=lambda p, o=None: seen.append(p) or [],
        ):
            eng.import_payload(payload, via="fbx")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].isascii(), ascii(seen[0]))
        self.assertTrue(os.path.samefile(seen[0], payload))

    def test_the_manifest_hands_maya_texture_paths_it_can_open(self):
        """The pull's manifest lists each material's image files for the Maya-side
        rebuild. An image in a project folder the ANSI code page cannot hold
        (Cyrillic on cp1252) became a file node reading "proj ???/..." with outSize
        0 (measured: fresh mayapy host, real Blender child). The Blender-side
        producer writes the 8.3 form -- in BOTH conversion templates."""
        import ast
        import glob
        import sys

        where = self._non_ansi_dir()
        png = os.path.join(where, "crate_BaseColor.png")
        with open(png, "wb") as fh:
            fh.write(b"png")
        node = SimpleNamespace(
            bl_idname="ShaderNodeTexImage",
            image=SimpleNamespace(filepath=png, library=None),
        )
        tree = type("Tree", (), {"nodes": [node]})()  # hashable, as a node tree is
        mat = SimpleNamespace(use_nodes=True, node_tree=tree)
        bpy = SimpleNamespace(path=SimpleNamespace(abspath=lambda p, library=None: p))
        wanted = {"_material_files", "_resolved_image_file", "_maya_openable"}
        wanted |= {"_extend_sys_path", "_node_tree", "_file_on_disk", "_image_path"}
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            tree = ast.parse(_template_text(template))
            body = [
                n
                for n in tree.body
                if (isinstance(n, ast.FunctionDef) and n.name in wanted)
                or (
                    isinstance(n, ast.Assign)
                    and any(
                        isinstance(t, ast.Name) and t.id == "_TILE_TOKENS"
                        for t in n.targets
                    )
                )
            ]
            ns = {"os": os, "re": re, "glob": glob, "sys": sys, "EXTRA_SYS_PATH": []}
            exec(compile(ast.Module(body, []), str(template), "exec"), ns)
            files, count = ns["_material_files"](bpy, mat)
            with self.subTest(template=template.name):
                self.assertEqual(count, 1)
                self.assertEqual(len(files), 1)
                self.assertTrue(files[0].isascii(), ascii(files[0]))
                self.assertTrue(os.path.samefile(files[0], png))
                self.assertEqual(os.path.basename(files[0]), "crate_BaseColor.png")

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


class TestPullManifestEntries(unittest.TestCase):
    """The pull's manifest states each material's maps, as blendertk's send does.

    The Maya-side rebuild places a texture by its FILENAME, and a file named
    after a product ("crate.png") classifies to nothing. An entry states each
    map by the channel it drives and how it is read (``ptk.MaterialReading.entry``),
    which ``_rebuild_material`` builds from; the pull's Blender-side templates
    once wrote ``files`` only. Measured 2026-09-27 (fresh Blender child, fresh
    mayapy host): a cube whose only texture is ``crate.png`` wired to Base Color
    came back with NO file node, on the FBX and the USD carrier alike.

    The templates cannot import blendertk (the target's Blender may not have it),
    so they LIST a material's nodes and links and hand the listing to the one walk
    every reader shares (``ptk.MaterialWalk``, which blendertk's own reader runs):
    one text for both templates (``templates/_material_readers.py``). Its copy of
    Blender's node table is held to blendertk's by the corpus run over both
    (``m3trik/tests/material_corpus``); here the listing is read over duck-typed
    graphs, a 4.x material with nodes off and a 6.0 one with no ``use_nodes`` among
    them.
    """

    TEMPLATES = (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD)

    # -- a duck-typed Blender material graph ------------------------------------
    class _Socket:
        def __init__(self, identifier, value=None):
            self.identifier = self.name = identifier
            self.is_linked = False
            if value is not None:
                self.default_value = value

    class _Node:
        def __init__(self, name, bl_idname, image=None, settings=None, values=None):
            self.name, self.bl_idname, self.image = name, bl_idname, image
            self.inputs = [
                TestPullManifestEntries._Socket(k, v) for k, v in (values or {}).items()
            ]
            self.bl_rna = SimpleNamespace(
                properties=[
                    SimpleNamespace(identifier=k, type="ENUM", is_enum_flag=False)
                    for k in settings or {}
                ]
            )
            for key, value in (settings or {}).items():
                setattr(self, key, value)

    class _Link:
        def __init__(self, from_node, from_socket, to_node, to_socket):
            self.from_node = from_node
            self.from_socket = TestPullManifestEntries._Socket(from_socket)
            self.to_node = to_node
            self.to_socket = TestPullManifestEntries._Socket(to_socket)

    def _image(self, name, path, colorspace="sRGB"):
        return self._Node(
            name,
            "ShaderNodeTexImage",
            SimpleNamespace(
                filepath=path,
                library=None,
                colorspace_settings=SimpleNamespace(name=colorspace),
            ),
        )

    def _material(self, nodes, links):
        tree = type("Tree", (), {})()  # hashable, as a node tree is
        tree.nodes, tree.links = nodes, links
        return SimpleNamespace(use_nodes=True, node_tree=tree, name="Mat")

    def _graphs(self):
        """``(graphs, paths, expected maps)``: named cases, each with the maps
        its manifest entry states."""
        d = self.tmp
        paths = {n: os.path.join(d, n) for n in ("crate.png", "orm.png", "nrm.png")}
        for p in paths.values():
            with open(p, "w") as fh:
                fh.write("x")
        L = self._Link
        cases, expected = {}, {}

        def surface():
            return self._Node("BSDF", "ShaderNodeBsdfPrincipled")

        bsdf, img = surface(), self._image("img", paths["crate.png"])
        cases["direct base color"] = ([img, bsdf], [L(img, "Color", bsdf, "Base Color")])
        expected["direct base color"] = [{"channel": "baseColor", "file": paths["crate.png"]}]

        bsdf, img = surface(), self._image("img", paths["crate.png"])
        cases["color + alpha off one image"] = (
            [img, bsdf],
            [L(img, "Color", bsdf, "Base Color"), L(img, "Alpha", bsdf, "Alpha")],
        )
        expected["color + alpha off one image"] = [
            {"channel": "baseColor", "file": paths["crate.png"]},
            {"channel": "opacity", "file": paths["crate.png"], "output": "a"},
        ]

        bsdf, img = surface(), self._image("img", paths["nrm.png"])
        nmap = self._Node("nmap", "ShaderNodeNormalMap")
        cases["normal map chain"] = (
            [img, nmap, bsdf],
            [L(img, "Color", nmap, "Color"), L(nmap, "Normal", bsdf, "Normal")],
        )
        expected["normal map chain"] = [{"channel": "normal", "file": paths["nrm.png"]}]

        # A packed map: each channel states the component it reads.
        bsdf, img = surface(), self._image("img", paths["orm.png"])
        sep = self._Node("sep", "ShaderNodeSeparateColor", settings={"mode": "RGB"})
        cases["packed map"] = (
            [img, sep, bsdf],
            [
                L(img, "Color", sep, "Color"),
                L(sep, "Red", bsdf, "Metallic"),
                L(sep, "Green", bsdf, "Roughness"),
            ],
        )
        expected["packed map"] = [
            {"channel": "metallic", "file": paths["orm.png"], "output": "r"},
            {"channel": "roughness", "file": paths["orm.png"], "output": "g"},
        ]

        bsdf = surface()
        a = self._image("a", paths["crate.png"])
        b = self._image("b", paths["orm.png"])
        mix = self._Node("mix", "ShaderNodeMix", settings={"blend_type": "MULTIPLY"})
        cases["two images into one channel"] = (
            [a, b, mix, bsdf],
            [
                L(a, "Color", mix, "A_Color"),
                L(b, "Color", mix, "B_Color"),
                L(mix, "Result_Color", bsdf, "Base Color"),
            ],
        )
        expected["two images into one channel"] = []

        bsdf, img = surface(), self._image("img", paths["crate.png"])
        tint = self._Node("tint", "ShaderNodeMix", settings={"blend_type": "MULTIPLY"})
        cases["a map tinted by a constant"] = (
            [img, tint, bsdf],
            [L(img, "Color", tint, "A_Color"), L(tint, "Result_Color", bsdf, "Base Color")],
        )
        expected["a map tinted by a constant"] = [{"channel": "baseColor", "file": paths["crate.png"]}]

        bsdf, img = surface(), self._image("img", paths["crate.png"])
        invert = self._Node("invert", "ShaderNodeInvert", values={"Fac": 1.0})
        cases["an inverted map"] = (
            [img, invert, bsdf],
            [L(img, "Color", invert, "Color"), L(invert, "Color", bsdf, "Roughness")],
        )
        expected["an inverted map"] = [
            {"channel": "roughness", "file": paths["crate.png"], "scale": -1.0, "bias": 1.0}
        ]

        graphs = {k: self._material(*v) for k, v in cases.items()}
        # The gate's builds. 4.x declares a live ``use_nodes``, and a tree with
        # nodes off renders nothing; 6.0 declares none, and the tree is the
        # material's (a ``getattr(mat, "use_nodes", False)`` read skips it).
        off = self._material(*cases["direct base color"])
        off.use_nodes = False
        off.bl_rna = SimpleNamespace(
            properties={"use_nodes": SimpleNamespace(is_deprecated=False)}
        )
        graphs["4.x: nodes off"] = off
        expected["4.x: nodes off"] = []
        gone = self._material(*cases["direct base color"])
        del gone.use_nodes
        gone.bl_rna = SimpleNamespace(properties={})
        graphs["6.0: no use_nodes"] = gone
        expected["6.0: no use_nodes"] = [{"channel": "baseColor", "file": paths["crate.png"]}]
        return graphs, paths, expected

    def setUp(self):
        import tempfile

        self.tmp = tempfile.mkdtemp(prefix="mtk_slots_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bpy = SimpleNamespace(
            path=SimpleNamespace(abspath=lambda p, library=None: p)
        )

    def _template_ns(self, template):
        """The template's manifest collectors, compiled on their own."""
        import glob
        import sys

        wanted = {
            "_file_on_disk",
            "_image_path",
            "_resolved_image_file",
            "_maya_openable",
            "_extend_sys_path",
            "_material_files",
            "_material_document",
            "_material_reading",
            "_material_entry",
            "_node_tree",
            "collect_texture_manifest",
        }
        tree = ast.parse(_template_text(template))
        body = [
            n
            for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in wanted)
            or (
                isinstance(n, ast.Assign)
                and any(
                    isinstance(t, ast.Name)
                    and t.id in ("_TILE_TOKENS", "_NODE_TABLE", "_GROUP_DEPTH")
                    for t in n.targets
                )
            )
        ]
        ns = {"os": os, "re": re, "glob": glob, "sys": sys, "EXTRA_SYS_PATH": []}
        exec(compile(ast.Module(body, []), str(template), "exec"), ns)
        return ns

    def test_both_templates_place_the_one_shared_text(self):
        """One text, never a copy per template: each names where it goes, and the
        script rendered from it defines each collector once."""
        for template in self.TEMPLATES:
            raw = template.read_text(encoding="utf-8")
            names = [
                n.name
                for n in ast.parse(_template_text(template)).body
                if isinstance(n, ast.FunctionDef)
            ]
            with self.subTest(template=template.name):
                self.assertEqual(raw.count("__MATERIAL_READERS__"), 1)
                self.assertNotIn("def _material_entry", raw)
                for name in ("_material_files", "_material_entry", "collect_texture_manifest"):
                    self.assertEqual(names.count(name), 1, name)

    def test_the_shared_text_changes_the_conversions_cache_key(self):
        """A fix to the shared readers must miss a payload cached before it."""
        before = si.BlenderSceneImport._cache_key(__file__, {}, "fbx")
        with tempfile.TemporaryDirectory() as folder:
            other = Path(folder) / "_material_readers.py"
            other.write_text("# another text\n", encoding="utf-8")
            with mock.patch.dict(si._SHARED_TEXTS, {"MATERIAL_READERS": other}):
                self.assertNotEqual(
                    si.BlenderSceneImport._cache_key(__file__, {}, "fbx"), before
                )

    def test_the_manifests_version_changes_the_conversions_cache_key(self):
        """The walk a script's readers call is pythontk's, outside the script's
        own file: the manifest's version, raised whenever an entry's shape
        changes, must miss a payload cached before it."""
        before = si.BlenderSceneImport._cache_key(__file__, {}, "fbx")
        with mock.patch.object(
            ptk.HandoffManifest, "VERSION", ptk.HandoffManifest.VERSION + 1
        ):
            self.assertNotEqual(
                si.BlenderSceneImport._cache_key(__file__, {}, "fbx"), before
            )

    def test_pythontks_version_changes_the_conversions_cache_key(self):
        """The walk, the readers and every other pythontk call a script makes
        are outside its file, and an upgrade that changes what they write can
        keep the manifest's shape: it must miss a payload cached before it."""
        before = si.BlenderSceneImport._cache_key(__file__, {}, "fbx")
        with mock.patch.object(ptk, "__version__", "999.0.0"):
            self.assertNotEqual(si.BlenderSceneImport._cache_key(__file__, {}, "fbx"), before)

    def test_a_script_writes_the_manifest_version_pythontk_declares(self):
        """Each template has the version it writes from the renderer, never as
        a number of its own: a bump reaches both routes, and no template is
        left writing the one before."""
        engine = si.BlenderSceneImport(blender_path="X:/fake/blender.exe")
        for via, out in (("fbx", "C:/tmp/o.fbx"), ("usd", "C:/tmp/o.usd")):
            with self.subTest(via=via):
                self.assertNotRegex(_template_text(si.BlenderSceneImport._template(via)), r'"version": \d')
                script = engine.render_script(r"C:\s.blend", out, via=via)
                self.assertIn(f'"version": {ptk.HandoffManifest.VERSION},', script)

    def test_the_node_table_names_only_the_walks_kinds(self):
        ns = self._template_ns(self.TEMPLATES[0])
        known = set(ptk.MaterialWalk.KINDS) | {
            ptk.MaterialWalk.GROUP_INPUT,
            ptk.MaterialWalk.GROUP_OUTPUT,
        }
        for node_type, entry in ns["_NODE_TABLE"].items():
            kind = entry["kind"]
            kinds = list(kind["when"].values()) if isinstance(kind, dict) else [kind]
            with self.subTest(node_type=node_type):
                self.assertLessEqual(set(kinds), known)

    def test_the_listing_reads_as_the_one_walk_reads_it(self):
        graphs, _, expected = self._graphs()
        for template in self.TEMPLATES:
            ns = self._template_ns(template)
            for name, mat in graphs.items():
                with self.subTest(template=template.name, case=name):
                    files = ns["_material_files"](self.bpy, mat)[0]
                    entry = ns["_material_entry"](self.bpy, mat, files, ["Crate"])
                    self.assertEqual(entry["maps"], expected[name])
                    self.assertEqual(ptk.MaterialReading.check(entry), [])

    def test_an_entry_lists_the_images_no_map_states(self):
        """Two images into one channel read as no map: both still cross, for
        the Maya side to place by their names."""
        graphs, paths, _ = self._graphs()
        mat = graphs["two images into one channel"]
        for template in self.TEMPLATES:
            ns = self._template_ns(template)
            files = ns["_material_files"](self.bpy, mat)[0]
            entry = ns["_material_entry"](self.bpy, mat, files, ["Crate"])
            with self.subTest(template=template.name):
                self.assertEqual(entry["maps"], [])
                self.assertEqual(sorted(entry["files"]), sorted([paths["crate.png"], paths["orm.png"]]))
                self.assertEqual(entry["objects"], ["Crate"])
                self.assertEqual(entry["shader_type"], "principled_bsdf")
                self.assertNotIn("slots", entry)

    def test_a_map_whose_image_is_gone_names_it_all_the_same(self):
        """As its source's material does. Fixed: 2026-12-07."""
        graphs, paths, _ = self._graphs()
        mat = graphs["direct base color"]
        ns = self._template_ns(self.TEMPLATES[0])
        os.remove(paths["crate.png"])
        files = ns["_material_files"](self.bpy, mat)[0]
        entry = ns["_material_entry"](self.bpy, mat, files, ["Crate"])
        (stated,) = entry["maps"]
        self.assertEqual(stated["channel"], "baseColor")
        self.assertEqual(os.path.normcase(os.path.normpath(stated["file"])), os.path.normcase(os.path.normpath(paths["crate.png"])))
        self.assertNotIn("unread", entry)

    def test_without_pythontk_an_entry_is_its_files_alone(self):
        """Where pythontk cannot be imported, every image is placed by name."""
        import sys

        graphs, paths, _ = self._graphs()
        mat = graphs["direct base color"]
        ns = self._template_ns(self.TEMPLATES[0])
        files = ns["_material_files"](self.bpy, mat)[0]
        with mock.patch.dict(sys.modules, {"pythontk": None}):
            entry = ns["_material_entry"](self.bpy, mat, files, ["Crate"])
        self.assertEqual(
            entry,
            {
                "name": "Mat",
                "family": "pbr",
                "maps": [],
                "files": [paths["crate.png"]],
                "objects": ["Crate"],
                "shader_type": "principled_bsdf",
            },
        )

    def test_a_reading_states_the_component_and_the_inversion(self):
        """The reading keeps the component and the inversion."""
        graphs, paths, _ = self._graphs()
        ns = self._template_ns(self.TEMPLATES[0])
        packed = ns["_material_reading"](self.bpy, graphs["packed map"])
        self.assertEqual(
            packed["maps"],
            [
                {"channel": "metallic", "file": paths["orm.png"], "output": "r"},
                {"channel": "roughness", "file": paths["orm.png"], "output": "g"},
            ],
        )
        inverted = ns["_material_reading"](self.bpy, graphs["an inverted map"])
        self.assertEqual(
            inverted["maps"],
            [{"channel": "roughness", "file": paths["crate.png"], "scale": -1.0, "bias": 1.0}],
        )

    # -- values (2026-12-03) ----------------------------------------------------
    #: A Principled BSDF's sockets as Blender holds them, off their defaults.
    SOCKETS = {
        "Base Color": (0.2, 0.4, 0.6, 1.0),
        "Metallic": 0.35,
        "Roughness": 0.45,
        "Specular IOR Level": 0.325,
        "Emission Color": (1.0, 0.5, 0.25, 1.0),
        "Emission Strength": 2.0,
        "Alpha": 0.5,
        "Coat Weight": 0.55,
        "IOR": 1.33,
    }
    #: What a reading states of them: OpenPBR's names and units (the level is
    #: half of OpenPBR's weight; a color is its three).
    VALUES = {
        "base_color": [0.2, 0.4, 0.6],
        "metallic": 0.35,
        "roughness": 0.45,
        "specular_weight": 0.65,
        "emission_color": [1.0, 0.5, 0.25],
        "emission_weight": 2.0,
        "opacity": 0.5,
        "coat_weight": 0.55,
        "specular_ior": 1.33,
    }

    def _scene(self, *materials):
        """A ``bpy`` whose scene holds one mesh per material, named after it."""
        objects = [
            SimpleNamespace(
                type="MESH", name=f"{mat.name}_object", material_slots=[SimpleNamespace(material=mat)]
            )
            for mat in materials
        ]
        return SimpleNamespace(
            path=self.bpy.path, context=SimpleNamespace(scene=SimpleNamespace(objects=objects))
        )

    def test_a_material_of_values_alone_has_an_entry_of_them(self):
        """A material with no image was skipped ("its flat colors ride the FBX
        fine"), so its metal, roughness and every lobe -- which FBX's own
        material model cannot hold -- never crossed. Its entry states them
        (``props``). Fixed: 2026-12-03."""
        flat = self._material([self._Node("BSDF", "ShaderNodeBsdfPrincipled", values=self.SOCKETS)], [])
        flat.name = "Flat"
        for template in self.TEMPLATES:
            ns = self._template_ns(template)
            entries, scene_materials = ns["collect_texture_manifest"](self._scene(flat))
            with self.subTest(template=template.name):
                self.assertEqual([entry["name"] for entry in entries], ["Flat"])
                (entry,) = entries
                self.assertEqual(ptk.MaterialReading.check(entry), [])
                self.assertEqual((entry["maps"], entry["objects"]), ([], ["Flat_object"]))
                self.assertNotIn("files", entry)
                self.assertEqual(sorted(entry["props"]), sorted(self.VALUES))
                for name, number in self.VALUES.items():
                    for got, want in zip(ptk.make_iterable(entry["props"][name]), ptk.make_iterable(number)):
                        self.assertAlmostEqual(got, want, places=6, msg=name)
                self.assertEqual(scene_materials, ["Flat"])

    def test_images_that_are_all_off_disk_are_said(self):
        """A material whose images are not on disk had an entry with no file,
        which the Maya side warned of by name. With its values in the entry
        that warning had nothing to go on for an image no map states (a node
        linked to nothing): it is said in ``unread``. One a map states is named
        there, on disk or not. Fixed: 2026-12-03, 2026-12-07."""
        gone = os.path.join(self.tmp, "nowhere", "gone.png")
        bsdf, img = self._Node("BSDF", "ShaderNodeBsdfPrincipled", values=self.SOCKETS), self._image("img", gone)
        loose = self._material([img, bsdf], [])
        loose.name = "Loose"
        bsdf, img = self._Node("BSDF", "ShaderNodeBsdfPrincipled", values=self.SOCKETS), self._image("img", gone)
        linked = self._material([img, bsdf], [self._Link(img, "Color", bsdf, "Base Color")])
        linked.name = "Linked"
        for template in self.TEMPLATES:
            ns = self._template_ns(template)
            entries, _ = ns["collect_texture_manifest"](self._scene(loose, linked))
            with self.subTest(template=template.name):
                self.assertEqual([entry["name"] for entry in entries], ["Loose", "Linked"])
                loose_entry, linked_entry = entries
                self.assertEqual((loose_entry["maps"], loose_entry.get("files")), ([], None))
                self.assertEqual(len(loose_entry.get("unread") or ()), 1, loose_entry)
                self.assertIn("not there to open", loose_entry["unread"][0])
                self.assertEqual([m["channel"] for m in linked_entry["maps"]], ["baseColor"])
                self.assertEqual(os.path.basename(linked_entry["maps"][0]["file"]), "gone.png")
                self.assertNotIn("unread", linked_entry)
                for entry in entries:
                    self.assertEqual(ptk.MaterialReading.check(entry), [])

    def test_a_material_that_states_nothing_still_rides_the_carrier(self):
        """No image and no Principled BSDF to read a value from: no entry (the
        carrier's material stands), though the scene's names still list it."""
        bare = self._material([self._Node("Emit", "ShaderNodeEmission", values={"Strength": 3.0})], [])
        bare.name = "Bare"
        for template in self.TEMPLATES:
            ns = self._template_ns(template)
            entries, scene_materials = ns["collect_texture_manifest"](self._scene(bare))
            with self.subTest(template=template.name):
                self.assertEqual(entries, [])
                self.assertEqual(scene_materials, ["Bare"])

    def test_a_value_stands_beside_a_map_never_in_its_place(self):
        bsdf = self._Node("BSDF", "ShaderNodeBsdfPrincipled", values=self.SOCKETS)
        img = self._image("img", os.path.join(self.tmp, "crate.png"))
        with open(img.image.filepath, "w") as fh:
            fh.write("x")
        mat = self._material([img, bsdf], [self._Link(img, "Color", bsdf, "Base Color")])
        ns = self._template_ns(self.TEMPLATES[0])
        entry = ns["_material_entry"](self.bpy, mat, ns["_material_files"](self.bpy, mat)[0], ["Crate"])
        self.assertEqual([stated["channel"] for stated in entry["maps"]], ["baseColor"])
        self.assertNotIn("base_color", entry["props"])
        self.assertEqual(sorted(entry["props"]), sorted(set(self.VALUES) - {"base_color"}))

    def test_the_pull_manifest_states_a_map_for_a_token_less_texture(self):
        graphs, paths, _ = self._graphs()
        mat = graphs["color + alpha off one image"]
        mat.name = "A5CrateMat"
        obj = SimpleNamespace(
            type="MESH",
            name="A5Crate",
            material_slots=[SimpleNamespace(material=mat)],
        )
        bpy = SimpleNamespace(
            path=self.bpy.path,
            context=SimpleNamespace(scene=SimpleNamespace(objects=[obj])),
        )
        for template in self.TEMPLATES:
            ns = self._template_ns(template)
            entries, _ = ns["collect_texture_manifest"](bpy)
            with self.subTest(template=template.name):
                self.assertEqual(len(entries), 1)
                self.assertEqual(
                    entries[0],
                    {
                        "name": "A5CrateMat",
                        "family": "pbr",
                        "maps": [
                            {"channel": "baseColor", "file": paths["crate.png"]},
                            {"channel": "opacity", "file": paths["crate.png"], "output": "a"},
                        ],
                        "objects": ["A5Crate"],
                        "shader_type": "principled_bsdf",
                    },
                )


class TestSendReceiversShareOneConsumerCall(unittest.TestCase):
    """The interactive send and the save_as receiver make the SAME consumer call.

    Both run in a Blender mayatk launches and hand the payload to blendertk's
    ``MayaSceneImport.import_payload``; the child can only import what EXTRA_SYS_PATH
    threads in, so the wrapper cannot be factored into a shared module -- it is a
    drift-GUARDED duplicate instead.
    """

    SHARED = ("SEND_FBX_OPTIONS", "_extend_sys_path", "import_payload")

    @staticmethod
    def _top_level(path):
        src = _template_text(path)
        out = {}
        for node in ast.parse(src).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                out[node.name] = ast.get_source_segment(src, node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        out[target.id] = ast.get_source_segment(src, node)
        return out

    def test_the_consumer_call_is_identical(self):
        send = self._top_level(si._TEMPLATE_DIR / "import.py")
        save = self._top_level(si._TEMPLATE_DIR / "_save_scene.py")
        for name in self.SHARED:
            with self.subTest(name=name):
                self.assertIn(name, send)
                self.assertEqual(send[name], save.get(name))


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
            fh.write(b"fbx")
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
    """bake_scene streams both children's progress markers into ONE bar, and a stop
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

    def test_both_stages_share_one_bar(self):
        reports = []
        self._stub().bake_scene(
            self.src,
            use_cache=False,
            project=self.dir,
            progress=lambda c, t, m: reports.append((c, t, m)),
        )
        self.assertIn((25, 100, "Blender: Opening the scene"), reports)
        self.assertIn((50, 100, "Blender: Writing the FBX"), reports)
        self.assertIn((75, 100, "Maya: Importing the intermediate"), reports)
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
            BlenderSceneImport.convert,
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
    keyed on the source + :data:`_BAKE_FORMAT`, recorded inside the bake.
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
        for store in (si._BAKE_STORE, "blender_bake_mtk_cache"):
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
        calls = []
        real = stub._cached_conversion
        stub._cached_conversion = lambda *a, **k: calls.append(1) or real(*a, **k)

        self.assertEqual(stub.bake_scene(blend, project=self.project), first)
        self.assertEqual(calls, [], "a current bake must not convert again")

    def test_a_bake_is_kept_by_the_level_its_keys_are_reduced_at(self):
        """One slot per source: what a bake with every key left is told by."""
        stub = _StubBake()
        stub.bake_scene(self.src, project=self.project)
        self.assertIsNotNone(stub._current_bake(self.src, self.project))
        self.assertIsNone(stub._current_bake(self.src, self.project, reduce_keys=False))
        with self.assertRaises(ValueError):
            stub.bake_scene(self.src, project=self.project, reduce_keys="no-such-level")
        for level, said in (("extremes", "REDUCE_KEYS = 'extremes'"), (False, "REDUCE_KEYS = None")):
            self.assertIn(said, stub.render_bake_script(self.src, "C:/t/x.ma", reduce_keys=level))

    def test_the_key_survives_an_engine_upgrade_and_follows_the_format(self):
        """An upgrade that changes nothing about bakes keeps them (the engine's
        own mtimes were the key); a bump of _BAKE_FORMAT re-bakes."""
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
        with mock.patch.object(si, "_BAKE_FORMAT", si._BAKE_FORMAT + 1):
            stub.bake_scene(self.src, project=self.project)
        self.assertEqual(len(stub.bakes), 2, "a format bump must re-bake")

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
        self.assertFalse(os.path.exists(baked + si.BAKE_SOURCE_SUFFIX))

    def test_a_legacy_sidecar_still_maps_an_old_bake_back(self):
        old = os.path.join(self.project, "blender_bake_mtk_cache_abc.ma")
        with open(old, "w") as fh:
            fh.write("//Maya ASCII\n")
        with open(old + si.BAKE_SOURCE_SUFFIX, "w") as fh:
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
        with open(unused + si.BAKE_SOURCE_SUFFIX, "w") as fh:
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
        with open(old + si.BAKE_SOURCE_SUFFIX, "w") as fh:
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
        with open(old + si.BAKE_SOURCE_SUFFIX, "w") as fh:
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
            txt.index("engine.import_payload("),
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

        moved = BlenderSceneImport._rehome_temp_media([node], home)

        self.assertEqual(moved, 1)
        path = cmds.getAttr(f"{node}.fileTextureName")
        self.assertTrue(ptk.FileUtils.is_under(path, home), path)
        self.assertTrue(os.path.isfile(path))

    def test_the_import_moves_what_it_brought_in(self):
        fbx = self._crate_fbx()
        home = os.path.join(self.project, "sourceimages", "crate")

        BlenderSceneImport().import_payload(fbx, media_home=home)

        self.assertTexturesUnder(home)


class _PayloadAt(BlenderSceneImport):
    """The conversion stubbed: every source converts to the payload *payload*."""

    def __init__(self, payload: str, **kwargs):
        super().__init__(**kwargs)
        self.payload = payload

    def _cached_conversion(self, src, **_):
        return SimpleNamespace(path=self.payload, scratch=None, hit=True)


class TestImportLandsWhole(_TempTextureCase):
    """Maya's import clears the undo queue and cannot be undone (measured: the
    FBX route's import and the USD route's alike), so the landing is one file
    operation, as Maya's own import is: nothing it does is recorded for undo,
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
        """The clock adoption and the FBX route's group restore raised after the
        payload had landed: the panel reported a failed import the scene held."""
        for name, label in (
            ("_apply_scene_manifest", "Adopting the scene clock"),
            ("_restore_empty_groups", "Restoring empty groups"),
        ):
            with self.subTest(step=name):
                cmds.file(new=True, force=True)
                with mock.patch.object(
                    BlenderSceneImport, name, side_effect=RuntimeError("broken")
                ), mock.patch.object(BlenderSceneImport, "_section_failed") as failed:
                    imported = BlenderSceneImport().import_payload(
                        self.fbx, adopt_scene=True
                    )
                self.assertEqual(len(imported), 1)
                self.assertIn(label, [call.args[0] for call in failed.call_args_list])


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
        from mayatk.env_utils.fbx_utils import FbxUtils

        for name in self.SENT:
            cube = cmds.polyCube(name=f"{name}_geo")[0]
            shader = cmds.shadingNode("lambert", asShader=True, name=f"{name}_mat")
            sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{name}_SG")
            cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader")
            cmds.sets(cube, edit=True, forceElement=sg)
        FbxUtils.load_plugin()
        fbx = os.path.join(self.store.dir_path(), "sent.fbx")
        cmds.select([f"{name}_geo" for name in self.SENT])
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        at = lambda name: os.path.join(self.sender, name)
        ptk.HandoffManifest.build(
            version=ptk.HandoffManifest.VERSION,
            materials=[
                {
                    "name": f"{name}_mat",
                    "family": "pbr",
                    "maps": [{**m, "file": at(m["file"])} for m in maps],
                    "files": [at(f) for f in files],
                    "objects": [f"{name}_geo"],
                }
                for name, (maps, files) in self.SENT.items()
            ],
        ).write(fbx)
        return fbx

    def _held(self):
        """What the sender's folder holds: each file's name, size and write time."""
        return {f.name: (f.stat().st_size, f.stat().st_mtime_ns) for f in os.scandir(self.sender)}

    def _named(self):
        """The images the scene's file nodes read, Maya's own presets aside."""
        paths = [cmds.getAttr(f"{n}.fileTextureName") for n in cmds.ls(type="file") or []]
        return {os.path.normcase(os.path.abspath(p)) for p in paths if "/presets/" not in p.replace(os.sep, "/").lower()}

    def test_no_shader_choice_writes_there(self):
        fbx = self._payload()
        sent = self._held()
        for shader in ("auto", "standard_surface", "open_pbr", "stingray"):
            with self.subTest(shader=shader):
                cmds.file(new=True, force=True)
                BlenderSceneImport().import_payload(fbx, shader_type=shader, media_home=self.project)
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
                self.assertFalse({os.path.basename(p) for p in written} & {os.path.basename(p) for p in theirs})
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
        sg = BlenderSceneImport._rebuild_material(
            [path], "wall_mat", shader_type="standard_surface", media_home=self.project
        )
        self.assertTrue(sg)
        self.assertEqual(self._held(), sent)
        (named,) = self._named()
        self.assertTrue(ptk.FileUtils.is_under(named, self.project), named)
        self.assertEqual(ptk.MapFactory.resolve_map_types([named])[named], "Normal_OpenGL")
        self.assertFalse([p for p in (e.name for e in os.scandir(self.project)) if "DirectX" in p])

    def test_one_tile_stands_for_its_set(self):
        for tile in ("1001", "1002"):
            shutil.copy2(os.path.join(self.sender, "tag_Base_color.png"), os.path.join(self.sender, f"t_Base_color.{tile}.png"))
        stated = [{"channel": "baseColor", "file": os.path.join(self.sender, "t_Base_color.1001.png")}]
        self.assertTrue(BlenderSceneImport._rebuild_material([], "tiled_mat", stated, shader_type="standard_surface"))
        (node,) = cmds.ls(type="file")
        self.assertEqual(cmds.getAttr(f"{node}.uvTilingMode", asString=True), "UDIM (Mari)")


class TestSceneImportGltfSource(unittest.TestCase):
    """glTF containers as a pull source -- the route Maya has no importer for.

    Maya ships no glTF importer at all, so the headless-Blender round-trip is the
    ONLY way a .glb reaches a Maya scene. What has to hold: the container is opened
    by IMPORT into an EMPTIED factory scene (``--factory-startup`` still loads the
    default cube/camera/light, which would otherwise ride the intermediate into the
    user's scene), its packed images are unpacked to a persistent SOURCE-keyed dir
    (not the conversion scratch, which the cache promotion discards), and the browse
    listing still answers "which files are Blender *scenes*" with .blend alone.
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
    def test_convert_accepts_a_gltf_source(self):
        # Past the extension guard: the failure must now come from the fake
        # Blender, not from a rejected format.
        src = self._glb()
        with self.assertRaises(Exception) as ctx:
            self.eng.convert(src, os.path.join(tempfile.gettempdir(), "o.fbx"))
        self.assertNotIsInstance(ctx.exception, ValueError)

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

    # -------------------------------------------------------------- templates
    def test_both_templates_branch_on_the_source_kind(self):
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            txt = _template_text(template)
            with self.subTest(template=template.name):
                # The open is routed through the branch, never called directly
                # in main() -- a direct open_mainfile would ignore a glTF.
                self.assertIn("def open_source(bpy):", txt)
                self.assertIn("open_source(bpy)", txt)
                self.assertIn("import_scene.gltf", txt)
                # The default cube/camera/light must not ride along.
                self.assertIn("read_factory_settings(use_empty=True)", txt)
                # A container's images are packed by definition.
                self.assertIn("def _unpack_images(bpy, missing_only=False):", txt)
                # Files are named for the SOCKET they feed, not the datablock --
                # a glTF's "Image_0" classifies as nothing on the Maya side.
                self.assertIn("def _classified_names(bpy):", txt)
                self.assertIn("def _map_suffix(sockets):", txt)
                self.assertIn('TEX_DIR = r"__TEX_DIR__"', txt)

    def test_render_carries_the_texture_dir_on_both_routes(self):
        for via, out in (("fbx", "C:/tmp/o.fbx"), ("usd", "C:/tmp/o.usd")):
            with self.subTest(via=via):
                script = self.eng.render_script(
                    r"C:\deliverables\asset.glb",
                    out,
                    via=via,
                    texture_dir=r"C:\tmp\tex_ab12",
                )
                self.assertIn('TEX_DIR = r"C:/tmp/tex_ab12"', script)
                self.assertIn('r"C:/deliverables/asset.glb"', script)
                compile(script, "_import_scene_rendered.py", "exec")

    # --------------------------------------------------- socket -> map naming
    @staticmethod
    def _template_source(template, name):
        """The source text of one top-level definition in *template*."""
        src = _template_text(template)
        node = next(
            n
            for n in ast.parse(src).body
            if isinstance(n, ast.FunctionDef) and n.name == name
        )
        return ast.get_source_segment(src, node)

    @staticmethod
    def _template_func(template, name, needs=()):
        """Compile ONE function out of a conversion template.

        The templates are Blender-side scripts (they call ``main()`` at import and
        ``os._exit`` on failure), so they can never be imported here -- but the
        naming rules are pure and are the piece most likely to drift, so they are
        lifted out by AST and exercised directly. *needs* names module-level
        assignments the function closes over (e.g. ``_IMAGE_EXTENSIONS``).
        """
        tree = ast.parse(_template_text(template))
        wanted = set(needs)
        body = [
            n
            for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name == name)
            or (
                isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id in wanted for t in n.targets)
            )
        ]
        ns = {"os": os, "re": re}
        exec(compile(ast.Module(body, []), str(template), "exec"), ns)
        return ns[name]

    def test_map_suffix_survives_a_dotted_material_name(self):
        """ "Mat.001" must not have its map suffix eaten as a file extension.

        Blender names every duplicate datablock "<name>.001", so this is the common
        case, not an edge one. Measured before the fix: ``_image_filename`` ran the
        already-built stem "Dotted.001_Base_Color" through ``os.path.splitext``,
        which reads ".001_Base_Color" as the extension -- the file was written
        "Dotted.png", classified as None, and every PBR slot came back empty, which
        is exactly the failure the rename exists to prevent.
        """
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            filename_for = self._template_func(
                template, "_image_filename", needs=("_IMAGE_EXTENSIONS",)
            )
            image = SimpleNamespace(name="Image_0", file_format="PNG")
            with self.subTest(template=template.name):
                name = filename_for(image, set(), "Dotted.001_Base_Color")
                self.assertEqual(name, "Dotted.001_Base_Color.png")
                self.assertEqual(ptk.MapFactory.resolve_map_type(name), "Base_Color")
                # Unclassified images still take the datablock name, and a
                # datablock ".001" there IS the suffix-masquerading-as-extension
                # case the splitext was written for.
                self.assertEqual(filename_for(image, set(), None), "Image_0.png")

    def test_image_filenames_are_unique(self):
        # Two datablocks can sanitize to the same stem; the second must not
        # silently overwrite the first's pixels.
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            filename_for = self._template_func(
                template, "_image_filename", needs=("_IMAGE_EXTENSIONS",)
            )
            image = SimpleNamespace(name="Image_0", file_format="PNG")
            taken = set()
            first = filename_for(image, taken, "Mat_Base_Color")
            second = filename_for(image, taken, "Mat_Base_Color")
            with self.subTest(template=template.name):
                self.assertNotEqual(first, second)

    def test_socket_names_classify_under_the_shared_taxonomy(self):
        """Every name the template can produce must classify, or the rebuild is blind.

        This is the whole point of renaming on unpack: the Maya side picks a map type
        from the FILENAME (ptk.MapFactory's taxonomy), so a glTF's "Image_0" wires
        nothing and the material arrives untextured with no warning. Measured before
        the rename landed: TEX_color_map / TEX_metallic_map / TEX_roughness_map were
        all empty on a real .glb import. A taxonomy rename upstream must fail HERE.
        """
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            suffix_for = self._template_func(template, "_map_suffix")
            cases = {
                frozenset({"Base Color"}): "Base_Color",
                # ANY two of occlusion/roughness/metallic sharing one image is an
                # ORM: its canonical layout (R=AO, G=Roughness, B=Metallic) is
                # exactly glTF's packing, so every subset resolves to it.
                frozenset({"Metallic", "Roughness"}): "ORM",
                frozenset({"Occlusion", "Roughness"}): "ORM",
                frozenset({"Occlusion", "Metallic"}): "ORM",
                frozenset({"Occlusion", "Roughness", "Metallic"}): "ORM",
                frozenset({"Metallic"}): "Metallic",
                frozenset({"Roughness"}): "Roughness",
                # Occlusion alone: a standalone AO texture, which Substance / Maya
                # glTF exporters ship even though Blender's own merges it.
                frozenset({"Occlusion"}): "Ambient_Occlusion",
                frozenset({"Normal"}): "Normal_OpenGL",
                frozenset({"Emission Color"}): "Emissive",
                frozenset({"Alpha"}): "Opacity",
            }
            for sockets, expected in cases.items():
                with self.subTest(template=template.name, sockets=sorted(sockets)):
                    got = suffix_for(set(sockets))
                    self.assertEqual(got, expected)
                    self.assertEqual(
                        ptk.MapFactory.resolve_map_type("Mat_%s.png" % got),
                        expected,
                        "%r no longer classifies -- the template's naming and the "
                        "MapFactory taxonomy have drifted apart" % got,
                    )

    def test_occlusion_is_read_off_the_gltf_output_group(self):
        """A standalone AO texture must not be invisible to the classifier.

        Verified live on Blender 5.1: the glTF importer does NOT wire occlusion into
        the Principled BSDF -- it hangs off a ``glTF Material Output`` node group
        (``inputs=['Occlusion', 'Thickness']``). A walk of Principled inputs alone is
        blind to it, so a separate occlusion map would fall back to its datablock
        name and classify as nothing. Blender's own exporter merges occlusion into
        the roughness image, which is why the first end-to-end run did not catch it.
        """
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            txt = _template_text(template)
            with self.subTest(template=template.name):
                self.assertIn('_GLTF_OUTPUT_SOCKETS = ("Occlusion",)', txt)
                self.assertIn('.startswith("glTF")', txt)
                self.assertIn("ShaderNodeGroup", txt)

    def test_packed_textures_are_always_rewritten(self):
        # A conversion only reaches the unpack on a cache MISS, so skipping a write
        # that "looks done" saves nothing and would adopt a truncated file left by a
        # killed run. Pin the absence of that optimisation.
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            body = self._template_source(template, "_unpack_images")
            with self.subTest(template=template.name):
                self.assertIn("image.save()", body)
                self.assertNotIn("os.path.isfile(path)", body)

    def test_unrecognized_socket_falls_back_rather_than_failing(self):
        # An image on no known socket keeps its datablock name and degrades exactly
        # as an oddly-named .blend texture does -- never an aborted conversion.
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            suffix_for = self._template_func(template, "_map_suffix")
            self.assertIsNone(suffix_for({"Subsurface Weight"}))
            self.assertIsNone(suffix_for(set()))

    def test_render_leaves_the_texture_dir_empty_when_given_none(self):
        # Rendered with no texture dir, nothing is unpacked: _unpack_images
        # no-ops on an empty TEX_DIR. (A conversion always gives one.)
        script = self.eng.render_script(r"C:\s.blend", "C:/tmp/o.fbx", via="fbx")
        self.assertIn('TEX_DIR = r""', script)
        compile(script, "_import_scene_rendered.py", "exec")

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
                        return_value=SimpleNamespace(duration=0.0, artifact=src),
                    ):
                self.eng.convert(src, os.path.join(folder, "out.fbx"), via="fbx")
            self.assertEqual(rendered.get("texture_dir"), self.eng._texture_dir(src))

    def test_a_blends_unpack_writes_only_what_has_no_file(self):
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            opened = self._template_source(template, "open_source")
            unpack = self._template_source(template, "_unpack_images")
            with self.subTest(template=template.name):
                self.assertIn("_unpack_images(bpy, missing_only=True)", opened)
                self.assertIn(
                    "if missing_only and _resolved_image_file(bpy, image):", unpack
                )


class TestRigModeMayaSide(unittest.TestCase):
    """rig_mode on the Blender -> Maya pull: the mirror of blendertk's seams."""

    def setUp(self):
        self.eng = si.BlenderSceneImport()

    def test_render_emits_rig_mode_and_the_capability_on_both_routes(self):
        for via, ext in (("fbx", ".fbx"), ("usd", ".usd")):
            s = self.eng.render_script(
                "C:/s.blend", "C:/o" + ext, via=via, rig_mode="rig"
            )
            self.assertIn("RIG_MODE = 'rig'", s)
            self.assertIn("RIG_CAPABILITY = ", s)
            self.assertNotIn("RIG_CAPABILITY = ''", s)
            plain = self.eng.render_script(
                "C:/s.blend", "C:/o" + ext, via=via, rig_mode="auto"
            )
            self.assertIn("RIG_CAPABILITY = ''", plain)

    def test_cache_key_carries_rig_mode(self):
        self.assertNotEqual(
            si.BlenderSceneImport._cache_key(__file__, {"rig_mode": "rig"}, "usd"),
            si.BlenderSceneImport._cache_key(__file__, {"rig_mode": "auto"}, "usd"),
        )

    def test_import_scene_and_the_bake_template_share_one_payload_consumer(self):
        import inspect

        self.assertTrue(hasattr(si.BlenderSceneImport, "import_payload"))
        self.assertIn(
            "self.import_payload(",
            inspect.getsource(si.BlenderSceneImport.import_scene),
        )
        bake = _template_text(si._TEMPLATE_DIR / "_bake_scene.py")
        self.assertIn("import_payload(", bake)

    def test_both_blender_side_templates_carry_the_rig_transfer(self):
        for name in ("_import_scene.py", "_import_scene_usd.py"):
            txt = _template_text(si._TEMPLATE_DIR / name)
            self.assertIn("RIG_MODE = __RIG_MODE__", txt, name)
            self.assertIn("RIG_CAPABILITY = __RIG_CAPABILITY__", txt, name)
            self.assertIn("def _transfer_rig", txt, name)

    def test_a_manifest_rig_section_is_built_through_the_builder(self):
        cmds.file(new=True, force=True)
        grp = cmds.group(empty=True, name="rig")
        a = cmds.spaceLocator(name="ctrl_a")[0]
        b = cmds.spaceLocator(name="driven")[0]
        cmds.parent(a, b, grp)
        cmds.addAttr(a, longName="stretch", attributeType="double", keyable=True)
        graph = {
            "version": 1,
            "source": {"app": "blender", "census": {}},
            "policy": {"fallback": "bake"},
            "nodes": [{"id": "/rig/ctrl_a"}, {"id": "/rig/driven"}],
            "records": [
                {
                    "id": "r1",
                    "shape": "channel",
                    "op": "linear",
                    "target": "/rig/driven.scale.y",
                    "sources": [{"plug": "/rig/ctrl_a.stretch", "role": "a"}],
                    "params": {"scale": 2.0, "offset": 0.0},
                }
            ],
        }
        res = self.eng._apply_rig_section(
            {"rig": {"graph": graph}},
            cmds.ls(long=True, type="transform"),
            is_usd=False,
        )
        self.assertEqual(res["built"], ["r1"])
        cmds.setAttr(a + ".stretch", 3.0)
        self.assertAlmostEqual(cmds.getAttr(b + ".scaleY"), 6.0, places=4)

    def test_a_failed_build_takes_its_whole_rig_component_back(self):
        # r2 targets a node the payload never made, so its build fails -- and
        # r1, a working driver sharing the control, goes with it (`cascaded`):
        # a rig component is all-or-nothing, with or without verify samples.
        cmds.file(new=True, force=True)
        grp = cmds.group(empty=True, name="rig")
        a = cmds.spaceLocator(name="ctrl_a")[0]
        b = cmds.spaceLocator(name="driven")[0]
        cmds.parent(a, b, grp)
        cmds.addAttr(a, longName="stretch", attributeType="double", keyable=True)

        def linear(rid, target):
            return {
                "id": rid,
                "shape": "channel",
                "op": "linear",
                "target": target,
                "sources": [{"plug": "/rig/ctrl_a.stretch", "role": "a"}],
                "params": {"scale": 2.0, "offset": 0.0},
            }

        graph = {
            "version": 1,
            "source": {"app": "blender", "census": {}},
            "policy": {"fallback": "bake"},
            "nodes": [
                {"id": "/rig/ctrl_a"},
                {"id": "/rig/driven"},
                {"id": "/rig/missing"},
            ],
            "records": [
                linear("r1", "/rig/driven.scale.y"),
                linear("r2", "/rig/missing.scale.x"),
            ],
        }
        res = self.eng._apply_rig_section(
            {"rig": {"graph": graph}},
            cmds.ls(long=True, type="transform"),
            is_usd=False,
        )
        self.assertEqual(res["built"], [])
        kinds = {
            e["record"]: e["kind"]
            for e in res["report"]
            if e["kind"] in ("failed", "cascaded")
        }
        self.assertEqual(kinds, {"r2": "failed", "r1": "cascaded"})
        cmds.setAttr(a + ".stretch", 3.0)
        self.assertNotAlmostEqual(
            cmds.getAttr(b + ".scaleY"), 6.0, places=4
        )  # driver gone


class TestConversionTemplatesShareOneText(unittest.TestCase):
    """What both routes do to a scene is one text (``_SHARED_TEXTS``), placed in each
    conversion template. Copies of it would let a fix reach one route and not the
    other: the two would disagree about the same scene, and the route is a per-call
    argument."""

    #: What each route does its own way.
    ROUTE = {"main"}

    def test_neither_template_defines_what_the_other_does(self):
        defined = []
        for path in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            source = path.read_text(encoding="utf-8")
            names = set()
            for node in ast.parse(source).body:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    names.add(node.name)
                elif isinstance(node, ast.Assign) and "__" not in ast.get_source_segment(source, node):
                    names.update(t.id for t in node.targets)  # a value of the run is neither's
            defined.append(names)
        self.assertEqual(
            defined[0] & defined[1],
            self.ROUTE,
            "in both conversion templates -- its home is templates/_scene_readers.py",
        )


class TestAFailedConversionWithholdsItsArtifact(unittest.TestCase):
    """Success is judged by the artifact, so a failed conversion must leave none.

    Only a failed SIDECAR used to withhold the payload, and only on the USD route.
    An exporter that failed after opening its file -- mayaUSDExport writes a layer
    before it refuses a root-level joint -- left a partial payload that passed as
    the conversion: the non-zero exit was tolerated as a teardown crash, and the
    caller reported a missing sidecar instead of the exporter's own message. On
    the FBX route a failed sidecar left an FBX that imported without it.
    """

    TEMPLATES = {"OUT_FBX": si._IMPORT_TEMPLATE, "OUT_USD": si._IMPORT_TEMPLATE_USD}

    def test_withhold_removes_the_payload_and_its_sidecar(self):
        for template in self.TEMPLATES.values():
            withhold, _ = TestUsdPullRouteContracts._template_function(
                template, "_withhold"
            )
            self.assertIsNotNone(withhold, f"{template.name} lost _withhold")
            withhold.__globals__["os"] = os
            tmp = tempfile.mkdtemp(prefix="mtk_withhold_")
            try:
                payload = os.path.join(tmp, "payload.usd")
                for path in (payload, payload + ".manifest.json"):
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write("partial")
                withhold(payload)
                self.assertEqual(os.listdir(tmp), [], template.name)
                withhold(payload)  # nothing left to remove: never raises
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def test_the_run_handler_withholds_before_it_exits(self):
        """The module-level ``try: main()`` is each template's ONE failure exit:
        it withholds the payload, then exits non-zero."""
        for out, template in self.TEMPLATES.items():
            runs = [
                node
                for node in ast.parse(_template_text(template)).body
                if isinstance(node, ast.Try)
                and any(ast.unparse(stmt) == "main()" for stmt in node.body)
            ]
            self.assertEqual(len(runs), 1, template.name)
            calls = [ast.unparse(stmt) for stmt in runs[0].handlers[0].body]
            self.assertIn(f"_withhold({out})", calls, template.name)
            self.assertLess(calls.index(f"_withhold({out})"), calls.index("_exit(1)"))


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


class TestFbxNameMatching(unittest.TestCase):
    """Blender datablock name -> Maya FBX-importer spelling.

    The FBXASC encoding is pinned against a LIVE probe (Maya 2025 FBX import
    of a Blender export): ``dotted.001`` -> ``dottedFBXASC046001``,
    ``spa ced`` -> ``spaFBXASC032ced``, ``dash-y`` -> ``dashFBXASC045y``,
    ``1digit`` -> ``FBXASC049digit`` (leading digit encoded, later digits kept).
    """

    def test_fbx_safe_name(self):
        self.assertEqual(
            BlenderSceneImport._fbx_safe_name("dotted.001"), "dottedFBXASC046001"
        )
        self.assertEqual(
            BlenderSceneImport._fbx_safe_name("spa ced"), "spaFBXASC032ced"
        )
        self.assertEqual(BlenderSceneImport._fbx_safe_name("dash-y"), "dashFBXASC045y")
        self.assertEqual(BlenderSceneImport._fbx_safe_name("1digit"), "FBXASC049digit")
        self.assertEqual(BlenderSceneImport._fbx_safe_name("Clean_Name"), "Clean_Name")

    def test_the_encoder_and_the_repair_agree_on_what_mangling_is(self):
        """Drift guard. Three places each know half of this escaping and none of
        them checks the others: ``_fbx_safe_name`` models it to MATCH names
        during a manifest replay, ``SceneDiagnostics.MANGLED_NAME_RE`` detects it
        so the Scene Exporter can refuse a scene carrying it, and
        ``_unescape_fbx_ascii`` decodes it so ``repair_mangled_names`` can undo
        it. If a future importer changes the spelling and only one of them is
        updated, the bridge goes back to shipping names its own exporter rejects
        -- silently, which is how 13 063 escaped occurrences reached a production
        round trip while every test passed.
        """
        from mayatk.core_utils.diagnostics.scene_diag import SceneDiagnostics

        for authored in ("dotted.001", "spa ced", "dash-y", "1digit", "a.b c-d"):
            with self.subTest(authored=authored):
                escaped = BlenderSceneImport._fbx_safe_name(authored)
                self.assertNotEqual(escaped, authored, "fixture: needs escaping")
                self.assertTrue(
                    SceneDiagnostics.MANGLED_NAME_RE.search(escaped),
                    f"the exporter's check does not recognise {escaped!r}",
                )
                self.assertEqual(
                    SceneDiagnostics._unescape_fbx_ascii(escaped),
                    authored,
                    "the repair does not decode what the encoder produces",
                )
        # ...and a legal name is untouched by all three.
        for clean in ("Clean_Name", "WIRE_LOOM_A", "_leading"):
            with self.subTest(clean=clean):
                self.assertEqual(BlenderSceneImport._fbx_safe_name(clean), clean)
                self.assertIsNone(SceneDiagnostics.MANGLED_NAME_RE.search(clean))
                self.assertEqual(SceneDiagnostics._unescape_fbx_ascii(clean), clean)

    def test_the_producer_sanitizer_leaves_the_encoder_nothing_to_escape(self):
        """Maya's FBX importer breaks mesh SHARING on Blender's ``.NNN`` suffix -- the
        first Model it meets for a shared Geometry becomes a unique, materialless
        shape when its own name carries one (105 of 1111 shared Models on a
        production module, and a ``Default_Material`` invented for their bare faces
        one hop later). The conversion template therefore renames at the SOURCE, so
        the payload carries nothing to escape.

        Two copies of that fold exist -- the template's, which runs in a Blender with
        no mayatk on its path, and this class's ``_maya_safe_name`` -- so they are
        held to the same answers here, and the encoder is checked to be a no-op on
        what they produce. That last assertion is the property the fix rests on.
        """
        template = _template_function(
            si._IMPORT_TEMPLATE, "_maya_safe_name", deps=("_ILLEGAL_NAME_CHARS",)
        )
        for authored in (
            "dotted.001",
            "spa ced",
            "dash-y",
            "1digit",
            "a.b c-d",
            "Clean_Name",
        ):
            with self.subTest(authored=authored):
                safe = template(authored)
                self.assertEqual(
                    safe,
                    BlenderSceneImport._maya_safe_name(authored),
                    "the template's copy of the fold has drifted from the class's",
                )
                self.assertEqual(
                    BlenderSceneImport._fbx_safe_name(safe),
                    safe,
                    f"{safe!r} still carries something the importer escapes",
                )

    def test_the_two_name_folds_in_the_template_agree(self):
        """``sanitize_names`` renames with ``_maya_safe_name`` and the shared
        ``collect_instance_groups`` records members through ``_sanitize_prim_name``.
        They are pinned to different external contracts -- what MAYA can hold in a
        node name, and what Blender's USD exporter writes as a prim name -- and the
        section only matches because the two folds agree today. If either contract
        moves, the instance replay starts missing members silently, so pin them here.
        """
        maya_fold = _template_function(
            si._IMPORT_TEMPLATE, "_maya_safe_name", deps=("_ILLEGAL_NAME_CHARS",)
        )
        prim_fold = _template_function(si._IMPORT_TEMPLATE, "_sanitize_prim_name")
        for authored in (
            "dotted.001",
            "spa ced",
            "dash-y",
            "1digit",
            "a.b c-d",
            "Clean_Name",
            "WIRE_LOOM_A",
        ):
            with self.subTest(authored=authored):
                self.assertEqual(maya_fold(authored), prim_fold(authored))

    def test_a_duplicate_with_an_active_modifier_is_not_recorded_shared(self):
        """The replay instances the master's shape under every member of a set:
        a linked duplicate carrying an Array, which Blender's exporters write a
        mesh of its own, would come back as the plain mesh, and one an Armature
        deforms would take the master's deformation. Both templates' collectors
        leave such an object out (measured on Blender 5.1: each recorded it).
        Added: 2026-12-03"""
        box = SimpleNamespace(name="BoxMesh")

        def obj(name, *modifiers):
            return SimpleNamespace(
                name=name,
                type="MESH",
                data=box,
                modifiers=[
                    SimpleNamespace(show_viewport=v, show_render=r, type=kind)
                    for v, r, kind in modifiers
                ],
            )

        scene = SimpleNamespace(
            objects=[
                obj("Box"),
                obj("Box.001", (False, False, "ARRAY")),  # disabled: changes nothing
                obj("Box.002", (True, True, "ARRAY")),
                obj("Box.003", (False, True, "ARRAY")),  # a render-mode export's
                # The exporter leaves an Armature's geometry shared, and the
                # deformation it carries per object is what one Maya shape cannot.
                obj("Box.004", (True, True, "ARMATURE")),
            ]
        )
        bpy = SimpleNamespace(context=SimpleNamespace(scene=scene))
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            with self.subTest(template=template.name):
                collect = _template_function(
                    template,
                    "collect_instance_groups",
                    deps=("_sanitize_prim_name", "_has_active_modifier"),
                )
                self.assertEqual(collect(bpy), [["Box", "Box_001"]])

    def test_the_rename_resolves_collisions_and_reports_what_it_did(self):
        """``sanitize_names`` returns ``{was: is}`` because that map is what the
        manifest's ``spell`` consults: a record that stored the ORIGINAL name has to
        keep resolving to the node it names, and a collision means the new name is
        not simply the fold of the old one.
        """
        sanitize = _template_function(
            si._IMPORT_TEMPLATE,
            "sanitize_names",
            deps=("_maya_safe_name", "_ILLEGAL_NAME_CHARS"),
        )
        objects = [
            SimpleNamespace(name=n) for n in ("CABINET.001", "CABINET_001", "clean")
        ]
        bpy = SimpleNamespace(data=SimpleNamespace(objects=objects, materials=[]))

        renamed = sanitize(bpy)

        self.assertEqual(renamed, {"CABINET.001": "CABINET_001_1"})
        self.assertEqual(
            [o.name for o in objects], ["CABINET_001_1", "CABINET_001", "clean"]
        )

    def test_an_object_and_a_material_sharing_a_name_keep_their_own_renames(self):
        """``spell`` resolves RECORDS, which name objects. With one map for both
        collections, a material named like an object overwrote the object's entry
        whenever the two folded apart (here the object takes a collision tail),
        and the object's records went to another object."""
        sanitize = _template_function(
            si._IMPORT_TEMPLATE,
            "sanitize_names",
            deps=("_maya_safe_name", "_ILLEGAL_NAME_CHARS"),
        )
        objects = [SimpleNamespace(name=n) for n in ("Crate.001", "Crate_001")]
        materials = [SimpleNamespace(name="Crate.001")]
        bpy = SimpleNamespace(
            data=SimpleNamespace(objects=objects, materials=materials)
        )

        renamed = sanitize(bpy)

        self.assertEqual(renamed, {"Crate.001": "Crate_001_1"})
        self.assertEqual(materials[0].name, "Crate_001", "the material is renamed too")

    def test_the_rename_walks_a_snapshot_of_a_name_ordered_collection(self):
        """``bpy.data`` collections are name-ORDERED, so renaming while iterating one
        live reorders it under the cursor and skips datablocks -- the same shape of
        bug as the importer's own armature walk. Every dotted name must be renamed.
        """
        sanitize = _template_function(
            si._IMPORT_TEMPLATE,
            "sanitize_names",
            deps=("_maya_safe_name", "_ILLEGAL_NAME_CHARS"),
        )
        objects = [SimpleNamespace(name=f"obj.{i:03d}") for i in range(1, 9)]
        bpy = SimpleNamespace(data=SimpleNamespace(objects=objects, materials=[]))

        sanitize(bpy)

        self.assertEqual(
            [o.name for o in objects], [f"obj_{i:03d}" for i in range(1, 9)]
        )


class TestReturnLegVisibility(MayaTkTestCase):
    """The return leg's ``visibility`` section: Blender -> Maya show/hide.

    Blender's FBX exporter bakes only Lcl Translation / Rotation / Scaling, so a
    keyed show/hide crosses as NOTHING. Measured on a production module: 54 objects
    carried ``hide_viewport`` keys and every one arrived in Maya static -- 39 of them
    with no animation at all, which is how the loss first read (the plug and
    failed-component toggles, i.e. the content of the module). The producer
    writes them to the sidecar and ``_apply_visibility_manifest`` lands them, the
    mirror of the send direction's pair.
    """

    def _manifest(self, visibility):
        path = self.temp_path("return_visibility.fbx.manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "visibility": visibility}, fh)
        return path

    def test_the_producer_writes_mayas_own_convention(self):
        """Blender hides on TRUE and Maya shows on 1, so the producer inverts; keys
        come out frame-ordered whatever order Blender holds them in."""
        collect = _template_function(
            si._IMPORT_TEMPLATE, "collect_visibility", deps=("_action_fcurves",)
        )

        def key(frame, hidden):
            return SimpleNamespace(co=(frame, 1.0 if hidden else 0.0))

        fcurve = SimpleNamespace(
            data_path="hide_viewport", keyframe_points=[key(5, True), key(1, False)]
        )
        obj = SimpleNamespace(
            name="plug",
            parent=None,
            animation_data=SimpleNamespace(action=SimpleNamespace(fcurves=[fcurve])),
        )
        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=SimpleNamespace(objects=[obj]))
        )

        self.assertEqual(collect(bpy), {"plug": [[1.0, 1.0], [5.0, 0.0]]})

    def test_a_track_an_ancestor_already_says_is_left_out(self):
        """Maya inherits visibility down the DAG and Blender does not, so the send
        direction bakes an ancestor's show/hide onto every descendant. Writing those
        copies back would key in Maya what Maya derives itself, and the next send
        would bake a level deeper again -- the module went 65 -> 85 animated objects
        in one round trip before this. Only what an ancestor does not already say
        travels; the gap in the chain must be walked through, not stopped at.
        """
        collect = _template_function(
            si._IMPORT_TEMPLATE, "collect_visibility", deps=("_action_fcurves",)
        )

        def obj(name, hidden_at, parent=None):
            keys = [SimpleNamespace(co=(frame, 1.0)) for frame in hidden_at]
            action = SimpleNamespace(
                fcurves=[
                    SimpleNamespace(data_path="hide_viewport", keyframe_points=keys)
                ]
            )
            return SimpleNamespace(
                name=name,
                parent=parent,
                animation_data=SimpleNamespace(action=action) if keys else None,
            )

        root = obj("GRP", [4])
        # Same track as GRP: Maya hides it along with its parent.
        echo = obj("ECHO", [4], parent=root)
        # An unkeyed link in the chain must not hide the ancestor behind it.
        gap = SimpleNamespace(name="GAP", parent=root, animation_data=None)
        deep = obj("DEEP", [4], parent=gap)
        # Its own show/hide: authored, and nobody else says it.
        own = obj("OWN", [9], parent=root)
        bpy = SimpleNamespace(
            context=SimpleNamespace(
                scene=SimpleNamespace(objects=[root, echo, gap, deep, own])
            )
        )

        self.assertEqual(collect(bpy), {"GRP": [[4.0, 0.0]], "OWN": [[9.0, 0.0]]})

    def test_an_unanimated_object_contributes_nothing(self):
        collect = _template_function(
            si._IMPORT_TEMPLATE, "collect_visibility", deps=("_action_fcurves",)
        )
        moved = SimpleNamespace(
            data_path="location", keyframe_points=[SimpleNamespace(co=(1.0, 0.0))]
        )
        objects = [
            SimpleNamespace(name="static", parent=None, animation_data=None),
            SimpleNamespace(
                name="slotless",
                parent=None,
                animation_data=SimpleNamespace(action=None),
            ),
            SimpleNamespace(
                name="moved_only",
                parent=None,
                animation_data=SimpleNamespace(action=SimpleNamespace(fcurves=[moved])),
            ),
        ]
        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=SimpleNamespace(objects=objects))
        )

        self.assertEqual(collect(bpy), {})

    def test_the_keys_land_stepped_on_the_maya_side(self):
        node = cmds.polyCube(name="vis_cube")[0]
        path = self._manifest({"vis_cube": [[1.0, 1.0], [5.0, 0.0], [9.0, 1.0]]})

        keyed = BlenderSceneImport()._apply_visibility_manifest(path, [node])

        plug = f"{node}.visibility"
        self.assertEqual(keyed, 1)
        self.assertEqual(
            cmds.keyframe(plug, query=True, timeChange=True), [1.0, 5.0, 9.0]
        )
        # Boolean: Maya's default tangents would RAMP the toggle and leave the
        # object part-drawn between the keys.
        self.assertEqual(
            set(cmds.keyTangent(plug, query=True, outTangentType=True) or []), {"step"}
        )
        cmds.currentTime(6)
        self.assertEqual(cmds.getAttr(plug), 0.0)
        cmds.currentTime(9)
        self.assertEqual(cmds.getAttr(plug), 1.0)

    def _hide(self, *names):
        """The section's plain form, for *names*, over everything in the scene;
        ``(how many it did, what the screen then shows)``."""
        count = BlenderSceneImport()._apply_visibility_manifest(
            self._manifest({name: 0 for name in names}),
            [n for n in cmds.ls(transforms=True, long=True) if not cmds.listRelatives(n, shapes=True, type="camera")],
        )
        return count, sorted(
            cmds.listRelatives(shape, parent=True)[0] for shape in cmds.ls(type="mesh", visible=True)
        )

    def test_a_number_hides_the_object_throughout(self):
        """Blender's eye, its monitor toggle and a hidden collection hide an object
        with no key at all, and neither of its exporters says so (2026-12-07: both
        arrived visible). Nothing is keyed for it."""
        for name in ("hid_a", "hid_b"):
            cmds.polyCube(name=name)
        self.assertEqual(self._hide("hid_a"), (1, ["hid_b"]))
        self.assertIsNone(cmds.keyframe("hid_a.visibility", query=True, timeChange=True))

    def test_a_group_hidden_whole_is_switched_off_at_its_top(self):
        """As an artist hides a group: one switch, and showing it again shows all."""
        group = cmds.group(empty=True, name="hid_grp")
        for name in ("hid_in_a", "hid_in_b"):
            cmds.parent(cmds.polyCube(name=name)[0], group)
        count, shown = self._hide("hid_grp", "hid_in_a", "hid_in_b")
        self.assertEqual((count, shown), (3, []))
        self.assertFalse(cmds.getAttr("hid_grp.visibility"))
        self.assertTrue(cmds.getAttr("hid_in_a.visibility") and cmds.getAttr("hid_in_b.visibility"))

    def test_a_hidden_object_keeps_what_it_holds_on_screen(self):
        """Blender hides an object by itself, Maya a transform with all it holds."""
        cmds.polyCube(name="hid_base")
        cmds.parent(cmds.polyCube(name="hid_lid")[0], "hid_base")
        self.assertEqual(self._hide("hid_base"), (1, ["hid_lid"]))
        self.assertTrue(cmds.getAttr("hid_base.visibility"))
        cmds.file(new=True, force=True)

        # A hidden armature: its joints go, the mesh beneath it stays.
        cmds.group(empty=True, name="hid_rig")
        cmds.select("hid_rig")
        cmds.joint(name="hid_bone")
        cmds.parent(cmds.polyCube(name="hid_skin")[0], "hid_rig")
        self.assertEqual(self._hide("hid_rig")[1], ["hid_skin"])
        self.assertFalse(cmds.ls("hid_bone", visible=True))

    def test_a_switch_that_cannot_be_set_is_named(self):
        cmds.polyCube(name="hid_locked")
        cmds.setAttr("hid_locked.visibility", lock=True)
        with self.assertLogs(BlenderSceneImport().logger, level="WARNING") as logs:
            _count, shown = self._hide("hid_locked")
        self.assertEqual(shown, ["hid_locked"])
        self.assertIn("hid_locked", "\n".join(logs.output))

    def test_no_frame_offset_is_applied(self):
        """The send direction shifts by the importer's ``anim_offset``; Maya's
        importer shifts nothing, so these frames land where the producer read them."""
        node = cmds.polyCube(name="vis_offset")[0]
        path = self._manifest({"vis_offset": [[12.0, 0.0]]})

        BlenderSceneImport()._apply_visibility_manifest(path, [node])

        self.assertEqual(
            cmds.keyframe(f"{node}.visibility", query=True, timeChange=True), [12.0]
        )

    def test_a_payload_written_before_the_rename_still_matches(self):
        """Older payloads carry Blender's dotted spelling, which the importer
        escaped -- the replay matches through ``_carrier_spelling`` for that."""
        node = cmds.polyCube(name="visFBXASC046001")[0]
        path = self._manifest({"vis.001": [[2.0, 0.0]]})

        self.assertEqual(
            BlenderSceneImport()._apply_visibility_manifest(path, [node]), 1
        )

    def test_a_node_renamed_on_a_clash_still_gets_its_keys(self):
        """An import into a scene that already holds the name lands the node
        with Maya's clash digit (``vis_door1``); the other replays tolerate that
        digit, and this one dropped the object's show/hide keys silently."""
        cmds.polyCube(name="vis_door")  # the scene's own, not this import's
        node = cmds.polyCube(name="vis_door")[0]
        self.assertEqual(node, "vis_door1")
        path = self._manifest({"vis_door": [[3.0, 0.0]]})

        self.assertEqual(
            BlenderSceneImport()._apply_visibility_manifest(path, [node]), 1
        )
        self.assertEqual(
            cmds.keyframe(f"{node}.visibility", query=True, timeChange=True), [3.0]
        )

    def test_a_missing_empty_or_malformed_section_is_a_quiet_no_op(self):
        node = cmds.polyCube(name="vis_quiet")[0]
        engine = BlenderSceneImport()
        for section in ({}, None, "nonsense"):
            with self.subTest(section=section):
                path = self._manifest(section)
                with self.assertNoLogs(engine.logger, level=logging.WARNING):
                    self.assertEqual(
                        engine._apply_visibility_manifest(path, [node]), 0
                    )
        self.assertIsNone(
            cmds.keyframe(f"{node}.visibility", query=True, timeChange=True)
        )
        # An unreadable sidecar must not break an import whose geometry landed.
        self.assertEqual(
            engine._apply_visibility_manifest(
                self.temp_path("no_such_manifest.json"), [node]
            ),
            0,
        )

    def test_what_the_replay_cannot_key_is_named_in_one_warning(self):
        """A show/hide the replay drops is one the scene never plays, so it is named
        (CODE_STANDARD 8): a name no imported object answers to, one that two
        clash-renamed objects answer to (a guess could key the wrong one), and an
        object whose visibility is locked -- where ``setKeyframe`` returns success
        and sets nothing (measured), so the replay counted it keyed. Each was
        skipped without a word. The twins are clash renames only because a node
        from before the import holds their name (Maya renames only then).
        Added: 2026-12-03"""
        found = cmds.polyCube(name="vis_found")[0]
        holder = cmds.polyCube(name="vis_twin")[0]
        twins = [cmds.polyCube(name=f"vis_twin{i}")[0] for i in (1, 2)]
        locked = cmds.polyCube(name="vis_locked")[0]
        cmds.setAttr(f"{locked}.visibility", lock=True)
        path = self._manifest(
            {
                "vis_found": [[1.0, 0.0]],
                "vis_gone": [[1.0, 0.0]],
                "vis_twin": [[1.0, 0.0]],
                "vis_locked": [[1.0, 0.0]],
            }
        )
        engine = BlenderSceneImport()

        with self.assertLogs(engine.logger, level=logging.WARNING) as caught:
            keyed = engine._apply_visibility_manifest(path, [found, *twins, locked])

        self.assertEqual(keyed, 1)
        self.assertEqual(len(caught.output), 1, caught.output)
        warning = caught.output[0]
        for skipped in (
            "vis_gone (no imported object matches)",
            "vis_twin (2 imported objects match)",
            "vis_locked (its visibility is locked or driven)",
        ):
            self.assertIn(skipped, warning)
        self.assertNotIn("vis_found", warning)
        self.assertEqual(
            cmds.keyframe(f"{found}.visibility", query=True, timeChange=True), [1.0]
        )
        for untouched in (holder, *twins):
            self.assertIsNone(
                cmds.keyframe(f"{untouched}.visibility", query=True, timeChange=True)
            )


class TestInstanceReplayOnTheFbxRoute(MayaTkTestCase):
    """The ``instances`` section on the FBX route, where the carrier already shares.

    Maya's FBX importer honours most of a shared mesh's users and breaks the rest:
    measured on a production module, 105 of 1111 Models on a shared Geometry arrived
    as unique shapes carrying no shading at all. The payload was symmetric and clean
    names did not help, so the section is the fix -- which means the replay now meets
    transforms that ALREADY carry the master's shape, and must leave them be. Its
    "delete the transform's own shape" step would otherwise remove the shared
    instance and leave that transform with no geometry at all.
    """

    def _manifest(self, groups):
        path = self.temp_path("instances.fbx.manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "format": "names", "instances": groups}, fh)
        return path

    def test_a_payload_with_no_instances_section_is_not_warned_about(self):
        """The replay refuses a sidecar whose `format` is not the spelling it reads,
        and every payload written before this route carried instances has no
        `format` at all. The import must gate on the SECTION, so those scenes see no
        warning about a missing spelling they were never going to use -- while a
        payload that DOES carry the section and spells it wrongly still fails.
        """
        path = self.temp_path("no_instances.fbx.manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "materials": []}, fh)
        manifest = ptk.HandoffManifest.read(path.replace(".manifest.json", ""))

        self.assertFalse(manifest.carries(manifest.INSTANCES))
        with self.assertRaises(RuntimeError):
            # Ungated, this is what the import would have reported every time.
            BlenderSceneImport()._apply_instance_manifest(path, [])

    def test_a_member_renamed_on_a_clash_costs_only_its_own_set(self):
        """This route imports into the open scene, where Maya gives a member whose
        name is taken its clash digit. The replay matched members by exact name
        and raised for the whole section, so one clash cost every set its rebuild.
        A member now resolves by its clash digit where exactly one imported object
        can be it; a set it cannot resolve is named in a warning, and the others
        are rebuilt. The strict route (USD, isolated in a namespace) still refuses.
        Added: 2026-12-03"""
        cmds.polyCube(name="clash_cube")  # the scene's own: it holds the name
        renamed = cmds.polyCube(name="clash_cube")[0]
        self.assertEqual(renamed, "clash_cube1")
        twin = cmds.polyCube(name="clash_twin")[0]
        lone = cmds.polyCube(name="lone_twin")[0]
        path = self._manifest(
            [["clash_cube", "clash_twin"], ["lone_gone", "lone_twin"]]
        )
        engine = BlenderSceneImport()

        with self.assertRaises(RuntimeError):
            engine._apply_instance_manifest(path, [renamed, twin, lone])
        with self.assertLogs(engine.logger, level=logging.WARNING) as caught:
            rebuilt = engine._apply_instance_manifest(
                path, [renamed, twin, lone], strict=False
            )

        self.assertEqual(rebuilt, 1)
        shared = [
            cmds.ls(cmds.listRelatives(t, shapes=True, fullPath=True)[0], uuid=True)
            for t in (renamed, twin)
        ]
        self.assertEqual(shared[0], shared[1], "the renamed member's set is shared")
        self.assertEqual(len(caught.output), 1, caught.output)
        self.assertIn("lone_gone", caught.output[0])
        self.assertNotIn("clash_", caught.output[0])
        self.assertEqual(
            len(cmds.listRelatives(lone, shapes=True) or []), 1, "left as it landed"
        )

    def test_a_member_whose_name_ends_in_a_number_resolves_after_a_clash(self):
        """A send into a scene that holds the last one's objects lands a member
        whose name ends in a number clash-renamed, and Maya raises that number
        rather than appending one (measured: ``Crate01`` lands as ``Crate02``),
        so the member was not found and its set was skipped. A name the import
        lacks still claims nothing: Maya renames only a name a node already
        holds, and a later-numbered object of the import is another's.
        Fixed: 2026-12-03"""
        cmds.polyCube(name="Crate01")  # the last send's object holds the name
        master = cmds.polyCube(name="Crate01")[0]
        self.assertEqual(master, "Crate02")
        member = cmds.polyCube(name="Crate01FBXASC046001")[0]
        other = cmds.polyCube(name="BoxFBXASC046003")[0]  # Box.003, no member
        path = self._manifest([["Crate01", "Crate01.001"], ["Box.002", "Lamp"]])
        engine = BlenderSceneImport()

        with self.assertLogs(engine.logger, level=logging.WARNING) as caught:
            rebuilt = engine._apply_instance_manifest(
                path, [master, member, other], strict=False, carrier="fbx"
            )

        self.assertEqual(rebuilt, 1)
        shared = [
            cmds.ls(cmds.listRelatives(t, shapes=True, fullPath=True)[0], uuid=True)
            for t in (master, member)
        ]
        self.assertEqual(shared[0], shared[1], "the renamed member's set is shared")
        self.assertEqual(len(caught.output), 1, caught.output)
        self.assertIn("Box.002", caught.output[0])
        self.assertEqual(
            len(cmds.listRelatives(other, shapes=True) or []), 1, "left as it landed"
        )

    def test_a_send_names_its_members_as_blender_spells_them(self):
        """Blender's send records each member as Blender spells it, as every other
        section of its sidecar does, and Maya's FBX importer lands ``Box.001`` as
        ``BoxFBXASC046001``. The replay runs before the import's names are
        repaired, so it matches each member as the carrier spells it, and names
        a member it cannot find as the sidecar does. Added: 2026-12-03"""
        master = cmds.polyCube(name="BoxFBXASC046001")[0]
        stray = cmds.polyCube(name="BoxFBXASC046002")[0]
        stray_shape = cmds.listRelatives(stray, shapes=True, fullPath=True)[0]
        lone = cmds.polyCube(name="BoxFBXASC046003")[0]
        path = self._manifest([["Box.001", "Box.002"], ["Box.003", "Gone.001"]])
        engine = BlenderSceneImport()

        with self.assertLogs(engine.logger, level=logging.WARNING) as caught:
            rebuilt = engine._apply_instance_manifest(
                path, [master, stray, lone], strict=False, carrier="fbx"
            )

        self.assertEqual(rebuilt, 1)
        self.assertFalse(cmds.objExists(stray_shape), "its own shape is gone")
        shared = [
            cmds.ls(cmds.listRelatives(t, shapes=True, fullPath=True)[0], uuid=True)
            for t in (master, stray)
        ]
        self.assertEqual(shared[0], shared[1])
        self.assertEqual(len(caught.output), 1, caught.output)
        self.assertIn("Gone.001", caught.output[0])
        self.assertNotIn("FBXASC", caught.output[0])

    def test_a_member_that_already_shares_is_left_alone(self):
        master = cmds.polyCube(name="inst_master")[0]
        shape = cmds.listRelatives(master, shapes=True, fullPath=True)[0]
        follower = cmds.group(empty=True, name="inst_follower")
        cmds.parent(shape, follower, add=True, shape=True)
        path = self._manifest([["inst_master", "inst_follower"]])

        rebuilt = BlenderSceneImport()._apply_instance_manifest(
            path, [master, follower, shape]
        )

        self.assertEqual(rebuilt, 0, "nothing needed rebuilding")
        kept = cmds.listRelatives(follower, shapes=True, fullPath=True) or []
        self.assertEqual(len(kept), 1, "the follower kept exactly its one shape")
        self.assertEqual(
            cmds.ls(kept[0], uuid=True),
            cmds.ls(shape, uuid=True),
            "and it is still the master's shape, not a copy",
        )

    def test_a_de_shared_member_is_re_instanced_onto_the_master(self):
        master = cmds.polyCube(name="inst_master")[0]
        shape = cmds.listRelatives(master, shapes=True, fullPath=True)[0]
        # What Maya's importer produces for the members it breaks: an independent
        # shape of its own, and no shading assignment.
        stray = cmds.polyCube(name="inst_stray")[0]
        stray_shape = cmds.listRelatives(stray, shapes=True, fullPath=True)[0]
        path = self._manifest([["inst_master", "inst_stray"]])

        rebuilt = BlenderSceneImport()._apply_instance_manifest(
            path, [master, stray, shape, stray_shape]
        )

        self.assertEqual(rebuilt, 1)
        self.assertFalse(cmds.objExists(stray_shape), "its own shape is gone")
        shapes = cmds.listRelatives(stray, shapes=True, fullPath=True) or []
        self.assertEqual(len(shapes), 1)
        self.assertEqual(cmds.ls(shapes[0], uuid=True), cmds.ls(shape, uuid=True))

    def test_every_member_of_a_rebuilt_group_keeps_its_shading(self):
        """An instanced shape is shaded per instance PATH, and adding an instance
        renumbers those entries -- so the members that arrived CORRECTLY shared are
        the ones at risk, not just the one being rebuilt. Measured on the production
        module: 105 rebuilt instances stranded 321 paths with no shading at all, and
        Maya's exporter then covered them with a `Default_Material` that compounded
        one material per round trip.
        """
        master = cmds.polyCube(name="inst_master")[0]
        shape = cmds.listRelatives(master, shapes=True, fullPath=True)[0]
        sg = cmds.sets(
            name="inst_SG", renderable=True, noSurfaceShader=True, empty=True
        )
        shader = cmds.shadingNode("lambert", asShader=True, name="inst_shader")
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(master, edit=True, forceElement=sg)
        # A member the carrier already shared, shaded through its own instance entry.
        shared = cmds.group(empty=True, name="inst_shared")
        cmds.parent(shape, shared, add=True, shape=True)
        cmds.sets(shared, edit=True, forceElement=sg)
        # And one the importer de-shared: its own shape, and no shading at all.
        stray = cmds.polyCube(name="inst_stray")[0]
        path = self._manifest([["inst_master", "inst_shared", "inst_stray"]])

        BlenderSceneImport()._apply_instance_manifest(
            path, cmds.ls(type="transform") + cmds.ls(type="mesh")
        )

        for transform in (master, shared, stray):
            with self.subTest(transform=transform):
                shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
                self.assertEqual(len(shapes), 1)
                self.assertTrue(
                    cmds.listSets(object=shapes[0], type=1),
                    f"{transform} lost its shading to the rebuild",
                )

    def test_the_master_is_the_shape_the_most_instances_already_use(self):
        """The sidecar's member order is just an order. On this route the carrier has
        already shared most of a group, so the first member may be one the importer
        DE-shared -- it has neither the shape the others use nor any shading to give
        them, and treating it as master re-parents every member that arrived correct
        (measured: one hop listed `ASSET_001` first and the next `ASSET_001_001`,
        which left 105 transforms with no shading at all).
        """
        kept = cmds.polyCube(name="inst_kept")[0]
        shape = cmds.listRelatives(kept, shapes=True, fullPath=True)[0]
        sg = cmds.sets(
            name="inst_SG", renderable=True, noSurfaceShader=True, empty=True
        )
        shader = cmds.shadingNode("lambert", asShader=True, name="inst_shader")
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(kept, edit=True, forceElement=sg)
        for name in ("inst_share_a", "inst_share_b"):
            other = cmds.group(empty=True, name=name)
            cmds.parent(shape, other, add=True, shape=True)
            cmds.sets(other, edit=True, forceElement=sg)
        # The de-shared one, and FIRST in the group -- unshaded, its own shape.
        stray = cmds.polyCube(name="inst_aaa_stray")[0]
        stray_shape = cmds.listRelatives(stray, shapes=True, fullPath=True)[0]
        path = self._manifest(
            [["inst_aaa_stray", "inst_kept", "inst_share_a", "inst_share_b"]]
        )

        rebuilt = BlenderSceneImport()._apply_instance_manifest(
            path, cmds.ls(type="transform") + cmds.ls(type="mesh")
        )

        self.assertEqual(rebuilt, 1, "only the de-shared member needed rebuilding")
        self.assertFalse(cmds.objExists(stray_shape))
        for transform in (stray, kept, "inst_share_a", "inst_share_b"):
            with self.subTest(transform=transform):
                shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
                self.assertEqual(len(shapes), 1)
                self.assertEqual(
                    cmds.ls(shapes[0], uuid=True), cmds.ls(shape, uuid=True)
                )
                self.assertTrue(
                    cmds.listSets(object=shapes[0], type=1),
                    f"{transform} has no shading after the rebuild",
                )

    def test_a_per_face_split_survives_the_rebuild_on_every_member(self):
        """Linked duplicates whose mesh carries two materials split by faces.

        The shading snapshot used to keep ONE shading group per member and re-assert
        it whole-object, so a Wood + Metal set came back all one material (measured:
        every member `{MetalSG: all}`). The member the carrier already shared keeps
        its split through its own instance path, and the de-shared stray -- which
        arrives unshaded -- takes the group's split, not one of its materials.
        """
        from mayatk.mat_utils._mat_utils import MatUtils

        sgs = {}
        for name in ("Wood", "Metal"):
            shader = cmds.shadingNode("lambert", asShader=True, name=f"{name}_mat")
            sgs[name] = cmds.sets(
                name=f"{name}SG", renderable=True, noSurfaceShader=True, empty=True
            )
            cmds.connectAttr(f"{shader}.outColor", f"{sgs[name]}.surfaceShader")
        master = cmds.polyCube(name="inst_master")[0]
        shape = cmds.listRelatives(master, shapes=True, fullPath=True)[0]
        shared = cmds.group(empty=True, name="inst_shared")
        cmds.parent(shape, shared, add=True, shape=True)
        for transform in (master, shared):
            cmds.sets(f"{transform}.f[0:2]", edit=True, forceElement=sgs["Wood"])
            cmds.sets(f"{transform}.f[3:5]", edit=True, forceElement=sgs["Metal"])
        stray = cmds.polyCube(name="inst_stray")[0]
        stray_shape = cmds.listRelatives(stray, shapes=True, fullPath=True)[0]
        cmds.sets(stray_shape, remove="initialShadingGroup")
        path = self._manifest([["inst_master", "inst_shared", "inst_stray"]])

        rebuilt = BlenderSceneImport()._apply_instance_manifest(
            path, cmds.ls(type="transform") + cmds.ls(type="mesh")
        )

        self.assertEqual(rebuilt, 1)
        split = {sgs["Wood"]: [0, 1, 2], sgs["Metal"]: [3, 4, 5]}
        for transform in (master, shared, stray):
            with self.subTest(transform=transform):
                got = MatUtils.get_shading_assignments(transform)
                self.assertEqual(
                    {sg: faces and sorted(faces) for sg, faces in got.items()},
                    split,
                    f"{transform} lost its per-face split to the rebuild",
                )

    def test_replaying_twice_changes_nothing_the_second_time(self):
        cmds.polyCube(name="inst_master")
        stray = cmds.polyCube(name="inst_stray")[0]
        path = self._manifest([["inst_master", "inst_stray"]])
        engine = BlenderSceneImport()

        first = engine._apply_instance_manifest(path, cmds.ls(type="transform"))
        second = engine._apply_instance_manifest(path, cmds.ls(type="transform"))

        self.assertEqual((first, second), (1, 0))
        self.assertEqual(len(cmds.listRelatives(stray, shapes=True) or []), 1)


class TestUsdWrapperCollapse(MayaTkTestCase):
    """The inert transform a USD round trip nests around an object.

    A Maya transform and its shape cross to Blender as one object and come back as
    a transform INSIDE a transform. Measured on a production module, the same four
    lights nested one level deeper on EVERY round trip, so it is unbounded rather
    than cosmetic.
    """

    def _nested(self, name, inner_identity=True):
        """``<name>/<name>/shape`` -- what the round trip produces.

        Long paths throughout: the whole point of the fixture is two nodes that
        share a short name, so every query here has to say which one it means.
        """
        outer = cmds.ls(cmds.group(empty=True, name=name), long=True)[0]
        cmds.setAttr(f"{outer}.translateX", 5)
        inner = cmds.ls(
            cmds.group(empty=True, name=name + "__inner", parent=outer), long=True
        )[0]
        if not inner_identity:
            cmds.setAttr(f"{inner}.translateY", 3)
        cube = cmds.polyCube(name="tmp_geo")[0]
        shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
        cmds.parent(shape, inner, add=True, shape=True)
        cmds.delete(cube)
        cmds.rename(inner, name)
        return outer, f"{outer}|{name}"

    def test_the_inert_inner_level_is_removed_and_the_shape_lifted(self):
        outer, _ = self._nested("rt_light")
        before = cmds.xform(outer, query=True, matrix=True, worldSpace=True)

        removed = BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform"))

        self.assertEqual(removed, 1)
        kids = cmds.listRelatives(outer, children=True, fullPath=True) or []
        self.assertEqual(len(kids), 1)
        self.assertTrue(cmds.ls(kids[0], shapes=True), "the shape was lifted")
        self.assertEqual(
            cmds.xform(outer, query=True, matrix=True, worldSpace=True),
            before,
            "an identity level cannot move anything",
        )

    def test_an_inert_parent_is_removed_without_moving_or_rekeying_its_child(self):
        """The other branch: the OUTER level is the inert one. Reparenting is
        RELATIVE because the parent is identity, so the child's own local values
        are already world-correct under the grandparent -- a non-relative reparent
        would recompute and write them, which fights a keyed channel for no gain.
        """
        grandparent = cmds.ls(cmds.group(empty=True, name="rt_gp"), long=True)[0]
        cmds.setAttr(f"{grandparent}.translateZ", 7)
        wrapper = cmds.ls(
            cmds.group(empty=True, name="rt_wrap", parent=grandparent), long=True
        )[0]
        inner = cmds.ls(
            cmds.group(empty=True, name="rt_wrap__inner", parent=wrapper), long=True
        )[0]
        cmds.setAttr(f"{inner}.translateX", 4)
        cmds.setKeyframe(inner, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(inner, attribute="translateY", time=24, value=9)
        cmds.rename(inner, "rt_wrap")
        inner = f"{wrapper}|rt_wrap"
        before = cmds.xform(inner, query=True, matrix=True, worldSpace=True)
        # By UUID: the child ends up at the path the WRAPPER held, so a name or
        # path check cannot tell which of the two survived.
        child_id = cmds.ls(inner, uuid=True)
        wrapper_id = cmds.ls(wrapper, uuid=True)

        removed = BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform"))

        self.assertEqual(removed, 1)
        self.assertEqual(cmds.ls(wrapper_id), [], "the inert level is gone")
        moved = f"{grandparent}|rt_wrap"
        self.assertEqual(
            cmds.ls(moved, uuid=True),
            child_id,
            "and the child took its own name back",
        )
        self.assertEqual(
            cmds.xform(moved, query=True, matrix=True, worldSpace=True),
            before,
            "the child must not move",
        )
        self.assertEqual(
            cmds.keyframe(f"{moved}.translateY", query=True, valueChange=True),
            [0.0, 9.0],
            "and must keep its keys, unrewritten",
        )

    def test_the_flatten_group_around_a_skeleton_root_is_left_alone(self):
        """The FBX export flatten deliberately builds ``<mesh>_skeleton_GRP``
        holding ``<mesh>_skeleton``; collapsing that would delete a real group. The
        names differ by more than a ``_NNN``, which is what keeps it out."""
        group = cmds.ls(cmds.group(empty=True, name="rt_skeleton_GRP"), long=True)[0]
        cmds.select(clear=True)
        joint = cmds.joint(name="rt_skeleton")
        cmds.parent(joint, group)

        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )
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
        for time, value in ((1, -3.05e-5), (12, 3.05e-5), (24, wrapper_motion)):
            cmds.setKeyframe(wrapper, attribute="translateX", time=time, value=value)
        cmds.select(clear=True)
        root = cmds.joint(name=name + "_j")
        root = cmds.ls(cmds.parent(root, wrapper, relative=True)[0], long=True)[0]
        for time in (1, 24):
            cmds.setKeyframe(root, attribute="translateX", time=time, value=-47.37)
        cmds.select(clear=True)
        leaf = cmds.joint(name=name + "_jnt_1", position=(0, 2, 0))
        cmds.parent(leaf, root, relative=True)
        mesh = cmds.polyCube(name=name + "_geo")[0]
        skin = cmds.skinCluster([root + "|" + leaf, root], mesh, toSelectedBones=True)[
            0
        ]
        root = cmds.ls(cmds.rename(root, name), long=True)[0]
        return grandparent, wrapper, root, skin

    def test_an_import_keeps_the_armature_transform_around_its_root_joint(self):
        """A Blender armature OBJECT lands as a transform holding its same-named
        root joint, and the return leg's rig ids (``<armature>/<bone>``) resolve
        through that transform (``TestUsdContainerSkeletons``) -- so the IMPORT's
        pass leaves the pair alone, however inert the transform is."""
        grandparent, wrapper, root, _ = self._skeleton_wrapper("rt_kept_skeleton")

        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )
        self.assertEqual(cmds.nodeType(f"{wrapper}|rt_kept_skeleton"), "joint")

    def test_the_pull_folds_a_noise_keyed_wrapper_around_a_skeleton_root(self):
        """The skeleton half of the round-trip accretion (BACKLOG 2026-09-21, S1),
        folded where it is CREATED: the pull's scratch scene (``joints=True``).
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

        removed = BlenderSceneImport.collapse_nested_levels(
            cmds.ls(type="transform"), joints=True
        )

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
        contribution, not nothing. The USD route stamps a hidden object's prim
        ``invisible`` and mayaUsd lands it as ``.visibility`` off, so removing
        such a level would UNHIDE what it holds: the parent branch (a hidden
        wrapper around a same-named joint) and the child branch (a hidden
        identity level holding a shape) alike."""
        _, wrapper, root, _ = self._skeleton_wrapper("rt_hidden_skeleton")
        cmds.setAttr(f"{wrapper}.visibility", False)
        outer, inner = self._nested("rt_hidden_light")
        cmds.setAttr(f"{inner}.visibility", False)

        # Each branch through the pass that reaches it: the pull folds wrappers
        # around joints, the import folds transform pairs.
        self.assertEqual(
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
            0,
        )
        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )
        self.assertFalse(cmds.getAttr(f"{wrapper}.visibility"))
        self.assertTrue(cmds.objExists(inner), "the hidden inner level stays")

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
            # The object flag names it: its short name is shared with its parent.
            "rt_driven": lambda n: cmds.expression(string="translateY = 0;", object=n),
        }
        for name, place in cases.items():
            with self.subTest(case=name):
                outer, inner = self._nested(name)
                place(inner)
                self.assertEqual(
                    BlenderSceneImport()._collapse_usd_wrappers(
                        cmds.ls(type="transform")
                    ),
                    0,
                )
                self.assertTrue(cmds.objExists(inner), f"{name}: the level went")
                cmds.delete(outer)

    def _authored_pair(self, outer_name, inner_name):
        """``<outer_name>/<inner_name>/shape``, the inner level at identity under
        an outer one placed off the origin -- what the USD return leg makes of an
        authored Blender Empty holding a mesh object at its origin. Measured 2026-09-23 through the real route (a fresh
        Blender's ``btk.UsdUtils.export`` with the interchange options, then
        ``cmds.file(i=True, **UsdUtils.file_options())``): Empty ``Crate`` holding
        mesh ``Crate.001`` lands as ``Crate|Crate_001|Crate_001Shape``."""
        outer = cmds.ls(cmds.group(empty=True, name=outer_name), long=True)[0]
        cmds.setAttr(f"{outer}.translateX", 5)
        cube = cmds.polyCube(name=inner_name)[0]
        inner = cmds.ls(cmds.parent(cube, outer, relative=True)[0], long=True)[0]
        return outer, inner

    def test_an_authored_pair_named_apart_by_a_suffix_is_never_a_wrapper(self):
        """A carrier splits ONE object into two levels of ONE name; Blender's
        object names are unique, so a pair whose names differ at all -- by a
        ``_NNN`` included -- is two authored objects. Folding the inner one
        deleted a real mesh object (its keys and records with it); folding the
        outer one deleted a real group (BACKLOG 2026-09-23)."""
        outer, inner = self._authored_pair("rt_crate", "rt_crate_001")
        inner_id = cmds.ls(inner, uuid=True)
        # The OUTER-inert branch: a child that moves keeps the parent inert-only.
        door, leaf = self._authored_pair("rt_door", "rt_door_01")
        cmds.setAttr(f"{door}.translateX", 0)
        cmds.setKeyframe(leaf, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(leaf, attribute="translateY", time=12, value=4)
        door_id = cmds.ls(door, uuid=True)

        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )
        self.assertEqual(
            cmds.ls(inner_id, long=True), [inner], "the authored mesh object went"
        )
        shapes = cmds.listRelatives(inner, shapes=True, fullPath=True) or []
        self.assertEqual(
            len(cmds.ls(shapes, type="mesh")), 1, "the mesh shape left its object"
        )
        self.assertEqual(cmds.ls(door_id, long=True), [door], "the authored group went")

    def test_the_pull_never_folds_a_transform_pair(self):
        """The pull's pass (``joints=True``) exists for ONE accretion: the
        transform a Blender armature object lands as, around its same-named root
        joint. Transform pairs are the import's to fold, before the scene ever
        reaches a pull -- so on the pull a same-named pair is authored Maya
        structure (Maya allows the repeat), and dissolving it lost a real group."""
        outer, inner = self._nested("rt_authored_twin")
        outer_id = cmds.ls(outer, uuid=True)
        inner_id = cmds.ls(inner, uuid=True)

        self.assertEqual(
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
            0,
        )
        self.assertEqual(len(cmds.ls(outer_id)), 1)
        self.assertEqual(len(cmds.ls(inner_id)), 1)

    def test_a_wrapper_with_real_motion_around_a_skeleton_root_is_left_alone(self):
        """Motion past the noise floor has to be composed, not dropped."""
        self._skeleton_wrapper("rt_moving_skeleton", wrapper_motion=2.0)

        self.assertEqual(
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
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
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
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
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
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
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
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
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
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
            BlenderSceneImport.collapse_nested_levels(
                cmds.ls(type="transform"), joints=True
            ),
            0,
        )
        self.assertTrue(cmds.objExists(wrapper))

    def test_a_level_that_is_not_inert_is_left_alone(self):
        """Neither side identity means removing one would have to COMPOSE their
        transforms, which is a bake rather than a reparent."""
        self._nested("rt_moved", inner_identity=False)

        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )

    def test_a_keyed_inner_level_is_left_alone(self):
        """Keys that MOVE it. A curve held at the channel's default within the
        noise floor moves nothing and does not count (see the skeleton tests)."""
        outer, inner = self._nested("rt_keyed")
        cmds.setKeyframe(inner, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(inner, attribute="translateX", time=24, value=5)

        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )

    def test_differently_named_levels_are_left_alone(self):
        outer = cmds.group(empty=True, name="rt_outer")
        cmds.group(empty=True, name="rt_unrelated", parent=outer)

        self.assertEqual(
            BlenderSceneImport()._collapse_usd_wrappers(cmds.ls(type="transform")), 0
        )

    def test_running_twice_changes_nothing_the_second_time(self):
        self._nested("rt_twice")
        engine = BlenderSceneImport()

        first = engine._collapse_usd_wrappers(cmds.ls(type="transform"))
        second = engine._collapse_usd_wrappers(cmds.ls(type="transform"))

        self.assertEqual((first, second), (1, 0))


class TestImportedNameCleanup(MayaTkTestCase):
    """``_clean_import_residue``: what Maya's FBX importer escapes, undone.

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

        BlenderSceneImport()._clean_import_residue([node], [node, shape])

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

    def test_escaped_names_are_repaired_and_the_paths_come_back_fresh(self):
        parent = cmds.group(empty=True, name="rt_GRP")
        node = cmds.polyCube(name="tmp_cube")[0]
        node = cmds.ls(cmds.parent(node, parent)[0], long=True)[0]
        node = cmds.ls(cmds.rename(node, "WIRE_LOOMSFBXASC046001"), long=True)[0]
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]

        out = BlenderSceneImport()._clean_import_residue([node], [parent, node, shape])

        self.assertFalse(cmds.objExists(node), "the escaped path is gone")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].rsplit("|", 1)[-1], "WIRE_LOOMS_001")
        self.assertEqual(
            cmds.listRelatives(out[0], shapes=True)[0],
            # Maya's own spelling (``pCube1`` -> ``pCubeShape1``): the trailing
            # digits stay last, which is what ``Naming.conform_shape_names`` writes.
            "WIRE_LOOMS_Shape001",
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

        BlenderSceneImport()._clean_import_residue([node], [node, dead, live, sink, *textures])
        self.assertEqual(
            sorted(cmds.ls("rt_only*", "rt_both*", "rt_loose")), ["rt_both", "rt_both_uv", "rt_loose"]
        )

        self.assertFalse(cmds.objExists(dead), "the orphaned remap survived")
        self.assertTrue(cmds.objExists(live), "a wired remap must not be swept")

    def test_all_zero_shear_curves_the_carrier_cannot_have_sent_are_removed(self):
        """FBX has no shear channel, so a shear CURVE on an FBX import was made by
        decomposing a sampled matrix downstream. One that never leaves zero is that
        decomposition's denormal residue: measured, 9 curves of 4742 keys each at
        -3.7e-30, appearing on some conversions and not others, which is what kept
        an otherwise-settled round trip from reaching a fixed point.
        """
        node = cmds.polyCube(name="shear_cube")[0]
        for frame, value in ((1, -3.6977854932234942e-30), (24, -3.69e-30)):
            cmds.setKeyframe(node, attribute="shearXY", time=frame, value=value)
        # A shear curve carrying a real value came from somewhere else and stays.
        for frame, value in ((1, 0.0), (24, 0.5)):
            cmds.setKeyframe(node, attribute="shearYZ", time=frame, value=value)

        removed = BlenderSceneImport()._strip_fabricated_shear([node])

        self.assertEqual(removed, 1)
        self.assertIsNone(
            cmds.keyframe(f"{node}.shearXY", query=True, timeChange=True),
            "the all-zero curve survived",
        )
        self.assertEqual(
            cmds.keyframe(f"{node}.shearYZ", query=True, timeChange=True),
            [1.0, 24.0],
            "a shear curve with a real value must not be swept with it",
        )

    def test_a_curve_that_also_drives_something_else_is_left_alone(self):
        """One animCurve can drive more than one plug. Deleting it because ONE of
        them is shear would take the other channel's animation with it."""
        node = cmds.polyCube(name="shear_shared")[0]
        for frame, value in ((1, 0.0), (24, 0.0)):
            cmds.setKeyframe(node, attribute="shearXY", time=frame, value=value)
        curve = cmds.listConnections(
            f"{node}.shearXY", source=True, destination=False, type="animCurve"
        )[0]
        cmds.connectAttr(f"{curve}.output", f"{node}.translateX", force=True)

        self.assertEqual(BlenderSceneImport()._strip_fabricated_shear([node]), 0)
        self.assertTrue(cmds.objExists(curve), "it drives translateX too")

    def test_an_unanimated_shear_channel_is_not_touched(self):
        node = cmds.polyCube(name="shear_static")[0]
        self.assertEqual(BlenderSceneImport()._strip_fabricated_shear([node]), 0)

    # -- channels only float noise moves, and baked keys (2026-12-07) ----------
    def _dense(self, plug, value_at, frames=range(1, 101)):
        for frame in frames:
            cmds.setKeyframe(plug, time=frame, value=value_at(frame), inTangentType="linear", outTangentType="linear")

    def _keys(self, plug):
        return cmds.keyframe(plug, query=True, keyframeCount=True) or 0

    def test_a_channel_only_float_noise_moves_is_held_still(self):
        """A carrier samples a still part through float32 matrices: the import
        keyed the steps left of that (3e-5 to 1.2e-4 cm), other ones each trip,
        so a rigged scene never settled. The floor is the USD route's
        (``collapse_static_xforms``)."""
        part = cmds.polyCube(name="still_part")[0]
        wobble = lambda size: lambda frame: size * (frame % 3 - 1)  # noqa: E731
        self._dense(f"{part}.translateX", lambda frame: frame * 0.1)
        self._dense(f"{part}.translateY", lambda frame: 1500.0 + wobble(1.2e-4)(frame))
        self._dense(f"{part}.rotateZ", lambda frame: 30.0 + wobble(1e-4)(frame))
        self._dense(f"{part}.scaleX", lambda frame: 2.0 + wobble(1e-6)(frame))
        # What moves a twentieth of a millimeter moves.
        self._dense(f"{part}.translateZ", wobble(2.5e-3))
        # Judged in the world: this one's parent is a hundred times its size.
        big = cmds.group(empty=True, name="still_big")
        cmds.setAttr(f"{big}.scale", 100, 100, 100)
        inside = cmds.parent(cmds.polyCube(name="still_inside")[0], big, relative=True)[0]
        self._dense(f"{inside}.translateX", wobble(2.5e-5))
        # A curve something else reads too is not this pass's to take.
        self._dense(f"{inside}.translateY", wobble(1e-7))
        (shared,) = cmds.listConnections(f"{inside}.translateY", type="animCurve")
        cmds.connectAttr(f"{shared}.output", f"{part}.visibility")

        self.assertEqual(BlenderSceneImport()._hold_still_channels([part, big, inside]), 3)

        self.assertEqual([self._keys(f"{part}.{a}") for a in ("translateY", "rotateZ", "scaleX")], [0, 0, 0])
        self.assertEqual([self._keys(f"{part}.{a}") for a in ("translateX", "translateZ")], [100, 100])
        self.assertEqual([self._keys(f"{inside}.{a}") for a in ("translateX", "translateY")], [100, 100])
        self.assertAlmostEqual(cmds.getAttr(f"{part}.translateY"), 1500.0, delta=2e-4)
        self.assertAlmostEqual(cmds.getAttr(f"{part}.rotateZ"), 30.0, delta=2e-4)
        self.assertAlmostEqual(cmds.getAttr(f"{part}.scaleX"), 2.0, delta=2e-6)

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
                BlenderSceneImport()._reduce_keys([part], "extremes")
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

        BlenderSceneImport()._clean_import_residue([node], [node, shape])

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

        BlenderSceneImport()._clean_import_residue([mine], [mine])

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

        BlenderSceneImport()._clean_import_residue(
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

        BlenderSceneImport()._clean_import_residue(nodes, nodes)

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
        out = BlenderSceneImport()._clean_import_residue([node], [node, shape])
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
        node = cmds.shadingNode("setRange", asUtility=True, name="rt_setRange")
        self.assertFalse(
            BlenderSceneImport._is_wired(node),
            "a utility node wired only into the default render list is unused",
        )
        target = cmds.shadingNode("multiplyDivide", asUtility=True, name="rt_mult")
        cmds.connectAttr(f"{node}.outValueX", f"{target}.input1X")
        self.assertTrue(BlenderSceneImport._is_wired(node))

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

        BlenderSceneImport()._purge_orphans([phong])

        self.assertFalse(cmds.objExists(phong))
        self.assertFalse(cmds.objExists(rng), "the orphaned remap survived the purge")
        self.assertFalse(cmds.objExists(rough))


class _StubbedImport(BlenderSceneImport):
    """Blender run + FBX import + GameShader stubbed; manifest apply is REAL."""

    calls = {}

    @staticmethod
    def _run_script(
        app_exe, script_text, *, artifact, timeout, env=None, on_output=None
    ):
        calls = _StubbedImport.calls
        calls["runs"] = calls.get("runs", 0) + 1
        with open(artifact, "wb") as fh:  # the Blender side "produces" the FBX
            fh.write(b"fbx-bytes")
        with open(artifact + ".manifest.json", "w") as mf:
            json.dump(calls["manifest"], mf)
        return ptk.ScriptRunResult(artifact, 0, "stub", 0.1, "stub.py")

    def require_blender(self):
        return "stub_blender"

    def _import_fbx(self, fbx_path, fbx_options=None):
        calls = _StubbedImport.calls
        calls["fbx"] = fbx_path
        calls["fbx_options"] = fbx_options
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
        if name == "M_unclass":
            return None  # "nothing classified" -- keep the FBX material
        # Cheap stand-in for the GameShader network: shader + SG, no textures.
        shader = cmds.shadingNode("standardSurface", asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        return sg


class TestApplySceneManifest(MayaTkTestCase):
    """``_apply_scene_manifest``: manifest record first, the USD stage as fallback."""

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
        got = BlenderSceneImport()._apply_scene_manifest(manifest, None)
        self.assertEqual(got["fps"], 30.0)
        self.assertEqual(cmds.currentUnit(q=True, time=True), "ntsc")
        q = lambda **k: cmds.playbackOptions(q=True, **k)  # noqa: E731
        self.assertEqual(
            (q(min=True), q(max=True), q(ast=True), q(aet=True)),
            (10.0, 90.0, 5.0, 100.0),
        )
        self.assertEqual(cmds.currentTime(q=True), 42.0)

    def test_missing_everything_is_a_silent_noop(self):
        self.assertEqual(BlenderSceneImport()._apply_scene_manifest(None, None), {})
        self.assertEqual(
            BlenderSceneImport()._apply_scene_manifest(
                os.path.join(self.tmp, "nope.json"), None
            ),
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
        got = BlenderSceneImport()._apply_scene_manifest(None, usd)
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
    """``_apply_scene_data``: names through the importer's spelling, scoped to
    the imported nodes, claims only where the receiving curve has a key -- and
    every other portable record through the same engine."""

    def test_names_resolve_through_the_fbx_importer_spelling(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        # "Cube.001" arrives FBXASC-encoded; "Lamp" arrives clash-renamed; a
        # bystander named exactly "Lamp" was already in the scene (not imported).
        dotted = cmds.polyCube(name="CubeFBXASC046001")[0]
        for f in (1, 24):
            cmds.setKeyframe(dotted, attribute="translateX", t=f, v=f)
        cmds.polyCube(name="Lamp")
        clash = cmds.polyCube(name="Lamp1")[0]
        path = self._manifest(
            {
                "version": ptk.HandoffManifest.VERSION,
                "shots": self._section(
                    ["Cube.001", "Lamp", "Ghost"],
                    keys={
                        "Cube.001": {"translateX": [[24.0, 0, "end"], [7.0, 0, "end"]]}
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

    def test_a_root_swaps_its_up_axis_channels_a_child_does_not(self):
        """Both exporters put ROOT objects through the Z-up -> Y-up crossing
        (measured on the FBX and USD pulls): a Blender root's ``location[2]``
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

    def test_usd_names_resolve_through_the_prim_spelling(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        chair = cmds.polyCube(name="Chair_001")[0]
        path = self._manifest({"version": ptk.HandoffManifest.VERSION, "shots": self._section(["Chair.001"])})
        BlenderSceneImport()._apply_scene_data(path, [chair], carrier="usd")
        self.assertEqual(ShotStore.active().shots[0].objects, cmds.ls(chair, long=True))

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

    def test_the_earlier_name_still_lands_and_counts(self):
        """``_apply_shots_manifest`` stays for the templates of an earlier release
        that call it across the package boundary."""
        chair = cmds.polyCube(name="Chair_001")[0]
        path = self._manifest({"version": ptk.HandoffManifest.VERSION, "shots": self._section(["Chair.001"])})
        self.assertEqual(
            BlenderSceneImport()._apply_shots_manifest(path, [chair], carrier="usd"), 1
        )

    def test_nothing_to_apply_is_a_silent_zero(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        engine = BlenderSceneImport()
        self.assertEqual(engine._apply_shots_manifest(None, []), 0)
        self.assertEqual(
            engine._apply_shots_manifest(os.path.join(self.tmp, "nope.json"), []), 0
        )
        self.assertEqual(
            engine._apply_shots_manifest(self._manifest({"version": ptk.HandoffManifest.VERSION}), []), 0
        )
        self.assertEqual(ShotStore.active().shots, [])


class TestSceneImportShots(_ShotsCase):
    """import_scene rebuilds the conversion's shots, unless told not to."""

    def setUp(self):
        super().setUp()
        _StubbedImport.calls = {}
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
        imported = _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)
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
        _StubbedImport().import_scene(
            self.src, via="fbx", use_cache=False, scene_data=False
        )
        self.assertEqual(ShotStore.active().shots, [])


class TestConversionTemplateShots(unittest.TestCase):
    """The Blender-side conversion templates carry the scene's records -- its
    shots, its emissive groups -- through blendertk."""

    def test_render_threads_the_toolkit_roots_for_the_scene_data_pass(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        for via in ("fbx", "usd"):
            with self.subTest(via=via):
                script = eng.render_script(r"C:\scenes\s.blend", r"C:\tmp\out", via=via)
                self.assertNotIn("__EXTRA_SYS_PATH__", script)
                roots = ptk.HandoffBridge.import_roots("blendertk", "pythontk")
                self.assertIn(f"EXTRA_SYS_PATH = {roots!r}", script)
                self.assertIn("def scene_data_sections(bpy, spell):", script)
                self.assertIn("scene_data=scene_data", script)
                compile(script, f"_import_scene_{via}_rendered.py", "exec")

    def test_legacy_lightmap_folders_are_lifted_before_the_records_are_sent(self):
        """A file baked before 2026-09-23 carries its lightmap folder ON the
        markers, which ride the conversion's carrier, and the export bracket's
        stager that lifts it never runs in the conversion's own write: measured
        on the office module's pull, all 51 markers shipped their old folder
        and no record crossed. Each template lifts them first, then reads the
        records it sends (mirror of the Maya-side templates)."""
        import sys
        import types
        from unittest import mock

        calls = []

        class Records:
            @staticmethod
            def migrate_folder_hints():
                calls.append("lift")
                return []

        class Nodes:
            @staticmethod
            def transfer_sections(spell=None):
                calls.append("send")
                return {}

        names = (
            "blendertk",
            "blendertk.node_utils",
            "blendertk.node_utils.data_nodes",
            "blendertk.light_utils",
            "blendertk.light_utils.lightmap_baker",
            "blendertk.light_utils.lightmap_baker.lightmap_records",
        )
        stubs = {name: types.ModuleType(name) for name in names}
        stubs["blendertk.node_utils.data_nodes"].DataNodes = Nodes
        records_stub = stubs["blendertk.light_utils.lightmap_baker.lightmap_records"]
        records_stub.LightmapRecords = Records
        for name in ("_import_scene.py", "_import_scene_usd.py"):
            with self.subTest(template=name):
                tree = ast.parse(_template_text(si._TEMPLATE_DIR / name))
                fn = next(
                    node
                    for node in tree.body
                    if isinstance(node, ast.FunctionDef)
                    and node.name == "scene_data_sections"
                )
                ns = {"traceback": __import__("traceback"), "_extend_sys_path": str}
                exec(compile(ast.Module(body=[fn], type_ignores=[]), name, "exec"), ns)
                calls.clear()
                with mock.patch.dict(sys.modules, stubs):
                    ns["scene_data_sections"](None, str)
                self.assertEqual(calls, ["lift", "send"])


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

        stripped = BlenderSceneImport._restore_empty_groups(new_nodes)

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

        stripped = BlenderSceneImport._restore_empty_groups(
            cmds.ls("multi", dag=True, long=True)
        )

        self.assertEqual(stripped, 0)
        self.assertEqual(len(cmds.listRelatives(keep, shapes=True) or []), 1)
        self.assertEqual(len(cmds.listRelatives(multi, shapes=True) or []), 2)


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
            si.BlenderSceneImport._rebuild_material([color], "M_x", None, **kwargs)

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
        sg = si.BlenderSceneImport._rebuild_material(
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
        shader = self._shader(si.BlenderSceneImport._rebuild_material([], "M_bare", maps))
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
                self.assertTrue(si.BlenderSceneImport._rebuild_material([], name, stated, props=props))

    def test_a_stated_component_and_an_inversion_are_built_with_nodes(self):
        path = self._image("pack.png")
        maps = [
            {"channel": "roughness", "file": path, "output": "a", "scale": -1.0, "bias": 1.0},
            {"channel": "metallic", "file": path, "output": "b"},
        ]
        shader = self._shader(
            si.BlenderSceneImport._rebuild_material([], "M_stated", maps, shader_type="standard_surface")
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
            si.BlenderSceneImport._rebuild_material([], "M_flat", [], shader_type="standard_surface", props=self.PROPS)
        )
        self.assertEqual(cmds.nodeType(shader), "standardSurface")
        self._assert_values(self._values(shader, self.PROPS), self.PROPS)
        # A number makes nothing a cutout: thin walls are an opacity MAP's.
        self.assertFalse(cmds.getAttr(f"{shader}.thinWalled"))

    def test_values_alone_build_the_default_shader_with_what_its_graph_holds(self):
        shader = self._shader(si.BlenderSceneImport._rebuild_material([], "M_flat_game", [], props=self.PROPS))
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
        shader = self._shader(si.BlenderSceneImport._rebuild_material([], "M_solid", [], props=opaque))
        if cmds.nodeType(shader) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        self.assertEqual(MatUtils.get_stingray_opacity_mode(shader), "none")

    def test_a_value_is_set_beside_a_map_never_over_it(self):
        path = self._image("crate.png")
        maps = [{"channel": "baseColor", "file": path}]
        shader = self._shader(
            si.BlenderSceneImport._rebuild_material(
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
            si.BlenderSceneImport._rebuild_material(
                [named], "M_named", [], shader_type="standard_surface", props=self.PROPS
            )
        )
        self.assertTrue(cmds.listConnections(f"{shader}.specularRoughness", source=True, destination=False))
        self.assertAlmostEqual(cmds.getAttr(f"{shader}.metalness"), 0.35, places=6)

    def test_nothing_to_place_and_no_value_builds_nothing(self):
        self.assertIsNone(si.BlenderSceneImport._rebuild_material([], "M_none", [], props={}))

    def test_a_map_the_shader_cannot_take_is_said_with_who_can(self):
        path = self._image("pack.png")
        maps = [{"channel": "roughness", "file": path, "output": "g"}]
        with self.assertLogs(si._logger, level=logging.WARNING) as caught:
            sg = si.BlenderSceneImport._rebuild_material([], "M_refused", maps)
        if cmds.nodeType(self._shader(sg)) != "StingrayPBS":
            self.skipTest("StingrayPBS unavailable in this session")
        said = " ".join(caught.output)
        self.assertIn("M_refused: roughness:", said)
        self.assertIn("standardSurface", said)


class TestSceneImportOrchestration(MayaTkTestCase):
    """convert -> import -> manifest rebuild -> cleanup, against real nodes."""

    def setUp(self):
        super().setUp()
        _StubbedImport.calls = {}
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
        """Real nodes mimicking what the FBX importer creates: a two-material
        cube (per-face split), a fallback object whose material the importer
        renamed, and an untouched bystander."""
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
        mat_r = cmds.shadingNode("phong", asShader=True, name="M_renamed_by_importer")
        sg_r = cmds.sets(
            renderable=True,
            noSurfaceShader=True,
            empty=True,
            name="M_renamed_by_importerSG",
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
                # Fallback path: importer renamed the material -> object-level.
                {
                    "name": "M_fb",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objB"],
                    "carrier_material": "M_nowhere",
                },
                # All files gone -> named warning, nothing touched.
                {
                    "name": "M_gone",
                    "family": "pbr",
                    "maps": [],
                    "files": ["X:/missing.png"],
                    "objects": ["objC"],
                },
            ],
        }
        _StubbedImport.calls["import_result"] = self._build_imported_scene

        imported = _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)

        # Returns the transform subset (behavior parity with blendertk).
        self.assertEqual(sorted(imported), ["objA", "objB", "objC"])

        # Rebuilt from the on-disk file only for entries whose files exist.
        # Asserted WHOLE (files, name, maps, shader_type): the shader type must
        # reach the rebuilder, or the panel's choice is ignored.
        self.assertEqual(
            _StubbedImport.calls["created"],
            [
                ((), "M_test", [{"channel": "baseColor", "file": self.tex}], "stingray"),
                ((), "M_fb", [{"channel": "baseColor", "file": self.tex}], "stingray"),
            ],
        )

        # Primary swap: faces 0-2 moved to the rebuilt SG; faces 3-5 untouched.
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

        # Fallback: objB force-assigned to the rebuilt M_fb network (Maya
        # records renderable-set membership by SHAPE, not transform).
        fb_members = cmds.sets("M_fbSG", query=True) or []
        self.assertTrue(
            any(m.split("|")[-1].startswith("objB") for m in fb_members),
            fb_members,
        )

        # Intermediate payload removed on success.
        self.assertFalse(os.path.exists(_StubbedImport.calls["fbx"]))
        self.assertFalse(os.path.exists(_StubbedImport.calls["fbx"] + ".manifest.json"))

    def _apply(self, document, **kwargs):
        """Apply *document* as a sidecar to the scene ``_build_imported_scene``
        makes; the receiver's log lines."""
        nodes = self._build_imported_scene()
        artifacts = ptk.TempArtifacts("mtk_entry_apply", policy="scoped")
        self.addCleanup(artifacts.cleanup)
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(document, fh)
        engine = _StubbedImport()
        with self.assertLogs(engine.logger, level=logging.INFO) as caught:
            engine._apply_texture_manifest(manifest_path, nodes, **kwargs)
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

    def test_a_pulled_scenes_keys_are_reduced_and_a_sent_ones_are_not(self):
        """The conversion samples the scene per frame, so a pull reduces its keys
        (mirror of blendertk's); a hand-off a person sends keeps them."""
        from unittest import mock

        _StubbedImport.calls["manifest"] = {"version": ptk.HandoffManifest.VERSION}
        _StubbedImport.calls["import_result"] = self._build_imported_scene
        with mock.patch.object(_StubbedImport, "_reduce_keys") as reduce:
            _StubbedImport().import_scene(self.src, use_cache=False, cleanup=False)
            self.assertEqual([call.args[1] for call in reduce.call_args_list], ["extremes"])
            payload = _StubbedImport.calls["fbx"]
            reduce.reset_mock()
            _StubbedImport().import_scene(self.src, use_cache=False, reduce_keys=False)
            _StubbedImport().import_payload(payload)
            reduce.assert_not_called()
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
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]})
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
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]})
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
                said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]})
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
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]})
        ((files, _name, maps, shader),) = _StubbedImport.calls["created"]
        self.assertEqual((files, shader), ((), "standard_surface"))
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

    def test_an_entry_with_nothing_to_place_and_no_value_keeps_the_carriers_material(self):
        entry = {"name": "M_test", "family": "pbr", "maps": [], "objects": ["objA"]}
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]})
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
        said = self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]})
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
        self._apply(
            {"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, shader_type="standard_surface"
        )
        self.assertEqual(
            _StubbedImport.calls["created"], [((), "M_test", [color, inverted], "standard_surface")]
        )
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

    def test_the_default_shader_is_the_one_that_names_the_senders_own_images(self):
        """Stingray binds whole images alone: for a packed or an inverted one
        its engine writes others, so a scene that went there and back named
        files its materials never did. With no shader chosen such a material
        is a Standard Surface, which reads a component; a chosen one is kept.
        Added: 2026-12-06"""
        packed, gloss, metal = self._files(
            "mtk_entry_MetallicSmoothness.png", "mtk_entry_Glossiness.png", "mtk_entry_Metallic.png"
        )
        color = {"channel": "baseColor", "file": self.tex}
        maps = {
            "stingray": [color, {"channel": "metallic", "file": metal}],
            "standard_surface": [
                color,
                {"channel": "metallic", "file": packed, "output": "r"},
                {"channel": "roughness", "file": packed, "output": "a", "scale": -1.0, "bias": 1.0},
            ],
        }
        cases = [
            *((built, stated, {}) for built, stated in maps.items()),
            ("standard_surface", [color, {"channel": "roughness", "file": gloss, "scale": -1.0, "bias": 1.0}], {}),
            # A channel Stingray has no input for.
            ("standard_surface", [color, {"channel": "coat_weight", "file": metal}], {}),
            ("stingray", maps["standard_surface"], {"shader_type": "stingray"}),
        ]
        for built, stated, chosen in cases:
            with self.subTest(built=built, channels=[m["channel"] for m in stated], **chosen):
                _StubbedImport.calls.pop("created", None)
                cmds.file(new=True, force=True)
                entry = {"name": "M_test", "family": "pbr", "maps": stated, "objects": ["objA"]}
                self._apply({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, **chosen)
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

    def test_a_manifest_older_than_this_reader_reads_is_refused(self):
        """An older sidecar (its entries an older shape, its lights in other
        units) is refused, naming the range, and nothing is built from it."""
        (silent,) = self._files("mtk_entry_product.png")
        older = ptk.HandoffManifest.OLDEST - 1
        said = self._apply(
            {
                "version": older,
                "materials": [
                    {
                        "name": "M_test",
                        "fbx_material": "M_test",
                        "objects": ["objA"],
                        "files": [silent],
                        "slots": {"baseColor": silent},
                    }
                ],
            }
        )
        self.assertNotIn("created", _StubbedImport.calls)
        log = "\n".join(said)
        self.assertIn(f"version {older}", log)
        self.assertIn(f"{ptk.HandoffManifest.OLDEST} to {ptk.HandoffManifest.VERSION}", log)

    def test_a_manifest_of_a_version_this_reader_does_not_know_is_refused(self):
        said = self._apply(
            {
                "version": ptk.HandoffManifest.VERSION + 1,
                "materials": [{"name": "M_test", "family": "pbr", "maps": [], "files": [self.tex]}],
            }
        )
        self.assertNotIn("created", _StubbedImport.calls)
        log = "\n".join(said)
        self.assertIn(str(ptk.HandoffManifest.VERSION + 1), log)
        self.assertIn(f"{ptk.HandoffManifest.OLDEST} to {ptk.HandoffManifest.VERSION}", log)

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
            _StubbedImport()._apply_texture_manifest(
                manifest_path, nodes, shader_type="open_pbr"
            )
        finally:
            artifacts.cleanup()

        self.assertEqual(
            [call[3] for call in _StubbedImport.calls.get("created", [])],
            ["open_pbr"],
        )

    def test_usd_carrier_never_assigns_by_object_name(self):
        """Off a USD layer the bindings are exact per prim path; an entry whose
        shading group is not found is dropped, never rescued by short object
        name (ambiguous across hierarchies -- production, 2026-08-22)."""
        nodes = self._build_imported_scene()
        artifacts = ptk.TempArtifacts("mtk_usd_identity", policy="scoped")
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        entry = {
            "name": "M_orphan",
            "family": "pbr",
            "maps": [],
            "files": [self.tex],
            "objects": ["objB"],
            "carrier_material": "M_not_imported",
        }
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "materials": [entry]}, fh)
        try:
            _StubbedImport()._apply_texture_manifest(
                manifest_path, nodes, carrier="usd"
            )
            usd_sgs = set(cmds.listConnections("objBShape", type="shadingEngine") or [])
            _StubbedImport()._apply_texture_manifest(
                manifest_path, nodes, carrier="fbx"
            )
            fbx_sgs = set(cmds.listConnections("objBShape", type="shadingEngine") or [])
        finally:
            artifacts.cleanup()
        self.assertNotIn("M_orphanSG", usd_sgs, usd_sgs)
        self.assertIn("M_orphanSG", fbx_sgs, fbx_sgs)  # the FBX rescue still works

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
            _StubbedImport()._apply_texture_manifest(manifest_path, nodes)
        finally:
            artifacts.cleanup()

        self.assertTrue(cmds.objExists("M_test"), cmds.ls(materials=True))
        # The REBUILT network under the original name, not the purged phong.
        self.assertEqual(cmds.nodeType("M_test"), "standardSurface")
        self.assertFalse(cmds.objExists("M_test1"), "clash suffix left behind")
        # The shading group follows its shader so the pair stays legible.
        self.assertTrue(cmds.objExists("M_testSG"), cmds.ls(type="shadingEngine"))
        self.assertFalse(cmds.objExists("M_testSG1"))

    def test_name_reclaim_never_steals_a_live_name(self):
        """A still-assigned FBX material keeps its name; the rebuild yields.

        The object-level fallback runs precisely when the FBX material was NOT
        matched, so it may still be assigned elsewhere -- reclaiming its name
        would either fail or (worse) rename the wrong node.
        """
        nodes = self._build_imported_scene()
        cmds.sets(cmds.polyCube(name="elsewhere")[0], edit=True, forceElement="M_keepSG")
        artifacts = ptk.TempArtifacts("mtk_rebuild_live", policy="scoped")
        manifest_path = artifacts.path(extension=ptk.HandoffManifest.SUFFIX)
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": ptk.HandoffManifest.VERSION,
                    "materials": [
                        {
                            # Names the material that objA's OTHER slot still uses.
                            "name": "M_keep",
                            "family": "pbr",
                            "maps": [],
                            "files": [self.tex],
                            "objects": ["objA"],
                            "carrier_material": "no_such_material",
                        }
                    ],
                },
                fh,
            )
        try:
            _StubbedImport()._apply_texture_manifest(manifest_path, nodes)
        finally:
            artifacts.cleanup()

        # The live phong still owns the name; the rebuild kept its suffix.
        self.assertEqual(cmds.nodeType("M_keep"), "phong")
        self.assertTrue(cmds.objExists("M_keep1"))

    def test_unclassified_entry_keeps_fbx_material(self):
        _StubbedImport.calls["manifest"] = {
            "version": ptk.HandoffManifest.VERSION,
            "materials": [
                {
                    "name": "M_unclass",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objA"],
                    "carrier_material": "M_test",
                },
            ],
        }
        _StubbedImport.calls["import_result"] = self._build_imported_scene
        _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)
        # _rebuild_material returned None -> the FBX-carried phong survives.
        self.assertTrue(cmds.objExists("M_test"))
        self.assertEqual(cmds.nodeType("M_test"), "phong")

    def test_suffix_match_never_steals_a_sibling_entry(self):
        """A clash-renamed match ("M_test" -> importer's "M_test1") must not
        also claim "M_test2" -- that name is ANOTHER entry's exact target."""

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
                    "name": "M_two",
                    "family": "pbr",
                    "maps": [],
                    "files": [self.tex],
                    "objects": ["objD"],
                    "carrier_material": "M_test2",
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
        eng.import_scene(self.src, via="fbx", use_cache=False)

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
                for s in shape_of(cmds.sets("M_twoSG", query=True) or [])
            ),
            "entry M_test2 keeps its own SG",
        )
        # The load-bearing assertion: without the sibling guard, M_test's
        # suffix match empties M_test2SG first and M_two only lands via the
        # object-level RESCUE -- same end state, wrong path. Pin the path.
        self.assertTrue(
            any(
                "Rebuilt material M_two" in m and "shading group(s)" in m
                for m in records
            ),
            f"M_two must swap via the PRIMARY (SG) path, got: {records}",
        )

    def test_suffix_match_never_steals_an_untextured_scene_material(self):
        """An UNTEXTURED .blend sibling ("M_test2", no manifest entry) must not
        be claimed by "M_test"'s clash-rename suffix match: the manifest's
        ``scene_materials`` list marks it as its own real material."""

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
        _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)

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

        _StubbedImport().import_scene(self.src, via="fbx")
        self.assertEqual(_StubbedImport.calls["runs"], 1)
        _StubbedImport().import_scene(self.src, via="fbx")
        self.assertEqual(
            _StubbedImport.calls["runs"],
            1,
            "second identical import must NOT relaunch Blender",
        )
        _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)
        self.assertEqual(
            _StubbedImport.calls["runs"],
            2,
            "use_cache=False must force a fresh conversion",
        )

    def test_failure_keeps_intermediate_fbx(self):
        _StubbedImport.calls["manifest"] = {"version": ptk.HandoffManifest.VERSION, "materials": []}

        def boom():
            raise RuntimeError("import boom")

        _StubbedImport.calls["import_result"] = boom
        with self.assertRaises(RuntimeError):
            _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)
        kept = _StubbedImport.calls["fbx"]
        self.assertTrue(os.path.exists(kept), "intermediate FBX kept on failure")
        os.remove(kept)
        os.remove(kept + ".manifest.json")

    def test_malformed_manifest_never_aborts(self):
        _StubbedImport.calls["manifest"] = ["not", "a", "dict"]
        _StubbedImport.calls["import_result"] = self._build_imported_scene
        imported = _StubbedImport().import_scene(self.src, via="fbx", use_cache=False)
        self.assertEqual(sorted(imported), ["objA", "objB", "objC"])

    def test_import_fbx_resets_sticky_plugin_state(self):
        """The FBX plugin's import options are global + sticky: whatever the
        user's last interactive import set (verified live: a poisoned mode
        persists across calls) silently shapes cmds.file imports. _import_fbx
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
            new_nodes = BlenderSceneImport()._import_fbx(fbx)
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
    (measured 2026-10-10, real push). ``_import_fbx`` -- the direct pull, the
    bake template, blendertk's save template -- now imports through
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

        BlenderSceneImport()._import_fbx(path)

        self._assert_plays(expected)

    def test_the_bake_templates_fallback_imports_the_covering_take(self):
        """Without mayatk in the bake child the template imports the file
        itself, by the importer's own take spans: the take covering every
        other one, not the last slice (a fresh session's choice)."""
        import maya.mel as mel

        path, expected = self._pushed()
        import_source = _template_function(
            si._TEMPLATE_DIR / "_bake_scene.py",
            "import_source",
            deps=("covering_take", "SRC_FILE", "USD_EXTENSIONS", "USD_IMPORT_OPTIONS"),
        )
        import_source.__globals__["SRC_FILE"] = path
        mel.eval("FBXImportSetTake -ti -1")  # a fresh session's selector

        import_source(cmds)

        self._assert_plays(expected)

    def test_the_covering_rule_is_one_copy(self):
        """The bake template cannot import mayatk, so it carries the covering
        rule ``FbxUtils`` applies to a file pythontk cannot read (ASCII):
        token-identical bodies, docstrings aside (CODE_STANDARD section 6)."""
        import inspect

        from mayatk.env_utils import fbx_utils

        def body(text, name):
            fn = next(
                n
                for n in ast.walk(ast.parse(text))
                if isinstance(n, ast.FunctionDef) and n.name == name
            )
            stmts = [
                s
                for s in fn.body
                if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
            ]
            return ast.dump(ast.Module(body=stmts, type_ignores=[])), ast.dump(fn.args)

        template = _template_text(si._TEMPLATE_DIR / "_bake_scene.py")
        self.assertEqual(
            body(template, "covering_take"),
            body(inspect.getsource(fbx_utils), "_covering_take"),
            "the template's covering_take drifted from FbxUtils._covering_take",
        )


class TestConversionRoutes(unittest.TestCase):
    """FBX is the default pull route; USD stays one kwarg away (via="usd").

    Mirror of blendertk's checks. FBX instancing is carried by the format itself
    on both sides, so nothing stands between a Blender linked duplicate and a real
    Maya instance. The USD route matches it by replaying a recorded grouping --
    guaranteed-or-fail since the v2 sidecar (a failed replay fails the conversion
    atomically; see TestUsdInstanceReplayStrict). FBX stays the default for its
    format-native instancing; the bake template accepts either intermediate
    (dispatch on extension).
    """

    def test_via_defaults_are_fbx(self):
        import inspect

        for fn in (
            BlenderSceneImport.import_scene,
            BlenderSceneImport.bake_scene,
            BlenderSceneImport.render_script,
            BlenderSceneImport.convert,
        ):
            p = inspect.signature(fn).parameters.get("via")
            self.assertIsNotNone(p, fn.__name__)
            self.assertEqual(p.default, "fbx", fn.__name__)

    def test_default_render_is_fbx_template(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = eng.render_script(r"C:\s.blend", r"C:\o.fbx")
        self.assertIn("export_scene.fbx", script)
        self.assertNotIn("usd_export", script)
        compile(script, "_import_scene_rendered.py", "exec")

    def test_usd_route_still_renders_the_usd_template(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = eng.render_script(r"C:\s.blend", r"C:\o.usd", via="usd")
        self.assertIn("usd_export", script)
        self.assertNotIn("export_scene.fbx", script)
        compile(script, "_import_scene_usd_rendered.py", "exec")

    def test_routes_are_separate_cache_identities(self):
        self.assertNotEqual(
            BlenderSceneImport._cache_key(__file__, {}, "usd"),
            BlenderSceneImport._cache_key(__file__, {}, "fbx"),
        )

    def test_bake_template_is_source_generalized(self):
        txt = _template_text(si._BAKE_TEMPLATE)
        self.assertIn("__" + "SRC_FILE" + "__", txt)
        self.assertNotIn("SRC_FBX", txt)
        # USD branch: native mayaUsd translator, no manifest needed.
        self.assertIn("USD Import", txt)
        self.assertIn("mayaUsdPlugin", txt)

    def test_usd_export_frame_range_gated_on_real_animation(self):
        """USD has no animation curves -- export_animation writes a time sample per
        frame per prim, so the range multiplies export cost. The Maya-side mirror of
        this gate measured 234s -> 1.8s on a 755-object static module."""
        txt = _template_text(si._TEMPLATE_DIR / "_import_scene_usd.py")
        self.assertIn("def _narrow_frame_range", txt)
        self.assertIn("INCLUDE_ANIMATION and _narrow_frame_range(bpy)", txt)
        # Constraints/NLA/drivers move things without keys -- range can't be derived.
        self.assertIn("ob.constraints", txt)
        self.assertIn("nla_tracks", txt)

    def test_a_scene_nothing_reads_time_in_crosses_as_a_still(self):
        """Both routes ask Blender whether anything changes with the frame before
        they bake or sample: an unkeyed skinned rig came back with 90 curves on its
        10 joints, and a constraint alone sampled the whole playback range. The
        probe runs in real Blender in blendertk's ``test_bridges``; here, that both
        templates hold it, as one text, and that ``main`` asks it."""
        import ast

        probes = []
        for name in ("_import_scene.py", "_import_scene_usd.py"):
            txt = _template_text(si._TEMPLATE_DIR / name)
            fns = {
                n.name: ast.get_source_segment(txt, n)
                for n in ast.parse(txt).body
                if isinstance(n, ast.FunctionDef)
            }
            self.assertIn("_reads_time", fns, name)
            self.assertIn(
                "if INCLUDE_ANIMATION and not _reads_time(bpy):", fns["main"], name
            )
            probes.append(fns["_reads_time"])
        self.assertEqual(probes[0], probes[1])

    def test_convert_scrubs_the_ocio_handoff(self):
        """The conversion Blender is launched FROM Maya and inherits its env; an
        OCIO pointing inside Maya's install would override Blender's color
        management. The send path strips it via the spec helper -- so must the
        pull path, through the SAME helper rather than a second copy."""
        import inspect

        src = inspect.getsource(BlenderSceneImport.convert)
        self.assertIn("_SPEC.launch_env()", src)

    def test_usd_route_rebuilds_instances_from_the_sidecar(self):
        """Blender linked duplicates must arrive as real Maya instances.

        The USD export is flat (USD's instancing gives read-only prototypes, not
        Maya's shared-shape model), so the relationship travels in the sidecar
        and is replayed. The FBX route preserves sharing natively, so USD has to
        match it to be a usable alternative -- measured before the fix: 6
        transforms -> 6 independent shapes via USD vs 2 via FBX.
        """
        import inspect

        txt = _template_text(si._TEMPLATE_DIR / "_import_scene_usd.py")
        self.assertIn("def collect_instance_groups", txt)
        self.assertIn('"instances": groups', txt)
        self.assertIn('"use_instancing": False', txt)

        self.assertTrue(hasattr(BlenderSceneImport, "_apply_instance_manifest"))
        src = inspect.getsource(BlenderSceneImport._apply_instance_manifest)
        # Instance the master's shape, drop the follower's own geometry, then
        # re-assign shading per face (instancing routes it through instObjGroups).
        self.assertIn("add=True, shape=True", src)
        self.assertIn("apply_shading_assignments", src)
        self.assertIn(
            "_apply_instance_manifest",
            inspect.getsource(BlenderSceneImport.import_payload),
        )
        bake = _template_text(si._TEMPLATE_DIR / "_bake_scene.py")
        self.assertIn("def apply_instances", bake)

    def test_usd_default_export_flattens_instances(self):
        """exportInstances collapses mayaUsd material export (measured: def Material
        3 -> 0, material:binding 4 -> 0), so the interchange default flattens."""
        from mayatk.env_utils.usd import UsdUtils

        self.assertIs(UsdUtils._DEFAULT_EXPORT_OPTIONS["exportInstances"], False)

    def test_bake_render_substitutes_usd_source(self):
        eng = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        script = eng.render_bake_script(r"C:\cache\conv.usd", r"C:\cache\conv.ma")
        self.assertIn("C:/cache/conv.usd", script)
        compile(script, "_bake_scene_rendered.py", "exec")


class TestUsdInstanceReplayStrict(MayaTkTestCase):
    """The USD route's instance replay is guaranteed-or-fail (v2 sidecar).

    A silently flattened scene looks correct and only misbehaves when an artist
    edits one "instance" and its siblings don't follow -- the one outcome a
    non-destructive transfer forbids. So the replay either fully rebuilds the
    recorded sharing or the conversion FAILS, atomically: the import happens in
    an isolation namespace (clash-proof name matching) that is deleted wholesale
    on failure and merged to the root on success.
    """

    USD_KW = dict(
        exportInstances=False,
        mergeTransformAndShape=True,
        defaultMeshScheme="none",
        shadingMode="none",
    )

    def _manifest(self, path, groups, version=ptk.HandoffManifest.VERSION, fmt="names"):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": version, "format": fmt, "instances": groups}, fh)

    def _stub_engine(self, usd_path):
        """An engine whose Blender conversion is replaced by a prepared payload."""
        from types import SimpleNamespace

        class Stub(BlenderSceneImport):
            def _cached_conversion(self, src, **kw):
                # Stands in for ptk.CachedArtifact.Result: `hit` included because
                # import_scene reports whether the conversion was reused.
                return SimpleNamespace(path=usd_path, scratch=None, hit=False)

        return Stub()

    def _export_chairs(self, usd_path, names=("Chair_001", "Chair_002")):
        """Author the conversion payload honestly: real cubes through mayaUSDExport."""
        if not cmds.pluginInfo("mayaUsdPlugin", query=True, loaded=True):
            cmds.loadPlugin("mayaUsdPlugin", quiet=True)
        for name in names:
            cmds.polyCube(name=name)
        if os.path.exists(usd_path):
            os.remove(usd_path)
        cmds.mayaUSDExport(file=usd_path, **self.USD_KW)
        cmds.file(new=True, force=True)

    def test_a_sidecar_without_the_section_lands_the_import(self):
        """Gated on the section being THERE, as blendertk's twin gates it: a sidecar
        without one -- the Blender send's, which carries its materials, Empties and
        scene records -- has no instances to replay, where the spelling gate used
        to refuse it and take the whole import back out. An empty section is a
        producer that looked and found none: still replayed, its spelling still
        checked (below)."""
        store = ptk.TempArtifacts("mtk_usd_no_instances", policy="scoped")
        self.addCleanup(store.cleanup)
        usd_path = os.path.join(store.dir_path(), "sent.usda")
        self._export_chairs(usd_path, names=("Sent_001",))
        manifest = ptk.HandoffManifest
        manifest.build(
            **{
                manifest.VERSION_KEY: manifest.VERSION,
                manifest.MATERIALS: [],
                manifest.EMPTIES: [],
            }
        ).write(usd_path)

        imported = BlenderSceneImport().import_payload(usd_path, via="usd")

        self.assertEqual([n.rsplit("|", 1)[-1] for n in imported], ["Sent_001"])

    # ---- the replay itself -------------------------------------------------
    def test_replay_rebuilds_shared_shapes_and_per_instance_shading(self):
        for name in ("Chair_001", "Chair_002", "Chair_003"):
            cmds.polyCube(name=name)
        red = cmds.shadingNode("standardSurface", asShader=True, name="strict_red")
        red_sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="strict_redSG"
        )
        cmds.connectAttr(red + ".outColor", red_sg + ".surfaceShader")
        cmds.sets("Chair_002", edit=True, forceElement=red_sg)

        mpath = os.path.join(tempfile.gettempdir(), "mtk_strict_replay.manifest.json")
        self._manifest(mpath, [["Chair_001", "Chair_002", "Chair_003"]])
        try:
            nodes = cmds.ls("Chair_00*", long=True) + cmds.ls(
                "Chair_00*", dag=True, shapes=True, long=True
            )
            rebuilt = BlenderSceneImport()._apply_instance_manifest(mpath, nodes)
        finally:
            os.remove(mpath)

        self.assertEqual(rebuilt, 2)
        shapes = cmds.listRelatives("Chair_001", shapes=True, fullPath=True)
        parents = cmds.listRelatives(shapes[0], allParents=True)
        self.assertEqual(len(parents), 3, "one shape shared by all three transforms")
        # The follower's own shader must survive the re-instance (instObjGroups).
        members = [str(m) for m in (cmds.sets(red_sg, query=True) or [])]
        self.assertTrue(
            any("Chair_002" in m for m in members),
            f"per-instance shading lost: {members}",
        )

    def test_replay_keeps_each_members_per_face_split(self):
        """The USD export is flat, so every member arrives with its OWN shape and
        every group rebuilds. Members split Wood + Metal by faces must keep the
        split on their instance path, and one with a whole-object material of its
        own must keep that -- the snapshot is per member, not one group per member.
        """
        from mayatk.mat_utils._mat_utils import MatUtils

        sgs = {}
        for name in ("Wood", "Metal", "Red"):
            shader = cmds.shadingNode("lambert", asShader=True, name=f"{name}_mat")
            sgs[name] = cmds.sets(
                name=f"{name}SG", renderable=True, noSurfaceShader=True, empty=True
            )
            cmds.connectAttr(f"{shader}.outColor", f"{sgs[name]}.surfaceShader")
        for name in ("Chair_001", "Chair_002", "Chair_003"):
            cmds.polyCube(name=name)
        for name in ("Chair_001", "Chair_002"):
            cmds.sets(f"{name}.f[0:2]", edit=True, forceElement=sgs["Wood"])
            cmds.sets(f"{name}.f[3:5]", edit=True, forceElement=sgs["Metal"])
        cmds.sets("Chair_003", edit=True, forceElement=sgs["Red"])

        mpath = os.path.join(tempfile.gettempdir(), "mtk_strict_split.manifest.json")
        self._manifest(mpath, [["Chair_001", "Chair_002", "Chair_003"]])
        try:
            nodes = cmds.ls("Chair_00*", long=True) + cmds.ls(
                "Chair_00*", dag=True, shapes=True, long=True
            )
            rebuilt = BlenderSceneImport()._apply_instance_manifest(mpath, nodes)
        finally:
            os.remove(mpath)

        self.assertEqual(rebuilt, 2)
        expected = {
            "Chair_001": {sgs["Wood"]: [0, 1, 2], sgs["Metal"]: [3, 4, 5]},
            "Chair_002": {sgs["Wood"]: [0, 1, 2], sgs["Metal"]: [3, 4, 5]},
            "Chair_003": {sgs["Red"]: None},
        }
        for transform, want in expected.items():
            with self.subTest(transform=transform):
                got = MatUtils.get_shading_assignments(transform)
                self.assertEqual(
                    {sg: faces and sorted(faces) for sg, faces in got.items()}, want
                )

    def test_replay_raises_on_unmatched_member(self):
        cmds.polyCube(name="Chair_001")
        mpath = os.path.join(tempfile.gettempdir(), "mtk_strict_ghost.manifest.json")
        self._manifest(mpath, [["Chair_001", "Ghost_777"]])
        try:
            with self.assertRaises(RuntimeError) as ctx:
                BlenderSceneImport()._apply_instance_manifest(
                    mpath, cmds.ls("Chair_001", long=True)
                )
        finally:
            os.remove(mpath)
        self.assertIn("Ghost_777", str(ctx.exception))

    def test_replay_rejects_a_foreign_spelling(self):
        # The gate is the SPELLING, not the version. A "paths" sidecar was
        # written by a MAYA producer, whose members are DAG paths; replaying it
        # here -- where the members are Blender names -- matches nothing, and a
        # silently flat scene only betrays itself when an artist edits one
        # "instance" and its siblings do not follow.
        cmds.polyCube(name="Chair_001")
        mpath = os.path.join(tempfile.gettempdir(), "mtk_strict_spelling.manifest.json")
        self._manifest(mpath, [["Chair_001"]], fmt="paths")
        try:
            with self.assertRaises(RuntimeError) as ctx:
                BlenderSceneImport()._apply_instance_manifest(
                    mpath, cmds.ls("Chair_001", long=True)
                )
            self.assertIn("paths", str(ctx.exception))
        finally:
            os.remove(mpath)

    def test_replay_rejects_a_sidecar_that_spells_nothing(self):
        # No `format` at all: pre-2026-09-17 documents, and anything hand-rolled.
        cmds.polyCube(name="Chair_001")
        mpath = os.path.join(tempfile.gettempdir(), "mtk_strict_nofmt.manifest.json")
        with open(mpath, "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "instances": [["Chair_001"]]}, fh)
        try:
            with self.assertRaises(RuntimeError):
                BlenderSceneImport()._apply_instance_manifest(
                    mpath, cmds.ls("Chair_001", long=True)
                )
        finally:
            os.remove(mpath)

    def test_the_version_alone_never_refuses_a_readable_document(self):
        # The half of the 2026-09-17 decision that is easy to lose: `version`
        # names the SCHEMA now, so it must not quietly become a dialect gate
        # again. A document whose spelling this reader understands is replayed
        # whatever number it carries.
        for name in ("Chair_001", "Chair_002"):
            cmds.polyCube(name=name)
        document = {
            "version": 1,
            "format": "names",
            "instances": [["Chair_001", "Chair_002"]],
        }
        # A group needs two members to mean anything, so this is a real
        # replay that has to SUCCEED -- a refusal would be the old gate back.
        nodes = cmds.ls("Chair_00*", long=True) + cmds.ls(
            "Chair_00*", dag=True, shapes=True, long=True
        )
        BlenderSceneImport()._apply_instance_manifest(document, nodes)

    def test_every_producer_writes_the_one_document_version(self):
        """No route may reintroduce a per-carrier version number.

        Until 2026-09-17 the FBX route wrote 1 and the USD route 2 although the
        schema was identical, so `version` named the carrier and a real schema
        change had no number to turn. This fails the moment a producer invents
        its own again.
        """
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        producers = [
            os.path.join(here, "mayatk", "env_utils", "blender_bridge", p)
            for p in (
                os.path.join("templates", "_import_scene.py"),
                os.path.join("templates", "_import_scene_usd.py"),
                "_blender_bridge.py",
            )
        ]
        expected = str(ptk.HandoffManifest.VERSION)
        for path in producers:
            self.assertTrue(os.path.isfile(path), path)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            found = re.findall(r'"version":\s*(\d+)', text)
            # A producer building through ``HandoffManifest`` writes the class's
            # own number (``VERSION_KEY: HandoffManifest.VERSION``), and a
            # template the number its renderer fills in (``__MANIFEST_VERSION__``):
            # neither can drift, so the spelling counts as writing the version.
            symbolic = re.search(
                r"VERSION_KEY\s*:\s*[\w.]*\bVERSION\b|"
                r'"version":\s*__MANIFEST_VERSION__',
                text,
            )
            self.assertTrue(
                found or symbolic, f"{os.path.basename(path)} writes no version"
            )
            for value in found:
                self.assertEqual(
                    value,
                    expected,
                    f"{os.path.basename(path)} writes version {value}, not the "
                    f"one HandoffManifest.VERSION declares ({expected})",
                )

    # ---- the import leg ----------------------------------------------------
    def test_usd_leg_requires_manifest(self):
        usd = os.path.join(tempfile.gettempdir(), "mtk_strict_nomanifest.usda")
        with open(usd, "w", encoding="utf-8") as fh:
            fh.write("#usda 1.0\n")
        try:
            with self.assertRaises(RuntimeError) as ctx:
                self._stub_engine(usd).import_scene(
                    "X:/nope/scene.blend", via="usd", use_cache=False
                )
        finally:
            os.remove(usd)
        self.assertIn("manifest", str(ctx.exception).lower())

    def test_usd_leg_rolls_back_on_replay_failure(self):
        usd = os.path.join(tempfile.gettempdir(), "mtk_strict_rollback.usda")
        self._export_chairs(usd)
        mpath = usd + ".manifest.json"
        self._manifest(mpath, [["Chair_001", "Ghost_777"]])
        namespaces_before = set(cmds.namespaceInfo(listOnlyNamespaces=True))
        try:
            with self.assertRaises(RuntimeError):
                self._stub_engine(usd).import_scene(
                    "X:/nope/scene.blend", via="usd", use_cache=False, cleanup=False
                )
            self.assertFalse(
                cmds.ls("Chair_00*", type="transform"),
                "failed replay must remove everything it imported",
            )
            self.assertEqual(
                set(cmds.namespaceInfo(listOnlyNamespaces=True)),
                namespaces_before,
                "the isolation namespace must not survive a failed import",
            )
        finally:
            for p in (usd, mpath):
                if os.path.exists(p):
                    os.remove(p)

    def test_usd_leg_cleans_namespace_when_import_itself_fails(self):
        # Not just the replay: a corrupt payload makes the IMPORT raise after
        # the isolation namespace already exists -- that too must leave the
        # scene exactly as it was.
        usd = os.path.join(tempfile.gettempdir(), "mtk_strict_corrupt.usda")
        with open(usd, "w", encoding="utf-8") as fh:
            fh.write("#usda 1.0\ndef Foo (\n")  # unparsable: unclosed prim spec
        self._manifest(usd + ".manifest.json", [])
        namespaces_before = set(cmds.namespaceInfo(listOnlyNamespaces=True))
        try:
            with self.assertRaises(RuntimeError):
                self._stub_engine(usd).import_scene(
                    "X:/nope/scene.blend", via="usd", use_cache=False, cleanup=False
                )
            self.assertEqual(
                set(cmds.namespaceInfo(listOnlyNamespaces=True)),
                namespaces_before,
                "a failed USD import must not leak the isolation namespace",
            )
        finally:
            for p in (usd, usd + ".manifest.json"):
                if os.path.exists(p):
                    os.remove(p)

    def test_usd_leg_survives_name_clash_and_merges_to_root(self):
        usd = os.path.join(tempfile.gettempdir(), "mtk_strict_clash.usda")
        self._export_chairs(usd)
        mpath = usd + ".manifest.json"
        self._manifest(mpath, [["Chair_001", "Chair_002"]])
        # The scene already holds a node with an incoming name: without namespace
        # isolation Maya renames the incoming one and the replay can't find it.
        clash = cmds.polyCube(name="Chair_001")[0]
        clash_shape = cmds.listRelatives(clash, shapes=True, fullPath=True)[0]
        try:
            imported = self._stub_engine(usd).import_scene(
                "X:/nope/scene.blend", via="usd", use_cache=False, cleanup=False
            )
        finally:
            for p in (usd, mpath):
                if os.path.exists(p):
                    os.remove(p)

        self.assertEqual(len(imported), 2)
        self.assertTrue(
            all(":" not in node for node in imported),
            f"imported nodes must merge back to the root namespace: {imported}",
        )
        # Compare NODE identity, not DAG paths: a properly shared shape shows
        # one path PER instance parent, so paths always count 2 -- the UUID is
        # per node and counts 1 only when the shape is truly shared.
        shared = set()
        for node in imported:
            for shape in cmds.listRelatives(node, shapes=True, fullPath=True) or []:
                shared.update(cmds.ls(shape, uuid=True) or [])
        self.assertEqual(
            len(shared), 1, f"both imported transforms must share ONE shape: {shared}"
        )
        self.assertEqual(
            len(cmds.listRelatives(clash_shape, allParents=True)),
            1,
            "the pre-existing clash node must not be pulled into the instance set",
        )

    # ---- the templates -----------------------------------------------------
    def test_export_template_sidecar_contract(self):
        txt = _template_text(si._TEMPLATE_DIR / "_import_scene_usd.py")
        # The manifest is ALWAYS written (empty groups included) so the Maya side
        # can tell "no instances" from "sidecar lost", at the version its
        # renderer fills in...
        self.assertIn('"version": __MANIFEST_VERSION__', txt)
        self.assertIn("def _sanitize_prim_name", txt)
        # ...and a failed sidecar withholds the USD -- for any failure, on both
        # routes: see TestAFailedConversionWithholdsItsArtifact.

    def test_export_template_sanitizer_matches_blender(self):
        """Pinned against a live Blender 5.1 probe: '.'/' '/':' -> '_', and a
        LEADING DIGIT IS PREFIXED (Blender), not replaced (TfMakeValidIdentifier)."""
        import ast

        txt = _template_text(si._TEMPLATE_DIR / "_import_scene_usd.py")
        tree = ast.parse(txt)
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_sanitize_prim_name"
        )
        ns = {"re": __import__("re")}
        exec(  # noqa: S102 -- the template is repo-owned source
            compile(ast.Module(body=[fn], type_ignores=[]), "<template>", "exec"), ns
        )
        sanitize = ns["_sanitize_prim_name"]
        self.assertEqual(sanitize("Chair.001"), "Chair_001")
        self.assertEqual(sanitize("weird name:ok.001"), "weird_name_ok_001")
        self.assertEqual(sanitize("1digit"), "_1digit")
        self.assertEqual(sanitize("a.b"), "a_b")
        self.assertEqual(sanitize(""), "_")

    def test_bake_template_usd_branch_is_loud(self):
        bake = _template_text(si._BAKE_TEMPLATE)
        # A USD source whose sidecar cannot be replayed must fail the bake (no
        # artifact -> the parent raises) instead of saving a flattened .ma.
        self.assertIn("raise RuntimeError", bake)
        self.assertNotIn("Instance rebuild failed; shapes stay independent", bake)

    def test_bake_scene_usd_requires_conversion_manifest(self):
        from types import SimpleNamespace

        usd = os.path.join(tempfile.gettempdir(), "mtk_strict_bake.usda")
        with open(usd, "w", encoding="utf-8") as fh:
            fh.write("#usda 1.0\n")
        src = os.path.join(tempfile.gettempdir(), "mtk_strict_bake_src.blend")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("BLENDER")

        baked = {}

        class Stub(BlenderSceneImport):
            def _cached_conversion(self, s, **kw):
                # Stands in for ptk.CachedArtifact.Result: `hit` included because
                # bake_scene reports whether the conversion was reused.
                return SimpleNamespace(path=usd, scratch=None, hit=False)

            @staticmethod
            def _run_bake_script(
                app_exe, script_text, *, artifact, timeout, env=None, on_output=None
            ):
                baked["ran"] = True
                with open(artifact, "w", encoding="utf-8") as fh:
                    fh.write("//Maya ASCII")
                return ptk.ScriptRunResult(artifact, 0, "stub", 0.1, "stub.py")

            def require_mayapy(self):
                return "stub_mayapy"

        project = tempfile.mkdtemp(prefix="mtk_strict_bake_project_")
        try:
            with self.assertRaises(RuntimeError) as ctx:
                Stub().bake_scene(src, via="usd", use_cache=False, project=project)
            self.assertIn("manifest", str(ctx.exception).lower())
            self.assertNotIn("ran", baked, "the bake must not run without the sidecar")

            with open(usd + ".manifest.json", "w", encoding="utf-8") as fh:
                json.dump({"version": ptk.HandoffManifest.VERSION, "format": "names", "instances": []}, fh)
            out = Stub().bake_scene(src, via="usd", use_cache=False, project=project)
            self.assertTrue(baked.get("ran"))
            self.assertTrue(out.endswith(".ma"))
        finally:
            shutil.rmtree(project, ignore_errors=True)
            for p in (usd, usd + ".manifest.json", src):
                if os.path.exists(p):
                    os.remove(p)


class TestSceneImportSurface(unittest.TestCase):
    """Public registration on the mtk root."""

    def test_registered(self):
        import mayatk as mtk

        self.assertIs(mtk.BlenderSceneImport, BlenderSceneImport)


class TestUsdPullRouteContracts(unittest.TestCase):
    """The USD pull route's conversion template + engine branch, pinned as text
    and as behavior: animated meshes survive (fold), Maya reads the layer at
    Maya scale (centimeters), and Empties get their node types back."""

    TEMPLATE = si._TEMPLATE_DIR / "_import_scene_usd.py"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mtk_usd_pull_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_template_exports_y_up_cm_with_the_hidden_set_shown(self):
        """Production pull 2026-08-22: the .blend landed in Maya rotated +90 X
        (Z-up stage; mayaUsd converts nothing on import) with its hidden
        bake-source set VISIBLE (Blender's exporter skips hidden objects, so
        they were never in the layer). The template converts to Y-up, states the
        hidden set in the manifest and shows it for the exporter."""
        text = _template_text(self.TEMPLATE)
        for line in (
            '"convert_orientation": True',
            '"export_global_forward_selection": "NEGATIVE_Z"',
            '"export_global_up_selection": "Y"',
            "**_unit_options(_scene_meters(bpy), MAYA_UNIT),",
            "state_hidden(bpy, visibility)",
            "obj.hide_render = False",  # the exporter's RENDER evaluation skips these
        ):
            self.assertIn(line, text, line)
        # Every Maya-side reader of a Blender layer: Blender's render-active
        # ``st`` lands as ``map1`` (one literal, pinned in test_usd too).
        bake = _template_text(si._BAKE_TEMPLATE)
        self.assertIn(
            'USD_IMPORT_OPTIONS = "readAnimData=1;remapUVSetsTo=[[st,map1]]"', bake
        )
        self.assertIn("options=USD_IMPORT_OPTIONS,", bake)
        # ...and every Blender-side receiver of a Maya layer imports every prim,
        # hidden ones hidden, map1 render-active: through blendertk's consumer
        # (UsdUtils.import_scene inside it), its bare fallback still every prim.
        for name in ("import.py", "_save_scene.py"):
            receiver = _template_text(si._TEMPLATE_DIR / name)
            self.assertIn(".import_payload(", receiver, name)
            self.assertIn("import_visible_only=False", receiver, name)
            self.assertNotIn("UsdUtils.import_usd(", receiver, name)

    def test_template_leaves_every_data_export_carrier_out_of_the_layer(self):
        """No USD write ships a carrier (2026-12-04: the Blender-side payload
        wrote the scene's carrier with its custom properties, which no reader
        reads; its records cross as the manifest's sections). This Blender is
        disposable: each carrier and its subtree is removed before the write."""
        import sys
        from types import SimpleNamespace
        from unittest import mock

        drop = _template_function(self.TEMPLATE, "drop_carriers", deps=("_extend_sys_path",))
        drop.__globals__.update(sys=sys, EXTRA_SYS_PATH=[])  # the rendered template's

        def obj(name, children=()):
            return SimpleNamespace(name=name, children_recursive=list(children))

        proxy = obj("curve_proxy")
        carrier, kept = obj("data_export", [proxy]), obj("crate")
        objects = [carrier, proxy, kept]

        def remove(target, do_unlink):
            self.assertTrue(do_unlink)
            objects.remove(target)

        bpy = SimpleNamespace(data=SimpleNamespace(objects=mock.MagicMock()))
        bpy.data.objects.__iter__.side_effect = lambda: iter(list(objects))
        bpy.data.objects.remove.side_effect = remove
        with mock.patch.dict(sys.modules, {"blendertk.node_utils.data_nodes": None}):
            self.assertEqual(drop(bpy), 1)  # blendertk unreachable: its rule, by name
        self.assertEqual([o.name for o in objects], ["crate"])
        text = _function_text(self.TEMPLATE, "export_usd")
        self.assertLess(
            text.index("dropped = drop_carriers(bpy)"),
            text.index("bpy.ops.wm.usd_export(**kwargs)"),
        )

    def test_the_visibility_section_rides_the_usd_manifest(self):
        """BACKLOG 2026-09-21: the USD route lost every show/hide on its return leg.

        Blender's USD exporter writes no visibility samples for ``hide_*`` keys, so
        on the production module 83 objects whose only animation was a show/hide
        (plug and failed-component toggles) reached Maya static -- ``hop2.ma``
        carried no visibility curve at all -- and the next pull had nothing to
        bake. The FBX route has carried them in the manifest since 2026-09-20 and
        the Maya consumer is carrier-agnostic; only this producer never wrote the
        section. Same collector, byte for byte (the shared-definitions guard)."""
        collect = _template_function(
            self.TEMPLATE, "collect_visibility", deps=("_action_fcurves",)
        )
        fcurve = SimpleNamespace(
            data_path="hide_viewport",
            keyframe_points=[
                SimpleNamespace(co=(5, 1.0)),
                SimpleNamespace(co=(1, 0.0)),
            ],
        )
        plug = SimpleNamespace(
            name="plug",
            parent=None,
            animation_data=SimpleNamespace(action=SimpleNamespace(fcurves=[fcurve])),
        )
        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=SimpleNamespace(objects=[plug]))
        )
        visibility = collect(bpy)
        self.assertEqual(visibility, {"plug": [[1.0, 1.0], [5.0, 0.0]]})

        write = _template_function(self.TEMPLATE, "write_manifest")
        out = os.path.join(self.tmp, "payload.usd")
        write.__globals__.update(
            OUT_USD=out,
            __MANIFEST_VERSION__=ptk.HandoffManifest.VERSION,  # its renderer's
            collect_instance_groups=lambda bpy: [],
            collect_empties=lambda bpy: {},
        )
        write(None, {"fps": 30}, visibility=visibility)
        with open(out + ".manifest.json", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["visibility"], visibility)
        write(None, {"fps": 30})
        with open(out + ".manifest.json", encoding="utf-8") as fh:
            self.assertNotIn(
                "visibility", json.load(fh), "absent = nothing to say, as on FBX"
            )

        main = _function_text(self.TEMPLATE, "main")
        self.assertIn("visibility = collect_visibility(bpy)", main)
        self.assertLess(
            main.index("collect_visibility(bpy)"),
            main.index("export_usd(bpy)"),
            "collected from the artist's scene, before the export touches it",
        )
        self.assertIn("visibility=visibility", main)

    def test_a_shared_action_gives_each_object_only_its_own_slot(self):
        """Blender 4.4+ lets one action drive several objects through SLOTS, and
        5.x keeps keys only in per-slot channelbags. Read slot-blind, every
        object sharing the action would take whichever ``hide_*`` curve came
        last -- another object's show/hide. Both templates, one collector."""

        def fc(path, *frames):
            return SimpleNamespace(
                data_path=path,
                keyframe_points=[SimpleNamespace(co=(f, 1.0)) for f in frames],
            )

        bags = {"A": SimpleNamespace(fcurves=[fc("hide_viewport", 3)])}
        bags["B"] = SimpleNamespace(fcurves=[fc("location", 1)])
        strip = SimpleNamespace(
            channelbags=list(bags.values()), channelbag=lambda slot: bags.get(slot)
        )
        action = SimpleNamespace(layers=[SimpleNamespace(strips=[strip])])

        def obj(name, slot):
            data = SimpleNamespace(action=action, action_slot=slot)
            return SimpleNamespace(name=name, parent=None, animation_data=data)

        a, b = obj("plug_a", "A"), obj("plug_b", "B")
        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=SimpleNamespace(objects=[a, b]))
        )
        for template in (si._IMPORT_TEMPLATE, self.TEMPLATE):
            with self.subTest(template=template.name):
                collect = _template_function(
                    template, "collect_visibility", deps=("_action_fcurves",)
                )
                self.assertEqual(collect(bpy), {"plug_a": [[3.0, 0.0]]})
        animated = _template_function(
            self.TEMPLATE, "hide_is_animated", deps=("_action_fcurves",)
        )
        self.assertTrue(animated(a))
        self.assertFalse(animated(b), "plug_a's show/hide is not plug_b's")

    def test_an_animated_show_hide_is_not_also_stamped_static(self):
        """A keyed show/hide travels as keys; stamping the prim ``invisible`` as
        well would pin it. Worse for a child whose track the collector leaves out
        because an ancestor already says it: Maya derives that child from the
        ancestor's keys, and a static ``invisible`` on the child itself would hide
        it for good."""
        animated = _template_function(
            self.TEMPLATE, "hide_is_animated", deps=("_action_fcurves",)
        )

        def obj(*paths):
            curves = [SimpleNamespace(data_path=p) for p in paths]
            action = SimpleNamespace(fcurves=curves) if curves else None
            return SimpleNamespace(animation_data=SimpleNamespace(action=action))

        self.assertTrue(animated(obj("hide_viewport")))
        self.assertTrue(animated(obj("location", "hide_render")))
        self.assertFalse(animated(obj("location")))
        self.assertFalse(animated(obj()))
        self.assertFalse(animated(SimpleNamespace(animation_data=None)))

        self.assertIn(
            "and not hide_is_animated(o)",
            _function_text(self.TEMPLATE, "state_hidden"),
        )

    def test_template_mark_orthographic_authors_the_camera(self):
        """BACKLOG 2026-09-21: Blender's USD writer supports perspective cameras
        only -- an ORTHO one leaves a bare Xform -- so the production module's one
        authored camera never reached Maya. The copy of
        ``btk.UsdUtils.mark_orthographic`` re-authors the camera the template
        exported as perspective: merged or nested under its Xform, per-frame
        samples cleared (they outrank a default), width as both apertures."""
        try:
            from pxr import Usd, UsdGeom
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        import re

        ns = {}
        for name in ("sanitize_prim_name", "export_prim_path", "mark_orthographic"):
            fn, _ = self._template_function(self.TEMPLATE, name)
            self.assertIsNotNone(fn, f"template lost {name}")
            ns[name] = fn
        for fn in ns.values():
            fn.__globals__.update(ns, re=re)

        path = os.path.join(self.tmp, "ortho.usda")
        stage = Usd.Stage.CreateNew(path)
        merged = UsdGeom.Camera.Define(stage, "/back")
        aperture = merged.CreateHorizontalApertureAttr()
        aperture.Set(36.0, 1)
        aperture.Set(36.0, 2)
        UsdGeom.Xform.Define(stage, "/grp")
        UsdGeom.Xform.Define(stage, "/grp/side")
        UsdGeom.Camera.Define(stage, "/grp/side/side")
        UsdGeom.Xform.Define(stage, "/lost")  # an Xform with no camera under it
        stage.GetRootLayer().Save()
        del stage

        def cam(name, width, parent=None):
            return SimpleNamespace(
                name=name, parent=parent, data=SimpleNamespace(ortho_scale=width)
            )

        grp = SimpleNamespace(name="grp", parent=None)
        cameras = [
            cam("back", 668.92),
            cam("side", 7.5, parent=grp),
            cam("lost", 3.0),
            cam("ghost", 1.0),
        ]
        self.assertEqual(ns["mark_orthographic"](path, cameras), 2)

        stage = Usd.Stage.Open(path)
        for prim_path, width in (("/back", 668.92), ("/grp/side/side", 7.5)):
            with self.subTest(prim=prim_path):
                camera = UsdGeom.Camera(stage.GetPrimAtPath(prim_path))
                self.assertEqual(
                    camera.GetProjectionAttr().Get(), UsdGeom.Tokens.orthographic
                )
                horizontal = camera.GetHorizontalApertureAttr()
                self.assertEqual(horizontal.GetNumTimeSamples(), 0)
                self.assertAlmostEqual(horizontal.Get(1), width, places=3)
                self.assertAlmostEqual(
                    camera.GetVerticalApertureAttr().Get(), width, places=3
                )
        self.assertFalse(stage.GetPrimAtPath("/lost").IsA(UsdGeom.Camera))

    def test_template_flips_ortho_cameras_for_the_writer(self):
        """Flipped to perspective BEFORE the export (the writer skips anything
        else), re-authored after the passes that rename prims."""
        body = _function_text(self.TEMPLATE, "export_usd")
        flip = body.index("ortho = _as_perspective(bpy.data.objects)")
        self.assertLess(flip, body.index("bpy.ops.wm.usd_export(**kwargs)"))
        self.assertLess(
            body.index("fold_single_mesh_xforms(OUT_USD)"),
            body.index("mark_orthographic(OUT_USD, ortho)"),
        )

    def test_template_holds_static_transforms_on_an_animated_export(self):
        """An animated export samples every object holding an action, so a
        show/hide-only object ships a per-frame copy of a static transform, and
        mayaUsd keyed the noise in it: flat +-90/180 deg rotation curves that
        flickered pass to pass on the production round trip (+11/-2, then -9/+1)
        and kept ``census(hop2) == census(hop4)`` red. Held after the fold, which
        renames the prims."""
        body = _function_text(self.TEMPLATE, "export_usd")
        self.assertIn("held = collapse_static_xforms(OUT_USD)", body)
        self.assertLess(
            body.index("fold_single_mesh_xforms(OUT_USD)"),
            body.index("collapse_static_xforms(OUT_USD)"),
        )

    #: ``(template name, blendertk module, class, blendertk name)`` for every copy
    #: this template carries of a blendertk function it cannot import.
    COPIES = (
        ("mark_orthographic", "env_utils/usd.py", "UsdUtils", "mark_orthographic"),
        (
            "_has_active_modifier",
            "env_utils/maya_bridge/_maya_bridge.py",
            "MayaBridge",
            "_has_active_modifier",
        ),
        (
            "collapse_static_xforms",
            "env_utils/usd.py",
            "UsdUtils",
            "collapse_static_xforms",
        ),
        ("_as_perspective", "env_utils/usd.py", "_UsdUtilsInternal", "_as_perspective"),
        (
            "_action_fcurves",
            "core_utils/_core_utils.py",
            "_CoreUtilsInternal",
            "_slot_fcurves",
        ),
        ("_unit_options", "env_utils/usd.py", "_UsdUtilsInternal", "_unit_options"),
        (
            "_state_stage_unit",
            "env_utils/usd.py",
            "_UsdUtilsInternal",
            "_state_stage_unit",
        ),
    )

    def test_the_writer_units_are_blendertk_s(self):
        """The table ``_unit_options`` reads, equal to blendertk's."""
        package = si._TEMPLATE_DIR.parents[4] / "blendertk" / "blendertk"
        if not package.is_dir():
            self.skipTest(f"sibling blendertk checkout missing: {package}")

        def table(tree):
            return next(
                ast.literal_eval(node.value)
                for node in ast.walk(tree)
                if isinstance(node, ast.Assign)
                and any(getattr(t, "id", None) == "WRITER_UNITS" for t in node.targets)
            )

        source = ast.parse((package / "env_utils" / "usd.py").read_text(encoding="utf-8"))
        copy = ast.parse(_template_text(self.TEMPLATE))
        self.assertEqual(table(copy), table(source))

    def test_the_copies_are_blendertk_s_source(self):
        """AST identity with the blendertk originals, docstrings and the class
        qualifier aside (a copy calls its sibling copies by bare name): a change
        on EITHER side fails here, not only a drift in the copy."""
        package = si._TEMPLATE_DIR.parents[4] / "blendertk" / "blendertk"
        if not package.is_dir():
            self.skipTest(f"sibling blendertk checkout missing: {package}")

        class Unqualify(ast.NodeTransformer):
            def visit_Attribute(self, node):
                self.generic_visit(node)
                if isinstance(node.value, ast.Name) and node.value.id in (
                    "UsdUtils",
                    "_UsdUtilsInternal",
                ):
                    return ast.copy_location(ast.Name(id=node.attr, ctx=node.ctx), node)
                return node

        def code(fn):
            body = list(fn.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]  # the docstrings differ by design
            module = Unqualify().visit(ast.Module(body=body, type_ignores=[]))
            # Names and defaults, not annotations: the public method is typed,
            # the template's copies are not -- neither changes what runs.
            args = [a.arg for a in fn.args.args]
            defaults = [ast.dump(d) for d in fn.args.defaults]
            return ast.dump(module), args, defaults

        for name, module, cls_name, source_name in self.COPIES:
            with self.subTest(copy=name):
                _, copy = self._template_function(self.TEMPLATE, name)
                self.assertIsNotNone(copy, f"template lost {name}")
                source = next(
                    (
                        fn
                        for cls in ast.parse(
                            (package / module).read_text(encoding="utf-8")
                        ).body
                        if isinstance(cls, ast.ClassDef) and cls.name == cls_name
                        for fn in cls.body
                        if isinstance(fn, ast.FunctionDef) and fn.name == source_name
                    ),
                    None,
                )
                self.assertIsNotNone(source, f"{cls_name} lost {source_name}")
                self.assertEqual(code(copy), code(source))

    def test_template_exports_unmerged_when_animated_and_folds_back(self):
        """Blender 5.1 drops an animated object's Mesh when merge_parent_xform and
        export_animation are both on -- the template must fold, not trust."""
        text = _template_text(self.TEMPLATE)
        self.assertIn("def fold_single_mesh_xforms", text)
        self.assertIn("fold_single_mesh_xforms(OUT_USD)", text)
        self.assertIn('kwargs["merge_parent_xform"] = False', text)

    def test_template_writes_centimeters_for_maya(self):
        """mayaUsd 0.30 has no unit conversion on import (probed): a Maya-bound
        layer is in cm, landing exactly as the FBX route does, whatever the
        scene's ``scale_length``. Blender's writer reads one BU as one meter,
        so a 1 BU = 1 cm scene's ``CENTIMETERS`` layer stated 0.01 over values
        100 times Maya's (2026-12-05): the writer is asked for the ratio and the
        stage states centimeters before any pass reads it."""
        from types import SimpleNamespace

        text = _template_text(self.TEMPLATE)
        self.assertIn("MAYA_UNIT = 0.01", text)
        body = _function_text(self.TEMPLATE, "export_usd")
        self.assertIn("**_unit_options(_scene_meters(bpy), MAYA_UNIT),", body)
        self.assertLess(
            body.index("_state_stage_unit(OUT_USD, MAYA_UNIT)"),
            body.index("fold_single_mesh_xforms(OUT_USD)"),
        )
        options = _template_function(self.TEMPLATE, "_unit_options", deps=("WRITER_UNITS",))
        meters = _template_function(self.TEMPLATE, "_scene_meters")

        def bpy(system, scale):
            units = SimpleNamespace(system=system, scale_length=scale)
            return SimpleNamespace(context=SimpleNamespace(scene=SimpleNamespace(unit_settings=units)))

        for system, scale, want in (
            ("METRIC", 1.0, {"convert_scene_units": "CENTIMETERS"}),
            ("METRIC", 0.009999999776482582, {"convert_scene_units": "METERS"}),
            ("NONE", 0.01, {"convert_scene_units": "CENTIMETERS"}),
            ("METRIC", 0.001, {"convert_scene_units": "CUSTOM", "meters_per_unit": 10.0}),
        ):
            with self.subTest(system=system, scale=scale):
                self.assertEqual(options(meters(bpy(system, scale)), 0.01), want)

    def test_template_records_empties_for_the_locator_repair(self):
        text = _template_text(self.TEMPLATE)
        self.assertIn("def collect_empties", text)
        self.assertIn('"empties": collect_empties(bpy)', text)

    def test_template_ships_the_texture_manifest_and_maya_replays_it(self):
        """Blender's USD exporter writes only Principled-direct images (a packed
        ORM through SeparateColor exports as nothing) and Maya's pipeline wants
        the SHADER_TYPE rebuild, not usdPreviewSurface -- so the FBX route's
        manifest rides the USD and the USD branch replays it (live-verified:
        ORM split + bump normal identical to the FBX leg)."""
        import inspect

        text = _template_text(self.TEMPLATE)
        self.assertIn(
            "materials, scene_materials = collect_texture_manifest(bpy)", text
        )
        self.assertIn('"materials": materials or []', text)
        # the collectors are the FBX template's own: one text, placed in both
        for path in (self.TEMPLATE, si._TEMPLATE_DIR / "_import_scene.py"):
            raw = path.read_text(encoding="utf-8")
            for shared in ("__MATERIAL_READERS__", "__SCENE_READERS__"):
                self.assertEqual(raw.count(shared), 1, f"{path.name}: {shared}")
        for name in (
            "_resolved_image_file",
            "_maya_openable",
            "_material_files",
            "_material_entry",
            "_node_tree",
            "collect_texture_manifest",
        ):
            self.assertIsNotNone(
                self._template_function_node(_template_text(self.TEMPLATE), name), name
            )
        src = inspect.getsource(BlenderSceneImport.import_payload)
        self.assertIn('carrier="usd"', src)
        self.assertIn("_convert_usd_preview_shaders(merged)", src)
        # The bake runs the SAME consumer, spelled by route.
        bake = _template_text(si._TEMPLATE_DIR / "_bake_scene.py")
        self.assertIn('via="usd" if usd else "fbx"', bake)
        self.assertIn("import_payload(", bake)

    @staticmethod
    def _template_function_node(text, name):
        import ast

        return next(
            (
                n
                for n in ast.walk(ast.parse(text))
                if isinstance(n, ast.FunctionDef) and n.name == name
            ),
            None,
        )

    def test_engine_usd_branch_restores_locators(self):
        import inspect

        src = inspect.getsource(BlenderSceneImport.import_payload)
        self.assertIn("_restore_usd_locators(new_nodes, manifest)", src)

    # -- drift guards for the dependency-free copies -----------------------------
    # The conversion template cannot import blendertk (the target machine's
    # Blender may not have it), so it carries copies. CODE_STANDARD §6: a copy
    # is drift-guarded by a test, never just "kept in step by hand".

    @staticmethod
    def _template_function(path, name):
        """The named top-level function of a template, compiled on its own."""
        import ast

        tree = ast.parse(_template_text(path))
        fn = next(
            (
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == name
            ),
            None,
        )
        if fn is None:
            return None, None
        ns = {}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
        return ns[name], fn

    def test_template_fold_matches_the_engine_s_behavior(self):
        """The copy folds exactly what ``btk.UsdUtils.fold_single_mesh_xforms`` folds:
        an Xform whose only child is a Mesh (the mesh named like its object, under
        a parent) becomes one Mesh prim carrying the Xform's ops and time samples;
        a Mesh with ops of its own and a multi-child Xform are left alone."""
        try:
            from pxr import Usd, UsdGeom
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        fold, _ = self._template_function(self.TEMPLATE, "fold_single_mesh_xforms")
        self.assertIsNotNone(fold, "template lost fold_single_mesh_xforms")

        path = os.path.join(self.tmp, "fold_probe.usda")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.Xform.Define(stage, "/grp")
        mover = UsdGeom.Xform.Define(stage, "/grp/mover")
        op = mover.AddTranslateOp()
        op.Set((0.0, 0.0, 0.0), 1.0)
        op.Set((5.0, 0.0, 0.0), 10.0)
        UsdGeom.Mesh.Define(
            stage, "/grp/mover/mover"
        )  # datablock named like the object
        UsdGeom.Xform.Define(stage, "/grp/keep")  # two children: not a pair
        UsdGeom.Mesh.Define(stage, "/grp/keep/a")
        UsdGeom.Mesh.Define(stage, "/grp/keep/b")
        UsdGeom.Xform.Define(stage, "/grp/own")  # the mesh carries its own ops
        own_mesh = UsdGeom.Mesh.Define(stage, "/grp/own/m")
        own_mesh.AddScaleOp().Set((2.0, 2.0, 2.0))
        stage.GetRootLayer().Save()

        self.assertEqual(fold(path), 1)
        stage = Usd.Stage.Open(path)
        types = {str(p.GetPath()): p.GetTypeName() for p in stage.Traverse()}
        self.assertEqual(types.get("/grp/mover"), "Mesh")
        self.assertNotIn("/grp/mover/mover", types)
        self.assertEqual(types.get("/grp/keep"), "Xform")
        self.assertEqual(types.get("/grp/own/m"), "Mesh")
        translate = stage.GetPrimAtPath("/grp/mover").GetAttribute("xformOp:translate")
        self.assertEqual(translate.GetNumTimeSamples(), 2)
        self.assertEqual(tuple(translate.Get(10.0)), (5.0, 0.0, 0.0))
        self.assertEqual(fold(path), 0)  # idempotent

    def test_template_pin_primvar_indices_matches_the_engine_s_behavior(self):
        """The copy moves a lone time-sampled index array down to the DEFAULT, and
        leaves alone a primvar that already authors one.

        Blender 5.1 writes a skinned mesh's UVs values-at-default /
        indices-at-a-sample, and mayaUsd reads indices at the default -- so the
        mesh arrives with its UV coordinates and not one assigned face."""
        try:
            from pxr import Sdf, Usd, UsdGeom, Vt
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        pin, _ = self._template_function(self.TEMPLATE, "pin_primvar_indices")
        self.assertIsNotNone(pin, "template lost pin_primvar_indices")

        path = os.path.join(self.tmp, "pin_probe.usda")
        stage = Usd.Stage.CreateNew(path)
        mesh = UsdGeom.Mesh.Define(stage, "/split")
        api = UsdGeom.PrimvarsAPI(mesh.GetPrim())
        split = api.CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, "faceVarying"
        )
        split.Set([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)])
        split.SetIndices(Vt.IntArray([0, 1, 2, 2, 1, 0]), 0.0)  # a SAMPLE, no default
        whole = UsdGeom.PrimvarsAPI(UsdGeom.Mesh.Define(stage, "/intact").GetPrim())
        keep = whole.CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, "faceVarying"
        )
        keep.Set([(0.0, 0.0), (1.0, 0.0)])
        keep.SetIndices([1, 0])  # already readable at the default
        # A primvar whose indices GENUINELY vary: pinning one sample would
        # publish that frame's mapping as the answer for every other frame.
        moving = UsdGeom.PrimvarsAPI(UsdGeom.Mesh.Define(stage, "/animated").GetPrim())
        vary = moving.CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, "faceVarying"
        )
        vary.Set([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)])
        vary.SetIndices(Vt.IntArray([0, 1, 2]), 0.0)
        vary.SetIndices(Vt.IntArray([2, 1, 0]), 10.0)
        stage.GetRootLayer().Save()

        self.assertEqual(pin(path), 1)  # only the split one
        stage = Usd.Stage.Open(path)
        fixed = UsdGeom.PrimvarsAPI(stage.GetPrimAtPath("/split")).GetPrimvar("st")
        self.assertEqual(list(fixed.GetIndices()), [0, 1, 2, 2, 1, 0])
        untouched = UsdGeom.PrimvarsAPI(stage.GetPrimAtPath("/intact")).GetPrimvar("st")
        self.assertEqual(list(untouched.GetIndices()), [1, 0])
        left = UsdGeom.PrimvarsAPI(stage.GetPrimAtPath("/animated")).GetPrimvar("st")
        self.assertIsNone(
            left.GetIndicesAttr().Get(),
            "a genuinely time-varying primvar was pinned to one frame's mapping",
        )
        self.assertEqual(left.GetIndicesAttr().GetNumTimeSamples(), 2, "samples lost")
        self.assertEqual(pin(path), 0)  # idempotent

    def test_template_mark_skinning_methods_matches_the_engine_s_behavior(self):
        """The copy stamps ``skinningMethod`` from Preserve Volume, both ways, and
        skips a mesh with no Armature modifier.

        mayaUsd writes this attribute but never reads it back, and Blender writes
        it for nothing -- so without the stamp a dual-quaternion skin returns
        deforming linearly."""
        try:
            from pxr import Usd, UsdGeom, UsdSkel
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        mark, _ = self._template_function(self.TEMPLATE, "mark_skinning_methods")
        self.assertIsNotNone(mark, "template lost mark_skinning_methods")
        # The copy calls its sibling path helpers. `_template_function` compiles
        # each in its OWN namespace, so every one has to be given what IT calls.
        helpers = {
            name: self._template_function(self.TEMPLATE, name)[0]
            for name in ("export_prim_path", "sanitize_prim_name")
        }
        for fn in (mark, *helpers.values()):
            fn.__globals__.update(helpers)
            fn.__globals__["re"] = __import__("re")

        path = os.path.join(self.tmp, "skin_probe.usda")
        stage = Usd.Stage.CreateNew(path)
        for name in ("dq", "lin", "plain"):
            UsdGeom.Mesh.Define(stage, "/" + name)
        stage.GetRootLayer().Save()

        class _Mod:
            def __init__(self, preserve):
                self.type = "ARMATURE"
                self.use_deform_preserve_volume = preserve

        class _Obj:
            def __init__(self, name, mods):
                self.name, self.type, self.parent, self.modifiers = (
                    name,
                    "MESH",
                    None,
                    mods,
                )

        class _Bpy:  # only `bpy.data.objects` is touched
            data = type("_D", (), {"objects": []})()

        bpy = _Bpy()
        bpy.data.objects = [
            _Obj("dq", [_Mod(True)]),
            _Obj("lin", [_Mod(False)]),
            _Obj("plain", []),  # no armature: not a skin, not stamped
        ]
        self.assertEqual(mark(bpy, path), 2)
        stage = Usd.Stage.Open(path)

        def method(prim_path):
            attr = UsdSkel.BindingAPI(
                stage.GetPrimAtPath(prim_path)
            ).GetSkinningMethodAttr()
            return str(attr.Get()) if attr and attr.HasAuthoredValue() else None

        self.assertEqual(method("/dq"), "dualQuaternion")
        self.assertEqual(method("/lin"), "classicLinear")
        self.assertIsNone(method("/plain"))

    def test_locator_fallback_loops_are_one_copy_across_the_three_templates(self):
        """The heuristic fallback of ``restore_usd_locators`` (a shapeless,
        childless plain transform gets a locator) is vendored into the Maya-side
        send templates too; the loop must be token-identical in all three."""
        import ast

        mono = si._TEMPLATE_DIR.parents[4]
        paths = [
            si._TEMPLATE_DIR / "_bake_scene.py",
            mono
            / "blendertk"
            / "blendertk"
            / "env_utils"
            / "maya_bridge"
            / "templates"
            / "import.py",
            mono
            / "blendertk"
            / "blendertk"
            / "env_utils"
            / "maya_bridge"
            / "templates"
            / "_save_scene.py",
        ]
        loops = []
        for path in paths:
            if not path.is_file():
                self.skipTest(f"sibling checkout missing: {path}")
            fn = self._template_function(path, "restore_usd_locators")[1]
            self.assertIsNotNone(fn, path)
            loop = next((n for n in fn.body if isinstance(n, ast.For)), None)
            self.assertIsNotNone(loop, path)
            loops.append(ast.dump(loop))
        self.assertEqual(len(set(loops)), 1, "locator fallback loops drifted apart")


class TestRestoreUsdLocators(MayaTkTestCase):
    """The USD inverse of the FBX Empty repair: CREATE locator shapes."""

    def _manifest(self, empties):
        import json

        path = os.path.join(self.tmp, "x.usd.manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(
                {"version": ptk.HandoffManifest.VERSION, "format": "names", "instances": [], "empties": empties},
                fh,
            )
        return path

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="mtk_usd_loc_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def test_childless_shapeless_transform_gets_a_locator_by_heuristic(self):
        marker = cmds.createNode("transform", name="marker")
        group = cmds.createNode("transform", name="grp")
        cmds.parent(cmds.polyCube(name="kid")[0], group)
        created = BlenderSceneImport._restore_usd_locators([marker, group], None)
        self.assertEqual(created, 1)
        self.assertEqual(
            cmds.nodeType(cmds.listRelatives(marker, shapes=True)[0]), "locator"
        )
        self.assertFalse(cmds.listRelatives(group, shapes=True))

    def test_manifest_rules_override_the_heuristic(self):
        parent_marker = cmds.createNode("transform", name="arrow")
        cmds.parent(cmds.polyCube(name="kid2")[0], parent_marker)
        plain_leaf = cmds.createNode("transform", name="leaf_group")
        manifest = self._manifest(
            [
                {
                    "name": "arrow",
                    "display_type": "ARROWS",
                },  # marked -> locator even as a parent
                {
                    "name": "leaf_group",
                    "maya_node_type": "group",
                },  # tagged group -> stays bare
            ]
        )
        created = BlenderSceneImport._restore_usd_locators(
            [parent_marker, plain_leaf], manifest
        )
        self.assertEqual(created, 1)
        self.assertTrue(cmds.listRelatives(parent_marker, shapes=True))
        self.assertFalse(cmds.listRelatives(plain_leaf, shapes=True))

    def test_flat_usd_preview_shaders_become_standard_surface(self):
        """mayaUsd imports a flat material as a usdPreviewSurface named after its
        Blender BSDF node; the pipeline wants a named standardSurface, SG spelled
        Maya's way. A textured one is the manifest replay's job and is left alone."""
        from mayatk.env_utils.usd import UsdUtils

        UsdUtils.load_plugin()
        cube = cmds.polyCube(name="flat_cube")[0]
        shader = cmds.shadingNode(
            "usdPreviewSurface", asShader=True, name="Principled_BSDF"
        )
        cmds.setAttr(f"{shader}.diffuseColor", 0.1, 0.2, 0.9, type="double3")
        cmds.setAttr(f"{shader}.roughness", 0.35)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="ball_mat"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        textured = cmds.shadingNode(
            "usdPreviewSurface", asShader=True, name="Principled_BSDF1"
        )
        tex = cmds.shadingNode("file", asTexture=True, name="crate_file")
        cmds.connectAttr(f"{tex}.outColor", f"{textured}.diffuseColor", force=True)
        sg2 = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="crate_mat"
        )
        cmds.connectAttr(f"{textured}.outColor", f"{sg2}.surfaceShader", force=True)

        converted = BlenderSceneImport()._convert_usd_preview_shaders(
            [sg, sg2, shader, textured, cube]
        )
        self.assertEqual(converted, 1)
        self.assertFalse(cmds.objExists(shader))
        self.assertTrue(
            cmds.objExists("ball_mat")
            and cmds.nodeType("ball_mat") == "standardSurface"
        )
        self.assertTrue(cmds.objExists("ball_matSG"))
        self.assertEqual(
            [round(v, 2) for v in cmds.getAttr("ball_mat.baseColor")[0]],
            [0.1, 0.2, 0.9],
        )
        self.assertAlmostEqual(
            cmds.getAttr("ball_mat.specularRoughness"), 0.35, places=3
        )
        self.assertEqual(
            cmds.nodeType(textured), "usdPreviewSurface"
        )  # textured: untouched

    def test_a_leaf_joint_is_a_skeleton_tip_not_a_marker(self):
        """Joints derive from transform; a shapeless leaf joint must stay a joint."""
        root = cmds.joint(name="j_root")
        tip = cmds.joint(name="j_tip")
        marker = cmds.createNode("transform", name="marker2")
        created = BlenderSceneImport._restore_usd_locators([root, tip, marker], None)
        self.assertEqual(created, 1)
        self.assertFalse(cmds.listRelatives(tip, shapes=True))
        self.assertTrue(cmds.listRelatives(marker, shapes=True))

    def test_names_are_matched_usd_spelled(self):
        """The manifest holds Blender names; the import spelled them as prims."""
        node = cmds.createNode("transform", name="Chair_001")  # Blender "Chair.001"
        manifest = self._manifest([{"name": "Chair.001", "maya_node_type": "locator"}])
        cmds.parent(
            cmds.polyCube(name="kid3")[0], node
        )  # a parent: only the rule says locator
        self.assertEqual(BlenderSceneImport._restore_usd_locators([node], manifest), 1)


class TestUsdContainerSkeletons(MayaTkTestCase):
    """Blender writes an armature's DATA as a Skeleton prim nested under the
    object's Xform, and mayaUsd turns every Skeleton prim into a joint of its own
    -- unless it carries ``customData Maya:generated``, its own exporter's word
    for "a container, not a node". Unstamped, the container joint sat between
    the armature's transform and its root joint, at the armature's origin, and a
    bone id (``<armature>/<bone>``) matched it EXACTLY whenever the armature data
    is named like its root bone -- always, for a Maya joint that went to Blender
    and back. The rig transfer then built and verified against it: 2.4-2.6 m off
    on the production module, read as "the carrier drops the joint at the
    origin" (backlog 2026-09-17). The joint itself was never misplaced.

    Only a CONTAINER may be stamped (measured, mayaUsd 0.30): a Skeleton carrying
    its own transform -- a static export merges a leaf armature's object into it
    -- and a root-level Skeleton both arrived with NO joints at all once marked.
    """

    TEMPLATE = si._TEMPLATE_DIR / "_import_scene_usd.py"
    SOURCE = (
        si._TEMPLATE_DIR.parents[4] / "blendertk" / "blendertk" / "env_utils" / "usd.py"
    )

    def setUp(self):
        super().setUp()
        try:
            from pxr import Usd  # noqa: F401
        except ImportError:
            self.skipTest("pxr not bundled with this Maya")
        self.tmp = tempfile.mkdtemp(prefix="mtk_usd_skel_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _mark(self):
        mark, _ = TestUsdPullRouteContracts._template_function(
            self.TEMPLATE, "mark_container_skeletons"
        )
        self.assertIsNotNone(mark, "template lost mark_container_skeletons")
        return mark

    def _blender_layout(self):
        """A layer shaped the way Blender 5.1's exporter writes armatures (probed):
        an animated export's object Xform holding its data's Skeleton; a static
        export's leaf armature MERGED into its Skeleton, transform and all; and a
        Skeleton at the root. Maya centimetres, Y-up, like the template's."""
        from pxr import Gf, Usd, UsdGeom, UsdSkel, Vt

        path = os.path.join(self.tmp, "armatures.usda")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)

        def skeleton(prim_path, joint, rest):
            skel = UsdSkel.Skeleton.Define(stage, prim_path)
            UsdSkel.BindingAPI.Apply(skel.GetPrim())
            skel.CreateJointsAttr([joint])
            # Blender's rest pose is identity; the placement is all in the pose
            # (a joint nothing is bound to exports no bind -- see mayaUsd).
            skel.CreateBindTransformsAttr(Vt.Matrix4dArray([Gf.Matrix4d(1.0)]))
            skel.CreateRestTransformsAttr(
                Vt.Matrix4dArray([Gf.Matrix4d(1.0).SetTranslate(Gf.Vec3d(*rest))])
            )
            return skel

        grp = UsdGeom.Xform.Define(stage, "/lone_grp")
        grp.AddTranslateOp().Set((120.0, 40.0, -60.0))
        arm = UsdGeom.Xform.Define(stage, "/lone_grp/lone_jnt")  # the OBJECT
        arm.AddTranslateOp().Set((0.0, 0.0, 0.0))
        skeleton("/lone_grp/lone_jnt/lone_jnt", "lone_jnt", (20.0, 10.0, 5.0))

        UsdGeom.Xform.Define(stage, "/merged_grp").AddTranslateOp().Set(
            (0.0, 30.0, 0.0)
        )
        merged = skeleton("/merged_grp/solo_arm", "solo_arm", (0.0, 0.0, 0.0))
        merged.AddTranslateOp().Set((-100.0, 20.0, -50.0))  # the object's own

        skeleton("/root_skel", "root_jnt", (5.0, 6.0, 7.0))
        stage.GetRootLayer().Save()
        with open(path + ".manifest.json", "w", encoding="utf-8") as fh:
            json.dump({"version": ptk.HandoffManifest.VERSION, "format": "names", "instances": []}, fh)
        return path

    @staticmethod
    def _stamped(path):
        from pxr import Usd

        stage = Usd.Stage.Open(path)
        return sorted(
            str(p.GetPath())
            for p in stage.Traverse()
            if p.GetCustomDataByKey("Maya:generated")
        )

    def test_only_a_container_skeleton_is_marked(self):
        from pxr import Usd

        mark = self._mark()
        path = self._blender_layout()
        self.assertEqual(mark(path), 1)
        self.assertEqual(self._stamped(path), ["/lone_grp/lone_jnt/lone_jnt"])
        self.assertEqual(mark(path), 0, "a marked layer must report nothing to do")
        # An author who already SAID something is not overruled.
        stage = Usd.Stage.Open(path)
        stage.GetPrimAtPath("/lone_grp/lone_jnt/lone_jnt").SetCustomDataByKey(
            "Maya:generated", False
        )
        stage.GetRootLayer().Save()
        self.assertEqual(mark(path), 0)
        self.assertEqual(self._stamped(path), [])

    def test_a_marked_container_imports_as_no_joint_and_the_bone_id_resolves(self):
        from mayatk.rig_utils.rig_graph_build import RigGraphBuilder

        path = self._blender_layout()
        self._mark()(path)
        imported = BlenderSceneImport().import_payload(path, via="usd")

        def at(node):
            return [round(v, 3) for v in cmds.xform(node, q=True, ws=True, t=True)]

        # The joint sits DIRECTLY under the armature's transform -- the FBX
        # route's shape -- and the container left no joint behind.
        joint = "|lone_grp|lone_jnt|lone_jnt"
        self.assertEqual(cmds.ls("lone_jnt", type="joint", long=True), [joint])
        self.assertEqual(at(joint), [140.0, 50.0, -55.0])
        builder = RigGraphBuilder()
        builder._index(imported)
        self.assertEqual(builder._node("/lone_grp/lone_jnt/lone_jnt"), joint)

        # Left unmarked, so nothing is lost: the merged leaf keeps its object
        # transform, the root-level skeleton its joints.
        self.assertIn(
            "|merged_grp|solo_arm|solo_arm",
            cmds.ls("solo_arm", type="joint", long=True),
        )
        self.assertEqual(at("|merged_grp|solo_arm|solo_arm"), [-100.0, 50.0, -50.0])
        roots = cmds.ls("root_jnt", type="joint", long=True)
        self.assertEqual(len(roots), 1)
        self.assertEqual(at(roots[0]), [5.0, 6.0, 7.0])

    def test_the_template_marks_what_it_exports(self):
        """``export_usd`` runs the pass on every layer it writes, after the fold
        (which renames prims)."""
        body = _function_text(self.TEMPLATE, "export_usd")
        self.assertIn("mark_container_skeletons(OUT_USD)", body)
        self.assertLess(
            body.index("fold_single_mesh_xforms(OUT_USD)"),
            body.index("mark_container_skeletons(OUT_USD)"),
        )

    def test_the_copy_is_blendertk_s_source_both_ways(self):
        """AST identity with ``btk.UsdUtils.mark_container_skeletons`` (docstrings
        aside): a change on EITHER side fails here, not only a drift in the copy."""
        if not self.SOURCE.is_file():
            self.skipTest(f"sibling blendertk checkout missing: {self.SOURCE}")
        _, copy = TestUsdPullRouteContracts._template_function(
            self.TEMPLATE, "mark_container_skeletons"
        )
        self.assertIsNotNone(copy, "template lost mark_container_skeletons")
        source = next(
            (
                fn
                for cls in ast.parse(self.SOURCE.read_text(encoding="utf-8")).body
                if isinstance(cls, ast.ClassDef) and cls.name == "UsdUtils"
                for fn in cls.body
                if isinstance(fn, ast.FunctionDef)
                and fn.name == "mark_container_skeletons"
            ),
            None,
        )
        self.assertIsNotNone(source, "btk.UsdUtils lost mark_container_skeletons")

        def code(fn):
            body = list(fn.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]  # the docstrings differ by design
            # Names and defaults, not annotations: the public method is typed,
            # the template's copies are not -- neither changes what runs.
            args = [a.arg for a in fn.args.args if a.arg not in ("self", "cls")]
            defaults = [ast.dump(d) for d in fn.args.defaults]
            return ast.dump(ast.Module(body=body, type_ignores=[])), args, defaults

        self.assertEqual(code(copy), code(source))


class TestPayloadSectionPlan(MayaTkTestCase):
    """``import_payload``'s scene sections are a declared plan, not a hand-run chain.

    The carrier import is stubbed -- the point under test is which sections the
    plan admits, in what order, and how they are counted for progress -- so the
    steps run against an empty import and report without touching a real FBX.
    """

    def setUp(self):
        super().setUp()
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        self.tmp = tempfile.mkdtemp(prefix="mtk_payload_plan_")
        self.payload = os.path.join(self.tmp, "payload.fbx")
        with open(self.payload, "wb") as fh:
            fh.write(b"stub")
        self.engine = si.BlenderSceneImport()
        self.engine._import_fbx = lambda path, opts: []

    def tearDown(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _sidecar(self, data, raw=None):
        with open(self.payload + ".manifest.json", "w", encoding="utf-8") as fh:
            fh.write(raw) if raw is not None else json.dump(data, fh)

    def _reports(self, **kwargs):
        seen = []
        self.engine.import_payload(
            self.payload, step=lambda d, t, m: seen.append((d, t, m)), **kwargs
        )
        return seen

    @staticmethod
    def _shots_section():
        return {"version": 2, "shots": [], "scene_fps": 24.0}

    def test_no_sidecar_runs_only_the_carrier_steps(self):
        labels = [m for _, _, m in self._reports()]
        self.assertEqual(
            labels, ["Importing the FBX", "Rebuilding instances and materials"]
        )

    def test_a_carried_section_is_admitted_and_counted(self):
        self._sidecar({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})
        seen = self._reports()
        # The shots section lands through the scene-data step (shots and every
        # other portable record, 2026-09-19).
        self.assertEqual([m for _, _, m in seen][-1], "Landing the scene data")
        self.assertTrue(
            all(t == 3 for _, t, _ in seen),
            "the progress total must count the steps that will really run",
        )

    def test_an_absent_section_is_not_counted(self):
        self._sidecar({"version": ptk.HandoffManifest.VERSION, "materials": []})
        seen = self._reports()
        self.assertTrue(all(t == 2 for _, t, _ in seen))

    def test_the_option_gate_drops_a_carried_section(self):
        self._sidecar({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})
        self.assertIn(
            "Landing the scene data", [m for _, _, m in self._reports()]
        )  # the label this gate must remove -- a vacuous check otherwise
        labels = [m for _, _, m in self._reports(scene_data=False)]
        self.assertNotIn("Landing the scene data", labels)

    def test_the_clock_is_not_section_gated(self):
        """With no ``scene`` section the applier falls back to the payload's own
        time setup, so *adopt_scene* alone must admit the step."""
        self._sidecar({"version": ptk.HandoffManifest.VERSION, "materials": []})
        labels = [m for _, _, m in self._reports(adopt_scene=True)]
        self.assertIn("Adopting the scene clock", labels)

    def test_sections_run_in_the_declared_order(self):
        self._sidecar(
            {
                "version": ptk.HandoffManifest.VERSION,
                "shots": self._shots_section(),
                "rig": {"graph": {}, "plan": {}},
            }
        )
        labels = [m for _, _, m in self._reports(adopt_scene=True)]
        self.assertEqual(
            labels[-3:],
            ["Adopting the scene clock", "Landing the scene data", "Building the rig"],
            "the shots name what every step rebuilt; the rig verifies after both",
        )

    def test_a_failed_section_is_logged_and_never_costs_the_import(self):
        self._sidecar({"version": ptk.HandoffManifest.VERSION, "shots": self._shots_section()})

        def boom(*a, **k):
            raise RuntimeError("section blew up")

        self.engine._apply_scene_data = boom
        with self.assertLogs(self.engine.logger, level=logging.WARNING) as caught:
            self.engine.import_payload(self.payload)
        self.assertTrue(
            any("Landing the scene data failed" in m for m in caught.output),
            caught.output,
        )

    def test_an_unreadable_sidecar_warns_once_and_imports_anyway(self):
        self._sidecar(None, raw="{not json")
        with self.assertLogs(self.engine.logger, level=logging.WARNING) as caught:
            self.engine.import_payload(self.payload)
        self.assertTrue(
            any("Unreadable manifest" in m for m in caught.output), caught.output
        )

    def test_an_unreadable_usd_sidecar_is_refused_before_the_scene_is_touched(self):
        """A USD flattens its instancing and its sidecar replays it, so a damaged
        sidecar is refused as a missing one is. Bug: it warned and landed the USD
        flat. Fixed: 2026-12-03"""
        usd = os.path.join(self.tmp, "payload.usd")
        with open(usd, "wb") as fh:
            fh.write(b"stub")
        with open(ptk.HandoffManifest.path_for(usd), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        before = set(cmds.ls())
        with self.assertRaises(RuntimeError) as refused:
            self.engine.import_payload(usd, via="usd")
        self.assertIn("Unreadable USD manifest", str(refused.exception))
        self.assertEqual(set(cmds.ls()), before)

    def test_a_manifest_of_an_unknown_version_stops_the_import_before_the_scene_is_touched(self):
        """A hand-off written by a newer toolkit is a setup to fix, said with
        both numbers, never a scene landed without what its manifest held."""
        newer = ptk.HandoffManifest.VERSION + 1
        self._sidecar({"version": newer, "materials": []})
        imported = []
        self.engine._import_fbx = lambda path, opts: imported.append(path) or []
        seen = []
        with self.assertRaises(RuntimeError) as stopped:
            self.engine.import_payload(self.payload, step=lambda d, t, m: seen.append(m))
        said = str(stopped.exception)
        self.assertIn(f"version {newer}", said)
        self.assertIn(f"{ptk.HandoffManifest.OLDEST} to {ptk.HandoffManifest.VERSION}", said)
        self.assertIn("update the toolkit on this side", said)
        self.assertEqual((imported, seen), ([], []))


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
        structs = BlenderSceneImport._blend_block_structs(path)
        self.assertTrue({"Object", "Mesh", "FCurve"} <= structs, structs)

    def test_gzip_wrapped_blend_reads_like_the_raw_one(self):
        """Blender <= 2.9 compressed with gzip; the stdlib undoes it."""
        import gzip

        raw = self._path("constraint.blend")
        wrapped = os.path.join(self.dir, "gz.blend")
        with open(raw, "rb") as src, gzip.open(wrapped, "wb") as dst:
            shutil.copyfileobj(src, dst)
        self.assertEqual(
            BlenderSceneImport._blend_block_structs(wrapped),
            BlenderSceneImport._blend_block_structs(raw),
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


def _triangle_glb(path):
    """A one-triangle .glb: node "Tri" 1 m up, one untextured material."""
    import struct as _struct

    positions = _struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    indices = _struct.pack("<3H", 0, 1, 2) + b"\x00\x00"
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
    rest = _struct.pack("<I4s", len(blob), b"BIN\x00") + blob
    with open(path, "wb") as fh:
        fh.write(_struct.pack("<4sII", b"glTF", 2, 20 + len(payload) + len(rest)))
        fh.write(_struct.pack("<I4s", len(payload), b"JSON") + payload)
        fh.write(rest)
    return path


class _NoBlender(BlenderSceneImport):
    """An engine on a machine with no Blender install."""

    @property
    def blender_path(self):
        return None


class TestGltfWithoutBlender(unittest.TestCase):
    """A glTF reaches Maya with or without Blender.

    REGRESSION (2026-10-09): Blender was the ONLY route, so a machine without it
    could not import a .glb at all, and Blender 5.1 refuses every KTX2
    deliverable ("Extension KHR_texture_basisu is not available on this addon
    version") -- the import failed with a 1 200 character message box. Blender
    stays preferred; ``ptk.MeshConvert.gltf_to_fbx`` writes the same payload when
    there is none or it fails, and a failed run reports one line.
    """

    def setUp(self):
        self.temp = ptk.TempArtifacts("mtk_gltf_fallback", policy="scoped")
        self.addCleanup(self.temp.cleanup)
        self.glb = _triangle_glb(self.temp.path(extension=".glb"))
        self.payload = []

    def _route(self, engine, **kw):
        """Run import_scene with both conversions and the import stubbed;
        return the ``via`` the payload was imported as."""
        fbx = self.temp.path(extension=".fbx")
        open(fbx, "wb").close()
        result = ptk.CachedArtifact.Result(fbx, True, None)
        engine._cached_gltf_fallback = lambda src, **_: (
            self.payload.append(src) or result
        )

        def imported(path, via="fbx", **_):
            self.via = via
            return ["|Tri"]

        engine.import_payload = imported
        engine.import_scene(self.glb, scene_settings=False, **kw)
        return self.via

    def test_no_blender_converts_with_the_built_in_converter(self):
        self.assertEqual(self._route(_NoBlender(), via="usd"), "fbx")
        self.assertEqual(self.payload, [os.path.abspath(self.glb)])

    def test_a_blender_failure_on_a_gltf_falls_back(self):
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")

        def refused(*_, **__):
            raise RuntimeError("Blender could not convert x.glb: Extension refused")

        engine._cached_conversion = refused
        self.assertEqual(self._route(engine), "fbx")
        self.assertEqual(len(self.payload), 1)

    def test_a_blend_failure_is_not_retried(self):
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        blend = self.temp.path(extension=".blend")
        open(blend, "wb").close()

        def refused(*_, **__):
            raise RuntimeError("broken scene")

        engine._cached_conversion = refused
        engine._cached_gltf_fallback = lambda *a, **k: self.fail("no fallback")
        with self.assertRaisesRegex(RuntimeError, "broken scene"):
            engine.import_scene(blend, scene_settings=False)

    def test_both_failures_are_reported_together(self):
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")

        def refused(*_, **__):
            raise RuntimeError("blender-reason")

        def also(*_, **__):
            raise ValueError("converter-reason")

        engine._cached_conversion = refused
        engine._cached_gltf_fallback = also
        with self.assertRaises(RuntimeError) as ctx:
            engine.import_scene(self.glb, scene_settings=False)
        self.assertIn("blender-reason", str(ctx.exception))
        self.assertIn("converter-reason", str(ctx.exception))

    def test_a_stop_request_is_never_a_fallback(self):
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")

        def stopped(*_, **__):
            raise ptk.OperationCancelled("stopped")

        engine._cached_conversion = stopped
        engine._cached_gltf_fallback = lambda *a, **k: self.fail("no fallback")
        with self.assertRaises(ptk.OperationCancelled):
            engine.import_scene(self.glb, scene_settings=False)

    def test_a_failed_run_reports_one_line(self):
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")
        error = RuntimeError(
            "blender.exe did not produce ... Output tail:\n" + "x" * 900
        )
        error.output = "x" * 900
        error.summary = "Extension KHR_texture_basisu is not available"
        error.script_path = "s.py"
        concise = engine._conversion_failure("C:/a/asset.glb", error)
        self.assertEqual(
            str(concise),
            "Blender could not convert asset.glb: "
            "Extension KHR_texture_basisu is not available",
        )
        self.assertEqual(concise.script_path, "s.py")
        stub = RuntimeError("not the runner's")
        self.assertIs(engine._conversion_failure("a.glb", stub), stub)

    def test_a_refusing_importer_is_reported_once(self):
        """The importer that is registered and refuses has said why; trying the
        other spelling buried that under "could not be found"."""
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            importer = _template_function(template, "_import_gltf", deps=("SRC_PATH",))
            tried = []

            def refuse(**_):
                tried.append("import_scene.gltf")
                raise RuntimeError(
                    "Error: Extension KHR_texture_basisu is not available on this "
                    "addon version\n"
                )

            bpy = SimpleNamespace(
                ops=SimpleNamespace(
                    import_scene=SimpleNamespace(gltf=refuse),
                    wm=SimpleNamespace(gltf_import=lambda **_: tried.append("wm")),
                )
            )
            with self.subTest(template=template.name):
                with self.assertRaises(RuntimeError) as ctx:
                    importer(bpy)
                self.assertEqual(
                    str(ctx.exception),
                    "Extension KHR_texture_basisu is not available on this addon version",
                )
                self.assertEqual(tried, ["import_scene.gltf"])

    def test_an_unregistered_importer_spelling_moves_on(self):
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            importer = _template_function(template, "_import_gltf", deps=("SRC_PATH",))
            tried = []

            def missing(**_):
                raise RuntimeError(
                    'Calling operator "bpy.ops.import_scene.gltf" error, could not be found'
                )

            bpy = SimpleNamespace(
                ops=SimpleNamespace(
                    import_scene=SimpleNamespace(gltf=missing),
                    wm=SimpleNamespace(gltf_import=lambda **_: tried.append("wm")),
                )
            )
            with self.subTest(template=template.name):
                importer(bpy)
                self.assertEqual(tried, ["wm"])

    def test_gltf_material_extras_do_not_reach_the_fbx(self):
        """REGRESSION (2026-10-09): every FBX2glTF material carries
        ``extras.fromFBX``; Blender kept it as a custom property, its FBX exporter
        wrote it, and Maya's importer printed 56 setAttr errors for one file."""
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            drop = _template_function(template, "_drop_material_extras")

            class _Material(dict):
                pass

            mat = _Material(fromFBX={"isTruePBR": True})
            bpy = SimpleNamespace(data=SimpleNamespace(materials=[mat]))
            with self.subTest(template=template.name):
                drop(bpy)
                self.assertEqual(dict(mat), {})
            source = _template_text(template)
            self.assertIn(
                "    _drop_material_extras(bpy)\n    _unpack_images(bpy)", source
            )

    def test_a_webp_map_is_unpacked_as_png(self):
        """REGRESSION (2026-10-09): a glTF's WebP lightmaps were written as WebP
        (and one named "*.png" kept that extension over WebP bytes); Maya reads
        neither -- a file node on one reports 0 x 0."""
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            unpack = _template_function(
                template,
                "_unpack_images",
                deps=(
                    "TEX_DIR",
                    "_IMAGE_EXTENSIONS",
                    "_MAYA_UNREADABLE_FORMATS",
                    "_image_filename",
                    "_classified_names",
                    "_images_feeding",
                    "_map_suffix",
                    "_PBR_SOCKETS",
                    "_GLTF_OUTPUT_SOCKETS",
                ),
            )
            out_dir = self.temp.dir_path(name=f"tex_{template.stem}")
            unpack.__globals__.update(TEX_DIR=out_dir, os=os)
            saved = []

            class _Image:
                packed_file = object()

                def __init__(self, name, file_format):
                    self.name, self.file_format = name, file_format
                    self.filepath_raw = ""

                def save(self):
                    saved.append(
                        (os.path.basename(self.filepath_raw), self.file_format)
                    )

            images = [
                _Image("OFFICE_Lightmap.png", "WEBP"),
                _Image("atlas.webp", "WEBP"),
            ]
            bpy = SimpleNamespace(data=SimpleNamespace(images=images, materials=[]))
            with self.subTest(template=template.name):
                unpack(bpy)
                self.assertEqual(
                    sorted(saved),
                    [("OFFICE_Lightmap.png", "PNG"), ("atlas.png", "PNG")],
                )

    def test_the_built_in_converter_folds_names_as_the_consumer_does(self):
        from pythontk.file_utils.mesh_convert import _gltf2fbx

        for name in ("Box.001", "1st", "a b-c", "ok_name", "café"):
            with self.subTest(name=name):
                self.assertEqual(
                    _gltf2fbx._safe_name(name, "fallback"),
                    BlenderSceneImport._maya_safe_name(name),
                )

    def test_a_stub_failure_is_raised_as_it_is(self):
        """An error that is not the runner's passes through -- never chained to
        itself as its own cause."""
        engine = BlenderSceneImport(blender_path="X:/fake/blender.exe")

        def fail(*_, **__):
            raise RuntimeError("stub")

        engine._run_script = fail
        with self.assertRaises(RuntimeError) as ctx:
            engine.convert(self.glb, self.temp.path(extension=".fbx"))
        self.assertEqual(str(ctx.exception), "stub")
        self.assertIsNot(ctx.exception.__cause__, ctx.exception)

    def test_the_built_in_converter_names_maps_as_the_template_does(self):
        """Both producers' files are classified by ONE consumer, by filename."""
        import itertools

        from pythontk.file_utils.mesh_convert import _gltf2fbx

        roles = (
            "Base Color",
            "Alpha",
            "Metallic",
            "Roughness",
            "Occlusion",
            "Normal",
            "Emission Color",
        )
        for template in (si._IMPORT_TEMPLATE, si._IMPORT_TEMPLATE_USD):
            suffix_for = _template_function(template, "_map_suffix")
            for n in range(len(roles) + 1):
                for combo in itertools.combinations(roles, n):
                    with self.subTest(template=template.name, roles=combo):
                        self.assertEqual(
                            suffix_for(set(combo)), _gltf2fbx._map_suffix(set(combo))
                        )


class TestGltfFallbackImportsInMaya(MayaTkTestCase):
    """The built-in converter's payload through the REAL importer and manifest
    replay: what a Maya without Blender gets for a .glb (verified 2026-10-09 on
    a production KTX2 assembly and a skinned, animated rig as well)."""

    def test_a_glb_lands_without_blender(self):
        temp = ptk.TempArtifacts("mtk_gltf_fallback_live", policy="scoped")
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


class TestLightsBuildFromTheirStatements(MayaTkTestCase):
    """The return leg's ``lights`` section (``ptk.LightTransfer``): each node that
    landed on an entry's path is made that entry's light, once, by
    ``LightStatements.build``, whatever the importer made of it."""

    @staticmethod
    def _entry(path, light, **turn):
        return ptk.LightTransfer.entry(path, light, **turn)

    def _landed(self, *nodes):
        return BlenderSceneImport._landed_paths(cmds.ls(list(nodes), long=True))

    def test_each_node_on_a_path_becomes_its_light_and_strays_are_named(self):
        rig = cmds.group(empty=True, name="rig")
        lamp = cmds.spaceLocator(name="Lamp")[0]  # the FBX importer's null
        lamp = cmds.parent(lamp, rig)[0]
        sun = cmds.rename(cmds.shadingNode("pointLight", asLight=True), "Sun")
        stray = cmds.rename(cmds.shadingNode("pointLight", asLight=True), "Stray")
        dotted = cmds.createNode("transform", name="lampFBXASC046001")
        landed = self._landed(rig, "|rig|Lamp", sun, stray, dotted)
        point = {"type": "SphereLight", "intensity": 4e-4, "normalize": True,
                 "radius": 0.05}
        manifest = {"lights": [
            self._entry(["rig", "Lamp"], point),
            self._entry(["Sun"], {"type": "DistantLight", "intensity": 3.0,
                                  "normalize": True, "angle": 0.5}),
            # Blender's name, as Maya's FBX importer spells it.
            self._entry(["lamp.001"], point),
            self._entry(["Gone"], point),
        ]}
        engine = BlenderSceneImport()
        with self.assertLogs(engine.logger, level="WARNING") as caught:
            met = engine._apply_lights(manifest, landed, carrier="fbx")
        self.assertEqual(met, 3)

        def kinds(node):
            return [cmds.nodeType(s) for s in cmds.listRelatives(node, shapes=True) or []]

        self.assertEqual(kinds("|rig|Lamp"), ["pointLight"])
        self.assertEqual(kinds("|Sun"), ["directionalLight"])
        self.assertEqual(kinds("|lampFBXASC046001"), ["pointLight"])
        self.assertAlmostEqual(cmds.getAttr("|Sun|SunShape.intensity"), 3.0)
        said = " | ".join(caught.output)
        self.assertIn("Gone", said)  # a statement whose node did not arrive
        self.assertIn("Stray", said)  # a light no statement claims
        self.assertEqual(kinds("|Stray"), ["pointLight"], "left as imported")

    def test_an_aim_turns_the_node_from_the_senders_axes(self):
        """Where the carrier lost the light's rotation, its aim and roll ride the
        entry in the sender's axes: Blender's Z-up straight down is Maya's -Y."""
        node = cmds.createNode("transform", name="Key")
        cmds.setAttr(node + ".scale", 2, 2, 2)
        manifest = {"lights": [self._entry(
            ["Key"],
            {"type": "SphereLight", "intensity": 4e-4, "normalize": True, "radius": 0.0,
             "treatAsPoint": True},
            aim=[0.0, 0.0, -1.0], right=[1.0, 0.0, 0.0], axis_up="Z",
        )]}
        BlenderSceneImport()._apply_lights(manifest, self._landed(node), carrier="fbx")
        m = cmds.xform("|Key", query=True, matrix=True, worldSpace=True)
        aim = [-v / 2.0 for v in m[8:11]]
        for got, want in zip(aim, (0.0, -1.0, 0.0)):
            self.assertAlmostEqual(got, want, places=5)
        for got, want in zip(m[0:3], (2.0, 0.0, 0.0)):
            self.assertAlmostEqual(got, want, places=5)

    def test_an_aim_keeps_the_nodes_children_where_they_stand(self):
        """REGRESSION (2026-12-05 review): the turn set the node's world matrix
        and swung its children with it; blendertk's keeps each child's world
        matrix, and so does this build."""
        node = cmds.createNode("transform", name="Key")
        kid = cmds.createNode("transform", name="kid", parent=node)
        cmds.setAttr(kid + ".translate", 0.0, 0.0, -50.0)
        before = cmds.xform("|Key|kid", query=True, matrix=True, worldSpace=True)
        manifest = {"lights": [self._entry(
            ["Key"],
            {"type": "SphereLight", "intensity": 4e-4, "normalize": True, "radius": 0.0,
             "treatAsPoint": True},
            aim=[0.0, 0.0, -1.0], right=[1.0, 0.0, 0.0], axis_up="Z",
        )]}
        BlenderSceneImport()._apply_lights(manifest, self._landed(node), carrier="fbx")
        m = cmds.xform("|Key", query=True, matrix=True, worldSpace=True)
        for got, want in zip(m[8:11], (0.0, 1.0, 0.0)):  # turned: its -Z down
            self.assertAlmostEqual(got, want, places=5)
        after = cmds.xform("|Key|kid", query=True, matrix=True, worldSpace=True)
        for got, want in zip(after, before):
            self.assertAlmostEqual(got, want, places=4)

    def test_a_hidden_entry_is_built_hidden(self):
        """REGRESSION (2026-12-05 review): a light its sender states ``hidden``
        (a Blender light off in the render) arrived visible and lighting. Its
        light shape is hidden, as blendertk's build hides the light object, so
        it reads as contributing nothing (``LightUtils.light_contributes``, the
        sender's own test); its transform and children stay visible."""
        from mayatk.light_utils._light_utils import LightUtils

        node = cmds.createNode("transform", name="Off")
        cmds.createNode("transform", name="kid", parent=node)
        manifest = {"lights": [self._entry(
            ["Off"],
            {"type": "SphereLight", "intensity": 4e-4, "normalize": True, "radius": 0.05},
            hidden=True,
        )]}
        BlenderSceneImport()._apply_lights(manifest, self._landed(node), carrier="fbx")
        shape = cmds.listRelatives("|Off", shapes=True, fullPath=True)[0]
        self.assertEqual(cmds.nodeType(shape), "pointLight")
        self.assertFalse(LightUtils.light_contributes(shape))
        self.assertTrue(cmds.getAttr("|Off.visibility"))
        self.assertTrue(cmds.getAttr("|Off|kid.visibility"))

    def test_a_landed_path_drops_the_import_namespace(self):
        cmds.namespace(add="_usd_pull")
        top = cmds.group(empty=True, name="_usd_pull:root")
        child = cmds.createNode("transform", name="_usd_pull:Light", parent=top)
        landed = dict(
            (path, h) for h, path in BlenderSceneImport._landed_paths(cmds.ls([top, child], long=True))
        )
        self.assertIn(("root", "Light"), landed)


class TestUsdLightPrimsTheImporterLeaves(MayaTkTestCase):
    """A light prim mayaUsd reads as nothing still becomes its light.

    mayaUsd 0.30 imports nothing for a UsdLux ``DiskLight`` (nor a
    ``DomeLight``): no transform, no light, with or without MtoA (measured
    2026-12-05, the light proof's disk case: the USD route logged "The light
    key did not arrive" and rendered black while the FBX route built it within
    0.01 percent). The build makes the carrier's node the light whatever the
    importer made of it, nothing included: a transform lands at the prim's
    path and place, and the statement is built on it."""

    def setUp(self):
        super().setUp()
        from mayatk.env_utils.usd import UsdUtils

        UsdUtils.load_plugin()
        if not cmds.pluginInfo("mtoa", query=True, loaded=True):
            try:
                cmds.loadPlugin("mtoa", quiet=True)
            except RuntimeError:
                self.skipTest("mtoa does not load: no aiAreaLight to build")
        self._store = ptk.TempArtifacts("mtk_usd_disk_test", policy="scoped")
        self.addCleanup(self._store.cleanup)

    def _payload(self):
        """Blender's writer's shape of a disk 1 m up under a rig, and one at
        the root, in a centimeter stage (the bridge's), with their entries."""
        from pxr import Gf, Usd, UsdGeom, UsdLux

        path = os.path.join(self._store.dir_path(), "payload.usda")
        stage = Usd.Stage.CreateNew(path)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
        UsdGeom.SetStageMetersPerUnit(stage, 0.01)
        rig = UsdGeom.Xform.Define(stage, "/key_rig")
        rig.AddTranslateOp().Set(Gf.Vec3d(0.0, 100.0, 0.0))
        for prim_path, at in (("/key_rig/key", (0.0, 0.0, 0.0)), ("/solo", (50.0, 30.0, 0.0))):
            disk = UsdLux.DiskLight.Define(stage, prim_path)
            disk.AddTranslateOp().Set(Gf.Vec3d(*at))
            disk.AddRotateXYZOp().Set(Gf.Vec3f(-90.0, 0.0, 0.0))
            disk.CreateRadiusAttr(25.0)
        stage.GetRootLayer().Save()
        disk = {"type": "DiskLight", "intensity": 1.0, "normalize": True, "radius": 0.25}
        with open(path + ".manifest.json", "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "version": ptk.HandoffManifest.VERSION,
                    "format": "names",
                    "instances": [],
                    "lights": [
                        ptk.LightTransfer.entry(["key_rig", "key"], disk),
                        ptk.LightTransfer.entry(["solo"], disk),
                    ],
                },
                fh,
            )
        return path

    def test_a_disk_light_arrives_as_its_light_at_its_prims_place(self):
        imported = BlenderSceneImport().import_payload(self._payload(), via="usd")
        for node, at in (("|key_rig|key", [0.0, 100.0, 0.0]), ("|solo", [50.0, 30.0, 0.0])):
            with self.subTest(node=node):
                self.assertTrue(cmds.objExists(node), f"{node} did not land")
                shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
                self.assertEqual([cmds.nodeType(s) for s in shapes], ["aiAreaLight"])
                self.assertEqual(cmds.getAttr(shapes[0] + ".aiTranslator"), "disk")
                got = cmds.xform(node, query=True, worldSpace=True, translation=True)
                for g, w in zip(got, at):
                    self.assertAlmostEqual(g, w, places=4)
                aim = cmds.xform(node, query=True, worldSpace=True, matrix=True)[8:11]
                self.assertAlmostEqual(-aim[1] / math.sqrt(sum(v * v for v in aim)), -1.0, places=4)
                self.assertIn(node, cmds.ls(imported, long=True))


class TestUsdPullLandsTheScenesUnit(MayaTkTestCase):
    """A Blender scene pulled on USD lands at its size whatever its unit.

    REGRESSION (2026-12-05, the light proof): a ``scale_length`` 0.01 scene's
    layer stated 0.01 over values 100 times Maya's centimeters (Blender's
    writer reads one BU as one meter), so a meter landed as 100 m and every
    local light lit the card at 1e-4. A 1 m box 1 m up, and a light 1 m over
    and 2 m up, land so in Maya at ``scale_length`` 1 and 0.01."""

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
        cls._store = ptk.TempArtifacts("mtk_usd_pull_units", policy="scoped")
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
                    via="usd",
                    use_cache=False,
                    scene_settings=False,
                )
                box = cmds.exactWorldBoundingBox("|box")
                self.assertAlmostEqual(box[3] - box[0], 100.0, places=2)
                self.assertAlmostEqual((box[1] + box[4]) / 2.0, 100.0, places=2)
                key = cmds.xform("|key", query=True, worldSpace=True, translation=True)
                for got, want in zip(key, (100.0, 200.0, 0.0)):
                    self.assertAlmostEqual(got, want, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
