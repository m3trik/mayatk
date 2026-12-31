# !/usr/bin/python
# coding=utf-8
"""The auto-instancer's geometry matching over Maya meshes.

What makes two meshes, or two hierarchies of them, one is pythontk's
``GeometryMatcherBase``; :class:`MayaGeometryMatcherHost` is what it reads of the scene.
A node is a transform's path, a mesh its shape's (the first of an instanced one's), a
matrix an ``om.MMatrix`` (rows, for row vectors, as the model's are).
"""

from __future__ import annotations

from typing import Any, Dict, Hashable, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    pass

from pythontk.core_utils.engines.instancing.geometry_matcher import (
    GeometryMatcherBase,
)

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.xform_utils._xform_utils import XformUtils


class MayaGeometryMatcherHost:
    """pythontk's ``GeometryMatcherHost`` over Maya's transforms and meshes."""

    #: What a new shape has of what says how a shape is drawn, but for the viewport's own
    #: options: an importer sets ``backfaceCulling`` on some copies of a mesh.
    _SETTINGS = {
        "visibility": 1, "lodVisibility": 1, "template": 0, "hideOnPlayback": 0,
        "castsShadows": 1, "receiveShadows": 1, "holdOut": 0, "motionBlur": 1,
        "primaryVisibility": 1, "smoothShading": 1, "visibleInReflections": 1,
        "visibleInRefractions": 1, "ignoreSelfShadowing": 0, "doubleSided": 1,
        "opposite": 0,
        "overrideEnabled": 0, "overrideVisibility": 1, "overrideDisplayType": 0,
        "overrideShading": 1, "overrideColor": 0, "displaySmoothMesh": 0,
        "smoothLevel": 2, "renderSmoothLevel": 2, "useSmoothPreviewForRender": 1,
        "aiOpaque": 1, "aiMatte": 0, "aiSelfShadows": 1, "aiVisibleInVolume": 1,
        "aiVisibleInDiffuseReflection": 1, "aiVisibleInSpecularReflection": 1,
        "aiVisibleInDiffuseTransmission": 1, "aiVisibleInSpecularTransmission": 1,
        "aiSubdivType": 0, "aiSubdivIterations": 1, "aiSubdivUvSmoothing": 0,
        "aiDispHeight": 1, "aiDispZeroValue": 0, "aiDispAutobump": 0,
    }  # fmt: skip
    KEPT_APART = ("vertex colors", "creases", "holes")
    #: The history of a mesh that moves; the rest only made it.
    _MOVING = ("geometryFilter", "animCurve", "expression", "time")
    #: What puts a node, or faces and vertices of it, in a set, a shading group included.
    _MEMBER = {"instObjGroups", "compInstObjGroups"}
    #: What history, edits of its points and UVs and a shading group connect to a mesh.
    _MADE = {"inMesh", "tweakLocation", "uvSet"} | _MEMBER

    @staticmethod
    def dag(path: str) -> "om.MDagPath":
        return om.MGlobal.getSelectionListByName(path).getDagPath(0)

    @classmethod
    def first_path(cls, path: str) -> str:
        """The first of the paths of what *path* names, which has several where it, or
        what it stands beneath, is instanced."""
        dag = cls.dag(path)
        if dag.isInstanced():
            dag = om.MDagPath.getAPathTo(dag.node())
        return dag.fullPathName()

    @staticmethod
    def connected(node: "om.MObject", incoming: bool) -> Dict[str, List["om.MPlug"]]:
        """The attributes of *node* that something drives or, not *incoming*, reads: the
        plugs, by the name of the whole attribute (``translate`` for its X)."""
        found: Dict[str, List["om.MPlug"]] = {}
        for plug in om.MFnDependencyNode(node).getConnections():
            if plug.isDestination if incoming else plug.isSource:
                name = plug.partialName(useFullAttributePath=True, useLongNames=True)
                found.setdefault(name.split(".")[0].split("[")[0], []).append(plug)
        return found

    @classmethod
    def sets(cls, node: "om.MObject") -> Set[str]:
        """The sets *node*, or faces or vertices of it, are in: not those that shade it, nor
        what an isolated view shows."""
        read = cls.connected(node, incoming=False)
        members = [at for name in cls._MEMBER for at in read.get(name, ())]
        holders = [to.node() for member in members for to in member.destinations()]
        found = {
            om.MFnDependencyNode(holder).name()
            for holder in holders
            if holder.hasFn(om.MFn.kSet) and not holder.hasFn(om.MFn.kShadingEngine)
        }
        panels = cmds.getPanel(type="modelPanel") or () if found else ()
        return found - {cmds.isolateSelect(p, query=True, viewObjects=True) for p in panels}

    @classmethod
    def _mfn(cls, mesh: str, node: Optional[str] = None) -> "om.MFnMesh":
        """*mesh*, as *node* draws it where that matters: its place in the world, and
        what it wears, are each instance's own."""
        return om.MFnMesh(cls.dag(f"{node}|{mesh.rpartition('|')[2]}" if node else mesh))

    @staticmethod
    def _xyz(points: Iterable) -> np.ndarray:
        """An API array of points or vectors as ``(n, 3)``."""
        return np.array([(p.x, p.y, p.z) for p in points], dtype=float).reshape(-1, 3)

    def kind(self, node: str) -> Optional[Hashable]:
        """The type of *node*'s first shape that is no intermediate one or, with none, of
        a node that is more than a plain transform (a joint)."""
        kind = cmds.nodeType(NodeUtils.get_shape(node) or node)
        return None if kind == "transform" else kind

    def mesh(self, node: str) -> Optional[str]:
        """The shape :meth:`kind` tells of, where that is a mesh. One with no points is
        none: ``MFnMesh`` takes no such shape."""
        shape = self.shape(node)
        try:
            if shape is None or not shape.hasFn(om.MFn.kMesh):
                return None
            has_points = om.MFnMesh(shape).numVertices
        except ValueError:
            return None
        return self.first_path(shape.fullPathName()) if has_points else None

    @classmethod
    def shape(cls, node: str) -> Optional["om.MDagPath"]:
        """The first shape of *node* that is no intermediate one."""
        dag = cls.dag(node)
        for at in range(dag.numberOfShapesDirectlyBelow()):
            shape = om.MDagPath(dag).extendToShape(at)
            if not om.MFnDagNode(shape).isIntermediateObject:
                return shape
        return None

    def counts(self, mesh: str) -> Tuple[int, int, int]:
        fn = self._mfn(mesh)
        return fn.numVertices, fn.numEdges, fn.numPolygons

    def points(self, mesh: str) -> np.ndarray:
        return self._xyz(self._mfn(mesh).getPoints(om.MSpace.kObject))

    def world_points(self, node: str, mesh: str) -> np.ndarray:
        return self._xyz(self._mfn(mesh, node).getPoints(om.MSpace.kWorld))

    def corner_normals(self, mesh: str) -> np.ndarray:
        """``getNormals`` has the normals drawn, the locked ones included;
        ``getVertexNormals`` averages the faces' and leaves those out."""
        fn = self._mfn(mesh)
        normals = self._xyz(fn.getNormals(om.MSpace.kObject))
        return normals[np.array(fn.getNormalIds()[1], dtype=int)]

    def uv_sets(self, mesh: str) -> List[str]:
        return list(self._mfn(mesh).getUVSetNames())

    def uvs(self, mesh: str, name: str) -> np.ndarray:
        fn = self._mfn(mesh)
        # As whole numbers, which an array of none is not.
        mapped, used = (np.array(part, dtype=int) for part in fn.getAssignedUVs(name))
        corners = np.array(fn.getVertices()[0])
        found = np.full((corners.sum(), 2), np.nan)
        found[np.repeat(mapped > 0, corners)] = np.column_stack(fn.getUVs(name))[used]
        return found

    def _worn(self, node: str, mesh: str) -> Tuple[List[str], Sequence[int]]:
        """The shading groups on *mesh* as *node* draws it (instances of one shape may
        wear different ones), and which of them each face wears."""
        fn = self._mfn(mesh, node)
        groups, worn = fn.getConnectedShaders(fn.dagPath().instanceNumber())
        return [om.MFnDependencyNode(group).name() for group in groups], worn

    def materials(self, node: str, mesh: str) -> Set[str]:
        """The names of the shading groups on *mesh*."""
        return {CoreUtils.leaf_name(group) for group in self._worn(node, mesh)[0]}

    def faces(self, mesh: str) -> Tuple[np.ndarray, np.ndarray]:
        corners, vertices = self._mfn(mesh).getVertices()
        return np.array(corners, dtype=int), np.array(vertices, dtype=int)

    def face_materials(self, node: str, mesh: str) -> np.ndarray:
        """The shading group on each face."""
        names, worn = self._worn(node, mesh)
        return np.array([*names, ""])[np.array(worn, dtype=int)]

    def carried(self, node: str, mesh: str) -> Dict[str, Any]:
        """A deformed or keyed shape is no other's twin, nor is one that something reads;
        history that only made it is let go, as deleting it would."""
        fn = self._mfn(mesh)
        depend = om.MFnDependencyNode(fn.object())
        held: Dict[str, Any] = {}

        settings = {
            name: depend.findPlug(name, False).asDouble()
            for name in self._SETTINGS
            if depend.hasAttribute(name)
        }
        settings = {n: v for n, v in settings.items() if v != self._SETTINGS[n]}
        driven = self.connected(fn.object(), incoming=True)
        layer = driven.pop("drawOverride", None)
        if layer:
            settings["layer"] = layer[0].source().name()
        if settings:
            held["render settings"] = settings

        history = cmds.listHistory(mesh) if "inMesh" in driven else ()
        if driven.keys() - self._MADE or (history and cmds.ls(history, type=self._MOVING)):
            held["deformers or keys"] = mesh
        if self.sets(fn.object()):
            held["selection sets"] = mesh
        for name, plugs in self.connected(fn.object(), incoming=False).items():
            if name in self._MEMBER:
                continue
            read = [at.name() for plug in plugs for at in plug.destinations()]
            by = cmds.ls(read, objectsOnly=True)
            if name == "message":
                if cmds.ls(by, type="lightLinker"):  # a light it is not lit by
                    held["light links"] = mesh
            elif set(by).difference(cmds.ls(history)):  # its own history reads it too
                held["followers"] = mesh

        for name in fn.getColorSetNames():
            colors = fn.getFaceVertexColors(name)
            held[f"vertex colors {name}"] = np.array([(c.r, c.g, c.b, c.a) for c in colors])
        creases = self._creases(fn)
        if len(creases):
            held["creases"] = creases
        holes = fn.getInvisibleFaces()
        if len(holes):
            held["holes"] = np.array(holes)
        own = cmds.listAttr(mesh, userDefined=True)
        if own:
            held["attributes"] = {name: self._value(f"{mesh}.{name}") for name in own}
        return held

    @staticmethod
    def _creases(fn: "om.MFnMesh") -> np.ndarray:
        """Each creased edge and vertex: the vertices of it, and how sharp it is."""
        found = []
        for read, ends in (
            (fn.getCreaseEdges, fn.getEdgeVertices),
            (fn.getCreaseVertices, lambda vertex: (vertex, vertex)),
        ):
            try:
                found += [(*sorted(ends(at)), value) for at, value in zip(*read())]
            except RuntimeError:  # it has none
                pass
        return np.array(sorted(found))

    @staticmethod
    def _value(plug: str) -> Any:
        """What *plug* holds, or ``None`` where it holds no value (a compound's, a
        message's)."""
        try:
            return cmds.getAttr(plug)
        except (RuntimeError, ValueError, TypeError):
            return None

    def signature_points(
        self, node: str, points: np.ndarray, any_size: bool
    ) -> np.ndarray:
        """The points in the space *node* was modeled in, whatever size may match: a
        freeze leaves its matrix on the node, so a frozen copy is measured less it and
        signs as its unfrozen twin does."""
        normalizer = self._prefreeze_normalizer(node)
        if normalizer is None:
            return points
        rows = self.rows(normalizer)
        return points @ rows[:3, :3] + rows[3, :3]

    @staticmethod
    def _prefreeze_normalizer(transform: str) -> Optional["om.MMatrix"]:
        """Matrix mapping *transform*'s CURRENT object space back to its
        authored (pre-freeze) one, or ``None`` when there is nothing to undo.

        A freeze bakes the old local matrix into the points, so the inverse of
        the stored bake is what puts a frozen copy back in the same space as
        its unfrozen twin - the difference between the two being invisible to
        any measurement taken in the live object space.

        Returns ``None`` for an unstamped node (nothing to normalize) and for a
        singular / non-finite bake (a stale stamp that
        ``XformUtils.repair_stored_transforms`` should heal) rather than
        propagating garbage into the signature.

        A bake is only trusted when the node's live channels sit at identity -
        the same proof ``repair_stored_transforms`` uses to classify a bake as
        trustworthy. Legacy scenes carry stamps for freezes that were SKIPPED
        (the object kept its channels), and normalizing by one of those would
        push a perfectly matchable mesh out of alignment with its twin -
        turning a stale stamp into a silent MISSED instance rather than a
        slow one.
        """
        stored = XformUtils.get_stored_transforms(transform)
        if stored is None:
            return None
        if not XformUtils.channels_at_identity(transform):
            return None
        try:
            inverse = stored["matrix"].inverse()
        except (RuntimeError, ZeroDivisionError):
            return None
        values = [inverse.getElement(r, c) for r in range(4) for c in range(4)]
        if not all(np.isfinite(values)):
            return None
        return inverse

    def children(self, node: str) -> List[str]:
        """Not the constraints, which Maya keeps beneath what they hold: a copy that is
        constrained is still one, and keeps its own."""
        beneath = NodeUtils.get_children(node, type="transform", full_path=True)
        held = cmds.ls(beneath, type="constraint", long=True) if beneath else ()
        return [child for child in beneath if child not in held]

    def offset(self, node: str) -> Tuple[float, float, float]:
        """The translate channels' reading, which a moved pivot sets apart from the
        matrix's."""
        return tuple(XformUtils.get_translation(node, world=False))

    def local_rows(self, node: str) -> np.ndarray:
        return self.rows(XformUtils.get_object_matrix(node, world=False))

    def matrix(self, rows: Sequence[float]) -> "om.MMatrix":
        return om.MMatrix(np.asarray(rows, dtype=float).ravel().tolist())

    def rows(self, matrix: Any) -> np.ndarray:
        """Also of a plain array of 16."""
        return np.array(matrix, dtype=float).reshape(4, 4)


class GeometryMatcher(GeometryMatcherBase):
    """pythontk's ``GeometryMatcherBase`` bound to :class:`MayaGeometryMatcherHost`."""

    HOST = MayaGeometryMatcherHost()
