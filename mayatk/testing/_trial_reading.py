# !/usr/bin/python
# coding=utf-8
"""What a tool did to a scene of Maya."""

from typing import Any, Dict, Iterator, Sequence, Set, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    pass
import numpy as np
import pythontk as ptk

from mayatk.testing._trial_scenes import MayaTrialScenes


class MayaTrialReading:
    """What a tool could change in a scene of ``MayaTrialHost``, by kind and name: its settings, where each
    object is and how it is held, all of each mesh, a material's values, and of any other node that it is there."""

    #: The values a kind of material has, found once: asking takes as long as reading them all.
    _VALUES: Dict[str, Sequence[str]] = {}

    def read(self) -> Dict[Tuple[str, str], Any]:
        reading: Dict[Tuple[str, str], Any] = {("setting", "scene"): MayaTrialScenes.settings()}
        for path in self._paths(om.MFn.kTransform):
            name = path.fullPathName()
            node = om.MFnTransform(path)
            channels = [node.findPlug(c, False) for c in ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz", "v")]
            reading["object", name] = (
                self._numbers(path.inclusiveMatrix()),
                tuple(plug.isLocked for plug in channels),
                tuple(plug.source().name() for plug in channels if plug.isDestination),
                channels[-1].asBool(),
                node.rotationOrder(),
                tuple((added, self._value(f"{name}.{added}")) for added in cmds.listAttr(name, userDefined=True) or ()),
            )
            reading["pivot", name] = self._numbers(list(node.rotatePivot(om.MSpace.kWorld))[:3])
        for path in self._paths(om.MFn.kMesh):
            mesh = om.MFnMesh(path)
            if mesh.isIntermediateObject:
                continue
            name = path.fullPathName()
            points = np.array(mesh.getPoints(om.MSpace.kWorld)).reshape(-1, 4)[:, :3]
            counts, corners = (np.array(part, dtype=int) for part in mesh.getVertices())
            normals = np.array(mesh.getNormals(om.MSpace.kWorld)).reshape(-1, 3)[list(mesh.getNormalIds()[1])]
            # Soft or not: what an edge of no length joins says nothing.
            normals[np.isin(corners, ptk.MeshCorners(points, counts, corners, None).joined_in_place(1e-5))] = 0
            reading["points", name] = points.ravel()
            reading["facing", name] = (points[corners] + normals).ravel()
            reading["mesh", name] = (
                tuple(map(tuple, mesh.getVertices())),
                tuple(map(mesh.isEdgeSmooth, range(mesh.numEdges))) if mesh.numEdges < 5000 else 0,
                tuple(self._uvs(mesh, uv_set) for uv_set in mesh.getUVSetNames()),
                tuple(self._colors(mesh, colors) for colors in mesh.getColorSetNames()),
                self._shaders(mesh, path.instanceNumber()),
            )
        for name in set(cmds.ls(dependencyNodes=True)) - set(cmds.ls(dag=True)) - self._numbered():
            reading["node", name] = True
        for name in cmds.ls(materials=True):
            kind = cmds.nodeType(name)
            if kind not in self._VALUES:
                self._VALUES[kind] = [v for v in cmds.listAttr(name, keyable=True, scalar=True) or () if "." not in v]
            reading["node", name] = self._numbers([cmds.getAttr(f"{name}.{value}") for value in self._VALUES[kind]])
        return reading

    def owned(self, given: Sequence[str]) -> Set[Tuple[str, str]]:
        nodes = cmds.ls(cmds.ls(given, objectsOnly=True, long=True) or [], long=True) if given else []
        tops = [n.rpartition("|")[0] if cmds.objectType(n, isAType="shape") else n for n in nodes]
        if not tops:
            return set()
        under = cmds.ls(tops, dag=True, allPaths=True, long=True) or []
        keys = {(kind, name) for name in under for kind in ("object", "pivot", "points", "facing", "mesh")}
        shapes = cmds.ls(under, shapes=True, long=True) or []
        # A shape shared with an instance is the instance's too, whose place is its own.
        for path in cmds.ls(shapes, allPaths=True, long=True) or []:
            keys |= {("points", path), ("facing", path), ("mesh", path)}
        beside = set(cmds.listHistory(shapes) or []) if shapes else set()
        beside |= set(cmds.listConnections(under, source=True, destination=True) or [])
        beside |= set(cmds.listHistory(shapes, future=True) or []) if shapes else set()
        return keys | {("node", name) for name in beside if not cmds.ls(name, dag=True)}

    @staticmethod
    def _numbers(values: Sequence[float]) -> np.ndarray:
        """As the trial reads them: one to within a thousandth."""
        return np.array(values, dtype=float).ravel()

    @staticmethod
    def _paths(kind: int) -> Iterator["om.MDagPath"]:
        """Every path of a kind of DAG node: an instanced one is there once for each."""
        walk = om.MItDag(om.MItDag.kDepthFirst, kind)
        while not walk.isDone():
            for path in om.MDagPath.getAllPathsTo(walk.currentItem()):
                yield path
            walk.next()

    @classmethod
    def _uvs(cls, mesh: "om.MFnMesh", name: str) -> Tuple[Any, ...]:
        us, vs = mesh.getUVs(name)
        return name, cls._numbers(us), cls._numbers(vs), *map(tuple, mesh.getAssignedUVs(name))

    @classmethod
    def _colors(cls, mesh: "om.MFnMesh", name: str) -> Tuple[Any, ...]:
        return name, cls._numbers(mesh.getFaceVertexColors(name))

    @staticmethod
    def _shaders(mesh: "om.MFnMesh", instance: int) -> Tuple[str, ...]:
        """What each face wears."""
        try:
            shaders, faces = mesh.getConnectedShaders(instance)
        except RuntimeError:  # a tool can leave a mesh whose sets are half gone
            return ("unreadable",)
        names = ["", *(om.MFnDependencyNode(shader).name() for shader in shaders)]
        return tuple(names[face + 1] for face in faces)

    @staticmethod
    def _value(attribute: str) -> Any:
        """A value of an attribute someone added; ``None`` of a kind that has none to compare."""
        try:
            return cmds.getAttr(attribute)
        except (RuntimeError, ValueError):
            return None

    @staticmethod
    def _numbered() -> Set[str]:
        """Maya's own bookkeeping of which faces have which shader. Its undo makes these anew, a plain
        ``instance`` with one undo leaves two more, so they tell nothing of a tool."""
        return set(cmds.ls(type=("groupId", "groupParts")) or [])
