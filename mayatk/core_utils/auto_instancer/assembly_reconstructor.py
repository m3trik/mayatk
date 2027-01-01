# !/usr/bin/python
# coding=utf-8
"""Maya's side of taking combined meshes apart and putting repeated assemblies together.

The steps are pythontk's ``AssemblyReconstructorBase``;
:class:`MayaAssemblyReconstructorHost` is the scene they are done to.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    pass

import pythontk as ptk
from pythontk.core_utils.engines.instancing.assembly_reconstructor import (
    ASSEMBLY_TAG_ATTR,
    CANONICAL_BAKE_PREFIX,
    AssemblyReconstructorBase,
)

# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.auto_instancer.geometry_matcher import GeometryMatcher
from mayatk.core_utils.undo_recorder import UndoRecorder
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.xform_utils._xform_utils import XformUtils


class MayaAssemblyReconstructorHost:
    """pythontk's ``AssemblyReconstructorHost`` over the open Maya scene. A node is a
    transform's full path, found again by its UUID."""

    # ------------------------------------------------------------------ the scene
    def live(self, nodes: Iterable[Any]) -> List[str]:
        found = (cmds.ls(str(node), long=True) for node in nodes)
        return [paths[0] for paths in found if paths]

    def identity(self, node: str) -> str:
        """*node*'s UUID, which :meth:`live` takes as it does a path."""
        return cmds.ls(node, uuid=True)[0]

    def names(self, node: str) -> Tuple[str, str]:
        return CoreUtils.short_name(node), node

    def instanced(self, nodes: Sequence[str]) -> Set[str]:
        def shared(node: str) -> bool:
            shape = GeometryMatcher.HOST.shape(node)
            return shape is not None and om.MFnDagNode(shape).parentCount() > 1

        return {node for node in nodes if shared(node)}

    def shell_count(self, node: str, mesh: str) -> int:
        return int(cmds.polyEvaluate(mesh, shell=True))

    def measure(self, node: str, mesh: str) -> Tuple[Sequence[float], float]:
        area = cmds.polyEvaluate(mesh, worldArea=True)
        return cmds.exactWorldBoundingBox(node), float(area)

    def assembly_groups(self) -> List[str]:
        tagged = f"*.{ASSEMBLY_TAG_ATTR}"
        return cmds.ls(tagged, objectsOnly=True, long=True, recursive=True) or []

    # ------------------------------------------------------------------ edits
    def separate(self, node: str) -> List[str]:
        """*node* is left without a shape, over its shells."""
        return self.live(cmds.polySeparate(node, constructionHistory=False))

    def group(self, nodes: List[str], center: Sequence[float]) -> str:
        group = cmds.group(empty=True, name="Assembly_1")
        cmds.addAttr(group, longName=ASSEMBLY_TAG_ATTR, attributeType="bool")
        cmds.setAttr(f"{group}.{ASSEMBLY_TAG_ATTR}", True)
        turned = cmds.xform(nodes[0], query=True, rotation=True, worldSpace=True)
        # The angles are read in the order the node turns in.
        cmds.setAttr(f"{group}.rotateOrder", cmds.getAttr(f"{nodes[0]}.rotateOrder"))
        cmds.xform(group, translation=center, rotation=turned, worldSpace=True)
        cmds.parent(nodes, group)
        return self.live([group])[0]

    def join(self, nodes: List[str], name: str) -> str:
        joined = cmds.polyUnite(
            nodes, name=name, constructionHistory=False, mergeUVSets=True
        )
        mesh = self.live(joined[:1])[0]
        if cmds.listRelatives(mesh, parent=True):
            mesh = self.live(cmds.parent(mesh, world=True))[0]
        return mesh

    def discard_empty(self, nodes: List[str]) -> None:
        empty = [node for node in nodes if not cmds.listRelatives(node, children=True)]
        if empty:
            cmds.delete(empty)

    def belongs(self, node: str) -> None:
        """Nothing: what is in a set is no part of another mesh at all (:meth:`ties`)."""

    # ------------------------------------------------------------------ ties
    #: The attributes that say where a transform stands.
    _PLACE = frozenset(
        ("translate", "rotate", "scale", "shear", "rotateOrder", "rotateAxis")
        + ("jointOrient", "offsetParentMatrix", "inheritsTransform")
        + ("rotatePivot", "rotatePivotTranslate", "scalePivot", "scalePivotTranslate")
    )
    #: And those worked out from them.
    _PLACED = frozenset(
        ("matrix", "inverseMatrix", "worldMatrix", "worldInverseMatrix", "xformMatrix")
        + ("parentMatrix", "parentInverseMatrix", "boundingBox", "center")
    )
    #: What this toolkit notes on a transform: where a freeze or this tool moved its frame
    #: from, as it did before 2026 too (nothing reads that now), and the mark of a group it
    #: made.
    _NOTED = frozenset(
        f"{prefix}_{part}"
        for prefix in ("original", CANONICAL_BAKE_PREFIX)
        for part in ("T_bake", "T_cm", "R_bake", "S_bake", "opm_bake")
    ) | {ASSEMBLY_TAG_ATTR, "original_worldMatrix"}
    _NOTED |= {"original_rotatePivot", "original_scalePivot"}

    def ties(
        self, nodes: Sequence[str], parting: bool = False, turned: bool = True
    ) -> Dict[str, str]:
        """One reads *turned* for nothing: a texture that UVs do not place goes by a node
        of its own (``place3dTexture``), not by the frame of what wears it."""
        above: Dict[str, Optional[str]] = {}
        found = {}
        for node in nodes:
            reason = self._frame_tie(node)
            if reason is None and parting:
                reason = self._whole_tie(node, above)
            if reason:
                found[node] = reason
        return found

    def _frame_tie(self, node: str) -> Optional[str]:
        """Why *node*'s frame has to stay, or ``None``."""
        dag = GeometryMatcher.HOST.dag(node)
        reason = self._place_tie(dag)
        if reason is None:
            shapes = NodeUtils.get_shapes(node)
            if len(shapes) > 1:
                return "drawing something else too"
            for at in range(dag.childCount()):
                child = dag.child(at)
                if child.hasFn(om.MFn.kTransform) and self._place_tie(
                    om.MDagPath(dag).push(child)
                ):
                    return "holding what is keyed, followed or locked"
        return reason

    def _place_tie(self, dag: "om.MDagPath") -> Optional[str]:
        """Why the transform *dag* has to stand as it does, or ``None``."""
        node, connected = dag.node(), GeometryMatcher.HOST.connected
        if self._PLACE.intersection(connected(node, incoming=True)):
            return "keyed, driven or constrained"
        read = connected(node, incoming=False)
        if not (self._PLACE | self._PLACED).isdisjoint(read):
            return "followed by something"
        depend = om.MFnDependencyNode(node)
        for name in ("translate", "rotate"):
            plug = depend.findPlug(name, False)
            if plug.isLocked or any(plug.child(axis).isLocked for axis in range(3)):
                return "locked channels"
        return None

    def _whole_tie(self, node: str, above: Dict[str, Optional[str]]) -> Optional[str]:
        """Why *node* has to stay one and where it is in the tree, or ``None``.

        Parameters:
            above: What was found of each transform nodes stand beneath, kept from one
                call to the next.
        """
        read = GeometryMatcher.HOST
        dag = read.dag(node)
        if not read.shape(node).isVisible():
            return "hidden"
        if om.MFnDagNode(dag).instanceCount(True) > 1:
            return "standing in several places"
        if read.connected(dag.node(), incoming=True).keys() - {"drawOverride"}:
            return "keyed, driven or constrained"
        if read.sets(dag.node()):
            return "in a selection set"
        own = set(cmds.listAttr(node, userDefined=True) or ()) - self._NOTED
        own -= ptk.FbxFile.own_properties(own) | ptk.MeshConvert.HOST_PROPERTIES
        own -= AssemblyReconstructorBase.map_channels(
            own, lambda name: cmds.getAttr(f"{node}.{name}")
        )
        if own:
            return f"own attributes: {ptk.StrUtils.listed(sorted(own), 3)}"
        while dag.length() > 1:
            dag.pop()
            path = dag.fullPathName()
            if path not in above:
                place = {*self._PLACE, *self._PLACED, "visibility"}
                moves = dag.hasFn(om.MFn.kJoint) or any(
                    place.intersection(read.connected(dag.node(), incoming))
                    for incoming in (True, False)
                )
                above[path] = "standing beneath what moves" if moves else None
            if above[path]:
                return above[path]
        return None

    # ------------------------------------------------------------------ frames
    def center(self, node: str, mesh: str) -> None:
        XformUtils.store_transforms(node, prefix=CANONICAL_BAKE_PREFIX)
        fn = CoreUtils.get_mfn_mesh(mesh)
        points = fn.getPoints(om.MSpace.kWorld)
        middle = GeometryMatcher.HOST.world_points(node, mesh).mean(axis=0)
        cmds.xform(node, translation=middle.tolist(), worldSpace=True)
        self._stand(fn, points)
        cmds.xform(node, centerPivots=True)

    def turn(self, node: str, mesh: str, basis: "om.MMatrix") -> None:
        fn = CoreUtils.get_mfn_mesh(mesh)
        points = fn.getPoints(om.MSpace.kWorld)
        # Locked normals are in the node's own space, and would turn with it.
        locked = self._locked_normals(fn)
        angles = om.MTransformationMatrix(basis).rotation()
        angles.reorderIt(cmds.getAttr(f"{node}.rotateOrder"))
        cmds.xform(node, rotation=[math.degrees(a) for a in angles], worldSpace=True)
        self._stand(fn, points)
        if locked is not None:
            faces, vertices, normals = locked
            with UndoRecorder.record() as recorder, recorder.normals(fn):
                fn.setFaceVertexNormals(normals, faces, vertices, om.MSpace.kWorld)

    @staticmethod
    def _stand(fn: "om.MFnMesh", points: "om.MPointArray") -> None:
        """Put the vertices back at *points* in the world, after their frame moved."""
        with UndoRecorder.record() as recorder, recorder.points(fn):
            fn.setPoints(points, om.MSpace.kWorld)

    @staticmethod
    def _locked_normals(fn: "om.MFnMesh") -> Optional[Tuple[list, list, list]]:
        """The face-vertex normals that are locked, as ``(faces, vertices, vectors)`` in
        the world, or ``None``: the rest are worked out from the geometry."""
        locked = [fn.isNormalLocked(at) for at in range(fn.numNormals)]
        if not any(locked):
            return None
        counts, used = fn.getNormalIds()
        corners = fn.getVertices()[1]
        normals = fn.getNormals(om.MSpace.kWorld)
        faces = (face for face, count in enumerate(counts) for _ in range(count))
        held = [
            (face, vertex, om.MVector(normals[at]))
            for face, vertex, at in zip(faces, corners, used)
            if locked[at]
        ]
        return tuple(map(list, zip(*held)))


class AssemblyReconstructor(AssemblyReconstructorBase):
    """pythontk's ``AssemblyReconstructorBase`` bound to
    :class:`MayaAssemblyReconstructorHost`."""

    HOST = MayaAssemblyReconstructorHost()
