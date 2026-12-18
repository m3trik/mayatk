# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.anim_utils.deformation: a mesh that deforms by more than a
skin or blend shapes plays in every FBX Maya writes, or is named.

Added: 2026-12-15 (over FBX, the one carrier between Maya and Blender, a mesh under
a lattice, a wave or a cluster landed frozen with nothing said).
"""

import logging
import math
import unittest
from unittest.mock import patch

import maya.cmds as cmds
import numpy as np
import pythontk as ptk

from base_test import MayaTkTestCase

from mayatk.anim_utils.deformation import Deformation
from mayatk.env_utils.fbx_utils import FbxUtils


def keyed(plug, first, last, frames=(1, 24)):
    node, attr = plug.split(".")
    for frame, value in zip(frames, (first, last)):
        cmds.setKeyframe(node, attribute=attr, time=frame, value=value)


class TestDeformation(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        cmds.currentUnit(time="film")
        cmds.playbackOptions(minTime=1, maxTime=24, animationStartTime=1, animationEndTime=24)

    # ------------------------------------------------------------- what is built
    def sheet(self, name, across=0.0):
        sheet = cmds.polyPlane(name=name, width=10, height=10, sx=8, sy=8, ch=False)[0]
        cmds.move(across, 0, 0, sheet)
        return sheet

    def waved(self, name="waved", across=0.0):
        sheet = self.sheet(name, across)
        wave = cmds.nonLinear(sheet, type="wave")[0]
        cmds.setAttr(f"{wave}.amplitude", 0.2)
        cmds.setAttr(f"{wave}.wavelength", 1.5)
        keyed(f"{wave}.offset", 0, 3)
        return sheet

    def latticed(self, name="latticed", across=0.0):
        sheet = self.sheet(name, across)
        lattice = cmds.lattice(sheet, divisions=(2, 2, 2), objectCentered=True)[1]
        keyed(f"{lattice}.translateY", 0, 8)
        return sheet

    def skin(self, sheet):
        cmds.select(clear=True)
        x = cmds.xform(sheet, q=True, ws=True, t=True)[0]
        root = cmds.joint(name=f"{sheet}_root", position=(x - 5, 0, 0))
        tip = cmds.joint(name=f"{sheet}_tip", position=(x, 0, 0))
        cmds.select(clear=True)
        cluster = cmds.skinCluster(root, tip, sheet, toSelectedBones=True)[0]
        keyed(f"{tip}.rotateZ", 0, 60)
        return cluster

    # ---------------------------------------------------------------- what is read
    def points(self, *sheets):
        return {
            (frame, sheet): np.array(
                [cmds.pointPosition(f"{sheet}.vtx[{i}]", world=True) for i in range(cmds.polyEvaluate(sheet, vertex=True))]
            )
            for frame in (1, 7, 12, 24)
            if cmds.currentTime(frame)
            for sheet in sheets
        }

    def written(self, *sheets):
        """``(farthest point off in cm, what the write said)``, the scene written
        to an FBX and read back into a new one."""
        want = self.points(*sheets)
        cmds.currentTime(5)  # a file is written wherever the scene stands
        with self.assertLogs(FbxUtils.__module__, logging.INFO) as said:
            path = FbxUtils.export(
                self.temp_path("deformation.fbx"),
                selection_only=False,
                reset=True,
                options={"FBXExportBakeComplexAnimation": True},
            )
        self.assertEqual(cmds.currentTime(query=True), 5)
        cmds.file(new=True, force=True)
        cmds.currentUnit(time="film")
        FbxUtils.import_scene(path)
        got = self.points(*sheets)
        return (
            {sheet: max(np.abs(got[k] - want[k]).max() for k in want if k[1] == sheet) for sheet in sheets},
            [line for line in said.output if "deform" in line.lower()],
        )

    # ---------------------------------------------------------------------- tests
    def test_what_curves_deform_plays_in_the_fbx(self):
        clustered = self.sheet("clustered", 40)
        handle = cmds.cluster(f"{clustered}.vtx[0:30]")[1]
        keyed(f"{handle}.translateY", 0, 6)
        off, said = self.written(self.waved(), self.latticed(across=20), clustered)
        self.assertLess(max(off.values()), 2e-3, off)
        # Maya's importer makes a hidden mesh per shape: none is left behind.
        self.assertEqual(
            sorted(cmds.listRelatives(cmds.ls(type="mesh", noIntermediate=True), parent=True)),
            ["clustered", "latticed", "waved"],
        )
        self.assertFalse([line for line in said if "WARNING" in line], said)

    def test_a_deformer_moved_by_what_it_hangs_under_counts_as_moving(self):
        sheet = self.sheet("ridden")
        lattice, base = cmds.lattice(sheet, divisions=(2, 2, 2), objectCentered=True)[1:]
        keyed(f"{cmds.group(lattice, name='carriage')}.translateY", 0, 5)
        off, _said = self.written(sheet)
        self.assertLess(off[sheet], 2e-3)

    def test_an_edit_of_the_faces_keyed_over_time_plays_too(self):
        box = cmds.polyCube(name="grown", width=4, height=4, depth=4)[0]
        extrude = cmds.polyExtrudeFacet(f"{box}.f[1]", localTranslateZ=1)[0]
        keyed(f"{extrude}.localTranslateZ", 1, 6)
        off, _said = self.written(box)
        self.assertLess(off[box], 2e-3)

    def test_what_deforms_before_a_skin_plays_under_it(self):
        sheet = self.latticed("skinned")
        self.skin(sheet)
        off, said = self.written(sheet)
        self.assertLess(off[sheet], 1e-2, said)

    def test_what_holds_still_is_not_looked_at(self):
        """A still bend, construction history and a skin alone are the file's own."""
        bent = self.sheet("bent")
        cmds.setAttr(f"{cmds.nonLinear(bent, type='bend')[0]}.curvature", 60)
        skinned = self.sheet("plain", 20)
        self.skin(skinned)
        cmds.polyExtrudeFacet(f"{cmds.polyCube(name='built')[0]}.f[1]", localTranslateZ=1)
        keyed(f"{cmds.spaceLocator(name='mover')[0]}.translateX", 0, 5)
        self.assertEqual(Deformation.moving(), {})

    def test_what_no_file_can_state_is_named_with_the_reason(self):
        smoothed = self.sheet("smoothed")
        self.skin(smoothed)
        cmds.deltaMush(smoothed)
        shaped = self.sheet("shaped", 20)
        target = cmds.duplicate(shaped, name="target")[0]
        cmds.move(0, 2, 0, f"{target}.vtx[0:10]", relative=True)
        blend = cmds.blendShape(target, shaped)[0]
        keyed(f"{blend}.weight[0]", 0, 1)
        cmds.delete(target)
        wave = cmds.nonLinear(shaped, type="wave")[0]
        keyed(f"{wave}.offset", 0, 3)
        box = cmds.polyCube(name="divided")[0]
        keyed(f"{cmds.listHistory(box)[1]}.subdivisionsWidth", 1, 6)
        _off, said = self.written(smoothed)
        warned = " ".join(line for line in said if "WARNING" in line)
        for words in (
            "smoothed: deltaMush1 (deltaMush) (it deforms after its skin",
            "shaped: wave1 (nonLinear) (its blend shapes are all",
            "(its points change in number (",
        ):
            self.assertIn(words, warned)

    def test_an_instance_is_one_mesh(self):
        sheet = self.waved()
        cmds.move(0, 0, 30, cmds.instance(sheet, name="twin")[0])
        self.assertEqual(len(Deformation.moving()), 1)

    def test_a_still_write_samples_nothing(self):
        self.waved()
        with patch.object(FbxUtils, "animation_export_enabled", return_value=False):
            path = FbxUtils.export(self.temp_path("still.fbx"), selection_only=False, reset=True)
        self.assertNotIn("Deformer", ptk.FbxFile.load(path).objects_census())

    def test_a_time_sample_is_the_scenes_own_shape_at_that_frame(self):
        sheet = self.waved()
        names, sample = Deformation.over(1, 24)
        self.assertEqual(list(names), [f"|{sheet}"])
        cmds.currentTime(9)
        samples, refused = sample(list(names))
        self.assertEqual(refused, {})
        held = samples[f"|{sheet}"]
        self.assertTrue(math.isclose(held["times"][11], 12 / 24))
        self.assertLess(np.abs(held["points"][11] - self.points(sheet)[(12, sheet)]).max(), 1e-4)


if __name__ == "__main__":
    unittest.main()
