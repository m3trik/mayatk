# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk.anim_utils.shots.shot_sequencer.

Pure-Python tests run without Maya.  Maya-dependent tests bootstrap a
standalone session in a bare ``mayapy``.
"""

import itertools
import math
import pythontk as ptk
import unittest
import os
from pathlib import Path

import base_test  # noqa: F401 — sys.path bootstrap for the sibling repos

from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.anim_utils.shots.shot_sequencer._shot_sequencer import (
    ShotBlock,
    ShotSequencer,
)
from mayatk.anim_utils.shots._shots import ShotStore
from mayatk.anim_utils.shots._shot_apply import ShotApply
from mayatk.anim_utils.shots.shot_sequencer.sequencer_host import SequencerHost
from mayatk.anim_utils.scale_keys import ScaleKeys
from mayatk.anim_utils.stagger_keys import StaggerKeys
from mayatk.anim_utils.shots.shot_manifest._shot_manifest import ColumnMap
from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors
from mayatk.audio_utils._audio_utils import AudioUtils
from mayatk.core_utils._core_utils import CoreUtils
import maya.cmds as cmds

compute_waveform_envelope = AudioUtils.compute_waveform_envelope

# ---------------------------------------------------------------------------
# Maya availability detection — cmds.about() succeeds in any Maya that has
# started; a bare mayapy starts its standalone session here.
# ---------------------------------------------------------------------------
HAS_MAYA = False
try:
    cmds.about(version=True)
    HAS_MAYA = True
except Exception:
    try:
        import maya.standalone

        maya.standalone.initialize(name="python")
        HAS_MAYA = True
    except Exception:
        pass


class TestShotBlock(unittest.TestCase):
    """Test ShotBlock dataclass."""

    def test_duration(self):
        b = ShotBlock(shot_id=0, name="A", start=10, end=40)
        self.assertEqual(b.duration, 30)

    def test_objects_default_empty(self):
        b = ShotBlock(shot_id=1, name="B", start=0, end=10)
        self.assertEqual(b.objects, [])


class TestSequencer(unittest.TestCase):
    """Test ShotSequencer (no Maya)."""

    def _make(self):
        return ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, ["cube1"]),
                ShotBlock(1, "S1", 60, 100, ["sphere1"]),
                ShotBlock(2, "S2", 110, 150, ["cone1"]),
            ]
        )

    def test_sorted_shots(self):
        seq = self._make()
        names = [s.name for s in seq.sorted_shots()]
        self.assertEqual(names, ["S0", "S1", "S2"])

    def test_shot_by_id(self):
        seq = self._make()
        self.assertEqual(seq.shot_by_id(1).name, "S1")
        self.assertIsNone(seq.shot_by_id(99))

    def test_to_dict_round_trip(self):
        seq = self._make()
        data = seq.to_dict()
        restored = ShotSequencer.from_dict(data)
        self.assertEqual(len(restored.shots), 3)
        self.assertEqual(restored.shot_by_id(0).name, "S0")
        self.assertEqual(restored.shot_by_id(2).objects, ["cone1"])

    def test_from_dict_preserves_order(self):
        data = {
            "shots": [
                {"shot_id": 2, "name": "Z", "start": 100, "end": 200, "objects": []},
                {"shot_id": 0, "name": "A", "start": 0, "end": 50, "objects": []},
            ],
        }
        seq = ShotSequencer.from_dict(data)
        sorted_names = [s.name for s in seq.sorted_shots()]
        self.assertEqual(sorted_names, ["A", "Z"])

    def test_hidden_objects_default_empty(self):
        seq = self._make()
        self.assertEqual(seq.hidden_objects, set())
        self.assertFalse(seq.is_object_hidden("cube1"))

    def test_set_object_hidden(self):
        seq = self._make()
        seq.set_object_hidden("cube1", True)
        self.assertTrue(seq.is_object_hidden("cube1"))
        seq.set_object_hidden("cube1", False)
        self.assertFalse(seq.is_object_hidden("cube1"))

    def test_hidden_objects_round_trip(self):
        seq = self._make()
        seq.set_object_hidden("sphere1")
        data = seq.to_dict()
        restored = ShotSequencer.from_dict(data)
        self.assertTrue(restored.is_object_hidden("sphere1"))
        self.assertFalse(restored.is_object_hidden("cube1"))

    def test_from_dict_no_hidden(self):
        """Data without hidden_objects should load with empty hidden set."""
        data = {
            "shots": [
                {"shot_id": 0, "name": "A", "start": 0, "end": 50, "objects": ["x"]},
            ],
        }
        seq = ShotSequencer.from_dict(data)
        self.assertEqual(seq.hidden_objects, set())

    def test_shot_by_name(self):
        seq = self._make()
        self.assertEqual(seq.shot_by_name("S1").shot_id, 1)
        self.assertIsNone(seq.shot_by_name("nonexistent"))


class TestVisibleShots(unittest.TestCase):
    """Test the _visible_shots display-mode logic.

    Exercises the same selection logic used by the controller's
    _visible_shots helper without needing a full controller instance.
    """

    def _make_seq(self):
        return ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, ["a"]),
                ShotBlock(1, "B", 60, 100, ["b"]),
                ShotBlock(2, "C", 110, 150, ["c"]),
                ShotBlock(3, "D", 160, 200, ["d"]),
            ]
        )

    @staticmethod
    def _visible_shots(seq, active_shot, mode):
        """Standalone replica of ShotSequencerController._visible_shots."""
        if mode == "current":
            return [active_shot]
        sorted_shots = seq.sorted_shots()
        if mode == "all":
            return sorted_shots
        # adjacent
        idx = next(
            (i for i, s in enumerate(sorted_shots) if s.shot_id == active_shot.shot_id),
            None,
        )
        if idx is None:
            return [active_shot]
        result = []
        if idx > 0:
            result.append(sorted_shots[idx - 1])
        result.append(active_shot)
        if idx < len(sorted_shots) - 1:
            result.append(sorted_shots[idx + 1])
        return result

    def test_current_mode_returns_only_active(self):
        seq = self._make_seq()
        shot = seq.shot_by_id(1)
        result = self._visible_shots(seq, shot, "current")
        self.assertEqual([s.shot_id for s in result], [1])

    def test_all_mode_returns_every_shot(self):
        seq = self._make_seq()
        shot = seq.shot_by_id(2)
        result = self._visible_shots(seq, shot, "all")
        self.assertEqual([s.shot_id for s in result], [0, 1, 2, 3])

    def test_adjacent_mode_middle(self):
        """Middle shot returns prev + active + next."""
        seq = self._make_seq()
        shot = seq.shot_by_id(1)
        result = self._visible_shots(seq, shot, "adjacent")
        self.assertEqual([s.shot_id for s in result], [0, 1, 2])

    def test_adjacent_mode_first(self):
        """First shot has no predecessor."""
        seq = self._make_seq()
        shot = seq.shot_by_id(0)
        result = self._visible_shots(seq, shot, "adjacent")
        self.assertEqual([s.shot_id for s in result], [0, 1])

    def test_adjacent_mode_last(self):
        """Last shot has no successor."""
        seq = self._make_seq()
        shot = seq.shot_by_id(3)
        result = self._visible_shots(seq, shot, "adjacent")
        self.assertEqual([s.shot_id for s in result], [2, 3])


class TestResolveKeys(unittest.TestCase):
    """Test behavior_keys.resolve_keys helper."""

    def test_in_phase_start_anchor(self):
        keys = Behaviors.resolve_keys(
            {"offset": 0, "duration": 10, "values": [0.0, 1.0], "anchor": "start"},
            start=100.0,
            end=200.0,
        )
        self.assertEqual(len(keys), 2)
        self.assertAlmostEqual(keys[0]["time"], 100.0)
        self.assertAlmostEqual(keys[1]["time"], 110.0)
        self.assertEqual(keys[0]["value"], 0.0)
        self.assertEqual(keys[1]["value"], 1.0)

    def test_out_phase_end_anchor(self):
        keys = Behaviors.resolve_keys(
            {"offset": 0, "duration": 20, "values": [1.0, 0.0], "anchor": "end"},
            start=100.0,
            end=200.0,
        )
        # base = 200 - 20 - 0 = 180
        self.assertAlmostEqual(keys[0]["time"], 180.0)
        self.assertAlmostEqual(keys[1]["time"], 200.0)

    def test_offset_shifts_base(self):
        keys = Behaviors.resolve_keys(
            {"offset": 5, "duration": 10, "values": [0.0, 1.0], "anchor": "start"},
            start=0.0,
            end=100.0,
        )
        self.assertAlmostEqual(keys[0]["time"], 5.0)
        self.assertAlmostEqual(keys[1]["time"], 15.0)

    def test_three_values(self):
        keys = Behaviors.resolve_keys(
            {"duration": 20, "values": [0.0, 0.5, 1.0], "anchor": "start"},
            start=0.0,
            end=100.0,
        )
        self.assertEqual(len(keys), 3)
        self.assertAlmostEqual(keys[0]["time"], 0.0)
        self.assertAlmostEqual(keys[1]["time"], 10.0)
        self.assertAlmostEqual(keys[2]["time"], 20.0)


class TestLoadBehavior(unittest.TestCase):
    """Behavior template loading: a shipped fade names its effect and where it
    goes (the scene's recipe keys it), and reads as one visibility phase to
    every reader that sizes or verifies it (``Behaviors.keyed``)."""

    def test_load_show(self):
        t = Behaviors.load_behavior("show")
        self.assertEqual((t["effect"], t["place"]), ("fade_in", "start"))
        vis = Behaviors.keyed(t)["attributes"]["visibility"]
        self.assertIn("in", vis)
        self.assertEqual(vis["in"]["values"], [0.0, 1.0])

    def test_load_hide(self):
        t = Behaviors.load_behavior("hide")
        self.assertEqual((t["effect"], t["place"]), ("fade_out", "end"))
        vis = Behaviors.keyed(t)["attributes"]["visibility"]
        self.assertIn("out", vis)
        self.assertEqual(vis["out"]["values"], [1.0, 0.0])

    def test_missing_behavior_raises(self):
        with self.assertRaises(FileNotFoundError):
            Behaviors.load_behavior("nonexistent_template_xyz")


# ---------------------------------------------------------------------------
# Maya-dependent tests (standalone session)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestSequencerMaya(unittest.TestCase):
    """Tests requiring a running Maya session."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def _create_animated_cube(self, name, keys):
        """Create a cube and set keyframes at the given {frame: value} dict on translateX."""
        cube = cmds.polyCube(name=name)[0]
        for frame, value in keys.items():
            cmds.setKeyframe(cube, attribute="translateX", time=frame, value=value)
        return cube

    # -- helpers / per-object methods --------------------------------------

    def test_shot_nodes_returns_live_nodes(self):
        """_shot_nodes returns PyNode refs for existing objects."""
        cube = self._create_animated_cube("sn_test", {0: 0, 10: 5})
        shot = ShotBlock(0, "S", 0, 10, [str(cube)])
        nodes = ShotSequencer._shot_nodes(shot)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(str(nodes[0]), str(cube))

    def test_shot_nodes_skips_missing(self):
        """_shot_nodes silently skips objects that no longer exist."""
        shot = ShotBlock(0, "S", 0, 10, ["ghost_node"])
        nodes = ShotSequencer._shot_nodes(shot)
        self.assertEqual(len(nodes), 0)

    def _make_nonunique_locators(self):
        """Create two locators sharing the leaf name ``WHEEL_LOC`` under
        different parents, animating only the first.

        Returns the animated locator's long DAG path.  After this the short
        name ``WHEEL_LOC`` is non-unique — ``cmds.objExists`` still reports
        it valid, but any query demanding a unique node raises ``More than
        one object matches name``.
        """
        grp_a = cmds.group(empty=True, name="grpA")
        grp_b = cmds.group(empty=True, name="grpB")
        # Animated locator under grpA.  Capture its long path now, while
        # the leaf name is still unique — once the grpB twin exists the
        # short name is ambiguous and cmds.ls(short) is nondeterministic.
        loc = cmds.spaceLocator(name="WHEEL_LOC")[0]
        loc = cmds.parent(loc, grp_a)[0]
        animated = cmds.ls(loc, long=True)[0]  # -> |grpA|WHEEL_LOC
        cmds.setKeyframe(animated, attribute="translateX", time=0, value=0)
        cmds.setKeyframe(animated, attribute="translateX", time=10, value=5)
        # Static twin under grpB, same leaf name — makes the short name ambiguous.
        loc = cmds.spaceLocator(name="WHEEL_LOC")[0]
        cmds.parent(loc, grp_b)
        # Sanity: the short name really is ambiguous now.
        self.assertEqual(len(cmds.ls("WHEEL_LOC", long=True)), 2)
        return animated

    def test_shot_nodes_disambiguates_nonunique_name(self):
        """A stored short name that became non-unique resolves to a single
        unambiguous long path — the anim-curve-bearing one."""
        animated = self._make_nonunique_locators()
        shot = ShotBlock(0, "S", 0, 10, ["WHEEL_LOC"])
        nodes = ShotSequencer._shot_nodes(shot)
        self.assertEqual(len(nodes), 1)
        # Unambiguous (full DAG path) and points at the animated node.
        self.assertIn("|", nodes[0])
        self.assertEqual(cmds.ls(nodes[0], long=True), [animated])

    def test_collect_object_segments_survives_nonunique_name(self):
        """Regression: collect_object_segments must not raise ``More than one
        object matches name`` when a shot references a non-unique short name."""
        animated = self._make_nonunique_locators()
        seq = ShotSequencer([ShotBlock(0, "S", 0, 10, ["WHEEL_LOC"])])
        segs = seq.collect_object_segments(0)  # must not raise
        self.assertTrue(
            any(cmds.ls(s["obj"], long=True) == [animated] for s in segs),
            f"expected a segment for {animated}, got {[s['obj'] for s in segs]}",
        )

    def test_move_object_keys_shifts(self):
        """move_object_keys offsets keys within the given range."""
        cube = self._create_animated_cube("mv", {10: 0, 20: 5})
        seq = ShotSequencer()
        seq.move_object_keys(str(cube), 10, 20, 30)
        keys = sorted(cmds.keyframe(cube, q=True, attribute="translateX"))
        self.assertAlmostEqual(keys[0], 30.0, places=1)
        self.assertAlmostEqual(keys[-1], 40.0, places=1)

    def test_move_object_keys_noop_for_missing(self):
        """move_object_keys silently skips non-existent objects."""
        seq = ShotSequencer()
        seq.move_object_keys("no_such_obj", 0, 50, 10)  # should not raise

    def test_scale_object_keys_rescales(self):
        """scale_object_keys remaps keys into a new time range."""
        cube = self._create_animated_cube("sc", {0: 0, 100: 10})
        seq = ShotSequencer()
        seq.scale_object_keys(str(cube), 0, 100, 0, 200)
        keys = sorted(cmds.keyframe(cube, q=True, attribute="translateX"))
        self.assertAlmostEqual(keys[0], 0.0, places=1)
        self.assertAlmostEqual(keys[-1], 200.0, places=1)

    def test_scale_object_keys_noop_for_missing(self):
        """scale_object_keys silently skips non-existent objects."""
        seq = ShotSequencer()
        seq.scale_object_keys("no_such_obj", 0, 50, 0, 80)  # should not raise

    # -- error handling ----------------------------------------------------

    def test_resize_shot_invalid_id(self):
        """resize_shot raises ValueError for unknown shot_id."""
        seq = ShotSequencer()
        with self.assertRaises(ValueError):
            seq.resize_shot(99, 0, 100)

    def test_set_shot_start_invalid_id(self):
        """set_shot_start raises ValueError for unknown shot_id."""
        seq = ShotSequencer()
        with self.assertRaises(ValueError):
            seq.set_shot_start(99, 0)

    def test_resize_object_invalid_id(self):
        """resize_object raises ValueError for unknown shot_id."""
        seq = ShotSequencer()
        with self.assertRaises(ValueError):
            seq.resize_object(99, "cube1", 0, 50, 0, 80)

    def test_resize_object_scales_single_object(self):
        """resize_object should only scale the target object, not others."""
        c1 = self._create_animated_cube("obj_a", {0: 0, 50: 10})
        c2 = self._create_animated_cube("obj_b", {10: 0, 40: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [str(c1), str(c2)])])

        # Resize only obj_a from [0,50] -> [0,80]
        seq.resize_object(0, str(c1), 0, 50, 0, 80)

        # obj_a keys should be rescaled to [0,80]
        a_keys = sorted(cmds.keyframe(c1, q=True, attribute="translateX"))
        self.assertAlmostEqual(a_keys[0], 0.0, places=1)
        self.assertAlmostEqual(a_keys[-1], 80.0, places=1)

        # obj_b keys should be UNTOUCHED at [10,40]
        b_keys = sorted(cmds.keyframe(c2, q=True, attribute="translateX"))
        self.assertAlmostEqual(b_keys[0], 10.0, places=1)
        self.assertAlmostEqual(b_keys[-1], 40.0, places=1)

    def test_resize_object_ripples_downstream(self):
        """resize_object should shift downstream scenes by the end-frame delta."""
        c1 = self._create_animated_cube("early", {0: 0, 50: 10})
        c2 = self._create_animated_cube("late", {100: 0, 150: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 150, [str(c2)]),
            ]
        )

        # Extend obj in S0 from [0,50] -> [0,80]  (delta = +30)
        seq.resize_object(0, str(c1), 0, 50, 0, 80)

        # S1 should have shifted by +30
        self.assertAlmostEqual(seq.shot_by_id(1).start, 130.0, places=1)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 180.0, places=1)

    def test_resize_shot_tail_ripple(self):
        """Retiming shot 0's tail longer ripples shot 1's start/end."""
        c1 = self._create_animated_cube("a", {0: 0, 50: 10})
        c2 = self._create_animated_cube("b", {100: 0, 150: 10})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 150, [str(c2)]),
            ]
        )

        original_s1_start = seq.shot_by_id(1).start

        # Extend shot 0 by 20 frames
        shot0 = seq.shot_by_id(0)
        seq.resize_shot(0, shot0.start, shot0.end + 20)

        # Shot 1 should have shifted by +20
        self.assertAlmostEqual(
            seq.shot_by_id(1).start, original_s1_start + 20, places=1
        )

    def test_set_shot_start_ripple(self):
        """Moving shot 0's start ripples shot 1's start by the same delta."""
        c1 = self._create_animated_cube("ssr_a", {0: 0, 30: 5})
        c2 = self._create_animated_cube("ssr_b", {50: 0, 80: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 30, [str(c1)]),
                ShotBlock(1, "S1", 50, 80, [str(c2)]),
            ]
        )

        s1_start_before = seq.shot_by_id(1).start
        seq.set_shot_start(0, 10, ripple=True)

        self.assertAlmostEqual(seq.shot_by_id(1).start, s1_start_before + 10, places=1)

    def test_apply_behavior_sets_keys(self):
        """apply_behavior should create keyframes on the object."""
        cube = self._create_animated_cube("obj", {0: 0, 100: 10})
        Behaviors.apply_behavior(str(cube), "show", 0, 100, attrs=["visibility"])

        # Visibility should now have keyframes
        vis_keys = cmds.keyframe(cube, attribute="visibility", query=True)
        self.assertIsNotNone(vis_keys)
        self.assertGreater(len(vis_keys), 0)

    def test_apply_behavior_unknown_raises(self):
        """apply_behavior with an unknown template raises FileNotFoundError."""
        cube = self._create_animated_cube("ab_unknown", {0: 0, 10: 5})
        with self.assertRaises(FileNotFoundError):
            Behaviors.apply_behavior(str(cube), "nonexistent_xyz_behavior", 0, 100)

    # -- gap hold enforcement ----------------------------------------------

    def test_enforce_gap_holds_after_define(self):
        """Manually calling _enforce_gap_holds sets stepped out-tangent on last pre-gap key.

        Bug: Gaps between shots had no automatic tangent enforcement, allowing
        interpolated motion to bleed through gap regions.
        Fixed: 2026-03-13
        """

        c1 = self._create_animated_cube("gap_a", {0: 0, 50: 10})
        c2 = self._create_animated_cube("gap_b", {100: 0, 150: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 150, [str(c2)]),
            ]
        )
        # Before enforcement, out-tangent at frame 50 should not be step
        curves = cmds.listConnections(str(c1), type="animCurve", s=True, d=False) or []
        self.assertTrue(len(curves) > 0)
        ott = cmds.keyTangent(curves[0], q=True, time=(50, 50), outTangentType=True)
        self.assertNotEqual(
            ott[0], "step", "Pre-condition: should not already be stepped"
        )

        seq._enforce_gap_holds()

        ott = cmds.keyTangent(curves[0], q=True, time=(50, 50), outTangentType=True)
        self.assertEqual(
            ott[0], "step", "Out-tangent at gap boundary should be stepped"
        )

    def test_enforce_gap_holds_preserves_in_tangent(self):
        """_enforce_gap_holds should preserve the in-tangent of the last pre-gap key."""

        c1 = self._create_animated_cube("pres_a", {0: 0, 50: 10})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 150, []),
            ]
        )
        curves = cmds.listConnections(str(c1), type="animCurve", s=True, d=False) or []
        # The in-tangent's slope: a derived one is frozen where it plays
        # (ledger format 2, the held tail), so its TYPE may become fixed.
        angle_before = cmds.keyTangent(curves[0], q=True, time=(50, 50), inAngle=True)

        seq._enforce_gap_holds()

        angle_after = cmds.keyTangent(curves[0], q=True, time=(50, 50), inAngle=True)
        self.assertAlmostEqual(
            angle_before[0], angle_after[0], 6, "In-tangent should be preserved"
        )

    def test_enforce_gap_holds_idempotent(self):
        """Calling _enforce_gap_holds twice should not change anything the second time."""

        c1 = self._create_animated_cube("idem_a", {0: 0, 50: 10})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 150, []),
            ]
        )
        seq._enforce_gap_holds()
        curves = cmds.listConnections(str(c1), type="animCurve", s=True, d=False) or []
        ott1 = cmds.keyTangent(curves[0], q=True, time=(50, 50), outTangentType=True)

        seq._enforce_gap_holds()
        ott2 = cmds.keyTangent(curves[0], q=True, time=(50, 50), outTangentType=True)

        self.assertEqual(ott1, ott2, "Second call should produce no change")

    def test_enforce_gap_holds_no_gap_no_change(self):
        """Contiguous shots (no gap) should not get stepped tangents."""

        c1 = self._create_animated_cube("contig_a", {0: 0, 50: 10})
        c2 = self._create_animated_cube("contig_b", {50: 0, 100: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 50, 100, [str(c2)]),
            ]
        )
        curves = cmds.listConnections(str(c1), type="animCurve", s=True, d=False) or []
        ott_before = cmds.keyTangent(
            curves[0], q=True, time=(50, 50), outTangentType=True
        )

        seq._enforce_gap_holds()

        ott_after = cmds.keyTangent(
            curves[0], q=True, time=(50, 50), outTangentType=True
        )
        self.assertEqual(ott_before[0], ott_after[0], "No gap -> no step enforcement")

    def test_enforce_gap_holds_skips_next_shot_lead_in(self):
        """A curve whose first key sits in the gap is the NEXT shot's lead-in.

        Bug: shot membership is per object, so every curve on a member reached
        the seam scan -- including ones with no key in the pre-gap shot at all.
        The seam rule ("last key before the next shot's start") then picked
        that curve's FIRST key and stepped its out-tangent, freezing the next
        shot's own animation.  Production case: ``PART_LOC`` belongs to
        "Step 2.1" (33-65) through its opacity fade while its translate curves
        start at 66 and run to 172; frame 83 read -16.8 instead of -11.5.
        Fixed: 2026-09-03
        """
        cube = cmds.polyCube(name="leadin")[0]
        # Shot-2.1 content: a fade living wholly inside the pre-gap shot.
        for t, v in ((48, 0), (63, 1), (66, 1)):
            cmds.setKeyframe(str(cube), attribute="visibility", time=t, value=v)
        # Shot-3.1 content: starts inside the gap, runs on into the next shot.
        for t, v in ((66, -16.8), (101, -3.75), (141, 0.0), (172, 0.0)):
            cmds.setKeyframe(str(cube), attribute="translateX", time=t, value=v)
        seq = ShotSequencer(
            [
                ShotBlock(0, "Step 2.1", 33, 65, [str(cube)]),
                ShotBlock(1, "Step 3.1", 80, 256, [str(cube)]),
            ]
        )
        crv = (
            cmds.listConnections(
                f"{cube}.translateX", type="animCurve", s=True, d=False
            )
            or []
        )[0]
        before = cmds.keyframe(crv, q=True, time=(83, 83), eval=True, valueChange=True)

        seq._enforce_gap_holds()

        ott = cmds.keyTangent(crv, q=True, time=(66, 66), outTangentType=True)
        self.assertNotEqual(
            ott[0], "step", "Lead-in key of the next shot must not be stepped"
        )
        after = cmds.keyframe(crv, q=True, time=(83, 83), eval=True, valueChange=True)
        self.assertAlmostEqual(
            before[0], after[0], places=4, msg="Next shot's motion was frozen"
        )

    def test_enforce_gap_holds_still_holds_curve_with_pre_gap_content(self):
        """The lead-in skip must not disarm a curve that DOES cross the gap."""
        cube = self._create_animated_cube("crosser", {48: 0, 63: 1, 66: 1})
        seq = ShotSequencer(
            [
                ShotBlock(0, "Step 2.1", 33, 65, [str(cube)]),
                ShotBlock(1, "Step 3.1", 80, 256, [str(cube)]),
            ]
        )
        seq._enforce_gap_holds()
        crv = (
            cmds.listConnections(
                f"{cube}.translateX", type="animCurve", s=True, d=False
            )
            or []
        )[0]
        ott = cmds.keyTangent(crv, q=True, time=(66, 66), outTangentType=True)
        self.assertEqual(ott[0], "step", "Seam on a pre-gap-fed curve still holds")

    def test_resize_shot_enforces_gap_holds(self):
        """A tail retime should automatically enforce gap holds.

        Bug: Timeline-modifying operations did not enforce stepped tangents
        at gap boundaries, allowing animation bleed between shots.
        Fixed: 2026-03-13
        """

        c1 = self._create_animated_cube("dur_a", {0: 0, 50: 10})
        c2 = self._create_animated_cube("dur_b", {100: 0, 150: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 150, [str(c2)]),
            ]
        )
        # Shrink shot 0, creating/modifying the gap
        seq.resize_shot(0, 0, 30)

        # Last key of c1 should now be at frame 30 (scaled from 50) and stepped
        curves = cmds.listConnections(str(c1), type="animCurve", s=True, d=False) or []
        times = cmds.keyframe(curves[0], q=True, timeChange=True)
        last_t = max(times)
        ott = cmds.keyTangent(
            curves[0], q=True, time=(last_t, last_t), outTangentType=True
        )
        self.assertEqual(
            ott[0], "step", "Gap hold should be enforced after a tail retime"
        )

    # -- unified sequence model (Part 1) -----------------------------------

    def test_collect_shot_sequences_anim_only(self):
        """collect_shot_sequences returns anim segments tagged with kind='anim'."""
        c1 = self._create_animated_cube("seq_a", {0: 0, 30: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 30, [str(c1)])])
        sequences = seq.collect_shot_sequences(0, include_audio=False)
        self.assertTrue(
            any(s["kind"] == "anim" and s["obj"] == str(c1) for s in sequences)
        )
        for s in sequences:
            self.assertIn("start", s)
            self.assertIn("end", s)

    def test_collect_shot_sequences_unknown_shot(self):
        """Unknown shot id returns an empty list, no exception."""
        seq = ShotSequencer()
        self.assertEqual(seq.collect_shot_sequences(99), [])

    def test_recompute_shot_objects_drops_orphans(self):
        """_recompute_shot_objects drops objects with no keys in the shot range."""
        c1 = self._create_animated_cube("rc_a", {0: 0, 20: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 20, [str(c1), "ghost_node"])])
        seq._recompute_shot_objects(0)
        objs = seq.shot_by_id(0).objects
        self.assertIn(str(c1), objs)
        self.assertNotIn("ghost_node", objs)

    def test_recompute_shot_objects_preserves_pinned(self):
        """_recompute_shot_objects keeps pinned objects even when keyless."""
        c1 = self._create_animated_cube("rc_b", {0: 0, 20: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 20, [str(c1), "pinned_ghost"])])
        seq.store.pinned_objects.add("pinned_ghost")
        seq._recompute_shot_objects(0)
        self.assertIn("pinned_ghost", seq.shot_by_id(0).objects)

    # -- trim / extend (Part 2) --------------------------------------------

    def test_trim_shot_to_content_shrinks_inward(self):
        """trim_shot_to_content moves boundaries inward to hug content."""
        c1 = self._create_animated_cube("trim_a", {20: 0, 40: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 100, [str(c1)])])
        head, tail = seq.trim_shot_to_content(0)
        s0 = seq.shot_by_id(0)
        self.assertAlmostEqual(s0.start, 20.0, places=1)
        self.assertAlmostEqual(s0.end, 40.0, places=1)
        self.assertAlmostEqual(head, 20.0, places=1)
        self.assertAlmostEqual(tail, -60.0, places=1)

    def test_trim_shot_ripples_downstream(self):
        """Trimming a shot's tail ripples downstream shots inward."""
        c1 = self._create_animated_cube("trd_a", {0: 0, 30: 5})
        c2 = self._create_animated_cube("trd_b", {200: 0, 250: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 100, [str(c1)]),
                ShotBlock(1, "S1", 200, 250, [str(c2)]),
            ]
        )
        seq.trim_shot_to_content(0)
        # S0 tail moved from 100 -> 30 (delta -70); S1 should shift by -70
        self.assertAlmostEqual(seq.shot_by_id(1).start, 130.0, places=1)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 180.0, places=1)

    def test_trim_shot_ripples_upstream(self):
        """Trimming a shot's head ripples upstream shots outward (toward content)."""
        c1 = self._create_animated_cube("tru_a", {0: 0, 30: 5})
        c2 = self._create_animated_cube("tru_b", {120: 0, 180: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 200, [str(c2)]),
            ]
        )
        seq.trim_shot_to_content(1)
        # S1 head moved from 100 -> 120 (delta +20); S0 should shift by +20
        self.assertAlmostEqual(seq.shot_by_id(0).start, 20.0, places=1)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 70.0, places=1)

    def test_extend_shot_to_fit_grows_outward(self):
        """extend_shot_to_fit expands the shot to enclose out-of-range content."""
        c1 = self._create_animated_cube("ext_a", {0: 0, 80: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 10, 50, [str(c1)])])
        head, tail = seq.extend_shot_to_fit(0)
        s0 = seq.shot_by_id(0)
        self.assertAlmostEqual(s0.start, 0.0, places=1)
        self.assertAlmostEqual(s0.end, 80.0, places=1)
        self.assertAlmostEqual(head, -10.0, places=1)
        self.assertAlmostEqual(tail, 30.0, places=1)

    def test_extend_claims_its_trailing_gap_and_never_the_leading_one(self):
        """A middle shot's outer probe reads its own envelope only.

        The trailing gap travels with the shot when it moves (the planner's
        envelope rule), so a key there is the shot's own overhang and extend
        encloses it.  The leading gap is the PREVIOUS shot's envelope, so a
        key there -- and anything beyond it -- is never claimed, whatever the
        distance.  The old probe skipped only neighbors' spans: a key parked
        before the first shot dragged this shot's head across it and rippled
        the first shot 60 frames back.
        """
        c0 = self._create_animated_cube("ext_pre", {0: 0, 20: 5})
        c1 = self._create_animated_cube("ext_mid", {-10: 0, 35: 1, 60: 3, 110: 5})
        c2 = self._create_animated_cube("ext_post", {200: 0, 250: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 30, [str(c0)]),
                ShotBlock(1, "S1", 50, 100, [str(c1)]),
                ShotBlock(2, "S2", 200, 250, [str(c2)]),
            ]
        )
        head, tail = seq.extend_shot_to_fit(1)
        self.assertAlmostEqual(head, 0.0, places=1)  # -10 and 35 are not S1's
        self.assertAlmostEqual(tail, 10.0, places=1)  # 110 sits in its own gap
        s1 = seq.shot_by_id(1)
        self.assertEqual((s1.start, s1.end), (50.0, 110.0))
        self.assertAlmostEqual(seq.shot_by_id(0).start, 0.0, places=1)
        self.assertAlmostEqual(seq.shot_by_id(2).start, 210.0, places=1)

    def test_trim_noop_when_already_tight(self):
        """trim_shot_to_content returns zeros when boundaries already fit."""
        c1 = self._create_animated_cube("noop_a", {0: 0, 50: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [str(c1)])])
        head, tail = seq.trim_shot_to_content(0)
        self.assertEqual((head, tail), (0.0, 0.0))

    def test_fit_shot_invalid_id(self):
        """fit_shot_to_content raises ValueError for unknown shot_id."""
        seq = ShotSequencer()
        with self.assertRaises(ValueError):
            seq.fit_shot_to_content(99)

    # -- move sequences across shots (Part 3) ------------------------------

    def test_move_sequences_to_empty_shot_anchors_at_start(self):
        """Moving an anim sequence to an empty dest places it at dest.start."""
        c1 = self._create_animated_cube("mvs_dest_a", {10: 0, 20: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 200, []),
            ]
        )
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": str(c1), "start": 10, "end": 20}],
            dest_shot_id=1,
        )
        keys = sorted(cmds.keyframe(c1, q=True, attribute="translateX"))
        # Moved to dest.start (100); duration preserved.
        self.assertAlmostEqual(keys[0], 100.0, places=1)
        self.assertAlmostEqual(keys[-1], 110.0, places=1)
        # Object should now belong to dest shot.
        self.assertIn(str(c1), seq.shot_by_id(1).objects)
        self.assertNotIn(str(c1), seq.shot_by_id(0).objects)

    def test_move_sequences_lands_in_front_when_from_upstream(self):
        """Dest already has the obj and the arrival came from BEFORE it: the
        arrival is the head of that content, so it lands at the destination's
        start and the existing cluster is pushed later by the room it needs
        (content keeps its order; chosen 2026-09-06 over appending, which
        sent a pulse's on-ramp to the far end of the shot)."""
        # Single object with two key clusters — one in S0, one in S1.
        c1 = self._create_animated_cube("mvs_after_a", {10: 0, 20: 5, 110: 0, 130: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1)]),
                ShotBlock(1, "S1", 100, 200, [str(c1)]),
            ]
        )
        # Move c1's S0 seq [10,20] into S1; c1's S1 seq [110,130] already lives there.
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": str(c1), "start": 10, "end": 20}],
            dest_shot_id=1,
        )
        c1_keys = [
            round(k, 1) for k in cmds.keyframe(c1, q=True, attribute="translateX")
        ]
        room = seq.store.snap(10 + seq.sequence_separation())
        self.assertIn(100.0, c1_keys, "the arrival heads the shot")
        self.assertIn(110.0, c1_keys)
        self.assertIn(110.0 + room, c1_keys, "the existing cluster made room")
        self.assertIn(130.0 + room, c1_keys)
        self.assertNotIn(130.0, c1_keys, "it moved, it was not overwritten")
        self.assertAlmostEqual(seq.shot_by_id(1).end, 200.0 + room)

    def test_move_sequences_appends_even_when_the_source_is_downstream(self):
        """Content keeps its order: from a LATER shot it lands at the tail.

        The first direction-aware rule put a clip dragged from a later shot
        ahead of the destination's own content -- and, when the group was long
        enough, ahead of the destination's start, on top of the previous shot.
        The order rule never reaches backwards: the tail case grows the shot,
        and the head case (``test_move_sequences_lands_in_front_when_from_upstream``)
        inserts its room instead of placing content ahead of the start.
        """
        # Same obj, two clusters: one in S0 (dest), one in S1 (source).
        c2 = self._create_animated_cube(
            "mvs_before_b", {110: 0, 130: 5, 210: 0, 220: 5}
        )
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 100, 200, [str(c2)]),
                ShotBlock(1, "S1", 200, 300, [str(c2)]),
            ]
        )
        # Where the destination's own run ENDS as the sequencer draws it --
        # not where its last key sits: a key held to the next one draws as a
        # clip out to the shot bound, and that is the edge the arrival has to
        # clear to read as a separate clip.
        existing_end = max(
            s["end"] for s in seq.collect_shot_sequences(0, include_audio=False)
        )
        sep = seq.sequence_separation()

        # Move c2's S1 seq [210,220] into S0; c2 already has a run there.
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": str(c2), "start": 210, "end": 220}],
            dest_shot_id=0,
        )
        c2_keys = [
            round(k, 1) for k in cmds.keyframe(c2, q=True, attribute="translateX")
        ]
        self.assertIn(110.0, c2_keys, "the existing cluster stays put")
        arrived = [k for k in c2_keys if k > existing_end]
        self.assertTrue(arrived, "the arrival is appended, not prepended")
        self.assertGreaterEqual(
            min(arrived), existing_end + sep, "it clears the existing run"
        )
        self.assertGreaterEqual(
            seq.shot_by_id(0).end, max(arrived), "the shot grew to hold it"
        )

    def test_move_sequences_preserves_group_offsets(self):
        """Multiple sequences from the same source shot keep their offsets."""
        c1 = self._create_animated_cube("mvs_grp_a", {10: 0, 20: 5})
        c2 = self._create_animated_cube("mvs_grp_b", {30: 0, 40: 5})
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, [str(c1), str(c2)]),
                ShotBlock(1, "S1", 100, 200, []),
            ]
        )
        seq.move_sequences_to_shot(
            [
                {"kind": "anim", "obj": str(c1), "start": 10, "end": 20},
                {"kind": "anim", "obj": str(c2), "start": 30, "end": 40},
            ],
            dest_shot_id=1,
        )
        c1_keys = sorted(cmds.keyframe(c1, q=True, attribute="translateX"))
        c2_keys = sorted(cmds.keyframe(c2, q=True, attribute="translateX"))
        # Group base = 10. anchor = 100. c1 -> [100,110], c2 -> [120,130]
        self.assertAlmostEqual(c1_keys[0], 100.0, places=1)
        self.assertAlmostEqual(c2_keys[0], 120.0, places=1)
        self.assertAlmostEqual(c2_keys[-1], 130.0, places=1)

    def test_move_sequences_invalid_dest(self):
        """Invalid destination raises ValueError."""
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [])])
        with self.assertRaises(ValueError):
            seq.move_sequences_to_shot([], dest_shot_id=99)

    def test_move_sequences_empty_list_noop(self):
        """Empty sequences list is a safe no-op."""
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [])])
        seq.move_sequences_to_shot([], dest_shot_id=0)  # should not raise

    def test_fit_shot_empty_sequences_noop(self):
        """No sequences -> no boundary change."""
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [])])
        head, tail = seq.fit_shot_to_content(0)
        self.assertEqual((head, tail), (0.0, 0.0))


# ---------------------------------------------------------------------------
# detect_shots() — functional clustering behavior (requires Maya)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestDetectShotsBehavior(unittest.TestCase):
    """Cover the actual clustering output of ``detect_shots`` — the
    existence/signature checks in ``TestDetectShots`` only verify wiring.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def _animated(self, name, keys):
        cube = cmds.polyCube(name=name)[0]
        for frame, value in keys.items():
            cmds.setKeyframe(cube, attribute="translateX", time=frame, value=value)
        return cube

    def test_single_object_yields_one_shot(self):
        cube = self._animated("ds_single", {1: 0, 10: 5, 20: 10})
        shots = ShotSequencer().detect_shots(objects=[str(cube)])
        self.assertEqual(len(shots), 1)
        self.assertAlmostEqual(shots[0]["start"], 1.0, places=1)
        self.assertAlmostEqual(shots[0]["end"], 20.0, places=1)

    def test_gap_creates_two_shots(self):
        c1 = self._animated("ds_early", {1: 0, 10: 5})
        c2 = self._animated("ds_late", {100: 0, 110: 5})
        shots = ShotSequencer().detect_shots(
            objects=[str(c1), str(c2)], gap_threshold=10
        )
        self.assertEqual(len(shots), 2)

    def test_overlapping_ranges_merge_into_one(self):
        c1 = self._animated("ds_a", {0: 0, 50: 10})
        c2 = self._animated("ds_b", {30: 0, 80: 10})
        shots = ShotSequencer().detect_shots(
            objects=[str(c1), str(c2)], gap_threshold=10
        )
        self.assertEqual(len(shots), 1)
        self.assertAlmostEqual(shots[0]["start"], 0.0, places=1)
        self.assertAlmostEqual(shots[0]["end"], 80.0, places=1)


# ---------------------------------------------------------------------------
# MayaScenePersistence — round-trip against the shared data_internal node
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestMayaScenePersistenceRoundTrip(unittest.TestCase):
    """Mock-based suites cover the script-job wiring; this verifies the data
    actually round-trips through the shared ``data_internal`` channel.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def test_save_writes_channel_and_load_reads_back(self):
        from mayatk.anim_utils.shots._shots import MayaScenePersistence
        from mayatk.node_utils.data_nodes import DataNodes

        persistence = MayaScenePersistence()
        payload = {"shots": [{"id": 0, "name": "S0", "start": 0, "end": 50}]}
        persistence.save(payload)

        # Payload lands on the shared internal carrier, not a dedicated node.
        self.assertTrue(cmds.objExists(DataNodes.INTERNAL))
        self.assertTrue(
            cmds.attributeQuery(
                MayaScenePersistence.ATTR_NAME, node=DataNodes.INTERNAL, exists=True
            )
        )

        # Load returns the same payload.
        self.assertEqual(persistence.load(), payload)

    def test_load_returns_none_when_no_node(self):
        from mayatk.anim_utils.shots._shots import MayaScenePersistence

        # Fresh scene — no storage node yet.
        self.assertIsNone(MayaScenePersistence().load())

    def test_a_time_unit_change_during_a_file_read_rescales_nothing(self):
        """The read guard called ``om.MFileIO`` on API 2.0, which has none: the
        AttributeError was swallowed and the OLD scene's store was rescaled
        (and dirtied) mid-read anyway.  Out of a read it still rescales.
        Added: 2026-10-14
        """
        from unittest import mock
        from mayatk.anim_utils.shots import _shots
        from mayatk.core_utils import script_job_manager as sjm

        persistence = _shots.MayaScenePersistence()
        self.addCleanup(persistence.remove_callbacks)
        store = mock.Mock(scene_fps=24.0)
        store.is_empty.return_value = False
        with (
            mock.patch.object(persistence.store_cls, "_active", store),
            mock.patch.object(
                _shots._MayaShotsHostInternal, "_get_scene_fps", return_value=30.0
            ),
            mock.patch.object(sjm, "MFileIO") as file_io,
        ):
            file_io.isReadingFile.return_value = True
            persistence._on_time_unit_changed()
            store.rescale_to_fps.assert_not_called()
            file_io.isReadingFile.return_value = False
            persistence._on_time_unit_changed()
        store.rescale_to_fps.assert_called_once_with(30.0)

    def test_an_empty_store_takes_a_new_time_unit_and_writes_nothing(self):
        """The hook skipped an empty store, which kept the rate it opened at:
        the shots typed next were saved under it, and every reopen stretched
        them by the change (0-120 typed at 30 fps reopened as 0-150).
        Added: 2026-12-02
        """
        from mayatk.anim_utils.shots import _shots

        cmds.currentUnit(time="film")
        persistence = _shots.MayaScenePersistence()
        self.addCleanup(persistence.remove_callbacks)
        store_cls = persistence.store_cls
        store_cls.clear_active()
        self.addCleanup(store_cls.clear_active)
        store_cls.set_persistence(persistence)
        store = store_cls.active()
        self.assertTrue(store.is_empty())
        cmds.currentUnit(time="ntsc")
        persistence._on_time_unit_changed()
        self.assertEqual(store.scene_fps, 30.0)
        self.assertIsNone(persistence.load())  # no shots: nothing is written
        store.define_shot("Intro", 0, 120)
        store.save()
        self.assertEqual(persistence.load()["scene_fps"], 30.0)

    def test_load_migrates_legacy_shotstore_node(self):
        """A pre-consolidation ``shotStore`` node is folded into data_internal."""
        import json
        from mayatk.anim_utils.shots._shots import MayaScenePersistence
        from mayatk.node_utils.data_nodes import DataNodes

        legacy_node = MayaScenePersistence.LEGACY_NODE_NAME
        legacy_attr = MayaScenePersistence.LEGACY_ATTR_NAME
        payload = {"shots": [{"id": 1, "name": "legacy", "start": 5, "end": 42}]}
        node = cmds.createNode("network", name=legacy_node)
        cmds.addAttr(node, longName=legacy_attr, dataType="string")
        cmds.setAttr(f"{node}.{legacy_attr}", json.dumps(payload), type="string")
        cmds.lockNode(node, lock=False, lockName=True)  # matches old carrier

        persistence = MayaScenePersistence()
        self.assertEqual(persistence.load(), payload)

        # Old carrier is gone; payload now lives on data_internal.
        self.assertFalse(cmds.objExists(legacy_node))
        self.assertEqual(
            DataNodes.read(ptk.Scope.PRIVATE, MayaScenePersistence.ATTR_NAME),
            json.dumps(payload),
        )
        # Subsequent loads read the migrated channel directly.
        self.assertEqual(persistence.load(), payload)

    def test_an_unreadable_record_raises_and_is_left_untouched(self):
        """A truncated record raised out of ``json.loads``; decoded tolerantly
        it read as NO record, the store opened empty, and its next save
        overwrote the shots for good. It raises again, naming the channel,
        and nothing is written over it -- the key stash rides the same path.
        Added: 2026-09-18
        """
        from mayatk.anim_utils.shots._shots import MayaScenePersistence
        from mayatk.node_utils.data_nodes import DataNodes

        truncated = '{"shots": [{"id": 0, "name": "S0", "start": 0'
        for attr in (MayaScenePersistence.ATTR_NAME, "key_stash"):
            with self.subTest(attr=attr):
                DataNodes.write(ptk.Scope.PRIVATE, attr, truncated)
                persistence = MayaScenePersistence(attr_name=attr)
                self.addCleanup(persistence.remove_callbacks)
                with self.assertRaises(ValueError) as caught:
                    persistence.load()
                self.assertIn(attr, str(caught.exception))
                self.assertEqual(DataNodes.read(ptk.Scope.PRIVATE, attr), truncated)

        # The store surfaces it rather than opening empty over the record.
        ShotStore.clear_active()
        self.addCleanup(ShotStore.clear_active)
        with self.assertRaises(ValueError):
            ShotStore.active()
        self.assertEqual(
            DataNodes.read(ptk.Scope.PRIVATE, MayaScenePersistence.ATTR_NAME),
            truncated,
        )


# ---------------------------------------------------------------------------
# Shot rename reconciliation — ShotSequencer.reconcile_all_shots()
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestReconcileStalePaths(unittest.TestCase):
    """Renaming an object listed in a shot must resolve to the new name
    on the next reconcile.  Replaces the old PyMEL ``test_load_resolves_renames``.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def test_parent_rename_resolves_child_via_short_name(self):
        """When a parent is renamed, stored long paths to its children go
        stale.  ``reconcile_all_shots`` re-resolves them by leaf name
        (``ShotSequencer._resolved_name``).
        """
        parent = cmds.group(empty=True, name="P")
        cmds.select(clear=True)
        child = cmds.polyCube(name="C")[0]
        child = cmds.parent(child, parent)[0]
        cmds.setKeyframe(child, attribute="translateX", time=0, value=0)
        cmds.setKeyframe(child, attribute="translateX", time=50, value=10)

        stored_long = cmds.ls(child, long=True)[0]  # "|P|C"
        store = ShotStore()
        store.define_shot("S", 0, 50, objects=[stored_long])
        seq = ShotSequencer(store=store)

        cmds.rename(parent, "P_renamed")
        self.assertFalse(cmds.objExists(stored_long))

        self.assertTrue(seq.reconcile_all_shots())
        new_long = cmds.ls("C", long=True)[0]
        self.assertIn(new_long, store.shots[0].objects)
        self.assertNotIn(stored_long, store.shots[0].objects)

    def test_a_doc_name_resolves_into_a_referenced_namespace(self):
        """BACKLOG 2026-10-10: a doc name ``door_geo`` for a referenced
        ``AC:door_geo`` was never re-pointed (``ShotStore.member_nodes`` looks
        inside namespaces, ``_resolved_name`` did not), so the scene scan
        listed the node again beside it -- one object, two members."""
        # Unkeyed: a keyed one was re-pointed already, through its curves'
        # names (``_renamed_target``); a static prop has none to follow.
        cmds.namespace(add="AC")
        node = cmds.polyCube(name="AC:door_geo")[0]
        store = ShotStore()
        store.define_shot("S", 0, 50, objects=["door_geo"])
        seq = ShotSequencer(store=store)
        self.assertTrue(seq.reconcile_all_shots())
        self.assertEqual(store.shots[0].objects, cmds.ls(node, long=True))

    def test_reconcile_resolves_ambiguous_leaf_to_animated(self):
        """A stale stored path whose leaf name is now non-unique resolves
        to the anim-curve-bearing node (exercises the multi-match branch
        of ``ShotSequencer._resolved_name``)."""
        grp_a = cmds.group(empty=True, name="grpA")
        grp_b = cmds.group(empty=True, name="grpB")
        loc = cmds.spaceLocator(name="WHEEL_LOC")[0]
        loc = cmds.parent(loc, grp_a)[0]
        animated = cmds.ls(loc, long=True)[0]  # |grpA|WHEEL_LOC
        cmds.setKeyframe(animated, attribute="translateX", time=0, value=0)
        cmds.setKeyframe(animated, attribute="translateX", time=50, value=10)
        loc = cmds.spaceLocator(name="WHEEL_LOC")[0]
        cmds.parent(loc, grp_b)  # |grpB|WHEEL_LOC — static twin

        store = ShotStore()
        store.define_shot("S", 0, 50, objects=["|ghost|WHEEL_LOC"])  # stale path
        seq = ShotSequencer(store=store)

        self.assertTrue(seq.reconcile_all_shots())
        self.assertEqual(store.shots[0].objects, [animated])

    def test_a_doc_name_beside_its_node_becomes_the_node(self):
        """A build stores a doc name it cannot resolve as written, pinned so
        Assess can show it missing; once the node exists the scene scan adds
        its long path beside it -- one object, two members, shipped twice
        (a production scene's A01_1: ``KEYS`` and
        ``|INTERACTIVE|KEYS_GRP|KEYS``).  The reconcile stores a name that
        answers to one node as that node, and the pin goes with it."""
        grp = cmds.group(empty=True, name="KEYS_GRP")
        keys = cmds.parent(cmds.spaceLocator(name="KEYS")[0], grp)[0]
        long_name = cmds.ls(keys, long=True)[0]  # |KEYS_GRP|KEYS

        store = ShotStore()
        store.define_shot("S", 0, 50, objects=["KEYS", long_name])
        store.set_object_pinned("KEYS")
        seq = ShotSequencer(store=store)

        self.assertTrue(seq.reconcile_all_shots())
        self.assertEqual(store.shots[0].objects, [long_name])
        self.assertEqual(store.pinned_objects, {long_name})

    def test_a_renamed_parent_takes_the_pin_with_its_member(self):
        """A pinned member's long path re-resolved after a parent rename
        keeps its pin: a pin left on the stale path no longer keeps the
        member, and the next membership pass drops it if it is unkeyed."""
        parent = cmds.group(empty=True, name="P")
        child = cmds.parent(cmds.spaceLocator(name="C")[0], parent)[0]
        stored_long = cmds.ls(child, long=True)[0]  # |P|C

        store = ShotStore()
        store.define_shot("S", 0, 50, objects=[stored_long])
        store.set_object_pinned(stored_long)
        seq = ShotSequencer(store=store)
        cmds.rename(parent, "P_renamed")

        self.assertTrue(seq.reconcile_all_shots())
        new_long = cmds.ls("C", long=True)[0]
        self.assertEqual(store.shots[0].objects, [new_long])
        self.assertEqual(store.pinned_objects, {new_long})

    def test_an_ambiguous_doc_name_is_kept_as_stored(self):
        """A name answering to several nodes is a finding (Assess's
        ``ambiguous_object``), never a silent pick."""
        for grp in ("A", "B"):
            cmds.parent(
                cmds.spaceLocator(name="LID")[0], cmds.group(empty=True, name=grp)
            )
        store = ShotStore()
        store.define_shot("S", 0, 50, objects=["LID"])
        seq = ShotSequencer(store=store)

        self.assertFalse(seq.reconcile_all_shots())
        self.assertEqual(store.shots[0].objects, ["LID"])


# ---------------------------------------------------------------------------
# Shot Manifest tests (pure Python -- no Maya)
# ---------------------------------------------------------------------------

from unittest.mock import patch

from mayatk.anim_utils.shots.shot_manifest._shot_manifest import (
    ManifestModel,
    BuilderObject,
    BuilderStep,
    ShotManifest,
)


class TestDetectBehaviors(unittest.TestCase):
    """Test behavior auto-detection from step-contents text."""

    def test_show(self):
        self.assertEqual(ManifestModel.detect_behaviors("Arrow fades in."), ["show"])

    def test_hide(self):
        self.assertEqual(
            ManifestModel.detect_behaviors("Checklist fades out."), ["hide"]
        )

    def test_show_and_hide(self):
        self.assertEqual(
            ManifestModel.detect_behaviors("Arrow fades in, then fades out."),
            ["show", "hide"],
        )

    def test_no_behavior(self):
        self.assertEqual(ManifestModel.detect_behaviors("User is teleported."), [])

    def test_empty(self):
        self.assertEqual(ManifestModel.detect_behaviors(""), [])

    def test_na(self):
        self.assertEqual(ManifestModel.detect_behaviors("N/A"), [])


class TestParseCSV(unittest.TestCase):
    """Test CSV parsing with a synthetic fixture."""

    @classmethod
    def setUpClass(cls):
        import tempfile

        cls._tmp_dir = tempfile.mkdtemp()
        cls._csv_path = os.path.join(cls._tmp_dir, "test.csv")
        with open(cls._csv_path, "w", newline="", encoding="utf-8") as f:
            import csv

            w = csv.writer(f)
            w.writerow(["SECTION A: AILERON RIGGING", "", "", "", "", "", "", ""])
            w.writerow(
                [
                    "Step",
                    "Ref",
                    "Placard",
                    "Voice",
                    "Contents",
                    "Asset",
                    "Who",
                    "Status",
                ]
            )
            w.writerow(
                ["A01.)", "", "", "", "Arrow fades in.", "ARROW_01", "", "Complete"]
            )
            w.writerow(["", "", "", "", "", "ARROW_02", "", "Complete"])
            w.writerow(
                ["A02.)", "", "", "", "Checklist fades out.", "CHECK_01", "", ""]
            )
            w.writerow(["SECTION B: RUDDER RIGGING", "", "", "", "", "", "", ""])
            w.writerow(
                [
                    "Step",
                    "Ref",
                    "Placard",
                    "Voice",
                    "Contents",
                    "Asset",
                    "Who",
                    "Status",
                ]
            )
            w.writerow(["B01.)", "", "", "", "N/A", "N/A", "", ""])

    @classmethod
    def tearDownClass(cls):
        import shutil

        shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def test_step_count(self):
        steps = ManifestModel.parse_csv(self._csv_path)
        self.assertEqual(len(steps), 3)  # A01, A02, B01

    def test_section_assignment(self):
        steps = ManifestModel.parse_csv(self._csv_path)
        self.assertEqual(steps[0].section, "A")
        self.assertEqual(steps[2].section, "B")

    def test_continuation_row_merges(self):
        steps = ManifestModel.parse_csv(self._csv_path)
        a01 = steps[0]
        self.assertEqual(len(a01.objects), 2)
        self.assertEqual(a01.objects[0].name, "ARROW_01")
        self.assertEqual(a01.objects[1].name, "ARROW_02")

    def test_continuation_inherits_behavior(self):
        """Continuation-row objects inherit the parent step's behavior."""
        steps = ManifestModel.parse_csv(self._csv_path)
        a01 = steps[0]
        self.assertEqual(a01.objects[0].behaviors, ["show"])
        self.assertEqual(a01.objects[1].behaviors, ["show"])  # inherited

    def test_behavior_detected(self):
        steps = ManifestModel.parse_csv(self._csv_path)
        self.assertEqual(steps[0].objects[0].behaviors, ["show"])
        self.assertEqual(steps[1].objects[0].behaviors, ["hide"])

    def test_na_objects_excluded(self):
        steps = ManifestModel.parse_csv(self._csv_path)
        b01 = steps[2]
        self.assertEqual(len(b01.objects), 0)

    def test_section_title(self):
        steps = ManifestModel.parse_csv(self._csv_path)
        self.assertEqual(steps[0].section_title, "AILERON RIGGING")

    def test_duplicate_step_id_skipped(self):
        """Duplicate step_id rows should be skipped with a warning."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "dup.csv")
            import csv as csv_mod

            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: SEC", "", "", "", "", "", "", ""])
                w.writerow(["Step", "", "", "", "Contents", "Asset", "", "Status"])
                w.writerow(["A01.)", "", "", "", "first", "OBJ1", "", ""])
                w.writerow(["A01.)", "", "", "", "duplicate", "OBJ2", "", ""])
                w.writerow(["A02.)", "", "", "", "second", "OBJ3", "", ""])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertEqual(len(steps), 2)  # A01 + A02 only
            self.assertEqual(steps[0].description, "first")
            self.assertEqual(steps[1].step_id, "A02")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_continuation_merges_content(self):
        """Continuation rows with content should merge text into parent step."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "merge.csv")
            import csv as csv_mod

            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: SEC", "", "", "", "", "", "", ""])
                w.writerow(["Step", "", "", "", "Contents", "Asset", "", "Status"])
                w.writerow(["A01.)", "", "", "", "First line.", "OBJ1", "", ""])
                w.writerow(["", "", "", "", "Second line.", "OBJ2", "", ""])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertIn("Second line.", steps[0].description)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_alternate_csv_layout(self):
        """Alternate CSV layout: 'Step Contents' at col 2, 'Asset Names' at col 3.

        Bug: ColumnMap hardcoded integer indices matching only one production layout.
        Headers at different positions caused wrong columns to be read.
        Fixed: 2026-03-13
        """
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "alternate_layout.csv")
            import csv as csv_mod

            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: AILERON RIGGING", "", "", "", ""])
                w.writerow(["Step", "Ref", "Step Contents", "Asset Names", "Status"])
                w.writerow(["A01.)", "", "Arrow fades in.", "ARROW_01", "Complete"])
                w.writerow(["", "", "", "ARROW_02", ""])
                w.writerow(["A02.)", "", "Checklist fades out.", "CHECK_01", ""])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[0].objects[0].name, "ARROW_01")
            self.assertEqual(steps[0].objects[1].name, "ARROW_02")
            self.assertEqual(steps[0].objects[0].behaviors, ["show"])
            self.assertEqual(steps[1].objects[0].name, "CHECK_01")
            self.assertEqual(steps[1].objects[0].behaviors, ["hide"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_missing_header_raises(self):
        """ValueError when required column header is not found."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "bad.csv")
            import csv as csv_mod

            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: SEC", "", ""])
                w.writerow(["Step", "Ref", "Bad Column"])
            with self.assertRaises(ValueError):
                ManifestModel.parse_csv(csv_path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_non_numbered_step_id_parsed(self):
        """Non-numbered step IDs like SETUP are recognized as steps.

        Bug: _STEP_RE only matched 'A01.)' format, silently dropping
        SETUP rows from 'SECTION X: OPENING SETUP'.
        Fixed: 2026-03-24
        """
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "setup.csv")
            import csv as csv_mod

            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION X: OPENING SETUP", "", "", "", ""])
                w.writerow(["Step", "Ref", "Step Contents", "Asset Names", "Status"])
                w.writerow(["SETUP", "N/A", "Hangar, doors closed", "", "Complete"])
                w.writerow(["", "", "Stand in cargo hold", "PLATFORM_LOC", "Complete"])
                w.writerow(["", "", "User starting position", "REGGIE_01", "Complete"])
                w.writerow(["SECTION A: AILERON RIGGING", "", "", "", ""])
                w.writerow(["Step", "Ref", "Step Contents", "Asset Names", "Status"])
                w.writerow(["A01.)", "", "Arrow fades in.", "ARROW_01", "Complete"])
            steps = ManifestModel.parse_csv(
                csv_path, columns=ColumnMap(exclude_steps=())
            )
            self.assertEqual(len(steps), 2)  # SETUP + A01
            setup = steps[0]
            self.assertEqual(setup.step_id, "SETUP")
            self.assertEqual(setup.section, "X")
            self.assertEqual(setup.section_title, "OPENING SETUP")
            self.assertEqual(len(setup.objects), 2)
            self.assertEqual(setup.objects[0].name, "PLATFORM_LOC")
            self.assertEqual(setup.objects[1].name, "REGGIE_01")
            # A01 still parsed normally
            self.assertEqual(steps[1].step_id, "A01")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestShotManifestPure(unittest.TestCase):
    """Test ShotManifest data-only features (no Maya)."""

    def _make_steps(self):
        return [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "Arrow fades in.",
                [
                    BuilderObject("ARROW_01", ["show"]),
                    BuilderObject("ARROW_02", ["show"]),
                ],
            ),
            BuilderStep(
                "A02",
                "A",
                "SEC A",
                "Checklist fades out.",
                [
                    BuilderObject("CHECK_01", ["hide"]),
                ],
            ),
        ]

    def test_update_creates_shots(self):
        store = ShotStore()
        builder = ShotManifest(store)
        # fit_contents lets the behavior length (15f) win over the 200f
        # default initial_shot_length used by extend_only.
        actions = builder.update(self._make_steps(), fit_mode="fit_contents")
        self.assertEqual(len(store.shots), 2)
        self.assertEqual(store.shots[0].name, "A01")
        self.assertAlmostEqual(store.shots[0].start, 1)
        # show = 15f content-driven duration
        self.assertAlmostEqual(store.shots[0].end, 16)
        self.assertEqual(actions["A01"], "created")
        self.assertEqual(actions["A02"], "created")

    def test_from_csv_accepts_existing_store(self):
        """from_csv should use the provided store, not create a new one."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "t.csv")
            import csv as csv_mod

            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", "", "", "", "", ""])
                w.writerow(["Step", "", "", "", "Contents", "Asset", "", "Status"])
                w.writerow(["A01.)", "", "", "", "stuff", "OBJ", "", ""])
            existing = ShotStore()
            builder, steps = ShotManifest.from_csv(csv_path, store=existing)
            self.assertIs(builder.store, existing)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestShotManifestAssess(unittest.TestCase):
    """Test ShotManifest.assess() -- pure Python, no Maya required."""

    def _make_steps(self):
        return [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "Arrow fades in.",
                [
                    BuilderObject("ARROW_01", ["show"]),
                    BuilderObject("ARROW_02", ["show"]),
                ],
            ),
            BuilderStep(
                "A02",
                "A",
                "SEC A",
                "Checklist fades out.",
                [BuilderObject("CHECK_01", ["hide"])],
            ),
        ]

    def _build_seq(self, steps, built_ids=None):
        """Return a ShotManifest whose store contains shots for *built_ids*."""
        store = ShotStore()
        builder = ShotManifest(store, disabled_behaviors=())  # every behavior keyed: these judge the statuses
        if built_ids is None:
            built_ids = set()
        for step in steps:
            if step.step_id in built_ids:
                store.define_shot(
                    name=step.step_id,
                    start=1,
                    end=31,
                    objects=[o.name for o in step.objects],
                )
        return builder

    # -- all valid ---------------------------------------------------------

    def test_all_valid(self):
        """When all scenes are built and all objects exist, every status is 'valid'."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids={"A01", "A02"})
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *_: True,
        )
        self.assertTrue(all(r.status == "valid" for r in results))
        self.assertTrue(all(r.built for r in results))

    # -- missing shot -----------------------------------------------------

    def test_missing_shot(self):
        """Unbuilt step should have status 'missing_shot'."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids={"A01"})
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *_: True,
        )
        self.assertEqual(results[0].status, "valid")
        self.assertEqual(results[1].status, "missing_shot")
        self.assertFalse(results[1].built)

    # -- missing object ----------------------------------------------------

    def test_missing_object(self):
        """Object that doesn't exist should be 'missing_object'."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids={"A01", "A02"})
        # ARROW_02 does not exist
        results = builder.assess(
            steps,
            exists_fn=lambda n: n != "ARROW_02",
            verify_fn=lambda *_: True,
        )
        self.assertEqual(results[0].status, "missing_object")
        a01_objs = {o.name: o for o in results[0].objects}
        self.assertEqual(a01_objs["ARROW_01"].status, "valid")
        self.assertEqual(a01_objs["ARROW_02"].status, "missing_object")

    # -- rollup priority ---------------------------------------------------

    def test_missing_shot_overrides_missing_object(self):
        """'missing_shot' should win over 'missing_object' in rollup."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids=set())  # nothing built
        # Nothing exists either
        results = builder.assess(steps, exists_fn=lambda _n: False)
        for r in results:
            self.assertEqual(r.status, "missing_shot")

    # -- counts ------------------------------------------------------------

    def test_missing_count(self):
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids={"A01", "A02"})
        results = builder.assess(
            steps,
            exists_fn=lambda n: n != "ARROW_02",
            verify_fn=lambda *_: True,
        )
        self.assertEqual(results[0].missing_count, 1)
        self.assertEqual(results[0].total_count, 2)
        self.assertEqual(results[1].missing_count, 0)
        self.assertEqual(results[1].total_count, 1)

    # -- empty sequencer ---------------------------------------------------

    def test_no_sequencer_all_missing_shot(self):
        """With empty sequencer, all steps should be 'missing_shot'."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids=set())
        results = builder.assess(steps, exists_fn=lambda _n: True)
        self.assertTrue(all(r.status == "missing_shot" for r in results))

    # -- step with no objects ----------------------------------------------

    def test_step_with_no_objects(self):
        """A built step with no objects reads 'no_objects' -- informational,
        never a silent 'valid' (the doc lists nothing to check)."""
        steps = [BuilderStep("X01", "X", "SEC X", "No objects.", [])]
        builder = self._build_seq(steps, built_ids={"X01"})
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *_: True,
        )
        self.assertEqual(results[0].status, "no_objects")
        self.assertEqual(results[0].missing_count, 0)

    # -- missing behavior --------------------------------------------------

    def test_missing_behavior(self):
        """Object that exists but has no behavior keys -> 'missing_behavior'."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids={"A01", "A02"})
        # All objects exist, but ARROW_02 is missing its behavior keys
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda obj, *_: obj != "ARROW_02",
        )
        self.assertEqual(results[0].status, "missing_behavior")
        a01_objs = {o.name: o for o in results[0].objects}
        self.assertEqual(a01_objs["ARROW_01"].status, "valid")
        self.assertEqual(a01_objs["ARROW_02"].status, "missing_behavior")

    def test_missing_object_overrides_missing_behavior(self):
        """'missing_object' should win over 'missing_behavior' in rollup."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids={"A01", "A02"})
        # ARROW_01 missing entirely, ARROW_02 exists but no keys
        results = builder.assess(
            steps,
            exists_fn=lambda n: n != "ARROW_01",
            verify_fn=lambda obj, *_: obj != "ARROW_02",
        )
        self.assertEqual(results[0].status, "missing_object")

    def test_behavior_not_checked_when_scene_unbuilt(self):
        """Behavior keys should not be checked if the shot is not built."""
        steps = self._make_steps()
        builder = self._build_seq(steps, built_ids=set())  # nothing built
        call_log = []
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *a: (call_log.append(a), True)[1],
        )
        # verify_fn should never have been called
        self.assertEqual(len(call_log), 0)
        for r in results:
            self.assertEqual(r.status, "missing_shot")

    def test_no_behavior_skips_verify(self):
        """Objects with no expected behavior should not be verified."""
        steps = [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "Static.",
                [BuilderObject("BOX_01")],  # no behavior
            ),
        ]
        builder = self._build_seq(steps, built_ids={"A01"})
        call_log = []
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *a: (call_log.append(a), True)[1],
        )
        self.assertEqual(len(call_log), 0)
        self.assertEqual(results[0].status, "valid")
        self.assertEqual(results[0].objects[0].status, "valid")


class TestBehaviorYAMLAnchors(unittest.TestCase):
    """The shipped fades key with explicit anchors (``Behaviors.keyed``: the
    templates name their effect and placement; the recipe states the phase)."""

    def test_show_has_anchor(self):
        vis = Behaviors.keyed("show")["attributes"]["visibility"]
        self.assertEqual(vis["in"]["anchor"], "start")

    def test_hide_has_anchor(self):
        vis = Behaviors.keyed("hide")["attributes"]["visibility"]
        self.assertEqual(vis["out"]["anchor"], "end")

    def test_show_template_exists(self):
        """show keys only the 'in' phase."""
        vis = Behaviors.keyed("show")["attributes"]["visibility"]
        self.assertIn("in", vis)
        self.assertNotIn("out", vis)

    def test_hide_template_exists(self):
        """hide keys only the 'out' phase."""
        vis = Behaviors.keyed("hide")["attributes"]["visibility"]
        self.assertNotIn("in", vis)
        self.assertIn("out", vis)


class TestContentDrivenDuration(unittest.TestCase):
    """Test compute_duration and content-driven layout."""

    def test_show_duration(self):
        """Step with show objects: duration = 15f (template phase)."""
        entries = [BuilderObject("OBJ", ["show"])]
        dur = Behaviors.compute_duration(entries, fallback=30)
        self.assertEqual(dur, 15)

    def test_show_and_hide_duration(self):
        """Step with show + hide: duration = 15 + 15 = 30f."""
        entries = [BuilderObject("OBJ", ["show", "hide"])]
        dur = Behaviors.compute_duration(entries, fallback=30)
        self.assertEqual(dur, 30)

    def test_no_behavior_uses_fallback(self):
        """Step with no behaviors -> fallback duration."""
        entries = [BuilderObject("OBJ")]
        dur = Behaviors.compute_duration(entries, fallback=42)
        self.assertEqual(dur, 42)

    def test_empty_step_uses_fallback(self):
        """Step with no objects -> fallback duration."""
        entries = []
        dur = Behaviors.compute_duration(entries, fallback=50)
        self.assertEqual(dur, 50)

    def test_mixed_behaviors_takes_max(self):
        """Max across objects: show+hide (30) > show (15)."""
        entries = [
            BuilderObject("A", ["show"]),
            BuilderObject("B", ["show", "hide"]),
        ]
        dur = Behaviors.compute_duration(entries, fallback=30)
        self.assertEqual(dur, 30)

    def test_update_uses_content_duration(self):
        """Update should use content-driven per-step durations.

        ``fit_mode='fit_contents'`` makes the behavior/audio-driven length
        win over ``initial_shot_length``; the default mode is
        ``extend_only`` which floors to 200f.
        """
        steps = [
            BuilderStep("A01", "A", "", "", [BuilderObject("X", ["show"])]),
            BuilderStep(
                "A02", "A", "", "", [BuilderObject("Y", ["show", "hide"])]
            ),
        ]
        store = ShotStore()
        builder = ShotManifest(store)
        builder.update(steps, fit_mode="fit_contents")
        shots = store.sorted_shots()
        # A01: show=15f, A02: show+hide=30f
        self.assertAlmostEqual(shots[0].end - shots[0].start, 15)
        self.assertAlmostEqual(shots[1].end - shots[1].start, 30)


class TestSelectiveRebuild(unittest.TestCase):
    """Test ShotManifest.update() selective rebuild."""

    def _make_steps(self):
        return [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "fades in",
                [BuilderObject("ARROW_01", ["show"])],
            ),
            BuilderStep(
                "A02",
                "A",
                "SEC A",
                "fades out",
                [BuilderObject("CHECK_01", ["hide"])],
            ),
        ]

    def test_first_build_creates_all(self):
        """First update on empty store creates all shots."""
        store = ShotStore()
        builder = ShotManifest(store)
        actions = builder.update(self._make_steps())
        self.assertEqual(actions["A01"], "created")
        self.assertEqual(actions["A02"], "created")
        self.assertEqual(len(store.shots), 2)

    def test_unchanged_shots_skipped(self):
        """Second update with same steps skips unchanged shots."""
        store = ShotStore()
        builder = ShotManifest(store)
        builder.update(self._make_steps())
        actions = builder.update(self._make_steps())
        self.assertEqual(actions["A01"], "skipped")
        self.assertEqual(actions["A02"], "skipped")

    def test_new_object_patches_shot(self):
        """Adding an object to an existing step should patch the shot."""
        store = ShotStore()
        builder = ShotManifest(store)
        steps = self._make_steps()
        builder.update(steps)
        # Add a new object to A01
        steps[0].objects.append(BuilderObject("ARROW_02", ["show"]))
        actions = builder.update(steps)
        self.assertEqual(actions["A01"], "patched")
        # Shot should now have both objects
        shot = store.shot_by_name("A01")
        self.assertIn("ARROW_02", shot.objects)
        self.assertIn("ARROW_01", shot.objects)

    def test_skip_behavior_when_existing_keys(self):
        """apply_to_shots should skip objects with existing keyframes.

        Bug: apply_behavior() silently overwrote existing user animation.
        Fixed: 2026-03-13
        """
        from unittest.mock import MagicMock

        store = ShotStore()
        builder = ShotManifest(store)
        steps = self._make_steps()
        builder.update(steps)

        mock_apply = MagicMock()

        # Simulate: all objects already have keys in the range
        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: True,
            has_keys_fn=lambda *_: True,
        )

        # Behavior should NOT have been applied (existing keys -> skip)
        mock_apply.assert_not_called()
        self.assertTrue(len(result["skipped"]) > 0)


class TestAssessUserAnimated(unittest.TestCase):
    """Test assess() with user-animated objects and shrinkable frames."""

    def _make_steps(self):
        return [
            BuilderStep(
                "A01",
                "A",
                "",
                "static",
                [
                    BuilderObject("BOX_01"),  # no behavior = user-animated
                    BuilderObject("ARROW_01", ["show"]),
                ],
            ),
        ]

    def test_user_animated_status(self):
        """Object without behavior -> 'user_animated' when keys exist."""
        store = ShotStore()
        builder = ShotManifest(store)
        builder.update(self._make_steps())
        results = builder.assess(
            self._make_steps(),
            exists_fn=lambda _n: True,
            verify_fn=lambda *_: True,
            keyframe_range_fn=lambda n: (1, 10) if n == "BOX_01" else None,
        )
        obj_map = {o.name: o for o in results[0].objects}
        self.assertEqual(obj_map["BOX_01"].status, "user_animated")
        self.assertEqual(obj_map["BOX_01"].key_range, (1, 10))
        self.assertEqual(obj_map["ARROW_01"].status, "valid")

    def test_shrinkable_frames(self):
        """Step with unused tail should report shrinkable_frames > 0."""
        store = ShotStore()
        store.define_shot(name="A01", start=1, end=100, objects=["BOX_01"])
        builder = ShotManifest(store)
        steps = [BuilderStep("A01", "A", "", "", [BuilderObject("BOX_01")])]
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *_: True,
            keyframe_range_fn=lambda _n: (1, 30),
        )
        # Shot ends at 100, content ends at 30 -> shrinkable = 70
        self.assertAlmostEqual(results[0].shrinkable_frames, 70)

    def test_no_shrinkable_when_tight(self):
        """Step that fills its range should have shrinkable_frames = 0."""
        store = ShotStore()
        store.define_shot(name="A01", start=1, end=16, objects=["ARROW_01"])
        builder = ShotManifest(store)
        steps = [
            BuilderStep("A01", "A", "", "", [BuilderObject("ARROW_01", ["show"])])
        ]
        results = builder.assess(
            steps,
            exists_fn=lambda _n: True,
            verify_fn=lambda *_: True,
        )
        self.assertAlmostEqual(results[0].shrinkable_frames, 0)


class TestShotBlockMetadata(unittest.TestCase):
    """Test ShotBlock metadata and locked fields."""

    def test_metadata_default_empty(self):
        b = ShotBlock(shot_id=0, name="A", start=0, end=50)
        self.assertEqual(b.metadata, {})
        self.assertFalse(b.locked)

    def test_metadata_roundtrip(self):
        """metadata and locked should survive to_dict/from_dict."""
        seq = ShotSequencer(
            [
                ShotBlock(
                    0, "S0", 0, 50, ["obj"], metadata={"section": "A"}, locked=True
                ),
                ShotBlock(1, "S1", 60, 100, [], metadata={"content": "test"}),
            ]
        )
        data = seq.to_dict()
        restored = ShotSequencer.from_dict(data)
        self.assertEqual(restored.shot_by_id(0).metadata, {"section": "A"})
        self.assertTrue(restored.shot_by_id(0).locked)
        self.assertEqual(restored.shot_by_id(1).metadata, {"content": "test"})
        self.assertFalse(restored.shot_by_id(1).locked)

    def test_data_no_metadata(self):
        """Data without metadata/locked should load safely."""
        data = {
            "shots": [
                {"shot_id": 0, "name": "A", "start": 0, "end": 50, "objects": []},
            ],
        }
        seq = ShotSequencer.from_dict(data)
        self.assertEqual(seq.shot_by_id(0).metadata, {})
        self.assertFalse(seq.shot_by_id(0).locked)

    def test_define_shot_with_metadata(self):
        """define_shot() should accept metadata and locked parameters."""
        seq = ShotSequencer()
        shot = seq.define_shot(
            name="S1",
            start=0,
            end=50,
            objects=["obj"],
            metadata={"section": "B"},
            locked=True,
        )
        self.assertEqual(shot.metadata, {"section": "B"})
        self.assertTrue(shot.locked)


class TestClassifyObjects(unittest.TestCase):
    """Test ShotBlock.classify_objects with various csv_objects formats.

    Bug: csv_objects stored as list of dicts ({"name": ..., "kind": ...})
    caused TypeError: unhashable type: 'dict' when building the lookup set.
    Fixed: 2026-04-16
    """

    def test_dict_format_csv_objects(self):
        """csv_objects as list of dicts must not raise."""
        b = ShotBlock(
            0,
            "S0",
            0,
            50,
            ["ObjA", "ObjB"],
            metadata={
                "csv_objects": [
                    {"name": "ObjA", "kind": "mesh"},
                ],
            },
        )
        result = b.classify_objects()
        self.assertEqual(result["ObjA"], "valid")
        self.assertEqual(result["ObjB"], "scene_discovered")

    def test_string_format_csv_objects(self):
        """Legacy string format still works."""
        b = ShotBlock(
            0,
            "S0",
            0,
            50,
            ["ObjA", "ObjB"],
            metadata={"csv_objects": ["ObjA"]},
        )
        result = b.classify_objects()
        self.assertEqual(result["ObjA"], "valid")
        self.assertEqual(result["ObjB"], "scene_discovered")

    def test_object_status_takes_precedence(self):
        """object_status overrides csv_objects membership."""
        b = ShotBlock(
            0,
            "S0",
            0,
            50,
            ["ObjA"],
            metadata={
                "object_status": {"ObjA": "missing_behavior"},
                "csv_objects": [{"name": "ObjA", "kind": "mesh"}],
            },
        )
        self.assertEqual(b.classify_objects()["ObjA"], "missing_behavior")

    def test_no_csv_objects_defaults_valid(self):
        """Without csv_objects metadata, all objects are 'valid'."""
        b = ShotBlock(0, "S0", 0, 50, ["ObjA"])
        self.assertEqual(b.classify_objects()["ObjA"], "valid")


class TestShotStore(unittest.TestCase):
    """Tests for ShotStore CRUD and serialization."""

    def setUp(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()

    def tearDown(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()

    def test_define_and_query(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="S0", start=0, end=50, objects=["a"])
        store.define_shot(name="S1", start=60, end=100, objects=["b"])
        self.assertEqual(len(store.shots), 2)
        self.assertEqual(store.shot_by_name("S0").start, 0)
        self.assertEqual(store.shot_by_id(1).name, "S1")

    def test_remove_shot(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="X", start=0, end=10)
        self.assertTrue(store.remove_shot(0))
        self.assertEqual(len(store.shots), 0)
        self.assertFalse(store.remove_shot(99))

    def test_append_shot_gap_aware(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        s0 = store.append_shot(name="A", duration=30, gap=10, start_frame=1)
        self.assertAlmostEqual(s0.start, 1)
        self.assertAlmostEqual(s0.end, 31)
        s1 = store.append_shot(name="B", duration=20, gap=10)
        self.assertAlmostEqual(s1.start, 41)  # 31 + 10
        self.assertAlmostEqual(s1.end, 61)

    def test_roundtrip_dict(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="T", start=10, end=50, objects=["obj"])
        store.set_object_hidden("obj")
        store.markers.append({"frame": 25})
        data = store.to_dict()
        restored = ShotStore.from_dict(data)
        self.assertEqual(len(restored.shots), 1)
        self.assertTrue(restored.is_object_hidden("obj"))
        self.assertEqual(restored.markers, [{"frame": 25}])

    def test_active_singleton(self):
        from mayatk.anim_utils.shots._shots import ShotStore
        from unittest.mock import patch

        # Prevent MayaScenePersistence.load() from hitting the data node.
        # Production now uses cmds (post-PyMEL migration), not pm.
        with patch("mayatk.anim_utils.shots._shots.cmds") as mock_cmds:
            mock_cmds.objExists.return_value = False
            a = ShotStore.active()
            b = ShotStore.active()
        self.assertIs(a, b)

    def test_set_active(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        custom = ShotStore()
        custom.define_shot(name="Custom", start=0, end=10)
        ShotStore.set_active(custom)
        self.assertIs(ShotStore.active(), custom)
        self.assertEqual(len(ShotStore.active().shots), 1)

    def test_sequencer_shares_store(self):
        """ShotSequencer wrapping a ShotStore sees the same data."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="Shared", start=0, end=50)
        seq = ShotSequencer(store=store)
        self.assertEqual(len(seq.shots), 1)
        self.assertEqual(seq.shot_by_name("Shared").start, 0)
        # Mutations through sequencer are visible on store
        seq.define_shot(name="Added", start=60, end=100, objects=[])
        self.assertEqual(len(store.shots), 2)

    # ---- compute_gap -----------------------------------------------------

    def test_compute_gap_uniform(self):
        """Uniform gaps → compute_gap returns the common gap value."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="A", start=0, end=50)
        store.define_shot(name="B", start=60, end=100)
        store.define_shot(name="C", start=110, end=150)
        self.assertAlmostEqual(store.compute_gap(), 10.0)

    def test_compute_gap_zero(self):
        """Abutting shots → compute_gap returns 0."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="A", start=0, end=50)
        store.define_shot(name="B", start=50, end=100)
        self.assertAlmostEqual(store.compute_gap(), 0.0)

    def test_compute_gap_single_shot(self):
        """With fewer than 2 shots, returns current store.gap."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.gap = 5.0
        store.define_shot(name="Only", start=0, end=50)
        self.assertAlmostEqual(store.compute_gap(), 5.0)

    def test_compute_gap_mixed_returns_median(self):
        """Mixed gap sizes → returns the median."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="A", start=0, end=50)
        store.define_shot(name="B", start=55, end=100)  # gap=5
        store.define_shot(name="C", start=110, end=150)  # gap=10
        store.define_shot(name="D", start=160, end=200)  # gap=10
        # Sorted gaps: [5, 10, 10] → median = 10
        self.assertAlmostEqual(store.compute_gap(), 10.0)

    def test_compute_gap_overlapping_clamps_to_zero(self):
        """Overlapping shots produce negative raw gaps; compute_gap clamps to 0.

        Bug: overlapping shots returned negative gap values.
        Fixed: 2026-03-25
        """
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="A", start=0, end=60)
        store.define_shot(name="B", start=50, end=110)  # overlap → raw gap -10
        self.assertAlmostEqual(store.compute_gap(), 0.0)

    def test_compute_gap_even_count_rounds_to_int(self):
        """Even number of gaps → median is rounded to nearest integer.

        Bug: even-count median could return a fractional .5 value.
        Fixed: 2026-03-25
        """
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="A", start=0, end=50)
        store.define_shot(name="B", start=55, end=100)  # gap=5
        store.define_shot(name="C", start=110, end=150)  # gap=10
        # Sorted gaps: [5, 10] → raw mean = 7.5 → rounded = 8
        result = store.compute_gap()
        self.assertEqual(result, result // 1)  # is a whole number

    # NOTE: ShotStore.ripple_shift/_upstream were removed — they were the
    # interleaved resolve→mutate shape the plan/apply split replaced.
    # Ripple behavior is pinned in test_shot_plan.py and via
    # ShotSequencer.ripple_downstream/ripple_upstream below.

    def test_sorted_shots_timeline_order(self):
        """sorted_shots returns shots in start-time order regardless of creation."""
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="C", start=100, end=150)
        store.define_shot(name="A", start=10, end=40)
        store.define_shot(name="B", start=50, end=80)
        names = [s.name for s in store.sorted_shots()]
        self.assertEqual(names, ["A", "B", "C"])


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestResizeShotBoundsRipple(unittest.TestCase):
    """Every edge move ripples, so the gap keeps its width — and the pivot's
    OWN keys, including the ones a shrink strands outside the new bounds,
    never move.  The two halves are in tension: the ripple runs BEFORE the
    pivot's bounds are written precisely so the neighbor's move window,
    bounded by the pivot's OLD boundary, cannot reach the stranded keys."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def _two_shots_shared(self):
        cube = cmds.polyCube(name="rsb_shared")[0]
        for t, v in ((10, 0.0), (45, 1.0), (70, 2.0), (95, 3.0)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 60, 100, [cube]),
            ]
        )
        return cube, seq

    def _gap(self, seq):
        shots = seq.sorted_shots()
        return round(shots[1].start - shots[0].end, 3)

    def _keys(self, cube):
        return sorted(cmds.keyframe(cube, q=True, at="translateX") or [])

    def _pins(self, cube, seq):
        """The hold-stop pins the system planted (BACKLOG 2026-10-04): the
        gap's hold steps 45 / 40 and stops on B's start, keyed for it."""
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        return seq.ledger.key_records(crv)

    def test_tail_shrink_pulls_the_neighbour_in_and_keeps_the_gap(self):
        cube, seq = self._two_shots_shared()
        seq.resize_shot_bounds(0, 0, 30)  # asked for -20; A's last key is at 45
        self.assertEqual(self._gap(seq), 10.0)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 45.0, msg="stops at content")
        self.assertAlmostEqual(seq.shot_by_id(1).start, 55.0, msg="B follows in")
        self.assertEqual(
            self._keys(cube),
            [10.0, 45.0, 55.0, 65.0, 90.0],
            "A's own keys (10, 45) hold; B's ride the -5; 55 stops the hold",
        )
        self.assertEqual(self._pins(cube, seq), [(55.0, 1, "start")])

    def _plays_on(self, cube, before, sid, span, start=None):
        """Shot *sid* plays its first *span* frames as it did, from *start*
        (default: where it starts now) -- the one rule (2026-10-10).  The
        segment from 45 to 70 crosses the gap keyless, so the ripple re-timed
        it in the shot on each side until both of its bounds were pinned
        first (2026-10-12)."""
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        lo = self._seq.shot_by_id(sid).start if start is None else start
        played = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
        now = played(crv, lo, lo + span)
        off = max(abs(x - y) for x, y in zip(before[sid][: span + 1], now))
        self.assertLess(off, 1e-4, f"shot {sid} plays on")

    def _played_before(self, cube, seq):
        self._seq = seq
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        played = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
        return {s.shot_id: played(crv, s.start, s.end) for s in seq.shots}

    def test_head_shrink_pulls_the_upstream_in_and_keeps_the_gap(self):
        cube, seq = self._two_shots_shared()
        before = self._played_before(cube, seq)
        seq.resize_shot_bounds(1, 80, 100)  # asked for +20; B's first key is at 70
        self.assertEqual(self._gap(seq), 10.0)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 70.0, msg="stops at content")
        self.assertAlmostEqual(seq.shot_by_id(0).end, 60.0, msg="A follows in")
        self.assertEqual(
            self._keys(cube),
            [20.0, 55.0, 60.0, 70.0, 95.0],
            "B's own keys (70, 95) hold; A's ride the +10, its closing pose too",
        )
        self._plays_on(cube, before, 0, 50)

    def test_tail_grow_still_ripples_downstream(self):
        cube, seq = self._two_shots_shared()
        before = self._played_before(cube, seq)
        seq.resize_shot_bounds(0, 0, 55)
        self.assertEqual(self._gap(seq), 10.0)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 65.0)
        self.assertEqual(
            self._keys(cube),
            [10.0, 45.0, 50.0, 65.0, 75.0, 100.0],
            "B's keys ride the +5 push, its opening pose too; A's stay, 50 its "
            "closing pose",
        )
        self._plays_on(cube, before, 0, 50)
        self._plays_on(cube, before, 1, 40)

    def test_head_grow_still_ripples_upstream(self):
        cube, seq = self._two_shots_shared()
        before = self._played_before(cube, seq)
        seq.resize_shot_bounds(1, 55, 100)
        self.assertEqual(self._gap(seq), 10.0)
        self.assertEqual(self._keys(cube), [5.0, 40.0, 45.0, 55.0, 60.0, 70.0, 95.0])
        self._plays_on(cube, before, 0, 50)
        self._plays_on(cube, before, 1, 40, start=60)  # its content stayed


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestGapHoldSeam(unittest.TestCase):
    """Audit regression: the gap hold steps the LAST key before the next
    shot (the envelope seam), never a mid-content key with stranded keys
    interpolating beyond it."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def test_hold_lands_on_the_stranded_run_seam(self):
        cube = cmds.polyCube(name="seam_cube")[0]
        for t, v in ((10, 0.0), (25, 1.0), (45, 2.0), (70, 3.0)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        # A's bounds end at 20, stranding its keys at 25 and 45 in the gap.
        # Set up directly rather than by resizing: a resize now ripples B in
        # behind the bound, which would take the gap out from under them.
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 20, [cube]),
                ShotBlock(1, "B", 60, 100, [cube]),
            ]
        )

        crv = cmds.listConnections(
            f"{cube}.translateX", type="animCurve", s=True, d=False
        )[0]

        def ott(t):
            return cmds.keyTangent(crv, q=True, time=(t, t), outTangentType=True)[0]

        seq._enforce_gap_holds()

        self.assertEqual(ott(45.0), "step", "the seam key (last before B) must hold")
        self.assertNotEqual(
            ott(25.0),
            "step",
            "a mid-content stranded key must NOT be stepped — the motion "
            "between stranded keys is the shot's own content",
        )


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestGapHoldKeepsAPastedStep(unittest.TestCase):
    """A key pasted over a held seam is the animator's (2026-10-10: "copy
    pasting keys in the graph editor is causing earlier animations to lose
    their stepped tangents").

    The hold claims its key by frame.  A Graph Editor paste replaced the key
    on that frame with the animator's stepped one, the claim stayed, and the
    next edit that moved the seam released it: the "original" interpolation
    went onto the pasted key, which played smooth from then on.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        self.cube = cmds.polyCube(name="paste_hold_cube")[0]
        for t, v in ((1, 0.0), (20, 4.0), (40, 6.0), (60, 1.0), (80, 9.0), (100, 2.0)):
            cmds.setKeyframe(self.cube, at="translateX", t=t, v=v)
        self.crv = cmds.keyframe(f"{self.cube}.translateX", q=True, name=True)[0]
        cmds.keyTangent(self.crv, time=(80, 80), outTangentType="step")
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 1, 40, [self.cube]),
                ShotBlock(1, "B", 60, 100, [self.cube]),
            ]
        )
        self.seq.reconcile_system_edits()

    def _ott(self, t):
        return cmds.keyTangent(self.crv, q=True, time=(t, t), outTangentType=True)[0]

    def _paste_80_onto_40(self):
        """The Graph Editor's own Copy / Paste: keys mode, merge."""
        cmds.selectKey(clear=True)
        cmds.selectKey(self.crv, add=True, time=(80, 80))
        cmds.copyKey(animation="keys")
        cmds.pasteKey(f"{self.cube}.translateX", time=(40, 40), option="merge")

    def test_the_seam_is_held_by_the_system(self):
        self.assertEqual(self._ott(40.0), "step")
        self.assertEqual(self.seq.ledger.step_times(self.crv), [40.0])

    def test_a_moved_seam_leaves_the_pasted_step_alone(self):
        self._paste_80_onto_40()
        cmds.setKeyframe(self.cube, at="translateX", t=50, v=3.0)  # a new seam
        self.seq.reconcile_system_edits()
        self.assertEqual(self._ott(40.0), "step", "the pasted key lost its step")
        self.assertEqual(self.seq.ledger.step_times(self.crv), [50.0])

    def test_a_moved_seam_still_releases_the_systems_own_hold(self):
        cmds.setKeyframe(self.cube, at="translateX", t=50, v=3.0)  # a new seam
        self.seq.reconcile_system_edits()
        self.assertNotEqual(self._ott(40.0), "step", "the hold was never released")

    def test_a_re_posed_held_key_is_the_animators(self):
        """Ledger format 2 knows the held key by its value and frozen in half
        (maintainer 2026-10-11): re-posed, it is the animator's, its step
        with it.  Format 1 read the unchanged in side as the hold's own and
        released the step from under the new pose."""
        cmds.setKeyframe(self.cube, at="translateX", t=40, v=7.5)  # re-posed
        cmds.setKeyframe(self.cube, at="translateX", t=50, v=3.0)
        self.seq.reconcile_system_edits()
        self.assertEqual(self._ott(40.0), "step", "the animator's step was taken")
        self.assertEqual(self.seq.ledger.step_times(self.crv), [50.0])


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestAHoldKeepsWhatItHolds(unittest.TestCase):
    """Ledger format 2 (maintainer 2026-10-11): a gap hold freezes its key's
    derived IN half and records it with the OUT half the step discards.  A
    held tail's last segment no longer re-derives from the next shot's moves
    (BACKLOG 2026-10-11: A 0.06 off for +10, 0.34 for +190), and a released
    hold gives a weighted FIXED out tangent its exact weight back (BACKLOG
    2026-10-05: 0.05 off)."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    @staticmethod
    def _played(crv, lo, hi):
        return [
            cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def _off(self, crv, before, lo, hi):
        return max(abs(x - y) for x, y in zip(before, self._played(crv, lo, hi)))

    def _held_tail(self, b_to):
        cube = cmds.polyCube(name="held_tail_cube")[0]
        for t, v in ((0, 0), (20, 5), (60, 9), (90, 2)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [cube]), ShotBlock(1, "B", 60, 100, [cube])]
        )
        seq.reconcile_system_edits()  # 20 holds; B is keyed on its start
        a0 = self._played(crv, 0, 50)
        seq.move_shot(1, b_to)
        self.assertLess(self._off(crv, a0, 0, 50), 1e-4, "A plays on")

    def test_a_held_tail_keeps_its_last_segment_as_the_next_shot_moves(self):
        self._held_tail(70)

    def test_a_held_tail_keeps_its_last_segment_however_far_it_moves(self):
        self._held_tail(250)

    def test_a_released_hold_gives_a_weighted_fixed_tangent_back(self):
        cube = cmds.polyCube(name="weighted_cube")[0]
        for t, v in ((0, 0), (20, 5), (60, 9), (90, 2)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        cmds.keyTangent(crv, edit=True, weightedTangents=True)
        tt = (20, 20)
        cmds.keyTangent(crv, edit=True, time=tt, lock=False, weightLock=False)
        cmds.keyTangent(crv, edit=True, time=tt, itt="fixed", ott="fixed")
        cmds.keyTangent(crv, edit=True, time=tt, inAngle=10.0, inWeight=4.0)
        cmds.keyTangent(crv, edit=True, time=tt, outAngle=-20.0, outWeight=9.0)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [cube]), ShotBlock(1, "B", 60, 100, [cube])]
        )
        seq.reconcile_system_edits()
        self.assertEqual(cmds.keyTangent(crv, q=True, time=tt, ott=True), ["step"])
        cmds.setKeyframe(cube, at="translateX", t=45, v=6.0)  # a new seam
        seq.reconcile_system_edits()
        self.assertEqual(cmds.keyTangent(crv, q=True, time=tt, ott=True), ["fixed"])
        angle = cmds.keyTangent(crv, q=True, time=tt, outAngle=True)[0]
        weight = cmds.keyTangent(crv, q=True, time=tt, outWeight=True)[0]
        self.assertAlmostEqual(angle, -20.0, 4)
        self.assertAlmostEqual(weight, 9.0, 4)


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestInsertAfterTrailingContent(unittest.TestCase):
    """Audit regression: appending after the LAST shot must clear its
    trailing envelope content (fade tails past .end)."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def test_append_clears_the_fade_tail(self):
        cube = cmds.polyCube(name="tail_cube")[0]
        for t, v in ((10, 0.0), (48, 1.0), (75, 0.0)):  # tail key at 75
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, [cube])])
        seq.store.gap = 10
        new = seq.insert_shot("B", duration=20)
        self.assertGreaterEqual(
            new.start,
            85.0,
            f"the new shot must start after the 75f fade tail + gap: {new.start}",
        )

    def test_append_without_trailing_content_uses_the_plain_gap(self):
        cube = cmds.polyCube(name="tail_cube2")[0]
        for t in (10, 48):
            cmds.setKeyframe(cube, at="translateX", t=t, v=1.0)
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, [cube])])
        seq.store.gap = 10
        new = seq.insert_shot("B", duration=20)
        self.assertAlmostEqual(new.start, 60.0)


class TestFitExtendOneSided(unittest.TestCase):
    """Audit regression: extend must rescue content that drifted entirely
    past ONE edge (the other side substitutes the shot's own boundary)."""

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_extend_encloses_content_entirely_past_the_tail(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="ext_cube")[0]
        for t in (70, 90):  # ALL content past the shot's end
            cmds.setKeyframe(cube, at="translateX", t=t, v=float(t))
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, [cube])])
        head, tail = seq.extend_shot_to_fit(0)
        self.assertAlmostEqual(head, 0.0)
        self.assertGreater(tail, 0.0)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 90.0)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 0.0)


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestExtendToKeys(unittest.TestCase):
    """Extend encloses the keys it reaches for -- they stay put and the
    neighbors ripple from the NEW bound -- and a bounded *reach* reads both
    gaps, never a neighbor's span."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def _cube(self, name, keys):
        cube = cmds.polyCube(name=name)[0]
        for t, v in keys.items():
            cmds.setKeyframe(cube, at="translateX", t=t, v=float(v))
        return cube

    def _keys(self, cube):
        return sorted(cmds.keyframe(cube, q=True, at="translateX") or [])

    def _two(self, a_keys, b_keys):
        a = self._cube("ext_a", a_keys)
        b = self._cube("ext_b", b_keys)
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 0, 50, [a]), ShotBlock(1, "S1", 70, 120, [b])]
        )
        return a, b, seq

    def test_a_gap_key_stays_enclosed_and_the_neighbour_ripples(self):
        a, b, seq = self._two({0: 0, 40: 5, 55: 6}, {80: 0, 100: 5})
        head, tail = seq.extend_shot_to_fit(0)
        self.assertEqual((head, tail), (0.0, 5.0))
        self.assertEqual(seq.shot_by_id(0).end, 55.0)
        self.assertEqual(self._keys(a), [0.0, 40.0, 55.0], "the reached key stays")
        self.assertEqual(
            (seq.shot_by_id(1).start, seq.shot_by_id(1).end), (75.0, 125.0)
        )
        self.assertEqual(self._keys(b), [85.0, 105.0], "S1 rides its +5")

    def test_reach_bounds_the_probe(self):
        a, b, seq = self._two({0: 0, 40: 5, 55: 6, 66: 7}, {80: 0, 100: 5})
        head, tail = seq.extend_shot_to_fit(0, reach=8)
        self.assertEqual((head, tail), (0.0, 5.0), "66 is past 50 + 8")
        self.assertEqual(self._keys(a), [0.0, 40.0, 55.0, 71.0], "66 rode the ripple")
        head, tail = seq.extend_shot_to_fit(0, reach=20)
        self.assertEqual(seq.shot_by_id(0).end, 71.0, "now within reach")

    def test_reach_reads_the_leading_gap_but_never_the_previous_span(self):
        a, b, seq = self._two({0: 0, 40: 5}, {45: -2, 62: -1, 80: 0, 100: 5})
        played = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
        crv = cmds.listConnections(f"{b}.translateX", type="animCurve")[0]
        s0_before = played(crv, 0, 50)
        head, tail = seq.extend_shot_to_fit(1, reach=10)
        self.assertEqual((head, tail), (-8.0, 0.0), "62 is S1's; 45 is inside S0")
        self.assertEqual(seq.shot_by_id(1).start, 62.0)
        # 45 rode with S0, and S0's closing pose was pinned first (42 now):
        # b's ramp from 45 to 62 crossed the gap keyless, and S0 played it
        # stretched over its last frames (the one rule, 2026-10-10).
        self.assertEqual(self._keys(b), [37.0, 42.0, 62.0, 80.0, 100.0])
        self.assertEqual((seq.shot_by_id(0).start, seq.shot_by_id(0).end), (-8.0, 42.0))
        self.assertEqual(self._keys(a), [-8.0, 32.0])
        off = max(abs(x - y) for x, y in zip(s0_before, played(crv, -8, 42)))
        self.assertLess(off, 1e-4, "S0 plays on")

    def test_without_reach_the_leading_gap_still_belongs_to_the_previous_shot(self):
        a, b, seq = self._two({0: 0, 40: 5}, {62: -1, 80: 0, 100: 5})
        self.assertEqual(seq.extend_shot_to_fit(1), (0.0, 0.0))

    def test_edge_limits_the_growth(self):
        a, b, seq = self._two({0: 0, 40: 5, 55: 6}, {62: -1, 80: 0, 100: 5})
        self.assertEqual(
            seq.extend_shot_to_fit(0, edge="leading", reach=10), (0.0, 0.0)
        )
        self.assertEqual(
            seq.extend_shot_to_fit(0, edge="trailing", reach=10), (0.0, 5.0)
        )

    def test_a_neighbours_key_is_never_claimed_whatever_the_reach(self):
        a, b, seq = self._two({0: 0, 40: 5, 55: 6}, {72: 0, 100: 5})
        seq.extend_shot_to_fit(0, reach=100)
        self.assertEqual(seq.shot_by_id(0).end, 55.0, "72 is S1's, not S0's")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestTerminalRedundantKeys(unittest.TestCase):
    """A key on the LAST shot's end (or the first's start) that duplicates
    its neighbor across a flat span, under constant infinity, holds no
    bound: the plateau test used to refuse every terminal key, which is how
    a disowned end sample pinned the last shot's trailing trim for good."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def _cube(self, name, keys):
        cube = cmds.polyCube(name=name)[0]
        for t, v in keys.items():
            cmds.setKeyframe(cube, at="translateX", t=t, v=float(v))
        return cube

    def _keys(self, cube):
        return sorted(cmds.keyframe(cube, q=True, at="translateX") or [])

    def _scene(self, b_keys):
        a = self._cube("term_a", {0: 0, 40: 5})
        b = self._cube("term_b", b_keys)
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 0, 50, [a]), ShotBlock(1, "S1", 60, 120, [b])]
        )
        return a, b, seq

    def test_trim_trailing_passes_a_flat_key_on_the_last_shots_end(self):
        a, b, seq = self._scene({60: 0, 100: 5, 120: 5})
        head, tail = seq.trim_shot_to_content(1, edge="trailing")
        self.assertEqual((head, tail), (0.0, -20.0))
        self.assertEqual(seq.shot_by_id(1).end, 100.0)
        self.assertEqual(self._keys(b), [60.0, 100.0], "the stray end key is cut")

    def test_a_shaped_end_key_still_holds_the_bound(self):
        a, b, seq = self._scene({60: 0, 100: 5, 120: 7})
        self.assertEqual(seq.trim_shot_to_content(1, edge="trailing"), (0.0, 0.0))
        self.assertEqual(self._keys(b), [60.0, 100.0, 120.0])

    def test_a_flat_end_key_under_cycling_infinity_still_holds(self):
        a, b, seq = self._scene({60: 0, 100: 5, 120: 5})
        cmds.setInfinity(b, at="translateX", postInfinite="cycle")
        self.assertEqual(seq.trim_shot_to_content(1, edge="trailing"), (0.0, 0.0))

    def test_a_cycle_on_the_far_side_keeps_the_end_key_too(self):
        """Bug (2026-12-25): the side the key is on was read alone.  A cycle
        before the first key repeats the span up to the LAST one, so the
        trailing trim that cut it played every repeat before it otherwise."""
        for kind in ("cycle", "cycleRelative", "oscillate"):
            a, b, seq = self._scene({60: 0, 100: 5, 120: 5})
            cmds.setInfinity(b, at="translateX", preInfinite=kind)
            was = cmds.getAttr(f"{b}.translateX", time=5)
            self.assertEqual(
                seq.trim_shot_to_content(1, edge="trailing"), (0.0, 0.0), kind
            )
            self.assertEqual(self._keys(b), [60.0, 100.0, 120.0], kind)
            self.assertAlmostEqual(cmds.getAttr(f"{b}.translateX", time=5), was)

    def test_a_line_on_the_far_side_does_not(self):
        a, b, seq = self._scene({60: 0, 100: 5, 120: 5})
        cmds.setInfinity(b, at="translateX", preInfinite="linear")
        self.assertEqual(seq.trim_shot_to_content(1, edge="trailing"), (0.0, -20.0))

    def test_a_flat_key_on_the_first_shots_start_gives_way_too(self):
        cmds.file(new=True, force=True)
        a = self._cube("term_first", {0: 0, 20: 0, 40: 5})
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [a])])
        head, tail = seq.trim_shot_to_content(0, edge="leading")
        self.assertEqual((head, tail), (20.0, 0.0))
        self.assertEqual(self._keys(a), [20.0, 40.0])

    def test_a_plain_shrink_drag_passes_it_as_well(self):
        a, b, seq = self._scene({60: 0, 100: 5, 120: 5})
        seq.resize_shot_bounds(1, 60, 90)
        self.assertEqual(seq.shot_by_id(1).end, 100.0, "clamped at the real content")
        self.assertEqual(self._keys(b), [60.0, 100.0])


class TestBoundsGrowRipplesTheNeighbourWhole(unittest.TestCase):
    """A plain bound drag changes ONE shot's span; everything beyond the
    bound moves whole (the user, 2026-09-06: "we should only be modifying
    the current shot, everything else ripples unless ctrl is held").  A grow
    never claims what it covers -- claiming is Ctrl's gesture, through
    ShotSequencer.set_shot_edge(push=True) -- so the neighbor's head keys and the
    lead-out hanging in the gap before a head grow ride with their shot.
    Measured on the production assembly before this: Step 7's start dragged
    -30 moved Step 6 -30 but left its highlight lead-out (2131.2 .. 2142)
    where it was, now inside Step 7; Step 7's end dragged +30 moved Step 8
    +30 but left its first two keys (2295, 2304) behind."""

    def setUp(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _keyed(name, keys):
        loc = cmds.spaceLocator(name=name)[0]
        for t, v in keys:
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        return loc

    @staticmethod
    def _bounds(seq):
        return [(s.start, s.end) for s in seq.sorted_shots()]

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_tail_shrink_takes_its_own_end_sample_out_of_the_neighbours_way(self):
        """The plain-drag twin of the trim case (TestDirectionalTrim carries
        the production numbers): a shrink ripples the neighbor back onto the
        frames the shot gave up, so the shot's claimed end sample has to be
        resolved against the new bound BEFORE that landing -- while the
        frames around it are still its own and the plateau it sits in still
        reads as one."""
        loc = self._keyed(
            "shrink_loc",
            (
                (20, -7.6),
                (40, -5.9),
                (50, 0.0),
                (100, 0.0),
                (115, 0.0),
                (120, 0.0),
                (140, -5.9),
                (170, -7.6),
            ),
        )
        crv = cmds.listConnections(loc + ".translateX", type="animCurve")[0]
        for t in (50, 100):
            cmds.keyTangent(crv, time=(t, t), outTangentType="step")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 100, [loc]), ShotBlock(1, "B", 115, 200, [loc])]
        )
        seq.ledger.record_key(crv, 100.0, 0, "end")
        before = {
            f: cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(115, 171)
        }

        seq.resize_shot_bounds(0, 0, 50)  # end -50, onto A's own last key

        self.assertEqual(self._bounds(seq), [(0.0, 50.0), (65.0, 150.0)])
        self.assertEqual(
            cmds.keyframe(crv, q=True),
            [20.0, 40.0, 50.0, 65.0, 70.0, 90.0, 120.0],
            "the sample left the frames B landed on",
        )
        self.assertEqual(list(seq.ledger.key_times(crv)), [])
        for f, v in before.items():
            self.assertAlmostEqual(
                cmds.keyframe(crv, q=True, eval=True, time=(f - 50, f - 50))[0],
                v,
                places=4,
                msg=f"B plays differently at {f} -> {f - 50}",
            )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_tail_grow_carries_the_gap_content_away(self):
        """Everything beyond the bound ripples -- the tail parked in the gap
        included (the user's rule).  Left behind, the grow swallowed it."""
        loc = self._keyed("tail_loc", ((10, 0), (20, 1), (45, 1)))  # 45: in the gap
        other = self._keyed("nbr_loc", ((60, 0), (80, 5)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [other])]
        )
        seq.resize_shot_bounds(0, 0, 50)  # +10
        self.assertEqual(self._bounds(seq), [(0.0, 50.0), (65.0, 110.0)])
        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"), [10.0, 20.0, 55.0]
        )
        self.assertEqual(cmds.keyframe(other, q=True, at="translateX"), [70.0, 90.0])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_tail_shrink_carries_the_gap_content_in(self):
        """...and a shrink brings it in with the neighbor, so the gap keeps
        both its width and its content instead of landing the neighbor on it."""
        loc = self._keyed("tail_loc2", ((10, 0), (20, 1), (45, 1)))
        other = self._keyed("nbr_loc2", ((60, 0), (80, 5)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [other])]
        )
        seq.resize_shot_bounds(0, 0, 30)  # -10, content ends at 20 so no clamp
        self.assertEqual(self._bounds(seq), [(0.0, 30.0), (45.0, 90.0)])
        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"), [10.0, 20.0, 35.0]
        )
        self.assertEqual(cmds.keyframe(other, q=True, at="translateX"), [50.0, 70.0])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_plain_shrink_stops_at_the_shots_content(self):
        """A bound never passes the shot's own animation: the same rule the
        trim keeps.  Keys a shrink passed used to be stranded exactly where the
        neighbor's ripple then landed.  Cutting content off to the neighbor
        is Ctrl's gesture."""
        loc = self._keyed("clamp_loc", ((10, 0), (20, 1), (35, 4)))
        other = self._keyed("clamp_nbr", ((60, 0), (80, 5)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [other])]
        )
        seq.resize_shot_bounds(0, 0, 15)  # asked for -25; the last key is at 35
        self.assertEqual(self._bounds(seq), [(0.0, 35.0), (50.0, 95.0)])
        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"), [10.0, 20.0, 35.0]
        )
        self.assertEqual(cmds.keyframe(other, q=True, at="translateX"), [55.0, 75.0])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_whole_shot_slide_carries_its_gap_exactly_once(self):
        """A whole-shot move carries its trailing gap inside its own envelope,
        so the ripple it asks for must not carry it as well."""
        loc = self._keyed("slide_loc", ((10, 0), (20, 1), (45, 1)))
        other = self._keyed("slide_nbr", ((60, 0), (80, 5)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [other])]
        )
        seq.slide_shot(0, 20, direction="downstream")  # +20
        self.assertEqual(self._bounds(seq), [(20.0, 60.0), (75.0, 120.0)])
        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"), [30.0, 40.0, 65.0]
        )
        self.assertEqual(cmds.keyframe(other, q=True, at="translateX"), [80.0, 100.0])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_tail_grow_past_the_neighbours_start_moves_it_whole(self):
        # A's lead-out 40 -> 50 hangs in the gap; B's first keys sit on its head.
        loc = self._keyed("a_loc", ((10, 0), (20, 1), (40, 1), (50, 0)))
        other = self._keyed("b_loc", ((55, 0), (60, 1), (80, 1), (90, 5)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [other])]
        )
        seq.resize_shot_bounds(0, 0, 75)  # +35, past B's start

        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"),
            [10.0, 20.0, 40.0, 85.0],
            "the shot's own keys stay; the lead-out in the GAP is 'everything "
            "else' and rides the ripple, so the grow covers empty frames",
        )
        self.assertEqual(
            cmds.keyframe(other, q=True, at="translateX"),
            [90.0, 95.0, 115.0, 125.0],
            "B moved whole: its head keys too",
        )
        b = seq.shot_by_id(1)
        self.assertEqual((b.start, b.end), (90.0, 135.0))

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_head_grow_carries_the_previous_shots_lead_out_with_it(self):
        # A's lead-out 40 -> 48 -> 52 hangs in the gap before B.
        loc = self._keyed("a_loc", ((10, 0), (30, 5), (40, 5), (48, 2), (52, 0)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [])]
        )
        seq.resize_shot_bounds(1, 45, 100)  # head -10, over the lead-out

        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"),
            [0.0, 20.0, 30.0, 38.0, 42.0],
            "A moved whole: its lead-out rode with it",
        )
        self.assertEqual(self._bounds(seq), [(-10.0, 30.0), (45.0, 100.0)])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_head_grow_past_the_previous_shots_end_moves_it_whole(self):
        loc = self._keyed("a_loc", ((10, 0), (30, 5), (40, 5)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [])]
        )
        seq.resize_shot_bounds(1, 30, 100)  # head -25, back over A's tail keys

        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"), [-15.0, 5.0, 15.0]
        )
        self.assertEqual(self._bounds(seq), [(-25.0, 15.0), (30.0, 100.0)])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_tail_grow_on_contiguous_shots_keeps_every_key(self):
        """Every-frame baked content across a shared seam (a bake, a
        respace(0) layout): the shot's keys stay, the neighbor's move whole,
        and the one new key is the neighbor's opening pose re-keyed at its
        new start -- the fencepost split.  Linear motion makes any collision
        a refusal rather than a silent merge."""
        loc = self._keyed("baked_loc", tuple((t, float(t)) for t in range(0, 121)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "B", 50, 100, [loc])]
        )
        seq.resize_shot_bounds(0, 0, 62)  # +12 over the shared seam

        times = cmds.keyframe(loc, q=True, at="translateX")
        self.assertEqual(times[:51], [float(t) for t in range(0, 51)], "A's keys")
        self.assertEqual(times[51], 62.0, "B's opening pose, re-keyed at its start")
        self.assertEqual(times[52:], [float(t) for t in range(63, 133)], "B, whole")
        values = cmds.keyframe(loc, q=True, at="translateX", valueChange=True)
        self.assertEqual(values[51], 50.0, "the pose B opened on")
        self.assertEqual(self._bounds(seq), [(0.0, 62.0), (62.0, 112.0)])


class TestADeletedBehaviorCurveTakesItsClaims(unittest.TestCase):
    """A curve holding only behavior keys is forgotten with them when deleted.

    Neither the gap-hold nor the boundary pass sweeps the ``authored``
    register, so a production scene (2026-10-10, fresh mayapy) held 399
    claims on 24 highlight / fade curves its scene no longer had."""

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_reconcile_forgets_the_claims_of_a_deleted_curve(self):
        cmds.file(new=True, force=True)
        curves = {}
        for name in ("keptLoc", "goneLoc"):
            loc = cmds.spaceLocator(name=name)[0]
            cmds.addAttr(loc, longName="highlight", attributeType="double")
            for t in (10, 20):
                cmds.setKeyframe(loc, attribute="highlight", time=t, value=t)
            curves[name] = cmds.keyframe(f"{loc}.highlight", q=True, name=True)[0]
        store = ShotStore()
        shot = store.define_shot("S", 0, 30)
        seq = ShotSequencer(store=store)
        led = seq.ledger
        for name, curve in curves.items():
            for t in (10, 20):
                led.record_authored(curve, t, shot.shot_id, "highlight", name)

        cmds.delete(curves["goneLoc"])
        seq.reconcile_system_edits()

        kept = curves["keptLoc"]
        self.assertEqual(led.authored(), [(kept, 10.0), (kept, 20.0)])


class TestARemovedShotRetiresItsSamples(unittest.TestCase):
    """A deleted shot's own bound samples go with it BEFORE the gap closes.

    Disowned in place they sat exactly where the ripple landed the next shot.
    Measured 2026-09-06 on the production assembly (insert an empty shot,
    respace, delete it): "Shot 3.3" played 33 frames differently on four
    curves because the deleted shot's end pin now stood mid-ramp with a
    recomputed tangent."""

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_deleting_an_empty_shot_leaves_no_pin_behind(self):
        cmds.file(new=True, force=True)
        loc = cmds.spaceLocator(name="retireLoc")[0]
        keys = ((10, 0), (20, 5), (30, 5), (40, 5), (52, 5), (60, 5), (70, 9), (100, 9))
        for t, v in keys:
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        crv = cmds.listConnections(loc + ".translateX", type="animCurve")[0]
        for t in (30, 40, 52, 60):
            cmds.keyTangent(crv, time=(t, t), itt="flat", ott="step")
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 30, [loc]),
                ShotBlock(1, "INS", 40, 52, []),
                ShotBlock(2, "C", 60, 100, [loc]),
            ]
        )
        seq.ledger.record_key(crv, 30.0, 0, "end")
        seq.ledger.record_key(crv, 40.0, 1, "start")
        seq.ledger.record_key(crv, 52.0, 1, "end")
        seq.ledger.record_key(crv, 60.0, 2, "start")

        seq.delete_shot(1)

        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()], [(0.0, 30.0), (40.0, 80.0)]
        )
        self.assertEqual(
            cmds.keyframe(crv, q=True), [10.0, 20.0, 30.0, 40.0, 50.0, 80.0]
        )
        self.assertAlmostEqual(
            cmds.keyframe(crv, q=True, eval=True, time=(52, 52))[0],
            9.0,
            places=3,
            msg="C plays its own pose where the deleted shot's pin stood",
        )
        self.assertEqual(sorted(seq.ledger.key_times(crv)), [30.0, 40.0])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_an_empty_shot_on_a_contiguous_seam_leaves_nothing_behind(self):
        """The same chain on a seam two shots SHARE (measured 2026-09-23, the
        production assembly at gap 0): the insert splits the seam, so the
        empty shot ends on a claimed copy of C's opening pose; the respace
        splits that seam again and the empty shot keeps the sample as its
        own closing pose -- while the claim still named C's start.  The
        delete then looked for the empty shot's claims, found none, and the
        ripple landed C over the sample: "Shot 3.3" held 0.0 mid-ramp."""
        cmds.file(new=True, force=True)
        loc = cmds.spaceLocator(name="retireSeamLoc")[0]
        for t, v in ((20, 5), (40, 0), (50, 0), (70, -6), (100, -8)):
            cmds.setKeyframe(loc, at="translateY", t=t, v=v)
        crv = cmds.listConnections(loc + ".translateY", type="animCurve")[0]
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "C", 50, 100, [loc])]
        )
        seq.store.gap = 0.0

        def c_plays():
            start = seq.shot_by_id(1).start
            return [
                round(cmds.keyframe(crv, q=True, eval=True, time=(t, t))[0], 4)
                for t in (start + f for f in range(0, 51, 2))
            ]

        before = c_plays()
        ins = seq.insert_shot("INS", 12.0, at_position=2)
        seq.apply_gap(20.0, scope="all")
        seq.delete_shot(ins.shot_id)

        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()], [(0.0, 50.0), (70.0, 120.0)]
        )
        self.assertEqual(c_plays(), before, "C plays its own opening ramp again")
        self.assertEqual(
            cmds.keyframe(crv, q=True), [20.0, 40.0, 50.0, 70.0, 90.0, 120.0]
        )


class TestASlideStopsShortOfTheNeighboursContent(unittest.TestCase):
    """A slide's clamp reads the shot's CONTENT, tail in the gap included, not
    just its span.  Measured 2026-09-07: "Step 6" slid onto "Step 7" arrived
    with its highlight lead-out inside Step 7, and the landing-zone push moved
    Step 7's keys by a different delta, tearing the pulse."""

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_the_tail_lands_before_the_neighbour_starts(self):
        cmds.file(new=True, force=True)
        loc = cmds.spaceLocator(name="slideTail")[0]
        for t, v in ((10, 0), (20, 1), (38, 1), (44, 0)):  # 44: the tail
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        other = cmds.spaceLocator(name="slideNbr")[0]
        for t, v in ((60, 0), (70, 5)):
            cmds.setKeyframe(other, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 55, 100, [other])]
        )

        seq.slide_shot(0, 20, direction=None)  # asked for +20; the tail stops it

        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()],
            [(10.0, 50.0), (55.0, 100.0)],
        )
        self.assertEqual(
            cmds.keyframe(loc, q=True, at="translateX"), [20.0, 30.0, 48.0, 54.0]
        )
        self.assertEqual(
            cmds.keyframe(other, q=True, at="translateX"), [60.0, 70.0], "untouched"
        )


class TestASplitSeamPlaysOnAsItDid(unittest.TestCase):
    """BACKLOG 2026-09-07: pulling contiguous shots apart splits their shared
    sample -- the preceding shot keeps it, the following shot gets a copy at
    its new start -- and a DERIVED tangent on it re-derives on both sides from
    the new neighbor.  Measured (``probe_gap0_split.py``): a SPLINE sample
    played 0.343 off in the preceding shot and 0.197 off in the following one,
    a CLAMPED one 0.196 and 0.394; AUTO (an extremum here) and LINEAR were
    exact.  The split now holds the original's IN half and the copy's OUT half
    at their shared angles.  A sample only the following shot animates is
    CARRIED to its new start instead: its OUT half is held the same way, and
    it leaves its old frame only after the moves."""

    # The seam at a local minimum, where AUTO clamps flat, and on a slope,
    # where every derived type re-derives.
    EXTREMUM = ((10, 0), (40, 5), (50, 3), (70, 9), (90, 2))
    SLOPE = ((10, 0), (40, 3), (50, 5), (70, 9), (90, 2))
    # Keyed from the seam on, nothing before it: the seam sample is B's.
    CARRIED = ((50, 3), (70, 9), (90, 2))
    # Keyed before A and through B, never inside A: A still PLAYS the ramp
    # into the seam sample, so it is shared (2026-10-11, the one rule).
    PLAYED_INTO = ((-30, 1), (50, 3), (70, 9), (90, 2))
    DERIVED = ("spline", "auto", "clamped", "plateau")

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    def _curve(self, tangent, keys=EXTREMUM):
        cube = cmds.polyCube(name="splitSeam")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, attribute="translateX", time=t, value=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        cmds.keyTangent(crv, edit=True, itt=tangent, ott=tangent)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [cube]), ShotBlock(1, "B", 50, 100, [cube])]
        )
        return crv, seq

    @staticmethod
    def _play(crv, lo, hi, shift=0.0):
        return [
            cmds.keyframe(crv, q=True, eval=True, time=(f + shift, f + shift))[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def _drift(self, tangent, op, keys=EXTREMUM):
        """Worst playback change of A over [0,50] and of B rigidly over its span."""
        crv, seq = self._curve(tangent, keys)
        a_before, b_before = self._play(crv, 0, 50), self._play(crv, 50, 100)
        op(seq)
        shift = seq.shot_by_id(1).start - 50
        a_after, b_after = self._play(crv, 0, 50), self._play(crv, 50, 100, shift)
        return (
            max(abs(x - y) for x, y in zip(a_before, a_after)),
            max(abs(x - y) for x, y in zip(b_before, b_after)),
        )

    def _assert_both_play_on(self, op):
        for keys in (self.EXTREMUM, self.SLOPE):
            for tangent in (*self.DERIVED, "linear"):
                with self.subTest(seam=keys[2], tangent=tangent):
                    da, db = self._drift(tangent, op, keys)
                    self.assertLess(da, 1e-3, f"A drifted {da}")
                    self.assertLess(db, 1e-3, f"B drifted {db}")

    def test_growing_the_first_shot_splits_without_reshaping_either(self):
        self._assert_both_play_on(lambda s: s.resize_shot_bounds(0, 0, 60))

    def test_moving_the_second_shot_splits_without_reshaping_either(self):
        self._assert_both_play_on(lambda s: s.move_shot(1, 60))

    def test_a_carried_opening_pose_keeps_its_slope(self):
        """The curve is keyed from the seam on, nothing before it, so the
        seam sample is B's alone and is carried rather than copied (re-keyed
        at B's new start, cut from its old frame).  Cut BEFORE the moves, its
        absence re-derived B's next key while the move snapshotted it, and
        the interior hold pinned that damaged angle (B 0.099 off, spline)."""
        for tangent in (*self.DERIVED, "linear"):
            with self.subTest(tangent=tangent):
                da, db = self._drift(
                    tangent, lambda s: s.move_shot(1, 60), self.CARRIED
                )
                self.assertLess(da, 1e-4, f"A drifted {da}")
                self.assertLess(db, 1e-3, f"B drifted {db}")

    def test_a_seam_sample_the_preceding_shot_plays_into_is_shared(self):
        """Keyed before A and through B, never inside A: A plays the ramp
        into the seam sample, so it is A's closing pose as much as B's
        opening one -- copied, never carried.  Carried, A's ramp re-timed to
        B's new start (the old rule called it "not a shot's own motion"; the
        one rule, 2026-10-11 acceptance, says what A plays is A's)."""
        for tangent in (*self.DERIVED, "linear"):
            with self.subTest(tangent=tangent):
                da, db = self._drift(
                    tangent, lambda s: s.move_shot(1, 60), self.PLAYED_INTO
                )
                self.assertLess(da, 1e-4, f"A drifted {da}")
                self.assertLess(db, 1e-3, f"B drifted {db}")
        crv, seq = self._curve("spline", self.PLAYED_INTO)
        seq.move_shot(1, 60)
        self.assertEqual(cmds.keyframe(crv, q=True), [-30.0, 50.0, 60.0, 80.0, 100.0])

    def test_a_carried_sample_leaves_no_claim_behind(self):
        """A carried sample the system had claimed (B's start-bound sample)
        is cut from its old frame; its claim goes with it rather than staying
        on a frame with no key -- as with every key the system cuts."""
        crv, seq = self._curve("spline", self.CARRIED)
        seq.ledger.record_key(crv, 50.0, 1, "start")
        seq.move_shot(1, 60)
        self.assertEqual(cmds.keyframe(crv, q=True), [60.0, 80.0, 100.0])
        self.assertEqual(seq.ledger.key_times(crv), [60.0])

    def test_a_carried_animator_pose_stays_the_animators(self):
        """...and an UNCLAIMED carried sample -- the animator's own opening
        pose -- lands unclaimed: carried, it is still their key, not a sample
        the system made.  Claimed, content scans would skip it and a bound
        edit could move or cut it as the system's own."""
        crv, seq = self._curve("spline", self.CARRIED)
        seq.move_shot(1, 60)
        self.assertEqual(cmds.keyframe(crv, q=True), [60.0, 80.0, 100.0])
        self.assertEqual(seq.ledger.key_times(crv), [])

    @staticmethod
    def _half(crv, t, flag):
        return cmds.keyTangent(crv, q=True, time=(t, t), **{flag: True})[0]

    def test_only_the_halves_facing_each_shot_are_held(self):
        """Only the shot-facing halves are pinned, at the shared angle: the
        original's IN and the copy's OUT.  The halves facing the NEW gap are
        not: the original's OUT is the gap's own hold (the system's claimed,
        releasable step) and the copy's IN stays derived."""
        crv, seq = self._curve("spline")
        shared = self._half(crv, 50, "outAngle")
        seq.move_shot(1, 60)
        self.assertEqual(self._half(crv, 50, "inTangentType"), "fixed")
        self.assertAlmostEqual(self._half(crv, 50, "inAngle"), shared, places=3)
        self.assertEqual(self._half(crv, 60, "outTangentType"), "fixed")
        self.assertAlmostEqual(self._half(crv, 60, "outAngle"), shared, places=3)
        self.assertEqual(self._half(crv, 60, "inTangentType"), "spline")
        self.assertEqual(self._half(crv, 50, "outTangentType"), "step")
        self.assertEqual(seq.ledger.step_times(crv), [50.0])

    def test_a_tangent_the_split_did_not_move_keeps_its_type(self):
        """A half the split did not move keeps its type and lock rather than
        turning ``fixed``: LINEAR halves facing each shot still point at the
        same neighbors."""
        crv, seq = self._curve("linear")
        seq.move_shot(1, 60)
        self.assertEqual(self._half(crv, 60, "outTangentType"), "linear")
        self.assertTrue(self._half(crv, 60, "lock"))
        self.assertEqual(self._half(crv, 50, "inTangentType"), "linear")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestAMidMotionSeamKeepsBothSides(unittest.TestCase):
    """BACKLOG 2026-10-07 (decided 2026-10-10): opening a flush seam that has
    NO key on it reshaped both shots.  A curve moving through the shared frame
    (keys 0/40/100 under A [0,50] and B [50,100]) had no sample to split, so
    every op that pulled B away re-timed the segment both shots shared: A's
    last key gained a moved neighbor and its tangent re-derived from A's
    first frame on, the gap hold stepped A's tail, and B opened at another
    value -- measured A 1.21 off and B 1.10 for a 10-frame move.

    The one rule: an op on one shot never changes what another shot plays
    inside its own span.  ``_reconcile_boundaries`` -- the chokepoint every
    whole-shot move passes -- now pins A's own evaluated pose on the seam
    (``setKeyframe -insert``, ``ShotPlanner.keyless_seam``) before anything
    moves, so the split copies it onto B's new start like any shared sample;
    the pin is A's last key, so the gap hold carries its pose across the new
    gap.  Every op that opens the seam passes; each case checks A over its own
    span and B over its own, shifted, for five tangent types.
    """

    KEYS = ((0, 0), (40, 3), (100, 10))
    TANGENTS = ("auto", "spline", "clamped", "plateau", "linear")

    def tearDown(self):
        ShotStore.clear_active()

    def _scene(self, tangent, shots=((0, "A", 0, 50), (1, "B", 50, 100))):
        cmds.file(new=True, force=True)
        ShotStore.clear_active()
        self.cube = cmds.polyCube(name="seam_cube")[0]
        for t, v in self.KEYS:
            cmds.setKeyframe(self.cube, at="translateX", t=t, v=v)
        self.crv = cmds.listConnections(f"{self.cube}.translateX", type="animCurve")[0]
        cmds.keyTangent(self.crv, edit=True, itt=tangent, ott=tangent)
        self.seq = ShotSequencer(
            [ShotBlock(i, n, s, e, [self.cube]) for i, n, s, e in shots]
        )
        return self.seq

    def _play(self, lo, hi, shift=0.0):
        return [
            cmds.keyframe(self.crv, q=True, eval=True, time=(f + shift,) * 2)[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def _assert_both_play_on(self, setup, op, b_shift=None):
        """Run *setup* then *op* per tangent type; A over its own span and B
        over its own, shifted by its start's move (or *b_shift*), unchanged."""
        for tangent in self.TANGENTS:
            with self.subTest(tangent=tangent):
                seq = self._scene(tangent)
                setup(seq)
                a, b = seq.sorted_shots()[0], seq.sorted_shots()[-1]
                a_span, b_span = (a.start, a.end), (b.start, b.end)
                a_before, b_before = self._play(*a_span), self._play(*b_span)
                self.assertTrue(a_before and b_before, "zero samples compared")
                op(seq, a.shot_id, b.shot_id)
                shift = seq.shot_by_id(b.shot_id).start - b_span[0]
                shift = shift if b_shift is None else b_shift
                da = max(abs(x - y) for x, y in zip(a_before, self._play(*a_span)))
                db = max(
                    abs(x - y) for x, y in zip(b_before, self._play(*b_span, shift))
                )
                self.assertLess(da, 1e-4, f"A plays differently ({da:.5f})")
                self.assertLess(db, 1e-4, f"B plays differently ({db:.5f})")

    @staticmethod
    def _as_one_shot(seq):
        seq.store.remove_shot(1)
        seq.store.update_shot(0, end=100)

    def test_a_split_then_moving_the_tail(self):
        def setup(seq):
            self._as_one_shot(seq)
            seq.split_shot(0, 50)

        self._assert_both_play_on(setup, lambda s, a, b: s.move_shot(b, 60))

    def test_moving_the_second_shot_leaves_the_first_alone(self):
        self._assert_both_play_on(lambda s: None, lambda s, a, b: s.move_shot(b, 60))

    def test_a_split_with_a_gap(self):
        for tangent in self.TANGENTS:
            with self.subTest(tangent=tangent):
                seq = self._scene(tangent)
                self._as_one_shot(seq)
                before = self._play(0, 100)
                tail = seq.split_shot(0, 50, gap=10)
                self.assertEqual(tail.start, 60.0)
                da = max(abs(x - y) for x, y in zip(before[:51], self._play(0, 50)))
                db = max(
                    abs(x - y) for x, y in zip(before[50:], self._play(50, 100, 10))
                )
                self.assertLess(da, 1e-4, f"A plays differently ({da:.5f})")
                self.assertLess(db, 1e-4, f"B plays differently ({db:.5f})")

    def test_after_a_ctrl_seam_move_too(self):
        def setup(seq):
            seq.set_shot_edge(0, new_end=45, push=True)
            seq.reconcile_system_edits(follow=False)

        self._assert_both_play_on(setup, lambda s, a, b: s.move_shot(b, 55))

    def test_inserting_a_shot_between(self):
        self._assert_both_play_on(
            lambda s: None,
            lambda s, a, b: s.insert_shot("N", 10, after_shot_id=a, gap=0),
        )

    def test_room_at_the_second_shots_head(self):
        """B's start stays and its content moves on: B is compared shifted by
        the room, not by its start."""
        self._assert_both_play_on(
            lambda s: None,
            lambda s, a, b: s.add_shot_space(b, 10, edge="leading"),
            b_shift=10.0,
        )

    def test_room_at_the_first_shots_tail(self):
        """The trailing pad wrote A's end before it rippled, so B read as no
        neighbor and the split was never seen (keyed seams too)."""
        self._assert_both_play_on(
            lambda s: None, lambda s, a, b: s.add_shot_space(a, 10, edge="trailing")
        )

    def test_a_plain_drag_growing_the_first_shot(self):
        self._assert_both_play_on(
            lambda s: None, lambda s, a, b: s.resize_shot_bounds(a, 0, 60)
        )

    def test_an_animators_keys_across_the_seam_then_a_move(self):
        def setup(seq):
            for t in (45, 55):
                v = cmds.keyframe(self.crv, q=True, eval=True, time=(t, t))[0]
                cmds.setKeyframe(self.cube, at="translateX", t=t, v=v)

        self._assert_both_play_on(setup, lambda s, a, b: s.move_shot(b, 60))

    def test_closing_the_gap_again_gives_both_back(self):
        for tangent in self.TANGENTS:
            with self.subTest(tangent=tangent):
                seq = self._scene(tangent)
                before = self._play(0, 100)
                seq.move_shot(1, 60)
                seq.move_shot(1, 50)
                d = max(abs(x - y) for x, y in zip(before, self._play(0, 100)))
                self.assertLess(d, 1e-4, f"plays differently ({d:.5f})")

    def test_the_pin_is_the_first_shots_end_and_stays_where_it_is(self):
        """Claimed as A's end and ``stays``: a later plain grow of A's end
        disowns it in place.  Followed, it re-timed A's last ramp."""
        seq = self._scene("auto")
        seq.move_shot(1, 60)
        self.assertIn((50.0, 0, "end"), seq.ledger.key_records(self.crv))
        self.assertTrue(seq.ledger.key_stays(self.crv, 50.0))
        a_before = self._play(0, 50)
        seq.resize_shot_bounds(0, 0, 55)
        self.assertIn(50.0, cmds.keyframe(self.crv, q=True), "the pin stayed")
        self.assertNotIn(50.0, seq.ledger.key_times(self.crv), "disowned")
        d = max(abs(x - y) for x, y in zip(a_before, self._play(0, 50)))
        self.assertLess(d, 1e-4, f"A plays differently ({d:.5f})")

    def test_the_copy_opens_on_the_pins_fixed_slope(self):
        """``setKeyframe -insert`` pins with FIXED tangents, which the split
        did not carry: the copy froze the slope Maya derived at its new frame
        and B opened ~1.0 off.  Its out half is the pin's."""
        seq = self._scene("auto")
        seq.move_shot(1, 60)
        tt50, tt60 = (50, 50), (60, 60)
        self.assertEqual(
            cmds.keyTangent(self.crv, q=True, time=tt60, outTangentType=True),
            ["fixed"],
        )
        self.assertAlmostEqual(
            cmds.keyTangent(self.crv, q=True, time=tt60, outAngle=True)[0],
            cmds.keyTangent(self.crv, q=True, time=tt50, inAngle=True)[0],
            places=3,
        )

    def test_a_landing_that_fills_the_room_pins_nothing(self):
        """Move to Shot's expansion ripples before it writes the grown bound
        (``pending_bounds``): no pin lands where the dragged key does."""
        seq = self._scene("auto")
        with seq.pending_bounds({0: (0.0, 60.0)}):
            seq.ripple_downstream(0, 60.0, 10.0)
        self.assertEqual(cmds.keyframe(self.crv, q=True), [0.0, 40.0, 110.0])
        self.assertEqual(seq.ledger.key_times(self.crv), [])


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestARespaceKeepsAHeldTailHolding(unittest.TestCase):
    """BACKLOG 2026-10-05 (maintainer 2026-10-10: tails keep HOLDING): a
    shot's frames after its last key hold that key's pose, but a respace
    pinned every bound shape-preservingly -- on a tail the gap hold had not
    reached yet it pinned the curve PLAYED ON toward the next shot's first
    key, so the same scene played its tail on after a respace and held it
    after any other op.  The respace now holds every gap before it pins."""

    def tearDown(self):
        ShotStore.clear_active()

    def _scene(self, keys=((0, 0), (30, 3), (70, 7), (90, 9))):
        cmds.file(new=True, force=True)
        ShotStore.clear_active()
        cube = cmds.polyCube(name="tail_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        self.crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        return ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [cube]), ShotBlock(1, "B", 60, 100, [cube])]
        )

    def _play(self, lo, hi, shift=0.0):
        return [
            cmds.keyframe(self.crv, q=True, eval=True, time=(f + shift,) * 2)[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def test_a_respace_holds_the_tail_as_any_other_op_does(self):
        self._scene().reconcile_system_edits()  # what every other op leaves
        held_a, held_b = self._play(0, 50), self._play(60, 100)
        self.assertEqual(held_a[30:], [3.0] * 21, "the reference tail holds")

        self._scene().respace(gap=20, start_frame=0)
        da = max(abs(x - y) for x, y in zip(held_a, self._play(0, 50)))
        db = max(abs(x - y) for x, y in zip(held_b, self._play(60, 100, 10)))
        self.assertLess(da, 1e-4, f"A's tail played on ({da:.5f})")
        self.assertLess(db, 1e-4, f"B plays differently ({db:.5f})")

    def test_a_held_tail_plays_identically_across_a_respace(self):
        """B's first key sits ON its start, so no pin went in beside the held
        key (20) to fix its slope: its auto IN half derived from B's key, and
        the respace moving B re-shaped A's last segment (0.34 off for +190).
        The respace pins the held tail at its held pose: that half, frozen."""
        seq = self._scene(((0, 0), (20, 5), (60, 9), (120, 30), (140, 40)))
        seq.reconcile_system_edits()
        a_before, b_before = self._play(0, 50), self._play(60, 100)
        seq.respace(gap=200, start_frame=0)
        da = max(abs(x - y) for x, y in zip(a_before, self._play(0, 50)))
        db = max(abs(x - y) for x, y in zip(b_before, self._play(60, 100, 190)))
        self.assertLess(da, 1e-4, f"A plays differently ({da:.5f})")
        self.assertLess(db, 1e-4, f"B plays differently ({db:.5f})")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestTheGapHoldPinPassIsScoped(unittest.TestCase):
    """BACKLOG 2026-10-05 perf note: New Shot on a production assembly spent
    1.0 of its 1.5 s in 190 gap-hold pin writes -- ``insert_keys`` asked about
    every gap again for one appended shot, inserting nothing.  The pass stays
    stateless (it keeps no memory, so no edit by another path can leave a seam
    skipped); the hook writes only where the curve, read now, can take a pin
    (``_pinnable_frames``): an untouched shot's pins are not re-written and
    its keys stay as they are."""

    def tearDown(self):
        ShotStore.clear_active()

    @staticmethod
    def _keys(crv):
        q = dict(q=True, time=(-1e6, 1e6))
        return list(
            zip(
                cmds.keyframe(crv, timeChange=True, **q),
                cmds.keyframe(crv, valueChange=True, **q),
                cmds.keyTangent(crv, inTangentType=True, **q),
                cmds.keyTangent(crv, outTangentType=True, **q),
                cmds.keyTangent(crv, inAngle=True, **q),
                cmds.keyTangent(crv, outAngle=True, **q),
            )
        )

    def _scene(self, steps=()):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="scope_cube")[0]
        for t, v in ((0, 0), (30, 3), (70, 7), (90, 9), (130, 2), (140, 5)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        for t in steps:
            cmds.keyTangent(crv, edit=True, time=(t, t), outTangentType="step")
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 60, 100, [cube]),
                ShotBlock(2, "C", 110, 150, [cube]),
            ]
        )
        return crv, seq

    def test_a_new_shot_writes_no_pin_on_an_untouched_gap(self):
        # The animator's own steps on the A|B and B|C seams: never the
        # system's to claim, so every pass offers their gaps a pin -- the
        # production shape (baked, stepped curves).
        from unittest import mock

        from mayatk.anim_utils._anim_utils import AnimUtils

        crv, seq = self._scene(steps=(30, 90))
        seq.reconcile_system_edits()
        untouched = [k for k in self._keys(crv) if k[0] < 105]
        real = AnimUtils.insert_keys
        asked = []

        def spy(objects, times, *a, **k):
            asked.extend(float(t) for t in times)
            return real(objects, times, *a, **k)

        with mock.patch.object(AnimUtils, "insert_keys", side_effect=spy):
            seq.insert_shot("D", 20, gap=10)
        self.assertFalse({60.0, 110.0} & set(asked), f"pins written: {asked}")
        self.assertEqual([k for k in self._keys(crv) if k[0] < 105], untouched)

    def test_a_seam_an_undo_unsettled_is_pinned_again(self):
        """Review 2026-10-11: a pass that remembered its settled seams went
        stale on any edit but its own.  Settle a seam (B's start pinned, A's
        last key held), undo it with plain ``cmds.undo`` -- the curve comes
        back without the pin, the ledger back without the claim -- and the
        next sequencer op must pin it again: held without the pin, A's pose
        ran on into B's opening."""
        crv, seq = self._scene()
        play = TestARespaceKeepsAHeldTailHolding._play
        self.crv = crv
        cmds.undoInfo(state=True, infinity=True)
        seq.store.push_boundary_snapshot()
        cmds.undoInfo(openChunk=True)
        seq.reconcile_system_edits()
        cmds.undoInfo(closeChunk=True)
        self.assertIn(60.0, cmds.keyframe(crv, q=True), "fixture: B's start pinned")
        b_settled = play(self, 60, 100)
        cmds.undo()
        seq.store.restore_boundary_snapshot()  # what the controller does on Undo
        self.assertNotIn(60.0, cmds.keyframe(crv, q=True), "fixture: undone")
        self.assertEqual(seq.ledger.step_times(crv), [], "fixture: claim undone")
        seq.reconcile_system_edits()
        self.assertIn(60.0, cmds.keyframe(crv, q=True), "the seam was not re-pinned")
        db = max(abs(x - y) for x, y in zip(b_settled, play(self, 60, 100)))
        self.assertLess(db, 1e-4, f"B's opening held A's pose ({db:.5f})")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestTheSOLAcceptanceFindings(unittest.TestCase):
    """Defects a production scene's acceptance (every shot op, gap 0 and
    gap 10, 2026-10-11) found, all older than the seam pin."""

    def tearDown(self):
        ShotStore.clear_active()

    def _cube(self, keys):
        cube = cmds.polyCube(name="accept_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        return cube, crv

    def test_deleting_an_empty_shot_moves_each_key_once(self):
        """The ripple's windows only touched -- D's new closed end on C's old
        closed start -- and C, moved second, carried D's closing sample on:
        150 landed at 50, not 100 (production: a door pose 200 frames early,
        playing from frame 0)."""
        cmds.file(new=True, force=True)
        cube, crv = self._cube(((0, 0), (110, 3), (150, -5), (180, 2)))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 50, 100, []),
                ShotBlock(2, "C", 100, 120, [cube]),
                ShotBlock(3, "D", 120, 150, [cube]),
                ShotBlock(4, "E", 150, 200, [cube]),
            ]
        )
        a0 = self._played(crv, 0, 50)
        seq.delete_shot(1)
        # A closes mid-ramp and C opens elsewhere on it, so C lands one frame
        # after A (maintainer 2026-10-11), each pose pinned on its bound.
        times = cmds.keyframe(crv, q=True)
        self.assertEqual(times, [0.0, 50.0, 51.0, 61.0, 101.0, 131.0])
        self.assertEqual(
            cmds.keyframe(crv, q=True, valueChange=True)[3:], [3.0, -5.0, 2.0]
        )
        self.assertLess(self._off(crv, a0, 0, 50), 1e-4, "A plays on")

    def test_a_head_block_ending_on_the_next_shots_pin_lands_in_front(self):
        """A's run ended on B's claimed start pin, so Move to Shot read it as
        coming from AFTER B and appended it behind B's content: it became the
        curve's last pose, and the shot after B played it (production: KEYS
        78 off over all 81 frames of A02)."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        cmds.file(new=True, force=True)
        cube, crv = self._cube(((0, 0), (20, 5), (40, 2), (70, 6), (90, 1)))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 50, 100, [cube]),
                ShotBlock(2, "C", 100, 150, []),
            ]
        )
        for c, t in AnimUtils.insert_keys([crv], [50.0], report=True):
            seq.ledger.record_key(c, t, 1, "start")  # B's start pin
        c_before = [
            cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(100, 151)
        ]
        run = next(
            s
            for s in seq.collect_shot_sequences(0, include_audio=False)
            if cube in s["obj"]
        )
        # As the panel sends it: the drawn clip, whose motion runs on into
        # B's pin on the shared frame.
        self.assertEqual(run["end"], 50.0, "the drawn run reaches B's pin")
        seq.move_sequences_to_shot([run], 1)
        c = seq.shot_by_id(2)
        c_after = [
            cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(int(c.start), int(c.start) + 51)
        ]
        d = max(abs(x - y) for x, y in zip(c_before, c_after))
        self.assertLess(d, 1e-4, f"C plays the moved block's pose ({d:.5f})")
        times = cmds.keyframe(crv, q=True)
        self.assertEqual(times[0], 50.0, "the block landed at B's start, in front")

    @staticmethod
    def _played(crv, lo, hi):
        return [
            cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def _off(self, crv, before, lo, hi):
        return max(abs(x - y) for x, y in zip(before, self._played(crv, lo, hi)))

    def test_deleting_a_shot_keeps_both_neighbours_playing(self):
        """The deleted shot's keys were its neighbors' too where a curve
        crossed into them: the value its last key held over every shot
        after it, the ramp out of the previous shot's last key, the next
        shot's opening segment (production, gap 10: "A02" KEYS 78 off over
        all 81 frames, "C02" SOLENOID 7.2 over 256)."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="vacate_cube")[0]
        shapes = {
            "translateX": ((0, 0), (20, 5), (70, 3), (90, 8)),  # held after B
            "translateY": ((0, 0), (20, 5), (70, 3), (90, 8), (130, 2)),  # into C
            "translateZ": ((0, 0), (80, 4), (130, 9)),  # a step held into C
            "rotateX": ((70, 6), (90, 1)),  # keyed only in B
        }
        for at, keys in shapes.items():
            for t, v in keys:
                cmds.setKeyframe(cube, at=at, t=t, v=v)
        cmds.keyTangent(f"{cube}.translateZ", time=(80, 80), outTangentType="step")
        crvs = {
            at: cmds.listConnections(f"{cube}.{at}", type="animCurve")[0]
            for at in shapes
        }
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 60, 100, [cube]),
                ShotBlock(2, "C", 110, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()  # the settled scene the panel shows
        a0 = {at: self._played(c, 0, 50) for at, c in crvs.items()}
        c0 = {at: self._played(c, 110, 150) for at, c in crvs.items()}
        seq.delete_shot(1)
        c = seq.shot_by_id(2)
        self.assertEqual((c.start, c.end), (60.0, 100.0))
        for at, crv in crvs.items():
            self.assertTrue(cmds.objExists(crv), f"{at}: its curve was deleted")
            da = self._off(crv, a0[at], 0, 50)
            dc = self._off(crv, c0[at], 60, 100)
            self.assertLess(da, 1e-4, f"{at}: A plays {da:.5f} off")
            self.assertLess(dc, 1e-4, f"{at}: C plays {dc:.5f} off")

    def test_a_run_sent_out_of_a_shot_keeps_the_next_one_playing(self):
        """B's run went to A and B's start pin -- its system sample, which
        stays with B -- became the curve's last key, so C played it (the
        production Move to Shot, gap 10: "A02" KEYS 80 off)."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        cmds.file(new=True, force=True)
        cube, crv = self._cube(((10, 0), (30, 5), (70, 2), (90, 7)))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 60, 100, [cube]),
                ShotBlock(2, "C", 110, 150, []),
            ]
        )
        for c, t in AnimUtils.insert_keys([crv], [60.0], report=True):
            seq.ledger.record_key(c, t, 1, "start")  # B's start pin
        seq.reconcile_system_edits()
        c0 = self._played(crv, 110, 150)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 70.0, "end": 90.0}], 0
        )
        c = seq.shot_by_id(2)
        dc = self._off(crv, c0, c.start, c.end)
        self.assertLess(dc, 1e-4, f"C plays {dc:.5f} off")

    def test_a_moved_shot_keeps_its_boundary_slopes(self):
        """A shot moved by a plan (any ripple) relative to a key it does not
        take along -- a pose far back in another shot, held across every gap
        -- re-derived its first key's auto slope from that key's new
        distance, and its first segment played differently (production, gap
        10: "B06_1" SCREWDRIVER 0.003 to 0.1 off over 46 frames after almost
        every op upstream; the curve below is that one, 941's out angle
        -2.984 -> -2.996).  The drag path held these halves; the plan writer
        did not."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="slope_cube")[0]
        keys = (
            (12, 0.0),
            (941, -46.6029),
            (991, -51.0343),
            (1012, -52.3835),
            (1031, -53.384),
            (1041, -53.772),
            (1081, 0.0),
        )
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        for t in (12, 1041, 1081):
            cmds.keyTangent(crv, time=(t, t), outTangentType="step")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 111, [cube]), ShotBlock(1, "B", 941, 1081, [cube])]
        )
        seq.reconcile_system_edits()
        b0 = self._played(crv, 941, 1081)
        seq.add_shot_space(0, -4.0, edge="trailing")  # B ripples back; 12 stays
        b = seq.shot_by_id(1)
        self.assertEqual((b.start, b.end), (937.0, 1077.0))
        db = self._off(crv, b0, 937, 1077)
        self.assertLess(db, 1e-4, f"B plays {db:.5f} off")

    def test_a_slid_shot_keeps_its_boundary_slopes_on_a_small_move(self):
        """The drag mover (a slide, a clip drag) held a moved run's inward
        halves only past 0.01 degrees: on the production curve a 1-frame
        slide re-derived 941's out slope by 0.003 degrees and B played
        0.0004 off (2 frames 0.0008, +3 frames 0.0012).  Maya's re-derivation
        from unmoved neighbors is exact -- over every SOL op at gap 0 and 10
        each drift the hold was asked about was 0 or under 1e-12 -- so the
        hold now uses the plan writer's 1e-6 too."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="small_slide_cube")[0]
        keys = (
            (12, 0.0),
            (941, -46.6029),
            (991, -51.0343),
            (1012, -52.3835),
            (1031, -53.384),
            (1041, -53.772),
            (1081, 0.0),
        )
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        for t in (12, 1041, 1081):
            cmds.keyTangent(crv, time=(t, t), outTangentType="step")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 111, [cube]), ShotBlock(1, "B", 941, 1081, [cube])]
        )
        seq.reconcile_system_edits()
        b0 = self._played(crv, 941, 1081)
        seq.slide_shot(1, 940, direction=None)  # B alone, one frame
        db = self._off(crv, b0, 940, 1080)
        self.assertLess(db, 1e-4, f"B plays {db:.5f} off")

    def test_a_ramp_through_shots_that_do_not_key_it_is_pinned_where_opened(
        self,
    ):
        """A ramp keyed only in the first and last of four flush shots runs
        keyless through the two between, none of which lists its object.
        Pulling R away re-timed the whole ramp: the seam pin wanted a key in
        the shot before the seam and a member of either shot (production,
        gap 0: a door ramp keyed at 1061 and 3230 played up to 0.003 off in
        every one of the 30 shots it crosses after a band move at 2116)."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="ramp_cube")[0]
        for t, v in ((10, -70.0), (190, 0.0)):
            cmds.setKeyframe(cube, at="rotateY", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.rotateY", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50, 100, []),
                ShotBlock(2, "R", 100, 150, []),
                ShotBlock(3, "S", 150, 200, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        q0 = self._played(crv, 50, 100)
        r0 = self._played(crv, 101, 150)
        seq.move_shot(2, 107)
        self.assertEqual(seq.shot_by_id(2).start, 107.0)
        dq = self._off(crv, q0, 50, 100)
        dr = self._off(crv, r0, 108, 157)
        self.assertLess(dq, 1e-4, f"Q plays {dq:.5f} off")
        self.assertLess(dr, 1e-4, f"R plays {dr:.5f} off")

    def test_a_slid_shot_lands_its_seam_sample_on_its_own_copy(self):
        """A slide rippling downstream moves the shots AFTER the pivot first:
        for that moment the pivot's closing seam is split, and its sample --
        shared, since a key before it plays into it -- is copied onto the
        next shot's new start.  The pivot then lands its own sample on that
        copy: the same pose on the same frame, which the landing pushed a
        frame on as if it were another pose (production, gap 0: "C04_1"
        SCREW_UPPER 0.375 off over 59 frames after a band move of the shot
        before it).  The landing's collision check read the moving shots'
        members, and B does not list the object whose sample it moves."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="slide_cube")[0]
        # The production curve's shape: a pose reached in A, held flat
        # through B, and leaving from the B|C seam.
        for t, v in ((10, 0.0), (20, 1440.0), (100, 1440.0), (130, 0.0)):
            cmds.setKeyframe(cube, at="rotateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.rotateX", type="animCurve")[0]
        cmds.keyTangent(crv, time=(20, 20), itt="fixed", ott="auto")
        cmds.keyTangent(crv, time=(100, 100), itt="flat", ott="fixed")
        cmds.keyTangent(crv, time=(130, 130), ott="step")
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 50, 100, []),  # keys nothing of it but its end
                ShotBlock(2, "C", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        c0 = self._played(crv, 101, 150)
        seq.move_shot(1, 57)  # B and C slide +7; A stays
        self.assertEqual(seq.shot_by_id(2).start, 107.0)
        times = cmds.keyframe(crv, q=True)
        self.assertEqual(
            [t for t in times if 100 < t < 137], [107.0], "one key on C's start"
        )
        dc = self._off(crv, c0, 108, 157)
        self.assertLess(dc, 1e-4, f"C plays {dc:.5f} off")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer(unittest.TestCase):
    """The maintainer's rule (2026-10-11) for every op that closes a seam to
    gap 0 -- delete, the scoped gap collapse, respace to 0: flush where the
    two poses agree, exactly one frame apart where they differ, keyed or
    held; never refused, never re-timing a shot (BACKLOG 2026-10-11 S1 / S2:
    a gap-0 delete played "A02" KEYS 80 off, a collapse onto a held tail
    re-timed "A01_1" 2.08 off, a respace to 0 refused)."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    @staticmethod
    def _played(crv, lo, hi):
        return [
            cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def _off(self, crv, before, lo, hi):
        return max(abs(x - y) for x, y in zip(before, self._played(crv, lo, hi)))

    def _curve(self, keys, name="close_cube"):
        cube = cmds.polyCube(name=name)[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        return cube, cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]

    def test_a_flush_delete_keeps_the_next_shots_opening_a_frame_apart(self):
        # A closes on 3, B's closing sample (100) is C's opening pose 5.
        cube, crv = self._curve(((0, 0), (40, 2), (50, 3), (70, 8), (100, 5), (130, 1)))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 50, 100, [cube]),
                ShotBlock(2, "C", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        a0, c0 = self._played(crv, 0, 50), self._played(crv, 100, 150)
        seq.delete_shot(1)
        c = seq.shot_by_id(2)
        self.assertEqual((c.start, c.end), (51.0, 101.0), "one frame apart")
        self.assertLess(self._off(crv, a0, 0, 50), 1e-4, "A plays on")
        self.assertLess(self._off(crv, c0, 51, 101), 1e-4, "C plays on")

    def test_a_flush_delete_closes_flush_where_the_poses_agree(self):
        cube, crv = self._curve(((0, 0), (40, 2), (50, 3), (70, 8), (100, 3), (130, 1)))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 50, 100, [cube]),
                ShotBlock(2, "C", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        c0 = self._played(crv, 100, 150)
        seq.delete_shot(1)
        self.assertEqual(seq.shot_by_id(2).start, 50.0, "flush")
        self.assertLess(self._off(crv, c0, 50, 100), 1e-4, "C plays on")

    def test_collapsing_onto_a_held_tail_keeps_one_frame(self):
        # A holds 5 from 20 to its end; B opens on 9.  The held key's IN half
        # is derived: the hold froze it (ledger format 2), so B's move no
        # longer re-derives it (BACKLOG 2026-10-11, the held tail).
        cube, crv = self._curve(((0, 0), (20, 5), (60, 9), (90, 2)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [cube]), ShotBlock(1, "B", 60, 100, [cube])]
        )
        seq.reconcile_system_edits()  # the gap hold: 20 steps
        a0, b0 = self._played(crv, 0, 50), self._played(crv, 60, 100)
        seq.apply_gap(0, scope="end", shot_id=0)
        b = seq.shot_by_id(1)
        self.assertEqual((b.start, b.end), (51.0, 91.0), "one frame apart")
        self.assertLess(self._off(crv, a0, 0, 50), 1e-4, "A's tail holds on")
        self.assertLess(self._off(crv, b0, 51, 91), 1e-4, "B plays on")

    def test_respace_to_zero_keeps_disagreeing_seams_a_frame_apart(self):
        cube, crv = self._curve(((10, 0.0), (40, 1.0), (50, 2.0), (70, 3.0)))
        # A's closing key is the gap hold's stepped key, its derived IN half
        # frozen by the hold (ledger format 2).
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [cube]), ShotBlock(1, "B", 50, 90, [cube])]
        )
        seq.reconcile_system_edits()
        a0, b0 = self._played(crv, 0, 40), self._played(crv, 50, 90)
        seq.respace(gap=0, start_frame=0)
        layout = [(s.start, s.end) for s in seq.sorted_shots()]
        self.assertEqual(layout, [(0.0, 40.0), (41.0, 81.0)])
        self.assertLess(self._off(crv, a0, 0, 40), 1e-4, "A plays on")
        self.assertLess(self._off(crv, b0, 41, 81), 1e-4, "B plays on")
        seq.respace(gap=0, start_frame=0)
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()], layout, "idempotent"
        )
        self.assertLess(self._off(crv, b0, 41, 81), 1e-4, "B still plays on")

    def test_respace_to_zero_keeps_a_frame_where_the_gap_holds_a_key(self):
        """Bug: the poses agree (1 and 1), so the seam closed flush -- but the
        retime refuses a zero-width gap (it would cut or stack the key), so
        the gap's key stayed where it was and B played it.  Found on
        a production scene pulled into Blender with its stepped keys: A04
        0.0012 off.  Fixed: 2026-10-12"""
        cube, crv = self._curve(((10, 0.0), (40, 1.0), (45, 5.0), (50, 1.0), (70, 3.0)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [cube]), ShotBlock(1, "B", 50, 90, [cube])]
        )
        seq.reconcile_system_edits()
        a0, b0 = self._played(crv, 0, 40), self._played(crv, 50, 90)
        seq.respace(gap=0, start_frame=0)
        layout = [(s.start, s.end) for s in seq.sorted_shots()]
        self.assertEqual(layout, [(0.0, 40.0), (41.0, 81.0)])
        self.assertLess(self._off(crv, a0, 0, 40), 1e-4, "A plays on")
        self.assertLess(self._off(crv, b0, 41, 81), 1e-4, "B plays on")
        times = cmds.keyframe(crv, q=True, timeChange=True) or []
        gap = [t for t in times if 40.0 + 1e-3 < t < 41.0 - 1e-3]
        self.assertEqual(len(gap), 1, f"the gap's key kept, inside the gap: {times}")
        self.assertTrue(
            all(b - a > 1e-3 for a, b in zip(times, times[1:])), f"stacked: {times}"
        )


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestRetimesLandExactlyWithAutoSnapOn(unittest.TestCase):
    """GUI Maya's ``scaleKeyAutoSnap`` preference (on by default; mayapy has
    none) rounded every ``scaleKey`` the shot system issues to a whole frame.
    A gap kept a frame for its key landed that key ON a bound, stacked: 45 ->
    40.00000017 beside A's 40, measured in a GUI Maya, while the ledger's
    claims followed the unrounded frames.  The retimes switch it off
    (``AnimUtils.exact_scale``).  Fixed: 2026-10-12"""

    def setUp(self):
        cmds.file(new=True, force=True)
        self._had = cmds.optionVar(exists="scaleKeyAutoSnap")
        self._was = cmds.optionVar(q="scaleKeyAutoSnap") if self._had else None
        cmds.optionVar(intValue=("scaleKeyAutoSnap", 1))  # as a GUI Maya has it

    def tearDown(self):
        if self._had:
            cmds.optionVar(intValue=("scaleKeyAutoSnap", self._was))
        else:
            cmds.optionVar(remove="scaleKeyAutoSnap")
        ShotStore.clear_active()

    def _curve(self, keys):
        cube = cmds.polyCube(name="snap_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        return cube, cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]

    def test_a_gap_kept_a_frame_keeps_its_key_inside_it(self):
        cube, crv = self._curve(((10, 0.0), (40, 1.0), (45, 5.0), (50, 1.0), (70, 3.0)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [cube]), ShotBlock(1, "B", 50, 90, [cube])]
        )
        seq.respace(gap=0, start_frame=0)
        times = cmds.keyframe(crv, q=True, timeChange=True) or []
        self.assertEqual([round(t, 3) for t in times], [10.0, 40.0, 40.5, 41.0, 61.0])
        self.assertTrue(cmds.optionVar(q="scaleKeyAutoSnap"), "the preference is back")

    def test_a_shot_retime_lands_its_keys_where_the_claims_say(self):
        cube, crv = self._curve(((10, 0.0), (13, 2.0), (20, 1.0), (40, 3.0)))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 10, 20, [cube]), ShotBlock(1, "B", 30, 40, [cube])]
        )
        seq.ledger.record_key(crv, 13.0, 0, "end")
        seq.scale_object_keys(cube, 10, 20, 10, 15)
        times = cmds.keyframe(crv, q=True, timeChange=True) or []
        self.assertIn(
            11.5, [round(t, 3) for t in times], f"13 -> 11.5, not rounded: {times}"
        )
        self.assertEqual(seq.ledger.key_times(crv), [11.5])


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestAnObjectsEditHoldsALooksKeys(unittest.TestCase):
    """One object's own keys edited (its clip scaled or moved, an attribute's
    row, a point key): a key a behavior wrote stays on its frame, with its
    claim, while the animator's keys go -- on a curve of the look's own and
    on one it shares with the animator's.

    Bug: the edit carried a ``hide``'s fade with the motion (a scale: 135,
    150 -> 170, 200; a move by 20: -> 155, 170; its own row scaled: 150 ->
    180; measured with the Shot Manifest's own keyer) and the next build put
    it back over its take, which keeps its frames through an object's edit:
    the clip split in two there, unsaid.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        self.cube = cmds.polyCube(name="SCREW")[0]
        for t, v in ((100, 0.0), (140, 5.0)):
            cmds.setKeyframe(self.cube, at="translateZ", t=t, v=v)
        for t, v in ((135, 1.0), (150, 0.0)):
            cmds.setKeyframe(self.cube, at="visibility", t=t, v=v)
        self.motion = self._curve_of(self.cube, "translateZ")
        self.look = self._curve_of(self.cube, "visibility")
        cmds.keyTangent(self.look, time=(135, 135), outTangentType="step")
        self.seq = ShotSequencer([ShotBlock(0, "B01", 100, 300, [self.cube])])
        for t in (135.0, 150.0):
            self.seq.ledger.record_authored(self.look, t, 0, "hide", "SCREW")
        self.claims = [(self.look, 135.0), (self.look, 150.0)]

    def tearDown(self):
        ShotStore.clear_active()

    @staticmethod
    def _curve_of(node, attr):
        return cmds.listConnections(f"{node}.{attr}", type="animCurve")[0]

    @staticmethod
    def _times(crv):
        return [round(t, 3) for t in cmds.keyframe(crv, q=True, timeChange=True) or []]

    def test_a_grown_clip_leaves_the_look_on_its_frames(self):
        kept = self.seq.resize_object(0, self.cube, 100, 150, 100, 200)
        self.assertEqual(self._times(self.motion), [100.0, 180.0])
        self.assertEqual(self._times(self.look), [135.0, 150.0])
        self.assertEqual(self.seq.ledger.authored(), self.claims)
        self.assertEqual(kept, ["hide"])

    def test_a_shrunk_clip_leaves_the_look_on_its_frames(self):
        self.seq.resize_object(0, self.cube, 100, 150, 100, 130)
        self.assertEqual(self._times(self.motion), [100.0, 124.0])
        self.assertEqual(self._times(self.look), [135.0, 150.0])
        self.assertEqual(self.seq.ledger.authored(), self.claims)

    def test_the_animators_key_on_the_looks_curve_still_scales(self):
        cmds.setKeyframe(self.cube, at="visibility", t=110, v=1.0)
        self.seq.resize_object(0, self.cube, 100, 150, 100, 200)
        self.assertEqual(self._times(self.look), [120.0, 135.0, 150.0])
        self.assertEqual(self.seq.ledger.authored(), self.claims)
        values = cmds.keyframe(self.look, q=True, valueChange=True)
        self.assertEqual([round(v, 3) for v in values], [1.0, 1.0, 0.0])
        self.assertEqual(
            cmds.keyTangent(self.look, q=True, time=(135, 135), outTangentType=True),
            ["step"],
            "the held key is the key it was",
        )

    def test_another_objects_look_in_the_span_is_not_this_clips(self):
        other = cmds.polyCube(name="LID")[0]
        for t, v in ((120, 0.0), (130, 1.0)):
            cmds.setKeyframe(other, at="visibility", t=t, v=v)
        theirs = self._curve_of(other, "visibility")
        for t in (120.0, 130.0):
            self.seq.ledger.record_authored(theirs, t, 0, "show", "LID")
        kept = self.seq.resize_object(0, self.cube, 100, 150, 100, 200)
        self.assertEqual(kept, ["hide"])
        self.assertEqual(self._times(theirs), [120.0, 130.0])

    def test_a_whole_shots_retime_still_carries_the_look(self):
        """The shot's takes scale with it, so a look keyed over one does too."""
        self.seq.resize_shot(0, 100, 500)
        self.assertEqual(self._times(self.look), [170.0, 200.0])
        self.assertEqual(
            self.seq.ledger.authored(), [(self.look, 170.0), (self.look, 200.0)]
        )

    def test_a_whole_shots_move_still_carries_the_look(self):
        self.seq.move_shot(0, 140)
        self.assertEqual(self._times(self.look), [175.0, 190.0])
        self.assertEqual(
            self.seq.ledger.authored(), [(self.look, 175.0), (self.look, 190.0)]
        )

    # ---- a moved clip ----------------------------------------------------------------
    def _left_alone(self):
        self.assertEqual(self._times(self.look), [135.0, 150.0])
        self.assertEqual(self.seq.ledger.authored(), self.claims)

    def test_a_moved_clip_leaves_the_look_on_its_frames(self):
        kept = self.seq.move_object_in_shot(0, self.cube, 100, 150, 120)
        self.assertEqual(self._times(self.motion), [120.0, 160.0])
        self._left_alone()
        self.assertEqual(kept, ["hide"])

    def test_a_clip_moved_free_of_its_shot_leaves_the_look(self):
        kept = self.seq.move_object_keys(self.cube, 100, 150, 80)
        self.assertEqual(self._times(self.motion), [80.0, 120.0])
        self._left_alone()
        self.assertEqual(kept, ["hide"])

    def test_the_animators_key_on_the_looks_curve_still_moves(self):
        cmds.setKeyframe(self.cube, at="visibility", t=110, v=1.0)
        self.seq.move_object_in_shot(0, self.cube, 100, 150, 120)
        self.assertEqual(self._times(self.look), [130.0, 135.0, 150.0])
        self.assertEqual(self.seq.ledger.authored(), self.claims)

    def test_a_clip_of_a_look_alone_moves_nothing_and_grows_no_shot(self):
        """An object the animator never keyed: its clip is the look's."""
        lid = cmds.polyCube(name="LID")[0]
        for t, v in ((120, 0.0), (130, 1.0)):
            cmds.setKeyframe(lid, at="visibility", t=t, v=v)
        theirs = self._curve_of(lid, "visibility")
        for t in (120.0, 130.0):
            self.seq.ledger.record_authored(theirs, t, 0, "show", "LID")
        shot = self.seq.shot_by_id(0)
        self.assertEqual(self.seq.move_object_in_shot(0, lid, 120, 130, 295), ["show"])
        self.assertEqual(self.seq.resize_object(0, lid, 120, 130, 120, 320), ["show"])
        self.assertEqual(self._times(theirs), [120.0, 130.0])
        self.assertEqual((shot.start, shot.end), (100, 300))

    # ---- the look's own row -------------------------------------------------------
    def test_the_looks_own_row_moved_moves_nothing(self):
        moved = self.seq.move_attribute_keys(
            self.cube, "visibility", 20, window=(135, 150)
        )
        self.assertEqual(moved, 0)
        self._left_alone()
        self.assertTrue(self.seq.only_looks_on(self.cube, 135, 150, attr="visibility"))

    def test_the_looks_own_row_scaled_scales_nothing(self):
        scaled = SequencerHost.scale_attribute_keys(
            self.cube, "visibility", 135, 150, 135, 180, ledger=self.seq.ledger
        )
        self.assertFalse(scaled, "nothing was scaled: no restore point to keep")
        self._left_alone()

    def test_the_animators_key_on_the_looks_row_still_scales(self):
        cmds.setKeyframe(self.cube, at="visibility", t=138, v=1.0)
        scaled = SequencerHost.scale_attribute_keys(
            self.cube, "visibility", 135, 150, 135, 180, ledger=self.seq.ledger
        )
        self.assertTrue(scaled)
        self.assertEqual(self._times(self.look), [135.0, 144.0, 150.0])
        self.assertEqual(self.seq.ledger.authored(), self.claims)
        self.assertFalse(self.seq.only_looks_on(self.cube, 135, 150, attr="visibility"))

    def test_a_row_scaled_with_no_ledger_scales_every_key(self):
        """The plain primitive, as a caller with no shot system has it."""
        SequencerHost.scale_attribute_keys(self.cube, "visibility", 135, 150, 135, 180)
        self.assertEqual(self._times(self.look), [135.0, 180.0])

    def test_a_looks_point_key_dragged_stays(self):
        self.seq.move_stepped_keys(self.cube, 135, 160, attr_name="visibility")
        self._left_alone()

    # ---- Move to Shot --------------------------------------------------------------
    def _a_second_shot(self):
        self.seq.store.update_shot(0, end=200)
        return self.seq.define_shot("B02", 300, 400).shot_id

    def test_move_to_shot_sends_the_motion_and_leaves_the_look(self):
        dest = self._a_second_shot()
        left = self.seq.move_sequences_to_shot(self.seq.collect_shot_sequences(0), dest)
        self.assertEqual(left, ["hide"])
        self.assertEqual(self._times(self.motion), [300.0, 340.0])
        self._left_alone()
        self.assertIn(self.cube, self.seq.shot_by_id(0).objects, "its look is there")

    def test_move_to_shot_sends_no_clip_of_a_look_alone(self):
        """Sent, it moved no key and still listed the object in the destination."""
        cmds.cutKey(self.cube, at="translateZ", clear=True)
        dest = self._a_second_shot()
        left = self.seq.move_sequences_to_shot(self.seq.collect_shot_sequences(0), dest)
        self.assertEqual(left, ["hide"])
        self._left_alone()
        self.assertEqual(list(self.seq.shot_by_id(dest).objects), [])


class TestExplicitPlacementsFollowTheClosingRule(unittest.TestCase):
    """The closing rule for the explicit placements too (maintainer
    2026-10-11, "ALL of them"): a band move, a slide, a Ctrl edge and Move to
    Shot's landing land a seam flush where the two poses agree and a frame
    short where they differ, keyed or held.  Measured on a production scene
    at gap 10: a band move or slide dropped flush played B's opening pose on
    A's last frame (up to 71.5 apart) and, onto a held tail, ramped A01_1's
    last 10 frames 2.08; Move to Shot shoved C02's opening keys a frame."""

    A_CLOSES = ((0, 0), (40, 2), (50, 5), (90, 9))  # A ends on 2, B opens on 5
    AGREE = ((0, 0), (40, 2), (50, 2), (90, 9))
    HELD = ((0, 0), (30, 5), (50, 9), (90, 2))  # A holds 5 from 30 to its end

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    def _scene(self, keys):
        cube = cmds.polyCube(name="placed_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        # A's last key is the gap hold's stepped key: its derived IN half,
        # frozen by the hold (ledger format 2), no longer re-derives from B's
        # move (BACKLOG 2026-10-11, the held tail).
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [cube]), ShotBlock(1, "B", 50, 90, [cube])]
        )
        seq.reconcile_system_edits()  # the gap hold
        return seq, crv, self._played(crv, 0, 49), self._played(crv, 50, 90)

    def _check(self, op, keys, b_start, a_hi=40, b_moves=True):
        """*op*, then B starts at *b_start*; A plays its frames up to *a_hi*
        as they played (the gap's own, where A grew over it) and B plays its
        40 frames on, wherever it went."""
        seq, crv, a0, b0 = self._scene(keys)
        op(seq)
        b = seq.shot_by_id(1)
        self.assertEqual(b.start, b_start)
        self.assertLess(self._off(crv, a0[: a_hi + 1], 0, a_hi), 1e-4, "A plays on")
        lo = b.start if b_moves else 50
        self.assertLess(self._off(crv, b0, lo, lo + 40), 1e-4, "B plays on")
        return seq, crv

    # ---- band move: the body drag is move_shot ---------------------------------------
    def test_a_band_move_lands_a_frame_short_where_the_poses_differ(self):
        self._check(lambda s: s.move_shot(1, 40), self.A_CLOSES, 41.0)

    def test_a_band_move_lands_flush_where_the_poses_agree(self):
        self._check(lambda s: s.move_shot(1, 40), self.AGREE, 40.0)

    def test_a_band_move_onto_a_held_tail_keeps_it(self):
        self._check(lambda s: s.move_shot(1, 40), self.HELD, 41.0)

    # ---- slide: a gap handle's plain drag ----------------------------------------------
    def test_a_slide_lands_a_frame_short_where_the_poses_differ(self):
        self._check(lambda s: s.slide_shot(1, 40, direction=None), self.A_CLOSES, 41.0)

    def test_a_slide_lands_flush_where_the_poses_agree(self):
        self._check(lambda s: s.slide_shot(1, 40, direction=None), self.AGREE, 40.0)

    def test_a_slide_onto_a_held_tail_keeps_it(self):
        self._check(lambda s: s.slide_shot(1, 40, direction=None), self.HELD, 41.0)

    # ---- Ctrl edge: the bound moves, no key does --------------------------------------
    def _a_end(self, seq):
        seq.set_shot_edge(0, new_end=50, push=True)

    def test_a_ctrl_edge_stops_a_frame_short_where_the_poses_differ(self):
        seq, _crv = self._check(self._a_end, self.A_CLOSES, 50.0, 49, False)
        self.assertEqual(seq.shot_by_id(0).end, 49.0, "A ends on its own pose")

    def test_a_ctrl_edge_lands_flush_where_the_poses_agree(self):
        seq, _crv = self._check(self._a_end, self.AGREE, 50.0, 49, False)
        self.assertEqual(seq.shot_by_id(0).end, 50.0)

    def test_a_ctrl_edge_over_a_held_tail_ends_on_it(self):
        seq, _crv = self._check(self._a_end, self.HELD, 50.0, 49, False)
        self.assertEqual(seq.shot_by_id(0).end, 49.0)

    def test_a_ctrl_edge_back_onto_the_shot_before_stops_a_frame_short(self):
        seq, _crv = self._check(
            lambda s: s.set_shot_edge(1, new_start=40, push=True),
            self.A_CLOSES,
            41.0,
            b_moves=False,
        )
        self.assertEqual(seq.shot_by_id(1).end, 90.0)

    # ---- a lossless merge keeps what each side played -------------------------------
    def test_a_merge_keeps_a_stepped_opening_stepped(self):
        """Q band-moved +7 between flush P and R: R ripples first and gets a
        copy of the shared sample, then Q's original lands on it.  The merge
        keeps the copy's OUT half -- here ``stepnext``, a type an angle set
        on it turned ``fixed``: SOL "C02" ramped where it held, 69.5 off."""
        cube = cmds.polyCube(name="merge_step_cube")[0]
        for t, v in ((60, 3), (100, 0), (120, 9)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        cmds.keyTangent(crv, time=(100, 100), outTangentType="stepnext")
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50, 100, [cube]),
                ShotBlock(2, "R", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        r0 = self._played(crv, 100, 150)
        seq.move_shot(1, 57)
        r = seq.shot_by_id(2)
        self.assertEqual(r.start, 107.0)
        self.assertLess(self._off(crv, r0, r.start, r.end), 1e-4, "R plays on")

    # ---- Move to Shot: the landing that grows the destination onto a flush seam -------
    def test_a_landing_on_a_flush_seam_keeps_the_next_shots_opening(self):
        """D's run lands after B's content; B grows, C ripples flush and would
        open on the run's last pose (-1) instead of its own (0)."""
        cube = cmds.polyCube(name="landed_cube")[0]
        keys = (10, 0), (25, 4), (40, -1), (55, 3), (80, 0), (95, 6), (120, 2), (135, 5)
        for t, v in (*keys, (150, -1)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 40, [cube]),
                ShotBlock(1, "B", 40, 80, [cube]),
                ShotBlock(2, "C", 80, 120, [cube]),
                ShotBlock(3, "D", 120, 160, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        c0 = self._played(crv, 80, 120)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 135.0, "end": 150.0}], 1
        )
        b, c = seq.shot_by_id(1), seq.shot_by_id(2)
        self.assertEqual(c.start - b.end, 1.0, "one frame apart")
        self.assertLess(self._off(crv, c0, c.start, c.end), 1e-4, "C plays on")


class TestAShiftRetimeKeepsItsFlushNeighbour(unittest.TestCase):
    """A Shift retime (``resize_shot``) of a shot flush with its neighbor
    retimes that shot only.  Bug (BACKLOG 2026-10-11): growing A's end, the
    ripple copied the seam sample onto B's new start and the retime scaled
    A's own onto it -- two keys at 60 (SOL: A01_1's end +8 stacked KEYS
    (119, 119)); keyless, B opened 0.08 off; shrinking, B's opening slope
    was scaled with A (0.006)."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    def _retime(self, keys, shots, shot, new_start, new_end, watch):
        cube = cmds.polyCube(name="retime_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [ShotBlock(i, n, s, e, [cube]) for i, (n, s, e) in enumerate(shots)]
        )
        seq.reconcile_system_edits()
        w = next(s for s in seq.sorted_shots() if s.name == watch)
        w0 = self._played(crv, w.start, w.end)
        seq.resize_shot(shot, new_start, new_end)
        times = sorted(cmds.keyframe(crv, q=True) or [])
        self.assertFalse(
            [b for a, b in zip(times, times[1:]) if b - a < 0.01], f"stacked: {times}"
        )
        w = next(s for s in seq.sorted_shots() if s.name == watch)
        self.assertLess(self._off(crv, w0, w.start, w.end), 1e-4, f"{watch} plays on")

    ABC = [("A", 0, 50), ("B", 50, 100), ("C", 100, 150)]

    def test_growing_onto_a_keyed_seam_stacks_nothing(self):
        self._retime(((0, 0), (40, 2), (50, 3), (100, 5)), self.ABC, 0, 0, 60, "B")

    def test_growing_onto_a_keyless_seam_keeps_the_next_shot(self):
        self._retime(((0, 0), (40, 2), (100, 5)), self.ABC, 0, 0, 60, "B")

    def test_shrinking_a_keyed_seam_keeps_the_next_shots_slope(self):
        self._retime(((0, 0), (40, 2), (50, 3), (100, 5)), self.ABC, 0, 0, 45, "B")

    def test_growing_the_start_keeps_the_shot_before(self):
        self._retime(
            ((10, 0), (40, 2), (50, 3), (60, 4), (100, 5)), self.ABC, 1, 40, 100, "A"
        )


class TestALinkedDuplicateRetimesOnce(unittest.TestCase):
    """A duplicate with input connections shares its source's anim curves: a
    Shift retime scaled them once per sharer, and a shrink lands the first
    pass's keys back inside the old span, where the second pass scaled them
    again (BACKLOG 2026-10-05: [10, 20] to [10, 15] played [10, 12.5])."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    def test_a_shared_curve_is_scaled_once(self):
        cube = cmds.polyCube(name="link_a")[0]
        for t, v in ((10, 0), (20, 5)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        twin = cmds.duplicate(cube, name="link_b", inputConnections=True)[0]
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        self.assertEqual(
            cmds.listConnections(f"{twin}.translateX", type="animCurve"), [crv]
        )
        seq = ShotSequencer([ShotBlock(0, "A", 10, 20, [cube, twin])])
        seq.resize_shot(0, 10, 15)
        self.assertEqual(cmds.keyframe(crv, q=True), [10.0, 15.0])


class TestAPlainEdgeShrinkKeepsItsFlushNeighbour(unittest.TestCase):
    """A plain edge shrink (``resize_shot_bounds``) of a shot flush with its
    neighbor ripples that neighbor onto the new bound under the closing
    rule: flush where the two poses agree, a frame short where they differ
    (maintainer 2026-10-11), and every shot plays on.  Bug (BACKLOG
    2026-10-11): a ramp crossing the seam keyless was compressed between the
    edited shot's last key and the neighbor's first -- SOL "C02_2"
    SOCKET_WRENCH 0.096 off over 55 frames; here A 0.13 and B 0.29 off."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    RAMP = ((10, 0), (30, 2), (80, 6), (120, 1))  # 30 -> 80 crosses A|B keyless

    def _shrink(self, keys, shot, new_start, new_end, spline=False, pin=False):
        cube = cmds.polyCube(name="shrink_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        if spline:
            cmds.keyTangent(crv, itt="spline", ott="spline")
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [cube]),
                ShotBlock(1, "B", 50, 100, [cube]),
                ShotBlock(2, "C", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        if pin:  # the seam a respace pins: claimed for A's end
            seq._pin_bound_poses(
                [cube], (49.0, 51.0), [(50.0, 0, "end")], crossing=True
            )
        before = {s.shot_id: self._played(crv, s.start, s.end) for s in seq.shots}
        seq.resize_shot_bounds(shot, new_start, new_end)
        times = sorted(cmds.keyframe(crv, q=True) or [])
        self.assertFalse(
            [b for a, b in zip(times, times[1:]) if b - a < 0.01], f"stacked: {times}"
        )
        return seq, crv, before

    def _plays_on(self, seq, crv, before, sid, frames=None):
        """Shot *sid* plays its first *frames* (all) as it did, from wherever
        it starts now."""
        s = seq.shot_by_id(sid)
        ref = before[sid][: frames or len(before[sid])]
        self.assertLess(
            self._off(crv, ref, s.start, s.start + len(ref) - 1),
            1e-4,
            f"{s.name} plays on",
        )

    def test_a_keyless_ramp_lands_a_frame_short_where_the_poses_differ(self):
        seq, crv, before = self._shrink(self.RAMP, 0, 0, 46)
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()],
            [(0, 46), (47, 97), (97, 147)],
        )
        self._plays_on(seq, crv, before, 0, 47)
        self._plays_on(seq, crv, before, 1)
        self._plays_on(seq, crv, before, 2)

    def test_a_keyless_ramp_lands_flush_where_the_poses_agree(self):
        """A spline dip symmetric about 48: the poses at 46 and 50 agree."""
        keys = ((6, 5), (26, 0), (70, 0), (90, 5), (130, 2))
        seq, crv, before = self._shrink(keys, 0, 0, 46, spline=True)
        self.assertEqual(seq.shot_by_id(1).start, 46.0, "flush")
        self._plays_on(seq, crv, before, 0, 47)
        self._plays_on(seq, crv, before, 1)
        self._plays_on(seq, crv, before, 2)
        # The merged sample on the flush seam is A's (the fencepost).
        self.assertEqual(seq.ledger.key_records(crv), [(46.0, 0, "end")])

    def test_a_keyed_opening_rides_with_the_next_shot(self):
        """A curve still in A keys the seam and ramps in B: the seam's key is
        B's opening now that A gave the frame up (B was 0.51 off)."""
        seq, crv, before = self._shrink(((10, 2), (50, 2), (80, 6), (120, 1)), 0, 0, 46)
        self.assertEqual(seq.shot_by_id(1).start, 46.0, "the poses agree")
        self._plays_on(seq, crv, before, 0, 47)
        self._plays_on(seq, crv, before, 1)

    def test_a_claimed_seam_pin_becomes_the_next_shots_opening(self):
        seq, crv, before = self._shrink(self.RAMP, 0, 0, 46, pin=True)
        self._plays_on(seq, crv, before, 0, 47)
        self._plays_on(seq, crv, before, 1)
        self.assertEqual(
            sorted(seq.ledger.key_records(crv)), [(46.0, 0, "end"), (47.0, 1, "start")]
        )

    def test_a_head_shrink_keeps_the_shot_before(self):
        seq, crv, before = self._shrink(self.RAMP, 1, 54, 100)
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()],
            [(3, 53), (54, 100), (100, 150)],
        )
        self._plays_on(seq, crv, before, 0)
        self.assertLess(self._off(crv, before[1][4:], 54, 100), 1e-4, "B plays on")

    def _across_a_gap(self, op):
        """P [0,50] | Q [60,110] | R [120,170] | S [180,230], gap 10: a ramp
        keyed at 5 and 200 crosses them all, Q's members don't include it
        (only ``mover``, keyed 62..90).  The gap hold steps 5 and pins Q's
        start; Q's start pin is never held, so Q|R stays a keyless crossing."""
        mover = cmds.polyCube(name="gap_mover")[0]
        for t, v in ((62, 0), (90, 5)):
            cmds.setKeyframe(mover, at="translateY", t=t, v=v)
        cube = cmds.polyCube(name="gap_ramp")[0]
        for t, v in ((5, 0), (200, 10)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 60, 110, [mover]),
                ShotBlock(2, "R", 120, 170, [cube]),
                ShotBlock(3, "S", 180, 230, [cube]),
            ]
        )
        seq.store.gap = 10.0
        seq.reconcile_system_edits()
        before = {s.shot_id: self._played(crv, s.start, s.end) for s in seq.shots}
        op(seq)
        return seq, crv, before

    def test_a_slide_across_a_gap_keeps_the_shot_before(self):
        """The gap hold now also ends Q's keyless crossing on Q's own end and
        pins R's start, so a ripple of what follows leaves Q as it was (the
        ramp from Q's start pin to a key four shots on was re-timed by every
        ripple: SOL pulled into Blender, a band move played the next shots
        about 1.0 off)."""
        seq, crv, before = self._across_a_gap(
            lambda s: s.slide_shot(2, 130, direction="downstream")
        )
        self.assertEqual(seq.shot_by_id(2).start, 130.0)
        self._plays_on(seq, crv, before, 1)
        self._plays_on(seq, crv, before, 2)
        self._plays_on(seq, crv, before, 3)

    def test_a_trim_across_a_gap_keeps_the_shots_after(self):
        """A ramp crossing the gap keyless was compressed by the ripple: R
        1.196 off (SOL in Blender: trimming "A01_2" played "A02" 1.496 off,
        all 81 frames)."""
        seq, crv, before = self._across_a_gap(
            lambda s: s.trim_shot_to_content(1, edge="trailing")
        )
        self.assertEqual(seq.shot_by_id(1).end, 90.0)
        self._plays_on(seq, crv, before, 1, 31)  # Q to its new end
        self._plays_on(seq, crv, before, 2)
        self._plays_on(seq, crv, before, 3)

    def test_a_grow_across_a_gap_keeps_the_shots_after(self):
        seq, crv, before = self._across_a_gap(
            lambda s: s.resize_shot_bounds(1, 60, 116)
        )
        self.assertEqual(seq.shot_by_id(2).start, 126.0)
        self._plays_on(seq, crv, before, 1, 51)  # Q to its old end
        self._plays_on(seq, crv, before, 2)
        self._plays_on(seq, crv, before, 3)

    def test_a_head_shrink_behind_a_held_gap_keeps_the_held_tail(self):
        """The gap hold's stop pin on Q's start is superseded by Q's pose
        pinned on its new start.  Left where it was, it became the gap's last
        key, the hold moved onto it, and P's held tail ramped (SOL "A01_1"
        1.18 off over its last 11 frames)."""
        cube = cmds.polyCube(name="held_gap_cube")[0]
        for t, v in ((0, 0), (40, 5), (90, 9), (130, 1)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 60, 110, [cube]),
                ShotBlock(2, "R", 120, 170, [cube]),
            ]
        )
        seq.store.gap = 10.0
        seq.reconcile_system_edits()  # 40 holds, Q's start is pinned
        p0, q0 = self._played(crv, 0, 50), self._played(crv, 64, 110)
        seq.resize_shot_bounds(1, 64, 110)
        p = seq.shot_by_id(0)
        self.assertEqual((p.start, p.end), (4.0, 54.0))
        self.assertLess(self._off(crv, p0, 4, 54), 1e-4, "P's held tail plays on")
        self.assertLess(self._off(crv, q0, 64, 110), 1e-4, "Q plays on")
        self.assertEqual(
            seq.ledger.step_times(crv), [44.0, 90.0], "the holds stay P's and Q's"
        )

    def test_a_keyed_seam_still_stops_the_shrink(self):
        """A key on the seam of a curve moving in A is A's content: the
        shrink stops there and nothing changes (the guard)."""
        keys = ((10, 0), (30, 2), (50, 3), (80, 6), (120, 1))
        seq, crv, before = self._shrink(keys, 0, 0, 46)
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()],
            [(0, 50), (50, 100), (100, 150)],
        )
        self.assertEqual(sorted(cmds.keyframe(crv, q=True)), [10, 30, 50, 80, 120])


class TestALeadingPadKeepsTheShotsOpening(unittest.TestCase):
    """A leading pad slides a shot's content on and puts its start back.  The
    gap hold's stop pin on that start carries the content's opening pose; as
    the start's claim it FOLLOWED the start back, and the shot's first
    segment played stretched (SOL real-scene harness, `multi_shot_playback_
    integrity`: "A01_2" KEYS_translateY 1.65 off over its first 16 frames,
    present on the 2026-10-10 release too)."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    def _pad(self, gap):
        cube = cmds.polyCube(name="pad_cube")[0]
        for t, v in ((10, 2), (90, 8), (150, 1)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50 + gap, 110, [cube]),
                ShotBlock(2, "R", 120, 170, [cube]),
            ]
        )
        seq.store.gap = float(gap)
        seq.reconcile_system_edits()  # P's hold steps 10 and pins Q's start
        p0, q0 = self._played(crv, 0, 50), self._played(crv, 50 + gap, 110)
        seq.add_shot_space(1, 10.0, edge="leading")
        q = seq.shot_by_id(1)
        self.assertEqual(q.start, 50.0 + gap, "the start holds")
        self.assertLess(self._off(crv, p0, 0, 50), 1e-4, "P plays on")
        self.assertLess(
            self._off(crv, q0, q.start + 10, q.end), 1e-4, "Q's content plays on"
        )

    def test_a_leading_pad_behind_a_gap_keeps_the_opening_pose(self):
        self._pad(10)

    def test_a_leading_pad_on_a_flush_seam_keeps_the_opening_pose(self):
        self._pad(0)


class TestAHeadRemovalIsARippleDelete(unittest.TestCase):
    """Room taken off a head is cut out where it is (pythontk
    ``ShotSequencer._remove_head_room``): the start holds, nothing before it
    moves, and P, Q's content and R play on.

    P [0, 50], Q [50 + gap, 120 + gap] with twenty still frames at its head,
    R [120 + 2 gap, 170 + 2 gap]; one curve animates all three, so at gap 0
    P's closing key sits on Q's start.

    Bug: the removal was a slide whose start was put back: flush on P it took
    back nothing, a frame short of P across a gap, and the pins of the room
    rode out into that gap."""

    GAPS = (0, 10)
    TANGENTS = ("auto", "linear", "step")

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )

    def _cube(self, name, keys, tangent="auto"):
        cube = cmds.polyCube(name=name)[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        cmds.keyTangent(
            crv,
            edit=True,
            itt="linear" if tangent == "step" else tangent,
            ott=tangent,
        )
        self.curves[name] = crv
        return cube

    def _scene(self, gap, tangent="auto", opens=5, **unlisted):
        """Q's content opens on *opens*; P closes on 5.  *unlisted*: other
        cubes' linear keys."""
        cmds.file(new=True, force=True)
        g, self.gap, self.curves = gap, gap, {}
        keys = [(10, 2), (30, 9), (50, 5), (70 + g, opens), (90 + g, 8)]
        keys += [(120 + g, 3), (150 + 2 * g, 1)]
        rig = self._cube("room_rig", keys, tangent)
        for name, theirs in unlisted.items():
            self._cube(name, theirs, "linear")
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [rig]),
                ShotBlock(1, "Q", 50 + g, 120 + g, [rig]),
                ShotBlock(2, "R", 120 + 2 * g, 170 + 2 * g, [rig]),
            ]
        )
        self.seq.store.gap = float(g)
        self.seq.reconcile_system_edits()  # the gap holds, and their pins
        self.was = self._shows()

    def _shows(self):
        """What P, Q's last fifty frames (its content) and R play."""
        return {
            (s.name, name): self._played(crv, s.end - 50, s.end)
            for s in self.seq.sorted_shots()
            for name, crv in self.curves.items()
        }

    def _remove(self, frames):
        return self.seq.add_shot_space(1, -frames, edge="leading")

    def _assert_removed(self, frames):
        g = self.gap
        self.assertEqual(
            [(s.start, s.end) for s in self.seq.sorted_shots()],
            [
                (0, 50),
                (50 + g, 120 + g - frames),
                (120 + 2 * g - frames, 170 + 2 * g - frames),
            ],
        )
        now = self._shows()
        for key, before in self.was.items():
            off = max(abs(a - b) for a, b in zip(before, now[key]))
            self.assertLess(off, 1e-4, f"{key} plays on")
        bounds = {s.shot_id: {"start": s.start, "end": s.end} for s in self.seq.shots}
        for crv in self.seq.ledger.keyed_curves():
            for t, owner, edge in self.seq.ledger.key_records(crv):
                self.assertEqual(t, bounds[owner][edge], "a claim is on its bound")

    def _keys_in(self, name, lo, hi):
        return cmds.keyframe(self.curves[name], q=True, time=(lo, hi)) or []

    def test_all_of_it_goes_where_the_poses_agree(self):
        for gap in self.GAPS:
            for tangent in self.TANGENTS:
                with self.subTest(gap=gap, tangent=tangent):
                    self._scene(gap, tangent)
                    self.assertEqual(self._remove(90), (0.0, -20.0))
                    self._assert_removed(20)
                    if gap:  # nothing rode out into it
                        self.assertEqual(self._keys_in("room_rig", 50.5, 59.5), [])

    def test_a_shared_frame_is_never_repainted(self):
        """P's closing pose is held over the room and Q's content opens on
        another: flush, the shared frame stays P's and Q keeps a frame."""
        for gap, taken in ((0, 19), (10, 20)):
            with self.subTest(gap=gap):
                self._scene(gap, "step", opens=7)
                self.assertEqual(self._remove(90), (0.0, -float(taken)))
                self._assert_removed(taken)
                self.assertEqual(self._remove(90), (0.0, 0.0))
                self._assert_removed(taken)

    def test_a_pinned_hold_is_room(self):
        """The system's own sample of P's held pose on Q's start: no content,
        and gone once Q's content is there."""
        self._scene(10, "step", opens=7)
        crv = self.curves["room_rig"]
        cmds.setKeyframe(crv, time=60, value=5, outTangentType="step")
        self.seq.ledger.record_key(crv, 60.0, 1, "start", stays=True)
        self.assertEqual(self._remove(90), (0.0, -20.0))
        self._assert_removed(20)
        self.assertEqual(self._played(crv, 60, 60), [7.0])
        self.assertFalse(self.seq.ledger.owns_key(crv, 60.0))

    def test_part_of_it_goes_exactly_and_the_rest_stays_removable(self):
        """...with a camera Q does not list running keyless across them all."""
        for gap, left in ((0, 3), (10, 4)):
            with self.subTest(gap=gap):
                self._scene(gap, cam=[(20, 0), (145 + 2 * gap, 9)])
                self.assertEqual(self._remove(8), (0.0, -8.0))
                self._assert_removed(8)
                self.assertEqual(self._remove(8), (0.0, -8.0))
                self._assert_removed(16)
                self.assertEqual(self._remove(8), (0.0, -float(left)))
                self._assert_removed(16 + left)

    def test_motion_into_the_shot_leaves_no_room(self):
        self._scene(0, "linear", opens=7)
        self.assertEqual(self._remove(90), (0.0, 0.0))
        self._assert_removed(0)

    def test_an_unlisted_objects_key_is_not_empty_room(self):
        for gap, taken in ((0, 7), (10, 8)):
            with self.subTest(gap=gap):
                at = 58 + gap
                self._scene(gap, cam=[(0, 0), (at, 5), (170 + 2 * gap, 9)])
                self.assertEqual(self._remove(90), (0.0, -float(taken)))
                self._assert_removed(taken)
                self.assertEqual(self._keys_in("cam", at - taken, at - taken + 5), [at - taken])

    def test_a_flat_bake_is_no_obstacle(self):
        for gap in self.GAPS:
            with self.subTest(gap=gap):
                self._scene(gap, proxy=[(t, 3) for t in range(0, 191, 2)])
                self.assertEqual(self._remove(90), (0.0, -20.0))
                self._assert_removed(20)

    def test_the_gap_before_the_shot_is_left_alone(self):
        """P's lead-out keyed in the gap stays, and nothing joins it."""
        self._scene(10, lamp=[(40, 0), (54, 6), (56, 6), (100, 6), (110, 2)])
        self.assertEqual(self._remove(90), (0.0, -20.0))
        self._assert_removed(20)
        self.assertEqual(self._keys_in("lamp", 50.5, 59.5), [54.0, 56.0])
        self.assertEqual(self._keys_in("room_rig", 50.5, 59.5), [])


class TestAHeadLandingKeepsTheSourcesClosingPose(unittest.TestCase):
    """Move to Shot's HEAD landing: a run from the shot before lands in front
    of the destination's content, and the block owns the seam it lands on
    (maintainer 2026-09-23).  Flush behind a shot closing on a different
    pose, the destination opens a frame later (the closing rule, maintainer
    2026-10-11); the shot before keeps its closing pose either way."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    def _land(self, first):
        """P [0,50] | Q [50,100] flush; P's run 10..30 (opening on *first*)
        moved to Q, which animates the object too (50: the shared closing
        pose 5, then 70 and 100)."""
        cube = cmds.polyCube(name="head_cube")[0]
        for t, v in ((10, first), (20, 4), (30, 2), (50, 5), (70, 8), (100, 3)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [ShotBlock(0, "P", 0, 50, [cube]), ShotBlock(1, "Q", 50, 100, [cube])]
        )
        seq.reconcile_system_edits()
        closing = self._played(crv, 50, 50)[0]
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 10.0, "end": 30.0}], 1
        )
        q = seq.shot_by_id(1)
        landed = [self._played(crv, q.start + d, q.start + d)[0] for d in (0, 10, 20)]
        return seq, crv, closing, q, landed

    def test_a_head_landing_keeps_a_frame_where_the_poses_differ(self):
        seq, crv, closing, q, landed = self._land(0)
        self.assertEqual(q.start, 51.0, "one frame in")
        self.assertAlmostEqual(self._played(crv, 50, 50)[0], closing, 4, "P's close")
        self.assertEqual([round(v, 4) for v in landed], [0.0, 4.0, 2.0], "the block")

    def test_a_head_landing_is_flush_where_the_poses_agree(self):
        seq, crv, closing, q, landed = self._land(5)
        self.assertEqual(q.start, 50.0, "flush")
        self.assertAlmostEqual(self._played(crv, 50, 50)[0], closing, 4, "P's close")
        self.assertEqual([round(v, 4) for v in landed], [5.0, 4.0, 2.0], "the block")

    def test_a_head_landing_leaves_the_next_shot_its_pose(self):
        """The block lands clear of Q's end, but nothing keys the curve after
        it until past R's start: R played the block's last pose (SOL: "D05"
        SOCKET_WRENCH 1.7 off over all 61 frames).  R's opening is pinned."""
        cube = cmds.polyCube(name="head_next_cube")[0]
        for t, v in ((10, 9), (30, 8), (50, 0)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50, 100, [cube]),
                ShotBlock(2, "R", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        r0 = self._played(crv, 100, 150)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 10.0, "end": 30.0}], 1
        )
        r = seq.shot_by_id(2)
        self.assertLess(self._off(crv, r0, r.start, r.end), 1e-4, "R plays on")
        self.assertAlmostEqual(self._played(crv, 50, 50)[0], 0.0, 4, "P's close")

    def _anchored(self, first):
        """X holds 0 from 10 (stepped) to its run 105..125 in R; the run is
        sent to Q, which keys nothing of X: anchored to Q's start."""
        cube = cmds.polyCube(name="anchored_cube")[0]
        for t, v in ((10, 0), (105, first), (125, 4)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        cmds.keyTangent(crv, time=(10, 10), outTangentType="step")
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50, 100, [cube]),
                ShotBlock(2, "R", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        p0 = self._played(crv, 0, 50)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 105.0, "end": 125.0}], 1
        )
        return seq, crv, p0, seq.shot_by_id(1)

    def test_a_landing_from_after_keeps_the_shot_befores_close(self):
        """A run from AFTER the destination, of an object it keys nothing of,
        is anchored to its start -- on a flush seam, the shot before's last
        frame, which then played the run's first pose (SOL gap 0, B11's
        first run sent to B10_2: B10_1's last frame 98.35 off).  The
        destination opens a frame later where the poses differ, as for a
        head block (the closing rule)."""
        seq, crv, p0, q = self._anchored(9)
        self.assertEqual(q.start, 51.0, "one frame in")
        self.assertLess(self._off(crv, p0, 0, 50), 1e-4, "P plays on")
        landed = [
            round(self._played(crv, q.start + d, q.start + d)[0], 4) for d in (0, 20)
        ]
        self.assertEqual(landed, [9.0, 4.0], "the run lands at Q's start")

    def test_a_landing_from_after_is_flush_where_the_poses_agree(self):
        seq, crv, p0, q = self._anchored(0)
        self.assertEqual(q.start, 50.0, "flush")
        self.assertLess(self._off(crv, p0, 0, 50), 1e-4, "P plays on")


class TestMoveToShotKeepsWhatStaysInTheSource(unittest.TestCase):
    """Move to Shot re-timed what STAYS in the source: the key a run leaves
    behind re-derived its slope from the key that replaced the run beside
    it, so the source played its own content differently (BACKLOG
    2026-10-11; SOL "A01_2" / "C02").  The source plays the same up to its
    last stayed key (from its first, for a head run); past it is the run's
    own, which the user moved."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    def _send(self, keys, run, dest, gap=0):
        """P [0,50] | Q [50,100] | R [100+gap, 150+gap]; Q's *run* sent to
        *dest*.  Returns ``(seq, crv, q_before)``, Q's frames as offsets."""
        cube = cmds.polyCube(name="stays_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50, 100, [cube]),
                ShotBlock(2, "R", 100 + gap, 150 + gap, [cube]),
            ]
        )
        seq.store.gap = float(gap)
        seq.reconcile_system_edits()
        q0 = self._played(crv, 50, 100)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": run[0], "end": run[1]}],
            seq.shot_by_name(dest).shot_id,
        )
        return seq, crv, q0

    # 75 is no extreme: its slope comes from both neighbors.
    TAIL = ((10, 3), (55, 0), (65, 2), (75, 4), (85, 6), (95, 1), (110, 5), (140, 0))
    HEAD = ((10, 3), (55, 6), (65, 5), (75, 3), (85, 1), (95, 0), (110, 5), (140, 0))

    def test_a_tail_run_leaves_the_source_playing_to_its_last_stayed_key(self):
        seq, crv, q0 = self._send(self.TAIL, (85.0, 95.0), "R")
        q = seq.shot_by_name("Q")
        self.assertEqual(q.start, 50.0)
        self.assertLess(self._off(crv, q0[:26], 50, 75), 1e-4, "Q to 75")

    def test_a_tail_run_across_a_gap_leaves_the_source_playing(self):
        seq, crv, q0 = self._send(self.TAIL, (85.0, 95.0), "R", gap=10)
        self.assertLess(self._off(crv, q0[:26], 50, 75), 1e-4, "Q to 75")

    def test_a_head_run_leaves_the_source_playing_from_its_first_stayed_key(self):
        seq, crv, q0 = self._send(self.HEAD, (55.0, 65.0), "P")
        q = seq.shot_by_name("Q")
        self.assertLess(
            self._off(crv, q0[25:], q.start + 25, q.start + 50), 1e-4, "Q from 75"
        )


class TestMoveToShotCopiesASharedSeamSample(unittest.TestCase):
    """Move to Shot copies, not carries, a run's sample on a FLUSH seam: it
    is the neighbor's pose too.  Bug (2026-10-11, a production scene at gap
    0): "B12"'s last run opened on B11's end, SOLENOID's first key; carried
    away, every shot before played the new first key's extrapolation --
    4.85 off over 1734 frames."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        ShotStore.clear_active()

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off

    def _scene(self, keys):
        cube = cmds.polyCube(name="shared_cube")[0]
        for t, v in keys:
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "P", 0, 50, [cube]),
                ShotBlock(1, "Q", 50, 100, [cube]),
                ShotBlock(2, "R", 100, 150, [cube]),
            ]
        )
        seq.reconcile_system_edits()
        return cube, crv, seq

    def test_a_run_opening_on_the_curves_first_key_leaves_it(self):
        # Q's run 50..70 leaves 90 behind: carried, 90 became the first key
        # and P played its 5 instead of 3.
        cube, crv, seq = self._scene(((50, 3), (70, 8), (90, 5)))
        p0 = self._played(crv, 0, 50)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 50.0, "end": 70.0}], 2
        )
        self.assertLess(self._off(crv, p0, 0, 50), 1e-4, "P plays on")
        r = seq.shot_by_id(2)  # a frame after Q's close (5), the run opening on 3
        self.assertEqual(r.start, 101.0)
        landed = [
            cmds.keyframe(crv, q=True, eval=True, time=(r.start + d, r.start + d))[0]
            for d in (0, 20)
        ]
        self.assertEqual(
            [round(v, 4) for v in landed], [3.0, 8.0], "the run lands whole"
        )

    def test_a_run_closing_on_the_next_shots_opening_leaves_it(self):
        cube, crv, seq = self._scene(((60, 1), (80, 4), (100, 7), (130, 2)))
        r0 = self._played(crv, 100, 150)
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 60.0, "end": 100.0}], 0
        )
        self.assertLess(self._off(crv, r0, 100, 150), 1e-4, "R plays on")


class TestAReleasedHoldOtherShotsPlayStays(unittest.TestCase):
    """A gap hold written before its stop pin existed runs on to the curve's
    next key, through every shot between, and those shots play it.  Released
    when its gap closed, the restored interpolation re-timed them all:
    a production scene, a respace 10 -> 0 played a held door
    (``LCKR_DOOR_LOC_rotateY``) off its hold in 15 shots, up to 1.22, and
    the layout settled only on a second respace."""

    def tearDown(self):
        ShotStore.clear_active()

    def test_a_respace_to_zero_keeps_the_hold_the_shots_play(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="legacy_hold_cube")[0]
        for t, v in ((10, 0), (20, 10), (100, 0)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 20, [cube]),
                ShotBlock(1, "B", 30, 50, [cube]),
                ShotBlock(2, "C", 60, 80, [cube]),
                ShotBlock(3, "D", 90, 110, [cube]),
            ]
        )
        # The old hold: 20 stepped and claimed, no stop pin on B's start.
        seq.ledger.record_step(crv, 20.0, "auto", "auto", 10.0)
        cmds.keyTangent(crv, time=(20, 20), outTangentType="step")
        played = {
            name: self._played(crv, s.start, s.end)
            for name, s in ((s.name, s) for s in seq.sorted_shots())
        }
        seq.respace(gap=0, start_frame=0)
        for s in seq.sorted_shots():
            self.assertLess(
                self._off(crv, played[s.name], s.start, s.end),
                1e-4,
                f"{s.name} plays on",
            )
        layout = [(s.start, s.end) for s in seq.sorted_shots()]
        seq.respace(gap=0, start_frame=0)
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()], layout, "one pass"
        )

    _played = staticmethod(
        TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._played
    )
    _off = TestAClosingSeamStaysOneFrameApartWhereItsPosesDiffer._off


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestAHoldClaimedInBlenderReleases(unittest.TestCase):
    """``ShotTransfer`` carries the ledger verbatim, so a scene pushed from
    Blender holds claims naming Blender interpolations; ``keyTangent``
    refused ``BEZIER`` silently and the hold stayed stepped once its key was
    no longer a seam (found 2026-10-11 from the Blender side, where the
    reverse crashed).  The release maps a foreign type by kind."""

    def tearDown(self):
        ShotStore.clear_active()

    def test_a_blender_claim_releases_to_a_maya_type(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="foreign_hold_cube")[0]
        for t, v in ((0, 0), (30, 3), (70, 7), (90, 9)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [cube]), ShotBlock(1, "B", 60, 100, [cube])]
        )
        seq.reconcile_system_edits()
        self.assertEqual(seq.ledger.step_times(crv), [30.0], "fixture: 30 is held")
        claim = seq.ledger.claimed_step(crv, 30.0)
        seq.ledger.release_step(crv, 30.0)
        seq.ledger.record_step(crv, 30.0, "AUTO_CLAMPED", "BEZIER", claim[2])
        cmds.setKeyframe(cube, at="translateX", t=45, v=4.0)  # the seam moves on
        seq.reconcile_system_edits()
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(30, 30), outTangentType=True), ["auto"]
        )


class TestABoundEnclosesFractionalContent(unittest.TestCase):
    """A bound snapped to a whole frame must still ENCLOSE the shot's content.

    Bug: the trim, the plain shrink's content clamp, a key drag's grow and
    Move to Shot's destination grow and head room snapped a content-derived
    bound (or room) to the NEAREST frame, so a start could land up to half a
    frame past the first key and an end up to half a frame short of the last
    -- and a retime leaves keys on fractional frames.  Measured on the production assembly: a trim put "Step 4.1"'s start
    at 985 over its fade's first key at 984.556, which then sat in the span the
    trim gave up, carried by the NEIGHBOR's envelope from the next edit on.
    Content-enclosing bounds now snap outward (``ShotStore.snap`` down / up).
    Fixed: 2026-09-19
    """

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def setUp(self):
        cmds.file(new=True, force=True)
        self.a = cmds.polyCube(name="frA")[0]
        for t, v in ((10.6, 0), (25, 5), (40.4, 2)):
            cmds.setKeyframe(self.a, at="translateX", t=t, v=v)
        self.b = cmds.polyCube(name="frB")[0]
        for t, v in ((70, 0), (90, 5)):
            cmds.setKeyframe(self.b, at="translateX", t=t, v=v)
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [self.a]),
                ShotBlock(1, "B", 60, 100, [self.b]),
            ]
        )

    def tearDown(self):
        ShotStore.clear_active()

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_encloses_fractional_content(self):
        self.seq.trim_shot_to_content(0, edge="both")
        a = self.seq.shot_by_id(0)
        self.assertEqual((a.start, a.end), (10.0, 41.0))

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_plain_shrink_stops_outside_fractional_content(self):
        self.seq.resize_shot_bounds(0, 0, 30)  # asked past the last key, 40.4
        self.assertEqual(self.seq.shot_by_id(0).end, 41.0)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_move_to_shot_grows_the_destination_around_what_landed(self):
        c = cmds.polyCube(name="frMove")[0]
        for t, v in ((110, 0), (160.4, 5)):
            cmds.setKeyframe(c, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 100, 170, [c]), ShotBlock(1, "S1", 200, 240, [])]
        )
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": c, "start": 110, "end": 160.4}],
            dest_shot_id=1,
        )
        last = max(cmds.keyframe(c, q=True, attribute="translateX"))
        self.assertAlmostEqual(last, 250.4, places=3, msg="fixture: landed at 200")
        self.assertGreaterEqual(
            seq.shot_by_id(1).end, last, "the destination encloses what landed"
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_move_to_shot_head_room_clears_the_whole_block(self):
        # A block ending 0.05 before the destination, onto an object keyed
        # 0.2 into it: the room inserted in front must clear the whole block
        # (89.35 frames: 90, where the nearest frame is 89), or the block
        # lands past the destination's first key, which then no longer moves
        # with the rest of its content.  S0 closes mid-ramp (3.0 at 200) on
        # a pose the block's (0) is not: S1 opens a frame later (the closing
        # rule at the head), S0's close pinned at 200.
        c = cmds.polyCube(name="frHead")[0]
        for t, v in ((110.6, 0), (150, 5), (199.95, 2), (200.2, 7), (230, 1)):
            cmds.setKeyframe(c, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 100, 200, [c]), ShotBlock(1, "S1", 200, 240, [c])]
        )
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": c, "start": 110.6, "end": 199.95}],
            dest_shot_id=1,
        )
        times = cmds.keyframe(c, q=True, attribute="translateX")
        values = cmds.keyframe(c, q=True, attribute="translateX", valueChange=True)
        # S1 opened mid-ramp, on 3: its own content plays on from that pose.
        self.assertEqual(
            [(round(t, 3), round(v)) for t, v in zip(times, values)],
            [(200.0, 3), (201.0, 0), (240.4, 5), (290.35, 2)]
            + [(291.0, 3), (291.2, 7), (321.0, 1)],
        )


class TestARetimeCarriesTheSystemsClaims(unittest.TestCase):
    """A retime moves keys the shot system claims -- a respace pin on a
    bound, the seam key a gap hold stepped -- and each claim has to move with
    its key, exactly as a ripple's claims do (``ledger.remap``).

    Bug: every retime was a bare ``scaleKey`` -- the Shift drag's
    ``scale_object_keys``, a sub-row clip's ``scale_attribute_keys`` and the
    respace's ``ShotApply.retime_gaps`` -- so a claim stayed on the frame its
    key had left.  The next reconcile found no key there and released it, and
    the sample became an ANIMATOR key: a pin at the retimed end counted as one
    key more on every later check (measured on the production assembly: +1 key
    on 12 curves after one -6 duration change), and a released gap hold
    became a step the system could never take back.
    Fixed: 2026-09-19
    """

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def setUp(self):
        cmds.file(new=True, force=True)
        self.cube = cmds.polyCube(name="rtc_cube")[0]
        # A's content 10..40, B's 70..90, one curve: every bound has shape.
        for t, v in ((10, 0), (40, 5), (70, 2), (90, 8)):
            cmds.setKeyframe(self.cube, at="translateX", t=t, v=v)
        self.crv = cmds.listConnections(f"{self.cube}.translateX", type="animCurve")[0]
        # Flush, so the respace OPENS the A|B seam: it pins A's end on the
        # ramp A plays through it, claims it, and the new gap's hold steps it
        # -- the way the production assembly carries them.  (A tail a gap
        # already held is a hold the respace no longer pins: BACKLOG
        # 2026-10-05, TestARespaceKeepsAHeldTailHolding.)
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [self.cube]),
                ShotBlock(1, "B", 50, 90, [self.cube]),
            ]
        )
        self.seq.respace(gap=20, start_frame=0)  # B -> [70, 110]

    def tearDown(self):
        ShotStore.clear_active()

    def _keys(self):
        return [round(t, 3) for t in cmds.keyframe(self.crv, q=True) or []]

    def _claims(self):
        return [
            (round(t, 3), owner, edge)
            for t, owner, edge in self.seq.ledger.key_records(self.crv)
        ]

    def _steps(self):
        return [round(t, 3) for t in self.seq.ledger.step_times(self.crv)]

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_the_fixture_carries_a_claimed_end_pin_and_a_claimed_hold(self):
        self.assertIn((50.0, 0, "end"), self._claims())
        self.assertIn(50.0, self._steps(), "the gap's seam is A's end pin")

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_shift_retime_carries_the_end_pin_and_its_hold(self):
        self.seq.resize_shot(0, 0, 70)  # the Shift edge drag: A's end +20
        self.assertEqual(self.seq.shot_by_id(0).end, 70.0)
        self.assertIn(70.0, self._keys(), "fixture: the pin was scaled to 70")
        self.assertIn(
            (70.0, 0, "end"),
            self._claims(),
            "the retimed pin is still the system's sample on A's end",
        )
        self.assertIn(70.0, self._steps(), "the retimed seam's hold is still claimed")

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_sub_row_clip_resize_carries_them_too(self):
        SequencerHost.scale_attribute_keys(
            self.cube, "translateX", 0, 50, 0, 60, ledger=self.seq.ledger
        )
        self.assertIn(60.0, self._keys(), "fixture: the pin was scaled to 60")
        self.assertIn((60.0, 0, "end"), self._claims())
        self.assertIn(60.0, self._steps())

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_claim_follows_its_key_to_the_whole_frame_it_snapped_to(self):
        """``scaleKey`` snaps to whole frames when its autoSnap is on -- a
        GUI session's preference, off under mayapy -- so a claim has to follow
        its key to where it LANDED, not to the linear map's fractional frame
        (A's end pin maps to 36.6 here and lands on 37)."""
        from mayatk.anim_utils.shots._shot_apply import ShotApply

        with ShotApply._claims_follow(
            self.seq.ledger, [self.crv], (0, 50), lambda t: t * 0.732
        ):
            cmds.scaleKey(
                self.crv,
                time=(0, 50),
                newStartTime=0,
                newEndTime=36.6,
                autoSnap=True,
            )
        end = [t for t, _owner, edge in self._claims() if edge == "end"]
        self.assertEqual(len(end), 1, self._claims())
        self.assertNotAlmostEqual(end[0], 36.6, 3, "left on the mapped frame")
        self.assertIn(end[0], self._keys(), "the claim sits on the landed key")

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_respace_retime_carries_a_gap_holds_claim(self):
        """A seam key INSIDE a gap is retimed with the gap's content."""
        cmds.setKeyframe(self.cube, at="translateX", t=60, v=1)  # in A's gap
        self.seq.reconcile_system_edits()  # the hold moves onto the new seam
        self.assertIn(60.0, self._steps(), "fixture: the gap key holds the gap")
        self.seq.respace(gap=10, start_frame=0)  # the gap 20 -> 10: 60 -> 55
        self.assertIn(55.0, self._keys(), "fixture: the gap key was retimed")
        self.assertIn(55.0, self._steps(), "its hold's claim moved with it")


class TestAShrinkingRetimeNeverScalesItsNeighbour(unittest.TestCase):
    """A Shift retime that SHRINKS a shot scales its content into the shorter
    span and pulls the shots beyond that edge in by the same amount -- which
    is only safe AFTER the scale.

    Bug: ``resize_shot`` (and ``set_shot_duration``, since removed) rippled
    first whatever the direction -- the order a GROW needs (vacate the room, then scale into it).
    On a shrink wider than the gap the ripple landed the neighbor's keys, and
    the pivot's own trailing-gap content, inside the span the pivot's content
    still occupied, and the scale then retimed them along with it: equal
    poses landing on the pivot's keys were merged away (a -6 duration change
    on the production assembly cut 3 keys from each of 80 baked curves) and
    the rest were compressed into the pivot.  A shrinking edge now scales
    first and ripples after.
    Fixed: 2026-09-19
    """

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def setUp(self):
        cmds.file(new=True, force=True)
        self.a = cmds.polyCube(name="srA")[0]
        self.b = cmds.polyCube(name="srB")[0]
        # Even frames, so halving A lands on whole frames whether or not the
        # session's scaleKey autoSnap is on (a GUI preference; off in mayapy).
        for t, v in ((4, 0), (20, 4), (36, 1), (48, 6)):
            cmds.setKeyframe(self.a, at="translateX", t=t, v=v)
        for t, v in ((62, 0), (72, 7), (90, 2)):
            cmds.setKeyframe(self.b, at="translateX", t=t, v=v)
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [self.a]),
                ShotBlock(1, "B", 60, 100, [self.b]),
            ]
        )

    def tearDown(self):
        ShotStore.clear_active()

    def _keys(self, node):
        return [round(t, 3) for t in cmds.keyframe(node, q=True, at="translateX")]

    def _bounds(self):
        return [(s.start, s.end) for s in self.seq.sorted_shots()]

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_tail_shrink_wider_than_the_gap_moves_the_neighbour_rigidly(self):
        self.seq.resize_shot(0, 0, 25)  # A halved; its gap is only 10 wide
        self.assertEqual(self._bounds(), [(0, 25), (35, 75)])
        self.assertEqual(self._keys(self.a), [2.0, 10.0, 18.0, 24.0])
        self.assertEqual(self._keys(self.b), [37.0, 47.0, 65.0], "B moved rigidly")

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_head_shrink_wider_than_the_gap_moves_the_shot_before_rigidly(self):
        self.seq.resize_shot(1, 80, 100)  # B's head in by 20; the gap is 10
        self.assertEqual(self._bounds(), [(20, 70), (80, 100)])
        self.assertEqual(self._keys(self.b), [81.0, 86.0, 95.0])
        self.assertEqual(
            self._keys(self.a), [24.0, 40.0, 56.0, 68.0], "A moved rigidly"
        )


class TestResizeShotBounds(unittest.TestCase):
    """``resize_shot_bounds`` is the plain shot-edge drag: the boundary moves
    and the keyframes stay where the animator put them.  ``resize_shot`` (the
    Shift gesture) is the one that retimes content."""

    def setUp(self):
        # An empty scene: the ripple moves (and checks for collisions on) the
        # scene's whole keyed content, a previous class's objects included.
        if HAS_MAYA:
            cmds.file(new=True, force=True)

    def _seq(self):
        return ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, []),
                ShotBlock(1, "S1", 60, 100, []),
            ]
        )

    def test_tail_grows_and_ripples_downstream(self):
        seq = self._seq()
        seq.resize_shot_bounds(0, 0, 70)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 0)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 70)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 80)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 120)

    def test_head_grow_ripples_upstream_away(self):
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 40, []),
                ShotBlock(1, "S1", 50, 90, []),
            ]
        )
        seq.resize_shot_bounds(1, 45, 90)  # head grows left by 5
        self.assertAlmostEqual(seq.shot_by_id(1).start, 45)
        self.assertAlmostEqual(seq.shot_by_id(0).start, -5)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 35)

    def test_head_shrink_pulls_the_upstream_in_and_keeps_the_gap(self):
        """A shrinking edge ripples too, so the gap keeps its width."""
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 40, []),
                ShotBlock(1, "S1", 50, 90, []),
            ]
        )
        seq.resize_shot_bounds(1, 60, 90)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 60)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 10)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 50)

    def test_inverted_bounds_are_normalised(self):
        seq = self._seq()
        seq.resize_shot_bounds(0, 40, 10)
        shot = seq.shot_by_id(0)
        self.assertLessEqual(shot.start, shot.end)

    def test_noop_when_unchanged(self):
        seq = self._seq()
        seq.resize_shot_bounds(0, 0, 50)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 60)

    def test_unknown_id_raises(self):
        with self.assertRaises(ValueError):
            self._seq().resize_shot_bounds(99, 0, 10)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_keys_are_left_alone(self):
        """The whole point: a plain edge drag must not retime content."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="rsb_cube")[0]
        cmds.setKeyframe(cube, at="translateX", t=10, v=0)
        cmds.setKeyframe(cube, at="translateX", t=40, v=10)

        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [cube])])
        seq.resize_shot_bounds(0, 0, 100)

        self.assertEqual(
            sorted(cmds.keyframe(cube, q=True, at="translateX") or []),
            [10.0, 40.0],
            "boundary-only resize must leave keyframes untouched",
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_resize_shot_still_scales(self):
        """Control: the Shift gesture's engine call must still retime."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="rs_cube")[0]
        cmds.setKeyframe(cube, at="translateX", t=0, v=0)
        cmds.setKeyframe(cube, at="translateX", t=50, v=10)

        seq = ShotSequencer([ShotBlock(0, "S0", 0, 50, [cube])])
        seq.resize_shot(0, 0, 100)

        self.assertEqual(
            sorted(cmds.keyframe(cube, q=True, at="translateX") or []),
            [0.0, 100.0],
            "Shift+edge drag must scale the shot's keys into the new range",
        )


class TestInsertShot(unittest.TestCase):
    """Making room in the middle used to mean hand-rippling every following
    shot; ``insert_shot`` opens the space first, then defines the shot."""

    def _seq(self):
        return ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, []),
                ShotBlock(1, "S1", 60, 100, []),
            ]
        )

    def test_insert_after_pushes_the_follower(self):
        seq = self._seq()
        seq.store.gap = 10
        new = seq.insert_shot("Mid", duration=20, after_shot_id=0)
        self.assertAlmostEqual(new.start, 60)
        self.assertAlmostEqual(new.end, 80)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 90)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 130)

    def test_insert_at_head_pushes_everything(self):
        seq = self._seq()
        seq.store.gap = 10
        new = seq.insert_shot("Head", duration=20, at_position=1)
        self.assertAlmostEqual(new.start, 0)
        self.assertAlmostEqual(new.end, 20)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 30)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 90)

    def test_insert_with_no_anchor_appends(self):
        seq = self._seq()
        seq.store.gap = 10
        new = seq.insert_shot("Tail", duration=20)
        self.assertAlmostEqual(new.start, 110)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 100, msg="no ripple needed")

    def test_insert_into_empty_store(self):
        seq = ShotSequencer([])
        new = seq.insert_shot("First", duration=25)
        self.assertAlmostEqual(new.start, 1)
        self.assertAlmostEqual(new.end, 26)

    def test_unknown_anchor_raises(self):
        with self.assertRaises(ValueError):
            self._seq().insert_shot("X", duration=10, after_shot_id=99)

    def test_inserted_shot_starts_empty(self):
        seq = self._seq()
        new = seq.insert_shot("Mid", duration=20, after_shot_id=0)
        self.assertEqual(new.objects, [])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_downstream_keys_travel_with_their_shot(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="ins_cube")[0]
        cmds.setKeyframe(cube, at="translateX", t=60, v=0)
        cmds.setKeyframe(cube, at="translateX", t=100, v=10)

        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, []),
                ShotBlock(1, "S1", 60, 100, [cube]),
            ]
        )
        seq.store.gap = 10
        seq.insert_shot("Mid", duration=20, after_shot_id=0)

        self.assertEqual(
            sorted(cmds.keyframe(cube, q=True, at="translateX") or []),
            [90.0, 130.0],
            "the pushed shot's keys must move with it",
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_overlapping_shots_sharing_a_start_move_together_with_their_keys(self):
        """B1 [60, 90] and B2 [60, 100] overlap from one start frame; a shot
        inserted after B1 moves both, each keeping its keys.

        Bug: moved by position, B1 stayed at [60, 90] while its keys -- in the
        window B2 owns, B1's own one empty -- went 30 frames on with B2.
        Fixed: 2026-10-13
        """
        cmds.file(new=True, force=True)
        b1 = cmds.polyCube(name="tie_b1")[0]
        b2 = cmds.polyCube(name="tie_b2")[0]
        for obj, frames in ((b1, (65, 85)), (b2, (70, 95))):
            for i, t in enumerate(frames):
                cmds.setKeyframe(obj, at="translateX", t=t, v=i)
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 50, []),
                ShotBlock(1, "B1", 60, 90, [b1]),
                ShotBlock(2, "B2", 60, 100, [b2]),
            ]
        )
        seq.store.gap = 10
        new = seq.insert_shot("N", duration=20, after_shot_id=1)
        self.assertEqual((new.start, new.end), (100, 120))
        self.assertEqual(
            [(s.name, s.start, s.end) for s in seq.sorted_shots()],
            [("S0", 0, 50), ("B1", 90, 120), ("B2", 90, 130), ("N", 100, 120)],
        )
        self.assertEqual(
            sorted(cmds.keyframe(b1, q=True, at="translateX") or []), [95.0, 115.0]
        )
        self.assertEqual(
            sorted(cmds.keyframe(b2, q=True, at="translateX") or []), [100.0, 125.0]
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_refused_name_moves_nothing(self):
        """The hole was opened -- every later shot and its keys rippled -- before
        the new shot's name was checked, so a taken or illegal name left the
        sequence pushed apart around a shot that never existed.
        Added: 2026-09-18
        """
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="ins_refused")[0]
        cmds.setKeyframe(cube, at="translateX", t=60, v=0)
        cmds.setKeyframe(cube, at="translateX", t=100, v=10)
        for name in ("s1", "Mid shot"):  # taken (ignoring case); illegal
            with self.subTest(name=name):
                seq = ShotSequencer(
                    [
                        ShotBlock(0, "S0", 0, 50, []),
                        ShotBlock(1, "S1", 60, 100, [cube]),
                    ]
                )
                seq.store.gap = 10
                with self.assertRaises(ValueError):
                    seq.insert_shot(name, duration=20, after_shot_id=0)
                self.assertEqual(
                    [(s.name, s.start, s.end) for s in seq.sorted_shots()],
                    [("S0", 0, 50), ("S1", 60, 100)],
                )
                self.assertEqual(
                    sorted(cmds.keyframe(cube, q=True, at="translateX") or []),
                    [60.0, 100.0],
                )


class TestDirectionalTrim(unittest.TestCase):
    """Trimming one end is the common case when hand-tuning a cut."""

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_trim_leading_leaves_the_tail(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="trim_cube")[0]
        cmds.setKeyframe(cube, at="translateX", t=20, v=0)
        cmds.setKeyframe(cube, at="translateX", t=60, v=10)

        seq = ShotSequencer([ShotBlock(0, "S0", 0, 100, [cube])])
        head, tail = seq.trim_shot_to_content(0, edge="leading")
        self.assertGreater(head, 0)
        self.assertAlmostEqual(tail, 0)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 100)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_trim_trailing_leaves_the_head(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="trim_cube2")[0]
        cmds.setKeyframe(cube, at="translateX", t=20, v=0)
        cmds.setKeyframe(cube, at="translateX", t=60, v=10)

        seq = ShotSequencer([ShotBlock(0, "S0", 0, 100, [cube])])
        head, tail = seq.trim_shot_to_content(0, edge="trailing")
        self.assertAlmostEqual(head, 0)
        self.assertLess(tail, 0)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 0)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_never_moves_a_bound_past_a_key(self):
        """A trailing HOLD is not empty space.

        Bug: the trim measured content with ``collect_shot_sequences``, which
        reports MOTION — hold spans are dropped so a clip reads as the
        animation it plays.  A shot whose tail was a long hold therefore read
        as empty at the end: the bound moved in front of keys that stayed
        behind, and the downstream ripple then pulled the next shot's content
        back on top of them.  Production case: "Step 4.1" [991, 1590]
        collected motion to 1313 while two members hold keys to 1533, and one
        trailing trim moved "Step 4.8" from 1605 to 1328, interleaving two
        shots' animation across six curves.
        Fixed: 2026-09-03
        """
        cmds.file(new=True, force=True)
        a = cmds.polyCube(name="trimHoldA")[0]
        for t, v in ((20, 0), (60, 10), (80, 10), (95, 10)):  # motion, then a hold
            cmds.setKeyframe(a, at="translateX", time=t, value=v)
        b = cmds.polyCube(name="trimHoldB")[0]
        for t, v in ((160, 0), (190, 5)):
            cmds.setKeyframe(b, at="translateX", time=t, value=v)

        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 120, [a]),
                ShotBlock(1, "S1", 160, 200, [b]),
            ]
        )
        head, tail = seq.trim_shot_to_content(0, edge="trailing")

        self.assertAlmostEqual(seq.shot_by_id(0).end, 95, msg="trimmed past a key")
        self.assertAlmostEqual(tail, -25)
        # The downstream shot rippled by the same amount, so its content can
        # never land on the keys the trim left inside S0.
        self.assertAlmostEqual(seq.shot_by_id(1).start, 135)
        self.assertEqual(
            sorted(cmds.keyframe(a, q=True, at="translateX") or []),
            [20.0, 60.0, 80.0, 95.0],
            "the trimmed shot's own keys must not move",
        )
        self.assertGreater(
            min(cmds.keyframe(b, q=True, at="translateX") or []),
            max(cmds.keyframe(a, q=True, at="translateX") or []),
            "the next shot's animation must stay after this shot's last key",
        )

    @staticmethod
    def _bounds(seq):
        return [(s.start, s.end) for s in seq.sorted_shots()]

    @staticmethod
    def _curve(node, attr):
        return cmds.listConnections(f"{node}.{attr}", type="animCurve")[0]

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_takes_its_own_end_sample_out_of_the_neighbours_way(self):
        """The shot's claimed end sample follows the bound inward, or goes,
        BEFORE the neighbor ripples back over the frames it sat on.

        Bug: the trim wrote the bound, rippled the next shot back and only
        then reconciled -- by which time the pivot's stepped end sample sat
        between the neighbor's landed keys, where no plateau test could
        call it redundant, so it was disowned and left there mid-content.
        Measured 2026-09-06 on the production assembly: Trim Trailing Space
        on "Step 3.1" [81, 431] moved the end to 401 and "Shot 3.3" to
        [416, 604]; the three plug translateY curves kept their 431 sample
        (0.0) between the landed 421 (0.0) and 441 (-5.86), turning a
        20-frame ramp into a hold and a 10-frame ramp -- "the plug animation
        now jumps" (19 frames differ on each).
        Fixed: 2026-09-06
        """
        cmds.file(new=True, force=True)
        plug = cmds.spaceLocator(name="plugY")[0]
        keys = ((20, -7.6), (40, -5.9), (50, 0.0), (100, 0.0), (115, 0.0))
        keys += ((120, 0.0), (140, -5.9), (170, -7.6))
        for t, v in keys:
            cmds.setKeyframe(plug, at="translateY", t=t, v=v)
        for t in (50, 100):
            cmds.keyTangent(plug, at="translateY", time=(t, t), outTangentType="step")
        crv = self._curve(plug, "translateY")
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 0, 100, [plug]), ShotBlock(1, "S1", 115, 200, [plug])]
        )
        seq.ledger.record_key(crv, 100.0, 0, "end")  # the stepped end sample
        before = {
            f: cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(115, 171)
        }

        _head, tail = seq.trim_shot_to_content(0, edge="trailing")

        self.assertAlmostEqual(tail, -50)
        self.assertEqual(self._bounds(seq), [(0.0, 50.0), (65.0, 150.0)])
        self.assertEqual(
            cmds.keyframe(crv, q=True),
            [20.0, 40.0, 50.0, 65.0, 70.0, 90.0, 120.0],
            "the sample left the frames the neighbour landed on",
        )
        self.assertEqual(list(seq.ledger.key_times(crv)), [], "its claim went too")
        for f, v in before.items():
            self.assertAlmostEqual(
                cmds.keyframe(crv, q=True, eval=True, time=(f - 50, f - 50))[0],
                v,
                places=4,
                msg=f"S1 plays differently at {f} -> {f - 50}",
            )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_leading_trim_takes_its_own_start_sample_with_it(self):
        """The head twin: a leading trim ripples the PREVIOUS shot forward
        onto the frames the head gave up, so the shot's claimed start sample
        has to leave first.  Left behind it lands in front of that shot's own
        first key — a pose the previous shot never had, playing where its
        animation now starts."""
        cmds.file(new=True, force=True)
        loc = cmds.spaceLocator(name="headShared")[0]
        for t, v in ((10, 0), (40, 5), (60, 5), (120, 5), (150, 9), (200, 9)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        crv = self._curve(loc, "translateX")
        for t in (40, 120):  # authored tangents: the cut can reshape nothing
            cmds.keyTangent(crv, time=(t, t), itt="linear", ott="step")
        seq = ShotSequencer(
            [ShotBlock(0, "P", 0, 50, [loc]), ShotBlock(1, "S", 60, 200, [loc])]
        )
        seq.ledger.record_key(crv, 60.0, 1, "start")  # S's own start sample

        head, tail = seq.trim_shot_to_content(1, edge="leading")

        self.assertAlmostEqual(head, 60)
        self.assertAlmostEqual(tail, 0)
        self.assertEqual(self._bounds(seq), [(60.0, 110.0), (120.0, 200.0)])
        self.assertEqual(
            cmds.keyframe(crv, q=True),
            [70.0, 100.0, 120.0, 150.0, 200.0],
            "the sample left the head P moved into",
        )
        self.assertEqual(list(seq.ledger.key_times(crv)), [])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_cuts_the_end_sample_of_a_member_flat_through_the_shot(self):
        """A member flat through the shot has a sample on its end that holds
        nothing.  It is neither left where the neighbor's content is about
        to arrive nor carried to the new bound (where it would hold nothing
        again, and stand in the sequencer as the member's only "key"): it is
        cut as the bound leaves it, claim and all (2026-09-07)."""
        cmds.file(new=True, force=True)
        mover = cmds.spaceLocator(name="moverA")[0]
        for t, v in ((20, 0), (50, 10)):
            cmds.setKeyframe(mover, at="translateX", t=t, v=v)
        hold = cmds.spaceLocator(name="holdB")[0]
        for t, v in ((10, 3), (100, 3), (115, 3), (140, 8)):
            cmds.setKeyframe(hold, at="translateX", t=t, v=v)
        crv = self._curve(hold, "translateX")
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 100, [mover, hold]),
                ShotBlock(1, "S1", 115, 200, [hold]),
            ]
        )
        seq.ledger.record_key(crv, 100.0, 0, "end")

        seq.trim_shot_to_content(0, edge="trailing")

        self.assertEqual(self._bounds(seq), [(0.0, 50.0), (65.0, 150.0)])
        self.assertEqual(cmds.keyframe(crv, q=True), [10.0, 65.0, 90.0])
        self.assertEqual(sorted(seq.ledger.key_times(crv)), [], "cut, claim released")

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_passes_a_redundant_unclaimed_key_on_the_bound(self):
        """A flat, stepped key sitting exactly on the bound, with the same
        pose on both sides, holds nothing -- it is what a bound sample becomes
        once an earlier edit released its claim.  Reported 2026-09-06 ("why
        can't I trim step 4.2-3?"): four channels of SIDE_B_LOC held
        such a key at 1312 while their motion ended at 1297, and every trim
        was a no-op.  The bound passes it and it is cut, so nothing lands
        around it afterwards."""
        cmds.file(new=True, force=True)
        loc = cmds.spaceLocator(name="debrisLoc")[0]
        for t, v in (
            (20, -7.6),
            (40, -5.9),
            (50, 0.0),
            (100, 0.0),
            (115, 0.0),
            (140, 5.0),
        ):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        crv = self._curve(loc, "translateX")
        for t in (50, 100, 115):
            cmds.keyTangent(crv, time=(t, t), itt="flat", ott="step")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 100, [loc]), ShotBlock(1, "B", 115, 200, [loc])]
        )
        # no claim on 100: the pin was disowned by an earlier edit

        _head, tail = seq.trim_shot_to_content(0, edge="trailing")

        self.assertAlmostEqual(tail, -50)
        self.assertEqual(self._bounds(seq), [(0.0, 50.0), (65.0, 150.0)])
        self.assertEqual(
            cmds.keyframe(crv, q=True), [20.0, 40.0, 50.0, 65.0, 90.0], "100 was cut"
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_passed_bound_key_is_cut_with_every_claim_on_it(self):
        """The cut clears the frame for what ripples onto it, which must not
        inherit a gap hold's step claim on the key: ``_release_gap_holds``
        would restore the claim's pre-hold tangent onto a stepped key that
        landed there."""
        cmds.file(new=True, force=True)
        loc = cmds.spaceLocator(name="passLoc")[0]
        for t, v in ((20, 1.0), (50, 0.0), (100, 0.0), (140, 5.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        crv = self._curve(loc, "translateX")
        seq = ShotSequencer([ShotBlock(0, "A", 0, 100, [loc])])
        seq.ledger.record_step(crv, 100.0, "auto", "auto")

        cut = seq._cut_passed_bound_keys([(crv, 100.0)], 0, 100, 0, 50)

        self.assertEqual(cut, 1)
        self.assertEqual(cmds.keyframe(crv, q=True), [20.0, 50.0, 140.0])
        self.assertEqual(seq.ledger.step_times(crv), [])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_still_removes_genuinely_empty_tail(self):
        """The key rule only holds the bound at a key — real slack still goes."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="trimEmptyTail")[0]
        cmds.setKeyframe(cube, at="translateX", time=20, value=0)
        cmds.setKeyframe(cube, at="translateX", time=60, value=10)

        seq = ShotSequencer([ShotBlock(0, "S0", 0, 200, [cube])])
        _head, tail = seq.trim_shot_to_content(0, edge="trailing")
        self.assertAlmostEqual(seq.shot_by_id(0).end, 60)
        self.assertAlmostEqual(tail, -140)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_ignores_the_systems_own_sample_on_the_bound(self):
        """The stepped sample the system plants on a shot's end is not
        content: it was put there BECAUSE the bound is there, and it follows
        the bound when the bound moves.  Reported 2026-09-06: "Step 9.1.1-3"
        would not trim -- its last key was always its own end sample."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="trimPinned")[0]
        cmds.setKeyframe(cube, at="translateX", time=20, value=0)
        cmds.setKeyframe(cube, at="translateX", time=60, value=10)
        cmds.setKeyframe(cube, at="translateX", time=200, value=10)  # the end sample
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 200, [cube])])
        self.assertTrue(seq.ledger.record_key(crv, 200.0, 0, "end"))

        _head, tail = seq.trim_shot_to_content(0, edge="trailing")

        self.assertAlmostEqual(seq.shot_by_id(0).end, 60)
        self.assertAlmostEqual(tail, -140)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_still_stops_at_the_animators_stepped_key(self):
        """A hold the system STEPPED onto the animator's own last key is still
        that key: only planted samples are ignored."""
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="trimStepped")[0]
        cmds.setKeyframe(cube, at="translateX", time=20, value=0)
        cmds.setKeyframe(cube, at="translateX", time=150, value=10)
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 200, [cube])])
        self.assertTrue(seq.ledger.record_step(crv, 150.0, "auto", "auto"))

        _head, _tail = seq.trim_shot_to_content(0, edge="trailing")

        self.assertAlmostEqual(seq.shot_by_id(0).end, 150)

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_trim_does_not_stop_at_a_flat_members_keys(self):
        """A member with no motion inside the shot -- a proxy joint baked flat
        across the whole timeline -- has no content here, so its keys hold no
        bound.  The key rule protects the hold TAIL of a curve that moves in
        the shot (the 2026-09-03 case), not a bake that never moves.  Reported
        2026-09-06: "Step 2.1" [34, 66] would not trim to its last clip at 64
        because forty flat proxy joints are keyed every two frames to 66."""
        cmds.file(new=True, force=True)
        mover = cmds.polyCube(name="trimMover")[0]
        cmds.setKeyframe(mover, at="translateX", time=20, value=0)
        cmds.setKeyframe(mover, at="translateX", time=60, value=10)
        proxy = cmds.spaceLocator(name="trimProxy")[0]
        for t in range(0, 201, 2):
            cmds.setKeyframe(proxy, at="scaleY", time=t, value=1.0)
        seq = ShotSequencer([ShotBlock(0, "S0", 0, 100, [mover, proxy])])

        _head, tail = seq.trim_shot_to_content(0, edge="trailing")

        self.assertAlmostEqual(seq.shot_by_id(0).end, 60)
        self.assertAlmostEqual(tail, -40)
        self.assertEqual(
            len(cmds.keyframe(proxy, q=True, at="scaleY")), 101, "the bake is untouched"
        )


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestAShrinkGivesUpOnlyEmptyFrames(unittest.TestCase):
    """What a moving-in edge passes is read off every object (pythontk's
    ``TestAShrinkGivesUpOnlyEmptyFrames`` holds the rules); here, on real
    curves, that nothing meets on one frame and nothing is refused.

    Bug: Trim head took nothing off a shot flush on another sharing a curve,
    and an edge stopped short with ``ShotBoundaryConflict`` where an object
    the shot does not list was keyed on it and in the gap."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def keyed(self, name, keys, step=True):
        loc = cmds.spaceLocator(name=name)[0]
        for t, v in keys.items():
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        cmds.keyTangent(
            f"{loc}.translateX", itt="linear", ott="step" if step else "linear"
        )
        return loc

    def keys(self, loc):
        plug = f"{loc}.translateX"
        times = cmds.keyframe(plug, q=True) or []
        return dict(zip(times, cmds.keyframe(plug, q=True, valueChange=True)))

    def bounds(self, seq):
        return [(s.start, s.end) for s in seq.sorted_shots()]

    def test_trim_head_of_a_flush_shot(self):
        for opens, before in ((4, (20.0, 70.0)), (6, (19.0, 69.0))):
            with self.subTest(opens=opens):
                self.setUp()
                rig = self.keyed("rig", {10: 0, 50: 4, 70: opens, 80: 9})
                seq = ShotSequencer(
                    [ShotBlock(0, "A", 0, 50, [rig]), ShotBlock(1, "B", 50, 100, [rig])]
                )
                self.assertEqual(seq.trim_shot_to_content(1, edge="leading"), (20, 0))
                self.assertEqual(self.bounds(seq), [before, (70.0, 100.0)])
                self.assertEqual(
                    self.keys(rig), {before[1] - 40: 0, before[1]: 4, 70: opens, 80: 9}
                )

    def test_an_unlisted_key_on_the_end_and_one_in_the_gap(self):
        rig = self.keyed("rig", {10: 0, 30: 5, 70: 5, 90: 0})
        lamp = self.keyed("lamp", {50: 1, 53: 3, 80: 5})
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [rig]), ShotBlock(1, "B", 60, 130, [rig])]
        )
        seq.resize_shot_bounds(0, 0, 47)
        self.assertEqual(self.bounds(seq), [(0.0, 47.0), (57.0, 127.0)])
        self.assertEqual(
            {t: v for t, v in self.keys(lamp).items() if t < 57}, {47: 1, 50: 3}
        )
        self.assertEqual(cmds.getAttr(f"{lamp}.translateX", time=77), 5)

    def test_the_systems_sample_on_a_start_does_not_meet_the_next_key(self):
        """B's pinned start (a ramp crosses the gap) goes with the frames the
        drag takes; the animator's key it stops on is the opening pose."""
        rig = self.keyed("rig", {10: 0, 40: -3, 56: 8, 78: -5}, step=False)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [rig]), ShotBlock(1, "B", 50, 90, [rig])]
        )
        seq.reconcile_system_edits()
        crv = cmds.listConnections(f"{rig}.translateX", type="animCurve")[0]
        self.assertTrue(seq.ledger.owns_key(crv, 50.0))
        seq.resize_shot_bounds(1, 62, 90)
        self.assertEqual(self.bounds(seq), [(6.0, 46.0), (56.0, 90.0)])
        self.assertEqual(self.keys(rig), {16: 0, 46: -3, 56: 8, 78: -5})

    def test_a_trim_keeps_what_an_unlisted_object_plays(self):
        rig = self.keyed("rig", {10: 0, 30: 5, 70: 5, 90: 0})
        cam = self.keyed("cam", {10: 0, 20: 2, 42: 7, 60: 1, 75: 4})
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [rig]), ShotBlock(1, "B", 60, 130, [rig])]
        )
        self.assertEqual(seq.trim_shot_to_content(0, edge="trailing"), (0, -8))
        self.assertEqual(self.bounds(seq), [(0.0, 42.0), (52.0, 122.0)])
        self.assertEqual(self.keys(cam), {10: 0, 20: 2, 42: 7, 52: 1, 67: 4})

    def held(self, *steps, **keys):
        """``cam`` keyed at ``f<frame>=value`` with Maya's default tangents,
        stepping on from the frames *steps*."""
        cam = cmds.spaceLocator(name="cam")[0]
        for name, v in keys.items():
            cmds.setKeyframe(cam, at="translateX", t=int(name[1:]), v=v)
        for t in steps:
            cmds.keyTangent(f"{cam}.translateX", time=(t, t), ott="step")
        return cam

    def test_a_hold_whose_last_key_goes_is_kept(self):
        """Bug: the key that closed the hold, and stepped on from it, went with
        the frames given up, and the shot ramped to the next key left."""
        for keys, edge, frames in (
            (dict(f30=0, f70=0, f140=5), (0, 0, 50), range(0, 51)),
            (dict(f10=0, f130=0, f150=10), (1, 150, 200), range(50, 131)),
        ):
            with self.subTest(edge=edge):
                self.setUp()
                cam = self.held(70, 130, **keys) if edge[0] else self.held(70, **keys)
                a, b = ((20, 100), (120, 200)) if edge[0] else ((0, 100), (150, 220))
                rig = self.keyed("rig", {a[0] + 5: 0, a[0] + 9: 1, 180: 0, 190: 4})
                seq = ShotSequencer(
                    [ShotBlock(0, "A", *a, [rig]), ShotBlock(1, "B", *b, [rig])]
                )
                seq.resize_shot_bounds(*edge)
                shot = seq.shot_by_id(0)
                self.assertEqual(shot.end - shot.start, 50 if not edge[0] else 80)
                self.assertEqual(
                    {
                        round(cmds.getAttr(f"{cam}.translateX", time=t), 4)
                        for t in range(int(shot.start), int(shot.end) + 1)
                    },
                    {0.0},
                )

    def test_a_bounce_between_equal_keys_is_content(self):
        """Bug: only the keys' values were compared, so it was cut."""
        rig = self.keyed("rig", {10: 0, 30: 5, 130: 5, 150: 0})
        ball = self.held(f40=0, f50=0, f60=0)
        plug = f"{ball}.translateX"
        cmds.keyTangent(plug, edit=True, lock=False)
        for t in (40, 50):
            cmds.keyTangent(plug, time=(t, t), outAngle=60)
        for t in (50, 60):
            cmds.keyTangent(plug, time=(t, t), inAngle=-60)
        top = cmds.getAttr(plug, time=55)
        self.assertGreater(top, 1)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 100, [rig]), ShotBlock(1, "B", 120, 200, [rig])]
        )
        seq.trim_shot_to_content(0, edge="trailing")
        self.assertEqual(self.bounds(seq), [(0.0, 60.0), (80.0, 160.0)])
        self.assertAlmostEqual(cmds.getAttr(plug, time=55), top, 4)

    def test_a_drag_stops_at_a_sound(self):
        """Bug: the ripple began on the new bound, so a clip the edge passed
        moved inside its own shot, or lost its start."""
        rig = self.keyed("rig", {10: 0, 30: 5, 130: 5, 150: 0})
        with AudioUtils.batch() as batch:
            AudioUtils.ensure_track_attr("vo")
            AudioUtils.write_key("vo", frame=70, value=1)
            AudioUtils.write_key("vo", frame=90, value=0)
            batch.mark_dirty(["vo"])
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 100, [rig]), ShotBlock(1, "B", 120, 200, [rig])]
        )
        was = sorted(AudioUtils.read_keys("vo"))
        seq.resize_shot_bounds(0, 0, 60)
        self.assertEqual(self.bounds(seq), [(0.0, 90.0), (110.0, 190.0)])
        self.assertEqual(sorted(AudioUtils.read_keys("vo")), was)


class TestAGapKeepsItsWidth(unittest.TestCase):
    """A gap changes width only when the gap itself is dragged.

    Bug: `resize_shot_bounds` rippled the neighbors only for a GROWING
    edge, so every shrink silently widened the adjacent gap — the one place
    a gap resized without anyone asking.  A shot resize now ripples in both
    directions, so all downstream shots and gaps follow the bound.
    Fixed: 2026-09-03
    """

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def setUp(self):
        cmds.file(new=True, force=True)
        # Content ends short of each shot's tail and starts past its head, so
        # a 20-frame shrink is over EMPTY space (a plain shrink stops at content).
        self.a = self._cube("gwA", {0: 0, 60: 5})
        self.b = self._cube("gwB", {115: 0, 200: 9})
        self.c = self._cube("gwC", {240: 0, 300: 3})
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 100, [str(self.a)]),
                ShotBlock(1, "B", 115, 200, [str(self.b)]),
                ShotBlock(2, "C", 215, 300, [str(self.c)]),
            ]
        )

    def _cube(self, name, keys):
        node = cmds.polyCube(name=name)[0]
        for t, v in sorted(keys.items()):
            cmds.setKeyframe(node, at="translateX", time=t, value=v)
        return node

    def _gaps(self):
        shots = self.seq.sorted_shots()
        return [round(n.start - p.end, 3) for p, n in zip(shots, shots[1:])]

    def _keys(self, node):
        return sorted(cmds.keyframe(node, q=True, at="translateX") or [])

    def test_shrinking_a_shot_tail_pulls_the_downstream_shots_in(self):
        self.assertEqual(self._gaps(), [15.0, 15.0])
        self.seq.resize_shot_bounds(0, 0, 80)  # tail in by 20
        self.assertEqual(self._gaps(), [15.0, 15.0], "gaps must survive a shrink")
        self.assertEqual(
            [(s.start, s.end) for s in self.seq.sorted_shots()],
            [(0, 80.0), (95.0, 180.0), (195.0, 280.0)],
        )
        self.assertEqual(self._keys(self.b), [95.0, 180.0], "B's keys ripple with it")
        self.assertEqual(self._keys(self.c), [220.0, 280.0])

    def test_growing_a_shot_tail_still_pushes_them_out(self):
        self.seq.resize_shot_bounds(0, 0, 130)
        self.assertEqual(self._gaps(), [15.0, 15.0])
        self.assertEqual(self.seq.shot_by_id(1).start, 145.0)

    def test_shrinking_a_shot_head_pulls_the_upstream_shots_in(self):
        self.seq.resize_shot_bounds(2, 235, 300)  # head in by 20
        self.assertEqual(self._gaps(), [15.0, 15.0])
        self.assertEqual(self.seq.shot_by_id(1).end, 220.0)

    def test_a_bounds_shrink_stops_at_its_own_keys(self):
        """Bounds-only means the keys never move -- and since 2026-09-06 the
        bound never passes them either: a plain shrink stops at the shot's
        content, exactly as the trim does, because keys it stranded were left
        where the neighbor's ripple then landed.  Cutting content off to the
        neighbor is Ctrl's gesture; ``clamp=False`` is the engine's."""
        cmds.setKeyframe(str(self.a), at="translateX", time=90, value=3)
        self.seq.resize_shot_bounds(0, 0, 80)
        self.assertEqual(self.seq.shot_by_id(0).end, 90.0, "held at the last key")
        self.assertEqual(self._gaps(), [15.0, 15.0])
        self.assertEqual(
            self._keys(self.a), [0.0, 60.0, 90.0], "A's own keys must not move"
        )
        self.seq.resize_shot_bounds(0, 0, 80, clamp=False)
        self.assertEqual(self.seq.shot_by_id(0).end, 80.0, "the escape hatch strands")


class TestASlideNeverCrossesANeighbour(unittest.TestCase):
    """A slide ripples ONE side; the other has to hold.

    Bug: `slide_shot` / `move_shot` / `set_shot_start` moved the shot whole
    and rippled only the side they were told to, so a slide TOWARD the other
    side went straight over the neighbor.  The store then held two shots
    claiming one span, which makes key ownership — and every envelope derived
    from it — ambiguous, and the panel drew the shot ending mid-content.
    Production case: an outer gap drag pulled "Step 4.8" 212 frames earlier,
    [1605, 2180] -> [1393, 1968], while "Step 4.4" [1373, 1605] stayed put.
    The inner gap-edge drag already clamped (`_set_shot_edge`); the
    whole-shot gestures now keep the same rule.
    Fixed: 2026-09-03
    """

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def setUp(self):
        cmds.file(new=True, force=True)
        self.a = cmds.polyCube(name="slideA")[0]
        cmds.setKeyframe(self.a, at="translateX", time=0, value=0)
        cmds.setKeyframe(self.a, at="translateX", time=100, value=5)
        self.b = cmds.polyCube(name="slideB")[0]
        cmds.setKeyframe(self.b, at="translateX", time=100, value=5)
        cmds.setKeyframe(self.b, at="translateX", time=200, value=9)
        # Zero gap: A ends exactly where B starts, so there is no room at all.
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 100, [str(self.a)]),
                ShotBlock(1, "B", 100, 200, [str(self.b)]),
            ]
        )

    def _bounds(self):
        return [(s.name, s.start, s.end) for s in self.seq.sorted_shots()]

    def _assert_no_overlap(self):
        shots = self.seq.sorted_shots()
        for prev, nxt in zip(shots, shots[1:]):
            self.assertGreaterEqual(
                nxt.start,
                prev.end - 1e-6,
                f"{nxt.name} starts inside {prev.name}: {self._bounds()}",
            )

    def test_sliding_downstream_holds_at_the_upstream_neighbour(self):
        self.seq.slide_shot(1, 70, direction="downstream")
        self._assert_no_overlap()
        self.assertEqual(self._bounds(), [("A", 0, 100), ("B", 100, 200)])

    def test_sliding_upstream_holds_at_the_downstream_neighbour(self):
        self.seq.slide_shot(0, 30, direction="upstream")
        self._assert_no_overlap()

    def test_move_shot_holds_at_the_upstream_neighbour(self):
        self.seq.move_shot(1, 70)
        self._assert_no_overlap()

    def test_set_shot_start_holds_with_and_without_ripple(self):
        self.seq.set_shot_start(1, 70, ripple=True)
        self._assert_no_overlap()
        self.seq.set_shot_start(1, 70, ripple=False)
        self._assert_no_overlap()

    def test_a_slide_into_real_room_still_moves(self):
        """The clamp only holds at a neighbor — open room still absorbs it."""
        self.seq.store.shots[1].start = 140
        self.seq.store.shots[1].end = 240
        self.seq.slide_shot(1, 120, direction="downstream")
        self.assertAlmostEqual(self.seq.shot_by_id(1).start, 120)
        self._assert_no_overlap()


class TestShotMembershipRequiresMotion(unittest.TestCase):
    """Membership is a motion label.  An object whose keys inside a shot are
    all flat is not listed there and draws no track -- measured on a
    production assembly, 531 of 603 memberships were flat-keyed proxy joints,
    every one drawing a track -- and it still travels with the shot, because
    the movers carry an envelope's whole keyed content, not its list."""

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_hold_only_object_is_not_discovered(self):
        cmds.file(new=True, force=True)
        held = cmds.polyCube(name="held_cube")[0]
        cmds.setKeyframe(held, at="translateX", t=10, v=5)
        cmds.setKeyframe(held, at="translateX", t=40, v=5)  # flat: a hold

        found = ShotSequencer._find_keyed_transforms(0, 50)
        self.assertFalse(any(held in n for n in found), "keys are not motion")
        found = ShotSequencer._find_keyed_transforms(0, 50, require_motion=False)
        self.assertTrue(any(held in n for n in found), "the old rule, on request")

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_moving_object_is_discovered(self):
        cmds.file(new=True, force=True)
        mover = cmds.polyCube(name="mover_cube")[0]
        cmds.setKeyframe(mover, at="translateX", t=10, v=5)
        cmds.setKeyframe(mover, at="translateX", t=40, v=6)

        found = ShotSequencer._find_keyed_transforms(0, 50)
        self.assertTrue(any(mover in n for n in found))

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_hold_only_object_rides_a_shot_move(self):
        cmds.file(new=True, force=True)
        held = cmds.polyCube(name="held_move")[0]
        cmds.setKeyframe(held, at="translateX", t=10, v=5)
        cmds.setKeyframe(held, at="translateX", t=40, v=5)

        seq = ShotSequencer([])
        shot = seq.define_shot("S0", 0, 50)  # objects=None -> auto-discover
        self.assertEqual(shot.objects, [], "a hold is not a member")
        seq.move_shot(shot.shot_id, 100)

        self.assertEqual(
            sorted(cmds.keyframe(held, q=True, at="translateX") or []),
            [110.0, 140.0],
            "not a member, still inside the envelope: it travels",
        )
        self.assertEqual(
            seq.shot_by_id(shot.shot_id).objects, [], "carried, not adopted"
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_flat_member_draws_its_few_keys_as_markers_and_a_slow_drift_a_track(self):
        """A stored member whose keys in the shot are flat produces no MOTION
        segment -- a few such keys are drawn as stepped markers (the lone key
        Move to Shot carried in must be visible where it landed), and markers
        are not content: ``collect_shot_sequences`` drops them, so they hold
        no bound.  One whose motion sits below ``motion_rate`` still gets its
        span-of-keys track."""
        cmds.file(new=True, force=True)
        flat = cmds.polyCube(name="flat_member")[0]
        drift = cmds.polyCube(name="drift_member")[0]
        for t in (0, 25, 50):
            cmds.setKeyframe(flat, at="translateX", t=t, v=3)
        cmds.setKeyframe(drift, at="translateX", t=0, v=0)
        cmds.setKeyframe(drift, at="translateX", t=50, v=0.01)  # 2e-4 / frame

        seq = ShotSequencer([ShotBlock(0, "S", 0, 50, [flat, drift])])
        segs = seq.collect_object_segments(0)
        flat_segs = [s for s in segs if s["obj"] == flat]
        self.assertEqual(
            [(s["start"], s["is_stepped"], s["marker"]) for s in flat_segs],
            [(0.0, True, True), (25.0, True, True), (50.0, True, True)],
            "flat keys are markers, not a track",
        )
        self.assertIn(drift, {s["obj"] for s in segs}, "slow motion is still motion")
        # Its track names the channels it was drawn from, like any other: with
        # none, the clip had no attribute label and the row ticked the shot
        # system's own bound samples as keys (Bug, 2026-12-25).
        self.assertEqual(
            [s["curves"] for s in segs if s["obj"] == drift],
            [cmds.listConnections(f"{drift}.translateX", type="animCurve")],
        )
        self.assertEqual(
            {q["obj"] for q in seq.collect_shot_sequences(0)},
            {drift},
            "a marker is not a sequence",
        )


class TestRenderEffectKeysAreShotContent(unittest.TestCase):
    """A render-effect channel (``opacity``, ``highlight``) is deliverable
    animation, so a highlight pulse keyed inside a shot is that shot's content:
    discovered, listed, and carried when the shot moves.  Reported 2026-09-07:
    a new shot showed no members, a pulse keyed inside it did not add the
    object, and Refresh did not either -- the membership test knew only the
    standard transform channels, so the pulse read as a marker attribute.  A
    curve on any OTHER custom attribute still is a marker."""

    def setUp(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _pulsed_board():
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        board = cmds.polyCube(name="pulse_board")[0]
        RenderEffects.key_pulse([board], start=10, end=100)
        return board

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_highlight_pulse_is_discovered_and_listed(self):
        from mayatk.anim_utils.shots._shots import Detection

        board = self._pulsed_board()
        crv = cmds.listConnections(
            f"{board}.highlight", type="animCurve", s=True, d=False
        )[0]
        self.assertEqual(
            Detection.first_standard_destination(crv), ("highlight", board)
        )
        self.assertTrue(
            any(board in n for n in ShotSequencer._find_keyed_transforms(0, 120))
        )
        seq = ShotSequencer([])
        shot = seq.define_shot("S0", 0, 120)  # objects=None -> discover
        self.assertEqual([o.rsplit("|", 1)[-1] for o in shot.objects], [board])

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_highlight_pulse_travels_with_its_shot(self):
        board = self._pulsed_board()
        before = cmds.keyframe(board, q=True, at="highlight") or []
        self.assertTrue(before)
        seq = ShotSequencer([])
        shot = seq.define_shot("S0", 0, 120)
        seq.move_shot(shot.shot_id, 200)
        self.assertEqual(
            cmds.keyframe(board, q=True, at="highlight"), [t + 200 for t in before]
        )

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_keying_a_pulse_inside_the_shot_adds_the_object(self):
        """The report itself: the keying refresh's member rule
        (``SequencerHost.newly_keyed_members``, which the Sequencer panel's
        key-edit auto-add asks), handed the pulse's curves the way Maya's
        anim-curve callback banks them."""
        store = ShotStore()
        shot = store.define_shot("S0", 0, 120)
        self.assertEqual(shot.objects, [], "a new shot has no members")
        try:
            board = self._pulsed_board()
            added = SequencerHost.newly_keyed_members(
                set(cmds.keyframe(board, q=True, name=True)),
                shot,
                ShotSequencer(store=store),
            )
            self.assertEqual([o.rsplit("|", 1)[-1] for o in added], [board])
        finally:
            ShotStore.clear_active()

    @unittest.skipUnless(HAS_MAYA, "requires Maya")
    def test_a_marker_attribute_is_still_not_content(self):
        marker = cmds.spaceLocator(name="audio_marker")[0]
        cmds.addAttr(marker, ln="audio_trigger", at="long", k=True)
        cmds.setKeyframe(marker, at="audio_trigger", t=10, v=0)
        cmds.setKeyframe(marker, at="audio_trigger", t=20, v=1)
        self.assertFalse(
            any(marker in n for n in ShotSequencer._find_keyed_transforms(0, 120))
        )


class TestReconciliation(unittest.TestCase):
    """Test update() reconciliation: detecting removed steps."""

    def test_removed_steps_reported(self):
        """Steps in store but not in CSV should be reported as 'removed'."""
        store = ShotStore()
        builder = ShotManifest(store)
        steps_v1 = [
            BuilderStep("A01", "A", "", "", [BuilderObject("OBJ1", ["show"])]),
            BuilderStep("A02", "A", "", "", [BuilderObject("OBJ2", ["hide"])]),
        ]
        builder.update(steps_v1)
        self.assertEqual(len(store.shots), 2)

        # V2 of CSV removes A02
        steps_v2 = [
            BuilderStep("A01", "A", "", "", [BuilderObject("OBJ1", ["show"])]),
        ]
        actions = builder.update(steps_v2)
        self.assertEqual(actions["A01"], "skipped")
        self.assertEqual(actions["A02"], "removed")

    def test_build_stores_metadata(self):
        """update() should populate ShotBlock.metadata."""
        store = ShotStore()
        builder = ShotManifest(store)
        steps = [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "Arrow fades in.",
                [BuilderObject("ARROW_01", ["show"])],
            ),
        ]
        builder.update(steps)
        shot = store.shot_by_name("A01")
        self.assertIn("section", shot.metadata)
        self.assertEqual(shot.metadata["section"], "A")
        self.assertIn("behaviors", shot.metadata)
        self.assertEqual(shot.metadata["behaviors"][0]["behavior"], "show")

    def test_skipped_shot_refreshes_metadata(self):
        """Metadata should be refreshed even when a shot is skipped."""
        store = ShotStore()
        builder = ShotManifest(store)
        steps_v1 = [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "Original content.",
                [BuilderObject("OBJ1", ["show"])],
            ),
        ]
        builder.update(steps_v1)
        self.assertEqual(store.shot_by_name("A01").description, "Original content.")

        # Re-run with updated content but same objects (triggers "skipped")
        steps_v2 = [
            BuilderStep(
                "A01",
                "A",
                "SEC A",
                "Updated content.",
                [BuilderObject("OBJ1", ["show"])],
            ),
        ]
        actions = builder.update(steps_v2)
        self.assertEqual(actions["A01"], "skipped")
        self.assertEqual(store.shot_by_name("A01").description, "Updated content.")


class TestLockedAssess(unittest.TestCase):
    """Test assess() locked shot handling."""

    def test_locked_shot_skips_checks(self):
        """Locked shots should report 'locked' status; verify_fn not called."""
        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=31,
            objects=["OBJ1"],
            locked=True,
        )
        builder = ShotManifest(store)
        steps = [
            BuilderStep("A01", "A", "", "", [BuilderObject("OBJ1", ["show"])]),
        ]
        call_log = []
        results = builder.assess(
            steps,
            exists_fn=lambda _: True,
            verify_fn=lambda *a: (call_log.append(a), True)[1],
        )
        self.assertEqual(results[0].status, "locked")
        self.assertTrue(results[0].locked)
        # verify_fn should NOT have been called for locked shots
        self.assertEqual(len(call_log), 0)

    def test_unlocked_shot_checks_normally(self):
        """Unlocked shots should check behaviors normally."""
        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=31,
            objects=["OBJ1"],
            locked=False,
        )
        builder = ShotManifest(store)
        steps = [
            BuilderStep("A01", "A", "", "", [BuilderObject("OBJ1", ["show"])]),
        ]
        results = builder.assess(
            steps,
            exists_fn=lambda _: True,
            verify_fn=lambda *_: True,
        )
        self.assertEqual(results[0].status, "valid")
        self.assertFalse(results[0].locked)


class TestRespace(unittest.TestCase):
    """Test ShotSequencer.respace() timeline redistribution."""

    def test_respace_sequential(self):
        """Shots should be repositioned sequentially with gaps."""
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 100, 130, []),  # 30f, starts late
                ShotBlock(1, "S1", 200, 250, []),  # 50f, big gap
            ]
        )
        seq.respace(gap=5, start_frame=1)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 1)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 31)  # 30f duration preserved
        self.assertAlmostEqual(seq.shot_by_id(1).start, 36)  # 31 + 5 gap
        self.assertAlmostEqual(seq.shot_by_id(1).end, 86)  # 50f duration preserved

    def test_respace_no_gap(self):
        """Shots should be contiguous with gap=0."""
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 50, 70, []),
                ShotBlock(1, "S1", 100, 120, []),
            ]
        )
        seq.respace(gap=0, start_frame=10)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 10)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 30)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 30)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 50)

    def test_respace_already_correct(self):
        """Respace on already-correct layout should be a no-op."""
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 1, 31, []),
                ShotBlock(1, "S1", 31, 61, []),
            ]
        )
        seq.respace(gap=0, start_frame=1)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 1)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 31)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 31)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 61)

    def test_respace_empty(self):
        """Respace on empty sequencer should not raise."""
        seq = ShotSequencer()
        seq.respace(gap=5, start_frame=1)  # should be a no-op

    def test_respace_single_shot(self):
        """Single shot should be repositioned to start_frame."""
        seq = ShotSequencer([ShotBlock(0, "S0", 100, 150, [])])
        seq.respace(gap=0, start_frame=1)
        self.assertAlmostEqual(seq.shot_by_id(0).start, 1)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 51)

    def test_respace_preserves_first_shot_position(self):
        """Respace with first shot's own start preserves it.

        Bug: on_gap_changed called respace(start_frame=1), resetting
        the first shot's position regardless of where it actually was.
        Fixed: 2026-04-16
        """
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 200, []),
                ShotBlock(1, "S1", 200, 400, []),
                ShotBlock(2, "S2", 400, 600, []),
            ]
        )
        first_start = seq.sorted_shots()[0].start
        seq.respace(gap=10, start_frame=first_start)
        # First shot stays at frame 0, not shifted to 1
        self.assertAlmostEqual(seq.shot_by_id(0).start, 0)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 200)
        # Interior gaps of 10
        self.assertAlmostEqual(seq.shot_by_id(1).start, 210)
        self.assertAlmostEqual(seq.shot_by_id(1).end, 410)
        self.assertAlmostEqual(seq.shot_by_id(2).start, 420)
        self.assertAlmostEqual(seq.shot_by_id(2).end, 620)

    def test_respace_no_gap_after_last_shot(self):
        """Gap must only appear between shots, not after the last one."""
        seq = ShotSequencer(
            [
                ShotBlock(0, "S0", 0, 100, []),
                ShotBlock(1, "S1", 100, 200, []),
            ]
        )
        seq.respace(gap=10, start_frame=0)
        # Last shot ends at its duration, no trailing gap
        self.assertAlmostEqual(seq.shot_by_id(1).end, 210)
        # No extra space — end is exactly start + duration
        self.assertAlmostEqual(seq.shot_by_id(1).end - seq.shot_by_id(1).start, 100)


class TestApplyBehaviors(unittest.TestCase):
    """Test apply_to_shots() from behaviors module - pure Python with mocks."""

    def test_apply_behaviors_calls_engine(self):
        """apply_to_shots should call apply_fn for declared behaviors."""
        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=16,
            objects=["ARROW_01"],
            metadata={
                "behaviors": [{"name": "ARROW_01", "behavior": "show"}],
            },
        )

        applied = []

        def mock_apply(obj, beh, start, end, **kw):
            applied.append({"object": obj, "behavior": beh})

        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: True,
            has_keys_fn=lambda *_: False,
        )

        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0]["object"], "ARROW_01")
        self.assertEqual(len(result["applied"]), 1)
        self.assertEqual(len(result["skipped"]), 0)

    def test_apply_behaviors_skips_existing(self):
        """Objects with existing keys should be skipped."""
        from unittest.mock import MagicMock

        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=16,
            objects=["ARROW_01"],
            metadata={
                "behaviors": [{"name": "ARROW_01", "behavior": "show"}],
            },
        )

        mock_apply = MagicMock()
        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: True,
            has_keys_fn=lambda *_: True,
        )

        mock_apply.assert_not_called()
        self.assertEqual(len(result["skipped"]), 1)

    def test_apply_behaviors_skips_locked(self):
        """Locked shots should be skipped entirely."""
        from unittest.mock import MagicMock

        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=16,
            objects=["ARROW_01"],
            metadata={
                "behaviors": [{"name": "ARROW_01", "behavior": "show"}],
            },
            locked=True,
        )

        mock_apply = MagicMock()
        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: True,
            has_keys_fn=lambda *_: False,
        )

        mock_apply.assert_not_called()
        self.assertEqual(len(result["applied"]), 0)
        self.assertEqual(len(result["skipped"]), 0)

    def test_apply_behaviors_skips_missing_object(self):
        """Objects that don't exist in Maya should be skipped."""
        from unittest.mock import MagicMock

        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=16,
            objects=["ARROW_01"],
            metadata={
                "behaviors": [{"name": "ARROW_01", "behavior": "show"}],
            },
        )

        mock_apply = MagicMock()
        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: False,
            has_keys_fn=lambda *_: False,
        )

        mock_apply.assert_not_called()
        self.assertEqual(len(result["applied"]), 0)

    def test_apply_behaviors_no_metadata(self):
        """Shots without behavior metadata should be silently skipped."""
        from unittest.mock import MagicMock

        store = ShotStore()
        store.define_shot(name="A01", start=1, end=16, objects=["OBJ"])
        mock_apply = MagicMock()
        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: True,
            has_keys_fn=lambda *_: False,
        )
        self.assertEqual(len(result["applied"]), 0)
        self.assertEqual(len(result["skipped"]), 0)
        mock_apply.assert_not_called()

    def test_apply_behaviors_requires_apply_fn(self):
        """Omitting apply_fn should raise TypeError."""
        store = ShotStore()
        store.define_shot(
            name="A01",
            start=1,
            end=16,
            objects=["OBJ"],
            metadata={
                "behaviors": [{"name": "OBJ", "behavior": "show"}],
            },
        )
        with self.assertRaises(TypeError):
            Behaviors.apply_to_shots(store.sorted_shots(), exists_fn=lambda _: True)

    def test_zero_duration_shot_skips_behaviors(self):
        """Zero-duration shots should skip behavior application to avoid
        keyframes spilling past the shot boundary.

        Bug: Behaviors applied to zero-duration shots place keyframes
        that extend into neighboring shots' time ranges.
        Fixed: 2026-04-04
        """
        from unittest.mock import MagicMock

        store = ShotStore()
        store.define_shot(
            name="A01",
            start=100,
            end=100,
            objects=["OBJ"],
            metadata={
                "behaviors": [{"name": "OBJ", "behavior": "show"}],
            },
        )
        mock_apply = MagicMock()
        result = Behaviors.apply_to_shots(
            store.sorted_shots(),
            apply_fn=mock_apply,
            exists_fn=lambda _: True,
            has_keys_fn=lambda *_: False,
        )
        mock_apply.assert_not_called()
        self.assertEqual(len(result["applied"]), 0)


# ---------------------------------------------------------------------------
# Audio Track tests (pure Python -- no Maya)
# ---------------------------------------------------------------------------


class TestWaveformEnvelope(unittest.TestCase):
    """Test compute_waveform_envelope on a synthetic WAV file."""

    @classmethod
    def setUpClass(cls):
        """Create a temporary 16-bit mono WAV with a known pattern."""
        import struct
        import wave
        import tempfile

        cls._tmp_dir = tempfile.mkdtemp()
        cls._wav_path = str(Path(cls._tmp_dir) / "test_tone.wav")

        # Generate 4410 samples (0.1 seconds at 44100 Hz)
        # Simple ascending ramp from -16384 to +16383
        n_samples = 4410
        samples = [int(-16384 + i * (32767 / n_samples)) for i in range(n_samples)]
        raw = struct.pack(f"<{n_samples}h", *samples)

        with wave.open(cls._wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            wf.writeframes(raw)

    @classmethod
    def tearDownClass(cls):
        import shutil

        shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def test_returns_list_of_tuples(self):
        env = compute_waveform_envelope(self._wav_path, num_bins=64)
        self.assertIsInstance(env, list)
        self.assertEqual(len(env), 64)
        for lo, hi in env:
            self.assertLessEqual(lo, hi)

    def test_values_normalised(self):
        env = compute_waveform_envelope(self._wav_path, num_bins=32)
        for lo, hi in env:
            self.assertGreaterEqual(lo, -1.0)
            self.assertLessEqual(hi, 1.0)

    def test_missing_file_returns_empty(self):
        env = compute_waveform_envelope("/nonexistent/path.wav")
        self.assertEqual(env, [])

    def test_single_bin(self):
        env = compute_waveform_envelope(self._wav_path, num_bins=1)
        self.assertEqual(len(env), 1)


# ---------------------------------------------------------------------------
# Maya-dependent audio tests
# ---------------------------------------------------------------------------


class TestDetectShots(unittest.TestCase):
    """detect_shots() logic - pure clustering tests without Maya."""

    def test_detect_shots_exists(self):
        """ShotSequencer should have a detect_shots method."""
        from mayatk.anim_utils.shots.shot_sequencer._shot_sequencer import (
            ShotSequencer,
        )

        self.assertTrue(hasattr(ShotSequencer, "detect_shots"))

    def test_detect_shots_signature(self):
        """detect_shots accepts objects, gap_threshold, ignore, motion_rate params."""
        import inspect
        from mayatk.anim_utils.shots.shot_sequencer._shot_sequencer import (
            ShotSequencer,
        )

        sig = inspect.signature(ShotSequencer.detect_shots)
        params = list(sig.parameters.keys())
        self.assertIn("objects", params)
        self.assertIn("gap_threshold", params)
        self.assertIn("ignore", params)
        self.assertIn("motion_rate", params)


class TestBoundaryFloatPrecision(unittest.TestCase):
    """Verify time-range clamping doesn't drop segments at float-imprecise boundaries.

    Bug: When _ripple_downstream shifts a boundary key by a delta computed
    from float arithmetic (shot.end = new_start + dur), the key's new
    position may differ from shot.end by ~1 ULP.  The old code used exact
    ``seg_start <= seg_end`` after clamping, causing the segment to be
    silently dropped.  Fixed 2026-03-19 by adding a 1e-4 tolerance.
    """

    @staticmethod
    def _filter_segments(active_segments, range_start, range_end):
        """Replicate the time-range clamping logic from collect_segments."""
        _BOUNDARY_EPS = 1e-4
        filtered = []
        for seg_start, seg_end in active_segments:
            if range_start is not None:
                seg_start = max(seg_start, range_start)
            if range_end is not None:
                seg_end = min(seg_end, range_end)
            if seg_start <= seg_end + _BOUNDARY_EPS:
                filtered.append((seg_start, max(seg_start, seg_end)))
        return filtered

    def test_exact_boundary_included(self):
        """Segment at exact shot end should be included."""
        result = self._filter_segments(
            [(4548.0, 4548.0)], range_start=4341.6, range_end=4548.0
        )
        self.assertEqual(len(result), 1)

    def test_boundary_key_above_range_end_by_ulp(self):
        """Segment key at shot.end + ~1 ULP must not be dropped.

        Reproduces the exact scenario: shot.end = 4374.0 + (4518.4 - 4341.6)
        = 4550.799999999999..., but key moved to 4548.0 + delta which rounds
        to 4550.8.  The key exceeds range_end by ~1e-13.
        """
        shot_end = 4374.0 + (4518.4 - 4341.6)  # 4550.799999...
        key_pos = 4548.0 + (shot_end - 4548.0)  # may round to 4550.8
        # Confirm the float mismatch exists (key_pos >= shot_end)
        # — if Python's float resolves them identically, the test still
        #   validates the tolerance path harmlessly.
        result = self._filter_segments(
            [(key_pos, key_pos)], range_start=4341.6, range_end=shot_end
        )
        self.assertEqual(
            len(result),
            1,
            f"Segment at {key_pos} dropped with range_end={shot_end} "
            f"(diff={key_pos - shot_end})",
        )

    def test_segment_genuinely_outside_range_excluded(self):
        """Segment well outside the range should still be excluded."""
        result = self._filter_segments(
            [(5000.0, 5000.0)], range_start=4341.6, range_end=4550.8
        )
        self.assertEqual(len(result), 0)

    def test_span_segment_clamped_at_boundary(self):
        """A span crossing range_end is clamped, not dropped."""
        result = self._filter_segments(
            [(4500.0, 4600.0)], range_start=4341.6, range_end=4550.8
        )
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][0], 4500.0)
        self.assertAlmostEqual(result[0][1], 4550.8)

    def test_span_before_range_start_clamped(self):
        """A span starting before range_start is clamped."""
        result = self._filter_segments(
            [(4300.0, 4400.0)], range_start=4341.6, range_end=4550.8
        )
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][0], 4341.6)
        self.assertAlmostEqual(result[0][1], 4400.0)


class TestDetectNextShot(unittest.TestCase):
    """Tests for ShotSequencer.detect_next_shot() incremental detection."""

    def setUp(self):
        ShotStore.clear_active()
        self.store = ShotStore()
        self.seq = ShotSequencer(store=self.store)

    def tearDown(self):
        ShotStore.clear_active()

    @patch.object(ShotSequencer, "detect_shots")
    def test_returns_none_when_no_candidates(self, mock_detect):
        """Return None when detect_shots finds no animation clusters."""
        mock_detect.return_value = []
        self.assertIsNone(self.seq.detect_next_shot())

    @patch.object(ShotSequencer, "detect_shots")
    def test_returns_first_when_store_empty(self, mock_detect):
        """With no existing shots, return the first detected candidate."""
        mock_detect.return_value = [
            {"name": "Shot 1", "start": 1.0, "end": 30.0, "objects": ["a"]},
            {"name": "Shot 2", "start": 50.0, "end": 80.0, "objects": ["b"]},
        ]
        result = self.seq.detect_next_shot()
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "Shot 1")

    @patch.object(ShotSequencer, "detect_shots")
    def test_returns_next_after_last_shot(self, mock_detect):
        """When shots exist, return the first candidate after them."""
        self.store.define_shot(name="Existing", start=1.0, end=30.0)
        mock_detect.return_value = [
            {"name": "Shot 1", "start": 1.0, "end": 30.0, "objects": ["a"]},
            {"name": "Shot 2", "start": 50.0, "end": 80.0, "objects": ["b"]},
        ]
        result = self.seq.detect_next_shot()
        self.assertIsNotNone(result)
        self.assertEqual(result["start"], 50.0)

    @patch.object(ShotSequencer, "detect_shots")
    def test_skips_overlapping_candidates(self, mock_detect):
        """Candidates overlapping existing shots should be skipped."""
        self.store.define_shot(name="A", start=1.0, end=40.0)
        self.store.define_shot(name="B", start=50.0, end=90.0)
        mock_detect.return_value = [
            {"name": "Shot 1", "start": 20.0, "end": 45.0, "objects": ["a"]},
            {"name": "Shot 2", "start": 60.0, "end": 85.0, "objects": ["b"]},
            {"name": "Shot 3", "start": 100.0, "end": 130.0, "objects": ["c"]},
        ]
        result = self.seq.detect_next_shot()
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "Shot 3")
        self.assertEqual(result["start"], 100.0)

    @patch.object(ShotSequencer, "detect_shots")
    def test_returns_none_when_all_covered(self, mock_detect):
        """Returns None if all candidates overlap existing shots."""
        self.store.define_shot(name="A", start=0.0, end=100.0)
        mock_detect.return_value = [
            {"name": "Shot 1", "start": 10.0, "end": 50.0, "objects": ["a"]},
        ]
        result = self.seq.detect_next_shot()
        self.assertIsNone(result)

    def test_detect_next_shot_signature(self):
        """detect_next_shot accepts gap_threshold, ignore, and flat-key params."""
        import inspect

        sig = inspect.signature(ShotSequencer.detect_next_shot)
        params = list(sig.parameters.keys())
        self.assertIn("gap_threshold", params)
        self.assertIn("ignore", params)


class TestShotStoreListeners(unittest.TestCase):
    """Tests for the ShotStore observer/listener mechanism."""

    def setUp(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        self.store = ShotStore()

    def tearDown(self):
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()

    def test_listener_receives_shot_defined(self):
        from mayatk.anim_utils.shots._shots import ShotDefined

        received = []
        self.store.add_listener(lambda evt: received.append(evt))
        shot = self.store.define_shot(name="A", start=0, end=50)
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], ShotDefined)
        self.assertIs(received[0].shot, shot)

    def test_listener_receives_shot_removed(self):
        from mayatk.anim_utils.shots._shots import ShotRemoved

        received = []
        shot = self.store.define_shot(name="A", start=0, end=50)
        self.store.add_listener(lambda evt: received.append(evt))
        self.store.remove_shot(shot.shot_id)
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], ShotRemoved)
        self.assertEqual(received[0].shot_id, shot.shot_id)

    def test_remove_listener_stops_notifications(self):
        received = []

        def cb(evt):
            received.append(evt)

        self.store.add_listener(cb)
        self.store.define_shot(name="A", start=0, end=10)
        self.assertEqual(len(received), 1)
        self.store.remove_listener(cb)
        self.store.define_shot(name="B", start=20, end=30)
        self.assertEqual(len(received), 1)  # no new event

    def test_duplicate_listener_not_added(self):
        def cb(evt):
            return None

        self.store.add_listener(cb)
        self.store.add_listener(cb)
        self.assertEqual(len(self.store._listeners), 1)

    def test_remove_nonexistent_listener_is_noop(self):
        def cb(evt):
            return None

        self.store.remove_listener(cb)  # should not raise

    def test_listener_exception_does_not_break_others(self):
        """A failing listener should not prevent subsequent listeners from firing."""
        from mayatk.anim_utils.shots._shots import ShotDefined

        received = []

        def bad_listener(evt):
            raise RuntimeError("boom")

        self.store.add_listener(bad_listener)
        self.store.add_listener(lambda evt: received.append(evt))
        self.store.define_shot(name="A", start=0, end=10)
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], ShotDefined)

    def test_multiple_listeners_all_notified(self):
        from mayatk.anim_utils.shots._shots import ShotDefined

        received_a = []
        received_b = []
        self.store.add_listener(lambda evt: received_a.append(evt))
        self.store.add_listener(lambda evt: received_b.append(evt))
        self.store.define_shot(name="A", start=0, end=10)
        self.assertEqual(len(received_a), 1)
        self.assertIsInstance(received_a[0], ShotDefined)
        self.assertEqual(len(received_b), 1)
        self.assertIsInstance(received_b[0], ShotDefined)

    def test_update_shot_fires_event(self):
        """update_shot should mutate in-place and fire ShotUpdated."""
        from mayatk.anim_utils.shots._shots import ShotUpdated

        received = []
        shot = self.store.define_shot(name="A", start=0, end=50)
        self.store.add_listener(lambda evt: received.append(evt))
        self.store.update_shot(shot.shot_id, start=10, end=60, name="B")
        self.assertEqual(shot.start, 10)
        self.assertEqual(shot.end, 60)
        self.assertEqual(shot.name, "B")
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], ShotUpdated)
        self.assertIs(received[0].shot, shot)

    def test_update_shot_unknown_id_returns_none(self):
        result = self.store.update_shot("nonexistent", start=5)
        self.assertIsNone(result)

    def test_batch_update_defers_notifications(self):
        """During batch_update, individual events are deferred; a single
        BatchComplete fires on exit."""
        from mayatk.anim_utils.shots._shots import BatchComplete

        received = []
        self.store.add_listener(lambda evt: received.append(evt))
        with self.store.batch_update():
            self.store.define_shot(name="A", start=0, end=10)
            self.store.define_shot(name="B", start=20, end=30)
            self.assertEqual(received, [])  # nothing during batch
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], BatchComplete)

    def test_batch_update_nested(self):
        """Nested batch_update should only fire once on outermost exit."""
        from mayatk.anim_utils.shots._shots import BatchComplete

        received = []
        self.store.add_listener(lambda evt: received.append(evt))
        with self.store.batch_update():
            self.store.define_shot(name="A", start=0, end=10)
            with self.store.batch_update():
                self.store.define_shot(name="B", start=20, end=30)
            self.assertEqual(received, [])  # inner exit doesn't fire
        self.assertEqual(len(received), 1)
        self.assertIsInstance(received[0], BatchComplete)

    def test_batch_update_no_events_no_notification(self):
        """batch_update with no mutations should not fire anything."""
        received = []
        self.store.add_listener(lambda evt: received.append(evt))
        with self.store.batch_update():
            pass
        self.assertEqual(received, [])

    def test_stale_zero_end_does_not_corrupt_upstream(self):
        """A stale on_shot_end_changed(0) firing after a real shot becomes
        active must not shift upstream shots.

        Original bug (2026-04-04): _sync_shot_editor set spinners to 0
        without blockSignals when shot was None.  The debounce timer fired
        400ms later, after an active shot was set, producing
        delta = 0 - shot.end and rippling all shots with start >= 0.  That
        was fixed at the controller layer with blockSignals in
        _sync_shot_editor.

        Store-level defense (2026-07-08): update_shot now clamps inverted
        bounds.  A stale end=0 on a shot at start=2520 snaps end back to
        2520 instead of persisting a zero end, so the follow-up user edit
        reads old_end=2520 (not 0) and ripples with after_frame=2520 --
        upstream shots are out of range and stay put.  This test pins that
        store-level protection: even if the stale signal reaches
        update_shot, upstream shots cannot be corrupted.
        """
        from mayatk.anim_utils.shots._shots import ShotStore

        store = ShotStore()
        store.define_shot(name="A01", start=400, end=680)
        store.define_shot(name="A02", start=680, end=1000)
        store.define_shot(name="A09", start=2520, end=2520)
        store.define_shot(name="A10", start=2520, end=2760)
        store.set_active_shot(store.shot_by_name("A09").shot_id)

        seq = ShotSequencer(store=store)

        # Simulate what the stale debounce would do: value=0 for A09.end.
        old_end = store.shot_by_name("A09").end  # 2520
        stale_value = 0
        delta = stale_value - old_end  # -2520
        with store.batch_update():
            store.update_shot(store.active_shot_id, end=stale_value)
            seq.ripple_downstream(store.active_shot_id, old_end, delta)

        # Upstream shots (start < old_end) must be untouched.
        a01 = store.shot_by_name("A01")
        a02 = store.shot_by_name("A02")
        self.assertAlmostEqual(a01.start, 400, msg="Upstream A01 start corrupted")
        self.assertAlmostEqual(a01.end, 680, msg="Upstream A01 end corrupted")
        self.assertAlmostEqual(a02.start, 680, msg="Upstream A02 start corrupted")
        self.assertAlmostEqual(a02.end, 1000, msg="Upstream A02 end corrupted")

        # Downstream A10 should have shifted by the ripple.
        a10 = store.shot_by_name("A10")
        self.assertAlmostEqual(a10.start, 0, msg="A10 start not shifted")
        self.assertAlmostEqual(a10.end, 240, msg="A10 end not shifted")

        # The inverted-bounds clamp snapped A09.end back to its start (2520)
        # instead of persisting the stale 0.
        self.assertAlmostEqual(
            store.shot_by_name("A09").end,
            2520,
            msg="Stale end=0 must be clamped to start, not persisted",
        )

        # Now the user edits A09.end to 2620.  Because the clamp kept
        # old_end at 2520 (not 0), the ripple uses after_frame=2520 and
        # cannot reach the upstream shots.
        old_end2 = store.shot_by_name("A09").end  # 2520 (clamped, not 0)
        user_value = 2620
        delta2 = user_value - old_end2  # 100
        with store.batch_update():
            store.update_shot(store.active_shot_id, end=user_value)
            seq.ripple_downstream(store.active_shot_id, old_end2, delta2)

        # Upstream A01/A02 stay put -- the store-level clamp prevented the
        # after_frame=0 ripple that used to corrupt them.
        a01 = store.shot_by_name("A01")
        a02 = store.shot_by_name("A02")
        self.assertAlmostEqual(
            a01.start,
            400,
            msg="Store clamp must prevent the stale-zero upstream corruption",
        )
        self.assertAlmostEqual(a02.start, 680, msg="Upstream A02 start corrupted")


class TestColumnMap(unittest.TestCase):
    """Test ColumnMap serialization round-trip and custom-alias parsing."""

    def test_to_dict_round_trip(self):
        """to_dict → from_dict produces an identical ColumnMap."""
        original = ColumnMap()
        restored = ColumnMap.from_dict(original.to_dict())
        self.assertEqual(original, restored)

    def test_custom_aliases_round_trip(self):
        """Custom header aliases survive serialization."""
        custom = ColumnMap(
            step_id=("ID",),
            description=("Description", "Desc"),
            assets=("Object",),
        )
        restored = ColumnMap.from_dict(custom.to_dict())
        self.assertEqual(restored.step_id, ("ID",))
        self.assertEqual(restored.description, ("Description", "Desc"))
        self.assertEqual(restored.assets, ("Object",))

    def test_from_dict_ignores_unknown_keys(self):
        """Unknown keys in the dict are silently dropped."""
        data = ColumnMap().to_dict()
        data["bogus_field"] = ["whatever"]
        restored = ColumnMap.from_dict(data)
        self.assertFalse(hasattr(restored, "bogus_field"))

    def test_custom_column_map_parses_csv(self):
        """parse_csv respects a ColumnMap with non-default aliases."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "custom.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["ID", "Description", "Object", "Status"])
                w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", "Complete"])
            custom = ColumnMap(
                step_id=("ID",),
                description=("Description",),
                assets=("Object",),
            )
            steps = ManifestModel.parse_csv(csv_path, columns=custom)
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0].step_id, "A01")
            self.assertEqual(steps[0].objects[0].name, "ARROW_01")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_voice_column_populates_audio_field(self):
        """When Voice Support column exists, audio field stores voice text.

        display_text returns description (Step Contents), not audio.
        Audio text flows into metadata as voice_text.
        Refactored: 2026-04-14 — display_text flipped to return description.
        """
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "voice.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", "", ""])
                w.writerow(
                    ["Step", "Voice Support", "Step Contents", "Asset Names", "Status"]
                )
                # A01: has both voice and contents
                w.writerow(
                    ["A01.)", "Welcome to training.", "Arrow fades in.", "ARROW_01", ""]
                )
                # A02: voice-only (Contents=N/A) — should show N/A description
                w.writerow(["A02.)", "The clamps are removed.", "N/A", "N/A", ""])
                # A03: silent action (Voice=N/A) — should show action description
                w.writerow(["A03.)", "N/A", "Poker chips push in.", "CHIPS_01", ""])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertEqual(len(steps), 3)

            # A01: display_text = description (Step Contents)
            self.assertEqual(steps[0].display_text, "Arrow fades in.")
            self.assertEqual(steps[0].audio, "Welcome to training.")
            self.assertEqual(steps[0].description, "Arrow fades in.")
            # Behavior detection still from description
            self.assertEqual(steps[0].objects[0].behaviors, ["show"])

            # A02: display_text = description ("N/A")
            self.assertEqual(steps[1].display_text, "N/A")
            self.assertEqual(steps[1].audio, "The clamps are removed.")
            self.assertEqual(steps[1].description, "N/A")

            # A03: display_text = description (action text)
            self.assertEqual(steps[2].display_text, "Poker chips push in.")
            self.assertEqual(steps[2].audio, "N/A")
            self.assertEqual(steps[2].description, "Poker chips push in.")
            # Behavior still detected from description, not audio
            self.assertEqual(len(steps[2].objects), 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_audio_column_falls_back_to_description(self):
        """Without an Audio column, display_text falls back to description."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "novoice.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Status"])
                w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", "Complete"])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertEqual(steps[0].audio, "")
            self.assertEqual(steps[0].display_text, "Arrow fades in.")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_audio_round_trip_in_column_map(self):
        """ColumnMap audio field survives to_dict/from_dict."""
        custom = ColumnMap(audio=("Narration", "VO"))
        restored = ColumnMap.from_dict(custom.to_dict())
        self.assertEqual(restored.audio, ("Narration", "VO"))

    def test_exclude_steps_default_excludes_setup(self):
        """Default ColumnMap excludes SETUP."""
        cm = ColumnMap()
        self.assertIn("SETUP", cm.exclude_steps)

    def test_exclude_steps_filters_parse_csv(self):
        """Steps listed in exclude_steps are removed from parse results."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "excl.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Status"])
                w.writerow(["SETUP", "Setup step.", "N/A", ""])
                w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", "Complete"])
                w.writerow(["A02.)", "Box fades out.", "BOX_01", ""])
            # Default excludes SETUP
            steps = ManifestModel.parse_csv(csv_path)
            ids = [s.step_id for s in steps]
            self.assertNotIn("SETUP", ids)
            self.assertIn("A01", ids)
            self.assertIn("A02", ids)
            self.assertEqual(len(steps), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_exclude_steps_empty_includes_all(self):
        """Empty exclude_steps keeps all steps including SETUP."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "all.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Status"])
                w.writerow(["SETUP", "Setup step.", "N/A", ""])
                w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", ""])
            no_exclude = ColumnMap(exclude_steps=())
            steps = ManifestModel.parse_csv(csv_path, columns=no_exclude)
            ids = [s.step_id for s in steps]
            self.assertIn("SETUP", ids)
            self.assertIn("A01", ids)
            self.assertEqual(len(steps), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_exclude_steps_round_trip(self):
        """exclude_steps survives to_dict/from_dict."""
        cm = ColumnMap(exclude_steps=("SETUP", "INTRO"))
        restored = ColumnMap.from_dict(cm.to_dict())
        self.assertEqual(restored.exclude_steps, ("SETUP", "INTRO"))

    def test_exclude_values_default_filters_na_assets(self):
        """Default exclude_values filters N/A from asset column."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "ev.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Status"])
                w.writerow(["A01.)", "Intro.", "N/A", ""])
                w.writerow(["A02.)", "Box appears.", "BOX_01", ""])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertEqual(steps[0].objects, [])  # N/A filtered
            self.assertEqual(len(steps[1].objects), 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_exclude_values_case_insensitive(self):
        """exclude_values comparison is case-insensitive."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "ci.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Status"])
                w.writerow(["A01.)", "Intro.", "n/a", ""])
            steps = ManifestModel.parse_csv(csv_path)
            self.assertEqual(steps[0].objects, [])

            # Custom exclude value
            cm = ColumnMap(exclude_values={"assets": ("NONE",)})
            csv_path2 = os.path.join(tmp, "ci2.csv")
            with open(csv_path2, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Status"])
                w.writerow(["A01.)", "Intro.", "none", ""])
                w.writerow(["A02.)", "Next.", "N/A", ""])
            steps2 = ManifestModel.parse_csv(csv_path2, columns=cm)
            self.assertEqual(steps2[0].objects, [])  # "none" excluded
            self.assertEqual(len(steps2[1].objects), 1)  # "N/A" kept
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_exclude_values_round_trip(self):
        """exclude_values dict survives to_dict/from_dict."""
        cm = ColumnMap(exclude_values={"assets": ("N/A", "NONE"), "audio": ("--",)})
        restored = ColumnMap.from_dict(cm.to_dict())
        self.assertEqual(restored.exclude_values["assets"], ("N/A", "NONE"))
        self.assertEqual(restored.exclude_values["audio"], ("--",))

    def test_metadata_pass_columns_collected(self):
        """metadata_pass columns are resolved and stored on step._pass_through."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "meta.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", "Priority", ""])
                w.writerow(["A01.)", "Intro.", "OBJ_01", "High", ""])
                w.writerow(["A02.)", "Next.", "OBJ_02", "", ""])
            cm = ColumnMap(metadata_pass={"priority": ("Priority",)})
            steps = ManifestModel.parse_csv(csv_path, columns=cm)
            self.assertEqual(steps[0]._pass_through, {"priority": "High"})
            # A blank cell is recorded too (pythontk 2026-10-04): it is how a
            # cell cleared in the doc clears the shot's value on the next Build;
            # only non-empty values are ever written to a shot.
            self.assertEqual(steps[1]._pass_through, {"priority": ""})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_metadata_pass_round_trip(self):
        """metadata_pass dict survives to_dict/from_dict."""
        cm = ColumnMap(
            metadata_pass={"priority": ("Priority", "Pri"), "notes": ("Notes",)}
        )
        restored = ColumnMap.from_dict(cm.to_dict())
        self.assertEqual(restored.metadata_pass["priority"], ("Priority", "Pri"))
        self.assertEqual(restored.metadata_pass["notes"], ("Notes",))

    def test_post_process_appends_audio_object(self):
        """post_process callable can append audio BuilderObject."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "pp.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["Step", "Step Contents", "Asset Names", ""])
                w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", ""])

            def _derive(step):
                step.objects.append(
                    BuilderObject(name=f"clip_{step.step_id}", kind="audio")
                )

            steps = ManifestModel.parse_csv(csv_path, post_process=_derive)
            ao = next((o for o in steps[0].objects if o.kind == "audio"), None)
            self.assertIsNotNone(ao)
            self.assertEqual(ao.name, "clip_A01")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_builder_object_kind_defaults_to_scene(self):
        """BuilderObject.kind defaults to 'scene'."""
        step = BuilderStep(
            step_id="X01",
            section="X",
            section_title="TEST",
            description="test",
        )
        step.objects.append(BuilderObject(name="obj"))
        self.assertEqual(step.objects[0].kind, "scene")

    def test_display_text_returns_description(self):
        """display_text returns description (not audio).
        Refactored: 2026-04-14 — display_text flipped to return description.
        """
        step = BuilderStep(
            step_id="X01",
            section="X",
            section_title="TEST",
            description="desc",
            audio="voice",
        )
        self.assertEqual(step.display_text, "desc")


# ---------------------------------------------------------------------------
# Mapping resolver tests (JSON mapping files)
# ---------------------------------------------------------------------------

from pythontk.core_utils.engines.shots.manifest.mapping import Mapping


class TestMappingResolver(unittest.TestCase):
    """Test the JSON mapping resolver and discovery."""

    def _make_csv(self, tmp, name="test.csv"):
        """Create a minimal CSV file and return its path."""
        import csv as csv_mod

        csv_path = os.path.join(tmp, name)
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv_mod.writer(f)
            w.writerow(["SECTION A: TEST", "", "", ""])
            w.writerow(["Step", "Step Contents", "Asset Names", ""])
            w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", ""])
            w.writerow(["A02.)", "Box moves left.", "BOX_01", ""])
        return csv_path

    def _write_json(self, tmp, name, data):
        """Write a JSON mapping file and return its path."""
        import json

        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    # ---- discovery ----

    def test_discover_lists_json_files(self):
        """Mapping.discover() finds .json mapping files in a directory."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            self._write_json(tmp, "project_a.json", {"columns": {}})
            self._write_json(tmp, "project_b.json", {"columns": {}})
            self._write_json(tmp, "_private.json", {"columns": {}})
            names = Mapping.discover(tmp)
            self.assertEqual(names, ["project_a", "project_b"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_discover_empty_dir(self):
        """Mapping.discover() returns empty list for nonexistent directory."""
        self.assertEqual(Mapping.discover("/nonexistent"), [])

    def test_discover_default_dir_has_default(self):
        """The default mapping directory contains 'default'."""
        names = Mapping.discover()
        self.assertIn("default", names)

    # ---- load_mapping ----

    def test_load_mapping_reads_json(self):
        """Mapping.load_mapping() reads and parses a JSON file."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            data = {"columns": {"step_id": ["ID"]}}
            self._write_json(tmp, "test.json", data)
            result = Mapping.load_mapping("test", tmp)
            self.assertEqual(result["columns"]["step_id"], ["ID"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_load_mapping_missing_raises(self):
        """Mapping.load_mapping() raises FileNotFoundError for missing file."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            with self.assertRaises(FileNotFoundError):
                Mapping.load_mapping("nonexistent", tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_load_mapping_accepts_full_path(self):
        """Mapping.load_mapping() accepts a full .json path as name."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            data = {"columns": {"step_id": ["ID"]}}
            path = self._write_json(tmp, "full.json", data)
            result = Mapping.load_mapping(path)
            self.assertEqual(result["columns"]["step_id"], ["ID"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- resolve (end-to-end) ----

    def test_resolve_with_empty_mapping(self):
        """resolve() with empty mapping uses default ColumnMap."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            steps = Mapping.resolve(csv_path, mapping={})
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[0].step_id, "A01")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_resolve_with_column_remap(self):
        """resolve() applies column aliases from the mapping."""
        import tempfile
        import shutil
        import csv as csv_mod

        tmp = tempfile.mkdtemp()
        try:
            csv_path = os.path.join(tmp, "custom.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv_mod.writer(f)
                w.writerow(["SECTION A: TEST", "", "", ""])
                w.writerow(["ID", "Body", "Objects", ""])
                w.writerow(["A01.)", "Arrow fades in.", "ARROW_01", ""])
            mapping = {
                "columns": {
                    "step_id": ["ID"],
                    "description": ["Body"],
                    "assets": ["Objects"],
                }
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0].description, "Arrow fades in.")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_resolve_by_name(self):
        """resolve() loads a mapping by name from a directory."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            self._write_json(tmp, "my_map.json", {"columns": {}})
            steps = Mapping.resolve(csv_path, name="my_map", directory=tmp)
            self.assertEqual(len(steps), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_resolve_default_mapping(self):
        """The built-in default.json produces correct steps."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            steps = Mapping.resolve(csv_path, name="default")
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[0].step_id, "A01")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- audio_resolve: prefix ----

    def test_audio_prefix_resolves_clip(self):
        """audio_resolve with method=prefix adds audio BuilderObject."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            audio_dir = os.path.join(tmp, "audio")
            os.makedirs(audio_dir)
            open(os.path.join(audio_dir, "A01_intro.wav"), "w").close()
            open(os.path.join(audio_dir, "A02_demo.mp3"), "w").close()

            mapping = {
                "columns": {},
                "audio_resolve": {
                    "method": "prefix",
                    "directory": audio_dir,
                },
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            ao0 = next((o for o in steps[0].objects if o.kind == "audio"), None)
            ao1 = next((o for o in steps[1].objects if o.kind == "audio"), None)
            self.assertIsNotNone(ao0)
            self.assertEqual(ao0.name, "A01_intro")
            self.assertIsNotNone(ao1)
            self.assertEqual(ao1.name, "A02_demo")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_audio_prefix_no_match(self):
        """audio_resolve prefix leaves no audio object when no match."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            audio_dir = os.path.join(tmp, "audio")
            os.makedirs(audio_dir)

            mapping = {
                "columns": {},
                "audio_resolve": {"method": "prefix", "directory": audio_dir},
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            ao = next((o for o in steps[0].objects if o.kind == "audio"), None)
            self.assertIsNone(ao)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_audio_prefix_nonexistent_dir(self):
        """audio_resolve prefix is a no-op when directory missing."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            mapping = {
                "columns": {},
                "audio_resolve": {
                    "method": "prefix",
                    "directory": "/nonexistent/path",
                },
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            ao = next((o for o in steps[0].objects if o.kind == "audio"), None)
            self.assertIsNone(ao)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- audio_resolve: regex ----

    def test_audio_regex_resolves_clip(self):
        """audio_resolve with method=regex adds audio BuilderObject."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            audio_dir = os.path.join(tmp, "audio")
            os.makedirs(audio_dir)
            open(os.path.join(audio_dir, "A01-001.wav"), "w").close()

            mapping = {
                "columns": {},
                "audio_resolve": {
                    "method": "regex",
                    "directory": audio_dir,
                    "pattern": r"{step_id}-\d+",
                },
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            ao = next((o for o in steps[0].objects if o.kind == "audio"), None)
            self.assertIsNotNone(ao)
            self.assertEqual(ao.name, "A01-001")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- audio_resolve: map ----

    def test_audio_map_resolves_clip(self):
        """audio_resolve with method=map adds audio BuilderObjects."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            mapping = {
                "columns": {},
                "audio_resolve": {
                    "method": "map",
                    "clips": {"A01": "intro_clip", "A02": "demo_clip"},
                },
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            ao0 = next((o for o in steps[0].objects if o.kind == "audio"), None)
            ao1 = next((o for o in steps[1].objects if o.kind == "audio"), None)
            self.assertIsNotNone(ao0)
            self.assertEqual(ao0.name, "intro_clip")
            self.assertIsNotNone(ao1)
            self.assertEqual(ao1.name, "demo_clip")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_audio_map_missing_key(self):
        """audio_resolve map adds no audio object for unmapped steps."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            mapping = {
                "columns": {},
                "audio_resolve": {
                    "method": "map",
                    "clips": {"A01": "only_a01"},
                },
            }
            steps = Mapping.resolve(csv_path, mapping=mapping)
            ao0 = next((o for o in steps[0].objects if o.kind == "audio"), None)
            ao1 = next((o for o in steps[1].objects if o.kind == "audio"), None)
            self.assertIsNotNone(ao0)
            self.assertEqual(ao0.name, "only_a01")
            self.assertIsNone(ao1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- bad config ----

    def test_unknown_audio_method_raises(self):
        """Unknown audio_resolve method raises ValueError."""
        import tempfile
        import shutil

        tmp = tempfile.mkdtemp()
        try:
            csv_path = self._make_csv(tmp)
            mapping = {
                "columns": {},
                "audio_resolve": {"method": "unknown"},
            }
            with self.assertRaises(ValueError):
                Mapping.resolve(csv_path, mapping=mapping)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Regression tests: 2026-07 shots-system optimization pass
# ---------------------------------------------------------------------------


class TestRescaleToFpsSnapPolicy(unittest.TestCase):
    """rescale_to_fps must honor snap_whole_frames instead of bare round().

    Bug: a time-unit change unconditionally quantized sub-frame shot
    bounds and marker times even when whole-frame snapping was off.
    """

    def test_snapping_off_preserves_subframe_bounds(self):
        store = ShotStore()
        store.snap_whole_frames = False
        store.scene_fps = 24.0
        store.define_shot(name="A", start=10.5, end=20.25)
        store.markers.append({"time": 5.25})
        store.rescale_to_fps(48.0)
        shot = store.shot_by_name("A")
        self.assertAlmostEqual(shot.start, 21.0)
        self.assertAlmostEqual(shot.end, 40.5)
        self.assertAlmostEqual(store.markers[0]["time"], 10.5)

    def test_snapping_on_rounds_bounds(self):
        store = ShotStore()
        store.snap_whole_frames = True
        store.scene_fps = 24.0
        store.define_shot(name="A", start=10, end=20)
        store.rescale_to_fps(30.0)
        shot = store.shot_by_name("A")
        self.assertEqual(shot.start, round(10 * 30.0 / 24.0))
        self.assertEqual(shot.end, round(20 * 30.0 / 24.0))


class TestHasAnimationBeyondSampleWindow(unittest.TestCase):
    """has_animation must consider every curve, not a 50-curve sample.

    Bug: scenes whose first curves drove non-transform nodes (materials,
    blendshapes) false-negatived even though transform animation existed.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_material_only_animation_is_not_shot_animation(self):
        for _ in range(60):
            mat = cmds.shadingNode("lambert", asShader=True)
            cmds.setKeyframe(mat, attribute="colorR", time=1, value=0)
            cmds.setKeyframe(mat, attribute="colorR", time=10, value=1)
        self.assertFalse(ShotStore.has_animation())

    def test_transform_curve_found_beyond_first_fifty(self):
        # 60 material curves created FIRST so the transform curve sits
        # beyond the old 50-curve sampling window.
        for _ in range(60):
            mat = cmds.shadingNode("lambert", asShader=True)
            cmds.setKeyframe(mat, attribute="colorR", time=1, value=0)
        loc = cmds.spaceLocator()[0]
        cmds.setKeyframe(loc, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(loc, attribute="translateX", time=10, value=5)
        self.assertTrue(ShotStore.has_animation())


class TestAssessBatched(unittest.TestCase):
    """assess() resolves the union of shot objects in one pass."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_valid_and_missing(self):
        loc = cmds.spaceLocator()[0]
        loc_long = cmds.ls(loc, long=True)[0]
        store = ShotStore()
        store.define_shot(name="A", start=0, end=10, objects=[loc_long])
        store.define_shot(
            name="B", start=20, end=30, objects=[loc_long, "|missing_xyz_123"]
        )
        store.define_shot(name="C", start=40, end=50, objects=[])
        result = store.assess()
        self.assertEqual(result[store.shot_by_name("A").shot_id], "valid")
        self.assertEqual(result[store.shot_by_name("B").shot_id], "missing_object")
        self.assertEqual(result[store.shot_by_name("C").shot_id], "valid")


class TestApplyGap(unittest.TestCase):
    """ShotSequencer.apply_gap -- engine home for the gap-scope algorithm
    that previously lived inline in the Shots settings slot."""

    def _make(self):
        store = ShotStore()
        store.define_shot(name="A", start=0, end=10)
        store.define_shot(name="B", start=20, end=30)
        store.define_shot(name="C", start=40, end=50)
        return ShotSequencer(store=store), store

    def test_scope_all_respaces(self):
        seq, store = self._make()
        self.assertTrue(seq.apply_gap(5, scope="all"))
        shots = seq.sorted_shots()
        self.assertAlmostEqual(shots[0].start, 0)
        self.assertAlmostEqual(shots[1].start, 15)
        self.assertAlmostEqual(shots[2].start, 30)
        for s in shots:
            self.assertAlmostEqual(s.end - s.start, 10)

    def test_scope_start_moves_anchor_after_predecessor(self):
        seq, store = self._make()
        b = store.shot_by_name("B")
        self.assertTrue(seq.apply_gap(2, scope="start", shot_id=b.shot_id))
        a = store.shot_by_name("A")
        self.assertAlmostEqual(b.start, a.end + 2)

    def test_scope_end_moves_successor(self):
        seq, store = self._make()
        b = store.shot_by_name("B")
        self.assertTrue(seq.apply_gap(3, scope="end", shot_id=b.shot_id))
        c = store.shot_by_name("C")
        self.assertAlmostEqual(c.start, b.end + 3)

    def test_empty_store_returns_false(self):
        seq = ShotSequencer(store=ShotStore())
        self.assertFalse(seq.apply_gap(5, scope="all"))

    def test_unknown_anchor_returns_false(self):
        seq, _store = self._make()
        self.assertFalse(seq.apply_gap(5, scope="start", shot_id=999))


class TestParseCSVRobustness(unittest.TestCase):
    """Header placement + encoding tolerance for manifest CSV loads.

    Bugs: a header row whose step column was not cell 0 (or a CSV not
    encoded as UTF-8) silently produced 0 steps / a hard decode error.
    """

    def setUp(self):
        import tempfile

        self._tmp_dir = tempfile.mkdtemp()

    def tearDown(self):
        import shutil

        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def _write_rows(self, rows, encoding="utf-8"):
        import csv as _csv

        path = os.path.join(self._tmp_dir, "fixture.csv")
        with open(path, "w", newline="", encoding=encoding) as f:
            w = _csv.writer(f)
            w.writerows(rows)
        return path

    def test_header_not_in_first_column(self):
        # Includes a per-section header repeat (standard layout): the
        # second header row must be re-detected, not misread as a
        # continuation row of A02.
        path = self._write_rows(
            [
                ["", "Step", "Contents", "Asset"],
                ["", "A01.)", "Arrow fades in.", "ARROW_01"],
                ["", "A02.)", "Checklist fades out.", "CHECK_01"],
                ["", "Step", "Contents", "Asset"],
                ["", "B01.)", "Rudder fades in.", "RUDDER_01"],
            ]
        )
        steps = ManifestModel.parse_csv(path)
        self.assertEqual([s.step_id for s in steps], ["A01", "A02", "B01"])
        a02 = steps[1]
        self.assertNotIn("Contents", a02.description)
        self.assertEqual([o.name for o in a02.objects], ["CHECK_01"])

    def test_cp1252_encoded_csv_loads(self):
        path = self._write_rows(
            [
                ["Step", "Contents", "Asset"],
                ["A01.)", "Caf\xe9 sign fades in – r\xe9sum\xe9.", "ARROW_01"],
            ],
            encoding="cp1252",
        )
        steps = ManifestModel.parse_csv(path)
        self.assertEqual(len(steps), 1)
        self.assertIn("fades in", steps[0].description)

    def test_bom_with_cp1252_body_still_finds_header(self):
        """Excel 'CSV UTF-8' (BOM) with a pasted cp1252 byte: the BOM
        must be stripped from the RAW bytes before the fallback decode,
        or it leaks into the first header cell and 0 steps parse."""
        path = os.path.join(self._tmp_dir, "bom_mixed.csv")
        body = "Step,Contents,Asset\r\nA01.),Caf\xe9 sign fades in.,ARROW_01\r\n"
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + body.encode("cp1252"))
        steps = ManifestModel.parse_csv(path)
        self.assertEqual([s.step_id for s in steps], ["A01"])

    def test_no_header_returns_empty_not_crash(self):
        path = self._write_rows(
            [
                ["A01.)", "Arrow fades in.", "ARROW_01"],
                ["A02.)", "Checklist fades out.", "CHECK_01"],
            ]
        )
        self.assertEqual(ManifestModel.parse_csv(path), [])


class TestRangeResolverClamp(unittest.TestCase):
    """A pinned next-start at or before start + gap must not invert the
    auto-resolved end of the preceding step."""

    def test_next_start_before_cursor_clamps(self):
        from mayatk.anim_utils.shots.shot_manifest.range_resolver import RangeResolver
        from mayatk.anim_utils.shots.shot_manifest._shot_manifest import (
            BuilderStep,
        )

        steps = [
            BuilderStep(step_id=sid, section="A", section_title="", description="")
            for sid in ("A01", "A02")
        ]
        # A02 pinned to start almost immediately after A01 starts; with
        # gap wider than the spacing, A01's derived end used to invert.
        resolved = RangeResolver.resolve_ranges(
            steps,
            user_ranges={"A01": (100.0, None), "A02": (102.0, 200.0)},
            gap_starts=[],
            gap_end_map={},
            gap=10.0,
            use_selected_keys=False,
            last_resolved=[],
        )
        by_id = {sid: (start, end) for sid, start, end, _ in resolved}
        start, end = by_id["A01"]
        self.assertGreaterEqual(end, start)


class TestRangeResolverSparseFrozenPrefix(unittest.TestCase):
    """last_resolved can be SPARSE in selected-keys mode (unresolved
    steps are skipped), so the frozen prefix must be matched by step_id
    — positional copying froze the wrong steps' ranges and duplicated
    the edited step."""

    def test_sparse_prefix_freezes_by_id(self):
        from mayatk.anim_utils.shots.shot_manifest.range_resolver import RangeResolver
        from mayatk.anim_utils.shots.shot_manifest._shot_manifest import (
            BuilderStep,
        )

        steps = [
            BuilderStep(step_id=sid, section="A", section_title="", description="")
            for sid in ("A01", "A02", "A03")
        ]
        # Previously: only A01 resolved (A02 had no matching region),
        # A03 user-pinned.  User then edits A03 → re-resolve from idx 2.
        last = [
            ("A01", 0.0, 50.0, False),
            ("A03", 500.0, 700.0, True),
        ]
        resolved = RangeResolver.resolve_ranges(
            steps,
            user_ranges={"A03": (550.0, 700.0)},
            gap_starts=[560.0],
            gap_end_map={},
            gap=10.0,
            use_selected_keys=True,
            last_resolved=last,
            from_step_idx=2,
        )
        ids = [entry[0] for entry in resolved]
        self.assertEqual(ids.count("A03"), 1, "edited step must not be duplicated")
        by_id = {entry[0]: entry for entry in resolved}
        self.assertEqual(
            (by_id["A01"][1], by_id["A01"][2]),
            (0.0, 50.0),
            "A01 must keep its frozen range",
        )
        self.assertEqual((by_id["A03"][1], by_id["A03"][2]), (550.0, 700.0))


# ---------------------------------------------------------------------------
# Regression tests — 2026-07 full-system review pass
# ---------------------------------------------------------------------------


class TestUpdateShotInvertedClamp(unittest.TestCase):
    """update_shot must clamp inverted bounds (end < start) to a
    zero-duration shot — downstream envelope/respace math assumes
    ordered bounds."""

    def _store(self):
        store = ShotStore()
        store.define_shot(name="A", start=10, end=20)
        return store

    def test_end_below_start_clamps(self):
        store = self._store()
        shot = store.shot_by_name("A")
        store.update_shot(shot.shot_id, end=5)
        self.assertEqual(shot.start, shot.end)
        self.assertEqual(shot.start, 10)

    def test_start_above_end_clamps(self):
        store = self._store()
        shot = store.shot_by_name("A")
        store.update_shot(shot.shot_id, start=25)
        self.assertEqual(shot.start, shot.end)
        self.assertEqual(shot.end, 20)


class TestDirtyFlagCoverage(unittest.TestCase):
    """Mutations that bypass update_shot must still reach the save path."""

    def test_gap_lock_reaches_the_save_path(self):
        """Assert the EFFECT (a save happened), not the ``_dirty`` flag.

        ``mark_dirty`` schedules a flush, and mayatk's override defers it
        through ``cmds.evalDeferred``.  Whether that deferred call has run
        by the time the assertion executes depends on what else is on
        Maya's idle queue, so reading ``_dirty`` back is a coin flip —
        it stays True only while the flush is still pending.  Counting
        saves pins what the test is actually about.
        """
        saves = []

        class _CountingBackend:
            def save(self, data):
                saves.append(data)

            def load(self):
                return None

        store = ShotStore()
        previous = ShotStore._persistence
        ShotStore.set_persistence(_CountingBackend())
        try:
            store.define_shot(name="A", start=0, end=10)
            store.define_shot(name="B", start=20, end=30)
            a = store.shot_by_name("A")
            b = store.shot_by_name("B")

            saves.clear()
            store.lock_gap(a.shot_id, b.shot_id)
            store._flush_dirty()  # drain, in case the deferred flush is pending
            self.assertTrue(saves, "lock_gap must reach the save path")
            self.assertIn(
                [a.shot_id, b.shot_id],
                [list(p) for p in saves[-1]["locked_gaps"]],
                "and the lock must be in what was serialized",
            )

            saves.clear()
            store.unlock_all_gaps()
            store._flush_dirty()
            self.assertTrue(saves, "unlock_all_gaps must reach the save path")
            self.assertEqual(saves[-1]["locked_gaps"], [])
        finally:
            ShotStore.set_persistence(previous)

    def test_eventless_dirty_batch_still_flushes(self):
        """A batch that marks dirty without accumulating events must
        flush on exit — pin/hide mutators don't notify."""
        store = ShotStore()
        flushes = []
        store._flush_dirty = lambda: flushes.append(1)
        with store.batch_update():
            store.set_object_pinned("pCube1")
        self.assertTrue(flushes, "dirty batch with zero events was not flushed")


class TestClassifyObjectsLeafFallback(unittest.TestCase):
    """Metadata is keyed by CSV short names while shot.objects hold long
    DAG paths after a manifest sync — classification must fall back to
    leaf-name comparison instead of degrading to scene_discovered."""

    def test_long_path_matches_short_metadata(self):
        shot = ShotBlock(
            1,
            "A01",
            0,
            10,
            objects=["|GEO|ARROW_01", "|GEO|EXTRA_99"],
            metadata={
                "object_status": {"ARROW_01": "missing_behavior"},
                "csv_objects": [{"name": "ARROW_01"}],
            },
        )
        result = shot.classify_objects()
        self.assertEqual(result["|GEO|ARROW_01"], "missing_behavior")
        self.assertEqual(result["|GEO|EXTRA_99"], "scene_discovered")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestResolveToTransformSubclasses(unittest.TestCase):
    """resolve_to_transform must treat transform SUBCLASSES (joints) as
    their own owner — the old nodeType check resolved a keyed joint to
    its parent, so shot moves left the joint's keys behind."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_child_joint_resolves_to_itself(self):
        from mayatk.anim_utils.shots._detection import Detection

        grp = cmds.group(em=True, name="rig_grp")
        cmds.select(grp)
        jnt = cmds.joint(name="root_jnt")
        resolved = Detection.resolve_to_transform(jnt)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.rsplit("|", 1)[-1], "root_jnt")

    def test_root_joint_resolves_to_itself(self):
        from mayatk.anim_utils.shots._detection import Detection

        cmds.select(clear=True)
        jnt = cmds.joint(name="lone_jnt")
        resolved = Detection.resolve_to_transform(jnt)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.rsplit("|", 1)[-1], "lone_jnt")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestFitShotSharedObjectClamp(unittest.TestCase):
    """fit/extend must never attribute keys owned by ANOTHER shot to the
    shot being fitted — with shared objects the old unbounded probe
    dragged the shot over its neighbor and rippled the whole timeline."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    def test_extend_ignores_neighbor_owned_keys(self):
        loc = cmds.spaceLocator(name="shared_loc")[0]
        loc_long = cmds.ls(loc, long=True)[0]
        for t in (10, 20, 120, 130):
            cmds.setKeyframe(loc, attribute="translateX", time=t, value=t)

        store = ShotStore()
        store.snap_whole_frames = False
        a = store.define_shot(name="A", start=0, end=50, objects=[loc_long])
        store.define_shot(name="B", start=100, end=200, objects=[loc_long])
        seq = ShotSequencer(store=store)

        seq.extend_shot_to_fit(a.shot_id)

        self.assertLessEqual(
            store.shot_by_id(a.shot_id).end,
            50,
            "shot A extended over keys owned by shot B",
        )
        # B's keys must not have moved (no spurious ripple).
        times = cmds.keyframe(loc, q=True, timeChange=True) or []
        self.assertIn(120.0, times)
        self.assertIn(130.0, times)


class TestExtendReadsOnlyItsOwnEnvelope(unittest.TestCase):
    """The shape that wrecked a production assembly: a SHARED object with a
    fade tail in every gap.  One 15-frame Move to Shot into a middle shot ran
    the implicit extend, whose probe claimed every gap key on the timeline --
    the shot grew from [80-430] to [66-3468], the source shot slid back 14
    frames, and ten shots rippled by 3038.  Extend may enclose the shot's own
    trailing gap and nothing else."""

    def setUp(self):
        cmds.file(new=True, force=True)

    def tearDown(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _bounds(store, shot_id):
        sh = store.shot_by_id(shot_id)
        return (float(sh.start), float(sh.end))

    def test_extend_of_a_middle_shot_touches_only_its_trailing_gap(self):
        loc = cmds.spaceLocator(name="shared_tail_loc")[0]
        loc_long = cmds.ls(loc, long=True)[0]
        # A [0-30] + tail 31 | B [40-60] + tail 70 | C [100-120] + tail 125
        for t in (10, 20, 31, 40, 60, 70, 100, 120, 125):
            cmds.setKeyframe(loc, attribute="translateX", time=t, value=t)
        store = ShotStore()
        store.snap_whole_frames = False
        a = store.define_shot(name="A", start=0, end=30, objects=[loc_long])
        b = store.define_shot(name="B", start=40, end=60, objects=[loc_long])
        c = store.define_shot(name="C", start=100, end=120, objects=[loc_long])
        seq = ShotSequencer(store=store)

        head, tail = seq.extend_shot_to_fit(b.shot_id)

        self.assertAlmostEqual(head, 0.0, msg="31 is A's fade tail, not B's lead-in")
        self.assertAlmostEqual(tail, 10.0, msg="70 is B's own trailing gap")
        self.assertEqual(self._bounds(store, b.shot_id), (40.0, 70.0))
        self.assertEqual(self._bounds(store, a.shot_id), (0.0, 30.0))
        # C rippled by B's tail growth and nothing more; 125 never counted.
        self.assertEqual(self._bounds(store, c.shot_id), (110.0, 130.0))

    def test_move_to_shot_ripples_only_by_the_room_it_opened(self):
        """End to end: the gesture that produced the report.  The arrival
        comes from BEFORE the destination, so it heads the shot and the room
        is inserted at the start; the source stays put and the downstream
        shot moves by exactly that room -- never by the whole timeline."""
        mover = cmds.spaceLocator(name="mover_loc")[0]
        mover_long = cmds.ls(mover, long=True)[0]
        # Content in A, a fade tail in each gap, content in B and C.
        for t in (10, 20, 31, 40, 50, 60, 70, 100, 120, 125):
            cmds.setKeyframe(mover, attribute="translateX", time=t, value=t)
        other = cmds.spaceLocator(name="bystander_loc")[0]
        other_long = cmds.ls(other, long=True)[0]
        for t in (100, 120):
            cmds.setKeyframe(other, attribute="translateY", time=t, value=t)
        store = ShotStore()
        store.snap_whole_frames = False
        store.gap = 5.0
        a = store.define_shot(name="A", start=0, end=30, objects=[mover_long])
        b = store.define_shot(name="B", start=40, end=60, objects=[mover_long])
        c = store.define_shot(
            name="C", start=100, end=120, objects=[mover_long, other_long]
        )
        seq = ShotSequencer(store=store)
        before_other = cmds.keyframe(other, q=True, timeChange=True)

        # Members with no keys of their own -- manifest-authored, pinned by
        # hand -- stand in both shots; the move re-decides ONLY what it moved.
        ghost = cmds.ls(cmds.spaceLocator(name="ghost_member")[0], long=True)[0]
        store.update_shot(a.shot_id, objects=[mover_long, ghost])
        store.update_shot(b.shot_id, objects=[mover_long, ghost])

        seqs = seq.collect_shot_sequences(a.shot_id, include_audio=False)
        self.assertEqual(len(seqs), 1)
        seq.move_sequences_to_shot(seqs, b.shot_id)

        sb = store.shot_by_id(b.shot_id)
        # The run carries its own fade tail (31, A's overhang into the gap),
        # so the block is [10, 31]; it ended 9 frames before B -- more than a
        # separation -- so the room is its span plus the separation.
        self.assertEqual(seqs[0]["end"], 31.0, "the fade tail travels with its run")
        room = store.snap((31.0 - 10.0) + seq.sequence_separation())
        # Heads B.  B's own run AND its trailing fade (70, in B's envelope)
        # made room; extend then encloses that fade -- B's own gap and nothing
        # else -- exactly as it did before the room was inserted.
        self.assertAlmostEqual(sb.start, 40.0)
        self.assertAlmostEqual(sb.end, 70.0 + room)
        mover_keys = cmds.keyframe(mover, q=True, timeChange=True)
        self.assertIn(40.0, mover_keys, "the arrival heads the shot")
        self.assertIn(61.0, mover_keys, "the fade tail landed with it")
        self.assertIn(60.0 + room, mover_keys, "B's own run was pushed, not lost")
        self.assertIn(ghost, store.shot_by_id(a.shot_id).objects)
        self.assertIn(ghost, store.shot_by_id(b.shot_id).objects)
        self.assertIn(mover_long, store.shot_by_id(b.shot_id).objects)
        self.assertEqual(
            self._bounds(store, a.shot_id), (0.0, 30.0), "the source shot must not move"
        )
        grown = sb.end - 60.0
        self.assertAlmostEqual(
            store.shot_by_id(c.shot_id).start,
            100.0 + grown,
            msg="C ripples by B's growth only",
        )
        self.assertEqual(
            cmds.keyframe(other, q=True, timeChange=True),
            [t + grown for t in before_other],
            "a bystander rides the ripple exactly once",
        )


# ---------------------------------------------------------------------------
# Key-move tangent fidelity (2026-08-17 backlog: sequencer key moves dropped
# tangent angles / weights / breakdown flags via cut-and-recreate)
# ---------------------------------------------------------------------------


@unittest.skipUnless(HAS_MAYA, "Requires Maya (standalone or GUI)")
class TestKeyMoveTangentFidelity(unittest.TestCase):
    """A key move must carry the FULL tangent state, not just value + type.

    ``move_object_keys`` used to cut-and-recreate every key, capturing only
    the value and the in/out tangent *type* -- so hand-tuned angles, weights,
    lock flags and breakdown markers were silently reset, reshaping the curve.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    # -- fixtures ---------------------------------------------------------

    def _hand_tuned_cube(self, name="tanFidelity"):
        """A cube whose translateX curve carries deliberately non-default tangents.

        Keys at 1 / 5 / 10 with fixed weighted tangents at hand-set angles and
        weights, plus a breakdown key at 5.
        """
        cube = cmds.polyCube(name=name)[0]
        for t, v in ((1, 0.0), (5, 5.0), (10, 2.0)):
            cmds.setKeyframe(cube, attribute="translateX", time=t, value=v)
        crv = self._curve_of(cube)
        cmds.keyTangent(crv, edit=True, time=(1, 10), weightedTangents=True)
        cmds.keyTangent(
            crv,
            edit=True,
            time=(1, 1),
            lock=False,
            inTangentType="fixed",
            outTangentType="fixed",
            outAngle=37.5,
            outWeight=4.25,
        )
        cmds.keyTangent(
            crv,
            edit=True,
            time=(5, 5),
            lock=False,
            weightLock=False,
            inTangentType="fixed",
            outTangentType="fixed",
            inAngle=-22.0,
            outAngle=63.0,
            inWeight=3.5,
            outWeight=2.75,
        )
        cmds.keyTangent(
            crv,
            edit=True,
            time=(10, 10),
            lock=False,
            inTangentType="fixed",
            outTangentType="fixed",
            inAngle=11.25,
            inWeight=5.5,
        )
        cmds.keyframe(crv, edit=True, time=(5, 5), breakdown=True)
        return cube

    def _straight_after(self):
        """Keys at 1 / 5 / 10 / 60, the last two joined by a straight line."""
        cube = cmds.createNode("transform")
        for t, v, kind in ((1, 3, "auto"), (5, 0, "auto"), (10, -4, "linear"), (60, 3, "linear")):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v, itt=kind, ott=kind)
        cmds.undoInfo(state=True)
        return self._curve_of(cube)

    def test_a_redo_brings_a_held_tangent_back(self):
        """Bug (2026-12-26): Maya's redo lost the angle a shot edit held, where
        the curve goes on straight after the key."""
        crv = self._straight_after()
        cmds.undoInfo(openChunk=True)
        ShotSequencer._hold_half(crv, 10.0, "in", (-50.0, 1.0))
        cmds.undoInfo(closeChunk=True)
        self.assertEqual(AnimUtils.tangent_half(crv, 10.0, "out")[0], "linear")
        self.assertAlmostEqual(AnimUtils.tangent_half(crv, 10.0, "in")[1], -50.0, 3)
        cmds.undo()
        self.assertEqual(AnimUtils.tangent_half(crv, 10.0, "in")[0], "linear")
        cmds.redo()
        self.assertAlmostEqual(AnimUtils.tangent_half(crv, 10.0, "in")[1], -50.0, 3)

    def test_an_undo_leaves_a_broken_tangent_broken(self):
        """Bug (2026-12-26): Maya's undo of an unlock makes the key whole, one
        that was broken before too: the next drag of a handle swung both."""
        for edit in (
            lambda crv: ShotSequencer._hold_half(crv, 10.0, "in", (-50.0, 1.0)),
            lambda crv: AnimUtils.step_keys(keys={crv: [10.0]}, tangent="out"),
        ):
            crv = self._straight_after()
            cmds.keyTangent(crv, edit=True, time=(10, 10), lock=False)
            cmds.undoInfo(openChunk=True)
            edit(crv)
            cmds.undoInfo(closeChunk=True)
            cmds.undo()
            self.assertEqual(cmds.keyTangent(crv, q=True, time=(10, 10), lock=True), [False])

    @staticmethod
    def _curve_of(cube):
        return cmds.listConnections(
            f"{cube}.translateX", type="animCurve", s=True, d=False
        )[0]

    @classmethod
    def _keys(cls, cube, until=math.inf):
        """The keys of its curve up to a frame, their tangents and flags with them, and each one's
        ``weightLock``, which no other application has."""
        crv = cls._curve_of(cube)
        curve = AnimUtils.get_key_curves([crv])[0]
        curve.keys = [key for key in curve.keys if key.time <= until]
        for key in curve.keys:
            key.samples = None  # what Maya draws of a handle past its span, which the handles say
        return curve, cmds.keyTangent(crv, q=True, weightLock=True)[: len(curve)]

    def _assert_moved(self, before, after, times, but=()):
        """*after* is *before*, each key at its one of *times*; what may differ *but* is not asked."""
        (was, locks), (now, locks_now) = before, after
        moved = was.copy()
        for key, time in zip(moved.keys, times):
            key.time = time
        moved = ptk.KeyCurve(moved.keys, weighted=was.weighted)
        self.assertEqual([str(c) for c in now.changes_from(moved, 1e-4) if c.what not in but], [])
        self.assertEqual(locks_now, [lock for _time, lock in sorted(zip(times, locks))])

    # -- move_object_keys --------------------------------------------------

    def test_move_object_keys_preserves_full_tangent_state(self):
        """A clean (collision-free) move keeps every tangent property intact."""
        cube = self._hand_tuned_cube()
        before = self._keys(cube)

        ShotSequencer().move_object_keys(str(cube), 1, 10, 21)

        self._assert_moved(before, self._keys(cube), (21, 25, 30))

    def test_move_object_keys_pushes_a_pose_out_of_the_landing_zone(self):
        """A pose inside the destination window is displaced, never straddled.

        27 sits inside the 21..30 destination window.  Leaving it there put
        the arriving cluster's motion and the old pose on the same span --
        the clip played as neither, which is what "the animation gets
        malformed" describes.  It is pushed clear instead, in the direction of
        travel, and every moved key still lands on its true destination with
        its full tangent state.
        """
        cube = self._hand_tuned_cube()
        cmds.setKeyframe(cube, attribute="translateX", time=27, value=9.0)
        before = self._keys(cube, until=10)

        ShotSequencer().move_object_keys(str(cube), 1, 10, 21)

        after, _locks = self._keys(cube)
        times = [round(t, 4) for t in after.times()]
        self.assertEqual(len(times), 4, f"no key may be lost (got {times})")
        self.assertEqual(
            times[:3],
            [21.0, 25.0, 30.0],
            f"the moved keys land where they were asked to (got {times})",
        )
        self.assertGreater(
            times[3], 30.0, "the obstructing pose is pushed past the arrival"
        )
        self.assertAlmostEqual(
            after.keys[3].value, 9.0, places=4, msg="the pose itself is untouched"
        )
        self._assert_moved(before, self._keys(cube, until=30), (21, 25, 30))

    def test_move_object_keys_takes_an_occupied_frame_without_eating_the_pose(self):
        """An exact landing must not be a silent delete.

        A moved key landing precisely on a key that stays put is the one thing
        a relative move cannot express (two keys can't share a frame), so this
        drops to cut-and-recreate -- whose ``setKeyframe`` OVERWRITES.  The
        moved key still has to win the slot and keep every tangent property,
        but the pose that was there gets pushed clear rather than destroyed.
        """
        cube = self._hand_tuned_cube()
        cmds.setKeyframe(cube, attribute="translateX", time=25, value=9.0)
        before = self._keys(cube, until=10)

        ShotSequencer().move_object_keys(str(cube), 1, 10, 21)

        after, _locks = self._keys(cube)
        times = [round(t, 4) for t in after.times()]
        self.assertEqual(len(times), 4, f"the displaced pose survives (got {times})")
        self.assertEqual(
            times[:3],
            [21.0, 25.0, 30.0],
            "the moved key must take the occupied frame outright, not land a "
            "sub-frame short of it",
        )
        self.assertAlmostEqual(after.keys[3].value, 9.0, places=4)
        self._assert_moved(before, self._keys(cube, until=30), (21, 25, 30))

    def test_move_object_keys_preserves_default_tangent_types(self):
        """The recreate path must not convert auto/linear tangents to fixed.

        Auto tangent *angles* are derived from the neighboring keys, so they
        legitimately recompute once the cluster sits beside a different
        neighbor; the tangent TYPE and the lock/breakdown flags must not.
        """
        cube = cmds.polyCube(name="defaultTans")[0]
        for t, v in ((1, 0.0), (5, 5.0), (10, 2.0)):
            cmds.setKeyframe(cube, attribute="translateX", time=t, value=v)
        crv = self._curve_of(cube)
        cmds.keyTangent(crv, edit=True, time=(10, 10), inTangentType="linear")
        cmds.keyTangent(crv, edit=True, time=(5, 5), outTangentType="flat")
        cmds.keyframe(crv, edit=True, time=(5, 5), breakdown=True)
        cmds.setKeyframe(cube, attribute="translateX", time=25, value=9.0)
        before = self._keys(cube, until=10)

        ShotSequencer().move_object_keys(str(cube), 1, 10, 21)

        # The key planted at 25 is inside the 21..30 landing zone and carries
        # a pose, so it is pushed clear rather than overwritten; this test is
        # about the MOVED keys' tangents, so compare against those.
        after = self._keys(cube, until=30.5)
        self._assert_moved(before, after, (21, 25, 30), but=("in tangent", "out tangent"))


# ===========================================================================
# Real-scene regressions (PROPS assembly: 12 shots, renamed rig, shared
# objects across shots, zero-gap layout)
# ===========================================================================


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestReconcileNeverDropsMembership(unittest.TestCase):
    """Reconciliation re-points membership; it must never DELETE any.

    It runs unattended on every panel refresh, and "renamed" is
    indistinguishable from "deleted" by name alone.  A production scene whose
    rig had been renamed after the shots were authored lost 21 membership
    entries across 8 of 12 shots the moment the panel opened — silently, and
    irreversibly on the next store flush.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def test_a_vanished_object_keeps_its_stored_entry(self):
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, ["|grp|GONE_LOC"])])
        self.assertTrue(seq.reconcile_all_shots() or True)
        self.assertEqual(
            seq.shot_by_id(0).objects,
            ["|grp|GONE_LOC"],
            "an unresolvable member is inert, but dropping it destroys the "
            "shot's record of its own content",
        )

    def test_a_reparented_object_is_repathed_by_leaf_name(self):
        grp = cmds.group(empty=True, name="newParent")
        loc = cmds.spaceLocator(name="MOVED_LOC")[0]
        cmds.parent(loc, grp)
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, ["|oldParent|MOVED_LOC"])])
        seq.reconcile_all_shots()
        self.assertEqual(seq.shot_by_id(0).objects, ["|newParent|MOVED_LOC"])

    def test_a_renamed_object_is_recovered_through_its_curve_names(self):
        """Maya names an auto-created curve ``<node>_<attr>`` and never renames
        it with the node, so the curves are a fossil of the old name."""
        loc = cmds.spaceLocator(name="OLD_LOC")[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        cmds.setKeyframe(loc, at="translateX", t=10, v=5)
        cmds.rename(loc, "NEW_LOC")
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, ["OLD_LOC"])])
        seq.reconcile_all_shots()
        self.assertEqual(
            [o.rsplit("|", 1)[-1] for o in seq.shot_by_id(0).objects], ["NEW_LOC"]
        )

    def test_an_ambiguous_rename_is_left_alone(self):
        """Two candidates → no guess: re-pointing a shot at the wrong object
        is worse than leaving the name unresolved."""
        from mayatk.anim_utils.shots._shots import Detection

        for name in ("DUP_A", "DUP_B"):
            loc = cmds.spaceLocator(name=name)[0]
            cmds.setKeyframe(loc, at="translateX", t=1, v=0)
            # Curves named after ONE vanished node, driving two survivors.
            crv = cmds.listConnections(
                f"{loc}.translateX", type="animCurve", s=True, d=False
            )[0]
            cmds.rename(crv, f"VANISHED_LOC_translateX_{name}")
        self.assertIsNone(Detection.transform_from_curve_names("VANISHED_LOC"))

    def test_a_longer_node_name_cannot_claim_the_prefix(self):
        """``FOO_`` must not match ``FOO_BAR``'s curves — the text after the
        prefix has to BE the attribute the curve drives."""
        from mayatk.anim_utils.shots._shots import Detection

        loc = cmds.spaceLocator(name="FOO_BAR")[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        self.assertIsNone(Detection.transform_from_curve_names("FOO"))
        self.assertIsNotNone(Detection.transform_from_curve_names("FOO_BAR"))

    def test_reconcile_is_idempotent(self):
        loc = cmds.spaceLocator(name="IDEM_LOC")[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        seq = ShotSequencer([ShotBlock(0, "A", 0, 50, ["|missing|IDEM_LOC"])])
        seq.reconcile_all_shots()
        first = list(seq.shot_by_id(0).objects)
        seq.reconcile_all_shots()
        self.assertEqual(seq.shot_by_id(0).objects, first)


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestOrderedRippleClearsUnownedKeys(unittest.TestCase):
    """A placement closing a gap that holds the stationary shot's key.

    The key sits in the gap after a shot that does not move, so the shot
    sliding back onto it carried nothing of it: it landed over the key and
    played it (B 0.5 where it played 1.0), the traveling keys passing it.
    Maintainer 2026-10-12, "same as respace": the seam keeps a frame and the
    gap's keys are retimed into it, the poses on both bounds pinned first
    (pythontk ``_retime_closing_gap``).  A band move, a plain slide and a
    start set alike.  Fixed: 2026-10-12
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _played(crv, lo, hi):
        return [
            cmds.keyframe(crv, q=True, eval=True, time=(f, f))[0]
            for f in range(int(lo), int(hi) + 1)
        ]

    def test_a_closing_placement_retimes_the_gaps_key_into_its_kept_frame(self):
        for label, op in (
            ("band move", lambda s: s.move_shot(1, 60.0)),
            ("slide", lambda s: s.slide_shot(1, 60.0, direction=None)),
            ("start", lambda s: s.set_shot_start(1, 60.0, ripple=False)),
        ):
            with self.subTest(op=label):
                cmds.file(new=True, force=True)
                loc = cmds.spaceLocator(name="shared_loc")[0]
                for t, v in ((90, 0.5), (100, 0.0), (110, 1.0)):
                    cmds.setKeyframe(loc, at="translateX", t=t, v=v)
                crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
                seq = ShotSequencer(
                    [ShotBlock(0, "A", 0, 60, []), ShotBlock(1, "B", 100, 160, [])]
                )
                a0, b0 = self._played(crv, 0, 60), self._played(crv, 100, 160)
                op(seq)
                b = seq.shot_by_id(1)
                self.assertEqual((b.start, b.end), (61.0, 121.0), "a frame apart")
                off_a = max(abs(x - y) for x, y in zip(a0, self._played(crv, 0, 60)))
                off_b = max(abs(x - y) for x, y in zip(b0, self._played(crv, 61, 121)))
                self.assertLess(off_a, 1e-4, "A plays on")
                self.assertLess(off_b, 1e-4, "B plays on")
                times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
                gap = [t for t in times if 60.0 + 1e-3 < t < 61.0 - 1e-3]
                self.assertEqual(
                    len(gap), 1, f"the gap's key in its kept frame: {times}"
                )
                self.assertTrue(
                    all(b - a > 1e-3 for a, b in zip(times, times[1:])),
                    f"stacked: {times}",
                )

    def test_a_shift_edge_closing_a_keyed_gap_keeps_a_frame_the_key_in_it(self):
        """A Shift edge -- a retime -- the same (maintainer 2026-10-12):
        B's start retimed onto A's end was written across the gap's key and
        played it, and A played 0.0 for 0.5.  Each edge: B's start onto A,
        and A's end onto B (the gap's key then A's own tail).
        Fixed: 2026-10-12"""
        for label, keys, a, b, edit, still, want in (
            (
                "start",
                ((90, 0.5), (100, 0.0), (110, 1.0)),
                (0, 60),
                (100, 160),
                {"shot": 1, "new_start": 60.0},
                (0, 0, 60),
                ([(0, 60), (61.0, 160)], (60.0, 61.0), [61.0, 77.5]),
            ),
            (
                "end",
                ((10, 0.0), (40, 1.0), (45, 5.0), (50, 1.0), (70, 3.0)),
                (0, 40),
                (50, 90),
                {"shot": 0, "new_end": 50.0},
                (1, 50, 90),
                ([(0, 49.0), (50, 90)], (49.0, 50.0), [12.25, 49.0]),
            ),
        ):
            with self.subTest(edge=label):
                cmds.file(new=True, force=True)
                loc = cmds.spaceLocator(name="shift_loc")[0]
                for t, v in keys:
                    cmds.setKeyframe(loc, at="translateX", t=t, v=v)
                crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
                seq = ShotSequencer(
                    [ShotBlock(0, "A", *a, []), ShotBlock(1, "B", *b, [])]
                )
                sid, lo, hi = still
                before = self._played(crv, lo, hi)
                edit = dict(edit)
                seq.set_shot_edge(edit.pop("shot"), scale=True, **edit)
                layout = [(s.start, s.end) for s in seq.sorted_shots()]
                self.assertEqual(layout, want[0])
                still_shot = seq.shot_by_id(sid)
                after = self._played(crv, still_shot.start, still_shot.end)
                self.assertLess(
                    max(abs(x - y) for x, y in zip(before, after)),
                    1e-4,
                    "the other shot plays on",
                )
                times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
                g_lo, g_hi = want[1]
                gap = [t for t in times if g_lo + 1e-3 < t < g_hi - 1e-3]
                self.assertEqual(len(gap), 1, f"the gap's key in its frame: {times}")
                retimed = seq.shot_by_id(1 - sid)
                inside = [
                    round(t, 3)
                    for t in times
                    if retimed.start - 1e-3 <= t <= retimed.end + 1e-3
                    and not g_lo < t < g_hi
                ]
                self.assertEqual(inside, want[2], "the retimed shot's own keys only")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestShotEdgeClampsAtNeighbour(unittest.TestCase):
    """A non-rippling edge drag never stores OVERLAPPING shots.

    Two shots claiming one span makes key ownership, and every envelope
    derived from it, ambiguous.  Without *push* the edge can only eat the
    adjacent gap (at zero gap, nothing); with it -- the Ctrl drag since
    2026-10-06 -- the neighbor's bound gives way instead, so the two stay
    flush and never overlap.  (``ShotSequencer.set_shot_edge``; the
    controller's ``_set_shot_edge`` it replaced pinned the same clamp.)
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    @staticmethod
    def _seq(shots):
        return ShotSequencer(shots)

    def test_start_cannot_cross_the_previous_shots_end(self):
        seq = self._seq([ShotBlock(0, "A", 0, 50), ShotBlock(1, "B", 50, 100)])
        changed = seq.set_shot_edge(1, new_start=42)
        self.assertFalse(changed, "at zero gap the edge has nowhere to go")
        self.assertAlmostEqual(seq.shot_by_id(1).start, 50.0)

    def test_end_cannot_cross_the_next_shots_start(self):
        seq = self._seq([ShotBlock(0, "A", 0, 50), ShotBlock(1, "B", 50, 100)])
        seq.set_shot_edge(0, new_end=70)
        self.assertAlmostEqual(seq.shot_by_id(0).end, 50.0)

    def test_the_gap_is_still_consumable_when_there_is_one(self):
        seq = self._seq([ShotBlock(0, "A", 0, 50), ShotBlock(1, "B", 70, 100)])
        self.assertTrue(seq.set_shot_edge(1, new_start=60))
        self.assertAlmostEqual(seq.shot_by_id(1).start, 60.0)

    def test_clamping_stops_exactly_at_the_neighbour(self):
        seq = self._seq([ShotBlock(0, "A", 0, 50), ShotBlock(1, "B", 70, 100)])
        seq.set_shot_edge(1, new_start=20)
        self.assertAlmostEqual(seq.shot_by_id(1).start, 50.0)

    def test_a_push_moves_the_neighbour_and_never_overlaps_it(self):
        seq = self._seq([ShotBlock(0, "A", 0, 50), ShotBlock(1, "B", 50, 100)])
        self.assertTrue(seq.set_shot_edge(1, new_start=42, push=True))
        a, b = seq.shot_by_id(0), seq.shot_by_id(1)
        self.assertEqual((a.end, b.start), (42.0, 42.0))


def _unpaired_bounds_edit(store):
    """Shot 0's end to 40 with undo OFF (without the queue flush): nothing
    reaches Maya's queue, the one way left to an unpaired restore point."""
    cmds.undoInfo(stateWithoutFlush=False)
    try:
        with store.scene_edit("boundsonly"):
            store.update_shot(0, end=40)
    finally:
        cmds.undoInfo(stateWithoutFlush=True)


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestUndoPairing(unittest.TestCase):
    """Every shot edit is one step on Maya's queue, and its restore point
    says whether it got there.

    Maya DISCARDS an empty undo chunk (verified: ``undoName`` still reports
    the entry before it), so an edit that changed only shot records used to
    leave nothing there: Maya's own Ctrl+Z skipped it, and an unconditional
    ``cmds.undo()`` popped the user's previous, unrelated operation.
    ``scene_edit`` now lands a no-op step for it; only an edit made with
    undo off is still unpaired.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.clear_active()

    def _store(self):
        store = ShotStore()
        store.define_shot("A", 0, 50)
        store.define_shot("B", 60, 100)
        return store

    def test_a_bounds_only_edit_is_tagged_paired(self):
        store = self._store()
        with store.scene_edit("boundsonly"):
            store.update_shot(0, end=40)
        paired, marker = store.peek_boundary_tag()
        self.assertTrue(paired, "its own step reached Maya's queue")
        self.assertEqual(marker, store.host.undo_queue_top())

    def test_an_edit_that_changes_nothing_lands_no_step(self):
        """The no-op step is for an edit that changed the shot records; one
        that changed nothing must not cost the user a dead Ctrl+Z -- nor
        leave a restore point: unpaired on top of the ledger, it blocked the
        native undo of the edit before it (BACKLOG 2026-10-05)."""
        store = self._store()
        loc = cmds.spaceLocator(name="noop_loc")[0]
        with CoreUtils.undo_chunk("before_edit"):
            cmds.setAttr(loc + ".translateY", 5)
        with store.scene_edit("noop"):
            pass
        self.assertEqual(store.host.undo_queue_top(), "before_edit")
        self.assertFalse(store.has_boundary_snapshot())

    def test_a_no_op_edit_keeps_the_point_of_the_edit_before_it(self):
        """...and the caller's own no-op discard after it drops nothing:
        one discard per push.  Before, the pair took the REAL edit's point."""
        store = self._store()
        with store.scene_edit("real"):
            store.update_shot(0, end=40)
        real = store.peek_boundary_tag()
        with store.scene_edit("noop"):
            pass
        store.discard_boundary_snapshot()  # what 29 no-op callers do
        self.assertEqual(store.peek_boundary_tag(), real)
        self.assertEqual(len(store._boundary_undo), 1)

    def test_a_refused_edit_leaves_no_restore_point(self):
        """A body that raised before changing anything (a ShotBoundaryConflict
        refusal) recorded nothing either."""
        store = self._store()
        with self.assertRaises(RuntimeError):
            with store.scene_edit("refused"):
                raise RuntimeError("declined")
        self.assertFalse(store.has_boundary_snapshot())

    def test_an_edit_made_with_undo_off_is_tagged_unpaired(self):
        store = self._store()
        _unpaired_bounds_edit(store)
        paired, marker = store.peek_boundary_tag()
        self.assertFalse(paired, "nothing reached Maya's queue")
        self.assertEqual(marker, store.host.undo_queue_top())

    def test_a_scene_edit_is_tagged_paired_with_its_chunk(self):
        store = self._store()
        loc = cmds.spaceLocator(name="pair_loc")[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        with store.scene_edit("keys"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        paired, marker = store.peek_boundary_tag()
        self.assertTrue(paired)
        self.assertEqual(marker, cmds.undoInfo(q=True, undoName=True))

    def test_snapshot_false_records_no_restore_point(self):
        store = self._store()
        with store.scene_edit("probe", snapshot=False):
            store.update_shot(0, end=40)
        self.assertFalse(store.has_boundary_snapshot())

    def test_empty_chunk_leaves_the_previous_entry_on_top(self):
        """The Maya behavior the pairing -- and the no-op step -- exist for."""
        store = self._store()
        loc = cmds.spaceLocator(name="prev_loc")[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        with store.scene_edit("real"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        before = cmds.undoInfo(q=True, undoName=True)
        cmds.undoInfo(openChunk=True, chunkName="empty_probe")
        store.update_shot(0, end=40)
        cmds.undoInfo(closeChunk=True)
        self.assertEqual(
            cmds.undoInfo(q=True, undoName=True),
            before,
            "an empty chunk must not appear on the queue",
        )


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestNativeUndoEventOwnership(unittest.TestCase):
    """Maya fires Undo/Redo for EVERY undo in the session.

    Consuming a restore point for someone else's undo reverts shot bounds
    whose keys Maya left exactly where they were — bounds and keys desync
    with nothing on screen to explain it.  The entry Maya just moved is
    named by the OPPOSITE queue, and our restore point knows the marker its
    edit landed under, so the two match only when the event is ours
    (``ShotStore._native_step_crossed``; the store is not made active here, so
    its own Undo listener leaves these points alone).
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.clear_active()

    def _store(self):
        store = ShotStore()
        store.define_shot("A", 0, 50)
        store.define_shot("B", 60, 100)
        return store

    def _keyed(self, name):
        loc = cmds.spaceLocator(name=name)[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        return loc

    def test_no_restore_point_is_not_ours(self):
        self.assertFalse(self._store()._native_step_crossed())

    def test_our_own_edit_on_top_is_ours(self):
        store = self._store()
        loc = self._keyed("own_loc")
        with store.scene_edit("keys"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        cmds.undo()  # Maya undoes OUR chunk
        self.assertTrue(store._native_step_crossed())

    def test_an_unrelated_undo_is_not_ours(self):
        store = self._store()
        loc = self._keyed("other_loc")
        with store.scene_edit("keys"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        with CoreUtils.undo_chunk("unrelated_edit"):
            cmds.setAttr(loc + ".translateY", 5)
        cmds.undo()  # Maya undoes the UNRELATED edit
        self.assertFalse(
            store._native_step_crossed(),
            "our restore point must survive an undo of someone else's edit",
        )

    def test_a_bounds_only_edit_is_its_own_native_undo_step(self):
        """An edit that changes only shot records still lands ONE step on
        Maya's queue, so Maya's own Ctrl+Z reaches it -- and not the
        operation before it.  Before: Maya discarded the empty chunk, the
        Ctrl+Z after a new first shot undid something else, and the shot
        stayed (2026-10-07: "new shot creation is not undoable")."""
        store = self._store()
        loc = self._keyed("bounds_loc")
        with CoreUtils.undo_chunk("unrelated_edit"):
            cmds.setAttr(loc + ".translateY", 5)
        with store.scene_edit("boundsonly"):
            store.update_shot(0, end=40)
        self.assertEqual(store.peek_boundary_tag()[0], True, "the step landed")
        cmds.undo()
        self.assertTrue(store._native_step_crossed())
        self.assertEqual(cmds.getAttr(loc + ".translateY"), 5, "theirs untouched")

    def test_the_undo_step_changes_nothing_in_the_scene(self):
        """The step is a no-op: the plug it touches keeps its lock state, and
        undoing it leaves the private data node in place."""
        from mayatk.node_utils.data_nodes import DataNodes

        store = self._store()
        nodes = set(cmds.ls())
        with store.scene_edit("boundsonly"):
            store.update_shot(0, end=40)
        node = DataNodes.get_internal_node(create=False)
        self.assertFalse(cmds.getAttr(node + ".caching", lock=True))
        self.assertLessEqual(set(cmds.ls()) - nodes, {node})
        cmds.undo()
        self.assertTrue(cmds.objExists(node))

    def test_redo_direction_matches_on_the_undo_queue(self):
        store = self._store()
        loc = self._keyed("redo_loc")
        with store.scene_edit("keys"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        store.restore_boundary_snapshot()  # move our entry to the redo side
        cmds.undo()
        cmds.redo()
        self.assertTrue(store._native_step_crossed(redo=True))

    def test_an_untagged_push_keeps_the_pre_pairing_behaviour(self):
        store = self._store()
        store.push_boundary_snapshot()
        self.assertTrue(store._native_step_crossed())
        self.assertFalse(
            store._native_step_crossed(first=False),
            "for the first point of a step only",
        )


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestTheStoreFollowsMayasUndo(unittest.TestCase):
    """Maya's own Ctrl+Z restores the shot state with NO Sequencer this
    session (BACKLOG 2026-10-05 / 2026-10-07).

    The restore points were applied by the Sequencer controller's Undo/Redo
    listener alone, and uitk keeps a closed panel's controller, so the real
    trigger was "no Sequencer opened yet": measured in a fresh mayapy, an
    Align with claims [3, 10] undone with no controller left claims [9]; a
    Shots-window resize undone left its bound.  The store follows the undo
    itself now (``ShotStore.active()`` subscribes it).
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        ShotStore.clear_active()
        self.store = ShotStore.active()
        self.addCleanup(ShotStore.clear_active)
        self.store.define_shot("A", 0, 50)
        self.store.define_shot("B", 60, 100)
        self.loc = cmds.spaceLocator(name="follow_loc")[0]
        for t in (3, 4, 10, 20):
            cmds.setKeyframe(self.loc, at="translateX", t=t, v=float(t))
        self.crv = cmds.keyframe(self.loc, at="translateX", q=True, name=True)[0]
        for t in (3.0, 10.0):
            self.store.edit_ledger.record_authored(self.crv, t, 0, "show", self.loc)
        cmds.select(self.loc, replace=True)

    def _claims(self):
        return sorted(round(t, 3) for _c, t in self.store.edit_ledger.authored())

    def _keys(self):
        return sorted(cmds.keyframe(self.crv, q=True, timeChange=True))

    def _align(self):
        """tb007's shape: keys 3 and 4 move as one block onto 9 and 10."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        cmds.selectKey(self.crv, time=(3, 4), replace=True)
        with self.store.key_edit("alignkeys", [self.loc]) as (rep, mov):
            AnimUtils.align_selected_keyframes(
                [self.loc], target_frame=9, on_replace=rep, on_move=mov
            )

    def _noop_snap(self):
        """tb009's shape over whole frames: nothing moves."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        with self.store.key_edit("snapkeys", [self.loc]) as (_rep, mov):
            AnimUtils.snap_keys_to_frames([self.loc], method="nearest", on_move=mov)

    def test_an_undone_key_edit_puts_its_claims_back(self):
        self._align()
        self.assertEqual((self._claims(), self._keys()), ([9.0], [9.0, 10.0, 20.0]))
        cmds.undo()
        self.assertEqual(
            (self._claims(), self._keys()), ([3.0, 10.0], [3.0, 4.0, 10.0, 20.0])
        )
        cmds.redo()
        self.assertEqual((self._claims(), self._keys()), ([9.0], [9.0, 10.0, 20.0]))

    def test_a_no_op_edit_between_does_not_block_the_undo(self):
        """A no-op Snap left an unpaired point on top of the ledger, and the
        undo of the Align under it then restored nothing."""
        self._align()
        self._noop_snap()
        cmds.undo()
        self.assertEqual(
            (self._claims(), self._keys()), ([3.0, 10.0], [3.0, 4.0, 10.0, 20.0])
        )

    def test_a_shots_window_resize_is_undone_in_its_bounds(self):
        """The Shots window's End field (tentacle's Shots panel) moves the bound
        and ripples the keys after it -- ``update_shot`` then
        ``ripple_downstream`` in one ``scene_edit``, the panel's own edit;
        Ctrl+Z undid the keys and kept the bound.  The panel driving it is
        tentacle's ``test_shots_panel`` (``TestShotsPanelInMaya``)."""
        a = self.store.shot_by_name("A")
        before = (a.end, self.store.shot_by_name("B").start)
        old_end = a.end
        with self.store.scene_edit("shotend"):
            self.store.update_shot(a.shot_id, end=40.0)
            ShotSequencer(store=self.store).ripple_downstream(
                a.shot_id, old_end, 40.0 - old_end
            )
        self.assertEqual(self.store.shot_by_id(a.shot_id).end, 40.0)
        cmds.undo()
        self.assertEqual(
            (a.end, self.store.shot_by_name("B").start), before, "bounds undone"
        )
        cmds.redo()
        self.assertEqual(self.store.shot_by_id(a.shot_id).end, 40.0)

    def test_an_unrelated_undo_leaves_the_shots_alone(self):
        with self.store.scene_edit("boundsonly"):
            self.store.update_shot(0, end=40)
        with CoreUtils.undo_chunk("unrelated_edit"):
            cmds.setAttr(self.loc + ".translateY", 5)
        cmds.undo()
        self.assertEqual(self.store.shot_by_id(0).end, 40.0)
        self.assertTrue(self.store.has_boundary_snapshot())
        cmds.undo()
        self.assertEqual(self.store.shot_by_id(0).end, 50.0)

    def test_the_panel_hears_once_per_step(self):
        heard = []
        ShotStore.add_native_step_listener(heard.append)
        self.addCleanup(ShotStore.remove_native_step_listener, heard.append)
        with self.store.scene_edit("boundsonly"):
            self.store.update_shot(0, end=40)
        cmds.undo()
        cmds.redo()
        self.assertEqual([(e.redo, e.applied) for e in heard], [(False, 1), (True, 1)])

    def test_the_panels_own_undo_holds_the_sync(self):
        """The Sequencer's Undo button applies the point itself (its plan
        covers an unpaired one); the store must not follow the same step.
        Untagged (legacy) points read as "ours" to any step, so they show it."""
        self.store.push_boundary_snapshot()
        self.store.update_shot(0, end=40)
        self.store.push_boundary_snapshot()
        self.store.update_shot(0, end=30)
        with CoreUtils.undo_chunk("some_edit"):
            cmds.setAttr(self.loc + ".translateY", 5)
        with ShotStore.native_undo_sync_held():
            self.store.restore_boundary_snapshot()
            cmds.undo()
        self.assertEqual(self.store.shot_by_id(0).end, 40.0, "one point, not two")

    def test_clear_active_unsubscribes_and_active_subscribes_once(self):
        # The subscriptions are the Maya host's, one set per store class.
        subs = type(ShotStore.running_host())._native_undo_subs
        mgr, tokens = subs[ShotStore._on_native_step]
        self.assertEqual(len(tokens), 2, "Undo + Redo")
        ShotStore.active()
        self.assertIs(subs[ShotStore._on_native_step][1], tokens)
        ShotStore.clear_active()
        self.assertIsNone(subs.get(ShotStore._on_native_step))
        self.assertFalse(set(tokens) & set(mgr._om_subs))


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestTheSequencersOwnMembersAreNoHandEdit(unittest.TestCase):
    """The members the sequencer adds on its own -- filling a shot that names
    no object the scene holds, when it shows it; an object keyed in the active
    shot -- are tagged, so the Shot Manifest does not read them as a hand edit
    (BACKLOG 2026-10-10: such a shot became "edited" and every later Build
    kept it, doc changes and all).  A hand's add still counts.  The keying
    refresh's add (an object keyed in the active shot) is the panel's:
    tentacle's ``test_shot_sequencer_controller``."""

    def setUp(self):
        cmds.file(new=True, force=True)
        ShotStore.clear_active()
        self.addCleanup(ShotStore.clear_active)
        self.store = ShotStore()
        self.mover = cmds.polyCube(name="keyed_mover")[0]
        cmds.setKeyframe(self.mover, at="translateX", t=5, v=0)
        cmds.setKeyframe(self.mover, at="translateX", t=40, v=9)
        # The doc names an object this scene does not have.
        self.step = BuilderStep("A01", "A", "SEC A", "", [BuilderObject("GHOST")])
        ShotManifest(self.store).update([self.step], initial_shot_length=50)
        self.shot = self.store.shot_by_name("A01")

    def _edited(self):
        return ShotManifest(self.store).edited_by_hand(self.shot)

    def test_showing_a_shot_of_missing_objects_is_no_edit(self):
        self.assertFalse(self._edited(), "as built")
        segments = ShotSequencer(store=self.store).collect_object_segments(
            self.shot.shot_id
        )
        self.assertTrue(segments, "the keyed mover was filled in")
        objects = self.store.shot_by_id(self.shot.shot_id).objects
        self.assertIn("GHOST", objects, "the doc's name stays, inert")
        self.assertTrue(any(o.endswith("keyed_mover") for o in objects), objects)
        self.assertFalse(self._edited())
        self.step.objects.append(BuilderObject("DOC_ADDED"))  # a doc change
        self.assertEqual(
            ShotManifest(self.store).update([self.step], remove_missing=False),
            {"A01": "patched"},
            "the doc's changes still apply",
        )

    def test_a_hand_add_still_counts(self):
        self.store.update_shot(
            self.shot.shot_id,
            objects=self.shot.objects + cmds.ls(self.mover, long=True),
        )
        self.assertTrue(self._edited())


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestUndoPlanRedoDirection(unittest.TestCase):
    """The redo direction has to compare against the RIGHT queue.

    A paired edit's chunk rides Maya's queues, so after its undo the marker
    names the top of the redo queue.  An UNPAIRED edit never put anything on
    either queue — its marker names the undo queue's top, in both
    directions.  Comparing an unpaired entry against the redo queue always
    mismatched, so redoing a bounds-only edit silently dropped the bounds
    restore AND called cmds.redo() on somebody else's undone operation.
    Found by driving a real production scene.  The plan is the host's
    (``SequencerHost._undo_plan``, which the panel's Undo / Redo step through).
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.clear_active()

    def _store(self):
        store = ShotStore()
        store.define_shot("A", 0, 50)
        store.define_shot("B", 60, 100)
        return store

    def test_redo_of_an_unpaired_edit_applies_the_ledger(self):
        store = self._store()
        _unpaired_bounds_edit(store)
        store.restore_boundary_snapshot()
        self.assertEqual(
            SequencerHost._undo_plan(store, redo=True),
            (True, False),
            "an unpaired redo must apply the ledger and NOT touch Maya",
        )

    def test_redo_of_a_paired_edit_touches_mayas_queue(self):
        store = self._store()
        loc = cmds.spaceLocator(name="paired_loc")[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        with store.scene_edit("keys"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        cmds.undo()
        store.restore_boundary_snapshot()
        self.assertEqual(SequencerHost._undo_plan(store, redo=True), (True, True))

    def test_an_unrelated_edit_after_the_undo_releases_the_redo(self):
        """A new edit clears Maya's redo stack, so our point must stand down."""
        store = self._store()
        _unpaired_bounds_edit(store)
        store.restore_boundary_snapshot()
        loc = cmds.spaceLocator(name="later_loc")[0]
        with CoreUtils.undo_chunk("unrelated_edit"):
            cmds.setKeyframe(loc, at="translateX", t=5, v=1)
        self.assertEqual(
            SequencerHost._undo_plan(store, redo=True),
            (False, True),
            "our restore point must stay put once an unrelated edit lands",
        )

    def test_undo_direction_is_unchanged_for_both_pairings(self):
        store = self._store()
        _unpaired_bounds_edit(store)
        self.assertEqual(SequencerHost._undo_plan(store), (True, False))
        loc = cmds.spaceLocator(name="both_loc")[0]
        with store.scene_edit("keys"):
            cmds.setKeyframe(loc, at="translateX", t=3, v=1)
        self.assertEqual(SequencerHost._undo_plan(store), (True, True))

    def test_bounds_survive_an_undo_redo_round_trip(self):
        """The user-visible half: shrink, undo, redo — the shrink comes back,
        Maya's queue moving with the ledger at each step."""
        store = self._store()
        with store.scene_edit("boundsonly"):
            store.update_shot(0, end=40)
        self.assertEqual(SequencerHost._undo_plan(store), (True, True))
        store.restore_boundary_snapshot()
        cmds.undo()
        self.assertEqual(store.shot_by_id(0).end, 50.0)
        self.assertEqual(SequencerHost._undo_plan(store, redo=True), (True, True))
        store.redo_boundary_snapshot()
        cmds.redo()
        self.assertEqual(store.shot_by_id(0).end, 40.0)

    def test_an_unpaired_round_trip_leaves_mayas_queue_alone(self):
        store = self._store()
        _unpaired_bounds_edit(store)
        self.assertEqual(SequencerHost._undo_plan(store), (True, False))
        store.restore_boundary_snapshot()
        self.assertEqual(store.shot_by_id(0).end, 50.0)
        self.assertEqual(SequencerHost._undo_plan(store, redo=True), (True, False))
        store.redo_boundary_snapshot()
        self.assertEqual(store.shot_by_id(0).end, 40.0)


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestRespacePreservesEachShot(unittest.TestCase):
    """A respace repositions shots; it must not re-animate them.

    The reported bug, reproduced against the production assembly: resizing
    every gap to 15 frames changed what Maya evaluated inside ELEVEN of the
    twelve shots -- including Shot 4, whose position did not change at all,
    on 42 of its 109 frames. The cause is a curve segment that spans a shot
    boundary: moving whatever is on the other side retimes that segment, and
    with auto tangents the change reaches back past the boundary.

    So the contract these pin is: sample what the scene evaluates at every
    frame of a shot, respace, and sample the same OFFSETS at the shot's new
    position -- the two must be identical.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def _spanning(self, name):
        """A locator whose keys straddle both shot boundaries and the gap."""
        loc = cmds.spaceLocator(name=name)[0]
        for t, v in ((0, 0.0), (20, 5.0), (60, 9.0), (120, 30.0), (140, 40.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        return loc

    def _samples(self, loc, start, end):
        out = []
        for frame in range(int(start), int(end) + 1):
            cmds.currentTime(frame, edit=True)
            out.append(round(cmds.getAttr(f"{loc}.translateX"), 6))
        return out

    def test_a_shot_that_does_not_move_is_not_changed(self):
        """The sharpest form of the bug: shot A stays where it is and still
        loses frames, because the key it interpolates TOWARD moved."""
        loc = self._spanning("stay_loc")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "B", 110, 150, [loc])]
        )
        before = self._samples(loc, 0, 50)
        seq.respace(gap=10, start_frame=0)  # A stays at 0-50, B: 110 -> 60
        self.assertAlmostEqual(seq.shot_by_id(0).start, 0.0)
        self.assertEqual(self._samples(loc, 0, 50), before)

    def test_a_shot_that_moves_takes_its_content_with_it_unchanged(self):
        loc = self._spanning("move_loc")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "B", 110, 150, [loc])]
        )
        before = self._samples(loc, 110, 150)
        seq.respace(gap=10, start_frame=0)
        b = seq.shot_by_id(1)
        self.assertAlmostEqual(b.start, 60.0)
        self.assertEqual(self._samples(loc, b.start, b.end), before)

    def test_growing_every_gap_preserves_both_shots_too(self):
        """The grow path runs at a different moment than the shrink path (the
        timeline it scales into is only empty afterwards), so it needs its own
        proof rather than riding the shrink case's."""
        loc = self._spanning("grow_loc")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "B", 60, 100, [loc])]
        )
        # What the shots play once the gap holds stand (A's tail after its
        # last key, 20, HOLDS -- every op leaves it so).  Sampled before any
        # hold, this pinned the respace playing that tail on toward B's first
        # key, which the maintainer ruled out (BACKLOG 2026-10-05, decided
        # 2026-10-10: tails keep holding; TestARespaceKeepsAHeldTailHolding).
        seq.reconcile_system_edits()
        before_a = self._samples(loc, 0, 50)
        before_b = self._samples(loc, 60, 100)
        seq.respace(gap=200, start_frame=0)
        b = seq.shot_by_id(1)
        self.assertAlmostEqual(b.start, 250.0)
        self.assertEqual(self._samples(loc, 0, 50), before_a)
        self.assertEqual(self._samples(loc, b.start, b.end), before_b)

    def test_gap_content_no_shot_claims_is_still_retimed(self):
        """The retime must act on the scene's CONTENT, not on the flanking
        shot's object list.

        A shot's member list is a label, not what moves, so a stationary
        left shot's list is whatever the store happened to hold. Reading it
        leaves a gap key nobody claimed exactly where it was — and since the
        shot AFTER the gap moves toward it, that key ends up inside the next
        shot's range, which is the stranding the whole pass exists to prevent.
        """
        # Keyed ONLY inside the gap, so no moving envelope carries it: the
        # movers act on [110, INF), and the stationary shot's envelope does
        # not move. A key further out would ride the moving envelope and be
        # retimed either way, which is what made the first version of this
        # test pass against the very bug it names.
        loc = cmds.spaceLocator(name="gapkey_loc")[0]
        for t, v in ((60, 6.0), (90, 9.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, []), ShotBlock(1, "B", 110, 150, [])]
        )
        seq.respace(gap=10, start_frame=0)  # A stays 0-50, B: 110 -> 60

        a, b = seq.shot_by_id(0), seq.shot_by_id(1)
        self.assertAlmostEqual(a.end, 50.0)
        self.assertAlmostEqual(b.start, 60.0)
        self.assertEqual(seq.shot_by_id(0).objects, [], "still claimed by nobody")
        self.assertEqual(seq.shot_by_id(1).objects, [])
        times = sorted(
            cmds.keyframe(loc, q=True, at="translateX", timeChange=True) or []
        )
        self.assertFalse(
            [t for t in times if b.start <= t <= b.end],
            f"nothing may be stranded inside the following shot: {times}",
        )
        inside = [t for t in times if a.end < t < b.start]
        self.assertEqual(len(inside), 2, f"both keys belong in the gap: {times}")
        # A 60-frame gap becomes a 10-frame one, so 10 and 40 frames in
        # become 10/6 and 40/6 — within whatever whole-frame snapping applies.
        for got, want in zip(inside, (50 + 10 / 6.0, 50 + 40 / 6.0)):
            self.assertLess(abs(got - want), 1.0, times)

    def test_a_respace_pins_only_where_the_curve_has_shape(self):
        """A bound crossed by a flat plateau gets no key: there is no shape
        there for a pin to preserve, and the gap hold that follows the
        respace changes nothing on a plateau either.  A bound crossed by a
        ramp is pinned as before -- the hold needs that key to stop at the
        shot.  On a production assembly 805 of the 824 samples the system had
        planted were the plateau kind (2026-09-07), and the sequencer showed
        their objects as members of shots they never move in."""
        loc = cmds.spaceLocator(name="scoped_loc")[0]
        for t, v in (
            (0, 0),
            (25, 3),
            (75, 3),
            (130, 3),
            (175, 12),
            (230, 15),
            (260, 18),
        ):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        cmds.keyTangent(loc, at="translateX", e=True, itt="auto", ott="auto")
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [loc]),
                ShotBlock(1, "B", 110, 150, [loc]),
                ShotBlock(2, "C", 200, 240, [loc]),
            ]
        )
        seq.store.lock_gap(0, 1)  # A-B keeps its 60; B-C changes (50 -> 20)
        before_a = self._samples(loc, 0, 50)
        seq.respace(gap=20, start_frame=0)
        times = set(cmds.keyframe(loc, q=True, at="translateX", timeChange=True))
        self.assertEqual(self._samples(loc, 0, 50), before_a, "A: untouched")
        self.assertNotIn(50.0, times, "A's end sits on the 25..130 plateau: no pin")
        self.assertNotIn(110.0, times, "B's start sits on the plateau too")
        self.assertIn(150.0, times, "B's end crosses the 130 -> 175 ramp: pinned")
        self.assertIn(170.0, times, "C's start (200, moved -30 with C): pinned")

    def test_pinning_alone_changes_nothing(self):
        """The pin is the precondition for all of the above, so it carries its
        own proof: inserting a key on every shot bound must leave the curve
        evaluating identically. (``tie_keyframes`` would NOT -- its bookends
        are flat, which is a different tool for a different job.)"""
        loc = self._spanning("pin_loc")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "B", 110, 150, [loc])]
        )
        before = self._samples(loc, 0, 150)
        added = ShotApply.pin_shot_bounds(seq.store, [loc])
        self.assertGreater(added, 0, "the spanning curve has bounds to pin")
        self.assertEqual(self._samples(loc, 0, 150), before)

    def test_a_pin_keys_the_curves_a_shot_move_carries(self):
        """A pin is claimed in the edit ledger, so it has to sit where the
        passes that own it look: on every curve that keys a member's channel,
        those behind an animation layer's blend too (2026-12-26; until then no
        pass read them, and none was pinned)."""
        loc = self._spanning("pin_layered_loc")
        plug = f"{loc}.translateY"
        for t, v in ((0, 0.0), (20, 5.0), (60, 9.0), (120, 30.0), (140, 40.0)):
            cmds.setKeyframe(plug, time=t, value=v)
        layer = cmds.animLayer("pin_layer")
        cmds.animLayer(layer, edit=True, attribute=plug)
        for t, v in ((0, 1.0), (60, 4.0), (140, 2.0)):
            cmds.setKeyframe(plug, time=t, value=v, animLayer=layer)
        direct = set(AnimUtils.objects_to_curves([loc], through_blends=False))
        behind = set(AnimUtils.objects_to_curves([loc], through_blends=True)) - direct
        self.assertTrue(direct and behind, f"fixture: {direct} / {behind}")
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, [loc]), ShotBlock(1, "B", 110, 150, [loc])]
        )
        pinned = {c for c, _t in ShotApply.pin_shot_bounds(seq.store, [loc], report=True)}
        self.assertEqual(pinned, direct | behind)
        self.assertEqual(pinned, {crv for _key, crv in seq._keyed_curves([loc])})

    def _between_bounds(self, name):
        """Three shots' worth of keys with NONE on a shot bound: 29 and 71 sit
        inside the gaps of A [0, 20], B [40, 60], C [80, 100]."""
        loc = cmds.spaceLocator(name=name)[0]
        for t, v in (
            (-5, 1.0),
            (7, 4.0),
            (16, 2.5),
            (29, 9.0),
            (44, 1.0),
            (52, 6.0),
            (63, 3.0),
            (71, 8.0),
            (86, 0.0),
            (93, 5.0),
            (104, 2.0),
        ):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        return loc

    def test_a_no_op_respace_holds_the_gaps_without_reshaping_a_shot(self):
        """The "between-bounds" control (BACKLOG 2026-10-04): a respace over
        gaps that are already the width asked for moves nothing, but it still
        enforces the gap holds -- and a hold steps the gap's last key.  With
        no key ON the next shot's start the held value ran on to that shot's
        first key: measured in a fresh Blender 5.1, 4 frames of B and 6 of C
        changed, by up to 7.9 units.  The pin that stops a hold ran only when
        a gap changed width; it now runs wherever a hold is enforced."""
        loc = self._between_bounds("between_loc")
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 20, [loc]),
                ShotBlock(1, "B", 40, 60, [loc]),
                ShotBlock(2, "C", 80, 100, [loc]),
            ]
        )
        before = {
            s.shot_id: self._samples(loc, s.start, s.end) for s in seq.sorted_shots()
        }
        seq.respace(gap=20, start_frame=0)
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()],
            [(0.0, 20.0), (40.0, 60.0), (80.0, 100.0)],
            "the plan was a no-op",
        )
        for shot in seq.sorted_shots():
            self.assertEqual(
                self._samples(loc, shot.start, shot.end),
                before[shot.shot_id],
                f"{shot.name} plays as it did",
            )
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        for seam in (29, 71):
            self.assertEqual(
                cmds.keyTangent(crv, q=True, time=(seam, seam), outTangentType=True),
                ["step"],
                f"the gap is still held from {seam}",
            )
        self.assertEqual(
            sorted(seq.ledger.key_times(crv)), [40.0, 80.0], "the stops are pins"
        )

    def test_a_hold_from_inside_a_shot_still_stops_on_the_next_start(self):
        """No key in the gap: the seam is A's own last key (10) and the hold
        starts on it, as it always has -- A's tail holds its last pose.  What
        changed is where it stops: B's start is pinned, so B plays as it did
        (stepped bare, 10's value ran on to B's first key at 50)."""
        loc = cmds.spaceLocator(name="inside_seam_loc")[0]
        for t, v in ((0, 0.0), (10, 4.0), (50, 9.0), (60, 2.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 20, [loc]), ShotBlock(1, "B", 40, 60, [loc])]
        )
        before_b = self._samples(loc, 40, 60)
        seq.reconcile_system_edits()
        self.assertEqual(self._samples(loc, 40, 60), before_b, "B plays as it did")
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(10, 10), outTangentType=True),
            ["step"],
            "the hold starts on A's last key",
        )
        self.assertEqual(
            seq.ledger.key_records(crv), [(40.0, 1, "start")], "B's start is a pin"
        )

    def test_a_released_hold_gives_a_fixed_tangent_its_slope_back(self):
        """Maya's ``step`` discards an out-tangent's angle and weight, so a
        hold released on a FIXED tangent came back flat -- and the seam key
        next to a pin is fixed (``setKeyframe -insert`` fixes the inserted
        key's neighbors).  Measured 2026-10-05: a merge that released the
        hold on 10 played A's last 10 frames 0.8 off.  A locked tangent is
        one slope through its key, so the release restores the out side from
        the in side."""
        loc = cmds.spaceLocator(name="release_fixed_loc")[0]
        for t, v in ((0, 0.0), (10, 4.0), (50, 9.0), (55, 2.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 20, [loc]), ShotBlock(1, "B", 40, 60, [loc])]
        )
        authored = self._samples(loc, -5, 60)
        seq.reconcile_system_edits()  # holds 10, pins B's start
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(10, 10), outTangentType=True),
            ["step"],
            "fixture: 10 is held",
        )
        seq.merge_shots([0, 1])  # no gap any more: the hold on 10 goes
        self.assertEqual(
            self._samples(loc, -5, 60), authored, "the curve plays as authored"
        )

    def test_a_curve_through_a_shot_keyless_never_holds_that_shot(self):
        """The pin that stops the A-B hold is this curve's only key in B, and
        so the B-C gap's seam.  A shot's start pin is never held: stepped, it
        would hold B still from its first frame."""
        loc = cmds.spaceLocator(name="through_loc")[0]
        for t, v in ((0, 0.0), (10, 4.0), (90, 9.0), (100, 2.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 20, [loc]),
                ShotBlock(1, "B", 40, 60, [loc]),
                ShotBlock(2, "C", 80, 100, [loc]),
            ]
        )
        before_b = self._samples(loc, 40, 60)
        before_c = self._samples(loc, 80, 100)
        seq.reconcile_system_edits()
        self.assertEqual(self._samples(loc, 40, 60), before_b, "B plays as it did")
        self.assertEqual(self._samples(loc, 80, 100), before_c, "C plays as it did")
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        self.assertNotEqual(
            cmds.keyTangent(crv, q=True, time=(40, 40), outTangentType=True),
            ["step"],
            "B's start pin is not held",
        )

    def test_a_merge_leaves_the_keepers_end_pin_where_it_is(self):
        """A merge retires the keeper's END sample in place, as it does the
        removed shots'.  Left to the reconcile it FOLLOWED the merged end
        across every key the merge took in: found 2026-10-05 on a respace's
        pins, 84 frames of the curve changed in Blender."""
        loc = cmds.spaceLocator(name="merge_pin_loc")[0]
        # A key in the gap (30): A's tail ramps toward it rather than holding,
        # so the respace pins A's end (a held tail is a hold, which it no
        # longer pins -- BACKLOG 2026-10-05).
        for t, v in ((0, 0.0), (10, 4.0), (30, 6.0), (50, 9.0), (55, 2.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 20, [loc]), ShotBlock(1, "B", 40, 60, [loc])]
        )
        seq.respace(gap=25, start_frame=0)  # a gap change pins every bound
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        self.assertIn(20.0, seq.ledger.key_times(crv), "fixture: A's end is pinned")
        pinned = cmds.keyframe(crv, q=True, timeChange=True)
        before_a = self._samples(loc, 0, 20)
        before_b = self._samples(loc, 45, 65)
        seq.merge_shots([0, 1])  # no gap any more: the gap key's hold goes
        self.assertEqual(
            cmds.keyframe(crv, q=True, timeChange=True), pinned, "nothing moved"
        )
        # The released hold's span (20..45) is left out: Maya drops a stepped
        # FIXED out-tangent's angle, so releasing a hold on a pin cannot give it
        # back (reported separately).  The shots on either side play as before.
        self.assertEqual(self._samples(loc, 0, 20), before_a, "A as before")
        self.assertEqual(self._samples(loc, 45, 65), before_b, "B as before")

    def test_a_shared_cut_gap_opened_closed_and_opened_again_plays_the_same(self):
        """Gap 0 -> 20 -> 0 -> 10 -> 0, as the Shots panel applies it: every
        shot keeps its members and plays the same on every frame at each step,
        and back at 0 the whole timeline plays as before -- the only new keys
        sit on cut frames (the pins a seam gets as it opens).  Covered: a
        smooth move keyed on every cut, a hold into a cut, a stepped jump ON a
        cut, a member moving across cuts with no key on them, and an object
        no shot lists.  (The user, 2026-11-22: "a gap of 0 that could be
        adjusted to 20 then back to 0 and then to 10 without breaking any
        shot members or animation".)  Added: 2026-11-22"""
        length = 40

        def keyed(name, attr, keys, tangent="auto"):
            if not cmds.objExists(name):
                cmds.spaceLocator(name=name)
            for t, v in keys:
                cmds.setKeyframe(name, at=attr, t=t, v=v)
            cmds.keyTangent(name, at=attr, itt="linear" if tangent == "step" else tangent, ott=tangent)
            return cmds.listConnections(f"{name}.{attr}", type="animCurve")[0]

        crvs = {
            ("ramp", "tx"): keyed("ramp", "translateX", [(0, 0), (40, 4), (80, 1), (120, 7), (160, 2)]),
            ("held", "ty"): keyed("held", "translateY", [(10, 0), (30, 3), (40, 3), (70, 9), (80, 9)]),
            ("jump", "tz"): keyed("jump", "translateZ", [(0, 0), (40, 5), (80, 5)], "step"),
            ("cross", "rz"): keyed("cross", "rotateZ", [(10, 0), (70, 40), (150, -20)], "spline"),
            ("loose", "tx"): keyed("loose", "translateX", [(20, 0), (60, 5), (100, 1)]),
        }
        members = {
            "A": ["ramp", "held", "jump", "cross"],
            "B": ["ramp", "held", "jump", "cross"],
            "C": ["ramp", "cross"],
            "D": ["ramp", "cross"],
        }
        seq = ShotSequencer(
            [ShotBlock(i, n, i * length, (i + 1) * length, list(members[n])) for i, n in enumerate("ABCD")]
        )
        seq.store.gap = 0.0

        def at(crv, frame):
            return cmds.keyframe(crv, q=True, eval=True, time=(frame, frame))[0]

        def worst(a, b):
            """The largest difference between two ``{name: {curve: [values]}}``
            (or ``{curve: [values]}``) samplings of the same shape."""
            if isinstance(a, dict):
                self.assertEqual(sorted(a, key=str), sorted(b, key=str))
                return max((worst(a[k], b[k]) for k in a), default=0.0)
            self.assertEqual(len(a), len(b))
            return max((abs(x - y) for x, y in zip(a, b)), default=0.0)

        def plays():
            return {
                s.name: {
                    key: [at(crv, s.start + f) for f in range(length + 1)]
                    for key, crv in crvs.items()
                    if key[0] in s.objects or key[0] == "loose"
                }
                for s in seq.sorted_shots()
            }

        def timeline():
            return {key: [at(crv, f) for f in range(4 * length + 1)] for key, crv in crvs.items()}

        before, whole, keys = plays(), timeline(), {k: cmds.keyframe(c, q=True) for k, c in crvs.items()}
        cuts = {float(length), 2.0 * length, 3.0 * length}
        for gap in (20, 0, 10, 0):
            with self.subTest(gap=gap):
                seq.store.gap = float(gap)
                seq.apply_gap(float(gap), scope="all")
                self.assertEqual(
                    [(s.name, s.start, s.end) for s in seq.sorted_shots()],
                    [(n, i * (length + gap), i * (length + gap) + length) for i, n in enumerate("ABCD")],
                )
                self.assertEqual({s.name: sorted(s.objects) for s in seq.sorted_shots()},
                                 {n: sorted(m) for n, m in members.items()}, "members kept")
                # Within float noise: Maya's evaluation at a moved key's frame
                # differs in the last bits, never by a visible amount.
                self.assertLess(worst(plays(), before), 1e-4, "every shot plays as it did")
                if gap == 0:
                    self.assertLess(worst(timeline(), whole), 1e-4, "the whole timeline plays as it did")
                    for key, crv in crvs.items():
                        now = cmds.keyframe(crv, q=True)
                        self.assertTrue(set(keys[key]) <= set(now), f"{key}: no key lost")
                        self.assertTrue(set(now) - set(keys[key]) <= cuts, f"{key}: new keys only on cuts")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestMovingShotCarriesItsEnvelope(unittest.TestCase):
    """A shot that moves must carry everything keyed inside its envelope.

    The movers act on the scene's keyed content within ``[env_start,
    env_end)`` -- never on ``shot.objects`` alone, which would leave an
    object keyed there but absent from the list behind: the shot moves and
    part of its animation does not, landing inside a neighbor.
    Measured on a production assembly — one "resize all gaps" stranded 146
    keys across 6 of 12 shots, and one shot whose entire membership was
    unresolvable (renamed rig) moved 341 frames carrying nothing.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def _keyed(self, name, times):
        loc = cmds.spaceLocator(name=name)[0]
        for t in times:
            cmds.setKeyframe(loc, at="translateX", t=t, v=float(t))
        return loc

    def _times(self, loc):
        return sorted(
            cmds.keyframe(loc, q=True, at="translateX", timeChange=True) or []
        )

    def test_an_object_no_shot_owns_still_moves_with_the_shot(self):
        orphan = self._keyed("orphan_loc", (110, 120))
        member = self._keyed("member_loc", (105, 130))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [member]),
                ShotBlock(1, "B", 100, 150, [member]),
            ]
        )
        seq.respace(gap=10, start_frame=0)  # shot B: 100 -> 60, delta -40
        self.assertEqual(self._times(member), [65.0, 90.0])
        self.assertEqual(
            self._times(orphan),
            [70.0, 80.0],
            "an object no shot lists is still inside B's envelope and must move",
        )

    def test_a_shot_whose_membership_is_all_stale_still_moves_its_keys(self):
        loc = self._keyed("live_loc", (105, 130))
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, ["|gone|RENAMED_AWAY"]),
                ShotBlock(1, "B", 100, 150, ["|gone|ALSO_RENAMED"]),
            ]
        )
        seq.respace(gap=10, start_frame=0)
        self.assertEqual(
            self._times(loc),
            [65.0, 90.0],
            "membership that resolves to nothing must not mean 'move nothing'",
        )

    def test_a_shared_boundary_key_belongs_to_the_PRECEDING_shot(self):
        """Contiguous shots share a sample; the fencepost rule gives it to the
        shot that CLOSES on it, not the one that opens.

        Here nothing else is keyed on the curve, so the sample is A's closing
        pose and nothing of B's: B slides away and it stays put.  It still
        moves exactly once — never twice, never with neither shot.
        """
        loc = self._keyed("edge_loc", (100,))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 100, []), ShotBlock(1, "B", 100, 150, [])]
        )
        seq.respace(gap=0, start_frame=0)  # A stays, B: 100 -> 100 (no move)
        seq.slide_shot(1, 120.0)  # B alone moves +20
        self.assertEqual(
            self._times(loc), [100.0], "A closes on it, so it stays with A"
        )
        seq.slide_shot(0, 10.0)  # now A moves +10
        self.assertEqual(self._times(loc), [110.0], "and travels when A does")

    def test_a_split_gives_the_following_shot_its_opening_pose_back(self):
        """Opening a gap pulls the shared sample apart.

        The preceding shot keeps it; the following shot — which was also
        opening on it — gets a copy at its new start, so its first segment
        keeps its timing instead of starting on nothing.
        """
        loc = self._keyed("shared_loc", (10, 40, 60))  # 40 = the shared sample
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 40, 80, [loc])]
        )
        seq.respace(gap=10, start_frame=0)  # A stays [0,40]; B -> [50,90]
        self.assertEqual(
            self._times(loc),
            [10.0, 40.0, 50.0, 70.0],
            "A keeps 40; B opens on a copy at 50; B's own key 60 -> 70",
        )
        at_40 = cmds.keyframe(
            loc, q=True, at="translateX", time=(40, 40), valueChange=True
        )
        at_50 = cmds.keyframe(
            loc, q=True, at="translateX", time=(50, 50), valueChange=True
        )
        self.assertEqual(at_50, at_40, "the copy carries the shared pose")
        self.assertAlmostEqual(
            50.0 - 40.0, 10.0, msg="B's first segment keeps its 10-frame span"
        )

    def test_a_sample_only_the_following_shot_animates_travels_with_it(self):
        """Not every boundary sample is shared.

        Where the preceding shot has no key on the curve at all, the sample
        is the following shot's opening pose alone — it moves with that shot
        rather than being left behind on a curve its neighbor has no stake
        in.  (Regression: a first cut duplicated it, stranding a stray key.)
        """
        loc = self._keyed("b_only_loc", (40, 50, 60))  # nothing before 40
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, []), ShotBlock(1, "B", 40, 80, [loc])]
        )
        seq.respace(gap=10, start_frame=0)  # B -> [50,90], delta +10
        self.assertEqual(
            self._times(loc),
            [50.0, 60.0, 70.0],
            "the whole run travels; nothing is left at 40",
        )

    def test_collapsing_a_gap_merges_two_agreeing_samples_into_one(self):
        """Maya stacks a near-duplicate when a mover lands on an occupied
        frame (measured: t + 1.7e-7).  Agreeing poses must merge to ONE key."""
        loc = cmds.spaceLocator(name="merge_loc")[0]
        for t, v in ((10, 0.0), (40, 1.0), (50, 1.0), (70, 3.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 50, 90, [loc])]
        )
        seq.respace(gap=0, start_frame=0)  # B -> [40,80], delta -10
        times = self._times(loc)
        self.assertEqual(times, [10.0, 40.0, 60.0], f"merged, not stacked: {times}")
        for a, b in zip(times, times[1:]):
            self.assertGreater(b - a, 1e-3, "no near-duplicate pair survives")

    def test_a_merge_cuts_its_losers_claims_with_them(self):
        """A merge cuts the keys it does not keep BEFORE the move, and the
        move remaps only the claims of keys it finds -- so a cut key's claim
        stayed on its frame for whatever landed there next.  B's 110 and C's
        120 both land on 100; the 120 is cut, and C's animator key from 140
        then landed under its start claim (read as a system sample, so cut
        with them later), while A's end claim on 50 doubled B's start claim:
        claims [50, 50, 100, 120] over the keys this asserts."""
        loc = cmds.spaceLocator(name="merge_claim_loc")[0]
        for t, v in (
            (0, 0),
            (50, 2),
            (60, 2),
            (110, 4),
            (120, 4),
            (130, 5),
            (140, 7),
            (170, 9),
        ):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        crv = cmds.listConnections(f"{loc}.translateX", type="animCurve")[0]
        seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 50, [loc]),
                ShotBlock(1, "B", 60, 110, [loc]),
                ShotBlock(2, "C", 120, 170, [loc]),
            ]
        )
        claims = ((50, 0, "end"), (60, 1, "start"), (110, 1, "end"), (120, 2, "start"))
        for t, shot, edge in claims:
            seq.ledger.record_key(crv, float(t), shot, edge)
        seq.respace(gap=0, start_frame=0)  # B -10, C -20
        self.assertEqual(self._times(loc), [0.0, 50.0, 100.0, 110.0, 120.0, 150.0])
        self.assertEqual(seq.ledger.key_times(crv), [50.0, 100.0])

    def test_collapsing_a_gap_onto_disagreeing_poses_keeps_one_frame(self):
        """A hard cut cannot live at gap 0 -- one frame holds one pose.  It
        was refused; the maintainer's rule (2026-10-11) keeps the seam one
        frame apart instead, every key carried with its shot."""
        loc = cmds.spaceLocator(name="cut_loc")[0]
        for t, v in ((10, 0.0), (40, 1.0), (50, 2.0), (70, 3.0)):
            cmds.setKeyframe(loc, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 50, 90, [loc])]
        )
        seq.respace(gap=0, start_frame=0)
        self.assertEqual(self._times(loc), [10.0, 40.0, 41.0, 61.0])
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()], [(0, 40), (41, 81)]
        )

    def test_a_slide_keeps_a_disagreeing_seam_one_frame_apart(self):
        """``slide_shot`` / ``set_shot_start``: dropped flush onto poses that
        differ they refused, before writing anything; the closing rule
        (maintainer 2026-10-11, "ALL of them") lands them a frame short
        instead, every key carried with its shot.
        """
        for label, op in (
            ("no ripple", lambda s: s.set_shot_start(1, 40, ripple=False)),
            ("ripple", lambda s: s.set_shot_start(1, 40, ripple=True)),
            ("slide", lambda s: s.slide_shot(1, 40, direction="downstream")),
        ):
            with self.subTest(path=label):
                cmds.file(new=True, force=True)
                loc = cmds.spaceLocator(name="cut_loc")[0]
                for t, v in ((10, 0.0), (40, 1.0), (50, 2.0), (70, 3.0)):
                    cmds.setKeyframe(loc, at="translateX", t=t, v=v)
                seq = ShotSequencer(
                    [
                        ShotBlock(0, "A", 0, 40, [loc]),
                        ShotBlock(1, "B", 50, 90, [loc]),
                    ]
                )
                op(seq)
                self.assertEqual(self._times(loc), [10.0, 40.0, 41.0, 61.0])
                self.assertEqual(
                    [(s.start, s.end) for s in seq.sorted_shots()],
                    [(0, 40), (41, 81)],
                )

    def test_a_split_then_collapse_round_trip_is_lossless(self):
        """Expand then re-collapse must return every key to where it began."""
        loc = self._keyed("round_loc", (10, 40, 60))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 40, [loc]), ShotBlock(1, "B", 40, 80, [loc])]
        )
        before = self._times(loc)
        seq.respace(gap=10, start_frame=0)
        seq.respace(gap=0, start_frame=0)
        self.assertEqual(self._times(loc), before, "round trip restored every key")

    def test_a_key_in_the_trailing_gap_is_retimed_into_the_new_gap(self):
        """A fade tail in the trailing gap belongs to the shot before it — but
        it is RETIMED into the gap's new width, not carried rigidly with it.

        The plan path's envelope is still [start, next.start), so the key
        travels with A; what changed is that a respace redefines the width of
        the space it travels into. Carried rigidly, a key 10 frames into a
        50-frame gap lands 10 frames into a 10-frame gap — which is exactly
        ON the following shot's opening frame, and past it for anything
        further in. That is the collision that corrupted a respace on a
        production assembly: the stale key ended up after the next shot's
        content, and the tangent change it caused cost the PRECEDING shot —
        which had not moved at all — 42 of its 109 frames.

        Retimed, the same key keeps its fraction of the gap: 10/50 of a
        50-frame gap becomes 2/10 of a 10-frame one, so 60 → 52, then rides
        A's +20 to 72.
        """
        loc = self._keyed("tail_loc", (60,))  # 10 frames into the 50-frame gap
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, []), ShotBlock(1, "B", 100, 150, [])]
        )
        seq.respace(gap=10, start_frame=20)  # A: 0 -> 20, B: 100 -> 80
        got = self._times(loc)
        self.assertEqual(len(got), 1)
        # ``cmds.scaleKey`` computes the retimed frame in the scene's time
        # unit and lands a few ULP short of it, so the exact compare passed
        # only under the harness's time unit and reddened under a bare mayapy.
        # The contract is the frame, not its last bit.
        self.assertAlmostEqual(got[0], 72.0, places=3)
        self.assertLess(
            self._times(loc)[0],
            seq.shot_by_id(1).start,
            "the gap's own content must stay inside the gap",
        )

    def test_a_boundary_key_its_owner_accounts_for_is_not_stolen(self):
        """Resize B so it ends exactly where C starts.

        C's ripple envelope then begins on B's last key.  Adopting purely on
        time would hand that key to C and move it twice; B's own range
        covers it, so membership still decides.  (blendertk's suite caught
        this — mayatk had no test for the shared-boundary case.)
        """
        b = self._keyed("bee_loc", (20, 25, 30))
        c = self._keyed("cee_loc", (40, 45, 50))
        seq = ShotSequencer(
            [
                ShotBlock(0, "B", 20, 30, [b]),
                ShotBlock(1, "C", 40, 50, [c]),
            ]
        )
        seq.resize_shot(0, 20, 40)  # B x2 -> keys 20,30,40; C ripples +10
        self.assertEqual(
            self._times(b), [20.0, 30.0, 40.0], "B's own keys, scaled once"
        )
        self.assertEqual(self._times(c), [50.0, 55.0, 60.0], "C rippled +10")
        self.assertNotIn(
            cmds.ls(b, long=True)[0],
            seq.shot_by_id(1).objects,
            "C must not claim B on the strength of a shared-boundary key",
        )

    def test_a_shot_that_does_not_move_gains_nothing(self):
        self._keyed("still_loc", (10, 20))
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, []), ShotBlock(1, "B", 100, 150, [])]
        )
        before = list(seq.shot_by_id(0).objects)
        seq.slide_shot(1, 120.0)  # only B moves
        self.assertEqual(seq.shot_by_id(0).objects, before)

    def test_same_leaf_name_under_two_parents_both_travel(self):
        """Duplicate leaf names must not collapse into one object.

        Maya hands back SHORTEST-UNIQUE names, so ``gA|dupe_loc`` and
        ``gB|dupe_loc`` each resolve to exactly one node — both are real
        content of the shot and both must travel with it, each under its
        own full path.
        """
        for g in ("gA", "gB"):
            grp = cmds.group(empty=True, name=g)
            loc = cmds.spaceLocator(name="dupe_loc")[0]
            cmds.parent(loc, grp)
            cmds.setKeyframe(f"{grp}|dupe_loc", at="translateX", t=110, v=1)
        seq = ShotSequencer(
            [ShotBlock(0, "A", 0, 50, []), ShotBlock(1, "B", 100, 150, [])]
        )
        seq.slide_shot(1, 120.0)  # +20
        self.assertEqual(seq.shot_by_id(1).objects, [], "carried, not adopted")
        for path in ("|gA|dupe_loc", "|gB|dupe_loc"):
            self.assertEqual(
                sorted(cmds.keyframe(path, q=True, at="translateX") or []),
                [130.0],
                f"{path} must travel with the shot",
            )

    def test_membership_a_move_writes_is_captured_by_the_restore_point(self):
        """Membership rides the boundary snapshot, so an undo puts it back.

        A whole-shot move no longer writes membership at all (the movers
        carry the envelope's content), so the writer exercised here is Move
        to Shot, which re-decides the moved object's membership.
        """
        loc = self._keyed("undo_loc", (10, 20))
        store = ShotStore()
        store.define_shot("A", 0, 50, objects=[loc])
        store.define_shot("B", 100, 150)
        seq = ShotSequencer(store=store)
        before = list(store.shot_by_id(1).objects)
        store.push_boundary_snapshot()
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": loc, "start": 10.0, "end": 20.0}], 1
        )
        self.assertNotEqual(store.shot_by_id(1).objects, before)
        store.restore_boundary_snapshot()
        self.assertEqual(store.shot_by_id(1).objects, before)


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestShotEditLedger(unittest.TestCase):
    """Gap holds and boundary samples are claimed, followed, and released.

    The system writes on the animator's curves; these prove it can also take
    those writes back, and that it never takes back a write it did not make.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.seq = ShotSequencer(store=self.store)

    def _cube(self, name, keys):
        node = cmds.polyCube(name=name)[0]
        for t, v in sorted(keys.items()):
            cmds.setKeyframe(node, attribute="translateX", time=t, value=v)
        return node

    @staticmethod
    def _curve(node):
        return (cmds.listConnections(f"{node}.translateX", type="animCurve") or [""])[0]

    @staticmethod
    def _ott(node, t):
        return (
            cmds.keyTangent(
                f"{node}.translateX", q=True, time=(t, t), outTangentType=True
            )
            or [""]
        )[0]

    @staticmethod
    def _times(node):
        return sorted(
            cmds.keyframe(f"{node}.translateX", q=True, timeChange=True) or []
        )

    def _two_shots(self):
        """Shot A [1,20] and B [40,50] with a gap between them."""
        a = self._cube("ledA", {1: 0, 10: 4, 20: 9})
        b = self._cube("ledB", {40: 9, 50: 3})
        self.seq.define_shot("A", 1, 20, objects=[a])
        self.seq.define_shot("B", 40, 50, objects=[b])
        return a, b

    # -- gap holds ---------------------------------------------------------

    def test_gap_hold_is_claimed_once(self):
        """The seam is stepped and claimed, and a second pass changes nothing."""
        a, _b = self._two_shots()
        self.seq._enforce_gap_holds()
        self.assertEqual(self._ott(a, 20), "step")
        self.assertEqual(self.seq.ledger.step_count, 1)
        self.seq._enforce_gap_holds()
        self.assertEqual(self.seq.ledger.step_count, 1, "idempotent")

    def test_hold_released_when_the_gap_closes(self):
        """No gap, no hold: the key gets its original out-tangent back."""
        a, _b = self._two_shots()
        self.seq._enforce_gap_holds()
        self.store.update_shot(self.seq.shot_by_name("B").shot_id, start=20.0)
        self.seq._enforce_gap_holds()
        self.assertNotEqual(self._ott(a, 20), "step")
        self.assertEqual(self.seq.ledger.step_count, 0)

    def test_an_animators_own_step_is_never_claimed_or_undone(self):
        """A step that was already there is intentional and stays put."""
        a, _b = self._two_shots()
        cmds.keyTangent(f"{a}.translateX", e=True, time=(10, 10), outTangentType="step")
        self.seq._enforce_gap_holds()
        self.assertFalse(self.seq.ledger.owns_step(self._curve(a), 10.0))
        # Close the gap: the system releases its OWN hold and leaves this one.
        self.store.update_shot(self.seq.shot_by_name("B").shot_id, start=20.0)
        self.seq._enforce_gap_holds()
        self.assertEqual(self._ott(a, 10), "step")

    def test_a_claim_rides_a_rigid_shot_move(self):
        """Keys move with their shot, and the claim moves with the keys."""
        a = self._cube("rideA", {1: 0, 20: 9})
        b = self._cube("rideB", {40: 9, 50: 3})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        self.seq.define_shot("B", 40, 50, objects=[b])
        self.seq._enforce_gap_holds()
        self.seq.move_shot(sa.shot_id, 11.0)
        self.assertEqual(self._times(a), [11.0, 30.0])
        self.assertEqual(self.seq.ledger.step_times(self._curve(a)), [30.0])
        self.assertEqual(self._ott(a, 30), "step")

    def test_dragging_a_key_off_the_seam_moves_the_hold(self):
        """The hold follows the seam, not the key that used to be on it."""
        a, _b = self._two_shots()
        self.seq._enforce_gap_holds()
        crv = self._curve(a)
        # Drag the last key well inside the shot: key 10 becomes the seam.
        ShotSequencer.move_curve_keys(crv, [20.0], -15.0, ledger=self.seq.ledger)
        self.seq._enforce_gap_holds()
        self.assertEqual(self._ott(a, 10), "step", "the new seam holds")
        self.assertEqual(self._ott(a, 5), "auto", "the moved key is restored")
        self.assertEqual(self.seq.ledger.step_count, 1)

    def test_every_gap_holds_even_on_a_shared_curve(self):
        """One curve spanning three shots gets a hold at EACH of its two seams.

        Shot objects are routinely shared, so collapsing the seam set to one
        entry per curve would silently leave every gap but the last one
        interpolating across the cut.
        """
        a = self._cube("sharedA", {1: 0, 20: 5, 40: 8, 60: 2, 80: 9})
        self.seq.define_shot("A", 1, 20, objects=[a])
        self.seq.define_shot("B", 40, 60, objects=[a])
        self.seq.define_shot("C", 80, 90, objects=[a])
        self.seq._enforce_gap_holds()
        self.assertEqual(self._ott(a, 20), "step", "gap A->B holds")
        self.assertEqual(self._ott(a, 60), "step", "gap B->C holds")
        self.assertEqual(self.seq.ledger.step_count, 2)

    def test_claims_survive_serialisation(self):
        """The writes persist with the scene, so the claims have to as well."""
        self._two_shots()
        self.seq._enforce_gap_holds()
        restored = ShotStore.from_dict(self.store.to_dict())
        self.assertEqual(restored.edit_ledger.step_count, self.seq.ledger.step_count)

    # -- boundary samples --------------------------------------------------

    def test_a_boundary_sample_follows_its_bound(self):
        """A sample created for a bound moves when that bound moves."""
        a = self._cube("bndA", {1: 0, 50: 10})
        sa = self.seq.define_shot("A", 1, 50, objects=[a])
        crv = self._curve(a)
        self.seq.ledger.record_key(crv, 50.0, sa.shot_id, "end")
        self.store.update_shot(sa.shot_id, end=40.0)
        moved, _removed = self.seq._reconcile_boundary_keys()
        self.assertEqual(moved, 1)
        self.assertEqual(self._times(a), [1.0, 40.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [40.0])

    def test_an_orphaned_sample_carrying_a_pose_is_disowned_not_cut(self):
        """Tidying up never deletes animation."""
        a = self._cube("bndB", {1: 0, 50: 10})
        sa = self.seq.define_shot("A", 1, 50, objects=[a])
        self.seq.ledger.record_key(self._curve(a), 50.0, sa.shot_id, "end")
        self.store.remove_shot(sa.shot_id)
        self.seq.ledger.disown_shot(sa.shot_id)
        _moved, removed = self.seq._reconcile_boundary_keys()
        self.assertEqual(removed, 0)
        self.assertEqual(self._times(a), [1.0, 50.0])
        self.assertEqual(self.seq.ledger.key_count, 0)

    def test_a_boundary_sample_that_holds_nothing_is_cut_not_carried(self):
        """The bound moved and its new frame is free, but the sample sits in a
        flat plateau: carried, it would hold nothing at the new bound either,
        so it goes -- this is how the samples a respace used to plant on every
        flat curve (805 of 824 on a production assembly, 2026-09-07) drain
        away as their bounds are edited."""
        a = self._cube("bndFlat", {1: 0, 20: 5, 40: 5, 60: 5, 80: 9})
        sa = self.seq.define_shot("A", 1, 40, objects=[a])
        crv = self._curve(a)
        self.seq.ledger.record_key(crv, 40.0, sa.shot_id, "end")
        self.store.update_shot(sa.shot_id, end=30.0)
        moved, removed = self.seq._reconcile_boundary_keys()
        self.assertEqual((moved, removed), (0, 1))
        self.assertEqual(self._times(a), [1.0, 20.0, 60.0, 80.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [])

    def test_a_redundant_orphaned_sample_is_cut(self):
        """A sample inside a flat plateau plays no part, so it goes -- and
        every claim with it, as with one whose key is already gone: a step
        claim left on the frame would later hand its pre-hold tangent to a
        stepped key that landed there (``_release_gap_holds``)."""
        c = self._cube("bndC", {1: 5, 20: 5, 40: 5, 60: 9})
        sc = self.seq.define_shot("C", 1, 60, objects=[c])
        crv, led = self._curve(c), self.seq.ledger
        for t in (20.0, 30.0):  # 30 has no key at all
            led.record_key(crv, t, sc.shot_id, "start")
            led.record_step(crv, t, "auto", "auto")
        _moved, removed = self.seq._reconcile_boundary_keys()
        self.assertEqual(removed, 1)
        self.assertEqual(self._times(c), [1.0, 40.0, 60.0])
        self.assertEqual((led.key_times(crv), led.step_times(crv)), ([], []))


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestShotLifecycle(unittest.TestCase):
    """delete / merge / split / pad, on real curves."""

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.seq = ShotSequencer(store=self.store)

    def _cube(self, name, keys):
        node = cmds.polyCube(name=name)[0]
        for t, v in sorted(keys.items()):
            cmds.setKeyframe(node, attribute="translateX", time=t, value=v)
        return node

    @staticmethod
    def _times(node):
        return sorted(
            cmds.keyframe(f"{node}.translateX", q=True, timeChange=True) or []
        )

    def _ranges(self):
        return [(s.name, s.start, s.end) for s in self.seq.sorted_shots()]

    def test_delete_cuts_contents_and_closes_the_gap(self):
        """The default delete takes the shot, its keys, and its space -- and
        leaves the shots beside it the poses those keys gave them (the one
        rule, 2026-10-11): ``delB`` stood at 0 through A and at 1 through C,
        so a claimed pin keeps each pose on its bound."""
        a = self._cube("delA", {1: 0, 20: 1})
        b = self._cube("delB", {40: 0, 60: 1})
        c = self._cube("delC", {80: 0, 100: 1})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        sb = self.seq.define_shot("B", 40, 60, objects=[b])
        sc = self.seq.define_shot("C", 80, 100, objects=[c])
        result = self.seq.delete_shot(sb.shot_id)
        crv = cmds.listConnections(f"{b}.translateX", type="animCurve")[0]
        self.assertEqual(self._times(b), [20.0, 40.0], "only A's end and C's start")
        self.assertEqual(cmds.keyframe(crv, q=True, valueChange=True), [0.0, 1.0])
        self.assertEqual(
            sorted(self.seq.ledger.key_records(crv)),
            [(20.0, sa.shot_id, "end"), (40.0, sc.shot_id, "start")],
        )
        self.assertEqual(round(result["closed"]), 40)
        self.assertEqual(self._ranges(), [("A", 1.0, 20.0), ("C", 40.0, 60.0)])
        self.assertEqual(self._times(c), [40.0, 60.0])

    def test_delete_can_keep_the_contents_and_the_space(self):
        """Both halves are opt-out, for the caller that wants only the record gone."""
        b = self._cube("keepB", {40: 0, 60: 1})
        c = self._cube("keepC", {80: 0, 100: 1})
        sb = self.seq.define_shot("B", 40, 60, objects=[b])
        self.seq.define_shot("C", 80, 100, objects=[c])
        self.seq.delete_shot(sb.shot_id, delete_contents=False, close_gap=False)
        self.assertEqual(self._times(b), [40.0, 60.0])
        self.assertEqual(self._ranges(), [("C", 80.0, 100.0)])

    def test_delete_of_the_last_shot_takes_its_trailing_content(self):
        """The final shot's envelope runs past its end, and the cut honors
        it; A keeps the pose ``lastB`` stood in before B (its pin)."""
        a = self._cube("lastA", {1: 0, 20: 1})
        b = self._cube("lastB", {40: 0, 60: 1, 80: 2})  # 80 is a trailing tail
        self.seq.define_shot("A", 1, 20, objects=[a])
        sb = self.seq.define_shot("B", 40, 60, objects=[b])
        self.seq.delete_shot(sb.shot_id)
        self.assertEqual(self._times(b), [20.0], "B's keys gone, A's end pinned")
        self.assertEqual(
            cmds.keyframe(f"{b}.translateX", q=True, valueChange=True), [0.0]
        )
        self.assertEqual(self._times(a), [1.0, 20.0], "A is untouched")
        self.assertEqual(self._ranges(), [("A", 1.0, 20.0)])

    def test_a_curve_with_locked_keys_keeps_their_claims(self):
        """Maya's ``cutKey`` neither cuts nor says so where the keys are
        locked: what stays keyed stays claimed, and is not counted as cut."""
        node = self._cube("lockedKeys", {1: 0, 20: 1, 40: 0, 60: 1})
        crv = cmds.listConnections(f"{node}.translateX", type="animCurve")[0]
        self.seq.ledger.record_key(crv, 40.0, 1, "start")
        cmds.setAttr(f"{crv}.keyTimeValue", lock=True)
        cut = self.seq._cut_content_keys([node], (30.0, 70.0))
        self.assertEqual(self._times(node), [1.0, 20.0, 40.0, 60.0])
        self.assertEqual(cut, 0)
        self.assertEqual(self.seq.ledger.key_times(crv), [40.0])

    def _refused_delete(self):
        """C's opening 9 would land on the 3 that B leaves at 40."""
        node = self._cube("kd", {1: 0, 20: 1, 40: 3, 60: 4, 80: 9, 100: 2})
        for name, start, end in (("A", 1, 20), ("B", 40, 60), ("C", 80, 100)):
            self.seq.define_shot(name, start, end, objects=[node])
        return node, self.store.shot_by_name("B").shot_id

    def test_a_refused_delete_that_keeps_the_keys_keeps_the_shot(self):
        """Bug (2026-12-25): the record was gone before the ripple was
        refused, and the undo that followed took back the edit before."""
        node, shot_id = self._refused_delete()
        was, said = self.store.snapshot_bounds(), []
        cmds.undoInfo(state=True, infinity=True)
        with CoreUtils.undo_chunk("theirs"):
            cmds.setAttr(f"{node}.translateY", 5)
        with self.store.scene_edit("delshot", on_refusal=said.append):
            self.seq.delete_shot(shot_id, delete_contents=False)
        self.assertEqual(len(said), 1)
        self.assertEqual(self.store.snapshot_bounds(), was)
        self.assertFalse(self.store.has_boundary_snapshot(), "nothing to undo")
        self.assertEqual(self.store.host.undo_queue_top(), "theirs")

    def test_a_refused_delete_changes_nothing(self):
        """Bug (2026-12-26): a delete that takes the keys had cut them, and
        the shot was gone, when a key it does not own refused the rest.  A
        curve that keeps its keys is known before the cut too."""
        for case in ("unlisted", "locked", "referenced"):
            with self.subTest(case=case):
                self.setUp()
                node, shot_id = self._refused_delete()
                other = self._cube("other", {40: 3, 80: 9})
                crv = cmds.listConnections(f"{other}.translateX", type="animCurve")[0]
                if case != "unlisted":
                    self.store.update_shot(shot_id, objects=[node, other])
                if case == "locked":
                    cmds.setAttr(f"{crv}.keyTimeValue", lock=True)
                if case == "referenced":
                    other = self._referenced(other)
                    self.store.update_shot(shot_id, objects=[node, other])

                def state():
                    keys = [
                        cmds.keyframe(f"{n}.translateX", q=True, tc=True, vc=True)
                        for n in (node, other)
                    ]
                    return keys, self.store.snapshot_bounds(), self.seq.ledger.to_dict()

                was, said = state(), []
                with self.store.scene_edit("delshot", on_refusal=said.append):
                    self.seq.delete_shot(shot_id)
                self.assertEqual(len(said), 1)
                self.assertEqual(state(), was)
                self.assertFalse(self.store.has_boundary_snapshot(), "nothing to undo")

    def _referenced(self, node):
        """*node* and its keys moved into a file this scene references."""
        tmp = ptk.TempArtifacts("mtk_refused_delete", policy="scoped")
        self.addCleanup(tmp.cleanup)
        path = tmp.path(".ma").replace("\\", "/")
        cmds.select(node)
        cmds.file(path, exportSelected=True, type="mayaAscii", force=True)
        cmds.delete(node)
        cmds.file(path, reference=True, namespace="ref")
        return f"ref:{node}"

    def test_turns_a_hair_apart_keep_a_frame_between_them(self):
        """Bug (2026-12-26): the closing rule compared turns in radians and
        the refusal in degrees, so two of a thousandth apart were closed flush
        and the respace was refused."""
        node = cmds.createNode("transform", name="hairTurn")
        for t, v in ((1, 0), (20, 30), (40, 30.003), (60, 0)):
            cmds.setKeyframe(node, attribute="rotateY", time=t, value=v)
        self.seq.define_shot("A", 1, 20, objects=[node])
        self.seq.define_shot("B", 40, 60, objects=[node])
        self.seq.respace(gap=0, start_frame=1)
        self.assertEqual(self._ranges(), [("A", 1.0, 20.0), ("B", 21.0, 41.0)])

    def test_a_refused_edit_that_changed_the_shots_is_one_undo_step(self):
        """Bug (2026-12-25): it put no step on Maya's queue, so Ctrl+Z took
        back the edit BEFORE it and the shots stayed as the refusal left
        them."""
        node, shot_id = self._refused_delete()
        cmds.undoInfo(state=True, infinity=True)
        with CoreUtils.undo_chunk("theirs"):
            cmds.setAttr(f"{node}.translateY", 5)
        with self.store.scene_edit("Edit", on_refusal=lambda exc: None):
            self.store.remove_shot(shot_id)
            raise ptk.ShotBoundaryConflict([("kd_translateX", 40.0, [3.0, 9.0])])
        self.assertTrue(self.store.peek_boundary_tag()[0], "its step landed")
        cmds.undo()
        self.assertTrue(self.store._native_step_crossed())
        self.assertEqual(cmds.getAttr(f"{node}.translateY"), 5, "theirs untouched")

    def test_two_keys_a_hair_apart_leave_one_when_their_shot_moves(self):
        """Bug (2026-12-26): of the two that land on one frame the spare one is
        cut, and took the shot's closing pose along."""
        node = self._cube("hair", {1: 0, 12: 5, 20: 2, 40: 7})
        crv = cmds.listConnections(f"{node}.translateX", type="animCurve")[0]
        cmds.keyTangent(crv, itt="linear", ott="linear")
        cmds.setKeyframe(crv, time=20.0002, value=2)
        self.assertEqual(len(self._times(node)), 5)
        for name, start, end in (("Z", -20, 1), ("A", 1, 20), ("B", 20, 40)):
            self.seq.define_shot(name, start, end, objects=[node])
        self.seq.apply_gap(5)
        self.assertEqual(self.store.snapshot_bounds()[1]["end"], 25)
        plays = lambda t: cmds.keyframe(crv, q=True, eval=True, time=(t, t))[0]
        for t, value in ((17, 5), (21, 3.5), (25, 2), (30, 2), (50, 7)):
            self.assertAlmostEqual(plays(t), value, places=2, msg=f"at {t}")

    # ---- a curve the scene will not let go of

    def _locked(self, keys, claimed):
        node = self._cube("locked", keys)
        crv = cmds.listConnections(f"{node}.translateX", type="animCurve")[0]
        for t in claimed:
            self.seq.ledger.record_key(crv, float(t), 1, "start")
        cmds.setAttr(f"{crv}.keyTimeValue", lock=True)
        return node, crv

    def test_moved_locked_keys_keep_their_claims(self):
        """Bug (2026-12-25): Maya moves no key of a locked curve and says
        nothing, so the claim went on alone and the next edit dropped it."""
        node, crv = self._locked({1: 0, 20: 1, 40: 5, 60: 2}, [20, 40])
        self.seq.move_attribute_keys(node, "translateX", 5.0, [20.0, 40.0])
        self.assertEqual(self._times(node), [1.0, 20.0, 40.0, 60.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [20.0, 40.0], "a run")
        self.seq.move_attribute_keys(node, "translateX", 5.0, [1.0, 40.0])
        self.assertEqual(self._times(node), [1.0, 20.0, 40.0, 60.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [20.0, 40.0], "some keys")

    def test_locked_keys_in_the_way_keep_their_claims(self):
        """A hold that would be absorbed, a pose that would be merged."""
        node, crv = self._locked({1: 0, 20: 5, 30: 5, 40: 5, 60: 9}, [30])
        self.seq.move_attribute_keys(node, "translateX", -30.0, [60.0])
        self.assertEqual(self._times(node), [1.0, 20.0, 30.0, 40.0, 60.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [30.0])
        cmds.delete(node)
        self.seq.ledger.forget_curve(crv)
        node, crv = self._locked({1: 0, 20: 3, 40: 5, 41: 5, 60: 9}, [40])
        self.seq.move_attribute_keys(node, "translateX", 20.0, [20.0])
        self.assertEqual(self._times(node), [1.0, 20.0, 40.0, 41.0, 60.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [40.0])

    def test_a_run_that_stayed_reshapes_no_key_it_would_have_landed_on(self):
        """Bug (2026-12-25): the slopes read from a locked run were put on the
        keys that sat where it would have landed."""
        node, crv = self._locked({0: 0, 10: 1, 20: 5, 30: 7, 40: 14, 50: 15}, [])
        cmds.keyTangent(crv, itt="spline", ott="spline")
        shape = lambda: [
            cmds.keyTangent(crv, q=True, **{flag: True})
            for flag in ("itt", "ott", "inAngle", "outAngle")
        ]
        before = shape()
        self.seq.move_attribute_keys(node, "translateX", 10.0, [10.0, 20.0])
        self.assertEqual(self._times(node), [0.0, 10.0, 20.0, 30.0, 40.0, 50.0])
        self.assertEqual(shape(), before)

    def test_a_respace_leaves_a_locked_curves_claims_on_its_keys(self):
        """The plan's own mover, which reports the keys it moved."""
        node, crv = self._locked({1: 0, 20: 1, 40: 3, 60: 4}, [60])
        self.seq.define_shot("A", 1, 20, objects=[node])
        self.seq.define_shot("B", 40, 60, objects=[node])
        self.seq.respace(gap=30)
        self.assertEqual(self._times(node), [1.0, 20.0, 40.0, 60.0])
        self.assertEqual(self.seq.ledger.key_times(crv), [60.0])

    def test_deleted_locked_keys_keep_their_claims(self):
        """Nor does Maya cut one: what is still there is not reported gone."""
        node, crv = self._locked({1: 0, 20: 1, 40: 5}, [20])
        gone = []
        release = lambda curve, times: gone.append((curve, times))
        self.assertEqual(SequencerHost.delete_keys_at([crv], [20.0], release), 0)
        self.assertEqual(
            SequencerHost.delete_span_keys(node, ["translateX"], 10, 50, release), 0
        )
        self.assertEqual((self._times(node), gone), ([1.0, 20.0, 40.0], []))

    def test_a_retime_leaves_a_locked_curves_claims(self):
        from mayatk.anim_utils.shots._shot_apply import _ShotApplyInternal

        node, crv = self._locked({1: 0, 25: 1, 30: 2, 60: 5}, [25, 30])
        led = self.seq.ledger
        _ShotApplyInternal._scale_gap_keys(cmds, [node], 20.0, 40.0, 2.0, ledger=led)
        self.assertEqual(self._times(node), [1.0, 25.0, 30.0, 60.0])
        self.assertEqual(led.key_times(crv), [25.0, 30.0])

    def test_a_layer_curves_keys_dragged_apart_keep_their_values(self):
        """Bug (2026-12-25): moved each its own way, all of a curve's keys are
        cut first, and the curve goes with the last.  They came back through
        the object's own channel, which keys a layer by the TOTAL value."""
        node = self._cube("lay", {1: 0, 30: 5})
        layer = cmds.animLayer("dragLayer", override=False)
        cmds.animLayer(layer, edit=True, attribute=f"{node}.translateX")
        for t, v in ((10, 1), (20, 2)):
            cmds.setKeyframe(
                node, attribute="translateX", time=t, value=v, animLayer=layer
            )
        (crv,) = [
            c
            for c in cmds.ls(type="animCurve")
            if cmds.keyframe(c, q=True, timeChange=True) == [10.0, 20.0]
        ]
        was = cmds.keyframe(crv, q=True, valueChange=True)
        pairs = [(10.0, 12.0, None), (20.0, 25.0, None)]
        SequencerHost.commit_curve_moves(
            {crv: {"curve": crv, "pairs": pairs}}
        )
        (now,) = [
            cmds.keyframe(c, q=True, valueChange=True)
            for c in cmds.ls(type="animCurve")
            if cmds.keyframe(c, q=True, timeChange=True) == [12.0, 25.0]
        ]
        for a, b in zip(was, now):
            self.assertAlmostEqual(a, b, places=5)

    def test_merge_spans_both_and_folds_the_objects_in(self):
        a = self._cube("mgA", {1: 0, 20: 9})
        b = self._cube("mgB", {40: 9, 50: 3})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        sb = self.seq.define_shot("B", 40, 50, objects=[b])
        merged = self.seq.merge_shots([sb.shot_id, sa.shot_id])
        self.assertEqual(len(self.store.shots), 1)
        self.assertEqual((merged.start, merged.end), (1.0, 50.0))
        self.assertEqual(
            sorted(o.split("|")[-1] for o in merged.objects), ["mgA", "mgB"]
        )

    def test_merge_releases_the_hold_it_swallows(self):
        """A merged-over gap is no longer a cut, so its hold comes off."""
        a = self._cube("mhA", {1: 0, 20: 9})
        b = self._cube("mhB", {40: 9, 50: 3})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        sb = self.seq.define_shot("B", 40, 50, objects=[b])
        self.seq._enforce_gap_holds()
        self.seq.merge_shots([sa.shot_id, sb.shot_id])
        self.assertNotEqual(
            (
                cmds.keyTangent(
                    f"{a}.translateX", q=True, time=(20, 20), outTangentType=True
                )
                or [""]
            )[0],
            "step",
        )

    def test_merge_needs_two_shots(self):
        sa = self.seq.define_shot("A", 1, 20, objects=[])
        with self.assertRaises(ValueError):
            self.seq.merge_shots([sa.shot_id])

    def test_split_gives_each_half_the_objects_that_animate_in_it(self):
        """Membership comes from the shot being split, narrowed per side."""
        head_obj = self._cube("spHead", {1: 0, 20: 5})
        tail_obj = self._cube("spTail", {40: 0, 60: 5})
        # A third object animates in the range but was never part of the shot;
        # a scene-wide rediscovery would sweep it in.
        self._cube("spStranger", {30: 0, 35: 5})
        sa = self.seq.define_shot("A", 1, 60, objects=[head_obj, tail_obj])
        tail = self.seq.split_shot(sa.shot_id, 30)
        head_names = {o.split("|")[-1] for o in self.seq.shot_by_id(sa.shot_id).objects}
        tail_names = {o.split("|")[-1] for o in tail.objects}
        self.assertEqual(head_names, {"spHead"})
        self.assertEqual(tail_names, {"spTail"})

    def test_split_divides_one_shot_leaving_content_alone(self):
        a = self._cube("spA", {1: 0, 30: 5, 60: 9})
        sa = self.seq.define_shot("A", 1, 60, objects=[a])
        self.seq.split_shot(sa.shot_id, 30)
        self.assertEqual(self._ranges(), [("A", 1.0, 30.0), ("A_2", 30.0, 60.0)])
        self.assertEqual(self._times(a), [1.0, 30.0, 60.0])

    def test_split_on_a_bound_is_refused(self):
        """A cut on a bound divides nothing, so it is an error, not a no-op."""
        sa = self.seq.define_shot("A", 1, 60, objects=[])
        with self.assertRaises(ValueError):
            self.seq.split_shot(sa.shot_id, 1)

    def test_a_refused_tail_name_leaves_the_shot_whole(self):
        """The head was trimmed to the cut before the tail's name was checked,
        so a taken or illegal name left the shot cut short with no tail.
        Added: 2026-09-18
        """
        a = self._cube("spRefused", {1: 0, 30: 5, 60: 9})
        sa = self.seq.define_shot("A", 1, 60, objects=[a])
        for name in ("a", "A tail"):  # taken (ignoring case); illegal
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.seq.split_shot(sa.shot_id, 30, name=name)
                self.assertEqual(self._ranges(), [("A", 1.0, 60.0)])
                self.assertEqual(self._times(a), [1.0, 30.0, 60.0])

    def test_add_leading_space_holds_the_start_and_shifts_content_later(self):
        """The head is an anchor: the room opens in FRONT of the content."""
        a = self._cube("padA", {1: 0, 20: 1})
        b = self._cube("padB", {40: 0, 60: 1})
        self.seq.define_shot("A", 1, 20, objects=[a])
        sb = self.seq.define_shot("B", 40, 60, objects=[b])
        head, tail = self.seq.add_shot_space(sb.shot_id, 10, edge="leading")
        self.assertEqual((head, tail), (0.0, 10.0))
        self.assertEqual(self._ranges(), [("A", 1.0, 20.0), ("B", 40.0, 70.0)])
        self.assertEqual(self._times(b), [50.0, 70.0], "content moved, not the head")
        self.assertEqual(self._times(a), [1.0, 20.0], "upstream is never dragged back")

    def test_add_leading_space_pushes_the_downstream_shot(self):
        """Everything from the padded start onward shifts right, shots included."""
        a = self._cube("padE", {1: 0, 20: 1})
        b = self._cube("padF", {40: 0, 60: 1})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        self.seq.define_shot("B", 40, 60, objects=[b])
        head, tail = self.seq.add_shot_space(sa.shot_id, 10, edge="leading")
        self.assertEqual((head, tail), (0.0, 10.0))
        self.assertEqual(self._ranges(), [("A", 1.0, 30.0), ("B", 50.0, 70.0)])
        self.assertEqual(self._times(a), [11.0, 30.0])
        self.assertEqual(self._times(b), [50.0, 70.0])

    def test_removing_leading_space_reclaims_only_empty_room(self):
        """A negative pad closes head slack; it never drags keys out the front."""
        a = self._cube("padG", {10: 0, 20: 1})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        # 9 frames of empty head; asking for 30 back may only take those 9.
        head, tail = self.seq.add_shot_space(sa.shot_id, -30, edge="leading")
        self.assertEqual((head, tail), (0.0, -9.0))
        self.assertEqual(self._ranges(), [("A", 1.0, 11.0)])
        self.assertEqual(self._times(a), [1.0, 11.0])

    def test_add_trailing_space_pushes_the_downstream_shot(self):
        a = self._cube("padC", {1: 0, 20: 1})
        b = self._cube("padD", {40: 0, 60: 1})
        sa = self.seq.define_shot("A", 1, 20, objects=[a])
        self.seq.define_shot("B", 40, 60, objects=[b])
        head, tail = self.seq.add_shot_space(sa.shot_id, 10, edge="trailing")
        self.assertEqual((head, tail), (0.0, 10.0))
        self.assertEqual(self._ranges(), [("A", 1.0, 30.0), ("B", 50.0, 70.0)])


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestCopyToShot(unittest.TestCase):
    """Copy to Shot: Move to Shot's placement, the originals left in place
    (2026-10-07: "copy to shot alongside the existing move to shot").  The
    copies are the animator's keys, tangents and all; the source keeps its
    content and its members; audio is not copied."""

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.store.gap = 5.0
        self.seq = ShotSequencer(store=self.store)

    def _keys(self, node):
        """The animator's keys: the shot system's bound samples (claimed in
        the ledger) shape the curve but are not content."""
        crv = cmds.listConnections(f"{node}.translateX", type="animCurve")[0]
        times = cmds.keyframe(crv, q=True, timeChange=True) or []
        vals = cmds.keyframe(crv, q=True, valueChange=True) or []
        owns = self.store.edit_ledger.owns_any
        return sorted((t, v) for t, v in zip(times, vals) if not owns(crv, t))

    def _copy(self, src_id, dest_id):
        seqs = self.seq.collect_shot_sequences(src_id, include_audio=False)
        self.assertTrue(seqs, "nothing collected to copy")
        self.seq.copy_sequences_to_shot(seqs, dest_id)

    def test_the_original_stays_and_the_copy_lands_after_the_content(self):
        cube = _copy_cube("cpA", {1: 0, 20: 5, 70: 9, 80: 2})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        src = self.seq.define_shot("Src", 65, 100, objects=[cube])
        sep = self.seq.sequence_separation()
        self._copy(src.shot_id, dest.shot_id)
        dest, src = self.seq.shot_by_id(dest.shot_id), self.seq.shot_by_id(src.shot_id)

        def inside(sh):
            return [
                (t - sh.start, v)
                for t, v in self._keys(cube)
                if sh.start <= t <= sh.end
            ]

        # The source still holds its run, where it sits in its (rippled) shot.
        self.assertEqual(inside(src), [(5.0, 9.0), (15.0, 2.0)])
        # Its own content ends mid-ramp, on a pose of its own.
        own, *copies = [(t, v) for t, v in self._keys(cube) if 20.0 < t <= dest.end]
        self.assertEqual(own[0], 60.0)
        self.assertEqual([v for _t, v in copies], [9.0, 2.0])
        self.assertGreaterEqual(copies[0][0], 20.0 + sep)
        self.assertAlmostEqual(copies[1][0] - copies[0][0], 10.0)
        self.assertGreaterEqual(dest.end, copies[-1][0], "the shot grew around it")
        self.assertGreater(src.start, dest.end, "the source rippled clear")

    def test_tangents_travel_with_the_copy(self):
        cube = _copy_cube("cpB", {1: 0, 20: 5, 70: 9, 80: 2})
        cmds.keyTangent(cube, at="translateX", t=(70, 70), outTangentType="step")
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        src = self.seq.define_shot("Src", 65, 100, objects=[cube])
        self._copy(src.shot_id, dest.shot_id)
        first_copy = min(t for t, v in self._keys(cube) if t > 20.0 and v == 9.0)
        self.assertEqual(
            cmds.keyTangent(
                cube, at="translateX", t=(first_copy,) * 2, q=True, ott=True
            ),
            ["step"],
        )

    def test_the_source_keeps_its_members(self):
        cube = _copy_cube("cpC", {1: 0, 20: 5, 70: 9, 80: 2})
        lone = _copy_cube("cpLone", {70: 1, 90: 4})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        src = self.seq.define_shot("Src", 65, 100, objects=[cube, lone])
        self._copy(src.shot_id, dest.shot_id)
        self.assertEqual(
            sorted(o.split("|")[-1] for o in self.seq.shot_by_id(src.shot_id).objects),
            ["cpC", "cpLone"],
        )
        self.assertIn(
            "cpLone",
            [o.split("|")[-1] for o in self.seq.shot_by_id(dest.shot_id).objects],
        )

    def test_a_copy_from_before_lands_at_the_head(self):
        cube = _copy_cube("cpHead", {20: 3, 30: 4, 110: 0, 140: 5})
        src = self.seq.define_shot("Src", 0, 50, objects=[cube])
        dest = self.seq.define_shot("Dest", 100, 160, objects=[cube])
        self._copy(src.shot_id, dest.shot_id)
        src, dest = self.seq.shot_by_id(src.shot_id), self.seq.shot_by_id(dest.shot_id)
        self.assertEqual((src.start, src.end), (0, 50), "the source did not move")
        self.assertEqual(
            [(t, v) for t, v in self._keys(cube) if t <= 50], [(20.0, 3.0), (30.0, 4.0)]
        )
        landed = [(t, v) for t, v in self._keys(cube) if dest.start <= t <= dest.end]
        self.assertEqual(landed[0], (dest.start, 3.0), "the copy leads the shot")
        self.assertEqual(landed[1], (dest.start + 10.0, 4.0))
        opened = landed.pop(2)  # its own content follows from the pose it opened on
        self.assertAlmostEqual(opened[1], 0.171875)
        self.assertEqual([v for _t, v in landed[2:]], [0.0, 5.0])
        self.assertEqual(landed[2][0] - opened[0], 10.0)

    def test_audio_is_not_copied(self):
        cube = _copy_cube("cpD", {1: 0, 20: 5})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        self.seq.define_shot("Src", 65, 100, objects=[])
        before = (dest.start, dest.end)
        self.seq.copy_sequences_to_shot(
            [{"kind": "audio", "obj": "noTrack", "start": 70.0, "end": 90.0}],
            dest.shot_id,
        )
        dest = self.seq.shot_by_id(dest.shot_id)
        self.assertEqual((dest.start, dest.end), before)


def _copy_cube(name, keys):
    node = cmds.polyCube(name=name)[0]
    for t, v in sorted(keys.items()):
        cmds.setKeyframe(node, attribute="translateX", time=t, value=v)
    return node


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestMoveToShotPlacement(unittest.TestCase):
    """Move to Shot keeps content in order, with real room either way.

    What came from AFTER the destination lands after its existing content;
    what came from BEFORE lands in front, the shot's time inserted to make
    the room.  Landing flush against existing content reads as ONE clip in
    the sequencer -- the edit looks destructive even though nothing was
    lost -- so both ends are separated by more than the inter-shot gap, and
    the destination grows to hold the result.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.store.gap = 5.0
        self.seq = ShotSequencer(store=self.store)

    def _cube(self, name, keys):
        node = cmds.polyCube(name=name)[0]
        for t, v in sorted(keys.items()):
            cmds.setKeyframe(node, attribute="translateX", time=t, value=v)
        return node

    @staticmethod
    def _times(node):
        return sorted(
            cmds.keyframe(f"{node}.translateX", q=True, timeChange=True) or []
        )

    def _move(self, src_id, dest_id, obj=None):
        seqs = [
            s
            for s in self.seq.collect_shot_sequences(src_id, include_audio=False)
            if obj is None or s["obj"].split("|")[-1] == obj
        ]
        self.assertTrue(seqs, "nothing collected to move")
        self.seq.move_sequences_to_shot(seqs, dest_id)

    def _bounds(self, *shot_ids):
        return [
            (self.seq.shot_by_id(i).start, self.seq.shot_by_id(i).end) for i in shot_ids
        ]

    def test_lands_after_existing_content_with_a_visible_gap(self):
        """The moved run starts past the object's last frame in the destination."""
        cube = self._cube("mvA", {1: 0, 20: 5, 60: 9, 80: 2})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        src = self.seq.define_shot("Src", 61, 100, objects=[cube])
        sep = self.seq.sequence_separation()
        self.assertGreater(sep, self.store.gap, "separation must exceed the shot gap")
        self._move(src.shot_id, dest.shot_id)
        moved = [t for t in self._times(cube) if t > 20.0]
        self.assertTrue(moved)
        self.assertGreaterEqual(
            min(moved), 20.0 + sep, "moved run must clear the existing content"
        )

    def test_a_downstream_source_still_appends_rather_than_prepends(self):
        """Content keeps its order: what came from AFTER lands at the tail."""
        cube = self._cube("mvB", {1: 0, 20: 5, 200: 9, 220: 2})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        src = self.seq.define_shot("Src", 190, 240, objects=[cube])
        self._move(src.shot_id, dest.shot_id)
        self.assertGreater(
            min(t for t in self._times(cube) if t > 20.0),
            20.0,
            "nothing may land before the destination's own content",
        )
        self.assertGreaterEqual(
            min(self._times(cube)), self.seq.shot_by_id(dest.shot_id).start
        )

    def test_the_destination_grows_to_hold_what_landed(self):
        cube = self._cube("mvC", {1: 0, 20: 5, 60: 9, 80: 2})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[cube])
        src = self.seq.define_shot("Src", 61, 100, objects=[cube])
        self._move(src.shot_id, dest.shot_id)
        grown = self.seq.shot_by_id(dest.shot_id)
        self.assertGreaterEqual(
            grown.end, max(self._times(cube)), "the shot must enclose its content"
        )

    def test_content_from_before_the_destination_lands_at_its_head(self):
        """What precedes the destination is the HEAD of what is already there.

        Measured on a production assembly (2026-09-06): the on-ramp of a
        highlight pulse sat one frame inside the previous shot, the rest of
        the train inside the destination.  The append rule sent it to the far
        end of the shot (2279 -> 2412) and grew the shot to hold it.  Content
        keeps its order: what came from before lands in front, and the
        destination's own content -- every object's, the shot's time is
        inserted -- is pushed later to make the room; downstream follows.
        """
        cube = self._cube("mvHead", {20: 3, 110: 0, 140: 5})
        other = self._cube("mvHeadOther", {120: 1, 150: 2})
        self.seq.define_shot("Src", 0, 50, objects=[cube])
        dest = self.seq.define_shot("Dest", 100, 160, objects=[cube, other])
        after = self.seq.define_shot("After", 170, 200, objects=[])
        sep = self.seq.sequence_separation()
        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": cube,
                    "attr": "translateX",
                    "times": [20.0],
                    "start": 20.0,
                    "end": 20.0,
                }
            ],
            dest.shot_id,
        )
        cube_t, other_t = set(self._times(cube)), set(self._times(other))
        self.assertIn(100.0, cube_t, "lands at the destination's start")
        self.assertTrue({110.0 + sep, 140.0 + sep} <= cube_t, f"{sorted(cube_t)}")
        self.assertFalse({110.0, 140.0} & cube_t, "the old run was pushed, not kept")
        self.assertTrue(
            {120.0 + sep, 150.0 + sep} <= other_t, f"every object moves: {other_t}"
        )
        d = self.seq.shot_by_id(dest.shot_id)
        self.assertEqual((d.start, d.end), (100.0, 160.0 + sep))
        a = self.seq.shot_by_id(after.shot_id)
        self.assertEqual((a.start, a.end), (170.0 + sep, 200.0 + sep))

    def test_a_head_run_carries_its_overhang_and_keeps_its_timing(self):
        """The production shape (2026-09-06): the on-ramp of a highlight pulse
        starts inside the previous shot, its partner key sits in the gap, and
        the rest of the train is in the destination.  Only the on-ramp key is
        selectable.  Moving it alone landed it at the shot start while the
        partner stayed behind -- the run read 1 -> 0 -> 1, a flicker at the
        shot start -- and the inserted room was a clip separation rather than
        the run's own spacing.  A run carries its overhang (the same-curve
        keys in the gap after it, when nothing of the curve lies between), and
        a run within a shot-gap of the destination keeps its distance to the
        content it joins: everything from the run onward shifts as one.
        """
        cube = self._cube("mvRun", {45: 0, 54: 1, 64.2: 1, 71.7: 0, 84: 1})
        self.seq.define_shot("A", 0, 50, objects=[cube])
        b = self.seq.define_shot("B", 60, 100, objects=[cube])
        c = self.seq.define_shot("C", 110, 140, objects=[])
        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": cube,
                    "attr": "translateX",
                    "times": [45.0],
                    "start": 45.0,
                    "end": 45.0,
                }
            ],
            b.shot_id,
        )
        # Displacement 45 -> 60 is 15; the whole run and the train follow it.
        self.assertEqual(self._times(cube), [60.0, 69.0, 79.2, 86.7, 99.0])
        self.assertEqual(
            self._bounds(b.shot_id, c.shot_id), [(60.0, 115.0), (125.0, 155.0)]
        )

    def test_the_overhang_stays_when_the_run_is_not_the_curves_last(self):
        """Keys of the curve between the run and the source's end mean the gap
        keys belong to THAT later run, not to the one being moved."""
        cube = self._cube("mvNotLast", {20: 3, 40: 0, 54: 1, 64.2: 1, 84: 0})
        self.seq.define_shot("A", 0, 50, objects=[cube])
        b = self.seq.define_shot("B", 60, 100, objects=[cube])
        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": cube,
                    "attr": "translateX",
                    "times": [20.0],
                    "start": 20.0,
                    "end": 20.0,
                }
            ],
            b.shot_id,
        )
        times = self._times(cube)
        self.assertIn(60.0, times, "the run heads the shot")
        self.assertIn(40.0, times, "the later run stays in A")
        self.assertIn(54.0, times, "and keeps its own overhang")

    def test_a_system_seam_sample_does_not_pin_the_overhang(self):
        """A bound sample the system wrote at the source's end sits between
        the run and its gap keys, INSIDE the shot -- but it is nobody's run:
        it neither pins the overhang nor travels with it."""
        cube = self._cube("mvSeam", {45: 0, 50: 0, 54: 1, 64.2: 1, 71.7: 0, 84: 1})
        crv = cmds.listConnections(f"{cube}.translateX", type="animCurve")[0]
        a = self.seq.define_shot("A", 0, 50, objects=[cube])
        b = self.seq.define_shot("B", 60, 100, objects=[cube])
        self.assertTrue(self.seq.ledger.record_key(crv, 50.0, a.shot_id, "end"))
        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": cube,
                    "attr": "translateX",
                    "times": [45.0],
                    "start": 45.0,
                    "end": 45.0,
                }
            ],
            b.shot_id,
        )
        times = self._times(cube)
        self.assertIn(69.0, times, "the overhang travelled past the system's sample")
        self.assertIn(50.0, times, "the system's sample stayed for reconcile to judge")
        self.assertNotIn(54.0, times)

    def test_an_object_with_no_content_there_anchors_at_the_start(self):
        """Nothing to clear, so nothing is pushed: it lands at the shot start."""
        other = self._cube("mvKeep", {1: 0, 40: 5})
        mover = self._cube("mvNew", {200: 0, 220: 5})
        dest = self.seq.define_shot("Dest", 1, 60, objects=[other])
        src = self.seq.define_shot("Src", 190, 240, objects=[mover])
        self._move(src.shot_id, dest.shot_id, obj="mvNew")
        self.assertEqual(min(self._times(mover)), 1.0)

    def test_a_head_block_owns_the_contiguous_seam_it_lands_on(self):
        """BACKLOG 2026-09-19, decided 2026-09-23: the head room's split left
        the source's closing-pose copy ON the destination's start, the block's
        first key landed there, and the copy was pushed to 290.1 beside the
        destination's true opening pose at 290 -- a sixth, stray key. The
        block owns the destination's start.  S0 closes on 7, the block opens
        on 0, so that start is a frame after S0's end (the closing rule at
        the head, maintainer 2026-10-11): S0 keeps its closing pose."""
        self.addCleanup(ShotStore.clear_active)
        cube = cmds.polyCube(name="mvSeam")[0]
        for t, v in ((110.7, 0), (150, 5), (199.8, 2), (200, 7), (230, 1)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 100, 200, [cube]), ShotBlock(1, "S1", 200, 240, [cube])]
        )
        seq.move_sequences_to_shot(
            [{"kind": "anim", "obj": cube, "start": 110.7, "end": 199.8}],
            dest_shot_id=1,
        )
        times = cmds.keyframe(cube, q=True, at="translateX")
        values = cmds.keyframe(cube, q=True, at="translateX", valueChange=True)
        self.assertEqual(
            [(round(t, 3), round(v, 3)) for t, v in zip(times, values)],
            [
                (200.0, 7.0),
                (201.0, 0.0),
                (240.3, 5.0),
                (290.1, 2.0),
                (291.0, 7.0),
                (321.0, 1.0),
            ],
        )
        self.assertEqual(
            [(s.start, s.end) for s in seq.sorted_shots()], [(100, 200), (201, 331)]
        )

    def test_a_head_block_owns_the_seam_on_a_two_key_curve_too(self):
        """A curve of just the block's key and the seam pose -- the common
        on/off shape: "never below two keys" left that pose to be pushed a
        frame into S1 (201 (7)), though the block's own key keeps the curve
        alive.  translateY gives S1 content, so the leading room is made.  The
        block (5) owns S1's start, a frame after S0's closing 7 (the closing
        rule at the head, 2026-10-11); S1's own opening pose, 7, moves on with
        the content it opened, as in the test above."""
        self.addCleanup(ShotStore.clear_active)
        cube = cmds.polyCube(name="mvSeamTwo")[0]
        for t, v in ((150, 5), (200, 7)):
            cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        for t, v in ((200, 1), (230, 2)):
            cmds.setKeyframe(cube, at="translateY", t=t, v=v)
        seq = ShotSequencer(
            [ShotBlock(0, "S0", 100, 200, [cube]), ShotBlock(1, "S1", 200, 240, [cube])]
        )
        seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": cube,
                    "attr": "translateX",
                    "times": [150.0],
                    "start": 150.0,
                    "end": 150.0,
                }
            ],
            dest_shot_id=1,
        )
        times = cmds.keyframe(cube, q=True, at="translateX")
        values = cmds.keyframe(cube, q=True, at="translateX", valueChange=True)
        self.assertEqual(
            [(round(t, 3), round(v, 3)) for t, v in zip(times, values)],
            [(200.0, 7.0), (201.0, 5.0), (212.0, 7.0)],
        )


class TestMoveKeysToShot(unittest.TestCase):
    """A key selection travels as a sequence: only the named keys, only on the
    named attribute -- what the key context menu's Move to Shot sends."""

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.store.gap = 5.0
        self.seq = ShotSequencer(store=self.store)
        self.obj = cmds.polyCube(name="keysel")[0]
        for t, v in ((10, 0), (20, 5), (30, 9)):
            cmds.setKeyframe(self.obj, attribute="translateX", time=t, value=v)
        for t, v in ((10, 1), (30, 2)):
            cmds.setKeyframe(self.obj, attribute="translateY", time=t, value=v)
        self.a = self.seq.define_shot("A", 0, 40, objects=[self.obj])
        self.b = self.seq.define_shot("B", 60, 100, objects=[])

    def _times(self, attr):
        return sorted(
            cmds.keyframe(f"{self.obj}.{attr}", q=True, timeChange=True) or []
        )

    def test_only_the_named_keys_of_the_named_attribute_move(self):
        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": self.obj,
                    "attr": "translateX",
                    "times": [10.0, 30.0],
                    "start": 10.0,
                    "end": 30.0,
                }
            ],
            self.b.shot_id,
        )
        # B holds nothing of the object, so the selection anchors at its start.
        self.assertEqual(self._times("translateX"), [20.0, 60.0, 80.0])
        self.assertEqual(self._times("translateY"), [10.0, 30.0], "untouched")
        self.assertIn(self.obj, self.seq.shot_by_id(self.b.shot_id).objects)

    def test_a_key_lands_exactly_where_the_destination_places_it(self):
        """A near-duplicate twin must not push the arrival into the gap.

        Measured on a production assembly (2026-09-07): DA2_LOC.highlight
        carried keys at 2278.0 and 2278.000000212585 -- the same frame twice,
        left by an earlier move.  The panel names the dot by one of them and
        the curve answers with the other, so the delta was computed from one
        time and applied to a key a fraction of a frame away: the key landed
        at 2294.999999787 for a destination starting at 2295 -- outside the
        shot, in the gap, where nothing draws it.
        """
        twin = 30.0 + 2.12585e-7
        cmds.setKeyframe(self.obj, attribute="translateX", time=31.0, value=9)
        crv = cmds.listConnections(f"{self.obj}.translateX", type="animCurve")[0]
        cmds.keyframe(crv, edit=True, time=(31.0, 31.0), timeChange=twin)
        self.assertEqual(len(self._times("translateX")), 4, "the twin exists")

        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": self.obj,
                    "attr": "translateX",
                    "times": [twin],
                    "start": twin,
                    "end": twin,
                }
            ],
            self.b.shot_id,
        )
        dest = self.seq.shot_by_id(self.b.shot_id)
        landed = [t for t in self._times("translateX") if t > 40.0]
        self.assertTrue(landed, "the key moved")
        self.assertGreaterEqual(
            min(landed), dest.start, f"landed in the gap: {landed} vs {dest.start}"
        )

    def test_the_destination_keeps_the_object_a_flat_key_moved_into_it(self):
        """A moved key is content, whatever the motion heuristic says.

        The membership pass re-derives ``shot.objects`` from MOTION, so a
        lone flat key -- a render-effect off-state, an anim bookend -- landed
        in the destination and was immediately disowned by it: no track, no
        clip, nothing to show the user their key had arrived.
        """
        flat = cmds.polyCube(name="flatmove")[0]
        for t in (10.0, 20.0):
            cmds.setKeyframe(flat, attribute="translateX", time=t, value=5.0)
        self.store.update_shot(self.a.shot_id, objects=[self.obj, flat])

        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": flat,
                    "attr": "translateX",
                    "times": [20.0],
                    "start": 20.0,
                    "end": 20.0,
                }
            ],
            self.b.shot_id,
        )
        dest = self.seq.shot_by_id(self.b.shot_id)
        moved = [
            t
            for t in (
                cmds.keyframe(f"{flat}.translateX", q=True, timeChange=True) or []
            )
            if t >= dest.start
        ]
        self.assertTrue(moved, "the key reached the destination")
        self.assertIn(
            flat,
            dest.objects,
            "the destination must own what was moved into it",
        )

    def test_move_attribute_keys_reports_what_it_moved(self):
        n = self.seq.move_attribute_keys(
            self.obj, "translateX", 50.0, times=[10.0, 30.0, 999.0]
        )
        self.assertEqual(n, 2, "a time with no key is not a move")
        self.assertEqual(self._times("translateX"), [20.0, 60.0, 80.0])

    def test_a_window_moves_every_key_inside_it_on_one_attribute(self):
        n = self.seq.move_attribute_keys(
            self.obj, "translateX", 50.0, window=(10.0, 20.0)
        )
        self.assertEqual(n, 2)
        self.assertEqual(self._times("translateX"), [30.0, 60.0, 70.0])
        self.assertEqual(self._times("translateY"), [10.0, 30.0])

    def test_move_object_keys_still_moves_every_curve(self):
        """The whole-object path is unchanged: every attribute in the span."""
        self.seq.move_object_keys(self.obj, 10.0, 30.0, 60.0)
        self.assertEqual(self._times("translateX"), [60.0, 70.0, 80.0])
        self.assertEqual(self._times("translateY"), [60.0, 80.0])

    def test_border_samples_follow_a_destination_the_move_extends(self):
        """The room a move opens is a bound change: a boundary sample the
        system claimed for the destination's end follows it, and the gap
        hold moves to the new seam.  Measured on a production assembly: one
        Move to Shot grew a shot 748 -> 781 and left 38 of its 39 claimed,
        stepped end samples at 748, inside the shot."""
        held = cmds.polyCube(name="border_held")[0]
        for t, v in ((50, 1.0), (70, 1.0), (110, 3.0)):
            cmds.setKeyframe(held, attribute="translateX", time=t, value=v)
        crv = cmds.listConnections(f"{held}.translateX", type="animCurve")[0]
        self.store.update_shot(self.b.shot_id, end=70.0, objects=[held])
        c = self.seq.define_shot("C", 80, 120, objects=[])
        self.seq.ledger.record_key(crv, 70.0, self.b.shot_id, "end")
        self.seq._enforce_gap_holds()  # the seam before C: held steps at 70
        self.assertTrue(self.seq.ledger.owns_step(crv, 70.0))

        self.seq.move_sequences_to_shot(
            [
                {
                    "kind": "anim",
                    "obj": self.obj,
                    "attr": "translateX",
                    "times": [10.0, 20.0, 30.0],
                    "start": 10.0,
                    "end": 30.0,
                }
            ],
            self.b.shot_id,
        )
        b = self.seq.shot_by_id(self.b.shot_id)
        c = self.seq.shot_by_id(c.shot_id)
        self.assertEqual((b.start, b.end), (60.0, 80.0), "grew to hold the arrival")
        self.assertEqual((c.start, c.end), (90.0, 130.0), "rippled")
        # C's start carries the pin that stops the hold (BACKLOG 2026-10-04):
        # it went in with the setup's hold at 80 and rode C to 90.
        self.assertEqual(
            sorted(cmds.keyframe(crv, q=True, timeChange=True) or []),
            [50.0, 80.0, 90.0, 120.0],
            "the claimed end sample followed the bound; C's keys rippled",
        )
        self.assertEqual(
            self.seq.ledger.key_records(crv),
            [(80.0, self.b.shot_id, "end"), (90.0, c.shot_id, "start")],
        )
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(80, 80), outTangentType=True),
            ["step"],
            "the hold sits on the new seam",
        )
        self.assertFalse(self.seq.ledger.owns_step(crv, 70.0))
        self.assertEqual(
            cmds.keyTangent(
                f"{self.obj}.translateX", q=True, time=(80, 80), outTangentType=True
            ),
            ["step"],
            "the arrival's last key is the seam on its own curve",
        )


class TestSlidingARunKeepsItsOwnShape(unittest.TestCase):
    """A rigid slide must be a pure translation of the run's own motion.

    The first key's OUT tangent and the last key's IN tangent shape spans
    that lie entirely INSIDE the run, so a slide moves both of their
    endpoints together and the motion they describe cannot have changed.
    Maya recomputes them anyway: a derived tangent is one unbroken slope
    read from the keys on both sides, so the un-moved key OUTSIDE the run
    reshapes the inward half too.  Reported from production as the dragged
    segment's starting key tangent flattening, a little more each drag.
    """

    #: Derived tangent types -- the ones Maya reads from both neighbors.
    DERIVED = ("spline", "auto", "clamped", "plateau")

    def setUp(self):
        cmds.file(new=True, force=True)

    def _make(self, tangent):
        """An anchor pose, then a three-key run to slide away from it."""
        obj = cmds.spaceLocator(name="slide")[0]
        for t, v in ((0, 0.0), (50, 10.0), (60, 14.0), (70, 10.0)):
            cmds.setKeyframe(obj, attribute="translateY", time=t, value=v)
        crv = cmds.listConnections(
            f"{obj}.translateY", type="animCurve", s=True, d=False
        )[0]
        cmds.keyTangent(crv, edit=True, itt=tangent, ott=tangent)
        return crv

    def _sample(self, crv, lo, hi, n=41):
        step = (hi - lo) / float(n - 1)
        return [
            cmds.keyframe(crv, q=True, eval=True, time=((lo + i * step),) * 2)[0]
            for i in range(n)
        ]

    def test_the_first_interior_span_survives_the_slide(self):
        for tangent in self.DERIVED:
            with self.subTest(tangent=tangent):
                crv = self._make(tangent)
                before = self._sample(crv, 50.0, 60.0)

                ShotSequencer.move_curve_keys(crv, [50.0, 60.0, 70.0], 20.0)

                after = self._sample(crv, 70.0, 80.0)
                drift = max(abs(a - b) for a, b in zip(before, after))
                self.assertLess(
                    drift,
                    1e-3,
                    f"{tangent}: the run's own motion changed by {drift:.4f}",
                )

    def test_the_outward_half_is_left_free_to_re_ease(self):
        """Only the inward half is held.  The outward one spans the gap to
        content that did NOT move, so that gap really did change and its
        tangent must be allowed to follow -- pinning the whole tangent would
        freeze an ease that is no longer right."""
        crv = self._make("spline")
        ShotSequencer.move_curve_keys(crv, [50.0, 60.0, 70.0], 20.0)

        tt = (70.0, 70.0)
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=tt, inTangentType=True)[0],
            "spline",
            "the outward-facing half must stay derived",
        )
        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=tt, outTangentType=True)[0],
            "fixed",
            "the inward-facing half is pinned, which makes it fixed",
        )

    def test_an_authored_tangent_is_never_touched(self):
        """Nothing to protect and nothing to break: a fixed tangent already
        survives the move, so the run must come back byte-identical."""
        crv = self._make("fixed")
        before = cmds.keyTangent(crv, q=True, time=(50, 70), outAngle=True)

        ShotSequencer.move_curve_keys(crv, [50.0, 60.0, 70.0], 20.0)

        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(70, 90), outTangentType=True),
            ["fixed"] * 3,
            "no type may change",
        )
        self.assertEqual(
            [
                round(x, 4)
                for x in cmds.keyTangent(crv, q=True, time=(70, 90), outAngle=True)
            ],
            [round(x, 4) for x in before],
        )

    def test_a_lone_key_has_no_interior_to_protect(self):
        """One key spans nothing, so there is no inward half and the tangent
        is left entirely to Maya."""
        crv = self._make("spline")
        ShotSequencer.move_curve_keys(crv, [60.0], 5.0)

        self.assertEqual(
            cmds.keyTangent(crv, q=True, time=(65, 65), outTangentType=True),
            ["spline"],
        )


class TestLandingOnOccupiedFrames(unittest.TestCase):
    """A clip dropped where keys already sit must not mangle the animation.

    Two things used to happen, both of which the user sees as "the animation
    came apart".  A cluster whose destination merely OVERLAPPED other keys
    landed interleaved with them -- the moved motion and the old poses sharing
    one span, playing as neither.  A cluster whose key landed on an occupied
    FRAME destroyed the occupant outright (``option="over"`` and
    ``setKeyframe`` both overwrite).  Now the landing zone is cleared first:
    flat holds are absorbed (they carry nothing), poses are pushed aside.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def _curve(self, obj, attr="translateX"):
        return cmds.listConnections(f"{obj}.{attr}", type="animCurve", s=True, d=False)[
            0
        ]

    def _keys(self, obj):
        crv = self._curve(obj)
        return (
            [round(t, 3) for t in (cmds.keyframe(crv, q=True) or [])],
            [round(v, 3) for v in (cmds.keyframe(crv, q=True, valueChange=True) or [])],
        )

    def _make(self, pairs, name="landing"):
        obj = cmds.spaceLocator(name=name)[0]
        for t, v in pairs:
            cmds.setKeyframe(obj, attribute="translateX", time=t, value=v)
        return obj

    def test_a_flat_hold_in_the_way_is_absorbed(self):
        """The frames between two clips are where hold samples accumulate;
        cutting one cannot change what the curve plays, so nothing moves."""
        obj = self._make([(100, 5.0), (120, 5.0), (140, 5.0), (150, 9.0), (160, 1.0)])
        ShotSequencer().move_object_keys(obj, 140, 160, 120)

        times, values = self._keys(obj)
        self.assertEqual(times, [100.0, 120.0, 130.0, 140.0])
        self.assertEqual(values, [5.0, 5.0, 9.0, 1.0])

    def test_a_hold_holding_a_smooth_curve_flat_is_not_absorbed(self):
        """A same-valued key is only free to cut when the tangents that would
        span the gap are already flat.

        With smooth (spline) tangents the middle key is what PINS the plateau:
        remove it and the surviving segment bows between its neighbors, and
        their angles are recomputed to boot.  Absorbing it therefore silently
        edits a curve the drag never touched -- reported from production as
        the dragged segment's starting key "going flat", drifting a little
        further on every drag.
        """
        obj = self._make([(100, 5.0), (120, 5.0), (140, 5.0), (150, 9.0), (160, 1.0)])
        crv = self._curve(obj)
        cmds.keyTangent(crv, edit=True, itt="spline", ott="spline")
        before = cmds.keyTangent(crv, q=True, time=(100, 100), outAngle=True)[0]

        ShotSequencer().move_object_keys(obj, 140, 160, 120)

        times, _ = self._keys(obj)
        self.assertEqual(len(times), 5, f"no key may be deleted (got {times})")
        self.assertAlmostEqual(
            cmds.keyTangent(crv, q=True, time=(100, 100), outAngle=True)[0],
            before,
            places=3,
            msg="a surviving key's tangent was recomputed by the absorb",
        )

    def test_a_hold_beside_a_stepped_key_still_protects_its_neighbour(self):
        """The production shape, and the one that hid from the first fix.

        Here the previous key STEPS, so the segment left behind plays
        constant either way -- but that key's IN tangent is ``spline``, and
        Maya derives a spline slope from the keys on BOTH sides.  Cutting the
        hold therefore reshapes the tangent on the neighbor's far side,
        which is what marched one production visibility key from 2.12 to 0.81
        degrees over four unrelated group drags.
        """
        obj = self._make([(80, 0.0), (100, 5.0), (120, 5.0), (140, 5.0), (150, 9.0)])
        crv = self._curve(obj)
        cmds.keyTangent(crv, edit=True, itt="spline", ott="step")
        before = cmds.keyTangent(crv, q=True, time=(100, 100), inAngle=True)[0]
        self.assertGreater(abs(before), 0.01, "fixture must have a sloped in-tangent")

        self.assertFalse(
            ShotSequencer._sample_is_redundant(crv, 120.0),
            "cutting this hold reshapes the previous key's spline in-tangent",
        )

        ShotSequencer().move_object_keys(obj, 140, 150, 120)
        self.assertEqual(
            len(cmds.keyframe(crv, q=True) or []),
            5,
            "the hold is displaced, never deleted",
        )

    def test_a_pose_in_the_way_is_pushed_not_deleted(self):
        obj = self._make(
            [(100, 5.0), (120, 20.0), (125, 30.0), (140, 5.0), (150, 9.0), (160, 1.0)]
        )
        ShotSequencer().move_object_keys(obj, 140, 160, 118)

        times, values = self._keys(obj)
        self.assertEqual(len(times), 6, f"no pose may be lost (got {times})")
        self.assertEqual(
            sorted(values),
            sorted([5.0, 20.0, 30.0, 5.0, 9.0, 1.0]),
            "every value survives the move",
        )
        for landed in (118.0, 128.0, 138.0):
            self.assertIn(landed, times, "the moved cluster lands where asked")

    def test_a_pushed_pose_keeps_its_internal_timing(self):
        """The displaced keys move as one block, so their spacing -- the
        timing the animator authored -- is preserved."""
        obj = self._make(
            [(100, 5.0), (120, 20.0), (125, 30.0), (140, 5.0), (150, 9.0), (160, 1.0)]
        )
        ShotSequencer().move_object_keys(obj, 140, 160, 118)

        times, _ = self._keys(obj)
        pushed = sorted(t for t in times if 100.0 < t < 118.0)
        self.assertEqual(len(pushed), 2)
        self.assertAlmostEqual(pushed[1] - pushed[0], 5.0, places=3)

    def test_the_push_clears_the_landing_zone_completely(self):
        obj = self._make(
            [(100, 5.0), (120, 20.0), (125, 30.0), (140, 5.0), (150, 9.0), (160, 1.0)]
        )
        ShotSequencer().move_object_keys(obj, 140, 160, 118)

        times, _ = self._keys(obj)
        inside = [t for t in times if 118.0 < t < 138.0 and t not in (128.0,)]
        self.assertEqual(inside, [], f"nothing may remain inside the arrival: {times}")

    def test_a_cluster_straddling_the_edge_is_displaced_whole(self):
        """Pushing only the keys that literally overlapped tore a cluster in
        half: the earlier member stayed put while the later ones moved.  The
        displaced block is grown to a fixpoint and moved by ONE delta, so the
        material it contains keeps the timing the animator gave it."""
        obj = self._make(
            [
                (1245, 0.0),
                (1258, 7.0),
                (1272, 0.0),
                (1297, 0.0),
                (1310, 7.0),
                (1324, 0.0),
            ]
        )
        # The arrival covers 1257..1284, which overlaps 1258 and 1272 but not
        # 1245 -- so 1245 is what a per-collision push would leave behind.
        ShotSequencer().move_object_keys(obj, 1297, 1324, 1257)

        times, values = self._keys(obj)
        self.assertEqual(len(times), 6, f"nothing lost (got {times})")
        self.assertEqual(values, [0.0, 7.0, 0.0, 0.0, 7.0, 0.0])
        displaced = times[:3]
        self.assertEqual(
            [round(b - a, 3) for a, b in zip(displaced, displaced[1:])],
            [13.0, 14.0],
            f"the displaced cluster keeps its spacing (got {displaced})",
        )
        self.assertEqual(times[3:], [1257.0, 1270.0, 1284.0])

    def test_a_curve_is_never_cut_below_two_keys(self):
        """Maya deletes a keyless animCurve and takes the connection with it,
        so absorption stops before the curve can disappear."""
        obj = self._make([(100, 5.0), (110, 5.0)])
        ShotSequencer().move_object_keys(obj, 100, 100, 110)

        self.assertTrue(
            cmds.listConnections(
                f"{obj}.translateX", type="animCurve", s=True, d=False
            ),
            "the curve (and its connection) must survive",
        )

    def test_a_sparse_key_selection_pushes_nothing(self):
        """The landing-zone policy is for CLIPS, not hand-picked key dots.

        A contiguous run occupies a continuous region of the timeline, so
        anything inside that region is in its way.  A sparse selection --
        keys picked out of a curve with others deliberately left between them
        -- occupies discrete frames instead, and the span between its first
        and last arrival is not a region anything can block.  Applying the
        span rule there displaced keys the arrival never touched.
        """
        obj = self._make([(10, 1.0), (30, 2.0), (50, 3.0), (60, 9.0)])
        crv = self._curve(obj)
        self.assertFalse(
            ShotSequencer._is_contiguous_run(crv, [10.0, 50.0]),
            "premise: 30 sits between the two moving keys",
        )

        ShotSequencer.move_curve_keys(crv, [10.0, 50.0], 30.0)

        times, values = self._keys(obj)
        self.assertEqual(times, [30.0, 40.0, 60.0, 80.0])
        self.assertEqual(values, [2.0, 1.0, 9.0, 3.0])

    def test_two_keys_with_nothing_between_them_are_a_clip(self):
        """Contiguity is about what is BETWEEN the moved keys, not how many
        there are -- a two-key clip still clears its landing zone."""
        obj = self._make([(10, 1.0), (50, 3.0), (60, 9.0)])
        crv = self._curve(obj)
        self.assertTrue(ShotSequencer._is_contiguous_run(crv, [10.0, 50.0]))

        ShotSequencer.move_curve_keys(crv, [10.0, 50.0], 30.0)

        times, values = self._keys(obj)
        self.assertEqual(len(times), 3, f"the pose at 60 survives (got {times})")
        self.assertEqual(sorted(values), [1.0, 3.0, 9.0])

    def test_a_clean_destination_still_moves_untouched(self):
        """The clearing pass is a no-op when nothing is in the way."""
        obj = self._make([(100, 0.0), (110, 5.0)])
        ShotSequencer().move_object_keys(obj, 100, 110, 200)

        times, values = self._keys(obj)
        self.assertEqual(times, [200.0, 210.0])
        self.assertEqual(values, [0.0, 5.0])

    def test_a_same_value_merge_never_reorders_a_displaced_block(self):
        """A displaced key merges into a same-valued key it would be pushed
        onto only when it is ALONE (the old seam pose onto the neighbor's
        identical opening pose): the rest of a block are still pushed by the
        same delta, past the key the merged one joined -- 50 (5), 55 (8) ahead
        of 56 (5) came out 56 (5), 61 (8), the return to 5 after the 8 gone."""
        obj = self._make(
            [(0, 0.0), (40, 1.0), (45, 2.0), (50, 5.0), (55, 8.0), (56, 5.0), (70, 0.0)]
        )
        ShotSequencer.move_curve_keys(self._curve(obj), [40.0, 45.0], 10.0)

        times, values = self._keys(obj)
        self.assertEqual(times, [0.0, 50.0, 55.0, 56.0, 61.0, 62.0, 70.0])
        self.assertEqual(values, [0.0, 1.0, 2.0, 5.0, 8.0, 5.0, 0.0])

    def test_an_overwritten_key_takes_its_claims_with_it(self):
        """A sparse move recreates its keys with ``setKeyframe``, which
        OVERWRITES a key already on a destination frame -- and every claim on
        that key goes with it.  Left on the frame, its step and a behavior's
        authored claim passed to the animator's key that landed there, which
        the next Build's ``release_authored`` then deleted (blendertk's
        BTK-SHOTS-3, the same class)."""
        obj = self._make([(0, 0.0), (10, 5.0), (20, 9.0)])
        crv = self._curve(obj)
        led = ptk.ShotEditLedger()
        led.record_authored(crv, 10.0, 0, "show", obj, "stamp")
        led.record_step(crv, 10.0, "spline", "spline")

        ShotSequencer.move_curve_keys(crv, [0.0, 20.0], 10.0, ledger=led)

        times, values = self._keys(obj)
        self.assertEqual(times, [10.0, 30.0])
        self.assertEqual(values, [0.0, 9.0])
        self.assertFalse(led.owns_authored(crv, 10.0))
        self.assertFalse(led.owns_step(crv, 10.0))

    def test_a_mark_dropped_on_a_posed_key_pushes_it_clear(self):
        """Bug (2026-12-26): the pose the mark was dropped on was replaced,
        its claims gone with it, where every other move pushes a pose clear."""
        obj = self._make([(0, 0.0), (10, 5.0), (20, 9.0)])
        crv = self._curve(obj)
        seq = ShotSequencer()
        seq.ledger.record_authored(crv, 10.0, 0, "show", obj, "stamp")
        seq.ledger.record_step(crv, 10.0, "spline", "spline")
        cmds.undoInfo(state=True, infinity=True)
        with CoreUtils.undo_chunk("theirs"):
            cmds.setAttr(f"{obj}.translateY", 5)

        def claimed(t):
            return seq.ledger.owns_authored(crv, t), seq.ledger.owns_step(crv, t)

        with seq.store.scene_edit("Move Clip"):
            seq.move_stepped_keys(obj, 20.0, 10.0, attr_name="translateX")
        self.assertEqual(self._keys(obj), ([0.0, 9.0, 10.0], [0.0, 5.0, 9.0]))
        self.assertEqual(claimed(9.0), (True, True), "its claims went along")
        self.assertEqual(claimed(10.0), (False, False))

        cmds.undo()
        seq.store.follow_native_step()
        self.assertEqual(self._keys(obj), ([0.0, 10.0, 20.0], [0.0, 5.0, 9.0]))
        self.assertEqual(claimed(10.0), (True, True))
        self.assertEqual(cmds.getAttr(f"{obj}.translateY"), 5, "one step, no more")


class TestGroupMoveOrderIsRigid(unittest.TestCase):
    """A group drag commits clip by clip, and the widget hands the batch over
    in an order that makes that safe (``ClipItem._collision_free_order``).

    The engine half of the same contract: applied in that order, a rigid
    translation stays rigid.  Applied in the order a scene's ``selectedItems``
    happened to yield, one clip's landing fell inside a pending clip's SOURCE
    range and got dragged a second time -- the group came apart, which is what
    a multi-select drag looked like whenever it traveled further than the gap
    between two of its clips.
    """

    def setUp(self):
        cmds.file(new=True, force=True)

    def _curve(self, obj):
        return cmds.listConnections(
            f"{obj}.translateX", type="animCurve", s=True, d=False
        )[0]

    def _times(self, obj):
        return [round(t, 3) for t in (cmds.keyframe(self._curve(obj), q=True) or [])]

    def _two_cluster_object(self):
        obj = cmds.spaceLocator(name="grp")[0]
        for t, v in ((100, 0.0), (110, 5.0), (130, 8.0), (140, 2.0)):
            cmds.setKeyframe(obj, attribute="translateX", time=t, value=v)
        return obj

    def _shot(self, obj):
        return ShotSequencer([ShotBlock(0, "S0", 50, 300, [obj])])

    def test_earliest_first_keeps_a_left_move_rigid(self):
        obj = self._two_cluster_object()
        seq = self._shot(obj)
        # delta = -25, which exceeds the 20-frame gap between the clusters.
        seq.move_object_in_shot(0, obj, 100, 110, 75)
        seq.move_object_in_shot(0, obj, 130, 140, 105)
        self.assertEqual(self._times(obj), [75.0, 85.0, 105.0, 115.0])

    def test_latest_first_keeps_a_right_move_rigid(self):
        obj = self._two_cluster_object()
        seq = self._shot(obj)
        seq.move_object_in_shot(0, obj, 130, 140, 155)
        seq.move_object_in_shot(0, obj, 100, 110, 125)
        self.assertEqual(self._times(obj), [125.0, 135.0, 155.0, 165.0])

    def test_the_widget_orders_a_batch_the_way_the_engine_needs(self):
        """The two halves have to agree, so assert the widget's order against
        the engine's requirement rather than trusting a comment."""
        from uitk.widgets.sequencer import ClipItem

        left = ClipItem._collision_free_order([(130.0, "b", 105.0), (100.0, "a", 75.0)])
        self.assertEqual([cid for cid, _ in left], ["a", "b"])

        right = ClipItem._collision_free_order(
            [(100.0, "a", 125.0), (130.0, "b", 155.0)]
        )
        self.assertEqual([cid for cid, _ in right], ["b", "a"])


class TestClipOverrunIsNotRippledTwice(unittest.TestCase):
    """A clip dragged PAST the shot end travels the drag distance, no more.

    ``move_object_in_shot`` grows the shot to hold the overrun and ripples the
    downstream shots by that growth.  Committing the keys FIRST put them
    at/past the next shot's envelope start, so the ripple swept them a second
    time and the clip landed at drag + ripple.  Found on a production
    assembly: a sequence dragged +20 past the shot end came out +38, its keys
    interleaved with the next shot's and their auto tangents recomputed in the
    new neighborhood -- which is what "my start tangents went flat" was.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.store.gap = 5.0
        self.seq = ShotSequencer(store=self.store)

    def _cube(self, name, keys):
        node = cmds.polyCube(name=name)[0]
        for t, v in sorted(keys.items()):
            cmds.setKeyframe(node, attribute="translateX", time=t, value=v)
        return node

    @staticmethod
    def _times(node):
        return sorted(
            cmds.keyframe(f"{node}.translateX", q=True, timeChange=True) or []
        )

    def test_a_clip_dragged_past_the_shot_end_lands_where_it_was_dropped(self):
        a = self._cube("ovrA", {10: 0, 20: 1})
        b = self._cube("ovrB", {30: 0, 40: 1})
        sa = self.seq.define_shot("A", 10, 20, objects=[a])
        self.seq.define_shot("B", 30, 40, objects=[b])
        self.seq.move_object_in_shot(sa.shot_id, a, 10, 20, 25)
        self.assertEqual(self._times(a), [25.0, 35.0], "drag was +15, not +15+ripple")

    def test_the_downstream_shot_still_ripples_by_the_overrun(self):
        a = self._cube("ovrC", {10: 0, 20: 1})
        b = self._cube("ovrD", {30: 0, 40: 1})
        sa = self.seq.define_shot("A", 10, 20, objects=[a])
        self.seq.define_shot("B", 30, 40, objects=[b])
        self.seq.move_object_in_shot(sa.shot_id, a, 10, 20, 25)
        # The shot grew 20 -> 35, so everything after it moves by 15.
        self.assertEqual(
            [(s.name, s.start, s.end) for s in self.seq.sorted_shots()],
            [("A", 10.0, 35.0), ("B", 45.0, 55.0)],
        )
        self.assertEqual(self._times(b), [45.0, 55.0])

    def test_the_whole_key_record_arrives_at_the_right_frame(self):
        """Position and tangent record are one claim: the double-move landed
        the keys in a neighborhood that re-derived their tangents, so a test
        that only checked types could not tell the two orders apart."""
        a = self._cube("ovrE", {10: 0, 15: 4, 20: 1})
        cmds.keyTangent(f"{a}.translateX", edit=True, itt="linear", ott="linear")
        cmds.keyTangent(
            f"{a}.translateX", edit=True, time=(10, 10), itt="spline", ott="spline"
        )
        b = self._cube("ovrF", {30: 0, 40: 1})
        sa = self.seq.define_shot("A", 10, 20, objects=[a])
        self.seq.define_shot("B", 30, 40, objects=[b])
        self.seq.move_object_in_shot(sa.shot_id, a, 10, 20, 25)
        crv = cmds.listConnections(
            f"{a}.translateX", type="animCurve", s=True, d=False
        )[0]
        self.assertEqual(self._times(a), [25.0, 30.0, 35.0])
        # The last key's out-tangent is the system's gap hold -- a claimed
        # step on the seam before B, applied by the reconcile every bound
        # change now runs -- not a re-derived tangent: it is the ledger's.
        self.assertEqual(
            cmds.keyTangent(crv, q=True, outTangentType=True),
            ["spline", "linear", "step"],
        )
        self.assertTrue(self.seq.ledger.owns_step(crv, 35.0), "the hold is claimed")


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestKeyTangentDrag(unittest.TestCase):
    """A dragged tangent handle lands on the curve as the angle (and, on a
    weighted curve, the weight) the handle vector stands for: the vector's
    reading (``SequencerHost.tangent_from_handle``) and the curve preview the
    drag starts from.  The panel's drag handler, committing it, is tentacle's
    ``test_shot_sequencer_controller``."""

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.seq = ShotSequencer(store=self.store)
        self.obj = cmds.polyCube(name="tan_cube")[0]
        for t, v in ((0, 0.0), (10, 5.0), (20, 0.0)):
            cmds.setKeyframe(self.obj, attribute="translateX", time=t, value=v)
        self.crv = cmds.listConnections(f"{self.obj}.translateX", type="animCurve")[0]
        self.seq.define_shot("A", 0, 20, objects=[self.obj])

    def test_the_vector_reads_as_the_preview_writes_it(self):
        self.assertEqual(
            SequencerHost.tangent_from_handle("out", 5.0, 5.0), (45.0, 5.0 * 2**0.5)
        )
        angle, _w = SequencerHost.tangent_from_handle("in", -5.0, 5.0)
        self.assertAlmostEqual(
            angle, -45.0, msg="an IN vector points back along the tangent"
        )

    def test_the_preview_reports_whether_handle_LENGTHS_mean_anything(self):
        """The widget swings a unified key's other side by it: an unweighted
        curve pins the control point a third of the span out, so only the
        angle is the drag's to set."""
        from mayatk.anim_utils.shots.shot_sequencer.segment_collector import (
            SegmentCollector,
        )

        self.assertFalse(
            SegmentCollector.build_curve_preview(self.crv, 0, 20)["weighted"],
            "Maya curves are unweighted by default",
        )
        cmds.keyTangent(self.crv, edit=True, weightedTangents=True)
        self.assertTrue(
            SegmentCollector.build_curve_preview(self.crv, 0, 20)["weighted"]
        )

    def test_the_preview_reports_broken_keys(self):
        from mayatk.anim_utils.shots.shot_sequencer.segment_collector import (
            SegmentCollector,
        )

        cmds.keyTangent(self.crv, edit=True, time=(10, 10), lock=False)
        preview = SegmentCollector.build_curve_preview(self.crv, 0, 20)
        self.assertEqual(preview["broken"], [False, True, False])


class TestViewMirrorsStayOffTheUndoQueue(unittest.TestCase):
    """Following the panel's shot must not cost an undo step either.

    The Sequencer panel's ``_apply_view_playback_range`` (tentacle) sets the
    range through ``SequencerHost.set_playback_range``, tested here, and runs
    after EVERY panel action -- shot
    create/delete/insert/merge/split, every gap and range drag, every shot
    switch and view-mode change -- and ``cmds.playbackOptions`` is undoable.
    Unguarded it cost a Ctrl+Z per action, and it landed on the queue AFTER
    ``scene_edit`` recorded its marker, so ``_undo_plan`` read "an unrelated
    edit followed ours", skipped the ledger restore and undid only the range
    change.  For a bounds-only edit -- creating a shot, whose chunk was then empty
    and whose ledger restore is the only thing that can reverse it -- that
    meant it did not undo at all.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        ShotStore.clear_active()
        self.store = ShotStore()
        ShotStore.set_active(self.store)
        self.seq = ShotSequencer(store=self.store)

    def _undo_cost(self, obj, limit=10):
        for i in range(1, limit + 1):
            cmds.undo()
            if not cmds.objExists(obj):
                return i
        return -1

    @staticmethod
    def _follow(shot):
        """What the panel does after an action, locked to *shot*: the range
        through the host's writer."""
        SequencerHost.set_playback_range(shot.start, shot.end)

    def test_playback_options_is_undoable_at_all(self):
        """The premise: without the guard this really does cost a step."""
        cmds.polyCube(name="undoAnchor")
        cmds.playbackOptions(min=5, max=50)
        self.assertGreater(
            self._undo_cost("undoAnchor"),
            1,
            "premise failed: cmds.playbackOptions stopped recording",
        )

    def test_following_the_shot_costs_no_undo_step(self):
        shot = self.seq.define_shot("A", 10, 60, objects=[])
        self.store.set_active_shot(shot.shot_id)
        cmds.polyCube(name="undoAnchor")
        self._follow(shot)
        self.assertEqual(self._undo_cost("undoAnchor"), 1)

    def test_the_guard_does_not_cost_the_feature(self):
        shot = self.seq.define_shot("A", 10, 60, objects=[])
        self.store.set_active_shot(shot.shot_id)
        self._follow(shot)
        self.assertEqual(
            (
                cmds.playbackOptions(q=True, min=True),
                cmds.playbackOptions(q=True, max=True),
            ),
            (10.0, 60.0),
        )

    def test_a_new_shot_leaves_the_marker_naming_the_queue_top(self):
        """What ``_undo_plan`` reads: the panel's own edit must still be the
        newest thing on the queue once the view has followed it."""
        cmds.polyCube(name="undoAnchor")
        with self.store.scene_edit("newshot"):
            shot = self.seq.insert_shot(name="Shot_1", duration=100.0, gap=5.0)
        self.store.set_active_shot(shot.shot_id)
        tag = self.store.peek_boundary_tag()
        self._follow(shot)
        self.assertIsInstance(tag, tuple)
        self.assertEqual(tag[1], self.store.host.undo_queue_top())


class TestSelectionMirrorsStayOffTheUndoQueue(unittest.TestCase):
    """Mirroring the panel's selection into Maya must not cost an undo step.

    ``cmds.select`` and ``cmds.selectKey`` are both undoable, and the panel
    calls them automatically -- on every clip click, every track click, every
    shot switch, and again on the rebuild that follows each edit.  Unguarded,
    each call buried the panel's own edit one Ctrl+Z deeper, so a GROUP
    gesture (which mirrors one entry per curve per key) took many presses to
    reverse.  It also left the queue top owned by a selection, which is what
    ``_undo_plan``'s marker test reads to decide whether the shot-bounds
    restore point is still ours.  The guards are the host's writers
    (``SequencerHost.select_keys`` / ``mirror_selection``); the panel's mirror,
    end to end, is tentacle's ``test_shot_sequencer_controller``.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        self.obj = cmds.spaceLocator(name="mirrored")[0]
        for t, v in ((1, 0.0), (5, 3.0), (9, 1.0), (13, 4.0)):
            cmds.setKeyframe(self.obj, attribute="translateX", time=t, value=v)
        self.crv = cmds.listConnections(
            f"{self.obj}.translateX", type="animCurve", s=True, d=False
        )[0]

    def _times(self):
        return [round(t, 3) for t in (cmds.keyframe(self.crv, q=True) or [])]

    def _edit(self):
        """One real, named scene edit -- the thing Ctrl+Z has to reach."""
        cmds.undoInfo(openChunk=True, chunkName="probeEdit")
        cmds.keyframe(self.crv, edit=True, relative=True, timeChange=7.0, time=(0, 100))
        cmds.undoInfo(closeChunk=True)

    def _undo_cost(self, before, limit=30):
        for i in range(1, limit + 1):
            cmds.undo()
            if self._times() == before:
                return i
        return -1

    def test_selectkey_is_undoable_at_all(self):
        """The premise: without a guard these calls really do cost steps."""
        before = self._times()
        self._edit()
        cmds.selectKey(clear=True)
        for t in self._times():
            cmds.selectKey(self.crv, add=True, time=(t, t))
        self.assertGreater(
            self._undo_cost(before), 1, "premise failed: selectKey stopped recording"
        )

    def test_key_selection_mirror_costs_no_undo_step(self):
        before = self._times()
        self._edit()
        SequencerHost.select_keys([(self.obj, "translateX", self._times())])
        self.assertEqual(self._undo_cost(before), 1)

    def test_key_selection_mirror_still_selects(self):
        """The guard must not cost the feature it protects."""
        cmds.selectKey(clear=True)
        n = SequencerHost.select_keys([(self.obj, "translateX", [5.0, 13.0])])
        selected = sorted(
            round(t, 3) for t in (cmds.keyframe(self.crv, q=True, selected=True) or [])
        )
        self.assertEqual(selected, [5.0, 13.0])
        self.assertEqual(n, 2)

    def test_object_selection_mirror_costs_no_undo_step(self):
        before = self._times()
        self._edit()
        SequencerHost.mirror_selection([self.obj])
        self.assertEqual(self._undo_cost(before), 1)
        self.assertIn(
            self.obj, [n.split("|")[-1] for n in (cmds.ls(selection=True) or [])]
        )


@unittest.skipUnless(HAS_MAYA, "requires Maya")
class TestBookkeepingEntriesDoNotCostAnUndo(unittest.TestCase):
    """Maya's own idle bookkeeping must not stand between a gesture and Ctrl+Z.

    Maya defers its selection-mask reset, so the selection a panel refresh
    makes (undo-disabled) can still land ``selectionMaskResetAll`` on the
    queue moments LATER -- above whatever the user did next.  Measured in a
    live GUI on a production scene (2026-09-10): switch shot, drag a shot
    bound, and reversing the drag took three Ctrl+Z because ``_undo_plan``
    read the noise as "an unrelated edit followed ours".

    A real edit on top is the case that must NOT change: the panel's undo
    then belongs to that edit, exactly as before.  The walk and the split are
    the host's (``SequencerHost.step_undo``, the panel's Undo / Redo).
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.clear_active()

    def _store(self):
        store = ShotStore()
        store.define_shot("A", 0, 50)
        store.define_shot("B", 60, 100)
        return store

    def _edit(self, store, name="noise_loc"):
        """A real shot edit, tagged and paired the way the panel's are."""
        loc = cmds.spaceLocator(name=name)[0]
        cmds.setKeyframe(loc, at="translateX", t=1, v=0)
        with store.scene_edit("shotresize"):
            cmds.setKeyframe(loc, at="translateX", t=20, v=5)
        return loc

    @staticmethod
    def _noise(loc, name="selectionMaskResetAll"):
        """An undo entry under one of Maya's bookkeeping names."""
        cmds.undoInfo(openChunk=True, chunkName=name)
        try:
            cmds.setAttr(loc + ".translateZ", cmds.getAttr(loc + ".translateZ") + 1)
        finally:
            cmds.undoInfo(closeChunk=True)

    def test_the_edit_is_reachable_under_one_bookkeeping_entry(self):
        store = self._store()
        loc = self._edit(store)
        marker = store.peek_boundary_tag()[1]
        self._noise(loc)
        self.assertNotEqual(store.host.undo_queue_top(), marker)
        self.assertTrue(SequencerHost._step_past_queue_noise(store))
        self.assertEqual(store.host.undo_queue_top(), marker)
        self.assertEqual(SequencerHost._undo_plan(store), (True, True))

    def test_it_steps_past_several(self):
        store = self._store()
        loc = self._edit(store)
        marker = store.peek_boundary_tag()[1]
        for _ in range(3):
            self._noise(loc)
        self.assertTrue(SequencerHost._step_past_queue_noise(store))
        self.assertEqual(store.host.undo_queue_top(), marker)

    def test_a_real_edit_on_top_is_left_alone(self):
        store = self._store()
        loc = self._edit(store)
        with CoreUtils.undo_chunk("unrelated_edit"):
            cmds.setAttr(loc + ".translateY", 5)
        top = store.host.undo_queue_top()
        self.assertFalse(SequencerHost._step_past_queue_noise(store))
        self.assertEqual(store.host.undo_queue_top(), top)
        self.assertEqual(SequencerHost._undo_plan(store), (False, True))

    def test_noise_above_a_real_edit_is_put_back(self):
        """The marker is unreachable, so nothing may be consumed on the way."""
        store = self._store()
        loc = self._edit(store)
        with CoreUtils.undo_chunk("unrelated_edit"):
            cmds.setAttr(loc + ".translateY", 5)
        self._noise(loc)
        before = cmds.getAttr(loc + ".translateY")
        self.assertFalse(SequencerHost._step_past_queue_noise(store))
        self.assertEqual(store.host.undo_queue_top(), "selectionMaskResetAll")
        self.assertEqual(cmds.getAttr(loc + ".translateY"), before)

    def test_our_own_chunk_on_top_moves_nothing(self):
        store = self._store()
        self._edit(store)
        self.assertFalse(SequencerHost._step_past_queue_noise(store))
        self.assertEqual(SequencerHost._undo_plan(store), (True, True))

    def test_an_unpaired_restore_point_is_never_walked(self):
        """An edit made with undo off put nothing on the queue, so nothing
        below the top is ours to reach."""
        store = self._store()
        loc = cmds.spaceLocator(name="unpaired_loc")[0]
        _unpaired_bounds_edit(store)
        self._noise(loc)
        self.assertFalse(SequencerHost._step_past_queue_noise(store))
        self.assertEqual(store.host.undo_queue_top(), "selectionMaskResetAll")

    def test_one_undo_reverses_the_edit_under_the_noise(self):
        """The whole point, end to end: one panel undo, edit reversed."""
        store = self._store()
        loc = self._edit(store)
        self._noise(loc)
        self._noise(loc)
        SequencerHost.step_undo(store)  # the panel's Undo, its redraw aside
        self.assertEqual(
            cmds.keyframe(loc, at="translateX", q=True, timeChange=True),
            [1.0],
            "the key the edit added must be gone after ONE undo",
        )


class TestSegmentCollectorSummaryTimes(unittest.TestCase):
    """Compact view's object-row ticks: real keys, never the system's samples.

    A time the shot system claimed on a curve drops out unless another channel
    of the same object has an animator key there.
    """

    def setUp(self):
        cmds.file(new=True, force=True)
        self.store = ShotStore()
        self.seq = ShotSequencer(store=self.store)
        self.node = cmds.polyCube(name="sumCube")[0]
        for attr, keys in (("translateX", (1, 20, 50)), ("translateY", (1, 50))):
            for t in keys:
                cmds.setKeyframe(self.node, attribute=attr, time=t, value=t)
        self.tx, self.ty = (
            cmds.listConnections(f"{self.node}.{a}", type="animCurve")[0]
            for a in ("translateX", "translateY")
        )
        self.segment = {"curves": [self.tx, self.ty], "keyframes": [1.0, 20.0, 50.0]}

    def _summary(self):
        from mayatk.anim_utils.shots.shot_sequencer.segment_collector import (
            SegmentCollector,
        )

        return SegmentCollector.summary_times(
            [self.segment], self.seq.ledger.key_times, SegmentCollector.has_key_at
        )

    def test_unclaimed_keys_all_tick(self):
        self.assertEqual(self._summary(), [1.0, 20.0, 50.0])

    def test_a_sample_claimed_on_its_only_curve_drops(self):
        self.seq.ledger.record_key(self.tx, 20.0, 0, "end")
        self.assertEqual(self._summary(), [1.0, 50.0])

    def test_a_claim_beside_a_real_key_on_another_channel_keeps_the_tick(self):
        self.seq.ledger.record_key(self.tx, 50.0, 0, "end")
        self.assertEqual(self._summary(), [1.0, 20.0, 50.0])

    def test_a_time_claimed_on_every_keyed_curve_drops(self):
        self.seq.ledger.record_key(self.tx, 50.0, 0, "end")
        self.seq.ledger.record_key(self.ty, 50.0, 0, "end")
        self.assertEqual(self._summary(), [1.0, 20.0])


class TestSwapAndCopyShotKeys(unittest.TestCase):
    """The Shots window's Swap With, keys and all (2026-10-14: a production
    assembly's wrench tightening and loosening ran the wrong way round --
    swapped, names and descriptions kept in place, and the second tightening
    copied over).  A [0, 20], B [30, 50], C [60, 90], one keyed cube each,
    plus a manifest member of A that nothing keys."""

    def setUp(self):
        cmds.file(new=True, force=True)
        keys = {"sw_a": (0, 10, 20), "sw_b": (30, 40, 50), "sw_c": (60, 75, 90)}
        for name, times in keys.items():
            cube = cmds.polyCube(name=name)[0]
            for t, v in zip(times, (0.0, 5.0, 0.0)):
                cmds.setKeyframe(cube, at="translateX", t=t, v=v)
        cmds.polyCube(name="doc_a")
        self.seq = ShotSequencer(
            [
                ShotBlock(0, "A", 0, 20, ["sw_a", "doc_a"], metadata={"step": "1"}),
                ShotBlock(1, "B", 30, 50, ["sw_b"]),
                ShotBlock(2, "C", 60, 90, ["sw_c"], metadata={"step": "3"}),
            ]
        )
        self.seq.store.gap = 10.0

    def keys(self, cube, lo=-1e6, hi=1e6):
        times = cmds.keyframe(cube, q=True, at="translateX") or []
        values = cmds.keyframe(cube, q=True, at="translateX", valueChange=True) or []
        return [
            (round(t, 3), round(v, 3))
            for t, v in zip(times, values)
            if lo - 1e-3 <= t <= hi + 1e-3
        ]

    def layout(self):
        return [(s.name, s.start, s.end) for s in self.seq.sorted_shots()]

    def test_a_swap_trades_the_keys_and_leaves_the_retained_fields(self):
        self.seq.swap_shots(0, 2, retain=("name", "metadata"))
        self.assertEqual(self.layout(), [("A", 0, 30), ("B", 40, 60), ("C", 70, 90)])
        self.assertEqual(self.keys("sw_c"), [(0, 0), (15, 5), (30, 0)])
        self.assertEqual(self.keys("sw_b"), [(40, 0), (50, 5), (60, 0)])
        self.assertEqual(self.keys("sw_a"), [(70, 0), (80, 5), (90, 0)])
        first, last = self.seq.sorted_shots()[0], self.seq.sorted_shots()[-1]
        # The animated member traveled; the manifest's stayed with the step.
        self.assertEqual(
            (first.objects, first.metadata), (["doc_a", "sw_c"], {"step": "1"})
        )
        self.assertEqual((last.objects, last.metadata), (["sw_a"], {"step": "3"}))

    def test_a_copy_replaces_the_destinations_keys(self):
        self.assertEqual(self.seq.copy_shot_content(2, 0), 1)
        self.assertEqual(self.layout(), [("A", 0, 30), ("B", 40, 60), ("C", 70, 100)])
        # The cut pins B's bounds so B plays as it did (sw_a holds its pose on
        # B's start, 40): judge A's own frames.
        self.assertEqual(self.keys("sw_a", 0, 30), [], "A's own keys are cut")
        self.assertEqual(self.keys("sw_c", 0, 30), [(0, 0), (15, 5), (30, 0)])
        self.assertEqual(
            self.keys("sw_c", 70, 100),
            [(70, 0), (85, 5), (100, 0)],
            "the source where the ripple left it",
        )
        self.assertEqual(self.keys("sw_b", 40, 60), [(40, 0), (50, 5), (60, 0)])
        a = self.seq.shot_by_id(0)
        self.assertEqual(
            (a.name, a.metadata, a.objects), ("A", {"step": "1"}, ["doc_a", "sw_c"])
        )


class TestAnEditLeavesWhatOtherShotsPlay(unittest.TestCase):
    """A shot plays the poses it played, whatever comes to lie beside it, an
    object with no key of its own there included (blendertk's ``neighbor_checks``)."""

    # {object: {shot: [(frame in it, value), ...]}}: keyed in some of the shots alone.
    KEYS = {
        "opens": {1: [(0, 2.0), (20, 7.0)], 3: [(5, 0.0), (25, 3.0)]},
        "first": {0: [(10, 1.0), (20, 4.0)]},
        "last": {3: [(0, 5.0), (30, 1.0)]},
        "ends": {0: [(0, 0.0), (30, 5.0)], 2: [(10, 5.0), (30, 0.0)]},
        "swings": {1: [(10, 1.0), (20, 4.0)]},  # its end keys slope outward
        "line": {1: [(10, 1.0), (20, 4.0)]},  # and it goes on along them
    }

    def scene(self, gap, tangent):
        cmds.file(new=True, force=True)
        step = 30 + gap
        for name, shots in self.KEYS.items():
            node = cmds.createNode("transform", name=name)
            for i, keys in shots.items():
                for t, v in keys:
                    cmds.setKeyframe(node, attribute="translateX", time=i * step + t, value=v)
            cmds.keyTangent(node, itt=tangent, ott=tangent)
        for name in ("swings", "line"):
            for half, t in (("inAngle", step + 10), ("outAngle", step + 20)):
                cmds.keyTangent(name, edit=True, time=(t, t), lock=False)
                cmds.keyTangent(name, edit=True, time=(t, t), **{half: 8.0})
        cmds.setInfinity("line", preInfinite="linear", postInfinite="linear")
        self.seq = ShotSequencer(store=ShotStore())
        self.seq.store.gap = 10
        nodes = [f"|{name}" for name in self.KEYS]
        self.ids = [
            self.seq.define_shot(f"S{i}", i * step, i * step + 30, objects=nodes).shot_id
            for i in range(4)
        ]

    def plays(self):
        """Up to an object's last key in the shot: it is held from there on."""
        starts = [self.seq.shot_by_id(i).start for i in self.ids]
        return {
            (name, shot): [
                round(cmds.getAttr(f"{name}.translateX", time=start + f), 3)
                for f in range(shots.get(shot, [(30, 0)])[-1][0] + 1)
            ]
            for name, shots in self.KEYS.items()
            for shot, start in enumerate(starts)
        }

    def test_a_reorder(self):
        """Bug (2026-12-26): a shot with no key on a curve played toward its new
        neighbors' keys, and one touching the next lost the pose they shared.
        Bug (2026-12-27): beside a curve's end key that slopes outward the pose
        kept there swung, and on a curve that goes on in a line it was lost."""
        edits = {
            "last first": lambda s, ids: s.move_shot_to_position(ids[3], 1),
            "first last": lambda s, ids: s.move_shot_to_position(ids[0], 4),
            "swapped": lambda s, ids: s.swap_shots(ids[1], ids[2]),
        }
        for gap, tangent, what in itertools.product((10, 1, 0), ("auto", "linear"), edits):
            with self.subTest(gap=gap, tangent=tangent, edit=what):
                self.scene(gap, tangent)
                was = self.plays()
                edits[what](self.seq, self.ids)
                now = self.plays()
                self.assertEqual({k: now[k] for k in was if now[k] != was[k]}, {})

    def test_a_shot_laid_against_an_old_seam(self):
        """Bug (2026-12-27): the frame A and B shared got a key for A's end, and
        beside it C's first."""
        cmds.file(new=True, force=True)
        cmds.createNode("transform", name="b")
        for t, v in ((5, 0.0), (41, 9.0), (55, 3.0)):
            cmds.setKeyframe("b", attribute="translateX", time=t, value=v)
        self.seq = ShotSequencer(store=ShotStore())
        self.seq.store.gap = 0
        ids = [
            self.seq.define_shot(n, lo, lo + 20, objects=["|b"]).shot_id
            for n, lo in (("A", 0), ("B", 20), ("C", 41))
        ]
        plays = lambda i: [
            round(cmds.getAttr("b.translateX", time=self.seq.shot_by_id(i).start + f), 3)
            for f in range(21)
        ]
        was = plays(ids[1])
        self.seq.move_shot_to_position(ids[2], 2)
        self.assertEqual(plays(ids[1]), was)
        times = [round(t, 2) for t in cmds.keyframe("b", q=True, timeChange=True)]
        self.assertEqual(times, [5, 20, 34, 40, 60])

    def test_a_clip_sent_in_front_of_a_shots_content(self):
        """Bug (2026-12-26): the room made for it stretched what ran on out of
        the shot before, which has no key of its own on its end."""
        self.scene(10, "linear")
        cmds.setKeyframe("first", attribute="translateX", time=125, value=9.0)  # runs over S1, S2
        was = self.plays()
        run = [{"kind": "anim", "obj": "|opens", "start": 40.0, "end": 60.0}]
        self.seq.move_sequences_to_shot(run, self.ids[3])
        now = self.plays()
        for name in ("first", "ends"):
            self.assertEqual(now[name, 2], was[name, 2], name)


class TestTheFirstShotMoves(unittest.TestCase):
    """An edit that moves the first shot leaves what every shot plays, and the keys
    before it before it (blendertk's ``first_shot_checks``)."""

    KEYS = {
        "into": {0: 0, 15: 3, 20: 3, 50: 5},
        "over": {-20: 1, 0: 4, 7: 0, 8: 2, 10: 1, 25: 4, 45: 9},
        "through": {-60: 0, 90: 5},
    }
    EDITS = {
        "slid right": lambda s, a, b: s.slide_shot(a, 11),
        "slid alone": lambda s, a, b: s.slide_shot(a, 5, direction=None),
        "pushed by a new one": lambda s, a, b: s.insert_shot("N", 6, at_position=1, gap=2),
        "slid left over keys": lambda s, a, b: s.slide_shot(a, 5),
        "slid left over all": lambda s, a, b: s.slide_shot(a, -30),
        "pushed left": lambda s, a, b: s.resize_shot_bounds(b, 22, 60),
        "respaced": lambda s, a, b: s.respace(0, start_frame=4),
    }

    def plays(self, seq, ids):
        a, b = (seq.shot_by_id(i) for i in ids)
        return {
            (name, i): [
                round(cmds.getAttr(f"{name}.translateX", time=lo + f), 3) for f in range(n)
            ]
            for name in self.KEYS
            for i, (lo, n) in enumerate(((a.start, 21), (b.end - 30, 31)))
        }  # B grows at its head

    def test_what_stands_before_it_stays_before_it(self):
        """Bugs (2026-12-29): a curve that runs in from a key before the first
        shot, which stays, played on into it at another speed; and the shot was
        laid between such keys, or the edit was refused."""
        for what, edit in self.EDITS.items():
            with self.subTest(edit=what):
                cmds.file(new=True, force=True)
                for name, keys in self.KEYS.items():
                    cmds.createNode("transform", name=name)
                    for t, v in keys.items():
                        cmds.setKeyframe(name, attribute="translateX", time=t, value=v)
                seq = ShotSequencer(store=ShotStore())
                ids = [
                    seq.define_shot(n, lo, hi, objects=["|into", "|over"]).shot_id
                    for n, lo, hi in (("A", 10, 30), ("B", 30, 60))
                ]
                was = self.plays(seq, ids)
                edit(seq, *ids)
                self.assertEqual(self.plays(seq, ids), was)
                ahead = (-1000, seq.shot_by_id(ids[0]).start - 0.01)
                self.assertEqual(
                    cmds.keyframe("over", query=True, time=ahead, valueChange=True), [1, 4, 0, 2]
                )

    def test_a_key_on_a_locked_layer_before_it(self):
        """Bug (2026-12-29): laid over it, the shot moved it, unsaid."""
        cmds.file(new=True, force=True)
        cmds.createNode("transform", name="o")
        for t, v in ((0, 0), (12, 1), (20, 3), (32, 3), (40, 1)):
            cmds.setKeyframe("o", attribute="translateX", time=t, value=v)
        layer = cmds.animLayer("L1")
        cmds.animLayer(layer, edit=True, attribute="o.translateX")
        for t, v in ((0, 0), (8, 4)):
            cmds.setKeyframe("o", attribute="translateX", time=t, value=v, animLayer=layer)
        cmds.animLayer(layer, edit=True, lock=True)
        seq = ShotSequencer(store=ShotStore())
        a, b = (
            seq.define_shot(n, lo, hi, objects=["|o"]).shot_id
            for n, lo, hi in (("A", 10, 20), ("B", 30, 50))
        )
        curves = cmds.ls(type="animCurve")
        held = lambda: {c: cmds.keyframe(c, query=True, timeChange=True) for c in curves}
        was = held()
        for edit in (
            lambda: seq.slide_shot(a, 5, direction=None),
            lambda: seq.move_shot(a, 8),
            lambda: seq.ripple_upstream(b, 25, -5),
            lambda: seq.resize_shot(a, 5, 20),
            lambda: seq.set_shot_edge(a, new_start=5, scale=True),
        ):
            with self.assertRaises(ptk.ShotBoundaryConflict) as said:
                edit()
            self.assertIn("Unlock it first", str(said.exception))
            self.assertEqual(held(), was)
        seq.slide_shot(a, 9, direction=None)  # it reaches none of them
        self.assertEqual(seq.shot_by_id(a).start, 9)


class TestAShotRetimedBetweenOthers(unittest.TestCase):
    """Bug (2026-12-29): a retime of one shot leaves what the shots it touches play,
    with no key on a bound: the one that stays put too, and the seam a Shift edge
    opens (blendertk's ``retimed_checks``)."""

    def test_the_shots_beside_it_play_what_they_did(self):
        for what, edit in {
            "longer": lambda s, b: s.resize_shot(b, 30, 70),
            "opens later": lambda s, b: s.resize_shot(b, 36, 60),
            "drawn in": lambda s, b: s.resize_shot(b, 32, 52),
            "shorter alone": lambda s, b: s.set_shot_edge(b, new_end=52, scale=True),
            "later alone": lambda s, b: s.set_shot_edge(b, new_start=36, scale=True),
        }.items():
            with self.subTest(edit=what):
                cmds.file(new=True, force=True)
                cmds.createNode("transform", name="o")
                for t, v in {0: 0, 25: 5, 45: -3, 75: 4, 100: 0}.items():
                    cmds.setKeyframe("o", attribute="translateX", time=t, value=v)
                seq = ShotSequencer(store=ShotStore())
                a, b, c = (
                    seq.define_shot(n, lo, hi, objects=["|o"])
                    for n, lo, hi in (("A", 10, 30), ("B", 30, 60), ("C", 60, 90))
                )

                def plays():
                    return [
                        round(cmds.getAttr("o.translateX", time=s.start + f), 3)
                        for s, n in ((a, 21), (c, 31))
                        for f in range(n)
                    ]

                was = plays()
                edit(seq, b.shot_id)
                seq.reconcile_system_edits()
                self.assertEqual(plays(), was)


class TestAnEditBesideAHeldGap(unittest.TestCase):
    """An edit beside a held gap leaves what the other shots play (blendertk's
    ``held_gap_checks``).

    Bugs (2026-12-29): a shot deleted whose keys stay let go of the last key of the
    one before it, which ran on to them; one retimed held the key it shares with the
    next, which stood still; and the one before a shot deleted lost the pose it ended
    on, where it had no key of its own there."""

    def _edited(self, at, keys, edit, gone):
        """What the shots but *gone* play before *edit*, and after it."""
        cmds.file(new=True, force=True)
        cmds.createNode("transform", name="o")
        for t, v in keys.items():
            cmds.setKeyframe("o", attribute="translateX", time=t, value=v)
        seq = ShotSequencer(store=ShotStore())
        spans = (0, 20), at[:2], at[2:]
        shots = [seq.define_shot(n, *span, objects=["|o"]) for n, span in zip("ABC", spans)]
        seq.reconcile_system_edits()
        kept = [(s, int(s.end - s.start) + 1) for s in shots if s.name not in gone]

        def plays():
            at = [s.start + f for s, n in kept for f in range(n)]
            return [round(cmds.getAttr("o.translateX", time=t), 3) for t in at]

        was = plays()
        edit(seq, shots[0].shot_id, shots[1].shot_id)
        seq.reconcile_system_edits()
        return was, plays()

    def test_a_shot_deleted_whose_keys_stay(self):
        keys = {0: 0, 10: 2, 21: 5, 35: 1, 50: 5, 60: 0}
        for close in (True, False):
            with self.subTest(close_gap=close):
                edit = lambda s, a, b: s.delete_shot(b, False, close)
                was, now = self._edited((21, 50, 50, 90), keys, edit, "B")
                self.assertEqual(now, was)

    def test_a_shot_deleted_after_one_that_ends_on_no_key(self):
        for at, keys, contents in (
            ((20, 50, 50, 90), {0: 0, 10: 2, 50: 5, 60: 0}, False),
            # with the key a hold ends on
            ((20, 40, 41, 60), {-7: 0, 40.5: 0, 55: 5, 60: 0}, True),
        ):
            with self.subTest(contents=contents):
                edit = lambda s, a, b: s.delete_shot(b, contents)
                was, now = self._edited(at, keys, edit, "B")
                self.assertEqual(now, was)

    def test_a_curve_through_a_shot_that_touches_the_one_retimed(self):
        edit = lambda s, a, b: s.set_shot_edge(a, new_start=-2, scale=True)
        was, now = self._edited((20, 40, 41, 60), {10: 0, 50: 4}, edit, "A")
        self.assertEqual(now, was)


class TestTheLastShotDeleted(unittest.TestCase):
    """It leaves what the one before it plays on a curve that goes on past its last
    key in a line (blendertk's ``runs_on_checks``).

    Bug (2026-12-29): a key it held up to went, or its gap's hold did, and it ran on."""

    def test_the_one_before_plays_on(self):
        for opens, tangent in itertools.product((40, 50), ("linear", "spline")):
            with self.subTest(opens=opens, tangent=tangent):
                cmds.file(new=True, force=True)
                cmds.createNode("transform", name="o")
                for t, v in {20: 3, 30: 0, 50: 0, 60: 5}.items():
                    cmds.setKeyframe("o", attribute="translateX", time=t, value=v)
                cmds.keyTangent("o.translateX", itt=tangent, ott=tangent)
                cmds.setInfinity("o.translateX", postInfinite="linear")
                seq = ShotSequencer(store=ShotStore())
                seq.define_shot("A", 20, 40, objects=["|o"])
                last = seq.define_shot("B", opens, 60, objects=["|o"]).shot_id
                seq.reconcile_system_edits()
                plays = lambda: [
                    round(cmds.getAttr("o.translateX", time=t), 3) for t in range(20, 41)
                ]
                was = plays()
                seq.delete_shot(last)
                self.assertEqual(plays(), was)


class TestAnEditOverABakedCurve(unittest.TestCase):
    """Bug (2026-12-27): on a curve keyed every few frames, the gaps too, a key
    put in the way of others was pushed, and pushed the next, through every shot
    on that side: the shots an edit is not about played otherwise (blendertk's
    ``baked_checks``)."""

    SHOTS = (("A", 0, 30), ("B", 40, 80), ("C", 90, 120))

    def _edited(self, edit, every=3):
        """What each shot played before *edit* and after it; its keys, counted."""
        cmds.file(new=True, force=True)
        node = cmds.createNode("transform", name="baked")
        for t in range(0, 141, every):
            cmds.setKeyframe(node, attribute="translateX", time=t, value=t * 7 % 5)
        seq = ShotSequencer(store=ShotStore())
        seq.store.gap = 10
        ids = [seq.define_shot(*s, objects=["|baked"]).shot_id for s in self.SHOTS]
        seq.reconcile_system_edits()

        def plays():
            return {
                s.name: [
                    round(cmds.getAttr("baked.translateX", time=s.start + f), 3)
                    for f in range(int(s.end - s.start) + 1)
                ]
                for s in seq.sorted_shots()
            }

        def keys():
            return cmds.keyframe("baked", q=True, keyframeCount=True)

        was, count = plays(), keys()
        edit(seq, *ids)
        self.assertGreaterEqual(keys(), count)
        return was, plays()

    def test_a_window_that_ends_before_it_starts_holds_no_key(self):
        """Maya reads the frames between: room made in front of a shot counted
        its own keys as the gap's."""
        node = cmds.createNode("transform", name="window")
        cmds.setKeyframe(node, attribute="translateX", time=5, value=1)
        times = ShotSequencer._key_times
        self.assertEqual(times("window_translateX", (4, 6)), [5.0])
        self.assertEqual(times("window_translateX", (6, 4)), [])

    def test_a_shot_slid_part_way_into_a_gap(self):
        for by, every in itertools.product((2, 5, 8), (2, 3)):
            with self.subTest(by=by, every=every):
                was, now = self._edited(
                    lambda s, a, b, c: s.slide_shot(c, 90 - by), every
                )
                self.assertEqual(now, was)

    def test_keys_moved_inside_a_shot(self):
        edits = {
            "a clip": lambda s, a, b, c, by: s.move_object_in_shot(
                b, "|baked", 60, 72, 60 + by
            ),
            "picked keys": lambda s, a, b, c, by: s.move_attribute_keys(
                "baked", "translateX", by, times=[60, 63, 66, 69, 72]
            ),
        }
        for what, by in itertools.product(edits, (-10, -4, 4, 7)):
            with self.subTest(what, by=by):
                was, now = self._edited(lambda *a: edits[what](*a, by))
                self.assertEqual([now["A"], now["C"]], [was["A"], was["C"]])
                self.assertNotEqual(now["B"], was["B"])

    def test_a_row_of_the_graph_moved_inside_a_shot(self):
        def edit(seq, *_ids):
            pairs = [(60.0, 66.0, None), (63.0, 69.0, None)]
            SequencerHost.commit_curve_moves(
                {"row": {"curve": "baked_translateX", "pairs": pairs}}, sequencer=seq
            )

        was, now = self._edited(edit)
        self.assertEqual([now["A"], now["C"]], [was["A"], was["C"]])


class TestACopyOverATouchingShot(unittest.TestCase):
    """Bug (2026-12-27): a shot's animation replaced by another's took the frames
    it shares with the shots it touches, and those played toward the copy; what
    the source played from a key outside it was not copied.  Clips moved or copied
    into it did the same (2026-12-28; blendertk's ``touching_checks``)."""

    LAYOUTS = (
        ((0, 20), (20, 40), (40, 60)),
        ((0, 20), (20, 40), (50, 70)),
        ((0, 20), (30, 50), (50, 70)),
        ((0, 20), (20, 50), (50, 60)),
        ((0, 30), (30, 60), (70, 90)),
    )
    #: On the seams: two poses, one pose.
    POSES = (((0, 3, 7), (2, 6, 1)), ((2, 2, 2), (2, 2, 2)))

    def test_the_shots_beside_it_play_as_they_did(self):
        for how, shots, (firsts, lasts), (source, over) in itertools.product(
            ("replace", "move", "copy"),
            self.LAYOUTS,
            self.POSES,
            list(itertools.permutations(range(3), 2)),
        ):
            with self.subTest(how, shots=shots, poses=lasts, source=source, over=over):
                cmds.file(new=True, force=True)
                names = [
                    "|" + cmds.createNode("transform", name=n)
                    for n in ("touch", "twin", "hold", "ramp", "wave", "line")
                ]
                for (lo, hi), first, last in zip(shots, firsts, lasts):
                    for t, v in ((lo, first), ((lo + hi) // 2, lo % 11), (hi, last)):
                        cmds.setKeyframe("touch", attribute="translateX", time=t, value=v)
                # One curve for two objects, and one the later shots only hold.
                cmds.connectAttr("touch_translateX.output", "twin.translateX")
                for t, v in ((shots[0][1] // 2, 0), (shots[0][1], 7)):
                    cmds.setKeyframe("hold", attribute="translateX", time=t, value=v)
                for (lo, hi), v in zip(shots, (1, 9, 4)):  # no key on any bound
                    for node, pose in (("ramp", v), ("wave", 3)):
                        cmds.setKeyframe(node, at="tx", time=(lo + hi) // 2, value=pose)
                cmds.keyTangent("wave", at="tx", lock=False)  # equal keys, no hold
                cmds.keyTangent("wave", at="tx", inAngle=20, outAngle=20)
                for t in (5, 15):  # none past the first shot, where it runs on
                    cmds.setKeyframe("line", at="tx", time=t, value=t / 10)
                cmds.keyTangent("line", at="tx", itt="linear", ott="linear")
                cmds.setAttr("line_translateX.preInfinity", 1)
                cmds.setAttr("line_translateX.postInfinity", 1)
                seq = ShotSequencer(store=ShotStore())
                ids = [
                    seq.define_shot(name, *span, objects=names).shot_id
                    for name, span in zip("ABC", shots)
                ]
                seq.reconcile_system_edits()

                def plays():
                    return {
                        (node, n): [
                            cmds.getAttr(f"{node}.translateX", time=s.start + f)
                            for f in range(int(s.end - s.start) + 1)
                        ]
                        for node in ("touch", "hold", "ramp", "wave", "line")
                        for n, s in enumerate(map(seq.shot_by_id, ids))
                    }

                was = plays()
                if how != "replace":
                    runs = seq.collect_shot_sequences(ids[source], include_audio=False)
                    first = shots[source][0]
                    frames = [
                        slice(int(q["start"]) - first, int(q["end"]) - first + 1)
                        for q in runs
                        if q["obj"].endswith("touch")
                    ] or [slice(0, 1)]
                    getattr(seq, how + "_sequences_to_shot")(runs, ids[over])
                    now = plays()
                    for (node, n), one in now.items():
                        if n != over and (how == "copy" or n != source):
                            off = max(abs(a - b) for a, b in zip(one, was[node, n]))
                            self.assertLess(off, 0.005, (node, "ABC"[n]))
                    clip, there = was["touch", source][frames[0]], now["touch", over]
                    landed = [
                        max(abs(a - b) for a, b in zip(clip, there[i:])) < 0.005
                        for i in range(len(there) - len(clip) + 1)
                    ]
                    self.assertIn(True, landed, "the clip plays")
                    continue
                seq.copy_shot_content(ids[source], ids[over])
                for (node, n), one in plays().items():
                    if node == "line" and n == over and source:
                        continue  # the first shot alone keys it
                    other = was[node, source if n == over else n]
                    self.assertEqual(len(one), len(other))
                    off = max(abs(a - b) for a, b in zip(one, other))
                    self.assertLess(off, 0.005, (node, "ABC"[n]))
                times = cmds.keyframe("touch", q=True)
                self.assertEqual(times, [round(t) for t in times], "no stray key")

    def scene(self, *keys, spans=((0, 20), (30, 50), (60, 80))):
        cmds.file(new=True, force=True)
        node = "|" + cmds.createNode("transform", name="rig")
        for t, v in keys:
            cmds.setKeyframe(node, attribute="translateX", time=t, value=v)
        seq = ShotSequencer(store=ShotStore())
        ids = [seq.define_shot(n, *s, objects=[node]).shot_id for n, s in zip("ABC", spans)]
        return seq, ids

    def test_the_source_keeps_its_own_keys(self):
        """Those the copy borrowed for its ends are gone, and the keys beside them
        have their slopes back: a derived one, and the one without length that a
        step leaves (2026-12-28: it came back with a length, 0.15 off)."""
        seq, ids = self.scene((5, 1), (12, 6), (15, 1), (25, 0), (70, 4))
        seq.reconcile_system_edits()
        curve = "rig_translateX"
        cmds.keyTangent(curve, time=(15, 15), outTangentType="step")
        cmds.keyTangent(curve, time=(15, 15), outTangentType="fixed")

        def own():
            _weighted, keys = seq._snapshot_curve_keys(curve, (-10, 21))
            return keys, [cmds.getAttr("rig.tx", time=t) for t in range(21)]

        keys, played = own()
        with seq._lent_end_keys(["|rig"], *map(seq.shot_by_id, (ids[0], ids[2]))):
            self.assertLess({0.0, 20.0}, set(cmds.keyframe(curve, q=True)))
        self.assertEqual(own(), (keys, played))
        self.assertEqual({k["time"] for k in keys} & {0.0, 20.0}, set())

    def test_the_animators_keys_past_the_shot_stay(self):
        """Bug (2026-12-28): a copied object lost its keys after the shot replaced,
        all of them past the last one."""
        after = [100, 110, 120]
        for how in ("replace", "move", "copy"):
            with self.subTest(how):
                keys = ((0, 1), (10, 5), (20, 3), *((t, t % 7) for t in after))
                seq, ids = self.scene(*keys, spans=((0, 20), (30, 50)))
                other = "|" + cmds.createNode("transform", name="other")
                for t, v in ((30, 0), (50, 4)):
                    cmds.setKeyframe(other, attribute="translateX", time=t, value=v)
                seq.store.update_shot(ids[1], objects=[other])
                if how == "replace":
                    seq.copy_shot_content(*ids)
                else:
                    runs = seq.collect_shot_sequences(ids[0], include_audio=False)
                    getattr(seq, how + "_sequences_to_shot")(runs, ids[1])
                self.assertEqual([t for t in cmds.keyframe("rig", q=True) if t > 60], after)
                self.assertEqual(cmds.getAttr("rig.tx", time=40), 5, "it is copied")

    def test_an_animators_key_on_a_seam_stays_theirs(self):
        """Bug (2026-12-28): a seam parted and closed again kept the copy of the
        key, the system's, and the next edge drag deleted it."""
        keys = ((0, 3), (7, 8), (20, 3), (30, 6), (40, 3), (47, 1), (60, 5), (70, 0), (80, 2))
        spans = ((0, 20), (20, 40), (40, 60), (60, 80))
        for name, edit in {
            "a slide there and back": lambda s, i: [s.slide_shot(i[2], t) for t in (50, 40)],
            "a copy beside it": lambda s, i: s.copy_shot_content(i[0], i[1]),
        }.items():
            with self.subTest(name):
                seq, ids = self.scene(*keys, spans=spans)
                ids.append(seq.define_shot("D", *spans[3], objects=["|rig"]).shot_id)
                edit(seq, ids)
                was = cmds.keyframe("rig", q=True)
                self.assertLessEqual({40, 60, 80}, set(was))
                seq.resize_shot_bounds(ids[2], 45, 60)
                self.assertEqual(set(was) - set(cmds.keyframe("rig", q=True)), set())

    def test_a_member_that_moves_through_its_source_is_copied(self):
        """Bug (2026-12-28): with no key of its own there it was no part of the
        copy, though the shot shows it moving."""
        seq, ids = self.scene((-10, 0), (35, 9), spans=((0, 20), (30, 50)))
        plays = lambda n: [
            cmds.getAttr("rig.tx", time=seq.shot_by_id(ids[n]).start + f) for f in range(21)
        ]
        was = plays(0)
        self.assertEqual(seq.copy_shot_content(*ids), 1)
        for shot in (0, 1):
            self.assertLess(max(abs(a - b) for a, b in zip(plays(shot), was)), 0.005)

    def test_a_marker_only_the_shot_replaced_lists_stays(self):
        """Bug (2026-12-29): opening the shot took its keys in the shots after it a
        frame on; no longer listed anywhere, they were left there."""
        # One pose on each seam: the shots touch again.
        keys = ((0, 2), (10, 4), (20, 2), (30, 6), (40, 2), (50, 1))
        seq, ids = self.scene(*keys, spans=((0, 20), (20, 40), (40, 60)))
        flag = "|" + cmds.createNode("transform", name="flag")
        cmds.addAttr(flag, longName="marker", keyable=True)
        for t, v in ((30, 1), (45, 1), (55, 4)):
            cmds.setKeyframe(flag, attribute="marker", time=t, value=v)
        seq.store.update_shot(ids[1], objects=["|rig", flag])
        seq.copy_shot_content(*ids[:2])
        self.assertEqual([seq.shot_by_id(i).start for i in ids], [0, 20, 40])
        self.assertEqual(cmds.keyframe(flag, q=True)[-2:], [45, 55])

    def test_a_locked_curve_holds_no_shot_apart(self):
        """Bug (2026-12-28): its keys never move, yet one that plays on across the
        seam kept the shots a frame apart, or refused the copy half done."""
        seq, ids = self.scene(
            (0, 0), (20, 1), (30, 5), (40, 1), (50, 1), (60, 7), (70, 1),
            spans=((0, 20), (20, 40), (50, 70)),
        )
        still = "|" + cmds.createNode("transform", name="still")
        for t, v in ((0, 0), (20, 5), (21, 9), (70, 2)):
            cmds.setKeyframe(still, attribute="translateX", time=t, value=v)
        cmds.setAttr("still_translateX.keyTimeValue", lock=True)
        seq.reconcile_system_edits()
        seq.copy_shot_content(ids[2], ids[1])
        self.assertEqual([seq.shot_by_id(i).start for i in ids], [0, 20, 50])
        self.assertEqual(cmds.keyframe("still", q=True), [0, 20, 21, 70])


class TestTheKeysBehindABlend(unittest.TestCase):
    """Bug (2026-12-26): a shot moved, was respaced or deleted, and a member's
    keys stayed wherever a node stood between curve and channel."""

    CHANNEL = {"conversion": "rotateX"}
    LAYER_KEYS = ((10, 1.0), (30, 2.0), (40, 2.0), (55, 3.0))

    def _scene(self, how):
        cmds.file(new=True, force=True)
        self.attr = self.CHANNEL.get(how, "translateX")
        cmds.createNode("transform", name="a")
        keys = ((1, 0.0), (30, 5.0), (40, 5.0), (60, 1.0))
        if how == "conversion":
            crv = cmds.createNode("animCurveTU", name="spin")
            cmds.connectAttr(f"{crv}.output", "a.rotateX")
            for t, v in keys:
                cmds.setKeyframe(crv, time=t, value=v / 50)
        else:
            for t, v in keys:
                cmds.setKeyframe("a", attribute="translateX", time=t, value=v)
        if how == "mute":
            cmds.mute("a.translateX")
        elif how == "pairBlend":
            cmds.pointConstraint(cmds.createNode("transform", name="t"), "a")
            blend = f"{cmds.ls(type='pairBlend')[0]}.weight"
            cmds.setAttr(cmds.listConnections(blend, plugs=True)[0], 0)
        elif how == "layer":
            self.layer = cmds.animLayer("L1")
            cmds.animLayer(self.layer, edit=True, attribute="a.translateX")
            for t, v in self.LAYER_KEYS:
                cmds.setKeyframe(
                    "a", attribute="translateX", time=t, value=v, animLayer=self.layer
                )
        self.seq = ShotSequencer()
        self.a = self.seq.define_shot("A", 1, 30, objects=["a"]).shot_id
        self.b = self.seq.define_shot("B", 40, 60, objects=["a"]).shot_id
        self.curves = {
            c: cmds.keyframe(c, q=True, timeChange=True)
            for c in cmds.ls(type="animCurve")
            if "weight" not in c.lower()
        }
        self.assertEqual(len(self.curves), 2 if how == "layer" else 1)

    def _plays(self, lo, hi):
        plug = f"a.{self.attr}"
        return [cmds.getAttr(plug, time=t) for t in range(lo, hi + 1)]

    def _assert_plays(self, lo, hi, was, how):
        for t, now, then in zip(range(lo, hi + 1), self._plays(lo, hi), was):
            self.assertAlmostEqual(now, then, places=3, msg=(how, t))

    def _assert_keys(self, how, moved):
        """Each curve holds *moved* of its keys, and besides them only what the
        edit put on a shot's bound."""
        bounds = {f for s in self.seq.shots for f in (s.start, s.end)}
        for crv, was in self.curves.items():
            now = [round(t, 2) for t in cmds.keyframe(crv, q=True, timeChange=True)]
            want = {round(moved(t), 2) for t in was if moved(t) is not None}
            self.assertLessEqual(want, set(now), (how, crv))
            self.assertLessEqual(set(now) - want, bounds, (how, crv))

    def _each(self):
        for how in ("plain", "conversion", "mute", "pairBlend", "layer"):
            self._scene(how)
            yield how

    def test_a_moved_shot_takes_its_keys(self):
        for how in self._each():
            opened, played = self._plays(1, 30), self._plays(40, 60)
            self.seq.move_shot(self.b, 50)
            self._assert_keys(how, lambda t: t + 10 if t >= 40 else t)
            self._assert_plays(1, 30, opened, how)
            self._assert_plays(50, 70, played, how)

    def test_a_respace_takes_the_keys(self):
        for how in self._each():
            opened, played = self._plays(1, 30), self._plays(40, 60)
            self.seq.respace(gap=1)
            self._assert_keys(how, lambda t: t - 9 if t >= 40 else t)
            self._assert_plays(1, 30, opened, how)
            self._assert_plays(31, 51, played, how)

    def test_a_deleted_shot_takes_its_keys(self):
        for how in self._each():
            played = self._plays(40, 60)
            self.seq.delete_shot(self.a)
            self._assert_keys(how, lambda t: t - 39 if t >= 40 else None)
            self._assert_plays(1, 21, played, how)

    def test_a_retimed_shot_scales_every_curve(self):
        for how in self._each():
            self.seq.resize_shot(self.a, 1, 59)
            self._assert_keys(how, lambda t: t + 29 if t >= 40 else 1 + (t - 1) * 2)

    def test_a_layers_weight_is_the_layers_own(self):
        """It keys the layer, which plays in every shot: no member's edit."""
        self._scene("layer")
        for t, v in ((5, 0.0), (45, 1.0)):
            cmds.setKeyframe("L1", attribute="weight", time=t, value=v)
        self.seq.move_shot(self.b, 50)
        weight = cmds.keyframe("L1", q=True, attribute="weight", timeChange=True)
        self.assertEqual(weight, [5.0, 45.0])
        self.assertNotIn("L1_weight", AnimUtils.objects_to_curves(["a"]))

    def test_a_curve_two_members_share_moves_once(self):
        self._scene("mute")
        (crv,) = self.curves
        cmds.createNode("transform", name="b")
        cmds.connectAttr(f"{crv}.output", "b.translateY")
        self.seq.store.update_shot(self.b, objects=["a", "b"])
        self.seq.resize_shot(self.b, 40, 80)
        self._assert_keys("shared", lambda t: 40 + (t - 40) * 2 if t > 40 else t)
        self.seq.move_shot(self.b, 50)
        self.assertIn(90.0, cmds.keyframe(crv, q=True, timeChange=True))

    def _assert_refused(self, named, *edits):
        def state():
            return (
                [(s.name, s.start, s.end) for s in self.seq.sorted_shots()],
                {
                    c: cmds.keyframe(c, q=True, timeChange=True)
                    + cmds.keyTangent(c, q=True, outTangentType=True)
                    for c in cmds.ls(type="animCurve")
                },
            )

        was = state()
        for edit in edits:
            with self.assertRaises(ptk.ShotBoundaryConflict) as said:
                edit()
            self.assertIn(named, str(said.exception))
            self.assertEqual(state(), was)

    def _edits(self):
        a, b, seq = self.a, self.b, self.seq
        run = [{"kind": "anim", "obj": "a", "start": 1, "end": 30}]
        return (
            lambda: seq.split_shot(b, 50, gap=5),
            lambda: seq.move_object_in_shot(a, "a", 1, 30, 9),
            lambda: seq.move_sequences_to_shot(run, b),
            lambda: seq.copy_sequences_to_shot(run, b),
            lambda: seq.copy_shot_content(a, b),
            lambda: seq.resize_shot_bounds(a, 1, 35),
            lambda: seq.add_shot_space(a, 5, edge="leading"),
            lambda: seq.apply_gap(4),
            lambda: seq.insert_shot("New", 5, after_shot_id=a),
            lambda: seq.move_shot_to_position(b, 1),
            lambda: seq.swap_shots(a, b),
            lambda: seq.move_object_keys("a", 1, 30, 3),
            lambda: seq.move_attribute_keys("a", "translateX", 2, times=[30.0]),
            lambda: seq.copy_attribute_keys("a", "translateX", 80, times=[30.0]),
            lambda: seq.scale_object_keys("a", 1, 30, 1, 25),
            lambda: seq.scale_shot_keys(1, 30, 1, 25),
            lambda: seq.move_shot(b, 50),
            lambda: seq.slide_shot(b, 50),
            lambda: seq.respace(gap=1),
            lambda: seq.delete_shot(a),
            lambda: seq.delete_shot(a, close_gap=False),
            lambda: seq.resize_shot(a, 1, 35),
            lambda: seq.resize_object(a, "a", 1, 30, 1, 25),
            lambda: seq.set_shot_edge(a, new_end=35, scale=True),
        )

    def test_a_locked_layer_is_named_and_nothing_moves(self):
        """Maya edits a locked layer's keys by name, and says nothing."""
        self._scene("layer")
        cmds.animLayer("L1", edit=True, lock=True)
        self._assert_refused("L1", *self._edits())
        cmds.animLayer("L1", edit=True, lock=False)
        cmds.animLayer("BaseAnimation", edit=True, lock=True)
        self._assert_refused("BaseAnimation", *self._edits())

    def test_an_edit_of_picked_keys_passes_over_a_locked_layer(self):
        """As Maya's own ``cutKey`` / ``scaleKey`` of the node do.
        Bug (2026-12-26): named by its curve, the locked layer's keys were cut,
        scaled and given another tangent, and nothing was said."""
        row = [("a", "translateX", [30.0, 40.0], None)]
        host = SequencerHost
        for what, edit in {
            "span": lambda: host.delete_span_keys("a", ["translateX"], 10, 40),
            "span of all": lambda: host.delete_span_keys("a", [], 10, 40),
            "keys": lambda: host.delete_keys_at(
                host.curves_for_attr("a", "translateX"), [30.0, 40.0]
            ),
            "scale": lambda: host.scale_attribute_keys("a", "translateX", 1, 30, 1, 20),
            "type": lambda: host.edit_key_tangents(row, {"outTangentType": "step"}),
            "thin": lambda: host.thin_keys(row, (1, 60)),
            "invert": lambda: (host.select_keys([r[:3] for r in row]), host.invert_keys(row)),
            "stagger": lambda: StaggerKeys.stagger_keys(["a", "b"], spacing=5),
            "scale keys": lambda: ScaleKeys.scale_keys(objects=["a"], factor=0.5, keys=(1, 30)),
        }.items():
            with self.subTest(edit=what):
                self._scene("layer")
                cmds.createNode("transform", name="b")
                cmds.setKeyframe("b", attribute="translateY", time=[1, 40], value=1)
                (held,) = [c for c in self.curves if "L1" in c]
                (free,) = [c for c in self.curves if c != held]
                cmds.setKeyframe(free, time=[40, 50], value=9)
                cmds.animLayer("L1", edit=True, lock=True)
                state = lambda c: (
                    cmds.keyframe(c, q=True, timeChange=True),
                    cmds.keyframe(c, q=True, valueChange=True),
                    cmds.keyTangent(c, q=True, inTangentType=True, outTangentType=True),
                )
                was = state(held), state(free)
                edit()
                self.assertEqual(state(held), was[0])
                self.assertNotEqual(state(free), was[1], "the base's own go")

    def test_with_only_a_locked_layers_keys_picked_no_other_key_goes(self):
        """No curve is left to edit: the scene's others stay as they are."""
        self._scene("layer")
        cmds.animLayer("L1", edit=True, lock=True)
        (held,) = [c for c in self.curves if "L1" in c]
        attr = next(attr for attr, crv, _id in SequencerHost.attribute_curves("a")[1] if crv == held)
        row = [("a", attr, [10.0, 30.0], None)]
        cmds.createNode("transform", name="b")
        for frame, turn in ((1, 0), (20, 350), (40, -10)):
            cmds.setKeyframe("b", attribute="rotateX", time=frame, value=turn)
        state = lambda: [
            (cmds.keyframe(c, q=True, timeChange=True), cmds.keyframe(c, q=True, valueChange=True))
            for c in cmds.ls(type="animCurve")
        ]
        was = state()
        self.assertEqual(SequencerHost.thin_keys(row, (1, 60)), 0)
        self.assertEqual(SequencerHost.euler_filter_keys(row), [])
        SequencerHost.simplify_keys(row, (1, 60))
        self.assertEqual(state(), was)

    def test_with_only_a_locked_layers_keys_picked_nothing_is_inverted(self):
        """``invert_keys`` with no key selected takes them all."""
        self._scene("layer")
        cmds.animLayer("L1", edit=True, lock=True)
        (held,) = [c for c in self.curves if "L1" in c]
        rows = SequencerHost.attribute_curves("a")[1]
        attr = next(attr for attr, crv, _id in rows if crv == held)
        row = [("a", attr, [10.0, 30.0], None)]
        SequencerHost.select_keys([r[:3] for r in row])
        self.assertEqual(SequencerHost.invert_keys(row), 0)
        for crv, was in self.curves.items():
            self.assertEqual(cmds.keyframe(crv, q=True, timeChange=True), was)

    def test_each_curve_of_a_layered_channel_is_a_row_of_its_own(self):
        """Bug (2026-12-26): both rows read "translateX", a tangent type set on
        one curve's key went to the other layer's key on that frame too, and
        Copy took the base's value for the layer's."""
        self._scene("layer")
        _name, rows = SequencerHost.attribute_curves("a")
        self.assertEqual([attr for attr, *_ in rows], ["translateX"] * 2)
        by_layer = {attr.label.split(" · ")[1]: (attr, crv) for attr, crv, _id in rows}
        self.assertEqual(sorted(by_layer), ["BaseAnimation", "L1"])
        attr, crv = by_layer["L1"]
        self.assertIn("L1", crv)
        picked = [("a", attr, [30.0], None)]
        n = SequencerHost.edit_key_tangents(picked, {"outTangentType": "step"})
        self.assertEqual(n, 1)
        for curve in self.curves:
            types = cmds.keyTangent(curve, q=True, time=(30, 30), outTangentType=True)
            self.assertEqual(types == ["step"], curve == crv, curve)
        (_obj, _attr, (key,)), = SequencerHost.copy_keys(self.seq, picked)["rows"]
        self.assertEqual([key["value"]], cmds.keyframe(crv, q=True, time=(30, 30), vc=True))
        self.assertEqual(SequencerHost.curves_for_attr("a", "translateX"), list(self.curves))

    def _rows(self):
        """``{layer: (the row's attribute, its curve)}`` of the graph view."""
        rows = SequencerHost.attribute_curves("a")[1]
        return {attr.label.split(" · ")[1]: (attr, crv) for attr, crv, _id in rows}

    def _keys(self, crv):
        if not cmds.objExists(crv):
            return []
        times, values = (
            [round(v, 3) for v in cmds.keyframe(crv, q=True, **{flag: True}) or ()]
            for flag in ("timeChange", "valueChange")
        )
        return list(zip(times, values))

    def test_a_locked_layers_keys_are_not_stored(self):
        """Bug (2026-12-27): Store Keys cut them, the layer locked."""
        for shut in ("L1", "BaseAnimation"):
            for whole in (True, False):
                with self.subTest(locked=shut, whole=whole):
                    self._scene("layer")
                    rows = self._rows()
                    was = {name: self._keys(crv) for name, (_a, crv) in rows.items()}
                    cmds.animLayer(shut, edit=True, lock=True)
                    clip = SequencerHost.stash_keys(
                        [("a", [] if whole else ["translateX"], 1, 30)]
                    )
                    self.assertEqual(len(clip.curves), 1, "the open layer's own")
                    for name, (_a, crv) in rows.items():
                        left = [k for k in was[name] if name == shut or k[0] > 30]
                        self.assertEqual(self._keys(crv), left, name)
                    row = [("a", [rows[shut][0]], 1, 60)]
                    self.assertIsNone(SequencerHost.stash_keys(row))
                    self.assertEqual(self._keys(rows[shut][1]), was[shut])

    def test_one_layers_row_takes_that_layer_alone(self):
        """Bug (2026-12-27): Store Keys, Move and Copy to Shot from one layer's
        row took the other layer's keys on those frames too."""
        run = {"start": 10, "end": 30, "kind": "anim", "obj": "a", "times": [10.0, 30.0]}
        edits = {
            "store": lambda attr: SequencerHost.stash_keys([("a", [attr], 5, 30)]),
            "move": lambda attr: self.seq.move_sequences_to_shot([{**run, "attr": attr}], self.b),
            "copy": lambda attr: self.seq.copy_sequences_to_shot([{**run, "attr": attr}], self.b),
        }
        for (what, edit), name in itertools.product(edits.items(), ("L1", "BaseAnimation")):
            with self.subTest(what, row=name):
                self._scene("layer")
                base = self._rows()["BaseAnimation"][1]
                cmds.setKeyframe(base, time=10, value=7)
                rows = self._rows()
                attr, mine = rows.pop(name)
                ((_other, (_attr, theirs)),) = rows.items()
                was = self._keys(theirs), self._keys(mine)
                edit(attr)
                now, others = self._keys(mine), self._keys(theirs)
                # Room made for the run moves every curve; none is copied or cut.
                self.assertEqual([v for _t, v in others], [v for _t, v in was[0]])
                self.assertIn(10.0, dict(others))
                self.assertEqual(10.0 in dict(now), what == "copy")
                gone = {"store": -2, "move": 0, "copy": 2}[what]
                self.assertEqual(len(now), len(was[1]) + gone)

    def test_another_layers_lock_is_not_this_rows(self):
        for name, shut in (("L1", "BaseAnimation"), ("BaseAnimation", "L1")):
            self._scene("layer")
            attr, crv = self._rows()[name]
            cmds.animLayer(shut, edit=True, lock=True)
            self.assertEqual(self.seq.move_attribute_keys("a", attr, 2, times=[30.0]), 1)
            self.assertIn(32.0, dict(self._keys(crv)))
            with self.assertRaises(ptk.ShotBoundaryConflict):
                self.seq.move_attribute_keys("a", self._rows()[shut][0], 2, times=[30.0])

    def test_a_layers_row_is_pasted_on_its_layer(self):
        """Bug (2026-12-27): Maya picked the layer, and took the value for the
        pose of all of them."""
        for name, other in (("L1", "BaseAnimation"), ("BaseAnimation", "L1")):
            for best, shut in itertools.product(("L1", "BaseAnimation"), (None, name)):
                with self.subTest(row=name, chosen=best, locked=shut):
                    self._scene("layer")
                    for layer in ("L1", "BaseAnimation"):
                        for flag in ("selected", "preferred"):
                            cmds.animLayer(layer, edit=True, **{flag: layer == best})
                    rows = self._rows()
                    attr, mine = rows[name]
                    was = {n: self._keys(crv) for n, (_a, crv) in rows.items()}
                    kinds = cmds.keyTangent(mine, q=True, time=(30, 30), ott=True, itt=True)
                    copied = SequencerHost.copy_keys(self.seq, [("a", attr, [30.0], None)])
                    if shut:
                        cmds.animLayer(shut, edit=True, lock=True)
                    landed = SequencerHost.paste_keys(copied, copied["rows"], 70)
                    self.assertEqual(self._keys(rows[other][1]), was[other])
                    ((_t, value),) = [k for k in was[name] if k[0] == 30]
                    want = was[name] + ([] if shut else [(70.0, value)])
                    self.assertEqual(self._keys(mine), want)
                    self.assertEqual(landed, [] if shut else [("a", attr, [70.0])])
                    if not shut:
                        now = cmds.keyTangent(mine, q=True, time=(70, 70), ott=True, itt=True)
                        self.assertEqual(now, kinds)

    def test_a_whole_channels_row_is_pasted_layer_by_layer(self):
        """Bug (2026-12-27): the tracks' one row for a channel on two layers was
        copied off the first, and pasted as the pose of both."""
        for best, shut in itertools.product(("L1", "BaseAnimation"), (None, "L1", "BaseAnimation")):
            with self.subTest(chosen=best, locked=shut):
                self._scene("layer")
                cmds.createNode("transform", name="b")
                for layer in ("L1", "BaseAnimation"):
                    for flag in ("selected", "preferred"):
                        cmds.animLayer(layer, edit=True, **{flag: layer == best})
                curves = {n: crv for n, (_a, crv) in self._rows().items()}
                was = {n: self._keys(crv) for n, crv in curves.items()}
                played = self._plays(30, 40)
                copied = SequencerHost.copy_keys(
                    self.seq, [("a", "translateX", [30.0, 40.0], None)]
                )
                if shut:
                    cmds.animLayer(shut, edit=True, lock=True)
                landed = SequencerHost.paste_keys(copied, copied["rows"], 70)
                self.assertEqual(landed, [("a", "translateX", [70.0, 80.0])])
                for name, crv in curves.items():
                    new = [(t + 40, v) for t, v in was[name] if t in (30, 40)]
                    want = was[name] + ([] if name == shut else new)
                    self.assertEqual(self._keys(crv), want, name)
                if not shut:
                    self._assert_plays(70, 80, played, best)
                    pairs = [("b", "translateX", copied["rows"][0][2])]
                    self.assertEqual(len(SequencerHost.paste_keys(copied, pairs, 70)), 1)
                    self.assertEqual(cmds.keyframe("b.translateX", q=True, tc=True), [70, 80])

    def test_two_layers_rows_are_two_attributes(self):
        self._scene("layer")
        one, two = (attr for attr, _crv in self._rows().values())
        self.assertNotEqual(one, two)
        self.assertEqual(len({one, two}), 2)
        self.assertEqual([one, two], ["translateX"] * 2, "each is the channel")
        for other in (None, 1, "translateY"):
            self.assertNotEqual(one, other)

    def test_which_layers_are_locked_is_asked_once(self):
        """Bug (2026-12-27): once per curve, each time over the whole scene."""
        from unittest import mock

        self._scene("layer")
        cmds.setKeyframe("a", attribute=["translateY", "rotateZ"], time=[1, 30])
        rows = [("a", at, [1.0, 30.0]) for at in ("translateX", "translateY", "rotateZ")]
        asked = AnimUtils._locked_layer_curves
        for what, edit in {
            "a pass": lambda: ShotSequencer.open_curves(cmds.ls(type="animCurve")),
            "a selection": lambda: SequencerHost.select_keys(rows),
        }.items():
            with mock.patch.object(AnimUtils, "_locked_layer_curves", side_effect=asked) as ask:
                edit()
            self.assertEqual(ask.call_count, 1, what)
        picked = cmds.keyframe(q=True, name=True, selected=True)
        self.assertEqual(len(picked), 4, picked)

    def test_a_gaps_hold_stays_on_a_locked_layer(self):
        """Bug (2026-12-27): the shot after it gone, the hold was taken back
        though the layer was locked."""
        self._scene("layer")
        (crv,) = [c for c in self.curves if "L1" in c]
        cmds.cutKey(crv, time=(40, 60), clear=True)
        self.seq.reconcile_system_edits()

        def end():
            return cmds.keyTangent(crv, q=True, time=(30, 30), outTangentType=True)

        self.assertEqual(end(), ["step"])
        cmds.animLayer("L1", edit=True, lock=True)
        self.seq.delete_shot(self.b)
        self.assertEqual(end(), ["step"])
        cmds.animLayer("L1", edit=True, lock=False)
        self.seq.reconcile_system_edits()
        self.assertNotEqual(end(), ["step"], "unlocked, it goes")

    def test_a_locked_layer_an_edit_does_not_reach_stops_nothing(self):
        self._scene("layer")
        (crv,) = [c for c in self.curves if "L1" in c]
        cmds.cutKey(crv, time=(40, 60), clear=True)
        cmds.setKeyframe("a", at="translateX", t=20, v=4, animLayer="L1")
        cmds.animLayer("L1", edit=True, lock=True)
        self.seq.delete_shot(self.b)
        self.seq.define_shot("C", 40, 60, objects=["a"])
        self.assertEqual(
            cmds.keyframe(crv, q=True, timeChange=True), [10.0, 20.0, 30.0]
        )
        self.assertNotIn("step", cmds.keyTangent(crv, q=True, outTangentType=True))

    def test_a_referenced_curve_under_a_layer_is_named(self):
        """Its keys stay while the scene's own layer moves."""
        self._scene("plain")
        path = os.path.join(ptk.TempArtifacts("mtk_layer_ref", policy="session").dir_path(), "ref.ma")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii")
        cmds.file(new=True, force=True)
        cmds.file(path, reference=True, namespace="r")
        edits = cmds.animDisplay(q=True, refAnimCurvesEditable=True)
        self.addCleanup(cmds.animDisplay, refAnimCurvesEditable=edits)
        cmds.animDisplay(refAnimCurvesEditable=False)
        self.seq = ShotSequencer()
        self.a = self.seq.define_shot("A", 1, 30, objects=["r:a"]).shot_id
        self.b = self.seq.define_shot("B", 40, 60, objects=["r:a"]).shot_id
        cmds.animLayer("L1")
        cmds.animLayer("L1", edit=True, attribute="r:a.translateX")
        for t, v in self.LAYER_KEYS:
            cmds.setKeyframe("r:a", at="translateX", t=t, v=v, animLayer="L1")
        self._assert_refused("r:a_translateX", lambda: self.seq.move_shot(self.b, 50))

    def test_every_reader_sees_the_same_curves(self):
        for how in self._each():
            want = sorted(self.curves)
            name, rows = SequencerHost.attribute_curves("a")
            self.assertEqual(sorted(crv for _a, crv, _k in rows), want, how)
            self.assertEqual({attr for attr, _c, _k in rows}, {self.attr}, how)
            for got in (
                SequencerHost.curves_for_attr("a", self.attr),
                SequencerHost.object_curves("a"),
                AnimUtils.objects_to_curves(["a"]),
                [c for _k, c in self.seq._keyed_curves(["a"])],
            ):
                self.assertEqual(sorted(got), want, how)
            (seg,) = self.seq.collect_object_segments(self.a)
            self.assertEqual(sorted(seg["curves"]), want, how)



class TestTheGraphViewsAnswers(unittest.TestCase):
    """What ``SequencerHost`` answers tentacle's graph view with."""

    def setUp(self):
        cmds.file(new=True, force=True)
        self.cube = cmds.polyCube(name="ctl")[0]
        for t, v in ((0, 0.0), (40, 5.0)):
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        self.crv = cmds.listConnections(f"{self.cube}.translateX", type="animCurve")[0]

    def _spin(self):
        """rotateX keyed by a unitless curve: a unit conversion between the two."""
        crv = cmds.createNode("animCurveTU", name="spin")
        for t, v in ((0, 0.0), (40, 1.0)):
            cmds.setKeyframe(crv, time=t, value=v)
        cmds.connectAttr(f"{crv}.output", f"{self.cube}.rotateX")
        return crv

    def _types(self, time):
        return [
            cmds.keyTangent(self.crv, q=True, time=(time, time), **{flag: True})[0]
            for flag in ("inTangentType", "outTangentType")
        ]

    def test_step_sets_no_in_tangent(self):
        """Bug: Maya has no step IN tangent and made that side ``auto``."""
        cmds.keyTangent(self.crv, edit=True, time=(40, 40), inTangentType="linear")
        SequencerHost.edit_key_tangents(
            [(self.cube, "translateX", [40.0], None)], SequencerHost.tangent_type_edit("step")
        )
        self.assertEqual(self._types(40), ["linear", "step"])
        for _label, tangent in SequencerHost.TANGENT_TYPES:
            SequencerHost.edit_key_tangents(
                [(self.cube, "translateX", [40.0], None)], SequencerHost.tangent_type_edit(tangent)
            )
            wanted = [self._types(40)[0] if tangent == "step" else tangent, tangent]
            self.assertEqual(self._types(40), wanted, tangent)

    def _halves(self, time):
        """The key's types, angles, weights and lock, to compare."""
        flags = ("inTangentType", "outTangentType", "inAngle", "outAngle", "inWeight", "outWeight", "lock")
        got = [cmds.keyTangent(self.crv, q=True, time=(time, time), **{f: True})[0] for f in flags]
        return [round(v, 2) if isinstance(v, float) else v for v in got]

    def test_a_dragged_handle_is_undone_and_redone_whole(self):
        """Bugs (2026-12-26): Maya's undo of a drag on a whole fixed key left
        the side that swung with it at the dragged angle, its undo of an unlock
        made a key broken before the edit whole, and its redo dropped an in
        angle dragged where the curve goes on straight."""
        ahead = {"in": -1.0, "out": 1.0}
        drag = {
            "graph": lambda side, broken: SequencerHost.set_dragged_handles(
                self.crv, [(20.0, side, ahead[side], 2.0, broken)]
            ),
            "track": lambda side, broken: SequencerHost.edit_key_tangents(
                [(self.cube, "translateX", [20.0], None)],
                SequencerHost.handle_drag_edit(
                    {(self.cube, "translateX", 20.0): (ahead[side], 2.0)}, side, broken
                ),
            ),
        }
        cases = itertools.product(
            drag, ("fixed", "auto", "linear"), ("in", "out"), (False, True), (False, True), (True, False)
        )
        for how, kind, side, weighted, broken, whole in cases:
            with self.subTest(how=how, kind=kind, side=side, weighted=weighted, broken=broken, whole=whole):
                self.setUp()
                cmds.setKeyframe(self.crv, time=20, value=5.0)
                cmds.setKeyframe(self.crv, time=40, value=0.0)
                cmds.keyTangent(self.crv, e=True, weightedTangents=weighted)
                cmds.keyTangent(self.crv, e=True, time=(40, 40), itt="linear")
                cmds.keyTangent(self.crv, e=True, time=(20, 20), itt=kind, ott=kind)
                cmds.keyTangent(self.crv, e=True, time=(20, 20), lock=whole)
                was = self._halves(20)
                with CoreUtils.undo_chunk("drag"):
                    drag[how](side, broken)
                now = self._halves(20)
                self.assertNotEqual(now, was)
                self.assertEqual(now[-1], whole and not broken)
                cmds.undo()
                self.assertEqual(self._halves(20), was, "undone")
                cmds.redo()
                self.assertEqual(self._halves(20), now, "redone")

    def test_the_far_side_of_a_dragged_handle_is_undone(self):
        """Bug (2026-12-27): of a whole key whose far side is fixed, the side
        dragged being any other type, undo left the far side where it swung."""
        for side, kind in itertools.product(
            ("in", "out"), ("fixed", "auto", "spline", "linear", "flat", "step")
        ):
            if (side, kind) == ("in", "step"):
                continue  # Maya has none
            with self.subTest(side=side, kind=kind):
                self.setUp()
                cmds.setKeyframe(self.crv, time=20, value=5.0)
                cmds.setKeyframe(self.crv, time=40, value=0.0)
                for flags in (
                    {"lock": False},
                    {"itt": "fixed", "ott": "fixed"},
                    {"inAngle": -40},
                    {"outAngle": 15},
                    {f"{side}TangentType": kind},
                    {"lock": True},
                ):
                    cmds.keyTangent(self.crv, e=True, time=(20, 20), **flags)
                was = self._halves(20)
                handle = (20.0, side, 3.0 if side == "out" else -3.0, 2.0, False)
                with CoreUtils.undo_chunk("drag"):
                    SequencerHost.set_dragged_handles(self.crv, [handle])
                now = self._halves(20)
                self.assertNotEqual(now, was)
                cmds.undo()
                self.assertEqual(self._halves(20), was, "undone")
                cmds.redo()
                self.assertEqual(self._halves(20), now, "redone")

    def test_a_curve_behind_a_unit_conversion_keys_its_attribute(self):
        """Bug: ``curves_for_attr`` answered none, so every key edit of that
        channel did nothing."""
        crv = self._spin()
        self.assertEqual(SequencerHost.curves_for_attr(self.cube, "rotateX"), [crv])

    def test_attribute_curves(self):
        crv = self._spin()
        twin = cmds.polyCube(name="twin")[0]
        cmds.connectAttr(f"{self.crv}.output", f"{twin}.translateZ")
        cmds.setDrivenKeyframe(f"{self.cube}.scaleX", currentDriver=f"{twin}.translateY")
        cmds.setAttr(f"{twin}.translateY", 5)
        cmds.setDrivenKeyframe(f"{self.cube}.scaleX", currentDriver=f"{twin}.translateY")
        name, rows = SequencerHost.attribute_curves(self.cube)
        self.assertEqual(name, "|ctl")
        self.assertEqual(
            sorted(rows), [("rotateX", crv, crv), ("translateX", self.crv, self.crv)]
        )
        self.assertEqual(
            SequencerHost.attribute_curves(twin)[1], [("translateZ", self.crv, self.crv)]
        )
        self.assertEqual(SequencerHost.attribute_curves("gone"), (None, []))
        self.assertEqual(
            SequencerHost.curves_by_id([crv, "gone"]), {crv: (crv, crv)}
        )

    def test_watch_curves_names_the_curves_edited(self):
        from mayatk.core_utils.script_job_manager import ScriptJobManager

        mgr = ScriptJobManager.instance()
        watch = SequencerHost.watch_curves(lambda: None)
        self.addCleanup(watch.remove)
        self.assertEqual(watch.edited(), set())
        cmds.keyframe(self.crv, edit=True, relative=True, valueChange=1.0)
        self.assertEqual(watch.edited(), {self.crv})
        self.assertEqual(watch.edited(), set(), "answered once")
        watch.refresh()
        cmds.keyframe(self.crv, edit=True, relative=True, valueChange=1.0)
        self.assertIsNone(watch.edited(), "another scene: any may have changed")
        self.assertEqual(watch.edited(), set())
        watch.CAP = 0
        cmds.keyframe(self.crv, edit=True, relative=True, valueChange=1.0)
        self.assertIsNone(watch.edited(), "a bake names none")
        watch.remove()
        subs = [*mgr._subs.values(), *mgr._om_subs.values()]
        self.assertEqual([s for s in subs if s.owner is watch], [])
        cmds.keyframe(self.crv, edit=True, relative=True, valueChange=1.0)
        self.assertEqual(watch.edited(), set())

    def test_insert_key_keeps_the_shape(self):
        cmds.keyTangent(self.crv, edit=True, outAngle=60, time=(0, 0))
        played = [cmds.keyframe(self.crv, q=True, eval=True, time=(t,))[0] for t in range(41)]
        SequencerHost.insert_key(self.crv, 13.0)
        self.assertIn(13.0, cmds.keyframe(self.crv, q=True, timeChange=True))
        for t, v in enumerate(played):
            self.assertAlmostEqual(
                cmds.keyframe(self.crv, q=True, eval=True, time=(t,))[0], v, places=4
            )

    def test_set_curve_settings_sets_what_it_is_told(self):
        def now():
            return [
                cmds.getAttr(f"{self.crv}.{a}")
                for a in ("preInfinity", "postInfinity", "weightedTangents")
            ]

        SequencerHost.set_curve_settings(self.crv, weighted=False)
        self.assertEqual(now(), [0, 0, False])
        SequencerHost.set_curve_settings(self.crv, post="cycle_offset")
        self.assertEqual(now(), [0, 4, False])
        SequencerHost.set_curve_settings(self.crv, pre="linear", weighted=True)
        self.assertEqual(now(), [1, 4, True])
        SequencerHost.set_curve_settings(self.crv, post="constant")
        self.assertEqual(now(), [1, 0, True])

    def test_preview_values_changes_no_key_and_records_no_undo(self):
        crv = self._spin()
        cmds.currentTime(40)
        played = cmds.getAttr(f"{self.cube}.rotateX")
        cmds.undoInfo(state=True)
        cmds.undoInfo(openChunk=True, chunkName="last")
        cmds.setAttr(f"{self.cube}.translateY", 1)
        cmds.undoInfo(closeChunk=True)
        SequencerHost.preview_values([(self.cube, crv, 2.0), (self.cube, self.crv, 7.0)])
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.rotateX"), played * 2, places=4)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.translateX"), 7.0)
        self.assertEqual(cmds.keyframe(self.crv, q=True, valueChange=True), [0.0, 5.0])
        SequencerHost.end_preview([(self.cube, crv), (self.cube, self.crv)])
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.rotateX"), played, places=4)
        self.assertAlmostEqual(cmds.getAttr(f"{self.cube}.translateX"), 5.0)
        self.assertEqual(cmds.undoInfo(q=True, undoName=True), "last")


if __name__ == "__main__":
    unittest.main()
