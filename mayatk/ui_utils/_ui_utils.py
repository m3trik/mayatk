# !/usr/bin/python
# coding=utf-8
from typing import Callable, Dict, Optional

try:  # guarded: the surface must import without Maya (registry, mock tests)
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    cmds = mel = None


class UiUtils:
    #: Friendly editor name -> the Maya runtime command that opens it. The
    #: registry behind :meth:`get_editor_types` / :meth:`open_editor` (mirror of
    #: blendertk's ``EDITOR_TYPES``, whose values are Blender area ``ui_type``s).
    _EDITOR_COMMANDS = {
        # General
        "Attribute Editor": "AttributeEditor",
        "Channel Box": "OpenChannelBox",
        "Layer Editor": "OpenLayerEditor",
        "Content Browser": "OpenContentBrowser",
        "Tool Settings": "ToolSettingsWindow",
        "Hypergraph: Hierarchy": "HypergraphHierarchyWindow",
        "Hypergraph: Connections": "HypergraphDGWindow",
        "Viewport": "DisplayViewport",
        "Wireframe Color": "objectColorPalette",
        "Adobe After Effects Live Link": "OpenAELiveLink",
        "Asset Editor": "AssetEditor",
        "Attribute Spread Sheet": "SpreadSheetEditor",
        "Component Editor": "ComponentEditor",
        "Channel Control": "ChannelControlEditor",
        "Display Layer Editor": "DisplayLayerEditorWindow",
        "File Path Editor": "FilePathEditor",
        "Namespace Editor": "NamespaceEditor",
        "Reference Editor": "ReferenceEditor",
        "Script Editor": "ScriptEditor",
        "Command Shell": "CommandShell",
        "Profiler": "ProfilerTool",
        "Evaluation Toolkit": "EvaluationToolkit",
        "Project Window": "ProjectWindow",
        "Outliner": "OutlinerWindow",
        "Node Editor": "NodeEditorWindow",
        # Modeling
        "Modeling Toolkit": "OpenModelingToolkit",
        "Paint Effects": "PaintEffectsWindow",
        "UV Editor": "TextureViewWindow",
        "XGen Editor": "OpenXGenEditor",
        "Crease Sets": "OpenCreaseEditor",
        # Animation
        "Graph Editor": "GraphEditor",
        "Time Editor": "TimeEditorWindow",
        "Trax Editor": "CharacterAnimationEditor",
        "Camera Sequencer": "SequenceEditor",
        "Dope Sheet": "DopeSheetEditor",
        "Quick Rig": "QuickRigEditor",
        "HumanIK": "HIKCharacterControlsTool",
        "Shape Editor": "ShapeEditor",
        "Pose Editor": "PoseEditor",
        "Expression Editor": "ExpressionEditor",
        # Rendering
        "Render View": "RenderViewWindow",
        "Render Settings": "RenderGlobalsWindow",
        "Hypershade": "HypershadeWindow",
        "Render Setup": "RenderSetupWindow",
        "Light Editor": "OpenLightEditor",
        "Custom Stereo Rig Editor": "OpenStereoRigManager",
        "Rendering Flags": "RenderFlagsWindow",
        "Shading Group Attributes": "ShadingGroupAttributeEditor",
        # Relationship
        "Animation Layers": "AnimLayerRelationshipEditor",
        "Camera Sets": "CameraSetEditor",
        "Character Sets": "CharacterSetEditor",
        "Deformer Sets": "DeformerSetEditor",
        "Display Layers": "LayerRelationshipEditor",
        "Dynamic Relationships": "DynamicRelationshipEditor",
        "Light Linking: Light Centric": "LightCentricLightLinkingEditor",
        "Light Linking: Object Centric": "ObjectCentricLightLinkingEditor",
        "Partitions": "PartitionEditor",
        "Render Pass Sets": "RenderPassSetEditor",
        "Sets": "SetEditor",
        "UV Linking: Texture-Centric": "TextureCentricUVLinkingEditor",
        "UV Linking: UV-Centric": "UVCentricUVLinkingEditor",
        "UV Linking: Paint Effects/UV": "PFXUVSetLinkingEditor",
        "UV Linking: Hair/UV": "HairUVSetLinkingEditor",
    }

    @classmethod
    def get_editor_types(cls) -> dict:
        """The friendly-name -> runtime-command map understood by :meth:`open_editor`.

        Mirror of blendertk's ``UiUtils.get_editor_types`` (there the values
        are area ``ui_type``s). A copy: editing it changes nothing.
        """
        return dict(cls._EDITOR_COMMANDS)

    #: Category -> the editors a browsing UI lists under it, grouped as Maya's
    #: Windows menu groups them. Every name is a key of :attr:`_EDITOR_COMMANDS`.
    #: Mirror of blendertk's ``UiUtils._EDITOR_CATEGORIES``.
    _EDITOR_CATEGORIES = {
        "General Editors": (
            "Attribute Editor",
            "Channel Box",
            "Layer Editor",
            "Content Browser",
            "Tool Settings",
            "Hypergraph: Hierarchy",
            "Hypergraph: Connections",
            "Viewport",
            "Adobe After Effects Live Link",
            "Asset Editor",
            "Attribute Spread Sheet",
            "Component Editor",
            "Channel Control",
            "Display Layer Editor",
            "File Path Editor",
            "Namespace Editor",
            "Reference Editor",
            "Script Editor",
            "Command Shell",
            "Profiler",
            "Evaluation Toolkit",
        ),
        "Modeling Editors": (
            "Modeling Toolkit",
            "Paint Effects",
            "UV Editor",
            "XGen Editor",
            "Crease Sets",
        ),
        "Animation Editors": (
            "Graph Editor",
            "Time Editor",
            "Trax Editor",
            "Camera Sequencer",
            "Dope Sheet",
            "Quick Rig",
            "HumanIK",
            "Shape Editor",
            "Pose Editor",
            "Expression Editor",
        ),
        "Rendering Editors": (
            "Render View",
            "Render Settings",
            "Hypershade",
            "Render Setup",
            "Light Editor",
            "Custom Stereo Rig Editor",
            "Rendering Flags",
            "Shading Group Attributes",
        ),
        "Relationship Editors": (
            "Animation Layers",
            "Camera Sets",
            "Character Sets",
            "Deformer Sets",
            "Display Layers",
            "Dynamic Relationships",
            "Light Linking: Light Centric",
            "Light Linking: Object Centric",
            "Partitions",
            "Render Pass Sets",
            "Sets",
            "UV Linking: Texture-Centric",
            "UV Linking: UV-Centric",
            "UV Linking: Paint Effects/UV",
            "UV Linking: Hair/UV",
        ),
    }

    @classmethod
    def get_editor_categories(cls) -> dict:
        """``{category: [editor name, ...]}``: the editors a browsing UI lists,
        grouped as Maya's Windows menu groups them; every name opens with
        :meth:`open_editor`. Mirror of blendertk's ``UiUtils.get_editor_categories``.
        A copy: editing it changes nothing.
        """
        return {
            category: [name for name in names if name in cls._EDITOR_COMMANDS]
            for category, names in cls._EDITOR_CATEGORIES.items()
        }

    #: A main-window UI component (the name ``isUIComponentVisible`` takes) -> the
    #: runtime command that toggles it: the docked strips :meth:`toggle_editor`
    #: shows and hides (blendertk's ``toggle_editor`` docks areas instead).
    _UI_COMPONENTS = {
        "Time Slider": "ToggleTimeSlider",
        "Range Slider": "ToggleRangeSlider",
        "Status Line": "ToggleStatusLine",
        "Shelf": "ToggleShelf",
        "Command Line": "ToggleCommandLine",
        "Help Line": "ToggleHelpLine",
        "Tool Box": "ToggleToolbox",
    }
    #: A name for components toggled as one: Maya's timeline is the Time Slider
    #: and the Range Slider below it (Blender's docked Timeline).
    _UI_COMPONENT_GROUPS = {"Timeline": ("Time Slider", "Range Slider")}

    @classmethod
    def toggle_editor(cls, editor: str) -> bool:
        """Show or hide a main-window UI component: a key of :attr:`_UI_COMPONENTS`,
        or ``"Timeline"`` for the Time and Range Sliders together.

        Mirror of blendertk's ``UiUtils.toggle_editor`` (a docked area there), the
        call a panel shared by both hosts makes. When any component of *editor* is
        visible, the visible ones hide; otherwise all of them show, so a timeline
        showing one slider hides it rather than flipping the pair out of step.

        Parameters:
            editor (str): A component name, or ``"Timeline"``.

        Returns:
            (bool): True when *editor* shows afterwards, False when it is hidden.

        Raises:
            ValueError: *editor* names no main-window component.
        """
        components = cls._UI_COMPONENT_GROUPS.get(editor, (editor,))
        if any(c not in cls._UI_COMPONENTS for c in components):
            known = sorted([*cls._UI_COMPONENTS, *cls._UI_COMPONENT_GROUPS])
            raise ValueError(
                f"No main-window component named {editor!r}; use one of {known}."
            )
        visible = [c for c in components if mel.eval(f'isUIComponentVisible "{c}"')]
        for component in visible or components:
            mel.eval(cls._UI_COMPONENTS[component])
        return not visible

    @classmethod
    def open_editor(cls, editor: str) -> Optional[str]:
        """Open ``editor`` -- a friendly name from :meth:`get_editor_types`, or a
        raw Maya runtime command (``"OutlinerWindow"``).

        Mirror of blendertk's ``UiUtils.open_editor``: callers branch on the
        ``None`` a failed open returns (an unknown command, an editor whose
        plug-in is not loaded) rather than catching Maya's error themselves.

        Parameters:
            editor (str): The editor's friendly name, or a runtime command.

        Returns:
            (str/None): The runtime command that ran, or None when it failed.
        """
        command = cls._EDITOR_COMMANDS.get(editor, editor)
        try:
            mel.eval(command)
        except RuntimeError:
            return None
        return command

    @staticmethod
    def annotate() -> Optional[str]:
        """Annotate the host's way: Maya's Create > Annotation
        (``CreateAnnotateNode``), which prompts for the text and attaches an
        annotation node to the selected object. Twin of blendertk's
        ``UiUtils.annotate`` (the Annotate tool there).

        Returns:
            None: Maya annotates without arming a tool (the blendertk twin returns
                the tool it armed, for a panel to confirm).

        Raises:
            RuntimeError: Maya refused it.
        """
        mel.eval("CreateAnnotateNode")
        return None

    @staticmethod
    def open_pencil() -> str:
        """Open Blue Pencil, Maya's 2D sketching over the viewport
        (``OpenBluePencil``). Twin of blendertk's ``UiUtils.open_pencil`` (a new
        Grease Pencil object there).

        Returns:
            str: The runtime command that ran.

        Raises:
            RuntimeError: Maya refused it.
        """
        mel.eval("OpenBluePencil")
        return "OpenBluePencil"

    #: Friendly tool name -> the MEL that activates it (a runtime command, or
    #: ``setToolTo`` a tool context): the registry behind :meth:`get_tool_types`
    #: / :meth:`set_tool`, named as the shared ``.ui`` names the tools. Mirror
    #: of blendertk's ``UiUtils._TOOLS`` (workspace tool idnames there).
    #: Annotation is no tool here (``CreateAnnotateNode`` makes a node).
    _TOOLS = {
        "Multi-Cut": "dR_multiCutTool",
        "Insert Edgeloop": "SplitEdgeRingTool",
        "Quad Draw": "dR_quadDrawTool",
        "Edit Curve Tool": "CurveEditTool",
        "Add Points Tool": "AddPointsTool",
        "Measure": "DistanceTool",
        "Marquee Select": "setToolTo selectSuperContext",
        "Lasso Select": "setToolTo lassoSelectContext",
        "Paint Select": "setToolTo artSelectContext",
    }

    @classmethod
    def get_tool_types(cls) -> dict:
        """The friendly-name -> MEL map understood by :meth:`set_tool`.

        Mirror of blendertk's ``UiUtils.get_tool_types`` (there the values are
        ``(tool idname, object type)``). A copy: editing it changes nothing.
        """
        return dict(cls._TOOLS)

    @classmethod
    def set_tool(cls, tool: str) -> str:
        """Activate a viewport tool: a friendly name from :meth:`get_tool_types`,
        a tool context (``"lassoSelectContext"``) or a MEL runtime command
        (``"MergeVertexTool"``).

        Mirror of blendertk's ``UiUtils.set_tool``, the call a panel shared by
        both hosts makes. Maya's tools need no selection and enter component
        mode on their own, so nothing is checked first.

        Parameters:
            tool (str): A friendly name, a tool context or a runtime command.

        Returns:
            (str): The MEL that ran.

        Raises:
            RuntimeError: Maya refused it (an unknown command or context).
        """
        command = cls._TOOLS.get(tool)
        if command is None:
            try:
                is_context = bool(cmds.contextInfo(tool, exists=True))
            except RuntimeError:
                is_context = False
            command = f"setToolTo {tool}" if is_context else tool
        mel.eval(command)
        return command

    @classmethod
    def current_tool(cls) -> Optional[str]:
        """The active tool: its friendly name from :meth:`get_tool_types` when
        it is a registered context, else the context's own name; ``None`` when
        Maya reports none. Mirror of blendertk's ``UiUtils.current_tool``.
        """
        context = cmds.currentCtx() or None
        return next(
            (
                name
                for name, command in cls._TOOLS.items()
                if command == f"setToolTo {context}"
            ),
            context,
        )

    @staticmethod
    def browse_directory(
        start: str = "", caption: str = "Select Folder", ok_caption: str = "Select"
    ) -> str:
        """Pick a directory in Maya's own browser (``fileDialog2 -fileMode 3``).

        Twin of blendertk's ``UiUtils.browse_directory`` (the platform dialog
        there): what a panel shared by both hosts calls to ask for a folder.

        Parameters:
            start (str): The folder it opens in; '' for Maya's default.
            caption (str): The dialog's title.
            ok_caption (str): The accept button's label.

        Returns:
            (str): The picked folder as Maya names it, or '' when dismissed.
        """
        options = {"startingDirectory": start} if start else {}
        picked = cmds.fileDialog2(
            fileMode=3,
            caption=caption,
            okCaption=ok_caption,
            setProjectBtnEnabled=False,
            **options,
        )
        return picked[0] if picked else ""

    #: Preferences section -> the MEL that opens it (Maya's own windows). Mirror
    #: of blendertk's ``UiUtils._PREFERENCE_SECTIONS`` (its Preferences tabs).
    _PREFERENCE_SECTIONS = {
        "general": "PreferencesWindow",
        "colors": "colorPrefWnd",
        "hotkeys": "HotkeyPreferencesWindow",
        "plugins": "PluginManager",
    }

    @classmethod
    def open_preferences(cls, section: Optional[str] = None) -> str:
        """Open Maya's own preferences: ``"general"`` (the default) the Preferences
        window, ``"colors"`` the Colors editor, ``"hotkeys"`` the Hotkey Editor,
        ``"plugins"`` the Plug-in Manager. Mirror of blendertk's
        ``UiUtils.open_preferences`` (its Preferences editor, on the matching tab).

        Returns:
            (str): The MEL that ran.

        Raises:
            ValueError: An unknown *section*.
            RuntimeError: Maya refused it.
        """
        command = cls._PREFERENCE_SECTIONS.get(section or "general")
        if command is None:
            raise ValueError(
                f"Unknown preferences section {section!r}; use one of "
                f"{sorted(cls._PREFERENCE_SECTIONS)}."
            )
        mel.eval(command)
        return command

    @staticmethod
    def get_main_window():
        """Get the main Maya window as a QMainWindow instance.

        Robust implementation supporting PySide2 (Maya < 2024) and PySide6 (Maya >= 2024).
        """
        from qtpy import QtWidgets
        import maya.OpenMayaUI as omui

        ptr = omui.MQtUtil.mainWindow()
        if not ptr:
            return None

        # Try shiboken6 first (newer Maya)
        try:
            from shiboken6 import wrapInstance

            return wrapInstance(int(ptr), QtWidgets.QMainWindow)
        except ImportError:
            pass

        # Try shiboken2 next (older Maya)
        try:
            from shiboken2 import wrapInstance

            return wrapInstance(int(ptr), QtWidgets.QMainWindow)
        except ImportError:
            return None

    @staticmethod
    def get_menu_name(qt_object_name: str) -> Optional[str]:
        """Retrieve the internal Maya name of a menu given its Qt object name."""
        import maya.OpenMayaUI as omui

        # Find the control associated with the given Qt object name
        ptr = omui.MQtUtil.findControl(qt_object_name)
        if ptr is not None:
            # Convert the pointer to an integer and get the full Maya menu name
            maya_menu_name = omui.MQtUtil.fullName(int(ptr))
            if maya_menu_name:
                print(f"Derived Maya menu name: {maya_menu_name}")
                return maya_menu_name
            else:
                print(
                    f"Failed to derive the Maya menu name from Qt object '{qt_object_name}'."
                )
                return None
        else:
            print(f"Failed to find the pointer for the Qt object '{qt_object_name}'.")
            return None

    @staticmethod
    def get_panel(*args, **kwargs):
        """Returns panel and panel configuration information.
        Returns Maya panel info via the cmds.getPanel command.

        Parameters:
            [allConfigs=boolean], [allPanels=boolean], [allScriptedTypes=boolean], [allTypes=boolean], [configWithLabel=string], [containing=string], [invisiblePanels=boolean], [scriptType=string], [type=string], [typeOf=string], [underPointer=boolean], [visiblePanels=boolean], [withFocus=boolean], [withLabel=string])

        Returns:
            (str) An array of panel names.
        """
        from maya.cmds import getPanel

        result = getPanel(*args, **kwargs)

        return result

    @staticmethod
    def get_model_panel(with_focus: bool = True) -> Optional[str]:
        """Return a 3D model panel (viewport), suitable for commands like isolateSelect.

        Resolves to an actual `modelPanel`, so it never returns the outliner,
        Hypershade, Attribute Editor, etc. — which would otherwise raise
        `model panel '<name>' does not exist`.

        Parameters:
            with_focus (bool): Prefer the focused panel, then the one under the
                pointer, before falling back to the active/any visible model panel.

        Returns:
            (str/None) A model panel name, or None if no model panel is visible.
        """
        model_panels = cmds.getPanel(type="modelPanel") or []
        if not model_panels:
            return None

        if with_focus:
            for panel in (
                cmds.getPanel(withFocus=True),
                cmds.getPanel(underPointer=True),
            ):
                if panel in model_panels:
                    return panel
            # The last viewport used, while another panel has the focus: the
            # editor's UI path, whose leaf is its panel's name.
            try:
                active = (cmds.playblast(activeEditor=True) or "").rpartition("|")[2]
            except RuntimeError:
                active = None
            if active in model_panels:
                return active

        # Fall back to the first visible model panel, then any model panel.
        visible = [
            p for p in (cmds.getPanel(visiblePanels=True) or []) if p in model_panels
        ]
        return visible[0] if visible else model_panels[0]

    @staticmethod
    def main_progress_bar(size, name="progressBar#", step_amount=1):
        """# add esc key pressed return False

        Parameters:
            size (int): total amount
            name (str): name of progress bar created
            step_amount(int): increment amount

        Example:
            main_progress_bar (len(edges), progressCount)
            cmds.progressBar ("progressBar_", edit=1, step=1)
            if cmds.progressBar ("progressBar_", q=True, isCancelled=1):
                break
            cmds.progressBar ("progressBar_", edit=1, endProgress=1)

            to use main progressBar: name=string $gMainProgressBar
        """
        import maya.mel as mel

        status = "processing: {} items ..".format(size)

        # beginProgress/step are edit-only flags, so operate on an existing bar:
        # the named control if it exists, else Maya's always-present main bar.
        if not cmds.progressBar(name, exists=True):
            name = mel.eval("$tmp = $gMainProgressBar")

        cmds.progressBar(
            name,
            edit=True,
            beginProgress=True,
            isInterruptable=True,
            status=status,
            maxValue=size,
            step=step_amount,
        )
        return name

    @staticmethod
    def list_ui_objects():
        """List all UI objects."""
        ui_objects = {
            "windows": cmds.lsUI(windows=True),
            "panels": cmds.lsUI(panels=True),
            "editors": cmds.lsUI(editors=True),
            "menus": cmds.lsUI(menus=True),
            "menuItems": cmds.lsUI(menuItems=True),
            "controls": cmds.lsUI(controls=True),
            "controlLayouts": cmds.lsUI(controlLayouts=True),
            "contexts": cmds.lsUI(contexts=True),
        }
        for category, objects in ui_objects.items():
            print(f"{category}:\n{objects}\n")

    @staticmethod
    def clear_scrollfield_reporters():
        """Clears the contents of all cmdScrollFieldReporter UI objects in the current Maya session.

        This function is useful for cleaning up the script output display in Maya's UI,
        particularly before executing scripts or operations that generate a lot of output.
        It iterates over all cmdScrollFieldReporter objects and clears them, ensuring a clean
        slate for viewing new script or command output.
        """
        # ``lsUI`` is a GUI-only command — absent in mayapy standalone. No UI
        # means no reporters to clear, so no-op cleanly (lets headless test
        # runners import/exercise modules that call this).
        if not hasattr(cmds, "lsUI"):
            return

        # Get a list of all UI objects of type "cmdScrollFieldReporter"
        reporters = cmds.lsUI(type="cmdScrollFieldReporter") or []

        # If any reporters are found, clear them
        for reporter in reporters:
            cmds.cmdScrollFieldReporter(reporter, edit=True, clear=True)

    @staticmethod
    def _outliner_editors() -> list:
        """The Outliner editor of every Outliner panel; ``[]`` with no UI.

        Panels are enumerated rather than assumed — ``outlinerPanel1`` can be
        deleted in a custom workspace / stripped UI, and every caller here is a
        best-effort convenience that must not raise on that account.
        """
        try:
            panels = cmds.getPanel(type="outlinerPanel") or []
        except Exception:  # no UI at all (mayapy / batch)
            return []

        editors = []
        for panel in panels:
            try:
                editor = cmds.outlinerPanel(panel, query=True, outlinerEditor=True)
            except Exception:  # panel gone between query and use
                continue
            if editor:  # a panel can answer None -- never pass that on
                editors.append(editor)
        return editors

    @staticmethod
    def reveal_in_outliner(objects):
        """Select *objects* and scroll the Outliner to them.

        The selection is the primary action and always happens; scrolling a
        panel to it is the best-effort half (there may be no Outliner panel to
        scroll), so a stripped UI degrades to a plain select instead of
        raising half-way through.
        """
        if not objects:
            return
        cmds.select(objects, replace=True)
        for editor in UiUtils._outliner_editors()[:1]:
            try:
                cmds.outlinerEditor(editor, edit=True, showSelected=True)
            except Exception:  # editor died between query and use
                pass

    @staticmethod
    def refresh_outliners() -> int:
        """Redraw every Outliner panel. Returns the number of panels refreshed.

        Some node changes the Outliner doesn't watch — notably a
        ``hiddenInOutliner`` write (``DisplayUtils.set_hidden_in_outliner``) —
        leave stale rows on screen until the panel redraws. No-ops cleanly with
        no UI at all (mayapy / batch).
        """
        count = 0
        for editor in UiUtils._outliner_editors():
            try:
                cmds.outlinerEditor(editor, edit=True, refresh=True)
            except Exception:  # panel gone between query and use
                continue
            count += 1
        return count

    #: Link action -> ``handler(params, logger) -> bool``: what a part above
    #: these utilities adds to :meth:`dispatch_log_link`, registered by the
    #: composition root (MayaUiHandler: the WebXR preview's ``preview``), so
    #: they name none of those parts.
    _LINK_ACTIONS: Dict[str, Callable] = {}

    @staticmethod
    def register_link_action(action: str, handler: Callable) -> None:
        """Have :meth:`dispatch_log_link` hand ``action://<action>`` links to *handler*.

        Parameters:
            action: The link's verb (its host part).
            handler: ``handler(params, logger) -> bool``; *params* is the
                link's query, parsed (``urllib.parse.parse_qs``). Replaces
                any handler registered for the action before.
        """
        UiUtils._LINK_ACTIONS[action] = handler

    @staticmethod
    def dispatch_log_link(url, logger=None) -> bool:
        """Handle ``action://`` links emitted by ``log_link()`` in a QTextBrowser.

        Supported actions:
            ``open``   — open *path* (file or directory) in the OS shell.
                         Accepts ``?path=`` (canonical) or ``?filepath=``
                         (legacy) -- the marmoset/substance/rizom bridges
                         all emit ``?path=``.
            ``<added>`` — each action :meth:`register_link_action` added
                         (``preview``: the WebXR preview's, wired by the UI
                         handler).
            ``select`` — select *node* in the Maya viewport.
            ``reveal`` — select *node* and reveal it in the Outliner.

        Parameters:
            url:    A ``QUrl`` from ``QTextBrowser.anchorClicked``.
            logger: Optional logger for debug/warning messages.

        Returns:
            True if the link was handled, False otherwise.
        """
        from urllib.parse import parse_qs

        if url.scheme() != "action":
            return False

        action = url.host()
        params = parse_qs(url.query())

        # Non-node actions -------------------------------------------------
        if action == "open":
            # Accept ``path`` (canonical -- what every bridge emits) and
            # ``filepath`` as a back-compat fallback for any external
            # caller still using the older key.
            filepath = params.get("path", [""])[0] or params.get("filepath", [""])[0]
            if not filepath:
                return False
            import pythontk as ptk

            # Cross-platform open (win/mac/linux); returns False on failure and
            # avoids the Windows-only os.startfile AttributeError off-Windows.
            return ptk.FileUtils.open_explorer(filepath, logger=logger)

        handler = UiUtils._LINK_ACTIONS.get(action)
        if handler is not None:
            return bool(handler(params, logger))

        # Node-based actions need cmds; defer the import so the ``open``
        # branch above stays usable in non-Maya contexts.
        from maya import cmds

        # Node-based actions -----------------------------------------------
        # One ``node=`` per item (``ptk.ReportDoc.action(..., node=[...])``):
        # a link may name every reader of a map.
        named = [n for n in params.get("node", []) if n]
        if not named:
            return False
        nodes = [n for n in named if cmds.objExists(n)]
        if len(nodes) != len(named) and logger:
            gone = [n for n in named if n not in nodes]
            logger.warning(f"Object not found: {', '.join(gone)}")
        if not nodes:
            return False

        if action == "select":
            cmds.select(nodes, replace=True, noExpand=True)  # a set, not its members
        elif action == "reveal":
            UiUtils.reveal_in_outliner(nodes)
        else:
            if logger:
                logger.debug(f"Unknown log link action: {action}")
            return False

        return True


# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    ...

# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------
