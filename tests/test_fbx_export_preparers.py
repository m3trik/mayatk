# !/usr/bin/python
# coding=utf-8
"""Tests for the FBX export-metadata registry on ``FbxUtils``.

Producers RETURN scene records (``ptk.SceneRecords``) and ``FbxUtils.publish``
commits them once, in dependency order, with the exporter's decisions as
input; stagers mutate the scene for a write and undo it after; the session
hook runs whatever a subsystem opted in to for ANY FBX export.  Covers the
hook lifecycle (install, reload safety, ref-counted teardown, fault
isolation), the producer contract, the handoff block the commit stamps, and
the real Audio + Shots composition reaching one ASCII FBX.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import pythontk as ptk
from base_test import MayaTkTestCase

import maya.cmds as cmds
from maya import mel

from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.anim_utils.shots._shots import ShotStore
from mayatk.audio_utils._audio_utils import AudioUtils
from mayatk.audio_utils.audio_clips._audio_clips import AudioClips

SR = ptk.SceneRecords


def _export_selected_ascii(nodes, fname="mtk_preparers.fbx"):
    out = os.path.join(tempfile.gettempdir(), fname)
    try:
        mel.eval("FBXExportInAscii -v true")
        cmds.select(list(nodes), replace=True)
        cmds.file(
            out, force=True, options="v=0;", type="FBX export", exportSelected=True
        )
        with open(out, encoding="utf-8", errors="ignore") as f:
            return f.read()
    finally:
        # Sticky session state: left on, every later write in this mayapy
        # (the next test module in the chunk) wrote ASCII too.
        mel.eval("FBXExportInAscii -v false")
        if os.path.exists(out):
            os.remove(out)


def _clear_export_state():
    for key in list(FbxUtils._session_producers):
        FbxUtils.disable_export_producer(key)
    for name in list(FbxUtils._session_stagers):
        FbxUtils.unregister_export_stager(name)
    FbxUtils.disable_auto_takes()
    FbxUtils.reset_takes()


def _stub_producers(table):
    """Patch the resolved producer table for one test (the real table imports
    every subsystem; a stub keeps a test about ordering about ordering)."""
    return mock.patch.object(
        FbxUtils, "producers", staticmethod(lambda only=None: dict(table))
    )


class TestSessionHook(MayaTkTestCase):
    """The any-export hook: lifecycle and composition with stub stagers."""

    def setUp(self):
        super().setUp()
        _clear_export_state()

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def test_a_session_stager_installs_the_hook_and_runs_once(self):
        cube = self.create_test_cube("prepCube")
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=10, v=1)

        ran = []
        FbxUtils.register_export_stager(
            "stub",
            prepare=lambda: ran.append("prepare"),
            finish=lambda: ran.append("finish"),
        )
        self.assertTrue(FbxUtils.is_auto_takes_enabled())

        _export_selected_ascii([cube])
        self.assertEqual(ran, ["prepare", "finish"], "exactly once each, in order")

    def test_an_export_selection_ships_the_stored_records_narrowed_to_it(self):
        """A raw Export Selection (File > Export Selection, ``FbxUtils.export``)
        reaches only this hook, which published unscoped: the file shipped
        both cubes' lightmaps and the other cube's shadow plane (measured
        2026-10-31, ``_scope_probe.py`` path D). A selected write is scoped
        to the selection (``MFileIO.exportType``); the scene keeps its whole
        copy, and an Export All ships it whole. Added: 2026-10-31"""
        keep = cmds.polyCube(name="KEEP_cube")[0]
        cmds.polyCube(name="DROP_cube")
        SR.LIGHTMAPS.save(
            DataNodes,
            {"objects": [{"name": "KEEP_cube", "map": "K.exr"}, {"name": "DROP_cube", "map": "D.exr"}]},
        )
        SR.SHADOWS.save(DataNodes, {"planes": [{"name": "DROP_cube_shadow"}]})
        FbxUtils.enable_auto_takes()  # the hook, as any opted-in tool installs it
        out = os.path.join(tempfile.gettempdir(), "mtk_raw_selection.fbx")
        self.addCleanup(lambda: os.path.exists(out) and os.remove(out))
        keys = [SR.LIGHTMAPS.key, SR.SHADOWS.key]

        FbxUtils.export(out, objects=[keep, DataNodes.EXPORT], selection_only=True)
        shipped = ptk.FbxMedia.records(out, keys)
        self.assertEqual(
            [o["name"] for o in shipped[SR.LIGHTMAPS.key]["objects"]], ["KEEP_cube"]
        )
        self.assertNotIn(SR.SHADOWS.key, shipped, "no plane of the selection")
        self.assertEqual(len(SR.LIGHTMAPS.load(DataNodes)["objects"]), 2)
        self.assertTrue(SR.SHADOWS.load(DataNodes)["planes"], "the scene keeps its copy")

        FbxUtils.export(out, selection_only=False)
        whole = ptk.FbxMedia.records(out, keys)
        self.assertEqual(len(whole[SR.LIGHTMAPS.key]["objects"]), 2, "Export All: whole")

    def test_scratch_export_stands_the_hook_down(self):
        """A throwaway write (a UV round-trip's duplicates) inside
        ``scratch_export`` stages nothing and leaves the depth counter
        balanced; the very next plain export stages again. Added:
        2026-09-05 -- the RizomUV round-trip left ``data_export`` behind
        whenever a session subsystem was armed."""
        cube = self.create_test_cube("scratchCube")
        ran = []
        FbxUtils.register_export_stager("stub", prepare=lambda: ran.append(True))

        with FbxUtils.scratch_export():
            _export_selected_ascii([cube])
        self.assertEqual(ran, [], "nothing may stage inside a scratch bracket")
        self.assertEqual(FbxUtils._export_depth, 0, "bracket must balance")

        _export_selected_ascii([cube])
        self.assertEqual(ran, [True], "the session hook is back after the bracket")

    def test_bracket_depth_is_one_counter_across_a_module_reload(self):
        """A reload rebinds ``FbxUtils`` to a NEW class while every module that
        imported the name keeps the OLD one; a bracket opened on one copy must
        be visible from the other, or a hook fires inside a scratch export
        (measured in the 2026-09-05 GUI pass)."""
        import importlib
        import mayatk.env_utils.fbx_utils as fu

        old = fu.FbxUtils
        self.addCleanup(setattr, fu, "FbxUtils", old)
        with old.scratch_export():
            new = importlib.reload(fu).FbxUtils
            self.assertIsNot(new, old)
            self.assertGreater(new._export_depth, 0, "the new copy sees the bracket")
            with new.export_prepared():  # nested on the other copy: still one
                self.assertEqual(old._export_depth, new._export_depth)
        self.assertEqual(old._export_depth, 0)
        self.assertEqual(new._export_depth, 0)

    def test_a_reload_does_not_leave_the_previous_copys_hook_armed(self):
        """A live dev reload rebinds the manager too; the previous copy's
        callback must be removed by id, or every export runs both copies."""
        import importlib
        import mayatk.core_utils.script_job_manager as sjm
        import mayatk.env_utils.fbx_utils as fu

        old_fu, old_sjm = fu.FbxUtils, sjm.ScriptJobManager
        self.addCleanup(setattr, fu, "FbxUtils", old_fu)
        self.addCleanup(setattr, sjm, "ScriptJobManager", old_sjm)

        cube = self.create_test_cube("reloadHookCube")
        ran = []
        old_fu.register_export_stager("stub", prepare=lambda: ran.append("old"))

        importlib.reload(sjm)
        new = importlib.reload(fu).FbxUtils
        self.assertIsNot(new, old_fu)
        self.addCleanup(new.disable_auto_takes)
        self.addCleanup(new.unregister_export_stager, "stub")
        new.register_export_stager("stub", prepare=lambda: ran.append("new"))

        _export_selected_ascii([cube])
        self.assertEqual(ran, ["new"], f"the previous copy's hook is armed: {ran}")

    def test_a_PURGED_reimport_rearms_the_hook_on_the_new_copy(self):
        """A purge-and-reimport (what the harness does between modules) gives
        the new copy its own dict; the callback Maya holds must be re-armed on
        it, or the hook runs a purged copy's registries forever."""
        import importlib

        name = "mayatk.env_utils.fbx_utils"
        old_mod = sys.modules[name]
        old_fu = old_mod.FbxUtils
        import mayatk.env_utils as env_pkg

        self.addCleanup(setattr, env_pkg, "fbx_utils", old_mod)
        self.addCleanup(sys.modules.__setitem__, name, old_mod)

        cube = self.create_test_cube("purgeHookCube")
        ran = []
        old_fu.register_export_stager("stub", prepare=lambda: ran.append("old"))

        del sys.modules[name]
        new = importlib.import_module(name).FbxUtils
        self.assertIsNot(new, old_fu, "the purge must yield a genuinely new class")
        self.addCleanup(new.disable_auto_takes)
        self.addCleanup(new.unregister_export_stager, "stub")
        new.register_export_stager("stub", prepare=lambda: ran.append("new"))

        _export_selected_ascii([cube])
        self.assertEqual(ran, ["new"], f"the hook is bound to the purged copy: {ran}")

    def test_stagers_prepare_in_registration_order_and_finish_in_reverse(self):
        cube = self.create_test_cube("prepCube2")
        order = []
        for name in ("a", "b"):
            FbxUtils.register_export_stager(
                name,
                prepare=lambda n=name: order.append(f"+{n}"),
                finish=lambda n=name: order.append(f"-{n}"),
            )
        _export_selected_ascii([cube])
        self.assertEqual(order, ["+a", "+b", "-b", "-a"])

    def test_a_bracket_that_fails_to_open_finishes_what_it_staged(self):
        """``begin_export`` stages, then publishes. A publish that raises
        leaves the caller no bracket to ``end_export``, so the stagers finish
        on the way out and the depth is left as it was found."""
        ran = []
        FbxUtils.register_export_stager(
            "stub",
            prepare=lambda: ran.append("prepare"),
            finish=lambda: ran.append("finish"),
        )
        with mock.patch.object(FbxUtils, "publish", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                FbxUtils.begin_export(FbxUtils.export_context(), stagers=())
        self.assertEqual(ran, ["prepare", "finish"])
        self.assertEqual(FbxUtils._export_depth, 0)

    def test_the_hook_holds_while_anything_needs_it(self):
        FbxUtils.enable_export_producer(SR.SHOTS)
        FbxUtils.register_export_stager("b", prepare=lambda: None)
        self.assertTrue(FbxUtils.is_auto_takes_enabled())
        FbxUtils.disable_export_producer(SR.SHOTS)
        self.assertTrue(FbxUtils.is_auto_takes_enabled(), "the stager still holds it")
        FbxUtils.unregister_export_stager("b")
        self.assertFalse(FbxUtils.is_auto_takes_enabled(), "last holder gone")

    def test_one_stager_failure_does_not_abort_the_export(self):
        cube = self.create_test_cube("prepCube3")
        ran = []

        def boom():
            raise RuntimeError("stager blew up")

        FbxUtils.register_export_stager("bad", prepare=boom)
        FbxUtils.register_export_stager("good", prepare=lambda: ran.append(True))

        text = _export_selected_ascii([cube])  # must still produce the FBX
        self.assertTrue(ran)
        self.assertIn("prepCube3", text)

    def test_explicit_enable_is_independent_and_shares_the_hook(self):
        self.assertFalse(FbxUtils.is_auto_takes_enabled())
        FbxUtils.enable_auto_takes()
        self.assertTrue(FbxUtils.is_auto_takes_enabled())
        FbxUtils.register_export_stager("a", prepare=lambda: None)
        FbxUtils.disable_auto_takes()  # explicit off, but a stager remains
        self.assertTrue(FbxUtils.is_auto_takes_enabled())
        FbxUtils.unregister_export_stager("a")
        self.assertFalse(FbxUtils.is_auto_takes_enabled())

    def test_the_hook_publishes_only_the_opted_in_producers(self):
        """A File > Export runs the producers a subsystem enabled -- in
        dependency order, the reader handed the record it reads -- and no
        other: the session hook is opt-in per subsystem."""
        cube = self.create_test_cube("hookCube")
        seen = []

        def shots(ctx):
            seen.append("shots")
            return SR.SHOTS.make({"shots": [{"clip": "A"}]})

        def audio(ctx):
            seen.append(("audio", ctx.record(SR.SHOTS)["shots"][0]["clip"]))
            return None

        def lightmaps(ctx):
            seen.append("lightmaps")
            return None

        FbxUtils.enable_export_producer(SR.AUDIO)
        FbxUtils.enable_export_producer(SR.SHOTS)
        table = {SR.AUDIO: audio, SR.SHOTS: shots, SR.LIGHTMAPS: lightmaps}
        with mock.patch.object(
            FbxUtils,
            "producers",
            staticmethod(
                lambda only=None: {
                    s: f
                    for s, f in table.items()
                    if only is None or s.key in {SR.resolve(k).key for k in only}
                }
            ),
        ):
            _export_selected_ascii([cube])
        self.assertEqual(seen, ["shots", ("audio", "A")])


class TestSessionHookShipsTheEffectCurves(MayaTkTestCase):
    """A File > Export ships the scene's effect curves in the
    ``render_effects`` record, one set per take, and stages nothing in the
    scene: authoring a channel opts the record into the any-export hook, as
    authoring a shot or a sound does. Before the record carried its curves the
    hook staged a curve-proxy Empty per channel when it split takes; with the
    proxies retired, a File > Export carried no curve at all until the
    channel opted in. Added: 2026-10-04, rewritten 2026-12-06."""

    def setUp(self):
        super().setUp()
        _clear_export_state()
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.disable_auto_export()
        ShotStore.clear_active()
        _clear_export_state()
        super().tearDown()

    def _faded_cube(self):
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        cube = self.create_test_cube("fadeHost")
        RenderEffects.create(objects=[cube], mode="attribute")
        for frame, value in ((1, 0.0), (30, 1.0), (60, 0.0)):
            cmds.setKeyframe(cube, attribute="opacity", time=frame, value=value)
        cmds.playbackOptions(minTime=1, maxTime=60)
        return cube

    def _file_export(self, nodes, fname):
        out = os.path.join(tempfile.gettempdir(), fname)
        self.addCleanup(lambda: os.path.exists(out) and os.remove(out))
        cmds.select(list(nodes), replace=True)
        cmds.file(out, force=True, options="v=0;", type="FBX export", exportSelected=True)
        return ptk.FbxMedia.record(out, ptk.SceneRecords.VISIBILITY.key)

    def test_a_split_export_ships_each_takes_opacity_curve(self):
        cube = self._faded_cube()
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("FadeIn", 1, 30)
        store.define_shot("FadeOut", 31, 60)
        DataNodes.ensure_export()
        ShotStore.enable_auto_export()

        record = self._file_export([cube, DataNodes.EXPORT], "mtk_split_curves.fbx")

        self.assertIsNotNone(record, "the write carried no render_effects record")
        curves = {(c["clip"], c["channel"]) for c in record["curves"] if c["target"] == "fadeHost"}
        self.assertEqual(curves, {("FadeIn", "opacity"), ("FadeOut", "opacity")})
        self.assertEqual(cmds.ls("*__opacity"), [], "the write staged a node")

    def test_a_shot_that_moves_nothing_is_a_take_an_importer_makes_a_clip_of(self):
        """The shots only fade, and the last does nothing at all: no node is
        keyed, and Unity 6000.3 imports no clip of such a file (measured
        2026-12-06), so the carrier holds every take."""
        cube = self._faded_cube()
        cmds.playbackOptions(minTime=1, maxTime=90)
        store = ShotStore()
        ShotStore.set_active(store)
        for name, start, end in (("FadeIn", 1, 30), ("FadeOut", 31, 60), ("Title", 61, 90)):
            store.define_shot(name, start, end)
        DataNodes.ensure_export()
        ShotStore.enable_auto_export()
        self._file_export([cube, DataNodes.EXPORT], "mtk_still_takes.fbx")
        fbx = ptk.FbxFile.load(
            os.path.join(tempfile.gettempdir(), "mtk_still_takes.fbx"), span_arrays=("KeyTime",)
        )
        self.assertEqual(fbx.take_names(), ["FadeIn", "FadeOut", "Title"])
        windows, curves = fbx.take_windows(), fbx.take_curves()
        for take, (start, end) in windows.items():
            first, last, count = curves[take][(DataNodes.EXPORT, "Lcl Translation", "d|X")]
            self.assertEqual(count, 2, take)
            self.assertAlmostEqual(first / fbx.TICKS_PER_SECOND, start, places=6, msg=take)
            self.assertAlmostEqual(last / fbx.TICKS_PER_SECOND, end, places=6, msg=take)

    def test_an_export_with_no_shots_ships_its_one_takes_curve(self):
        cube = self._faded_cube()
        DataNodes.ensure_export()

        record = self._file_export([cube, DataNodes.EXPORT], "mtk_one_take_curves.fbx")

        self.assertIsNotNone(record, "the write carried no render_effects record")
        self.assertEqual(
            {(c["clip"], c["target"], c["channel"]) for c in record["curves"]},
            {("", "fadeHost", "opacity")},
        )


class TestSessionHookShipsOneTakePerShot(MayaTkTestCase):
    """A File > Export through the opt-in hook ships exactly the shots'
    takes: Maya writes its whole-timeline ``Take 001`` beside a split, and
    the hook drops it after the write with the step the Scene Exporter and
    the hand-offs use (``FbxUtils.drop_undeclared_takes``). Before the fix
    the file carried ``['Take 001', 'Intro', 'Outro']``. Added: 2026-11-05."""

    def setUp(self):
        super().setUp()
        _clear_export_state()
        ShotStore.clear_active()

    def tearDown(self):
        ShotStore.clear_active()
        _clear_export_state()
        super().tearDown()

    def _keyed_cube(self):
        cmds.currentUnit(time="film")
        cube = self.create_test_cube("takeCube")
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=60, v=10)
        cmds.playbackOptions(minTime=1, maxTime=60)
        return cube

    def _file_export(self, fname, cube):
        out = os.path.join(tempfile.gettempdir(), fname)
        self.addCleanup(lambda: os.path.exists(out) and os.remove(out))
        cmds.select(cube, replace=True)
        cmds.file(
            out, force=True, options="v=0;", type="FBX export", exportSelected=True
        )
        return ptk.FbxFile.load(out, raw_payloads=False)

    def test_a_file_export_ships_one_take_per_shot_and_no_other(self):
        cube = self._keyed_cube()
        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 30)
        store.define_shot("Outro", 31, 60)
        FbxUtils.enable_auto_takes()

        fbx = self._file_export("mtk_hook_takes.fbx", cube)

        self.assertEqual(sorted(fbx.take_names()), ["Intro", "Outro"])
        windows = fbx.take_windows()  # seconds; the scene runs at film (24 fps)
        self.assertAlmostEqual(windows["Intro"][0] * 24, 1, places=3)
        self.assertAlmostEqual(windows["Outro"][1] * 24, 60, places=3)

    def test_a_file_export_with_no_shots_keeps_its_one_whole_timeline_take(self):
        cube = self._keyed_cube()
        FbxUtils.enable_auto_takes()

        fbx = self._file_export("mtk_hook_no_shots.fbx", cube)

        self.assertEqual(len(fbx.take_names()), 1, fbx.take_names())


class TestProducerContract(MayaTkTestCase):
    """What the export pipeline relies on from the producer table."""

    def setUp(self):
        super().setUp()
        _clear_export_state()

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def test_every_producer_is_a_declared_deliverable_record(self):
        specs = SR.check_producers(FbxUtils.PRODUCERS)
        self.assertEqual(len(specs), len(FbxUtils.PRODUCERS))
        resolved = FbxUtils.producers()
        self.assertEqual(
            set(resolved), set(FbxUtils.PRODUCERS), "every producer imports"
        )

    def test_producers_are_pure_on_an_empty_scene(self):
        """A producer RETURNS its record and never writes: on an empty scene
        each returns nothing and no carrier appears."""
        ctx = FbxUtils.export_context()
        for spec, produce in FbxUtils.producers().items():
            self.assertIsNone(produce(ctx), spec.key)
        self.assertIsNone(DataNodes.get_export_node(create=False))
        self.assertIsNone(DataNodes.get_internal_node(create=False))

    def test_a_decision_is_an_input_so_a_second_publish_cannot_undo_it(self):
        """Publishing again with the same context produces the same record.
        The old pipeline patched decisions on after the producers, and the
        bracket's second producer run overwrote the patch (three exports
        shipped the wrong clip origin while logging the right one). The shot
        record states its clips alone (v3): no mode, no range -- and the
        scene's rate, for a GLB."""
        cube = self.create_test_cube("modeCube")
        cmds.setKeyframe(cube, attribute="translateX", t=1, v=0)
        cmds.setKeyframe(cube, attribute="translateX", t=20, v=1)
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        store.define_shot("Intro", 1, 20)

        ctx = FbxUtils.export_context()
        first = FbxUtils.publish(ctx)
        second = FbxUtils.publish(FbxUtils.export_context())
        meta = SR.SHOTS.load(DataNodes)
        rate = mel.eval("currentTimeUnitToFPS")
        self.assertEqual(
            meta, {"version": SR.SHOTS.version, "shots": [{"clip": "Intro"}], "fps": rate}
        )
        self.assertEqual(
            first.written[SR.SHOTS.key], second.written[SR.SHOTS.key], "idempotent"
        )

    def test_a_handoff_publish_refreshes_only_derived_records(self):
        """A bridge that merely ships the carrier is not the authority on an
        authored record: a lightmap manifest the scene's markers no longer
        describe survives a HANDOFF publish (measured: a full refresh from a
        preview push wiped it and previewed the asset unlit)."""
        SR.LIGHTMAPS.save(DataNodes, {"objects": [{"name": "kept"}]})
        FbxUtils.publish(FbxUtils.export_context(mode=ptk.ExportContext.HANDOFF))
        self.assertEqual(SR.LIGHTMAPS.load(DataNodes)["objects"], [{"name": "kept"}])
        FbxUtils.publish(FbxUtils.export_context())  # a pipeline IS the authority
        self.assertIsNone(SR.LIGHTMAPS.load(DataNodes))

    def test_a_scoped_context_names_every_node_the_write_ships(self):
        """The host names the shipped nodes once (``ExportContext.nodes``):
        each root and all under it, shapes included, as the file names them.
        Added: 2026-10-31"""
        keep = cmds.group(cmds.polyCube(name="KEEP_cube")[0], name="KEEP_grp")
        cmds.polyCube(name="DROP_cube")
        ctx = FbxUtils.export_context(scope=tuple(cmds.ls(keep, long=True)))
        self.assertEqual(ctx.nodes, frozenset({"KEEP_grp", "KEEP_cube", "KEEP_cubeShape"}))
        self.assertTrue(ctx.ships("|KEEP_grp|KEEP_cube"))
        self.assertFalse(ctx.ships("DROP_cube"))
        self.assertIsNone(FbxUtils.export_context().nodes, "no scope: the whole scene")

    def test_a_scoped_fbx_context_names_the_ancestors_its_write_keeps(self):
        """The FBX writer keeps a node's parent chain (``ships_parent_chain``),
        so a record naming an ancestor ships (2026-11-11: a LOD group above
        levels exported alone shipped unrecorded); a USD write names none."""
        cube = cmds.polyCube(name="KEEP_cube")[0]
        grp = cmds.group(cube, name="KEEP_grp")
        cmds.group(grp, name="KEEP_top")
        scope = (cmds.ls("KEEP_cube", long=True)[0],)
        self.assertLessEqual({"KEEP_top", "KEEP_grp", "KEEP_cube"}, FbxUtils.export_context(scope=scope).nodes)
        self.assertNotIn("KEEP_grp", FbxUtils.export_context(scope=scope, writer="usd").nodes)

    def test_a_scoped_handoff_ships_the_stored_bake_narrowed_and_keeps_it_whole(self):
        """A hand-off refreshes only the derived records, so the authored ones
        shipped as stored -- both cubes' lightmaps and the other cube's shadow
        plane, and the Unity bridge embedded their maps (measured 2026-10-31,
        ``_scope_probe.py``). The write ships the copy narrowed to what it
        sends; the scene keeps its whole copy. Added: 2026-10-31"""
        keep = cmds.polyCube(name="KEEP_cube")[0]
        cmds.polyCube(name="DROP_cube")
        SR.LIGHTMAPS.save(
            DataNodes,
            {"objects": [{"name": "KEEP_cube", "map": "K.exr"}, {"name": "DROP_cube", "map": "D.exr"}]},
        )
        SR.SHADOWS.save(DataNodes, {"planes": [{"name": "DROP_cube_shadow"}]})
        ctx = FbxUtils.export_context(
            mode=ptk.ExportContext.HANDOFF, scope=tuple(cmds.ls(keep, long=True))
        )
        with FbxUtils.export_prepared(ctx):
            shipped = SR.LIGHTMAPS.load(DataNodes)
            self.assertEqual([o["name"] for o in shipped["objects"]], ["KEEP_cube"])
            self.assertIsNone(SR.SHADOWS.load(DataNodes), "no plane of the send")
        self.assertEqual(len(SR.LIGHTMAPS.load(DataNodes)["objects"]), 2)
        self.assertEqual(
            SR.SHADOWS.load(DataNodes)["planes"][0]["name"], "DROP_cube_shadow"
        )

    def test_a_frame_record_states_meters_whatever_the_writers_unit(self):
        """The writer states its unit once (``ExportContext.unit_scale``); a
        record in glTF's frame (shadows v4) states meters whatever it says,
        with no ``unit_scale`` beside them. Added: 2026-10-31; v4: 2026-12-05
        (the record was labeled with the writer's unit)"""
        from mayatk.core_utils.units import Units
        from mayatk.rig_utils.shadow_rig._shadow_rig import ShadowRig

        cube = cmds.polyCube(name="unit_cube")[0]
        ShadowRig.create([cube], light_pos=(5, 10, 5), texture_res=16)
        scene = Units.metres_per("working")
        self.assertEqual(FbxUtils.export_context().unit_scale, scene)
        self.assertEqual(FbxUtils.export_context(writer="usd").unit_scale, scene)
        stated = ShadowRig.export_record(FbxUtils.export_context(unit_scale=1.0))
        bare = ShadowRig.export_record(ptk.ExportContext())
        self.assertNotIn("unit_scale", stated.payload)
        self.assertEqual(stated.payload, bare.payload, "the writer's unit changes nothing")

    def test_a_session_stager_stages_before_the_producers_read(self):
        """Producers see the staged scene even outside a bracket: a preview
        that must detach before its record is read registers a stager, and a
        pipeline publish runs its prepare first."""
        order = []
        FbxUtils.register_export_stager("detach", prepare=lambda: order.append("stage"))

        def shots(ctx):
            order.append("produce")
            return None

        with _stub_producers({SR.SHOTS: shots}):
            FbxUtils.publish()
        self.assertEqual(order, ["stage", "produce"])


class TestExportHandoffBlock(MayaTkTestCase):
    """The standalone-reader contract every commit stamps onto ``data_export``."""

    def setUp(self):
        super().setUp()
        _clear_export_state()

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def test_never_manufactures_a_carrier(self):
        """An absent ``data_export`` means the scene has no in-band metadata;
        stamping a description of nothing would put a stray node in every
        deliverable."""
        self.assertIsNone(DataNodes.get_export_node(create=False))
        FbxUtils.publish()
        self.assertIsNone(DataNodes.get_export_node(create=False))

    def test_describes_what_the_producers_actually_wrote(self):
        """Stamped by the commit AFTER every record is written, from the
        channels the carrier then holds."""
        cube = cmds.polyCube(name="handoffBox")[0]
        # The set its marker names, at UV index 1: one an object lacks is
        # refused, never published on faith (lightmaps v3, 2026-11-07).
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="lightmap")
        cmds.addAttr(cube, longName="lightmapInfo", dataType="string")
        cmds.setAttr(
            f"{cube}.lightmapInfo",
            json.dumps(
                {
                    "map": "handoffBox_LightMap.exr",
                    "uv_set": "lightmap",
                    "intensity": 1.0,
                    "scaleOffset": [1.0, 1.0, 0.0, 0.0],
                }
            ),
            type="string",
        )
        FbxUtils.publish()

        block = SR.HANDOFF.load(DataNodes)
        self.assertTrue(block, "the carrier has channels, so it must describe them")
        self.assertEqual(block["version"], SR.HANDOFF.version)
        # The fundamentals at the top, the rest under 'extras'.
        self.assertEqual(
            sorted(block),
            ["assembly", "extras", "instructions", "left_out", "records", "version"],
        )
        # A source is all 'extras' holds: where the file came from.
        source = {k: v for k, v in FbxUtils.export_context().source.items() if v}
        self.assertEqual(block["extras"], {"source": source})
        self.assertEqual(block["extras"]["source"]["application"], "maya")
        # Each record the carrier holds is a part of the approved scene, at its
        # data's address -- never the handoff itself.
        parts = {row["part"]: row["data"] for row in block["assembly"]}
        self.assertEqual(parts["lightmaps"], ["data_export.lightmaps"])
        addresses = [address for data in parts.values() for address in data]
        self.assertNotIn("data_export.handoff", addresses, "not itself")
        # The sentence the whole block exists for -- the lightmaps row's own,
        # so a file without lightmaps is told nothing of them.
        specs = {row["part"]: row["spec"] for row in block["assembly"]}
        self.assertIn("wired to no material", specs["lightmaps"])
        self.assertNotIn("wired to no material", block["instructions"])
        # The per-object marker restates its manifest entry; the deliverable
        # leaves it out, so the text names no such property.
        self.assertNotIn("lightmapInfo", block["instructions"])

    def test_the_session_hook_path_stamps_it_too(self):
        """File > Export and the Game Exporter run the session hook, which
        always publishes -- even with no producer opted in -- so every FBX
        written outside the Scene Exporter describes the channels it carries."""
        DataNodes.write(ptk.Scope.DELIVERABLE, "audio", "1:beep")
        FbxUtils._on_before_export()
        FbxUtils._on_after_export()
        block = SR.HANDOFF.load(DataNodes)
        self.assertTrue(block, "the session-hook path must describe the carrier too")
        parts = {row["part"]: row["data"] for row in block["assembly"]}
        self.assertEqual(parts.get("audio"), ["data_export.audio"])

    def test_a_producer_that_clears_its_record_leaves_no_stale_claim(self):
        """A scene whose bake was reverted must not still advertise a lightmap."""
        cmds.polyCube(name="handoffBoxB")
        SR.LIGHTMAPS.save(DataNodes, {"objects": []})
        FbxUtils.publish()  # the producer clears the unbacked record
        block = SR.HANDOFF.load(DataNodes) or {}
        addresses = [a for row in block.get("assembly") or [] for a in row["data"]]
        self.assertNotIn("data_export.lightmaps", addresses)


class TestAudioShotsAutoExportCompose(MayaTkTestCase):
    """Audio + Shots opt-ins compose: one export, both records fresh."""

    def setUp(self):
        super().setUp()
        _clear_export_state()
        ShotStore.clear_active()

    def tearDown(self):
        AudioClips.disable_auto_export()
        ShotStore.disable_auto_export()
        ShotStore.clear_active()
        _clear_export_state()
        super().tearDown()

    def test_both_systems_bake_on_one_export(self):
        cube = self.create_test_cube("anim_host")
        for t, v in ((1, 0.0), (50, 5.0), (100, 0.0)):
            cmds.setKeyframe(cube, attribute="translateX", t=t, value=v)
        cmds.playbackOptions(min=1, max=100)

        # Author audio + shots but DO NOT publish by hand -- the session hook
        # must do it inside the before-export callback.
        AudioUtils.write_key("footstep", frame=10, value=1)
        AudioUtils.write_key("footstep", frame=15, value=0)

        store = ShotStore()
        ShotStore.set_active(store)
        store.define_shot("Intro", 1, 50, description="opening")
        store.define_shot("Outro", 51, 100)

        # Pre-create the carrier so it can be in the export selection; the hook
        # populates its records during the export (mirrors File > Export All,
        # where the carrier is included automatically).
        DataNodes.ensure_export()

        AudioClips.enable_auto_export()
        ShotStore.enable_auto_export()
        self.assertTrue(FbxUtils.is_auto_takes_enabled())

        text = _export_selected_ascii([cube, DataNodes.EXPORT], "mtk_both.fbx")

        # Shots: metadata + both named takes.
        self.assertIn('"animation"', text)
        self.assertIn("Intro", text)
        self.assertIn("Outro", text)
        # Audio: manifest record + the track label, scoped to its clip.
        self.assertIn('"audio"', text)
        self.assertIn("footstep", text)
        manifest = SR.AUDIO.load(DataNodes)
        self.assertEqual({c["clip"] for c in manifest["cues"]}, {"Intro"})

        # Distinct records on the one carrier node -- and no take list beside
        # the shot record: the clips carry their ranges, so a separate list
        # is no longer written.
        attrs = cmds.listAttr(DataNodes.EXPORT, userDefined=True) or []
        for key in ("animation", "audio", "handoff"):
            self.assertIn(key, attrs)
        self.assertNotIn("fbx_takes", attrs)


if __name__ == "__main__":
    unittest.main()
