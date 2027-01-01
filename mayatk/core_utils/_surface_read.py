# !/usr/bin/python
# coding=utf-8
"""How this package reads what a mesh's surface carries: its normals, color sets and hard edges."""

from itertools import chain
from typing import Any, Dict, Iterable, Tuple

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk


class SurfaceRead:
    """Reads through the API, which leaves the mesh, and its current color set, as they are."""

    @staticmethod
    def rows(array: Any, wide: int) -> np.ndarray:
        """An array of Maya's points, normals or colors as numbers, a row each. ``numpy.array`` asks for
        each number in turn, and takes five to ten times as long."""
        return np.fromiter(chain.from_iterable(array), float, len(array) * wide).reshape(-1, wide)

    @classmethod
    def meshes(cls, shapes: Iterable[str]) -> "ptk.SurfaceReading":
        """The mesh *shapes*, each where its own path stands in the world, as one: a later one's vertices
        and faces are numbered on from the one before."""
        readings, vertices, faces = [], 0, 0
        for shape in shapes:
            path = om.MSelectionList().add(shape).getDagPath(0)
            try:
                mesh = om.MFnMesh(path)
            except (RuntimeError, ValueError):  # a placeholder mesh node: no geometry
                continue
            if mesh.numPolygons:
                reading = cls._own(mesh, cmds.getAttr(f"{shape}.opposite"), path.instanceNumber())
                reading = reading.placed(np.array(path.inclusiveMatrix()).reshape(4, 4).T)
                lines = {name: rows + vertices for name, rows in reading.lines.items()}
                numbered = reading._replace(
                    vertices=reading.vertices + vertices, of_face=reading.of_face + faces, lines=lines
                )
                readings.append(numbered)
            vertices += mesh.numVertices
            faces += mesh.numPolygons
        return ptk.SurfaceReading.joined(readings)

    @classmethod
    def _own(cls, mesh: "om.MFnMesh", opposite: bool, instance: int) -> "ptk.SurfaceReading":
        """*mesh* in its own space, cut to triangles as Maya draws it, by corner; *instance* says which of
        those that share it wears the materials."""
        held, normals = cls.corners(mesh, opposite)
        corners, counts = held.triangles, np.array(mesh.getTriangleOffsets()[0], dtype=np.int64)
        vertices = held.vertices[corners]
        smooth = mesh.isEdgeSmooth
        hard = [mesh.getEdgeVertices(edge) for edge in range(mesh.numEdges) if not smooth(edge)]
        locked = np.fromiter(map(mesh.isNormalLocked, range(mesh.numNormals)), bool, mesh.numNormals)
        of_face = np.repeat(np.arange(len(counts)), counts)
        return ptk.SurfaceReading(
            points=held.points[vertices],
            vertices=vertices,
            of_face=of_face,
            normals=normals[corners],
            values={name: value[corners] for name, value in cls.colors(mesh).items()},
            lines={"hard": np.array(hard, dtype=np.int64).reshape(-1, 2)},
            materials=cls._materials(mesh, instance)[of_face],
            locked=locked[np.array(mesh.getNormalIds()[1], dtype=np.int64)][corners],
        )

    @staticmethod
    def _materials(mesh: "om.MFnMesh", instance: int) -> np.ndarray:
        """The name of the material each face wears, empty for none; a shading group without one gives its
        own. A tool can leave a mesh whose groups are half gone: it wears nothing."""
        try:
            groups, worn = mesh.getConnectedShaders(instance)
        except RuntimeError:
            return np.full(mesh.numPolygons, "")
        names = [""]
        for group in map(om.MFnDependencyNode, groups):
            material = group.findPlug("surfaceShader", False).source()
            names.append(group.name() if material.isNull else om.MFnDependencyNode(material.node()).name())
        return np.array(names)[np.array(worn, dtype=np.int64) + 1]

    @classmethod
    def corners(cls, mesh: "om.MFnMesh", opposite: bool) -> Tuple["ptk.MeshCorners", np.ndarray]:
        """*mesh* in its own space by the corners of its faces, and the normal at each, facing as they are
        drawn: with the mesh's Opposite on (a mirrored mesh, frozen), the other way than they are stored."""
        counts, vertices = (np.array(row, dtype=np.int64) for row in mesh.getVertices())
        triangles = np.array(mesh.getTriangleOffsets()[1], dtype=np.int64).reshape(-1, 3)
        points = cls.rows(mesh.getPoints(om.MSpace.kObject), 4)[:, :3]
        normals = cls.rows(mesh.getNormals(), 3)[np.array(mesh.getNormalIds()[1], dtype=np.int64)]
        held = ptk.MeshCorners(points, counts, vertices, triangles[:, :: -1 if opposite else 1])
        return held, -normals if opposite else normals

    @classmethod
    def colors(cls, mesh: "om.MFnMesh") -> Dict[str, np.ndarray]:
        """Each color set by corner, three or four numbers as it holds: ``nan`` at a corner it gives no
        color. One of alpha alone is white: what Maya answers for its color is any number at all."""
        sets = {}
        for name in filter(None, mesh.getColorSetNames()):
            held, colors = mesh.getColorRepresentation(name), cls.rows(mesh.getFaceVertexColors(name), 4)
            colors[(colors == -1).all(axis=1)] = np.nan
            if held == om.MFnMesh.kAlpha:
                colors[~np.isnan(colors[:, 3]), :3] = 1
            sets[name] = colors[:, :3] if held == om.MFnMesh.kRGB else colors
        return sets
