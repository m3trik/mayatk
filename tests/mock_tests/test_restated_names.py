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


class TestBlenderTemplates(unittest.TestCase):
    """The Blender-side templates against ``ptk.HandoffManifest``."""

    @classmethod
    def setUpClass(cls):
        cls.trees = _parsed(sorted(_TEMPLATES.glob("*.py")))

    def test_the_sections_a_template_reads_are_declared(self):
        """Each section a template reads off the manifest its payload carries is
        one of ``HandoffManifest``'s. Added: 2026-12-04"""
        manifest = ptk.HandoffManifest
        read = self._sections_read()
        self.assertTrue(read, "no template reads a section off its payload's manifest any more")
        # The bake's own section, declared as the bake's on the manifest.
        self.assertLessEqual(read, set(manifest.SECTIONS))
        self.assertIn(manifest.LIGHTMAP, read)
        self.assertEqual(manifest.SPEC.section(manifest.LIGHTMAP).owner, "bake")

    def _sections_read(self):
        """Each ``.get("<key>")`` on a ``payload_manifest()`` in the templates."""
        read = set()
        for tree in self.trees.values():
            for call, key in _calls(tree, "get"):
                loaded = call.func.value
                if isinstance(loaded, ast.BoolOp):
                    loaded = loaded.values[0]
                if isinstance(loaded, ast.Call) and getattr(loaded.func, "id", None) == "payload_manifest":
                    read.add(key)
        return read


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
