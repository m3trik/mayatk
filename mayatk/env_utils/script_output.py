# !/usr/bin/python
# coding=utf-8
from typing import Optional

from qtpy import QtWidgets, QtGui, QtCore
from shiboken6 import wrapInstance

try:
    import maya.cmds as cmds
    import maya.mel as mel
    from maya.OpenMayaUI import MQtUtil
    from maya.app.general.mayaMixin import MayaQWidgetDockableMixin
except Exception:
    cmds = mel = MQtUtil = None

    class MayaQWidgetDockableMixin:
        """Outside Maya: a stand-in base, so the module (and ``mtk.ScriptConsole``)
        resolves for the registry, docs tooling and mock tests. The console
        itself mirrors Maya's Script Editor and only runs inside Maya."""


from uitk import ScriptOutput


class _TextMirror(QtCore.QObject):
    """Shows a text widget's text in another one, following what is written.

    A copy takes the whole text, so it waits :attr:`INTERVAL_MS` for more: lines
    written in one go are one copy, and text that keeps coming is still shown as
    it comes.
    """

    INTERVAL_MS = 50

    def __init__(self, source: QtWidgets.QPlainTextEdit, target: QtWidgets.QPlainTextEdit):
        super().__init__(target)
        self._source, self._target = source, target
        self._timer = QtCore.QTimer(self, singleShot=True, interval=self.INTERVAL_MS)
        self._timer.timeout.connect(self._copy)
        self._copy()
        source.textChanged.connect(self._written)

    def _written(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def _copy(self) -> None:
        try:
            text = self._source.toPlainText()
        except RuntimeError:  # the Script Editor was closed since
            return
        self._target.setPlainText(text)
        self._target.moveCursor(QtGui.QTextCursor.End)


class ScriptConsole(MayaQWidgetDockableMixin, QtWidgets.QDialog):
    """Dockable window that live-mirrors Maya's Script Editor output,
    with syntax highlighting, minimal padding, and an Echo All Commands toggle.
    Usage: ScriptConsole.show_console()
    """

    WORKSPACE_CONTROL_NAME = "ScriptConsoleWorkspaceControl"
    #: The Script Editor's own output field, as Maya names it.
    REPORTER = "cmdScrollFieldReporter1"
    _instance: Optional["ScriptConsole"] = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ScriptConsole")
        self.setWindowTitle("Script Output")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # The read-only, syntax-highlighted view now lives in uitk (shared with
        # blendertk / standalone). Maya-specific behavior is injected: Clear also
        # empties Maya's reporter, and the context menu gains the Echo toggle.
        # Hover-to-focus (so Ctrl+C / Ctrl+A reach the console without clicking in
        # first) is the widget's own `focus_on_hover`, default on — it used to be a
        # hand-rolled `enterEvent` on this dialog; the widget owning it means the
        # Blender console gets the same behavior from the same code.
        self.output = ScriptOutput(
            clear_callback=self._clear_reporter,
            context_menu_hook=self._echo_menu_hook,
        )
        layout.addWidget(self.output)
        self.resize(800, 300)
        self._mirror_script_editor_output()

    def _clear_reporter(self):
        """Context-menu **Clear**: empty the mirror widget AND Maya's reporter."""
        self.output.clear()
        try:
            if not cmds.control(self.REPORTER, exists=True):
                mel.eval("ScriptEditor;")
            cmds.cmdScrollFieldReporter(self.REPORTER, edit=True, clear=True)
        except RuntimeError as error:
            print(f"Failed to clear Maya Script Editor: {error}")

    def _echo_menu_hook(self, menu: QtWidgets.QMenu):
        """Append Maya's 'Echo All Commands' toggle to the shared context menu."""
        menu.addSeparator()
        # Ensure the Script Editor exists so commandEcho has a target.
        ws_name = "scriptEditorPanel1Window"
        if not cmds.workspaceControl(ws_name, exists=True):
            mel.eval("ScriptEditor;")
            cmds.workspaceControl(ws_name, edit=True, visible=True)

        try:
            echo_all = bool(mel.eval("commandEcho -query -state"))
        except Exception:
            echo_all = False

        echo_action = menu.addAction("Echo All Commands")
        echo_action.setCheckable(True)
        echo_action.setChecked(echo_all)

        def on_toggled(checked):
            try:
                mel.eval(
                    "commandEcho -state on" if checked else "commandEcho -state off"
                )
                print(f"Echo All Commands: {'ON' if checked else 'OFF'}")
                actual_state = bool(mel.eval("commandEcho -query -state"))
                if actual_state != checked:
                    print(
                        f"Warning: Echo All Commands may not have updated correctly. "
                        f"Current state: {'ON' if actual_state else 'OFF'}"
                    )
                    echo_action.blockSignals(True)
                    echo_action.setChecked(actual_state)
                    echo_action.blockSignals(False)
            except Exception as e:
                print(f"Failed to toggle Echo All Commands: {e}")
                echo_action.blockSignals(True)
                echo_action.setChecked(not checked)
                echo_action.blockSignals(False)

        echo_action.toggled.connect(on_toggled)

    @classmethod
    def _get_script_editor_output_widget(cls) -> Optional[QtWidgets.QPlainTextEdit]:
        ptr = MQtUtil.findControl(cls.REPORTER)
        if ptr:
            return wrapInstance(int(ptr), QtWidgets.QPlainTextEdit)
        panel_ptr = MQtUtil.findControl("scriptEditorPanel1Window")
        if not panel_ptr:
            return None
        panel = wrapInstance(int(panel_ptr), QtWidgets.QWidget)
        for widget in panel.findChildren(QtWidgets.QPlainTextEdit):
            if widget.objectName() == cls.REPORTER:
                return widget
        return None

    @staticmethod
    def _ensure_script_editor_initialized() -> bool:
        ws_name = "scriptEditorPanel1Window"
        was_open = cmds.workspaceControl(ws_name, exists=True)
        if not was_open or not cmds.workspaceControl(ws_name, query=True, visible=True):
            mel.eval("ScriptEditor;")
            cmds.workspaceControl(ws_name, edit=True, visible=True)
        return was_open

    @staticmethod
    def _hide_script_editor() -> None:
        ws_name = "scriptEditorPanel1Window"
        try:
            cmds.workspaceControl(ws_name, edit=True, visible=False)
        except Exception:
            pass

    def _mirror_script_editor_output(self):
        # Ensure Script Editor is initialized
        was_open = self._ensure_script_editor_initialized()
        script_output = self._get_script_editor_output_widget()
        if not script_output:
            self.output.setPlainText("Could not find Script Editor output widget.")
            return

        # Disconnect all previous connections to avoid duplicates/crashes
        try:
            script_output.textChanged.disconnect()
        except Exception:
            pass

        self._mirror = _TextMirror(script_output, self.output)
        # Optionally close the Script Editor if we opened it
        if not was_open:
            self._hide_script_editor()

    @classmethod
    def _build_ui_script(cls) -> str:
        """Self-contained string Maya stores in the workspace prefs file
        and re-runs on next session to restore this panel."""
        return (
            "from mayatk.env_utils.script_output import ScriptConsole\n"
            "ScriptConsole.show_console(restore=True)"
        )

    # NOTE — deliberately NO ``show`` / ``hide`` / ``close`` classmethod here.
    # ``ScriptConsole`` is a ``MayaQWidgetDockableMixin`` QWidget, and the mixin's
    # ``setVisible()`` calls ``self.show()`` INTERNALLY (maya .../mayaMixin.py); the
    # virtual ``setVisible`` is invoked by C++ (e.g. via ``addWidgetToMayaLayout``
    # during a ``uiScript`` restore) and dispatched back to Python by shiboken. A
    # classmethod named ``show`` shadows the mixin's instance ``show``, so ``self.show()``
    # then re-enters ``show_console`` instead of running the real ``QWidget.setVisible``
    # — the widget's own visibility path is silently replaced by a workspace-control
    # facade. The procedural entry points are the collision-free ``show_console`` and
    # ``toggle`` (``toggle`` is not a QWidget method, so it is safe as a classmethod).
    #: The layout a bare :meth:`toggle` creates the console in: docked above the
    #: Time Slider, tabbed on the right, 50 px tall (the editors panel's Script
    #: Output button, which calls it bare in both hosts, as blendertk's twin).
    TOGGLE_DEFAULTS = {"dock": ("TimeSlider", "top"), "tab_position": "right", "height": 50}

    @classmethod
    def toggle(cls, *args, **kwargs):
        """Toggle the Script Output panel.

        - If the workspace control is already visible, hide it.
        - If it exists but is hidden, show it.
        - Otherwise create it (forwarding any *args / **kwargs to :meth:`show_console`).
        """
        ws = cls.WORKSPACE_CONTROL_NAME
        if cmds.workspaceControl(ws, exists=True):
            visible = cmds.workspaceControl(ws, query=True, visible=True)
            cmds.workspaceControl(ws, edit=True, visible=not visible)
            return
        if not args:  # keywords given override the defaults one by one
            kwargs = {**cls.TOGGLE_DEFAULTS, **kwargs}
        return cls.show_console(*args, **kwargs)

    @classmethod
    def show_console(
        cls,
        dock=None,
        width: int = None,
        height: int = None,
        tab_position: str = None,
        restore: bool = False,
    ):
        """Show the Script Output console.

        Persistence model:
            On first creation we register a ``uiScript`` with the workspace
            control. Maya stores this in its workspace prefs file and re-runs
            it on next launch to restore the panel — including its docked
            location and user-adjusted size — without ``userSetup.py`` having
            to recreate it. ``dock``/``width``/``height``/``tab_position``
            therefore apply only on the **first** creation; later sessions
            inherit the user's saved layout.

        Parameters:
            dock: Initial dock target (only used on first creation).
            width: Initial width in pixels (first creation only).
            height: Initial height in pixels (first creation only).
            tab_position: One of ``'top' | 'left' | 'right'``.
            restore: Internal — set True when invoked by Maya's uiScript
                during workspace restoration.
        """
        ws_name = cls.WORKSPACE_CONTROL_NAME

        # ---- restoration path (called by Maya via uiScript) -------------
        if restore:
            restored_control = MQtUtil.findControl(ws_name)
            if not restored_control:
                print(
                    f"[ScriptConsole] No workspace control found for restore: {ws_name}"
                )
                return
            cls._instance = cls()
            mixin_ptr = MQtUtil.findControl(cls._instance.objectName())
            if mixin_ptr:
                MQtUtil.addWidgetToMayaLayout(int(mixin_ptr), int(restored_control))
            return cls._instance

        # ---- already exists (Maya kept it from prior session) ----------
        if cmds.workspaceControl(ws_name, exists=True):
            cmds.workspaceControl(ws_name, edit=True, restore=True, visible=True)
            return cls._instance

        # ---- first-time creation ---------------------------------------
        if cls._instance:
            try:
                cls._instance.close()
                cls._instance.deleteLater()
            except Exception:
                pass

        cls._instance = cls()
        # Call the dockable-mixin ``show`` EXPLICITLY (rather than
        # ``cls._instance.show(...)``) so this creation path stays correct even if a
        # ``show`` override is ever re-added to the class — see the class-level NOTE
        # above on why ``show`` must never be shadowed on a dockable-mixin QWidget.
        MayaQWidgetDockableMixin.show(
            cls._instance,
            dockable=True,
            workspaceControlName=ws_name,
            uiScript=cls._build_ui_script(),
            retain=False,
        )

        # MayaQWidgetDockableMixin.show() does not always propagate uiScript
        # to the underlying workspaceControl. Set it explicitly so Maya can
        # persist this panel across sessions.
        if cmds.workspaceControl(ws_name, exists=True):
            try:
                cmds.workspaceControl(
                    ws_name, edit=True, uiScript=cls._build_ui_script()
                )
            except Exception as e:
                print(f"[ScriptConsole] Could not set uiScript: {e}")

        def force_dock_and_resize():
            if not cmds.workspaceControl(ws_name, exists=True):
                return
            try:
                if width is not None:
                    cmds.workspaceControl(ws_name, edit=True, resizeWidth=width)
                if height is not None:
                    cmds.workspaceControl(ws_name, edit=True, resizeHeight=height)

                if dock:
                    if isinstance(dock, str):
                        cmds.workspaceControl(
                            ws_name,
                            edit=True,
                            dockToMainWindow=(dock.lower(), False),
                        )
                    elif isinstance(dock, (tuple, list)) and len(dock) == 2:
                        cmds.workspaceControl(
                            ws_name,
                            edit=True,
                            dockToControl=(dock[0], dock[1].lower()),
                        )
                    else:
                        print(f"Invalid dock parameter: {dock}")

                if tab_position:
                    tab_dir = {"top": "north", "left": "west", "right": "east"}.get(
                        tab_position.lower()
                    )
                    if tab_dir:
                        cmds.workspaceControl(
                            ws_name, edit=True, tabPosition=(tab_dir, -1)
                        )
                    else:
                        print(
                            f"Invalid tab_position: {tab_position}. Must be 'top', 'left', or 'right'."
                        )

                if height is not None:
                    cmds.workspaceControl(ws_name, edit=True, resizeHeight=height)

            except Exception as e:
                print(f"Docking, resizing, or tab direction failed: {e}")

        QtCore.QTimer.singleShot(200, force_dock_and_resize)
        return cls._instance


# -----------------------------------------------------------------------------


# The procedural entry points are ``ScriptConsole.show_console()`` and
# ``ScriptConsole.toggle()`` (classmethods on the class above). No module-level
# functions, and deliberately no ``show`` classmethod — see the class-level NOTE.

# Usage: Call this in Maya's script editor or shelf button to show the window
if __name__ == "__main__":
    ScriptConsole.show_console()


# -----------------------------------------------------------------------------
# Notes
# -----------------------------------------------------------------------------
