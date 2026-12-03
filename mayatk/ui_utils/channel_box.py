# !/usr/bin/python
# coding=utf-8
"""Programmatic access to Maya's Channel Box.

Provides ``ChannelBox`` — a stateless helper for querying, selecting,
and hooking into the Channel Box without relying on undocumented MEL
globals scattered across call-sites.

Separation of concerns
----------------------
* **WidgetInspector** (devtools.py) — generic Qt introspection primitives.
* **ChannelBox** (this module) — Maya-specific channel box logic that
  *consumes* ``WidgetInspector`` when it needs to touch the underlying
  Qt widget (e.g. programmatic attribute selection).
"""

import logging

try:
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    cmds = mel = None

from qtpy import QtWidgets, QtCore

from mayatk.env_utils.devtools import DevTools, WidgetInspector

log = logging.getLogger(__name__)


class ChannelBox:
    """Query, select, and hook into Maya's Channel Box programmatically.

    All methods are static/classmethod — no instance state is needed.
    """

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _control_name():
        """Return the global Maya channel-box control name."""
        return mel.eval("global string $gChannelBoxName; $temp=$gChannelBoxName;")

    @classmethod
    def _widget(cls):
        """Return the channel box root QWidget.

        Always resolves a fresh pointer via ``MQtUtil`` to avoid stale
        wrappers — a common cause of ``RuntimeError`` in Maya 2025+.

        Returns:
            QWidget|None
        """
        name = cls._control_name()
        if not name:
            return None
        try:
            return WidgetInspector.from_maya_control(name)
        except Exception:
            log.debug("_widget: failed to resolve '%s'", name)
            return None

    @classmethod
    def _main_view(cls, require_rows=True):
        """Return the channel box as a ``QTableView``.

        In Maya 2025+ the ``mainChannelBox`` control *is* a QTableView.
        Wrapping the pointer as ``QWidget`` and then searching children
        only finds hidden internal views — the real model (with nice
        names and values) lives on the root control itself.

        Calls ``processEvents()`` first to let Maya finish any pending
        widget rebuilds, which stabilises the C++ pointer.

        Parameters:
            require_rows (bool): Return None while the model has no rows.
                ``False`` returns the view as it is, for callers that tell
                an unfilled box from a missing one themselves.

        Returns:
            QTableView|None
        """
        name = cls._control_name()
        if not name:
            return None
        try:
            import maya.OpenMayaUI as omui
            from shiboken6 import wrapInstance

            # Let Maya finish any pending widget rebuilds.
            app = QtWidgets.QApplication.instance()
            if app:
                app.processEvents()

            ptr = omui.MQtUtil.findControl(name)
            if not ptr:
                return None

            view = wrapInstance(int(ptr), QtWidgets.QTableView)
            # Verify the pointer is alive (and, by default, the model populated).
            if view.model() is None:
                return None
            if require_rows and view.model().rowCount() == 0:
                return None
            return view
        except (ImportError, RuntimeError, AttributeError) as exc:
            log.debug("_main_view: failed (%s)", exc)
            return None

    @classmethod
    def connect_selection_changed(cls, callback):
        """Connect *callback* to the Channel Box's Qt selection signal.

        Since ``mainChannelBox`` is a ``QTableView`` in Maya 2025+, its
        ``selectionModel()`` emits ``selectionChanged(QItemSelection,
        QItemSelection)`` whenever the user clicks an attribute row.

        The C++ widget pointer can go stale after scene changes, so
        callers should re-invoke this method after ``SelectionChanged``
        or ``SceneOpened`` scriptJob events.  An empty box is fine to
        connect to: measured on Maya 2025, it keeps the same selection
        model when it fills.

        Parameters
        ----------
        callback : callable
            Receives ``(selected: QItemSelection, deselected: QItemSelection)``.

        Returns
        -------
        bool
            ``True`` if the connection succeeded.
        """
        try:
            view = cls._main_view(require_rows=False)
            if view is None:
                log.debug("connect_selection_changed: no view")
                return False
            sel_model = view.selectionModel()
            if sel_model is None:
                return False
            sel_model.selectionChanged.connect(callback)
            log.debug("connect_selection_changed: connected")
            return True
        except (RuntimeError, AttributeError) as exc:
            log.debug("connect_selection_changed: failed (%s)", exc)
            return False

    @classmethod
    def disconnect_selection_changed(cls, callback):
        """Disconnect a previously connected *callback*.

        Safe to call even if the widget has been destroyed.
        """
        try:
            view = cls._main_view(require_rows=False)
            if view is None:
                return
            sel_model = view.selectionModel()
            if sel_model is None:
                return
            sel_model.selectionChanged.disconnect(callback)
        except (RuntimeError, TypeError):
            pass

    # ------------------------------------------------------------------
    # Querying
    # ------------------------------------------------------------------

    @classmethod
    def get_selected_attrs(cls, sections="all"):
        """Return attribute names currently selected in the channel box.

        Parameters:
            sections (str|list): Which sections to query. One or more of:
                ``'main'`` (sma), ``'shape'`` (ssa), ``'history'`` (sha),
                ``'output'`` (soa), or ``'all'`` (default).

        Returns:
            list[str]: Short attribute names.
        """
        cb = cls._control_name()

        section_map = {
            "main": "sma",
            "shape": "ssa",
            "history": "sha",
            "output": "soa",
        }

        if sections == "all":
            flags = list(section_map.values())
        else:
            if isinstance(sections, str):
                sections = [sections]
            flags = [section_map[s] for s in sections if s in section_map]

        result = []
        for flag in flags:
            attrs = cmds.channelBox(cb, q=True, **{flag: True}) or []
            result.extend(attrs)

        return list(dict.fromkeys(result))  # dedupe, preserve order

    @classmethod
    def get_selected_objects(cls, sections="all"):
        """Return the object names associated with selected channel box attrs.

        Parameters:
            sections (str|list): ``'main'`` (mol), ``'shape'`` (sol),
                ``'history'`` (hol), ``'output'`` (ool), or ``'all'``.

        Returns:
            list[str]: Node names.
        """
        cb = cls._control_name()

        section_map = {
            "main": "mol",
            "shape": "sol",
            "history": "hol",
            "output": "ool",
        }

        if sections == "all":
            flags = list(section_map.values())
        else:
            if isinstance(sections, str):
                sections = [sections]
            flags = [section_map[s] for s in sections if s in section_map]

        result = []
        for flag in flags:
            objs = cmds.channelBox(cb, q=True, **{flag: True}) or []
            result.extend(objs)

        return list(dict.fromkeys(result))

    @classmethod
    def get_selected_plugs(cls, sections="all"):
        """Return fully qualified ``node.attr`` plugs for the current selection.

        Combines ``get_selected_objects`` and ``get_selected_attrs`` section
        by section so each attribute is paired with the correct node.

        Parameters:
            sections (str|list): Same as ``get_selected_attrs``.

        Returns:
            list[str]: e.g. ``['pCube1.translateX', 'pCube1.translateY']``
        """
        cb = cls._control_name()

        section_pairs = {
            "main": ("mol", "sma"),
            "shape": ("sol", "ssa"),
            "history": ("hol", "sha"),
            "output": ("ool", "soa"),
        }

        if sections == "all":
            keys = list(section_pairs.keys())
        else:
            if isinstance(sections, str):
                sections = [sections]
            keys = [s for s in sections if s in section_pairs]

        plugs = []
        for key in keys:
            obj_flag, attr_flag = section_pairs[key]
            objs = cmds.channelBox(cb, q=True, **{obj_flag: True}) or []
            attrs = cmds.channelBox(cb, q=True, **{attr_flag: True}) or []
            for obj in objs:
                for attr in attrs:
                    plug = f"{obj}.{attr}"
                    # Drop cross-invalid pairs from heterogeneous selections
                    # (e.g. a mesh shape paired with a light-only attribute).
                    if cmds.objExists(plug):
                        plugs.append(plug)

        return list(dict.fromkeys(plugs))

    # ------------------------------------------------------------------
    # Selection (write)
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_display_names(attr_names):
        """Build a set of every name variant for *attr_names*.

        The channel-box Qt model shows *nice names* ("Translate X") but
        the ``cmds`` API uses *short names* ("translateX").  We build a
        superset so row-matching works regardless of which convention the
        model uses.

        Inputs can be long ("translateX"), short ("tx"), or nice
        ("Translate X") names; nice names are reverse-resolved by
        scanning the selected node's keyable attributes.

        Returns:
            set[str]
        """
        names = set(attr_names)
        sel_nodes = cmds.ls(sl=True) or []
        if not sel_nodes:
            return names
        node = sel_nodes[-1]

        nice_to_long: dict = {}
        try:
            for long_attr in cmds.listAttr(node, keyable=True) or []:
                try:
                    nice = cmds.attributeName(f"{node}.{long_attr}", nice=True)
                    if nice:
                        nice_to_long[nice] = long_attr
                except Exception:
                    pass
        except Exception:
            pass

        for attr in attr_names:
            if attr in nice_to_long:
                names.add(nice_to_long[attr])
                long_attr = nice_to_long[attr]
            else:
                long_attr = attr
            plug = f"{node}.{long_attr}"
            for flag in ("nice", "long", "short"):
                try:
                    n = cmds.attributeName(plug, **{flag: True})
                    if n:
                        names.add(n)
                except Exception:
                    pass
        return names

    @classmethod
    def select(cls, attr_names):
        """Select attributes in the channel box through ``channelBox -select``.

        The flag takes ``node.attr`` plugs on the box's lead object (``-mol``
        lists it first); a bare name selects nothing.  Measured on Maya 2025,
        a plug lands on a shown box (highlighting the row) and on one not yet
        shown this session, whose Qt model ``select_visual`` cannot use.  A
        box hidden AFTER being shown -- tabbed behind the Outliner -- is
        emptied by Maya, selection included, and takes nothing until shown
        again (see :meth:`add_stand_in`).  Nothing the flag takes clears the
        selection, so an empty list clears through the Qt selection model.

        Parameters:
            attr_names (str | list[str]): Attribute names (any form the node
                accepts) or ``node.attr`` plugs, passed as they are.  Empty /
                ``None`` clears the selection.

        Returns:
            bool: ``True`` if every name is selected afterwards (or the
                selection was cleared).
        """
        if isinstance(attr_names, str):
            attr_names = [attr_names]
        attr_names = list(attr_names or [])

        if not attr_names:
            view = cls._main_view(require_rows=False)
            try:
                view.selectionModel().clearSelection()
                return True
            except (AttributeError, RuntimeError):
                return False

        cb = cls._control_name()
        if not cb:
            return False
        lead = (cmds.channelBox(cb, q=True, mol=True) or cmds.ls(sl=True) or [""])[0]
        if not lead and any("." not in a for a in attr_names):
            return False  # nothing shown: no object to name the plugs on
        plugs = [a if "." in a else f"{lead}.{a}" for a in attr_names]
        try:
            cmds.channelBox(cb, e=True, select=plugs)
        except Exception:
            log.debug("select: cmds.channelBox -select failed", exc_info=True)
            return False

        wanted = set()
        for plug in plugs:
            try:
                wanted.add(cmds.attributeName(plug, short=True))
            except Exception:
                return False  # no such plug: it cannot have been selected
        return wanted <= set(cls.get_selected_attrs("all"))

    # Idle turns ``select_visual`` waits for an unfilled channel box before
    # it gives up and warns (measured: one turn is enough after a node change).
    _REFILL_WAIT_TURNS = 5
    # Bumped by every ``select_visual`` call, so a retry still queued for an
    # older call cannot overwrite a newer highlight.
    _select_request = 0
    _SELECT_FAILURES = {
        "hidden": "the channel box is hidden (it stays empty until shown)",
        "unfilled": "the channel box is missing or stayed empty",
        "unmatched": "the channel box does not show them",
    }

    @classmethod
    def _try_select_rows(cls, attr_names):
        """Make one attempt at the highlight through the channel box's Qt model.

        Parameters:
            attr_names (list[str]): Attribute names; empty clears the highlight.

        Returns:
            str|None: None when it landed, else why not: ``"hidden"``,
                ``"unfilled"`` (no view or rows yet, or rows whose cells are all
                blank) or ``"unmatched"``.
        """
        try:
            view = cls._main_view(require_rows=False)
            model = view.model() if view is not None else None
            sel_model = view.selectionModel() if view is not None else None
            if model is None or sel_model is None:
                return "unfilled"

            if not attr_names:
                sel_model.clearSelection()
            else:
                if not view.isVisible():
                    return "hidden"
                display_names = cls._resolve_display_names(attr_names)
                selection = QtCore.QItemSelection()
                cols = max(model.columnCount(), 1)
                filled = False
                for r in range(model.rowCount()):
                    cell_text = model.data(model.index(r, 0), QtCore.Qt.DisplayRole)
                    if not cell_text:
                        continue
                    filled = True
                    if str(cell_text) in display_names:
                        selection.merge(
                            QtCore.QItemSelection(
                                model.index(r, 0), model.index(r, cols - 1)
                            ),
                            QtCore.QItemSelectionModel.Select,
                        )
                if selection.isEmpty():
                    # Measured on Maya 2025: when the box's node changes it keeps
                    # the old row count but blanks every cell until its idle refill.
                    return "unmatched" if filled else "unfilled"
                sel_model.select(
                    selection,
                    QtCore.QItemSelectionModel.ClearAndSelect
                    | QtCore.QItemSelectionModel.Rows,
                )
        except (RuntimeError, AttributeError, ImportError) as exc:
            log.debug("select_visual: Qt path failed (%s)", exc)
            return "unfilled"

        # Flush so cmds.channelBox -sma sees the new selection immediately.
        app = QtWidgets.QApplication.instance()
        if app:
            app.processEvents()
        return None

    @classmethod
    def select_visual(cls, attr_names):
        """Select attributes and ensure the highlight is visible in the UI.

        Wraps the ``mainChannelBox`` as a ``QTableView`` and sets the
        selection directly on its ``QItemSelectionModel``, matching rows by
        any name form (nice, long, short).

        The channel box refills on Maya's idle turn, not synchronously, so a
        call made just after its node changed finds blank rows.  That call is
        retried on the following idle turns (the newest call wins), and the
        highlight then lands a moment after this returns.  A box that is
        hidden, never refills, or does not show the attributes goes through
        :meth:`select` instead.  A miss there warns, except on a hidden box:
        Maya empties that one, and :meth:`stand_in_selection` covers it.

        Parameters:
            attr_names (str | list[str]): Short attribute names.
        """
        if isinstance(attr_names, str):
            attr_names = [attr_names]
        attr_names = list(attr_names or [])
        cls._select_request += 1
        cls._select_when_filled(attr_names, cls._select_request, cls._REFILL_WAIT_TURNS)

    @classmethod
    def _select_when_filled(cls, attr_names, request, turns_left):
        """Attempt the highlight; re-queue on idle while the box is unfilled."""
        if request != cls._select_request:
            return  # a newer select_visual call owns the highlight
        reason = cls._try_select_rows(attr_names)
        if reason is None:
            log.debug("select_visual: Qt path succeeded")
            return
        if reason == "unfilled" and turns_left > 0:
            # Plain evalDeferred, measured to run after the refill: the refill
            # is already queued ahead of it.  A QTimer(0) runs before it, and
            # lowestPriority starves while a command port holds the session.
            try:
                cmds.evalDeferred(
                    lambda: cls._select_when_filled(attr_names, request, turns_left - 1)
                )
                return
            except Exception:
                log.debug("select_visual: could not defer a retry", exc_info=True)

        # The Qt model could not take it; the command reaches a box the Qt
        # model cannot (see ``select``).
        if cls.select(attr_names) or reason == "hidden":
            return
        log.warning(
            "select_visual: channel box selection not set for %s -- %s, and "
            "cmds.channelBox -select did not land either.",
            attr_names,
            cls._SELECT_FAILURES[reason],
        )

    @classmethod
    def clear_selection(cls):
        """Deselect all attributes in the channel box."""
        cls.select_visual([])

    # ------------------------------------------------------------------
    # Stand-ins: panels that list channels in the box's place
    # ------------------------------------------------------------------

    _stand_ins: list = []

    @classmethod
    def add_stand_in(cls, source):
        """Register a panel that lists channels in place of the box.

        Maya empties the channel box while it is not shown -- tabbed behind
        the Outliner, say -- selection included (measured, Maya 2025), so a
        channel selection made in a panel such as tentacle's Channels cannot be
        put in it.  The panel registers instead, and
        :meth:`stand_in_selection` reports its selection to whatever reads
        "the selected channels" (:meth:`Attributes.get_selected_channels`).

        Parameters:
            source (callable): Takes no arguments; returns the short names of
                the channels selected in the panel (``[]`` for none, and
                while the panel is not shown).  Registered once however often
                it is added.
        """
        if source not in cls._stand_ins:
            cls._stand_ins.append(source)

    @classmethod
    def remove_stand_in(cls, source):
        """Unregister a :meth:`add_stand_in` source; unknown ones are ignored."""
        if source in cls._stand_ins:
            cls._stand_ins.remove(source)

    @classmethod
    def stand_in_selection(cls):
        """Return the channels selected in the first stand-in that has any.

        Returns:
            list[str]: Short attribute names; ``[]`` when no stand-in has a
                selection.  A source that raises is skipped.
        """
        for source in list(cls._stand_ins):
            try:
                names = list(source() or [])
            except Exception:
                log.debug("stand_in_selection: %r failed", source, exc_info=True)
                continue
            if names:
                return names
        return []

    # ------------------------------------------------------------------
    # Full attribute queries
    # ------------------------------------------------------------------

    @classmethod
    def get_all_attrs(cls, node=None, section="main"):
        """Return *all* attribute names shown in a channel box section.

        Unlike ``get_selected_attrs`` which returns only highlighted items,
        this returns every attribute that appears, whether selected or not.

        Parameters:
            node (str|None): Node to query.  If ``None``, uses the first
                selected object.
            section (str): ``'main'``, ``'shape'``, ``'history'``, ``'output'``.
                Default ``'main'``.

        Returns:
            list[str]: Attribute short names in display order.
        """
        if node is None:
            sel = cmds.ls(sl=True)
            if not sel:
                return []
            node = sel[0]

        if section == "main":
            # keyable + channelBox-visible is the display rule
            attrs = cmds.listAttr(node, keyable=True) or []
            cb_attrs = cmds.listAttr(node, channelBox=True) or []
            # Merge preserving order, no dupes
            seen = set()
            result = []
            for a in attrs + cb_attrs:
                if a not in seen:
                    seen.add(a)
                    result.append(a)
            return result
        elif section == "shape":
            shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
            if not shapes:
                return []
            return cmds.listAttr(shapes[0], keyable=True) or []
        elif section == "history":
            hist = cmds.listHistory(node, il=1) or []
            if len(hist) < 2:
                return []
            return cmds.listAttr(hist[1], keyable=True) or []
        elif section == "output":
            future = cmds.listHistory(node, future=True) or []
            if len(future) < 2:
                return []
            return cmds.listAttr(future[1], keyable=True) or []
        return []

    @classmethod
    def get_attr_properties(cls, node=None, attrs=None):
        """Get detailed properties for channel box attributes.

        Using this method is safer than iterating ``getAttr`` manually,
        as it filters out complex types that can crash Maya 2025 when queried
        in tight loops.

        Parameters:
            node (str|None): Node to query. Defaults to first selected.
            attrs (list|None): Attribute names. Defaults to all main attrs.

        Returns:
            list[dict]: Each dict has ``name``, ``value``, ``type``,
            ``locked``, ``keyable``, ``connected``, ``min``, ``max``.
        """
        if node is None:
            sel = cmds.ls(sl=True)
            if not sel:
                return []
            node = sel[0]
        if attrs is None:
            attrs = cls.get_all_attrs(node)

        # Types safe to query value for
        SAFE_VALUE_TYPES = {
            "double",
            "float",
            "int",
            "bool",
            "enum",
            "doubleAngle",
            "doubleLinear",
            "time",
            "byte",
            "short",
            "long",
            "string",  # Usually safe unless huge
        }

        result = []
        for attr in attrs:
            plug = f"{node}.{attr}"
            try:
                # 1. Get Type (Critical first step)
                try:
                    attr_type = cmds.getAttr(plug, type=True)
                except Exception:
                    # If we can't get type (e.g. compound multi), skip it entirely
                    continue

                entry = {
                    "name": attr,
                    "type": attr_type,
                    "locked": cmds.getAttr(plug, lock=True),
                    "keyable": cmds.getAttr(plug, keyable=True),
                    "connected": cmds.connectionInfo(plug, isDestination=True),
                }

                # 2. Get Value (Only if safe)
                if attr_type in SAFE_VALUE_TYPES:
                    try:
                        entry["value"] = cmds.getAttr(plug)
                    except Exception:
                        entry["value"] = None
                else:
                    # For complex types (matrix, mesh, Tdata, etc), value is None
                    # Asking for value can cause crashes/hangs on dense geometry attrs
                    entry["value"] = None

                # 3. Min/Max (Only for numeric)
                # attributeQuery is generally safe but let's be expansive
                is_numeric = attr_type not in ("string", "message", "matrix", "enum")

                entry["min"] = None
                entry["max"] = None

                if is_numeric or attr_type == "enum":
                    try:
                        if cmds.attributeQuery(attr, node=node, minExists=True):
                            entry["min"] = cmds.attributeQuery(
                                attr, node=node, min=True
                            )[0]
                        if cmds.attributeQuery(attr, node=node, maxExists=True):
                            entry["max"] = cmds.attributeQuery(
                                attr, node=node, max=True
                            )[0]
                    except Exception:
                        pass  # Ignore query failures on weird attributes

                result.append(entry)
            except Exception:
                continue
        return result

    # ------------------------------------------------------------------
    # Callbacks / watchers
    # ------------------------------------------------------------------

    _selection_token = None
    _selection_watchers = []

    @classmethod
    def watch_selection(cls, callback):
        """Register a callback that fires when channel box selection changes.

        The callback receives ``(selected_attrs: list[str])``.
        Internally uses :class:`ScriptJobManager` to subscribe to
        ``SelectionChanged`` events.

        Parameters:
            callback (callable): ``callback(attrs: list[str])``.

        Returns:
            int: SJM token (pass callback to ``unwatch_selection`` to remove).
        """
        cls._selection_watchers.append(callback)

        if cls._selection_token is None:
            from mayatk.core_utils.script_job_manager import ScriptJobManager

            def _on_selection_changed():
                attrs = cls.get_selected_attrs()
                for cb in cls._selection_watchers:
                    try:
                        cb(attrs)
                    except Exception as e:
                        print(f"ChannelBox watcher error: {e}")

            cls._selection_token = ScriptJobManager.instance().subscribe(
                "SelectionChanged",
                _on_selection_changed,
                owner=cls,
            )
        return cls._selection_token

    @classmethod
    def unwatch_selection(cls, callback=None):
        """Remove a selection watcher.

        Parameters:
            callback: The callback to remove. If ``None``, removes all.
        """
        if callback is None:
            cls._selection_watchers.clear()
        else:
            cls._selection_watchers = [
                cb for cb in cls._selection_watchers if cb is not callback
            ]

        if not cls._selection_watchers and cls._selection_token is not None:
            from mayatk.core_utils.script_job_manager import ScriptJobManager

            ScriptJobManager.instance().unsubscribe(cls._selection_token)
            cls._selection_token = None

    # ------------------------------------------------------------------
    # Context menu extraction
    # ------------------------------------------------------------------

    @classmethod
    def get_context_menu_actions(cls):
        """Extract all QAction items from the channel box's context menus.

        Maya builds these menus as they open, so each is filled first, as a
        right-click would (``WidgetInspector.dump_actions(populate=True)``).
        Useful for discovering hidden/undocumented menu items.

        Returns:
            list[dict]: ``{'text', 'shortcut', 'enabled', 'checkable',
            'checked', 'objectName', 'menu'}``
        """
        widget = cls._widget()
        if widget is None:
            return []
        return WidgetInspector.dump_actions(widget, populate=True)

    # ------------------------------------------------------------------
    # Snapshot / diff
    # ------------------------------------------------------------------

    @classmethod
    def snapshot(cls, max_depth=4):
        """Capture the full Qt state of the channel box widget tree.

        Returns:
            dict: Serializable snapshot (see ``WidgetInspector.snapshot``).
        """
        widget = cls._widget()
        if widget is None:
            return {}
        return WidgetInspector.snapshot(widget, max_depth=max_depth)

    @classmethod
    def diff(cls, before, after=None):
        """Compare two channel box snapshots.

        Parameters:
            before (dict): Snapshot taken before an action.
            after (dict|None): Snapshot taken after.  If ``None``,
                takes a fresh snapshot now.

        Returns:
            list[str]: Human-readable diff lines.
        """
        if after is None:
            after = cls.snapshot()
        return WidgetInspector.diff_snapshots(before, after)

    # ------------------------------------------------------------------
    # MEL internals exploration
    # ------------------------------------------------------------------

    @classmethod
    def list_mel_procs(cls, pattern="channel[Bb]ox"):
        """Find MEL procedures related to the channel box.

        Parameters:
            pattern (str): Regex to match proc names.

        Returns:
            list[dict]: See ``DevTools.grep_mel_procs``.
        """
        return DevTools.grep_mel_procs(pattern=pattern)

    @classmethod
    def read_mel_proc(cls, proc_name):
        """Read the full source of a channel-box-related MEL procedure.

        Parameters:
            proc_name (str): Exact MEL procedure name.

        Returns:
            str|None
        """
        return DevTools.read_mel_proc(proc_name)

    # ------------------------------------------------------------------
    # Inspection / debugging
    # ------------------------------------------------------------------

    @classmethod
    def dump_tree(cls, max_depth=3):
        """Print the Qt widget tree inside the channel box.

        Parameters:
            max_depth (int): Maximum depth.

        Returns:
            list[str]: Lines printed.
        """
        widget = cls._widget()
        if widget is None:
            print("Channel box widget not found.")
            return []
        return WidgetInspector.dump_tree(widget, max_depth=max_depth)

    @classmethod
    def dump_model(cls, max_rows=50):
        """Print the item-model contents of the main channel box view.

        Parameters:
            max_rows (int): Maximum rows.

        Returns:
            list[dict]
        """
        view = cls._main_view()
        if view is None:
            print("Channel box view not found.")
            return []
        return WidgetInspector.dump_model(view, max_rows=max_rows)

    @classmethod
    def list_signals(cls):
        """List signals on the channel box widget."""
        widget = cls._widget()
        if widget is None:
            print("Channel box widget not found.")
            return []
        return WidgetInspector.list_signals(widget)

    @classmethod
    def list_item_views(cls):
        """List all QAbstractItemView children (main, shape, history, output).

        Returns:
            list[QAbstractItemView]
        """
        widget = cls._widget()
        if widget is None:
            return []
        return WidgetInspector.find_item_views(widget)


# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    ...
