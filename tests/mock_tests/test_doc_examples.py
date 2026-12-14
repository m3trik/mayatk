# coding=utf-8
"""Gate: every code example in the docs binds to the live API.

pythontk's ``DocAudit`` checks each fenced Python block of every page under ``docs/``
against the live objects: the block parses, every attribute chain rooted in a known
name (``mtk``, ``ptk``) resolves, every keyword binds where the call is rooted so, and
every ``from mayatk... import`` exposes its names. A rename fails here instead of
teaching the old call. The surface imports without Maya (``test_import_surface.py``),
so the gate runs in this folder; a call on a local is not followed.
"""
import unittest
from pathlib import Path

DOCS = sorted((Path(__file__).resolve().parents[2] / "docs").rglob("*.md"))


class TestDocExamples(unittest.TestCase):
    def test_the_docs_are_found(self):
        self.assertGreater(len(DOCS), 1, "no docs found: the gate would pass on nothing")

    def test_every_example_binds_to_the_live_api(self):
        import pythontk
        from pythontk import DocAudit

        import mayatk

        roots = {"mtk": mayatk, "mayatk": mayatk, "ptk": pythontk, "pythontk": pythontk}
        for path in DOCS:
            with self.subTest(doc=path.name):
                problems = DocAudit.audit_markdown(path.read_text(encoding="utf-8"), roots)
                self.assertEqual(problems, [], f"{path.name}: stale examples:\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
