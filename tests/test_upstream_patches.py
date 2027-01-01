# !/usr/bin/python
# coding=utf-8
"""The defects mayatk corrects in Maya's file plug-ins, each still there
(``mayatk/env_utils/upstream_patches.py``).

The sweep: every entry's probe reproduces its defect against the STOCK plugin, so
the release that fixes one upstream fails this test and names the entry to delete; one
fixed in a version mayatk supports beside an older holds on both (``fixed_in``).
"""

import unittest

import maya.cmds as cmds
import pythontk as ptk

from mayatk.env_utils import upstream_patches
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.env_utils.usd import UsdUtils

from base_test import MayaTkTestCase


class TestMayatksOwnPatches(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        FbxUtils.load_plugin()

    def test_each_is_still_needed_where_its_target_is_here(self):
        swept = 0
        for name in upstream_patches.__all__:
            patch = getattr(upstream_patches, name)
            if not patch.available:
                continue
            swept += 1
            with self.subTest(patch.name):
                verdict = patch.verdict()
                self.assertIsNone(verdict, verdict)
        if not swept:
            self.skipTest("no entry's target is here (neither plug-in is loaded)")

    def test_none_replaces_anything(self):
        """Each defect is in compiled code: an entry names the code of ours that
        works around it, and swaps nothing of the plug-in's."""
        for name in upstream_patches.__all__:
            with self.subTest(name), getattr(upstream_patches, name).applied() as active:
                self.assertFalse(active)

    def test_a_probe_leaves_the_scene_as_it_found_it(self):
        kept = cmds.polyCube(name="kept")[0]
        cmds.select(kept, replace=True)
        before = sorted(cmds.ls(long=True))
        for patch in (
            upstream_patches.JOINT_PARTS,
            upstream_patches.TWIN_PRIMS,
            upstream_patches.INSTANCE_MATERIALS,
            upstream_patches.LAYER_FRAME,
            upstream_patches.RADIAN_FRAME,
        ):
            with self.subTest(patch.name):
                patch.still_needed()
                self.assertEqual(sorted(cmds.ls(long=True)), before)
                self.assertEqual(cmds.ls(selection=True), [kept])
                self.assertEqual(cmds.currentUnit(query=True, angle=True), "deg")

    def test_this_mayas_versions_can_be_compared(self):
        """What an entry fixed in one version is told apart by."""
        for upstream in (upstream_patches.MAYA_USD, upstream_patches.MAYA):
            with self.subTest(upstream["oldest"]):
                here = ptk.Deprecation.version_key(upstream["version"]())
                self.assertGreaterEqual(here, ptk.Deprecation.version_key(upstream["oldest"]))


if __name__ == "__main__":
    unittest.main()
