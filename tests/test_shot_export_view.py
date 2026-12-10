# !/usr/bin/python
# coding=utf-8
"""Tests for shot → FBX export view: clip naming, metadata schema, and the
FBX takes + metadata round-trip through an ASCII export."""

import os
import pythontk as ptk
import unittest

from base_test import MayaTkTestCase, QuickTestCase

import maya.cmds as cmds
from maya import mel

from pythontk.core_utils.engines.shots.shot_conformance import ShotStoreConformance
from mayatk.anim_utils.shots._shots import ShotStore, ShotBlock, resolve_clip_specs
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.env_utils.fbx_utils import FbxUtils


def _store_with(shots):
    store = ShotStore()
    store.shots = list(shots)
    return store


def _clips(view):
    """The clip names of an export view, in order (the join keys)."""
    return [s["clip"] for s in view["animation"]["shots"]]


def _takes(store):
    """The takes an export of *store* splits -- through the ONE source of the
    take list at export time (``ShotStore.declared_takes``), as the FBX split
    and the audio and render-effect producers read it. The record states no
    frames: each shot's take holds them."""
    prior = ShotStore._active
    ShotStore.set_active(store)
    try:
        return ShotStore.declared_takes()
    finally:
        ShotStore._active = prior


def _export_selected_ascii(nodes, fname="mtk_test_export.fbx"):
    """Export *nodes* to an ASCII FBX (the path ``perform_export`` uses), return
    its text, and delete the file.  Any take/option state set beforehand is
    honored, so callers assert on what actually landed on disk.

    The filename is qualified by PID and lands in the harness's own
    ``temp_tests/`` rather than the shared system temp dir.  A FIXED path in
    ``gettempdir()`` is one file for the whole machine: the runner chunks a
    scoped run across concurrent mayapy processes, so two of them exported
    over each other and the read-back was the OTHER process's FBX -- which is
    how this module failed inside a multi-module run and passed on its own.
    """
    stem, ext = os.path.splitext(fname)
    out = MayaTkTestCase.temp_path(f"{stem}_{os.getpid()}{ext}")
    try:
        mel.eval("FBXExportInAscii -v true")
        cmds.select(list(nodes), replace=True)
        cmds.file(
            out, force=True, options="v=0;", type="FBX export", exportSelected=True
        )
        with open(out, encoding="utf-8", errors="ignore") as f:
            return f.read()
    finally:
        if os.path.exists(out):
            os.remove(out)


class TestExportViewLogic(QuickTestCase):
    """Pure serializer logic — single name resolution, one record per clip."""

    def test_default_name_only_sanitized(self):
        store = _store_with(
            [ShotBlock(0, "Intro", 1, 100), ShotBlock(1, "Door Open", 101, 200)]
        )
        self.assertEqual(_clips(store.to_export_view()), ["Intro", "Door_Open"])

    def test_sequence_strategy(self):
        store = _store_with(
            [ShotBlock(0, "Intro", 1, 100), ShotBlock(1, "Outro", 101, 200)]
        )
        names = _clips(store.to_export_view(strategy="sequence"))
        self.assertEqual(names, ["010_Intro", "020_Outro"])

    def test_collision_dedupe_is_deterministic(self):
        store = _store_with(
            [
                ShotBlock(0, "Shot", 1, 10),
                ShotBlock(1, "Shot", 11, 20),
                ShotBlock(2, "Shot!", 21, 30),  # also sanitizes to "Shot"
            ]
        )
        names = _clips(store.to_export_view())
        self.assertEqual(names, ["Shot", "Shot_1", "Shot_2"])

    def test_clip_keys_are_unity_safe_for_stressing_names(self):
        # The clip name is the Maya take name AND the Unity AnimationClip name
        # AND the metadata join key.  Names must reduce to strictly [A-Za-z0-9_]
        # (what Unity preserves verbatim on FBX import) for the join to hold —
        # spaces, punctuation, unicode, and collisions must not leak through.
        store = _store_with(
            [
                ShotBlock(0, "Shot 01", 1, 10),  # space
                ShotBlock(1, "Shot 01", 11, 20),  # exact collision
                ShotBlock(2, "Fade-In!", 21, 30),  # punctuation
                ShotBlock(3, "café/wipe", 31, 40),  # unicode + slash
            ]
        )
        view = store.to_export_view()
        keys = [t["name"] for t in _takes(store)]

        for k in keys:
            self.assertRegex(k, r"^[A-Za-z0-9_]+$", f"{k!r} is not Unity-safe")
        # Single-resolution invariant: the take a reader derives == the clip
        # join key, in order -- the clip entry IS the take.
        self.assertEqual(keys, _clips(view))
        # Collisions de-duped to distinct keys (no silent clip overwrite in Unity).
        self.assertEqual(len(set(keys)), len(keys))

    def test_sequence_leading_digit_key_is_unity_safe(self):
        # The 'sequence' strategy prefixes NN_, producing a leading digit — still
        # a legal AnimationClip name; confirm it stays strictly [A-Za-z0-9_].
        store = _store_with([ShotBlock(0, "Wipe Out!", 1, 10)])
        (key,) = _clips(store.to_export_view(strategy="sequence"))
        self.assertEqual(key, "010_Wipe_Out")
        self.assertRegex(key, r"^[A-Za-z0-9_]+$")

    def test_join_key_matches_take_name(self):
        store = _store_with([ShotBlock(0, "A B", 1, 10, description="hi")])
        view = store.to_export_view()
        self.assertEqual(_takes(store)[0]["name"], _clips(view)[0])
        self.assertEqual(_clips(view), ["A_B"])

    def test_a_shot_ships_its_clip_description_and_metadata_alone(self):
        """Record v2: per shot only what a clip cannot hold -- its clip name,
        its description and the metadata its author wrote (the shipped keys;
        the tools' bookkeeping stays in the scene). The range is the take's:
        the take list (one per shot, spanning its range) comes from the store."""
        store = _store_with(
            [
                ShotBlock(
                    0,
                    "A",
                    5,
                    25,
                    description="d",
                    metadata={"section": "S", "object_status": {"door": "valid"}},
                )
            ]
        )
        store.set_shipped_metadata(["section"])
        view = store.to_export_view()
        self.assertEqual(list(view), ["animation"])
        meta = view["animation"]
        # And the scene's rate, which a GLB carrying the record cannot hold.
        self.assertEqual(
            meta,
            {
                "version": ptk.SceneRecords.SHOTS.version,
                "shots": meta["shots"],
                "fps": store.scene_fps,
            },
        )
        (rec,) = meta["shots"]
        self.assertEqual(rec, {"clip": "A", "description": "d", "metadata": {"section": "S"}})
        self.assertEqual(_takes(store), [{"name": "A", "start": 5, "end": 25}])

    def test_a_shot_with_nothing_but_its_name_states_its_clip_alone(self):
        """An empty ``description`` and empty ``metadata`` are left out, and
        neither ``objects`` nor a frame rides the record."""
        store = _store_with(
            [ShotBlock(0, "A", 1, 10, objects=["|grp|door_L", "|grp|door_R"])]
        )
        (rec,) = store.to_export_view()["animation"]["shots"]
        self.assertEqual(rec, {"clip": "A"})

    def test_empty_store(self):
        view = _store_with([]).to_export_view()
        self.assertEqual(list(view), ["animation"])
        self.assertEqual(view["animation"]["shots"], [])
        self.assertEqual(_takes(_store_with([])), [])
        self.assertIsNone(_store_with([]).export_records(), "an empty store clears")

    def test_export_records_is_the_one_shot_record_and_states_no_mode(self):
        store = _store_with([ShotBlock(0, "A", 1, 10)])
        records = store.export_records(ptk.ExportContext())
        self.assertEqual([r.key for r in records], [ptk.SceneRecords.SHOTS.key])
        self.assertEqual(
            records[0].payload,
            {
                "version": ptk.SceneRecords.SHOTS.version,
                "shots": [{"clip": "A"}],
                "fps": store.scene_fps,
            },
        )

    def test_resolve_clip_specs_orders_and_rounds(self):
        specs = resolve_clip_specs(
            [ShotBlock(0, "A", 1.4, 10.6), ShotBlock(1, "B", 11, 20)]
        )
        self.assertEqual(specs, [("A", 1, 11), ("B", 11, 20)])


class TestExportRoundTrip(MayaTkTestCase):
    """Channels published to data_export and the takes/metadata reaching an FBX."""

    def setUp(self):
        super().setUp()
        FbxUtils.reset_takes()  # global FBX state — start clean
        ShotStore.clear_active()
        ShotStore._auto_export_disabled = False  # session opt-out — start clean

    def tearDown(self):
        # Authoring a store auto-registers the "shots" preparer — tear the
        # session hook down so it can't leak into other suites.
        ShotStore.disable_auto_export()
        ShotStore._auto_export_disabled = False
        ShotStore.clear_active()
        super().tearDown()

    def test_publish_export_view_writes_channels(self):
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50, description="opening")
        store.define_shot("Outro", 51, 100)

        store.publish_export_view()

        self.assertNodeExists(DataNodes.EXPORT)
        meta_raw = DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key)
        self.assertIn("opening", meta_raw)
        # ONE record of clip names (the takes hold the ranges); no take list
        # is written beside it (the attr is never even created).
        meta = ptk.SceneRecords.SHOTS.load(DataNodes)
        self.assertEqual(
            meta["shots"],
            [{"clip": "Intro", "description": "opening"}, {"clip": "Outro"}],
        )
        self.assertFalse(
            cmds.attributeQuery("fbx_takes", node=DataNodes.EXPORT, exists=True)
        )

    def test_refresh_export_view_publishes_with_shots(self):
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50, description="opening")
        ShotStore.refresh_export_view()  # canonical no-arg preparer
        self.assertNodeExists(DataNodes.EXPORT)
        self.assertIn("opening", DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key))

    def test_refresh_export_view_noop_without_shots(self):
        ShotStore.set_active(ShotStore())  # active but empty
        ShotStore.refresh_export_view()
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))  # no empty carrier left

    def test_refresh_export_view_clears_stale_channels(self):
        """Deleting the last shot must clear the published channels — stale
        takes must not ride into the next export."""
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50)
        store.publish_export_view()
        self.assertIsNotNone(
            DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key)
        )

        store.remove_shot(store.shots[0].shot_id)
        ShotStore.refresh_export_view()
        self.assertIsNone(DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key))
        self.assertEqual(FbxUtils.apply_takes_from_node(), 0)

    def test_apply_takes_from_node(self):
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50)
        store.define_shot("Outro", 51, 100)
        store.publish_export_view()

        n = FbxUtils.apply_takes_from_node()
        self.assertEqual(n, 2)
        q = mel.eval("FBXExportSplitAnimationIntoTakes -q") or []
        self.assertTrue(any("Intro" in x for x in q))

    def test_no_shots_yields_no_takes(self):
        ShotStore.set_active(ShotStore())
        self.assertEqual(FbxUtils.apply_takes_from_node(), 0)

    def test_auto_takes_hook_applies_on_plain_export(self):
        cube = self.create_test_cube("hookCube")
        for t, v in ((1, 0), (50, 5), (100, 0)):
            cmds.setKeyframe(cube, attribute="translateX", t=t, v=v)
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50)
        store.define_shot("Outro", 51, 100)
        store.publish_export_view()

        FbxUtils.enable_auto_takes()
        try:
            self.assertTrue(FbxUtils.is_auto_takes_enabled())
            FbxUtils.reset_takes()  # none predefined — the hook must set them

            text = _export_selected_ascii([cube, DataNodes.EXPORT], "mtk_hook.fbx")

            self.assertIn("Intro", text)  # take set by the before-export hook
            self.assertIn("Outro", text)
            # kAfterExport cleared global take state.
            self.assertFalse(mel.eval("FBXExportSplitAnimationIntoTakes -q"))
        finally:
            FbxUtils.disable_auto_takes()
            # Authoring the store auto-registered the "shots" preparer, which
            # also holds the hook — drop it too before asserting teardown.
            ShotStore.disable_auto_export()
        self.assertFalse(FbxUtils.is_auto_takes_enabled())

    def test_enable_auto_export_republishes_fresh(self):
        cube = self.create_test_cube("freshCube")
        for t, v in ((1, 0), (50, 5), (100, 0)):
            cmds.setKeyframe(cube, attribute="translateX", t=t, v=v)
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50)
        store.publish_export_view()  # initial projection: only "Intro"

        ShotStore.enable_auto_export()
        try:
            self.assertTrue(FbxUtils.is_auto_takes_enabled())
            # Mutate AFTER enabling and WITHOUT republishing — the before-export
            # hook must regenerate both channels from the live store, so the late
            # shot can't be missing (the staleness fix).
            store.define_shot("LateAdd", 51, 100)
            FbxUtils.reset_takes()

            text = _export_selected_ascii([cube, DataNodes.EXPORT], "mtk_fresh.fbx")

            self.assertIn("LateAdd", text)  # fresh take, not the stale node
            self.assertIn(
                "LateAdd", DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key)
            )
        finally:
            ShotStore.disable_auto_export()
        self.assertFalse(FbxUtils.is_auto_takes_enabled())

    def test_exporter_task_publishes_includes_node_and_applies(self):
        import logging
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager

        cube = self.create_test_cube("taskCube")
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=50, v=5)

        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50)

        tm = TaskManager(logging.getLogger("test_takes"))
        tm.objects = [cmds.ls(cube, long=True)[0]]
        FbxUtils.reset_takes()

        tm.apply_declared_takes()

        # data_export carrier added to the export set, and takes realized.
        self.assertTrue(any(o.endswith(DataNodes.EXPORT) for o in tm.objects))
        self.assertTrue(mel.eval("FBXExportSplitAnimationIntoTakes -q"))

    def test_exporter_task_adds_nothing_when_no_shots_are_declared(self):
        """The task is default-on, so its no-op has to be a REAL no-op.

        The carrier ships with the clips its metadata names. Folded in before
        the take count was known, this task handed ``data_export`` back to a
        user who had deliberately unchecked *Export Scene Data Node* — on a
        scene with no shots at all, where there is nothing to describe.
        """
        import logging
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager

        cube = self.create_test_cube("noShotCube")
        # A carrier EXISTS (another producer's channel) but declares no takes,
        # which is the only case that can tell the two orderings apart.
        DataNodes.write(ptk.Scope.DELIVERABLE, "lightmaps", '{"records": []}')
        ShotStore.set_active(ShotStore())

        tm = TaskManager(logging.getLogger("test_takes_noop"))
        tm.objects = [cmds.ls(cube, long=True)[0]]
        FbxUtils.reset_takes()

        tm.apply_declared_takes()

        self.assertFalse(
            any(o.endswith(DataNodes.EXPORT) for o in tm.objects),
            "the carrier joined the export set without a take to justify it",
        )
        self.assertFalse(mel.eval("FBXExportSplitAnimationIntoTakes -q"))

    def test_full_roundtrip_ascii_fbx(self):
        cube = self.create_test_cube("rtCube")
        for t, v in ((1, 0), (50, 5), (100, 0)):
            cmds.setKeyframe(cube, attribute="translateX", t=t, v=v)

        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50, objects=[cube], description="opening")
        store.define_shot("Outro", 51, 100, description="closing")
        store.publish_export_view()

        self.assertEqual(FbxUtils.apply_takes_from_node(), 2)

        text = _export_selected_ascii([cube, DataNodes.EXPORT], "mtk_rt.fbx")

        self.assertIn("Intro", text)
        self.assertIn("Outro", text)
        self.assertIn('"animation"', text)  # metadata attr name survives
        self.assertIn("opening", text)  # metadata value survives

    def _keyed_shots(self, name="forkCube"):
        """A keyed cube and two shots on it, published: 2 takes declared."""
        cube = cmds.ls(self.create_test_cube(name), long=True)[0]
        for t, v in ((1, 0), (50, 5), (100, 0)):
            cmds.setKeyframe(cube, attribute="translateX", t=t, v=v)
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50, objects=[cube])
        store.define_shot("Outro", 51, 100, objects=[cube])
        store.publish_export_view()
        self.assertEqual(FbxUtils.apply_takes_from_node(), 2)
        FbxUtils.reset_takes()
        return cube, store

    def test_a_copy_whose_animated_objects_are_gone_declares_them_unless_dropped(self):
        """A Save As copy keeps its source's shot store verbatim, and with the
        animated objects deleted its shots describe nothing: 2026-09-24, a
        module forked from an 18-shot assembly declared all 18 as takes and
        its GLB carried none (clips_vs_takes and glb_envelope failed). They
        ship unless the scene leaves stale shots out (2026-10-21: "we probably
        shouldn't remove stale shots by default, but that can be an option");
        the store keeps them either way."""
        cube, store = self._keyed_shots()
        stash = cmds.duplicate(
            cmds.listConnections(cube, type="animCurve", source=True)[0]
        )[0]
        cmds.delete(cube)  # the fork's edit: the objects go, their keys too
        # A node that merely shares the leaf name is not the member, and a
        # curve that drives nothing (an interrupted export's leaked stash)
        # animates nothing.
        cmds.shadingNode("lambert", asShader=True, name="forkCube")
        self.assertTrue(cmds.keyframe(stash, query=True, keyframeCount=True))

        store.publish_export_view()
        record = ptk.SceneRecords.SHOTS.load(DataNodes)
        self.assertEqual([s["clip"] for s in record["shots"]], ["Intro", "Outro"])
        self.assertEqual(FbxUtils.apply_takes_from_node(), 2)
        FbxUtils.reset_takes()
        self.assertEqual(ShotStore.declared_range(), (1, 100))

        store.drop_stale_shots = True
        store.publish_export_view()

        self.assertIsNone(
            DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key)
        )
        self.assertEqual(FbxUtils.apply_takes_from_node(), 0)
        self.assertIsNone(ShotStore.declared_range(), "no bake range from them")
        self.assertEqual(len(store.shots), 2, "the store keeps what it was given")

    def test_a_parked_curve_keeps_no_dead_shot_declared(self):
        """Key Stash and SmartBake park a curve as a duplicate kept alive by
        ``message -> <registry>.<multi>``: a connection, but one that drives
        nothing, so its keys must not keep a dead shot declared (SmartBake's
        own restore skips message links for the same reason)."""
        from mayatk.anim_utils.smart_bake.bake_session import (
            BakeSessionStore,
            _BakeSessionStoreInternal,
        )

        cube, store = self._keyed_shots("parkedCube")
        parked = cmds.duplicate(
            cmds.listConnections(cube, type="animCurve", source=True)[0]
        )[0]
        # The registry SmartBake and Key Stash really park into.
        registry = _BakeSessionStoreInternal._ensure_stash_registry()
        cmds.connectAttr(
            f"{parked}.message",
            f"{registry}.{BakeSessionStore.STASH_REGISTRY_ATTR}",
            nextAvailable=True,
        )
        cmds.delete(cube)
        self.assertTrue(cmds.keyframe(parked, query=True, keyframeCount=True))

        self.assertEqual([s.name for s in store.stale_shots()], ["Intro", "Outro"])

    def test_a_renamed_member_keeps_its_shot_declared(self):
        """A rename leaves the stored path dangling but the keys in place --
        the exporter's own name repairs rename mid-export -- and a parent
        renamed away leaves the member findable by its leaf."""
        cube, store = self._keyed_shots("renameCube")
        group = cmds.group(cube, name="oldParent")
        cmds.rename(group, "newParent")

        store.publish_export_view()
        meta = ptk.SceneRecords.SHOTS.load(DataNodes)
        self.assertEqual([s["clip"] for s in meta["shots"]], ["Intro", "Outro"])

        cmds.rename(cmds.ls("renameCube", long=True)[0], "renamedCube")
        store.publish_export_view()
        meta = ptk.SceneRecords.SHOTS.load(DataNodes)
        # Kept for its keys, though the name it held is no object of this
        # scene's.
        self.assertEqual([s["clip"] for s in meta["shots"]], ["Intro", "Outro"])

    def test_a_renamed_hold_member_keeps_its_shot_declared(self):
        """Bug: a HOLD shot keys nothing in its frames, so only its members
        say it is live -- and members are stored by name: a rename the store
        was not told of (the Outliner, panel closed) made it stale and the
        export left its take out.
        Fixed: 2026-10-11 -- the store saves each member's node UUID
        (``member_ids``, additive) and the export finds a renamed member by
        it, naming it as it is now; the store is not changed.  A UUID that
        names no node keeps the old behavior."""
        keyed = cmds.ls(self.create_test_cube("keyedCube"), long=True)[0]
        for t, v in ((20, 0), (30, 5)):
            cmds.setKeyframe(keyed, attribute="translateX", t=t, v=v)
        hold = cmds.ls(self.create_test_cube("holdCube"), long=True)[0]  # no key
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Hold", 0, 10, objects=[hold])
        store.define_shot("Move", 20, 30, objects=[keyed])
        saved = store.to_dict()  # what a save writes
        self.assertEqual(saved["member_ids"][hold], cmds.ls(hold, uuid=True)[0])

        cmds.rename(hold, "renamedHold")
        (record,) = store.export_records()
        shots = record.payload["shots"]
        self.assertEqual([s["clip"] for s in shots], ["Hold", "Move"])
        self.assertEqual(store.shot_by_name("Hold").objects, [hold], "not changed")
        reopened = ShotStore.from_dict(saved)
        self.assertEqual(reopened.stale_shots(), [], "found by the saved UUID")

        cmds.delete("renamedHold")  # its UUID names nothing now
        self.assertEqual([s.name for s in store.stale_shots()], ["Hold"])

    def test_a_scoped_export_ships_every_take_and_names_no_member(self):
        """A selected or visible-only export ships every take, and its record
        names no member -- the record carries no ``objects`` since
        2026-10-20 (no reader used them), so it is the scene's own: not
        export-scoped, nothing to restore after the write."""
        cube, store = self._keyed_shots("inCube")
        out = cmds.ls(self.create_test_cube("outCube"), long=True)[0]
        store.update_shot(store.shot_by_name("Intro").shot_id, objects=[cube, out])
        root = cmds.group(cube, name="exportRoot")
        cmds.rename(root, "exportRootRenamed")  # the stored path now dangles
        ctx = ptk.ExportContext(scope=("exportRootRenamed",))

        (record,) = store.export_records(ctx)
        shots = record.payload["shots"]
        self.assertEqual([s["clip"] for s in shots], ["Intro", "Outro"])
        self.assertFalse(any("objects" in s for s in shots))
        (whole,) = store.export_records()
        self.assertEqual(whole.payload, record.payload)
        snap = ptk.ExportSnapshot.assemble(
            {ptk.SceneRecords.SHOTS: store.export_records}, ctx
        )
        self.assertEqual(list(snap.scene_wide), [], "nothing to restore")

    def test_removing_stale_shots_moves_no_key(self):
        """The shot list's Remove Stale Shots drops RECORDS: a Sequencer delete
        closes the gap behind a shot, which would retime the live one after."""
        gone, store = self._keyed_shots("goneCube")
        live = cmds.ls(self.create_test_cube("liveCube"), long=True)[0]
        for t, v in ((120, 0), (160, 3)):
            cmds.setKeyframe(live, attribute="translateY", t=t, v=v)
        store.define_shot("Live", 120, 160, objects=[live])
        cmds.delete(gone)

        removed = store.remove_stale_shots()

        self.assertEqual([s.name for s in removed], ["Intro", "Outro"])
        self.assertEqual(
            [(s.name, s.start, s.end) for s in store.shots], [("Live", 120, 160)]
        )
        self.assertEqual(cmds.keyframe(live, q=True, timeChange=True), [120.0, 160.0])

    def test_the_exporter_names_the_stale_shots_it_ships_or_leaves_out(self):
        """The warning names them and links the Shots window, whose All Shots
        group deletes them or leaves them out (the ``NOTE_PANELS`` the panel
        declares on its task manager)."""
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        cube, store = self._keyed_shots("exportForkCube")
        keep = cmds.ls(self.create_test_cube("keptCube"), long=True)[0]
        cmds.delete(cube)

        for drop, said, split in (
            (False, "2 stale shot(s) exported as takes that hold still", True),
            (True, "2 stale shot(s) left out", False),
        ):
            with self.subTest(drop_stale_shots=drop):
                store.drop_stale_shots = drop
                exporter = SceneExporter(log_level="WARNING")
                tm = exporter.task_manager
                tm.NOTE_PANELS = {ptk.SceneRecords.SHOTS.key: ("Open Shots", "shots")}
                tm.objects = [keep]
                try:
                    with self.assertLogs(exporter.logger, "WARNING") as logged:
                        tm.export_data_node()
                    stale = [line for line in logged.output if said in line]
                    self.assertTrue(stale, logged.output)
                    self.assertIn("action://show?ui=shots", stale[0])
                    tm.apply_declared_takes()
                    self.assertEqual(
                        bool(mel.eval("FBXExportSplitAnimationIntoTakes -q")), split
                    )
                finally:
                    tm.run_deferred_restores()
                    FbxUtils.reset_takes()

    def test_a_run_without_the_carrier_task_still_names_the_stale_shots(self):
        """Export Scene Data Node off: the takes task publishes instead, and
        the note and its Open Shots link reached the log only through the
        carrier task's summary -- this publish must say what it left out too."""
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        cube, store = self._keyed_shots("takesForkCube")
        keep = cmds.ls(self.create_test_cube("takesKeptCube"), long=True)[0]
        cmds.delete(cube)

        exporter = SceneExporter(log_level="WARNING")
        tm = exporter.task_manager
        tm.NOTE_PANELS = {ptk.SceneRecords.SHOTS.key: ("Open Shots", "shots")}
        tm.objects = [keep]
        try:
            with self.assertLogs(exporter.logger, "WARNING") as logged:
                tm.apply_declared_takes()
        finally:
            tm.run_deferred_restores()
        stale = [line for line in logged.output if "2 stale shot(s)" in line]
        self.assertTrue(stale, logged.output)
        self.assertIn("action://show?ui=shots", stale[0])


class TestShotStorePersistedPayload(MayaTkTestCase):
    """Characterization pin: the record the Maya store saves on
    ``data_internal`` -- through the scene persistence, as a session does --
    is a contract older scenes hold, so its spelling and bytes never move."""

    def setUp(self):
        super().setUp()
        ShotStore.clear_active()
        ShotStore._auto_export_disabled = False

    def tearDown(self):
        ShotStore.disable_auto_export()
        ShotStore._auto_export_disabled = False
        ShotStore.clear_active()
        super().tearDown()

    def _expected(self):
        return ShotStoreConformance.payload(
            {"pin_cube": cmds.ls("pin_cube", uuid=True)[0]}
        )

    def test_the_saved_record_is_pinned_byte_for_byte(self):
        from mayatk.anim_utils.shots._shots import MayaScenePersistence

        self.create_test_cube("pin_cube")
        ShotStore.set_persistence(MayaScenePersistence())
        store = ShotStoreConformance.fill(ShotStore())
        ShotStore.set_active(store)
        store.mark_dirty()
        ShotStore.flush_pending()
        self.assertEqual(
            DataNodes.read(ptk.Scope.PRIVATE, "shot_store"), self._expected()
        )

    def test_a_reloaded_store_saves_the_same_bytes(self):
        from mayatk.anim_utils.shots._shots import MayaScenePersistence

        self.create_test_cube("pin_cube")
        ShotStore.set_persistence(MayaScenePersistence())
        store = ShotStoreConformance.fill(ShotStore())
        ShotStore.set_active(store)
        store.mark_dirty()
        ShotStore.flush_pending()
        ShotStore.invalidate()  # the scene-open path: reload from the record
        reloaded = ShotStore.active()
        self.assertIsNot(reloaded, store)
        self.assertEqual(
            ptk.SceneRecords.SHOT_STORE.encode(reloaded.to_dict()), self._expected()
        )


class TestTheMayaShotsHost(MayaTkTestCase):
    """``mtk.ShotStore`` is pythontk's one store, running on the Maya host it
    resolves on first ask -- the scene, the persistence, the undo pairing."""

    def setUp(self):
        super().setUp()
        ShotStore.clear_active()
        cmds.undoInfo(state=True, infinity=True)

    def tearDown(self):
        ShotStore.clear_active()
        super().tearDown()

    def test_the_store_is_pythontks_on_the_maya_host(self):
        import mayatk as mtk
        from mayatk.anim_utils.shots._shots import MayaShotsHost

        self.assertIs(mtk.ShotStore, ptk.ShotStore)
        self.assertIs(mtk.MayaShotsHost, MayaShotsHost)
        self.assertIsInstance(ShotStore.running_host(), MayaShotsHost)
        self.assertIsInstance(ShotStore().host, ptk.ShotsHost)

    def test_active_installs_the_maya_persistence(self):
        from mayatk.anim_utils.shots._shots import MayaScenePersistence

        ShotStore.active()
        self.assertIsInstance(ShotStore._persistence, MayaScenePersistence)

    def test_a_scene_edit_is_one_named_step_its_point_is_paired_with(self):
        store = ShotStore()
        store.define_shot("A", 0, 10)
        with store.scene_edit("Grow Shot"):
            store.update_shot(0, end=20)
        paired, marker = store.peek_boundary_tag()
        self.assertTrue(paired, "an edit of the records puts a step on the queue")
        self.assertTrue(marker.startswith("shotSeq_GrowShot_"), marker)
        self.assertEqual(store.host.undo_queue_top(), marker)
        cmds.undo()
        # The undone chunk now names the redo queue's top: that is the step.
        self.assertTrue(store._native_step_crossed())

    def test_an_edit_that_changed_nothing_leaves_no_restore_point(self):
        store = ShotStore()
        store.define_shot("A", 0, 10)
        with store.scene_edit("Nothing"):
            pass
        self.assertFalse(store.has_boundary_snapshot())


class TestShotStoreLegacyPrefKeys(QuickTestCase):
    """Characterization pin: the pre-JSON QSettings keys the Maya store reads
    its detection prefs from once (``uitk`` / ``shots``, ``ShotStore/<pref>``)
    are a user's saved settings; their spelling never moves."""

    def test_the_legacy_keys_are_read_as_saved(self):
        from unittest import mock
        from mayatk.anim_utils.shots import _shots

        asked = []

        class _Settings:
            def __init__(self, org, app):
                asked.append((org, app))

            def value(self, key):
                asked.append(key)
                return None

        store = ShotStore()
        with (
            mock.patch.object(_shots, "QSettings", _Settings),
            mock.patch.object(ShotStore, "_prefs_path") as prefs_path,
            mock.patch.object(ShotStore, "save_user_prefs"),
        ):
            prefs_path.return_value.exists.return_value = False
            store._restore_user_prefs()
        self.assertEqual(
            asked,
            [
                ("uitk", "shots"),
                "ShotStore/detection_mode",
                "ShotStore/use_selected_keys",
                "ShotStore/select_on_load",
                "ShotStore/detection_threshold",
                "ShotStore/fit_mode",
                "ShotStore/initial_shot_length",
                "ShotStore/snap_whole_frames",
            ],
        )


class TestCsvToFbxPipeline(MayaTkTestCase):
    """End-to-end: shot-manifest CSV → ShotStore → exporter task → FBX.

    Verifies the full chain a Unity import depends on: shot names become
    AnimStacks, and the CSV-sourced description/section land in the embedded
    ``animation``.
    """

    CSV = (
        "SECTION A: Intro Sequence\n"
        "Step,Step Contents,Asset Names,Voice Support\n"
        "A01.),Open the hangar doors,door_L,Doors opening\n"
        "A02.),Raise the platform,platform,Platform rising\n"
    )

    def setUp(self):
        super().setUp()
        FbxUtils.reset_takes()
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.clear_active()
        super().tearDown()

    def _write_csv(self):
        # temp_tests/, PID-qualified: the harness owns teardown there, and a
        # scoped run's concurrent processes cannot collide on the name.
        path = self.temp_path(f"shot_export_view_{os.getpid()}.csv")
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.CSV)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def test_csv_to_fbx_carries_names_and_descriptions(self):
        from mayatk.anim_utils.shots.shot_manifest._shot_manifest import ShotManifest
        from mayatk.env_utils.scene_exporter.task_manager import TaskManager
        import logging

        # Scene objects matching the CSV asset names, animated.
        door = self.create_test_cube("door_L")
        plat = self.create_test_cube("platform")
        for obj in (door, plat):
            cmds.setKeyframe(obj, attribute="translateY", t=1, v=0)
            cmds.setKeyframe(obj, attribute="translateY", t=100, v=5)

        # CSV → ShotStore (the real manifest ingestion path).
        store = ShotStore()
        ShotStore.set_active(store)
        builder, steps = ShotManifest.from_csv(self._write_csv(), store)
        builder.sync(
            steps,
            apply_behaviors=False,
            ranges={"A01": (1.0, 50.0), "A02": (51.0, 100.0)},
        )

        # Store populated from the CSV.
        self.assertEqual({s.name for s in store.shots}, {"A01", "A02"})
        a01 = store.shot_by_name("A01")
        self.assertEqual(a01.description, "Open the hangar doors")
        self.assertEqual(a01.metadata.get("section"), "A")

        # Export view carries it, keyed by clip name; one take per shot.
        view = store.to_export_view()
        self.assertEqual(
            [(t["name"], t["start"], t["end"]) for t in _takes(store)],
            [("A01", 1, 50), ("A02", 51, 100)],
        )
        rec = view["animation"]["shots"][0]
        self.assertEqual(rec["clip"], "A01")
        self.assertEqual(rec["description"], "Open the hangar doors")
        # The manifest's keys ride with it (record v3), its section among
        # them; the build's own records stay in the scene.
        self.assertEqual(rec["metadata"].get("section"), "A")
        self.assertNotIn(ShotManifest.BUILT, rec["metadata"])

        # Exporter task: publish → include carrier → realize takes.
        tm = TaskManager(logging.getLogger("test_pipeline"))
        tm.objects = cmds.ls([door, plat], long=True)
        tm.apply_declared_takes()
        self.assertTrue(any(o.endswith(DataNodes.EXPORT) for o in tm.objects))

        # Export to ASCII FBX and confirm everything Unity needs is present.
        text = _export_selected_ascii(tm.objects, "mtk_pipeline.fbx")

        # Two named AnimStacks (→ Unity clips).
        self.assertIn("A01", text)
        self.assertIn("A02", text)
        # Embedded metadata: attr name + CSV-sourced description survive
        # inside the FBX user-property JSON (escaping-agnostic).
        self.assertIn('"animation"', text)
        self.assertIn("Open the hangar doors", text)


if __name__ == "__main__":
    unittest.main()
