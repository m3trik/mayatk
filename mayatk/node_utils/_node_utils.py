# !/usr/bin/python
# coding=utf-8
import contextlib
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

try:
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    cmds = None
    mel = None
import pythontk as ptk

# from this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.core_utils.undo_recorder import UndoRecorder
from mayatk.node_utils.attributes._attributes import Attributes


class _AssemblyHandle(str):
    """A ``str`` subclass for an assembly node that retains a small legacy-compatible API.

    Returned by :meth:`NodeUtils.create_assembly`.  It behaves as the assembly
    transform's name everywhere a string is expected (``cmds.*`` calls,
    f-strings, ``.startswith``, etc.) and exposes ``.addChild`` /
    ``.children`` to mirror the legacy helper that callers used.
    """

    def addChild(self, child):
        cmds.parent(str(child), str(self))

    def children(self):
        return cmds.listRelatives(str(self), children=True, fullPath=True) or []


class NodeUtils(ptk.HelpMixin):
    """ """

    # -------------------------------------------------------------------------
    # Type Classification
    # -------------------------------------------------------------------------

    #: Maya's shadeable/renderable shape types -- what "geometry" means to
    #: ``cmds.ls -type``, to a shading engine, and to ``cmds.displaySurface``
    #: (which raises "No surfaces selected" on anything else). Note "geometry"
    #: itself is NOT a queryable ``ls`` type; it silently returns [].
    SURFACE_TYPES = ("mesh", "nurbsSurface", "subdiv")

    @classmethod
    def get_type(cls, objects: Union[str, Any, List[Any]]) -> Union[str, List[str]]:
        """Get the object type as a string.

        Returns:
            (str/list) The node type. A list is always returned when 'objects' is given as a list.
        """
        from mayatk import Components

        types = []
        for obj in cmds.ls(CoreUtils.as_strings(objects)) or []:
            if cls.is_group(obj):
                typ = "group"
            elif cls.is_locator(obj):
                typ = "locator"
            elif cls.is_mesh(obj):
                typ = "mesh"
            else:
                typ = Components.get_component_type(obj)
            if not typ:
                typ = cmds.objectType(obj)
            types.append(typ)

        return ptk.format_return(types, objects)

    @staticmethod
    def get_inherited_types(node: str) -> List[str]:
        """Get the inheritance hierarchy for a node type."""
        try:
            inherited = cmds.nodeType(str(node), inherited=True) or []
            return [t.lower() for t in inherited]
        except Exception:
            return []

    @classmethod
    def is_mesh(cls, objects, filter: bool = False):
        """Return True for each object that is a transform node with a mesh shape child.

        Returns:
            (bool/list) A list of booleans indicating whether each object is a mesh.
            If 'filter' is True, returns a list of objects that are meshes.
        """
        objs = cmds.ls(CoreUtils.as_strings(objects), transforms=True) or []
        result = []
        for obj in objs:
            shapes = cls.get_shapes(obj, no_intermediate=True)
            is_mesh = bool(shapes) and any(cmds.objectType(s) == "mesh" for s in shapes)
            result.append(is_mesh)
        if filter:
            return [obj for obj, is_mesh in zip(objs, result) if is_mesh]
        return ptk.format_return(result, objects)

    @staticmethod
    def is_locator(objects, filter: bool = False):
        """Determine if each of the given object(s) is a locator."""
        objs = cmds.ls(CoreUtils.as_strings(objects), transforms=True) or []
        locator_shapes = cmds.ls(type="locator") or []
        locator_transforms = set(
            cmds.listRelatives(locator_shapes, parent=True, path=True) or []
        )
        result = [obj in locator_transforms for obj in objs]
        if filter:
            return [obj for obj, is_loc in zip(objs, result) if is_loc]
        return ptk.format_return(result, objects)

    @staticmethod
    def is_group(objects, filter: bool = False):
        """Determine if each of the given object(s) is a group.

        A "group" is a transform with no shape children.
        """
        objs = cmds.ls(CoreUtils.as_strings(objects)) or []
        result = []
        for n in objs:
            try:
                is_transform = cmds.objectType(n) == "transform"
                # NOTE: ``noIntermediate=True`` so that orig (intermediate)
                # shapes don't make a group look like geometry.
                shapes = cmds.listRelatives(n, shapes=True, noIntermediate=True) or []
                q = is_transform and not shapes
            except Exception:
                q = False
            result.append(q)
        if filter:
            return [obj for obj, is_grp in zip(objs, result) if is_grp]
        return ptk.format_return(result, objects)

    @classmethod
    def is_geometry(cls, objects, filter: bool = False):
        """Return True for each object that has a shape node and is not a group."""
        objs = cmds.ls(CoreUtils.as_strings(objects), transforms=True) or []
        result = []
        for obj in objs:
            shapes = cls.get_shapes(obj, no_intermediate=True)
            result.append(cmds.objectType(obj) == "transform" and bool(shapes))
        if filter:
            return [obj for obj, is_geom in zip(objs, result) if is_geom]
        return ptk.format_return(result, objects)

    @staticmethod
    def _test_nodes(objects, test: Callable[[str], Any], filter: bool = False):
        """Whether each node passes *test*, or with *filter* the nodes that do.

        A node *test* raises for (one that is gone) does not pass.

        Returns:
            (bool/list) One bool for one node; a list for a list or tuple, and for a
            name that matches none or several.
        """
        nodes = CoreUtils.as_strings(objects)
        if not isinstance(objects, list):
            nodes = cmds.ls(nodes, flatten=True) or []
        result = []
        for node in nodes:
            try:
                result.append(bool(test(node)))
            except Exception:
                result.append(False)
        if filter:
            return [node for node, passed in zip(nodes, result) if passed]
        single = len(result) == 1 and not isinstance(objects, (list, tuple))
        return result[0] if single else result

    @staticmethod
    def is_constraint(objects, filter: bool = False):
        """Determine if each object inherits from Maya's constraint base type."""
        return NodeUtils._test_nodes(
            objects, lambda n: "constraint" in NodeUtils.get_inherited_types(n), filter
        )

    @staticmethod
    def is_expression(objects, filter: bool = False):
        """Determine if each object is a Maya expression node."""
        return NodeUtils._test_nodes(
            objects, lambda n: cmds.nodeType(n) == "expression", filter
        )

    @staticmethod
    def is_ik_effector(objects, filter: bool = False):
        """Determine if each object is an IK effector node."""
        return NodeUtils._test_nodes(
            objects, lambda n: cmds.nodeType(n) == "ikEffector", filter
        )

    @staticmethod
    def is_driven_key_curve(objects, filter: bool = False):
        """Determine if each animCurve is a driven key (has input connection)."""
        return NodeUtils._test_nodes(
            objects,
            lambda n: cmds.listConnections(
                f"{n}.input", source=True, destination=False
            ),
            filter,
        )

    @staticmethod
    def is_muted(objects, filter: bool = False):
        """Determine if each node is muted/disabled via nodeState attribute."""
        return NodeUtils._test_nodes(
            objects,
            lambda n: cmds.attributeQuery("nodeState", node=n, exists=True)
            and cmds.getAttr(f"{n}.nodeState") != 0,
            filter,
        )

    @staticmethod
    def is_motion_path(objects, filter: bool = False):
        """Determine if each object is a motionPath node."""
        return NodeUtils._test_nodes(
            objects, lambda n: cmds.nodeType(n) == "motionPath", filter
        )

    @staticmethod
    def is_ik_handle(objects, filter: bool = False):
        """Determine if each object is an ikHandle node."""
        return NodeUtils._test_nodes(
            objects, lambda n: cmds.nodeType(n) == "ikHandle", filter
        )

    @staticmethod
    def get_constraint_targets(constraint: str) -> list:
        """The transforms a constraint FOLLOWS -- its ``targetList``.

        Asked of the constraint's own command (``parentConstraint -q
        -targetList`` and its siblings); a constraint type without one falls
        back to the sources of its ``target`` compound. Neither answer
        includes the constrained node (the constraint reads its pivots and
        parent matrix, so it is a transform-typed source too) nor the
        constraint itself (its weight plugs feed its own ``target``
        compound) -- both of which the old two-query form returned, which
        poisoned any proof of a target's staticness (their inputs are the
        constraint).

        Returns:
            Target node names in target order; empty for a non-constraint
            or a missing node.
        """
        constraint = str(constraint)
        if not cmds.objExists(constraint):
            return []
        command = getattr(cmds, cmds.nodeType(constraint), None)
        if command is not None:
            try:
                return list(command(constraint, query=True, targetList=True) or [])
            except (RuntimeError, TypeError):
                pass
        try:
            sources = (
                cmds.listConnections(
                    f"{constraint}.target", source=True, destination=False
                )
                or []
            )
        except (RuntimeError, ValueError):
            return []
        return [n for n in dict.fromkeys(sources) if n != constraint]

    # -------------------------------------------------------------------------
    # Hierarchy
    # -------------------------------------------------------------------------

    @classmethod
    def get_groups(cls, empty=False):
        """Get all groups in the scene."""
        transforms = cmds.ls(type="transform") or []

        groups = []
        for t in transforms:
            if cls.is_group(t):
                if empty:
                    children = cmds.listRelatives(t, children=True)
                    if children:
                        continue
                groups.append(t)

        return groups

    @staticmethod
    def get_parent(node, all=False, full_path=False, type="transform"):
        """Return the parent of *node*.

        Parameters:
            all (bool): If True, return the full ancestor chain by splitting the
                long path. ``type`` is ignored in this mode.
            full_path (bool): When True, return the parent's full DAG path.
            type (str|None): Only return a parent of this node type. Pass
                ``None`` to return the immediate parent regardless of type.
        """
        node = str(node)
        if all:
            objects = cmds.ls(node, l=True) or []
            return objects[0].split("|") if objects else []

        kwargs = {"parent": True, "fullPath": full_path, "path": not full_path}
        if type is not None:
            kwargs["type"] = type
        parents = cmds.listRelatives(node, **kwargs) or []
        return parents[0] if parents else None

    @staticmethod
    def get_children(node, type="transform", full_path=False):
        """List the children of *node*.

        Parameters:
            type (str|None): Filter children by node type. ``None`` returns
                children of any type.
            full_path (bool): When True, return full DAG paths.
        """
        kwargs = {"children": True, "fullPath": full_path, "path": not full_path}
        if type is not None:
            kwargs["type"] = type
        return cmds.listRelatives(str(node), **kwargs) or []

    @classmethod
    def get_shapes(
        cls, node, no_intermediate=True, full_path=True, descend=False, type=None
    ):
        """Return the shape(s) associated with *node* -- flexible about input.

        Accepts whatever you have:
          * a **transform** -> its shape children,
          * a **shape** -> itself (so callers never have to pre-resolve),
          * a **component** (e.g. ``pCube1.f[0]``) -> the owning node's shapes,
          * an **iterable** of any of the above -> their union, resolved in one
            pass (a fixed handful of ``cmds`` calls however many are given).

        Parameters:
            node: A node, a component, or an iterable of them.
            no_intermediate (bool): Drop orig (intermediate) shapes.
            full_path (bool): Return full DAG paths.
            descend (bool): Also resolve GROUPS -- a transform carrying no
                SURFACE shape of its own contributes every shape beneath it
                (a locator or curve control counts as a group: its shape is
                not geometry). Production scenes nest geometry several
                transforms deep and an artist picks the group in the Outliner,
                not the mesh buried inside it. Off by default: the historical
                contract is direct children only, and a caller running its own
                hierarchy walk would double up. The gate is per node, so
                geometry parented under geometry still yields exactly its own
                shape and nothing below it.
            type (str|None): Keep only shapes of this node type (e.g. ``"mesh"``).
                Applied as the LAST step so it filters every branch -- direct
                children, an input that is already a shape, and descendants
                alike. ``None`` keeps every shape.

        Returns:
            list: Shapes, order-preserved and de-duplicated (never ``None``).
        """
        # tolerate a component/attribute suffix on any input
        nodes = [str(n).split(".")[0] for n in ptk.make_iterable(node)]
        if not nodes:  # cmds treats an empty list as "no objects", not "all"
            return []

        shapes = (
            cmds.listRelatives(
                nodes,
                shapes=True,
                noIntermediate=no_intermediate,
                fullPath=full_path,
                path=not full_path,
            )
            or []
        )
        # listRelatives finds nothing when an input is already a shape -- add
        # those. Unioned rather than used as an else-fallback so a MIXED list
        # resolves in one pass; for a single input only one of the two can ever
        # be non-empty, so the single-node contract is unchanged.
        own = cmds.ls(nodes, shapes=True, long=full_path) or []
        if no_intermediate:
            own = [s for s in own if not cls.is_intermediate(s)]
        shapes += own

        if descend:
            # Identity test on FULL paths regardless of *full_path* -- a short
            # name is ambiguous, and this never leaves the method.
            #
            # Only a SURFACE shape makes its transform "geometry" here. A rig
            # control -- the LOC of a ``GRP > LOC > GEO`` locator rig, a curve
            # control -- carries a shape of its own too, but one no shading
            # engine can ever bind, and treating it as geometry stopped the
            # walk one level above the mesh it drives (measured: a highlight
            # keyed on a production ``*_LOC`` found "no bindable materials"
            # with the GEO sitting right beneath it). ``surfaceShape`` is the
            # ancestor every shadeable shape shares -- mesh, NURBS, subdiv and
            # fluid alike -- and locators, curves, cameras and lights are not
            # under it.
            shape_parents = set(
                cmds.listRelatives(
                    [
                        shape
                        for shape in shapes
                        if "surfaceShape"
                        in (cmds.nodeType(shape, inherited=True) or [])
                    ],
                    parent=True,
                    fullPath=True,
                )
                or []
            )
            groups = [
                t
                for t in cmds.ls(nodes, type="transform", long=True) or []
                if t not in shape_parents
            ]
            if groups:
                # ``shapes=True`` returns NOTHING paired with ``allDescendents``
                # (measured), so the transform/shape mix it does return is
                # filtered with ``ls -shapes`` -- NOT with a surface-type list,
                # which would silently drop a shaded non-surface (a fluidShape
                # takes a shading engine; measured) that the direct-child branch
                # above accepts. ``noIntermediate`` IS honored here (measured
                # on a deformed mesh's orig shape).
                descendants = (
                    cmds.listRelatives(
                        groups,
                        allDescendents=True,
                        noIntermediate=no_intermediate,
                        fullPath=True,
                    )
                    or []
                )
                if descendants:
                    shapes += cmds.ls(descendants, shapes=True, long=full_path) or []

        # A plain dedupe is exact here: the branches agree on spelling, because
        # ``ls(long=False)`` returns the same minimal-unique path that
        # ``listRelatives(path=True)`` does -- for an ambiguous leaf name both
        # give 'grpA|cube|cubeShape', not a bare short name (measured).
        shapes = list(dict.fromkeys(shapes))
        if type is not None and shapes:
            shapes = cmds.ls(shapes, type=type, long=full_path) or []
        return shapes

    @classmethod
    def get_shape(cls, node, no_intermediate=True, full_path=True, descend=False):
        """Return the first shape for a transform / shape / component, or ``None``."""
        shapes = cls.get_shapes(
            node,
            no_intermediate=no_intermediate,
            full_path=full_path,
            descend=descend,
        )
        return shapes[0] if shapes else None

    @staticmethod
    def at_or_beneath(paths) -> Callable[[str], bool]:
        """A test of a full DAG path: whether it is one of *paths* (full too), or
        beneath one, as a group stands for all it holds."""
        paths = set(paths)

        def held(path: str) -> bool:
            while path:
                if path in paths:
                    return True
                path = path.rpartition("|")[0]
            return False

        return held

    @staticmethod
    def is_intermediate(shape):
        """Return True if *shape* is an intermediate (orig) shape."""
        try:
            return bool(cmds.getAttr(f"{shape}.intermediateObject"))
        except Exception:
            return False

    @staticmethod
    def node_is(node, type_name):
        """Return True if ``cmds.objectType(node)`` matches *type_name* exactly."""
        return cmds.objectType(str(node)) == type_name

    @staticmethod
    def resolve_transforms(objects) -> Dict[str, str]:
        """The objects a pick stands for: ``{transform by long path: what was given for it}``.

        A component or a shape stands for its transform, given once however many of them are picked;
        a name that is gone stands for nothing.

        Example:
            NodeUtils.resolve_transforms(["box.f[0:3]", "box.f[7]"])   # {"|box": "box.f[0:3]"}
        """
        found: Dict[str, str] = {}
        for given in CoreUtils.as_strings(objects):
            for node in cmds.ls(given, objectsOnly=True, long=True) or []:
                if cmds.objectType(node, isAType="shape"):
                    node = node.rpartition("|")[0]
                found.setdefault(node, given)
        return found

    @staticmethod
    def list_transforms(objects=None, **ls_kwargs):
        """Transforms whose shapes match the given ``cmds.ls`` criteria.

        Replacement for ``pm.listTransforms`` — runs ``cmds.ls`` with the
        provided kwargs and walks each result up to its transform parents,
        de-duplicating while preserving order.

        EVERY parent, not just the first. An instanced shape is ONE node worn
        by MANY transforms, so a shape-typed ``ls`` reports it once however
        many instances exist; taking ``parents[0]`` enumerated an instanced
        scene at a fraction of its real size, with every entry sitting at
        instance 0's world position (measured on a production set-dressing
        scene: 46 source meshes came back as 9). ``path=True`` rather than
        ``fullPath=True`` is
        deliberate — a shape with a single parent returns the same short name
        under ``allParents`` as it did under ``parent``, nested or not, so no
        existing caller's spelling changes; the path only widens where
        instancing makes a short name ambiguous.

        ``visible=True`` among *ls_kwargs* is re-applied PER PATH, because
        ``cmds.ls`` filters shapes while Maya's visibility is inherited down
        the transform chain: without that, a hidden instance would ride in on
        its visible twin's shape. The check delegates to
        :meth:`mayatk.DisplayUtils.is_visible`, the primitive that exists so
        two callers cannot disagree about what visible means -- but with
        ``consider_templated_visible=True``, because ``ls -visible`` does NOT
        drop a templated object (it is still drawn, merely unselectable). The
        gap being closed here is inherited visibility, and re-applying that
        primitive's default would quietly widen the caller's flag into
        "visible AND not templated".
        """
        nodes = (
            cmds.ls(objects, **ls_kwargs)
            if objects is not None
            else cmds.ls(**ls_kwargs)
        ) or []

        # Deferred: display_utils imports this module at module scope.
        keep = None
        if ls_kwargs.get("visible"):
            from mayatk.display_utils._display_utils import DisplayUtils

            def keep(path):
                return DisplayUtils.is_visible(path, consider_templated_visible=True)

        seen = set()
        transforms = []
        for node in nodes:
            if cmds.nodeType(node) == "transform":
                parents = [node]
            else:
                parents = cmds.listRelatives(node, allParents=True, path=True) or []
            for xform in parents:
                if not xform or xform in seen:
                    continue
                if keep is not None and not keep(xform):
                    continue
                seen.add(xform)
                transforms.append(xform)
        return transforms

    @staticmethod
    def expand_sets(objects: Union[str, object, List[Union[str, object]]]) -> List[str]:
        """*objects* with every object set replaced by its members.

        A set stands for what is in it, as a group does for its descendants:
        an Outliner-selected bake set reaches a caller as the set node, which
        carries none of the DAG attributes the caller goes on to read. Nested
        sets are walked, each once; a shading group is a set too. Every other
        node -- a component included -- passes through as given, in order.

        Parameters:
            objects: Node names (or objects that stringify to them), sets
                among them.

        Returns:
            The names, each set replaced in place by its members (as
            ``cmds.sets`` names them).
        """
        names = CoreUtils.as_strings(objects)
        if not names:
            return []
        # One batched type query; the walk below keeps the argument order
        # (a batched ``ls`` hands names back in ITS order, not the caller's).
        sets = set(cmds.ls([n.split(".")[0] for n in names], type="objectSet") or [])
        if not sets:
            return list(names)
        result: List[str] = []
        visited: set = set()

        def walk(items):
            for name in items:
                if name.split(".")[0] not in sets:
                    result.append(name)
                    continue
                if name in visited:
                    continue
                visited.add(name)
                members = cmds.sets(name, query=True) or []
                sets.update(cmds.ls(members, type="objectSet") or [])
                walk(members)

        walk(names)
        return result

    @classmethod
    def get_unique_children(cls, objects):
        """Retrieves a unique list of objects' children (if any) in the scene, excluding the groups themselves.

        Components resolve to their owning node -- "the children of a face" is
        meaningless, and callers fed a live component selection would otherwise
        get back names like ``|pCube1.f[0]`` that no node-level command accepts.

        Object sets expand to their members, for the same reason groups expand
        to their leaves: a set node carries none of the DAG attributes callers
        go on to read (an outliner-selected ``objectSet`` reaching a caller as
        itself raised "No object matches name: <set>.visibility").
        """

        def expand(names, final, visited):
            # Strip the component suffix BEFORE ``ls``, and de-duplicate: an
            # expanded range like ``f[0:5000]`` is 5001 names for one node, and
            # resolving it 5001 times only to collapse it back is pure waste.
            # One name per call, not one batched call -- ``ls`` hands a batch
            # back in ITS order, not the argument order, which would scramble
            # the caller-visible order this helper promises below.
            for name in list(dict.fromkeys(n.split(".")[0] for n in names)):
                for obj in cmds.ls(name, long=True) or []:
                    # Two sets can share a subtree -- walk it once, so a wide
                    # membership graph doesn't re-expand the same group N times.
                    if obj in visited:
                        continue
                    if cls.is_group(obj):
                        visited.add(obj)
                        expand(
                            cmds.listRelatives(
                                obj, children=True, type="transform", fullPath=True
                            )
                            or [],
                            final,
                            visited,
                        )
                    else:
                        final[obj] = None

        # dict, not set -- callers key display/transfer decisions off the first
        # element, so the de-duplication must not scramble the order the walk
        # met the leaves in (argument order, then hierarchy order for a group;
        # a set's members arrive in Maya's own order and have none to keep).
        final = {}
        expand(cls.expand_sets(objects), final, set())

        return list(final)

    @staticmethod
    def get_transform_node(
        nodes, returned_type="obj", attributes=False, inc=[], exc=[]
    ):
        """Get transform node(s) or node attributes.

        Returns:
            (str/list) Transform node(s) or node attributes.
        """
        result = []
        for node in cmds.ls(CoreUtils.as_strings(nodes), long=True, flatten=True) or []:
            try:
                # Strip component suffix (e.g. ".vtx[0]") to query the node.
                base = node.split(".")[0]
                node_type = cmds.objectType(base)
                # Any transform -- a joint, an IK handle, a constraint -- is
                # its own transform node: an exact-type check sent a joint to
                # the history walk below, which answers its PARENT.
                if cmds.objectType(base, isAType="transform"):
                    long_paths = cmds.ls(base, long=True) or [base]
                    result.append(long_paths[0])
                elif node_type == "mesh":
                    parent = cmds.listRelatives(
                        base, parent=True, type="transform", fullPath=True
                    )
                    if parent:
                        result.extend(parent)
                else:
                    history = cmds.listHistory(base, future=True) or []
                    connected_transforms = (
                        cmds.listRelatives(
                            history, parent=True, type="transform", fullPath=True
                        )
                        or []
                    )
                    if connected_transforms:
                        result.extend(connected_transforms)
            except Exception as e:
                cmds.warning(f"get_transform_node: skipped '{node}': {e}")
                continue

        result = list(set(result))

        if attributes:
            result = cmds.listAttr(result, read=True, hasData=True) or []

        if not attributes:
            result = CoreUtils.convert_array_type(
                result, returned_type=returned_type, flatten=True
            )
        result = ptk.filter_list(result, inc, exc)

        if attributes:
            return result

        return ptk.format_return(result, nodes)

    @classmethod
    def get_shape_node(
        cls,
        nodes,
        returned_type="obj",
        attributes=False,
        inc=[],
        exc=[],
        no_intermediate=True,
    ):
        """Get shape node(s) or node attributes.

        Each input resolves through :meth:`get_shapes` (a transform, a shape or
        a component); a construction-history (DG) node resolves to the shapes
        downstream of it.

        Parameters:
            nodes: Node(s) to resolve.
            returned_type (str): Passed to ``CoreUtils.convert_array_type``.
            attributes (bool): Return the shapes' readable attributes instead.
            inc (list): ``ptk.filter_list`` include patterns.
            exc (list): ``ptk.filter_list`` exclude patterns.
            no_intermediate (bool): Drop orig (intermediate) shapes. False also
                returns them, after the live shape (DAG order).

        Returns:
            (str/list) Shape node(s), or attribute names when ``attributes``.
        """
        result = []
        nodes_long = cmds.ls(CoreUtils.as_strings(nodes), long=True, objectsOnly=True)
        for node in nodes_long or []:
            shapes = cls.get_shapes(node, no_intermediate=no_intermediate)
            if not shapes and "dagNode" not in cmds.nodeType(node, inherited=True):
                # Full paths throughout: a leaf name re-resolved by ``ls`` matches
                # every same-named node in the scene.
                future = cmds.listHistory(node, future=True) or []
                shapes = cls.get_shapes(
                    cmds.ls(future, shapes=True, long=True) or [],
                    no_intermediate=no_intermediate,
                )
            result.extend(shapes)

        if attributes:
            result = cmds.listAttr(result, read=True, hasData=True) or []

        if not attributes:
            result = CoreUtils.convert_array_type(
                result, returned_type=returned_type, flatten=True
            )
        result = ptk.filter_list(result, inc, exc)

        # Order-preserving dedupe. A bare `set` here made the order str-hash order,
        # so it varied PER PROCESS: a caller taking `[0]` off a deformed mesh (two
        # shapes -- the live one and its orig) got a different shape run to run,
        # which is a coin flip that reads as a scene problem, not a code one.
        # DAG order puts the renderable shape first, which is what `[0]` means.
        if attributes:
            return list(dict.fromkeys(result))

        return ptk.format_return(list(dict.fromkeys(result)), nodes)

    @staticmethod
    def get_history_node(nodes, returned_type="obj", attributes=False, inc=[], exc=[]):
        """Get history node(s) or node attributes."""
        result = []
        for node in cmds.ls(CoreUtils.as_strings(nodes), long=True, flatten=True) or []:
            shapes = (
                cmds.listRelatives(node, children=True, shapes=True, fullPath=True)
                or []
            )
            history = []
            try:
                conns = (
                    cmds.listConnections(shapes, source=True, destination=False) or []
                )
                if conns:
                    history = [conns[-1]]
            except Exception:
                pass
            if not history:
                try:
                    h = cmds.listHistory(node) or []
                    if h:
                        history = [h[-1]]
                except Exception as error:
                    cmds.warning(f"get_history_node: skipped '{node}': {error}")
                    continue
            result.extend(history)

        if attributes:
            result = cmds.listAttr(result, read=True, hasData=True) or []

        if not attributes:
            result = CoreUtils.convert_array_type(
                result, returned_type=returned_type, flatten=True
            )
        result = ptk.filter_list(result, inc, exc)
        return ptk.format_return(list(set(result)), nodes)

    #: Deformer types that a history cleanup must never take with it. Every
    #: Maya deformer derives from ``geometryFilter``, so the base type is the
    #: whole set in one check. ``tweak`` is excluded deliberately: it derives
    #: from ``geometryFilter`` too, but ANY component nudge makes one, so
    #: treating it as a deformer would leave stale tweaks on ordinary meshes
    #: that a plain Delete History has always cleared.
    DEFORMER_BASE_TYPE: str = "geometryFilter"
    NON_DEFORMER_FILTERS: Tuple[str, ...] = ("tweak",)

    @classmethod
    def get_deformers(cls, obj) -> List[str]:
        """Deformers driving *obj* (skinCluster, blendShape, lattice, …).

        Excludes ``tweak`` — see :attr:`NON_DEFORMER_FILTERS`. Returns an
        empty list for a missing node or one with no deformation, so callers
        can use it as the "is this rigged?" test directly.
        """
        node = str(obj)
        if not node or not cmds.objExists(node):
            return []
        history = cmds.listHistory(node) or []
        found = cmds.ls(history, type=cls.DEFORMER_BASE_TYPE) or []
        return [n for n in found if cmds.nodeType(n) not in cls.NON_DEFORMER_FILTERS]

    @classmethod
    def get_input_shape(cls, mesh) -> Optional[str]:
        """The INPUT (intermediate) shape of a deformed mesh, else its renderable one.

        The surface a geometry write must land on for a deformer stack to
        carry it through: the visible shape of a deformed mesh is regenerated
        from this one on every DG evaluation, so anything written straight
        into it is transient. Returns None when *mesh* has no shape.

        Picks the intermediate that actually FEEDS the deformer chain, not
        simply the first one in DAG order — a mesh can carry more than one
        (an orig shape orphaned by a deleted deformer, a fork from
        ``_fork_orig_shape``), and writing into the wrong one lands the data
        nowhere visible with no error to show for it.
        """
        shapes = cmds.listRelatives(str(mesh), shapes=True, fullPath=True) or []
        intermediates = [s for s in shapes if cmds.getAttr(f"{s}.intermediateObject")]
        for shape in intermediates:
            downstream = (
                cmds.listConnections(shape, source=False, destination=True) or []
            )
            if cmds.ls(downstream, type=cls.DEFORMER_BASE_TYPE):
                return shape
        if intermediates:
            return intermediates[0]
        return shapes[0] if shapes else None

    @classmethod
    @CoreUtils.undoable
    def delete_history(cls, objects, preserve_deformers: bool = True) -> List[str]:
        """Delete construction history — keeping the deformer stack by default.

        ``cmds.delete(obj, constructionHistory=True)`` is Maya's *Delete
        History*, and it takes the WHOLE stack: a skinCluster, blendShape or
        lattice goes with the poly nodes, and the orig shape goes with it, so
        a rigged mesh is silently unbound and (if it was posed at the time)
        permanently frozen in its deformed shape. Tools that only mean to
        clear their own construction nodes should call this instead.

        On a deformed object this runs ``bakePartialHistory
        -prePostDeformers``, Maya's *Delete Non-Deformer History*, and mends
        what that loses: each vertex a skin or a blend shape had keeps its
        weights and its shapes to the digit, one made since has those of the
        place it stands on, and one undo brings a mesh of several materials
        back. A mesh that is still a blend shape's target is never changed;
        it stays the target where the vertices have the numbers they had,
        else a warning names it and the blend shape holds its shape. A mesh
        that was combined or cut from ones a deformer moves is left, with a
        warning: Maya's bake would drop those parts. An undeformed one gets
        Maya's ``delete -ch``, and the materials that takes off a boolean's
        faces back. What is under a node goes with it, as in Maya, each mesh by
        what deforms it.

        Parameters:
            objects (str/obj/list): Nodes to clear. Missing nodes are skipped
                rather than raising — callers routinely pass a list built
                before an operation that may have consumed some of it.
            preserve_deformers (bool): Set False for a true Delete History
                (the caller genuinely wants the deformers gone, e.g. a rig
                teardown).

        Returns:
            List[str]: The nodes actually processed.
        """
        from mayatk.node_utils._history_bake import HistoryBake, HistoryDelete  # they build on this class

        done: List[str] = []
        for node in CoreUtils.as_strings(objects):
            node = str(node)
            if not node or not cmds.objExists(node):
                continue
            failed = False
            for part in HistoryBake.parts_of(node) if preserve_deformers else [node]:
                try:
                    if preserve_deformers and cls.get_deformers(part):
                        HistoryBake.bake(part)
                    else:
                        HistoryDelete.delete(part)
                except Exception as error:
                    cmds.warning(f"delete_history failed on '{part}': {error}")
                    failed = True
            if not failed:
                done.append(node)
        return done

    #: Connections that only FILE a node -- display-layer and set membership.
    #: They say nothing about anything depending on it, so they never keep a
    #: leftover group alive: artists put whole hierarchies in layers, and counting
    #: that as a dependency would retire the cleanup for the scenes that need it.
    _ORGANIZATIONAL_CONNECTION_TYPES = ("displayLayer", "objectSet")

    @classmethod
    def _is_disposable_group(cls, node) -> bool:
        """Is this empty transform junk, or is something depending on it?

        Type alone does not make an empty transform disposable: rigs use them as
        constraint targets, matrix sources and space-switch pivots, and every one
        of those carries a DATA connection, so anything still wired to another
        node stays. Referenced and locked nodes are never disposable either.
        """
        try:
            if cmds.referenceQuery(node, isNodeReferenced=True):
                return False
            if cmds.lockNode(node, q=True, lock=True)[0]:
                return False
            connected = cmds.listConnections(node, source=True, destination=True) or []
            if not connected:
                return True
            organizational = set(
                cmds.ls(connected, type=cls._ORGANIZATIONAL_CONNECTION_TYPES) or []
            )
            return not (set(connected) - organizational)
        except Exception:  # a node an earlier step of the cleanup consumed
            return False

    @staticmethod
    def _history_scope(scope: str) -> Tuple[List[str], set]:
        """``(objects, mesh shapes)`` for Delete History's *scope*: ``"selected"``
        the selected objects and their shapes; ``"visible"`` / ``"all"`` every
        visible / every non-intermediate mesh shape (as both). Long names."""
        if scope == "selected":
            objects = cmds.ls(selection=True, objectsOnly=True, long=True) or []
            shapes = set(
                cmds.listRelatives(
                    objects, shapes=True, fullPath=True, noIntermediate=True
                )
                or []
                if objects
                else []
            )
            return objects, shapes
        kwargs = {"type": "mesh", "long": True}
        if scope == "visible":
            kwargs["visible"] = True
        intermediates = set(cmds.ls(intermediateObjects=True, long=True) or [])
        shapes = set(cmds.ls(**kwargs) or []) - intermediates
        return list(shapes), shapes

    @staticmethod
    def _optimize_scene() -> None:
        """Maya's Optimize Scene Size (``OptimizeScene``), silently.

        ``OptimizeScene`` (``performCleanUpScene``) pops a non-undoable-op OK/Cancel
        dialog unless ``MAYA_TESTING_CLEANUP`` is set -- Autodesk's own suppression
        hook. Set it around the call (through MEL, so MEL's ``getenv`` sees it) and
        restore the prior value, so nothing leaks into the session.
        """
        prior = mel.eval('getenv "MAYA_TESTING_CLEANUP"')
        mel.eval('putenv "MAYA_TESTING_CLEANUP" "1"')
        try:
            mel.eval("OptimizeScene")
        except RuntimeError as error:
            cmds.warning(f"Optimize Scene failed: {error}")
        finally:
            mel.eval(f'putenv "MAYA_TESTING_CLEANUP" "{prior}"')

    @classmethod
    @CoreUtils.undoable
    def delete_history_in_scope(
        cls,
        scope: str = "selected",
        preserve_deformers: bool = True,
        delete_unused: bool = False,
        optimize_scene: bool = False,
    ) -> List[str]:
        """Delete History on the objects *scope* names, with the viewport held.

        Parameters:
            scope (str): ``"selected"``, ``"visible"`` or ``"all"`` meshes.
            preserve_deformers (bool): Keep the deformer stack (Delete Non-Deformer
                History, on the mesh shapes); False is a full Delete History.
            delete_unused (bool): First delete unused shading nodes
                (``MLdeleteUnused``, scene-wide: Maya's cannot be scoped) and the
                empty groups nothing depends on.
            optimize_scene (bool): Last, run Optimize Scene Size, silently.

        Returns:
            List[str]: The nodes whose history was deleted; ``[]`` when the scope
                holds none (the scene-wide steps still run).
        """
        objects, shapes = cls._history_scope(scope)
        pool = sorted(shapes) if preserve_deformers else objects
        done: List[str] = []
        try:
            with CoreUtils.suspended_refresh():
                if delete_unused:
                    mel.eval("MLdeleteUnused")
                    # ``get_groups`` tests ``objectType == "transform"``, which is
                    # exact; ``ls -dag -exactType transform`` is NOT (under -dag it
                    # also matches joints, ikHandles and constraints).
                    disposable = [
                        group
                        for group in cls.get_groups(empty=True)
                        if cls._is_disposable_group(group)
                    ]
                    if disposable:
                        cmds.delete(disposable)
                if pool:
                    done = cls.delete_history(
                        pool, preserve_deformers=preserve_deformers
                    )
                if optimize_scene:
                    cls._optimize_scene()
        finally:
            cmds.refresh(force=True)
        return done

    @staticmethod
    @CoreUtils.undoable
    def lock_nodes(objects=None, lock: bool = True) -> List[str]:
        """Lock nodes against deletion, renaming and reparenting (``lockNode``), or
        unlock them. Twin of blendertk's ``NodeUtils.lock_nodes`` (an unselectable
        object there).

        Parameters:
            objects (str/obj/list): The nodes; ``None`` takes the selection, or
                every node in the scene when nothing is selected.
            lock (bool): Lock, or unlock.

        Returns:
            List[str]: The nodes changed (one Maya refuses is skipped).
        """
        if objects is None:
            objects = cmds.ls(selection=True) or cmds.ls() or []
        done = []
        for node in CoreUtils.as_strings(objects):
            try:
                cmds.lockNode(node, lock=lock)
            except RuntimeError:
                continue
            done.append(str(node))
        return done

    @classmethod
    def bake_onto_input_shape(
        cls, target, transfer_nodes, capture, apply, label: str = "transfer"
    ) -> bool:
        """Move a just-sampled result off the live shape onto the input shape,
        then drop the transfer node — leaving the deformer stack standing.

        The orchestration behind ``UvUtils.transfer_uvs`` and
        ``Components.transfer_normals`` on a rigged mesh. The obvious cleanups
        both fail there: ``cmds.delete(target, ch=True)`` is Maya's *Delete
        History* and takes the skinCluster (and the orig shape, which bakes a
        posed mesh permanently), while ``bakePartialHistory -prePostDeformers``
        will not collapse a ``transferAttributes`` node at all, because its
        input comes from ANOTHER shape — probed in mayapy 2025, the node stays
        live, so deleting the donor reverted the result.

        Reading the sampled result back off the visible shape and writing it
        into the input shape reaches the same values with no history node at
        all, and works for every ``sampleSpace`` because Maya has already done
        the sampling by the time this runs — unlike transferring onto the
        input shape directly, which would sample a spatial donor against the
        REST geometry while the donor describes the POSED mesh.

        Collapsing the construction history around the deformer (via
        :meth:`delete_history`, which keeps the stack) is load-bearing, not
        tidiness: whatever stays live re-drives the shape at the next
        evaluation. History DOWNSTREAM of the deformer replaces the write
        outright — the production case, a ``polyCopyUV`` / ``polyLayoutUV``
        pair after a skinCluster, where a RizomUV pack reported success with
        every rigged mesh's UVs unchanged — and history UPSTREAM recomputes
        the input shape out from under it, measured wiping a UV set to zero
        UVs. The undeformed path's plain ``delete -ch`` is this step's
        counterpart.

        Undo: ``MFnMesh`` writes are not journaled in Maya's undo queue, so
        *apply* records its own write (``UndoRecorder``) -- both callers do --
        and one undo then reverts the whole transfer.

        Parameters:
            target (str): The deformed transform being written to.
            transfer_nodes (str/list): Node(s) to delete once the result has
                been captured — typically the ``transferAttributes`` node.
            capture (callable): ``(live_shape) -> payload``, called BEFORE the
                transfer nodes are deleted.
            apply (callable): ``(input_shape, payload) -> None``, called after
                the history bake, against the shape that feeds the deformer.
            label (str): Tool name, used in the warning text.

        Returns:
            bool: True when the payload was written. False when nothing was
                touched — the transfer nodes are then left in place (Maya's
                own default for Transfer Attributes) and a warning explains it.
        """
        live = cls.get_shape(target)
        input_shape = cls.get_input_shape(target)
        leaf = CoreUtils.leaf_name(target)
        if not live or not input_shape or live == input_shape:
            # Only reached with deformers present (the callers check), so a
            # deformed mesh with no distinct input shape is a contradiction we
            # must not "resolve" by deleting history — that is precisely the
            # unbind this exists to prevent.
            left = "the transferAttributes node was left in place" if transfer_nodes else "nothing was written"
            cmds.warning(f"{label}: could not resolve an input shape for '{leaf}'; its deformers were kept and {left}.")
            return False

        payload = capture(str(live))

        for node in cmds.ls(transfer_nodes or []) or []:
            cmds.delete(node)

        cls.delete_history(target)

        # The bake swaps in a FRESH orig shape, so the pre-bake path is stale.
        input_shape = cls.get_input_shape(target)
        if not input_shape or input_shape == cls.get_shape(target):
            cmds.warning(
                f"{label}: '{leaf}' has no input shape after its history was "
                "baked; the transferred result was not applied."
            )
            return False

        apply(str(input_shape), payload)
        # The payload is now data on an INTERMEDIATE shape, and the visible
        # shape keeps serving its cached copy until something pulls on the
        # chain again -- measured showing pre-transfer normals until an
        # unrelated scene change dirtied it. Dirty it here so what the DG
        # would eventually produce is what the viewport shows now.
        cmds.dgdirty(str(input_shape))
        return True

    @classmethod
    def static_copy(
        cls, obj, name: Optional[str] = None, strip_children: bool = True
    ) -> str:
        """A throwaway copy of *obj* that shares NOTHING with its source.

        The copy every bridge should export: ``cmds.duplicate`` with
        ``inputConnections=True`` wires a skinned mesh's copy in as a second
        OUTPUT of the source's skinCluster, so exporting it walks the
        influence skeleton — measured leaving a tube rig's joints stale after
        the RizomUV round-trip (first pose after Pack off by 2.0 units). The
        plain duplicate still carries the source's intermediate (orig) shape,
        which is stripped (an FBX writer ignores it anyway).

        Parameters:
            obj: The transform to copy. A shape resolves to its transform —
                ``duplicate`` copies the transform regardless, and deriving
                the copy's path from a shape's parent would file it UNDER the
                source instead of beside it.
            name: Leaf name for the copy. Maya uniquifies a clash, so read the
                name back off the returned path rather than assuming it.
            strip_children: Drop the copy's child transforms (default) — right
                for a set of MESHES, where a child mesh would ship as extra
                geometry the re-import can map back to nothing. Pass False
                when *obj* may be a GROUP whose subtree IS the payload.

        Returns:
            str: The copy's FULL path — it is born a sibling of the source,
            and a leaf name alone re-resolves to a same-named node elsewhere.
        """
        source = str(obj)
        if cmds.ls(source, shapes=True):
            source = (
                cmds.listRelatives(source, parent=True, fullPath=True) or [source]
            )[0]
        parent = cmds.listRelatives(source, parent=True, fullPath=True)
        prefix = parent[0] if parent else ""
        leaf = cmds.duplicate(source, returnRootsOnly=True, inputConnections=False)[0]
        copy = f"{prefix}|{leaf.rsplit('|', 1)[-1]}"
        if name:
            copy = f"{prefix}|{cmds.rename(copy, name).rsplit('|', 1)[-1]}"
        stray = [
            s
            for s in cmds.listRelatives(copy, shapes=True, fullPath=True) or []
            if cls.is_intermediate(s)
        ]
        if strip_children:
            stray += (
                cmds.listRelatives(copy, children=True, type="transform", fullPath=True)
                or []
            )
        if stray:
            cmds.delete(stray)
        return copy

    @classmethod
    @contextlib.contextmanager
    def deformers_preserved(cls, objects, label: str = ""):
        """Fail loudly if the block unbinds or re-topologizes *objects*.

        A bridge write-back (UVs from RizomUV, an external unwrap, a normal
        transfer) is meant to touch one attribute of the original mesh and
        nothing else. This is the tripwire: each mesh's deformer stack and
        vertex count are recorded on entry and re-checked on a normal exit, and
        a loss raises ``RuntimeError`` naming the mesh and the deformer —
        inside the caller's undo chunk, so one Ctrl+Z reverts the damage,
        instead of a rig that silently stopped following its controls (the
        2026-08-26 ``transfer_uvs`` regression, which every UV path reached).

        It verifies; it does not repair — nothing here can know how a
        destroyed bind was solved. An exception raised by the block propagates
        untouched (no check runs, so it can't be masked). Objects that are not
        meshes, carry no deformers, or no longer exist are simply skipped.

        Parameters:
            objects: The original meshes the block is allowed to write to.
            label: Names the operation in the error (``"RizomUV"``).
        """
        watched = []
        for node in CoreUtils.as_strings(objects):
            node = str(node)
            if not node or not cmds.objExists(node):
                continue
            deformers = cls.get_deformers(node)
            if not deformers:
                continue
            count = cmds.polyEvaluate(node, vertex=True)
            watched.append((node, deformers, count if isinstance(count, int) else None))

        yield

        who = label or "The operation"
        for node, before, count in watched:
            if not cmds.objExists(node):
                continue
            lost = [d for d in before if d not in cls.get_deformers(node)]
            if lost:
                raise RuntimeError(
                    f"{who} removed deformer(s) {', '.join(lost)} from "
                    f"'{CoreUtils.leaf_name(node)}' — the mesh no longer follows its "
                    "rig. Undo to recover."
                )
            now = cmds.polyEvaluate(node, vertex=True)
            if count is not None and isinstance(now, int) and now != count:
                raise RuntimeError(
                    f"{who} changed the topology of '{CoreUtils.leaf_name(node)}' "
                    f"({count} -> {now} vertices) under its deformers "
                    f"{', '.join(before)}. Undo to recover."
                )

    @staticmethod
    def get_classification_tokens(node_type: str) -> List[str]:
        """Role classifications of *node_type* — ``shader/surface``, ``utility/math``, …

        ``drawdb/`` (viewport draw override) and ``swatch/`` (swatch renderer)
        tokens are dropped: they describe how a node is *drawn*, not what it is,
        and their paths embed misleading substrings — Arnold's ``aiBump2d``
        carries ``drawdb/shader/surface/arnold/genericShader`` while its actual
        role is ``utility/shader``. Match against these tokens, never against
        the raw ``cmds.getClassification`` strings.

        A type classified *only* by its draw override (``adskMaterial`` is just
        ``drawdb/shader/surface/adskMaterial``) has nothing else to go on, so
        that path is returned with the ``drawdb/`` prefix stripped — the best
        role hint available rather than "no role at all".

        Returns an empty list for an unknown / unclassified type, so callers
        simply don't match instead of raising.
        """
        try:
            raw = cmds.getClassification(str(node_type)) or []
        except Exception:
            return []
        tokens = [tok for entry in raw for tok in str(entry).split(":") if tok]
        roles = [t for t in tokens if not t.startswith(("drawdb/", "swatch/"))]
        if roles:
            return roles
        return [t.split("/", 1)[1] for t in tokens if t.startswith("drawdb/")]

    @classmethod
    def create_render_node(
        cls,
        node_type,
        classification=None,
        category=None,
        name=None,
        create_placement_nodes=False,
        create_shading_group=True,
        **attributes,
    ):
        """Creates a Maya node of a specified type with enhanced control over the creation process."""

        def get_shading_node_flag(cls_str, type_str):
            if cls_str:
                if "Shader" in cls_str:
                    return "asShader"
                if "Texture" in cls_str:
                    return "asTexture"
                if "Light" in cls_str:
                    return "asLight"
                if "Utility" in cls_str:
                    return "asUtility"
            if type_str == "file":
                return "asTexture"
            if type_str in ["reverse", "multiplyDivide", "bump2d", "place2dTexture"]:
                return "asUtility"
            return "asShader"

        if classification is None or category is None:
            # Role tokens only — matching the raw classification strings would
            # read a node's draw override as its role (Arnold's aiBump2d is
            # drawn as 'drawdb/shader/surface/...' but IS 'utility/shader',
            # so it would be created asShader, with a shading group).
            tokens = cls.get_classification_tokens(node_type)
            if any(t.startswith("shader/surface") for t in tokens):
                classification = classification or "asShader"
                category = category or "surfaceShader"
            elif any("texture/3d" in t for t in tokens):
                classification = classification or "as3DTexture"
                category = category or ""
            elif any("texture/environment" in t for t in tokens):
                classification = classification or "asEnvTexture"
                category = category or ""
            elif any("texture" in t for t in tokens):
                classification = classification or "as2DTexture"
                category = category or ""
            elif any("light" in t for t in tokens):
                classification = classification or "asLight"
                category = category or "defaultLight"
            else:
                classification = classification or "asUtility"
                category = category or "utility"

        # Optimization: fast path for common cases without placement logic.
        if not create_placement_nodes:
            try:
                flag = get_shading_node_flag(classification, node_type)

                cmd_kwargs = {flag: True}
                if name:
                    cmd_kwargs["name"] = name

                node_name = cmds.shadingNode(node_type, **cmd_kwargs)

                if create_shading_group and flag == "asShader":
                    sg_name = cmds.sets(
                        renderable=True,
                        noSurfaceShader=True,
                        empty=True,
                        name=f"{node_name}SG",
                    )
                    if cmds.attributeQuery("outColor", node=node_name, exists=True):
                        cmds.connectAttr(
                            f"{node_name}.outColor", f"{sg_name}.surfaceShader"
                        )

                for attr, value in attributes.items():
                    try:
                        full_attr = f"{node_name}.{attr}"
                        if attr in ["fileTextureName", "colorSpace"] or isinstance(
                            value, str
                        ):
                            cmds.setAttr(full_attr, value, type="string")
                        else:
                            cmds.setAttr(full_attr, value)
                    except Exception:
                        pass

                return node_name

            except Exception:
                if "node_name" in locals() and cmds.objExists(node_name):
                    cmds.delete(node_name)
                pass

        # createRenderNodeCB reads these; a var the user never set stays unset.
        creation_prefs = {
            "createMaterialsWithShadingGroup": create_shading_group,
            "createTexturesWithPlacement": create_placement_nodes,
        }
        with CoreUtils.temp_option_vars(creation_prefs):
            try:
                if not mel.eval('exists "createRenderNodeCB"'):
                    try:
                        mel.eval('source "createRenderNode.mel"')
                    except Exception:
                        pass

                node_name = mel.eval(
                    f'createRenderNodeCB "-{classification}" "{category}" "{node_type}" ""'
                )
                if name and node_name:
                    node_name = cmds.rename(node_name, name)
                if node_name:
                    Attributes.set_attributes(node_name, quiet=False, **attributes)
                return node_name
            except Exception as e:
                cmds.warning(f"Failed to create a node of type '{node_type}': {e}")
                return None

    @staticmethod
    def drives(node: str) -> bool:
        """Whether *node* still DRIVES something.

        ``.message`` does not count. Maya wires every utility node's message plug
        into a default list (``defaultRenderUtilityList1``) purely so the Hypershade
        can enumerate it, and reading that as "still in use" keeps a dead network's
        remap nodes alive: measured on a production module, 486 orphan ``setRange``
        nodes -- all fed by two roughness files, none of them reaching a shader --
        survived every purge after one round trip.
        """
        # connections=True pairs them up as [own_plug, other_plug, ...]; the node
        # drives something when any of ITS OWN plugs that is wired out is not `.message`.
        paired = (
            cmds.listConnections(
                node, source=False, destination=True, connections=True, plugs=True
            )
            or []
        )
        return any(
            paired[i].split(".", 1)[-1] != "message" for i in range(0, len(paired), 2)
        )

    @staticmethod
    def incoming_connections(sources: List[str]) -> List[Tuple[str, str]]:
        """``(destination plug, source plug)`` for every incoming wire on *sources*.

        ONE ``listConnections`` over the whole batch -- the shape a scan over
        an export set needs, where a per-node query costs 0.1-0.3 s per
        thousand nodes and the batched form ~10 ms. *sources* may mix node
        names and plugs; both sides come back as Maya's shortest UNIQUE
        spelling, so a caller keyed on long paths resolves them through
        ``cmds.ls(..., long=True)``.

        A name that no longer resolves fails the whole batch inside Maya, so
        such names are dropped and the survivors queried -- a scan over a set
        an earlier task has thinned must not abort on the first stale path.

        Parameters:
            sources: Node names or plug names to read incoming wires of.

        Returns:
            The pairs, in Maya's order; empty when nothing is wired.
        """
        sources = [str(s) for s in sources]
        if not sources:
            return []
        query = dict(source=True, destination=False, connections=True, plugs=True)
        try:
            flat = cmds.listConnections(sources, **query) or []
        except ValueError:
            sources = [s for s in sources if cmds.objExists(s)]
            flat = cmds.listConnections(sources, **query) or [] if sources else []
        return list(zip(flat[0::2], flat[1::2]))

    @staticmethod
    def get_connected_nodes(
        node, node_type=None, direction=None, exact=True, first_match=False
    ):
        """Finds connected nodes of a given type and direction (incoming/outgoing)."""
        node = str(node)
        visited = set()
        stack = [node]
        filtered_nodes = []

        source, dest = {
            "incoming": (True, False),
            "outgoing": (False, True),
        }.get(direction, (True, True))

        while stack:
            current_node = stack.pop()
            visited.add(current_node)

            connected_nodes = (
                cmds.listConnections(current_node, s=source, d=dest, exactType=exact)
                or []
            )

            for n in connected_nodes:
                if n in visited:
                    continue

                if node_type is None or cmds.nodeType(n) == node_type:
                    filtered_nodes.append(n)
                    if first_match:
                        return n

                if direction is None:
                    stack.append(n)

        return filtered_nodes if not first_match else None

    @staticmethod
    def create_assembly(nodes, assembly_name="assembly#", duplicate=False):
        """Create an assembly by parenting the input nodes to a new assembly node.

        Returns:
            _AssemblyHandle: A string-like handle for the assembly node.  Behaves
            like the assembly's name in all ``cmds.*`` calls and exposes
            ``.addChild`` / ``.children`` to mirror the older legacy helper.
        """
        # Without the plugin -- mayapy never autoloads it -- ``cmds.assembly``
        # has no default type and raises "No object matches name".
        Plugins.load("sceneAssembly")
        assembly_node = cmds.assembly(name=assembly_name)

        for node in nodes:
            node = str(node)
            if duplicate:
                node = cmds.duplicate(node)[0]
            cmds.parent(node, assembly_node)

        return _AssemblyHandle(assembly_node)

    @staticmethod
    def selection_summary(limit: int = 10) -> Optional[Dict[str, Any]]:
        """What is selected, as plain values: what a status readout (tentacle's
        HUD) lists. Twin of blendertk's ``NodeUtils.selection_summary``.

        Parameters:
            limit (int): Name the objects only up to this many.

        Returns:
            (dict/None): None with nothing selected. In component mode
            ``{"mode": "component", "component": "Verts" | "Edges" | "Faces" |
            "UVs" | None, "selected": int, "total": int}``; else ``{"mode":
            "object", "count": int, "objects": [(name, type), ...]`` (empty
            past *limit*) ``, "instances": int`` (a lone mesh's instance
            paths) ``, "normals_locked": bool`` (a lone mesh's are all locked)
            ``, "faces", "tris", "uvs"}``: ints, None when no polygon mesh is
            selected.
        """
        selection = cmds.ls(selection=True) or []
        if not selection:
            return None
        if cmds.selectMode(query=True, component=True):
            for flag, label, picked, total in (
                ("vertex", "Verts", "vertexComponent", "vertex"),
                ("edge", "Edges", "edgeComponent", "edge"),
                ("facet", "Faces", "faceComponent", "face"),
                ("polymeshUV", "UVs", "uvComponent", "uvcoord"),
            ):
                if cmds.selectType(query=True, **{flag: True}):
                    return {
                        "mode": "component",
                        "component": label,
                        "selected": cmds.polyEvaluate(**{picked: True}),
                        "total": cmds.polyEvaluate(selection, **{total: True}),
                    }
            return {"mode": "component", "component": None, "selected": 0, "total": 0}

        locked, instances = False, 0
        if len(selection) == 1 and cmds.nodeType(selection[0]) == "transform":
            shapes = cmds.listRelatives(
                selection[0], shapes=True, noIntermediate=True, fullPath=True
            ) or []
            if shapes and cmds.objectType(shapes[0]) == "mesh":
                flags = cmds.polyNormalPerVertex(
                    f"{shapes[0]}.vtxFace[*][*]", query=True, allLocked=True
                )
                locked = bool(flags and any(flags))
                instances = len(cmds.ls(shapes[0], allPaths=True) or [])

        def count(**flag):
            # polyEvaluate answers a sentence, not a number, with no mesh selected.
            value = cmds.polyEvaluate(selection, **flag)
            return value if isinstance(value, int) else None

        return {
            "mode": "object",
            "count": len(selection),
            "objects": (
                [(n, cmds.objectType(n)) for n in selection]
                if len(selection) <= limit
                else []
            ),
            "instances": instances,
            "normals_locked": locked,
            "faces": count(face=True),
            "tris": count(triangle=True),
            "uvs": count(uvcoord=True),
        }

    @staticmethod
    def get_instances(objects=None, return_parent_objects=False):
        """Get any instances of given object, or if None given, get all instanced objects in the scene."""
        instances = []

        if objects is None:
            import maya.OpenMaya as om1

            iterDag = om1.MItDag(om1.MItDag.kBreadthFirst)
            while not iterDag.isDone():
                instanced = om1.MItDag.isInstanced(iterDag)
                if instanced:
                    instances.append(iterDag.fullPathName())
                iterDag.next()
        else:
            objects = cmds.ls(CoreUtils.as_strings(objects), long=True) or []
            shapes = cmds.listRelatives(objects, shapes=True, fullPath=True) or []
            instances = cmds.listRelatives(shapes, allParents=True, fullPath=True) or []
            if not return_parent_objects:
                obj_set = set(objects)
                instances = [i for i in instances if i not in obj_set]

        return instances

    @classmethod
    @CoreUtils.undoable
    def select_instances(cls, objects=None, whole_scene: bool = False) -> List[str]:
        """Select *objects* together with their instances, or every instanced
        object in the scene. Twin of blendertk's ``NodeUtils.select_instances``.

        Parameters:
            objects: Node(s); ``None``: the selection.
            whole_scene (bool): Select every instanced object in the scene instead.

        Returns:
            list: What was selected; ``[]`` -- the selection left as it was --
            when nothing given has an instance.
        """
        if whole_scene:
            selection = cls.get_instances()
        else:
            if objects is None:
                objects = CoreUtils.selected_objects()
            objects = cmds.ls(CoreUtils.as_strings(objects), long=True) if objects else []
            instances = cls.get_instances(objects) if objects else []
            selection = list(objects) + instances if instances else []
        if selection:
            cmds.select(selection, replace=True)
        return selection

    @staticmethod
    def _local_bbox_size(node):
        """Extents of *node*'s geometry in the frame its scale channels act in
        — i.e. the SHAPE's object-space box, which (unlike a world bounding
        box, or ``MFnDagNode.boundingBox`` on the transform) carries none of
        the node's own rotation.  Intermediate shapes are skipped, so
        deformer history doesn't change the answer.

        This measures the node's OWN shape; child geometry rides along on the
        resulting scale but doesn't contribute (the uniform path, measuring
        ``exactWorldBoundingBox``, does include the subtree).  The two agree
        whenever source and target are the same hierarchy at different sizes —
        the case instancing is for.

        Returns ``None`` when no single shape resolves (a group, or a
        multi-shape transform): there is no unambiguous local frame to fit
        per-axis in, so callers fall back to uniform matching.
        """
        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(str(node))
        dag = sel.getDagPath(0)
        try:
            dag.extendToShape()
        except RuntimeError:  # no shape, or more than one
            return None
        bb = om.MFnDagNode(dag).boundingBox
        return (bb.width, bb.height, bb.depth)

    @classmethod
    def _match_bbox_scale_per_axis(cls, instance, target) -> bool:
        """Scale *instance* per-axis so each of its local extents matches
        *target*'s.  Measured in the local frame (both share it — the instance
        already matched the target's rotation), which is what makes a
        non-uniform fit reproducible: per-axis ratios taken off *world* boxes
        only reconstruct the box, not the proportions, once the object is
        rotated off-axis.

        An axis with no extent on either side (flat geometry vs. solid) has no
        derivable ratio — that axis keeps the target's own scale rather than
        collapsing to zero.  Returns False when the local frame can't be
        resolved (no single shape), so the caller can fall back to uniform.
        """
        src = cls._local_bbox_size(instance)
        tgt = cls._local_bbox_size(target)
        if src is None or tgt is None:
            return False
        ratios = [(t / s) if (s > 1e-9 and t > 1e-9) else 1.0 for s, t in zip(src, tgt)]
        if not all(r == 1.0 for r in ratios):
            scale = cmds.getAttr(f"{instance}.scale")[0]
            cmds.setAttr(
                f"{instance}.scale",
                *[v * r for v, r in zip(scale, ratios)],
                type="double3",
            )
        return True

    @classmethod
    @CoreUtils.undoable
    def replace_with_instances(
        cls,
        objects=None,
        append="",
        freeze_transforms=False,
        center_pivot=True,
        delete_history=True,
        retain_bbox_scale=False,
        retain_bbox_per_axis=False,
    ):
        """Replace target objects with instances of the source object.

        Placement: each target is first compared geometrically against the
        source (AutoInstancer's ``GeometryMatcher``).  When the meshes are
        identical, the instance is placed by registration — the shared shape
        lands exactly on the target's world geometry, preserving the target's
        apparent rotation even when it was frozen into the mesh (zeroed
        channels).  Non-identical targets fall back to ``matchTransform``
        (channel copy), where the ``retain_bbox_*`` options apply.

        Parameters:
            objects (list): Source first, then targets. ``None``: the
                selected transforms in selection order (the first selected
                is the source); nothing selected returns ``[]``.
            freeze_transforms (bool): Freeze TRANSLATION only before
                instancing.  Rotation and scale are deliberately left
                unfrozen — freezing them would bake the source's pose into
                the shared shape.
            center_pivot (bool): Center pivots before instancing (and on
                each new instance).
            delete_history (bool): Delete history before instancing.
            retain_bbox_scale (bool): Fallback path only — preserve each
                target's apparent size.  ``matchTransform`` only copies the
                target's scale *channels*, so a target whose size lives in
                its geometry (frozen scale, or a differently-sized mesh)
                would come back at the source's size.  This uniformly
                rescales each instance so its world bounding box matches the
                size of the object it replaced.  (An exact registration
                already reproduces the size, so it skips this.)
            retain_bbox_per_axis (bool): With ``retain_bbox_scale``, match each
                axis independently instead of uniformly (instances carry their
                own scale channels, so a non-uniform result is legal — ignored
                on its own).  Measured in the local frame —
                see :meth:`_match_bbox_scale_per_axis`.  Prefer the uniform
                default when the source and target aren't the same proportions:
                a per-axis fit reaches the target's box by distorting the
                shared shape.

        Returns:
            list: The newly created instance objects.

        Raises:
            ValueError: Fewer than two objects (twin of blendertk's).
        """
        from mayatk import XformUtils

        if objects is None:
            objects = cmds.ls(orderedSelection=True, transforms=True, long=True) or []
            if not objects:
                return []
        else:
            objects = cmds.ls(CoreUtils.as_strings(objects), long=True) or []
        if len(objects) < 2:
            raise ValueError(
                "Convert to Instances needs at least two objects: the source "
                "(selected first) and one or more targets."
            )
        source, targets = objects[0], objects[1:]

        if freeze_transforms:
            XformUtils.freeze_transforms(
                objects,
                translate=True,
                center_pivot=center_pivot,
                delete_history=delete_history,
                force=True,
            )
        else:
            # freeze_transforms(translate=False, ...) is an explicit
            # freeze-nothing request and returns before its centering /
            # history side-steps — perform them directly.
            if delete_history:
                cls.delete_history(objects)
            if center_pivot:
                XformUtils._center_on_geometry(objects)

        # Geometric registration (same machinery as AutoInstancer): places the
        # shared shape exactly where the target's geometry sits, so a target
        # whose orientation/scale was frozen into its mesh keeps its apparent
        # rotation — matchTransform can only reproduce the transform CHANNELS,
        # which are zero after a freeze.
        try:
            from mayatk.core_utils.auto_instancer.geometry_matcher import (
                GeometryMatcher,
            )

            matcher = GeometryMatcher(check_uvs=False)
        except Exception:
            matcher = None

        new_instances = []
        for target in targets:
            name = CoreUtils.short_name(target)
            objParent = cmds.listRelatives(target, parent=True, fullPath=True) or []
            instance = cmds.instance(source)[0]
            registered = False
            if matcher is not None:
                try:
                    # The geometry alone: an instance wears and draws as its source does.
                    registered, rel_mtx = matcher.lay_on(source, target)
                except Exception:
                    registered, rel_mtx = False, None
            if registered:
                # Object-space registration: source_local_pts * rel_mtx ≈
                # target_local_pts, so rel_mtx * target_world lands the shared
                # shape on the target's world geometry.
                target_world = XformUtils.get_object_matrix(target, world=True)
                XformUtils.set_object_matrix(
                    instance,
                    target_world if rel_mtx is None else rel_mtx * target_world,
                    world=True,
                )
                if center_pivot:
                    XformUtils._center_on_geometry(instance)
                else:
                    rp = cmds.xform(target, q=True, ws=True, rotatePivot=True)
                    sp = cmds.xform(target, q=True, ws=True, scalePivot=True)
                    cmds.xform(instance, ws=True, rotatePivot=rp)
                    cmds.xform(instance, ws=True, scalePivot=sp)
            else:
                # Non-identical geometry (or no matcher): fall back to copying
                # the target's transform channels.
                cmds.matchTransform(
                    instance,
                    target,
                    position=True,
                    rotation=True,
                    scale=True,
                    pivots=True,
                )
            # An exact registration already reproduces the target's size —
            # only the channel-copy fallback needs the bbox fit.
            if retain_bbox_scale and not registered:
                # Run before the target is deleted (and before re-parenting, so
                # the relative world-space scale isn't filtered through a
                # parent matrix).
                if not (
                    retain_bbox_per_axis
                    and cls._match_bbox_scale_per_axis(instance, target)
                ):
                    # Averaged world-box ratio: safe under any orientation, and
                    # it never distorts the shared shape.  Also the fallback
                    # when a per-axis fit has no resolvable local frame.
                    XformUtils.match_scale(instance, target, average=True)
            if objParent:
                try:
                    parented = cmds.parent(instance, objParent[0]) or []
                except RuntimeError:
                    parented = []
                if parented:
                    instance = parented[0]
            # Delete the target BEFORE the rename — renaming against a
            # still-living sibling of the same name auto-suffixes, so the
            # replacement never took over the target's exact name.
            cmds.delete(target)
            instance = cmds.rename(instance, name + append)
            new_instances.append(instance)

        if new_instances:
            cmds.select(new_instances)
            # Deferred import: display_utils imports NodeUtils at module top,
            # so a top-level import here would cycle.
            from mayatk.display_utils._display_utils import DisplayUtils

            DisplayUtils.add_to_isolation_set(new_instances)
        return new_instances

    @classmethod
    def get_instanced_shapes(
        cls, node, intermediate: bool = True, descendants: bool = False
    ) -> List[str]:
        """Every shape under *node* that is shared with another transform.

        The counterpart of :meth:`get_instances` (which answers "which
        OTHER transforms share this object's shapes"): this returns the
        shared SHAPE nodes themselves — the set any fork / uninstance /
        freeze decision actually has to act on.

        **Intermediate (orig) shapes count**, and that is load-bearing:
        ``cmds.makeIdentity`` refuses to freeze while *any* child shape is
        multiply-instanced, intermediate or not (verified — a shared
        deformer orig shape blocks the freeze exactly like a shared
        visible shape, with "Cannot freeze below transform X due to
        multiply-instanced child XShapeOrig"). A caller that forks only
        the visible shapes leaves an object that still cannot be frozen,
        which is precisely how ``uninstance(freeze=True)`` used to fail
        silently on any object carrying history.

        Parameters:
            node: A transform (or any DAG node), or a list of them.
            intermediate: Count intermediate (orig) shapes -- see above.
            descendants: Scan the whole subtree instead of *node*'s DIRECT child
                shapes. Export guards want this: an export ships every descendant,
                so a scan of the selected roots alone reports nothing for the
                common case of a GROUP of instanced objects.

        Returns:
            The shared shape nodes, as full DAG paths.
        """
        nodes = node if isinstance(node, (list, tuple, set)) else [node]
        scope = [str(n) for n in nodes]
        if descendants and scope:
            scope += (
                cmds.listRelatives(
                    scope, allDescendents=True, type="transform", fullPath=True
                )
                or []
            )
        shapes = (
            cmds.listRelatives(
                scope,
                shapes=True,
                fullPath=True,
                noIntermediate=not intermediate,
            )
            or []
        )
        return [
            s
            for s in shapes
            if len(cmds.listRelatives(s, allParents=True, fullPath=True) or []) > 1
        ]

    @staticmethod
    def _fork_instanced_shape(transform_long: str, shape_long: str) -> Optional[str]:
        """Fork one instanced shape on *transform_long* into a unique copy.

        Grafts a duplicate of *shape_long* under the transform first — the
        transform is never momentarily shapeless — then surgically removes
        only the (transform, shape) instance edge via
        ``MFnDagNode.removeChild``.  ``cmds.parent -rm -s`` does NOT work:
        it tries to unparent the shape to world, which Maya silently
        rejects, leaving the instance link intact.  Sibling instance
        transforms keep the original shape.

        Returns:
            The new shape's long path, or None on failure (warned).
        """
        import maya.api.OpenMaya as om

        shape_short = shape_long.split("|")[-1]
        dup_xform = None
        try:
            # ``cmds.duplicate`` always forks geometry, so the new shape is
            # unique even when the source was instanced.  Duplicating the
            # shape (not the transform) avoids walking children.
            dup_xform = cmds.duplicate(
                shape_long,
                returnRootsOnly=True,
                name=f"{shape_short}__uninst_tmp",
            )[0]
            # noIntermediate would hide the duplicate of an INTERMEDIATE
            # source shape (Maya copies the flag), leaving this looking like
            # "duplicate produced no shape node".
            dup_shapes = (
                cmds.listRelatives(
                    dup_xform, shapes=True, fullPath=True, noIntermediate=False
                )
                or []
            )
            if not dup_shapes:
                raise RuntimeError("duplicate produced no shape node")
            # ``relative`` keeps the local transform — the shape is
            # positioned by the transform's matrix, which is unchanged.
            new_shape = cmds.parent(
                dup_shapes[0], transform_long, shape=True, relative=True
            )[0]
            # Resolve the long path under THIS transform — ``cmds.ls`` on the
            # returned partial path could match a same-named node elsewhere.
            new_leaf = str(new_shape).split("|")[-1]
            resolved = [
                s
                for s in (
                    cmds.listRelatives(transform_long, shapes=True, fullPath=True) or []
                )
                if s.split("|")[-1] == new_leaf
            ]
            new_shape = (
                resolved[0]
                if resolved
                else (cmds.ls(new_shape, long=True) or [new_shape])[0]
            )
            # Keep the fork on the same side of the intermediate divide as
            # its source, so a forked orig shape stays hidden rather than
            # rendering on top of the visible one.
            if NodeUtils.is_intermediate(shape_long) and not NodeUtils.is_intermediate(
                new_shape
            ):
                cmds.setAttr(f"{new_shape}.intermediateObject", True)

            # Name it after its transform, Maya-style. The scratch name is an
            # implementation detail: left in place it accumulates across runs
            # ("...__uninst_tmpShape__uninst_tmpShape"), which is how a
            # production file ended up with 116 of them.
            leaf = transform_long.split("|")[-1]
            want = f"{leaf}Shape" + (
                "Orig" if NodeUtils.is_intermediate(new_shape) else ""
            )
            try:
                renamed = cmds.rename(new_shape, want)
                new_shape = (
                    cmds.listRelatives(transform_long, shapes=True, fullPath=True) or []
                )
                new_shape = next(
                    (
                        s
                        for s in new_shape
                        if s.split("|")[-1] == renamed.split("|")[-1]
                    ),
                    (cmds.ls(renamed, long=True) or [renamed])[0],
                )
            except RuntimeError:
                pass  # name taken by something else — cosmetic only

            sel = om.MSelectionList()
            sel.add(transform_long)
            sel.add(shape_long)
            parent, shared = sel.getDependNode(0), sel.getDependNode(1)
            # Recorded, so an undo re-links the instance along with the rest of
            # the fork.
            with UndoRecorder.record() as recorder:
                om.MFnDagNode(parent).removeChild(shared)
                recorder.snapshot(
                    undo=lambda: om.MFnDagNode(parent).addChild(
                        shared, om.MFnDagNode.kNextPos, True
                    ),
                    redo=lambda: om.MFnDagNode(parent).removeChild(shared),
                )

            cmds.delete(dup_xform)
            dup_xform = None
            return new_shape
        except (RuntimeError, ValueError) as e:
            cmds.warning(
                f"shape fork failed for {transform_long} (shape {shape_long}): {e}"
            )
            return None
        finally:
            if dup_xform and cmds.objExists(dup_xform):
                try:
                    cmds.delete(dup_xform)
                except RuntimeError:
                    pass

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def uninstance(cls, objects=None, freeze=False, delete_history=False, quiet=True):
        """Un-Instance the given objects (``None``: the selection, ``[]`` with
        nothing selected; ``"all"``: every instance in the scene). Twin of
        blendertk's ``NodeUtils.uninstance``.

        ``freeze`` (optional additional step): after breaking the link, bake the
        object's SCALE into the now-unique geometry. Breaking the link alone
        leaves the transform untouched — a mirrored instance still carries its
        negative scale, which is the part exporters and game engines object to.
        Baking is only possible once the shape is unique (freezing a shared
        shape would rewrite every sibling), which is why the two steps belong
        together: ``uninstance(objs, freeze=True)`` is the engine-safe finish.

        For each transform, forks every instanced shape it carries into
        a unique copy and swaps it in — without ever deleting the
        transform itself.  Name, world matrix, parent, children and any
        non-instanced shapes are preserved.  Sibling instance transforms
        retain the original shape.  The blendShape of an instanced mesh moves
        the copy too, by the same weights; a skin stays with the siblings, and a
        warning says so.

        ``delete_history`` (opt-in): bake away construction history first
        when the object shares an INTERMEDIATE (orig) shape.  Such a shape
        can't be forked — the deformer reads it per instance, so dropping
        this transform's edge empties the remaining instances — and while
        it stays shared the object cannot be frozen.  Baking preserves
        every member's appearance.  Without it, a shared orig shape is
        left alone and reported.
        """
        if objects == "all":
            objects = cls.get_instances()

        results = []
        for obj in cmds.ls(CoreUtils.as_strings(objects)) or []:
            obj_long = (cmds.ls(obj, long=True) or [obj])[0]

            for shape in cls._forkable_instanced_shapes(
                obj_long, delete_history=delete_history, quiet=quiet
            ):
                history = cmds.listHistory(shape, pruneDagObjects=True)
                skinned = cmds.ls(history or [], type="skinCluster")
                shapes = None
                if cmds.ls(history or [], type="blendShape"):
                    from mayatk.node_utils._carried_shapes import CarriedShapes  # it builds on this class

                    shapes = CarriedShapes([obj_long], posed=[obj_long] if skinned else (), shared=True)
                forked = cls._fork_instanced_shape(obj_long, shape)
                if forked and skinned:
                    cmds.warning(f"{CoreUtils.leaf_name(obj_long)} lost the skin: it stays with the other instances")
                if shapes:
                    shapes.put_on([obj_long]) if forked else shapes.leave()

            results.append(obj_long)

        if freeze and results:
            # Local import: xform_utils imports NodeUtils, so a module-level
            # import here would be circular (same pattern as
            # replace_with_instances).
            from mayatk import XformUtils

            # store=False: uninstance already rewrote the DAG, so a bake
            # history pointing back at the instanced state is meaningless.
            XformUtils.freeze_transforms(results, scale=True, force=True, store=False)

        return results

    @classmethod
    def _forkable_instanced_shapes(
        cls, obj: str, delete_history: bool = False, quiet: bool = True
    ) -> List[str]:
        """Which of *obj*'s shared shapes a fork may legally take.

        A shared INTERMEDIATE (orig) shape is live construction history
        feeding a deformer, and it keeps the object un-freezable even once
        the visible shape is unique.  It cannot simply be forked: the
        deformer reads the orig shape's world-space output per instance, so
        dropping this transform's instance edge invalidates that index and
        the REMAINING instances evaluate to an empty mesh (verified).  Baking
        the history away is the safe route and preserves every member's
        appearance — but it is destructive, so it is opt-in via
        ``delete_history``; otherwise the orig shape is left shared and only
        the visible shapes are offered.

        Shared by :meth:`uninstance` and :meth:`preserve_instancing` — the
        rule is a property of forking, not of either caller.
        """
        inst_shapes = cls.get_instanced_shapes(obj)
        if not any(cls.is_intermediate(s) for s in inst_shapes):
            return inst_shapes

        if delete_history:
            # Of its shapes: by the transform, Maya takes that of what is under it too.
            own = cmds.listRelatives(obj, shapes=True, noIntermediate=True, fullPath=True)
            cls.delete_history(own, preserve_deformers=False)
            return cls.get_instanced_shapes(obj)

        # Not a warning: the visible geometry IS detached, which is what
        # callers want, and XformUtils.freeze_instanced_group bakes without
        # makeIdentity so a shared orig shape no longer blocks a freeze. Only
        # a fully independent datablock needs delete_history.
        if not quiet:
            import maya.api.OpenMaya as om

            # Caller-neutral wording: this runs under uninstance AND under
            # preserve_instancing, and naming one of them misreports the other.
            om.MGlobal.displayInfo(
                f"instance fork: '{CoreUtils.short_name(obj)}' keeps a shared "
                "intermediate (history) shape — forking it would empty the other "
                "instances. Pass delete_history=True for a fully independent copy."
            )
        return [s for s in inst_shapes if not cls.is_intermediate(s)]

    @staticmethod
    def _geometry_iterator(shape):
        """``MItGeometry`` over *shape*, or None when it carries no points.

        The None case is the whole point of having this separate from
        :meth:`_geometry_points`: it answers "can a point-writing op even
        reach this shape?" (a locator / camera shape: no) without paying to
        read a dense mesh's positions just to find out.

        A shape the iterator cannot bind to raises ``ValueError``
        ("MPyMItGeometry : no matching constructor found"), NOT the
        ``RuntimeError`` an unresolvable name raises — both are just "no
        points here", and missing the first let a locator abort the restore
        from inside its ``finally``.
        """
        import maya.api.OpenMaya as om

        try:
            sel = om.MSelectionList()
            sel.add(str(shape))
            return om.MItGeometry(sel.getDagPath(0))
        except (RuntimeError, ValueError):
            return None

    @classmethod
    def _geometry_points(cls, shape) -> Optional[List[float]]:
        """Flat OBJECT-space point list for *shape*, or None when it has none.

        Object space on purpose: two instances of one shape sit at different
        world positions by definition, so a world-space compare could never
        report a match.  ``MItGeometry`` covers mesh / NURBS / lattice alike,
        so the instancing scope is not mesh-only.
        """
        import maya.api.OpenMaya as om

        it = cls._geometry_iterator(shape)
        if it is None:
            return None
        return [c for p in it.allPositions(om.MSpace.kObject) for c in (p.x, p.y, p.z)]

    @classmethod
    def _geometry_matches(
        cls, a, b, tol: float = 1e-6, cache: Optional[Dict] = None
    ) -> bool:
        """True when *a* and *b* hold the same points, index for index.

        Deliberately stricter than ``GeometryMatcher.are_meshes_identical``
        (which registers one mesh onto another through a relative matrix):
        re-linking an instance edge does not move a transform, so the shapes
        have to already agree in the frame they will be shared in.  Anything
        looser would silently teleport geometry on restore.

        ``cache`` maps a stable KEY to that shape's points; pass
        ``(key, shape)`` pairs instead of bare paths to use it.  The restore
        compares each candidate against every cluster head, which is the one
        place re-reading a dense mesh per pair would hurt — and a path is not
        a safe cache key there, since the re-links between comparisons are
        themselves DAG edits.
        """
        if cache is None:
            pa, pb = cls._geometry_points(a), cls._geometry_points(b)
        else:
            pts = []
            for key, shape in (a, b):
                if key not in cache:
                    cache[key] = cls._geometry_points(shape)
                pts.append(cache[key])
            pa, pb = pts
        if pa is None or pb is None or len(pa) != len(pb):
            return False
        return all(abs(x - y) <= tol for x, y in zip(pa, pb))

    @staticmethod
    def _shading_engines(shape) -> List[str]:
        """The shading engines *shape* is assigned to, read by PATH so an
        instance-specific assignment is the one reported."""
        return [
            s
            for s in (cmds.listSets(object=str(shape), type=1) or [])
            if cmds.nodeType(s) == "shadingEngine"
        ]

    @classmethod
    def _relink_instanced_shape(cls, transform: str, shape: str, fork: str) -> bool:
        """Put *transform* back onto the shared *shape*, dropping its *fork*.

        The inverse of :meth:`_fork_instanced_shape`, and the reason the
        instancing scope can be a no-op round trip: the transform is never
        momentarily shapeless (the shared shape is instanced in BEFORE the
        fork is deleted), and no transform channel is touched — the object
        stays exactly where the operation left it.

        Uses ``cmds.parent -add -shape`` rather than
        ``MFnDagNode.addChild``, so the re-link lands on the undo queue with
        the rest of the operation.
        """
        sgs = cls._shading_engines(fork)
        try:
            cmds.parent(shape, transform, shape=True, add=True)
        except RuntimeError as e:
            cmds.warning(f"instance re-link failed for {transform}: {e}")
            return False

        # One node cannot carry a different name per DAG path, so the new
        # instance path is exactly *transform* + the shape's leaf.  (A leaf
        # collision under *transform* would have made the ``parent`` above
        # fail rather than rename anything — the fork's own rename already
        # side-stepped the canonical name when it was created.)
        relinked = f"{transform}|{shape.split('|')[-1]}"
        try:
            cmds.delete(fork)
        except RuntimeError as e:
            cmds.warning(f"instance re-link left a stray shape on {transform}: {e}")

        # Per-instance shading: the fork may have carried an assignment the
        # shared shape does not have (adding a DAG instance edge renumbers
        # ``instObjGroups``, so this is re-applied by path, not by index).
        if sgs and set(sgs) != set(cls._shading_engines(shape)):
            for sg in sgs:
                try:
                    cmds.sets(relinked, edit=True, forceElement=sg)
                except RuntimeError:
                    pass
        return True

    @classmethod
    @contextlib.contextmanager
    def preserve_instancing(
        cls, objects, delete_history: bool = False, quiet: bool = True
    ):
        """Run a shape-editing operation on instanced objects without dragging their siblings along.

        Any op that writes to a shape's POINTS — ``move -preserveGeometryPosition``
        (which is what Maya's Bake Pivot is built on), a freeze, a
        vertex-position restore — rewrites the *shared* datablock, so every
        instance of that shape visibly jumps by the same delta while the
        operated object appears to stay put.  This scope makes the edit local:

        1. **Enter** — fork every shared shape the targets carry
           (:meth:`_fork_instanced_shape`), so each target owns its points.
        2. **Body** — the operation runs against unique geometry and can only
           affect what was selected.
        3. **Exit** — re-instance in place: a fork whose points still match
           the shape it came from is re-linked to it, and forks that changed
           together (the usual case — every member of a group was operated
           on identically) are re-instanced onto each other.  Only forks with
           no match are left unique, which is exactly the case where sharing
           one datablock could no longer represent both objects.

        Nothing here moves a transform, and a restored member is only ever
        re-linked to geometry it already matches, so world placement is
        preserved end to end.  Objects that were not instanced to begin with
        cost one shape query, produce no record, and are otherwise untouched.

        Boundary: this guards shared SHAPE data.  A transform on several DAG
        paths (a member of an instanced GROUP) cannot carry per-path channels
        at all, and is left to the caller — see
        ``XformUtils.freeze_instanced_group``.

        Undo: the re-link is a ``cmds`` call and rides the undo queue, and the
        fork underneath it is recorded too (``_fork_instanced_shape`` has to
        reach for ``MFnDagNode.removeChild``, since ``parent -rm -s`` cannot
        break a shape instance, and records the cut through ``UndoRecorder``).
        So undoing an operation that left a member unique restores its
        instance edge along with its transform and points.

        Parameters:
            objects: The transforms the operation will act on.
            delete_history: Forwarded to the fork step for objects sharing an
                INTERMEDIATE (orig) shape — see :meth:`uninstance`.
            quiet: Suppress the report of shapes that could not be forked.

        Yields:
            list: The resolved long paths of *objects*.
        """
        targets = cmds.ls(CoreUtils.as_strings(objects), long=True) or []
        records = cls._fork_instanced_shapes(
            targets, delete_history=delete_history, quiet=quiet
        )
        try:
            yield targets
        finally:
            cls._restore_instanced_shapes(records)

    @classmethod
    def _fork_instanced_shapes(
        cls, targets: List[str], delete_history: bool = False, quiet: bool = True
    ) -> List[Dict[str, str]]:
        """Fork every shared shape on *targets*; return the restore manifest.

        Records are keyed by UUID rather than path: the operation running
        inside the scope is free to rename or re-parent its objects, and a
        stale path would silently skip the re-link.
        """
        records: List[Dict[str, str]] = []
        for obj in dict.fromkeys(targets):  # a repeated target forks nothing twice
            # Only point-carrying shapes are worth forking: they are the ones
            # a shape edit can write through, and the only ones the restore
            # can prove identical again.  Forking a locator/camera shape would
            # be a scene change the scope could never take back.
            inst_shapes = [
                s
                for s in cls._forkable_instanced_shapes(
                    obj, delete_history=delete_history, quiet=quiet
                )
                if cls._geometry_iterator(s) is not None
            ]

            transform_uuid = (cmds.ls(obj, uuid=True) or [""])[0]
            for shape in inst_shapes:
                source_uuid = (cmds.ls(shape, uuid=True) or [None])[0]
                fork = cls._fork_instanced_shape(obj, shape)
                if not fork or not source_uuid:
                    continue
                records.append(
                    {
                        "transform": transform_uuid,
                        "source": source_uuid,
                        "fork": (cmds.ls(fork, uuid=True) or [""])[0],
                    }
                )
        return records

    @staticmethod
    def _resolve_uuid(uuid: str) -> Optional[str]:
        found = cmds.ls(uuid, long=True) if uuid else []
        return found[0] if found else None

    @classmethod
    def _restore_instanced_shapes(cls, records: List[Dict[str, str]]) -> int:
        """Re-instance what the scope forked, wherever the geometry still agrees.

        Two passes, because both outcomes are legitimate:

        - against the ORIGINAL shape, which catches the partial selection
          (some members of a group were operated on, some were not, and the
          untouched ones must not be disturbed);
        - among the forks themselves, grouped by the shape they came from,
          which catches the ordinary case where every member was operated on
          identically and the whole group can be rebuilt.

        Returns the number of transforms re-instanced.
        """
        restored = 0
        # (transform path, source uuid, fork uuid, fork path)
        leftovers: List[Tuple[str, str, str, str]] = []
        # Keyed by UUID, not path: the re-links below are DAG edits, so a path
        # captured before one is not guaranteed to name the same node after.
        points: Dict[str, Optional[List[float]]] = {}

        for rec in records:
            transform = cls._resolve_uuid(rec["transform"])
            source = cls._resolve_uuid(rec["source"])
            fork = cls._resolve_uuid(rec["fork"])
            if not (transform and fork):  # deleted by the operation
                continue
            if source and cls._geometry_matches(
                (rec["fork"], fork), (rec["source"], source), cache=points
            ):
                restored += int(cls._relink_instanced_shape(transform, source, fork))
            else:
                leftovers.append((transform, rec["source"], rec["fork"], fork))

        # Cluster the changed forks by their originating shape: two objects
        # that were never instances of each other must not become instances
        # here just because they happen to match.
        heads: Dict[str, List[Tuple[str, str]]] = {}
        for transform, source_uuid, fork_uuid, fork in leftovers:
            head = next(
                (
                    h
                    for h in heads.setdefault(source_uuid, [])
                    if cls._geometry_matches((fork_uuid, fork), h, cache=points)
                ),
                None,
            )
            if head is None:
                heads[source_uuid].append((fork_uuid, fork))
            else:
                restored += int(cls._relink_instanced_shape(transform, head[1], fork))
        return restored

    @staticmethod
    def filter_duplicate_instances(nodes) -> List[str]:
        """Keep only one transform per instance group.

        Answers in full DAG paths. The representatives it picks are exactly
        the nodes whose leaf names a scene is most likely to repeat, and a
        caller that goes on to ADD nodes can invalidate a short name it was
        handed -- so callers had taken to re-expanding the result through
        ``cmds.ls(..., long=True)``, which re-introduces every node that
        merely SHARES the leaf. The path is already resolved here to build
        the dedupe key; returning it costs nothing.
        """
        transforms = NodeUtils.get_transform_node(nodes, returned_type="obj")
        if not isinstance(transforms, list):
            transforms = [transforms] if transforms else []
        filtered = []
        visited = set()
        for t in transforms:
            inst_group = NodeUtils.get_instances(t, return_parent_objects=True) or []
            resolved = (cmds.ls(t, long=True) or [t])[0]
            if not inst_group:
                key = (resolved,)
            else:
                long_paths = []
                for x in inst_group:
                    lp = cmds.ls(x, long=True) or [x]
                    long_paths.append(lp[0])
                key = tuple(sorted(long_paths))
            if key not in visited:
                visited.add(key)
                filtered.append(resolved)
        return filtered


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass

# -----------------------------------------------------------------------------
# Notes
# -----------------------------------------------------------------------------
