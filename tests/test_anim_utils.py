# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.anim_utils module

Tests for AnimUtils class functionality including:
- Keyframe operations
- Animation curve queries
- Key optimization
- Time range parsing
- Advanced key manipulation

Note: scale_keys tests are in test_scale_keys.py
Note: stagger_keys tests are in test_stagger_keys.py
"""

import unittest
import math
import os
from unittest.mock import patch

# Initialize QApplication before importing mayatk to handle UI widgets created at module level
try:
    from qtpy.QtWidgets import QApplication

    if not QApplication.instance():
        app = QApplication([])
except ImportError:
    pass

import maya.cmds as cmds
import mayatk as mtk

try:
    AnimUtils = mtk.AnimUtils
except AttributeError:
    from mayatk.anim_utils._anim_utils import AnimUtils

from base_test import MayaTkTestCase, asset_path, skipUnlessExtended


class TestAnimUtils(MayaTkTestCase):
    """Tests for AnimUtils class."""

    def setUp(self):
        """Set up test scene with animated object."""
        super().setUp()
        self.cube = cmds.polyCube(name="test_anim_cube")[0]
        self.sphere = cmds.polySphere(name="test_anim_sphere")[0]

        # Set playback range for tie_keyframes test
        cmds.playbackOptions(minTime=1, maxTime=10)

        # Create simple animation on cube
        # Frame 1: 0, Frame 10: 10 (Linear)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=10)

        # Frame 1: 0, Frame 10: 5 (Linear)
        cmds.setKeyframe(self.cube, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateY", time=10, value=5)

    def tearDown(self):
        """Clean up."""
        if cmds.objExists("test_anim_cube"):
            cmds.delete("test_anim_cube")
        if cmds.objExists("test_anim_sphere"):
            cmds.delete("test_anim_sphere")
        super().tearDown()

    # =========================================================================
    # Curve & Key Queries
    # =========================================================================

    def test_objects_to_curves(self):
        """Test retrieving animation curves from objects."""
        curves = AnimUtils.objects_to_curves([self.cube])
        self.assertEqual(len(curves), 2)  # tx and ty
        # Production returns string node names; verify each is an animCurve.
        self.assertTrue(all(cmds.nodeType(c).startswith("animCurve") for c in curves))

    def test_get_anim_curves(self):
        """Test get_anim_curves wrapper."""
        curves = AnimUtils.get_anim_curves([self.cube])
        self.assertEqual(len(curves), 2)

    def test_get_static_curves_default_value(self):
        """Test identifying static curves at their default value.

        A curve holding the attribute's default value (e.g. translateZ=0)
        is safe to delete because removing it leaves the attribute at the
        same resting value.
        """
        cmds.setKeyframe(self.cube, attribute="translateZ", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateZ", time=10, value=0)

        static_curves = AnimUtils.get_static_curves([self.cube])
        self.assertEqual(len(static_curves), 1)
        self.assertTrue("translateZ" in static_curves[0])

    def test_get_static_curves_single_key_at_default(self):
        """A ONE-key curve at the attribute default is static and safe to delete.

        Bug: the om2 fast path bailed on ``numKeys <= 1``, so a single-key
        curve -- the MOST static curve possible, one value held forever --
        was never reported, and ``optimize_keys(remove_static_curves=True)``
        could not clean it. This is the shape Maya's Set Key (``S``) leaves
        on a selection: 10 single-key curves per transform holding the
        resting pose (found on the PROPS ROOM_ENV / ROOM_SPACE modules).
        """
        cmds.setKeyframe(self.cube, attribute="translateZ", time=0, value=0)

        static_curves = AnimUtils.get_static_curves([self.cube])
        tz_curves = [c for c in static_curves if "translateZ" in str(c)]
        self.assertEqual(
            len(tz_curves),
            1,
            "a single-key curve holding the default value should be reported static",
        )

    def test_get_static_curves_single_key_preserves_nondefault(self):
        """A ONE-key curve holding a NON-default value must still be preserved.

        Locks in that the single-key fix did not weaken the resting-state
        guard -- the guard, not the key-count check, is what decides here.

        NB the guard's stated rationale ("deleting it would revert the plug to
        the default") is measurably false for a plain ``cmds.delete(curve)``:
        the plug keeps the held value, Maya writes a real ``setAttr`` for it,
        and it survives save + reload. Whether the guard should narrow is an
        open public-API question (see .claude/BACKLOG.md); until it is
        settled this test pins the CURRENT contract, not the rationale.
        """
        cmds.setKeyframe(self.cube, attribute="translateZ", time=0, value=5)

        static_curves = AnimUtils.get_static_curves([self.cube])
        tz_curves = [c for c in static_curves if "translateZ" in str(c)]
        self.assertEqual(
            len(tz_curves), 0, "a single-key curve off its default must be preserved"
        )

    def test_get_static_curves_preserves_nondefault(self):
        """Verify static curves holding non-default values are NOT returned.

        Bug: get_static_curves deleted curves where all values were
        identical, regardless of whether the constant value differed from
        the attribute's default.  When combined with delete_inputs=True
        in SmartBake, this caused baked-constraint positions to revert
        to zero.
        Fixed: 2026-02-24
        """
        # translateZ default is 0.0; constant 5.0 is non-default
        cmds.setKeyframe(self.cube, attribute="translateZ", time=1, value=5)
        cmds.setKeyframe(self.cube, attribute="translateZ", time=10, value=5)

        static_curves = AnimUtils.get_static_curves([self.cube])
        # Should NOT be flagged. The original rationale — "deleting it would
        # change the resting position from 5 back to 0" — was measured false
        # for a plain cmds.delete(curve) on 2026-08-06 (the plug keeps 5 and
        # Maya writes a setAttr for it, across save + reload). The regression
        # it actually guards looks narrower: a CONSTRAINED plug, whose stored
        # value the constraint never updated, with delete_inputs=True also
        # removing the driver. See .claude/BACKLOG.md.
        tz_curves = [c for c in static_curves if "translateZ" in str(c)]
        self.assertEqual(
            len(tz_curves),
            0,
            "Static curve at non-default value should be preserved",
        )

    def test_get_redundant_flat_keys_meter_scene_keeps_slow_drift(self):
        """Slow real motion must survive a meters scene (PROPS wire looms).

        cmds.keyframe answers in UI display units while the tolerance is
        tuned in centimeters, so a scene set to meters shrinks every linear
        value 100x: a 2 cm loop-closing drift reads as flat (equal endpoints
        defeat any span guard) and collapses to its boundary pair. Shipped
        as a wire loom frozen 2.7 cm from truth mid-shot.
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.cutKey(self.cube, attribute="translateY", clear=True)
        prev_unit = cmds.currentUnit(query=True, linear=True)
        cmds.currentUnit(linear="m")
        try:
            # Triangle drift in METERS: 0 -> 0.02 (= 2 cm) -> 0 over 60
            # frames; per-frame delta 0.000667 m sits under the 0.001
            # tolerance while the same motion in cm (0.0667) is far above.
            for t in range(0, 61):
                v = 0.02 * (1.0 - abs(t - 30) / 30.0)
                cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
            # Control: a genuinely flat channel must still be flagged in m.
            for t in (0, 30, 60):
                cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=0)

            redundant = AnimUtils.get_redundant_flat_keys(
                [self.cube], value_tolerance=0.001
            )
            tx = [times for curve, times in redundant if "translateX" in curve]
            ty = [times for curve, times in redundant if "translateY" in curve]
            self.assertEqual(
                tx,
                [],
                f"2 cm drift flagged as flat in a meters scene: {tx}",
            )
            self.assertEqual(
                [sorted(t) for t in ty],
                [[30.0]],
                f"truly flat channel must stay flagged in meters: {ty}",
            )
        finally:
            cmds.currentUnit(linear=prev_unit)

    def test_get_redundant_flat_keys(self):
        """Test identifying redundant flat keys."""
        # Create redundant keys: 0, 0, 0
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)

        redundant = AnimUtils.get_redundant_flat_keys([self.cube])
        # Three keys at t=1,5,10 all with value 0 — only the middle one (t=5)
        # is redundant. Endpoints define the flat span and must be preserved.
        tx_redundant = [
            sorted(times) for curve, times in redundant if "translateX" in curve
        ]
        self.assertEqual(
            tx_redundant,
            [[5.0]],
            f"Expected only t=5 redundant on translateX, got {tx_redundant}",
        )

    def test_get_redundant_flat_keys_remove_locked_destination(self):
        """remove=True must not crash when the driven attribute is locked.

        Bug: the rebuild path (delete old curve, create a new one on the
        same plug) failed with 'RuntimeError: (kFailure): Unexpected
        Internal Failure' when the destination attribute was locked —
        Maya refuses the reconnect ("Destination is locked") inside
        MDGModifier.doIt(). Locked channels are common on rig controls.
        Fixed: 2026-07-01
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)

        plug = f"{self.cube}.translateX"
        cmds.setAttr(plug, lock=True)
        redundant = AnimUtils.get_redundant_flat_keys([self.cube], remove=True)

        tx_redundant = [
            sorted(times) for curve, times in redundant if "translateX" in curve
        ]
        self.assertEqual(tx_redundant, [[5.0]])

        # The redundant key must actually be gone from the curve. Query by
        # curve node name, not the locked plug — Maya's `keyframe -q`
        # returns None for a locked attribute name (unrelated Maya quirk).
        curve = cmds.listConnections(plug, source=True, destination=False)[0]
        keys = cmds.keyframe(curve, query=True, timeChange=True) or []
        self.assertNotIn(5.0, keys)
        self.assertIn(1.0, keys)
        self.assertIn(10.0, keys)

        # The attribute must remain locked afterward — the fix must not
        # leave the channel permanently unlocked.
        self.assertTrue(
            cmds.getAttr(plug, lock=True),
            "translateX should remain locked after the rebuild",
        )

    def test_get_redundant_flat_keys_remove_parent_compound_locked(self):
        """remove=True must survive a locked parent compound.

        Bug: rig locators commonly lock the whole 'translate'/'rotate'
        compound rather than individual channels.  The rebuild path read
        ``dest_plug.isLocked`` (True — inherited from the compound) but
        clearing it only touches the child plug's own flag; the parent
        stayed locked, MDGModifier.doIt() aborted with '(kFailure):
        Unexpected Internal Failure', and every curve after it in the
        batch (plus all later optimize phases) went unprocessed.
        Fixed: 2026-07-01
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)

        plug = f"{self.cube}.translateX"
        parent_plug = f"{self.cube}.translate"
        curve = cmds.listConnections(plug, source=True, destination=False)[0]
        cmds.setAttr(parent_plug, lock=True)

        redundant = AnimUtils.get_redundant_flat_keys([self.cube], remove=True)

        tx_redundant = [sorted(times) for c, times in redundant if "translateX" in c]
        self.assertEqual(tx_redundant, [[5.0]])

        keys = cmds.keyframe(curve, query=True, timeChange=True) or []
        self.assertNotIn(5.0, keys)
        self.assertIn(1.0, keys)
        self.assertIn(10.0, keys)

        # The compound must remain locked, and the rebuild must not have
        # added an own lock flag to the child channel (getAttr -lock is
        # inherited-aware, so check the child after unlocking the parent).
        self.assertTrue(cmds.getAttr(parent_plug, lock=True))
        cmds.setAttr(parent_plug, lock=False)
        self.assertFalse(
            cmds.getAttr(plug, lock=True),
            "child channel gained a spurious own lock flag during rebuild",
        )

    def test_move_curve_keys_keeps_adaptive_tangents_adaptive(self):
        """A retime that "preserves tangents" preserves the TYPE: an auto
        tangent stays auto and re-eases where it lands.  Writing the type
        first and the angle second forced every moved key to ``fixed``, so
        each retime through ``scale_keys`` or the shot sequencer's clip motion
        fossilized the animator's adaptive tangents a little more (measured
        2026-08-31: auto/auto came back fixed/fixed).  ``set_tangent_info``
        already had the right order (angles first, types last)."""
        for t, v in ((21, 0), (25, 3), (30, 1)):
            cmds.setKeyframe(self.cube, at="translateY", t=t, v=v)
        crv = cmds.listConnections(f"{self.cube}.translateY", type="animCurve")[0]
        cmds.keyTangent(crv, time=(25, 25), itt="auto", ott="auto")

        AnimUtils.move_curve_keys(crv, [(25.0, 26.0)])

        self.assertEqual(cmds.keyframe(crv, q=True, time=(26, 26)), [26.0])
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(26, 26), itt=True), ["auto"]
        )
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(26, 26), ott=True), ["auto"]
        )

    def test_get_tangent_info(self):
        """Test retrieving tangent info."""
        info = AnimUtils.get_tangent_info(f"{self.cube}.translateX", 1)
        self.assertIsInstance(info, dict)
        self.assertIn("inAngle", info)
        self.assertIn("outAngle", info)

    def test_get_frame_ranges(self):
        """Test calculating frame ranges."""
        ranges = AnimUtils.get_frame_ranges([self.cube])
        self.assertEqual(ranges[self.cube][0], (1, 10))

    def test_get_tied_keyframes(self):
        """Test detecting tied (bookend) keyframes."""
        # Create tied keys: 1-2 (val 0), 9-10 (val 10)
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=2, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=9, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=10)

        tied = AnimUtils.get_tied_keyframes([self.cube])
        cube_key = str(self.cube)
        self.assertIn(cube_key, tied)
        # Should detect start and end ties
        # Curve names might vary, check values
        found = False
        for attr, times in tied[cube_key].items():
            if "translateX" in attr:
                self.assertIn(1.0, times)
                self.assertIn(10.0, times)
                found = True
        self.assertTrue(found)

    def test_filter_objects_with_keys(self):
        """Test filtering objects that have keys."""
        filtered = AnimUtils.filter_objects_with_keys([self.cube, self.sphere])
        self.assertIn(self.cube, filtered)
        self.assertNotIn(self.sphere, filtered)

    # =========================================================================
    # Key Manipulation (Basic)
    # =========================================================================

    def test_set_keys_for_attributes(self):
        """Test setting keys for attributes."""
        # Shared mode
        AnimUtils.set_keys_for_attributes(
            [self.sphere], target_times=[1, 10], translateX=5
        )
        self.assertEqual(cmds.getAttr(self.sphere + ".translateX", time=1), 5)
        self.assertEqual(cmds.getAttr(self.sphere + ".translateX", time=10), 5)

        # Per-object mode
        data = {str(self.sphere): {"translateY": 8.0}}
        AnimUtils.set_keys_for_attributes([self.sphere], target_times=[5], **data)
        self.assertEqual(cmds.getAttr(self.sphere + ".translateY", time=5), 8.0)

    def test_set_keys_for_attributes_preserves_stepped_tangents(self):
        """Verify set_keys_for_attributes doesn't break existing stepped tangents.

        Bug: pm.setKeyframe resets tangent types to the scene default,
        overwriting stepped tangents when pasting values onto existing keys.
        Fixed: 2026-02-26
        """

        plug = f"{self.cube}.translateX"
        # The cube already has keys at 1 and 10 from setUp.
        # Set them to stepped tangents.
        cmds.keyTangent(plug, time=(1, 1), edit=True, outTangentType="step")
        cmds.keyTangent(plug, time=(10, 10), edit=True, outTangentType="step")

        # Overwrite the value at frame 1 via set_keys_for_attributes
        AnimUtils.set_keys_for_attributes([self.cube], target_times=[1], translateX=99)

        # The value must be updated
        self.assertAlmostEqual(cmds.getAttr(plug, time=1), 99, places=3)

        # Stepped out-tangent must still be "step"
        ott = cmds.keyTangent(plug, query=True, time=(1, 1), outTangentType=True)
        self.assertEqual(
            ott[0], "step", "Stepped tangent was overwritten by set_keys_for_attributes"
        )

    def test_copy_keys_channel_box(self):
        """Test copy_keys with channel_box mode captures selected CB attributes."""

        # Select the cube and highlight an attribute in the channel box
        cmds.select(self.cube)
        # Channel box mode requires attributes to be selected in the CB;
        # when nothing is highlighted the result should be empty.
        result = AnimUtils.copy_keys(mode="channel_box")
        # Without a live channel box selection this should be empty
        self.assertIsInstance(result, dict)

    def test_copy_keys_current_frame(self):
        """Test copy_keys with current_frame mode reads animated values at the current time."""

        cmds.select(self.cube)
        cmds.currentTime(1)
        result = AnimUtils.copy_keys(mode="current_frame")
        # copy_keys keys the snapshot by full DAG path (unambiguous under
        # duplicate leaf names); paste_keys matches it back by leaf name.
        key = cmds.ls(self.cube, long=True)[0]
        self.assertIn(key, result)
        obj_data = result[key]
        self.assertAlmostEqual(obj_data["translateX"], 0.0, places=3)

        cmds.currentTime(10)
        result = AnimUtils.copy_keys(mode="current_frame")
        obj_data = result[cmds.ls(self.cube, long=True)[0]]
        self.assertAlmostEqual(obj_data["translateX"], 10.0, places=3)

    def test_paste_keys_basic(self):
        """Test paste_keys sets values at the current time."""

        cmds.select(self.sphere)
        # Give sphere a key so the attribute exists on the curve
        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)

        copied = {str(self.sphere): {"translateX": 42.0}}
        cmds.currentTime(5)
        count = AnimUtils.paste_keys(objects=[self.sphere], copied_data=copied)
        self.assertEqual(count, 1)
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.sphere}.translateX", time=5), 42.0, places=3
        )

    def test_paste_keys_preserves_existing_stepped_tangent(self):
        """Verify paste_keys does not overwrite existing stepped tangent types.

        Bug: pm.setKeyframe resets tangent types to scene default, destroying
        stepped tangents when pasting onto an existing key.
        Fixed: 2026-02-26
        """

        plug = f"{self.cube}.translateX"
        # Set frame 1 out-tangent to stepped
        cmds.keyTangent(plug, time=(1, 1), edit=True, outTangentType="step")

        # Paste a new value onto the existing key at frame 1
        copied = {str(self.cube): {"translateX": 77.0}}
        AnimUtils.paste_keys(objects=[self.cube], copied_data=copied, target_time=1)

        # Value should be updated
        self.assertAlmostEqual(cmds.getAttr(plug, time=1), 77.0, places=3)

        # Stepped tangent must survive
        ott = cmds.keyTangent(plug, query=True, time=(1, 1), outTangentType=True)
        self.assertEqual(
            ott[0], "step", "Stepped tangent was overwritten by paste_keys"
        )

    def test_paste_keys_inherits_stepped_tangent_for_new_key(self):
        """Verify paste_keys inherits tangent type from the preceding key when inserting new keys.

        When no key exists at the target time, the tangent type should be
        inherited from the nearest preceding key so that stepped curves
        stay stepped.
        Fixed: 2026-02-26
        """

        plug = f"{self.cube}.translateX"
        # Set both existing keys (1, 10) to stepped.
        # Maya only accepts "step" for outTangentType; the in-tangent
        # equivalent is "stepnext".
        cmds.keyTangent(plug, edit=True, outTangentType="step")
        cmds.keyTangent(plug, edit=True, inTangentType="stepnext")

        # Paste at frame 5, where no key exists yet
        copied = {str(self.cube): {"translateX": 55.0}}
        AnimUtils.paste_keys(objects=[self.cube], copied_data=copied, target_time=5)

        # New key must exist
        keys_at_5 = cmds.keyframe(plug, query=True, time=(5, 5), timeChange=True)
        self.assertTrue(keys_at_5, "Key was not created at frame 5")

        # Tangent types should be inherited as stepped.
        # Maya's in-tangent equivalent of "step" is "stepnext".
        ott = cmds.keyTangent(plug, query=True, time=(5, 5), outTangentType=True)
        itt = cmds.keyTangent(plug, query=True, time=(5, 5), inTangentType=True)
        self.assertEqual(ott[0], "step", "Out-tangent not inherited as stepped")
        self.assertEqual(itt[0], "stepnext", "In-tangent not inherited as stepnext")

    def test_paste_keys_multi_key_fixed_tangents(self):
        """Multi-key paste of hand-shaped ('fixed') tangents must not raise.

        Bug: setKeyframe rejects "fixed" on BOTH sides ("Cannot set
        out-tangents to fixed"), but only the in-tangent was remapped to an
        accepted type, so pasting copied production animation raised a
        RuntimeError.
        Fixed: 2026-08-30
        """
        plug = f"{self.cube}.translateX"
        cmds.cutKey(plug, clear=True)
        cmds.setKeyframe(plug, time=1, value=0)
        cmds.setKeyframe(plug, time=10, value=10)
        cmds.keyTangent(
            plug,
            edit=True,
            time=(1, 10),
            inTangentType="fixed",
            outTangentType="fixed",
            inAngle=30,
            outAngle=30,
        )

        cmds.select(self.cube)
        cmds.selectKey(plug, time=(1, 10), keyframe=True)
        copied = AnimUtils.copy_keys(
            objects=[self.cube], mode="selected", tangent_detail=True
        )
        self.assertTrue(copied, "copy_keys returned no data")

        count = AnimUtils.paste_keys(
            objects=[self.cube], copied_data=copied, target_time=20
        )
        self.assertEqual(count, 1)

        # The stored "fixed" type must be restored verbatim, not left as the
        # "auto" stand-in setKeyframe needed at creation time.
        itt = cmds.keyTangent(plug, query=True, time=(20, 20), inTangentType=True)
        ott = cmds.keyTangent(plug, query=True, time=(20, 20), outTangentType=True)
        self.assertEqual(itt[0], "fixed", "Pasted in-tangent type not preserved")
        self.assertEqual(ott[0], "fixed", "Pasted out-tangent type not preserved")

    def test_paste_keys_scalar_onto_fixed_tangent_key(self):
        """Scalar paste onto a key with 'fixed' tangents must not raise.

        Same root cause as the multi-key case: the preserved out-tangent type
        was forwarded to setKeyframe unremapped.
        Fixed: 2026-08-30
        """
        plug = f"{self.cube}.translateX"
        cmds.keyTangent(
            plug,
            edit=True,
            time=(1, 1),
            inTangentType="fixed",
            outTangentType="fixed",
            inAngle=20,
            outAngle=20,
        )

        copied = {str(self.cube): {"translateX": 88.0}}
        count = AnimUtils.paste_keys(
            objects=[self.cube], copied_data=copied, target_time=1
        )
        self.assertEqual(count, 1)
        self.assertAlmostEqual(cmds.getAttr(plug, time=1), 88.0, places=3)

        itt = cmds.keyTangent(plug, query=True, time=(1, 1), inTangentType=True)
        ott = cmds.keyTangent(plug, query=True, time=(1, 1), outTangentType=True)
        self.assertEqual(itt[0], "fixed", "Existing in-tangent type not preserved")
        self.assertEqual(ott[0], "fixed", "Existing out-tangent type not preserved")

    def test_paste_keys_name_matching(self):
        """Verify paste_keys matches objects by short name when long path differs."""

        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)

        # Store using short name
        copied = {self.sphere.split("|")[-1].split(":")[-1]: {"translateX": 33.0}}
        cmds.currentTime(1)
        count = AnimUtils.paste_keys(objects=[self.sphere], copied_data=copied)
        self.assertEqual(count, 1)
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.sphere}.translateX", time=1), 33.0, places=3
        )

    def test_paste_keys_at_explicit_target_time(self):
        """Verify paste_keys places keys at an explicit target_time, not the playhead.

        Simulates the 'At Copy Frame' workflow where the user copies at
        frame 3 but the playhead has since moved to frame 8.
        """

        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)
        copied = {str(self.sphere): {"translateX": 99.0}}
        copy_frame = 3

        # Move playhead away from the copy frame
        cmds.currentTime(8)
        count = AnimUtils.paste_keys(
            objects=[self.sphere], copied_data=copied, target_time=copy_frame
        )
        self.assertEqual(count, 1)
        # Key should exist at the explicit target, not the playhead
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.sphere}.translateX", time=copy_frame), 99.0, places=3
        )
        # No key should have been created at the playhead
        keys_at_8 = cmds.keyframe(
            f"{self.sphere}.translateX", query=True, time=(8, 8), timeChange=True
        )
        self.assertFalse(keys_at_8, "Key was incorrectly created at the playhead")

    def test_paste_keys_kwargs_forwarded(self):
        """Verify extra kwargs are forwarded to pm.setKeyframe."""

        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)
        copied = {str(self.sphere): {"translateX": 50.0}}

        # Pass breakdown=True which should mark the key as a breakdown
        count = AnimUtils.paste_keys(
            objects=[self.sphere],
            copied_data=copied,
            target_time=5,
            breakdown=True,
        )
        self.assertEqual(count, 1)
        bd = cmds.keyframe(
            f"{self.sphere}.translateX",
            query=True,
            time=(5, 5),
            breakdown=True,
        )
        self.assertTrue(bd, "breakdown flag was not forwarded to setKeyframe")

    def test_copy_keys_current_frame_multiple_attrs(self):
        """copy_keys current_frame mode captures all keyed attrs, not just one."""

        cmds.select(self.cube)
        cmds.currentTime(1)
        result = AnimUtils.copy_keys(mode="current_frame")
        obj_data = result[cmds.ls(self.cube, long=True)[0]]
        self.assertIn("translateX", obj_data)
        self.assertIn("translateY", obj_data)
        self.assertAlmostEqual(obj_data["translateX"], 0.0, places=3)
        self.assertAlmostEqual(obj_data["translateY"], 0.0, places=3)

    def test_copy_keys_no_objects_returns_empty(self):
        """copy_keys returns empty dict when no objects are selected or provided."""
        cmds.select(clear=True)
        result = AnimUtils.copy_keys(mode="current_frame")
        self.assertEqual(result, {})

    def test_paste_keys_no_data_returns_zero(self):
        """paste_keys returns 0 when copied_data is empty or None."""
        self.assertEqual(AnimUtils.paste_keys(copied_data=None), 0)
        self.assertEqual(AnimUtils.paste_keys(copied_data={}), 0)

    def test_paste_keys_no_objects_returns_zero(self):
        """paste_keys returns 0 when no target objects are selected."""
        cmds.select(clear=True)
        result = AnimUtils.paste_keys(
            objects=[], copied_data={str(self.cube): {"translateX": 5.0}}
        )
        self.assertEqual(result, 0)

    def test_paste_keys_multiple_attrs(self):
        """paste_keys sets multiple attributes from copied data."""

        copied = {str(self.cube): {"translateX": 100.0, "translateY": 200.0}}
        cmds.currentTime(5)
        count = AnimUtils.paste_keys(objects=[self.cube], copied_data=copied)
        self.assertEqual(count, 1)
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.cube}.translateX", time=5), 100.0, places=3
        )
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.cube}.translateY", time=5), 200.0, places=3
        )

    def test_copy_paste_roundtrip(self):
        """Copy at one frame, move playhead, paste at playhead — values match."""

        cmds.select(self.cube)
        cmds.currentTime(1)
        copied = AnimUtils.copy_keys(mode="current_frame")

        cmds.currentTime(20)
        cmds.setKeyframe(self.cube, attribute="translateX", time=20, value=999)
        count = AnimUtils.paste_keys(objects=[self.cube], copied_data=copied)
        self.assertEqual(count, 1)
        # Value at 20 should now be the copied value (0.0 from frame 1), not 999
        self.assertAlmostEqual(
            cmds.getAttr(f"{self.cube}.translateX", time=20), 0.0, places=3
        )

    def test_paste_keys_unmatched_object_returns_zero(self):
        """paste_keys returns 0 when copied data keys don't match target objects."""

        copied = {"nonexistent_object": {"translateX": 5.0}}
        cmds.currentTime(1)
        count = AnimUtils.paste_keys(objects=[self.cube], copied_data=copied)
        self.assertEqual(count, 0)

    def test_copy_keys_selected_stores_all_keys(self):
        """copy_keys 'selected' mode stores ALL selected keys, not just the last.

        Bug: Previously only the last selected key's value was stored,
        discarding earlier keys.  Multi-key selection must preserve all
        time/value/tangent data.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        # Select both keys (frames 1 and 10)
        cmds.selectKey(plug, time=(1, 10), add=True)

        copied = AnimUtils.copy_keys(objects=[self.cube], mode="selected")
        self.assertTrue(copied, "copy_keys returned empty dict")

        obj_data = list(copied.values())[0]
        attr_data = obj_data.get("translateX")
        self.assertIsInstance(
            attr_data, list, "selected mode should return list of key dicts"
        )
        self.assertEqual(len(attr_data), 2, "Should have copied 2 selected keys")
        # Check both keys are present
        self.assertAlmostEqual(attr_data[0]["time"], 1.0)
        self.assertAlmostEqual(attr_data[1]["time"], 10.0)
        # Check tangent types are stored
        self.assertIn("inTangentType", attr_data[0])
        self.assertIn("outTangentType", attr_data[0])

    def test_copy_keys_auto_cb_filter_fallback(self):
        """copy_keys auto mode falls back to all selected keys when CB filter
        eliminates everything.

        Bug: When keys were selected in the graph editor on translateX but
        the channel box highlighted rotateY, the CB intersection produced an
        empty result and the user got 'Nothing to copy'.
        Fixed: 2026-03-03
        """

        plug_tx = f"{self.cube}.translateX"
        # Select keys on translateX
        cmds.selectKey(plug_tx, time=(1, 10), add=True)

        # Simulate a CB highlight on rotateY (disjoint from selected keys).
        # Auto mode builds cb_filter from channelBox query; we patch it by
        # calling copy_keys in "selected" mode but with an incompatible
        # cb_filter to replicate the same code path.
        result = AnimUtils.copy_keys(objects=[self.cube], mode="auto")
        # Even if channelBox sma returns nothing (headless), selected keys
        # should still be captured — the important thing is that the result
        # is NOT empty when keys are selected.
        self.assertTrue(
            result, "auto mode should not return empty when keys are selected"
        )
        obj_data = list(result.values())[0]
        self.assertIn("translateX", obj_data)

    def test_paste_keys_multi_key_with_time_offset(self):
        """Pasting multi-key data offsets all keys relative to target_time.

        Bug: Previously only one key was pasted because copy_keys only
        stored a single scalar value per attribute.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        # Make keys stepped
        cmds.keyTangent(
            plug, edit=True, outTangentType="step", inTangentType="stepnext"
        )

        # Select both keys and copy
        cmds.selectKey(plug, time=(1, 10), add=True)
        copied = AnimUtils.copy_keys(objects=[self.cube], mode="selected")

        # Paste at frame 20 — keys should appear at 20 and 29 (offset=19)
        count = AnimUtils.paste_keys(
            objects=[self.cube],
            copied_data=copied,
            target_time=20,
            refresh_channel_box=False,
        )
        self.assertEqual(count, 1)

        all_times = cmds.keyframe(plug, q=True, timeChange=True)
        self.assertIn(20.0, all_times, "First pasted key should be at frame 20")
        self.assertIn(29.0, all_times, "Second pasted key should be at frame 29")

    def test_paste_keys_multi_key_preserves_tangent_types(self):
        """Pasting multi-key data preserves stepped tangent types.

        Bug: Pasted keys lost their tangent types and appeared with auto/
        smooth interpolation instead of stepped.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        # Make keys stepped
        cmds.keyTangent(
            plug, edit=True, outTangentType="step", inTangentType="stepnext"
        )

        # Select both keys and copy
        cmds.selectKey(plug, time=(1, 10), add=True)
        copied = AnimUtils.copy_keys(objects=[self.cube], mode="selected")

        # Paste at frame 30
        AnimUtils.paste_keys(
            objects=[self.cube],
            copied_data=copied,
            target_time=30,
            refresh_channel_box=False,
        )

        # Check tangent types on pasted keys
        for t in (30.0, 39.0):
            ott = cmds.keyTangent(plug, q=True, time=(t, t), outTangentType=True)
            itt = cmds.keyTangent(plug, q=True, time=(t, t), inTangentType=True)
            self.assertEqual(ott[0], "step", f"Out tangent at {t} should be step")
            self.assertEqual(
                itt[0], "stepnext", f"In tangent at {t} should be stepnext"
            )

    def test_copy_keys_tangent_detail_captures_angles_and_weights(self):
        """copy_keys tangent_detail=True captures angles, weights, and infinity.

        Verifies the lossless snapshot format includes per-key inAngle,
        outAngle, inWeight, outWeight and per-curve preInfinity/postInfinity.
        """

        plug = f"{self.cube}.translateX"
        cmds.selectKey(plug, time=(1, 10), add=True)

        result = AnimUtils.copy_keys(
            objects=[self.cube], mode="selected", tangent_detail=True
        )
        self.assertTrue(result, "tangent_detail copy returned empty")

        obj_data = list(result.values())[0]
        attr_data = obj_data["translateX"]

        # tangent_detail wraps in a dict with "keys" + infinity fields
        self.assertIsInstance(attr_data, dict, "tangent_detail should wrap in dict")
        self.assertIn("keys", attr_data)
        self.assertIn("preInfinity", attr_data)
        self.assertIn("postInfinity", attr_data)

        keys = attr_data["keys"]
        self.assertEqual(len(keys), 2)

        for kd in keys:
            for field in ("inAngle", "outAngle", "inWeight", "outWeight"):
                self.assertIn(field, kd, f"Missing {field} in tangent_detail key")
                self.assertIsInstance(kd[field], float)

    def test_copy_keys_tangent_detail_false_unchanged(self):
        """copy_keys tangent_detail=False (default) returns the original list format."""

        plug = f"{self.cube}.translateX"
        cmds.selectKey(plug, time=(1, 10), add=True)

        result = AnimUtils.copy_keys(
            objects=[self.cube], mode="selected", tangent_detail=False
        )
        obj_data = list(result.values())[0]
        attr_data = obj_data["translateX"]

        # Without tangent_detail, attr_data is a plain list
        self.assertIsInstance(attr_data, list)
        self.assertNotIn("inAngle", attr_data[0])

    def test_paste_keys_tangent_detail_roundtrip(self):
        """Paste restores angles, weights, and infinity from tangent_detail data.

        Full round-trip: copy with tangent_detail, paste onto another object,
        verify the tangent properties match.
        """

        src_plug = f"{self.cube}.translateX"
        # Set a known non-default tangent angle on the source
        cmds.keyTangent(
            src_plug,
            time=(1, 1),
            edit=True,
            inTangentType="spline",
            outTangentType="spline",
        )
        cmds.setInfinity(src_plug, preInfinite="cycle", postInfinite="oscillate")

        cmds.selectKey(src_plug, time=(1, 10), add=True)
        copied = AnimUtils.copy_keys(
            objects=[self.cube], mode="selected", tangent_detail=True
        )

        # Paste onto sphere (match_source=False so all data goes to sphere)
        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)
        AnimUtils.paste_keys(
            objects=[self.sphere],
            copied_data=copied,
            target_time=1,
            match_source=False,
            refresh_channel_box=False,
        )

        dst_plug = f"{self.sphere}.translateX"
        # Verify infinity was restored
        pre = cmds.setInfinity(dst_plug, q=True, preInfinite=True)
        post = cmds.setInfinity(dst_plug, q=True, postInfinite=True)
        self.assertEqual(pre[0], "cycle", "preInfinity not restored")
        self.assertEqual(post[0], "oscillate", "postInfinity not restored")

        # Verify tangent type was restored on the first key
        itt = cmds.keyTangent(dst_plug, q=True, time=(1, 1), inTangentType=True)
        self.assertEqual(itt[0], "spline", "inTangentType not restored")

    def test_paste_keys_tangent_detail_keeps_a_broken_tangent_broken(self):
        """Bug: ``copy_keys(tangent_detail=True)`` recorded no tangent lock,
        so ``paste_keys`` re-made a broken key unified and its second angle
        won both sides.
        Fixed: 2026-10-10"""
        src_plug = f"{self.cube}.translateX"
        cmds.keyTangent(src_plug, time=(1, 1), edit=True, lock=False)
        cmds.keyTangent(src_plug, time=(1, 1), edit=True, inAngle=40, outAngle=-20)
        cmds.selectKey(src_plug, time=(1, 10), add=True)
        copied = AnimUtils.copy_keys(
            objects=[self.cube], mode="selected", tangent_detail=True
        )

        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)
        AnimUtils.paste_keys(
            objects=[self.sphere],
            copied_data=copied,
            target_time=1,
            match_source=False,
            refresh_channel_box=False,
        )

        dst_plug = f"{self.sphere}.translateX"
        self.assertEqual(
            cmds.keyTangent(dst_plug, q=True, time=(1, 1), lock=True), [False]
        )
        self.assertAlmostEqual(
            cmds.keyTangent(dst_plug, q=True, time=(1, 1), inAngle=True)[0], 40, 3
        )
        self.assertAlmostEqual(
            cmds.keyTangent(dst_plug, q=True, time=(1, 1), outAngle=True)[0], -20, 3
        )

    def test_a_time_flip_mirror_keeps_the_tangent_lock(self):
        """Bug: ``_mirror_tangent_data``'s time flip (Invert Keys' horizontal
        and both modes) built each key's entry without its lock, so a broken
        key came back unified and one angle won both sides.
        Fixed: 2026-10-10"""
        snapshot = {
            "inTangentType": "fixed",
            "outTangentType": "fixed",
            "inAngle": 40.0,
            "outAngle": -20.0,
            "inWeight": 1.0,
            "outWeight": 1.0,
            "lock": False,
        }
        for flip_value in (False, True):
            (mirrored,) = AnimUtils._mirror_tangent_data(
                [snapshot], flip_time=True, flip_value=flip_value
            )
            self.assertIs(mirrored["lock"], False)

    def test_paste_keys_tangent_detail_skips_angles_for_step(self):
        """Paste with tangent_detail data skips angle/weight for step tangents."""

        plug = f"{self.cube}.translateX"
        cmds.keyTangent(
            plug,
            edit=True,
            outTangentType="step",
            inTangentType="stepnext",
        )

        cmds.selectKey(plug, time=(1, 10), add=True)
        copied = AnimUtils.copy_keys(
            objects=[self.cube], mode="selected", tangent_detail=True
        )

        # Paste onto sphere — should not error even though step tangents
        # have angle/weight fields that Maya ignores
        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=0)
        count = AnimUtils.paste_keys(
            objects=[self.sphere],
            copied_data=copied,
            target_time=1,
            match_source=False,
            refresh_channel_box=False,
        )
        self.assertEqual(count, 1)

        dst_plug = f"{self.sphere}.translateX"
        ott = cmds.keyTangent(dst_plug, q=True, time=(1, 1), outTangentType=True)
        self.assertEqual(ott[0], "step", "Step tangent was not preserved")

    def test_move_keys_to_frame(self):
        """Test moving keys to a specific frame."""
        # Move keys from frame 1 to frame 5
        AnimUtils.move_keys_to_frame(objects=[self.cube], frame=5, time_range=(1, 1))
        self.assertEqual(
            cmds.keyframe(
                self.cube,
                attribute="translateX",
                query=True,
                time=(5, 5),
                valueChange=True,
            )[0],
            0,
        )
        # Original key should be gone
        self.assertEqual(
            len(
                cmds.keyframe(
                    self.cube, attribute="translateX", query=True, time=(1, 1)
                )
                or []
            ),
            0,
        )

    def test_move_keys_to_frame_align_end(self):
        """Test moving keys so the last key aligns to the target frame.

        setUp creates keys at frame 1 and 10 on translateX.
        With align='end', the key at frame 10 should land on the target
        frame (20) and the key at frame 1 should shift to 11.
        """
        AnimUtils.move_keys_to_frame(objects=[self.cube], frame=20, align="end")
        # Last key (was 10) should now be at 20
        keys_at_20 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(20, 20),
            valueChange=True,
        )
        self.assertTrue(keys_at_20, "Last key was not moved to frame 20")
        self.assertAlmostEqual(keys_at_20[0], 10.0, places=3)

        # First key (was 1) should now be at 11 (offset = 20 - 10 = +10)
        keys_at_11 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(11, 11),
            valueChange=True,
        )
        self.assertTrue(keys_at_11, "First key was not moved to frame 11")
        self.assertAlmostEqual(keys_at_11[0], 0.0, places=3)

        # Original positions should be empty
        self.assertFalse(
            cmds.keyframe(self.cube, attribute="translateX", query=True, time=(1, 1)),
            "Original key at frame 1 still exists",
        )
        self.assertFalse(
            cmds.keyframe(self.cube, attribute="translateX", query=True, time=(10, 10)),
            "Original key at frame 10 still exists",
        )

    def test_move_keys_to_frame_align_auto_keys_before(self):
        """Verify align='auto' uses 'end' when keys are before the target frame.

        setUp creates keys at frames 1 and 10 on translateX.
        Target frame 20 is well past the key range midpoint (5.5),
        so auto should resolve to 'end' — the last key (10) lands on frame 20.
        """
        AnimUtils.move_keys_to_frame(objects=[self.cube], frame=20, align="auto")
        # Auto resolves to 'end' → last key (was 10) should now be at 20
        keys_at_20 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(20, 20),
            valueChange=True,
        )
        self.assertTrue(keys_at_20, "Last key was not moved to frame 20")
        self.assertAlmostEqual(keys_at_20[0], 10.0, places=3)

        # First key (was 1) should now be at 11 (offset = 20 - 10 = +10)
        keys_at_11 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(11, 11),
            valueChange=True,
        )
        self.assertTrue(keys_at_11, "First key was not moved to frame 11")

    def test_move_keys_to_frame_align_auto_keys_after(self):
        """Verify align='auto' uses 'start' when keys are after the target frame.

        We set up keys at frames 50 and 60. Target frame is 20, which is
        before the midpoint (55), so auto should resolve to 'start' — the
        first key (50) lands on frame 20.
        """
        # Clear ALL existing keys and create new ones far ahead
        cmds.cutKey(self.cube, clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=50, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=60, value=10)

        AnimUtils.move_keys_to_frame(objects=[self.cube], frame=20, align="auto")
        # Auto resolves to 'start' → first key (was 50) should now be at 20
        keys_at_20 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(20, 20),
            valueChange=True,
        )
        self.assertTrue(keys_at_20, "First key was not moved to frame 20")
        self.assertAlmostEqual(keys_at_20[0], 0.0, places=3)

        # Last key (was 60) should now be at 30 (offset = 20 - 50 = -30)
        keys_at_30 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(30, 30),
            valueChange=True,
        )
        self.assertTrue(keys_at_30, "Last key was not moved to frame 30")

    def test_move_keys_to_frame_align_start_default(self):
        """Verify explicit align='start' moves the first key to the target frame."""
        AnimUtils.move_keys_to_frame(objects=[self.cube], frame=20, align="start")
        # First key (was 1) should now be at 20
        keys_at_20 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(20, 20),
            valueChange=True,
        )
        self.assertTrue(keys_at_20, "First key was not moved to frame 20")
        self.assertAlmostEqual(keys_at_20[0], 0.0, places=3)

        # Last key (was 10) should now be at 29 (offset = 20 - 1 = +19)
        keys_at_29 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(29, 29),
            valueChange=True,
        )
        self.assertTrue(keys_at_29, "Last key was not moved to frame 29")

    def test_move_keys_to_frame_range_move_passes_neighbor_key(self):
        """A range move must travel past out-of-range neighbor keys.

        Keys at 1, 10, 20 on translateX; moving range (1, 10) by +15
        (align='start' to frame 16) must land the moved keys at 16 and 25 —
        without option='over' the move clamps at the unmoved key at 20.
        """
        cmds.setKeyframe(self.cube, attribute="translateX", time=20, value=20)
        result = AnimUtils.move_keys_to_frame(
            objects=[self.cube], frame=16, time_range=(1, 10), align="start"
        )
        self.assertTrue(result)
        times = sorted(
            cmds.keyframe(
                self.cube, attribute="translateX", query=True, timeChange=True
            )
        )
        self.assertEqual(times, [16.0, 20.0, 25.0])

    def test_move_keys_to_frame_ignores_driven_keys(self):
        """move_keys_to_frame must not shift set-driven-key driver values."""
        driver = cmds.spaceLocator(name="test_sdk_driver")[0]
        for driver_value, value in ((0, 0), (10, 5)):
            cmds.setDrivenKeyframe(
                f"{self.cube}.translateZ",
                currentDriver=f"{driver}.translateX",
                driverValue=driver_value,
                value=value,
            )
        uu_curves = cmds.ls(
            cmds.listConnections(
                f"{self.cube}.translateZ", source=True, destination=False
            )
            or [],
            type=("animCurveUU", "animCurveUL", "animCurveUA", "animCurveUT"),
        )
        self.assertTrue(uu_curves)
        driver_values_before = cmds.keyframe(uu_curves[0], query=True, timeChange=True)

        AnimUtils.move_keys_to_frame(objects=[self.cube], frame=20, align="start")

        self.assertEqual(
            cmds.keyframe(uu_curves[0], query=True, timeChange=True),
            driver_values_before,
        )
        # The time curves did move (first key 1 → 20)
        tx_times = sorted(
            cmds.keyframe(
                self.cube, attribute="translateX", query=True, timeChange=True
            )
        )
        self.assertEqual(tx_times, [20.0, 29.0])
        cmds.delete(driver)

    def test_delete_keys(self):
        """Test deleting keys."""
        AnimUtils.delete_keys([self.cube], "translateX", time=1)
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertNotIn(1.0, keys)
        self.assertIn(10.0, keys)

    def test_select_keys(self):
        """Test selecting keys."""
        cmds.selectKey(clear=True)
        count = AnimUtils.select_keys([self.cube], time=1)
        self.assertGreater(count, 0)
        selected = cmds.keyframe(query=True, selected=True)
        self.assertTrue(len(selected) > 0)

    def test_parse_time_range(self):
        """Test time range parsing."""
        self.assertEqual(AnimUtils.parse_time_range(10), (10, 10))
        self.assertEqual(AnimUtils.parse_time_range((1, 10)), (1, 10))
        self.assertIsNone(AnimUtils.parse_time_range("all"))

        # Test recursive list
        res = AnimUtils.parse_time_range("before|after")
        self.assertIsInstance(res, list)
        self.assertEqual(len(res), 2)

    # =========================================================================
    # Key Manipulation (Advanced)
    # =========================================================================

    def test_optimize_keys(self):
        """Test optimizing keys (removing redundant ones)."""
        # Create redundant flat keys: 0, 0, 0
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)

        result = AnimUtils.optimize_keys([self.cube])
        self.assertGreater(len(result), 0)
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        self.assertNotIn(5.0, keys)

    def test_optimize_keys_keeps_a_callers_refresh_suspension(self):
        """The scene exporter suspends the viewport for its whole run and calls
        ``optimize_keys`` inside it; a raw ``refresh(suspend=False)`` at the end
        of the optimize resumed the viewport for the rest of the export. Inside
        an outer ``suspended_refresh`` the optimize must not resume it."""
        from mayatk.core_utils._core_utils import CoreUtils

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        for t, v in ((1, 0.0), (5, 0.0), (10, 0.0)):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        with CoreUtils.suspended_refresh():
            with patch("maya.cmds.refresh", wraps=cmds.refresh) as spy:
                AnimUtils.optimize_keys([self.cube], quiet=True)
        resumed = [c for c in spy.call_args_list if c.kwargs.get("suspend") is False]
        self.assertEqual(resumed, [], "the optimize resumed the caller's viewport")

    def test_optimize_keys_counts_keys_only_for_stats(self):
        """The before/after key totals exist for ``stats`` alone, and were
        counted on every call -- ``keyframeCount`` per curve, which walks the
        curve's keys, over the scene exporter's dense fitted curves -- to be
        thrown away when no ``stats`` dict was asked for. Asked for, they are
        read off the curves' own counts."""
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        for t, v in ((1, 0.0), (5, 0.0), (10, 0.0), (20, 3.0)):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        with patch("maya.cmds.keyframe", wraps=cmds.keyframe) as spy:
            AnimUtils.optimize_keys([self.cube], quiet=True)
        counted = [c for c in spy.call_args_list if c.kwargs.get("keyframeCount")]
        self.assertEqual(counted, [], "keys counted with no stats to report")

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        for t, v in ((1, 0.0), (5, 0.0), (10, 0.0), (20, 3.0)):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        curves = AnimUtils.objects_to_curves([self.cube])
        before = sum(cmds.keyframe(c, query=True, keyframeCount=True) for c in curves)
        stats = {}
        survivors = AnimUtils.optimize_keys([self.cube], quiet=True, stats=stats)
        self.assertEqual(stats["keys_before"], before)
        self.assertEqual(
            stats["keys_after"],
            sum(cmds.keyframe(c, query=True, keyframeCount=True) for c in survivors),
        )
        self.assertLess(stats["keys_after"], stats["keys_before"])

    def _bake_reduce_fixture(self, attr, amp):
        """Per-frame bake: 3 sine waves (0-120), a hold (120-160), a ramp
        (160-200).  Returns the curve and the per-frame values."""
        cmds.cutKey(self.cube, attribute=attr, clear=True)
        values = {}
        for t in range(0, 201):
            if t <= 120:
                v = amp * math.sin(t * (2 * math.pi / 40.0))
            elif t <= 160:
                v = 0.0
            else:
                v = amp * (t - 160) / 40.0
            cmds.setKeyframe(self.cube, attribute=attr, time=t, value=v)
            values[t] = v
        curve = cmds.listConnections(f"{self.cube}.{attr}", type="animCurve")[0]
        return curve, values

    def test_optimize_keys_extremes_keeps_extrema_and_refits_tangents(self):
        """value_tolerance=-1 is the extremes mode: endpoints, peaks, valleys
        and hold boundaries survive, plus the few samples the refit would
        otherwise miss by more than 1% of the curve's amplitude; the tweens
        are replaced by fixed tangents fitted to the baked motion.  Checked
        on a linear and an angular curve (tangent units differ per curve
        type)."""
        tx, tx_vals = self._bake_reduce_fixture("translateY", 10.0)
        rx, rx_vals = self._bake_reduce_fixture("rotateX", 90.0)

        stats = {}
        AnimUtils.optimize_keys(
            [self.cube], value_tolerance=-1, recursive=False, quiet=True, stats=stats
        )

        expected = [0, 10, 30, 50, 70, 90, 110, 120, 160, 200]
        kept_total = 0
        for curve in (tx, rx):
            kept = cmds.keyframe(curve, q=True, timeChange=True)
            kept_total += len(kept)
            # Every extremum and hold boundary survives; the refinement adds
            # at most a handful beside them (a sine needs ~2% -> 1%).
            self.assertTrue(set(expected) <= set(kept), f"{curve}: {kept}")
            self.assertLessEqual(len(kept), 2 * len(expected), f"{curve}: {kept}")
            self.assertNotIn(
                "auto", cmds.keyTangent(curve, q=True, outTangentType=True)
            )
            self.assertNotIn("auto", cmds.keyTangent(curve, q=True, inTangentType=True))
            self.assertFalse(cmds.keyTangent(curve, q=True, weightedTangents=True)[0])
            # The hold faces stay exactly flat and the key is broken there.
            self.assertEqual(
                cmds.keyTangent(curve, q=True, time=(120, 120), outAngle=True)[0], 0.0
            )
            self.assertEqual(
                cmds.keyTangent(curve, q=True, time=(160, 160), inAngle=True)[0], 0.0
            )
            self.assertFalse(
                cmds.keyTangent(curve, q=True, time=(160, 160), lock=True)[0]
            )
            # Peaks are unified.
            self.assertTrue(cmds.keyTangent(curve, q=True, time=(30, 30), lock=True)[0])

        for attr, vals, amp in (
            ("translateY", tx_vals, 10.0),
            ("rotateX", rx_vals, 90.0),
        ):
            worst = max(
                abs(cmds.getAttr(f"{self.cube}.{attr}", time=t) - v)
                for t, v in vals.items()
            )
            # The refinement bound: 1% of the curve's own peak-to-peak span
            # (the fixture's ``amp`` is the sine's half-amplitude).
            span = max(vals.values()) - min(vals.values())
            self.assertLessEqual(
                worst, 0.01 * span + 1e-6, f"{attr} drifted {worst} from the bake"
            )
            hold = max(
                abs(cmds.getAttr(f"{self.cube}.{attr}", time=t))
                for t in range(120, 161)
            )
            self.assertLess(hold, 1e-6, f"{attr} hold drifted by {hold}")

        self.assertEqual(stats["reduced"], 2)
        # setUp's 2-key translateX curve survives untouched (nothing to reduce).
        self.assertEqual(stats["keys_after"], kept_total + 2)
        self.assertEqual(stats["reduce_keys_removed"], 2 * 201 - kept_total)
        self.assertLessEqual(stats["reduce_max_error"], 0.01 * 180.0 + 1e-6)

    def test_optimize_keys_extremes_leaves_stepped_curves_to_the_flat_pass(self):
        """A stepped curve has no tween to refit: extremes mode routes it through
        the ordinary flat-key pass, so every frame still evaluates the same."""
        cmds.cutKey(self.cube, attribute="visibility", clear=True)
        pattern = [1, 1, 1, 0, 0, 0, 1, 1, 1, 0]
        for t, v in enumerate(pattern):
            cmds.setKeyframe(
                self.cube,
                attribute="visibility",
                time=t,
                value=v,
                outTangentType="step",
                inTangentType="stepnext",
            )
        curve = cmds.listConnections(f"{self.cube}.visibility", type="animCurve")[0]

        AnimUtils.optimize_keys(
            [self.cube],
            value_tolerance=-1,
            simplify_keys=True,
            recursive=False,
            quiet=True,
        )

        self.assertIn("step", cmds.keyTangent(curve, q=True, outTangentType=True))
        for t, v in enumerate(pattern):
            self.assertEqual(cmds.getAttr(f"{self.cube}.visibility", time=t), v)
        self.assertLess(cmds.keyframe(curve, q=True, keyframeCount=True), len(pattern))

    def test_reduce_to_extremes_driven_and_time_valued_curves(self):
        """A driven curve answers to the float flags and stores its tangent x
        per driver unit (Maya still applies the frames->seconds conversion);
        a time-valued curve evaluates to an MTime.  Both used to be missed or
        crash: the driven curve came back with 28 units of drift, the TT one
        raised on ``abs(MTime)``."""
        amp = 5.0
        wave = lambda t: amp * math.sin(t * math.pi / 20)  # noqa: E731
        for d in range(0, 41):
            cmds.setDrivenKeyframe(
                f"{self.sphere}.translateY",
                cd=f"{self.sphere}.translateX",
                dv=d,
                v=wave(d),
            )
        driven = cmds.listConnections(f"{self.sphere}.translateY", type="animCurve")[0]
        self.assertEqual(cmds.nodeType(driven), "animCurveUL")
        cmds.addAttr(self.sphere, ln="tt", at="time", k=True)
        for t in range(0, 11):
            cmds.setKeyframe(self.sphere, attribute="tt", time=t, value=wave(t))
        tt = cmds.listConnections(f"{self.sphere}.tt", type="animCurve")[0]
        self.assertEqual(cmds.nodeType(tt), "animCurveTT")

        stats = {}
        reduced = AnimUtils.reduce_to_extremes(
            [self.sphere], recursive=False, quiet=True, stats=stats
        )

        self.assertIn(driven, reduced)
        self.assertIn(tt, reduced)
        self.assertEqual(
            cmds.keyframe(driven, q=True, floatChange=True), [0.0, 10.0, 30.0, 40.0]
        )
        worst = max(
            abs(cmds.keyframe(driven, q=True, eval=True, float=(d, d))[0] - wave(d))
            for d in range(0, 41)
        )
        self.assertLess(worst, 0.03 * amp, f"driven curve drifted {worst}")
        self.assertEqual(cmds.keyframe(tt, q=True, keyframeCount=True), 2)
        self.assertLess(stats["reduce_max_error"], 0.03 * amp)

    def test_simplify_curve(self):
        """Test curve simplification."""
        # Create dense keys
        for i in range(1, 11):
            cmds.setKeyframe(self.cube, attribute="translateZ", time=i, value=i)

        AnimUtils.simplify_curve([self.cube], value_tolerance=0.1)
        keys = cmds.keyframe(self.cube, attribute="translateZ", query=True)
        # Should have fewer keys than 10, likely just start and end for a straight line
        self.assertLess(len(keys), 10)

    def _ramp(self, attr, first=0, last=20):
        """A straight linear ramp on *attr*; every middle key is redundant."""
        for f in range(first, last + 1):
            cmds.setKeyframe(self.cube, attribute=attr, time=f, value=float(f))
        cmds.keyTangent(self.cube, at=[attr], itt="linear", ott="linear")
        return cmds.listConnections(
            f"{self.cube}.{attr}", type="animCurve", s=True, d=False
        )[0]

    def _key_times(self, attr):
        return cmds.keyframe(f"{self.cube}.{attr}", query=True, timeChange=True) or []

    def test_simplify_curve_scopes_to_the_curves_it_is_given(self):
        """A sibling attribute's curve is untouched."""
        crv = self._ramp("translateZ")
        self._ramp("rotateZ")

        AnimUtils.simplify_curve([crv])

        self.assertEqual(len(self._key_times("translateZ")), 2)
        self.assertEqual(len(self._key_times("rotateZ")), 21)

    def test_simplify_curve_time_range_keeps_the_window_ends(self):
        """Only keys strictly inside (5, 12) go; both ends and the outside stay."""
        crv = self._ramp("translateZ")

        AnimUtils.simplify_curve([crv], time_range=(5, 12))

        self.assertEqual(
            self._key_times("translateZ"),
            [0.0, 1.0, 2.0, 3.0, 4.0, 5.0] + [float(f) for f in range(12, 21)],
        )

    def test_simplify_curve_selected_only_follows_the_key_selection(self):
        """The Graph Editor selection bounds the reduction, ends included."""
        crv = self._ramp("translateZ")
        cmds.selectKey(clear=True)
        cmds.selectKey(crv, add=True, time=tuple((t, t) for t in range(5, 13)))

        AnimUtils.simplify_curve([crv], selected_only=True)

        self.assertEqual(
            self._key_times("translateZ"),
            [0.0, 1.0, 2.0, 3.0, 4.0, 5.0] + [float(f) for f in range(12, 21)],
        )

    def _hold(self, attr, times, value=1.0):
        """A run of keys all holding one value — the interiors are redundant."""
        for f in times:
            cmds.setKeyframe(self.cube, attribute=attr, time=f, value=value)
        return cmds.listConnections(
            f"{self.cube}.{attr}", type="animCurve", s=True, d=False
        )[0]

    def test_flat_keys_scoped_to_a_time_window(self):
        """Every in-scope interior goes; only the RUN's own boundaries stand.

        The window's edges are removable like any other interior: a key whose
        neighbors hold the same value cannot move the curve by leaving, so
        keeping it would just preserve a useless key.
        """
        crv = self._hold("translateZ", [0, 10, 20, 30, 40, 50])

        AnimUtils.get_redundant_flat_keys(
            [crv], remove=True, time_range=(10, 30), value_tolerance=1e-4
        )

        self.assertEqual(self._key_times("translateZ"), [0.0, 40.0, 50.0])

    def test_flat_keys_scoped_to_the_key_selection(self):
        crv = self._hold("translateZ", [0, 10, 20, 30, 40, 50])
        cmds.selectKey(crv, replace=True, time=tuple((t, t) for t in (20, 30, 40)))

        AnimUtils.get_redundant_flat_keys(
            [crv], remove=True, selected_only=True, value_tolerance=1e-4
        )

        self.assertEqual(self._key_times("translateZ"), [0.0, 10.0, 50.0])

    def test_flat_keys_removed_are_named_to_on_delete(self):
        """What the shot system releases its claims on, as ``simplify_curve``
        names its own; a look that removes nothing names nothing."""
        crv = self._hold("translateZ", [0, 10, 20, 30, 40, 50])
        scope = {"time_range": (10, 30), "value_tolerance": 1e-4}
        gone = []

        def on_delete(curve, frames):
            gone.append((str(curve), list(frames)))

        AnimUtils.get_redundant_flat_keys([crv], on_delete=on_delete, **scope)
        self.assertEqual(gone, [])
        AnimUtils.get_redundant_flat_keys(
            [crv], remove=True, on_delete=on_delete, **scope
        )
        self.assertEqual(gone, [(crv, [10.0, 20.0, 30.0])])

    def test_flat_keys_scoped_does_not_move_the_curve(self):
        crv = self._hold("translateZ", [0, 10, 20, 30, 40, 50])
        frames = list(range(0, 51, 5))
        before = [cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0] for f in frames]

        AnimUtils.get_redundant_flat_keys(
            [crv], remove=True, time_range=(10, 30), value_tolerance=1e-4
        )

        after = [cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0] for f in frames]
        for f, b, a in zip(frames, before, after):
            self.assertAlmostEqual(b, a, places=6, msg=f"frame {f} moved")

    def test_flat_keys_scoped_leaves_the_tangents_outside_alone(self):
        """A scoped pass must not re-type tangents the user did not reach.

        Only the two keys left FACING a vanished run may change; the unscoped
        pass freezes every auto tangent on the curve, which here would reach
        the shaped keys on either side of the hold.
        """
        for f, v in ((0, 0.0), (10, 5.0), (20, 9.0), (30, 9.0), (40, 9.0), (50, 2.0)):
            cmds.setKeyframe(self.cube, attribute="translateZ", time=f, value=v)
        crv = cmds.listConnections(
            f"{self.cube}.translateZ", type="animCurve", s=True, d=False
        )[0]
        cmds.keyTangent(crv, edit=True, itt="auto", ott="auto")
        before = {
            t: (i, o)
            for t, i, o in zip(
                cmds.keyframe(crv, q=True, timeChange=True) or [],
                cmds.keyTangent(crv, q=True, itt=True) or [],
                cmds.keyTangent(crv, q=True, ott=True) or [],
            )
        }

        AnimUtils.get_redundant_flat_keys(
            [crv], remove=True, time_range=(20, 40), value_tolerance=1e-4
        )

        after = {
            t: (i, o)
            for t, i, o in zip(
                cmds.keyframe(crv, q=True, timeChange=True) or [],
                cmds.keyTangent(crv, q=True, itt=True) or [],
                cmds.keyTangent(crv, q=True, ott=True) or [],
            )
        }
        self.assertEqual(self._key_times("translateZ"), [0.0, 10.0, 20.0, 40.0, 50.0])
        for t in (0.0, 10.0, 50.0):  # never faced the removed run
            self.assertEqual(after[t], before[t], f"tangents moved at {t}")

    def test_flat_keys_unscoped_still_strips_every_interior(self):
        crv = self._hold("translateZ", [0, 10, 20, 30, 40, 50])

        AnimUtils.get_redundant_flat_keys([crv], remove=True, value_tolerance=1e-4)

        self.assertEqual(self._key_times("translateZ"), [0.0, 50.0])

    def test_remove_intermediate_keys_attributes_narrows_without_the_channel_box(self):
        """An explicit attribute scope strips only that channel."""
        self._ramp("translateZ")
        self._ramp("rotateZ")

        AnimUtils.remove_intermediate_keys([self.cube], attributes=["translateZ"])

        self.assertEqual(len(self._key_times("translateZ")), 2)
        self.assertEqual(len(self._key_times("rotateZ")), 21)

    def test_remove_intermediate_keys_unscoped_still_strips_every_attribute(self):
        """No attributes and no Channel Box highlight — the old behavior."""
        self._ramp("translateZ")
        self._ramp("rotateZ")

        AnimUtils.remove_intermediate_keys([self.cube])

        self.assertEqual(len(self._key_times("translateZ")), 2)
        self.assertEqual(len(self._key_times("rotateZ")), 2)

    def test_adjust_key_spacing(self):
        """Test adjusting key spacing."""
        # Keys at 1 and 10. Add spacing of 5.
        AnimUtils.adjust_key_spacing([self.cube], spacing=5, time=5, relative=False)
        # Key at 10 should move to 15
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertIn(15.0, keys)
        self.assertNotIn(10.0, keys)

    def test_adjust_key_spacing_collision_aborts(self):
        """Collision prevention aborts the entire operation when a destination
        frame would land on an existing unmoved key.

        Setup: keys at 1 and 10 on translateX.
        Moving keys >= frame 0 by -2 would push key at 1 to -1 (clamped to 0)
        but more importantly key at 10 to 8.  That's fine — no collision
        expected there.
        Instead, create a collision scenario: add a key at frame 3, then
        shift keys >= 5 by -8, which would move key at 10 to 2, and key at 3
        is stationary (it's below the adjusted_time), so 10->2 doesn't collide
        with 3 (dest 2 != 3).
        Better approach: keys at 1, 5, 10.  Shift keys >= 2 by -5.
        Key at 5 → 0, key at 10 → 5.  But key at 1 is stationary and dest 0 ≠ 1.
        Key at 10 → 5 — but 5 is being moved too (it's in keys_to_move), so it's
        not stationary.  Need a stationary key at the destination.

        Simplest: keys at 1, 5, 10.  Shift keys >= 6 by -5.
        Only key at 10 moves (10 → 5).  Key at 5 is stationary.  Collision!
        """
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        # Now keys at 1, 5, 10
        AnimUtils.adjust_key_spacing(
            [self.cube],
            spacing=-5,
            time=6,
            relative=False,
            prevent_collisions=True,
        )
        # Key at 10 should NOT have moved because collision with 5
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertIn(10.0, keys, "Key at 10 should remain — collision aborted move")
        self.assertIn(5.0, keys, "Key at 5 should remain — stationary")

    def test_adjust_key_spacing_collision_disabled(self):
        """When prevent_collisions=False, keys are moved even if they collide.

        Same setup as collision_aborts test: keys at 1, 5, 10.
        Shift keys >= 6 by -5.  Key 10 → 5.  Without collision prevention,
        the move is attempted (may overwrite or fail silently).
        """
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        # Keys at 1, 5, 10
        AnimUtils.adjust_key_spacing(
            [self.cube],
            spacing=-5,
            time=6,
            relative=False,
            prevent_collisions=False,
        )
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        # Key at 10 should have been attempted to move (may or may not succeed
        # depending on Maya's handling, but it should NOT be at 10 anymore)
        # The key at 5 may be overwritten.  Just verify 10 is gone — that means
        # the move was attempted rather than aborted.
        self.assertNotIn(10.0, keys, "Key at 10 should have been moved (no abort)")

    def test_adjust_key_spacing_no_collision_proceeds(self):
        """Normal positive spacing with no collision proceeds correctly.

        Keys at 1 and 10.  Shift keys >= 5 by +3.
        Key at 10 → 13.  Key at 1 is stationary but dest 13 ≠ 1.  No collision.
        """
        AnimUtils.adjust_key_spacing(
            [self.cube],
            spacing=3,
            time=5,
            relative=False,
            prevent_collisions=True,
        )
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertIn(13.0, keys, "Key at 10 should move to 13")
        self.assertNotIn(10.0, keys, "Key at 10 should no longer exist")
        self.assertIn(1.0, keys, "Key at 1 should be unaffected")

    def test_adjust_key_spacing_leaves_driven_keys_untouched(self):
        """adjust_key_spacing must ignore unitless (set-driven-key) curves.

        A driven curve's "key times" are driver float values. Left in the
        curve set they pollute the collision pre-flight — here driver values
        5 and 10 fake a 10→5 collision that aborts the legitimate time-curve
        move — and any spacing shift would corrupt the driven mapping.
        """
        driver = cmds.spaceLocator(name="test_sdk_driver")[0]
        for driver_value, value in ((5, 0), (10, 5)):
            cmds.setDrivenKeyframe(
                f"{self.cube}.translateZ",
                currentDriver=f"{driver}.translateX",
                driverValue=driver_value,
                value=value,
            )
        uu_curves = cmds.ls(
            cmds.listConnections(
                f"{self.cube}.translateZ", source=True, destination=False
            )
            or [],
            type=("animCurveUU", "animCurveUL", "animCurveUA", "animCurveUT"),
        )
        self.assertTrue(uu_curves)
        driver_values_before = cmds.keyframe(uu_curves[0], query=True, timeChange=True)

        AnimUtils.adjust_key_spacing([self.cube], spacing=-5, time=6, relative=False)

        # The time-curve move proceeded (key 10 → 5)
        tx_times = sorted(
            cmds.keyframe(
                self.cube, attribute="translateX", query=True, timeChange=True
            )
        )
        self.assertEqual(tx_times, [1.0, 5.0])
        # Driver float values untouched
        self.assertEqual(
            cmds.keyframe(uu_curves[0], query=True, timeChange=True),
            driver_values_before,
        )
        cmds.delete(driver)

    def test_step_keys_ignores_driven_keys(self):
        """step_keys must not touch unitless (set-driven-key) curve tangents.

        Whole-curve keyTangent edits DO apply to driven curves — stepping
        one changes the rig's driven-key interpolation.
        """
        driver = cmds.spaceLocator(name="test_sdk_driver")[0]
        for driver_value, value in ((5, 0), (10, 5)):
            cmds.setDrivenKeyframe(
                f"{self.cube}.translateZ",
                currentDriver=f"{driver}.translateX",
                driverValue=driver_value,
                value=value,
            )
        uu_curves = cmds.ls(
            cmds.listConnections(
                f"{self.cube}.translateZ", source=True, destination=False
            )
            or [],
            type=("animCurveUU", "animCurveUL", "animCurveUA", "animCurveUT"),
        )
        self.assertTrue(uu_curves)

        AnimUtils.step_keys(objects=[self.cube], tangent="both")

        self.assertNotIn(
            "step",
            cmds.keyTangent(uu_curves[0], query=True, outTangentType=True),
        )
        # The time curves DID step
        tx_tangents = cmds.keyTangent(
            self.cube, attribute="translateX", query=True, outTangentType=True
        )
        self.assertTrue(tx_tangents)
        self.assertTrue(all(t == "step" for t in tx_tangents))
        cmds.delete(driver)

    def test_add_intermediate_keys(self):
        """Test adding intermediate keys."""
        AnimUtils.add_intermediate_keys([self.cube], time_range=(1, 10), percent=50)
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        # Should have more than just 1 and 10
        self.assertGreater(len(keys), 2)

    def test_remove_intermediate_keys(self):
        """Test removing intermediate keys."""
        # Add some intermediate keys
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)

        AnimUtils.remove_intermediate_keys([self.cube])
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertEqual(len(keys), 2)  # Only start and end
        self.assertIn(1.0, keys)
        self.assertIn(10.0, keys)

    def _tx_key_pairs(self):
        """Return sorted (time, value) pairs for the cube's translateX keys."""
        times = cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        pairs = []
        for t in sorted(set(times)):
            v = cmds.keyframe(
                self.cube,
                attribute="translateX",
                query=True,
                time=(t, t),
                valueChange=True,
            )[0]
            pairs.append((round(t, 3), round(v, 3)))
        return pairs

    def test_invert_keys_auto_mirrors_in_place(self):
        """Auto mode (time=None) reverses the animation within its own key
        range — a move, not a copy dropped at the playhead.

        Regression: with the playhead inside the key range, auto mode used to
        place a reversed copy at the current time, garbling the originals.
        """
        cmds.setKeyframe(self.cube, attribute="translateX", time=4, value=3)
        cmds.select(self.cube)
        cmds.currentTime(1)  # playhead inside the key range

        AnimUtils.invert_keys(mode="horizontal")

        self.assertEqual(
            self._tx_key_pairs(),
            [(1.0, 10.0), (7.0, 3.0), (10.0, 0.0)],
            "Auto invert should mirror keys in place (range preserved, timing reversed)",
        )

    def test_invert_keys_explicit_time_places_copy(self):
        """An explicit absolute time places a reversed copy there, keeping the originals."""
        cmds.select(self.cube)
        AnimUtils.invert_keys(time=20, relative=False, mode="horizontal")
        self.assertEqual(
            self._tx_key_pairs(),
            [(1.0, 0.0), (10.0, 10.0), (20.0, 10.0), (29.0, 0.0)],
        )

    def test_invert_keys_relative_time_offsets_from_last_key(self):
        """Relative time offsets the reversed copy from the last key (0 = ping-pong)."""
        cmds.select(self.cube)
        AnimUtils.invert_keys(time=0, relative=True, mode="horizontal")
        self.assertEqual(
            self._tx_key_pairs(),
            [(1.0, 0.0), (10.0, 10.0), (19.0, 0.0)],
        )

    def test_invert_keys_delete_original(self):
        """delete_original removes the source keys, leaving only the reversed copy."""
        cmds.select(self.cube)
        AnimUtils.invert_keys(
            time=20, relative=False, mode="horizontal", delete_original=True
        )
        self.assertEqual(self._tx_key_pairs(), [(20.0, 10.0), (29.0, 0.0)])

    def test_invert_keys_vertical_flips_values_in_place(self):
        """Vertical mode flips values about the pivot without moving keys."""
        cmds.select(self.cube)
        AnimUtils.invert_keys(mode="vertical", value_pivot=0.0)
        self.assertEqual(self._tx_key_pairs(), [(1.0, 0.0), (10.0, -10.0)])

    def test_invert_keys_explicit_objects_argument(self):
        """Objects can be passed explicitly instead of relying on the selection."""
        cmds.select(clear=True)
        AnimUtils.invert_keys(self.cube, time=20, relative=False, mode="horizontal")
        self.assertEqual(
            self._tx_key_pairs(),
            [(1.0, 0.0), (10.0, 10.0), (20.0, 10.0), (29.0, 0.0)],
        )

    def _tx_tangent_types(self):
        """Return per-key (in, out) tangent types for the cube's translateX."""
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        times = sorted(cmds.keyframe(curve, q=True, timeChange=True) or [])
        return [
            (
                cmds.keyTangent(curve, q=True, time=(t, t), inTangentType=True)[0],
                cmds.keyTangent(curve, q=True, time=(t, t), outTangentType=True)[0],
            )
            for t in times
        ]

    def _sample_tx(self, frames):
        """Evaluate the cube's translateX at each frame."""
        values = []
        for f in frames:
            cmds.currentTime(f)
            values.append(round(cmds.getAttr(f"{self.cube}.translateX"), 3))
        return values

    def test_invert_keys_preserves_step_tangents(self):
        """A stepped hold survives a horizontal invert as a mirrored hold.

        Regression: only tangent *angles* were carried across, so every key
        came back "fixed" — the holds became smooth ramps.  A hold is stored
        on the OUT tangent of the key that precedes the segment, so mirroring
        has to migrate it to the neighbor as its opposite (step <-> stepnext),
        not swap it onto the in side (which Maya rejects/ignores).
        """
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        cmds.keyTangent(curve, edit=True, outTangentType="step")

        frames = list(range(1, 11))
        before = self._sample_tx(frames)
        self.assertEqual(before, [0, 0, 0, 0, 5, 5, 5, 5, 5, 10], "fixture sanity")

        cmds.select(self.cube)
        AnimUtils.invert_keys(mode="horizontal")

        self.assertEqual(self._tx_key_pairs(), [(1.0, 10.0), (6.0, 5.0), (10.0, 0.0)])
        self.assertEqual(
            [out for _, out in self._tx_tangent_types()],
            ["stepnext", "stepnext", "auto"],
            "Holds must migrate to the key that now precedes each segment",
        )
        # The whole point: the mirrored curve plays the original backwards.
        self.assertEqual(self._sample_tx(frames), before[::-1])

    def test_invert_keys_preserves_stepnext_tangents(self):
        """A stepnext hold mirrors back into a plain step hold."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        cmds.keyTangent(curve, edit=True, outTangentType="stepnext")

        frames = list(range(1, 11))
        before = self._sample_tx(frames)

        cmds.select(self.cube)
        AnimUtils.invert_keys(mode="horizontal")

        self.assertEqual(
            [out for _, out in self._tx_tangent_types()][:2], ["step", "step"]
        )
        self.assertEqual(self._sample_tx(frames), before[::-1])

    def test_invert_keys_vertical_keeps_step_tangents_in_place(self):
        """A value-only flip leaves holds on the key they were authored on."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        cmds.keyTangent(curve, edit=True, outTangentType="step")

        frames = list(range(1, 11))
        before = self._sample_tx(frames)

        cmds.select(self.cube)
        AnimUtils.invert_keys(mode="vertical", value_pivot=0.0)

        self.assertEqual(
            [out for _, out in self._tx_tangent_types()], ["step", "step", "step"]
        )
        self.assertEqual(self._sample_tx(frames), [-v for v in before])

    def test_invert_keys_both_mirrors_steps_and_values(self):
        """Mode "both" reverses the timing (migrating holds) and flips values."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        cmds.keyTangent(curve, edit=True, outTangentType="step")

        frames = list(range(1, 11))
        before = self._sample_tx(frames)

        cmds.select(self.cube)
        AnimUtils.invert_keys(mode="both", value_pivot=0.0)

        self.assertEqual(
            [out for _, out in self._tx_tangent_types()][:2], ["stepnext", "stepnext"]
        )
        self.assertEqual(self._sample_tx(frames), [-v for v in before[::-1]])

    def test_invert_keys_keeps_self_computing_tangent_types(self):
        """Auto/flat/linear keys stay their own type instead of going "fixed"."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        cmds.keyTangent(
            curve, edit=True, inTangentType="linear", outTangentType="linear"
        )

        cmds.select(self.cube)
        AnimUtils.invert_keys(mode="horizontal")

        self.assertEqual(
            self._tx_tangent_types(),
            [("linear", "linear")] * 3,
            "A linear curve must not be frozen into fixed tangents by inverting",
        )

    def test_invert_keys_copy_carries_step_tangents(self):
        """The reversed *copy* path mirrors tangents the same way."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        curve = cmds.keyframe(self.cube, attribute="translateX", q=True, name=True)[0]
        cmds.keyTangent(curve, edit=True, outTangentType="step")

        cmds.select(self.cube)
        AnimUtils.invert_keys(time=20, relative=False, mode="horizontal")

        self.assertEqual(
            self._tx_tangent_types(),
            [
                ("auto", "step"),  # originals untouched
                ("auto", "step"),
                ("auto", "step"),
                ("flat", "stepnext"),  # reversed copy at 20/25/29
                ("flat", "stepnext"),
                ("flat", "auto"),
            ],
        )
        self.assertEqual(self._sample_tx([20, 22, 25, 27, 29]), [10, 5, 5, 0, 0])

    def test_align_selected_keyframes(self):
        """Test aligning selected keyframes."""

        cmds.select(str(self.cube))
        cmds.selectKey(str(self.cube), attribute="translateX", time=(1, 1))
        cmds.selectKey(str(self.cube), attribute="translateY", time=(10, 10), add=True)
        sel = cmds.keyframe(q=True, selected=True) or []
        self.assertTrue(
            sel,
            "selectKey did not register a selection — Maya/mayapy regression",
        )

        AnimUtils.align_selected_keyframes(target_frame=5)

        tx_val = cmds.keyframe(
            str(self.cube),
            attribute="translateX",
            query=True,
            time=(5, 5),
            valueChange=True,
        )
        ty_val = cmds.keyframe(
            str(self.cube),
            attribute="translateY",
            query=True,
            time=(5, 5),
            valueChange=True,
        )
        self.assertTrue(tx_val or ty_val)

    # -- a key Align / Invert lands on is REPLACED, and reported -------------

    def _tx_curve(self, obj=None):
        """The anim curve keying *obj*'s (default: the cube's) translateX."""
        return cmds.keyframe(
            obj or self.cube, attribute="translateX", query=True, name=True
        )[0]

    def _select_tx_keys(self, *times, obj=None):
        """Select exactly these translateX keys in the Graph Editor sense."""
        cmds.selectKey(clear=True)
        for t in times:
            cmds.selectKey(self._tx_curve(obj), time=(t, t), add=True)

    @staticmethod
    def _keyed_tx(name, pairs):
        """``(object, its translateX curve)`` for a new cube keyed at *pairs*."""
        obj = cmds.polyCube(name=name)[0]
        for t, v in pairs:
            cmds.setKeyframe(obj, attribute="translateX", time=t, value=v)
        return obj, cmds.keyframe(obj, attribute="translateX", query=True, name=True)[0]

    def test_align_selected_keyframes_replaces_the_key_it_lands_on(self):
        """A selected key moved onto an unselected one REPLACES it, as the
        Graph Editor's drag, ``setKeyframe`` and blendertk's twin do.

        Regression: ``keyframe -option over`` does not replace a key on its
        destination -- it stacks the mover a hair beside it, so two keys
        shared one frame (measured 2026-10-05: times ``[4.99999983, 5.0,
        10.0]``), and anything holding the frame matched both.
        """
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=7)
        cmds.select(self.cube)
        self._select_tx_keys(1)

        AnimUtils.align_selected_keyframes([self.cube], target_frame=5)

        self.assertEqual(self._tx_key_pairs(), [(5.0, 0.0), (10.0, 10.0)])
        self.assertEqual(
            cmds.keyframe(self._tx_curve(), query=True, keyframeCount=True), 2
        )

    def test_align_selected_keyframes_reports_the_key_it_replaced(self):
        """``on_replace(curve, frames)`` names the keys a moved key replaced:
        what a caller holding something on them (the shot system's claims)
        releases. Mirror of blendertk's ``align_selected_keyframes``."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=7)
        cmds.select(self.cube)
        self._select_tx_keys(1)
        replaced = []

        AnimUtils.align_selected_keyframes(
            [self.cube],
            target_frame=5,
            on_replace=lambda crv, frames: replaced.append((crv, list(frames))),
        )

        self.assertEqual(replaced, [(self._tx_curve(), [5.0])])

    def test_invert_keys_reports_the_unselected_key_a_mirrored_one_replaced(self):
        """With a Graph Editor selection only the selected keys mirror; one
        landing on an unselected key overwrites it, and ``on_replace`` names
        that key's frame. A key the mirror moves itself is never reported."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=3, value=1)
        cmds.setKeyframe(self.cube, attribute="translateX", time=8, value=5)
        cmds.select(self.cube)
        self._select_tx_keys(1, 3, 10)  # over [1, 10]: 3 lands on the unselected 8
        replaced = []

        AnimUtils.invert_keys(
            mode="horizontal",
            on_replace=lambda crv, frames: replaced.append((crv, list(frames))),
        )

        self.assertEqual(self._tx_key_pairs(), [(1.0, 10.0), (8.0, 1.0), (10.0, 0.0)])
        self.assertEqual(replaced, [(self._tx_curve(), [8.0])])

    def test_invert_keys_copy_reports_the_kept_keys_it_lands_on(self):
        """A reversed COPY landing on a key the edit keeps overwrites it, and
        is reported; a key its own copy lands on is re-keyed, not replaced."""
        cmds.select(self.cube)
        cmds.selectKey(clear=True)
        replaced = {}

        def on_replace(crv, frames):
            replaced.setdefault(crv, []).extend(frames)

        # t' = 11 - t: the copy of 1 lands on 10, the copy of 10 on 1.
        AnimUtils.invert_keys(
            time=1, relative=False, mode="horizontal", on_replace=on_replace
        )
        self.assertEqual(self._tx_key_pairs(), [(1.0, 10.0), (10.0, 0.0)])
        self.assertEqual(sorted(replaced.get(self._tx_curve(), [])), [1.0, 10.0])

        replaced.clear()
        # t' = 20 - t: 10 is its own copy, and 1's lands on the empty 19.
        AnimUtils.invert_keys(
            time=0, relative=True, mode="horizontal", on_replace=on_replace
        )
        self.assertEqual(replaced, {})

    def test_invert_keys_leaves_the_key_clipboard_alone(self):
        """The mirror deletes the sources it moved off with ``cutKey -clear``:
        a bare ``cutKey`` put them on the animation clipboard, over the keys
        the user had copied, so their next paste brought back the cut key."""
        cmds.setKeyframe(self.sphere, attribute="translateZ", time=1, value=42)
        cmds.copyKey(self.sphere, attribute="translateZ", time=(1, 1))
        cmds.setKeyframe(self.cube, attribute="translateX", time=4, value=3)
        cmds.select(self.cube)
        cmds.selectKey(clear=True)

        AnimUtils.invert_keys(mode="horizontal")  # 4 mirrors to 7: its source is cut

        cmds.pasteKey(self.sphere, attribute="translateY", time=(5, 5))
        self.assertEqual(
            cmds.keyframe(
                self.sphere, attribute="translateY", query=True, valueChange=True
            ),
            [42.0],
        )

    def test_align_releases_the_shot_claims_of_the_key_it_replaces(self):
        """End to end with the consumer: ``ShotStore.release_replaced`` handed
        as ``on_replace`` -- a claimed key at 20 that Align overwrites leaves
        no claim. Left on the frame, a behavior's claim passed to the key that
        landed there and the next Build deleted that animator key (tentacle's
        Animation > Align Keys, BACKLOG 2026-10-04)."""
        store = mtk.ShotStore()
        led = store.edit_ledger
        obj, crv = self._keyed_tx("claims_align", [(10, 1.0), (20, 2.0), (30, 3.0)])
        led.record_authored(crv, 20.0, 0, "show", obj)
        led.record_step(crv, 20.0, "auto", "auto")
        cmds.select(obj)
        self._select_tx_keys(10, obj=obj)

        AnimUtils.align_selected_keyframes(
            [obj], target_frame=20, on_replace=store.release_replaced([obj])
        )

        self.assertEqual(
            sorted(cmds.keyframe(crv, query=True, timeChange=True)), [20.0, 30.0]
        )
        self.assertFalse(
            led.owns_any(crv, 20.0) or led.owns_step(crv, 20.0), led.to_dict()
        )

    def test_invert_releases_the_shot_claims_of_the_key_it_replaces(self):
        """The Invert half of the above: a mirrored key landing on the
        unselected, claimed key at 20 takes its claim with it."""
        store = mtk.ShotStore()
        led = store.edit_ledger
        obj, crv = self._keyed_tx(
            "claims_invert", [(10, 1.0), (15, 5.0), (20, 2.0), (25, 4.0)]
        )
        led.record_authored(crv, 20.0, 0, "show", obj)
        cmds.select(obj)
        self._select_tx_keys(10, 15, 25, obj=obj)  # over [10, 25]: 15 lands on 20

        AnimUtils.invert_keys(
            mode="horizontal", on_replace=store.release_replaced([obj])
        )

        self.assertEqual(
            sorted(cmds.keyframe(crv, query=True, timeChange=True)), [10.0, 20.0, 25.0]
        )
        self.assertFalse(led.owns_any(crv, 20.0), led.to_dict())

    # -- a key Align / Invert MOVES is reported, and its claims ride along ----

    def test_align_selected_keyframes_reports_the_keys_it_moves(self):
        """``on_move(curve, pairs)`` names each key the block moved, ``(old,
        new)`` per anim curve. Mirror of blendertk's ``on_move``."""
        cmds.select(self.cube)
        self._select_tx_keys(10)
        moved = []

        AnimUtils.align_selected_keyframes(
            [self.cube],
            target_frame=5,
            on_move=lambda crv, pairs: moved.append((crv, list(pairs))),
        )

        self.assertEqual(moved, [(self._tx_curve(), [(10.0, 5.0)])])

    def test_invert_keys_reports_the_keys_it_moves(self):
        """In place every inverted key moves; a reversed copy that keeps its
        sources moves none of them."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=4, value=3)
        cmds.select(self.cube)
        cmds.selectKey(clear=True)
        moved = {}

        def on_move(crv, pairs):
            moved.setdefault(crv, []).extend(pairs)

        AnimUtils.invert_keys(mode="horizontal", on_move=on_move)
        self.assertEqual(
            sorted(moved[self._tx_curve()]), [(1.0, 10.0), (4.0, 7.0), (10.0, 1.0)]
        )

        moved.clear()
        AnimUtils.invert_keys(
            time=20, relative=False, mode="horizontal", on_move=on_move
        )
        self.assertEqual(moved, {})

    def test_invert_carries_the_claim_of_a_key_it_moves(self):
        """The in-place Invert of {10, 15, 25, 30} with a fade claimed at 15:
        the claim rides to 25 with its key (``ShotStore.remap_moved``). Left
        at 15 it passed to the animator key that arrived from 25, which the
        next Build deleted before keying the fade again beside its own key."""
        store = mtk.ShotStore()
        led = store.edit_ledger
        obj, crv = self._keyed_tx(
            "claims_moved", [(10, 1.0), (15, 2.0), (25, 3.0), (30, 4.0)]
        )
        led.record_authored(crv, 15.0, 0, "show", obj)
        cmds.select(obj)
        cmds.selectKey(clear=True)

        AnimUtils.invert_keys(
            mode="horizontal",
            on_replace=store.release_replaced([obj]),
            on_move=store.remap_moved([obj]),
        )

        self.assertEqual(led.authored(), [(crv, 25.0)])
        self.assertEqual(
            cmds.keyframe(crv, query=True, time=(25, 25), valueChange=True), [2.0]
        )

    def test_align_carries_the_claim_of_a_key_it_moves(self):
        store = mtk.ShotStore()
        led = store.edit_ledger
        obj, crv = self._keyed_tx("claims_aligned", [(10, 1.0), (30, 3.0)])
        led.record_authored(crv, 10.0, 0, "show", obj)
        cmds.select(obj)
        self._select_tx_keys(10, obj=obj)

        AnimUtils.align_selected_keyframes(
            [obj],
            target_frame=20,
            on_replace=store.release_replaced([obj]),
            on_move=store.remap_moved([obj]),
        )

        self.assertEqual(led.authored(), [(crv, 20.0)])

    def test_move_curve_keys_leaves_the_key_clipboard_alone(self):
        """The retime mover (``scale_keys``) cuts the keys it moves and its
        temporary anchor key with ``cutKey -clear``: a bare ``cutKey`` put them
        on the animation clipboard, over the keys the user had copied."""
        cmds.setKeyframe(self.sphere, attribute="translateZ", time=1, value=42)
        cmds.copyKey(self.sphere, attribute="translateZ", time=(1, 1))
        crv = self._tx_curve()

        AnimUtils.move_curve_keys(crv, [(10.0, 15.0)])

        self.assertEqual(
            sorted(cmds.keyframe(crv, query=True, timeChange=True)), [1.0, 15.0]
        )
        cmds.pasteKey(self.sphere, attribute="translateY", time=(5, 5))
        self.assertEqual(
            cmds.keyframe(
                self.sphere, attribute="translateY", query=True, valueChange=True
            ),
            [42.0],
        )

    # -- the other key edits that land a key on a keyed frame, or move keys --

    def test_paste_keys_reports_the_keys_it_replaces(self):
        """A pasted key on a key holding another value replaces it, and
        ``on_replace`` names that frame; pasting the value a key already holds
        only re-keys it (Ctrl+C / Ctrl+V in place)."""
        cmds.select(self.cube)
        self._select_tx_keys(10)
        data = AnimUtils.copy_keys([self.cube], mode="selected")
        replaced = []

        def on_replace(crv, frames):
            replaced.append((crv, list(frames)))

        AnimUtils.paste_keys(
            [self.cube], copied_data=data, target_time=1, on_replace=on_replace
        )
        self.assertEqual(self._tx_key_pairs(), [(1.0, 10.0), (10.0, 10.0)])
        self.assertEqual(replaced, [(self._tx_curve(), [1.0])])

        replaced.clear()
        AnimUtils.paste_keys(
            [self.cube], copied_data=data, target_time=10, on_replace=on_replace
        )
        self.assertEqual(replaced, [], "pasting the value a key holds re-keyed it")

    # -- Maya's key clipboard: what the Graph Editor copied ------------------

    def test_clear_key_selection_with_nothing_selected(self):
        """The bare ``selectKey -clear`` raises "Error retrieving default
        arguments" when no object AND no key is selected (measured 2026-10-07);
        with nothing selected there is nothing to clear."""
        cmds.select(clear=True)  # takes the key selection with it
        AnimUtils.clear_key_selection()
        cmds.selectKey(self._tx_curve(), time=(10, 10), add=True)
        AnimUtils.clear_key_selection()
        self.assertIsNone(cmds.keyframe(query=True, selected=True, name=True))

    def test_select_keys_with_nothing_selected(self):
        """It cleared through the bare form first, so it raised instead."""
        cmds.select(clear=True)
        self.assertEqual(AnimUtils.select_keys([self.cube], "translateX"), 2)

    def test_adjust_key_spacing_replaces_the_key_it_lands_on_and_reports(self):
        """With collisions allowed a moved key REPLACES the unmoved key it
        lands on (``option="over"`` stacked it beside), and both hooks hear it."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=5)
        cmds.selectKey(clear=True)
        replaced, moved = [], {}

        AnimUtils.adjust_key_spacing(
            [self.cube],
            spacing=-5,
            time=6,
            relative=False,
            prevent_collisions=False,
            on_replace=lambda crv, frames: replaced.append((crv, list(frames))),
            on_move=lambda crv, pairs: moved.setdefault(crv, []).extend(pairs),
        )

        self.assertEqual(self._tx_key_pairs(), [(1.0, 0.0), (5.0, 10.0)])
        self.assertEqual(replaced, [(self._tx_curve(), [5.0])])
        self.assertEqual(moved[self._tx_curve()], [(10.0, 5.0)])

    def test_adjust_key_spacing_keeps_the_claims_of_the_preserved_key(self):
        """``preserve_keys`` leaves the key at the adjustment point where it
        is (it is keyed back there), so its claims stay; with a negative
        amount the key that lands on that point is overwritten by the re-key,
        so its claims go."""
        store = mtk.ShotStore()
        led = store.edit_ledger
        obj, crv = self._keyed_tx(
            "claims_spacing", [(1, 0.0), (6, 3.0), (8, 7.0), (10, 10.0)]
        )
        led.record_authored(crv, 6.0, 0, "show", obj)
        led.record_authored(crv, 8.0, 0, "hide", obj)
        cmds.selectKey(clear=True)

        AnimUtils.adjust_key_spacing(
            [obj],
            spacing=-2,
            time=6,
            relative=False,
            preserve_keys=True,
            on_replace=store.release_replaced([obj]),
            on_move=store.remap_moved([obj]),
        )

        self.assertEqual(
            sorted(cmds.keyframe(crv, query=True, timeChange=True)),
            [1.0, 4.0, 6.0, 8.0],
        )
        self.assertEqual(led.authored(), [(crv, 6.0)], led.to_dict())

    def test_move_keys_to_frame_replaces_the_key_it_lands_on_and_reports(self):
        """A selected key moved onto an unselected one replaces it instead of
        stacking beside it, and both hooks hear it."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=7)
        cmds.select(self.cube)
        self._select_tx_keys(1)
        replaced, moved = [], []

        AnimUtils.move_keys_to_frame(
            [self.cube],
            frame=5,
            selected_keys_only=True,
            align="start",
            on_replace=lambda crv, frames: replaced.append((crv, list(frames))),
            on_move=lambda crv, pairs: moved.append((crv, list(pairs))),
        )

        self.assertEqual(self._tx_key_pairs(), [(5.0, 0.0), (10.0, 10.0)])
        self.assertEqual(replaced, [(self._tx_curve(), [5.0])])
        self.assertEqual(moved, [(self._tx_curve(), [(1.0, 5.0)])])

    def test_transfer_keyframes_reports_the_target_keys_it_replaces(self):
        """A transferred key replaces the target's key on its frame when the
        values differ; one already holding the value is only re-keyed."""
        cmds.setKeyframe(self.sphere, attribute="translateX", time=1, value=5)
        cmds.setKeyframe(self.sphere, attribute="translateX", time=10, value=10)
        cmds.selectKey(clear=True)
        target = self._tx_curve(self.sphere)
        replaced = []

        AnimUtils.transfer_keyframes(
            [self.cube, self.sphere],
            on_replace=lambda crv, frames: replaced.append((crv, list(frames))),
        )

        self.assertEqual(replaced, [(target, [1.0])])

    def test_set_visibility_keys_reports_the_key_it_replaces(self):
        """A visibility key set on a frame holding the other state replaces
        that key; one already holding the state is only re-keyed."""
        cmds.setKeyframe(self.cube, attribute="visibility", time=1, value=1)
        replaced = []

        def on_replace(crv, frames):
            replaced.append(list(frames))

        AnimUtils.set_visibility_keys(
            [self.cube], visible=False, when="start", on_replace=on_replace
        )
        self.assertEqual(replaced, [[1.0]])

        replaced.clear()
        AnimUtils.set_visibility_keys(
            [self.cube], visible=False, when="start", on_replace=on_replace
        )
        self.assertEqual(replaced, [])

    def test_snap_keys_to_frames_reports_the_keys_it_moves(self):
        """Every key snapped is reported; one whose target is taken stays
        where it is, and is not."""
        cmds.setKeyframe(self.cube, attribute="translateX", time=4.4, value=4)
        cmds.setKeyframe(self.cube, attribute="translateX", time=9.6, value=9)
        moved = []

        AnimUtils.snap_keys_to_frames(
            [self.cube],
            on_move=lambda crv, pairs: moved.append(
                (crv, sorted((round(old, 3), round(new, 3)) for old, new in pairs))
            ),
        )

        self.assertEqual(moved, [(self._tx_curve(), [(4.4, 4.0)])])

    # -- the retime mover (Scale Keys) and the delete edits report too --------

    @staticmethod
    def _curve_pairs(crv):
        times = cmds.keyframe(crv, query=True, timeChange=True) or []
        values = cmds.keyframe(crv, query=True, valueChange=True) or []
        return [(round(t, 4), round(v, 4)) for t, v in zip(times, values)]

    @staticmethod
    def _edit_log():
        """``(log, hooks)``: every on_replace / on_move / on_delete call, in
        order, its frames rounded (``None``: the whole curve went)."""
        log = []

        def frames_of(frames):
            if frames is None:
                return None
            return sorted(round(t, 4) for t in frames)

        hooks = {
            "on_replace": lambda c, f: log.append(("replace", c, frames_of(f))),
            "on_move": lambda c, p: log.append(
                ("move", c, sorted((round(o, 4), round(n, 4)) for o, n in p))
            ),
            "on_delete": lambda c, f: log.append(("delete", c, frames_of(f))),
        }
        return log, hooks

    def test_move_curve_keys_merge_replaces_the_key_it_lands_on(self):
        """With ``allow_merge`` (Scale Keys' snap) a moved key overwrites the
        key on its frame: ``on_replace`` names that frame, then ``on_move``
        the move -- what the shot system's claims follow."""
        _obj, crv = self._keyed_tx("mck_merge", [(0, 0), (10, 10), (20, 20)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils.move_curve_keys(crv, [(10.0, 20.0)], allow_merge=True, **hooks)

        self.assertEqual(self._curve_pairs(crv), [(0.0, 0.0), (20.0, 10.0)])
        self.assertEqual(log, [("replace", crv, [20.0]), ("move", crv, [(10.0, 20.0)])])

    def test_move_curve_keys_merge_of_two_movers_replaces_the_first(self):
        """Two moved keys merged onto one frame: the later overwrites the
        earlier, which is REPLACED -- reported at its source frame, where
        whatever is held on it still is -- and not moved."""
        _obj, crv = self._keyed_tx("mck_two", [(0, 0), (10, 10), (12, 12)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils.move_curve_keys(
            crv, [(10.0, 20.0), (12.0, 20.0)], allow_merge=True, **hooks
        )

        self.assertEqual(self._curve_pairs(crv), [(0.0, 0.0), (20.0, 12.0)])
        self.assertEqual(log, [("replace", crv, [10.0]), ("move", crv, [(12.0, 20.0)])])

    def test_move_curve_keys_replaces_an_unmoved_key_without_merge(self):
        """Without ``allow_merge`` a key the call does not move is still
        replaced when a mover lands on it -- it was nudged 0.001 past it, two
        keys on one frame (Scale Keys' Snap: None)."""
        _obj, crv = self._keyed_tx("mck_unmoved", [(0, 0), (10, 10), (20, 20)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils.move_curve_keys(crv, [(10.0, 20.0)], **hooks)

        self.assertEqual(self._curve_pairs(crv), [(0.0, 0.0), (20.0, 10.0)])
        self.assertEqual(log, [("replace", crv, [20.0]), ("move", crv, [(10.0, 20.0)])])

    def test_move_curve_keys_nudges_movers_apart_without_merge(self):
        """Without ``allow_merge`` two MOVED keys landing on one frame keep
        both: the second is nudged past the first, and reported where it
        landed."""
        _obj, crv = self._keyed_tx("mck_nudge", [(0, 0), (10, 10), (12, 12)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils.move_curve_keys(crv, [(10.0, 20.0), (12.0, 20.0)], **hooks)

        self.assertEqual(
            self._curve_pairs(crv), [(0.0, 0.0), (20.0, 10.0), (20.001, 12.0)]
        )
        self.assertEqual(log, [("move", crv, [(10.0, 20.0), (12.0, 20.001)])])

    def test_move_curve_keys_merge_keeps_the_mover_nearest_its_ideal(self):
        """With ``allow_merge`` and each move's ideal time given (a snapped
        scale: its exact scaled time), of movers landing together the one
        that moved least off its ideal stays, whatever the order."""
        _obj, crv = self._keyed_tx("mck_ideal", [(3, 3), (4, 4)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils.move_curve_keys(
            crv, [(3.0, 1.0, 0.9), (4.0, 1.0, 1.2)], allow_merge=True, **hooks
        )

        self.assertEqual(self._curve_pairs(crv), [(1.0, 3.0)])
        self.assertEqual(log, [("replace", crv, [4.0]), ("move", crv, [(3.0, 1.0)])])

    def test_shift_ranges_trades_two_ranges_of_one_curve(self):
        """Two ranges of one curve that trade places each land where their own
        offset sends them.  One range move after the other cut the key the
        first landed on, and the second then moved the first's keys again.
        Every hop is reported as it happens, so composing the reports takes
        each source frame to its own key's destination."""
        _obj, crv = self._keyed_tx("sr_trade", [(0, 0), (10, 10), (20, 20), (30, 30)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils._shift_ranges(
            [([crv], 20.0, (0, 10)), ([crv], -20.0, (20, 30))], **hooks
        )

        self.assertEqual(
            self._curve_pairs(crv),
            [(0.0, 20.0), (10.0, 30.0), (20.0, 0.0), (30.0, 10.0)],
        )
        where = {t: t for t in (0.0, 10.0, 20.0, 30.0)}  # source -> frame now
        for kind, c, pairs in log:
            self.assertEqual((kind, c), ("move", crv))
            step = dict(pairs)
            where = {src: step.get(now, now) for src, now in where.items()}
        self.assertEqual(where, {0.0: 20.0, 10.0: 30.0, 20.0: 0.0, 30.0: 10.0})

    def test_shift_ranges_lands_in_placement_order(self):
        """Where two ranges of one curve meet on a frame, the later-PLACED
        one's key replaces the earlier one's -- reported by ``on_replace``."""
        _obj, crv = self._keyed_tx("sr_seam", [(0, 0), (10, 10), (20, 5), (30, 15)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        # 20..30 placed first, on 0..10; 0..10 after it, on 10..20.
        AnimUtils._shift_ranges(
            [([crv], -20.0, (20, 30)), ([crv], 10.0, (0, 10))], **hooks
        )

        self.assertEqual(
            self._curve_pairs(crv), [(0.0, 5.0), (10.0, 0.0), (20.0, 10.0)]
        )
        self.assertEqual(
            [entry for entry in log if entry[0] == "replace"],
            [("replace", crv, [10.0])],
        )

    def test_shift_ranges_moves_a_curve_one_range_touches_straight(self):
        """A curve only one move touches is shifted in one hop, as
        ``_shift_curves`` shifts it -- a ``None`` range is every key."""
        _a, crv_a = self._keyed_tx("sr_one_a", [(0, 0), (10, 10)])
        _b, crv_b = self._keyed_tx("sr_one_b", [(0, 0), (10, 10)])
        log, hooks = self._edit_log()
        del hooks["on_delete"]

        AnimUtils._shift_ranges(
            [([crv_a], 5.0, (0, 10)), ([crv_b], -5.0, None)], **hooks
        )

        self.assertEqual(
            log,
            [
                ("move", crv_a, [(0.0, 5.0), (10.0, 15.0)]),
                ("move", crv_b, [(0.0, -5.0), (10.0, 5.0)]),
            ],
        )

    def test_delete_keys_reports_the_keys_it_deletes(self):
        """``on_delete(curve, frames)`` names every key a delete removed:
        what a caller holding something on them (the shot system's claims)
        releases. Mirror of blendertk's ``delete_keys``."""
        obj, crv = self._keyed_tx("del_keys", [(0, 0), (10, 10), (20, 20)])
        log, hooks = self._edit_log()

        AnimUtils.delete_keys(
            [obj], "translateX", time=(5, 15), on_delete=hooks["on_delete"]
        )

        self.assertEqual(self._curve_pairs(crv), [(0.0, 0.0), (20.0, 20.0)])
        self.assertEqual(log, [("delete", crv, [10.0])])

    def test_delete_keys_reports_the_keys_of_a_curve_it_empties(self):
        """A delete that takes every key deletes the curve with them, so its
        keys are read BEFORE the cut -- after it there is no curve to ask."""
        obj, crv = self._keyed_tx("del_all_keys", [(0, 0), (10, 10)])
        log, hooks = self._edit_log()

        AnimUtils.delete_keys([obj], "translateX", on_delete=hooks["on_delete"])

        self.assertFalse(cmds.keyframe(obj, attribute="translateX", query=True))
        self.assertEqual(log, [("delete", crv, [0.0, 10.0])])

    def test_remove_intermediate_keys_reports_the_keys_it_deletes(self):
        obj, crv = self._keyed_tx("thin_keys", [(0, 0), (10, 10), (20, 20)])
        log, hooks = self._edit_log()

        AnimUtils.remove_intermediate_keys([obj], on_delete=hooks["on_delete"])

        self.assertEqual(self._curve_pairs(crv), [(0.0, 0.0), (20.0, 20.0)])
        self.assertEqual(log, [("delete", crv, [10.0])])

    def test_remove_intermediate_keys_thins_each_curve_of_a_compound(self):
        """A compound attribute (``translate``) is thinned curve by curve:
        each child keeps its OWN first and last key, and each curve's removed
        keys are reported against it. The compound's overall range cut
        translateY's own ends -- every key, so the curve went -- and every
        frame was reported against translateX (measured 2026-10-16)."""
        obj, tx = self._keyed_tx("thin_compound", [(0, 0), (5, 5), (10, 10)])
        for t, v in ((2, 2), (5, 7), (8, 8)):
            cmds.setKeyframe(obj, attribute="translateY", time=t, value=v)
        ty = cmds.keyframe(obj, attribute="translateY", query=True, name=True)[0]
        log, hooks = self._edit_log()

        removed = AnimUtils.remove_intermediate_keys(
            [obj], attributes="translate", on_delete=hooks["on_delete"]
        )

        self.assertEqual(removed, 2)
        self.assertEqual(self._curve_pairs(tx), [(0.0, 0.0), (10.0, 10.0)])
        self.assertEqual(self._curve_pairs(ty), [(2.0, 2.0), (8.0, 8.0)])
        self.assertEqual(sorted(log), [("delete", tx, [5.0]), ("delete", ty, [5.0])])

    def test_simplify_curve_reports_the_keys_it_deletes(self):
        _obj, crv = self._keyed_tx("simplify_keys", [(0, 0), (10, 10), (20, 20)])
        cmds.keyTangent(crv, inTangentType="linear", outTangentType="linear")
        log, hooks = self._edit_log()

        AnimUtils.simplify_curve([crv], on_delete=hooks["on_delete"])

        self.assertEqual(self._curve_pairs(crv), [(0.0, 0.0), (20.0, 20.0)])
        self.assertEqual(log, [("delete", crv, [10.0])])

    def test_untie_keyframes_reports_the_bookends_it_deletes(self):
        AnimUtils.tie_keyframes([self.cube], padding=1)  # bookends at 0 and 11
        log, hooks = self._edit_log()

        AnimUtils.untie_keyframes([self.cube], on_delete=hooks["on_delete"])

        self.assertIn(("delete", self._tx_curve(), [0.0, 11.0]), log)

    def test_optimize_keys_reports_the_keys_and_curves_it_deletes(self):
        """A flat key the optimizer drops is named by its frame; a static
        curve it deletes outright by ``None`` -- the whole curve, every claim
        on it."""
        obj = cmds.polyCube(name="opt_keys")[0]
        for t, v in ((0, 1), (10, 1), (20, 1), (30, 5)):
            cmds.setKeyframe(obj, attribute="translateX", time=t, value=v)
        for t in (0, 10):  # held at its default: static, so deleted (lossless)
            cmds.setKeyframe(obj, attribute="translateY", time=t, value=0)
        tx = cmds.keyframe(obj, attribute="translateX", query=True, name=True)[0]
        ty = cmds.keyframe(obj, attribute="translateY", query=True, name=True)[0]
        log, hooks = self._edit_log()

        AnimUtils.optimize_keys(
            [obj], recursive=False, quiet=True, on_delete=hooks["on_delete"]
        )

        self.assertFalse(cmds.objExists(ty))
        self.assertIn(("delete", ty, None), log)
        self.assertIn(("delete", tx, [10.0]), log)

    def test_transfer_keyframes_reports_the_source_keys_its_optimize_deletes(self):
        """Bug: ``transfer_keyframes(optimize=True)`` dropped source keys
        without a word, so a claim held on one (the shot system's) outlived
        its key; blendertk's twin already took ``on_delete``.
        Fixed: 2026-10-10"""
        src, crv = self._keyed_tx("xfer_opt", [(0, 1), (10, 1), (20, 1), (30, 5)])
        log, hooks = self._edit_log()

        AnimUtils.transfer_keyframes(
            [src, self.sphere], optimize=True, on_delete=hooks["on_delete"]
        )

        self.assertIn(("delete", crv, [10.0]), log)

    def test_reduce_to_extremes_keeps_an_eased_move_between_sparse_keys(self):
        """A baked stretch followed by a move eased over 60 frames on two keys: the
        bake's tweens go and the eased move plays as it did. Its keys were read as
        samples of a straight line. Fixed: 2026-12-07."""
        obj = cmds.polyCube(name="extremes_mixed")[0]
        for f in range(1, 31):
            cmds.setKeyframe(obj, attribute="tx", t=f, v=5 * math.sin(f / 30 * math.pi))
        cmds.setKeyframe(obj, attribute="tx", t=90, v=40)
        for t in (30, 90):
            cmds.keyTangent(obj, attribute="tx", e=True, t=(t, t), itt="flat", ott="flat")
        curve = cmds.listConnections(f"{obj}.tx", type="animCurve")[0]

        def played():
            return [cmds.getAttr(f"{obj}.tx", t=t) for t in range(1, 91)]

        before, removed = played(), []
        AnimUtils.reduce_to_extremes([obj], max_error=0.01, quiet=True, on_delete=lambda c, t: removed.extend(t))
        self.assertLess(cmds.keyframe(curve, q=True, keyframeCount=True), 12)
        self.assertLess(max(abs(a - b) for a, b in zip(before, played())), 0.011)
        self.assertTrue(removed and all(t <= 30 for t in removed), removed)
        cmds.undo()
        self.assertEqual(cmds.keyframe(curve, q=True, keyframeCount=True), 31)

    def test_reduce_to_extremes_reports_the_tweens_it_removes(self):
        obj = cmds.polyCube(name="extremes_keys")[0]
        for t in range(21):
            value = float(t if t <= 10 else 20 - t)  # a peak at 10
            cmds.setKeyframe(obj, attribute="translateX", time=t, value=value)
        crv = cmds.keyframe(obj, attribute="translateX", query=True, name=True)[0]
        log, hooks = self._edit_log()

        AnimUtils.reduce_to_extremes(
            [obj], recursive=False, quiet=True, on_delete=hooks["on_delete"]
        )

        kept = cmds.keyframe(crv, query=True, timeChange=True)
        gone = [float(t) for t in range(21) if float(t) not in kept]
        self.assertTrue(gone, "the fixture should lose its tweens")
        self.assertEqual(log, [("delete", crv, gone)])

    def test_transfer_keyframes(self):
        """Test transferring keyframes."""
        AnimUtils.transfer_keyframes([self.cube, self.sphere])
        # Sphere should now have keys
        keys = cmds.keyframe(self.sphere, query=True)
        self.assertTrue(len(keys) > 0)

    def test_transfer_keyframes_relative_mixed_times(self):
        """Transfer keys in relative mode when attributes have different key times.

        Bug: transfer_keyframes used the global first keyframe time
        (keyframe_times[0]) for the relative offset calculation. If an
        attribute's first key didn't coincide with that global time, all
        of its keys were silently skipped.
        Fixed: 2026-03-02
        """
        # Set up source with staggered key times:
        # translateX keyed at 1 and 10, translateZ keyed at 5 and 10
        cmds.setKeyframe(self.cube, attribute="translateZ", time=5, value=3)
        cmds.setKeyframe(self.cube, attribute="translateZ", time=10, value=8)

        # Give target a starting translateZ so relative offset is nonzero
        cmds.setAttr(f"{self.sphere}.translateZ", 10)

        AnimUtils.transfer_keyframes(
            [self.cube, self.sphere], relative=True, transfer_tangents=False
        )

        # translateZ keys MUST exist on the target — the bug caused them
        # to be silently skipped because keyframe_times[0] was 1 (from
        # translateX) and translateZ had no key at time 1.
        tz_keys = cmds.keyframe(self.sphere, attribute="translateZ", query=True)
        self.assertTrue(
            len(tz_keys) > 0,
            "translateZ keys were not transferred — relative offset "
            "bug: attributes whose first key differs from the global "
            "earliest keyframe time are silently dropped.",
        )

        # Verify relative offset: at time 5 (first translateZ key on
        # source), the target should equal its initial value (10).
        tz_val = cmds.keyframe(
            self.sphere,
            attribute="translateZ",
            query=True,
            time=(5, 5),
            valueChange=True,
        )
        self.assertAlmostEqual(
            tz_val[0],
            10.0,
            places=4,
            msg="At the first key time the target should match its initial value.",
        )

    def test_insert_keyframe_gap(self):
        """Test inserting an exact gap using adjust_key_spacing with exact_gap=True.

        Keys at 1 and 10. Insert exact gap of 6 frames at frame 5.
        The first key after 5 is at 10. With exact_gap, it should move to 5+6=11.
        """
        cmds.currentTime(5)
        AnimUtils.adjust_key_spacing(
            [self.cube],
            spacing=6,
            time=None,  # Auto = current time = 5
            relative=False,
            exact_gap=True,
        )

        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertIn(11.0, keys)
        self.assertNotIn(10.0, keys)

    # =========================================================================
    # step_keys
    # =========================================================================

    def test_step_keys_all(self):
        """step_keys with keys=None steps every key on the object."""

        plug = f"{self.cube}.translateX"
        AnimUtils.step_keys(objects=[self.cube], keys=None, tangent="out")
        for t in (1, 10):
            ott = cmds.keyTangent(plug, q=True, time=(t, t), outTangentType=True)
            self.assertEqual(ott[0], "step", f"Out-tangent at {t} should be step")

    def test_step_keys_single_time_only_affects_that_key(self):
        """step_keys with keys=<float> must only step the key at that frame.

        Bug: stepping a single key used to affect the entire curve.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        # Ensure both keys start non-stepped
        cmds.keyTangent(plug, edit=True, outTangentType="auto")
        cmds.keyTangent(plug, edit=True, inTangentType="auto")

        # Step only the key at frame 1
        AnimUtils.step_keys(objects=[self.cube], keys=1, tangent="out")

        ott1 = cmds.keyTangent(plug, q=True, time=(1, 1), outTangentType=True)
        self.assertEqual(ott1[0], "step", "Key at 1 should be stepped")

        ott10 = cmds.keyTangent(plug, q=True, time=(10, 10), outTangentType=True)
        self.assertNotEqual(ott10[0], "step", "Key at 10 should remain unstepped")

    def test_step_keys_dict_specific_times(self):
        """step_keys with a dict of curve→times steps only those times."""

        plug = f"{self.cube}.translateX"
        curves = AnimUtils.objects_to_curves([self.cube])
        tx_curve = [c for c in curves if "translateX" in c][0]

        cmds.keyTangent(plug, edit=True, outTangentType="auto")

        AnimUtils.step_keys(keys={tx_curve: [1.0]}, tangent="out")

        ott1 = cmds.keyTangent(plug, q=True, time=(1, 1), outTangentType=True)
        self.assertEqual(ott1[0], "step")
        ott10 = cmds.keyTangent(plug, q=True, time=(10, 10), outTangentType=True)
        self.assertNotEqual(ott10[0], "step", "Frame 10 must NOT be stepped")

    def test_step_keys_out_only_does_not_affect_in(self):
        """tangent='out' sets only the out-tangent to step, preserving in-tangent type exactly.

        Bug: lock=False causes Maya to convert the preserved side's tangent
        type from 'auto' to 'fixed' when angle is restored.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        cmds.keyTangent(plug, edit=True, outTangentType="auto", inTangentType="auto")

        AnimUtils.step_keys(objects=[self.cube], keys=None, tangent="out")

        for t in (1, 10):
            ott = cmds.keyTangent(plug, q=True, time=(t, t), outTangentType=True)
            itt = cmds.keyTangent(plug, q=True, time=(t, t), inTangentType=True)
            self.assertEqual(ott[0], "step", f"Out-tangent at {t} should be step")
            self.assertEqual(
                itt[0],
                "auto",
                f"In-tangent at {t} should remain 'auto', got '{itt[0]}'",
            )

    def test_step_keys_in_only_does_not_affect_out(self):
        """tangent='in' sets only the in-tangent to stepnext, preserving out-tangent type exactly."""

        plug = f"{self.cube}.translateX"
        cmds.keyTangent(plug, edit=True, outTangentType="auto", inTangentType="auto")

        AnimUtils.step_keys(objects=[self.cube], keys=None, tangent="in")

        for t in (1, 10):
            itt = cmds.keyTangent(plug, q=True, time=(t, t), inTangentType=True)
            ott = cmds.keyTangent(plug, q=True, time=(t, t), outTangentType=True)
            self.assertEqual(
                itt[0], "stepnext", f"In-tangent at {t} should be stepnext"
            )
            self.assertEqual(
                ott[0],
                "auto",
                f"Out-tangent at {t} should remain 'auto', got '{ott[0]}'",
            )

    def test_step_keys_in_preserves_spline_out(self):
        """tangent='in' must not corrupt a 'spline' out-tangent to 'fixed'.

        Bug: restoring angle/weight on a non-fixed tangent silently
        converts the type to 'fixed', breaking auto-computation.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        cmds.keyTangent(
            plug, edit=True, outTangentType="spline", inTangentType="spline"
        )

        AnimUtils.step_keys(objects=[self.cube], keys=None, tangent="in")

        for t in (1, 10):
            ott = cmds.keyTangent(plug, q=True, time=(t, t), outTangentType=True)
            self.assertEqual(
                ott[0],
                "spline",
                f"Out-tangent at {t} should remain 'spline', got '{ott[0]}'",
            )

    def test_step_keys_both(self):
        """tangent='both' sets out to step and in to stepnext."""

        plug = f"{self.cube}.translateX"
        cmds.keyTangent(plug, edit=True, outTangentType="auto", inTangentType="auto")

        AnimUtils.step_keys(objects=[self.cube], keys=None, tangent="both")

        for t in (1, 10):
            ott = cmds.keyTangent(plug, q=True, time=(t, t), outTangentType=True)
            itt = cmds.keyTangent(plug, q=True, time=(t, t), inTangentType=True)
            self.assertEqual(ott[0], "step")
            self.assertEqual(itt[0], "stepnext")

    def test_step_keys_both_steps_predecessor(self):
        """tangent='both' on specific keys also steps the predecessor's out-tangent.

        Bug: inTangentType='stepnext' alone does NOT produce step interpolation.
        The predecessor key's outTangentType must be 'step' for the incoming
        segment to hold flat. Without this, the segment between an unmodified
        predecessor and the first selected key would interpolate smoothly.
        Fixed: 2026-03-01
        """

        plug = f"{self.cube}.translateX"
        # Reset all to auto
        cmds.keyTangent(plug, edit=True, outTangentType="auto", inTangentType="auto")

        # Get curve name and step only key at frame 10 with tangent="both"
        curves = cmds.keyframe(plug, q=True, name=True)
        curve = curves[0]
        all_times = cmds.keyframe(curve, q=True, timeChange=True)
        # Pick a key that is NOT the first key
        target_t = all_times[-1]  # last key
        prev_t = all_times[-2]  # predecessor

        AnimUtils.step_keys(keys={curve: [target_t]}, tangent="both")

        # Target key should have step/stepnext
        ott = cmds.keyTangent(
            plug, q=True, time=(target_t, target_t), outTangentType=True
        )
        itt = cmds.keyTangent(
            plug, q=True, time=(target_t, target_t), inTangentType=True
        )
        self.assertEqual(ott[0], "step")
        self.assertEqual(itt[0], "stepnext")

        # Predecessor key should have out=step (set by predecessor fix)
        ott_prev = cmds.keyTangent(
            plug, q=True, time=(prev_t, prev_t), outTangentType=True
        )
        self.assertEqual(ott_prev[0], "step", "Predecessor out-tangent should be step")

        # Predecessor's in-tangent should be preserved (NOT changed to step)
        itt_prev = cmds.keyTangent(
            plug, q=True, time=(prev_t, prev_t), inTangentType=True
        )
        self.assertNotEqual(
            itt_prev[0], "step", "Predecessor in-tangent should be preserved"
        )

        # Verify evaluated value at midpoint is stepped (holds predecessor's value)
        mid_t = (prev_t + target_t) / 2
        val = cmds.keyframe(
            plug, q=True, time=(mid_t, mid_t), eval=True, valueChange=True
        )
        prev_val = cmds.keyframe(plug, q=True, time=(prev_t, prev_t), valueChange=True)
        self.assertAlmostEqual(
            val[0],
            prev_val[0],
            places=3,
            msg="Segment between predecessor and target should be stepped (hold predecessor value)",
        )

    def test_step_tangent_as_in_tangent_is_invalid(self):
        """Verify that Maya rejects 'step' as an in-tangent type.

        ``cmds.setKeyframe(inTangentType="step")`` silently fails — Maya
        only accepts 'stepnext' for in-tangents.  The behaviors system
        was passing 'step' for both in and out tangent types, which
        produced warnings and left in-tangents unchanged.

        Bug: ``apply_behavior`` passed ``inTangentType="step"`` directly
        instead of using ``step_keys`` or ``"stepnext"``.
        Fixed: 2026-03-25
        """

        plug = f"{self.cube}.translateX"
        # Start with auto tangents so we have a known baseline
        cmds.keyTangent(plug, edit=True, inTangentType="auto", outTangentType="auto")

        # Attempt to set inTangentType="step" — this is what the bug did
        cmds.keyTangent(plug, edit=True, time=(1, 1), inTangentType="step")
        itt = cmds.keyTangent(plug, q=True, time=(1, 1), inTangentType=True)
        # Maya silently refuses — the in-tangent stays "auto", NOT "step"
        self.assertNotEqual(
            itt[0],
            "step",
            "'step' is not a valid in-tangent type; Maya should reject it",
        )

        # Correct usage: inTangentType="stepnext"
        cmds.keyTangent(plug, edit=True, time=(1, 1), inTangentType="stepnext")
        itt2 = cmds.keyTangent(plug, q=True, time=(1, 1), inTangentType=True)
        self.assertEqual(
            itt2[0], "stepnext", "stepnext should be accepted as valid in-tangent"
        )

    def test_apply_behavior_visibility_mirror_uses_stepnext(self):
        """Visibility mirror in apply_behavior must use stepnext for in-tangent.

        Bug: apply_behavior hardcoded inTangentType="step" on visibility
        mirror keys, producing Maya warnings and silently failing to set
        the tangent.
        Fixed: 2026-03-25
        """
        from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors

        # Add opacity attribute to trigger the visibility mirror path
        cmds.addAttr(self.cube, ln="opacity", at="float", min=0, max=1, dv=1, k=True)

        Behaviors.apply_behavior(str(self.cube), "show", start=1, end=30)

        vis_keys = cmds.keyframe(f"{self.cube}.visibility", q=True, timeChange=True)
        self.assertTrue(vis_keys, "Visibility should have keys from mirror")
        for t in vis_keys:
            ott = cmds.keyTangent(
                f"{self.cube}.visibility",
                q=True,
                time=(t, t),
                outTangentType=True,
            )
            itt = cmds.keyTangent(
                f"{self.cube}.visibility",
                q=True,
                time=(t, t),
                inTangentType=True,
            )
            self.assertEqual(ott[0], "step", f"Out-tangent at {t} should be 'step'")
            self.assertEqual(
                itt[0],
                "stepnext",
                f"In-tangent at {t} should be 'stepnext', not 'step'",
            )

    # =========================================================================
    # Special Features
    # =========================================================================

    def test_set_visibility_keys(self):
        """Test setting visibility keys."""
        AnimUtils.set_visibility_keys([self.cube], visible=False, when="start")
        vis = cmds.getAttr(self.cube + ".visibility", time=1)
        self.assertEqual(vis, 0)

    def test_insert_keys_reports_no_key_a_locked_curve_refused(self):
        """Bug (2026-12-25): Maya refuses without raising, so the key was
        reported, and the shot system claimed one that was never made."""
        loc = cmds.spaceLocator()[0]
        for t, v in ((1, 0.0), (20, 5.0)):
            cmds.setKeyframe(loc, attribute="translateX", time=t, value=v)
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        cmds.setAttr(f"{crv}.keyTimeValue", lock=True)
        types = cmds.keyTangent(crv, q=True, inTangentType=True)
        self.assertEqual(AnimUtils.insert_keys([loc], [10], report=True), [])
        self.assertEqual(cmds.keyframe(crv, q=True), [1.0, 20.0])
        self.assertEqual(cmds.keyTangent(crv, q=True, inTangentType=True), types)

    def test_a_redo_brings_an_inserted_keys_neighbor_back_as_it_was(self):
        """Bug (2026-12-26): Maya's redo of the insert lost the in angle of the
        key after it, where the curve goes on straight from there."""
        loc = cmds.spaceLocator()[0]
        for t, v, kind in ((1, 0.0, "flat"), (11, 1.0, "linear"), (42, 0.0, "linear")):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v, itt=kind, ott=kind)
        cmds.undoInfo(state=True)
        AnimUtils.insert_keys([loc], [2])

        def angles():
            got = cmds.keyTangent(loc, at="translateX", q=True, inAngle=True)
            return [round(a, 3) for a in got]

        inserted = angles()
        self.assertEqual(len(inserted), 4)
        cmds.undo()
        cmds.redo()
        self.assertEqual(angles(), inserted)

    def test_insert_keys_plants_nothing_inside_a_hold(self):
        """A hold has no shape to preserve, so no key is planted in one:
        neither on a flat plateau nor behind a stepped key.  Measured
        2026-09-07: 805 of 824 shot-bound samples on a production assembly
        sat on plateaus, and drew their objects as shot members."""
        loc = cmds.spaceLocator(name="ik_loc")[0]
        for t, v in ((0, 0.0), (10, 5.0), (30, 5.0), (40, 5.0), (60, 9.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        cmds.keyTangent(loc, at="translateX", e=True, itt="auto", ott="auto")
        added = AnimUtils.insert_keys([loc], [5, 20, 35, 50], report=True)
        self.assertEqual(
            [t for _c, t in added], [5.0, 50.0], "10..40 is a plateau: a hold"
        )
        stepped = cmds.spaceLocator(name="ik_step")[0]
        for t, v in ((0, 0.0), (20, 3.0)):
            cmds.setKeyframe(stepped, at="translateX", t=t, v=v)
        cmds.keyTangent(stepped, at="translateX", time=(0, 0), ott="step")
        self.assertEqual(
            AnimUtils.insert_keys([stepped], [10]), 0, "behind a step the curve holds"
        )

    def test_tie_and_untie_keyframes(self):
        """Test tie and untie keyframes."""
        # Tie keys (playback range 1-10, padding 1 -> 0 and 11)
        AnimUtils.tie_keyframes([self.cube], padding=1)
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertIn(0.0, keys)  # 1 - 1
        self.assertIn(11.0, keys)  # 10 + 1

        # Untie keys
        AnimUtils.untie_keyframes([self.cube])
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertNotIn(0.0, keys)
        self.assertNotIn(11.0, keys)

    def test_untie_preserves_shaped_equal_value_end_keys(self):
        """Untie must not delete a genuine end key that shares its neighbor's
        value but has shaped (sloped) tangents — e.g. an authored overshoot
        that returns to the same value.

        Bug: untie_keyframes flagged bookends by value equality alone, so a
        shaped end key was deleted and the curve's shape changed.
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=10)
        # Shape the final equal-value segment: sloped tangents on the end key
        # produce a dip/overshoot between frames 5 and 10.
        cmds.keyTangent(
            self.cube,
            attribute="translateX",
            time=(10, 10),
            inTangentType="fixed",
            outTangentType="fixed",
            inAngle=45,
            outAngle=45,
        )

        AnimUtils.untie_keyframes([self.cube])

        keys = cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        self.assertIn(10.0, keys, "untie_keyframes removed a genuine shaped end key")

    def test_untie_does_not_wipe_two_key_flat_curve(self):
        """A deliberate 2-key hold (both keys the same value) must survive
        untie_keyframes.

        Bug: both keys were flagged as tied, so untie deleted the entire
        curve — destroying the user's hold.
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=3)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=3)

        AnimUtils.untie_keyframes([self.cube])

        keys = cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        self.assertEqual(
            sorted(keys),
            [1.0, 10.0],
            "untie_keyframes destroyed an intentional 2-key hold",
        )

    def test_tie_untie_round_trip_inside_range(self):
        """Bookends inserted INSIDE the keyed range land on the curve slope,
        so their values don't match their neighbors — untie must still remove
        exactly those keys (via the metadata tie_keyframes records).
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        for t, v in [(1, 0), (10, 10), (20, 0)]:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        original = sorted(cmds.keyframe(self.cube, attribute="translateX", query=True))

        AnimUtils.tie_keyframes([self.cube], custom_range=(5, 15))
        keys_after_tie = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertIn(5.0, keys_after_tie)
        self.assertIn(15.0, keys_after_tie)

        AnimUtils.untie_keyframes([self.cube])

        keys = sorted(
            cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        )
        self.assertEqual(
            keys,
            original,
            f"tie/untie round trip did not restore original keys: {keys}",
        )

    def test_untie_heuristic_removes_legacy_bookends_without_metadata(self):
        """Curves tied before the metadata record existed carry no attr; the
        heuristic fallback must still remove plain flat bookend keys.
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        for t, v in [(1, 0), (2, 0), (9, 10), (10, 10)]:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)

        AnimUtils.untie_keyframes([self.cube])

        keys = sorted(
            cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        )
        self.assertEqual(
            keys,
            [2.0, 9.0],
            f"heuristic fallback failed to remove legacy bookends: {keys}",
        )

    def test_tie_bookend_on_existing_interior_key_survives_untie(self):
        """A bookend time that coincides with an EXISTING interior key must
        not be recorded as a tie — untie would otherwise delete the user's
        key.
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        for t, v in [(1, 0), (5, 3), (10, 10)]:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)

        AnimUtils.tie_keyframes([self.cube], custom_range=(5, 15))
        AnimUtils.untie_keyframes([self.cube])

        keys = sorted(
            cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        )
        self.assertIn(5.0, keys, "untie deleted a user key at the bookend time")
        value_at_5 = cmds.keyframe(
            self.cube,
            attribute="translateX",
            query=True,
            time=(5, 5),
            valueChange=True,
        )[0]
        self.assertAlmostEqual(value_at_5, 3.0, places=5)

    def test_tie_untie_stacked_bookends(self):
        """Two tie passes with different ranges stack bookends; a single
        untie must remove all of them, not just the outermost pair.
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=3, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=8, value=7)

        AnimUtils.tie_keyframes([self.cube])  # playback 1-10 -> bookends 1, 10
        AnimUtils.tie_keyframes([self.cube], padding=5)  # -> bookends -4, 15

        AnimUtils.untie_keyframes([self.cube])

        keys = sorted(
            cmds.keyframe(self.cube, attribute="translateX", query=True) or []
        )
        self.assertEqual(
            keys,
            [3.0, 8.0],
            f"untie left stacked bookends behind: {keys}",
        )

    def test_tie_keyframes_preserves_stepped_tangents(self):
        """Verify tie_keyframes preserves stepped tangent types on bookend keys.

        Bug: cmds.setKeyframe() creates new keys with the default tangent type
        (usually 'auto'), corrupting curves that are entirely stepped (e.g.
        visibility, boolean attributes). After the fix, fully-stepped curves
        have their bookend keys set back to 'step' (or 'stepnext').
        Fixed: 2026-02-24
        """

        # Create a visibility-style curve: entirely stepped
        cmds.cutKey(self.cube, attribute="visibility", clear=True)
        cmds.setKeyframe(self.cube, attribute="visibility", time=3, value=1)
        cmds.setKeyframe(self.cube, attribute="visibility", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="visibility", time=8, value=1)
        vis_curve = cmds.listConnections(
            str(self.cube) + ".visibility",
            type="animCurve",
            source=True,
            destination=False,
        )
        self.assertTrue(vis_curve, "No anim curve on visibility")
        vis_curve = vis_curve[0]
        cmds.keyTangent(vis_curve, outTangentType="step")

        # Verify baseline: all out-tangents are step
        out_before = cmds.keyTangent(vis_curve, q=True, outTangentType=True)
        self.assertTrue(
            all(t == "step" for t in out_before),
            f"Baseline not all-stepped: {out_before}",
        )

        # Tie keyframes (playback range 1-10 => bookend at 1 and 10)
        AnimUtils.tie_keyframes([self.cube])

        # After tying, ALL out-tangent types on the vis curve must still be step
        out_after = cmds.keyTangent(vis_curve, q=True, outTangentType=True)
        self.assertTrue(
            all(t == "step" for t in out_after),
            f"Stepped tangents corrupted after tie_keyframes: {out_after}",
        )

    def test_thin_baked_keys_at_extremes_unkeys_a_channel_that_never_moves(self):
        """The level's static pass runs before its reduction, as Optimize Keys at the
        level runs it: a baked channel that never moves off its default is unkeyed;
        one held elsewhere keeps its value (its curve, two keys).

        Bug: ``thin_baked_keys`` at ``"extremes"`` ran the reduction alone, so a still
        baked channel kept two keys (a transfer's "Bake to keys + optimize").
        Fixed: 2026-12-18
        """
        baked = cmds.polyCube(name="baked")[0]
        for t in range(1, 61):
            cmds.setKeyframe(baked, attribute="translateX", time=t, value=math.sin(t * 0.1) * 3.0)
            cmds.setKeyframe(baked, attribute="translateY", time=t, value=4.0)
            cmds.setKeyframe(baked, attribute="rotateZ", time=t, value=0.0)
        AnimUtils.thin_baked_keys(
            [baked], "extremes", {"animCurveTL": 0.01, "animCurveTA": 0.001, "animCurveTU": 0.001}
        )
        self.assertFalse(cmds.keyframe(f"{baked}.rotateZ", q=True, keyframeCount=True))
        self.assertEqual(cmds.keyframe(f"{baked}.translateY", q=True, keyframeCount=True), 2)
        self.assertAlmostEqual(cmds.getAttr(f"{baked}.translateY"), 4.0)
        self.assertLess(cmds.keyframe(f"{baked}.translateX", q=True, keyframeCount=True), 60)

    def test_optimize_keys_baked_only_leaves_an_authors_keys(self):
        """``baked_only``: what thins a bake leaves an author's keys as set.

        Bug: an import thinned every curve it landed, so hand-set keys came out
        moved, merged or dropped (a production module pulled into Blender: 75
        hand-set channels lost keys). The bake (a key per frame, its still
        frames dropped or not) is still thinned, by every pass.
        Fixed: 2026-12-14
        """
        authored = cmds.polyCube(name="authored")[0]
        for t, v in ((1, 0.0), (12, 0.0), (40, 0.0), (90, -6.5), (110, -3.0)):
            cmds.setKeyframe(authored, attribute="translateZ", time=t, value=v)
        for t in (1, 30):
            cmds.setKeyframe(authored, attribute="translateX", time=t, value=2.0)
        baked = cmds.polyCube(name="baked")[0]
        for t in range(1, 61):
            v = math.sin(t * 0.1) * 3.0 if t < 40 or t > 50 else 0.5
            cmds.setKeyframe(baked, attribute="translateX", time=t, value=v)
            cmds.setKeyframe(baked, attribute="translateY", time=t, value=4.0)

        def counts(node):
            return {
                attr: cmds.keyframe(f"{node}.{attr}", q=True, keyframeCount=True)
                for attr in ("translateX", "translateY", "translateZ")
            }

        before = counts(authored)
        for level in (-1, 0.001):  # extremes, then the flat and static passes
            AnimUtils.optimize_keys(
                [authored, baked], value_tolerance=level, baked_only=True, quiet=True
            )
            self.assertEqual(counts(authored), before, level)
        left = counts(baked)
        self.assertLessEqual(left["translateY"], 2)  # a held bake: its ends at most
        self.assertTrue(2 < left["translateX"] < 60, left)
        # reduce_to_extremes alone, too.
        for t in range(1, 61):
            cmds.setKeyframe(authored, attribute="translateY", time=t, value=t * 0.1)
        reduced = AnimUtils.reduce_to_extremes([authored], baked_only=True, quiet=True)
        self.assertEqual(counts(authored)["translateZ"], before["translateZ"])
        self.assertEqual(len(reduced), 1, reduced)

    def test_optimize_keys_preserves_stepped_keys_in_flat_segments(self):
        """Verify get_redundant_flat_keys removes interior flat keys and
        restores stepped tangent types on the remaining boundary keys.

        Bug: get_redundant_flat_keys either (a) refused to remove interior
        stepped keys, disabling cleanup entirely on stepped curves, or
        (b) removed them but let Maya auto-tangent change boundary keys
        from 'step' to 'auto'/'fixed', corrupting the curve.
        Fixed: 2026-02-25 (cleanup allowed, step_keys restores boundaries)
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Flat segment: all values 0.0, all keys stepped
        for t in [1, 3, 5, 7, 10]:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=0.0)
        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Set all keys to stepped
        cmds.keyTangent(curve, outTangentType="step")

        keys_before = cmds.keyframe(curve, q=True, timeChange=True)

        # Remove redundant flat keys
        AnimUtils.get_redundant_flat_keys([self.cube], remove=True)

        keys_after = cmds.keyframe(curve, q=True, timeChange=True)
        out_types = cmds.keyTangent(curve, q=True, outTangentType=True)

        # Interior keys should be removed (cleanup works)
        self.assertLess(
            len(keys_after),
            len(keys_before),
            f"No keys were removed — cleanup is broken. "
            f"Before: {keys_before}, After: {keys_after}",
        )

        # First and last boundary keys must remain
        self.assertIn(1.0, keys_after, "First boundary key removed")
        self.assertIn(10.0, keys_after, "Last boundary key removed")

        # Remaining boundary keys must retain stepped tangent type
        for t, ot in zip(keys_after, out_types):
            if t != keys_after[-1]:  # Last key's out-tangent doesn't matter
                self.assertEqual(
                    ot,
                    "step",
                    f"Boundary key at t={t} lost step tangent: {ot}",
                )

    def test_snap_keys_to_frames_preserves_stepped_tangents(self):
        """Verify snap_keys_to_frames preserves stepped tangent types.

        Bug: When fractional keys were snapped to whole frames, their tangent
        types could be corrupted — stepped tangents were replaced with
        auto/fixed, causing the character to float between poses instead
        of snapping.
        Fixed: 2026-02-25
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Keys at fractional times with stepped tangents
        for t, v in [(1.0, 0.0), (3.7, 5.0), (6.3, 5.0), (10.0, 10.0)]:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)
        cmds.keyTangent(curve, outTangentType="step")

        step_count_before = sum(
            1
            for ot in cmds.keyTangent(curve, q=True, outTangentType=True)
            if ot == "step"
        )

        AnimUtils.snap_keys_to_frames([self.cube])

        # All keys should be on whole frames
        keys_after = cmds.keyframe(curve, q=True, timeChange=True)
        for k in keys_after:
            self.assertEqual(k, round(k), f"Key at {k} not on whole frame")

        # All outTangents must still be stepped
        out_after = cmds.keyTangent(curve, q=True, outTangentType=True)
        step_count_after = sum(1 for ot in out_after if ot == "step")
        self.assertEqual(
            step_count_after,
            step_count_before,
            f"Stepped tangent count changed: {step_count_before} -> {step_count_after}. "
            f"Types after snap: {out_after}",
        )

    def test_tie_keyframes_preserves_partial_stepped_tangents(self):
        """Verify tie_keyframes does NOT convert non-stepped keys to stepped
        on curves with mixed tangent types.

        Bug: tie_keyframes used ``any()`` to detect stepped curves, then
        called step_keys on the ENTIRE curve — overwriting smooth/linear
        tangents with stepped. This corrupted animation on objects like
        S00A47_PIN_LOC that had a mix of stepped and smooth tangent types.
        Fixed: 2026-03-02
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create curve with most keys stepped, but first and last are auto
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        for t in range(2, 10):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=float(t))
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=10)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Set interior keys (2-9) to stepped, leave 1 and 10 as auto
        for t in range(2, 10):
            cmds.keyTangent(curve, time=(t, t), outTangentType="step")

        # Snapshot original tangent types before tie
        out_before = cmds.keyTangent(curve, q=True, outTangentType=True)
        times_before = cmds.keyframe(curve, q=True, timeChange=True)
        orig_tangents = dict(zip(times_before, out_before))

        # Tie keyframes — this adds bookend keys at playback range boundaries
        AnimUtils.tie_keyframes([self.cube])

        # After tying, the original non-stepped keys must retain their
        # tangent types. Only fully-stepped curves get bookend stepping.
        out_after = cmds.keyTangent(curve, q=True, outTangentType=True)
        times_after = cmds.keyframe(curve, q=True, timeChange=True)
        after_tangents = dict(zip(times_after, out_after))

        # Check original keys preserved their tangent types
        for t, orig_type in orig_tangents.items():
            if t in after_tangents:
                self.assertEqual(
                    after_tangents[t],
                    orig_type,
                    f"Tangent at t={t} changed from '{orig_type}' to "
                    f"'{after_tangents[t]}' — mixed tangents were corrupted",
                )

    def test_tie_keyframes_mixed_tangents_not_corrupted(self):
        """Verify tie_keyframes does not overwrite smooth tangents with stepped
        on an object that has both stepped visibility and smooth translate curves.

        Bug: S00A47_PIN_LOC had its animation tangents overwritten with stepped
        tangents during scene_exporter export. The cause was tie_keyframes
        detecting curves with ANY stepped key and then re-stepping ALL keys
        on those curves, including smooth translate/rotate animation.
        Fixed: 2026-03-02
        """

        cmds.cutKey(self.cube, clear=True)

        # Create smooth translate animation (auto tangents)
        cmds.setKeyframe(self.cube, attribute="translateX", time=2, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=9, value=3)

        # Create stepped visibility animation (like a toggle)
        cmds.setKeyframe(self.cube, attribute="visibility", time=2, value=1)
        cmds.setKeyframe(self.cube, attribute="visibility", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="visibility", time=9, value=1)

        vis_curve = (
            cmds.listConnections(
                f"{self.cube}.visibility", type="animCurve", source=True
            )
            or [None]
        )[0]
        tx_curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(vis_curve)
        self.assertIsNotNone(tx_curve)

        # Set visibility curve to fully stepped
        cmds.keyTangent(vis_curve, outTangentType="step")

        # Verify tx curve is NOT stepped
        tx_out_before = cmds.keyTangent(tx_curve, q=True, outTangentType=True)
        self.assertFalse(
            any(t == "step" for t in tx_out_before),
            f"translateX should not be stepped before tie: {tx_out_before}",
        )

        # Tie keyframes
        AnimUtils.tie_keyframes([self.cube])

        # After tying: visibility curve should still be fully stepped
        vis_out = cmds.keyTangent(vis_curve, q=True, outTangentType=True)
        self.assertTrue(
            all(t == "step" for t in vis_out),
            f"Visibility lost stepped tangents: {vis_out}",
        )

        # After tying: translateX curve must NOT be stepped
        tx_out_after = cmds.keyTangent(tx_curve, q=True, outTangentType=True)
        self.assertFalse(
            any(t == "step" for t in tx_out_after),
            f"translateX tangents were corrupted to stepped: {tx_out_after}",
        )

    def test_tie_keyframes_preserves_boundary_stepped_on_mixed_curve(self):
        """Verify tie_keyframes preserves stepped tangents on boundary keys
        when interior keys have smooth tangent types.

        Bug: A curve with stepped first/last keys (e.g. a hold-then-animate
        pattern) had those stepped tangents corrupted to fixed/auto by
        cmds.setKeyframe when bookend keys were inserted. The all() check
        skipped restoration because the curve wasn't fully stepped.
        Fixed: 2026-03-02
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create a curve: stepped bookend at start, smooth interior, stepped at end
        cmds.setKeyframe(self.cube, attribute="translateX", time=2, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=4, value=5)
        cmds.setKeyframe(self.cube, attribute="translateX", time=6, value=8)
        cmds.setKeyframe(self.cube, attribute="translateX", time=9, value=10)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Step only the first and last keys, leave interior as auto
        cmds.keyTangent(curve, time=(2, 2), outTangentType="step")
        cmds.keyTangent(curve, time=(9, 9), outTangentType="step")

        # Verify baseline: first and last are step, middle are not
        out_before = cmds.keyTangent(curve, q=True, outTangentType=True)
        cmds.keyframe(curve, q=True, timeChange=True)
        self.assertEqual(out_before[0], "step", "First key should be step")
        self.assertEqual(out_before[-1], "step", "Last key should be step")
        self.assertNotEqual(out_before[1], "step", "Interior key should not be step")

        # Tie keyframes (playback range 1-10)
        AnimUtils.tie_keyframes([self.cube])

        # After tying: original stepped boundary keys must still be stepped
        out_after = cmds.keyTangent(curve, q=True, outTangentType=True)
        times_after = cmds.keyframe(curve, q=True, timeChange=True)
        after_tangents = dict(zip(times_after, out_after))

        self.assertEqual(
            after_tangents.get(2.0),
            "step",
            f"First key at t=2 lost stepped tangent: {after_tangents}",
        )
        self.assertEqual(
            after_tangents.get(9.0),
            "step",
            f"Last key at t=9 lost stepped tangent: {after_tangents}",
        )

        # Interior keys must NOT be stepped
        for t in [4.0, 6.0]:
            self.assertNotEqual(
                after_tangents.get(t),
                "step",
                f"Interior key at t={t} was incorrectly stepped: {after_tangents}",
            )

    def test_tie_keyframes_preserves_auto_tangent_interpolation(self):
        """Verify tie_keyframes bookend keys don't corrupt auto tangent
        interpolation on boundary keys.

        Bug: cmds.setKeyframe recalculates auto tangents on neighbor keys
        when bookend keys are inserted, changing the curve's interpolation
        in the region before the last key. For example, a curve holding
        v=1.029 from frame 20438-28200 would drift to v=1.031 at frame
        26600 because the auto tangent on frame 20438 was recalculated.
        Fix converts boundary auto tangents to fixed tangent type to lock
        the original angle/weight.
        Fixed: 2026-03-05
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create a curve with auto tangent at boundary: animated segment
        # followed by a long flat hold.
        cmds.setKeyframe(self.cube, attribute="translateX", time=100, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=110, value=5)
        cmds.setKeyframe(self.cube, attribute="translateX", time=120, value=10)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Set the last key to auto tangent (the type that gets recalculated)
        cmds.keyTangent(curve, time=(120, 120), outTangentType="auto")

        # Add a distant flat hold key (simulating FBX tied animation)
        cmds.setKeyframe(self.cube, attribute="translateX", time=500, value=10)
        cmds.keyTangent(curve, time=(500, 500), inTangentType="flat")

        # Sample at midpoints before tie
        sample_frames = [115, 200, 300, 400]
        before_values = {
            f: cmds.getAttr(f"{self.cube}.translateX", time=f) for f in sample_frames
        }
        cmds.keyTangent(curve, q=True, time=(120, 120), outAngle=True)[0]

        # Tie keyframes with bookend OUTSIDE the range
        cmds.playbackOptions(minTime=0, maxTime=600)
        AnimUtils.tie_keyframes([self.cube])

        # Sample at same points after tie
        after_values = {
            f: cmds.getAttr(f"{self.cube}.translateX", time=f) for f in sample_frames
        }

        # No interpolation changes anywhere
        for f in sample_frames:
            self.assertAlmostEqual(
                before_values[f],
                after_values[f],
                places=6,
                msg=f"Interpolation changed at frame {f}: "
                f"{before_values[f]:.8f} -> {after_values[f]:.8f}",
            )

    def test_tie_keyframes_custom_range(self):
        """Verify tie_keyframes respects the custom_range parameter."""

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=15, value=10)

        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 20))

        keys = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, timeChange=True
        )
        self.assertIn(0.0, keys, "Bookend at custom start missing")
        self.assertIn(20.0, keys, "Bookend at custom end missing")

    def test_tie_keyframes_evaluates_correct_value(self):
        """Verify bookend keys are set to the evaluated curve value at the
        bookend frame, not just the nearest key's value.

        A curve from t=5 v=0 to t=15 v=10 should produce a bookend at t=0 with
        v=0 (the evaluation of the curve at t=0, which is the pre-infinity value).
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=15, value=10)

        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 20))

        vals = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, valueChange=True
        )
        keys = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, timeChange=True
        )
        kv = dict(zip(keys, vals))

        # Pre-infinity for constant (default) should give 0.0 at t=0
        self.assertAlmostEqual(
            kv[0.0], 0.0, places=3, msg=f"Bookend at t=0 has wrong value: {kv[0.0]}"
        )
        # Post-infinity for constant should give 10.0 at t=20
        self.assertAlmostEqual(
            kv[20.0], 10.0, places=3, msg=f"Bookend at t=20 has wrong value: {kv[20.0]}"
        )

    def test_tie_keyframes_idempotent(self):
        """Verify calling tie_keyframes twice doesn't produce duplicate keys
        or corrupt tangent types.
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=3, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=8, value=5)

        AnimUtils.tie_keyframes([self.cube])
        keys_first = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, timeChange=True
        )
        vals_first = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, valueChange=True
        )

        # Tie again — should not add duplicate keys or change values
        AnimUtils.tie_keyframes([self.cube])
        keys_second = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, timeChange=True
        )
        vals_second = cmds.keyframe(
            str(self.cube), attribute="translateX", q=True, valueChange=True
        )

        self.assertEqual(
            keys_first,
            keys_second,
            f"Key times changed on second tie: {keys_first} -> {keys_second}",
        )
        for v1, v2 in zip(vals_first, vals_second):
            self.assertAlmostEqual(
                v1,
                v2,
                places=6,
                msg=f"Values changed on second tie: {vals_first} -> {vals_second}",
            )

    def test_tie_keyframes_bookend_tangent_is_flat(self):
        """Verify non-stepped bookend keys have flat tangent types for clean holds."""

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=3, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=8, value=10)

        AnimUtils.tie_keyframes([self.cube])

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        keys = cmds.keyframe(curve, q=True, timeChange=True)
        out_types = cmds.keyTangent(curve, q=True, outTangentType=True)
        in_types = cmds.keyTangent(curve, q=True, inTangentType=True)
        kv = dict(zip(keys, zip(in_types, out_types)))

        # Bookend at start (t=1) should be flat
        self.assertEqual(
            kv[1.0][0], "flat", f"Start bookend in-tangent should be flat: {kv[1.0]}"
        )
        self.assertEqual(
            kv[1.0][1], "flat", f"Start bookend out-tangent should be flat: {kv[1.0]}"
        )

        # Bookend at end (t=10) should be flat
        self.assertEqual(
            kv[10.0][0], "flat", f"End bookend in-tangent should be flat: {kv[10.0]}"
        )
        self.assertEqual(
            kv[10.0][1], "flat", f"End bookend out-tangent should be flat: {kv[10.0]}"
        )

    def test_snap_keys_to_frames(self):
        """Test snapping keys to whole frame values."""
        # Add a key at fractional time
        cmds.setKeyframe(self.cube, attribute="translateX", time=5.5, value=5)

        count = AnimUtils.snap_keys_to_frames([self.cube])
        self.assertGreater(count, 0)
        keys = cmds.keyframe(self.cube, attribute="translateX", query=True)
        self.assertNotIn(5.5, keys)
        self.assertIn(6.0, keys)  # Nearest

    def test_snap_keys_to_frames_preserves_values(self):
        """Verify snap_keys_to_frames preserves keyframe values after snap.

        Bug: Previous implementation deleted and recreated keys (~8 cmds per key),
        risking tangent/value loss. Now uses keyframe(edit=True, timeChange=...).
        Fixed: 2026-02-22
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=3.7, value=42.0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=8.3, value=-15.5)

        AnimUtils.snap_keys_to_frames([self.cube])

        keys = cmds.keyframe(
            str(self.cube), attribute="translateX", query=True, timeChange=True
        )
        vals = cmds.keyframe(
            str(self.cube), attribute="translateX", query=True, valueChange=True
        )

        # Keys should be at whole frames
        self.assertIn(4.0, keys)
        self.assertIn(8.0, keys)
        # Values must be preserved exactly
        self.assertAlmostEqual(vals[keys.index(4.0)], 42.0, places=3)
        self.assertAlmostEqual(vals[keys.index(8.0)], -15.5, places=3)

    def test_snap_keys_to_frames_multiple_fractional(self):
        """Test snapping multiple fractional keys on the same curve."""

        cmds.cutKey(self.cube, attribute="translateY", clear=True)
        for t in [1.1, 2.9, 5.5, 10.2]:
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=t * 2)

        count = AnimUtils.snap_keys_to_frames([self.cube])
        self.assertEqual(count, 4)

        keys = cmds.keyframe(
            str(self.cube), attribute="translateY", query=True, timeChange=True
        )
        for k in keys:
            self.assertEqual(
                k, round(k), f"Key at {k} is not on a whole frame after snap"
            )

    def test_snap_keys_selected_only_does_not_overwrite_unselected_frame(self):
        """A selected fractional key must not overwrite an UNSELECTED whole-frame key.

        Bug: with selected_only=True the collision set was built only from the
        selected/time-range-filtered query, so it was blind to unselected
        whole-frame keys. A fractional key snapping onto an occupied whole frame
        was then moved with option="over", silently destroying the unselected
        key's value and tangents (data loss).
        Fixed: collision set now includes ALL whole-frame keys on the curve.
        """
        cmds.cutKey(self.cube, attribute="translateY", clear=True)
        # Unselected key sitting exactly on the target whole frame.
        cmds.setKeyframe(self.cube, attribute="translateY", time=10, value=100.0)
        # Selected fractional key that rounds to the occupied whole frame.
        cmds.setKeyframe(self.cube, attribute="translateY", time=10.4, value=42.0)

        cmds.selectKey(clear=True)
        cmds.selectKey(self.cube, attribute="translateY", time=(10.4, 10.4))

        count = AnimUtils.snap_keys_to_frames(
            objects=[self.cube], selected_only=True, method="nearest"
        )

        # The snap must be skipped — the target frame is already occupied.
        self.assertEqual(
            count, 0, "Snap should be skipped when target frame is occupied"
        )

        # The unselected whole-frame key must survive unchanged.
        val_at_10 = cmds.keyframe(
            str(self.cube),
            attribute="translateY",
            query=True,
            time=(10, 10),
            valueChange=True,
        )
        self.assertEqual(val_at_10, [100.0], "Unselected frame-10 key was destroyed")

        # The fractional key must remain (it was not merged away).
        all_times = cmds.keyframe(
            str(self.cube), attribute="translateY", query=True, timeChange=True
        )
        self.assertIn(10.4, all_times, "Fractional key vanished")

    def test_snap_keys_to_frames_accepts_anim_curves_as_input(self):
        """Handed CURVES rather than objects, the pass snapped nothing.

        Bug: the non-``selected_only`` branch resolved its work list with a bare
        ``listConnections(objects, type="animCurve", source=True)``. An animCurve
        has no incoming animCurve, so a caller that had already resolved its own
        scope to curves (tentacle's Repair sweep, which needs ``get_anim_curves``
        for hierarchy recursion and for the scene-wide list) got an empty list and
        a reported 0 — a silent no-op, indistinguishable from a clean scene.
        Fixed: resolution goes through ``objects_to_curves``, which keeps any input
        that is already a curve.
        """
        cmds.cutKey(self.cube, attribute="translateZ", clear=True)
        for t in (2.4, 7.6):
            cmds.setKeyframe(self.cube, attribute="translateZ", time=t, value=t)

        curves = AnimUtils.get_anim_curves(objects=[self.cube])
        self.assertTrue(curves, "fixture produced no curves to hand over")

        count = AnimUtils.snap_keys_to_frames(curves, method="nearest")

        self.assertEqual(count, 2, "curve inputs snapped nothing")
        times = cmds.keyframe(
            str(self.cube), attribute="translateZ", query=True, timeChange=True
        )
        self.assertEqual(sorted(times), [2.0, 8.0])

    def test_snap_keys_to_frames_ignores_driven_curves_given_as_input(self):
        """The curve-input path must keep the set-driven-key exclusion.

        A unitless animCurveU* holds DRIVER VALUES where a time curve holds
        frames, so snapping its 0.25/0.5 inbetweens rewrites the rig's mapping.
        The object path filters them out; passing curves straight in must not
        walk around that filter.
        """
        driver, _ = cmds.polyCube(name="sdk_driver_snap")
        driven, _ = cmds.polyCube(name="sdk_driven_snap")
        cmds.setDrivenKeyframe(
            f"{driven}.translateY",
            currentDriver=f"{driver}.translateX",
            driverValue=0.0,
            value=0.0,
        )
        cmds.setDrivenKeyframe(
            f"{driven}.translateY",
            currentDriver=f"{driver}.translateX",
            driverValue=2.5,
            value=10.0,
        )
        curves = AnimUtils.get_anim_curves(objects=[driven])
        self.assertTrue(curves, "fixture produced no driven curve")

        count = AnimUtils.snap_keys_to_frames(curves, method="nearest")

        self.assertEqual(count, 0, "a driven curve was snapped")
        # Asserted through the RIG, not the curve: ``keyframe -q -timeChange``
        # reads nothing off a unitless curve, so only driving it proves the
        # 2.5 mapping was left alone.
        cmds.setAttr(f"{driver}.translateX", 2.5)
        self.assertAlmostEqual(
            cmds.getAttr(f"{driven}.translateY"),
            10.0,
            places=4,
            msg="driver value 2.5 was snapped as if it were a frame",
        )

    def test_optimize_keys_returns_strings(self):
        """Verify optimize_keys returns string curve names, not PyNodes.

        Changed from PyNode return to strings to avoid expensive PyNode
        construction per curve. All callers checked — none depend on PyNode type.
        Fixed: 2026-02-22
        """
        cmds.cutKey(self.cube, attribute="translateX", clear=True)
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=5, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)

        result = AnimUtils.optimize_keys([self.cube])
        self.assertGreater(len(result), 0)
        for item in result:
            self.assertIsInstance(
                item, str, f"Expected string, got {type(item).__name__}"
            )

    def test_flat_key_removal_pins_boundary_tangents(self):
        """Verify flat key removal pins boundary tangents to prevent overshoot.

        Bug: After removing interior keys from a flat segment, the
        remaining boundary keys kept auto tangents.  Maya recalculated
        their slopes based on new neighbors, creating overshoot at
        flat-to-non-flat transitions.
        Fixed: 2026-02-24
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Build curve: hold at 0 for frames 1-10, rise to 10 at frame 20
        for t in range(1, 11):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=20, value=10)

        curve_name = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve_name, "No anim curve found on translateX")

        # Remove redundant flat keys
        AnimUtils.get_redundant_flat_keys([self.cube], remove=True)

        # After removal, only frames 1, 10, and 20 should remain
        keys = cmds.keyframe(curve_name, query=True, timeChange=True)
        self.assertIn(1.0, keys)
        self.assertIn(10.0, keys)
        self.assertIn(20.0, keys)

        # Boundary tangents should be pinned to flat
        out_type_1 = cmds.keyTangent(
            curve_name, time=(1, 1), query=True, outTangentType=True
        )
        in_type_10 = cmds.keyTangent(
            curve_name, time=(10, 10), query=True, inTangentType=True
        )
        self.assertEqual(out_type_1[0], "flat", "Boundary out-tangent not pinned")
        self.assertEqual(in_type_10[0], "flat", "Boundary in-tangent not pinned")

        # Evaluate mid-flat region - value must be exactly 0 (no overshoot)
        val_at_5 = cmds.getAttr(f"{self.cube}.translateX", time=5)
        self.assertAlmostEqual(
            val_at_5, 0.0, places=3, msg="Overshoot in flat region after key removal"
        )

    def test_optimize_keys_preserves_constraint_hold(self):
        """Verify optimize_keys does not delete static curves at non-default values.

        Bug: A constraint holding an object at translateX=5.0 produces a
        baked curve where all values are identical (5.0).
        remove_static_curves=True deleted the curve, losing the held position.
        Fixed: 2026-02-24
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Simulate baked constraint: constant value 5.0 over 10 frames
        for t in range(1, 11):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=5.0)

        # Run full optimize (including remove_static_curves)
        AnimUtils.optimize_keys(
            [self.cube],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
        )

        # The curve should still exist because 5.0 != default 0.0
        curves = cmds.listConnections(
            f"{self.cube}.translateX", type="animCurve", source=True
        )
        self.assertTrue(
            curves,
            "Static curve at non-default value was deleted by optimize_keys",
        )

        # Value should still be 5.0
        val = cmds.getAttr(f"{self.cube}.translateX", time=5)
        self.assertAlmostEqual(val, 5.0, places=3)

    def test_optimize_keys_deletes_static_at_default(self):
        """Verify optimize_keys DOES delete static curves at default values.

        Complementary to test_optimize_keys_preserves_constraint_hold:
        curves at default value (e.g. translateZ=0) are safe to remove.
        """

        cmds.cutKey(self.cube, attribute="translateZ", clear=True)

        # Static curve at default value 0.0
        for t in range(1, 11):
            cmds.setKeyframe(self.cube, attribute="translateZ", time=t, value=0.0)

        AnimUtils.optimize_keys(
            [self.cube],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
        )

        # Curve should be deleted since value matches default
        curves = cmds.listConnections(
            f"{self.cube}.translateZ", type="animCurve", source=True
        )
        self.assertFalse(
            curves,
            "Static curve at default value should have been deleted",
        )

    def test_smart_bake_preserves_constant_constraint(self):
        """Verify SmartBake + optimize_keys preserves constant constraint positions.

        End-to-end: create a point constraint holding an object at a fixed
        position, smart-bake, and confirm the position is retained.

        Bug: SmartBake deleted both the constraint and its baked static
        curve, causing the object to snap to origin.
        Fixed: 2026-02-24
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        # Create target (static locator) at position (7, 3, -2)
        loc = cmds.spaceLocator(name="constraint_target")[0]
        cmds.setAttr(loc + ".translateX", 7)
        cmds.setAttr(loc + ".translateY", 3)
        cmds.setAttr(loc + ".translateZ", -2)

        # Create driven object
        driven = cmds.polyCube(name="driven_cube")[0]

        # Constrain driven to target
        constraint = cmds.pointConstraint(loc, driven, maintainOffset=False)

        # Verify constraint is working
        self.assertAlmostEqual(cmds.getAttr(driven + ".translateX"), 7.0, places=2)
        self.assertAlmostEqual(cmds.getAttr(driven + ".translateY"), 3.0, places=2)
        self.assertAlmostEqual(cmds.getAttr(driven + ".translateZ"), -2.0, places=2)

        # Smart bake with delete_inputs + optimize_keys
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            preserve_outside_keys=True,
            optimize_keys=True,
            use_override_layer=False,
            delete_inputs=True,
        )

        analysis = baker.analyze()
        self.assertTrue(
            any(a.requires_bake for a in analysis.values()),
            "SmartBake should detect the constraint as requiring bake",
        )

        baker.bake(analysis)

        # Constraint should be deleted
        self.assertFalse(
            cmds.objExists(str(constraint)),
            "Constraint should be deleted after bake",
        )

        # Position must be preserved despite static curves + delete_inputs
        self.assertAlmostEqual(
            cmds.getAttr(driven + ".translateX"),
            7.0,
            places=2,
            msg="Held X position lost after SmartBake",
        )
        self.assertAlmostEqual(
            cmds.getAttr(driven + ".translateY"),
            3.0,
            places=2,
            msg="Held Y position lost after SmartBake",
        )
        self.assertAlmostEqual(
            cmds.getAttr(driven + ".translateZ"),
            -2.0,
            places=2,
            msg="Held Z position lost after SmartBake",
        )

        # Verify curves still exist for non-default channels
        for attr in ("translateX", "translateY", "translateZ"):
            curves = cmds.listConnections(
                f"{driven}.{attr}", type="animCurve", source=True
            )
            self.assertTrue(
                curves,
                f"Anim curve for {attr} should be preserved (non-default hold value)",
            )

    def test_set_current_frame(self):
        """Test setting current timeline frame."""
        AnimUtils.set_current_frame(5.0)
        current = cmds.currentTime(query=True)
        self.assertEqual(current, 5.0)

    def test_smart_bake_preserves_sdk_curves_after_delete_inputs(self):
        """Verify SmartBake doesn't delete baked SDK curves when delete_inputs=True.

        Bug: bakeResults converts SDK curves (animCurveU*) to time-based
        (animCurveT*) in-place, reusing the same node name. delete_inputs
        then deleted those nodes because they were listed as source_nodes,
        destroying all baked animation.
        Fixed: 2026-02-25
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=20)

        # Create SDK driver
        driver = cmds.polyCube(name="sdk_driver")[0]
        driven = cmds.polyCube(name="sdk_driven")[0]

        # Animate driver.translateX over time
        cmds.setKeyframe(driver, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(driver, attribute="translateX", time=10, value=5)
        cmds.setKeyframe(driver, attribute="translateX", time=20, value=0)

        # Create SDK: driver.tx drives driven.ty
        cmds.setDrivenKeyframe(
            driven + ".translateY",
            currentDriver=driver + ".translateX",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            driven + ".translateY",
            currentDriver=driver + ".translateX",
            driverValue=5,
            value=10,
        )

        # Verify SDK is working
        cmds.currentTime(10)
        self.assertAlmostEqual(cmds.getAttr(driven + ".translateY"), 10.0, places=1)

        # Verify pre-bake curve type
        curves = (
            cmds.listConnections(
                f"{driven}.translateY", type="animCurve", source=True, destination=False
            )
            or []
        )
        self.assertTrue(curves, "SDK curve should exist")
        self.assertTrue(
            cmds.nodeType(curves[0]).startswith("animCurveU"),
            f"Pre-bake should be SDK type, got {cmds.nodeType(curves[0])}",
        )

        # SmartBake with delete_inputs=True (the bug scenario).
        # delete_inputs is a base-layer behavior — request base-layer mode
        # explicitly (the default is now the nondestructive override layer).
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,
            delete_inputs=True,
            use_override_layer=False,
            backup_file=False,
        )
        baker.execute()

        # Baked curve should still exist
        curves_after = (
            cmds.listConnections(
                f"{driven}.translateY", type="animCurve", source=True, destination=False
            )
            or []
        )
        self.assertTrue(
            curves_after,
            "Baked curve was deleted by delete_inputs! "
            "bakeResults converts SDK curves in-place.",
        )
        self.assertTrue(
            cmds.nodeType(curves_after[0]).startswith("animCurveT"),
            f"Post-bake should be time-based, got {cmds.nodeType(curves_after[0])}",
        )

        # Baked curve should have time-based keys with varying values
        keys = cmds.keyframe(curves_after[0], q=True, timeChange=True) or []
        vals = cmds.keyframe(curves_after[0], q=True, valueChange=True) or []
        self.assertGreater(len(keys), 1, "Baked curve should have keys")
        self.assertGreater(
            len(set(round(v, 4) for v in vals)),
            1,
            "Baked curve should have varying values",
        )

    # ------------------------------------------------------------------
    # Regression tests for optimize_keys fixes (2026-03-05)
    # ------------------------------------------------------------------

    def test_get_static_curves_skips_unconnected(self):
        """Verify get_static_curves does NOT delete unconnected static curves.

        Bug: If an animation curve had no downstream connection (driven
        list empty), it was deleted unconditionally without checking the
        default value.
        Fixed: 2026-03-05
        """

        # Create a static curve and disconnect it
        cmds.setKeyframe(self.cube, attribute="translateZ", time=1, value=5)
        cmds.setKeyframe(self.cube, attribute="translateZ", time=10, value=5)

        curves = cmds.listConnections(
            f"{self.cube}.translateZ", type="animCurve", source=True
        )
        self.assertTrue(curves, "Expected a curve to exist")
        curve = curves[0]

        # Disconnect the curve from the attribute
        conns = cmds.listConnections(
            curve, source=False, destination=True, plugs=True, connections=True
        )
        if conns:
            cmds.disconnectAttr(conns[0], conns[1])

        # Now the curve has no driven attribute — should NOT be deleted
        static = AnimUtils.get_static_curves([curve])
        self.assertEqual(
            len(static),
            0,
            "Unconnected static curve should not be flagged for deletion",
        )

    def test_flat_key_removal_preserves_transition_tangent(self):
        """Verify flat key removal preserves tangent angle at segment boundary.

        Bug: After removing interior flat keys, Maya recalculated auto
        tangent slopes at the boundary using the new (sparser) neighbors,
        changing the curve shape at flat-to-animated transitions.
        Fixed: 2026-03-05
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create animation: flat hold then ramp up.
        # Sparse keys so the tangent change is significant.
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=20, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=30, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=40, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=50, value=20)

        curves = cmds.listConnections(
            f"{self.cube}.translateX", type="animCurve", source=True
        )
        curve = curves[0]

        # Record the OUT tangent angle at the last flat key (t=30)
        # before optimization
        out_angle_before = cmds.keyTangent(curve, q=True, time=(30, 30), outAngle=True)[
            0
        ]

        AnimUtils.get_redundant_flat_keys(
            [curve],
            remove=True,
        )

        # After removal, the OUT tangent at t=30 should be preserved
        # as "fixed" with the same angle
        out_angle_after = cmds.keyTangent(curve, q=True, time=(30, 30), outAngle=True)[
            0
        ]
        out_type_after = cmds.keyTangent(
            curve, q=True, time=(30, 30), outTangentType=True
        )[0]

        self.assertEqual(
            out_type_after,
            "fixed",
            "Transition tangent should be set to 'fixed' after flat key removal",
        )
        self.assertAlmostEqual(
            out_angle_before,
            out_angle_after,
            places=2,
            msg="Transition tangent angle should be preserved after flat key removal",
        )

    def test_flat_key_removal_lock_false_prevents_tangent_coupling(self):
        """Verify flat key removal uses lock=False to prevent tangent coupling.

        Bug: After removing interior flat keys, transition restoration set
        outTangentType="fixed" with outAngle=X on boundary keys.  Maya's
        tangent lock coupled the in/out handles, silently overwriting the
        boundary "flat" inTangent with the transition angle.  Over long
        flat spans (thousands of frames), even a tiny non-zero angle
        on the boundary tangent creates massive drift (up to 6.5 degrees).
        Fixed: 2026-03-05
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create a long flat segment followed by animation.
        # The flat segment spans many frames to amplify any tangent error.
        for t in range(0, 101, 10):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=110, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=120, value=20)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Sample the flat region before optimization
        sample_frames = [0, 25, 50, 75, 100]
        before = {
            f: cmds.getAttr(f"{self.cube}.translateX", time=f) for f in sample_frames
        }

        AnimUtils.get_redundant_flat_keys([self.cube], remove=True)

        # All flat-region samples must remain exactly 0 (no tangent coupling drift)
        for f in sample_frames:
            val = cmds.getAttr(f"{self.cube}.translateX", time=f)
            self.assertAlmostEqual(
                val,
                before[f],
                places=4,
                msg=f"Flat region drifted at frame {f}: {before[f]} -> {val}",
            )

    def test_tie_keyframes_bookend_beyond_range_uses_flat_hold(self):
        """Verify tie_keyframes creates flat holds when bookend extends
        beyond a curve's key range.

        Bug: When tie_keyframes inserted bookend keys far beyond a curve's
        actual key range, the original first/last key's infinity-facing
        tangent now interpolated toward the bookend instead of being unused.
        The restored auto-tangent angle created drift over the long
        bookend-to-original-key region.
        Fixed: 2026-03-05
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create animation only in a narrow range (100-200)
        cmds.setKeyframe(self.cube, attribute="translateX", time=100, value=5)
        cmds.setKeyframe(self.cube, attribute="translateX", time=150, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=200, value=5)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Sample the boundary values before tie
        val_at_100 = cmds.getAttr(f"{self.cube}.translateX", time=100)
        val_at_200 = cmds.getAttr(f"{self.cube}.translateX", time=200)

        # Tie with a much wider range (bookends at 0 and 500)
        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 500))

        # Bookend region should hold constant (flat tangent)
        for f in [0, 25, 50, 75]:
            val = cmds.getAttr(f"{self.cube}.translateX", time=f)
            self.assertAlmostEqual(
                val,
                val_at_100,
                places=4,
                msg=f"Pre-animation hold drifted at frame {f}: expected {val_at_100}, got {val}",
            )

        for f in [250, 350, 450, 500]:
            val = cmds.getAttr(f"{self.cube}.translateX", time=f)
            self.assertAlmostEqual(
                val,
                val_at_200,
                places=4,
                msg=f"Post-animation hold drifted at frame {f}: expected {val_at_200}, got {val}",
            )

    def test_optimize_then_tie_preserves_values(self):
        """Verify the full optimize_keys + tie_keyframes sequence preserves
        curve values with zero drift.

        Bug: optimize_keys thinned dense flat segments, then tie_keyframes
        inserted bookend keys beyond the curve range, exposing the
        original key's infinity-facing tangent.  Both operations had
        Maya tangent lock coupling bugs that compounded into large
        drift (6.5 degrees on production scenes).
        Fixed: 2026-03-05
        """

        cmds.cutKey(self.cube, attribute="translateX", clear=True)

        # Create a realistic curve: baked flat segment + animated region
        # Flat region: hundreds of identical keys (simulates constraint bake)
        for t in range(0, 201):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=0)
        # Animated region
        cmds.setKeyframe(self.cube, attribute="translateX", time=210, value=5)
        cmds.setKeyframe(self.cube, attribute="translateX", time=220, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=230, value=5)
        cmds.setKeyframe(self.cube, attribute="translateX", time=240, value=0)
        # Another flat region
        for t in range(240, 401):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=0)

        # Dense evaluation before pipeline
        sample_frames = list(range(0, 401, 5))
        before = {
            f: cmds.getAttr(f"{self.cube}.translateX", time=f) for f in sample_frames
        }

        # Run the same pipeline as the exporter
        AnimUtils.optimize_keys(
            [self.cube],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )
        AnimUtils.snap_keys_to_frames([self.cube])
        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 400))

        # No value should drift
        max_diff = 0
        for f in sample_frames:
            val = cmds.getAttr(f"{self.cube}.translateX", time=f)
            diff = abs(val - before[f])
            if diff > max_diff:
                max_diff = diff
            self.assertAlmostEqual(
                val,
                before[f],
                places=3,
                msg=f"Value drifted at frame {f}: {before[f]} -> {val} (diff={diff})",
            )

    def test_tie_keyframes_preserves_fixed_tangent_type_at_boundaries(self):
        """Verify tie_keyframes preserves 'fixed' tangent type at boundary keys
        instead of converting to 'flat'.

        Bug: COPILOT_BREAK_L_LOC exported with incorrect animation curves
        because tie_keyframes changed boundary tangent types from 'fixed'
        (FBX eTangentUser) to 'flat' (FBX eTangentFlat). Although visually
        equivalent in Maya (both are zero-angle), FBX importers treat these
        tangent modes differently, corrupting curves on import.
        Fixed: 2026-06-05
        """

        cmds.cutKey(self.cube, clear=True)

        # Create animation with 'fixed' tangent types (mirroring production data)
        times_vals = [
            (10, 0.0),
            (15, 5.0),
            (20, 10.0),
            (25, 5.0),
            (30, 0.0),
        ]
        for t, v in times_vals:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Set all tangents to 'fixed' with specific angles
        cmds.keyTangent(curve, edit=True, inTangentType="fixed", outTangentType="fixed")
        # Set boundary-facing tangent angles to 0 (common in baked animation)
        cmds.keyTangent(curve, time=(10, 10), inAngle=0.0, lock=False)
        cmds.keyTangent(curve, time=(30, 30), outAngle=0.0, lock=False)

        # Verify setup: all tangent types should be 'fixed'
        out_types_pre = cmds.keyTangent(curve, q=True, outTangentType=True)
        in_types_pre = cmds.keyTangent(curve, q=True, inTangentType=True)
        self.assertTrue(
            all(t == "fixed" for t in out_types_pre),
            f"Setup failed: expected all fixed out types, got {out_types_pre}",
        )
        self.assertTrue(
            all(t == "fixed" for t in in_types_pre),
            f"Setup failed: expected all fixed in types, got {in_types_pre}",
        )

        # Tie with wider range (bookends will be added before/after)
        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 40))

        # After tie: ALL original keys should still have 'fixed' tangent type
        # (only bookend keys themselves should be 'flat')
        times_post = cmds.keyframe(curve, q=True, timeChange=True)
        out_types_post = cmds.keyTangent(curve, q=True, outTangentType=True)
        in_types_post = cmds.keyTangent(curve, q=True, inTangentType=True)

        # Find indices of original keys (not bookend keys)
        for orig_t, _ in times_vals:
            idx = None
            for i, t in enumerate(times_post):
                if abs(t - orig_t) < 0.01:
                    idx = i
                    break
            self.assertIsNotNone(idx, f"Original key at t={orig_t} missing")

            self.assertEqual(
                in_types_post[idx],
                "fixed",
                f"Key t={orig_t} in_type changed from 'fixed' to "
                f"'{in_types_post[idx]}' — FBX tangent mode corrupted",
            )
            self.assertEqual(
                out_types_post[idx],
                "fixed",
                f"Key t={orig_t} out_type changed from 'fixed' to "
                f"'{out_types_post[idx]}' — FBX tangent mode corrupted",
            )

        # Verify the boundary-facing angles are flat (zero) for constant hold
        idx_first = next(i for i, t in enumerate(times_post) if abs(t - 10) < 0.01)
        idx_last = next(i for i, t in enumerate(times_post) if abs(t - 30) < 0.01)
        in_angles = cmds.keyTangent(curve, q=True, inAngle=True)
        out_angles = cmds.keyTangent(curve, q=True, outAngle=True)
        self.assertAlmostEqual(
            in_angles[idx_first],
            0.0,
            places=2,
            msg="First key in-angle should be flat (0) facing bookend",
        )
        self.assertAlmostEqual(
            out_angles[idx_last],
            0.0,
            places=2,
            msg="Last key out-angle should be flat (0) facing bookend",
        )

    def test_tie_keyframes_preserves_linear_tangent_type_at_boundaries(self):
        """Verify tie_keyframes preserves 'linear' tangent type at boundaries.

        Bug: Same as test_tie_keyframes_preserves_fixed_tangent_type_at_boundaries
        but verifying linear tangent types are also preserved (not converted
        to flat). Production data has linear tangent sections adjacent to
        fixed tangent sections.
        Fixed: 2026-06-05
        """

        cmds.cutKey(self.cube, clear=True)

        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=20, value=10)
        cmds.setKeyframe(self.cube, attribute="translateX", time=30, value=0)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateX", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Set boundary tangents to linear
        cmds.keyTangent(
            curve, edit=True, inTangentType="linear", outTangentType="linear"
        )

        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 40))

        times_post = cmds.keyframe(curve, q=True, timeChange=True)
        in_types_post = cmds.keyTangent(curve, q=True, inTangentType=True)
        out_types_post = cmds.keyTangent(curve, q=True, outTangentType=True)

        # First original key at t=10 should keep 'linear' in-tangent
        idx_10 = next(i for i, t in enumerate(times_post) if abs(t - 10) < 0.01)
        self.assertEqual(
            in_types_post[idx_10],
            "linear",
            f"Key t=10 in_type changed from 'linear' to '{in_types_post[idx_10]}'",
        )

        # Last original key at t=30 should keep 'linear' out-tangent
        idx_30 = next(i for i, t in enumerate(times_post) if abs(t - 30) < 0.01)
        self.assertEqual(
            out_types_post[idx_30],
            "linear",
            f"Key t=30 out_type changed from 'linear' to '{out_types_post[idx_30]}'",
        )

    @staticmethod
    def _auto_tangents_facing_gaps(curve):
        """``(time, side)`` of every 'auto' tangent facing a neighbor more
        than one frame away -- what FBX's eTangentAuto re-solves and
        overshoots.  One frame away, no tangent algorithm can move a frame."""
        times = cmds.keyframe(curve, q=True, timeChange=True) or []
        ins = cmds.keyTangent(curve, q=True, inTangentType=True) or []
        outs = cmds.keyTangent(curve, q=True, outTangentType=True) or []
        return [
            (times[i], side)
            for i in range(len(times))
            for side, j, types in (("in", i - 1, ins), ("out", i + 1, outs))
            if 0 <= j < len(times)
            and abs(times[j] - times[i]) > 1.0 + 1e-6
            and types[i] == "auto"
        ]

    def test_optimize_keys_baked_auto_tangent_flat_region_no_drift(self):
        """Verify optimize_keys preserves flat-region values with baked
        per-frame auto-tangent keys (COPILOT_BREAK production pattern).

        Bug: Production objects (COPILOT_BREAK_L_LOC, R_LOC) had 27,701
        per-frame baked keys with auto tangent type. After optimize_keys
        removed redundant flat keys (~99% reduction), surviving animated
        keys kept 'auto' tangent type. FBX export maps Maya 'auto' to
        FBX eTangentAuto which uses a different algorithm, producing
        sinusoidal waves over long spans between sparse keys.
        Fix: Phase C freezes surviving auto tangents to 'fixed' (capturing
        their current angles) while skipping flat boundary tangents.
        Fixed: 2026-03-06
        """

        cmds.cutKey(self.cube, clear=True)

        # Replicate the production pattern: per-frame baked keys with
        # auto tangents, a long flat region, an animated region, then
        # another flat region.  Use shorter span than production
        # (500 frames vs 27,701) but same structure.
        flat_val = 0.717680
        # Flat region 1: frames 0-299 (300 per-frame keys, all same value)
        for t in range(0, 300):
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=flat_val)
        # Animated region: frames 300-349 (ramp up then back)
        for t in range(300, 350):
            offset = (t - 300) / 50.0
            val = flat_val + offset * 10.0  # ramp from 0.717 to ~10.717
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=val)
        # Flat region 2: frames 350-499 (150 per-frame keys)
        end_val = flat_val + 10.0
        for t in range(350, 500):
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=end_val)

        # All keys should have auto tangent type (default for setKeyframe)
        curve = (
            cmds.listConnections(
                f"{self.cube}.translateY", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)
        key_count_before = cmds.keyframe(curve, q=True, keyframeCount=True)
        self.assertEqual(key_count_before, 500)

        out_types = cmds.keyTangent(curve, q=True, outTangentType=True)
        self.assertTrue(
            all(t == "auto" for t in out_types),
            "Setup: expected all auto tangent types",
        )

        # Sample values before optimization
        sample_frames = list(range(0, 500, 5))  # every 5th frame
        before = {
            f: cmds.getAttr(f"{self.cube}.translateY", time=f) for f in sample_frames
        }

        # Run optimize_keys (same as production pipeline)
        AnimUtils.optimize_keys(
            [self.cube],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )

        # Keys should be significantly reduced
        key_count_after = cmds.keyframe(curve, q=True, keyframeCount=True)
        self.assertLess(
            key_count_after,
            key_count_before,
            "optimize_keys should remove redundant flat keys",
        )

        # Flat boundary tangents must remain flat (inward-facing)
        times_after = cmds.keyframe(curve, q=True, timeChange=True)
        flat_start = min(times_after)  # t=0
        out_type_start = cmds.keyTangent(
            curve, q=True, time=(flat_start, flat_start), outTangentType=True
        )[0]
        self.assertEqual(
            out_type_start,
            "flat",
            f"Flat segment start at t={flat_start} should have 'flat' "
            f"out-tangent (inward-facing), got '{out_type_start}'",
        )

        # No 'auto' tangent may face a gap wider than one frame: FBX exports
        # it as eTangentAuto, whose own algorithm overshoots across the
        # vanished run (the incident).  A survivor with a neighbor one frame
        # away on each side keeps its 'auto': no algorithm can move a frame
        # there, so the per-frame-dense curve is not frozen whole (measured
        # 2026-09-19 at production scale: the same keys, the same drift in
        # Maya and through an FBX round trip).
        self.assertEqual(self._auto_tangents_facing_gaps(curve), [])
        self.assertIn(
            "auto",
            cmds.keyTangent(curve, q=True, outTangentType=True),
            "the dense survivors were frozen whole after all",
        )

        # All evaluated values must match within tight tolerance.
        max_diff = 0
        worst_frame = 0
        for f in sample_frames:
            val = cmds.getAttr(f"{self.cube}.translateY", time=f)
            diff = abs(val - before[f])
            if diff > max_diff:
                max_diff = diff
                worst_frame = f

        self.assertLess(
            max_diff,
            0.001,
            f"Value drifted after optimize_keys: max diff={max_diff:.6f} "
            f"at frame {worst_frame}",
        )

    def test_simplify_freezes_a_dense_curve_the_flat_pass_left_auto(self):
        """The flat pass freezes a per-frame-dense curve only at its holds'
        boundaries; the key reducer that runs next needs every angle explicit,
        or the keys it keeps face the gaps it opens with 'auto' tangents --
        the FBX overshoot the flat pass's own freeze exists to prevent."""
        cmds.cutKey(self.cube, clear=True)
        for t in range(0, 100):  # a hold, then an ease the reducer can thin
            s = min(max((t - 40) / 50.0, 0.0), 1.0)
            cmds.setKeyframe(
                self.cube, attribute="translateY", time=t, value=s * s * (3 - 2 * s)
            )
        curve = cmds.listConnections(f"{self.cube}.translateY", type="animCurve")[0]
        AnimUtils.optimize_keys(
            [self.cube],
            remove_static_curves=True,
            remove_flat_keys=True,
            simplify_keys=True,
            recursive=False,
            quiet=True,
        )
        self.assertLess(cmds.keyframe(curve, q=True, keyframeCount=True), 60)
        self.assertEqual(self._auto_tangents_facing_gaps(curve), [])

    def test_optimize_keys_leaves_dense_untouched_curve_tangents_alone(self):
        """A per-frame-dense curve that loses no key keeps its 'auto' tangents;
        a sparse hand-keyed curve is still frozen to 'fixed' as before.

        Freezing every tangent of every dense baked curve was 55% of a flat
        pass (2.3 s of 4.2 s over 1130 curves x 300 keys) for no change in
        motion: at frame resolution every tangent algorithm passes through
        every sample. The freeze exists for SPARSE survivors, which FBX's
        eTangentAuto reinterprets.
        """
        import math

        node = cmds.polyCube(name="dense_vs_sparse")[0]
        for frame in range(1, 61):
            cmds.setKeyframe(
                node, attribute="tx", time=frame, value=math.sin(frame * 0.3) * 10
            )
        for frame, value in ((1, 0.0), (10, 4.0), (20, -3.0)):
            cmds.setKeyframe(node, attribute="ty", time=frame, value=value)
        dense = cmds.listConnections(f"{node}.tx", type="animCurve")[0]
        sparse = cmds.listConnections(f"{node}.ty", type="animCurve")[0]
        self.assertEqual(
            set(cmds.keyTangent(dense, query=True, outTangentType=True)), {"auto"}
        )
        probe_frames = (1, 7, 15, 30, 44, 60)
        before = {
            f: (
                cmds.getAttr(f"{node}.tx", time=f),
                cmds.getAttr(f"{node}.ty", time=f),
            )
            for f in probe_frames
        }

        stats = {}
        AnimUtils.optimize_keys(
            [node],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
            stats=stats,
        )

        self.assertEqual(cmds.keyframe(dense, query=True, keyframeCount=True), 60)
        self.assertEqual(
            set(cmds.keyTangent(dense, query=True, outTangentType=True)),
            {"auto"},
            "dense untouched curve was frozen",
        )
        self.assertEqual(
            set(cmds.keyTangent(sparse, query=True, outTangentType=True)),
            {"fixed"},
            "sparse curve no longer frozen",
        )
        self.assertEqual(stats["auto_frozen"], 6, "3 sparse keys x 2 sides")
        for f, (tx, ty) in before.items():
            self.assertAlmostEqual(cmds.getAttr(f"{node}.tx", time=f), tx, places=6)
            self.assertAlmostEqual(cmds.getAttr(f"{node}.ty", time=f), ty, places=6)

    def test_get_redundant_flat_keys_recorded_and_silent_runs_match(self):
        """Recording the MFnAnimCurve removal (the queue on) must not change
        what it leaves: same keys, values, tangent types and angles as the run
        that records nothing."""
        from mayatk.core_utils._core_utils import CoreUtils

        def build(name):
            node = cmds.polyCube(name=name)[0]
            frame = 0
            # ramps and short holds, per-frame keys with auto tangents
            for value, hold in ((0.0, 6), (4.0, 3), (4.0, 0), (-2.0, 8), (5.0, 4)):
                for _ in range(max(1, hold)):
                    cmds.setKeyframe(node, attribute="tx", time=frame, value=value)
                    frame += 1
                for step in range(1, 6):
                    cmds.setKeyframe(
                        node, attribute="tx", time=frame, value=value + step * 0.7
                    )
                    frame += 1
            return cmds.listConnections(f"{node}.tx", type="animCurve")[0]

        def describe(curve):
            return (
                cmds.keyframe(curve, q=True, timeChange=True),
                [round(v, 6) for v in cmds.keyframe(curve, q=True, valueChange=True)],
                cmds.keyTangent(curve, q=True, inTangentType=True),
                cmds.keyTangent(curve, q=True, outTangentType=True),
                [round(a, 4) for a in cmds.keyTangent(curve, q=True, inAngle=True)],
                [round(a, 4) for a in cmds.keyTangent(curve, q=True, outAngle=True)],
                cmds.keyTangent(curve, q=True, lock=True),
            )

        recorded = build("flat_recorded")
        silent = build("flat_silent")
        self.assertTrue(cmds.undoInfo(q=True, state=True), "fixture: undo must be on")

        removed_recorded = AnimUtils.get_redundant_flat_keys(
            [recorded], value_tolerance=1e-5, remove=True
        )
        with CoreUtils.undo_disabled():
            removed_silent = AnimUtils.get_redundant_flat_keys(
                [silent], value_tolerance=1e-5, remove=True
            )

        self.assertTrue(removed_recorded[0][1], "fixture: nothing was flat")
        self.assertEqual(removed_recorded[0][1], removed_silent[0][1])
        self.assertEqual(describe(recorded), describe(silent))

    def test_full_pipeline_baked_auto_keys_preserves_values(self):
        """Verify the full export pipeline (optimize_keys + tie_keyframes)
        preserves values for baked per-frame auto-tangent keys.

        Bug: After optimize_keys, surviving keys had 'auto' tangent type.
        FBX export maps Maya 'auto' to FBX eTangentAuto which uses a
        different algorithm, producing sinusoidal waves over sparse keys.
        Fix: Phase C freezes auto→fixed (skipping flat boundaries),
        then tie_keyframes adds bookend keys. The full pipeline must
        leave no auto tangent facing a gap wider than one frame, and no
        value drift.
        Fixed: 2026-03-06
        """

        cmds.cutKey(self.cube, clear=True)

        flat_val = 0.717680
        # Flat region 1: frames 100-399
        for t in range(100, 400):
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=flat_val)
        # Animated region: frames 400-449
        for t in range(400, 450):
            offset = (t - 400) / 50.0
            cmds.setKeyframe(
                self.cube,
                attribute="translateY",
                time=t,
                value=flat_val + offset * 10.0,
            )
        # Flat region 2: frames 450-599
        end_val = flat_val + 10.0
        for t in range(450, 600):
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=end_val)

        curve = (
            cmds.listConnections(
                f"{self.cube}.translateY", type="animCurve", source=True
            )
            or [None]
        )[0]
        self.assertIsNotNone(curve)

        # Sample before pipeline
        sample_frames = list(range(100, 600, 5))
        before = {
            f: cmds.getAttr(f"{self.cube}.translateY", time=f) for f in sample_frames
        }

        # Run the same pipeline the exporter uses:
        AnimUtils.optimize_keys(
            [self.cube],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )
        AnimUtils.tie_keyframes([self.cube], custom_range=(0, 700))

        # No 'auto' tangent faces a gap wider than one frame -- a vanished
        # run's or a bookend's (tie_keyframes freezes the key it lands beside)
        self.assertEqual(self._auto_tangents_facing_gaps(curve), [])

        # All values in original range must match within tolerance
        max_diff = 0
        worst_frame = 0
        for f in sample_frames:
            val = cmds.getAttr(f"{self.cube}.translateY", time=f)
            diff = abs(val - before[f])
            if diff > max_diff:
                max_diff = diff
                worst_frame = f

        self.assertLess(
            max_diff,
            0.001,
            f"Pipeline corrupted values: max diff={max_diff:.6f} "
            f"at frame {worst_frame}",
        )

        # Also check bookend regions hold constant
        val_at_start = cmds.getAttr(f"{self.cube}.translateY", time=100)
        val_at_end = cmds.getAttr(f"{self.cube}.translateY", time=599)
        for f in [0, 25, 50, 75]:
            val = cmds.getAttr(f"{self.cube}.translateY", time=f)
            self.assertAlmostEqual(
                val,
                val_at_start,
                places=3,
                msg=f"Pre-range bookend drifted at frame {f}",
            )
        for f in [625, 650, 675, 700]:
            val = cmds.getAttr(f"{self.cube}.translateY", time=f)
            self.assertAlmostEqual(
                val,
                val_at_end,
                places=3,
                msg=f"Post-range bookend drifted at frame {f}",
            )

    # =========================================================================
    # Deterministic Bake → Optimize Tests
    # =========================================================================

    def test_bake_static_constraint_then_optimize(self):
        """Bake a static constraint → optimize removes interior flat keys,
        preserves held position at non-default value.

        Setup: locator at (5, 3, -2), cube point-constrained to it.
        Bake frames 1-30 → 30 identical keys per channel.
        optimize_keys → interior flat keys removed, boundary keys kept.
        Expected: value preserved exactly, key count reduced to 2 per channel.

        The range is passed EXPLICITLY: left to itself, SmartBake now proves
        this target static and samples one frame (pinned by
        ``TestPerObjectBakeRanges``), which would leave optimize nothing to do.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=30)

        loc = cmds.spaceLocator(name="static_target")[0]
        cmds.setAttr(loc + ".translateX", 5)
        cmds.setAttr(loc + ".translateY", 3)
        cmds.setAttr(loc + ".translateZ", -2)

        driven = cmds.polyCube(name="static_driven")[0]
        cmds.pointConstraint(loc, driven, maintainOffset=False)

        # Bake
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,  # We'll optimize separately for clarity
            use_override_layer=False,
            delete_inputs=True,
        )
        baker.bake(baker.analyze(), time_range=(1, 30))

        # After bake: 30 keys per channel, all identical
        for attr in ("translateX", "translateY", "translateZ"):
            keys = cmds.keyframe(str(driven), attribute=attr, q=True, timeChange=True)
            self.assertEqual(len(keys), 30, f"{attr}: expected 30 keys after bake")

        # Optimize
        AnimUtils.optimize_keys(
            [driven],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )

        # After optimize: 2 keys per channel (boundary), values preserved
        expected = {"translateX": 5.0, "translateY": 3.0, "translateZ": -2.0}
        for attr, expected_val in expected.items():
            keys = cmds.keyframe(str(driven), attribute=attr, q=True, timeChange=True)
            self.assertEqual(
                len(keys),
                2,
                f"{attr}: expected 2 boundary keys after optimize, got {len(keys)}",
            )
            self.assertAlmostEqual(keys[0], 1.0, places=1)
            self.assertAlmostEqual(keys[-1], 30.0, places=1)
            # Value must be preserved
            for t in keys:
                val = cmds.getAttr(f"{driven}.{attr}", time=t)
                self.assertAlmostEqual(
                    val,
                    expected_val,
                    places=3,
                    msg=f"{attr} at t={t}: expected {expected_val}, got {val}",
                )

    def test_bake_moving_constraint_then_optimize(self):
        """Bake a moving constraint with animated + flat regions →
        optimize removes flat region interior, preserves animated region.

        Setup: locator.tx animated 0→10 over frames 1-20, holds at 10
        for frames 20-40. Cube point-constrained.
        Bake frames 1-40 → 40 per-frame keys.
        optimize_keys → animated keys preserved, flat hold reduced.
        Expected: animated portion intact, flat region has 2 boundary keys.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=40)

        loc = cmds.spaceLocator(name="moving_target")[0]
        # Animate tx: linear ramp then hold
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=20, value=10)
        cmds.setKeyframe(loc, attribute="translateX", time=40, value=10)
        cmds.keyTangent(
            str(loc) + ".translateX",
            edit=True,
            inTangentType="linear",
            outTangentType="linear",
        )

        driven = cmds.polyCube(name="moving_driven")[0]
        cmds.pointConstraint(loc, driven, maintainOffset=False)

        # Sample evaluated values before bake (ground truth from constraint)
        sample_frames = list(range(1, 41))
        truth = {f: cmds.getAttr(f"{driven}.translateX", time=f) for f in sample_frames}

        # Bake
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,
            use_override_layer=False,
            delete_inputs=True,
        )
        baker.execute()

        keys_after_bake = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        self.assertEqual(
            len(keys_after_bake), 40, "Expected 40 per-frame keys after bake"
        )

        # Optimize
        AnimUtils.optimize_keys(
            [driven],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )

        keys_after_opt = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        self.assertLess(
            len(keys_after_opt),
            len(keys_after_bake),
            "optimize_keys should reduce key count in flat hold region",
        )

        # All evaluated values must match the original constraint output
        max_diff = 0
        for f in sample_frames:
            val = cmds.getAttr(f"{driven}.translateX", time=f)
            diff = abs(val - truth[f])
            if diff > max_diff:
                max_diff = diff

        self.assertLess(
            max_diff,
            0.01,
            f"Values drifted after optimize: max diff={max_diff:.6f}",
        )

        # Flat region (frames 20-40) should have boundary keys only
        flat_keys = [k for k in keys_after_opt if k >= 20.0]
        self.assertLessEqual(
            len(flat_keys),
            3,
            f"Flat region should have ≤3 keys (boundaries), got {len(flat_keys)}",
        )

    def test_bake_sine_expression_then_optimize(self):
        """Bake a sine-wave expression → optimize removes very few keys
        since all values differ.

        Setup: cube.tx = sin(time * 0.3) * 10 via expression.
        Bake frames 1-60 → 60 unique-value keys.
        optimize_keys → minimal reduction (all keys needed for shape).
        Expected: key count stays high, max value deviation < 0.5.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=60)

        driven = cmds.polyCube(name="sine_driven")[0]
        cmds.expression(
            s=f"{driven}.translateX = sin(frame * 0.3) * 10;",
            name="sine_expr",
        )

        # Sample ground truth
        sample_frames = list(range(1, 61))
        truth = {f: cmds.getAttr(f"{driven}.translateX", time=f) for f in sample_frames}

        # Bake
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,
            use_override_layer=False,
            delete_inputs=True,
        )
        baker.execute()

        keys_after_bake = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        self.assertEqual(len(keys_after_bake), 60)

        # Optimize
        AnimUtils.optimize_keys(
            [driven],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )

        keys_after_opt = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        # Sine wave has no flat segments — almost all keys should survive
        self.assertGreater(
            len(keys_after_opt),
            50,
            f"Sine wave should retain most keys, only {len(keys_after_opt)} of 60 survived",
        )

        # Values must still match the original expression output
        max_diff = 0
        for f in sample_frames:
            val = cmds.getAttr(f"{driven}.translateX", time=f)
            diff = abs(val - truth[f])
            if diff > max_diff:
                max_diff = diff

        self.assertLess(
            max_diff,
            0.5,
            f"Sine wave values drifted: max diff={max_diff:.4f}",
        )

    def test_bake_stepped_constraint_then_optimize(self):
        """Bake a constraint driven by stepped animation → optimize preserves
        flat segments with stepped tangent types.

        Setup: locator.tx has stepped keys: 0 at f1, 5 at f10, 0 at f20.
        Cube point-constrained. Bake frames 1-20.
        optimize_keys → flat segments reduced, stepped tangents preserved.
        Expected: segments hold constant between steps, key count reduced.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=20)

        loc = cmds.spaceLocator(name="stepped_target")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        cmds.setKeyframe(loc, attribute="translateX", time=20, value=0)
        cmds.keyTangent(str(loc) + ".translateX", edit=True, outTangentType="step")

        driven = cmds.polyCube(name="stepped_driven")[0]
        cmds.pointConstraint(loc, driven, maintainOffset=False)

        # Ground truth: stepped holds
        truth = {}
        for f in range(1, 21):
            truth[f] = cmds.getAttr(f"{driven}.translateX", time=f)
        # Verify stepped behavior in driver
        self.assertAlmostEqual(truth[1], 0.0, places=3)
        self.assertAlmostEqual(truth[5], 0.0, places=3)  # holds 0 until f10
        self.assertAlmostEqual(truth[10], 5.0, places=3)
        self.assertAlmostEqual(truth[15], 5.0, places=3)  # holds 5 until f20

        # Bake
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,
            use_override_layer=False,
            delete_inputs=True,
        )
        baker.execute()

        keys_after_bake = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        self.assertEqual(len(keys_after_bake), 20)

        # Optimize
        AnimUtils.optimize_keys(
            [driven],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )

        keys_after_opt = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        self.assertLess(
            len(keys_after_opt),
            20,
            "optimize should remove interior flat keys in stepped hold regions",
        )

        # Values must still hold at the step levels
        for f in range(1, 21):
            val = cmds.getAttr(f"{driven}.translateX", time=f)
            self.assertAlmostEqual(
                val,
                truth[f],
                places=2,
                msg=f"Stepped hold corrupted at frame {f}: "
                f"expected {truth[f]}, got {val}",
            )

    def test_bake_mixed_channels_then_optimize(self):
        """Bake object with animated X, static Y/Z → optimize handles
        each channel type correctly.

        Setup: locator animated on tx (0→10→0), static at ty=3, tz=-2.
        Cube point-constrained. Bake frames 1-30.
        optimize_keys → tx keeps animated keys, ty/tz reduced to boundaries.
        Expected: tx values match constraint, ty/tz hold positions preserved.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=30)

        loc = cmds.spaceLocator(name="mixed_target")[0]
        # Animate tx
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=15, value=10)
        cmds.setKeyframe(loc, attribute="translateX", time=30, value=0)
        # Static ty/tz
        cmds.setAttr(loc + ".translateY", 3)
        cmds.setAttr(loc + ".translateZ", -2)

        driven = cmds.polyCube(name="mixed_driven")[0]
        cmds.pointConstraint(loc, driven, maintainOffset=False)

        # Ground truth
        sample_frames = list(range(1, 31))
        truth_tx = {
            f: cmds.getAttr(f"{driven}.translateX", time=f) for f in sample_frames
        }

        # Bake
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,
            use_override_layer=False,
            delete_inputs=True,
        )
        baker.execute()

        # Optimize
        AnimUtils.optimize_keys(
            [driven],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )

        # tx: animated keys preserved, values match
        tx_keys = cmds.keyframe(
            str(driven), attribute="translateX", q=True, timeChange=True
        )
        self.assertGreater(len(tx_keys), 2, "tx should retain animated keys")
        max_diff = 0
        for f in sample_frames:
            val = cmds.getAttr(f"{driven}.translateX", time=f)
            diff = abs(val - truth_tx[f])
            if diff > max_diff:
                max_diff = diff
        self.assertLess(
            max_diff,
            0.01,
            f"tx values drifted: max diff={max_diff:.6f}",
        )

        # ty: non-default hold at 3.0 → curve preserved with 2 boundary keys
        ty_curves = cmds.listConnections(
            f"{driven}.translateY", type="animCurve", source=True
        )
        self.assertTrue(ty_curves, "ty curve should exist (non-default hold at 3.0)")
        ty_keys = cmds.keyframe(
            str(driven), attribute="translateY", q=True, timeChange=True
        )
        self.assertEqual(
            len(ty_keys), 2, f"ty should have 2 boundary keys, got {len(ty_keys)}"
        )
        val = cmds.getAttr(f"{driven}.translateY", time=15)
        self.assertAlmostEqual(val, 3.0, places=3)

        # tz: non-default hold at -2.0 → curve preserved with 2 boundary keys
        tz_curves = cmds.listConnections(
            f"{driven}.translateZ", type="animCurve", source=True
        )
        self.assertTrue(tz_curves, "tz curve should exist (non-default hold at -2.0)")
        tz_keys = cmds.keyframe(
            str(driven), attribute="translateZ", q=True, timeChange=True
        )
        self.assertEqual(
            len(tz_keys), 2, f"tz should have 2 boundary keys, got {len(tz_keys)}"
        )
        val = cmds.getAttr(f"{driven}.translateZ", time=15)
        self.assertAlmostEqual(val, -2.0, places=3)

    def test_bake_optimize_full_pipeline_preserves_values(self):
        """Full export pipeline: bake → optimize → snap → tie, with known
        animation. Verifies zero value drift end-to-end.

        Setup: locator animated tx (sin curve), ty (linear ramp), tz (static 7).
        Cube point-constrained. Run full pipeline.
        Expected: all evaluated values match pre-pipeline truth within tolerance.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        cmds.playbackOptions(minTime=1, maxTime=60)

        loc = cmds.spaceLocator(name="pipe_target")[0]
        # tx: sine wave via keys
        for f in range(1, 61):
            val = math.sin(f * 0.2) * 5
            cmds.setKeyframe(loc, attribute="translateX", time=f, value=val)
        # ty: linear ramp
        cmds.setKeyframe(loc, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateY", time=60, value=20)
        cmds.keyTangent(
            str(loc) + ".translateY",
            edit=True,
            inTangentType="linear",
            outTangentType="linear",
        )
        # tz: static
        cmds.setAttr(loc + ".translateZ", 7)

        driven = cmds.polyCube(name="pipe_driven")[0]
        cmds.pointConstraint(loc, driven, maintainOffset=False)

        # Ground truth before bake
        sample_frames = list(range(1, 61))
        truth = {}
        for attr in ("translateX", "translateY", "translateZ"):
            truth[attr] = {
                f: cmds.getAttr(f"{driven}.{attr}", time=f) for f in sample_frames
            }

        # Bake
        baker = SmartBake(
            objects=[str(driven)],
            sample_by=1,
            optimize_keys=False,
            use_override_layer=False,
            delete_inputs=True,
        )
        baker.execute()

        # Full pipeline (same as scene exporter)
        AnimUtils.optimize_keys(
            [driven],
            remove_static_curves=True,
            remove_flat_keys=True,
            recursive=False,
            quiet=True,
        )
        AnimUtils.snap_keys_to_frames([driven])
        AnimUtils.tie_keyframes([driven], custom_range=(0, 70))

        # Verify all channels
        for attr in ("translateX", "translateY", "translateZ"):
            max_diff = 0
            worst_frame = 0
            for f in sample_frames:
                val = cmds.getAttr(f"{driven}.{attr}", time=f)
                diff = abs(val - truth[attr][f])
                if diff > max_diff:
                    max_diff = diff
                    worst_frame = f

            self.assertLess(
                max_diff,
                0.5,
                f"{attr}: pipeline corrupted values, max diff={max_diff:.4f} "
                f"at frame {worst_frame}",
            )


# =========================================================================
# Real-World FBX Pipeline Tests (extended)
# =========================================================================

# A machine-local production FBX: resolved under MAYATK_TEST_ASSETS (see
# base_test) so no studio folder layout is hardcoded here, or named outright
# with MAYATK_TEST_FBX. Unset, the class below skips on its existence guard.
_DEFAULT_FBX = asset_path("audio_files", "fixture_multi_section_audio.fbx")


class TestObjectsToCurvesThroughBlends(MayaTkTestCase):
    """``objects_to_curves`` walks a layered, constrained or unit-converted
    channel's intermediary to the curves behind it -- by default.

    A direct connection query sees only the blend node, so every range-scoped
    key tool built on it skipped a layered channel (measured 2026-09-15: Snap
    Keys left a layer's key at frame 4.5). Each walker branch is pinned first,
    then the default and a tool that inherits it.
    Added: 2026-09-15
    """

    def _layered_translate(self, name):
        cube = cmds.polyCube(name=f"{name}_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        layer = cmds.animLayer(f"{name}_layer")
        cmds.animLayer(layer, edit=True, attribute=f"{cube}.translateX")
        cmds.setKeyframe(cube, attribute="translateX", time=5, value=3, animLayer=layer)
        return cube, layer

    def test_an_additive_translate_layer_returns_base_and_layer_curves(self):
        cube, layer = self._layered_translate("dl")
        cmds.setKeyframe(layer, attribute="weight", time=1, value=1)
        blends = cmds.ls(type="animBlendNodeAdditiveDL")
        self.assertTrue(blends, "fixture made no additive DL blend node")
        base = cmds.listConnections(f"{blends[0]}.inputA", type="animCurve") or []
        layered = cmds.listConnections(f"{blends[0]}.inputB", type="animCurve") or []
        weight = cmds.listConnections(f"{layer}.weight", type="animCurve") or []
        found = set(AnimUtils.objects_to_curves([cube]))
        self.assertTrue(base and layered and weight, (base, layered, weight))
        self.assertTrue(set(base) | set(layered) <= found, found)
        self.assertFalse(set(weight) & found, "a layer's weight is not the channel")

    def test_an_additive_rotation_layer_returns_its_curves(self):
        cube = cmds.polyCube(name="rot_cube")[0]
        cmds.setKeyframe(cube, attribute="rotateY", time=1, value=0)
        layer = cmds.animLayer("rot_layer")
        cmds.animLayer(
            layer,
            edit=True,
            attribute=[f"{cube}.rotateX", f"{cube}.rotateY", f"{cube}.rotateZ"],
        )
        cmds.setKeyframe(cube, attribute="rotateY", time=5, value=45, animLayer=layer)
        blends = cmds.ls(type="animBlendNodeAdditiveRotation")
        self.assertTrue(blends, "fixture made no additive rotation blend node")
        feeding = set(
            cmds.listConnections(
                blends, source=True, destination=False, type="animCurve"
            )
            or []
        )
        found = set(AnimUtils.objects_to_curves([cube]))
        self.assertTrue(feeding and feeding <= found, (feeding, found))

    def test_a_pair_blend_under_a_constraint_returns_the_keyed_curve(self):
        driver = cmds.spaceLocator(name="pb_driver")[0]
        cube = cmds.polyCube(name="pb_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(cube, attribute="translateX", time=10, value=5)
        cmds.pointConstraint(driver, cube)
        pairs = cmds.ls(type="pairBlend")
        self.assertTrue(pairs, "fixture made no pairBlend")
        keyed = cmds.listConnections(f"{pairs[0]}.inTranslateX1", type="animCurve")
        self.assertTrue(keyed, "fixture's pairBlend carries no keyed input")
        self.assertTrue(set(keyed) <= set(AnimUtils.objects_to_curves([cube])))

    def test_direct_connections_only_is_an_explicit_opt_out(self):
        cube, _layer = self._layered_translate("direct")
        self.assertEqual(AnimUtils.objects_to_curves([cube], through_blends=False), [])
        self.assertTrue(AnimUtils.objects_to_curves([cube]))

    def test_snap_keys_reaches_a_layered_key(self):
        """The measured miss: Snap Keys left a layer's key at frame 4.5."""
        cube = cmds.polyCube(name="snap_layered")[0]
        layer = cmds.animLayer("snap_layer")
        cmds.animLayer(layer, edit=True, attribute=f"{cube}.translateX")
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0, animLayer=layer)
        cmds.setKeyframe(
            cube, attribute="translateX", time=4.5, value=5, animLayer=layer
        )
        (curve,) = cmds.animLayer(layer, query=True, animCurves=True)
        AnimUtils.snap_keys_to_frames([cube])
        times = cmds.keyframe(curve, query=True, timeChange=True)
        self.assertTrue(all(float(t).is_integer() for t in times), times)


class TestAnimUtilsRealWorld(MayaTkTestCase):
    """Real-world regression tests using production FBX files.

    These tests import an actual animated FBX, run the same operations the
    export pipeline uses (SmartBake, optimize_keys, snap_keys_to_frames,
    tie_keyframes), and verify that no object positions or animation are
    corrupted.

    Gated behind ``--extended`` / ``MAYATK_EXTENDED_TESTS=1``.
    Override the test file via ``MAYATK_TEST_FBX`` env var.

    The FBX is imported **once** in setUpClass and saved as a temp .ma file.
    Each test reopens that .ma (much faster than re-importing a 700 MB FBX).
    """

    fbx_path: str = ""
    _cached_scene: str = ""
    _animated_objects: list = []

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import random

        cls.fbx_path = os.environ.get("MAYATK_TEST_FBX", _DEFAULT_FBX)
        if not os.path.isfile(cls.fbx_path):
            raise unittest.SkipTest(f"FBX not found: {cls.fbx_path}")

        # Ensure FBX plugin is loaded
        if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            cmds.loadPlugin("fbxmaya")

        # Import FBX once and cache as temp .ma
        print(
            f"[realworld] Importing FBX ({os.path.getsize(cls.fbx_path) // (1024 * 1024)} MB)..."
        )
        cmds.file(new=True, force=True)
        cmds.file(
            cls.fbx_path,
            i=True,
            type="FBX",
            ignoreVersion=True,
            mergeNamespacesOnClash=False,
            options="fbx",
        )
        print("[realworld] FBX import complete.")

        # Discover animated objects — use batch listConnections for speed
        all_transforms = cmds.ls(type="transform", long=True) or []
        all_joints = cmds.ls(type="joint", long=True) or []
        candidates = all_transforms + all_joints

        # Batch: check which candidates have anim curve connections
        cls._all_animated = []
        for obj in candidates:
            curves = cmds.listConnections(obj, type="animCurve", source=True)
            if curves:
                cls._all_animated.append(obj)

        # Cap the test sample to avoid hanging on huge scenes
        MAX_SAMPLE = 200
        if len(cls._all_animated) > MAX_SAMPLE:
            random.seed(42)  # Reproducible sample
            cls._animated_objects = sorted(random.sample(cls._all_animated, MAX_SAMPLE))
        else:
            cls._animated_objects = list(cls._all_animated)

        # Save to a temp .ma for fast re-open
        temp_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "temp_tests"
        )
        os.makedirs(temp_dir, exist_ok=True)
        cls._cached_scene = os.path.join(temp_dir, "_cached_fbx_scene.ma")
        cmds.file(rename=cls._cached_scene)
        cmds.file(save=True, type="mayaAscii", force=True)
        print(f"[realworld] Cached scene: {cls._cached_scene}")
        print(
            f"[realworld] {len(cls._all_animated)} animated objects total, "
            f"sampling {len(cls._animated_objects)} for tests"
        )

    @classmethod
    def tearDownClass(cls):
        """Clean up the cached scene file."""
        try:
            if cls._cached_scene and os.path.isfile(cls._cached_scene):
                os.remove(cls._cached_scene)
        except OSError:
            pass
        super().tearDownClass()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _reload_cached_scene(self):
        """Re-open the cached scene (much faster than FBX import)."""

        cmds.file(self._cached_scene, open=True, force=True)
        return list(self._animated_objects)

    def _snapshot_positions(self, objects, frames):
        """Record world-space positions for objects at given frames.

        Returns:
            dict: {obj: {frame: (tx, ty, tz, rx, ry, rz)}}
        """

        attrs = ("tx", "ty", "tz", "rx", "ry", "rz")
        snap = {obj: {} for obj in objects}
        # Use getAttr(time=f) to query without changing currentTime —
        # avoids expensive scene evaluation on every time change.
        for obj in objects:
            for f in frames:
                try:
                    vals = tuple(cmds.getAttr(f"{obj}.{a}", time=f) for a in attrs)
                    snap[obj][f] = vals
                except Exception:
                    pass  # Some objects may not have all channels
        return snap

    def _compare_snapshots(self, before, after, tolerance=0.05, label=""):
        """Assert two snapshots match within tolerance."""
        drifted = []
        for obj in before:
            if obj not in after:
                continue
            for frame in before[obj]:
                if frame not in after[obj]:
                    continue
                b = before[obj][frame]
                a = after[obj][frame]
                for i, (bv, av) in enumerate(zip(b, a)):
                    if abs(bv - av) > tolerance:
                        attr = ("tx", "ty", "tz", "rx", "ry", "rz")[i]
                        drifted.append(
                            f"{obj}.{attr} frame {frame}: {bv:.4f} -> {av:.4f} "
                            f"(delta={abs(bv - av):.4f})"
                        )
        if drifted:
            summary = "\n  ".join(drifted[:20])
            extra = f"\n  ... and {len(drifted) - 20} more" if len(drifted) > 20 else ""
            self.fail(
                f"{label}Position drift detected ({len(drifted)} channels):\n"
                f"  {summary}{extra}"
            )

    def _get_sample_frames(self, count=10):
        """Return evenly spaced frames across the playback range."""

        start = int(cmds.playbackOptions(q=True, minTime=True))
        end = int(cmds.playbackOptions(q=True, maxTime=True))
        if end <= start:
            return [start]
        step = max(1, (end - start) // (count - 1))
        frames = list(range(start, end + 1, step))
        if end not in frames:
            frames.append(end)
        return frames

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    @skipUnlessExtended
    def test_realworld_optimize_keys_no_drift(self):
        """optimize_keys must not alter evaluated positions on a real FBX.

        Imports the FBX, snapshots positions at sample frames, runs
        optimize_keys (static curve removal + flat key removal), and
        verifies no position drift exceeds tolerance.
        """

        animated = self._reload_cached_scene()
        self.assertTrue(animated, "No animated objects found in FBX")

        frames = self._get_sample_frames(10)
        before = self._snapshot_positions(animated, frames)

        # Count curves before
        all_curves_before = cmds.ls(type="animCurve") or []

        AnimUtils.optimize_keys(
            animated,
            remove_static_curves=True,
            remove_flat_keys=True,
            simplify_keys=False,
            recursive=False,
            quiet=True,
        )

        all_curves_after = cmds.ls(type="animCurve") or []
        print(
            f"[realworld] optimize_keys: {len(all_curves_before)} curves -> "
            f"{len(all_curves_after)} curves"
        )

        after = self._snapshot_positions(animated, frames)
        self._compare_snapshots(before, after, tolerance=0.05, label="optimize_keys: ")

    @skipUnlessExtended
    def test_realworld_smart_bake_no_drift(self):
        """SmartBake + optimize_keys must not alter positions on a real FBX.

        End-to-end: imports FBX, smart-bakes constrained objects with
        delete_inputs + optimize_keys, verifies no position drift.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        animated = self._reload_cached_scene()
        self.assertTrue(animated, "No animated objects found in FBX")

        frames = self._get_sample_frames(10)
        before = self._snapshot_positions(animated, frames)

        baker = SmartBake(
            objects=[str(o) for o in animated],
            sample_by=1,
            preserve_outside_keys=True,
            optimize_keys=True,
            use_override_layer=False,
            delete_inputs=True,
        )

        analysis = baker.analyze()
        needs_bake = [obj for obj, data in analysis.items() if data.requires_bake]
        print(f"[realworld] SmartBake: {len(needs_bake)} objects require baking")

        if needs_bake:
            baker.bake(analysis)

        after = self._snapshot_positions(animated, frames)
        self._compare_snapshots(before, after, tolerance=0.05, label="SmartBake: ")

    @skipUnlessExtended
    def test_realworld_snap_and_tie_no_drift(self):
        """snap_keys_to_frames + tie_keyframes must not break animation.

        Imports FBX, snapshots positions, runs snap then tie, and
        verifies positions remain within tolerance.
        """

        animated = self._reload_cached_scene()
        self.assertTrue(animated, "No animated objects found in FBX")

        frames = self._get_sample_frames(10)
        before = self._snapshot_positions(animated, frames)

        AnimUtils.snap_keys_to_frames(animated)

        start = int(cmds.playbackOptions(q=True, minTime=True))
        end = int(cmds.playbackOptions(q=True, maxTime=True))
        AnimUtils.tie_keyframes(animated, custom_range=(start, end))

        after = self._snapshot_positions(animated, frames)
        # Slightly looser tolerance for snap+tie (sub-frame keys shift)
        self._compare_snapshots(before, after, tolerance=0.1, label="snap+tie: ")

    @skipUnlessExtended
    def test_realworld_full_export_pipeline_no_drift(self):
        """Full export pipeline (SmartBake → optimize → snap → tie) must preserve positions.

        Runs the same task sequence as TaskManager in the real exporter.
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake

        animated = self._reload_cached_scene()
        self.assertTrue(animated, "No animated objects found in FBX")

        frames = self._get_sample_frames(15)
        before = self._snapshot_positions(animated, frames)

        obj_strs = [str(o) for o in animated]

        # Step 1: SmartBake
        baker = SmartBake(
            objects=obj_strs,
            sample_by=1,
            preserve_outside_keys=True,
            optimize_keys=True,
            use_override_layer=False,
            delete_inputs=True,
        )
        analysis = baker.analyze()
        if any(d.requires_bake for d in analysis.values()):
            baker.bake(analysis)

        # Step 2: Snap keys to whole frames
        AnimUtils.snap_keys_to_frames(obj_strs)

        # Step 3: Tie keyframes
        start = int(cmds.playbackOptions(q=True, minTime=True))
        end = int(cmds.playbackOptions(q=True, maxTime=True))
        AnimUtils.tie_keyframes(obj_strs, custom_range=(start, end))

        after = self._snapshot_positions(animated, frames)
        # snap_keys_to_frames shifts sub-frame keys to whole frames,
        # which changes spline interpolation over long arcs (e.g. a
        # wheel with ±120° keys shifted by 0.4–0.8 frames can drift
        # ~1.1° at intermediate frames).  Use a tolerance that still
        # catches real corruption (the 6.5° tangent-lock bug) while
        # accepting inherent snap drift.
        self._compare_snapshots(before, after, tolerance=1.5, label="full-pipeline: ")

        # Also verify no sub-frame keys remain
        for obj in obj_strs:
            curves = cmds.listConnections(obj, type="animCurve", source=True) or []
            for curve in curves:
                keys = cmds.keyframe(curve, q=True, timeChange=True) or []
                for k in keys:
                    self.assertEqual(
                        k,
                        round(k),
                        f"Sub-frame key at {k} on {curve} after full pipeline",
                    )

    @skipUnlessExtended
    def test_realworld_curve_stats(self):
        """Print scene statistics for the real FBX (informational, always passes).

        Useful for verifying the file imported correctly and understanding
        the complexity of the test scene.
        """

        animated = self._reload_cached_scene()

        all_curves = cmds.ls(type="animCurve") or []
        all_transforms = cmds.ls(type="transform", long=True) or []
        all_joints = cmds.ls(type="joint", long=True) or []
        constraints = cmds.ls(type="constraint") or []

        start = cmds.playbackOptions(q=True, minTime=True)
        end = cmds.playbackOptions(q=True, maxTime=True)

        total_keys = 0
        for curve in all_curves:
            total_keys += cmds.keyframe(curve, q=True, keyframeCount=True) or 0

        print(f"\n{'=' * 60}")
        print(f"Real-World FBX Stats: {os.path.basename(self.fbx_path)}")
        print(f"{'=' * 60}")
        print(f"  Transforms:    {len(all_transforms)}")
        print(f"  Joints:        {len(all_joints)}")
        print(f"  Animated objs: {len(animated)}")
        print(f"  Anim curves:   {len(all_curves)}")
        print(f"  Total keys:    {total_keys}")
        print(f"  Constraints:   {len(constraints)}")
        print(f"  Frame range:   {start} - {end}")
        print(f"{'=' * 60}\n")


class TestSceneHasAnimation(MayaTkTestCase):
    """Tests for AnimUtils.scene_has_animation (playblast early-exit guard)."""

    def test_empty_scene_has_no_animation(self):
        """A scene with geometry but no keys reports no animation."""
        cmds.polyCube(name="static_cube")
        self.assertFalse(AnimUtils.scene_has_animation())

    def test_keyed_transform_is_animation(self):
        """A time-keyed transform attribute counts as animation."""
        cube = cmds.polyCube(name="moving_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(cube, attribute="translateX", time=10, value=10)
        self.assertTrue(AnimUtils.scene_has_animation())

    def test_keyed_non_transform_is_animation(self):
        """Non-transform time animation (e.g. a keyed visibility/shape attr) still counts.

        This is the behavior that distinguishes it from the transform-scoped
        ``ShotStore.has_animation`` — a camera/blendshape/material-only animated
        scene must not be treated as static by the playblast guard.
        """
        cam = cmds.camera()[0]
        cam_shape = cmds.listRelatives(cam, shapes=True)[0]
        cmds.setKeyframe(cam_shape, attribute="focalLength", time=1, value=35)
        cmds.setKeyframe(cam_shape, attribute="focalLength", time=10, value=80)
        self.assertTrue(AnimUtils.scene_has_animation())

    def test_an_expression_that_reads_time_is_animation(self):
        """Motion with no curve at all: an expression that reads time is wired to
        the scene's time node, and a playblast captures what it moves."""
        cube = cmds.polyCube(name="expr_cube")[0]
        cmds.expression(s=f"{cube}.translateY = sin(time);")
        self.assertFalse(
            cmds.ls(type=["animCurveTL", "animCurveTA", "animCurveTU", "animCurveTT"])
        )
        self.assertTrue(AnimUtils.scene_has_animation())

    def test_a_records_carrier_is_not_animation(self):
        """The private records carrier is wired to the time node by a message
        plug (``DataNodes``: its keep-alive input), which carries no value:
        a scene holding it and nothing else that reads time is a still.
        Before (2026-12-06, review), any scene that had stored a shot, a key
        stash or a bake session read as animated, and Smart Bake baked an
        unvetted driver over the whole range there. Added: 2026-12-06"""
        from mayatk.node_utils.data_nodes import DataNodes

        cmds.polyCube(name="still_cube")
        DataNodes.ensure_internal()
        self.assertFalse(AnimUtils.scene_has_animation())

    def test_a_constraint_alone_is_not_animation(self):
        """A driver with nothing behind it that reads time holds one pose."""
        target = cmds.spaceLocator(name="target_LOC")[0]
        cube = cmds.polyCube(name="pinned_cube")[0]
        cmds.parentConstraint(target, cube)
        self.assertFalse(AnimUtils.scene_has_animation())

    def test_driven_key_only_is_not_time_animation(self):
        """A set-driven key (animCurveU*) is driver-based, not time-based, so it does
        not count as animation a playblast would capture."""
        driver = cmds.polyCube(name="driver_cube")[0]
        driven = cmds.polySphere(name="driven_sphere")[0]
        cmds.setDrivenKeyframe(
            f"{driven}.translateX",
            currentDriver=f"{driver}.translateY",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{driven}.translateX",
            currentDriver=f"{driver}.translateY",
            driverValue=10,
            value=10,
        )
        # No time-input curves exist — only animCurveU* driven curves.
        self.assertFalse(
            cmds.ls(type=["animCurveTL", "animCurveTA", "animCurveTU", "animCurveTT"])
        )
        self.assertFalse(AnimUtils.scene_has_animation())


class TestKeyQueries(MayaTkTestCase):
    """``has_keyframes`` / ``keyframe_range``: the yes/no and the ends of an
    animation without listing its keys (2026-09-14). After a bake a
    production export's 2,000 curves carry 2.18 M keys, and listing them to
    answer either question cost 12 s."""

    def _rig(self):
        still = cmds.polyCube(name="kq_still")[0]
        a = cmds.polyCube(name="kq_a")[0]
        for t in (1, 9, 17):
            cmds.setKeyframe(a, attribute="translateX", time=t, value=t)
        b = cmds.polyCube(name="kq_b")[0]
        for t in (-3, 20.5):
            cmds.setKeyframe(b, attribute="rotateY", time=t, value=t)
        return still, a, b

    def test_has_keyframes_is_a_count_not_a_listing(self):
        still, a, b = self._rig()
        self.assertFalse(AnimUtils.has_keyframes([still]))
        self.assertFalse(AnimUtils.has_keyframes([]))
        self.assertTrue(AnimUtils.has_keyframes([still, a]))
        curves = cmds.keyframe(b, query=True, name=True)
        self.assertTrue(AnimUtils.has_keyframes(curves), "curves given directly")
        # Wired curves answer with no command at all (the next test pins that),
        # so the count is pinned where the command IS asked: behind a layer.
        layered = cmds.polyCube(name="kq_count_layered")[0]
        plug = f"{layered}.translateX"
        for t in (0, 100):
            cmds.setKeyframe(plug, time=t, value=t)
        layer = cmds.animLayer("kq_count_override", override=True)
        cmds.animLayer(layer, edit=True, attribute=plug)
        cmds.setKeyframe(plug, time=50, value=1.0, animLayer=layer)
        with patch("maya.cmds.keyframe", wraps=cmds.keyframe) as spy:
            self.assertTrue(AnimUtils.has_keyframes([still, layered]))
        self.assertTrue(spy.call_args_list, "the layered channel was never asked")
        for call in spy.call_args_list:
            self.assertNotIn("timeChange", call.kwargs, "the keys were listed")
            self.assertTrue(call.kwargs.get("keyframeCount"), call)

    def test_keyframe_range_matches_the_full_listing(self):
        still, a, b = self._rig()
        self.assertEqual(AnimUtils.keyframe_range([still, a, b]), (-3.0, 20.5))
        self.assertEqual(
            AnimUtils.keyframe_range([still, a, b]),
            AnimUtils.get_keyframe_times([still, a, b], as_range=True),
        )
        curves = cmds.keyframe([a, b], query=True, name=True)
        self.assertEqual(AnimUtils.keyframe_range(curves), (-3.0, 20.5))
        # findKeyframe on a keyless set answers the CURRENT time: gated.
        cmds.currentTime(500)
        self.assertIsNone(AnimUtils.keyframe_range([still]))
        self.assertIsNone(AnimUtils.keyframe_range([]))

    def test_wired_curves_are_answered_by_the_curves_not_the_command(self):
        """``keyframeCount`` and ``findKeyframe`` walk every key the objects
        carry -- 2.1 s to count and 3.7 s to seek both ends over a 2,000-curve
        override layer, 12.4 s of a production export (2026-09-14) -- while a
        curve knows its own first and last key. A curve wired straight onto
        its plug needs no command at all."""
        still, a, b = self._rig()
        with (
            patch("maya.cmds.keyframe", wraps=cmds.keyframe) as spy,
            patch("maya.cmds.findKeyframe", wraps=cmds.findKeyframe) as seek,
        ):
            self.assertEqual(AnimUtils.keyframe_range([still, a, b]), (-3.0, 20.5))
            self.assertTrue(AnimUtils.has_keyframes([still, a, b]))
            self.assertFalse(AnimUtils.has_keyframes([still]))
        spy.assert_not_called()
        seek.assert_not_called()

    def test_a_layered_channel_answers_as_keyframe_reads_it(self):
        """Behind a layer blend ``keyframe`` resolves each plug to its TOP
        layer's curve and never to the base (measured 2026-09-14: base keys
        0-100 under an override keyed 80-120 read 80-120), so the queries
        resolve through the command and answer from those curves."""
        cube = cmds.polyCube(name="kq_layered")[0]
        plug = f"{cube}.translateX"
        for t in (0, 100):
            cmds.setKeyframe(plug, time=t, value=t)
        layer = cmds.animLayer("kq_override", override=True)
        cmds.animLayer(layer, edit=True, attribute=plug)
        for t in (80, 120):
            cmds.setKeyframe(plug, time=t, value=1.0, animLayer=layer)
        times = cmds.keyframe(cube, query=True, timeChange=True)
        self.assertEqual((min(times), max(times)), (80.0, 120.0), "fixture")
        self.assertEqual(AnimUtils.keyframe_range([cube]), (80.0, 120.0))
        self.assertTrue(AnimUtils.has_keyframes([cube]))

    def test_curve_key_spans_answers_each_window_from_the_curves(self):
        """``(start, end)`` is inclusive and ``None`` unbounded; a window no
        key falls inside -- past the ends, or in a gap between two keys --
        answers ``None``; a driven key's inputs are driver values, not frames,
        so its curve is no timeline and is skipped."""
        still, a, b = self._rig()  # a keyed at 1, 9, 17; b at -3, 20.5
        curves = cmds.keyframe([a, b], query=True, name=True)
        driver = cmds.polyCube(name="kq_driver")[0]
        for driver_value in (-50.0, 50.0):
            cmds.setDrivenKeyframe(
                f"{still}.translateZ",
                currentDriver=f"{driver}.translateY",
                driverValue=driver_value,
                value=1.0,
            )
        curves += cmds.listConnections(
            f"{still}.translateZ", source=True, destination=False, type="animCurve"
        )
        windows = [(None, None), (1, 17), (1.5, 8.9), (2, 20.5), (21, None)]
        windows += [(None, -3), (10, 16)]
        self.assertEqual(
            AnimUtils.curve_key_spans(curves, windows),
            [(-3.0, 20.5), (1.0, 17.0), None, (9.0, 20.5), None, (-3.0, -3.0), None],
        )
        self.assertEqual(AnimUtils.curve_key_spans([], [(None, None)]), [None])


class TestSnapshotAndRestoreCurves(MayaTkTestCase):
    """``snapshot_curves`` / ``restore_curves`` — the Animation Output gate's mechanism.

    An export is an act of publishing, and until the gate existed it silently
    rewrote the artist's curves: optimize DELETES static curves and redundant
    keys, snap MOVES every key, tie inserts bookends through an API that
    bypasses the undo queue. These pin that a destructive pass can be undone
    EXACTLY, which is what lets those tasks stay on by default.
    """

    def _keyed(self, name="snap_cube", attr="translateX"):
        cube = cmds.polyCube(name=name)[0]
        for t, v in ((1, 0.0), (7, 5.0), (13.5, -2.0), (20, 8.0)):
            cmds.setKeyframe(f"{cube}.{attr}", time=t, value=v)
        return cube

    def _curve_state(self, plug):
        """Everything a restore has to reproduce: times, values, tangents."""
        return {
            "times": cmds.keyframe(plug, query=True, timeChange=True) or [],
            "values": cmds.keyframe(plug, query=True, valueChange=True) or [],
            "in_tangents": cmds.keyTangent(plug, query=True, inTangentType=True) or [],
            "out_tangents": cmds.keyTangent(plug, query=True, outTangentType=True)
            or [],
        }

    def test_deleted_and_edited_keys_both_come_back(self):
        """The two shapes the export tasks produce: mutation and deletion."""
        moved = self._keyed("restore_moved")
        # A static curve — one value on every key — is what optimize_keys
        # DELETES outright, so this object carries exactly that one curve.
        static = cmds.polyCube(name="restore_static")[0]
        for t in (1, 20):
            cmds.setKeyframe(f"{static}.translateY", time=t, value=3.0)
        before_moved = self._curve_state(f"{moved}.translateX")
        static_curve = (
            cmds.keyframe(f"{static}.translateY", query=True, name=True) or []
        )[0]
        static_uuid = cmds.ls(static_curve, uuid=True)[0]

        snapshot = AnimUtils.snapshot_curves([moved, static])

        # Mutate one curve destructively and delete the other's outright.
        cmds.keyframe(f"{moved}.translateX", edit=True, relative=True, timeChange=4.0)
        cmds.cutKey(f"{moved}.translateX", time=(7, 9), clear=True)
        cmds.delete(static_curve)
        self.assertNotEqual(
            self._curve_state(f"{moved}.translateX")["times"], before_moved["times"]
        )
        self.assertFalse(cmds.keyframe(f"{static}.translateY", query=True, name=True))

        restored = AnimUtils.restore_curves(snapshot)

        self.assertEqual(restored, 2)
        self.assertEqual(self._curve_state(f"{moved}.translateX"), before_moved)
        # The deleted curve is rebuilt and driving its plug again -- as the same
        # node to anything holding its UUID (a production restore check found
        # the 21 static curves optimize deletes back under new ones).
        self.assertEqual(
            cmds.keyframe(f"{static}.translateY", query=True, timeChange=True),
            [1.0, 20.0],
        )
        rebuilt = cmds.keyframe(f"{static}.translateY", query=True, name=True)[0]
        self.assertEqual(cmds.ls(rebuilt, uuid=True)[0], static_uuid)

    def test_the_restore_swaps_the_stash_in_for_an_ordinary_curve(self):
        """After a bake the live curve is dense, and pasting the stash over it
        is per-key work on the DENSE keys (measured 47 ms a curve, 94 s of a
        production export's restore; 2026-09-14). An ordinary curve --
        unreferenced, unlocked, wired only by ``input`` and ``output`` -- is
        put back by wiring the stash in its place: content exact, same name,
        same UUID, same plugs, nothing pasted. The UUID is the identity other
        restores hold: the scene exporter's flatten deletes its fitted curves
        by UUID after this runs, and a stash under a new one left them wired
        to the rig."""
        cube = self._keyed("restore_swap")
        plug = f"{cube}.translateX"
        before = self._curve_state(plug)
        old_curve = cmds.keyframe(plug, query=True, name=True)[0]
        old_uuid = cmds.ls(old_curve, uuid=True)[0]
        snapshot = AnimUtils.snapshot_curves([cube])
        cmds.setKeyframe(plug, time=[float(f) for f in range(1, 400)], value=0.5)
        cmds.keyTangent(
            plug, edit=True, inTangentType="linear", outTangentType="linear"
        )
        with patch("maya.cmds.pasteKey", wraps=cmds.pasteKey) as paste:
            self.assertEqual(AnimUtils.restore_curves(snapshot), 1)
        paste.assert_not_called()
        self.assertEqual(self._curve_state(plug), before)
        curve = cmds.keyframe(plug, query=True, name=True)[0]
        self.assertEqual(curve, old_curve, "the stash took the live curve's name")
        self.assertEqual(
            cmds.ls(curve, uuid=True)[0], old_uuid, "and the live curve's UUID"
        )
        self.assertEqual(
            cmds.listConnections(
                f"{curve}.output", plugs=True, source=False, destination=True
            ),
            [plug],
        )
        self.assertFalse(cmds.ls("*__snapshot*"), "no stash left behind")

    def test_a_locked_curve_is_restored_in_place(self):
        """A node that cannot be deleted (locked here; a referenced curve is
        the production case) keeps the in-place paste, and its identity."""
        cube = self._keyed("restore_locked")
        plug = f"{cube}.translateX"
        before = self._curve_state(plug)
        curve = cmds.keyframe(plug, query=True, name=True)[0]
        uuid = cmds.ls(curve, uuid=True)[0]
        snapshot = AnimUtils.snapshot_curves([cube])
        cmds.keyframe(plug, edit=True, relative=True, timeChange=4.0)
        cmds.lockNode(curve, lock=True)
        try:
            with patch("maya.cmds.pasteKey", wraps=cmds.pasteKey) as paste:
                self.assertEqual(AnimUtils.restore_curves(snapshot), 1)
            paste.assert_called_once()
        finally:
            cmds.lockNode(curve, lock=False)
        self.assertEqual(self._curve_state(plug), before)
        self.assertEqual(cmds.ls(curve, uuid=True)[0], uuid, "the same node")
        self.assertFalse(cmds.ls("*__snapshot*"))

    def test_a_curve_driving_a_locked_plug_keeps_every_plug(self):
        """The swap rewires each plug the curve drives before deleting it, and
        a locked destination refuses the connection partway: with the curve
        driving translateY and a locked translateX (listed in that order),
        translateY moved to the stash, translateX raised, the in-place paste
        ran, and the cleanup deleted the stash -- translateY lost its
        animation (measured 2026-09-14). A curve with a locked destination is
        restored in place and still drives every plug it drove."""
        cube = self._keyed("restore_locked_plug")
        curve = cmds.keyframe(f"{cube}.translateX", query=True, name=True)[0]
        cmds.connectAttr(f"{curve}.output", f"{cube}.translateY")
        cmds.setAttr(f"{cube}.translateX", lock=True)
        before = self._curve_state(curve)
        snapshot = AnimUtils.snapshot_curves([cube])
        cmds.keyframe(curve, edit=True, relative=True, timeChange=4.0)

        self.assertEqual(AnimUtils.restore_curves(snapshot), 1)

        for plug in (f"{cube}.translateX", f"{cube}.translateY"):
            self.assertEqual(
                cmds.listConnections(plug, source=True, destination=False),
                [curve],
                plug,
            )
        self.assertEqual(self._curve_state(curve), before)
        self.assertFalse(cmds.ls("*__snapshot*"))

    def test_a_curve_with_a_membership_connection_is_restored_in_place(self):
        """A connection the swap would drop (anything but ``input`` /
        ``output``: here a message wire, the shape of a set membership)
        keeps the in-place paste, and the wire."""
        cube = self._keyed("restore_member")
        plug = f"{cube}.translateX"
        curve = cmds.keyframe(plug, query=True, name=True)[0]
        holder = cmds.createNode("network", name="restore_holder")
        cmds.addAttr(holder, longName="curve", attributeType="message")
        cmds.connectAttr(f"{curve}.message", f"{holder}.curve")
        before = self._curve_state(plug)
        snapshot = AnimUtils.snapshot_curves([cube])
        cmds.keyframe(plug, edit=True, relative=True, timeChange=4.0)
        with patch("maya.cmds.pasteKey", wraps=cmds.pasteKey) as paste:
            self.assertEqual(AnimUtils.restore_curves(snapshot), 1)
        paste.assert_called_once()
        self.assertEqual(self._curve_state(plug), before)
        self.assertEqual(cmds.listConnections(f"{holder}.curve"), [curve])

    def test_a_curve_rebuilt_under_its_name_comes_back_under_its_own_uuid(self):
        """A pass that CLEARS a channel and keys it again -- the render-opacity
        preparer's ``cutKey -clear`` then ``setKeyframe`` -- leaves a new node
        under the old name. The restore hands back the UUID the snapshot
        recorded on both paths: the swap used to adopt the live node's, and a
        production restore check found the preparer's rebuilt visibility curve
        back under a new UUID (2026-09-14); the paste keeps the live node, which
        IS the rebuild."""
        swapped, pasted = self._keyed("rebuilt_swap"), self._keyed("rebuilt_paste")
        cubes = (swapped, pasted)
        uuids = {
            cube: cmds.ls(
                cmds.keyframe(f"{cube}.translateX", query=True, name=True)[0],
                uuid=True,
            )[0]
            for cube in cubes
        }
        before = {cube: self._curve_state(f"{cube}.translateX") for cube in cubes}
        snapshot = AnimUtils.snapshot_curves(list(cubes))
        for cube in cubes:
            cmds.cutKey(f"{cube}.translateX", clear=True)
            cmds.setKeyframe(f"{cube}.translateX", time=3, value=1.0)
            rebuilt = cmds.keyframe(f"{cube}.translateX", query=True, name=True)[0]
            self.assertNotEqual(cmds.ls(rebuilt, uuid=True)[0], uuids[cube])
        # A wire only the in-place paste keeps, so the second cube takes it.
        holder = cmds.createNode("network", name="rebuilt_holder")
        cmds.addAttr(holder, longName="curve", attributeType="message")
        cmds.connectAttr(f"{rebuilt}.message", f"{holder}.curve")

        self.assertEqual(AnimUtils.restore_curves(snapshot), 2)

        for cube in cubes:
            plug = f"{cube}.translateX"
            self.assertEqual(self._curve_state(plug), before[cube])
            curve = cmds.keyframe(plug, query=True, name=True)[0]
            self.assertEqual(cmds.ls(curve, uuid=True)[0], uuids[cube], cube)
        self.assertEqual(cmds.listConnections(f"{holder}.curve"), [rebuilt])

    def test_the_snapshot_is_one_batched_duplicate(self):
        """2,000 per-curve duplicates were 19 s of a production export; one
        call is the same nodes, each still named for what it is."""
        cube = self._keyed("restore_batch")
        other = self._keyed("restore_batch2", attr="translateZ")
        with patch("maya.cmds.duplicate", wraps=cmds.duplicate) as dup:
            snapshot = AnimUtils.snapshot_curves([cube, other])
        self.assertEqual(dup.call_count, 1)
        self.assertEqual(len(snapshot["records"]), 2)
        for record in snapshot["records"]:
            self.assertIn("__snapshot", record["stash"], record)
            self.assertTrue(cmds.objExists(record["stash"]))
        self.assertEqual(AnimUtils.restore_curves(snapshot), 2)

    def test_the_stash_nodes_do_not_outlive_the_restore(self):
        """A leaked stash is a curve-shaped node sitting in the artist's scene."""
        cube = self._keyed("restore_leak")
        before = set(cmds.ls(type="animCurve"))

        AnimUtils.restore_curves(AnimUtils.snapshot_curves([cube]))

        self.assertEqual(set(cmds.ls(type="animCurve")), before)

    def test_tangents_and_weights_survive(self):
        """`replaceCompletely` has to carry the tangent shape, not just the keys."""
        cube = self._keyed("restore_tangents")
        plug = f"{cube}.translateX"
        cmds.keyTangent(plug, edit=True, weightedTangents=True)
        cmds.keyTangent(
            plug, edit=True, time=(7,), inTangentType="linear", outTangentType="step"
        )
        before = self._curve_state(plug)

        snapshot = AnimUtils.snapshot_curves([cube])
        cmds.keyTangent(plug, edit=True, inTangentType="auto", outTangentType="auto")
        AnimUtils.restore_curves(snapshot)

        self.assertEqual(self._curve_state(plug), before)
        self.assertTrue(cmds.keyTangent(plug, query=True, weightedTangents=True)[0])

    def test_a_child_of_the_named_object_is_captured(self):
        """Export sets name roots; the animation is on their descendants."""
        group = cmds.group(empty=True, name="restore_root")
        child = self._keyed("restore_child")
        cmds.parent(child, group)
        plug = f"{group}|{child}.translateX"
        before = self._curve_state(plug)

        snapshot = AnimUtils.snapshot_curves([group])
        cmds.cutKey(plug, clear=True)

        self.assertEqual(AnimUtils.restore_curves(snapshot), 1)
        self.assertEqual(self._curve_state(plug), before)

    def test_a_failed_rename_does_not_cost_the_restored_curve(self):
        """The rename is cosmetic; the reconnect IS the restore.

        Marking the stash consumed only after the rename meant a rename that
        raised fell through to the cleanup and DELETED the curve just wired
        back in — and the original was already gone, so the animation would be
        lost outright. Data loss on an error path, which is the one place it
        must not happen.
        """
        cube = self._keyed("restore_rename")
        plug = f"{cube}.translateX"
        before = self._curve_state(plug)
        snapshot = AnimUtils.snapshot_curves([cube])
        cmds.delete(cmds.keyframe(plug, query=True, name=True)[0])

        with patch.object(cmds, "rename", side_effect=RuntimeError("locked name")):
            restored = AnimUtils.restore_curves(snapshot)

        self.assertEqual(restored, 1)
        self.assertEqual(self._curve_state(plug), before, "the curve was destroyed")

    def test_an_unanimated_set_snapshots_and_restores_as_a_no_op(self):
        """The gate runs on every export, most of which have nothing to protect."""
        cube = cmds.polyCube(name="restore_static_only")[0]
        snapshot = AnimUtils.snapshot_curves([cube])
        self.assertEqual(snapshot["records"], [])
        self.assertEqual(AnimUtils.restore_curves(snapshot), 0)
        self.assertEqual(AnimUtils.restore_curves(None), 0)


class TestAuditRegressionFixes(MayaTkTestCase):
    """Regression tests for the 2026-07 anim_utils audit fixes.

    Each test pins a confirmed bug: it fails on the pre-fix code and
    must keep passing after.
    """

    # ---- parse_time_range -------------------------------------------------

    def test_parse_time_range_accepts_float_frame(self):
        """A float frame must map to (t, t) — falling through to None made
        delete_keys(time=10.5) wipe the ENTIRE timeline."""
        self.assertEqual(AnimUtils.parse_time_range(10.5), (10.5, 10.5))
        self.assertEqual(AnimUtils.parse_time_range(10), (10, 10))

    def test_delete_keys_float_frame_deletes_only_that_frame(self):
        cube = cmds.polyCube(name="del_float_cube")[0]
        for f in (1.0, 10.5, 20.0):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=f)
        AnimUtils.delete_keys([cube], "translateX", time=10.5)
        remaining = cmds.keyframe(f"{cube}.translateX", query=True, timeChange=True)
        self.assertEqual(remaining, [1.0, 20.0])

    # ---- get_frame_ranges ------------------------------------------------

    def test_get_frame_ranges_precision_zero_no_crash(self):
        """precision=0 raised ZeroDivisionError via round(value / 0)."""
        cube = cmds.polyCube(name="range_prec_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=10, v=5)
        ranges = AnimUtils.get_frame_ranges([cube], precision=0)
        self.assertEqual(ranges[cube], [(1.0, 10.0)])

    # ---- selected-keys moves ----------------------------------------------

    def test_move_selected_keys_leaves_unselected_in_span(self):
        """Non-contiguous graph-editor selection: the unselected key
        between two selected keys must NOT move (a (min, max) range edit
        dragged it along)."""
        cube = cmds.polyCube(name="move_sel_cube")[0]
        for f, v in ((1, 0.0), (5, 5.0), (10, 0.0)):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=v)
        cmds.selectKey(clear=True)
        cmds.selectKey(f"{cube}.translateX", add=True, time=(1, 1))
        cmds.selectKey(f"{cube}.translateX", add=True, time=(10, 10))

        AnimUtils.move_keys_to_frame(
            frame=21, objects=[cube], selected_keys_only=True, align="start"
        )
        times = cmds.keyframe(f"{cube}.translateX", query=True, timeChange=True)
        # Unselected key at 5 stays; selected keys moved by +20.
        self.assertIn(5.0, times)
        self.assertIn(21.0, times)
        self.assertIn(30.0, times)

    def test_move_selected_keys_mixed_object_selection_no_crash(self):
        """Objects without selected keys returned None from the per-object
        query and crashed iteration with TypeError."""
        keyed = cmds.polyCube(name="move_mix_keyed")[0]
        unkeyed = cmds.polyCube(name="move_mix_unkeyed")[0]
        cmds.setKeyframe(keyed, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(keyed, attribute="translateX", t=10, v=5)
        cmds.selectKey(clear=True)
        cmds.selectKey(f"{keyed}.translateX", add=True, time=(1, 10))

        result = AnimUtils.move_keys_to_frame(
            frame=50,
            objects=[keyed, unkeyed],
            selected_keys_only=True,
            align="start",
        )
        self.assertNotEqual(result, False)
        times = cmds.keyframe(f"{keyed}.translateX", query=True, timeChange=True)
        self.assertEqual(min(times), 50.0)

    # ---- get_redundant_flat_keys undoability -------------------------------

    def test_redundant_flat_key_removal_is_undoable(self):
        """The om2 rebuild bypassed the undo queue — cmds.undo() left the
        keys permanently deleted."""
        cube = cmds.polyCube(name="flat_undo_cube")[0]
        # 5-key flat run: interior 3 keys are redundant.
        for f in (1, 5, 10, 15, 20):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=3.0)
        plug = f"{cube}.translateX"
        self.assertEqual(cmds.keyframe(plug, query=True, keyframeCount=True), 5)

        result = AnimUtils.get_redundant_flat_keys([cube], remove=True)
        self.assertTrue(result)
        self.assertEqual(cmds.keyframe(plug, query=True, keyframeCount=True), 2)

        cmds.undo()
        self.assertEqual(
            cmds.keyframe(plug, query=True, keyframeCount=True),
            5,
            "undo must restore the removed flat keys",
        )

    def test_redundant_flat_key_removal_locked_attr(self):
        """A locked driven attribute must not abort the removal — curve-node
        edits are lock-independent, and the lock must survive untouched.
        NOTE: keyframe QUERIES on a locked plug return 0, so assertions go
        through the curve node."""
        cube = cmds.polyCube(name="flat_lock_cube")[0]
        for f in (1, 5, 10, 15, 20):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=3.0)
        plug = f"{cube}.translateX"
        curve = cmds.listConnections(plug, type="animCurve")[0]
        cmds.setAttr(plug, lock=True)
        try:
            AnimUtils.get_redundant_flat_keys([cube], remove=True)
            self.assertEqual(cmds.keyframe(curve, query=True, keyframeCount=True), 2)
            self.assertTrue(cmds.getAttr(plug, lock=True), "lock must be restored")
        finally:
            cmds.setAttr(plug, lock=False)

    # ---- set_keys_for_attributes --------------------------------------------

    def test_set_keys_for_attributes_float_time(self):
        """A float scalar target_times was rejected (only int was wrapped)."""
        cube = cmds.polyCube(name="set_float_cube")[0]
        AnimUtils.set_keys_for_attributes([cube], target_times=7.5, translateX=3.0)
        times = cmds.keyframe(f"{cube}.translateX", query=True, timeChange=True)
        self.assertEqual(times, [7.5])

    # ---- _shift_key_times helper ----------------------------------------------

    def test_shift_key_times_moves_only_given_times(self):
        cube = cmds.polyCube(name="shift_helper_cube")[0]
        for f in (1, 5, 10):
            cmds.setKeyframe(cube, attribute="translateX", t=f, v=float(f))
        curve = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        moved = AnimUtils._shift_key_times(curve, [1.0, 10.0], 20.0)
        self.assertEqual(moved, 2)
        times = cmds.keyframe(curve, query=True, timeChange=True)
        self.assertEqual(sorted(times), [5.0, 21.0, 30.0])

    # ---- add_intermediate_keys -------------------------------------------------

    def test_add_intermediate_keys_restores_playhead(self):
        cube = cmds.polyCube(name="interm_cube")[0]
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=10, v=9)
        cmds.currentTime(3, edit=True)
        AnimUtils.add_intermediate_keys([cube], include_flat=True)
        self.assertEqual(cmds.currentTime(query=True), 3.0)

    # ---- _parse_ignore_patterns whitespace handling -------------------------

    def test_parse_ignore_patterns_strips_whitespace(self):
        """The old segment_keys implementation stripped whitespace from each
        CSV pattern before lowercasing; _parse_ignore_patterns lowercased but
        never stripped, so a whitespace-padded pattern (e.g. from a
        comma-split UI field: 'translateX, translateY') failed to match."""
        from mayatk.anim_utils._anim_utils import _AnimUtilsInternal

        full, simple = _AnimUtilsInternal._parse_ignore_patterns(
            [" translateX ", "  pCube1.translateY  ", "   ", ""]
        )
        self.assertIn(
            "translatex", full, "leading/trailing whitespace must be stripped"
        )
        self.assertIn("pcube1.translatey", full)
        self.assertIn("translatex", simple)
        self.assertIn("translatey", simple)
        # Whitespace-only / empty patterns must not produce a bogus "" entry.
        self.assertNotIn("", full)
        self.assertNotIn("", simple)

    # ---- bake ---------------------------------------------------------------

    def test_bake_names_only_what_bakeresults_keyed(self):
        """``bakeResults`` returns the number of channels it keyed: 0 for an
        IK chain's solved rotations outside a ``simulation`` bake (measured).
        Bug: ``bake`` took that return for None and named every object it
        handed over, so its caller reported the chain baked. Fixed: 2026-12-03"""
        cmds.select(clear=True)
        j1 = cmds.joint(position=(0, 0, 0))
        j2 = cmds.joint(position=(2, 0, 0))
        j3 = cmds.joint(position=(4, 0, 0))
        handle = cmds.ikHandle(startJoint=j1, endEffector=j3)[0]
        cmds.setKeyframe(handle, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(handle, attribute="translateY", time=10, value=3)
        rotations = ["rx", "ry", "rz"]
        self.assertEqual(
            AnimUtils.bake([j1, j2], attributes=rotations, time_range=(1, 10)), []
        )
        self.assertEqual(
            AnimUtils.bake(
                [j1, j2], attributes=rotations, time_range=(1, 10), simulation=True
            ),
            [j1, j2],
        )

    def test_bake_keys_a_still_motion_path_where_the_path_holds_it(self):
        """A plain ``bakeResults`` reads each plug at its frames in a time
        context, where a network nothing animates and the scene never
        evaluated answers its unset value: a still motion path, whose
        translate loops back through ``transMinusRotatePivot``. Bug: the rider
        the path holds at x 5 was keyed at 0, every frame, with or without
        attributes named. Fixed: 2026-12-03"""
        for attributes in (["tx"], None):
            with self.subTest(attributes=attributes):
                cmds.file(new=True, force=True)
                curve = cmds.curve(degree=1, point=[(0, 0, 0), (10, 0, 0)])
                rider = cmds.polyCube(name="rider")[0]
                path = cmds.pathAnimation(
                    rider, curve, fractionMode=True, startTimeU=1, endTimeU=10
                )
                cmds.cutKey(path, attribute="uValue")
                cmds.setAttr(f"{path}.uValue", 0.5)
                AnimUtils.bake([rider], attributes=attributes, time_range=(1, 3))
                self.assertEqual(
                    cmds.keyframe(f"{rider}.tx", query=True, valueChange=True),
                    [5.0, 5.0, 5.0],
                )


class TestUndoContract(MayaTkTestCase):
    """A key edit is ONE undo step: it reverts exactly, redoes exactly, and leaves
    the edit before it alone -- its OpenMaya writes included (``UndoRecorder``).

    Measured 2026-09-14, before the recorder: after ``optimize_keys`` one undo
    left the optimized curves as they were and reverted the previous edit, and
    ``reduce_to_extremes`` / ``tie_keyframes`` kept their OpenMaya keys and
    tangents through an undo.
    """

    def setUp(self):
        super().setUp()
        # Standalone Maya starts with recording OFF: every assertion below
        # would otherwise pass vacuously.
        cmds.undoInfo(state=True, infinity=True)
        self.prior = cmds.polyCube(name="undo_prior")[0]

    @staticmethod
    def _keyed(name, samples):
        node = cmds.polyCube(name=name)[0]
        for frame, value in samples:
            cmds.setKeyframe(node, attribute="translateX", time=frame, value=value)
        return node, cmds.listConnections(f"{node}.translateX", type="animCurve")[0]

    @staticmethod
    def _curve(curve):
        """Everything an undo must put back on *curve*; None once it is deleted."""
        if not cmds.objExists(curve):
            return None
        return (
            cmds.keyframe(curve, query=True, timeChange=True),
            [round(v, 6) for v in cmds.keyframe(curve, query=True, valueChange=True)],
            cmds.keyTangent(curve, query=True, inTangentType=True),
            cmds.keyTangent(curve, query=True, outTangentType=True),
            [round(a, 4) for a in cmds.keyTangent(curve, query=True, inAngle=True)],
            [round(a, 4) for a in cmds.keyTangent(curve, query=True, outAngle=True)],
            cmds.keyTangent(curve, query=True, lock=True),
            sorted(cmds.listAttr(curve, userDefined=True) or []),
        )

    def _assert_one_undo_step(self, edit, state):
        before = state()
        cmds.setAttr(f"{self.prior}.translateZ", 9.0)
        edit()
        after = state()
        self.assertNotEqual(after, before, "fixture: the edit changed nothing")
        cmds.undo()
        self.assertEqual(state(), before, "one undo restores the edit exactly")
        self.assertEqual(
            cmds.getAttr(f"{self.prior}.translateZ"),
            9.0,
            "the undo reverted the edit BEFORE this one",
        )
        cmds.redo()
        self.assertEqual(state(), after, "one redo re-applies the edit exactly")

    def test_optimize_keys_is_one_undo_step(self):
        hold = [(frame, 2.0) for frame in range(1, 8)]
        ramp = [(frame, 2.0 + 0.5 * (frame - 7)) for frame in range(8, 15)]
        node, curve = self._keyed("undo_optimize", hold + ramp)
        static_node, static = self._keyed("undo_static", [(1, 4.0), (10, 4.0)])
        self._assert_one_undo_step(
            lambda: AnimUtils.optimize_keys([node, static_node], quiet=True),
            lambda: (self._curve(curve), self._curve(static)),
        )

    def test_reduce_to_extremes_is_one_undo_step(self):
        node, curve = self._keyed(
            "undo_extremes",
            [(frame, 5.0 * math.sin(frame * 0.3)) for frame in range(1, 41)],
        )
        self._assert_one_undo_step(
            lambda: AnimUtils.reduce_to_extremes([node], quiet=True),
            lambda: self._curve(curve),
        )

    def test_tie_keyframes_is_one_undo_step(self):
        """The bookends, the tangents frozen for them and the bookend record."""
        node, curve = self._keyed("undo_tie", [(5, 0.0), (10, 3.0), (15, 1.0)])
        self._assert_one_undo_step(
            lambda: AnimUtils.tie_keyframes([node], custom_range=(1, 20)),
            lambda: self._curve(curve),
        )

    def test_flat_key_removal_is_one_undo_step(self):
        hold = [(frame, 3.0) for frame in range(1, 10)]
        node, curve = self._keyed("undo_flat", hold + [(12, 6.0), (14, 1.0)])
        self._assert_one_undo_step(
            lambda: AnimUtils.get_redundant_flat_keys([node], remove=True),
            lambda: self._curve(curve),
        )

    def test_reduce_to_extremes_recorded_and_silent_runs_match(self):
        """The recorded run removes tweens per index where the silent one replaces
        the curve's keys in one call: the curves they leave must be identical."""
        from mayatk.core_utils._core_utils import CoreUtils

        samples = [(frame, 5.0 * math.sin(frame * 0.3)) for frame in range(1, 41)]
        recorded_node, recorded = self._keyed("extremes_recorded", samples)
        silent_node, silent = self._keyed("extremes_silent", samples)
        AnimUtils.reduce_to_extremes([recorded_node], quiet=True)
        with CoreUtils.undo_disabled():
            AnimUtils.reduce_to_extremes([silent_node], quiet=True)
        self.assertLess(
            len(cmds.keyframe(recorded, query=True, timeChange=True)),
            len(samples),
            "fixture: nothing was reduced",
        )
        self.assertEqual(self._curve(recorded), self._curve(silent))


class TestFlatKeysKeepTheMotion(MayaTkTestCase):
    """Keys of one value are a hold only where the curve holds between them.

    Bug: the flat pass read the VALUES of a run alone. Under spline or fixed
    tangents two equal keys swing between them, so dropping the keys of such a
    run flattened it: up to 0.44 degrees on ``SWING``, 3.1 on the bake below,
    whose hold kept the ramp's own slope at its end. The static pass deleted
    such a curve whole. Fixed: 2026-12-23
    """

    #: Three equal keys the curve swings through, under spline tangents.
    SWING = ((0, 8), (5, 0), (8, 0), (12, 0), (16, -3), (20, 5))
    #: A bake: up, still, down, a key on every frame.
    BAKE = tuple(
        [(t, t * 0.5) for t in range(11)]
        + [(t, 5.0) for t in range(11, 61)]
        + [(60 + t, 5 - t * 0.5) for t in range(1, 11)]
    )
    TOLERANCE = 0.001

    def _keyed(self, keys, attr="rotateX", tangent="spline", weighted=False):
        """``(plug, curve)`` of a new cube keyed so; ``"fixed"`` tangents are the
        spline ones, frozen."""
        cube = cmds.polyCube(constructionHistory=False)[0]
        for t, v in keys:
            cmds.setKeyframe(cube, attribute=attr, time=t, value=v)
        plug = f"{cube}.{attr}"
        curve = cmds.listConnections(plug, type="animCurve")[0]
        if weighted:
            cmds.keyTangent(curve, edit=True, weightedTangents=True)
        for kind in ("spline", "fixed") if tangent == "fixed" else (tangent,):
            cmds.keyTangent(curve, inTangentType=kind, outTangentType=kind)
        return plug, curve

    def test_a_static_turn_is_judged_in_degrees(self):
        """The API's radians were held to it: 0.1 took a turn of 5 degrees for none.
        Fixed: 2026-12-23
        """
        _, turned = self._keyed(((0, 0), (10, 5)), tangent="linear")
        _, still = self._keyed(((0, 0), (10, 0.05)), tangent="linear")
        found = mtk.AnimUtils.get_static_curves([turned, still], value_tolerance=0.1)
        self.assertEqual(found, [still])

    #: ``{name: keys}`` of moves keyed on every frame.
    BAKES = {
        "bump": [(t, 5 - abs(t - 10) * 0.5) for t in range(21)],
        "sine": [(t, 10 * math.sin(t / 30)) for t in range(300)],
        "ease between holds": [
            (t, 40 * u * u * (3 - 2 * u))
            for t, u in ((t, min(max((t - 60) / 40, 0), 1)) for t in range(160))
        ],
    }

    def test_simplify_stays_within_its_tolerance(self):
        """``filterCurve`` reads its precision in radians on a turn, and measures at
        the keys alone, by tangents the keys it drops then change: at 0.001 a sine of
        10 degrees went 0.44 off, and an ease after a hold 1.3. Fixed: 2026-12-23
        """
        for name, keys in self.BAKES.items():
            for attr in ("rotateX", "translateX"):
                for near in (0.001, 0.01, 0.1):
                    with self.subTest(name=name, attr=attr, tolerance=near):
                        plug, crv = self._keyed(keys, attr, "auto")
                        moved = self._moved(
                            plug,
                            lambda: AnimUtils.simplify_curve([crv], value_tolerance=near),
                            end=len(keys) + 5,
                        )
                        self.assertLess(moved, 1.01 * near)
                        self.assertLess(len(self._times(plug)), 0.7 * len(keys))

    def test_optimize_simplifies_past_a_hold_within_its_tolerance(self):
        """The flat pass took a hold's keys first, and the filter then saw nothing of
        what it did to the hold. After it, with the whole tolerance again, a ripple of
        that size went two tolerances off. Fixed: 2026-12-24"""
        for name, keys, near, share in (
            ("hold", self.BAKES["ease between holds"], 0.001, 0.3),
            ("hold", self.BAKES["ease between holds"], 0.1, 0.3),
            (
                "ripple, then a move",
                [(t, 0.1 * math.sin(0.7 * t) + max(0, t - 140)) for t in range(160)],
                0.1,
                0.3,
            ),
        ):
            with self.subTest(name=name, tolerance=near):
                plug, _crv = self._keyed(keys, "rotateX", "auto")
                moved = self._moved(
                    plug,
                    lambda: self._optimize(plug, simplify_tolerance=near, simplify_keys=True),
                    end=len(keys) + 5,
                )
                self.assertLess(moved, 1.01 * near)
                self.assertLess(len(self._times(plug)), share * len(keys))

    def test_simplify_has_a_tolerance_of_its_own(self):
        """One number drove it and the flat pass, so thinning a capture meant calling
        its small moves holds. Added: 2026-12-24"""
        sway = self.BAKES["sine"]
        near_still = [(t, 0.02 * (t % 2)) for t in range(40)]
        for given, near in (({}, AnimUtils.SIMPLIFY_TOLERANCE), ({"simplify_tolerance": 0.1}, 0.1)):
            with self.subTest(given=given):
                plug, _crv = self._keyed(sway, "rotateX", "auto")
                moved = self._moved(
                    plug, lambda: self._optimize(plug, simplify_keys=True, **given), end=305
                )
                self.assertLess(moved, 1.01 * near)
                self.assertGreater(moved, 0.1 * near)  # it is used, not the flat pass's
                still, crv = self._keyed(near_still, "translateX", "linear")
                self._optimize(still, simplify_keys=True, **given)
                self.assertTrue(cmds.objExists(crv), "a small move is no static curve")

    def test_a_simplified_curve_spends_what_is_left_of_the_flat_tolerance(self):
        """Simplify on kept holds that the same call drops with it off."""
        ripple = [(t, 0.2 * (t % 2) + max(0, t - 60)) for t in range(80)]
        left = {}
        for simplify in (False, True):
            plug, _crv = self._keyed(ripple, "translateX", "linear")
            moved = self._moved(
                plug, lambda: self._optimize(plug, value_tolerance=0.5, simplify_keys=simplify)
            )
            self.assertLess(moved, 0.51)
            left[simplify] = len(self._times(plug))
        self.assertLessEqual(left[True], left[False])
        self.assertLess(left[False], 40)

    def test_simplify_keeps_the_play_between_keys_set_apart(self):
        """Keys set eight frames apart, by hand: the filter saw the keys alone."""
        ease = self.BAKES["ease between holds"][::8]
        sine = self.BAKES["sine"][::8]
        for name, keys, shape in (
            ("ease", ease, {}),
            ("sine", sine, {}),
            ("sine, weighted", sine, {"weighted": True}),
            ("line with a step", [(t * 10, t) for t in range(7)], {"tangent": "linear"}),
        ):
            for near in (0.001, 0.1):
                with self.subTest(name=name, tolerance=near):
                    plug, crv = self._keyed(keys, **{"tangent": "auto", **shape})
                    if "step" in name:
                        cmds.keyTangent(crv, edit=True, time=(30, 30), outTangentType="step")
                    moved = self._moved(
                        plug,
                        lambda: AnimUtils.simplify_curve([crv], value_tolerance=near),
                        end=320,
                    )
                    self.assertLess(moved, 1.01 * near)

    def test_simplify_leaves_the_tangent_types_where_no_key_went(self):
        """A key whose neighbors both stay is as it was set; one left facing a gap
        holds its slope, which its own type would solve anew."""
        keys = [(0, 0), (10, 8), (20, -4), (30, 6)] + [(t, 6 + (t - 30)) for t in range(40, 71, 10)]
        plug, crv = self._keyed(keys, "translateX", "auto")
        moved = self._moved(plug, lambda: AnimUtils.simplify_curve([crv]))
        self.assertLess(moved, 1.01 * AnimUtils.SIMPLIFY_TOLERANCE)
        times = self._times(plug)
        self.assertLess(len(times), len(keys))
        kinds = dict(zip(times, cmds.keyTangent(crv, query=True, outTangentType=True)))
        self.assertEqual([kinds[t] for t in (0, 10, 20)], ["auto"] * 3)

    def test_simplify_drops_a_stepped_key_that_repeats_the_one_before(self):
        """The step before it holds on past it; what follows plays as it did, and a
        step to another value, or out of the selection, keeps its key."""
        keys = [(0, 1), (10, 1), (20, 1), (30, 1), (40, 0), (50, 6), (60, -4), (70, 3)]
        for name, kwargs, left in (
            ("all", {}, [0, 40, 50, 60, 70]),
            ("range", {"time_range": (10, 40)}, [0, 10, 40, 50, 60, 70]),
        ):
            with self.subTest(name=name):
                plug, crv = self._keyed(keys, "translateX", "auto")
                cmds.keyTangent(crv, edit=True, index=(4, 7), outTangentType="spline")
                cmds.keyTangent(crv, edit=True, index=(0, 3), outTangentType="step")
                told = []
                moved = self._moved(
                    plug,
                    lambda: AnimUtils.simplify_curve(
                        [crv], on_delete=lambda _c, t: told.extend(t), **kwargs
                    ),
                )
                self.assertLess(moved, 1e-6)
                self.assertEqual(self._times(plug), left)
                self.assertEqual(sorted(told), sorted({t for t, _v in keys} - set(left)))

    def test_simplify_undoes_in_one_step_and_leaves_nothing_behind(self):
        """The curve it tries on a copy, and the node that copy drives, are gone."""
        for name, keys in (("bake", self.BAKES["sine"]), ("apart", self.BAKES["sine"][::8])):
            with self.subTest(name=name):
                plug, crv = self._keyed(keys, "rotateX", "auto")
                nodes = set(cmds.ls())

                def state():
                    kinds = cmds.keyTangent(crv, query=True, inTangentType=True, outTangentType=True)
                    return self._times(plug), kinds

                before = state()
                cmds.undoInfo(state=True)
                AnimUtils.simplify_curve([crv], value_tolerance=0.1)
                self.assertLess(len(self._times(plug)), len(keys))
                self.assertEqual(set(cmds.ls()), nodes)
                cmds.undo()
                self.assertEqual(state(), before)
                self.assertEqual(set(cmds.ls()), nodes)

    def _slope(self, curve, key, **angles):
        cmds.keyTangent(
            curve, index=(key, key), inTangentType="fixed", outTangentType="fixed"
        )
        cmds.keyTangent(curve, index=(key, key), lock=False)
        cmds.keyTangent(curve, edit=True, index=(key, key), **angles)

    def _moved(self, plug, call, start=-5, end=80):
        """How far *call* moved *plug*, over every frame."""

        def played():
            return [cmds.getAttr(plug, time=t) for t in range(start, end)]

        before = played()
        call()
        return max(abs(a - b) for a, b in zip(before, played()))

    def _times(self, plug):
        return cmds.keyframe(plug, query=True, timeChange=True) or []

    def _optimize(self, plug, **kwargs):
        AnimUtils.optimize_keys([plug.split(".")[0]], quiet=True, **kwargs)

    def test_a_run_the_curve_swings_through_keeps_its_keys(self):
        for attr in ("rotateX", "translateX", "scaleX"):
            for tangent in ("spline", "fixed"):
                for weighted in (False, True):
                    with self.subTest(attr=attr, tangent=tangent, weighted=weighted):
                        plug, _crv = self._keyed(self.SWING, attr, tangent, weighted)
                        moved = self._moved(plug, lambda: self._optimize(plug))
                        self.assertEqual(self._times(plug), [t for t, _v in self.SWING])
                        self.assertLess(moved, 1e-6)

    def test_a_run_that_holds_still_loses_its_keys(self):
        for tangent in ("auto", "clamped", "plateau", "linear", "flat", "step"):
            with self.subTest(tangent=tangent):
                plug, _crv = self._keyed(self.SWING, tangent=tangent)
                moved = self._moved(plug, lambda: self._optimize(plug))
                self.assertEqual(self._times(plug), [0.0, 5.0, 12.0, 16.0, 20.0])
                self.assertLess(moved, 1e-6)

    def test_the_tolerance_is_in_centimeters_in_any_scene(self):
        """The same curve in meters: the tangents' rise is read in centimeters,
        as the values are. A swing inside the tolerance is a hold."""
        for unit, scale in (("cm", 1.0), ("m", 0.01)):
            cmds.currentUnit(linear=unit)
            for size, left in ((0.1, 6), (0.001, 5)):  # swings 0.044 and 0.0004 cm
                with self.subTest(unit=unit, size=size):
                    keys = [(t, v * size * scale) for t, v in self.SWING]
                    plug, _crv = self._keyed(keys, "translateX")
                    moved = self._moved(plug, lambda: self._optimize(plug))
                    self.assertEqual(len(self._times(plug)), left)
                    self.assertLess(moved / scale, self.TOLERANCE)

    def test_a_swinging_span_parts_the_run(self):
        """What holds on either side of it is still cleaned."""
        plug, curve = self._keyed([(t, 0) for t in range(0, 80, 10)] + [(80, 5)], tangent="auto")
        self._slope(curve, 3, outAngle=20)
        self._slope(curve, 4, inAngle=20)

        moved = self._moved(plug, lambda: self._optimize(plug), end=85)

        self.assertEqual(self._times(plug), [0.0, 30.0, 40.0, 70.0, 80.0])
        self.assertLess(moved, 1e-6)

    def test_a_bakes_hold_stays_still_when_its_ends_carry_a_slope(self):
        """A bake whose tangents are fixed holds a slope at each end of its hold,
        which moves nothing over one frame and everything over fifty."""
        for weighted in (False, True):
            for scoped in (False, True):
                with self.subTest(weighted=weighted, scoped=scoped):
                    plug, curve = self._keyed(self.BAKE, tangent="fixed", weighted=weighted)
                    scope = {"time_range": (10, 60)} if scoped else {}
                    moved = self._moved(
                        plug,
                        lambda: AnimUtils.get_redundant_flat_keys([curve], remove=True, **scope),
                    )
                    self.assertEqual(len(self._times(plug)), 22)
                    self.assertLess(moved, 1e-6)

    def test_a_scope_asks_what_the_whole_curve_does(self):
        for tangent in ("spline", "fixed"):
            for scope in ({"time_range": (5, 12)}, {"selected_only": True}):
                with self.subTest(tangent=tangent, scope=scope):
                    plug, curve = self._keyed(self.SWING, tangent=tangent)
                    cmds.selectKey(curve, replace=True, time=(8, 8))
                    moved = self._moved(
                        plug,
                        lambda: AnimUtils.get_redundant_flat_keys([curve], remove=True, **scope),
                    )
                    self.assertEqual(len(self._times(plug)), 6)
                    self.assertLess(moved, 1e-6)

    def test_a_stepped_span_holds_and_a_curved_one_beside_it_does_not(self):
        for stepped in (1, 2):
            with self.subTest(stepped=stepped):
                plug, curve = self._keyed(self.SWING)
                cmds.keyTangent(curve, index=(stepped, stepped), outTangentType="step")
                moved = self._moved(plug, lambda: self._optimize(plug))
                self.assertEqual(len(self._times(plug)), 6)
                self.assertLess(moved, 1e-6)

    def test_the_curve_behind_a_layer_is_asked_too(self):
        plug, _crv = self._keyed(self.SWING)
        node = plug.split(".")[0]
        cmds.select(node)
        cmds.animLayer("swing_layer", addSelectedObjects=True)
        for t, v in self.SWING:
            cmds.setKeyframe(node, attribute="rotateX", time=t, value=v, animLayer="swing_layer")
        curves = AnimUtils.objects_to_curves([node], through_blends=True)
        for curve in curves:
            cmds.keyTangent(curve, inTangentType="spline", outTangentType="spline")

        moved = self._moved(plug, lambda: self._optimize(plug))

        self.assertGreater(len(curves), 1, "fixture: the layer has a curve of its own")
        self.assertLess(moved, 1e-6)

    def test_a_static_curve_plays_one_value(self):
        """Equal keys on a curve that swings between them, or that runs on along
        a slope past its ends, are not a static curve."""
        cases = {
            "swings": (lambda c: [self._slope(c, i, inAngle=30, outAngle=30) for i in (0, 1)], "constant"),
            "runs on before": (lambda c: self._slope(c, 0, inAngle=30), "linear"),
            "runs on after": (lambda c: self._slope(c, 1, outAngle=30), "linear"),
        }
        for name, (shape, infinity) in cases.items():
            with self.subTest(name):
                plug, curve = self._keyed([(0, 0), (20, 0)], "translateX", "auto")
                shape(curve)
                if infinity == "linear":
                    cmds.setAttr(f"{curve}.preInfinity", 1)
                    cmds.setAttr(f"{curve}.postInfinity", 1)
                moved = self._moved(plug, lambda: self._optimize(plug), end=30)
                self.assertTrue(cmds.objExists(curve))
                self.assertLess(moved, 1e-6)
        plug, curve = self._keyed([(0, 0), (20, 0)], "translateX", "auto")
        cmds.setAttr(f"{curve}.postInfinity", 1)  # runs on level: static
        self._optimize(plug)
        self.assertFalse(cmds.objExists(curve))

    def test_a_driven_curve_that_swings_is_not_static(self):
        driver, driven = (cmds.polyCube(constructionHistory=False)[0] for _ in range(2))
        for at in (0, 10):
            cmds.setDrivenKeyframe(
                f"{driven}.tx", currentDriver=f"{driver}.tx", driverValue=at, value=0
            )
        curve = cmds.listConnections(f"{driven}.tx", type="animCurve", source=True, destination=False)[0]
        self.assertIn(curve, AnimUtils.get_static_curves([curve]))  # level: static
        for key in (0, 1):
            self._slope(curve, key, inAngle=45, outAngle=45)
        self.assertEqual(AnimUtils.get_static_curves([curve]), [])

    def test_a_bake_is_not_asked_for_its_tangents(self):
        """No tangent moves a frame that has a key of its own: the pass reads
        none on a curve keyed on every frame, whose keys run to millions."""
        _plug, curve = self._keyed(self.BAKE, tangent="spline")
        with patch.object(AnimUtils, "_span_strays", side_effect=AssertionError):
            AnimUtils.get_redundant_flat_keys([curve], remove=True)
        self.assertEqual(cmds.keyframe(curve, query=True, keyframeCount=True), 22)

    def test_extremes_holds_an_authors_curve_within_its_bound(self):
        """Keys frames apart are no samples of what plays between them: the
        reduction read them as a bake's, and refit up to 1.0 away from an
        11-unit move it promises to hold within 1%."""
        for tangent in ("spline", "fixed", "auto"):
            with self.subTest(tangent=tangent):
                plug, _crv = self._keyed(self.SWING, tangent=tangent)
                moved = self._moved(plug, lambda: self._optimize(plug, value_tolerance=-1))
                self.assertLess(moved, 0.12)

    #: ``{name: call(plug, curve)}``: every pass that takes keys, by its own door.
    PASSES = {
        "static": lambda plug, crv: cmds.delete(AnimUtils.get_static_curves([crv]) or cmds.createNode("transform")),
        "flat": lambda plug, crv: AnimUtils.get_redundant_flat_keys([crv], remove=True),
        "simplify": lambda plug, crv: AnimUtils.simplify_curve([crv]),
        "extremes": lambda plug, crv: AnimUtils.reduce_to_extremes([crv], quiet=True),
        "optimize": lambda plug, crv: AnimUtils.optimize_keys([crv], quiet=True, simplify_keys=True),
        "optimize to extremes": lambda plug, crv: AnimUtils.optimize_keys([crv], quiet=True, value_tolerance=-1),
    }

    def test_a_rotation_read_as_one_keeps_its_keys(self):
        """Maya plays the three curves of a quaternion rotation as one, and takes a key
        of a synchronized Euler one from all three: a pass that judged each alone
        turned the object by 92 and by 48 degrees. Fixed: 2026-12-24
        """
        turns = {0: (0, 0, 0), 10: (0, 40, 0), 20: (0, 40, 70), 30: (0, 80, 70), 40: (0, 0, 0)}
        for kind in ("euler", "quaternion", "quaternionSlerp", "quaternionSquad"):
            for tangent in ("linear", "auto"):
                for name, call in self.PASSES.items():
                    with self.subTest(kind=kind, tangent=tangent, call=name):
                        node = cmds.polyCube(constructionHistory=False)[0]
                        plugs = [f"{node}.rotate{axis}" for axis in "XYZ"]
                        for t, turn in turns.items():
                            for plug, v in zip(plugs, turn):
                                cmds.setKeyframe(plug, time=t, value=v)
                        curves = [cmds.listConnections(p, type="animCurve")[0] for p in plugs]
                        cmds.keyTangent(curves, inTangentType=tangent, outTangentType=tangent)
                        cmds.rotationInterpolation(curves, convert=kind)

                        def played():
                            return [cmds.getAttr(p, time=t) for p in plugs for t in range(41)]

                        before = played()
                        for plug, crv in zip(plugs, curves):
                            call(plug, crv)
                        self.assertLess(max(abs(a - b) for a, b in zip(before, played())), 1e-6)
                        # A still channel plays no part in a rotation of three angles.
                        dropped = kind == "euler" and name not in ("flat", "simplify", "extremes")
                        for crv in curves[1 if dropped else 0 :]:
                            self.assertEqual(self._times(crv), list(turns))

    def _locks(self):
        """``{name: lock(plug, curve)}``: the ways a curve is held against edits."""

        def layer(plug, crv):
            cmds.select(plug.split(".")[0])
            cmds.animLayer("above", addSelectedObjects=True)
            cmds.animLayer("BaseAnimation", edit=True, lock=True)

        return {
            "node": lambda plug, crv: cmds.lockNode(crv, lock=True),
            "keys": lambda plug, crv: cmds.setAttr(f"{crv}.keyTimeValue", lock=True),
            "layer": layer,
        }

    def test_a_locked_curve_stays_as_it_is(self):
        """Its keys were taken all the same, or counted as gone, or the pass failed on
        it; one asked for by name is said to be locked. Fixed: 2026-12-24"""
        still, moving = ((0, 0), (5, 0), (10, 0)), ((0, 0), (5, 0), (10, 0), (15, 3))
        for lock, hold in self._locks().items():
            for name, call in self.PASSES.items():
                for keys in (still, moving):
                    with self.subTest(lock=lock, call=name, keys=len(keys)):
                        cmds.file(new=True, force=True)
                        plug, crv = self._keyed(keys, "translateX", "linear")
                        _, free = self._keyed(moving, "translateX", "linear")
                        hold(plug, crv)
                        if lock == "layer":
                            cmds.select(free)
                        kinds = cmds.keyTangent(crv, query=True, inTangentType=True)
                        with patch.object(cmds, "warning") as warned:
                            call(plug, crv)
                        self.assertEqual(self._times(crv), [t for t, _v in keys])
                        self.assertEqual(self._times(free), [t for t, _v in moving], "no curve was left to work on, so none was touched")
                        self.assertEqual(cmds.keyTangent(crv, query=True, inTangentType=True), kinds)
                        self.assertEqual(warned.call_count, 1)
                        self.assertIn(crv, warned.call_args[0][0])

    def test_what_has_no_curve_to_work_on_leaves_the_scene_alone(self):
        """Every key of the scene stays, whatever else is keyed in it."""
        still, moving = ((0, 0), (5, 0), (10, 0)), ((0, 0), (5, 0), (10, 0), (15, 3))
        curves = [self._keyed(keys, "translateX", "linear")[1] for keys in (still, moving)]
        bare = cmds.createNode("transform", name="bare")
        for name, call in {
            "optimize": lambda: AnimUtils.optimize_keys([bare], quiet=True, simplify_keys=True),
            "optimize to extremes": lambda: AnimUtils.optimize_keys([bare], quiet=True, value_tolerance=-1),
            "optimize nothing": lambda: AnimUtils.optimize_keys([], quiet=True),
            "baked only": lambda: AnimUtils.optimize_keys([bare], quiet=True, baked_only=True),
            "intermediate": lambda: AnimUtils.remove_intermediate_keys([]),
            "euler": lambda: AnimUtils.euler_filter([]),
        }.items():
            with self.subTest(name):
                call()
                self.assertEqual([self._times(c) if cmds.objExists(c) else None for c in curves], [[t for t, _v in keys] for keys in (still, moving)])

    def test_a_locked_curve_is_passed_over_in_silence_where_its_node_was_named(self):
        """And no key of it is told of; the free curve beside it is thinned."""
        plug, crv = self._keyed(((0, 0), (5, 0), (10, 0)), "translateX", "linear")
        node = plug.split(".")[0]
        for t, v in ((0, 0), (5, 0), (10, 0), (15, 3)):
            cmds.setKeyframe(node, attribute="translateY", time=t, value=v)
        cmds.lockNode(crv, lock=True)
        told = []
        with patch.object(cmds, "warning") as warned:
            self._optimize(plug, on_delete=lambda c, _t: told.append(c))
        warned.assert_not_called()
        self.assertEqual(self._times(crv), [0, 5, 10])
        self.assertEqual(self._times(f"{node}.translateY"), [0, 10, 15])
        self.assertEqual(len(told), 1)
        self.assertNotIn(crv, told)

    def test_a_locked_layer_holds_its_own_curves_alone(self):
        plug, base = self._keyed(((0, 0), (5, 0), (10, 0), (15, 3)), "translateX", "linear")
        node = plug.split(".")[0]
        cmds.select(node)
        cmds.animLayer("held", addSelectedObjects=True)
        for t, v in ((0, 0), (5, 0), (10, 0), (15, 3)):
            cmds.setKeyframe(node, attribute="translateX", time=t, value=v, animLayer="held")
        above = cmds.animLayer("held", query=True, animCurves=True)[0]
        cmds.animLayer("held", edit=True, lock=True)
        self._optimize(plug)
        self.assertEqual(self._times(above), [0, 5, 10, 15])
        self.assertEqual(self._times(base), [0, 10, 15])

    def test_extremes_ask_every_frame_between_keys(self):
        """Two gaps the sampling had: a span of one frame to one and a half, and one
        the curve crosses in a straight line, over which a cubic was refit."""
        for name, keys, tangent in (
            ("short span", ((0, 0), (1.5, 0), (3, 0), (4.5, 10)), "auto"),
            ("lines set apart", [(t, 10 * math.sin(t / 6)) for t in range(0, 61, 5)], "linear"),
        ):
            with self.subTest(name=name):
                plug, crv = self._keyed(keys, "translateX", tangent)
                if name == "short span":
                    for key in (0, 1):
                        self._slope(crv, key, inAngle=70, outAngle=70)
                played = [cmds.getAttr(plug, time=t) for t in range(61)]
                moved = self._moved(plug, lambda: self._optimize(plug, value_tolerance=-1))
                self.assertLess(moved, 0.0101 * (max(played) - min(played)))

    def test_extremes_hold_a_driven_curve_between_its_keys(self):
        """A driver stops anywhere: the straight lines between its keys count too."""
        driver, driven = (cmds.polyCube(constructionHistory=False)[0] for _ in range(2))
        for at in range(0, 61, 5):
            cmds.setDrivenKeyframe(
                f"{driven}.tx", currentDriver=f"{driver}.tx", driverValue=at, value=10 * math.sin(at / 6)
            )
        crv = cmds.listConnections(f"{driven}.tx", type="animCurve", source=True, destination=False)[0]
        cmds.keyTangent(crv, inTangentType="linear", outTangentType="linear")

        def played():
            out = []
            for at in range(241):
                cmds.setAttr(f"{driver}.tx", at / 4)
                out.append(cmds.getAttr(f"{driven}.tx"))
            return out

        before = played()
        AnimUtils.reduce_to_extremes([crv], quiet=True)
        self.assertLess(max(abs(a - b) for a, b in zip(before, played())), 0.0101 * 20)

    def test_extremes_run_on_past_the_keys_as_before(self):
        """A linear infinity follows the end key's own slope, which the refit wrote
        over: 100 units off a hundred frames on."""
        for side in ("pre", "post"):
            for unit in ("cm", "m"):
                for angle, attr in ((0, "translateX"), (30, "translateX"), (30, "rotateX")):
                    with self.subTest(side=side, unit=unit, angle=angle, attr=attr):
                        cmds.currentUnit(linear=unit)
                        plug, crv = self._keyed([(1, 0), (2, -1), (3, -2), (4, -3)], attr, "flat")
                        self._slope(crv, 0, inAngle=angle)
                        self._slope(crv, 3, outAngle=angle)
                        cmds.setAttr(f"{crv}.{side}Infinity", 1)
                        moved = self._moved(
                            plug, lambda: self._optimize(plug, value_tolerance=-1), start=-99, end=104
                        )
                        self.assertEqual(self._times(plug), [1, 4])
                        self.assertLess(moved, 0.0301)

    def test_a_hold_at_the_end_runs_on_past_the_keys_as_before(self):
        """The end key's outer tangent was solved from the neighbor that went."""
        for side, key, into, out in (("pre", 0, "plateau", "linear"), ("post", 4, "linear", "plateau")):
            with self.subTest(side=side):
                keys = [(0, 0), (1, 0.0009), (6, 0.0005), (11, 0), (12, 0.0009)]
                plug, crv = self._keyed(keys, "translateX", "linear")
                cmds.keyTangent(crv, index=(key, key), inTangentType=into, outTangentType=out)
                cmds.setAttr(f"{crv}.{side}Infinity", 1)
                moved = self._moved(plug, lambda: self._optimize(plug), start=-200, end=212)
                self.assertLess(len(self._times(plug)), 5)
                self.assertLess(moved, self.TOLERANCE)

    def test_an_overreaching_handle_is_asked_what_it_does(self):
        """A weighted handle over three spans long is pulled in by a rule of Maya's
        that lets the short one beside it grow: 0.3 off, read as 0.0004."""
        keys = ((0, 0), (30, 0), (60, 0), (80, 5))
        plug, crv = self._keyed(keys, "translateX", "auto", weighted=True)
        self._slope(crv, 0, outAngle=0)
        self._slope(crv, 1, inAngle=5)
        cmds.keyTangent(crv, edit=True, index=(0, 1), weightLock=False)
        cmds.keyTangent(crv, edit=True, index=(0, 0), outWeight=90)
        cmds.keyTangent(crv, edit=True, index=(1, 1), inWeight=0.01)
        moved = self._moved(plug, lambda: self._optimize(plug), end=85)
        self.assertLess(moved, self.TOLERANCE)

    def test_the_tolerance_is_in_degrees_in_any_scene(self):
        """In a scene of radians the flat pass took 0.05 degrees for a hold, and the
        static one a turn that far from its rest."""
        for angle, scale in (("deg", 1.0), ("rad", math.radians(1))):
            with self.subTest(angle=angle):
                cmds.currentUnit(angle=angle)
                keys = [(0, 0), (10, 0.04 * scale), (20, 0), (30, 0.04 * scale), (40, 5 * scale)]
                plug, _crv = self._keyed(keys, "rotateX", "linear")
                moved = self._moved(plug, lambda: self._optimize(plug)) / scale
                self.assertEqual(len(self._times(plug)), 5)
                self.assertLess(moved, self.TOLERANCE)
                _, off_rest = self._keyed([(t, 0.04 * scale) for t in (0, 10)], "rotateX", "linear")
                self.assertEqual(AnimUtils.get_static_curves([off_rest], value_tolerance=0.001), [])

    def test_a_cycle_off_the_frames_replays_what_plays_between_them(self):
        """A period of 11.5 frames: the second round shows the curve half a frame on,
        between two keys no frame of the first round fell in."""
        for name, call in self.PASSES.items():
            with self.subTest(call=name):
                keys = [(1, 0), (2, 0), (3, 0), (4, 0), (5, 5), (9, 1), (12.5, 0)]
                plug, crv = self._keyed(keys, "translateX", "auto")
                self._slope(crv, 1, inAngle=0, outAngle=70)
                self._slope(crv, 2, inAngle=70, outAngle=0)
                for side in ("pre", "post"):
                    cmds.setAttr(f"{crv}.{side}Infinity", 3)
                moved = self._moved(plug, lambda: call(plug, crv), start=-30, end=60)
                self.assertLess(moved, self.TOLERANCE)

    def test_a_deleted_curve_leaves_the_value_its_frames_showed(self):
        """Maya leaves what the curve plays at the current time, which stood between two
        frames after a change of rate."""
        for now, gone in ((5, True), (1.5, False)):
            with self.subTest(now=now):
                plug, crv = self._keyed([(1, 0), (2, 0), (9, 0)], "translateX", "auto")
                self._slope(crv, 0, outAngle=70)
                self._slope(crv, 1, inAngle=70)
                cmds.currentTime(now)
                moved = self._moved(plug, lambda: self._optimize(plug))
                self.assertLess(moved, 1e-6)
                self.assertEqual(cmds.objExists(crv), not gone)

    def test_a_curve_on_a_clock_of_its_own_is_asked_every_span(self):
        """A time warp shows the curve between the frames of its keys."""
        plug, crv = self._keyed([(1, 0), (2, 0), (3, 0), (4, 0), (5, 5), (12, 0)], "translateX", "auto")
        self._slope(crv, 1, inAngle=0, outAngle=70)
        self._slope(crv, 2, inAngle=70, outAngle=0)
        warp = cmds.createNode("animCurveTT")
        for t in (0, 100):
            cmds.setKeyframe(warp, time=t, value=t * 0.4)
        cmds.keyTangent(warp, inTangentType="linear", outTangentType="linear")
        cmds.connectAttr(f"{warp}.output", f"{crv}.input")
        moved = self._moved(plug, lambda: self._optimize(plug), start=0, end=30)
        self.assertLess(moved, self.TOLERANCE)


class TestOptimizeLevelResolution(MayaTkTestCase):
    """``AnimUtils.OPTIMIZE_LEVELS`` -- the one table every consumer reads.

    The Scene Exporter's Optimize Keys combo, SmartBake's pass-through and any
    headless caller all resolve through :meth:`resolve_optimize_level`, so the
    levels cannot mean one thing in the panel and another inside a bake.
    """

    def test_every_level_is_valid_optimize_keys_kwargs(self):
        """The table's values are literally the primitive's kwargs -- the level
        is sugar over ``optimize_keys``, never a parallel implementation."""
        import inspect

        accepted = set(inspect.signature(mtk.AnimUtils.optimize_keys).parameters)
        for name, kwargs in mtk.AnimUtils.OPTIMIZE_LEVELS.items():
            with self.subTest(level=name):
                self.assertTrue(kwargs, "a level must ask for something")
                self.assertLessEqual(set(kwargs), accepted)

    def test_levels_are_ordered_least_to_most_aggressive(self):
        static = mtk.AnimUtils.OPTIMIZE_LEVELS["static"]
        flat = mtk.AnimUtils.OPTIMIZE_LEVELS["flat"]

        self.assertFalse(static["remove_flat_keys"])
        self.assertTrue(flat["remove_flat_keys"])
        self.assertTrue(mtk.AnimUtils.OPTIMIZE_LEVELS["simplify"]["simplify_keys"])
        # The extremes sentinel: a negative tolerance selects reduce_to_extremes, which
        # is the level that suits per-frame BAKED output -- the other rungs
        # have nothing to delete from a bake.
        self.assertLess(mtk.AnimUtils.OPTIMIZE_LEVELS["extremes"]["value_tolerance"], 0)

    def test_default_level_is_the_pre_levels_behavior(self):
        """A bare ``True`` must keep meaning exactly what it meant before levels
        existed, or every headless caller silently changes behavior."""
        default = mtk.AnimUtils.OPTIMIZE_LEVELS[mtk.AnimUtils.DEFAULT_OPTIMIZE_LEVEL]

        self.assertEqual(mtk.AnimUtils.resolve_optimize_level(True), dict(default))
        self.assertTrue(default["remove_static_curves"])
        self.assertTrue(default["remove_flat_keys"])
        self.assertNotIn("simplify_keys", default)

    def test_falsy_resolves_to_off(self):
        """None, not empty kwargs: a caller must SKIP the pass, not run it with
        everything switched off."""
        for value in (None, False, "", 0):
            with self.subTest(value=value):
                self.assertIsNone(mtk.AnimUtils.resolve_optimize_level(value))

    def test_unknown_level_raises(self):
        """Loud, not a quiet fallback: a silent default would optimize the
        user's curves at a setting they did not choose."""
        with self.assertRaises(ValueError):
            mtk.AnimUtils.resolve_optimize_level("aggressive")

    def test_resolution_returns_a_copy(self):
        """A consumer mutating its kwargs must not rewrite the shared table."""
        kwargs = mtk.AnimUtils.resolve_optimize_level("flat")
        kwargs["remove_flat_keys"] = False

        self.assertTrue(mtk.AnimUtils.OPTIMIZE_LEVELS["flat"]["remove_flat_keys"])

    def test_case_and_whitespace_are_tolerated(self):
        self.assertEqual(
            mtk.AnimUtils.resolve_optimize_level("  Extremes "),
            mtk.AnimUtils.resolve_optimize_level("extremes"),
        )

    def test_the_removed_unbake_level_is_refused(self):
        """``"unbake"`` was the level's name until 2026-09-02 -- it read as
        reversing a bake, which is SmartBake.restore, when it only thins one --
        and resolved to ``"extremes"`` with a notice until 0.30.0. Now it is an
        unknown level: refused by name like any other, with the live levels
        listed, never standing in for ``"extremes"``. The method's old name,
        ``unbake_keys``, had no caller and is gone too."""
        for call in (
            mtk.AnimUtils.normalize_optimize_level,
            mtk.AnimUtils.resolve_optimize_level,
        ):
            with self.subTest(call=call.__name__):
                with self.assertRaises(ValueError) as caught:
                    call("  Unbake ")
                message = str(caught.exception)
                self.assertIn("Unknown optimize level '  Unbake '", message)
                self.assertIn("extremes", message)
        self.assertNotIn("unbake", mtk.AnimUtils.OPTIMIZE_LEVELS)
        self.assertFalse(hasattr(mtk.AnimUtils, "unbake_keys"))

    def test_normalize_reports_the_canonical_key(self):
        """A caller LOGGING the level must name what actually ran, not echo the
        caller's spacing and case back at the user."""
        self.assertEqual(
            mtk.AnimUtils.normalize_optimize_level("  Extremes "), "extremes"
        )
        self.assertEqual(
            mtk.AnimUtils.normalize_optimize_level(True),
            mtk.AnimUtils.DEFAULT_OPTIMIZE_LEVEL,
        )
        self.assertIsNone(mtk.AnimUtils.normalize_optimize_level(""))
        with self.assertRaises(ValueError):
            mtk.AnimUtils.normalize_optimize_level("aggressive")

    def test_normalize_and_resolve_cannot_disagree(self):
        """resolve_optimize_level is defined THROUGH normalize, so every level
        the one accepts the other resolves -- no second parse to drift."""
        for name in mtk.AnimUtils.OPTIMIZE_LEVELS:
            with self.subTest(level=name):
                key = mtk.AnimUtils.normalize_optimize_level(name.upper())
                self.assertEqual(
                    mtk.AnimUtils.resolve_optimize_level(name.upper()),
                    dict(mtk.AnimUtils.OPTIMIZE_LEVELS[key]),
                )


class TestSceneAnimationRange(MayaTkTestCase):
    """``AnimUtils.scene_animation_range`` -- the one reader of the AUTHORED range.

    Five call sites used to read the animationStartTime/animationEndTime pair by
    hand (the FBX fallback range, two "outermost statement of intent" fallbacks
    in the Scene Exporter, the USD sampling window, and the exporter's Scene
    Animation Range bake mode).
    """

    def test_reads_the_authored_range_not_the_playback_slider(self):
        """A scrubbed-in slider is not a statement about the deliverable."""
        cmds.playbackOptions(animationStartTime=3, animationEndTime=410)
        cmds.playbackOptions(minTime=100, maxTime=110)

        self.assertEqual(mtk.AnimUtils.scene_animation_range(), (3.0, 410.0))

    def test_returns_floats_so_a_fractional_range_survives(self):
        cmds.playbackOptions(animationStartTime=-0.5, animationEndTime=100.5)

        start, end = mtk.AnimUtils.scene_animation_range()

        self.assertIsInstance(start, float)
        self.assertAlmostEqual(start, -0.5)
        self.assertAlmostEqual(end, 100.5)

    def test_the_fbx_fallback_reads_through_it(self):
        """FbxUtils.set_bake_range_from_scene is the auto-export hook's default;
        the exporter's Scene Animation Range row exists to ask for the same
        thing, so the two must not measure it differently."""
        import maya.mel as mel
        from mayatk.env_utils.fbx_utils import FbxUtils

        # The FBX bake range is sticky GLOBAL plugin state that no scene reset
        # clears -- the same leak the exporter's Bake Range task now stages a
        # restore for -- so this test puts back what it found.
        FbxUtils.load_plugin()
        prior = (
            mel.eval("FBXExportBakeComplexStart -q"),
            mel.eval("FBXExportBakeComplexEnd -q"),
        )
        self.addCleanup(mel.eval, f"FBXExportBakeComplexStart -v {prior[0]}")
        self.addCleanup(mel.eval, f"FBXExportBakeComplexEnd -v {prior[1]}")

        cmds.playbackOptions(animationStartTime=7, animationEndTime=321)

        self.assertEqual(
            FbxUtils.set_bake_range_from_scene(), mtk.AnimUtils.scene_animation_range()
        )


class TestKeyedNodes(MayaTkTestCase):
    """``AnimUtils.keyed_nodes`` / ``get_keyframe_times``' fast path must answer
    exactly what a per-object ``cmds.keyframe`` query answers.

    The prefilter reads curves wired straight onto a plug as curves and asks
    ``keyframe`` per object only behind a blend, so every way a key can reach
    an object -- and the one way it must NOT count -- is pinned here against
    the brute-force query. Added: 2026-09-02
    """

    def _brute_times(self, objects):
        return sorted(set(cmds.keyframe(objects, query=True, timeChange=True) or []))

    def _brute_keyed(self, objects):
        return [o for o in objects if cmds.keyframe(o, query=True, keyframeCount=True)]

    def _assert_parity(self, objects):
        self.assertEqual(
            mtk.AnimUtils.get_keyframe_times(objects) or [], self._brute_times(objects)
        )
        self.assertEqual(mtk.AnimUtils.keyed_nodes(objects), self._brute_keyed(objects))

    def test_direct_curves_and_static_nodes(self):
        keyed = cmds.polyCube(name="keyed")[0]
        static = cmds.polyCube(name="static")[0]
        cmds.setKeyframe(keyed, attribute="translateY", t=1, value=0)
        cmds.setKeyframe(keyed, attribute="translateY", t=24.5, value=3)
        objects = cmds.ls([static, keyed], dag=True, long=True)
        self._assert_parity(objects)
        self.assertEqual(mtk.AnimUtils.keyed_nodes(objects), cmds.ls(keyed, long=True))

    def test_animation_layer_curves_are_seen_through_the_blend(self):
        """A layered curve sits behind an animBlendNode ``listConnections``
        never traverses -- the case that rules out a curve-only query."""
        obj = cmds.polyCube(name="layered")[0]
        layer = cmds.animLayer("keyed_layer")
        cmds.animLayer(layer, edit=True, attribute=f"{obj}.translateX")
        cmds.setKeyframe(obj, attribute="translateX", t=1, value=0, animLayer=layer)
        cmds.setKeyframe(obj, attribute="translateX", t=99, value=5, animLayer=layer)
        objects = cmds.ls(obj, dag=True, long=True)
        self.assertIn(99.0, self._brute_times(objects))
        self._assert_parity(objects)

    def test_pair_blend_and_unit_conversion_carriers(self):
        pb_obj = cmds.polyCube(name="pair_blended")[0]
        pb = cmds.createNode("pairBlend")
        cmds.setKeyframe(pb, attribute="inTranslateX1", t=3, value=1)
        cmds.setKeyframe(pb, attribute="inTranslateX1", t=77, value=2)
        cmds.connectAttr(f"{pb}.outTranslateX", f"{pb_obj}.translateX")

        uc_obj = cmds.polyCube(name="unit_converted")[0]
        driver = cmds.createNode("animCurveTL", name="mm_curve")
        cmds.setKeyframe(driver, t=5, value=10)
        cmds.setKeyframe(driver, t=55, value=20)
        uc = cmds.createNode("unitConversion")
        cmds.connectAttr(f"{driver}.output", f"{uc}.input")
        cmds.connectAttr(f"{uc}.output", f"{uc_obj}.rotateZ")

        objects = cmds.ls([pb_obj, uc_obj], dag=True, long=True)
        self.assertEqual(self._brute_times(objects), [3.0, 5.0, 55.0, 77.0])
        self._assert_parity(objects)

    def test_non_keyable_plug_is_not_a_key(self):
        """``keyframe`` reads keyable plugs only; a curve on a mesh shape's
        visibility or on a channel made non-keyable must stay invisible."""
        obj = cmds.polyCube(name="nonkeyable")[0]
        cmds.setKeyframe(obj, attribute="translateY", t=1, value=0)
        cmds.setKeyframe(obj, attribute="translateY", t=13, value=1)
        cmds.setKeyframe(obj, attribute="rotateY", t=7, value=0)
        cmds.setAttr(f"{obj}.translateY", keyable=False, channelBox=True)
        shape = cmds.listRelatives(obj, shapes=True, fullPath=True)[0]
        cmds.setKeyframe(shape, attribute="visibility", t=41, value=1)

        objects = cmds.ls(obj, dag=True, long=True)
        self.assertEqual(self._brute_times(objects), [7.0])
        self._assert_parity(objects)

    def test_locked_plug_character_set_and_blend_weighted(self):
        """Three more routes measured against ``keyframe`` itself: a LOCKED
        keyable plug is ignored, a character-set member is read through the
        set, and driven keys behind a ``blendWeighted`` are invisible."""
        locked = cmds.polyCube(name="locked")[0]
        cmds.setKeyframe(locked, attribute="translateY", t=3, value=1)
        cmds.setAttr(f"{locked}.translateY", lock=True)

        member = cmds.polyCube(name="member")[0]
        cmds.setKeyframe(member, attribute="translateZ", t=4, value=1)
        cmds.character(member, name="cset")

        drv, tgt = cmds.polyCube(name="drv")[0], cmds.polyCube(name="tgt")[0]
        for value, driver_value in ((0, 0), (5, 10)):
            cmds.setDrivenKeyframe(
                f"{tgt}.translateY", cd=f"{drv}.translateX", dv=driver_value, v=value
            )
        cmds.setDrivenKeyframe(f"{tgt}.translateY", cd=f"{drv}.translateZ", dv=0, v=0)
        self.assertEqual(
            cmds.nodeType(cmds.listConnections(f"{tgt}.translateY")[0]), "blendWeighted"
        )

        objects = cmds.ls([locked, member, tgt], dag=True, long=True)
        self.assertEqual(self._brute_times(objects), [4.0])
        self._assert_parity(objects)

    def test_curve_as_object_and_input_spelling(self):
        obj = cmds.polyCube(name="spelled")[0]
        cmds.setKeyframe(obj, attribute="translateY", t=1, value=0)
        curve = cmds.listConnections(f"{obj}.translateY", type="animCurve")[0]
        cmds.polyCube(name="unkeyed")
        # Short names come back short and in input order; a curve counts as
        # its own carrier; a missing name is dropped rather than raising.
        self.assertEqual(
            mtk.AnimUtils.keyed_nodes(["unkeyed", curve, "spelled"]), [curve, "spelled"]
        )
        self.assertEqual(mtk.AnimUtils.keyed_nodes([]), [])
        self.assertEqual(mtk.AnimUtils.keyed_nodes(["unkeyed"]), [])
        self.assertEqual(
            mtk.AnimUtils.keyed_nodes(["no_such_node", "spelled"]), ["spelled"]
        )
        self.assertEqual(mtk.AnimUtils.keyed_nodes(["no_such_node"]), [])
        self.assertEqual(mtk.AnimUtils.get_keyframe_times(["unkeyed"]), None)
        self.assertEqual(
            mtk.AnimUtils.get_keyframe_times([obj, "unkeyed"], as_range=True),
            (1.0, 1.0),
        )


class TestGetKeyCurves(MayaTkTestCase):
    """``get_key_curves`` reads what Maya evaluates: the graph editor's model.

    Every case compares ``KeyCurve.evaluate`` with Maya's own
    ``keyframe -q -eval`` -- inside the keys, across mixed tangent types and
    weighted curves, and out past both ends under every infinity mode.
    """

    TYPES = ("spline", "linear", "flat", "clamped", "plateau", "auto")
    OUT_TYPES = TYPES + ("step", "stepnext")
    IN_TYPES = TYPES + ("stepnext",)  # Maya refuses an in-tangent "step"

    def _curve(
        self, attr="translateX", keys=((0, 0.0), (8, 6.0), (15, -2.0), (24, 3.0))
    ):
        node = cmds.polyCube()[0]
        for t, v in keys:
            cmds.setKeyframe(node, attribute=attr, time=t, value=v)
        return cmds.listConnections(f"{node}.{attr}", type="animCurve")[0]

    def _assert_matches_maya(self, crv, lo=-30.0, hi=60.0, step=0.37):
        curve = mtk.AnimUtils.get_key_curves([crv])[0]
        t = lo
        while t <= hi:
            want = cmds.keyframe(crv, query=True, eval=True, time=(t, t))[0]
            self.assertAlmostEqual(
                curve.evaluate(t), want, places=4, msg=f"{crv} at {t}"
            )
            t += step
        return curve

    def test_every_tangent_type_pair_evaluates_as_maya_does(self):
        for out_type in self.OUT_TYPES:
            for in_type in self.IN_TYPES:
                crv = self._curve()
                cmds.keyTangent(crv, edit=True, time=(8, 8), outTangentType=out_type)
                cmds.keyTangent(crv, edit=True, time=(15, 15), inTangentType=in_type)
                self._assert_matches_maya(crv, 0, 24, 0.25)

    def test_weighted_and_broken_handles(self):
        crv = self._curve(attr="rotateY")
        cmds.keyTangent(crv, edit=True, weightedTangents=True)
        cmds.keyTangent(crv, edit=True, weightLock=False, lock=False)
        cmds.keyTangent(crv, edit=True, time=(8, 8), outAngle=40, outWeight=6)
        cmds.keyTangent(crv, edit=True, time=(15, 15), inAngle=-25, inWeight=2.5)
        curve = self._assert_matches_maya(crv, 0, 24, 0.25)
        self.assertTrue(curve.weighted)
        self.assertTrue(curve.keys[1].broken)

    def test_a_handle_longer_than_its_span_follows_maya(self):
        """Maya evaluates an overreaching weighted handle by its own rule; the
        span carries Maya's samples, so the model still matches it."""
        crv = self._curve()
        cmds.keyTangent(crv, edit=True, weightedTangents=True)
        cmds.keyTangent(crv, edit=True, weightLock=False, lock=False)
        cmds.keyTangent(crv, edit=True, time=(8, 8), outAngle=30, outWeight=20)
        curve = mtk.AnimUtils.get_key_curves([crv])[0]
        samples = curve.keys[1].samples
        self.assertTrue(samples, "the overreaching span is sampled")
        self.assertIsNone(curve.keys[0].samples, "the others are cubics")
        for t, _v in samples:  # Maya's own values, wherever the model holds one
            want = cmds.keyframe(crv, query=True, eval=True, time=(t, t))[0]
            self.assertAlmostEqual(curve.evaluate(t), want, places=6)
        # Between samples it is a line: close where the span is smooth (a
        # 20-frame handle on a 7-frame span drops near-vertically before 15).
        for t in (8.4, 9.7, 11.3, 12.6, 13.4):
            want = cmds.keyframe(crv, query=True, eval=True, time=(t, t))[0]
            self.assertAlmostEqual(curve.evaluate(t), want, delta=0.01)

    def test_every_infinity_mode_on_both_sides(self):
        for mode in ("constant", "linear", "cycle", "cycleRelative", "oscillate"):
            crv = self._curve()
            # Sloped ends, so a linear infinity that read as constant shows.
            cmds.keyTangent(crv, edit=True, time=(0, 0), inAngle=30, outAngle=30)
            cmds.keyTangent(crv, edit=True, time=(24, 24), inAngle=-20, outAngle=-20)
            plug = cmds.listConnections(f"{crv}.output", plugs=True)[0]
            cmds.setInfinity(plug, preInfinite=mode, postInfinite=mode)
            curve = self._assert_matches_maya(crv)
            self.assertEqual(
                curve.pre_infinity, {"cycleRelative": "cycle_offset"}.get(mode, mode)
            )

    def test_a_line_past_an_end_follows_its_tangent_whatever_the_key(self):
        """Bug, fixed 2026-12-24: a stepped first key read as holding before it, and a straight
        end key, which Maya leaves level, as going on along its span."""
        for in_type in ("spline", "linear", "auto", "clamped", "plateau", "flat"):
            for out_type in self.OUT_TYPES:
                crv = self._curve()
                cmds.keyTangent(crv, edit=True, inTangentType=in_type, outTangentType=out_type)
                plug = cmds.listConnections(f"{crv}.output", plugs=True)[0]
                cmds.setInfinity(plug, preInfinite="linear", postInfinite="linear")
                self._assert_matches_maya(crv, -30.0, 60.0, 1.37)
                self._assert_written_back(crv)

    def _assert_written_back(self, crv):
        """*crv* read, written onto a fresh curve of other keys, read again:
        the same keys, steps and breaks, playing as Maya plays *crv*."""
        curve = mtk.AnimUtils.get_key_curves([crv])[0]
        attr = curve.label.rsplit(".", 1)[1]
        other = self._curve(attr=attr, keys=((3, 1.0), (8, 9.0), (30, 0.0)))
        self.assertEqual(mtk.AnimUtils.set_key_curves({other: curve}), [])
        back = mtk.AnimUtils.get_key_curves([other])[0]
        self.assertEqual(back.times(), curve.times())
        self.assertEqual([k.interpolation for k in back.keys], [k.interpolation for k in curve.keys])
        self.assertEqual([k.broken for k in back.keys], [k.broken for k in curve.keys])
        self.assertEqual((back.pre_infinity, back.post_infinity), (curve.pre_infinity, curve.post_infinity))
        t = -6.0
        while t <= 40.0:
            want = cmds.keyframe(crv, query=True, eval=True, time=(t, t))[0]
            got = cmds.keyframe(other, query=True, eval=True, time=(t, t))[0]
            self.assertAlmostEqual(got, want, places=4, msg=f"{crv} at {t}")
            t += 0.25
        return back

    def test_a_curve_written_back_plays_and_keys_as_it_was(self):
        """``set_key_curves`` is the reader's inverse, curve for curve."""
        for out_type in ("spline", "linear", "flat", "step", "stepnext"):
            crv = self._curve()
            cmds.keyTangent(crv, edit=True, time=(8, 8), outTangentType=out_type)
            self.assertFalse(self._assert_written_back(crv).weighted)
        crv = self._curve(attr="rotateY")
        cmds.keyTangent(crv, edit=True, weightedTangents=True)
        cmds.keyTangent(crv, edit=True, weightLock=False, lock=False)
        cmds.keyTangent(crv, edit=True, time=(8, 8), outAngle=40, outWeight=6)
        cmds.keyTangent(crv, edit=True, time=(15, 15), inAngle=-25, inWeight=2.5)
        self.assertTrue(self._assert_written_back(crv).weighted)
        crv = self._curve()
        cmds.setInfinity(cmds.listConnections(f"{crv}.output", plugs=True)[0], preInfinite="cycle", postInfinite="cycleRelative")
        self._assert_written_back(crv)

    def test_an_ntsc_scene_reads_the_same_way(self):
        cmds.currentUnit(time="ntsc")
        try:
            self._assert_matches_maya(self._curve(), 0, 24, 0.5)
        finally:
            cmds.currentUnit(time="film")

    def test_ids_labels_and_flags(self):
        crv = self._curve()
        cmds.keyframe(crv, edit=True, time=(8, 8), breakdown=True)
        curve = mtk.AnimUtils.get_key_curves([crv, "noSuchCurve"])[0]
        self.assertEqual(curve.curve_id, crv)
        self.assertTrue(curve.label.endswith(".translateX"))
        self.assertEqual([k.breakdown for k in curve.keys], [False, True, False, False])
        self.assertEqual(mtk.AnimUtils.get_key_curves(["noSuchCurve"]), [])

    def test_euler_filter_unwraps_rotation_curves_only(self):
        node = cmds.polyCube()[0]
        for t, rx, tx in (
            (0, 170.0, 170.0),
            (10, -170.0, -170.0),
            (20, -150.0, -150.0),
        ):
            cmds.setKeyframe(node, attribute="rotateX", time=t, value=rx)
            cmds.setKeyframe(node, attribute="translateX", time=t, value=tx)
        done = mtk.AnimUtils.euler_filter([node])
        rot = cmds.listConnections(f"{node}.rotateX", type="animCurve")[0]
        self.assertEqual(done, [rot])
        self.assertEqual(
            [round(v, 6) for v in cmds.keyframe(rot, query=True, valueChange=True)],
            [170.0, 190.0, 210.0],
        )
        self.assertEqual(
            cmds.getAttr(f"{node}.translateX", time=10), -170.0, "not a rotation"
        )

    def test_shift_key_values_offsets_only_the_named_keys(self):
        crv = self._curve()
        n = mtk.AnimUtils.shift_key_values(
            {crv: [(8.0, 1.5), (15.0, 1.5), (24.0, -1.0)]}
        )
        self.assertEqual(n, 3)
        self.assertEqual(
            cmds.keyframe(crv, query=True, valueChange=True), [0.0, 7.5, -0.5, 2.0]
        )


class TestAnimationPanelOps(MayaTkTestCase):
    """The operations tentacle's composed Animation panel calls (twins in blendertk)."""

    def _keyed(self, name, attr="translateX", keys=((1, 0.0), (10, 10.0))):
        node = cmds.polyCube(name=name)[0]
        for t, v in keys:
            cmds.setKeyframe(node, attribute=attr, time=t, value=v)
        return node

    def _curve(self, node, attr="translateX"):
        return cmds.listConnections(f"{node}.{attr}", type="animCurve")[0]

    def test_set_key_interpolation_linear_sets_the_chosen_sides(self):
        node = self._keyed("interp_linear")
        cmds.select(node, replace=True)
        result = AnimUtils.set_key_interpolation(
            None, interpolation="linear", keys="all", tangent="both"
        )
        crv = self._curve(node)
        self.assertEqual(result["curves"], 1)
        self.assertEqual(
            set(cmds.keyTangent(crv, query=True, outTangentType=True)), {"linear"}
        )
        self.assertEqual(
            set(cmds.keyTangent(crv, query=True, inTangentType=True)), {"linear"}
        )

    def test_set_key_interpolation_stepped_steps_the_out_side(self):
        node = self._keyed("interp_step")
        cmds.select(node, replace=True)
        AnimUtils.set_key_interpolation(None, interpolation="stepped", keys="all")
        self.assertEqual(
            set(cmds.keyTangent(self._curve(node), query=True, outTangentType=True)),
            {"step"},
        )

    def test_set_key_interpolation_refuses_selected_with_no_keys_picked(self):
        node = self._keyed("interp_none")
        cmds.select(node, replace=True)
        cmds.selectKey(clear=True)
        with self.assertRaises(ValueError):
            AnimUtils.set_key_interpolation(None, keys="selected")

    def test_repair_fractional_keys_reports_and_reaches_descendants(self):
        root = self._keyed("frac_root", keys=((1.3, 0.0), (4.8, 1.0)))
        child = self._keyed("frac_child", keys=((2.2, 0.0), (9.0, 1.0)))
        cmds.parent(child, root)
        report = AnimUtils.repair_fractional_keys([root])
        self.assertEqual(report["curves"], 2)
        self.assertEqual(report["snapped"], 3)
        self.assertEqual(report["off_frame"], 0)
        self.assertEqual(
            sorted(cmds.keyframe(self._curve(root), query=True, timeChange=True)),
            [1.0, 5.0],
        )

    def test_repair_fractional_keys_on_an_unanimated_selection_finds_no_curves(self):
        elsewhere = self._keyed("frac_elsewhere", keys=((1.3, 0.0),))
        bare = cmds.polyCube(name="frac_bare")[0]
        report = AnimUtils.repair_fractional_keys([bare])
        self.assertEqual(report, {"curves": 0, "snapped": 0, "off_frame": 0})
        self.assertEqual(
            cmds.keyframe(self._curve(elsewhere), query=True, timeChange=True), [1.3]
        )

    def test_copied_key_counts(self):
        counts = AnimUtils.copied_key_counts(
            {"a": {"tx": [{"time": 1}, {"time": 2}], "ty": 1.0}, "b": {"tz": 0.0}}
        )
        self.assertEqual(counts, {"keys": 4, "attributes": 3, "objects": 2})
        self.assertEqual(
            AnimUtils.copied_key_counts({}), {"keys": 0, "attributes": 0, "objects": 0}
        )

    def test_transfer_keyframes_none_reads_the_selection(self):
        source = self._keyed("xfer_src", keys=((1, 0.0), (10, 5.0)))
        target = cmds.polyCube(name="xfer_tgt")[0]
        cmds.select([source, target], replace=True)
        AnimUtils.transfer_keyframes(None)
        self.assertEqual(
            sorted(cmds.keyframe(f"{target}.translateX", query=True, timeChange=True)),
            [1.0, 10.0],
        )

    def test_transfer_keyframes_none_refuses_a_lone_object(self):
        cmds.select(self._keyed("xfer_alone"), replace=True)
        with self.assertRaises(ValueError):
            AnimUtils.transfer_keyframes(None)

    def test_tie_keyframes_answers_the_bookends_it_inserted(self):
        node = self._keyed("tie_count", keys=((5, 0.0), (10, 1.0)))
        cmds.playbackOptions(minTime=1, maxTime=20)
        self.assertEqual(AnimUtils.tie_keyframes([node]), 2)
        self.assertEqual(AnimUtils.tie_keyframes([node]), 0, "already tied")

    def test_fit_playback_range_answers_the_range_it_set(self):
        node = self._keyed("fit_range", keys=((3, 0.0), (42, 1.0)))
        self.assertEqual(AnimUtils.fit_playback_range([node]), (3.0, 42.0))
        bare = cmds.polyCube(name="fit_bare")[0]
        self.assertIsNone(AnimUtils.fit_playback_range([bare]))

    def test_set_visibility_keys_current_keys_the_playhead(self):
        node = cmds.polyCube(name="vis_current")[0]  # no keyed range needed
        cmds.currentTime(7)
        self.assertEqual(
            AnimUtils.set_visibility_keys([node], visible=False, when="current"), 1
        )
        self.assertEqual(
            cmds.keyframe(f"{node}.visibility", query=True, timeChange=True), [7.0]
        )

    def test_scale_keys_auto_narrows_uniform_to_the_selected_keys(self):
        node = self._keyed("scale_auto", keys=((0, 0.0), (10, 1.0), (30, 2.0)))
        crv = self._curve(node)
        cmds.selectKey(crv, time=(0, 10), replace=True)
        mtk.ScaleKeys.scale_keys(
            objects=[node], factor=2.0, keys="auto", snap_mode="none"
        )
        times = sorted(cmds.keyframe(crv, query=True, timeChange=True))
        self.assertIn(30.0, times, "the unselected key moved")
        self.assertNotIn(60.0, times, "the unselected key was scaled too")

    def test_optimize_keys_none_is_the_scene(self):
        node = self._keyed("opt_scene", attr="translateY", keys=((0, 0.0), (10, 0.0)))
        stats = {}
        AnimUtils.optimize_keys(None, quiet=True, stats=stats)
        self.assertGreater(stats.get("curves_before", 0), 0)
        self.assertFalse(cmds.listConnections(f"{node}.translateY", type="animCurve"))


class TestAddIntermediateKeysPass(MayaTkTestCase):
    """``add_intermediate_keys`` reads every plug's values in one scene evaluation per
    frame, not one per plug per frame (Assessment finding 3, 2026-10-26), and keys the
    value each curve had before any key went in."""

    def setUp(self):
        super().setUp()
        self.nodes = []
        for name, (start, end) in (("pass_a", (1, 9)), ("pass_b", (3, 12))):
            node = cmds.polyCube(name=name)[0]
            for attr, scale in (("translateX", 1.0), ("translateY", 2.0), ("rotateZ", 5.0)):
                cmds.setKeyframe(node, attribute=attr, time=start, value=0.0)
                cmds.setKeyframe(node, attribute=attr, time=end, value=scale * 10)
            self.nodes.append((node, start, end))

    def _scrubs(self, **kwargs):
        """Run the op and return how many times it moved the playhead."""
        original = cmds.currentTime
        with patch.object(cmds, "currentTime", wraps=original) as spy:
            AnimUtils.add_intermediate_keys([n for n, _, _ in self.nodes], **kwargs)
        return sum(1 for call in spy.call_args_list if call.kwargs.get("edit"))

    def test_values_are_read_once_per_frame_for_every_plug(self):
        frames = set()
        for _, start, end in self.nodes:
            frames.update(range(start + 1, end))
        scrubs = self._scrubs(include_flat=True)
        # one read pass + one write pass over the frames, and the restore
        self.assertLessEqual(scrubs, 2 * len(frames) + 1)

    def test_each_new_key_holds_the_curve_value_before_the_pass(self):
        expected = {}
        for node, start, end in self.nodes:
            for attr in ("translateX", "translateY", "rotateZ"):
                for frame in range(start + 1, end):
                    expected[(node, attr, frame)] = cmds.getAttr(
                        f"{node}.{attr}", time=frame
                    )
        self._scrubs(include_flat=True)
        for (node, attr, frame), value in expected.items():
            keyed = cmds.keyframe(
                f"{node}.{attr}", query=True, time=(frame, frame), valueChange=True
            )
            self.assertTrue(keyed, f"no key on {node}.{attr} at {frame}")
            self.assertAlmostEqual(keyed[0], value, places=5)

if __name__ == "__main__":
    unittest.main(verbosity=2)
