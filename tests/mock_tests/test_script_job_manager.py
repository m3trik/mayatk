# !/usr/bin/python
# coding=utf-8
"""Tests for ScriptJobManager — centralized Maya scriptJob dispatcher.

Covers:
- subscribe / unsubscribe / unsubscribe_all lifecycle
- One job per event (multiplexing)
- Ephemeral subscription pruning on scene-change events
- suppress / resume
- connect_cleanup (widget destroy → unsubscribe_all)
- teardown clears everything
- Singleton reset
- Dispatch error isolation
"""

import sys
import unittest
from unittest.mock import MagicMock, patch

# The conftest beside this file injects mock_cmds into sys.modules["maya.cmds"]
# -- pytest and run_tests.py's driver both load it. Run bare (plain unittest),
# no conftest loads: take whatever is there so the import succeeds and the
# skipUnless guards below take effect.
mock_cmds = sys.modules.get("maya.cmds")

from mayatk.core_utils.script_job_manager import ScriptJobManager

# Detect whether maya.cmds is mocked (the conftest loaded) or real (it did not).
# When real, this entire suite is incompatible — skip cleanly.
_CMDS_IS_MOCKED = isinstance(mock_cmds, MagicMock)


@unittest.skipUnless(
    _CMDS_IS_MOCKED, "Mock-based test — run via pytest or run_tests.py --mocks"
)
class ScriptJobManagerTestCase(unittest.TestCase):
    """Base that resets the singleton before each test."""

    def setUp(self):
        mock_cmds.reset_mock()
        mock_cmds.scriptJob.return_value = 999
        mock_cmds.scriptJob.side_effect = lambda **kw: 999 if "event" in kw else True
        ScriptJobManager.reset()
        self.mgr = ScriptJobManager.instance()

    def tearDown(self):
        ScriptJobManager.reset()


class TestSingleton(ScriptJobManagerTestCase):
    """Singleton access and reset."""

    def test_instance_returns_same_object(self):
        self.assertIs(ScriptJobManager.instance(), self.mgr)

    def test_reset_creates_new_instance(self):
        old = self.mgr
        ScriptJobManager.reset()
        new = ScriptJobManager.instance()
        self.assertIsNot(new, old)


class TestSubscribe(ScriptJobManagerTestCase):
    """subscribe / unsubscribe lifecycle."""

    def test_subscribe_returns_unique_tokens(self):
        t1 = self.mgr.subscribe("SceneOpened", lambda: None)
        t2 = self.mgr.subscribe("SceneOpened", lambda: None)
        self.assertNotEqual(t1, t2)

    def test_subscribe_creates_one_job_per_event(self):
        """Multiple subscribers to the same event share one scriptJob."""
        mock_cmds.scriptJob.reset_mock()
        self.mgr.subscribe("SelectionChanged", lambda: None)
        self.mgr.subscribe("SelectionChanged", lambda: None)

        # pm.scriptJob(event=[...]) should be called exactly once
        event_calls = [
            c for c in mock_cmds.scriptJob.call_args_list if "event" in c.kwargs
        ]
        self.assertEqual(len(event_calls), 1)

    def test_subscribe_different_events_create_separate_jobs(self):
        mock_cmds.scriptJob.reset_mock()
        self.mgr.subscribe("SceneOpened", lambda: None)
        self.mgr.subscribe("SelectionChanged", lambda: None)

        event_calls = [
            c for c in mock_cmds.scriptJob.call_args_list if "event" in c.kwargs
        ]
        self.assertEqual(len(event_calls), 2)

    def test_unsubscribe_removes_subscription(self):
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)
        self.mgr.unsubscribe(token)

        # Dispatch should not call the callback
        self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()

    def test_unsubscribe_unknown_token_is_noop(self):
        self.mgr.unsubscribe(99999)  # should not raise

    def test_unsubscribe_last_subscriber_kills_job(self):
        """When the last subscriber for an event is removed, the job is killed."""
        mock_cmds.scriptJob.reset_mock()
        mock_cmds.scriptJob.side_effect = lambda **kw: 42 if "event" in kw else True
        token = self.mgr.subscribe("SceneOpened", lambda: None)

        self.mgr.unsubscribe(token)

        # pm.scriptJob(kill=42, force=True) should have been called
        kill_calls = [
            c for c in mock_cmds.scriptJob.call_args_list if "kill" in c.kwargs
        ]
        self.assertEqual(len(kill_calls), 1, "Expected exactly one kill call")
        self.assertEqual(kill_calls[0].kwargs["kill"], 42)

    def test_unsubscribe_all_by_owner(self):
        owner = object()
        cb1 = MagicMock()
        cb2 = MagicMock()
        self.mgr.subscribe("SceneOpened", cb1, owner=owner)
        self.mgr.subscribe("SelectionChanged", cb2, owner=owner)

        self.mgr.unsubscribe_all(owner)

        self.mgr._dispatch("SceneOpened")
        self.mgr._dispatch("SelectionChanged")
        cb1.assert_not_called()
        cb2.assert_not_called()

    def test_jobs_created_protected(self):
        """Shared jobs use protected=True so a stray killAll can't silence SJM."""
        mock_cmds.scriptJob.reset_mock()
        self.mgr.subscribe("SceneOpened", lambda: None)

        event_calls = [
            c for c in mock_cmds.scriptJob.call_args_list if "event" in c.kwargs
        ]
        self.assertEqual(len(event_calls), 1)
        self.assertTrue(event_calls[0].kwargs.get("protected"))

    def test_subscribe_failure_leaves_no_orphan_bookkeeping(self):
        """If scriptJob creation raises, no subscription may be recorded."""
        mock_cmds.scriptJob.side_effect = RuntimeError("no runtime")
        with self.assertRaises(RuntimeError):
            self.mgr.subscribe("SceneOpened", lambda: None)

        self.assertEqual(len(self.mgr._subs), 0)
        self.assertEqual(len(self.mgr._events.get("SceneOpened", [])), 0)

    def test_unsubscribe_all_leaves_other_owners(self):
        owner_a = object()
        owner_b = object()
        cb_a = MagicMock()
        cb_b = MagicMock()
        self.mgr.subscribe("SceneOpened", cb_a, owner=owner_a)
        self.mgr.subscribe("SceneOpened", cb_b, owner=owner_b)

        self.mgr.unsubscribe_all(owner_a)

        self.mgr._dispatch("SceneOpened")
        cb_a.assert_not_called()
        cb_b.assert_called_once()


class TestDispatch(ScriptJobManagerTestCase):
    """Event dispatch and error isolation."""

    def test_dispatch_calls_all_subscribers(self):
        cb1 = MagicMock()
        cb2 = MagicMock()
        self.mgr.subscribe("SceneOpened", cb1)
        self.mgr.subscribe("SceneOpened", cb2)

        self.mgr._dispatch("SceneOpened")

        cb1.assert_called_once()
        cb2.assert_called_once()

    def test_dispatch_isolates_errors(self):
        """A failing callback must not prevent subsequent callbacks from firing."""
        cb_bad = MagicMock(side_effect=RuntimeError("boom"))
        cb_good = MagicMock()
        self.mgr.subscribe("SceneOpened", cb_bad)
        self.mgr.subscribe("SceneOpened", cb_good)

        self.mgr._dispatch("SceneOpened")

        cb_bad.assert_called_once()
        cb_good.assert_called_once()

    def test_dispatch_logs_listener_errors_at_warning(self):
        """Listener failures must be visible (warning + traceback), not debug-only."""
        self.mgr.subscribe("SceneOpened", MagicMock(side_effect=RuntimeError("boom")))

        with self.assertLogs(
            "mayatk.core_utils.script_job_manager", level="WARNING"
        ) as captured:
            self.mgr._dispatch("SceneOpened")
        self.assertTrue(any("boom" in line for line in captured.output))


class TestEphemeral(ScriptJobManagerTestCase):
    """Ephemeral subscriptions are pruned on scene-change events."""

    def test_ephemeral_pruned_on_scene_opened(self):
        cb = MagicMock()
        self.mgr.subscribe("SelectionChanged", cb, ephemeral=True)

        # Simulate a SceneOpened dispatch
        self.mgr._dispatch("SceneOpened")

        # The ephemeral sub should have been pruned
        cb.reset_mock()
        self.mgr._dispatch("SelectionChanged")
        cb.assert_not_called()

    def test_ephemeral_pruned_on_new_scene_opened(self):
        cb = MagicMock()
        self.mgr.subscribe("timeChanged", cb, ephemeral=True)

        self.mgr._dispatch("NewSceneOpened")

        cb.reset_mock()
        self.mgr._dispatch("timeChanged")
        cb.assert_not_called()

    def test_persistent_survives_scene_change(self):
        cb = MagicMock()
        self.mgr.subscribe("SceneOpened", cb, ephemeral=False)

        self.mgr._dispatch("SceneOpened")
        self.mgr._dispatch("SceneOpened")

        self.assertEqual(cb.call_count, 2)

    def test_ephemeral_fires_before_pruning(self):
        """Ephemerals subscribed to a scene-change event fire once then die."""
        cb = MagicMock()
        self.mgr.subscribe("SceneOpened", cb, ephemeral=True)

        self.mgr._dispatch("SceneOpened")
        self.assertEqual(cb.call_count, 1, "Should fire during the dispatch")

        cb.reset_mock()
        self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()


class TestSuppressResume(ScriptJobManagerTestCase):
    """suppress / resume silencing."""

    def test_suppressed_callback_not_called(self):
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)

        self.mgr.suppress(token)
        self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()

    def test_resumed_callback_called(self):
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)

        self.mgr.suppress(token)
        self.mgr.resume(token)
        self.mgr._dispatch("SceneOpened")
        cb.assert_called_once()

    def test_suppress_unknown_token_does_not_leak(self):
        """Suppressing a bogus token must not grow internal state."""
        self.mgr.suppress(99999)
        self.assertEqual(len(self.mgr._suppressed), 0)

    def test_suppressed_context_manager_silences_and_restores(self):
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)

        with self.mgr.suppressed(token):
            self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()

        self.mgr._dispatch("SceneOpened")
        cb.assert_called_once()

    def test_suppressed_context_manager_restores_on_error(self):
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)

        with self.assertRaises(RuntimeError):
            with self.mgr.suppressed(token):
                raise RuntimeError("boom")

        self.mgr._dispatch("SceneOpened")
        cb.assert_called_once()

    def test_suppressed_context_manager_preserves_prior_suppression(self):
        """A token already suppressed on entry stays suppressed on exit."""
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)
        self.mgr.suppress(token)

        with self.mgr.suppressed(token):
            pass

        self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()

    def test_suppressed_context_manager_defers_resume_in_gui(self):
        """In a GUI session, resume rides evalDeferred(lowestPriority) so the
        queued idle-time dispatch of an event raised inside the block is
        swallowed (scriptJobs only run at idle — live-Maya-probed)."""
        mock_cmds.about.side_effect = lambda **kw: False  # interactive session
        deferred = []
        mock_cmds.evalDeferred.side_effect = lambda fn, **kw: deferred.append(fn)
        self.addCleanup(setattr, mock_cmds.about, "side_effect", None)
        self.addCleanup(setattr, mock_cmds.evalDeferred, "side_effect", None)

        cb = MagicMock()
        token = self.mgr.subscribe("SelectionChanged", cb)
        with self.mgr.suppressed(token):
            pass

        # Still suppressed after exit — the queued dispatch must be swallowed
        self.mgr._dispatch("SelectionChanged")
        cb.assert_not_called()

        for fn in deferred:  # Maya reaches idle → deferred resume runs
            fn()
        self.mgr._dispatch("SelectionChanged")
        cb.assert_called_once()

    def test_back_to_back_suppressed_blocks_survive_pending_resume(self):
        """A deferred resume from a prior block must not un-silence a
        currently-open block on the same token (counted suppression)."""
        mock_cmds.about.side_effect = lambda **kw: False  # interactive session
        deferred = []
        mock_cmds.evalDeferred.side_effect = lambda fn, **kw: deferred.append(fn)
        self.addCleanup(setattr, mock_cmds.about, "side_effect", None)
        self.addCleanup(setattr, mock_cmds.evalDeferred, "side_effect", None)

        cb = MagicMock()
        token = self.mgr.subscribe("SelectionChanged", cb)
        with self.mgr.suppressed(token):
            pass
        with self.mgr.suppressed(token):
            deferred.pop(0)()  # block 1's deferred resume fires mid-block 2
            self.mgr._dispatch("SelectionChanged")
        cb.assert_not_called()

        for fn in deferred:
            fn()
        self.mgr._dispatch("SelectionChanged")
        cb.assert_called_once()

    def test_suppressed_context_manager_ignores_none_tokens(self):
        """None tokens (unsubscribed watchers) are skipped, not an error."""
        cb = MagicMock()
        token = self.mgr.subscribe("SceneOpened", cb)

        with self.mgr.suppressed(None, token):
            self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()


class TestConnectCleanup(ScriptJobManagerTestCase):
    """connect_cleanup ties widget destruction to unsubscribe_all."""

    def test_widget_destroyed_unsubscribes_owner(self):
        owner = object()
        cb = MagicMock()
        self.mgr.subscribe("SceneOpened", cb, owner=owner)

        widget = MagicMock()
        self.mgr.connect_cleanup(widget, owner)

        # Simulate Qt widget destruction — grab the connected slot
        widget.destroyed.connect.assert_called_once()
        destroy_slot = widget.destroyed.connect.call_args[0][0]
        destroy_slot()

        # Callback should no longer fire
        self.mgr._dispatch("SceneOpened")
        cb.assert_not_called()

    def test_connect_cleanup_idempotent(self):
        """Calling connect_cleanup twice for same widget/owner pair is a no-op."""
        widget = MagicMock()
        owner = object()
        self.mgr.connect_cleanup(widget, owner)
        self.mgr.connect_cleanup(widget, owner)

        widget.destroyed.connect.assert_called_once()

    def test_connect_cleanup_second_owner_same_widget(self):
        """Two owners sharing one widget must BOTH be cleaned up on destroy."""
        owner_a, owner_b = object(), object()
        cb_a, cb_b = MagicMock(), MagicMock()
        self.mgr.subscribe("SceneOpened", cb_a, owner=owner_a)
        self.mgr.subscribe("SceneOpened", cb_b, owner=owner_b)

        widget = MagicMock()
        self.mgr.connect_cleanup(widget, owner_a)
        self.mgr.connect_cleanup(widget, owner_b)

        self.assertEqual(widget.destroyed.connect.call_count, 2)
        for call in widget.destroyed.connect.call_args_list:
            call[0][0]()  # simulate Qt destroy firing each connected slot

        self.mgr._dispatch("SceneOpened")
        cb_a.assert_not_called()
        cb_b.assert_not_called()


class TestTeardown(ScriptJobManagerTestCase):
    """teardown kills all jobs and clears state."""

    def test_teardown_clears_subscriptions(self):
        cb = MagicMock()
        self.mgr.subscribe("SceneOpened", cb)
        self.mgr.subscribe("SelectionChanged", cb)

        self.mgr.teardown()

        self.assertEqual(len(self.mgr._subs), 0)
        self.assertEqual(len(self.mgr._events), 0)
        self.assertEqual(len(self.mgr._jobs), 0)

    def test_teardown_clears_suppressed(self):
        """Suppressed entries must not leak after teardown."""
        token = self.mgr.subscribe("SceneOpened", lambda: None)
        self.mgr.suppress(token)
        self.assertTrue(len(self.mgr._suppressed) > 0)

        self.mgr.teardown()

        self.assertEqual(len(self.mgr._suppressed), 0)

    def test_teardown_kills_jobs(self):
        mock_cmds.scriptJob.reset_mock()
        mock_cmds.scriptJob.side_effect = lambda **kw: 42 if "event" in kw else True
        self.mgr.subscribe("SceneOpened", lambda: None)

        self.mgr.teardown()

        kill_calls = [
            c for c in mock_cmds.scriptJob.call_args_list if "kill" in c.kwargs
        ]
        self.assertEqual(len(kill_calls), 1, "Expected exactly one kill call")
        self.assertEqual(kill_calls[0].kwargs["kill"], 42)


# ===========================================================================
# Adoption tests — MayaScenePersistence
# ===========================================================================


class TestMayaScenePersistence(ScriptJobManagerTestCase):
    """MayaScenePersistence delegates scene lifecycle to ScriptJobManager."""

    def _make_persistence(self):
        from mayatk.anim_utils.shots._shots import MayaScenePersistence

        return MayaScenePersistence()

    def test_install_subscribes_three_events(self):
        """__init__ subscribes SceneOpened, NewSceneOpened, timeUnitChanged."""
        persistence = self._make_persistence()
        events = [s.event for s in self.mgr._subs.values() if s.owner is persistence]
        self.assertIn("SceneOpened", events)
        self.assertIn("NewSceneOpened", events)
        self.assertIn("timeUnitChanged", events)
        self.assertEqual(len(events), 3)

    def test_install_is_idempotent(self):
        """Calling _install_scene_jobs twice must not duplicate subscriptions."""
        persistence = self._make_persistence()
        persistence._install_scene_jobs()
        events = [s.event for s in self.mgr._subs.values() if s.owner is persistence]
        self.assertEqual(len(events), 3)

    def test_remove_callbacks_clears_subscriptions(self):
        """remove_callbacks must unsubscribe all and reset the flag."""
        persistence = self._make_persistence()
        persistence.remove_callbacks()
        events = [s.event for s in self.mgr._subs.values() if s.owner is persistence]
        self.assertEqual(len(events), 0)
        self.assertFalse(persistence._scene_subs_installed)

    def test_remove_callbacks_clears_om_callback(self):
        """remove_callbacks must also clear the OM kBeforeSave callback."""
        persistence = self._make_persistence()
        self.assertIsNotNone(persistence._before_save_cb_id)
        persistence.remove_callbacks()
        self.assertIsNone(persistence._before_save_cb_id)


# ===========================================================================
# Adoption tests — ChannelBox
# ===========================================================================


class TestChannelBoxSJM(ScriptJobManagerTestCase):
    """ChannelBox.watch_selection delegates to ScriptJobManager."""

    def setUp(self):
        super().setUp()
        from mayatk.ui_utils.channel_box import ChannelBox

        self.ChannelBox = ChannelBox
        # Reset classvar state between tests
        ChannelBox._selection_token = None
        ChannelBox._selection_watchers = []

    def tearDown(self):
        self.ChannelBox._selection_token = None
        self.ChannelBox._selection_watchers = []
        super().tearDown()

    def test_watch_subscribes_via_sjm(self):
        """watch_selection should create an SJM subscription."""
        token = self.ChannelBox.watch_selection(lambda attrs: None)
        self.assertIsNotNone(token)
        subs = [s for s in self.mgr._subs.values() if s.owner is self.ChannelBox]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0].event, "SelectionChanged")

    def test_watch_idempotent(self):
        """Multiple watch_selection calls share one subscription."""
        self.ChannelBox.watch_selection(lambda attrs: None)
        self.ChannelBox.watch_selection(lambda attrs: None)
        subs = [s for s in self.mgr._subs.values() if s.owner is self.ChannelBox]
        self.assertEqual(len(subs), 1)

    def test_unwatch_last_removes_subscription(self):
        """Removing all watchers unsubscribes from SJM."""

        def cb(attrs):
            return None

        self.ChannelBox.watch_selection(cb)
        self.ChannelBox.unwatch_selection(cb)
        subs = [s for s in self.mgr._subs.values() if s.owner is self.ChannelBox]
        self.assertEqual(len(subs), 0)
        self.assertIsNone(self.ChannelBox._selection_token)

    def test_unwatch_none_removes_all(self):
        """unwatch_selection(None) clears all watchers and unsubscribes."""
        self.ChannelBox.watch_selection(lambda attrs: None)
        self.ChannelBox.watch_selection(lambda attrs: None)
        self.ChannelBox.unwatch_selection(None)
        self.assertEqual(len(self.ChannelBox._selection_watchers), 0)
        self.assertIsNone(self.ChannelBox._selection_token)
        subs = [s for s in self.mgr._subs.values() if s.owner is self.ChannelBox]
        self.assertEqual(len(subs), 0)


# ===========================================================================
# OpenMaya callbacks during a file read
# ===========================================================================


class TestViewEvents(ScriptJobManagerTestCase):
    """``ViewportRedrawn``: Maya has no event for what a viewport shows (an
    isolate and a set ``.visibility`` fire none), so each viewport's own redraw
    is the event. Added: 2026-12-22"""

    def setUp(self):
        super().setUp()
        from mayatk.core_utils import script_job_manager as sjm

        self.hooks = {}  # hook id -> (panel, callback)
        self.panels = ["modelPanel1", "modelPanel4"]
        ids = iter(range(100, 200))

        def add(panel, callback):
            hook = next(ids)
            self.hooks[hook] = (panel, callback)
            return hook

        ui, api = MagicMock(), MagicMock()
        ui.MUiMessage.add3dViewPostRenderMsgCallback = add
        api.MMessage.removeCallback = self.hooks.pop
        mock_cmds.getPanel.side_effect = lambda **kw: list(self.panels)
        self.addCleanup(setattr, mock_cmds.getPanel, "side_effect", None)
        for name, value in (("omui2", ui), ("om2", api), ("MFileIO", None)):
            patcher = patch.object(sjm, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _redraw(self, panel):
        for hooked, callback in list(self.hooks.values()):
            if hooked == panel:
                callback(panel, None)

    def _hooked(self):
        return sorted(panel for panel, _callback in self.hooks.values())

    def test_a_redraw_of_any_viewport_dispatches(self):
        seen = MagicMock()
        self.mgr.subscribe("ViewportRedrawn", seen)
        self._redraw("modelPanel1")
        self._redraw("modelPanel4")
        self.assertEqual(seen.call_count, 2)
        events = [c.kwargs["event"][0] for c in mock_cmds.scriptJob.call_args_list
                  if "event" in c.kwargs]
        self.assertNotIn("ViewportRedrawn", events, "no such scriptJob event")

    def test_one_hook_a_viewport_whoever_listens(self):
        first = self.mgr.subscribe("ViewportRedrawn", MagicMock())
        second = self.mgr.subscribe("ViewportRedrawn", MagicMock())
        self.assertEqual(self._hooked(), self.panels)
        self.mgr.unsubscribe(first)
        self.assertEqual(self._hooked(), self.panels)
        self.mgr.unsubscribe(second)
        self.assertEqual(self.hooks, {}, "nobody listens: no call per frame")
        self.assertEqual(self.mgr._jobs, {})

    def test_a_viewport_torn_off_later_is_hooked_as_it_takes_the_focus(self):
        seen = MagicMock()
        self.mgr.subscribe("ViewportRedrawn", seen)
        self.panels.append("modelPanel5")
        self.mgr._dispatch("ModelPanelSetFocus")
        self.assertEqual(self._hooked(), self.panels, "each once")
        self._redraw("modelPanel5")
        seen.assert_called_once()

    def test_teardown_removes_the_hooks(self):
        self.mgr.subscribe("ViewportRedrawn", MagicMock())
        self.mgr.teardown()
        self.assertEqual(self.hooks, {})

    def test_the_view_events_are_each_subscribable(self):
        self.assertIn("ViewportRedrawn", ScriptJobManager.VIEW_EVENTS)
        seen = MagicMock()
        for event in ScriptJobManager.VIEW_EVENTS:
            self.mgr.subscribe(event, seen, owner=self)
            self.mgr._dispatch(event)
        self.assertEqual(seen.call_count, len(ScriptJobManager.VIEW_EVENTS))
        self.mgr.unsubscribe_all(self)
        self.assertEqual((self.hooks, self.mgr._jobs), ({}, {}))


class TestOMCallbackFileRead(ScriptJobManagerTestCase):
    """An OM callback never runs while Maya reads a file: Maya's Secure Python
    Import hook vets every ``import`` statement executed during a load, so a
    handler's function-level import raised its Untrusted Module prompt."""

    def _register(self, *args):
        register_fn = MagicMock(return_value=7)
        self.mgr.add_om_callback(register_fn, *args, owner=self)
        return register_fn.call_args.args

    def test_callback_skipped_while_reading_file(self):
        from mayatk.core_utils import script_job_manager as sjm

        handler = MagicMock()
        (guarded,) = self._register(handler)
        with patch.object(sjm, "MFileIO", create=True) as file_io:
            file_io.isReadingFile.return_value = True
            guarded("msg", "plug")
            handler.assert_not_called()
            file_io.isReadingFile.return_value = False
            guarded("msg", "plug")
        handler.assert_called_once_with("msg", "plug")

    def test_non_callable_args_pass_through(self):
        node = object()
        handler = MagicMock()
        passed_node, guarded = self._register(node, handler)
        self.assertIs(passed_node, node)
        self.assertTrue(callable(guarded))


if __name__ == "__main__":
    unittest.main(verbosity=2)
