# coding=utf-8
"""Names a script restates because it runs where the declaration cannot be
imported, held to that declaration here.

The Blender bridge's templates run in Blender's Python (``blender --background``),
where mayatk is never importable and pythontk only sometimes is; the Painter
plugin runs in Painter. Each keeps its literal, and each test below reads the
scripts' text (``ast``, nothing executed) and holds every literal to the one
constant it restates: a renamed constant, or a literal edited on one side,
fails here instead of reaching the other application as a key nobody reads.
"""

import ast
import unittest
from pathlib import Path

import pythontk as ptk

_PKG = Path(__file__).resolve().parents[2] / "mayatk"
_TEMPLATES = _PKG / "env_utils" / "blender_bridge" / "templates"
_SUBSTANCE = _PKG / "mat_utils" / "substance_bridge"
_PLUGIN = _SUBSTANCE / "substance_rpc" / "plugin_src"


def _parsed(paths):
    """``{file name: module}`` for *paths*."""
    return {p.name: ast.parse(p.read_text(encoding="utf-8")) for p in paths}


def _text(node):
    """*node*'s value when it is a string literal, else ``None``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _calls(tree, name):
    """``(call, first string argument)`` for each call of a function or method
    named *name* in *tree*."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if called == name and _text(node.args[0]) is not None:
            yield node, node.args[0].value


def _dict_keys(node):
    """The literal keys of dict display *node*, through ``**{...}`` unpacks
    (either branch of a conditional one)."""
    keys = []
    for key, value in zip(node.keys, node.values):
        if key is None:
            for branch in (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,):
                if isinstance(branch, ast.Dict):
                    keys += _dict_keys(branch)
        elif _text(key) is not None:
            keys.append(key.value)
    return keys


class TestBlenderTemplates(unittest.TestCase):
    """The Blender-side templates against ``ptk.HandoffManifest``."""

    @classmethod
    def setUpClass(cls):
        cls.trees = _parsed(sorted(_TEMPLATES.glob("*.py")))

    def test_every_sidecar_path_appends_the_declared_suffix(self):
        """A path plus a ``.json`` literal is the payload's sidecar: its suffix is
        ``HandoffManifest.SUFFIX``. Added: 2026-12-04"""
        found = [
            (name, node.lineno, node.right.value)
            for name, tree in self.trees.items()
            for node in ast.walk(tree)
            if isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Add)
            and isinstance(node.left, ast.Name)
            and (_text(node.right) or "").endswith(".json")
        ]
        self.assertTrue(found, "no template appends a sidecar suffix any more")
        for name, line, suffix in found:
            with self.subTest(template=name, line=line):
                self.assertEqual(suffix, ptk.HandoffManifest.SUFFIX)

    def test_the_sidecars_keys_are_the_declared_sections(self):
        """Each sidecar a template writes (the dict holding its
        ``__MANIFEST_VERSION__``, plus each key stored into it after) names
        only ``HandoffManifest``'s document keys and sections, in the instance
        spelling of the Blender side; each section a template reads off a
        sidecar it loads is one of the sections. Added: 2026-12-04"""
        manifest = ptk.HandoffManifest
        allowed = {manifest.VERSION_KEY, manifest.FORMAT_KEY, *manifest.SECTIONS}
        writers = 0
        for name, tree in self.trees.items():
            for func in ast.walk(tree):
                if not isinstance(func, ast.FunctionDef):
                    continue
                for assign in ast.walk(func):
                    if not (
                        isinstance(assign, ast.Assign)
                        and isinstance(assign.value, ast.Dict)
                        and any(
                            isinstance(v, ast.Name) and v.id == "__MANIFEST_VERSION__"
                            for v in assign.value.values
                        )
                    ):
                        continue
                    writers += 1
                    target = assign.targets[0].id
                    keys = _dict_keys(assign.value) + [
                        node.slice.value
                        for node in ast.walk(func)
                        if isinstance(node, ast.Subscript)
                        and isinstance(node.ctx, ast.Store)
                        and getattr(node.value, "id", None) == target
                        and _text(node.slice) is not None
                    ]
                    with self.subTest(template=name, writer=func.name):
                        self.assertLessEqual(set(keys), allowed)
                        self.assertIn(manifest.VERSION_KEY, keys)
                        spelled = [
                            v.value
                            for k, v in zip(assign.value.keys, assign.value.values)
                            if _text(k) == manifest.FORMAT_KEY
                        ]
                        self.assertEqual(spelled, [manifest.FORMAT_NAMES])
        self.assertGreaterEqual(writers, 2, "the FBX and USD templates' sidecar writers")
        read = self._sections_read()
        self.assertTrue(read, "no template reads a section off a sidecar any more")
        from mayatk.env_utils.blender_bridge._blender_bridge import BlenderBridge

        # The bake's own section is the bridge's, private to it.
        self.assertLessEqual(read, {*manifest.SECTIONS, BlenderBridge.LIGHTMAP_SECTION})
        self.assertIn(BlenderBridge.LIGHTMAP_SECTION, read)

    def _sections_read(self):
        """Each ``.get("<key>")`` on a ``json.load`` result in the templates."""
        read = set()
        for tree in self.trees.values():
            for call, key in _calls(tree, "get"):
                loaded = call.func.value
                if isinstance(loaded, ast.BoolOp):
                    loaded = loaded.values[0]
                if (
                    isinstance(loaded, ast.Call)
                    and isinstance(loaded.func, ast.Attribute)
                    and loaded.func.attr == "load"
                    and getattr(loaded.func.value, "id", None) == "json"
                ):
                    read.add(key)
        return read

    def test_the_empties_carry_the_declared_node_type_key(self):
        """The Empties collector reads the Empty's node-type property and writes
        its entry's field under ``HandoffManifest.NODE_TYPE_KEY``, whose
        spelling is saved data: a sidecar's field, and the custom property
        every Empty a ``.blend`` file keeps. Added: 2026-12-04"""
        self.assertEqual(ptk.HandoffManifest.NODE_TYPE_KEY, "maya_node_type")
        collectors = 0
        for name, tree in self.trees.items():
            for func in ast.walk(tree):
                if not (isinstance(func, ast.FunctionDef) and func.name == "collect_empties"):
                    continue
                collectors += 1
                read = [key for _call, key in _calls(func, "get")]
                stored = [
                    node.slice.value
                    for node in ast.walk(func)
                    if isinstance(node, ast.Subscript)
                    and isinstance(node.ctx, ast.Store)
                    and _text(node.slice) is not None
                ]
                with self.subTest(template=name):
                    self.assertTrue(read and stored)
                    self.assertEqual(set(read + stored), {ptk.HandoffManifest.NODE_TYPE_KEY})
        self.assertGreaterEqual(collectors, 2, "the FBX and USD templates' collectors")


class TestClassConstants(unittest.TestCase):
    """A class constant read off a heavy pythontk class in its class body loads
    that class with every import of its module: ``ptk.MeshConvert`` brings the
    mesh converter and numpy (0.2 s and more). Such a constant reads its
    contract's lighter home, or restates the literal, held here."""

    _RESTATED = {
        (
            "light_utils/lightmap_baker/lightmap_records.py",
            "LightmapRecords",
            "LIGHTMAP_INFO_ATTR",
        ): lambda: ptk.MeshConvert.LIGHTMAP_INFO_KEY,
    }
    _LIGHT = (
        "mayatk.light_utils.lightmap_baker.lightmap_records",
        "mayatk.mat_utils.render_opacity.render_effects",
    )

    def test_each_restated_constant_is_its_declarations_literal(self):
        """Added: 2026-12-05"""
        for (rel, owner, attr), declared in self._RESTATED.items():
            tree = ast.parse((_PKG / rel).read_text(encoding="utf-8"))
            found = [
                _text(node.value)
                for cls in ast.walk(tree)
                if isinstance(cls, ast.ClassDef) and cls.name == owner
                for node in cls.body
                if isinstance(node, (ast.Assign, ast.AnnAssign))
                and attr
                in {
                    getattr(t, "id", None)
                    for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
                }
            ]
            with self.subTest(constant=f"{owner}.{attr}"):
                self.assertEqual(found, [declared()])

    def test_importing_their_modules_loads_no_mesh_converter(self):
        """REGRESSION (2026-12-05 review): ``LightmapRecords`` and
        ``RenderEffects`` read ``ptk.MeshConvert`` in their class bodies.
        Each module is imported in a fresh interpreter. Added: 2026-12-05"""
        import os
        import subprocess
        import sys

        probe = (
            "import importlib, sys; importlib.import_module(sys.argv[1]); "
            "print('pythontk.file_utils.mesh_convert._mesh_convert' in sys.modules)"
        )
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
        for module in self._LIGHT:
            run = subprocess.run(
                [sys.executable, "-c", probe, module],
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
            )
            with self.subTest(module=module):
                self.assertEqual(
                    run.stdout.strip().splitlines()[-1:], ["False"], run.stderr[-2000:]
                )


class TestPainterOps(unittest.TestCase):
    """The Painter client against the plugin's registered ops."""

    def test_every_op_the_client_invokes_is_one_the_plugin_registers(self):
        """The plugin runs in Painter and registers each op by name
        (``@register("ns.name")``); the client in Maya invokes it by that name.
        Added: 2026-12-04"""
        registered = {
            op
            for tree in _parsed(sorted(_PLUGIN.rglob("*.py"))).values()
            for _call, op in _calls(tree, "register")
        }
        callers = [p for p in sorted(_SUBSTANCE.rglob("*.py")) if _PLUGIN not in p.parents]
        invoked = {
            (name, op)
            for name, tree in _parsed(callers).items()
            for _call, op in _calls(tree, "invoke")
        }
        self.assertTrue(invoked, "the client invokes no op by name any more")
        for name, op in sorted(invoked):
            with self.subTest(caller=name, op=op):
                self.assertIn(op, registered)


if __name__ == "__main__":
    unittest.main()
