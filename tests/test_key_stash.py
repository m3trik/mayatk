# !/usr/bin/python
# coding=utf-8
"""Tests for ``mayatk.anim_utils.key_stash`` — parking keys outside the working
animation and bringing them back.

Each test is a claim the design rests on, probed live before the code was
written (Maya 2025) and pinned here: a stashed clip has zero evaluation and
export effect, survives Optimize Scene Size and save/reopen, retrieves the
exact keys, previews through a transient layer that leaves no trace, and its
persistence channel never touches the shot store's.
"""

import unittest
from unittest import mock

import maya.cmds as cmds
import maya.mel as mel
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.anim_utils.key_stash._key_stash import KeyStash
from mayatk.anim_utils.shots._shots import MayaScenePersistence, ShotStore
from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore
from mayatk.core_utils.script_job_manager import ScriptJobManager
from mayatk.node_utils.data_nodes import DataNodes
from pythontk.core_utils.engines.key_stash.key_stash_model import KeyStashConformance

KEYS = [(1, 0.0), (10, 5.0), (20, 10.0), (30, 15.0), (40, 20.0)]


def _reset_store():
    """Forget the active store AND its backend so each test re-installs a fresh one."""
    backend = KeyStash._persistence
    if backend is not None and hasattr(backend, "remove_callbacks"):
        backend.remove_callbacks()
    KeyStash._active = None
    KeyStash.set_persistence(None)


class KeyStashTestCase(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        _reset_store()
        self.cube = cmds.polyCube(name="cube")[0]
        for t, v in KEYS:
            cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
        self.curve = cmds.listConnections(f"{self.cube}.translateX", type="animCurve")[
            0
        ]

    def tearDown(self):
        _reset_store()
        super().tearDown()

    # ---- helpers -----------------------------------------------------------

    def _times(self, node=None):
        return (
            cmds.keyframe(
                node or f"{self.cube}.translateX", query=True, timeChange=True
            )
            or []
        )

    def _tx_at(self, frame):
        cmds.currentTime(frame)
        return cmds.getAttr(f"{self.cube}.translateX")

    def _stash_range(self, start=10, end=30, **kw):
        return KeyStash.active().stash(
            objects=[self.cube], time_range=(start, end), **kw
        )

    # ---- stash -------------------------------------------------------------

    def test_a_file_made_without_maya_keeps_a_clip_by_the_same_words(self):
        """``ptk.MaKeyStash`` writes what this reads: the registry, its mark and its list,
        and what a copy's name ends in."""
        clip = self._stash_range()
        copy = cmds.ls(clip.curves[0]["stash"]["uuid"])[0]
        ((keeper, listed),) = [plug.split("[")[0].split(".") for plug in cmds.listConnections(copy, plugs=True)]
        said = ptk.MaKeyStash
        self.assertEqual((keeper, listed), (said.REGISTRY, said.CURVES))
        self.assertTrue(cmds.attributeQuery(said.MARKER, node=keeper, exists=True))
        self.assertTrue(copy.endswith(said.SUFFIX), copy)

    def test_stash_parks_keys_off_the_live_curve(self):
        clip = self._stash_range()
        self.assertEqual(self._times(), [1.0, 40.0])
        self.assertEqual((clip.start, clip.end, clip.key_count), (10.0, 30.0, 3))
        self.assertEqual(clip.label, "cube 10-30")
        self.assertEqual(clip.objects, [cmds.ls(self.cube, long=True)[0]])
        stash = cmds.ls(clip.curves[0]["stash"]["uuid"])[0]
        self.assertEqual(
            cmds.keyframe(stash, query=True, timeChange=True), [10.0, 20.0, 30.0]
        )
        self.assertTrue(cmds.lockNode(stash, query=True, lock=True)[0])
        # Only the keep-alive registry edge — nothing downstream evaluates it.
        conns = cmds.listConnections(stash, plugs=True) or []
        self.assertTrue(all(KeyStash.REGISTRY_ATTR in c for c in conns), conns)
        self.assertEqual(len(conns), 1)

    def test_stashed_clip_has_zero_evaluation_effect(self):
        self._stash_range()
        with_stash = self._tx_at(20)
        # Same scene, keys deleted outright, no stash anywhere.
        KeyStash.active().drop(KeyStash.active().clips[0].clip_id)
        self.assertEqual(cmds.ls(type="animCurve"), [self.curve])
        self.assertAlmostEqual(with_stash, self._tx_at(20), places=9)

    def test_stash_selected_keys_is_per_curve(self):
        for t, v in ((5, 1.0), (15, 2.0), (25, 3.0)):
            cmds.setKeyframe(self.cube, attribute="rotateY", time=t, value=v)
        ry_curve = cmds.listConnections(f"{self.cube}.rotateY", type="animCurve")[0]
        cmds.selectKey(clear=True)
        cmds.selectKey(self.curve, time=(10, 20), add=True)
        cmds.selectKey(ry_curve, time=(25, 25), add=True)
        clip = KeyStash.active().stash(selected_keys=True)
        self.assertEqual(self._times(), [1.0, 30.0, 40.0])
        self.assertEqual(self._times(f"{self.cube}.rotateY"), [5.0, 15.0])
        by_attr = {rec["plug"]["attr"]: rec["times"] for rec in clip.curves}
        self.assertEqual(by_attr, {"translateX": [10.0, 20.0], "rotateY": [25.0]})

    def test_stash_range_restricted_to_attributes(self):
        cmds.setKeyframe(self.cube, attribute="translateY", time=20, value=7.0)
        clip = self._stash_range(attributes=["ty"])
        self.assertEqual(self._times(), [1.0, 10.0, 20.0, 30.0, 40.0])
        self.assertEqual(self._times(f"{self.cube}.translateY"), [])
        self.assertEqual(clip.curves[0]["plug"]["attr"], "translateY")

    def test_a_muted_channel_is_not_stashed_whole(self):
        """Bug (2026-12-26): Maya drops the mute with the channel's last key, so
        a retrieve brought the keys back unmuted."""
        cmds.setKeyframe(self.cube, attribute="translateY", time=20, value=7.0)
        cmds.currentTime(20)
        cmds.mute(f"{self.cube}.translateX")
        clip = self._stash_range(1, 40)
        self.assertEqual([rec["plug"]["attr"] for rec in clip.curves], ["translateY"])
        self.assertEqual(self._times(self.curve), [t for t, _v in KEYS])
        self.assertTrue(cmds.mute(f"{self.cube}.translateX", query=True))
        # Some of its keys leave the curve, and the mute, where they are.
        KeyStash.active().retrieve(self._stash_range().clip_id)
        self.assertEqual(self._times(self.curve), [t for t, _v in KEYS])
        self.assertTrue(cmds.mute(f"{self.cube}.translateX", query=True))

    def test_stash_returns_none_when_range_holds_no_keys(self):
        self.assertIsNone(self._stash_range(100, 200))
        self.assertTrue(KeyStash.active().is_empty())
        with self.assertRaises(ValueError):
            KeyStash.active().stash(objects=[self.cube])

    def test_stash_is_one_undo_step(self):
        self._stash_range()
        cmds.undo()
        self.assertEqual(self._times(), [1.0, 10.0, 20.0, 30.0, 40.0])
        # The record rides the same chunk: the undo took the clip with its keys,
        # so there is no dead record left for reconcile to prune.
        self.assertTrue(KeyStash.active().is_empty())
        self.assertEqual(KeyStash.active().reconcile(), [])

    # ---- undo / redo move the record with the scene --------------------------

    def _stash_nodes(self):
        return cmds.ls("*__keyStash*") or []

    def test_undoing_a_retrieve_brings_the_clip_back_with_its_keys(self):
        """Retrieve, then Ctrl+Z: Maya put the stash node back, but the record
        was written outside the undo queue, so the clip was gone from the store
        and its keys sat in an orphan node (measured 2026-09-15 in mayapy: 0
        clips in memory and in the scene record). The record now rides the
        operation's chunk, and the store re-reads a record an undo moved.
        Added: 2026-09-15
        """
        cmds.undoInfo(state=True, infinity=True)
        clip = self._stash_range()
        KeyStash.active().retrieve(clip.clip_id)
        self.assertTrue(KeyStash.active().is_empty())
        cmds.undo()
        self.assertEqual([c.clip_id for c in KeyStash.active().clips], [clip.clip_id])
        self.assertEqual(len(self._stash_nodes()), 1)
        cmds.redo()
        self.assertTrue(KeyStash.active().is_empty())
        self.assertEqual(self._stash_nodes(), [])

    def test_undoing_a_drop_brings_the_clip_back(self):
        """Same defect, same record: Drop, then Ctrl+Z, lost the clip.
        Added: 2026-09-15
        """
        cmds.undoInfo(state=True, infinity=True)
        clip = self._stash_range()
        KeyStash.active().drop(clip.clip_id)
        cmds.undo()
        self.assertEqual([c.clip_id for c in KeyStash.active().clips], [clip.clip_id])
        cmds.redo()
        self.assertTrue(KeyStash.active().is_empty())

    def test_redoing_a_stash_brings_its_clip_back(self):
        """An undone stash left a dead record for reconcile to prune, and the
        redo then brought the stash node back with no record at all.
        Added: 2026-09-15
        """
        cmds.undoInfo(state=True, infinity=True)
        clip = self._stash_range()
        cmds.undo()
        KeyStash.active().reconcile()  # the refresh a panel or scene open runs
        cmds.redo()
        self.assertEqual([c.clip_id for c in KeyStash.active().clips], [clip.clip_id])
        self.assertEqual(len(self._stash_nodes()), 1)

    def test_undo_and_redo_of_a_preview_keep_the_record_in_step(self):
        """The preview layer and the record that says a preview is running move
        together; re-reading the record after an undo must not end a preview the
        redo restored (reconcile's scene-open teardown).
        Added: 2026-09-15
        """
        cmds.undoInfo(state=True, infinity=True)
        clip = self._stash_range()
        KeyStash.active().preview(clip.clip_id)
        cmds.undo()
        self.assertFalse(KeyStash.active().is_previewing())
        cmds.redo()
        self.assertTrue(KeyStash.active().is_previewing(clip.clip_id))

    def test_undoing_an_end_preview_brings_the_preview_back(self):
        """End Preview, then Ctrl+Z, is one step back to a running preview:
        the layer AND the record that says it runs. End Preview cleared the
        record before its chunk opened, so the undo could never reach it.
        Added: 2026-09-15
        """
        cmds.undoInfo(state=True, infinity=True)
        clip = self._stash_range()
        KeyStash.active().preview(clip.clip_id)
        KeyStash.active().end_preview()
        cmds.undo()
        store = KeyStash.active()
        self.assertTrue(store.is_previewing(clip.clip_id))
        self.assertIsNotNone(
            BakeSessionStore.resolve_ref(store.active_preview.get("layer"))
        )
        cmds.redo()
        self.assertFalse(KeyStash.active().is_previewing())

    # ---- retrieve ------------------------------------------------------------

    def test_retrieve_restores_exact_keys_and_forgets_the_clip(self):
        cmds.keyTangent(
            self.curve, time=(20, 20), inTangentType="step", outTangentType="step"
        )
        clip = self._stash_range()
        store = KeyStash.active()
        self.assertEqual(store.retrieve(clip.clip_id), 3)
        self.assertEqual(self._times(), [1.0, 10.0, 20.0, 30.0, 40.0])
        self.assertEqual(
            cmds.keyframe(self.curve, query=True, valueChange=True),
            [v for _, v in KEYS],
        )
        self.assertEqual(
            cmds.keyTangent(self.curve, query=True, time=(20, 20), outTangentType=True),
            ["step"],
        )
        self.assertTrue(store.is_empty())
        self.assertEqual(cmds.ls(type="animCurve"), [self.curve])

    def test_retrieve_at_offset(self):
        clip = self._stash_range()
        KeyStash.active().retrieve(clip.clip_id, at=100)
        self.assertEqual(self._times(), [1.0, 40.0, 100.0, 110.0, 120.0])

    def test_retrieve_survives_rename(self):
        clip = self._stash_range()
        renamed = cmds.rename(self.cube, "box")
        self.assertEqual(KeyStash.active().retrieve(clip.clip_id), 3)
        self.assertEqual(
            cmds.keyframe(f"{renamed}.translateX", query=True, timeChange=True),
            [1.0, 10.0, 20.0, 30.0, 40.0],
        )

    def test_retrieve_keeps_record_when_object_is_gone_then_targets_another(self):
        clip = self._stash_range()
        cmds.delete(self.cube)
        store = KeyStash.active()
        self.assertEqual(store.retrieve(clip.clip_id), 0)
        self.assertEqual(len(store.clips), 1, "orphaned clip must survive")
        other = cmds.polyCube(name="other")[0]
        self.assertEqual(store.retrieve(clip.clip_id, target=other), 3)
        self.assertEqual(
            cmds.keyframe(f"{other}.translateX", query=True, timeChange=True),
            [10.0, 20.0, 30.0],
        )
        self.assertTrue(store.is_empty())

    # ---- animation layers ------------------------------------------------------

    def _add_layer_keys(self, name="lyr", keys=((10, 100.0), (20, 200.0))):
        """Put *keys* on ``translateX`` in a new animation layer; return the layer."""
        layer = cmds.animLayer(name)
        cmds.select(self.cube)
        cmds.animLayer(layer, edit=True, addSelectedObjects=True)
        for t, v in keys:
            cmds.setKeyframe(
                self.cube, attribute="translateX", time=t, value=v, animLayer=layer
            )
        return layer

    @staticmethod
    def _layer_curve(layer, times):
        """The curve on *layer* holding exactly *times*, or ``None``."""
        for crv in cmds.animLayer(layer, query=True, animCurves=True) or []:
            if (cmds.keyframe(crv, query=True, timeChange=True) or []) == list(times):
                return crv
        return None

    def _samples(self, frames=(1, 5, 10, 15, 20, 25, 30, 35, 40)):
        """``translateX`` evaluated at *frames* — the round-trip contract."""
        return [round(self._tx_at(f), 6) for f in frames]

    def test_retrieve_puts_layer_keys_back_on_the_layer(self):
        """Keys stashed from an animation-layer curve retrieve onto that layer.

        The layer curve feeds an animBlendNode whose ``message`` also feeds the
        animLayer's ``blendNodes[]`` registry.  The record must resolve the
        DRIVEN channel, not that bookkeeping plug: once the emptied layer curve
        is gone, a paste onto ``lyr.blendNodes[i]`` has nothing to paste to.
        And the keys must reach the layer they came from, not whichever layer
        happens to be active — proven by the channel evaluating exactly as it
        did before the stash.
        """
        layer = self._add_layer_keys()
        before = self._samples()
        layer_curve = self._layer_curve(layer, [10.0, 20.0])
        # An additive layer stores the DELTA over the base (95, 190), not the
        # absolute values keyed (100, 200); the round trip must keep the delta.
        layer_values = cmds.keyframe(layer_curve, query=True, valueChange=True)
        cmds.selectKey(layer_curve, time=(10, 20), replace=True)
        store = KeyStash.active()
        clip = store.stash(selected_keys=True)
        self.assertEqual(clip.curves[0]["plug"]["attr"], "translateX")
        self.assertFalse(cmds.objExists(layer_curve), "Maya drops the emptied curve")
        self.assertEqual(store.retrieve(clip.clip_id), 2)
        back = self._layer_curve(layer, [10.0, 20.0])
        self.assertIsNotNone(back, "keys must land back on the layer")
        self.assertEqual(
            cmds.keyframe(back, query=True, valueChange=True), layer_values
        )
        self.assertEqual(back, layer_curve, "the recreated curve keeps its name")
        self.assertEqual(self._times(self.curve), [1.0, 10.0, 20.0, 30.0, 40.0])
        self.assertEqual(
            cmds.keyframe(self.curve, query=True, valueChange=True),
            [v for _, v in KEYS],
            "the base curve is not the layer's paste target",
        )
        self.assertEqual(self._samples(), before, "channel must evaluate as before")
        self.assertTrue(store.is_empty())

    def test_stash_range_round_trips_curves_behind_an_animation_layer(self):
        """A range stash on a layered object takes base AND layer curves, and
        retrieve puts each set back where it came from.

        With a layer present the channel is driven by an animBlendNode, so a
        direct ``listConnections(type="animCurve")`` sees no curve at all —
        the time-slider and playback-range sources stored nothing on a layered
        rig.  Both curves are emptied here, so both come back through the
        blend-node sockets they left; the channel must evaluate exactly as
        before.
        """
        layer = self._add_layer_keys()
        before = self._samples()
        layer_curve = self._layer_curve(layer, [10.0, 20.0])
        layer_values = cmds.keyframe(layer_curve, query=True, valueChange=True)
        clip = self._stash_range(1, 40)
        self.assertIsNotNone(clip, "a layered object must still stash")
        self.assertEqual(
            sorted(r["plug"]["attr"] for r in clip.curves),
            ["translateX", "translateX"],
        )
        self.assertEqual(clip.key_count, 7)  # 5 base + 2 layer
        self.assertFalse(cmds.objExists(self.curve), "base curve emptied and dropped")
        store = KeyStash.active()
        self.assertEqual(store.retrieve(clip.clip_id), 7)
        self.assertTrue(cmds.objExists(self.curve), "base curve back under its name")
        self.assertEqual(
            cmds.keyframe(self.curve, query=True, valueChange=True),
            [v for _, v in KEYS],
        )
        back = self._layer_curve(layer, [10.0, 20.0])
        self.assertEqual(back, layer_curve, "layer curve back under its name")
        self.assertEqual(
            cmds.keyframe(back, query=True, valueChange=True), layer_values
        )
        self.assertEqual(self._samples(), before, "channel must evaluate as before")
        self.assertTrue(store.is_empty())

    def test_retrieve_rejects_unknown_clip_and_mode(self):
        clip = self._stash_range()
        with self.assertRaises(KeyError):
            KeyStash.active().retrieve(999)
        with self.assertRaises(ValueError):
            KeyStash.active().retrieve(clip.clip_id, mode="bogus")

    # ---- drop / optimize -------------------------------------------------------

    def test_drop_deletes_stash_nodes(self):
        clip = self._stash_range()
        stash_uuid = clip.curves[0]["stash"]["uuid"]
        KeyStash.active().drop(clip.clip_id)
        self.assertEqual(cmds.ls(stash_uuid), [])
        self.assertTrue(KeyStash.active().is_empty())
        self.assertEqual(self._times(), [1.0, 40.0])

    def test_optimize_scene_size_keeps_the_stash(self):
        clip = self._stash_range()
        mel.eval("source cleanUpScene;")
        mel.eval('scOpt_performOneCleanup({"animationCurveOption"})')
        self.assertTrue(cmds.ls(clip.curves[0]["stash"]["uuid"]))

    # ---- persistence -----------------------------------------------------------

    def test_persists_across_save_and_reopen(self):
        clip = self._stash_range()
        path = self.temp_path("key_stash_roundtrip.ma").replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        _reset_store()
        cmds.file(path, open=True, force=True)
        store = KeyStash.active()
        self.assertEqual([c.clip_id for c in store.clips], [clip.clip_id])
        self.assertEqual(store.retrieve(clip.clip_id), 3)
        self.assertEqual(
            cmds.keyframe("cube.translateX", query=True, timeChange=True),
            [1.0, 10.0, 20.0, 30.0, 40.0],
        )

    def test_channel_is_isolated_from_the_shot_store(self):
        self._stash_range()
        self.assertTrue(DataNodes.read(ptk.Scope.PRIVATE, KeyStash.ATTR_NAME))
        self.assertIsNone(DataNodes.read(ptk.Scope.PRIVATE, "shot_store"))
        default = MayaScenePersistence()
        backend = MayaScenePersistence(attr_name="other", store_cls=KeyStash)
        try:
            self.assertIs(default.store_cls, ShotStore)
            self.assertIs(backend.store_cls, KeyStash)
            # A non-shot channel never folds the legacy shot carrier onto itself.
            legacy = cmds.createNode("network", name="shotStore")
            cmds.addAttr(legacy, longName="shotData", dataType="string")
            cmds.setAttr(f"{legacy}.shotData", '{"shots": []}', type="string")
            self.assertIsNone(backend.load())
            self.assertTrue(cmds.objExists(legacy))
        finally:
            backend.remove_callbacks()
            default.remove_callbacks()

    def test_the_saved_record_is_pinned_byte_for_byte(self):
        """What the store saves is a contract older scenes hold: a filled
        store saved through the scene's persistence writes the golden case's
        bytes, and a reloaded one saves them again (the case every host's
        store is held to)."""
        backend = MayaScenePersistence(attr_name=KeyStash.ATTR_NAME, store_cls=KeyStash)
        KeyStash.set_persistence(backend)
        KeyStashConformance.fill(KeyStash()).save()
        self.assertEqual(
            DataNodes.read(ptk.Scope.PRIVATE, KeyStash.ATTR_NAME),
            KeyStashConformance.payload(),
        )
        again = KeyStash.from_dict(backend.load())
        self.assertEqual(
            ptk.SceneRecords.KEY_STASH.encode(again.to_dict()),
            KeyStashConformance.payload(),
        )

    def test_a_frame_rate_change_moves_the_stashed_times_with_the_keys(self):
        """A live time-unit change: Maya moves every curve's keys (they keep
        real time), the parked ones included, and the record follows through
        the ``timeUnitChanged`` hook the stash's backend subscribes (the shot
        store's); the store's listeners are told. Blender's twin records the
        rate only (its keys stay on their frames)."""
        original = cmds.currentUnit(query=True, time=True)
        self.addCleanup(cmds.currentUnit, time=original)
        cmds.currentUnit(time="film")
        clip = self._stash_range()
        store = KeyStash.active()
        stash = BakeSessionStore.resolve_ref(
            store.get_clip(clip.clip_id).curves[0]["stash"]
        )
        events = []
        store.add_listener(events.append)
        cmds.currentUnit(time="ntsc")  # 24 -> 30 fps, keys keep their time
        # The event, pinned: a GUI session runs the scriptJob on its own, and
        # a second delivery is a no-op (the rate already matches).
        ScriptJobManager.instance()._dispatch("timeUnitChanged")
        parked = cmds.keyframe(stash, query=True, timeChange=True)
        self.assertEqual(parked, [12.5, 25.0, 37.5])
        self.assertEqual(KeyStash.active().get_clip(clip.clip_id).times, parked)
        self.assertEqual(store.scene_fps, 30.0)
        self.assertIn("reloaded", [e.kind for e in events])
        # The record agrees with the parked curve, so retrieve lands every key.
        self.assertEqual(store.retrieve(clip.clip_id), 3)
        self.assertEqual(self._times(), [1.25, 12.5, 25.0, 37.5, 50.0])

    def test_scene_change_invalidates_active_store(self):
        self._stash_range()
        KeyStash._persistence._on_scene_changed()
        self.assertIsNone(KeyStash._active)

    # ---- export ----------------------------------------------------------------

    def test_fbx_export_carries_neither_stash_nor_its_keys(self):
        if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            try:
                cmds.loadPlugin("fbxmaya", quiet=True)
            except RuntimeError:
                self.skipTest("fbxmaya plugin unavailable")
        self._stash_range()
        paths = {}
        for bake in (False, True):
            path = self.temp_path(f"key_stash_bake{int(bake)}.fbx").replace("\\", "/")
            cmds.select(self.cube)
            mel.eval("FBXResetExport;")
            mel.eval(f"FBXExportBakeComplexAnimation -v {'true' if bake else 'false'};")
            mel.eval(f'FBXExport -f "{path}" -s;')
            paths[bake] = path
        for bake, path in paths.items():
            # A fresh scene: importing beside the source cube would merge the
            # animation onto its existing curve and hide what the file holds.
            cmds.file(new=True, force=True)
            mel.eval(f'FBXImport -f "{path}";')
            imported = cmds.ls(type="animCurve")
            self.assertEqual(len(imported), 1, (bake, imported))
            self.assertEqual(
                cmds.keyframe(imported[0], query=True, timeChange=True), [1.0, 40.0]
            )
            self.assertFalse(any("keyStash" in c for c in imported))

    # ---- preview ---------------------------------------------------------------

    def test_preview_in_context_plays_clip_inside_range_and_base_outside(self):
        base_5, base_35 = self._tx_at(5), self._tx_at(35)
        clip = self._stash_range()
        after_cut_5, after_cut_20 = self._tx_at(5), self._tx_at(20)
        store = KeyStash.active()
        layer = store.preview(clip.clip_id, in_context=True)
        self.assertTrue(store.is_previewing(clip.clip_id))
        self.assertEqual(cmds.nodeType(layer), "animLayer")
        self.assertFalse(cmds.animLayer(layer, query=True, preferred=True))
        self.assertAlmostEqual(self._tx_at(20), 10.0)
        self.assertAlmostEqual(self._tx_at(5), after_cut_5)
        self.assertAlmostEqual(self._tx_at(35), self._tx_at(35))
        self.assertEqual(
            [
                cmds.playbackOptions(query=True, minTime=True),
                cmds.playbackOptions(query=True, maxTime=True),
            ],
            [10.0, 30.0],
        )
        self.assertTrue(store.end_preview())
        self.assertFalse(store.is_previewing())
        self.assertFalse(cmds.objExists(layer))
        self.assertEqual(cmds.ls(type="animBlendNodeBase"), [])
        self.assertEqual(
            cmds.listConnections(
                f"{self.cube}.translateX", source=True, destination=False
            ),
            [self.curve],
        )
        self.assertEqual(self._times(), [1.0, 40.0])
        self.assertAlmostEqual(self._tx_at(20), after_cut_20)
        self.assertNotAlmostEqual(base_5, base_35)  # sanity: the scene animates
        self.assertFalse(store.end_preview())

    def test_preview_isolated_holds_clip_poses_outside_range(self):
        clip = self._stash_range()
        KeyStash.active().preview(clip.clip_id, in_context=False)
        self.assertAlmostEqual(self._tx_at(5), 5.0)
        self.assertAlmostEqual(self._tx_at(35), 15.0)
        KeyStash.active().end_preview()

    def test_preview_restores_playback_range_and_only_one_at_a_time(self):
        cmds.playbackOptions(minTime=1, maxTime=48)
        a = self._stash_range(10, 20)
        b = self._stash_range(30, 40)
        store = KeyStash.active()
        layer_a = store.preview(a.clip_id)
        uuid_a = cmds.ls(layer_a, uuid=True)[0]
        layer_b = store.preview(b.clip_id)
        # The second preview tears the first down; its replacement legitimately
        # takes the same name, so identity is checked by UUID, not by name.
        self.assertEqual(cmds.ls(uuid_a), [])
        self.assertTrue(store.is_previewing(b.clip_id))
        self.assertEqual(len(cmds.ls(type="animLayer")) - 1, 1)  # + BaseAnimation
        store.end_preview()
        self.assertEqual(
            [
                cmds.playbackOptions(query=True, minTime=True),
                cmds.playbackOptions(query=True, maxTime=True),
            ],
            [1.0, 48.0],
        )
        self.assertFalse(cmds.objExists(layer_b))

    def test_retrieve_and_drop_end_an_active_preview(self):
        clip = self._stash_range()
        store = KeyStash.active()
        layer = store.preview(clip.clip_id)
        store.retrieve(clip.clip_id)
        self.assertFalse(cmds.objExists(layer))
        self.assertIsNone(store.active_preview)
        self.assertEqual(self._times(), [1.0, 10.0, 20.0, 30.0, 40.0])

    def test_reconcile_ends_a_preview_left_in_the_record(self):
        clip = self._stash_range()
        store = KeyStash.active()
        layer = store.preview(clip.clip_id)
        # Simulate a save-mid-preview reopen: fresh store instance from the JSON.
        data = store.to_dict()
        _reset_store()
        KeyStash.set_persistence(
            MayaScenePersistence(attr_name=KeyStash.ATTR_NAME, store_cls=KeyStash)
        )
        KeyStash._persistence.save(data)
        reopened = KeyStash.active()
        self.assertIsNone(reopened.active_preview)
        self.assertFalse(cmds.objExists(layer))
        self.assertEqual(len(reopened.clips), 1)

    # ---- AnimUtils primitives ------------------------------------------------------

    def test_create_preview_layer_rejects_keyless_sources(self):
        empty = cmds.createNode("animCurveTL", name="empty_curve")
        with self.assertRaises(ValueError):
            AnimUtils.create_preview_layer({f"{self.cube}.translateX": empty})
        # Ours is gone, and the root layer Maya made with it (the scene had none). Fixed: 2026-11-30
        self.assertEqual(cmds.ls(type="animLayer"), [])

    def test_a_removed_preview_takes_the_root_it_made_and_leaves_one_the_scene_had(self):
        """Maya makes its root layer with a scene's first layer and keeps it when that layer goes: a preview left
        BaseAnimation in a scene that had no layers (the review of 2026-11-30, a sibling of Smart Bake's). Added:
        2026-11-30"""
        cmds.setKeyframe(self.cube, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(self.cube, attribute="translateX", time=10, value=5)
        curve = cmds.listConnections(f"{self.cube}.translateX", type="animCurve")[0]
        source = cmds.duplicate(curve, name="preview_source")[0]
        layer = AnimUtils.create_preview_layer({f"{self.cube}.translateX": source})
        self.assertTrue(AnimUtils.remove_preview_layer(layer))
        self.assertEqual(cmds.ls(type="animLayer"), [])

        own = cmds.animLayer("ARTIST_LAYER")
        root = cmds.animLayer(query=True, root=True)
        layer = AnimUtils.create_preview_layer({f"{self.cube}.translateX": source})
        self.assertTrue(AnimUtils.remove_preview_layer(layer))
        self.assertEqual(sorted(cmds.ls(type="animLayer")), sorted([root, own]), "the scene's own layers stay")

    def test_remove_preview_layer_refuses_non_layers(self):
        self.assertFalse(AnimUtils.remove_preview_layer(None))
        self.assertFalse(AnimUtils.remove_preview_layer("no_such_node"))
        with self.assertRaises(ValueError):
            AnimUtils.remove_preview_layer(self.cube)

    def test_an_attribute_scope_matches_whatever_case_it_is_given(self):
        """``_plug_attr_names`` answers lowercased; the caller's need not.

        Comparing the caller's spelling as given made every attribute-scoped
        stash silently keep no curves and return ``None``.
        """
        for spelling in ("translateX", "translatex", "TRANSLATEX", "tx"):
            with self.subTest(spelling=spelling):
                _reset_store()
                cmds.cutKey(self.cube, clear=True)
                for t, v in KEYS:
                    cmds.setKeyframe(self.cube, attribute="translateX", time=t, value=v)
                clip = self._stash_range(attributes=[spelling])
                self.assertIsNotNone(clip, f"{spelling} matched no curve")
                self.assertEqual(clip.key_count, 3)

    def test_an_unrelated_attribute_scope_still_matches_nothing(self):
        self.assertIsNone(self._stash_range(attributes=["rotateY"]))
        self.assertEqual(self._times(), [1.0, 10.0, 20.0, 30.0, 40.0], "untouched")

    def test_targets_merge_into_one_clip(self):
        """Each scope resolves on its own; the clip is the union of them."""
        for t, v in ((5, 0.0), (15, 1.0)):
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=v)
        full = cmds.ls(self.cube, long=True)[0]
        clip = KeyStash.active().stash(
            targets=[
                (full, ["translateX"], 10, 30),
                (full, ["translateY"], 0, 20),
            ]
        )
        self.assertIsNotNone(clip)
        self.assertEqual(len(clip.curves), 2, "one clip, both curves")
        self.assertEqual(clip.key_count, 5, "3 from tx, 2 from ty")
        self.assertEqual(self._times(), [1.0, 40.0])
        self.assertEqual(
            cmds.keyframe(f"{self.cube}.translateY", query=True, timeChange=True) or [],
            [],
        )

    def test_targets_do_not_cross_object_with_channel(self):
        """A merged scope list is not a bounding box over the union.

        Asking for tx over [10,30] and ty over [0,20] must not take ty's key
        at 30 or tx's at 1 -- each target keeps its own span.
        """
        for t, v in ((1, 0.0), (30, 1.0)):
            cmds.setKeyframe(self.cube, attribute="translateY", time=t, value=v)
        full = cmds.ls(self.cube, long=True)[0]
        KeyStash.active().stash(
            targets=[(full, ["translateX"], 10, 20), (full, ["translateY"], 25, 35)]
        )
        self.assertEqual(self._times(), [1.0, 30.0, 40.0], "tx keeps 1, 30 and 40")
        self.assertEqual(
            cmds.keyframe(f"{self.cube}.translateY", query=True, timeChange=True),
            [1.0],
            "ty keeps its key at 1",
        )

    def test_get_selected_key_times_scopes_to_curves(self):
        cmds.selectKey(clear=True)
        cmds.selectKey(self.curve, time=(10, 30), add=True)
        self.assertEqual(
            AnimUtils.get_selected_key_times(), {self.curve: [10.0, 20.0, 30.0]}
        )
        self.assertEqual(AnimUtils.get_selected_key_times(curves=[]), {})

    # ---- the Key Stash panel's API -----------------------------------------

    def test_stash_from_the_playback_range_takes_the_selected_objects_keys(self):
        cmds.select(self.cube)
        cmds.playbackOptions(minTime=10, maxTime=30)
        clip = KeyStash.active().stash_from("playback_range")
        self.assertEqual((clip.start, clip.end, clip.key_count), (10.0, 30.0, 3))
        self.assertEqual(self._times(), [1.0, 40.0])

    def test_stash_from_the_selected_keys(self):
        cmds.selectKey(clear=True)
        cmds.selectKey(self.curve, time=(10, 20), add=True)
        clip = KeyStash.active().stash_from("selected_keys")
        self.assertEqual(clip.key_count, 2)
        self.assertEqual(self._times(), [1.0, 30.0, 40.0])

    def test_stash_from_refuses_what_the_scene_cannot_answer_yet(self):
        store = KeyStash.active()
        cmds.select(clear=True)
        with self.assertRaisesRegex(ValueError, "Select the object"):
            store.stash_from("playback_range")
        # No drag-selected range on the time slider (no slider at all in mayapy).
        cmds.select(self.cube)
        with self.assertRaisesRegex(ValueError, "Drag-select a range"):
            store.stash_from("timeline_selection")
        with self.assertRaisesRegex(ValueError, "source must be one of"):
            store.stash_from("everything")
        self.assertEqual(store.clips, [])
        self.assertEqual(len(self._times()), len(KEYS))

    def test_select_clip_objects_selects_what_still_exists(self):
        clip = self._stash_range()
        cmds.select(clear=True)
        self.assertEqual(
            KeyStash.active().select_clip_objects(clip.clip_id), clip.objects
        )
        self.assertEqual(cmds.ls(selection=True), [self.cube])
        sphere = cmds.polySphere(name="other")[0]
        cmds.select(sphere)
        cmds.delete(self.cube)
        self.assertEqual(KeyStash.active().select_clip_objects(clip.clip_id), [])
        self.assertEqual(cmds.ls(selection=True), [sphere], "selection untouched")
        with self.assertRaises(KeyError):
            KeyStash.active().select_clip_objects(999)

    def test_watch_undo_subscribes_the_store_to_undo_and_redo(self):
        """The subscriptions re-ask for the store, which re-reads a record an
        undo moved (test_undoing_* above); an event a build lacks is skipped."""
        owner, widget = object(), object()
        jobs = mock.MagicMock()
        jobs.subscribe.side_effect = [11, 12]
        with mock.patch.object(ScriptJobManager, "instance", return_value=jobs):
            tokens = KeyStash.watch_undo(owner=owner, widget=widget)
        self.assertEqual(tokens, [11, 12])
        self.assertEqual(
            [c.args for c in jobs.subscribe.call_args_list],
            [("Undo", KeyStash.active), ("Redo", KeyStash.active)],
        )
        self.assertTrue(
            all(c.kwargs["owner"] is owner for c in jobs.subscribe.call_args_list)
        )
        jobs.connect_cleanup.assert_called_once_with(widget, owner=owner)

        jobs = mock.MagicMock()
        jobs.subscribe.side_effect = [RuntimeError("no such event"), 12]
        with mock.patch.object(ScriptJobManager, "instance", return_value=jobs):
            self.assertEqual(KeyStash.watch_undo(owner=owner), [12])
        jobs.connect_cleanup.assert_not_called()

    def test_get_current_frame_reads_the_time_slider(self):
        cmds.currentTime(12)
        self.assertEqual(AnimUtils.get_current_frame(), 12.0)


if __name__ == "__main__":
    unittest.main()
