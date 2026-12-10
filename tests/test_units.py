# !/usr/bin/python
# coding=utf-8
"""Test Suite for mayatk.core_utils.units: conversions by the kind of query."""

import unittest

import maya.cmds as cmds

from mayatk.core_utils.units import Units
from base_test import MayaTkTestCase


class TestUnits(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(cmds.currentUnit, linear="cm", angle="deg")

    def test_internal_is_the_centimetre_whatever_the_working_unit(self):
        cmds.currentUnit(linear="m")
        self.assertAlmostEqual(Units.convert(250.0), 2.5)
        self.assertAlmostEqual(Units.metres_per("internal"), 0.01)

    def test_working_is_read_when_the_value_is(self):
        cmds.currentUnit(linear="m")
        self.assertAlmostEqual(Units.convert(2.5, "working"), 2.5)
        cmds.currentUnit(linear="mm")
        self.assertAlmostEqual(Units.convert(2.5, "working"), 0.0025)
        self.assertAlmostEqual(Units.convert(1.0, "m", "working"), 1000.0)

    def test_a_working_read_matches_maya_own_conversion(self):
        loc = cmds.spaceLocator()[0]
        cmds.setAttr(f"{loc}.translateX", 150.0)  # in cm
        cmds.currentUnit(linear="in")
        read = cmds.getAttr(f"{loc}.translateX")
        self.assertAlmostEqual(Units.convert(read, "working"), 1.5)
        matrix = cmds.xform(loc, query=True, worldSpace=True, matrix=True)
        self.assertAlmostEqual(Units.convert(matrix[12]), 1.5)

    def test_angles_by_the_working_unit(self):
        cmds.currentUnit(angle="rad")
        self.assertAlmostEqual(Units.angle(3.14159265358979), 180.0)
        cmds.currentUnit(angle="deg")
        self.assertAlmostEqual(Units.angle(90.0, target="rad"), 1.5707963267949)
        self.assertAlmostEqual(Units.angle(1.0, "internal"), 57.29577951308232)

    def test_sequences_nest_and_none_passes(self):
        self.assertEqual(Units.convert([[100.0, 200.0], [300.0]]), [[1.0, 2.0], [3.0]])
        self.assertIsNone(Units.convert(None))

    def test_the_angle_table_is_pythontks_one_table(self):
        # Bug: mayatk restated pythontk's angle table (scene_data_design,
        # the unit tables fold). Fixed: 2026-12-05.
        import pythontk as ptk

        self.assertIs(Units.RADIANS_PER, ptk.MathUtils.ANGLE_UNIT_RADIANS)

    def test_maya_s_writers_units_are_its_rows_registered_on_import(self):
        # The shared table states no host's rows: Maya's are this module's,
        # registered as it is imported, and read as before. Added:
        # 2026-12-09 (the rows moved out of pythontk).
        import pythontk as ptk

        for writer, rule in Units.WRITER_UNITS.items():
            self.assertIs(ptk.ExportContext.WRITER_UNITS[("maya", writer)], rule)
        unit = ptk.ExportContext.writer_unit
        self.assertEqual(unit("maya", "fbx", 0.01), 0.01)
        self.assertEqual(unit("maya", "usd", 0.01), 0.01)
        with self.assertRaises(KeyError):
            unit("maya", "obj", 0.01)

    def test_a_z_up_scenes_points_are_turned_upright_as_the_fbx_writer_turns_them(self):
        self.addCleanup(cmds.upAxis, axis="y", rotateView=True)
        self.assertEqual(Units.upright([0.4, 0.3, 1.0]), [0.4, 0.3, 1.0])
        cmds.upAxis(axis="z", rotateView=True)
        self.assertEqual(Units.upright([0.4, 0.3, 1.0]), [0.4, 1.0, -0.3])
        self.assertEqual(Units.upright([[0, 0, 1], [0, 1, 0]]), [[0, 1, 0], [0, 0, -1]])
        self.assertIsNone(Units.upright(None))

    def test_a_world_matrix_in_the_frame_is_meters_and_y_up(self):
        self.addCleanup(cmds.upAxis, axis="y", rotateView=True)
        cmds.upAxis(axis="z", rotateView=True)
        loc = cmds.spaceLocator()[0]
        cmds.xform(loc, translation=(40.0, -30.0, 300.0), rotation=(0.0, 0.0, 0.0))
        cmds.currentUnit(linear="m")  # the matrix reads cm whatever the unit
        m = Units.frame_matrix(cmds.xform(loc, q=True, ws=True, matrix=True))
        self.assertEqual(len(m), 16)
        for got, want in zip(m[12:16], (0.4, 3.0, 0.3, 1.0)):
            self.assertAlmostEqual(got, want)
        # Local Z (Maya's up here) is the frame's +Y; local Y its -Z.
        for got, want in zip(m[8:11], (0.0, 1.0, 0.0)):
            self.assertAlmostEqual(got, want)
        for got, want in zip(m[4:7], (0.0, 0.0, -1.0)):
            self.assertAlmostEqual(got, want)

    def test_an_unknown_unit_is_an_error_not_a_guess(self):
        with self.assertRaises(ValueError):
            Units.convert(1.0, "furlong")
        with self.assertRaises(ValueError):
            Units.angle(1.0, "grad")


if __name__ == "__main__":
    unittest.main()
