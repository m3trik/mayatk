# !/usr/bin/python
# coding=utf-8
"""``EditUtils.straighten_topology`` on live meshes. The geometry itself is pythontk's
(``test_quad_flow``): here, what Maya adds -- history, transforms, selections, undo, normals."""

import math
import unittest

import maya.api.OpenMaya as om
import maya.cmds as cmds
import numpy as np

from base_test import MayaTkTestCase
from mayatk.edit_utils._edit_utils import EditUtils

SIDES = 12


def cmds_faces(node, vertex):
    """The ids of the faces at a vertex."""
    faces = cmds.ls(
        cmds.polyListComponentConversion(f"{node}.vtx[{vertex}]", toFace=True),
        flatten=True,
    )
    return [int(f.split("[")[-1][:-1]) for f in faces]


class TestStraightenTopology(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        #: A capped cylinder up Y with live history, its upper loops twisted 20 degrees each.
        self.pipe, self.maker = cmds.polyCylinder(
            name="st_pipe",
            radius=1,
            height=6,
            subdivisionsX=SIDES,
            subdivisionsY=6,
            subdivisionsCaps=0,
        )
        for loop in range(3, 7):
            self.turn_loop(self.pipe, loop, 20 * (loop - 2))

    @staticmethod
    def turn_loop(pipe, loop, degrees):
        cmds.rotate(
            0,
            degrees,
            0,
            f"{pipe}.vtx[{loop * SIDES}:{loop * SIDES + SIDES - 1}]",
            relative=True,
            objectSpace=True,
            pivot=(0, 0, 0),
        )

    @staticmethod
    def fn(node):
        sel = om.MSelectionList()
        sel.add(node)
        return om.MFnMesh(sel.getDagPath(0))

    def points(self, node, space=om.MSpace.kObject):
        return np.array(self.fn(node).getPoints(space))[:, :3]

    def twist(self, node):
        """How far the last loop stands round from the first, in degrees."""
        x = self.points(node)[: 7 * SIDES].reshape(7, SIDES, 3)
        angles = np.degrees(np.arctan2(x[:, 0, 2], x[:, 0, 0]))
        return float(abs((angles[-1] - angles[0] + 180) % 360 - 180))

    def test_a_twisted_pipe_with_history_runs_straight_in_one_undo_step(self):
        before = self.points(self.pipe)
        self.assertAlmostEqual(self.twist(self.pipe), 80, places=3)
        uvs, faces = (
            cmds.polyEvaluate(self.pipe, uvcoord=True),
            cmds.polyEvaluate(self.pipe, face=True),
        )
        cmds.select(self.pipe)
        results = EditUtils.straighten_topology()
        (result,) = results.values()
        self.assertEqual((result.tubes, result.panels, result.left), (1, 0, []))
        self.assertAlmostEqual(result.twist, 80, places=3)
        self.assertLess(self.twist(self.pipe), 1e-3)
        self.assertEqual(
            (
                cmds.polyEvaluate(self.pipe, uvcoord=True),
                cmds.polyEvaluate(self.pipe, face=True),
            ),
            (uvs, faces),
        )
        after = self.points(self.pipe)
        cmds.undo()
        np.testing.assert_allclose(self.points(self.pipe), before, atol=1e-5)
        cmds.redo()
        np.testing.assert_allclose(self.points(self.pipe), after, atol=1e-5)

    def test_it_survives_its_history_running_again(self):
        EditUtils.straighten_topology(self.pipe)
        after = self.points(self.pipe)
        self.assertTrue(cmds.objExists(self.maker))
        cmds.setAttr(f"{self.maker}.radius", 2)
        cmds.setAttr(f"{self.maker}.radius", 1)
        np.testing.assert_allclose(self.points(self.pipe), after, atol=1e-5)

    def test_a_moved_turned_and_scaled_pipe_is_read_as_it_stands(self):
        plain = cmds.duplicate(self.pipe)[0]
        EditUtils.straighten_topology(plain)
        group = cmds.group(self.pipe)
        cmds.xform(group, translation=(5, 6, 7), rotation=(30, 40, 50))
        cmds.xform(self.pipe, scale=(2, 2, 2), rotation=(0, 0, 90))
        EditUtils.straighten_topology(self.pipe)
        np.testing.assert_allclose(
            self.points(self.pipe), self.points(plain), atol=1e-4
        )

    def test_the_options_reach_the_model(self):
        for turn, still in (("auto", 1), ("both", 0), ("neither", 2)):
            pipe = cmds.duplicate(self.pipe)[0]
            before = self.points(pipe)
            EditUtils.straighten_topology(pipe, turn=turn)
            moved = np.abs(self.points(pipe) - before).max(1) > 1e-4
            ends = [moved[:SIDES].any(), moved[6 * SIDES : 7 * SIDES].any()]
            self.assertEqual(ends.count(False), still, turn)
        cmds.move(0, 0.6, 0, f"{self.pipe}.vtx[{SIDES}:{2 * SIDES - 1}]", relative=True)
        cmds.scale(
            1,
            1,
            0.95,
            f"{self.pipe}.vtx[{SIDES}:{2 * SIDES - 1}]",
            relative=True,
            pivot=(0, 0, 0),
        )
        EditUtils.straighten_topology(self.pipe, circularize=0.1, spacing=1)
        x = self.points(self.pipe)[: 7 * SIDES].reshape(7, SIDES, 3)
        self.assertLess(
            np.ptp(np.linalg.norm(x[:, :, [0, 2]], axis=2), axis=1).max(), 1e-3
        )
        np.testing.assert_allclose(np.diff(x[:, 0, 1]), 1, atol=1e-2)
        with self.assertRaises(ValueError):
            EditUtils.straighten_topology(self.pipe, turn="left")

    def test_selected_vertices_and_edges_alone_move(self):
        free = f"{self.pipe}.vtx[{4 * SIDES}:{5 * SIDES - 1}]"
        edges = cmds.polyListComponentConversion(free, toEdge=True, internal=True)
        for picked in (free, edges):
            pipe = self.points(self.pipe)
            cmds.select(picked)
            self.turn_loop(self.pipe, 4, 15)
            before = self.points(self.pipe)
            (result,) = EditUtils.straighten_topology().values()
            self.assertEqual({v // SIDES for v in result.moved}, {4})
            moved = np.flatnonzero(
                np.abs(self.points(self.pipe) - before).max(1) > 1e-4
            )
            self.assertEqual({int(v) // SIDES for v in moved}, {4})
            np.testing.assert_allclose(self.points(self.pipe), pipe, atol=1e-4)

    def test_selected_faces_hold_their_border(self):
        cmds.select(f"{self.pipe}.f[{2 * SIDES}:{5 * SIDES - 1}]")
        for loop in (3, 4, 6):  # the last beyond the faces picked
            self.turn_loop(self.pipe, loop, 15)
        (result,) = EditUtils.straighten_topology().values()
        self.assertEqual({v // SIDES for v in result.moved}, {3, 4})

    def test_faces_by_their_long_path_hold_their_border_too(self):
        for loop in (3, 4, 6):
            self.turn_loop(self.pipe, loop, 15)
        (path,) = cmds.ls(self.pipe, long=True)
        (result,) = EditUtils.straighten_topology([f"{path}.f[{2 * SIDES}:{5 * SIDES - 1}]"]).values()
        self.assertEqual({v // SIDES for v in result.moved}, {3, 4})

    def test_a_locked_normal_turns_with_its_face_and_hard_edges_stay(self):
        cmds.delete(self.pipe, constructionHistory=True)
        cmds.polySoftEdge(self.pipe, angle=80, constructionHistory=False)
        cmds.polyNormalPerVertex(f"{self.pipe}.vtx[*]", freezeNormal=True)
        cmds.delete(self.pipe, constructionHistory=True)
        fn = self.fn(self.pipe)
        hard = [not fn.isEdgeSmooth(e) for e in range(fn.numEdges)]
        self.assertTrue(any(hard) and not all(hard))
        wall = SIDES * 5 + 2  # a face of the last band, which turns about 80 degrees

        def lean():
            """The angle between a wall face's locked normals and the face itself."""
            fn = self.fn(self.pipe)
            off = fn.getPolygonNormal(wall)
            return [
                math.degrees(off.angle(om.MVector(fn.getFaceVertexNormal(wall, v))))
                for v in fn.getPolygonVertices(wall)
            ]

        before = self.points(self.pipe)
        EditUtils.straighten_topology(self.pipe, turn="auto")
        moved = np.abs(self.points(self.pipe) - before).max(1)
        self.assertGreater(
            moved[6 * SIDES : 7 * SIDES].max() + moved[:SIDES].max(), 0.5
        )
        self.assertLess(max(lean()), 30)
        fn = self.fn(self.pipe)
        self.assertEqual([not fn.isEdgeSmooth(e) for e in range(fn.numEdges)], hard)
        cmds.undo()
        np.testing.assert_allclose(self.points(self.pipe), before, atol=1e-5)

    def test_smooth_locked_normals_stay_smooth(self):
        """What a CAD import brings: every normal locked, one to a vertex. A round pipe's all point
        straight out, and still do once its loops have turned by different amounts."""
        cmds.polySoftEdge(self.pipe, angle=180, constructionHistory=False)
        wall = list(range(7 * SIDES))
        out = self.points(self.pipe)[wall] * (1, 0, 1)
        for v, normal in zip(wall, out / np.linalg.norm(out, axis=1)[:, None]):
            cmds.polyNormalPerVertex(f"{self.pipe}.vtx[{v}]", xyz=normal.tolist())
        cmds.delete(self.pipe, constructionHistory=True)
        EditUtils.straighten_topology(self.pipe)
        self.assertLess(self.twist(self.pipe), 1e-3)
        fn, now = self.fn(self.pipe), self.points(self.pipe)
        for v in wall:
            at = np.array(
                [fn.getFaceVertexNormal(f, v) for f in cmds_faces(self.pipe, v)]
            )
            np.testing.assert_allclose(at, np.broadcast_to(at[0], at.shape), atol=1e-4)
            self.assertGreater(
                at[0] @ (now[v] * (1, 0, 1)), math.cos(math.radians(4)), v
            )

    def test_a_locked_normal_of_a_cap_that_starts_on_a_straight_side(self):
        """Three vertices of the cap in line, the first among them: no corner to read it by."""
        sides, turns = 12, (0, 0, 0, 25, 50)
        t = np.linspace(-1, 1, 4)[:-1]
        one = np.ones(3)
        box = np.vstack(
            [np.stack(q, -1) for q in ((t, -one), (one, t), (-t, one), (-one, -t))]
        )
        rows = []
        for y, turn in enumerate(turns):
            c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
            rows += [(c * a - s * b, float(y), s * a + c * b) for a, b in box]
        faces = [
            [
                i * sides + j,
                (i + 1) * sides + j,
                (i + 1) * sides + (j + 1) % sides,
                i * sides + (j + 1) % sides,
            ]
            for i in range(4)
            for j in range(sides)
        ]
        faces.append([4 * sides + (1 - k) % sides for k in range(sides)])
        fn = om.MFnMesh()
        made = fn.create(
            [om.MPoint(*q) for q in rows],
            [len(f) for f in faces],
            [v for f in faces for v in f],
        )
        bar = cmds.ls(om.MFnDagNode(made).fullPathName(), long=True)[0]
        cmds.polySoftEdge(bar, angle=0, constructionHistory=False)
        cmds.polyNormalPerVertex(bar, freezeNormal=True)
        cap = len(faces) - 1
        self.assertAlmostEqual(
            self.fn(bar).getFaceVertexNormal(cap, 4 * sides).y, 1, places=4
        )
        (result,) = EditUtils.straighten_topology(bar).values()
        self.assertTrue(set(faces[cap]) <= set(result.moved))
        for v in faces[cap]:
            np.testing.assert_allclose(
                self.fn(bar).getFaceVertexNormal(cap, v), (0, 1, 0), atol=1e-3
            )

    def test_instances_of_one_mesh_are_worked_on_once(self):
        cmds.delete(self.pipe, constructionHistory=True)
        copies = [cmds.instance(self.pipe)[0] for _ in range(2)]
        single = cmds.duplicate(self.pipe)[0]
        EditUtils.straighten_topology(single, spacing=0.5)
        results = EditUtils.straighten_topology([self.pipe, *copies], spacing=0.5)
        np.testing.assert_allclose(
            self.points(self.pipe), self.points(single), atol=1e-5
        )
        self.assertEqual(len(results), 3)
        self.assertEqual(len({id(r) for r in results.values()}), 1)

    def test_a_waved_plane_is_a_panel(self):
        plane = cmds.polyPlane(
            name="st_plane", width=8, height=6, subdivisionsX=8, subdivisionsY=6
        )[0]
        flat = self.points(plane)
        rng = np.random.default_rng(2)
        for i in range(len(flat)):
            if abs(flat[i, 0]) < 3.9 and abs(flat[i, 2]) < 2.9:
                x, z = rng.uniform(-0.25, 0.25, 2)
                cmds.move(x, 0, z, f"{plane}.vtx[{i}]", relative=True)
        (result,) = EditUtils.straighten_topology(plane).values()
        self.assertEqual((result.tubes, result.panels), (0, 1))
        np.testing.assert_allclose(self.points(plane), flat, atol=0.02)

    def test_a_triangulated_pipe_lines_up_loop_to_loop(self):
        # Which edge of a leaning quad was the cut is lost: the straighter one runs lengthwise, so
        # a vertex may line up with its neighbor's neighbor.
        cmds.polyTriangulate(self.pipe)
        (result,) = EditUtils.straighten_topology(self.pipe).values()
        self.assertEqual((result.tubes, result.left), (1, []))
        x = self.points(self.pipe)[: 7 * SIDES].reshape(7, SIDES, 3)
        angles = np.degrees(np.arctan2(x[:, :, 2], x[:, :, 0]))
        off = (angles - angles[0, 0] + 180 / SIDES) % (360 / SIDES) - 180 / SIDES
        self.assertLess(np.abs(off).max(), 1e-3)

    def test_a_ball_with_poles_runs_straight_and_stays_a_ball(self):
        ball = cmds.polyCube(
            name="st_ball", subdivisionsX=8, subdivisionsY=8, subdivisionsZ=8
        )[0]
        fn, rng = self.fn(ball), np.random.default_rng(4)
        x = self.points(ball)
        x = x / np.linalg.norm(x, axis=1)[:, None] + rng.uniform(-0.04, 0.04, x.shape)
        fn.setPoints([om.MPoint(*p) for p in x / np.linalg.norm(x, axis=1)[:, None]])
        edges = range(fn.numEdges)

        def total():
            p = self.points(ball)
            return sum(
                np.linalg.norm(p[a] - p[b]) for a, b in map(fn.getEdgeVertices, edges)
            )

        before = total()
        (result,) = EditUtils.straighten_topology(ball).values()
        self.assertGreater(result.crossings, 300)
        self.assertLess(total(), 0.99 * before)
        self.assertGreater(np.linalg.norm(self.points(ball), axis=1).min(), 0.97)

    def test_a_skinned_pipe_is_straightened_under_its_skin(self):
        def skinned(first):
            """The posed points of the pipe, straightened before (*first*) or after its skin."""
            pipe = cmds.duplicate(self.pipe)[0]
            cmds.delete(pipe, constructionHistory=True)
            if first:
                EditUtils.straighten_topology([pipe])
            cmds.select(clear=True)
            joints = [cmds.joint(position=(0, y, 0)) for y in (-3, 0, 3)]
            cmds.skinCluster(joints, pipe, toSelectedBones=True)
            return pipe, joints

        before, bones = skinned(first=True)
        cmds.setAttr(f"{bones[1]}.rotateZ", 60)
        for bent in (0, 30):  # as bound, and as an animator left it
            pipe, joints = skinned(first=False)
            cmds.setAttr(f"{joints[1]}.rotateZ", bent)
            stood = self.points(pipe)
            EditUtils.straighten_topology([pipe])
            cmds.setAttr(f"{joints[1]}.rotateZ", 60)
            np.testing.assert_allclose(
                self.points(pipe), self.points(before), atol=0.03
            )
            self.assertFalse(
                np.any(cmds.getAttr(f"{pipe}.vtx[*]")), "moved after its skin"
            )
            cmds.undo()
            cmds.undo()
            np.testing.assert_allclose(self.points(pipe), stood, atol=1e-5)

    def test_faces_made_after_a_skin_are_worked_on_as_they_stand(self):
        cmds.delete(self.pipe, constructionHistory=True)
        cmds.select(clear=True)
        joints = [cmds.joint(position=(0, y, 0)) for y in (-3, 3)]
        cmds.skinCluster(joints, self.pipe, toSelectedBones=True)
        cmds.polyExtrudeFacet(f"{self.pipe}.f[{6 * SIDES}]", localTranslateZ=0.2)
        self.assertTrue(EditUtils.straighten_topology([self.pipe])[self.pipe].moved)
        self.assertLess(self.twist(self.pipe), 0.5)

    def test_the_selection_is_kept(self):
        cmds.select(self.pipe)
        EditUtils.straighten_topology()
        self.assertEqual(cmds.ls(selection=True), [self.pipe])

    def test_nothing_to_act_on(self):
        cmds.select(clear=True)
        self.assertEqual(EditUtils.straighten_topology(), [])
        ball = cmds.polyPlatonicSolid(solidType=1)[0]  # an icosahedron: triangles alone
        with self.assertRaises(ValueError):
            EditUtils.straighten_topology(ball)


if __name__ == "__main__":
    unittest.main()
