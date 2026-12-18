# !/usr/bin/python
# coding=utf-8
"""Tests for ``mtk.LodUtils``: LOD groups in Maya, to the one convention.

A LOD group is a ``lodGroup`` ``<base>`` whose children ``<base>_LOD0..n`` are
its levels, LOD0 the most detailed (``ptk.LodChain``).
"""

import math
import os
import unittest
from unittest import mock

try:
    import maya.cmds as cmds
except ImportError as error:
    print(__file__, error)


import mayatk as mtk
import pythontk as ptk
from base_test import MayaTkTestCase


def _tris(node):
    return cmds.polyEvaluate(node, triangle=True)


class TestGenerate(MayaTkTestCase):
    def test_a_mesh_becomes_a_lod_group_of_falling_levels(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        cmds.move(1, 2, 3, sphere)
        (group,) = mtk.LodUtils.generate([sphere])
        self.assertEqual(cmds.nodeType(group), "lodGroup")
        self.assertEqual(group.rsplit("|", 1)[-1], "ball")
        levels = cmds.listRelatives(group, children=True, fullPath=True)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1", "ball_LOD2"])
        counts = [_tris(p) for p in levels]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertLess(counts[1], counts[0] * 0.6)
        self.assertAlmostEqual(cmds.xform(levels[0], q=True, ws=True, t=True)[1], 2.0, places=4)
        self.assertEqual(cmds.getAttr(f"{group}.percentageThreshold")[0][:2], (50.0, 25.0))
        # What the exporter reads: one valid group.
        (read,) = mtk.LodUtils.groups([group])
        self.assertEqual(read["issues"], [])

    def test_a_non_manifold_mesh_is_cleaned_on_its_copies_and_the_selection_kept(self):
        """polyReduce refuses non-manifold geometry, so each level's copy goes
        through Maya's Mesh > Cleanup first; the source mesh and the user's
        selection stay as they were."""
        a = cmds.polySphere(name="a", sx=40, sy=40)[0]
        b = cmds.polySphere(name="b", sx=40, sy=40)[0]
        cmds.move(0, 2, 0, b)  # the two poles meet at one point
        pair = cmds.polyUnite(a, b, name="pair", constructionHistory=False)[0]
        cmds.polyMergeVertex(pair, distance=1e-4, constructionHistory=False)
        self.assertTrue(cmds.polyInfo(pair, nonManifoldVertices=True))
        before = _tris(pair)
        keep = cmds.polyCube(name="keep")[0]
        cmds.select(keep, replace=True)
        (group,) = mtk.LodUtils.generate([pair])
        levels = cmds.listRelatives(group, children=True, fullPath=True)
        self.assertEqual(_tris(levels[0]), before)  # LOD0 is the source, untouched
        self.assertLess(_tris(levels[1]), before * 0.6)
        self.assertEqual(cmds.ls(selection=True), ["keep"])

    def test_generation_is_one_undo_step(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        cmds.undoInfo(state=True)
        cmds.flushUndo()
        mtk.LodUtils.generate([sphere])
        cmds.undo()
        self.assertTrue(cmds.objExists("|ball"))
        self.assertEqual(cmds.nodeType("|ball"), "transform")
        self.assertFalse(cmds.ls(type="lodGroup"))

    def test_a_light_mesh_and_a_level_are_skipped(self):
        cube = cmds.polyCube(name="box")[0]  # 12 triangles: below the floor
        level = cmds.polySphere(name="old_LOD0", sx=40, sy=40)[0]
        self.assertEqual(mtk.LodUtils.generate([cube, level]), [])

    def test_nothing_chosen_generates_nothing(self):
        """``cmds.ls`` of an empty list lists the whole scene: an empty
        selection, or ``objects=[]``, must group nothing (2026-11-10 review)."""
        cmds.polySphere(name="ball", sx=40, sy=40)
        cmds.select(clear=True)
        self.assertEqual(mtk.LodUtils.generate(), [])
        self.assertEqual(mtk.LodUtils.generate([]), [])
        self.assertIsNone(mtk.LodUtils.create_group([]))
        self.assertFalse(cmds.ls(type="lodGroup"))

    def test_a_parented_mesh_keeps_its_world_placement_and_its_own_transform(self):
        holder = cmds.createNode("transform", name="holder")
        cmds.xform(holder, translation=(5, 0, 0), rotation=(0, 45, 0), scale=(2, 2, 2))
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        sphere = cmds.parent(sphere, holder)[0]
        cmds.xform(sphere, translation=(1, 2, 3))
        world = cmds.xform(sphere, q=True, ws=True, matrix=True)
        local = cmds.xform(sphere, q=True, os=True, translation=True)
        (group,) = mtk.LodUtils.generate([sphere])
        self.assertEqual(cmds.listRelatives(group, parent=True, fullPath=True), ["|holder"])
        lod0 = f"{group}|ball_LOD0"
        for got, want in zip(cmds.xform(lod0, q=True, ws=True, matrix=True), world):
            self.assertAlmostEqual(got, want, places=4)
        self.assertEqual([round(v, 6) for v in cmds.xform(lod0, q=True, os=True, translation=True)], [round(v, 6) for v in local])

    def test_a_blend_shaped_mesh_is_skipped_and_said(self):
        """A level is a static copy: a deforming mesh needs authored LODs, in
        Create LODs as in the exporter (2026-11-10 review)."""
        base = cmds.polySphere(name="face", sx=40, sy=40)[0]
        target = cmds.polySphere(name="smile", sx=40, sy=40)[0]
        cmds.blendShape(target, base)
        self.assertEqual(mtk.LodUtils.ineligible(base), "skinned or with blend shapes")
        self.assertEqual(mtk.LodUtils.generate([base]), [])

    def test_a_referenced_mesh_is_skipped_and_said(self):
        """A reference is read-only: its mesh cannot be renamed a level or
        moved under a group, so it is left and named, never tried."""
        source = self.temp_path("lod_reference_source.ma")
        cmds.polySphere(name="crate", sx=40, sy=40)
        cmds.file(rename=source)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(source, reference=True, namespace="kit")
        own = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        try:
            self.assertEqual(mtk.LodUtils.ineligible("kit:crate"), "referenced")
            made = mtk.LodUtils.generate(["kit:crate", own])
            self.assertEqual([path.rsplit("|", 1)[-1] for path in made], ["ball"], "the scene's own mesh is still grouped")
            self.assertEqual(cmds.ls("kit:*", type="transform"), ["kit:crate"])
        finally:
            cmds.file(new=True, force=True)
            os.remove(source)

    def test_namesakes_under_two_parents_each_get_their_group(self):
        """Addressed by uuid, not short name (2026-11-10 review), and each
        group's levels numbered from its own LOD0: ``duplicate -name`` makes a
        name unique scene-wide, so the second mesh's copies were numbered on
        past the first's (``knob_LOD3``, ``knob_LOD4``), a gapped chain every
        reader refuses (production scene, 2026-11-11)."""
        for holder in ("left", "right"):
            cmds.createNode("transform", name=holder)
            cmds.parent(cmds.polySphere(name="knob", sx=40, sy=40)[0], holder)
        made = mtk.LodUtils.generate(["|left|knob", "|right|knob"])
        self.assertEqual(sorted(made), ["|left|knob", "|right|knob"])
        for group in made:
            levels = [p.rsplit("|", 1)[-1] for p in cmds.listRelatives(group, children=True)]
            self.assertEqual(levels, ["knob_LOD0", "knob_LOD1", "knob_LOD2"], group)
        self.assertEqual([g["issues"] for g in mtk.LodUtils.groups()], [[], []])

    def test_a_level_name_a_non_dag_node_holds_is_refused_not_renumbered(self):
        """Non-DAG names are global: a shader named ``knob_LOD1`` made Maya
        rename the copy ``knob_LOD3``, a gapped chain that read as made
        (2026-11-11 review)."""
        cmds.shadingNode("lambert", asShader=True, name="knob_LOD1")
        knob = cmds.polySphere(name="knob", sx=40, sy=40)[0]
        with self.assertRaisesRegex(ValueError, "knob_LOD1 names another node"):
            mtk.LodUtils.generate([knob])
        self.assertFalse(cmds.ls("knob_LOD3"))

    def test_a_mesh_under_a_moving_parent_is_generated_and_its_levels_follow(self):
        """A level sits under the mesh's own parent, so it inherits whatever
        moves above; only the mesh's own drivers stay with LOD0 alone.
        Production rigs key the ``_LOC`` above each mesh: refusing an animated
        ancestor left 330 of an assembly's 331 meshes ungenerated (2026-11-11)."""
        rig = cmds.createNode("transform", name="arm_LOC")
        cmds.setKeyframe(rig, attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(rig, attribute="rotateY", time=10, value=90)
        ball = cmds.parent(cmds.polySphere(name="ball", sx=40, sy=40)[0], rig)[0]
        cmds.xform(ball, translation=(2, 0, 0))
        self.assertIsNone(mtk.LodUtils.ineligible(ball))
        (group,) = mtk.LodUtils.generate([ball])
        cmds.currentTime(10)
        lod0, lod1 = cmds.listRelatives(group, children=True, fullPath=True)[:2]
        for got, want in zip(cmds.xform(lod1, q=True, ws=True, matrix=True), cmds.xform(lod0, q=True, ws=True, matrix=True)):
            self.assertAlmostEqual(got, want, places=4)
        spinner = cmds.polySphere(name="spinner", sx=40, sy=40)[0]
        cmds.setKeyframe(spinner, attribute="rotateY", time=1, value=0)
        self.assertEqual(mtk.LodUtils.ineligible(spinner), "animated")

    def test_an_empty_list_reads_no_group(self):
        """``cmds.ls([])`` lists the whole scene: nothing chosen reads nothing."""
        mtk.LodUtils.generate([cmds.polySphere(name="ball", sx=40, sy=40)[0]])
        self.assertEqual(mtk.LodUtils.groups([]), [])
        self.assertEqual(len(mtk.LodUtils.groups()), 1)

    def test_a_mesh_holding_other_transforms_is_skipped(self):
        """Its children would belong to LOD0 alone, and each copy carry them."""
        plate = cmds.polySphere(name="plate", sx=40, sy=40)[0]
        bolt = cmds.polySphere(name="bolt", sx=40, sy=40)[0]
        cmds.parent(bolt, plate)
        self.assertEqual(mtk.LodUtils.generate([plate]), [])
        (group,) = mtk.LodUtils.generate(["|plate|bolt"])
        self.assertEqual(group, "|plate|bolt")


class TestStatedTargets(MayaTkTestCase):
    """``generate(targets=, unit=)``: each level's target as it was stated, a
    percent of LOD0 or a triangle count, in place of the ladder."""

    def _levels(self, group):
        return cmds.listRelatives(group, children=True, fullPath=True)

    def test_a_triangle_count_per_level_is_what_each_level_gets(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        (group,) = mtk.LodUtils.generate([sphere], targets=[1000, 200], unit="triangles")
        levels = self._levels(group)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1", "ball_LOD2"])
        self.assertAlmostEqual(_tris(levels[1]), 1000, delta=100)
        self.assertAlmostEqual(_tris(levels[2]), 200, delta=20)

    def test_a_percent_per_level_is_a_share_of_lod0(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        total = _tris(sphere)
        (group,) = mtk.LodUtils.generate([sphere], targets=[60, 10])
        levels = self._levels(group)
        self.assertEqual(len(levels), 3)
        self.assertAlmostEqual(_tris(levels[1]), total * 0.6, delta=total * 0.06)
        self.assertAlmostEqual(_tris(levels[2]), total * 0.1, delta=total * 0.01)

    def test_a_light_mesh_gets_the_levels_it_is_heavier_than(self):
        """One list for a selection of mixed weight: a count a mesh does not
        exceed is no level of it."""
        sphere = cmds.polySphere(name="ball", sx=20, sy=20)[0]  # 760 triangles
        (group,) = mtk.LodUtils.generate([sphere], targets=[5000, 300], unit="triangles")
        levels = self._levels(group)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1"])
        self.assertAlmostEqual(_tris(levels[1]), 300, delta=30)
        self.assertEqual(mtk.LodUtils.groups([group])[0]["heights"], [0.5, 0.0])
        light = cmds.polySphere(name="pebble", sx=8, sy=8)[0]  # 112 triangles
        self.assertEqual(
            mtk.LodUtils.ineligible(light, targets=[5000, 300], unit="triangles"),
            "too few triangles for a lower level",
        )

    def test_targets_that_do_not_fall_are_refused_before_the_scene_changes(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        with self.assertRaises(ValueError):
            mtk.LodUtils.generate([sphere], targets=[10, 60])
        self.assertEqual(cmds.nodeType("|ball"), "transform")
        self.assertFalse(cmds.ls(type="lodGroup"))


class TestACountTheMeshCannotReach(MayaTkTestCase):
    """A mesh is itself down to some count and no further (the reducer
    reaches any count: below that one it drops what the shape is made of).
    A count below it is not made: the level is made at the lightest count
    that holds and is the last, so the group reads with no issue and the
    caller is told where it ends."""

    def _sheet(self, name="sheet"):
        """Cards that share no vertex (each one lost is a hole in the
        sheet), and a bead on them small enough to go unseen."""
        cards = cmds.polyPlane(w=10, h=10, sx=4, sy=4, constructionHistory=False)[0]
        cmds.polyTriangulate(cards, constructionHistory=False)
        cmds.polySplitVertex(f"{cards}.vtx[*]", constructionHistory=False)
        bead = cmds.polySphere(radius=0.2, sx=16, sy=16, constructionHistory=False)[0]
        return cmds.polyUnite(cards, bead, name=name, constructionHistory=False)[0]

    def _cards(self, name="cards"):
        """Triangles that share no vertex: each one lost is a hole in the sheet."""
        plane = cmds.polyPlane(name=name, sx=12, sy=12, constructionHistory=False)[0]
        cmds.polyTriangulate(plane, constructionHistory=False)
        cmds.polySplitVertex(f"{plane}.vtx[*]", constructionHistory=False)
        return plane

    def _levels(self, group):
        return cmds.listRelatives(group, children=True, fullPath=True)

    def test_the_chain_ends_at_the_first_level_over_its_count(self):
        mesh = self._sheet()
        total = _tris(mesh)
        said = []
        (group,) = mtk.LodUtils.generate(
            [mesh], targets=[total // 2, 20, 10, 8], unit="triangles", note=said.append
        )
        (row,) = mtk.LodUtils.groups([group])
        counts = row["triangles"]
        self.assertEqual(row["issues"], [], "no level is made that is no lighter than the one above")
        self.assertEqual(counts, sorted(set(counts), reverse=True))
        self.assertTrue(29 <= counts[-1] <= 35, f"its 32 cards, not the 20 asked: {counts}")
        self.assertLess(len(counts), 5, "the counts under the one it missed are not made")
        self.assertEqual(
            [p.rsplit("|", 1)[-1] for p in self._levels(group)],
            [f"sheet_LOD{index}" for index in range(len(counts))],
        )
        self.assertEqual(len(row["heights"]), len(counts), "a switch height per level kept")
        self.assertEqual(len(said), 1, said)
        self.assertIn("sheet: ends at LOD2 with", said[0])
        self.assertIn("not the 20 asked: fewer strays past 2% of its size", said[0])

    def test_a_mesh_no_level_can_be_made_of_is_left_as_it_was(self):
        mesh = self._cards()
        total = _tris(mesh)
        keep = cmds.polyCube(name="keep")[0]
        cmds.select(keep, replace=True)
        order = cmds.ls(assemblies=True, long=True)
        said = []
        self.assertEqual(mtk.LodUtils.generate([mesh], targets=[50], note=said.append), [])
        self.assertEqual(cmds.ls("cards*", long=True, type="transform"), ["|cards"], "no group, no level, its name back")
        self.assertEqual(cmds.ls(assemblies=True, long=True), order, "and its place among its siblings")
        self.assertEqual(_tris("|cards"), total)
        self.assertFalse(cmds.ls(type="lodGroup"))
        self.assertEqual(cmds.ls(selection=True), ["keep"])
        self.assertEqual(len(said), 1, said)
        self.assertIn("cards: no level made", said[0])

    def test_a_rebuild_ends_the_chain_the_same_way(self):
        mesh = self._sheet()
        total = _tris(mesh)
        (group,) = mtk.LodUtils.generate([mesh], targets=[50, 25])
        mtk.LodUtils.set_heights(group, [0.6, 0.2, 0.0])
        said = []
        self.assertEqual(
            mtk.LodUtils.rebuild([group], targets=[total // 2, 20, 10], unit="triangles", note=said.append),
            [group],
        )
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])
        self.assertEqual(len(row["triangles"]), 3, "LOD0, the level on its count, the level at the floor")
        self.assertEqual([round(h, 6) for h in row["heights"]], [0.6, 0.2, 0.0], "as many levels: its heights")
        self.assertEqual(len(said), 1, said)

    def test_a_rebuild_that_can_make_no_level_keeps_the_levels_it_had(self):
        """An authored level is not traded for nothing."""
        lod0 = self._cards("cards_LOD0")
        low = cmds.polyPlane(name="cards_LOD1", sx=4, sy=4, constructionHistory=False)[0]
        group = mtk.LodUtils.create_group([lod0, low])
        mtk.LodUtils.set_heights(group, [0.4, 0.0])
        before = [(p, _tris(p), cmds.ls(p, uuid=True)) for p in self._levels(group)]
        said = []
        self.assertEqual(mtk.LodUtils.rebuild([group], targets=[50], note=said.append), [])
        self.assertEqual([(p, _tris(p), cmds.ls(p, uuid=True)) for p in self._levels(group)], before)
        self.assertEqual([round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]], [0.4, 0.0])
        self.assertIn("cards: no level made", said[0])


def _bumpy(name="rock", flat_every=0):
    """An organic surface (a ball with swells); with *flat_every*, a face in
    that many has no area (two corners at one place, not merged), as scanned
    and already-optimized meshes do."""
    import maya.api.OpenMaya as om

    ball = cmds.polySphere(name=name, radius=5, sx=60, sy=40, constructionHistory=False)[0]
    cmds.polyTriangulate(ball, constructionHistory=False)
    picked = om.MSelectionList()
    picked.add(ball)
    mesh = om.MFnMesh(picked.getDagPath(0))
    points = mesh.getPoints(om.MSpace.kObject)
    for index, p in enumerate(points):
        swell = 1.0 + 0.12 * math.sin(3 * p.x) * math.cos(2.5 * p.y) + 0.06 * math.sin(7 * p.z + p.x)
        points[index] = om.MPoint(p.x * swell, p.y * swell, p.z * swell)
    if flat_every:
        _, corners = mesh.getVertices()
        for face in range(0, len(corners) // 3, flat_every):
            points[corners[3 * face + 1]] = om.MPoint(points[corners[3 * face]])
    mesh.setPoints(points, om.MSpace.kObject)
    mesh.updateSurface()
    return ball


def _edges(node):
    """``(hard, soft)`` edge counts of *node*."""
    import maya.api.OpenMaya as om

    picked = om.MSelectionList()
    picked.add(node)
    path = picked.getDagPath(0)
    path.extendToShape()
    walk, hard, soft = om.MItMeshEdge(path), 0, 0
    while not walk.isDone():
        if walk.isSmooth:
            soft += 1
        else:
            hard += 1
        walk.next()
    return hard, soft


def _locked(node):
    return any(cmds.polyNormalPerVertex(f"{node}.vtxFace[*][*]", query=True, freezeNormal=True) or [])


class TestTheSelectionComesBack(MayaTkTestCase):
    """Making levels duplicates and cleans meshes, which selects them: what
    the user had selected comes back, components included."""

    def test_selected_faces_come_back_as_faces(self):
        mesh = _bumpy()
        cmds.select(f"{mesh}.f[0:9]", replace=True)
        (group,) = mtk.LodUtils.generate([mesh], targets=[50])
        lod0 = cmds.listRelatives(group, children=True, fullPath=True)[0]
        self.assertEqual(cmds.ls(selection=True, flatten=True, long=True), cmds.ls(f"{lod0}.f[0:9]", flatten=True, long=True))
        mtk.LodUtils.rebuild([group], targets=[25])
        self.assertEqual(len(cmds.ls(selection=True, flatten=True)), 10)

    def test_selected_edges_with_nothing_to_make_levels_of_are_no_error(self):
        mesh = _bumpy()
        cmds.select(f"{mesh}.e[*]", replace=True)
        self.assertEqual(mtk.LodUtils.generate(), [], "components are no mesh to make levels of")
        self.assertTrue(cmds.ls(selection=True))


class TestALevelHoldsItsShape(MayaTkTestCase):
    """A level is LOD0 with fewer triangles, not another shape. Each level is
    measured against LOD0 (``Components.get_surface_deviation``), and one that breaks the
    shape is not kept as made. The reducer is the one that held the surface on
    production meshes; these are the shapes that broke the other."""

    def _levels(self, group):
        return cmds.listRelatives(group, children=True, fullPath=True)

    def _plates(self, name="panels"):
        """A hard-surface assembly as an importer leaves it: separate open
        plates and boxes in one mesh, every edge hard."""
        parts = []
        for index in range(30):
            if index % 3:
                part = cmds.polyPlane(w=2 + index % 4, h=1 + index % 3, sx=8, sy=8, constructionHistory=False)[0]
            else:
                part = cmds.polyCube(w=1.5, h=0.4 + 0.1 * (index % 5), d=2.5, sx=6, sy=2, sz=6, constructionHistory=False)[0]
            cmds.xform(
                part,
                translation=((index % 6) * 3.2, (index // 6) * 1.7, (index % 5) * 0.9),
                rotation=(index * 13 % 90, index * 29 % 90, 0),
            )
            parts.append(part)
        united = cmds.polyUnite(parts, name=name, constructionHistory=False)[0]
        cmds.polySoftEdge(united, angle=0, constructionHistory=False)
        return united

    def test_the_measure_reads_how_far_one_surface_stands_off_another(self):
        ball = cmds.polySphere(name="ball", radius=1, sx=24, sy=24, constructionHistory=False)[0]
        twin = cmds.duplicate(ball)[0]
        self.assertAlmostEqual(mtk.Components.get_surface_deviation(twin, ball), 0.0, places=3)
        cmds.scale(1.1, 1.1, 1.1, twin)
        # 0.1 off a ball whose box has a diagonal of 2 * sqrt(3).
        apart = mtk.Components.get_surface_deviation(twin, ball)
        self.assertAlmostEqual(apart, 100 * 0.1 / (2 * 3 ** 0.5), delta=0.2)
        # A chain measures many levels against one LOD0: its points, handed in, read the same.
        held = mtk.Components.get_surface_points([ball], ptk.MeshReduction.DEVIATION_SAMPLES)
        self.assertEqual(mtk.Components.get_surface_deviation(twin, ball, reference_points=held), apart)

    def test_a_thin_part_that_is_gone_is_read_in_full(self):
        """A pillar or a rail is little of a mesh's area and all of its
        outline: a level without it strays by how far the part stood, however
        few of the points measured lay on it. (Production: a cab whose window
        pillars had collapsed read a third of a percent by where 99 points in
        100 lay, and 3 by the farthest.)"""
        deck = cmds.polyPlane(name="deck", w=10, h=10, sx=1, sy=1, constructionHistory=False)[0]
        pole = cmds.polyCube(w=0.05, h=3, d=0.05, constructionHistory=False)[0]
        cmds.xform(pole, translation=(0, 1.5, 0))
        mast = cmds.polyUnite(cmds.duplicate(deck)[0], pole, name="mast", constructionHistory=False)[0]
        # The pole is 0.6 percent of the area. Its top stands 3 off a deck 10 square: a box diagonal of sqrt(209).
        self.assertAlmostEqual(mtk.Components.get_surface_deviation(deck, mast), 100 * 3 / 209 ** 0.5, delta=2.0)
        self.assertAlmostEqual(mtk.Components.get_surface_deviation(mast, mast), 0.0, places=3)

    def test_a_mesh_with_faces_of_no_area_keeps_its_shape(self):
        mesh = _bumpy(flat_every=79)
        (group,) = mtk.LodUtils.generate([mesh], targets=[50])
        lod0, lod1 = self._levels(group)
        self.assertLess(_tris(lod1), _tris(lod0) * 0.55)
        self.assertLess(mtk.Components.get_surface_deviation(lod1, lod0), 1.2, "half its triangles: the swells are all still there")

    def test_an_assembly_with_every_edge_hard_keeps_its_shape(self):
        mesh = self._plates()
        said = []
        (group,) = mtk.LodUtils.generate([mesh], targets=[35], note=said.append)
        lod0, lod1 = self._levels(group)
        # The count stands as asked; the plates that lost their outline (each
        # over a tenth of the mesh) are made again, so the level ends heavier.
        self.assertEqual([sentence for sentence in said if "made again on their own" not in sentence], [])
        self.assertLess(_tris(lod1), _tris(lod0) * 0.5)
        self.assertLess(mtk.Components.get_surface_deviation(lod1, lod0), 1.5, "flat plates lose triangles, not their outline")

    def test_a_count_that_breaks_the_shape_is_raised_to_the_lightest_that_holds(self):
        mesh = _bumpy()
        total = _tris(mesh)
        said = []
        (group,) = mtk.LodUtils.generate([mesh], targets=[50, 2, 1], note=said.append)
        levels = self._levels(group)
        self.assertEqual(len(levels), 3, "the chain ends at the raised level")
        self.assertGreater(_tris(levels[2]), total * 0.02 * 1.2, "more than the 2 percent asked")
        self.assertLessEqual(mtk.Components.get_surface_deviation(levels[2], levels[0]), ptk.MeshReduction.SHAPE_LIMIT + 0.01)
        self.assertEqual(len(said), 1, said)
        self.assertIn("rock: ends at LOD2 with", said[0])
        self.assertIn("fewer strays past 2% of its size", said[0])
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])

    def test_no_max_deviation_keeps_a_count_as_asked_and_measures_nothing(self):
        mesh = _bumpy()
        total = _tris(mesh)
        said, measured = [], []
        original = mtk.Components.get_surface_deviation
        mtk.Components.get_surface_deviation = staticmethod(lambda *args, **kwargs: measured.append(args) or original(*args, **kwargs))
        try:
            (group,) = mtk.LodUtils.generate([mesh], targets=[50, 2], deviation=None, note=said.append)
        finally:
            mtk.Components.get_surface_deviation = staticmethod(original)
        levels = self._levels(group)
        self.assertEqual(len(levels), 3)
        self.assertLessEqual(_tris(levels[2]), total * 0.02 * 1.1, "the count typed, whatever its shape")
        self.assertEqual((said, measured), ([], []))

    def test_a_max_deviation_per_level_holds_each_count_to_its_own(self):
        """The 2 percent count breaks the default limit and is raised
        (above); held to a looser one of its own it stands as asked, while
        LOD1 keeps the tight one."""
        mesh = _bumpy()
        total = _tris(mesh)
        said = []
        (group,) = mtk.LodUtils.generate([mesh], targets=[50, 2], deviation=[2, 60], note=said.append)
        levels = self._levels(group)
        self.assertEqual(len(levels), 3)
        self.assertLessEqual(_tris(levels[2]), total * 0.02 * 1.1)
        self.assertLessEqual(mtk.Components.get_surface_deviation(levels[1], levels[0]), 2.0 + 0.01)
        self.assertEqual(said, [])
        with self.assertRaises(ValueError):
            mtk.LodUtils.generate([_bumpy("stone")], targets=[50], deviation=[1, 2])

    def test_a_deviation_per_level_makes_the_lightest_levels_within_it(self):
        mesh = _bumpy()
        said = []
        (group,) = mtk.LodUtils.generate([mesh], targets=ptk.LodChain.LIGHTEST, deviation=[1, 3], note=said.append)
        lod0, lod1, lod2 = self._levels(group)
        self.assertEqual(said, [])
        self.assertLessEqual(mtk.Components.get_surface_deviation(lod1, lod0), 1.0 + 0.01)
        self.assertLessEqual(mtk.Components.get_surface_deviation(lod2, lod0), 3.0 + 0.01)
        self.assertLess(_tris(lod2), _tris(lod1))
        self.assertLess(_tris(lod1), _tris(lod0) * 0.7, "lighter, not a near twin")
        self.assertEqual(len(mtk.LodUtils.groups([group])[0]["heights"]), 3)

    def test_a_rebuild_takes_a_deviation_too(self):
        mesh = _bumpy()
        (group,) = mtk.LodUtils.generate([mesh], targets=[50, 25])
        self.assertEqual(mtk.LodUtils.rebuild([group], targets=ptk.LodChain.LIGHTEST, deviation=[2]), [group])
        lod0, lod1 = self._levels(group)
        self.assertLessEqual(mtk.Components.get_surface_deviation(lod1, lod0), 2.0 + 0.01)

    def test_locked_normals_are_rebuilt_on_each_level(self):
        """Normals locked on LOD0 cannot follow a level's new faces: carried
        over they shade in blotches. A level's are rebuilt from its own
        faces, soft under ``NORMAL_ANGLE``; LOD0 keeps its own."""
        ball = cmds.polySphere(name="ball", sx=40, sy=40, constructionHistory=False)[0]
        box = cmds.polyCube(name="box", w=2, h=2, d=2, sx=8, sy=8, sz=8, constructionHistory=False)[0]
        for mesh in (ball, box):
            cmds.polyNormalPerVertex(mesh, freezeNormal=True)
        groups = mtk.LodUtils.generate([ball, box], targets=[50])
        (ball0, ball1), (box0, box1) = (self._levels(group) for group in groups)
        self.assertTrue(_locked(ball0) and _locked(box0), "LOD0 is the source, untouched")
        self.assertFalse(_locked(ball1) or _locked(box1))
        self.assertEqual(_edges(ball1)[0], 0, "a round surface shades smooth")
        hard, soft = _edges(box1)
        self.assertTrue(hard and soft, "a box keeps its corners hard and its faces smooth")

    def test_free_normals_keep_the_edges_they_were_given(self):
        can = cmds.polyCylinder(name="can", sx=40, sy=12, sz=4, constructionHistory=False)[0]
        hard_before, soft_before = _edges(can)
        self.assertTrue(hard_before and soft_before, "premise: hard rims, a soft wall")
        (group,) = mtk.LodUtils.generate([can], targets=[50])
        lod1 = self._levels(group)[1]
        self.assertFalse(_locked(lod1))
        hard, soft = _edges(lod1)
        self.assertTrue(hard and soft, "its rims stay hard and its wall soft")


class TestBrokenParts(MayaTkTestCase):
    """``drop_broken_parts``: a part of a combined mesh that a level left as
    a sliver is removed from that level (``ptk.MeshReduction.broken_parts``). A
    body twenty units across carries a knob 1.6 across: a small part, under
    a tenth of the mesh however it is turned."""

    @staticmethod
    def _on_the_body(part, name):
        """One mesh: the body, and *part* standing on it."""
        body = cmds.polyCube(w=20, h=20, d=20)[0]
        return cmds.polyUnite(body, part, name=name, constructionHistory=False)[0]

    @classmethod
    def _lod0(cls, name="truck"):
        knob = cmds.polyCube(w=1.6, h=1.6, d=1.6)[0]
        cmds.move(0, 10.8, 0, knob)
        return cls._on_the_body(knob, name)

    @classmethod
    def _level(cls, name="truck_low"):
        """The body, and one triangle where the knob stood."""
        points = [(-0.8, 10, 0), (0.8, 10, 0), (0, 11.6, 0.05)]
        return cls._on_the_body(cmds.polyCreateFacet(point=points, constructionHistory=False)[0], name)

    def test_a_part_left_as_a_sliver_is_removed_from_the_level(self):
        lod0, level = self._lod0(), self._level()
        self.assertEqual((_tris(lod0), _tris(level)), (24, 13))

        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0), (1, 1), "one part, one triangle")

        self.assertEqual((_tris(lod0), _tris(level)), (24, 12))
        self.assertAlmostEqual(cmds.exactWorldBoundingBox(level)[4], 10.0, places=4)  # the sliver stood to 11.6

    def test_a_part_that_holds_its_shape_is_left(self):
        lod0 = self._lod0()
        level = cmds.duplicate(lod0, name="truck_low")[0]
        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0), (0, 0))
        self.assertEqual(_tris(level), 24)

    def test_the_meshes_are_read_where_they_stand(self):
        lod0, level = self._lod0(), self._level()
        group = cmds.group(lod0, level, name="placed")
        cmds.xform(group, translation=(100, 50, 0), rotation=(0, 30, 20), scale=(3, 3, 3))
        lod0, level = cmds.listRelatives(group, children=True, fullPath=True)

        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0), (1, 1))
        self.assertEqual(_tris(level), 12)

    def test_how_far_a_part_may_stray_is_stated(self):
        """A tile 0.2 thick, left with its top face alone: under half its
        surface, a fourteenth of its size from its form. Whole at the default
        8 percent, broken at 2."""
        tile = cmds.polyCube(w=2, h=0.2, d=2)[0]
        cmds.move(0, 10.1, 0, tile)
        top = cmds.polyPlane(w=2, h=2, sx=1, sy=1, axis=(0, 1, 0), constructionHistory=False)[0]
        cmds.move(0, 10.2, 0, top)
        lod0, level = self._on_the_body(tile, "truck"), self._on_the_body(top, "truck_low")
        self.assertEqual((_tris(lod0), _tris(level)), (24, 14))

        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0, deviation=60.0), (0, 0))
        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0, deviation=60.0, part_deviation=2.0), (1, 2))
        self.assertEqual(_tris(level), 12)

    def test_a_part_whose_remains_read_better_than_its_absence_stays(self):
        """The knob stands 0.4 aside at the level, a seventh of its size from
        its form, every face of it still there: past the limit, and still a
        knob. Its absence would show more than it does, so it stays,
        whatever the level's own limit allows."""
        lod0 = self._lod0()
        knob = cmds.polyCube(w=1.6, h=1.6, d=1.6)[0]
        cmds.move(0.4, 10.8, 0, knob)
        level = self._on_the_body(knob, "truck_low")

        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0, deviation=60.0, part_deviation=20.0), (0, 0))
        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0, deviation=60.0), (0, 0))
        self.assertEqual(_tris(level), 24)

    def test_the_drop_is_one_undo_step_and_leaves_no_node_behind(self):
        lod0, level = self._lod0(), self._level()
        cmds.select(lod0, replace=True)
        nodes = sorted(cmds.ls(dag=True, long=True))
        cmds.undoInfo(state=True)
        try:
            mtk.LodUtils.drop_broken_parts(level, lod0)
            self.assertEqual(sorted(cmds.ls(dag=True, long=True)), nodes, "the trial copy is gone")
            self.assertEqual(cmds.ls(selection=True), [lod0])
            cmds.undo()
            self.assertEqual(_tris(level), 13)
            self.assertEqual(sorted(cmds.ls(dag=True, long=True)), nodes)
        finally:
            cmds.undoInfo(state=False)

    def test_a_level_in_a_group_keeps_the_groups_switch_heights(self):
        lod0, level = self._lod0("truck_LOD0"), self._level("truck_LOD1")
        group = mtk.LodUtils.create_group([lod0, level], heights=[0.6, 0.0])
        lod0, level = cmds.listRelatives(group, children=True, fullPath=True)

        self.assertEqual(mtk.LodUtils.drop_broken_parts(level, lod0), (1, 1))

        self.assertEqual(cmds.listRelatives(group, children=True, fullPath=True), [lod0, level])
        self.assertAlmostEqual(cmds.getAttr(f"{group}.percentageThreshold")[0][0], 60.0, places=3)

    def _fake_reducer(self, template):
        """In place of the reducer: every level is a copy of *template*."""

        def reduce_copy(source, name, target, preserve):
            parent = cmds.listRelatives(source, parent=True, fullPath=True)[0]
            copy = cmds.parent(cmds.duplicate(template)[0], parent)[0]
            return cmds.ls(cmds.rename(copy, name), long=True)[0]

        return mock.patch.object(mtk.LodUtils, "_reduce_copy", side_effect=reduce_copy)

    def test_generate_leaves_them_unless_asked_and_says_what_went(self):
        self.assertIn("part_deviation", mtk.LodUtils.GENERATE_OPTIONS)
        for asked, limit, triangles in ((None, None, 13), (8.0, None, 12), (8.0, 10.0, 12)):
            cmds.file(new=True, force=True)
            lod0, template = self._lod0(), self._level("template")
            said = []
            with self._fake_reducer(template):
                (group,) = mtk.LodUtils.generate(
                    [lod0], targets=[13], unit="triangles", deviation=limit, part_deviation=asked, note=said.append
                )
            _, lod1 = cmds.listRelatives(group, children=True, fullPath=True)
            self.assertEqual(_tris(lod1), triangles, (asked, limit))
            self.assertEqual(
                said,
                ["truck: parts that no longer held their shape are left out: 1 of LOD1 (1 triangle)."] if asked else [],
            )
            self.assertEqual(_tris(template), 13)

    def test_each_level_is_held_to_its_own_part_deviation(self):
        """One value per level: LOD1 is finished with the first, LOD2 with
        the second (``ptk.LodChain.goals`` carries each beside its target)."""
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        with mock.patch.object(mtk.LodUtils, "drop_broken_parts", return_value=(0, 0)) as dropped:
            (group,) = mtk.LodUtils.generate([sphere], targets=[50, 25], deviation=None, part_deviation=[4.0, 16.0])
        self.assertEqual(len(cmds.listRelatives(group, children=True)), 3)
        self.assertEqual([call.kwargs["part_deviation"] for call in dropped.call_args_list], [4.0, 16.0])

    def test_a_part_deviation_list_out_of_step_with_the_levels_is_refused(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        with self.assertRaisesRegex(ValueError, "2 part deviations for 3 levels"):
            mtk.LodUtils.generate([sphere], targets=[50, 25, 12], part_deviation=[4.0, 16.0])
        self.assertEqual(cmds.ls(sphere, long=True), ["|ball"], "nothing is changed")

    def test_a_rebuild_drops_them_too(self):
        lod0, template = self._lod0(), self._level("template")
        with self._fake_reducer(template):
            (group,) = mtk.LodUtils.generate([lod0], targets=[13], unit="triangles", deviation=None)
            self.assertEqual(_tris(cmds.listRelatives(group, children=True, fullPath=True)[1]), 13)
            mtk.LodUtils.rebuild([group], targets=[13], unit="triangles", deviation=None, part_deviation=8.0)
        self.assertEqual(_tris(cmds.listRelatives(group, children=True, fullPath=True)[1]), 12)


class TestMendParts(MayaTkTestCase):
    """A large part of a combined mesh that a level left past its max
    deviation, of the part's OWN size, is made again on its own from LOD0
    and takes the place of what the level kept of it
    (``ptk.MeshReduction.strained_parts``). A body twenty units across carries a
    rail ten long: over a tenth of the mesh, so never left out."""

    PRESERVE = {"borders": True, "hard_edges": False, "uv_borders": False}

    @staticmethod
    def _truck(rail, name):
        """One mesh: the body, and *rail* lying on it."""
        body = cmds.polyCube(w=20, h=20, d=20)[0]
        cmds.move(0, 10.5, 0, rail)
        return cmds.polyUnite(body, rail, name=name, constructionHistory=False)[0]

    def _lod0(self, name="truck", dense=False, fine=False):
        """The truck as modeled; *dense*: its rail cut to 704 triangles;
        *fine*: its body cut to 192 (the truck 204)."""
        cuts = (20, 4, 4) if dense else (1, 1, 1)
        rail = cmds.polyCube(w=10, h=1, d=1, sx=cuts[0], sy=cuts[1], sz=cuts[2])[0]
        if not fine:
            return self._truck(rail, name)
        body = cmds.polyCube(w=20, h=20, d=20, sx=4, sy=4, sz=4)[0]
        cmds.move(0, 10.5, 0, rail)
        return cmds.polyUnite(body, rail, name=name, constructionHistory=False)[0]

    def _level(self, name="truck_low", lift=1.0, ends=True):
        """The body, and the rail with one end lifted: a tenth of its size
        at 1. Without *ends* the rail is open: 8 triangles of its 12."""
        rail = cmds.polyCube(w=10, h=1, d=1)[0]
        far = [f"{rail}.vtx[{i}]" for i in range(8) if cmds.pointPosition(f"{rail}.vtx[{i}]", world=True)[0] > 0]
        cmds.move(0, lift, 0, far, relative=True)
        if not ends:  # the two faces that look along the rail: no width along it
            boxes = [cmds.exactWorldBoundingBox(f"{rail}.f[{i}]") for i in range(6)]
            cmds.delete([f"{rail}.f[{i}]" for i, box in enumerate(boxes) if box[3] - box[0] < 1e-6])
        return self._truck(rail, name)

    def _top(self, node):
        return cmds.exactWorldBoundingBox(node)[4]

    def test_a_large_part_that_strays_is_made_again_from_lod0(self):
        lod0, level = self._lod0(), self._level()
        self.assertAlmostEqual(self._top(level), 12.0, places=4)
        (uuid,) = cmds.ls(level, uuid=True)
        path = cmds.ls(level, long=True)

        self.assertEqual(mtk.LodUtils._mend_parts(level, lod0, 2.0, self.PRESERVE), (1, 0), "one part, as many triangles")

        self.assertEqual(cmds.ls(uuid, long=True), path, "the level is the node it was")
        self.assertAlmostEqual(self._top(level), 11.0, places=4)
        self.assertEqual((_tris(lod0), _tris(level)), (24, 24))

    def test_a_part_within_the_limit_is_left(self):
        lod0, level = self._lod0(), self._level()
        self.assertEqual(mtk.LodUtils._mend_parts(level, lod0, 20.0, self.PRESERVE), (0, 0))
        self.assertAlmostEqual(self._top(level), 12.0, places=4)

    def test_the_part_is_reduced_on_its_own_to_the_fewest_triangles_that_hold(self):
        """A rail of 704 triangles that the level left bent: made again as
        a box that holds its shape, a fraction of the whole part."""
        lod0, level = self._lod0(dense=True), self._level()
        self.assertEqual(_tris(lod0), 12 + 704)

        parts, added = mtk.LodUtils._mend_parts(level, lod0, 2.0, self.PRESERVE)

        self.assertEqual((parts, added), (1, _tris(level) - 24))
        self.assertLess(_tris(level), 12 + 704 // 4)
        self.assertAlmostEqual(self._top(level), 11.0, delta=0.2)

    def test_the_meshes_are_read_and_mended_where_they_stand(self):
        lod0, level = self._lod0(), self._level()
        group = cmds.group(lod0, level, name="placed")
        cmds.xform(group, translation=(100, 50, 0), rotation=(0, 30, 20), scale=(3, 3, 3))
        lod0, level = cmds.listRelatives(group, children=True, fullPath=True)
        for node in (lod0, level):  # a level is a copy of LOD0: its transform and pivots too
            cmds.xform(node, translation=(4, 0, 1), rotation=(10, 0, 0), scale=(1, 2, 1))
            cmds.xform(node, pivots=(1, 2, 3), preserve=True)
        matrix = cmds.xform(level, query=True, matrix=True)
        pivot = cmds.xform(level, query=True, rotatePivot=True)

        self.assertEqual(mtk.LodUtils._mend_parts(level, lod0, 2.0, self.PRESERVE), (1, 0))

        for now, was in zip(cmds.xform(level, query=True, matrix=True) + cmds.xform(level, query=True, rotatePivot=True), matrix + pivot):
            self.assertAlmostEqual(now, was, places=6)
        for now, there in zip(cmds.exactWorldBoundingBox(level), cmds.exactWorldBoundingBox(lod0)):
            self.assertAlmostEqual(now, there, places=3)

    def test_the_mend_leaves_no_node_behind_and_keeps_the_levels_material(self):
        lod0, level = self._lod0(), self._level()
        shader = cmds.shadingNode("lambert", asShader=True, name="paint")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="paintSG")
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets([lod0, level], edit=True, forceElement=group)
        nodes = sorted(cmds.ls(dag=True, long=True))

        mtk.LodUtils._mend_parts(level, lod0, 2.0, self.PRESERVE)

        self.assertEqual(sorted(cmds.ls(dag=True, long=True)), nodes)
        (shape,) = cmds.listRelatives(level, shapes=True, fullPath=True)
        self.assertEqual(set(cmds.listConnections(shape, type="shadingEngine")), {"paintSG"})
        self.assertIn(shape, cmds.ls(cmds.sets(group, query=True), long=True), "one material: the mesh whole, not face by face")

    def _fake_reducer(self, template):
        """In place of the reducer: every level is a copy of *template*, and
        a part reduces no further (the copy asked of it is the part)."""

        def reduce_copy(source, name, target, preserve):
            parent = (cmds.listRelatives(source, parent=True, fullPath=True) or [None])[0]
            if parent is None:  # a part's form, at the scene's root
                return cmds.ls(cmds.duplicate(source, name=name)[0], long=True)[0]
            copy = cmds.parent(cmds.duplicate(template)[0], parent)[0]
            return cmds.ls(cmds.rename(copy, name), long=True)[0]

        return mock.patch.object(mtk.LodUtils, "_reduce_copy", side_effect=reduce_copy)

    def test_generate_mends_each_level_held_to_a_limit_and_says_so(self):
        """The rail's end lifted half a unit: 1.4 percent of the mesh, so the
        level holds its limit of 2, and 5 percent of the rail. LOD0's body
        is cut finer, so the level mended to 24 triangles is still a level."""
        sentence = "truck: large parts that strayed are made again on their own: 1 of LOD1 (4 more triangles)."
        for limit, top, said_then in ((2.0, 11.0, [sentence]), (None, 11.5, [])):
            cmds.file(new=True, force=True)
            lod0, template = self._lod0(fine=True), self._level("template", lift=0.5, ends=False)
            self.assertEqual(_tris(template), 20)
            said = []
            with self._fake_reducer(template):
                (group,) = mtk.LodUtils.generate([lod0], targets=[20], unit="triangles", deviation=limit, note=said.append)
            _, lod1 = cmds.listRelatives(group, children=True, fullPath=True)
            self.assertAlmostEqual(self._top(lod1), top, places=4, msg=str(limit))
            self.assertEqual(said, said_then, limit)
            self.assertEqual(lod1.rsplit("|", 1)[-1], "truck_LOD1")

    def test_a_level_its_remade_parts_bring_up_to_the_one_above_is_no_level(self):
        """LOD0 as coarse as the level: mended, the level holds LOD0's 24
        triangles, a twin of it, so no group is made and the mesh stands as
        it stood."""
        lod0, template = self._lod0(), self._level("template", lift=0.5, ends=False)
        said = []
        with self._fake_reducer(template):
            groups = mtk.LodUtils.generate([lod0], targets=[20], unit="triangles", deviation=2.0, note=said.append)
        self.assertEqual(groups, [])
        self.assertEqual(
            said, ["truck: no level made. LOD1 came to 24 triangles with its large parts made again, no lighter than LOD0."]
        )
        self.assertEqual(sorted(cmds.ls(assemblies=True)), sorted(["truck", "template", "front", "persp", "side", "top"]))

    def test_a_rebuild_mends_too(self):
        lod0, template = self._lod0(fine=True), self._level("template", lift=0.5, ends=False)
        with self._fake_reducer(template):
            (group,) = mtk.LodUtils.generate([lod0], targets=[20], unit="triangles", deviation=None)
            self.assertAlmostEqual(self._top(cmds.listRelatives(group, children=True, fullPath=True)[1]), 11.5, places=4)
            mtk.LodUtils.rebuild([group], targets=[20], unit="triangles", deviation=2.0)
        self.assertAlmostEqual(self._top(cmds.listRelatives(group, children=True, fullPath=True)[1]), 11.0, places=4)


class TestRebuild(MayaTkTestCase):
    """``rebuild``: a group's lower levels remade from its LOD0, to new
    targets or after LOD0 was edited."""

    def _group(self, name="ball"):
        sphere = cmds.polySphere(name=name, sx=40, sy=40)[0]
        (group,) = mtk.LodUtils.generate([sphere])
        return group

    def _levels(self, group):
        return cmds.listRelatives(group, children=True, fullPath=True)

    def test_the_lower_levels_are_remade_to_the_targets(self):
        group = self._group()
        lod0 = cmds.ls(self._levels(group)[0], uuid=True)
        total = _tris(self._levels(group)[0])
        self.assertEqual(mtk.LodUtils.rebuild([group], targets=[800, 400, 200], unit="triangles"), [group])
        levels = self._levels(group)
        self.assertEqual(
            [p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1", "ball_LOD2", "ball_LOD3"]
        )
        self.assertEqual(cmds.ls(levels[0], uuid=True), lod0, "LOD0 is the mesh it was")
        self.assertEqual(_tris(levels[0]), total)
        for level, target in zip(levels[1:], (800, 400, 200)):
            self.assertAlmostEqual(_tris(level), target, delta=target * 0.1)
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])
        self.assertEqual(row["heights"], [0.5, 0.25, 0.125, 0.0], "the level added switches at half the last")

    def test_a_group_that_ends_with_as_many_levels_keeps_its_heights(self):
        group = self._group()
        mtk.LodUtils.set_heights(group, [0.6, 0.2, 0.0])
        mtk.LodUtils.rebuild([group], targets=[40, 10])
        self.assertEqual(len(self._levels(group)), 3)
        self.assertEqual([round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]], [0.6, 0.2, 0.0])

    def test_another_level_count_keeps_the_switches_of_the_levels_left(self):
        group = self._group()
        mtk.LodUtils.set_heights(group, [0.6, 0.2, 0.0])
        mtk.LodUtils.rebuild([group], targets=[800, 400, 200], unit="triangles")
        self.assertEqual([round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]], [0.6, 0.2, 0.1, 0.0])
        mtk.LodUtils.rebuild([group], targets=[50])
        self.assertEqual([round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]], [0.6, 0.0])

    def test_levels_are_added_below_the_ones_kept(self):
        """``keep``: the levels that stand are not remade (a hand-made one
        stays the mesh it was); the targets state the levels after them."""
        group = self._group()
        mtk.LodUtils.set_heights(group, [0.6, 0.2, 0.0])
        before = self._levels(group)
        held = cmds.ls(before, uuid=True)
        counts = [_tris(level) for level in before]
        target = counts[2] // 2
        self.assertEqual(mtk.LodUtils.rebuild([group], targets=[target], unit="triangles", keep=2), [group])
        levels = self._levels(group)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1", "ball_LOD2", "ball_LOD3"])
        self.assertEqual(cmds.ls(levels[:3], uuid=True), held)
        self.assertEqual([_tris(level) for level in levels[:3]], counts)
        self.assertAlmostEqual(_tris(levels[3]), target, delta=target * 0.1)
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])
        self.assertEqual([round(h, 6) for h in row["heights"]], [0.6, 0.2, 0.1, 0.0])

    def test_a_level_no_lighter_than_the_last_kept_adds_nothing(self):
        group = self._group()
        before = [(p, _tris(p)) for p in self._levels(group)]
        said = []
        rebuilt = mtk.LodUtils.rebuild([group], targets=[before[2][1]], unit="triangles", keep=2, note=said.append)
        self.assertEqual(rebuilt, [])
        self.assertEqual([(p, _tris(p)) for p in self._levels(group)], before)
        self.assertEqual(len(said), 1, said)
        self.assertIn("ball: ends at LOD2", said[0])
        self.assertEqual(mtk.LodUtils.rebuild([group], targets=[50], keep=5), [], "it holds no five levels to keep")

    def test_a_group_switching_by_distance_is_left_switching_by_distance(self):
        """Its level count unchanged, the node is not touched."""
        group = self._group()
        cmds.setAttr(f"{group}.useScreenHeightPercentage", False)
        mtk.LodUtils.rebuild([group], targets=[40, 10])
        self.assertTrue(mtk.LodUtils.switches_by_distance(group))

    def test_an_edited_lod0_gets_levels_that_fall_again(self):
        """The case a rebuild is for: LOD0 was remodeled, so its levels no
        longer follow it."""
        group = self._group()
        lod0 = self._levels(group)[0]
        cmds.polyReduce(lod0, version=1, termination=2, triangleCount=600, constructionHistory=False)
        self.assertTrue(mtk.LodUtils.groups([group])[0]["issues"], "LOD1 is heavier than the edited LOD0")
        self.assertEqual(mtk.LodUtils.rebuild([group]), [group])
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])
        self.assertEqual(row["triangles"], sorted(row["triangles"], reverse=True))

    def test_rebuilding_is_one_undo_step(self):
        group = self._group()
        before = [(p, _tris(p)) for p in self._levels(group)]
        cmds.undoInfo(state=True)
        cmds.flushUndo()
        mtk.LodUtils.rebuild([group], targets=[10])
        self.assertEqual(len(self._levels(group)), 2)
        cmds.undo()
        self.assertEqual([(p, _tris(p)) for p in self._levels(group)], before)
        self.assertEqual(mtk.LodUtils.groups([group])[0]["heights"], [0.5, 0.25, 0.0])

    def test_a_chosen_level_names_its_group_and_the_selection_is_kept(self):
        group = self._group()
        cmds.select(self._levels(group)[0], replace=True)
        self.assertEqual(mtk.LodUtils.rebuild(targets=[50]), [group])
        self.assertEqual(cmds.ls(selection=True, long=True), [self._levels(group)[0]])

    def test_only_the_chosen_groups_are_rebuilt(self):
        """A rebuild replaces levels, so it reaches a group that was named,
        never the ones below a chosen node."""
        first, second = self._group("ball"), self._group("drum")
        holder = cmds.group(first, second, name="props")
        first, second = (f"|props|{name}" for name in ("ball", "drum"))
        self.assertEqual(mtk.LodUtils.rebuild([holder], targets=[50]), [])
        self.assertEqual(mtk.LodUtils.rebuild([second], targets=[50]), [second])
        self.assertEqual(len(self._levels(first)), 3)
        self.assertEqual(len(self._levels(second)), 2)

    def test_a_group_no_level_can_be_copied_from_is_left_and_nothing_chosen_rebuilds_nothing(self):
        group = self._group("face")
        target = cmds.polySphere(name="smile", sx=40, sy=40)[0]
        cmds.blendShape(target, self._levels(group)[0])
        before = self._levels(group)
        self.assertEqual(mtk.LodUtils.rebuild([group]), [])
        self.assertEqual(self._levels(group), before)
        cmds.select(clear=True)
        self.assertEqual(mtk.LodUtils.rebuild(), [])
        self.assertEqual(mtk.LodUtils.rebuild([]), [])
        with self.assertRaises(ValueError):
            mtk.LodUtils.rebuild([group], targets=[10, 60])


class TestRemoveLevels(MayaTkTestCase):
    """``remove_levels``: levels taken out of a group, the ones below
    moving up a number and each level left switching where it did."""

    def _group(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        (group,) = mtk.LodUtils.generate([sphere], targets=[800, 400, 200], unit="triangles")
        mtk.LodUtils.set_heights(group, [0.6, 0.3, 0.1, 0.0])
        return group

    def _levels(self, group):
        return cmds.listRelatives(group, children=True, fullPath=True)

    def test_a_level_goes_and_the_ones_below_move_up(self):
        group = self._group()
        before = self._levels(group)
        held = cmds.ls(before, uuid=True)
        counts = [_tris(level) for level in before]
        left = mtk.LodUtils.remove_levels(group, [2])
        levels = self._levels(group)
        self.assertEqual(left, levels)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1", "ball_LOD2"])
        self.assertEqual(cmds.ls(levels, uuid=True), [held[0], held[1], held[3]])
        self.assertEqual([_tris(level) for level in levels], [counts[0], counts[1], counts[3]])
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])
        self.assertEqual([round(h, 6) for h in row["heights"]], [0.6, 0.1, 0.0], "LOD1 shows down to where the old LOD3 took over")

    def test_several_go_at_once_and_the_last_level_can(self):
        group = self._group()
        mtk.LodUtils.remove_levels(group, [1, 3])
        levels = self._levels(group)
        self.assertEqual([p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1"])
        self.assertAlmostEqual(_tris(levels[1]), 400, delta=40)
        self.assertEqual([round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]], [0.3, 0.0])

    def test_lod0_stays_and_so_does_a_level_under_it(self):
        group = self._group()
        before = self._levels(group)
        for levels in ([0], [4], [1, 2, 3]):
            with self.assertRaises(ValueError, msg=levels):
                mtk.LodUtils.remove_levels(group, levels)
        self.assertEqual(self._levels(group), before)
        with self.assertRaises(ValueError):
            mtk.LodUtils.remove_levels(before[0], [1])  # a level is no group

    def test_removing_is_one_undo_step_and_a_distance_group_stays_one(self):
        group = self._group()
        before = [(p, _tris(p)) for p in self._levels(group)]
        cmds.undoInfo(state=True)
        cmds.flushUndo()
        mtk.LodUtils.remove_levels(group, [2, 3])
        self.assertEqual(len(self._levels(group)), 2)
        cmds.undo()
        self.assertEqual([(p, _tris(p)) for p in self._levels(group)], before)
        self.assertEqual([round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]], [0.6, 0.3, 0.1, 0.0])
        cmds.setAttr(f"{group}.useScreenHeightPercentage", False)
        mtk.LodUtils.remove_levels(group, [3])
        self.assertTrue(mtk.LodUtils.switches_by_distance(group))


class TestAddLevels(MayaTkTestCase):
    """``add_levels``: levels added below a group's own, each at half the
    triangles of the level above it, the levels it had standing as they were."""

    def _group(self, name="ball", sx=40, sy=40, target=800):
        sphere = cmds.polySphere(name=name, sx=sx, sy=sy)[0]
        (group,) = mtk.LodUtils.generate([sphere], targets=[target], unit="triangles", deviation=None)
        return group

    def _levels(self, group):
        return cmds.listRelatives(group, children=True, fullPath=True)

    def test_levels_are_added_below_the_ones_it_has(self):
        group = self._group()
        before = [(p.rsplit("|", 1)[-1], _tris(p)) for p in self._levels(group)]
        added = mtk.LodUtils.add_levels(group, 2, deviation=None)
        levels = self._levels(group)
        self.assertEqual(added, [group])
        self.assertEqual(
            [p.rsplit("|", 1)[-1] for p in levels], ["ball_LOD0", "ball_LOD1", "ball_LOD2", "ball_LOD3"]
        )
        self.assertEqual([(p.rsplit("|", 1)[-1], _tris(p)) for p in levels[:2]], before)
        counts = [_tris(p) for p in levels]
        self.assertAlmostEqual(counts[2] / counts[1], 0.5, delta=0.1)
        self.assertAlmostEqual(counts[3] / counts[2], 0.5, delta=0.1)

    def test_what_is_no_group_no_count_or_too_light_is_refused(self):
        group = self._group()
        with self.assertRaises(ValueError):
            mtk.LodUtils.add_levels(self._levels(group)[0], 1)  # a level is no group
        with self.assertRaises(ValueError):
            mtk.LodUtils.add_levels(group, 0)
        light = self._group(name="bead", sx=12, sy=10, target=100)
        with self.assertRaisesRegex(ValueError, "too few triangles for another level"):
            mtk.LodUtils.add_levels(light, 1)
        self.assertEqual(len(self._levels(group)), 2)
        self.assertEqual(len(self._levels(light)), 2)

    def test_the_added_levels_take_the_last_part_deviation(self):
        group = self._group()
        with mock.patch.object(mtk.LodUtils, "drop_broken_parts", return_value=(0, 0)) as dropped:
            mtk.LodUtils.add_levels(group, 1, deviation=None, part_deviation=[4.0, 16.0])
        self.assertEqual([call.kwargs["part_deviation"] for call in dropped.call_args_list], [16.0])

    def test_adding_is_one_undo_step(self):
        group = self._group()
        before = [(p, _tris(p)) for p in self._levels(group)]
        cmds.undoInfo(state=True)
        cmds.flushUndo()
        mtk.LodUtils.add_levels(group, 1, deviation=None)
        self.assertEqual(len(self._levels(group)), 3)
        cmds.undo()
        self.assertEqual([(p, _tris(p)) for p in self._levels(group)], before)


class TestCreateAndConform(MayaTkTestCase):
    def test_meshes_in_order_become_the_levels_of_a_group(self):
        hi = cmds.polySphere(name="seat", sx=30, sy=30)[0]
        lo = cmds.polySphere(name="seatLow", sx=8, sy=8)[0]
        group = mtk.LodUtils.create_group([hi, lo], name="seat")
        self.assertEqual(
            [p.rsplit("|", 1)[-1] for p in cmds.listRelatives(group, children=True)],
            ["seat_LOD0", "seat_LOD1"],
        )
        self.assertEqual(cmds.getAttr(f"{group}.percentageThreshold")[0][0], 50.0)

    def test_the_group_takes_the_base_its_first_level_held(self):
        """``seat`` becomes ``seat_LOD0`` first, so the group is ``seat``, not
        ``seat1`` (2026-11-10 review)."""
        hi = cmds.polySphere(name="seat", sx=30, sy=30)[0]
        lo = cmds.polySphere(name="seatLow", sx=8, sy=8)[0]
        group = mtk.LodUtils.create_group([hi, lo])
        self.assertEqual(group, "|seat")

    def test_a_level_away_from_lod0_is_noted_not_blocked(self):
        """Each level's world box is read: one that moved pops at its switch."""
        hi = cmds.polySphere(name="seat", sx=30, sy=30)[0]
        lo = cmds.polySphere(name="seatLow", sx=8, sy=8)[0]
        group = mtk.LodUtils.create_group([hi, lo])
        (read,) = mtk.LodUtils.groups([group])
        self.assertEqual((read["issues"], read["notes"]), ([], []))
        cmds.move(5, 0, 0, f"{group}|seat_LOD1", relative=True)
        (read,) = mtk.LodUtils.groups([group])
        self.assertEqual(read["issues"], [])
        self.assertIn("LOD1", " ".join(read["notes"]))

    def test_maya_generate_lod_meshes_containers_conform_to_the_convention(self):
        """Maya's own generator: ``LOD_Group_1|LOD_0|wheel``, ``LOD_1|wheel``."""
        group = cmds.createNode("lodGroup", name="LOD_Group_1")
        for index, segments in enumerate((24, 8)):
            container = cmds.createNode("transform", name=f"LOD_{index}", parent=group)
            wheel = cmds.polyTorus(name="wheel", sx=segments, sy=segments)[0]
            cmds.parent(wheel, container)
        (before,) = mtk.LodUtils.groups([group])
        self.assertEqual(before["form"], "containers")
        mtk.LodUtils.conform([group])
        self.assertEqual(
            sorted(c.rsplit("|", 1)[-1] for c in cmds.listRelatives(group, children=True)),
            ["wheel_LOD0", "wheel_LOD1"],
        )
        (after,) = mtk.LodUtils.groups([group])
        self.assertEqual((after["form"], after["issues"]), ("names", []))
        # The container note is gone; a lodGroup as Maya makes it switches by distance.
        self.assertEqual(len(after["notes"]), 1, after["notes"])
        self.assertIn("camera distance", after["notes"][0])


class TestTheRowsAPanelReads(MayaTkTestCase):
    """``groups`` lists each group with what a panel shows and acts on: its
    node and its levels' (as Maya passes them: paths), each level's triangles
    and the switch heights."""

    def _heights(self, group):
        return [round(h, 6) for h in mtk.LodUtils.groups([group])[0]["heights"]]

    def test_a_group_is_listed_with_its_nodes_triangles_and_heights(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        (group,) = mtk.LodUtils.generate([sphere])
        (row,) = mtk.LodUtils.groups([group])
        levels = cmds.listRelatives(group, children=True, fullPath=True)
        self.assertEqual(row["node"], group)
        self.assertEqual(row["nodes"], levels)
        self.assertEqual(row["triangles"], [_tris(p) for p in levels])
        self.assertEqual(row["heights"], [0.5, 0.25, 0.0])

    def test_levels_at_the_scene_root_have_no_node_and_no_heights(self):
        cmds.polySphere(name="seat_LOD0", sx=30, sy=30)
        cmds.polySphere(name="seat_LOD1", sx=8, sy=8)
        (row,) = mtk.LodUtils.groups()
        self.assertIsNone(row["node"])
        self.assertEqual(row["nodes"], ["|seat_LOD0", "|seat_LOD1"])
        self.assertEqual(row["heights"], [])

    def test_setting_the_heights_is_one_undo_step(self):
        sphere = cmds.polySphere(name="ball", sx=40, sy=40)[0]
        (group,) = mtk.LodUtils.generate([sphere])
        cmds.undoInfo(state=True)
        cmds.flushUndo()
        mtk.LodUtils.set_heights(group, [0.8, 0.3, 0.0])
        self.assertEqual(self._heights(group), [0.8, 0.3, 0.0])
        cmds.undo()
        self.assertEqual(self._heights(group), [0.5, 0.25, 0.0])

    def test_a_group_switching_by_distance_says_so_until_its_heights_are_set(self):
        group = cmds.createNode("lodGroup", name="seat")  # Maya's own default: by distance
        for index, segments in enumerate((30, 8)):
            cmds.parent(cmds.polySphere(name=f"seat_LOD{index}", sx=segments, sy=segments)[0], group)
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["issues"], [])
        self.assertIn("camera distance", " ".join(row["notes"]))
        mtk.LodUtils.set_heights(row["node"], [0.6, 0.0])
        (row,) = mtk.LodUtils.groups([group])
        self.assertEqual(row["notes"], [])
        self.assertEqual([round(h, 6) for h in row["heights"]], [0.6, 0.0])


if __name__ == "__main__":
    unittest.main(exit=False)
