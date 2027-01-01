# !/usr/bin/python
# coding=utf-8
"""Maya's export bracket runs the golden steps, in their order.

``FbxUtils``' bracket is each host's own; what keeps the two one bracket is the
trace pythontk holds (``Conformance.cases("export_bracket")``), which this is the
Maya half of: the bracket driven on pythontk's stubs, with no Maya. Mirror of
blendertk's ``tests/test_export_bracket.py``.
Added: 2026-12-24
"""

import functools
import unittest
from unittest import mock

import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.node_utils import data_nodes


#: The bracket traits Maya has, and what keeps each: its selection is the export
#: set of a selected-only write, and its undo queue records every command (undoing
#: a commit onto the carrier the restore deleted crashed it). Blender has neither.
#: Why each matters is the document's ``traits``.
TRAITS = {"selection": "preserved_selection", "undo": "undo_disabled"}


class TestExportBracket(unittest.TestCase):
    def test_each_case_runs_the_golden_steps(self):
        from pythontk.core_utils.engines.scene_export._bracket_conformance import (
            BracketStubStore,
        )

        golden = ptk.Conformance.provider("export_bracket")
        guards = {
            method: staticmethod(functools.partial(golden.guard, trait))
            for trait, method in TRAITS.items()
        }
        with mock.patch.multiple(FbxUtils, **golden.attributes()), mock.patch.object(
            data_nodes, "DataNodes", BracketStubStore
        ), mock.patch.multiple(CoreUtils, **guards):
            for case in golden.cases()["cases"]:
                with self.subTest(case["name"]):
                    self.assertEqual(
                        golden.trace(FbxUtils, case["name"]), golden.steps(case, TRAITS)
                    )


if __name__ == "__main__":
    unittest.main()
