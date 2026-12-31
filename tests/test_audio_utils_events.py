# !/usr/bin/python
# coding=utf-8
"""Event primitive tests — require a live Maya session.

Covers per-track attr creation, key read/write/shift/remove, the clip writer
(``key_clip``), track lifecycle, and the visibility escape hatch.
"""

import unittest

try:
    import maya.cmds as cmds
except ImportError as exc:
    raise RuntimeError(
        "These tests must run inside a Maya session (standalone or GUI)."
    ) from exc

import pythontk as ptk

from base_test import MayaTkTestCase, make_temp_wav
from mayatk.audio_utils._audio_utils import AudioUtils
from mayatk.node_utils.data_nodes import DataNodes

_events = _schema = _carriers = AudioUtils


class TestAddClip(MayaTkTestCase):
    """``add_clip``: the one-step register-and-key blendertk's ``add_clip`` is."""

    def test_registers_the_path_and_keys_the_span(self):
        track = _events.add_clip("C:/audio/Foot Step.wav", 10, frame_end=30)
        self.assertEqual(track, "foot_step")  # normalized from the file's stem
        self.assertEqual(_events.get_path(track), "C:/audio/Foot Step.wav")
        self.assertEqual(
            [(e.start, e.stop) for e in _events.read_events(track)], [(10.0, 30.0)]
        )

    def test_a_name_and_no_end_play_through(self):
        track = _events.add_clip("C:/audio/x.wav", 5, name="Boom!")
        self.assertEqual(track, "boom")
        self.assertEqual(
            [(e.start, e.stop) for e in _events.read_events(track)], [(5.0, None)]
        )

    def test_an_end_at_or_before_the_start_writes_no_stop(self):
        track = _events.add_clip("C:/audio/x.wav", 5, name="hit", frame_end=5)
        self.assertEqual(
            [(e.start, e.stop) for e in _events.read_events(track)], [(5.0, None)]
        )


class TestEnsureTrackAttr(MayaTkTestCase):
    def test_creates_carrier_if_missing(self):
        self.assertFalse(cmds.objExists(_schema.CARRIER_NODE))
        _events.ensure_track_attr("footstep")
        self.assertTrue(cmds.objExists(_schema.CARRIER_NODE))

    def test_creates_attr_with_prefix(self):
        _events.ensure_track_attr("footstep")
        self.assertTrue(
            cmds.attributeQuery(
                "audio_clip_footstep",
                node=_schema.CARRIER_NODE,
                exists=True,
            )
        )

    def test_idempotent(self):
        first = _events.ensure_track_attr("footstep")
        second = _events.ensure_track_attr("footstep")
        self.assertEqual(first, second)
        # Should still be a single attr.
        attrs = _carriers.list_track_attrs(_schema.CARRIER_NODE)
        self.assertEqual(attrs.count("audio_clip_footstep"), 1)

    def test_attr_is_enum(self):
        _events.ensure_track_attr("footstep")
        labels = cmds.attributeQuery(
            "audio_clip_footstep",
            node=_schema.CARRIER_NODE,
            listEnum=True,
        )
        self.assertIsNotNone(labels)
        # Per-track enum label is "off:on" — the track_id ("footstep") lives
        # in the attribute name itself (audio_clip_footstep), not the enum.
        self.assertIn("off", labels[0])
        self.assertIn("on", labels[0])

    def test_rejects_invalid_track_id(self):
        with self.assertRaises(ValueError):
            _events.ensure_track_attr("BadId")

    def test_an_older_carrier_gets_its_keep_alive_before_it_is_keyed(self):
        """A scene saved before the keep-alive has a ``data_internal`` without
        it, and the keep-alive was wired only when the carrier was CREATED.
        Keyed there, a track's curve became the carrier's only input, and
        deleting the last one deleted the carrier with every record on it.
        Added: 2026-09-18
        """
        from mayatk.node_utils.data_nodes import DataNodes

        node = cmds.createNode("network", name=DataNodes.INTERNAL)  # pre-keep-alive
        cmds.addAttr(node, longName="probe_record", dataType="string")
        cmds.setAttr(f"{node}.probe_record", "RECORD", type="string")
        _events.write_key("footstep", 10, value=1)
        curves = cmds.listConnections(
            f"{_schema.CARRIER_NODE}.audio_clip_footstep", type="animCurve"
        )
        self.assertTrue(curves, "precondition: the track is keyed through a curve")
        cmds.delete(curves)
        self.assertTrue(cmds.objExists(_schema.CARRIER_NODE), "carrier deleted")
        self.assertEqual(cmds.getAttr(f"{_schema.CARRIER_NODE}.probe_record"), "RECORD")


class TestHasTrack(MayaTkTestCase):
    def test_returns_false_without_carrier(self):
        self.assertFalse(_events.has_track("footstep"))

    def test_returns_true_after_create(self):
        _events.ensure_track_attr("footstep")
        self.assertTrue(_events.has_track("footstep"))

    def test_returns_false_for_other_track(self):
        _events.ensure_track_attr("footstep")
        self.assertFalse(_events.has_track("jump"))


class TestListTracks(MayaTkTestCase):
    def test_empty_when_no_carrier(self):
        self.assertEqual(_events.list_tracks(), [])

    def test_lists_tracks_sorted(self):
        for tid in ("zebra", "alpha", "mango"):
            _events.ensure_track_attr(tid)
        self.assertEqual(_events.list_tracks(), ["alpha", "mango", "zebra"])


class TestWriteReadKeys(MayaTkTestCase):
    def test_write_creates_key(self):
        _events.write_key("footstep", frame=10, value=1)
        keys = _events.read_keys("footstep")
        self.assertEqual(len(keys), 1)
        self.assertAlmostEqual(keys[0][0], 10.0)
        self.assertAlmostEqual(keys[0][1], 1.0)

    def test_write_multiple_sorted(self):
        _events.write_key("footstep", frame=30, value=1)
        _events.write_key("footstep", frame=10, value=1)
        _events.write_key("footstep", frame=20, value=0)
        keys = _events.read_keys("footstep")
        frames = [f for f, _ in keys]
        self.assertEqual(frames, [10.0, 20.0, 30.0])

    def test_write_auto_creates_attr(self):
        self.assertFalse(_events.has_track("ambient"))
        _events.write_key("ambient", frame=5)
        self.assertTrue(_events.has_track("ambient"))

    def test_read_keys_empty_for_missing_track(self):
        self.assertEqual(_events.read_keys("missing"), [])


class TestReadEvents(MayaTkTestCase):
    def test_paired_start_stop(self):
        _events.write_key("voice", frame=10, value=1)
        _events.write_key("voice", frame=30, value=0)
        events = _events.read_events("voice")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].start, 10.0)
        self.assertEqual(events[0].stop, 30.0)

    def test_start_only_has_none_stop(self):
        _events.write_key("voice", frame=10, value=1)
        events = _events.read_events("voice")
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0].stop)

    def test_multiple_starts_without_stops(self):
        _events.write_key("voice", frame=10, value=1)
        _events.write_key("voice", frame=50, value=1)
        events = _events.read_events("voice")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].start, 10.0)
        self.assertIsNone(events[0].stop)
        self.assertEqual(events[1].start, 50.0)
        self.assertIsNone(events[1].stop)


class TestRemoveKey(MayaTkTestCase):
    def test_remove_existing(self):
        _events.write_key("footstep", frame=10)
        self.assertTrue(_events.remove_key("footstep", frame=10))
        self.assertEqual(_events.read_keys("footstep"), [])

    def test_remove_missing_returns_false(self):
        _events.write_key("footstep", frame=10)
        self.assertFalse(_events.remove_key("footstep", frame=20))

    def test_remove_on_nonexistent_track(self):
        self.assertFalse(_events.remove_key("ghost", frame=10))


class TestShiftKeysInRange(MayaTkTestCase):
    def test_shifts_keys_in_range(self):
        _events.write_key("footstep", frame=10)
        _events.write_key("footstep", frame=20)
        _events.write_key("footstep", frame=30)
        shifted = _events.shift_keys_in_range(old_start=15, old_end=25, delta=100)
        self.assertIn("footstep", shifted)
        frames = [f for f, _ in _events.read_keys("footstep")]
        self.assertIn(10.0, frames)
        self.assertIn(120.0, frames)  # 20 + 100
        self.assertIn(30.0, frames)

    def test_noop_for_zero_delta(self):
        _events.write_key("footstep", frame=10)
        self.assertEqual(_events.shift_keys_in_range(0, 100, 0), [])

    def test_restrict_to_specific_tracks(self):
        _events.write_key("foot", frame=10)
        _events.write_key("jump", frame=10)
        shifted = _events.shift_keys_in_range(
            old_start=5, old_end=15, delta=50, track_ids=["foot"]
        )
        self.assertEqual(shifted, ["foot"])
        self.assertEqual([f for f, _ in _events.read_keys("foot")], [60.0])
        self.assertEqual([f for f, _ in _events.read_keys("jump")], [10.0])

    def test_no_shift_outside_range(self):
        _events.write_key("footstep", frame=100)
        shifted = _events.shift_keys_in_range(0, 50, 10)
        self.assertEqual(shifted, [])
        self.assertEqual([f for f, _ in _events.read_keys("footstep")], [100.0])

    def test_shift_preserves_keys_when_new_positions_collide_with_old(self):
        """Bug: Phase 2 cut was destroying newly-placed keys when the new
        frame positions coincided with old frames still to be cut.

        Example: keys at [10, 20, 30], delta=+10 → new keys should be at
        [20, 30, 40].  Phase 2 must not cut positions 20 and 30 because
        they now hold the freshly-written keys.
        """
        _events.write_key("footstep", frame=10)
        _events.write_key("footstep", frame=20)
        _events.write_key("footstep", frame=30)
        shifted = _events.shift_keys_in_range(old_start=0, old_end=40, delta=10)
        self.assertIn("footstep", shifted)
        frames = sorted(f for f, _ in _events.read_keys("footstep"))
        self.assertEqual(frames, [20.0, 30.0, 40.0])

    def test_shift_preserves_keys_negative_delta_collision(self):
        """Mirror case: keys at [20, 30, 40], delta=-10 → [10, 20, 30]."""
        _events.write_key("footstep", frame=20)
        _events.write_key("footstep", frame=30)
        _events.write_key("footstep", frame=40)
        shifted = _events.shift_keys_in_range(old_start=0, old_end=50, delta=-10)
        self.assertIn("footstep", shifted)
        frames = sorted(f for f, _ in _events.read_keys("footstep"))
        self.assertEqual(frames, [10.0, 20.0, 30.0])

    def _clips(self, *clips):
        for on, off in clips:
            _events.write_key("voice", on, 1)
            _events.write_key("voice", off, 0)

    def _shift(self, lo, hi, delta, **kwargs):
        _events.shift_keys_in_range(lo, hi, delta, **kwargs)
        return [(e.start, e.stop) for e in _events.read_events("voice")]

    def test_a_clip_moves_with_its_start(self):
        """Bug (2026-12-26): the end of a clip that reached into the range
        moved alone, so the clip was cut short, drawn out, or gone."""
        self._clips((60, 71))
        self.assertEqual(self._shift(71, 101, -4), [(60.0, 71.0)])
        self.assertEqual(self._shift(71, 101, -11), [(60.0, 71.0)])
        self.assertEqual(self._shift(50, 65, 10), [(70.0, 81.0)], "its end too")

    def test_a_clip_landing_in_another_keeps_its_own_end(self):
        """The one that starts later cuts the other short, as a key does."""
        self._clips((60, 75), (80, 90))
        ledger = ptk.ShotEditLedger()
        curve = _events.track_curve("voice")
        for t in (75, 80, 90):
            ledger.record_authored(curve, t, 1, "set_clip", "voice")
        self.assertEqual(
            self._shift(80, 101, -10, ledger=ledger), [(60.0, None), (70.0, 80.0)]
        )
        self.assertEqual(ledger.authored(), [(curve, 70.0), (curve, 80.0)])
        self._clips((100, 120))
        self.assertEqual(self._shift(70, 75, 25)[1:], [(95.0, None), (100.0, 120.0)])

    def test_a_clip_landing_on_anothers_end_starts_there(self):
        self._clips((60, 75), (80, 90))
        self.assertEqual(self._shift(80, 101, -5), [(60.0, None), (75.0, 85.0)])


class TestKeyClip(MayaTkTestCase):
    """``key_clip``: the one audio key writer -- the Audio Clips panel's Key and
    the Shot Manifest's build both place a clip through it, snapped as the
    scene's effect recipe says."""

    def setUp(self):
        super().setUp()
        cmds.currentUnit(time="film")  # 24 fps: a 1 s clip is 24 frames
        # The recipe lives on the shot store, which sits above audio_utils.
        self.store_cls = DataNodes.owner(ptk.SceneRecords.SHOT_STORE.key)
        self.store_cls._active = None

    def tearDown(self):
        self.store_cls._active = None
        super().tearDown()

    def test_keys_on_and_off_and_returns_both(self):
        written = _events.key_clip("voice", 10, duration=24)
        self.assertEqual(_events.read_keys("voice"), [(10.0, 1.0), (34.0, 0.0)])
        curve = _events.track_curve("voice")
        self.assertEqual(written, [(curve, 10.0), (curve, 34.0)])

    def test_the_length_is_measured_from_the_source(self):
        _events.set_path("voice", make_temp_wav("key_clip_voice", 1.0))
        _events.key_clip("voice", 10)
        self.assertEqual(_events.read_keys("voice"), [(10.0, 1.0), (34.0, 0.0)])

    def test_an_unmeasurable_clip_ends_on_the_fallback(self):
        _events.key_clip("voice", 10, end=40)
        self.assertEqual(_events.read_keys("voice"), [(10.0, 1.0), (40.0, 0.0)])

    def test_with_neither_length_nor_end_it_plays_through(self):
        _events.key_clip("voice", 10)
        self.assertEqual(_events.read_keys("voice"), [(10.0, 1.0)])

    def test_it_deletes_nothing(self):
        """A caller replacing a clip takes its own keys out first; the writer
        never clears the track (the build used to, taking hand-placed clips of
        the same track with it)."""
        _events.write_key("voice", 100, 1)
        _events.key_clip("voice", 10, duration=24)
        self.assertEqual(
            _events.read_keys("voice"), [(10.0, 1.0), (34.0, 0.0), (100.0, 1.0)]
        )

    def test_a_later_start_inside_the_clip_keeps_playing(self):
        """The OFF would cut a later clip of the same track short."""
        _events.write_key("voice", 20, 1)
        written = _events.key_clip("voice", 10, duration=24)
        self.assertEqual(_events.read_keys("voice"), [(10.0, 1.0), (20.0, 1.0)])
        self.assertEqual([t for _c, t in written], [10.0])

    def test_frames_snap_to_the_nearest_whole_frame(self):
        _events.key_clip("voice", 10.6, duration=24)
        self.assertEqual(_events.read_keys("voice"), [(11.0, 1.0), (35.0, 0.0)])

    def test_the_snap_is_the_scene_recipes(self):
        self.assertTrue(_events.get_snap_frames())
        _events.set_snap_frames(False)
        self.assertFalse(_events.get_snap_frames())
        self.assertFalse(self.store_cls.active().effect_recipe.audio_snap)
        _events.key_clip("voice", 10.5, duration=24)
        self.assertEqual(_events.read_keys("voice"), [(10.5, 1.0), (34.5, 0.0)])

    def test_a_shift_moves_the_ledgers_claims_with_the_keys(self):
        """The manifest claims the clips it keys; a claim left on the frame
        its key moved off would be released onto whatever sits there next."""
        ledger = ptk.ShotEditLedger()
        for curve, t in _events.key_clip("voice", 10, duration=24):
            ledger.record_authored(curve, t, 1, "set_clip", "voice")
        _events.shift_keys_in_range(0, 50, 100, ledger=ledger)
        curve = _events.track_curve("voice")
        self.assertEqual(ledger.authored(), [(curve, 110.0), (curve, 134.0)])


class TestDeleteTrack(MayaTkTestCase):
    def test_delete_removes_attr(self):
        _events.write_key("footstep", frame=10)
        self.assertTrue(_events.delete_track("footstep"))
        self.assertFalse(_events.has_track("footstep"))

    def test_delete_missing_returns_false(self):
        self.assertFalse(_events.delete_track("ghost"))


class TestVisibilityEscapeHatch(MayaTkTestCase):
    def test_show_and_hide_single(self):
        _events.ensure_track_attr("footstep")
        affected = _events.show_track_attrs("footstep")
        self.assertEqual(affected, ["footstep"])

        attr = f"{_schema.CARRIER_NODE}.audio_clip_footstep"
        self.assertTrue(cmds.getAttr(attr, channelBox=True))

        _events.hide_track_attrs("footstep")
        # hidden channel-box returns False; keyable also False when hidden.
        self.assertFalse(cmds.getAttr(attr, channelBox=True))

    def test_show_all_when_track_id_none(self):
        _events.ensure_track_attr("foot")
        _events.ensure_track_attr("jump")
        affected = _events.show_track_attrs()
        self.assertEqual(sorted(affected), ["foot", "jump"])


if __name__ == "__main__":
    unittest.main()
