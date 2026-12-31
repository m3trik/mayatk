# !/usr/bin/python
# coding=utf-8
"""``Components.get_surface_check`` / ``compare_surface``: Maya hands ``ptk.SurfaceCheck`` what it draws, and
the tools that claim to keep a look keep it. What the check itself says is pythontk's to prove
(``pythontk/tests/test_surface_check.py``). Blender's half: ``blendertk/tests/test_surface_check.py``."""

import math
import os
import unittest

import maya.api.OpenMaya as om
import maya.cmds as cmds
import numpy as np
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk.core_utils.components import Components
from mayatk.edit_utils._edit_utils import EditUtils
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.testing.trial_host import MayaTrialHost
from mayatk.xform_utils._xform_utils import XformUtils


def api(node):
    return om.MFnMesh(om.MSelectionList().add(node).getDagPath(0).extendToShape())


def part(name="part", scale=(1, 1, 1)):
    """Two shells as one mesh, moved, turned and scaled: a beveled box and a tube, hard by angle, a few
    normals of its own, a color that runs over it (RGB) and one a face, some see-through (RGBA)."""
    box = cmds.polyCube(w=10, h=4, d=6, sx=2, sy=2, sz=2, ch=False)[0]
    cmds.polyBevel3(box, fraction=0.3, segments=1, offsetAsFraction=True, ch=False)
    tube = cmds.polyCylinder(r=1.5, h=5, sx=12, sy=2, sz=1, ch=False)[0]
    cmds.move(0, 4.5, 0, tube)
    node = cmds.polyUnite(box, tube, ch=False, name=name)[0]
    cmds.polySoftEdge(node, angle=30, ch=False)
    cmds.move(3, 1, 2, node)
    cmds.rotate(20, 35, 10, node)
    cmds.scale(*scale, node)
    cmds.polyNormalPerVertex(f"{node}.vtx[4:6]", xyz=(0.2, 0.9, 0.3))
    mesh = api(node)
    count, heights = mesh.numVertices, [point.y for point in mesh.getPoints()]
    low, high = min(heights), max(heights)
    colored(node, "ao", [((y - low) / (high - low),) * 3 + (1,) for y in heights], range(count), om.MFnMesh.kRGB, False)
    zones = [((0.1, 0.8, 0.3, 0.5), (0.9, 0.2, 0.1, 1))[face % 2] for face in range(mesh.numPolygons)]
    colored(node, "mask", zones, range(mesh.numPolygons))
    return cmds.ls(node, long=True)[0]


def colored(node, name, colors, of, held=om.MFnMesh.kRGBA, by_face=True):
    """*colors* in the set *name*, made where there is none, of the faces or vertices *of*."""
    mesh = api(node)
    if name not in mesh.getColorSetNames():
        mesh.createColorSet(name, False, rep=held)
    mesh.setCurrentColorSetName(name)
    write = mesh.setFaceColors if by_face else mesh.setVertexColors
    write(om.MColorArray([tuple(map(float, color)) for color in colors]), list(of))
    mesh.updateSurface()


def codes(report):
    return [(issue.code[8:], issue.location) for issue in report.issues]


class SurfaceCase(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self.part = part()
        self.before = Components.get_surface_check(self.part)

    def said(self, limits=None, nodes=None):
        return Components.compare_surface(nodes or self.part, self.before, limits)

    def assertKept(self, report, matched=("number",)):
        self.assertEqual([], codes(report), str(report))
        self.assertIn(report.matched, matched)


class TestWhatKeepsALook(SurfaceCase):
    def test_a_freeze(self):
        for scale in ((1, 1, 1), (-1, 1, 1), (2, 0.5, 1), (-2, 0.5, 1)):
            node = part("turned", scale)
            before = Components.get_surface_check(node)
            XformUtils.freeze_transforms(node)
            report = Components.compare_surface(node, before)
            self.assertKept(report)
            self.assertLess(report.strays[0].worst, 0.05)

    def test_the_parts_apart_and_together_again(self):
        parts = EditUtils.separate_objects([self.part])
        self.assertEqual(2, len(parts))
        self.assertKept(self.said(nodes=parts[::-1]), ["place"])
        self.assertKept(self.said(nodes=EditUtils.combine_objects(parts)), ["number", "place"])

    def test_a_copy_an_undo_and_a_file(self):
        self.assertKept(self.said(nodes=cmds.duplicate(self.part)))
        cmds.undoInfo(state=True, infinity=True)
        cmds.polySoftEdge(self.part, angle=180, ch=False)
        self.assertFalse(self.said().ok)
        cmds.undo()
        self.assertKept(self.said())

    def test_a_trip_through_fbx_but_for_the_marks_it_rewrites(self):
        folder = ptk.TempArtifacts("surface_check", policy="session").dir_path()
        path = FbxUtils.export(os.path.join(folder, "surface.fbx"), [self.part], reset=True)
        FbxUtils.import_scene(path, namespace="back")
        back = cmds.ls("back:*", type="mesh", noIntermediate=True, long=True)
        report = self.said(ptk.SurfaceLimits(lines=None, materials=None), back)
        self.assertKept(report)
        self.assertLess(report.strays[0].worst, 0.05)

    def test_faces_cut_where_every_normal_is_held(self):
        cmds.polyNormalPerVertex(self.part, freezeNormal=True)
        before = Components.get_surface_check(self.part)
        cmds.polyTriangulate(self.part, ch=False)
        report = Components.compare_surface(self.part, before, ptk.SurfaceLimits(lines=None))
        self.assertKept(report, ["place"])
        self.assertTrue(report.same)


class TestWhatLosesIt(SurfaceCase):
    def told(self, edit):
        cmds.undoInfo(state=True, infinity=True)
        edit()
        return self.said()

    def test_normals_and_marks(self):
        hard = Components.get_surface_check(self.part).reading.lines["hard"]
        mesh = api(self.part)
        edge = next(e for e in range(mesh.numEdges) if not mesh.isEdgeSmooth(e))
        report = self.told(lambda: cmds.polySoftEdge(f"{self.part}.e[{edge}]", angle=180, ch=False))
        self.assertEqual([("normals", None), ("lines", "hard")], codes(report))
        self.assertEqual([tuple(sorted(mesh.getEdgeVertices(edge)))], report.lines[0].lost)
        report = self.told(lambda: cmds.polySoftEdge(self.part, angle=180, ch=False))
        self.assertEqual(len(hard), len(report.lines[0].lost))

    def test_normals_unlocked_and_turned_over(self):
        report = self.told(lambda: cmds.polyNormalPerVertex(self.part, unFreezeNormal=True))
        self.assertEqual([("normals", None)], codes(report))
        report = self.told(lambda: cmds.polyNormal(self.part, normalMode=0, ch=False))
        self.assertIn(("normals", None), codes(report))
        self.assertAlmostEqual(180, report.strays[0].worst, places=1)

    def test_a_corner_that_leans_two_degrees(self):
        mesh = api(self.part)
        corner = (9, mesh.getPolygonVertices(9)[1])
        normal = np.array(mesh.getFaceVertexNormal(*corner))
        side = np.cross(normal, (0.3, 0.5, 0.8))
        lean = normal + math.tan(math.radians(2)) * side / np.linalg.norm(side)
        report = self.told(lambda: cmds.polyNormalPerVertex(f"{self.part}.vtxFace[{corner[1]}][9]", xyz=lean.tolist()))
        self.assertIn(("normals", None), codes(report))  # and Maya hardens the edges beside it
        self.assertAlmostEqual(2, report.strays[0].worst, places=1)
        self.assertIn(9, report.strays[0].faces)

    def test_colors(self):
        """One face a little off; and a corner with no color is not a black one."""
        report = self.told(lambda: colored(self.part, "mask", [(0.9, 0.22, 0.1, 1)], [7]))
        self.assertEqual([("values", "mask")], codes(report))
        mask = next(stray for stray in report.strays if stray.name == "mask")
        self.assertEqual(([7], 0.02), (mask.faces, round(mask.worst, 4)))
        colored(self.part, "some", [(0, 0, 0, 1)] * 3, range(3))
        before = Components.get_surface_check(self.part)
        colored(self.part, "some", [(0, 0, 0, 1)], [5])
        report = Components.compare_surface(self.part, before)
        self.assertEqual([("values", "some")], codes(report))
        self.assertEqual([5], next(s for s in report.strays if s.name == "some").faces)

    def test_a_set_gone_and_one_named_otherwise(self):
        cmds.polyColorSet(self.part, delete=True, colorSet="ao")
        self.assertEqual([("missing", "ao")], codes(self.said()))
        cmds.polyColorSet(self.part, rename=True, colorSet="mask", newColorSet="Color")
        report = self.said()
        self.assertEqual([("missing", "ao"), ("missing", "mask")], codes(report))
        self.assertEqual(["Color"], report.added)

    def test_faces_cut_anew_shade_otherwise(self):
        """Maya weighs a computed normal by the faces round it: a true change, and the only one."""
        hill = cmds.polyPlane(w=4, h=4, sx=4, sy=4, ch=False)[0]
        for vertex in range(25):
            cmds.move(0, (vertex * vertex % 7) / 4, 0, f"{hill}.vtx[{vertex}]", relative=True)
        cmds.polySoftEdge(hill, angle=180, ch=False)
        colored(hill, "ao", [(vertex / 25,) * 3 + (1,) for vertex in range(25)], range(25), by_face=False)
        before = Components.get_surface_check(hill)
        EditUtils.triangulate([hill])
        report = Components.compare_surface(hill, before)
        self.assertEqual([("normals", None)], codes(report), report)
        self.assertTrue(report.same)
        self.assertTrue(Components.compare_surface(hill, before, ptk.SurfaceLimits(normals=60)).ok)


class TestTheReading(SurfaceCase):
    def test_a_set_of_alpha_alone(self):
        """Maya holds any number at all for its color, another each time it is asked."""
        colored(self.part, "clear", [(0, 0, 0, 0.4)] * 4, range(4), om.MFnMesh.kAlpha)
        before = Components.get_surface_check(self.part)
        cmds.polyExtrudeFacet(cmds.polySphere(ch=False)[0], ltz=1)
        self.assertKept(Components.compare_surface(self.part, before))
        colored(self.part, "clear", [(0, 0, 0, 0.7)], [2])
        report = Components.compare_surface(self.part, before)
        self.assertEqual([("values", "clear")], codes(report))
        self.assertAlmostEqual(0.3, next(s for s in report.strays if s.name == "clear").worst, places=5)

    def test_it_is_read_as_it_is_drawn(self):
        """A mesh with Opposite on, and one under a mirroring transform, are drawn turned over and facing
        out; the triangles are those ``get_world_triangles`` gives."""
        for node in (self.part, part("mirrored", (-1, 1, 1))):
            for opposite in (False, True):
                cmds.setAttr(f"{node}.opposite", opposite)
                reading = Components.get_surface_check(node).reading
                points, triangles, faces = Components.get_world_triangles(node)
                np.testing.assert_array_equal(triangles, reading.vertices)
                np.testing.assert_array_equal(faces, reading.of_face)
                np.testing.assert_allclose(points[triangles], reading.points, atol=1e-5)
                ways = ptk.SurfacePins.looks(reading.points)
                agree = np.einsum("nk,nk->n", ways, reading.normals.mean(axis=1)) > 0
                self.assertGreater(agree.mean(), 0.9, (node, opposite))

    def test_several_are_read_as_one_and_an_instance_each_where_it_stands(self):
        other = part("other")
        cmds.move(30, 0, 0, other)
        cmds.move(-30, 0, 0, cmds.instance(other)[0])
        group = cmds.group(empty=True)
        every = [self.part, *cmds.ls("other*", transforms=True)]
        one, all_of = (Components.get_surface_check(nodes).reading for nodes in (self.part, every))
        self.assertEqual(3 * len(one.points), len(all_of.points))
        self.assertEqual(3 * len(one.lines["hard"]), len(all_of.lines["hard"]))
        self.assertEqual(3 * (one.of_face.max() + 1), all_of.of_face.max() + 1)
        cmds.parent(self.part, group)
        self.assertKept(self.said(nodes=group))

    def test_a_shape_named_is_read_alone(self):
        shape = cmds.listRelatives(self.part, shapes=True, fullPath=True)[0]
        cmds.parent(cmds.polyCube(ch=False)[0], self.part)
        self.assertIn(("new", None), codes(self.said()))
        self.assertKept(self.said(nodes=shape))

    def test_two_under_one_transform(self):
        """Both are drawn, so both are read, and either is by its name.

        Bug: the first one stood for both, by either name. Fixed: 2026-12-23"""
        other = part("other")
        cmds.move(20, 0, 0, other, relative=True)
        apart = [Components.get_surface_check(node).reading for node in (self.part, other)]
        shapes = [cmds.listRelatives(node, shapes=True, fullPath=True)[0] for node in (self.part, other)]
        cmds.makeIdentity(other, apply=True)  # its shape stands in the other's place, where that one's goes
        second = cmds.parent(shapes[1], self.part, shape=True, relative=True)
        both = Components.get_surface_check(self.part).reading
        self.assertEqual(sum(len(reading.points) for reading in apart), len(both.points))
        points, triangles, _faces = Components.get_world_triangles(self.part)
        np.testing.assert_array_equal(triangles, both.vertices)
        at = points[triangles].mean(axis=1)
        named = np.array(Components.get_surface_distances(at, self.part, triangles=True)[1])
        self.assertGreater((named == np.arange(len(at))).mean(), 0.95)  # two may touch
        self.assertKept(self.said(nodes=shapes[0]))
        alone = Components.get_surface_check(second).reading
        np.testing.assert_allclose(both.points[len(apart[0].points):], alone.points)

    def test_it_changes_nothing(self):
        cmds.polyColorSet(self.part, currentColorSet=True, colorSet="ao")
        self.said()
        self.assertEqual(["ao"], cmds.polyColorSet(self.part, query=True, currentColorSet=True))

    def test_the_material_of_each_face_by_its_name(self):
        """Not by its shading group, but where that has no material; and each instance's own."""
        self.assertEqual(1, len(set(self.before.reading.materials) - {""}))  # Maya's own first one
        half = f"{self.part}.f[0:9]"

        def shader(name, group):
            node = cmds.shadingNode("lambert", asShader=True, name=name)
            engine = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=group)
            cmds.connectAttr(f"{node}.outColor", f"{engine}.surfaceShader")
            return node, engine

        (tile, one), (wood, two) = shader("tile", "oneSG"), shader("wood", "twoSG")
        cmds.sets(self.part, forceElement=one)
        cmds.sets(half, forceElement=two)
        before = Components.get_surface_check(self.part)
        worn = dict(zip(before.reading.of_face.tolist(), before.reading.materials))
        self.assertEqual({wood}, {worn[face] for face in range(10)})
        self.assertEqual({tile}, {worn[face] for face in range(10, len(worn))})
        self.assertEqual([("materials", None)], codes(self.said()))
        cmds.sets(half, forceElement=one)
        report = Components.compare_surface(self.part, before)
        self.assertEqual([("materials", None)], codes(report))
        self.assertIn("10 faces", str(report))
        self.assertIn("tile, where the original has wood", str(report))
        cmds.sets(half, forceElement=two)
        cmds.rename(two, "otherSG")
        self.assertKept(Components.compare_surface(self.part, before))
        twin = cmds.instance(self.part)[0]
        cmds.sets(twin, forceElement=one)
        for node, wanted in ((self.part, {tile, wood}), (twin, {tile})):
            self.assertEqual(wanted, set(Components.get_surface_check(node).reading.materials))
        bare = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="bareSG")
        cmds.sets(self.part, forceElement=bare)
        self.assertEqual({bare}, set(Components.get_surface_check(self.part).reading.materials))

    def test_a_soft_normal_that_is_rounding_is_no_fault_and_a_locked_one_is(self):
        """At two vertices in one place, which an edge joins, Maya weighs it by an angle that is none."""
        for locked in (False, True):
            box = cmds.polyCube(w=2, h=2, d=2, ch=False)[0]
            cmds.polySoftEdge(box, angle=180, ch=False)
            x, y, z = cmds.pointPosition(f"{box}.vtx[1]", local=True)
            cmds.xform(f"{box}.vtx[0]", objectSpace=True, translation=(x - 1e-7, y, z))
            if locked:
                cmds.polyNormalPerVertex(f"{box}.vtx[0]", xyz=(0.3, 0.4, 0.86))
            cmds.xform(box, rotation=(40, 17, 63), translation=(3.3, 4.1, 5.7), scale=(1.7, 1.7, 1.7))
            before = Components.get_surface_check(box)
            self.assertEqual({0} if locked else set(), set(before.reading.vertices[before.reading.locked].tolist()))
            cmds.makeIdentity(box, apply=True, translate=True, rotate=True, scale=True)
            self.assertKept(Components.compare_surface(box, before))
            if locked:
                cmds.polyNormalPerVertex(f"{box}.vtx[0]", xyz=(0.6, 0.4, 0.86))
                self.assertEqual([("normals", None)], codes(Components.compare_surface(box, before)))

    def test_what_has_no_surface(self):
        empty = cmds.createNode("mesh")
        self.assertIsNone(Components.get_surface_check(empty))
        self.assertIsNone(Components.get_surface_check(cmds.spaceLocator()[0]))
        for original in (empty, None):
            with self.assertRaises(ValueError):
                Components.compare_surface(self.part, original)
        self.assertEqual([("unmatched", None)], codes(self.said(nodes=[empty])))


class TestWhatATrialIsTold(MayaTkTestCase):
    """``mayatk.Trial(..., keeps=["surface"])``."""

    def setUp(self):
        super().setUp()
        self.part = part()
        cmds.move(99, 0, 0, cmds.polyCube(name="bystander", ch=False)[0])
        self.said = MayaTrialHost.CHECKS["surface"]([self.part])

    def test_what_keeps_it_says_nothing(self):
        cmds.rename(self.part, "other")
        cmds.move(0, 3, 0, "other", relative=True)
        self.assertEqual([], self.said())

    def test_what_loses_it_says_what_and_the_limits_are_the_callers(self):
        loose = MayaTrialHost.CHECKS["surface"]([self.part], ptk.SurfaceLimits(normals=None, lines=100))
        cmds.polySoftEdge(self.part, angle=180, ch=False)
        said = self.said()
        self.assertEqual(2, len(said))
        self.assertIn("shaded otherwise", said[0].message)
        self.assertEqual(("surface.lines", "hard"), (said[1].code, said[1].location))
        self.assertEqual([], loose())

    def test_faces_that_are_others_now(self):
        """Apart, then with more made beside them; and several given made one."""
        parts = EditUtils.separate_objects([self.part])
        cmds.polySphere(ch=False)
        self.assertEqual([], self.said())
        said = MayaTrialHost.CHECKS["surface"](parts)
        whole = EditUtils.combine_objects(parts)
        self.assertEqual([], said())
        cmds.delete(whole)
        self.assertEqual(["surface.unmatched"], [issue.code for issue in said()])

    def test_what_another_holds_of_it_now(self):
        """Half of its faces are a new object's: what it still has is as it was, and what they carry is asked."""
        other, count = cmds.duplicate(self.part)[0], cmds.polyEvaluate(self.part, face=True)
        box = len(cmds.polySelect(self.part, query=True, extendToShell=0))
        cmds.delete(f"{self.part}.f[{box}:{count - 1}]", f"{other}.f[0:{box - 1}]")
        self.assertEqual([], self.said())
        colored(other, "mask", [(0, 0, 0, 1)] * (count - box), range(count - box))
        self.assertEqual(["surface.values"], [issue.code for issue in self.said()])

    def test_what_is_no_mesh_has_no_look_to_lose(self):
        self.assertEqual([], MayaTrialHost.CHECKS["surface"]([cmds.spaceLocator()[0]])())
        self.assertEqual([], MayaTrialHost.CHECKS["surface"]([])())


if __name__ == "__main__":
    unittest.main()
