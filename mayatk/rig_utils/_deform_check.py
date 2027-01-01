# !/usr/bin/python
# coding=utf-8
"""How skinned meshes deform, read for ``pythontk.DeformCheck``: the reader of
:meth:`mayatk.SkinUtils.get_deform_check` and :meth:`~mayatk.SkinUtils.compare_deform`. Nothing here is
called directly.
"""

from typing import List, Mapping, Optional, Sequence, Tuple

try:
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.components import Components


class _DeformCheckInternal:
    """``_deform_readings`` and its helpers; see the module docstring."""

    @classmethod
    def _deform_readings(cls, groups: Sequence, poses) -> List["ptk.DeformReading"]:
        """The meshes of each of *groups* as they deform, in the world, read as one."""
        held = [[shape for _, shape in Components._mesh_transform_shapes(group)] for group in groups]
        for group, shapes in zip(groups, held):
            if not shapes:
                raise ValueError(f"None of these is a mesh: {group}")
        paths = {shape: Components._mesh_dag_path(shape) for shapes in held for shape in shapes}
        points, still, changed = {shape: {} for shape in paths}, {}, cmds.file(query=True, modified=True)
        now, unit = oma.MAnimControl.currentTime(), om.MTime.uiUnit()

        def go(frame: float) -> None:
            oma.MAnimControl.setCurrentTime(om.MTime(float(frame), unit))

        with CoreUtils.suspended_refresh():
            try:
                for name in ptk.DeformCheck.through(poses, go):
                    for shape, path in paths.items():
                        fn = om.MFnMesh(path)
                        if shape not in still:  # the first pose, which the two are matched in
                            rows, faces = cls._triangles(fn)
                            still[shape] = rows, cls._deform_skin(path, rows), faces
                        points[shape][name] = cls._points(fn, om.MSpace.kWorld)
            finally:
                if isinstance(poses, list):  # to set it would undo what was posed by hand and has no key
                    oma.MAnimControl.setCurrentTime(now)
                if not changed and not isinstance(poses, Mapping):  # reading a skin counts as a change to Maya
                    cmds.file(modified=False)
        read = {
            shape: ptk.DeformReading(rows, points[shape], skin, faces) for shape, (rows, skin, faces) in still.items()
        }
        return [ptk.DeformReading.joined([read[shape] for shape in shapes]) for shapes in held]

    @staticmethod
    def _points(fn, space) -> np.ndarray:
        return np.array(fn.getPoints(space), float).reshape(-1, 4)[:, :3]

    @staticmethod
    def _triangles(fn) -> Tuple[np.ndarray, np.ndarray]:
        """The triangles of a mesh, and the face each is of."""
        counts, corners = fn.getTriangles()
        return np.array(corners, np.int64).reshape(-1, 3), np.repeat(np.arange(len(counts)), counts)

    @staticmethod
    def _plug_matrix(plug) -> np.ndarray:
        """What a matrix plug holds, for column vectors: Maya's are for rows."""
        return np.array(om.MFnMatrixData(plug.asMObject()).matrix()).reshape(4, 4).T

    @classmethod
    def _deform_skin(cls, path, rows) -> Optional["ptk.DeformSkin"]:
        """What the skinCluster of the mesh at *path*, of the triangles *rows*, holds it with as it stands;
        ``None`` for none."""
        from mayatk.rig_utils.skinning import SkinUtils

        name = SkinUtils.get_skin_cluster(path.fullPathName())
        if not name:
            return None
        fn = SkinUtils._skin_fn(name)
        node = om.MFnDependencyNode(fn.object())
        try:
            index = int(fn.indexForOutputShape(path.node()))
        except RuntimeError:  # the skin is of a mesh this one was made from
            return None
        # Read before what the skin gives is asked for, which may be worked out in the same place.
        given = cls._points(
            om.MFnMesh(node.findPlug("input", False).elementByLogicalIndex(index).child(0).asMObject()),
            om.MSpace.kObject,
        )
        mesh, influences = om.MFnMesh(path), fn.influenceObjects()
        names = [influence.fullPathName() for influence in influences]
        place = {name: i for i, name in enumerate(names)}
        world, bind = (node.findPlug(attribute, False) for attribute in ("matrix", "bindPreMatrix"))
        slots = [fn.indexForInfluenceObject(influence) for influence in influences]
        if mesh.numVertices < len(given):  # getWeights gives no more rows than the mesh has now
            weights = cls._listed_weights(node.findPlug("weightList", False), len(given), slots)
        else:
            every = om.MFnSingleIndexedComponent()
            whole = every.create(om.MFn.kMeshVertComponent)
            every.setCompleteData(len(given))
            weights = np.array(fn.getWeights(path, whole)[0], float).reshape(len(given), -1)
        if node.findPlug("normalizeWeights", False).asInt() == 2:  # made to add up to 1 as it deforms
            total = weights.sum(axis=1, keepdims=True)
            weights = weights / np.where(total > 0, total, 1)
        weights = weights * node.findPlug("envelope", False).asFloat()  # the rest leaves a vertex where it is
        vertices, which = np.nonzero(weights)
        stands, unbound = (
            np.stack([cls._plug_matrix(plug.elementByLogicalIndex(slot)) for slot in slots]) for plug in (world, bind)
        )
        bound = cls._plug_matrix(node.findPlug("geomMatrix", False))
        drawn = cls._after_skin(path, name)
        stands = drawn @ np.linalg.inv(bound) @ stands
        skin = ptk.DeformSkin(
            names,
            vertices,
            which,
            weights[vertices, which],
            stands[:, :3, 3],
            [cls._deform_parent(name, place) for name in names],
            ptk.DeformSkin.alone_at(given, stands @ unbound @ bound, vertices, which),
            cls._dual(node, len(given)),
        )
        gives = om.MFnMesh(node.findPlug("outputGeometry", False).elementByLogicalIndex(index).asMObject())
        if all(np.array_equal(a, b) for a, b in zip(gives.getVertices(), mesh.getVertices())):
            return skin  # by its faces: a cut and a deletion may leave as many vertices as there were
        there = cls._points(gives, om.MSpace.kObject) @ drawn[:3, :3].T + drawn[:3, 3]
        return skin.carried(there, cls._triangles(gives)[0], cls._points(mesh, om.MSpace.kWorld), rows)

    @staticmethod
    def _dual(node, count: int):
        """How much of the *count* vertices of a skinCluster dual quaternions blend: one for all, or, where the
        two methods are mixed, one a vertex, 0 where none is painted."""
        method = node.findPlug("skinningMethod", False).asInt()
        if method != 2:
            return float(method)
        much, painted = np.zeros(count), node.findPlug("blendWeights", False)
        for one in map(painted.elementByPhysicalIndex, range(painted.numElements())):
            if one.logicalIndex() < count:
                much[one.logicalIndex()] = one.asDouble()
        return much

    @staticmethod
    def _listed_weights(plug, count: int, slots: Sequence[int]) -> np.ndarray:
        """The weights of *count* vertices as a skinCluster lists them, a column to each of *slots*."""
        weights, column = np.zeros((count, len(slots))), {slot: i for i, slot in enumerate(slots)}
        for k in range(plug.numElements()):
            row = plug.elementByPhysicalIndex(k)
            held = row.child(0)
            for one in map(held.elementByPhysicalIndex, range(held.numElements())):
                if row.logicalIndex() < count and one.logicalIndex() in column:
                    weights[row.logicalIndex(), column[one.logicalIndex()]] = one.asDouble()
        return weights

    @classmethod
    def _after_skin(cls, path, skin: str) -> np.ndarray:
        """What moves all that a skinCluster gives to where the mesh at *path* is drawn: its transforms,
        and a freeze of them made since, which is a node of its history."""
        out = np.array(path.inclusiveMatrix()).reshape(4, 4).T
        for name in cmds.listHistory(path.fullPathName(), pruneDagObjects=True) or ():
            if name == skin:
                break
            if cmds.nodeType(name) == "transformGeometry":
                moved = cls._plug_matrix(om.MGlobal.getSelectionListByName(f"{name}.transform").getPlug(0))
                out = out @ (np.linalg.inv(moved) if cmds.getAttr(f"{name}.invertTransform") else moved)
        return out

    @staticmethod
    def _deform_parent(name: str, place: Mapping[str, int]) -> int:
        """The place of the nearest above a path that is in *place*; -1 for none."""
        while name:
            name = name.rpartition("|")[0]
            if name in place:
                return place[name]
        return -1
