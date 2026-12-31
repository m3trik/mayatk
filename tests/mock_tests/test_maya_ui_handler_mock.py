# !/usr/bin/python
# coding=utf-8
"""Unit tests for MayaUiHandler bootstrap and caching behavior (mocked Maya).

Runs under plain pytest with this dir's conftest (mocked ``maya.cmds``) — no
Maya or Qt event loop needed; everything is exercised through stubs in the
established ``__new__`` + hand-set-attrs pattern.

Covers three hazards in the shelf-bootstrap / native-menu path:

* ``instance()`` (no-arg): ``SingletonMixin._instances`` is shared across all
  subclasses and never pruned, so it can hold handlers from torn-down
  sessions. The no-arg call must skip handlers whose switchboard's C++
  object is dead (and prune them), preferring the newest live handler —
  otherwise a stale handler shadows the live one and every call on it hits
  RuntimeError on deleted Qt objects.
* ``get(name, reload=True)`` for a native-menu key must map ``reload`` onto
  ``_load_maya_ui(overwrite=...)`` — the base ``get`` honors ``reload``; the
  menu branch silently dropped it.
* ``_load_maya_ui``: ``sb.add_ui`` registers the wrapper into ``loaded_ui``
  immediately; a failure in the post-registration steps (flags / header /
  styles) must evict the half-built UI from ``loaded_ui`` AND the native-menus
  cache instead of leaving it to be returned by ``peek`` forever after.
"""

import unittest
from unittest.mock import MagicMock, patch

from conftest import mock_cmds  # noqa: F401 - installs the maya mocks

from mayatk.ui_utils.maya_ui_handler import MayaUiHandler


class _FakeSB:
    """Stand-in for Switchboard's liveness-probe contract.

    Mirrors ``Switchboard._widget_is_alive`` (uitk/switchboard/widgets.py):
    probe ``objectName()``, treat RuntimeError/AttributeError as dead.
    """

    def __init__(self, alive=True):
        self._alive_flag = alive

    def objectName(self):
        if not self._alive_flag:
            raise RuntimeError("Internal C++ object (Switchboard) already deleted.")
        return "switchboard"

    @staticmethod
    def _widget_is_alive(instance):
        try:
            instance.objectName()
            return True
        except (RuntimeError, AttributeError):
            return False


class _InstancesSandbox(unittest.TestCase):
    """Snapshot/restore the shared SingletonMixin registry around each test."""

    def setUp(self):
        self._saved = dict(MayaUiHandler._instances)
        MayaUiHandler._instances.clear()

    def tearDown(self):
        MayaUiHandler._instances.clear()
        MayaUiHandler._instances.update(self._saved)

    def fabricate(self, alive=True):
        # object.__new__ bypasses SingletonMixin.__new__ — a plain
        # MayaUiHandler.__new__ would return the cached singleton, making
        # every fabricated handler the same object.
        handler = object.__new__(MayaUiHandler)
        handler.sb = _FakeSB(alive=alive)
        MayaUiHandler._instances[("test-key", id(handler))] = handler
        return handler


class TestShelfBootstrapOwnsItsSwitchboard(_InstancesSandbox):
    """A handler that builds its own switchboard (the shelf path) must be that
    switchboard's ``"ui"`` handler. A bare ``Switchboard()`` auto-registers a
    plain ``UiHandler`` there instead, so the UI Browser opened from the shelf
    launched every row -- and rendered every *Copy launch code* -- through the
    generic base rather than ``MayaUiHandler``."""

    def test_self_built_switchboard_registers_this_handler_as_ui(self):
        import uitk
        from uitk.handlers.ui_handler import UiHandler

        built = {}

        class _RecordingSwitchboard:
            def __init__(self, **kwargs):
                built.update(kwargs)

        def _bare_init(self, switchboard=None, **_kwargs):
            self.sb = switchboard

        # The post-init wiring installs process-wide sinks: stubbed.
        inert = staticmethod(lambda *a, **k: False)
        with (
            patch.object(uitk, "Switchboard", _RecordingSwitchboard),
            patch.object(UiHandler, "__init__", _bare_init),
            patch.multiple(
                MayaUiHandler,
                _install_deprecation_sink=inert,
                _install_record_path_rebase=inert,
                _install_asset_content=inert,
                _install_shadow_preview=inert,
                _install_cancel_provider=inert,
            ),
        ):
            handler = MayaUiHandler()
        self.assertIs((built.get("handlers") or {}).get("ui"), handler)
        self.assertIsInstance(handler.sb, _RecordingSwitchboard)


class TestHostWindowDeclared(_InstancesSandbox):
    """uitk names no host, so an application-scoped shortcut prefers whatever
    main window the host DECLARES. Only tentacle's launcher declared Maya's, so
    mayatk's own panels -- the shelf path, no tentacle -- lost the always-up
    owner when uitk's hard-coded ``MayaWindow`` went away."""

    def test_the_handler_declares_mayas_main_window(self):
        import uitk
        from uitk.handlers.ui_handler import UiHandler
        from uitk.managers.shortcut_manager import ShortcutManager

        def _bare_init(self, switchboard=None, **_kwargs):
            self.sb = switchboard

        inert = staticmethod(lambda *a, **k: False)
        ShortcutManager.unregister_host_window("MayaWindow")
        try:
            with (
                patch.object(uitk, "Switchboard", lambda **kw: MagicMock()),
                patch.object(UiHandler, "__init__", _bare_init),
                patch.multiple(
                    MayaUiHandler,
                    _install_deprecation_sink=inert,
                    _install_record_path_rebase=inert,
                    _install_asset_content=inert,
                    _install_shadow_preview=inert,
                    _install_cancel_provider=inert,
                ),
            ):
                MayaUiHandler()
            self.assertIn("MayaWindow", ShortcutManager.host_window_names())
        finally:
            ShortcutManager.unregister_host_window("MayaWindow")

    def test_the_handler_names_its_preset_folder(self):
        """uitk's Preset Editor names no app either: the host labels its own."""
        import uitk
        from uitk import PresetEditor
        from uitk.handlers.ui_handler import UiHandler

        def _bare_init(self, switchboard=None, **_kwargs):
            self.sb = switchboard

        inert = staticmethod(lambda *a, **k: False)
        with (
            patch.dict(PresetEditor.APP_LABELS),
            patch.object(uitk, "Switchboard", lambda **kw: MagicMock()),
            patch.object(UiHandler, "__init__", _bare_init),
            patch.multiple(
                MayaUiHandler,
                _install_deprecation_sink=inert,
                _install_record_path_rebase=inert,
                _install_asset_content=inert,
                _install_shadow_preview=inert,
                _install_cancel_provider=inert,
            ),
        ):
            PresetEditor.APP_LABELS.pop("mayatk", None)
            MayaUiHandler()
            self.assertEqual(PresetEditor.APP_LABELS.get("mayatk"), "Maya")


class TestCancelProviderInstalled(unittest.TestCase):
    """Maya's cancel strategy is installed where every panel in Maya passes --
    the handler, tentacle's launcher and a shelf button alike -- not at
    ``import mayatk`` (imports have no side effects). Interactive Maya only, as
    the import-time install was. Added: 2026-10-29"""

    def setUp(self):
        from uitk import CancelManager

        saved = CancelManager._provider
        self.addCleanup(setattr, CancelManager, "_provider", saved)
        CancelManager.reset()

    def test_interactive_maya_gets_its_provider_once(self):
        import maya.cmds as cmds
        from uitk import CancelManager

        from mayatk.ui_utils.cancel_provider import MayaCancelProvider

        with patch.object(cmds, "about", return_value=False):
            self.assertTrue(MayaUiHandler._install_cancel_provider())
            self.assertIsInstance(CancelManager.provider(), MayaCancelProvider)
            first = CancelManager.provider()
            self.assertFalse(MayaUiHandler._install_cancel_provider())
            self.assertIs(CancelManager.provider(), first, "installed once")

    def test_constructing_the_handler_installs_it(self):
        """Building the handler is what installs it: the other installs inert,
        an interactive session, a fresh singleton slot."""
        import maya.cmds as cmds
        import uitk
        from uitk import CancelManager, PresetEditor, ShortcutManager
        from uitk.handlers.ui_handler import UiHandler

        from mayatk.ui_utils.cancel_provider import MayaCancelProvider

        def _bare_init(self, switchboard=None, **_kwargs):
            self.sb = switchboard

        if "MayaWindow" not in ShortcutManager.host_window_names():
            self.addCleanup(ShortcutManager.unregister_host_window, "MayaWindow")
        saved = dict(MayaUiHandler._instances)
        self.addCleanup(MayaUiHandler._instances.update, saved)
        self.addCleanup(MayaUiHandler._instances.clear)
        MayaUiHandler._instances.clear()
        inert = staticmethod(lambda *a, **k: False)
        with (
            patch.object(cmds, "about", return_value=False),
            patch.dict(PresetEditor.APP_LABELS),
            patch.object(uitk, "Switchboard", lambda **kw: MagicMock()),
            patch.object(UiHandler, "__init__", _bare_init),
            patch.multiple(
                MayaUiHandler,
                _install_deprecation_sink=inert,
                _install_record_path_rebase=inert,
                _install_asset_content=inert,
                _install_shadow_preview=inert,
            ),
        ):
            MayaUiHandler()
        self.assertIsInstance(CancelManager.provider(), MayaCancelProvider)

    def test_batch_maya_keeps_the_default(self):
        import maya.cmds as cmds
        from uitk import CancelManager

        from mayatk.ui_utils.cancel_provider import MayaCancelProvider

        with patch.object(cmds, "about", return_value=True):
            self.assertFalse(MayaUiHandler._install_cancel_provider())
        self.assertNotIsInstance(CancelManager.provider(), MayaCancelProvider)


class TestInstanceLiveness(_InstancesSandbox):
    def test_skips_dead_switchboard_handler(self):
        self.fabricate(alive=False)  # older, torn-down session
        live = self.fabricate(alive=True)
        self.assertIs(
            MayaUiHandler.instance(),
            live,
            "no-arg instance() must skip a handler whose sb is dead",
        )

    def test_prefers_newest_live_handler(self):
        self.fabricate(alive=True)  # older bootstrap handler
        newest = self.fabricate(alive=True)  # production handler created later
        self.assertIs(
            MayaUiHandler.instance(),
            newest,
            "no-arg instance() must prefer the most recently created live handler",
        )

    def test_prunes_dead_entries(self):
        dead = self.fabricate(alive=False)
        live = self.fabricate(alive=True)
        MayaUiHandler.instance()
        self.assertNotIn(
            dead,
            MayaUiHandler._instances.values(),
            "dead handlers must be pruned from the singleton registry",
        )
        self.assertIn(live, MayaUiHandler._instances.values())


class TestGetReloadPassthrough(unittest.TestCase):
    def test_reload_maps_to_overwrite_for_native_menu(self):
        handler = object.__new__(MayaUiHandler)
        with patch.object(handler, "_load_maya_ui", return_value=MagicMock()) as load:
            handler.get("edit", reload=True)
        load.assert_called_once_with(menu_key="edit", overwrite=True)

    def test_default_get_does_not_overwrite(self):
        handler = object.__new__(MayaUiHandler)
        with patch.object(handler, "_load_maya_ui", return_value=MagicMock()) as load:
            handler.get("edit")
        load.assert_called_once_with(menu_key="edit", overwrite=False)


class _FakeLoadedUi(dict):
    def peek(self, key):
        return self.get(key)


class TestLoadMayaUiEviction(unittest.TestCase):
    def _make_handler(self, fail_step="set_flags"):
        handler = object.__new__(MayaUiHandler)

        broken_ui = MagicMock(name="half_built_ui")
        getattr(broken_ui, fail_step).side_effect = RuntimeError("boom mid-wrap")

        sb = MagicMock(name="sb")
        sb.loaded_ui = _FakeLoadedUi()

        def add_ui(widget=None, name=None, **kwargs):
            sb.loaded_ui[name] = broken_ui
            return broken_ui

        sb.add_ui.side_effect = add_ui
        handler.sb = sb

        menu_widget = MagicMock(name="menu_widget")
        native = MagicMock(name="native_menus")
        native.get_menu.return_value = menu_widget
        native.menus = {"edit": menu_widget}
        handler._maya_native_menus = native

        return handler, sb, broken_ui, native

    def test_failure_after_add_ui_evicts_and_returns_none(self):
        handler, sb, broken_ui, native = self._make_handler()

        result = handler._load_maya_ui(menu_key="edit")

        self.assertIsNone(result, "a failed wrap must not hand back a half-built UI")
        self.assertNotIn(
            "edit",
            sb.loaded_ui,
            "the half-built UI must be evicted from loaded_ui (peek cache)",
        )
        self.assertNotIn(
            "edit",
            native.menus,
            "the native-menus cache must be evicted so the next call rebuilds",
        )
        broken_ui.deleteLater.assert_called_once()


class DefaultPersistence(unittest.TestCase):
    """Tool panels default to sticky (hide button, not pin) by uitk's panel tag.

    mayatk ships no panels and adds no rule: tentacle registers its tools under
    ``UiHandler.PANEL_TAG``, and a mayatk tag alone means nothing.

    Declared through ``UiHandler.default_persistence`` rather than by swapping
    ``header_buttons`` in ``apply_styles``: a hardcoded button set is a value a
    user override has no way to outrank, which is why the UI Browser's window-
    persistence setting had no effect on marking-menu panels.
    """

    def setUp(self):
        self.handler = object.__new__(MayaUiHandler)

    @staticmethod
    def _ui(*tags):
        ui = MagicMock()
        ui.has_tags = lambda t: bool(set(tags) & set(t))
        return ui

    def test_panel_tagged_ui_is_sticky(self):
        self.assertEqual(
            self.handler.default_persistence(self._ui(MayaUiHandler.PANEL_TAG)),
            MayaUiHandler.PERSISTENCE_STICKY,
        )

    def test_the_handler_adds_no_rule_of_its_own(self):
        self.assertNotIn("default_persistence", vars(MayaUiHandler))
        self.assertEqual(
            self.handler.default_persistence(self._ui("mayatk")),
            MayaUiHandler.PERSISTENCE_TRANSIENT,
        )

    def test_untagged_ui_keeps_the_base_default(self):
        # Native-menu wrappers ("maya_menu") are not tool panels.
        self.assertEqual(
            self.handler.default_persistence(self._ui("maya_menu")),
            MayaUiHandler.PERSISTENCE_TRANSIENT,
        )

    def test_ui_without_tag_support_does_not_raise(self):
        self.assertEqual(
            self.handler.default_persistence(object()),
            MayaUiHandler.PERSISTENCE_TRANSIENT,
        )

    def test_apply_styles_is_not_overridden(self):
        """The hardcoded ``header_buttons`` swap must stay gone — it would
        re-take precedence over the user's stored choice."""
        from uitk.handlers.ui_handler import UiHandler

        self.assertIs(MayaUiHandler.apply_styles, UiHandler.apply_styles)


if __name__ == "__main__":
    unittest.main()
