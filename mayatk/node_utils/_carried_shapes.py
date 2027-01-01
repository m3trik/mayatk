# !/usr/bin/python
# coding=utf-8
"""The blend shapes of meshes that come apart, or go into one, on what is made of them: package-internal, beside
:class:`SkinRecord <mayatk.node_utils._skin_record.SkinRecord>`, for the tools that make new meshes of deformed
ones (``EditUtils.separate_objects`` / ``combine_objects``, ``NodeUtils.uninstance``).

Maya's own keep none: ``polySeparate`` and ``polyUnite`` take a mesh as it stands.
"""

import re
from typing import Collection, Dict, List, NamedTuple, Sequence, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils._shape_record import ShapeRecord
from mayatk.node_utils._skin_record import SkinRecord


class _Source(NamedTuple):
    """One blendShape on one of the meshes."""

    record: ShapeRecord
    settings: dict
    #: The number of the mesh's first vertex, counted through all the meshes.
    first: int
    #: The mesh's matrix in the world.
    stands: np.ndarray
    #: Whether it moves what a skin gives it.
    over: bool
    #: The deltas of a target that holds them in the frames of the surface, in the mesh's own space.
    turned: Dict[tuple, np.ndarray]


class CarriedShapes:
    """The blend shapes of *meshes*, taken off them, which leaves each as it is with none; :meth:`put_on` gives them
    to what is made of those.

    A blendShape stays the node it is, with its name, its targets, its weights and what drives them. It is given
    other meshes to move: several where one came apart. So what plays it plays every part.

    A warning names the shapes that go: of a node that is locked or a file's reference, and of a mesh taken as it
    stands. Another names the mesh of a target that was one still, which has other vertices now.

    Parameters:
        meshes: Transforms, each of one mesh, in the order their vertices are to have.
        posed: Those of them that lose their skin, and are taken as they stand: their shapes are of the mesh under it.
        shared: The meshes keep them too, and are read alone: the others of an instance go on with them. Until
            :meth:`put_on` they are off.
    """

    def __init__(self, meshes: Sequence[str], posed: Collection[str] = (), shared: bool = False):
        self._sources: List[_Source] = []
        self._states: Dict[str, int] = {}
        self.count = 0  # of the vertices of all
        for mesh in meshes:
            shapes = NodeUtils.get_shapes(mesh, type="mesh")
            self._take(mesh, shapes, mesh in posed, shared)
            self.count += sum(CoreUtils.get_mfn_mesh(shape).numVertices for shape in shapes)

    def __bool__(self) -> bool:
        return bool(self._sources)

    def _take(self, mesh: str, shapes: Sequence[str], posed: bool, shared: bool) -> None:
        nodes = [node for shape in shapes for node in ShapeRecord.nodes_of(shape)]
        if not nodes:
            return
        stays = posed or len(shapes) > 1  # as Maya numbers the vertices of two shapes, neither node could
        if not stays and SkinRecord.modeled_over(mesh, ("blendShape",)):
            NodeUtils.delete_history(mesh)
            stays = bool(SkinRecord.modeled_over(mesh, ("blendShape",)))
        fixed = [n for n in nodes if cmds.lockNode(n, query=True)[0] or cmds.referenceQuery(n, isNodeReferenced=True)]
        lost, name = nodes if stays else fixed, CoreUtils.leaf_name(mesh)
        if lost:
            said = "; ".join(f"{node}: {ShapeRecord.names(node)}" for node in lost)
            cmds.warning(f"{name} is taken as it stands, without its blend shapes ({said})")
        skin = SkinRecord.cluster_of(mesh)
        history = cmds.listHistory(mesh, pruneDagObjects=True) or []
        stands = np.array(cmds.getAttr(f"{mesh}.worldMatrix[0]")).reshape(4, 4)[:3, :3]
        for node in (each for each in nodes if each not in lost):
            record = ShapeRecord(node, ShapeRecord.index_of(node, shapes[0]))
            framed = [plugs for plugs in record.deltas if record.in_frames(plugs)]
            if framed:
                ShapeRecord.refresh_frames(node, record.at)
                back = np.linalg.pinv(record.frames())
            turned = {plugs: np.einsum("ni,nij->nj", record.deltas[plugs], back) for plugs in framed}
            over = skin in history and history.index(node) < history.index(skin)
            self._sources.append(_Source(record, record.settings(), self.count, stands, over, turned))
            targets = record.links()
            if targets:
                meshes = ", ".join(dict.fromkeys(CoreUtils.leaf_name(s.partition(".")[0]) for s in targets.values()))
                cmds.warning(f"{name} has other vertices than its targets now: {node} holds the shapes of {meshes}")
            if shared:
                self._states[node] = cmds.getAttr(f"{node}.nodeState")
                cmds.setAttr(f"{node}.nodeState", 1)  # it hands on what it is given
            else:
                self._take_off(record, targets)

    @staticmethod
    def _take_off(record: ShapeRecord, targets: Dict[str, str]) -> None:
        """Have what *record*'s node moves go past it, and the node hold nothing of that mesh."""
        node, at, given = record.node, record.at, f"{record.node}.input[{record.at}].inputGeometry"
        source = cmds.connectionInfo(given, sourceFromDestination=True)
        for reader in cmds.connectionInfo(f"{node}.outputGeometry[{at}]", destinationFromSource=True):
            # The mesh in its own space, where the node is given it with its place in the world.
            cmds.connectAttr(re.sub(r"\.worldMesh(\[\d+\])?$", ".outMesh", source), reader, force=True)
        original = f"{node}.originalGeometry[{at}]"
        links = {given: source, original: cmds.connectionInfo(original, sourceFromDestination=True), **targets}
        links.update((plug, driver) for plug, (_, driver) in record.settings().items())
        for plug, feeds in links.items():
            if feeds:
                cmds.disconnectAttr(feeds, plug)
        # Emptied first: an undo brings a plug back, but not all that was in one Maya removed.
        for plugs in record.deltas:
            record.write_deltas(plugs, np.zeros((0, 3)))
        for plug, weights in record.painted.items():
            record.write_painted(plug, np.ones(len(weights)))
        for plug, (value, _) in record.settings().items():
            record.write_setting(plug, np.eye(4).ravel().tolist() if isinstance(value, list) else 0)
        for plug in (f"inputTarget[{at}]", f"weightList[{at}]", f"input[{at}]", f"originalGeometry[{at}]"):
            cmds.removeMultiInstance(f"{node}.{plug}", b=True)

    def put_on(self, parts: Sequence[str], over: bool = False) -> None:
        """Give the shapes to *parts*: the transform of the one mesh made of the meshes, or of each mesh a shell
        of theirs became, in the order ``polySeparate`` hands them in. A part that no target of a node moves goes
        without it; but the first has it where it moves none.

        Parameters:
            parts: What was made of the meshes.
            over: Those that move what a skin gives them, once the parts are bound. Else those ahead of it.
        """
        if not self._sources:
            return
        came = [np.arange(self.count)] if len(parts) == 1 else SkinRecord.shells_of(self._sources[0].record.given)
        shapes = [NodeUtils.get_shapes(part, type="mesh")[0] for part in parts]
        if [CoreUtils.get_mfn_mesh(shape).numVertices for shape in shapes] != [len(each) for each in came]:
            raise RuntimeError(f"Maya made other meshes than those with blend shapes come to: {parts}")
        nodes: Dict[str, List[_Source]] = {}
        for source in self._sources:
            if source.over == over:
                nodes.setdefault(source.record.node, []).append(source)
        for node, sources in nodes.items():
            held = [self._held(sources, part, each) for part, each in zip(parts, came)]
            moved = [any(rows.any() for rows in deltas.values()) for deltas, _ in held]
            for number, (shape, each) in enumerate(zip(shapes, held)):
                if moved[number] or not (number or any(moved)):
                    self._give(node, sources, shape, *each)
        self.leave()

    def leave(self) -> None:
        """Turn the nodes of meshes that keep them on again."""
        for node, state in self._states.items():
            cmds.setAttr(f"{node}.nodeState", state)

    @staticmethod
    def _held(sources: Sequence[_Source], part: str, came: np.ndarray) -> Tuple[Dict[tuple, np.ndarray], dict]:
        """What the vertices of *part*, which were those numbered *came*, hold of *sources*: the deltas and what
        was painted, by the plug of each, as the node's first mesh has it."""
        away = np.linalg.inv(np.array(cmds.getAttr(f"{part}.worldMatrix[0]")).reshape(4, 4)[:3, :3])
        deltas: Dict[tuple, np.ndarray] = {}
        painted: Dict[str, np.ndarray] = {}

        def rows_of(plugs: Sequence[str]) -> np.ndarray:
            return deltas.setdefault(tuple(ShapeRecord.plug_at(p, 0) for p in plugs), np.zeros((len(came), 3)))

        for source in sources:
            record, rows = source.record, came - source.first
            its = (rows >= 0) & (rows < len(record.rest))
            for item in (item for items in record.groups.values() for item in items):
                rows_of([f"{item}.{name}" for name in ShapeRecord.DELTAS[0]])  # there, if it moves nothing
            for plugs, held in record.deltas.items():
                turn, group = source.stands @ away, plugs[0].partition(".inputTargetItem")[0]
                space = source.settings.get(f"{group}.targetMatrix")
                if space and source.settings[f"{group}.postDeformersMode"][0] == ShapeRecord.TRANSFORM:
                    space = np.array(space[0]).reshape(4, 4)[:3, :3]
                    turn = space @ turn @ np.linalg.inv(space)  # as that stands now
                held = source.turned.get(plugs, held)[rows[its]]
                rows_of(plugs)[its] = held if np.allclose(turn, np.eye(3), atol=1e-7) else held @ turn
            for plug, held in record.painted.items():
                painted.setdefault(ShapeRecord.plug_at(plug, 0), np.ones(len(came)))[its] = held[rows[its]]
        return deltas, painted

    @staticmethod
    def _give(node: str, sources: Sequence[_Source], shape: str, deltas: dict, painted: dict) -> None:
        """Have *node* deform *shape* too, by what :meth:`_held` found."""
        cmds.blendShape(node, edit=True, geometry=shape)
        at = ShapeRecord.index_of(node, shape)
        settings = {plug: each for source in sources for plug, each in source.settings.items()}
        for plug, each in settings.items():
            ShapeRecord.write_setting(ShapeRecord.plug_at(plug, at), *each)
        framed = {ShapeRecord.plug_at(plugs[0], 0) for source in sources for plugs in source.turned}
        frames = ShapeRecord(node, at).frames() if framed else None
        for plugs, held in deltas.items():
            if plugs[0] in framed:
                held = np.einsum("ni,nij->nj", held, frames)
            ShapeRecord.write_deltas(tuple(ShapeRecord.plug_at(plug, at) for plug in plugs), held)
        for plug, held in painted.items():
            ShapeRecord.write_painted(ShapeRecord.plug_at(plug, at), held)
        if framed:
            ShapeRecord.refresh_frames(node, at)
            if not all(np.allclose(each.stands @ each.stands.T, np.eye(3), atol=1e-5) for each in sources):
                # It keeps the scale of the first mesh it had, and nothing but a new node goes by another.
                names = ShapeRecord.names(node)
                cmds.warning(f"{node} shows its shapes ({names}) right once the scene is opened again")
