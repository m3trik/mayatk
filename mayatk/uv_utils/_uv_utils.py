# !/usr/bin/python
# coding=utf-8
import contextlib
import uuid
from typing import Dict, Iterator, List, Optional, Sequence, Tuple, Union
from dataclasses import dataclass, field

try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:
    pass
import pythontk as ptk

# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.components import Components
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.node_utils._node_utils import NodeUtils


UvSnapshot = Tuple[str, str, str]  # (shape_path, original_set_name, snapshot_set_name)


@dataclass
class UnfoldResult:
    """What a :meth:`UvUtils.unfold_uvs` run did.

    ``unfolded`` holds the meshes unfolded; ``repaired`` the ``{"total",
    "fixed", "remaining"}`` counts of a non-manifold repair that ran first;
    ``blocked`` what stopped the unfold -- ``"geometry"`` or ``"uvs"`` -- with
    ``components`` the problem components, left selected. Truthy when a mesh
    unfolded.
    """

    unfolded: List = field(default_factory=list)
    repaired: Optional[dict] = None
    blocked: Optional[str] = None
    components: List = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.unfolded)


class UvUtils(ptk.HelpMixin):
    #: Stamped into every snapshot set's name (:meth:`snapshot_uv_sets`). A
    #: snapshot outlives its op only when the run dies, so one carrying
    #: another session's stamp is a leftover no running op can own.
    _SNAPSHOT_SESSION = uuid.uuid4().hex[:6]

    #: The :meth:`pack_uvs` options each packer honors beyond the shared ones
    #: (``map_size``, ``udim``, ``coverage``, ``preserve_3d``): a panel offers,
    #: and sends, an option only while the chosen packer takes it. ``"standard"``
    #: is the host's own packer (u3dLayout here). Twin of blendertk's.
    PACK_ENGINES = {
        "standard": (
            "pre_rotate",
            "rotate_step",
            "rotate_min",
            "rotate_max",
            "mutations",
            "scale_mode",
            "tiles",
            "skip_instances",
        ),
        "xatlas": ("rotate", "brute_force", "skip_instances"),
    }

    @staticmethod
    def calculate_uv_padding(
        map_size: int, normalize: bool = False, factor: int = 256
    ) -> float:
        """The texture gutter for a given map size — Maya-side name for the ecosystem rule.

        Delegates to :meth:`pythontk.MathUtils.calculate_uv_padding` (the primitive is
        pure ratio math, so it lives at the bottom of the stack and blendertk mirrors
        this same name over the same rule). Every packer here feeds from it — the
        ``u3dLayout`` ``shellSpacing`` / ``tileMargin`` pair and the RizomUV bridge's
        derived ``ZomPack`` gutter — so a map packed one way keeps its gutter when
        repacked another.

        Parameters:
        map_size (int): The size of the map for which to calculate UV padding, typically the width or height in pixels.
        normalize (bool): If True, returns the padding as a normalized value. Default is False.
        factor (int): The factor by which to divide the map size to calculate the padding. Default is 256.

        Returns:
        float: The calculated padding in pixels or normalized units.

        Expected Output:
        - For a 1024 pixel map: 4.0 pixels of padding or 0.00390625 if normalized
        - For a 2048 pixel map: 8.0 pixels of padding or 0.00390625 if normalized
        - For a 4096 pixel map: 16.0 pixels of padding or 0.00390625 if normalized
        - For a 8192 pixel map: 32.0 pixels of padding or 0.00390625 if normalized

        Example:
            calculate_uv_padding(4096, normalize=True)
        0.00390625
        """
        return ptk.MathUtils.calculate_uv_padding(
            map_size, normalize=normalize, factor=factor
        )

    @staticmethod
    def udim_to_tile(udim: int) -> Tuple[int, int]:
        """UDIM tile number to its (u, v) tile offset — Maya-side name for the
        ecosystem rule.

        Delegates to :meth:`pythontk.MathUtils.udim_to_tile` (pure integer
        math, so it lives at the bottom of the stack). Every packer here
        anchors from it — the Pack tool's ``u3dLayout`` pack box and the
        xatlas path's placement — so a tile means the same thing everywhere.

        Parameters:
            udim (int): UDIM tile number, e.g. 1001.

        Returns:
            tuple: ``(u, v)`` integer tile offsets (the tile's bottom-left
            corner in UV units).
        """
        return ptk.MathUtils.udim_to_tile(udim)

    @staticmethod
    @CoreUtils.undoable
    def orient_shells(objects, to_edge: bool = False) -> int:
        """Rotate UV shells to run parallel with the most adjacent U or V axis of their bounding box.

        Parameters:
            objects (str/obj/list): Polygon mesh objects and/or components.
            to_edge (bool): Orient each shell so its selected edge runs along U or
                V instead (Maya's ``texOrientEdge``); *objects* must hold edges.

        Returns:
            int: The meshes oriented (``to_edge``: the edges oriented to); 0 when
            the input holds none.
        """
        objects = CoreUtils.as_strings(objects)
        if not objects:
            return 0
        if to_edge:
            edges = cmds.filterExpand(objects, selectionMask=32) or []
            if edges:
                UvUtils._run_on_selection(edges, "texOrientEdge")
            return len(edges)
        meshes = cmds.ls(objects, objectsOnly=True, long=True) or []
        for obj in meshes:
            # filter components for only this object.
            obj_compts = [
                i
                for i in objects
                if obj in (cmds.ls(i, objectsOnly=True, long=True) or [])
            ]
            cmds.polyLayoutUV(
                obj_compts,
                flipReversed=0,
                layout=0,
                layoutMethod=1,
                percentageSpace=0.2,
                rotateForBestFit=3,
                scale=0,
                separate=0,
            )
        return len(meshes)

    @staticmethod
    @CoreUtils.undoable
    def move_to_uv_space(objects, u, v, relative=True):
        """Move objects to the given u and v coordinates, as one undo step
        (the pins' lift and restore inside it).

        Parameters:
            objects (str/obj/list): The object(s) to move.
            u (int): u coordinate.
            v (int): v coordinate.
            relative (bool): Move relative or absolute.
        """

        objects = CoreUtils.as_strings(objects)
        # Convert the objects to UVs. No `from*` filter, so any input type
        # resolves — a `fromFace` filter silently drops a UV/edge/vertex
        # selection, which made the move a no-op for those (and would desync
        # the caller's bounds from what actually moves).
        uvs = cmds.polyListComponentConversion(objects, toUV=True) or []
        uvs = cmds.ls(uvs, flatten=True) or []

        # Move the UVs to the given u and v coordinates, pins and all: a
        # pinned UV refuses polyEditUV, and its shell would tear.
        with UvUtils.pins_lifted(uvs):
            cmds.polyEditUV(uvs, u=u, v=v, relative=relative)

    @staticmethod
    def _flat_uvs(objects) -> List[str]:
        """*objects* (objects and/or components) as their flattened UV components."""
        objects = CoreUtils.as_strings(objects)
        if not objects:
            return []
        uvs = cmds.polyListComponentConversion(objects, toUV=True) or []
        return cmds.ls(uvs, flatten=True) or []

    @staticmethod
    def _run_on_selection(items, command: str) -> None:
        """Run the MEL *command* with *items* as the selection, then restore the
        user's: Maya's UV-toolkit procedures (``texStraightenUVs``, ``alignUV``,
        ...) read their input off the selection."""
        with CoreUtils.preserved_selection():
            cmds.select(items, replace=True)
            mel.eval(command)

    @classmethod
    def _uv_tool(cls, objects, command: str) -> int:
        """Run the UV-toolkit MEL *command* on *objects*, selected as given.

        Returns:
            int: The UVs *objects* hold; 0 when none (nothing ran).
        """
        uvs = cls._flat_uvs(objects)
        if uvs:
            cls._run_on_selection(CoreUtils.as_strings(objects), command)
        return len(uvs)

    @classmethod
    @CoreUtils.undoable
    def rotate_uvs(cls, objects, angle: float) -> int:
        """Rotate the UVs of *objects* by *angle* degrees, counter-clockwise, about
        their shared centroid (the mean of their positions), as one undo step.

        Parameters:
            objects (str/obj/list): Object(s), faces, or UVs.
            angle (float): Degrees; a negative angle turns clockwise.

        Returns:
            int: The UVs rotated; 0 when the input resolves to none.
        """
        uvs = cls._flat_uvs(objects)
        if not uvs:
            return 0
        coords = [cmds.polyEditUV(uv, query=True, uValue=True, vValue=True) for uv in uvs]
        pivot_u = sum(c[0] for c in coords) / len(coords)
        pivot_v = sum(c[1] for c in coords) / len(coords)
        with cls.pins_lifted(uvs):
            for uv in uvs:
                cmds.polyEditUV(
                    uv, pivotU=pivot_u, pivotV=pivot_v, angle=angle, relative=True
                )
        return len(uvs)

    @classmethod
    @CoreUtils.undoable
    def straighten_uvs(
        cls, objects, u: bool = True, v: bool = True, angle: float = 30.0
    ) -> int:
        """Straighten the UV edges of *objects* lying within *angle* degrees of
        horizontal (*u*) and/or vertical (*v*) -- Maya's ``texStraightenUVs``.

        Parameters:
            objects (str/obj/list): UV edges, UVs, faces or meshes.
            u (bool): Straighten the near-horizontal edges.
            v (bool): Straighten the near-vertical edges.
            angle (float): The tolerance, in degrees.

        Returns:
            int: The UVs it ran on; 0 when neither axis is on or the input
            holds no UVs.
        """
        axis = "UV" if u and v else "U" if u else "V" if v else ""
        if not axis:
            return 0
        return cls._uv_tool(objects, f'texStraightenUVs "{axis}" {float(angle)}')

    @classmethod
    @CoreUtils.undoable
    def straighten_uv_shells(cls, objects) -> int:
        """Straighten each UV shell of *objects* into a grid by unfolding it around
        a selected UV's edge loop -- Maya's ``texStraightenShell``.

        Returns:
            int: The UVs it ran on; 0 when the input holds none.
        """
        return cls._uv_tool(objects, "texStraightenShell")

    @classmethod
    @CoreUtils.undoable
    def distribute_uv_shells(
        cls, objects, axis: str = "u", spacing: float = 0.0
    ) -> int:
        """Lay the UV shells of *objects* out in a row -- Maya's
        ``texDistributeShells``: rightward along U, downward along V, *spacing*
        (UV units) between neighbors, from the selection's center.

        Returns:
            int: The UVs it ran on; 0 when the input holds none.
        """
        direction = "right" if str(axis).lower() == "u" else "down"
        # Fixed notation, not repr: MEL parses the literal, and a small enough
        # float would reach it as `1.9e-06`.
        return cls._uv_tool(
            objects, f'texDistributeShells 0 {float(spacing):.9f} "{direction}" {{}}'
        )

    @classmethod
    @CoreUtils.undoable
    def align_uvs(cls, objects, axis: str = "u", mode: str = "avg") -> int:
        """Align the UVs of *objects* -- Maya's Align UVs: ``"min"`` / ``"max"`` /
        ``"avg"`` set every UV's U (*axis* ``"u"``) or V to the selection's min /
        max / center; ``"linear"`` lines them up between their two end points
        (*axis* ignored). With the UV Shell selection type active, whole shells
        align instead (``texAlignShells``), as Maya's own buttons do.

        Returns:
            int: The UVs aligned; 0 when the input holds none.
        """
        uvs = cls._flat_uvs(objects)
        if not uvs:
            return 0
        action = "linear" if mode == "linear" else f"{mode}{str(axis).upper()}"
        if cmds.selectType(query=True, meshUVShell=True):
            command = f'texAlignShells {action} {{}} ""'
        elif mode == "linear":
            command = "texLinearAlignUVs"
        else:
            command = f'alignUV "{action}"'
        cls._run_on_selection(uvs, command)
        return len(uvs)

    @classmethod
    @CoreUtils.undoable
    def gather_uv_shells(cls, objects) -> int:
        """Gather the UV shells of *objects* back into the 0-1 tile -- Maya's
        ``texGatherShells`` (the UV Editor's Gather Shells).

        Returns:
            int: The UVs it ran on; 0 when the input holds none.
        """
        return cls._uv_tool(objects, "texGatherShells")

    @classmethod
    @CoreUtils.undoable
    def randomize_uv_shells(cls, objects, seed: Optional[int] = None) -> int:
        """Randomly offset the UV shells of *objects* -- Maya's Randomize Shells,
        with the user's Randomize options. An int *seed* seeds MEL's ``rand``
        first, so a seed repeats its result; ``None`` leaves it unseeded.

        Returns:
            int: The UVs it ran on; 0 when the input holds none.
        """
        command = "performTextureViewRandomizeShellsOptions 0"
        if seed is not None:
            command = f"seed {int(seed)}; {command}"
        return cls._uv_tool(objects, command)

    @staticmethod
    def get_uv_bounds(objects) -> Optional[Tuple[float, float, float, float]]:
        """The UV-space bounding box of *objects*, as one box over the whole input.

        Parameters:
            objects (str/obj/list): Object(s), faces, or UVs.

        Returns:
            tuple: ``(u_min, v_min, u_max, v_max)``, or None when the input
            resolves to no UVs.
        """
        objects = CoreUtils.as_strings(objects)
        # Deliberately NOT flattened: polyEvaluate reads ranged components fine,
        # and flattening would materialize one string per UV — the move pad calls
        # this on every arrow press.
        uvs = cmds.polyListComponentConversion(objects, toUV=True) or []
        if not uvs:
            return None

        # polyEvaluate returns ((u_min, u_max), (v_min, v_max)), unioned over
        # every object in the input.
        (u_min, u_max), (v_min, v_max) = cmds.polyEvaluate(
            uvs, boundingBoxComponent2d=True
        )
        return (u_min, v_min, u_max, v_max)

    @staticmethod
    def get_uv_triangles(shape: str, uv_set: Optional[str] = None, faces=None):
        """``(N, 3, 2)`` array of *shape*'s UV-space triangles for *uv_set*.

        The raw geometry of a UV layout -- every polygon fan-triangulated over
        its ASSIGNED UVs -- so the result describes exactly the area the layout
        occupies. Pair it with
        :meth:`pythontk.ImgUtils.rasterize_uv_triangles` to turn a layout into
        a per-texel coverage mask (which texels a bake actually owns), or use
        it directly for UV area / overlap math.

        Fan triangulation over the assigned UVs is deliberate.
        ``MFnMesh.getTriangles`` triangulates concave faces properly but
        indexes VERTICES, and a vertex carries one position for every UV shell
        meeting at it -- so it cannot express a seam, and a lightmap layout is
        nothing but seams. The cost is that a concave n-gon can contribute a
        sliver outside its own outline; for a coverage consumer that is a
        slightly generous mask, never a missing texel.

        Parameters:
            shape: Mesh shape, or a transform (its shape is resolved).
            uv_set: UV set name. The mesh's current set when omitted.
            faces: Polygon indices: only their triangles (part of a layout).
                Every polygon when omitted.

        Returns:
            ``(N, 3, 2)`` float array of ``(u, v)`` corners; ``(0, 3, 2)`` when
            the set has no assigned UVs.
        """
        import maya.api.OpenMaya as om
        import numpy as np

        empty = np.zeros((0, 3, 2), dtype=float)
        shape = NodeUtils.get_shape(shape) or shape
        selection = om.MSelectionList()
        selection.add(str(shape))
        mesh = om.MFnMesh(selection.getDagPath(0))

        name = uv_set or mesh.currentUVSetName()
        us, vs = mesh.getUVs(name)
        counts, uv_ids = mesh.getAssignedUVs(name)
        if not len(uv_ids):
            return empty
        offsets, of_face = UvUtils._fan_offsets(counts)
        if faces is not None:
            offsets = offsets[np.isin(of_face, np.asarray(list(faces), dtype=np.int64))]
        if not len(offsets):
            return empty

        uvs = np.stack(
            [np.asarray(us, dtype=float), np.asarray(vs, dtype=float)], axis=1
        )
        return uvs[np.asarray(uv_ids, dtype=np.int64)[offsets]]

    #: A file node's placement, each attribute at the value that reads its map one to one.
    _PLAIN_PLACEMENT = {
        "repeatU": 1.0, "repeatV": 1.0, "offsetU": 0.0, "offsetV": 0.0, "rotateUV": 0.0,
        "coverageU": 1.0, "coverageV": 1.0, "translateFrameU": 0.0, "translateFrameV": 0.0,
        "rotateFrame": 0.0, "mirrorU": 0.0, "mirrorV": 0.0, "stagger": 0.0,
    }  # fmt: skip

    @classmethod
    def get_texture_footprint(cls, path: str, faces: Optional[Sequence[str]] = None) -> tuple:
        """The part of the map at *path* that *faces* read, as UV triangles: what a change to the map limited
        to a mesh, or to some of its faces, may touch (the Color Swap's *Limit to Selection*;
        ``ptk.ImgUtils.uv_region_mask`` makes its mask).

        Each face is read in the UV set its file node is linked to (the mesh's first set where none is).

        Parameters:
            path: The texture file, an absolute path (matched as ``TexturePathEditor.readers`` matches).
            faces: Faces, meshes, their transforms or groups of them; points or edges stand for the faces
                they hold whole (what Blender counts as a selected face). The selection when omitted.

        Returns:
            ``(part, rest)``: ``(N, 3, 2)`` float arrays of ``(u, v)`` corners (:meth:`get_uv_triangles`):
            the triangles of the faces among *faces* that read the map, and of every other face that reads it.
            Both empty where no node reads it.

        Raises:
            ValueError: a node reads the map through a placement that repeats or offsets it, or as a tiled
                (UDIM) set: a texel is then read from more than one place in the layout, and the faces' UVs no
                longer say which texels are theirs. Twin of blendertk's.
        """
        import numpy as np
        from mayatk.mat_utils.texture_path_editor import TexturePathEditor

        if faces is None:
            faces = cmds.ls(selection=True, long=True) or []
        held = cmds.polyListComponentConversion(faces, toFace=True, internal=True) if faces else None
        picked = cls._faces_by_shape(held or [])
        part, rest = [np.zeros((0, 3, 2), dtype=float)], [np.zeros((0, 3, 2), dtype=float)]
        for node in TexturePathEditor().readers(path):
            cls._require_plain_placement(node)
            linked = {}
            for plug in cmds.uvLink(query=True, texture=node) or []:
                for shape in cmds.ls(plug.split(".", 1)[0], long=True) or []:
                    linked[shape] = cmds.getAttr(plug)
            groups = cmds.ls(cmds.listHistory(node, future=True, pruneDagObjects=True) or [], type="shadingEngine")
            members = [m for g in groups or [] for m in cmds.ls(cmds.sets(g, query=True) or [], long=True) or []]
            for shape, reading in cls._faces_by_shape(members).items():
                uv_set = linked.get(shape) or (cmds.polyUVSet(shape, query=True, allUVSets=True) or [None])[0]
                ids = np.arange(int(cmds.polyEvaluate(shape, face=True))) if reading is None else np.array(sorted(reading))
                chosen = picked.get(shape, ())
                mine = ids if chosen is None else np.intersect1d(ids, np.array(sorted(chosen), dtype=ids.dtype))
                others = np.setdiff1d(ids, mine)
                if len(mine):
                    part.append(cls.get_uv_triangles(shape, uv_set, faces=mine))
                if len(others):
                    rest.append(cls.get_uv_triangles(shape, uv_set, faces=others))
        return np.concatenate(part), np.concatenate(rest)

    @classmethod
    def _require_plain_placement(cls, node) -> None:
        """Raise ``ValueError`` where file *node* does not read its map one to one
        (:meth:`get_texture_footprint`)."""
        if cmds.attributeQuery("uvTilingMode", node=node, exists=True) and cmds.getAttr(f"{node}.uvTilingMode"):
            raise ValueError("The map is a tiled (UDIM) set: no one part to limit to.")
        places = cmds.listConnections(f"{node}.uvCoord", source=True, destination=False, type="place2dTexture")
        for place in set(places or []):
            for attr, plain in cls._PLAIN_PLACEMENT.items():
                if abs(float(cmds.getAttr(f"{place}.{attr}")) - plain) > 1e-6:
                    raise ValueError("The map is placed with a repeat or an offset.")

    @staticmethod
    def _faces_by_shape(items) -> dict:
        """``{mesh shape's full path: its face indices, or None for all of it}`` of *items*: meshes, their
        transforms, face components (what a selection or a shading group holds)."""
        import maya.api.OpenMaya as om

        out = {}
        selection = om.MSelectionList()
        for item in items:
            try:
                selection.add(str(item))
            except RuntimeError:  # gone, or a name two nodes share
                continue
        for index in range(selection.length()):
            try:
                dag, component = selection.getComponent(index)
                if dag.hasFn(om.MFn.kTransform):
                    dag.extendToShape()
            except (RuntimeError, TypeError):  # no DAG object, or a transform with no one shape
                continue
            if not dag.hasFn(om.MFn.kMesh):
                continue
            name = dag.fullPathName()
            if component.isNull():
                out[name] = None
            elif component.hasFn(om.MFn.kMeshPolygonComponent) and out.get(name, ()) is not None:
                faces = om.MFnSingleIndexedComponent(component)
                if faces.isComplete:
                    out[name] = None
                else:
                    out.setdefault(name, set()).update(faces.getElements())
        return out

    @staticmethod
    def get_uv_world_triangles(shape: str, uv_set: Optional[str] = None):
        """*shape*'s UV-space triangles paired with the world-space corners they map.

        The triangles of :meth:`get_uv_triangles` -- the same fan over the same
        assigned UVs, in the same order -- each with its corners' world
        positions: what relates a layout to the surface it covers.
        ``ptk.ImgUtils.uv_axis_scale`` reads from them how much surface each UV
        axis spans (a layout stretched to fill its square shows its stretch);
        a triangle's texel density is the ratio of its two areas.

        Parameters:
            shape: Mesh shape, or a transform -- whose own instance is read, so
                each copy of a shared mesh stands where it stands.
            uv_set: UV set name. The mesh's current set when omitted.

        Returns:
            ``(uvs, points)``: ``(N, 3, 2)`` UV corners and ``(N, 3, 3)`` world
            corners, row for row; both empty when the set has no assigned UVs.
        """
        import maya.api.OpenMaya as om
        import numpy as np

        empty = (np.zeros((0, 3, 2), dtype=float), np.zeros((0, 3, 3), dtype=float))
        node = str(shape)
        if cmds.objectType(node, isAType="transform"):
            shapes = cmds.listRelatives(
                node, shapes=True, noIntermediate=True, fullPath=True, type="mesh"
            )
            if not shapes:
                return empty
            node = shapes[0]
        selection = om.MSelectionList()
        selection.add(node)
        mesh = om.MFnMesh(selection.getDagPath(0))

        name = uv_set or mesh.currentUVSetName()
        us, vs = mesh.getUVs(name)
        counts, uv_ids = mesh.getAssignedUVs(name)
        if not len(uv_ids):
            return empty
        offsets, faces = UvUtils._fan_offsets(counts)
        if not len(offsets):
            return empty
        # The same corners in the per-face VERTEX list: it holds every face,
        # where the assigned-uv list skips unmapped ones, so each triangle is
        # moved from its face's start in one list to its start in the other.
        vertex_counts, vertex_ids = mesh.getVertices()
        counts = np.asarray(counts, dtype=np.int64)
        vertex_counts = np.asarray(vertex_counts, dtype=np.int64)
        shift = (np.cumsum(vertex_counts) - vertex_counts) - (
            np.cumsum(counts) - counts
        )
        points = np.asarray(
            [(p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kWorld)], dtype=float
        )
        uvs = np.stack(
            [np.asarray(us, dtype=float), np.asarray(vs, dtype=float)], axis=1
        )
        corners = np.asarray(vertex_ids, dtype=np.int64)[offsets + shift[faces, None]]
        return uvs[np.asarray(uv_ids, dtype=np.int64)[offsets]], points[corners]

    @staticmethod
    def _fan_offsets(counts):
        """Every polygon's fan as offsets into its per-face-vertex list.

        ``(offsets, faces)``: ``(T, 3)`` positions of each triangle's corners in
        the flat list *counts* describes (one entry per polygon; 0 for an
        unmapped one, which gets no triangles) and ``(T,)`` the polygon each
        came from -- triangles in face order, each face's fan ``(0, k, k + 1)``.
        """
        import numpy as np

        counts = np.asarray(counts, dtype=np.int64)
        per_face = np.maximum(counts - 2, 0)
        faces = np.repeat(np.arange(len(counts), dtype=np.int64), per_face)
        k = (
            np.arange(len(faces), dtype=np.int64)
            - (np.cumsum(per_face) - per_face)[faces]
        )
        base = (np.cumsum(counts) - counts)[faces]
        return np.stack([base, base + k + 1, base + k + 2], axis=1), faces

    @classmethod
    @CoreUtils.undoable
    def gather_to_udim(
        cls,
        objects,
        udim: Optional[int] = None,
        map_size: int = 4096,
    ) -> Optional[int]:
        """Move UV shells sitting outside the target UDIM tile into it.

        The cheap alternative to a repack: each stray shell keeps its
        sub-tile position via a whole-tile translation (a shell straddling
        the tile's border gets the minimal pull-in instead), clamped inside
        the tile's border padding — the same margin the packers use
        (:meth:`pythontk.MathUtils.uv_tile_margin`). Shells already inside
        the tile do not move; overlaps with resident shells are accepted.

        Parameters:
            objects (str/obj/list): Object(s), faces, or UVs. Shells are
                resolved over the whole input.
            udim (int, optional): Target UDIM tile number (e.g. 1001).
                None targets the tile most of the input's shells already
                occupy (majority vote by shell-bbox center).
            map_size (int): Map resolution the border padding derives
                from. Default 4096.

        Returns:
            int: The number of shells moved, or None when the input
            resolves to no UVs.
        """
        shells = []  # (uvs, (u_min, v_min, u_max, v_max)) per shell
        # Whole shells, not just the input's faces: translating a face subset of
        # a shell tears it in half. Matches the Blender twin's `_target_islands`.
        for face_set in cls.get_uv_shell_sets(
            objects, returned_type="shell", whole_shells=True
        ):
            uvs = cmds.polyListComponentConversion(face_set, toUV=True) or []
            if not uvs:
                continue
            (u_min, u_max), (v_min, v_max) = cmds.polyEvaluate(
                uvs, boundingBoxComponent2d=True
            )
            shells.append((uvs, (u_min, v_min, u_max, v_max)))
        if not shells:
            return None

        tile = (
            ptk.MathUtils.majority_tile(b for _, b in shells)
            if udim is None
            else ptk.MathUtils.udim_to_tile(udim)
        )

        margin = ptk.MathUtils.uv_tile_margin(map_size)
        moves = []
        for uvs, bounds in shells:
            du, dv = ptk.MathUtils.fit_into_tile(bounds, tile, margin)
            if du or dv:
                moves.append((uvs, du, dv))
        # One edit per shell adds up on a dense scene; counted, so a caller's
        # own suspension outlives this one. A pinned UV refuses polyEditUV, so
        # the moving shells' pins are lifted for the move and put back.
        lifting = [uv for uvs, _, _ in moves for uv in uvs]
        with CoreUtils.suspended_refresh(), cls.pins_lifted(lifting):
            for uvs, du, dv in moves:
                cmds.polyEditUV(uvs, u=du, v=dv, relative=True)
        return len(moves)

    @staticmethod
    def get_neighbor_shell_bounds(objects) -> List[Tuple[float, float, float, float]]:
        """Per-shell UV boxes that share *objects*' UV space, excluding their own.

        The pool is every non-intermediate mesh whose **current UV set name**
        matches the input's — that name is what makes two meshes share one UV
        space, so a mesh sitting in a different set (a lightmap channel, say)
        is not a neighbor even though its UVs occupy the same numbers.
        Visibility is deliberately not consulted: a hidden mesh still owns its
        place in the layout.

        Shells are identified by API shell id rather than by bounding box,
        because stacked shells share a box and would exclude each other.

        Parameters:
            objects (str/obj/list): Object(s), faces, or UVs — the shells that
                are about to move.

        Returns:
            list: ``(u_min, v_min, u_max, v_max)`` per neighboring shell,
            unordered. Empty when the input is alone in its UV set.
        """
        import maya.api.OpenMaya as om

        objects = CoreUtils.as_strings(objects)
        components = cmds.polyListComponentConversion(objects, toUV=True) or []
        if not components:
            return []

        # Keyed on the shape's MObject, never its path: an instanced shape has
        # one path per instance, and `cmds.ls` below reports only the first, so
        # path keys would miss a selection made through any other instance and
        # leak the input's own shells back as neighbors.
        def shape_key(dag_path):
            return om.MObjectHandle(dag_path.node()).hashCode()

        # Ranged components go into the selection list whole — no flatten, so
        # this stays cheap on dense meshes.
        selection = om.MSelectionList()
        for component in components:
            selection.add(component)

        uv_sets, own = set(), {}
        for i in range(selection.length()):
            dag_path, component = selection.getComponent(i)
            mesh = om.MFnMesh(dag_path)
            uv_set = mesh.currentUVSetName()
            uv_sets.add(uv_set)
            _, shell_ids = mesh.getUvShellsIds(uv_set)
            elements = (
                range(len(shell_ids))
                if component.isNull()
                else om.MFnSingleIndexedComponent(component).getElements()
            )
            own.setdefault(shape_key(dag_path), set()).update(
                shell_ids[e] for e in elements if e < len(shell_ids)
            )

        boxes = []
        for shape in cmds.ls(type="mesh", noIntermediate=True, long=True) or []:
            shape_list = om.MSelectionList()
            shape_list.add(shape)
            dag_path = shape_list.getDagPath(0)
            mesh = om.MFnMesh(dag_path)
            uv_set = mesh.currentUVSetName()
            if uv_set not in uv_sets:
                continue
            _, shell_ids = mesh.getUvShellsIds(uv_set)
            if not len(shell_ids):
                continue
            us, vs = mesh.getUVs(uv_set)
            skip = own.get(shape_key(dag_path), ())

            per_shell = {}
            for index, shell_id in enumerate(shell_ids):
                if shell_id in skip:
                    continue
                u, v = us[index], vs[index]
                box = per_shell.get(shell_id)
                per_shell[shell_id] = (
                    (min(box[0], u), min(box[1], v), max(box[2], u), max(box[3], v))
                    if box
                    else (u, v, u, v)
                )
            boxes.extend(per_shell.values())
        return boxes

    @classmethod
    @CoreUtils.undoable
    def mirror_uvs(
        cls,
        objects,
        axis: str = "u",
        pivot: Optional[tuple] = None,
        per_shell: bool = True,
        preserve_position: bool = True,
    ):
        """Mirror UVs across U or V.

        By default (`preserve_position=True`), this preserves the UV shell's *footprint*
        (the exact set of UV points) by reassigning UV components to the original
        point set via a one-to-one assignment. This is different from Maya's typical
        geometric flip/mirror which changes the shell's shape in UV space.

        The common failure mode when flipping UVs on a whole object is that multiple
        shells share one pivot, so some shells translate after the flip.
        By default this method flips *each UV shell* around its own center.

        Parameters:
            objects (str/obj/list): Object(s), faces, or UVs to flip.
            axis (str): 'u'/'horizontal' or 'v'/'vertical'. Default 'u'.
            pivot (tuple, optional): (u, v) pivot to use. If None, pivot is computed
                from each shell's UV bounds (or from the selection if per_shell=False).
            per_shell (bool): If True (default), flip each UV shell independently.
            preserve_position (bool): If True (default), preserves the UV shell's
                footprint (the exact set of UV points) by reassigning UV components
                to the original point set via a one-to-one assignment.
                If False, performs a geometric flip (mirrors UV coordinates around
                the pivot), which will mirror the shell shape in UV space.
        """
        axis_norm = (axis or "").lower()
        do_flip_u = axis_norm in ("u", "h", "horizontal")
        do_flip_v = axis_norm in ("v", "vert", "vertical")
        if not do_flip_u and not do_flip_v:
            raise ValueError(
                f"Invalid axis '{axis}'. Use 'u'/'horizontal' or 'v'/'vertical'."
            )

        uv_groups = []
        if per_shell:
            shell_face_sets = cls.get_uv_shell_sets(objects, returned_type="shell")
            for face_set in shell_face_sets:
                shell_uvs = cmds.polyListComponentConversion(face_set, toUV=True) or []
                shell_uvs = cmds.ls(shell_uvs, flatten=True) or []
                if shell_uvs:
                    uv_groups.append(shell_uvs)
        else:
            uvs = cmds.polyListComponentConversion(objects, toUV=True) or []
            uvs = cmds.ls(uvs, flatten=True) or []
            if uvs:
                uv_groups.append(uvs)

        if not uv_groups:
            cmds.warning("No UVs found to flip.")
            return

        # A pinned UV refuses polyEditUV, and its shell would tear: lift the
        # pins for the flip and put them back.
        with cls.pins_lifted([uv for uv_list in uv_groups for uv in uv_list]):
            for uv_list in uv_groups:
                # 1. Get all UVs and coordinates
                coords_flat = cmds.polyEditUV(uv_list, query=True)
                if not coords_flat:
                    continue

                us = coords_flat[0::2]
                vs = coords_flat[1::2]

                orig_slots = list(zip(us, vs))

                # 2. Direct mapping approach
                # We want the final UV *positions* to remain exactly the same set
                # of points (preserve footprint), while the UV *assignment* is
                # permuted as if the shell was flipped. The reliable way to do
                # this is:
                #   - compute where each UV would go under a geometric flip
                #     (targets)
                #   - solve a one-to-one assignment from targets -> original slots
                #   - move each UV to its assigned original slot
                # This avoids row/col inference, which breaks on tapered/tilted
                # shells.

                # Calculate Center for Mirroring
                if pivot:
                    center_u, center_v = pivot
                else:
                    center_u = (min(us) + max(us)) / 2.0
                    center_v = (min(vs) + max(vs)) / 2.0

                # Each UV's flipped target position (geometric flip, not applied)
                targets = []
                for u, v in orig_slots:
                    if do_flip_u:
                        targets.append((center_u - (u - center_u), v))
                    else:
                        targets.append((u, center_v - (v - center_v)))

                if not preserve_position:
                    # Geometric flip: mirrors the UV coordinates about the pivot.
                    for i, (u, v) in enumerate(targets):
                        cmds.polyEditUV(uv_list[i], u=u, v=v, relative=False)
                    continue

                # Footprint-preserving flip: each UV moves to the original slot
                # its flipped target matches -- outright where the shell is
                # symmetric, by the least total distance for the rest.
                slots = ptk.PointCloud.match_one_to_one(targets, orig_slots, 1e-5)
                for uv_idx, slot_idx in enumerate(slots):
                    u, v = orig_slots[slot_idx]
                    cmds.polyEditUV(uv_list[uv_idx], u=u, v=v, relative=False)

    @staticmethod
    def get_uv_shell_sets(objects=None, returned_type="shell", whole_shells=False):
        """Get UV shells and their corresponding sets of faces.

        Optimized to use the Maya API (OpenMaya) for performance and reliability,
        avoiding selection changes.

        Parameters:
            objects (obj/list): Polygon object(s) or Polygon face(s). If None,
                uses the current selection.
            returned_type (str): The desired returned type. Valid values are:
                'shell', 'id'.
            whole_shells (bool): Expand each shell the input *touches* to all of
                its faces, instead of returning only the input's own faces
                grouped by shell. A shell-level op (gather, orient) needs this —
                translating a face subset of a shell tears it in half — while a
                face-level op wants the default. Expanded faces come back as
                path strings rather than the caller's component objects.

        Returns:
            (list)(dict): Depending on the given returned_type arg.
        """
        import maya.api.OpenMaya as om

        if objects is None:
            objects = cmds.ls(selection=True) or []

        # Expand inputs to faces
        faces = Components.get_components(objects, "faces", flatten=True)
        if not faces:
            return [] if returned_type in ("shell", "id") else {}

        # Group faces by their shape node to batch API calls
        # Use str() on node components to get cmds-compatible strings
        mesh_faces_map = {}
        for f in faces:
            f_str = str(f)
            node_str = f_str.split(".")[0]
            # Resolve to shape node
            if cmds.objectType(node_str, isAType="transform"):
                shapes = cmds.listRelatives(node_str, shapes=True, fullPath=True) or []
                shape_str = shapes[0] if shapes else None
            else:
                shape_str = node_str
            if shape_str is None:
                continue
            if shape_str not in mesh_faces_map:
                mesh_faces_map[shape_str] = []
            mesh_faces_map[shape_str].append(f)

        shells = {}
        shell_count = 0

        for shape_str, shape_faces in mesh_faces_map.items():
            if cmds.objectType(shape_str) != "mesh":
                continue

            try:
                # Retrieve MFnMesh
                sel = om.MSelectionList()
                sel.add(shape_str)
                dag_path = sel.getDagPath(0)
                mfn_mesh = om.MFnMesh(dag_path)
                current_uv_set = mfn_mesh.currentUVSetName()

                # Get shell IDs for all UVs on the mesh
                _, uv_shell_ids = mfn_mesh.getUvShellsIds(current_uv_set)

                # Store faces by local shell ID
                local_shells = {}

                for f in shape_faces:
                    # Parse face index from string representation
                    f_str = str(f)
                    try:
                        face_idx = int(f_str.split("[")[1].rstrip("]"))
                    except (IndexError, ValueError):
                        continue
                    try:
                        # Get the UV index of the first vertex of the face.
                        if mfn_mesh.polygonVertexCount(face_idx) > 0:
                            uv_id = mfn_mesh.getPolygonUVid(face_idx, 0, current_uv_set)

                            # Look up shell ID for this UV
                            sid = uv_shell_ids[uv_id]
                            local_shells.setdefault(sid, []).append(f)
                    except Exception:
                        # Case: Face has no UVs projected
                        pass

                if (
                    whole_shells
                    and local_shells
                    and len(shape_faces) < mfn_mesh.numPolygons
                ):
                    # Re-walk the mesh once, keeping every face whose shell the
                    # input touched — the input's own faces are only a probe.
                    # Skipped when the input already covers the mesh (the common
                    # whole-object case), where the grouping is complete already.
                    touched = set(local_shells)
                    local_shells = {sid: [] for sid in touched}
                    for face_idx in range(mfn_mesh.numPolygons):
                        try:
                            if mfn_mesh.polygonVertexCount(face_idx) <= 0:
                                continue
                            sid = uv_shell_ids[
                                mfn_mesh.getPolygonUVid(face_idx, 0, current_uv_set)
                            ]
                        except Exception:  # face has no UVs projected
                            continue
                        if sid in touched:
                            local_shells[sid].append(f"{shape_str}.f[{face_idx}]")

                # Add to main results
                for sid in local_shells:
                    shells[shell_count] = local_shells[sid]
                    shell_count += 1

            except Exception as e:
                cmds.warning(f"Error processing UV shells for {shape_str}: {e}")
                continue

        if returned_type == "shell":
            return list(shells.values())
        elif returned_type == "id":
            return list(shells.keys())
        else:
            raise ValueError(
                f"Invalid returned_type: {returned_type}. Valid values are: 'shell', 'id'."
            )

    @staticmethod
    def get_uv_pin_weights(uvs) -> List[float]:
        """Pin weight of each UV in *uvs* (flat component names), in argument order.

        One bulk ``polyPinUV -q -value`` -- probed to answer in argument order --
        with a per-UV fallback if Maya ever returns a list of another length.
        Pairs with :meth:`set_uv_pin_weights` for save / restore around an
        operation that has to move pinned UVs (``polyEditUV`` honors pins;
        the stack commands don't).
        """
        uvs = [str(uv) for uv in (ptk.make_iterable(uvs) or [])]
        if not uvs:
            return []
        weights = cmds.polyPinUV(uvs, query=True, value=True) or []
        if len(weights) != len(uvs):
            weights = [
                (cmds.polyPinUV(uv, query=True, value=True) or [0.0])[0] for uv in uvs
            ]
        return [float(w) for w in weights]

    @staticmethod
    def set_uv_pin_weights(uvs, weights) -> None:
        """Set per-UV pin weights (``zip(uvs, weights)``) with one ``polyPinUV``
        per distinct weight; UVs that no longer exist are skipped."""
        by_weight = {}
        for uv, weight in zip(ptk.make_iterable(uvs) or [], weights):
            uv = str(uv)
            if cmds.objExists(uv):
                by_weight.setdefault(float(weight), []).append(uv)
        for weight, group in by_weight.items():
            cmds.polyPinUV(group, value=weight)

    @staticmethod
    @contextlib.contextmanager
    def pins_lifted(uvs):
        """Zero the pin weights of *uvs* inside the block, then put each one back.

        ``polyEditUV`` honors pin weights: a pinned UV refuses to move, so a
        move of a shell carrying pins (Pin and Stack leave them behind) tears
        it. One bulk query decides; an unpinned scope costs nothing more. The
        exact weights are restored on every exit, a raise included.

        Parameters:
            uvs: UV components (``mesh.map[i]`` or ``mesh.map[a:b]`` ranges).

        Yields:
            The ``(uv, weight)`` pairs lifted -- empty when none was pinned.
        """
        comps = [str(uv) for uv in (ptk.make_iterable(uvs) or [])]
        pinned = []
        if comps and any(cmds.polyPinUV(comps, query=True, value=True) or []):
            flat = cmds.ls(comps, flatten=True) or []
            weights = UvUtils.get_uv_pin_weights(flat)
            pinned = [(uv, w) for uv, w in zip(flat, weights) if w]
        if pinned:
            cmds.polyPinUV([uv for uv, _ in pinned], value=0.0)
        try:
            yield pinned
        finally:
            if pinned:
                UvUtils.set_uv_pin_weights(*zip(*pinned))

    @staticmethod
    def _similar_shell_targets(items) -> List[str]:
        """Widen *items* for ``polyUVStackSimilarShells``: components pass through
        verbatim, polygon objects become ``<obj>.f[*]`` (the command silently
        ignores whole objects — Maya's own toolkit widens the same way in
        ``performStackSimilarShells``), non-mesh objects are dropped rather than
        raising on ``.f[*]``."""
        items = [str(i) for i in (ptk.make_iterable(items) or [])]
        components = [i for i in items if "." in i]
        objects = [i for i in items if "." not in i]
        meshes = (cmds.filterExpand(objects, selectionMask=12) or []) if objects else []
        return components + [f"{mesh}.f[*]" for mesh in meshes]

    @staticmethod
    def stack_similar_uv_shells(items, tolerance: float = 1.0) -> List[str]:
        """Stack shells of the same topology and shape onto the first matching
        shell — Maya's ``polyUVStackSimilarShells``: a match is rotated (and
        scaled) so it overlaps its anchor exactly, shells with no match stay put.

        Parameters:
            items: Polygon objects and/or components (faces / UVs) whose shells
                are compared. Objects widen to every shell they own; non-mesh
                objects are skipped.
            tolerance: Shape-difference allowance (Maya's ``-tolerance``; 0 =
                practically identical, higher = looser — 1.0 also absorbs the
                small drift two separately unfolded copies pick up).

        Returns:
            list: The UVs of every shell that took part (each anchor and the
            shells stacked onto it), flat; empty when nothing matched.
        """
        targets = UvUtils._similar_shell_targets(items)
        if not targets:
            return []
        stacked = cmds.polyUVStackSimilarShells(*targets, tolerance=tolerance) or []
        return [uv for entry in stacked for uv in str(entry).split()]

    @staticmethod
    @CoreUtils.undoable
    def get_similar_uv_shells(
        reference,
        candidates=None,
        tolerance: float = 1.0,
        include_reference: bool = False,
    ) -> List[List[str]]:
        """The UV shells that Stack Similar would stack together with *reference*'s
        shell(s) — same topology and shape (Maya's ``polyUVStackSimilarShells``
        similarity, so this and :meth:`stack_similar_uv_shells` always agree) —
        found WITHOUT moving anything.

        The command has no query form (``-onlyMatch`` reports one representative
        per similarity group, not a reference's matches), so this is a dry run:
        the candidates' UV positions are read through the API, the shells are
        stacked, every group member then sits on the reference shell's center,
        and the shells the command reports are moved back UV-by-UV with
        ``polyEditUV`` (recorded, index-preserving — the UV-set snapshot primitive
        renumbers ``.map[]`` indices, which would break index-keyed pins and
        snapshots). Net scene change: none.

        Parameters:
            reference: UVs / faces (or objects) whose shell(s) are the reference.
            candidates: Objects and/or components to search. Default: the
                reference's objects, whole.
            tolerance: Shape-difference allowance (see :meth:`stack_similar_uv_shells`).
            include_reference: Also return the reference shell(s) themselves.

        Returns:
            list[list[str]]: One flat UV list per similar shell (long names, ready
            for ``cmds.select``); empty when no other shell matches.
        """
        import maya.api.OpenMaya as om

        ref_uvs = cmds.ls(
            cmds.polyListComponentConversion(reference, toUV=True) or [],
            flatten=True,
            long=True,
        )
        if not ref_uvs:
            return []
        ref_set = set(ref_uvs)
        if candidates is None:
            candidates = cmds.ls(reference, objectsOnly=True) or []
        targets = UvUtils._similar_shell_targets(candidates)
        if not targets:
            return []

        def mesh_fn(shape: str) -> om.MFnMesh:
            # Fresh function set each time -- one is read before the stack and
            # one after, and a cached set must not serve stale UV arrays.
            sel = om.MSelectionList()
            sel.add(shape)
            return om.MFnMesh(sel.getDagPath(0))

        def parse(uv_name: str):
            shape, _, rest = uv_name.rpartition(".map[")
            return shape, int(rest.rstrip("]"))

        def shape_of(node: str) -> str:
            # The renderable shape, full path (get_shapes skips intermediates).
            shape = NodeUtils.get_shape(node)
            return str(shape) if shape else node

        # Pre-stack positions, by shape, indexed by UV id (the API returns the
        # current UV set in index order).
        before = {}
        for obj in cmds.ls(targets, objectsOnly=True) or []:
            shape = shape_of(obj)
            if shape not in before:
                before[shape] = mesh_fn(shape).getUVs()

        stacked = cmds.polyUVStackSimilarShells(*targets, tolerance=tolerance) or []
        shells = []  # (long uv names, post-stack center, touches the reference)
        after = {}
        moved = []  # (uv name, u, v) to put back
        for entry in stacked:
            names = cmds.ls(str(entry).split(), long=True) or []
            if not names:
                continue
            us, vs = [], []
            for name in names:
                node, index = parse(name)
                shape = shape_of(node)
                if shape not in after:
                    after[shape] = mesh_fn(shape).getUVs()
                pre_u, pre_v = before[shape]
                post_u, post_v = after[shape]
                us.append(post_u[index])
                vs.append(post_v[index])
                if (pre_u[index], pre_v[index]) != (post_u[index], post_v[index]):
                    moved.append((name, pre_u[index], pre_v[index]))
            center = ((min(us) + max(us)) / 2.0, (min(vs) + max(vs)) / 2.0)
            shells.append((names, center, any(n in ref_set for n in names)))

        if moved:
            # A pinned UV would refuse to move back: lift the pins on the moved
            # UVs for the restore.
            with UvUtils.pins_lifted([name for name, _, _ in moved]):
                for name, u, v in moved:
                    cmds.polyEditUV(name, uValue=u, vValue=v, relative=False)

        ref_centers = [c for _, c, is_ref in shells if is_ref]
        result = []
        for names, center, is_ref in shells:
            if is_ref and not include_reference:
                continue
            if any(
                abs(center[0] - rc[0]) < 1e-4 and abs(center[1] - rc[1]) < 1e-4
                for rc in ref_centers
            ):
                result.append(names)
        return result

    @staticmethod
    def get_uv_shell_border_edges(objects):
        """Get the edges that make up any UV islands of the given objects.

        Parameters:
            objects (str/obj/list): Polygon objects, mesh UVs, or Edges.

        Returns:
            (list): UV border edges.
        """

        objects = CoreUtils.as_strings(objects)
        uv_border_edges = []
        for obj in cmds.ls(objects, long=True) or []:
            obj_str = str(obj)
            # Resolve transform to its shape
            if "." not in obj_str:
                try:
                    shapes = (
                        cmds.listRelatives(obj_str, shapes=True, fullPath=True) or []
                    )
                    if shapes:
                        obj_str = shapes[0]
                except Exception:
                    pass

            # Determine component or node type and get connected edges
            if "." not in obj_str and cmds.objectType(obj_str) == "mesh":
                # Mesh shape — get UV border edges
                connected_edges = (
                    cmds.polyListComponentConversion(obj_str, fromUV=True, toEdge=True)
                    or []
                )
                connected_edges = cmds.ls(connected_edges, flatten=True) or []
            elif ".e[" in obj_str:
                # Edge component — already an edge
                connected_edges = cmds.ls(obj_str, flatten=True) or []
            elif ".map[" in obj_str or ".uv[" in obj_str:
                # UV component — convert to edges
                connected_edges = (
                    cmds.polyListComponentConversion(obj_str, fromUV=True, toEdge=True)
                    or []
                )
                connected_edges = cmds.ls(connected_edges, flatten=True) or []
            else:
                raise ValueError(f"Unsupported object type: {obj_str}")

            for edge in connected_edges:
                edge_uvs = (
                    cmds.ls(
                        cmds.polyListComponentConversion(edge, tuv=True) or [], fl=True
                    )
                    or []
                )
                edge_faces = (
                    cmds.ls(
                        cmds.polyListComponentConversion(edge, tf=True) or [], fl=True
                    )
                    or []
                )
                if (
                    len(edge_uvs) > 2 or len(edge_faces) < 2
                ):  # If an edge has more than two uvs or less than 2 faces, it's a uv border edge.
                    uv_border_edges.append(edge)

        return uv_border_edges

    # --------------------------------------------------------- cylinder unwrap
    @staticmethod
    def _comp_ids(components):
        """Set of integer indices parsed from component strings (``name.e[12]``).

        Flattens first, so range components (``e[0:5]``) expand; empty / ``None``
        input yields an empty set.
        """
        return {
            int(c.split("[")[1].rstrip("]"))
            for c in (cmds.ls(components or [], flatten=True) or [])
        }

    @classmethod
    def get_cylinder_seam_edges(
        cls, mesh, sections=None, invert_seam: bool = False, cap_faces=None
    ):
        """Identify the UV seam edges for unwrapping a smooth cylinder / tube.

        Lower-level seamer for a *single, smooth* swept tube (used by Curve to
        Tube). For turned / stepped hard-surface shapes use
        :meth:`get_auto_seam_edges` instead.

        Returns ``(length_loop, cap_rings)`` -- two lists of edge component
        strings:

        - ``length_loop`` -- one edge loop running *along* the cylinder (the
          lengthwise seam that opens the body into a flat strip).
        - ``cap_rings`` -- the edges where each end cap meets the body, so
          cutting them peels every cap into its own UV shell. Empty for an open
          (uncapped) tube or a closed torus.

        Three topologies are handled:

        - **Open tube** (has boundary edges): the lengthwise edge at a rim
          vertex seeds the loop; no cap rings.
        - **Capped cylinder** (end caps): the cap faces' edges are the cap
          rings; the lengthwise edge at a cap-corner vertex seeds the loop.
        - **Closed torus** (no boundary, no caps): the loop whose edge count
          differs from ``sections`` (the around-ring count) is lengthwise.

        Parameters:
            mesh (str): A polygon cylinder / tube transform or shape.
            sections (int, optional): Sides around the cylinder. Only used to
                disambiguate the lengthwise loop on a closed torus.
            invert_seam (bool): Place the lengthwise seam on the opposite side
                of the cylinder (the diametrically opposite vertex of the start
                ring), letting the caller control where the seam lands.
            cap_faces (list, optional): Explicit cap face indices. A caller that
                just created the caps (e.g. via ``polyCloseBorder``) can pass
                them so detection is exact for any section count; otherwise caps
                are auto-detected as n-gons (reliable for >= 5 sides).
        """
        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(str(mesh))
        dag = sel.getDagPath(0)
        dag.extendToShape()
        fn = om.MFnMesh(dag)

        # Boundary edge ids (the open ends of an uncapped tube).
        eit = om.MItMeshEdge(dag)
        boundary_ids = set()
        while not eit.isDone():
            if eit.onBoundary():
                boundary_ids.add(eit.index())
            eit.next()

        # Caps: either supplied by the caller (exact, any section count) or
        # auto-detected as n-gons (a clean tube body is all quads / tris, so a
        # face with >4 sides is an end cap -- reliable for >= 5 sections).
        if cap_faces is None:
            cap_faces = [
                i for i in range(fn.numPolygons) if len(fn.getPolygonVertices(i)) > 4
            ]
        cap_faces = list(cap_faces)

        cap_ring_comps = []
        if cap_faces:
            cap_face_comps = [f"{mesh}.f[{i}]" for i in cap_faces]
            cap_ring_comps = (
                cmds.ls(
                    cmds.polyListComponentConversion(
                        cap_face_comps, fromFace=True, toEdge=True
                    )
                    or [],
                    flatten=True,
                )
                or []
            )

        # Closed torus: no boundary and no caps -> the lengthwise loop is the
        # one whose edge count differs from the around-ring count.
        if not boundary_ids and not cap_faces:
            return cls._torus_length_loop(mesh, sections), []

        # Seed the lengthwise loop from a start-ring vertex.
        if cap_faces:
            ring_vids = list(fn.getPolygonVertices(cap_faces[0]))
        else:  # open tube -- the vertices of one boundary loop
            first_b = next(iter(boundary_ids))
            border = cmds.polySelect(mesh, edgeBorder=first_b, ass=True) or []
            ring_vids = list(
                cls._comp_ids(
                    cmds.polyListComponentConversion(
                        border, fromEdge=True, toVertex=True
                    )
                )
            )
        if not ring_vids:
            return [], cap_ring_comps

        v0 = ring_vids[0]
        if invert_seam and len(ring_vids) > 2:
            p0 = fn.getPoint(v0, om.MSpace.kWorld)
            v0 = max(
                ring_vids,
                key=lambda v: (fn.getPoint(v, om.MSpace.kWorld) - p0).length(),
            )

        # The lengthwise edge at v0 is the one that is neither a boundary edge
        # nor a cap-ring edge (those run *around* the cylinder).
        v0_edge_ids = cls._comp_ids(
            cmds.polyListComponentConversion(
                f"{mesh}.vtx[{v0}]", fromVertex=True, toEdge=True
            )
        )
        lengthwise = sorted(v0_edge_ids - boundary_ids - cls._comp_ids(cap_ring_comps))
        if not lengthwise:
            return [], cap_ring_comps
        length_loop = cmds.polySelect(mesh, edgeLoop=lengthwise[0], ass=True) or []
        return length_loop, cap_ring_comps

    @classmethod
    def get_auto_seam_edges(
        cls,
        mesh,
        angle: float = 45.0,
        invert_seam: bool = False,
        taper_angle: float = 20.0,
        camera=None,
        flat_angle: float = 60.0,
        trim_ratio: float = 0.12,
    ):
        """Seam edges that auto-unwrap a cylinder / tube / turned mesh -- clean
        and minimal, the way a texture artist seams a turned or swept part.

        The mesh is read as rings and the quad bands between them, and each
        band is classified against its own local axis (so bent hoses and
        mitered elbows read correctly):

        - **wall** bands (cylinder-like -- lengthwise edges within
          ``taper_angle`` of the axis) and **cone** bands (chamfers, flares,
          funnels -- tilted further, but still exact sectors) are strips:
          every connected run of strips is opened with **one** lengthwise
          cut, all runs along the same edge chain so the seams line up;
        - **flat** bands (washers / steps -- near-perpendicular -- and the
          bands of a domed cap) and caps stay closed: an annulus or disc
          unfolds as-is;
        - a ring is cut wherever a strip meets a flat band, whatever the
          angle; between two strips where the profile turns by more than
          ``taper_angle`` (a chamfer never merges into its cylinders, a bent
          hose stays one strip); between two flat bands only at a fold-back;
          an authored hard ring is a seam whatever the angle;
        - trim bands (fillets / bevels a few percent of the radius tall)
          ride the strip of the wall they round off, so a rounded collar is
          one strip and its seams sit in the creases beyond the fillets.

        A closed torus additionally gets one crossing ring so it can unroll;
        3D boundary edges (an open tube's rims) are never cut; regions that
        don't fit the band structure fall back to plain crease cuts.

        Parameters:
            mesh (str): A polygon transform or shape -- a straight or bent
                tube, a turned / stepped profile, a torus, a capped cylinder.
            angle (float): Crease threshold in degrees for edges of regions
                the tube reading doesn't cover; set below ``taper_angle`` it
                also splits strips at gentler kinks. Default 45.
            invert_seam (bool): Land the lengthwise seam on the side facing
                the viewer instead of away from it.
            taper_angle (float): Taper tolerance in degrees: a band whose
                sides tilt from its axis by more than this is a cone rather
                than a wall, and two strips split where the profile turns by
                more than this. Default 20.
            camera (str/tuple, optional): The view to hide the seam from -- a
                camera transform / shape name, or a world-space eye position.
                None assumes Maya's default perspective direction, so the pick
                is deterministic without a viewport.
            flat_angle (float): Bands tilted from their axis past this many
                degrees (steps, shallow bevels) stay closed rings; steeper
                ones (chamfers, flares, funnels) are cut open on the seam as
                exact sectors. Lower it to keep more bevels as rings. Default
                60 (a ring costs at most ~15% stretch there).
            trim_ratio (float): Bands shorter than this fraction of the tube
                radius are trim -- fillets, bevels, beads -- and ride the
                strip of the wall they round off instead of becoming shells
                of their own. Default 0.12.

        Returns:
            (list) Edge component strings (``mesh.e[i]``).
        """
        seamer = cls._analyze_seams(
            mesh,
            camera=camera,
            angle=angle,
            invert_seam=invert_seam,
            taper_angle=taper_angle,
            flat_angle=flat_angle,
            trim_ratio=trim_ratio,
        )
        name = str(mesh)
        return [f"{name}.e[{i}]" for i in sorted(seamer.cuts)]

    @classmethod
    def _analyze_seams(cls, mesh, camera=None, **seam_options):
        """Run the band-based seamer on *mesh*; the returned seamer carries the
        cut set (``.cuts``) and the decomposition the unfold seed needs.
        ``seam_options`` are :meth:`pythontk.CylinderSeams.seams`' keywords
        (``angle``, ``taper_angle``, ``invert_seam``, ``flat_angle``,
        ``trim_ratio``); ``camera`` is resolved to an eye position first."""
        seamer = ptk.CylinderSeams(*cls._seam_mesh_arrays(mesh))
        seamer.seams(camera=cls._camera_eye(camera), **seam_options)
        return seamer

    @staticmethod
    def _seam_mesh_arrays(mesh) -> tuple:
        """Read a mesh (transform or shape name / path) into the plain arrays
        :class:`pythontk.CylinderSeams` takes: ``(points, faces, edges, hard)``.

        Points are world space; the edge table is Maya's own, so the seam ids
        the seamer returns are the mesh's ``e[i]`` indices.
        """
        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(str(mesh))
        dag = sel.getDagPath(0)
        dag.extendToShape()
        fn = om.MFnMesh(dag)
        points = [(p.x, p.y, p.z) for p in fn.getPoints(om.MSpace.kWorld)]
        faces = [list(fn.getPolygonVertices(f)) for f in range(fn.numPolygons)]
        edges = [tuple(fn.getEdgeVertices(e)) for e in range(fn.numEdges)]
        hard = []
        it = om.MItMeshEdge(dag)
        while not it.isDone():
            if not it.isSmooth:
                hard.append(it.index())
            it.next()
        return points, faces, edges, hard

    @staticmethod
    def _camera_eye(camera):
        """World-space eye position for a seam-hiding view, or ``None``.

        ``camera`` may be ``None``, an ``(x, y, z)`` position, or a camera
        transform / shape name; ``True`` is the active 3D view's camera.
        """
        if camera is True:  # the active 3D view's camera; none open (batch): None
            try:
                import maya.api.OpenMayaUI as omui

                camera = omui.M3dView.active3dView().getCamera().fullPathName()
            except RuntimeError:
                return None
        if camera is None:
            return None
        if isinstance(camera, (tuple, list)):
            if len(camera) != 3:
                raise ValueError(f"camera position must be (x, y, z), got {camera!r}")
            return tuple(float(c) for c in camera)
        name = str(camera)
        try:
            return tuple(cmds.camera(name, query=True, position=True))
        except (RuntimeError, TypeError):
            return tuple(
                cmds.xform(name, query=True, worldSpace=True, translation=True)
            )

    @staticmethod
    def _torus_length_loop(mesh, sections):
        """The lengthwise edge loop of a closed (torus) tube.

        The around-ring loop has ``sections`` edges; the first edge loop that
        doesn't is the lengthwise one. Without ``sections`` (standalone use)
        fall back to the longer of two perpendicular loops.
        """
        if sections:
            for cand in range(3):
                loop = cmds.polySelect(mesh, edgeLoop=cand, ass=True) or []
                if len(cmds.ls(loop, flatten=True) or []) != int(sections):
                    return loop
            return []
        loops = [
            cmds.ls(cmds.polySelect(mesh, edgeLoop=c, ass=True) or [], flatten=True)
            or []
            for c in range(2)
        ]
        return max(loops, key=len) if any(loops) else []

    @classmethod
    def _seam_cut_one(cls, mesh, history=True, sew=True, **seam_options):
        """Cut the auto seams on one mesh.

        Returns the analyzed seamer (truthy; it carries the decomposition the
        unfold seed reuses), or ``None`` when there was nothing to cut. With
        ``sew`` (default) any pre-existing UV cuts are sewn shut first, so the
        result's shells come only from this operation's seams rather than
        stray borders left by an earlier unwrap / manual edit.
        ``seam_options`` go to :meth:`_analyze_seams`.
        """
        seamer = cls._analyze_seams(mesh, **seam_options)
        if not seamer.cuts:
            return None
        if sew:
            cmds.polyMapSew(f"{mesh}.e[*]", constructionHistory=history)
        cmds.polyMapCut(
            [f"{mesh}.e[{i}]" for i in sorted(seamer.cuts)], constructionHistory=history
        )
        return seamer

    @classmethod
    @CoreUtils.undoable
    def cut_cylinder_seams(
        cls,
        objects=None,
        angle=45.0,
        invert_seam=False,
        history=True,
        sew=True,
        taper_angle=20.0,
        camera=None,
        flat_angle=60.0,
        trim_ratio=0.12,
    ):
        """Cut auto UV seams for cylinder / tube unwrapping on each mesh.

        One lengthwise cut per run of strips (cylinder walls, chamfers,
        flares), a ring cut wherever a strip meets a step / cap or the profile
        kinks -- see :meth:`get_auto_seam_edges`. Returns the list of mesh
        transforms that were seamed.

        Parameters:
            objects (str/obj/list): Cylinder / tube mesh(es). If None, uses the
                current selection.
            angle (float): Crease threshold in degrees (see
                :meth:`get_auto_seam_edges`).
            invert_seam (bool): Land the lengthwise seam on the side facing
                the viewer instead of away from it.
            history (bool): Keep the ``polyMapCut`` construction history.
            sew (bool): Sew any pre-existing UV cuts shut first (default) so the
                result's shells come only from this operation's seams.
            taper_angle (float): Taper tolerance in degrees (see
                :meth:`get_auto_seam_edges`).
            camera (str/tuple, optional): View to hide the seam from (camera
                name or eye position); None = Maya's default perspective.
            flat_angle (float): Ring-vs-sector threshold in degrees (see
                :meth:`get_auto_seam_edges`).
            trim_ratio (float): Fillet size as a fraction of the radius (see
                :meth:`get_auto_seam_edges`).
        """
        meshes = cls._cylinder_meshes(objects)
        return [
            m
            for m in meshes
            if cls._seam_cut_one(
                m,
                angle=angle,
                invert_seam=invert_seam,
                history=history,
                sew=sew,
                taper_angle=taper_angle,
                camera=camera,
                flat_angle=flat_angle,
                trim_ratio=trim_ratio,
            )
        ]

    @staticmethod
    @CoreUtils.undoable
    def cut_uv_edges(edges, history: bool = True):
        """Cut (split) UV shells along the given edges, spanning any number of objects.

        ``cmds.polyMapCut`` refuses a component list that spans more than one
        object ("Doesn't work with multiple objects selected"), so the edges
        are grouped per object and cut object-by-object.

        Parameters:
            edges (str/list): Edge components — any mix of objects.
            history (bool): Keep the ``polyMapCut`` construction history.

        Returns:
            (dict): ``{object: [edge, ...]}`` — the edges cut, grouped per object.
        """
        grouped = Components.map_components_to_objects(edges)
        for obj_edges in grouped.values():
            cmds.polyMapCut(obj_edges, constructionHistory=history)
        return grouped

    @classmethod
    def auto_unwrap(
        cls,
        objects=None,
        method: str = "hard",
        map_size: int = 4096,
        pack: Optional[bool] = None,
        orient: bool = True,
        engine_params: Optional[dict] = None,
    ):
        """Automatically unwrap meshes with an external unwrapping engine.

        A true alternative to Maya's built-in auto projection, which is the
        2015-era Unfold3D technology. Each mesh is exported to OBJ, unwrapped
        by the chosen engine, and its UVs transferred back — all inside one
        undo chunk, with each mesh's original UVs snapshotted so a failure
        leaves that mesh untouched.

        Both engines return the input topology unchanged, so UVs map back by
        component index exactly; no triangulation or spatial sampling is
        involved.

        Parameters:
            objects (str/obj/list): Mesh(es) to unwrap. None uses the selection.
                Instances collapse to one representative (they share a shape).
            method (str): ``"hard"`` — Ministry of Flat, for hard-surface /
                mechanical meshes; topology-aware, artist-like seam placement,
                and it packs its own result. ``"organic"`` — Boundary First
                Flattening, for sculpted / scanned / character meshes; conformal
                flattening with automatic cone singularities. The engine keys
                ``"mof"`` / ``"bff"`` are accepted directly.
            map_size (int): Texture size the packing gutter is derived from;
                also Ministry of Flat's island-spacing resolution.
            pack (bool): What to do with the engine's UVs afterwards. None
                (default) picks per engine: Ministry of Flat's own island
                arrangement is kept and merely scaled into the 0-1 tile (it
                packs into a rectangle that overruns it), while BFF — which
                only flattens — gets a full layout pass. True forces the full
                repack; False leaves the engine's UVs exactly as produced,
                tile overrun and all.
            orient (bool): Orient each shell to its nearest U/V axis when packing.
            engine_params (dict): Extra engine settings forwarded to
                :class:`pythontk.UvUnwrap` (e.g. ``{"separate_hard_edges": True}``
                for Ministry of Flat, ``{"n_cones": 8}`` for BFF).

        Returns:
            (AutoUnwrapResult): ``engine``, ``succeeded`` and ``failed``
            ``(mesh, reason)`` pairs. Truthy when at least one mesh unwrapped.

        Raises:
            FileNotFoundError: The engine executable isn't installed. The
                message carries its download URL.
            ValueError: No meshes given/selected, or an unknown *method*.
        """
        from mayatk.uv_utils._auto_unwrap import _AutoUnwrapInternal

        return _AutoUnwrapInternal.run(
            cls,
            objects=objects,
            method=method,
            map_size=map_size,
            pack=pack,
            orient=orient,
            engine_params=engine_params,
        )

    @classmethod
    @CoreUtils.undoable(name="Pack UVs", suspend_refresh=True)
    def pack_uvs(
        cls,
        objects=None,
        map_size: int = 1024,
        udim: int = 1001,
        coverage: Tuple[float, float] = (1.0, 1.0),
        rotate: bool = True,
        brute_force: bool = False,
        preserve_3d: bool = True,
        padding: Optional[float] = None,
        engine: str = "xatlas",
        pre_rotate: int = 0,
        rotate_step: int = 0,
        rotate_min: int = 0,
        rotate_max: int = 0,
        mutations: int = 1,
        scale_mode: int = 2,
        tiles: Tuple[int, int] = (1, 1),
        skip_instances: bool = False,
    ):
        """Pack existing UV shells into a UDIM tile (or a grid of tiles).

        The pack-only counterpart of :meth:`auto_unwrap`: shells are taken as
        they are (never re-cut) and packed together into the target UDIM tile,
        by one of two engines sharing the scope, tile and gutter rules:

        - ``"xatlas"`` (default) -- the optional external engine. In-process
          round trip: UV/triangle arrays go to :class:`pythontk.UvPack`, and
          each shell's solved similarity transform comes back through
          ``cmds.polyEditUV``, so the whole pack is a single undoable edit and
          a mesh either packs whole or reports and stays put.
        - ``"u3d"`` -- Maya's native ``u3dLayout`` (the Pack tool's Standard
          method). All meshes pack in one batch; when that fails with several,
          each is probed to isolate the bad one(s) and the survivors re-pack
          together. A tile grid (*tiles*) is dealt here, area-balanced, and each
          tile packed in place: u3dLayout's own Distribute mode stacks shells.

        Both are held to one check: no texel where two shells meet, across
        every mesh of the pack (``ptk.UvPack.island_overlaps``; a fold inside
        one shell is the input's own and not judged). xatlas checks the layout
        before writing it and writes nothing when it fails. A u3dLayout layout
        that fails (it misjudges a folded shell's footprint) is packed again
        by xatlas, every mesh of the pack together, said in ``fallbacks`` and
        ``fallback_reason``; on a tile grid, or without xatlas, it is put back
        as it was. The paths of one instanced shape are one layout, judged
        once; an object with nothing to snapshot (a group, a mesh with no UVs)
        is left out of the check.

        Parameters:
            objects (str/obj/list): Mesh(es) *or* components to pack. None uses
                the selection. Instances collapse to one representative (they
                share a shape). A component entry (faces, UVs, verts, edges —
                so a UV-shell selection too) packs only the region it covers,
                widened to whole faces and leaving the rest of the map exactly
                where it is; a mesh named at object level packs whole even if
                components of it were also given.
            map_size (int): Target texture size; sets the engine's page size
                (so the island gutter is exact pixels) and the tile margin.
            udim (int): Target UDIM tile number, e.g. 1001.
            coverage (tuple): (u, v) fraction of the tile to fill, anchored at
                its bottom-left corner (the Pack tool's Tile Coverage). The
                box is tiled with square cells along its long axis — Full and
                Quarter pack one cell, the halves two stacked — and the engine
                scale-searches square pages to fill each cell edge-to-edge.
                Fractions off the 1:1/1:2 grid pack with reduced fill.
            rotate (bool): Allow shell re-orientation where it packs tighter.
                True also lets the engine pre-turn shells to their hull axis by
                an arbitrary angle when that packs better (it is searched, not
                assumed — no fixed choice wins on all content). False means no
                rotation at all. Like u3dLayout, the engine may still mirror
                shells either way; every case is honored on write-back.
            brute_force (bool): Exhaustive placement search — tighter, slower.
            preserve_3d (bool): Equalize per-shell texel density (u3dLayout
                -preScaleMode 1 equivalent; xatlas evens it from each
                triangle's world area, ``ptk.UvPack.pack_islands``
                ``surface_areas``). False keeps the shells' current relative
                UV scale (Preserve UV; xatlas keeps it approximately).
            padding (float): Island gutter in pixels. None derives it from
                *map_size* via :meth:`calculate_uv_padding`.
            engine (str): ``"xatlas"`` or ``"u3d"`` (see above); ``"standard"``
                is ``"u3d"``, the host's own packer (:attr:`PACK_ENGINES`).
            pre_rotate (int): u3d only -- ``-preRotateMode``: 0 Off,
                1 Horizontal, 2 Vertical, 3-5 Axis X/Y/Z to V.
            rotate_step, rotate_min, rotate_max (int): u3d only -- the
                packing-time rotation search, active only when
                ``rotate_max > rotate_min`` (independent of *pre_rotate*).
                xatlas' equivalent is *rotate*.
            mutations (int): u3d only -- optimization passes (emitted when > 1).
            scale_mode (int): u3d only -- ``-layoutScaleMode``: 2 uniform
                scale-to-fill (default), 1 no scaling (keep texel density;
                overflow spills to the next tile), 3 non-uniform stretch.
            tiles (tuple): u3d only -- ``(tiles_u, tiles_v)``: a grid of UDIM
                tiles anchored at *udim*, extending right/up. Coverage is forced
                Full under a grid, and ``tiles_u`` is clamped so the grid stays
                inside the UDIM row (the result's ``tiles`` says what ran).
            skip_instances (bool): Pack one transform per instance group: an
                instance shares its shape and UV set, so packing every copy
                reserves tile space for identical shells. Object-level input
                only; a component scope packs as given.

        Returns:
            (PackUvsResult): ``engine``, ``succeeded``, ``failed``
            ``(mesh, reason)`` pairs, the packed atlas dimensions (xatlas),
            ``tiles`` (the grid actually packed), ``targets`` — what
            actually packed (the scoped face components, or the mesh) for the
            meshes that succeeded, ready to measure the resulting texel density
            against — and ``fallbacks``, the meshes xatlas packed after
            u3dLayout, with ``fallback_reason`` saying why. Truthy when at
            least one mesh packed.

        Raises:
            RuntimeError: The xatlas Python package isn't installed in this
                interpreter. The message carries the pip install command.
            ValueError: No meshes (xatlas) / no UVs (u3d) given or selected, or
                an unknown *engine*.
        """
        from mayatk.uv_utils._uv_pack import _U3dPackInternal, _UvPackInternal

        if skip_instances:
            objects = cls._skip_instances(objects)
        if engine in ("u3d", "standard"):
            return _U3dPackInternal.run(
                cls,
                objects=objects,
                map_size=map_size,
                udim=udim,
                coverage=coverage,
                preserve_3d=preserve_3d,
                padding=padding,
                pre_rotate=pre_rotate,
                rotate_step=rotate_step,
                rotate_min=rotate_min,
                rotate_max=rotate_max,
                mutations=mutations,
                scale_mode=scale_mode,
                tiles=tiles,
            )
        if engine != "xatlas":
            raise ValueError(
                f"Unknown pack engine {engine!r}: 'xatlas', 'u3d' or 'standard'."
            )
        return _UvPackInternal.run(
            cls,
            objects=objects,
            map_size=map_size,
            udim=udim,
            coverage=coverage,
            rotate=rotate,
            brute_force=brute_force,
            preserve_3d=preserve_3d,
            padding=padding,
        )

    @staticmethod
    def _skip_instances(objects):
        """*objects* (None: the selection) with one transform per instance group,
        for :meth:`pack_uvs`; a component entry keeps the input as given (a
        component scope packs exactly what it names)."""
        entries = CoreUtils.as_strings(
            objects if objects is not None else cmds.ls(selection=True) or []
        )
        if not entries or any("." in entry for entry in entries):
            return objects
        return NodeUtils.filter_duplicate_instances(entries)

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.preserved_selection()  # polyAutoProjection selects the faces it maps
    @CoreUtils.selected
    def auto_project(
        cls,
        objects=None,
        map_size: int = 4096,
        scale_mode: int = 1,
        angle_limit: float = 66.0,
        margin: Optional[float] = None,
        progress_callback=None,
    ):
        """Project UVs with the host's own automatic projection: Maya's
        ``polyAutoProjection`` (six planes, the shells laid out in a square),
        each mesh into its own 0-1 tile -- Auto Unwrap's Standard method, beside
        :meth:`auto_unwrap`'s external engines. One undo step. Twin of
        blendertk's (Smart UV Project there).

        Parameters:
            objects (str/obj/list): Meshes to project. None uses the selection.
            map_size (int): Texture size the island gutter derives from
                (:meth:`calculate_uv_padding`, the Pack tool's and the RizomUV
                bridge's rule), so a map projected here keeps its gutter when
                repacked.
            scale_mode (int): ``-scaleMode``: 0 none, 1 uniform, 2 stretch to
                square.
            angle_limit (float): Blender's Smart UV Project angle limit; Maya
                projects from six planes and takes it for the shared signature.
            margin (float): Blender's island margin; Maya derives its gutter
                from *map_size* and takes it for the shared signature.
            progress_callback (callable): ``(done, total, name)`` after each
                mesh; a ``False`` return stops the run (the projections made
                stay).

        Returns:
            (AutoUnwrapResult): ``engine`` ``"standard"``, ``succeeded`` and
            ``failed`` ``(mesh, reason)`` pairs; ``[]`` with nothing selected.
        """
        from mayatk.uv_utils._auto_unwrap import AutoUnwrapResult

        items = CoreUtils.as_strings(objects)
        result = AutoUnwrapResult(engine="standard")
        # percentageSpace is a percentage of the texture area; the normalized
        # padding is map-size-invariant by design (1/256 -> 0.39%).
        space = cls.calculate_uv_padding(map_size, normalize=True) * 100.0
        for index, obj in enumerate(items):
            try:
                cmds.polyAutoProjection(
                    obj,
                    layoutMethod=0,
                    optimize=1,
                    insertBeforeDeformers=1,
                    scaleMode=scale_mode,
                    createNewMap=False,  # edit the current UV set
                    projectBothDirections=0,  # no mirrored opposite faces
                    layout=2,  # the shells moved into a square
                    planes=6,
                    percentageSpace=space,
                    worldSpace=0,
                )
            except Exception as error:  # noqa: BLE001 - one bad mesh must not stop the rest
                result.failed.append((obj, str(error)))
            else:
                result.succeeded.append(obj)
            if progress_callback and progress_callback(index + 1, len(items), obj) is False:
                break
        return result

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def unfold_uvs(
        cls,
        objects=None,
        optimize: bool = True,
        orient: bool = True,
        stack_similar: bool = True,
        tolerance: float = 1.0,
        map_size: int = 4096,
        repair: bool = False,
        method: str = "angle_based",
        margin: float = 0.0,
    ):
        """Unfold the meshes' UVs (``u3dUnfold``): flatten the existing shells
        along their borders, never cutting a new seam (:meth:`unwrap_cylinder`
        seams), then optionally relax them (``u3dOptimize``), orient each to its
        nearest U / V axis (``texOrientShells``) and stack the similar ones
        (:meth:`stack_similar_uv_shells`). One undo step. Twin of blendertk's.

        The meshes unfold whole, in object mode: a leftover component selection
        would scope the unfold to a partial shell. Unfold rejects a non-manifold
        mesh (vertices, or UVs: the same error) -- its own call, narrower than
        ``polyInfo``'s flag, so nothing pre-empts it. On that refusal *repair*
        runs Mesh Cleanup (``MeshDiagnostics.repair_non_manifold``) and retries
        once; otherwise, or when the retry fails too, the problem components are
        selected and the result says what blocked it.

        Parameters:
            objects (str/obj/list): Meshes or their components (their meshes
                unfold). None uses the selection.
            optimize, orient, stack_similar (bool): The passes after the unfold.
            tolerance (float): Stack Similar's shape tolerance.
            map_size (int): The texture size the unfold spaces against.
            repair (bool): Repair a non-manifold mesh and retry.
            method, margin: Blender's unwrap settings; Maya takes them for the
                shared signature.

        Returns:
            (UnfoldResult): What ran; ``[]`` with nothing selected.

        Raises:
            RuntimeError: Unfold failed for another reason
                (:meth:`classify_unfold3d_error` words it).
        """
        from mayatk.core_utils.diagnostics.mesh_diag import MeshDiagnostics

        nodes = cmds.ls(CoreUtils.as_strings(objects), objectsOnly=True, long=True) or []
        transforms = dict.fromkeys(CoreUtils._transform_of(node) for node in nodes)
        meshes = cmds.ls(list(transforms), long=True) or []
        if not meshes:
            return []
        Plugins.load("Unfold3D")
        CoreUtils.ensure_object_mode()
        result = UnfoldResult()
        unfold = dict(
            iterations=1,
            pack=0,
            borderintersection=1,
            triangleflip=1,
            mapsize=map_size,
            roomspace=0,
        )
        try:
            cmds.u3dUnfold(meshes, **unfold)
        except RuntimeError as error:
            if "non-manifold" not in str(error).lower():
                raise RuntimeError(
                    f"Unfold failed: {cls.classify_unfold3d_error(error)}."
                ) from error
            unfolded = False
            if repair:
                result.repaired = MeshDiagnostics.repair_non_manifold(meshes)
                try:
                    cmds.u3dUnfold(meshes, **unfold)
                    unfolded = True
                except RuntimeError:
                    pass
            if not unfolded:
                kind, result.components = MeshDiagnostics.select_non_manifold(meshes)
                result.blocked = "uvs" if kind == "uvs" else "geometry"
                return result
        if optimize:
            cmds.u3dOptimize(
                meshes,
                iterations=10,
                power=1,
                surfangle=1,
                borderintersection=0,
                triangleflip=1,
                mapsize=map_size,
                roomspace=0,
            )
        if orient:
            cls._run_on_selection(meshes, "texOrientShells")
        if stack_similar:
            cls.stack_similar_uv_shells(meshes, tolerance)
        result.unfolded = meshes
        return result

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def cut_uvs(cls, objects=None) -> List[str]:
        """Cut UVs: split the UV shells along the edges in *objects*, or, with no
        edge among them, along every edge of each mesh object. One undo step.
        Twin of blendertk's (Edit-Mode seams there).

        Parameters:
            objects (str/obj/list): Edges and/or mesh objects. None uses the
                selection.

        Returns:
            list: The edges cut, reselected (``<shape>.e[*]`` for a whole mesh);
            ``[]`` when *objects* hold neither.
        """
        return cls._cut_or_sew(objects, cut=True)

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def sew_uvs(cls, objects=None) -> List[str]:
        """Sew UVs: stitch the UV shells back together along the edges in
        *objects*, or along every edge of each mesh object. One undo step. Twin
        of blendertk's (clears the Edit-Mode seams there).

        Returns:
            list: The edges sewn (``<shape>.e[*]`` for a whole mesh); ``[]``
            when *objects* hold neither edges nor meshes.
        """
        return cls._cut_or_sew(objects, cut=False)

    @classmethod
    def _cut_or_sew(cls, objects, cut: bool) -> List[str]:
        """:meth:`cut_uvs` / :meth:`sew_uvs`. A whole mesh's shape resolves by
        type and full path: a short shape name is ambiguous when two transforms
        share a leaf name, where a per-shape ``objectType`` raises "No object
        matches name"."""
        items = CoreUtils.as_strings(objects)
        if not items:
            return []
        edges = cmds.filterExpand(items, selectionMask=32, expand=True) or []
        if edges:
            if cut:  # grouped per object: polyMapCut refuses a multi-object list
                cls.cut_uv_edges(edges)
                cmds.select(edges)
            else:
                for edge in edges:
                    cmds.polyMapSew(edge)
            return edges
        transforms = cmds.ls(items, type="transform") or []
        if not transforms:
            return []
        shapes = (
            cmds.listRelatives(
                transforms, shapes=True, noIntermediate=True, type="mesh", fullPath=True
            )
            or []
        )
        command = cmds.polyMapCut if cut else cmds.polyMapSew
        for shape in shapes:
            command(f"{shape}.e[*]")
        return [f"{shape}.e[*]" for shape in shapes]

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def cut_hard_edges(
        cls,
        objects=None,
        low_angle: float = 70.0,
        high_angle: float = 180.0,
        uv_borders: bool = False,
        auto_seams: bool = False,
    ) -> List[str]:
        """Cut the UVs along the meshes' hard edges -- those whose normal angle
        is in ``[low_angle, high_angle]`` -- and optionally along their UV shell
        borders and the seams ``u3dAutoSeam`` detects. One undo step. Twin of
        blendertk's.

        Parameters:
            objects (str/obj/list): Meshes or their components (their meshes are
                cut). None uses the selection.
            low_angle, high_angle (float): The hard-edge band, in degrees.
            uv_borders (bool): Also cut along the existing UV shell borders.
            auto_seams (bool): Also cut along the auto-detected seams.

        Returns:
            list: The meshes cut; ``[]`` for none.
        """
        meshes = cmds.ls(CoreUtils.as_strings(objects), objectsOnly=True) or []
        if not meshes:
            return []
        hard = Components.get_edges_by_normal_angle(
            meshes, low_angle=low_angle, high_angle=high_angle
        )
        if hard:
            cls.cut_uv_edges(hard)
        if uv_borders:
            border = cls.get_uv_shell_border_edges(meshes)
            if border:
                cls.cut_uv_edges(border)
        if auto_seams:
            Plugins.load("Unfold3D")
            for mesh in meshes:
                try:
                    cmds.u3dAutoSeam(mesh, s=0, p=1)
                except RuntimeError as error:
                    cmds.warning(f"cut_hard_edges: no auto seams on {mesh} ({error}).")
        return meshes

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def pin_uvs(cls, objects=None, pin: bool = True) -> List[str]:
        """Pin (or unpin) the UVs of *objects*: an object pins its whole map, a
        component the UVs it touches. Pinned UVs hold still through Unfold,
        Optimize and Layout. One undo step. Twin of blendertk's.

        Returns:
            list: The UVs (ranges) pinned; ``[]`` when *objects* hold none.
        """
        items = CoreUtils.as_strings(objects)
        uvs = (cmds.polyListComponentConversion(items, toUV=True) or []) if items else []
        if uvs:
            cmds.polyPinUV(uvs, value=1.0 if pin else 0.0)
        return uvs

    @classmethod
    def get_uv_coords(cls, objects, pins: bool = False) -> dict:
        """``{uv: (u, v)}`` for every UV *objects* hold (a component scopes it),
        ``(u, v, pin weight)`` with *pins*; :meth:`set_uv_coords` puts it back --
        a stack / unstack toggle's snapshot. Read mesh by mesh
        (:meth:`_uv_positions`). Twin of blendertk's (keyed by object there, one
        entry per face corner).
        """
        uvs = cls._flat_uvs(objects)
        weights = cls.get_uv_pin_weights(uvs) if pins else None
        positions = cls._uv_positions(uvs)
        snapshot = {}
        for index, uv in enumerate(uvs):
            position = positions.get(uv)
            if position is not None:
                snapshot[uv] = (*position, weights[index]) if pins else position
        return snapshot

    @staticmethod
    def _uv_positions(uvs) -> Dict[str, Tuple[float, float]]:
        """``{uv: (u, v)}`` for flat UV names (``node.map[i]``), one
        ``MFnMesh.getUVs`` a mesh: the current set, indexed by UV id, where
        ``polyEditUV`` takes a call a UV (a bulk query's order is ambiguous).
        A node that is not one mesh (a transform over two) is read UV by UV."""
        import maya.api.OpenMaya as om

        by_node: Dict[str, List[Tuple[str, int]]] = {}
        for uv in uvs:
            node, sep, index = uv.rpartition(".map[")
            if sep and index.endswith("]") and index[:-1].isdigit():
                by_node.setdefault(node, []).append((uv, int(index[:-1])))
            else:  # not a flat UV name: asked of polyEditUV as it is
                by_node.setdefault("", []).append((uv, -1))
        positions: Dict[str, Tuple[float, float]] = {}
        for node, items in by_node.items():
            shapes = (
                cmds.ls(node, type="mesh", long=True)
                or cmds.listRelatives(
                    node, shapes=True, noIntermediate=True, type="mesh", fullPath=True
                )
                or []
                if node
                else []
            )
            if len(shapes) == 1:
                found = om.MSelectionList()
                found.add(shapes[0])
                us, vs = om.MFnMesh(found.getDagPath(0)).getUVs()
                for uv, i in items:
                    if 0 <= i < len(us):
                        positions[uv] = (us[i], vs[i])
                continue
            for uv, _ in items:
                position = cmds.polyEditUV(uv, query=True)
                if position and len(position) >= 2:
                    positions[uv] = (position[0], position[1])
        return positions

    @classmethod
    @CoreUtils.undoable
    def set_uv_coords(cls, objects, snapshot) -> List[str]:
        """Put a :meth:`get_uv_coords` snapshot back. ``polyEditUV`` honors pin
        weights (a stack command does not), so the pins are lifted for the move
        and put back -- as captured, when the snapshot carries them. One undo
        step. Twin of blendertk's.

        Parameters:
            objects: Kept for the shared signature: the snapshot names its UVs.
            snapshot (dict): From :meth:`get_uv_coords`.

        Returns:
            list: The UVs restored (those that still exist).
        """
        existing = set(cmds.ls(list(snapshot or {}), flatten=True) or [])
        live = [uv for uv in snapshot or {} if uv in existing]
        if not live:
            return []
        with CoreUtils.suspended_refresh():
            with cls.pins_lifted(live):
                for uv in live:
                    u, v = snapshot[uv][:2]
                    cmds.polyEditUV(uv, uValue=u, vValue=v, relative=False)
            if all(len(snapshot[uv]) > 2 for uv in live):
                cls.set_uv_pin_weights(live, [snapshot[uv][2] for uv in live])
        return live

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def stack_uv_shells(
        cls, objects=None, tolerance: Optional[float] = None, pin: bool = False
    ) -> List[str]:
        """Stack UV shells on top of each other. One undo step. Twin of
        blendertk's.

        *tolerance* None: every shell of *objects* onto one shared center
        regardless of shape (Maya's ``texStackShells``). A tolerance: the shells
        of the same topology and shape only, rotated (and scaled) onto the first
        match (:meth:`stack_similar_uv_shells`).

        Parameters:
            objects (str/obj/list): Objects and/or components. None uses the
                selection.
            tolerance (float): Similar's shape tolerance, or None.
            pin (bool): Pin the UVs of *objects* once stacked.

        Returns:
            list: The UVs that took part; ``[]`` when none did (Similar: no match).
        """
        items = CoreUtils.as_strings(objects)
        if tolerance is None:
            uvs = (cmds.polyListComponentConversion(items, toUV=True) or []) if items else []
            if not uvs:
                return []
            # texStackShells stacks the shells of the SELECTED UVs (an object
            # selection is "No UVs selected" unless Maya's auto-convert
            # preference is on): run it on the UVs, then give the selection back.
            cls._run_on_selection(uvs, "texStackShells {}")
            stacked = cmds.ls(uvs, flatten=True) or []
        else:
            stacked = cls.stack_similar_uv_shells(items, tolerance)
        if stacked and pin:
            cmds.polyPinUV(cls._flat_uvs(items), value=1.0)
        return stacked

    @staticmethod
    def uv_scope_key(objects=None) -> tuple:
        """A key that changes when the UV scope *objects* name changes: the
        objects and components themselves (a Maya selection names its
        components). What a toggle compares to start a fresh cycle on a new
        selection. Twin of blendertk's (which reads the Edit-Mode vertex
        selection).

        Parameters:
            objects (str/obj/list): None reads the selection.
        """
        if objects is None:
            objects = cmds.ls(selection=True) or []
        return tuple(CoreUtils.as_strings(objects))

    @staticmethod
    def export_uv_image() -> str:
        """Export the UV layout as an image through the host's own dialog:
        Maya's UV Snapshot options (``UVCreateSnapshot``). Twin of blendertk's
        (Export UV Layout there).

        Returns:
            str: The runtime command run.
        """
        mel.eval("UVCreateSnapshot")
        return "UVCreateSnapshot"

    @staticmethod
    def classify_unfold3d_error(error) -> str:
        """A short, human-readable reason for an Unfold3D failure.

        Condenses the ``RuntimeError`` a ``u3dLayout`` / ``u3dUnfold`` /
        ``u3dOptimize`` call raises into a phrase fit for a message box:
        "non-manifold vertices", "overlapping UVs", or the first line of the
        message (at most 50 characters).

        Parameters:
            error (Exception): The raised error.

        Returns:
            str: The reason.
        """
        from mayatk.uv_utils._uv_pack import _U3dPackInternal

        return _U3dPackInternal.classify_error(error)

    @classmethod
    def analyze_uv_budget(
        cls,
        objects=None,
        map_size: int = 4096,
        density: Optional[float] = None,
        scale: Optional[float] = None,
        pages: Optional[int] = None,
        density_from: str = "preserve",
        group_by: str = "mesh",
        collapse_stacked: bool = True,
        read_textures: bool = True,
        mip_levels: int = 0,
        padding_factor: int = 256,
        fill: Optional[float] = None,
        level: bool = False,
        alternates: bool = True,
    ):
        """How many texture maps these surfaces need, and at what texel density.

        The question :meth:`pack_uvs` cannot answer, asked before anything is
        packed: measure the geometry, price it with :class:`pythontk.UvBudget`,
        and report the map count, the density, and the alternates either side.
        **Read-only** — no UV, material or file node is touched, so it is safe
        to run on a scene the user has open and unsaved.

        Solve in either direction, and in either currency. Give *density* (an
        absolute texels-per-unit figure) or *scale* (a multiplier on what each
        group already has) and get the map count. Give *pages* and get whichever
        of the two the mode implies. Give none and the target is each group's
        own authored density — the case worth defaulting to, since packing
        tighter than the source maps magnifies texels rather than adding
        detail, so density above the source is map area spent to store nothing.

        *density* and *scale* are separate arguments on purpose. Content is
        rarely authored at one density (11.2 to 126.2 px/unit across seven sets
        on a measured production assembly), so a bare number could mean either
        an absolute density or a multiple of what is already there, and the two
        differ by orders of magnitude. Naming them apart makes the reading
        unambiguous at the call site.

        Three multiplicities are divided out before any arithmetic, because
        each one inflates a naive area sum by an integer factor and none of
        them is visible in the result: instanced shapes collapse to one claim
        on map space, deliberately stacked shells collapse to the one region
        they share, and each set's density is measured against the map size
        read from its own textures rather than an assumed one.

        Parameters:
            objects (str/obj/list): Meshes to budget. None uses the selection.
                Instances collapse to one representative (they share a shape,
                so one UV array and one claim on map space).
            map_size (int): Page size in pixels for the chosen row, and the
                assumed source size for any set whose textures do not resolve.
                Note it does NOT relieve a *scale* solve: a set assumed to be
                4096 rather than 2048 is measured as twice the density, which
                costs four times the area — exactly the four times more page a
                doubled map size provides. Raising it helps an absolute
                *density* solve, where demand is fixed.
            density (float): Absolute target, in texels per world unit. Every
                group is planned at this one figure, so use it when the content
                really is uniform or when a pipeline mandates a number.
            scale (float): Multiplier on each group's OWN authored density —
                1.0 preserves every group exactly, 0.5 halves them all while
                keeping their relative sharpness. The right currency whenever
                ``density_spread`` is wide.
            pages (int): Target map count; solves for the density (or the
                scale, under ``density_from="preserve"``).
            density_from (str): How to set the target from the measurement.
                Applies only when neither *density* nor *scale* was given —
                either of those IS the target — and, with *pages*, decides
                which currency the solved answer comes back in.
                ``"preserve"`` gives every group the density it was already
                authored at and solves a uniform SCALE on all of them, so
                *density* and the reported target read as a multiplier where
                1.0 is "exactly as authored" — the right mode whenever
                ``density_spread`` is wide, which on real assemblies it is.
                The others flatten to one number: ``"min"`` (no set is ever
                magnified past its source), ``"max"`` (the sharpest set is
                preserved), ``"mean"``, ``"median"``.
            group_by (str): What may not be split across maps. ``"mesh"`` lets
                a material spread over several maps (needed for even fills);
                ``"material"`` keeps every existing texture set whole.
            collapse_stacked (bool): Treat shells sharing a UV region as one
                claim on map space. True is correct for deliberate stacking
                (trim, mirrored halves, decals); False budgets every shell
                separately, which is what unstacking them would cost.
            read_textures (bool): Read each set's authored map size from its
                textures via :meth:`mayatk.MatUtils.get_mat_info`. False
                assumes *map_size* for every set — faster, and wrong by the
                ratio of the sizes on any mixed-resolution scene.
            mip_levels (int): Mip levels that must stay bleed-free. Floors the
                island gutter at ``2**mip_levels`` pixels, since each level
                halves the map and a gutter thinner than the chain averages
                neighboring islands together. 0 disables the floor.
            padding_factor (int): Gutter divisor for
                :meth:`calculate_uv_padding` — the same rule ``pack_uvs`` and
                the RizomUV bridge derive their spacing from.
            fill (float): Usable fraction of a page. None uses
                :attr:`pythontk.UvBudget.FILL_DEFAULT`. This is the plan's one
                stated assumption: the model prices demand, not placement, so
                *fill* absorbs what no closed form sees.
            level (bool): Re-balance the solved pages so they fill evenly
                rather than leaving a near-empty tail page. Never changes the
                map count.
            alternates (bool): Solve the neighboring rows (one map size and
                one page count either side). False returns the chosen row only.

        Returns:
            (UvBudgetResult): ``plan`` (the chosen
            :class:`pythontk.BudgetRow` plus alternates), ``sets`` (what was
            measured, per texture set), ``items`` (the indivisible groups
            placed), ``density_spread``, ``pages()`` for the page assignment,
            ``warnings``, and ``report()`` for a readable summary. Truthy when
            a feasible plan was found.

        Raises:
            ValueError: More than one of *density*, *scale* and *pages* was
                given — the direction and currency of the solve both have to be
                unambiguous — or *pages* was below 1, which is how an
                infeasible row's page count looks when it is fed back in.

        Example:
            # What the scene costs at the density it already has
            result = UvUtils.analyze_uv_budget(cmds.ls(selection=True))
            print(result.report())

            # What two 4K maps would buy instead
            UvUtils.analyze_uv_budget(objects, pages=2, mip_levels=6)

            # Every group at 80% of its authored density
            UvUtils.analyze_uv_budget(objects, scale=0.8)
        """
        from mayatk.uv_utils._uv_budget import _UvBudgetInternal

        return _UvBudgetInternal.run(
            objects=objects,
            map_size=map_size,
            density=density,
            scale=scale,
            pages=pages,
            density_from=density_from,
            group_by=group_by,
            collapse_stacked=collapse_stacked,
            read_textures=read_textures,
            mip_levels=mip_levels,
            padding_factor=padding_factor,
            fill=fill,
            level=level,
            alternates=alternates,
        )

    @classmethod
    def _pack_shells(cls, mesh, map_size: int = 4096, orient: bool = True) -> None:
        """Lay the mesh's UV shells out into the 0-1 square without overlap.

        ``u3dLayout`` (not ``polyLayoutUV``, which collapses cylindrically-
        seeded shells) packs; scaling by 3D area can overrun the square, so
        :meth:`_fit_uvs_to_tile` collectively fits it back.

        ``u3dLayout``'s cost is ~quadratic in resolution (4096 -> ~1.2s,
        8192 -> ~4.7s) yet the packing is pixel-identical from ~256 up --
        ``shellSpacing`` is already normalized, so resolution only sets pack
        precision, not the gap. Cap it well below *map_size* to stay fast.
        """
        Plugins.load("Unfold3D")
        pad = cls.calculate_uv_padding(map_size, normalize=True)
        uvs = cmds.polyListComponentConversion(mesh, toUV=True) or []
        if not uvs:
            return
        cmds.u3dLayout(
            uvs,
            resolution=min(map_size, 1024),
            shellSpacing=pad,
            tileMargin=pad / 2,
            preScaleMode=1,
            preRotateMode=1 if orient else 0,
            packBox=[0, 1, 0, 1],
        )
        cls._fit_uvs_to_tile(mesh)

    @staticmethod
    def _fit_uvs_to_tile(mesh) -> None:
        """Scale the mesh's UVs as a whole into 0-1, keeping their layout.

        A uniform, aspect-preserving fit -- shells keep their relative
        arrangement and can't gain new overlaps. This is what an externally
        laid-out result needs: Ministry of Flat packs into a *rectangle* whose
        extent routinely runs past 1.0 (~1.5 x 1.8 is typical), so its own
        packing is worth keeping but not its scale.
        """
        uvs = cmds.polyListComponentConversion(mesh, toUV=True) or []
        if uvs:
            cmds.polyNormalizeUV(uvs, normalizeType=1, preserveAspectRatio=True)

    @staticmethod
    def _seed_shell_uvs(mesh, seamer):
        """Give every UV shell a non-degenerate, un-folded seed before unfolding.

        ``u3dUnfold`` collapses a shell whose incoming UVs have zero area and
        can fold (or bail out on) a shell whose seed doubles back on itself --
        both routine after sewing a stale projection shut and cutting fresh
        seams. The seamer already knows the mesh as strips and rings, so the
        seed it hands over (:meth:`pythontk.CylinderSeams.seed_uvs`) is the
        developed shape itself: each strip unrolled from its seam, each
        annulus / disc unrolled radially. It is written per UV id with
        ``polyEditUV`` -- undo-captured, and folded into a single
        ``polyTweakUV`` at the head of the construction history.
        """
        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(str(mesh))
        dag = sel.getDagPath(0)
        dag.extendToShape()
        fn = om.MFnMesh(dag)
        table = {}
        for f, uvs in seamer.seed_uvs().items():
            for k, uv in enumerate(uvs):
                table[fn.getPolygonUVid(f, k)] = uv
        for uv_id, (u, v) in table.items():
            cmds.polyEditUV(
                f"{mesh}.map[{uv_id}]", relative=False, uValue=float(u), vValue=float(v)
            )

    @staticmethod
    def _unflip_reversed_shells(mesh):
        """Mirror any reversed (negative-winding) UV shell back in place.

        ``u3dLayout`` mirrors shells to pack them tighter, which leaves the
        texture mirrored on those sections (the hand-authored target has none).
        Flip each reversed shell about its own UV center so its winding matches
        the rest -- in place, so the packing and 0-1 fit are preserved.
        """
        import maya.api.OpenMaya as om
        from collections import defaultdict

        sel = om.MSelectionList()
        sel.add(str(mesh))
        dag = sel.getDagPath(0)
        dag.extendToShape()
        fn = om.MFnMesh(dag)
        us, vs = fn.getUVs()
        _, shell_ids = fn.getUvShellsIds()

        signed = defaultdict(float)
        for f in range(fn.numPolygons):
            verts = fn.getPolygonVertices(f)
            uvid = [fn.getPolygonUVid(f, i) for i in range(len(verts))]
            for i in range(len(uvid)):
                j, k = uvid[i], uvid[(i + 1) % len(uvid)]
                signed[shell_ids[uvid[0]]] += us[j] * vs[k] - us[k] * vs[j]

        shell_uvs = defaultdict(list)
        for i in range(len(us)):
            shell_uvs[shell_ids[i]].append(i)

        for shell, area in signed.items():
            if area >= 0:
                continue
            idx = shell_uvs[shell]
            center_u = (min(us[i] for i in idx) + max(us[i] for i in idx)) / 2
            cmds.polyFlipUV(
                [f"{mesh}.map[{i}]" for i in idx],
                flipType=0,  # mirror U about the shell's own center
                local=True,
                usePivot=True,
                pivotU=center_u,
                pivotV=0,
            )

    @classmethod
    @CoreUtils.undoable
    def unwrap_cylinder(
        cls,
        objects=None,
        angle=45.0,
        invert_seam=False,
        unfold=True,
        orient=True,
        map_size=4096,
        sew=True,
        taper_angle=20.0,
        camera=None,
        flat_angle=60.0,
        trim_ratio=0.12,
    ):
        """Auto-unwrap cylinder / tube / turned meshes: seam, then unfold flat.

        Cuts the auto seams on each mesh (see :meth:`get_auto_seam_edges`:
        one lengthwise cut per run of strips -- cylinder walls, chamfers,
        flares -- and rings where a strip meets a step / cap or the profile
        kinks), then unfolds so every strip lays out clean (a rectangle, a
        sector) and each step and cap as its own annulus / disc. Returns the
        seamed mesh transforms.

        Parameters:
            objects (str/obj/list): Cylinder / tube mesh(es). If None, uses the
                current selection.
            angle (float): Crease threshold in degrees (see
                :meth:`get_auto_seam_edges`). Default 45.
            invert_seam (bool): Land the lengthwise seam on the side facing
                the viewer instead of away from it.
            unfold (bool): Unfold (flatten) the UVs after seaming (Unfold3D),
                then pack the shells into the 0-1 square. A mesh the unfold or
                the pack refuses keeps the UVs its seams left, with a warning.
            orient (bool): Orient each shell to its nearest U/V axis while
                packing.
            map_size (int): Texture size the unfold optimizes spacing against.
            sew (bool): Sew any pre-existing UV cuts shut first (default) so the
                result's shells come only from this operation's seams.
            taper_angle (float): Taper tolerance in degrees (see
                :meth:`get_auto_seam_edges`). Default 20.
            camera (str/tuple, optional): View to hide the seam from -- a
                camera name or a world-space eye position. None assumes Maya's
                default perspective direction; True takes the active 3D view's
                camera (none open, as in batch: as None).
            flat_angle (float): Ring-vs-sector threshold in degrees (see
                :meth:`get_auto_seam_edges`). Default 60.
            trim_ratio (float): Fillet size as a fraction of the radius (see
                :meth:`get_auto_seam_edges`). Default 0.12.
        """
        seamers = {}
        for m in cls._cylinder_meshes(objects):
            seamer = cls._seam_cut_one(
                m,
                angle=angle,
                invert_seam=invert_seam,
                sew=sew,
                taper_angle=taper_angle,
                camera=camera,
                flat_angle=flat_angle,
                trim_ratio=trim_ratio,
            )
            if seamer:
                seamers[m] = seamer
        seamed = list(seamers)
        if unfold and seamed:
            Plugins.load("Unfold3D")
            # Unfold each mesh on its own: a mesh u3dUnfold rejects (e.g. one
            # with "non-manifold UVs") then only skips itself -- a single batched
            # unfold would abort the whole selection on the first bad mesh.
            for m in seamed:
                # The UVs the seam cut left, put back if this mesh's unfold
                # fails: a raise after the seed is written is half an unwrap.
                cut = cls.get_uv_coords(m)
                try:
                    # Seed each cut shell with its developed shape so u3dUnfold
                    # neither collapses a zero-area shell nor folds a strip.
                    cls._seed_shell_uvs(m, seamers[m])
                    muvs = cmds.polyListComponentConversion(m, toUV=True) or []
                    cmds.u3dUnfold(
                        muvs,
                        iterations=1,
                        pack=0,
                        borderintersection=1,
                        triangleflip=1,
                        mapsize=map_size,
                        roomspace=0,
                    )
                    # Pack the shells into 0-1 without overlap, then flip back
                    # any shell u3dLayout mirrored to pack tighter. The UV
                    # pipeline stays construction history (a consistent chain --
                    # u3dUnfold emits a polyTweakUV), so the caller's modeling /
                    # deformer history is left intact rather than baked away.
                    cls._pack_shells(m, map_size=map_size, orient=orient)
                    cls._unflip_reversed_shells(m)
                except Exception as error:  # plugin missing / non-unfoldable mesh
                    cls.set_uv_coords(m, cut)
                    cmds.warning(
                        f"unwrap_cylinder: unfold skipped for {m} ({error}); its "
                        "UVs are as its seams left them."
                    )
        return seamed

    @staticmethod
    def _cylinder_meshes(objects):
        """Resolve *objects* (or the selection) to a list of mesh transforms."""
        if objects is None:
            objects = cmds.ls(selection=True) or []
        shapes = (
            cmds.ls(
                CoreUtils.as_strings(objects),
                dag=True,
                type="mesh",
                noIntermediate=True,
                long=True,
            )
            or []
        )
        meshes = []
        for s in shapes:
            parent = cmds.listRelatives(s, parent=True, fullPath=True)
            t = parent[0] if parent else s
            if t not in meshes:
                meshes.append(t)
        return meshes

    @staticmethod
    def get_texel_density(objects, map_size):
        """Calculate the texel density for the given objects' faces.

        Parameters:
            objects (str, obj, list): List of mesh objects or a single mesh object to calculate texel density for.
            map_size (int): Size of the map to calculate the texel density against.

        Returns (float):
            The texel density.
        """
        from math import sqrt

        if not isinstance(objects, list):
            objects = [objects]
        # polyListComponentConversion falls back to the current selection when
        # given nothing — guard so an empty input can't silently measure it.
        if not objects:
            cmds.warning("No faces found in the input objects.")
            return 0

        # Ranged face components ('pCube1.f[0:5]') are fine as-is for the
        # aggregate evaluate calls — no need to flatten to individual faces.
        faces = cmds.polyListComponentConversion(objects, toFace=True) or []
        if not faces:
            cmds.warning("No faces found in the input objects.")
            return 0

        # Aggregate 3D and UV areas in one evaluate call each.
        area_3d_sum = sum(cmds.polyEvaluate(faces, worldFaceArea=True) or [0.0])
        area_uv_sum = sum(cmds.polyEvaluate(faces, uvFaceArea=True) or [0.0])

        # Avoid division by zero
        if area_3d_sum == 0 or area_uv_sum == 0:
            cmds.warning("Cannot calculate texel density with zero area.")
            return 0

        # Calculate texel density
        texel_density = (sqrt(area_uv_sum) / sqrt(area_3d_sum)) * map_size
        return texel_density

    @classmethod
    @CoreUtils.undoable
    def set_texel_density(cls, objects=None, density=1.0, map_size=4096):
        """Set the texel density for the given objects.

        Native reimplementation of Maya's ``texSetTexelDensity`` (the UV
        Toolkit "Set" operation): each UV shell — or the selected portion of
        one — is scaled about its own 2D bounding-box center to the target
        density. Component input scales as the toolkit does: a partial
        face/UV selection scales those components, not the enclosing shell.

        Unlike the MEL script, a shell whose current density can't be
        measured (zero UV area or zero surface area — collapsed, unmapped or
        degenerate UVs) is skipped and summarized in a single warning,
        instead of aborting everything with the MEL's division by zero
        (``texSetTexelDensity.mel`` line 56).

        Instance paths are self-correcting, and only by construction: N paths
        to one shape are N distinct component strings but ONE UV array, so the
        loop below visits the same UVs N times. It stays correct because
        ``current`` is re-measured per group — after the first pass the shell
        already sits at *density*, so every later pass solves a scale of 1.0.
        Hoisting that measurement out of the loop (or caching it per shell)
        would silently raise the scale to the Nth power on instanced scenes.
        Verified on a 3-instance cube: one application, exact target density.
        Note the pairing — ``get_texel_density`` is likewise instance-immune
        because it is a RATIO of two sums that inflate together, while a bare
        ``polyEvaluate`` area sum over the same paths inflates by N (measured
        3.00x), which is why area BUDGETING must count shapes, not members.

        Parameters:
            objects (str, obj, list): List of objects or a single object to set texel density for.
                If None, the currently selected objects will be used.
            density (float): The desired texel density.
            map_size (int): Size of the map to calculate the texel density against.

        Returns:
            (tuple): (scaled_shell_count, skipped_shell_count)
        """
        from math import sqrt
        from collections import defaultdict
        import maya.api.OpenMaya as om

        objects = (
            CoreUtils.as_strings(objects)
            if objects
            else (cmds.ls(selection=True) or [])
        )
        if not objects:
            cmds.warning("set_texel_density: no objects given or selected.")
            return (0, 0)

        uvs = cmds.polyListComponentConversion(objects, toUV=True) or []
        if not uvs:
            cmds.warning("set_texel_density: no UVs found on the input.")
            return (0, 0)

        scaled = skipped = 0
        # A pinned UV refuses polyEditUV, and its shell would tear: lift the
        # pins for the scale and put them back.
        with cls.pins_lifted(uvs):
            for node, node_uvs in Components.map_components_to_objects(uvs).items():
                sel = om.MSelectionList()
                sel.add(node)
                dag = sel.getDagPath(0)
                dag.extendToShape()
                _, shell_ids = om.MFnMesh(dag).getUvShellsIds()

                # Group the input UVs by the shell they belong to, so each shell
                # (or selected part of one) scales about its own center.
                groups = defaultdict(list)
                for comp in cmds.ls(node_uvs, flatten=True) or []:
                    groups[shell_ids[int(comp.split("[")[1].rstrip("]"))]].append(comp)

                for comps in groups.values():
                    faces = (
                        cmds.polyListComponentConversion(
                            comps, fromUV=True, toFace=True
                        )
                        or []
                    )
                    area_3d = sum(cmds.polyEvaluate(faces, worldFaceArea=True) or [0.0])
                    area_uv = sum(cmds.polyEvaluate(faces, uvFaceArea=True) or [0.0])
                    if area_3d <= 0 or area_uv <= 0:
                        skipped += 1
                        continue
                    current = sqrt(area_uv / area_3d) * map_size
                    (u_min, u_max), (v_min, v_max) = cmds.polyEvaluate(
                        comps, boundingBoxComponent2d=True
                    )
                    cmds.polyEditUV(
                        comps,
                        pivotU=(u_min + u_max) / 2,
                        pivotV=(v_min + v_max) / 2,
                        scaleU=density / current,
                        scaleV=density / current,
                    )
                    scaled += 1

        if skipped:
            cmds.warning(
                f"set_texel_density: skipped {skipped} shell(s) with zero UV or "
                "surface area."
            )
        return (scaled, skipped)

    @staticmethod
    def _copy_uv_set_in_place(shape: str, source_set: str, dest_set: str) -> None:
        """Overwrite ``dest_set`` with the UVs from ``source_set`` on the same mesh.

        Uses ``cmds.polyCopyUV`` over all faces -- ``polyUVSet -copy`` only
        reliably populates a new set, and is brittle for re-populating an
        existing set after a destructive op.
        """
        face_count = cmds.polyEvaluate(shape, face=True)
        if not isinstance(face_count, int) or face_count <= 0:
            return
        cmds.polyCopyUV(
            f"{shape}.f[0:{face_count - 1}]",
            uvSetNameInput=source_set,
            uvSetName=dest_set,
            createNewMap=False,
            constructionHistory=False,
        )

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.preserved_selection()  # copying a set selects its faces
    def snapshot_uv_sets(
        objects: Sequence[Union[str, object]], prefix: str = "_uv_snap"
    ) -> List[UvSnapshot]:
        """Copy each object's active UV set into a uniquely-named backup set.

        Returns a list of ``(shape, original_set, snapshot_set)`` tuples
        that can be passed to ``restore_uv_snapshot`` or ``discard_uv_snapshot``.

        Prefer :meth:`uv_snapshot`, which pairs this with the restore or
        discard on every exit; a backup set left on a mesh ships as a real UV
        set. All or nothing: a call that raises takes back every set it made.

        Parameters:
            objects: Transforms or shapes to snapshot.
            prefix: Base name for the snapshot set. The session stamp and a
                short hex token are appended, so calls never collide and
                :meth:`find_uv_snapshots` can tell an earlier session's
                leftovers from this session's own.
        """
        token = uuid.uuid4().hex[:8]
        snapshots: List[UvSnapshot] = []
        try:
            for obj in objects:
                # The RENDERABLE shape: get_shape_node returns a deformed mesh's
                # orig shape and its live one in hash order, and backing up the
                # orig means the destructive op this is guarding edits the OTHER
                # shape -- the "revert" then restores nothing.
                shape = NodeUtils.get_shape(obj)
                if not shape:
                    continue
                shape = str(shape)
                current_list = (
                    cmds.polyUVSet(shape, query=True, currentUVSet=True) or []
                )
                if not current_list:
                    continue
                current = current_list[0]
                # Ensure the snapshot name is unique on this shape.
                existing = set(cmds.polyUVSet(shape, query=True, allUVSets=True) or [])
                candidate = f"{prefix}_{UvUtils._SNAPSHOT_SESSION}_{token}"
                n = 1
                while candidate in existing:
                    candidate = f"{prefix}_{UvUtils._SNAPSHOT_SESSION}_{token}_{n}"
                    n += 1
                # Create the set then explicitly populate it. `polyUVSet -copy`
                # alone leaves the new set empty on some Maya builds. Recorded
                # before the fill, so a fill that raises is taken back below.
                cmds.polyUVSet(shape, create=True, uvSet=candidate)
                snapshots.append((shape, current, candidate))
                UvUtils._copy_uv_set_in_place(shape, current, candidate)
                # `-create` and the copy make the new set current. Taking a
                # backup must not change which set is being worked on, or every
                # UV edit that follows lands in the backup and is lost when it's
                # discarded.
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=current)
        except BaseException:
            UvUtils.discard_uv_snapshot(snapshots)
            raise
        return snapshots

    @staticmethod
    @contextlib.contextmanager
    def uv_snapshot(
        objects: Sequence[Union[str, object]], prefix: str = "_uv_snap"
    ) -> Iterator[List[UvSnapshot]]:
        """Back up each object's active UV set for the length of a block.

        A normal exit discards the backups; ANY raise -- a cancel
        (``ptk.OperationCancelled``) or Force Stop (``KeyboardInterrupt``)
        included, both BaseExceptions on purpose -- restores them and
        re-raises. The backup never outlives the block, so it cannot reach a
        saved scene, where it would ship as a real UV set (the second one is
        ``TEXCOORD_1``, the lightmap channel).

        Parameters:
            objects: Transforms or shapes to back up.
            prefix: Base name for the backup sets (see :meth:`snapshot_uv_sets`).

        Yields:
            The ``(shape, original_set, snapshot_set)`` tuples taken.
        """
        snapshots = UvUtils.snapshot_uv_sets(objects, prefix)
        try:
            yield snapshots
        except BaseException:
            UvUtils.restore_uv_snapshot(snapshots)
            raise
        UvUtils.discard_uv_snapshot(snapshots)

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.preserved_selection()  # copying a set selects its faces
    def restore_uv_snapshot(snapshots: Sequence[UvSnapshot]) -> None:
        """Restore UVs captured by ``snapshot_uv_sets``.

        Copies the snapshot's UVs back into the original set, then
        deletes the snapshot. We can't delete-and-rename instead because
        ``polyUVSet -delete`` refuses to remove the default ``map1`` set.
        """
        for shape, original_set, snap_set in snapshots:
            if not cmds.objExists(shape):
                continue
            all_sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            if snap_set not in all_sets:
                continue
            if snap_set == original_set:
                continue
            if original_set in all_sets:
                UvUtils._copy_uv_set_in_place(shape, snap_set, original_set)
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=original_set)
                cmds.polyUVSet(shape, delete=True, uvSet=snap_set)
            else:
                # A destructive op removed the original set; rename the
                # snapshot back into its place rather than selecting a set
                # that no longer exists (which raises RuntimeError and
                # would abort restoration of every remaining shape).
                cmds.polyUVSet(
                    shape, rename=True, uvSet=snap_set, newUVSet=original_set
                )
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=original_set)

    @staticmethod
    @CoreUtils.undoable
    def discard_uv_snapshot(snapshots: Sequence[UvSnapshot]) -> None:
        """Delete the snapshot UV sets without restoring them.

        Call after a destructive UV op succeeds and the user has signaled
        they're committing to the result.
        """
        for shape, original_set, snap_set in snapshots:
            if not cmds.objExists(shape):
                continue
            all_sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            if snap_set not in all_sets:
                continue
            # Deleting the current set leaves Maya to pick one; hand it back to
            # the set the snapshot was taken from.
            current = cmds.polyUVSet(shape, query=True, currentUVSet=True) or []
            if snap_set in current and original_set in all_sets:
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=original_set)
            cmds.polyUVSet(shape, delete=True, uvSet=snap_set)

    @staticmethod
    def find_uv_snapshots(
        objects: Sequence[Union[str, object]],
        prefix: str = "_uv_snap",
        stale_only: bool = False,
    ) -> List[UvSnapshot]:
        """The snapshot UV sets ``snapshot_uv_sets`` left on *objects*.

        A snapshot lives for the length of one destructive op and is restored or
        discarded before that op returns, so one still in the scene is the
        leftover of a run that died mid-op -- and a saved scene ships it as a
        real UV set, the second of which is ``TEXCOORD_1``, the lightmap
        channel (measured: 183 of 757 meshes on a production scene).

        Parameters:
            objects: Transforms or shapes to scan.
            prefix: The base name the snapshots were taken under.
            stale_only: Only snapshots an earlier session took -- a name from
                before the session stamp counts as earlier -- which no op that
                is still running can own.

        Returns:
            ``(shape, current_set, snapshot_set)`` per snapshot: the shape
            ``discard_uv_snapshot`` removes them in.
        """
        own = f"{prefix}_{UvUtils._SNAPSHOT_SESSION}_"
        found: List[UvSnapshot] = []
        seen = set()
        for obj in objects or []:
            shape = NodeUtils.get_shape(obj)
            if not shape:
                continue
            shape = str(shape)
            if shape in seen:
                continue
            seen.add(shape)
            if not cmds.attributeQuery("uvSet", node=shape, exists=True):
                continue
            current = (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [""])[0]
            for name in cmds.polyUVSet(shape, query=True, allUVSets=True) or []:
                if not name.startswith(f"{prefix}_"):
                    continue
                if stale_only and name.startswith(own):
                    continue
                found.append((shape, current, name))
        return found

    # cmds.transferAttributes sampleSpace codes, named as Maya's own Transfer
    # Attributes option box names them (scripts/others/performTransferAttributes.mel
    # builds this radio group and passes `selection - 1` as the flag value).
    SAMPLE_SPACES = {"world": 0, "object": 1, "uv": 2, "component": 3, "topology": 4}

    @staticmethod
    def _mesh_topology_signature(node: str) -> Optional[Tuple[int, int, int]]:
        """Counts that decide whether two meshes are topologically interchangeable,
        or None if ``node`` isn't polygonal -- ``polyEvaluate`` answers a non-mesh
        with the truthy STRING 'Nothing counted : no polygonal object is selected.'
        rather than raising, so an unmeasured node must never compare equal to
        another one and claim they share a topology.
        """
        counts = [
            cmds.polyEvaluate(node, **{flag: True})
            for flag in ("vertex", "edge", "face")
        ]
        return tuple(counts) if all(isinstance(c, int) for c in counts) else None

    @staticmethod
    def _current_uv_set(node: str) -> str:
        """The mesh's current UV set -- ``transferAttributes``' uv-space arguments
        name a set explicitly, and a mesh whose primary set was renamed has no
        ``map1`` for the historical hardcoded value to resolve against."""
        current = cmds.polyUVSet(node, query=True, currentUVSet=True) or []
        return current[0] if current else "map1"

    @classmethod
    def _bake_uvs_through_deformers(cls, target: str, transfer_nodes) -> None:
        """Move just-transferred UVs onto *target*'s input shape, then drop the
        transfer node — leaving the deformer stack standing.

        The capture/apply pair for :meth:`NodeUtils.bake_onto_input_shape`;
        see it for why neither ``delete -ch`` nor a plain write to the visible
        shape will do. The write is recorded, so one undo reverts the transfer.
        """
        from mayatk.core_utils.undo_recorder import UndoRecorder

        def apply(input_shape: str, captured) -> None:
            # Recorded: an undo puts back the input shape's own UV sets, and a
            # redo lands the transfer again.
            with (
                UndoRecorder.record() as recorder,
                recorder.state(
                    lambda: cls._uv_sets_state(input_shape),
                    lambda state: cls._put_uv_sets(input_shape, state, prune=True),
                ),
            ):
                cls._put_uv_sets(input_shape, captured)

        # Every set, not just the one transferAttributes claims to have written:
        # it ignores ``targetUvSpace`` (probed) and the deformers in between
        # never touch UVs, so copying the whole table across is both faithful
        # and a no-op for the sets the transfer left alone.
        NodeUtils.bake_onto_input_shape(
            target, transfer_nodes, cls._uv_sets_state, apply, label="transfer_uvs"
        )

    @staticmethod
    def _uv_sets_state(shape: str, uv_sets: Optional[Sequence[str]] = None) -> list:
        """Each UV set of *shape*, or just *uv_sets*, as ``(name, us, vs, counts,
        ids)``: the state :meth:`_put_uv_sets` writes back.

        Both take a fresh ``MFnMesh`` every call: creating a UV set through cmds
        invalidates any handle taken before it, and writing through a stale one
        is an ACCESS VIOLATION that takes Maya down with no traceback (repro'd
        in mayapy 2025) -- in an undo or a redo too.
        """
        fn = CoreUtils.get_mfn_mesh(shape)
        state = []
        for uv_set in fn.getUVSetNames() if uv_sets is None else uv_sets:
            us, vs = fn.getUVs(uv_set)
            counts, ids = fn.getAssignedUVs(uv_set)
            state.append((uv_set, list(us), list(vs), list(counts), list(ids)))
        return state

    @staticmethod
    def _put_uv_sets(shape: str, state, prune: bool = False) -> None:
        """Write each set of *state* (see :meth:`_uv_sets_state`) onto *shape*.

        A set *shape* lacks is created, and the set that was current stays
        current. ``prune`` also deletes every set *state* does not hold, so
        exactly its sets are put back.
        """
        fn = CoreUtils.get_mfn_mesh(shape)
        existing = set(fn.getUVSetNames())
        if prune:
            kept = {uv_set for uv_set, *_rest in state}
            for uv_set in existing - kept:
                fn.deleteUVSet(uv_set)
        # ``createUVSet`` makes the new set CURRENT; restore what was current
        # afterwards so a mesh whose lightmap set is selected doesn't quietly
        # come back with a different one active.
        was_current = fn.currentUVSetName()
        for uv_set, us, vs, counts, ids in state:
            if uv_set not in existing:
                fn.createUVSet(uv_set)
            fn.clearUVs(uv_set)
            if us:
                fn.setUVs(us, vs, uv_set)
                fn.assignUVs(counts, ids, uv_set)
        if was_current and was_current in fn.getUVSetNames():
            fn.setCurrentUVSetName(was_current)
        fn.updateSurface()

    @classmethod
    def _transfer_uvs_by_id(
        cls, source: str, target: str, tolerance: float = 1e-6
    ) -> Optional[str]:
        """Copy *source*'s UVs onto *target*'s OWN UV ids, when their layouts agree.

        The layouts agree when both meshes share topology (the same vertices per
        face, in order) and the same UV partition: two face-vertices share a UV
        id on one mesh exactly when they share one on the other. The UVs then
        only MOVED (a pack), and each target id takes its new value -- ids,
        assignments and anything keyed on them survive, which
        ``transferAttributes`` does not do (it renumbers the target to the
        source's order). Seams cut or welded mean the layout itself changed.

        Parameters:
            source (str): The mesh read, current UV set.
            target (str): The mesh written, current UV set.
            tolerance (float): UV distance below which two values are one.

        Returns:
            ``"unchanged"`` when every face-vertex already holds the source's
            UV (nothing is written), ``"ids"`` when the values were written in
            place, or None when the layouts differ (nothing is written; the
            caller transfers instead).
        """
        live = NodeUtils.get_shape(target)
        if not live:
            return None
        src, dst = CoreUtils.get_mfn_mesh(source), CoreUtils.get_mfn_mesh(live)
        s_counts, s_verts = src.getVertices()
        d_counts, d_verts = dst.getVertices()
        if list(s_counts) != list(d_counts) or list(s_verts) != list(d_verts):
            return None
        s_set, d_set = cls._current_uv_set(source), cls._current_uv_set(target)
        s_counts, s_ids = src.getAssignedUVs(s_set)
        d_counts, d_ids = dst.getAssignedUVs(d_set)
        if list(s_counts) != list(d_counts) or len(s_ids) != len(d_ids):
            return None
        s_us, s_vs = src.getUVs(s_set)
        d_us, d_vs = dst.getUVs(d_set)
        us, vs = list(d_us), list(d_vs)
        d_of, s_of = {}, {}
        changed = False
        for s_id, d_id in zip(s_ids, d_ids):
            # One id per id, both ways: a cut splits one target id across two
            # source ids, a weld joins two into one.
            if (
                d_of.setdefault(s_id, d_id) != d_id
                or s_of.setdefault(d_id, s_id) != s_id
            ):
                return None
            u, v = s_us[s_id], s_vs[s_id]
            if abs(u - d_us[d_id]) > tolerance or abs(v - d_vs[d_id]) > tolerance:
                changed = True
            us[d_id], vs[d_id] = u, v
        if not changed:
            return "unchanged"
        return (
            "ids"
            if cls._set_uv_values(target, d_set, us, vs, d_counts, d_ids)
            else None
        )

    @classmethod
    def _set_uv_values(cls, target: str, uv_set: str, us, vs, counts, ids) -> bool:
        """Write *us* / *vs* onto *target*'s existing UV ids in *uv_set* (recorded).

        Lands where it sticks: on an undeformed mesh its construction history is
        deleted first (what the transfer path does after ``transferAttributes``);
        on a deformed one it goes to the input shape the stack reads, whose
        history is baked the way :meth:`NodeUtils.bake_onto_input_shape` does it.

        Returns:
            False when the input shape's UV layout is not the visible one's, so
            the ids planned against cannot be written there (nothing written).
        """
        from mayatk.core_utils.undo_recorder import UndoRecorder

        if NodeUtils.get_deformers(target):
            NodeUtils.delete_history(target)
            shape = NodeUtils.get_input_shape(target)
            if not shape or shape == NodeUtils.get_shape(target):
                return False
            fn = CoreUtils.get_mfn_mesh(shape)
            if uv_set not in fn.getUVSetNames():
                return False
            got_counts, got_ids = fn.getAssignedUVs(uv_set)
            if list(got_counts) != list(counts) or list(got_ids) != list(ids):
                return False
        else:
            shape = NodeUtils.get_shape(target)
            if cmds.listConnections(f"{shape}.inMesh", source=True, destination=False):
                cmds.delete(target, constructionHistory=True)
                shape = NodeUtils.get_shape(target)
        with (
            UndoRecorder.record() as recorder,
            recorder.state(
                lambda: cls._uv_sets_state(shape, [uv_set]),
                lambda state: cls._put_uv_sets(shape, state),
            ),
        ):
            fn = CoreUtils.get_mfn_mesh(shape)
            fn.setUVs(us, vs, uv_set)
            fn.updateSurface()
        cmds.dgdirty(shape)
        return True

    @classmethod
    @CoreUtils.undoable
    def transfer_uvs(
        cls,
        source: Union[str, object, List[Union[str, object]]],
        target: Union[str, object, List[Union[str, object]]],
        tolerance: float = 0.1,
        match_by_similarity: bool = True,
        sample_space: str = "auto",
        preserve_uv_ids: bool = False,
    ) -> List[Tuple[str, str, str]]:
        """Transfers UVs from source meshes to target meshes. This method is
        topology-agnostic and can work with different mesh structures.

        Parameters:
            source (Union[str, object, List]): The source mesh(es) from which to transfer UVs.
            target (Union[str, object, List]): The target mesh(es) to which UVs will be transferred.
            tolerance (float): The geometric similarity tolerance, used only when
                ``match_by_similarity`` is True. Defaults to 0.1.
            match_by_similarity (bool): When True (default), ``source``/``target`` are
                treated as unordered groups and paired up by geometric similarity
                (bounding-box volume + vertex count). Set False when the caller
                already supplies verified, positionally-ordered (source, target)
                pairs -- similarity matching would then be redundant, and risks
                either rejecting a known-correct pair that falls under
                ``tolerance`` or cross-wiring two pairs of near-identical geometry
                (e.g. duplicate/mirrored parts) since matches aren't mutually exclusive.
            sample_space (str): How ``transferAttributes`` samples the source, one of
                ``SAMPLE_SPACES`` or ``"auto"`` (default). Auto picks per pair, which is
                what makes the transfer topology-agnostic: matching topology transfers in
                ``topology`` space -- exact, and independent of where either mesh sits --
                while any other pair falls back to a spatial ``object``-space sample.
                Object rather than world, because a UV donor is normally staged off to
                the side of its target, and world space would then sample the whole
                target from whichever corner of the source happens to be nearest.
            preserve_uv_ids (bool): Keep the target's UV ids where its UV layout
                survives. ``transferAttributes`` renumbers the target's ``map[]`` ids
                to the source's order, which breaks anything keyed on them. With
                this on, a topology pair whose UVs share one partition (the UVs
                only moved, as in a pack) takes the new values on its own ids, and
                one whose face-vertices already hold the source's UVs is not
                written at all; a pair whose seams differ is transferred as before.

        Returns:
            List[Tuple[str, str, str]]: One ``(source, target, sample_space_used)`` per
            transfer performed -- with *preserve_uv_ids*, ``"ids"`` for a write onto
            the target's own ids and ``"unchanged"`` for a pair left as it was.
            Empty when similarity matching paired nothing -- the caller can't
            otherwise distinguish that from a completed run.

        Note:
            A target carrying DEFORMERS keeps them: the UVs are baked into its
            input shape instead of the transfer being flattened with a Delete
            History, which would unbind a rigged mesh. That write is recorded
            (see ``_bake_uvs_through_deformers``), so one undo reverts the
            transfer there too. An undeformed target behaves exactly as before.
        """
        if sample_space != "auto" and sample_space not in cls.SAMPLE_SPACES:
            raise ValueError(
                f"sample_space must be 'auto' or one of "
                f"{sorted(cls.SAMPLE_SPACES)} (got {sample_space!r})."
            )

        if match_by_similarity:
            pairs = CoreUtils.build_mesh_similarity_mapping(
                source, target, tolerance
            ).items()
        else:
            src_list = CoreUtils.as_strings(source)
            dst_list = CoreUtils.as_strings(target)
            if len(src_list) != len(dst_list):
                raise ValueError(
                    "source and target must be the same length when "
                    f"match_by_similarity=False (got {len(src_list)} vs {len(dst_list)})."
                )
            pairs = zip(src_list, dst_list)

        # A fan-out (transfer_uvs_to_similar passes one source against N targets)
        # would otherwise re-probe the same source once per pair. Safe to cache:
        # this transfer writes only UVs, so no pair can change another's counts.
        topo_cache = {}

        def topology(node):
            if node not in topo_cache:
                topo_cache[node] = cls._mesh_topology_signature(node)
            return topo_cache[node]

        transferred = []
        for source_name, target_name in pairs:
            if sample_space == "auto":
                src_topo = topology(source_name)
                space = (
                    "topology"
                    if src_topo is not None and src_topo == topology(target_name)
                    else "object"
                )
            else:
                space = sample_space

            if preserve_uv_ids and space == "topology":
                kept = cls._transfer_uvs_by_id(source_name, target_name)
                if kept is not None:
                    transferred.append((source_name, target_name, kept))
                    continue

            # A rigged target must keep its deformers: the old unconditional
            # `delete(ch=True)` here is Maya's Delete History, so unwrapping a
            # skinned mesh (auto_unwrap, the RizomUV bridge, the UV panel's
            # Transfer) silently deleted its skinCluster.
            deformed = bool(NodeUtils.get_deformers(target_name))
            nodes = cmds.transferAttributes(
                source_name,
                target_name,
                transferPositions=False,
                transferNormals=False,
                transferUVs=2,
                transferColors=0,
                sampleSpace=cls.SAMPLE_SPACES[space],
                sourceUvSpace=cls._current_uv_set(source_name),
                targetUvSpace=cls._current_uv_set(target_name),
                searchMethod=3,
                flipUVs=False,
                colorBorders=True,
            )
            if deformed:
                cls._bake_uvs_through_deformers(target_name, nodes)
            else:
                cmds.delete(target_name, ch=True)  # Clean up history on target
            transferred.append((source_name, target_name, space))

        return transferred

    @classmethod
    @CoreUtils.undoable
    def transfer_uvs_to_similar(
        cls,
        source: Union[str, object],
        candidates: Optional[List[Union[str, object]]] = None,
        tolerance: float = 0.9,
    ) -> List[str]:
        """Transfer UVs from one source mesh to every geometrically similar mesh.

        Unlike ``transfer_uvs`` (which pairs two groups one-to-one), this fans a
        single source out to any number of look-alike targets: duplicate meshes
        identified by bounding-box volume + vertex count. True Maya instances of
        the source are excluded (they share its shape, so their UVs already
        match), and each instance group among the candidates receives one
        transfer via a single representative -- the shared shape covers the rest.

        Parameters:
            source (Union[str, object]): The mesh (transform) whose UVs are copied.
                Must resolve to exactly one mesh.
            candidates (Optional[List]): Pool to search for similar meshes; groups
                are resolved to their leaf meshes. None (default) searches every
                mesh in the scene.
            tolerance (float): Minimum similarity score (0-1) a candidate must
                reach. Deliberately stricter than ``transfer_uvs``'s pairing
                default: a fan-out transfer accepts every candidate over the
                threshold, so a loose value sprays UVs onto merely similar-sized
                geometry.

        Returns:
            List[str]: The target transforms (long names) that received the transfer.
        """
        src_meshes = NodeUtils.get_unique_children(source)
        if len(src_meshes) != 1:
            raise ValueError(
                f"source must resolve to exactly one mesh (got {len(src_meshes)}: "
                f"{src_meshes})."
            )
        src = src_meshes[0]
        if not cmds.listRelatives(src, shapes=True, noIntermediate=True, type="mesh"):
            raise ValueError(f"source has no polygon mesh shape: {src}")

        if candidates is None:
            pool = NodeUtils.list_transforms(
                type="mesh", long=True, noIntermediate=True
            )
        else:
            pool = NodeUtils.get_unique_children(candidates)

        # The source and its true instances share one shape -- transferring to
        # them is at best a no-op, so drop the whole instance group.
        exclude = set(
            cmds.ls(
                NodeUtils.get_instances(src, return_parent_objects=True) or [src],
                long=True,
            )
        )
        pool = [
            t
            for t in dict.fromkeys(cmds.ls(pool, long=True) or [])
            if t not in exclude
            and cmds.listRelatives(t, shapes=True, noIntermediate=True, type="mesh")
        ]
        # One representative per candidate instance group (full DAG paths).
        pool = NodeUtils.filter_duplicate_instances(pool)

        targets = sorted(
            t for t in pool if CoreUtils._calculate_mesh_similarity(src, t) >= tolerance
        )
        if targets:
            cls.transfer_uvs([src] * len(targets), targets, match_by_similarity=False)
        return targets

    @staticmethod
    def reorder_uv_sets(obj: str, new_order: list[str]) -> None:
        """Reorder UV sets of the given object to match the specified new order.
        This method will raise a ValueError if the new order does not match the existing UV sets.

        Parameters:
            obj (str): The object whose UV sets will be reordered.
            new_order (list[str]): The desired order of UV sets.
        """
        # The renderable shape, by full path -- falling back to *obj* itself so an
        # intermediate shape passed deliberately is still reordered (get_shape
        # filters those out and would answer None).
        shape = str(NodeUtils.get_shape(obj) or obj)
        existing = cmds.polyUVSet(shape, query=True, allUVSets=True) or []

        if set(existing) != set(new_order):
            raise ValueError("new_order must match the set of existing UV sets")

        for i in range(1, len(new_order)):
            current = new_order[i]
            insert_after = new_order[i - 1]

            # Only reorder if order is incorrect
            if existing.index(current) < existing.index(insert_after):
                cmds.polyUVSet(
                    shape, reorder=True, uvSet=current, newUVSet=insert_after
                )
                existing = cmds.polyUVSet(shape, query=True, allUVSets=True) or []

    @staticmethod
    def _lightmap_channel_order(
        all_sets: Sequence[str], lightmap_set: str
    ) -> Optional[List[str]]:
        """Channel order putting the texture set at 0 and *lightmap_set* at 1.

        Channel 1 is the index engines bind. Pure list math, and it belongs over the
        shape's CURRENT set list -- never a snapshot taken before a set was created
        or projected: :meth:`reorder_uv_sets` rejects any order that disagrees with
        the scene, so a stale one turns ordinary drift into a ValueError that takes
        a whole multi-object run down with it.

        Returns:
            The order, or None when there is nothing to order -- the lightmap is
            the only set, or it isn't on the shape at all.
        """
        sets_ = list(dict.fromkeys(all_sets or []))
        primary = next((s for s in sets_ if s != lightmap_set), None)
        if not primary or lightmap_set not in sets_:
            return None
        return [primary, lightmap_set] + [
            s for s in sets_ if s not in (primary, lightmap_set)
        ]

    @staticmethod
    def _has_live_history(shape: str) -> bool:
        """True when the shape's mesh is produced by an upstream DG node.

        A shape driven through ``inMesh`` rebuilds its output from that chain every
        time the DG evaluates, so anything written straight into the shape's mesh
        data -- ``MFnMesh.setUVs`` / ``assignUVs`` -- is discarded on the next tick.
        Measured in mayapy 2025 on a plain ``polyCube``: 24 UVs readable through the
        API right after the write, 0 once the graph is evaluated; the same write on a
        history-free shape keeps all 24, because there the shape owns its mesh data.
        """
        return bool(
            cmds.listConnections(f"{shape}.inMesh", source=True, destination=False)
        )

    @classmethod
    def _write_loop_uvs(
        cls,
        shape: str,
        uv_set: str,
        counts: Sequence[int],
        us: Sequence[float],
        vs: Sequence[float],
    ) -> bool:
        """Write per-LOOP (face-vertex) UVs into *uv_set*, history or not.

        ``us``/``vs`` are one value per LOOP, in ``MFnMesh.getVertices`` order, and
        land unshared: loop *i* gets its own UV, which is what a lightmap needs.

        A history-free shape takes the direct ``MFnMesh`` write -- fastest, and it
        adds nothing to the scene. A shape with a live chain cannot: see
        :meth:`_has_live_history`. There the values have to become part of the graph,
        WITHOUT deleting the artist's history (destructive) and without leaving a
        donor mesh behind (``transferAttributes`` transfers exactly, but the result
        reverts the moment the node or its source goes away -- verified). So:

        1. ``polyForceUV -unitize`` -- one UV per face-vertex, fully unshared, the
           layout topology the buffer is authored in. It leaves a ``polyTweakUV``
           node wired to the set's ``uvSetTweakLocation``: a DG-resident, file-saved
           home for the values that needs no external geometry.
        2. Zero that node's offsets and read the unitized baseline back.
        3. Bulk-write ``desired - baseline`` into ``uvTweak`` in ONE ``setAttr``.

        Returns:
            True when the SCENE holds the UVs afterwards -- confirmed through
            ``cmds`` after an evaluation, never through the mesh cache the broken
            write used to read back from.
        """
        shape = str(shape)
        loops = int(sum(counts))
        if not loops:
            return False

        if not cls._has_live_history(shape):
            from mayatk.core_utils.undo_recorder import UndoRecorder

            with (
                UndoRecorder.record() as recorder,
                recorder.state(
                    lambda: cls._uv_sets_state(shape, [uv_set]),
                    lambda state: cls._put_uv_sets(shape, state),
                ),
            ):
                # A fresh handle, as _uv_sets_state takes: see it for why.
                fn = CoreUtils.get_mfn_mesh(shape)
                fn.setUVs(list(us), list(vs), uv_set)
                fn.assignUVs(list(counts), list(range(loops)), uv_set)
            return bool(
                cmds.polyEvaluate(shape, uvcoord=True, uvSetName=uv_set) == loops
            )

        return cls._write_loop_uvs_through_dg(shape, uv_set, counts, us, vs)

    @staticmethod
    def _write_loop_uvs_through_dg(
        shape: str,
        uv_set: str,
        counts: Sequence[int],
        us: Sequence[float],
        vs: Sequence[float],
    ) -> bool:
        """The history-safe half of :meth:`_write_loop_uvs`. See it for the why."""
        import maya.api.OpenMaya as om

        loops = int(sum(counts))
        prev = (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None])[0]
        try:
            cmds.polyUVSet(shape, currentUVSet=True, uvSet=uv_set)
            cmds.polyForceUV(f"{shape}.f[*]", unitize=True, uvSetName=uv_set)
            # The node polyForceUV leaves behind -- nearest the shape wins, that is
            # the one whose offsets reach the output. Matched on the set name so a
            # tweak node belonging to the texture channel is never written into.
            tweak = next(
                (
                    n
                    for n in (cmds.listHistory(shape) or [])
                    if cmds.nodeType(n) == "polyTweakUV"
                    and cmds.getAttr(f"{n}.uvSetName") == uv_set
                ),
                None,
            )
            if not tweak:
                cmds.warning(f"[uv-layout] {shape}: no UV tweak node to write through.")
                return False

            sel = om.MSelectionList()
            sel.add(shape)
            n_uv = om.MFnMesh(sel.getDagPath(0)).numUVs(uv_set)
            if n_uv != loops:
                cmds.warning(
                    f"[uv-layout] {shape}: unitize produced {n_uv} UVs for {loops} "
                    "loops; skipped rather than scrambled."
                )
                return False

            span = f"{tweak}.uvTweak[0:{n_uv - 1}]"
            # Zero FIRST: a re-bake reuses the same tweak node, so without this the
            # baseline read below would be the previous run's offsets and the new
            # layout would land doubled.
            cmds.setAttr(span, *([0.0] * (n_uv * 2)), type="float2")
            cmds.dgdirty(shape)
            cmds.polyEvaluate(shape, face=True)

            sel = om.MSelectionList()
            sel.add(shape)
            fn = om.MFnMesh(sel.getDagPath(0))
            base_u, base_v = fn.getUVs(uv_set)
            _counts, ids = fn.getAssignedUVs(uv_set)
            if len(ids) != loops:
                cmds.warning(
                    f"[uv-layout] {shape}: {len(ids)} UV assignments for {loops} "
                    "loops; skipped."
                )
                return False

            offsets = [0.0] * (n_uv * 2)
            for loop_i, uv_id in enumerate(ids):
                offsets[uv_id * 2] = us[loop_i] - base_u[uv_id]
                offsets[uv_id * 2 + 1] = vs[loop_i] - base_v[uv_id]
            cmds.setAttr(span, *offsets, type="float2")

            # Confirm through the SCENE. The whole defect this guards against reads
            # back perfectly through MFnMesh and holds nothing once the DG ticks, so
            # the check has to force an evaluation and go through cmds.
            cmds.dgdirty(shape)
            return bool(
                cmds.polyEvaluate(shape, uvcoord=True, uvSetName=uv_set) == loops
            )
        finally:
            if prev in (cmds.polyUVSet(shape, query=True, allUVSets=True) or []):
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=prev)

    @staticmethod
    def export_uv_layout(objects, uv_set: str = None) -> dict:
        """Read each mesh's *uv_set* as a per-loop layout, for :meth:`apply_uv_layout`.

        The sending half of the layout hand-off, in the format of its twin
        ``btk.UvUtils.export_uv_layout``: per LOOP (face-vertex), never per
        vertex -- lightmap islands are cut at seams, where one vertex carries
        several UVs -- with the polygon vertex-count sequence and the vertex
        total as the fingerprint :meth:`apply_uv_layout` checks before it
        replays the layout. Replayed onto a mesh of the same topology it is the
        same layout, loop for loop: how a texture transfer gives a target its
        source's lightmap UVs.

        Parameters:
            objects: Mesh transforms or shapes.
            uv_set: The set to read; default each mesh's lightmap set
                (``UvDiagnostics.find_lightmap_uv_set``, else
                ``LIGHTMAP_UV_SET``).

        Returns:
            dict: ``{object: {"uv_set", "poly_counts", "num_verts", "uvs"}}``,
            keyed by the caller's own spelling of each object; ``uvs`` is
            base64 little-endian float32 ``[u0, v0, u1, v1, ...]`` in loop
            order, (0, 0) on a face the set leaves unmapped. A mesh without the
            set is left out.
        """
        import array
        import base64
        import sys

        from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics

        out = {}
        for obj in ptk.make_iterable(objects):
            shape = NodeUtils.get_shape(str(obj))
            if not shape:
                continue
            shape = str(shape)
            name = (
                uv_set
                or UvDiagnostics.find_lightmap_uv_set(shape)
                or UvDiagnostics.LIGHTMAP_UV_SET
            )
            if name not in (cmds.polyUVSet(shape, query=True, allUVSets=True) or []):
                continue
            fn = CoreUtils.get_mfn_mesh(shape)
            counts, _verts = fn.getVertices()
            mapped, ids = fn.getAssignedUVs(name)
            us, vs = fn.getUVs(name)
            buf = array.array("f")
            uv_ids = iter(ids)
            for count, has in zip(counts, mapped):
                face = [next(uv_ids) for _ in range(has)]
                if has == count:
                    for uid in face:
                        buf.extend((us[uid], vs[uid]))
                else:  # a face carries all of its UVs or none
                    buf.extend([0.0] * (2 * count))
            if sys.byteorder != "little":  # pin the wire format, not the host's
                buf.byteswap()
            out[obj] = {
                "uv_set": name,
                "poly_counts": [int(c) for c in counts],
                "num_verts": fn.numVertices,
                "uvs": base64.b64encode(buf.tobytes()).decode("ascii"),
            }
        return out

    @staticmethod
    @CoreUtils.undoable
    def apply_uv_layout(layouts: dict, uv_set: str = None, quiet: bool = False) -> dict:
        """Write UV layouts authored in ANOTHER application onto these meshes.

        The receiving half of ``btk.UvUtils.export_uv_layout``. It exists so a tool that
        legitimately owns a UV job end to end -- the Blender lightmap bake generates,
        packs and atlases its own layout -- can hand the finished result back, instead of
        Maya authoring a second, different layout that the baked texels would not match.

        Applied per LOOP (face-vertex) with unshared UVs, which is what a lightmap needs:
        its islands are cut at seams, where one vertex carries several distinct UVs.

        A layout is only meaningful on the topology it was made from, so each is verified
        against the mesh's polygon vertex-count sequence and vertex total before anything
        is written; a mesh edited since the hand-off is skipped rather than given
        scrambled UVs. Rejections are per object -- the rest still apply.

        **Construction history is preserved, and the write survives it.** A mesh whose
        shape is driven through ``inMesh`` rebuilds its output from that chain on every
        DG evaluation, so a raw ``MFnMesh`` write lands NOTHING -- it reads back through
        the API until the graph ticks and is gone after. Meshes with history therefore
        take a DG route (:meth:`_write_loop_uvs`) that becomes part of the chain instead
        of deleting it; history-free meshes keep the direct write. Either way the result
        is confirmed against the evaluated scene before a mesh is reported as applied.

        **Undo covers the new set, not an overwrite.** On a history-free mesh the write
        goes through ``MFnMesh``, which Maya does not record, so undoing only removes a
        UV set this created (taking its UVs with it); re-running over an EXISTING set
        replaces those UVs irreversibly. For the lightmap workflow the supported undo is
        ``LightmapBaker.revert_lightmap`` / the panel's Revert Selected.

        Parameters:
            layouts: ``{object: {"uv_set", "poly_counts", "num_verts", "uvs"}}`` where
                ``uvs`` is base64 little-endian float32 ``[u0, v0, ...]`` in loop order.
            uv_set: Override the set name to write into (default: the layout's own).
            quiet: Suppress per-object logging.

        Returns:
            dict: ``{object: uv_set}`` for each mesh actually written -- keyed by the
            caller's own key, so a rejected mesh is simply absent and the caller can
            skip it downstream without re-deriving shapes.
        """
        import array
        import base64
        import sys

        import maya.api.OpenMaya as om

        from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics

        applied = {}
        for obj, layout in (layouts or {}).items():
            shape = NodeUtils.get_shape(obj)
            if not shape or not layout:
                continue
            sel = om.MSelectionList()
            sel.add(str(shape))
            fn = om.MFnMesh(sel.getDagPath(0))
            counts, _ids = fn.getVertices()

            expected = [int(c) for c in (layout.get("poly_counts") or [])]
            if list(counts) != expected or fn.numVertices != layout.get("num_verts"):
                cmds.warning(
                    f"[uv-layout] {shape}: topology changed since the layout was made "
                    f"({fn.numPolygons} polys / {fn.numVertices} verts vs "
                    f"{len(expected)} / {layout.get('num_verts')}); skipped."
                )
                continue

            buf = array.array("f")
            buf.frombytes(base64.b64decode(layout["uvs"]))
            if sys.byteorder != "little":  # the wire format is pinned little-endian
                buf.byteswap()
            loops = int(sum(counts))
            if len(buf) != loops * 2:
                cmds.warning(
                    f"[uv-layout] {shape}: expected {loops * 2} floats, "
                    f"got {len(buf)}; skipped."
                )
                continue

            # Prefer the set this scene ALREADY calls its lightmap, so a layout
            # arriving from another app overwrites that channel instead of parking
            # a second one beside it. Maya UV set names are case-sensitive and the
            # two ends spell the default differently (blendertk "Lightmap",
            # mayatk "lightmap"), so honoring the incoming name blindly left the
            # previous bake's set behind on every hand-off. An explicit uv_set
            # argument still wins -- that is the caller overriding on purpose.
            detected = UvDiagnostics.find_lightmap_uv_set(shape)
            name = (
                uv_set
                or detected
                or layout.get("uv_set")
                or UvDiagnostics.LIGHTMAP_UV_SET
            )
            pre = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            prev_current = (
                cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None]
            )[0]
            created = name not in pre
            if created:
                # A DG op: the set survives an evaluation on a mesh with history,
                # unlike the UV data itself. ``_write_loop_uvs`` re-acquires its own
                # MFnMesh afterwards -- writing through a handle taken before a cmds
                # UV-set create is an ACCESS VIOLATION that takes Maya down with no
                # traceback (repro'd in mayapy 2025).
                cmds.polyUVSet(shape, create=True, uvSet=name)

            try:
                wrote = UvUtils._write_loop_uvs(
                    shape, name, list(counts), list(buf[0::2]), list(buf[1::2])
                )
            except Exception as e:  # noqa: BLE001
                # Per object, same contract as the topology rejection above: a
                # locked or referenced shape costs only itself, never the rest of a
                # hundreds-of-objects hand-off.
                cmds.warning(f"[uv-layout] {shape}: UV write failed ({e}).")
                wrote = False

            if not wrote:
                cmds.warning(
                    f"[uv-layout] {shape}: UV write did not reach the scene; skipped."
                )
                if created:  # never leave an empty set posing as a lightmap
                    try:
                        cmds.polyUVSet(shape, delete=True, uvSet=name)
                    except Exception as e:  # noqa: BLE001
                        cmds.warning(
                            f"[uv-layout] {shape}: could not remove '{name}' ({e})."
                        )
                if prev_current in (
                    cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                ):
                    cmds.polyUVSet(shape, currentUVSet=True, uvSet=prev_current)
                continue

            # `name == detected` covers a scene whose lightmap channel is named by
            # one of the other recognized conventions (UV2, UVChannel_2): it is the
            # lightmap by detection, so it earns the tag and channel 1 too.
            if name == detected or "lightmap" in name.strip().lower():
                # Mirror create_lightmap_uvs: the lightmap belongs at channel 1 (the
                # index engines bind) and carries the tag that makes detection
                # unambiguous, so a layout that arrived from outside is
                # indistinguishable downstream from one authored here.
                order = UvUtils._lightmap_channel_order(
                    cmds.polyUVSet(shape, query=True, allUVSets=True) or [], name
                )
                if order:
                    try:
                        UvUtils.reorder_uv_sets(shape, order)
                    except Exception as e:
                        cmds.warning(
                            f"[uv-layout] {shape}: could not reorder UV sets ({e})."
                        )
                if not cmds.attributeQuery(
                    UvDiagnostics.LIGHTMAP_UV_TAG, node=shape, exists=True
                ):
                    cmds.addAttr(
                        shape, longName=UvDiagnostics.LIGHTMAP_UV_TAG, dataType="string"
                    )
                cmds.setAttr(
                    f"{shape}.{UvDiagnostics.LIGHTMAP_UV_TAG}", name, type="string"
                )

            all_now = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            restore = (
                prev_current if prev_current in all_now else (all_now or [None])[0]
            )
            if restore:
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=restore)

            applied[obj] = name
            if not quiet:
                om.MGlobal.displayInfo(
                    f"[uv-layout] {shape}: wrote {loops} UVs into '{name}'."
                )
        return applied

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.preserved_selection()  # polyAutoProjection selects the faces it projects
    def create_lightmap_uvs(
        cls,
        objects,
        uv_set: str = None,
        map_size: int = 1024,
        planes: int = 6,
        force: bool = False,
        freeze_history: bool = False,
        quiet: bool = False,
    ) -> dict:
        """Ensure each mesh has a packed, non-overlapping lightmap UV set.

        Native (``polyAutoProjection``) -- no RizomUV dependency. For each mesh:
        a *valid* existing lightmap (non-overlapping, within 0-1) is reused
        unless ``force``, moved to UV channel index 1 when it sits elsewhere
        (its UVs kept); otherwise a new set is auto-projected and packed into
        the unit square with gutter padding (:meth:`calculate_uv_padding`),
        placed at UV channel index 1 (the lightmap channel engines bind), and
        tagged on the shape (``UvDiagnostics.LIGHTMAP_UV_TAG``) so downstream
        tools detect it unambiguously and cleanup never deletes it.

        Parameters:
            objects (str/obj/list): Meshes / transforms to process.
            uv_set (str): Lightmap set name. Default ``LIGHTMAP_UV_SET``.
            map_size (int): Target lightmap resolution. The islands' gutter is
                :meth:`calculate_uv_padding` normalized -- 1/256 of the layout at
                any size (a texel at 256 px) -- so it does not change the result.
            planes (int): ``polyAutoProjection`` planes (6 = axis-aligned box).
            force (bool): Regenerate even if a valid lightmap set is present.
            freeze_history (bool): If True, bake the projection and delete
                construction history (final baked lightmap UVs, no live unwrap
                history) -- appropriate for export-bound meshes. Default False
                preserves modeling history: a mesh with history gets the
                projection as a live node in it; a mesh without stays without.
            quiet (bool): Suppress logging.

        Returns:
            dict: ``{shape: {"uv_set": str, "created": bool, "reused": bool,
            "bakeable": bool}}`` -- ``bakeable`` False when a regenerated
            layout still fails :meth:`UvDiagnostics.is_bakeable_lightmap`,
            keyed by the RENDERABLE shape's full DAG path (never the orig shape of
            a deformed mesh, and never a leaf name two groups could share).
            ``uv_set`` is the set that actually exists, which is not necessarily
            the one requested -- Maya uniquifies a colliding name. Rejections are
            per object: a mesh that can't take a lightmap is logged and left out,
            the rest still apply.
        """
        from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics

        uv_set = uv_set or UvDiagnostics.LIGHTMAP_UV_SET
        # Normalized padding is map-size-independent (~0.39%); as a percentage
        # for polyAutoProjection's percentageSpace gutter.
        pct = cls.calculate_uv_padding(map_size, normalize=True) * 100.0

        results: dict = {}
        # as_strings: one transform comes back as a bare name, not a list.
        for obj in CoreUtils.as_strings(NodeUtils.get_transform_node(objects)):
            # The RENDERABLE shape, as a full path. A deformed mesh also carries an
            # orig (intermediate) shape, and ``get_shape_node`` hands back both in
            # hash order -- so which one got the lightmap was a coin flip per
            # process, and losing it wrote the set onto a shape nothing renders,
            # leaving the baked shape with no UV2. The full path matters too: the
            # short name it returns goes ambiguous the moment two groups share a
            # leaf name.
            shape = NodeUtils.get_shape(obj)
            if not shape:
                continue
            shape = str(shape)
            if not cmds.attributeQuery("uvSet", node=shape, exists=True):
                continue

            # Per object, so one mesh that can't take a lightmap -- a locked or
            # referenced shape, a projection Maya refuses -- costs only itself.
            # A whole-selection bake is the normal unit of work here (hundreds of
            # objects), and losing all of it to one bad mesh is the expensive
            # failure. Same contract as apply_uv_layout: rejections are per object.
            prev_current = None
            pre = None  # the mesh's sets before one is made for it
            try:
                prev_current = (
                    cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None]
                )[0]

                # Reuse an existing, valid lightmap unless forced -- at index 1,
                # where every lightmaps record reads it: one reused where it
                # sat was refused at publish, by a fix naming this call. A
                # reorder keeps the UVs, so a bake on them stays valid.
                existing_lm = UvDiagnostics.find_lightmap_uv_set(shape)
                if (
                    existing_lm
                    and not force
                    and UvDiagnostics.is_bakeable_lightmap(shape, existing_lm)
                ):
                    sets_now = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                    order = cls._lightmap_channel_order(sets_now, existing_lm)
                    if order and list(dict.fromkeys(sets_now)) != order:
                        try:
                            cls.reorder_uv_sets(shape, order)
                        except Exception as e:  # noqa: BLE001 - usable where it is
                            cmds.warning(
                                f"[lightmap-uv] {shape}: could not move "
                                f"{existing_lm!r} to index 1 ({e})."
                            )
                    if prev_current:
                        cmds.polyUVSet(shape, currentUVSet=True, uvSet=prev_current)
                    results[shape] = {
                        "uv_set": existing_lm,
                        "created": False,
                        "reused": True,
                        "bakeable": True,  # the reuse condition
                    }
                    continue

                pre = list(
                    dict.fromkeys(
                        cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                    )
                )

                # Regenerate INTO the set this scene already calls its lightmap,
                # rather than adding a second one under our own spelling. Maya UV
                # set names are case-sensitive, so a mesh carrying a bake from the
                # Blender bridge ("Lightmap") used to come out of an Arnold re-bake
                # holding BOTH -- the stale one orphaned at channel 2, still in
                # every export. It also keeps creation and the bake target on the
                # same set: _bake_to_lightmap_uvs resolves what to bake with this
                # same detection, so a differently-named channel meant creating one
                # set and baking another.
                target = existing_lm or uv_set
                if target not in pre:
                    cmds.polyUVSet(shape, create=True, uvSet=target)
                    # Maya silently uniquifies a colliding set name (asking for
                    # `map1` on a mesh that has one yields `map11`) instead of
                    # raising, so the set that now exists -- not the name we asked
                    # for -- is the authority on what to project into, tag and
                    # report.
                    added = [
                        s
                        for s in (
                            cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                        )
                        if s not in pre
                    ]
                    if target not in added and added:
                        target = added[0]
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=target)
                # Only a mesh WITH history gets the projection as a node in it.
                # One nothing drives has none to preserve, and a live unwrap
                # would re-run on any later upstream edit -- moving the lightmap
                # UVs out from under the map baked on them -- behind an orig
                # copy of the mesh that carries its unused vertices into Maya's
                # "invalid or unused components" warning at every open (a
                # production table, 2026-10-02).
                historic = bool(
                    cmds.listConnections(
                        f"{shape}.inMesh", source=True, destination=False
                    )
                )
                cmds.polyAutoProjection(
                    f"{shape}.f[*]",
                    layoutMethod=0,
                    layout=2,  # pack into the unit (0-1) square
                    optimize=1,
                    planes=planes,
                    percentageSpace=pct,
                    createNewMap=False,
                    constructionHistory=historic,
                )

                if freeze_history:
                    # Bake the projection into the mesh and drop its construction
                    # history -- final baked lightmap UVs with no live unwrap node,
                    # for export-bound static meshes. Deformer-safe: a skinned
                    # mesh keeps its bind (the flag means "no live unwrap node",
                    # never "unrig this").
                    NodeUtils.delete_history(obj)

                # Place the texture set at channel 0 and the lightmap at channel 1
                # (the index engines bind), keeping any other sets after it;
                # polyAutoProjection can leave the projected set at index 0.
                # Read from the LIVE set list rather than the pre-projection
                # snapshot: reorder_uv_sets rejects any order that doesn't match the
                # scene, so a stale one turned any drift in between -- a set added
                # by the projection, a name Maya uniquified -- into a ValueError
                # that aborted the whole bake over a single mesh.
                now = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                order = cls._lightmap_channel_order(now, target)
                if order:
                    try:
                        cls.reorder_uv_sets(shape, order)
                    except Exception as e:
                        # The set is usable even at the wrong index -- keep the tag
                        # and report it rather than dropping the mesh entirely.
                        cmds.warning(
                            f"[lightmap-uv] {shape}: could not reorder UV sets ({e})."
                        )

                # Tag the shape so downstream detection is unambiguous.
                if not cmds.attributeQuery(
                    UvDiagnostics.LIGHTMAP_UV_TAG, node=shape, exists=True
                ):
                    cmds.addAttr(
                        shape, longName=UvDiagnostics.LIGHTMAP_UV_TAG, dataType="string"
                    )
                cmds.setAttr(
                    f"{shape}.{UvDiagnostics.LIGHTMAP_UV_TAG}", target, type="string"
                )

                # The regenerated layout answers to the check that sent it here:
                # an auto-projection can still overlap (a 9544-face production
                # door kept 375 overlapping faces, 2026-10-08), and faces
                # sharing texels mix each other's light. Named loudly, quiet or
                # not -- it bakes, but its artist should know. Before the
                # restore below: the check makes the set current.
                bakeable = UvDiagnostics.is_bakeable_lightmap(shape, target)
                if not bakeable:
                    cmds.warning(
                        f"[lightmap-uv] {shape}: the generated lightmap UVs still "
                        "overlap or leave the 0-1 square; faces sharing texels mix "
                        "each other's light. Unwrap it by hand (or with "
                        "UvUtils.auto_unwrap) for a clean bake."
                    )

                # Restore the previously-current set (default to the texture
                # primary). Reordering moves sets, it never adds or drops one, so
                # `now` is still the membership to test against.
                restore = prev_current if prev_current in now else (order or [None])[0]
                if restore in now:
                    cmds.polyUVSet(shape, currentUVSet=True, uvSet=restore)

                results[shape] = {
                    "uv_set": target,
                    "created": True,
                    "reused": False,
                    "bakeable": bakeable,
                }
                if not quiet:
                    import maya.api.OpenMaya as om

                    om.MGlobal.displayInfo(f"[lightmap-uv] {shape}: {results[shape]}")
            except Exception as e:  # loud even when quiet -- a silent skip is worse
                cmds.warning(f"[lightmap-uv] {shape}: skipped ({e}).")
                # A skipped mesh is put back on its current set -- whatever
                # reads UVs next (export, texture work) reads that one -- and
                # holds no set made for it, which, empty under the lightmap's
                # name, is what the bake that follows resolves as the mesh's
                # lightmap and bakes into. A lightmap set it was regenerating
                # keeps what the projection wrote (the call is one undo).
                # Best effort: this mesh is already skipped, so a failed cleanup
                # must not escalate into the batch's problem.
                try:
                    if prev_current:
                        cmds.polyUVSet(shape, currentUVSet=True, uvSet=prev_current)
                    if pre is not None:
                        sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                        for made in (s for s in sets if s not in pre):
                            cmds.polyUVSet(shape, delete=True, uvSet=made)
                except Exception as err:  # noqa: BLE001
                    cmds.warning(
                        f"[lightmap-uv] {shape}: its cleanup failed ({err}); "
                        "a set made for it may remain."
                    )
        return results

    @staticmethod
    @CoreUtils.undoable
    def remove_empty_uv_sets(objects, quiet: bool = False) -> None:
        """Remove empty UV sets from the given objects.

        Parameters:
            objects (str/obj/list): Polygon objects or components to check for empty UV sets.
            quiet (bool): If True, suppress output messages.
        """
        # as_strings: one transform comes back as a bare name, which the loop
        # walked character by character.
        objects = CoreUtils.as_strings(NodeUtils.get_transform_node(objects))

        for obj in objects:
            # The RENDERABLE shape: get_shape_node hands back a deformed mesh's
            # orig shape and its live one in hash order, so cleanup landed on the
            # orig at random and left the shape that renders untouched.
            shape = NodeUtils.get_shape(obj)
            if shape is None:
                continue
            shape = str(shape)
            if not cmds.attributeQuery("uvSet", node=shape, exists=True):
                continue

            deleted: list[str] = []
            all_sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            current = (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None])[
                0
            ]

            for uv_set in list(all_sets):
                try:
                    cmds.polyUVSet(shape, currentUVSet=True, uvSet=uv_set)
                    uv_count = cmds.polyEvaluate(shape, uvcoord=True)
                    if uv_count > 0:
                        continue

                    index = all_sets.index(uv_set)
                    if index == 0 and len(all_sets) > 1:
                        cmds.polyUVSet(
                            shape, reorder=True, uvSet=all_sets[1], newUVSet=uv_set
                        )
                        all_sets = (
                            cmds.polyUVSet(shape, query=True, allUVSets=True) or []
                        )

                    if uv_set == current:
                        fallback = next((s for s in all_sets if s != uv_set), None)
                        if fallback:
                            cmds.polyUVSet(shape, currentUVSet=True, uvSet=fallback)

                    cmds.polyUVSet(shape, delete=True, uvSet=uv_set)
                    deleted.append(uv_set)

                except RuntimeError:
                    continue

            remaining = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            if current in remaining:
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=current)

            if deleted and not quiet:
                import maya.api.OpenMaya as om

                om.MGlobal.displayInfo(
                    f"{shape}: removed empty UV sets: {deleted} | remaining: {remaining}"
                )


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    ...

# -----------------------------------------------------------------------------
# Notes
# -----------------------------------------------------------------------------
