# !/usr/bin/python
# coding=utf-8
"""Test suite for mayatk.core_utils.preview (hermetic ``CleanupContract`` design).

Covers the Preview orchestration contract:
- enable / disable / refresh / finalize lifecycle + UI wiring
- the two rollback paths Preview drives: attr-snapshot restore
  (``contract.record_modification``) and node-diff cleanup
- no-selection / validation gating, error resilience
- undo-queue integrity (preview must not flush the user's history)

``perform_operation`` is ``(self, objects, contract)``; ``contract`` is the
:class:`CleanupContract` during preview and ``None`` during the commit replay.
Selection-change / external-undo "auto-disable" and scriptJobs were removed
when Preview moved to the hermetic snapshot/diff design, so those tests are
gone (see the module docstring of ``core_utils/preview.py``).

The widgets are Qt stand-ins (:class:`_CheckBox`, :class:`_PushButton`,
:class:`_Window`) that behave as Qt's do where the Preview reads them -- a
``setChecked`` that changes the state emits ``toggled``, ``blockSignals``
mutes the widget -- so the module runs headless in mayapy (real Qt widgets
native-crash it). The widget binding over real Qt widgets is uitk's
``test_preview_controller.py``, which drives the controller over a fake
session, not Maya's.
"""

import unittest

from base_test import MayaTkTestCase
from mayatk.core_utils.preview import CleanupContract, Preview
from mayatk.node_utils._node_utils import NodeUtils
import maya.cmds as cmds


class _Signal:
    """A Qt signal stand-in, muted while its owner blocks signals."""

    def __init__(self, owner=None):
        self._slots = []
        self._owner = owner

    def connect(self, fn):
        self._slots.append(fn)

    def emit(self, *args):
        if self._owner is not None and self._owner.signals_blocked:
            return
        for fn in list(self._slots):
            fn(*args)


class _Widget:
    """What a Qt widget offers the Preview beyond its own signal."""

    def __init__(self, window=None):
        self.signals_blocked = False
        self._window = window

    def blockSignals(self, block):
        previous, self.signals_blocked = self.signals_blocked, bool(block)
        return previous

    def window(self):
        return self._window


class _CheckBox(_Widget):
    """A QCheckBox stand-in: a ``setChecked`` that changes the state emits
    ``toggled``, as Qt's does; ``click`` is the user's."""

    def __init__(self, window=None, checked=False):
        super().__init__(window)
        self.toggled = _Signal(self)
        self._checked = bool(checked)

    def setChecked(self, checked):
        checked = bool(checked)
        if checked != self._checked:
            self._checked = checked
            self.toggled.emit(checked)

    def isChecked(self):
        return self._checked

    def click(self):
        self.setChecked(not self._checked)


class _PushButton(_Widget):
    """A QPushButton stand-in: a disabled button ignores its click."""

    def __init__(self, window=None):
        super().__init__(window)
        self.clicked = _Signal(self)
        self._enabled = True

    def setEnabled(self, enabled):
        self._enabled = bool(enabled)

    def isEnabled(self):
        return self._enabled

    def click(self):
        if self._enabled:
            self.clicked.emit()


class _Window:
    """A panel window's show / hide signals (uitk ``MainWindow``'s)."""

    def __init__(self):
        self.on_show = _Signal()
        self.on_hide = _Signal()


class MockOperation:
    """Records its attr mutation then moves +1 in Y.

    Recording via ``contract.record_modification`` before the mutation is what
    lets the hermetic rollback revert a non-node-creating op (the documented
    contract for in-place attribute edits). ``contract`` is ``None`` on the
    commit replay, so the guard skips recording there.
    """

    def __init__(self):
        self.operated_objects = set()
        self.perform_count = 0
        self.should_fail = False

    def perform_operation(self, objects, contract):
        if self.should_fail:
            raise RuntimeError("Simulated failure")
        self.perform_count += 1
        for obj in objects:
            if contract:
                contract.record_modification(obj, "translateY")
            cmds.move(0, 1, 0, obj, r=True)


class TestPreview(MayaTkTestCase):
    """Lifecycle + rollback behavior of the Preview orchestrator."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="test_cube")[0]
        self.sphere = cmds.polySphere(name="test_sphere")[0]

        self.chk = _CheckBox()
        self.btn = _PushButton()

        self.op = MockOperation()
        self.preview = Preview(
            self.op, self.chk, self.btn, message_func=lambda msg: None
        )

    def tearDown(self):
        try:
            self.preview.cleanup()
        except Exception:
            pass
        super().tearDown()

    def _y(self, node):
        return cmds.xform(node, query=True, worldSpace=True, translation=True)[1]

    # ------------------------------------------------------------- basic API
    def test_preview_excluded_from_restore(self):
        """The preview checkbox must skip uitk state-restore so a previewed
        op doesn't auto-fire on UI load."""
        self.assertTrue(hasattr(self.chk, "restore_state"))
        self.assertFalse(self.chk.restore_state)

    def test_enable_applies_then_disable_reverts(self):
        """enable() runs the op (Y+1); disable() rolls it back to the original."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        self.preview.enable()
        self.assertTrue(self.chk.isChecked())
        self.assertTrue(self.preview.is_enabled)
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

        self.preview.disable()
        self.assertFalse(self.chk.isChecked())
        self.assertFalse(self.preview.is_enabled)
        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)

    def test_finalize_preserves_changes(self):
        """finalize_changes() commits the op (Y+1 persists) and disables preview."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        self.preview.enable()
        self.preview.finalize_changes()

        self.assertFalse(self.chk.isChecked())
        self.assertFalse(self.preview.is_enabled)
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

    def test_finalized_change_is_one_undo_chunk(self):
        """The committed op replays inside a single openChunk/closeChunk pair,
        so one Ctrl+Z reverts it (and only it)."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        self.preview.enable()
        self.preview.finalize_changes()
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

        cmds.undo()
        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)

    def test_refresh_does_not_accumulate(self):
        """refresh() rolls back the prior preview before re-running, so the
        net effect stays Y+1 no matter how many refreshes."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)
        self.preview.enable()

        for _ in range(5):
            self.preview.refresh()
            self.assertTrue(self.chk.isChecked(), "refresh must keep preview enabled")

        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

    def test_refresh_with_selection_clearing_op_stays_enabled(self):
        """An op that clears the selection mid-preview (e.g. polyBevel) must not
        knock the preview out — the hermetic design has no selection watcher."""
        cmds.select(self.cube)
        self.preview.enable()

        original = self.op.perform_operation

        def clears_selection(objects, contract):
            original(objects, contract)
            cmds.select(clear=True)

        self.op.perform_operation = clears_selection
        try:
            self.preview.refresh()
            self.assertTrue(self.chk.isChecked())
        finally:
            self.op.perform_operation = original

    def test_disable_reselects_original_selection(self):
        """Unchecking Preview must land the user back on their enable-time
        selection (most ops — e.g. polyBevel3 — clear it mid-preview), so a
        cancel returns them exactly where they started."""
        cmds.select(self.cube)
        original = self.op.perform_operation

        def clears_selection(objects, contract):
            original(objects, contract)
            cmds.select(clear=True)

        self.op.perform_operation = clears_selection
        try:
            self.preview.enable()
            self.assertEqual(cmds.ls(selection=True) or [], [])
            self.preview.disable()
            self.assertEqual(cmds.ls(selection=True) or [], [self.cube])
        finally:
            self.op.perform_operation = original

    def test_disable_reselect_component_selection(self):
        """A captured COMPONENT selection (bevel's edges) is restored too."""
        edge = f"{self.cube}.e[0]"
        cmds.select(edge)
        self.preview.enable()
        cmds.select(clear=True)
        self.preview.disable()
        self.assertEqual(cmds.ls(selection=True) or [], [edge])

    def test_disable_reselect_opt_out(self):
        """reselect_on_disable=False leaves the op's final selection alone."""
        preview = Preview(
            MockOperation(),
            _CheckBox(),
            _PushButton(),
            message_func=lambda m: None,
            reselect_on_disable=False,
        )
        self.addCleanup(preview.cleanup)
        cmds.select(self.cube)
        preview.enable()
        cmds.select(clear=True)
        preview.disable()
        self.assertEqual(cmds.ls(selection=True) or [], [])

    def test_disable_reselect_not_recorded_on_undo_queue(self):
        """The cancel re-select must not leak an entry onto the user's undo
        queue (hermetic principle: cancel leaves no trace)."""
        cmds.select(self.sphere)
        cmds.move(10, 0, 0, self.sphere)  # sentinel

        cmds.select(self.cube)
        self.preview.enable()
        cmds.select(clear=True)
        self.preview.disable()
        self.assertEqual(cmds.ls(selection=True) or [], [self.cube])

        cmds.undo()  # clear-selection (user action, recorded)
        cmds.undo()  # select cube
        cmds.undo()  # sentinel move
        self.assertAlmostEqual(
            cmds.xform(self.sphere, q=True, ws=True, t=True)[0],
            0,
            places=4,
            msg="reselect-on-disable leaked an undo entry",
        )

    # --------------------------------------------------- node-diff rollback
    def test_created_nodes_rolled_back_then_kept_on_finalize(self):
        """The node-diff path: nodes a previewed op creates are deleted on
        disable and re-created (persisted) on finalize."""

        class _CreateOp:
            def perform_operation(self, objects, contract):
                cmds.polyCube(name="preview_probe")

        preview = Preview(
            _CreateOp(),
            _CheckBox(),
            _PushButton(),
            message_func=lambda m: None,
        )
        try:
            cmds.select(self.cube)
            self.assertEqual(cmds.ls("preview_probe", type="transform"), [])

            preview.enable()
            self.assertTrue(cmds.ls("preview_probe", type="transform"))

            preview.disable()
            self.assertEqual(cmds.ls("preview_probe", type="transform"), [])

            # The op's polyCube auto-selected the cube it created; disable's
            # rollback then deleted it, leaving nothing selected. A real op
            # works on the user's (persistent) selection — this bare-create op
            # doesn't — so re-select before the commit pass, which enable()
            # gates on a non-empty selection.
            cmds.select(self.cube)
            preview.enable()
            preview.finalize_changes()
            self.assertTrue(cmds.ls("preview_probe", type="transform"))
        finally:
            preview.cleanup()

    # ----------------------------------------------------- gating / messages
    def test_no_selection_shows_message_and_stays_disabled(self):
        cmds.select(clear=True)
        messages = []
        self.preview.message_func = messages.append

        self.preview.enable()

        self.assertFalse(self.chk.isChecked())
        self.assertFalse(self.preview.is_enabled)
        self.assertTrue(any("No objects" in m for m in messages))

    def test_validation_failure_prevents_enable(self):
        """A validation_func returning False blocks enable and messages."""
        messages = []
        preview = Preview(
            MockOperation(),
            _CheckBox(),
            _PushButton(),
            message_func=messages.append,
            validation_func=lambda objs: False,
        )
        try:
            cmds.select(self.cube)
            preview.enable()
            self.assertFalse(preview.is_enabled)
            self.assertTrue(any("validation" in m.lower() for m in messages))
        finally:
            preview.cleanup()

    def test_operation_failure_reverts_to_clean_state(self):
        """A failure during refresh rolls back the prior preview and the failed
        op applies nothing — the object is left at its original position."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)
        self.preview.enable()
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

        self.op.should_fail = True
        self.preview.refresh()

        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)
        # ...and the preview is OFF: the checkbox cannot claim a preview
        # that isn't there, and the user is back on their selection.
        self.assertFalse(self.preview.is_enabled)
        self.assertFalse(self.chk.isChecked())
        self.assertIsNone(self.preview.session._contract)
        self.assertEqual(cmds.ls(selection=True), [self.cube])

    def test_operation_failure_on_enable_unchecks_and_rolls_back(self):
        """A failure in the very first preview phase leaves no preview: the
        checkbox is unchecked, nothing the op created survives, and a later
        enable works again."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)
        self.op.should_fail = True
        messages = []
        self.preview.message_func = messages.append

        self.preview.enable()

        self.assertFalse(self.preview.is_enabled)
        self.assertFalse(self.chk.isChecked())
        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)
        self.assertTrue(any("Simulated failure" in m for m in messages))

        self.op.should_fail = False
        cmds.select(self.cube)
        self.preview.enable()
        self.assertTrue(self.preview.is_enabled)
        self.assertTrue(self.chk.isChecked())
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

    # ------------------------------------------------- undo-queue integrity
    def test_undo_queue_not_cleared(self):
        """Preview suppresses recording WITHOUT flushing the user's history,
        so a pre-preview action is still undoable afterward."""
        cmds.select(self.sphere)
        cmds.move(10, 0, 0, self.sphere)  # sentinel action on the user's queue

        cmds.select(self.cube)
        self.preview.enable()
        self.preview.disable()

        cmds.undo()  # reverts "select cube"
        cmds.undo()  # reverts the sentinel move
        self.assertAlmostEqual(
            cmds.xform(self.sphere, q=True, ws=True, t=True)[0],
            0,
            places=4,
            msg="Undo queue was cleared by Preview",
        )

    def test_disable_restores_undo_state(self):
        cmds.select(self.cube)
        initial_state = cmds.undoInfo(q=True, state=True)

        self.preview.enable()
        self.preview.disable()

        self.assertEqual(initial_state, cmds.undoInfo(q=True, state=True))

    # ------------------------------------------------------- widget wiring
    def test_checkbox_toggled_enables_preview(self):
        """Toggling the checkbox (its signal) runs the op."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        self.chk.setChecked(True)

        self.assertTrue(self.chk.isChecked())
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

    def test_create_button_stays_enabled_without_preview(self):
        """Previewing is optional: Create is live from construction and stays
        live across the whole preview lifecycle."""
        self.assertTrue(self.btn.isEnabled())
        cmds.select(self.cube)
        self.preview.enable()
        self.assertTrue(self.btn.isEnabled())
        self.preview.disable()
        self.assertTrue(self.btn.isEnabled())

    def test_create_button_finalizes(self):
        """Clicking Create commits and disables the preview."""
        cmds.select(self.cube)
        initial_y = self._y(self.cube)
        self.preview.enable()

        self.btn.click()

        self.assertFalse(self.chk.isChecked())
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)


class _BevelEdge:
    """Bevels each object's first edge with construction history, as the Bevel
    tool does (``polyBevel3``)."""

    PRESERVE_GEOMETRY = True

    def perform_operation(self, objects, contract=None):
        for obj in objects:
            cmds.polyBevel3(f"{obj}.e[0]", offset=0.1, constructionHistory=True)


class TestPreviewKeepsPriorWork(MayaTkTestCase):
    """A preview never takes the user's earlier work with it (2026-10-31).

    A history op on a mesh with unbaked vertex tweaks moves the tweaks into a
    new ``polyTweak``; the rollback deleted it as "created", so after Create the
    first Ctrl+Z seemed to undo the user's earlier moves too (Bevel, reported).
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="tweaked_cube")[0]  # with history
        self.moved = None

    def _pos(self, index=7):
        return tuple(round(v, 4) for v in cmds.pointPosition(f"{self.cube}.vtx[{index}]"))

    def _tweak(self, delta=(-0.1, 0.1, 0.1)):
        self.original = self._pos()
        cmds.move(*delta, f"{self.cube}.vtx[7]", relative=True)
        self.moved = self._pos()
        self.assertNotEqual(self.moved, self.original)

    def _preview(self, op):
        preview = Preview(op, _CheckBox(), _PushButton(), message_func=lambda m: None)
        self.addCleanup(preview.cleanup)
        return preview

    def test_rollback_restores_tweaks_moved_into_a_polyTweak(self):
        self._tweak()
        contract = CleanupContract()
        with contract:
            cmds.polySmooth(self.cube, constructionHistory=True)
        contract.rollback()
        self.assertEqual(self._pos(), self.moved)
        self.assertEqual(cmds.ls(type="polyTweak"), [])

    def test_previewed_commit_undo_keeps_the_prior_vertex_move(self):
        self._tweak()
        cmds.select(self.cube)
        preview = self._preview(_BevelEdge())
        preview.enable()
        preview.refresh()
        preview.finalize_changes()
        # The bevel renumbers vertices: the moved point is still one of them.
        points = {
            tuple(round(v, 4) for v in cmds.pointPosition(f"{self.cube}.vtx[{i}]"))
            for i in range(cmds.polyEvaluate(self.cube, vertex=True))
        }
        self.assertIn(self.moved, points, "the preview dropped the vertex move")

        cmds.undo()  # the Bevel
        self.assertEqual(cmds.polyEvaluate(self.cube, face=True), 6)
        self.assertEqual(self._pos(), self.moved, "Undo took the earlier vertex move")
        for _ in range(2):  # the select, then the move itself
            cmds.undo()
        self.assertEqual(self._pos(), self.original)

    def test_discard_keeps_construction_history(self):
        self._tweak(delta=(0.4, 0.4, 0.4))  # outward: the bbox changes
        cmds.select(self.cube)
        preview = self._preview(_BevelEdge())
        preview.enable()
        preview.disable()
        self.assertEqual(self._pos(), self.moved)
        self.assertIn(
            "polyCube1", cmds.listHistory(self.cube) or [],
            "the discard deleted the mesh's construction history",
        )

    def test_discard_records_nothing_on_a_multi_material_mesh(self):
        for index, colour in enumerate(((1, 0, 0), (0, 0, 1))):
            shader = cmds.shadingNode("lambert", asShader=True, name=f"mat{index}")
            cmds.setAttr(f"{shader}.color", *colour, type="double3")
            group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
            cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
            cmds.sets(f"{self.cube}.f[{index * 3}:{index * 3 + 2}]", forceElement=group)
        cmds.move(0, 2, 0, self.cube, relative=True)
        moved_y = cmds.xform(self.cube, query=True, translation=True, worldSpace=True)[1]
        cmds.select(self.cube)
        preview = self._preview(_BevelEdge())
        preview.enable()
        preview.disable()
        cmds.undo()  # the select
        cmds.undo()  # the move
        self.assertAlmostEqual(
            cmds.xform(self.cube, query=True, translation=True, worldSpace=True)[1],
            moved_y - 2, places=4, msg="the discard put steps on the user's queue",
        )


class TestPreviewBypass(MayaTkTestCase):
    """Committing WITHOUT a preview (the default) and the ``require_preview`` opt-in.

    The preview is a convenience, not a prerequisite: Create runs the operation
    once on the live selection, gated exactly like ``enable`` and wrapped in the
    same single undo chunk. ``require_preview=True`` restores the old contract
    (Create dead until Preview is on).
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="bypass_cube")[0]
        self.chk = _CheckBox()
        self.btn = _PushButton()
        self.messages = []

    def _preview(self, op=None, **kwargs):
        kwargs.setdefault("message_func", self.messages.append)
        preview = Preview(op or MockOperation(), self.chk, self.btn, **kwargs)
        self.addCleanup(preview.cleanup)
        return preview

    def _y(self, node):
        return cmds.xform(node, query=True, worldSpace=True, translation=True)[1]

    def test_create_without_preview_commits(self):
        """Create with the preview off runs the op once on the selection."""
        preview = self._preview()
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        preview.finalize_changes()

        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)
        self.assertEqual(preview.operation_instance.perform_count, 1)
        self.assertFalse(preview.is_enabled)
        self.assertFalse(self.chk.isChecked())

    def test_bypassed_commit_is_one_undo_chunk(self):
        """One Ctrl+Z reverts a bypassed commit, exactly like a previewed one."""
        preview = self._preview()
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        preview.finalize_changes()
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

        cmds.undo()
        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)

    def test_bypassed_commit_gates_on_selection(self):
        """No selection -> message, no run (same gate as enable)."""
        preview = self._preview()
        cmds.select(clear=True)

        preview.finalize_changes()

        self.assertEqual(preview.operation_instance.perform_count, 0)
        self.assertTrue(any("No objects" in m for m in self.messages))

    def test_bypassed_commit_gates_on_validation(self):
        preview = self._preview(validation_func=lambda objs: False)
        cmds.select(self.cube)
        initial_y = self._y(self.cube)

        preview.finalize_changes()

        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)
        self.assertTrue(any("validation" in m.lower() for m in self.messages))

    def test_bypassed_commit_runs_prepare_hook(self):
        """The one-shot precondition hook runs on the bypass path too --
        perform_operation may depend on the state it puts in place."""
        calls = []

        class _HookOp(MockOperation):
            def prepare_operation(self, objects):
                calls.append(list(objects))

        preview = self._preview(op=_HookOp())
        cmds.select(self.cube)

        preview.finalize_changes()

        self.assertEqual(len(calls), 1)
        self.assertEqual(preview.operation_instance.perform_count, 1)

    def _assert_one_undo_takes_back_commit_and_finalize(self, previewed):
        """The finalize step (Duplicate Radial's regroup) belongs to the commit's
        undo entry: it ran after the chunk closed, so the first Ctrl+Z took back
        only the regroup and the copies needed a second."""
        preview = self._preview(
            finalize_func=lambda: cmds.group(self.cube, name="finalize_grp")
        )
        cmds.select(self.cube)
        initial_y = self._y(self.cube)
        if previewed:
            preview.enable()
        preview.finalize_changes()
        self.assertTrue(cmds.objExists("finalize_grp"))
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)

        cmds.undo()
        self.assertFalse(cmds.objExists("finalize_grp"), "the finalize step outlived the undo")
        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)

    def test_previewed_commit_and_finalize_are_one_undo(self):
        self._assert_one_undo_takes_back_commit_and_finalize(previewed=True)

    def test_bypassed_commit_and_finalize_are_one_undo(self):
        self._assert_one_undo_takes_back_commit_and_finalize(previewed=False)

    def test_bypassed_commit_runs_finalize_func(self):
        preview = self._preview(finalize_func=lambda: self.messages.append("finalized"))
        cmds.select(self.cube)

        preview.finalize_changes()

        self.assertIn("finalized", self.messages)

    def test_failed_bypass_commit_skips_finalize_func(self):
        """A gate rejection commits nothing, so the post-commit hook must not
        fire (it would regroup/discard against an unchanged scene)."""
        op = MockOperation()
        preview = self._preview(op=op, finalize_func=lambda: self.messages.append("f"))
        cmds.select(clear=True)

        preview.finalize_changes()

        self.assertNotIn("f", self.messages)
        self.assertEqual(op.perform_count, 0)

    def test_require_preview_gates_create(self):
        """Opt-in panels keep the old contract: button dead and finalize a
        no-op until a preview is running."""
        op = MockOperation()
        preview = self._preview(op=op, require_preview=True)
        self.assertFalse(self.btn.isEnabled())

        cmds.select(self.cube)
        initial_y = self._y(self.cube)
        preview.finalize_changes()
        self.assertEqual(op.perform_count, 0)
        self.assertAlmostEqual(self._y(self.cube), initial_y, places=4)

        preview.enable()
        self.assertTrue(self.btn.isEnabled())
        preview.finalize_changes()
        self.assertFalse(self.btn.isEnabled())
        self.assertAlmostEqual(self._y(self.cube), initial_y + 1, places=4)


class TestPreviewRestoreFunc(MayaTkTestCase):
    """``restore_func`` (blendertk's Preview takes it too): called once after
    the rollback that DISCARDS the preview -- an un-check or a failed pass --
    never on a commit, and recorded nowhere on the undo queue. For state no
    rollback reaches (Shadow Rig: the export carrier's record, its PNGs)."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="restore_cube")[0]
        self.calls = []

    def _preview(self, op=None, restore=None):
        preview = Preview(
            op or MockOperation(),
            _CheckBox(),
            _PushButton(),
            restore_func=restore or self._restore,
            message_func=lambda m: None,
        )
        self.addCleanup(preview.cleanup)
        return preview

    def _restore(self):
        # The rollback already ran: the cube is back where it started.
        self.calls.append(cmds.xform(self.cube, q=True, ws=True, t=True)[1])

    def test_a_discard_restores_after_the_rollback(self):
        preview = self._preview()
        cmds.select(self.cube)
        preview.enable()
        preview.disable()
        self.assertEqual(len(self.calls), 1)
        self.assertAlmostEqual(self.calls[0], 0.0, places=4)
        preview.disable()  # nothing previewed: nothing to restore
        self.assertEqual(len(self.calls), 1)

    def test_a_failed_pass_restores(self):
        op = MockOperation()
        op.should_fail = True
        preview = self._preview(op)
        cmds.select(self.cube)
        preview.enable()
        self.assertFalse(preview.is_enabled)
        self.assertEqual(len(self.calls), 1)

    def test_a_commit_never_restores(self):
        preview = self._preview()
        cmds.select(self.cube)
        preview.enable()
        preview.finalize_changes()  # previewed
        preview.finalize_changes()  # straight from the selection
        self.assertEqual(self.calls, [])

    def test_the_restore_is_recorded_nowhere(self):
        preview = self._preview(
            restore=lambda: cmds.setAttr(f"{self.cube}.translateX", 5.0)
        )
        cmds.select(self.cube)
        preview.enable()
        before = cmds.undoInfo(q=True, undoName=True)
        preview.disable()
        self.assertEqual(cmds.getAttr(f"{self.cube}.translateX"), 5.0)
        self.assertEqual(cmds.undoInfo(q=True, undoName=True), before)


class TestPreviewWindowHooks(MayaTkTestCase):
    """The panel window's show / hide hooks (``enable_on_show``,
    ``disable_on_hide``) and the checkbox wiring a user drives."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="hook_cube")[0]
        self.window = _Window()

    def _preview(self, op=None, **kwargs):
        kwargs.setdefault("message_func", lambda m: None)
        chk, btn = _CheckBox(self.window), _PushButton(self.window)
        preview = Preview(op or MockOperation(), chk, btn, **kwargs)
        self.addCleanup(preview.cleanup)
        return preview, chk, btn

    def _y(self):
        return cmds.xform(self.cube, query=True, worldSpace=True, translation=True)[1]

    def test_enable_on_show_previews_as_the_window_shows(self):
        preview, chk, _btn = self._preview(enable_on_show=True)
        cmds.select(self.cube)
        self.window.on_show.emit()
        self.assertTrue(preview.is_enabled)
        self.assertTrue(chk.isChecked())
        self.assertAlmostEqual(self._y(), 1.0, places=4)
        self.window.on_show.emit()  # a second show builds no second pass
        self.assertAlmostEqual(self._y(), 1.0, places=4)

    def test_a_show_previews_nothing_by_default(self):
        preview, chk, _btn = self._preview()
        cmds.select(self.cube)
        self.window.on_show.emit()
        self.assertFalse(preview.is_enabled)
        self.assertFalse(chk.isChecked())

    def test_a_hide_discards_the_preview_by_default(self):
        preview, chk, _btn = self._preview()
        cmds.select(self.cube)
        preview.enable()
        self.window.on_hide.emit()
        self.assertFalse(preview.is_enabled)
        self.assertFalse(chk.isChecked())
        self.assertAlmostEqual(self._y(), 0.0, places=4)

    def test_disable_on_hide_false_keeps_the_preview(self):
        preview, chk, _btn = self._preview(disable_on_hide=False)
        cmds.select(self.cube)
        preview.enable()
        self.window.on_hide.emit()
        self.assertTrue(preview.is_enabled)
        self.assertAlmostEqual(self._y(), 1.0, places=4)

    def test_the_users_clicks_preview_and_discard(self):
        op = MockOperation()
        preview, chk, _btn = self._preview(op)
        cmds.select(self.cube)
        chk.click()
        self.assertTrue(preview.is_enabled)
        self.assertEqual(op.perform_count, 1)
        chk.click()
        self.assertFalse(preview.is_enabled)
        self.assertAlmostEqual(self._y(), 0.0, places=4)

    def test_a_programmatic_enable_runs_one_pass(self):
        """Checking the box FOR the user must not re-enter the preview."""
        op = MockOperation()
        preview, chk, _btn = self._preview(op)
        cmds.select(self.cube)
        preview.enable()
        self.assertTrue(chk.isChecked())
        self.assertEqual(op.perform_count, 1)
        preview.disable()
        self.assertFalse(chk.isChecked())
        self.assertAlmostEqual(self._y(), 0.0, places=4)

    def test_refresh_with_no_preview_does_nothing(self):
        op = MockOperation()
        preview, _chk, _btn = self._preview(op)
        cmds.select(self.cube)
        preview.refresh()
        self.assertEqual(op.perform_count, 0)
        self.assertAlmostEqual(self._y(), 0.0, places=4)

    def test_the_create_button_commits_one_undo_step(self):
        preview, chk, btn = self._preview(undo_message="Hook Commit")
        cmds.select(self.cube)
        chk.click()
        btn.click()
        self.assertFalse(preview.is_enabled)
        self.assertAlmostEqual(self._y(), 1.0, places=4)
        self.assertEqual(cmds.undoInfo(q=True, undoName=True), "Hook Commit")
        cmds.undo()
        self.assertAlmostEqual(self._y(), 0.0, places=4)


class TestCleanupContractAttrRestore(MayaTkTestCase):
    """attr-snapshot restore across value types (Qt-free, direct contract)."""

    def test_rollback_restores_string_attr(self):
        """A snapshotted STRING channel must restore on rollback — a bare
        setAttr raises on string attrs (they need type="string"), which the
        restore loop previously swallowed, leaving the mutated value behind
        (regression: data_export producer channels — e.g. shadows —
        snapshotted by a previewed op)."""
        node = cmds.createNode("transform", name="contract_str_node")
        cmds.addAttr(node, ln="payload", dt="string")
        cmds.setAttr(f"{node}.payload", "before", type="string")

        contract = CleanupContract()
        contract.record_modification(node, "payload")
        cmds.setAttr(f"{node}.payload", "after", type="string")
        contract.rollback()

        self.assertEqual(cmds.getAttr(f"{node}.payload"), "before")

    def test_rollback_empties_a_string_attr_that_was_empty(self):
        """An empty string channel snapshots as the ``None`` getAttr reads, and
        the bare setAttr raised on it into the swallowed except: rollback left
        the previewed value behind (the shape ``Attributes.pinned`` had).

        Added: 2026-10-03
        """
        node = cmds.createNode("transform", name="contract_empty_str_node")
        cmds.addAttr(node, ln="payload", dt="string")
        self.assertIsNone(cmds.getAttr(f"{node}.payload"))

        contract = CleanupContract()
        contract.record_modification(node, "payload")
        cmds.setAttr(f"{node}.payload", "after", type="string")
        contract.rollback()

        self.assertFalse(cmds.getAttr(f"{node}.payload"))

    def test_rollback_restores_float_attr(self):
        """The pre-existing scalar path still restores (guard for the new
        string branch not disturbing it)."""
        node = cmds.createNode("transform", name="contract_flt_node")
        contract = CleanupContract()
        contract.record_modification(node, "translateY")
        cmds.setAttr(f"{node}.translateY", 5.0)
        contract.rollback()
        self.assertAlmostEqual(cmds.getAttr(f"{node}.translateY"), 0.0, places=5)

    def test_rollback_deletes_attr_added_after_snapshot(self):
        """Recording an attr that does not exist yet must roll back by
        DELETING it (regression: previewing a shadow rig in a scene whose
        data_export carrier pre-existed — created by Shots/Audio — left a
        stale shadows channel behind after canceling the preview,
        because the missing-attr getAttr raised and the snapshot was
        silently skipped)."""
        node = cmds.createNode("transform", name="contract_new_attr_node")
        contract = CleanupContract()
        contract.record_modification(node, "payload")
        cmds.addAttr(node, ln="payload", dt="string")
        cmds.setAttr(f"{node}.payload", "added by op", type="string")
        contract.rollback()

        self.assertFalse(
            cmds.attributeQuery("payload", node=node, exists=True),
            "attr added after the snapshot survived rollback",
        )


class TestPreviewEdgeCases(MayaTkTestCase):
    """Constructor guards + cleanup."""

    def test_missing_perform_operation_raises(self):
        class BadOperation:
            pass

        with self.assertRaises(ValueError) as ctx:
            Preview(BadOperation(), _CheckBox(), _PushButton())
        self.assertIn("perform_operation", str(ctx.exception))

    def test_none_checkbox_raises(self):
        with self.assertRaises(ValueError):
            Preview(MockOperation(), None, _PushButton())

    def test_none_button_raises(self):
        with self.assertRaises(ValueError):
            Preview(MockOperation(), _CheckBox(), None)

    def test_cleanup_disables_active_preview_and_deregisters(self):
        """cleanup() rolls back an active preview and drops the instance from
        the class registry (replacing the old scriptJob-teardown contract)."""
        cube = cmds.polyCube(name="cleanup_cube")[0]
        chk = _CheckBox()
        btn = _PushButton()
        preview = Preview(MockOperation(), chk, btn, message_func=lambda m: None)

        cmds.select(cube)
        preview.enable()
        self.assertTrue(preview.is_enabled)
        self.assertIn(preview, Preview._instances)
        y_enabled = cmds.xform(cube, q=True, ws=True, t=True)[1]
        self.assertAlmostEqual(y_enabled, 1.0, places=4)

        preview.cleanup()

        self.assertFalse(preview.is_enabled)
        self.assertNotIn(preview, Preview._instances)
        # disable() during cleanup rolled the move back.
        self.assertAlmostEqual(
            cmds.xform(cube, q=True, ws=True, t=True)[1], 0.0, places=4
        )

    def test_cleanup_all_instances_clears_registry(self):
        chk = _CheckBox()
        btn = _PushButton()
        preview = Preview(MockOperation(), chk, btn, message_func=lambda m: None)
        self.assertIn(preview, Preview._instances)

        Preview.cleanup_all_instances()
        self.assertEqual(len(Preview._instances), 0)


class TestPreviewSelectResult(MayaTkTestCase):
    """First-class *Select Result* on the Preview orchestrator.

    A panel passes ``select_result_checkbox`` + ``result_provider`` and Preview
    owns the whole feature -- applying it after every preview build and on
    commit (per the toggle) and wiring the toggle live -- so a panel gets it for
    free, the way Curve to Tube / Curtain used to hand-wire. The lower-level
    selection mechanics live in ``apply_result_selection`` (tested directly at
    the end for the toggle-reread and missing-widget paths).
    """

    def _preview(self, result_provider, checkbox=None):
        chk = checkbox if checkbox is not None else _CheckBox()
        preview = Preview(
            MockOperation(),
            _CheckBox(),
            _PushButton(),
            message_func=lambda m: None,
            select_result_checkbox=chk,
            result_provider=result_provider,
        )
        self.addCleanup(preview.cleanup)
        return preview, chk

    def test_apply_selects_on_and_deselects_off(self):
        mesh = cmds.polyPlane(name="sr_onoff")[0]
        preview, chk = self._preview(lambda: mesh)
        chk.setChecked(True)
        cmds.select(clear=True)
        preview._apply_select_result()
        self.assertIn(mesh, cmds.ls(selection=True) or [])

        chk.setChecked(False)
        cmds.select(mesh)
        preview._apply_select_result()
        self.assertNotIn(mesh, cmds.ls(selection=True) or [])

    def test_toggle_applies_live(self):
        # Toggling the checkbox (de)selects the current result immediately,
        # without re-running the operation -- Preview wires it in __init__.
        mesh = cmds.polyPlane(name="sr_live")[0]
        preview, chk = self._preview(lambda: mesh)
        cmds.select(clear=True)
        chk.setChecked(True)
        self.assertIn(mesh, cmds.ls(selection=True) or [])
        chk.setChecked(False)
        self.assertNotIn(mesh, cmds.ls(selection=True) or [])

    def test_off_clears_leftover_component_selection(self):
        # An op can leave the result in COMPONENT selection (polySoftEdge's
        # edges); 'off' must still fully clear it (object_mode collapses the
        # component selection onto the object, then deselects).
        mesh = cmds.polyPlane(name="sr_comp")[0]
        chk = _CheckBox()
        chk.setChecked(False)
        preview, _ = self._preview(lambda: mesh, checkbox=chk)
        cmds.select(f"{mesh}.e[0:5]")
        preview._apply_select_result()
        self.assertEqual(cmds.ls(selection=True) or [], [])

    def test_unconfigured_is_noop(self):
        # No checkbox/provider -> the feature is inert and never touches the
        # selection (backward compatible for panels that don't opt in).
        preview = Preview(
            MockOperation(),
            _CheckBox(),
            _PushButton(),
            message_func=lambda m: None,
        )
        self.addCleanup(preview.cleanup)
        mesh = cmds.polyPlane(name="sr_noop")[0]
        cmds.select(mesh)
        preview._apply_select_result()
        self.assertIn(mesh, cmds.ls(selection=True) or [])

    def test_provider_error_is_safe(self):
        def boom():
            raise RuntimeError("provider blew up")

        chk = _CheckBox()
        chk.setChecked(True)
        preview, _ = self._preview(boom, checkbox=chk)
        preview._apply_select_result()  # must not raise

    def test_honored_through_full_lifecycle(self):
        """Real enable -> commit: Select Result governs the selection on the
        live preview AND after commit, including clearing the op's leftover
        component selection -- proving Preview applies after the operation
        (preview) and after finalize_func (commit)."""
        target = cmds.polyCube(name="sr_target")[0]

        class _Op:
            def __init__(self):
                self.operated_objects = set()
                self.result = None

            def perform_operation(self, objects, contract):
                self.result = cmds.polyPlane(name="sr_built")[0]
                cmds.select(f"{self.result}.e[0:3]")  # leftover component sel

        op = _Op()
        chk = _CheckBox()  # starts OFF
        preview = Preview(
            op,
            _CheckBox(),
            _PushButton(),
            message_func=lambda m: None,
            select_result_checkbox=chk,
            result_provider=lambda: op.result,
        )
        self.addCleanup(preview.cleanup)

        cmds.select(target)
        preview.enable()
        # OFF on the live preview -> result not selected, no leftover components.
        self.assertNotIn(op.result, cmds.ls(selection=True) or [])
        self.assertFalse(
            cmds.filterExpand(cmds.ls(selection=True), sm=(31, 32, 34)) or []
        )

        # Turn ON, commit -> the committed result is selected.
        chk.setChecked(True)
        preview.finalize_changes()
        built = op.result
        self.assertTrue(cmds.objExists(built))
        self.assertIn(built, cmds.ls(selection=True) or [])

    # ------------------------------------------- primitive (apply_result_selection)
    def test_primitive_missing_widget_falls_back_to_select(self):
        # A None/dead checkbox falls back to selecting (the documented default).
        mesh = cmds.polyPlane(name="sr_prim")[0]
        cmds.select(clear=True)
        Preview.apply_result_selection(None, mesh, object_mode=True)
        self.assertIn(mesh, cmds.ls(selection=True) or [])

    def test_primitive_deferred_reassert_rereads_settled_toggle(self):
        """Regression (interactive marking-menu state-restore): the checkbox can
        read its stale .ui default on the immediate apply and settle to the saved
        value just after. The deferred idle re-assert must RE-READ the toggle so
        the settled value wins, not a commit-time snapshot."""
        mesh = cmds.polyPlane(name="sr_settle")[0]
        mesh_long = cmds.ls(mesh, long=True)[0]

        class _SettlingCheck:
            def __init__(self):
                self._reads = 0

            def isChecked(self):  # True first (stale), then False (settled)
                self._reads += 1
                return self._reads == 1

        captured = []
        orig = cmds.evalDeferred
        cmds.evalDeferred = lambda fn, **kw: captured.append(fn)
        try:
            cmds.select(clear=True)
            Preview.apply_result_selection(
                _SettlingCheck(), mesh, object_mode=True, defer=True
            )
        finally:
            cmds.evalDeferred = orig

        self.assertIn(mesh_long, cmds.ls(selection=True, long=True) or [])  # stale True
        self.assertTrue(captured, "defer must schedule an idle re-assert")
        for fn in captured:
            fn()
        self.assertNotIn(mesh_long, cmds.ls(selection=True, long=True) or [])  # settled

    def test_primitive_deferred_reassert_is_recorded_nowhere(self):
        """The idle re-assert after a commit runs outside the commit's undo
        chunk: recorded, it became the first Ctrl+Z after Create, one that
        seemed to do nothing."""
        mesh = cmds.polyPlane(name="sr_unrecorded")[0]
        captured = []
        orig = cmds.evalDeferred
        cmds.evalDeferred = lambda fn, **kw: captured.append(fn)
        try:
            Preview.apply_result_selection(
                _CheckBox(checked=True), mesh, object_mode=True, defer=True
            )
        finally:
            cmds.evalDeferred = orig
        self.assertTrue(captured, "defer must schedule an idle re-assert")
        cmds.select(clear=True)
        cmds.move(5, 0, 0, mesh)  # the user's last recorded action
        for fn in captured:
            fn()
        self.assertIn(mesh, cmds.ls(selection=True) or [])
        cmds.undo()
        self.assertAlmostEqual(
            cmds.getAttr(f"{mesh}.translateX"),
            0.0,
            places=4,
            msg="the first Ctrl+Z undid the re-assert instead of the user's move",
        )


class _Mirror:
    """An ``EditUtils.mirror`` as a panel previews it; *symmetrize*: its Center."""

    MUTATES_SELECTION = True

    def __init__(self, symmetrize=False, **options):
        self.symmetrize = symmetrize
        self.options = {"axis": "x", "pivot": "xmax", **options}

    def perform_operation(self, objects, contract=None):
        from mayatk.edit_utils._edit_utils import EditUtils

        if self.symmetrize:
            EditUtils.cut_along_axis(
                objects, axis="x", invert=True, delete=True, mirror=True
            )
        else:
            EditUtils.mirror(objects, **self.options)


class _BevelEdges:
    PRESERVE_GEOMETRY = True

    def perform_operation(self, objects, contract=None):
        cmds.polyBevel3(f"{objects[0]}.e[0:3]", offset=0.1, constructionHistory=True)


def _shading(obj):
    from mayatk.mat_utils._mat_utils import MatUtils

    return {
        group: faces if faces is None else sorted(faces)
        for group, faces in MatUtils.get_shading_assignments(obj).items()
    }


def _two_materials(obj, split):
    """Give faces up to *split* one shading group and the rest another."""
    last = cmds.polyEvaluate(obj, face=True) - 1
    for faces in (f"0:{split - 1}", f"{split}:{last}"):
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.sets(f"{obj}.f[{faces}]", edit=True, forceElement=sg)


class TestPreviewShading(MayaTkTestCase):
    """What a previewed operation leaves on a multi-material mesh: what the
    operation gives it with no preview, on every pass and after the commit."""

    OPERATIONS = (
        ("combine", _Mirror(mergeMode=0)),
        ("merge", _Mirror(mergeMode=1)),
        ("extrude", _Mirror(mergeMode=2)),
        ("center", _Mirror(symmetrize=True)),
        ("bevel", _BevelEdges()),
    )

    def _cube(self):
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(sx=4)[0]
        cmds.delete(cube, constructionHistory=True)
        _two_materials(cube, 6)
        return cube

    def test_mirrored_faces_keep_their_materials(self):
        from mayatk.core_utils.preview import MayaPreviewSession

        cube = self._cube()
        first = next(k for k, faces in _shading(cube).items() if 0 in faces)
        MayaPreviewSession(_Mirror(mergeMode=0)).apply([cube])
        self.assertEqual(_shading(cube)[first], [*range(6), *range(18, 24)])

    def test_every_pass_and_the_commit_give_the_operations_own_materials(self):
        from mayatk.core_utils.preview import MayaPreviewSession

        for name, operation in self.OPERATIONS:
            with self.subTest(name):
                cube = self._cube()
                operation.perform_operation([cube])
                want = _shading(cube)

                cube = self._cube()
                pristine = _shading(cube)
                session = MayaPreviewSession(operation)
                session.begin([cube])
                for _ in range(3):
                    session.run()
                    self.assertEqual(_shading(cube), want)
                    session.rollback()
                    self.assertEqual(_shading(cube), pristine)
                session.run()
                with session.undo_step("commit"):
                    session.commit()
                self.assertEqual(_shading(cube), want)
                cmds.undo()
                self.assertEqual(_shading(cube), pristine)
                cmds.redo()
                self.assertEqual(_shading(cube), want)


    def test_a_symmetrized_mesh_of_the_same_counts_is_rolled_back(self):
        """One already symmetric in its edges comes out of the Center pivot with
        the same counts and extent: it was taken for the original, and a
        canceled preview left the mirrored shape in its place."""
        from mayatk.core_utils.preview import MayaPreviewSession

        cube = self._cube()
        cmds.move(0, 0.2, 0, f"{cube}.vtx[5]", relative=True)  # x < 0, inside
        cmds.move(0, 0.2, 0, f"{cube}.vtx[8]", relative=True)
        cmds.delete(cube, constructionHistory=True)
        points = cmds.xform(f"{cube}.vtx[*]", q=True, t=True, os=True)
        session = MayaPreviewSession(_Mirror(symmetrize=True))
        session.begin([cube])
        session.run()
        self.assertNotEqual(cmds.xform(f"{cube}.vtx[*]", q=True, t=True, os=True), points)
        session.rollback()
        self.assertEqual(cmds.xform(f"{cube}.vtx[*]", q=True, t=True, os=True), points)


class TestPreviewOfAGroup(MayaTkTestCase):
    """A pass on a group changes and deletes what is under it: a rollback puts
    all of that back, not the group alone."""

    def _group(self):
        """Two cubes sharing a shape and one mesh of two materials, a locator
        parented to it, in a group within a group."""
        cmds.file(new=True, force=True)
        a = cmds.polyCube(name="a", constructionHistory=False)[0]
        cmds.move(3, 0, 0, a)
        b = cmds.instance(a, name="b")[0]
        cmds.move(-6, 0, 0, b)
        c = cmds.polyCube(name="c", sx=4, constructionHistory=False)[0]
        cmds.parent(cmds.spaceLocator(name="spot")[0], c)
        _two_materials(c, 6)
        return cmds.group(cmds.group(a, b, name="inner"), c, name="outer")

    @staticmethod
    def _state():
        """Each object: its UUID, and of a mesh the faces, reach and materials."""
        found = {}
        for path in cmds.ls("outer", dagObjects=True, long=True, type="transform"):
            shape = cmds.listRelatives(path, shapes=True, type="mesh", fullPath=True)
            found[path] = [cmds.ls(path, uuid=True)] + (
                [
                    cmds.polyEvaluate(path, face=True),
                    [round(v, 3) + 0.0 for v in cmds.exactWorldBoundingBox(path)],
                    _shading(path),
                ]
                if shape
                else []
            )
        return found

    def test_a_new_half_under_the_originals_name_goes_with_the_rollback(self):
        """Delete Original gives the mirrored half the source's name and place:
        told by its name alone, it was no new object, and stayed."""
        from mayatk.core_utils.preview import MayaPreviewSession

        for grouped in (False, True):
            with self.subTest(grouped=grouped):
                cmds.file(new=True, force=True)
                cube = cmds.polyCube(name="cube")[0]
                cmds.move(3, 0, 0, cube)
                picked = cmds.group(cube, name="grp") if grouped else cube
                uuid = cmds.ls(cube, uuid=True)
                session = MayaPreviewSession(
                    _Mirror(mergeMode=-1, pivot="world", delete_original=True, children=grouped)
                )
                session.begin([picked])
                for _ in range(2):
                    session.run()
                    self.assertEqual(len(cmds.ls(type="mesh", noIntermediate=True)), 2)
                    session.rollback()
                    self.assertEqual(cmds.ls(type="mesh"), ["cubeShape"])
                    self.assertEqual(cmds.ls("cube", uuid=True), uuid)
                    self.assertAlmostEqual(cmds.exactWorldBoundingBox(cube)[0], 2.5)

    def test_a_rollback_puts_back_every_mesh_in_it(self):
        from mayatk.core_utils.preview import MayaPreviewSession

        for name, operation in (
            ("combine", _Mirror(mergeMode=0, pivot="world", children=True)),
            ("extrude", _Mirror(mergeMode=2, pivot="world", children=True)),
            ("center", _Mirror(symmetrize=True)),
            ("separate", _Mirror(mergeMode=-1, delete_original=True, children=True)),
        ):
            with self.subTest(name):
                group = self._group()
                before = self._state()
                shapes = {"a", "b", "c"}
                session = MayaPreviewSession(operation)
                session.begin([group])
                session.run()
                once = self._state()
                self.assertNotEqual(once, before)
                session.rollback()
                self.assertEqual(self._state(), before)
                self.assertEqual(
                    {n.split("|")[-1] for n, s in self._state().items() if s[1:]},
                    shapes,
                )
                session.run()
                again = self._state()
                self.assertEqual(
                    {k: v[1:] for k, v in again.items()},
                    {k: v[1:] for k, v in once.items()},
                )
                session.rollback()
                self.assertEqual(self._state(), before)
                self.assertFalse(cmds.ls("_preview_preserve*"))

    def test_a_pick_of_a_group_and_what_is_in_it_leaves_no_copy_behind(self):
        """Each picked object was kept apart as a copy, one under another's: a rollback, or the pass
        after it, met the copy of the inner one in the group."""
        from mayatk.core_utils.preview import MayaPreviewSession

        for options in ({}, {"delete_original": True}):
            for reverse in (False, True):
                with self.subTest(options=options, reverse=reverse):
                    self._group()
                    before = self._state()
                    picked = cmds.ls("outer", dagObjects=True, long=True, type="transform")
                    session = MayaPreviewSession(_Mirror(mergeMode=-1, pivot="world", **options))
                    session.begin(picked[::-1] if reverse else picked)
                    for _ in range(2):
                        session.run()
                        made = cmds.ls(type="transform")
                        self.assertFalse([n for n in cmds.ls("outer*", dag=True) if "_preview" in n])
                        self.assertEqual(sum("spot" in n for n in made if "_preview" not in n), 1 if options else 2)
                        session.rollback()
                        self.assertEqual(self._state(), before)
                        self.assertFalse(cmds.ls("_preview_preserve*"))


class TestPreviewPrepareOperation(MayaTkTestCase):
    """``prepare_operation`` — the one-shot precondition hook.

    Some operations need scene state in place that must NOT participate in
    rollback. Mirror's case: forking an instanced shape inside
    ``perform_operation`` is unreversible — rollback deletes the forked shape
    as a *created* node, and the preserved-original restore never fires
    (it only triggers for originals that were deleted), leaving the transform
    empty. Running it once at ``enable``, outside any contract, keeps every
    later refresh/rollback cycle clean.
    """

    class _PrepareOp(MockOperation):
        def __init__(self):
            super().__init__()
            self.prepared = []

        def prepare_operation(self, objects):
            self.prepared.append(list(objects))
            NodeUtils.uninstance(objects)

    def _preview(self, op):
        preview = Preview(
            op,
            _CheckBox(),
            _PushButton(),
            message_func=lambda m: None,
        )
        self.addCleanup(preview.cleanup)
        return preview

    def test_hook_runs_once_at_enable_before_the_operation(self):
        mesh = cmds.polyCube(name="prep_hook")[0]
        op = self._PrepareOp()
        preview = self._preview(op)

        cmds.select(mesh)
        preview.enable()

        self.assertEqual(len(op.prepared), 1, "prepare_operation must run once")
        self.assertEqual(op.perform_count, 1)
        # Refreshing re-runs the operation but NOT the precondition.
        preview.refresh()
        self.assertEqual(len(op.prepared), 1, "prepare must not re-run on refresh")
        self.assertEqual(op.perform_count, 2)

    def test_instanced_mirror_round_trips_through_preview(self):
        """The regression this hook exists for: previewing a mirror on an
        instanced object and canceling must leave BOTH objects intact.
        Pre-hook this emptied them — rollback deleted the forked shape and the
        transforms survived shapeless.
        """
        src = cmds.polyCube(name="prep_src", width=2, height=1, depth=1)[0]
        sib = cmds.instance(src, name="prep_sib")[0]
        cmds.move(10, 0, 0, sib)

        op = self._PrepareOp()
        preview = self._preview(op)
        cmds.select(src)
        preview.enable()  # prepare (fork) + first preview build

        # The link is broken outside the contract...
        for node in (src, sib):
            shape = cmds.listRelatives(node, shapes=True, ni=True, fullPath=True)[0]
            self.assertEqual(
                len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []), 1
            )

        preview.disable()  # rollback

        # ...and both objects survive the rollback with their geometry.
        for node in (src, sib):
            self.assertTrue(cmds.objExists(node), f"{node} was destroyed")
            self.assertTrue(
                cmds.listRelatives(node, shapes=True, ni=True),
                f"{node} was left shapeless by the rollback",
            )
            self.assertEqual(cmds.polyEvaluate(node, face=True), 6)

    def test_failing_hook_aborts_the_enable(self):
        """If the precondition can't be met, previewing isn't safe — the enable
        must bail instead of running the operation, and must not leave any
        half-populated capture state behind."""
        mesh = cmds.polyCube(name="prep_fail")[0]

        class _Boom(MockOperation):
            def prepare_operation(self, objects):
                raise RuntimeError("precondition failed")

        op = _Boom()
        preview = self._preview(op)
        cmds.select(mesh)
        preview.enable()

        self.assertFalse(preview.is_enabled, "enable should have aborted")
        self.assertEqual(op.perform_count, 0, "operation ran despite a failed prepare")
        self.assertFalse(
            preview.session._captured_objects, "stale capture state after abort"
        )

    def test_hook_runs_before_capture(self):
        """The hook precedes the snapshots, so they reflect the state the
        preview actually starts from — not the pre-precondition scene."""
        mesh = cmds.polyCube(name="prep_order")[0]
        seen = {}

        class _Order(MockOperation):
            def prepare_operation(inner_self, objects):
                seen["captured_at_prepare"] = list(preview.session._captured_objects)

        op = _Order()
        preview = self._preview(op)
        cmds.select(mesh)
        preview.enable()

        self.assertEqual(
            seen["captured_at_prepare"], [], "capture ran before prepare_operation"
        )
        self.assertTrue(preview.session._captured_objects, "capture never ran")


if __name__ == "__main__":
    unittest.main()
