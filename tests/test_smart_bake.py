# !/usr/bin/python
# coding=utf-8
"""Tests for SmartBake module."""

import contextlib
import os
import unittest
import maya.cmds as cmds
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.anim_utils._anim_utils import AnimUtils


class TestSmartBake(unittest.TestCase):
    """Test SmartBake analysis and baking functionality."""

    @classmethod
    def setUpClass(cls):
        """Set up test fixtures - runs once before all tests."""
        try:
            from maya import standalone

            # Initialize only when running standalone (mayapy script).
            # When invoked via run_tests.py inside an already-running Maya,
            # standalone.initialize() raises — that's expected and harmless.
            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        """Set up test scene before each test."""
        if not self.maya_available:
            self.skipTest("Maya not available")

        from maya import cmds

        cmds.file(new=True, force=True)

    def tearDown(self):
        """Clean up after each test."""
        if self.maya_available:
            from maya import cmds

            cmds.file(new=True, force=True)

    # -------------------------------------------------------------------------
    # Type Classification Tests
    # -------------------------------------------------------------------------

    def test_constraint_detection_uses_inheritance(self):
        """Verify constraints are detected via inheritance, not hardcoded types."""
        from maya import cmds
        from mayatk.node_utils._node_utils import NodeUtils

        # Create a basic constraint setup
        cube = cmds.polyCube(name="driven_cube")[0]
        locator = cmds.spaceLocator(name="driver_loc")[0]
        cmds.parentConstraint(locator, cube)

        # Test inheritance detection via NodeUtils
        constraints = cmds.ls(type="constraint")
        self.assertTrue(len(constraints) > 0)

        for c in constraints:
            self.assertTrue(NodeUtils.is_constraint(c))

    def test_driven_key_detection(self):
        """Verify driven keys are detected by input connection, not type name."""
        from maya import cmds
        from mayatk.node_utils._node_utils import NodeUtils

        # Create a driven key setup
        driver = cmds.polyCube(name="driver")[0]
        driven = cmds.polyCube(name="driven")[0]

        # Set up driven key: driver.tx drives driven.ty
        cmds.setDrivenKeyframe(f"{driven}.ty", currentDriver=f"{driver}.tx")
        cmds.setAttr(f"{driver}.tx", 10)
        cmds.setDrivenKeyframe(f"{driven}.ty", currentDriver=f"{driver}.tx")

        # Find the driven key curve
        curves = cmds.listConnections(driven, type="animCurve", source=True) or []
        driven_key_curves = NodeUtils.is_driven_key_curve(curves, filter=True)

        self.assertTrue(len(driven_key_curves) > 0)

    def test_expression_detection(self):
        """Verify expressions are detected."""
        from maya import cmds
        from mayatk.node_utils._node_utils import NodeUtils

        cube = cmds.polyCube(name="expr_cube")[0]
        cmds.expression(s=f"{cube}.ty = time")

        # Find expression nodes
        expressions = cmds.listConnections(cube, type="expression", source=True) or []
        self.assertTrue(len(expressions) > 0)
        self.assertTrue(NodeUtils.is_expression(expressions[0]))

    # -------------------------------------------------------------------------
    # Analysis Tests
    # -------------------------------------------------------------------------

    def test_analyze_constraint_driven_object(self):
        """Verify analysis correctly identifies constraint-driven channels."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create parent constrained object
        cube = cmds.polyCube(name="test_cube")[0]
        locator = cmds.spaceLocator(name="test_loc")[0]
        cmds.parentConstraint(locator, cube)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertIn(cube, analysis)
        self.assertTrue(analysis[cube].requires_bake)
        self.assertIn("constraint", analysis[cube].driven_channels)

        # Should detect translate and rotate channels
        channels = analysis[cube].all_driven_channels
        self.assertTrue(any(c in channels for c in ["tx", "ty", "tz"]))
        self.assertTrue(any(c in channels for c in ["rx", "ry", "rz"]))

    def test_analyze_already_keyed_object(self):
        """Verify analysis detects already-keyed channels."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="keyed_cube")[0]

        # Key the translate
        cmds.setKeyframe(cube, attribute="tx", time=1, value=0)
        cmds.setKeyframe(cube, attribute="tx", time=10, value=10)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertIn(cube, analysis)
        self.assertIn("tx", analysis[cube].already_keyed)
        self.assertFalse(analysis[cube].requires_bake)

    def test_analyze_mixed_keyed_and_constrained(self):
        """Verify analysis handles object with both keys and constraints."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="mixed_cube")[0]
        locator = cmds.spaceLocator(name="mixed_loc")[0]

        # Key scale directly
        cmds.setKeyframe(cube, attribute="sx", time=1, value=1)
        cmds.setKeyframe(cube, attribute="sx", time=10, value=2)

        # Constrain position
        cmds.pointConstraint(locator, cube)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertIn(cube, analysis)
        self.assertTrue(analysis[cube].requires_bake)
        self.assertIn("sx", analysis[cube].already_keyed)
        self.assertIn("constraint", analysis[cube].driven_channels)

        # Should only bake constrained channels, not sx
        bake_channels = analysis[cube].all_driven_channels
        self.assertNotIn("sx", bake_channels)
        self.assertTrue(any(c in bake_channels for c in ["tx", "ty", "tz"]))

    def test_analyze_muted_constraint_skipped(self):
        """Verify muted constraints are not included in bake analysis."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="muted_cube")[0]
        locator = cmds.spaceLocator(name="muted_loc")[0]
        constraint = cmds.parentConstraint(locator, cube)[0]

        # Mute the constraint
        cmds.setAttr(f"{constraint}.nodeState", 1)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        # Should not require bake since constraint is muted
        if cube in analysis:
            self.assertFalse(analysis[cube].requires_bake)

    # -------------------------------------------------------------------------
    # Time Range Detection Tests
    # -------------------------------------------------------------------------

    def test_time_range_from_constraint_target(self):
        """Verify time range is detected from constraint target animation."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="range_cube")[0]
        locator = cmds.spaceLocator(name="range_loc")[0]
        cmds.parentConstraint(locator, cube)

        # Animate the locator (constraint target)
        cmds.setKeyframe(locator, attribute="tx", time=5, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=25, value=10)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()
        time_range = baker.get_time_range(analysis)

        self.assertEqual(time_range, (5, 25))

    def test_time_range_fallback_to_playback(self):
        """Verify fallback to playback range when no driver animation."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=100)

        cube = cmds.polyCube(name="fallback_cube")[0]
        locator = cmds.spaceLocator(name="fallback_loc")[0]
        cmds.parentConstraint(locator, cube)
        # No animation on locator

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()
        time_range = baker.get_time_range(analysis)

        self.assertEqual(time_range, (1, 100))

    # -------------------------------------------------------------------------
    # Bake Execution Tests
    # -------------------------------------------------------------------------

    def test_bake_creates_keyframes(self):
        """Verify baking creates keyframes on driven channels."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="bake_cube")[0]
        locator = cmds.spaceLocator(name="bake_loc")[0]
        cmds.pointConstraint(locator, cube)

        # Animate locator
        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        # delete_inputs is a base-layer behavior (ignored under the
        # nondestructive layer default).
        baker = SmartBake(
            objects=[cube],
            delete_inputs=True,
            use_override_layer=False,
            backup_file=False,
        )
        result = baker.execute()

        # Verify bake result
        self.assertIn(cube, result.baked)
        self.assertEqual(result.time_range, (1, 10))

        # Verify keyframes exist on cube now
        curves = cmds.listConnections(f"{cube}.tx", type="animCurve") or []
        self.assertTrue(len(curves) > 0)

        # Verify constraint was deleted
        constraints = cmds.ls(type="pointConstraint")
        self.assertEqual(len(constraints), 0)

    def test_bake_preserves_existing_keys(self):
        """Verify baking preserves keys outside bake range."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="preserve_cube")[0]
        locator = cmds.spaceLocator(name="preserve_loc")[0]

        # Pre-existing key on scale at frame -10 (outside bake range)
        cmds.setKeyframe(cube, attribute="sx", time=-10, value=2)

        # Constrain position
        cmds.pointConstraint(locator, cube)

        # Animate locator
        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        baker = SmartBake(objects=[cube], preserve_outside_keys=True)
        baker.execute()

        # Verify pre-existing key still exists
        key_times = cmds.keyframe(f"{cube}.sx", query=True, timeChange=True)
        self.assertIn(-10.0, key_times)

    # -------------------------------------------------------------------------
    # Edge Case Tests
    # -------------------------------------------------------------------------

    def test_empty_scene_no_objects(self):
        """Verify graceful handling of empty scene."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Empty scene with no transforms (only default cameras)

        baker = SmartBake(objects=[])
        result = baker.execute()

        self.assertFalse(result.success)
        self.assertEqual(len(result.baked), 0)

    def test_object_with_no_connections(self):
        """Verify objects with no incoming connections are skipped."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="isolated_cube")[0]
        # No constraints, no keys, nothing

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        # Should not appear in analysis at all (no requires_bake, no already_keyed)
        self.assertNotIn(cube, analysis)

    def test_deleted_object_during_bake(self):
        """Verify handling when referenced object no longer exists."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="deleted_cube")[0]
        locator = cmds.spaceLocator(name="del_loc")[0]
        cmds.pointConstraint(locator, cube)

        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        # Delete object and constraint before baking
        cmds.delete(cube)

        # Should handle gracefully without crashing
        try:
            result = baker.bake(analysis)
            # If it doesn't crash, object should be in skipped
            self.assertIn(cube, result.skipped)
        except Exception:
            # Some errors are expected when object is deleted
            pass

    def test_multiple_constraints_on_same_object(self):
        """Verify handling multiple constraints affecting same object."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="multi_const_cube")[0]
        loc1 = cmds.spaceLocator(name="loc1")[0]
        loc2 = cmds.spaceLocator(name="loc2")[0]

        # Point constraint for position, orient constraint for rotation
        cmds.pointConstraint(loc1, cube)
        cmds.orientConstraint(loc2, cube)

        cmds.setKeyframe(loc1, attribute="tx", time=1, value=0)
        cmds.setKeyframe(loc1, attribute="tx", time=20, value=10)
        cmds.setKeyframe(loc2, attribute="ry", time=5, value=0)
        cmds.setKeyframe(loc2, attribute="ry", time=15, value=90)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertTrue(analysis[cube].requires_bake)
        channels = analysis[cube].all_driven_channels
        # Should have both translate and rotate
        self.assertTrue(any(c in channels for c in ["tx", "ty", "tz"]))
        self.assertTrue(any(c in channels for c in ["rx", "ry", "rz"]))

    def test_constraint_chain(self):
        """Verify baking works with constraint chains (A constrains B constrains C)."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cubeA = cmds.polyCube(name="chainA")[0]
        cubeB = cmds.polyCube(name="chainB")[0]
        cubeC = cmds.polyCube(name="chainC")[0]

        # A -> B -> C chain
        cmds.parentConstraint(cubeA, cubeB)
        cmds.parentConstraint(cubeB, cubeC)

        # Animate the root
        cmds.setKeyframe(cubeA, attribute="tx", time=1, value=0)
        cmds.setKeyframe(cubeA, attribute="tx", time=10, value=10)

        baker = SmartBake(objects=[cubeB, cubeC])
        analysis = baker.analyze()

        self.assertIn(cubeB, analysis)
        self.assertIn(cubeC, analysis)

    def test_pairblend_intermediate_node(self):
        """Verify tracing through pairBlend nodes (IK/FK blend)."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="pairblend_cube")[0]
        locator = cmds.spaceLocator(name="pb_loc")[0]

        # Animate locator first so constraint creates pairBlend
        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        # Create constraint - when target has animation, pairBlend may be created
        cmds.parentConstraint(locator, cube)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        # Should detect the constraint (whether through pairBlend or direct)
        self.assertIn(cube, analysis)
        self.assertTrue(analysis[cube].requires_bake)

    def test_unitconversion_intermediate_node(self):
        """Verify tracing through unitConversion nodes."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create joint (uses degrees internally, radians in connections)
        joint = cmds.joint(name="test_joint")
        locator = cmds.spaceLocator(name="uc_loc")[0]
        cmds.orientConstraint(locator, joint)

        cmds.setKeyframe(locator, attribute="rx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="rx", time=10, value=45)

        baker = SmartBake(objects=[joint])
        analysis = baker.analyze()

        self.assertIn(joint, analysis)
        self.assertTrue(analysis[joint].requires_bake)

    def test_driven_key_with_animated_driver(self):
        """Verify driven key detection when driver has animation."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        driver = cmds.polyCube(name="sdk_driver")[0]
        driven = cmds.polyCube(name="sdk_driven")[0]

        # Set up driven key
        cmds.setAttr(f"{driver}.tx", 0)
        cmds.setAttr(f"{driven}.ty", 0)
        cmds.setDrivenKeyframe(f"{driven}.ty", currentDriver=f"{driver}.tx")
        cmds.setAttr(f"{driver}.tx", 10)
        cmds.setAttr(f"{driven}.ty", 5)
        cmds.setDrivenKeyframe(f"{driven}.ty", currentDriver=f"{driver}.tx")

        # Animate the driver
        cmds.setKeyframe(driver, attribute="tx", time=1, value=0)
        cmds.setKeyframe(driver, attribute="tx", time=20, value=10)

        baker = SmartBake(objects=[driven])
        analysis = baker.analyze()

        self.assertIn(driven, analysis)
        self.assertIn("driven_key", analysis[driven].driven_channels)

        # Time range should come from driver's animation
        time_range = baker.get_time_range(analysis)
        self.assertEqual(time_range, (1, 20))

    def test_expression_with_time_reference(self):
        """Verify expression detection with time-based expression."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="time_expr_cube")[0]
        cmds.expression(s=f"{cube}.ty = sin(time * 2) * 5", name="sine_expression")

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertIn(cube, analysis)
        self.assertIn("expression", analysis[cube].driven_channels)

    def test_scale_constraint(self):
        """Verify scale constraints are detected."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="scale_cube")[0]
        locator = cmds.spaceLocator(name="scale_loc")[0]
        cmds.scaleConstraint(locator, cube)

        cmds.setKeyframe(locator, attribute="sx", time=1, value=1)
        cmds.setKeyframe(locator, attribute="sx", time=10, value=2)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertIn(cube, analysis)
        self.assertTrue(analysis[cube].requires_bake)
        channels = analysis[cube].all_driven_channels
        self.assertTrue(any(c in channels for c in ["sx", "sy", "sz"]))

    def test_aim_constraint(self):
        """Verify aim constraints are detected."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="aim_cube")[0]
        target = cmds.polyCube(name="aim_target")[0]
        cmds.aimConstraint(target, cube)

        cmds.setKeyframe(target, attribute="tx", time=1, value=0)
        cmds.setKeyframe(target, attribute="tx", time=10, value=10)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        self.assertIn(cube, analysis)
        self.assertIn("constraint", analysis[cube].driven_channels)

    def test_bake_with_sample_by(self):
        """Verify sample_by parameter affects key density."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="sample_cube")[0]
        locator = cmds.spaceLocator(name="sample_loc")[0]
        cmds.pointConstraint(locator, cube)

        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        # Bake with sample_by=2 (every 2 frames)
        baker = SmartBake(objects=[cube], sample_by=2, delete_inputs=True)
        baker.execute()

        # Check key count - should be approximately (10-1)/2 + 1 = 5-6 keys
        key_times = cmds.keyframe(f"{cube}.tx", query=True, timeChange=True) or []
        # With sample_by=2 from frame 1-10, expect keys at 1,3,5,7,9 or similar
        self.assertLess(len(key_times), 10)

    def test_long_path_names(self):
        """Verify handling of long DAG path names with namespaces."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create nested hierarchy
        grp1 = cmds.group(empty=True, name="root_group")
        grp2 = cmds.group(empty=True, name="nested_group", parent=grp1)
        cube = cmds.polyCube(name="deeply_nested_cube")[0]
        cmds.parent(cube, grp2)
        locator = cmds.spaceLocator(name="path_loc")[0]

        # Get the full path
        full_path = cmds.ls(cube, long=True)[0]
        cmds.pointConstraint(locator, full_path)

        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        baker = SmartBake(objects=[full_path])
        analysis = baker.analyze()

        self.assertIn(full_path, analysis)

    def test_non_transform_objects_ignored(self):
        """Verify non-transform nodes don't cause errors."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="shape_test_cube")[0]
        shape = cmds.listRelatives(cube, shapes=True)[0]

        # Try to analyze the shape node (not a transform)
        baker = SmartBake(objects=[shape])
        baker.analyze()

        # Should handle gracefully - shape has no transform attrs
        # May or may not be in analysis, but shouldn't crash

    def test_optimize_keys_option(self):
        """Verify optimize_keys option calls AnimUtils.optimize_keys."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="optimize_cube")[0]
        locator = cmds.spaceLocator(name="opt_loc")[0]
        cmds.pointConstraint(locator, cube)

        # Create static animation on locator (stays at same position)
        cmds.setKeyframe(locator, attribute="tx", time=1, value=5)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=5)

        baker = SmartBake(objects=[cube], optimize_keys=True, delete_inputs=True)
        result = baker.execute()

        # Should have optimized field populated
        self.assertTrue(len(result.optimized) > 0 or cube in result.optimized)

    def test_optimize_keys_with_override_layer(self):
        """Verify optimize_keys finds and optimizes curves on an override layer.

        Bug: listConnections(plug, type='animCurve') doesn't traverse
        animBlendNode intermediaries, so baked curves on override layers
        were silently skipped.
        Fixed: 2026-03-07 — uses cmds.animLayer(layer, q=True, animCurves=True).
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="layer_opt_cube")[0]
        locator = cmds.spaceLocator(name="layer_opt_loc")[0]
        cmds.pointConstraint(locator, cube)

        # Create static animation on locator (stays at same position)
        # This will bake to constant keys → optimize should remove them
        cmds.setKeyframe(locator, attribute="tx", time=1, value=5)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=5)

        baker = SmartBake(
            objects=[cube],
            optimize_keys=True,
            use_override_layer=True,
            delete_inputs=False,
        )
        result = baker.execute()

        # Should have created an override layer
        self.assertIsNotNone(result.override_layer)
        self.assertTrue(cmds.objExists(result.override_layer))

        # Should have optimized the baked curves
        self.assertTrue(len(result.optimized) > 0)

        # Constraint should still exist (not deleted)
        constraints = cmds.ls(type="pointConstraint")
        self.assertTrue(len(constraints) > 0)

        # Clean up the layer
        cmds.delete(result.override_layer)

    def test_override_layer_cleanup_restores_scene(self):
        """Verify deleting the override layer restores the scene state."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="restore_cube")[0]
        locator = cmds.spaceLocator(name="restore_loc")[0]
        cmds.pointConstraint(locator, cube)

        # Animate locator
        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        # Get pre-bake value at frame 5
        cmds.currentTime(5)
        pre_bake_val = cmds.getAttr(f"{cube}.tx")

        baker = SmartBake(
            objects=[cube],
            use_override_layer=True,
            delete_inputs=False,
        )
        result = baker.execute()

        # Value should be the same (override layer reproduces constraint)
        cmds.currentTime(5)
        during_layer_val = cmds.getAttr(f"{cube}.tx")
        self.assertAlmostEqual(pre_bake_val, during_layer_val, places=2)

        # Delete the layer — scene should return to constraint-driven state
        cmds.delete(result.override_layer)

        # Constraint should still exist and drive the object
        constraints = cmds.ls(type="pointConstraint")
        self.assertTrue(len(constraints) > 0)

        cmds.currentTime(5)
        post_delete_val = cmds.getAttr(f"{cube}.tx")
        self.assertAlmostEqual(pre_bake_val, post_delete_val, places=2)

    def test_classmethod_run(self):
        """Verify SmartBake.run() classmethod works correctly."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="run_cube")[0]
        locator = cmds.spaceLocator(name="run_loc")[0]
        cmds.pointConstraint(locator, cube)

        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        # Use class method instead of instantiation
        result = SmartBake.run(objects=[cube], delete_inputs=True)

        self.assertTrue(result.success)
        self.assertIn(cube, result.baked)

    def test_bake_result_properties(self):
        """Verify BakeResult dataclass properties work correctly."""
        from mayatk.anim_utils.smart_bake._smart_bake import BakeResult

        # Empty result
        empty_result = BakeResult()
        self.assertEqual(empty_result.baked_count, 0)
        self.assertFalse(empty_result.success)

        # Result with baked objects
        result = BakeResult(baked={"obj1": ["tx"], "obj2": ["rx", "ry"]})
        self.assertEqual(result.baked_count, 2)
        self.assertTrue(result.success)

    def test_bake_analysis_properties(self):
        """Verify BakeAnalysis dataclass properties work correctly."""
        from mayatk.anim_utils.smart_bake._smart_bake import BakeAnalysis

        # Empty analysis
        empty = BakeAnalysis(object="test")
        self.assertFalse(empty.requires_bake)
        self.assertEqual(empty.all_driven_channels, [])

        # Analysis with driven channels
        analysis = BakeAnalysis(
            object="test",
            driven_channels={"constraint": ["tx", "ty"], "expression": ["rz"]},
        )
        self.assertTrue(analysis.requires_bake)
        channels = analysis.all_driven_channels
        self.assertEqual(len(channels), 3)
        self.assertIn("tx", channels)
        self.assertIn("rz", channels)

    def test_constraint_with_multiple_targets(self):
        """Verify constraints with multiple targets (blended) are handled."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="blend_cube")[0]
        loc1 = cmds.spaceLocator(name="blend_loc1")[0]
        loc2 = cmds.spaceLocator(name="blend_loc2")[0]

        # Parent constraint with two targets (blended)
        cmds.parentConstraint(loc1, loc2, cube)

        cmds.setKeyframe(loc1, attribute="tx", time=1, value=0)
        cmds.setKeyframe(loc1, attribute="tx", time=10, value=10)
        cmds.setKeyframe(loc2, attribute="tx", time=1, value=0)
        cmds.setKeyframe(loc2, attribute="tx", time=20, value=-10)

        baker = SmartBake(objects=[cube])
        time_range = baker.get_time_range()

        # Should span both targets' animation ranges
        self.assertEqual(time_range[0], 1)
        self.assertEqual(time_range[1], 20)

    def test_delete_inputs_removes_constraints(self):
        """Verify delete_inputs removes constraint nodes after baking."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="delete_test_cube")[0]
        locator = cmds.spaceLocator(name="del_test_loc")[0]
        constraint = cmds.parentConstraint(locator, cube)[0]

        cmds.setKeyframe(locator, attribute="tx", time=1, value=0)
        cmds.setKeyframe(locator, attribute="tx", time=10, value=10)

        baker = SmartBake(
            objects=[cube],
            delete_inputs=True,
            use_override_layer=False,
            backup_file=False,
        )
        result = baker.execute()

        # Constraint should be deleted
        self.assertFalse(cmds.objExists(constraint))
        self.assertIn(constraint, result.deleted)

    def test_delete_inputs_removes_expressions(self):
        """Verify delete_inputs removes expression nodes after baking."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="expr_del_cube")[0]
        expr = cmds.expression(s=f"{cube}.ty = time * 2", name="test_expr")

        cmds.playbackOptions(minTime=1, maxTime=10)

        baker = SmartBake(
            objects=[cube],
            delete_inputs=True,
            use_override_layer=False,
            backup_file=False,
        )
        baker.execute()

        # Expression should be deleted
        self.assertFalse(cmds.objExists(expr))

    def test_visibility_channel(self):
        """Verify visibility channel can be baked from expressions."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="vis_cube")[0]
        # Expression that toggles visibility based on time
        cmds.expression(s=f"{cube}.visibility = (frame % 2 == 0)")

        cmds.playbackOptions(minTime=1, maxTime=10)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        if cube in analysis:
            channels = analysis[cube].all_driven_channels
            self.assertIn("v", channels)

    # -------------------------------------------------------------------------
    # Unity Export Completeness Tests
    # -------------------------------------------------------------------------

    def test_joints_included_in_default_query(self):
        """Verify joints are included when querying all objects for baking."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create a joint chain
        cmds.select(clear=True)
        j1 = cmds.joint(name="joint1", position=(0, 0, 0))
        j2 = cmds.joint(name="joint2", position=(0, 2, 0))
        j3 = cmds.joint(name="joint3", position=(0, 4, 0))

        # Also create a transform
        cube = cmds.polyCube(name="test_cube")[0]

        baker = SmartBake()
        objects = baker._get_objects()

        # Should include both transforms and joints
        self.assertIn(cmds.ls(j1, long=True)[0], objects)
        self.assertIn(cmds.ls(j2, long=True)[0], objects)
        self.assertIn(cmds.ls(j3, long=True)[0], objects)
        # Note: cube transform should also be included
        cube_long = cmds.ls(cube, long=True)[0]
        self.assertIn(cube_long, objects)

    def test_get_objects_no_duplicates(self):
        """Default object query must not list joints twice.

        Bug: ls(type='transform') already includes joints (joint derives
        from transform), so appending a separate ls(type='joint') query
        duplicated every joint and analyzed each twice.
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.select(clear=True)
        cmds.joint(name="dup_joint1", position=(0, 0, 0))
        cmds.joint(name="dup_joint2", position=(0, 2, 0))
        cmds.polyCube(name="dup_cube")

        objects = SmartBake()._get_objects()
        self.assertEqual(
            len(objects), len(set(objects)), f"duplicate entries in {objects}"
        )

    def test_baked_channels_merge_vis_and_transform(self):
        """An object baked in BOTH the inherited-visibility pass and the
        standard channel pass must report the union of its baked channels.

        Bug: phase 2 assigned result.baked[obj] = channels, clobbering the
        ["v"] entry phase 1 recorded for the same object.
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        parent = cmds.group(empty=True, name="merge_parent")
        child_short = cmds.polyCube(name="merge_child")[0]
        cmds.parent(child_short, parent)
        child = cmds.ls(child_short, long=True)[0]

        # Parent toggles visibility (inherited-vis pass picks this up).
        cmds.setKeyframe(parent, attribute="visibility", time=3, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=6, value=1)

        # Child is also constraint-driven (standard pass picks this up).
        loc = cmds.spaceLocator(name="merge_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        cmds.pointConstraint(loc, child)

        result = SmartBake(objects=[child], bake_inherited_visibility=True).execute()

        baked_channels = result.baked.get(child, [])
        self.assertIn("v", baked_channels, f"vis channel lost: {baked_channels}")
        self.assertTrue(
            any(c in baked_channels for c in ("tx", "ty", "tz")),
            f"translate channels missing: {baked_channels}",
        )

    def test_ik_chain_detection(self):
        """Verify joints in IK chains are detected as needing bake."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create a joint chain
        cmds.select(clear=True)
        j1 = cmds.joint(name="ik_joint1", position=(0, 0, 0))
        j2 = cmds.joint(name="ik_joint2", position=(2, 0, 0))
        j3 = cmds.joint(name="ik_joint3", position=(4, 0, 0))

        # Create IK handle from j1 to j3
        cmds.ikHandle(
            name="test_ikHandle", startJoint=j1, endEffector=j3, solver="ikRPsolver"
        )[0]

        baker = SmartBake(objects=[j1, j2, j3])
        analysis = baker.analyze()

        # All joints in the IK chain should need rotation baking
        for joint in [j1, j2]:  # End joint may not be in chain depending on solver
            if joint in analysis:
                self.assertIn("ik", analysis[joint].driven_channels)
                # Should mark rotation channels
                self.assertTrue(
                    any(
                        ch in ["rx", "ry", "rz"]
                        for ch in analysis[joint].driven_channels.get("ik", [])
                    )
                )

    def test_motion_path_detection(self):
        """Verify objects attached to motion paths are detected."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create a curve path
        curve = cmds.curve(
            name="path_curve",
            degree=3,
            point=[(0, 0, 0), (2, 2, 0), (4, 0, 0), (6, 2, 0)],
        )

        # Create object to attach
        cube = cmds.polyCube(name="path_cube")[0]

        # Attach to path
        cmds.pathAnimation(cube, curve, fractionMode=True, startTimeU=1, endTimeU=30)

        cmds.playbackOptions(minTime=1, maxTime=30)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        # Cube should be detected as driven by motion path
        self.assertIn(cube, analysis)
        self.assertIn("motion_path", analysis[cube].driven_channels)

    def test_blend_shape_sdk_detection(self):
        """Verify blend shapes driven by SDKs are detected."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create base and target meshes
        base = cmds.polyCube(name="bs_base")[0]
        target = cmds.polyCube(name="bs_target")[0]

        # Modify target to create a blend shape target
        cmds.select(f"{target}.vtx[*]")
        cmds.move(0, 1, 0, relative=True)

        # Create blend shape
        blend_shape = cmds.blendShape(target, base, name="test_blendShape")[0]

        # Delete target (not needed anymore)
        cmds.delete(target)

        # Create driver cube and set up driven key on blend shape weight
        driver = cmds.polyCube(name="bs_driver")[0]
        cmds.setAttr(f"{blend_shape}.{target}", 0)
        cmds.setDrivenKeyframe(f"{blend_shape}.{target}", currentDriver=f"{driver}.tx")
        cmds.setAttr(f"{driver}.tx", 10)
        cmds.setAttr(f"{blend_shape}.{target}", 1)
        cmds.setDrivenKeyframe(f"{blend_shape}.{target}", currentDriver=f"{driver}.tx")

        # Set up time animation on driver
        cmds.setKeyframe(driver, attribute="tx", time=1, value=0)
        cmds.setKeyframe(driver, attribute="tx", time=30, value=10)

        cmds.playbackOptions(minTime=1, maxTime=30)

        baker = SmartBake(objects=[base], bake_blend_shapes=True)
        analysis = baker.analyze()

        # Blend shape should be in analysis
        self.assertIn(blend_shape, analysis)
        self.assertIn("driven_key", analysis[blend_shape].driven_channels)

    def test_a_blend_shape_in_front_of_a_skin_cluster_bakes(self):
        """A face's blend shape sits in front of its skinCluster, so it feeds
        the skinCluster, not the shape: a direct connection query of the shape
        missed it, and its driven weight was never baked."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        base = cmds.polyCube(name="skinned_base")[0]
        target = cmds.polyCube(name="skinned_target")[0]
        cmds.move(0, 1, 0, f"{target}.vtx[0:3]", relative=True)
        blend_shape = cmds.blendShape(target, base, name="face_blendShape")[0]
        cmds.delete(target)
        joint = cmds.joint(name="skinned_JNT")
        cmds.select(clear=True)
        cmds.skinCluster(joint, base, toSelectedBones=True)
        weight = f"{blend_shape}.{target}"
        driver = cmds.spaceLocator(name="face_driver")[0]
        cmds.setDrivenKeyframe(
            weight, currentDriver=f"{driver}.tx", driverValue=0, value=0
        )
        cmds.setDrivenKeyframe(
            weight, currentDriver=f"{driver}.tx", driverValue=10, value=1
        )
        cmds.setKeyframe(driver, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(driver, attribute="translateX", time=10, value=10)
        cmds.playbackOptions(minTime=1, maxTime=10)

        result = SmartBake(objects=[base], use_override_layer=False).execute()

        self.assertIn(blend_shape, result.baked)
        self.assertEqual(
            cmds.nodeType(
                cmds.listConnections(weight, source=True, destination=False)[0]
            ),
            "animCurveTU",
            "the weight is keyed in time",
        )
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(weight), 1.0, places=3)

    def test_animation_layer_passthrough(self):
        """Verify animation layers are traced through properly."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="layer_cube")[0]

        # Create animation layer
        base_layer = cmds.animLayer("BaseAnimation")
        cmds.animLayer(base_layer, edit=True, addSelectedObjects=True)

        # Key on the layer
        cmds.setKeyframe(cube, attribute="tx", time=1, value=0)
        cmds.setKeyframe(cube, attribute="tx", time=30, value=10)

        cmds.playbackOptions(minTime=1, maxTime=30)

        baker = SmartBake(objects=[cube])
        analysis = baker.analyze()

        # Should detect animation (either as keyed or driven through layer)
        if cube in analysis:
            has_keys = bool(analysis[cube].already_keyed)
            has_driven = bool(analysis[cube].driven_channels)
            self.assertTrue(has_keys or has_driven)

    def test_multiply_divide_passthrough(self):
        """Verify connections through multiplyDivide nodes are traced."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create a multiply/divide setup
        driver = cmds.polyCube(name="mult_driver")[0]
        driven = cmds.polyCube(name="mult_driven")[0]
        mult_node = cmds.createNode("multiplyDivide", name="test_mult")

        # Connect: driver.tx -> mult.input1X -> driven.ty
        cmds.connectAttr(f"{driver}.tx", f"{mult_node}.input1X")
        cmds.setAttr(f"{mult_node}.input2X", 2)  # Double the value
        cmds.connectAttr(f"{mult_node}.outputX", f"{driven}.ty")

        # Key the driver
        cmds.setKeyframe(driver, attribute="tx", time=1, value=0)
        cmds.setKeyframe(driver, attribute="tx", time=30, value=5)

        cmds.playbackOptions(minTime=1, maxTime=30)

        baker = SmartBake(objects=[driven])
        analysis = baker.analyze()

        # Driven should be detected as having keyed animation (traced through mult)
        self.assertIn(driven, analysis)
        # The tracing should find the keyframe source
        self.assertTrue(
            analysis[driven].already_keyed or analysis[driven].driven_channels
        )


@contextlib.contextmanager
def _refusing_layer_keys(*plugs):
    """Make the one-pass layer write's ``setKeyframe`` raise for *plugs*.

    ``_write_layer_samples`` keys each plug with ``setKeyframe -animLayer``. No
    real refusal reproduced -- constraint, utility-node, expression, driven-key,
    unitConversion, ``lockNode``, aliased, blendShape-alias, character-set and
    referenced plugs all took their keys (2026-09-15) -- so the tests that pin
    what a refusal does make one. Pass every spelling the write may use.
    """
    from unittest import mock

    refused = set(plugs)
    set_keyframe = cmds.setKeyframe

    def write(*args, **kwargs):
        name = str(args[0]).rsplit("|", 1)[-1] if args else ""
        if kwargs.get("animLayer") and name in refused:
            raise RuntimeError("refused by the test")
        return set_keyframe(*args, **kwargs)

    with mock.patch.object(cmds, "setKeyframe", side_effect=write):
        yield


class TestLayerBakeCorrectness(unittest.TestCase):
    """Layer-mode bakes must capture the driver's true per-frame motion.

    Regression: _create_override_layer pre-registered the bake attributes
    onto the fresh layer (create_animation_layer(attributes=...)) before
    bakeResults(destinationLayer=...) targeted it. That combination writes a
    flat constant — the value live at registration time — at every sampled
    frame, so a constrained object read back motionless WHILE baked (and the
    scene exporter's FBX pass, which samples the evaluated scene with the
    layer live, exported flat animation). bakeResults must be handed an
    EMPTY layer and wire the attributes itself.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        from maya import cmds

        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=10)

    def tearDown(self):
        if self.maya_available:
            from maya import cmds

            cmds.file(new=True, force=True)

    def test_layer_bake_matches_driver_motion_while_live(self):
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="lbc_cube")[0]
        loc = cmds.spaceLocator(name="lbc_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        cmds.parentConstraint(loc, cube)

        result = SmartBake(objects=[cube]).execute()
        self.assertTrue(result.success)
        self.assertTrue(cmds.objExists(result.override_layer))

        # WHILE the layer is live, the cube must track the locator exactly —
        # including mid-range frames whose value depends on the locator's
        # own (auto/spline) tangent shape, not a hardcoded linear ramp.
        for frame in (1, 3, 5, 7, 10):
            cmds.currentTime(frame)
            self.assertAlmostEqual(
                cmds.getAttr(f"{cube}.tx"),
                cmds.getAttr(f"{loc}.tx"),
                places=3,
                msg=f"baked cube diverges from driver at frame {frame}",
            )

        # And the layer's baked curve itself must not be a flat constant.
        layer_curves = (
            cmds.animLayer(result.override_layer, query=True, animCurves=True) or []
        )
        self.assertTrue(layer_curves)
        tx_curves = [c for c in layer_curves if "translateX" in c]
        self.assertTrue(tx_curves, f"no translateX curve on layer: {layer_curves}")
        values = cmds.keyframe(tx_curves[0], query=True, valueChange=True) or []
        self.assertGreater(
            len(set(round(v, 4) for v in values)),
            1,
            f"baked layer curve is a flat constant: {values}",
        )

    def test_a_layer_bake_is_one_undo_step(self):
        """Undo removes the layer bake, and redo writes every key back.

        The keys go onto each layer curve through ``MFnAnimCurve.addKeys`` and
        need no recording: the ``setKeyframe`` that made the curve takes it away
        on undo, keys and all, and puts the same curve back on redo (measured
        with the recorder off).
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.undoInfo(state=True, infinity=True)
        cube = cmds.polyCube(name="undo_lbc_cube")[0]
        loc = cmds.spaceLocator(name="undo_lbc_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        cmds.parentConstraint(loc, cube)
        prior = cmds.polyCube(name="undo_lbc_prior")[0]
        cmds.setAttr(f"{prior}.translateZ", 9.0)

        layer = SmartBake(objects=[cube]).execute().override_layer

        def layer_keys():
            if not cmds.objExists(layer):
                return None
            return sorted(
                (curve, cmds.keyframe(curve, query=True, keyframeCount=True))
                for curve in cmds.animLayer(layer, query=True, animCurves=True) or []
            )

        baked = layer_keys()
        self.assertTrue(
            baked and all(count > 1 for _curve, count in baked), f"fixture: {baked}"
        )
        cmds.undo()
        self.assertIsNone(layer_keys(), "the undo left the layer")
        self.assertEqual(
            cmds.getAttr(f"{prior}.translateZ"),
            9.0,
            "the undo reverted the edit BEFORE the bake",
        )
        cmds.redo()
        self.assertEqual(layer_keys(), baked, "one redo writes every key back")

    def test_a_plug_the_layer_write_refuses_is_reported_skipped(self):
        """The one-pass layer bake reports what it KEYED, as the ``bakeResults``
        path does. It filled ``result.baked`` when it sampled, before
        ``_write_layer_samples`` ran, and a plug that write refuses only warns
        -- so an object left without layer keys on a channel was still reported
        baked (2026-09-15). An object whose every plug took its keys stays
        baked."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc = cmds.spaceLocator(name="refuse_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        refused = cmds.polyCube(name="refuse_cube")[0]
        keyed = cmds.polyCube(name="refuse_keyed")[0]
        for cube in (refused, keyed):
            cmds.parentConstraint(loc, cube)

        with _refusing_layer_keys(f"{refused}.translateX", f"{refused}.tx"):
            result = SmartBake(objects=[refused, keyed]).execute()

        def leaves(names):
            return {str(name).rsplit("|", 1)[-1] for name in names}

        self.assertIn(keyed, leaves(result.baked))
        self.assertNotIn(
            refused, leaves(result.baked), "reported baked without its keys"
        )
        self.assertIn(refused, leaves(result.skipped))

    def test_a_plug_the_layer_write_refuses_keeps_its_own_motion(self):
        """A plug ``_write_layer_samples`` could not key must not stay on the
        layer. The write adds every plug before it keys any, and a member with
        no curve is not neutral: its blend node holds the value live when the
        plug joined, at full weight, so the refused channel stood frozen while
        the layer was live -- in a fresh mayapy a constrained ``translateX``
        read one value at every frame while its driver ran 0 to 5
        (2026-09-15). No real refusal reproduced, so a mock refuses one."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc = cmds.spaceLocator(name="frozen_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        refused = cmds.polyCube(name="frozen_cube")[0]
        keyed = cmds.polyCube(name="frozen_keyed")[0]
        for cube in (refused, keyed):
            cmds.parentConstraint(loc, cube)
        plug = f"{refused}.translateX"
        frames = (1, 3, 5, 7, 10)

        def motion():
            values = []
            for frame in frames:
                cmds.currentTime(frame)
                values.append(cmds.getAttr(plug))
            return values

        driven = motion()
        self.assertGreater(len({round(v, 4) for v in driven}), 1, "fixture: it moves")

        with _refusing_layer_keys(plug, f"{refused}.tx"):
            result = SmartBake(objects=[refused, keyed]).execute()

        layer = result.override_layer
        self.assertTrue(layer and cmds.objExists(layer), "fixture: the layer is live")
        for frame, before, after in zip(frames, driven, motion()):
            self.assertAlmostEqual(
                after, before, places=4, msg=f"frame {frame}: the refused plug froze"
            )
        members = {
            str(member).rsplit("|", 1)[-1]
            for member in cmds.animLayer(layer, query=True, attribute=True) or []
        }
        self.assertNotIn(plug, members, "a plug with no layer keys stayed a member")
        self.assertIn(f"{keyed}.translateX", members, "only the refused plug leaves")
        self.assertIn(refused, {str(n).rsplit("|", 1)[-1] for n in result.skipped})

    def test_one_pass_layer_bake_matches_bakeresults_key_for_key(self):
        """The om2 one-pass layer bake must write what ``bakeResults`` writes.

        Pinned on the two behaviors it reproduces rather than inherits: a
        rotation whose driver winds past 360 degrees is unwrapped exactly as
        ``-minimizeRotation`` does, and an IK-solved joint rotation -- a plug
        with no incoming connection, which ``bakeResults`` keys only in a
        simulation bake -- gets the solver's values on both paths (it got no
        curve on either until 2026-12-03). Measured first on a production
        assembly (1,220,658 keys, worst 5.7e-14). Added: 2026-09-12
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        attrs = ("tx", "ty", "tz", "rx", "ry", "rz")

        def rig(prefix):
            loc = cmds.spaceLocator(name=f"{prefix}_loc")[0]
            for frame, (tx, ry) in {
                1: (0, 0),
                4: (3, 170),
                7: (1, 350),
                10: (5, 700),
            }.items():
                cmds.setKeyframe(loc, attribute="translateX", time=frame, value=tx)
                cmds.setKeyframe(loc, attribute="rotateY", time=frame, value=ry)
            cube = cmds.polyCube(name=f"{prefix}_cube")[0]
            cmds.parentConstraint(loc, cube)
            cmds.select(clear=True)
            joints = [
                cmds.joint(name=f"{prefix}_j{i}", position=pos)
                for i, pos in enumerate([(0, 0, 0), (0, 2, 1), (0, 4, 0)])
            ]
            handle = cmds.ikHandle(
                startJoint=joints[0], endEffector=joints[-1], name=f"{prefix}_ik"
            )[0]
            cmds.setKeyframe(handle, attribute="translateZ", time=1, value=0)
            cmds.setKeyframe(handle, attribute="translateZ", time=10, value=2)
            return [cube] + joints[:-1]

        def bake(prefix, one_pass):
            nodes = rig(prefix)
            prior = SmartBake.SAMPLE_LAYER_BAKE
            SmartBake.SAMPLE_LAYER_BAKE = one_pass
            try:
                result = SmartBake(objects=nodes).execute()
            finally:
                SmartBake.SAMPLE_LAYER_BAKE = prior
            out = {}
            for node in nodes:
                for attr in attrs:
                    curve = cmds.animLayer(
                        result.override_layer,
                        query=True,
                        findCurveForPlug=f"{node}.{attr}",
                    )
                    key = (node.split("_", 1)[1], attr)
                    out[key] = (
                        (
                            cmds.keyframe(curve[0], query=True, timeChange=True),
                            cmds.keyframe(curve[0], query=True, valueChange=True),
                            cmds.keyTangent(curve[0], query=True, inTangentType=True),
                            cmds.keyTangent(curve[0], query=True, outTangentType=True),
                        )
                        if curve
                        else None
                    )
            return out

        reference = bake("ref", one_pass=False)
        fast = bake("fast", one_pass=True)
        self.assertEqual(set(reference), set(fast))
        keyed = [k for k, v in reference.items() if v is not None]
        self.assertIn(("cube", "ry"), keyed, "fixture: the constraint must bake")
        self.assertIn(("j0", "rx"), keyed, "the chain's solved rotations are keyed")
        self.assertEqual(
            keyed,
            [k for k, v in fast.items() if v is not None],
            "the two paths must key the same plugs",
        )
        for key in keyed:
            times_a, values_a, in_a, out_a = reference[key]
            times_b, values_b, in_b, out_b = fast[key]
            self.assertEqual(times_a, times_b, key)
            self.assertEqual((in_a, out_a), (in_b, out_b), key)
            for a, b in zip(values_a, values_b):
                self.assertAlmostEqual(
                    a, b, places=6, msg=f"{key}: {values_a} vs {values_b}"
                )


class TestNondestructiveRestore(unittest.TestCase):
    """SmartBake restore manifest: bake() records, restore() reverses.

    Contract:
    - Every bake with restorable=True (default) pushes a session manifest
      persisted on the data_internal node (survives save/reopen).
    - SmartBake.restore() reverses the most recent session (LIFO) or a
      named one: deletes the override layer, unmutes drivers to their
      recorded states, re-enables IK handles, restores visibility curves
      and values, and reconnects/unstashes base-layer driver networks.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        from maya import cmds

        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=10)

    def tearDown(self):
        if self.maya_available:
            from maya import cmds

            cmds.file(new=True, force=True)

    # -- helpers ---------------------------------------------------------

    def _constraint_scene(self, prefix="ndr"):
        """Keyed locator parent-constraining a cube. Returns (cube, locator, constraint)."""
        from maya import cmds

        cube = cmds.polyCube(name=f"{prefix}_cube")[0]
        loc = cmds.spaceLocator(name=f"{prefix}_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        constraint = cmds.parentConstraint(loc, cube)[0]
        return cube, loc, constraint

    def _sdk_scene(self, prefix="sdk"):
        """SDK driver.tx -> driven.ty (0->0, 10->5), driver keyed over time."""
        from maya import cmds

        driver = cmds.polyCube(name=f"{prefix}_driver")[0]
        driven = cmds.polyCube(name=f"{prefix}_driven")[0]
        cmds.setDrivenKeyframe(
            f"{driven}.ty", currentDriver=f"{driver}.tx", driverValue=0, value=0
        )
        cmds.setDrivenKeyframe(
            f"{driven}.ty", currentDriver=f"{driver}.tx", driverValue=10, value=5
        )
        cmds.setKeyframe(driver, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(driver, attribute="translateX", time=10, value=10)
        return driver, driven

    # -- session recording -----------------------------------------------

    def test_default_is_override_layer(self):
        """Nondestructive layer mode is the default."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        self.assertTrue(SmartBake().use_override_layer)

    def test_bake_records_session(self):
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore
        from mayatk.node_utils.data_nodes import DataNodes

        cube, loc, constraint = self._constraint_scene()
        result = SmartBake(objects=[cube]).execute()

        self.assertTrue(result.success)
        self.assertIsNotNone(result.session_id)
        self.assertIn(result.session_id, SmartBake.list_sessions())
        # Manifest persists on data_internal (never data_export).
        self.assertTrue(DataNodes.read(ptk.Scope.PRIVATE, BakeSessionStore.ATTR))
        if cmds.objExists(DataNodes.EXPORT):
            self.assertFalse(
                cmds.attributeQuery(
                    BakeSessionStore.ATTR, node=DataNodes.EXPORT, exists=True
                )
            )

    def test_restore_layer_mode(self):
        """Restore deletes the override layer and pops the session."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene()
        result = SmartBake(objects=[cube]).execute()
        self.assertTrue(cmds.objExists(result.override_layer))

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        self.assertFalse(cmds.objExists(result.override_layer))
        self.assertEqual(SmartBake.list_sessions(), [])
        # Constraint still drives the cube.
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(f"{cube}.tx"), 5.0, places=3)

    def test_restore_takes_the_root_layer_the_bake_made(self):
        """REGRESSION: Maya makes its root layer (BaseAnimation) with a scene's first animation layer and keeps it
        when that layer is deleted, so a scene with no layers had one after an export that baked (measured
        2026-11-30 on a recorded export: layers [] before, ['BaseAnimation'] after). A root layer that stood before
        the bake is the scene's own, and stays. Fixed: 2026-11-30"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene()
        self.assertEqual(cmds.ls(type="animLayer"), [])
        SmartBake(objects=[cube]).execute()
        self.assertTrue(
            cmds.ls(type="animLayer"),
            "the case: the bake made its layer, and Maya the root with it",
        )
        self.assertTrue(SmartBake.restore().success)
        self.assertEqual(
            cmds.ls(type="animLayer"), [], "no layer of the bake's is left"
        )

        own = cmds.animLayer(
            "ARTIST_LAYER"
        )  # the scene's own layer: Maya makes the root with it
        root = cmds.animLayer(query=True, root=True)
        SmartBake(objects=[cube]).execute()
        self.assertTrue(SmartBake.restore().success)
        self.assertEqual(
            sorted(cmds.ls(type="animLayer")),
            sorted([root, own]),
            "the scene's own layers stay",
        )

        cmds.delete(
            own
        )  # the scene's root, left empty by its last layer: Maya keeps it
        self.assertEqual(cmds.ls(type="animLayer"), [root])
        SmartBake(objects=[cube]).execute()
        self.assertTrue(SmartBake.restore().success)
        self.assertEqual(
            cmds.ls(type="animLayer"), [root], "an empty root the scene had stays"
        )

    def test_the_root_the_bake_made_goes_however_its_layer_goes(self):
        """Review of the release (2026-11-30): the root stayed when the bake's layer was deleted by hand before the
        restore, and when two bakes were restored oldest first (the second never knew the first made it). Added:
        2026-11-30"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene()
        result = SmartBake(objects=[cube]).execute()
        cmds.delete(result.override_layer)  # by hand
        SmartBake.restore()
        self.assertEqual(
            cmds.ls(type="animLayer"),
            [],
            "its layer gone first: the restore still takes the root",
        )

        first = SmartBake(objects=[cube]).execute()
        second = SmartBake(objects=[cube]).execute()
        self.assertTrue(SmartBake.restore(first.session_id).success)
        self.assertTrue(
            cmds.ls(type="animLayer"),
            "the second bake's layer still stands under the root",
        )
        self.assertTrue(SmartBake.restore(second.session_id).success)
        self.assertEqual(
            cmds.ls(type="animLayer"), [], "restored oldest first, the root still goes"
        )

    # -- IK (latent-bug regression) ---------------------------------------

    def test_an_ik_chain_bakes_to_its_keys_on_every_path(self):
        """A solver writes an IK chain's rotations with no wire to follow, and
        ``bakeResults`` keys such a plug only in a ``simulation`` bake: every
        path keyed nothing for one (0 channels, measured) and reported it
        baked -- the layer test passed on the live solver -- so a base-layer
        bake with ``delete_inputs`` deleted the handle and dropped the chain to
        its rest pose. Every path keys the chain now, a stretchy joint's own
        group too, baked after another group of the same chain, and hands it
        to its keys (``ikBlend`` 0, as ``-disableImplicitControl`` does); the
        restore hands it back to its solver. Fixed: 2026-12-03"""
        from unittest import mock

        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        def pose(joints, frames=(1, 5, 10)):
            out = []
            for frame in frames:
                cmds.currentTime(frame)
                out.append(
                    [
                        round(cmds.getAttr(f"{j}.rotate{a}"), 3)
                        for j in joints
                        for a in "XYZ"
                    ]
                )
            return out

        for layer, sampled, delete in (
            (True, True, False),
            (True, False, False),
            (False, False, False),
            (False, False, True),
        ):
            with self.subTest(layer=layer, sampled=sampled, delete_inputs=delete):
                cmds.file(new=True, force=True)
                cmds.playbackOptions(minTime=1, maxTime=10)
                j1 = cmds.joint(position=(0, 0, 0))
                j2 = cmds.joint(position=(2, 0, 0))
                j3 = cmds.joint(position=(4, 0, 0))
                handle = cmds.ikHandle(startJoint=j1, endEffector=j3)[0]
                cmds.setKeyframe(handle, attribute="translateY", time=1, value=0)
                cmds.setKeyframe(handle, attribute="translateY", time=10, value=3)
                # A stretch drives j2's length: tx puts it in a group of its own.
                stretch = cmds.spaceLocator(name="stretch")[0]
                cmds.setKeyframe(stretch, attribute="translateX", time=1, value=2.0)
                cmds.setKeyframe(stretch, attribute="translateX", time=10, value=2.5)
                cmds.connectAttr(f"{stretch}.translateX", f"{j2}.translateX")
                live = pose([j1, j2])

                with mock.patch.object(SmartBake, "SAMPLE_LAYER_BAKE", sampled):
                    result = SmartBake(
                        objects=[j1, j2],
                        use_override_layer=layer,
                        delete_inputs=delete,
                        backup_file=False,
                    ).execute()
                for joint in (j1, j2):
                    self.assertLessEqual(
                        {"rx", "ry", "rz"},
                        set(result.baked.get(joint, ())),
                        result.describe(),
                    )
                if delete:  # the symptom: with its inputs deleted, the keys alone
                    self.assertEqual(pose([j1, j2]), live, "the chain kept its motion")
                    continue
                self.assertEqual(
                    cmds.getAttr(f"{handle}.ikBlend"), 0.0, "handed to its keys"
                )
                # The keys drive it: moving the handle moves nothing.
                cmds.setKeyframe(handle, attribute="translateY", time=10, value=1)
                self.assertEqual(
                    pose([j1, j2]), live, "the keys hold the solved motion"
                )

                self.assertTrue(SmartBake.restore().success)
                self.assertEqual(cmds.getAttr(f"{handle}.ikBlend"), 1.0)
                self.assertTrue(
                    cmds.isConnected(f"{stretch}.translateX", f"{j2}.translateX")
                )
                self.assertNotEqual(
                    pose([j1, j2], frames=(10,)),
                    live[-1:],
                    "the solver drives it again",
                )

    # -- driver muting -----------------------------------------------------

    def test_mute_states_restored(self):
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene()
        SmartBake(objects=[cube], mute_drivers=True).execute()
        self.assertEqual(cmds.getAttr(f"{constraint}.nodeState"), 2)

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        self.assertEqual(cmds.getAttr(f"{constraint}.nodeState"), 0)

    def test_mute_drivers_leaves_a_skipped_objects_driver_running(self):
        """``mute_drivers`` mutes only the drivers of what the bake keyed.

        A skipped object still moves by its drivers alone, and a blocked
        (nodeState 2) driver froze it until restore -- on origin/main's
        ``bakeResults`` path and on the one-pass layer path alike (2026-09-15).
        The plug is read by stepping time, the way playback and an export
        evaluate it. Read through ``getAttr -time`` first, mayapy evaluates the
        blocked driver anyway and the plug follows it from then on, which hid
        the freeze (measured).
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        skipped, loc, skipped_driver = self._constraint_scene(prefix="live")
        baked = cmds.polyCube(name="live_baked")[0]
        baked_driver = cmds.parentConstraint(loc, baked)[0]
        plug = f"{skipped}.translateX"
        frames = (1, 3, 5, 7, 10)

        def motion():
            values = []
            for frame in frames:
                cmds.currentTime(frame)
                values.append(cmds.getAttr(plug))
            return values

        driven = motion()
        with _refusing_layer_keys(plug, f"{skipped}.tx"):
            result = SmartBake(objects=[skipped, baked], mute_drivers=True).execute()
        moved = motion()  # before any other read of the plug

        self.assertIn(skipped, result.skipped, "fixture: the refusal skips it")
        self.assertEqual(cmds.getAttr(f"{baked_driver}.nodeState"), 2, "fixture")
        for frame, before, after in zip(frames, driven, moved):
            self.assertAlmostEqual(
                after, before, places=4, msg=f"frame {frame}: the skipped object froze"
            )
        self.assertEqual(cmds.getAttr(f"{skipped_driver}.nodeState"), 0)
        self.assertEqual(result.muted_drivers, [baked_driver])

    # -- inherited visibility ----------------------------------------------

    def test_vis_hijack_original_curve_survives_restore(self):
        """Baking inherited vis onto a child with its OWN vis keys must not
        destroy the original animation once restored."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        parent = cmds.group(empty=True, name="vis_parent")
        child_short = cmds.polyCube(name="vis_child")[0]
        cmds.parent(child_short, parent)
        child = cmds.ls(child_short, long=True)[0]

        # Child's own show/hide animation.
        cmds.setKeyframe(child, attribute="visibility", time=1, value=1)
        cmds.setKeyframe(child, attribute="visibility", time=10, value=0)
        # Parent toggles visibility (inherited at runtime, invisible to FBX).
        cmds.setKeyframe(parent, attribute="visibility", time=3, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=6, value=1)

        result = SmartBake(objects=[child], bake_inherited_visibility=True).execute()
        self.assertIn("v", result.baked.get(child, []))
        # Bake merged keys into the child's curve (more than the original 2).
        baked_times = cmds.keyframe(f"{child}.visibility", query=True, timeChange=True)
        self.assertGreater(len(baked_times), 2)

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        times = cmds.keyframe(f"{child}.visibility", query=True, timeChange=True)
        values = cmds.keyframe(f"{child}.visibility", query=True, valueChange=True)
        self.assertEqual(times, [1.0, 10.0])
        self.assertEqual(values, [1.0, 0.0])

    def test_vis_static_value_restored(self):
        """A child with no vis curve gets its static value back and the baked
        curve removed."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        parent = cmds.group(empty=True, name="vis_parent2")
        child_short = cmds.polyCube(name="vis_child2")[0]
        cmds.parent(child_short, parent)
        child = cmds.ls(child_short, long=True)[0]
        cmds.setKeyframe(parent, attribute="visibility", time=3, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=6, value=1)

        SmartBake(objects=[child], bake_inherited_visibility=True).execute()
        self.assertTrue(
            cmds.listConnections(
                f"{child}.visibility", source=True, destination=False, type="animCurve"
            )
        )

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        self.assertFalse(
            cmds.listConnections(
                f"{child}.visibility", source=True, destination=False, type="animCurve"
            )
        )
        self.assertEqual(cmds.getAttr(f"{child}.visibility"), 1.0)

    def test_destructive_vis_bake_leaves_no_stash_nodes(self):
        """A non-restorable session (delete_inputs, base layer) must not
        stash visibility curves — restore() refuses such sessions, so the
        locked stash nodes could never be reclaimed and would leak into
        the scene permanently."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        parent = cmds.group(empty=True, name="leak_parent")
        child_short = cmds.polyCube(name="leak_child")[0]
        cmds.parent(child_short, parent)
        child = cmds.ls(child_short, long=True)[0]
        # Child's own vis keys — a stash would be the only way to reverse the
        # merge, and a non-restorable session has none, so this one is refused.
        cmds.setKeyframe(child, attribute="visibility", time=1, value=1)
        cmds.setKeyframe(child, attribute="visibility", time=10, value=0)
        # A sibling with no vis animation of its own still bakes here.
        plain_short = cmds.polyCube(name="leak_plain")[0]
        cmds.parent(plain_short, parent)
        plain = cmds.ls(plain_short, long=True)[0]
        cmds.setKeyframe(parent, attribute="visibility", time=3, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=6, value=1)

        result = SmartBake(
            objects=[child, plain],
            bake_inherited_visibility=True,
            use_override_layer=False,
            delete_inputs=True,
            backup_file=False,
        ).execute()
        self.assertIn("v", result.baked.get(plain, []))
        self.assertNotIn("v", result.baked.get(child, []))
        self.assertEqual(
            cmds.keyframe(f"{child}.visibility", query=True, timeChange=True),
            [1.0, 10.0],
            "an unreversible merge was written into the artist's own curve",
        )

        self.assertFalse(
            cmds.ls("*__smartBakeStash*"),
            "orphaned stash nodes left by a non-restorable session",
        )

        # delete_inputs must not treat ancestor vis curves/plugs as driver
        # inputs: the parent's own animation was never baked and must survive.
        parent_vis_times = cmds.keyframe(
            f"{parent}.visibility", query=True, timeChange=True
        )
        self.assertEqual(
            parent_vis_times,
            [3.0, 6.0],
            "delete_inputs destroyed the parent's visibility animation",
        )

    # -- base-layer (destructive-mode) round trips --------------------------

    def test_sdk_base_layer_round_trip(self):
        """Base-layer bake destroys the SDK curve in place; restore rebuilds it."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        driver, driven = self._sdk_scene()
        SmartBake(objects=[driven], use_override_layer=False).execute()
        # Confirm destruction: plug curve is now time-based.
        plug_curve = cmds.listConnections(
            f"{driven}.ty", source=True, destination=False
        )[0]
        self.assertTrue(cmds.nodeType(plug_curve).startswith("animCurveT"))

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        plug_curve = cmds.listConnections(
            f"{driven}.ty", source=True, destination=False, skipConversionNodes=True
        )[0]
        self.assertTrue(
            cmds.nodeType(plug_curve).startswith("animCurveU"),
            f"expected SDK curve back, got {cmds.nodeType(plug_curve)}",
        )
        # SDK relationship evaluates: driver at 10 -> driven.ty == 5.
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(f"{driven}.ty"), 5.0, places=3)

    def test_blendshape_sdk_base_layer_round_trip(self):
        """Blend-shape weight aliases must survive the base-layer
        snapshot/stash path (attributeQuery can't resolve alias attrs)."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        base = cmds.polyCube(name="bsr_base")[0]
        target = cmds.polyCube(name="bsr_target")[0]
        cmds.select(f"{target}.vtx[*]")
        cmds.move(0, 1, 0, relative=True)
        blend_shape = cmds.blendShape(target, base, name="bsr_blendShape")[0]
        cmds.delete(target)

        driver = cmds.polyCube(name="bsr_driver")[0]
        weight_plug = f"{blend_shape}.bsr_target"
        cmds.setDrivenKeyframe(
            weight_plug, currentDriver=f"{driver}.tx", driverValue=0, value=0
        )
        cmds.setDrivenKeyframe(
            weight_plug, currentDriver=f"{driver}.tx", driverValue=10, value=1
        )
        cmds.setKeyframe(driver, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(driver, attribute="translateX", time=10, value=10)

        result = SmartBake(objects=[base], use_override_layer=False).execute()
        self.assertIn(blend_shape, result.baked)

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        # SDK drives the weight again: driver at 10 -> weight == 1.
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(weight_plug), 1.0, places=3)

    def test_constraint_base_layer_round_trip(self):
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene(prefix="base")
        SmartBake(objects=[cube], use_override_layer=False).execute()
        self.assertTrue(
            cmds.listConnections(
                f"{cube}.tx", source=True, destination=False, type="animCurve"
            ),
            "expected baked curve on cube.tx",
        )

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        self.assertFalse(
            cmds.listConnections(
                f"{cube}.tx", source=True, destination=False, type="animCurve"
            ),
            "baked curve should be gone after restore",
        )
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(f"{cube}.tx"), 5.0, places=3)

    def _expression_scene(self):
        """Two locators, each driven by an expression of its own: a linear
        channel, and an angular one Maya feeds through a unitConversion."""
        from maya import cmds

        a = cmds.spaceLocator(name="expr_a_LOC")[0]
        b = cmds.spaceLocator(name="expr_b_LOC")[0]
        exprs = [
            cmds.expression(name="a_EXPR", string=f"{a}.ty = frame * 0.5;", object=a),
            cmds.expression(name="b_EXPR", string=f"{b}.ry = frame * 2;", object=b),
        ]
        return a, b, exprs

    def _assert_the_expressions_drive(self, a, b):
        from maya import cmds

        for plug in (f"{a}.ty", f"{b}.ry"):
            self.assertFalse(
                cmds.listConnections(
                    plug, source=True, destination=False, type="animCurve"
                ),
                f"a baked curve is left on {plug}",
            )
        cmds.currentTime(6)
        self.assertAlmostEqual(cmds.getAttr(f"{a}.ty"), 3.0, places=3)
        self.assertAlmostEqual(cmds.getAttr(f"{b}.ry"), 12.0, places=3)

    def test_an_expression_the_bake_empties_is_kept_muted_and_restored(self):
        """``bakeResults`` deletes an expression whose every output it bakes
        (measured, whatever ``disableImplicitControl`` says), so a restorable
        base-layer bake lost it for good: Restore reported success with the
        expression gone. It is held through the bake now, then muted, and
        Restore reconnects and unmutes it. Added: 2026-12-03"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        a, b, exprs = self._expression_scene()
        result = SmartBake(objects=[a, b], use_override_layer=False).execute()

        self.assertEqual([e for e in exprs if not cmds.objExists(e)], [])
        self.assertEqual(sorted(result.muted_drivers), sorted(exprs))
        for expr in exprs:
            self.assertEqual(cmds.getAttr(f"{expr}.nodeState"), 2)
            self.assertEqual(cmds.getAttr(f"{expr}.output", multiIndices=True), [0])
        self.assertEqual(cmds.ls(f"{SmartBake._EXPRESSION_HOLDER}*"), [])

        restore = SmartBake.restore()
        self.assertTrue(restore.success)
        self.assertEqual(restore.warnings, [])
        for expr in exprs:
            self.assertEqual(cmds.getAttr(f"{expr}.nodeState"), 0)
        self._assert_the_expressions_drive(a, b)

    def test_delete_inputs_lists_the_expressions_it_deletes(self):
        """``bakeResults`` had already deleted each expression ``delete_inputs``
        meant to, so ``result.deleted`` left them out. Added: 2026-12-03"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        a, b, exprs = self._expression_scene()
        result = SmartBake(
            objects=[a, b],
            use_override_layer=False,
            delete_inputs=True,
            backup_file=False,
        ).execute()

        self.assertEqual([e for e in exprs if cmds.objExists(e)], [])
        self.assertEqual(sorted(result.deleted), sorted(exprs))
        self.assertEqual(cmds.ls(f"{SmartBake._EXPRESSION_HOLDER}*"), [])

    def test_a_canceled_base_layer_bake_hands_its_expressions_back(self):
        """A base-layer bake stopped after ``bakeResults`` ran is rolled back
        from its manifest, which reconnects each expression: once there is
        one left to reconnect. Added: 2026-12-03"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        a, b, exprs = self._expression_scene()

        def stop_at_the_optimize(done, total, text):
            return False if text.startswith("Optimizing") else None

        with self.assertRaises(ptk.OperationCancelled):
            SmartBake(
                objects=[a, b], use_override_layer=False, optimize_keys="flat"
            ).execute(progress_callback=stop_at_the_optimize)

        self.assertEqual([e for e in exprs if not cmds.objExists(e)], [])
        for expr in exprs:
            self.assertEqual(cmds.getAttr(f"{expr}.nodeState"), 0)
        self.assertEqual(cmds.ls(f"{SmartBake._EXPRESSION_HOLDER}*"), [])
        self._assert_the_expressions_drive(a, b)

    def test_a_base_layer_bake_restores_the_math_between(self):
        """Bug: ``bakeResults`` deletes a utility node whose every output it bakes, so
        Restore could not reconnect what one drives: an object on a motion path (its
        ``addDoubleLinear``) or driven by two set driven keys (their ``blendWeighted``)
        stood still for good. Fixed: 2026-12-26"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        lead = cmds.spaceLocator(name="lead_LOC")[0]
        for channel, frame, value in (("tx", 1, 5), ("tx", 10, 9), ("ty", 1, 0), ("ty", 10, 2)):
            cmds.setKeyframe(lead, attribute=channel, time=frame, value=value)
        path = cmds.curve(name="ride_CRV", point=[(0, 0, 0), (3, 2, 0), (6, 0, 0), (9, 3, 1)])
        rider = cmds.spaceLocator(name="rider_LOC")[0]
        cmds.pathAnimation(rider, curve=path, follow=True, startTimeU=1, endTimeU=10)
        keyed = cmds.spaceLocator(name="keyed_LOC")[0]
        for driver, at, value in (("tx", 5, 1), ("tx", 9, 6), ("ty", 0, 0), ("ty", 2, 6)):
            cmds.setDrivenKeyframe(
                f"{keyed}.tz", currentDriver=f"{lead}.{driver}", driverValue=at, value=value
            )
        summed = cmds.spaceLocator(name="summed_LOC")[0]
        cmds.setAttr(f"{summed}.r", 10, 20, 30)
        double, total = (cmds.createNode(kind) for kind in ("multiplyDivide", "plusMinusAverage"))
        cmds.setAttr(f"{double}.input2", 2, 3, 4)
        cmds.connectAttr(f"{lead}.translate", f"{double}.input1")
        cmds.connectAttr(f"{double}.outputX", f"{total}.input1D[0]")
        cmds.connectAttr(f"{total}.output1D", f"{summed}.rotateY")
        cmds.connectAttr(f"{double}.output", f"{summed}.translate")
        moved = [rider, keyed, summed]

        def stands():
            placed = {}
            for frame in range(1, 11):
                cmds.currentTime(frame)
                for node in moved:
                    matrix = cmds.xform(node, query=True, worldSpace=True, matrix=True)
                    placed[node, frame] = [round(value, 4) + 0.0 for value in matrix]
            cmds.currentTime(1)
            return placed

        def wired():
            return {
                node: sorted(cmds.listConnections(node, source=True, destination=False, plugs=True) or [])
                for node in moved
            }

        stood, wires, nodes = stands(), wired(), set(cmds.ls())
        for turn in ("once", "twice"):
            for stop in (False, True):
                with self.subTest(baked=turn, stopped=stop):
                    bake = SmartBake(objects=moved, use_override_layer=False, optimize_keys="flat")
                    if stop:
                        with self.assertRaises(ptk.OperationCancelled):
                            bake.execute(progress_callback=lambda _at, _of, text: not text.startswith("Optim"))
                    else:
                        result = bake.execute()
                        self.assertEqual(sorted(result.baked), sorted(moved))
                        self.assertEqual(stands(), stood)
                        restore = SmartBake.restore(result.session_id)
                        self.assertEqual(restore.warnings, [])
                    self.assertEqual(wired(), wires)
                    self.assertEqual(stands(), stood)
                    self.assertEqual(
                        [n for n in set(cmds.ls()) ^ nodes if "data_internal" not in n], []
                    )

    def test_a_release_that_fails_never_hides_the_bakes_own_stop(self):
        """A release that raises (a locked or referenced expression) replaced
        the stop in flight: a cancel arrived as a RuntimeError."""
        from unittest import mock

        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        a, b, _ = self._expression_scene()

        def stop_at_the_bake(done, total, text):
            return False if text.startswith("Baking") else None

        with mock.patch.object(SmartBake, "_release_expressions", side_effect=RuntimeError("locked")):
            with self.assertRaises(ptk.OperationCancelled):
                SmartBake(objects=[a, b], use_override_layer=False).execute(
                    progress_callback=stop_at_the_bake
                )

    def test_a_release_that_fails_never_hides_a_holds_refusal(self):
        """A hold refused part-way releases the holds it made, and a release
        that raised there replaced the refusal with its own error.
        Fixed: 2026-12-04"""
        from unittest import mock

        from maya import cmds
        from mayatk.anim_utils.smart_bake import _smart_bake as sb

        a, b, _ = self._expression_scene()
        connect = cmds.connectAttr

        def refuse_every_hold(src, dst, *args, **kwargs):
            if ".hold[" in dst:
                raise RuntimeError("refused")
            return connect(src, dst, *args, **kwargs)

        with mock.patch.object(sb.cmds, "connectAttr", side_effect=refuse_every_hold):
            with mock.patch.object(
                sb.SmartBake, "_release_expressions", side_effect=RuntimeError("locked")
            ):
                with self.assertRaisesRegex(RuntimeError, "refused"):
                    sb.SmartBake(objects=[a, b], use_override_layer=False).execute()

    def test_a_hold_that_fails_part_way_holds_nothing(self):
        """The holder, with the holds made before the refusal, stayed in the
        scene, and no rollback knew of it: deleting it deletes what it holds."""
        from unittest import mock

        from maya import cmds
        from mayatk.anim_utils.smart_bake import _smart_bake as sb

        a, b, exprs = self._expression_scene()
        connect, holds = cmds.connectAttr, []

        def refuse_the_second_hold(src, dst, *args, **kwargs):
            if ".hold[" in dst:
                holds.append(dst)
                if len(holds) == 2:
                    raise RuntimeError("refused")
            return connect(src, dst, *args, **kwargs)

        with mock.patch.object(sb.cmds, "connectAttr", side_effect=refuse_the_second_hold):
            with self.assertRaises(RuntimeError):
                sb.SmartBake(objects=[a, b], use_override_layer=False).execute()
        self.assertEqual(cmds.ls(f"{sb.SmartBake._EXPRESSION_HOLDER}*"), [])
        for expr in exprs:
            self.assertTrue(cmds.objExists(expr), expr)
            self.assertEqual(cmds.getAttr(f"{expr}.output", multiIndices=True), [0])

    def test_a_stopped_bake_with_nothing_to_reverse_says_so(self):
        """A base-layer bake that records nothing to reverse (``delete_inputs``)
        is not rolled back when stopped part-way, and it said nothing: the
        panel read "canceled" over a scene half baked. It warns now, naming
        what it baked and the ways back. Fixed: 2026-12-03"""
        from unittest import mock

        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        a, b, _ = self._expression_scene()

        def stop_at_the_optimize(done, total, text):
            return False if text.startswith("Optimizing") else None

        backup = "C:/backups/shot_backup.ma"
        with mock.patch.object(SmartBake, "_save_backup", return_value=backup):
            with mock.patch.object(cmds, "warning") as warned:
                with self.assertRaises(ptk.OperationCancelled):
                    SmartBake(
                        objects=[a, b],
                        use_override_layer=False,
                        delete_inputs=True,
                        optimize_keys="flat",
                    ).execute(progress_callback=stop_at_the_optimize)

        said = " ".join(str(call) for call in warned.call_args_list)
        for words in ("not rolled back", a, "Ctrl+Z", backup):
            self.assertIn(words, said)

    # -- session semantics ---------------------------------------------------

    def test_lifo_restore_order(self):
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube_a, _, _ = self._constraint_scene(prefix="a")
        result_a = SmartBake(objects=[cube_a]).execute()
        cube_b, _, _ = self._constraint_scene(prefix="b")
        result_b = SmartBake(objects=[cube_b]).execute()

        SmartBake.restore()  # pops B
        self.assertFalse(cmds.objExists(result_b.override_layer))
        self.assertTrue(cmds.objExists(result_a.override_layer))
        SmartBake.restore()  # pops A
        self.assertFalse(cmds.objExists(result_a.override_layer))
        self.assertEqual(SmartBake.list_sessions(), [])

    def test_cross_session_restore(self):
        """The manifest persists in the scene file — restore works after reopen."""
        import os
        import tempfile
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene(prefix="xs")
        result = SmartBake(objects=[cube], mute_drivers=True).execute()
        layer = result.override_layer

        tmp_dir = tempfile.mkdtemp()
        scene_path = os.path.join(tmp_dir, "cross_session.ma")
        try:
            cmds.file(rename=scene_path)
            cmds.file(save=True, type="mayaAscii")
            cmds.file(new=True, force=True)
            cmds.file(scene_path, open=True, force=True)

            self.assertTrue(cmds.objExists(layer))
            restore = SmartBake.restore()
            self.assertTrue(restore.success)
            self.assertFalse(cmds.objExists(layer))
            self.assertEqual(cmds.getAttr(f"{constraint}.nodeState"), 0)
            cmds.currentTime(10)
            self.assertAlmostEqual(cmds.getAttr(f"{cube}.tx"), 5.0, places=3)
        finally:
            cmds.file(new=True, force=True)
            if os.path.exists(scene_path):
                os.remove(scene_path)
            os.rmdir(tmp_dir)

    def test_delete_inputs_marks_non_restorable(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene(prefix="del")
        result = SmartBake(
            objects=[cube],
            use_override_layer=False,
            delete_inputs=True,
            backup_file=False,  # explicit opt-out of the auto-backup
        ).execute()
        self.assertTrue(result.success)

        restore = SmartBake.restore()
        self.assertFalse(restore.success)
        self.assertTrue(restore.warnings)
        # The dead session is popped so older sessions stay reachable.
        self.assertEqual(SmartBake.list_sessions(), [])

    def test_restore_missing_layer_warns_gracefully(self):
        """A hand-deleted layer must not make restore raise."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene(prefix="gone")
        result = SmartBake(objects=[cube]).execute()
        cmds.delete(result.override_layer)

        restore = SmartBake.restore()  # must not raise
        self.assertEqual(SmartBake.list_sessions(), [])
        self.assertTrue(restore.warnings)

    def test_session_context_manager(self):
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube, loc, constraint = self._constraint_scene(prefix="ctx")
        with SmartBake.session(objects=[cube]) as result:
            self.assertTrue(result.success)
            self.assertTrue(cmds.objExists(result.override_layer))
        self.assertFalse(cmds.objExists(result.override_layer))
        self.assertEqual(SmartBake.list_sessions(), [])


class TestDriversTheBakeDoesNotOwn(unittest.TestCase):
    """``mute_drivers`` and ``delete_inputs`` act on a keyed object's drivers
    only where nothing else needs them.

    A DG driver can fan out: one expression writes two objects, one utility
    node feeds both. Muting or deleting it for the object baked froze the one
    the bake never touched. And the trace through a passthrough node reports
    the scene object at its head (a keyed locator) as the driver: a mute froze
    it, a delete removed it and every child under it (measured 2026-12-03).
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=10)

    def tearDown(self):
        if self.maya_available:
            cmds.file(new=True, force=True)

    FRAMES = (1, 4, 7, 10)

    def _scene(self):
        """``baked`` and ``other`` share an expression (tx) and a keyed
        locator through a multiplyDivide (ty); a child hangs under the
        locator; an orient constraint drives ``baked`` alone (its own driver:
        an expression would not do, as a base-layer ``bakeResults`` deletes
        an expression whose every output it replaced, measured)."""
        baked = cmds.polyCube(name="baked")[0]
        other = cmds.polyCube(name="other")[0]
        loc = cmds.spaceLocator(name="driver_LOC")[0]
        child = cmds.spaceLocator(name="child_LOC")[0]
        cmds.parent(child, loc)
        cmds.setKeyframe(loc, attribute="ty", time=1, value=0)
        cmds.setKeyframe(loc, attribute="ty", time=10, value=9)
        md = cmds.createNode("multiplyDivide", name="shared_MD")
        cmds.connectAttr(f"{loc}.ty", f"{md}.input1X")
        cmds.connectAttr(f"{md}.outputX", f"{baked}.ty")
        cmds.connectAttr(f"{md}.outputX", f"{other}.ty")
        shared = cmds.expression(
            s=f"{baked}.tx = frame; {other}.tx = frame * 2;", name="shared_EXPR"
        )
        aim = cmds.spaceLocator(name="aim_LOC")[0]
        cmds.setKeyframe(aim, attribute="ry", time=1, value=0)
        cmds.setKeyframe(aim, attribute="ry", time=10, value=90)
        own = cmds.orientConstraint(aim, baked)[0]
        return baked, other, shared, own

    def _motion(self, plugs):
        """Each plug's value per frame, read by stepping time (as playback
        and an export evaluate: ``getAttr -time`` evaluates a blocked
        driver anyway)."""
        values = []
        for frame in self.FRAMES:
            cmds.currentTime(frame)
            values.append([round(cmds.getAttr(p), 4) for p in plugs])
        return values

    def test_mute_drivers_keeps_a_shared_driver_and_a_scene_object(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        baked, other, shared, own = self._scene()
        plugs = [f"{other}.tx", f"{other}.ty"]
        driven = self._motion(plugs)

        result = SmartBake(objects=[baked], mute_drivers=True).execute()
        moved = self._motion(plugs)

        self.assertIn(baked, result.baked, "fixture: the cube bakes")
        self.assertEqual(moved, driven, "the unbaked cube froze")
        self.assertEqual(cmds.getAttr(f"{shared}.nodeState"), 0)
        self.assertEqual(cmds.getAttr("driver_LOC.nodeState"), 0)
        self.assertEqual(result.muted_drivers, [own], "its own driver is muted")
        self.assertEqual(sorted(result.kept_drivers), ["driver_LOC", shared])
        report = "\n".join(result.describe())
        self.assertIn(f"Kept {shared}: it also drives other", report)
        self.assertIn("Kept driver_LOC: a scene object", report)

    def test_delete_inputs_keeps_a_shared_driver_and_a_scene_object(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        baked, other, shared, own = self._scene()
        plugs = [f"{other}.tx", f"{other}.ty"]
        driven = self._motion(plugs)

        result = SmartBake(
            objects=[baked],
            delete_inputs=True,
            use_override_layer=False,
            backup_file=False,
        ).execute()
        moved = self._motion(plugs)

        self.assertIn(baked, result.baked, "fixture: the cube bakes")
        for node in ("driver_LOC", "child_LOC", shared):
            self.assertTrue(cmds.objExists(node), f"{node} was deleted")
        self.assertEqual(moved, driven, "the unbaked cube lost its drivers")
        self.assertFalse(cmds.objExists(own), "its own driver is deleted")
        self.assertEqual(result.deleted, [own])
        self.assertEqual(sorted(result.kept_drivers), ["driver_LOC", shared])

    def test_a_driver_it_cannot_mute_is_kept_and_named(self):
        """A driver whose ``nodeState`` is locked refuses the mute: it was
        dropped without a word, as if muted."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        baked, _, _, own = self._scene()
        cmds.setAttr(f"{own}.nodeState", lock=True)

        result = SmartBake(objects=[baked], mute_drivers=True).execute()

        self.assertEqual(result.muted_drivers, [])
        self.assertIn("could not mute it", result.kept_drivers.get(own, ""))
        self.assertIn(f"Kept {own}: could not mute it", "\n".join(result.describe()))

    def test_a_driver_it_cannot_delete_is_kept_and_named(self):
        """A locked driver refuses Delete Inputs: it stayed without a word."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        baked, _, _, own = self._scene()
        cmds.lockNode(own, lock=True)

        result = SmartBake(
            objects=[baked],
            delete_inputs=True,
            use_override_layer=False,
            backup_file=False,
        ).execute()

        self.assertTrue(cmds.objExists(own))
        self.assertEqual(result.deleted, [])
        self.assertIn("could not delete it", result.kept_drivers.get(own, ""))


class TestOptimizeEveryBakedCurve(unittest.TestCase):
    """``optimize_keys`` reduces every curve the bake wrote, and only those,
    and ``result.optimized`` names the objects whose curves it reduced.

    It gathered the override layer's curves and the inherited-visibility
    curves, and read each baked plug only when both were empty: on a layer the
    matrix pass's curves (keyed on the base, no layer can hold them) went
    unreduced, and on the base one object's visibility bake left every other
    channel unreduced. ``optimized`` listed every baked object either way
    (measured 2026-12-03).
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=10)

    def tearDown(self):
        if self.maya_available:
            cmds.file(new=True, force=True)

    @staticmethod
    def _curves(node):
        return sorted(
            set(
                cmds.listConnections(
                    node, type="animCurve", source=True, destination=False
                )
                or []
            )
        )

    @staticmethod
    def _key(node, attr, values):
        for frame, value in values:
            cmds.setKeyframe(node, attribute=attr, time=frame, value=value)

    def test_a_layer_bake_reduces_the_matrix_pass_curves(self):
        """A joint placed by ``offsetParentMatrix`` moves in X alone: of the
        nine curves the matrix pass keys, eight hold still and go."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="con_cube")[0]
        con = cmds.spaceLocator(name="con_LOC")[0]
        self._key(con, "tx", ((1, 0), (10, 10)))
        cmds.pointConstraint(con, cube)
        loc = cmds.spaceLocator(name="opm_LOC")[0]
        self._key(loc, "tx", ((1, 0), (10, 10)))
        jnt = cmds.createNode("joint", name="opm_JNT")
        cmds.connectAttr(f"{loc}.worldMatrix[0]", f"{jnt}.offsetParentMatrix")

        result = SmartBake(
            objects=[cube, jnt], optimize_keys=True, use_override_layer=True
        ).execute()

        self.assertIsNotNone(result.override_layer, "the cube bakes on a layer")
        self.assertEqual(
            [c.rsplit("_", 1)[-1] for c in self._curves(jnt)],
            ["translateX"],
            "the joint's still channels kept their curves",
        )
        self.assertIn(jnt, [n.rsplit("|", 1)[-1] for n in result.optimized])

    def test_a_visibility_bake_leaves_no_channel_unreduced(self):
        """A cube under a group whose visibility is keyed, held at the origin
        by a point constraint: its visibility is baked, and its translate
        curves, still at their default, go."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp = cmds.group(empty=True, name="vis_GRP")
        self._key(grp, "visibility", ((3, 1), (6, 0)))
        cube = cmds.polyCube(name="vis_cube")[0]
        cube = cmds.parent(cube, grp)[0]
        con = cmds.spaceLocator(name="still_LOC")[0]
        self._key(con, "tx", ((1, 0), (10, 0)))
        cmds.pointConstraint(con, cube)

        result = SmartBake(
            objects=[cube],
            optimize_keys=True,
            use_override_layer=False,
            bake_inherited_visibility=True,
        ).execute()

        self.assertTrue(result.visibility_curves, "its visibility is baked")
        self.assertEqual(
            [c.rsplit("_", 1)[-1] for c in self._curves(cube)],
            ["visibility"],
            "the still translate curves were never reduced",
        )

    def test_optimized_names_only_objects_whose_curves_it_reduced(self):
        """A child whose own visibility curve the bake merged into is the
        artist's, never reduced: it is baked, and not optimized."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp = cmds.group(empty=True, name="anc_GRP")
        self._key(grp, "visibility", ((3, 1), (6, 0)))
        kid = cmds.polyCube(name="own_vis_kid")[0]
        kid = cmds.parent(kid, grp)[0]
        self._key(kid, "visibility", ((1, 1), (8, 1)))
        moving = cmds.polyCube(name="moving_cube")[0]
        con = cmds.spaceLocator(name="moving_LOC")[0]
        self._key(con, "tx", ((1, 0), (10, 10)))
        cmds.pointConstraint(con, moving)

        result = SmartBake(
            objects=[kid, moving],
            optimize_keys=True,
            use_override_layer=False,
            bake_inherited_visibility=True,
        ).execute()

        short = lambda names: sorted(n.rsplit("|", 1)[-1] for n in names)
        self.assertEqual(short(result.baked), ["moving_cube", "own_vis_kid"])
        self.assertEqual(short(result.optimized), ["moving_cube"])


class TestInheritedVisibilityBake(unittest.TestCase):
    """Fade-safety and range correctness of the inherited-visibility bake.

    BACKLOG 2026-08-02 ``bake_inherited_visibility CORRUPTS RenderOpacity fade
    encoding`` - three independent defects:

    (a) the non-restorable path (the Blender bridge's mode) merged baked keys
        into the child's ORIGINAL visibility curve and listed that same curve
        in ``result.visibility_curves``, whose documented cleanup is deletion,
        so following the contract deleted the artist's own keys.
    (b) sampling added the bake-range BOUNDARIES on top of the ancestor key
        times, splitting the two-key gap ``RenderOpacity.key_fade`` uses to
        encode an opacity fade; objects carrying an ``opacity`` attr were
        never refused.
    (c) ``get_time_range`` had no branch for the ``inherited_visibility`` /
        ``inherited_visibility_plugs`` source types, so a vis-only bake fell
        back to the playback range and clamped out-of-range ancestor keys away.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        from maya import cmds

        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=120)

    def tearDown(self):
        if self.maya_available:
            from maya import cmds

            cmds.file(new=True, force=True)

    # -- helpers ---------------------------------------------------------

    def _ancestor_scene(self, prefix, own_keys=None, opacity=False):
        """Keyed-visibility ancestor with one child. Returns (parent, child)."""
        from maya import cmds

        parent = cmds.group(empty=True, name=f"{prefix}_anc")
        child_short = cmds.polyCube(name=f"{prefix}_kid")[0]
        cmds.parent(child_short, parent)
        child = cmds.ls(child_short, long=True)[0]
        cmds.setKeyframe(parent, attribute="visibility", time=10, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=20, value=1)
        for time_, value in own_keys or ():
            cmds.setKeyframe(child, attribute="visibility", time=time_, value=value)
        if opacity:
            # Mirrors RenderOpacity's ATTR_NAME - the fade-encoding marker.
            cmds.addAttr(child, longName="opacity", attributeType="float")
        return cmds.ls(parent, long=True)[0], child

    # -- (a) the non-restorable path must never eat artist keys ----------

    def test_non_restorable_bake_refuses_child_with_own_vis_curve(self):
        """restorable=False cannot stash the child's pristine curve, so merging
        into it is irreversible AND the documented ``visibility_curves``
        cleanup would delete the artist's own keys. Refuse instead."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, child = self._ancestor_scene("nr", own_keys=[(1, 0), (60, 1)])
        own_curve = cmds.listConnections(
            f"{child}.visibility", source=True, destination=False, type="animCurve"
        )[0]

        result = SmartBake(
            objects=[child], bake_inherited_visibility=True, restorable=False
        ).execute()

        self.assertNotIn(
            own_curve,
            list(result.visibility_curves.values()),
            "the artist's own curve was handed back under a delete-me contract",
        )
        self.assertIn(child, result.skipped)
        self.assertEqual(
            cmds.keyframe(f"{child}.visibility", query=True, timeChange=True),
            [1.0, 60.0],
            "the artist's own visibility keys were mutated",
        )

    def test_a_stop_between_objects_hands_back_the_keyed_visibility(self):
        """The pass keys each object's visibility in turn and checked for no
        stop, so Esc went unheard until it ended. A stop at the second object
        now rolls back what the first was keyed, its own curve included.
        Fixed: 2026-12-03"""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, merged = self._ancestor_scene("mrg", own_keys=[(1, 0), (60, 1)])
        _, fresh = self._ancestor_scene("frs")
        heard = []

        def stop_at_the_second(done, total, text):
            if text.startswith("Keying inherited visibility"):
                heard.append(text)
            return False if len(heard) == 2 else None

        with self.assertRaises(ptk.OperationCancelled):
            SmartBake(objects=[merged, fresh], bake_inherited_visibility=True).execute(
                progress_callback=stop_at_the_second
            )
        self.assertEqual(len(heard), 2, heard)
        self.assertEqual(
            cmds.keyframe(f"{merged}.visibility", query=True, timeChange=True),
            [1.0, 60.0],
        )
        self.assertEqual(
            cmds.listConnections(f"{fresh}.visibility", source=True, type="animCurve")
            or [],
            [],
        )

    def test_visibility_curves_lists_only_bake_created_curves(self):
        """Even in a restorable session, ``visibility_curves`` must list only
        curves the bake CREATED - its docstring promises deletable ones."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, merged = self._ancestor_scene("mrg", own_keys=[(1, 0), (60, 1)])
        own_curve = cmds.listConnections(
            f"{merged}.visibility", source=True, destination=False, type="animCurve"
        )[0]
        _, fresh = self._ancestor_scene("frs")

        result = SmartBake(
            objects=[merged, fresh], bake_inherited_visibility=True
        ).execute()

        self.assertIn("v", result.baked.get(merged, []))
        self.assertNotIn(merged, result.visibility_curves)
        self.assertNotIn(own_curve, list(result.visibility_curves.values()))
        self.assertIn(fresh, result.visibility_curves)

    # -- (b) fade-safe sampling ------------------------------------------

    def test_bake_adds_no_range_boundary_keys(self):
        """Sampling is limited to the child's own key times and the ancestor
        key times; the bake-range boundaries are NOT keyed (they land inside a
        RenderOpacity fade gap and invent transitions that never happened)."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, child = self._ancestor_scene("bnd")

        baker = SmartBake(objects=[child], bake_inherited_visibility=True)
        # Explicit range so the assertion cannot be satisfied by accident when
        # the auto-range happens to equal the ancestor key times.
        baker.bake(baker.analyze(), time_range=(1, 100))

        self.assertEqual(
            cmds.keyframe(f"{child}.visibility", query=True, timeChange=True),
            [10.0, 20.0],
            "bake-range boundary keys were injected",
        )

    def test_bake_refuses_objects_carrying_an_opacity_attr(self):
        """``RenderOpacity`` encodes a fade as the GAP between two opposite
        ``.visibility`` keys; any key inserted inside it splits the ramp. An
        object carrying the ``opacity`` attr must be refused outright."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, child = self._ancestor_scene(
            "fade", own_keys=[(1, 0), (60, 1)], opacity=True
        )

        result = SmartBake(objects=[child], bake_inherited_visibility=True).execute()

        self.assertIn(child, result.skipped)
        self.assertNotIn("v", result.baked.get(child, []))
        self.assertEqual(
            cmds.keyframe(f"{child}.visibility", query=True, timeChange=True),
            [1.0, 60.0],
            "the fade's two-key encoding was split",
        )

    # -- (c) the vis-only time range -------------------------------------

    def test_time_range_covers_out_of_range_ancestor_vis_keys(self):
        """A vis-only analysis must derive its range from the ancestor
        visibility curves, not fall back to the playback range (which clamps
        the very keys the bake exists to resolve)."""
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        parent = cmds.group(empty=True, name="rng_anc")
        child_short = cmds.polyCube(name="rng_kid")[0]
        cmds.parent(child_short, parent)
        child = cmds.ls(child_short, long=True)[0]
        cmds.playbackOptions(minTime=1, maxTime=24)
        cmds.setKeyframe(parent, attribute="visibility", time=200, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=240, value=1)

        baker = SmartBake(objects=[child], bake_inherited_visibility=True)
        analysis = baker.analyze()
        start, end = baker.get_time_range(analysis)

        self.assertLessEqual(start, 200)
        self.assertGreaterEqual(end, 240)

        baker.bake(analysis, time_range=(start, end))
        self.assertEqual(
            cmds.keyframe(f"{child}.visibility", query=True, timeChange=True),
            [200.0, 240.0],
            "out-of-range ancestor keys were clamped away",
        )

    def test_driver_animation_range_reads_inherited_visibility_sources(self):
        """The primitive behind the range: both inherited-visibility source
        types resolve to the ancestor's key times."""
        from maya import cmds
        from mayatk.anim_utils._anim_utils import AnimUtils

        parent = cmds.group(empty=True, name="drv_anc")
        cmds.setKeyframe(parent, attribute="visibility", time=200, value=0)
        cmds.setKeyframe(parent, attribute="visibility", time=240, value=1)
        curve = cmds.listConnections(
            f"{parent}.visibility", source=True, destination=False, type="animCurve"
        )[0]
        parent_long = cmds.ls(parent, long=True)[0]

        self.assertEqual(
            sorted(
                AnimUtils.get_driver_animation_range(
                    curve, driver_type="inherited_visibility"
                )
            ),
            [200.0, 240.0],
        )
        self.assertEqual(
            sorted(
                AnimUtils.get_driver_animation_range(
                    f"{parent_long}.visibility",
                    driver_type="inherited_visibility_plugs",
                )
            ),
            [200.0, 240.0],
        )


class TestMatrixDrivenBake(MayaTkTestCase):
    """offsetParentMatrix-driven objects must be detected and baked.

    Regression: a rig that places joints via ``.offsetParentMatrix`` (a
    ``multMatrix`` network, standard since Maya 2020) left every bind joint
    reporting ``requires_bake=False`` -- ``_analyze_object`` filtered
    destination plugs against ``TRANSFORM_ATTRS``, which holds only the
    scalar t/r/s/v names.  Measured on a production scene: 161 of 210
    skinCluster influences were invisible to the analysis while moving
    tens of units.
    """

    IDENTITY = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]

    def _build(self):
        """Joint placed purely by offsetParentMatrix from an animated locator.

        The multMatrix takes the *group's* worldInverseMatrix, not the
        joint's own parentInverseMatrix -- the latter is a DG cycle
        (joint -> multMatrix -> joint) that silently corrupts evaluation.
        """
        loc = cmds.spaceLocator(name="driver_LOC")[0]
        for attr, (a, b) in (
            ("translateX", (0, 10)),
            ("translateY", (0, 5)),
            ("rotateZ", (0, 45)),
        ):
            cmds.setKeyframe(loc, attribute=attr, time=1, value=a)
            cmds.setKeyframe(loc, attribute=attr, time=10, value=b)
        grp = cmds.group(empty=True, name="rig_GRP")
        jnt = cmds.createNode("joint", name="opm_JNT", parent=grp)
        mmx = cmds.createNode("multMatrix", name="opm_MMX")
        cmds.connectAttr(f"{loc}.worldMatrix[0]", f"{mmx}.matrixIn[0]")
        cmds.connectAttr(f"{grp}.worldInverseMatrix[0]", f"{mmx}.matrixIn[1]")
        cmds.connectAttr(f"{mmx}.matrixSum", f"{jnt}.offsetParentMatrix")
        return loc, jnt, mmx

    def test_offset_parent_matrix_is_detected(self):
        """analyze() must report a matrix-driven joint as requiring bake."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, jnt, _ = self._build()
        analysis = SmartBake(objects=[jnt])._analyze_object(jnt)

        self.assertTrue(
            analysis.requires_bake,
            "offsetParentMatrix-driven joint reported requires_bake=False",
        )
        self.assertIn("matrix", analysis.driven_channels)
        self.assertEqual(
            sorted(analysis.driven_channels["matrix"]),
            ["rx", "ry", "rz", "sx", "sy", "sz", "tx", "ty", "tz"],
        )
        self.assertIn("opm_MMX", analysis.source_nodes["matrix"])

    def test_base_layer_bake_preserves_matrix_motion(self):
        """Base-layer bake must make a matrix-driven joint self-contained.

        The bake has to sample the *effective* local matrix
        (offsetParentMatrix o TRS) and neutralize offsetParentMatrix.
        Simply keying t/r/s writes zeros -- the local TRS really is
        identity -- and the motion is lost the moment the matrix network
        is disconnected.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, jnt, mmx = self._build()
        frames = (1, 3, 5, 7, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        SmartBake(objects=[jnt], use_override_layer=False, delete_inputs=True).execute()

        self.assertFalse(
            cmds.listConnections(
                f"{jnt}.offsetParentMatrix", source=True, destination=False
            ),
            "offsetParentMatrix still connected after a destructive bake",
        )
        self.assertMoves(expected)

    def test_matrix_bake_folds_opm_scale_despite_connected_channels(self):
        """An OPM carrying SCALE must fold completely even when a live
        network drives some TRS channels (the production _01 wire looms:
        curveInfo-driven scale + scale-carrying offsetParentMatrix).

        Excluding the connected channels from the write drops the OPM's
        own scale content entirely -- folded R/T beside unfolded S is an
        inconsistent local, and the worlds drift by the lost scale,
        compounding per link (3.1 cm at the production chain tip).
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc, jnt, _ = self._build()
        # Give the OPM real scale content...
        cmds.setKeyframe(loc, attribute="scaleX", time=1, value=0.8)
        cmds.setKeyframe(loc, attribute="scaleX", time=10, value=1.3)
        cmds.setKeyframe(loc, attribute="scaleY", time=1, value=1.1)
        cmds.setKeyframe(loc, attribute="scaleY", time=10, value=0.9)
        # ...and drive the joint's own scale from a live network.
        mdv = cmds.createNode("multiplyDivide", name="squash_MDV")
        cmds.setAttr(f"{mdv}.input1", 1.05, 0.95, 1.0)
        cmds.connectAttr(f"{mdv}.output", f"{jnt}.scale")
        frames = (1, 3, 5, 7, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=True, restorable=True
        ).execute()

        self.assertIn(jnt, result.baked)
        self.assertMoves(expected)

        SmartBake.restore(result.session_id)
        self.assertTrue(
            cmds.listConnections(f"{jnt}.scale", source=True, destination=False),
            "restore did not reconnect the severed scale network",
        )
        self.assertMoves(expected)

    def test_matrix_bake_survives_joint_orient(self):
        """A matrix-driven JOINT with non-zero jointOrient must keep its worlds.

        cmds.xform(matrix=) writes the COMBINED rotation (RA*R*JO) into
        .rotate, which then evaluates on top of the still-present orient --
        double-applying it. The zero-orient fixture above cannot see this;
        the production _01 wire looms (orient-carrying OPM-driven joints)
        shipped rotations fabricated by up to 26 degrees from exactly
        this, probe-pinned against every other bake knob.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, jnt, _ = self._build()
        cmds.setAttr(f"{jnt}.jointOrient", 10.0, 20.0, 30.0)
        cmds.setAttr(f"{jnt}.rotateAxis", 5.0, -3.0, 2.0)
        frames = (1, 3, 5, 7, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=True, restorable=True
        ).execute()

        self.assertIn(jnt, result.baked, "orient-carrying joint left unbaked")
        self.assertMoves(expected)

    def test_override_layer_bakes_matrix_objects_directly(self):
        """Layer mode must bake matrix drives DIRECTLY, not leave them live.

        An animation layer blends keyable scalars -- Maya has no matrix blend
        node -- so a layer can never neutralize ``offsetParentMatrix``. The
        old behavior left the network connected for FBX to resolve, but
        FBXExportBakeComplexAnimation freezes a connected offsetParentMatrix
        whose upstream does not translate to FBX (see TestFbxMatrixOpmExport)
        -- production wire looms shipped 15.9 cm off mid-shot. So matrix
        drives are baked onto their t/r/s plugs in BOTH modes, recorded in
        the session manifest, and reversed with the rest of the restore.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, jnt, mmx = self._build()
        frames = (1, 5, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=True, restorable=True
        ).execute()

        self.assertIn(jnt, result.baked, "layer mode left the matrix drive unbaked")
        self.assertNotIn(jnt, result.skipped)
        self.assertFalse(
            cmds.listConnections(
                f"{jnt}.offsetParentMatrix", source=True, destination=False
            ),
            "matrix drive still connected -- FBX would freeze it",
        )
        self.assertMoves(expected)

        SmartBake.restore(result.session_id)
        self.assertTrue(
            cmds.listConnections(
                f"{jnt}.offsetParentMatrix", source=True, destination=False
            ),
            "restore did not reconnect offsetParentMatrix",
        )
        self.assertMoves(expected)

    def test_restore_matrix_wiring_keeps_layer(self):
        """The keep-bake slice: matrix wiring back, layer and session kept.

        Scene Keys (In Place) keeps the override layer, but baked matrix
        keys were written against the flatten task's staged hierarchy and
        would double-transform once the deferred flatten restore reinstates
        the original offsetParentMatrix. restore_matrix_wiring reverses
        ONLY the matrix bucket.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, jnt, mmx = self._build()
        frames = (1, 5, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=True, restorable=True
        ).execute()
        layer = result.override_layer

        slice_result = SmartBake.restore_matrix_wiring(result.session_id)

        self.assertIn(jnt, slice_result.matrix_restored)
        if layer:
            self.assertTrue(
                cmds.objExists(layer), "matrix-wiring slice deleted the layer"
            )
        self.assertTrue(
            cmds.listConnections(
                f"{jnt}.offsetParentMatrix", source=True, destination=False
            ),
            "matrix wiring not reconnected",
        )
        self.assertFalse(
            cmds.listConnections(f"{jnt}.translateX", type="animCurve", source=True),
            "baked matrix keys survived the slice restore",
        )
        self.assertMoves(expected)
        self.assertIn(
            result.session_id,
            SmartBake.list_sessions(),
            "slice restore popped the session",
        )

    def test_mute_drivers_does_not_freeze_a_matrix_drive(self):
        """mute_drivers must never touch the multMatrix behind a matrix drive.

        ``mute_drivers=True`` with ``use_override_layer=True`` is a documented
        pairing (better playback while keeping drivers recoverable).  Layer
        mode cannot bake a matrix drive, so muting its multMatrix sets
        nodeState=2 on the object's ONLY source of motion and freezes it
        silently -- baked nothing, muted everything.

        The scene needs a SECOND, constrained object: ``_mute_driver_nodes``
        only runs when the bake produced results, so a matrix-only scene bakes
        nothing, mutes nothing, and hides the bug.  That mirrors the
        production case -- a rig where constrained controls bake normally
        alongside matrix-placed bind joints.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc, jnt, mmx = self._build()
        # A constrained cube guarantees result.baked is non-empty.
        cube = cmds.polyCube(name="constrained_cube")[0]
        cmds.parentConstraint(loc, cube)

        frames = (1, 5, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt, cube], use_override_layer=True, mute_drivers=True
        ).execute()

        self.assertTrue(
            result.baked, "fixture failed: nothing baked, so muting never ran"
        )
        self.assertNotIn(mmx, result.muted_drivers)
        self.assertEqual(cmds.getAttr(f"{mmx}.nodeState"), 0)
        self.assertMoves(expected)

    def test_matrix_bake_is_restorable(self):
        """restore() must reconnect the matrix network and drop baked keys."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, jnt, mmx = self._build()
        frames = (1, 5, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=False, restorable=True
        ).execute()
        self.assertIsNotNone(result.session_id)

        SmartBake.restore(result.session_id)

        self.assertTrue(
            cmds.listConnections(
                f"{jnt}.offsetParentMatrix", source=True, destination=False
            ),
            "restore did not reconnect offsetParentMatrix",
        )
        self.assertMoves(expected)

    def test_a_matrix_bake_is_one_undo_step(self):
        """Its OpenMaya keys and trial plug values undo with its cmds half.

        Unrecorded, an undo put the matrix network back while the curves the
        writer made stayed on the channels, driving the baked motion on top of
        the restored drive.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.undoInfo(state=True, infinity=True)
        _, jnt, _ = self._build()
        prior = cmds.polyCube(name="undo_prior")[0]
        channels = ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz")
        frames = (1, 5, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        def state():
            return (
                bool(
                    cmds.listConnections(
                        f"{jnt}.offsetParentMatrix", source=True, destination=False
                    )
                ),
                [
                    channel
                    for channel in channels
                    if cmds.listConnections(f"{jnt}.{channel}", type="animCurve")
                ],
                [round(cmds.getAttr(f"{jnt}.{channel}"), 5) for channel in channels],
            )

        before = state()
        cmds.setAttr(f"{prior}.translateZ", 9.0)
        SmartBake(objects=[jnt], use_override_layer=False).execute()
        after = state()
        self.assertTrue(after[1], "fixture: the bake keyed nothing")

        cmds.undo()
        self.assertEqual(state(), before, "one undo restores the drive exactly")
        self.assertEqual(
            cmds.getAttr(f"{prior}.translateZ"),
            9.0,
            "the undo reverted the edit BEFORE the bake",
        )
        cmds.redo()
        self.assertEqual(state(), after, "one redo re-applies the bake")
        cmds.undo()
        self.assertMoves(expected)

    def test_matrix_bake_honors_rotate_order_and_stays_euler_continuous(self):
        """The om2 writer must split in the node's rotate order, factor out
        jointOrient/rotateAxis, and keep the baked rotation Euler-continuous.

        A per-frame decomposition is independent per frame: past 180 degrees
        it flips to the equivalent (x+180, 180-y, z+180) triple and the baked
        curve jumps. Worlds still match (the tests above cannot see it), but
        the curve is unusable in the graph editor and a sampled export lands
        mid-flip between frames.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc, jnt, _ = self._build()
        cmds.setAttr(f"{jnt}.rotateOrder", 3)  # xzy
        cmds.setAttr(f"{jnt}.jointOrient", 10.0, 20.0, 30.0)
        cmds.setAttr(f"{jnt}.rotateAxis", 5.0, -3.0, 2.0)
        cmds.cutKey(loc, attribute="rotateZ", clear=True)
        cmds.setKeyframe(loc, attribute="rotateZ", time=1, value=0)
        cmds.setKeyframe(loc, attribute="rotateZ", time=20, value=400)
        frames = tuple(range(1, 21))
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=True, restorable=True
        ).execute()

        self.assertIn(jnt, result.baked)
        self.assertMoves(expected)
        for channel in ("rx", "ry", "rz"):
            values = cmds.keyframe(f"{jnt}.{channel}", query=True, valueChange=True)
            self.assertEqual(len(values), len(frames), f"{channel} key count")
            jumps = [abs(b - a) for a, b in zip(values, values[1:])]
            self.assertLess(
                max(jumps), 180.0, f"{channel} flips between frames: {jumps}"
            )

    def test_matrix_bake_on_pivoted_transform_matches_worlds(self):
        """A pivot changes how a local matrix splits into t/r/s: the writer
        must let the node resolve it and land the worlds on EVERY frame.

        The cmds pair could not: ``xform -matrix`` parks the compensation in
        ``rotatePivotTranslate``, which is never keyed, so each frame read
        the last frame's value (frames 1 and 5 were off by up to 1.7 units).
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc, jnt, mmx = self._build()
        grp = cmds.listRelatives(jnt, parent=True)[0]
        xf = cmds.createNode("transform", name="opm_XF", parent=grp)
        cmds.setAttr(f"{xf}.rotatePivot", 1.0, 2.0, 3.0)
        cmds.setAttr(f"{xf}.scalePivot", -1.0, 0.5, 2.0)
        cmds.connectAttr(f"{mmx}.matrixSum", f"{xf}.offsetParentMatrix")
        frames = (1, 3, 5, 7, 10)
        expected = AnimUtils.get_motion_check(xf, frames)

        result = SmartBake(
            objects=[xf], use_override_layer=True, restorable=True
        ).execute()

        self.assertIn(xf, result.baked)
        self.assertMoves(expected)
        self.assertEqual(cmds.getAttr(f"{xf}.rotatePivot")[0], (1.0, 2.0, 3.0))
        self.assertEqual(
            cmds.getAttr(f"{xf}.rotatePivotTranslate")[0],
            (0.0, 0.0, 0.0),
            "pivot compensation parked in rotatePivotTranslate",
        )

    def test_matrix_bake_survives_negative_scale(self):
        """A mirrored driver (negative determinant) must bake to the same worlds
        whichever writer keys it."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc, jnt, _ = self._build()
        cmds.setAttr(f"{loc}.scaleX", -1.0)
        frames = (1, 3, 5, 7, 10)
        expected = AnimUtils.get_motion_check(jnt, frames)

        result = SmartBake(
            objects=[jnt], use_override_layer=True, restorable=True
        ).execute()

        self.assertIn(jnt, result.baked)
        self.assertMoves(expected)


class TestShearedMatrixFlatten(MayaTkTestCase):
    """A matrix drive whose folded local SHEARS has no TRS form in its own
    hierarchy, but its WORLD is orthogonal -- so relative to a shear-free
    ancestor it is exact TRS. SmartBake world-fits such nodes there AS the
    bake (``WorldFitBake.flatten``, the exporter's own flatten), and its
    session puts the chain back. Baked in place instead, the production wire
    looms drifted 0.32 shear per link, 7.8 cm at the tip of 22 joints.
    Added: 2026-09-19"""

    FRAMES = list(range(1, 31))

    def setUp(self):
        super().setUp()
        cmds.playbackOptions(
            minTime=1, maxTime=30, animationStartTime=1, animationEndTime=30
        )

    def tearDown(self):
        cmds.file(new=True, force=True)

    def _stretch_chain(self, stretch=(True, True, True)):
        """The production loom's shape: each joint's offsetParentMatrix is its
        desired WORLD -- a stretch along its own X (where *stretch* says so)
        and a rotation, keyed -- times its parent joint's world inverse. Every
        world is orthogonal; every fold below the root shears. A link that
        does not stretch has a SIMILARITY world, so the links below it can be
        fitted under it rather than under the group."""
        top = cmds.group(empty=True, name="asm_GRP")
        rig = cmds.group(empty=True, name="rig_GRP", parent=top)
        joints, parent = [], rig
        for i, stretched in enumerate(stretch):
            cmds.select(parent)
            joint = cmds.joint(name=f"sh_jnt_{i + 1}")
            cmds.setAttr(f"{joint}.translate", 0, 0, 0)
            cmds.setAttr(f"{joint}.jointOrient", 0, 0, 0)
            world = cmds.createNode("composeMatrix", name=f"sh_W_{i + 1}")
            cmds.setAttr(f"{world}.inputTranslateX", 4.0 * i)
            cmds.setKeyframe(world, attribute="inputScaleX", time=1, value=1.0)
            cmds.setKeyframe(
                world,
                attribute="inputScaleX",
                time=30,
                value=(1.3 + 0.1 * i) if stretched else 1.0,
            )
            cmds.setKeyframe(world, attribute="inputRotateZ", time=1, value=10 + 20 * i)
            cmds.setKeyframe(
                world, attribute="inputRotateZ", time=30, value=40 + 25 * i
            )
            if parent == rig:
                cmds.connectAttr(f"{world}.outputMatrix", f"{joint}.offsetParentMatrix")
            else:
                fold = cmds.createNode("multMatrix", name=f"sh_MM_{i + 1}")
                cmds.connectAttr(f"{world}.outputMatrix", f"{fold}.matrixIn[0]")
                cmds.connectAttr(
                    f"{parent}.worldInverseMatrix[0]", f"{fold}.matrixIn[1]"
                )
                cmds.connectAttr(f"{fold}.matrixSum", f"{joint}.offsetParentMatrix")
            joints.append(cmds.ls(joint, long=True)[0])
            parent = joint
        cmds.select(clear=True)
        return cmds.ls(rig, long=True)[0], joints

    def test_a_sheared_chain_is_keyed_exactly_under_a_shear_free_ancestor(self):
        from unittest import mock

        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        rig, joints = self._stretch_chain()
        uuids = cmds.ls(joints, uuid=True)
        before = AnimUtils.get_motion_check(cmds.ls(uuids), self.FRAMES)

        with mock.patch.object(cmds, "warning") as warned:
            result = SmartBake(objects=joints).execute()

        said = " ".join(str(call) for call in warned.call_args_list)
        self.assertNotIn("SHEAR", said.upper(), said)
        # The chain root folds to clean TRS under rig_GRP; the two below it
        # shear, and move there with world-fitted keys.
        self.assertEqual(sorted(result.flattened), sorted(joints[1:]))
        for now in result.flattened.values():
            self.assertEqual(cmds.listRelatives(now, parent=True, fullPath=True), [rig])
            self.assertIn(now, result.baked)
            self.assertFalse(
                cmds.listConnections(
                    f"{now}.offsetParentMatrix", source=True, destination=False
                )
            )
        self.assertEqual(result.declined, {})
        self.assertMoves(before, stray=1e-6)

    def test_a_moved_node_is_reported_optimized_once(self):
        """A sheared joint whose visibility an expression drives: the standard
        pass bakes the visibility, the flatten keys the world, and the report
        names the joint once."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, joints = self._stretch_chain()
        short = joints[1].rsplit("|", 1)[-1]
        cmds.expression(string=f"{short}.visibility = frame < 15;")

        result = SmartBake(objects=joints, optimize_keys=True).execute()

        self.assertTrue(result.flattened)
        self.assertEqual(
            len(result.optimized), len(set(result.optimized)), result.optimized
        )

    def test_unbake_returns_the_chain_its_drives_and_nothing_else(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, joints = self._stretch_chain()
        uuids = cmds.ls(joints, uuid=True)
        before = AnimUtils.get_motion_check(cmds.ls(uuids), self.FRAMES)

        result = SmartBake(objects=joints).execute()
        self.assertTrue(result.flattened)
        restore = SmartBake.restore(result.session_id)

        self.assertTrue(restore.success)
        self.assertEqual(restore.warnings, [])
        self.assertGreaterEqual(restore.flatten_restored, len(result.flattened))
        self.assertEqual(cmds.ls(uuids, long=True), joints, "the chain is back")
        for joint in joints:
            self.assertTrue(
                cmds.listConnections(
                    f"{joint}.offsetParentMatrix", source=True, destination=False
                ),
                f"{joint} lost its drive",
            )
        self.assertFalse(cmds.keyframe(joints, query=True, name=True))
        self.assertMoves(before, stray=1e-9)

    def test_an_ik_handle_riding_a_moved_node_is_still_parked(self):
        """The IK census must run BEFORE the reparents (a handle whose chain
        loses members reports an empty jointList afterwards), so the paths it
        returns are stale by the time the handles are disabled: one parented
        UNDER a node that moves has to be found by UUID, or its solver keeps
        writing the joints' locals over the fitted keys.
        Added: 2026-09-19"""
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        rig, joints = self._stretch_chain()
        cmds.select(joints[-1])
        sub = []
        for i in range(3):
            sub.append(cmds.ls(cmds.joint(name=f"ik_jnt_{i + 1}"), long=True)[0])
            cmds.setAttr(f"{sub[-1]}.translateX", 3.0)
        handle = cmds.ikHandle(
            startJoint=sub[0], endEffector=sub[-1], solver="ikRPsolver"
        )[0]
        # Parented under the sheared tip: the flatten moves that tip, so every
        # path below it -- the handle's included -- is renamed by the move.
        handle_id = cmds.ls(cmds.parent(handle, joints[-1])[0], uuid=True)[0]
        cmds.select(clear=True)

        plan = [
            (path, cmds.ls(path, uuid=True)[0], rig, True) for path in joints[1:] + sub
        ]
        outcome = WorldFitBake.flatten(plan, self.FRAMES)

        self.assertEqual(outcome["failed"], [])
        self.assertEqual(outcome["warnings"], [])
        live = cmds.ls(handle_id, long=True)[0]
        self.assertEqual(
            cmds.getAttr(f"{live}.ikBlend"),
            0.0,
            "the handle rode the reparent, so its solver still fights the keys",
        )

        restored, errors = WorldFitBake.restore(outcome["records"])
        self.assertEqual(errors, [])
        self.assertEqual(restored, len(outcome["records"]))
        live = cmds.ls(handle_id, long=True)[0]
        self.assertEqual(cmds.getAttr(f"{live}.ikBlend"), 1.0)

    def test_the_restore_puts_back_a_clash_renamed_node_in_its_slot(self):
        """Reparented beside a same-named node a joint is renamed by Maya, and
        every move lands it LAST among its siblings; the restore put it back
        under the new name and at the end, breaking name-based references and
        reading as a change to the next hierarchy diff (restore-point audit,
        2026-09-24)."""
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        rig, joints = self._stretch_chain()
        cmds.group(empty=True, name="sh_jnt_2", parent=rig)  # the clash
        side = cmds.spaceLocator(name="sh_side")[0]
        cmds.parent(side, joints[0])  # a sibling AFTER sh_jnt_2
        before = cmds.listRelatives(joints[0], children=True, fullPath=True)
        uuids = cmds.ls(joints, uuid=True)

        plan = [(p, cmds.ls(p, uuid=True)[0], rig, True) for p in joints[1:]]
        outcome = WorldFitBake.flatten(plan, self.FRAMES)
        self.assertEqual(outcome["failed"], [])
        moved = cmds.ls(uuids[1], long=True)[0]
        self.assertNotEqual(moved.rsplit("|", 1)[-1], "sh_jnt_2", "no clash made")

        restored, errors = WorldFitBake.restore(outcome["records"])

        self.assertEqual(errors, [])
        self.assertEqual(cmds.ls(uuids, long=True), joints)
        self.assertEqual(
            cmds.listRelatives(joints[0], children=True, fullPath=True), before
        )

    def test_a_target_that_itself_moves_is_found_where_it_went(self):
        """A link that does not stretch has a similarity world, so it is the
        nearest fit target of the links below it -- and it moves too, since
        its own fold under a stretched parent shears. Parents move first, so
        its planned path is stale by the time a descendant reparents to it:
        found by UUID, or the bake raises with the chain half moved and no
        session to undo it. Added: 2026-09-19"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _rig, joints = self._stretch_chain(stretch=(True, False, True, True))
        uuids = cmds.ls(joints, uuid=True)
        before = AnimUtils.get_motion_check(cmds.ls(uuids), self.FRAMES)

        result = SmartBake(objects=joints).execute()

        self.assertEqual(sorted(result.flattened), sorted(joints[1:]))
        self.assertTrue(result.session_id)
        self.assertMoves(before, stray=1e-6)
        restore = SmartBake.restore(result.session_id)
        self.assertTrue(restore.success, restore.warnings)
        self.assertEqual(cmds.ls(uuids, long=True), joints)

    def test_a_child_left_in_place_keeps_its_world_under_a_fitted_parent(self):
        """A rotated tip under the stretched last link has a world that SHEARS
        (the stretch seen through a rotation), so no TRS fits it anywhere and
        the flatten leaves it where it is. Its parent moves and takes the
        stretch INTO its scale -- where the tip's scale compensation would
        divide it back out. Released for the bake, restored by Unbake.
        Added: 2026-09-19"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _rig, joints = self._stretch_chain()
        cmds.select(joints[-1])
        tip = cmds.ls(cmds.joint(name="sh_tip"), long=True)[0]
        cmds.setAttr(f"{tip}.translateX", 2.0)
        cmds.setAttr(f"{tip}.jointOrient", 0, 0, 35)
        cmds.select(clear=True)
        self.assertTrue(cmds.getAttr(f"{tip}.segmentScaleCompensate"))
        tip_id = cmds.ls(tip, uuid=True)[0]
        uuids = cmds.ls(joints, uuid=True) + [tip_id]
        before = AnimUtils.get_motion_check(cmds.ls(uuids), self.FRAMES)

        result = SmartBake(objects=joints + [tip]).execute()

        self.assertNotIn(tip, result.flattened)
        live = cmds.ls(tip_id, long=True)[0]
        self.assertFalse(cmds.getAttr(f"{live}.segmentScaleCompensate"))
        self.assertMoves(before, stray=1e-6)

        restore = SmartBake.restore(result.session_id)
        self.assertTrue(restore.success, restore.warnings)
        live = cmds.ls(tip_id, long=True)[0]
        self.assertTrue(cmds.getAttr(f"{live}.segmentScaleCompensate"))
        self.assertMoves(before, stray=1e-9)

    def test_a_drive_through_a_unit_conversion_returns_on_restore(self):
        """A float driving an angle arrives through the unitConversion Maya
        inserts. The cut leaves that node an orphan (alive for the session --
        and a utility node any clean-up removes), so the record must name
        the driver BEHIND it with its factor, and the restore put both back:
        the driver connected, the arithmetic as authored.
        Added: 2026-09-19"""
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        rig, joints = self._stretch_chain()
        twist = cmds.createNode("multiplyDivide", name="sh_twist")
        cmds.setAttr(f"{twist}.input1X", 12.5)
        cmds.connectAttr(f"{twist}.outputX", f"{joints[1]}.rotateY")
        direct = cmds.listConnections(
            f"{joints[1]}.rotateY", source=True, destination=False, plugs=True
        )[0]
        conversion = direct.split(".")[0]
        self.assertEqual(cmds.nodeType(conversion), "unitConversion")
        factor = cmds.getAttr(f"{conversion}.conversionFactor")

        plan = [(p, cmds.ls(p, uuid=True)[0], rig, True) for p in joints[1:]]
        outcome = WorldFitBake.flatten(plan, self.FRAMES)
        self.assertEqual(outcome["failed"], [])
        restored, errors = WorldFitBake.restore(outcome["records"])
        self.assertEqual(errors, [])

        back = cmds.listConnections(
            f"{joints[1]}.rotateY",
            source=True,
            destination=False,
            plugs=True,
            skipConversionNodes=True,
        )
        self.assertEqual(back, [f"{twist}.outputX"])
        direct = cmds.listConnections(
            f"{joints[1]}.rotateY", source=True, destination=False, plugs=True
        )[0]
        self.assertAlmostEqual(
            cmds.getAttr(f"{direct.split('.')[0]}.conversionFactor"), factor
        )

    def test_a_session_from_a_newer_writer_is_refused_not_half_restored(self):
        """The session schema is a promise to a READER: one that does not
        know a bucket must say so, not restore the rest and report success
        with the hierarchy still moved. Added: 2026-09-19"""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        session = {
            "id": "from_the_future",
            "version": BakeSessionStore.SCHEMA_VERSION + 1,
            "unknown_bucket": [{"mode": "who_knows"}],
        }
        result = BakeSessionStore.restore_session(session)
        self.assertFalse(result.success)
        self.assertTrue(result.refused)
        self.assertTrue(any("newer" in w for w in result.warnings), result.warnings)
        # Through the store: a refused session is NOT popped -- it waits for
        # a reader that knows its buckets, where a processed one goes.
        BakeSessionStore.push(session)
        result = SmartBake.restore("from_the_future")
        self.assertTrue(result.refused)
        self.assertIsNotNone(BakeSessionStore.peek("from_the_future"))
        BakeSessionStore.pop("from_the_future")

    def test_a_session_bake_is_exact_inside_and_gone_after(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, joints = self._stretch_chain()
        uuids = cmds.ls(joints, uuid=True)
        before = AnimUtils.get_motion_check(cmds.ls(uuids), self.FRAMES)

        with SmartBake.session(objects=joints) as result:
            self.assertTrue(result.flattened)
            self.assertMoves(before, stray=1e-6)
        self.assertEqual(cmds.ls(uuids, long=True), joints)
        self.assertMoves(before, stray=1e-9)

    def test_a_driven_joint_below_a_flattened_one_moves_with_the_chain(self):
        """The production looms carry more joints below the sheared ones, some
        with channels of their own driven (a curveInfo-driven scale). Two
        failures, both measured: moving a flattened node changed every
        descendant's path, and the standard pass after the matrix pass read
        those paths from the analysis and died ("No object matches name",
        production); and a joint child left in place compensates its parent's
        scale (segmentScaleCompensate), which now carries the parent's fitted
        stretch, so it lost the whole stretch (0.5 here). The flatten now takes
        the joints below a sheared one along (the exporter's chain rule) and
        moves everything LAST, after every pass ran where the analysis looked.
        Added: 2026-09-19"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, joints = self._stretch_chain()
        cmds.select(joints[-1])
        leaf = cmds.ls(cmds.joint(name="sh_leaf"), long=True)[0]
        cmds.select(clear=True)
        cmds.setAttr(f"{leaf}.translateX", 2.0)
        driver = cmds.spaceLocator(name="leaf_driver_LOC")[0]
        cmds.setKeyframe(driver, attribute="translateY", time=1, value=1.0)
        cmds.setKeyframe(driver, attribute="translateY", time=30, value=1.5)
        cmds.connectAttr(f"{driver}.translateY", f"{leaf}.scaleY")
        uuids = cmds.ls(joints + [leaf], uuid=True)
        before = AnimUtils.get_motion_check(cmds.ls(uuids), self.FRAMES)

        result = SmartBake(objects=joints + [leaf]).execute()

        self.assertEqual(result.declined, {})
        self.assertEqual(sorted(result.flattened), sorted(joints[1:] + [leaf]))
        leaf_now = cmds.ls(uuids[-1], long=True)[0]
        self.assertNotEqual(leaf_now, leaf, "the leaf moved with its chain")
        self.assertIn(leaf_now, result.baked)
        self.assertNotIn(leaf, result.baked)
        self.assertMoves(before, stray=1e-6)

        restore = SmartBake.restore(result.session_id)
        self.assertTrue(restore.success)
        self.assertEqual(restore.warnings, [])
        self.assertEqual(cmds.ls(uuids[-1], long=True)[0], leaf)
        self.assertMoves(before, stray=1e-9)

    def test_a_fold_whose_world_itself_shears_stays_in_place(self):
        """A reparent helps only an orthogonal WORLD. This node sits under a
        shear-free group, but it rotates before its offset's non-uniform scale,
        so its own world shears and no TRS anywhere holds it: moving it would
        restructure the rig and still drift. It keeps the in-place bake and
        the warning."""
        from unittest import mock

        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp = cmds.group(empty=True, name="rig_GRP")
        cube = cmds.polyCube(name="sheared_cube")[0]
        cube = cmds.ls(cmds.parent(cube, grp)[0], long=True)[0]
        cmds.setAttr(f"{cube}.rotateZ", 30)
        compose = cmds.createNode("composeMatrix", name="shear_CM")
        cmds.setAttr(f"{compose}.inputScaleX", 2.0)
        cmds.setKeyframe(compose, attribute="inputTranslateX", time=1, value=0)
        cmds.setKeyframe(compose, attribute="inputTranslateX", time=20, value=5)
        cmds.connectAttr(f"{compose}.outputMatrix", f"{cube}.offsetParentMatrix")

        with mock.patch.object(cmds, "warning") as warned:
            result = SmartBake(objects=[cube]).execute()

        said = " ".join(str(call) for call in warned.call_args_list)
        self.assertEqual(result.flattened, {})
        self.assertEqual(cmds.listRelatives(cube, parent=True), ["rig_GRP"])
        self.assertIn("baked in place", said)

    def test_a_node_that_ignores_its_parent_keeps_its_world_and_its_pin(self):
        """The fitted keys are LOCAL to the target, which holds only while the
        node inherits: a pinned node (``Matrices.pin_world_matrix`` --
        inheritsTransform off, its parent's world folded into a static
        offsetParentMatrix) keyed in place took those locals as its WORLD,
        landing its parent's whole transform away (the production wire looms:
        118-419 cm). The bake must switch inheritance on, and the restore put
        the pin back exactly. A pinned mesh LOCKS every channel (the tube rig
        does), which refused the keys outright: the bake unlocks what it writes
        and the restore relocks it.
        Added: 2026-10-17"""
        from mayatk.anim_utils.world_fit_bake import WorldFitBake
        from mayatk.xform_utils.matrices import Matrices

        grp = cmds.group(empty=True, name="anchor_GRP")
        cmds.xform(grp, translation=(50, 10, 30), rotation=(0, 30, 0))
        cmds.setKeyframe(grp, attribute="translateX", time=1, value=50)
        cmds.setKeyframe(grp, attribute="translateX", time=30, value=150)
        cmds.setKeyframe(grp, attribute="rotateY", time=1, value=30)
        cmds.setKeyframe(grp, attribute="rotateY", time=30, value=75)
        cmds.currentTime(1)
        cube = cmds.polyCube(name="pinned_cube")[0]
        cube = cmds.ls(cmds.parent(cube, grp)[0], long=True)[0]
        cmds.xform(cube, translation=(5, 0, 0), rotation=(0, 0, 20))
        self.assertTrue(Matrices.pin_world_matrix(cube))
        locked = [
            f"{cube}.{a}{x}" for a in ("translate", "rotate", "scale") for x in "XYZ"
        ]
        for plug in locked:
            cmds.setAttr(plug, lock=True)
        pin = cmds.getAttr(f"{cube}.offsetParentMatrix")
        uuid = cmds.ls(cube, uuid=True)[0]
        before = AnimUtils.get_motion_check(cube, self.FRAMES)
        target = cmds.ls(grp, long=True)[0]

        outcome = WorldFitBake.flatten([(cube, uuid, target, False)], self.FRAMES)

        self.assertEqual(outcome["failed"], [])
        self.assertTrue(cmds.getAttr(f"{cube}.inheritsTransform"))
        # Else the fitted locals were taken as the node's world.
        self.assertMoves(before, stray=1e-6)

        restored, errors = WorldFitBake.restore(outcome["records"])

        self.assertEqual((restored, errors), (1, []))
        self.assertFalse(cmds.getAttr(f"{cube}.inheritsTransform"))
        self.assertEqual(cmds.getAttr(f"{cube}.offsetParentMatrix"), pin)
        self.assertEqual(
            [p for p in locked if not cmds.getAttr(p, lock=True)], [], "relocked"
        )
        self.assertEqual(cmds.keyframe(cube, query=True, keyframeCount=True), 0)
        self.assertMoves(before, stray=1e-9)


class TestFbxMatrixOpmExport(unittest.TestCase):
    """Maya's FBX exporter freezes a CONNECTED ``offsetParentMatrix`` whose
    upstream does not translate to FBX.

    ``FBXExportBakeComplexAnimation`` samples the t/r/s plugs per frame, but a
    connected offsetParentMatrix is evaluated per frame only when its whole
    upstream converts to FBX (a plain animCurve network does). Anything
    constraint- or IK-driven upstream -- constraints are stripped on export --
    is sampled ONCE at the export-time frame. Minimal repro shipped worldX
    0/0 for a live 0/25; production (PROPS wire looms) shipped 15.9 cm off
    exactly while their shot animated. SmartBake's direct matrix bake is the
    fix: the motion becomes plain plug curves, which FBX ships faithfully.

    If ``test_unbaked_opm_freezes_through_fbx`` ever FAILS, Autodesk fixed
    the exporter and the direct-bake-in-layer-mode workaround can be
    reconsidered.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        try:
            cmds.loadPlugin("fbxmaya", quiet=True)
        except RuntimeError:
            self.skipTest("fbxmaya plugin not available")
        cmds.file(new=True, force=True)
        temp_dir = os.path.join(os.path.dirname(__file__), "temp_tests")
        os.makedirs(temp_dir, exist_ok=True)
        self._fbx = os.path.join(temp_dir, f"opm_fbx_{os.getpid()}.fbx")

    def tearDown(self):
        cmds.file(new=True, force=True)
        if os.path.isfile(self._fbx):
            os.remove(self._fbx)

    def _build(self):
        """Joint moved ONLY by a constraint-upstream offsetParentMatrix."""
        grp = cmds.group(empty=True, name="fx_GRP")
        anchor = cmds.spaceLocator(name="fx_ANCHOR")[0]
        cmds.setKeyframe(anchor, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(anchor, attribute="translateX", time=30, value=25)
        drv = cmds.group(empty=True, name="fx_DRV")
        cmds.parentConstraint(anchor, drv, maintainOffset=False)
        cmds.select(grp)
        jnt = cmds.joint(name="fx_jnt")
        cmds.select(clear=True)
        mmx = cmds.createNode("multMatrix", name="fx_MMX")
        cmds.connectAttr(f"{drv}.worldMatrix[0]", f"{mmx}.matrixIn[0]")
        cmds.connectAttr(f"{mmx}.matrixSum", f"{jnt}.offsetParentMatrix")
        return grp, jnt

    def _world_x(self, node, t):
        cmds.currentTime(t, edit=True)
        return cmds.getAttr(node + ".worldMatrix[0]")[12]

    def _roundtrip(self, grp):
        import maya.mel as mel

        cmds.currentTime(1, edit=True)
        cmds.select(grp, hierarchy=True)
        mel.eval("FBXResetExport")
        mel.eval("FBXExportBakeComplexAnimation -v true")
        mel.eval("FBXExportBakeComplexStart -v 1")
        mel.eval("FBXExportBakeComplexEnd -v 30")
        mel.eval("FBXExportConstraints -v false")
        mel.eval('FBXExport -f "%s" -s' % self._fbx.replace("\\", "/"))
        cmds.file(new=True, force=True)
        cmds.file(self._fbx, i=True, type="FBX", ignoreVersion=True)
        return cmds.ls("fx_jnt", long=True)[0]

    def test_unbaked_opm_freezes_through_fbx(self):
        """Pins the Maya behavior the direct matrix bake exists for."""
        grp, jnt = self._build()
        self.assertAlmostEqual(self._world_x(jnt, 30), 25.0, delta=1e-3)

        imported = self._roundtrip(grp)
        self.assertAlmostEqual(
            self._world_x(imported, 30),
            0.0,
            delta=1e-3,
            msg="FBX now evaluates constraint-upstream offsetParentMatrix "
            "per frame -- Autodesk fixed it; reconsider the direct bake",
        )

    def test_smart_bake_makes_it_survive_fbx(self):
        """Layer-mode SmartBake first => the FBX carries the real motion."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, jnt = self._build()
        SmartBake(objects=[jnt], use_override_layer=True).execute()

        imported = self._roundtrip(grp)
        self.assertAlmostEqual(
            self._world_x(imported, 1),
            0.0,
            delta=1e-2,
            msg="start pose wrong after bake+export",
        )
        self.assertAlmostEqual(
            self._world_x(imported, 30),
            25.0,
            delta=1e-2,
            msg="motion lost through FBX despite the direct matrix bake",
        )


class TestTimeRangeFromAnimatedAncestor(unittest.TestCase):
    """The bake range must cover motion an ANCESTOR of the target contributes.

    Regression, reported from a production export: a wire loom anchored by
    parentConstraint to a plug locator froze partway through the shot and
    visibly detached from the plug.  The locator's OWN keys ended at frame
    1279, but its animated parent carried it to 1482 -- and the range came
    only from the target's own curves, so the bake stopped at 1279 and the
    loom held still while the plug traveled another ~16 units.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_range_covers_ancestor_animation(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # target's own keys stop at 20; its PARENT keeps moving to 60.
        parent = cmds.group(empty=True, name="plug_parent_GRP")
        target = cmds.spaceLocator(name="plug_LOC")[0]
        cmds.parent(target, parent)
        cmds.setKeyframe(target, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(target, attribute="translateX", time=20, value=5)
        cmds.setKeyframe(parent, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(parent, attribute="translateX", time=60, value=40)

        driven = cmds.polyCube(name="loom_end")[0]
        cmds.parentConstraint(target, driven)

        baker = SmartBake(objects=[driven])
        start, end = baker.get_time_range()

        self.assertGreaterEqual(
            end,
            60,
            "bake range stopped at the target's own last key, ignoring the "
            "animated ancestor that keeps carrying it",
        )
        self.assertLessEqual(start, 1)


class TestTimeRangeFromNetworkDriver(unittest.TestCase):
    """An unnamed driver type must still contribute to the auto bake range.

    Spline-IK squash/stretch drives ``.scale`` through a ``curveInfo``
    network, which the driver taxonomy does not name.  Such a driver resolved
    to no key times at all, so a scene driven only by one fell back to the
    playback range -- and a range that falls SHORT freezes the bake mid-shot.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_curve_info_driver_contributes_key_times(self):
        from mayatk.anim_utils._anim_utils import AnimUtils

        curve = cmds.curve(point=[(0, 0, 0), (5, 0, 0), (10, 0, 0)], degree=1)
        driver = cmds.cluster(f"{curve}.cv[1]", name="stretch_CL")[1]
        cmds.setKeyframe(driver, attribute="translateY", time=5, value=0)
        cmds.setKeyframe(driver, attribute="translateY", time=48, value=9)

        info = cmds.createNode("curveInfo", name="len_INFO")
        cmds.connectAttr(
            f"{cmds.listRelatives(curve, shapes=True)[0]}.worldSpace[0]",
            f"{info}.inputCurve",
        )

        times = AnimUtils.get_driver_animation_range(info, driver_type="unknown")

        self.assertTrue(times, "curveInfo driver resolved to no key times")
        self.assertEqual((min(times), max(times)), (5.0, 48.0))


class TestUnclassifiedNetworkDriver(unittest.TestCase):
    """A value-carrying network that ends in an unrecognized node type.

    Regression: wire-loom squash/stretch drove ``.scaleX`` through
    ``blendColors -> multiplyDivide -> curveInfo -> nurbsCurve``.
    ``trace_upstream`` walked into the passthrough ``blendColors``, failed
    to classify ``curveInfo``, and returned ``(None, None)`` -- dropping a
    channel that carries real animated values.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_curve_info_network_is_classified(self):
        """A curveInfo-driven scale must resolve to a driver, not None."""
        from mayatk.node_utils.attributes._attributes import Attributes

        cube = cmds.polyCube(name="stretch_cube")[0]
        curve = cmds.curve(point=[(0, 0, 0), (5, 0, 0), (10, 0, 0)], degree=1)
        info = cmds.createNode("curveInfo", name="len_INFO")
        cmds.connectAttr(
            f"{cmds.listRelatives(curve, shapes=True)[0]}.worldSpace[0]",
            f"{info}.inputCurve",
        )
        md = cmds.createNode("multiplyDivide", name="norm_MD")
        cmds.connectAttr(f"{info}.arcLength", f"{md}.input1X")
        blend = cmds.createNode("blendColors", name="stretch_BLEND")
        cmds.connectAttr(f"{md}.outputX", f"{blend}.color1R")
        cmds.connectAttr(f"{blend}.outputR", f"{cube}.scaleX")

        node, kind = Attributes.trace_upstream(f"{cube}.scaleX")

        self.assertIsNotNone(
            node, "curveInfo-driven scale traced to (None, None) and was dropped"
        )
        self.assertIsNotNone(kind)

    def test_network_driven_scale_requires_bake(self):
        """SmartBake must flag the network-driven scale channel."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.polyCube(name="stretch_cube")[0]
        curve = cmds.curve(point=[(0, 0, 0), (5, 0, 0), (10, 0, 0)], degree=1)
        info = cmds.createNode("curveInfo", name="len_INFO")
        cmds.connectAttr(
            f"{cmds.listRelatives(curve, shapes=True)[0]}.worldSpace[0]",
            f"{info}.inputCurve",
        )
        blend = cmds.createNode("blendColors", name="stretch_BLEND")
        cmds.connectAttr(f"{info}.arcLength", f"{blend}.color1R")
        cmds.connectAttr(f"{blend}.outputR", f"{cube}.scaleX")

        analysis = SmartBake(objects=[cube])._analyze_object(cube)

        self.assertTrue(analysis.requires_bake)
        self.assertIn("sx", analysis.all_driven_channels)


class TestBakeTargetFiltering(unittest.TestCase):
    """Nodes and channels that must never enter the bake set."""

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_ik_effector_is_not_a_bake_target(self):
        """ikEffector translate is IK plumbing, not animation.

        Maya wires ``effector.t`` from the chain's last joint, so the
        analysis classified it as a ``joint``-driven channel and baked it.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        j1 = cmds.joint(position=(0, 0, 0), name="ik_j1")
        cmds.joint(position=(5, 0, 0), name="ik_j2")
        cmds.joint(position=(10, 0, 0), name="ik_j3")
        handle, effector = cmds.ikHandle(
            startJoint=j1, endEffector="ik_j3", solver="ikRPsolver"
        )[:2]

        analysis = SmartBake().analyze()
        effector_long = cmds.ls(effector, long=True)[0]

        self.assertNotIn(
            effector_long,
            analysis,
            "ikEffector entered the bake set",
        )

    def test_static_direct_connect_visibility_is_skipped(self):
        """A .v wired from a keyless display toggle is a constant.

        A settings control's ``controlsVis`` attribute is a rig display
        switch -- it carries no keys, so baking it writes a flat constant
        across the whole range for no benefit.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        settings = cmds.spaceLocator(name="settings_CTRL")[0]
        cmds.addAttr(settings, longName="controlsVis", attributeType="bool")
        cmds.setAttr(f"{settings}.controlsVis", 1)
        ctrl = cmds.spaceLocator(name="some_CTRL")[0]
        cmds.connectAttr(f"{settings}.controlsVis", f"{ctrl}.visibility")

        analysis = SmartBake(objects=[ctrl])._analyze_object(ctrl)

        self.assertNotIn(
            "v",
            analysis.all_driven_channels,
            "constant visibility toggle was queued for bake",
        )
        self.assertFalse(analysis.requires_bake)

    def test_animated_direct_connect_visibility_is_kept(self):
        """The same wiring WITH keys on the source must still bake."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        settings = cmds.spaceLocator(name="settings_CTRL")[0]
        cmds.addAttr(settings, longName="controlsVis", attributeType="bool")
        cmds.setKeyframe(settings, attribute="controlsVis", time=1, value=0)
        cmds.setKeyframe(settings, attribute="controlsVis", time=10, value=1)
        ctrl = cmds.spaceLocator(name="some_CTRL")[0]
        cmds.connectAttr(f"{settings}.controlsVis", f"{ctrl}.visibility")

        analysis = SmartBake(objects=[ctrl])._analyze_object(ctrl)

        self.assertIn("v", analysis.all_driven_channels)


class TestRestoreUnderChangedWorkingUnit(unittest.TestCase):
    """A bake/restore cycle must not rescale the graph it puts back.

    Maya sizes an implicitly inserted ``unitConversion`` from the working unit
    in force at ``connectAttr`` time, so a restore can land under another
    unit than the one the graph was built in (the scene exporter's
    ``set_linear_unit`` task once staged its revert to the END of the run;
    a scene authored in centimeters and worked in meters does the same).
    Putting a rig's ``multiplyDivide.outputX -> transform.translateY`` link
    back under meters therefore inserts a cf=100 node where the scene had a
    direct connection, multiplying that channel by 100 for good.

    That is not hypothetical: it is how all seven PROPS wire-loom auto-bend
    channels came to be 100x too large (peak bow 229 cm instead of 2.3 cm,
    displacing the bind joints by up to 108 cm) once the mutated scene was
    saved.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        self._units = (
            cmds.currentUnit(q=True, linear=True),
            cmds.currentUnit(q=True, angle=True),
        )

    def tearDown(self):
        if self.maya_available:
            # these tests change the working unit deliberately; a failed
            # assertion must not leave it changed for every test after this one
            linear, angle = self._units
            cmds.currentUnit(linear=linear, angle=angle)
            cmds.file(new=True, force=True)

    @staticmethod
    def _conversion_factor(plug):
        """Factor of a unitConversion feeding *plug*, or None if direct."""
        src = cmds.listConnections(plug, source=True, destination=False, plugs=True)
        if not src:
            return None
        node = src[0].partition(".")[0]
        if cmds.nodeType(node) != "unitConversion":
            return None
        return cmds.getAttr(f"{node}.conversionFactor")

    @staticmethod
    def _auto_bend_network():
        """The loom auto-bend rig, reduced: CTRL worldMatrix -> distanceBetween
        -> plusMinusAverage -> clamp -> multiplyDivide -> translateY.

        The shape matters. A channel driven straight off a keyed animCurve is
        classified as already-animated and never baked, which silently makes
        this test measure nothing; a worldMatrix-rooted network is what
        SmartBake actually takes to an override layer.
        """
        start = cmds.spaceLocator(name="start_CTRL")[0]
        end = cmds.spaceLocator(name="end_CTRL")[0]
        cmds.setKeyframe(end, attribute="translateX", time=1, value=10)
        cmds.setKeyframe(end, attribute="translateX", time=10, value=2)
        dist = cmds.createNode("distanceBetween", name="ab_dist")
        cmds.connectAttr(f"{start}.worldMatrix[0]", f"{dist}.inMatrix1")
        cmds.connectAttr(f"{end}.worldMatrix[0]", f"{dist}.inMatrix2")
        pma = cmds.createNode("plusMinusAverage", name="ab_sub")
        cmds.setAttr(f"{pma}.operation", 2)
        cmds.setAttr(f"{pma}.input1D[0]", 10.0)
        cmds.connectAttr(f"{dist}.distance", f"{pma}.input1D[1]")
        clamp = cmds.createNode("clamp", name="ab_clamp")
        cmds.setAttr(f"{clamp}.maxR", 10000)
        cmds.connectAttr(f"{pma}.output1D", f"{clamp}.inputR")
        md = cmds.createNode("multiplyDivide", name="ab_mult")
        cmds.connectAttr(f"{clamp}.outputR", f"{md}.input1X")
        cmds.setAttr(f"{md}.input2X", 0.5)
        grp = cmds.group(empty=True, name="mid_autoBend_GRP")
        cmds.connectAttr(f"{md}.outputX", f"{grp}.translateY")
        return grp

    def test_restoring_a_linear_driver_under_metres_does_not_rescale_it(self):
        """The reported defect: a direct link comes back multiplied by 100."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        cmds.currentUnit(linear="cm")  # author it in cm, whatever the prefs say
        md = cmds.createNode("multiplyDivide", name="ab_mult")
        grp = cmds.group(empty=True, name="mid_autoBend_GRP")
        cmds.connectAttr(f"{md}.outputX", f"{grp}.translateY")
        self.assertIsNone(
            self._conversion_factor(f"{grp}.translateY"),
            "authored in cm, the link should be direct",
        )

        session = {
            "connections": BakeSessionStore.snapshot_connections(f"{grp}.translateY")
        }
        cmds.disconnectAttr(f"{md}.outputX", f"{grp}.translateY")

        cmds.currentUnit(linear="m")  # what the exporter leaves in force
        BakeSessionStore.restore_session(session)
        cmds.currentUnit(linear="cm")

        factor = self._conversion_factor(f"{grp}.translateY")
        self.assertAlmostEqual(
            1.0 if factor is None else factor,
            1.0,
            places=9,
            msg=f"restore rescaled the channel by {factor}x",
        )

    def test_override_layer_restore_under_metres_does_not_rescale(self):
        """The SECOND leak: Maya reconnects when the LAYER is deleted.

        ``restore_session``'s own connection replay is unit-safe, but an
        override-layer bake never records those connections at all -- the
        original wiring stays live under the layer's blend node, so nothing
        appears to need restoring. Deleting the layer makes MAYA re-establish
        the direct link, and it sizes any implicit unitConversion from the
        working unit in force at that moment. The exporter's is meters, so a
        rig's ``multiplyDivide.outputX -> translateY`` comes back x100 with no
        repaired code path anywhere near it.

        Measured on the PROPS looms: auto-bend bow 229 cm instead of 2.3 cm.
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=10)
        grp = self._auto_bend_network()
        self.assertIsNone(
            self._conversion_factor(f"{grp}.translateY"),
            "authored in cm, the link should be direct",
        )

        baked = SmartBake(
            objects=[grp], use_override_layer=True, delete_inputs=False
        ).execute()
        # a bake that baked nothing would make this test vacuous
        self.assertTrue(
            baked.override_layer, "no override layer was created -- nothing was baked"
        )

        cmds.currentUnit(linear="m")  # what the exporter leaves in force
        SmartBake.restore()
        cmds.currentUnit(linear="cm")

        factor = self._conversion_factor(f"{grp}.translateY")
        self.assertAlmostEqual(
            1.0 if factor is None else factor,
            1.0,
            places=9,
            msg=f"deleting the override layer rescaled the channel by {factor}x",
        )

    def test_override_layer_restore_keeps_a_REAL_conversion(self):
        """The layer path must put back the factor that was there, not 1.0.

        The linear case is safe by luck: the loom links were direct, so
        recording a flat 1.0 happened to be right. A channel that legitimately
        CARRIES a conversion proves whether the factor is actually read. A
        unitless output driving an ANGLE gets deg->rad (0.0174533) in a degree
        scene; restoring under radians is where Maya would insert none, so a
        snapshot that recorded 1.0 silently drops the factor and the channel
        comes back ~57x off.
        """
        from maya import cmds
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=10)
        grp = self._auto_bend_network()
        # re-point the same driven network at an ANGLE channel
        cmds.disconnectAttr("ab_mult.outputX", f"{grp}.translateY")
        cmds.connectAttr("ab_mult.outputX", f"{grp}.rotateY")
        authored = self._conversion_factor(f"{grp}.rotateY")
        self.assertIsNotNone(authored, "expected deg->rad in a degree scene")

        baked = SmartBake(
            objects=[grp], use_override_layer=True, delete_inputs=False
        ).execute()
        self.assertTrue(
            baked.override_layer, "no override layer was created -- nothing was baked"
        )

        cmds.currentUnit(angle="rad")
        SmartBake.restore()
        cmds.currentUnit(angle="deg")

        restored = self._conversion_factor(f"{grp}.rotateY")
        self.assertIsNotNone(restored, "the authored angular conversion was dropped")
        self.assertAlmostEqual(restored, authored, places=9)

    def test_a_conversion_that_was_already_there_is_preserved(self):
        """The fix must put back what WAS there, not force 1.0 blindly."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        cmds.currentUnit(angle="deg")  # author it in degrees, whatever the prefs say
        md = cmds.createNode("multiplyDivide", name="spin_mult")
        grp = cmds.group(empty=True, name="spin_GRP")
        # unitless -> ANGLE under degrees: Maya inserts deg->rad (0.0174533)
        cmds.connectAttr(f"{md}.outputX", f"{grp}.rotateY")
        authored = self._conversion_factor(f"{grp}.rotateY")
        self.assertIsNotNone(authored, "expected an angular conversion in a deg scene")

        session = {
            "connections": BakeSessionStore.snapshot_connections(f"{grp}.rotateY")
        }
        src = cmds.listConnections(
            f"{grp}.rotateY", source=True, destination=False, plugs=True
        )[0]
        cmds.disconnectAttr(src, f"{grp}.rotateY")

        cmds.currentUnit(angle="rad")  # a unit under which Maya would insert none
        BakeSessionStore.restore_session(session)
        cmds.currentUnit(angle="deg")

        restored = self._conversion_factor(f"{grp}.rotateY")
        self.assertIsNotNone(restored, "the angular conversion was dropped")
        self.assertAlmostEqual(restored, authored, places=9)


class TestFailedBakeLeavesNoState(unittest.TestCase):
    """A bake that fails part-way hands the scene back as it found it.

    The restore manifest was persisted only at the END of ``bake()``, so a phase
    that raised after the override layer existed left the layer, the cut
    offsetParentMatrix drive and its baked t/r/s curves in the scene with no
    session to reverse them -- and the layer write had already inserted a
    cf=100 unitConversion under the exporter's meters, latent until the orphan
    layer was deleted (auto-bend ty 400.0 for an authored 4.0; measured
    2026-09-27). A bake that keyed nothing handed its layer to the caller,
    whose bare delete under meters made the same x100 at once.

    Faults are injected by WRAPPING the real phase (it runs, then raises), so
    the scene holds everything that phase wrote.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        self._units = cmds.currentUnit(q=True, linear=True)
        cmds.currentUnit(linear="cm")  # author in cm, whatever the prefs say
        cmds.playbackOptions(minTime=1, maxTime=10)

    def tearDown(self):
        if self.maya_available:
            cmds.currentUnit(linear=self._units)
            cmds.file(new=True, force=True)

    @staticmethod
    def _raising_after(fn):
        """*fn* runs for real, then raises -- a fault after its writes."""

        def wrapper(*args, **kwargs):
            fn(*args, **kwargs)
            raise RuntimeError(f"injected after {fn.__name__}")

        return wrapper

    def _rig(self):
        """The loom auto-bend channel plus an offsetParentMatrix drive."""
        grp = TestRestoreUnderChangedWorkingUnit._auto_bend_network()
        mdrv = cmds.spaceLocator(name="mdrv_LOC")[0]
        cmds.setKeyframe(mdrv, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(mdrv, attribute="translateY", time=10, value=5)
        mm = cmds.createNode("multMatrix", name="opm_mm")
        cmds.connectAttr(f"{mdrv}.worldMatrix[0]", f"{mm}.matrixIn[0]")
        opm = cmds.group(empty=True, name="opm_GRP")
        cmds.connectAttr(f"{mm}.matrixSum", f"{opm}.offsetParentMatrix")
        return grp, opm

    @staticmethod
    def _ty(node, frame):
        cmds.currentTime(frame)
        return cmds.getAttr(f"{node}.translateY")

    def _assert_unbaked(self, grp, opm=None, authored=None):
        """No layer, no session, the drive wired as authored, factor 1.0."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        layers = [
            name
            for name in cmds.ls(type="animLayer") or []
            if name.startswith("SmartBake")
        ]
        self.assertEqual(layers, [], "the bake's override layer was left behind")
        self.assertEqual(BakeSessionStore.list_ids(), [])
        factor = TestRestoreUnderChangedWorkingUnit._conversion_factor(
            f"{grp}.translateY"
        )
        self.assertAlmostEqual(
            1.0 if factor is None else factor,
            1.0,
            places=9,
            msg=f"the failed bake rescaled the auto-bend channel by {factor}x",
        )
        if authored is not None:
            self.assertAlmostEqual(self._ty(grp, 10), authored, places=6)
        if opm:
            self.assertEqual(
                cmds.listConnections(
                    f"{opm}.offsetParentMatrix", source=True, plugs=True
                ),
                ["opm_mm.matrixSum"],
                "the cut offsetParentMatrix drive was not reconnected",
            )
            self.assertEqual(
                cmds.listConnections(opm, source=True, type="animCurve") or [],
                [],
                "the matrix pass's baked t/r/s curves were left behind",
            )

    def test_a_bake_that_raises_after_its_layer_rolls_back(self):
        """Every phase has run (the flatten is last); the rollback reverses it
        under the exporter's meters and the error still reaches the caller."""
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        cmds.currentUnit(linear="m")  # what the exporter leaves in force
        try:
            with patch.object(
                SmartBake,
                "_apply_flatten",
                self._raising_after(SmartBake._apply_flatten),
            ):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    SmartBake(objects=[grp, opm], use_override_layer=True).execute()
        finally:
            cmds.currentUnit(linear="cm")
        self._assert_unbaked(grp, opm, authored)

    def test_a_failed_rollback_keeps_the_session_for_a_manual_restore(self):
        """The bake's own error still propagates; the manifest is persisted so
        ``SmartBake.restore`` can finish what the rollback could not."""
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        cmds.currentUnit(linear="m")
        try:
            with (
                patch.object(
                    SmartBake,
                    "_apply_flatten",
                    self._raising_after(SmartBake._apply_flatten),
                ),
                patch.object(
                    BakeSessionStore,
                    "restore_session",
                    side_effect=RuntimeError("rollback broke"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    SmartBake(objects=[grp, opm], use_override_layer=True).execute()
            self.assertEqual(len(BakeSessionStore.list_ids()), 1)
            self.assertTrue(SmartBake.restore().success)
        finally:
            cmds.currentUnit(linear="cm")
        self._assert_unbaked(grp, opm, authored)

    def test_a_raise_before_the_matrix_cut_leaves_no_stash(self):
        """The matrix pass stashed each object's t/r/s curves up front, but the
        session only learned of a stash once its object's drive was cut: a raise
        in between (the sampling, the flatten's plan) left a locked, registered
        ``__smartBakeStash`` node the rollback could not see."""
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, opm = self._rig()
        cmds.setKeyframe(opm, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(opm, attribute="translateX", time=10, value=3)
        curve = cmds.listConnections(f"{opm}.translateX", type="animCurve")
        with patch.object(
            SmartBake,
            "_prepare_flatten",
            self._raising_after(SmartBake._prepare_flatten),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                SmartBake(objects=[grp, opm], use_override_layer=True).execute()
        self.assertEqual(cmds.ls("*__smartBakeStash*"), [])
        self.assertEqual(
            cmds.listConnections(f"{opm}.translateX", type="animCurve"), curve
        )
        self._assert_unbaked(grp)

    def test_a_raise_in_the_matrix_pass_puts_the_frame_back(self):
        """The matrix pass walks the timeline to sample its drives and put the
        frame back only when it ended: a raise after the walk left the scene
        on its last sampled frame, which no rollback holds."""
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, opm = self._rig()
        cmds.currentTime(4)
        with patch.object(
            SmartBake, "_write_matrix_keys", side_effect=RuntimeError("injected")
        ):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                SmartBake(objects=[grp, opm], use_override_layer=True).execute()
        self.assertEqual(cmds.currentTime(query=True), 4)
        self._assert_unbaked(grp, opm)

    def test_a_false_from_the_progress_callback_stops_the_bake_rolled_back(self):
        """The callback hears each step of the bake, and its ``False`` (the
        panel's progress bar, with Esc held on it) stops the bake there, mid
        timeline walk: the scene is handed back as the bake found it, the
        frame and the stashed curves included. Added: 2026-12-03"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        cmds.currentTime(4)
        heard = []

        def refuse_the_third(done, total, text):
            heard.append(text)
            return False if len(heard) == 3 else None

        with self.assertRaises(ptk.OperationCancelled):
            SmartBake(objects=[grp, opm], use_override_layer=True).execute(
                progress_callback=refuse_the_third
            )
        self.assertEqual(len(heard), 3, heard)
        self.assertEqual(cmds.currentTime(query=True), 4)
        self.assertEqual(cmds.ls("*__smartBakeStash*"), [])
        self._assert_unbaked(grp, opm, authored)

    def test_esc_stops_the_bake_at_its_next_step_rolled_back(self):
        """Esc cancels the scope a panel's slot arms (``@Cancelable``): the
        bake took no notice until it ended. It stops at its next step now,
        and the scene is handed back. Added: 2026-12-03"""
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        scope = ptk.CancelScope("bake")
        matrix_pass = SmartBake._bake_matrix_drivers

        def esc_then_the_matrix_pass(*args, **kwargs):
            scope.cancel("esc")  # held as the matrix pass begins
            return matrix_pass(*args, **kwargs)

        with (
            scope.activate(),
            patch.object(SmartBake, "_bake_matrix_drivers", esc_then_the_matrix_pass),
        ):
            with self.assertRaises(ptk.OperationCancelled):
                SmartBake(objects=[grp, opm], use_override_layer=True).execute()
        self.assertTrue(scope.consumed)
        self._assert_unbaked(grp, opm, authored)

    def _stopped_at(self, step, grp, opm, layer=True):
        """Bake the rig with the callback refusing the first step whose text
        starts with *step*, and prove the bake stopped there."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        heard = []

        def refuse(done, total, text):
            heard.append(text)
            return False if text.startswith(step) else None

        with self.assertRaises(ptk.OperationCancelled):
            SmartBake(
                objects=[grp, opm], use_override_layer=layer, optimize_keys="flat"
            ).execute(progress_callback=refuse)
        self.assertTrue(heard and heard[-1].startswith(step), heard)

    def test_a_stop_after_the_matrix_pass_hands_back_what_it_wrote(self):
        """Stopped as the layer's channels are sampled, the bake has already
        cut the offsetParentMatrix drive and keyed its t/r/s: the rollback
        reconnects the one and removes the other. Added: 2026-12-03"""
        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        cmds.currentTime(4)
        self._stopped_at("Sampling channels", grp, opm)
        self.assertEqual(cmds.currentTime(query=True), 4)
        self._assert_unbaked(grp, opm, authored)

    def test_a_stop_at_a_bake_group_hands_back_the_base_layer(self):
        """A base-layer bake stopped at a ``bakeResults`` group is rolled back
        from its record, the matrix pass's cut and keys with it.
        Added: 2026-12-03"""
        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        cmds.currentTime(4)
        self._stopped_at("Baking", grp, opm, layer=False)
        self.assertEqual(cmds.currentTime(query=True), 4)
        self._assert_unbaked(grp, opm, authored)

    def test_a_stop_at_the_optimize_hands_back_every_baked_curve(self):
        """Stopped at the optimize step, every channel is already baked: the
        rollback hands the whole bake back. Added: 2026-12-03"""
        grp, opm = self._rig()
        authored = self._ty(grp, 10)
        cmds.currentTime(4)
        self._stopped_at("Optimizing", grp, opm)
        self.assertEqual(cmds.currentTime(query=True), 4)
        self._assert_unbaked(grp, opm, authored)

    def test_a_stop_inside_the_cmds_keying_puts_the_pivot_translates_back(self):
        """A sample the om2 writer cannot land is keyed through cmds, whose
        ``xform -matrix`` parks a pivoted node's compensation in its pivot
        translates. No key or session record holds them, and they were put
        back only once the keying loop ended, so a stop inside it left them
        moved after the rollback. Fixed: 2026-12-03"""
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp, opm = self._rig()
        cmds.setKeyframe("mdrv_LOC", attribute="rotateZ", time=1, value=0)
        cmds.setKeyframe("mdrv_LOC", attribute="rotateZ", time=10, value=90)
        cmds.setAttr(f"{opm}.rotatePivot", 1.0, 2.0, 3.0)
        cmds.setAttr(f"{opm}.scalePivot", -1.0, 0.5, 2.0)
        with patch.object(SmartBake, "_write_matrix_keys", return_value=False):
            self._stopped_at("Keying matrix drivers: frame 5", grp, opm)
        for plug in ("rotatePivotTranslate", "scalePivotTranslate"):
            self.assertEqual(cmds.getAttr(f"{opm}.{plug}")[0], (0.0, 0.0, 0.0), plug)
        self._assert_unbaked(grp, opm)

    def test_the_bake_holds_the_viewport_still(self):
        """Each of a bake's frame changes could redraw an interactive Maya's
        viewport: the whole bake runs with refresh suspended (its optimize
        step alone held it before), and the panel's progress bar shows it
        working. Added: 2026-12-03"""
        from contextlib import contextmanager
        from unittest.mock import patch
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.core_utils._core_utils import CoreUtils

        grp, opm = self._rig()
        depth, held = [0], []
        body = SmartBake._bake

        @contextmanager
        def suspended():
            depth[0] += 1
            try:
                yield
            finally:
                depth[0] -= 1

        def watched(baker, *args, **kwargs):
            held.append(depth[0])
            return body(baker, *args, **kwargs)

        with (
            patch.object(CoreUtils, "suspended_refresh", suspended),
            patch.object(SmartBake, "_bake", watched),
        ):
            SmartBake(objects=[grp, opm], use_override_layer=True).execute()
        self.assertEqual(held, [1], "the bake ran with the viewport live")

    def test_a_refused_object_keeps_its_drive(self):
        """A matrix-driven joint whose segmentScaleCompensate is locked is
        refused only after its drive was cut and its offset reset: the refusal
        took its record out of the session and left both, so neither the
        rollback nor a restore could put the drive back."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        self._rig()
        cmds.select(clear=True)
        jnt = cmds.joint(name="ssc_JNT")
        cmds.connectAttr("opm_mm.matrixSum", f"{jnt}.offsetParentMatrix")
        cmds.setAttr(f"{jnt}.segmentScaleCompensate", 1, lock=True)
        cmds.currentTime(5)
        offset = cmds.getAttr(f"{jnt}.offsetParentMatrix")

        result = SmartBake(objects=[jnt], use_override_layer=False).execute()

        self.assertIn(jnt, result.skipped)
        self.assertEqual(
            cmds.listConnections(
                f"{jnt}.offsetParentMatrix", source=True, destination=False, plugs=True
            ),
            ["opm_mm.matrixSum"],
        )
        self.assertEqual(cmds.getAttr(f"{jnt}.offsetParentMatrix"), offset)

    def test_a_bake_that_keys_nothing_removes_its_own_layer(self):
        """Every bakeResults group fails (caught per group), so nothing is
        baked and no session is recorded -- the layer the failed calls wrote
        into goes with the bake, its conversions re-pinned, instead of reaching
        a caller that could only delete it under the export's unit."""
        from unittest.mock import patch
        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        grp = TestRestoreUnderChangedWorkingUnit._auto_bend_network()
        authored = self._ty(grp, 10)
        real = AnimUtils.bake.__func__
        cmds.currentUnit(linear="m")
        try:
            with (
                patch.object(SmartBake, "SAMPLE_LAYER_BAKE", False),
                patch.object(AnimUtils, "bake", classmethod(self._raising_after(real))),
            ):
                result = SmartBake(objects=[grp], use_override_layer=True).execute()
        finally:
            cmds.currentUnit(linear="cm")
        self.assertFalse(result.baked, "the fixture baked something")
        self.assertIsNone(result.session_id)
        self.assertIsNone(result.override_layer)
        self._assert_unbaked(grp, authored=authored)


# -----------------------------------------------------------------------------


class TestPerObjectBakeRanges(unittest.TestCase):
    """bake() samples each object over the frames ITS drivers need.

    bakeResults cost tracks frames (halving the range halves it), so one
    global union range paid for every object what its longest sibling
    needed. A keyed driver yields its key extent, a provably static one a
    single frame, and anything the resolver cannot prove gets the global
    range -- what every object got before -- so a wrong call costs frames,
    never motion.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=200)

    def tearDown(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _keyed_locator(name, start, end, attr="translateX"):
        loc = cmds.spaceLocator(name=name)[0]
        cmds.setKeyframe(loc, attribute=attr, time=start, value=0)
        cmds.setKeyframe(loc, attribute=attr, time=end, value=10)
        return loc

    @staticmethod
    def _keys(obj, attr="tx"):
        return cmds.keyframe(f"{obj}.{attr}", query=True, keyframeCount=True) or 0

    def _spanning_object(self, start, end):
        """A driven object keyed over *start*..*end*, so the global range is
        wider than the one under test and a narrowed range is visible."""
        loc = self._keyed_locator(f"span_{start}_{end}_LOC", start, end)
        cube = cmds.polyCube(name=f"span_{start}_{end}_cube")[0]
        cmds.pointConstraint(loc, cube)
        return cube

    def _bake(self, objects, **kwargs):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        baker = SmartBake(objects=objects, use_override_layer=False, **kwargs)
        return baker.bake(baker.analyze())

    def test_static_target_bakes_one_frame(self):
        static_loc = cmds.spaceLocator(name="static_LOC")[0]
        cmds.setAttr(f"{static_loc}.translate", 5.0, 2.0, -3.0)
        static_cube = cmds.polyCube(name="static_cube")[0]
        cmds.parentConstraint(static_loc, static_cube)
        moving_loc = self._keyed_locator("moving_LOC", 1, 50)
        moving_cube = cmds.polyCube(name="moving_cube")[0]
        cmds.parentConstraint(moving_loc, moving_cube)

        result = self._bake([static_cube, moving_cube])

        self.assertEqual(result.time_range, (1, 50))
        self.assertEqual(result.object_time_ranges[static_cube], (1, 1))
        self.assertEqual(result.object_time_ranges[moving_cube], (1, 50))
        self.assertEqual(self._keys(static_cube), 1)
        self.assertEqual(self._keys(moving_cube), 50)
        for frame in (1, 25, 50):
            cmds.currentTime(frame)
            self.assertAlmostEqual(cmds.getAttr(f"{static_cube}.tx"), 5.0, places=5)

    def test_static_target_under_animated_parent_keeps_the_parent_range(self):
        """A constraint pins the child in WORLD space: a moving parent changes
        its locals every frame even when the target never moves."""
        static_loc = cmds.spaceLocator(name="static_LOC")[0]
        cmds.setAttr(f"{static_loc}.translate", 5.0, 2.0, -3.0)
        grp = cmds.group(empty=True, name="anim_GRP")
        cmds.setKeyframe(grp, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(grp, attribute="translateX", time=30, value=10)
        cube = cmds.polyCube(name="child_cube")[0]
        cube = cmds.parent(cube, grp)[0]
        cube = cmds.ls(cube, long=True)[0]
        cmds.parentConstraint(static_loc, cube)

        result = self._bake([cube])

        self.assertEqual(result.object_time_ranges[cube], (1, 30))
        self.assertEqual(self._keys(cube), 30)

    def test_a_motion_path_covers_its_up_object_and_its_curves_transform(self):
        """A motion path's output follows every input: its uValue, the curve's
        world space (a keyed curve transform moves it) and an up object's
        matrix. Bug: its range was read from uValue alone, so an up object or
        a curve transform keyed past uValue's keys lost its motion past them.
        Fixed: 2026-12-03"""
        self._spanning_object(1, 100)
        up = self._keyed_locator("up_LOC", 1, 40, attr="translateY")
        curve = cmds.curve(degree=1, point=[(0, 0, 0), (10, 0, 0)], name="path_crv")
        follower = cmds.polyCube(name="follower")[0]
        cmds.pathAnimation(
            follower,
            curve,
            fractionMode=True,
            follow=True,
            startTimeU=1,
            endTimeU=10,
            worldUpType="object",
            worldUpObject=up,
        )
        carried = cmds.curve(
            degree=1, point=[(0, 0, 5), (10, 0, 5)], name="carried_crv"
        )
        cmds.setKeyframe(carried, attribute="translateZ", time=1, value=0)
        cmds.setKeyframe(carried, attribute="translateZ", time=60, value=8)
        rider = cmds.polyCube(name="rider")[0]
        cmds.pathAnimation(rider, carried, fractionMode=True, startTimeU=1, endTimeU=10)

        result = self._bake([follower, rider])

        self.assertEqual(result.object_time_ranges[follower], (1, 40))
        self.assertEqual(result.object_time_ranges[rider], (1, 60))

    def test_a_motion_path_nothing_moves_bakes_one_frame_on_the_path(self):
        """A motion path whose every input is still (an unkeyed uValue on a
        still curve) holds its object still, so it bakes one frame, where the
        path puts it. Its range was read from uValue alone, and an unkeyed
        one took the whole range. Changed: 2026-12-03"""
        self._spanning_object(1, 100)
        curve = cmds.curve(degree=1, point=[(0, 0, 0), (10, 0, 0)], name="still_crv")
        rider = cmds.polyCube(name="still_rider")[0]
        path = cmds.pathAnimation(
            rider, curve, fractionMode=True, startTimeU=1, endTimeU=10
        )
        cmds.cutKey(path, attribute="uValue")
        cmds.setAttr(f"{path}.uValue", 0.5)

        result = self._bake([rider])

        self.assertEqual(result.object_time_ranges[rider], (1, 1))
        self.assertEqual(self._keys(rider), 1)
        for frame in (1, 50):
            cmds.currentTime(frame)
            self.assertAlmostEqual(cmds.getAttr(f"{rider}.translateX"), 5.0, places=4)

    def test_staggered_drivers_get_their_own_ranges(self):
        loc_a = self._keyed_locator("a_LOC", 10, 20)
        loc_b = self._keyed_locator("b_LOC", 100, 200)
        cube_a = cmds.polyCube(name="cube_a")[0]
        cube_b = cmds.polyCube(name="cube_b")[0]
        cmds.pointConstraint(loc_a, cube_a)
        cmds.pointConstraint(loc_b, cube_b)

        result = self._bake([cube_a, cube_b])

        self.assertEqual(result.time_range, (10, 200))
        self.assertEqual(result.object_time_ranges[cube_a], (10, 20))
        self.assertEqual(result.object_time_ranges[cube_b], (100, 200))
        self.assertEqual(self._keys(cube_a), 11)
        self.assertEqual(self._keys(cube_b), 101)

    def test_a_matrix_window_between_two_samples_is_keyed_at_its_ends(self):
        """The matrix pass sampled every object on one grid laid from the
        bake's start: a drive whose window fell between two samples got no
        frame at all, so its offset was cut and nothing keyed, the motion
        lost; a wider window lost its own ends."""

        def offset_driven(name, start, end):
            loc = self._keyed_locator(f"{name}_LOC", start, end, attr="translateY")
            mm = cmds.createNode("multMatrix", name=f"{name}_mm")
            cmds.connectAttr(f"{loc}.worldMatrix[0]", f"{mm}.matrixIn[0]")
            grp = cmds.group(empty=True, name=f"{name}_GRP")
            cmds.connectAttr(f"{mm}.matrixSum", f"{grp}.offsetParentMatrix")
            return grp

        offset_driven("wide", 1, 30)
        narrow = offset_driven("narrow", 12, 14)

        self._bake(["wide_GRP", narrow], sample_by=5)

        times = cmds.keyframe(f"{narrow}.translateY", query=True, timeChange=True)
        self.assertEqual((times or [None])[0], 12.0)
        self.assertEqual((times or [None])[-1], 14.0)
        cmds.currentTime(14)
        self.assertAlmostEqual(cmds.getAttr(f"{narrow}.translateY"), 10.0, places=4)

    def test_constraint_chain_resolves_through_the_intermediate(self):
        """A target that is itself constrained reports no keys of its own.
        The walk follows the intermediate constraint to the keyed root
        behind it rather than giving up -- and must not read as static."""
        root = self._keyed_locator("root_LOC", 10, 40)
        spanner = self._spanning_object(
            1, 120
        )  # something else widens the global range
        mid = cmds.polyCube(name="mid_cube")[0]
        tip = cmds.polyCube(name="tip_cube")[0]
        cmds.pointConstraint(root, mid)
        cmds.pointConstraint(mid, tip)

        result = self._bake([mid, tip, spanner])

        self.assertEqual(result.time_range, (1, 120))
        self.assertEqual(result.object_time_ranges[mid], (10, 40))
        self.assertEqual(result.object_time_ranges[tip], (10, 40))
        self.assertEqual(self._keys(tip), 31)

    def test_matrix_network_resolves_to_its_animated_leaf(self):
        """An ``offsetParentMatrix`` drive through a matrix network: the walk
        continues through multMatrix to the keyed transform feeding it
        instead of stopping at the first node it did not expect."""
        driver = self._keyed_locator("mtx_driver_LOC", 20, 60)
        spanner = self._spanning_object(1, 150)
        group = cmds.group(empty=True, name="mtx_parent_GRP")
        cube = cmds.parent(cmds.polyCube(name="mtx_cube")[0], group)[0]
        mult = cmds.createNode("multMatrix", name="mtx_MM")
        cmds.connectAttr(f"{driver}.worldMatrix[0]", f"{mult}.matrixIn[0]")
        cmds.connectAttr(f"{group}.worldInverseMatrix[0]", f"{mult}.matrixIn[1]")
        cmds.connectAttr(f"{mult}.matrixSum", f"{cube}.offsetParentMatrix")

        result = self._bake([cube, spanner])

        self.assertEqual(result.time_range, (1, 150))
        self.assertEqual(result.object_time_ranges[cube], (20, 60))
        self.assertEqual(self._keys(cube), 41)

    def test_matrix_objects_keep_their_own_ranges_in_one_pass(self):
        """Two matrix drives with different key extents each get their own
        keys. The pass walks the timeline ONCE for the whole set -- every
        currentTime is a full scene evaluation -- and narrows only the reads
        and the keys, so a mixed set must not smear one object's range onto
        the other."""
        spanner = self._spanning_object(1, 150)
        made = {}
        for name, first, last in (("early", 10, 30), ("late", 100, 140)):
            driver = self._keyed_locator(f"{name}_driver_LOC", first, last)
            group = cmds.group(empty=True, name=f"{name}_parent_GRP")
            cube = cmds.parent(cmds.polyCube(name=f"{name}_cube")[0], group)[0]
            mult = cmds.createNode("multMatrix", name=f"{name}_MM")
            cmds.connectAttr(f"{driver}.worldMatrix[0]", f"{mult}.matrixIn[0]")
            cmds.connectAttr(f"{group}.worldInverseMatrix[0]", f"{mult}.matrixIn[1]")
            cmds.connectAttr(f"{mult}.matrixSum", f"{cube}.offsetParentMatrix")
            made[name] = (cube, first, last)

        worlds = {}
        for name, (cube, first, last) in made.items():
            for frame in (first, (first + last) // 2, last):
                cmds.currentTime(frame)
                worlds[(name, frame)] = cmds.xform(
                    cube, query=True, worldSpace=True, matrix=True
                )

        result = self._bake([c for c, _, _ in made.values()] + [spanner])

        for name, (cube, first, last) in made.items():
            self.assertEqual(result.object_time_ranges[cube], (first, last))
            self.assertEqual(self._keys(cube), last - first + 1, name)
            for frame in (first, (first + last) // 2, last):
                cmds.currentTime(frame)
                baked = cmds.xform(cube, query=True, worldSpace=True, matrix=True)
                for got, want in zip(baked, worlds[(name, frame)]):
                    self.assertAlmostEqual(got, want, places=5, msg=f"{name}@{frame}")

    def test_utility_network_resolves_through_math_nodes(self):
        """The scalar half of a rig's plumbing -- multiplyDivide into a
        condition -- traces to the keyed leaf behind it."""
        driver = self._keyed_locator("math_driver_LOC", 30, 45)
        spanner = self._spanning_object(1, 90)
        multiply = cmds.createNode("multiplyDivide", name="math_MD")
        condition = cmds.createNode("condition", name="math_COND")
        cmds.connectAttr(f"{driver}.translateX", f"{multiply}.input1X")
        cmds.setAttr(f"{multiply}.input2X", 2.0)
        cmds.connectAttr(f"{multiply}.outputX", f"{condition}.colorIfTrueR")
        target = cmds.spaceLocator(name="math_target_LOC")[0]
        cmds.connectAttr(f"{condition}.outColorR", f"{target}.translateY")
        cube = cmds.polyCube(name="math_cube")[0]
        cmds.pointConstraint(target, cube)

        result = self._bake([cube, spanner])

        self.assertEqual(result.object_time_ranges[cube], (30, 45))

    def test_constraint_to_an_ik_driven_joint_covers_the_ik_range(self):
        """An IK solver writes a chain joint's rotation with NO connection to
        show for it, so a wire-walk alone sees an unkeyed, unconstrained
        joint and would call anything following it static -- losing the
        motion. The joint has to report the handle that solves it."""
        cmds.select(clear=True)
        root = cmds.joint(name="ik_root_JNT", position=(0, 0, 0))
        mid = cmds.joint(name="ik_mid_JNT", position=(0, 5, 0))
        tip = cmds.joint(name="ik_tip_JNT", position=(0, 10, 0))
        cmds.joint(root, edit=True, orientJoint="xyz")
        handle = cmds.ikHandle(startJoint=root, endEffector=tip, solver="ikRPsolver")[0]
        cmds.setKeyframe(handle, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(handle, attribute="translateX", time=15, value=6)
        spanner = self._spanning_object(1, 120)
        cube = cmds.polyCube(name="follower_cube")[0]
        cmds.parentConstraint(mid, cube)

        result = self._bake([cube, spanner])

        self.assertEqual(result.time_range, (1, 120))
        self.assertEqual(result.object_time_ranges[cube], (5, 15))

    def test_spline_ik_covers_the_curve_that_shapes_the_chain(self):
        """A spline solver's chain follows its CURVE. When that curve is
        skinned to joints keyed somewhere else entirely -- the shape of every
        wire-loom rig in production -- the handle's own placement says
        nothing about when the chain moves."""
        cmds.select(clear=True)
        chain = [
            cmds.joint(name=f"spline_{i}_JNT", position=(0, i * 3.0, 0))
            for i in range(4)
        ]
        _handle, _effector, curve = cmds.ikHandle(
            startJoint=chain[0],
            endEffector=chain[-1],
            solver="ikSplineSolver",
            createCurve=True,
            numSpans=2,
        )
        cmds.select(clear=True)
        drv_a = cmds.joint(name="curve_drv_a_JNT", position=(0, 0, 0))
        cmds.select(clear=True)
        drv_b = cmds.joint(name="curve_drv_b_JNT", position=(0, 9, 0))
        cmds.skinCluster(drv_a, drv_b, curve, toSelectedBones=True)
        cmds.setKeyframe(drv_b, attribute="translateX", time=40, value=0)
        cmds.setKeyframe(drv_b, attribute="translateX", time=80, value=5)
        spanner = self._spanning_object(1, 200)
        cube = cmds.polyCube(name="spline_follower_cube")[0]
        cmds.parentConstraint(chain[2], cube)

        result = self._bake([cube, spanner])

        self.assertEqual(result.time_range, (1, 200))
        self.assertEqual(result.object_time_ranges[cube], (40, 80))

    def test_a_sheared_folded_local_is_reported_not_lost_quietly(self):
        """A matrix drive whose folded local (``matrix x offsetParentMatrix``)
        SHEARS has no translate/rotate/scale form -- the bake writes the shear
        per frame, it is never keyed, and it is zeroed at the end, so the
        world drifts and the drift compounds down a chain (measured: 0.32 per
        link, 7.8 cm at the tip of a production 22-joint wire loom). A fold
        with an orthogonal world is world-fitted exactly instead
        (TestShearedMatrixFlatten); this root node's world itself shears, so
        nothing can hold it -- the bake must at least say so."""
        from unittest import mock

        cube = cmds.polyCube(name="sheared_cube")[0]
        cmds.setAttr(f"{cube}.rotateZ", 30)  # rotate BEFORE the offset's scale
        compose = cmds.createNode("composeMatrix", name="shear_CM")
        cmds.setAttr(f"{compose}.inputScaleX", 2.0)  # non-uniform, so R*S shears
        cmds.setKeyframe(compose, attribute="inputTranslateX", time=1, value=0)
        cmds.setKeyframe(compose, attribute="inputTranslateX", time=20, value=5)
        cmds.connectAttr(f"{compose}.outputMatrix", f"{cube}.offsetParentMatrix")

        with mock.patch.object(cmds, "warning") as warned:
            self._bake([cube])

        said = " ".join(str(call) for call in warned.call_args_list)
        self.assertIn("SHEAR", said.upper(), f"no shear warning; got {said!r}")
        self.assertIn("baked in place", said)
        self.assertIn("sheared_cube", said)

    def test_unvetted_node_type_still_falls_back(self):
        """A node the walk has no ruling on keeps the global range. A
        frameCache reads its input curve at a DIFFERENT time, so its key
        extent proves nothing -- exactly the case the whitelist protects."""
        driver = self._keyed_locator("fc_driver_LOC", 10, 20)
        spanner = self._spanning_object(1, 90)
        cache = cmds.createNode("frameCache", name="fc_NODE")
        cmds.connectAttr(f"{driver}.translateX", f"{cache}.stream")
        target = cmds.spaceLocator(name="fc_target_LOC")[0]
        cmds.connectAttr(f"{cache}.varying", f"{target}.translateY")
        cube = cmds.polyCube(name="fc_cube")[0]
        cmds.pointConstraint(target, cube)

        result = self._bake([cube, spanner])

        self.assertEqual(result.object_time_ranges[cube], result.time_range)

    def test_an_unvetted_driver_bakes_one_frame_where_nothing_reads_time(self):
        """Nothing in the scene reads time, so nothing in it can change with
        the frame: a node the walk has no ruling on then costs no frames.
        Measured on a real tube rig with no animation: 2,745 constant curves
        of 11,251 keys each, 160 MB of a 166 MB FBX."""
        cache = cmds.createNode("frameCache", name="fc_NODE")
        cmds.setAttr(f"{cache}.stream", 3.0)
        target = cmds.spaceLocator(name="fc_target_LOC")[0]
        cmds.connectAttr(f"{cache}.varying", f"{target}.translateY")
        cube = cmds.polyCube(name="fc_cube")[0]
        cmds.pointConstraint(target, cube)

        result = self._bake([cube])

        self.assertEqual(result.object_time_ranges[cube], (1, 1))
        self.assertEqual(self._keys(cube, "ty"), 1)

    def test_an_unvetted_driver_keeps_the_global_range_beside_a_time_expression(
        self,
    ):
        """An expression that reads time moves things with no curve anywhere,
        so the scene can change with the frame and "unknown" stays unknown."""
        expr_cube = cmds.polyCube(name="expr_cube")[0]
        cmds.expression(s=f"{expr_cube}.ty = sin(time * 2) * 5;")
        cache = cmds.createNode("frameCache", name="fc_NODE")
        cmds.setAttr(f"{cache}.stream", 3.0)
        target = cmds.spaceLocator(name="fc_target_LOC")[0]
        cmds.connectAttr(f"{cache}.varying", f"{target}.translateY")
        cube = cmds.polyCube(name="fc_cube")[0]
        cmds.pointConstraint(target, cube)

        result = self._bake([cube, expr_cube])

        self.assertEqual(result.object_time_ranges[cube], (1, 200))
        self.assertEqual(self._keys(cube, "ty"), 200)

    def test_a_narrowed_bake_reproduces_the_authored_world_everywhere(self):
        """The safety property the whole per-object range rests on: outside
        its own range the baked curve HOLDS its end value, and that has to be
        what the rig was doing there. Sampled inside and outside, against the
        authored evaluation."""
        root = self._keyed_locator("root_LOC", 40, 80)
        spanner = self._spanning_object(1, 160)
        cube = cmds.polyCube(name="narrowed_cube")[0]
        cmds.parentConstraint(root, cube)

        probes = (1, 20, 40, 60, 80, 120, 160)
        authored = {}
        for frame in probes:
            cmds.currentTime(frame)
            authored[frame] = cmds.xform(cube, query=True, worldSpace=True, matrix=True)

        result = self._bake([cube, spanner])

        self.assertEqual(result.object_time_ranges[cube], (40, 80))
        self.assertEqual(self._keys(cube), 41)
        for frame in probes:
            cmds.currentTime(frame)
            baked = cmds.xform(cube, query=True, worldSpace=True, matrix=True)
            for got, want in zip(baked, authored[frame]):
                self.assertAlmostEqual(got, want, places=5, msg=f"frame {frame}")

    def test_time_expression_falls_back_to_the_global_range(self):
        loc = self._keyed_locator("span_LOC", 1, 60)
        keyed_cube = cmds.polyCube(name="keyed_cube")[0]
        cmds.pointConstraint(loc, keyed_cube)
        expr_cube = cmds.polyCube(name="expr_cube")[0]
        cmds.expression(s=f"{expr_cube}.ty = sin(time * 2) * 5;")

        result = self._bake([keyed_cube, expr_cube])

        self.assertEqual(result.object_time_ranges[expr_cube], (1, 60))
        self.assertEqual(self._keys(expr_cube, "ty"), 60)

    def test_cycling_driver_falls_back_to_the_global_range(self):
        loc_short = self._keyed_locator("cycle_LOC", 1, 20)
        cmds.setInfinity(loc_short, attribute="translateX", postInfinite="cycle")
        loc_long = self._keyed_locator("long_LOC", 1, 100)
        cube_short = cmds.polyCube(name="cycle_cube")[0]
        cube_long = cmds.polyCube(name="long_cube")[0]
        cmds.pointConstraint(loc_short, cube_short)
        cmds.pointConstraint(loc_long, cube_long)

        result = self._bake([cube_short, cube_long])

        self.assertEqual(result.object_time_ranges[cube_short], (1, 100))
        self.assertEqual(self._keys(cube_short), 100)

    def test_explicit_time_range_applies_to_every_object(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        static_loc = cmds.spaceLocator(name="static_LOC")[0]
        cube = cmds.polyCube(name="static_cube")[0]
        cmds.parentConstraint(static_loc, cube)

        baker = SmartBake(objects=[cube], use_override_layer=False)
        result = baker.bake(baker.analyze(), time_range=(1, 30))

        self.assertEqual(result.time_range, (1, 30))
        self.assertEqual(result.object_time_ranges[cube], (1, 30))
        self.assertEqual(self._keys(cube), 30)

    def test_every_driver_kind_names_a_reader(self):
        """The driver kinds are a table (``_TimeDependency._DRIVER_READERS``),
        so a new kind lands as a reader and its row, where it was a branch of
        an if/elif chain: each row names a reader that exists.
        Added: 2026-12-03"""
        from mayatk.anim_utils.smart_bake._smart_bake import _TimeDependency

        missing = [
            (kind, reader)
            for kind, reader in _TimeDependency._DRIVER_READERS.items()
            if not callable(getattr(_TimeDependency, reader, None))
        ]
        self.assertEqual(missing, [])

    def test_driven_key_range_follows_its_driver(self):
        def build(keyed):
            cmds.file(new=True, force=True)
            driver = cmds.polyCube(name="sdk_driver")[0]
            driven = cmds.polyCube(name="sdk_driven")[0]
            for dv, v in ((0, 0), (10, 5)):
                cmds.setDrivenKeyframe(
                    f"{driven}.ty", currentDriver=f"{driver}.tx", dv=dv, v=v
                )
            if keyed:
                cmds.setKeyframe(driver, attribute="tx", time=5, value=0)
                cmds.setKeyframe(driver, attribute="tx", time=15, value=10)
            return driven

        driven = build(keyed=False)
        self.assertEqual(self._bake([driven]).object_time_ranges[driven], (1, 1))

        driven = build(keyed=True)
        result = self._bake([driven])
        self.assertEqual(result.object_time_ranges[driven], (5, 15))
        self.assertEqual(self._keys(driven, "ty"), 11)


class TestKeyedAndConstrainedPairBlend(unittest.TestCase):
    """An object keyed AND constrained evaluates through a ``pairBlend``, whose
    output is reproducible from ONE input only at a static weight of 0 or 1
    (backlog 2026-09-15). The walk used to return whichever input
    ``listConnections`` yielded first -- the object's own curve -- so every
    channel classified as "keyframe": the object never baked, and baked beside
    another constrained object it vanished from both ``baked`` and ``skipped``.

    The rule, per channel group: its input is its MODE when the mode pins one
    (Maya pins every constrained channel with no key of its own to the
    constraint, "Input 2 Only"), else the WEIGHT's -- 0 and static -> the keyed
    input, 1 and static -> the constraint. One input for every group names that
    driver; anything else -- groups that disagree, a weight strictly between, or
    an animated one (Maya's on/off switch keys it) -> bake, because no one input
    describes the result.
    """

    ALL = ("tx", "ty", "tz", "rx", "ry", "rz")

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=40)

    def tearDown(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _fixture(weight=None, weight_keys=None, own_keys_to=10, keyed=("tx",)):
        """A locator keyed tx 0->5 / rx 0->90 over 1-10 drives a cube that is
        itself keyed (tx 3 -> -3 over 1-*own_keys_to*, and each other *keyed*
        channel 0 -> 1) and parent-constrained to it. Returns
        ``(locator, cube, pairBlend)``."""
        loc = cmds.spaceLocator(name="pb_drv_loc")[0]
        for frame, tx, rx in ((1, 0.0, 0.0), (10, 5.0, 90.0)):
            cmds.setKeyframe(loc, attribute="tx", time=frame, value=tx)
            cmds.setKeyframe(loc, attribute="rx", time=frame, value=rx)
        cube = cmds.polyCube(name="pb_keyed_cube")[0]
        cmds.setKeyframe(cube, attribute="tx", time=1, value=3.0)
        cmds.setKeyframe(cube, attribute="tx", time=own_keys_to, value=-3.0)
        for attr in keyed:
            if attr != "tx":
                cmds.setKeyframe(cube, attribute=attr, time=1, value=0.0)
                cmds.setKeyframe(cube, attribute=attr, time=10, value=1.0)
        cmds.parentConstraint(loc, cube)
        blends = cmds.listConnections(
            f"{cube}.tx", source=True, destination=False, type="pairBlend"
        )
        if weight is not None:
            cmds.setAttr(f"{cube}.blendParent1", weight)
        for frame, value in weight_keys or ():
            cmds.setKeyframe(cube, attribute="blendParent1", time=frame, value=value)
        return loc, cube, (blends or [None])[0]

    def test_the_fixture_is_a_pair_blend_following_its_constraint(self):
        """Guard: the shape under test really forms, and weight 1 really means
        the constraint wins (a green below is meaningless without it)."""
        loc, cube, blend = self._fixture()
        self.assertIsNotNone(blend, "no pairBlend formed")
        for frame in (1, 5, 10):
            cmds.currentTime(frame)
            self.assertAlmostEqual(
                cmds.getAttr(f"{cube}.tx"), cmds.getAttr(f"{loc}.tx"), places=4
            )
        # Maya's own layout, which the rule reads: the keyed channel blends by
        # the weight, every unkeyed one is pinned to the constraint ...
        modes = ("translateXMode", "translateYMode", "translateZMode", "rotateMode")
        self.assertEqual([cmds.getAttr(f"{blend}.{m}") for m in modes], [0, 2, 2, 2])
        # ... and a cube keyed on all six blends every group.
        cmds.file(new=True, force=True)
        _loc, _cube, blend = self._fixture(keyed=self.ALL)
        self.assertEqual([cmds.getAttr(f"{blend}.{m}") for m in modes], [0, 0, 0, 0])

    def test_weight_one_is_the_constraint_and_bakes(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _loc, cube, _blend = self._fixture()
        analysis = SmartBake(objects=[cube]).analyze()[cube]
        self.assertEqual(
            sorted(analysis.driven_channels.get("constraint", [])),
            ["rx", "ry", "rz", "tx", "ty", "tz"],
        )
        result = SmartBake(objects=[cube]).bake()
        self.assertIn(cube, result.baked)
        self.assertIsNotNone(result.override_layer)

    def test_weight_zero_still_bakes_what_maya_pins_to_the_constraint(self):
        """Keyed on tx only: at a weight of 0 tx is its keys, but the other five
        channels still follow the constraint (pinned "Input 2 Only") -- the cube
        keeps rotating with the locator -- so it bakes."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _loc, cube, blend = self._fixture(weight=0.0)
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(f"{cube}.rx"), 90.0, places=3)
        analysis = SmartBake(objects=[cube]).analyze()[cube]
        self.assertEqual(analysis.source_nodes.get("pairBlend"), [blend])
        self.assertIn(cube, SmartBake(objects=[cube]).bake().baked)

    def test_weight_zero_on_a_fully_keyed_object_is_the_keys(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _loc, cube, _blend = self._fixture(weight=0.0, keyed=self.ALL)
        analysis = SmartBake(objects=[cube]).analyze()[cube]
        self.assertFalse(analysis.requires_bake, analysis.driven_channels)
        self.assertEqual(sorted(analysis.already_keyed), sorted(self.ALL))
        result = SmartBake(objects=[cube]).bake()
        self.assertNotIn(cube, result.baked)
        self.assertIn(cube, result.skipped)
        self.assertTrue(result.skip_reasons.get(cube))

    def test_a_partial_weight_bakes(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _loc, cube, blend = self._fixture(weight=0.5)
        analysis = SmartBake(objects=[cube]).analyze()[cube]
        self.assertTrue(analysis.requires_bake)
        self.assertEqual(analysis.source_nodes.get("pairBlend"), [blend])
        self.assertIn(cube, SmartBake(objects=[cube]).bake().baked)

    def test_an_animated_weight_bakes_over_both_inputs(self):
        """Keyed from the constraint (1) to the keys (0) by frame 10, while the
        cube's own keys run on to 25: after frame 10 the cube follows ITS keys,
        so the bake must reach 25 -- the constraint's range alone stops at 10."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _loc, cube, blend = self._fixture(
            weight_keys=((1, 1.0), (10, 0.0)), own_keys_to=25
        )
        analysis = SmartBake(objects=[cube]).analyze()[cube]
        self.assertEqual(analysis.source_nodes.get("pairBlend"), [blend])
        result = SmartBake(objects=[cube]).bake()
        self.assertIn(cube, result.baked)
        self.assertEqual(result.object_time_ranges[cube], (1, 25))

    def test_an_unbaked_object_never_vanishes_from_both_lists(self):
        """Baked beside another constrained object, the one that needs nothing
        used to be in NEITHER list."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        loc, cube, _blend = self._fixture(weight=0.0, keyed=self.ALL)
        other = cmds.polyCube(name="pb_plain_constrained")[0]
        cmds.pointConstraint(loc, other)
        result = SmartBake(objects=[cube, other]).bake()
        self.assertIn(other, result.baked)
        self.assertIn(cube, result.skipped)
        self.assertEqual(set(result.skip_reasons), set(result.skipped))
        # Skipped, yet never "declined": it had nothing to bake.
        self.assertEqual(result.declined, {})
        for obj in (cube, other):
            self.assertTrue(obj in result.baked or obj in result.skipped, obj)

    def test_a_base_layer_bake_declines_the_blend_and_leaves_its_motion(self):
        """bakeResults on the base layer keys the pairBlend's INPUT-1 curve and
        leaves the blend running: at weight 0.5 the baked values were blended
        with the live constraint a second time (2.0 off), and with
        ``delete_inputs`` the constraint took the blend and every channel
        without an input-1 curve with it (8.0 off). The override layer bakes
        all of it exactly; the base layer declines it, reported, untouched."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        for weight, opts in (
            (0.5, dict(use_override_layer=False)),
            (1.0, dict(use_override_layer=False, delete_inputs=True)),
            (1.0, dict(use_override_layer=False, mute_drivers=True)),
        ):
            cmds.file(new=True, force=True)
            _loc, cube, blend = self._fixture(weight=weight)
            before = []
            for frame in (1, 4, 7, 10):
                cmds.currentTime(frame)
                before.append(cmds.xform(cube, q=True, ws=True, t=True))
            result = SmartBake(objects=[cube], **opts).bake()
            self.assertNotIn(cube, result.baked, opts)
            self.assertIn("pairBlend", result.skip_reasons.get(cube, ""), opts)
            self.assertIn("pairBlend", result.declined.get(cube, ""), opts)
            self.assertFalse(result.deleted, opts)
            self.assertFalse(result.muted_drivers, opts)
            self.assertTrue(cmds.objExists(blend), opts)
            for frame, want in zip((1, 4, 7, 10), before):
                cmds.currentTime(frame)
                got = cmds.xform(cube, q=True, ws=True, t=True)
                for axis in range(3):
                    self.assertAlmostEqual(got[axis], want[axis], places=4)

    def test_classify_driver_reads_the_weight_and_the_modes(self):
        """The one driver taxonomy, asked directly."""
        from mayatk.node_utils.attributes._attributes import Attributes

        _loc, cube, blend = self._fixture()
        node, kind = Attributes.classify_driver(blend)
        self.assertEqual(kind, "constraint")
        self.assertEqual(cmds.nodeType(node), "parentConstraint")
        cmds.setAttr(f"{cube}.blendParent1", 0.0)  # tx its keys, the rest pinned
        self.assertEqual(Attributes.classify_driver(blend), (blend, "pairBlend"))

        cmds.file(new=True, force=True)
        _loc, cube, blend = self._fixture(weight=0.0, keyed=self.ALL)
        node, kind = Attributes.classify_driver(blend)
        self.assertEqual(kind, "keyframe")
        self.assertTrue(node.startswith("pb_keyed_cube_"), node)
        cmds.setAttr(f"{cube}.blendParent1", 0.25)
        self.assertEqual(Attributes.classify_driver(blend), (blend, "pairBlend"))
        # A group pinned to one input by its mode ignores the weight: at a
        # weight of 1 with translateX pinned to the keys, no one input is the
        # node's answer.
        cmds.setAttr(f"{cube}.blendParent1", 1.0)
        self.assertEqual(Attributes.classify_driver(blend)[1], "constraint")
        cmds.setAttr(f"{blend}.translateXMode", 1)
        self.assertEqual(Attributes.classify_driver(blend), (blend, "pairBlend"))


class TestStashRegistryLifetime(unittest.TestCase):
    """Maya deletes a network node whose last input's source is deleted. The stash
    registries -- SmartBake's parked curves, Key Stash's clips -- were message multis ON
    ``data_internal``, so deleting the one registered curve took the carrier and every
    record on it: the shot store, audio maps, bake manifests (backlog 2026-09-15). And not
    only by hand: SmartBake's own ``discard_stash`` did it on a no-op bake. The registries
    now live on their own node, where an orphan delete takes an empty registry that the
    next stash recreates.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        from mayatk.node_utils.data_nodes import DataNodes

        cmds.file(new=True, force=True)
        # Built raw, WITHOUT the keep-alive ``ensure_internal`` now wires: that
        # input alone keeps the carrier alive, and with it these tests passed
        # whether or not the registries had moved off the carrier.
        self.internal = str(
            cmds.createNode("network", name=DataNodes.INTERNAL, skipSelect=True)
        )
        cmds.addAttr(self.internal, longName="probe_record", dataType="string")
        cmds.setAttr(f"{self.internal}.probe_record", "RECORD", type="string")
        self.cube = cmds.polyCube(name="stash_cube")[0]
        for attr in ("tx", "ty"):
            cmds.setKeyframe(self.cube, attribute=attr, time=1, value=0.0)
            cmds.setKeyframe(self.cube, attribute=attr, time=10, value=5.0)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def assert_carrier_intact(self):
        from mayatk.node_utils.data_nodes import DataNodes

        self.assertTrue(cmds.objExists(DataNodes.INTERNAL), "data_internal was deleted")
        self.assertEqual(cmds.getAttr(f"{DataNodes.INTERNAL}.probe_record"), "RECORD")

    def carrier_registrations(self):
        """What registers a parked curve ON the carrier -- the legacy layout.
        Not every input: the carrier may carry a keep-alive of its own."""
        from mayatk.anim_utils.smart_bake.bake_session import (
            _BakeSessionStoreInternal,
        )

        found = []
        for attr in _BakeSessionStoreInternal._REGISTRY_ATTRS:
            if cmds.attributeQuery(attr, node=self.internal, exists=True):
                found += (
                    cmds.listConnections(
                        f"{self.internal}.{attr}", source=True, destination=False
                    )
                    or []
                )
        return found

    @staticmethod
    def delete_stash(ref):
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        node = BakeSessionStore.resolve_ref(ref)
        cmds.lockNode(node, lock=False)
        cmds.delete(node)

    def test_deleting_the_only_smart_bake_stash_keeps_the_carrier(self):
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        record = BakeSessionStore.stash_curve("stash_cube_translateX")
        self.delete_stash(record["stash"])
        self.assert_carrier_intact()

    def test_discarding_the_only_stash_keeps_the_carrier(self):
        """The tool's OWN path: a no-op bake discards its stashes."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        record = BakeSessionStore.stash_curve("stash_cube_translateX")
        BakeSessionStore.discard_stash(record)
        self.assertIsNone(BakeSessionStore.resolve_ref(record["stash"]))
        self.assert_carrier_intact()

    def test_deleting_the_only_key_stash_clip_keeps_the_carrier(self):
        from mayatk.anim_utils.key_stash._key_stash import KeyStash

        record = KeyStash._stash_curve(
            "stash_cube_translateX", [1.0, 10.0], f"{self.cube}.translateX"
        )
        self.delete_stash(record["stash"])
        self.assert_carrier_intact()

    def test_the_registries_never_feed_the_carrier(self):
        from mayatk.anim_utils.key_stash._key_stash import KeyStash
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        BakeSessionStore.stash_curve("stash_cube_translateX")
        KeyStash._stash_curve(
            "stash_cube_translateY", [1.0, 10.0], f"{self.cube}.translateY"
        )
        self.assertEqual(self.carrier_registrations(), [])

    def test_a_registered_stash_is_still_kept_alive(self):
        """What the registry is FOR survives the move: Optimize Scene Size's
        unused-animation-curve sweep leaves a registered curve alone. Unlocked,
        so the registration alone is what keeps it -- the control, an
        unregistered copy, is swept (measured: ``MLdeleteUnused`` is the wrong
        sweep, it leaves every curve alone)."""
        from maya import mel
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        record = BakeSessionStore.stash_curve("stash_cube_translateX")
        stash = BakeSessionStore.resolve_ref(record["stash"])
        cmds.lockNode(stash, lock=False)
        loose = cmds.duplicate("stash_cube_translateY", name="loose_curve")[0]
        mel.eval('source "cleanUpScene.mel"')
        mel.eval('scOpt_performOneCleanup({"animationCurveOption"})')
        self.assertFalse(cmds.objExists(loose), "the control was not swept")
        self.assertTrue(cmds.objExists(stash))

    def test_a_node_already_named_like_the_registry_is_not_mistaken_for_it(self):
        """Another node holding the name makes Maya suffix ours; a name lookup
        would then make a fresh registry on every call."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        squatter = cmds.createNode(
            "transform", name=BakeSessionStore.REGISTRY_NODE, skipSelect=True
        )
        BakeSessionStore.stash_curve("stash_cube_translateX")
        BakeSessionStore.stash_curve("stash_cube_translateY")
        registries = [
            n
            for n in cmds.ls(type="network")
            if cmds.attributeQuery(
                BakeSessionStore.STASH_REGISTRY_ATTR, node=n, exists=True
            )
        ]
        self.assertEqual(len(registries), 1, registries)
        self.assertEqual(
            len(
                cmds.listConnections(
                    f"{registries[0]}.{BakeSessionStore.STASH_REGISTRY_ATTR}",
                    source=True,
                    destination=False,
                )
                or []
            ),
            2,
        )
        self.assertEqual(cmds.nodeType(squatter), "transform")

    def test_a_saved_scene_s_registrations_migrate_off_the_carrier(self):
        """A scene saved before the move carries its stashes on data_internal; the
        first time either tool touches its store they move to the registry node."""
        from mayatk.anim_utils.key_stash._key_stash import KeyStash
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        parked = []
        for attr, curve in (
            (BakeSessionStore.STASH_REGISTRY_ATTR, "stash_cube_translateX"),
            (KeyStash.REGISTRY_ATTR, "stash_cube_translateY"),
        ):
            cmds.addAttr(  # exactly the legacy registry attr
                self.internal,
                longName=attr,
                attributeType="message",
                multi=True,
                indexMatters=False,
            )
            dup = cmds.duplicate(curve, name=f"{curve}__legacyStash")[0]
            cmds.connectAttr(
                f"{dup}.message", f"{self.internal}.{attr}", nextAvailable=True
            )
            cmds.lockNode(dup, lock=True)
            parked.append(dup)
        self.assertEqual(len(self.carrier_registrations()), 2)  # the legacy layout

        BakeSessionStore.load()  # a read path: migrates
        self.assertEqual(self.carrier_registrations(), [])
        for attr in (BakeSessionStore.STASH_REGISTRY_ATTR, KeyStash.REGISTRY_ATTR):
            self.assertFalse(
                cmds.attributeQuery(attr, node=self.internal, exists=True), attr
            )
        for dup in parked:
            self.assertTrue(
                any(
                    attr in dst
                    for dst in cmds.listConnections(
                        f"{dup}.message", source=False, destination=True, plugs=True
                    )
                    or []
                    for attr in (
                        BakeSessionStore.STASH_REGISTRY_ATTR,
                        KeyStash.REGISTRY_ATTR,
                    )
                ),
                dup,
            )
            cmds.lockNode(dup, lock=False)
            cmds.delete(dup)
        self.assert_carrier_intact()


class TestFoldOffsets(MayaTkTestCase):
    """``SmartBake.fold_offsets``: the matrix pass's fold of an offsetParentMatrix,
    for an FBX write that does not bake -- which drops every offset (measured on
    Maya 2025 / FBX 2020.3.6: a static translate-3 offset shipped at world 0, a
    keyed prop under a driven-locator rig 3.3 units off). A node nothing drives
    folds to plain values, no key; a keyed one is re-keyed per frame; a driven
    offset folds over its drivers. The in-memory session hands back every
    matrix, key and offset exactly; a fold that cannot be exact is declined
    with the scene untouched.
    Added: 2026-10-17
    """

    FRAMES = (1, 13, 37, 60, 100)
    CHANNELS = ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz")

    def setUp(self):
        super().setUp()
        cmds.playbackOptions(min=1, max=100, ast=1, aet=100)
        cmds.currentTime(7)

    def _offset(self, node, shear=None):
        """A static non-identity offset: translate (3, 0, 1), rotate Y 30."""
        import math
        import maya.api.OpenMaya as om2

        xform = om2.MTransformationMatrix()
        xform.setTranslation(om2.MVector(3, 0, 1), om2.MSpace.kTransform)
        xform.setRotation(om2.MEulerRotation(0, math.radians(30), 0))
        if shear:
            xform.setShear(list(shear), om2.MSpace.kTransform)
        cmds.setAttr(
            f"{node}.offsetParentMatrix", list(xform.asMatrix()), type="matrix"
        )

    def _keyed(self, name="keyed"):
        cube = cmds.ls(cmds.polyCube(name=name)[0], long=True)[0]
        cmds.setKeyframe(cube, attribute="translateZ", time=1, value=2)
        cmds.setKeyframe(cube, attribute="translateZ", time=37.5, value=4)
        cmds.setKeyframe(cube, attribute="translateZ", time=100, value=6)
        cmds.setKeyframe(cube, attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(cube, attribute="rotateY", time=100, value=90)
        cmds.keyTangent(cube, attribute="rotateY", itt="linear", ott="step")
        return cube

    def _state(self, nodes):
        """Everything the fold may touch, to the bit: offsets and their inputs,
        local matrices, channel values, every key (time, value, tangents), the
        node set, the current frame."""
        state = {
            "nodes": sorted(cmds.ls(long=True)),
            "time": cmds.currentTime(query=True),
        }
        for node in nodes:
            state[f"{node}.opm"] = cmds.getAttr(f"{node}.offsetParentMatrix")
            state[f"{node}.matrix"] = cmds.getAttr(f"{node}.matrix")
            state[f"{node}.inherits"] = cmds.getAttr(f"{node}.inheritsTransform")
            state[f"{node}.opm_in"] = cmds.listConnections(
                f"{node}.offsetParentMatrix", source=True, destination=False, plugs=True
            )
            for channel in self.CHANNELS:
                plug = f"{node}.{channel}"
                state[f"{plug}.value"] = cmds.getAttr(plug)
                state[f"{plug}.lock"] = cmds.getAttr(plug, lock=True)
                state[f"{plug}.keys"] = (
                    cmds.keyframe(plug, query=True, timeChange=True, valueChange=True)
                    or []
                )
                state[f"{plug}.tangents"] = (
                    cmds.keyTangent(
                        plug, query=True, itt=True, ott=True, ia=True, oa=True
                    )
                    or []
                )
        return state

    def test_a_static_offset_folds_to_plain_values_with_no_key(self):
        """A static prop stays static: no curve on any channel, the offset at
        identity, the world unchanged -- and the restore puts the offset back."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.ls(cmds.polyCube(name="static")[0], long=True)[0]
        cmds.xform(cube, translation=(1, 2, 3))
        self._offset(cube)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(list(result.baked), [cube])
        self.assertEqual(result.declined, {})
        self.assertEqual(
            cmds.getAttr(f"{cube}.offsetParentMatrix"), SmartBake.IDENTITY_MATRIX
        )
        for channel in self.CHANNELS:
            self.assertFalse(
                cmds.keyframe(f"{cube}.{channel}", query=True, keyframeCount=True),
                f"{channel} was keyed",
            )
        self.assertMoves(motion, stray=1e-4)

        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_keyed_node_folds_per_frame_and_is_handed_back_exactly(self):
        """Every frame of its keys keyed with the folded local -- and no key
        between them left holding an unfolded value (the 37.5 key) -- then the
        artist's curves back key for key, tangents included."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = self._keyed()
        self._offset(cube)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(list(result.baked), [cube])
        times = cmds.keyframe(f"{cube}.translateZ", query=True, timeChange=True)
        self.assertEqual(times, [float(f) for f in range(1, 101)])
        self.assertMoves(motion, stray=1e-4)

        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_channel_keyed_once_takes_the_fold_on_its_curve(self):
        """One key is a curve all the same: plain values set under it lasted
        only to the next evaluation, so the node shipped unfolded (declined
        as missing its world). Its curve takes the folded value instead, one
        key, and the restore hands the artist's key back.
        Added: 2026-10-19
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = cmds.ls(cmds.polyCube(name="keyed_once")[0], long=True)[0]
        cmds.setKeyframe(cube, attribute="translateZ", time=1, value=2)
        self._offset(cube)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(result.declined, {})
        self.assertEqual(list(result.baked), [cube])
        self.assertEqual(
            cmds.getAttr(f"{cube}.offsetParentMatrix"), SmartBake.IDENTITY_MATRIX
        )
        self.assertMoves(motion, stray=1e-4)

        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_driven_offset_folds_over_its_drivers_and_is_reconnected(self):
        """A matrix drive -- what the bake's own matrix pass covers -- folds
        over its driver's keys, and the restore reconnects it."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        driver = cmds.spaceLocator(name="driver")[0]
        cmds.setKeyframe(driver, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(driver, attribute="translateX", time=100, value=10)
        cube = cmds.ls(cmds.polyCube(name="driven")[0], long=True)[0]
        cmds.connectAttr(f"{driver}.worldMatrix[0]", f"{cube}.offsetParentMatrix")
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(list(result.baked), [cube])
        self.assertFalse(
            cmds.listConnections(f"{cube}.offsetParentMatrix", source=True)
        )
        self.assertMoves(motion, stray=1e-4)

        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_fold_that_cannot_be_exact_is_declined_and_untouched(self):
        """A locked channel cannot take the fold and a sheared local has no
        t/r/s form: each is declined, by reason, and nothing about it moves."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        locked = cmds.ls(cmds.polyCube(name="locked")[0], long=True)[0]
        self._offset(locked)
        cmds.setAttr(f"{locked}.rotateX", lock=True)
        sheared = cmds.ls(cmds.polyCube(name="sheared")[0], long=True)[0]
        self._offset(sheared, shear=(0.3, 0, 0))
        state = self._state([locked, sheared])

        result, restore = SmartBake.fold_offsets([locked, sheared])

        self.assertEqual(sorted(result.declined), sorted([locked, sheared]))
        self.assertIn("locked", result.declined[locked])
        self.assertIn("shears", result.declined[sheared])
        self.assertEqual(self._state([locked, sheared]), state)
        restore()
        self.assertEqual(self._state([locked, sheared]), state)

    def test_an_identity_offset_is_left_alone(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = self._keyed()
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(result.baked, {})
        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_fold_that_raises_hands_the_scene_back(self):
        """Mid-fold -- offsets neutralized, curves stashed -- a raise is
        reversed before it propagates."""
        from unittest.mock import patch

        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cube = self._keyed()
        self._offset(cube)
        state = self._state([cube])

        with patch.object(
            SmartBake, "_write_matrix_keys", side_effect=RuntimeError("mid-fold")
        ):
            with self.assertRaises(RuntimeError):
                SmartBake.fold_offsets([cube])

        self.assertEqual(self._state([cube]), state)

    # -- a node that ignores its parent (inheritsTransform off) ---------------
    # FBX has no "do not inherit": the writer ships such a node as though it
    # inherited -- a baking write keys its WORLD as its local, a plain one its
    # TRS alone -- so it lands its parent's world away (measured 2026-10-17: a
    # pinned cube under a keyed module 121.6 cm off baked, 98.7 plain). Folding
    # TRS x OPM leaves it shipping its world as a local, and a pinned rig mesh
    # locks every channel, which the offset fold declines.

    def _pinned_under(self, keyed=True, locked=True, scale=None):
        """A cube pinned (``Matrices.pin_world_matrix``) under a group that
        moves AFTER the pin -- keyed over 1-100, or set once; *locked* locks
        every t/r/s (the tube rig's idiom). Returns ``(group, cube)``."""
        from mayatk.xform_utils.matrices import Matrices

        group = cmds.group(empty=True, name="module")
        cmds.xform(group, translation=(20, 4, 0), rotation=(0, 10, 0))
        cube = cmds.polyCube(name="pinned")[0]
        cube = cmds.ls(cmds.parent(cube, group)[0], long=True)[0]
        cmds.xform(cube, translation=(3, 2, 1), rotation=(0, 20, 0))
        self.assertTrue(Matrices.pin_world_matrix(cube))
        if keyed:
            for attr, (first, last) in (
                ("translateX", (50, 150)),
                ("rotateY", (30, 75)),
            ):
                cmds.setKeyframe(group, attribute=attr, time=1, value=first)
                cmds.setKeyframe(group, attribute=attr, time=100, value=last)
        else:
            cmds.xform(group, translation=(50, 10, 0), rotation=(0, 30, 0))
        if scale:
            cmds.xform(group, scale=scale)
        if locked:
            for channel in self.CHANNELS:
                cmds.setAttr(f"{cube}.{channel}", lock=True)
        return cmds.ls(group, long=True)[0], cube

    def _assert_anchored(self, group, cube, frames=None):
        """It inherits, its offset is identity, and its local is its world
        under *group* -- what an FBX write ships is where Maya draws it."""
        import maya.api.OpenMaya as om2

        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        self.assertTrue(cmds.getAttr(f"{cube}.inheritsTransform"))
        self.assertEqual(
            cmds.getAttr(f"{cube}.offsetParentMatrix"), SmartBake.IDENTITY_MATRIX
        )
        for frame in frames or self.FRAMES:
            cmds.currentTime(frame)
            local = om2.MMatrix(cmds.getAttr(f"{cube}.matrix"))
            expected = om2.MMatrix(
                cmds.getAttr(f"{cube}.worldMatrix[0]")
            ) * om2.MMatrix(cmds.getAttr(f"{group}.worldInverseMatrix[0]"))
            self.assertTrue(local.isEquivalent(expected, 1e-4), f"frame {frame}")
        cmds.currentTime(7)

    def test_a_pinned_node_is_re_anchored_under_its_moving_parent(self):
        """Locked or not: keyed relative to its parent, inheriting, on every
        frame of its parent's keys -- then the pin, the locks and the curves
        come back to the bit."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        for locked in (True, False):
            with self.subTest(locked=locked):
                self.setUp()
                group, cube = self._pinned_under(locked=locked)
                motion = AnimUtils.get_motion_check(cube, self.FRAMES)
                state = self._state([cube])

                result, restore = SmartBake.fold_offsets([cube])

                self.assertEqual(list(result.baked), [cube])
                self.assertEqual(result.declined, {})
                self._assert_anchored(group, cube)
                times = cmds.keyframe(f"{cube}.translateX", query=True, timeChange=True)
                self.assertEqual(times, [float(f) for f in range(1, 101)])
                self.assertMoves(motion, stray=1e-4)

                self.assertEqual(restore(), [])
                self.assertEqual(self._state([cube]), state)

    def test_a_pivoted_pinned_node_is_re_anchored_exactly(self):
        """Its pivots stay as authored and the keyed translate makes up for
        them. Production (2026-10-17): four wire looms carry a rotate/scale
        pivot and a rotatePivotTranslate; keyed as a pivot-free TRS they
        missed their worlds by 12-21 cm and the fold declined them."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.xform_utils.matrices import Matrices

        group = cmds.group(empty=True, name="module")
        cmds.xform(group, translation=(20, 4, 0), rotation=(0, 10, 0))
        cube = cmds.polyCube(name="pivoted")[0]
        cube = cmds.ls(cmds.parent(cube, group)[0], long=True)[0]
        for attr, value in (
            ("rotatePivot", (5.3, -2.9, 14.5)),
            ("scalePivot", (5.3, -2.9, 14.5)),
            ("rotatePivotTranslate", (-19.8, 0.0, -9.1)),
            ("scalePivotTranslate", (0.5, 0.0, 0.25)),
        ):
            cmds.setAttr(f"{cube}.{attr}", *value)
        cmds.xform(cube, translation=(3, 2, 1), rotation=(0, -90, 0), scale=(1, 2, 1))
        self.assertTrue(Matrices.pin_world_matrix(cube))
        for attr, (first, last) in (("translateX", (50, 150)), ("rotateY", (30, 75))):
            cmds.setKeyframe(group, attribute=attr, time=1, value=first)
            cmds.setKeyframe(group, attribute=attr, time=100, value=last)
        for channel in self.CHANNELS:
            cmds.setAttr(f"{cube}.{channel}", lock=True)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(result.declined, {})
        self.assertEqual(
            cmds.getAttr(f"{cube}.rotatePivotTranslate"), [(-19.8, 0.0, -9.1)]
        )
        self.assertMoves(motion, stray=1e-4)
        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_pinned_node_with_a_rotate_axis_is_re_anchored_exactly(self):
        """A transform's rotateAxis turns its rotate, so the keyed rotate is
        only its local rotation with the axis at zero -- the joint rule
        (``WorldFitBake.bake_node``), recorded and put back."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        group, cube = self._pinned_under()
        cmds.setAttr(f"{cube}.rotateAxis", 0, 30, 15)
        cmds.setAttr(f"{cube}.rotateAxis", lock=True)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(result.declined, {})
        self.assertMoves(motion, stray=1e-4)
        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)
        self.assertEqual(
            [round(v, 6) for v in cmds.getAttr(f"{cube}.rotateAxis")[0]], [0, 30, 15]
        )
        self.assertTrue(cmds.getAttr(f"{cube}.rotateAxis", lock=True))

    def test_a_static_pinned_node_takes_plain_values(self):
        """Nothing moves: re-anchored as plain values, no key."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        group, cube = self._pinned_under(keyed=False)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(list(result.baked), [cube])
        self._assert_anchored(group, cube)
        for channel in self.CHANNELS:
            self.assertFalse(
                cmds.keyframe(f"{cube}.{channel}", query=True, keyframeCount=True),
                f"{channel} was keyed",
            )
        self.assertMoves(motion, stray=1e-4)
        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)

    def test_a_baking_write_re_anchors_only_what_ignores_its_parent(self):
        """A write that bakes folds every offset itself: only the pinned node
        is the fold's, keyed over the write's range rather than its keys'."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        group, cube = self._pinned_under()
        other = cmds.ls(cmds.polyCube(name="offset")[0], long=True)[0]
        self._offset(other)
        state = self._state([cube, other])

        result, restore = SmartBake.fold_offsets([cube, other], bake_range=(1, 40))

        self.assertEqual(list(result.baked), [cube])
        self.assertEqual(
            cmds.getAttr(f"{other}.offsetParentMatrix"),
            state[f"{other}.opm"],
        )
        times = cmds.keyframe(f"{cube}.translateX", query=True, timeChange=True)
        self.assertEqual(times, [float(f) for f in range(1, 41)])
        self._assert_anchored(group, cube, frames=(1, 13, 37))
        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube, other]), state)

    def test_a_re_anchor_that_would_shear_is_declined_and_untouched(self):
        """Under a stretched, turning parent the local shears: no t/r/s holds
        it, so it is declined, by reason, and nothing about it moves."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        _, cube = self._pinned_under(scale=(2.5, 1, 1))
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(list(result.declined), [cube])
        self.assertIn("shears", result.declined[cube])
        self.assertEqual(self._state([cube]), state)
        restore()
        self.assertEqual(self._state([cube]), state)

    def test_under_a_parent_at_the_origin_the_offset_folds_in_place(self):
        """World and local agree under a parent at the origin: the offset
        folds as for any node, and inheritance stays as authored."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        group = cmds.group(empty=True, name="still")
        cube = cmds.polyCube(name="loose")[0]
        cube = cmds.ls(cmds.parent(cube, group)[0], long=True)[0]
        self._offset(cube)
        cmds.setAttr(f"{cube}.inheritsTransform", False)
        motion = AnimUtils.get_motion_check(cube, self.FRAMES)
        state = self._state([cube])

        result, restore = SmartBake.fold_offsets([cube])

        self.assertEqual(list(result.baked), [cube])
        self.assertFalse(cmds.getAttr(f"{cube}.inheritsTransform"))
        self.assertMoves(motion, stray=1e-4)
        self.assertEqual(restore(), [])
        self.assertEqual(self._state([cube]), state)


class TestBakeReport(unittest.TestCase):
    """``BakeResult.describe`` and ``restorable``: what the Smart Bake panel
    reports of a bake (the panel: tentacle's ``tests/test_smart_bake_panel.py``)."""

    @classmethod
    def setUpClass(cls):
        try:
            from maya import standalone

            try:
                standalone.initialize(name="python")
            except (RuntimeError, TypeError):
                pass
            cls.maya_available = True
        except ImportError:
            cls.maya_available = False

    def setUp(self):
        if not self.maya_available:
            self.skipTest("Maya not available")
        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=10)

    def tearDown(self):
        if self.maya_available:
            cmds.file(new=True, force=True)

    @staticmethod
    def _constrained_cube(prefix):
        cube = cmds.polyCube(name=f"{prefix}_cube")[0]
        loc = cmds.spaceLocator(name=f"{prefix}_loc")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        return cube, cmds.parentConstraint(loc, cube)[0]

    def test_describe_names_only_what_was_declined(self):
        """Every already-keyed object is "skipped", so "Skipped N object(s)"
        counted the scene and buried the refusals. The report names the
        objects SmartBake declined, each with its reason, and nothing else.
        Added: 2026-09-18 (as the panel's report; the report is the result's now)
        """
        from mayatk.anim_utils.smart_bake._smart_bake import BakeResult

        result = BakeResult(baked={"|baked": ["tx"]}, time_range=(1, 10))
        result.skip("|keyed", "nothing to bake: its channels are keyed", declined=False)
        result.skip("|blend", "keyed AND constrained (a pairBlend)")
        text = "\n".join(result.describe())
        self.assertIn("|baked: tx", text)
        self.assertNotIn("Skipped", text)
        self.assertNotIn("|keyed", text)
        self.assertIn("Declined |blend: keyed AND constrained (a pairBlend)", text)

    def test_describe_names_the_layer_the_drivers_and_the_backup(self):
        from mayatk.anim_utils.smart_bake._smart_bake import BakeResult

        lines = BakeResult(
            baked={"|a": ["tx"]},
            flattened={"|grp|a": "|a"},
            override_layer="SmartBake_override",
            muted_drivers=["pc1", "pc2"],
            deleted=["expression1"],
            backup_path="C:/scenes/shot_prebake.ma",
        ).describe()
        self.assertTrue(lines[1].startswith("Flattened 1 sheared chain node(s)"), lines)
        for line in (
            "Override layer: SmartBake_override",
            "Muted 2 driver(s).",
            "Deleted 1 driver node(s).",
            "Backup saved: C:/scenes/shot_prebake.ma",
        ):
            self.assertIn(line, lines)
        # The session is the caller's to word (it names Unbake).
        self.assertFalse(any("session" in line.lower() for line in lines), lines)
        self.assertEqual(BakeResult().describe(), [])

    def test_restorable_tells_a_reversible_session_from_a_destructive_one(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        self._constrained_cube("kept")
        result = SmartBake().execute()
        self.assertTrue(result.session_id)
        self.assertTrue(result.restorable)
        SmartBake.restore(result.session_id)

        cmds.file(new=True, force=True)
        cmds.playbackOptions(minTime=1, maxTime=10)
        _, constraint = self._constrained_cube("gone")
        result = SmartBake(
            use_override_layer=False, delete_inputs=True, backup_file=False
        ).execute()
        self.assertFalse(cmds.objExists(constraint))
        self.assertTrue(result.session_id, "recorded, for Unbake to report on")
        self.assertFalse(result.restorable)


class TestNearestEulerThroughGimbal(unittest.TestCase):
    """The layer bake's Euler filter keys a turn swept through gimbal lock on
    the axis it rides. At the lock only the inner and outer angles' sum or
    difference is fixed, and ``MEulerRotation`` puts the whole turn on the
    inner one: a sweep carrying it on the outer one baked (0,87,30)
    (-30,90,0) (0,93,30) in xyz, both curves spiking 30 degrees for one frame
    (BACKLOG 2026-11-01, fresh-mayapy repro). The rule is
    ``ptk.Quaternion.euler_near``, pythontk's glTF reader's too."""

    ORDERS = ("xyz", "yzx", "zxy", "xzy", "yxz", "zyx")

    def test_a_sweep_through_the_lock_stays_on_its_axis_in_every_order(self):
        import math

        import maya.api.OpenMaya as om2

        from mayatk.anim_utils.smart_bake._smart_bake import _SmartBakeInternal

        axes = {"x": 0, "y": 1, "z": 2}
        for index, order in enumerate(self.ORDERS):
            inner, middle, outer = (axes[c] for c in order)
            for lock in (90.0, -90.0):
                for carried in (inner, outer):
                    with self.subTest(order=order, lock=lock, carried="xyz"[carried]):
                        previous, baked, authored = None, [], []
                        # From inside the middle's range: a first key is
                        # taken as read.
                        for step in (-6.0, -3.0, 0.0, 3.0, 6.0)[
                            :: 1 if lock > 0 else -1
                        ]:
                            want = [0.0, 0.0, 0.0]
                            want[middle], want[carried] = lock + step, 30.0
                            authored.append(want)
                            q = om2.MEulerRotation(
                                [math.radians(v) for v in want], index
                            ).asQuaternion()
                            euler = _SmartBakeInternal._nearest_euler(
                                q.asEulerRotation().reorder(index), previous
                            )
                            previous = euler
                            baked.append(
                                [math.degrees(v) for v in (euler.x, euler.y, euler.z)]
                            )
                        for got, want in zip(baked, authored):
                            for g, w in zip(got, want):
                                self.assertAlmostEqual(g, w, delta=1e-6, msg=baked)


class TestWiresOfAWholeCompound(MayaTkTestCase):
    """A translate, rotate or scale wired as a whole, on the way to what is baked or into it.

    Bugs: a control's ``translate`` read whole was taken for a still one, so what it drives was
    baked over one frame; and a channel wired whole was not keyed at all, since Maya keys no
    number of such a plug. Both shipped still, and an export said nothing. Fixed: 2026-12-26
    """

    FRAMES = range(1, 11)

    def setUp(self):
        super().setUp()
        cmds.playbackOptions(minTime=1, maxTime=10, animationStartTime=1, animationEndTime=10)
        self.lead = cmds.spaceLocator(name="lead")[0]
        for attr, last in (("tx", 9), ("ty", -4), ("rz", 80), ("sx", 2)):
            for frame, value in ((1, 1), (10, last)):
                cmds.setKeyframe(self.lead, attribute=attr, time=frame, value=value)

    @staticmethod
    def _node(kind, **wires):
        node = cmds.createNode(kind)
        for attr, source in wires.items():
            cmds.connectAttr(source, f"{node}.{attr.replace('__', '.')}")
        return node

    def _driven(self, name, **wires):
        obj = cmds.spaceLocator(name=name)[0]
        cmds.setAttr(f"{obj}.translate", 1, 2, 3)
        for attr, source in wires.items():
            cmds.connectAttr(source, f"{obj}.{attr}")
        return obj

    def _read_whole(self):
        """What a control's whole translate reaches through a node or another object."""
        lead = self.lead
        distance = self._node("distanceBetween", point1=f"{lead}.translate")
        composed = self._node("composeMatrix", inputTranslate=f"{lead}.translate")
        hub = self._driven("hub", translate=f"{lead}.translate")
        added = self._node("addDoubleLinear", input1=f"{hub}.translateX")
        return [
            self._driven("far", translateY=f"{distance}.distance"),
            self._driven("offset", offsetParentMatrix=f"{composed}.outputMatrix"),
            self._driven("beyond", translateY=f"{added}.output"),
        ]

    def _wired_whole(self):
        """Channels wired as a whole: from an object, a node, through a unit conversion."""
        lead = self.lead
        parts = self._node("decomposeMatrix", inputMatrix=f"{lead}.worldMatrix[0]")
        total = cmds.createNode("plusMinusAverage")
        cmds.connectAttr(f"{lead}.translate", f"{total}.input3D[0]")
        return [
            self._driven("copied", translate=f"{lead}.translate", rotate=f"{lead}.rotate", scale=f"{lead}.scale"),
            self._driven("taken", translate=f"{parts}.outputTranslate", rotate=f"{parts}.outputRotate"),
            self._driven("turned", rotate=f"{total}.output3D"),
        ]

    def _played_apart(self):
        """Channels wired as a whole, one number of each playing its own: a key, a driven key, a layer's."""
        objects = [self._driven(name, translate=f"{self.lead}.translate") for name in ("keyed", "driven", "nudged")]
        for obj, kind, over in (("keyed", "animCurveTL", "time"), ("driven", "animCurveUL", "float")):
            curve = cmds.createNode(kind, name=f"{obj}_own")
            for at, value in ((1, 20), (10, 30)):
                cmds.setKeyframe(curve, value=value, **{over: at})
            if over == "float":
                cmds.connectAttr(f"{self.lead}.translateX", f"{curve}.input")
            cmds.connectAttr(f"{curve}.output", f"{obj}.translateX", force=True)
        self._nudge("nudged")
        return objects

    def _nudge(self, obj):
        """A layer of the person's, keyed on one number of *obj*."""
        layer = cmds.animLayer(f"{obj}_layer")
        cmds.animLayer(layer, edit=True, attribute=f"{obj}.translateX")
        for frame, value in ((1, 40), (10, 60)):
            cmds.setKeyframe(obj, attribute="translateX", time=frame, value=value, animLayer=layer)

    def _stands(self, objects):
        places = {}
        for frame in self.FRAMES:
            cmds.currentTime(frame)
            places.update({(o, frame): cmds.xform(o, query=True, worldSpace=True, matrix=True) for o in objects})
        cmds.currentTime(1)
        return places

    def assertStand(self, places, wanted):
        for key, matrix in wanted.items():
            for got, want in zip(places[key], matrix):
                self.assertAlmostEqual(got, want, places=3, msg=key)

    @staticmethod
    def _wires(objects):
        """Every wire into the channels of *objects*, a unit conversion by its factor."""
        wires = set()
        for obj in objects:
            pairs = cmds.listConnections(obj, source=True, destination=False, plugs=True, connections=True) or []
            for into, source in zip(pairs[::2], pairs[1::2]):
                node = source.partition(".")[0]
                factor = None
                if cmds.nodeType(node) == "unitConversion":
                    factor = round(cmds.getAttr(f"{node}.conversionFactor"), 6)
                    source = cmds.listConnections(f"{node}.input", plugs=True)[0]
                wires.add((into, source, factor))
        return wires

    def test_what_reads_a_whole_channel_is_baked_over_its_frames(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        objects = self._read_whole()
        wanted = self._stands(objects)
        for layered in (True, False):
            with self.subTest(override_layer=layered):
                result = SmartBake(objects=objects, use_override_layer=layered).execute()
                self.assertEqual({o: tuple(result.object_time_ranges[o]) for o in objects}, dict.fromkeys(objects, (1, 10)))
                self.assertStand(self._stands(objects), wanted)
                SmartBake.restore(result.session_id)
                self.assertStand(self._stands(objects), wanted)

    def test_what_reads_one_number_of_a_list_is_baked_over_its_frames(self):
        """Bug: an attribute that is a list of compounds stopped the bake, and an
        FBX write's look for deformed meshes with it: its numbers were asked
        with no index, a name Maya does not have. Added: 2026-12-28"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        rig = cmds.group(empty=True, name="rig")
        cmds.addAttr(rig, longName="slots", attributeType="compound", numberOfChildren=2, multi=True)
        for name in ("low", "high"):
            cmds.addAttr(rig, longName=name, attributeType="double", parent="slots")
        mover = cmds.group(empty=True, name="mover")
        for time, value in ((4, 0), (17, 5)):
            cmds.setKeyframe(mover, attribute="translateX", time=time, value=value)
        cmds.connectAttr(f"{mover}.translateX", f"{rig}.slots[3].high")
        distance = self._node("distanceBetween", point1X=f"{rig}.slots[3].high")
        cube = cmds.polyCube(name="follower")[0]
        cmds.connectAttr(f"{distance}.distance", f"{cube}.translateY")
        result = SmartBake(objects=[cube]).execute()
        self.assertEqual(tuple(result.object_time_ranges[cube]), (4, 17))
        self.assertAlmostEqual(cmds.getAttr(f"{cube}.translateY", time=17), 5)

    def test_a_channel_wired_whole_is_baked_and_joined_again(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        objects = self._wired_whole()
        wanted, wires = self._stands(objects), self._wires(objects)
        conversions = len(cmds.ls(type="unitConversion"))
        for layered in (True, False, True):
            with self.subTest(override_layer=layered):
                result = SmartBake(objects=objects, use_override_layer=layered).execute()
                self.assertEqual(result.declined, {})
                self.assertEqual(set(result.baked), set(objects))
                self.assertStand(self._stands(objects), wanted)
                cmds.mute(self.lead)  # what is baked no longer follows it
                self.assertStand(self._stands(objects), wanted)
                cmds.mute(self.lead, disable=True, force=True)
                back = SmartBake.restore(result.session_id)
                self.assertEqual((back.success, back.warnings), (True, []))
                self.assertEqual(self._wires(objects), wires)
                self.assertEqual(len(cmds.ls(type="unitConversion")), conversions)
                self.assertStand(self._stands(objects), wanted)

    def test_a_number_that_plays_its_own_keeps_it(self):
        """Bug: the split wired every number to the whole's source, over a layer, a key or a driven
        key one of them had: the bake shipped without it and Restore did not bring it back.
        Fixed: 2026-12-27"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        objects = self._played_apart()
        wanted, wires = self._stands(objects), self._wires(objects)
        for layered in (True, False):
            # a layer of the person's under a bake of the base layer reads otherwise, whole or not
            baked = objects if layered else objects[:2]
            with self.subTest(override_layer=layered):
                result = SmartBake(objects=baked, use_override_layer=layered).execute()
                self.assertEqual((set(result.baked), result.declined), (set(baked), {}))
                self.assertStand(self._stands(objects), wanted)
                back = SmartBake.restore(result.session_id)
                self.assertEqual((back.success, back.warnings), (True, []))
                self.assertEqual(self._wires(objects), wires)
                self.assertStand(self._stands(objects), wanted)

    def test_what_a_person_adds_after_the_bake_outlives_the_restore(self):
        """Bug: the join cut every wire of the numbers, a layer or keys put on since among them.
        Fixed: 2026-12-27"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        objects = self._wired_whole()[:2]
        result = SmartBake(objects=objects, use_override_layer=True).execute()
        self._nudge("copied")
        cmds.delete(result.override_layer)
        cmds.disconnectAttr(cmds.listConnections("taken.rotateY", plugs=True)[0], "taken.rotateY")
        cmds.setKeyframe("taken", attribute="rotateY", time=1, value=33)
        wanted, wires = self._stands(objects), self._wires(objects)
        back = SmartBake.restore(result.session_id)
        self.assertStand(self._stands(objects), wanted)
        kept = {w for w in wires if w[0].startswith(("copied.translate", "taken.rotate"))}
        self.assertEqual(kept - self._wires(objects), set())
        told = " ".join(back.warnings)
        self.assertIn("'copied.t.translateX' is driven otherwise since the bake", told)
        self.assertIn("'taken.r.rotateY' is driven otherwise since the bake", told)
        whole = {w[0] for w in self._wires(objects)}
        self.assertLessEqual({"copied.rotate", "copied.scale", "taken.translate"}, whole)

    def test_a_restore_can_be_undone_and_redone(self):
        """Bug: the whole was wired while its numbers were: Maya could not undo that, stopped
        midway and crashed later. Fixed: 2026-12-27"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        objects = self._wired_whole() + self._played_apart()
        wires = self._wires(objects)
        undo = cmds.undoInfo(query=True, state=True)
        cmds.undoInfo(state=True, infinity=True)
        try:
            for layered in (True, False):
                with self.subTest(override_layer=layered):
                    result = SmartBake(objects=objects, use_override_layer=layered).execute()
                    baked = self._wires(objects)
                    SmartBake.restore(result.session_id)
                    self.assertEqual(self._wires(objects), wires)
                    cmds.undo()
                    self.assertEqual(self._wires(objects), baked)
                    self.assertEqual(len(BakeSessionStore.load()), 1)
                    cmds.redo()
                    self.assertEqual(self._wires(objects), wires)
                    cmds.undo()
                    cmds.undo()  # the bake
                    self.assertEqual(self._wires(objects), wires)
                    self.assertEqual(BakeSessionStore.load(), [])
        finally:
            cmds.undoInfo(state=undo)

    def test_a_driven_offset_beside_driven_channels_comes_back_unkeyed(self):
        """Bug: on the base layer the fold of the offset keyed the channels and the standard pass
        keyed them over: Restore left the first keys on the object. Fixed: 2026-12-27"""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        composed = self._node("composeMatrix", inputRotate=f"{self.lead}.rotate")
        objects = [
            self._driven("both", translate=f"{self.lead}.translate", offsetParentMatrix=f"{composed}.outputMatrix"),
            self._driven("numbers", offsetParentMatrix=f"{composed}.outputMatrix"),
        ]
        for axis in "XYZ":
            cmds.connectAttr(f"{self.lead}.translate{axis}", f"numbers.translate{axis}")
        wanted, wires = self._stands(objects), self._wires(objects)
        for layered in (False, True):
            with self.subTest(override_layer=layered):
                result = SmartBake(objects=objects, use_override_layer=layered).execute()
                self.assertEqual(set(result.baked), set(objects))
                self.assertStand(self._stands(objects), wanted)
                back = SmartBake.restore(result.session_id)
                self.assertEqual((back.success, back.warnings), (True, []))
                self.assertEqual(self._wires(objects), wires)
                self.assertStand(self._stands(objects), wanted)

    def test_a_referenced_rig_wired_whole_is_declined(self):
        """A bake of its numbers writes values into the reference's edits, on what the rig holds
        still: a later pose of the rig's own would not show. Declined by name, as it was."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        self._wired_whole()
        with ptk.TempArtifacts("whole_wires_ref", policy="scoped") as store:
            path = os.path.join(store.dir_path(), "rig.ma")
            cmds.file(rename=path)
            cmds.file(save=True, type="mayaAscii")
            cmds.file(new=True, force=True)
            cmds.file(path, reference=True, namespace="rig")
            objects = ["rig:copied", "rig:taken", "rig:turned"]
            node = cmds.referenceQuery(path, referenceNode=True)
            wires = self._wires(objects)
            for layered in (True, False):
                with self.subTest(override_layer=layered):
                    result = SmartBake(objects=objects, use_override_layer=layered).execute()
                    self.assertEqual((result.baked, set(result.declined)), ({}, set(objects)))
                    self.assertIn("r, s, t wired as a whole", result.declined["rig:copied"])
                    self.assertEqual(self._wires(objects), wires)
                    self.assertEqual(cmds.referenceQuery(node, editStrings=True) or [], [])
            cmds.file(new=True, force=True)

    def test_the_export_ships_the_motion_of_both(self):
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        objects = self._read_whole() + self._wired_whole() + self._played_apart()
        wanted, wires = self._stands(objects), self._wires(objects)
        with ptk.TempArtifacts("whole_wires", policy="scoped") as store:
            folder = store.dir_path()
            done = SceneExporter(log_level="ERROR").perform_export(
                export_dir=folder, objects=objects, output_name="whole", tasks={"smart_bake": True}
            )
            self.assertTrue(done)
            self.assertEqual(self._wires(objects), wires)
            cmds.file(new=True, force=True)
            cmds.file(os.path.join(folder, "whole.fbx"), i=True, type="FBX", options="v=0;")
        self.assertStand(self._stands(objects), wanted)

    def test_the_export_says_what_the_bake_declined(self):
        from unittest import mock

        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        exporter = SceneExporter(log_level="ERROR")
        manager = exporter.task_manager
        manager.objects = objects = self._wired_whole()[:1]
        wires = self._wires(objects)
        with mock.patch.object(manager.logger, "warning") as said, mock.patch(
            "mayatk.anim_utils.smart_bake._smart_bake.SmartBake.SAMPLE_LAYER_BAKE", False
        ), mock.patch.object(AnimUtils, "bake", return_value=[]):
            manager.smart_bake()
        self.assertEqual(self._wires(objects), wires)  # nothing was baked: nothing is cut
        manager.run_deferred_restores()
        told = " ".join(str(call.args[0]) for call in said.call_args_list)
        self.assertIn("copied (bakeResults keyed nothing)", told)

    def test_a_locked_channel_wired_whole_is_declined(self):
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        objects = self._wired_whole()[:1]
        cmds.setAttr("copied.translateY", lock=True)
        wanted, wires = self._stands(objects), self._wires(objects)
        for layered in (True, False):
            with self.subTest(override_layer=layered):
                result = SmartBake(objects=objects, use_override_layer=layered).execute()
                self.assertEqual(list(result.declined), ["copied"])
                self.assertIn("t wired as a whole", result.declined["copied"])
                self.assertEqual(result.baked, {"copied": ["rx", "ry", "rz", "sx", "sy", "sz"]})
                self.assertStand(self._stands(objects), wanted)
                SmartBake.restore(result.session_id)
                self.assertEqual(self._wires(objects), wires)


if __name__ == "__main__":
    unittest.main()
