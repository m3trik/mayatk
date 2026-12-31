# !/usr/bin/python
# coding=utf-8
import itertools
import logging
import math
from collections import Counter
from typing import Any, Callable, Container, Dict, Iterable, List, Optional, Sequence, Tuple, Union

try:
    import maya.cmds as cmds
    import maya.mel as mel
    import maya.api.OpenMaya as om
except ImportError:
    cmds = None
    mel = None
    om = None
import numpy as np
import pythontk as ptk


# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.components import Components
from mayatk.core_utils.undo_recorder import UndoRecorder
from mayatk.core_utils.units import Units
from mayatk.display_utils._display_utils import DisplayUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils._carried_shapes import CarriedShapes
from mayatk.node_utils._skin_record import SkinRecord
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.xform_utils._xform_utils import XformUtils
from mayatk.edit_utils._mirrored_copies import MirroredCopies
from mayatk.edit_utils.naming._naming import Naming

logger = logging.getLogger(__name__)


class _EditUtilsInternal(object):
    """Internal helpers for EditUtils."""

    #: The quad weight Maya's reducer keeps quads at when a symmetry is
    #: asked. At 1.0 it runs its quad mode, which ignores a symmetry (its
    #: Attribute Editor disables Symmetry there); 0.99 is as strong a bias
    #: toward quads as still reduces symmetrically (measured on Maya 2025:
    #: 0.9999 is quad mode again, and 0.999 comes out as 0.99 does).
    _QUADS_WITH_SYMMETRY = 0.99

    #: ``decimate``'s former symmetry switch: an object axis now.
    _former_symmetry = staticmethod(
        ptk.Deprecation.values(
            {True: "x", False: None},
            what="EditUtils.decimate symmetry",
            remove_in="0.42.0",
            since="2026-12-14",
            reason="A symmetry is the object axis it is held about: 'x', 'y', 'z' or None.",
        )
    )

    @staticmethod
    def _reduce_triangles(mesh: str, count: int, keep: Dict[str, bool], history: bool) -> None:
        """*mesh* reduced in place to about *count* triangles, as triangles:
        the reducer that holds a shape closest (``polyReduce`` version 0 on
        a triangulated mesh, its open borders held: measured against version
        1 with its keep flags, it strays a third to a sixth as far at the
        same count, reaches every count and takes a tenth of the time).
        Non-manifold geometry is repaired first: the reducer stops at it."""
        if cmds.polyInfo(mesh, nonManifoldVertices=True) or cmds.polyInfo(mesh, nonManifoldEdges=True):
            with CoreUtils.preserved_selection():
                cmds.select(mesh, replace=True)
                # Mesh > Cleanup's repair of non-manifold geometry and lamina faces: what
                # MeshDiagnostics.clean_geometry(repair=True, nonmanifold=2, lamina=True) spells, written
                # here because diagnostics sits above edit_utils (it imports EditUtils).
                mel.eval('polyCleanupArgList 4 {"0","1","0","0","0","0","0","0","0","1e-05","0","1e-05","0","1e-05","0","2","1","0"}')
        cmds.polyTriangulate(mesh, constructionHistory=history)
        total = cmds.polyEvaluate(mesh, triangle=True)
        if isinstance(total, int) and 0 < count < total:
            cmds.polyReduce(
                mesh,
                version=0,
                percentage=100.0 * (1.0 - float(count) / total),
                triangulate=True,
                keepBorder=keep["borders"],
                keepHardEdge=keep["hard_edges"],
                keepMapBorder=keep["uv_borders"],
                keepQuadsWeight=0.0,
                replaceOriginal=True,
                constructionHistory=history,
            )
            if cmds.polyEvaluate(mesh, triangle=True) != cmds.polyEvaluate(mesh, face=True):
                cmds.polyTriangulate(mesh, constructionHistory=history)

    @staticmethod
    def _reduce_quads(
        mesh, keep: Dict[str, bool], history: bool, symmetry: Optional[str], tolerance: float, **amount
    ) -> None:
        """*mesh* (a transform, or faces of one) reduced in place by Maya's
        own reducer (``polyReduce`` version 1), which keeps quads, a face
        region's border and a symmetry about *symmetry*, an object axis
        (its Plane mode, the plane through the object's origin normal to
        that axis): to *amount*, a ``triangleCount`` for a whole mesh or a
        ``percentage`` removed for faces."""
        if "triangleCount" in amount:
            amount["termination"] = 2
        if symmetry:
            normal = [float(axis == symmetry) for axis in ptk.MeshReduction.SYMMETRY_AXES]
            amount.update(symmetryPlaneX=normal[0], symmetryPlaneY=normal[1], symmetryPlaneZ=normal[2], symmetryPlaneW=0.0)
        quads = (_EditUtilsInternal._QUADS_WITH_SYMMETRY if symmetry else 1.0) if keep["quads"] else 0.0
        cmds.polyReduce(
            mesh,
            version=1,
            keepBorder=keep["borders"],
            keepFaceGroupBorder=keep["borders"],
            keepHardEdge=keep["hard_edges"],
            keepCreaseEdge=keep["hard_edges"],
            keepMapBorder=keep["uv_borders"],
            keepColorBorder=keep["uv_borders"],
            keepQuadsWeight=quads,
            preserveTopology=True,
            useVirtualSymmetry=2 if symmetry else 0,
            symmetryTolerance=tolerance,
            replaceOriginal=True,
            cachingReduce=True,
            constructionHistory=history,
            **amount,
        )

    @staticmethod
    def _mend_reduced(mesh: str, stands: Optional["ptk.ShapeCheck"], limit: Optional[float] = None) -> int:
        """The triangles of *mesh* that a reduction left with no width, folded
        back over their neighbors or on edge, taken away (``ptk.MeshReduction.mends``:
        an edge flipped, or a vertex merged into the one at its place or at a flap's foot): held to
        *stands*, the mesh as it was (its ``ptk.ShapeCheck``), and to *limit*, its max
        deviation, if any. An edge stays where a flip would show: along a UV seam (not
        where a map's halves meet at one end, as at a ball's pole), between
        materials, and a hard one the flip would soften. Only a mesh of
        triangles is read. Returns how many edges were mended."""
        if stands is None:  # it held no surface to be held to
            return 0
        fn = materials = None  # read again for each pass

        def edge(u: int, v: int) -> Optional[int]:
            around = om.MItMeshVertex(fn.object())
            around.setIndex(u)
            return next((e for e in around.getConnectedEdges() if v in fn.getEdgeVertices(e)), None)

        def between(u: int, v: int) -> "om.MItMeshEdge":
            it = om.MItMeshEdge(fn.object())
            it.setIndex(edge(u, v))
            return it

        def mapped(face: int, vertex: int, uv_set: str) -> Optional[int]:
            try:
                return fn.getPolygonUVid(face, list(fn.getPolygonVertices(face)).index(vertex), uv_set)
            except RuntimeError:  # a face with no UVs in this set
                return None

        def joined(sides: Sequence[int], u: int, v: int) -> List[Tuple[bool, bool]]:
            """Whether the two faces' UVs meet at each end of their edge, by UV set."""
            return [
                tuple(mapped(sides[0], end, uv_set) == mapped(sides[1], end, uv_set) for end in (u, v))
                for uv_set in fn.getUVSetNames()
            ]

        def free(u: int, v: int, w: int) -> bool:
            number, sides = edge(u, v), between(u, v).getConnectedFaces()
            if len(sides) != 2 or materials[sides[0]] != materials[sides[1]]:
                return False
            beside = [edge(w, end) for end in (u, v)]  # none yet for one another mend is to make
            if not fn.isEdgeSmooth(number) and any(side is None or fn.isEdgeSmooth(side) for side in beside):
                return False
            return all(any(ends) for ends in joined(sides, u, v))

        bare, mended = not cmds.listHistory(mesh, pruneDagObjects=True), 0
        for _pass in range(20):  # each leaves fewer: one mended may free the one beside it
            points, triangles, faces = Components.get_world_triangles(_EditUtilsInternal._alone(mesh))
            if len(set(faces)) != len(triangles):
                break
            fn = CoreUtils.get_mfn_mesh(mesh)
            materials = fn.getConnectedShaders(0)[1]
            flips, merges = ptk.MeshReduction.mends(stands, points, triangles, limit, free)
            if not flips and not merges:
                break
            before = mended
            for u, v in flips:
                sides = between(u, v).getConnectedFaces()
                ends = {vertex for face in sides for vertex in fn.getPolygonVertices(face)} - {u, v}
                if all(map(all, joined(sides, u, v))):  # Maya flips no edge of a UV border
                    muted = cmds.scriptEditorInfo(query=True, suppressWarnings=True)
                    cmds.scriptEditorInfo(suppressWarnings=True)  # it warns of each fold, which is cut anew below
                    try:
                        cmds.polyFlipEdge(f"{mesh}.e[{edge(u, v)}]")
                    except RuntimeError:  # it refuses a few outright, and says no more than that
                        pass
                    finally:
                        cmds.scriptEditorInfo(suppressWarnings=muted)
                    fn = CoreUtils.get_mfn_mesh(mesh)
                if edge(u, v) is not None:  # nor a fold: the two made one, and cut the other way
                    cmds.polyDelEdge(f"{mesh}.e[{edge(u, v)}]", cleanVertices=False, constructionHistory=False)
                    cmds.polyConnectComponents([f"{mesh}.vtx[{end}]" for end in ends], constructionHistory=False)
                    fn = CoreUtils.get_mfn_mesh(mesh)
                mended += edge(*ends) is not None
            if merges:
                for u, v in merges:  # onto the one that stays, its UVs too: a collapse meets halfway
                    foot = cmds.xform(f"{mesh}.vtx[{u}]", query=True, worldSpace=True, translation=True)
                    cmds.xform(f"{mesh}.vtx[{v}]", worldSpace=True, translation=foot)
                    for face, uv_set in itertools.product(between(u, v).getConnectedFaces(), fn.getUVSetNames()):
                        goes, stays = (mapped(face, end, uv_set) for end in (v, u))
                        if goes != stays:
                            at = dict(zip(("uValue", "vValue"), fn.getUV(stays, uv_set)))
                            cmds.polyEditUV(f"{mesh}.map[{goes}]", relative=False, uvSetName=uv_set, **at)
                cmds.polyCollapseEdge([f"{mesh}.e[{edge(u, v)}]" for u, v in merges])
                mended += len(merges)
            if mended == before:
                break
        if mended and bare:  # polyFlipEdge has no flag to leave no history
            NodeUtils.delete_history(mesh)
        return mended

    @staticmethod
    def _history_stays(shape: str, asked: bool) -> str:
        """Why a reduction stays in the history of the mesh *shape* (*asked*: that
        it does), ``""`` when it goes.

        While it stays, nothing is mended or put back on the mesh: any node for that
        names faces and vertices by number, and ``polyReduce`` makes others when it is
        changed, and not always the same ones when the scene is opened again (measured:
        a colored sheet came back with another vertex count, a gridded box with other
        faces). A write through the API cannot be undone there."""
        if asked:
            return "its history was kept"
        referenced = cmds.referenceQuery(shape, isNodeReferenced=True)
        return "it is referenced, and its history cannot be deleted" if referenced else ""

    @staticmethod
    def _hold_look(objects: Sequence[str], but: Container[str] = (), lined: Container[str] = ()) -> List[tuple]:
        """The meshes of *objects*, *but* these, that have vertex colors or locked
        normals, and all of the objects *lined*, whose hard edges are held too: as
        they are, for :meth:`_put_look`. A deformed mesh's normals are those it has
        at rest."""
        held = []
        for obj in objects:
            deformed = bool(NodeUtils.get_deformers(obj))
            for shape in _EditUtilsInternal._mesh_shapes(obj):
                if shape in but:
                    continue
                colors, normals = Components._read_colors(shape), None
                locked = Components._normals_locked(shape)
                if not colors and not locked and obj not in lined:
                    continue
                was = Components._read_corners(shape)[0]
                if locked:
                    rest = NodeUtils.get_input_shape(obj) if deformed else shape
                    normals = Components._stored_normals(rest or shape)
                    normals = normals if len(normals) == len(was.vertices) else None
                hard = Components._hard_edges(shape) if obj in lined else None
                if colors or normals is not None or hard is not None:
                    held.append((obj, shape, was, normals, colors, hard))
        return held

    @staticmethod
    def _put_look(held: List[tuple]) -> None:
        """Give a mesh that was reduced the look of its place on the mesh as it was
        (:meth:`_hold_look`): each corner its vertex colors and locked normals, where
        the reducer leaves it those of a vertex it took away, and each edge its mark,
        hard or soft, most of which the triangle reducer loses. The mesh has no
        history."""
        for obj, shape, was, normals, colors, hard in held:
            now = Components._read_corners(shape)[0]
            if was.same_faces(now):
                continue
            pins = was.pins(now) if colors or normals is not None else None
            colors = {name: was.carry(value, now, pins=pins) for name, value in colors.items()}
            hard = hard if hard is None else was.carry_lines(hard, now)

            def put(node, _given=None, was=was, now=now, normals=normals, colors=colors, pins=pins, hard=hard):
                if hard is not None:
                    Components._write_hard_edges(node, hard)
                if normals is not None:
                    own = Components._stored_normals(node)
                    taken = was.carry_normals(normals, now, own, pins=pins)
                    # Its edges have their marks where they were put: only one the normals part at takes another.
                    Components._write_normals(node, now, own if hard is None else taken, taken)
                if colors:
                    Components._write_colors(node, colors)

            if NodeUtils.get_deformers(obj):
                NodeUtils.bake_onto_input_shape(obj, None, lambda _live: None, put, label="decimate")
            else:
                put(shape)

    @staticmethod
    def _look_left(shape: str, was: Optional["ptk.MeshCorners"], hard) -> str:
        """What a reducer leaves off its place on the mesh *shape*, in words: vertex
        colors of more than one color, locked normals, and hard edges where the marks
        are not those of *hard*, the ones it had as *was* (``None``: not asked)."""
        colors = Components._read_colors(shape).values()
        varied = any(len(np.unique(np.nan_to_num(color, nan=-1), axis=0)) > 1 for color in colors)
        locked = Components._normals_locked(shape)
        left = ["vertex colors"] * varied + ["locked normals"] * locked
        if was is not None and not locked:
            due = was.carry_lines(hard, Components._read_corners(shape)[0])
            due, has = (set(map(tuple, edges.tolist())) for edges in (due, Components._hard_edges(shape)))
            left += ["hard edges"] * (due != has)
        return " and ".join(left)

    @staticmethod
    def _reduce_trial(mesh: str) -> str:
        """A copy of the object of *mesh*, a shape, with that mesh alone,
        standing where it stands, at the scene's root (never beside it: a
        ``lodGroup`` takes a new child as a level): a trial to reduce and
        measure, for its caller to delete."""
        obj = cmds.listRelatives(mesh, parent=True, fullPath=True)[0]
        place = _EditUtilsInternal._mesh_shapes(obj).index(cmds.ls(mesh, long=True)[0])
        copy = cmds.ls(cmds.duplicate(obj, name="reduceTrial", renameChildren=True)[0], long=True)[0]
        held = cmds.listRelatives(copy, children=True, type="transform", fullPath=True) or []
        held += [s for i, s in enumerate(_EditUtilsInternal._mesh_shapes(copy)) if i != place]
        if held:
            cmds.delete(held)
        if cmds.listRelatives(copy, parent=True):
            copy = cmds.ls(cmds.parent(copy, world=True)[0], long=True)[0]
        return copy

    @staticmethod
    def _mesh_command(objects, command: str, whole_as_faces: bool = False) -> List[str]:
        """Run the MEL menu command *command* (it acts on the selection) on the
        meshes and poly faces of *objects*, selected first: what the panel ops
        that keep Maya's own option-box settings share. *whole_as_faces* selects
        a whole mesh as its faces, for a command that refuses a transform.
        Returns the mesh transforms; ``[]`` (nothing runs) when *objects* holds
        none."""
        targets = _EditUtilsInternal._mesh_targets(objects, "f")
        if not targets:
            return []
        members = []
        for obj, faces in targets.items():
            whole = [f"{obj}.f[*]"] if whole_as_faces else [obj]
            members.extend(faces or whole)
        cmds.select(members, replace=True)
        mel.eval(command)
        return list(targets)

    # polyListComponentConversion-able poly components: vtx, edge, face, uv, vtxFace.
    _POLY_COMPONENT_MASKS = (31, 32, 34, 35, 70)

    @staticmethod
    def _mesh_targets(
        objects, component_type: str, internal: bool = False
    ) -> Dict[str, Optional[List[str]]]:
        """Split *objects* into per-mesh work items: ``{transform: components | None}``.

        The one resolver behind the mesh ops that accept "objects and/or
        components" (:meth:`EditUtils.decimate`, :meth:`EditUtils.dissolve_coplanar`):

        * A whole mesh transform maps to ``None`` — operate on the entire mesh.
          Groups descend to the mesh transforms under them; non-mesh transforms
          (curves, cameras, empties) are dropped.
        * Poly components of ANY type are converted to ``component_type``
          (``"f"`` / ``"e"`` / ``"vtx"`` / ``"uv"``) and grouped under their owning
          transform, UNFLATTENED (``pCube1.f[0:24]`` stays one entry, so a dense
          selection is one argument, not thousands). ``internal`` restricts the
          conversion to sub-components fully inside the given ones (a face
          set's interior edges, the edges between selected verts); components
          already of ``component_type`` pass through as given.
        * A transform present whole drops its component entries (it's covered).

        Falls back to the selection when *objects* is empty. Order: whole
        objects first, then component owners, each in first-appearance order.
        """
        names = CoreUtils.as_strings(objects) or cmds.ls(selection=True) or []
        if not names:
            return {}
        # Drop names that no longer exist: ``filterExpand`` raises on them, where the
        # transform pass merely skips them.
        names = cmds.ls(names) or []
        if not names:
            return {}
        targets: Dict[str, Optional[List[str]]] = {}
        # ``ls -objectsOnly`` resolves a component to its SHAPE, so the
        # transform filter also drops every component here — by design.
        for obj in (
            cmds.ls(names, objectsOnly=True, dagObjects=True, type="transform") or []
        ):
            if cmds.listRelatives(obj, shapes=True, type="mesh", noIntermediate=True):
                targets[obj] = None
        components = (
            cmds.filterExpand(
                names, sm=_EditUtilsInternal._POLY_COMPONENT_MASKS, expand=False
            )
            or []
        )
        if not components:
            return targets
        to_flag = {"vtx": "toVertex", "e": "toEdge", "f": "toFace", "uv": "toUV"}[
            Components.convert_alias(component_type)
        ]
        converted = (
            cmds.polyListComponentConversion(
                components, **{to_flag: True, "internal": internal}
            )
            or []
        )
        # The two passes key this dict by different spellings (``ls`` gives the
        # shortest unambiguous name; ``listRelatives -fullPath`` gives the full
        # path), which looks like it should break the "already in" check below.
        # It does not: ``polyListComponentConversion`` returns components
        # addressed by their TRANSFORM (``pCube1.f[0]``), so ``node`` is the
        # transform and the fullPath branch is only reached for a genuinely
        # shape-addressed component. Verified in mayapy for a mesh passed BOTH
        # whole and by component, ungrouped and grouped: one entry each time.
        # Normalizing both passes to long names instead changes the public
        # return of ``decimate`` / ``dissolve_coplanar`` (these keys ARE the
        # return value) and fails 7 tests in test_edit_utils.
        for comp in converted:  # node names can't contain "."
            node = comp.split(".", 1)[0]
            transform = node
            if not cmds.ls(node, type="transform"):  # shape-owned component
                # fullPath: a short parent name is ambiguous in a duplicate-name
                # scene, and this key is later handed to ``delete -ch``.
                transform = (
                    cmds.listRelatives(node, parent=True, fullPath=True) or [node]
                )[0]
            if transform in targets and targets[transform] is None:
                continue  # whole mesh already in — its components are redundant
            targets.setdefault(transform, []).append(comp)
        return targets

    @staticmethod
    def _normal_turns(before, after, faces, held) -> np.ndarray:
        """How far to turn each locked normal of *held* (``_locked_normals``'s face ids, vertex ids
        and vectors) as the mesh moves from the points *before* to those *after*: the rotation, for
        row vectors, that best takes the corners sharing that normal to where they now are. Shared,
        since the faces round a vertex turn by different amounts and a smooth normal must stay one;
        by those alone, since a cap's own normal does not lean with the wall beside it."""
        shape = [np.asarray(before, float), np.asarray(after, float)]
        corners = np.array([v for face in faces for v in face])
        sizes = np.array([len(face) for face in faces])
        owner = np.repeat(np.arange(len(faces)), sizes)
        first = np.r_[0, np.cumsum(sizes)[:-1]]
        place = np.arange(len(corners))
        nexts, prevs = place + 1, place - 1
        nexts[first + sizes - 1], prevs[first] = first, first + sizes - 1
        out = [x[corners[nexts]] - x[corners] for x in shape]
        back = [x[corners[prevs]] - x[corners] for x in shape]
        # A face's normal by all of its corners: three of them may stand in line.
        normals = []
        for x in shape:
            arms = x[corners] - x[corners[first]][owner]
            off = np.zeros((len(faces), 3))
            np.add.at(off, owner, np.cross(arms, arms[nexts]))
            normals.append((off / np.maximum(np.linalg.norm(off, axis=1), 1e-12)[:, None])[owner])
        # The edges tell; the normals only settle what edges in one line leave open.
        weight = 0.05 * ((out[0] ** 2).sum(1) + (back[0] ** 2).sum(1))
        fits = np.einsum("ij,ik->ijk", *out) + np.einsum("ij,ik->ijk", *back)
        fits += np.einsum("ij,ik,i->ijk", *normals, weight)
        keys = owner * len(shape[0]) + corners
        order = np.argsort(keys)
        at_face, at_vertex = np.array(held[0]), np.array(held[1])
        vectors = np.array([tuple(v) for v in held[2]])
        corner = order[np.searchsorted(keys, at_face * len(shape[0]) + at_vertex, sorter=order)]
        same = np.c_[at_vertex, np.round(vectors, 3) + 0.0]
        shared = np.unique(same, axis=0, return_inverse=True)[1].reshape(-1)
        summed = np.zeros((shared.max() + 1, 3, 3))
        np.add.at(summed, shared, fits[corner])
        u, _, v = np.linalg.svd(summed)
        u[:, :, 2] *= np.sign(np.linalg.det(u) * np.linalg.det(v))[:, None]  # a turn, not a mirror
        return (u @ v)[shared]

    @staticmethod
    def _undeformed(fn):
        """The mesh under the deformers of *fn* (an ``om.MFnMesh``): what a skin moves. *fn* itself
        where there is none, or where an operation above them changed the faces."""
        shape = fn.fullPathName()
        for plug in cmds.deformableShape(shape, originalGeometry=True) or []:
            node = plug.split(".")[0]
            if not node or cmds.nodeType(node) != "mesh":
                continue
            path = next((p for p in cmds.ls(node, long=True, allPaths=True) or []
                         if p.rpartition("|")[0] == shape.rpartition("|")[0]), None)
            if path is None or path == shape:
                continue
            under = om.MFnMesh(om.MGlobal.getSelectionListByName(path).getDagPath(0))
            if [list(a) for a in under.getVertices()] == [list(a) for a in fn.getVertices()]:
                return under
        return fn

    @staticmethod
    def _place_points(fn, before, result, faces) -> None:
        """Write the moved points of *result* (a ``ptk.StraightenResult``, world space) to the
        mesh *fn*, undoable, its locked normals turned as the mesh turned there."""
        space = om.MSpace.kObject
        held = XformUtils._locked_normals(fn)
        inverse = fn.dagPath().inclusiveMatrixInverse()
        points = fn.getPoints(space)
        for i in result.moved:
            points[i] = om.MPoint(*result.points[i]) * inverse
        with UndoRecorder.record() as recorder:
            with recorder.points(fn):
                fn.setPoints(points, space)
                fn.updateSurface()
            if not held:
                return
            to_world = np.array(fn.dagPath().inclusiveMatrix()).reshape(4, 4)[:3, :3]
            vectors = np.array([tuple(v) for v in held[2]])
            turns = _EditUtilsInternal._normal_turns(before, result.points, faces, held)
            world = np.einsum("ij,ijk->ik", vectors @ np.linalg.inv(to_world).T, turns)
            turned = world @ to_world.T
            turned /= np.maximum(np.linalg.norm(turned, axis=1), 1e-12)[:, None]
            still = np.abs(turns - np.eye(3)).max(axis=(1, 2)) < 1e-9
            turned[still] = vectors[still]
            vectors = om.MVectorArray([om.MVector(*v) for v in turned.tolist()])
            edges = om.MIntArray(range(fn.numEdges))
            smooth = [fn.isEdgeSmooth(e) for e in edges]
            with recorder.normals(fn):
                fn.setFaceVertexNormals(vectors, held[0], held[1], space)
                # Writing a face-vertex normal re-flags its edges: the hard edges are the mesh's.
                fn.setEdgeSmoothings(edges, smooth)
                fn.updateSurface()

    @staticmethod
    def _safe_rename(node: str, name: str) -> str:
        """``cmds.rename`` wrapper that warns and falls back to ``node`` on failure.

        Returns the resulting name (Maya may auto-disambiguate on conflict).
        """
        try:
            return cmds.rename(node, name)
        except Exception as e:
            cmds.warning(f"Rename '{node}' -> '{name}' failed: {e}")
            return node

    @staticmethod
    def _safe_parent(node: str, parent: str) -> None:
        """``cmds.parent`` wrapper that warns and continues on failure."""
        try:
            cmds.parent(node, parent)
        except Exception as e:
            cmds.warning(f"Parent '{node}' under '{parent}' failed: {e}")

    @staticmethod
    def _align_uv_sets(objects) -> None:
        """Rename each mesh's UV sets, by index, to the first mesh's set names.

        ``polyUnite`` merges UV sets BY NAME: a member whose UVs live in
        ``UVChannel_1`` (FBX) instead of ``map1`` lands in a separate set and
        reads as unmapped in the result's primary set. Index alignment matches
        how exporters treat channels. A set already named like any reference
        set, or whose target name already exists on that mesh, is left to the
        by-name merge; shared (instanced) shapes are skipped: a rename would
        rewrite siblings outside the combine. blendertk's ``_join_copies``
        mirrors this rule.
        """
        ref = None
        for obj in objects:
            shapes = cmds.listRelatives(
                str(obj), shapes=True, noIntermediate=True, type="mesh", fullPath=True
            )
            if not shapes:
                continue
            shape = shapes[0]
            sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            if ref is None:
                ref = sets
                continue
            if len(cmds.listRelatives(shape, allParents=True) or []) > 1:
                continue
            present = set(sets)
            for name, target in zip(sets, ref):
                if name not in ref and target not in present:
                    cmds.polyUVSet(shape, rename=True, uvSet=name, newUVSet=target)
                    present.discard(name)
                    present.add(target)

    @staticmethod
    def _united_by(objects) -> List[str]:
        """The meshes ``polyUnite`` makes one of *objects*, in the order it takes them: with each object every mesh
        under it, one that is under a mesh too."""
        found = []
        for obj in cmds.ls(objects, long=True):
            shapes = cmds.ls(obj, dagObjects=True, type="mesh", noIntermediate=True, long=True, allPaths=True)
            found += [shape.rpartition("|")[0] for shape in shapes if f"{shape}|".startswith(f"{obj}|")]
        return list(dict.fromkeys(found))

    @classmethod
    def _unite(cls, objects, name) -> str:
        """Unite the meshes of *objects* into one called *name*, skinned as they were where every one is, and
        with the blend shapes of each."""
        meshes = cls._united_by(objects)
        for mesh in meshes:
            if cmds.ls(cmds.listHistory(mesh), type=("skinCluster", "blendShape")):
                NodeUtils.uninstance(mesh)  # an instance left out would lose what deforms it with it
        skinned = [mesh for mesh in meshes if SkinRecord.cluster_of(mesh)]
        if not skinned or len(skinned) < len(meshes):
            if skinned:
                lost, bare = (
                    ", ".join(CoreUtils.leaf_name(mesh) for mesh in meshes if (mesh in skinned) is held)
                    for held in (True, False)
                )
                cmds.warning(f"{lost} lost the skin: combined with what has none ({bare})")
            carried = CarriedShapes(meshes, posed=skinned)
            cls._align_uv_sets(meshes)
            united = cmds.polyUnite(meshes if carried else objects, centerPivot=True, ch=False)[0]
            united = cmds.rename(united, name)
            carried.put_on([united])
            return united

        shapes = cmds.listRelatives(meshes, shapes=True, noIntermediate=True, fullPath=True)
        locked = ", ".join(map(CoreUtils.leaf_name, cmds.ls(meshes, shapes, lockedNodes=True)))
        if locked:  # Maya would leave it beside the result, its skin gone
            raise RuntimeError(f"{locked} is locked")
        held = ", ".join(map(CoreUtils.leaf_name, cmds.ls(meshes, referencedNodes=True)))
        if held:  # its skin cannot be taken off it: Maya would add clusters to the reference
            raise RuntimeError(f"{held} is referenced: import the reference to combine it")
        skins = [SkinRecord.of(mesh) for mesh in meshes]
        skin = SkinRecord.joined(skins)
        if skin is None:
            apart = ", ".join(CoreUtils.leaf_name(mesh) for mesh in meshes)
            cmds.warning(
                f"{apart} were bound in different poses, or what drives their binds differs: {name} is bound "
                "anew in the pose the rig is in now, and may go elsewhere in others"
            )
            for mesh, each in zip(meshes, skins):
                each.name_others(mesh)
            cls._align_uv_sets(meshes)
            return cmds.rename(cmds.polyUniteSkinned(meshes, centerPivot=True, ch=False)[0], name)
        # polyUniteSkinned would bind them anew too: these keep the bind they have.
        carried = CarriedShapes(meshes)
        for mesh, each in zip(meshes, skins):
            each.take_off(mesh)
        cls._align_uv_sets(meshes)
        united = cmds.rename(cmds.polyUnite(meshes, centerPivot=True, ch=False)[0], name)
        carried.put_on([united])
        if cmds.polyEvaluate(united, vertex=True) == len(skin.weights):
            skin.bind(united, skin.weights, skin.blend)
        else:
            cmds.warning(f"{name} lost the skin: a mesh in it has a second shape, which no weight is of")
        carried.put_on([united], over=True)
        return united

    @staticmethod
    def _mirror_pivot_point(obj, pivot) -> list:
        """World-space point the mirror plane passes through for *obj*.

        Every pivot mode resolves through ``XformUtils.get_operation_axis_pos``
        — the same reader :meth:`cut_along_axis`, :meth:`delete_along_axis` and
        ``DuplicateRadial`` use — so the mirror plane lands on the pivot the
        user actually sees in the viewport.  Shared by :meth:`EditUtils.mirror`
        and :meth:`EditUtils.mirror_instance` so both resolve it identically.

        This resolves the POINT only; the plane's orientation is
        :meth:`_mirror_frame`'s job.  It deliberately does not re-express the
        point in the object's frame: folding a world point through the object's
        matrix and back is the identity, so that only ever obscured things —
        it did nothing at all for ``"manip"`` / ``"baked"``, and for
        ``"object"`` / ``"original"`` it substituted the object's local ORIGIN
        for its pivot.  Those coincide on a fresh primitive and diverge the
        moment the pivot is dragged, or the object is frozen (``makeIdentity``
        leaves the rotate pivot at its world position while the local origin
        snaps to the world origin) — which is what made the Mirror panel's
        pivot look non-deterministic.
        """
        return list(XformUtils.get_operation_axis_pos(obj, pivot))

    @staticmethod
    def _meshes_in(obj, under=False) -> List[str]:
        """*obj* where it is a mesh itself, else every mesh under it (instances
        too), by long path. *under*: those under a mesh too."""
        if not under and NodeUtils.is_mesh(obj):
            return cmds.ls(obj, long=True)
        below = cmds.ls(obj, dag=True, type="transform", long=True)
        below = NodeUtils.is_mesh(below, filter=True) if below else []
        return cmds.ls(below, long=True) if below else []

    @staticmethod
    def _mesh_shapes(node) -> List[str]:
        """Every mesh *node* shows, by long path. Maya's polygon commands take one
        shape: a transform with two is refused while it is hidden."""
        return NodeUtils.get_shapes(node, type="mesh")

    @staticmethod
    def _alone(mesh: str) -> str:
        """*mesh* named so that it is measured where that path has it: a shape by
        itself is measured at each place its instances stand, a part of it at one."""
        return f"{mesh}.f[0]" if cmds.objectType(mesh, isAType="shape") else mesh

    @classmethod
    def _delete_mesh(cls, node) -> None:
        """Delete *node*, or only its shapes where other objects are parented to it."""
        if cmds.listRelatives(node, type="transform"):
            for shape in cmds.listRelatives(node, shapes=True, fullPath=True):
                cls._delete_shape(shape)
        else:
            cmds.delete(node)

    @staticmethod
    def _delete_shape(shape) -> None:
        """Take *shape* off the object its path names, and off no other instance."""
        if len(cmds.ls(shape, allPaths=True)) > 1:
            cmds.parent(shape, shape=True, removeObject=True)
        else:
            cmds.delete(shape)

    @classmethod
    def _object_reflection(cls, obj, axis_index, point, frame_matrix) -> "om.MMatrix":
        """The mirror as a matrix on *obj*'s own points (:meth:`_mirror_reflection`
        taken into its object space)."""
        world = om.MMatrix(cmds.xform(str(obj), q=True, m=True, ws=True))
        reflection = cls._mirror_reflection(axis_index, point, frame_matrix)
        return world * reflection * world.inverse()

    @staticmethod
    def _unite_through(obj, matrices) -> None:
        """Make *obj*'s mesh one ``polyUnite`` of itself, taken once through each
        of *matrices* (object space): a copy's faces follow the last one's, in
        the same order, and one a matrix reflects still faces outward.

        Linear in the mesh, where ``polyMirrorFace`` is quadratic. A command
        makes the history node first and ``polyUnite`` takes its place, so Maya
        itself settles what feeds it (the original shape, a deformer, unbaked
        vertex moves).
        """
        shape = NodeUtils.get_shape(obj, no_intermediate=True)
        first = cmds.polyNormal(obj, normalMode=0, constructionHistory=True)[0]
        source = cmds.listConnections(
            f"{first}.inputPolymesh", source=True, destination=False, plugs=True
        )[0]
        unite = cmds.createNode("polyUnite", skipSelect=True)
        for i, matrix in enumerate(matrices):
            cmds.connectAttr(source, f"{unite}.inputPoly[{i}]")
            cmds.setAttr(f"{unite}.inputMat[{i}]", *matrix, type="matrix")
        cmds.connectAttr(f"{unite}.output", f"{shape}.inMesh", force=True)
        cmds.delete(first)

    #: The angle ``polyMirrorFace`` softens a welded seam's edges under.
    MIRROR_SEAM_ANGLE = 30

    @classmethod
    def _seam_twins(cls, obj, reflection, space):
        """``(edges, moves, aside, distance)`` of the border *obj* welds to its
        own reflection, picked as ``polyMirrorFace`` picks it: the vertices nearer
        halfway than the border edges' RMS length (that in object space, the way
        there in *space*, a matrix from it).

        *edges* are the welded border's; *moves* is ``{vertex: offset to
        halfway}``. Pairs weld by *distance*, so one that would meet where another
        does (split shells touching on the plane, the slivers a cut leaves) is
        also set *aside* along the plane, ``{vertex: offset}``, to be put back once
        welded. Offsets are in object space.
        """
        fn = CoreUtils.get_mfn_mesh(obj)
        edges = cls._border_edges(obj)
        if not edges:
            return [], {}, {}, 0.0
        verts, at = np.unique(
            [fn.getEdgeVertices(e) for e in edges], return_inverse=True
        )
        at = at.reshape(-1, 2)
        points = np.array([list(fn.getPoint(int(v)))[:3] for v in verts])
        length = np.sqrt(
            np.mean(np.sum((points[at[:, 0]] - points[at[:, 1]]) ** 2, axis=1))
        )
        matrix = np.array(reflection).reshape(4, 4)
        half = (points @ matrix[:3, :3] + matrix[3, :3] - points) / 2
        way = half @ np.array(space).reshape(4, 4)[:3, :3]
        near = np.linalg.norm(way, axis=1) < length
        edges = [e for e, met in zip(edges, near[at].all(axis=1)) if met]
        verts, half, met = verts[near], half[near], (points + half)[near]
        aside, distance = cls._apart(met, matrix)
        moved = np.flatnonzero(aside.any(axis=1))
        return (
            edges,
            dict(zip(verts.tolist(), half.tolist())),
            dict(zip(verts[moved].tolist(), aside[moved].tolist())),
            distance,
        )

    @staticmethod
    def _apart(points, reflection):
        """``(offsets, distance)``: the distance two stored (float) copies of one
        point weld within, and an offset for each of *points* along the mirror
        plane of *reflection* that leaves no two of them that near."""
        distance = max(float(np.abs(points).max(initial=0)) * 1e-6, 1e-9)
        # Points at one place are neighbors along any line. This one is skew to
        # the axes, so few others are; it is turned into the plane to step along.
        line = np.array((0.5377, 0.6733, 0.5074))
        step = line + line @ reflection[:3, :3]
        step *= distance * 8 / (step @ line)
        offsets = np.zeros_like(points)
        for _ in range(100):
            along = (points + offsets) @ line
            order = np.argsort(along, kind="stable")
            rank = np.arange(len(order))
            first = np.diff(along[order], prepend=-np.inf) > distance * 4
            rank = rank - np.maximum.accumulate(np.where(first, rank, 0))
            if not rank.any():
                break
            offsets[order] += rank[:, None] * step
        return offsets, distance

    @staticmethod
    def _border_edges(obj) -> List[int]:
        """The numbers of the edges one face alone holds."""
        border = cmds.polyListComponentConversion(
            f"{obj}.f[*]", fromFace=True, toEdge=True, border=True
        )
        return Components.get_component_index(cmds.ls(border, flatten=True) or [])

    @classmethod
    def _bridge_halves(cls, obj, reflection, edges, vertices) -> None:
        """Join each of *edges*, the border of the source half of *obj* (its first
        *vertices* vertices), to its twin by one face, as ``polyMirrorFace``
        extrudes a border: whatever the way between them, in the material, at the
        UVs and in the vertex colors of the face the edge ends."""
        fn = CoreUtils.get_mfn_mesh(obj)
        faces = fn.numPolygons
        uvs, colors = cls._border_paint(obj, edges)
        extrude = cmds.polyExtrudeEdge(
            Components.convert_int_to_component(obj, edges, "e"),
            keepFacesTogether=True,
            constructionHistory=True,
        )[0]
        # UVs of their own (0), not ones shared with the source's: those come
        # with the ends of some edges swapped.
        cmds.setAttr(f"{extrude}.uvGenerationBehavior", 0)
        fn = CoreUtils.get_mfn_mesh(obj)
        added = range(faces, fn.numPolygons)
        # Each runs along its border edge and back along the extruded one, so its
        # corners 0 and 3 stand on one border vertex, 1 and 2 on the other.
        corners = np.array([fn.getPolygonVertices(f) for f in added])
        new, at = np.unique(corners[:, [3, 2]], return_index=True)
        sources = corners[:, [0, 1, 1, 0]]
        source = sources[:, [0, 1]].ravel()[at]
        points = np.array(fn.getPoints())[:, :3]
        twins, back = np.unique(source + vertices, return_inverse=True)
        aside, distance = cls._apart(
            points[twins], np.array(reflection).reshape(4, 4)
        )
        # Extruded in place: each new vertex goes to its source's twin.
        moves = points[twins][back] + aside[back] - points[new]
        shape = NodeUtils.get_shape(obj, no_intermediate=True)
        cls._offset_vertices(shape, dict(zip(new.tolist(), moves.tolist())))
        crowded = np.flatnonzero(aside.any(axis=1))
        crowded = dict(zip(twins[crowded].tolist(), aside[crowded]))
        cls._offset_vertices(shape, crowded)
        cmds.polyMergeVertex(
            Components.convert_int_to_component(
                obj, [*twins.tolist(), *new.tolist()], "vtx"
            ),
            distance=distance,
            alwaysMergeTwoVertices=False,
            constructionHistory=True,
        )
        cls._offset_vertices(shape, {v: -o for v, o in crowded.items()})
        cls._place_bridge_uvs(shape, added, sources, uvs)
        cls._place_bridge_colors(shape, added, sources, colors)
        bridge = Components.convert_int_to_component(obj, list(added), "f")
        cmds.polySoftEdge(
            cmds.polyListComponentConversion(bridge, fromFace=True, toEdge=True),
            angle=cls.MIRROR_SEAM_ANGLE,
            constructionHistory=True,
        )

    @staticmethod
    def _border_paint(obj, edges) -> Tuple[dict, dict]:
        """``(uvs, colors)``, each ``{set: {edge's vertices: {vertex: value}}}``,
        as the one face each of the border *edges* ends holds them; an edge with
        none in a set is left out of it."""
        fn = CoreUtils.get_mfn_mesh(obj)
        walk = om.MItMeshEdge(fn.dagPath())
        uvs = {name: {} for name in fn.getUVSetNames()}
        colors = {name: {} for name in fn.getColorSetNames()}

        def color(face, corner, name):
            index = fn.getColorIndex(face, corner, name)
            if index < 0:
                raise RuntimeError("no color")
            return tuple(fn.getColor(index, name))

        for edge in edges:
            walk.setIndex(edge)
            face = walk.getConnectedFaces()[0]
            corners = list(fn.getPolygonVertices(face))
            ends = tuple(sorted(fn.getEdgeVertices(edge)))
            for sets, read in ((uvs, fn.getPolygonUV), (colors, color)):
                for name, held in sets.items():
                    try:
                        held[ends] = {
                            v: read(face, corners.index(v), name) for v in ends
                        }
                    except RuntimeError:  # the face has none in this set
                        continue
        return uvs, colors

    @staticmethod
    def _insert_history(shape, node_type) -> str:
        """A new *node_type* node as the last step of *shape*'s history. By hand,
        for what a command does to the current UV or color set alone, or to one
        component a node."""
        node = cmds.createNode(node_type, skipSelect=True)
        source = cmds.listConnections(
            f"{shape}.inMesh", source=True, destination=False, plugs=True
        )[0]
        cmds.connectAttr(source, f"{node}.inputPolymesh")
        cmds.connectAttr(f"{node}.output", f"{shape}.inMesh", force=True)
        return node

    @classmethod
    def _place_bridge_uvs(cls, shape, faces, sources, uvs) -> None:
        """Lay the extruded *faces* on the UVs of the edges they came from, both
        ends of each alike (*sources*: the border vertex behind each corner;
        *uvs*: :meth:`_border_paint`)."""
        fn = CoreUtils.get_mfn_mesh(shape)
        for name, held in uvs.items():
            offsets = {}
            for face, row in zip(faces, sources.tolist()):
                ends = held.get(tuple(sorted(row[:2])))
                if ends is None:
                    continue
                for corner, vertex in enumerate(row):
                    u, v = fn.getPolygonUV(face, corner, name)
                    offsets[fn.getPolygonUVid(face, corner, name)] = (
                        ends[vertex][0] - u,
                        ends[vertex][1] - v,
                    )
            if not offsets:
                continue
            node = cls._insert_history(shape, "polyTweakUV")
            cmds.setAttr(f"{node}.uvSetName", name, type="string")
            for uv, offset in offsets.items():
                cmds.setAttr(f"{node}.uvTweak[{uv}]", *offset)

    @classmethod
    def _place_bridge_colors(cls, shape, faces, sources, colors) -> None:
        """:meth:`_place_bridge_uvs` for vertex colors."""
        fn = CoreUtils.get_mfn_mesh(shape)
        for name, held in colors.items():
            if not held:
                continue
            node = cls._insert_history(shape, "polyColorPerVertex")
            cmds.setAttr(f"{node}.colorSetName", name, type="string")
            for face, row in zip(faces, sources.tolist()):
                ends = held.get(tuple(sorted(row[:2])))
                if ends is None:
                    continue
                for vertex, source in zip(fn.getPolygonVertices(face), row):
                    plug = f"{node}.vertexColor[{vertex}].vertexFaceColor[{face}]"
                    *rgb, alpha = ends[source]
                    cmds.setAttr(f"{plug}.vertexFaceColorRGB", *rgb)
                    cmds.setAttr(f"{plug}.vertexFaceAlpha", alpha)

    @staticmethod
    def _offset_vertices(shape, offsets) -> None:
        """Move vertices of *shape* by ``{vertex: object-space offset}``."""
        for vertex, offset in offsets.items():
            plug = f"{shape}.pnts[{vertex}]"
            held = cmds.getAttr(plug)[0]
            cmds.setAttr(plug, *(a + b for a, b in zip(held, offset)))

    @classmethod
    def _mirror_combined(cls, obj, reflection, weld=None, bridge=False) -> None:
        """Mirror *obj*'s mesh into itself; with *weld*, the matrix to the space
        its distance is measured in, the seam is welded; with *bridge*, each
        border edge is joined to its twin by a face."""
        fn = CoreUtils.get_mfn_mesh(obj)
        border = cls._border_edges(obj) if bridge else []
        vertices, faces = fn.numVertices, fn.numPolygons
        edges, moves, aside, distance = (
            ([], {}, {}, 0.0) if weld is None else cls._seam_twins(obj, reflection, weld)
        )
        shading = MatUtils.get_shading_assignments(obj)
        shape = NodeUtils.get_shape(obj, no_intermediate=True)
        met = {v: o for v, o in moves.items() if max(map(abs, o)) > distance / 4}
        cls._offset_vertices(shape, met)
        cls._offset_vertices(shape, aside)

        cls._unite_through(obj, (om.MMatrix(), reflection))

        for group, members in shading.items():
            if members is not None:  # None, the whole object: they are in it
                both = sorted([*members, *(f + faces for f in members)])
                both = Components.convert_int_to_component(obj, both, "f")
                cmds.sets(both, edit=True, forceElement=group)
        if border:
            cls._bridge_halves(obj, reflection, border, vertices)
        if not moves:
            return
        seam = sorted([*moves, *(v + vertices for v in moves)])
        cmds.polyMergeVertex(
            Components.convert_int_to_component(obj, seam, "vtx"),
            distance=distance,
            alwaysMergeTwoVertices=False,
            constructionHistory=True,
        )
        # A weld keeps the lower of two numbers, the source's: its vertices and
        # edges are still the ones read above.
        cls._offset_vertices(shape, {v: [-c for c in o] for v, o in aside.items()})
        if edges:
            cmds.polySoftEdge(
                Components.convert_int_to_component(obj, edges, "e"),
                angle=cls.MIRROR_SEAM_ANGLE,
                constructionHistory=True,
            )

    @classmethod
    def _top_reflection(cls, node, axis_index, pivot, axis_frame) -> "om.MMatrix":
        """The mirror of the world across the plane *node* gives (:meth:`_mirror_frame`)."""
        return cls._mirror_reflection(axis_index, *cls._mirror_frame(node, pivot, axis_frame))

    @classmethod
    def _flip_mesh(cls, shape, matrix) -> None:
        """Take the points of *shape* through *matrix*, a reflection, its faces still outward."""
        cls._unite_through(shape, (matrix,))
        cmds.polyNormal(shape, normalMode=2, constructionHistory=False)
        cmds.delete(shape, constructionHistory=True)

    @staticmethod
    def _to_mirror(objects, children) -> Tuple[List[str], List[str], Dict[str, str]]:
        """``(given, nodes, tops)`` of a mirror of *objects*, by long path: the transforms given, those and,
        with *children*, all under them, and for each of these the highest of them that it is, or is under,
        whose plane it takes."""
        given = cmds.ls(CoreUtils.as_strings(objects), type="transform", flatten=True, long=True)
        given = list(dict.fromkeys(given))
        nodes = list(given)
        if children and given:
            nodes += cmds.listRelatives(given, allDescendents=True, type="transform", fullPath=True) or []
            nodes = list(dict.fromkeys(nodes))
        known, tops = set(nodes), {}
        for node in nodes:
            parts = node.split("|")
            over = ("|".join(parts[:end]) for end in range(2, len(parts) + 1))
            tops[node] = next(path for path in over if path in known)
        return given, nodes, tops

    @classmethod
    def _symmetrize_group(cls, group, axis, value) -> None:
        """Make *group* its own mirror image across the plane at *value* of world
        *axis* ("-x"...): the meshes on the axis' side go, the others are mirrored
        into themselves, and one the plane crosses is cut there first."""
        index = "xyz".index(axis[-1])
        sign = -1 if axis.startswith("-") else 1
        point = [0.0, 0.0, 0.0]
        point[index] = value
        # The deepest first: a mesh that goes takes what is parented to it along.
        for mesh in sorted(cls._meshes_in(group, under=True), reverse=True):
            NodeUtils.uninstance(mesh)
            mins, maxs = cls._face_extents(mesh, index)
            low, high = float(mins.min()) - value, float(maxs.max()) - value
            if max(abs(low), abs(high)) <= 1e-5:
                continue  # flat, on the plane: its own mirror image
            if min(low * sign, high * sign) >= -1e-5:
                cls._delete_mesh(mesh)
            elif max(low * sign, high * sign) <= 1e-5:
                EditUtils.mirror(
                    mesh, axis=axis[-1], pivot=tuple(point), mergeMode=1
                )
            else:
                EditUtils.cut_along_axis(
                    mesh, axis, pivot=tuple(point), delete=True, mirror=True
                )
        XformUtils._center_if_still(group)

    @staticmethod
    def _face_extents(shape, axis_index, frame_matrix=None):
        """``(mins, maxs)``: each face's extent along one axis, in world space or
        in *frame_matrix*'s, from one read of the mesh."""
        fn = CoreUtils.get_mfn_mesh(shape)
        inverse = om.MMatrix() if frame_matrix is None else frame_matrix.inverse()
        column = np.array(inverse).reshape(4, 4)[:, axis_index]
        along = np.array(fn.getPoints(om.MSpace.kWorld)) @ column
        counts, ids = fn.getVertices()
        starts = np.cumsum(counts) - np.array(counts)
        values = along[np.array(ids)]
        return np.minimum.reduceat(values, starts), np.maximum.reduceat(values, starts)

    #: Pivot keys whose frame is the object's own, not the world's.
    OBJECT_FRAME_PIVOTS = frozenset({"object", "original", "manip", "baked"})

    #: Values ``axis_frame`` accepts. ``"auto"`` derives the frame from the
    #: pivot; the rest name it outright.
    AXIS_FRAMES = frozenset({"auto", "world"} | set(OBJECT_FRAME_PIVOTS))

    @classmethod
    def _resolve_axis_frame(cls, pivot, axis_frame=None, tuple_is_object=False):
        """The frame name the axes come from, or ``None`` for world axes.

        ONE parameter answers "which axes", so every value stays meaningful
        instead of a boolean that goes dead as soon as a caller wants a
        specific frame:

        - ``None`` / ``"auto"`` — derive it from the pivot: a pivot in
          :attr:`OBJECT_FRAME_PIVOTS` brings its own frame, anything else is
          world (a tuple included, unless *tuple_is_object* — see below). This
          is the historical behavior.
        - ``"world"`` — force world axes.
        - any other frame name — force THAT frame whatever the pivot is. This
          is the case the old boolean could not express, and the one
          :meth:`cut_along_axis` needs: it hands the follow-on mirror a world
          TUPLE pivot (the tuple carries the exact cut position), and a tuple
          no longer says which frame the cut was resolved in, so the mirror
          silently fell back to world axes and tilted differently to the cut.

        (The boolean ``use_object_axes`` this replaced -- ``False`` meant
        ``"world"`` -- was retired 2026-09-21.)

        *tuple_is_object* is the face-selection convention: ``delete_along_axis``
        and ``get_all_faces_on_axis`` read a tuple pivot in the object's frame,
        because the only thing that hands them one is an object-space cut.  The
        mirror does not — a tuple a caller passes by hand is a world point.
        """
        if axis_frame is not None and axis_frame != "auto":
            if axis_frame not in cls.AXIS_FRAMES:
                raise ValueError(
                    f"axis_frame must be one of {sorted(cls.AXIS_FRAMES)}, "
                    f"got {axis_frame!r}"
                )
            return None if axis_frame == "world" else axis_frame
        if isinstance(pivot, str) and pivot in cls.OBJECT_FRAME_PIVOTS:
            return pivot
        if tuple_is_object and isinstance(pivot, (tuple, list)) and len(pivot) == 3:
            return "object"
        return None

    @staticmethod
    def _axis_frame_matrix(node, frame) -> "om.MMatrix":
        """The object->world matrix defining the operating *frame*.

        *frame* is a name out of :attr:`AXIS_FRAMES`, as resolved by
        :meth:`_resolve_axis_frame` — not a pivot. The two vocabularies overlap
        (an object-frame pivot resolves to the frame of the same name), which is
        why this used to be handed the pivot directly; they are separate
        arguments now because a tuple pivot has a frame too.

        Every frame but ``"original"`` is the node's LIVE local one.
        ``"original"`` is its **pre-freeze** frame: a freeze bakes the old local
        matrix into the points, so a point that sat at ``p`` before the freeze
        now sits at ``p * L_pre`` in the current local space — making
        ``L_pre * worldMatrix`` the pre-freeze-object->world map. Nodes with no
        bake history fall back to the live matrix, so passing ``"original"`` is
        always safe.
        """
        world = om.MMatrix(cmds.xform(str(node), q=True, m=True, ws=True))
        if frame != "original":
            return world
        stored = XformUtils.get_stored_transforms(node)
        return world if stored is None else stored["matrix"] * world

    @staticmethod
    def _extent_in_frame(target, frame_matrix):
        """``(mins, maxs)`` of *target*'s points expressed in *frame_matrix* space.

        Maya can query a bounding box in world or in the node's own local
        space, but the ``"original"`` frame is neither — so fold the world
        points in by hand. *target* is anything ``cmds.xform -q -ws -t``
        returns point positions for (``node.vtx[*]``, ``node.f[i]``, ...).

        Returns None when *target* has no queryable points — a nurbs surface
        or any other non-mesh has no ``.vtx[*]``, and ``cmds.xform`` RAISES
        on it rather than returning empty. Callers fall back to the ordinary
        bounding-box query, so an unsupported type keeps working in its live
        object frame instead of dropping out of the operation.
        """
        try:
            flat = cmds.xform(target, q=True, ws=True, t=True) or []
        except Exception:
            return None
        if len(flat) < 3:
            return None
        inv = frame_matrix.inverse()
        mins = [float("inf")] * 3
        maxs = [float("-inf")] * 3
        for i in range(0, len(flat) - 2, 3):
            pt = om.MPoint(flat[i], flat[i + 1], flat[i + 2]) * inv
            for axis in range(3):
                mins[axis] = min(mins[axis], pt[axis])
                maxs[axis] = max(maxs[axis], pt[axis])
        return mins, maxs

    @staticmethod
    def _reflection_matrix(axis_index: int, point) -> "om.MMatrix":
        """Row-vector reflection across the axis-aligned plane with normal
        ``axis_index`` passing through *point* (``p' = p * M``).

        Axis-aligned only on purpose — a tilted plane is expressed by
        conjugating this with its frame (:meth:`_mirror_reflection`) rather
        than by a general normal, so the reflection is the exact analog of
        ``polyMirrorFace``'s local mirror.
        """
        vals = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
        vals[axis_index * 4 + axis_index] = -1.0
        vals[12 + axis_index] = 2.0 * point[axis_index]
        return om.MMatrix(vals)

    @classmethod
    def _mirror_reflection(cls, axis_index: int, point, frame_matrix) -> "om.MMatrix":
        """World-space reflection across the mirror plane (``p' = p * M``).

        With no frame the plane is world-axis-aligned.  With one, the mirror is
        built IN that frame — fold in, flip the axis about the pivot, fold back
        (``F⁻¹ · R · F``).  That is precisely what ``polyMirrorFace`` does with
        ``worldSpace`` off, so :meth:`mirror_instance` and :meth:`mirror` apply
        the same operation rather than merely agreeing on a plane; they stay
        identical even where a frame is sheared or non-uniformly scaled, and any
        frame works — including ``"original"``'s pre-freeze axes, which are not
        an axis of anything Maya can be asked for directly.
        """
        if frame_matrix is None:
            return cls._reflection_matrix(axis_index, point)
        inverse = frame_matrix.inverse()
        local = om.MPoint(point[0], point[1], point[2]) * inverse
        return inverse * cls._reflection_matrix(axis_index, local) * frame_matrix

    @classmethod
    def _mirror_frame(cls, obj, pivot, axis_frame=None):
        """``(world_point, frame_matrix)`` defining the mirror plane for *obj*.

        ``frame_matrix`` is ``None`` when the plane is world-axis-aligned, and
        the object->world matrix of the named frame when the mirror should
        follow that frame's axes — see :meth:`_resolve_axis_frame` for how
        *axis_frame* and the pivot name it, and why naming it is what lets
        :meth:`cut_along_axis` mirror about the plane it just cut.

        Shared by :meth:`EditUtils.mirror` and :meth:`EditUtils.mirror_instance`
        so both resolve the plane identically.
        """
        point = cls._mirror_pivot_point(obj, pivot)
        frame = cls._resolve_axis_frame(pivot, axis_frame)
        if frame is None:
            return point, None
        return point, cls._axis_frame_matrix(obj, frame)

    @classmethod
    def _local_mirror_frame(cls, obj, frame_matrix) -> "om.MMatrix":
        """*frame_matrix* reduced to one ``polyMirrorFace`` can actually use.

        ``polyMirrorFace`` mirrors about an axis of the NODE's own local space
        (``worldSpace`` off) or of the world — it has no plane-rotation flag.
        Every operating frame but ``"original"``'s IS the node's live local
        space, so a frame equal to the live matrix passes through untouched —
        which is also what identifies ``"original"``, with no need to be told
        the frame's name (an unstamped ``"original"`` fell back to the live
        matrix upstream, and is indistinguishable here because it *is* the live
        frame).  A pre-freeze frame is neither local nor world: warn and fall
        back rather than silently mirroring about the wrong plane.
        :meth:`mirror_instance` has no such limit — it conjugates the reflection
        with whatever frame it is given — so it honors ``"original"`` exactly.
        """
        live = om.MMatrix(cmds.xform(str(obj), q=True, m=True, ws=True))
        if frame_matrix.isEquivalent(live, 1e-6):
            return frame_matrix
        cmds.warning(
            f"mirror: the axes requested for {CoreUtils.short_name(obj)} are its "
            "PRE-FREEZE ones, which polyMirrorFace cannot express — mirroring "
            "about the object's live axes instead. Use mirror_instance, or "
            "un-freeze first, to get the pre-freeze plane."
        )
        return live

    # -- mesh-similarity metrics ------------------------------------------

    #: Metrics polyEvaluate answers out of WORLD space. Maya evaluates these
    #: from float32 world positions, so their error is driven by how far the
    #: object sits from the origin — not by its size or face count.
    _WORLD_SPACE_METRICS = frozenset({"worldArea"})

    #: Relative slack for float metrics computed in OBJECT space (``area``, and
    #: the bounding-box dimensions). Measured bit-identical across translation,
    #: rotation and scale (1e-16 relative), so this is a token guard only.
    _METRIC_FLOAT_EPS = 1e-9

    #: Relative slack for :data:`_WORLD_SPACE_METRICS`. Measured across
    #: cube / sphere / torus / plane from 6 to 160,000 faces at placements out
    #: to (-1000, 500, 2000): 3.7e-6 relative in the best case and 6.7e-3 for a
    #: small object far from the origin — the float32 ulp at distance d is
    #: d·2⁻²³, so a small mesh parked far out has the coarsest area. 1% covers
    #: the measured range and still sits far below any real scale difference
    #: (a 1.01x copy already differs by 2% in area). It is not a lone gate
    #: either: the counts and the bounding-box dimensions compare exactly.
    _WORLD_METRIC_EPS = 1e-2

    @staticmethod
    def _object_dimensions(obj) -> list:
        """*obj*'s size along its OWN axes, scaled to world.

        Mirror of Blender's ``object.dimensions``. Every Maya bounding-box query
        (``polyEvaluate -boundingBox``, ``xform -q -bb``, with or without
        ``-ws``) reports a WORLD axis-aligned box, so its values encode the
        object's placement: a copy that was moved reads as a different box, and
        a rotated copy reads as a *larger* one. A SHAPE's ``boundingBoxMin`` /
        ``boundingBoxMax`` are the only orientation-free measure Maya exposes
        (they ignore the transform entirely, hence the world-scale factor —
        without it a scaled copy would read as the same size).

        NOT ``XformUtils.get_bounding_box(obj, "box")``, which answers a
        different question: a world axis-aligned box (or, with ``world_space=False``,
        the object-space one). This returns SIZE along the object's own axes.
        """
        shapes = (
            cmds.listRelatives(obj, shapes=True, noIntermediate=True, fullPath=True)
            or []
        )
        if not shapes:
            return []
        lo = [
            min(cmds.getAttr(f"{s}.boundingBoxMin")[0][i] for s in shapes)
            for i in range(3)
        ]
        hi = [
            max(cmds.getAttr(f"{s}.boundingBoxMax")[0][i] for s in shapes)
            for i in range(3)
        ]
        scale = cmds.xform(obj, q=True, scale=True, worldSpace=True) or (1.0, 1.0, 1.0)
        return [abs((hi[i] - lo[i]) * scale[i]) for i in range(3)]

    @classmethod
    def _metric_values(cls, obj, metrics) -> dict:
        """``polyEvaluate`` results for *obj*, keyed by metric, normalized.

        Bounding-box metrics are replaced by transform-independent dimensions
        (see :meth:`_object_dimensions`) so 'similar' means the same shape and
        size, not the same placement.
        """

        def is_pair(v):
            return (
                isinstance(v, (list, tuple))
                and len(v) == 2
                and all(isinstance(n, (int, float)) for n in v)
            )

        values = {}
        for key, flag in metrics.items():
            if key == "boundingBox":
                values[key] = cls._object_dimensions(obj)
                continue
            result = cmds.polyEvaluate(obj, **{key: flag})
            # The 2d / component bbox variants stay on polyEvaluate; reduce
            # their (min, max) pairs to extents for the same reason.
            if key.startswith("boundingBox") and isinstance(result, (list, tuple)):
                if all(is_pair(axis) for axis in result):
                    result = [abs(hi - lo) for lo, hi in result]
            values[key] = ptk.make_iterable(result)
        return values

    @classmethod
    def _metric_tolerance(cls, tolerance, key, a, b) -> float:
        """Effective tolerance for comparing metric *key*'s values.

        Integer metrics (the vertex/edge/face/… counts) keep the caller's
        tolerance verbatim — a count off by one must stay a non-match no matter
        how dense the mesh. Float metrics get a RELATIVE floor, generous for the
        world-space ones (see :data:`_WORLD_METRIC_EPS`) and nominal for the
        object-space ones, so that a tolerance of 0 means "identical" rather
        than "bit-identical after a world transform", which nothing satisfies.
        """
        numbers = [v for v in ptk.flatten([a, b]) if isinstance(v, (int, float))]
        if not any(isinstance(v, float) for v in numbers):
            return tolerance
        eps = (
            cls._WORLD_METRIC_EPS
            if key in cls._WORLD_SPACE_METRICS
            else cls._METRIC_FLOAT_EPS
        )
        magnitude = max((abs(v) for v in numbers), default=0.0)
        return max(tolerance, eps * magnitude)

    @classmethod
    def _metrics_are_similar(cls, a, b, tolerance) -> bool:
        """Compare two :meth:`_metric_values` results metric-by-metric.

        Per-metric (rather than one flat compare) so each metric's floor is
        derived from its own magnitude and its own coordinate space.
        """
        if a.keys() != b.keys():
            return False
        return all(
            ptk.are_similar(
                a[key],
                b[key],
                tolerance=cls._metric_tolerance(tolerance, key, a[key], b[key]),
            )
            for key in a
        )

    # -- overlapping-duplicate verification -----------------------------------
    #
    # A world-space fingerprint is a SNAPSHOT of one frame, and a scene is
    # saved on whichever frame the artist left it on. Two animated props
    # parked at the same home position there fingerprint as duplicates while
    # being far apart during every frame they are actually both on screen --
    # measured on PROPS_ASSEMBLY (saved at f3324): 0.00 cm apart there, but
    # 54-96 cm apart across the whole window both were visible, and one of
    # them was hidden at f3324 anyway. So a candidate group is real only when
    # its members are coincident AND co-visible at the SAME instant.

    #: Times sampled when a candidate group is animated. Coarse on purpose:
    #: the group is already known to be geometrically identical, so this only
    #: asks whether they are ever in the same place at the same time.
    _OVERLAP_TIME_SAMPLES = 24
    #: Ceiling on the group's own key times added to the sweep, so a densely
    #: keyed rig cannot turn a cheap verification into a per-frame scan.
    _OVERLAP_KEY_TIME_CAP = 400
    #: World-origin agreement (scene units) below which two transforms are
    #: treated as the same place -- loose enough to survive evaluation noise
    #: at a sampled time, far tighter than any real separation.
    _OVERLAP_TOLERANCE = 1e-3

    @staticmethod
    def _visibility_chain(obj: str) -> List[str]:
        """*obj* and every ancestor transform -- visibility is INHERITED."""
        out, cur = [], obj
        while cur:
            out.append(cur)
            parents = cmds.listRelatives(cur, parent=True, fullPath=True)
            cur = parents[0] if parents else None
        return out

    #: Destination attributes whose animation can move a node or hide it.
    #: Matched as PREFIXES against long names, so ``rotate`` also covers
    #: ``rotatePivot``/``rotateAxis`` and ``scale`` covers ``scalePivot``.
    _MOTION_ATTR_PREFIXES = (
        "translate",
        "rotate",
        "scale",
        "shear",
        "visibility",
        "offsetParentMatrix",
        "inheritsTransform",
    )

    @staticmethod
    def _is_time_varying(objects: Iterable[str]) -> bool:
        """Does anything move or blink anywhere in these objects' ancestry?

        Answers whether a single-frame verdict can be trusted at all.

        Enumerates the node's incoming connections rather than querying named
        compound plugs: measured in mayapy, ``listConnections("x.translate")``
        returns None when only ``translateX`` is keyed, and a parentConstraint
        drives the three CHILD plugs as well -- so asking for the compound
        misses both of the commonest ways a prop moves. Reading connections
        also means a constraint or an expression counts as motion without
        being enumerated by type. A display layer's ``drawOverride`` link is
        excluded by the prefix filter, so layered-but-static geometry does not
        pay for sampling it does not need.
        """
        for obj in objects:
            for node in _EditUtilsInternal._visibility_chain(obj):
                pairs = (
                    cmds.listConnections(
                        node,
                        source=True,
                        destination=False,
                        connections=True,
                        plugs=True,
                    )
                    or []
                )
                for dst in pairs[::2]:
                    attr = dst.split(".", 1)[-1]
                    if attr.startswith(_EditUtilsInternal._MOTION_ATTR_PREFIXES):
                        return True
        return False

    @staticmethod
    def _visible_at(obj: str, time: Optional[float]) -> bool:
        """Effective visibility of *obj* at *time* (None = the current frame).

        ``getAttr(..., time=)`` evaluates without moving the current frame, so
        this carries none of the scene-state side effects a ``currentTime``
        sweep would.
        """
        for node in _EditUtilsInternal._visibility_chain(obj):
            plug = f"{node}.visibility"
            try:
                value = (
                    cmds.getAttr(plug)
                    if time is None
                    else cmds.getAttr(plug, time=time)
                )
            except (RuntimeError, ValueError):
                continue
            if not value:
                return False
        return True

    @staticmethod
    def _world_transform(obj: str, time: Optional[float]):
        """*obj*'s whole world matrix at *time*, or None if unreadable.

        The WHOLE matrix, not just the origin: two meshes sharing an origin
        while differently oriented occupy different space, and accepting them
        would reintroduce a false positive on the very sample meant to
        confirm one. The full row is already fetched either way.
        """
        plug = f"{obj}.worldMatrix[0]"
        try:
            m = cmds.getAttr(plug) if time is None else cmds.getAttr(plug, time=time)
        except (RuntimeError, ValueError):
            return None
        if not m:
            return None
        return tuple(m[0] if isinstance(m[0], (list, tuple)) else m)

    @classmethod
    def _really_overlaps(cls, group: List[str]) -> bool:
        """Are these fingerprint-identical meshes ever stacked ON SCREEN?

        The fingerprint proves they are the same geometry in the same place on
        ONE frame. This asks what that frame cannot: is there any moment at
        which they are both visible and co-located? A static group is settled
        by the current frame alone; an animated one is sampled across the
        animation range and passes on the first confirming instant.
        """
        if not cls._is_time_varying(group):
            return all(cls._visible_at(obj, None) for obj in group)

        start = float(cmds.playbackOptions(query=True, animationStartTime=True))
        end = float(cmds.playbackOptions(query=True, animationEndTime=True))
        step = max(0.0, end - start) / max(1, cls._OVERLAP_TIME_SAMPLES - 1)
        # The group's OWN key times come first after the current frame. A
        # uniform sweep alone can step over a genuine overlap: 24 samples of a
        # 3468-frame range resolve ~145 frames, so a shorter stacked window
        # would be missed -- and a missed overlap ships the defect, which is
        # the worse direction for an export gate. Keys are where a swap
        # actually happens, so they are exactly the instants worth testing.
        keyed = set()
        for obj in group:
            for node in cls._visibility_chain(obj):
                for t in cmds.keyframe(node, query=True, timeChange=True) or ():
                    keyed.add(float(t))
                    if len(keyed) >= cls._OVERLAP_KEY_TIME_CAP:
                        break
        # The current frame first: it is what the fingerprint was built on, so
        # a genuinely stacked pair confirms before any sampling is paid for.
        times = (
            [None]
            + sorted(keyed)[: cls._OVERLAP_KEY_TIME_CAP]
            + [start + step * i for i in range(cls._OVERLAP_TIME_SAMPLES)]
        )

        for time in times:
            if not all(cls._visible_at(obj, time) for obj in group):
                continue
            matrices = [cls._world_transform(obj, time) for obj in group]
            if any(m is None or len(m) != 16 for m in matrices):
                continue
            first = matrices[0]
            if all(
                max(abs(a - b) for a, b in zip(first, other)) <= cls._OVERLAP_TOLERANCE
                for other in matrices[1:]
            ):
                return True
        return False

    @staticmethod
    def _components_of_joined(faces: List[str], to: str) -> List[set]:
        """The edges (*to* ``"toEdge"``) or vertices (``"toVertex"``) of *faces*, one set for each
        group of faces that share any of them, directly or through others."""
        held = [set(Components._connected_components(face, to)) for face in faces]
        return [set().union(*group) for group in ptk.IterUtils.group_by_shared(held, keys=set)]


class EditUtils(ptk.HelpMixin, _EditUtilsInternal):
    """ """

    # Backward compatibility aliases - these methods have moved to Snap class
    from mayatk.edit_utils.snap import Snap

    snap_closest_verts = staticmethod(Snap.snap_to_closest_vertex)
    conform_to_surface = staticmethod(Snap.snap_to_surface)

    @staticmethod
    def get_symmetry() -> dict:
        """Maya's modeling symmetry (``symmetricModelling``): what tentacle's
        symmetry panel mirrors. Twin of blendertk's ``EditUtils.get_symmetry``
        (the active mesh's mirror flags there).

        Returns:
            dict: ``enabled`` (bool); ``axes`` (the mirrored axis, ``[]`` when off
                or topological: Maya mirrors one axis at a time); ``space``
                (``"world"``, ``"object"`` or ``"topo"``); ``by_axis`` (False
                under topological symmetry, which a seam edge seeds and no axis
                governs).
        """
        enabled = bool(cmds.symmetricModelling(query=True, symmetry=True))
        space = cmds.symmetricModelling(query=True, about=True) or "world"
        by_axis = space != "topo"
        axis = (cmds.symmetricModelling(query=True, axis=True) or "x").lower()
        return {
            "enabled": enabled,
            "axes": [axis] if enabled and by_axis else [],
            "space": space,
            "by_axis": by_axis,
        }

    @staticmethod
    @CoreUtils.undoable
    def set_symmetry(
        axis: Optional[str] = None, state: bool = True, space: Optional[str] = None
    ) -> dict:
        """Set Maya's modeling symmetry: an axis on or off, and/or its space.

        Twin of blendertk's ``EditUtils.set_symmetry`` (the selected meshes'
        mirror flags there). Maya mirrors one axis at a time, scene-wide: turning
        an axis on replaces the current one, and turning off an axis that is not
        the current one changes nothing.

        Parameters:
            axis (str, optional): ``"x"``, ``"y"`` or ``"z"``.
            state (bool): On or off, for *axis*.
            space (str, optional): ``"world"``, ``"object"`` or ``"topo"``.
                Topological symmetry is seeded by a selected seam edge, and turns
                symmetry on.

        Returns:
            dict: The resulting :meth:`get_symmetry`.

        Raises:
            ValueError: ``"topo"`` with no edge selected, or Maya refusing it.
        """
        if space == "topo":
            if not cmds.filterExpand(selectionMask=32):
                raise ValueError("Select an edge first to seed topological symmetry.")
            try:
                cmds.symmetricModelling(edit=True, symmetry=True, about="topo")
            except RuntimeError as error:
                raise ValueError(
                    "Topological symmetry could not be activated: "
                    "select a seam edge before activation."
                ) from error
        elif space is not None:
            cmds.symmetricModelling(edit=True, about=space)
        if axis is not None:
            axis = axis.lower()
            if state:
                cmds.symmetricModelling(edit=True, symmetry=True, axis=axis)
            elif (cmds.symmetricModelling(query=True, axis=True) or "").lower() == axis:
                cmds.symmetricModelling(edit=True, symmetry=False)
        return EditUtils.get_symmetry()

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.reparent
    @DisplayUtils.add_to_isolation
    def combine_objects(
        objects=None,
        group_by_material=False,
        cluster_by_distance=False,
        threshold=10000.0,
        uninstance=True,
        **kwargs,
    ):
        """Combine multiple meshes.

        Parameters:
            objects (list): List of mesh objects to combine, each with every mesh under it.
            group_by_material (bool): Combine objects into groups based on their assigned materials.
            cluster_by_distance (bool): Subdivide combine groups by spatial
                proximity. Works with or without ``group_by_material``.
            threshold (float): The maximum distance between objects to be considered in the same cluster.
            uninstance (bool): Give each input a mesh of its own first (default).
                ``polyUnite`` takes every instance of a mesh with it, those
                that were not given too: False lets it, but for skinned ones.

        Each member's UV sets are renamed by index to the first member's set
        names before uniting, so a ``UVChannel_1`` mesh joins a ``map1`` mesh's
        UVs instead of splitting into its own set.

        Skinned meshes become one skinned mesh, each vertex moved as it was and
        the bind pose kept. A warning names what cannot be: the skins, where
        one of the meshes has none; the bind, where they were bound in
        different poses, or what drives it differs; the envelope of those that
        had another; and what else deformed them. A locked one is refused.

        The blend shapes of each go on: its blendShape moves its vertices of the
        combined mesh, with the targets, weights, keys and drivers it had. A
        warning names those that cannot: of a referenced mesh, of skinned meshes
        bound in different poses, and of one that loses its skin.
        """
        if objects is None:
            objects = cmds.ls(
                selection=True,
            )

        # Handle legacy argument
        if "allow_multiple_mats" in kwargs:
            # Legacy: allow_multiple_mats=True -> group_by_material=False
            # Legacy: allow_multiple_mats=False -> group_by_material=True
            group_by_material = not kwargs["allow_multiple_mats"]

        if "material_mode" in kwargs:
            val = kwargs["material_mode"]
            if val == "group" or val is False:  # False meant "prevent mixed" -> group
                group_by_material = True

        if not objects or len(objects) < 2:
            cmds.inViewMessage(
                statusMessage="<hl>Insufficient selection.</hl> Operation requires at least two objects",
                fade=True,
                position="topCenter",
            )
            return None

        # Fork instanced inputs to unique shapes first — see ``uninstance`` in
        # the docstring. Sibling instances outside the selection keep the
        # original shape and survive the unite.
        if uninstance:
            objects = cmds.ls(CoreUtils.as_strings(objects), long=True) or objects
            NodeUtils.uninstance(_EditUtilsInternal._united_by(objects))

        def unite_group(group_objs, label):
            # Get name before combine destroys the object
            name = str(group_objs[0]).split("|")[-1].split(":")[-1]
            try:
                return _EditUtilsInternal._unite(group_objs, name)
            except Exception as e:
                cmds.warning(f"Failed to combine {label}: {e}")
                return None

        # Suspend viewport refresh across the heavy work. On large selections
        # the per-command idle redraws in interactive Maya are what make this
        # appear to hang; the guard re-enables refresh even on error.
        with CoreUtils.suspended_refresh():
            if group_by_material:
                groups = MatUtils.group_objects_by_material(
                    objects,
                    cluster_by_distance=cluster_by_distance,
                    threshold=threshold,
                )
            elif cluster_by_distance:
                clusters = MatUtils._cluster_objects_by_distance(objects, threshold)
                groups = {f"cluster_{i}": c for i, c in enumerate(clusters)}
            else:
                return unite_group(objects, "selection")

            combined_meshes = []
            for key, group_objs in groups.items():
                if len(group_objs) < 2:
                    continue
                mesh = unite_group(group_objs, f"group {key}")
                if mesh:
                    combined_meshes.append(mesh)

            if not combined_meshes:
                cmds.warning("No groups found with more than 1 object to combine.")
                return None

            return combined_meshes

    @staticmethod
    @CoreUtils.undoable
    def group_objects(objects=None):
        """Group the given objects (or selection), center the pivot, and rename the group.

        Args:
            objects (list, optional): Objects to group. Defaults to selection.

        Returns:
            str: The created group.
        """
        if objects is None:
            objects = cmds.ls(
                selection=True,
            )

        objects = cmds.ls(CoreUtils.as_strings(objects), objectsOnly=True)

        if objects:
            grp = cmds.group(objects)
            XformUtils._center_on_geometry(grp)
            # Rename to first object's name. cmds.rename returns the
            # final name (Maya may auto-suffix on conflict).
            name = str(objects[0]).split("|")[-1].split(":")[-1]
            grp = cmds.rename(grp, name)
        else:  # If nothing selected, create empty group.
            grp = cmds.group(empty=True, name="null")

        return grp

    @staticmethod
    @CoreUtils.undoable
    def ungroup_objects(objects=None) -> List[str]:
        """Inverse of `group_objects` — dissolve the given group(s) (or selection).

        Each group's children are reparented one level up (world transforms
        preserved) and the emptied group is deleted. A *group* is a plain
        transform with no shape of its own, so joints / locators / geometry in
        the selection are skipped rather than dissolved. `cmds.ungroup` leaves
        the freed children selected — blendertk's mirror reproduces that, so a
        hotkey lands the user on the same state in either DCC.

        Args:
            objects (list, optional): Groups to dissolve. Defaults to selection.

        Returns:
            list: The freed children, at their new paths.
        """
        if objects is None:
            objects = cmds.ls(selection=True, long=True)

        objects = cmds.ls(CoreUtils.as_strings(objects), long=True, objectsOnly=True)

        # `NodeUtils.is_group` is the canonical "transform with no shape" test
        # (queried per node so these stay long paths — its `filter=True` form
        # returns short names). Joints / IK handles also carry no shape but are
        # not `transform`, so they're excluded there too.
        groups = [o for o in objects if NodeUtils.is_group(o)]
        if not groups:
            cmds.warning("No groups in the selection to ungroup.")
            return []

        # Deepest first: dissolving an inner group rewrites its children's
        # paths but leaves an outer group's own path (and so this list) valid.
        groups.sort(key=lambda n: n.count("|"), reverse=True)

        # Track the freed children by UUID: `ungroup` rewrites their paths (and
        # can rename on a clash at the new level), so a name captured up front
        # would be stale by the time the last group is dissolved.
        freed_uuids: List[str] = []
        for grp in groups:
            if not cmds.objExists(grp):  # same group passed in twice
                continue
            children = cmds.listRelatives(grp, children=True, fullPath=True)
            if children:
                freed_uuids.extend(cmds.ls(children, uuid=True) or [])
                cmds.ungroup(grp, absolute=True)
            else:  # `ungroup` errors on a childless group; just remove it.
                cmds.delete(grp)

        # A leaf under nested groups is handed up once per level, hence the dedupe.
        return cmds.ls(list(dict.fromkeys(freed_uuids)), long=True)

    @staticmethod
    @CoreUtils.undoable
    @DisplayUtils.add_to_isolation
    def separate_objects(
        objects=None,
        by_material: bool = False,
        group_by_material: bool = False,
        center_pivots: bool = True,
        rename: bool = False,
        uninstance: bool = True,
        select: bool = False,
    ) -> List:
        """Separate meshes into individual objects. ``select``: select the
        results (the separated meshes, or the groups) after.

        The parts of a skinned mesh are skinned as it was, under the same bind
        pose. Its blend shapes stay too: the one blendShape moves every part
        that a target of it moves, with the weights, keys and drivers it had.
        Whatever else deforms it is baked or dropped, with a warning that names it.

        Args:
            objects: Mesh transforms to process. Defaults to selection.
            by_material: If True, ensure each result has exactly one material —
                faces of each non-residual material are detached into their own
                shell before separation, so a connected mesh with multiple
                materials still splits cleanly.
            group_by_material: If True, parent the results under per-material
                transform groups (mirror of
                ``combine_objects(group_by_material=True)``). When this is set
                the return value is the list of new groups instead of the
                separated meshes.
            center_pivots: If True, center pivots on resulting transforms,
                but not where a constraint or a driven turn acts about one: it would move.
            rename: If True, rename resulting objects using the original name
                plus a location-based suffix.
            uninstance: Give each input a mesh of its own first (default).
                ``polySeparate`` takes every instance of a mesh with it, those
                that were not given too: False lets it.

        Returns:
            List of separated transform nodes — or, when ``group_by_material``
            is True, the list of created group transforms.
        """
        if objects is None:
            objects = cmds.ls(sl=True, objectsOnly=True)

        if not objects:
            cmds.warning("Nothing selected. Operation requires an object selection.")
            return []

        separated_objects: List[str] = []
        # Per-source results so the grouping helper can name the groups and
        # leaves after the originating object instead of after the material.
        results_by_source: List[Tuple[str, List[str]]] = []

        for obj in cmds.ls(
            CoreUtils.as_strings(objects), objectsOnly=True, transforms=True
        ):
            original_name = str(obj).split("|")[-1].split(":")[-1]
            current_results: List[str] = []
            separated = False
            if any(cmds.referenceQuery(mesh, isNodeReferenced=True) and SkinRecord.cluster_of(mesh)
                   for mesh in _EditUtilsInternal._meshes_in(obj)):
                cmds.warning(f"{original_name} is referenced and skinned: import the reference to separate it")
                continue
            mats = MatUtils.get_mats(obj) if by_material else []

            # Fork what will come apart to a unique shape first — see
            # ``uninstance`` in the docstring. Sibling instances outside the
            # selection keep the original shape and survive the separate.
            if uninstance:
                for mesh in _EditUtilsInternal._meshes_in(obj):
                    shells = sum(
                        cmds.polyEvaluate(shape, shell=True)
                        for shape in _EditUtilsInternal._mesh_shapes(mesh)
                    )
                    if shells > 1 or len(mats or []) > 1:
                        NodeUtils.uninstance(mesh)

            # Material-based pre-pass: detach each non-residual material's
            # faces into their own shell so the subsequent polySeparate
            # produces one transform per material. Without this, a connected
            # multi-material mesh would not split, and a mesh with disjoint
            # shells that each carry multiple materials would only split per
            # shell.
            chipped = False
            if by_material:
                if mats and len(mats) > 1:
                    for mat in mats[:-1]:
                        try:
                            faces = MatUtils.find_by_mat_id(mat, [obj], shell=False)
                            if faces:
                                cmds.polyChipOff(
                                    faces, dup=False, kft=True, ch=True, off=0
                                )
                                chipped = True
                        except Exception as e:
                            cmds.warning(
                                f"polyChipOff failed for '{obj}' / '{mat}': {e}"
                            )

            # Split disjoint shells. After the by_material pre-pass these
            # include one shell per material; otherwise it splits whatever
            # disjoint shells already existed on the input mesh. It takes a skin
            # off, so the parts are bound again as the whole was.
            shells = cmds.polyEvaluate(obj, shell=True)
            apart = isinstance(shells, int) and shells > 1  # words, for a group
            carried = CarriedShapes([obj] if apart else [])
            skin = SkinRecord.taken_off(obj) if apart else None
            if chipped and not skin:
                # Deformer-safe: a plain delete -ch would drop what deforms it.
                NodeUtils.delete_history(obj)
            try:
                own = _EditUtilsInternal._mesh_shapes(obj)  # Maya refuses a transform with a mesh under it
                sep = cmds.polySeparate(own[0] if len(own) == 1 else obj, ch=False)
                if sep:
                    current_results = list(sep)
                    separated = True
            except Exception:
                pass

            if not separated:
                current_results = [obj]
            carried.put_on(current_results)
            if skin:
                skin.bind_parts(current_results)
                carried.put_on(current_results, over=True)

            # Post-Processing
            if center_pivots:
                for res in current_results:
                    try:
                        XformUtils._center_if_still(res)
                    except Exception:
                        pass

            # Location-suffix rename only applies on the flat-result path. The
            # group-by-material path runs its own source-name + letter/number
            # naming pass (see _group_results_by_material).
            if rename and not group_by_material and len(current_results) > 1:
                uuids = cmds.ls(current_results, uuid=True) or []
                try:
                    Naming.rename(current_results, to=original_name)
                    if uuids:
                        renamed = [
                            cmds.ls(u, long=False)[0] for u in uuids if cmds.ls(u)
                        ]
                        if renamed:
                            current_results = renamed
                    Naming.append_location_based_suffix(current_results)
                    if uuids:
                        renamed = [
                            cmds.ls(u, long=False)[0] for u in uuids if cmds.ls(u)
                        ]
                        if renamed:
                            current_results = renamed
                except Exception as e:
                    cmds.warning(f"Rename failed for {original_name}: {e}")

            results_by_source.append((original_name, current_results))
            separated_objects.extend(current_results)

        if group_by_material and separated_objects:
            separated_objects = EditUtils._group_results_by_material(results_by_source)
        if select and separated_objects:
            cmds.select(separated_objects, replace=True)
        return separated_objects

    @staticmethod
    def _group_results_by_material(
        results_by_source: List[Tuple[str, List[str]]],
    ) -> List[str]:
        """Parent material-bucketed results under per-source groups.

        For every ``(source_name, results)`` entry, results are bucketed by
        material; one transform group is created per bucket. Groups are named
        ``{source}_{suffix}_grp`` and child meshes are renamed
        ``{source}_{suffix}`` (single child) or ``{source}_{suffix}_{inner}``
        (multiple children per bucket). The suffix scheme is letters
        (``A, B, ...``) when the count is ≤ 26, else zero-padded numerics.

        Returns:
            List of created group transforms.
        """
        groups: List[str] = []

        for source_name, results in results_by_source:
            buckets = MatUtils.group_objects_by_material(
                [r for r in results if cmds.objExists(r)]
            )
            items = [
                (k, [m for m in v if cmds.objExists(m)]) for k, v in buckets.items()
            ]
            items = [(k, v) for k, v in items if v]
            if not items:
                continue

            grp_suffixes = ptk.StrUtils.sequential_suffixes(len(items))

            for grp_idx, (_mat_key, members) in enumerate(items):
                grp_suffix = grp_suffixes[grp_idx]
                grp = cmds.group(empty=True, name=f"{source_name}_{grp_suffix}_grp")

                if len(members) == 1:
                    inner_suffixes = [""]
                else:
                    inner_suffixes = [
                        f"_{s}"
                        for s in ptk.StrUtils.sequential_suffixes(
                            len(members), lowercase=True
                        )
                    ]
                for member, inner in zip(members, inner_suffixes):
                    new = _EditUtilsInternal._safe_rename(
                        member, f"{source_name}_{grp_suffix}{inner}"
                    )
                    _EditUtilsInternal._safe_parent(new, grp)

                try:
                    XformUtils._center_on_geometry(grp)
                except Exception:
                    pass
                groups.append(grp)

        return groups

    @staticmethod
    @CoreUtils.undoable
    def merge_vertices(objects=None, tolerance=0.001, selected_only=None):
        """Merge the vertices within *tolerance*. One undo step. Twin of
        blendertk's ``EditUtils.merge_vertices``.

        Parameters:
            objects (str/obj/list, optional): Meshes, every vertex of which
                merges, or components. ``None``: the selection.
            tolerance (float): The maximum merge distance.
            selected_only (bool, optional): Merge only the selected components
                (selected vertices merge; selected edges and faces collapse to
                their center). ``None``: when *objects* holds components.

        Returns:
            (list/None): ``[]`` with nothing to merge; otherwise None.
        """
        nodes = (
            CoreUtils.as_strings(objects)
            if objects is not None
            else cmds.ls(selection=True) or []
        )
        if not nodes:
            return []
        components = cmds.filterExpand(nodes, selectionMask=(31, 32, 34)) or []
        if selected_only is None:
            selected_only = bool(components)
        if selected_only and objects is not None and components:
            cmds.select(components, replace=True)
        objects = nodes
        if selected_only:  # Merge only selected components (selection-based;
            # runs once — this used to sit inside the per-object loop and
            # re-merged the same selection N times).
            if cmds.filterExpand(selectionMask=31):  # selectionMask=vertices
                sel = cmds.ls(selection=True)
                cmds.polyMergeVertex(
                    sel,
                    distance=tolerance,
                    alwaysMergeTwoVertices=True,
                    constructionHistory=True,
                )
            else:  # If selection type is edges or facets:
                mel.eval("MergeToCenter")
            return

        objects_str = [str(o) for o in ptk.make_iterable(objects)]
        for obj in NodeUtils.get_shape_node(objects_str):
            obj = str(obj)
            if cmds.objectType(obj) != "mesh":  # Ensure obj is a Mesh
                cmds.warning(f"Merge Vertices: Skipping non-mesh object: {obj}")
                continue  # Skip locators, cameras, etc.

            cmds.polyMergeVertex(
                f"{obj}.vtx[*]",
                distance=tolerance,
                alwaysMergeTwoVertices=False,
                constructionHistory=False,
            )

        cmds.select(clear=True)
        cmds.select(objects_str)

    #: Boolean operations -> Maya's interactive boolean tool for each.
    _BOOLEAN_TOOLS = {
        "union": "PolygonBooleanUnion",
        "difference": "PolygonBooleanDifference",
        "intersection": "PolygonBooleanIntersection",
    }

    @staticmethod
    @CoreUtils.undoable
    def boolean_objects(objects=None, operation="difference", interactive=False):
        """Boolean meshes: the first is the base, the rest its operands. One
        undo step. Twin of blendertk's ``EditUtils.boolean_objects`` (Boolean
        modifiers there).

        Parameters:
            objects (list, optional): Meshes, base first. ``None``: the selection.
            operation (str): ``"union"``, ``"difference"`` or ``"intersection"``.
            interactive (bool): Maya's interactive boolean tool, which keeps the
                operation editable, instead of the baked ``polyCBoolOp``.

        Returns:
            list: The result; ``[]`` with fewer than two meshes.

        Raises:
            ValueError: An unknown *operation*.
        """
        tool = EditUtils._BOOLEAN_TOOLS.get(operation)
        if tool is None:
            raise ValueError(
                f"Unknown boolean operation {operation!r}: "
                f"use one of {sorted(EditUtils._BOOLEAN_TOOLS)}."
            )
        nodes = (
            CoreUtils.as_strings(objects)
            if objects is not None
            else cmds.ls(selection=True) or []
        )
        nodes = cmds.ls(nodes, objectsOnly=True, flatten=True) or [] if nodes else []
        if len(nodes) < 2:
            return []
        if interactive:
            cmds.select(nodes, replace=True)
            mel.eval(tool)
            return cmds.ls(selection=True) or nodes
        from mayatk.edit_utils.macros._macros import Macros

        result = Macros.m_boolean(nodes, operation=operation)
        return [result] if result else []

    @staticmethod
    @CoreUtils.undoable
    def wedge(objects=None, angle=None, divisions=None):
        """Wedge the selected faces about a selected edge of theirs: they sweep
        *angle* degrees around it in *divisions* steps (Maya's Wedge). One undo
        step. Twin of blendertk's ``EditUtils.wedge``.

        Parameters:
            objects: The faces plus the hinge edge(s); ``None``: the selection.
            angle (float, optional): The sweep, in degrees; ``None``: Maya's
                Wedge setting.
            divisions (int, optional): The steps; ``None``: Maya's Wedge setting.

        Returns:
            (int/list): 1 when wedged, 0 when Maya refused the selection (it
                needs faces plus one of their edges); ``[]`` with nothing
                selected.
        """
        nodes = (
            CoreUtils.as_strings(objects)
            if objects is not None
            else cmds.ls(selection=True) or []
        )
        if not nodes:
            return []
        if objects is not None:
            cmds.select(nodes, replace=True)
        settings = {}
        if angle is not None:
            settings["polyWedgeFaceAngle"] = float(angle)
        if divisions is not None:
            settings["polyWedgeFaceDivisions"] = int(divisions)
        with CoreUtils.temp_option_vars(settings):
            try:
                mel.eval("WedgePolygon")
            except RuntimeError:
                return 0
        return 1

    @staticmethod
    @CoreUtils.undoable
    def select_edges_by_angle(objects=None, low_angle=0.0, high_angle=180.0):
        """Select the edges whose two faces meet at an angle within
        ``[low_angle, high_angle]`` degrees, in edge component mode. One undo
        step. Twin of blendertk's ``EditUtils.select_edges_by_angle``.

        Parameters:
            objects: Meshes; ``None``: the selection (a component stands for its
                object).

        Returns:
            (int/list): The number of edges selected; ``[]`` with nothing
                selected.
        """
        nodes = (
            CoreUtils.as_strings(objects)
            if objects is not None
            else cmds.ls(selection=True) or []
        )
        nodes = cmds.ls(nodes, objectsOnly=True) or [] if nodes else []
        if not nodes:
            return []
        edges = (
            Components.get_edges_by_normal_angle(
                nodes, low_angle=low_angle, high_angle=high_angle
            )
            or []
        )
        if edges:
            cmds.select(edges, replace=True)
        else:
            cmds.select(clear=True)
        cmds.selectMode(component=True)
        cmds.selectType(edge=True)
        return len(cmds.ls(edges, flatten=True) or []) if edges else 0

    @staticmethod
    @CoreUtils.undoable
    def merge_vertex_pairs(vertices):
        """Merge vertices in pairs by moving them to their center and merging.

        Parameters:
            vertices (list): A list of vertices to merge in pairs.
        """
        if not vertices:
            cmds.warning("No vertices provided for merging.")
            return

        # Flatten the list to ensure all vertices are individual nodes
        vertices = cmds.ls(vertices, flatten=True)
        if len(vertices) % 2 != 0:
            cmds.warning(
                "An odd number of vertices was provided; the last vertex will be ignored."
            )

        vertex_pairs = [
            (vertices[i], vertices[i + 1]) for i in range(0, len(vertices) - 1, 2)
        ]

        for vtx1, vtx2 in vertex_pairs:
            try:  # Get the world-space positions of the vertices
                pos1 = cmds.pointPosition(vtx1, world=True)
                pos2 = cmds.pointPosition(vtx2, world=True)

                # Calculate the midpoint
                center_point = [(a + b) / 2.0 for a, b in zip(pos1, pos2)]

                # Move both vertices to the center point
                cmds.xform(vtx1, worldSpace=True, translation=center_point)
                cmds.xform(vtx2, worldSpace=True, translation=center_point)

            except Exception as e:
                cmds.warning(f"Failed to move vertices {vtx1} and {vtx2}: {e}")

        cmds.polyMergeVertex(vertices, d=0.001)  # Merge the vertices

    @staticmethod
    @CoreUtils.undoable
    def detach_components(
        components=None,
        duplicate: bool = True,
        separate: bool = True,
        offset: bool = False,
        keep_faces_together: bool = True,
        center_pivot: bool = True,
    ) -> Optional[List]:
        """Detach mesh components (vertices or faces) from their parent mesh.

        For vertices: Splits the vertex, disconnecting faces that share it.
        For faces: Extracts faces using polyChipOff, optionally duplicating and separating.
        For other components: Falls back to Maya's DetachComponent command.

        A component list spanning several objects is handled — ``polyChipOff`` and
        ``polySeparate`` both refuse multi-object input, so the work is grouped and run
        object-by-object. On the ``separate`` path each source's newly detached piece(s)
        are left selected.

        Parameters:
            components: The components to detach (may span multiple objects). If None,
                uses current selection.
            duplicate (bool): For faces, duplicate them leaving the original mesh unchanged.
            separate (bool): For faces, separate the detached faces into individual objects.
            offset (bool): For faces, offset/translate the extracted faces from their
                original position. If False (default), faces maintain their original shape.
            keep_faces_together (bool): If True (default), detached faces remain connected.
                If False, each face is detached individually.
            center_pivot (bool): If True (default), give each resulting object its own
                centered pivot after separating (split geo / multiple objects are centered
                separately). Only applies on the ``separate`` path.

        Returns:
            Optional[List]: The resulting objects after separation, or the polyChipOff node
                for faces, or None for vertices/other component types.

        Example:
            >>> # Detach selected faces as duplicates into separate objects
            >>> EditUtils.detach_components(duplicate=True, separate=True)
            >>> # Extract faces destructively without separating
            >>> EditUtils.detach_components(cmds.ls(sl=1), duplicate=False, separate=False)
        """
        if components is None:
            components = cmds.ls(sl=True)

        if not components:
            cmds.warning("Nothing selected. Operation requires a component selection.")
            return None

        # Branch on the actual component types given, not the UI selection mask:
        # cmds.selectType(q=True, ...) returns None in mayapy standalone (no UI),
        # which silently routed every headless call to the generic DetachComponent
        # branch. filterExpand masks: 31=vertex, 34=facet.
        vertex_mode = bool(cmds.filterExpand(components, selectionMask=31))
        face_mode = bool(cmds.filterExpand(components, selectionMask=34))
        if not (vertex_mode or face_mode):
            vertex_mode = bool(cmds.selectType(q=True, vertex=True))
            face_mode = bool(cmds.selectType(q=True, facet=True))

        if vertex_mode:
            # Act on the components given, not the selection: the old mel.eval
            # ("polySplitVertex") read cmds.ls(sl=True), silently ignoring an explicit
            # argument (and splitting whatever the user happened to have selected).
            vertices = cmds.filterExpand(components, selectionMask=31)
            if (
                not vertices
            ):  # reached via the selectType fallback on a non-vertex input
                cmds.warning("Operation requires a vertex selection.")
                return None
            cmds.polySplitVertex(vertices)
            return None

        elif face_mode:
            # Restrict to the face components (the input may carry a mixed selection).
            faces = cmds.filterExpand(components, selectionMask=34)
            if not faces:  # reached via the selectType fallback on a non-face input
                cmds.warning("Operation requires a face selection.")
                return None

            # polyChipOff refuses a component list that spans more than one object
            # ("Doesn't work with multiple objects selected"), so chip off object-by-object
            # — the same per-object grouping UvUtils.cut_uv_edges needs for polyMapCut.
            # Group per PARENT rather than per component-name prefix: the same mesh can be
            # addressed through its transform or its shape ("pCube1.f[0]" / "pCubeShape1.f[1]"),
            # and ls(objectsOnly) resolves both spellings to the one shape.
            grouped = {}
            for node, obj_faces in Components.map_components_to_objects(faces).items():
                parent = (cmds.ls(obj_faces[0], objectsOnly=True, long=True) or [node])[
                    0
                ]
                grouped.setdefault(parent, []).extend(obj_faces)

            extract = []
            # {parent object: face count the leftover BODY will carry}, measured before
            # polyChipOff modifies the mesh — how the extraction is told apart below.
            expected_body = {}
            for parent, obj_faces in grouped.items():
                face_count = cmds.polyEvaluate(parent, face=True)
                chipped = len(cmds.ls(obj_faces, flatten=True) or [])
                expected_body[parent] = (
                    face_count if duplicate else face_count - chipped
                )
                extract.extend(
                    cmds.polyChipOff(
                        obj_faces,
                        ch=True,
                        keepFacesTogether=keep_faces_together,
                        dup=duplicate,
                        off=offset,
                    )
                    or []
                )

            if separate:
                # polySeparate must be called on transform/mesh objects, not components,
                # and per source object so each one's extracted piece(s) can be identified
                # (its return also includes the construction node — keep only the DAG
                # transforms so downstream pivot/selection ops get valid objects).
                result_objects, new_pieces = [], []
                for obj, body_faces in expected_body.items():
                    try:
                        split_objects = cmds.polySeparate(obj) or []
                    except (
                        RuntimeError
                    ) as e:  # e.g. every face chipped off -> one shell
                        cmds.warning(f"Could not separate '{obj}': {e}")
                        continue
                    pieces = cmds.ls(split_objects, type="transform") or []
                    result_objects.extend(pieces)
                    # The extraction is every piece except the leftover body, identified by
                    # face count — polySeparate's output ORDER is not stable (the extraction
                    # comes first when chipped in place, last when duplicated; verified in
                    # Maya 2025). When the count can't single out a body — exactly half the
                    # faces chipped, or the source already had loose shells — don't guess:
                    # keep every piece.
                    bodies = [
                        p
                        for p in pieces
                        if cmds.polyEvaluate(p, face=True) == body_faces
                    ]
                    new_pieces.extend(
                        pieces
                        if len(bodies) != 1
                        else [p for p in pieces if p != bodies[0]]
                    )
                if result_objects:
                    if center_pivot:
                        # polySeparate leaves the SOURCE transform's pivot on EVERY piece
                        # (verified: the extracted shell floats ~off its own bbox center),
                        # so center each resulting piece separately — split geo / multiple
                        # objects each get their own pivot instead of the source's corner one.
                        for obj in result_objects:
                            XformUtils._center_if_still(obj)
                    # Select each source's newly detached piece(s).
                    cmds.select(new_pieces or result_objects)
                return result_objects

            return extract

        else:
            mel.eval("DetachComponent")
            return None

    #: The keywords each Decimate algorithm honors -- ``"reduce"``
    #: (:meth:`decimate`) and ``"planar"`` (:meth:`dissolve_coplanar`): what a
    #: panel offers per algorithm. Twin of blendertk's ``DECIMATE_OPTIONS``.
    #: Maya's planar dissolve always keeps open borders and dissolves across
    #: hard edges and UV borders alike.
    DECIMATE_OPTIONS = {
        "reduce": (
            "target",
            "deviation",
            "preserve_borders",
            "preserve_hard_edges",
            "preserve_uv_borders",
            "preserve_quads",
            "symmetry",
        ),
        "planar": ("angle_tolerance",),
    }

    @staticmethod
    @CoreUtils.selected
    @CoreUtils.undoable
    def quadrangulate(objects=None) -> List[str]:
        """Quadrangulate the meshes or faces of *objects* (None: the selection):
        Maya's Quadrangulate (``performPolyQuadrangulate``), with the settings its
        option box last applied. Twin of blendertk's ``EditUtils.quadrangulate``.
        One undo step.

        Returns:
            (list): The mesh transforms; ``[]`` (nothing runs) with no mesh.
        """
        return _EditUtilsInternal._mesh_command(objects, "performPolyQuadrangulate 0")

    @staticmethod
    @CoreUtils.selected
    @CoreUtils.undoable
    def triangulate(objects=None) -> List[str]:
        """Triangulate the meshes or faces of *objects* (None: the selection)
        (``polyTriangulate``). Twin of blendertk's ``EditUtils.triangulate``.
        One undo step.

        Returns:
            (list): The mesh transforms; ``[]`` (nothing runs) with no mesh.
        """
        return _EditUtilsInternal._mesh_command(objects, "polyTriangulate")

    @staticmethod
    @CoreUtils.selected
    @CoreUtils.undoable
    def subdivide_mesh(objects=None) -> List[str]:
        """Add Divisions to the meshes or faces of *objects* (None: the selection):
        Maya's Add Divisions (``SubdividePolygon``), with the settings its option
        box last applied. Twin of blendertk's ``EditUtils.subdivide_mesh`` (one
        cut by default there). One undo step.

        Returns:
            (list): The mesh transforms; ``[]`` (nothing runs) with no mesh.
        """
        # performPolySubdivide errors on a selected transform (its MEL IF test)
        # and changes nothing, so a whole mesh goes as its faces.
        return _EditUtilsInternal._mesh_command(
            objects, "SubdividePolygon", whole_as_faces=True
        )

    @staticmethod
    @CoreUtils.selected
    @CoreUtils.undoable
    def apply_subdivision(objects=None) -> List[str]:
        """Convert the smooth mesh preview of the meshes in *objects* (None: the
        selection) into polygons: Maya's ``performSmoothMeshPreviewToPolygon`` (a
        ``polySmooth`` at each mesh's preview level, the preview switched off).
        Twin of blendertk's ``EditUtils.apply_subdivision`` (it applies the
        Subdivision Surface modifier). One undo step; the selection is kept.

        Returns:
            (list): The mesh transforms converted; ``[]`` when none shows a
                smooth preview.
        """
        meshes = (
            cmds.filterExpand(
                CoreUtils.as_strings(objects),
                expand=True,
                fullPath=True,
                selectionMask=12,
            )
            or []
        )
        previewed = [m for m in meshes if cmds.getAttr(f"{m}.displaySmoothMesh")]
        if not previewed:
            return []
        with CoreUtils.preserved_selection():
            cmds.select(previewed, replace=True)
            mel.eval("performSmoothMeshPreviewToPolygon")
        # filterExpand names the shapes; the contract is their transforms.
        return [
            (cmds.listRelatives(m, parent=True, fullPath=True) or [m])[0]
            for m in previewed
        ]

    @staticmethod
    @CoreUtils.undoable
    @ptk.Deprecation.parameter(
        "percentage",
        new="target",
        transform=lambda removed: 100.0 - max(0.0, min(99.0, float(removed))),
        remove_in="0.42.0",
        since="2026-12-13",
        reason="A target states what is kept, as a LOD level's does: 100 less the percent removed.",
    )
    def decimate(
        objects=None,
        *,
        target: Optional[float] = 50.0,
        unit: str = "percent",
        deviation: Optional[float] = None,
        preserve_borders: bool = True,
        preserve_hard_edges: bool = True,
        preserve_uv_borders: bool = True,
        preserve_quads: bool = True,
        symmetry: Optional[str] = None,
        symmetry_tolerance: float = 0.01,
        delete_history: bool = True,
        note: Optional[Callable[[str], Any]] = None,
    ) -> List[str]:
        """Reduce meshes to a target, held to a max deviation from their
        shape: the one Reduce procedure (the Subdivision panel's Reduce and
        Decimate, each LOD level ``LodUtils`` makes, the Curtain generator).

        Stated as every reduction here is (``ptk.MeshReduction``): how
        light (*target*) and how true (*deviation*). A mesh whose target
        would stray past the deviation is reduced to the lightest count that
        holds instead; with no target, to the lightest within the deviation.
        Each mesh that came out other than as asked is said in one sentence.

        Two reducers, by what is kept. With *preserve_quads* or *symmetry*,
        or for a face region, Maya's own (``polyReduce`` version 1). Else
        the mesh is reduced as triangles by the reducer that holds a shape
        closest, the one LOD levels are made with.

        Accepts whole meshes and/or components: handed faces, only those
        faces are reduced, by a percent of themselves (the rest of the mesh,
        including the region's border, is held fixed); verts / edges / UVs
        reduce the faces they touch. A triangle count and a max deviation
        are asked of whole meshes. One undo step; the selection is kept.
        Twin of blendertk's.

        Parameters:
            objects: Mesh transforms and/or poly components (uses the selection
                when ``None``).
            target: What is kept, in *unit*: a percent of each mesh's
                triangles (100: left as it is) or a triangle count. ``None``:
                the lightest that stays within *deviation*.
            unit: ``"percent"`` or ``"triangles"``
                (``ptk.MeshReduction.TARGET_UNITS``).
            deviation: The max deviation held to: how far the reduced
                surface may stray from the mesh's, as a percent of the
                mesh's size (``Components.get_surface_deviation``).
                ``None``: not held, and not measured.
            preserve_borders: Hold open mesh + face-group borders fixed.
            preserve_hard_edges: Hold hard and crease edges, and keep them
                hard: an edge that runs along a hard one of the mesh as it
                was is marked, and no other is.
            preserve_uv_borders: Hold UV (map) borders and, where Maya's own
                reducer is used, those between vertex colors.
            preserve_quads: Keep quads (Maya's reducer). Off: triangles,
                closest to the shape.
            symmetry: The object axis the reduction is held symmetric
                about (``ptk.MeshReduction.SYMMETRY_AXES``): ``"x"``
                mirrors across the plane through the object's origin that
                its Y and Z axes span. ``None``: not held. Quads are kept
                less strictly with one: Maya's quad mode ignores a
                symmetry, so they are kept just under it. ``True`` (the
                former switch) is ``"x"``, with a deprecation notice.
            symmetry_tolerance: How far from its exact mirror a vertex may
                lie and still count as its twin.
            delete_history: Delete construction history afterward. Off, or on
                a referenced mesh, whose history cannot be deleted, the
                reduction can still be changed, and the mesh is as the reducer
                leaves it: a triangle on edge is not mended, vertex colors and
                locked normals are some of them those of a vertex it took
                away, and without quads most hard edges are soft, which is
                said. On, each corner and each edge has those of its place.
            note: Where each sentence goes; the log when ``None``.

        Returns:
            The mesh transforms (owners, for components), reduced or not.

        Raises:
            ValueError: Before anything changes, saying what was asked
                wrong: no target and no deviation, either out of range, a
                symmetry that is no object axis, or a count or a deviation
                asked of a face region.
        """
        targets = _EditUtilsInternal._mesh_targets(objects, "f")
        objects = list(targets)
        if not objects:
            return []
        limit = ptk.MeshReduction.check_limit(deviation)
        symmetry = ptk.MeshReduction.check_symmetry(_EditUtilsInternal._former_symmetry(symmetry))
        whole = target is not None and unit == "percent" and isinstance(target, (int, float)) and target >= 100.0
        if target is None and limit is None:
            raise ValueError("State a target or a max deviation; none given.")
        if target is not None and not whole:
            ptk.MeshReduction.check_target(target, unit)
        else:
            ptk.MeshReduction.check_unit(unit)
        if any(faces for faces in targets.values()) and (target is None or unit != "percent" or limit is not None):
            raise ValueError(
                "Selected faces are reduced by a percent of themselves: "
                "a triangle count or a max deviation is asked of a whole mesh."
            )
        if whole:  # all of it kept: nothing to remove
            return objects
        say = note or logger.warning
        keep = {
            "borders": preserve_borders,
            "hard_edges": preserve_hard_edges,
            "uv_borders": preserve_uv_borders,
            "quads": preserve_quads,
        }
        history = not delete_history
        as_triangles = not (preserve_quads or symmetry)

        def reduce_to(mesh: str, count: int) -> str:
            if as_triangles:
                _EditUtilsInternal._reduce_triangles(mesh, count, keep, history)
            else:
                _EditUtilsInternal._reduce_quads(
                    mesh, keep, history, symmetry, symmetry_tolerance, triangleCount=int(count)
                )
            return mesh

        def triangles_of(mesh: str) -> Optional[int]:
            count = cmds.polyEvaluate(mesh, triangle=True)
            return count if isinstance(count, int) else None

        # Maya's own reducer holds every hard edge; the other loses the marks of most.
        lined = [obj for obj, faces in targets.items() if as_triangles and preserve_hard_edges and not faces]
        stays = {}
        for obj in objects:
            for shape in _EditUtilsInternal._mesh_shapes(obj):
                if why := _EditUtilsInternal._history_stays(shape, history):
                    lines = (Components._read_corners(shape)[0], Components._hard_edges(shape)) if obj in lined else (None, None)
                    stays[shape] = why, triangles_of(shape), lines
        looks = _EditUtilsInternal._hold_look(objects, but=stays, lined=lined)
        with CoreUtils.preserved_selection():
            # polyReduce rejects multi-object selections ("Doesn't work with multiple
            # objects selected"), so reduce each mesh independently.
            whole_meshes = []
            for obj, faces in targets.items():
                if faces:
                    _EditUtilsInternal._reduce_quads(
                        faces, keep, history, symmetry, symmetry_tolerance, percentage=100.0 - float(target)
                    )
                else:
                    whole_meshes += [(obj, shape) for shape in _EditUtilsInternal._mesh_shapes(obj)]
            for obj, shape in whole_meshes:
                total = triangles_of(shape) or 0
                count = ptk.MeshReduction.count(total, target, unit) if target is not None else None
                name = obj.rsplit("|", 1)[-1]
                stands = None
                if as_triangles or limit is not None:
                    stands = Components.get_shape_check(_EditUtilsInternal._alone(shape))
                if limit is None:  # made in place: nothing to measure, nothing to discard
                    fit = ptk.MeshReduction.reduce(
                        name,
                        total,
                        make=lambda asked, shape=shape: reduce_to(shape, asked),
                        measure=lambda _made, shape=shape: (triangles_of(shape), None),
                        discard=lambda _made: None,
                        count=count,
                        note=say,
                    )
                    if fit.made is not None and shape not in stays:
                        _EditUtilsInternal._mend_reduced(shape, stands)
                    continue
                # Held: trials on copies, measured against the mesh as it
                # stands; the count that holds is then made in place.
                asked: Dict[str, int] = {}

                def make(count: int, shape=shape) -> str:
                    trial = reduce_to(_EditUtilsInternal._reduce_trial(shape), count)
                    asked[trial] = count
                    return trial

                def measure(trial: str, stands=stands):
                    strays = Components.get_surface_deviation(trial, stands, limit=limit)
                    return triangles_of(trial), strays

                trials: List[str] = []
                try:
                    fit = ptk.MeshReduction.reduce(
                        name,
                        total,
                        make=lambda count: trials.append(make(count)) or trials[-1],
                        measure=measure,
                        discard=cmds.delete,
                        count=count,
                        limit=limit,
                        note=say,
                    )
                finally:  # the one that held, and any a failure left standing
                    stranded = [trial for trial in trials if cmds.objExists(trial)]
                    if stranded:
                        cmds.delete(stranded)
                if fit.made is not None:
                    reduce_to(shape, asked[fit.made])
                    if as_triangles and shape not in stays:
                        _EditUtilsInternal._mend_reduced(shape, stands, limit)
        if delete_history:
            NodeUtils.delete_history(objects)
        _EditUtilsInternal._put_look(looks)
        for shape, (why, before, lines) in stays.items():
            left = _EditUtilsInternal._look_left(shape, *lines) if triangles_of(shape) != before else ""
            if left:
                name = CoreUtils.leaf_name(cmds.listRelatives(shape, parent=True, fullPath=True)[0])
                say(f"{name}: its {left} are as Maya's reducer left them, some off: {why}.")
        return objects

    @staticmethod
    @CoreUtils.undoable(name="Straighten Topology")
    def straighten_topology(
        objects=None, turn: str = "auto", circularize: float = 0.0, spacing: float = 0.0
    ):
        """Run a mesh's edge lines straight, keeping its shape, bends and outline
        (``ptk.QuadFlow``). One undo step. Twin of blendertk's.

        A tube (a pipe, a hose, a sleeve) has each edge loop turned square to its path and
        the twist taken out, which also gives a pinched bend its width back. A panel's inside
        vertices slide along its surface until its rows and columns run straight, and so does
        any other vertex four edges meet at. Quads cut into triangles are read as quads. No
        component is made or removed: UVs, materials and hard edges stay on theirs, and a
        locked normal turns with its face. A mesh under a skin or another deformer is worked on
        as it stands without it, so it bends straight in every pose; a blend shape's targets
        move with it, vertex by vertex.

        Parameters:
            objects: Mesh transforms and/or poly components (the selection when ``None``).
                Faces are worked on as a region whose border with other faces stays; of
                vertices or edges, only those given move.
            turn: Which end of a tube turns to let its twist out: ``"auto"`` (the one fewer
                loops are in line with), ``"other"``, ``"both"`` (each by half) or
                ``"neither"`` (the twist is spread along it). An end joined to other faces
                always stays.
            circularize: Make a true circle of each tube loop within this share of its radius
                of one (0.1: a tenth). 0: every loop keeps its shape.
            spacing: How far to slide a tube's loops along its path to an even spacing, closer
                together where it bends (1: all the way). 0: every loop keeps its place.

        Returns:
            (dict/list): ``{transform: ptk.StraightenResult}``, in world space (one result for
                instances of a mesh); ``[]`` with nothing to act on.

        Raises:
            ValueError: *turn* is no such choice, or no edge line runs through what is given.
        """
        names = CoreUtils.as_strings(objects) or cmds.ls(selection=True) or []
        faces = cmds.filterExpand(names, sm=34, expand=False) or [] if names else []
        # Asked of each: the faces come back by their shortest names, whatever they were given by.
        others = [n for n in names if not cmds.filterExpand(n, sm=34, expand=False)] if faces else names
        regions = _EditUtilsInternal._mesh_targets(faces, "f") if faces else {}
        targets = _EditUtilsInternal._mesh_targets(others, "vtx") if others else {}
        shapes = {}  # instances share one mesh, which is worked on once: as the first one stands
        for obj in [*targets, *(o for o in regions if o not in targets)]:
            fn = CoreUtils.get_mfn_mesh(obj)
            shapes.setdefault(om.MObjectHandle(fn.object()).hashCode(), (fn, []))[1].append(obj)
        results = {}
        for fn, owners in shapes.values():
            picked = [(targets if o in targets else regions)[o] for o in owners]
            scope = {}
            if all(picked):
                kind = "vertices" if any(o in targets for o in owners) else "region"
                scope[kind] = Components.get_component_index([c for part in picked for c in part])
            fn = _EditUtilsInternal._undeformed(fn)
            counts, ids = fn.getVertices()
            ends = np.cumsum(counts)
            flow = ptk.QuadFlow(
                np.array(fn.getPoints(om.MSpace.kWorld))[:, :3],
                [f.tolist() for f in np.split(np.array(ids), ends[:-1])],
                **scope,
            )
            result = flow.straighten(turn, circularize, spacing)
            results.update(dict.fromkeys(owners, result))
            if result.moved:
                _EditUtilsInternal._place_points(fn, flow.points, result, flow.faces)
        ptk.StraightenResult.check_read(results.values())
        return results or []

    @staticmethod
    @CoreUtils.undoable
    def dissolve_coplanar(
        objects=None,
        angle_tolerance: float = 1.0,
        delete_history: bool = True,
    ) -> List[str]:
        """Planar decimation (limited dissolve) — merge faces across near-coplanar edges.

        Removes every *interior* edge whose two adjacent faces are within
        ``angle_tolerance`` degrees of coplanar (merging them into larger
        n-gons), leaving feature edges — creases, corners, silhouette, open
        borders — untouched. At a small tolerance this is **lossless** on
        hard-surface meshes: it strips the interior tessellation of flat regions
        without moving any point that defines the shape. Curved/organic surfaces
        have no coplanar interior edges, so it does little there — use
        :meth:`decimate` (quadric error metric) for those.

        Unlike :meth:`decimate` (a percentage/error-budget QEM reduce that
        triangulates), this is angle-driven and keeps clean n-gons/quads.

        Note: dissolving an edge merges the UVs of its two faces, so prefer a
        small tolerance on UV'd meshes.

        Accepts whole meshes and/or components: handed edges, only those edges
        are candidates; faces / verts / UVs dissolve the edges fully INSIDE
        them (a face region collapses within itself and keeps its outline).
        Both forms mix freely in one call.

        Parameters:
            objects: Mesh transforms and/or poly components (uses the selection
                when ``None``).
            angle_tolerance: Max dihedral angle (degrees) treated as coplanar.
            delete_history: Delete construction history afterward.

        Returns:
            The processed mesh transforms (owners, for components).
        """
        targets = _EditUtilsInternal._mesh_targets(objects, "e", internal=True)
        objects = list(targets)
        if not objects:
            return []
        tol = math.radians(max(0.0, float(angle_tolerance)))
        for obj, edges in targets.items():
            # Component-scoped: only the given edges are candidates.
            allowed = (
                None
                if edges is None
                else set(Components.get_component_index(list(edges)) or [])
            )
            if allowed is not None and not allowed:
                continue  # e.g. faces with no interior edges — nothing to dissolve
            shapes = (
                cmds.listRelatives(
                    obj, shapes=True, type="mesh", noIntermediate=True, fullPath=True
                )
                or []
            )
            if not shapes:
                continue
            sel = om.MSelectionList()
            sel.add(shapes[0])
            dag = sel.getDagPath(0)
            mesh = om.MFnMesh(dag)
            edge_it = om.MItMeshEdge(dag)
            flat_edges = []
            while not edge_it.isDone():
                # Interior edges only — boundary edges are the silhouette.
                if (allowed is None or edge_it.index() in allowed) and (
                    not edge_it.onBoundary()
                ):
                    faces = edge_it.getConnectedFaces()
                    if len(faces) == 2:
                        # Object space: coplanarity is intrinsic to the mesh, so
                        # the result shouldn't depend on the object's transform.
                        n0 = mesh.getPolygonNormal(faces[0], om.MSpace.kObject)
                        n1 = mesh.getPolygonNormal(faces[1], om.MSpace.kObject)
                        if n0.angle(n1) <= tol:
                            flat_edges.append(edge_it.index())
                edge_it.next()
            if flat_edges:
                cmds.polyDelEdge(
                    [f"{obj}.e[{i}]" for i in flat_edges],
                    cleanVertices=True,
                    constructionHistory=not delete_history,
                )
                if delete_history:
                    NodeUtils.delete_history(obj)
        return objects

    @staticmethod
    @Units.internally("pivot")
    def get_all_faces_on_axis(obj, axis="x", pivot="center", axis_frame=None):
        """Get all faces on the specified axis of an object.

        Parameters:
            obj (str/obj): The name of the geometry.
            axis (str): The axis, e.g. 'x', '-x', 'y', '-y', 'z', '-z'.
            pivot (str or tuple): Defines the face selection pivot:
                - `"center"` (default) → Bounding box center.
                - `"xmin"`, `"xmax"`, `"ymin"`, `"ymax"`, `"zmin"`, `"zmax"` → Bounding box min/max.
                - `"object"` → Uses the object's pivot. (object-space frame)
                - `"original"` → Same, but in the object's PRE-FREEZE frame,
                  read from its stored bake history. A frozen object's local
                  axes are the world axes, so `"object"` silently degrades to
                  `"world"` on one; this recovers the authored frame. Falls
                  back to `"object"` when the node carries no bake history.
                - `"manip"` → Uses the manipulator pivot. (object-space frame)
                - `"baked"` → Uses the baked rotate pivot. (object-space frame)
                - `"world"` → Uses world origin (0,0,0).
                - A tuple `(x, y, z)` → World-space pivot, read in the object's
                  frame (object axes were the active frame upstream — a tuple only
                  ever reaches here from an object-space cut).
            axis_frame (str): Which axes the faces are compared along. ``None`` /
                ``"auto"`` (default) derives it from the pivot as described above;
                ``"world"`` forces world axes; ``"object"`` / ``"original"`` /
                ``"manip"`` / ``"baked"`` force that frame whatever the pivot is —
                which is how ``cut_along_axis`` keeps its cutting frame across the
                handoff, where the pivot has become a bare world tuple.

        Returns:
            list: A list of faces on the specified axis.
        """
        obj_list = cmds.ls(CoreUtils.as_strings(obj), type="transform")
        if not obj_list:
            raise ValueError(f"No transform node found with the name: {obj}")
        obj = obj_list[0]

        axis = XformUtils.convert_axis(axis)
        axis_index = {"x": 0, "y": 1, "z": 2, "-x": 0, "-y": 1, "-z": 2}[axis]

        # Pivot type controls the cutting frame. Object-y pivots and tuples
        # carried over from object-space cuts evaluate in the object frame;
        # everything else (world, center, bbox keys) stays in world space.
        is_tuple_pivot = isinstance(pivot, (tuple, list)) and len(pivot) == 3
        frame = _EditUtilsInternal._resolve_axis_frame(
            pivot, axis_frame, tuple_is_object=True
        )
        use_object_space = frame is not None

        if use_object_space:
            obj_matrix = _EditUtilsInternal._axis_frame_matrix(obj, frame)
            if is_tuple_pivot:
                world_pt = [float(v) for v in pivot]
            else:
                world_pt = list(XformUtils.get_operation_axis_pos(obj, pivot))
            local_pt = om.MPoint(*world_pt) * obj_matrix.inverse()
            pivot_value = float(local_pt[axis_index])
            face_world_space = False
        else:
            pivot_value = XformUtils.get_operation_axis_pos(obj, pivot, axis_index)
            face_world_space = True

        if axis.startswith("-"):

            def compare(v):
                return v <= pivot_value + 1e-5

            bbox_keys = ["xmax", "ymax", "zmax"]
        else:

            def compare(v):
                return v >= pivot_value - 1e-5

            bbox_keys = ["xmin", "ymin", "zmin"]

        bbox_value = bbox_keys[axis_index]
        want_max = bbox_value.endswith("max")
        # The pre-freeze frame is neither world nor the node's current local
        # space, so each face's extent has to be folded into it by hand.
        in_original_frame = frame == "original"

        def face_extent(face):
            if in_original_frame:
                extent = _EditUtilsInternal._extent_in_frame(face, obj_matrix)
                if extent is not None:
                    return extent[1][axis_index] if want_max else extent[0][axis_index]
                # No queryable points (non-mesh surface) — fall back rather
                # than silently dropping the face from the selection.
            return XformUtils.get_bounding_box(
                face, value=bbox_value, world_space=face_world_space
            )

        relevant_faces = []
        for shape in NodeUtils.get_shapes(obj):
            if cmds.nodeType(shape) in NodeUtils.SURFACE_TYPES:
                faces = cmds.ls(f"{shape}.f[*]", fl=True) or []
                if faces and cmds.nodeType(shape) == "mesh":
                    extents = _EditUtilsInternal._face_extents(
                        shape, axis_index, obj_matrix if use_object_space else None
                    )
                    hits = np.flatnonzero(compare(extents[1 if want_max else 0]))
                    relevant_faces.extend(faces[i] for i in hits)
                    continue
                for face in faces:
                    if compare(face_extent(face)):
                        relevant_faces.append(face)

        return relevant_faces

    @staticmethod
    def _compose_cut_rotation(axis, world_matrix=None):
        """Compose the polyCut ``ro`` (euler degrees, XYZ order) for the given axis.

        The base rotation orients the default cut plane (normal = +Z) so that its
        normal aligns with ``axis``. When ``world_matrix`` is supplied, the
        object's world rotation is composed *after* the base rotation so the cut
        plane follows object-local axes.

        Parameters:
            axis (str): One of 'x', '-x', 'y', '-y', 'z', '-z'.
            world_matrix (om.MMatrix, optional): The object's world matrix. When
                ``None`` the rotation is for world-aligned cutting.

        Returns:
            list[float]: Euler angles in degrees (XYZ order).
        """
        base_rotations = {
            "x": (0.0, 90.0, 0.0),
            "-x": (0.0, -90.0, 0.0),
            "y": (-90.0, 0.0, 0.0),
            "-y": (90.0, 0.0, 0.0),
            "z": (0.0, 0.0, 0.0),
            "-z": (0.0, 0.0, 180.0),
        }
        base = base_rotations.get(axis, (0.0, 0.0, 0.0))

        if world_matrix is None:
            return list(base)

        base_eul = om.MEulerRotation(
            math.radians(base[0]), math.radians(base[1]), math.radians(base[2])
        )
        obj_eul = om.MTransformationMatrix(world_matrix).rotation()
        # Apply base first, then object rotation. With row-vector convention:
        # point * base * obj == (point * base) * obj.
        combined_mat = base_eul.asMatrix() * obj_eul.asMatrix()
        combined = om.MTransformationMatrix(combined_mat).rotation()
        return [
            math.degrees(combined.x),
            math.degrees(combined.y),
            math.degrees(combined.z),
        ]

    @staticmethod
    def _cut_offsets(
        amount, span, distribution="linear", weight_bias=0.5, weight_curve=2.0
    ):
        """Signed axis offsets (from the pivot) for ``amount`` cuts across ``span``.

        Each cut lands at ``(f - 0.5) * span`` where ``f`` is a progression
        curve (see :class:`pythontk.ProgressionCurves`) evaluated on a
        *symmetric* parameter ``t`` in ``[0, 1]``. Because ``t`` is centered at
        ``0.5``, ``"linear"`` yields evenly spaced offsets symmetric about the
        pivot (the historical even-fill); non-linear modes warp interior density
        toward one end while endpoints stay at ``±span/2``.

        Parameters:
            amount (int): Number of cuts.
            span (float): Distance between the first and last cut.
            distribution (str): Progression curve name.
            weight_bias (float): Bias for the ``"weighted"`` curve (0..1).
            weight_curve (float): Curve strength for non-linear curves.

        Returns:
            list[float]: One signed offset per cut, in index order.
        """
        return ptk.ProgressionCurves.centered_offsets(
            amount, span, distribution, weight_bias, weight_curve
        )

    @classmethod
    @CoreUtils.undoable
    @Units.internally("pivot", "offset", "spacing")
    def cut_along_axis(
        cls,
        objects,
        axis="x",
        pivot="center",
        amount=1,
        offset=0,
        spacing=0.0,
        distribution="linear",
        weight_bias=0.5,
        weight_curve=2.0,
        invert=False,
        ortho=False,
        delete=False,
        mirror=False,
        axis_frame=None,
        children=None,
    ):
        """Cut objects along the specified axis.

        The pivot type chooses the cutting frame:
            - ``"object"`` / ``"manip"`` / ``"baked"`` → cuts follow the object's
              local axes (so rotated objects are cut along their own X/Y/Z).
            - ``"original"`` → cuts follow the object's PRE-FREEZE local axes,
              read from its stored bake history (a frozen object's live local
              axes are the world's). Falls back to ``"object"`` when unstamped.
            - ``"world"`` / ``"center"`` / ``"xmin"`` / etc. → cuts use world axes.
            - tuple ``(x, y, z)`` → world-space pivot, world axes.

        Cut placement:
            The ``amount`` cuts are distributed across a span centered on the
            pivot. ``spacing`` sets that span (``0`` = legacy even-fill of the
            axis length); ``distribution`` warps where cuts land within it,
            reusing the same progression curves as ``DuplicateLinear`` — see
            :class:`pythontk.ProgressionCurves`. ``"linear"`` keeps cuts evenly
            spaced and centered (the historical behavior); other modes bias
            density toward one end. ``weight_bias`` (``"weighted"`` only) and
            ``weight_curve`` (non-linear modes) tune the curve.

        Parameters:
            objects (str/obj/list): The object(s) to cut.
            axis (str): The axis to cut along ('x', '-x', 'y', '-y', 'z', '-z').
            amount (int): Number of cuts.
            pivot (str or tuple): See above.
            offset (float): Offset along the axis from the pivot.
            spacing (float): Distance between adjacent cuts. ``0`` (default)
                auto-fills the axis length as before; ``>0`` fixes the span to
                ``spacing * (amount - 1)`` (the exact per-cut gap for the
                ``"linear"`` distribution).
            distribution (str): Progression curve name distributing the cuts
                across the span (``"linear"``, ``"ease_in"``, ``"ease_out"``,
                ``"weighted"``, …). See :class:`pythontk.ProgressionCurves`.
            weight_bias (float): Bias for the ``"weighted"`` distribution (0..1).
            weight_curve (float): Curve strength for non-linear distributions.
            invert (bool): Invert the axis direction.
            ortho (bool): Use the orthogonal axis.
            delete (bool): Delete faces on the +axis half after cutting.
            mirror (bool): When delete=True, mirror the surviving half across the cut.
                Any other cut skips a group.
            children (bool): When delete=True and mirror=True (one cut, world axes), what is made
                symmetric with an object: ``True`` all the meshes under it, across the one
                plane of the whole; ``False`` nothing, a group being skipped; ``None``
                (default) all in a group, nothing under a mesh.
            axis_frame (str): Which axes to cut along. ``None`` / ``"auto"``
                (default) derives the frame from the pivot as described above;
                ``"world"`` forces world axes; ``"object"`` / ``"original"`` /
                ``"manip"`` / ``"baked"`` force that frame whatever the pivot is.
                Whatever it resolves to is passed on to the ``delete`` / ``mirror``
                follow-up, so the surviving half is mirrored about the plane that
                was actually cut.
        """
        axis = XformUtils.convert_axis(axis, invert=invert, ortho=ortho)
        axis_index = {"x": 0, "y": 1, "z": 2, "-x": 0, "-y": 1, "-z": 2}[axis]
        sign = -1 if axis.startswith("-") else 1

        # ``axis_frame`` names the cutting frame outright; left unset it is
        # derived from the pivot type. Resolved ONCE here so the cut, the face
        # deletion and the mirror all operate in the same frame -- the deletion
        # is handed a world tuple pivot (it carries the exact cut position), and
        # a tuple cannot say which frame produced it.
        frame = cls._resolve_axis_frame(pivot, axis_frame)
        use_object_space = frame is not None

        nodes = cmds.ls(CoreUtils.as_strings(objects), type="transform", flatten=True, long=True)
        symmetric = delete and mirror and amount <= 1 and not use_object_space
        if children and symmetric:  # one under another is part of that one's whole
            over = tuple(f"{node}|" for node in nodes)
            nodes = [node for node in dict.fromkeys(nodes) if not node.startswith(over)]
        for node in nodes:
            is_group = NodeUtils.is_group(node)
            if is_group or (children and symmetric and len(cls._meshes_in(node, under=True)) > 1):
                if symmetric and children is not False:
                    value = XformUtils.get_operation_axis_pos(node, pivot, axis_index)
                    cls._symmetrize_group(node, axis, value + offset * sign)
                else:
                    cmds.warning(
                        f"Skipping cut_along_axis: {CoreUtils.short_name(node)} is a "
                        "group. Select the meshes in it."
                    )
                continue

            # polyCut is polygon-only: handed a nurbs/curve transform it raises
            # "Current selection doesn't match required selection type" from
            # deep inside the loop, killing the whole call. Every other
            # unsupported case here warns and moves on; match that.
            shape = NodeUtils.get_shape(node)
            if not shape or cmds.nodeType(shape) != "mesh":
                cmds.warning(
                    f"Skipping cut_along_axis: {CoreUtils.short_name(node)} is not "
                    "a polygon mesh (polyCut only operates on polygons)."
                )
                continue

            # Before the first cut: the half that goes is this object's alone.
            if delete and mirror:
                NodeUtils.uninstance(node)
            meshes = cls._mesh_shapes(node)

            world_matrix = (
                cls._axis_frame_matrix(node, frame) if use_object_space else None
            )

            bbox = None
            if frame == "original":
                # The pre-freeze frame is neither world nor the node's current
                # local space, so Maya's bbox query can't express it — take the
                # extent from the points folded into the frame instead. Falls
                # through to the ordinary query for anything with no queryable
                # points (a nurbs surface has no .vtx[*]).
                extent = cls._extent_in_frame(f"{node}.vtx[*]", world_matrix)
                if extent is not None:
                    bbox = list(extent[0]) + list(extent[1])
            if bbox is None:
                bbox = XformUtils.get_bounding_box(
                    node,
                    "xmin|ymin|zmin|xmax|ymax|zmax",
                    world_space=not use_object_space,
                )
            if not bbox or len(bbox) < 6:
                cmds.warning(
                    f"Skipping cut_along_axis: Unable to retrieve bounding box for {node}"
                )
                continue

            axis_length = bbox[axis_index + 3] - bbox[axis_index]
            if axis_length == 0:
                cmds.warning(
                    f"Skipping cut: Axis length is zero along {axis} for {node}."
                )
                continue

            # Pivot value in the cutting frame (object-local or world).
            if use_object_space:
                world_pivot = list(XformUtils.get_operation_axis_pos(node, pivot))
                local_pivot = om.MPoint(*world_pivot) * world_matrix.inverse()
                pivot_value = float(local_pivot[axis_index])
            elif isinstance(pivot, (tuple, list)) and len(pivot) == 3:
                pivot_value = float(pivot[axis_index])
            else:
                pivot_value = XformUtils.get_operation_axis_pos(node, pivot, axis_index)

            pivot_value += offset * sign
            rotation = cls._compose_cut_rotation(axis, world_matrix)

            # Span from the first to the last cut. An explicit ``spacing`` fixes
            # it; otherwise fall back to the legacy even-fill (cut_spacing =
            # L/(amount+1), so the span is (amount-1)*cut_spacing).
            if spacing and spacing > 0:
                span = spacing * (amount - 1)
            elif amount > 1:
                span = axis_length * (amount - 1) / (amount + 1)
            else:
                span = 0.0

            offsets = cls._cut_offsets(
                amount, span, distribution, weight_bias, weight_curve
            )

            cut_positions = []
            for off in offsets:
                # bbox min as anchor for non-axis components — any point on the
                # cut plane works since rotation alone defines orientation.
                cut_point = list(bbox[:3])
                cut_point[axis_index] = pivot_value + off
                cut_positions.append(cut_point[axis_index])

                if use_object_space:
                    world_cut_point = list(om.MPoint(*cut_point) * world_matrix)[:3]
                else:
                    world_cut_point = cut_point

                for mesh in meshes:
                    cmds.polyCut(mesh, df=False, pc=world_cut_point, ro=rotation, ch=True)

            if delete:
                # amount==0 adds no cut lines, so fall back to the pivot
                # position (which equals the single amount==1 cut position).
                # Use the extreme cut (max/min), not the last/first, so a
                # non-monotonic distribution still deletes from the outermost
                # cut on the delete side.
                deepest_cut = (
                    pivot_value
                    if not cut_positions
                    else (max(cut_positions) if sign == 1 else min(cut_positions))
                )
                pivot_point = list(bbox[:3])
                pivot_point[axis_index] = deepest_cut

                if use_object_space:
                    world_pivot_point = list(om.MPoint(*pivot_point) * world_matrix)[:3]
                else:
                    world_pivot_point = pivot_point

                cls.delete_along_axis(
                    node,
                    axis,
                    pivot=tuple(world_pivot_point),
                    delete_history=False,
                    mirror=mirror,
                    axis_frame=frame or "world",
                )

    @classmethod
    @CoreUtils.undoable
    @Units.internally("pivot")
    def delete_along_axis(
        cls,
        objects,
        axis="-x",
        pivot="center",
        delete_history=True,
        mirror=False,
        axis_frame=None,
    ):
        """Delete faces along the specified axis and optionally mirror the result.

        Parameters:
            objects (str/obj/list): The object(s) to delete faces from.
            axis (str): The axis to delete along ('x', '-x', 'y', '-y', 'z', '-z'). Default is '-x'.
            pivot (str or tuple): Defines the deletion pivot (passed to get_operation_axis_pos).
            delete_history (bool): If True, delete the construction history of the object(s). Default is True.
            mirror (bool): If True, mirrors the result after deletion using the cut position as the pivot.
            axis_frame (str): Which axes to select faces along, and to mirror
                about. ``None`` / ``"auto"`` (default) derives it from the pivot
                (a tuple reads as the object's frame here — see
                :meth:`get_all_faces_on_axis`); ``"world"`` forces world axes; a
                frame name forces that frame. The SAME frame is used for both
                halves of the operation, so the mirror plane always matches the
                one the faces were selected against.
        """
        axis = XformUtils.convert_axis(axis)
        axis_index = {"x": 0, "y": 1, "z": 2, "-x": 0, "-y": 1, "-z": 2}[axis]
        # One frame for the whole operation: the faces are selected against it
        # and the mirror plane is built from it, so the two cannot disagree.
        frame = cls._resolve_axis_frame(pivot, axis_frame, tuple_is_object=True)

        for node in cmds.ls(
            CoreUtils.as_strings(objects), type="transform", flatten=True, long=True
        ):
            shapes = cls._mesh_shapes(node)
            if not shapes:
                cmds.warning(
                    f"Skipping delete_along_axis: {CoreUtils.short_name(node)} is not a polygon mesh."
                )
                continue

            if mirror:  # before a face goes: an instance keeps both its halves
                NodeUtils.uninstance(node)
            if delete_history:
                NodeUtils.delete_history(node)

            bounding_box = XformUtils.get_bounding_box(
                node, "xmin|ymin|zmin|xmax|ymax|zmax", True
            )
            if not bounding_box or len(bounding_box) < 6:
                cmds.warning(
                    f"Skipping delete_along_axis: Unable to retrieve bounding box for {node}"
                )
                continue

            # Get pivot position from get_operation_axis_pos
            pivot_value = XformUtils.get_operation_axis_pos(node, pivot, axis_index)

            # Updated to use new pivot format
            faces = cls.get_all_faces_on_axis(
                node, axis, pivot, axis_frame=frame or "world"
            )
            if not faces:
                cmds.warning(
                    f"No faces found along {axis} on {node}. Skipping deletion."
                )
                continue

            # Maya empties no mesh by its faces (one stays): a shape that goes whole is deleted.
            hit = Counter(face.partition(".f[")[0] for face in faces)
            whole = {s for s, count in hit.items() if count == cmds.polyEvaluate(s, face=True)}
            if len(whole) == len(cls._mesh_shapes(node)):
                cls._delete_mesh(node)
                continue  # nothing left to mirror
            for shape in whole:  # with the shapes its history keeps
                cmds.delete(shape, constructionHistory=True)
                cls._delete_shape(shape)
            Components._delete_faces([f for f in faces if f.partition(".f[")[0] not in whole])

            if mirror:  # Mirror if enabled
                mirror_axis = axis.lstrip("-")  # Get base axis without negative sign
                mirror_pivot = list(XformUtils.get_operation_axis_pos(node, pivot))
                mirror_pivot[axis_index] = (
                    pivot_value  # Ensure pivot is at the cut plane
                )
                cls.mirror(
                    node,
                    axis=mirror_axis,
                    pivot=tuple(mirror_pivot),
                    mergeMode=1,
                    axis_frame=frame or "world",
                )

    #: The ``mergeMode`` values :meth:`mirror` does: -1 OFF (separate), 0
    #: combine, 1 merge border edges, 2 extrude (bridge the seam).
    MIRROR_MERGE_MODES = (-1, 0, 1, 2)

    @classmethod
    @CoreUtils.undoable
    @DisplayUtils.add_to_isolation
    @Units.internally("pivot", "mergeThreshold")
    def mirror(
        cls,
        objects,
        axis: str = "x",
        pivot: Union[str, tuple] = "object",
        mergeMode: int = -1,
        axis_frame: Optional[str] = None,
        delete_original: bool = False,
        center_pivot: Optional[bool] = None,
        children: bool = False,
        keys: bool = False,
        **kwargs,
    ):
        """Mirror objects across a given axis.

        A separate mirror (the default) gives each object a copy that is its mirror image
        whole: its points, its pivots, its axes and channels, so what turns on a hinge turns
        as the image of it. A locator, a curve, a joint or a group is mirrored as a mesh is.
        Constraints, IK, skins, cameras and lights are not, and a warning names them.

        Parameters:
            objects (obj): The objects to mirror, and only those. One under another given is
                mirrored across that one's plane, its copy under that one's copy.
            axis (str): The axis to mirror across. Accepts:
                - 'x', '-x', 'y', '-y', 'z', '-z'
            pivot (str or tuple): Defines the mirror pivot:
                - `"world"` → Mirrors at the world origin.
                - `"object"` → Mirrors at the object's pivot.
                - `"original"` → Same, in the object's PRE-FREEZE frame (stored
                  bake history); falls back to `"object"` when unstamped.
                - Any valid bounding box keyword (`"xmin"`, `"ymax"`, `"center"`, etc.).
                - A tuple `(x, y, z)` → Uses a specified world-space pivot.
            mergeMode (int): Defines how the geometry is merged after mirroring. Accepts:
                - `-1` → Custom separate mode (default): a new object, or a new
                  group of them for a group.
                - `0` → Combine: both halves in one mesh, the seam open.
                - `1` → Merge: the seam welded, each border vertex to its twin.
                - `2` → Extrude: each border edge joined to its twin by a face.
            axis_frame (str): Which axes to mirror across. ``None`` / ``"auto"``
                (default) derives the frame from the pivot: the object-frame
                pivots ("object", "original", "manip", "baked") mirror across the
                object's OWN axis, so a rotated object mirrors about its own
                X/Y/Z rather than the world's — the same frame rule
                :meth:`cut_along_axis` applies — while every other pivot
                ("world", a bounding-box key, an explicit tuple) is world-aligned.
                ``"world"`` forces world axes; a frame name forces that frame
                whatever the pivot is, which is what lets a caller mirror about
                an object frame while giving the plane an exact world position.
            delete_original (bool): If True, deletes the original half after mirroring
                (only applies to ``mergeMode=-1``).
            center_pivot (bool): Center the pivot of each result on its bounding box. ``None``
                (default) centers a combined one (``mergeMode >= 0``), whose old pivot is off to
                one side of it, and leaves a separate copy the mirrored pivot. ``True`` centers
                the copy too, ``False`` neither. A result that a constraint places, or keys
                turn, keeps the pivot it plays about, and the source of a copy always its own.
            children (bool): Mirror all that is under the objects too.
            keys (bool): Give each separate copy its source's keys, mirrored. Where the plane is
                square to its parent's axes the copy is the image at every frame, else at every key.
            kwargs: Additional arguments for polyMirrorFace, which then does the
                mirror, each mesh across its own plane.

        ``polyMirrorFace`` takes time with the SQUARE of the face count, and again
        in the command after it (measured: 1.4 s each at 22k faces, about half a
        minute at 100k). Every mode is therefore one ``polyUnite`` (0.13 s at
        100k), its seam worked after it, with the same result; a call with
        *kwargs* alone keeps Maya's node.

        Returns:
            (obj or list) The mirrored object's transform node or list of transform
            nodes; separate mode: for each object given its copy, then the source, which
            keeps its name, history and children (*delete_original*: the copy alone, in
            the source's place).
        """
        native = bool(kwargs) or mergeMode not in cls.MIRROR_MERGE_MODES
        kwargs["ch"] = True  # Ensure construction history

        axis_mapping = {
            "x": (0, 0),  # Mirror across X-axis, positive direction
            "-x": (0, 1),  # Mirror across X-axis, negative direction
            "y": (1, 0),  # Mirror across Y-axis, positive direction
            "-y": (1, 1),  # Mirror across Y-axis, negative direction
            "z": (2, 0),  # Mirror across Z-axis, positive direction
            "-z": (2, 1),  # Mirror across Z-axis, negative direction
        }

        if axis not in axis_mapping:
            raise ValueError(
                f"Invalid axis '{axis}'. Use one of {list(axis_mapping.keys())}"
            )

        axis_val, axis_direction = axis_mapping[axis]
        kwargs["axis"] = axis_val
        kwargs["axisDirection"] = axis_direction

        given, nodes, tops = cls._to_mirror(objects, children)
        results = []
        if not native and mergeMode == -1:
            copies = MirroredCopies(axis_val, cls._flip_mesh, keys=keys)
            copies.make(nodes, {top: cls._top_reflection(top, axis_val, pivot, axis_frame) for top in set(tops.values())})
            if center_pivot:
                copies.center_pivots()
            copied = [node for node in given if copies.of(node)]
            if delete_original:
                copies.replace_sources()
            copies.say("mirror")
            for node in copied:
                results.extend([copies.of(node)] if delete_original else [copies.of(node), node])
            return ptk.format_return(results, objects)

        to_center = center_pivot is None or center_pivot
        meshes = NodeUtils.is_mesh(nodes, filter=True) if nodes else []
        meshes = cmds.ls(meshes, long=True) if meshes else []
        flat = [node for node in given if not any(f"{m}|".startswith(f"{node}|") for m in meshes)]
        if flat:
            named = ", ".join(map(CoreUtils.short_name, flat))
            cmds.warning(f"Skipping mirror: no polygon mesh was given to merge in {named}.")
        if not native:
            # The planes first: a mesh that grows has another bounding box.
            planes = {top: cls._mirror_frame(top, pivot, axis_frame) for top in {tops[m] for m in meshes}}
            for mesh in meshes:
                # Mirroring ALWAYS breaks the instance link first: a merge would silently
                # rewrite every other instance's geometry. Callers who want a mirror to
                # propagate across instances should mirror the shape they all share.
                NodeUtils.uninstance(mesh)
                pivot_point, frame_matrix = planes[tops[mesh]]
                if frame_matrix is not None:
                    frame_matrix = cls._local_mirror_frame(tops[mesh], frame_matrix)
                # Maya measures the weld's reach in the space it mirrors in.
                space = om.MMatrix(cmds.xform(mesh, q=True, m=True, ws=True))
                if frame_matrix is not None:
                    space = space * frame_matrix.inverse()
                reflection = cls._object_reflection(mesh, axis_val, pivot_point, frame_matrix)
                for shape in cls._mesh_shapes(mesh):
                    cls._mirror_combined(
                        shape,
                        reflection,
                        weld=space if mergeMode == 1 else None,
                        bridge=mergeMode == 2,
                    )
                    cmds.polyNormal(shape, normalMode=2, ch=False)
            results = [node for node in given if node not in flat]
            if to_center:
                for node in [*meshes, *(node for node in results if node not in meshes and children)]:
                    XformUtils._center_if_still(node)
            return ptk.format_return(results, objects)

        for obj in meshes:
            # polySeparate consumes the source transform, which on a shared shape takes
            # every sibling instance with it (verified in mayapy: mirroring one instance
            # deleted BOTH it and its sibling, leaving nothing).
            uninstanced_result = NodeUtils.uninstance(obj)
            if uninstanced_result:
                obj = uninstanced_result[0]

            pivot_point, frame_matrix = cls._mirror_frame(obj, pivot, axis_frame)
            if frame_matrix is not None:
                frame_matrix = cls._local_mirror_frame(obj, frame_matrix)
            if frame_matrix is None:
                kwargs["worldSpace"] = True
                kwargs["pivot"] = tuple(pivot_point)
            else:
                # With worldSpace off, polyMirrorFace reads BOTH the axis and
                # the pivot in the node's own local space — that is the only
                # frame it can tilt the plane into (there is no plane-rotation
                # flag), so fold the world pivot in to match the axis.
                local = om.MPoint(*pivot_point) * frame_matrix.inverse()
                kwargs["worldSpace"] = False
                kwargs["pivot"] = (local[0], local[1], local[2])

            reflection = cls._mirror_reflection(axis_val, pivot_point, frame_matrix)
            pivots = {
                flag: list(om.MPoint(*cmds.xform(obj, q=True, ws=True, **{flag: True})) * reflection)[:3]
                for flag in ("rotatePivot", "scalePivot")
            }

            # Handle custom separate mode
            custom_separate = mergeMode == -1
            # mergeMode 0 = "do not merge" in polyMirrorFace, keeps halves separable
            kwargs["mergeMode"] = 0 if custom_separate else mergeMode

            # Execute polyMirrorFace
            mirror_nodes = cmds.polyMirrorFace(obj, **kwargs)
            mirror_node = mirror_nodes[0]

            # Custom separate: use separate_mirrored_mesh for proper separation
            if custom_separate:
                new_obj = cls.separate_mirrored_mesh(
                    mirror_node,
                    delete_original=delete_original,
                    center_pivot=bool(center_pivot),
                )
                if new_obj is not None:
                    if not center_pivot:
                        cmds.xform(new_obj, ws=True, **pivots)
                    results.append(new_obj)
                    # Also keep the original half (unless delete was requested)
                    if not delete_original and cmds.objExists(obj):
                        results.append(obj)
                else:
                    # Separation failed: obj still holds both mirrored halves, so it is
                    # effectively a combined result — center its pivot like the merge path.
                    if to_center:
                        XformUtils._center_if_still(obj)
                    results.append(obj)
            else:
                # Conform normals to fix potential reversal from mirror
                cmds.polyNormal(obj, normalMode=2, ch=False)
                # Merge welds both halves into this same transform, so its old
                # pivot now sits off to one side of the combined result — center
                # it on the merged bounding box (the mirror plane along the axis).
                if to_center:
                    XformUtils._center_if_still(obj)
                results.append(obj)

        return ptk.format_return(results, objects)

    @classmethod
    @CoreUtils.undoable
    @DisplayUtils.add_to_isolation
    @Units.internally("pivot")
    def mirror_instance(
        cls,
        objects=None,
        axis: str = "x",
        pivot: Union[str, tuple] = "object",
        axis_frame: Optional[str] = None,
        children: bool = False,
        keys: bool = False,
    ) -> list:
        """Mirror as **instances**: each object gets a linked copy reflected
        across the mirror plane, still sharing the source's shape.

        The counterpart to :meth:`mirror`, which builds new geometry.  Here the
        halves stay live — edit either one and the other follows — because the
        reflection lives entirely in the copy's transform (its world matrix is
        multiplied by the plane's reflection, giving it a negative determinant).
        Maya carries that correctly: normals stay outward (they transform by the
        inverse-transpose) and VP2 flips the winding for display.

        Note the tradeoff: a mirrored instance can't have its normals corrected
        per-copy, because ``opposite`` is a *shape* attribute shared by every
        instance.  Use :meth:`mirror` when the halves must diverge, or when
        baking to an engine that dislikes negative scale.

        Parameters:
            objects (str/obj/list): Transform(s) to mirror (selection if None).
            axis (str): Plane normal — ``x``/``y``/``z``.  The sign only picks a
                side for the bounding-box pivots (resolved by the caller into a
                ``"xmin"``/``"xmax"``-style pivot), never the plane itself, so
                it is stripped here.
            pivot (str/tuple): Same vocabulary as :meth:`mirror` — ``"object"``,
                ``"manip"``, ``"world"``, a bounding-box key, or a world point.
            axis_frame (str): Which axes to reflect across, same vocabulary as
                :meth:`mirror`. ``None`` / ``"auto"`` (default) derives it from
                the pivot, so the object-frame pivots reflect across the object's
                OWN axis, matching :meth:`mirror` and :meth:`cut_along_axis`.
                Unlike a merged :meth:`mirror` this path honors ``"original"``'s pre-freeze
                frame exactly — the reflection matrix accepts any plane normal.
            children (bool): As :meth:`mirror`'s: all that is under the objects too. Only the
                highest copy is reflected, and what is under it is a plain instance.
            keys (bool): As :meth:`mirror`'s.

        Returns:
            list: The mirrored instance of each object given.
        """
        base = str(axis).lstrip("-").lower()
        if base not in ("x", "y", "z"):
            raise ValueError(f"Invalid axis '{axis}'. Use one of 'x', 'y', 'z'.")
        axis_index = "xyz".index(base)

        if objects is None:
            objects = cmds.ls(selection=True, type="transform", long=True) or []
        given, nodes, tops = cls._to_mirror(objects, children)
        copies = MirroredCopies(axis_index, cls._flip_mesh, linked=True, keys=keys)
        copies.make(nodes, {top: cls._top_reflection(top, axis_index, pivot, axis_frame) for top in set(tops.values())})
        copies.say("mirror_instance")

        # No cmds.select here: the sibling `mirror` doesn't select either, and
        # this runs under Preview — which owns "Select Result" and would be
        # fighting a selection change on every refresh.
        return [copies.of(node) for node in given if copies.of(node)]

    @staticmethod
    def separate_mirrored_mesh(
        mirror_node: str,
        center_pivot: bool = True,
        delete_original: bool = False,
    ) -> Optional[str]:
        """Separate mirrored geometry and clean up hierarchy, history, and parenting.

        Parameters:
            mirror_node (str): The polyMirrorFace node for face connection.
            center_pivot (bool): If True (default), give the new mirrored half a pivot on
                its own bounding-box center. The source half's pivot is never touched — it
                is the user's existing object. If False, copy the source's world pivot onto
                the new half (legacy behavior; leaves the new object's pivot floating over
                the source).
            delete_original (bool): If True, delete the source half after separating.

        Returns:
            The cleaned, renamed transform (or None on failure).
        """
        mirror_node = str(mirror_node)
        # Get the transform node for the mirror operation
        mirror_transform = NodeUtils.get_transform_node(mirror_node)
        if not mirror_transform:
            # Try to find via connections if it's a history node
            try:
                mesh_outputs = (
                    cmds.listConnections(
                        f"{mirror_node}.output",
                        type="mesh",
                        source=False,
                        destination=True,
                    )
                    or []
                )
                if mesh_outputs:
                    parent_xform = (
                        cmds.listRelatives(mesh_outputs[0], parent=True, fullPath=True)
                        or [None]
                    )[0]
                    mirror_transform = parent_xform
            except Exception:
                pass

        if not mirror_transform:
            cmds.warning(f"[Mirror] No transform node found for {mirror_node}.")
            return None

        # Ensure mirror_transform is a single node
        if isinstance(mirror_transform, list):
            mirror_transform = mirror_transform[0]
        mirror_transform = str(mirror_transform)

        try:
            sep_nodes = cmds.polySeparate(mirror_transform, uss=True, inp=True)
            if len(sep_nodes) < 2:
                cmds.warning(
                    f"[Separate] polySeparate returned insufficient nodes for {mirror_transform}"
                )
                return None

            orig_obj, new_obj = sep_nodes[:2]

            # Only set up face connections if we have a polySeparate node
            if len(sep_nodes) > 2:
                sep_node = sep_nodes[-1]
                try:
                    cmds.connectAttr(
                        f"{mirror_node}.firstNewFace",
                        f"{sep_node}.startFace",
                        force=True,
                    )
                    cmds.connectAttr(
                        f"{mirror_node}.lastNewFace",
                        f"{sep_node}.endFace",
                        force=True,
                    )
                except Exception as e:
                    cmds.warning(f"[Separate] Failed to connect face attributes: {e}")

            parent = NodeUtils.get_parent(mirror_transform, type=None, full_path=True)
            temp_parent = NodeUtils.get_parent(orig_obj, type=None, full_path=True)

            if temp_parent:
                temp_parent = cmds.rename(
                    temp_parent, f"{str(temp_parent).split('|')[-1]}__TMP"
                )

                # Parent both objects (None parent means world)
                for node in [orig_obj, new_obj]:
                    if parent:
                        cmds.parent(node, parent)
                    else:
                        cmds.parent(node, world=True)

            # Pivot handling: the new half is fresh geometry, so its useful pivot is
            # its own bounding-box center. Leave the source (orig_obj) alone — separate
            # mode doesn't combine, so the user's existing object keeps its pivot.
            try:
                if center_pivot:
                    XformUtils._center_on_geometry(new_obj)
                else:
                    # Legacy: copy the source's world pivot onto the new half.
                    orig_rp = cmds.xform(orig_obj, q=True, ws=True, rp=True)
                    orig_sp = cmds.xform(orig_obj, q=True, ws=True, sp=True)
                    cmds.xform(new_obj, ws=True, rp=orig_rp)
                    cmds.xform(new_obj, ws=True, sp=orig_sp)
            except Exception as e:
                cmds.warning(f"[Separate] Pivot handling failed for {new_obj}: {e}")

            # Conform normals to fix potential reversal from mirror+separate
            for node in [orig_obj, new_obj]:
                try:
                    cmds.polyNormal(node, normalMode=2, ch=False)
                except Exception:
                    pass

            # Cleanup - only delete construction history, not the objects themselves
            for obj in [orig_obj, new_obj]:
                try:
                    NodeUtils.delete_history(obj)
                except Exception as e:
                    cmds.warning(
                        f"Failed to delete construction history for {obj}: {e}"
                    )

            # Capture original name before potential deletion
            orig_name = str(orig_obj).split("|")[-1]

            # Delete original half if requested
            if delete_original:
                try:
                    cmds.delete(orig_obj)
                except Exception as e:
                    cmds.warning(f"Failed to delete original object {orig_obj}: {e}")

            # Delete the temporary parent
            if temp_parent:
                try:
                    cmds.delete(temp_parent, constructionHistory=True)
                except Exception as e:
                    cmds.warning(
                        f"Failed to delete temporary parent {temp_parent}: {e}"
                    )

            # Rename to match original object — capture the resolved name
            # since cmds.rename may mangle (e.g. when the orig_name is still
            # held by the temp parent that survived deletion).
            try:
                new_obj = cmds.rename(new_obj, orig_name)
            except Exception as e:
                cmds.warning(f"Failed to rename {new_obj} to {orig_name}: {e}")

            # Both halves are results the user must see under Isolate Select --
            # not just the returned one. Added after the rename rebind so the
            # name is the resolved one; orig_obj is a no-op when it was deleted.
            DisplayUtils.add_to_isolation_set([orig_obj, new_obj])

            return new_obj

        except Exception as e:
            cmds.warning(
                f"[Separate] polySeparate operation failed for {mirror_transform}: {e}"
            )
            return None

    @staticmethod
    def get_overlapping_duplicates(
        objects: Optional[List] = None,
        retain_given_objects: bool = False,
        select: bool = False,
        verbose: bool = False,
    ) -> set:
        """Find duplicate, overlapping geometry at the object (transform) level.

        Meshes are grouped by a world-space fingerprint, then each candidate
        group is VERIFIED before it is reported: its members must be both
        visible and co-located at the same instant. A static group is settled
        by the current frame; an animated one is sampled across the animation
        range. Without that step the fingerprint judges whichever frame the
        scene happens to be open on, and two animated props parked together at
        their home position -- one of them typically hidden there -- report as
        duplicates while never sharing a place on screen.

        Parameters:
            objects (list): A list of objects to check for duplicates. If None, checks all transforms in the scene.
            retain_given_objects (bool): If True, retains the given objects in the result set.
            select (bool): If True, selects the found duplicates in the scene.
            verbose (bool): If True, prints detailed information about found duplicates.

        Returns:
            set: Overlapping duplicate transform names (strings).
        """
        import maya.cmds as cmds
        from collections import defaultdict

        # Get mesh transforms efficiently
        if objects is None:
            # Get all mesh transforms
            shapes = cmds.ls(type="mesh", noIntermediate=True)
            # listRelatives can return None if no parents (unlikely for shapes)
            scene_objs = list(
                set(cmds.listRelatives(shapes, parent=True, fullPath=True) or [])
            )
        else:
            # Filter provided objects
            # Ensure we have full paths for robustness
            # Handle nodes or strings
            objects = [str(o) for o in objects]
            objects = cmds.ls(CoreUtils.as_strings(objects), long=True)
            scene_objs = []
            for obj in objects:
                shapes = cmds.listRelatives(
                    obj, shapes=True, noIntermediate=True, fullPath=True
                )
                if shapes and cmds.nodeType(shapes[0]) == "mesh":
                    scene_objs.append(obj)

        # Fingerprint by bounding box min/max (rounded), topology, and
        # sampled vertex positions.  Bbox + poly-count alone can match
        # objects that are geometrically different (same counts, same
        # extents but different shapes), producing false positives.
        _R = 5  # Rounding precision for all spatial comparisons
        obj_fingerprints = {}
        for obj in scene_objs:
            # exactWorldBoundingBox, NOT `xform -q -ws -bb`: measured in
            # mayapy, the xform query ignores a HIDDEN shape and collapses to
            # a degenerate point at the pivot, so a hidden duplicate never
            # fingerprints like its visible twin and is silently never
            # reported. (It reads correctly through a hidden PARENT, which is
            # why the case hides in plain sight.) The exact query answers the
            # same for visible, self-hidden and parent-hidden alike. It does
            # include orphaned intermediate shapes, which can only make the
            # fingerprint more discriminating -- and over-grouping is now the
            # safe direction, since `_really_overlaps` verifies every group.
            bbox = cmds.exactWorldBoundingBox(obj)
            if not bbox:
                continue

            bbox_min = (round(bbox[0], _R), round(bbox[1], _R), round(bbox[2], _R))
            bbox_max = (round(bbox[3], _R), round(bbox[4], _R), round(bbox[5], _R))

            # Single polyEvaluate call — reuse for both topo hash and vtx count.
            # Only the INTEGER counts go into the fingerprint: the flagless
            # dict also carries unrounded object-space floats (boundingBox,
            # area), which differ between a duplicate and its frozen-transform
            # twin even when the world-space geometry is identical — the old
            # str(dict) hash silently missed exactly those duplicates.
            poly_eval = cmds.polyEvaluate(obj)
            if not isinstance(poly_eval, dict):
                continue
            topo = tuple(
                poly_eval.get(k, 0)
                for k in ("vertex", "edge", "face", "triangle", "uvcoord", "shell")
            )

            # Sample vertex positions for a stronger fingerprint.  The sample
            # is the ONLY thing distinguishing same-bbox/same-count different
            # meshes, so an object whose sampling fails is EXCLUDED from
            # grouping (loudly) rather than degraded to a bbox+counts match —
            # the degraded mode was this check's false-positive path.
            try:
                vtx_count = poly_eval.get("vertex", 0)
                if vtx_count <= 0:
                    continue
                # Pick up to 8 evenly-spaced vertex indices
                sample_count = min(8, vtx_count)
                step = max(1, vtx_count // sample_count)
                components = [f"{obj}.vtx[{i * step}]" for i in range(sample_count)]
                # Batch query — single Maya round-trip for all vertices
                flat = (
                    cmds.xform(
                        components,
                        query=True,
                        worldSpace=True,
                        translation=True,
                    )
                    or []
                )
                vtx_sample = tuple(
                    (
                        round(flat[i], _R),
                        round(flat[i + 1], _R),
                        round(flat[i + 2], _R),
                    )
                    for i in range(0, len(flat), 3)
                )
                if not vtx_sample:
                    raise RuntimeError("empty vertex sample")
            except Exception as exc:
                cmds.warning(
                    f"Overlap check skipped '{obj}' — vertex sampling failed "
                    f"({exc}); it cannot be safely compared."
                )
                continue

            obj_fingerprints[obj] = (bbox_min, bbox_max, topo, vtx_sample)

        if objects is None:
            selected_set = set(
                cmds.ls(list(obj_fingerprints.keys()), sl=True, long=True)
            )
        else:
            selected_set = set(cmds.ls(CoreUtils.as_strings(objects), long=True))

        fingerprint_groups = defaultdict(list)
        for obj, fingerprint in obj_fingerprints.items():
            fingerprint_groups[fingerprint].append(obj)

        duplicates = set()
        for group in fingerprint_groups.values():
            if len(group) > 1:
                # The fingerprint is one frame's snapshot; this is the verdict.
                if not _EditUtilsInternal._really_overlaps(group):
                    if verbose:
                        print(
                            "# Not overlapping (never co-located while both "
                            f"visible): {', '.join(sorted(group))} #"
                        )
                    continue
                if selected_set:
                    if selected_set & set(group):
                        if retain_given_objects:
                            duplicates.update(
                                obj for obj in group if obj not in selected_set
                            )
                        else:
                            duplicates.update(group[1:])
                else:
                    duplicates.update(group[1:])

        if verbose:
            for obj in sorted(duplicates):
                print(f"# Found: overlapping duplicate object: {obj} #")
        if verbose or select:
            print(f"# {len(duplicates)} overlapping duplicate objects found. #")
        if select and duplicates:
            cmds.select(list(duplicates), r=True)
        return duplicates

    @staticmethod
    @CoreUtils.undoable
    def find_non_manifold_vertex(objects, select=1):
        """Locate a connected vertex of non-manifold geometry where the faces share a single vertex.

        Parameters:
            objects (str/obj/list): A polygon mesh, or a list of meshes.
            select (int): Select any found non-manifold vertices. 0=off, 1=on, 2=on while keeping any existing vertex selections. (default: 1)

        Returns:
            (set) any found non-manifold verts.
        """
        nonManifoldVerts = set()
        for vertex in Components.get_components(objects, "vertices", flatten=True):
            faces = Components._connected_components(vertex, "toFace")
            if len(_EditUtilsInternal._components_of_joined(faces, "toEdge")) > 1:
                nonManifoldVerts.add(vertex)

        if select == 2:
            cmds.select(nonManifoldVerts, add=1)
        elif select == 1:
            cmds.select(nonManifoldVerts)

        return nonManifoldVerts

    @staticmethod
    @CoreUtils.undoable
    def split_non_manifold_vertex(vertex, select=True):
        """Separate a connected vertex of non-manifold geometry where the faces share a single vertex.

        Parameters:
            vertex (str/obj): A single polygon vertex.
            select (bool): Select the vertex after the operation. (default is True)
        """
        faces = Components._connected_components(vertex, "toFace")
        cmds.polySplitVertex(vertex)

        for vertex_set in _EditUtilsInternal._components_of_joined(faces, "toVertex"):
            cmds.polyMergeVertex(vertex_set, distance=0.001)

        # deselect the vertices that were selected during the polyMergeVertex operation.
        cmds.select(vertex_set, deselect=1)
        if select:
            cmds.select(vertex, add=1)

    @staticmethod
    def get_overlapping_vertices(objects, threshold=0.0003):
        """Query the given objects for overlapping vertices.

        Parameters:
            objects (str/obj/list): The objects to query.
            threshold (float) = The maximum allowed distance.

        Returns:
            (list)
        """
        import maya.OpenMaya as om

        result = []
        for mfnMesh in CoreUtils.get_mfn_mesh(objects, api_version=1):
            points = om.MPointArray()
            mfnMesh.getPoints(points, om.MSpace.kWorld)

            for i in range(points.length()):
                for ii in range(points.length()):
                    if i == ii:
                        continue

                    dist = points[i].distanceTo(points[ii])
                    if dist < threshold:
                        if i not in result:
                            result.append(i)

                        if ii not in result:
                            result.append(ii)
        return result

    @classmethod
    def get_overlapping_faces(cls, objects, delete_history=False):
        """Get any duplicate overlapping faces of the given objects.

        Parameters:
            objects (str/obj/list): Faces or polygon objects.
            delete_history (bool): If True, deletes the history of the objects before processing.

        Returns:
            (list) duplicate overlapping faces.

        Example: cmds.select(get_overlapping_faces(selection))
        """
        if not objects:
            return []

        if delete_history:
            NodeUtils.delete_history(objects)

        def get_vertex_positions(face):
            # Convert face to vertices and get their world positions, then make a tuple to be hashable
            return tuple(
                sorted(
                    tuple(cmds.pointPosition(v, world=True))
                    for v in cmds.ls(
                        cmds.polyListComponentConversion(face, toVertex=True),
                        flatten=True,
                    )
                )
            )

        def find_duplicates(faces):
            checked = {}
            duplicates = []
            for face in faces:
                positions = get_vertex_positions(face)
                if positions in checked:
                    duplicates.append(face)
                else:
                    checked[positions] = face
            return duplicates

        # Ensure the input is a list
        if isinstance(objects, str):
            objects = [objects]

        objects = cmds.ls(CoreUtils.as_strings(objects), flatten=True, type="transform")

        faces = []
        for obj in objects:
            meshes = cmds.listRelatives(obj, type="mesh", fullPath=True) or []
            for mesh in meshes:
                all_faces = cmds.ls(f"{mesh}.f[*]", flatten=True)
                faces.extend(all_faces)

        return find_duplicates(faces)

    @staticmethod
    def _get_scene_polygon_transforms():
        """All polygon-mesh transforms currently in the scene.

        cmds.filterExpand returns None (not []) when nothing matches the
        mask, so callers must not set() its result directly. Results are
        re-resolved to long transform names so they compare equal against
        long-name query objects (filterExpand's short names made `m != obj`
        self-filters no-op; its fullPath flag returns shapes, not transforms).
        """
        return set(
            cmds.ls(
                cmds.filterExpand(cmds.ls(long=True, typ="transform"), selectionMask=12)
                or [],
                long=True,
            )
        )

    @staticmethod
    @CoreUtils.undoable
    def get_similar_mesh(
        objects, tolerance=0.0, inc_orig=False, select=False, **kwargs
    ):
        """Find similar geometry objects using the polyEvaluate command.
        With no metric kwargs (or all falsy), the default metric set is compared:
        vertex, edge, face, uvcoord, triangle, shell, area, worldArea
        (boundingBox excluded — worldArea already covers scale).

        Comparison is placement-independent: ``boundingBox`` compares the
        object's DIMENSIONS (Blender's ``object.dimensions``), not the
        world-space box polyEvaluate reports, so a copy that was moved or
        rotated still matches while a scaled one does not. Float metrics carry
        a small relative tolerance floor so single-precision transform
        round-off can't reject an otherwise identical mesh.

        Parameters:
            objects (str/obj/list): The object(s) to find similar for.
                    Accepts a single object or a list of objects.
            tolerance (float) = The allowed difference in any of the given polyEvalute flag results (that return an int, float (or list of the int or float) value(s)).
            inc_orig (bool): Include the original given obj(s) with the return results.
            select (bool): Select the resulting similar objects.
            kwargs (bool): Any keyword argument 'polyEvaluate' takes. Used to filter the results.
                    Falsy values are dropped (polyEvaluate treats flag=False as flag-absent).
                    ex: vertex, edge, face, uvcoord, triangle, shell, boundingBox, boundingBox2d,
                    vertexComponent, boundingBoxComponent, boundingBoxComponent2d, area, worldArea
        Returns:
            (obj/list) Similar object(s). Returns a single object when a single
            object is given, or a list when multiple objects are given.

        Example:
            get_similar_mesh(selection, vertex=True, area=True)
        """
        objects_list = cmds.ls(
            CoreUtils.as_strings(objects), long=True, transforms=True
        )
        if not objects_list:  # nothing to match against — skip the scene sweep
            return ptk.format_return([], objects)

        # polyEvaluate treats a flag passed as False the same as no flag at
        # all and returns the FULL stats dict, which then hit exact
        # dict-equality inside are_similar — an unchecked metric silently
        # required every stat to match exactly, overriding tolerance. Drop
        # falsy flags; with none left, compare the default metric set (the
        # documented behavior). boundingBox stays out of the defaults because
        # worldArea already covers scale, and dimensions additionally demand
        # the same proportions.
        kwargs = {k: v for k, v in kwargs.items() if v} or {
            k: True
            for k in (
                "vertex",
                "edge",
                "face",
                "uvcoord",
                "triangle",
                "shell",
                "area",
                "worldArea",
            )
        }

        otherSceneMeshes = EditUtils._get_scene_polygon_transforms()
        # One polyEvaluate pass per scene mesh, not one per (query, mesh) pair.
        metrics = {m: EditUtils._metric_values(m, kwargs) for m in otherSceneMeshes}

        all_similar = []
        originals = set()
        for obj in objects_list:
            originals.add(obj)
            objProps = (
                metrics[obj]
                if obj in metrics  # a poly mesh: already evaluated above
                else EditUtils._metric_values(obj, kwargs)
            )

            similar = [
                m
                for m in otherSceneMeshes
                if m != obj
                and EditUtils._metrics_are_similar(objProps, metrics[m], tolerance)
            ]
            all_similar.extend(similar)

        # Deduplicate while preserving order
        seen = set()
        unique = []
        for m in all_similar:
            if m not in seen:
                seen.add(m)
                unique.append(m)

        result = cmds.ls(unique + list(originals) if inc_orig else unique)

        if select:
            cmds.select(result)

        return ptk.format_return(result, objects)

    @staticmethod
    def get_similar_topo(obj, inc_orig=False, **kwargs):
        """Find similar geometry objects using the polyCompare command.
        Default behavior is to compare all flags.

        Parameters:
            obj (str/obj/list): The object to find similar for.
            inc_orig (bool): Include the original given obj with the return results.
            kwargs (bool): Any keyword argument 'polyCompare' takes. Used to filter the results.
                    ex: vertices, edges, faceDesc, uvSets, uvSetIndices, colorSets, colorSetIndices, userNormals
        Returns:
            (list) Similar objects.
        """
        polys = cmds.ls(
            cmds.filterExpand(
                cmds.ls(CoreUtils.as_strings(obj), long=True, tr=True),
                selectionMask=12,
            )
            or [],
            long=True,
        )  # polygon selection mask; long names so `m != obj` matches _get_scene_polygon_transforms names.
        if not polys:
            cmds.warning(
                "get_similar_topo: no polygon object found in the given input."
            )
            return []
        obj = polys[0]

        otherSceneMeshes = EditUtils._get_scene_polygon_transforms()
        similar = cmds.ls(
            [
                m
                for m in otherSceneMeshes
                if cmds.polyCompare(obj, m, **kwargs) == 0 and m != obj
            ]
        )  # 0:equal,Verts:1,Edges:2,Faces:4,UVSets:8,UVIndices:16,ColorSets:32,ColorIndices:64,UserNormals=128. So a return value of 3 indicates both vertices and edges are different.
        # Re-ls so the appended long-name obj matches similar's name form.
        return cmds.ls(similar + [obj]) if inc_orig else similar

    @staticmethod
    def invert_geometry(
        objects: Optional[List] = None, select: bool = False, isolated: bool = False
    ) -> List[str]:
        """Invert selection to unselected mesh transforms.

        Parameters:
            objects (list): List of objects to check. If None, uses the current selection.
            select (bool): If True, selects the inverted objects.
            isolated (bool): While the viewport is isolated, only what it shows
                (:meth:`DisplayUtils.filter_isolated`).

        Returns:
            list: List of inverted mesh transforms.
        """
        if objects is None:
            objects = cmds.ls(selection=True, transforms=True, type="transform")
        else:
            objects = cmds.ls(
                CoreUtils.as_strings(objects), transforms=True, type="transform"
            )

        def _is_mesh_xform(obj):
            sh = NodeUtils.get_shape(obj)
            return bool(sh) and cmds.nodeType(sh) == "mesh"

        objects = [obj for obj in objects if _is_mesh_xform(obj)]

        all_transforms = [
            obj
            for obj in cmds.ls(transforms=True, type="transform")
            if _is_mesh_xform(obj)
        ]

        inverted = list(set(all_transforms) - set(objects))
        if isolated:
            inverted = DisplayUtils.filter_isolated(inverted)

        if select:
            cmds.select(inverted, replace=True)
        return inverted

    @staticmethod
    def invert_components(
        objects: Optional[List] = None, select: bool = False, isolated: bool = False
    ) -> List[str]:
        """Invert selection of mesh components (verts, edges, or faces).

        Parameters:
            objects (list): List of objects to check. If None, uses the current selection.
            select (bool): If True, selects the inverted components.
            isolated (bool): As :meth:`invert_geometry`.

        Returns:
            list: List of inverted mesh components (verts, edges, or faces).
        """
        if objects is None:
            objects = cmds.ls(selection=True, flatten=True)
        else:
            objects = cmds.ls(CoreUtils.as_strings(objects), flatten=True)

        if not objects:
            return []

        # Detect component kind from descriptor (post-migration cmds.ls
        # returns plain strings, so type(obj[0]) is just `str` and no longer
        # distinguishes MeshVertex / MeshEdge / MeshFace).
        first_str = str(objects[0])
        if ".vtx[" in first_str:
            ct_name = "vtx"
        elif ".e[" in first_str:
            ct_name = "edge"
        elif ".f[" in first_str:
            ct_name = "face"
        else:
            ct_name = type(objects[0]).__name__.lower()
        selected_strs = {str(obj) for obj in objects}

        full_set = []
        for obj in cmds.ls(selection=True, objectsOnly=True):
            shapes = NodeUtils.get_shape_node(obj)
            if not shapes:
                continue

            if not isinstance(shapes, list):
                shapes = [shapes]

            for shape in shapes:
                shape = str(shape)
                if cmds.objectType(shape) != "mesh":
                    continue
                if "vertex" in ct_name or ct_name == "vtx":
                    full_set.extend(cmds.ls(f"{shape}.vtx[*]", flatten=True) or [])
                elif "edge" in ct_name or ct_name == "e":
                    full_set.extend(cmds.ls(f"{shape}.e[*]", flatten=True) or [])
                elif "face" in ct_name or ct_name == "f":
                    full_set.extend(cmds.ls(f"{shape}.f[*]", flatten=True) or [])

        inverted = [x for x in full_set if str(x) not in selected_strs]
        if isolated:
            inverted = DisplayUtils.filter_isolated(inverted)

        if select:
            cmds.select(inverted, replace=True)
        return inverted

    @staticmethod
    @CoreUtils.undoable
    def delete_selected():
        """Delete selected components and/or objects in Autodesk Maya.

        Behavior:
            - Joints are removed via `removeJoint`.
            - Components are deleted using the command matching the descriptor:
              `.vtx[]` → polyDelVertex, `.e[]` → polyDelEdge, `.f[]` →
              polyDelFacet, anything else (`.cv[]`, ...) → cmds.delete. The
              first three are dispatched per owning object (they reject
              multi-object input). UVs stay, as with Maya's own Delete.
            - Objects in the selection with no selected components are deleted
              whole; objects that own selected components are spared.
        """
        all_selection = cmds.ls(sl=True, flatten=True) or []
        components = [c for c in all_selection if "." in c and "[" in c]
        objects = [str(o) for o in (cmds.ls(sl=True, objectsOnly=True) or [])]

        # Single pass: bucket each component by descriptor type per-owner
        # (polyDel* reject multi-object input) and collect the owner names.
        verts_by_owner, edges_by_owner, faces, other_components = {}, {}, [], []
        owner_names = set()
        for comp in components:
            owner = comp.split(".")[0]
            owner_names.add(owner)
            if ".vtx[" in comp:
                verts_by_owner.setdefault(owner, []).append(comp)
            elif ".e[" in comp:
                edges_by_owner.setdefault(owner, []).append(comp)
            elif ".f[" in comp:
                faces.append(comp)
            elif ".map[" not in comp and ".vtxFace[" not in comp:  # Maya deletes none, and a redo ends there
                other_components.append(comp)

        # Resolve each owner to long paths covering both transform and shape —
        # cmds.ls(sl=True, objectsOnly=True) may return either form depending
        # on selection path, and a substring-style match would misclassify.
        component_owner_paths = set()
        for owner in owner_names:
            for lp in cmds.ls(owner, long=True) or [owner]:
                component_owner_paths.add(lp)
                if cmds.objectType(lp) == "transform":
                    related = cmds.listRelatives(lp, shapes=True, fullPath=True)
                else:
                    related = cmds.listRelatives(lp, parent=True, fullPath=True)
                component_owner_paths.update(related or [])

        joints, whole_objects = [], []
        for obj in objects:
            if cmds.objectType(obj) == "joint":
                joints.append(obj)
                continue
            obj_long = (cmds.ls(obj, long=True) or [obj])[0]
            if obj_long not in component_owner_paths:
                whole_objects.append(obj)

        for j in joints:
            cmds.removeJoint(j)
        for verts in verts_by_owner.values():
            cmds.polyDelVertex(verts)
        for edges in edges_by_owner.values():
            cmds.polyDelEdge(edges, cleanVertices=True)
        Components._delete_faces(faces)
        if other_components:
            cmds.delete(other_components)
        if whole_objects:
            cmds.delete(whole_objects)

    #: The Convert menu (:meth:`get_conversion_types` / :meth:`convert_objects`):
    #: label -> the MEL that converts the selection, with its saved options.
    _CONVERSIONS = {
        "NURBS to Polygons": "performnurbsToPoly 0;",
        "NURBS to Subdiv": "performSubdivCreate 0;",
        "Polygons to Subdiv": "performSubdivCreate 0;",
        "Smooth Mesh Preview to Polygons": "performSmoothMeshPreviewToPolygon;",
        "Polygon Edges to Curve": "polyToCurve -form 2 -degree 3 -conformToSmoothMeshPreview 1;",
        "Type to Curves": "convertTypeCapsToCurves;",
        "Subdiv to Polygons": "performSubdivTessellate  false;",
        "Subdiv to NURBS": "performSubdToNurbs 0;",
        "NURBS Curve to Bezier": "nurbsCurveToBezier;",
        "Bezier Curve to NURBS": "bezierCurveToNurbs;",
        "Paint Effects to NURBS": "performPaintEffectsToNurbs  false;",
        "Paint Effects to Curves": "performPaintEffectsToCurve  false;",
        "Texture to Geometry": "performTextureToGeom 0;",
        "Displacement to Polygons": "displacementToPoly;",
        "Displacement to Poly w/ History": "setupAnimatedDisplacement;",
        "Fluid to Polygons": "fluidToPoly;",
        "nParticle to Polygons": "particleToPoly;",
        "Instance to Object": "convertInstanceToObject;",
        "Geometry to Bounding Box": "performGeomToBBox 0;",
    }

    @classmethod
    def get_conversion_types(cls) -> Dict[str, str]:
        """The Convert menu: ``{label: MEL}`` in menu order, each a conversion
        :meth:`convert_objects` runs. Twin of blendertk's
        ``EditUtils.get_conversion_types`` (Blender's own conversions there). A
        copy: editing it changes nothing."""
        return dict(cls._CONVERSIONS)

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def convert_objects(cls, objects, conversion: str) -> List[str]:
        """Convert *objects* (``None``: the selection) by a :meth:`get_conversion_types`
        label, as Maya's Modify > Convert menu does. Twin of blendertk's
        ``EditUtils.convert_objects``.

        Returns:
            List[str]: The selection the conversion left (what it made); ``[]``
                with nothing selected.

        Raises:
            ValueError: An unknown *conversion*.
            RuntimeError: Maya refused it.
        """
        command = cls._CONVERSIONS.get(conversion)
        if command is None:
            raise ValueError(
                f"Unknown conversion '{conversion}': {', '.join(cls._CONVERSIONS)}."
            )
        nodes = [str(o) for o in CoreUtils.as_strings(objects)]
        if set(nodes) != set(cmds.ls(selection=True) or []):
            cmds.select(nodes, replace=True)
        mel.eval(command)
        return cmds.ls(selection=True) or []

    @staticmethod
    @DisplayUtils.add_to_isolation
    def create_curve_from_edges(edges: Optional[List[str]] = None, **kwargs):
        """Create a curve from selected polygon edges or a provided list of edges.

        Parameter:
            edges (Optional[List[str]]): A list of edges to convert to a curve.
                                        If None, uses the currently selected edges.
            **kwargs: Additional keyword arguments to override defaults for polyToCurve.

        Returns:
            str: The created curve, or None if the operation failed.
        """
        # Default arguments for polyToCurve
        default_kwargs = {
            "form": 2,  # Open curve
            "degree": 1,  # Linear curve
            "conformToSmoothMeshPreview": True,
        }
        # Merge provided kwargs with defaults
        curve_kwargs = {**default_kwargs, **kwargs}

        # Use provided edges or get selected edges
        edges_to_convert = edges or cmds.filterExpand(selectionMask=32)
        if not edges_to_convert:
            cmds.warning("No edges provided or selected.")
            return None

        # Ensure edges are passed as a single selection
        cmds.select(edges_to_convert)

        try:  # Convert edges to curve
            curve = cmds.polyToCurve(**curve_kwargs)
            if curve:
                cmds.select(curve)
                print(f"Curve created: {curve}")
                return curve
            else:
                cmds.warning("Failed to create a curve from the provided edges.")
                return None
        except Exception as e:
            cmds.warning(f"Error during curve creation: {e}")
            return None


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass

# -----------------------------------------------------------------------------
# Notes
# -----------------------------------------------------------------------------
