# !/usr/bin/python
# coding=utf-8
"""What a mesh's skins and blend shapes hold of each vertex, through the bake of what was modeled over them:
package-internal, for :class:`HistoryBake <mayatk.node_utils._history_bake.HistoryBake>`.

Maya's bake makes the modeling part of the mesh the deformer is given, and hands the vertices of that what it
finds. Here each is told which of the deformer's own it was, and holds what that one held; one made anew
holds what the deformer does at the place of the surface it stands on.
"""

from typing import Callable, Dict, Optional, Set, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.undo_recorder import UndoRecorder
from mayatk.node_utils._shape_record import ShapeRecord
from mayatk.node_utils._skin_record import SkinRecord


class Remade:
    """A mesh as modeling left it: which vertex of the mesh it was made of each of its own was.

    Parameters:
        was: The mesh before, a record with ``given`` (its ``MFnMesh``) and ``rest`` (its points).
        now: The mesh as it is.
        unlike: How far what two vertices hold is apart, for vertices of *was* and as many of *now*: tells the
            vertices that stood in one place.
    """

    #: How far off the surface a vertex made anew still stands on it, a share of the mesh's size. One farther
    #: off was pulled out of it, and the nearest place may be another part's.
    NEAR = 0.02

    def __init__(self, was, now, unlike: Callable[[np.ndarray, np.ndarray], np.ndarray]):
        self.was, self.now, self._unlike = was, now, unlike
        #: The vertex of *was* each was, ``-1`` for one made anew, and those.
        self.came = self._came_from()
        self.new = np.flatnonzero(self.came < 0)
        if not len(self.new):
            return
        corners, faces = (np.array(each.given.getTriangles()[1]).reshape(-1, 3) for each in (was, now))
        pins = ptk.SurfacePins(was.rest[corners])
        found = pins.pin_mesh(now.rest, faces)
        #: Of each made anew: the three vertices round its place, the share it has of each, how far off it stands
        #: from there, and whether that is near; and the size of the mesh.
        self.around, self.shares = corners[found.triangles[self.new]], found.shares[self.new]
        self.away, self.size = found.away[self.new], pins.size
        self.near = self.away <= self.NEAR * self.size

    @property
    def same(self) -> bool:
        """Whether every vertex has the number it had, and none is new or gone."""
        return len(self.came) == len(self.was.rest) and np.array_equal(self.came, np.arange(len(self.came)))

    def carried(self, held: np.ndarray) -> np.ndarray:
        """*held*, a row a vertex of the mesh before, for those it has now: a vertex keeps its own, and one made
        anew has what the surface holds where it stands."""
        rows = held[self.came]
        if len(self.new):
            rows[self.new] = np.einsum("ni,ni...->n...", self.shares, held[self.around])
        return rows

    def _came_from(self) -> np.ndarray:
        was, now = self.was, self.now
        came = np.full(len(now.rest), -1)
        if len(came) == len(was.rest):
            had, has = (start * len(came) + end for start, end in map(self.sides, (was, now)))
            if np.isin(has, had).all():  # moved, or fewer faces: no vertex has another number
                return np.arange(len(came))
        (counts, corners), (had, before) = (map(np.array, each.given.getVertices()) for each in (now, was))
        if np.array_equal(counts, had):
            came[corners] = before
            if np.array_equal(came[corners], before):  # every face is still there, its vertices split at most
                return came
            came[:] = -1
        # Else by the place it stood in before the deformer.
        both = np.concatenate([was.rest, now.rest]) + 0.0  # no -0.0
        own, new = np.split(np.unique(both, axis=0, return_inverse=True)[1].reshape(-1), [len(was.rest)])
        order = np.argsort(own, kind="stable")
        first, last = (np.searchsorted(own[order], new, side=side) for side in ("left", "right"))
        many = last - first
        rows = np.repeat(np.arange(len(new)), many)
        tried = order[np.arange(len(rows)) + np.repeat(first - (np.cumsum(many) - many), many)]
        # Of several there, the one with the same edges; of those, the one that holds most alike.
        alike, several = np.zeros(len(rows)), many[rows] > 1
        if several.any():
            had, has = self._edges(was, own, tried[several]), self._edges(now, new, rows[several])
            alike[several] = [len(has[v] & had[o]) for v, o in zip(rows[several].tolist(), tried[several].tolist())]
        best = np.lexsort((self._unlike(tried, rows), -alike, rows))
        met, at = np.unique(rows[best], return_index=True)
        came[met] = tried[best[at]]
        return came

    @staticmethod
    def sides(record) -> Tuple[np.ndarray, np.ndarray]:
        """The vertices each side of each face goes from and to, on its way round."""
        counts, corners = (np.array(array, dtype=np.int64) for array in record.given.getVertices())
        ends, following = np.cumsum(counts), np.arange(1, len(corners) + 1)
        following[ends - 1] = ends - counts
        return corners, corners[following]

    @staticmethod
    def _edges(record, places: np.ndarray, vertices: np.ndarray) -> Dict[int, Set[Tuple[int, bool]]]:
        """The place at the other end of each edge of *vertices*, and whether its face leaves by it or comes in:
        the two sides of a seam go opposite ways along it."""
        start, end = Remade.sides(record)
        found = {vertex: set() for vertex in vertices.tolist()}
        for here, there, leaves in ((start, end, True), (end, start, False)):
            asked = np.isin(here, vertices)
            for vertex, place in zip(here[asked].tolist(), places[there[asked]].tolist()):
                found[vertex].add((place, leaves))
        return found


class HeldSkin:
    """One skin through the bake.

    Maya rounds the weights, blends the vertices a split made like another vertex and those made anew not at
    all, gives two vertices in one place the weights of the same one, and one that a reduction moved those of
    the other lip.

    Parameters:
        cluster: Its skinCluster, before the bake.
        _mesh: The shape of the mesh, the one it has.
    """

    def __init__(self, cluster: str, _mesh: str):
        self.skin = SkinRecord(cluster)

    def put_back(self) -> None:
        """Give the skinCluster, whose mesh is another now, what the skin held."""
        cluster, baked = self.skin.cluster, SkinRecord(self.skin.cluster)
        had, holds = (baked.weights, baked.blend), self._held_on(baked)
        if all(now is None or np.array_equal(now, then) for now, then in zip(had, holds)):
            return
        mode = cmds.getAttr(f"{cluster}.normalizeWeights")
        cmds.setAttr(f"{cluster}.normalizeWeights", 0)
        try:
            with UndoRecorder.record() as recorder:
                SkinRecord.write(cluster, *holds)
                recorder.snapshot(
                    undo=lambda: SkinRecord.write(cluster, *had), redo=lambda: SkinRecord.write(cluster, *holds)
                )
        finally:
            cmds.setAttr(f"{cluster}.normalizeWeights", mode)

    def _held_on(self, baked: SkinRecord) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        """The weights and the blend *baked* should have. A vertex that was pulled out of the surface
        (:attr:`Remade.NEAR`) keeps the weights Maya gave it, and blends as the nearest place does."""
        skin = self.skin
        remade = Remade(skin, baked, lambda had, has: np.abs(skin.weights[had] - baked.weights[has]).max(axis=1))
        weights, new = remade.carried(skin.weights), remade.new
        if len(new):
            there = skin.within_limit(skin.cluster, weights[new])
            weights[new] = np.where(remade.near[:, None], there, baked.weights[new])
        if skin.blend is None:
            return weights, None
        blend = remade.carried(skin.blend)
        return weights, np.where(np.isfinite(blend), blend, baked.blend)


class HeldShapes:
    """One blendShape through the bake.

    Maya does the modeling over again on each target, and takes from its vertices, by number, how far each is
    from the mesh's own. That holds where the modeling numbers both alike. A reduction takes other edges from
    a smile than from the face, so each vertex would go where another one is. What was painted it leaves by number,
    but for a target's own weights, which it rounds. And it takes how far the node moves a vertex now, not how far
    the target is from the mesh: of a node that is turned down, or painted, less is left with each bake, and
    nothing of one that is off. So the node is wholly on for it.

    A target that is still a mesh of the scene it does that modeling to, in its place. That mesh is
    another object, which nobody named: it is left alone. It stays the target while the vertices keep their
    numbers. Else the node holds the shape from then on, and a warning names the mesh.

    Parameters:
        blend_shape: The node, before the bake.
        mesh: The shape of the mesh.
    """

    def __init__(self, blend_shape: str, mesh: str):
        self.shapes = ShapeRecord(blend_shape, ShapeRecord.index_of(blend_shape, mesh))
        self._framed = any(map(self.shapes.in_frames, self.shapes.deltas))
        if self._framed:
            ShapeRecord.refresh_frames(blend_shape, self.shapes.at)
        self._mesh, self._links = mesh, self.shapes.links()
        for plug, source in self._links.items():
            cmds.disconnectAttr(source, plug)
        painted = f"{blend_shape}.weightList[{self.shapes.at}].weights"
        if painted in self.shapes.painted:
            self.shapes.write_painted(painted, np.ones(len(self.shapes.rest)))
        envelope = f"{blend_shape}.envelope"
        self._envelope = envelope, cmds.getAttr(envelope)
        if cmds.getAttr(envelope, settable=True) and not cmds.connectionInfo(envelope, isDestination=True):
            cmds.setAttr(envelope, 1)

    def put_back(self) -> None:
        """Give the blendShape, whose mesh is another now, what it held."""
        was = self.shapes
        if cmds.getAttr(self._envelope[0]) != self._envelope[1]:
            cmds.setAttr(*self._envelope)
        now = ShapeRecord(was.node, was.at)
        none = np.zeros((len(now.rest), 3))
        given = {plugs: now.deltas.get(plugs, none) for plugs in was.deltas}

        def unlike(had: np.ndarray, has: np.ndarray) -> np.ndarray:
            return sum((np.abs(was.deltas[p][had] - given[p][has]).max(axis=1) for p in given), np.zeros(len(had)))

        remade = Remade(was, now, unlike)
        frames = [each.frames() for each in (was, now)] if self._framed else None
        for plugs, held in was.deltas.items():
            if was.in_frames(plugs):
                holds = self._holds_in_frames(remade, held, given[plugs], *frames)
            else:
                holds = self._holds(remade, held, given[plugs])
            if not np.array_equal(holds, given[plugs]):
                was.write_deltas(plugs, holds)
        for plug, held in was.painted.items():
            holds = remade.carried(held)
            has = now.painted.get(plug, np.ones(0))
            holds = np.concatenate([holds, np.ones(max(len(has) - len(holds), 0))])  # none there to paint
            if not np.array_equal(holds, has):
                was.write_painted(plug, holds)
        if remade.same:
            for plug, source in self._links.items():
                cmds.connectAttr(source, plug)
        elif self._links:
            names = ", ".join(dict.fromkeys(CoreUtils.leaf_name(s.partition(".")[0]) for s in self._links.values()))
            name = CoreUtils.leaf_name(self._mesh)
            cmds.warning(f"{name} has other vertices than its targets now: {was.node} holds the shapes of {names}")
        if self._framed:
            ShapeRecord.refresh_frames(was.node, was.at)

    @classmethod
    def _holds_in_frames(cls, remade: Remade, held, maya, had: np.ndarray, has: np.ndarray) -> np.ndarray:
        """:meth:`_holds` for deltas that are each in the frame of the surface at their vertex, *had* before and
        *has* now. A vertex whose faces are others now has another frame, and holds the same way in that."""
        turned = [np.einsum("ni,nij->nj", rows, np.linalg.pinv(to)) for rows, to in ((held, had), (maya, has))]
        holds, own = np.einsum("ni,nij->nj", cls._holds(remade, *turned), has), held[remade.came]
        kept = (remade.came >= 0) & (np.abs(holds - own).max(axis=1) <= 1e-5 * np.abs(held).max(initial=0))
        return np.where(kept[:, None], own, holds)

    @staticmethod
    def _holds(remade: Remade, held: np.ndarray, maya: np.ndarray) -> np.ndarray:
        """The deltas of a target that held *held*. Those of the vertices made anew are Maya's own, *maya*, where
        nothing speaks against them: it did the modeling on the target, so an extruded face goes on facing out."""
        holds, new = remade.carried(held), remade.new
        if len(new):
            off = np.linalg.norm(maya - holds, axis=1)
            start, end = remade.sides(remade.was)
            slope = np.zeros(len(held))
            steps = np.linalg.norm(held[start] - held[end], axis=1)
            np.maximum.at(slope, start, steps)
            np.maximum.at(slope, end, steps)
            may = np.full(len(holds), 1e-5 * remade.size)
            may[new] += 2 * (slope[remade.around].max(axis=1) + remade.away)
            if (off <= may).all():
                holds[new] = maya[new]
        return holds
