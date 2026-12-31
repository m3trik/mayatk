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

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import pythontk as ptk
from base_test import MayaTkTestCase

import maya.cmds as cmds
from maya import mel

from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.anim_utils.shots._shots import ShotStore
from mayatk.audio_utils._audio_utils import AudioUtils
from mayatk.audio_utils.audio_clips._audio_clips import AudioClips

SR = ptk.SceneRecords


def _drop_fade_node(plane):
    """Turn *plane*'s rig into one built before the fade node: its ``opacity``
    feeds the silhouette's multiplier, and a live expression drives it."""
    from mayatk.rig_utils.shadow_rig._shadow_rig import ShadowRig

    fade = ShadowRig._fade_node(plane)
    mult = cmds.listConnections(f"{fade}.output", d=True, s=False, type="multiplyDivide")[0]
    for channel in "XYZ":
        cmds.connectAttr(f"{plane}.opacity", f"{mult}.input2{channel}", force=True)
    expr = f"{plane.split('|')[-1]}_expr"
    text = cmds.expression(expr, q=True, string=True) if cmds.objExists(expr) else ""
    cmds.delete(fade)
    if text:
        text = text.replace(f"{fade}.input2 =", f"{plane}.opacity =")
        cmds.expression(expr, edit=True, string=text)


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


def _written(snapshot, spec):
    """What *snapshot* states of *spec* for the write it was composed for."""
    text = snapshot.written.get(spec.key)
    return json.loads(text) if text else None


class TestSessionHook(MayaTkTestCase):
    """The any-export hook: lifecycle and composition with stub stagers."""

    def setUp(self):
        super().setUp()
        _clear_export_state()

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def test_a_file_export_whose_takes_cannot_be_read_still_finishes(self):
        """What the write staged is put back whatever its takes' step meets.
        Added: 2026-12-24"""
        order = []
        FbxUtils.register_export_stager("probe", finish=lambda: order.append("finish"))
        state = FbxUtils._bracket_state()
        state["hook_export_path"] = "unread.fbx"
        FbxUtils._on_before_export()
        unread = mock.patch.object(
            FbxUtils, "drop_undeclared_takes", side_effect=ValueError("unread")
        )
        with unread, self.assertLogs("mayatk.env_utils.fbx_utils", level="ERROR") as logs:
            FbxUtils._on_after_export()
        self.assertIn("unread", " ".join(logs.output))
        self.assertEqual(order, ["finish"])
        self.assertNotIn("hook_stagers", state)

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
        cmds.polyPlane(name="DROP_cube_shadow")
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

    def test_the_hook_keeps_the_scene_staged_through_the_write(self):
        """The hook's publish comes before the write: the stagers it ran stay
        prepared until the file exists. Added: 2026-12-24"""
        cube = self.create_test_cube("prepCubeStaged")
        FbxUtils.register_export_stager(
            "stub",
            prepare=lambda: cmds.setAttr(f"{cube}.tx", 123.5),
            finish=lambda: cmds.setAttr(f"{cube}.tx", 0),
        )
        text = _export_selected_ascii([cube])
        self.assertIn("prepCubeStaged", text)
        self.assertIn("123.5", text)
        self.assertEqual(cmds.getAttr(f"{cube}.tx"), 0, "finished after the write")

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

    def test_the_hook_asks_every_producer_for_an_fbx_and_none_for_a_scene(self):
        """A File > Export of an FBX runs every producer, as the Scene Exporter
        does, in dependency order, the reader handed the record it reads; a
        scene file holds the scene's records as they stand.
        Bug: an FBX ran the opted-in ones alone, so what a tool that had not
        opted in said since its last publish went out stale (2026-12-25)."""
        cube = self.create_test_cube("hookCube")
        carrier = DataNodes.ensure_export()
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
            _export_selected_ascii([cube, carrier])
            for_fbx, seen[:] = list(seen), []
            scene = os.path.join(tempfile.gettempdir(), "mtk_preparers_scene.ma")
            self.addCleanup(lambda: os.path.exists(scene) and os.remove(scene))
            cmds.file(scene, force=True, options="v=0;", type="mayaAscii", exportAll=True)
        self.assertEqual(sorted(for_fbx, key=str), [("audio", "A"), "lightmaps", "shots"], "each once")
        self.assertLess(for_fbx.index("shots"), for_fbx.index(("audio", "A")))
        self.assertEqual(seen, [])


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

    def test_an_ascii_export_goes_on_with_a_warning_and_no_traceback(self):
        """No pass rewrites an ASCII file: what it leaves unsaid is said, and
        the file ships as Maya wrote it. Added: 2026-12-25"""
        cube = self._faded_cube()
        DataNodes.ensure_export()
        FbxUtils.enable_auto_takes()
        with self.assertLogs(level="WARNING") as logs:
            text = _export_selected_ascii([cube, DataNodes.EXPORT], "mtk_ascii_fade.fbx")
        self.assertIn("render_effects", text)
        self.assertTrue(any("when each object is shown" in line for line in logs.output), logs.output)
        self.assertEqual([r.getMessage() for r in logs.records if r.exc_info], [], "a traceback")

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
        meta = _written(second, SR.SHOTS)
        rate = mel.eval("currentTimeUnitToFPS")
        self.assertEqual(
            meta, {"version": SR.SHOTS.version, "shots": [{"clip": "Intro"}], "fps": rate}
        )
        self.assertEqual(
            first.written[SR.SHOTS.key], second.written[SR.SHOTS.key], "idempotent"
        )

    def test_what_the_scene_stored_stands_where_its_producer_states_nothing(self):
        """A delivery opened again holds the bake's record and none of its
        marks: a file states the entry of a node that is there (measured: a
        preview push wiped the manifest and previewed the asset unlit) and not
        the one of a node that is not; the scene keeps both."""
        cmds.polyCube(name="kept")
        both = [{"name": "kept"}, {"name": "gone"}]
        SR.LIGHTMAPS.save(DataNodes, {"objects": both})
        stated = FbxUtils.publish(FbxUtils.export_context())
        self.assertEqual(_written(stated, SR.LIGHTMAPS)["objects"], [{"name": "kept", "name_path": ["|kept"]}])
        self.assertEqual(SR.LIGHTMAPS.load(DataNodes)["objects"], both)

    def test_a_scoped_context_names_every_node_the_write_ships(self):
        """The host names the shipped nodes once (``ExportContext.nodes``):
        each root and all under it, shapes included, by where each stands.
        Added: 2026-10-31"""
        keep = cmds.group(cmds.polyCube(name="KEEP_cube")[0], name="KEEP_grp")
        cmds.polyCube(name="DROP_cube")
        ctx = FbxUtils.export_context(scope=tuple(cmds.ls(keep, long=True)))
        self.assertEqual(ctx.nodes, frozenset({"|KEEP_grp", "|KEEP_grp|KEEP_cube", "|KEEP_grp|KEEP_cube|KEEP_cubeShape"}))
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
        chain = {"|KEEP_top", "|KEEP_top|KEEP_grp", "|KEEP_top|KEEP_grp|KEEP_cube"}
        self.assertLessEqual(chain, FbxUtils.export_context(scope=scope).nodes)
        self.assertNotIn("|KEEP_top|KEEP_grp", FbxUtils.export_context(scope=scope, writer="usd").nodes)

    def test_a_scoped_write_ships_the_stored_bake_narrowed_and_keeps_it_whole(self):
        """What the scene stored shipped whole --
        both cubes' lightmaps and the other cube's shadow
        plane, and the Unity bridge embedded their maps (measured 2026-10-31,
        ``_scope_probe.py``). The write ships the copy narrowed to what it
        sends; the scene keeps its whole copy. Added: 2026-10-31"""
        keep = cmds.polyCube(name="KEEP_cube")[0]
        cmds.polyCube(name="DROP_cube")
        SR.LIGHTMAPS.save(
            DataNodes,
            {"objects": [{"name": "KEEP_cube", "map": "K.exr"}, {"name": "DROP_cube", "map": "D.exr"}]},
        )
        cmds.polyPlane(name="DROP_cube_shadow")
        SR.SHADOWS.save(DataNodes, {"planes": [{"name": "DROP_cube_shadow"}]})
        ctx = FbxUtils.export_context(scope=tuple(cmds.ls(keep, long=True)))
        with FbxUtils.export_prepared(ctx) as snapshot:
            shipped = _written(snapshot, SR.LIGHTMAPS)
            self.assertEqual([o["name"] for o in shipped["objects"]], ["KEEP_cube"])
            self.assertIsNone(_written(snapshot, SR.SHADOWS), "no plane of the send")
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

    def test_a_publish_with_no_write_around_it_finishes_what_it_prepared(self):
        """A merge of an imported module's records publishes with no write to
        follow: its stagers finish with it, a raise included. One a writer
        staged already stays staged through the publish, for that writer to
        finish. Added: 2026-12-24"""
        order = []
        FbxUtils.register_export_stager(
            "probe",
            prepare=lambda: order.append("stage"),
            finish=lambda: order.append("finish"),
        )
        authoring = FbxUtils.export_context(mode=ptk.ExportContext.AUTHORING)
        with _stub_producers({SR.SHOTS: lambda ctx: order.append("produce")}):
            FbxUtils.publish(authoring)
            self.assertEqual(order, ["stage", "produce", "finish"])

            order.clear()
            refused = mock.patch.object(
                ptk.ExportSnapshot, "commit", side_effect=RuntimeError("x")
            )
            with refused, self.assertRaises(RuntimeError):
                FbxUtils.publish(authoring)
            self.assertEqual(order, ["stage", "produce", "finish"])

            order.clear()
            staged = FbxUtils.stage(())
            FbxUtils.publish()
            self.assertEqual(order, ["stage", "produce"])
            FbxUtils._run_stagers("finish", staged)
            FbxUtils.publish()
            self.assertEqual(order[2:], ["finish", "stage", "produce", "finish"])


class _Writes:
    """The writes a case compares: a hand-off's and the Scene Exporter's of
    ``self.roots``, each into ``self.folder``."""

    def _bridge(self, **traits):
        from mayatk.env_utils import handoff_export
        from mayatk.env_utils.blender_bridge._blender_bridge import BlenderBridge

        mixin = handoff_export.MayaExportMixin
        return type("Handoff", (BlenderBridge,), {
            "carriers": ("fbx", "usd"),
            "_produce": mixin._produce,
            "_includes_animation": mixin._includes_animation,
            **traits,
        })()

    def _handoff(self, path, animated=True, **traits):
        params = {"INCLUDE_ANIMATION": animated, "EMBED_TEXTURES": False, "INCLUDE_MATERIALS": True}
        self._bridge(**traits)._export_payload(
            cmds.ls(self.roots, long=True), f"{self.folder}/{path}", params
        )

    def _scene_exporter(self):
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        exporter = SceneExporter(log_level="ERROR")
        self.assertTrue(
            exporter.perform_export(
                export_dir=self.folder,
                objects=cmds.ls(self.roots, long=True),
                output_name="exporter",
                tasks={"export_data_node": True},
            )
        )


class TestAWriteLeavesTheSceneAsItWas(_Writes, MayaTkTestCase):
    """Bug: an export of a scene with a shadow plane baked before shadows v3
    deleted the plane's fade keys for good (and one of a rig from before the
    fade node rebuilt its expression), and left steps of its own to undo. An
    old rig is the person's to move over (Unbake, Rebuild): a write takes it as
    it stands. An old lightmap marker's folder moves to the scene's record
    once, and no later write changes it. Added: 2026-12-24"""

    def setUp(self):
        super().setUp()
        _clear_export_state()
        self.folder = tempfile.mkdtemp(prefix="mtk_same_scene_")
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        project = cmds.workspace(q=True, rootDirectory=True)
        cmds.workspace(self.folder, openWorkspace=True)
        self.addCleanup(cmds.workspace, project, openWorkspace=True)
        self._old_scene()

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def _old_scene(self):
        """A baked shadows v2 plane, a live rig from before the fade node, and
        a cube whose lightmap marker still names its folder."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.rig_utils.shadow_rig._shadow_rig import ShadowRig

        cmds.playbackOptions(min=1, max=10, animationStartTime=1, animationEndTime=10)
        self.roots = []
        planes = []
        for name, x in (("BakedBox", 0), ("LiveBox", 6)):
            cube = cmds.polyCube(name=name, width=2, height=2, depth=2)[0]
            cmds.move(x, 1, 0, cube)
            cmds.setKeyframe(cube, attribute="translateX", time=1, value=x)
            cmds.setKeyframe(cube, attribute="translateX", time=10, value=x + 3)
            rig = ShadowRig.create(
                [cube], light_pos=(5, 10, 5), texture_res=16, source_name=f"{name}_src"
            )
            if name == "BakedBox":
                rig.bake(1, 10)
            _drop_fade_node(rig.shadow_plane)
            planes.append(rig.shadow_plane)
            self.roots += [cube, cmds.listRelatives(rig.shadow_plane, parent=True)[0]]
        self.baked, self.live = planes
        for time, value in ((1, 0.2), (5, 0.9), (10, 0)):  # and the visibility that bake gave it
            cmds.setKeyframe(self.baked, attribute="opacity", time=time, value=value)
        cmds.keyTangent(self.baked, attribute="opacity", time=(5,), inAngle=20, outAngle=20)
        cmds.setKeyframe(self.baked, attribute="visibility", time=1, value=1)
        cmds.setKeyframe(self.baked, attribute="visibility", time=10, value=0)
        LightmapRecords._write_marker(
            "BakedBox", {"map": "BakedBox_LightMap.exr", "uv_set": "map1", "dir": "old/maps"}
        )
        cmds.currentTime(5)
        # What an export derives (the records, a stale horizon map) made current
        # and the marker's folder moved, with none of the stagers under test.
        with FbxUtils.export_prepared(
            FbxUtils.export_context(), stagers=("lightmap_folder_hints",)
        ):
            pass
        self.assertNotIn("dir", LightmapRecords._marker_info("BakedBox"))
        cmds.select("LiveBox")

    def _scene(self):
        """Every statement of the scene's own file, node identities included,
        without the data nodes, which an export restates; the order it writes
        connections in is Maya's, so not compared."""
        path = f"{self.folder}/state.ma".replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        with open(path, encoding="latin-1") as fh:
            lines = [line for line in fh.read().splitlines() if not line.startswith(("//", "fileInfo"))]
        blocks, node = [], ""
        for line in lines:
            if not line.startswith("\t"):
                node = line
            blocks.append((node, line))
        carriers = (DataNodes.INTERNAL, DataNodes.EXPORT)
        return sorted(b for b in blocks if not any(f'"{name}' in b[0] for name in carriers))

    def assertSceneKept(self, write):
        """*write* leaves the scene's file, its selection and its undo queue
        as it found them."""
        # First: a node the queue still holds is stated in a saved file.
        cmds.undoInfo(state=False)
        cmds.undoInfo(state=True, infinity=True)
        before = self._scene()
        selection = cmds.ls(selection=True, long=True)
        cmds.undoInfo(openChunk=True, chunkName="the person's edit")
        cmds.setAttr("BakedBox.scaleX", 1)
        cmds.undoInfo(closeChunk=True)
        write()
        self.assertEqual(cmds.undoInfo(q=True, undoName=True), "the person's edit")
        self.assertEqual(cmds.ls(selection=True, long=True), selection)
        after = self._scene()
        changed = [("gone", *s) for s in before if s not in after]
        changed += [("new", *s) for s in after if s not in before]
        self.assertFalse(changed, "\n".join(" | ".join(p[:150] for p in c) for c in changed[:40]))

    def _file_export(self):
        for spec in (SR.SHADOWS, SR.VISIBILITY, SR.LIGHTMAPS):
            FbxUtils.enable_export_producer(spec)
        cmds.file(
            f"{self.folder}/raw.fbx", force=True, options="v=0;", type="FBX export", exportAll=True
        )

    def test_whatever_writes_it(self):
        """...and a file that ships records states the old rig's fade once, in
        the ``shadows`` record an engine draws from. Bug: its keys rode
        ``render_effects`` too, and Maya's own ``Visibility`` keys in every file
        but the Scene Exporter's, so where the object had moved since the bake
        Unity hid a shadow the record draws. Added: 2026-12-25"""
        # Loaded first: with Arnold loaded, Maya empties the undo queue as this
        # plug-in loads, and what is judged here is what a write does to it.
        Plugins.load("mayaUsdPlugin")
        writes = {
            "a bracket": (self._bracket, None),
            "a hand-off with the data node": (
                lambda: self._handoff("carrier.fbx", include_data_export=True), "carrier.fbx"
            ),
            "a hand-off without it": (
                lambda: self._handoff("bare.fbx", include_data_export=False), None
            ),
            "a USD hand-off": (
                lambda: self._handoff("bare.usd", include_data_export=True), None
            ),
            "the Scene Exporter": (self._scene_exporter, "exporter.fbx"),
            "File > Export": (self._file_export, "raw.fbx"),
        }
        for label, (write, shipped) in writes.items():
            with self.subTest(write=label):
                self.assertSceneKept(write)
                if shipped is None:
                    continue
                keys = [SR.SHADOWS.key, SR.VISIBILITY.key]
                records = ptk.FbxMedia.records(f"{self.folder}/{shipped}", keys)
                shadows, effects = (records[key] for key in keys)
                leaf = self.baked.split("|")[-1]
                self.assertIn(leaf, [plane["name"] for plane in shadows["planes"]])
                self.assertEqual(self._played(effects, leaf), {"visibility": {1.0}})
                switches = ptk.FbxFile.load(f"{self.folder}/{shipped}").take_keys(("Visibility",))
                shown = [
                    key[1]
                    for channels in switches.values()
                    for channel, keys in channels.items()
                    if channel[0] == leaf
                    for key in keys
                ]
                self.assertEqual(set(shown), {1.0}, "Maya's own keys, rewritten in every take")

    def test_a_persons_visibility_beside_an_old_bakes_fade_is_shipped(self):
        """Bug: a plane an old bake faded, switched off by a person too, was
        stated as shown: every visibility key there was taken for the bake's.
        Added: 2026-12-25"""
        leaf = self.baked.split("|")[-1]
        cmds.setKeyframe(self.baked, attribute="visibility", time=4, value=0, outTangentType="step")
        cmds.setKeyframe(self.baked, attribute="visibility", time=6, value=1, outTangentType="step")
        cmds.setKeyframe(self.baked, attribute="visibility", time=10, value=1, outTangentType="step")
        self._scene_exporter()
        effects = ptk.FbxMedia.records(f"{self.folder}/exporter.fbx", [SR.VISIBILITY.key])[SR.VISIBILITY.key]
        own = [curve for curve in effects["curves"] if curve["target"] == leaf]
        self.assertEqual([curve["channel"] for curve in own], ["visibility"], "one curve")
        self.assertEqual([key[1] for key in own[0]["keys"]], [1.0, 0.0, 1.0, 1.0])

    def test_a_persons_own_fade_of_a_plane_is_kept(self):
        """A plane faded or switched off with its prop is an effect like any
        other: only an old bake's keys are left to the ``shadows`` record.
        Added: 2026-12-25"""
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects
        from mayatk.rig_utils.shadow_rig._shadow_rig import ShadowRig

        planes = []
        for name in ("FadedBox", "SwitchedBox"):
            cube = cmds.polyCube(name=name, width=2, height=2, depth=2)[0]
            rig = ShadowRig.create([cube], light_pos=(5, 10, 5), texture_res=16, source_name=f"{name}_src")
            rig.bake(1, 10)
            planes.append(rig.shadow_plane.split("|")[-1])
        faded, switched = planes
        for time, value in ((1, 1.0), (10, 0.0)):
            cmds.setKeyframe(faded, attribute="opacity", time=time, value=value)
            cmds.setKeyframe(
                switched, attribute="visibility", time=time, value=value, outTangentType="step"
            )
        effects = RenderEffects.effect_curves()
        self.assertEqual(set(self._played(effects, faded)), {"opacity"})
        self.assertGreater(len(self._played(effects, faded)["opacity"]), 2, "the fade itself")
        self.assertEqual(self._played(effects, switched), {"visibility": {0.0, 1.0}})
        self.assertEqual(
            self._played(effects, self.baked.split("|")[-1]), {"visibility": {1.0}}
        )

    @staticmethod
    def _played(effects, target):
        """``{channel: its keys' values}`` of *target* in a record."""
        return {
            curve["channel"]: {round(key[1], 3) for key in curve["keys"]}
            for curve in effects["curves"]
            if curve["target"] == target
        }

    @staticmethod
    def _bracket():
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            pass


class TestAnAnimatedHandOffIsWrittenAtRest(_Writes, MayaTkTestCase):
    """Bug: the Scene Exporter writes the scene at rest and a hand-off wrote it
    at the frame it stood on, so the two files of one scene stated another
    shadow map and other bounds for an object that moves. A hand-off that ships
    animation is written at rest too; one that ships none is the pose on
    screen. Added: 2026-12-26"""

    def setUp(self):
        super().setUp()
        from mayatk.rig_utils.shadow_rig._shadow_rig import ShadowRig

        _clear_export_state()
        self.folder = tempfile.mkdtemp(prefix="mtk_at_rest_")
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        project = cmds.workspace(q=True, rootDirectory=True)
        cmds.workspace(self.folder, openWorkspace=True)
        self.addCleanup(cmds.workspace, project, openWorkspace=True)
        cmds.playbackOptions(min=1, max=10, animationStartTime=1, animationEndTime=10)
        cube = cmds.polyCube(name="TurningBox", width=1, height=4, depth=1)[0]
        cmds.move(0, 3, 0, cube)
        for time, turn in ((1, 0), (10, 90)):  # upright, then lying down
            cmds.setKeyframe(cube, attribute="rotateZ", time=time, value=turn)
        cmds.currentTime(1)
        rig = ShadowRig.create(
            [cube], light_pos=(5, 10, 5), texture_res=16, source_name="Turning_src"
        )
        self.roots = [cube, cmds.listRelatives(rig.shadow_plane, parent=True)[0]]
        cmds.currentTime(7)
        cmds.select(cube)

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def _shadows(self, name):
        """What *name* states of the shadow, less the names of its images and the
        ids: each write numbers its own."""
        record = SR.SHADOWS.without_ids(ptk.FbxMedia.record(f"{self.folder}/{name}", SR.SHADOWS.key))
        for plane in record["planes"]:
            for part in ("horizon", "silhouette"):
                plane[part].pop("texture")
        return record

    def test_it_states_what_the_scene_exporter_states(self):
        self._scene_exporter()
        exported = self._shadows("exporter.fbx")
        self._handoff("animated.fbx", include_data_export=True)
        self.assertEqual(self._shadows("animated.fbx"), exported)
        self._handoff("still.fbx", animated=False, include_data_export=True)
        self.assertNotEqual(self._shadows("still.fbx"), exported, "the pose on screen")

    def test_the_frame_of_each_write_and_the_scene_left_as_it_stood(self):
        """...whether it is written, fails or is canceled."""
        from mayatk.env_utils.usd import UsdUtils

        ends = {"written": None, "failed": RuntimeError("no disk"), "canceled": KeyboardInterrupt()}
        for ext, writer in (("fbx", FbxUtils), ("usd", UsdUtils)):
            for animated, at in ((True, 1.0), (False, 7.0)):
                for end, error in ends.items():
                    with self.subTest(carrier=ext, animated=animated, end=end):
                        self._write_ends(writer, ext, animated, at, error)

    def _write_ends(self, writer, ext, animated, at, error):
        frames, write = [], writer.export

        def export(*args, **kwargs):
            frames.append(cmds.currentTime(q=True))
            if error is not None:
                raise error
            return write(*args, **kwargs)

        cmds.undoInfo(state=False)
        cmds.undoInfo(state=True, infinity=True)
        cmds.undoInfo(openChunk=True, chunkName="the person's edit")
        cmds.setAttr("TurningBox.scaleX", 1)
        cmds.undoInfo(closeChunk=True)
        selection = cmds.ls(selection=True, long=True)
        with mock.patch.object(writer, "export", side_effect=export):
            try:
                self._handoff(f"ends.{ext}", animated=animated, include_data_export=True)
            except type(error or OSError()) as raised:
                self.assertIs(raised, error)
            else:
                self.assertIsNone(error, "the error reaches the caller")
        self.assertEqual(frames, [at])
        self.assertEqual(cmds.currentTime(q=True), 7.0)
        self.assertEqual(cmds.ls(selection=True, long=True), selection)
        self.assertEqual(cmds.undoInfo(q=True, undoName=True), "the person's edit")


class TestAWriteStatesTheSceneNowOrNone(MayaTkTestCase):
    """A file holds what the scene says at the write, or none of it: never the
    copy an earlier publish stored. Measured 2026-12-25: with ``shadows``
    locked, or its producer failing, each route shipped the old record; a
    File > Export whose publish failed went on with every one. Added:
    2026-12-25"""

    OLD = '{"planes": [{"name": "GONE_shadow"}], "version": 1}'

    def setUp(self):
        super().setUp()
        _clear_export_state()
        self.cube = self.create_test_cube("statedCube")
        self.carrier = DataNodes.write(ptk.Scope.DELIVERABLE, SR.SHADOWS.key, self.OLD)
        self.folder = tempfile.mkdtemp(prefix="mtk_stated_")
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.path = os.path.join(self.folder, "out.fbx")

    def tearDown(self):
        _clear_export_state()
        super().tearDown()

    def _stated(self):
        return SR.SHADOWS.make({"planes": [{"name": "statedCube"}]})

    def _producers(self, producer):
        return _stub_producers({SR.SHADOWS: producer})

    def _file_export(self, path=None, kind="FBX export"):
        cmds.file(path or self.path, force=True, options="v=0;", type=kind, exportAll=True)

    def _bracketed(self):
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            FbxUtils.export(self.path, selection_only=False)

    def _assert_stated(self, write):
        """A locked channel is the store's: a write states what the scene says now."""
        write()
        stated = SR.SHADOWS.without_ids(ptk.FbxMedia.record(self.path, SR.SHADOWS.key))
        self.assertEqual(stated["planes"], [{"name": "statedCube"}])
        self.assertEqual(SR.SHADOWS.read_text(DataNodes), self.OLD, "the scene keeps its copy")

    def _assert_left_out(self, write):
        write()
        shipped = ptk.FbxMedia.records(self.path, [SR.SHADOWS.key, SR.HANDOFF.key])
        self.assertNotIn(SR.SHADOWS.key, shipped)
        left_out = shipped[SR.HANDOFF.key]["left_out"]
        self.assertTrue(any(line.startswith("shadows: ") for line in left_out), left_out)
        self.assertEqual(SR.SHADOWS.read_text(DataNodes), self.OLD, "the scene keeps its copy")

    def _on_each_route(self, producer, holds=None):
        # A second record, so the note has something to describe.
        DataNodes.write(ptk.Scope.DELIVERABLE, SR.AUDIO.key, SR.AUDIO.make({"events": []}).text)
        FbxUtils.enable_auto_takes()  # the hook, as any opted-in tool installs it
        FbxUtils.enable_export_producer(SR.SHADOWS)
        for write in (self._file_export, self._bracketed):
            with self.subTest(route=write.__name__), self._producers(producer):
                (holds or self._assert_left_out)(write)

    def test_a_record_whose_producer_fails_is_left_out_of_the_file(self):
        def failing(ctx):
            raise ValueError("producer broke")

        self._on_each_route(failing)

    def test_a_locked_record_is_stated_as_it_is_now_and_stays_locked(self):
        plug = f"{self.carrier}.{SR.SHADOWS.key}"
        cmds.setAttr(plug, lock=True)
        self._on_each_route(lambda ctx: self._stated(), self._assert_stated)
        self.assertTrue(cmds.getAttr(plug, lock=True))

    def _refused(self):
        return mock.patch.object(
            ptk.ExportSnapshot, "compose", side_effect=ValueError("the store refused")
        )

    def test_a_file_export_whose_records_cannot_be_published_writes_nothing(self):
        order = []
        FbxUtils.register_export_stager(
            "probe", lambda: order.append("prepare"), lambda: order.append("finish")
        )
        with open(self.path, "w") as fh:
            fh.write("the last delivery")
        with self._refused(), self.assertLogs(
            "mayatk.env_utils.fbx_utils", level="ERROR"
        ) as logs:
            self._file_export()
        self.assertIn(
            "nothing was written: ValueError: the store refused", " ".join(logs.output)
        )
        with open(self.path) as fh:
            self.assertEqual(fh.read(), "the last delivery")
        self.assertEqual(order, ["prepare", "finish"])
        self.assertEqual(SR.SHADOWS.read_text(DataNodes), self.OLD)
        self._file_export()  # and the next one is written
        self.assertTrue(ptk.FbxMedia.records(self.path, [SR.HANDOFF.key]))
        self.assertEqual(order, ["prepare", "finish"] * 2)

    def test_a_cancel_in_the_check_puts_the_scene_back_and_writes_nothing(self):
        """A cancel is no ``Exception``: it left the scene staged and its
        records set aside. Maya writes nothing when a check raises (measured
        on Maya 2025). Added: 2026-12-25"""
        order = []
        FbxUtils.register_export_stager(
            "probe", lambda: order.append("prepare"), lambda: order.append("finish")
        )
        with mock.patch.object(ptk.ExportSnapshot, "compose", side_effect=KeyboardInterrupt()):
            self._file_export()
            self.assertEqual(order, ["prepare", "finish"])
            file = mock.Mock(resolvedFullName=lambda: self.path)
            with self.assertRaises(KeyboardInterrupt):
                FbxUtils._on_export_check(file)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(order, ["prepare", "finish"] * 2)
        self.assertEqual(SR.SHADOWS.read_text(DataNodes), self.OLD)
        left = {key for key in FbxUtils._bracket_state() if key.startswith("hook")}
        self.assertEqual(left, set())

    def test_a_scene_file_export_asks_no_producer(self):
        """It holds the scene as it stands, its records with it."""
        FbxUtils.enable_auto_takes()
        path = os.path.join(self.folder, "out.ma")
        with self._refused():
            self._file_export(path, "mayaAscii")
        self.assertTrue(os.path.isfile(path))

    def test_a_selection_without_the_data_node_says_what_the_file_lacks(self):
        """Such a file states no record, and nothing told. Fixed: 2026-12-27"""
        FbxUtils.enable_auto_takes()
        cmds.polyCube(name="alone")
        for nodes, told in ((["alone"], True), (["alone", self.carrier], False)):
            with self.subTest(nodes), self.assertLogs("mayatk.env_utils.fbx_utils", "INFO") as logs:
                logging.getLogger("mayatk.env_utils.fbx_utils").info("begin")
                cmds.select(nodes)
                cmds.file(self.path, force=True, options="v=0;", type="FBX export", exportSelected=True)
                self.assertEqual(any("(Shadow Rig)" in line for line in logs.output), told, logs.output)

    def test_a_write_that_did_not_happen_says_why(self):
        """Maya returns from an export a check refused, or whose file its hook could
        not finish, as from one it wrote: Export Scene then failed on the file it did not
        find, or took the one from before for its own. Fixed: 2026-12-27"""
        import maya.api.OpenMaya as om

        from mayatk.env_utils._env_utils import EnvUtils

        FbxUtils.enable_auto_takes()
        event = om.MSceneMessage.kBeforeExportCheck
        refusing = om.MSceneMessage.addCheckFileCallback(event, lambda *_: False)
        self.addCleanup(lambda: refusing and om.MMessage.removeCallback(refusing))
        unfinished = mock.patch.object(ptk.FbxMedia, "drop_private", side_effect=OSError("disk full"))
        for name, broken, said in (
            ("another tool's check", contextlib.nullcontext(), "refused"),
            ("our check", self._refused(), "ValueError: the store refused"),
            ("our finish", unfinished, "OSError: disk full"),
        ):
            for before in (None, "the last delivery"):
                with self.subTest(name, before=before), broken:
                    if os.path.exists(self.path):
                        os.remove(self.path)
                    if before:
                        with open(self.path, "w") as fh:
                            fh.write(before)
                    with self.assertRaisesRegex(RuntimeError, said):
                        EnvUtils.export_scene(self.path, "fbx")
                    self.assertEqual(os.path.isfile(self.path), bool(before))
                    if before:
                        with open(self.path) as fh:
                            self.assertEqual(fh.read(), before)
            if refusing:
                refusing = om.MMessage.removeCallback(refusing)

    def test_an_export_another_hook_refuses_leaves_nothing_staged(self):
        """The check runs every hook whatever the others say, so one can refuse
        a write this one has staged; no after-export follows."""
        import maya.api.OpenMaya as om

        def refuse(*_):
            return False

        refusing = om.MSceneMessage.addCheckFileCallback(
            om.MSceneMessage.kBeforeExportCheck, refuse
        )
        order = []
        cmds.polyPlane(name="kept_shadow")
        SR.SHADOWS.save(DataNodes, {"planes": [{"name": "kept_shadow"}]})
        stored = SR.SHADOWS.read_text(DataNodes)
        try:
            FbxUtils.register_export_stager(
                "probe", lambda: order.append("prepare"), lambda: order.append("finish")
            )
            self._file_export()
        finally:
            om.MMessage.removeCallback(refusing)
        self.assertFalse(os.path.exists(self.path))
        FbxUtils._unstage_refused_export()  # what Maya runs at its next idle
        self.assertEqual(order, ["prepare", "finish"])
        self.assertEqual(SR.SHADOWS.read_text(DataNodes), stored)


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
        """Made AFTER every record is composed, from what the file then holds."""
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
        block = _written(FbxUtils.publish(), SR.HANDOFF)
        self.assertTrue(block, "the file has channels, so it must describe them")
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
        cmds.polyCube(name="hookLit")
        SR.LIGHTMAPS.save(DataNodes, {"objects": [{"name": "hookLit"}]})
        with mock.patch.object(FbxUtils, "_raw_export_scope", staticmethod(lambda: None)):  # an Export All
            FbxUtils._on_before_export()
        block = _written(FbxUtils._bracket_state()["hook_snapshot"], SR.HANDOFF)
        FbxUtils._on_after_export()
        self.assertTrue(block, "the session-hook path must describe the carrier too")
        parts = {row["part"]: row["data"] for row in block["assembly"]}
        self.assertEqual(parts.get("lightmaps"), ["data_export.lightmaps"])

    def test_a_producer_that_clears_its_record_leaves_no_stale_claim(self):
        """A scene whose bake was reverted must not still advertise a lightmap."""
        cmds.polyCube(name="handoffBoxB")
        SR.LIGHTMAPS.save(DataNodes, {"objects": []})
        block = _written(FbxUtils.publish(), SR.HANDOFF) or {}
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
        # states its records in the file (mirrors File > Export All, where the
        # carrier is included automatically).
        SR.AUDIO.save(DataNodes, {"events": []})
        saved = SR.AUDIO.load(DataNodes)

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
        rows = dict(re.findall(r'P: "(\w+)", "KString", "[^"]*", "[^"]*", "([^"]*)"', text))
        manifest = json.loads(rows["audio"].replace("&quot;", '"'))
        self.assertEqual({c["clip"] for c in manifest["cues"]}, {"Intro"})

        # Distinct records on the one carrier node -- and no take list beside
        # the shot record: the clips carry their ranges, so a separate list
        # is no longer written.
        for key in ("animation", "audio", "handoff"):
            self.assertIn(key, rows)
        self.assertNotIn("fbx_takes", rows)
        self.assertEqual(SR.AUDIO.load(DataNodes), saved, "the scene's is as it was")


if __name__ == "__main__":
    unittest.main()
