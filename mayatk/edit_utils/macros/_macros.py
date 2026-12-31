# !/usr/bin/python
# coding=utf-8
import os
from functools import partial
from typing import Any, Dict, Iterable, Optional

try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:
    cmds = None
    mel = None
import pythontk as ptk
from uitk.managers.macro_manager import MacroManagerBase
from uitk.widgets.editors.shortcut_editor import MacroEditorMixin

# from this package:
from mayatk.core_utils._core_utils import CoreUtils, BoundingBox
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.edit_utils._edit_utils import EditUtils
from mayatk.display_utils._display_utils import DisplayUtils
from mayatk.cam_utils._cam_utils import CamUtils
from mayatk.ui_utils._ui_utils import UiUtils
from mayatk.ui_utils.hotkey_collisions import HotkeyCollisions
from mayatk.node_utils.attributes._attributes import Attributes


class MayaMacroHost:
    """Maya's hotkeys for :class:`MacroManager` (uitk's ``MacroHost``, and ``MacroEditorHost``).

    A macro is a ``runTimeCommand`` on a key of the active hotkey set. Both are Maya's own
    registry, which Maya saves with the user's preferences: a binding made here shows in
    Maya's Hotkey Editor, and one made there shows in the Macro Manager.
    """

    def live(self, names: Iterable[str]) -> Dict[str, dict]:
        """The key each macro is on in the active hotkey set, and its command's category.
        No key outside an interactive Maya, whose registry is empty."""
        if cmds is None:
            return {}
        keys = HotkeyCollisions.live_hotkey_map()
        bindings = {}
        for name in names:
            cat = ""
            try:
                if cmds.runTimeCommand(name, exists=True):
                    cat = cmds.runTimeCommand(name, query=True, category=True)
            except Exception:
                pass
            bindings[name] = {"key": keys.get(name, ""), "cat": cat}
        return bindings

    def holds(self, name: str, key: str) -> bool:
        """Whether Maya's hotkey for *key* runs *name*, and *name* is still there to run.

        Asked of the key itself: ``live_hotkey_map`` gives one of a command's several keys,
        not always the same one. Deleting a command leaves its key bound, an error on every
        press, so a key alone does not count.
        """
        if cmds is None:
            return False
        ctl, alt, sht, k = ptk.HotkeyUtils.parse_key(key)
        try:
            bound = cmds.hotkey(k, query=True, name=True, ctl=ctl, alt=alt, sht=sht)
            return bound == f"{name}Command" and bool(
                cmds.runTimeCommand(name, exists=True)
            )
        except Exception:
            return False

    def bind(
        self,
        owner: type,
        name: str,
        key: Optional[str],
        cat: Optional[str] = None,
        ann: Optional[str] = None,
        default: bool = False,
        delete_existing: bool = True,
    ) -> Optional[RuntimeError]:
        """Make the macro *name* a runtime command and put it on *key*, beside any key it
        is on already.

        Parameters:
            owner: The class the macro is a method of, which the command imports.
            name: The command's name. It must be unique (alphanumeric characters, or
                underscores).
            key: The key, its modifiers first: ``"sht+z"``.
                Modifiers: alt, ctl, sht.
                Named keys: Up, Down, Right, Left, Home, End, Page_Up, Page_Down, Insert,
                Return, Space, F1 to F12; and with a modifier only: Tab, Delete, Backspace.
            cat: The command's category.
            ann: The command's description; the first line of the macro's docstring by
                default.
            default: Make it a default command, which Maya does not save to preferences.
            delete_existing: Delete a runtime command of that name first (a default one
                cannot be, and stays as it is).

        Returns:
            The error when Maya refused the command, else None.
        """
        command = f"if 'm_slots' not in globals(): from {owner.__module__} import {owner.__name__}; global m_slots; m_slots = {owner.__name__}();\nm_slots.{name}();"

        if not ann:  # if no ann is given, try using the method's docstring.
            method = getattr(owner, name)
            doc = method.__doc__ or ""
            ann = doc.split("\n")[0].strip()  # use only the first line.

        if cmds.runTimeCommand(name, exists=True):
            if cmds.runTimeCommand(name, query=True, default=True):
                return  # can not delete default runtime commands.
            elif (
                delete_existing
            ):  # delete any existing (non-default) runtime commands of that name.
                cmds.runTimeCommand(name, edit=True, delete=True)

        try:  # set runTimeCommand
            cmds.runTimeCommand(
                name,
                annotation=ann,
                category=cat,
                command=command,
                default=default,
            )
        except RuntimeError as error:
            print("# Error: {}: {} #".format(__file__, error))
            return error

        # set command
        nameCommand = cmds.nameCommand(
            "{0}Command".format(name),
            annotation=ann,
            command=name,
        )

        # set hotkey
        # Maya refuses hotkey edits while the locked factory set (Maya_Default,
        # the fresh-install default) is active — cmds.hotkey raises and the
        # binding silently never lands ("the hotkey does nothing"). Switch to /
        # create an editable user set first, exactly what Maya's own Hotkey
        # Editor prompts to do. Best-effort: headless has no hotkey-set
        # registry (hotkeySet raises), where the hotkey call below is inert.
        try:
            HotkeyCollisions.ensure_editable_hotkey_set()
        except Exception:
            pass
        ctl, alt, sht, key = ptk.HotkeyUtils.parse_key(key)
        cmds.hotkey(
            keyShortcut=key, name=nameCommand, ctl=ctl, alt=alt, sht=sht
        )  # set only the key press.

    def release(self, name: str, key: Optional[str] = None) -> None:
        """Clear *key*, or the key Maya has *name* on now. The runtime command stays."""
        if cmds is None:
            return
        if key is None:
            key = HotkeyCollisions.live_hotkey_map().get(name)
        if not key:
            return
        ctl, alt, sht, k = ptk.HotkeyUtils.parse_key(key)
        try:
            cmds.hotkey(
                keyShortcut=k, name="", releaseName="", ctl=ctl, alt=alt, sht=sht
            )
        except RuntimeError as error:
            print(f"# Error: {__file__}: clear_hotkey({name}): {error} #")

    def persist(self) -> None:
        """Save the hotkeys now: Maya itself does only on a clean exit, so a crash would
        lose them."""
        try:
            cmds.savePrefs(hotkeys=True)
        except Exception:
            pass  # headless / batch: nothing to persist

    def key_id(self, key: str) -> str:
        """A letter in either case is one key; Maya's named keys are spelled one way."""
        return key.lower() if len(key) == 1 else key

    def editor_options(self, owner: type, parent: Any) -> Dict[str, Any]:
        """Maya's main window, and a check of every hotkey in Maya but *owner*'s, which the
        editor reports itself."""
        if parent is None:
            try:
                parent = UiUtils.get_main_window()
            except Exception:
                pass
        return {
            "parent": parent,
            "collision_checker": partial(
                HotkeyCollisions.maya_collision_checker,
                ignore=lambda command: command.startswith(owner.MACRO_PREFIX),
            ),
        }


class MacroManager(MacroManagerBase, MacroEditorMixin, ptk.HelpMixin):
    """The hotkeys of the macros in Maya: uitk's ``MacroManagerBase`` over
    :class:`MayaMacroHost`.

    What there is, what is bound, the presets and the editor are the shared class's, the
    same in every application. The active preset is applied as tentacle launches
    (``apply_saved_macros``).

    Example:
        mtk.Macros.set_macros("m_back_face_culling, key=1, cat=Display")
    """

    HOST = MayaMacroHost()
    PRESET_PACKAGE = "mayatk"
    PRESETS_DIR = os.path.join(os.path.dirname(__file__), "presets")
    EDITOR_NAMESPACE = "macro_editor_maya"

    @classmethod
    def set_macros(cls, *args):
        """Extends `set_macro` to accept a list of strings representing positional and keyword arguments.

        Parameters:
            *args (str): A variable number of strings, each containing the arguments for a single macro. Each string
                    should be in the format "<macro name>, <positional arg1>, <positional arg2>, ..., <keyword arg1>=<value1>,
                    <keyword arg2>=<value2>, ..."
        Example:
            set_macros('m_back_face_culling, key=1, cat=Display', 'm_smooth_preview, key=2, cat=Display') #Calls `set_macro` with the parsed arguments for each macro in `args`.
        """
        for string in args:
            cls.call_with_input(cls.set_macro, string)

    @classmethod
    def unset_macro(cls, name: str, key: Optional[str] = None) -> None:
        """Clear ``name``'s hotkey and delete its (non-default) runtime command."""
        cls.clear_hotkey(name, key=key)
        if cmds is None:
            return
        try:
            if cmds.runTimeCommand(name, exists=True) and not cmds.runTimeCommand(
                name, query=True, default=True
            ):
                cmds.runTimeCommand(name, edit=True, delete=True)
        except RuntimeError as error:
            print(f"# Error: {__file__}: unset_macro({name}): {error} #")

    @classmethod
    def qt_sequence_to_maya_key(cls, sequence: str) -> str:
        """Convert a Qt key-sequence string (``"Ctrl+Shift+I"``) to a Maya token.

        Returns ``""`` when *sequence* carries no non-modifier key.
        """
        return ptk.HotkeyUtils.qt_sequence_to_key(sequence)

    @classmethod
    def maya_key_to_qt_sequence(cls, key: str) -> str:
        """Convert a Maya key token (``"ctl+sht+i"``) to a Qt key-sequence string."""
        return ptk.HotkeyUtils.key_to_qt_sequence(key)


class DisplayMacros:
    """ """

    @staticmethod
    def m_component_id_display():
        """Toggle Component Id Display through vertices, edges, faces, UVs, and off."""
        state = DisplayUtils.cycle_component_ids()
        if state is None:
            cmds.inViewMessage(amg="Select a polygon mesh.", pos="topCenter", fade=True)
            return
        labels = {
            "vertex": "vertex IDs",
            "edge": "edge IDs",
            "face": "face IDs",
            "uv": "UV IDs",
            "off": "Off",
        }
        cmds.inViewMessage(
            amg=f"Component ID Display: <hl>{labels[state]}</hl>.",
            pos="topCenter",
            fade=True,
        )

    @staticmethod
    def m_normals_display():
        """Toggle face normals, vertex normals, tangents, and off."""
        state = DisplayUtils.cycle_normals_display()
        if state is None:
            cmds.inViewMessage(amg="Select a polygon mesh.", pos="topCenter", fade=True)
            return
        messages = {
            "off": "Normals Display <hl>Off</hl>",
            "face": "<hl>Facet</hl> Normals Display <hl>On</hl>",
            "vertex": "<hl>Vertex</hl> Normals Display <hl>On</hl>",
            "tangent": "<hl>Tangent</hl> Display <hl>On</hl>",
        }
        cmds.inViewMessage(amg=messages[state], pos="topCenter", fade=True)

    @staticmethod
    def m_soft_edge_display():
        """Toggle Soft Edge Display."""
        soft = DisplayUtils.toggle_soft_edge_display()
        if soft is None:
            cmds.inViewMessage(amg="Select a polygon mesh.", pos="topCenter", fade=True)
            return
        message = "Soft Edge Display" if soft else "All Edges Display"
        cmds.inViewMessage(amg=f"{message} <hl>On</hl>", pos="topCenter", fade=True)

    @staticmethod
    def m_toggle_visibility():
        """Toggle visibility of the selected objects, keeping them selected.

        Hides shown objects (and shows hidden ones) without clearing the
        selection, so you can repeatedly flip the same set on and off.
        """
        mel.eval("ToggleVisibilityAndKeepSelection")

    @staticmethod
    @CoreUtils.selected
    def m_toggle_uv_border_edges(objects):
        """Toggle the display of UV border edges for the given objects."""
        if not objects:
            cmds.inViewMessage(
                statusMessage="Operation requires at least one selected object.",
                pos="topCenter",
                fade=True,
            )
            return

        shown = DisplayUtils.toggle_uv_border_edges(objects)
        if shown is None:
            cmds.inViewMessage(
                statusMessage="<hl>No polygon objects in the selection.</hl>",
                pos="topCenter",
                fade=True,
            )
            return
        cmds.inViewMessage(
            statusMessage=f"UV Border Edges <hl>{'Shown' if shown else 'Hidden'}</hl>.",
            pos="topCenter",
            fade=True,
        )

    @staticmethod
    @CoreUtils.selected
    def m_back_face_culling(objects) -> None:
        """Toggle Back-Face Culling on selected objects, or on all objects if none are selected."""
        objects = objects or cmds.ls(type="mesh")
        if not objects:  # Feedback if there are no meshes at all in the scene
            cmds.inViewMessage(
                statusMessage="<hl>No mesh objects found in the scene.</hl>",
                pos="topCenter",
                fade=True,
            )
            return

        # polyOptions answers None when nothing given is a polygon mesh, and
        # selecting a locator / joint / curve is routine -- subscripting that
        # None crashed the hotkey outright.
        state = cmds.polyOptions(objects, query=True, wireBackCulling=True)
        if not state:
            cmds.inViewMessage(
                statusMessage="<hl>No polygon objects in the selection.</hl>",
                pos="topCenter",
                fade=True,
            )
            return

        # Uniform, not first-object: a selection assembled from several sources
        # arrives mixed, and reading one member would leave the rest inverted.
        if all(state):
            cmds.polyOptions(objects, wireBackCulling=False, backCulling=True)
            message = "OFF"
        else:
            cmds.polyOptions(objects, wireBackCulling=True, backCulling=False)
            message = "ON"

        cmds.inViewMessage(
            statusMessage=f"Back-Face Culling is now <hl>{message}</hl>.",
            pos="topCenter",
            fade=True,
        )

    @staticmethod
    def m_isolate_selected() -> None:
        """Isolate the current selection in the active 3D viewport."""
        panel = UiUtils.get_model_panel(with_focus=True)
        if not panel:
            cmds.inViewMessage(
                statusMessage="Isolate Select requires an active <hl>3D viewport</hl>.",
                pos="topCenter",
                fade=True,
            )
            return

        state = cmds.isolateSelect(panel, query=1, state=1)
        if state:
            cmds.isolateSelect(panel, state=0)
            cmds.isolateSelect(panel, removeSelected=1)
        else:
            cmds.isolateSelect(panel, state=1)
            cmds.isolateSelect(panel, addSelected=1)

    @staticmethod
    @CoreUtils.selected
    def m_cycle_display_state(objects) -> None:
        """Cycle the display state of the selection: Visible -> XRay -> Templated -> Hidden.

        Groups and object sets expand to their leaf children, so the cycle acts
        on the geometry rather than on an empty transform. ``visibility`` and
        ``template`` stay on those leaves -- both are inherited down the DAG, so
        a selected rig node carries its children with it.

        The x-ray leg cannot: that flag lives on the SHAPE and its query refuses
        to answer for more than one at a time, so the selection is resolved down
        to surface shapes first. A locator (or any transform with a shape of its
        own) parenting geometry is not a group and so reaches this code as
        itself -- querying it returned nothing but "Can not query culling on
        multiple objects!", which read as "not x-rayed" and stalled the cycle on
        this leg for good.

        Every reading is uniform over the selection ("are they ALL x-rayed?"),
        so a set that arrives in mixed state -- routine, since topology ops drop
        the x-ray flag silently -- is brought to a common one before advancing.
        """
        # ``visibility`` / ``template`` are DAG attributes -- a non-DAG leaf
        # (a material reached through a shading group, say) would otherwise
        # raise "No object matches name: <node>.visibility" on the probe below.
        sel = [
            obj
            for obj in NodeUtils.get_unique_children(objects)
            if cmds.attributeQuery("visibility", node=obj, exists=True)
        ]
        if not sel:
            cmds.inViewMessage(
                statusMessage="No objects selected. Please select at least one object.",
                pos="topCenter",
                fade=True,
            )
            return

        # Empty for a selection with no surface below it (locators, joints,
        # curves, lights) -- that leg is then skipped rather than stalling.
        shapes = DisplayUtils.get_surface_shapes(sel)

        def drivable(plug) -> bool:
            """``set_plug`` skips a locked, connected or missing plug."""
            try:
                return bool(cmds.getAttr(plug, settable=True))
            except Exception:
                return False

        # Only a plug the cycle can actually drive gets a vote on where the
        # cycle is. A locked ``template`` can never report back the state the
        # Templated leg asked it for, and requiring it to agree bounced the
        # cycle between XRay and Templated forever -- the same stall this
        # macro was just fixed for, by another route.
        templatable = [obj for obj in sel if drivable(f"{obj}.template")]

        all_visible = all(cmds.getAttr(f"{obj}.visibility") for obj in sel)
        all_templated = bool(templatable) and all(
            DisplayUtils.is_templated(obj) for obj in templatable
        )

        if not all_visible:  # Regroup a mixed selection before advancing.
            next_state = "Visible"
        elif all_templated:
            next_state = "Hidden"
        elif DisplayUtils.is_xray(shapes):
            next_state = "Templated"
        elif shapes:
            next_state = "XRay"
        elif templatable:  # Nothing to x-ray -- skip that leg, don't stall on it.
            next_state = "Templated"
        else:  # Nothing to x-ray or template either -- visible <-> hidden.
            next_state = "Hidden"

        # The visibility writes still go through ``set_plug``, which skips a
        # locked or connected plug, so one keyed or constrained child can't
        # abort the cycle for every sibling after it.
        if next_state == "XRay":
            DisplayUtils.set_xray(shapes, True)
        elif next_state == "Templated":
            DisplayUtils.set_xray(shapes, False)
            for obj in templatable:
                Attributes.set_plug(f"{obj}.template", True)
        elif next_state == "Hidden":
            for obj in templatable:
                Attributes.set_plug(f"{obj}.template", False)
            for obj in sel:
                Attributes.set_plug(f"{obj}.visibility", False)
        else:  # Visible -- the clean state: shown and un-templated.
            for obj in templatable:
                Attributes.set_plug(f"{obj}.template", False)
            for obj in sel:
                Attributes.set_plug(f"{obj}.visibility", True)

        cmds.inViewMessage(
            statusMessage=f"Display: <hl>{next_state}</hl>.",
            pos="topCenter",
            fade=True,
        )

    @staticmethod
    @CoreUtils.selected
    def m_wireframe_toggle(objects) -> None:
        """Toggle the selected objects between wireframe and shaded, together."""
        wire = DisplayUtils.toggle_wireframe(objects)
        message = "Wireframe" if wire else "Shaded"
        cmds.inViewMessage(
            statusMessage=f"Display mode is now <hl>{message}</hl>.",
            pos="topCenter",
            fade=True,
        )

    @staticmethod
    def m_grid() -> bool:
        """Toggle the grid.

        Returns:
            The visibility that was applied — this is what lets
            :meth:`m_grid_and_image_planes` follow the grid rather than
            re-deriving the state (and drifting from it).
        """
        state = not cmds.grid(query=True, toggle=True)
        cmds.grid(toggle=state)
        cmds.inViewMessage(
            statusMessage=f"Grid is now <hl>{'ON' if state else 'OFF'}</hl>.",
            pos="topCenter",
            fade=True,
        )
        return state

    @staticmethod
    def m_grid_and_image_planes() -> None:
        """Toggle grid and image plane visibility together.

        The **grid leads** and the image planes follow it — mirroring blendertk's
        counterpart. Previously the image planes led: ``cmds.grid`` was called from
        *inside* the image-plane loop, so a scene with none (i.e. most scenes) left
        the grid untouched and the macro did nothing at all.
        """
        state = DisplayMacros.m_grid()
        for obj in cmds.ls(exactType="imagePlane"):
            cmds.setAttr(f"{obj}.displayMode", 2 if state else 0)

    # Fill fraction of the view the first press gives each kind of selection
    # (``viewFit``'s fitFactor: 1.0 fills the view; Maya's own F key is ~0.95).
    # Components are worked on, so they come in large; whole objects and the
    # scene keep a margin to tumble in.
    FRAME_FIT_FACTORS = {
        "vertex": 0.9,
        "edge": 0.9,
        "facet": 0.9,
        "object": 0.85,
        "scene": 0.85,
    }
    # A sizeless selection (one vertex, coincident vertices) has nothing to fit,
    # so Maya frames a fixed FRAME_POINT_SIZE scene units around it whatever the
    # scale — a nostril on a cm-scale character, ten times a mm-scale part. The
    # framed region is clamped into this band of the owning objects' bounding-box
    # diagonal instead; anything with a size is framed exactly as F would.
    FRAME_POINT_SIZE = 1.0
    FRAME_POINT_CONTEXT = (0.05, 0.5)
    FRAME_STEP_TIMEOUT = 2.0  # seconds a deeper framing step stays reachable

    @staticmethod
    def _frame_element_type(objects) -> str:
        """The framing profile for `objects`: the active component mask while in
        component mode, else ``"object"`` (``"scene"`` when nothing is selected)."""
        if not objects:
            return "scene"
        if not cmds.selectMode(q=True, component=True):
            return "object"
        if cmds.selectType(q=True, vertex=True):
            return "vertex"
        if cmds.selectType(q=True, edge=True):
            return "edge"
        if cmds.selectType(q=True, facet=True):
            return "facet"
        return "object"

    @classmethod
    def _frame_point_correction(cls, objects) -> float:
        """Extra magnification that brings a just-framed *sizeless* selection into
        FRAME_POINT_CONTEXT of its owning objects; ``1.0`` for anything with a size."""
        try:
            bbox = cmds.exactWorldBoundingBox(objects)
        except (RuntimeError, TypeError):  # non-DAG selection, no geometry
            return 1.0
        if BoundingBox(bbox[:3], bbox[3:]).diagonal > 1e-6:
            return 1.0  # has a size: framed exactly as F frames it
        owners = cmds.ls(objects, objectsOnly=True)
        if not owners:
            return 1.0
        try:
            owner_bbox = cmds.exactWorldBoundingBox(owners)
        except (RuntimeError, TypeError):
            return 1.0
        owner_diagonal = BoundingBox(owner_bbox[:3], owner_bbox[3:]).diagonal
        if owner_diagonal <= 0:
            return 1.0
        low, high = cls.FRAME_POINT_CONTEXT
        region = min(
            max(cls.FRAME_POINT_SIZE, low * owner_diagonal), high * owner_diagonal
        )
        return cls.FRAME_POINT_SIZE / region

    @classmethod
    def m_frame(cls, steps: int = 2, adjust_clipping: bool = True) -> None:
        """Frame the selection at the ideal working distance; press again to step in.

        The first press frames the selection the way you'd want it to work on it,
        honoring the active component mask (vertex / edge / face); with nothing
        selected it frames the whole scene. Each further press within
        ``FRAME_STEP_TIMEOUT`` seconds steps *into* the selection, and the press
        after the last step returns the camera exactly where it started.

        Pausing forgets the cycle: after the timer lapses the next press simply
        frames again — the key behaves like Maya's ``F`` however long you've
        worked, and never teleports you back to a view you left minutes ago
        (that "back" step is only ever the last press of a rapid cycle).
        Selecting something else restarts the cycle instead of stepping deeper.

        Framing sets the camera's center of interest and tumble pivot to the
        selection, so tumbling afterwards orbits what was framed; the deeper
        steps dolly toward that same point.

        Parameters:
            steps (int): Framing steps before the cycle returns home, i.e. the
                toggle has ``steps + 1`` states. ``1`` gives frame / restore;
                the default ``2`` adds a closer step.
            adjust_clipping (bool): Widen the camera's clip planes as needed so
                the framed selection is never drawn clipped (with slack to orbit
                and pan around it). The original planes come back with the
                camera on the final press.
        """
        objects = cmds.ls(selection=True) or []
        element_type = cls._frame_element_type(objects)

        toggle = ptk.StepToggle.get("mtk_m_frame")
        # A cheap selection signature: framing something else restarts the cycle
        # rather than stepping deeper into what the user just left.
        context = (element_type, len(objects), objects[0] if objects else "")
        state = toggle.advance(
            steps=steps,
            context=context,
            timeout=cls.FRAME_STEP_TIMEOUT,
            stale="restart",  # a stale press frames again, it never restores
        )

        if state == 0:  # cycle complete -> back where the user started
            CamUtils.set_view_state(toggle.payload)
            toggle.payload = None
            return

        if toggle.began_cycle:  # remember the view to come back to
            toggle.payload = CamUtils.get_view_state()

        # Every step re-frames from scratch and then steps in from there, so a
        # press never compounds on a view the user has since tumbled or dollied.
        fit_factor = cls.FRAME_FIT_FACTORS.get(element_type, 0.85)
        if objects:
            cmds.viewFit(fitFactor=fit_factor)
        else:
            cmds.viewFit(allObjects=True, fitFactor=fit_factor)

        # ``viewFit`` can't go past filling the view (its fit factor saturates at
        # 1.0), so the deeper steps dolly in about the framed point instead.
        magnify = ptk.StepToggle.scales(steps)[state - 1]
        if objects:
            magnify *= cls._frame_point_correction(objects)
        if abs(magnify - 1.0) > 1e-9:
            CamUtils.zoom_view(factor=magnify)

        if adjust_clipping:
            CamUtils.fit_camera_clipping(objects or None)

    @classmethod
    @CoreUtils.selected
    def m_smooth_preview(cls, objects) -> None:
        """Cycle smooth mesh preview: off -> on / no wireframe -> on / full wireframe."""
        # ``displaySmoothMesh`` is a mesh-shape attribute. A selection routinely
        # carries curves, nurbs, locators or lights alongside geometry, and
        # asking one of those for the attr raises before any mesh in the same
        # selection gets toggled -- so resolve to mesh shapes up front.
        meshes = NodeUtils.get_shapes(objects, descend=True, type="mesh")
        if not meshes:
            cmds.inViewMessage(
                position="topCenter",
                fade=1,
                statusMessage="S-Div Preview: no <hl>polygon</hl> objects.",
            )
            return

        # The wireframe pref is GLOBAL, so the next state is decided ONCE, from
        # the leading mesh, and then applied to every mesh. Deciding per object
        # inside the loop re-read a pref an earlier iteration had already moved,
        # which split a multi-object selection across states -- the second press
        # over two meshes left the first one smoothed and turned the second off.
        state = 0  # smooth off
        if cmds.getAttr(f"{meshes[0]}.displaySmoothMesh") != 2:
            state = 1  # smooth on, wireframe off
        elif cmds.displayPref(query=True, wireframeOnShadedActive=True) == "none":
            state = 2  # smooth on, wireframe full

        DisplayUtils.set_smooth_preview(
            meshes,
            display=2 if state else 0,
            level=1,
            # Reset rather than only ever raise it: left set, the subdivided
            # components stay drawn through the next lap of the cycle.
            subd_comps=(state == 2),
        )

        cmds.displayPref(wireframeOnShadedActive="none" if state == 1 else "full")
        cmds.inViewMessage(
            position="topCenter",
            fade=1,
            statusMessage={
                0: "S-Div Preview <hl>OFF</hl>.<br>Wireframe <hl>Full</hl>.",
                1: "S-Div Preview <hl>ON</hl>.<br>Wireframe <hl>Off</hl>.",
                2: "S-Div Preview <hl>ON</hl>.<br>Wireframe <hl>Full</hl>.",
            }[state],
        )

    @staticmethod
    def m_wireframe() -> None:
        """Toggles the wireframe display state.
        Possible states include: none, shaded, full
        """
        panel = UiUtils.get_model_panel(with_focus=True)
        if not panel:
            print("No model panel found.")
            return

        # Query the current wireframe on shaded setting
        state = cmds.displayPref(q=True, wireframeOnShadedActive=True)

        if state == "none":  # Full Wireframe
            cmds.displayPref(wireframeOnShadedActive="full")
            cmds.modelEditor(panel, e=True, wireframeOnShaded=True)
            message = "Wireframe <hl>Full</hl>."
        elif state == "full":  # Wireframe Selected
            cmds.displayPref(wireframeOnShadedActive="reduced")
            cmds.modelEditor(panel, e=True, wireframeOnShaded=False)
            message = "Wireframe <hl>Reduced</hl>."
        elif state == "reduced":  # Wireframe Off
            cmds.displayPref(wireframeOnShadedActive="none")
            cmds.modelEditor(panel, e=True, wireframeOnShaded=False)
            message = "Wireframe <hl>None</hl>."
        else:  # Fallback or error condition, you might want to log an error or set a default state
            print(f"Unexpected wireframe state encountered: {state}")
            return

        # Display the message
        cmds.inViewMessage(position="topCenter", fade=True, statusMessage=message)

    @staticmethod
    def m_material_override():
        """Toggle the viewport's default-material override.

        Replaces all assigned materials in the active viewport with Maya's flat
        default material so you can read silhouette and form without texture or
        shading distraction. Press again to restore the real materials.
        """
        state = DisplayUtils.toggle_material_override()
        if state is None:
            cmds.inViewMessage(
                statusMessage="Material Override requires an active <hl>3D viewport</hl>.",
                pos="topCenter",
                fade=True,
            )
            return
        cmds.inViewMessage(
            statusMessage=f"Default Material Override: <hl>{'On' if state else 'Off'}</hl>.",
            pos="topCenter",
            fade=True,
        )

    @classmethod
    def m_shading(cls) -> None:
        """Cycle viewport shading: Wireframe -> Smooth Shaded -> Textured."""
        panel = UiUtils.get_model_panel(with_focus=True)
        if not panel:
            return

        displayAppearance = cmds.modelEditor(panel, q=True, displayAppearance=True)
        displayTextures = cmds.modelEditor(panel, q=True, displayTextures=True)

        if displayAppearance == "wireframe":
            cmds.modelEditor(
                panel,
                edit=True,
                displayAppearance="smoothShaded",
                displayTextures=False,
            )
            cmds.inViewMessage(
                statusMessage="smoothShaded <hl>True</hl>\ndisplayTextures <hl>False</hl>.",
                fade=True,
                position="topCenter",
            )
        elif displayAppearance == "smoothShaded" and not displayTextures:
            cmds.modelEditor(
                panel,
                edit=True,
                displayAppearance="smoothShaded",
                displayTextures=True,
            )
            cmds.inViewMessage(
                statusMessage="smoothShaded <hl>True</hl>\ndisplayTextures <hl>True</hl>.",
                fade=True,
                position="topCenter",
            )
        else:
            cmds.modelEditor(
                panel,
                edit=True,
                displayAppearance="wireframe",
                displayTextures=False,
            )
            cmds.inViewMessage(
                statusMessage="wireframe <hl>True</hl>.",
                fade=True,
                position="topCenter",
            )

    @classmethod
    def m_lighting(cls) -> None:
        """Cycle viewport lighting: Default -> All Lights -> Active Lights -> Flat.

        If the lighting mode is not one of these states, it resets to the default state.
        """
        panel = UiUtils.get_model_panel(with_focus=True)
        if not panel:
            return

        displayLights = cmds.modelEditor(panel, query=1, displayLights=1)

        if displayLights == "default":
            cmds.modelEditor(panel, edit=1, displayLights="all")
            cmds.inViewMessage(
                statusMessage="displayLights <hl>all</hl>.",
                fade=True,
                position="topCenter",
            )
        elif displayLights == "all":
            cmds.modelEditor(panel, edit=1, displayLights="active")
            cmds.inViewMessage(
                statusMessage="displayLights <hl>active</hl>.",
                fade=True,
                position="topCenter",
            )
        elif displayLights == "active":
            cmds.modelEditor(panel, edit=1, displayLights="flat")
            cmds.inViewMessage(
                statusMessage="displayLights <hl>flat</hl>.",
                fade=True,
                position="topCenter",
            )
        else:
            cmds.modelEditor(panel, edit=1, displayLights="default")
            cmds.inViewMessage(
                statusMessage="displayLights <hl>default</hl>.",
                fade=True,
                position="topCenter",
            )

    # The viewport-background cycle, in display (sRGB) values. Maya's own Alt+B cycle
    # (``cycleBackgroundColor.mel``: gradient -> black -> 0.36 default gray -> 0.631
    # light gray) runs through it in order; the added steps are "Gray Gradient" (Maya's
    # gradient with the hue taken out: the top is the blue top's mean value, the bottom
    # is unchanged), "Mid Gray" (a value-neutral card for judging materials) and "White"
    # (a backdrop for reading the silhouette of a dark asset, and for clean screen
    # grabs). A step's color is one triple for a solid background, or a (top, bottom)
    # pair of triples for a gradient; "Gradient" is Maya's factory gradient (measured
    # in a fresh MAYA_APP_DIR, as the "Maya" StyleSetter style records it), written
    # back when the cycle reaches it so it returns from the gray one. Retune the table
    # to change the cycle; nothing below is hard-coded to its length or contents.
    # blendertk's ``DisplayMacros.BACKGROUND_CYCLE`` mirrors it step for step (its
    # step 0 is the user's theme, and its gray gradient is drawn by the theme).
    BACKGROUND_CYCLE = (
        ("Gradient", ((0.535, 0.617, 0.702), (0.052, 0.052, 0.052))),
        ("Gray Gradient", ((0.618, 0.618, 0.618), (0.052, 0.052, 0.052))),
        ("Black", (0.0, 0.0, 0.0)),
        ("Dark Gray", (0.36, 0.36, 0.36)),
        ("Mid Gray", (0.5, 0.5, 0.5)),
        ("Light Gray", (0.631, 0.631, 0.631)),
        ("White", (1.0, 1.0, 1.0)),
    )

    # Maya's UV Editor fills its canvas with the solid color, whether or not the
    # viewports show the gradient, and has no background setting of its own (measured
    # by pixels, 2025). So the solid color never goes near white: a step with every
    # channel above the first value (White) is shown through the gradient, both ends its
    # color, and under any gradient the solid color is the second (Maya's factory one).
    UV_EDITOR_BRIGHTEST = 0.75
    UV_EDITOR_NEUTRAL = (0.36, 0.36, 0.36)

    @staticmethod
    def _is_gradient(color) -> bool:
        """True for a :attr:`BACKGROUND_CYCLE` color that is a (top, bottom) pair of
        triples, False for one solid triple."""
        return len(color) == 2

    @classmethod
    def _background_index(cls) -> int:
        """Index into :attr:`BACKGROUND_CYCLE` of the background currently shown.

        With the gradient on, only the gradient steps are candidates (the solid color
        stays stored underneath it, so the color query alone can't tell), and the
        nearest by its top and bottom colors is taken, hue included, since that is all
        that tells the blue gradient from the gray one. Otherwise, or where both ends of
        the gradient are one color (how White is shown), the nearest solid step by value
        is taken. Either way a background set by something else (Maya's
        own Alt+B, :class:`~mayatk.ui_utils.style_setter._style_setter.StyleSetter`, a
        hand-picked color) still resolves onto the cycle, and the next press advances
        from there instead of restarting it.
        """
        cycle = cls.BACKGROUND_CYCLE
        if cmds.displayPref(query=True, displayGradient=True):
            top = cmds.displayRGBColor("backgroundTop", query=True)[:3]
            bottom = cmds.displayRGBColor("backgroundBottom", query=True)[:3]
            if top != bottom:
                steps = [i for i, (_, c) in enumerate(cycle) if cls._is_gradient(c)]
                return min(
                    steps,
                    key=lambda i: sum(
                        abs(a - b)
                        for a, b in zip(cycle[i][1][0] + cycle[i][1][1], top + bottom)
                    ),
                )
            solid = top
        else:
            solid = cmds.displayRGBColor("background", query=True)[:3]
        value = sum(solid) / 3.0
        steps = [i for i, (_, c) in enumerate(cycle) if not cls._is_gradient(c)]
        return min(steps, key=lambda i: abs(sum(cycle[i][1]) / 3.0 - value))

    @classmethod
    def m_cycle_background(cls) -> str:
        """Cycle the viewport background: gradients, black, grays and white.

        Extends the built-in ``cycleBackgroundColor`` (gradient / black / dark gray /
        light gray) with the steps a modeling or lookdev pass actually reaches for: a
        hue-free version of Maya's gradient, a value-neutral mid gray, and white for
        reading silhouettes. Bind it over Alt+B to replace the built-in outright; the
        two interoperate either way, since both drive the same
        ``displayRGBColor``/``displayPref`` state and this one resolves whatever is on
        screen back onto the cycle. The gradient steps write the gradient's colors
        (``backgroundTop``/``backgroundBottom``), so the "Gradient" step is always
        Maya's factory blue, whatever gradient colors were set before.

        The UV Editor never turns white: it follows the black and gray steps, and shows
        a neutral gray while the viewports show White or a gradient.

        Returns:
            The label of the background that was applied, or ``""`` in batch mode
            (the display commands are GUI-only).
        """
        try:
            index = (cls._background_index() + 1) % len(cls.BACKGROUND_CYCLE)
        except (RuntimeError, TypeError):  # GUI-only: batch raises or returns None
            return ""

        label, color = cls.BACKGROUND_CYCLE[index]
        top, bottom = color if cls._is_gradient(color) else (color, color)
        gradient = top != bottom or min(color) > cls.UV_EDITOR_BRIGHTEST
        if gradient:
            cmds.displayRGBColor("backgroundTop", *top)
            cmds.displayRGBColor("backgroundBottom", *bottom)
        cmds.displayRGBColor(
            "background", *(cls.UV_EDITOR_NEUTRAL if gradient else color)
        )
        cmds.displayPref(displayGradient=gradient)
        # Maya's own cycle keeps this optionVar in step with the pref; so do we, or
        # the saved preference drifts from what the viewport is actually showing.
        cmds.optionVar(
            intValue=(
                "displayViewportGradient",
                int(cmds.displayPref(query=True, displayGradient=True)),
            )
        )
        cmds.inViewMessage(
            statusMessage=f"Background: <hl>{label}</hl>.",
            fade=True,
            position="topCenter",
        )
        return label


class EditMacros:
    """ """

    @staticmethod
    @CoreUtils.undoable
    def m_group(objects=None):
        """Group the given objects (or selection), center the pivot, and rename the group.

        The hotkey-bindable macro over :meth:`EditUtils.group_objects`, which
        scripts call directly.
        """
        return EditUtils.group_objects(objects)

    @staticmethod
    @CoreUtils.undoable
    def m_ungroup(objects=None):
        """Ungroup the selected group(s) — children keep their world transforms.

        The inverse of `m_group`; non-group nodes in the selection are skipped.
        """
        return EditUtils.ungroup_objects(objects)

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.reparent
    def m_combine(
        objects=None,
        group_by_material=False,
        cluster_by_distance=False,
        threshold=10000.0,
        **kwargs,
    ):
        """Combine multiple meshes.

        Parameters:
            objects (list): List of mesh objects to combine.
            group_by_material (bool): Combine objects into groups based on their assigned materials.
            cluster_by_distance (bool): If True, further subdivide material groups based on spatial proximity.
            threshold (float): The maximum distance between objects to be considered in the same cluster.
        """
        # Isolation is handled by EditUtils.combine_objects' own decorator --
        # this macro is a pure delegate, so a second one here just re-adds the
        # same node. Returning the result is what a delegate owes its caller
        # (its sibling m_ungroup already does).
        return EditUtils.combine_objects(
            objects=objects,
            group_by_material=group_by_material,
            cluster_by_distance=cluster_by_distance,
            threshold=threshold,
            **kwargs,
        )

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    @CoreUtils.reparent
    @DisplayUtils.add_to_isolation
    def m_boolean(objects, repair_mesh=True, keep_boolean=True, **kwargs):
        """Perform a boolean operation on two meshes using cmds, managing shorthand and full parameter names dynamically."""
        a, *b = objects
        if not a or not b:
            cmds.inViewMessage(
                statusMessage="<hl>Insufficient selection.</hl> Operation requires at least two objects",
                fade=True,
                position="topCenter",
            )
            return None

        if keep_boolean:
            b = cmds.duplicate(b, rr=True)

        if len(b) > 1:  # Combine multiple meshes
            b = cmds.polyUnite(b, centerPivot=True, ch=False)[0]

        if repair_mesh:  # Clean any n-gons before running the boolean
            from mayatk import MeshDiagnostics

            MeshDiagnostics.clean_geometry(
                objects=a,
                repair=True,
                nonmanifold=True,
                nsided=True,
                bakePartialHistory=True,
            )
        # Resolve operation type, defaulting to 'union'
        operation_types = {"union": 1, "difference": 2, "intersection": 3}
        operation = kwargs.pop("operation", kwargs.pop("op", "union"))
        if isinstance(operation, str):
            operation = operation_types.get(operation, 1)

        # Resolve name and construction history conflicts
        name = kwargs.pop("name", kwargs.pop("n", a))
        ch = kwargs.pop("constructionHistory", kwargs.pop("ch", False))

        # Perform the boolean operation
        result = cmds.polyCBoolOp(a, b, op=operation, n=name, ch=ch, **kwargs)[0]

        return result

    @staticmethod
    @CoreUtils.selected
    def m_lock_vertex_normals(objects):
        """Toggle lock/unlock vertex normals."""
        if not objects:
            cmds.inViewMessage(
                statusMessage="Operation requires at least one selected object.",
                pos="topCenter",
                fade=True,
            )
            return

        from mayatk.core_utils.components import Components

        locked = Components.toggle_normal_lock(objects)
        if locked is None:
            print("No valid objects or components given.")
            return
        state = "Locked" if locked else "UnLocked"
        cmds.inViewMessage(
            statusMessage=f"Normals <hl>{state}</hl>.", pos="topCenter", fade=True
        )

    @staticmethod
    def m_paste_and_rename() -> None:
        """Paste, without the 'pasted__' prefix and reference file names.

        Handles grouping for the pasted objects elegantly.
        """
        # Get a list of all nodes in the scene before pasting
        before_paste = set(cmds.ls())

        # Perform the paste operation
        try:
            mel.eval("cutCopyPaste paste")
        except Exception:
            cmds.inViewMessage(
                statusMessage="<hl>Nothing to paste from</hl>.",
                pos="topCenter",
                fade=True,
            )
            return

        # Get a list of all nodes in the scene after pasting and find the difference
        after_paste = set(cmds.ls())
        pasted_nodes = list(after_paste - before_paste)
        if not pasted_nodes:
            return

        # Track by UUID — survives the rename/reparent operations below.
        pasted_uuids = cmds.ls(pasted_nodes, uuid=True) or []

        def resolve(uuid: str):
            found = cmds.ls(uuid) or []
            return found[0] if found else None

        # Identify the topmost new transform among the pasted nodes (names still valid here).
        top_level_uuid = None
        for uid in pasted_uuids:
            node = resolve(uid)
            if not node or cmds.objectType(node) != "transform":
                continue
            if cmds.listRelatives(node, parent=True, fullPath=True):
                continue
            top_level_uuid = uid
            break

        if top_level_uuid:
            top = resolve(top_level_uuid)
            children = cmds.listRelatives(top, children=True, fullPath=True) or []
            if len(children) == 1:
                # Unparent the single child and discard the wrapper group.
                cmds.parent(children, world=True)
                cmds.delete(top)
            else:
                cmds.rename(top, "pasted")

        # Strip 'pasted__' prefix and reference namespaces from remaining pasted nodes.
        for uid in pasted_uuids:
            node = resolve(uid)
            if not node:
                continue
            base_name = node.split("|")[-1]
            new_name = base_name.replace("pasted__", "").split(":")[-1]
            if new_name == base_name:
                continue
            try:
                cmds.rename(node, new_name)
            except RuntimeError as e:
                print(f"Error renaming {node}: {e}")

        # Re-resolve from the UUIDs rather than reusing any name captured
        # above: the wrapper unparent/delete and the renames both invalidate
        # them. Missing nodes are filtered by add_to_isolation_set.
        DisplayUtils.add_to_isolation_set(
            [n for n in (resolve(uid) for uid in pasted_uuids) if n]
        )

    @staticmethod
    def m_multi_component() -> None:
        """Enable the multi-component selection mask.

        Lets you select vertices, edges, and faces simultaneously without
        switching component modes — useful for mixed-component operations.
        """
        mel.eval("SelectMultiComponentMask")
        cmds.inViewMessage(
            statusMessage="<hl>Multi-Component Selection Mode</hl><br>Mask is now <hl>ON</hl>.",
            fade=True,
            position="topCenter",
        )

    @staticmethod
    @CoreUtils.selected
    def m_merge_vertices(objects, tolerance=0.001) -> None:
        """Merge vertices within a small distance tolerance.

        In component mode, merges the selected vertices (or collapses selected
        edges / faces to their center). In object mode, merges every coincident
        vertex on each selected mesh. Tolerance defaults to 0.001.
        """
        objects = cmds.ls(objects, objectsOnly=True)

        if not objects:
            cmds.inViewMessage(
                statusMessage="Warning: <hl>Nothing selected</hl>.<br>Must select an object or component.",
                pos="topCenter",
                fade=True,
            )

        else:
            # Select mode is global, not per-object; resolve it once.
            component_mode = cmds.selectMode(q=True, component=True)
            for obj in objects:
                if component_mode:  # Merge selected components.
                    if cmds.filterExpand(selectionMask=31):  # Vertices
                        cmds.polyMergeVertex(
                            distance=tolerance,
                            alwaysMergeTwoVertices=True,
                            constructionHistory=True,
                        )
                    else:  # If selection type is edges or facets:
                        mel.eval("MergeToCenter")

                else:  # Object mode: merge all coincident vertices on this mesh.
                    count = cmds.polyEvaluate(obj, vertex=True)
                    vertices = f"{obj}.vtx[0:{count - 1}]"
                    cmds.polyMergeVertex(
                        vertices,
                        distance=tolerance,
                        alwaysMergeTwoVertices=False,
                        constructionHistory=False,
                    )

            if not component_mode:
                # Return to original state (object-mode selection).
                cmds.select(clear=True)
                for obj in objects:
                    cmds.select(obj, add=True)


class SelectionMacros:
    """ """

    @staticmethod
    def m_object_selection() -> None:
        """Set object selection mask."""
        object_mode = cmds.selectMode(query=True, object=True)
        cmds.selectMode(co=object_mode)
        cmds.selectMode(object=True)
        cmds.selectType(allObjects=True)

    @staticmethod
    def m_vertex_selection() -> None:
        """Set vertex selection mask."""
        cmds.selectMode(component=True)
        cmds.selectType(vertex=True)

    @staticmethod
    def m_edge_selection() -> None:
        """Set edge selection mask."""
        cmds.selectMode(component=True)
        cmds.selectType(edge=True)

    @staticmethod
    def m_face_selection() -> None:
        """Set face selection mask."""
        cmds.selectMode(component=True)
        cmds.selectType(facet=True)

    @staticmethod
    def m_invert_selection() -> None:
        """Invert the current selection of geometry or components.

        While the viewport is isolated, within what it shows."""
        objects = cmds.ls(selection=True, flatten=True)

        if not objects:
            cmds.warning("No valid objects selected to invert.")
            return

        first = str(objects[0])

        # Components have a "node.type[index]" format; bare nodes don't.
        if "." in first and "[" in first:
            EditUtils.invert_components(select=True, isolated=True)
        else:
            EditUtils.invert_geometry(select=True, isolated=True)

    @staticmethod
    @CoreUtils.selected
    def m_toggle_selectability(objects):
        """Toggle selectability of the given objects."""
        if not objects:
            cmds.inViewMessage(
                statusMessage="Operation requires at least one selected object.",
                pos="topCenter",
                fade=True,
            )
            return

        def _attr_ok(node, attr):
            if not cmds.attributeQuery(attr, node=node, exists=True):
                return False
            return not cmds.getAttr(f"{node}.{attr}", lock=True)

        for obj in cmds.ls(objects, flatten=True):
            try:
                required = (
                    "overrideEnabled",
                    "overrideDisplayType",
                    "useOutlinerColor",
                    "outlinerColor",
                )
                blocked = next((a for a in required if not _attr_ok(obj, a)), None)
                if blocked:
                    cmds.warning(
                        f"Cannot modify {blocked} for {obj}: missing or locked."
                    )
                    continue

                override_enabled = cmds.getAttr(f"{obj}.overrideEnabled")
                current_state = cmds.getAttr(f"{obj}.overrideDisplayType")

                if override_enabled and current_state == 2:
                    # Object is currently non-selectable, make it selectable
                    cmds.setAttr(f"{obj}.overrideDisplayType", 0)  # Normal mode
                    cmds.setAttr(f"{obj}.useOutlinerColor", 0)
                    cmds.inViewMessage(
                        statusMessage=f"{obj} <hl>Selectable</hl>.",
                        pos="topCenter",
                        fade=True,
                    )
                else:  # Object is currently selectable, make it non-selectable
                    cmds.setAttr(f"{obj}.overrideEnabled", 1)
                    cmds.setAttr(f"{obj}.overrideDisplayType", 2)  # Reference mode
                    cmds.setAttr(f"{obj}.useOutlinerColor", 1)
                    cmds.setAttr(
                        f"{obj}.outlinerColor", 0.3, 0.6, 0.6, type="double3"
                    )  # desaturated teal
                    cmds.inViewMessage(
                        statusMessage=f"{obj} <hl>Non-selectable</hl>.",
                        pos="topCenter",
                        fade=True,
                    )

            except RuntimeError as e:
                cmds.warning(f"Failed to modify selectability for {obj}: {e}")

    @staticmethod
    def m_toggle_UV_select_type() -> None:
        """Toggles between UV shell and UV component selection.
        Always switches to UV shell mode unless already in UV shell mode,
        then switches to UV component mode.
        """
        inUVShellMode: bool = cmds.selectType(query=True, meshUVShell=True)
        cmds.selectMode(component=True)

        if inUVShellMode:  # Switch to UV component mode
            cmds.selectType(polymeshUV=True)
            cmds.inViewMessage(
                statusMessage="Select Type: <hl>Polymesh UV</hl>",
                fade=True,
                position="topCenter",
            )
        else:  # Switch to UV shell mode
            cmds.selectType(meshUVShell=True)
            cmds.inViewMessage(
                statusMessage="Select Type: <hl>UV Shell</hl>",
                fade=True,
                position="topCenter",
            )

    @staticmethod
    def m_invert_component_selection() -> None:
        """Invert the component selection on the currently selected objects.

        While the viewport is isolated, within what it shows."""
        if not cmds.selectMode(query=1, component=1):  # component select mode
            return "Error: Selection must be at the component level."

        objects = cmds.ls(sl=1, objectsOnly=1)
        selection = cmds.ls(sl=1)

        invert = []
        for obj in objects:
            if cmds.selectType(query=1, vertex=1):  # vertex
                selectedVertices = (
                    cmds.filterExpand(selection, selectionMask=31, expand=1) or []
                )
                allVertices = cmds.filterExpand(obj + ".v[*]", sm=31) or []
                invert += {v for v in allVertices if v not in selectedVertices}

            elif cmds.selectType(query=1, edge=1):  # edge
                edges = cmds.filterExpand(selection, selectionMask=32, expand=1) or []
                allEdges = cmds.filterExpand(obj + ".e[*]", sm=32) or []
                invert += {e for e in allEdges if e not in edges}

            elif cmds.selectType(query=1, facet=1):  # face
                selectedFaces = (
                    cmds.filterExpand(selection, selectionMask=34, expand=1) or []
                )
                allFaces = cmds.filterExpand(obj + ".f[*]", sm=34) or []
                invert += {f for f in allFaces if f not in selectedFaces}

        cmds.select(DisplayUtils.filter_isolated(invert), replace=1)


class UiMacros:
    """ """

    @staticmethod
    def m_toggle_panels(toggle_menu: bool = True, toggle_panels: bool = True) -> None:
        """Toggle UI toolbars and menu bar in sync.

        Parameters:
            toggle_menu (bool): If True, toggles the visibility of the main menu bar.
            toggle_panels (bool): If True, toggles the visibility of panel toolbars.
        """
        # Get the main Maya window and its menu bar
        main_window = UiUtils.get_main_window()
        menu_bar = main_window.menuBar() if main_window else None

        # Use the visibility of the menu bar as the source state
        if menu_bar:
            current_state = menu_bar.isVisible()
        else:
            current_state = True  # Default to True if menu bar is not found

        # Determine the new state based on the current state of the menu bar
        new_state = not current_state

        # Toggle the main menu bar
        if toggle_menu and menu_bar:
            menu_bar.setVisible(new_state)

        # Toggle the panels based on the new state
        if toggle_panels:
            panels = cmds.getPanel(allPanels=True)
            for panel in panels:
                cmds.panel(panel, edit=True, menuBarVisible=new_state)
            mel.eval(f"ToggleModelEditorBars {new_state}")


class AnimationMacros:
    """ """

    @staticmethod
    @CoreUtils.selected
    def m_set_selected_keys(objects) -> None:
        """Set keys for any attributes (channels) that are selected in the channel box."""
        for obj in objects:
            attrs = Attributes.get_selected_channels()
            for attr in attrs:
                cmds.setKeyframe(f"{obj}.{attr}")
                # cutKey -cl -t ":" -f ":" -at "tx" -at "ty" -at "tz" pSphere1; #remove keys

    @staticmethod
    @CoreUtils.selected
    def m_unset_selected_keys(objects) -> None:
        """Un-set keys for any attributes (channels) that are selected in the channel box."""
        for obj in objects:
            attrs = Attributes.get_selected_channels()
            for attr in attrs:
                target = f"{obj}.{attr}"
                cmds.setKeyframe(target)
                cmds.cutKey(target, cl=True)  # remove keys

    # ========================================================================================


class Macros(
    MacroManager,
    DisplayMacros,
    EditMacros,
    SelectionMacros,
    AnimationMacros,
    UiMacros,
):
    """ """

    pass


# --------------------------------------------------------------------------------------------


# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------


# #create wrapper
# mel.createMelWrapper(method)

# #set command
# cmds.nameCommand('name', annotation='', command=<>)
# cmds.hotkey(key='1', altModifier=True, name='name')


# #clear keyboard shortcut
# cmds.hotkey(keyShortcut=key, name='', releaseName='', ctl=ctl, alt=alt, sht=sht) #unset the key press name and releaseName.


# #query runTimeCommand
# if cmds.runTimeCommand('name', exists=True):


# #delete runTimeCommand
# cmds.runTimeCommand('name', edit=True, delete=True)


# #set runTimeCommand
# cmds.runTimeCommand(
#             'name',
#             annotation=string,
#             category=string,
#             categoryArray,
#             command=script,
#             commandArray,
#             commandLanguage=string,
#             default=boolean,
#             defaultCommandArray,
#             delete,
#             exists,
#             hotkeyCtx=string,
#             image=string,
#             keywords=string,
#             annotation=string,
#             longAnnotation=string,
#             numberOfCommands,
#             numberOfDefaultCommands,
#             numberOfUserCommands,
#             plugin=string,
#             save,
#             showInHotkeyEditor=boolean,
#             tags=string,
#             userCommandArray,
# )

# -annotation(-ann) string createqueryedit
#         Description of the command.

# -category(-cat) string createqueryedit
#         Category for the command.

# -categoryArray(-caa) query
#         Return all the run time command categories.

# -command(-c) script createqueryedit
#         Command to be executed when runTimeCommand is invoked.

# -commandArray(-ca) query
#         Returns an string array containing the names of all the run time commands.

# -commandLanguage(-cl) string createqueryedit
#         In edit or create mode, this flag allows the caller to choose a scripting language for a command passed to the "-command" flag. If this flag is not specified, then the callback will be assumed to be in the language from which the runTimeCommand command was called. In query mode, the language for this runTimeCommand is returned. The possible values are "mel" or "python".

# -default(-d) boolean createquery
#         Indicate that this run time command is a default command. Default run time commands will not be saved to preferences.

# -defaultCommandArray(-dca) query
#         Returns an string array containing the names of all the default run time commands.

# -delete(-del) edit
#         Delete the specified user run time command.

# -exists(-ex) create
#         Returns true|false depending upon whether the specified object exists. Other flags are ignored.

# -hotkeyCtx(-hc) string createqueryedit
#         hotkey Context for the command.

# -image(-i) string createqueryedit
#         Image filename for the command.

# -keywords(-k) string createqueryedit
#         Keywords for the command. Used for searching for commands in Type To Find. When multiple keywords, use ; as a separator. (Example: "keyword1;keyword2")

# -annotation(-annotation) string createqueryedit
#         Label for the command.

# -longAnnotation(-la) string createqueryedit
#         Extensive, multi-line description of the command. This will show up in Type To Finds more info page in addition to the annotation.

# -numberOfCommands(-nc) query
#         Return the number of run time commands.

# -numberOfDefaultCommands(-ndc) query
#         Return the number of default run time commands.

# -numberOfUserCommands(-nuc) query
#         Return the number of user run time commands.

# -plugin(-p) string createqueryedit
#         Name of the plugin this command requires to be loaded. This flag wraps the script provided into a safety check and automatically loads the plugin referenced on execution if it hasn't been loaded. If the plugin fails to load, the command won't be executed.

# -save(-s) edit
#         Save all the user run time commands.

# -showInHotkeyEditor(-she) boolean createqueryedit
#         Indicate that this run time command should be shown in the Hotkey Editor. Default value is true.

# -tags(-t) string createqueryedit
#         Tags for the command. Used for grouping commands in Type To Find. When more than one tag, use ; as a separator. (Example: "tag1;tag2")

# -userCommandArray(-uca) query
#         Returns an string array containing the names of all the user run time commands.
