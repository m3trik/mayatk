# !/usr/bin/python
# coding=utf-8
"""LOD groups in Maya: read, group, generate and conform to the one convention.

A LOD group is a node ``<base>`` whose children ``<base>_LOD0..n`` are its
levels, most detailed first (``ptk.LodChain``: the names Unity's importer
reads). Here the node is Maya's own ``lodGroup``, whose screen-height
thresholds Maya's FBX writer states as an FbxLODGroup (measured 2026-11-10,
with Animation on or off) and whose camera switch previews the levels in the
viewport.

Adopted, not rebuilt: the ``lodGroup`` node, and ``polyReduce`` for each
generated level (on a copy cleaned of non-manifold vertices, which
``polyReduce`` refuses: measured on 2 of 4 NIST parts, by Mesh > Cleanup's
repair in ``EditUtils.decimate``'s reducer). Its first algorithm (``version=0``) is
the one used, open borders held and nothing else: measured on nine
production meshes against the newer one (``version=1``) with every keep
flag, it strays a third as far from the source at the same triangle count,
reaches every count asked, and is faster. The newer one folds a mesh with
faces of no area, stalls where each shell reaches its floor, and, told to
hold hard edges, wrecks a mesh whose every edge is hard (an imported
assembly). Holding hard edges or UV borders costs shape on either, so each
is a choice, off by default. Each level is measured against LOD0
(``Components.get_surface_deviation``) and none that breaks its shape is kept
(``ptk.LodChain.descend``): a level is raised, not repaired. A part of a
combined mesh that a level left as a sliver (a wiper, a bolt: little of the
mesh's size, so the level still measures within its limit) can be left out
of that level (:meth:`LodUtils.drop_broken_parts`, *part_deviation*), and a
large part that strays past the level's limit of its OWN size is made again
on its own and swapped in (``ptk.MeshReduction.strained_parts``: the reduction
weighs the whole mesh at once, and took a cab's window frames for the count
a hundred bolts kept). Reducing every part on its own was weighed: at a
tenth of a production assembly's triangles an equal share leaves its cab 25
of 242 triangles and each bolt 43 of 416, where the shared reduction leaves
186 and 20. On an assembly
of many small parts no reducer measured (this one under four settings, the
newer one, Blender's Decimate, PyMeshLab's) held its thin frames at a
sixteenth of its triangles, and dropping the smallest parts before
reducing changed nothing the measure read. Three more were measured and left
out: dropping the parts that lie close to the rest before reducing (the
lightest level that holds came a third lighter on 2 of 4 assemblies, the
same or heavier on the others, and a part of another material would go
unseen); a second try with the original vertices kept (it held the shape in
none of 9 levels the first broke); and shading normals taken from LOD0's
surface (half the angle off LOD0's by the numbers, and faceted in every
picture: a coarse face takes on the fine detail it replaced).
``EditUtils.decimate`` was weighed: it
reduces by a percentage of faces, quads kept, not to a triangle target. Maya's own Generate LOD
Meshes is NOT the generator: it holds each level in a ``LOD_<n>`` container
with the source's short name repeated, which Unity does not read and warns on
(measured); :meth:`LodUtils.conform` turns that form into the convention.
Grouping keeps each mesh's own transform: the group sits at identity where
the mesh's parent space was, so nothing moves. Twin of blendertk's
``LodUtils``.
"""

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:
    cmds = mel = None

import logging

import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.components import Components
from mayatk.edit_utils._edit_utils import EditUtils

logger = logging.getLogger(__name__)


class LodUtils(ptk.HelpMixin):
    """Read, group, generate and conform LOD groups (``ptk.LodChain``)."""

    #: The camera a new ``lodGroup`` switches by in the viewport.
    CAMERA = "persp"
    #: The :meth:`generate` keywords this host honors (a shared panel grays
    #: the rest): polyReduce holds borders, hard edges and UV borders.
    GENERATE_OPTIONS = (
        "levels",
        "ratio",
        "targets",
        "unit",
        "deviation",
        "part_deviation",
        "preserve_borders",
        "preserve_hard_edges",
        "preserve_uv_borders",
    )

    # ------------------------------------------------------------ read
    @classmethod
    def groups(cls, objects=None) -> List[Dict[str, Any]]:
        """The LOD groups among *objects* and below them (the whole scene when
        ``None``), as ``ptk.LodChain.groups`` reads them (each level with its
        triangles and its world box, its subtree's), each with what a panel
        acts on: ``node`` (the group's, ``None`` for levels at the scene
        root) and ``nodes`` (its levels'), as this host passes them (paths),
        and ``heights`` (:meth:`heights`; none without a node). A group
        switching by camera distance is noted."""
        if objects is not None and not objects:
            return []  # nothing chosen reads nothing (cmds.ls of [] lists the scene)
        roots = cmds.ls(objects, long=True, type="transform") if objects else None
        if objects and not roots:
            return []
        paths = set(roots or [])
        found = (
            cmds.listRelatives(roots, allDescendents=True, type="transform", fullPath=True)
            if roots
            else cmds.ls(type="transform", long=True)
        )
        paths.update(found or [])
        groups = ptk.LodChain.groups(cls.nodes(sorted(paths)))
        for group in groups:
            node = group["parent"]
            group["node"], group["nodes"] = node, list(group["levels"])
            group["heights"] = cls.heights(node, sum(1 for level in group["levels"] if level)) if node else []
            if node and cls.switches_by_distance(node):
                group["notes"].append(
                    f"{group['base']}: switches by camera distance, which no file states: "
                    "it ships with the heights listed; setting them switches it by screen height."
                )
        return groups

    @staticmethod
    def nodes(paths: Sequence[str]) -> List[Dict[str, Any]]:
        """*paths* (full transform paths) as ``ptk.LodChain`` reads nodes: a
        level with its triangles and its world box (its subtree's), counted
        for levels alone -- a scene's other nodes cost a name parse."""
        nodes = []
        for path in paths:
            triangles = bounds = None
            if ptk.LodChain.parse(path):
                if cmds.listRelatives(path, shapes=True, type="mesh", noIntermediate=True):
                    count = cmds.polyEvaluate(path, triangle=True)
                    triangles = count if isinstance(count, int) else None
                box = cmds.exactWorldBoundingBox(path)
                bounds = (tuple(box[:3]), tuple(box[3:])) if box and len(box) == 6 else None
            nodes.append(
                {"path": path, "parent": path.rpartition("|")[0] or None, "triangles": triangles, "bounds": bounds}
            )
        return nodes

    # ------------------------------------------------------------ the record
    @staticmethod
    def switches_by_distance(group: str) -> bool:
        """Whether *group* is a ``lodGroup`` switching by camera distance
        (Maya's default), which no screen height states (:meth:`heights`)."""
        try:
            return cmds.nodeType(group) == "lodGroup" and not cmds.getAttr(f"{group}.useScreenHeightPercentage")
        except (RuntimeError, ValueError):
            return False

    @staticmethod
    def heights(group: str, count: int) -> List[float]:
        """*group*'s switch heights for *count* levels: a ``lodGroup``'s
        screen-height thresholds, else the default ladder -- a group switching
        by distance among them (:meth:`switches_by_distance`: a distance is no
        screen height). The cull is 0: a ``lodGroup`` states none (its last
        level draws however far)."""
        try:
            if cmds.nodeType(group) == "lodGroup" and cmds.getAttr(f"{group}.useScreenHeightPercentage"):
                values = cmds.getAttr(f"{group}.percentageThreshold") or []
                values = list(values[0]) if values and isinstance(values[0], (list, tuple)) else list(values)
                heights = ptk.LodChain.from_fbx_thresholds(values[: count - 1])
                if len(heights) == count:
                    ptk.LodChain.check_heights(heights)
                    return heights
        except (RuntimeError, ValueError):
            pass
        return ptk.LodChain.default_heights(count)

    @classmethod
    def export_record(cls, ctx) -> Optional[Any]:
        """The ``lods`` record for the export, or ``None`` when it ships no LOD
        group -- the ``ptk.SceneRecords.LODS`` producer (``FbxUtils.PRODUCERS``).
        Pure: it reads the groups under the export's scope and never writes.
        Each valid group is listed with the levels the write ships
        (``ctx.ships``) and its heights (:meth:`heights`); a group left with
        fewer than two levels ships as plain nodes and is not listed, and a
        group shipping some of its levels keeps their switches
        (``ptk.LodChain.kept_heights``). The record's Unity consumer builds one
        LODGroup per entry (Unity's own merges every level-named mesh of a file
        onto its root and drops the heights)."""
        if cmds is None:
            return None
        entries = ptk.LodChain.record_groups(
            cls.groups(list(ctx.scope) if ctx.scope else None), ctx.ships, cls.heights, note=ctx.note
        )
        if not entries:
            return None
        return ptk.SceneRecords.LODS.make({"groups": entries})

    # ------------------------------------------------------------ author
    #: What drives a transform over time besides its own keys: a key on an
    #: animation layer (its blend node sits between curve and plug), a
    #: constraint, an expression, a motion path.
    _DRIVERS = ("animCurve", "animBlendNodeBase", "constraint", "expression", "motionPath")

    @classmethod
    def ineligible(
        cls,
        mesh: str,
        levels: int = ptk.LodChain.DEFAULT_LEVELS,
        ratio: float = ptk.LodChain.DEFAULT_RATIO,
        *,
        targets: Any = None,
        unit: str = "percent",
    ) -> Optional[str]:
        """Why :meth:`generate` leaves *mesh* (a transform) alone, or None: a
        level is a static copy of it, so a skinned or blend-shaped mesh, an
        instanced one, one moving by its own drivers (keyed, layered,
        constrained, expression- or path-driven: what moves above it moves
        every level, which sits under the same parent), one holding other
        transforms, or one too light for a lower level (:meth:`generate`'s
        *levels* and *ratio*, or *targets* in *unit*) needs authored LODs; a
        referenced one is read-only (its levels are made in its own file).
        Twin of blendertk's."""
        reason = cls._unfit(mesh)
        if reason == "no mesh":
            return reason
        if ptk.LodChain.parse(mesh):
            return "a LOD level already"
        if reason is not None:
            return reason
        if not cls._level_goals(mesh, levels, ratio, targets, unit):
            return "too few triangles for a lower level"
        return None

    @classmethod
    def _unfit(cls, mesh: str) -> Optional[str]:
        """Why no level can be a static copy of *mesh* (a transform), or None
        (:meth:`ineligible` says the cases)."""
        shapes = cmds.listRelatives(mesh, shapes=True, type="mesh", noIntermediate=True, fullPath=True)
        if not shapes:
            return "no mesh"
        if cmds.referenceQuery(mesh, isNodeReferenced=True):
            return "referenced"  # read-only: it takes no level's name and no group
        history = cmds.listHistory(shapes, pruneDagObjects=True) or []
        if cmds.ls(history, type=("skinCluster", "blendShape")):
            return "skinned or with blend shapes"
        if len(cmds.listRelatives(shapes[0], allParents=True, fullPath=True) or []) > 1:
            return "instanced"
        if any(cmds.listConnections(mesh, source=True, destination=False, type=kind) for kind in cls._DRIVERS):
            return "animated"
        # After the drivers: a constraint is a DAG child of what it drives.
        if cmds.listRelatives(mesh, children=True, type="transform"):
            return "holds other nodes"
        return None

    @staticmethod
    def _level_goals(
        mesh: str,
        levels: int,
        ratio: float,
        targets: Any,
        unit: str,
        deviation: Any = ptk.MeshReduction.SHAPE_LIMIT,
        part_deviation: Any = None,
    ) -> List[tuple]:
        """What each level to make below *mesh* is asked to be
        (``ptk.LodChain.goals``: a triangle count as stated, else the ladder,
        or none, the max deviation it is held to and its part deviation)."""
        triangles = cmds.polyEvaluate(mesh, triangle=True)
        return ptk.LodChain.goals(
            triangles if isinstance(triangles, int) else 0,
            targets,
            unit,
            deviation=deviation,
            part_deviation=part_deviation,
            levels=levels,
            ratio=ratio,
        )

    @staticmethod
    def _reselect(held: Sequence[str]) -> None:
        """Select what *held* (``ls -selection -uuid``) names. By uuid, so a
        node renamed or moved since comes back and a deleted one is dropped;
        a component selection comes back as its components."""
        names = []
        for entry in held:
            uuid, dot, components = entry.partition(".")
            names.extend(f"{node}{dot}{components}" for node in cmds.ls(uuid, long=True))
        cmds.select(names, replace=True) if names else cmds.select(clear=True)

    @staticmethod
    def _chosen(objects) -> List[str]:
        """The transforms of *objects*, else of the selection; nothing for
        nothing."""
        chosen = objects if objects is not None else cmds.ls(selection=True)
        if not chosen:
            return []
        return cmds.ls(chosen, long=True, type="transform") or []

    @classmethod
    def _new_group(cls, name: str, parent: Optional[str]) -> str:
        """A ``lodGroup`` named *name* under *parent*, switching by :attr:`CAMERA`."""
        group = cmds.createNode("lodGroup", name=name, parent=parent, skipSelect=True)
        group = cmds.ls(group, long=True)[0]
        shapes = cmds.listRelatives(cls.CAMERA, shapes=True, fullPath=True) or []
        if shapes:
            cmds.connectAttr(f"{shapes[0]}.worldMatrix[0]", f"{group}.cameraMatrix")
            cmds.connectAttr(f"{shapes[0]}.focalLength", f"{group}.focalLength")
        cmds.setAttr(f"{group}.useScreenHeightPercentage", True)
        return group

    @staticmethod
    @CoreUtils.undoable
    def set_heights(group: str, heights: Sequence[float]) -> None:
        """Set *group*'s switch heights (one per level, the cull last; see
        ``ptk.LodChain``) as the ``lodGroup``'s screen-height thresholds; a
        ``lodGroup`` states no cull, so the last height is not kept. One undo
        step."""
        ptk.LodChain.check_heights(heights)
        cmds.setAttr(f"{group}.useScreenHeightPercentage", True)
        for index, percent in enumerate(ptk.LodChain.to_fbx_thresholds(heights)):
            cmds.setAttr(f"{group}.percentageThreshold[{index}]", percent)

    @classmethod
    @CoreUtils.undoable
    def create_group(
        cls,
        objects=None,
        name: Optional[str] = None,
        heights: Optional[Sequence[float]] = None,
    ) -> Optional[str]:
        """Group *objects* (the selection when ``None``), most detailed first,
        as the levels of one LOD group: each renamed ``<base>_LOD<n>``, parented
        (world placement kept) under a new ``lodGroup`` ``<base>`` beside the
        first. One undo step.

        Parameters:
            objects: The level transforms, LOD0 first.
            name: The base; default the first's base (``chair`` for
                ``chair_LOD0``) or its short name.
            heights: The switch heights; default ``ptk.LodChain.default_heights``.

        Returns:
            The group's path, or None for fewer than two objects.
        """
        levels = cls._chosen(objects)
        if len(levels) < 2:
            return None
        first = levels[0].rsplit("|", 1)[-1]
        parsed = ptk.LodChain.parse(first)
        base = name or (parsed[0] if parsed else first)
        parent = (cmds.listRelatives(levels[0], parent=True, fullPath=True) or [None])[0]
        uuids = cmds.ls(levels, uuid=True)
        for index, uuid in enumerate(uuids):  # first: frees <base> for the group
            cmds.rename(cmds.ls(uuid, long=True)[0], ptk.LodChain.level_name(base, index))
        group = cls._new_group(base, parent)
        for uuid in uuids:
            cmds.parent(cmds.ls(uuid, long=True)[0], group)
        cls.set_heights(group, heights or ptk.LodChain.default_heights(len(levels)))
        return cmds.ls(group, long=True)[0]

    #: The face angle under which a level's edge shades soft, where its
    #: normals are rebuilt (:meth:`_rebuild_normals`).
    NORMAL_ANGLE = 30.0

    @staticmethod
    def _normals_locked(mesh: str) -> bool:
        """Whether most of *mesh*'s normals are locked (an imported mesh)."""
        locks = cmds.polyNormalPerVertex(f"{mesh}.vtxFace[*][*]", query=True, freezeNormal=True) or []
        return 2 * sum(1 for lock in locks if lock) > len(locks)

    @classmethod
    def _rebuild_normals(cls, level: str) -> None:
        """Rebuild *level*'s normals from its own faces, soft under
        :attr:`NORMAL_ANGLE`: for a level reduced from a mesh whose normals
        are locked (:meth:`_normals_locked`). A locked normal cannot follow
        the faces a reduction leaves, and carried over it shades them in
        blotches (measured: up to an eighth of a level's area leaning over
        60 degrees off its face, none once rebuilt). Free normals are left
        as the reduction carries them, hard edges and all."""
        cmds.polyNormalPerVertex(level, unFreezeNormal=True)
        cmds.polySoftEdge(level, angle=cls.NORMAL_ANGLE, constructionHistory=False)

    @classmethod
    def _reduce_copy(cls, source: str, name: str, target: int, preserve: Dict[str, bool]) -> str:
        """A copy of *source* named *name*, reduced to *target* triangles,
        its normals as the reduction carries them (:meth:`_rebuild_normals`
        is for the levels kept: a trial's shading is never seen)."""
        # Renamed after, not ``duplicate -name``: that makes the name unique
        # scene-wide, so a namesake's levels numbered this one's on (LOD3, LOD4).
        # A DAG namesake is fine under another parent; a non-DAG one is not.
        (uuid,) = cmds.ls(cmds.duplicate(source, renameChildren=True)[0], uuid=True)
        cmds.rename(cmds.ls(uuid, long=True)[0], name)
        copy = cmds.ls(uuid, long=True)[0]
        if copy.rsplit("|", 1)[-1] != name:  # a non-DAG node (a shader, a set) holds it: names are global there
            cmds.delete(copy)
            raise ValueError(f"{name} names another node (not a transform); rename it to make this level.")
        # The Reduce procedure, as triangles (the module's opening says why):
        # a level is one reduction of it, and what it says of a trial is the chain's to say.
        EditUtils.decimate(
            [copy],
            target=max(int(target), ptk.MeshReduction.MIN_TARGET),
            unit="triangles",
            preserve_borders=preserve["borders"],
            preserve_hard_edges=preserve["hard_edges"],
            preserve_uv_borders=preserve["uv_borders"],
            preserve_quads=False,
            note=lambda _sentence: None,
        )
        if cmds.polyEvaluate(copy, triangle=True) != cmds.polyEvaluate(copy, face=True):
            cmds.polyTriangulate(copy, constructionHistory=False)  # a level is triangles, reduced or not
        return copy

    @staticmethod
    def _placed_copy(mesh: str) -> str:
        """A copy of *mesh*'s surface, standing where *mesh* stands in the
        world, under a transform of its own at the scene's root (never
        beside *mesh*: a ``lodGroup`` takes a new child as a level and adds
        it a threshold), the selection left as it is. A trial to measure,
        for its caller to delete."""
        shape = cmds.listRelatives(mesh, shapes=True, noIntermediate=True, fullPath=True)[0]
        holder = cmds.createNode("transform", name="lodPartTrial#", skipSelect=True)
        cmds.xform(holder, matrix=cmds.xform(mesh, query=True, matrix=True, worldSpace=True), worldSpace=True)
        copy = cmds.createNode("mesh", parent=holder, skipSelect=True)
        # The mesh's own space, placed by the holder (measured: worldMesh
        # into inMesh arrives in the mesh's own space too).
        cmds.connectAttr(f"{shape}.outMesh", f"{copy}.inMesh")
        cmds.polyEvaluate(copy, face=True)  # read once: the copy holds the surface after the wire goes
        cmds.disconnectAttr(f"{shape}.outMesh", f"{copy}.inMesh")
        return cmds.ls(holder, long=True)[0]

    @classmethod
    @CoreUtils.undoable
    def drop_broken_parts(
        cls,
        level: str,
        lod0: str,
        *,
        deviation: Optional[float] = None,
        part_deviation: float = ptk.MeshReduction.PART_LIMIT,
    ) -> Tuple[int, int]:
        """Remove from *level* the parts that no longer hold their own shape
        (``ptk.MeshReduction.broken_parts``). A part is a shell of *lod0* of its
        own (a wiper, a bolt, a panel of a combined mesh); one a reduction
        left as a sliver strays little of the mesh's size and most of its
        own, and the level reads better without it. Only a small part goes
        (one over a tenth of the mesh's size is made again instead,
        :meth:`_mend_parts`), and only where its remains show more than its
        absence would: a block set a little aside stays, whatever the
        level's limit allows, and so does a part that stands far off the
        rest or still closes another part's opening (a lamp in its socket),
        and one part always. Both meshes are read where they stand in the
        world. One undo step. Twin of blendertk's.

        Parameters:
            level: The level to remove them from.
            lod0: The mesh it was made from.
            deviation: The level's max deviation, as a percent of *lod0*'s
                size: how far another part's surface may stand once a part
                is gone (``ptk.MeshReduction.SHAPE_LIMIT`` where ``None``).
            part_deviation: How far a small part may stray from its own
                form in *lod0*, as a percent of the part's size.

        Returns:
            ``(parts, triangles)`` removed; ``(0, 0)`` when every part holds.
        """
        import numpy as np

        points0, rows0, _faces0 = Components.get_world_triangles([lod0])
        points1, rows1, faces1 = Components.get_world_triangles([level])

        def faces_of(mesh: str, triangles) -> List[str]:
            return cls._faces(mesh, faces1[np.asarray(triangles, dtype=np.int64)])

        def nearest(points, surface, without):
            if without is None:
                return Components.get_surface_distances(points, [lod0 if surface == "source" else level], triangles=True)
            trial = cls._placed_copy(level)  # the level without them: its faces are numbered as the level's
            try:
                cmds.delete(faces_of(trial, without))
                distances = Components.get_surface_distances(points, [trial])
            finally:
                cmds.delete(trial)
            return distances, np.full(len(distances), -1, dtype=np.int64)

        triangles, parts = ptk.MeshReduction.broken_parts(
            (points0, rows0), (points1, rows1), nearest, deviation=deviation, part_deviation=part_deviation
        )
        if not triangles:
            return 0, 0
        before = cmds.polyEvaluate(level, triangle=True)
        cmds.delete(faces_of(level, triangles))
        return parts, before - cmds.polyEvaluate(level, triangle=True)

    @staticmethod
    def _faces(mesh: str, faces) -> List[str]:
        """*faces* of *mesh* as component names, each run of numbers one
        name (``mesh.f[4:9]``): a part's faces are thousands in a few runs."""
        import numpy as np

        numbers = np.unique(np.asarray(faces, dtype=np.int64))
        if not len(numbers):
            return []
        breaks = np.flatnonzero(np.diff(numbers) > 1)
        starts, ends = np.r_[numbers[0], numbers[breaks + 1]], np.r_[numbers[breaks], numbers[-1]]
        return [f"{mesh}.f[{first}:{last}]" for first, last in zip(starts.tolist(), ends.tolist())]

    @staticmethod
    def _to_root(node: str) -> str:
        """*node* at the scene's root, standing where it stood, by its path."""
        if cmds.listRelatives(node, parent=True):
            node = cmds.parent(node, world=True)[0]
        return cmds.ls(node, long=True)[0]

    @classmethod
    def _mend_parts(cls, level: str, lod0: str, limit: float, preserve: Dict[str, bool]) -> Tuple[int, int]:
        """Make again each large part of *level* that strays past *limit* of
        its OWN size (``ptk.MeshReduction.strained_parts``): the part's LOD0
        form, alone, is reduced to the fewest triangles that hold *limit*
        (``ptk.MeshReduction.lightest``; whole where nothing lighter does) and
        takes the place of what the level kept of it
        (:meth:`_swap_parts`). Both meshes are read where they stand in the
        world. The selection is not kept (its callers put theirs back).
        Twin of blendertk's.

        Returns:
            ``(parts made again, triangles added)``; ``(0, 0)`` when every
            large part holds.
        """
        import numpy as np

        points0, rows0, faces0 = Components.get_world_triangles([lod0])
        points1, rows1, faces1 = Components.get_world_triangles([level])

        def nearest(points, surface, _without):
            return Components.get_surface_distances(points, [lod0 if surface == "source" else level], triangles=True)

        strained = ptk.MeshReduction.strained_parts((points0, rows0), (points1, rows1), nearest, deviation=limit)
        if not strained:
            return 0, 0
        before = cmds.polyEvaluate(level, triangle=True)
        every = np.arange(cmds.polyEvaluate(lod0, face=True))
        samples = ptk.MeshReduction.MEND_SAMPLES
        pieces: List[str] = []
        remains: List[int] = []
        try:
            for number, (of_lod0, of_level) in enumerate(strained):
                # The part's LOD0 form alone, where LOD0 stands: a copy of LOD0
                # (its materials with it) at the scene's root, its other faces gone.
                form = cls._to_root(cmds.duplicate(lod0, name="lodPartForm", renameChildren=True)[0])
                pieces.append(form)
                cmds.delete(cls._faces(form, np.setdiff1d(every, faces0[of_lod0])))
                spread = Components.get_surface_points([form], samples)

                def make(count, form=form, number=number):
                    return cls._reduce_copy(form, f"lodPartTrial{number}_{count}", count, preserve)

                def measure(made, form=form, spread=spread):
                    count = cmds.polyEvaluate(made, triangle=True)
                    strays = Components.get_surface_deviation(made, form, reference_points=spread, samples=samples)
                    return (count if isinstance(count, int) else None), strays

                whole = cmds.polyEvaluate(form, triangle=True)
                made, _count = ptk.MeshReduction.lightest(len(of_level), whole, limit, make, measure, cmds.delete)
                if made is None:  # nothing lighter holds: the part whole, in triangles as a level is
                    cmds.polyTriangulate(form, constructionHistory=False)
                else:
                    cmds.delete(form)
                    pieces[-1] = made
                remains.extend(faces1[of_level].tolist())
            cls._swap_parts(level, remains, pieces)
        finally:  # a trial that raised leaves its forms behind; a swap that ran took them
            stranded = [piece for piece in pieces if cmds.objExists(piece)]
            if stranded:
                cmds.delete(stranded)
        return len(strained), cmds.polyEvaluate(level, triangle=True) - before

    @classmethod
    def _swap_parts(cls, level: str, remains: Sequence[int], pieces: Sequence[str]) -> None:
        """*level* without its faces *remains*, and the meshes *pieces* (at
        the scene's root, standing where their part stands in the world) in
        their place: one mesh, under the level's own transform. The level
        stays the node it was (its name, place among its siblings,
        transform and pivots); its shape is the new mesh, by the old one's
        name, each face with the material it had."""
        import numpy as np

        (old,) = cmds.listRelatives(level, shapes=True, noIntermediate=True, fullPath=True)
        name = old.rsplit("|", 1)[-1]
        joined = list(pieces)
        if len(set(remains)) < cmds.polyEvaluate(level, face=True):  # something of the level stays
            stand = cls._to_root(cmds.duplicate(level, name="lodPartStand", renameChildren=True)[0])
            if remains:
                cmds.delete(cls._faces(stand, remains))
            joined.insert(0, stand)
        # Uniting reads the world, and the level's shape is in its own space:
        # each mesh is stood where the world's numbers are the level's own.
        inverse = np.linalg.inv(np.array(cmds.xform(level, query=True, matrix=True, worldSpace=True)).reshape(4, 4))
        for mesh in joined:
            placed = np.array(cmds.xform(mesh, query=True, matrix=True, worldSpace=True)).reshape(4, 4) @ inverse
            if np.allclose(placed, np.eye(4), atol=1e-9):
                placed = np.eye(4)  # a level stands where LOD0 does: to the digit
            cmds.xform(mesh, matrix=placed.reshape(-1).tolist(), worldSpace=True)
        united = joined[0]
        if len(joined) > 1:
            united = cmds.polyUnite(joined, constructionHistory=False, mergeUVSets=True, name="lodPartUnited")[0]
        united = cmds.ls(united, long=True)[0]
        (new,) = cmds.listRelatives(united, shapes=True, noIntermediate=True, fullPath=True)
        cmds.parent(new, level, shape=True, relative=True)
        cmds.delete(old)
        cmds.delete([node for node in [united, *joined] if cmds.objExists(node)])
        (shape,) = cmds.listRelatives(level, shapes=True, noIntermediate=True, fullPath=True)
        shape = cmds.ls(cmds.rename(shape, name), long=True)[0]
        engines = set(cmds.listConnections(shape, type="shadingEngine") or [])
        if len(engines) == 1:  # one material: the mesh whole, as it was, not face by face
            cmds.sets(shape, edit=True, forceElement=engines.pop())

    @classmethod
    def _reduce_levels(
        cls,
        lod0: str,
        base: str,
        goals: Sequence[tuple],
        preserve: Dict[str, bool],
        note: Optional[Callable[[str], Any]],
        first: int = 1,
        above: Optional[int] = None,
    ) -> int:
        """The levels below *lod0*: a reduced copy beside it for each of
        *goals* (:meth:`_level_goals`), each held to its max deviation from
        *lod0*'s shape, down to where the mesh reduces no further
        (``ptk.LodChain.descend``: a level that strays past its limit is
        made again at the lightest count that holds). The levels are
        numbered from *first*, under a level of *above* triangles that
        stands already (:meth:`rebuild`'s *keep*). What ended the chain goes
        to *note*, the log when ``None``. What every trial shares is asked
        of *lod0* once: its spread of points, and whether its normals are
        locked (the levels kept then have theirs rebuilt,
        :meth:`_rebuild_normals`). Goals that state no limit are not
        measured. Each level kept whose goal states a part deviation is left
        without the small parts that broke past it (:meth:`drop_broken_parts`);
        each level held to a limit has the large parts that strayed past it
        made again (:meth:`_mend_parts`). Each is said in one sentence.

        Returns:
            How many levels were made.
        """
        held = any(limit is not None for _count, limit, _part in goals)
        parted = any(part is not None for _count, _limit, part in goals)
        lod0_points = Components.get_surface_points([lod0], ptk.MeshReduction.DEVIATION_SAMPLES) if held else None

        def measure(level):
            count = cmds.polyEvaluate(level, triangle=True)
            strays = Components.get_surface_deviation(level, lod0, reference_points=lod0_points) if held else None
            return (count if isinstance(count, int) else None), strays

        dropped: Dict[int, Tuple[int, int]] = {}
        mended: Dict[int, Tuple[int, int]] = {}

        def finish(level, index, limit, part):
            if part is not None:
                removed = cls.drop_broken_parts(level, lod0, deviation=limit, part_deviation=part)
                if removed[0]:
                    dropped[index] = removed
            if limit is not None:
                again = cls._mend_parts(level, lod0, limit, preserve)
                if again[0]:
                    mended[index] = again
            if index not in dropped and index not in mended:
                return None
            count = cmds.polyEvaluate(level, triangle=True)
            return count if isinstance(count, int) else None

        locked = cls._normals_locked(lod0)
        triangles = cmds.polyEvaluate(lod0, triangle=True)
        kept = ptk.LodChain.descend(
            base,
            triangles if isinstance(triangles, int) else 0,
            goals,
            make=lambda index, count: cls._reduce_copy(lod0, ptk.LodChain.level_name(base, index), count, preserve),
            measure=measure,
            discard=cmds.delete,
            note=note or logger.warning,
            first=first,
            above=above,
            finish=finish if parted or held else None,
        )
        # A level finished as heavy as the one above was not kept: nothing is said of it.
        stand = range(first, first + len(kept))
        dropped, mended = ({index: told for index, told in found.items() if index in stand} for found in (dropped, mended))
        for sentence in (ptk.LodChain.left_out(base, dropped), ptk.LodChain.made_again(base, mended)):
            if sentence:
                (note or logger.info)(sentence)
        if locked:
            for level in kept:
                cls._rebuild_normals(level)
        return len(kept)

    @classmethod
    @CoreUtils.undoable
    def generate(
        cls,
        objects=None,
        levels: int = ptk.LodChain.DEFAULT_LEVELS,
        ratio: float = ptk.LodChain.DEFAULT_RATIO,
        preserve_borders: bool = True,
        preserve_hard_edges: bool = False,
        preserve_uv_borders: bool = False,
        *,
        heights: Optional[Sequence[float]] = None,
        targets: Any = None,
        unit: str = "percent",
        deviation: Any = ptk.MeshReduction.SHAPE_LIMIT,
        part_deviation: Any = None,
        note: Optional[Callable[[str], Any]] = None,
    ) -> List[str]:
        """Make a LOD group of each mesh in *objects* (the selection when
        ``None``): the mesh becomes ``<name>_LOD0`` under a new ``lodGroup``
        ``<name>`` (at identity where its parent space was; it keeps its own
        transform) and each lower level a reduced copy beside it, half the
        last's triangles by default (``ptk.LodChain.ladder``), stopping above
        the floor. A mesh :meth:`ineligible` names is skipped and said (a
        level is a static copy: a skinned, animated or instanced mesh needs
        authored LODs). No level that breaks the mesh is kept: each is
        measured against LOD0 (``Components.get_surface_deviation``), and one that strays past
        its max deviation (*deviation*) is made again at the lightest count
        that holds; the counts under it would stray further, so it is the
        last unless a lower level is held to a looser limit. A mesh also
        reduces no further than its pieces allow: the first level that lands
        over its count is its last (``ptk.LodChain.landed``), and a mesh no
        level can be made of is left as it was. One undo step.

        Parameters:
            objects: The meshes; the selection when ``None``.
            levels: Levels in all, LOD0 included (the ladder).
            ratio: Each level's share of the last's triangles (the ladder).
            preserve_borders: Hold open borders (an open mesh loses its
                outline without it).
            preserve_hard_edges: Hold hard edges. Off by default: the level
                strays further at the same count, most where every edge is
                hard (measured on such a mesh at a tenth of its triangles:
                five times as far).
            preserve_uv_borders: Hold UV borders. Off by default: on meshes
                cut into many UV shells the UVs slip a third less and the
                shape strays about twice as far (measured on production
                meshes).
            heights: The switch heights; default ``ptk.LodChain.default_heights``.
            targets: Each lower level's target, LOD1's first, in place of the
                ladder (``ptk.LodChain.goals``): a mesh lighter than a
                stated count gets the levels below it. Or
                ``ptk.LodChain.LIGHTEST``: no count, each level the lightest
                that stays within its max deviation, one level per
                *deviation* stated.
            unit: What *targets* state: ``"percent"`` of LOD0's triangles or
                ``"triangles"``.
            deviation: The max deviation each level is held to, as a percent
                of LOD0's size (``ptk.LodChain.check_deviation``): one for
                every level, or one per level. A large part of a combined mesh is held to
                it too, of the part's own size: one a level left past it is
                made again on its own from LOD0 (:meth:`_mend_parts`), so a
                level can hold more triangles than asked. ``None``: no level
                is held or measured, and each stands at the count asked.
            part_deviation: How far a small part of a combined mesh may
                stray from its own form, as a percent of the PART's size
                (``ptk.MeshReduction.PART_LIMIT``), one for every level or
                one per level (``ptk.LodChain.check_part_deviation``): each
                level is left without the small parts past its own
                (:meth:`drop_broken_parts`), so it can hold fewer triangles
                than asked. ``None``: every part stays.
            note: Where each sentence goes that says a level is not what was
                asked (its parts left out too), or why a mesh's chain ended
                short; the log when ``None``.

        Returns:
            The groups made, by path.

        Raises:
            ValueError: *targets*, *deviation* or *part_deviation* are out
                of range or out of order; nothing is changed.
        """
        ptk.LodChain.check_goals(targets, unit, deviation, levels, part_deviation)
        preserve = {"borders": preserve_borders, "hard_edges": preserve_hard_edges, "uv_borders": preserve_uv_borders}
        meshes: List[str] = []
        skipped: Dict[str, List[str]] = {}
        for candidate in cls._chosen(objects):
            reason = cls.ineligible(candidate, levels, ratio, targets=targets, unit=unit)
            if reason is None:
                meshes.append(candidate)
            elif reason != "no mesh":
                skipped.setdefault(reason, []).append(candidate.rsplit("|", 1)[-1])
        for reason, names in skipped.items():
            logger.info("Create LODs left %d mesh(es) alone (%s): %s", len(names), reason, ", ".join(sorted(names)))
        held = cmds.ls(selection=True, uuid=True)  # by uuid: the meshes are renamed
        made = []
        try:
            for mesh in meshes:
                goals = cls._level_goals(mesh, levels, ratio, targets, unit, deviation, part_deviation)
                if not goals:
                    continue
                base = mesh.rsplit("|", 1)[-1]
                parent = (cmds.listRelatives(mesh, parent=True, fullPath=True) or [None])[0]
                beside = (
                    cmds.listRelatives(parent, children=True, fullPath=True)
                    if parent
                    else cmds.ls(assemblies=True, long=True)
                ) or []
                place = beside.index(mesh) if mesh in beside else None
                # By uuid from here: a short name can match a namesake elsewhere.
                (uuid,) = cmds.ls(mesh, uuid=True)
                cmds.rename(mesh, ptk.LodChain.level_name(base, 0))
                group = cls._new_group(base, parent)
                # The group sits at identity in the mesh's parent space: relative
                # keeps its local transform to the digit (absolute re-derives it).
                cmds.parent(cmds.ls(uuid, long=True)[0], group, relative=True)
                lod0 = cmds.ls(uuid, long=True)[0]
                kept = cls._reduce_levels(lod0, base, goals, preserve, note)
                if not kept:  # it reduces no further: the mesh goes back as it stood
                    cmds.parent(lod0, parent, relative=True) if parent else cmds.parent(lod0, world=True, relative=True)
                    cmds.delete(group)
                    cmds.rename(cmds.ls(uuid, long=True)[0], base)
                    if place is not None:  # among its siblings too: a moved node comes back last
                        cmds.reorder(cmds.ls(uuid, long=True)[0], front=True)
                        cmds.reorder(cmds.ls(uuid, long=True)[0], relative=place)
                    continue
                cls.set_heights(group, ptk.LodChain.fit_heights(heights, kept + 1))
                made.append(cmds.ls(group, long=True)[0])
        finally:  # a copy's duplicate and cleanup select it; the user's selection comes back
            cls._reselect(held)
        return made

    @classmethod
    @CoreUtils.undoable
    def rebuild(
        cls,
        objects=None,
        levels: int = ptk.LodChain.DEFAULT_LEVELS,
        ratio: float = ptk.LodChain.DEFAULT_RATIO,
        preserve_borders: bool = True,
        preserve_hard_edges: bool = False,
        preserve_uv_borders: bool = False,
        *,
        targets: Any = None,
        unit: str = "percent",
        deviation: Any = ptk.MeshReduction.SHAPE_LIMIT,
        part_deviation: Any = None,
        keep: int = 0,
        note: Optional[Callable[[str], Any]] = None,
    ) -> List[str]:
        """Remake the lower levels of each LOD group in *objects* (the
        selection when ``None``; a chosen level names its group) from its
        LOD0, as :meth:`generate` makes them: for new targets, or after LOD0
        was edited. The levels below LOD0 (below the first *keep* of them)
        go and reduced copies of LOD0 take their place; the levels left
        switch where they did, and a level added switches halfway to the
        cull (``ptk.LodChain.fit_heights``); a group switching by camera
        distance stays so. Only a group that was chosen is rebuilt, never
        the ones below a chosen node. A group held in ``LOD_<n>`` containers
        (:meth:`conform` it first), with no LOD0, with fewer levels than
        *keep*, or whose LOD0 no level can be copied from
        (:meth:`ineligible`) is left and said; so is one whose LOD0 reduces
        to no lighter level, which keeps the levels it had. One undo step.

        Parameters:
            objects: The groups, or levels of them; the selection when ``None``.
            levels: Levels in all, LOD0 included (the ladder).
            ratio: Each level's share of the last's triangles (the ladder).
            preserve_borders: Hold open borders.
            preserve_hard_edges: Hold hard edges (:meth:`generate`).
            preserve_uv_borders: Hold UV borders (:meth:`generate`).
            targets: Each lower level's target, in place of the ladder, or
                ``ptk.LodChain.LIGHTEST`` (:meth:`generate`).
            unit: What *targets* state: ``"percent"`` or ``"triangles"``.
            deviation: The max deviation each level is held to
                (:meth:`generate`).
            part_deviation: How far a small part of a combined mesh may
                stray before a level is left without it (:meth:`generate`).
            keep: How many levels under LOD0 stand as they are, a level
                modeled by hand among them: only the ones below are remade,
                and *targets* (of LOD0 still) state the levels after them.
                Levels are added below a group's own this way.
            note: Where each sentence goes that says a level is not what was
                asked, or why a group's chain ended short; the log when
                ``None``.

        Returns:
            The groups rebuilt, by path.

        Raises:
            ValueError: *targets*, *deviation* or *part_deviation* are out
                of range or out of order; nothing is changed.
        """
        ptk.LodChain.check_goals(targets, unit, deviation, levels, part_deviation)
        keep = max(int(keep), 0)
        preserve = {"borders": preserve_borders, "hard_edges": preserve_hard_edges, "uv_borders": preserve_uv_borders}
        chosen: List[str] = []
        for path in cls._chosen(objects):
            parent = (cmds.listRelatives(path, parent=True, fullPath=True) or [None])[0]
            chosen.append(parent if parent and ptk.LodChain.parse(path) else path)
        rows = [row for row in cls.groups(list(dict.fromkeys(chosen))) if row["node"] in chosen] if chosen else []
        left: Dict[str, List[str]] = {}
        held = cmds.ls(selection=True, uuid=True)  # by uuid: levels are deleted and made
        rebuilt = []
        try:
            for row in rows:
                lod0 = row["nodes"][0]
                if row["form"] != "names":
                    reason = "held in LOD_<n> containers: conform it first"
                elif lod0 is None:
                    reason = "no LOD0"
                elif len(row["nodes"]) <= keep or None in row["nodes"][: keep + 1]:
                    reason = f"fewer than {keep} levels under LOD0 to keep"
                else:
                    reason = cls._unfit(lod0)
                goals = (
                    cls._level_goals(lod0, levels, ratio, targets, unit, deviation, part_deviation)
                    if reason is None
                    else []
                )
                if reason is None and not goals:
                    reason = "too few triangles for a lower level"
                if reason is not None:
                    left.setdefault(reason, []).append(row["base"])
                    continue
                node = row["node"]
                by_distance = cls.switches_by_distance(node)
                above = cmds.polyEvaluate(row["nodes"][keep], triangle=True) if keep else None
                # The levels it has step aside, their names freed, until new ones
                # stand: a LOD0 that reduces to no lighter level keeps them.
                old = cmds.ls([level for level in row["nodes"][keep + 1 :] if level], uuid=True)
                names = [cmds.ls(uuid)[0].rsplit("|", 1)[-1] for uuid in old]
                for uuid in old:
                    cmds.rename(cmds.ls(uuid, long=True)[0], "lodLevelReplaced#")
                kept = cls._reduce_levels(
                    lod0,
                    row["base"],
                    goals,
                    preserve,
                    note,
                    keep + 1,
                    above if isinstance(above, int) else None,
                )
                if kept and old:
                    cmds.delete(cmds.ls(old, long=True))
                for uuid, name in zip(old, names) if not kept else ():
                    cmds.rename(cmds.ls(uuid, long=True)[0], name)
                # Put back, not left: a lodGroup rewrites its percent thresholds
                # as children go and come (measured: 60, 20 read 50.06, 24.2
                # after its levels were remade). Its distances stay.
                cls.set_heights(
                    node, ptk.LodChain.fit_heights(row["heights"], keep + kept + 1) if kept else row["heights"]
                )
                if by_distance:
                    cmds.setAttr(f"{node}.useScreenHeightPercentage", False)
                if kept:
                    rebuilt.append(node)
        finally:  # a copy's duplicate and cleanup select it; the user's selection comes back
            cls._reselect(held)
        for reason, names in left.items():
            logger.info("Rebuild Levels left %d group(s) alone (%s): %s", len(names), reason, ", ".join(sorted(names)))
        return rebuilt

    @classmethod
    @CoreUtils.undoable
    def add_levels(
        cls,
        group: str,
        count: int = 1,
        *,
        deviation: Any = ptk.MeshReduction.SHAPE_LIMIT,
        part_deviation: Any = None,
        note: Optional[Callable[[str], Any]] = None,
        **switches,
    ) -> List[str]:
        """Add *count* levels below the ones the LOD group *group* has: each
        at half the triangles of the level above it, reduced from LOD0 as
        :meth:`rebuild` makes levels and held to *deviation*
        (``ptk.LodChain.goals_to_add``); the levels it has stand as they
        are, and each level added switches halfway to the cull. One undo
        step. Twin of blendertk's.

        Parameters:
            group: The group's node.
            count: How many levels to add.
            deviation: The max deviation the added levels are held to
                (:meth:`generate`); of one per level, the last.
            part_deviation: Their part deviation (:meth:`generate`); of
                one per level, the last.
            note: Where each sentence goes that says a level is not what was
                asked, or that fewer levels fit than were asked; the log
                when ``None``.
            **switches: :meth:`rebuild`'s (``preserve_borders``,
                ``preserve_hard_edges``, ``preserve_uv_borders``).

        Returns:
            The group, by path, in a list; empty where LOD0 reduces to no
            lighter level (:meth:`rebuild`).

        Raises:
            ValueError: *group* is no group of named levels, each present;
                *count* is below 1 or past what a group holds; its last
                level has too few triangles for another; or *deviation* or
                *part_deviation* is out of range. Nothing is changed.
        """
        path = (cmds.ls(group, long=True) or [None])[0]
        row = next((row for row in cls.groups([path]) if row["node"] == path), None) if path else None
        if row is None or row["form"] != "names" or None in row["nodes"]:
            raise ValueError(f"{group} is no LOD group of named levels, each present.")
        goals = ptk.LodChain.goals_to_add(
            row["triangles"], count, deviation, part_deviation=part_deviation, name=row["base"], note=note
        )
        return cls.rebuild([path], note=note, **goals, **switches)

    @classmethod
    @CoreUtils.undoable
    def remove_levels(cls, group: str, levels: Sequence[int]) -> List[str]:
        """Remove the levels numbered *levels* (LOD1 is 1) from the LOD
        group *group*: they are deleted, the levels below move up a number,
        and each level left switches where it did (a level takes with it the
        switch it came in at, ``ptk.LodChain.drop_levels``); a group
        switching by camera distance stays so. One undo step. Twin of
        blendertk's.

        Parameters:
            group: The group's node.
            levels: The levels to remove, by number.

        Returns:
            The levels left, by path, LOD0 first.

        Raises:
            ValueError: *group* is no group of named levels, each present; a
                level named is LOD0 or none of its own; or no level would be
                left under LOD0. Nothing is changed.
        """
        path = (cmds.ls(group, long=True) or [None])[0]
        row = next((row for row in cls.groups([path]) if row["node"] == path), None) if path else None
        if row is None or row["form"] != "names" or None in row["nodes"]:
            raise ValueError(f"{group} is no LOD group of named levels, each present.")
        heights = ptk.LodChain.drop_levels(row["heights"], levels)
        gone = {int(level) for level in levels}
        by_distance = cls.switches_by_distance(path)
        left = cmds.ls([level for index, level in enumerate(row["nodes"]) if index not in gone], uuid=True)
        cmds.delete([level for index, level in enumerate(row["nodes"]) if index in gone])
        for index, uuid in enumerate(left):  # upward: each name was freed by the level before
            name = ptk.LodChain.level_name(row["base"], index)
            node = cmds.ls(uuid, long=True)[0]
            if node.rsplit("|", 1)[-1] != name:
                cmds.rename(node, name)
        cls.set_heights(path, heights)
        if by_distance:
            cmds.setAttr(f"{path}.useScreenHeightPercentage", False)
        return cmds.ls(left, long=True)

    @classmethod
    @CoreUtils.undoable
    def conform(cls, objects=None) -> List[str]:
        """Turn the ``LOD_<n>`` container groups among *objects* (Maya's Generate
        LOD Meshes) into the convention, which Unity reads: each container's
        one mesh moves up beside it as ``<mesh>_LOD<n>`` and the emptied
        container goes; a container holding several meshes is renamed
        ``<group>_LOD<n>`` instead (a level that is a subtree). One undo step.

        Returns:
            The groups conformed, by path.
        """
        conformed = []
        for group in cls.groups(objects):
            if group["form"] != "containers" or group["issues"]:
                continue
            holder = group["parent"]
            for index, container in enumerate(group["levels"]):
                inside = cmds.listRelatives(container, children=True, type="transform", fullPath=True) or []
                if len(inside) == 1:
                    name = ptk.LodChain.level_name(inside[0].rsplit("|", 1)[-1], index)
                    moved = cmds.parent(inside[0], holder)[0]
                    cmds.rename(f"{holder}|{moved.rsplit('|', 1)[-1]}", name)
                    cmds.delete(container)
                else:
                    cmds.rename(container, ptk.LodChain.level_name(holder.rsplit("|", 1)[-1], index))
            conformed.append(holder)
        return conformed
