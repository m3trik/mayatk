# !/usr/bin/python
# coding=utf-8
import math
import random
from collections import defaultdict
from contextlib import contextmanager
from typing import Union, List, Dict, Set, Tuple, Optional

try:
    import maya.cmds as cmds
    import maya.mel as mel
    import maya.api.OpenMaya as om
except Exception:
    cmds = mel = None
    om = None
import pythontk as ptk

# from this package:
from mayatk.core_utils._core_utils import CoreUtils


class GetComponentsMixin:
    """ """

    component_mapping = [  # abv, singular, plural, full, int, hex
        ("vtx", "vertex", "vertices", "Polygon Vertex", 31, 0x0001),
        ("e", "edge", "edges", "Polygon Edge", 32, 0x8000),
        ("f", "face", "faces", "Polygon Face", 34, 0x0008),
        ("uv", "texture", "texture coordinates", "Polygon UV", 35, 0x0010),
        ("cv", "control vertex", "control vertices", "Control Vertex", 28, None),
        ("vtxf", "vertexFace", "vertexFaces", "Polygon Vertex Face", 70, None),
        (None, "edit point", "edit points", "Edit Point", 30, None),
        (None, "handle", "handles", "Handle", 0, None),
        (None, "nurbs surface", "nurbs surfaces", "Nurbs Curves On Surface", 11, None),
        (
            None,
            "subd mesh point",
            "subd mesh points",
            "Subdivision Mesh Point",
            36,
            None,
        ),
        (None, "subd mesh edge", "subd mesh edges", "Subdivision Mesh Edge", 37, None),
        (None, "subd mesh face", "subd mesh faces", "Subdivision Mesh Face", 38, None),
        (
            None,
            "curve parameter point",
            "curve parameter points",
            "Curve Parameter Point",
            39,
            None,
        ),
        (None, "curve knot", "curve knots", "Curve Knot", 40, None),
        (
            None,
            "surface parameter point",
            "surface parameter points",
            "Surface Parameter Point",
            41,
            None,
        ),
        (None, "surface knot", "surface knots", "Surface Knot", 42, None),
        (None, "surface range", "surface ranges", "Surface Range", 43, None),
        (
            None,
            "trim surface edge",
            "trim surface edges",
            "Trim Surface Edge",
            44,
            None,
        ),
        (None, "surface isoparm", "surface isoparms", "Surface Isoparm", 45, None),
        (None, "lattice point", "lattice points", "Lattice Point", 46, None),
        (None, "particle", "particles", "Particle", 47, None),
        (None, "scale pivot", "scale pivots", "Scale Pivot", 49, None),
        (None, "rotate pivot", "rotate pivots", "Rotate Pivot", 50, None),
        (None, "select handle", "select handles", "Select Handle", 51, None),
        (
            None,
            "nurbs surface face",
            "nurbs surface faces",
            "NURBS Surface Face",
            72,
            None,
        ),
        (None, "subd mesh UV", "subd mesh UVs", "Subdivision Mesh UV", 73, None),
    ]

    @classmethod
    def get_component_type(cls, component, returned_type="abv"):
        """Get the type of a given component."""
        for a, s, p, f, i, h in cls.component_mapping:
            try:
                if cmds.filterExpand(component, sm=i):
                    if returned_type == "abv":
                        return a
                    elif returned_type == "full":
                        return f
                    elif returned_type == "int":
                        return i
                    elif returned_type == "hex":
                        return h
                    elif returned_type == "plural":
                        return p
                    else:
                        return s
            except Exception as e:
                print(
                    f'File "{__file__}" in get_component_type\n# Error: Not a valid component. #\n{e}{"(empty string)" if component == "" else ""}',
                )
                break
        return None

    @classmethod
    def convert_alias(cls, component_type, returned_type="abv"):
        """Return an alternate component alias for the given alias."""
        rtypes = ("abv", "singular", "plural", "full", "int", "hex")

        # Several rows carry None in their abv/hex slots — without this guard
        # a None lookup would falsely match the first such row.
        if component_type is None:
            return None
        for t in cls.component_mapping:
            if component_type in t:
                index = rtypes.index(returned_type)
                return t[index]
        return None

    @classmethod
    def convert_component_type(
        cls, components, component_type, returned_type="str", flatten=False
    ):
        """Convert component(s) to its sub-components of the given type."""
        d = {
            "vtx": "toVertex",
            "e": "toEdge",
            "uv": "toUV",
            "f": "toFace",
            "vtxf": "toVertexFace",
        }
        typ = cls.convert_alias(component_type)

        if typ not in d:
            return components
        components = cmds.polyListComponentConversion(
            CoreUtils.as_strings(components), **{d[typ.lower()]: True}
        )
        return CoreUtils.convert_array_type(
            components, returned_type=returned_type, flatten=flatten
        )

    @staticmethod
    def get_component_index(components):
        """Extract the numerical index or indices of a component or components from their descriptor strings."""
        try:
            flattened = cmds.ls(CoreUtils.as_strings(components), flatten=True) or []
            result = []
            for c in flattened:
                _, _, idx = _ComponentsInternal._split_component(c)
                if idx is None:
                    raise ValueError(f"Cannot extract index from {c!r}")
                result.append(idx)
            single = not isinstance(components, (list, tuple, set))
            return result[0] if single and len(result) == 1 else result
        except AttributeError:
            raise ValueError("Input must be a valid component type.")

    @classmethod
    def convert_int_to_component(
        cls, obj, integers, component_type, returned_type="str", flatten=False
    ):
        """Convert the given integers to components of the given object."""
        candidates = cmds.ls(CoreUtils.as_strings(obj), objectsOnly=True) or []
        if not candidates:
            return []
        objName = str(candidates[0])

        def n(c):
            return "{}:{}".format(c[0], c[-1]) if len(c) > 1 else str(c[0])

        if not flatten:
            result = [
                "{}.{}[{}]".format(objName, component_type, n(c))
                for c in ptk.split_list(integers, "range")
            ]
        else:
            result = ["{}.{}[{}]".format(objName, component_type, c) for c in integers]

        return CoreUtils.convert_array_type(
            result, returned_type=returned_type, flatten=flatten
        )

    @classmethod
    def filter_components(cls, components, inc=None, exc=None, flatten=False):
        """Filter the given components."""
        inc = inc if inc is not None else []
        exc = exc if exc is not None else []
        typ = cls.get_component_type(components)
        etyp = CoreUtils.get_array_type(components)
        etyp_inc = CoreUtils.get_array_type(inc)
        etyp_exc = CoreUtils.get_array_type(exc)

        if etyp_inc == "int" or etyp_exc == "int":
            try:
                obj = (
                    cmds.ls(CoreUtils.as_strings(components), objectsOnly=True)
                    or [None]
                )[0]
                if obj is None:
                    raise IndexError
            except IndexError as e:
                print(
                    f'File "{__file__}" in filter_components\n# Error: Operation requires at least one component. #\n{e}',
                )
                return []

        if etyp_inc == "int":
            inc = cls.convert_int_to_component(obj, inc, typ)
        inc = cmds.ls(CoreUtils.as_strings(inc), flatten=True) or []

        if etyp_exc == "int":
            exc = cls.convert_int_to_component(obj, exc, typ)
        exc = cmds.ls(CoreUtils.as_strings(exc), flatten=True) or []

        components = cmds.ls(CoreUtils.as_strings(components), flatten=True) or []

        # Component strings contain '[' and ']' which fnmatch treats as
        # character classes — direct set membership avoids that pitfall.
        if inc or exc:
            inc_set = set(inc)
            exc_set = set(exc)
            filtered = [
                c
                for c in components
                if (not inc_set or c in inc_set) and c not in exc_set
            ]
        else:
            filtered = components

        result = CoreUtils.convert_array_type(
            filtered, returned_type=etyp, flatten=flatten
        )
        return result

    @classmethod
    def get_components(
        cls,
        objects,
        component_type,
        returned_type="str",
        inc=None,
        exc=None,
        randomize=0,
        flatten=False,
    ):
        """Get the components of the given type from the given object(s)."""
        components = cls.convert_component_type(objects, component_type)

        if inc or exc:
            components = cls.filter_components(components, inc=inc, exc=exc)

        if randomize:
            flat = cmds.ls(CoreUtils.as_strings(components), flatten=True) or []
            count = max(1, int(len(flat) * float(randomize)))
            components = random.sample(flat, min(count, len(flat)))

        result = CoreUtils.convert_array_type(
            components, returned_type=returned_type, flatten=flatten
        )
        return result


class _ComponentsInternal(object):
    """Internal helpers for Components."""

    @staticmethod
    def _transfer_surfaces() -> List[str]:
        """The selection's surface transforms in selection order -- the transfer
        source first -- each once; a selected component counts as its object
        (``list_transforms`` cannot resolve a ``.vtx[...]`` string itself)."""
        from mayatk.node_utils._node_utils import NodeUtils

        objects = [node.split(".")[0] for node in cmds.ls(selection=True, flatten=True) or []]
        if not objects:
            return []
        return NodeUtils.list_transforms(
            objects, dag=True, type="surfaceShape", noIntermediate=True
        )

    @staticmethod
    def _split_component(comp: str) -> Tuple[str, Optional[str], Optional[int]]:
        """Split ``"obj.vtx[5]"`` into ``("obj", "vtx", 5)``.

        Returns ``(node, comp_type, index)``. Whichever parts are absent yield
        ``None``. Used everywhere we need to query a component string without
        relying on object wrappers.
        """
        s = str(comp)
        if "." not in s:
            return s, None, None
        node, rest = s.split(".", 1)
        if "[" in rest and rest.endswith("]"):
            ctype = rest.split("[", 1)[0]
            idx_str = rest[rest.index("[") + 1 : -1]
            try:
                return node, ctype, int(idx_str)
            except ValueError:
                return node, ctype, None
        return node, rest, None

    @staticmethod
    def _connected_components(comp: str, to_kw: str) -> List[str]:
        """Wrapper around ``cmds.polyListComponentConversion`` + flatten."""
        res = cmds.polyListComponentConversion(comp, **{to_kw: True}) or []
        return cmds.ls(res, flatten=True) or []

    @staticmethod
    def _components_by_node(
        components: List[str], comp_type: str
    ) -> Dict[str, List[Tuple[str, int]]]:
        """Group flattened component names by their owning node.

        Returns ``{node: [(name, index), ...], ...}``. Entries whose component
        type doesn't match ``comp_type``, or that don't carry a single index
        (i.e. unflattened ranges), are dropped — callers pre-flatten via
        ``cmds.ls(..., flatten=True)``.
        """
        grouped = defaultdict(list)
        for name in components:
            node, ctype, idx = _ComponentsInternal._split_component(name)
            if ctype == comp_type and idx is not None:
                grouped[node].append((name, idx))
        return dict(grouped)

    @staticmethod
    def _mesh_dag_path(node: str):
        """Return the mesh-shape ``MDagPath`` for a transform or shape name."""
        sel = om.MSelectionList()
        sel.add(str(node))
        dag = sel.getDagPath(0)
        if dag.apiType() == om.MFn.kTransform:
            dag.extendToShape()
        return dag

    @staticmethod
    def _has_locked_normals(edges: List[str]) -> bool:
        """True when a vertex of *edges* holds a locked normal."""
        vertices = cmds.polyListComponentConversion(edges, toVertex=True)
        return any(
            cmds.polyNormalPerVertex(vertices, q=True, freezeNormal=True) or []
        )

    @staticmethod
    def _unlock_edge_normals(edges: List[str]) -> None:
        """Unlock the vertex normals that shade *edges* (flattened, of one mesh).

        The mesh's other normals stay locked and its other edges keep their look.
        A locked normal hides its edges' hard/soft flags (an FBX import can hold
        every edge hard under normals that look smooth) and unlocking shows them,
        so each other edge at an unlocked vertex first takes the flag its normals
        show.
        """
        split = _ComponentsInternal._split_component
        dag = _ComponentsInternal._mesh_dag_path(split(edges[0])[0])
        mesh, edge_it = om.MFnMesh(dag), om.MItMeshEdge(dag)

        def corner(face, vertex):
            """The normal of *vertex* in *face*, and whether it is locked."""
            at = list(mesh.getPolygonVertices(face)).index(vertex)
            return (
                mesh.getFaceVertexNormal(face, vertex),
                mesh.isNormalLocked(mesh.getFaceNormalIds(face)[at]),
            )

        vertices = cmds.polyListComponentConversion(edges, toVertex=True)
        unlocked = {split(v)[2] for v in cmds.ls(vertices, flatten=True)}
        given = {split(e)[2] for e in edges}
        reflagged = {True: [], False: []}  # by the soft flag each edge takes
        around = cmds.polyListComponentConversion(vertices, toEdge=True)
        for name in cmds.ls(around, flatten=True):
            index = split(name)[2]
            if index in given:
                continue
            edge_it.setIndex(index)
            faces = edge_it.getConnectedFaces()
            if len(faces) != 2:
                continue
            soft, hidden = True, False
            for vertex in (edge_it.vertexId(0), edge_it.vertexId(1)):
                (first, a_locked), (second, b_locked) = (
                    corner(face, vertex) for face in faces
                )
                soft = soft and first.isEquivalent(second, 1e-3)
                hidden = hidden or (vertex in unlocked and (a_locked or b_locked))
            if hidden and soft != edge_it.isSmooth:
                reflagged[soft].append(name)

        cmds.polyNormalPerVertex(vertices, unFreezeNormal=True)
        for soft, names in reflagged.items():
            if names:
                cmds.polySoftEdge(names, angle=180 if soft else 0, ch=True)

    @staticmethod
    def _lock_normals(vertices: List[str], corner_by_corner: bool) -> None:
        """Lock the normals at *vertices* (of one mesh) as they are.

        *corner_by_corner* where one of them is locked already: given such a
        vertex, Maya turns some of its corners. It also marks the edges there
        hard, which shows as soon as the normals are unlocked, so the soft ones
        are softened again.
        """
        shape = cmds.ls(vertices[0], objectsOnly=True, long=True)[0]
        fn = om.MFnMesh(_ComponentsInternal._mesh_dag_path(shape))
        smooth = [fn.isEdgeSmooth(edge) for edge in range(fn.numEdges)]
        # Maya locks what it last worked out, which after an edit is anything (it
        # has crashed on it) until the normals are read again.
        fn.getNormals()
        given = vertices
        if corner_by_corner:  # exact for any mesh, but several times as slow
            given = cmds.polyListComponentConversion(vertices, toVertexFace=True)
        cmds.polyNormalPerVertex(given, freezeNormal=True)
        fn = om.MFnMesh(_ComponentsInternal._mesh_dag_path(shape))  # as it now is
        soft = [
            f"{shape}.e[{edge}]"
            for edge, was in enumerate(smooth)
            if was and not fn.isEdgeSmooth(edge)
        ]
        if soft:
            cmds.polySoftEdge(soft, angle=180)

    @staticmethod
    def _read_corners(node: str, in_world: bool = False) -> tuple:
        """The mesh of *node* (``ptk.MeshCorners``) and its corners' normals, in the
        world or in its own space (``SurfaceRead.corners``)."""
        import numpy as np

        from mayatk.core_utils._surface_read import SurfaceRead

        path = _ComponentsInternal._mesh_dag_path(node)
        opposite = cmds.getAttr(f"{path.fullPathName()}.opposite")
        corners, normals = SurfaceRead.corners(om.MFnMesh(path), opposite)
        if in_world:
            matrix = np.array(path.inclusiveMatrix()).reshape(4, 4).T
            return corners.placed(matrix), corners.turned(normals, matrix)
        return corners, normals

    @staticmethod
    def _stored_normals(node: str):
        """The normals of the mesh of *node* by corner, as it stores them, which
        is what :meth:`_write_normals` takes."""
        from mayatk.core_utils._surface_read import SurfaceRead

        return SurfaceRead.corners(om.MFnMesh(_ComponentsInternal._mesh_dag_path(node)), False)[1]

    @staticmethod
    def _normals_locked(mesh: str) -> bool:
        """Whether any of *mesh*'s normals is locked: all of an imported mesh's,
        or those alone where its shading parts from its edges' (weighted normals)."""
        return any(cmds.polyNormalPerVertex(f"{mesh}.vtxFace[*][*]", query=True, freezeNormal=True) or [])

    @staticmethod
    def _shared_mesh(node: str) -> str:
        """The mesh of *node* by one name, whichever instance of it *node* is."""
        return om.MDagPath.getAPathTo(_ComponentsInternal._mesh_dag_path(node).node()).fullPathName()

    @staticmethod
    def _write_normals(node: str, mesh: "ptk.MeshCorners", own, normals, drawn: Optional[str] = None) -> None:
        """Lock *normals* (as stored, by corner of *mesh*, *node* as read) on the
        mesh of *node*, undoable; *own* are those it has, in any space. With
        *drawn*, the shape its deformers make of it, they are those to be seen there.

        An edge where they part turns hard, one where only its *own* did turns soft,
        and the others keep their mark (writing a normal marks every edge hard). The
        mesh has no history: over one, no undo takes the write back, and no scene
        file brings it back.
        """
        import numpy as np

        from mayatk.core_utils.undo_recorder import UndoRecorder

        fn = om.MFnMesh(_ComponentsInternal._mesh_dag_path(node))
        parted, was_parted = mesh.parted(normals), mesh.parted(own)
        edges, smooth = om.MIntArray(range(fn.numEdges)), []
        for edge in edges:
            ends = tuple(sorted(fn.getEdgeVertices(edge)))
            soft = fn.isEdgeSmooth(edge) or ends in was_parted
            smooth.append(soft and ends not in parted)
        faces = np.repeat(np.arange(len(mesh.counts)), mesh.counts).tolist()
        vertices = mesh.vertices.tolist()
        with UndoRecorder.record() as recorder, recorder.normals(fn):

            def write(rows):
                fn.setFaceVertexNormals(om.MVectorArray(rows.tolist()), faces, vertices, om.MSpace.kObject)

            def shown(rows):
                write(rows)
                recorder._deform_anew(fn)
                return _ComponentsInternal._stored_normals(drawn)

            write(ptk.MeshCorners.turned_from(normals, shown) if drawn else normals)
            fn.setEdgeSmoothings(edges, smooth)
            fn.updateSurface()

    @staticmethod
    def _hard_edges(node: str):
        """The edges of the mesh of *node* between two faces that are marked hard: ``(k, 2)``
        vertex numbers, the lower first."""
        import numpy as np

        edge, hard = om.MItMeshEdge(_ComponentsInternal._mesh_dag_path(node)), []
        while not edge.isDone():
            if not (edge.isSmooth or edge.onBoundary()):
                hard.append((edge.vertexId(0), edge.vertexId(1)))
            edge.next()
        return np.sort(np.array(hard, dtype=np.int64).reshape(-1, 2), axis=1)

    @staticmethod
    def _write_hard_edges(node: str, hard) -> None:
        """Mark the edges *hard* of the mesh of *node*, as :meth:`_hard_edges` reads them, and no
        other between two faces, undoable. The mesh has no history, as for :meth:`_write_normals`."""
        from mayatk.core_utils.undo_recorder import UndoRecorder

        path, hard = _ComponentsInternal._mesh_dag_path(node), set(map(tuple, hard.tolist()))
        fn, edge, edges, smooth = om.MFnMesh(path), om.MItMeshEdge(path), om.MIntArray(), []
        while not edge.isDone():
            soft = tuple(sorted((edge.vertexId(0), edge.vertexId(1)))) not in hard
            if soft != edge.isSmooth and not edge.onBoundary():
                edges.append(edge.index())
                smooth.append(soft)
            edge.next()
        if not smooth:
            return

        with UndoRecorder.record() as recorder:

            def put(smooth):
                fn.setEdgeSmoothings(edges, smooth)
                fn.updateSurface()
                recorder._deform_anew(fn)

            with recorder.state(lambda: [fn.isEdgeSmooth(each) for each in edges], put):
                put(smooth)

    @staticmethod
    def _seams(node: str):
        """The edges of the mesh of *node* that its look is parted along: where the UVs of any set, or
        the materials, of the faces on either side are not the same. ``(k, 2)`` vertex numbers, the lower
        first; an edge of one face is none. Twin of blendertk's."""
        import numpy as np

        from mayatk.core_utils._surface_read import SurfaceRead

        path = _ComponentsInternal._mesh_dag_path(node)
        fn = om.MFnMesh(path)
        corners = SurfaceRead.corners(fn, False)[0]
        _names, worn = np.unique(SurfaceRead._materials(fn, path.instanceNumber()), return_inverse=True)
        found = corners.parted(np.repeat(worn.reshape(-1).astype(float), corners.counts)[:, None], 0.5)
        for values in _ComponentsInternal._read_uvs(node).values():
            found |= corners.parted(values, 1e-5)
        return np.array(sorted(found), dtype=np.int64).reshape(-1, 2)

    @staticmethod
    def _read_uvs(node: str) -> dict:
        """Each UV set of the mesh of *node*, by corner: ``nan`` at one it does not map, of a set that maps none of
        it too. A part cut off a mesh has every set of it, and is read against it set by set."""
        import numpy as np

        fn, sets = om.MFnMesh(_ComponentsInternal._mesh_dag_path(node)), {}
        counts = np.array(fn.getVertices()[0], dtype=np.int64)
        for uv_set in fn.getUVSetNames():
            mapped, ids = (np.array(row, dtype=np.int64) for row in fn.getAssignedUVs(uv_set))
            sets[uv_set] = np.full((int(counts.sum()), 2), np.nan)
            if len(ids):
                own = np.stack([np.array(row) for row in fn.getUVs(uv_set)], 1)[ids]
                sets[uv_set][np.repeat(mapped > 0, counts)] = own
        return sets

    @staticmethod
    def _drawn_on(node: str, triangles) -> dict:
        """What is drawn on the mesh of *node*, by the corners of its *triangles* as
        :meth:`Components.get_world_triangles` names them: its ``uvs`` and its ``colors``, each set
        ``(m, 3, channels)``, as ``ptk.PartReduction`` takes them. Twin of blendertk's."""
        import numpy as np

        from mayatk.core_utils._surface_read import SurfaceRead

        held = SurfaceRead.corners(om.MFnMesh(_ComponentsInternal._mesh_dag_path(node)), False)[0]
        corners = held.triangles
        if not np.array_equal(held.vertices[corners], triangles):
            corners = corners[:, ::-1]  # drawn the other way round
        read = {"uvs": _ComponentsInternal._read_uvs(node), "colors": _ComponentsInternal._read_colors(node)}
        return {kind: [values[corners] for values in sets.values()] for kind, sets in read.items()}

    @staticmethod
    def _edge_numbers(node: str, ends):
        """The number of each edge of the mesh of *node* named by its two vertices, in any order; one the
        mesh does not have is left out."""
        import numpy as np

        fn = om.MFnMesh(_ComponentsInternal._mesh_dag_path(node))
        if not len(ends):
            return np.zeros(0, dtype=np.int64)
        asked, wide = np.sort(np.asarray(ends, dtype=np.int64).reshape(-1, 2), axis=1), fn.numVertices
        have = np.sort(np.array([fn.getEdgeVertices(edge) for edge in range(fn.numEdges)], dtype=np.int64), axis=1)
        return np.flatnonzero(np.isin(have @ [wide, 1], asked @ [wide, 1]))

    @staticmethod
    def _read_colors(node: str) -> dict:
        """Each color set of the mesh of *node*, by corner (``SurfaceRead.colors``)."""
        from mayatk.core_utils._surface_read import SurfaceRead

        return SurfaceRead.colors(om.MFnMesh(_ComponentsInternal._mesh_dag_path(node)))

    @staticmethod
    def _write_colors(node: str, colors: dict) -> None:
        """Give the color sets of the mesh of *node* new *colors*, as
        :meth:`_read_colors` reads them, undoable. The mesh has no history, as for
        :meth:`_write_normals`."""
        import numpy as np

        from mayatk.core_utils._surface_read import SurfaceRead
        from mayatk.core_utils.undo_recorder import UndoRecorder

        fn = om.MFnMesh(_ComponentsInternal._mesh_dag_path(node))

        def put(colors):
            for name, value in colors.items():
                bare = np.isnan(value).any(axis=1)
                shades, which = np.unique(np.where(bare[:, None], 0.0, value), axis=0, return_inverse=True)
                kind = fn.getColorRepresentation(name)
                fn.clearColors(name)
                fn.setColors(om.MColorArray(shades.tolist()), name, kind)
                fn.assignColors(om.MIntArray(np.where(bare, -1, which.reshape(-1)).tolist()), name)
            fn.updateSurface()

        with UndoRecorder.record() as recorder, recorder.state(lambda: SurfaceRead.colors(fn), put):
            put(colors)

    @staticmethod
    def _mesh_fn(shape: str):
        """``MFnMesh`` for *shape*, or None when it carries no geometry.

        A placeholder mesh node (``createNode("mesh")``, no verts and no faces)
        is rejected by the ``MFnMesh`` CONSTRUCTOR -- "object is incompatible
        with MFnMesh constructor" -- not by the query that follows. Without
        this, one stray empty node costs a caller the whole measurement.
        """
        try:
            return om.MFnMesh(_ComponentsInternal._mesh_dag_path(shape))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _path_at_or_below(path: str, roots) -> bool:
        """Is DAG *path* one of *roots* (full paths) or a descendant of one?

        Walks the path's own ancestors (``|a``, ``|a|b``, ...) against the set,
        so the cost is the path's depth rather than the number of roots.
        """
        if path in roots:
            return True
        index = path.find("|", 1)
        while index != -1:
            if path[:index] in roots:
                return True
            index = path.find("|", index + 1)
        return False

    @staticmethod
    def _mesh_transform_shapes(objects) -> List[Tuple[str, str]]:
        """``[(mesh transform, its mesh shape)]`` in *objects*, descendants included.

        *objects* may name geometry any of the ways a caller has it: mesh
        transforms, the groups / locators / joints ABOVE them, the mesh
        shapes themselves, or components of one (which name their mesh).

        Both paths are full and INSTANCE-SPECIFIC. Two traps this exists to
        avoid, either of which quietly mis-measures a production scene:

        * Filtering by ``type="mesh"`` enumerates SHAPES, and instanced geometry
          shares one shape node -- so a shape-typed ``ls`` reports it once
          however many instances exist, and walking that single shape up to
          "its" parent keeps only the first. A scene that instances its set
          dressing comes back at a fraction of its real size, with every entry
          sitting at instance 0's world position. (``NodeUtils.list_transforms
          (type="mesh")`` has exactly that shape, so it is not a substitute.)
        * Resolving the shape later via ``MDagPath.extendToShape`` takes the
          transform's FIRST shape of any kind. Maya orders the live shape ahead
          of the hidden ``Orig`` intermediate in the usual case, but that is an
          ordering, not a guarantee -- and landing on the intermediate means
          silently reading pre-deformation geometry (the trap
          ``get_closest_vertex`` already guards against). ``noIntermediate``
          asks for the shape being evaluated instead, and reusing it here costs
          one query less than resolving it twice.
        """
        # ``objectsOnly`` first so a COMPONENT names the mesh it belongs to
        # ("unwrap what I have selected" routinely arrives as faces or UVs);
        # neither query below matches a ``.f[0]``-style string, so without it
        # a component selection resolves to nothing at all.
        # Names that resolve to nothing (a deleted node, a stale name, a material
        # with no members) answer nothing: the RizomUV bridge writes UVs back
        # onto this set, so it never widens past what was named.
        names = CoreUtils.as_strings(objects)
        if not names:
            return []
        resolved = cmds.ls(names, objectsOnly=True, long=True) or []
        if not resolved:
            return []
        # Every PATH below the named nodes, not every node: ``dagObjects`` names
        # a node once, so a subtree instanced under two named parents came back
        # under whichever parent was walked first (select both parents of an
        # instanced group, get one mesh). ``allPaths`` lists each path -- and
        # with it the instances under parents nobody named, so keep only the
        # paths at or below a named node.
        roots = set(resolved)
        transforms = [
            path
            for path in cmds.ls(
                resolved, dagObjects=True, allPaths=True, long=True, type="transform"
            )
            or []
            if _ComponentsInternal._path_at_or_below(path, roots)
        ]
        # A mesh SHAPE names geometry just as legitimately as its transform does
        # (``cmds.ls(type="mesh")`` is the usual way to ask for "every mesh in
        # the scene"), but it has no descendants for ``dagObjects`` to walk, so
        # the transform-typed filter above drops it and the caller gets an empty
        # answer with no error. Map each one back to EVERY parent, not the
        # first: an instanced shape is one node worn by many transforms. A
        # COMPONENT is the exception: its ``objectsOnly`` answer is the one
        # instance path it was picked on (faces selected on instance 2 are
        # instance 2's), so it keeps that path's own parent.
        picked: Set[str] = set()
        components = [n for n in names if "." in n]
        owners = cmds.ls(components, objectsOnly=True, long=True) if components else []
        if owners:
            picked.update(cmds.ls(owners, long=True, type="mesh") or [])
        whole = [n for n in names if "." not in n]
        named = set(cmds.ls(whole, long=True, type="mesh") or []) if whole else set()
        for shape in cmds.ls(resolved, long=True, type="mesh") or []:
            if shape in picked and shape not in named:
                transforms.append(shape.rsplit("|", 1)[0])
            else:
                transforms.extend(
                    cmds.listRelatives(shape, allParents=True, fullPath=True) or []
                )
        pairs = []
        for xform in dict.fromkeys(transforms):
            shapes = (
                cmds.listRelatives(
                    xform, shapes=True, type="mesh", noIntermediate=True, fullPath=True
                )
                or []
            )
            if shapes:
                pairs.append((xform, shapes[0]))
        return pairs

    @staticmethod
    def _delete_faces(faces) -> None:
        """Delete *faces*, of any number of meshes, as ``cmds.delete`` does (a mesh keeps its last
        one), but so that it can be done again: on a mesh with no history a redo of Maya's own ends
        there, and leaves out what the undo step did after it."""
        by_node, by_mesh = {}, {}
        for face in CoreUtils.as_strings(faces):
            node, _, part = face.partition(".")
            by_node.setdefault(node, []).append(part)
        for node, parts in by_node.items():  # an instance names the same faces by another path
            mesh = om.MGlobal.getSelectionListByName(f"{node}.{parts[0]}").getComponent(0)[0].node()
            by_mesh.setdefault(om.MDagPath.getAPathTo(mesh).fullPathName(), (node, []))[1].extend(parts)
        for node, parts in by_mesh.values():
            cmds.polyDelFacet([f"{node}.{part}" for part in parts], constructionHistory=False)

    @staticmethod
    def _drawn_shapes(objects) -> List[str]:
        """The mesh shapes drawn in *objects*, descendants included, a full path each: every one under a
        transform that has several, and a shape named, or a part of it, alone."""
        names = CoreUtils.as_strings(objects)
        named = set(cmds.ls(names, objectsOnly=True, long=True) or []) if names else set()
        alone = {path.rpartition("|")[2] for path in cmds.ls(list(named), type="mesh")} if named else set()
        drawn = []
        for xform, _ in _ComponentsInternal._mesh_transform_shapes(objects):
            shapes = cmds.listRelatives(xform, shapes=True, type="mesh", noIntermediate=True, fullPath=True)
            whole = _ComponentsInternal._path_at_or_below(xform, named)
            asked = shapes if whole else [shape for shape in shapes if shape.rpartition("|")[2] in alone]
            drawn += asked or shapes[:1]  # named by one that is not drawn: what is
        return drawn

    @staticmethod
    def _polygon_components(components, mask):
        """*components* (``None``: the selection) filtered to the polygon
        component type(s) of the selection *mask* (31 vertices, 32 edges, 34
        faces; a tuple for several), flattened; ``[]`` for none. An object is no
        component, so it filters out (Maya's own command would take all of its
        components, which a component tool must not)."""
        nodes = (
            CoreUtils.as_strings(components)
            if components is not None
            else cmds.ls(selection=True) or []
        )
        if not nodes:
            return []
        return cmds.filterExpand(nodes, selectionMask=mask, expand=True) or []

    @staticmethod
    def _run_mel_on(nodes, command):
        """Select *nodes* and run *command*, MEL that acts on the selection (a
        Maya menu item, with the user's option-box settings); returns *nodes*."""
        import maya.mel as mel

        cmds.select(nodes, replace=True)
        mel.eval(command)
        return nodes


class Components(GetComponentsMixin, ptk.HelpMixin, _ComponentsInternal):
    """ """

    # Tolerance (degrees) for classifying an edge's normal angle against a
    # threshold. World-space face normals carry sub-ulp float drift after any
    # transform+freeze, so a mesh's true right-angle edges measure 89.9999…°
    # rather than exactly 90°. Comparing with a strict boundary would then miss
    # them; nudging the boundary down by this epsilon absorbs the drift. 1e-3°
    # is ~45× the observed drift yet far below any artistically meaningful
    # angle, so it never merges genuinely distinct edges.
    _ANGLE_MATCH_EPS: float = 1e-3

    #: Points sampled per mesh by :meth:`get_standoff_distances`. That query
    #: wants a MAXIMUM over a mesh's points, and the region standing furthest
    #: off the target is an area of the mesh rather than one stray vertex, so a
    #: strided sample lands in it. The cap is what keeps a production-density
    #: source (millions of points) from turning the query into a minutes-long
    #: closest-point loop.
    STANDOFF_SAMPLES: int = 300

    @staticmethod
    def get_mesh_transforms(objects) -> List[str]:
        """Full paths of every mesh TRANSFORM in *objects*, descendants included.

        The normalizer for an export set: whatever mix of groups, locators,
        mesh transforms and mesh shapes a selection (or a scope query) hands
        over, this answers with the mesh transforms alone, spelled as full DAG
        paths. Non-mesh transforms name their mesh DESCENDANTS rather than
        themselves, which is what keeps a caller from acting on a locator as
        if it were geometry.

        Full paths, not the shortest-unique spelling ``cmds.ls`` answers with:
        a short name is only unambiguous as of the moment it was resolved, and
        a caller that goes on to ADD nodes (``cmds.duplicate``) can invalidate
        its own list mid-loop.

        Instance-safe: each instance gets its own path, which a shape-typed
        ``ls`` cannot give (see :meth:`_ComponentsInternal._mesh_transform_shapes`
        for why, and why ``NodeUtils.list_transforms(type="mesh")`` is not a
        substitute).
        """
        return [x for x, _ in _ComponentsInternal._mesh_transform_shapes(objects)]

    @staticmethod
    def get_surface_points(objects, count: int, seed: int = 0) -> List[Tuple[float, float, float]]:
        """World-space points spread evenly over the surface of the meshes in
        *objects* (descendants included), by area
        (``ptk.MathUtils.sample_triangles``). A measure of a surface is taken
        from these: its vertices would weigh a region by how finely it is
        cut, and say nothing of the middle of a large face.

        Parameters:
            objects: Meshes / groups. Non-mesh nodes are skipped.
            count: How many points, over all the meshes together.
            seed: The draw's seed: the same meshes give the same points.

        Returns:
            The points; none when there is no mesh, no area, or a vertex
            that is no finite number.
        """
        points, triangles, _faces = Components.get_world_triangles(objects)
        if not len(points):
            return []
        spread = ptk.MathUtils.sample_triangles(points, triangles, count, seed)
        return [tuple(point) for point in spread.tolist()]

    @staticmethod
    def get_world_triangles(objects):
        """The meshes in *objects* (descendants included) as triangles in the
        world, joined as one: plain arrays for a measure numpy makes (a
        mesh's parts, ``ptk.MeshReduction.broken_parts``).

        Parameters:
            objects: Meshes / groups. Non-mesh nodes are skipped.

        Returns:
            ``(points, triangles, faces)`` as numpy arrays: every vertex in
            world space ``(n, 3)``, each triangle's three vertices ``(m, 3)``
            (in the order ``MFnMesh.getTriangles`` gives them, the one
            :meth:`get_surface_distances` names a triangle by; wound to
            face as it is drawn, under a mirrored transform or the mesh's
            Opposite too) and the face each triangle is of ``(m,)``. A later mesh's vertices and faces
            are numbered on from the one before. Empty arrays for no mesh.
        """
        import numpy as np
        from mayatk.core_utils._surface_read import SurfaceRead

        points, triangles, faces, vertex_offset, face_offset = [], [], [], 0, 0
        for shape in _ComponentsInternal._drawn_shapes(objects):
            fn = _ComponentsInternal._mesh_fn(shape)
            if fn is None:
                continue
            world = SurfaceRead.rows(fn.getPoints(om.MSpace.kWorld), 4)[:, :3]
            counts, corners = fn.getTriangles()
            counts = np.array(counts, dtype=np.int64)
            corners = np.array(corners, dtype=np.int64).reshape(-1, 3)
            mirrored = _ComponentsInternal._mesh_dag_path(shape).inclusiveMatrix().det3x3() < 0
            if mirrored != cmds.getAttr(f"{shape}.opposite"):
                corners = corners[:, ::-1]
            points.append(world)
            triangles.append(corners + vertex_offset)
            faces.append(np.repeat(np.arange(len(counts), dtype=np.int64), counts) + face_offset)
            vertex_offset += len(world)
            face_offset += len(counts)
        if not points:
            return np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64), np.zeros(0, dtype=np.int64)
        return np.concatenate(points), np.concatenate(triangles), np.concatenate(faces)

    @staticmethod
    def get_surface_distances(points, target, triangles: bool = False):
        """How far each of *points* (world space) is from the closest point
        of *target*'s surface.

        Exact in the world under any transform: ``MMeshIntersector`` holds
        the mesh where it stands, where ``MFnMesh.getClosestPoint`` searches
        the mesh's own space and reads up to a quarter off once a scale is
        not uniform (measured against every triangle).

        Parameters:
            points: World-space points, ``(x, y, z)`` each.
            target: The mesh(es) to measure to (descendants included); the
                nearest one wins, so several behave as one shell.
            triangles: Also name the triangle each point is nearest, as its
                row in :meth:`get_world_triangles` of *target* (-1 for a
                point that is no number).

        Returns:
            One distance a point, in world units, in order; with
            *triangles*, ``(distances, triangles)``. Empty when *target*
            holds no mesh.
        """
        import numpy as np

        finders, first = [], 0
        for shape in _ComponentsInternal._drawn_shapes(target):
            fn = _ComponentsInternal._mesh_fn(shape)
            if fn is None:  # a placeholder mesh node: no geometry to stand off
                continue
            path = _ComponentsInternal._mesh_dag_path(shape)
            matrix = path.inclusiveMatrix()
            finder = om.MMeshIntersector()
            finder.create(path.node(), matrix)
            starts = None
            if triangles:  # where each face's triangles begin, among every target's
                counts = np.array(fn.getTriangles()[0], dtype=np.int64)
                starts = first + np.cumsum(counts) - counts
                first += int(counts.sum())
            finders.append((finder, matrix, starts))
        if not finders or not len(points):
            return ([], []) if triangles else []
        world = np.array(points, dtype=float)  # (x, y, z) each; a fourth number (a point's w) is not read
        world = world.reshape(len(world), -1)[:, :3]
        rows = world.tolist()
        nearest = np.full(len(rows), math.inf)
        named = np.full(len(rows), -1, dtype=np.int64)
        for finder, matrix, starts in finders:
            # The search is one call a point; the arithmetic on its hits is
            # done together after (measured: a third off 20,000 points).
            closest, hits, found, where = finder.getClosestPoint, [], [], []
            for row, (x, y, z) in enumerate(rows):
                hit = closest(om.MPoint(x, y, z))
                if hit is not None:  # None: a point that is no number
                    spot = hit.point
                    hits.append((spot.x, spot.y, spot.z))
                    found.append(row)
                    if triangles:
                        where.append((hit.face, hit.triangle))
            if hits:
                # The hits come back in the mesh's own space: a row vector by its matrix.
                placed = np.array(matrix, dtype=float).reshape(4, 4)
                there = np.array(hits, dtype=float) @ placed[:3, :3] + placed[3, :3]
                found = np.array(found, dtype=np.int64)
                distances = np.linalg.norm(there - world[found], axis=1)
                closer = distances < nearest[found]
                nearest[found[closer]] = distances[closer]
                if triangles:
                    where = np.array(where, dtype=np.int64)[closer]
                    named[found[closer]] = starts[where[:, 0]] + where[:, 1]
        return (nearest.tolist(), named.tolist()) if triangles else nearest.tolist()

    @staticmethod
    def get_shape_check(objects) -> Optional["ptk.ShapeCheck"]:
        """The shape of the meshes in *objects* (descendants included), read once where they stand,
        to hold any number of changed ones to (:meth:`compare_shape`,
        :meth:`get_surface_deviation`). Twin of blendertk's.

        Parameters:
            objects: The original's meshes / groups. A transform is read with what it holds; name
                its shape to read the mesh alone (an instanced one, at each place it stands).

        Returns:
            The ``ptk.ShapeCheck``; ``None`` when they hold no surface (no face, or all of it scaled
            to nothing), so one such mesh stops no batch.
        """
        try:
            return ptk.ShapeCheck(*Components.get_world_triangles(objects))
        except ValueError:
            return None

    @staticmethod
    def compare_shape(
        objects,
        original,
        limits: Optional["ptk.ShapeLimits"] = None,
        precision: Optional[float] = None,
    ) -> "ptk.ShapeReport":
        """Whether the meshes in *objects* still have the shape of those in *original*
        (``ptk.ShapeCheck``): how far either surface strays from the other and where, faces turned
        over or left with no width, parts lost, holes opened. The two need no vertex or face in
        common, and are compared where they stand in the world. Changes nothing. Twin of
        blendertk's.

        Parameters:
            objects: The changed meshes / groups.
            original: What they were made from: meshes / groups, or their
                :meth:`get_shape_check`, for a caller that compares many with it.
            limits: The most of each fault that passes; ``ptk.ShapeLimits()`` when ``None``.
            precision: How closely the stray is known, in percent of the original's size;
                ``ptk.ShapeCheck.PRECISION`` when ``None``.

        Returns:
            The ``ptk.ShapeReport``: ``ok``, ``issues`` (each a sentence), and what was read. Its
            faces are numbered as :meth:`get_world_triangles` numbers them: a mesh's own, where
            there is one.

        Raises:
            ValueError: *original* holds no surface.

        Example:
            report = Components.compare_shape("wheel_LOD1", "wheel", ptk.ShapeLimits(stray=0.5))
            bad = [f"wheel_LOD1.f[{face}]" for face in report.turned + report.outward.faces]
        """
        check = original
        if original is not None and not isinstance(original, ptk.ShapeCheck):
            check = Components.get_shape_check(original)
        if check is None:
            raise ValueError("The original holds no surface to compare with.")
        return check.compare(
            *Components.get_world_triangles(objects), limits=limits or ptk.ShapeLimits(), precision=precision
        )

    @staticmethod
    def get_surface_deviation(mesh, reference, *, limit: Optional[float] = None) -> Optional[float]:
        """How far *mesh*'s surface strays from *reference*'s at the farthest, either way, as a
        percent of *reference*'s size: the "max deviation" a reduction is held to
        (``ptk.ShapeCheck.stray``), measured in the world. Twin of blendertk's.

        Parameters:
            mesh: The mesh measured (a reduction of *reference*).
            reference: The mesh it is held to, or what :meth:`get_shape_check` read of it, for a
                caller that measures many against it. A transform is read with what it holds; name its shape
                to read the mesh alone.
            limit: The percent it is held to, where whether it holds is what is asked: one that
                surely stays within it is measured no closer, which is many times as fast.

        Returns:
            The percent; ``math.inf`` for a *mesh* with no surface, or blown up. ``None`` when
            *reference* has none to measure against.
        """
        check = reference
        if reference is not None and not isinstance(reference, ptk.ShapeCheck):
            check = Components.get_shape_check(reference)
        if check is None:
            return None
        return check.stray(*Components.get_world_triangles(mesh), limit=limit)

    @staticmethod
    def get_surface_check(objects) -> Optional["ptk.SurfaceCheck"]:
        """What the meshes in *objects* (descendants included) carry besides their shape, read once where
        they stand, to hold any number of changed ones to (:meth:`compare_surface`): normals, hard edges,
        every color set and the material of each face. Several are read as one. Twin of blendertk's.

        Parameters:
            objects: The original's meshes / groups. A transform is read with what it holds; name its
                shape to read the mesh alone.

        Returns:
            The ``ptk.SurfaceCheck``; ``None`` when they hold no surface (no face, or all of it scaled to
            nothing), so one such mesh stops no batch.
        """
        from mayatk.core_utils._surface_read import SurfaceRead

        try:
            return ptk.SurfaceCheck(SurfaceRead.meshes(_ComponentsInternal._drawn_shapes(objects)))
        except ValueError:
            return None

    @staticmethod
    def compare_surface(objects, original, limits: Optional["ptk.SurfaceLimits"] = None) -> "ptk.SurfaceReport":
        """Whether the meshes in *objects* still carry what those in *original* do besides their shape
        (``ptk.SurfaceCheck``): how far a normal leans and a color is off at each face's corner, which
        edges are hard no more, which color sets are gone, which faces wear another material, by its name.
        By face and vertex where the two have the same, else by the place each corner stands at in the
        world, so after a reduction, a cut or a trip through a file too. Changes nothing. Twin of
        blendertk's.

        Parameters:
            objects: The changed meshes / groups.
            original: What they were made from: meshes / groups, or their :meth:`get_surface_check`, for a
                caller that compares many with it, or that changes the original itself.
            limits: The most of each fault that passes; ``ptk.SurfaceLimits()`` when ``None``. For a trip
                through a file that writes its own hard edges, ``ptk.SurfaceLimits(lines=None)``.

        Returns:
            The ``ptk.SurfaceReport``: ``ok``, ``issues`` (each a sentence), and what was read, its faces
            numbered as :meth:`get_world_triangles` numbers them.

        Raises:
            ValueError: *original* holds no surface.

        Example:
            before = Components.get_surface_check("wheel")
            cmds.polyTriangulate("wheel")
            print(Components.compare_surface("wheel", before))
        """
        from mayatk.core_utils._surface_read import SurfaceRead

        check = original
        if original is not None and not isinstance(original, ptk.SurfaceCheck):
            check = Components.get_surface_check(original)
        if check is None:
            raise ValueError("The original holds no surface to compare with.")
        return check.compare(SurfaceRead.meshes(_ComponentsInternal._drawn_shapes(objects)), limits)

    @classmethod
    def get_standoff_distances(
        cls, objects, target, sample_limit: Optional[int] = None
    ) -> Dict[str, float]:
        """Measure how far each mesh in *objects* stands off *target*'s surface.

        For every mesh under *objects* (descendants included), returns the
        GREATEST world-space distance from any of its sampled points to the
        closest point on the nearest *target* mesh -- "how far out would a
        surface have to travel from the target to enclose this mesh"
        (:meth:`get_surface_distances`, the furthest).

        A bounding box cannot answer that: a mesh standing off an INTERIOR
        surface (a light fixture under a ceiling, a door inset in its opening)
        is wholly inside the target's box, so every box-derived measure reads
        zero for it. This walks the actual points.

        Parameters:
            objects: Meshes / groups to measure. Non-mesh nodes are skipped.
            target: The mesh(es) to measure against; the distance to the
                nearest one wins, so a multi-mesh target behaves as one shell.
            sample_limit: Points to sample per mesh (strided over its vertex
                order). ``None`` -> :attr:`STANDOFF_SAMPLES`; ``0`` -> every
                point (exact, and as slow as the mesh is dense).

        Returns:
            ``{mesh transform (full path): distance}`` in world units, one
            entry per measurable mesh. Empty when either side has no mesh.
        """
        limit = cls.STANDOFF_SAMPLES if sample_limit is None else int(sample_limit)
        sampled: Dict[str, list] = {}
        for source, shape in _ComponentsInternal._mesh_transform_shapes(objects):
            source_fn = _ComponentsInternal._mesh_fn(shape)
            points = source_fn.getPoints(om.MSpace.kWorld) if source_fn is not None else ()
            count = len(points)
            if not count:
                continue
            step = 1 if limit <= 0 or count <= limit else -(-count // limit)
            # Copies: an item of an MPointArray is a view of it, and this one goes with the loop.
            sampled[source] = [om.MPoint(points[i]) for i in range(0, count, step)]
        # One pass over every source's points: the target is prepared once.
        reach = cls.get_surface_distances([p for points in sampled.values() for p in points], target)
        if not reach:  # no source point, or no target mesh
            return {}
        distances, start = {}, 0
        for source, points in sampled.items():
            # The FURTHEST such distance over a mesh is what the cage has to clear.
            distances[source] = max(reach[start : start + len(points)])
            start += len(points)
        return distances

    @staticmethod
    def map_components_to_objects(components_list):
        """Map a list of components to their respective objects.

        Returns:
            dict: ``{node: [component, ...], ...}`` keyed by the component's
            node string exactly as ``cmds.ls`` disambiguates it (path-qualified
            when leaf names collide, namespace preserved) — one key per real
            object, safe to pass straight to Maya cmds. Leaf-name keys were
            dropped deliberately: they merged same-named objects into one group,
            which broke every per-object consumer (``polyBevel3`` refuses
            multi-object component lists outright).
        """
        result = defaultdict(list)
        for component in (
            cmds.ls(CoreUtils.as_strings(components_list), flatten=True) or []
        ):
            node, _, _ = _ComponentsInternal._split_component(component)
            if not node:
                continue
            result[node].append(component)
        return dict(result)

    @classmethod
    def _by_mesh(cls, objects) -> List[List[str]]:
        """What a polygon command takes at a time: the components given of one mesh, or a mesh whole,
        by its shape; a group's meshes one by one. A transform with two is refused while it is hidden, and what holds no mesh always
        is: that is left out."""
        from mayatk.node_utils._node_utils import NodeUtils

        found = []
        for node, given in cls.map_components_to_objects(objects).items():
            if given != [node]:  # components
                found.append(given)
                continue
            shapes = NodeUtils.get_shapes(node, descend=True, type="mesh")
            if not shapes:
                cmds.warning(f"Skipping {node}: it holds no polygon mesh.")
            found += [[shape] for shape in shapes]
        return found

    @staticmethod
    def _group_by_shared_keys(items):
        """Names that share a key, directly or through others, as sets.

        Parameters:
            items (list): ``(name, keys)`` pairs where ``keys`` is an iterable
                of hashable adjacency keys (e.g. vertex or edge ids).

        Returns:
            list: Sets of names, ordered by first appearance.
        """
        groups = ptk.IterUtils.group_by_shared(items, lambda item: item[1])
        return [{name for name, _keys in group} for group in groups]

    @classmethod
    def get_contiguous_edges(cls, components):
        """Get a list containing sets of adjacent edges.

        Edges group transitively by shared vertex. Topology is read through
        one edge iterator per mesh rather than per-edge
        polyListComponentConversion round-trips, so large selections stay
        fast and the returned names keep cmds.ls' transform-prefixed form.
        """
        edges = (
            cmds.ls(
                cmds.polyListComponentConversion(
                    CoreUtils.as_strings(components), toEdge=True
                )
                or [],
                flatten=True,
            )
            or []
        )

        items = []
        for node, indexed in _ComponentsInternal._components_by_node(
            edges, "e"
        ).items():
            edge_it = om.MItMeshEdge(_ComponentsInternal._mesh_dag_path(node))
            for name, idx in indexed:
                edge_it.setIndex(idx)
                items.append(
                    (name, ((node, edge_it.vertexId(0)), (node, edge_it.vertexId(1))))
                )
        return cls._group_by_shared_keys(items)

    @classmethod
    def get_contiguous_islands(cls, faces):
        """Get a list containing sets of adjacent polygon faces grouped by islands.

        Faces group transitively by shared edge (corner-touching faces stay
        separate), matching Maya's shell semantics for a face subset.
        """
        faces = cmds.ls(CoreUtils.as_strings(faces), flatten=True) or []

        items = []
        for node, indexed in _ComponentsInternal._components_by_node(
            faces, "f"
        ).items():
            face_it = om.MItMeshPolygon(_ComponentsInternal._mesh_dag_path(node))
            for name, idx in indexed:
                face_it.setIndex(idx)
                items.append((name, [(node, e) for e in face_it.getEdges()]))
        return cls._group_by_shared_keys(items)

    @staticmethod
    def get_islands(obj, returned_type="str", flatten=False):
        """Get the group of components in each separate island of a combined mesh."""
        candidates = cmds.ls(CoreUtils.as_strings(obj)) or []
        if not candidates:
            raise ValueError(f"Object not found: {obj}")
        obj_name = candidates[0]

        if not cmds.objectType(obj_name, isAType="transform") or not cmds.listRelatives(
            obj_name, type="mesh", shapes=True, noIntermediate=True
        ):
            raise ValueError(f"Expected a single mesh transform, got {obj_name}")

        num_faces = cmds.polyEvaluate(obj_name, face=True)
        unprocessed = set(range(num_faces))

        while unprocessed:
            index = next(iter(unprocessed))
            faces = (
                cmds.polySelect(obj_name, extendToShell=index, noSelection=True) or []
            )

            if returned_type == "str":
                yield ["{}.f[{}]".format(obj_name, i) for i in faces]

            elif returned_type == "int":
                yield [i for i in faces]

            elif returned_type == "obj":
                yield [
                    (cmds.ls("{}.f[{}]".format(obj_name, i)) or [None])[0]
                    for i in faces
                ]

            unprocessed.difference_update(faces)

    @classmethod
    def get_border_components(
        cls,
        components,
        returned_type="str",
        component_border=False,
    ):
        """Get border components from given component(s) or a polygon object based on connectivity."""
        components = cmds.ls(CoreUtils.as_strings(components), flatten=True) or []
        if not components:
            raise ValueError("No valid components given.")

        component_type = cls.get_component_type(components[0], "abv")
        if component_type is None:
            raise ValueError(f"Unrecognized component_type: {component_type}")

        border_components = []

        # Helpers (string-based) ----------------------------------------------
        def edge_face_count(edge):
            return len(_ComponentsInternal._connected_components(edge, "toFace"))

        def vertex_connected_edges(vtx):
            return _ComponentsInternal._connected_components(vtx, "toEdge")

        def vertex_connected_vertices(vtx):
            edges = _ComponentsInternal._connected_components(vtx, "toEdge")
            verts = (
                cmds.ls(
                    cmds.polyListComponentConversion(
                        edges, fromEdge=True, toVertex=True
                    )
                    or [],
                    flatten=True,
                )
                or []
            )
            return [v for v in verts if v != vtx]

        def face_connected_edges(face):
            return _ComponentsInternal._connected_components(face, "toEdge")

        # ---------------------------------------------------------------------

        if component_border:
            vertex_components = (
                cls.convert_component_type(components, "vtx", "str", flatten=True) or []
            )
            vertex_components_set = set(vertex_components)

            def is_border_vertex(comp):
                connected_v = vertex_connected_vertices(comp)
                connected_e = vertex_connected_edges(comp)
                return any(
                    cc not in vertex_components_set for cc in connected_v
                ) or any(edge_face_count(e) == 1 for e in connected_e)

            border_components = [
                comp for comp in vertex_components if is_border_vertex(comp)
            ]

            if component_type == "e":
                original_edges = (
                    cls.convert_component_type(components, "e", "str", flatten=True)
                    or []
                )
                # Count how many of the original edges each connected face has.
                face_edge_count = {}
                for edge in original_edges:
                    for face in _ComponentsInternal._connected_components(
                        edge, "toFace"
                    ):
                        face_edge_count[face] = face_edge_count.get(face, 0) + 1

                def is_border_edge(edge):
                    faces = _ComponentsInternal._connected_components(edge, "toFace")
                    return (
                        any(face_edge_count.get(f, 0) == 1 for f in faces)
                        or len(faces) == 1
                    )

                border_components = [
                    edge for edge in original_edges if is_border_edge(edge)
                ]
            elif component_type == "f":
                border_faces = (
                    cls.convert_component_type(
                        border_components, "f", "str", flatten=True
                    )
                    or []
                )
                comp_set = set(components)
                border_components = [comp for comp in border_faces if comp in comp_set]
        else:
            if component_type == "e":
                border_components = [
                    edge for edge in components if edge_face_count(edge) == 1
                ]
            elif component_type == "vtx":
                border_components = [
                    vtx
                    for vtx in components
                    if any(edge_face_count(e) == 1 for e in vertex_connected_edges(vtx))
                ]
            elif component_type == "f":
                border_faces = (
                    cls.convert_component_type(components, "f", "str", flatten=True)
                    or []
                )
                border_components = [
                    face
                    for face in border_faces
                    if any(edge_face_count(e) == 1 for e in face_connected_edges(face))
                ]
            else:
                raise ValueError(f"Unrecognized component_type: {component_type}")

        result = CoreUtils.convert_array_type(
            border_components, returned_type=returned_type
        )
        return result

    @staticmethod
    def get_furthest_vertices(vertices_a, vertices_b):
        """Determine the two furthest apart vertices, one from each of the two provided lists."""
        list_a = cmds.ls(CoreUtils.as_strings(vertices_a), flatten=True) or []
        list_b = cmds.ls(CoreUtils.as_strings(vertices_b), flatten=True) or []

        # Query each position once — not once per pair.
        positions_a = [
            (v, om.MVector(*cmds.pointPosition(v, world=True))) for v in list_a
        ]
        positions_b = [
            (v, om.MVector(*cmds.pointPosition(v, world=True))) for v in list_b
        ]

        max_dist = 0
        result_a = result_b = None
        for v1, v1_pos in positions_a:
            for v2, v2_pos in positions_b:
                dist = (v1_pos - v2_pos).length()
                if dist > max_dist:
                    max_dist = dist
                    result_a = v1
                    result_b = v2
        return (result_a, result_b)

    @classmethod
    def get_closest_verts(cls, a, b, tolerance=1000):
        """Find the two closest vertices between the two sets of vertices."""
        a = CoreUtils.convert_array_type(a, returned_type="str", flatten=True)
        b = CoreUtils.convert_array_type(b, returned_type="str", flatten=True)

        # Query each position once — not once per pair.
        b_positions = [(v2, cmds.pointPosition(v2, world=True)) for v2 in b]

        vert_pairs_and_distance = {}
        for v1 in a:
            v1_pos = cmds.pointPosition(v1, world=True)
            for v2, v2_pos in b_positions:
                distance = ptk.distance_between_points(v1_pos, v2_pos)
                if distance < tolerance:
                    vert_pairs_and_distance[(v1, v2)] = distance

        sorted_pairs = sorted(vert_pairs_and_distance.items(), key=lambda kv: kv[1])
        return [pair for pair, _ in sorted_pairs]

    @staticmethod
    @contextmanager
    def closest_point_probe(shape):
        """Temporary ``closestPointOnMesh`` node wired to *shape* for
        WORLD-space queries (``worldMatrix -> inputMatrix``), deleted on
        exit. Callers set ``.inPosition`` (world) and read ``.position`` /
        ``.normal`` / ``.closestVertexIndex``.
        """
        cpom = cmds.createNode("closestPointOnMesh")
        try:
            cmds.connectAttr(f"{shape}.outMesh", f"{cpom}.inMesh")
            cmds.connectAttr(f"{shape}.worldMatrix[0]", f"{cpom}.inputMatrix")
            yield cpom
        finally:
            cmds.delete(cpom)

    @classmethod
    @CoreUtils.undoable
    def get_closest_vertex(
        cls, vertices, obj, tolerance=0.0, freeze_transforms=False, returned_type="str"
    ):
        """Find the closest vertex of the given object for each vertex in the list of given vertices.

        ``freeze_transforms`` is a legacy convenience: it mutates *obj* before
        the query. It routes through ``XformUtils.freeze_transforms`` so the
        bake stays reversible, but a query helper is the wrong place to freeze
        — prefer freezing explicitly at the call site.
        """
        vertices = CoreUtils.convert_array_type(
            vertices, returned_type="str", flatten=True
        )

        obj = str(obj)
        if freeze_transforms:
            # Local import: xform_utils imports core_utils, so a module-level
            # import here would be circular.
            from mayatk.xform_utils._xform_utils import XformUtils

            # Engine path (store=True) rather than raw makeIdentity — a query
            # helper that mutates the scene must at least leave the bake
            # history Un-Freeze reads. The flag itself is legacy: prefer
            # freezing explicitly before the query.
            XformUtils.freeze_transforms(obj, force=True)

        # noIntermediate: with construction history / deformers the first
        # child shape can be the hidden "Orig" shape — sampling that would
        # return pre-deformation vertices.
        shapes = (
            cmds.listRelatives(obj, children=True, shapes=True, noIntermediate=True)
            or []
        )
        if not shapes:
            return {}
        target_shape = shapes[0]

        # World-space probe: without the worldMatrix hookup the node read
        # the world-space query positions in the target's LOCAL space and
        # returned the wrong vertex on any transformed target.
        with cls.closest_point_probe(target_shape) as cpm_node:
            closest_verts = {}
            for v1 in vertices:
                v1_pos = cmds.pointPosition(v1, world=True)
                cmds.setAttr(
                    f"{cpm_node}.inPosition",
                    v1_pos[0],
                    v1_pos[1],
                    v1_pos[2],
                    type="double3",
                )

                index = cmds.getAttr(f"{cpm_node}.closestVertexIndex")
                v2 = f"{target_shape}.vtx[{index}]"

                v2_pos = cmds.pointPosition(v2, world=True)
                distance = ptk.distance_between_points(v1_pos, v2_pos)

                if not tolerance or distance < tolerance:
                    closest_verts[v1] = CoreUtils.convert_array_type(
                        v2, returned_type=returned_type
                    )[0]

        return closest_verts

    @staticmethod
    def get_vertices_within_threshold(reference_vertices, max_distance):
        """Categorizes vertices of a mesh based on their distance from the first reference vertex."""
        reference_vertices = (
            cmds.ls(CoreUtils.as_strings(reference_vertices), flatten=True) or []
        )
        if not reference_vertices:
            return ([], [])

        reference_point = om.MVector(
            *cmds.pointPosition(reference_vertices[0], world=True)
        )
        node, _, _ = _ComponentsInternal._split_component(reference_vertices[0])

        # Use the shape if the descriptor is on a transform
        shapes = cmds.listRelatives(node, shapes=True, noIntermediate=True) or []
        mesh = shapes[0] if shapes else node

        # One world-space query for every point instead of a pointPosition
        # command per vertex.
        points = om.MFnMesh(_ComponentsInternal._mesh_dag_path(mesh)).getPoints(
            om.MSpace.kWorld
        )

        inside = []
        outside = []
        for i, point in enumerate(points):
            vtx = f"{mesh}.vtx[{i}]"
            distance = (om.MVector(point) - reference_point).length()
            if distance <= max_distance:
                inside.append(vtx)
            else:
                outside.append(vtx)

        return (inside, outside)

    @staticmethod
    def adjusted_distance_between_vertices(
        p1=None, p2=None, adjust: float = 0.0, as_percentage: bool = False
    ):
        """The distance between two points or vertices, adjusted by *adjust* (an
        amount, or a percentage with *as_percentage*). Twin of blendertk's
        ``Components.adjusted_distance_between_vertices``.

        Parameters:
            p1, p2: Points ``(x, y, z)`` or vertices. Both ``None``: the two
                selected vertices, in world space (where Maya merges).
            adjust (float): Added to the distance, or a percentage of it.
            as_percentage (bool): Read *adjust* as a percentage.

        Returns:
            (float/None): The distance; ``None`` when called with ``None`` and
                the selection is not exactly two vertices.
        """
        if p1 is None and p2 is None:
            verts = cmds.filterExpand(selectionMask=31, expand=True) or []
            if len(verts) != 2:
                return None
            p1, p2 = verts
        # Resolve component descriptors to positions if needed
        if isinstance(p1, str) and "." in p1:
            p1 = cmds.pointPosition(p1, world=True)
        if isinstance(p2, str) and "." in p2:
            p2 = cmds.pointPosition(p2, world=True)

        dist = ptk.distance_between_points(p1, p2)

        if as_percentage:
            dist *= 1 + adjust / 100
        else:
            dist += adjust

        return dist

    @staticmethod
    @CoreUtils.undoable
    def bridge_connected_edges(edges) -> None:
        """Bridges two connected edges."""
        edges = cmds.ls(cmds.filterExpand(edges, sm=32) or [], flatten=True) or []
        if not edges or len(edges) < 2:
            raise ValueError(
                "Invalid input: At least two edges are required for bridging."
            )

        # Vertices of each edge
        verts_a = set(_ComponentsInternal._connected_components(edges[0], "toVertex"))
        verts_b = set(_ComponentsInternal._connected_components(edges[1], "toVertex"))

        common = list(verts_a & verts_b)
        if not common:
            raise ValueError(
                "Cannot bridge edges: The provided edges do not share a common vertex."
            )
        common_vertex = common[0]

        cmds.polyExtrudeEdge(edges[0], ltz=0.1, ls=(1, 1, 1))
        cmds.refresh()

        new_vertices = (
            cmds.ls(cmds.polyListComponentConversion(toVertex=True) or [], flatten=True)
            or []
        )
        new_vertex_set = set(new_vertices)

        # Find the new vertex connected to the common vertex
        connected_new_vertex = None
        for nv in new_vertices:
            connected_to_nv = set(
                cmds.ls(
                    cmds.polyListComponentConversion(
                        cmds.polyListComponentConversion(
                            nv, fromVertex=True, toEdge=True
                        )
                        or [],
                        fromEdge=True,
                        toVertex=True,
                    )
                    or [],
                    flatten=True,
                )
                or []
            )
            if common_vertex in connected_to_nv:
                connected_new_vertex = nv
                break

        if connected_new_vertex is None:
            return

        cmds.move(
            *cmds.pointPosition(common_vertex),
            connected_new_vertex,
            absolute=True,
        )
        cmds.polyMergeVertex([connected_new_vertex, common_vertex], d=0.0, am=True)

        remaining = list(new_vertex_set - {connected_new_vertex})
        if not remaining:
            return
        remaining_new_vertex = remaining[0]
        target_remaining = list(verts_b - {common_vertex})
        if not target_remaining:
            return
        target_vertex_edge2 = target_remaining[0]

        cmds.move(
            *cmds.pointPosition(target_vertex_edge2),
            remaining_new_vertex,
            absolute=True,
        )
        cmds.polyMergeVertex(
            [remaining_new_vertex, target_vertex_edge2], d=0.0, am=True
        )

        cmds.select(clear=True)

    @classmethod
    def get_edge_path(
        cls, components, path="edgeLoop", returned_type="str", flatten=False
    ):
        """Query the polySelect command for the components along different edge paths."""
        objs = cmds.ls(CoreUtils.as_strings(components), objectsOnly=True) or []
        if not objs:
            return []
        obj = objs[0]

        cnums = cls.convert_component_type(
            components, "edge", returned_type="int", flatten=True
        )

        if len(cnums) < 2 and path in ("edgeRingPath", "edgeLoopPath"):
            print(
                f'File "{__file__}" in get_edge_path\n# Error: Operation requires at least two components. #\n Edges given: {cnums}',
            )
            return []

        if path == "edgeRing":
            edgesLong = cmds.polySelect(obj, q=True, edgeRing=cnums)

        elif path == "edgeRingPath":
            edgesLong = cmds.polySelect(obj, q=True, edgeRingPath=(cnums[0], cnums[1]))
            if not edgesLong:
                print(
                    f'File "{__file__}" in get_edge_path\n# Error: get_edge_path: Operation requires two edges that are on the same edge ring.\n\tEdges given: {cnums[0]}, {cnums[1]}',
                )
                return []

        elif path == "edgeLoopPath":
            edgesLong = cmds.polySelect(obj, q=True, edgeLoopPath=(cnums[0], cnums[1]))
            if not edgesLong:
                print(
                    f'File "{__file__}" in get_edge_path\n# Error: get_edge_path: Operation requires two edges that are on the same edge loop.\n\tEdges given: {cnums[0]}, {cnums[1]}',
                )
                return []
        else:  # EdgeLoop
            edgesLong = cmds.polySelect(obj, q=True, edgeLoop=cnums)

        objName = obj
        result = ptk.remove_duplicates(
            ["{}.e[{}]".format(objName, e) for e in (edgesLong or [])]
        )
        return CoreUtils.convert_array_type(
            result, returned_type=returned_type, flatten=flatten
        )

    @classmethod
    def get_shortest_path(cls, components, flatten=False):
        """Calculate the shortest path between two specified edge or vertex components within the same 3D object."""
        components = cmds.ls(CoreUtils.as_strings(components), flatten=True) or []
        if len(components) != 2:
            raise ValueError(f"Exactly two components are required. Got: {components}")
        a, b = components

        node_a, _, _ = _ComponentsInternal._split_component(a)
        node_b, _, _ = _ComponentsInternal._split_component(b)
        if node_a != node_b:
            raise ValueError("Components must belong to the same object")

        a_type = cls.get_component_type(a, returned_type="abv")
        b_type = cls.get_component_type(b, returned_type="abv")
        if a_type != b_type:
            raise ValueError("Both components must be of the same type")

        if a_type == "e":
            a_vertices = _ComponentsInternal._connected_components(a, "toVertex")
            b_vertices = _ComponentsInternal._connected_components(b, "toVertex")

            selected_a, selected_b = cls.get_furthest_vertices(a_vertices, b_vertices)
            a_index = cls.get_component_index(selected_a)
            b_index = cls.get_component_index(selected_b)

        elif a_type == "vtx":
            a_index = cls.get_component_index(a)
            b_index = cls.get_component_index(b)
        else:
            raise ValueError("Unsupported component type for path calculation")

        path_indices = (
            cmds.polySelect(node_a, q=True, shortestEdgePath=[a_index, b_index]) or []
        )

        if a_type == "e":
            objName = node_a
            result = [a] + [f"{objName}.e[{idx}]" for idx in path_indices] + [b]
        elif a_type == "vtx":
            result = []
            objName = node_a
            for idx in path_indices:
                edge = f"{objName}.e[{idx}]"
                vertices = (
                    cmds.polyListComponentConversion(edge, fromEdge=True, toVertex=True)
                    or []
                )
                result.extend(cmds.ls(vertices, flatten=True) or [])
        else:
            result = list(path_indices)

        return ptk.remove_duplicates(result)

    @staticmethod
    def get_normal(face):
        """Get the normal of a face in world space.

        Returns:
            om.MVector: The normal of the face in world space.
        """
        face = str(face)
        node, ctype, idx = _ComponentsInternal._split_component(face)
        if ctype != "f" or idx is None:
            raise TypeError(f"Input must be a face component descriptor, got {face!r}.")

        sel_list = om.MSelectionList()
        sel_list.add(node)
        dag_path = sel_list.getDagPath(0)
        # If we got the transform, walk to the shape.
        if dag_path.apiType() == om.MFn.kTransform:
            dag_path.extendToShape()

        mesh_fn = om.MFnMesh(dag_path)
        normal = mesh_fn.getPolygonNormal(idx, om.MSpace.kWorld)
        return normal

    @staticmethod
    def get_normal_vector(x):
        """Get the normal vectors of the given polygon object(s) or its components.

        Returns:
            dict: ``{face_index: [x, y, z], ...}`` parsed from polyInfo lines
            of the form ``"FACE_NORMAL   12: 0.000000 1.000000 0.000000"``.
        """
        objs = cmds.ls(CoreUtils.as_strings(x)) or []
        normals = cmds.polyInfo(objs, faceNormals=True) or []

        dct = {}
        for n in normals:
            parts = n.split()
            key = int(parts[1].rstrip(":"))
            dct[key] = [float(v) for v in parts[-3:]]

        return dct

    @classmethod
    def _edge_normal_angles(cls, edges: List[str]) -> Dict[str, float]:
        """Map each flattened edge name to the angle (degrees) between its two
        adjacent world-space face normals.

        Batched: one MFnMesh / MItMeshEdge per mesh with face normals cached,
        instead of two MSelectionList + MFnMesh constructions per edge — the
        difference between milliseconds and minutes on dense meshes. Border
        edges (a single adjacent face) map to 0.0. Non-edge entries are
        skipped and simply absent from the result.
        """
        result: Dict[str, float] = {}
        for node, indexed in _ComponentsInternal._components_by_node(
            edges, "e"
        ).items():
            dag = _ComponentsInternal._mesh_dag_path(node)
            mesh_fn = om.MFnMesh(dag)
            edge_it = om.MItMeshEdge(dag)
            face_normals: Dict[int, "om.MVector"] = {}
            for name, idx in indexed:
                edge_it.setIndex(idx)
                faces = edge_it.getConnectedFaces()
                if len(faces) != 2:
                    result[name] = 0.0
                    continue
                normals = []
                for f in faces:
                    normal = face_normals.get(f)
                    if normal is None:
                        normal = mesh_fn.getPolygonNormal(f, om.MSpace.kWorld)
                        face_normals[f] = normal
                    normals.append(normal)
                result[name] = math.degrees(normals[0].angle(normals[1]))
        return result

    @classmethod
    def get_normal_angle(cls, edges) -> Union[float, List[float]]:
        """Get the angle between the normals of the faces connected by one or more edges."""
        edges_list = cmds.ls(CoreUtils.as_strings(edges), flatten=True) or []
        angles = cls._edge_normal_angles(edges_list)
        result = [angles[e] for e in edges_list if e in angles]
        return ptk.format_return(result, edges)

    @classmethod
    def get_edges_by_normal_angle(
        cls,
        objects,
        low_angle: float = 0,
        high_angle: float = 180,
        return_angles: bool = False,
    ):
        """Return edges whose adjacent face-normal angle falls within a range.

        The range is matched with a small tolerance (``_ANGLE_MATCH_EPS``) on
        both ends so an edge whose *true* angle sits exactly on a bound (e.g. a
        cube's 90° edges against a bound of 90) is reliably included despite the
        sub-ulp float drift world-space face normals carry after a
        transform+freeze — otherwise those edges would silently fall outside.
        """
        edges = (
            cmds.ls(
                cls.convert_component_type(
                    objects, "edge", returned_type="str", flatten=True
                )
                or [],
                flatten=True,
            )
            or []
        )

        low = low_angle - cls._ANGLE_MATCH_EPS
        high = high_angle + cls._ANGLE_MATCH_EPS

        edge_angles = cls._edge_normal_angles(edges)

        filtered_edges = []
        for edge in edges:
            # Absent from the batch result = not a parseable edge component
            # (e.g. a stale name). Skip rather than crashing the selection.
            angle = edge_angles.get(str(edge))
            if angle is None:
                continue
            if low <= angle <= high:
                filtered_edges.append(edge)

        if return_angles:
            return filtered_edges, edge_angles
        return filtered_edges

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def set_edge_hardness(
        cls,
        objects,
        angle_threshold: float,
        upper_hardness: float = None,
        lower_hardness: float = None,
        unlock_normals: bool = False,
    ) -> List[str]:
        """Set edge hardness based on normal angle thresholds.

        Only the edges given (a component selection's edges, else every edge of
        the objects) are set: the others keep their flag and their look.

        Locked vertex normals (FBX/Marmoset imports) silently block
        ``polySoftEdge`` from updating shading. ``unlock_normals`` releases those
        at the vertices of the edges being set, and no others. When it is False
        and one of those vertices is locked, the operation is aborted before any
        edits: a console warning is emitted and the offending object paths are
        returned so the caller can surface a user-facing message.

        Parameters:
            objects: Meshes or their components; ``None`` takes the selection.
            angle_threshold (float): Edges at or above this angle (degrees) take
                *upper_hardness*, the others *lower_hardness*.
            upper_hardness (float, optional): 0 (hard) to 180 (soft); ``None``
                leaves those edges as they are.
            lower_hardness (float, optional): As *upper_hardness*.
            unlock_normals (bool): Release the locked normals in the way.

        Returns:
            list: Unambiguous object paths skipped because their vertex
            normals are locked and ``unlock_normals`` was False. Empty when
            the operation ran (or had nothing to do).
        """
        if upper_hardness is None and lower_hardness is None:
            return []

        all_edges, edge_angles = cls.get_edges_by_normal_angle(
            objects, 0, 180, return_angles=True
        )

        # Split at a boundary nudged below the threshold so an edge whose *true*
        # angle equals it (e.g. a cube's 90° edges) still classifies as "upper".
        # See _ANGLE_MATCH_EPS for why the raw threshold is unreliable.
        boundary = angle_threshold - cls._ANGLE_MATCH_EPS

        # {object: [(edges, hardness), ...]}: only the buckets that are set.
        object_to_buckets = {}
        for obj, edges in cls.map_components_to_objects(all_edges).items():
            upper = [e for e in edges if edge_angles[str(e)] >= boundary]
            lower = [e for e in edges if edge_angles[str(e)] < boundary]
            object_to_buckets[obj] = [
                (bucket, hardness)
                for bucket, hardness in (
                    (upper, upper_hardness),
                    (lower, lower_hardness),
                )
                if bucket and hardness is not None
            ]

        # Resolve each object's unambiguous LONG path up front for the report
        # (keys are cmds-safe node strings, one per real object, but not
        # necessarily long-form).
        object_to_paths = {
            obj: cmds.ls(obj, long=True, objectsOnly=True) or [obj]
            for obj in object_to_buckets
        }
        locked = {
            obj: [e for bucket, _ in buckets for e in bucket]
            for obj, buckets in object_to_buckets.items()
            if any(cls._has_locked_normals(bucket) for bucket, _ in buckets)
        }
        if locked and not unlock_normals:
            locked_objects = [path for obj in locked for path in object_to_paths[obj]]
            cmds.warning(
                "set_edge_hardness: aborted — locked vertex normals on "
                f"{', '.join(CoreUtils.short_name(o) for o in locked_objects)}. "
                "Enable 'Unlock Normals' to release them before applying "
                "hardness."
            )
            return locked_objects

        saved_selection = cmds.ls(sl=True, long=True) or []

        for obj, buckets in object_to_buckets.items():
            if obj in locked:
                cls._unlock_edge_normals(locked[obj])
            for bucket, hardness in buckets:
                cmds.polySoftEdge(bucket, angle=hardness, ch=True)

        # Soft edges display dotted, so the new hardness reads in the viewport.
        shown = [path for paths in object_to_paths.values() for path in paths]
        if shown:
            cmds.polyOptions(shown, se=True)

        # polySoftEdge mutates the active selection.
        # Restore the caller's selection so downstream UI (HUD counts, etc.)
        # don't see thousands of accidentally-selected edges.
        if saved_selection:
            cmds.select(saved_selection, replace=True)
        else:
            cmds.select(clear=True)

        return []

    @classmethod
    def get_faces_with_similar_normals(
        cls,
        faces,
        transforms=None,
        similar_faces=None,
        range_x=0.1,
        range_y=0.1,
        range_z=0.1,
        returned_type="str",
    ):
        """Filter for faces with normals that fall within an X,Y,Z tolerance.

        Searches across every transform spanned by ``faces`` (or ``transforms``
        if provided), so multi-object selections are honored. Each matching
        face appears at most once in the returned list.
        """
        faces = cmds.ls(CoreUtils.as_strings(faces), flatten=True) or []
        similar_faces = list(similar_faces) if similar_faces else []
        if not faces:
            return similar_faces

        if not transforms:
            transforms = list(
                dict.fromkeys(
                    t for face in faces for t in (cmds.ls(face, objectsOnly=True) or [])
                )
            )

        # Source normals — one batched polyInfo call regardless of source count.
        source_normals = list(cls.get_normal_vector(faces).values())
        if not source_normals:
            return similar_faces

        seen = set(similar_faces)
        for node in transforms:
            node_faces = (
                cls.get_components(
                    node, "faces", returned_type=returned_type, flatten=True
                )
                or []
            )
            if not node_faces:
                continue
            # One polyInfo per transform; keyed by face index.
            normals_by_idx = cls.get_normal_vector(node_faces)
            for f in node_faces:
                if f in seen:
                    continue
                try:
                    idx = int(str(f).rsplit("[", 1)[1].rstrip("]"))
                except (IndexError, ValueError):
                    continue
                n = normals_by_idx.get(idx)
                if n is None:
                    continue
                nX, nY, nZ = n
                for sX, sY, sZ in source_normals:
                    if (
                        abs(sX - nX) <= range_x
                        and abs(sY - nY) <= range_y
                        and abs(sZ - nZ) <= range_z
                    ):
                        similar_faces.append(f)
                        seen.add(f)
                        break

        return similar_faces

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def average_normals(cls, objects, by_uv_shell=False):
        """Average the normals of the given objects (``None``: the selection)."""
        from mayatk.uv_utils._uv_utils import UvUtils

        for components in cls._by_mesh(objects):
            if by_uv_shell:
                # The sets are faces: given edges, only those of them are softened.
                split = _ComponentsInternal._split_component
                given = {i for _, kind, i in map(split, components) if kind == "e"}
                for uv_set in UvUtils.get_uv_shell_sets(components):
                    if given:
                        inner = cmds.polyListComponentConversion(
                            uv_set, toEdge=True, internal=True
                        )
                        uv_set = [
                            e
                            for e in cmds.ls(inner, flatten=True) or []
                            if inner and split(e)[2] in given
                        ]
                    if uv_set:
                        cmds.polySoftEdge(uv_set, a=180)
            else:
                cmds.polySoftEdge(components, a=180)

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def set_edge_softness(cls, objects, soft: bool = True) -> None:
        """Soften (``soft=True``) or harden the edge normals of *objects*.

        Whole meshes, or just the given components; ``None`` takes the
        selection. Soft edges then display dotted, so the result reads in the
        viewport, and the selection is left as it was.
        """
        saved = cmds.ls(sl=True, long=True) or []
        for components in cls._by_mesh(objects):
            cmds.polySoftEdge(components, angle=180 if soft else 0)
            shapes = cmds.ls(components, objectsOnly=True, long=True) or []
            if shapes:
                cmds.polyOptions(shapes, se=True)
        if saved:
            cmds.select(saved, replace=True)

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def set_to_face_normals(objects) -> None:
        """Set the vertex normals of *objects* to their faces' (faceted shading).

        ``None`` takes the selection, which is left as it was.
        """
        with CoreUtils.preserved_selection():
            # polySetToFaceNormal acts on the active selection.
            cmds.select(CoreUtils.as_strings(objects), replace=True)
            cmds.polySetToFaceNormal()

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def reverse_normals(cls, objects, mode: int = 0) -> None:
        """Reverse the normals of *objects* (meshes, or just the given faces).

        ``mode`` is ``polyNormal``'s: 0 Reverse, 1 Propagate, 2 Conform,
        3 Reverse and Extract, 4 Reverse and Propagate. ``None`` takes the
        selection.
        """
        for components in cls._by_mesh(objects):
            cmds.polyNormal(components, normalMode=mode, userNormalMode=1)

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def toggle_normal_lock(cls, objects) -> Optional[bool]:
        """Lock the vertex normals of *objects* as they are, or unlock them when
        every one is locked already.

        Objects take all their vertices (a group, its meshes'), components their
        own (as vertices); ``None`` takes the selection, which is left as it was.
        Locking changes no normal and no hard edge; unlocked, the normals follow
        the hard edges again.

        Returns:
            True when the normals are now locked, False when unlocked, None when
            *objects* hold no vertices.
        """
        meshes = [
            cmds.polyListComponentConversion(given, toVertex=True)
            for given in cls._by_mesh(objects)
        ]
        meshes = [vertices for vertices in meshes if vertices]
        if not meshes:
            return None
        locked = [
            cmds.polyNormalPerVertex(vertices, q=True, freezeNormal=True) or []
            for vertices in meshes
        ]
        lock = not all(all(corners) for corners in locked)
        with CoreUtils.preserved_selection():
            for vertices, corners in zip(meshes, locked):
                if lock:
                    cls._lock_normals(vertices, corner_by_corner=any(corners))
                else:
                    cmds.polyNormalPerVertex(vertices, unFreezeNormal=True)
        return lock

    @classmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def transfer_normals(cls, objects, space: str = "world"):
        """Transfer vertex normals from the first mesh of *objects* to the rest
        (``None``: the selection, in selection order).

        ``space`` says how the meshes are matched. ``"world"`` and ``"local"`` go by
        where they stand (in the world, or each in its own space): corner to
        corner where the same mesh stands in the same place, else each corner
        from the nearest surface that looks its way (``ptk.MeshCorners.carry``), so
        hard edges stay hard. ``"component"`` and ``"topology"`` go by number,
        wherever the meshes stand, and need the same faces. In the world a normal
        keeps its direction in the world, else its direction on the object. Not
        Maya's ``transferAttributes``: by place it bleeds over hard edges, and it
        copies directions on the object in every space, wrong on a turned target
        (measured).

        A target carrying deformers keeps them: the normals are baked into its
        input shape rather than the transfer being flattened with a Delete
        History (which would unbind a rigged mesh). In a pose it shows them as it
        stands there; matched by number with a mesh shaped as it is at rest, at
        rest. That write is recorded (see ``_bake_normals_through_deformers``), so
        one undo reverts the transfer there too.

        Objects can share a mesh: it takes the normals once, as the first of them
        stands, and the source's own takes none. A referenced mesh with history is
        left as it is, with a warning: that history cannot be deleted.

        Raises:
            ValueError: Before anything changes: an unknown ``space``, fewer than two
                meshes, or by number without the same faces.
        """
        import numpy as np

        from mayatk.node_utils._node_utils import NodeUtils

        spaces = ("world", "local", "component", "topology")
        if space not in spaces:
            raise ValueError(f"space parameter must be one of: {', '.join(spaces)}")

        objs: List[str] = []
        for obj in cmds.ls(CoreUtils.as_strings(objects), long=True) or []:
            ntype = cmds.objectType(obj)
            if ntype == "mesh":
                parents = cmds.listRelatives(obj, parent=True, fullPath=True) or []
                if parents:
                    objs.append(parents[0])
            elif ntype == "transform":
                shapes = cmds.listRelatives(obj, shapes=True, noIntermediate=True, fullPath=True) or []
                if shapes and cmds.objectType(shapes[0]) == "mesh":
                    objs.append(obj)
        if len(objs) < 2:
            raise ValueError("Transfer needs a source mesh and one or more target meshes.")

        source_mesh, *target_meshes = objs
        in_world, by_place = space == "world", space in ("world", "local")

        source, given = cls._read_corners(source_mesh, in_world)
        targets = {cls._shared_mesh(mesh): mesh for mesh in reversed(target_meshes)}
        targets.pop(cls._shared_mesh(source_mesh), None)
        asked = []
        for target_mesh in reversed(targets.values()):  # as named
            target, own = cls._read_corners(target_mesh, in_world)
            asked.append((target_mesh, target, own, source.carry_normals(given, target, own, by_place)))
        for target_mesh, target, own, normals in asked:
            if in_world:
                matrix = np.array(cls._mesh_dag_path(target_mesh).inclusiveMatrix())
                normals = target.turned(normals, matrix.reshape(4, 4).T, back=True)
            if cmds.getAttr(f"{cls._mesh_dag_path(target_mesh).fullPathName()}.opposite"):
                normals = -normals  # as they are stored

            # A rigged target must keep its deformers: an unconditional
            # `delete(constructionHistory=True)` here is Maya's Delete
            # History, which takes the skinCluster (and the orig shape) with
            # it — the same bug class as UvUtils.transfer_uvs carried.
            if NodeUtils.get_deformers(target_mesh):
                cls._bake_normals_through_deformers(target_mesh, target, own, normals, None if by_place else source)
                continue
            NodeUtils.delete_history(target_mesh)
            shape = cls._mesh_dag_path(target_mesh).fullPathName()
            if cmds.connectionInfo(f"{shape}.inMesh", isDestination=True):
                cls._warn_of_history(target_mesh)
                continue
            cls._write_normals(target_mesh, target, own, normals)

    #: The Transfer menu (:meth:`get_transfer_types` / :meth:`transfer`): Maya's
    #: Transfer items -- label -> (MEL, the fewest source + target surfaces it
    #: needs, whether it opens a window or tool the user finishes, what it does).
    _TRANSFERS = {
        "Maps": (
            "performSurfaceSampling 1",
            0,
            True,
            "Add source and target surfaces in the window, then bake.",
        ),
        "Attribute Values": (
            "TransferAttributeValues",
            2,
            False,
            "UVs, vertex positions and colors, source → targets.",
        ),
        "Shading Sets": (
            "performTransferShadingSets 0",
            2,
            False,
            "Shader assignments, source → targets.",
        ),
        "Vertex Order": (
            "TransferVertexOrder",
            2,
            True,
            "Click a source vertex, then the matching target vertex.",
        ),
    }

    @classmethod
    def get_transfer_types(cls) -> Dict[str, str]:
        """The Transfer menu: ``{label: what it does}`` in menu order, each a
        transfer :meth:`transfer` runs. Twin of blendertk's
        ``Components.get_transfer_types`` (Blender's Data Transfer layers there)."""
        return {label: spec[3] for label, spec in cls._TRANSFERS.items()}

    @classmethod
    @CoreUtils.undoable
    def transfer(cls, objects, transfer_type: str):
        """Run a :meth:`get_transfer_types` transfer from the first surface of
        *objects* to the rest, as Maya's Transfer menu does. Twin of blendertk's
        ``Components.transfer``.

        Parameters:
            objects (list/None): The surfaces, the source first; ``None`` takes the
                selection, the source selected first (a selected component counts
                as its object).
            transfer_type (str): A :meth:`get_transfer_types` label.

        Returns:
            (list/None): ``[source, *targets]``; ``None`` for a window or tool the
                user finishes (Maps, Vertex Order); ``[]`` with nothing selected.

        Raises:
            ValueError: An unknown type, or too few surfaces.
            RuntimeError: Maya refused it.
        """
        spec = cls._TRANSFERS.get(transfer_type)
        if spec is None:
            raise ValueError(
                f"Unknown transfer '{transfer_type}': {', '.join(cls._TRANSFERS)}."
            )
        command, needed, interactive, _ = spec
        if objects is not None:
            nodes = [str(o) for o in CoreUtils.as_strings(objects)]
            cmds.select(nodes, replace=True) if nodes else cmds.select(clear=True)
        surfaces = cls._transfer_surfaces()
        if needed and not surfaces:
            return []
        if len(surfaces) < needed:
            raise ValueError(
                "A source and at least one target surface are needed: select the "
                f"source first, then the target(s) ({len(surfaces)} of {needed} selected)."
            )
        mel.eval(command)
        return None if interactive else surfaces

    @classmethod
    def _bake_normals_through_deformers(
        cls, target: str, mesh: "ptk.MeshCorners", own, normals, source: Optional["ptk.MeshCorners"] = None
    ) -> None:
        """:meth:`_write_normals` onto *target*'s input shape, leaving the deformer
        stack standing; see :meth:`NodeUtils.bake_onto_input_shape` for why neither
        ``delete -ch`` nor a plain write to the visible shape will do. The normals
        are those to be seen on it as it is drawn, or at rest where *source*, the
        mesh they are of, is shaped more like that.
        """
        import numpy as np

        from mayatk.node_utils._node_utils import NodeUtils

        def write(input_shape, live):
            rest, posed = (cls._read_corners(shape)[0] for shape in (input_shape, live))
            if not rest.same_faces(posed):
                cls._warn_of_history(target)
                return
            size = float(np.ptp(rest.points, axis=0).max(initial=0.0))
            bent = bool(np.abs(posed.points - rest.points).max(initial=0.0) > 1e-6 * size)
            if bent and source is not None:
                bent = source.most_like(rest, posed) == 1
            cls._write_normals(input_shape, mesh, own, normals, live if bent else None)

        NodeUtils.bake_onto_input_shape(target, None, lambda live: live, write, label="transfer_normals")

    @staticmethod
    def _warn_of_history(target: str) -> None:
        """Say that *target* is left as it is (:meth:`transfer_normals`)."""
        cmds.warning(
            f"transfer_normals: {CoreUtils.leaf_name(target)} is left as it is: it has history that cannot be "
            "deleted, as on a referenced mesh."
        )

    @classmethod
    def filter_components_by_connection_count(
        cls, components, num_of_connected=(0, 2), connected_type="", returned_type="str"
    ):
        """Get a list of components filtered by the number of their connected components."""
        if isinstance(num_of_connected, (tuple, list)) and len(num_of_connected) == 2:
            lowRange, highRange = num_of_connected
        elif isinstance(num_of_connected, int):
            lowRange = highRange = num_of_connected
        else:
            raise TypeError(
                f"num_of_connected expected an int or two int tuple, got {type(num_of_connected)}"
            )

        typ = cls.get_component_type(components)
        if connected_type:
            ctype = cls.convert_alias(connected_type)
        else:
            ctype = typ

        result = []
        for c in cmds.ls(CoreUtils.as_strings(components), flatten=True) or []:
            attached = cls.convert_component_type(c, ctype, flatten=True) or []
            n = len(attached)
            if n >= lowRange and n <= highRange:
                result.append(c)

        return CoreUtils.convert_array_type(result, returned_type=returned_type)

    @classmethod
    def get_vertex_normal(cls, vertex, angle_weighted=False):
        """Return the normal at the given vertex."""
        candidates = cmds.ls(CoreUtils.as_strings(vertex), objectsOnly=True) or []
        if not candidates:
            return None
        node = candidates[0]
        # Resolve transform → shape if needed
        if cmds.objectType(node) == "transform":
            shapes = cmds.listRelatives(node, shapes=True, noIntermediate=True) or []
            if shapes:
                node = shapes[0]

        sel_list = om.MSelectionList()
        sel_list.add(node)
        dag_path = sel_list.getDagPath(0)
        mesh_fn = om.MFnMesh(dag_path)

        vtxID = CoreUtils.convert_array_type(vertex, "int")[0]
        return mesh_fn.getVertexNormal(vtxID, angle_weighted, space=om.MSpace.kWorld)

    @staticmethod
    def get_vector_from_components(components):
        """Get a vector representing the averaged and normalized vertex-face normals."""
        vertices = cmds.polyListComponentConversion(components, toVertex=True) or []

        norm = cmds.polyNormalPerVertex(vertices, query=True, xyz=True) or []
        if not norm:
            return (0.0, 0.0, 0.0)
        normal_vector = (
            sum(norm[0::3]) / len(norm[0::3]),
            sum(norm[1::3]) / len(norm[1::3]),
            sum(norm[2::3]) / len(norm[2::3]),
        )
        return normal_vector

    @staticmethod
    @CoreUtils.undoable
    def crease_edges(edges=None, amount=None, angle=None):
        """Crease *edges* (subdivision sharpness), optionally softening or hardening
        them by angle. One undo step.

        Twin of blendertk's ``Components.crease_edges`` (the Subdivision Surface
        edge crease there): what tentacle's crease panel calls with ``None``.

        Parameters:
            edges (str/list, optional): Edges (or vertices, for a vertex crease),
                or objects for all their edges. ``None`` takes the selection: the
                selected components, else every edge of the selected objects.
            amount (float, optional): The crease (``polyCrease``), 0 (none) to 10
                (full); ``None`` leaves it.
            angle (float, optional): Harden the edges whose angle exceeds it and
                soften the rest (``polySoftEdge``), in degrees; ``None`` leaves
                them.

        Returns:
            list: The edges acted on, flattened; ``[]`` when there were none.
        """
        nodes = (
            CoreUtils.as_strings(edges)
            if edges is not None
            else cmds.ls(selection=True) or []
        )
        # Guarded: ``cmds.ls`` given an empty list answers as if given nothing.
        nodes = (cmds.ls(nodes, flatten=True) or []) if nodes else []
        components = [n for n in nodes if "." in n]
        objects = [n for n in nodes if "." not in n]
        if objects:
            converted = cmds.polyListComponentConversion(objects, toEdge=True) or []
            if converted:
                components += cmds.ls(converted, flatten=True) or []
        if not components:
            return []

        if amount is not None:
            cmds.polyCrease(components, value=amount, vertexValue=amount)

        if angle is not None:
            cmds.polySoftEdge(components, angle=angle)
        return components

    @staticmethod
    def get_creased_edges(edges):
        """Return any creased edges from a list of edges."""
        creased_edges = []
        for e in cmds.ls(CoreUtils.as_strings(edges), flatten=True) or []:
            try:
                value = cmds.polyCrease(e, query=True, value=True)
                if value and value[0] > 0:
                    creased_edges.append(e)
            except Exception:
                continue
        return creased_edges

    @staticmethod
    @CoreUtils.undoable
    def transfer_creased_edges(frm=None, to=None):
        """Copy the edge creases of *frm* to the same edge ids on each of *to*
        (meshes of one topology). One undo step.

        ``frm`` ``None`` takes the selection in selection order: the first object
        is the source, the rest the targets (``to`` ``None``). Twin of blendertk's
        ``Components.transfer_creased_edges`` (nearest edge there, the active
        mesh the source: Blender's convention).

        Returns:
            list: The targets; ``[]`` with nothing selected.

        Raises:
            ValueError: No source or no target.
        """
        if frm is None:
            selection = cmds.ls(orderedSelection=True, objectsOnly=True) or []
            if not selection:
                return []
            frm = selection[0]
            if to is None:
                to = selection[1:]
        # Guarded: ``cmds.ls`` given an empty list answers as if given nothing.
        frm, to = CoreUtils.as_strings(frm), CoreUtils.as_strings(to)
        source = (cmds.ls(frm, objectsOnly=True) or []) if frm else []
        targets = (cmds.ls(to, objectsOnly=True) or []) if to else []

        if not (source and targets):
            raise ValueError(
                "Transfer needs a source object and one or more target objects."
            )

        src = source[0]
        try:
            crease_values = cmds.polyCrease(f"{src}.e[*]", query=True, value=True) or []
        except RuntimeError:
            crease_values = []

        for target in targets:
            for edge_id, crease_value in enumerate(crease_values):
                if crease_value > 0:
                    cmds.polyCrease(f"{target}.e[{edge_id}]", value=crease_value)
        return targets


    # ------------------------------------------------------------------ polygon operations
    # What tentacle's polygons panel calls (twins in blendertk's ``Components``):
    # ``None`` takes the selection; ``[]`` comes back with nothing to act on.

    @staticmethod
    @CoreUtils.undoable
    def extrude(components=None, keep_faces_together=True, divisions=1, thickness=0.0):
        """Extrude faces, edges or vertices with Maya's own Extrude, which
        classifies the selection (any mask, multi-component included), batches
        per object and leaves the extrude manipulator up. One undo step. Twin of
        blendertk's ``Components.extrude``.

        Maya's Extrude reads its settings from optionVars, so these are swapped
        in for the call and Maya's own restored after.

        Parameters:
            components: Faces, edges, vertices or meshes (a mesh extrudes its
                faces); ``None``: the selection.
            keep_faces_together (bool): Extrude connected faces and edges as one
                region; off, each face along its own normal.
            divisions (int): Segments along the extrusion.
            thickness (float): Push faces and edges along their normals by this
                much (Maya's Extrude Thickness); 0 extrudes in place.

        Returns:
            list: What was extruded; ``[]`` with nothing selected.
        """
        import maya.mel as mel

        nodes = (
            CoreUtils.as_strings(components)
            if components is not None
            else cmds.ls(selection=True) or []
        )
        if not nodes:
            return []
        if components is not None:
            cmds.select(nodes, replace=True)
        with CoreUtils.temp_option_vars(
            {
                "polyKeepFacetsGrouped": bool(keep_faces_together),
                "polyExtrudeFaceDivisions": int(divisions),
                "polyExtrudeEdgeDivisions": int(divisions),
                "polyExtrudeVertexDivisions": int(divisions),
                "polyExtrudeFaceThickness": float(thickness),
                "polyExtrudeEdgeThickness": float(thickness),
            }
        ):
            mel.eval("PolyExtrude")
        return nodes

    @staticmethod
    @CoreUtils.undoable
    def inset_faces(faces=None, offset=0.1, depth=0.0, individual=False):
        """Inset the selected faces: a new border ring *offset* inside the
        region, the region raised or lowered by *depth* (``polyExtrudeFacet``).
        One undo step. Twin of blendertk's ``Components.inset_faces``.

        Parameters:
            faces: Faces; ``None``: the selection (only its faces).
            offset (float): How far the border sits inside the region's edge.
            depth (float): Move the inset region along its normal.
            individual (bool): Inset each face on its own.

        Returns:
            list: The extrude node(s); ``[]`` with no face.
        """
        faces = Components._polygon_components(faces, 34)
        if not faces:
            return []
        return (
            cmds.polyExtrudeFacet(
                faces,
                keepFacesTogether=not individual,
                divisions=1,
                offset=offset,
                thickness=depth,
                smoothingAngle=30,
            )
            or []
        )

    @staticmethod
    @CoreUtils.undoable
    def divide_faces(faces=None, u=True, v=True, cuts=1, tris=False):
        """Divide the selected faces (``polySubdivideFacet``, face by face: on
        several adjacent faces at once, a divided face turns its neighbor into an
        n-gon that no longer divides). One undo step. Twin of blendertk's
        ``Components.divide_faces``.

        Parameters:
            faces: Faces; ``None``: the selection (only its faces).
            u (bool): Split along U (the face's first edge's direction).
            v (bool): Split along V. With *u*: both ways.
            cuts (int): Cuts in each split direction.
            tris (bool): Divide into triangles.

        Returns:
            list: The faces divided; ``[]`` with no face.
        """
        faces = Components._polygon_components(faces, 34)
        if not faces:
            return []
        cuts = max(int(cuts), 1)
        both = (u and v) or tris
        if both and cuts == 1:  # one exponential subdivision: 4 quads / 4 tris
            divisions, divisions_u, divisions_v, method = 1, 0, 0, 0
        else:  # linear: cuts + 1 segments along each enabled direction
            divisions, method = 0, 1
            divisions_u = cuts + 1 if (u or tris) else 0
            divisions_v = cuts + 1 if (v or tris) else 0
        for face in faces:
            cmds.polySubdivideFacet(
                face,
                divisions=divisions,
                divisionsU=divisions_u,
                divisionsV=divisions_v,
                mode=1 if tris else 0,
                subdMethod=method,
            )
        return faces

    @staticmethod
    @CoreUtils.undoable
    def circularize(components=None):
        """Reshape the selected vertices, edges or faces into an even circle
        (``polyCircularize``). One undo step. Twin of blendertk's (LoopTools
        Circle there).

        Returns:
            list: The circularize node(s); ``[]`` with no component.
        """
        components = Components._polygon_components(components, (31, 32, 34))
        if not components:
            return []
        return cmds.polyCircularize(components, ch=True) or []

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def fill_holes(components):
        """Cap the open holes bounded by the selection's border edges (Maya's
        Fill Hole: a mesh fills all of its holes). One undo step. Twin of
        blendertk's.

        Returns:
            list: What was filled; ``[]`` with nothing selected.
        """
        return Components._run_mel_on(CoreUtils.as_strings(components), "FillHole")

    @staticmethod
    @CoreUtils.selected
    def symmetrize(components):
        """Mirror the selected components across the symmetry axis with Maya's
        Symmetrize, which asks for the edge that defines the axis when symmetry
        is off. Twin of blendertk's.

        Returns:
            list: What was mirrored; ``[]`` with nothing selected.
        """
        return Components._run_mel_on(CoreUtils.as_strings(components), "Symmetrize")

    @staticmethod
    @CoreUtils.undoable
    def bridge_edges(edges=None):
        """Span two edge selections with new faces (``polyBridgeEdge``), capping
        the bridged border; edges that share a vertex bridge through
        :meth:`bridge_connected_edges`. One undo step. Twin of blendertk's.

        Returns:
            list: The edges bridged; ``[]`` with no edge.

        Raises:
            ValueError: Edges sharing a vertex that do not make a bridge.
        """
        edges = Components._polygon_components(edges, 32)
        if not edges:
            return []
        try:
            if cmds.polyBridgeEdge(edges, curveType=0, divisions=0):
                cmds.polyCloseBorder(edges)
        except RuntimeError:  # edges that share a vertex
            Components.bridge_connected_edges(edges)
        return edges

    @staticmethod
    @CoreUtils.undoable
    def collapse_components(components=None):
        """Collapse each selected face to its own point; merge the selected edges
        and vertices at one center. One undo step. Twin of blendertk's.

        Routed on the selection, not the selectType mask (the multi-component
        mask names no type). Faces picked through several instances fold onto
        one path first, as Maya's own poly actions do. Edges or vertices picked
        beside faces are left as they are, and returned as skipped.

        Parameters:
            components: Components; ``None``: the selection.

        Returns:
            tuple: ``(collapsed, skipped)``; ``([], [])`` with no component (an
                object pick is refused: MergeToCenter would take all of its
                vertices).
        """
        import maya.mel as mel

        if components is not None:
            nodes = CoreUtils.as_strings(components)
            if not nodes:
                return [], []
            cmds.select(nodes, replace=True)
        if not cmds.filterExpand(selectionMask=(31, 32, 34), expand=False):
            return [], []
        if cmds.filterInstances(q=True, shapes=True):
            cmds.select(cmds.filterInstances(shapes=True), replace=True)
        faces = cmds.filterExpand(selectionMask=34, expand=False)
        if faces:
            skipped = cmds.filterExpand(selectionMask=(31, 32), expand=False) or []
            history = cmds.constructionHistory(q=True, toggle=True)
            for object_faces in Components.map_components_to_objects(faces).values():
                # polyCollapseFacet refuses a multi-object list
                cmds.polyCollapseFacet(object_faces, constructionHistory=history)
            return list(faces), list(skipped)
        merged = cmds.filterExpand(selectionMask=(31, 32), expand=False) or []
        was_edge = cmds.selectType(q=True, edge=True)
        mel.eval("MergeToCenter")
        if was_edge:
            cmds.selectType(edge=True)
        return list(merged), []

    @staticmethod
    def connect_components(components=None):
        """Connect vertices and edges with Maya's interactive Connect tool,
        which connects the selected ones and stays up for more picks. Twin of
        blendertk's (a one-shot connect there).

        Returns:
            bool: True: the tool is active.
        """
        import maya.mel as mel

        if components is not None:
            cmds.select(CoreUtils.as_strings(components), replace=True)
        mel.eval("dR_connectTool")
        return True

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def poke_faces(faces):
        """Add a center vertex to each selected face, fanning it into triangles
        (Maya's Poke). One undo step. Twin of blendertk's.

        Returns:
            list: What was poked; ``[]`` with nothing selected.
        """
        return Components._run_mel_on(CoreUtils.as_strings(faces), "PokePolygon")

    @staticmethod
    def slide_edges(edges=None):
        """Start Maya's Slide Edge tool: drag the selected edge loops along their
        neighboring edges. Twin of blendertk's (the modal edge slide there).

        Returns:
            bool: True: the tool is active.
        """
        import maya.mel as mel

        if edges is not None:
            cmds.select(CoreUtils.as_strings(edges), replace=True)
        mel.eval("SlideEdgeTool")
        return True

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def offset_edge_loops(edges):
        """Add an edge loop on each side of the selected edges (Maya's Offset
        Edge Loop, with its option-box settings). One undo step. Twin of
        blendertk's.

        Returns:
            list: What was offset; ``[]`` with nothing selected.
        """
        return Components._run_mel_on(
            CoreUtils.as_strings(edges), "performPolyDuplicateEdge 0"
        )

    @staticmethod
    @CoreUtils.undoable
    @CoreUtils.selected
    def edit_edge_flow(edges):
        """Move the selected edges to follow the surrounding surface curvature
        (``polyEditEdgeFlow``). One undo step. Twin of blendertk's.

        Returns:
            list: The edges; ``[]`` with nothing selected.
        """
        edges = CoreUtils.as_strings(edges)
        cmds.polyEditEdgeFlow(edges, adjustEdgeFlow=1)
        return edges

    @staticmethod
    @CoreUtils.undoable
    def toggle_face_holes(faces=None):
        """Toggle the selected faces' hole state (``polyHole``): holes render
        and display invisible. One state for all: restored when they are holes,
        else made holes. One undo step. Maya's: Blender has no persistent hole
        flag (tentacle's ``.ui`` tags the button ``requires="maya"``).

        Returns:
            (tuple/list): ``(holes, faces)``: whether the faces are holes now;
                ``[]`` with no face.
        """
        faces = Components._polygon_components(faces, 34)
        if not faces:
            return []
        current = cmds.polyHole(faces, q=True, assignHole=True)
        if isinstance(current, (list, tuple)):
            current = bool(current) and all(current)
        holes = not current
        cmds.polyHole(faces, assignHole=holes)
        return holes, faces

# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass

# -----------------------------------------------------------------------------
# Notes
# -----------------------------------------------------------------------------
