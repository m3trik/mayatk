# !/usr/bin/python
# coding=utf-8
"""A blendShape read whole, and written again: package-internal, shared by the tools that change the mesh it
deforms or build it anew."""

import re
from typing import Dict, List, Optional, Sequence, Tuple, Union

try:
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.undo_recorder import UndoRecorder


class ShapeRecord:
    """The targets of one blendShape on one mesh: what each moves every vertex by, in-betweens too, and how much
    of it a vertex takes.

    Parameters:
        blend_shape: The node.
        at: Which of the meshes it deforms, as it numbers them (:meth:`index_of`).
    """

    #: Under ``inputTargetItem[]``: the points a target moves by, and the vertices each is of; and the same of an
    #: in-between that is held relative to what is on either side of it.
    DELTAS = (
        ("inputPointsTarget", "inputComponentsTarget"),
        ("inputRelativePointsTarget", "inputRelativeComponentsTarget"),
    )
    #: What else a target has under ``inputTargetGroup[]``.
    SETTINGS = ("normalizationId", "postDeformersMode", "targetBindMatrix", "targetMatrix")
    #: ``postDeformersMode`` of a target whose deltas each lie in the frame of the surface at their vertex.
    TANGENT = 1
    #: And of one whose deltas lie in the space of its ``targetMatrix``.
    TRANSFORM = 2

    def __init__(self, blend_shape: str, at: int):
        self.node, self.at = blend_shape, at
        fn = oma.MFnGeometryFilter(om.MSelectionList().add(blend_shape).getDependNode(0))
        given = fn.findPlug("input", False).elementByLogicalIndex(at).child(0)
        #: The mesh as the node is given it.
        self.given, self._kept = om.MFnMesh(), om.MFnMeshData().create()
        self.given.copy(given.asMObject(), self._kept)
        self.rest = np.array(self.given.getPoints())[:, :3]
        targets = f"{blend_shape}.inputTarget[{at}]"
        #: Each target's plug, and those of its shapes: its own, and its in-betweens.
        self.groups = {
            f"{targets}.inputTargetGroup[{group}]": [
                f"{targets}.inputTargetGroup[{group}].inputTargetItem[{item}]"
                for item in self._indices(f"{targets}.inputTargetGroup[{group}].inputTargetItem")
            ]
            for group in self._indices(f"{targets}.inputTargetGroup")
        }
        #: ``(vertices, 3)`` for each plug pair of :attr:`DELTAS` that holds any, as the node has them.
        self.deltas: Dict[Tuple[str, str], np.ndarray] = {}
        for item in (item for items in self.groups.values() for item in items):
            for points, components in self.DELTAS:
                read = self._read(f"{item}.{points}", f"{item}.{components}")
                if read is not None:
                    self.deltas[f"{item}.{points}", f"{item}.{components}"] = read
        painted = [f"{blend_shape}.weightList[{at}].weights", f"{targets}.baseWeights"]
        painted += [f"{group}.targetWeights" for group in self.groups]
        shared = f"{targets}.normalizationGroup"
        painted += [f"{shared}[{number}].normalizationWeights" for number in self._indices(shared)]
        #: How much each vertex takes, by the plug of what was painted: the node's, the mesh's, each target's, and
        #: those of the targets that are normalized together.
        self.painted: Dict[str, np.ndarray] = {}
        for plug in painted:
            at_all = self._indices(plug)
            if at_all:
                self.painted[plug] = np.ones(max(len(self.rest), at_all[-1] + 1))
                self.painted[plug][at_all] = np.ravel(cmds.getAttr(plug))

    @staticmethod
    def index_of(blend_shape: str, shape: str) -> int:
        """Which of the meshes *blend_shape* deforms the shape *shape* is."""
        nodes = om.MSelectionList().add(blend_shape).add(shape)
        return oma.MFnGeometryFilter(nodes.getDependNode(0)).indexForOutputShape(nodes.getDependNode(1))

    @classmethod
    def moves(cls, deformer: str, shape: str) -> bool:
        """Whether *deformer*, of any kind, deforms the shape *shape*, whose history holds what deforms the mesh of
        a target too."""
        try:
            return cls.index_of(deformer, shape) >= 0
        except RuntimeError:
            return False

    @classmethod
    def nodes_of(cls, shape: str) -> List[str]:
        """The blendShapes that deform the shape *shape*, the first one first."""
        nodes = cmds.ls(cmds.listHistory(shape, pruneDagObjects=True) or [], type="blendShape")
        return [node for node in reversed(nodes) if cls.moves(node, shape)]

    @staticmethod
    def names(blend_shape: str) -> str:
        """The shapes *blend_shape* has, by name, for a message."""
        return ", ".join(cmds.listAttr(f"{blend_shape}.weight", multi=True) or ["none"])

    @staticmethod
    def plug_at(plug: str, at: int) -> str:
        """*plug*, one of a mesh the node deforms, as the mesh it numbers *at* has it."""
        return re.sub(r"\.(inputTarget|weightList)\[\d+\]", rf".\1[{at}]", plug, count=1)

    @staticmethod
    def _indices(plug: str) -> List[int]:
        return cmds.getAttr(plug, multiIndices=True) or []

    def _read(self, points: str, components: str) -> Optional[np.ndarray]:
        moved = np.array(cmds.getAttr(points) or [])  # the plug of one that was never set hands out nothing at all
        if not len(moved):
            return None
        listed = om.MFnComponentListData(om.MSelectionList().add(components).getPlug(0).asMObject())
        rows = [np.empty(0, dtype=int)]
        for number in range(listed.length()):
            part = om.MFnSingleIndexedComponent(listed.get(number))
            rows.append(np.arange(len(self.rest)) if part.isComplete else np.array(part.getElements(), dtype=int))
        rows = np.concatenate(rows)[: len(moved)]
        deltas, there = np.zeros((len(self.rest), 3)), rows < len(self.rest)
        deltas[rows[there]] = moved[: len(rows), :3][there]
        return deltas

    @staticmethod
    def write_deltas(plugs: Tuple[str, str], deltas: np.ndarray) -> None:
        """Set one of :attr:`deltas`: a row a vertex, of which the node holds those that move."""
        rows = np.flatnonzero(deltas.any(axis=1))
        points = np.column_stack([deltas[rows], np.ones(len(rows))]).tolist()
        spans = ptk.collapse_integer_sequence(rows.tolist(), compress=False, to_string=False) if len(rows) else []
        spans = [f"vtx[{span.replace('..', ':')}]" for span in spans]
        cmds.setAttr(plugs[0], len(points), *points, type="pointArray")
        cmds.setAttr(plugs[1], len(spans), *spans, type="componentList")

    @staticmethod
    def write_painted(plug: str, weights: Sequence[float]) -> None:
        """Set one of :attr:`painted`."""
        cmds.setAttr(f"{plug}[0:{len(weights) - 1}]", *np.asarray(weights).tolist(), size=len(weights))

    def links(self) -> Dict[str, str]:
        """The meshes the targets are still read from: the plug of each, by the plug it feeds."""
        plugs = [f"{item}.inputGeomTarget" for items in self.groups.values() for item in items]
        found = {plug: cmds.connectionInfo(plug, sourceFromDestination=True) for plug in plugs}
        return {plug: source for plug, source in found.items() if source}

    def settings(self) -> Dict[str, Tuple[Union[int, List[float]], str]]:
        """What each target has of :attr:`SETTINGS`, and the plug that feeds it, by its plug. A matrix that was
        never set is not there."""
        plugs = [f"{group}.{name}" for group in self.groups for name in self.SETTINGS]
        found = {plug: (cmds.getAttr(plug), cmds.connectionInfo(plug, sourceFromDestination=True)) for plug in plugs}
        return {plug: each for plug, each in found.items() if each[0] is not None}

    @staticmethod
    def write_setting(plug: str, value: Union[int, List[float]], driver: str = "") -> None:
        """Set one of :meth:`settings`."""
        cmds.setAttr(plug, value, **({"type": "matrix"} if isinstance(value, list) else {}))
        if driver:
            cmds.connectAttr(driver, plug)

    def in_frames(self, plugs: Tuple[str, str]) -> bool:
        """Whether *plugs* of :attr:`deltas` are a target's that holds each in the frame the surface has at its
        vertex (:attr:`TANGENT`), so that it turns with the surface."""
        return cmds.getAttr(f"{plugs[0].partition('.inputTargetItem')[0]}.postDeformersMode") == self.TANGENT

    @staticmethod
    def refresh_frames(blend_shape: str, at: int) -> None:
        """Have Maya work the frames of the surface out anew, now and each time this is undone or done again: it
        keeps those of the mesh it was given last until something says the mesh is another. Called before the
        mesh is made another, for the undo, and after it."""
        given, gives = f"{blend_shape}.input[{at}].inputGeometry", f"{blend_shape}.outputGeometry[{at}]"

        def say() -> None:
            # Of a node that is waiting to be worked out already, Maya passes nothing on.
            om.MSelectionList().add(gives).getPlug(0).asMObject()
            cmds.dgdirty(given)

        say()
        with UndoRecorder.record() as recorder:
            recorder.snapshot(undo=say, redo=say)

    def frames(self) -> np.ndarray:
        """The frame the surface has at each vertex, ``(vertices, 3, 3)``: a delta times it is as
        :meth:`in_frames` holds it. Maya has no call that tells: it is read off targets that move one unit."""
        fn = oma.MFnGeometryFilter(om.MSelectionList().add(self.node).getDependNode(0))
        stands = fn.getPathAtIndex(self.at).inclusiveMatrix()  # it is told by the surface as it stands in the world
        with CoreUtils.undo_disabled():
            base, *units = [om.MFnTransform(om.MFnTransform().create()) for _ in range(4)]
            for each in (base, *units):
                cmds.xform(each.fullPathName(), matrix=list(stands))
            try:
                for axis, transform in enumerate((base, *units)):
                    copied = om.MFnMesh()
                    copied.copy(self._kept, transform.object())
                    if axis:
                        copied.setPoints(om.MPointArray((self.rest + np.eye(3)[axis - 1]).tolist()))
                paths = [each.fullPathName() for each in (*units, base)]
                node = cmds.blendShape(*paths, tangentSpace=True)[0]
                moved = list(ShapeRecord(node, 0).deltas.values())
            finally:
                cmds.delete([each.fullPathName() for each in (base, *units)])
        return np.stack(moved, axis=1)
