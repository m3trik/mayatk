# !/usr/bin/python
# coding=utf-8
"""A skin read whole, and other meshes bound by it: package-internal, shared by the tools that make new
meshes of skinned ones (``EditUtils.separate_objects`` / ``combine_objects``, ``SkinUtils.copy_weights`` /
``add_to_skin``).

Maya's own do another job. ``cmds.polyUniteSkinned`` and ``cmds.skinCluster`` bind at the pose the rig stands in
now; ``cmds.copySkinWeights`` gives a vertex the nearest place's weights, across a gap too, and no blend weights;
``cmds.deformerWeights`` goes through a file, and holds neither the bind nor the settings.
"""

import copy
from typing import Container, Dict, List, Optional, Sequence, Tuple

try:
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils._shape_record import ShapeRecord


class SkinRecord:
    """One skin: its weights, its influences, the bind pose it holds them in, and how it deforms.

    A mesh bound by it goes where the skinned one goes as the rig moves, wherever that has been moved to
    since its bind. It outlives the skinCluster it was read from.

    Parameters:
        skin_cluster: The skinCluster of a mesh.
    """

    #: The settings that say how a cluster deforms.
    SETTINGS = (
        "skinningMethod",
        "maxInfluences",
        "maintainMaxInfluences",
        "normalizeWeights",
        "dqsSupportNonRigid",
        "envelope",
    )
    #: What modeling leaves in a mesh's history.
    MODELING = frozenset(("polyBase", "deleteComponent"))
    #: The channels ``cmds.skinCluster`` locks on what it binds: moved, it would go twice as far.
    _HELD = tuple(f"{channel}{axis}" for channel in ("translate", "rotate", "scale") for axis in "XYZ")
    #: ``normalizeWeights`` of a skin that makes each vertex's weights sum to 1 only while it deforms.
    _POST = 2
    #: How far two matrices of one place may be apart in any number.
    _SAME = 1e-5

    def __init__(self, skin_cluster: str):
        fn = self._fn(skin_cluster)
        #: The skinCluster it is read from.
        self.cluster = skin_cluster
        self.mesh = CoreUtils.get_mfn_mesh(cmds.skinCluster(skin_cluster, query=True, geometry=True)[0])
        shape = self.mesh.dagPath()
        at = fn.indexForOutputShape(shape.node())
        out = fn.findPlug("outputGeometry", False).elementByLogicalIndex(at)
        #: The mesh as the skin hands it on, which the weights are of: :attr:`mesh` with nothing modeled over it.
        self.given, self._kept = om.MFnMesh(), om.MFnMeshData().create()
        self.given.copy(out.asMObject(), self._kept)  # the node over it works in the skin's own copy
        bound = fn.findPlug("input", False).elementByLogicalIndex(at).child(0)
        #: Where the vertices are before the skin moves them.
        self.rest = np.array(om.MFnMesh(bound.asMObject()).getPoints())[:, :3]
        every = self._every(self.given.numVertices)
        #: The influences' paths, in the order of the weights' columns.
        self.influences = list(fn.influenceObjects())
        # What an influence has is filed by its place in ``matrix[]``, which has gaps.
        self._slots = slots = [fn.indexForInfluenceObject(influence) for influence in self.influences]
        shown = np.array(fn.getWeights(shape, every)[0], dtype=float).reshape(-1, len(self.influences))
        past = range(len(shown), self.given.numVertices)  # those the calls stop short of, where fewer show
        #: ``(vertices, influences)``.
        self.weights = np.concatenate([shown, self._weights_at(fn, past, slots)])
        self._binds = [cmds.getAttr(f"{skin_cluster}.bindPreMatrix[{slot}]") for slot in slots]
        self._settings = {name: cmds.getAttr(f"{skin_cluster}.{name}") for name in self.SETTINGS}
        #: What drives each bind, and each setting that anything does (keys, an expression), as plugs.
        self._bind_drivers = [self._driver(f"{skin_cluster}.bindPreMatrix[{slot}]") for slot in slots]
        drivers = {name: self._driver(f"{skin_cluster}.{name}") for name in self.SETTINGS}
        self._drivers = {name: driver for name, driver in drivers.items() if driver}
        #: How much of each vertex goes by dual quaternions, where the skin blends the two methods.
        self.blend = None
        if self._settings["skinningMethod"] == 2:
            unseen = [cmds.getAttr(f"{skin_cluster}.blendWeights[{vertex}]") for vertex in past]
            self.blend = np.concatenate([self.read_blend(skin_cluster)[: self.given.numVertices], unseen])
        self._pose = (cmds.listConnections(f"{skin_cluster}.bindPose", source=True, destination=False) or [None])[0]
        #: From where the mesh stands to where it was bound.
        self._frame = shape.inclusiveMatrixInverse() * om.MMatrix(cmds.getAttr(f"{skin_cluster}.geomMatrix"))
        transform = cmds.listRelatives(shape.fullPathName(), parent=True, fullPath=True)[0]
        self._held = [name for name in self._HELD if cmds.getAttr(f"{transform}.{name}", lock=True)]

    @staticmethod
    def _driver(plug: str) -> Optional[str]:
        """The plug that feeds *plug*."""
        return (cmds.listConnections(plug, source=True, destination=False, plugs=True) or [None])[0]

    @staticmethod
    def _fn(skin_cluster: str) -> "oma.MFnSkinCluster":
        return oma.MFnSkinCluster(om.MSelectionList().add(skin_cluster).getDependNode(0))

    @staticmethod
    def _weights_at(fn: "oma.MFnSkinCluster", vertices: Sequence[int], slots: List[int]) -> np.ndarray:
        """A row for each of *vertices*, read off the node: slow, and there whatever the mesh shows."""
        rows, listed = np.zeros((len(vertices), len(slots))), fn.findPlug("weightList", False)
        for row, vertex in zip(rows, vertices):
            held = listed.elementByLogicalIndex(vertex).child(0)
            for slot in set(held.getExistingArrayAttributeIndices()) & set(slots):
                row[slots.index(slot)] = held.elementByLogicalIndex(slot).asDouble()
        return rows

    @staticmethod
    def _every(count: int) -> "om.MObject":
        """All of *count* vertices, as a component."""
        fn = om.MFnSingleIndexedComponent()
        whole = fn.create(om.MFn.kMeshVertComponent)
        fn.setCompleteData(count)
        return whole

    @classmethod
    def read_blend(cls, skin_cluster: str) -> np.ndarray:
        """How much of each vertex of *skin_cluster*'s mesh goes by dual quaternions."""
        mesh = CoreUtils.get_mfn_mesh(cmds.skinCluster(skin_cluster, query=True, geometry=True)[0])
        return np.array(cls._fn(skin_cluster).getBlendWeights(mesh.dagPath(), cls._every(mesh.numVertices)))

    @classmethod
    def write_blend(cls, skin_cluster: str, blend: Sequence) -> None:
        """Set :meth:`read_blend`."""
        mesh = CoreUtils.get_mfn_mesh(cmds.skinCluster(skin_cluster, query=True, geometry=True)[0])
        every = cls._every(mesh.numVertices)
        cls._fn(skin_cluster).setBlendWeights(mesh.dagPath(), every, om.MDoubleArray(list(blend)))

    @classmethod
    def write(cls, skin_cluster: str, weights: Sequence, blend: Optional[Sequence]) -> None:
        """A row of weights a vertex, kept as they are where the cluster normalizes none, and the blend."""
        weights = np.asarray(weights, dtype=float)
        mesh = CoreUtils.get_mfn_mesh(cmds.skinCluster(skin_cluster, query=True, geometry=True)[0])
        columns, flat = om.MIntArray(range(weights.shape[1])), om.MDoubleArray(weights.ravel())
        cls._fn(skin_cluster).setWeights(mesh.dagPath(), cls._every(len(weights)), columns, flat, False)
        if blend is not None:
            cls.write_blend(skin_cluster, blend)

    @staticmethod
    def within_limit(skin_cluster: str, weights: np.ndarray) -> np.ndarray:
        """The rows *weights*, each with the strongest of its influences alone where *skin_cluster* keeps to a
        number of them, and the sum it had."""
        most = cmds.getAttr(f"{skin_cluster}.maxInfluences")
        if not cmds.getAttr(f"{skin_cluster}.maintainMaxInfluences") or not 0 < most < weights.shape[1]:
            return weights
        strongest, held = np.argsort(-weights, axis=1, kind="stable")[:, :most], np.zeros_like(weights)
        np.put_along_axis(held, strongest, np.take_along_axis(weights, strongest, axis=1), axis=1)
        left = held.sum(axis=1)
        return held * np.divide(weights.sum(axis=1), left, out=np.ones_like(left), where=left > 0)[:, None]

    def surface(self) -> Tuple[np.ndarray, np.ndarray]:
        """The mesh the weights are of, where it stands: its points in the world, and its triangles as vertex
        indices. It is the mesh as it shows, or as the skin hands it on where that has other vertices."""
        fn = self.mesh if self.mesh.numVertices == self.given.numVertices else self.given
        stands = np.array(self.mesh.dagPath().inclusiveMatrix()).reshape(4, 4)
        return (np.array(fn.getPoints()) @ stands)[:, :3], np.array(fn.getTriangles()[1]).reshape(-1, 3)

    def at_bind(self) -> bool:
        """Whether every influence stands where it was bound."""
        for influence, bind in zip(self.influences, self._binds):
            here = om.MMatrix(bind) * influence.inclusiveMatrix()
            if not here.isEquivalent(om.MMatrix(), self._SAME):
                return False
        return True

    def bind(self, mesh: str, weights: Sequence, blend: Optional[Sequence] = None) -> str:
        """Bind *mesh*, whose points stand where the skin's own were bound, to the influences.

        Wired by hand: ``cmds.skinCluster`` binds at the pose the influences stand in now.

        Parameters:
            mesh: Its transform. What deforms it already stays, ahead of the skin.
            weights: A row a vertex, over :attr:`influences`.
            blend: How much of each vertex goes by dual quaternions (a skin that blends the two methods).

        Returns:
            The new skinCluster.
        """
        name = f"{CoreUtils.leaf_name(mesh)}_skinCluster"
        cluster = cmds.deformer(mesh, type="skinCluster", name=name)[0]
        for slot, (influence, bind, driver) in enumerate(zip(self.influences, self._binds, self._bind_drivers)):
            joint = influence.fullPathName()
            cmds.connectAttr(f"{joint}.worldMatrix[0]", f"{cluster}.matrix[{slot}]")
            cmds.setAttr(f"{cluster}.bindPreMatrix[{slot}]", bind, type="matrix")
            if driver:
                cmds.connectAttr(driver, f"{cluster}.bindPreMatrix[{slot}]")
            for given, taken in (("lockInfluenceWeights", "lockWeights"), ("objectColorRGB", "influenceColor")):
                if cmds.attributeQuery(given, node=joint, exists=True):
                    cmds.connectAttr(f"{joint}.{given}", f"{cluster}.{taken}[{slot}]")
        stands = om.MMatrix(cmds.getAttr(f"{mesh}.worldMatrix[0]"))
        cmds.setAttr(f"{cluster}.geomMatrix", list(stands * self._frame), type="matrix")
        if self._pose and cmds.objExists(self._pose):
            cmds.connectAttr(f"{self._pose}.message", f"{cluster}.bindPose")
        cmds.setAttr(f"{cluster}.normalizeWeights", 0)  # or it rewrites what is written, with a warning
        # The cluster is made in this undo step, which so holds what is written to it (``UndoRecorder``).
        self.write(cluster, weights, blend)
        for name, value in self._settings.items():
            cmds.setAttr(f"{cluster}.{name}", value)
        for name, driver in self._drivers.items():
            cmds.connectAttr(driver, f"{cluster}.{name}")
        for name in self._held:
            cmds.setAttr(f"{mesh}.{name}", lock=True)
        return cluster

    # ------------------------------------------------------------------
    # A mesh that is to come apart, or go into another
    # ------------------------------------------------------------------

    @classmethod
    def modeled_over(cls, mesh: str, kinds: Container[str] = ("skinCluster",)) -> List[str]:
        """The deformers of *mesh* of one of the node types *kinds* that something was modeled over, the last one
        first."""
        history = cmds.listHistory(mesh, pruneDagObjects=True) or []
        types = [cmds.nodeType(node, inherited=True) or [] for node in history]
        first = next((at for at, each in enumerate(types) if not cls.MODELING.isdisjoint(each)), len(history))
        shapes = cmds.listRelatives(mesh, shapes=True, noIntermediate=True, fullPath=True) or [mesh]
        found = [node for node in history[first:] if cmds.nodeType(node) in kinds]
        return [node for node in found if any(ShapeRecord.moves(node, shape) for shape in shapes)]

    @staticmethod
    def cluster_of(mesh: str) -> Optional[str]:
        """The skinCluster the transform *mesh* is moved by, the last where there are more."""
        return (cmds.ls(cmds.listHistory(mesh, pruneDagObjects=True) or [], type="skinCluster") or [None])[0]

    @classmethod
    def of(cls, mesh: str) -> "SkinRecord":
        """The skin of the skinned transform *mesh*. What was modeled over the skin is taken in under it: the
        weights are of the mesh before that."""
        skin = cls.cluster_of(mesh)
        if skin in cls.modeled_over(mesh):
            NodeUtils.delete_history(mesh)
        return cls(skin)

    def name_others(self, mesh: str) -> List[str]:
        """What deforms the transform *mesh* beside the skin, which a new mesh of it goes without: a warning
        names it."""
        others = [
            node
            for node in cmds.ls(cmds.listHistory(mesh, pruneDagObjects=True), type=NodeUtils.DEFORMER_BASE_TYPE)
            if node != self.cluster and cmds.nodeType(node) not in NodeUtils.NON_DEFORMER_FILTERS
        ]
        if others:
            names = {node: f": {ShapeRecord.names(node)}" for node in cmds.ls(others, type="blendShape")}
            lost = ", ".join(f"{node} ({cmds.nodeType(node)}{names.get(node, '')})" for node in others)
            cmds.warning(f"{CoreUtils.leaf_name(mesh)} keeps its skin, but not what else deforms it: {lost}")
        return others

    def take_off(self, mesh: str) -> None:
        """Take the skin off the transform *mesh* it was read from, which leaves the mesh as it was bound and
        without history.

        What else deforms it is lost with a warning: what comes ahead of the skin is baked as it stands,
        what comes after it goes.
        """
        history, skin, others = cmds.listHistory(mesh, pruneDagObjects=True), self.cluster, self.name_others(mesh)
        for node in history[: history.index(skin) + 1]:
            if node == skin or node in others:
                cmds.setAttr(f"{node}.nodeState", 1)  # it hands on what it is given
        binds = {f"bindPreMatrix[{slot}]": driver for slot, driver in zip(self._slots, self._bind_drivers) if driver}
        for name, driver in {**binds, **self._drivers}.items():
            cmds.disconnectAttr(driver, f"{skin}.{name}")  # keys would go with it
        # Of its shape: by the transform, Maya takes that of what is under it too.
        cmds.delete(cmds.listRelatives(mesh, shapes=True, noIntermediate=True, fullPath=True), constructionHistory=True)
        self.mesh = CoreUtils.get_mfn_mesh(mesh)

    @classmethod
    def taken_off(cls, mesh: str) -> Optional["SkinRecord"]:
        """The skin of the transform *mesh*, read and taken off (:meth:`take_off`) for :meth:`bind_parts`;
        ``None``, and nothing changed, for a mesh with no skin."""
        if not cls.cluster_of(mesh):
            return None
        record = cls.of(mesh)
        record.take_off(mesh)
        record._shells = cls.shells_of(record.mesh)
        return record

    @classmethod
    def joined(cls, records: Sequence["SkinRecord"]) -> Optional["SkinRecord"]:
        """The skin of one mesh made of the *records*' meshes, their vertices in that order: every influence
        of any, and each vertex weighted and blended as it was.

        ``None`` where one skin cannot hold them: it has one bind an influence, and the meshes were bound with
        the rig in different poses, or moved apart since, or their binds are driven, not by the same. It has one
        envelope too: the greatest, with a warning that names the meshes that had another.
        """
        binds = {}
        for record in records:
            if not record._frame.isEquivalent(records[0]._frame, cls._SAME):
                return None
            for influence, bind, driver in zip(
                record.influences, map(om.MMatrix, record._binds), record._bind_drivers
            ):
                _, held, by = binds.setdefault(influence.fullPathName(), (influence, bind, driver))
                if by != driver or not (driver or held.isEquivalent(bind, cls._SAME)):
                    return None
        one, columns = copy.copy(records[0]), {name: at for at, name in enumerate(binds)}
        one.influences, one._binds, one._bind_drivers = (list(each) for each in zip(*binds.values()))
        padded = [np.zeros((len(record.weights), len(binds))) for record in records]
        modes = {record._settings["normalizeWeights"] for record in records}
        for rows, record in zip(padded, records):
            weights = record.weights
            if len(modes) > 1 and record._settings["normalizeWeights"] == cls._POST:
                sums = weights.sum(axis=1, keepdims=True)  # as it does while it deforms, which the others do not
                weights = np.divide(weights, sums, out=weights.copy(), where=sums > 0)
            rows[:, [columns[influence.fullPathName()] for influence in record.influences]] = weights
        one.weights = np.concatenate(padded)
        # The widest of each: a limit takes nothing from a mesh that had none, or a wider one.
        one._settings = {name: max(record._settings[name] for record in records) for name in cls.SETTINGS}
        one._settings["maintainMaxInfluences"] = all(r._settings["maintainMaxInfluences"] for r in records)
        one._settings["normalizeWeights"] = max(modes - {cls._POST} or modes)
        drivers = records[0]._drivers.items()
        shared = {name: by for name, by in drivers if all(r._drivers.get(name) == by for r in records)}
        one._drivers = {**shared, **cls._one_envelope(records)}
        methods = [record._settings["skinningMethod"] for record in records]
        if len(set(methods)) > 1:  # linear (0) and dual quaternion (1) meshes: blended (2), each wholly its own way
            one._settings["skinningMethod"] = 2
        if one._settings["skinningMethod"] == 2:
            own = [np.full(len(r.weights), float(m)) if r.blend is None else r.blend for m, r in zip(methods, records)]
            one.blend = np.concatenate(own)
        one._held = [name for name in cls._HELD if any(name in record._held for record in records)]
        poses = list(dict.fromkeys(record._pose for record in records if record._pose))
        if len(poses) > 1:  # each keeps the influences it has: the one with the most is this skin's
            one._pose = max(poses, key=lambda pose: len(binds.keys() & set(cls._posed(pose))))
        return one

    @classmethod
    def _one_envelope(cls, records: Sequence["SkinRecord"]) -> Dict[str, str]:
        """What drives the greatest envelope of *records*, as ``_drivers``. A warning names those that had
        another."""
        had = [(record._settings["envelope"], record._drivers.get("envelope")) for record in records]
        value, driver = max(had, key=lambda each: each[0])
        others = [record for record, each in zip(records, had) if each != (value, driver)]
        if others:
            names = ", ".join(
                f"{CoreUtils.leaf_name(cmds.listRelatives(r.mesh.fullPathName(), parent=True, fullPath=True)[0])}"
                f" ({r._drivers.get('envelope') or round(r._settings['envelope'], 3)})"
                for r in others
            )
            cmds.warning(f"One skin has one envelope, now {driver or round(value, 3)}: {names} had another")
        return {"envelope": driver} if driver else {}

    @staticmethod
    def _posed(pose: str) -> List[str]:
        """The paths of what the bind pose *pose* holds."""
        return cmds.ls(cmds.dagPose(pose, query=True, members=True) or [], long=True)

    @staticmethod
    def shells_of(mesh: "om.MFnMesh") -> List[np.ndarray]:
        """The vertices of each shell of *mesh*, in the order ``polySeparate`` hands its parts in."""
        counts, vertices = (np.array(array) for array in mesh.getVertices())
        firsts = np.repeat(vertices[np.cumsum(counts) - counts], counts)
        sides = np.stack([firsts, vertices], axis=1)
        shell = np.asarray(ptk.MathUtils.connected_components(mesh.numVertices, sides))
        met, place = np.unique(shell[vertices], return_index=True)
        return [np.flatnonzero(shell == each) for each in met[np.argsort(place)]]

    def bind_parts(self, parts: Sequence[str]) -> None:
        """Bind the meshes :meth:`taken_off`'s came apart into (or it alone, still whole)."""
        shells = self._shells if len(parts) > 1 else [np.arange(len(self.weights))]
        found = [CoreUtils.get_mfn_mesh(part).numVertices for part in parts]
        if found != [len(shell) for shell in shells]:
            raise RuntimeError(f"polySeparate gave other parts than the mesh's shells: {parts}")
        for part, shell in zip(parts, shells):
            self.bind(part, self.weights[shell], None if self.blend is None else self.blend[shell])
