# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.env_utils.blender_bridge.

Maya-side regression coverage for the template-driven send to Blender. The Blender launch is
stubbed (it would open a GUI); the scene is saved for real, and what Blender's side reads of it
is read here the same way (``ptk.MaReading``). The export the file bridges share
(``MayaExportMixin``) is tested on a bridge of its own (``_FileHandoff``).

Run inside a live Maya session via ``run_tests.py`` (``run_tests.py blender_bridge``).
"""

import ast
import contextlib
import json
import itertools
import math
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import maya.cmds as cmds

from mayatk.env_utils.blender_bridge._blender_bridge import BlenderBridge, _TEMPLATE_DIR
from mayatk.env_utils.blender_bridge.blender_lightmap_bake import BlenderLightmapBake
from mayatk.env_utils.blender_bridge import parameters as params

# Shared engine internals moved upstream: the Maya FBX export lives on
# MayaExportMixin (handoff_export); the fresh-app launch lives on the pythontk
# ScriptLaunchDeliverer (app_handoff). Patch them where they're actually looked up.
from mayatk.env_utils import handoff_export
from mayatk.env_utils.ma_saving import MaSaving

from base_test import MayaTkTestCase
import pythontk as ptk


def _drop_carrier():
    """Delete the scene's records node."""
    from mayatk.node_utils.data_nodes import DataNodes

    for node in cmds.ls(DataNodes.EXPORT, long=True) or []:
        cmds.lockNode(node, lock=False, lockName=False)
        cmds.delete(node)

@contextlib.contextmanager
def _let_go_once_met(test, path):
    """Another program reads *path*, onto which Windows then refuses a rename, until a
    write waits for it."""
    with open(path, "rb") as reader, mock.patch("time.sleep", side_effect=lambda _: reader.close()):
        yield
        test.assertTrue(reader.closed, "the write met the reader")


class _FileHandoff(BlenderBridge):
    """A bridge on the export the file bridges share: FBX, or USD, as the Marmoset and
    Substance ones write them."""

    carriers = ("fbx", "usd")
    _produce = handoff_export.MayaExportMixin._produce
    _includes_animation = handoff_export.MayaExportMixin._includes_animation


class _SentCase(MayaTkTestCase):
    """What Blender's side reads of a scene: the document of the file a send saves."""

    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts("mtk_bridge_sent", policy="scoped")
        self.addCleanup(store.cleanup)
        self.tmp = store.dir_path()

    def reading(self, objects):
        path = os.path.join(self.tmp, "sent.ma")
        MaSaving.save(cmds.ls(objects, long=True), path)
        return ptk.MaReading(path)

    def lights(self, objects):
        return self.sent(objects, materials=False, records=False).get(ptk.HandoffManifest.LIGHTS, [])

    def told(self, objects, fact):
        """``{name: what the file says}`` of each node *fact* (a ``ptk.MaNodes`` method)
        says anything of, named as the file tells it apart (``MaReading.spell``)."""
        reading = self.reading(objects)
        said = {reading.spell(node.path): getattr(reading.nodes, fact)(uid) for uid, node in reading.nodes.nodes.items()}
        return {name: held for name, held in said.items() if held}

    def sent(self, objects, **asked):
        document = dict(self.reading(objects).manifest(**asked))
        # what each section holds is declared, and this is what a scene wrote
        self.assertEqual(ptk.TransferSections.problems(document), [])
        return document

class TestBlenderBridgeDiscovery(unittest.TestCase):
    """Executable discovery -- pure."""

    def test_blender_path_no_raise(self):
        self.assertTrue(
            BlenderBridge().blender_path is None
            or isinstance(BlenderBridge().blender_path, str)
        )

    def test_env_override(self):
        fd, path = tempfile.mkstemp(suffix=".exe", prefix="fake_blender_")
        os.close(fd)
        try:
            with mock.patch.dict(os.environ, {"BLENDER_EXE": path}):
                self.assertEqual(BlenderBridge().blender_path, path)
        finally:
            Path(path).unlink(missing_ok=True)


class TestTheImportRefusesWhatItDoesNotTake(unittest.TestCase):
    """``import_scene`` names every format it takes when it refuses a file."""

    def test_a_file_it_cannot_read_is_refused_naming_all_it_takes(self):
        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        fd, path = tempfile.mkstemp(suffix=".obj", prefix="not_a_scene_")
        os.close(fd)
        try:
            with self.assertRaises(ValueError) as caught:
                BlenderSceneImport().import_scene(path)
        finally:
            Path(path).unlink(missing_ok=True)
        for ext in (".blend", ".fbx", ".glb", ".gltf") + tuple(ptk.USD_EXTENSIONS):
            self.assertIn(ext, str(caught.exception))


class TestBlenderBridgeTemplates(unittest.TestCase):
    """Template discovery + rendering -- pure (no Maya geometry)."""

    def test_list_template_modes(self):
        pairs = BlenderBridge.list_template_modes()
        modes = dict(pairs)
        # `import` is the interactive send recipe (the three near-identical ones collapsed
        # into it); `bake_lightmaps` writes an artifact instead of launching Blender.
        self.assertEqual(set(modes), {"import", "bake_lightmaps"})
        self.assertEqual(modes["import"], "send_to")
        # Pinned deliberately: the discovery helpers filter declarations against an
        # `allowed` tuple and silently fall back to its first entry, so an allowed-list
        # that forgets round_trip relabels this as send_to -- the panel then routes it
        # through send(), which never populates __OUT_FILE__, and it launches and fails
        # minutes in. It is also the artist-facing label, so the word has to be the one
        # that describes the operation (the scene comes back lit) rather than the
        # mechanics it shares with save_as.
        self.assertEqual(modes["bake_lightmaps"], "round_trip")

    def test_template_modes_parsed(self):
        self.assertEqual(
            BlenderBridge.template_modes(_TEMPLATE_DIR / "import.py"), ("send_to",)
        )
        self.assertEqual(
            BlenderBridge.template_modes(_TEMPLATE_DIR / "bake_lightmaps.py"),
            ("round_trip",),
        )

    def test_the_panel_reads_its_folder_and_registry_off_the_engine(self):
        """tentacle's Blender Bridge lists ``TEMPLATE_DIR`` and builds its rows from
        ``params_registry()``; the engine's defaults read the same registry."""
        from mayatk.env_utils.blender_bridge import parameters as P

        self.assertEqual(BlenderBridge.TEMPLATE_DIR, _TEMPLATE_DIR)
        self.assertIs(BlenderBridge.params_registry(), P.Parameters)
        defaults = BlenderBridge().params_defaults()
        for key, value in P.Parameters.defaults().items():
            self.assertEqual(defaults[key], value, key)

    def test_mode_vocabulary_comes_from_pythontk(self):
        """The bridge names no mode string of its own.

        The strings are an on-disk contract (``BRIDGE_MODES`` in every template), so a
        locally spelled copy is a second dialect of a file format -- which is how the
        Marmoset/Substance bridges' ``roundtrip`` drifted from the canon's ``round_trip``
        and made a mode look shared when it was not.
        """
        self.assertEqual(
            set(BlenderBridge.template_modes_allowed),
            {ptk.SEND_TO, ptk.SAVE_AS, ptk.ROUND_TRIP},
        )

    def test_render_substitutes_path_and_params(self):
        merged = BlenderBridge().params_defaults()
        rendered = BlenderBridge().render_template("import", r"C:\t\x.ma", merged)
        self.assertIn('PAYLOAD = r"C:/t/x.ma"', rendered)  # forward-slashed
        self.assertEqual(re.findall(r"__[A-Z0-9_]+__", rendered), [])
        ast.parse(rendered)

    def test_what_a_person_turns_off_is_left_unread(self):
        """The send is the whole of what was picked; the script says what of it to read."""

        def options(**params_):
            text = BlenderBridge().render_template("import", "C:/t/x.ma", {**BlenderBridge().params_defaults(), **params_})
            held = next(n for n in ast.parse(text).body if isinstance(n, ast.Assign) and n.targets[0].id == "OPTIONS")
            return eval(compile(ast.Expression(held.value), "options", "eval"))

        self.assertEqual(
            options(),
            {
                "name": "untitled",
                "rig_mode": "rig",
                "reduce_keys": None,
                "include_animation": False,
                "materials": True,
                "lights": True,
                "scene_data": True,
                "triangulate": False,
                "scale": 1.0,
            },
        )
        off = options(INCLUDE_MATERIALS=False, INCLUDE_LIGHTS=False, APPLY_UNIT_SCALE=False, RIG_MODE="rig")
        self.assertEqual((off["materials"], off["lights"], off["scale"], off["rig_mode"]), (False, False, 100.0, "rig"))

    def test_defaults_registry_covers_the_widget_specs(self):
        """``DEFAULTS`` is the render-context SSoT; the widget specs are its panel subset.

        ``save_as`` can run where Qt cannot be imported (a headless DCC), so the engine
        answers ``params_defaults()`` from its own dict. Every widget must have a Qt-free
        default (the specs read the dict, so a missing key is a loud import error), and
        the values must agree, or the panel would show one default and a headless run
        use another.

        The two sets are now EQUAL. They were not: the bake's resolution / samples /
        denoise / device were API-only, substituted into the template with no row to
        set them from, on the argument that the Quality tier already named good values.
        That also hid Packing and the map affix, so every bridge bake was force-atlased
        and force-named ``_Lightmap`` -- and it left the recipe's panel disagreeing with
        the Lightmap Baker panel it drives. Equality is the invariant that keeps a knob
        from going quiet again: if the template substitutes it, the artist can see it.
        """
        from mayatk.env_utils.blender_bridge._blender_bridge import DEFAULTS

        # The bridge's own, and each tool's (the bake's are the bake's to state).
        stated = {**DEFAULTS, **ptk.ScriptTools.defaults(BlenderBridge.TOOLS)}
        spec_defaults = params.Parameters.defaults()
        # A panel asks for the rig's mode and whether its bake is thinned where the
        # send has rig logic, so neither has a row.
        self.assertEqual(set(spec_defaults), set(stated) - {"RIG_MODE", "REDUCE_KEYS"})
        for key, value in spec_defaults.items():
            self.assertEqual(stated[key], value, key)
        self.assertEqual(BlenderBridge(blender_path="C:/fake/blender.exe").params_defaults(), stated)

    def test_a_setting_lives_with_what_reads_it(self):
        """The bridge's files state the bridge's own settings, read by the scripts that
        name no tool; a tool's settings are stated by the tool and read by its script
        alone. So a tool is added, changed or removed without a line of the bridge's."""
        from mayatk.env_utils.blender_bridge._blender_bridge import DEFAULTS

        own, bake = set(DEFAULTS), set(BlenderLightmapBake.DEFAULTS)
        self.assertEqual(own & bake, set())
        self.assertEqual(set(BlenderLightmapBake.rows()), bake, "each of the bake's settings has its row")
        self.assertEqual(list(params.PARAMS)[-len(bake):], list(BlenderLightmapBake.rows()), "after the bridge's own")
        read_by = {}
        for name in sorted(os.listdir(_TEMPLATE_DIR)):
            if name.endswith(".py"):
                path = os.path.join(_TEMPLATE_DIR, name)
                tool = ptk.ScriptTemplate.declared(path).tool or ""
                read_by[tool] = read_by.get(tool, "") + open(path, encoding="utf-8").read()
        self.assertEqual(set(read_by), {"", BlenderLightmapBake.NAME})
        plain, baking = read_by[""], read_by[BlenderLightmapBake.NAME]
        for key in sorted(own):
            self.assertIn(f"__{key}__", plain, f"{key}: no script of the bridge's own reads it")
        for key in sorted(bake):
            self.assertIn(f"__{key}__", baking, f"{key}: the bake's script does not read it")
            self.assertNotIn(f"__{key}__", plain, f"{key}: read by a script that names no tool")
        package = os.path.dirname(_TEMPLATE_DIR)
        for name in ("_blender_bridge.py", "parameters.py"):
            lines = open(os.path.join(package, name), encoding="utf-8").read().splitlines()
            named = [line.strip() for line in lines if "lightmap" in line.lower()]
            rows = [line for line in named if line.startswith("TOOLS = {")]
            self.assertEqual(named, rows, f"{name} says a word of the bake outside its table of tools")
        self.assertEqual(BlenderBridge.save_extensions, (".blend",), "a tool's ending is its script's to declare")
        tokens = params.Parameters.render_context(BlenderBridge(blender_path="C:/fake/blender.exe").params_defaults())
        self.assertEqual(
            {key: tokens[key] for key in ("LIGHTMAP_PREFIX", "LIGHTMAP_SUFFIX")},
            BlenderLightmapBake.tokens(BlenderLightmapBake.DEFAULTS),
            "the tokens the bake works out reach its script through the bridge's rendering",
        )

    def test_the_bake_recipe_exposes_the_lightmap_bakers_own_dials(self):
        """The bridge drives blendertk's ``LightmapBaker``; it must show its settings.

        One row per dial and switch of that baker's panel -- Quality, Packing,
        Processor, Resolution + Denoise, Samples + Adaptive, Bounces, output folder
        + Beside Textures, name affix -- so an artist who has used the panel
        recognizes the recipe. Pinned by KEY rather than by widget count so adding an
        unrelated row cannot quietly satisfy it (``TestBridgeMirrorsTheBlenderBaker``
        derives the same set from the baker itself).

        The lighting rows beside them (HDRI / world / scene-light / emission strength)
        are deliberately NOT in this list: Maya's baker renders the scene's own Arnold
        lights in place, while this one has to transport them into another renderer's
        units, so those belong to the crossing rather than to the baker.
        """
        template = os.path.join(_TEMPLATE_DIR, "bake_lightmaps.py")
        referenced = params.Parameters.referenced_keys(
            open(template, encoding="utf-8").read()
        )
        for key in (
            "LIGHTMAP_QUALITY",
            "LIGHTMAP_PACKING",
            "LIGHTMAP_DEVICE",
            "LIGHTMAP_RESOLUTION",
            "LIGHTMAP_DENOISE",
            "LIGHTMAP_SAMPLES",
            "LIGHTMAP_ADAPTIVE",
            "LIGHTMAP_BOUNCES",
            "LIGHTMAP_DIR",
            "LIGHTMAP_BESIDE_TEXTURES",
            "LIGHTMAP_AFFIX",
        ):
            self.assertIn(key, params.PARAMS, f"{key} has no panel row")
            self.assertIn(key, referenced, f"{key} is not used by the bake template")

    def test_each_switch_sits_beside_the_dial_it_qualifies(self):
        """As it rides that field's option box on the Lightmap Baker panel."""
        keys = list(params.PARAMS)
        for switch, dial in (
            ("LIGHTMAP_DENOISE", "LIGHTMAP_RESOLUTION"),
            ("LIGHTMAP_ADAPTIVE", "LIGHTMAP_SAMPLES"),
            ("LIGHTMAP_BESIDE_TEXTURES", "LIGHTMAP_DIR"),
        ):
            self.assertTrue(params.PARAMS[switch].inline, switch)
            self.assertEqual(keys.index(switch), keys.index(dial) + 1, switch)

    def test_a_dial_left_to_the_tier_says_so(self):
        """Samples and Bounces keep the Quality tier's value at their lowest
        setting (Bounces -1: 0 is a real depth), shown as words, not a number."""
        for key, unset in (("LIGHTMAP_SAMPLES", 0), ("LIGHTMAP_BOUNCES", -1)):
            spec = params.PARAMS[key]
            self.assertEqual((spec.minimum, spec.default), (unset, unset), key)
            self.assertTrue(spec.placeholder, key)

    def test_the_affix_mode_survives_into_the_template(self):
        """The ``affix`` kind substitutes the SPELLING alone -- the mode must be resolved.

        Deliberate in uitk (most templates only want the string), and silent here: a
        spelling like ``_Lightmap`` reads as a SUFFIX under Auto, so an artist who
        pinned Prefix would get a suffix and no error. The bridge therefore derives
        ``LIGHTMAP_PREFIX`` / ``LIGHTMAP_SUFFIX`` in ``render_context`` -- which the
        template consumes instead of the composite -- through the same
        ``split_affix`` the Lightmap Baker panel's own field resolves with.
        """
        DEFAULTS = BlenderBridge(blender_path="C:/fake/blender.exe").params_defaults()

        cases = {
            ("_Lightmap", "suffix"): ("''", "'_Lightmap'"),
            ("LM_", "prefix"): ("'LM_'", "''"),
            # The case that has no other way to be expressed: the same spelling,
            # pinned to the other side. Text-only substitution cannot carry this.
            ("_Lightmap", "prefix"): ("'_Lightmap'", "''"),
        }
        for (text, mode), expected in cases.items():
            values = {**DEFAULTS, "LIGHTMAP_AFFIX": {"text": text, "mode": mode}}
            context = params.Parameters.render_context(values)
            self.assertEqual(
                (context["LIGHTMAP_PREFIX"], context["LIGHTMAP_SUFFIX"]),
                expected,
                f"{text!r} pinned {mode}",
            )

    def test_the_bake_works_its_tokens_out_without_qt(self):
        """The tokens are the tool's, and the tool runs where no Qt does (a headless
        bake): it resolves them by pythontk's rule alone, never through a panel's
        field. A bare spelling that does not say its side is a suffix."""
        from uitk.bridge import ParamRegistry

        with mock.patch.object(ParamRegistry, "affix_parts", side_effect=AssertionError("a panel's field")):
            self.assertEqual(
                BlenderLightmapBake.tokens({"LIGHTMAP_AFFIX": {"text": "LM_", "mode": "prefix"}}),
                {"LIGHTMAP_PREFIX": "'LM_'", "LIGHTMAP_SUFFIX": "''"},
            )
            self.assertEqual(
                BlenderLightmapBake.tokens({"LIGHTMAP_AFFIX": "Lightmap"}),
                {"LIGHTMAP_PREFIX": "''", "LIGHTMAP_SUFFIX": "'Lightmap'"},
            )
            self.assertEqual(BlenderLightmapBake.tokens({"SCOPE": "selection"}), {})

    def test_the_bake_template_renders_to_valid_python(self):
        """Every token substituted, and the result still parses.

        The template only becomes Python once rendered, so a stray token or a value
        that renders as a bare name (``GPU`` rather than ``'GPU'``) is a NameError
        minutes into a headless run, with no artifact and no useful log.
        """
        import ast

        DEFAULTS = BlenderBridge(blender_path="C:/fake/blender.exe").params_defaults()

        source = open(
            os.path.join(_TEMPLATE_DIR, "bake_lightmaps.py"), encoding="utf-8"
        ).read()
        context = params.Parameters.render_context(DEFAULTS)
        context.update(
            {
                "PAYLOAD_PATH": "C:/t/x.ma",
                "OUT_FILE": "C:/t/o.json",
                "OUT_PART": "C:/t/o.part.json",
                "TOOLKITS": ptk.ScriptTemplate.import_text({"blendertk": "C:/site-packages"}),
            }
        )
        rendered = ptk.StrUtils.replace_delimited(source, context)
        # A folder there offers the child everything it holds: Maya's own numpy with it.
        self.assertNotIn("sys.path", rendered)
        self.assertEqual(re.findall(r"__[A-Z0-9_]+__", rendered), [])
        ast.parse(rendered)
        # The new dials substitute as the values the baker takes.
        self.assertIn("LIGHTMAP_BOUNCES = -1", rendered)
        self.assertIn("LIGHTMAP_ADAPTIVE = True", rendered)
        self.assertIn("LIGHTMAP_BESIDE_TEXTURES = False", rendered)

    def test_import_exposes_scene_and_frame_options(self):
        # The unified template exposes both scene-behavior knobs so the panel shows them.
        used = params.Parameters.referenced_keys(
            (_TEMPLATE_DIR / "import.py").read_text()
        )
        self.assertIn("FRAME_VIEW", used)
        self.assertIn("CLEAR_SCENE", used)

    def test_a_send_starts_from_an_empty_scene(self):
        """A send opens a Blender of its own, whose startup file is no scene of the
        person's: landed beside its cube, the scene kept that file's 24 fps and range
        (keys on fractional frames), its camera and its world. Added: 2026-12-23"""
        from mayatk.env_utils.blender_bridge._blender_bridge import DEFAULTS

        self.assertIs(DEFAULTS["CLEAR_SCENE"], True)
        # The startup file's window with none of its contents, as Maya's own new scene:
        # removing the objects alone left its world, collection and materials.
        text = (_TEMPLATE_DIR / "import.py").read_text(encoding="utf-8")
        self.assertRegex(text, r"if CLEAR_SCENE:\n(?: +#.*\n)* +bpy\.ops\.wm\.read_homefile\(use_empty=True\)")
        # Which leaves the context with no window: framing goes by the window manager's.
        self.assertNotRegex(text, r"context[^\n]*[.\"]screen")

    def test_import_hides_maya_groups_in_step_with_the_engine(self):
        """A Maya group draws nothing; its Empty must not land as a full-size axes
        cross. ``import.py`` hands the payload to blendertk's ONE consumer
        (``MayaSceneImport.import_payload``), whose maker reads each node's type from the
        file and shrinks a group to Blender's hard minimum (``MaMaking._typed``) -- so the
        template keeps no hand copy of the tagger or its constant to drift from the engine."""
        text = "".join(
            (_TEMPLATE_DIR / name).read_text(encoding="utf-8") for name in ("import.py", "_landing.py")
        )
        self.assertIn(".import_payload(", text)
        self.assertNotIn("GROUP_EMPTY_DISPLAY_SIZE", text)
        self.assertNotIn("def tag_node_types", text)
        try:
            import inspect

            from blendertk.env_utils.ma_file.ma_making import MaMaking
        except Exception:  # blendertk is not on mayatk's test path by default
            return
        self.assertIn("self._typed,", inspect.getsource(MaMaking))
        self.assertIn("MAYA_GROUP_DISPLAY_SIZE", inspect.getsource(MaMaking._typed))


class TestBlenderBridgeSend(MayaTkTestCase):
    """Send flow -- Blender's launch stubbed; the scene is saved for real."""

    def setUp(self):
        super().setUp()
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")

    def _patches(self):
        return (
            mock.patch.object(handoff_export.FbxUtils, "export", return_value="x.fbx"),
            mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
            mock.patch.object(ptk.AppLauncher, "launch", return_value=object()),
        )

    def test_send_export_and_launch_args(self):
        cube = cmds.polyCube(name="bb_send")[0]
        export, load, launch = self._patches()
        with export as m_export, load, launch as m_launch:
            result = self.bridge.send(
                [cube],
                template="import",
                params={"TRIANGULATE": True, "INCLUDE_ANIMATION": False},
            )
        m_export.assert_not_called()  # Blender reads Maya's own file
        self.assertEqual([node.path for node in ptk.MaReading(result["payload"]).nodes.nodes.values()], ["|bb_send"])
        args = m_launch.call_args.kwargs.get("args") or m_launch.call_args.args[1]
        self.assertEqual(args[0], "--python")
        script = result["script"]
        self.assertEqual(args[1], script)
        self.assertTrue(m_launch.call_args.kwargs.get("detached"))
        text = Path(script).read_text(encoding="utf-8")
        self.assertIn('"triangulate": True', text)
        self.assertIn(Path(result["payload"]).name, text)
        stem = Path(cmds.file(query=True, sceneName=True) or "").stem or "untitled"
        self.assertIn(f'"name": {stem!r}', text)  # what a person sees there is called for the scene
        Path(script).unlink(missing_ok=True)

    def test_export_restores_the_users_own_selection(self):
        """The export selects what it exports -- it must put the ARTIST's selection back.

        Restoring the exported set instead silently changed the live selection whenever
        it wasn't the selection: an explicit ``send(objects=...)``, and every
        ``save_as``, which defaults to the whole scene.
        """
        kept = cmds.polyCube(name="bb_sel_kept")[0]
        other = cmds.polyCube(name="bb_sel_other")[0]
        cmds.select(kept, replace=True)

        export, load, launch = self._patches()
        with export, load, launch:
            self.bridge.send([other], template="import")

        self.assertEqual(
            [n.split("|")[-1] for n in cmds.ls(selection=True, long=True) or []],
            [kept],
        )

    def test_export_with_nothing_selected_leaves_nothing_selected(self):
        cube = cmds.polyCube(name="bb_sel_none")[0]
        cmds.select(clear=True)
        export, load, launch = self._patches()
        with export, load, launch:
            self.bridge.send([cube], template="import")
        self.assertEqual(cmds.ls(selection=True) or [], [])

    def test_send_bad_template_returns_none(self):
        cube = cmds.polyCube(name="bb_badtpl")[0]
        export, load, launch = self._patches()
        with export, load, launch:
            self.assertIsNone(self.bridge.send([cube], template="does_not_exist"))

    def test_a_send_without_materials_ships_the_objects_themselves(self):
        """The file holds the objects under their own names, with no material.

        Bug: the objects were copied, the copies stripped and exported under
        Maya's uniquified names, so no record of the scene (a fade, a shot's
        members, a light) joined the node it names; a keyed object's copy had
        no keys either. A group's children are stripped with it.
        Fixed: 2026-12-06"""
        tmp = ptk.TempArtifacts("mtk_handoff_unshaded", policy="scoped")
        self.addCleanup(tmp.cleanup)
        self.addCleanup(handoff_export.FbxUtils.reset_export)
        texture = os.path.join(tmp.dir_path(), "bb_wall.png")
        ptk.ImgUtils.create_image("RGB", (4, 4), (200, 10, 10)).save(texture)
        group = cmds.group(empty=True, name="bb_grp")
        for name in ("bb_kid0", "bb_kid1"):
            cmds.parent(cmds.polyCube(name=name)[0], group)
        cmds.setKeyframe("bb_kid0", attribute="translateX", t=1, v=0.0)
        cmds.setKeyframe("bb_kid0", attribute="translateX", t=10, v=5.0)
        shader = cmds.shadingNode("lambert", asShader=True, name="bb_lam")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="bb_lamSG")
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        image = cmds.shadingNode("file", asTexture=True, name="bb_file")
        cmds.setAttr(f"{image}.fileTextureName", texture, type="string")
        cmds.connectAttr(f"{image}.outColor", f"{shader}.color", force=True)
        cmds.sets(["bb_kid0", "bb_kid1"], edit=True, forceElement=sg)
        nodes = set(cmds.ls(long=True))

        path = os.path.join(tmp.dir_path(), "unshaded.fbx")
        _FileHandoff()._export_fbx(
            cmds.ls(group, long=True),
            path,
            {"INCLUDE_MATERIALS": False, "INCLUDE_ANIMATION": True},
        )

        fbx = ptk.FbxFile.load(path)
        self.assertEqual(sorted(fbx.object_names("Model")), ["bb_grp", "bb_kid0", "bb_kid1"])
        for kind in ("Material", "Texture", "Video"):
            self.assertEqual(fbx.object_names(kind), [], kind)
        self.assertTrue(fbx.object_names("AnimationCurve"), "the keyed child moves")
        left = set(cmds.ls(long=True)) - nodes - {"|data_export", "|data_export|data_exportShape"}
        self.assertEqual(left, set(), "nothing but the records' own node is new")
        for name in ("bb_kid0", "bb_kid1"):
            shape = cmds.listRelatives(name, shapes=True, fullPath=True)[0]
            self.assertEqual(cmds.listConnections(shape, type="shadingEngine"), [sg])


class TestTheBridgeSendsMayasOwnFile(MayaTkTestCase):
    """Blender reads a sent scene from the file Maya saves of it (2026-12-16)."""

    def test_it_offers_no_other_format(self):
        bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        self.assertEqual(bridge.carriers, ("ma",))
        self.assertNotIn("CARRIER", bridge.params_defaults())
        self.assertNotIn("CARRIER", params.PARAMS)

    def test_a_format_it_does_not_offer_is_refused(self):
        bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        cube = cmds.polyCube(name="bb_usd_obj")[0]
        with (
            mock.patch.object(handoff_export.UsdUtils, "export") as m_usd,
            mock.patch.object(handoff_export.FbxUtils, "export") as m_fbx,
            mock.patch.object(ptk.AppLauncher, "launch") as m_launch,
        ):
            for carrier in ("fbx", "usd"):
                with self.subTest(carrier=carrier):
                    self.assertIsNone(
                        bridge.send([cube], template="import", params={"CARRIER": carrier})
                    )
        for spy in (m_usd, m_fbx, m_launch):
            spy.assert_not_called()


class TestUsdHandoff(MayaTkTestCase):
    """A hand-off produced as a USD layer instead of an FBX (``UsdExportMixin``).

    Produced through ``UsdUtils.export``, and LOUD where USD cannot carry what FBX
    carries: an instanced selection is refused before anything is exported, because
    a flat USD would arrive as N independent meshes and only betray itself hours
    later -- the silent structural loss that reverted a USD default on 2026-08-02.
    """

    def setUp(self):
        super().setUp()
        self.bridge = _FileHandoff(blender_path="C:/fake/blender.exe")

    def _patches(self):
        return (
            mock.patch.object(handoff_export.UsdUtils, "export", return_value="x.usd"),
            mock.patch.object(handoff_export.FbxUtils, "export", return_value="x.fbx"),
            mock.patch.object(ptk.AppLauncher, "launch", return_value=object()),
        )

    def test_usd_carrier_exports_a_usd_layer_through_usd_utils(self):
        cube = cmds.polyCube(name="bb_usd_send")[0]
        usd, fbx, launch = self._patches()
        with usd as m_usd, fbx as m_fbx, launch:
            result = self.bridge.send(
                [cube], template="import", params={"CARRIER": "usd"}
            )
        self.assertIsNotNone(result)
        self.assertTrue(result["payload"].lower().endswith(".usd"))
        m_fbx.assert_not_called()
        m_usd.assert_called_once()
        kwargs = m_usd.call_args.kwargs
        self.assertEqual(kwargs["file_path"], result["payload"])
        self.assertTrue(kwargs["selection_only"])
        self.assertIn(cube, [n.split("|")[-1] for n in kwargs["objects"]])
        opts = kwargs["options"]
        # The set measured for another app to read, not a new guess.
        self.assertEqual(opts["shadingMode"], "useRegistry")
        self.assertEqual(opts["convertMaterialsTo"], ["UsdPreviewSurface"])
        self.assertEqual(opts["defaultMeshScheme"], "none")
        self.assertEqual(opts["exportRelativeTextures"], "absolute")
        self.assertIs(opts["exportInstances"], False)
        self.assertNotIn("frameRange", opts)  # static send samples no frames
        Path(result["script"]).unlink(missing_ok=True)

    def test_fbx_stays_the_default_route(self):
        cube = cmds.polyCube(name="bb_usd_default")[0]
        usd, fbx, launch = self._patches()
        with usd as m_usd, fbx as m_fbx, launch:
            result = self.bridge.send([cube], template="import")
        self.assertTrue(result["payload"].lower().endswith(".fbx"))
        m_usd.assert_not_called()
        m_fbx.assert_called_once()

    def test_materials_off_strips_natively_on_usd(self):
        """USD has a no-shading export mode, so the strip needs no duplicates."""
        cube = cmds.polyCube(name="bb_usd_strip")[0]
        before = set(cmds.ls(long=True))
        usd, fbx, launch = self._patches()
        with usd as m_usd, fbx, launch:
            self.bridge.send(
                [cube],
                template="import",
                params={"CARRIER": "usd", "INCLUDE_MATERIALS": False},
            )
        self.assertEqual(m_usd.call_args.kwargs["options"]["shadingMode"], "none")
        self.assertIn(
            cube, [n.split("|")[-1] for n in m_usd.call_args.kwargs["objects"]]
        )
        self.assertEqual(set(cmds.ls(long=True)) - before, set())  # no residue

    def test_lights_off_leaves_each_light_its_transform_on_usd(self):
        """REGRESSION (2026-12-05 review): Include Lights off still shipped every
        light in a USD payload (blendertk's maps it to ``export_lights``). Off,
        each light's shape is left out and its transform crosses as a plain
        Xform, its children kept: the FBX route's null. mayaUsd's own
        ``excludeExportTypes`` ``Lights`` drops the transform and everything
        under it (measured on 0.30), so the bridge filters the light types."""
        from pxr import Usd, UsdLux

        from mayatk.env_utils.usd import UsdUtils

        UsdUtils.load_plugin()
        lamp = cmds.listRelatives(cmds.pointLight(), parent=True, fullPath=True)[0]
        lamp = cmds.ls(cmds.rename(lamp, "bb_lamp"), long=True)[0]
        cmds.rename(cmds.listRelatives(lamp, shapes=True, fullPath=True)[0], "bb_lampShape")
        cmds.parent(cmds.polyCube(name="bb_bulb")[0], lamp)
        roots = [lamp]
        try:  # an Arnold light too, where Arnold loads
            cmds.loadPlugin("mtoa", quiet=True)
            import mtoa.utils as mutils

            disk = mutils.createLocator("aiAreaLight", asLight=True)[1]
            roots.append(cmds.ls(cmds.rename(disk, "bb_disk"), long=True)[0])
        except (RuntimeError, ImportError):
            pass
        store = ptk.TempArtifacts("mtk_bb_lights_off", policy="scoped")
        self.addCleanup(store.cleanup)
        for on in (True, False):
            path = store.path(extension=".usda")
            self.bridge._export_usd(roots, path, {"CARRIER": "usd", "INCLUDE_LIGHTS": on})
            stage = Usd.Stage.Open(path)
            lit = [str(p.GetPath()) for p in stage.Traverse() if p.HasAPI(UsdLux.LightAPI)]
            with self.subTest(include_lights=on):
                if on:
                    self.assertIn("/bb_lamp/bb_lampShape", lit)
                    continue
                self.assertEqual(lit, [])
                self.assertEqual(stage.GetPrimAtPath("/bb_lamp").GetTypeName(), "Xform")
                self.assertEqual(stage.GetPrimAtPath("/bb_lamp/bb_bulb").GetTypeName(), "Mesh")
                if len(roots) > 1:
                    disk = stage.GetPrimAtPath("/bb_disk")
                    self.assertEqual(disk.GetTypeName(), "Xform")
                    self.assertEqual(list(disk.GetChildren()), [])

    def test_animation_send_samples_the_scene_range(self):
        cube = cmds.polyCube(name="bb_usd_anim")[0]
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(cube, attribute="translateX", time=24, value=5)
        usd, fbx, launch = self._patches()
        with usd as m_usd, fbx, launch:
            self.bridge.send(
                [cube],
                template="import",
                params={"CARRIER": "usd", "INCLUDE_ANIMATION": True},
            )
        frame_range = m_usd.call_args.kwargs["options"]["frameRange"]
        self.assertEqual(tuple(frame_range), (1.0, 24.0))

    def test_an_instanced_selection_is_refused_on_usd_and_nothing_leaves(self):
        cube = cmds.polyCube(name="bb_usd_inst")[0]
        twin = cmds.instance(cube)[0]
        usd, fbx, launch = self._patches()
        with (
            usd as m_usd,
            fbx as m_fbx,
            launch as m_launch,
            self.assertLogs(self.bridge.logger, level="ERROR") as logs,
        ):
            result = self.bridge.send(
                [cube, twin], template="import", params={"CARRIER": "usd"}
            )
        self.assertIsNone(result)
        m_usd.assert_not_called()
        m_fbx.assert_not_called()
        m_launch.assert_not_called()
        self.assertTrue(
            any(
                "instanc" in line.lower() and "fbx" in line.lower()
                for line in logs.output
            ),
            logs.output,
        )

    def test_an_instance_whose_sibling_stays_behind_is_no_loss(self):
        """One copy leaves as one mesh -- nothing in the payload is duplicated."""
        cube = cmds.polyCube(name="bb_usd_half")[0]
        cmds.instance(cube)  # the twin is NOT sent
        usd, fbx, launch = self._patches()
        with usd as m_usd, fbx, launch:
            result = self.bridge.send(
                [cube], template="import", params={"CARRIER": "usd"}
            )
        self.assertIsNotNone(result)
        m_usd.assert_called_once()

    def test_the_same_instanced_selection_still_sends_via_fbx(self):
        cube = cmds.polyCube(name="bb_fbx_inst")[0]
        twin = cmds.instance(cube)[0]
        usd, fbx, launch = self._patches()
        with usd, fbx as m_fbx, launch:
            result = self.bridge.send([cube, twin], template="import")
        self.assertIsNotNone(result)
        m_fbx.assert_called_once()


class TestBlenderBridgeTextureManifest(_SentCase):
    """A sent scene states its materials: each one's shader, values and maps, read off
    the file, for Blender's side to build (a production selection once landed unshaded).
    """

    def setUp(self):
        super().setUp()
        # A real file on disk: the Blender-side applier drops entries whose
        # paths don't resolve, so the collector must record resolvable ones.
        self.tex = os.path.join(self.tmp, "cube_BaseColor.png")
        with open(self.tex, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")

    def _entry(self, objects, name="mfx_mat"):
        (entry,) = [e for e in self.sent(objects)["materials"] if e["name"] == name]
        return entry

    def _textured_cube(self):
        cube = cmds.polyCube(name="mfx_cube")[0]
        shader = cmds.shadingNode("standardSurface", asShader=True, name="mfx_mat")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="mfx_matSG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        file_node = cmds.shadingNode("file", asTexture=True, name="mfx_file")
        cmds.setAttr(f"{file_node}.fileTextureName", self.tex, type="string")
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.baseColor", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        return cube

    def test_manifest_records_the_material_texture(self):
        data = self.sent([self._textured_cube()])
        (entry,) = [e for e in data["materials"] if e["name"] == "mfx_mat"]
        # The entry the Blender side reads: the material's reading, bound to
        # the objects that wear it (``ptk.MaterialReading.entry``).
        self.assertEqual(data["version"], ptk.HandoffManifest.VERSION)
        self.assertEqual(ptk.MaterialReading.check(entry), [])
        self.assertEqual(entry["shader_type"], "standardSurface")
        self.assertNotIn("carrier_material", entry)
        self.assertIn("mfx_cube", entry["objects"])
        self.assertEqual([stated["channel"] for stated in entry["maps"]], ["baseColor"])
        self.assertEqual(
            os.path.normcase(os.path.normpath(entry["maps"][0]["file"])),
            os.path.normcase(os.path.normpath(self.tex)),
        )
        self.assertNotIn("files", entry, "a stated map's file is not listed twice")
        self.assertIn("mfx_mat", data["scene_materials"])

    def test_manifest_states_each_map_by_the_channel_it_drives(self):
        """A texture named after a product (``Agilent_PNA.png``) carries no
        map-type token, so the Blender side cannot classify it by filename --
        but Maya knew which shader input it came from. Dropping that on the
        floor is what left 6 of 9 production materials unshaded.
        """
        entry = self._entry([self._textured_cube()])
        self.assertNotIn("slots", entry)
        self.assertTrue(entry["maps"], "the manifest dropped the material's maps")
        # Each channel must be one the shared registry can resolve.
        for stated in entry["maps"]:
            self.assertIsNotNone(
                ptk.MapRegistry.resolve_type_from_channel(stated["channel"]),
                f"channel resolves to no map type: {stated['channel']}",
            )

    def test_an_image_no_map_states_rides_in_files(self):
        """Two images multiplied into one channel read as no map (``unread``
        says why); both still cross, for the Blender side to place by name."""
        cube = self._textured_cube()
        mix = cmds.shadingNode("multiplyDivide", asUtility=True)
        cmds.connectAttr("mfx_file.outColor", f"{mix}.input1")
        other = cmds.shadingNode("file", asTexture=True)
        cmds.setAttr(
            f"{other}.fileTextureName", os.path.join(self.tmp, "cube_AO.png"), type="string"
        )
        cmds.connectAttr(f"{other}.outColor", f"{mix}.input2")
        cmds.connectAttr(f"{mix}.output", "mfx_mat.baseColor", force=True)

        entry = self._entry([cube])
        self.assertEqual(entry["maps"], [])
        self.assertEqual(
            sorted(os.path.basename(path) for path in entry["files"]),
            ["cube_AO.png", "cube_BaseColor.png"],
        )
        self.assertTrue(any(line.startswith("baseColor") for line in entry["unread"]), entry)

    def test_a_map_states_how_it_is_read(self):
        """A packed map's green and an inverted map are stated as they are
        read, so the Blender side builds each from its path; a scalar read
        from the red is the plain map, stated whole. No file is listed twice."""
        cube = self._textured_cube()

        def texture(name):
            node = cmds.shadingNode("file", asTexture=True)
            cmds.setAttr(f"{node}.fileTextureName", os.path.join(self.tmp, name), type="string")
            return node

        cmds.connectAttr(f"{texture('thing_packed.png')}.outColorG", "mfx_mat.specularRoughness")
        cmds.connectAttr(f"{texture('thing_metal.png')}.outColorR", "mfx_mat.metalness")
        reverse = cmds.shadingNode("reverse", asUtility=True)
        cmds.connectAttr(f"{texture('thing_gloss.png')}.outColorR", f"{reverse}.inputX")
        cmds.connectAttr(f"{reverse}.outputX", "mfx_mat.coatRoughness")

        entry = self._entry([cube])
        self.assertEqual(
            {
                stated["channel"]: (
                    os.path.basename(stated["file"]),
                    {key: value for key, value in stated.items() if key not in ("channel", "file")},
                )
                for stated in entry["maps"]
            },
            {
                # the one node a person named crosses by its name; Maya's own (file1) do not
                "baseColor": ("cube_BaseColor.png", {"names": {"image": "mfx_file"}}),
                "metallic": ("thing_metal.png", {}),
                "roughness": ("thing_packed.png", {"output": "g"}),
                "coatRoughness": ("thing_gloss.png", {"scale": -1.0, "bias": 1.0}),
            },
        )
        self.assertNotIn("files", entry)

    def _shaded_cube(self, shader_type, name):
        """A cube wearing a new shader of *shader_type*: ``(cube, shader)``."""
        cube = cmds.polyCube(name=f"{name}_cube")[0]
        shader = cmds.shadingNode(shader_type, asShader=True, name=name)
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG")
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        return cube, shader

    def test_a_surface_shader_of_values_alone_is_an_entry_of_them(self):
        """A surface shader with no texture had no entry ("flat values ride
        the carrier"), and FBX's material model holds no metal, roughness or
        coat: they never crossed. Its entry states them. Fixed: 2026-12-03."""
        cube, shader = self._shaded_cube("standardSurface", "mfx_flat")
        cmds.setAttr(f"{shader}.baseColor", 0.2, 0.4, 0.6, type="double3")
        cmds.setAttr(f"{shader}.metalness", 0.35)
        cmds.setAttr(f"{shader}.specularRoughness", 0.45)
        cmds.setAttr(f"{shader}.coat", 0.55)
        entry = self._entry([cube], "mfx_flat")
        self.assertEqual(ptk.MaterialReading.check(entry), [])
        self.assertEqual((entry["maps"], entry["objects"]), ([], ["mfx_flat_cube"]))
        self.assertNotIn("files", entry)
        for name, number in (
            ("base_color", [0.2, 0.4, 0.6]),
            ("metallic", 0.35),
            ("roughness", 0.45),
            ("coat_weight", 0.55),
            ("base_weight", cmds.getAttr(f"{shader}.base")),
        ):
            for got, want in zip(ptk.make_iterable(entry["props"][name]), ptk.make_iterable(number)):
                self.assertAlmostEqual(got, want, places=6, msg=name)

    def test_manifest_spells_namespaced_names_as_blender_will_see_them(self):
        """A referenced asset's nodes are namespaced and keep the colon: a
        manifest that strips the namespace matches nothing (live: the namespaced
        mesh arrived untextured)."""
        cmds.namespace(add="bbns")
        cube = cmds.polyCube(name="bbns:wall")[0]
        shader = cmds.shadingNode(
            "standardSurface", asShader=True, name="bbns:wall_mat"
        )
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="bbns:wall_matSG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        tex = os.path.join(self.tmp, "wall_BaseColor.png")
        Path(tex).write_bytes(b"x")
        node = cmds.shadingNode("file", asTexture=True, name="bbns:wall_file")
        cmds.setAttr(f"{node}.fileTextureName", tex, type="string")
        cmds.connectAttr(f"{node}.outColor", f"{shader}.baseColor", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)
        marker = cmds.spaceLocator(name="bbns:snap")[0]

        data = self.sent([cube, marker])
        entry = data["materials"][0]
        self.assertEqual(entry["name"], "bbns:wall_mat")
        self.assertNotIn("carrier_material", entry)
        self.assertEqual(entry["objects"], ["bbns:wall"])
        self.assertEqual(self.told([cube, marker], "node_type").get("bbns:snap"), "locator")

    def test_template_replays_the_sidecar_through_the_shared_applier(self):
        """One consumer, not a second sequence of the appliers: both receivers hand the
        payload to ``MayaSceneImport.import_payload``, the call blendertk's own pull
        makes too."""
        landing = (_TEMPLATE_DIR / "_landing.py").read_text(encoding="utf-8")
        self.assertIn("MayaSceneImport", landing)
        self.assertIn(".import_payload(", landing)
        for name in ("import.py", "_save_scene.py"):
            text = (_TEMPLATE_DIR / name).read_text(encoding="utf-8").replace("__LANDING__", landing)
            self.assertIn("import_payload(PAYLOAD, **OPTIONS)", text, name)
            # The scratch file's name is no name for what a person sees in the outliner.
            self.assertIn('"name": __SCENE_NAME__,', text, name)
            for applier in (
                "_MaterialLanding(",
                "_LookLanding(",
                "build_lights(",  # ``MayaSceneImport.build_lights``, the lights applier
            ):
                self.assertNotIn(applier, text, f"{name} re-sequences {applier}")
        text = (_TEMPLATE_DIR / "import.py").read_text(encoding="utf-8")
        # Replayed regardless of the viewport-framing option.
        self.assertLess(
            text.index("new = import_payload("), text.index("if not FRAME_VIEW")
        )


class TestBlenderBridgeShotManifest(_SentCase):
    """A sent scene states its portable records, so Blender shows the same shots and
    emissive groups: the ``shots`` section (``ptk.ShotTransfer``) and the generic
    ``records`` one, scoped to what is sent and spelled the way the file spells names.
    """

    def setUp(self):
        super().setUp()
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        ShotStore._auto_export_disabled = False

    def tearDown(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.disable_auto_export()
        ShotStore._auto_export_disabled = False
        ShotStore.clear_active()
        super().tearDown()

    def _scene_with_a_shot(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        cmds.namespace(add="ref")
        cube = cmds.polyCube(name="ref:sent_cube")[0]
        for f in (1, 24):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=f)
        stayed = cmds.polyCube(name="stayed")[0]
        store = ShotStore.active()
        shot = store.define_shot("Intro", 1, 24, objects=[cube, stayed])
        curve = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        store.edit_ledger.record_key(curve, 24.0, shot.shot_id, "end")
        store.mark_dirty()
        return cube, shot

    def test_the_manifest_carries_the_shots_scoped_to_the_send(self):
        cube, shot = self._scene_with_a_shot()
        manifest = self.sent([cube])
        section = manifest["shots"]
        self.assertEqual(section["store"]["shots"][0]["objects"], ["ref:sent_cube"])
        self.assertEqual(
            section["ledger"]["keys"],
            {"ref:sent_cube": {"translateX": [[24.0, shot.shot_id, "end"]]}},
        )

    def test_the_artist_can_opt_out(self):
        cube, _shot = self._scene_with_a_shot()
        manifest = self.sent([cube], records=False)
        self.assertNotIn("shots", manifest)
        self.assertNotIn(ptk.HandoffManifest.RECORDS, manifest)

    def test_the_retired_parameter_name_is_gone(self):
        """``INCLUDE_SHOTS`` became ``INCLUDE_SCENE_DATA`` and warned until 0.19.0,
        where it goes: the old spelling no longer resolves (drift guard)."""
        self.assertIsNone(BlenderBridge.param_aliases)
        merged = BlenderBridge().merge_params({"INCLUDE_SHOTS": False})
        self.assertIsNot(merged.get("INCLUDE_SCENE_DATA"), False)

    def test_every_portable_record_rides_the_records_section(self):
        """An emissive group crosses as its copies' tags and emission keys
        (scoped to the copies a sent face wears)."""
        from mayatk.mat_utils._mat_utils import MatUtils
        from mayatk.mat_utils.emissive_groups import EmissiveGroups

        cube, _shot = self._scene_with_a_shot()
        glow = cmds.shadingNode("standardSurface", asShader=True, name="glowMat")
        cmds.setAttr(f"{glow}.emission", 1.0)
        MatUtils.assign_mat([cube, "stayed"], glow)
        EmissiveGroups.add_group("glow", [f"{cube}.f[1]", f"{cube}.f[3]"])
        EmissiveGroups.add_group("rim", ["stayed.f[0]"])  # its own copy, not sent
        EmissiveGroups.key_weight("glow", 0.5, frame=4)
        records = self.sent([cube])["records"]
        payload = records[ptk.SceneRecords.EMISSIVE_REGISTRY.key]
        self.assertEqual(
            payload,
            {"copies": {"glowMat_glow": {"group": "glow", "base": "glowMat", "strength": 1.0, "keys": [[4.0, 0.5]]}}},
        )
        # A record bound to Maya's constructs never rides a hand-off.
        self.assertEqual(list(records), [ptk.SceneRecords.EMISSIVE_REGISTRY.key])

class TestAnUndrawnObjectIsStated(_SentCase):
    """What Maya's screen does not show arrives hidden (2026-12-07).

    Blender's side read a transform's own ``visibility``. A drawing override and a shape
    hidden by itself are none of it, so what they hide arrived in Blender shown. The file
    states each, and the reading tells it of each node by itself (``MaNodes.undrawn``); a
    display layer lands as itself, and hides what it holds there (``MaNodes.layers``).
    """

    def _stated(self, objects):
        return {name: 0 for name in self.told(objects, "undrawn")}

    def test_by_a_layer_an_override_or_its_shape(self):
        names = ("und_shown", "und_layer", "und_override", "und_shape", "und_keyed", "und_off")
        for name in names:
            cmds.polyCube(name=name)
        under = cmds.parent(cmds.polyCube(name="und_under")[0], "und_layer")[0]  # with what it hangs from
        child = cmds.parent(cmds.polyCube(name="und_child")[0], "und_shape")[0]  # drawn, whatever its parent's shape
        layer = cmds.createDisplayLayer(name="und_hidden", empty=True)
        cmds.editDisplayLayerMembers(layer, "und_layer", "und_keyed", noRecurse=True)
        cmds.setAttr(f"{layer}.visibility", False)
        cmds.setAttr("und_override.overrideEnabled", True)
        cmds.setAttr("und_override.overrideVisibility", False)
        cmds.setAttr(f"{cmds.listRelatives('und_shape', shapes=True)[0]}.visibility", False)
        cmds.setKeyframe("und_keyed", attribute="visibility", time=1, value=1)  # its keys cross
        cmds.setAttr("und_off.visibility", False)  # the payload's own
        before = {n: cmds.getAttr(f"{n}.visibility") for n in names + (under, child)}

        self.assertEqual(
            self._stated(list(names)),
            {"und_override": 0, "und_shape": 0},
        )
        self.assertEqual({n: cmds.getAttr(f"{n}.visibility") for n in before}, before, "the scene is only read")

    def test_two_of_one_name_are_told_apart(self):
        """Each is named by its path, so the one Maya hides is the one hidden."""
        groups = []
        for group in ("und_a", "und_b"):
            cube = cmds.polyCube()[0]
            groups.append(cmds.group(cube, name=group))
            cmds.rename(f"{group}|{cube}", "und_twin")
        cmds.setAttr("und_b|und_twin.overrideEnabled", True)
        cmds.setAttr("und_b|und_twin.overrideVisibility", False)
        self.assertEqual(self._stated(groups), {"und_b|und_twin": 0})


class TestAReceiverOlderThanTheSender(MayaTkTestCase):
    """The receiving app may hold an older toolkit, already loaded (2026-12-07).

    One that cannot read a ``.ma`` is named, with what to update.
    """

    def test_is_named(self):
        class Engine:
            """blendertk's importer."""

        def modules(reads):
            leaf = types.ModuleType("blendertk.env_utils.maya_bridge._scene_import")
            leaf.MayaSceneImport = Engine
            toolkit = types.ModuleType("pythontk")
            if reads:
                toolkit.MaReading = ptk.MaReading
            held = {"pythontk": toolkit, leaf.__name__: leaf}
            for name in ("blendertk", "blendertk.env_utils", "blendertk.env_utils.maya_bridge"):
                held[name] = types.ModuleType(name)
            return mock.patch.dict(sys.modules, held)

        tree = ast.parse((_TEMPLATE_DIR / "_landing.py").read_text(encoding="utf-8"))
        found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "scene_import"]
        namespace = {}
        exec(compile(ast.Module(body=found, type_ignores=[]), "_landing.py", "exec"), namespace)

        def landed(reads):
            with modules(reads):
                namespace["pythontk"] = sys.modules["pythontk"]  # what the script found loaded
                return namespace["scene_import"]()

        self.assertIs(landed(True), Engine)
        with self.assertRaisesRegex(ImportError, "older .* update"):
            landed(False)


class TestTheBlendSaveRenamesLast(unittest.TestCase):
    """``templates/_save_scene.py`` (the ``save_as`` send, run in Blender) saved
    straight to ``__OUT_FILE__``: a Blender that died part way through its save
    left a non-empty ``.blend``, which the runner took for finished (the exit code
    is advisory). Its ``main`` runs here over a stubbed ``bpy``.
    Added: 2026-12-09"""

    def test_a_blend_save_that_dies_before_its_rename_leaves_no_blend(self):
        tree = ast.parse((_TEMPLATE_DIR / "_save_scene.py").read_text(encoding="utf-8"))
        found = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"]
        folder = tempfile.mkdtemp(prefix="mtk_blend_save_")
        self.addCleanup(shutil.rmtree, folder, True)
        out, part = os.path.join(folder, "sent.blend"), os.path.join(folder, "sent.part.blend")

        def save_as_mainfile(filepath, **_kwargs):
            with open(filepath, "wb") as fh:
                fh.write(b"BLENDER")

        ops = types.SimpleNamespace(
            wm=types.SimpleNamespace(read_factory_settings=lambda **_: None, save_as_mainfile=save_as_mainfile),
            file=types.SimpleNamespace(make_paths_absolute=lambda: None),
        )
        namespace = {
            "os": os,
            "bpy": types.SimpleNamespace(ops=ops),
            "pythontk": ptk,
            "import_payload": lambda path, **_settings: [],
            "PAYLOAD": "",
            "OPTIONS": {},
            "OUT_FILE": out,
            "OUT_PART": part,
        }
        exec(compile(ast.Module(body=found, type_ignores=[]), "_save_scene.py", "exec"), namespace)
        replace = os.replace

        def _died(src, dst, *args, **kwargs):
            """Blender dies at the save's last step; every other rename runs."""
            if os.path.normcase(os.path.abspath(src)) == os.path.normcase(part):
                raise SystemExit(3)
            return replace(src, dst, *args, **kwargs)

        with mock.patch("os.replace", _died), self.assertRaises(SystemExit):
            namespace["main"]()
        self.assertFalse(os.path.exists(out), "a .blend the save never finished")
        self.assertTrue(os.path.isfile(part), "the save wrote beside it")
        namespace["main"]()
        self.assertTrue(os.path.isfile(out))
        self.assertFalse(os.path.exists(part), "renamed, not copied")
        if os.name == "nt":  # a reader blocks no rename elsewhere
            with _let_go_once_met(self, out):
                namespace["main"]()
            self.assertFalse(os.path.exists(part), "in place once the reader let go")


class TestASendOfALeftoverCarrier(MayaTkTestCase):
    """A send of a scene that holds a carrier an import left beside its own.

    The send once settled the scene's records first, which deleted that carrier,
    and it still had it in its list: a production scene's whole-scene send failed
    on "No object matches name". A send changes no node of the scene now, and its
    file holds none of the leftover. Fixed: 2026-12-15"""

    def test_a_leftover_carrier_among_the_sent_objects_costs_nothing(self):
        from mayatk.node_utils.data_nodes import DataNodes

        tmp = ptk.TempArtifacts("mtk_bridge_settled", policy="scoped")
        self.addCleanup(tmp.cleanup)
        path = tmp.path(extension=".fbx")
        cube = cmds.polyCube(name="settled_cube")[0]
        DataNodes.write(
            ptk.Scope.DELIVERABLE,
            ptk.SceneRecords.LIGHTMAPS.key,
            '{"version": 2, "objects": []}',
        )
        left = cmds.createNode("transform", name="data_export1")
        cmds.createNode("locator", name="data_export1Shape", parent=left)
        cmds.addAttr(left, longName="lightmap_metadata", dataType="string")
        cmds.setAttr(f"{left}.lightmap_metadata", '{"version": 1}', type="string")

        _FileHandoff()._export_payload(
            cmds.ls([cube, left], long=True), path, {"INCLUDE_MATERIALS": False}
        )

        self.assertTrue(cmds.objExists(left), "the next authoring publish folds it in")
        names = {node.name for node in ptk.FbxNodes.load(path).nodes.values()}
        self.assertIn("settled_cube", names)
        self.assertNotIn("data_export1", names)


class TestARigsBendCrosses(_SentCase):
    """A file hand-off carries a rig's pose and motion whatever moves its joints,
    and the skinning method the receiver deforms with.

    A stretchy Tube Rig moves its bind joints through a connected
    offsetParentMatrix, which the FBX write samples once (the hose shipped
    straight), and skins dual-quaternion, which Blender's own importer does not
    read (a linear skin of the same pose sits 0.9 off on this hose).
    """

    def setUp(self):
        super().setUp()
        self.fbx = os.path.join(self.tmp, "sent.fbx")

    @staticmethod
    def _tops():
        """Every root but the cameras."""
        return [
            top
            for top in cmds.ls(assemblies=True, long=True)
            if not cmds.listRelatives(top, shapes=True, type="camera")
        ]

    @staticmethod
    def _hose(keyed=True):
        """A Curve to Tube hose on a Tube Rig's spline mode, stretch on, its mid
        control keyed at rest on 1 and moved on 10; not *keyed*, moved alone."""
        import mayatk as mtk

        curve = cmds.curve(ep=[(0, 0, 0), (20, 10, 0), (40, 0, 10), (60, -10, 0)], d=3)
        tube = mtk.CurveToTube.create(
            curve, output_type="polygon", radius=1.5, path_divisions=6, caps=False
        )[0]
        mode = mtk.TubeRig.MODES[0]
        mtk.TubeRig.for_build(tube).build(
            mode.strategy,
            enable_stretch=True,
            enable_squash=True,
            enable_volume=True,
            enable_auto_bend=mode.enable_auto_bend,
            enable_twist=mode.enable_twist,
        )
        cmds.delete(curve)
        control = cmds.ls("*_mid_CTRL", type="transform")[0]
        if not keyed:
            cmds.move(0, 12, 6, control, relative=True)
            return tube
        cmds.setKeyframe(control, attribute="translate", t=1)
        cmds.currentTime(10)
        cmds.move(0, 12, 6, control, relative=True)
        cmds.setKeyframe(control, attribute="translate", t=10)
        cmds.playbackOptions(min=1, max=10, animationStartTime=1, animationEndTime=10)
        return tube

    @staticmethod
    def _points(mesh, frame):
        import maya.api.OpenMaya as om

        cmds.currentTime(frame)
        shape = om.MFnMesh(om.MSelectionList().add(mesh).getDagPath(0))
        return [tuple(p)[:3] for p in shape.getPoints(om.MSpace.kWorld)]

    @staticmethod
    def _apart(a, b):
        """The farthest any point of *a* is from its nearest in *b*, and back."""
        far = 0.0
        for one, other in ((a, b), (b, a)):
            for p in one:
                far = max(far, min(math.dist(p, q) for q in other))
        return far

    def test_a_tube_rigs_bend_ships_on_its_joints(self):
        """Bug: a stretchy Tube Rig's joints move by a connected
        offsetParentMatrix, which the FBX write freezes: read back, the hose
        stood 5.67 off its bent pose for a 6.65 move.
        Fixed: 2026-12-13"""
        tube = self._hose()
        bent = self._points(tube, 10)
        sent = self._tops()
        _FileHandoff()._export_fbx(
            sent,
            self.fbx,
            {"INCLUDE_ANIMATION": True, "INCLUDE_MATERIALS": False},
        )
        self.assertLess(
            self._apart(self._points(tube, 10), bent), 1e-4, "the scene is put back"
        )
        cmds.file(new=True, force=True)
        handoff_export.FbxUtils.reset_import()
        cmds.file(self.fbx, i=True, type="FBX", ignoreVersion=True)
        skin = cmds.ls(type="skinCluster")[0]
        cmds.setAttr(skin + ".skinningMethod", 1)  # the manifest's (test below)
        cmds.setAttr(skin + ".dqsSupportNonRigid", 1)
        mesh = cmds.listRelatives(
            cmds.skinCluster(skin, query=True, geometry=True)[0], parent=True
        )[0]
        self.assertLess(self._apart(self._points(mesh, 10), bent), 0.01)

    def test_a_static_send_ships_the_pose_it_is_in(self):
        """Bug: a static hand-off (Send's default) wrote a stretchy Tube Rig's
        matrix-driven joints as they stood, their stretch compounding down the
        chain: read back, the hose stood 75 off its bent pose for a 6.65 move
        (the animated write bakes them first).
        Fixed: 2026-12-13"""
        tube = self._hose(keyed=False)
        bent = self._points(tube, 1)
        sent = self._tops()
        _FileHandoff()._export_fbx(
            sent,
            self.fbx,
            {"INCLUDE_ANIMATION": False, "INCLUDE_MATERIALS": False},
        )
        self.assertLess(
            self._apart(self._points(tube, 1), bent), 1e-4, "the scene is put back"
        )
        cmds.file(new=True, force=True)
        handoff_export.FbxUtils.reset_import()
        cmds.file(self.fbx, i=True, type="FBX", ignoreVersion=True)
        skin = max(
            cmds.ls(type="skinCluster"),
            key=lambda node: len(cmds.skinCluster(node, query=True, influence=True)),
        )  # the hose's: the rig's curve has a skin of its own
        cmds.setAttr(skin + ".skinningMethod", 1)
        cmds.setAttr(skin + ".dqsSupportNonRigid", 1)
        mesh = cmds.listRelatives(
            cmds.skinCluster(skin, query=True, geometry=True)[0], parent=True
        )[0]
        self.assertLess(self._apart(self._points(mesh, 1), bent), 0.01)

    def test_the_fbx_says_how_a_mesh_is_skinned(self):
        """Bug: Blender deformed a dual-quaternion skin linearly. The sent FBX
        states the method of each skin, where ``btk.FbxUtils.import_fbx`` reads it
        (``ptk.FbxFile.skinning_methods``), so the manifest repeats none.
        Fixed: 2026-12-13; read off the file since 2026-12-15"""
        tube = self._hose(keyed=False)
        sent = self._tops()
        _FileHandoff()._export_fbx(
            sent,
            self.fbx,
            {"INCLUDE_ANIMATION": False, "INCLUDE_MATERIALS": False},
        )
        self.assertEqual(
            ptk.FbxFile.load(self.fbx).skinning_methods().get(tube), "dualQuaternion"
        )

    def test_the_manifest_names_the_rigs_apparatus(self):
        """Bug: a send wrote no ``machinery`` section, so a rigged hose arrived
        in Blender with every control, constraint and group of its rig, and its
        proxy and driver chains as bones of the hose's armature.
        Fixed: 2026-12-13"""
        tube = self._hose(keyed=False)
        section = self.reading(self._tops()).apparatus("bake")[1]
        named = {path.rsplit("|", 1)[-1]: kind for path, kind in section.items()}
        skin = cmds.ls(cmds.listHistory(tube), type="skinCluster")[0]
        influences = cmds.skinCluster(skin, query=True, influence=True)
        self.assertIn("control", named.values())
        self.assertIn("joint", named.values())  # the proxy and driver chains
        self.assertFalse(set(influences) & set(named), "a joint the skin deforms with")
        self.assertNotIn(tube, named)

    def test_a_rig_send_carries_the_rig_for_blender_to_build(self):
        """Bug: a send carried a rig's pose and motion but never the rig, so
        the hose arrived in Blender with no control that moves it.
        Fixed: 2026-12-14"""
        self._hose(keyed=False)
        sent = self._tops()
        reading = self.reading(sent)
        self.assertEqual(reading.apparatus("bake")[0], {}, "a bake builds none")
        rig = reading.apparatus()[0]
        graph = ptk.RigGraph.from_dict(rig["graph"])
        self.assertEqual(graph.coverage()["unaccounted"], 0)
        self.assertIn("spline_ik", {record.op for record in graph.records})
        self.assertNotIn("plan", rig, "Blender plans it against its own builder")
        path_of = {node.id: node.path for node in graph.nodes}
        chain = next(r for r in graph.records if r.op == "spline_ik").target_ids()
        ((frame, _places),) = rig["verify_samples"][chain[0]].items()
        self.assertEqual(float(frame), float(cmds.currentTime(query=True)))
        for node_id in chain:
            want = cmds.xform(path_of[node_id], query=True, worldSpace=True, translation=True)
            got = rig["verify_samples"][node_id][frame]
            self.assertLess(math.dist(want, got), 1e-5, node_id)

    def test_a_rig_mode_it_does_not_know_is_refused(self):
        cube = cmds.ls(cmds.polyCube()[0], long=True)
        with self.assertRaises(ValueError):
            BlenderBridge()._produce(cube, ptk.HandoffRequest(
                template="import", mode="send_to", params={"RIG_MODE": "rigs"}, extras={}
            ))

    def test_the_panels_question_is_asked_of_the_scope(self):
        """A probe that fails asks."""
        from mayatk.env_utils.rig_census import RigCensus

        bridge = BlenderBridge()
        self.assertFalse(bridge.has_rig_logic([cmds.polyCube()[0]]))
        self._hose(keyed=False)
        self.assertTrue(bridge.has_rig_logic(self._tops()))
        with mock.patch.object(RigCensus, "has_rig_logic", side_effect=RuntimeError):
            self.assertTrue(bridge.has_rig_logic(self._tops()))


class TestTheSendsBakeLeavesNoTrace(MayaTkTestCase):
    """The bake a hand-off runs for its write (``MayaExportMixin._bake_driven``)
    is the write's scaffolding: only what the FBX write cannot sample (a
    connected offsetParentMatrix) is baked, the scene is left as the send found
    it whether the write succeeds or not, and the bake adds no undo step.
    """

    def setUp(self):
        super().setUp()
        tmp = ptk.TempArtifacts("mtk_bridge_send_bake", policy="scoped")
        self.addCleanup(tmp.cleanup)
        self.fbx = tmp.path(extension=".fbx")
        cmds.playbackOptions(min=1, max=10, animationStartTime=1, animationEndTime=10)
        driver = cmds.spaceLocator(name="bake_driver")[0]
        cmds.setKeyframe(driver, attribute="tx", t=1, v=0.0)
        cmds.setKeyframe(driver, attribute="tx", t=10, v=10.0)
        self.follower = cmds.spaceLocator(name="bake_follower")[0]
        cmds.parentConstraint(driver, self.follower)
        self.driven = cmds.spaceLocator(name="bake_driven")[0]
        cmds.connectAttr(
            f"{self.follower}.worldMatrix[0]", f"{self.driven}.offsetParentMatrix"
        )
        cmds.currentTime(5)
        self.sent = [driver, self.follower, self.driven]

    def _send(self, animated=True):
        _FileHandoff()._export_fbx(
            self.sent, self.fbx, {"INCLUDE_ANIMATION": animated, "INCLUDE_MATERIALS": False}
        )

    def _assert_put_back(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        self.assertEqual(
            cmds.listConnections(f"{self.driven}.offsetParentMatrix", plugs=True),
            [f"{self.follower}.worldMatrix"],
        )
        self.assertIsNone(cmds.listConnections(f"{self.driven}.translateX"))
        root = cmds.animLayer(query=True, root=True)
        self.assertEqual([l for l in cmds.ls(type="animLayer") if l != root], [])
        self.assertEqual(SmartBake.list_sessions(), [])

    @staticmethod
    def _bakers():
        """A patch of ``SmartBake.__init__`` and the objects each bake it saw
        was handed."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        init = SmartBake.__init__
        made = []

        def spy(this, *args, **kwargs):
            made.append([str(o).split("|")[-1] for o in kwargs.get("objects") or []])
            init(this, *args, **kwargs)

        return mock.patch.object(SmartBake, "__init__", spy), made

    def _undos_to_take(self, edit):
        """Undo until *edit* is gone, the bake still undone at every step;
        return how many undos that took."""
        for count in range(1, 50):
            cmds.undo()
            self._assert_put_back()
            if not cmds.objExists(edit):
                return count
        self.fail(f"{edit} outlived 49 undos")

    def test_the_sends_bake_takes_no_undo_step(self):
        """Bug: the send's bake and its restore were each an undo step, so an
        undo after a send put the bake back (the offsetParentMatrix cut, the
        baked curves on), and the restore left ``data_internal`` behind.
        Fixed: 2026-12-13"""
        from mayatk.node_utils.data_nodes import DataNodes

        for animated in (True, False):
            with self.subTest(animated=animated):
                steps, carriers = {}, {}
                for bakes in (False, True):
                    cmds.flushUndo()
                    cmds.undoInfo(state=True)
                    edit = cmds.polyCube(name="bake_last_edit")[0]
                    if bakes:
                        self._send(animated)
                    else:  # the same send, its bake left out
                        with mock.patch.object(
                            handoff_export.MayaExportMixin, "_bake_driven", return_value=None
                        ):
                            self._send(animated)
                    self._assert_put_back()
                    carriers[bakes] = DataNodes.get_internal_node(create=False)
                    steps[bakes] = self._undos_to_take(edit)
                self.assertEqual(steps[True], steps[False], "the bake's undo steps")
                self.assertEqual(carriers, {False: None, True: None}, "a carrier is left")

    def test_a_write_that_fails_still_puts_the_scene_back(self):
        with mock.patch.object(
            handoff_export.FbxUtils, "export", side_effect=RuntimeError("write failed")
        ):
            with self.assertRaises(RuntimeError):
                self._send(animated=True)
        self._assert_put_back()

    def test_a_send_no_matrix_drives_makes_no_bake(self):
        """Bug: an animated send analyzed and baked every driven node, which the
        FBX write samples itself: 3.7 s a push for 100 constrained props over
        300 frames.
        Fixed: 2026-12-13"""
        cmds.disconnectAttr(
            f"{self.follower}.worldMatrix[0]", f"{self.driven}.offsetParentMatrix"
        )
        # No offset either: a static write folds one in itself (``offset_fold``).
        identity = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
        cmds.setAttr(f"{self.driven}.offsetParentMatrix", identity, type="matrix")
        patch, made = self._bakers()
        for animated in (True, False):
            with self.subTest(animated=animated), patch:
                self._send(animated)
                self.assertEqual(made, [])

    def test_only_what_a_matrix_drives_is_baked(self):
        """Bug: as above; the constrained node beside the matrix-driven one was
        baked too.
        Fixed: 2026-12-13"""
        patch, made = self._bakers()
        for animated in (True, False):
            with self.subTest(animated=animated), patch:
                del made[:]
                self._send(animated)
                self.assertEqual(made, [["bake_driven"]])
                self._assert_put_back()


class TestAFileHandoffMovesAStretchyChainOut(MayaTkTestCase):
    """A chain whose joints stretch leaves in a file as a delivery to an engine has it:
    each joint under the rig's own group, with no parent whose scale it must set aside."""

    def setUp(self):
        super().setUp()
        tmp = ptk.TempArtifacts("mtk_bridge_send_chain", policy="scoped")
        self.addCleanup(tmp.cleanup)
        self.fbx = tmp.path(extension=".fbx")
        cmds.playbackOptions(min=1, max=5, animationStartTime=1, animationEndTime=5)
        parent = self.group = cmds.group(empty=True, name="hose_GRP")
        self.joints = []
        for index in range(3):
            cmds.select(parent)
            joint = cmds.joint(name=f"hose_jnt_{index + 1}")
            cmds.setAttr(f"{joint}.translate", 0, 0, 0)
            world = cmds.createNode("composeMatrix")
            cmds.setAttr(f"{world}.inputTranslateX", 4.0 * index)
            cmds.setAttr(f"{world}.inputRotateZ", 20.0 * index)
            for time, value in ((1, 1.0), (5, 1.5 + 0.1 * index)):
                cmds.setKeyframe(world, attribute="inputScaleX", time=time, value=value)
            fold = cmds.createNode("multMatrix")
            cmds.connectAttr(f"{world}.outputMatrix", f"{fold}.matrixIn[0]")
            cmds.connectAttr(f"{parent}.worldInverseMatrix[0]", f"{fold}.matrixIn[1]")
            cmds.connectAttr(f"{fold}.matrixSum", f"{joint}.offsetParentMatrix")
            self.joints.append(joint)
            parent = joint
        cmds.select(clear=True)

    def test_each_joint_lands_under_the_rigs_group(self):
        _FileHandoff()._export_fbx(
            [self.group], self.fbx, {"INCLUDE_ANIMATION": True, "INCLUDE_MATERIALS": False}
        )
        nodes = ptk.FbxNodes.load(self.fbx).nodes
        self.assertEqual(
            {node.name: nodes[node.parent].name for node in nodes.values() if node.name in self.joints},
            dict.fromkeys(self.joints, self.group),
        )


class TestStaticHandoffShipsNoAnimation(MayaTkTestCase):
    """A hand-off sent with ``INCLUDE_ANIMATION`` off carries no animation:
    no take, no curve -- what blendertk's twin writes (``bake_anim`` off).

    Measured (Maya 2025 / FBX 2020.3.6): a write with the plug-in's Animation
    include group off holds no AnimationStack, AnimationLayer,
    AnimationCurveNode or AnimationCurve at all.
    """

    _ANIMATION_OBJECTS = (
        "AnimationStack",
        "AnimationLayer",
        "AnimationCurveNode",
        "AnimationCurve",
    )

    def setUp(self):
        super().setUp()
        from mayatk.env_utils.fbx_utils import FbxUtils

        tmp = ptk.TempArtifacts("mtk_handoff_static", policy="scoped")
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.dir_path()
        self.addCleanup(FbxUtils.reset_export)
        self.addCleanup(_drop_carrier)
        cmds.currentUnit(time="film")
        cmds.playbackOptions(min=1, max=24, ast=1, aet=24)
        self.cube = cmds.ls(cmds.polyCube(name="static_probe")[0], long=True)[0]
        cmds.setKeyframe(self.cube, attribute="translateX", t=1, v=0.0)
        cmds.setKeyframe(self.cube, attribute="translateX", t=24, v=5.0)

    def _send(self, bridge, animated):
        """Write the keyed cube through *bridge*; the file and the context's
        ``animated``."""
        path = os.path.join(
            self.dir, f"{bridge.__name__}_{'anim' if animated else 'static'}.fbx"
        )
        seen = {}
        original = bridge._handoff_context

        def spy(this, transforms, animated=None):
            seen["animated"] = animated
            return original(this, transforms, animated=animated)

        with mock.patch.object(bridge, "_handoff_context", spy):
            bridge()._export_fbx(
                [self.cube],
                path,
                {"INCLUDE_ANIMATION": animated, "EMBED_TEXTURES": False},
            )
        fbx = ptk.FbxFile.load(path, raw_payloads=False, span_arrays=("KeyTime",))
        return fbx, seen["animated"]

    def test_a_static_send_of_a_keyed_node_ships_no_animation(self):
        """Bug: the hand-off reset the plug-in to its factory export state,
        whose Animation include group is on, and a static plan only turned
        the bake off -- ``Take 001`` shipped the scene's curves unbaked.
        Fixed: 2026-11-05"""
        from mayatk.env_utils.fbx_utils import FbxUtils
        from mayatk.env_utils.webxr_preview import WebXrPreview

        for bridge in (_FileHandoff, WebXrPreview):
            with self.subTest(bridge=bridge.__name__):
                fbx, animated = self._send(bridge, animated=False)

                self.assertEqual(fbx.take_names(), [])
                self.assertEqual(fbx.take_curves(), {})
                for kind in self._ANIMATION_OBJECTS:
                    self.assertEqual(fbx.object_names(kind), [], kind)
                self.assertIs(animated, False)
                # The plug-in is left as the reset left it: a static hand-off
                # does not turn animation off for the user's next export.
                self.assertTrue(FbxUtils.animation_export_enabled())

    def test_an_animated_send_still_ships_the_curves(self):
        fbx, animated = self._send(_FileHandoff, animated=True)

        self.assertEqual(len(fbx.take_names()), 1, fbx.take_names())
        (curves,) = fbx.take_curves().values()
        self.assertIn(("static_probe", "Lcl Translation", "d|X"), curves)
        self.assertIs(animated, True)


class TestBridgeRebuildDeclaredOpacity(MayaTkTestCase):
    """A manifest-declared opacity must reach the shader that has a slot for it.

    A stated opacity map names a file the filename taxonomy cannot place (a
    product-named cutout), built through ``MatManifest.wire`` AFTER the
    network is built. StingrayPBS takes its slots from the ShaderFX graph
    loaded at creation, so the declaration has to reach that decision --
    ``MapFactory.prepare_maps`` drops the file itself before then, which is
    why the graph is named outright rather than implied by the texture set.
    """

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="bb_rebuild_")

    def _img(self, name):
        from PIL import Image

        path = os.path.join(self.tmp, name)
        Image.new("RGB", (8, 8), (128, 128, 128)).save(path)
        return path

    def test_declared_opacity_survives_prepare_maps_dropping_its_file(self):

        from mayatk.env_utils.blender_bridge._material_landing import _MaterialLanding
        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        files = [
            self._img("bb_Base_Color.png"),
            self._img("bb_Roughness.png"),
            self._img("bb_ProductShot.png"),  # classifies to nothing
        ]
        mystery = files[-1]
        self.assertIsNone(
            ptk.MapFactory.resolve_map_type(mystery),
            "premise: the manifest is the only thing that knows this is a cutout",
        )
        self.assertNotIn(
            mystery,
            ptk.MapFactory.prepare_maps(files, group_by_set=False),
            "premise: prepare_maps drops it, so the set cannot vouch for it",
        )

        sg = _MaterialLanding(BlenderSceneImport.logger)._rebuild_material(
            files,
            "bb_declared",
            [{"channel": "opacity", "file": mystery}],
            shader_type="stingray",
        )
        shader = cmds.listConnections(f"{sg}.surfaceShader", source=True)[0]

        self.assertTrue(
            cmds.attributeQuery("opacity", node=shader, exists=True),
            "the transparent graph was not loaded -- the rescued cutout has "
            "no slot to land in and the material arrives fully opaque",
        )
        # ...and the declaration is what CHOSE that graph, which is the half
        # this test exists for. Driving the slot is a separate, tracked
        # problem: ``Standard_Transparent.sfx`` has no sampler for a separate
        # opacity map -- ``opacity`` is a scalar uniform, and
        # ``use_opacity_map`` selects the COLOR MAP'S alpha instead. So
        # ``connect_channel`` now refuses the wire rather than making the
        # dead connection it used to report as a success. Landing the map
        # means packing it into the color alpha first; until then the
        # channel is honestly missing, NOT silently wrong.
        # See .claude/BACKLOG.md 2026-08-25 | mayatk | S2 | "manifest replay
        # cannot restore a SEPARATE opacity texture onto a transparent
        # StingrayPBS" -- flip this back when that lands.
        self.assertFalse(
            cmds.listConnections(f"{shader}.opacity", source=True),
            "a separate opacity file is wired again -- that plug is a scalar "
            "uniform, so the connection renders as one flat value",
        )


class TestBlenderBridgeSaveAs(MayaTkTestCase):
    """``save_as``: the same send pipeline delivered to a HEADLESS Blender.

    The Blender run itself is stubbed (it would take ~10s and needs an install); what's
    pinned here is that Maya's half is reused rather than reimplemented -- one FBX
    export, one manifest, the ``_save_scene`` template, and the whole scene by default.
    """

    def setUp(self):
        super().setUp()
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        self.tmp = tempfile.mkdtemp(prefix="bb_saveas_")
        self.out = os.path.join(self.tmp, "asset.blend")
        self.runs = []

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _run_patch(self):
        """Stub the blocking runner; record the call and create the promised artifact."""

        def fake_run(app_exe, script_text, *, artifact, launch_args, timeout, env=None):
            self.runs.append(
                {
                    "app": app_exe,
                    "script": script_text,
                    "artifact": artifact,
                    "args": list(launch_args("S.py")),
                    "timeout": timeout,
                }
            )
            Path(artifact).write_text("blend", encoding="utf-8")

            return ptk.ScriptRunResult(
                artifact=artifact,
                returncode=0,
                output="",
                duration=0.1,
                script_path="S.py",
            )

        return mock.patch.object(ptk.ScriptRunDeliverer, "run", staticmethod(fake_run))

    def _export_patches(self):
        return (
            mock.patch.object(handoff_export.FbxUtils, "export", return_value="x.fbx"),
            mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
        )

    def test_save_as_runs_blender_headless_on_the_save_template(self):
        cube = cmds.polyCube(name="bb_saveas")[0]
        export, load = self._export_patches()
        with export, load, self._run_patch():
            result = self.bridge.save_as(self.out, [cube])

        self.assertIsNotNone(result)
        self.assertEqual(result["output"], self.out)
        self.assertEqual(result["mode"], "save_as")
        self.assertEqual(len(self.runs), 1)
        run = self.runs[0]
        # Headless argv -- never an interactive session (and never a reused one).
        self.assertEqual(
            run["args"], ["--background", "--factory-startup", "--python", "S.py"]
        )
        # The rendered script is the save recipe, pointed at both paths. Blender writes
        # a staging sibling; the caller's path is the promotion target, so a failed run
        # can never destroy an existing .blend.
        import re

        staged = ptk.ScriptRunDeliverer._staging_path(self.out)
        self.assertIn("save_as_mainfile", run["script"])
        self.assertIn(f'OUT_FILE = r"{staged.replace(os.sep, "/")}"', run["script"])
        self.assertEqual(run["artifact"], staged)
        self.assertTrue(os.path.isfile(self.out))  # promoted
        self.assertFalse(os.path.exists(staged))
        self.assertFalse(re.findall(r"__[A-Z][A-Z0-9_]*__", run["script"]))

    def test_bake_lightmaps_targets_the_bake_template_and_keeps_json(self):
        """``bake_lightmaps`` writes its return manifest through the bake recipe.

        Three wiring points that each fail silently: the wrong template renders a
        ``save_as_mainfile`` script (a .blend named .json), an ending the script
        declares and ``resolve_save_path`` is not told gets ``.blend`` appended, and a
        kwarg that never reaches the render context leaves the bake on its default.
        """
        cube = cmds.polyCube(name="bb_bake")[0]
        out = os.path.join(self.tmp, "room.lightmaps.json")
        export, load = self._export_patches()
        with export, load, self._run_patch():
            result = BlenderLightmapBake(self.bridge).bake(
                out, [cube], environment_hdr="C:/hdri/room.hdr", samples=64
            )

        self.assertIsNotNone(result)
        self.assertEqual(result["output"], out)  # the ending its script declares stood
        self.assertEqual(len(self.runs), 1)
        script = self.runs[0]["script"]
        # The bake recipe (blendertk's platform-agnostic baker), not _save_scene --
        # and no web/GLB machinery: deliverable encodes belong to the exporters.
        self.assertIn("LightmapBaker", script)
        self.assertNotIn("save_as_mainfile", script)
        self.assertNotIn("LightmapWebExport", script)
        # The quality preset resolves in Blender, where the preset store lives.
        self.assertIn("LIGHTMAP_QUALITY = 'mobile'", script)
        # Named kwargs reach the template as Python literals (overriding the preset).
        self.assertIn("LIGHTMAP_SAMPLES = 64", script)
        self.assertIn("ENVIRONMENT_HDR = 'C:/hdri/room.hdr'", script)
        # The fused/unlit level was removed, so the template takes no mode token.
        self.assertNotIn("LIGHTMAP_MODE", script)
        self.assertFalse(re.findall(r"__[A-Z][A-Z0-9_]*__", script))

    def test_bake_lightmaps_outlives_the_default_run_timeout(self):
        """A bake must not inherit the 600s spec default.

        Measured: 7 objects at 512 samples / 1024px took ~13 minutes, and samples scale
        without limit. A timeout kill writes NO artifact, so inheriting the default
        presents as a silent bake failure roughly ten minutes in -- the most expensive
        kind of bug to diagnose, because the bake itself was working.
        """
        cube = cmds.polyCube(name="bb_bake_timeout")[0]
        export, load = self._export_patches()
        with export, load, self._run_patch():
            BlenderLightmapBake(self.bridge).bake(
                os.path.join(self.tmp, "t.lightmaps.json"), [cube]
            )

        used = self.runs[0]["timeout"]
        self.assertIsNotNone(used)
        self.assertGreater(used, 600, "bake inherited the too-short spec default")
        # Sourced from the template, not hardcoded at the call site, so the panel route
        # (which calls round_trip directly) gets the same budget.
        self.assertEqual(
            used, BlenderBridge.template_timeout(_TEMPLATE_DIR / "bake_lightmaps.py")
        )

    def test_template_declares_its_artifact_format(self):
        """The artifact contract comes from the template, not its name.

        The compound suffix is load-bearing: the panel's reassembly step triggers on an
        artifact NAMED this way, so a drift between the header and the document's own
        ending (``ptk.LightmapReturn.SUFFIX``) would leave the bake succeeding while the
        round trip silently degraded to a one-way export. The bridge accepts it because
        the script declares it, never because the bridge lists it: a path of that ending
        stands, and any other gets it appended.
        """
        declared = BlenderBridge.template_output_ext(
            _TEMPLATE_DIR / "bake_lightmaps.py"
        )
        self.assertEqual(declared, ptk.LightmapReturn.SUFFIX)
        named = os.path.abspath("room" + declared)
        self.assertEqual(BlenderBridge.resolve_save_path(named, declared), named)
        self.assertEqual(BlenderBridge.resolve_save_path(os.path.abspath("room"), declared), named)
        # The bake's artifact is pipeline plumbing: the panel derives its path
        # instead of prompting. An unannotated template keeps the save dialog.
        self.assertEqual(
            BlenderBridge.template_output_mode(_TEMPLATE_DIR / "bake_lightmaps.py"),
            "auto",
        )
        self.assertEqual(
            BlenderBridge.template_output_mode(_TEMPLATE_DIR / "import.py"), "prompt"
        )
        # An unannotated template falls back to the bridge's own default.
        self.assertEqual(
            BlenderBridge.template_output_ext(_TEMPLATE_DIR / "import.py"),
            BlenderBridge.save_extensions[0],
        )
        self.assertIsNone(BlenderBridge.template_timeout(_TEMPLATE_DIR / "import.py"))

    def test_derived_artifact_lands_in_tracked_temp_not_the_project(self):
        """An ``auto`` artifact is plumbing, so it must not be written into the project.

        The return manifest is read once, on the way back into the scene, and never
        opened again. Deriving it beside the maps put a machine-readable JSON into
        ``sourceimages`` on every bake with nothing to ever collect it; ``TempArtifacts``
        owns an age-swept namespace instead. The scene stem stays in the name so a log
        line still identifies the run, and the template's declared compound suffix must
        survive intact -- the panel triggers reassembly on it.
        """
        out = BlenderBridge.default_output_path("bake_lightmaps")
        self.assertTrue(out.endswith(ptk.LightmapReturn.SUFFIX), out)
        # The store's own folder under the ecosystem temp root.
        self.assertEqual(
            os.path.normcase(os.path.dirname(out)),
            os.path.normcase(os.path.join(ptk.TempArtifacts.root(), "blender_bridge")),
            out,
        )
        project = BlenderLightmapBake._default_lightmap_dir()
        if project:  # a workspace is always set in Maya, but do not assume it here
            self.assertNotEqual(
                os.path.normcase(os.path.dirname(out)), os.path.normcase(project)
            )
        # The maps themselves are the opposite case -- a real project artifact, resolved
        # through the workspace's own texture rule.
        self.assertTrue(
            not project or project.lower().endswith("sourceimages"), project
        )

    def _textured_cube(self, name, tex_path):
        """A cube wearing a lambert whose color comes from a file node at *tex_path*."""
        os.makedirs(os.path.dirname(tex_path), exist_ok=True)
        with open(tex_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")  # header only; nothing decodes it
        mat = cmds.shadingNode("lambert", asShader=True, name=f"{name}_mat")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}_matSG"
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        node = cmds.shadingNode("file", asTexture=True, name=f"{name}_file")
        cmds.setAttr(f"{node}.fileTextureName", tex_path, type="string")
        cmds.connectAttr(f"{node}.outColor", f"{mat}.color", force=True)
        cube = cmds.polyCube(name=name)[0]
        cmds.sets(cube, edit=True, forceElement=sg)
        return cmds.ls(cube, long=True)[0]

    def test_lightmaps_default_beside_the_textures_they_join(self):
        """The map is one more map of the set, so it lands in that set's own folder.

        A production texture set lives in its OWN subfolder (``sourceimages/ROOM_ENV/``),
        so defaulting to the ``sourceimages`` ROOT drops the lightmap a level above the
        maps it belongs to -- where it reads as belonging to no set, and where an artist
        looking beside the albedo will not find it.
        """
        tex_dir = os.path.join(self.tmp, "sourceimages", "SET_A")
        cube = self._textured_cube(
            "lm_dir_a", os.path.join(tex_dir, "SET_A_Base_color.png")
        )
        self.assertEqual(
            os.path.normcase(BlenderLightmapBake._default_lightmap_dir([cube])),
            os.path.normcase(tex_dir),
        )

    def test_the_texture_folder_holding_the_most_maps_wins(self):
        """A selection spanning sets has no single right answer; the majority is picked."""
        one = os.path.join(self.tmp, "sourceimages", "SET_ONE")
        many = os.path.join(self.tmp, "sourceimages", "SET_MANY")
        cubes = [
            self._textured_cube(
                "lm_dir_one", os.path.join(one, "SET_ONE_Base_color.png")
            ),
            self._textured_cube(
                "lm_dir_m1", os.path.join(many, "SET_MANY_Base_color.png")
            ),
            self._textured_cube("lm_dir_m2", os.path.join(many, "SET_MANY_Normal.png")),
        ]
        self.assertEqual(
            os.path.normcase(BlenderLightmapBake._default_lightmap_dir(cubes)),
            os.path.normcase(many),
        )

    def test_a_panel_bake_lands_its_maps_outside_tracked_temp(self):
        """The PANEL path must default LIGHTMAP_DIR too, or the maps are age-swept.

        ``bake_lightmaps`` (the API) defaults the directory, but the panel calls
        ``round_trip`` straight through with its widget params -- where the key is
        the spec default ``""``. The template then falls back to the artifact's own
        folder, which is ``TempArtifacts("blender_bridge")``: the finished lightmaps
        are committed into the scene from a directory whose whole contract is that
        it gets swept by age. ``_default_lightmap_dir``'s own docstring says
        "Never temp"; this is the path that ignored it.
        """
        cube = cmds.polyCube(name="bb_panel_bake")[0]
        out = BlenderBridge.default_output_path("bake_lightmaps")
        export, load = self._export_patches()
        with export, load, self._run_patch():
            self.bridge.round_trip(
                [cube],
                out=out,
                template="bake_lightmaps",
                params=dict(params.Parameters.defaults()),
            )

        script = self.runs[0]["script"]
        rendered = re.search(r"^LIGHTMAP_DIR = (.+)$", script, re.M)
        self.assertIsNotNone(rendered, script[:400])
        folder = rendered.group(1).strip().strip("'\"r")
        self.assertTrue(folder, "LIGHTMAP_DIR was left empty on the panel path")
        # The session folder standing in for it: the maps reach it when the
        # scene is saved, from a store this session owns -- never age-swept
        # while it runs (LightmapRecords._stage).
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        self.assertEqual(
            os.path.normcase(LightmapRecords._home(folder.replace("/", os.sep))),
            os.path.normcase(BlenderLightmapBake._default_lightmap_dir([cube])),
        )

    def test_untextured_objects_fall_back_to_sourceimages(self):
        """No texture set to join -> the project's own texture folder, never temp."""
        cube = cmds.ls(cmds.polyCube(name="lm_dir_bare")[0], long=True)[0]
        fallback = BlenderLightmapBake._default_lightmap_dir([cube])
        self.assertEqual(fallback, BlenderLightmapBake._default_lightmap_dir())
        self.assertTrue(
            not fallback or fallback.lower().endswith("sourceimages"), fallback
        )

    def test_bare_path_gets_the_blend_extension(self):
        cube = cmds.polyCube(name="bb_saveas_ext")[0]
        export, load = self._export_patches()
        with export, load, self._run_patch():
            result = self.bridge.save_as(os.path.join(self.tmp, "asset"), [cube])
        self.assertTrue(result["output"].endswith(".blend"))

    def test_defaults_to_the_whole_scene(self):
        """ "Save the scene as ..." is about the scene -- selection state is irrelevant."""
        cube = cmds.polyCube(name="bb_saveas_scene")[0]
        cmds.select(clear=True)
        with self._run_patch(), mock.patch("mayatk.MaSaving.save", return_value=[]) as m_save:
            self.bridge.save_as(self.out)
        self.assertIn(cube, [n.split("|")[-1] for n in m_save.call_args.args[0]])

    def test_startup_cameras_are_not_part_of_the_scene(self):
        """They are viewport furniture; FBX drops them anyway, so carrying them would
        only make the exported set lie about what is being saved."""
        cmds.polyCube(name="bb_saveas_cams")
        roots = self.bridge._scene_objects()
        leaves = {n.split("|")[-1] for n in roots}
        self.assertFalse(leaves & {"persp", "top", "front", "side"}, roots)

    def test_save_template_is_hidden_from_the_panel(self):
        """It is not a user-pickable send recipe -- it belongs to save_as."""
        self.assertNotIn(
            "_save_scene", [p.stem for p in BlenderBridge.list_templates()]
        )
        self.assertTrue((_TEMPLATE_DIR / "_save_scene.py").is_file())

    def test_save_template_declares_only_save_as(self):
        """Read through the strict parser the blocking deliverer uses."""
        from pythontk import ScriptTemplate

        self.assertEqual(
            ScriptTemplate.declared_modes(_TEMPLATE_DIR / "_save_scene.py"),
            ("save_as",),
        )

    def test_bake_template_is_rejected_for_save_as(self):
        """The bake declares ``round_trip`` alone, and the strict parser holds it to that.

        Not pedantry: ``save_as`` would run the identical bake and then hand the caller a
        manifest with nothing to read it -- the return leg (the tool's ``land``) is what makes the
        maps land in the scene. Failing in preflight beats succeeding at a no-op minutes
        later, which is indistinguishable from a bake that produced nothing.
        """
        cube = cmds.polyCube(name="bb_bake_saveas")[0]
        export, load = self._export_patches()
        with export as m_export, load, self._run_patch():
            result = self.bridge.save_as(
                os.path.join(self.tmp, "x.lightmaps.json"),
                [cube],
                template="bake_lightmaps",
            )
        self.assertIsNone(result)
        self.assertEqual(self.runs, [])
        m_export.assert_not_called()  # aborted before the export

    def test_interactive_template_is_rejected_for_save_as(self):
        """``import.py`` never writes a .blend -- catch it in preflight, not 10s later."""
        cube = cmds.polyCube(name="bb_saveas_badtpl")[0]
        export, load = self._export_patches()
        with export as m_export, load, self._run_patch():
            result = self.bridge.save_as(self.out, [cube], template="import")
        self.assertIsNone(result)
        self.assertEqual(self.runs, [])
        m_export.assert_not_called()  # aborted before the export

    def test_it_saves_the_scene_a_send_sends(self):
        """One saver for both, so a fix is never a send's alone: the materials travel."""
        cube = cmds.polyCube(name="bb_saveas_mat")[0]
        shader = cmds.shadingNode("lambert", asShader=True, name="bb_saveas_paint")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets(cube, forceElement=group)
        payload = os.path.join(self.tmp, "payload.ma")
        with self._run_patch(), mock.patch.object(self.bridge, "_make_payload_path", return_value=payload):
            self.bridge.save_as(self.out, [cube])
        reading = ptk.MaReading(payload)
        self.assertEqual([node.path for node in reading.nodes.nodes.values()], ["|bb_saveas_mat"])
        self.assertIn('connectAttr "bb_saveas_paint.oc"', Path(payload).read_text(encoding="utf-8"))


class TestBridgeScopeParam(unittest.TestCase):
    """Every Maya hand-off bridge exposes the shared Scope combo."""

    _BRIDGES = (
        "mayatk.env_utils.blender_bridge.parameters",
        "mayatk.env_utils.unity_bridge.parameters",
        "mayatk.mat_utils.marmoset_bridge.parameters",
        "mayatk.mat_utils.substance_bridge.parameters",
        "mayatk.uv_utils.rizom_bridge.parameters",
    )

    def test_every_bridge_registers_scope(self):
        import importlib

        for name in self._BRIDGES:
            mod = importlib.import_module(name)
            with self.subTest(bridge=name):
                self.assertIn("SCOPE", mod.PARAMS)
                spec = mod.PARAMS["SCOPE"]
                self.assertEqual(spec.default, "selected")
                self.assertEqual(
                    [v for _label, v in spec.choices],
                    ["selected", "all", "visible"],
                )

    # Bridges whose target reads USD -> (engine class, the send templates whose
    # panel must show the Format combo). A bridge declaring only ("fbx",) must
    # NOT register the param: a choice the engine would refuse is not a choice.
    _CARRIER_SURFACES = (
        (
            "mayatk.mat_utils.marmoset_bridge",
            "_marmoset_bridge",
            "MarmosetBridge",
            ("bake", "import", "lookdev"),
        ),
        (
            "mayatk.mat_utils.substance_bridge",
            "_substance_bridge",
            "SubstanceBridge",
            # The templates that send a mesh; the rest run on an open project.
            ("new_project", "update_mesh"),
        ),
    )

    def test_every_usd_capable_bridge_exposes_the_format_combo(self):
        """The panel renders a param only where the active template echoes its
        token, so the engine's ``carriers`` and the templates' ``__CARRIER__``
        echoes must agree -- on every send template, not just one."""
        import importlib

        for pkg, module, cls_name, templates in self._CARRIER_SURFACES:
            params = importlib.import_module(pkg + ".parameters")
            engine = importlib.import_module(f"{pkg}.{module}")
            with self.subTest(bridge=pkg):
                self.assertEqual(getattr(engine, cls_name).carriers, ("fbx", "usd"))
                spec = params.PARAMS["CARRIER"]
                self.assertEqual(spec.default, "fbx")
                self.assertEqual([v for _l, v in spec.choices], ["fbx", "usd"])
                template_dir = engine._TEMPLATE_DIR
                for stem in templates:
                    text = (template_dir / f"{stem}.py").read_text(encoding="utf-8")
                    self.assertIn(
                        "CARRIER",
                        params.Parameters.referenced_keys(text),
                        f"{stem}.py does not surface the Format combo",
                    )

    def test_fbx_only_bridges_offer_no_format_choice(self):
        import importlib

        for pkg in (
            "mayatk.env_utils.blender_bridge",
            "mayatk.env_utils.unity_bridge",
            "mayatk.uv_utils.rizom_bridge",
        ):
            params = importlib.import_module(pkg + ".parameters")
            with self.subTest(bridge=pkg):
                self.assertNotIn("CARRIER", params.PARAMS)

    def test_scope_specs_are_distinct_objects(self):
        """A shared mutable spec would let one bridge's tweak leak into all."""
        import importlib

        specs = [importlib.import_module(n).PARAMS["SCOPE"] for n in self._BRIDGES]
        self.assertEqual(len({id(s) for s in specs}), len(specs))


class TestBridgeLightmapRoundTrip(unittest.TestCase):
    """The return leg: a Blender bake wired back into the Maya scene.

    Blender owns the lightmap job end to end and hands back the finished UV layout, so
    everything here is about receiving that faithfully -- above all, never wiring one
    object's lightmap onto another, which reads as a bad bake rather than a bug.
    """

    def test_missing_manifest_is_reported_and_commits_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            gone = os.path.join(tmp, "nope.lightmaps.json")
            self.assertEqual(BlenderLightmapBake().reassemble(gone, []), {})

    def test_unreadable_manifest_does_not_raise(self):
        """The bake already cost minutes; a bad manifest must not throw its result away."""
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.lightmaps.json")
            Path(bad).write_text("{not json")
            self.assertEqual(BlenderLightmapBake().reassemble(bad, []), {})

    def test_lightmap_dir_is_a_registered_parameter(self):
        """It must reach the panel, or the EXRs silently land beside the manifest."""
        self.assertIn("LIGHTMAP_DIR", params.PARAMS)
        template = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        self.assertIn("__LIGHTMAP_DIR__", template)

    def test_template_leaves_registered_string_tokens_bare(self):
        """Registered params arrive pre-rendered as literals; quoting yields "'x'"."""
        template = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        self.assertIn("LIGHTMAP_DIR = __LIGHTMAP_DIR__", template)
        self.assertNotIn('LIGHTMAP_DIR = r"__LIGHTMAP_DIR__"', template)

    def test_bake_lightmaps_indexes_the_same_set_it_exported(self):
        """The bake resolves its export set ONCE, rather than defaulting twice.

        Left unresolved, the bake would export the scene and then reassemble against an
        empty list: every object "unmatched", nothing wired back, and no error -- the
        artifact still lands and the run still reports success.
        """
        bridge = BlenderBridge()
        with (
            mock.patch.object(
                BlenderBridge, "round_trip", return_value=None
            ) as round_trip,
            mock.patch.object(
                BlenderBridge, "export_set", return_value=["|grp|pCube1"]
            ) as export_set,
        ):
            BlenderLightmapBake(bridge).bake()
        export_set.assert_called_once_with(None)  # the whole scene, as the send resolves it
        self.assertEqual(round_trip.call_args.args[0], ["|grp|pCube1"])
        # No out= given: the derived path follows the manifest naming convention
        # (which is also what triggers the reassembly step) -- and it comes from the
        # template's declaration, with no template named in the deriver.
        derived = str(round_trip.call_args.kwargs["out"])
        self.assertTrue(derived.endswith(ptk.LightmapReturn.SUFFIX), derived)

    def test_the_bake_is_the_tool_its_script_names(self):
        """The bridge is the vehicle: the bake's script asks for its tool by name, the
        bridge finds it in its table, and the bridge class itself holds no word of it."""
        bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        tool = bridge.tool(BlenderLightmapBake.TEMPLATE)
        self.assertIsInstance(tool, BlenderLightmapBake)
        self.assertIsInstance(tool, ptk.ScriptTool)
        self.assertIs(tool.bridge, bridge)
        self.assertEqual(set(BlenderBridge.TOOLS), {BlenderLightmapBake.NAME})
        for plain in ("import", "_save_scene"):
            self.assertIsInstance(bridge.tool(plain), ptk.PureScriptTool, plain)
        held = [name for name in vars(BlenderBridge) if "lightmap" in name.lower() or "bake" in name.lower()]
        self.assertEqual(held, [], "the bridge class names nothing of the bake")
        self.assertIs(BlenderBridge._ingest, ptk.HandoffBridge._ingest, "the return leg is the tool's")

    def test_the_template_states_no_version_of_its_own(self):
        """The return's version is its template's (``ptk.LightmapReturn``), which the
        script writes by and this side reads by: a second statement of it could differ,
        and then every bake would come home refused."""
        import ast

        src = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        stated = [
            target.id
            for node in ast.parse(src).body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if "VERSION" in getattr(target, "id", "")
        ]
        self.assertEqual(stated, [])
        self.assertIn("ptk.Sidecar.build(\n        ptk.LightmapReturn.SPEC,", src.replace("\r\n", "\n"))

    def test_refuses_a_sidecar_of_another_schema(self):
        """Misreading another schema writes WRONG UVs -- worse than doing nothing. The
        refusal says both versions and the cure."""
        for step in (-1, 1):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as tmp:
                manifest = os.path.join(tmp, "other.lightmaps.json")
                Path(manifest).write_text(
                    json.dumps(
                        {
                            "version": ptk.LightmapReturn.VERSION + step,
                            "objects": {"pCube1": {"map": "x.exr", "uv_layout": {}}},
                        }
                    ),
                    encoding="utf-8",
                )
                bridge = BlenderBridge()
                with mock.patch.object(bridge.logger, "error") as error:
                    self.assertEqual(BlenderLightmapBake(bridge).reassemble(manifest, ["|grp|pCube1"]), {})
                said = " ".join(str(c.args[0]) for c in error.call_args_list)
                self.assertIn(f"version {ptk.LightmapReturn.VERSION + step}", said)
                self.assertIn("Nothing wired back", said)

class TestBridgePerInstanceLightmaps(_SentCase):
    """Instances are FIRST-CLASS lightmap citizens on the separated path.

    Each copy is baked separately (each stands in different light) and its atlas rect
    travels as a per-transform ``scaleOffset`` binding -- Unity's native
    ``Renderer.lightmapScaleOffset`` model -- over the ONE shared [0,1] unwrap, so the
    scene's instancing survives untouched. Instancing survives the crossing too
    (``FBXExportInstances`` pinned on; Blender links duplicates -- probe-measured).
    """

    def _instanced_pair(self):
        cube = cmds.polyCube(name="bb_inst_src")[0]
        copy = cmds.instance(cube, name="bb_inst_copy")[0]
        return cmds.ls(cube, long=True)[0], cmds.ls(copy, long=True)[0]

    def _run_patch(self):
        """Stub the blocking Blender run and create the artifact it promises."""

        def fake_run(app_exe, script_text, *, artifact, launch_args, timeout, env=None):

            Path(artifact).write_text("{}", encoding="utf-8")
            return ptk.ScriptRunResult(
                artifact=artifact,
                returncode=0,
                output="",
                duration=0.1,
                script_path="S.py",
            )

        return mock.patch.object(ptk.ScriptRunDeliverer, "run", staticmethod(fake_run))

    @staticmethod
    def _layout_from(shape):
        """A valid return-manifest UV layout, read from *shape*'s own current UVs.

        Loop-order float32 base64 -- the same wire format Blender's
        ``export_uv_layout`` produces -- so ``apply_uv_layout``'s topology
        fingerprint matches by construction.
        """
        import array
        import base64

        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(shape)
        fn = om.MFnMesh(sel.getDagPath(0))
        us, vs = fn.getUVs()
        counts, uv_ids = fn.getAssignedUVs()
        buf = array.array("f")
        for uv_id in uv_ids:
            buf.append(us[uv_id])
            buf.append(vs[uv_id])
        return {
            "uv_set": "lightmap",
            "poly_counts": list(counts),
            "num_verts": fn.numVertices,
            "uvs": base64.b64encode(buf.tobytes()).decode("ascii"),
        }

    def test_detects_a_shape_worn_by_several_transforms(self):
        src, copy = self._instanced_pair()
        found = BlenderBridge.instanced_shapes([src, copy])
        self.assertEqual(len(found), 1)
        self.assertEqual(len(next(iter(found.values()))), 2)
        # A plain (non-instanced) mesh is not flagged.
        solo = cmds.ls(cmds.polyCube(name="bb_solo")[0], long=True)[0]
        self.assertEqual(BlenderBridge.instanced_shapes([solo]), {})

    def test_preflight_accepts_instances_on_the_separated_path(self):
        src, copy = self._instanced_pair()
        request = mock.Mock(template="bake_lightmaps", params={})
        bridge = BlenderBridge()
        with mock.patch.object(ptk.HandoffBridge, "_preflight", return_value=True):
            self.assertTrue(bridge._preflight([src, copy], request))

    def test_the_real_bake_path_exports_instanced_geometry(self):
        """The acceptance has to hold on the route the PANEL takes, not just directly.

        The flip of the old refusal test: an instanced bake now reaches the sent scene,
        one mesh on two objects, and the (stubbed) Blender run.
        """
        src, copy = self._instanced_pair()
        bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        with tempfile.TemporaryDirectory() as tmp:
            out, payload = os.path.join(tmp, "asset.lightmaps.json"), os.path.join(tmp, "sent.ma")
            with self._run_patch(), mock.patch.object(bridge, "_make_payload_path", return_value=payload):
                bridge.round_trip(
                    [src, copy], template="bake_lightmaps", params={}, out=out
                )
            sent = ptk.MaReading(payload)
            self.assertEqual({node.name for node in sent.nodes.nodes.values()}, {"bb_inst_src", "bb_inst_copy"})
            self.assertEqual(len({uid for way in sent.ways for uid in sent.text.nodes[way[-1]].children}), 1)

    def test_the_manifest_wires_instances_with_their_own_rects(self):
        """The shared shape gets the layout ONCE; each transform gets its own rect."""
        import json

        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        src, copy = self._instanced_pair()
        shape = cmds.listRelatives(src, shapes=True, fullPath=True)[0]
        rect_a, rect_b = [0.5, 1.0, 0.0, 0.0], [0.5, 1.0, 0.5, 0.0]
        with tempfile.TemporaryDirectory() as tmp:
            exr = os.path.join(tmp, "atlas_Lightmap.exr")
            open(exr, "wb").close()
            manifest = os.path.join(tmp, "x.lightmaps.json")
            Path(manifest).write_text(
                json.dumps(
                    {
                        "version": ptk.LightmapReturn.VERSION,
                        "lighting": {},
                        "meshes": {"Mesh": self._layout_from(shape)},
                        "objects": {
                            "bb_inst_src": {
                                "map": exr,
                                "mesh": "Mesh",
                                "node": src,
                                "rect": rect_a,
                            },
                            "bb_inst_copy": {
                                "map": exr,
                                "mesh": "Mesh",
                                "node": copy,
                                "rect": rect_b,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            wired = BlenderLightmapBake().reassemble(manifest, [src, copy])
        self.assertEqual(set(wired), {src, copy})
        self.assertEqual(LightmapRecords._marker_info(src)["scaleOffset"], rect_a)
        self.assertEqual(LightmapRecords._marker_info(copy)["scaleOffset"], rect_b)
        # The layout landed on the SHARED shape (once), as the lightmap set.
        sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
        self.assertIn("lightmap", sets)
        # And the publisher carries one record per instance.
        from mayatk.node_utils.data_nodes import DataNodes

        raw = DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.LIGHTMAPS.key)
        recs = {o["name"]: o for o in json.loads(raw)["objects"]}
        self.assertEqual(set(recs), {"bb_inst_src", "bb_inst_copy"})
        self.assertEqual(recs["bb_inst_src"]["scaleOffset"], rect_a)
        self.assertEqual(recs["bb_inst_copy"]["scaleOffset"], rect_b)

    def test_a_legacy_marker_is_settled_before_the_returned_layout_lands(self):
        """``commit`` carries a LEGACY marker's ``uvRect`` forward: the squeeze it
        records is still in the UVs until something restores it. The return leg
        REPLACES those UVs with Blender's layout, so the record is settled first
        (``LightmapRecords.migrate_legacy``, as every bake does). Carried onto the
        new layout, a later revert or migration would invert a squeeze that is no
        longer there, over the layout the map was baked on."""
        import json

        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        solo = cmds.ls(cmds.polyCube(name="bb_legacy_solo")[0], long=True)[0]
        shape = cmds.listRelatives(solo, shapes=True, fullPath=True)[0]
        layout = self._layout_from(shape)  # what Blender hands back
        cmds.polyUVSet(shape, copy=True, uvSet="map1", newUVSet="lightmap")
        rect = [0.5, 0.5, 0.25, 0.25]
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "old_atlas.exr")
            exr = os.path.join(tmp, "bb_legacy_solo_Lightmap.exr")
            for path in (old, exr):
                open(path, "wb").close()
            # A commit from before rect binding: the UVs squeezed into the
            # object's atlas cell, and the squeeze recorded as uvRect.
            LightmapRecords._transform_lightmap_uvs(shape, "lightmap", rect)
            LightmapRecords.commit({solo: old})
            legacy = LightmapRecords._marker_info(solo)
            legacy["uvRect"] = list(rect)
            LightmapRecords._write_marker(LightmapRecords.HOST.marker(solo)[0], legacy)
            self.assertEqual(LightmapRecords._marker_info(solo)["uvRect"], rect)
            manifest = os.path.join(tmp, "x.lightmaps.json")
            Path(manifest).write_text(
                json.dumps(
                    {
                        "version": ptk.LightmapReturn.VERSION,
                        "lighting": {},
                        "meshes": {"Mesh": layout},
                        "objects": {"bb_legacy_solo": {"map": exr, "mesh": "Mesh", "node": solo}},
                    }
                ),
                encoding="utf-8",
            )
            wired = BlenderLightmapBake().reassemble(manifest, [solo])
        self.assertEqual(set(wired), {solo})
        info = LightmapRecords._marker_info(solo)
        self.assertNotIn("uvRect", info)
        self.assertEqual(info["map"], "bb_legacy_solo_Lightmap.exr")
        self.assertEqual(info["scaleOffset"], [1.0, 1.0, 0.0, 0.0])
        self.assertEqual(LightmapRecords.migrate_legacy([solo]), [])

    def test_the_tool_owns_the_return_leg_and_never_the_browser(self):
        """One return leg for panel and API: the script's tool reassembles (``land``),
        and stops there.

        The panel no longer sniffs the artifact suffix -- a round trip through the REAL
        route must reassemble exactly once and honor ``reassemble=False``. It must
        also leave the browser alone: viewing the bake is the WebXR Preview button's
        job, and a scene operation that reaches for a network service on its own has
        no way to fail quietly.
        """
        solo = cmds.ls(cmds.polyCube(name="bb_ingest")[0], long=True)[0]
        bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        export, load = (
            mock.patch.object(handoff_export.FbxUtils, "export", return_value="x.fbx"),
            mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "a.lightmaps.json")
            with (
                export,
                load,
                self._run_patch(),
                mock.patch.object(
                    BlenderLightmapBake, "reassemble", return_value={solo: "m.exr"}
                ) as m_re,
                mock.patch("mayatk.env_utils.webxr_preview.WebXrPreview") as m_prev,
            ):
                result = bridge.round_trip(
                    [solo],
                    template="bake_lightmaps",
                    params={},
                    out=out,
                )
            m_re.assert_called_once()
            self.assertEqual(result.get("reassembled"), {solo: "m.exr"})
            m_prev.assert_not_called()

            # reassemble=False opts the return leg out entirely.
            with (
                export,
                load,
                self._run_patch(),
                mock.patch.object(BlenderLightmapBake, "reassemble") as m_re3,
            ):
                bridge.round_trip(
                    [solo],
                    template="bake_lightmaps",
                    params={},
                    out=out,
                    reassemble=False,
                )
            m_re3.assert_not_called()

    def test_fbx_options_pin_instancing_on(self):
        """FBX options are sticky session state and another bridge sets this False."""
        options = BlenderBridge()._fbx_options({})
        self.assertIs(options.get("FBXExportInstances"), True)

    def test_the_handoff_write_starts_from_a_RESET_fbx_state(self):
        """Pinning is not enough: what is NOT pinned must not be inherited.

        ``_fbx_options`` pins nine flags; the plugin has many more, they are
        sticky for the life of the session, and the ones it does not name decide
        the deliverable's CONTENT --
        ``FBXExportReferencedAssetsContent`` most of all, since a referenced
        module (a whole office environment, on the assembly this was reported
        against) is either in the file or is not. Whoever ran last therefore
        decided part of the hand-off, so the same scene pushed twice in one
        session could ship different geometry. The Scene Exporter has always
        reset before pinning (``_apply_default_fbx_options``) and
        ``FbxUtils.reset_export``'s own docstring says to; this path did not,
        which is precisely the preview-vs-deliverable divergence the mixin
        exists to remove.

        The reset must NOT move into ``FbxUtils.export``: the Scene Exporter
        arms its bake range and take split BEFORE the write, and a reset there
        would wipe both.
        """
        import maya.mel as mel

        from mayatk.env_utils.webxr_preview import WebXrPreview

        flag = "FBXExportReferencedAssetsContent"  # sticky, and NOT pinned
        handoff_export.FbxUtils.reset_export()
        factory = mel.eval(f"{flag} -q")

        mesh = cmds.ls(cmds.polyCube(name="sticky_probe")[0], long=True)[0]
        # Another bridge's leftovers, which is all it takes.
        mel.eval(f"{flag} -v {'false' if factory else 'true'}")
        self.assertNotEqual(mel.eval(f"{flag} -q"), factory, "probe did not perturb")

        seen = []
        with mock.patch.object(
            handoff_export.FbxUtils, "export", side_effect=lambda *_a, **_k: seen.append(mel.eval(f"{flag} -q"))
        ) as m_export:
            WebXrPreview()._export_fbx([mesh], "x.fbx", {})

        self.assertEqual(
            seen,
            [factory],
            f"{flag} was inherited from the session instead of reset",
        )
        # The pins still land on top of the reset -- the reset must not undo them.
        self.assertIs(m_export.call_args.kwargs["options"]["FBXExportInstances"], True)

    def test_an_animated_handoff_with_no_takes_bakes_the_scenes_own_range(self):
        """The factory bake range is 1-48, which is not the scene's anything.

        ``apply_takes`` sets a union range whenever shots are DECLARED, so the
        uncovered case is animation with none -- where the export would ship 48
        frames of a timeline of any length. Measured on Maya 2025: a reset
        leaves ``FBXExportBakeComplexStart/End`` at 1 and 48 regardless of the
        scene.
        """
        import maya.mel as mel

        from mayatk.env_utils.webxr_preview import WebXrPreview

        cmds.playbackOptions(animationStartTime=20, animationEndTime=310)
        mesh = cmds.ls(cmds.polyCube(name="range_probe")[0], long=True)[0]
        cmds.setKeyframe(mesh, attribute="translateX", time=20, value=0)
        cmds.setKeyframe(mesh, attribute="translateX", time=310, value=5)

        ends, seen = ("FBXExportBakeComplexStart -q", "FBXExportBakeComplexEnd -q"), []
        with (
            mock.patch.object(
                handoff_export.FbxUtils, "export", side_effect=lambda *_a, **_k: seen.append([*map(mel.eval, ends)])
            ),
            mock.patch.object(
                handoff_export.FbxUtils, "apply_takes_from_node", return_value=0
            ),
        ):
            WebXrPreview()._export_fbx([mesh], "x.fbx", {"INCLUDE_ANIMATION": True})

        self.assertEqual(seen, [[20, 310]])

    def test_a_light_is_stated_with_its_place(self):
        """Blender's side builds each light from its statement (``ptk.LightTransfer``),
        an ``aiAreaLight`` too: keyed by the path of the node that holds it."""
        self.assertIs(BlenderBridge().params_defaults()["INCLUDE_LIGHTS"], True)

        spot = cmds.spotLight(name="bb_key")
        transform = cmds.listRelatives(
            cmds.ls(spot, long=True)[0], parent=True, fullPath=True
        )[0]
        cmds.setAttr(f"{cmds.ls(spot, long=True)[0]}.coneAngle", 60)

        entries = self.lights([transform])
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["path"], ["bb_key"])
        self.assertEqual(entry["light"]["type"], "SphereLight")
        self.assertAlmostEqual(entry["light"]["shaping:cone:angle"], 30.0, places=6)
        # The entry is the one pythontk declares: it reads back whole.
        self.assertEqual(ptk.LightTransfer.read([entry]), ([entry], []))

    def test_each_light_crosses_as_its_statement_through_the_factor_table(self):
        """No wattage anchor: each light's intensity is the factor table's, in
        UsdLux's terms (``ptk.LightFactors``), and a light the statement cannot
        hold is named, never dropped silently."""
        sun = cmds.directionalLight(name="bb_sun")
        sun_xf = cmds.listRelatives(
            cmds.ls(sun, long=True)[0], parent=True, fullPath=True
        )[0]
        cmds.setAttr(f"{cmds.ls(sun, long=True)[0]}.intensity", 2.0)
        point = cmds.pointLight(name="bb_pt")
        point_xf = cmds.listRelatives(
            cmds.ls(point, long=True)[0], parent=True, fullPath=True
        )[0]
        cmds.setAttr(f"{cmds.ls(point, long=True)[0]}.intensity", 2.0)
        ambient = cmds.ambientLight(name="bb_amb")
        ambient_xf = cmds.listRelatives(
            cmds.ls(ambient, long=True)[0], parent=True, fullPath=True
        )[0]

        reading = self.reading([sun_xf, point_xf, ambient_xf])
        with self.assertLogs(reading.logger, level="WARNING") as caught:
            entries = reading.lights()
        by_name = {e["path"][-1]: e["light"] for e in entries}
        self.assertEqual(set(by_name), {"bb_sun", "bb_pt"})
        self.assertIn("bb_amb", "\n".join(caught.output))
        self.assertEqual(by_name["bb_sun"]["type"], "DistantLight")
        self.assertAlmostEqual(by_name["bb_sun"]["intensity"], 2.0)
        self.assertEqual(by_name["bb_pt"]["type"], "SphereLight")
        self.assertAlmostEqual(
            by_name["bb_pt"]["intensity"],
            ptk.LightFactors.to_statement("maya", "pointLight", 2.0, normalize=True).intensity,
        )

    def test_exposure_rides_the_statement_unfolded(self):
        """Arnold puts most of its range in EXPOSURE, not intensity: the statement
        carries both, as UsdLux does, never one folded into the other."""
        shape = cmds.ls(cmds.pointLight(name="bb_exp"), long=True)[0]
        transform = cmds.listRelatives(shape, parent=True, fullPath=True)[0]
        cmds.setAttr(f"{shape}.intensity", 1.0)
        base = self.lights([transform])[0]["light"]

        if not cmds.attributeQuery("aiExposure", node=shape, exists=True):
            cmds.addAttr(shape, longName="aiExposure", attributeType="float")  # mtoa's
        cmds.setAttr(f"{shape}.aiExposure", 5.0)
        lifted = self.lights([transform])[0]["light"]
        self.assertEqual(lifted["intensity"], base["intensity"])
        self.assertEqual((base["exposure"], lifted["exposure"]), (0.0, 5.0))

    def test_an_entry_names_its_node_by_path(self):
        """Keyed by the node's path, the namespace kept (``lgt:key``)."""
        group = cmds.group(empty=True, name="bb_rig")
        cmds.namespace(add="lgt")
        point = cmds.pointLight(name="lgt:key")
        transform = cmds.listRelatives(
            cmds.ls(point, long=True)[0], parent=True, fullPath=True
        )[0]
        transform = cmds.ls(cmds.parent(transform, group)[0], long=True)[0]
        entry = self.lights([group])[0]
        self.assertEqual(entry["path"], ["bb_rig", "lgt:key"])

    def test_light_params_get_panel_rows(self):
        """A knob that changes what the FBX carries must be visible, not implicit.

        Row visibility is driven by the template referencing ``__KEY__``, so both
        templates echo INCLUDE_LIGHTS -- otherwise the import recipe would start
        shipping lights with no row to turn it off. INCLUDE_ENVIRONMENT is the
        bake's alone: only its template lights a world from the scene's sky dome.
        """
        for spec_key in (
            "INCLUDE_LIGHTS",
            "SCENE_LIGHT_STRENGTH",
            "INCLUDE_ENVIRONMENT",
        ):
            self.assertIn(spec_key, params.PARAMS)
            self.assertIn(spec_key, BlenderBridge().params_defaults())
        bake = params.Parameters.referenced_keys(
            (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        )
        self.assertIn("INCLUDE_LIGHTS", bake)
        self.assertIn("SCENE_LIGHT_STRENGTH", bake)
        self.assertIn("INCLUDE_ENVIRONMENT", bake)
        imported = params.Parameters.referenced_keys(
            (_TEMPLATE_DIR / "import.py").read_text(encoding="utf-8")
        )
        self.assertIn("INCLUDE_LIGHTS", imported)
        self.assertNotIn("INCLUDE_ENVIRONMENT", imported)

    def test_the_bake_declares_no_preview_knob_at_all(self):
        """Bake and preview are decoupled: neither the pre-step nor a post-step.

        ``LIGHTMAP_UNINSTANCE`` died with the instanced refusal. A
        ``LIGHTMAP_PREVIEW`` post-step briefly took its gated row and is gone too --
        the preview button reads the committed scene on its own, so a bake-time
        toggle would only be a second way to spell "click it".
        """
        for key in ("LIGHTMAP_UNINSTANCE", "LIGHTMAP_PREVIEW"):
            self.assertNotIn(key, params.PARAMS)
            self.assertNotIn(key, BlenderBridge().params_defaults())

    def test_the_bridge_ships_no_metadata_carrier(self):
        """Only a bridge whose CONSUMER reads data_export opts in; Blender doesn't.

        The carrier would arrive in Blender as a stray empty and the bake template
        never looks at it -- the flag's default has to stay off for the round trip.
        """
        self.assertIs(BlenderBridge().include_data_export, False)

    def test_webxr_preview_export_carries_the_committed_manifest(self):
        """The last leg of the round trip: bake here, click Preview, see it lit.

        Lives with the bake tests because it is the same contract -- the commit is
        only worth anything if the manifest reaches a consumer. ``lightmaps``
        rode ``data_export``, which is NOT under the selected roots, so a selection
        push exported the meshes alone and the preview came back unlit with nothing
        in the log to explain it. Pinned in the file: it states the records of
        what the caller asks for, wherever the scene keeps them.
        """
        from mayatk.node_utils.data_nodes import DataNodes

        self.addCleanup(self._drop_carrier)
        mesh = cmds.ls(cmds.polyCube(name="bb_prev_mesh")[0], long=True)[0]
        ptk.SceneRecords.LIGHTMAPS.save(
            DataNodes, {"objects": [{"name": "bb_prev_mesh", "map": "a.exr"}, {"name": "other", "map": "b.exr"}]}
        )
        self.assertEqual(self._sent_lightmaps(mesh), ["bb_prev_mesh"])
        # A send without materials states the same.
        self.assertEqual(self._sent_lightmaps(mesh, INCLUDE_MATERIALS=False), ["bb_prev_mesh"])

    def _sent_lightmaps(self, mesh, **params):
        """The objects the ``lightmaps`` record of a sent FBX of *mesh* names."""
        from mayatk.env_utils.webxr_preview import WebXrPreview

        path = self.temp_path("sent_records.fbx")
        WebXrPreview()._export_fbx([mesh], path, {"EMBED_TEXTURES": False, **params})
        record = ptk.FbxMedia.record(path, ptk.SceneRecords.LIGHTMAPS.key) or {}
        return [entry["name"] for entry in record.get("objects") or ()]

    def test_the_records_on_a_referenced_modules_carrier_ship_too(self):
        """An assembly's lightmap manifest lives on the REFERENCE's carrier.

        ``cmds.ls("data_export")`` does not match ``NS:data_export``, so the
        single-carrier resolve was blind to it and a selection push of a
        referenced, fully-baked module shipped a GLB with no manifest -- it
        previewed unlit with the bake sitting in the scene. Measured on a
        production assembly whose 48-object manifest was on
        ``ROOM_ENV:data_export``.
        """
        from mayatk.node_utils.data_nodes import DataNodes

        self.addCleanup(self._drop_carrier)
        DataNodes.ensure_export()
        cmds.namespace(add="MODULE")
        namespaced = cmds.ls(
            cmds.createNode("transform", name="MODULE:data_export"), long=True
        )[0]
        spec = ptk.SceneRecords.LIGHTMAPS
        text = spec.make({"objects": [{"name": "ns_carrier_mesh", "map": "a.exr"}]}).text
        cmds.addAttr(namespaced, longName=spec.key, dataType="string")
        cmds.setAttr(f"{namespaced}.{spec.key}", text, type="string")
        mesh = cmds.ls(cmds.polyCube(name="MODULE:ns_carrier_mesh")[0], long=True)[0]
        self.assertEqual(self._sent_lightmaps(mesh), ["MODULE:ns_carrier_mesh"])

    def test_webxr_preview_ships_the_start_camera_it_was_not_given(self):
        """The page opens its views through the scene's ``user_pos`` camera and
        stands a headset under it -- so the preview lets cameras through its FBX
        (the hand-off default keeps them out), and a push joins the start camera
        to whatever its scope chose: a referenced set's namespaced one, unless
        the root namespace holds one. An empty push stays empty."""
        from mayatk.env_utils.webxr_preview import WebXrPreview

        bridge = WebXrPreview()
        self.assertIs(bridge._fbx_options({})["FBXExportCameras"], True)
        self.assertIsNone(bridge._start_node("user_pos"))

        mesh = cmds.ls(cmds.polyCube(name="start_cam_mesh")[0], long=True)[0]
        cmds.namespace(add="SET")
        cam = cmds.ls(cmds.rename(cmds.camera()[0], "SET:user_pos"), long=True)[0]
        self.assertEqual(bridge._start_node("user_pos"), cam)

        sent = []
        with mock.patch.object(
            WebXrPreview,
            "send",
            side_effect=lambda objects, **kwargs: sent.append(list(objects)),
        ):
            bridge.push(objects=[mesh])
            bridge.push(objects=[])
        self.assertEqual(sent, [[mesh, cam], []])

        root = cmds.ls(cmds.spaceLocator(name="user_pos")[0], long=True)[0]
        self.assertEqual(bridge._start_node("user_pos"), root)

    def test_a_subset_hand_off_states_only_the_materials_it_ships(self):
        """A hand-off's records state what it ships: its context is scoped to
        the roots it sends, as the Scene Exporter's is, so a send of one of
        two shaded meshes carries that mesh's material alone -- not every
        material in the scene -- and the scene keeps its own records: the
        materials record, the write's alone, is cleared after it.
        Added: 2026-10-20"""
        from mayatk.env_utils.webxr_preview import WebXrPreview
        from mayatk.node_utils.data_nodes import DataNodes

        def shaded(name):
            mesh = cmds.ls(cmds.polyCube(name=name)[0], long=True)[0]
            mat = cmds.shadingNode("blinn", asShader=True, name=f"{name}_mat")
            sg = cmds.sets(
                renderable=True, noSurfaceShader=True, empty=True, name=f"{name}_SG"
            )
            cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader")
            cmds.sets(mesh, edit=True, forceElement=sg)
            return mesh, mat

        sent, sent_mat = shaded("sentMesh")
        _kept, kept_mat = shaded("keptMesh")
        stated = {}

        def capture(*_args, **_kwargs):
            stated.update(handoff_export.FbxUtils._bracket_state()["written"])

        with (
            mock.patch.object(handoff_export.FbxUtils, "export", side_effect=capture),
            mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
        ):
            WebXrPreview()._export_fbx([sent], "x.fbx", {})

        record = ptk.SceneRecords.MATERIALS.stored_in(stated) or {}
        names = {m["name"] for m in record.get("materials", [])}
        self.assertIn(sent_mat, names)
        self.assertNotIn(kept_mat, names)
        self.assertIsNone(
            ptk.SceneRecords.MATERIALS.load(DataNodes),
            "the materials record is the write's alone",
        )

    def test_declared_takes_are_realized_for_an_animated_handoff(self):
        """Shots must survive the preview leg, not only the Scene Exporter's.

        The session hook that splits takes on File > Export is opt-in and
        nothing installs it headless, so the split reached only the exporter --
        which calls it explicitly. Measured on a 12-shot production assembly:
        the exporter's GLB carried 12 named clips and the preview's carried one
        whole-timeline ``Take 001``. Two writers of the same deliverable must
        not disagree about whether shots survive.
        """
        from mayatk.env_utils.webxr_preview import WebXrPreview

        from mayatk.anim_utils.shots._shots import ShotStore

        # A scene that declares one take: one shot in its store.
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("Shot_1", 1, 10)

        for animation, expected in ((True, 1), (False, 0)):
            with self.subTest(animation=animation):
                with (
                    mock.patch.object(handoff_export.FbxUtils, "export"),
                    mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
                    mock.patch.object(
                        handoff_export.FbxUtils, "apply_takes_from_node", return_value=1
                    ) as m_apply,
                    mock.patch.object(
                        handoff_export.FbxUtils, "reset_takes"
                    ) as m_reset,
                ):
                    WebXrPreview()._export_fbx(
                        [], "x.fbx", {"INCLUDE_ANIMATION": animation}
                    )
                self.assertEqual(m_apply.call_count, expected)
                # Take splits are sticky global exporter state: left armed they
                # leak into the user's own next File > Export.
                self.assertEqual(m_reset.call_count, expected)

    def test_a_send_makes_no_data_node_in_the_scene(self):
        from mayatk.env_utils.webxr_preview import WebXrPreview
        from mayatk.node_utils.data_nodes import DataNodes

        if cmds.objExists(DataNodes.EXPORT):
            cmds.lockNode(DataNodes.EXPORT, lock=False, lockName=False)
            cmds.delete(DataNodes.EXPORT)
        cube = cmds.polyCube()[0]
        WebXrPreview()._export_fbx([cube], self.temp_path("bare.fbx"), {"EMBED_TEXTURES": False})
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))

    def _drop_carrier(self):
        """Remove the LOCKED ``data_export`` node a test left behind.

        ``DataNodes`` locks the carrier, and the suite's scene reset cannot
        delete a locked node — so a test that stamps a channel leaks it into
        every test after it (measured: it broke an unrelated light-manifest
        test three classes later).
        """
        from mayatk.node_utils.data_nodes import DataNodes

        for node in cmds.ls(DataNodes.EXPORT, long=True) or []:
            cmds.lockNode(node, lock=False, lockName=False)
            cmds.delete(node)

    def test_a_bridge_that_ships_the_carrier_refreshes_it_first(self):
        """The preview must not ship a channel the exporter would rebuild.

        Most channels are persisted state, but some are DERIVED from the live
        scene each export — ``render_effects`` reads the visibility curves
        themselves — and those go stale the moment an artist re-keys. The Scene
        Exporter refreshes via its own task; without the same call here the same
        scene previewed one way and exported another, which is precisely the
        divergence the preview exists to rule out.

        Driven through ``_export_fbx``, because that is where the refresh now
        happens: the write runs inside ``FbxUtils.export_prepared``, which
        states every record and brackets the whole export.
        """
        from mayatk.env_utils.webxr_preview import WebXrPreview
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects
        from mayatk.node_utils.data_nodes import DataNodes

        self.addCleanup(self._drop_carrier)
        grp = cmds.group(cmds.polyCube()[0], name="PREVIEW_GATE")
        RenderEffects.key_fade([grp], start=5, end=20, direction="in")
        DataNodes.write(ptk.Scope.DELIVERABLE, RenderEffects.DATA_CHANNEL, "")
        self.assertFalse(
            DataNodes.read(ptk.Scope.DELIVERABLE, RenderEffects.DATA_CHANNEL)
        )

        written = {}

        def write(**kwargs):
            written.update(handoff_export.FbxUtils._bracket_state()["written"])

        with (
            mock.patch.object(handoff_export.FbxUtils, "export", side_effect=write),
            mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
        ):
            WebXrPreview()._export_fbx([grp], "x.fbx", {})

        self.assertIn("PREVIEW_GATE", written.get(RenderEffects.DATA_CHANNEL, ""))
        self.assertFalse(DataNodes.read(ptk.Scope.DELIVERABLE, RenderEffects.DATA_CHANNEL))

    def test_a_send_whose_records_cannot_be_published_says_so_and_sends_nothing(self):
        """It stopped with the raw error alone, which named neither the send
        nor what became of it; blendertk's words now. Added: 2026-12-24"""
        from mayatk.env_utils.webxr_preview import WebXrPreview

        self.addCleanup(self._drop_carrier)
        mesh = cmds.polyCube(name="REFUSED")[0]
        bridge = WebXrPreview()
        path = self.temp_path("refused.fbx")
        with (
            mock.patch.object(
                ptk.ExportSnapshot, "compose", side_effect=ValueError("the store refused")
            ),
            self.assertRaises(RuntimeError) as stopped,
        ):
            bridge._export_fbx([mesh], path, {})
        self.assertIn("nothing was sent", str(stopped.exception))
        self.assertIn("ValueError: the store refused", str(stopped.exception))
        self.assertFalse(os.path.exists(path))
        self.assertEqual(int(handoff_export.FbxUtils._export_depth), 0)

    def test_the_refresh_does_not_clear_a_channel_it_cannot_regenerate(self):
        """The narrow half of the rule above, and the reason it IS narrow.

        A producer with nothing to publish CLEARS its channel — that is right
        for an export pipeline, which is the authority on every channel, and
        wrong for a hand-off that merely SHIPS the carrier. Refreshing the whole
        set from here wiped a `lightmaps` whose markers the scene no
        longer carried, and the preview then shipped that asset unlit.

        Driven through ``_export_fbx`` for the reason the test above gives, and
        here it is load-bearing: asserting a channel is NOT cleared passes
        trivially against a path that runs no preparers at all, so this has to
        be the path that DOES run them.
        """
        from mayatk.env_utils.webxr_preview import WebXrPreview
        from mayatk.node_utils.data_nodes import DataNodes

        self.addCleanup(self._drop_carrier)
        mesh = cmds.polyCube(name="bb_keepchan")[0]
        DataNodes.write(ptk.Scope.DELIVERABLE, "lightmaps", '{"version": 1}')

        with (
            mock.patch.object(handoff_export.FbxUtils, "export"),
            mock.patch.object(handoff_export.FbxUtils, "load_plugin"),
        ):
            WebXrPreview()._export_fbx([mesh], "x.fbx", {})

        self.assertEqual(
            DataNodes.read(ptk.Scope.DELIVERABLE, "lightmaps"), '{"version": 1}'
        )

    def test_visible_scope_keeps_every_instance_sibling(self):
        """The shape->first-parent coercion silently dropped instance siblings."""
        from mayatk.env_utils.handoff_export import BridgeHost

        src, copy = self._instanced_pair()
        got = BridgeHost.resolve_scope("visible")  # the visible path needs no bridge
        self.assertIn(src, got)
        self.assertIn(copy, got)
        # A hidden sibling must not ride in on its visible twin's shape.
        cmds.setAttr(f"{copy}.visibility", 0)
        got = BridgeHost.resolve_scope("visible")
        self.assertIn(src, got)
        self.assertNotIn(copy, got)


class TestBridgeAtlasCells(MayaTkTestCase):
    """A bridge-baked atlas records its cells, so a partial re-bake goes in place.

    The template hands back where in its atlas each object was written
    (blendertk's ``LightmapBaker._bake_atlas``), and the return leg records
    it in the bake baseline (``LightmapRecords.commit(cells=)``) with the extent
    measured HERE -- what a later bake measures against before writing a cell
    back in place (Blender's is in its own scene's units). Before, the bridge
    passed no cells, and every partial re-bake of a bridge-baked atlas
    re-packed its whole group.
    """

    ATLAS = "Crate_Lightmap.exr"
    RES = 64
    CELLS = {
        "bbc_a": [0.25, 0.25, 0.0625, 0.0625],
        "bbc_b": [0.25, 0.25, 0.375, 0.0625],
        "bbc_c": [0.25, 0.25, 0.6875, 0.0625],
    }

    def setUp(self):
        super().setUp()
        self.store = self.enterContext(ptk.TempArtifacts("bb_cells", policy="scoped"))
        self.dir = self.store.dir_path(name="maps")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        mat = cmds.shadingNode("lambert", asShader=True, name="bbcCrateMat")
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        fn = cmds.shadingNode("file", asTexture=True, name="bbcCrateFile")
        cmds.setAttr(
            f"{fn}.fileTextureName", "C:/tex/Crate_BaseColor.png", type="string"
        )
        cmds.connectAttr(f"{fn}.outColor", f"{mat}.color", force=True)
        self.cubes = {}
        for i, name in enumerate(self.CELLS):
            cube = cmds.polyCube(name=name)[0]
            cmds.move(i * 10.0, 0, 0, cube)
            shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
            cmds.sets(shape, edit=True, forceElement=sg)
            self.cubes[name] = cmds.ls(cube, long=True)[0]

    def _cell_rows(self, name):
        return ptk.ImgUtils.atlas_pixel_rects([self.CELLS[name]], self.RES)[0]

    def _write_atlas(self):
        """The atlas a bridge bake returns: each cube's cell one flat value."""
        import cv2
        import numpy as np

        img = np.zeros((self.RES, self.RES, 3), np.float32)
        for value, name in enumerate(self.CELLS, start=1):
            row0, row1, col0, col1 = self._cell_rows(name)
            img[row0:row1, col0:col1] = float(value)
        path = os.path.join(self.dir, self.ATLAS)
        cv2.imwrite(path, img)
        return path

    def _manifest(self, cells=True):
        atlas = self._write_atlas()
        meshes, objects = {}, {}
        for name, node in self.cubes.items():
            shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
            meshes[name] = TestBridgePerInstanceLightmaps._layout_from(shape)
            entry = {"map": atlas, "mesh": name, "node": node, "rect": list(self.CELLS[name])}
            if cells:
                # Blender's extent is in ITS units: deliberately not Maya's.
                entry.update(
                    cell=list(self.CELLS[name]),
                    extent=[999.0, 999.0],
                    size=self.RES,
                    packing="atlas",
                )
            objects[name] = entry
        path = os.path.join(self.store.dir_path(), "bb_cells.lightmaps.json")
        Path(path).write_text(
            json.dumps(
                {
                    "version": ptk.LightmapReturn.VERSION,
                    "lighting": {},
                    "meshes": meshes,
                    "objects": objects,
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_the_return_leg_records_each_cell_with_the_extent_measured_here(self):
        from mayatk.light_utils.lightmap_baker.lightmap_baker import LightmapBaker
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        wired = BlenderLightmapBake().reassemble(
            self._manifest(), list(self.cubes.values())
        )
        self.assertEqual(set(wired), set(self.cubes.values()))
        state = LightmapRecords.bake_state()["objects"]
        for name, node in self.cubes.items():
            entry = state[node]
            self.assertEqual(entry["cell"], self.CELLS[name])
            self.assertEqual((entry["size"], entry["packing"]), (self.RES, "atlas"))
            self.assertEqual(entry["map"], self.ATLAS.lower())
            for got, want in zip(entry["extent"], LightmapBaker()._atlas_extent(node)):
                self.assertAlmostEqual(got, want, places=5)

    def test_a_partial_rebake_of_a_bridge_baked_atlas_goes_in_place(self):
        import cv2
        import numpy as np

        from mayatk.light_utils.lightmap_baker.lightmap_baker import LightmapBaker

        BlenderLightmapBake().reassemble(
            self._manifest(), list(self.cubes.values())
        )
        atlas = os.path.join(self.dir, self.ATLAS)
        before = cv2.imread(atlas, cv2.IMREAD_UNCHANGED)
        a = self.cubes["bbc_a"]

        class _FlatBaker:
            """A bake backend rendering one flat 5.0 per object."""

            def bake(self, objects, output_dir=None, prefix="", suffix="", **_kw):
                out = {}
                for obj in objects:
                    long_name = cmds.ls(obj, long=True)[0]
                    leaf = long_name.rsplit("|", 1)[-1]
                    img = np.full((16, 16, 4), 5.0, np.float32)
                    path = os.path.join(output_dir, f"{prefix}{leaf}{suffix}.exr")
                    cv2.imwrite(path, img)
                    out[long_name] = path
                return out

        result = LightmapBaker(
            resolution=self.RES, baker=_FlatBaker(), reflection_probe=False
        ).bake([a], packing="atlas", output_dir=self.dir)
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        # The atlas as the scene reads it: in the session until the save.
        after = cv2.imread(LightmapRecords._stage(atlas), cv2.IMREAD_UNCHANGED)
        self.assertEqual(result.in_place, [a], result.repacked)
        self.assertEqual(
            sorted(f for f in os.listdir(self.dir) if f.endswith(".exr")),
            [self.ATLAS],
            "no _1 atlas",
        )
        for name in ("bbc_b", "bbc_c"):
            row0, row1, col0, col1 = self._cell_rows(name)
            self.assertTrue(
                np.array_equal(
                    after[row0:row1, col0:col1], before[row0:row1, col0:col1]
                ),
                f"{name}'s cell changed",
            )
        row0, row1, col0, col1 = self._cell_rows("bbc_a")
        self.assertTrue(np.allclose(after[row0:row1, col0:col1], 5.0, atol=1e-3))

    def test_a_return_without_cells_says_what_that_costs(self):
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        bridge = BlenderBridge()
        with mock.patch.object(bridge.logger, "info") as info:
            BlenderLightmapBake(bridge).reassemble(
                self._manifest(cells=False), list(self.cubes.values())
            )
        state = LightmapRecords.bake_state()["objects"]
        self.assertTrue(all(state[n]["cell"] is None for n in self.cubes.values()))
        said = " ".join(str(c.args[0]) for c in info.call_args_list)
        self.assertIn("carry no atlas cell", said)
        self.assertIn("re-packs its whole group", said)

    def test_the_template_ships_the_cells_its_baker_returns(self):
        """The Blender half, on stand-ins for bpy and blendertk: each entry names the
        Maya node its object was made of, and where in the atlas it went."""
        import io
        from contextlib import redirect_stdout

        source = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        nodes = [
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef) and n.name == "write_return_manifest"
        ]
        code = compile(ast.Module(nodes, type_ignores=[]), "template", "exec")
        out_file = os.path.join(self.store.dir_path(), "t.lightmaps.json")
        obj = types.SimpleNamespace(data=types.SimpleNamespace(name="CrateMesh"))
        bpy = types.SimpleNamespace(data=types.SimpleNamespace(objects={"crate": obj}))
        uv_module = types.ModuleType("_uv_utils")
        uv_module.UvUtils = types.SimpleNamespace(
            export_uv_layout=lambda objs: {"crate": {"uvs": ""}}
        )
        namespace = {
            "bpy": bpy,
            "os": os,
            "SCENE": {"nodes": {"crate": "|props|crate"}},
            "OUT_FILE": out_file,
        }
        exec(code, namespace)
        cell = {"cell": [0.5, 0.5, 0.0, 0.0], "extent": [2.0, 1.0]}
        cell.update(size=64, packing="atlas")
        packed = {"crate": ("C:/maps/Crate_Lightmap.exr", [0.5, 0.5, 0.0, 0.0])}
        with (
            mock.patch.dict(sys.modules, {"blendertk.uv_utils._uv_utils": uv_module}),
            redirect_stdout(io.StringIO()),
        ):
            namespace["write_return_manifest"](packed, {}, None, {"crate": cell})
        returned = ptk.Sidecar.read(out_file, ptk.LightmapReturn.SPEC)
        self.assertIsNone(returned.refused)
        entry = returned["objects"]["crate"]
        self.assertEqual({k: entry[k] for k in cell}, cell)
        self.assertEqual(entry["node"], "|props|crate")
        self.assertEqual(
            [n for n in os.listdir(os.path.dirname(out_file)) if n.startswith("t.")],
            [os.path.basename(out_file)],
            "written whole, with nothing left beside it",
        )

        # Written whole or not at all: a Blender that dies part way through leaves
        # no manifest for the run to count as finished (2026-12-09).
        os.remove(out_file)

        def _died(*_args, **_kwargs):
            raise SystemExit(3)

        with (
            mock.patch.dict(sys.modules, {"blendertk.uv_utils._uv_utils": uv_module}),
            mock.patch("os.replace", _died),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            namespace["write_return_manifest"](packed, {}, None, {"crate": cell})
        self.assertFalse(os.path.exists(out_file), "a manifest the write never finished")


class TestBridgeLightManifest(_SentCase):
    """Every value of a light the far side builds it from: one read wrong here is a
    bake that comes back wrong, which reads as a baker bug, not a translation one.
    """

    def setUp(self):
        super().setUp()
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")

    @staticmethod
    def _set_attr(shape, attr, value, attr_type="float"):
        """Set *attr* on *shape*, adding it first only if it is not already there.

        The ``ai*`` attributes these tests exercise are ADDED TO NATIVE MAYA
        LIGHTS by mtoa, so whether they pre-exist depends on whether the plugin
        happens to be loaded -- which in a chunked run depends on which other
        module shared the process. Adding unconditionally raises there, and
        assuming they are absent silently tests the wrong branch; this pins the
        attribute's VALUE either way, which is what every caller here means.
        """
        if not cmds.attributeQuery(attr, node=shape, exists=True):
            cmds.addAttr(shape, longName=attr, attributeType=attr_type)
        cmds.setAttr(f"{shape}.{attr}", value)

    @staticmethod
    def _light(kind, **attrs):
        """A light of *kind* with *attrs* set on its shape; returns (transform, shape)."""
        transform = cmds.shadingNode(kind, asLight=True)
        shape = cmds.listRelatives(transform, shapes=True, fullPath=True)[0]
        for attr, value in attrs.items():
            cmds.setAttr(f"{shape}.{attr}", value)
        return cmds.ls(transform, long=True)[0], shape

    def _record(self, transform):
        """The light's entry (``ptk.LightTransfer``), or None."""
        entries = self.lights([transform])
        return entries[0] if entries else None

    def _stated(self, transform):
        return self._record(transform)["light"]

    def test_ai_exposure_on_a_native_maya_light_reaches_the_statement(self):
        """mtoa spells it ``aiExposure`` on a NATIVE light, not ``exposure``.

        Exposure is in STOPS, so probing only Arnold's own spelling reads a native
        rig lit at exposure 5 as 32x too dim -- and the bake comes back looking
        unlit with nothing in the log to say why.
        """
        transform, shape = self._light("pointLight", intensity=2.0)
        # The attribute IS mtoa's, so it may or may not already be on the node;
        # either way what this test needs is its value (see _set_attr).
        self._set_attr(shape, "aiExposure", 5.0)

        light = self._stated(transform)
        self.assertEqual(light["exposure"], 5.0)
        self.assertAlmostEqual(light["intensity"], 2.0 * 4e-4)

    def _own(self, transform):
        """The light's own settings that only Maya has, as its node keeps them (``ptk.MaNodes.notes``)."""
        nodes = self.reading([transform]).nodes
        return {name: value for uid in nodes.nodes for name, value in nodes.notes(uid, drawn=True).items()}

    def test_a_spots_cone_is_its_half_angle_and_its_penumbra_crosses_by_its_own_name(self):
        """UsdLux's cone is the half angle; Maya's penumbra (outside the cone when
        positive, inside when negative) has no measured counterpart yet, so it
        stays on the node by its own name and the far side reads the cone alone."""
        for penumbra in (10.0, -10.0):
            with self.subTest(penumbra=penumbra):
                transform, _shape = self._light(
                    "spotLight", coneAngle=40.0, penumbraAngle=penumbra
                )
                light = self._stated(transform)
                self.assertAlmostEqual(light["shaping:cone:angle"], 20.0, places=5)
                self.assertNotIn("attrs", light)
                self.assertAlmostEqual(self._own(transform)["penumbraAngle"], penumbra, places=5)

    def test_a_non_normalized_area_light_states_its_radiance_and_world_plate(self):
        """Maya's areaLight emits PER UNIT AREA with ``aiNormalize`` off: its
        intensity is the statement's own (radiance), and the plate Arnold renders
        -- 2 cm by the transform's world scale, measured -- is stated in meters,
        so no squared unit is ever guessed (a cm scene once shipped 2500x)."""
        transform, shape = self._light("areaLight", intensity=1.0)
        cmds.setAttr(f"{transform}.scaleX", 5.0)
        cmds.setAttr(f"{transform}.scaleY", 4.0)
        # Pinned explicitly: with mtoa loaded a native areaLight ALSO carries
        # aiNormalize (default ON), and that is the other branch.
        self._set_attr(shape, "aiNormalize", 0, attr_type="bool")

        light = self._stated(transform)
        self.assertEqual(light["type"], "RectLight")
        self.assertIs(light["normalize"], False)
        self.assertAlmostEqual(light["intensity"], 1.0, places=6)
        self.assertAlmostEqual(light["width"], 0.10, places=6)
        self.assertAlmostEqual(light["height"], 0.08, places=6)

    def test_a_production_ceiling_fixture_does_not_bake_at_half_a_gigawatt(self):
        """Regression, pinned to the rig that produced a fully saturated lightmap.

        ROOM_ENV (2026-08-29): four ``areaLight`` fixtures, ``aiNormalize`` off,
        intensity 100, transform scale 179.15872 x 29.967792 in a CENTIMETER scene --
        a 3.58 m x 0.60 m luminaire. The old path shipped 5.37e8 W per fixture and
        every atlas came back pinned at the half-float ceiling. Stated, the fixture
        is its radiance and its plate in meters.
        """
        transform, shape = self._light("areaLight", intensity=100.0)
        cmds.setAttr(f"{transform}.scaleX", 179.15872)
        cmds.setAttr(f"{transform}.scaleY", 29.967792)
        self._set_attr(shape, "aiNormalize", 0, attr_type="bool")

        light = self._stated(transform)
        self.assertAlmostEqual(light["intensity"], 100.0, places=6)
        self.assertAlmostEqual(light["width"], 3.5831744, places=6)
        self.assertAlmostEqual(light["height"], 0.59935584, places=6)
        for value in light.values():
            if isinstance(value, (int, float)):
                self.assertLess(
                    abs(value),
                    1e6,
                    f"a light statement carries {value!r}: no value in it is "
                    "legitimately that large",
                )

    def test_a_normalized_area_light_keeps_its_power_under_scale(self):
        """``aiNormalize`` on: the table's factor, whatever the plate's size."""
        transform, shape = self._light("areaLight", intensity=1.0)
        cmds.setAttr(f"{transform}.scaleX", 5.0)
        cmds.setAttr(f"{transform}.scaleY", 4.0)
        self._set_attr(shape, "aiNormalize", 1, attr_type="bool")

        light = self._stated(transform)
        self.assertIs(light["normalize"], True)
        self.assertAlmostEqual(light["intensity"], 1e-4, places=10)

    def test_a_hidden_light_is_recorded_as_hidden_not_dropped(self):
        """The reader honors the scope it is given; the BAKE owns the bake's rule.

        Visibility is INHERITED, so a light whose own flag is on is still off under a
        hidden group -- the exact shape that cost a production room a full bake. A
        scene transfer reads these same entries and must keep the light (the artist
        may have hidden it only to clear the viewport), so the reader tags it; the
        bake sends it as the scene has it, and Blender's baker switches it on only
        with Include Hidden Lights (``LightmapBaker.include_hidden_lights``).
        """
        transform, _shape = self._light("pointLight", intensity=100.0)
        group = cmds.group(transform, name="bb_hidden_rig")
        cmds.setAttr(f"{group}.visibility", 0)
        # Re-resolve: grouping REPARENTED the light, so its old path is stale.
        transform = cmds.listRelatives(group, children=True, fullPath=True)[0]

        entries = self.lights([group])
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0]["hidden"], True)
        self.assertEqual(entries[0]["path"], ["bb_hidden_rig", transform.rsplit("|", 1)[-1]])
        # ...and the bake sends it as it is, hidden: the scene says so.
        asked = self.bridge.params_defaults()
        shape = cmds.listRelatives(transform, shapes=True, fullPath=True)[0]
        self.assertIn(shape, BlenderLightmapBake(self.bridge)._beside([], asked))

    def test_a_zero_intensity_light_is_recorded_as_hidden_not_dropped(self):
        transform, _shape = self._light("pointLight", intensity=0.0)
        entries = self.lights([transform])
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["hidden"])

    def test_a_contributing_light_carries_no_hidden_key_at_all(self):
        """An absent key means "contributes", so the common case adds nothing."""
        transform, _shape = self._light("pointLight", intensity=3.0)
        record = self._record(transform)
        self.assertNotIn("hidden", record)

    def test_a_decay_crosses_by_its_own_name_without_a_warning(self):
        """Arnold renders every light inverse-square whatever ``decayRate`` says,
        so a decay is Maya's own setting: it stays on the node by its own name where it is
        not the one every light is written with (``MaLights.WRITTEN``), and no
        crossing warns about it."""
        transform, shape = self._light("pointLight", intensity=100.0)
        reading = self.reading([transform])
        with self.assertNoLogs(reading.logger, level="WARNING"):
            light = reading.lights()[0]["light"]
        self.assertNotIn("attrs", light)
        self.assertEqual(self._own(transform)["decayRate"], "No Decay")
        cmds.setAttr(f"{shape}.decayRate", 2)
        self.assertNotIn("decayRate", self._own(transform))

    def test_a_lit_visible_light_still_crosses(self):
        """The guard must never stand between a working rig and its bake."""
        transform, _shape = self._light("pointLight", intensity=3.0)
        record = self._record(transform)
        self.assertIsNotNone(record)
        self.assertAlmostEqual(record["light"]["intensity"], 3.0 * 4e-4)

    def test_a_shadowless_light_says_so(self):
        """Arnold casts unless ``aiCastShadows`` is off (Maya's depth-map and
        raytrace flags are its own renderer's): the statement's ``shadow:enable``."""
        transform, shape = self._light("pointLight", intensity=1.0)
        self.assertNotIn("shadow:enable", self._stated(transform))
        self._set_attr(shape, "aiCastShadows", 0, attr_type="bool")
        self.assertIs(self._stated(transform)["shadow:enable"], False)


class TestBridgeSceneLighting(MayaTkTestCase):
    """The bake's lights: the Lightmap Baker panels' three switches, same meaning.

    * ``INCLUDE_SCENE_LIGHTS`` (on): every scene light crosses, one outside the
      send on a null of its own at its world matrix -- exporting the light's own
      transform would ship its ancestors' geometry too (probed) -- gone again once
      the payload is written. Off: only the lights inside the send (the
      2026-08-09 behavior).
    * ``INCLUDE_HIDDEN_LIGHTS`` (off): a hidden light crosses as the scene has it,
      said hidden, and Blender's baker switches it on for the bake only when asked
      (``LightmapBaker.include_hidden_lights``, which ``make_baker`` passes it).

    The scene is written for real and read back as Blender reads it.
    """

    def setUp(self):
        super().setUp()
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")
        self.tmp = self.enterContext(
            ptk.TempArtifacts("bb_scene_lights", policy="scoped")
        ).dir_path()

    @staticmethod
    def _light(name, parent=None, at=(0.0, 0.0, 0.0), intensity=2.0):
        transform = cmds.listRelatives(
            cmds.pointLight(name=name, intensity=intensity), parent=True, fullPath=True
        )[0]
        if parent:
            transform = cmds.parent(transform, parent)[0]
        transform = cmds.ls(transform, long=True)[0]
        cmds.xform(transform, worldSpace=True, translation=at)
        return transform

    def _send(self, objects, template=None, **params):
        """What ``_produce`` sends: ``(the lights the file states, sent)``, *sent*
        each node of the file and its place in the world."""
        path = os.path.join(self.tmp, f"send{len(os.listdir(self.tmp))}.ma")
        request = ptk.HandoffRequest(
            template=template or BlenderLightmapBake.TEMPLATE,
            params=dict(params, LIGHTMAP_DIR=self.tmp),
            extras={"payload_path": path},
        )
        self.assertTrue(self.bridge._tool(request).produce(objects, request))
        reading = ptk.MaReading(path)
        sent = {
            reading._path(way): [round(v, 4) for v in reading.scene.world(reading._node(way))[12:15]]
            for way in reading.ways
        }
        return {entry["path"][-1]: entry for entry in reading.lights()}, sent

    def _module(self):
        group = cmds.group(empty=True, name="bbsl_module")
        cmds.parent(cmds.polyCube(name="bbsl_floor")[0], group)
        return cmds.ls(group, long=True)[0]

    def test_the_switches_have_rows_and_defaults(self):
        self.assertIs(BlenderBridge().params_defaults()["INCLUDE_SCENE_LIGHTS"], True)
        self.assertIs(BlenderBridge().params_defaults()["INCLUDE_HIDDEN_LIGHTS"], False)
        bake = params.Parameters.referenced_keys(
            (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        )
        keys = list(params.PARAMS)
        for key in ("INCLUDE_SCENE_LIGHTS", "INCLUDE_HIDDEN_LIGHTS"):
            self.assertIn(key, bake, f"{key} is not shown with the bake")
        # In the panel's order: Include Scene Lighting, the HDRI, Hidden Lights.
        self.assertEqual(
            keys.index("INCLUDE_ENVIRONMENT") - 1, keys.index("INCLUDE_SCENE_LIGHTS")
        )
        self.assertEqual(
            keys.index("INCLUDE_ENVIRONMENT") + 1, keys.index("INCLUDE_HIDDEN_LIGHTS")
        )

    def test_every_scene_light_crosses_where_it_is_and_nothing_else_there(self):
        """One outside the send comes under what carries it, less its geometry: a lamp's
        own mesh, and what hangs under the light, would bake as targets."""
        module = self._module()
        lamp = cmds.polyCube(name="bbsl_lamp", constructionHistory=False)[0]
        cmds.setAttr(f"{lamp}.rotateY", 30)
        outside = self._light("bbsl_out", parent=lamp, at=(120.0, 50.0, -30.0))
        cmds.parent(cmds.polyCube(name="bbsl_shade", constructionHistory=False)[0], outside)
        before = set(cmds.ls(long=True))

        lights, sent = self._send([module])

        self.assertEqual(lights["bbsl_out"]["path"], ["bbsl_lamp", "bbsl_out"])
        self.assertNotIn("hidden", lights["bbsl_out"])
        self.assertEqual(sent["|bbsl_lamp|bbsl_out"], [120.0, 50.0, -30.0])
        self.assertEqual(set(sent), {"|bbsl_module", "|bbsl_module|bbsl_floor", "|bbsl_lamp", "|bbsl_lamp|bbsl_out"})
        text = Path(self.tmp, "send0.ma").read_text(encoding="utf-8")
        self.assertEqual(text.count("createNode mesh"), 1, "the floor's alone")
        self.assertEqual(set(cmds.ls(long=True)), before, "the scene is as it was")

    def test_with_the_master_off_only_the_sends_lights_cross(self):
        module = self._module()
        self._light("bbsl_in", parent=module, at=(0.0, 100.0, 0.0))
        self._light("bbsl_away", at=(500.0, 100.0, 0.0))
        lights, sent = self._send([module], INCLUDE_SCENE_LIGHTS=False)
        self.assertEqual(set(lights), {"bbsl_in"})
        self.assertEqual(set(sent), {module, f"{module}|bbsl_floor", f"{module}|bbsl_in"})

    def test_a_hidden_light_crosses_as_the_scene_has_it(self):
        """Hidden and dark lights cross as the scene has them, each said hidden, where
        they are; whether the bake switches one on is Blender's baker's, as asked."""
        module = self._module()
        hidden = self._light("bbsl_hid", parent=module, at=(10.0, 200.0, 5.0))
        cmds.setAttr(f"{hidden}.visibility", False)
        self._light("bbsl_zero", parent=module, intensity=0.0)

        for asked in (False, True):
            lights, sent = self._send([module], INCLUDE_HIDDEN_LIGHTS=asked)
            self.assertEqual(set(lights), {"bbsl_hid", "bbsl_zero"})
            self.assertTrue(all(entry["hidden"] for entry in lights.values()))
            self.assertEqual(sent[f"{module}|bbsl_hid"], [10.0, 200.0, 5.0])
        self.assertFalse(cmds.getAttr(f"{hidden}.visibility"), "Maya is untouched")

    def test_a_plain_send_carries_the_send_alone(self):
        """The switches are the bake's: a send to Blender is authored content."""
        module = self._module()
        self._light("bbsl_elsewhere", at=(0.0, 300.0, 0.0))
        lights, sent = self._send([module], template="import")
        self.assertEqual(lights, {})
        self.assertEqual(set(sent), {module, f"{module}|bbsl_floor"})

    def test_the_blender_baker_renders_what_crossed(self):
        """The child's baker is pinned to every light and the world, and switches the
        hidden ones on as asked: the Maya side chose what crossed, and a saved preset of
        the same name must not switch off a lamp on a null of its own (it sits under no
        baked mesh) nor detach the world the template built."""
        import ast
        import sys

        source = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        node = next(
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef) and n.name == "make_baker"
        )
        code = compile(ast.Module([node], type_ignores=[]), "template", "exec")
        asked = {}

        class _Baker:
            resolution = samples = bounces = 1
            denoise = adaptive = beside_textures = False
            device = "CPU"

            @classmethod
            def from_preset(cls, name, **kwargs):
                asked.update(kwargs)
                return cls()

        module = types.ModuleType("lightmap_baker")
        module.LightmapBaker = _Baker
        namespace = {
            "LIGHTMAP_RESOLUTION": 0,
            "LIGHTMAP_SAMPLES": 0,
            "LIGHTMAP_BOUNCES": -1,
            "LIGHTMAP_QUALITY": "mobile",
            "LIGHTMAP_DENOISE": True,
            "LIGHTMAP_ADAPTIVE": True,
            "LIGHTMAP_BESIDE_TEXTURES": False,
            "LIGHTMAP_REFLECTION_PROBE": False,
            "LIGHTMAP_DEVICE": "AUTO",
        }
        exec(code, namespace)
        for hidden in (False, True):
            namespace["INCLUDE_HIDDEN_LIGHTS"] = hidden
            with mock.patch.dict(
                sys.modules,
                {"blendertk.light_utils.lightmap_baker.lightmap_baker": module},
            ):
                namespace["make_baker"]()
            self.assertEqual(
                (
                    asked.get("include_scene_lights"),
                    asked.get("include_environment"),
                    asked.get("include_hidden_lights"),
                ),
                (True, True, hidden),
            )
        # The row's own value reaches the baker's switch (Added: 2026-10-17).
        self.assertIs(asked.get("reflection_probe"), False)

    def test_a_bake_leaves_the_undo_queue_as_it_was(self):
        module = self._module()
        self._light("bbsl_undo", at=(0.0, 300.0, 0.0))
        cmds.flushUndo()
        cmds.undoInfo(state=True)
        cmds.polyCube(name="bbsl_last_edit")
        self._send([module])
        self.assertTrue(cmds.objExists("bbsl_last_edit"))
        cmds.undo()
        self.assertFalse(
            cmds.objExists("bbsl_last_edit"), "one undo takes the artist's own edit"
        )


class TestBridgeSkyDomeWorld(_SentCase):
    """The scene's sky dome, sent beside the bake and read off the file as its world
    (``ptk.MaReading.world``): each measured truth of the live scene, held to the read.

    An Arnold scene lit by a dome (the common IBL setup) baked black unless
    Environment HDRI was set by hand: a dome is not a light OBJECT in Blender, it
    is the world, and nothing carried it.
    """

    _set_attr = staticmethod(TestBridgeLightManifest._set_attr)
    _light = staticmethod(TestBridgeLightManifest._light)

    def setUp(self):
        super().setUp()
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")

    def _dome(self, **attrs):
        """A sky dome with *attrs* on its shape -- mtoa's node, so skipped without it."""
        try:
            cmds.loadPlugin("mtoa", quiet=True)
        except RuntimeError as error:
            self.skipTest(f"mtoa is not loadable here: {error}")
        return self._light("aiSkyDomeLight", **attrs)

    def _image(self):
        """A file that exists, for a dome to read (the send checks it is there)."""
        fd, path = tempfile.mkstemp(suffix=".exr", prefix="bb_sky_")
        os.close(fd)
        self.addCleanup(Path(path).unlink, missing_ok=True)
        return path

    def _textured(self, shape, path):
        texture = cmds.shadingNode("file", asTexture=True)
        cmds.setAttr(f"{texture}.fileTextureName", path, type="string")
        cmds.connectAttr(f"{texture}.outColor", f"{shape}.color", force=True)

    def _world(self, transform):
        """``(world, notices)``: what the file the dome is saved to states of it."""
        reading = self.reading([transform])
        return reading.world() or None, reading.notices

    def test_a_textured_dome_travels_as_the_world(self):
        """The image, the level Arnold renders it at, and where its center faces.

        Strength is ``intensity * 2**aiExposure``: a world is radiance on both
        sides, so it maps 1:1 with no wattage anchor. Measured with kick against
        a u-ramp: a latlong dome's image center (u = 0.5) faces its local +Z, so a
        30 degree turn faces it at (sin 30, 0, cos 30) -- sent in Maya axes, like
        a light's aim, for the side that knows Blender's panorama to convert.
        """
        transform, shape = self._dome(intensity=2.0)
        self._set_attr(shape, "aiExposure", 1.0)
        image = self._image()
        self._textured(shape, image)
        cmds.setAttr(f"{transform}.rotateY", 30.0)

        world, notices = self._world(transform)
        self.assertEqual(notices, [])
        self.assertEqual(world["name"], transform.rsplit("|", 1)[-1])
        self.assertEqual(os.path.normcase(os.path.normpath(world["hdri"])), os.path.normcase(os.path.normpath(image)))
        self.assertNotIn("color", world)
        self.assertAlmostEqual(world["strength"], 4.0, places=6)
        turn = math.radians(30.0)
        self.assertEqual(
            [round(v, 6) for v in world["center"]],
            [round(math.sin(turn), 6), 0.0, round(math.cos(turn), 6)],
        )
        self.assertEqual(world["axis_up"], "Y")

    def test_an_untextured_dome_travels_as_its_colour(self):
        transform, shape = self._dome(intensity=0.5)
        cmds.setAttr(f"{shape}.color", 0.2, 0.3, 0.4, type="double3")
        world, _notices = self._world(transform)
        self.assertNotIn("hdri", world)
        # In linear Rec.709, as every light's: the scene states it in its own rendering space.
        space = cmds.colorManagementPrefs(query=True, renderingSpaceName=True)
        color = [float(c) for c in ptk.ImgUtils.convert_scene_linear((0.2, 0.3, 0.4), space, "scene-linear Rec.709-sRGB")]
        self.assertEqual([round(c, 6) for c in world["color"]], [round(c, 6) for c in color])
        self.assertAlmostEqual(world["strength"], 0.5, places=6)

    def test_a_dome_no_world_can_reproduce_is_named_and_not_read(self):
        """Not a latlong, or an image that is not there; a hidden one reads as hidden.

        A mirrored-ball or angular panorama has no equirect reading, and a missing
        image would raise on the far side minutes into the bake -- so each is
        said, for the bake to say again on this side. A hidden dome is the scene's
        word, read as it is: the bake lights by it only with Include Hidden Lights.
        """
        transform, shape = self._dome()
        cmds.setAttr(f"{transform}.visibility", 0)
        world, notices = self._world(transform)
        self.assertIs(world["hidden"], True)
        self.assertEqual(notices, [])
        cmds.setAttr(f"{transform}.visibility", 1)
        cmds.setAttr(f"{shape}.format", 0)  # mirrored_ball
        world, notices = self._world(transform)
        self.assertIsNone(world)
        self.assertIn("latlong", notices[0])
        cmds.setAttr(f"{shape}.format", 2)  # latlong
        self._textured(shape, "X:/nowhere/sky.exr")
        world, notices = self._world(transform)
        self.assertIsNone(world)
        self.assertIn("sky.exr", notices[0])

    def test_a_dome_tilted_off_its_up_axis_is_warned(self):
        """Only a turn about the up axis reaches the bake: the record says where
        the image's center faces. A roll about that direction leaves it level --
        at rotateZ 30 the center still faces (0, 0, 1) -- while Arnold renders
        the horizon tilted, so the tilt is read off the dome's UP axis: a roll,
        a pitch or an upside-down dome is warned, a turn is not (2026-09-15)."""
        transform, _shape = self._dome(intensity=1.0)
        for attr, angle in (("rotateZ", 30.0), ("rotateX", 30.0), ("rotateX", 180.0)):
            cmds.xform(transform, rotation=(0.0, 0.0, 0.0))
            cmds.setAttr(f"{transform}.{attr}", angle)
            world, notices = self._world(transform)
            self.assertIsNotNone(world)
            self.assertIn("tilted", "\n".join(notices), (attr, angle))
        cmds.xform(transform, rotation=(0.0, 75.0, 0.0))
        world, notices = self._world(transform)
        self.assertIsNotNone(world)
        self.assertEqual(notices, [])

    def test_a_z_up_scene_states_its_world_with_its_up_axis(self):
        """REGRESSION (2026-12-05 review): ``center`` is a world direction in
        the scene's axes, but ``axis_up`` was always ``Y`` and the tilt was read
        off world Y. In a Z-up scene a dome turned upright (its image's up, its
        local Y, on world Z) is level and says so."""
        self.addCleanup(cmds.upAxis, axis="y")
        cmds.upAxis(axis="z")
        transform, _shape = self._dome(intensity=1.0)
        cmds.setAttr(f"{transform}.rotateX", 90.0)
        world, notices = self._world(transform)
        self.assertEqual(notices, [])
        self.assertEqual(world["axis_up"], "Z")
        for got, want in zip(world["center"], (0.0, -1.0, 0.0)):
            self.assertAlmostEqual(got, want, places=5)
        cmds.setAttr(f"{transform}.rotateX", 0.0)  # its image's up lies on world Y
        _world, notices = self._world(transform)
        self.assertIn("tilted", "\n".join(notices))

    def test_only_the_bake_sends_the_dome_and_only_when_asked(self):
        """A plain send carries what is sent, and a dome outside it stays home; the
        bake sends it beside the meshes, read there as the scene's world, unless its
        Include Environment row is off -- the Arnold baker's own toggle, same meaning."""
        cube = cmds.polyCube(name="bb_world_send")[0]
        self._dome(intensity=1.0)

        def world(template, **params):
            path = os.path.join(self.tmp, f"{template}.ma")
            request = ptk.HandoffRequest(template=template, params={"LIGHTMAP_DIR": self.tmp, **params}, extras={"payload_path": path})
            self.assertTrue(self.bridge._tool(request).produce([cube], request))
            return ptk.MaReading(path, animation=False).world() or None

        bake = BlenderLightmapBake.TEMPLATE
        self.assertIsNone(world("import"))
        self.assertAlmostEqual(world(bake)["strength"], 1.0, places=6)
        self.assertIsNone(world(bake, INCLUDE_ENVIRONMENT=False))

    def test_an_emissive_map_lights_the_bake_at_arnolds_weight(self):
        """``ArnoldBridge`` wires an emissive map at emission 1, so Maya's own
        Lightmap Baker lights the room with the map as authored; the bridge's
        Cycles bake at 2.0 lit it with twice that.
        Added: 2026-10-01
        """
        self.assertEqual(BlenderLightmapBake.DEFAULTS["EMISSION_STRENGTH"], 1.0)

    def test_the_bake_template_lights_its_world_through_the_applier(self):
        """The precedence -- explicit HDRI, the dome, ambient -- lives in ONE place,
        blendertk's ``MayaSceneImport.apply_world`` (tested there in Blender), so
        the template calls it rather than set the world itself. The template only
        ever runs inside Blender, so ``light_scene`` runs here on stand-ins."""
        source = (_TEMPLATE_DIR / f"{BlenderLightmapBake.TEMPLATE}.py").read_text(
            encoding="utf-8"
        )
        light_scene = next(
            node
            for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef) and node.name == "light_scene"
        )
        code = compile(ast.Module([light_scene], type_ignores=[]), "template", "exec")
        worlds = []

        def set_world_environment(hdri=None, strength=1.0, color=None):
            worlds.append((hdri, strength))
            return f"{hdri} @ {strength}"

        light_utils = types.ModuleType("light_utils")
        light_utils.LightUtils = types.SimpleNamespace(
            set_world_environment=set_world_environment,
            set_emission_strength=lambda strength: [],
        )

        said = {"name": "Sky"}

        def run(scene_import, hdri, **switches):
            namespace = {
                "os": os,
                "bpy": types.SimpleNamespace(data=types.SimpleNamespace(objects=[])),
                "PAYLOAD": "C:/bake/scene.ma",
                "SCENE": {"nodes": {}, "notices": [], "world": said},
                "ENVIRONMENT_HDR": hdri,
                "WORLD_STRENGTH": 2.0,
                "EMISSION_STRENGTH": 1.0,
                "SCENE_LIGHT_STRENGTH": 1.0,
                "INCLUDE_LIGHTS": False,
                "INCLUDE_SCENE_LIGHTS": True,
                "INCLUDE_ENVIRONMENT": True,
                "INCLUDE_HIDDEN_LIGHTS": False,
                "rebuild_scene_lights": lambda: None,
                "emissive_material_count": lambda: 0,
                "payload_manifest": lambda: {},
                **switches,
            }
            exec(code, namespace)
            importer = types.ModuleType("scene_import")
            importer.MayaSceneImport = scene_import
            modules = {
                "blendertk.env_utils.maya_bridge._scene_import": importer,
                "blendertk.light_utils._light_utils": light_utils,
            }
            baker = types.SimpleNamespace(_bake_lights=lambda: types.SimpleNamespace(hidden=[]))
            with mock.patch.dict(sys.modules, modules):
                return namespace["light_scene"](baker)

        class Applier:
            @staticmethod
            def apply_world(manifest, hdri="", strength=1.0, include_hidden=False):
                worlds.append((manifest, hdri, strength, include_hidden))
                return {"description": "dome", "hdri": "", "sky_dome": "Sky (sky.exr)"}

        report = run(Applier, "")
        self.assertEqual(worlds.pop(), (said, "", 2.0, False))
        self.assertEqual((report["hdri"], report["sky_dome"]), ("", "Sky (sky.exr)"))
        self.assertFalse(report["warnings"], "the dome lights the bake")
        # Include Environment off: the applier is handed no dome; Include Hidden Lights
        # reaches it, for a dome the scene hides.
        run(Applier, "", INCLUDE_ENVIRONMENT=False, INCLUDE_HIDDEN_LIGHTS=True)
        self.assertEqual(worlds.pop(), (None, "", 2.0, True))

        class NoWorld:  # what the applier answers with no HDRI and no dome
            @staticmethod
            def apply_world(manifest, hdri="", strength=1.0, include_hidden=False):
                return {"description": "ambient", "hdri": "", "sky_dome": ""}

        report = run(NoWorld, "")
        # Nothing lights the world, so it goes black -- as Arnold renders it --
        # rather than keeping the flat ambient Maya's own baker never sees.
        self.assertEqual(worlds[-1], (None, 0.0))
        self.assertEqual((report["hdri"], report["sky_dome"]), ("", ""))
        self.assertIn("BLACK", " ".join(report["warnings"]))
        # A dome the scene hides lights no world, and the bake says which.
        said["hidden"] = True
        self.assertIn("Sky dome Sky is hidden", " ".join(run(NoWorld, "")["warnings"]))


class TestBridgeBakeableScope(MayaTkTestCase):
    """``_bakeable`` -- what the LIGHTMAP leg actually sends.

    A hidden mesh ships no geometry: probed Maya 2025 -> FBX -> glTF, a mesh
    hidden by its own flag or by an ancestor arrives in the GLB as a bare node
    with the mesh dropped. Baking one spends an export, a Blender import, a
    Cycles bake and a share of the atlas producing a map with nothing left to
    bind it to.
    """

    def setUp(self):
        super().setUp()
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")

    @staticmethod
    def _cube(name, visible=True):
        transform = cmds.ls(cmds.polyCube(name=name)[0], long=True)[0]
        cmds.setAttr(f"{transform}.visibility", visible)
        return transform

    def _names(self, kept):
        return sorted(str(o).rsplit("|", 1)[-1] for o in kept)

    def test_a_hidden_mesh_is_not_sent_to_the_bake(self):
        visible = self._cube("vis_cube")
        hidden = self._cube("hid_cube", visible=False)

        self.assertEqual(
            self._names(BlenderLightmapBake(self.bridge)._bakeable([visible, hidden])), ["vis_cube"]
        )

    def test_visibility_is_inherited_so_a_hidden_group_takes_its_children(self):
        """The production case: the room's spare geometry sits under a hidden group,
        each child's own visibility flag still reading True."""
        child = self._cube("inh_cube")
        group = cmds.ls(cmds.group(child, name="hidden_grp"), long=True)[0]
        cmds.setAttr(f"{group}.visibility", False)
        child = cmds.listRelatives(group, children=True, fullPath=True)[0]
        self.assertTrue(cmds.getAttr(f"{child}.visibility"))

        self.assertEqual(BlenderLightmapBake(self.bridge)._bakeable([child]), [])

    def test_a_mesh_hidden_only_by_its_display_layer_is_still_baked(self):
        """Maya's FBX exporter writes a layer-hidden mesh with full vertex data
        and no trace of the layer (measured), so it ships -- and has to come
        back lit. Arnold renders none of it, which is Maya's own baker's reason
        to leave it out (``DisplayUtils.is_visible``), not this gate's."""
        cube = self._cube("layer_cube")
        layer = cmds.createDisplayLayer([cube], name="bb_hidden_lyr", noRecurse=True)
        cmds.setAttr(f"{layer}.visibility", False)

        self.assertEqual(self._names(BlenderLightmapBake(self.bridge)._bakeable([cube])), ["layer_cube"])

    def test_a_non_mesh_passes_through_however_it_is_hidden(self):
        """Lights are gated separately and for a different reason (their own
        contribution), and a locator or empty group is not this gate's business."""
        light = cmds.ls(cmds.shadingNode("pointLight", asLight=True), long=True)[0]
        cmds.setAttr(f"{light}.visibility", False)
        locator = cmds.ls(cmds.spaceLocator(name="loc")[0], long=True)[0]
        cmds.setAttr(f"{locator}.visibility", False)

        self.assertEqual(
            self._names(BlenderLightmapBake(self.bridge)._bakeable([light, locator])),
            ["loc", light.rsplit("|", 1)[-1]],
        )

    def test_only_the_lightmap_leg_drops_hidden_geometry(self):
        """A plain send-to-Blender carries hidden meshes on purpose -- the artist
        may be going there to work on exactly that object."""
        hidden = self._cube("hid_cube", visible=False)
        request = ptk.HandoffRequest(template="import", params={})
        with mock.patch("mayatk.MaSaving.save", return_value=[]) as m_save:
            self.bridge._tool(request).produce([hidden], request)

        self.assertEqual(self._names(m_save.call_args.args[0]), ["hid_cube"])


class TestAReturnedObjectThatWasNotSent(MayaTkTestCase):
    """The return leg wires what its run sent, and names what it did not."""

    def test_is_named_and_left_alone(self):
        sent = cmds.ls(cmds.group(cmds.polyCube(name="wheel")[0], name="a"), long=True)
        other = cmds.ls(cmds.group(cmds.polyCube(name="wheel")[0], name="b"), long=True)[0]
        with tempfile.TemporaryDirectory() as tmp:
            manifest = os.path.join(tmp, "other.lightmaps.json")
            Path(manifest).write_text(
                json.dumps(
                    {
                        "version": ptk.LightmapReturn.VERSION,
                        "meshes": {},
                        "objects": {
                            "wheel_1": {"map": "missing.exr", "mesh": "m", "node": f"{other}|wheel"},
                            "made_there": {"map": "missing.exr", "mesh": "m", "node": None},
                        },
                    }
                ),
                encoding="utf-8",
            )
            bridge = BlenderBridge()  # its logger does not propagate: capture it directly
            with self.assertLogs(bridge.logger, level="WARNING") as captured:
                self.assertEqual(BlenderLightmapBake(bridge).reassemble(manifest, sent), {})
        text = "\n".join(captured.output)
        self.assertIn("2 baked object(s) unmatched", text)
        for name in ("wheel_1", "made_there"):
            self.assertIn(name, text)


class TestBridgeLightingReport(unittest.TestCase):
    """The lighting summary names every source that lit the bake, emissives included."""

    def test_emissive_materials_count_as_a_light_source(self):
        """A fixture-lit room sends no light object and no HDRI, yet bakes lit.

        Measured on a production office: four emissive fixture materials, no lights
        sent, WORLD_STRENGTH 0 -- lit maps, and a summary that said NONE.
        """
        bridge = BlenderBridge()
        with self.assertLogs(bridge.logger, level="INFO") as captured:
            BlenderLightmapBake(bridge)._report_bake_lighting({"emissive_materials": 4, "warnings": []})
        text = " ".join(captured.output)
        self.assertIn("4 emissive material(s)", text)
        self.assertNotIn("NONE", text)

    def test_nothing_lit_is_still_reported_as_none(self):
        bridge = BlenderBridge()
        with self.assertLogs(bridge.logger, level="INFO") as captured:
            BlenderLightmapBake(bridge)._report_bake_lighting(
                {"emissive_materials": 0, "imported_lights": 0}
            )
        self.assertIn("NONE", " ".join(captured.output))

    def test_a_sky_dome_that_lit_the_world_is_named(self):
        bridge = BlenderBridge()
        with self.assertLogs(bridge.logger, level="INFO") as captured:
            BlenderLightmapBake(bridge)._report_bake_lighting(
                {"sky_dome": "skydome (sky.exr)", "imported_lights": 0}
            )
        text = " ".join(captured.output)
        self.assertIn("sky dome skydome (sky.exr)", text)
        self.assertNotIn("NONE", text)


class TestTheSendTemplatesInMaya(MayaTkTestCase):
    """blendertk's templates that run in a Maya, and mayatk's own bake, run in this one.

    They must land a payload in a Maya with no mayatk too, so they cannot be held by
    an import. This lives in mayatk's suite because only here are both halves present:
    real ``maya.cmds`` to run them, and the sibling blendertk checkout to read.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.templates = (
            _TEMPLATE_DIR.parents[4]
            / "blendertk"
            / "blendertk"
            / "env_utils"
            / "maya_bridge"
            / "templates"
        )

    def setUp(self):
        super().setUp()
        self._time_unit = cmds.currentUnit(query=True, time=True)

    def tearDown(self):
        cmds.currentUnit(time=self._time_unit)
        super().tearDown()  # restores the session-global FBX export hook

    @staticmethod
    def _template_source(path):
        """A template's text as it stands, its per-run values still to be filled in,
        with the landing it shares where it names it (``MayaBridge.render_context``)."""
        text = path.read_text(encoding="utf-8")
        landing = path.with_name("_landing.py")
        return text.replace("__LANDING__", landing.read_text(encoding="utf-8")) if landing.is_file() else text

    def _template_namespace(self, filename, *names):
        """The named top-level functions of a blendertk template (every one when none
        is named), compiled together; returns their namespace.

        Text-level, because the module must NOT be imported: that is the contract
        under test, and a template is not even importable until it is rendered
        (``INCLUDE_ANIMATION = __INCLUDE_ANIMATION__`` is a bare name, not a value).

        The functions' module-level dependencies come along -- the plain imports and
        every LITERAL top-level assignment (``_UNKEYED_DRIVERS`` and the like), which
        is what these functions actually close over. Unrendered placeholders are not
        literals, so they are skipped rather than crashing the prelude; code that
        reads one runs once the caller has set it in the namespace.
        """
        import ast

        path = self.templates / filename
        if not path.is_file():
            self.skipTest(f"sibling blendertk checkout missing: {path}")
        module = ast.parse(self._template_source(path))
        fns = [
            n
            for n in module.body
            if isinstance(n, ast.FunctionDef) and (not names or n.name in names)
        ]
        for name in names:
            self.assertIn(name, [fn.name for fn in fns], f"{filename} lost {name}()")
        prelude = []
        for node in module.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                prelude.append(node)
            elif isinstance(node, ast.Assign):
                try:
                    ast.literal_eval(node.value)
                except (ValueError, TypeError, SyntaxError):
                    continue  # a rendering placeholder, not a constant
                prelude.append(node)
        namespace = {}
        exec(
            compile(ast.Module(body=prelude + fns, type_ignores=[]), str(path), "exec"),
            namespace,
        )
        return namespace

    def _run_send_template(self, filename, **rendered):
        """Run blendertk send template *filename*'s ``main()`` in this Maya, the
        values *rendered* standing in for its placeholders. Every function is
        compiled (:meth:`_template_namespace`), not the module run: the module's
        last lines are the child's exit. ``maya.standalone.initialize`` is a no-op
        here, where the session is already up."""
        namespace = self._template_namespace(filename)
        # A value with no panel row is the bridge's default unless a test states it:
        # REDUCE_KEYS None, every key lands.
        namespace.update({"REDUCE_KEYS": None, **rendered})
        with mock.patch("maya.standalone.initialize", lambda **_kwargs: None):
            namespace["main"]()

    def _send_payloads(self, name):
        """``(store, payload)``: a temp store *name* and a ``.ma`` holding a cube under a
        group, with what Blender's side leaves in one: here, a clock at 30 frames a
        second, which the file itself states (its document restates nothing the file
        holds). The scene is new after."""
        store = ptk.TempArtifacts(name, policy="scoped")
        self.addCleanup(store.cleanup)
        payload = os.path.join(store.dir_path(), "sent.ma")
        cube = cmds.polyCube(name="crate", constructionHistory=False)[0]
        cmds.select(cmds.group(cube, name="grp"))
        cmds.currentUnit(time="ntsc")
        cmds.file(payload, exportSelected=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        said = ptk.HandoffManifest
        said.build(version=said.VERSION, scene={"fps": 30.0}).write(payload)
        return store, payload

    def test_the_send_templates_land_through_the_one_consumer(self):
        """blendertk's SEND templates -- ``import.py`` for the interactive send,
        ``_save_scene.py`` for save_as -- hand the payload to
        :meth:`BlenderSceneImport.import_payload`, the consumer the pull lands
        through, so a send gets all a pull gets: what the file has no place for
        lands from the document in it."""
        store, payload = self._send_payloads("mtk_send_template_landing")
        saved = os.path.join(store.dir_path(), "saved.ma")
        rendered = dict(
            SHADER_TYPE="standard_surface",
            CLEAR_SCENE=False,
            FRAME_VIEW=False,
            SOURCE_SCENE="C:/elsewhere/room.blend",
            OUT_FILE=saved,
            OUT_PART=os.path.join(store.dir_path(), "saved.part.ma"),
            # The file the user gets, which the save's media home is named after:
            # left as its token, it resolved a workspace from the working folder.
            ARTIFACT_FILE=saved,
        )
        for template in ("import.py", "_save_scene.py"):
            with self.subTest(template=template):
                cmds.file(new=True, force=True)
                cmds.currentUnit(time="film")
                sent = os.path.join(store.dir_path(), "sent_payload.ma")
                shutil.copy2(payload, sent)
                script = Path(sent).with_suffix(".py")
                script.write_text("# the rendered template", encoding="utf-8")
                self._run_send_template(template, PAYLOAD=sent, **rendered)
                self.assertTrue(cmds.objExists("|grp|crate"))
                self.assertEqual(cmds.currentUnit(query=True, time=True), "ntsc")
                # An interactive import is its payload's last reader; a save
                # is run by the sender, which removes it when the run ends.
                left = [template == "_save_scene.py"] * 2
                self.assertEqual([os.path.isfile(sent), script.is_file()], left)

    def test_a_save_that_dies_before_its_rename_leaves_no_scene(self):
        """blendertk's ``_save_scene.py`` saved straight to ``__OUT_FILE__``: a
        mayapy that died part way through its save left a non-empty file, the
        run counted as finished (the exit code is advisory), and the truncated
        scene replaced the user's. It saves to ``__OUT_PART__`` and renames last:
        a death before the rename leaves no scene. Added: 2026-12-09"""
        store, payload = self._send_payloads("mtk_save_dies_mid_save")
        saved = os.path.join(store.dir_path(), "saved.ma")
        part = os.path.join(store.dir_path(), "saved.part.ma")
        sent = os.path.join(store.dir_path(), "sent_payload.ma")
        shutil.copy2(payload, sent)
        replace = os.replace

        def _died(src, dst, *args, **kwargs):
            """The app dies at the save's last step; every other rename runs."""
            if os.path.normcase(os.path.abspath(src)) == os.path.normcase(part):
                raise SystemExit(3)
            return replace(src, dst, *args, **kwargs)

        with mock.patch("os.replace", _died), self.assertRaises(SystemExit):
            self._run_send_template(
                "_save_scene.py",
                SHADER_TYPE="standard_surface",
                PAYLOAD=sent,
                OUT_FILE=saved,
                OUT_PART=part,
                ARTIFACT_FILE=saved,
            )
        self.assertFalse(os.path.exists(saved), "a scene the save never finished")
        self.assertTrue(os.path.isfile(part), "the save wrote beside it")
        self._run_send_template(
            "_save_scene.py",
            SHADER_TYPE="standard_surface",
            PAYLOAD=sent,
            OUT_FILE=saved,
            OUT_PART=part,
            ARTIFACT_FILE=saved,
        )
        self.assertTrue(os.path.isfile(saved))
        self.assertFalse(os.path.exists(part), "renamed, not copied")

    @unittest.skipUnless(os.name == "nt", "a reader blocks no rename elsewhere")
    def test_a_save_over_a_scene_another_program_reads_waits_for_it(self):
        store, payload = self._send_payloads("mtk_save_waits")
        saved = os.path.join(store.dir_path(), "saved.ma")
        with open(saved, "w", encoding="ascii") as fh:
            fh.write("old")
        with _let_go_once_met(self, saved):
            self._run_send_template(
                "_save_scene.py",
                SHADER_TYPE="standard_surface",
                PAYLOAD=payload,
                OUT_FILE=saved,
                OUT_PART=os.path.join(store.dir_path(), "saved.part.ma"),
                ARTIFACT_FILE=saved,
            )
        with open(saved, encoding="ascii") as fh:
            self.assertTrue(fh.readline().startswith("//Maya ASCII"))

    def test_a_bake_that_dies_before_its_rename_leaves_no_artifact(self):
        """It wrote its artifact in place: a Maya that died part way through its save
        left a non-empty file, which the run counted as finished (the exit code is
        advisory) and the pull cached. It writes its part (``ScriptRunner.part_path``,
        ``__OUT_PART__``) and renames it last. Added: 2026-12-09"""
        from mayatk.env_utils.fbx_utils import FbxUtils

        store = ptk.TempArtifacts("mtk_conversion_dies", policy="scoped")
        self.addCleanup(store.cleanup)
        folder = store.dir_path()
        fbx = os.path.join(folder, "room.fbx")
        cube = cmds.polyCube(name="crate", constructionHistory=False)[0]
        FbxUtils.load_plugin()
        cmds.select(cube)
        cmds.file(fbx, exportSelected=True, type="FBX export", force=True)
        child = ptk.ScriptTemplate.child_path  # each path as the renderers spell it
        out = os.path.join(folder, "bake.ma")
        part = ptk.ScriptRunner.part_path(out)
        replace = os.replace

        def _died(src, dst, *args, **kwargs):
            """Maya dies at the write's last step; every other rename runs."""
            if os.path.normcase(os.path.abspath(src)) == os.path.normcase(part):
                raise SystemExit(3)
            return replace(src, dst, *args, **kwargs)

        # An absolute path joins as itself: mayatk's own template.
        namespace = self._template_namespace(_TEMPLATE_DIR / "_bake_scene.py")
        namespace.update(
            SRC_FILE=child(fbx),
            OUT_MA=child(out),
            OUT_PART=child(part),
            EXTRA_SYS_PATH=[],
            BAKE_INFO={},
            MEDIA_HOME="",
            PROJECT="",
            OPTIONS={"reduce_keys": None},
        )
        with mock.patch("os.replace", _died), mock.patch(
            "maya.standalone.initialize", lambda **_kwargs: None
        ), self.assertRaises(SystemExit):
            namespace["main"]()
        self.assertFalse(os.path.exists(out), "an artifact the write never finished")
        self.assertTrue(os.path.isfile(part), "the write went to its part")
        if os.name == "nt":  # a reader blocks no rename elsewhere
            with open(out, "wb") as fh:
                fh.write(b"old")
            with _let_go_once_met(self, out), mock.patch(
                "maya.standalone.initialize", lambda **_kwargs: None
            ):
                namespace["main"]()
            self.assertFalse(os.path.exists(part), "in place once the reader let go")

    def test_media_sent_beside_the_payload_goes_into_the_project(self):
        """An image stored only in the .blend is written out beside the payload:
        the import copies it to ``sourceimages/<sending scene>`` and the payload
        goes with the rest. With no project to take it, the scene reads it where
        it is, so all of the payload stays (2026-12-06: such an image never
        reached Maya at all)."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        store = ptk.TempArtifacts("mtk_send_template_media", policy="scoped")
        self.addCleanup(store.cleanup)
        project = store.dir_path()
        os.makedirs(os.path.join(project, "sourceimages"))
        for home, gone in ((os.path.join(project, "sourceimages", "room"), True), (None, False)):
            with self.subTest(home=home):
                cmds.file(new=True, force=True)
                sent = os.path.join(store.dir_path(), "sent.ma")
                media = os.path.join(os.path.splitext(sent)[0] + ".media", "0a1b")
                os.makedirs(media)
                image = os.path.join(media, "sign_Base_Color.png")
                ptk.ImgUtils.create_image("RGB", (4, 4), (200, 30, 30)).save(image)
                cube = cmds.polyCube(name="sign", constructionHistory=False)[0]
                shader = cmds.shadingNode("standardSurface", asShader=True, name="sign_MAT")
                group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="sign_MATSG")
                cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
                texture = cmds.shadingNode("file", asTexture=True, name="sign_color")
                cmds.setAttr(f"{texture}.fileTextureName", image, type="string")
                cmds.connectAttr(f"{texture}.outColor", f"{shader}.baseColor")
                cmds.sets(cube, forceElement=group)
                cmds.select(cube)
                cmds.file(sent, exportSelected=True, type="mayaAscii", force=True)
                cmds.file(new=True, force=True)
                ptk.HandoffManifest.build(version=ptk.HandoffManifest.VERSION).write(sent)
                with mock.patch.object(FbxUtils, "_source_media_dir", return_value=home):
                    self._run_send_template(
                        "import.py",
                        PAYLOAD=sent,
                        SHADER_TYPE="standard_surface",
                        CLEAR_SCENE=False,
                        FRAME_VIEW=False,
                        SOURCE_SCENE="C:/elsewhere/room.blend",
                    )
                read = [
                    os.path.normcase(os.path.normpath(cmds.getAttr(n + ".fileTextureName")))
                    for n in cmds.ls(type="file")
                ]
                expected = os.path.join(home, os.path.basename(image)) if gone else image
                self.assertEqual(read, [os.path.normcase(os.path.normpath(expected))])
                self.assertTrue(os.path.isfile(expected))
                self.assertEqual(os.path.exists(sent), not gone)
                self.assertEqual(os.path.exists(image), not gone)

    def test_the_send_templates_land_bare_without_mayatk(self):
        """Without mayatk in the receiving Maya a script imports the payload bare --
        each node as the file states it, what the document beside it says not landed --
        and returns the transforms, as the engine does."""
        _store, payload = self._send_payloads("mtk_send_template_bare")
        engine = "mayatk.env_utils.blender_bridge._scene_import"
        loaded = sys.modules.get(engine)
        landing = self._template_namespace("_landing.py")
        # None in sys.modules: the import raises ImportError, as on a Maya with no
        # mayatk. Only this entry is put back -- ``mock.patch.dict`` would also drop
        # every module imported meanwhile.
        sys.modules[engine] = None
        try:
            imported = landing["import_payload"](payload, "standard_surface", lambda: self.fail("no texture is read"))
        finally:
            if loaded is None:
                del sys.modules[engine]
            else:
                sys.modules[engine] = loaded
        self.assertEqual(sorted(n.rsplit("|", 1)[-1] for n in imported), ["crate", "grp"])
        self.assertEqual(cmds.ls(type="locator"), [])


class TestWhatTheManifestSaysOfANode(_SentCase):
    """What an Empty would not show: a group from a locator, and a drawn control."""

    def _tops(self):
        return [n for n in cmds.ls(assemblies=True, long=True) if not cmds.listRelatives(n, shapes=True, type="camera")]

    def test_a_group_and_a_locator_are_told_from_a_joint_and_a_mesh(self):
        """A namespaced group and locator (a referenced scene is the production norm)
        keep their namespace: Blender keeps the colon, so a stripped name was never
        found and every locator arrived a plain Empty. A shapeless JOINT is no group.
        """
        cmds.namespace(add="ref")
        cmds.group(empty=True, name="ref:grp")
        cmds.select(clear=True)
        cmds.spaceLocator(name="ref:loc")
        cmds.select(clear=True)
        cmds.joint(name="ref:jnt")
        cmds.select(clear=True)
        cmds.polyCube(name="ref:cube")

        got = self.told(self._tops(), "node_type")
        self.assertEqual(got.get("ref:grp"), "group")
        self.assertEqual(got.get("ref:loc"), "locator")
        self.assertNotIn("ref:jnt", got)  # a joint is not a group
        self.assertNotIn("grp", got)  # the namespace survives
        self.assertNotIn("ref:cube", got)  # a mesh describes itself

    def test_a_curve_control_lands_as_the_curves_it_draws(self):
        """A curve transform is a curve node of the file (a rig's control), whatever its
        domain or its number of shapes: it arrived as an Empty 1 cm across. Fixed:
        2026-12-14; read of the file alone since 2026-12-20."""
        cmds.namespace(add="ref")
        circle = cmds.circle(name="ref:ctrl", radius=5, normal=(0, 1, 0))[0]
        cmds.setAttr(circle + ".translate", 30, 4, -2)  # its reach is its own space's
        cmds.curve(name="square", degree=1, point=[(-1, 0, -1), (1, 0, -1), (1, 0, 1), (-1, 0, 1), (-1, 0, -1)])
        cmds.curve(name="guide", degree=1, point=[(10, 0, 0), (20, 0, 0)])  # off its origin
        cmds.polyCube(name="cube")
        cmds.group(empty=True, name="grp")

        # A domain whose last sample rounds past its end, where Maya refuses to
        # evaluate: the read raised, and the send lost its whole manifest, the
        # rig and the materials with it. Fixed: 2026-12-15
        end, spans = 29.416591353232008, 22
        self.assertGreater(end * (spans * 8) / (spans * 8), end)
        knots = [0.0] * 3 + [end * i / spans for i in range(1, spans)] + [end] * 3
        turns = [2 * math.pi * i / (spans + 2) for i in range(spans + 3)]
        cmds.curve(name="rounded", degree=3, knot=knots, point=[(3 * math.cos(a), 0, 3 * math.sin(a)) for a in turns])

        # A cube drawn edge by edge, as a Tube Rig's controls are: as a ball it
        # showed nothing of how it is turned. Fixed: 2026-12-16
        box = cmds.group(empty=True, name="box")
        corners = list(itertools.product((-1.5, 1.5), repeat=3))
        for a, b in itertools.combinations(corners, 2):
            if sum(x != y for x, y in zip(a, b)) == 1:
                edge = cmds.curve(degree=1, point=[a, b])
                cmds.parent(cmds.listRelatives(edge, shapes=True), box, shape=True, relative=True)
                cmds.delete(edge)

        reading = self.reading(self._tops())
        kinds = {reading.spell(node.path): node.kind for node in reading.nodes.nodes.values()}
        self.assertEqual(
            {name: kind for name, kind in kinds.items() if kind == "Curve"},
            {name: "Curve" for name in ("box", "guide", "ref:ctrl", "rounded", "square")},
        )
        self.assertEqual((kinds["cube"], kinds["grp"]), ("Mesh", "Null"))
        box = next(uid for uid, node in reading.nodes.nodes.items() if node.name == "box")
        self.assertEqual(len(reading.nodes.splines(box)), 12, "each edge a spline of the one curve object")


class TestTheFileASendSaves(_SentCase):
    """A send and a scene converted for someone else are one write (``_produce``):
    Maya's own file of the objects, which leaves no trace in the scene it reads."""

    def setUp(self):
        super().setUp()
        self.out = os.path.join(self.tmp, "out.ma")
        self.bridge = BlenderBridge(blender_path="C:/fake/blender.exe")

    def _namesakes(self):
        """Two groups of one name under two parents, a cube in each."""
        for side in ("left", "right"):
            cube = cmds.polyCube(name=f"{side}_cube")[0]
            group = cmds.group(cube, name=f"{side}_hose")
            cmds.group(group, name=side)
            cmds.rename(f"{side}|{side}_hose", "hose")
        return ["|left", "|right"]

    def test_two_of_one_name_are_told_apart_beside_the_scene_alone(self):
        """What is told of a node names it by its path where two share a name, as the
        file holds it: Blender, which holds each name once, numbers the second itself and
        is told which is which. The scene and its undo are as they were."""
        self._namesakes()
        cmds.select("|right|hose")
        cmds.undoInfo(state=True)
        cmds.group(empty=True, name="last_edit")
        cmds.select("|right|hose")
        cmds.file(modified=False)
        before = cmds.ls(type="transform", long=True)
        self.assertTrue(self.bridge.write_transfer(self.out))
        reading = ptk.MaReading(self.out)
        self.assertEqual(
            sorted(reading.spell(node.path) for node in reading.nodes.nodes.values() if node.name == "hose"),
            ["left|hose", "right|hose"],
        )
        self.assertEqual(cmds.ls(type="transform", long=True), before)
        self.assertEqual(cmds.ls(selection=True, long=True), ["|right|hose"])
        self.assertFalse(cmds.file(query=True, modified=True))
        cmds.undo()  # the second selection
        cmds.undo()
        self.assertFalse(cmds.objExists("last_edit"), "an undo takes back the artist's own last step")

    def test_what_it_writes_stands_alone(self):
        """No copy of the scene it was taken from rides along, and no word of what to
        bring back."""
        self._namesakes()
        self.assertTrue(self.bridge.write_transfer(self.out))
        self.assertNotIn("native", ptk.MaReading(self.out).manifest())

    def test_a_write_that_fails_leaves_the_scene_and_no_file(self):
        self._namesakes()
        before = cmds.ls(type="transform", long=True)
        with mock.patch.object(MaSaving, "_export", side_effect=RuntimeError("disk full")):
            with self.assertLogs(self.bridge.logger, "ERROR") as said:
                self.assertIsNone(self.bridge.write_transfer(self.out))
        self.assertIn("disk full", " ".join(said.output))
        self.assertEqual(cmds.ls(type="transform", long=True), before)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_selected_camera_crosses(self):
        camera = cmds.camera(name="shot_cam")[0]
        self.assertTrue(self.bridge.write_transfer(self.out, [camera]))
        self.assertIn(f"|{camera}", [node.path for node in ptk.MaReading(self.out).nodes.nodes.values()])

    def test_animation_crosses_only_where_something_reads_time(self):
        """A rig with no animation crossed as 160 MB of constant keys."""
        cube = cmds.polyCube(name="still")[0]
        self.assertFalse(self.bridge._includes_animation({"INCLUDE_ANIMATION": True}))
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        self.assertTrue(self.bridge._includes_animation({"INCLUDE_ANIMATION": True}))
        self.assertFalse(self.bridge._includes_animation({"INCLUDE_ANIMATION": False}))

    def test_a_texture_not_on_disk_is_named_where_its_scene_looks_for_it(self):
        """A relative path to a file that is not there was read against the payload:
        the material named a folder of a temp run (2026-12-07)."""
        project = os.path.join(self.tmp, "project")
        os.makedirs(os.path.join(project, "sourceimages"))
        Path(project, "workspace.mel").write_text('workspace -fr "sourceImages" "sourceimages";\n')
        self.addCleanup(cmds.workspace, cmds.workspace(query=True, rootDirectory=True), openWorkspace=True)
        cmds.workspace(project, openWorkspace=True)
        cube = cmds.polyCube(name="crate")[0]
        material = cmds.shadingNode("standardSurface", asShader=True, name="crate_MAT")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="crate_SG")
        cmds.connectAttr(f"{material}.outColor", f"{group}.surfaceShader")
        cmds.sets(cube, forceElement=group)
        texture = cmds.shadingNode("file", asTexture=True, name="lost")
        cmds.setAttr(f"{texture}.fileTextureName", "sourceimages/gone.png", type="string")
        cmds.connectAttr(f"{texture}.outColor", f"{material}.baseColor")
        cmds.file(rename=os.path.join(project, "room.ma"))
        (entry,) = self.sent([cube])[ptk.HandoffManifest.MATERIALS]
        (stated,) = entry["maps"]
        self.assertEqual(
            os.path.normcase(os.path.realpath(stated["file"])),
            os.path.normcase(os.path.join(os.path.realpath(project), "sourceimages", "gone.png")),
        )


class TestBridgeMirrorsTheBlenderBaker(unittest.TestCase):
    """The bake recipe's rows are blendertk ``LightmapBaker``'s settings, read off it.

    The switches are ``ptk.LightmapBakerBase``'s, one set for both hosts. The dials
    are read from the sibling repo's SOURCE and shipped preset files, not imported:
    the mayatk suite does not put blendertk on its path, and a drift guard that only
    runs where nobody runs it guards nothing. Skipped outside the monorepo.
    """

    _BTK = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "blendertk",
        "blendertk",
        "light_utils",
        "lightmap_baker",
    )
    #: The baker's preset keys -> the bridge row carrying each. Include
    #: Environment keeps its shared row name: it is the crossing's too (the
    #: sky dome it lights the bake's world from).
    _ROWS = {
        "resolution": "LIGHTMAP_RESOLUTION",
        "samples": "LIGHTMAP_SAMPLES",
        "bounces": "LIGHTMAP_BOUNCES",
        "adaptive": "LIGHTMAP_ADAPTIVE",
        "include_scene_lights": "INCLUDE_SCENE_LIGHTS",
        "include_environment": "INCLUDE_ENVIRONMENT",
        "include_hidden_lights": "INCLUDE_HIDDEN_LIGHTS",
        "denoise": "LIGHTMAP_DENOISE",
        "beside_textures": "LIGHTMAP_BESIDE_TEXTURES",
        "reflection_probe": "LIGHTMAP_REFLECTION_PROBE",
    }

    def setUp(self):
        if not os.path.isdir(self._BTK):
            self.skipTest("blendertk is not beside mayatk (not the monorepo)")

    def _preset_keys(self):
        import ast

        source = open(
            os.path.join(self._BTK, "lightmap_baker.py"), encoding="utf-8"
        ).read()
        dials = [
            ast.literal_eval(node.value)
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "PRESET_INT_KEYS"
        ]
        self.assertEqual(len(dials), 1, "the baker's preset dials moved")
        return set(dials[0]) | set(ptk.LightmapBakerBase.PRESET_BOOL_KEYS)

    def test_every_dial_and_switch_of_the_baker_has_a_row_the_template_reads(self):
        self.assertEqual(set(self._ROWS), self._preset_keys())
        referenced = params.Parameters.referenced_keys(
            (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        )
        for key in self._ROWS.values():
            self.assertIn(key, params.PARAMS, f"{key} has no row")
            self.assertIn(key, referenced, f"{key} is not used by the bake template")

    def test_the_quality_rows_describe_the_shipped_tiers(self):
        """Each tier's row states the dials that tier's file ships -- the words the
        artist picks a tier by, and the ones that went stale when tiers were tuned."""
        for _label, tier, tip in params.PARAMS["LIGHTMAP_QUALITY"].choices:
            with open(
                os.path.join(self._BTK, "presets", f"{tier}.json"), encoding="utf-8"
            ) as fh:
                data = json.load(fh)
            self.assertIn(
                f"{data['resolution']} px / {data['samples']} samples / "
                f"{data['bounces']} bounces",
                tip,
                tier,
            )


class TestBridgeReflectionProbe(MayaTkTestCase):
    """A Blender bake's reflection probe comes home recorded in Maya's own space.

    blendertk's bake captures the room it lit (``LightmapBaker.bake_probe``) and the
    template ships its point and box in centimeters of a Y-up Maya scene's axes. The
    return leg records the probe as Maya's own bake does. Added: 2026-10-17
    """

    def setUp(self):
        super().setUp()
        self.tmp = self.enterContext(
            ptk.TempArtifacts("bridge_probe", policy="scoped")
        ).dir_path()

    def _probe(self, name="untitled_Probe.exr"):
        """The template's ``probe`` entry for the fixture room, its file written."""
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(b"probe")
        return {
            "map": path,
            "position": [50.0, 150.0, -20.0],
            "box": [[-250.0, 0.0, -220.0], [350.0, 300.0, 180.0]],
        }

    def _commit(self, probe):
        from mayatk.light_utils.lightmap_baker.lightmap_records import (
            LightmapRecords,
        )

        path = BlenderLightmapBake()._commit_returned_probe(probe)
        return path, LightmapRecords.probe()

    def test_the_probe_is_recorded_in_this_scenes_space_and_name(self):
        path, record = self._commit(self._probe(name="other_Probe.exr"))
        self.assertEqual(os.path.basename(path), "untitled_Probe.exr")
        self.assertTrue(os.path.isfile(path), "renamed as Maya's own bake names it")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "other_Probe.exr")))
        self.assertEqual(record["map"], "untitled_Probe.exr")
        for got, want in zip(record["position"], (50.0, 150.0, -20.0)):
            self.assertAlmostEqual(got, want, delta=1e-3)
        for corner, wanted in zip(record["box"], ((-250, 0, -220), (350, 300, 180))):
            for got, want in zip(corner, wanted):
                self.assertAlmostEqual(got, want, delta=1e-3)

    def test_the_units_are_the_scenes_own(self):
        self.addCleanup(cmds.currentUnit, linear="cm")
        cmds.currentUnit(linear="m")
        _path, record = self._commit(self._probe())
        for got, want in zip(record["position"], (0.5, 1.5, -0.2)):
            self.assertAlmostEqual(got, want, places=6)

    def test_a_z_up_scene_records_no_probe(self):
        """The panorama is laid out in Y-up axes: the WebXR preview and Unity would
        reflect the room on its side."""
        self.addCleanup(cmds.upAxis, axis="y")
        cmds.upAxis(axis="z")
        with self.assertLogs(BlenderBridge.logger, level="WARNING") as caught:
            path, record = self._commit(self._probe())
        self.assertIsNone(path)
        self.assertIsNone(record)
        self.assertTrue(any("Z-up" in line for line in caught.output), caught.output)

    def test_a_return_manifest_without_a_probe_records_none(self):
        self.assertEqual(self._commit(None), (None, None))

    def test_the_template_ships_the_record_in_centimeters(self):
        """The Blender half (``capture_probe``): blendertk's record is Y-up already, in
        meters where the scene came in to scale. Run on stand-ins for blendertk."""
        source = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        nodes = [
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef) and n.name == "capture_probe"
            or isinstance(n, ast.Assign) and n.targets[0].id == "LANDED_SCALE"
        ]
        code = compile(ast.Module(nodes, type_ignores=[]), "template", "exec")
        record = {"position": [0.0, 1.5, -2.0], "box": [[-1.0, 0.0, -3.0], [1.0, 3.0, 0.5]]}
        records = types.ModuleType("lightmap_records")
        records.LightmapRecords = types.SimpleNamespace(probe=lambda: record)
        baker = types.SimpleNamespace(bake_probe=lambda maps, room=(): "C:/maps/p.exr")
        packed = {"room": ("m.exr", None)}
        held = {"blendertk.light_utils.lightmap_baker.lightmap_records": records}
        for scaled, by in ((True, 100.0), (False, 1.0)):
            namespace = {"LIGHTMAP_REFLECTION_PROBE": True, "APPLY_UNIT_SCALE": scaled, "os": os}
            exec(code, namespace)
            with self.subTest(scaled=scaled), mock.patch.dict(sys.modules, held):
                shipped = namespace["capture_probe"](baker, packed)
                self.assertEqual(shipped["position"], [c * by for c in record["position"]])
                self.assertEqual(shipped["box"], [[c * by for c in point] for point in record["box"]])
        namespace["LIGHTMAP_REFLECTION_PROBE"] = False
        self.assertIsNone(namespace["capture_probe"](baker, packed))


class TestBridgeLightmapSceneRecords(MayaTkTestCase):
    """The scene's lightmap records cross with a bake send, as the bake's request on its
    own document (``ptk.LightmapReturn``).

    Maya's own baker gives an Exclude-set member no map but keeps it in the
    render, and never writes over a map another object reads
    (``LightmapRecords.claims``). The bridge bakes in a factory Blender that
    holds neither record, so both ride the request, each mesh by its path here.
    """

    @staticmethod
    def _cube(name, parent=None):
        node = cmds.polyCube(name=name)[0]
        if parent:
            node = cmds.parent(node, parent)[0]
        return cmds.ls(node, long=True)[0]

    @staticmethod
    def _section(objects):
        bridge = BlenderBridge()
        return BlenderLightmapBake(bridge)._request(BlenderLightmapBake(bridge)._subtree(objects))

    def test_the_section_names_excluded_meshes_and_every_reader(self):
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet

        keep = self._cube("lmx_keep")
        skip = self._cube("lmx_skip")
        outside = self._cube("lmx_outside")  # never sent
        LightmapExcludeSet.define([skip])
        LightmapRecords.commit(
            {
                keep: "C:/lm/Shared_Lightmap.exr",
                outside: "C:/lm/Shared_Lightmap.exr",
                skip: "C:/lm/Skip_Lightmap.exr",
            }
        )

        section = self._section([keep, skip])

        self.assertEqual(ptk.LightmapReturn.problems({"request": section}), [])
        self.assertEqual(section["exclude"], [skip])
        # Each reader by its path, the one outside the send too: no object there is
        # made of it, so the file stays its own.
        self.assertEqual(
            section["claims"],
            {
                "shared_lightmap.exr": sorted([keep, outside]),
                "skip_lightmap.exr": [skip],
            },
        )

    def test_two_meshes_of_one_name_are_told_apart(self):
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet

        grp_a = cmds.group(empty=True, name="lmx_grpA")
        grp_b = cmds.group(empty=True, name="lmx_grpB")
        a = self._cube("lmx_twin", grp_a)
        b = cmds.ls(cmds.rename(self._cube("lmx_other", grp_b), "lmx_twin"), long=True)[
            0
        ]
        LightmapExcludeSet.define([a])
        LightmapRecords.commit({b: "C:/lm/Twin_Lightmap.exr"})

        section = self._section([grp_a, grp_b])

        self.assertEqual(section["exclude"], [a])
        self.assertEqual(section["claims"]["twin_lightmap.exr"], [b])

    def test_the_template_finds_each_by_the_node_it_was_made_of(self):
        """A reader the bake re-bakes goes by its object's name; an excluded one, and
        one that was not sent, keep Maya's, which no object there has."""
        source = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        nodes = [
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef) and n.name == "lightmap_records"
        ]
        twins = [types.SimpleNamespace(name=name) for name in ("twin", "twin_1")]
        section = {"exclude": ["|a|twin"], "claims": {"t.exr": ["|a|twin", "|b|twin", "|gone"]}}
        namespace = {
            "SCENE": {"nodes": {"twin": "|a|twin", "twin_1": "|b|twin"}},
            "bake_request": lambda: section,
        }
        exec(compile(ast.Module(nodes, type_ignores=[]), "template", "exec"), namespace)
        excluded, claims = namespace["lightmap_records"](twins)
        self.assertEqual(excluded, [twins[0]])
        self.assertEqual(claims, {"t.exr": frozenset({"|a|twin", "twin_1", "|gone"})})

    def test_the_template_tells_maya_what_it_left_unbaked(self):
        """A sent mesh that gets no map (no lightmap UVs in Blender) came home
        without a word: the run's own log is read only when it fails.
        Fixed: 2026-12-23"""
        source = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        nodes = [
            n
            for n in ast.parse(source).body
            if isinstance(n, ast.FunctionDef) and n.name == "report_unbaked"
        ]
        namespace = {}
        exec(compile(ast.Module(nodes, type_ignores=[]), "template", "exec"), namespace)
        report = namespace["report_unbaked"]
        baker = types.SimpleNamespace(bake_targets=lambda meshes: list(meshes))
        lighting = {"warnings": []}
        packed = {"wall": ("m.exr", None)}
        self.assertEqual(report(baker, ["wall"], packed, lighting), [])
        self.assertEqual(lighting["warnings"], [])
        self.assertEqual(report(baker, ["wall", "hose"], packed, lighting), ["hose"])
        with self.assertLogs(BlenderBridge.logger, level="WARNING") as caught:
            BlenderLightmapBake()._report_bake_lighting(lighting)
        self.assertTrue(
            any("without lightmap UVs" in line and "hose" in line for line in caught.output),
            caught.output,
        )

    def test_the_template_rebuilds_materials_without_ambient_occlusion(self):
        """Cycles traces the occlusion an AO map approximates, so the bake
        rebuilds the sent materials without the AO multiply -- as the Arnold
        bake's game-shader stand-in does (production office: bounce-lit ceilings
        0.77x Arnold with it, 0.95x without).
        Added: 2026-10-01
        """
        import ast

        text = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        calls = [
            node
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "land_still"
        ]
        self.assertTrue(calls, "the template no longer lands its scene through blendertk's importer")
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords}
            self.assertIn("ambient_occlusion", kw)
            self.assertIs(kw["ambient_occlusion"].value, False)
        # One landing: the template reads no scene and sequences no step of its own.
        for own in ("MaReading(", "MaMaking", "_MaterialLanding(", "_LookLanding("):
            self.assertNotIn(own, text, f"the bake template lands its payload itself ({own})")

    def test_the_template_keeps_hidden_meshes_out_of_render_and_targets(self):
        """A group send carries its hidden descendants -- ``_bakeable`` only
        filters the meshes it is handed -- and the import maps the
        hidden flag to ``hide_viewport`` but leaves ``hide_render`` on, so Cycles
        rendered and baked what Arnold never renders. Measured on the production
        office (2026-10-01): the hidden ``|TEMP|PROPS`` figure and spare table
        were baked and in the render. Read off the template's source, the bridge
        suite's convention for template contracts: hiding is read per mesh up its
        parents, taken out of the render, and out of the targets.
        Added: 2026-10-01
        """
        import ast

        source = (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        rule = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "hidden_in_maya"
        )
        body = ast.unparse(rule)
        self.assertIn("obj.hide_viewport", body)
        self.assertIn("obj = obj.parent", body)
        self.assertIn("hidden = [o for o in meshes if hidden_in_maya(o)]", source)
        self.assertIn("obj.hide_render = True", source)
        self.assertIn("meshes = [o for o in meshes if o not in hidden]", source)

    def test_the_template_reads_the_records_off_the_imported_meshes(self):
        """Not off every imported object: the light rebuild replaces the lights'
        nulls, and the first read of a removed one raised ReferenceError --
        measured on a live round trip, the whole bake died before a ray."""
        import ast

        tree = ast.parse(
            (_TEMPLATE_DIR / "bake_lightmaps.py").read_text(encoding="utf-8")
        )
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "lightmap_records"
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual([ast.unparse(a) for a in calls[0].args], ["meshes"])

    def test_only_the_bake_send_writes_the_request(self):
        keep = self._cube("lmx_write")
        bridge = BlenderBridge()
        with tempfile.TemporaryDirectory() as tmp:
            for template, want in (
                (BlenderLightmapBake.TEMPLATE, {"exclude": [], "claims": {}}),
                ("import", None),
            ):
                with self.subTest(template=template):
                    path = os.path.join(tmp, f"{template}.ma")
                    request = ptk.HandoffRequest(
                        template=template,
                        params={"LIGHTMAP_DIR": tmp},
                        extras={"payload_path": path},
                    )
                    self.assertTrue(bridge._tool(request).produce([keep], request))
                    said = ptk.Sidecar.read(path, ptk.LightmapReturn.SPEC)
                    self.assertEqual(said.get("request"), want)
                    # The transfer's document of the scene holds nothing of the bake.
                    self.assertLessEqual(set(ptk.MaReading(path).said), set(ptk.HandoffManifest.SECTIONS) | {ptk.HandoffManifest.VERSION_KEY, ptk.HandoffManifest.VERSIONS_KEY})

    def test_a_send_whose_every_mesh_is_excluded_is_refused_before_the_export(self):
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet

        only = self._cube("lmx_only")
        LightmapExcludeSet.define([only])
        bridge = BlenderBridge()
        self.assertIn("Exclude set", BlenderLightmapBake(bridge)._all_excluded([only]))
        self.assertIsNone(BlenderLightmapBake(bridge)._all_excluded([only, self._cube("lmx_also")]))

        request = mock.Mock(
            template=BlenderLightmapBake.TEMPLATE, params={"LIGHTMAP_DIR": "C:/lm"}
        )
        with mock.patch.object(BlenderBridge, "scene_payload") as written:
            with self.assertLogs(bridge.logger, level="ERROR"):
                self.assertIsNone(bridge._tool(request).produce([only], request))
        written.assert_not_called()

    def test_a_send_that_is_all_hidden_is_refused_before_the_export(self):
        """A hidden mesh ships no geometry, so a send of nothing else has nothing a map
        could land on: it stops before a file is written, and says why."""
        only = self._cube("lmx_unseen")
        cmds.setAttr(f"{only}.visibility", 0)
        bridge = BlenderBridge()
        request = ptk.HandoffRequest(template=BlenderLightmapBake.TEMPLATE, params={"LIGHTMAP_DIR": "C:/lm"})
        with mock.patch.object(BlenderBridge, "scene_payload") as written:
            with self.assertLogs(bridge.logger, level="ERROR") as caught:
                self.assertIsNone(bridge._tool(request).produce([only], request))
        written.assert_not_called()
        self.assertIn("all of the send is hidden", caught.output[-1])

    def test_a_bake_that_cannot_be_told_what_to_spare_is_refused(self):
        """What a bake is told beside the scene keeps it off the maps other objects
        read, and lights it: without that it would run unguarded and differently
        lit, and commit what it made. It stops instead, naming why; a plain send
        is told none of it."""
        cube = self._cube("lmx_unguarded")
        bridge = BlenderBridge()
        with mock.patch.object(BlenderLightmapBake, "_request", side_effect=RuntimeError("claims unreadable")):
            self.assertTrue(bridge._produce([cube], ptk.HandoffRequest(template="import", params={})))
            request = ptk.HandoffRequest(template=BlenderLightmapBake.TEMPLATE, params={"LIGHTMAP_DIR": "C:/lm"})
            with self.assertLogs(bridge.logger, level="ERROR") as caught:
                self.assertIsNone(bridge._tool(request).produce([cube], request))
        self.assertIn("claims unreadable", caught.output[-1])

    def test_the_return_leg_never_wires_an_excluded_object(self):
        """One put in the Exclude set since the send comes back baked, and must
        still keep the map it had."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet

        kept = self._cube("lmx_back")
        LightmapRecords.commit({kept: "C:/lm/Old_Lightmap.exr"})
        LightmapExcludeSet.define([kept])
        shape = cmds.listRelatives(kept, shapes=True, fullPath=True)[0]
        with tempfile.TemporaryDirectory() as tmp:
            exr = os.path.join(tmp, "New_Lightmap.exr")
            open(exr, "wb").close()
            manifest = os.path.join(tmp, "x.lightmaps.json")
            Path(manifest).write_text(
                json.dumps(
                    {
                        "version": ptk.LightmapReturn.VERSION,
                        "lighting": {},
                        "meshes": {
                            "Mesh": TestBridgePerInstanceLightmaps._layout_from(shape)
                        },
                        "objects": {"lmx_back": {"map": exr, "mesh": "Mesh", "node": kept}},
                    }
                ),
                encoding="utf-8",
            )
            bridge = BlenderBridge()
            # A seed arrives spelled as its caller wrote it: long, or short.
            for seed in (kept, "lmx_back"):
                with self.assertLogs(bridge.logger, level="WARNING") as caught:
                    wired = BlenderLightmapBake(bridge).reassemble(manifest, [seed])
                self.assertEqual(wired, {}, seed)
                self.assertTrue(
                    any("Exclude set" in line for line in caught.output), seed
                )
        self.assertEqual(LightmapRecords._marker_info(kept)["map"], "Old_Lightmap.exr")


class TestBridgeReturnsWaitForTheSave(MayaTkTestCase):
    """The bridge's returned maps wait in the session until the scene is saved,
    as every Maya bake's do (``LightmapRecords._stage``)."""

    def test_a_returned_map_keeps_off_another_scenes_file_of_its_name(self):
        """Blender names the maps in the session folder, which holds none of
        the home folder's files: one whose home name is another scene's -- not
        read here, not written by this scene -- moves to the next free name
        before it is wired, so the save cannot put it over that file. Added:
        2026-10-23"""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        home = self.enterContext(
            ptk.TempArtifacts("bb_strangers", policy="scoped")
        ).dir_path()
        theirs = os.path.join(home, "Room_Lightmap.exr")
        with open(theirs, "wb") as fh:
            fh.write(b"theirs")
        returned = os.path.join(LightmapRecords._pending().folder(home), "Room_Lightmap.exr")
        with open(returned, "wb") as fh:
            fh.write(b"ours")
        out = BlenderLightmapBake()._clear_of_strangers({"|a": returned, "|b": returned})
        self.assertEqual(len(set(out.values())), 1, "one atlas, renamed once")
        (path,) = set(out.values())
        self.assertEqual(os.path.basename(path), "Room_Lightmap_1.exr")
        self.assertEqual(os.path.dirname(path), os.path.dirname(returned))
        with open(theirs, "rb") as fh:
            self.assertEqual(fh.read(), b"theirs")
        # A map this scene reads is its own to replace: kept as named.
        LightmapRecords.commit({cmds.polyCube(name="bb_own")[0]: theirs}, written=False)
        again = os.path.join(os.path.dirname(returned), "Room_Lightmap.exr")
        with open(again, "wb") as fh:
            fh.write(b"ours")
        self.assertEqual(BlenderLightmapBake()._clear_of_strangers({"|a": again})["|a"], again)


class TestStrangersAreVettedBeforeTheUvWrite(TestBridgeAtlasCells):
    """``_clear_of_strangers`` renames files on disk and can raise; it ran
    after ``UvUtils.apply_uv_layout``, so a failure there left rewritten UVs
    with nothing committed -- against the return leg's own rule, "vet each
    entry BEFORE touching a mesh". Added: 2026-10-24"""

    def test_the_stranger_check_runs_before_any_uv_is_rewritten(self):
        from mayatk.uv_utils._uv_utils import UvUtils

        order = []
        real_clear = BlenderLightmapBake._clear_of_strangers
        real_apply = UvUtils.apply_uv_layout

        def clear(tool, mapping):
            order.append("strangers")
            return real_clear(tool, mapping)

        def apply(*args, **kwargs):
            order.append("uvs")
            return real_apply(*args, **kwargs)

        with mock.patch.object(
            BlenderLightmapBake, "_clear_of_strangers", clear
        ), mock.patch.object(UvUtils, "apply_uv_layout", side_effect=apply):
            wired = BlenderLightmapBake().reassemble(
                self._manifest(), list(self.cubes.values())
            )
        self.assertEqual(set(wired), set(self.cubes.values()))
        self.assertEqual(order[:2], ["strangers", "uvs"], order)

    def test_a_failed_check_leaves_every_mesh_as_it_was(self):
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        before = {
            node: cmds.polyUVSet(node, query=True, allUVSets=True)
            for node in self.cubes.values()
        }
        manifest = self._manifest()
        with mock.patch.object(
            BlenderLightmapBake,
            "_clear_of_strangers",
            lambda tool, mapping: (_ for _ in ()).throw(RuntimeError("x")),
        ):
            with self.assertRaises(RuntimeError):
                BlenderLightmapBake().reassemble(manifest, list(self.cubes.values()))
        after = {
            node: cmds.polyUVSet(node, query=True, allUVSets=True)
            for node in self.cubes.values()
        }
        self.assertEqual(after, before, "a UV set was written before the vetting")
        self.assertFalse(LightmapRecords.bake_state().get("objects"))


class TestAStrangerMoveThatFailsKeepsItsPath(TestBridgeAtlasCells):
    """``os.listdir`` / ``os.replace`` raised out of the return leg: the map
    keeps its path, warned, and the rest go on. Added: 2026-10-24"""

    def test_a_held_file_keeps_its_returned_path(self):
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        home = self.enterContext(
            ptk.TempArtifacts("bb_strangers_held", policy="scoped")
        ).dir_path()
        with open(os.path.join(home, "Room_Lightmap.exr"), "wb") as fh:
            fh.write(b"theirs")
        returned = os.path.join(
            LightmapRecords._pending().folder(home), "Room_Lightmap.exr"
        )
        with open(returned, "wb") as fh:
            fh.write(b"ours")
        with mock.patch("os.replace", side_effect=PermissionError("held open")), (
            mock.patch.object(BlenderBridge.logger, "warning")
        ) as warned:
            out = BlenderLightmapBake()._clear_of_strangers({"|a": returned})
        self.assertEqual(out, {"|a": returned})
        self.assertTrue(warned.called)
        self.assertIn("Room_Lightmap.exr", str(warned.call_args))
        if os.name == "nt":  # held for a moment (a reader blocks no rename elsewhere): moved
            with _let_go_once_met(self, returned):
                out = BlenderLightmapBake()._clear_of_strangers({"|a": returned})
            self.assertEqual(os.path.basename(out["|a"]), "Room_Lightmap_1.exr")


class TestHandoffWritePlan(MayaTkTestCase):
    """A hand-off write ships every node where Maya plays it, and bakes over
    the range its plan says (``MayaExportMixin._write_plan``).

    A static hand-off -- the Blender bridge's and the WebXR preview's
    default -- does not bake, and the plug-in drops every offsetParentMatrix
    from such a write (measured on Maya 2025 / FBX 2020.3.6: a static
    ``freeze_to_opm`` cube 3.0 off), so each offset is folded into its node
    for the write; an animated one bakes, which folds it already. And the
    bake flag is written BEFORE the range: written after, as the hand-off's
    option pins did, it reset the shots' union to the whole animation range.
    Added: 2026-10-17
    """

    def setUp(self):
        super().setUp()
        from mayatk.env_utils.fbx_utils import FbxUtils

        tmp = ptk.TempArtifacts("mtk_handoff_write_plan", policy="scoped")
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.dir_path()
        self.addCleanup(FbxUtils.reset_export)
        self.addCleanup(_drop_carrier)
        cmds.playbackOptions(min=1, max=100, ast=1, aet=100)

    def _frozen(self):
        from mayatk.xform_utils._xform_utils import XformUtils

        cube = cmds.polyCube(name="handoff_frozen")[0]
        cmds.xform(cube, worldSpace=True, translation=(3, 0, 1), rotation=(0, 30, 0))
        XformUtils.freeze_to_opm([cube])
        return cmds.ls(cube, long=True)[0]

    def _shipped(self, path, leaf):
        cmds.file(new=True, force=True)
        cmds.file(path, i=True, type="FBX", ignoreVersion=True)
        (node,) = cmds.ls(leaf, long=True, type="transform")
        return (
            cmds.getAttr(f"{node}.worldMatrix[0]"),
            cmds.keyframe(node, query=True, keyframeCount=True),
        )

    def test_a_static_handoff_ships_each_offset_exactly_and_keyless(self):
        from mayatk.env_utils.webxr_preview import WebXrPreview

        for bridge in (_FileHandoff, WebXrPreview):
            with self.subTest(bridge=bridge.__name__):
                cmds.file(new=True, force=True)
                cube = self._frozen()
                world = cmds.getAttr(f"{cube}.worldMatrix[0]")
                offset = cmds.getAttr(f"{cube}.offsetParentMatrix")
                path = os.path.join(self.dir, f"{bridge.__name__}.fbx")

                bridge()._export_fbx(
                    [cube], path, {"INCLUDE_ANIMATION": False, "EMBED_TEXTURES": False}
                )

                self.assertEqual(cmds.getAttr(f"{cube}.offsetParentMatrix"), offset)
                got, keys = self._shipped(path, "handoff_frozen")
                self.assertLess(max(abs(a - b) for a, b in zip(world, got)), 1e-3)
                self.assertFalse(keys, "a static hand-off keyed a static node")

    def test_an_animated_unity_handoff_still_bakes(self):
        """An animated hand-off's write bakes, which folds the offset itself --
        nothing changes for it. (UnityBridge stands in for a hand-off that splits
        takes; its own send writes through the Scene Exporter.)"""
        from mayatk.env_utils.fbx_utils import FbxUtils
        from mayatk.env_utils.unity_bridge._unity_bridge import UnityBridge

        cube = self._frozen()
        world = cmds.getAttr(f"{cube}.worldMatrix[0]")
        path = os.path.join(self.dir, "unity.fbx")
        seen = {}
        original = FbxUtils.offsets_folded.__func__

        def spy(cls, objects=None, plan=None, logger=None):
            seen["plan"] = plan
            return original(cls, objects, plan, logger)

        with mock.patch.object(FbxUtils, "offsets_folded", classmethod(spy)):
            UnityBridge()._export_fbx(
                [cube], path, {"INCLUDE_ANIMATION": True, "EMBED_TEXTURES": False}
            )

        self.assertTrue(seen["plan"].bakes)
        got, _ = self._shipped(path, "handoff_frozen")
        self.assertLess(max(abs(a - b) for a, b in zip(world, got)), 1e-3)

    def test_a_pinned_node_ships_where_maya_draws_it_through_each_handoff(self):
        """A node that ignores its parent (``Matrices.pin_world_matrix``, every
        channel locked) under an animated module: the Unity hand-off bakes,
        the Blender one does not, and FBX has no "do not inherit" -- measured
        2026-10-17, 121.6 cm off baked and 98.7 plain. Each re-imports where
        Maya draws it, and the scene keeps its pin and locks."""
        from mayatk.env_utils.unity_bridge._unity_bridge import UnityBridge
        from mayatk.xform_utils.matrices import Matrices

        frames = (1, 30, 61, 100)
        locked = [f"{a}{x}" for a in ("translate", "rotate", "scale") for x in "XYZ"]
        for bridge, animated in ((UnityBridge, True), (_FileHandoff, False)):
            with self.subTest(bridge=bridge.__name__):
                cmds.file(new=True, force=True)
                cmds.currentTime(1)
                root = cmds.group(empty=True, name="handoff_module")
                cube = cmds.polyCube(name="handoff_pinned")[0]
                cube = cmds.ls(cmds.parent(cube, root)[0], long=True)[0]
                cmds.xform(cube, translation=(3, 2, 1), rotation=(0, 20, 0))
                self.assertTrue(Matrices.pin_world_matrix(cube))
                for attr, (first, last) in (("tx", (50, 150)), ("ry", (30, 75))):
                    cmds.setKeyframe(root, attribute=attr, time=1, value=first)
                    cmds.setKeyframe(root, attribute=attr, time=100, value=last)
                for attr in locked:
                    cmds.setAttr(f"{cube}.{attr}", lock=True)
                worlds = []
                for frame in frames:
                    cmds.currentTime(frame)
                    worlds.append(cmds.getAttr(f"{cube}.worldMatrix[0]"))
                path = os.path.join(self.dir, f"pinned_{bridge.__name__}.fbx")

                bridge()._export_fbx(
                    [root],
                    path,
                    {"INCLUDE_ANIMATION": animated, "EMBED_TEXTURES": False},
                )

                self.assertFalse(cmds.getAttr(f"{cube}.inheritsTransform"))
                self.assertTrue(
                    all(cmds.getAttr(f"{cube}.{a}", lock=True) for a in locked)
                )
                cmds.file(new=True, force=True)
                cmds.file(path, i=True, type="FBX", ignoreVersion=True)
                (shipped,) = cmds.ls("handoff_pinned", long=True, type="transform")
                for frame, world in zip(frames, worlds):
                    cmds.currentTime(frame)
                    got = cmds.getAttr(f"{shipped}.worldMatrix[0]")
                    self.assertLess(
                        max(abs(a - b) for a, b in zip(world, got)), 1e-3, frame
                    )

    def test_a_split_handoff_bakes_the_shots_union(self):
        """Bug: the hand-off pinned the bake flag after its take split set the
        shots' union, and the flag write reset the range -- the write baked
        the scene's animation range (1-100) instead of the union (10-70), and
        the whole take was resampled over all of it."""
        from mayatk.env_utils.fbx_utils import FbxUtils
        from mayatk.env_utils.unity_bridge._unity_bridge import UnityBridge

        cmds.currentUnit(time="film")
        cube = cmds.ls(cmds.polyCube(name="split_cube")[0], long=True)[0]
        for frame, value in ((1, 0.0), (40, 4.0), (100, 10.0)):
            cmds.setKeyframe(cube, attribute="translateX", t=frame, v=value)
        from mayatk.anim_utils.shots._shots import ShotStore

        # The scene's shots: the store is where an export reads its takes.
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("Shot_A", 10, 30)
        store.define_shot("Shot_B", 50, 70)
        path = os.path.join(self.dir, "split.fbx")
        seen = {}
        real = cmds.file

        def writing(*args, **kwargs):
            if kwargs.get("exportSelected"):
                seen["range"] = FbxUtils.bake_range()
            return real(*args, **kwargs)

        with mock.patch.object(cmds, "file", side_effect=writing):
            UnityBridge()._export_fbx(
                [cube], path, {"INCLUDE_ANIMATION": True, "EMBED_TEXTURES": False}
            )

        self.assertEqual(seen["range"], (10.0, 70.0))
        fbx = ptk.FbxFile.load(path, raw_payloads=False, span_arrays=("KeyTime",))
        # One take per shot (Maya's whole-timeline take leaves the file), each
        # resampled across its own window.
        self.assertEqual(fbx.take_names(), ["Shot_A", "Shot_B"])
        tick = ptk.FbxFile.TICKS_PER_SECOND / 24.0
        for take, window in (("Shot_A", (10, 30)), ("Shot_B", (50, 70))):
            first, last, _count = fbx.take_curves()[take][
                ("split_cube", "Lcl Translation", "d|X")
            ]
            self.assertEqual((round(first / tick), round(last / tick)), window, take)
