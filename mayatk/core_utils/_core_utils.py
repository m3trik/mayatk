# !/usr/bin/python
# coding=utf-8
from typing import List, Callable, Any, Dict, Tuple, Optional, Union
from functools import wraps
import contextlib
import inspect
import logging

try:
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    cmds = None
    mel = None
import pythontk as ptk

# Import package modules at class level to avoid circular imports.


class BoundingBox:
    """Plain-data bounding box with ``MVector`` extents.

    ``min``, ``max``, ``center`` are ``om.MVector`` instances. ``size`` is
    ``max - min``; ``diagonal`` is ``size.length()``.
    """

    __slots__ = ("min", "max", "center", "size", "diagonal")

    def __init__(self, mn, mx):
        import maya.api.OpenMaya as om

        self.min = om.MVector(mn[0], mn[1], mn[2])
        self.max = om.MVector(mx[0], mx[1], mx[2])
        self.center = om.MVector(
            (mn[0] + mx[0]) * 0.5,
            (mn[1] + mx[1]) * 0.5,
            (mn[2] + mx[2]) * 0.5,
        )
        self.size = self.max - self.min
        self.diagonal = self.size.length()

    @property
    def corners(self):
        """The box's 8 corner ``MVector``s (every min/max combination per axis).

        What anything projecting a box into another space needs — clip-plane
        fitting, frustum tests — instead of rebuilding the combination inline.
        """
        import maya.api.OpenMaya as om

        return [
            om.MVector(x, y, z)
            for x in (self.min.x, self.max.x)
            for y in (self.min.y, self.max.y)
            for z in (self.min.z, self.max.z)
        ]


class _CoreUtilsInternal(object):
    """Internal utilities for Maya CoreUtils."""

    @staticmethod
    def _transform_of(node: str) -> str:
        """*node*'s transform when it is a shape -- what ``ls -objectsOnly``
        resolves a component to -- else *node* itself; named as ``cmds.ls``
        names it."""
        if cmds.objectType(node, isAType="shape"):
            parents = cmds.listRelatives(node, parent=True, fullPath=True) or []
            if parents:
                return (cmds.ls(parents[0]) or parents)[0]
        return node

    @staticmethod
    def _prepare_reparent(
        nodes: List[object],
    ) -> Tuple[Optional[str], List[str]]:
        """Prepare reparenting by using temporary nulls if needed.

        Creates a temporary null under EVERY distinct parent that would
        become childless after the operation consumes the given nodes (e.g.
        polyUnite deletes all children of a group, causing Maya to
        auto-delete the group) — not just the first one encountered: the
        input may span several original parents (e.g. a material-grouped
        combine sweeping leftovers from multiple source groups), and each
        one that goes fully empty is independently at risk.
        """
        node_strs = [str(n) for n in nodes]

        # Fast path: if no node has a parent (all world-rooted) then no parent
        # transform can be orphaned by the operation, so no temp null is needed.
        # A single batched query avoids one ``listRelatives`` per node, which in
        # interactive Maya is the dominant cost on large selections.
        if not (cmds.listRelatives(node_strs, parent=True, fullPath=True) or []):
            return None, []

        first_parent_list = (
            cmds.listRelatives(node_strs[0], parent=True, fullPath=True) or None
        )
        parent = first_parent_list[0] if first_parent_list else None
        temp_nulls: List[str] = []

        # Resolve to full paths so membership checks against ``children``
        # (also queried full-path) are format-agnostic regardless of whether
        # the caller passed short names or full paths.
        node_set = set(cmds.ls(node_strs, long=True) or node_strs)

        seen_parents = set()
        for node in node_strs:
            node_parent = cmds.listRelatives(node, parent=True, fullPath=True) or []
            if not node_parent:
                continue
            parent_key = node_parent[0]
            if parent_key in seen_parents:
                continue
            seen_parents.add(parent_key)

            children = (
                cmds.listRelatives(parent_key, children=True, fullPath=True) or []
            )
            remaining = [c for c in children if c not in node_set]
            if not remaining:
                temp_null = cmds.createNode("transform", n="tempTempNull")
                # Multiple protected parents each get a same-named temp null
                # (Maya only disambiguates siblings, not cross-parent
                # namesakes) — track by UUID so cleanup can never delete the
                # wrong one or hit an ambiguous-name error.
                temp_null_uuid = (cmds.ls(temp_null, uuid=True) or [None])[0]
                cmds.parent(temp_null, parent_key)
                if temp_null_uuid:
                    temp_nulls.append(temp_null_uuid)

        return parent, temp_nulls

    @staticmethod
    def _finalize_reparent(
        new_node,
        parent: Optional[str],
        temp_nulls: List[str],
    ) -> None:
        """Clean up reparenting, handling the parent and temporary nulls."""
        if parent and new_node:
            target = parent[0] if isinstance(parent, (list, tuple)) else parent
            try:
                nodes = new_node if isinstance(new_node, (list, tuple)) else [new_node]
                for n in map(str, nodes):
                    # A locked channel, as a skin locks its mesh's, would keep its
                    # value, and the mesh go where its new parent takes it.
                    placing = ("translate", "rotate", "scale", "shear")
                    held = [a for a in cmds.listAttr(n, locked=True) or [] if a.startswith(placing)]
                    for attr in held:
                        cmds.setAttr(f"{n}.{attr}", lock=False)
                    n = (cmds.parent(n, target) or [n])[0]
                    for attr in held:
                        cmds.setAttr(f"{n}.{attr}", lock=True)
            except Exception as e:
                cmds.warning(f"Failed to re-parent combined mesh: {e}")
        for temp_null_uuid in temp_nulls:
            try:
                for resolved in cmds.ls(temp_null_uuid, long=True) or []:
                    cmds.delete(resolved)
            except Exception as e:
                cmds.warning(f"Failed to delete temporary null: {e}")

    @staticmethod
    def _calculate_mesh_similarity(mesh1, mesh2) -> float:
        """Calculate similarity between two meshes from their bounding-box volume + vertex counts."""
        m1 = str(mesh1)
        m2 = str(mesh2)

        # Bounding box volume (world space)
        def _bb_volume(node: str) -> float:
            bb = cmds.exactWorldBoundingBox(node)
            return (bb[3] - bb[0]) * (bb[4] - bb[1]) * (bb[5] - bb[2])

        volume1 = _bb_volume(m1)
        volume2 = _bb_volume(m2)

        vertex_count1 = cmds.polyEvaluate(m1, vertex=True) or 0
        vertex_count2 = cmds.polyEvaluate(m2, vertex=True) or 0

        denom_v = max(volume1, volume2) or 1.0
        denom_n = max(vertex_count1, vertex_count2) or 1
        volume_similarity = 1 - abs(volume1 - volume2) / denom_v
        vertex_similarity = 1 - abs(vertex_count1 - vertex_count2) / denom_n

        return (volume_similarity + vertex_similarity) / 2

    @staticmethod
    @contextlib.contextmanager
    def _temp_reparent(nodes):
        """Context manager to maintain hierarchy for nodes during operations that might reparent them."""
        parent, temp_nulls = _CoreUtilsInternal._prepare_reparent(nodes)

        class Result:
            def __init__(self):
                self.result = None

        container = Result()

        try:
            yield container
        finally:
            _CoreUtilsInternal._finalize_reparent(container.result, parent, temp_nulls)

    @staticmethod
    def _bounding_box(node, world: bool = True) -> BoundingBox:
        """The :class:`BoundingBox` of *node*: what
        ``XformUtils.get_bounding_box(node, "box")`` returns.

        World space uses ``cmds.exactWorldBoundingBox``.

        OBJECT space is the box in the node's OWN frame, so it is
        transform-invariant: a moved, rotated or scaled copy reports the same
        box. That has to be constructed rather than queried, because every
        Maya bounding-box QUERY answers in world axis-aligned terms --
        ``polyEvaluate -boundingBox`` and ``xform -q -bb`` alike, with or
        without ``-ws``, and asking the SHAPE rather than the transform does
        not help (all measured). The one orientation-free measure Maya exposes
        is a **shape's** ``boundingBoxMin``/``boundingBoxMax``; note a
        *transform's* same-named attributes are NOT usable here -- they report
        the box in PARENT space, so they move with the node's own transform.

        Those shape attributes are also scale-free, which is correct: an
        object's own scale is exactly what its own frame factors out.
        (:meth:`mayatk.EditUtils._object_dimensions` multiplies by world scale
        because it answers a different question -- how big is this in the
        world -- and must not be confused for this one.)

        Each contributing shape is folded into *node*'s frame, so a group
        returns the box enclosing its descendants in the group's own space;
        for a leaf that mapping is the identity and the shape's attributes
        pass straight through. A node with no shapes at all (an empty group)
        has no object-space extent to report and falls back to the world box.

        COMPONENTS are exempt and keep the plain query: for a face, vertex or
        edge ``xform -q -bb -ws 0`` genuinely does return the object-space box
        (measured), and there is no per-component ``boundingBoxMin``.
        """
        import maya.api.OpenMaya as om

        node = str(node)
        if world:
            bb = cmds.exactWorldBoundingBox(node)
            return BoundingBox(bb[:3], bb[3:])

        if "." in node:  # component
            bb = cmds.xform(node, query=True, boundingBox=True, worldSpace=False)
            return BoundingBox(bb[:3], bb[3:])

        # Filter with ``cmds.ls`` rather than ``listRelatives(shapes=True)``:
        # combined with ``allDescendents`` that flag returns [] for a GROUP
        # (its shapes are grandchildren), which silently sent every group down
        # the world-box fallback -- the exact bug being fixed here.
        descendants = cmds.listRelatives(node, allDescendents=True, fullPath=True) or []
        shapes = (
            cmds.ls(descendants, shapes=True, noIntermediate=True, long=True) or []
            if descendants
            else []
        )
        if not shapes and cmds.attributeQuery("boundingBoxMin", node=node, exists=True):
            shapes = [node]  # *node* is itself a shape
        shapes = [
            s
            for s in shapes
            if cmds.attributeQuery("boundingBoxMin", node=s, exists=True)
        ]
        if not shapes:
            bb = cmds.exactWorldBoundingBox(node)
            return BoundingBox(bb[:3], bb[3:])

        def _world_matrix(dag_node: str) -> "om.MMatrix":
            """*dag_node*'s object->world matrix.

            Via the DAG path rather than ``cmds.xform``, which rejects a shape
            outright ("No valid objects supplied") and, for an instanced node,
            would answer for the first path rather than the one asked about.
            """
            sel = om.MSelectionList()
            sel.add(dag_node)
            return sel.getDagPath(0).inclusiveMatrix()

        to_local = _world_matrix(node).inverse()
        lo = [float("inf")] * 3
        hi = [float("-inf")] * 3
        for shape in shapes:
            smn = cmds.getAttr(f"{shape}.boundingBoxMin")[0]
            smx = cmds.getAttr(f"{shape}.boundingBoxMax")[0]
            shape_to_local = _world_matrix(shape) * to_local
            for xi in (smn[0], smx[0]):
                for yi in (smn[1], smx[1]):
                    for zi in (smn[2], smx[2]):
                        p = om.MPoint(xi, yi, zi) * shape_to_local
                        for axis, value in enumerate((p.x, p.y, p.z)):
                            lo[axis] = min(lo[axis], value)
                            hi[axis] = max(hi[axis], value)
        return BoundingBox(lo, hi)

    @staticmethod
    def _played_values() -> Dict[str, Union[int, float]]:
        """``{plug: value}`` of each number that keys over time play, by an animation layer or a pair
        blend too: what Maya lets a person set, until the time moves."""
        curves = cmds.ls(type=("animCurveTA", "animCurveTL", "animCurveTT", "animCurveTU")) or []
        blends = set(cmds.ls(type=("animBlendNodeBase", "pairBlend")) or [])
        found, seen, fed = {}, set(), [f"{curve}.output" for curve in curves]
        while fed:
            targets = cmds.listConnections(fed, source=False, destination=True, plugs=True, skipConversionNodes=True) or []
            through = {plug.split(".", 1)[0] for plug in targets} & blends - seen
            found.update(dict.fromkeys(plug for plug in targets if plug.split(".", 1)[0] not in blends))
            seen |= through
            fed = sorted(through)
        values = {}
        for plug in found:
            with contextlib.suppress(RuntimeError):  # a message: a blend's to its layer
                values[plug] = cmds.getAttr(plug)
        return {plug: value for plug, value in values.items() if isinstance(value, (int, float))}


class CoreUtils(ptk.CoreUtils, _CoreUtilsInternal):
    """ """

    #: What ``file -exportSelected`` carries of the selection beyond its nodes,
    #: as a fresh session writes it. Each flag persists from the session's last
    #: such call (measured on Maya 2025): after one write without history,
    #: every later FBX selection write shipped no skin (no deformer, no bind
    #: pose) until a call turned it back on, so a write that names none of
    #: them carries whatever an earlier tool's export left.
    SELECTION_CONTENT = {
        "constructionHistory": True,
        "channels": True,
        "constraints": True,
        "expressions": True,
        "shader": True,
    }

    @classmethod
    def export_selected(cls, file_path: str, file_type: str, **flags: Any) -> None:
        """Write the selection to *file_path* as *file_type* (``"FBX export"``,
        ``"mayaAscii"``), carrying what :attr:`SELECTION_CONTENT` states rather
        than what the session's last selection export left.

        Parameters:
            file_path: The file written, replaced where it exists.
            file_type: The translator ``cmds.file`` writes with.
            **flags: Further ``cmds.file`` flags (``options``,
                ``preserveReferences``); a content flag named here wins over
                :attr:`SELECTION_CONTENT`.
        """
        cmds.file(
            file_path,
            force=True,
            type=file_type,
            exportSelected=True,
            **{**cls.SELECTION_CONTENT, **flags},
        )

    @staticmethod
    @contextlib.contextmanager
    def undo_chunk(name: str = ""):
        """Group operations into a single Maya undo chunk.

        Drop-in replacement for ``pm.UndoChunk()`` using ``cmds.undoInfo``.
        Outside Maya there is no undo queue: the chunk groups nothing, so a
        decorated method reaches its own no-Maya answer.
        """
        if cmds is None:
            yield
            return
        cmds.undoInfo(openChunk=True, chunkName=name) if name else cmds.undoInfo(
            openChunk=True
        )
        try:
            yield
        finally:
            cmds.undoInfo(closeChunk=True)

    @staticmethod
    @contextlib.contextmanager
    def undo_disabled():
        """Run a block without recording anything into the undo queue.

        For scaffolding a user must never see on the undo stack: temp
        duplicates, file imports, throwaway namespaces, bookkeeping writes.
        Leaving such work recorded is worse than merely noisy when the scene
        mutation is only *half* undoable -- ``file -import`` is not on the
        queue but the ``cmds.delete`` that removes the imported nodes is, so
        one Ctrl+Z resurrects the imports and nothing ever removes them again.

        ``stateWithoutFlush=False`` disables recording while PRESERVING the
        user's existing queue; plain ``state=False`` flushes it (destroying
        their history) -- never use that here. The previous state is restored
        on exit, including on exception.
        """
        prev = cmds.undoInfo(q=True, state=True)
        cmds.undoInfo(stateWithoutFlush=False)
        try:
            yield
        finally:
            cmds.undoInfo(stateWithoutFlush=prev)

    #: Nesting depth for :meth:`suspended_refresh`. ``cmds.refresh -suspend`` is a
    #: flag, not a counter, and it has no query form (``refresh -q -su`` returns
    #: ``None``), so an inner block's exit would otherwise resume the viewport
    #: while an outer one still wants it held -- exactly what happens once a
    #: suspended operation calls another (``TubeRig.build`` -> ``teardown``).
    _refresh_suspend_depth = 0

    @staticmethod
    @contextlib.contextmanager
    def suspended_refresh():
        """Suspend viewport refresh for the duration of a bulk operation.

        In interactive Maya, per-command idle redraws dominate the wall-clock
        time of operations that issue many ``cmds`` calls (e.g. combining a
        large selection). Suspending refresh collapses that cost; the viewport
        is always re-enabled on exit, even if the body raises.

        Re-entrant: only the OUTERMOST block toggles the flag, so a suspended
        operation may call another without the inner one resuming the viewport
        early. The counter is restored on exception too, so a raising body
        cannot strand the viewport suspended.

        No-op outside an interactive session (``cmds.refresh`` is a noop in
        batch/standalone), so it is safe to wrap any code path with it.
        """
        outermost = CoreUtils._refresh_suspend_depth == 0
        CoreUtils._refresh_suspend_depth += 1
        if outermost:
            cmds.refresh(suspend=True)
        try:
            yield
        finally:
            CoreUtils._refresh_suspend_depth -= 1
            if outermost:
                cmds.refresh(suspend=False)

    @staticmethod
    def selected(func: Callable) -> Callable:
        """Pass the selection (:meth:`selected_objects`) to *func*'s target parameter
        when it is ``None``; with nothing selected, return ``[]`` without calling it.

        The target is the first *non-receiver* parameter: index 0 for static
        methods, index 1 for instance / class methods. The receiver is detected by
        introspecting the wrapped callable's signature (``functools.wraps`` exposes
        ``__wrapped__``, so the real parameter names are visible even through an
        inner wrapper) rather than guessing from the runtime type of the first
        argument, which misidentifies a data-bearing first positional argument as
        ``self``. A target given by keyword is found by name.
        """
        # Resolved once, at decoration: the wrapped callable's signature never changes.
        try:
            params = list(inspect.signature(func).parameters.values())
            has_receiver = bool(params) and params[0].name in ("self", "cls")
        except (TypeError, ValueError):
            params, has_receiver = [], False
        target = 1 if has_receiver else 0
        name = params[target].name if len(params) > target else None

        @wraps(func)
        def wrapped(*args, **kwargs) -> Any:
            if name in kwargs:
                if kwargs[name] is None:
                    selection = CoreUtils.selected_objects()
                    if not selection:
                        return []
                    kwargs = {**kwargs, name: selection}
            elif len(args) <= target or args[target] is None:
                selection = CoreUtils.selected_objects()
                if not selection:
                    return []
                args = args[:target] + (selection,) + args[target + 1 :]
            return func(*args, **kwargs)

        return wrapped

    @staticmethod
    def selected_objects(**kwargs) -> List[str]:
        """The current selection, ``[]`` when it is empty (``cmds.ls(selection=True)``).
        What :meth:`selected` passes; twin of blendertk's ``CoreUtils.selected_objects``.

        Parameters:
            **kwargs: ``cmds.ls`` filters (``objectsOnly``, ``flatten``, ``type``,
                ``long``); ``selection=True`` is always applied. Maya's own: the
                blendertk twin takes none (a Blender selection is objects), so a
                panel shared by both hosts calls it bare.
        """
        return cmds.ls(selection=True, **kwargs) or []

    @staticmethod
    def select(objects, mode: str = "replace") -> List[str]:
        """Set the selection to those of *objects* that exist: what a panel
        shared by both hosts selects with. Twin of blendertk's
        ``CoreUtils.select``.

        Parameters:
            objects: Nodes or components, by name or path; ``None`` entries
                and names that match nothing are skipped.
            mode: ``"replace"`` (the default; with nothing that exists it
                clears the selection), ``"add"`` or ``"remove"``.

        Returns:
            What was selected or deselected, by long name.
        """
        if mode not in ("replace", "add", "remove"):
            raise ValueError(f"mode must be 'replace', 'add' or 'remove', not {mode!r}")
        names = [str(obj) for obj in objects or () if obj]
        # ``cmds.ls([])`` lists the whole scene: no names, nothing found.
        found = (cmds.ls(names, long=True) or []) if names else []
        if mode == "replace":
            cmds.select(found, replace=True) if found else cmds.select(clear=True)
        elif found:
            cmds.select(found, **{"add" if mode == "add" else "deselect": True})
        return found

    @staticmethod
    def active_object() -> Optional[str]:
        """The selection's lead object: the last one selected, which Maya draws
        green and makes the target of parent, constraints and align. A selected
        component stands for its object's transform; in component mode with no
        component selected, the last hilited object leads. Twin of blendertk's
        ``CoreUtils.active_object`` (Blender's active object).

        Returns:
            (str/None): The node as ``cmds.ls`` names it; ``None`` with nothing
                selected or hilited.
        """
        nodes = cmds.ls(selection=True, objectsOnly=True) or cmds.ls(hilite=True) or []
        return CoreUtils._transform_of(nodes[-1]) if nodes else None

    @staticmethod
    def ensure_component_mode(
        object_type: str = "mesh", component: Optional[str] = None
    ) -> Optional[str]:
        """Enter component mode on the selected (or hilited) objects of
        *object_type*, optionally setting the component mask.

        Twin of blendertk's ``CoreUtils.ensure_component_mode`` (Edit Mode
        there): what a tool calls before it works on components. Every object
        of the type is hilited -- Maya edits each hilited object's components,
        as Blender's multi-object Edit Mode does -- and the mode stays.

        Parameters:
            object_type (str): ``"mesh"`` or ``"curve"`` (NURBS and Bezier), or
                a Maya shape type; case-insensitive.
            component (str, optional): ``"vertex"``, ``"edge"`` or ``"face"``
                (meshes): the component mask to set.

        Returns:
            (str/None): The lead object of the type (the last selected one), as
                ``cmds.ls`` names it; ``None`` when no selected or hilited
                object is of the type, and nothing changes.
        """
        shape_type = {"mesh": "mesh", "curve": "nurbsCurve"}.get(
            object_type.lower(), object_type
        )
        nodes = list(reversed(cmds.ls(selection=True, objectsOnly=True) or []))
        nodes += cmds.ls(hilite=True) or []
        objects = []
        for node in nodes:
            obj = CoreUtils._transform_of(node)
            if obj in objects:
                continue
            try:
                shapes = cmds.listRelatives(
                    obj, shapes=True, type=shape_type, noIntermediate=True
                )
                if shapes or cmds.objectType(obj, isAType=shape_type):
                    objects.append(obj)
            except RuntimeError:  # a DG node (a selected set or shader)
                continue
        if not objects:
            return None
        # Entering component mode hilites every selected object; only the
        # type's stay, as in Blender's Edit Mode.
        cmds.selectMode(component=True)
        others = [
            node
            for node in cmds.ls(hilite=True) or []
            if CoreUtils._transform_of(node) not in objects
        ]
        if others:
            cmds.hilite(others, unHilite=True)
        cmds.hilite(objects)
        if component:
            flag = {"vertex": "vertex", "vert": "vertex", "face": "facet"}.get(
                component.lower(), component.lower()
            )
            cmds.selectType(**{flag: True})
        return objects[0]

    @staticmethod
    def ensure_object_mode() -> bool:
        """Leave component mode for object mode; the hilited objects stay
        selected. Twin of blendertk's ``CoreUtils.ensure_object_mode`` (Object
        Mode there): what object-level work calls first. Set, not queried --
        setting it is idempotent and ``selectMode`` queries read False in batch.

        Returns:
            bool: ``True``. Maya never refuses (the blendertk twin raises
                ``RuntimeError`` when Blender does).
        """
        cmds.selectMode(object=True)
        return True

    @staticmethod
    @contextlib.contextmanager
    def preserved_selection():
        """Restore the viewport selection after a scene-mutating block.

        ``duplicate``, ``createNode`` (without ``skipSelect``) and shading-node
        creation leave the new node selected, so a tool that runs them
        mid-operation hands the user's next action the wrong scope. Nodes the
        block deleted are dropped from the restore, those it renamed or gave
        another parent are found again (by UUID); an emptied selection is
        cleared rather than left on a stray node; a selected set comes back
        as the set, not its members. The restore is guarded -- logged, never
        raised (:meth:`teardown_guard`): it runs in callers' ``finally``
        blocks, where a raise would mask the body's real result.

        Example:
            >>> with CoreUtils.preserved_selection():
            ...     cmds.duplicate(material)
        """
        selection = cmds.ls(selection=True, long=True) or []
        nodes = list(dict.fromkeys(s.partition(".")[0] for s in selection))
        uuids = dict(zip(nodes, cmds.ls(nodes, uuid=True) or [])) if nodes else {}

        def found(selected: str) -> List[str]:
            """*selected* under the path its node has now; none for one deleted."""
            if cmds.objExists(selected):
                return [selected]
            node, dot, component = selected.partition(".")
            paths = cmds.ls(uuids.get(node, ""), long=True) or []
            return [f"{paths[0]}{dot}{component}"] if len(paths) == 1 else []

        try:
            yield selection
        finally:
            with CoreUtils.teardown_guard(logging.getLogger(__name__), "selection"):
                survivors = [now for s in selection for now in found(s)]
                if survivors:
                    cmds.select(survivors, replace=True, noExpand=True)
                else:
                    cmds.select(clear=True)

    @staticmethod
    @contextlib.contextmanager
    def preserved_frame():
        """Put the current frame back after a block that walks the timeline.

        Sampling over frames moves the time slider, and a tool that leaves it
        moved has changed the user's scene for nothing -- a block that raises
        part-way too, so the frame comes back from ``finally``. It is set
        again only when the block left it elsewhere: every ``currentTime`` is
        a whole-scene evaluation. The restore is guarded -- logged, never
        raised -- as :meth:`preserved_selection`'s is. Decorates a function
        too (``@CoreUtils.preserved_frame()``).

        Example:
            >>> with CoreUtils.preserved_frame():
            ...     for frame in frames:
            ...         cmds.currentTime(frame)
        """
        frame = cmds.currentTime(query=True)
        try:
            yield frame
        finally:
            with CoreUtils.teardown_guard(logging.getLogger(__name__), "frame"):
                if cmds.currentTime(query=True) != frame:
                    cmds.currentTime(frame)

    @staticmethod
    @contextlib.contextmanager
    def preserved_unkeyed():
        """Put back what a person set of what keys play and did not key, after a block that
        walks the timeline: a time set gives each plug the value it plays, and the time set
        back gives that again, not theirs. Mirror of ``btk.CoreUtils.preserved_unkeyed``.

        Around :meth:`preserved_frame`, or what sets the time back itself; where a tool that
        only reads or writes a file begins, as a decorator too. Not around one that changes
        keys for good: what they played is put back. No undo step, and no key where Maya sets
        keys by itself.

        Example:
            >>> with CoreUtils.preserved_unkeyed(), CoreUtils.preserved_frame():
            ...     cmds.currentTime(10)
        """
        stood = _CoreUtilsInternal._played_values()
        try:
            yield
        finally:
            with CoreUtils.teardown_guard(logging.getLogger(__name__), "values not keyed"):
                moved = {plug: value for plug, value in stood.items() if cmds.objExists(plug) and cmds.getAttr(plug) != value}
                if moved:
                    keying = cmds.autoKeyframe(query=True, state=True)
                    with CoreUtils.undo_disabled():
                        cmds.autoKeyframe(state=False)
                        try:
                            for plug, value in moved.items():
                                with contextlib.suppress(RuntimeError):  # locked, or held by a connection since
                                    cmds.setAttr(plug, value)
                        finally:
                            cmds.autoKeyframe(state=keying)

    @staticmethod
    @contextlib.contextmanager
    def temp_option_vars(values: Dict[str, Union[int, float, str]]):
        """Set Maya optionVars for a block, then put the user's values back.

        For driving a stock MEL command that reads its settings from optionVars
        (``performPolyExtrude``, ``createRenderNodeCB``) with the caller's
        values, without changing the preferences Maya saves. A var that did not
        exist before is removed again rather than left at the block's value.
        The restore is guarded -- logged, never raised (:meth:`teardown_guard`),
        so it cannot mask the body's own error.

        Parameters:
            values: ``{name: value}``; an int or bool is stored with
                ``intValue``, a float with ``floatValue``, a str with
                ``stringValue``.

        Raises:
            TypeError: A value is not an int, float or str, or a var already
                holds an array (a scalar would replace it). Nothing is set.

        Example:
            >>> with CoreUtils.temp_option_vars({"polyKeepFacetsGrouped": 0}):
            ...     mel.eval("PolyExtrude")
        """
        flags = {int: "intValue", float: "floatValue", str: "stringValue"}

        def flag(value):
            kind = int if isinstance(value, bool) else type(value)
            if kind not in flags:
                raise TypeError(f"optionVar value {value!r} is not int, float or str")
            return flags[kind]

        for value in values.values():
            flag(value)
        saved = {n: cmds.optionVar(q=n) for n in values if cmds.optionVar(exists=n)}
        arrays = [n for n, v in saved.items() if isinstance(v, list)]
        if arrays:
            raise TypeError(
                f"optionVars {arrays} hold arrays; a scalar would replace them"
            )
        try:
            for name, value in values.items():
                cmds.optionVar(**{flag(value): (name, value)})
            yield
        finally:
            with CoreUtils.teardown_guard(logging.getLogger(__name__), "optionVars"):
                for name in values:
                    if name in saved:
                        cmds.optionVar(**{flag(saved[name]): (name, saved[name])})
                    else:
                        cmds.optionVar(remove=name)

    @staticmethod
    def undoable(fn=None, *, name: str = "", suspend_refresh: bool = False):
        """A decorator to place a function into Maya's undo chunk.

        Everything the wrapped callable does collapses into ONE entry on the
        undo queue -- one Ctrl+Z reverts the whole operation, whether it was
        invoked from a UI slot or from a script. Chunks nest, so an operation
        that calls another stays a single entry.

        Parameters:
            fn: The callable to wrap. Omitted when the decorator is applied
                with arguments (``@undoable(suspend_refresh=True)``).
            name (str): Chunk name -- what Maya's Edit menu reads back as
                "Undo <name>". Default ``""`` leaves the chunk unnamed, so the
                menu keeps showing the operation's last command (the historic
                behavior). Pass a user-facing phrase ("Tube Rig: Remove") for
                an operation whose single undo step deserves to be legible.
            suspend_refresh (bool): Also hold the viewport still for the
                duration via :meth:`suspended_refresh`. For operations that
                issue enough ``cmds`` calls for per-command idle redraws to
                dominate their wall-clock cost (rig builds, teardowns, bulk
                renames); pair it with footer progress so the frozen viewport
                reads as *working*, not *hung*.

        Example:
            >>> @CoreUtils.undoable
            ... def simple(): ...
            >>> @CoreUtils.undoable(name="Tube Rig: Build", suspend_refresh=True)
            ... def bulk(): ...
        """

        def decorate(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                with contextlib.ExitStack() as stack:
                    stack.enter_context(CoreUtils.undo_chunk(name))
                    if suspend_refresh:
                        stack.enter_context(CoreUtils.suspended_refresh())
                    return func(*args, **kwargs)

            return wrapper

        return decorate(fn) if fn is not None else decorate

    @staticmethod
    def reparent(func: Callable) -> Callable:
        """A decorator to manage reparenting of Maya nodes before and after an operation."""

        @wraps(func)
        def wrapped(*args, **kwargs) -> Any:
            instance, node_args = ptk.parse_method_args(args)

            if not args or not args[0]:
                if instance:
                    return func(instance, *node_args, **kwargs)
                else:
                    return func(*node_args, **kwargs)

            mesh_nodes = []
            for arg in args[0]:
                arg_str = str(arg)
                if not cmds.objExists(arg_str):
                    raise ValueError(f"No valid Maya node found for the name: {arg}")
                mesh_nodes.append(arg_str)

            if not mesh_nodes:
                raise ValueError("No valid Maya nodes provided.")

            with CoreUtils._temp_reparent(mesh_nodes) as context:
                if instance:
                    context.result = func(instance, *node_args, **kwargs)
                else:
                    context.result = func(*node_args, **kwargs)
                return context.result

        return wrapped

    @staticmethod
    def confirm_existence(objects: List[str]) -> Tuple[List[str], List[str]]:
        """Confirms the existence of each object in the provided list in Maya."""
        existing = []
        non_existing = []

        for obj in objects:
            if cmds.objExists(str(obj)):
                existing.append(obj)
            else:
                non_existing.append(obj)

        return existing, non_existing

    @staticmethod
    def node_handles(nodes) -> list:
        """Rename-proof references to *nodes*, to be resolved after a renaming operation.

        A namespace merge, an import, or any clash-uniquifying rename invalidates
        captured name strings — and a stale one does not merely fail, it can resolve to
        whatever the uniquifier moved INTO that name. The returned ``MObjectHandle``\\ s
        track the nodes themselves, so :meth:`resolve_handles` always reports where they
        actually ended up. Names that do not resolve are skipped.
        """
        import maya.api.OpenMaya as om2

        handles = []
        for node in CoreUtils.as_strings(nodes):
            sel = om2.MSelectionList()
            try:
                sel.add(node)
            except RuntimeError:  # gone, or an ambiguous name
                continue
            handles.append(om2.MObjectHandle(sel.getDependNode(0)))
        return handles

    @staticmethod
    def resolve_handles(handles, drop_dead: bool = True) -> List[str]:
        """Current full path (DAG) / name (DG) for each :meth:`node_handles` handle.

        Nodes deleted since the handles were taken resolve to ``None``; *drop_dead*
        omits them rather than punching holes in the list.
        """
        import maya.api.OpenMaya as om2

        resolved = []
        for handle in handles:
            name = None
            if handle.isValid():
                obj = handle.object()
                name = (
                    om2.MFnDagNode(obj).fullPathName()
                    if obj.hasFn(om2.MFn.kDagNode)
                    else om2.MFnDependencyNode(obj).name()
                )
            if name or not drop_dead:
                resolved.append(name)
        return resolved

    @staticmethod
    def get_mfn_mesh(objects, api_version: int = 2):
        """Get MFnMesh function set(s) from transform or shape node(s).

        Returns:
            api_version=1: Generator yielding MFnMesh objects (API 1.0)
            api_version=2: Single MFnMesh (API 2.0) if a single object passed,
                           else a list of MFnMesh.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        if api_version == 1:
            import maya.OpenMaya as om

            shapes = NodeUtils.get_shape_node(
                cmds.ls(CoreUtils.as_strings(objects)) or []
            )
            if not isinstance(shapes, list):
                shapes = [shapes] if shapes else []

            selectionList = om.MSelectionList()
            for mesh in shapes:
                selectionList.add(str(mesh))

            def _generator():
                for i in range(selectionList.length()):
                    dagPath = om.MDagPath()
                    selectionList.getDagPath(i, dagPath)
                    yield om.MFnMesh(dagPath)

            return _generator()

        elif api_version == 2:
            import maya.api.OpenMaya as om2

            def _get_single(node):
                node = str(node)
                if cmds.objectType(node) == "transform":
                    # By path: another object of the same name has a shape of
                    # the same name.
                    shapes = cmds.listRelatives(
                        node, shapes=True, noIntermediate=True, fullPath=True
                    )
                    if shapes:
                        node = shapes[0]
                dag = om2.MGlobal.getSelectionListByName(node).getDagPath(0)
                return om2.MFnMesh(dag)

            if isinstance(objects, (list, tuple)):
                return [_get_single(obj) for obj in objects]
            else:
                return _get_single(objects)

        else:
            raise ValueError(f"api_version must be 1 or 2, got {api_version}")

    @staticmethod
    def get_array_type(array):
        """Determine the given element(s) type.

        For a bare string or int, returns "str" / "int" (legacy behavior).
        For an iterable (list / tuple / set / generator), inspects the first
        element via NodeUtils.get_type — so a list of component strings such
        as ``["cube.vtx[0]"]`` returns ``"vtx"`` rather than ``"str"``.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        if isinstance(array, str):
            return "str"
        if isinstance(array, int):
            return "int"

        try:
            o = ptk.make_iterable(array)[0]
        except IndexError:
            return ""

        return NodeUtils.get_type(o)

    @staticmethod
    def convert_array_type(lst, returned_type="str", flatten=False):
        """Convert the given element(s) to <obj>, 'str', or int values.

        Components are returned with their owning **shape** as the prefix
        (``cmds.ls`` keeps the transform name; this helper substitutes in the shape).
        """
        lst = cmds.ls(CoreUtils.as_strings(lst), flatten=flatten) or []
        if not lst:
            return []
        if isinstance(lst[0], int):
            return []

        # Normalize transform-prefixed components to shape-prefixed.
        def _to_shape_prefixed(comp: str) -> str:
            if "." not in comp:
                return comp
            node, rest = comp.split(".", 1)
            if not cmds.objExists(node):
                return comp
            try:
                if cmds.objectType(node) == "transform":
                    # fullPath=True keeps the prefix unique when leaf names
                    # collide (Maya allows duplicate shape leaf names under
                    # different DAG parents); the short form would later
                    # raise "No object matches name" on lookup.
                    shapes = (
                        cmds.listRelatives(
                            node,
                            shapes=True,
                            noIntermediate=True,
                            fullPath=True,
                        )
                        or []
                    )
                    if shapes:
                        return f"{shapes[0]}.{rest}"
            except Exception:
                pass
            return comp

        lst = [_to_shape_prefixed(c) for c in lst]

        if returned_type == "int":
            result = {}
            for c in lst:
                obj_list = cmds.ls(c, objectsOnly=True) or []
                if not obj_list:
                    continue
                obj = obj_list[0]
                num = c.split("[")[-1].rstrip("]")

                try:
                    if flatten:
                        componentNum = int(num)
                    else:
                        n = [int(n) for n in num.split(":")]
                        componentNum = tuple(n) if len(n) > 1 else n[0]

                    if obj in result:
                        result[obj].append(componentNum)
                    else:
                        result[obj] = [componentNum]
                except ValueError as error:
                    print(
                        f"# Error: {__file__} in convert_array_type\n#\tunable to convert {obj} {num} to int.\n#\t{error}"
                    )
                    break

            objects = set(cmds.ls(lst, objectsOnly=True) or [])
            if len(objects) == 1:
                flattened = ptk.flatten(result.values())
                result = ptk.remove_duplicates(flattened)

        elif returned_type == "str":
            result = list(map(str, lst))

        else:
            result = lst

        return result

    @staticmethod
    def get_parameter_mapping(node, cmd, parameters):
        """Query a specified Maya command and return a dict mapping parameters to their values."""
        cmd_fn = getattr(cmds, cmd)
        node_list = cmds.ls(str(node)) or []
        if not node_list:
            return {}
        node = node_list[0]
        return {p: cmd_fn(node, **{"q": True, p: True}) for p in parameters}

    @staticmethod
    def set_parameter_mapping(node, cmd, parameters):
        """Apply a set of parameter values to a specified Maya node using a given Maya command."""
        cmd_fn = getattr(cmds, cmd)
        node_list = cmds.ls(str(node)) or []
        if not node_list:
            return
        node = node_list[0]
        for p, v in parameters.items():
            cmd_fn(node, **{p: v})

    @classmethod
    def build_mesh_similarity_mapping(
        cls,
        source,
        target,
        tolerance: float = 0.1,
    ) -> dict:
        """Build a mapping of source meshes to target meshes based on geometric similarity."""
        from mayatk.node_utils._node_utils import NodeUtils

        source_group = NodeUtils.get_unique_children(source)
        target_group = NodeUtils.get_unique_children(target)

        mapping = {}
        for source_child in source_group:
            highest_similarity = 0
            best_match = None
            for target_child in target_group:
                similarity = cls._calculate_mesh_similarity(source_child, target_child)
                if similarity > highest_similarity and similarity >= tolerance:
                    highest_similarity = similarity
                    best_match = target_child

            if best_match:
                # leaf_name (namespace preserved), not short_name (namespace
                # stripped) -- these values are fed straight into
                # cmds.transferAttributes by UvUtils.transfer_uvs, and a
                # namespaced node (e.g. "ns:mesh") is unresolvable by cmds
                # once its namespace prefix is stripped off.
                mapping[CoreUtils.leaf_name(source_child)] = CoreUtils.leaf_name(
                    best_match
                )

        return mapping

    @staticmethod
    def get_mel_globals(keyword=None, ignore_case=True):
        """Get global MEL variables."""
        env_listing = mel.eval("env") or []
        if isinstance(env_listing, str):
            env_listing = env_listing.split()
        variables = [
            v
            for v in sorted(env_listing)
            if not keyword
            or (
                v.count(keyword)
                if not ignore_case
                else v.lower().count(keyword.lower())
            )
        ]
        return variables

    @staticmethod
    def reorder_objects(objects=None, method="name", reverse=False):
        """Reorder a given set of objects using various sorting methods."""
        if objects is None:
            obj_list = cmds.ls(selection=True, flatten=True) or []
            if not obj_list:
                cmds.warning("No objects provided and nothing selected.")
                return []
        else:
            obj_list = cmds.ls(CoreUtils.as_strings(objects), flatten=True) or []

        if not obj_list:
            cmds.warning("No valid objects to reorder.")
            return []

        if method == "name":
            sorted_objs = sorted(obj_list, key=CoreUtils.leaf_name)

        elif method == "hierarchy":

            def get_hierarchy_depth(obj):
                long_paths = cmds.ls(obj, long=True) or [obj]
                return long_paths[0].count("|")

            sorted_objs = sorted(obj_list, key=get_hierarchy_depth)

        elif method in ["x", "y", "z"]:
            axis_map = {"x": 0, "y": 1, "z": 2}
            axis_index = axis_map[method]

            def get_position(obj):
                try:
                    pos = cmds.xform(obj, q=True, ws=True, t=True) or [0, 0, 0]
                    return pos[axis_index]
                except Exception:
                    return 0

            sorted_objs = sorted(obj_list, key=get_position)

        elif method == "distance":

            def get_distance(obj):
                try:
                    pos = cmds.xform(obj, q=True, ws=True, t=True) or [0, 0, 0]
                    return (pos[0] ** 2 + pos[1] ** 2 + pos[2] ** 2) ** 0.5
                except Exception:
                    return 0

            sorted_objs = sorted(obj_list, key=get_distance)

        elif method == "volume":

            def get_volume(obj):
                try:
                    bb = cmds.exactWorldBoundingBox(obj)
                    return (bb[3] - bb[0]) * (bb[4] - bb[1]) * (bb[5] - bb[2])
                except Exception:
                    return 0

            sorted_objs = sorted(obj_list, key=get_volume)

        elif method == "vertex_count":

            def get_vertex_count(obj):
                try:
                    shapes = []
                    if cmds.objectType(obj) == "transform":
                        shapes = (
                            cmds.listRelatives(obj, shapes=True, noIntermediate=True)
                            or []
                        )
                    elif cmds.nodeType(obj) in ("mesh", "nurbsCurve", "nurbsSurface"):
                        shapes = [obj]

                    if shapes:
                        shape = shapes[0]
                        node_type = cmds.nodeType(shape)
                        if node_type == "mesh":
                            return cmds.polyEvaluate(shape, vertex=True) or 0
                        elif node_type == "nurbsCurve":
                            spans = cmds.getAttr(f"{shape}.spans")
                            degree = cmds.getAttr(f"{shape}.degree")
                            form = cmds.getAttr(f"{shape}.form")
                            # form 2 = closed, form 0/1 = open/periodic open
                            return spans + degree if form != 2 else spans
                        elif node_type == "nurbsSurface":
                            # numCVsInU = spansU + degreeU
                            spans_u = cmds.getAttr(f"{shape}.spansU") or 0
                            spans_v = cmds.getAttr(f"{shape}.spansV") or 0
                            degree_u = cmds.getAttr(f"{shape}.degreeU") or 0
                            degree_v = cmds.getAttr(f"{shape}.degreeV") or 0
                            return (spans_u + degree_u) * (spans_v + degree_v)
                    return 0
                except Exception:
                    return 0

            sorted_objs = sorted(obj_list, key=get_vertex_count)

        elif method == "random":
            import random

            sorted_objs = list(obj_list)
            random.shuffle(sorted_objs)

        elif method == "creation_time":

            def get_creation_time(obj):
                try:
                    uuids = cmds.ls(obj, uuid=True) or []
                    return uuids[0] if uuids else ""
                except Exception:
                    return ""

            sorted_objs = sorted(obj_list, key=get_creation_time)

        else:
            cmds.warning(f"Unknown sorting method: '{method}'. Using 'name' instead.")
            sorted_objs = sorted(obj_list, key=CoreUtils.leaf_name)

        if reverse:
            sorted_objs = sorted_objs[::-1]

        return sorted_objs

    @staticmethod
    def as_strings(nodes) -> List[str]:
        """Coerce a node-or-iterable-of-nodes to a list of plain DAG-path strings.

        Single string / non-container input is wrapped in a one-element list.
        Drops empty entries; preserves order.

        Note: only ``list`` / ``tuple`` / ``set`` are treated as containers — never
        duck-typed via ``__iter__``. ``cmds.*`` always returns a ``list`` or
        ``None``, so this is sufficient and avoids accidentally iterating a single
        string into characters or a node-like object into something nonsensical.
        """
        if nodes is None:
            return []
        if isinstance(nodes, (list, tuple, set)):
            return [str(n) for n in nodes if n is not None and str(n)]
        return [str(nodes)] if str(nodes) else []

    @staticmethod
    def short_name(node) -> str:
        """Leaf name with namespace stripped: ``"|grp|ns:obj"`` -> ``"obj"``."""
        return str(node).split("|")[-1].split(":")[-1]

    @staticmethod
    def leaf_name(node) -> str:
        """Leaf name with namespace preserved: ``"|grp|ns:obj"`` -> ``"ns:obj"``."""
        return str(node).split("|")[-1]

    @staticmethod
    def is_clash_variant(candidate: str, want: str) -> bool:
        """Whether *candidate* is *want*, or the name Maya gives a node that
        clashes with it: a trailing number raised (``Crate01`` -> ``Crate02``;
        ``ChairFBXASC046`` -> ``ChairFBXASC047``, an escape code's digits too)
        or, where *want* ends in none, a number appended (``Box`` -> ``Box1``).

        Example:
            >>> CoreUtils.is_clash_variant("Crate02", "Crate01")
            True
        """
        if candidate == want:
            return True
        stem = want.rstrip("0123456789")
        tail = candidate[len(stem) :]
        if not (candidate.startswith(stem) and tail.isascii() and tail.isdigit()):
            return False
        number = want[len(stem) :]
        return not number or int(tail) > int(number)


# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    pass

# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------
