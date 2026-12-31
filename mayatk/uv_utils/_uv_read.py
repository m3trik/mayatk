# !/usr/bin/python
# coding=utf-8
"""How this package reads a mesh's UV layout as triangles: one reading, for every part that needs it."""

from typing import Iterable, NamedTuple, Optional

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk


class UvTriangles(NamedTuple):
    """The triangles Maya draws a mesh with, face by face: each corner's UV and vertex."""

    #: Rows of the set's own UVs, ``(n, 3)``; ``-1`` at the corners of a face that has none.
    uv_ids: np.ndarray
    #: Vertex numbers, ``(n, 3)``.
    vertex_ids: np.ndarray
    #: The face each is of, ``(n,)``.
    faces: np.ndarray

    @property
    def mapped(self) -> np.ndarray:
        """Which of them have UVs."""
        return self.uv_ids[:, 0] >= 0


class _UvReadInternal:
    """Reads the UVs of one mesh through the API, which leaves its current set as it is."""

    @staticmethod
    def mesh(node) -> Optional["om.MFnMesh"]:
        """The mesh *node* is, or shows: a transform's own instance of it. ``None`` where it shows none."""
        node = str(node)
        if cmds.objectType(node, isAType="transform"):
            shapes = cmds.listRelatives(node, shapes=True, noIntermediate=True, fullPath=True, type="mesh")
            if not shapes:
                return None
            node = shapes[0]
        dag = om.MSelectionList().add(node).getDagPath(0)
        return om.MFnMesh(dag) if dag.hasFn(om.MFn.kMesh) else None

    @staticmethod
    def triangles(mesh: "om.MFnMesh", uv_set: str) -> UvTriangles:
        """*mesh*'s triangles in *uv_set*.

        Cut as Maya draws them, by corner and not by vertex, so a seam keeps each side's UVs. A fan
        from a face's first corner would reach outside a concave one, onto its neighbors."""
        counts, uv_ids = (np.asarray(row, dtype=np.int64) for row in mesh.getAssignedUVs(uv_set))
        vertex_counts, vertex_ids = (np.asarray(row, dtype=np.int64) for row in mesh.getVertices())
        cuts, corners = (np.asarray(row, dtype=np.int64) for row in mesh.getTriangleOffsets())
        corners, faces = corners.reshape(-1, 3), np.repeat(np.arange(len(cuts)), cuts)
        # The list of assigned UVs skips a face that has none, the list of vertices does not: each
        # corner is moved from its face's start in the one to its start in the other.
        shift = (np.cumsum(counts) - counts) - (np.cumsum(vertex_counts) - vertex_counts)
        mapped = counts[faces] > 0
        laid = np.full(corners.shape, -1, dtype=np.int64)
        laid[mapped] = uv_ids[corners[mapped] + shift[faces[mapped], None]]
        return UvTriangles(laid, vertex_ids[corners], faces)

    @staticmethod
    def uvs(mesh: "om.MFnMesh", uv_set: str) -> np.ndarray:
        """The set's UVs, ``(n, 2)``."""
        return np.stack([np.asarray(row, dtype=float) for row in mesh.getUVs(uv_set)], axis=1)

    @staticmethod
    def points(mesh: "om.MFnMesh") -> np.ndarray:
        """The vertices in the world, ``(n, 3)``."""
        return np.array(mesh.getPoints(om.MSpace.kWorld), dtype=float).reshape(-1, 4)[:, :3]

    @classmethod
    def check(cls, nodes: Iterable, uv_set: Optional[str] = None) -> Optional["ptk.UvCheck"]:
        """The layouts of the meshes *nodes* as one ``ptk.UvCheck``, where they stand in the world, its
        faces numbered on from one to the next. *uv_set* is each one's current set when omitted.
        ``None`` where none of them has it; the faces of one that has not are there with no UVs."""
        uvs, points, faces, vertices, count, found = [], [], [], [], 0, False
        for node in nodes:
            mesh = cls.mesh(node)
            if mesh is None or not mesh.numPolygons:
                continue
            name = uv_set or mesh.currentUVSetName()
            has = name in mesh.getUVSetNames()
            rows = cls.triangles(mesh, name if has else mesh.currentUVSetName())
            laid = np.full((len(rows.faces), 3, 2), np.nan)
            if has:
                found = True
                laid[rows.mapped] = cls.uvs(mesh, name)[rows.uv_ids[rows.mapped]]
            uvs.append(laid)
            points.append(cls.points(mesh)[rows.vertex_ids])
            vertices.append(rows.vertex_ids)
            faces.append(rows.faces + count)
            count += mesh.numPolygons
        return ptk.UvCheck(*(np.concatenate(rows) for rows in (uvs, points, faces, vertices))) if found else None
