# !/usr/bin/python
# coding=utf-8
import unittest
from base_test import MayaTkTestCase
from mayatk.rig_utils.wheel_rig import WheelRig
import maya.cmds as cmds


class TestWheelRig(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self.control = cmds.polyCube(n="Control")[0]
        self.wheel1 = cmds.polyCylinder(n="Wheel1")[0]
        self.wheel2 = cmds.polyCylinder(n="Wheel2")[0]

        # Move wheel2 to mirror side to test auto-flip
        cmds.xform(self.wheel2, translation=[-5, 0, 0], worldSpace=True)
        # Rotate wheel2 180 degrees to simulate mirrored joint/transform
        cmds.xform(self.wheel2, rotation=[0, 180, 0], worldSpace=True)

        self.wheels = [self.wheel1, self.wheel2]

    # ------------------------------------------------------------------
    # Basic creation & attributes
    # ------------------------------------------------------------------

    def test_rig_creation_defaults(self):
        """Test basic setup: Move Z -> Rotate X"""
        rig = WheelRig(self.control, self.wheels, rig_name="test_rig")
        rig.rig_rotation(
            movement_axis="translateZ", wheel_height=2.0, wheels=self.wheels
        )

        # Check Attributes
        self.assertTrue(
            cmds.attributeQuery("wheelHeight", node=str(self.control), exists=True)
        )
        self.assertTrue(
            cmds.attributeQuery("enableRotation", node=str(self.control), exists=True)
        )
        self.assertTrue(
            cmds.attributeQuery("wheelRigId", node=str(self.control), exists=True)
        )
        self.assertTrue(
            cmds.attributeQuery("spinDirection", node=str(self.control), exists=True)
        )

        self.assertAlmostEqual(cmds.getAttr(f"{self.control}.wheelHeight"), 2.0)

        # Check Expressions created
        expr_name = f"test_rig_{self.wheel1}_expr"
        self.assertTrue(
            cmds.objExists(expr_name), f"Expression {expr_name} should exist"
        )

        # Verify Expression Content
        expr = expr_name
        code = cmds.getAttr(f"{expr}.expression")
        self.assertIn(f"{self.control}.translateZ", code)
        self.assertIn("wheelHeight", code)

    def test_rig_name_persistence(self):
        """wheelRigId is stamped on the control and survives re-instantiation.

        Bug: Previously re-creating a WheelRig on a control that already had
        a wheelRigId would generate a new name, orphaning old expressions.
        Fixed: 2025-02-23
        """
        WheelRig(self.control, self.wheels, rig_name="persist_rig")
        self.assertEqual(cmds.getAttr(f"{self.control}.wheelRigId"), "persist_rig")

        # Re-instantiate WITHOUT passing rig_name — should recover from attr
        rig2 = WheelRig(self.control, self.wheels)
        self.assertEqual(rig2.rig_name, "persist_rig")
        self.assertEqual(cmds.getAttr(f"{self.control}.wheelRigId"), "persist_rig")

    def test_freeze_transforms_default(self):
        """freeze_transforms=True (default) should zero out non-zero transforms."""
        cmds.xform(self.control, translation=[1, 2, 3], worldSpace=True)
        WheelRig(self.control, self.wheels, rig_name="freeze_rig")

        # After construction with default freeze_transforms=True the
        # translate values should be frozen (zeroed).
        t = cmds.xform(self.control, query=True, objectSpace=True, translation=True)
        self.assertAlmostEqual(t[0], 0, places=4)
        self.assertAlmostEqual(t[1], 0, places=4)
        self.assertAlmostEqual(t[2], 0, places=4)

    def test_freeze_transforms_false(self):
        """freeze_transforms=False should preserve existing transforms."""
        cmds.xform(self.control, translation=[1, 2, 3], worldSpace=True)
        WheelRig(
            self.control,
            self.wheels,
            rig_name="nofreeze_rig",
            freeze_transforms=False,
        )

        t = cmds.xform(self.control, query=True, objectSpace=True, translation=True)
        self.assertAlmostEqual(t[0], 1.0, places=4)
        self.assertAlmostEqual(t[1], 2.0, places=4)
        self.assertAlmostEqual(t[2], 3.0, places=4)

    # ------------------------------------------------------------------
    # Re-entrancy
    # ------------------------------------------------------------------

    def test_reentrancy(self):
        """Test that running the rig repeatedly cleans up old nodes."""
        rig_name = "reentry_rig"
        rig1 = WheelRig(self.control, self.wheels, rig_name=rig_name)

        # 1. Initial run
        rig1.rig_rotation(
            movement_axis="translateZ", wheel_height=2.0, wheels=self.wheels
        )

        expr_count_1 = len(cmds.ls(type="expression"))

        # 2. Update run (simulate user changing height)
        rig2 = WheelRig(self.control, self.wheels, rig_name=rig_name)
        rig2.rig_rotation(
            movement_axis="translateZ", wheel_height=3.0, wheels=self.wheels
        )

        expr_count_2 = len(cmds.ls(type="expression"))

        self.assertEqual(
            expr_count_1,
            expr_count_2,
            "Should have replaced expressions, not added new ones.",
        )

    # ------------------------------------------------------------------
    # Axis inference & explicit rotation_axis
    # ------------------------------------------------------------------

    def test_smart_rotate_inference(self):
        """Test that X movement infers Z rotation."""
        rig = WheelRig(self.control, self.wheels, rig_name="x_rig")
        rig.rig_rotation(
            movement_axis="translateX", wheel_height=1.0, wheels=self.wheels
        )

        expr_name = f"x_rig_{self.wheel1}_expr"
        expr = expr_name
        code = cmds.getAttr(f"{expr}.expression")

        self.assertIn("rotateZ", code)

    def test_y_movement_infers_y_rotation(self):
        """translateY movement should auto-infer rotateY."""
        rig = WheelRig(self.control, self.wheels, rig_name="y_rig")
        rig.rig_rotation(movement_axis="translateY", wheel_height=1.0)

        code = cmds.expression(f"y_rig_{self.wheel1}_expr", query=True, string=True)
        self.assertIn("rotateY", code)

    def test_explicit_rotation_axis(self):
        """Passing rotation_axis explicitly should bypass auto-inference.

        Bug: Before the rotation_axis parameter was added, the combo label
        said 'Movement Axis: X' but the expression always used auto-inferred
        rotation, confusing users.
        Fixed: 2025-02-22
        """
        rig = WheelRig(self.control, self.wheels, rig_name="explicit_rig")
        rig.rig_rotation(
            movement_axis="translateX",
            rotation_axis="rotateY",  # Override auto-infer (would be rotateZ)
            wheel_height=1.0,
        )

        # Check the wheel's actual driven attribute rather than just
        # string-matching expression text, which could be fragile.
        ry_attr = f"{self.wheel1}.rotateY"
        rz_attr = f"{self.wheel1}.rotateZ"

        ry_connected = bool(
            cmds.listConnections(ry_attr, source=True, destination=False)
        )
        rz_connected = bool(
            cmds.listConnections(rz_attr, source=True, destination=False)
        )

        self.assertTrue(ry_connected, "rotateY should be driven by the expression")
        self.assertFalse(rz_connected, "rotateZ should NOT be connected")

    # ------------------------------------------------------------------
    # Auto-flip
    # ------------------------------------------------------------------

    def test_auto_flip(self):
        """Test that mirrored wheel gets negative multiplier."""
        rig = WheelRig(self.control, self.wheels, rig_name="flip_rig")
        rig.rig_rotation(movement_axis="translateZ")

        # Wheel 1 (Formatted normal)
        code1 = cmds.expression(f"flip_rig_{self.wheel1}_expr", query=True, string=True)
        # Wheel 2 (Rotated 180)
        code2 = cmds.expression(f"flip_rig_{self.wheel2}_expr", query=True, string=True)

        self.assertIn("float $auto_flip = 1.0;", code1)
        self.assertIn("float $auto_flip = -1.0;", code2)

    # ------------------------------------------------------------------
    # Multiple wheel sizes
    # ------------------------------------------------------------------

    def test_multiple_wheel_sizes(self):
        """Test multiple wheel sizes on same control generating unique attributes."""
        rig = WheelRig(self.control, self.wheels, rig_name="multi_size_rig")

        # 1. Rig Wheel 1 with Height 2.0
        rig.rig_rotation(
            movement_axis="translateZ", wheel_height=2.0, wheels=[self.wheel1]
        )
        self.assertTrue(
            cmds.attributeQuery("wheelHeight", node=str(self.control), exists=True)
        )
        self.assertAlmostEqual(cmds.getAttr(f"{self.control}.wheelHeight"), 2.0)

        # 2. Rig Wheel 2 with Height 5.0 (Expect new attribute)
        rig.rig_rotation(
            movement_axis="translateZ", wheel_height=5.0, wheels=[self.wheel2]
        )
        self.assertTrue(
            cmds.attributeQuery("wheelHeight_1", node=str(self.control), exists=True)
        )
        self.assertAlmostEqual(cmds.getAttr(f"{self.control}.wheelHeight_1"), 5.0)

        # 3. Verify Connections
        w1_expr = f"multi_size_rig_{self.wheel1}_expr"
        self.assertIn(".wheelHeight;", cmds.getAttr(f"{w1_expr}.expression"))

        w2_expr = f"multi_size_rig_{self.wheel2}_expr"
        self.assertIn(".wheelHeight_1;", cmds.getAttr(f"{w2_expr}.expression"))

        # 4. Rig Wheel 1 AGAIN with Height 2.0 (Should Reuse wheelHeight)
        rig.rig_rotation(
            movement_axis="translateZ", wheel_height=2.0, wheels=[self.wheel1]
        )
        w1_expr_new = f"multi_size_rig_{self.wheel1}_expr"
        self.assertIn(".wheelHeight;", cmds.getAttr(f"{w1_expr_new}.expression"))

    # ------------------------------------------------------------------
    # Functional rotation
    # ------------------------------------------------------------------

    def test_expression_produces_rotation(self):
        """Moving the control should produce non-zero wheel rotation.

        This validates the expression actually evaluates correctly,
        not just that the text looks right.
        """
        rig = WheelRig(self.control, self.wheels, rig_name="func_rig")
        rig.rig_rotation(
            movement_axis="translateZ", wheel_height=2.0, wheels=[self.wheel1]
        )

        # Move the control
        cmds.setAttr(f"{self.control}.translateZ", 5.0)

        # Force expression evaluation
        cmds.dgeval(f"{self.wheel1}.rotateX")

        rot = cmds.getAttr(f"{self.wheel1}.rotateX")
        self.assertNotAlmostEqual(
            rot,
            0.0,
            places=2,
            msg="Wheel should have rotated after control moved",
        )

    # ------------------------------------------------------------------
    # World-space mode (decomposeMatrix)
    # ------------------------------------------------------------------

    def test_world_space_creates_decompose_node(self):
        """use_world_space=True should create a decomposeMatrix node.

        Bug: Wheels didn't turn when the parent group was moved because
        the expression read local translateZ which stays 0.
        Fixed: 2025-02-22
        """
        rig = WheelRig(self.control, self.wheels, rig_name="ws_rig")
        rig.rig_rotation(
            movement_axis="translateZ",
            wheel_height=2.0,
            use_world_space=True,
        )

        decomp_name = "ws_rig_decompose"
        self.assertTrue(
            cmds.objExists(decomp_name),
            "decomposeMatrix node should be created in world-space mode",
        )

        decomp = decomp_name
        self.assertEqual(cmds.nodeType(decomp), "decomposeMatrix")

        # Verify worldMatrix is connected to the decompose node
        inputs = (
            cmds.listConnections(f"{decomp}.inputMatrix", plugs=True, source=True) or []
        )
        self.assertTrue(
            any("worldMatrix" in str(p) for p in inputs),
            "worldMatrix should be connected to decomposeMatrix.inputMatrix",
        )

    def test_world_space_expression_reads_decompose(self):
        """Expression should reference the decomposeMatrix output, not local translate."""
        rig = WheelRig(self.control, self.wheels, rig_name="ws_expr_rig")
        rig.rig_rotation(
            movement_axis="translateZ",
            wheel_height=2.0,
            use_world_space=True,
        )

        code = cmds.expression(
            f"ws_expr_rig_{self.wheel1}_expr", query=True, string=True
        )
        self.assertIn("ws_expr_rig_decompose.outputTranslateZ", code)
        # Should NOT reference local translate
        self.assertNotIn(f"{self.control}.translateZ", code)

    def test_local_mode_no_decompose_node(self):
        """use_world_space=False (default) should not create a decomposeMatrix node."""
        rig = WheelRig(self.control, self.wheels, rig_name="local_rig")
        rig.rig_rotation(
            movement_axis="translateZ",
            wheel_height=2.0,
            use_world_space=False,
        )

        decomp_name = "local_rig_decompose"
        self.assertFalse(
            cmds.objExists(decomp_name),
            "decomposeMatrix node should NOT be created in local mode",
        )

        code = cmds.expression(f"local_rig_{self.wheel1}_expr", query=True, string=True)
        self.assertIn(f"{self.control}.translateZ", code)

    def test_world_space_reentrancy(self):
        """Re-running in world-space mode should reuse the decomposeMatrix node."""
        rig = WheelRig(self.control, self.wheels, rig_name="ws_reuse_rig")
        decomp_name = "ws_reuse_rig_decompose"

        rig.rig_rotation(movement_axis="translateZ", use_world_space=True)
        self.assertTrue(cmds.objExists(decomp_name))

        rig.rig_rotation(movement_axis="translateZ", use_world_space=True)
        # Still exactly one node with this name (not duplicated)
        self.assertTrue(cmds.objExists(decomp_name))
        matches = cmds.ls(f"{decomp_name}*", type="decomposeMatrix")
        self.assertEqual(
            len(matches),
            1,
            "Should reuse existing decomposeMatrix node, not create a new one.",
        )

    def test_a_one_wheel_world_space_rig_runs_again(self):
        """A re-run updates the rig in place (the panel's Rig Rotation on a
        rigged driver): a one-wheel World Space rig failed, because deleting
        its old expression took along the decomposeMatrix that fed only it.
        Fixed: 2026-12-03"""
        rig = WheelRig(self.control, [self.wheel1], rig_name="ws_once")
        rig.rig_rotation(movement_axis="translateZ", use_world_space=True)
        rig.rig_rotation(movement_axis="translateZ", use_world_space=True)

        code = cmds.expression(f"ws_once_{self.wheel1}_expr", query=True, string=True)
        self.assertIn("ws_once_decompose.outputTranslateZ", code)

    def test_switch_world_to_local_cleans_decompose(self):
        """Switching from world-space to local should clean up the decompose node.

        If the user rigs with world-space then re-rigs in local mode, the
        orphaned decomposeMatrix should be removed by delete_expressions.
        """
        rig = WheelRig(self.control, self.wheels, rig_name="switch_rig")
        decomp_name = "switch_rig_decompose"

        # Rig in world-space first
        rig.rig_rotation(movement_axis="translateZ", use_world_space=True)
        self.assertTrue(cmds.objExists(decomp_name))

        # Clean up and re-rig in local mode
        rig.delete_expressions(filter_by_rig=True)
        rig.rig_rotation(movement_axis="translateZ", use_world_space=False)

        self.assertFalse(
            cmds.objExists(decomp_name),
            "decomposeMatrix should be cleaned up after switching to local mode",
        )

        # Verify local expression works
        code = cmds.expression(
            f"switch_rig_{self.wheel1}_expr", query=True, string=True
        )
        self.assertIn(f"{self.control}.translateZ", code)

    def _rolled(self, world: bool, move: str) -> float:
        """The wheel's turn, in degrees, after half a rolling turn of travel
        under a parent scaled x2: the driver's own (``move="driver"``) or the
        parent's (``move="parent"``)."""
        import math

        cmds.file(new=True, force=True)
        car = cmds.group(empty=True, name="car")
        cmds.setAttr(f"{car}.scale", 2, 2, 2, type="double3")
        ctrl = cmds.spaceLocator(name="car_ctrl")[0]
        wheel = cmds.polyCylinder(r=0.5, h=0.2, axis=(1, 0, 0), name="car_wheel")[0]
        cmds.parent(ctrl, car, relative=True)
        cmds.parent(wheel, car, relative=True)
        size = WheelRig.wheel_size(wheel, "translateZ")  # 1.0, in the car's units
        rig = WheelRig(ctrl, [wheel], rig_name="car_rig", freeze_transforms=False)
        rig.rig_rotation(
            movement_axis="translateZ", wheel_height=size, use_world_space=world
        )
        # The wheel is 2 world units across: half a turn is pi world units.
        if move == "driver":
            cmds.setAttr(f"{ctrl}.translateZ", math.pi / 2)  # the car's units
        else:
            cmds.setAttr(f"{car}.translateZ", math.pi)  # world units
        return cmds.getAttr(f"{wheel}.rotateX")

    def test_both_spaces_roll_the_wheel_by_its_size_under_a_scaled_parent(self):
        """World Space compared the driver's world travel with a diameter
        measured in the wheel's parent's units (``wheel_size``): under a parent
        scaled x2 the wheel turned twice its rolling amount. It reads the travel
        in those units now, so both spaces roll the wheel by its own size, and
        World Space still rolls it when only the parent moves.
        Fixed: 2026-12-03"""
        self.assertAlmostEqual(self._rolled(False, "driver"), 180.0, places=2)
        self.assertAlmostEqual(self._rolled(True, "driver"), 180.0, places=2)
        self.assertAlmostEqual(self._rolled(True, "parent"), 180.0, places=2)

    def test_delete_expressions_removes_every_world_space_node(self):
        """World Space reads each wheel's parent's scale through a node of the
        rig's own: deleting the rig's expressions deletes those nodes too.
        Added: 2026-12-03"""
        rig = WheelRig(self.control, self.wheels, rig_name="ws_del_rig")
        rig.rig_rotation(movement_axis="translateZ", use_world_space=True)
        self.assertTrue(cmds.ls(type="decomposeMatrix"))

        rig.delete_expressions(filter_by_rig=True)

        self.assertEqual(cmds.ls(type="decomposeMatrix"), [])

    # ------------------------------------------------------------------
    # get_expressions & delete_expressions
    # ------------------------------------------------------------------

    def test_get_expressions_unfiltered(self):
        """get_expressions() returns all expressions on the control."""
        rig = WheelRig(self.control, self.wheels, rig_name="get_rig")
        rig.rig_rotation(movement_axis="translateZ")

        exprs = rig.get_expressions(filter_by_rig=False)
        self.assertGreaterEqual(len(exprs), 2, "Should have at least 2 expressions")

    def test_get_expressions_filtered(self):
        """get_expressions(filter_by_rig=True) only returns this rig's expressions."""
        rig_a = WheelRig(self.control, [self.wheel1], rig_name="rig_a")
        rig_a.rig_rotation(movement_axis="translateZ", wheels=[self.wheel1])

        rig_b = WheelRig(self.control, [self.wheel2], rig_name="rig_b")
        rig_b.rig_rotation(movement_axis="translateZ", wheels=[self.wheel2])

        a_exprs = rig_a.get_expressions(filter_by_rig=True)
        b_exprs = rig_b.get_expressions(filter_by_rig=True)

        self.assertEqual(len(a_exprs), 1)
        self.assertEqual(len(b_exprs), 1)
        self.assertIn("rig_a", a_exprs[0])
        self.assertIn("rig_b", b_exprs[0])

    def test_delete_expressions(self):
        """delete_expressions should remove expressions and decomposeMatrix node."""
        rig = WheelRig(self.control, self.wheels, rig_name="del_rig")
        rig.rig_rotation(
            movement_axis="translateZ",
            use_world_space=True,
        )

        # Verify they exist first
        self.assertTrue(cmds.objExists("del_rig_decompose"))
        self.assertTrue(cmds.objExists(f"del_rig_{self.wheel1}_expr"))

        rig.delete_expressions(filter_by_rig=True)

        # Expressions and decompose node should be gone
        self.assertFalse(cmds.objExists(f"del_rig_{self.wheel1}_expr"))
        self.assertFalse(cmds.objExists(f"del_rig_{self.wheel2}_expr"))
        self.assertFalse(cmds.objExists("del_rig_decompose"))

    def test_delete_expressions_only_affects_own_rig(self):
        """delete_expressions(filter_by_rig=True) should not remove other rigs' expressions."""
        rig_a = WheelRig(self.control, [self.wheel1], rig_name="keep_a")
        rig_a.rig_rotation(movement_axis="translateZ", wheels=[self.wheel1])

        rig_b = WheelRig(self.control, [self.wheel2], rig_name="kill_b")
        rig_b.rig_rotation(movement_axis="translateZ", wheels=[self.wheel2])

        rig_b.delete_expressions(filter_by_rig=True)

        # rig_a's expression should survive
        self.assertTrue(
            cmds.objExists(f"keep_a_{self.wheel1}_expr"),
            "Other rig's expressions should not be deleted",
        )
        self.assertFalse(cmds.objExists(f"kill_b_{self.wheel2}_expr"))

    # ------------------------------------------------------------------
    # The selection: what tentacle's Wheel Rig panel runs
    # ------------------------------------------------------------------

    def test_from_selection_the_last_selected_drives(self):
        """The last selected object is the driver, the others its wheels."""
        cmds.select(self.wheel1, self.wheel2, self.control)
        rig = WheelRig.from_selection(
            freeze_transforms=False,
            movement_axis="translateZ",
            rotation_axis="rotateX",
            wheel_height=2.0,
        )
        self.assertEqual(rig.rig_name, "Control_wheel_rig")
        self.assertEqual(cmds.getAttr(f"{self.control}.wheelRigId"), "Control_wheel_rig")
        for wheel in self.wheels:
            self.assertTrue(cmds.objExists(f"Control_wheel_rig_{wheel}_expr"))

    def test_from_selection_rerun_keeps_the_stored_rig_id(self):
        """A re-run on the same driver updates its rig, whatever name is given."""
        cmds.select(self.wheel1, self.control)
        first = WheelRig.from_selection(rig_name="car", freeze_transforms=False)
        cmds.select(self.wheel1, self.control)
        again = WheelRig.from_selection(rig_name="other", freeze_transforms=False)
        self.assertEqual(first.rig_name, "car")
        self.assertEqual(again.rig_name, "car")
        self.assertEqual(WheelRig.default_rig_name(self.control), "car")

    def test_from_selection_is_one_undo_step(self):
        """One undo takes the click back: the stamp, the freeze, the expressions."""
        cmds.xform(self.control, translation=[1, 2, 3], worldSpace=True)
        cmds.select(self.wheel1, self.control)
        WheelRig.from_selection(freeze_transforms=True)
        cmds.undo()
        self.assertFalse(
            cmds.attributeQuery("wheelRigId", node=str(self.control), exists=True)
        )
        self.assertFalse(cmds.ls(type="expression"))
        t = cmds.xform(self.control, query=True, objectSpace=True, translation=True)
        self.assertAlmostEqual(t[2], 3.0, places=4)

    def test_from_selection_refuses_a_lone_object_before_any_change(self):
        cmds.select(self.control)
        with self.assertRaises(ValueError):
            WheelRig.from_selection()
        self.assertFalse(
            cmds.attributeQuery("wheelRigId", node=str(self.control), exists=True)
        )
        cmds.select(self.wheel1, self.control)
        with self.assertRaises(ValueError):
            WheelRig.from_selection(wheel_height=0.0)
        self.assertFalse(
            cmds.attributeQuery("wheelRigId", node=str(self.control), exists=True)
        )

    def test_default_rig_name_follows_the_selections_driver(self):
        cmds.select(clear=True)
        self.assertIsNone(WheelRig.default_rig_name())
        cmds.select(self.wheel1, self.control)
        self.assertEqual(WheelRig.default_rig_name(), "Control_wheel_rig")

    def test_wheel_size_reads_the_axes_the_wheel_turns_in(self):
        """A radius-2 wheel, 0.5 thick along Y: Move Z measures Y/Z, Move Y X/Z."""
        wheel = cmds.polyCylinder(n="SizedWheel", radius=2.0, height=0.5)[0]
        self.assertAlmostEqual(WheelRig.wheel_size(wheel, "translateZ"), 4.0, places=3)
        self.assertAlmostEqual(WheelRig.wheel_size(wheel, "translateY"), 4.0, places=3)
        cmds.select(wheel)
        self.assertAlmostEqual(WheelRig.wheel_size(movement_axis="translateX"), 4.0, places=3)
        cmds.select(clear=True)
        self.assertIsNone(WheelRig.wheel_size())

    # ------------------------------------------------------------------
    # Error handling
    # ------------------------------------------------------------------

    def test_invalid_wheel_height_raises(self):
        """wheel_height <= 0 should raise ValueError."""
        rig = WheelRig(self.control, self.wheels, rig_name="err_rig")
        with self.assertRaises(ValueError):
            rig.rig_rotation(movement_axis="translateZ", wheel_height=0.0)

        with self.assertRaises(ValueError):
            rig.rig_rotation(movement_axis="translateZ", wheel_height=-1.0)

    def test_no_wheels_raises(self):
        """Passing an empty wheels list should raise ValueError."""
        rig = WheelRig(self.control, self.wheels, rig_name="empty_rig")
        with self.assertRaises(ValueError):
            rig.rig_rotation(movement_axis="translateZ", wheels=[])

    def test_invalid_control_raises(self):
        """Non-existent control should raise ValueError on construction.

        NodeUtils.get_transform_node returns None for non-existent nodes,
        which triggers the 'if not self.control' guard in __init__.
        """
        with self.assertRaises((ValueError, Exception)):
            WheelRig("nonexistent_node", self.wheels)


if __name__ == "__main__":
    unittest.main()
