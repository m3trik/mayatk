# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.core_utils.components module

Tests for Components class functionality including:
- Component index retrieval and type conversion
- Component filtering and queries
- Geometric operations (islands, contiguous edges)
- Distance calculations (closest/furthest vertices)
- Path finding (shortest path, edge loops/rings)
- Normal operations (angles, hardness, averaging)
- Topology modification (bridge)
"""

import math
import os
import unittest
from unittest import mock
from mayatk.core_utils.components import Components

from base_test import MayaTkTestCase
import maya.cmds as cmds
import pythontk as ptk


def looks_unlike(node, original):
    """What *node* no longer shares with *original* (or its surface check): its normals, its hard edges."""
    return Components.compare_surface(node, original, ptk.SurfaceLimits(normals=0.01)).issues


class TestComponents(MayaTkTestCase):
    """Tests for Components class."""

    def setUp(self):
        """Set up test scene with geometry."""
        super().setUp()
        self.cube = cmds.polyCube(name="test_comp_cube")[0]
        self.sphere = cmds.polySphere(name="test_comp_sphere")[0]
        self.plane = cmds.polyPlane(name="test_comp_plane", sx=5, sy=5)[0]

    def tearDown(self):
        """Clean up."""
        for obj in [
            "test_comp_cube",
            "test_comp_sphere",
            "test_comp_plane",
            "test_comp_cube2",
        ]:
            if cmds.objExists(obj):
                cmds.delete(obj)
        super().tearDown()

    # -------------------------------------------------------------------------
    # Basic Component Operations
    # -------------------------------------------------------------------------

    def test_get_component_type(self):
        """Test getting component type."""
        comp = f"{self.cube}.vtx[0]"
        self.assertEqual(Components.get_component_type(comp, "abv"), "vtx")
        self.assertEqual(Components.get_component_type(comp, "full"), "Polygon Vertex")

        comp = f"{self.cube}.e[0]"
        self.assertEqual(Components.get_component_type(comp, "abv"), "e")

    def test_convert_alias(self):
        """Test converting component aliases."""
        self.assertEqual(Components.convert_alias("vertex", "abv"), "vtx")
        self.assertEqual(Components.convert_alias("e", "full"), "Polygon Edge")
        self.assertEqual(Components.convert_alias(31, "abv"), "vtx")

    def test_convert_component_type(self):
        """Test converting between component types."""
        # Vertex to Edge
        vtx = f"{self.cube}.vtx[0]"
        edges = Components.convert_component_type(vtx, "edge", flatten=True)
        self.assertTrue(len(edges) > 0)
        self.assertTrue("e[" in str(edges[0]))

    def test_get_component_index(self):
        """Test getting component indices."""
        # Single
        idx = Components.get_component_index(f"{self.cube}.vtx[5]")
        self.assertEqual(idx, 5)

        # List
        indices = Components.get_component_index(
            [f"{self.cube}.vtx[1]", f"{self.cube}.vtx[3]"]
        )
        self.assertEqual(sorted(indices), [1, 3])

    def test_convert_int_to_component(self):
        """Test converting integers to components."""
        comps = Components.convert_int_to_component(
            self.cube, [0, 1], "vtx", flatten=True
        )
        self.assertEqual(len(comps), 2)
        self.assertTrue("vtx[0]" in str(comps[0]) or "vtx[0]" in str(comps[1]))

    def test_filter_components(self):
        """Test filtering components."""
        all_vtx = f"{self.cube}.vtx[:]"
        inc = f"{self.cube}.vtx[0:1]"
        exc = f"{self.cube}.vtx[1]"

        # Include 0, 1. Exclude 1. Result should be 0.
        res = Components.filter_components(all_vtx, inc=inc, exc=exc, flatten=True)
        self.assertEqual(len(res), 1)
        self.assertTrue("vtx[0]" in str(res[0]))

    def test_get_components(self):
        """Test getting components from object."""
        vtxs = Components.get_components(self.cube, "vtx", flatten=True)
        self.assertEqual(len(vtxs), 8)  # Cube has 8 vertices

    def test_map_components_to_objects(self):
        """Test mapping components to objects."""
        comps = [f"{self.cube}.vtx[0]", f"{self.sphere}.vtx[0]"]
        mapping = Components.map_components_to_objects(comps)

        # Keys are likely shape names
        keys = list(mapping.keys())
        self.assertTrue(any("test_comp_cube" in k for k in keys))
        self.assertTrue(any("test_comp_sphere" in k for k in keys))

        # Check content
        cube_key = next(k for k in keys if "test_comp_cube" in k)
        self.assertEqual(len(mapping[cube_key]), 1)

    def test_map_components_to_objects_multiple_per_object(self):
        """Test mapping multiple components from same object."""
        comps = [f"{self.cube}.vtx[0]", f"{self.cube}.vtx[1]", f"{self.cube}.vtx[2]"]
        mapping = Components.map_components_to_objects(comps)

        # Should have one key (cube shape)
        self.assertEqual(len(mapping), 1)

        # That key should have 3 components
        cube_key = list(mapping.keys())[0]
        self.assertEqual(len(mapping[cube_key]), 3)

    def test_map_components_to_objects_empty(self):
        """Test mapping empty component list."""
        mapping = Components.map_components_to_objects([])
        self.assertEqual(mapping, {})

    def test_map_components_to_objects_collision_keys_stay_unambiguous(self):
        """Same-leaf-name objects must land in SEPARATE, cmds-safe groups.

        Keys used to be leaf names, which merged two ``pCube1``s (under
        different parents) into ONE group — breaking every per-object consumer
        (``polyBevel3`` refuses multi-object component lists outright, and the
        tentacle normals.b000/b001 ``polyOptions(key)`` crash came from the
        ambiguous key). Keys are now the node strings as ``cmds.ls``
        disambiguates them: one key per real object, directly usable in cmds.
        """
        c1 = cmds.polyCube(name="pCube1")[0]
        cmds.group(c1, name="grp1")
        c2 = cmds.polyCube(name="pCube1")[0]
        cmds.group(c2, name="grp2")

        edges = cmds.ls("grp1|pCube1.e[0:3]", "grp2|pCube1.e[0:3]", flatten=True)
        mapping = Components.map_components_to_objects(edges)

        # One group per real object — never merged by the shared leaf name.
        self.assertEqual(len(mapping), 2)
        for key, components in mapping.items():
            # The key is unambiguous and feeds a Maya cmd directly.
            self.assertEqual(len(cmds.ls(key)), 1)
            cmds.polyOptions(key, se=True)  # must not raise
            # Every component in the group belongs to the key's object
            # (objectsOnly resolves to the SHAPE; its path sits under the
            # key's transform).
            owners = cmds.ls(components, objectsOnly=True, long=True) or []
            key_long = cmds.ls(key, long=True)[0]
            self.assertEqual(len(owners), 1)
            self.assertTrue(owners[0].startswith(key_long))

    # -------------------------------------------------------------------------
    # Geometric Operations
    # -------------------------------------------------------------------------

    def test_get_contiguous_edges(self):
        """Test getting contiguous edges."""
        # Select two edges that share a vertex
        vtx = f"{self.plane}.vtx[0]"
        edges = cmds.polyListComponentConversion(vtx, toEdge=True)
        edges = cmds.ls(edges, flatten=True)

        groups = Components.get_contiguous_edges(edges)
        self.assertEqual(
            len(groups), 1
        )  # Should be one group since they share a vertex

    def test_get_contiguous_islands(self):
        """Test getting contiguous face islands."""
        # Select two disjoint faces
        f1 = f"{self.plane}.f[0]"
        f2 = f"{self.plane}.f[24]"  # Far corner

        islands = Components.get_contiguous_islands([f1, f2])
        self.assertEqual(len(islands), 2)

        # Select two adjacent faces
        f3 = f"{self.plane}.f[1]"
        islands = Components.get_contiguous_islands([f1, f3])
        self.assertEqual(len(islands), 1)

    def test_get_components_preserves_namespace(self):
        """Namespaced face strings must round-trip through get_components.

        Regression: shape-prefix substitution stripped the namespace, so
        ``ns1:cubeA.f[1]`` became ``cubeAShape.f[1]`` — silently empty, or
        worse, pointing at a same-name root-namespace object.
        """
        if not cmds.namespace(exists="ns_test"):
            cmds.namespace(add="ns_test")
        cmds.namespace(set="ns_test")
        ns_cube = cmds.polyCube(name="nscube", ch=False)[0]
        cmds.namespace(set=":")

        try:
            seed = f"{ns_cube}.f[1]"
            result = Components.get_components(
                [seed], component_type="faces", flatten=True
            )
            self.assertTrue(result, "namespaced face dropped by get_components")
            for f in result:
                self.assertIn("ns_test:", f, f"namespace stripped from {f!r}")
        finally:
            cmds.delete(ns_cube)
            if cmds.namespace(exists="ns_test"):
                cmds.namespace(removeNamespace="ns_test", mergeNamespaceWithRoot=True)

    def test_get_faces_with_similar_normals_multi_object(self):
        """Multi-object face input must consider faces on every transform.

        Regression: the helper used to capture only the first face's transform,
        so faces selected on a second object were silently ignored.
        """
        c2 = cmds.polyCube(name="test_comp_cube2", ch=False)[0]
        cmds.move(5, 0, 0, c2)

        seed_a = f"{self.cube}.f[1]"  # +Y face on cubeA
        seed_b = f"{c2}.f[1]"  # +Y face on cubeB
        seeds = cmds.ls([seed_a, seed_b], flatten=True)

        result = Components.get_faces_with_similar_normals(
            seeds, range_x=0.1, range_y=0.1, range_z=0.1
        )

        # Strip shape suffix so the assertion is form-agnostic.
        contributors = {
            f.split(".")[0].split("|")[-1].removesuffix("Shape") for f in result
        }
        self.assertIn("test_comp_cube", contributors)
        self.assertIn("test_comp_cube2", contributors)
        # Each cube has one +Y face, so exactly two matches expected.
        self.assertEqual(len(result), 2)

    def test_get_islands(self):
        """Test getting islands from object."""
        # Create combined object with 2 shells
        c2 = cmds.polyCube(name="test_comp_cube2")[0]
        cmds.move(5, 0, 0, c2)
        combined = cmds.polyUnite(self.cube, c2, ch=False)[0]

        islands = list(Components.get_islands(combined))
        self.assertEqual(len(islands), 2)

        cmds.delete(combined)

    def test_get_border_components(self):
        """Test getting border components."""
        # Plane has border edges
        borders = Components.get_border_components(
            f"{self.plane}.e[:]", returned_type="str"
        )
        self.assertTrue(len(borders) > 0)

        # Cube has no border edges (closed manifold)
        borders_cube = Components.get_border_components(
            f"{self.cube}.e[:]", returned_type="str"
        )
        self.assertEqual(len(borders_cube), 0)

    # -------------------------------------------------------------------------
    # Distance & Location
    # -------------------------------------------------------------------------

    def test_get_furthest_vertices(self):
        """Test getting furthest vertices."""
        # Cube corners are furthest
        v1, v2 = Components.get_furthest_vertices(
            f"{self.cube}.vtx[:]", f"{self.cube}.vtx[:]"
        )
        p1 = cmds.pointPosition(v1)
        p2 = cmds.pointPosition(v2)
        dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(p1, p2)))
        self.assertAlmostEqual(dist, 1.732, places=2)

    def test_get_closest_verts(self):
        """Test getting closest vertices between sets."""
        # Create another cube near the first
        c2 = cmds.polyCube()[0]
        cmds.move(2, 0, 0, c2)

        pairs = Components.get_closest_verts(f"{self.cube}.vtx[:]", f"{c2}.vtx[:]")
        self.assertTrue(len(pairs) > 0)

        v1, v2 = pairs[0]
        p1 = cmds.pointPosition(v1)
        p2 = cmds.pointPosition(v2)
        dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(p1, p2)))
        self.assertAlmostEqual(dist, 1.0, places=2)

        cmds.delete(c2)

    def test_get_closest_vertex(self):
        """Test getting closest vertex on object."""
        res = Components.get_closest_vertex(f"{self.sphere}.vtx[0]", self.cube)
        self.assertIsInstance(res, dict)
        self.assertEqual(len(res), 1)

    def test_get_closest_vertex_on_transformed_object(self):
        """Regression: the closestPointOnMesh probe never connected the
        target's worldMatrix to inputMatrix, so WORLD-space query positions
        were interpreted in the target's LOCAL space — on a transformed
        target the returned vertex was wrong (probe-verified: a box at x=10
        rotated 180° about Y returned its FAR side, world x=12, instead of
        the near side at x=8)."""
        query_obj = cmds.polyCube(w=0.1, h=0.1, d=0.1)[0]  # at origin
        target = cmds.polyCube(w=4, h=1, d=1)[0]
        cmds.xform(target, ws=True, t=(10, 0, 0), ro=(0, 180, 0))

        res = Components.get_closest_vertex(f"{query_obj}.vtx[0]", target)
        self.assertEqual(len(res), 1)
        v2 = next(iter(res.values()))
        x = cmds.pointPosition(str(v2), world=True)[0]
        self.assertLess(
            x, 10.0, f"returned far-side vertex (world x={x:.2f}, near side is 8)"
        )
        cmds.delete(query_obj, target)

    def test_get_vertices_within_threshold(self):
        """Test getting vertices within threshold."""
        inside, outside = Components.get_vertices_within_threshold(
            f"{self.plane}.vtx[0]", 0.5
        )
        self.assertTrue(len(inside) >= 1)
        self.assertTrue(len(outside) > 0)

    # -------------------------------------------------------------------------
    # Path Finding
    # -------------------------------------------------------------------------

    def test_get_shortest_path(self):
        """Test shortest path."""
        path = Components.get_shortest_path(
            [f"{self.plane}.vtx[0]", f"{self.plane}.vtx[35]"], flatten=True
        )
        self.assertTrue(len(path) > 2)

        # Check if start/end are in path (checking string representation for shape name)
        path_strs = [str(p) for p in path]
        self.assertTrue(
            any("test_comp_plane" in p and "vtx[0]" in p for p in path_strs)
        )

    def test_get_edge_path(self):
        """Test edge loops and rings."""
        edge = f"{self.sphere}.e[200]"  # Random edge

        loop = Components.get_edge_path(edge, "edgeLoop")
        self.assertTrue(len(loop) > 1)

        ring = Components.get_edge_path(edge, "edgeRing")
        self.assertTrue(len(ring) > 1)

    # -------------------------------------------------------------------------
    # Normals
    # -------------------------------------------------------------------------

    def test_get_normal(self):
        """Test getting face normal."""
        normal = Components.get_normal(f"{self.cube}.f[0]")
        self.assertEqual(len(normal), 3)

    def test_get_normal_angle(self):
        """Test getting normal angle."""
        angle = Components.get_normal_angle(f"{self.cube}.e[0]")
        # Returns float for single edge
        self.assertAlmostEqual(angle, 90.0, places=1)

    def test_get_edges_by_normal_angle(self):
        """Test filtering edges by normal angle."""
        hard_edges = Components.get_edges_by_normal_angle(self.cube, 80, 100)
        self.assertTrue(len(hard_edges) > 0)

        soft_edges = Components.get_edges_by_normal_angle(self.cube, 0, 10)
        self.assertEqual(len(soft_edges), 0)

    def test_get_edges_by_normal_angle_bound_matches_true_angle_after_freeze(self):
        """A range bound equal to a mesh's true edge angle must include those
        edges despite sub-ulp normal drift.

        Same defect family as the set_edge_hardness threshold bug: after a
        transform+freeze a cube's real 90° edges measure 89.9999…°, so a strict
        bound of 90 (as the Select-Edges-By-Angle / UV-cut tools pass) would
        silently drop them. The tolerance on both range ends keeps them in.
        """
        cmds.rotate(37, 12, 5, self.cube)
        cmds.makeIdentity(self.cube, apply=True, t=True, r=True, s=True)

        # Confirm the drift is present (some edges now measure just under 90).
        _, angles = Components.get_edges_by_normal_angle(
            self.cube, 0, 180, return_angles=True
        )
        self.assertTrue(any(a < 90.0 for a in angles.values()))

        # A bound of exactly 90 must still catch all 12 right-angle edges.
        hard_edges = Components.get_edges_by_normal_angle(self.cube, 90, 180)
        self.assertEqual(len(hard_edges), 12)

    def test_get_edges_by_normal_angle_return_angles(self):
        """Test return_angles parameter returns edges and angle dict."""
        result = Components.get_edges_by_normal_angle(
            self.cube, 80, 100, return_angles=True
        )

        # Should return a tuple
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 2)

        edges, angles = result
        # Edges should be a list
        self.assertIsInstance(edges, list)
        self.assertTrue(len(edges) > 0)

        # Angles should be a dict mapping edge names (strings) to floats
        self.assertIsInstance(angles, dict)
        for edge_name, angle in angles.items():
            self.assertIsInstance(edge_name, str)
            self.assertIsInstance(angle, float)
            # All edges in a cube have 90 degree angles
            self.assertAlmostEqual(angle, 90.0, places=1)

        # The filtered edges should have their names in the angles dict
        for edge in edges:
            self.assertIn(edge, angles)
            self.assertTrue(80 <= angles[edge] <= 100)

    def test_set_edge_hardness(self):
        """Test setting edge hardness based on angle threshold."""
        # Cube has all 90-degree edges, set threshold at 45 degrees
        # All edges should get upper_hardness since 90 > 45
        Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180
        )

        # Verify the cube still exists and is valid
        self.assertTrue(cmds.objExists(self.cube))

    def test_set_edge_hardness_threshold_matches_true_angle_after_freeze(self):
        """A threshold equal to a mesh's true edge angle must classify those
        edges as "upper".

        Bug: after a transform+freeze the world-space face normals drift by a
        few sub-ulp, so a cube's real 90° edges measure 89.9999…°. With a strict
        `>=` boundary a threshold of 90 missed them — the user had to dial in 89
        to restore the cube's default hard normals, which is unintuitive.
        Fixed: 2026-07-08 (boundary nudged down by Components._ANGLE_MATCH_EPS).
        """
        import maya.api.OpenMaya as om

        # Reproduce the drift: an ordinary rotate + freeze-transform.
        cmds.rotate(37, 12, 5, self.cube)
        cmds.makeIdentity(self.cube, apply=True, t=True, r=True, s=True)

        # Sanity: some edges now measure just under 90° (this is the drift that
        # defeated a strict comparison).
        _, edge_angles = Components.get_edges_by_normal_angle(
            self.cube, 0, 180, return_angles=True
        )
        self.assertTrue(
            any(a < 90.0 for a in edge_angles.values()),
            "fixture did not reproduce sub-90° normal drift",
        )

        # "Set normals by angle" intent: harden >= threshold, soften < threshold.
        # At threshold 90 every cube edge should harden and none should soften.
        Components.set_edge_hardness(
            self.cube, 90, upper_hardness=0, lower_hardness=180
        )

        sel = om.MSelectionList()
        sel.add(self.cube)
        dag = sel.getDagPath(0)
        edge_iter = om.MItMeshEdge(dag)
        soft = []
        while not edge_iter.isDone():
            if edge_iter.isSmooth:
                soft.append(edge_iter.index())
            edge_iter.next()
        self.assertEqual(
            soft,
            [],
            f"edges {soft} were softened at threshold 90 — a 90° edge must "
            f"classify as 'upper' (>= threshold), not 'lower'",
        )

    def test_set_edge_hardness_no_values(self):
        """Test set_edge_hardness early exit when no hardness values provided."""
        # Should not raise, just return early
        Components.set_edge_hardness(self.cube, 45)

    def test_set_edge_hardness_upper_only(self):
        """Test setting only upper hardness."""
        Components.set_edge_hardness(self.cube, 45, upper_hardness=0)
        self.assertTrue(cmds.objExists(self.cube))

    def test_set_edge_hardness_lower_only(self):
        """Test setting only lower hardness."""
        Components.set_edge_hardness(self.cube, 45, lower_hardness=180)
        self.assertTrue(cmds.objExists(self.cube))

    def test_set_edge_hardness_unlocks_normals_when_requested(self):
        """Locked vertex normals block polySoftEdge from updating shading.

        Repro: FIRE_ASSETS_module.ma — meshes round-tripped through Marmoset
        had 100% of vertex normals locked, so set_edge_hardness flipped the
        edge hard/soft flag but the visible smoothing did not change.
        Fix: opt-in `unlock_normals=True` unlocks before applying hardness.
        """
        # Lock all vertex normals to simulate an imported asset
        cmds.polyNormalPerVertex(self.cube + ".vtx[*]", freezeNormal=True)
        locked_before = cmds.polyNormalPerVertex(
            self.cube + ".vtx[*]", q=True, freezeNormal=True
        )
        self.assertTrue(all(locked_before), "setup: normals should be locked")

        Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=True
        )

        locked_after = cmds.polyNormalPerVertex(
            self.cube + ".vtx[*]", q=True, freezeNormal=True
        )
        self.assertFalse(
            any(locked_after),
            "unlock_normals=True should leave all vertex normals unlocked",
        )

    def test_set_edge_hardness_preserves_lock_when_not_requested(self):
        """Default behavior must leave existing locked normals locked."""
        cmds.polyNormalPerVertex(self.cube + ".vtx[*]", freezeNormal=True)

        Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=False
        )

        locked_after = cmds.polyNormalPerVertex(
            self.cube + ".vtx[*]", q=True, freezeNormal=True
        )
        self.assertTrue(
            all(locked_after),
            "unlock_normals=False must preserve the user's locked normals",
        )

    def test_set_edge_hardness_aborts_and_returns_locked_objects(self):
        """unlock_normals=False on a mesh with locked normals must abort and
        return the offending object(s) so the UI can warn the user — locked
        normals silently block polySoftEdge, so applying hardness would no-op.
        """
        cmds.polyNormalPerVertex(self.cube + ".vtx[*]", freezeNormal=True)

        result = Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=False
        )

        self.assertTrue(result, "locked normals must be reported, not silently skipped")
        self.assertTrue(
            any("test_comp_cube" in p for p in result),
            "the returned paths must identify the blocked object",
        )
        # Normals must remain locked — the operation was aborted before edits.
        self.assertTrue(
            all(
                cmds.polyNormalPerVertex(
                    self.cube + ".vtx[*]", q=True, freezeNormal=True
                )
            ),
            "an aborted run must not touch the mesh",
        )

    def test_set_edge_hardness_detects_locked_across_name_collision(self):
        """Two objects sharing a leaf name merge into one
        map_components_to_objects key. The guard must check *every* object the
        key fronts — locking only the collided sibling must still be detected,
        not silently skipped because the first-resolved object was clean.
        """
        cmds.group(cmds.polyCube(name="dup_norm_cube")[0], name="grpA")
        cmds.group(cmds.polyCube(name="dup_norm_cube")[0], name="grpB")
        # Lock only the second cube's normals.
        cmds.polyNormalPerVertex("grpB|dup_norm_cube.vtx[*]", freezeNormal=True)

        result = Components.set_edge_hardness(
            ["grpA|dup_norm_cube", "grpB|dup_norm_cube"],
            45,
            upper_hardness=0,
            lower_hardness=180,
            unlock_normals=False,
        )
        self.assertTrue(
            any("grpB" in p for p in result),
            "the locked collided sibling must be reported, not silently skipped",
        )

    def test_set_edge_hardness_returns_empty_on_clean_mesh(self):
        """A mesh without locked normals proceeds and returns an empty list."""
        result = Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=False
        )
        self.assertEqual(result, [], "an unblocked run must report nothing skipped")

    def test_set_edge_hardness_unlock_requested_returns_empty(self):
        """unlock_normals=True bypasses the guard even when normals are locked."""
        cmds.polyNormalPerVertex(self.cube + ".vtx[*]", freezeNormal=True)

        result = Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=True
        )
        self.assertEqual(result, [], "unlocking opt-in must not report a block")

    def test_set_edge_hardness_no_values_returns_empty(self):
        """The no-hardness early exit returns an empty list (not None)."""
        self.assertEqual(Components.set_edge_hardness(self.cube, 45), [])

    def test_set_edge_hardness_restores_selection(self):
        """polySoftEdge selects the affected edges as a side-effect — the
        helper must restore the caller's selection so HUD/component-count
        consumers don't see thousands of accidentally-selected edges.
        """
        cmds.select(self.cube, replace=True)
        original = cmds.ls(sl=True, long=True)

        Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=True
        )

        restored = cmds.ls(sl=True, long=True) or []
        self.assertEqual(
            restored, original, "selection must be restored to the caller's state"
        )

    def test_set_edge_hardness_resets_locked_normal_values(self):
        """unlock_normals=True must also reset normal *values* — not just the
        lock flag — so polySoftEdge can drive visible shading.

        Repro: Marmoset-exported meshes have per-face-aligned normals BAKED
        and LOCKED. Unlocking alone keeps the baked values (Maya treats them
        as user-set), so polySoftEdge flips the soft flag but shading still
        looks set-to-face.
        """
        # Force per-face-aligned baked normals (simulates FBX-import state)
        cmds.polySetToFaceNormal(self.cube)
        cmds.polyNormalPerVertex(self.cube + ".vtx[*]", freezeNormal=True)

        Components.set_edge_hardness(
            self.cube, 45, upper_hardness=0, lower_hardness=180, unlock_normals=True
        )

        # All cube edges are 90° (>= threshold 45) → hardened → adjacent
        # verts SHOULD stay face-aligned, so this cube is the wrong fixture
        # for "smoothing happened." Instead, run a soften-everything pass:
        Components.set_edge_hardness(
            self.cube, 180, upper_hardness=180, lower_hardness=180, unlock_normals=True
        )

        # After full soften, the cube's 8 corners should each have a single
        # averaged normal (NOT face-aligned). Check vert 0:
        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(self.cube)
        dag = sel.getDagPath(0)
        mesh = om.MFnMesh(dag)
        # Vertex 0 sits at a cube corner; with all edges soft, its normal
        # should be the average of three face normals — pointing roughly
        # toward (±1,±1,±1)/sqrt(3). Definitely not axis-aligned.
        face_normals = []
        for f in range(mesh.numPolygons):
            face_normals.append(mesh.getPolygonNormal(f, om.MSpace.kObject))
        vert_iter = om.MItMeshVertex(dag)
        while not vert_iter.isDone():
            if vert_iter.index() == 0:
                vn = vert_iter.getNormal(om.MSpace.kObject)
                axis_aligned = (
                    (abs(vn.x) > 0.99 and abs(vn.y) < 0.01 and abs(vn.z) < 0.01)
                    or (abs(vn.y) > 0.99 and abs(vn.x) < 0.01 and abs(vn.z) < 0.01)
                    or (abs(vn.z) > 0.99 and abs(vn.x) < 0.01 and abs(vn.y) < 0.01)
                )
                self.assertFalse(
                    axis_aligned,
                    f"vertex 0 normal {vn} is still axis-aligned — values "
                    f"were not recomputed despite unlock_normals=True",
                )
                break
            vert_iter.next()

    @staticmethod
    def _soft_looking(node):
        """The edges of *node* whose two faces share their normal at both ends."""
        import maya.api.OpenMaya as om

        dag = om.MSelectionList().add(node).getDagPath(0)
        mesh, edge, soft = om.MFnMesh(dag), om.MItMeshEdge(dag), set()
        while not edge.isDone():
            faces = edge.getConnectedFaces()
            if len(faces) == 2 and all(
                mesh.getFaceVertexNormal(faces[0], v).isEquivalent(
                    mesh.getFaceVertexNormal(faces[1], v), 1e-3
                )
                for v in (edge.vertexId(0), edge.vertexId(1))
            ):
                soft.add(edge.index())
            edge.next()
        return soft

    @staticmethod
    def _hard_flagged(node):
        import maya.api.OpenMaya as om

        edge = om.MItMeshEdge(om.MSelectionList().add(node).getDagPath(0))
        hard = set()
        while not edge.isDone():
            if not edge.isSmooth:
                hard.add(edge.index())
            edge.next()
        return hard

    def _soft_sphere(self):
        """A smooth sphere: 180 edges, of which 30 and 31 share a vertex."""
        ball = cmds.polySphere(sx=12, sy=8, ch=False, name="hardnessBall")[0]
        cmds.polySoftEdge(ball, angle=180, ch=False)
        return ball

    def test_set_edge_hardness_leaves_the_unselected_edges(self):
        """Selected edges alone are set, "Unlock Normals" on (the panel's default).

        Bug: the unlock reset the whole mesh to face normals, which hardens every
        edge, and only the selected ones were then set.
        """
        for unlock in (True, False):
            with self.subTest(unlock_normals=unlock):
                ball = self._soft_sphere()
                cmds.select(f"{ball}.e[30:31]", replace=True)
                Components.set_edge_hardness(None, 5, 0, 180, unlock_normals=unlock)
                self.assertEqual(self._hard_flagged(ball), {30, 31})

    def test_set_edge_hardness_unlocks_only_around_the_selected_edges(self):
        """A mesh as FBX imports it: every normal locked and looking smooth, every
        edge flagged hard under them. The other edges keep their look, and the
        normals away from the selection their lock."""
        ball = self._soft_sphere()
        cmds.polyNormalPerVertex(f"{ball}.vtx[*]", freezeNormal=True)
        cmds.polySoftEdge(ball, angle=0, ch=False)
        looked_soft = self._soft_looking(ball)
        self.assertEqual(len(looked_soft), 180, "setup: every edge looks soft")
        self.assertEqual(len(self._hard_flagged(ball)), 180, "setup: all flagged hard")

        cmds.select(f"{ball}.e[30:31]", replace=True)
        Components.set_edge_hardness(None, 5, 0, 180, unlock_normals=True)

        # A hard line splits the shading where it passes through a vertex.
        self.assertEqual(looked_soft - self._soft_looking(ball), {30, 31})
        touched = set(
            cmds.ls(
                cmds.polyListComponentConversion(f"{ball}.e[30:31]", toVertex=True),
                flatten=True,
            )
        )
        for vertex in cmds.ls(f"{ball}.vtx[*]", flatten=True):
            locked = cmds.polyNormalPerVertex(vertex, q=True, freezeNormal=True)
            self.assertEqual(any(locked), vertex not in touched, vertex)

    def test_set_edge_hardness_leaves_a_disabled_bucket(self):
        """``None`` leaves that bucket's edges as they are, unlocking or not."""
        Components.set_edge_softness(self.cube, soft=True)
        Components.set_edge_hardness(
            self.cube, 45, None, lower_hardness=0, unlock_normals=True
        )
        self.assertEqual(self._hard_flagged(self.cube), set())

    def test_set_edge_hardness_is_not_blocked_by_a_lock_elsewhere(self):
        """A locked normal blocks only the edges at its own vertex."""
        ball = self._soft_sphere()
        cmds.polyNormalPerVertex(f"{ball}.vtx[80]", freezeNormal=True)
        blocked = Components.set_edge_hardness(f"{ball}.e[30:31]", 5, 0, 180)
        self.assertEqual(blocked, [])
        self.assertEqual(self._hard_flagged(ball), {30, 31})

    def test_average_normals_leaves_the_unselected_edges(self):
        """Selected edges alone are softened, by UV shell or not."""
        for by_uv_shell in (False, True):
            with self.subTest(by_uv_shell=by_uv_shell):
                ball = self._soft_sphere()
                cmds.polySoftEdge(ball, angle=0, ch=False)
                cmds.select(f"{ball}.e[30:31]", replace=True)
                Components.average_normals(None, by_uv_shell=by_uv_shell)
                self.assertEqual(
                    set(range(180)) - self._hard_flagged(ball), {30, 31}
                )

    def test_average_normals(self):
        """Test averaging normals."""
        Components.average_normals(self.cube)
        pass

    def test_transfer_normals_basic(self):
        """Test transferring normals from source to target mesh.

        Bug: cmds.ls(objects, type='mesh') filtered out transform nodes,
        so the function always raised ValueError. Also, polySoftEdge at
        the end overwrote the transferred normals and the tentacle call
        site passed args incorrectly.
        Fixed: 2026-02-27
        """
        # Create two cubes at the same position (same topology)
        source = cmds.polyCube(name="src_cube")[0]
        target = cmds.polyCube(name="tgt_cube")[0]

        # Rotate source so its normals differ from target
        cmds.rotate(45, 0, 0, source)
        cmds.makeIdentity(source, apply=True, t=1, r=1, s=1, n=0)

        # Get target normals before transfer
        before = [
            cmds.polyNormalPerVertex(f"{target}.vtx[{i}]", q=True, xyz=True)
            for i in range(cmds.polyEvaluate(target, vertex=True))
        ]

        # Transfer normals using transform nodes (the typical user workflow)
        Components.transfer_normals([source, target])

        # Get target normals after transfer
        after = [
            cmds.polyNormalPerVertex(f"{target}.vtx[{i}]", q=True, xyz=True)
            for i in range(cmds.polyEvaluate(target, vertex=True))
        ]

        # Normals should have changed
        changed = any(
            any(abs(a - b) > 0.01 for a, b in zip(bv, av))
            for bv, av in zip(before, after)
        )
        self.assertTrue(changed, "Normals did not change after transfer")

    def test_transfer_normals_rejects_non_mesh(self):
        """Test that transfer_normals raises for non-mesh objects."""
        grp1 = cmds.group(empty=True, name="empty_grp1")
        grp2 = cmds.group(empty=True, name="empty_grp2")
        with self.assertRaises(ValueError):
            Components.transfer_normals([grp1, grp2])

    def test_transfer_normals_of_one_mesh_asks_for_a_source_and_a_target(self):
        """The panel shows this error as it is: one mesh selected must read as a
        missing target, not as a mesh that is not polygonal."""
        cube = cmds.polyCube(name="lone_cube")[0]
        with self.assertRaises(ValueError) as caught:
            Components.transfer_normals([cube])
        self.assertEqual(
            str(caught.exception),
            "Transfer needs a source mesh and one or more target meshes.",
        )

    # -------------------------------------------------------------------------
    # Crease
    # -------------------------------------------------------------------------

    def test_transfer_creased_edges_copies_values(self):
        """Crease values on source edges replicate at matching edge ids on the target."""
        src = cmds.polyCube(name="crease_src")[0]
        tgt = cmds.polyCube(name="crease_tgt")[0]
        try:
            cmds.polyCrease([f"{src}.e[0]", f"{src}.e[3]"], value=5.0)
            cmds.polyCrease(f"{src}.e[7]", value=2.5)

            Components.transfer_creased_edges(src, tgt)

            tgt_values = cmds.polyCrease(f"{tgt}.e[*]", query=True, value=True)
            self.assertEqual(tgt_values[0], 5.0)
            self.assertEqual(tgt_values[3], 5.0)
            self.assertEqual(tgt_values[7], 2.5)
            # Untouched edges remain at the default (-1.0).
            self.assertEqual(tgt_values[1], -1.0)
        finally:
            for n in (src, tgt):
                if cmds.objExists(n):
                    cmds.delete(n)

    def test_transfer_creased_edges_handles_uncreased_source(self):
        """A source with no polyCrease history is a no-op, not an error."""
        src = cmds.polyCube(name="crease_clean_src")[0]
        tgt = cmds.polyCube(name="crease_clean_tgt")[0]
        try:
            Components.transfer_creased_edges(src, tgt)
        finally:
            for n in (src, tgt):
                if cmds.objExists(n):
                    cmds.delete(n)

    # -------------------------------------------------------------------------
    # Topology
    # -------------------------------------------------------------------------

    def test_bridge_connected_edges(self):
        """Test bridging connected edges."""
        try:
            Components.bridge_connected_edges(
                [f"{self.plane}.e[0]", f"{self.plane}.e[1]"]
            )
            self.assertTrue(cmds.polyEvaluate(self.plane, face=True) > 25)
        except Exception as e:
            print(f"Bridge failed: {e}")


class TestComponentsEdgeCases(MayaTkTestCase):
    """Edge case tests for Components class."""

    def test_get_components_empty_object(self):
        """Test getting components from object with no geometry."""
        empty_group = cmds.group(empty=True, name="test_empty_group")
        try:
            result = Components.get_components(empty_group, "vertex")
            self.assertTrue(not result)
        finally:
            if cmds.objExists("test_empty_group"):
                cmds.delete("test_empty_group")

    def test_filter_components_empty_list(self):
        """Test filtering with empty component list."""
        result = Components.filter_components([])
        self.assertEqual(result, [])

    def test_get_shortest_path_invalid(self):
        """Test shortest path with invalid inputs."""
        cube = cmds.polyCube()[0]
        with self.assertRaises(ValueError):
            Components.get_shortest_path([f"{cube}.vtx[0]"])  # Only 1
        cmds.delete(cube)


class TestMeshTransformResolution(MayaTkTestCase):
    """``get_mesh_transforms`` -- the export-set primitive the bridges resolve through.

    Callers name geometry three ways and all three must land on the same
    answer: the mesh TRANSFORM, in full-path form. A shape-typed query
    (``cmds.ls(type="mesh")``) is the one that used to fall through --
    ``dagObjects`` has nothing to walk below a shape, so a
    transform-typed filter dropped it and the caller silently got an
    empty export set.
    """

    def test_walks_into_non_mesh_parents(self):
        """A locator/group names its mesh DESCENDANTS, not itself."""
        loc = cmds.spaceLocator(name="mtr_loc")[0]
        geo = cmds.parent(cmds.polyCube(name="mtr_geo")[0], loc)[0]
        geo_long = cmds.ls(geo, long=True)[0]

        self.assertEqual(Components.get_mesh_transforms([loc]), [geo_long])

    def test_accepts_mesh_shapes(self):
        """``cmds.ls(type="mesh")`` output resolves to its transform(s)."""
        geo = cmds.polyCube(name="mtr_shape_src")[0]
        geo_long = cmds.ls(geo, long=True)[0]
        shape = cmds.listRelatives(
            geo_long, shapes=True, type="mesh", noIntermediate=True, fullPath=True
        )[0]

        self.assertEqual(Components.get_mesh_transforms([shape]), [geo_long])

    def test_accepts_components(self):
        """A face/vertex selection names the mesh it belongs to."""
        geo = cmds.polyCube(name="mtr_comp_src")[0]
        geo_long = cmds.ls(geo, long=True)[0]

        self.assertEqual(Components.get_mesh_transforms([f"{geo}.f[0]"]), [geo_long])
        self.assertEqual(Components.get_mesh_transforms([f"{geo}.vtx[2]"]), [geo_long])

    def test_non_mesh_input_resolves_empty(self):
        """Nothing to unwrap answers empty rather than raising.

        The scene MUST contain a mesh for this to mean anything. cmds.ls reads
        an empty list as "everything", so an unresolvable input made
        get_mesh_transforms answer with every mesh transform in the scene --
        and every consumer takes that as an export or measure set (the RizomUV
        bridge writes UVs back onto it). Without a mesh present the assertion
        passes vacuously and hides exactly that.
        """
        cmds.group(empty=True, name="mtr_empty_grp")
        cmds.circle(name="mtr_curve")
        bystander = cmds.polyCube(name="mtr_bystander")[0]
        self.assertTrue(
            Components.get_mesh_transforms([bystander]),
            "fixture is broken: the bystander mesh must be resolvable",
        )

        for case in ([], None, ["mtr_empty_grp"], ["mtr_curve"], ["mtr_no_such_node"]):
            self.assertEqual(
                Components.get_mesh_transforms(case),
                [],
                f"{case!r} answered with scene contents instead of nothing",
            )

    def test_instanced_shape_reports_every_transform(self):
        """One shape worn by two transforms is two export targets, not one."""
        base = cmds.polyCube(name="mtr_inst_base")[0]
        inst = cmds.instance(base, name="mtr_inst_copy")[0]
        shape = cmds.listRelatives(
            base, shapes=True, type="mesh", noIntermediate=True, fullPath=True
        )[0]

        resolved = set(Components.get_mesh_transforms([shape]))
        self.assertEqual(
            resolved,
            {cmds.ls(base, long=True)[0], cmds.ls(inst, long=True)[0]},
        )

    def test_a_component_names_the_instance_it_was_picked_on(self):
        """Faces picked on one instance are that instance's, not every wearer's:
        a component's ``objectsOnly`` answer is one instance PATH of the shape."""
        base = cmds.polyCube(name="mtr_pick_base")[0]
        inst = cmds.instance(base, name="mtr_pick_copy")[0]
        self.assertEqual(
            Components.get_mesh_transforms([f"{inst}.f[0:2]"]),
            cmds.ls(inst, long=True),
        )

    def test_group_instanced_subtree_reports_every_path(self):
        """A group instanced under two named parents is two targets, not one.

        ``ls -dagObjects`` names each NODE once, so the second parent's walk
        reached a subtree the first had already listed and its path was
        dropped: selecting both parents resolved a single mesh (measured,
        mayapy 2025). ``-allPaths`` recovers it but also lists instances under
        parents that were NOT named, so one parent must still answer alone.
        """
        geo = cmds.polyCube(name="mtr_grp_geo")[0]
        grp = cmds.group(geo, name="mtr_grp")
        p1 = cmds.ls(cmds.group(grp, name="mtr_grp_p1"), long=True)[0]
        p2 = cmds.ls(cmds.group(empty=True, name="mtr_grp_p2"), long=True)[0]
        cmds.parent(grp, p2, addObject=True)
        leaf = "|mtr_grp|mtr_grp_geo"

        self.assertEqual(
            sorted(Components.get_mesh_transforms([p1, p2])),
            sorted([p1 + leaf, p2 + leaf]),
        )
        self.assertEqual(Components.get_mesh_transforms([p1]), [p1 + leaf])


class TestSurfaceDistances(MayaTkTestCase):
    """``get_surface_points`` and ``get_surface_distances``: points spread
    over one surface and how far each stands off another. What a measure
    between two surfaces is built from (a LOD level against its LOD0)."""

    def test_a_points_distance_is_to_the_closest_point_of_the_surface(self):
        plane = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="floor")[0]
        points = [(0, 5, 0), (3, -2, 3), (15, 0, 0), (13, 4, 10), (0, 0, 0)]

        distances = Components.get_surface_distances(points, [plane])

        # Over it, under it, off an edge, off an edge and up, on it.
        self.assertEqual([round(distance, 4) for distance in distances], [5.0, 2.0, 5.0, 5.0, 0.0])

    def test_the_nearest_of_several_targets_wins_and_a_group_names_its_meshes(self):
        low = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="low")[0]
        high = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="high")[0]
        cmds.xform(high, translation=(0, 10, 0))
        group = cmds.group(low, high, name="floors")
        cmds.xform(group, translation=(0, 100, 0))

        self.assertEqual(
            [round(distance, 4) for distance in Components.get_surface_distances([(0, 103, 0), (0, 108, 0)], [group])],
            [3.0, 2.0],
        )

    def test_no_target_mesh_gives_no_distance(self):
        empty = cmds.group(empty=True, name="nothing")
        self.assertEqual(Components.get_surface_distances([(0, 0, 0)], [empty]), [])
        self.assertEqual(Components.get_surface_distances([(0, 0, 0)], [cmds.createNode("mesh")]), [])
        self.assertEqual(Components.get_surface_distances([], [cmds.polyCube()[0]]), [])

    def test_points_are_spread_over_the_surface_by_area_in_world_space(self):
        """A big plain face holds its share of the points; a small part cut
        fine holds only its own, however many vertices it has."""
        big = cmds.polyPlane(w=10, h=10, sx=1, sy=1, name="big")[0]
        fine = cmds.polyPlane(w=1, h=1, sx=20, sy=20, name="fine")[0]
        cmds.xform(fine, translation=(50, 0, 0))
        group = cmds.group(empty=True, name="parts")  # empty first: its pivot at the origin
        cmds.parent(big, fine, group)
        cmds.xform(group, translation=(0, 3, 0), scale=(2, 2, 2))

        points = Components.get_surface_points([group], 4000)

        self.assertEqual(len(points), 4000)
        self.assertTrue(all(abs(y - 3.0) < 1e-4 for _, y, _ in points), "in the world, where the group sits")
        on_fine = sum(1 for x, _, _ in points if x > 50)
        self.assertAlmostEqual(on_fine / 4000.0, 1.0 / 101.0, delta=0.006)
        self.assertTrue(all(-10.001 <= x <= 10.001 or 98.999 <= x <= 101.001 for x, _, _ in points))
        self.assertEqual(points, Components.get_surface_points([group], 4000), "the same draw each time")

    def test_no_mesh_gives_no_points(self):
        self.assertEqual(Components.get_surface_points([cmds.group(empty=True)], 10), [])
        self.assertEqual(Components.get_surface_points([cmds.createNode("mesh")], 10), [])

    def test_a_surface_reads_as_on_itself_and_a_shell_around_it_as_its_gap(self):
        ball = cmds.polySphere(radius=2, sx=60, sy=60, name="ball")[0]
        shell = cmds.polySphere(radius=2.5, sx=60, sy=60, name="shell")[0]

        on_itself = Components.get_surface_distances(Components.get_surface_points([ball], 500), [ball])
        to_shell = Components.get_surface_distances(Components.get_surface_points([ball], 500), [shell])

        self.assertLess(max(on_itself), 1e-4)
        self.assertAlmostEqual(min(to_shell), 0.5, delta=0.02)
        self.assertAlmostEqual(max(to_shell), 0.5, delta=0.02)


class TestWorldTriangles(MayaTkTestCase):
    """``get_world_triangles`` and the triangle ``get_surface_distances``
    names: a mesh as plain arrays in the world, and which triangle of it a
    point stands nearest (what a per-part measure is built from)."""

    def test_a_mesh_reads_as_its_triangles_in_the_world(self):
        cube = cmds.polyCube(w=2, h=2, d=2, name="box")[0]
        cmds.xform(cube, translation=(10, 0, 0), scale=(1, 3, 1))

        points, triangles, faces = Components.get_world_triangles([cube])

        self.assertEqual((points.shape, triangles.shape), ((8, 3), (12, 3)))
        self.assertEqual(faces.tolist(), [0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5], "each quad is two triangles")
        self.assertAlmostEqual(float(points[:, 0].min()), 9.0, places=4)
        self.assertAlmostEqual(float(points[:, 1].max()), 3.0, places=4)

    def test_several_meshes_read_as_one_numbered_on(self):
        near = cmds.polyCube(name="near")[0]
        far = cmds.polyCube(name="far")[0]
        cmds.xform(far, translation=(5, 0, 0))
        group = cmds.group(near, far, name="pair")

        points, triangles, faces = Components.get_world_triangles([group])

        self.assertEqual((len(points), len(triangles)), (16, 24))
        self.assertEqual((int(triangles[:12].max()), int(triangles[12:].min())), (7, 8))
        self.assertEqual((int(faces[:12].max()), int(faces[12:].min())), (5, 6))

    def test_no_mesh_reads_as_no_triangles(self):
        points, triangles, faces = Components.get_world_triangles([cmds.group(empty=True)])
        self.assertEqual((points.shape, triangles.shape, faces.shape), ((0, 3), (0, 3), (0,)))

    def test_the_triangle_each_point_is_nearest_comes_with_its_distance_when_asked(self):
        """Quads and pole fans, under a scale that is not uniform: the
        triangle named is the one the point lies on."""
        import pythontk as ptk

        ball = cmds.polySphere(radius=2, sx=12, sy=8, name="ball")[0]
        cmds.xform(ball, translation=(3, 1, 0), scale=(1, 2, 1))
        points, triangles, faces = Components.get_world_triangles([ball])
        spread, drawn = ptk.MathUtils.sample_triangles(points, triangles, 300, faces=True)

        distances, hits = Components.get_surface_distances(spread, [ball], triangles=True)

        self.assertLess(max(distances), 1e-4)
        self.assertEqual(faces[hits].tolist(), faces[drawn].tolist())
        on_it = [
            float(ptk.MathUtils.nearest_triangles(spread[row : row + 1], points, triangles[hit : hit + 1])[0][0])
            for row, hit in enumerate(hits)
        ]
        self.assertLess(max(on_it), 1e-4, "each point lies on the triangle named for it")

    def test_the_triangle_named_counts_on_through_several_targets(self):
        low = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="low")[0]
        high = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="high")[0]
        cmds.xform(high, translation=(0, 10, 0))
        group = cmds.group(low, high, name="floors")

        distances, hits = Components.get_surface_distances([(1, 3, 1), (1, 8, 1)], [group], triangles=True)

        self.assertEqual([round(distance, 4) for distance in distances], [3.0, 2.0])
        self.assertIn(int(hits[0]), (0, 1))
        self.assertIn(int(hits[1]), (2, 3))

    def test_no_target_names_no_triangle(self):
        distances, hits = Components.get_surface_distances([(0, 0, 0)], [cmds.group(empty=True)], triangles=True)
        self.assertEqual((list(distances), list(hits)), ([], []))


class TestCompareShape(MayaTkTestCase):
    """``compare_shape``, ``get_shape_check`` and ``get_surface_deviation``: a changed mesh held to
    the one it was made from (``ptk.ShapeCheck``, whose own tests say what counts as what), read
    where it stands and faced as Maya draws it."""

    def setUp(self):
        super().setUp()
        self.ball = cmds.polySphere(radius=2, sx=16, sy=12, name="ball", constructionHistory=False)[0]

    def test_what_has_no_surface_is_said_and_measured_as_nothing(self):
        empty = cmds.group(empty=True)
        self.assertIsNone(Components.get_shape_check(empty))
        self.assertIsNone(Components.get_surface_deviation(self.ball, empty))
        self.assertIsNone(Components.get_surface_deviation(self.ball, None))
        self.assertEqual(Components.get_surface_deviation(empty, self.ball), float("inf"))
        for original in (empty, None):
            with self.assertRaises(ValueError):
                Components.compare_shape(self.ball, original)

    def test_a_copy_holds_and_each_fault_is_named_by_face(self):
        copy = cmds.duplicate(self.ball)[0]
        self.assertTrue(Components.compare_shape(copy, self.ball).ok)

        cmds.polyNormal(f"{copy}.f[20:22]", normalMode=0, userNormalMode=0, constructionHistory=False)
        report = Components.compare_shape(copy, self.ball)
        self.assertEqual(report.turned, [20, 21, 22])
        self.assertEqual([issue.code for issue in report.issues], ["shape.turned"])

        cut = cmds.duplicate(self.ball)[0]
        cmds.delete(f"{cut}.f[40]")
        self.assertEqual(len(Components.compare_shape(cut, self.ball).opened), 1)

        pulled = cmds.duplicate(self.ball)[0]
        cmds.move(0, 1, 0, f"{pulled}.vtx[60]", relative=True)
        report = Components.compare_shape(pulled, self.ball, ptk.ShapeLimits(stray=1, turned=None))
        around = {int(face.rsplit("[", 1)[1][:-1]) for face in cmds.ls(cmds.polyListComponentConversion(f"{pulled}.vtx[60]", toFace=True), flatten=True)}
        self.assertEqual(set(report.outward.faces), around)

    def test_a_mirrored_mesh_faces_as_it_is_drawn(self):
        """A negative scale, frozen or not, and the mesh's Opposite each turn what is drawn over;
        two of them turn it back. The winding alone says none of it."""
        mirrored = cmds.duplicate(self.ball)[0]
        cmds.scale(-1, 1, 1, mirrored)
        self.assertEqual(Components.compare_shape(mirrored, self.ball).turned, [], "drawn facing out")

        frozen = cmds.duplicate(mirrored)[0]
        cmds.makeIdentity(frozen, apply=True, scale=True)
        self.assertEqual(Components.compare_shape(frozen, self.ball).turned, [], "frozen, it still is")

        opposite = cmds.duplicate(self.ball)[0]
        shape = cmds.listRelatives(opposite, shapes=True)[0]
        cmds.setAttr(f"{shape}.opposite", True)
        count = cmds.polyEvaluate(self.ball, face=True)
        self.assertEqual(len(Components.compare_shape(opposite, self.ball).turned), count)

        reversed_ = cmds.duplicate(self.ball)[0]
        cmds.polyNormal(reversed_, normalMode=0, userNormalMode=0, constructionHistory=False)
        self.assertEqual(len(Components.compare_shape(reversed_, self.ball).turned), count)

    def test_the_two_are_compared_where_they_stand(self):
        copy = cmds.duplicate(self.ball)[0]
        cmds.xform(copy, translation=(1, 0, 0))
        size = Components.get_shape_check(self.ball).size
        self.assertAlmostEqual(size, 4 * 3**0.5, delta=0.01)
        self.assertAlmostEqual(Components.get_surface_deviation(copy, self.ball), 100 / size, delta=0.3)
        cmds.parent(copy, cmds.group(empty=True, name="moved"))
        cmds.xform("moved", translation=(-1, 0, 0))
        self.assertAlmostEqual(Components.get_surface_deviation(copy, self.ball), 0.0, places=3)

    def test_what_has_no_surface_is_said(self):
        nothing = cmds.group(empty=True)
        self.assertIsNone(Components.get_surface_deviation(self.ball, nothing))
        self.assertEqual(Components.get_surface_deviation(nothing, self.ball), float("inf"))
        with self.assertRaises(ValueError):
            Components.compare_shape(self.ball, nothing)


class TestStandoffDistances(MayaTkTestCase):
    """``get_standoff_distances`` -- what sizes the Marmoset bake cage.

    The cage has to reach a source's FURTHEST point, and a source standing off
    an interior target surface is invisible to every bounding-box measure, so
    these pin the two properties the bake depends on: furthest-not-nearest, and
    interior geometry actually being seen.
    """

    def _slab(self, name, y, height=2.0, width=4.0):
        slab = cmds.polyCube(w=width, h=height, d=width, name=name)[0]
        cmds.xform(slab, translation=(0, y + height / 2.0, 0))
        return slab

    def test_it_reports_the_furthest_point_not_the_nearest(self):
        """A cage sized off the nearest face stops short of the whole source."""
        plane = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="standoff_target")[0]
        slab = self._slab("standoff_source", y=5.0, height=3.0)

        distances = Components.get_standoff_distances([slab], [plane], sample_limit=0)

        self.assertEqual(list(distances), cmds.ls(slab, long=True))
        # Slab spans y 5..8 over a plane at y=0: the furthest face is at 8.
        self.assertAlmostEqual(list(distances.values())[0], 8.0, places=4)

    def test_every_source_of_several_is_measured_at_its_own_points(self):
        """A point read off an ``MPointArray`` is a view of it: kept past the
        array it reads freed memory, so every source but the last could be off."""
        plane = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="standoff_target")[0]
        slabs = [self._slab(f"standoff_source_{i}", y=1.0 + i, height=1.0) for i in range(12)]
        expected = {path: 2.0 + i for i, path in enumerate(cmds.ls(slabs, long=True))}
        for _ in range(40):
            distances = Components.get_standoff_distances(slabs, [plane], sample_limit=0)
            self.assertEqual({path: round(d, 4) for path, d in distances.items()}, expected)

    def test_the_standoff_is_true_under_a_scale_that_is_not_uniform(self):
        """The closest point in a mesh's own space is not the closest in the
        world once its transform scales one axis more than another."""
        ball = cmds.polySphere(radius=1, sx=160, sy=160, name="standoff_target")[0]
        cmds.xform(ball, scale=(1, 3, 1))
        probe = cmds.polyCube(w=0.001, h=0.001, d=0.001, name="standoff_source")[0]
        cmds.xform(probe, translation=(2, 3, 0))
        # The nearest point of the ellipse x^2 + (y / 3)^2 = 1 to (2, 3), walked.
        expected = min(
            math.hypot(2 - math.cos(step * math.pi / 20000), 3 - 3 * math.sin(step * math.pi / 20000))
            for step in range(10001)
        )

        distance = Components.get_standoff_distances([probe], [ball], sample_limit=0)[cmds.ls(probe, long=True)[0]]

        self.assertAlmostEqual(distance, expected, delta=0.003)

    def test_a_source_inside_the_target_is_measured_not_missed(self):
        """The ROOM_ENV case -- a fixture under a ceiling, inside the target's box.

        Its bounding box is wholly within the target's, so every box-derived
        estimate reads zero for it; the query has to return the real standoff.
        """
        room = cmds.polyCube(w=100, h=100, d=100, name="standoff_room")[0]
        cmds.xform(room, translation=(0, 50, 0))
        fixture = self._slab("standoff_fixture", y=88.0, height=2.0)

        distances = Components.get_standoff_distances([fixture], [room], sample_limit=0)
        # Fixture spans y 88..90 inside a room whose ceiling is at y=100:
        # the furthest point from the shell is its underside, 12 below.
        self.assertAlmostEqual(list(distances.values())[0], 12.0, places=4)

    def test_every_instance_is_measured_at_its_own_position(self):
        """Instances share one shape; a shape-keyed walk would see only the first.

        A scene that instances its set dressing (as production ones do) would
        then be measured at a fraction of its real extent.
        """
        plane = cmds.polyPlane(w=200, h=200, sx=1, sy=1, name="standoff_target")[0]
        near = self._slab("standoff_inst", y=3.0, height=1.0)
        far = cmds.instance(near, name="standoff_inst_far")[0]
        cmds.xform(far, translation=(0, 20.0, 0), relative=True)

        distances = Components.get_standoff_distances([near, far], [plane])

        self.assertEqual(len(distances), 2, "an instance was dropped")
        self.assertAlmostEqual(min(distances.values()), 4.0, places=4)
        self.assertAlmostEqual(max(distances.values()), 24.0, places=4)

    def test_it_returns_nothing_when_either_side_has_no_mesh(self):
        plane = cmds.polyPlane(name="standoff_target")[0]
        empty = cmds.group(empty=True, name="standoff_empty")
        self.assertEqual(Components.get_standoff_distances([empty], [plane]), {})
        self.assertEqual(Components.get_standoff_distances([plane], [empty]), {})
        self.assertEqual(Components.get_standoff_distances([], [plane]), {})

    def test_an_empty_mesh_node_does_not_void_the_measurement(self):
        """A placeholder mesh node is rejected by the ``MFnMesh`` CONSTRUCTOR.

        One stray empty node in the target group would otherwise cost the
        caller the whole measurement -- and the bake then silently falls back
        to an estimate that cannot see interior standoff at all.
        """
        plane = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="standoff_target")[0]
        empty_shape = cmds.createNode("mesh", name="standoff_emptyShape")
        empty = cmds.listRelatives(empty_shape, parent=True, fullPath=True)[0]
        slab = self._slab("standoff_source", y=5.0, height=3.0)

        distances = Components.get_standoff_distances(
            [slab], [plane, empty], sample_limit=0
        )
        self.assertAlmostEqual(list(distances.values())[0], 8.0, places=4)
        # And an empty node on the SOURCE side is skipped, not fatal.
        distances = Components.get_standoff_distances(
            [slab, empty], [plane], sample_limit=0
        )
        self.assertEqual(len(distances), 1)

    def test_it_measures_deformed_geometry_not_the_orig_shape(self):
        """With history in play a transform carries a hidden ``Orig`` shape.

        Sampling that one sizes a bake cage for geometry that is not the
        geometry being baked. Maya happens to order the live shape first, so
        this pins the property rather than catching a live regression -- the
        ordering is not a guarantee, and the twin ``EditUtils`` query has to
        reach for the depsgraph to get the same answer.
        """
        plane = cmds.polyPlane(w=20, h=20, sx=1, sy=1, name="standoff_target")[0]
        slab = self._slab("standoff_source", y=5.0, height=3.0)
        # A deformer gives the transform an intermediate 'Orig' shape, and
        # moves the live one well away from where the base mesh sits.
        cluster = cmds.cluster(slab)[1]
        cmds.setAttr(f"{cluster}.translateY", 20.0)

        intermediates = [
            s
            for s in (cmds.listRelatives(slab, shapes=True, fullPath=True) or [])
            if cmds.getAttr(f"{s}.intermediateObject")
        ]
        self.assertTrue(intermediates, "expected a deformer to add an Orig shape")

        distances = Components.get_standoff_distances([slab], [plane], sample_limit=0)
        # Deformed: the slab now spans y 25..28, so its furthest point is 28.
        self.assertAlmostEqual(list(distances.values())[0], 28.0, places=3)


class TestTransferNormalsPreservesDeformers(MayaTkTestCase):
    """``transfer_normals`` must not unbind a rigged mesh.

    Same bug class as ``UvUtils.transfer_uvs``: a ``transferAttributes``
    followed by ``cmds.delete(target, constructionHistory=True)``, which is
    Maya's *Delete History* and takes the deformer stack with it.
    """

    def _resoftened_donor(self, name):
        """A topology-matched copy whose normals differ from a stock cylinder.

        SOFTENED, not hardened: Maya's polyCylinder already ships hard side
        edges, so ``polySoftEdge(angle=0)`` is a no-op and the fixture would
        not discriminate -- which is exactly how this test first passed
        vacuously.
        """
        donor = cmds.polyCylinder(
            name=name, r=1, h=8, sx=12, sy=6, ax=(0, 1, 0), ch=False
        )[0]
        cmds.polySoftEdge(donor, angle=180, ch=False)  # soft normals to transfer
        return donor

    def test_keeps_the_skin_cluster(self):
        mesh, _joints, _skin = self.create_skinned_mesh("tnSkin")
        donor = self._resoftened_donor("tnSkin_donor")

        Components.transfer_normals([donor, mesh], space="topology")

        self.assertSkinIntact(mesh)

    def test_a_character_still_plays_after_it(self):
        """Its skin kept what it had worked out from the old normals, and Maya crashed at the next frame."""
        rig = os.path.join(os.environ.get("MAYA_LOCATION", ""), "Examples/Animation/Rigs/rp_eric_rigged_HIK_arnold.ma")
        if not os.path.isfile(rig):
            self.skipTest("this Maya has no example rigs")
        cmds.file(rig, open=True, force=True, prompt=False)
        cmds.undoInfo(state=True, infinity=True)
        mesh = next(
            mesh
            for mesh in cmds.listRelatives(cmds.ls(type="mesh", noIntermediate=True), parent=True, fullPath=True)
            if cmds.polyEvaluate(mesh, vertex=True) > 9000
        )
        joints = cmds.skinCluster(self.assertSkinIntact(mesh), query=True, influence=True)

        def played(turned):
            """How far the mesh's vertices stand from the origin, in all, as a joint turns."""
            cmds.undoInfo(stateWithoutFlush=False)
            reach, stood = [], cmds.getAttr(turned)
            for angle in (30, 60, 0):
                cmds.setAttr(turned, stood + angle)
                points = cmds.xform(f"{mesh}.vtx[*]", query=True, worldSpace=True, translation=True)
                reach.append(round(sum(map(abs, points)), 2))
            cmds.undoInfo(stateWithoutFlush=True)
            return reach

        for turned in (f"{joint}.rotateX" for joint in joints):
            before = played(turned) if cmds.getAttr(turned, settable=True) else [0, 0]
            if before[0] != before[1]:
                break
        else:
            self.fail("fixture: no joint moves it")
        donor = cmds.duplicate(mesh, name="donor")[0]
        cmds.delete(donor, constructionHistory=True)
        cmds.polySoftEdge(donor, angle=0, constructionHistory=False)

        Components.transfer_normals([donor, mesh], space="component")

        self.assertEqual(played(turned), before)
        cmds.undo()
        self.assertEqual(played(turned), before)
        cmds.redo()
        self.assertEqual(played(turned), before)
        self.assertSkinIntact(mesh)

    def _transferred(self, donor, mesh, space):
        """The normals of *donor* given to *mesh*, with nothing to warn of."""
        with mock.patch.object(cmds, "warning") as said:
            Components.transfer_normals([donor, mesh], space=space)
        self.assertFalse(said.call_args_list)
        cmds.dgdirty(allPlugs=True)

    def test_a_posed_target_shows_the_normals_where_it_stands(self):
        """Bug: a skinned mesh in a pose took the normals of its pose on the shape it has at rest, which
        the skin then turned again: up to 90 degrees off.
        Fixed: 2026-12-24
        """
        for space in ("world", "local", "component"):
            with self.subTest(space=space):
                mesh, joints, _skin = self.create_skinned_mesh(f"tnPosed_{space}")
                cmds.setAttr(f"{joints[0]}.rotate", 20, 0, 35)
                cmds.setAttr(f"{joints[-1]}.rotate", 0, 70, 90)
                cmds.setAttr(f"{joints[1]}.scale", 1.5, 0.6, 1)
                donor = cmds.duplicate(mesh, name=f"tnPosed_{space}_donor")[0]
                cmds.delete(donor, constructionHistory=True)
                cmds.polySoftEdge(donor, angle=180, ch=False)
                want, before = Components.get_surface_check(donor), Components.get_surface_check(mesh)
                self.assertTrue(looks_unlike(mesh, want), "fixture is not discriminating")
                self._transferred(donor, mesh, space)
                self.assertEqual(looks_unlike(mesh, want), [])
                self.assertSkinIntact(mesh)
                for step, look in ((cmds.undo, before), (cmds.redo, want)):
                    step()
                    cmds.dgdirty(allPlugs=True)
                    self.assertEqual(looks_unlike(mesh, look), [], step.__name__)

    def test_by_number_a_mesh_at_rest_gives_its_normals_to_the_rest_of_a_posed_one(self):
        mesh, joints, _skin = self.create_skinned_mesh("tnRest")
        cmds.setAttr(f"{joints[-1]}.rotateZ", 70)
        donor = self._resoftened_donor("tnRest_donor")
        cmds.move(30, 0, 0, f"{donor}.vtx[*]", relative=True)  # wherever it stands
        self._transferred(donor, mesh, "component")
        cmds.setAttr(f"{joints[-1]}.rotateZ", 0)
        cmds.move(-30, 0, 0, f"{donor}.vtx[*]", relative=True)
        self.assertEqual(looks_unlike(mesh, donor), [])

    def test_a_bent_target_shows_the_normals_where_it_stands(self):
        """A blend shape and a lattice leave a locked normal as it is: nothing was wrong there, and a
        warning said that it was."""
        for kind in ("blendShape", "lattice"):
            with self.subTest(kind=kind):
                mesh = cmds.polyCylinder(name=f"tn_{kind}", r=1, h=8, sx=12, sy=6, ch=False)[0]
                if kind == "blendShape":
                    goal = cmds.duplicate(mesh)[0]
                    cmds.rotate(0, 0, 60, f"{goal}.f[30:71]", relative=True)
                    cmds.setAttr(f"{cmds.blendShape(goal, mesh)[0]}.{goal}", 1)
                else:
                    points = cmds.lattice(mesh, divisions=(2, 3, 2), objectCentered=True)[1]
                    cmds.rotate(0, 0, 60, f"{points}.pt[0:1][2][0:1]", relative=True)
                donor = cmds.duplicate(mesh)[0]
                cmds.delete(donor, constructionHistory=True)
                cmds.polySoftEdge(donor, angle=180, ch=False)
                self._transferred(donor, mesh, "world")
                self.assertEqual(looks_unlike(mesh, donor), [])

    def test_normals_actually_arrive_and_survive_the_donor(self):
        """The transfer must still do its job — and outlive its source.

        Guards against 'fixing' the skin loss by turning the transfer into a
        no-op, and against leaving a live transferAttributes node behind.
        """
        mesh, _joints, _skin = self.create_skinned_mesh("tnArrive")
        donor = self._resoftened_donor("tnArrive_donor")

        want = Components.get_surface_check(donor)
        self.assertTrue(looks_unlike(mesh, want), "fixture is not discriminating")

        Components.transfer_normals([donor, mesh], space="topology")
        cmds.delete(donor)  # nothing may be left live-driving the normals

        self.assertEqual(looks_unlike(mesh, want), [])

    def test_transfer_is_one_undo_step(self):
        """The normals it writes onto the input shape are recorded: one undo puts
        the rigged mesh's own normals back, and one redo lands the transfer."""
        mesh, _joints, _skin = self.create_skinned_mesh("tnUndo")
        donor = self._resoftened_donor("tnUndo_donor")
        cmds.undoInfo(state=True, infinity=True)
        before = Components.get_surface_check(mesh)

        Components.transfer_normals([donor, mesh], space="topology")
        after = Components.get_surface_check(mesh)
        self.assertTrue(looks_unlike(mesh, before), "fixture: nothing transferred")

        cmds.undo()
        cmds.dgdirty(allPlugs=True)
        self.assertEqual(looks_unlike(mesh, before), [], "after undo")
        cmds.redo()
        cmds.dgdirty(allPlugs=True)
        self.assertEqual(looks_unlike(mesh, after), [], "after redo")
        self.assertSkinIntact(mesh)

    def test_normals_survive_evaluation_with_history_on_the_shape(self):
        """Live history around the deformer must not eat the transferred normals.

        Same regression as ``transfer_uvs`` (2026-08-26): the write went to
        the pre-deformer input shape, and a mesh whose visible shape is driven
        by construction history recomputed straight over it. The forced
        evaluation is the point — a direct shape write reads back fine until
        something dirties the graph.
        """
        mesh, _joints, _skin = self.create_skinned_mesh("tnHist", history=True)
        donor = self._resoftened_donor("tnHist_donor")
        want = Components.get_surface_check(donor)
        self.assertTrue(looks_unlike(mesh, want), "fixture is not discriminating")

        Components.transfer_normals([donor, mesh], space="topology")
        cmds.delete(donor)
        cmds.dgdirty(allPlugs=True)

        self.assertEqual(looks_unlike(mesh, want), [])
        self.assertSkinIntact(mesh)

    def test_deformation_is_unchanged(self):
        mesh, joints, _skin = self.create_skinned_mesh("tnPose")
        cmds.setAttr(f"{joints[1]}.rotateZ", 45)
        before = cmds.xform(f"{mesh}.vtx[*]", query=True, ws=True, t=True)
        cmds.setAttr(f"{joints[1]}.rotateZ", 0)

        donor = self._resoftened_donor("tnPose_donor")
        Components.transfer_normals([donor, mesh], space="topology")

        cmds.setAttr(f"{joints[1]}.rotateZ", 45)
        after = cmds.xform(f"{mesh}.vtx[*]", query=True, ws=True, t=True)
        self.assertLess(max(abs(a - b) for a, b in zip(before, after)), 1e-5)


class TestNormalsOperations(MayaTkTestCase):
    """The normals operations a panel shared by both hosts calls: each takes
    objects or components, ``None`` takes the selection, one undo each."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="nrmCube")[0]

    def _hard_edges(self, node):
        info = cmds.polyInfo(f"{node}.e[*]", edgeToVertex=True) or []
        return sum("Hard" in line for line in info)

    def test_set_edge_softness_hardens_then_softens(self):
        Components.set_edge_softness(self.cube, soft=False)
        self.assertEqual(self._hard_edges(self.cube), 12)
        Components.set_edge_softness(self.cube, soft=True)
        self.assertEqual(self._hard_edges(self.cube), 0)

    def test_set_edge_softness_acts_on_the_given_edges_only(self):
        Components.set_edge_softness(self.cube, soft=True)
        Components.set_edge_softness([f"{self.cube}.e[0]"], soft=False)
        self.assertEqual(self._hard_edges(self.cube), 1)

    def test_none_takes_the_selection_and_leaves_it(self):
        cmds.select(self.cube, replace=True)
        Components.set_edge_softness(None, soft=False)
        self.assertEqual(self._hard_edges(self.cube), 12)
        self.assertEqual(cmds.ls(sl=True), [self.cube])

    def test_a_keyword_target_is_honored(self):
        """``objects=`` by keyword: the given nodes, never the selection; a keyword
        ``None`` takes the selection."""
        cmds.select(clear=True)
        Components.set_edge_softness(objects=self.cube, soft=False)
        self.assertEqual(self._hard_edges(self.cube), 12)
        other = cmds.polyCube(name="nrmOther")[0]
        Components.set_edge_softness(other, soft=True)
        cmds.select(other, replace=True)
        Components.set_edge_softness(objects=self.cube, soft=True)
        self.assertEqual(self._hard_edges(self.cube), 0)
        Components.set_edge_softness(objects=None, soft=False)
        self.assertEqual(self._hard_edges(other), 12)

    def test_set_edge_hardness_takes_the_selection_too(self):
        Components.set_edge_softness(self.cube, soft=True)
        cmds.select(self.cube, replace=True)
        Components.set_edge_hardness(None, 45, upper_hardness=0)
        self.assertEqual(self._hard_edges(self.cube), 12)

    def test_set_to_face_normals_facets_a_softened_mesh(self):
        Components.set_edge_softness(self.cube, soft=True)
        cmds.select(clear=True)
        Components.set_to_face_normals(self.cube)
        normals = cmds.polyNormalPerVertex(f"{self.cube}.vtx[0]", q=True, xyz=True)
        distinct = {tuple(round(v, 3) for v in normals[i : i + 3]) for i in range(0, len(normals), 3)}
        self.assertEqual(len(distinct), 3, "a cube corner faceted has three normals")
        self.assertEqual(cmds.ls(sl=True), [], "the selection is left as it was")

    def test_reverse_normals_flips_the_given_face(self):
        def normal(face):
            return [float(v) for v in cmds.polyInfo(face, faceNormals=True)[0].split()[2:5]]

        face = f"{self.cube}.f[0]"
        before = normal(face)
        Components.reverse_normals([face], mode=0)
        after = normal(face)
        # polyInfo's face normal is not unit length: compare it negated.
        for b, a in zip(before, after):
            self.assertAlmostEqual(a, -b, places=3)

    def test_a_group_takes_every_mesh_in_it(self):
        """Nothing was done to it.
        Fixed: 2026-12-23
        """
        group = cmds.group(self.cube, name="nrmGroup")
        Components.set_edge_softness(group, soft=False)
        self.assertEqual(self._hard_edges(self.cube), 12)
        Components.average_normals(group)
        self.assertEqual(self._hard_edges(self.cube), 0)
        before = cmds.polyInfo(f"{self.cube}.f[0]", faceNormals=True)
        Components.reverse_normals(group)
        self.assertNotEqual(cmds.polyInfo(f"{self.cube}.f[0]", faceNormals=True), before)

    def test_toggle_normal_lock_locks_then_unlocks(self):
        def locked():
            return all(cmds.polyNormalPerVertex(f"{self.cube}.vtx[*]", q=True, freezeNormal=True))

        self.assertIs(Components.toggle_normal_lock(self.cube), True)
        self.assertTrue(locked())
        self.assertIs(Components.toggle_normal_lock(self.cube), False)
        self.assertFalse(locked())

    def _mixed_ball(self):
        """A ball, half its edges hard, with one normal of its own at a corner of
        one face (locked) beside corners that have none."""
        ball = self._half_hard_ball()
        cmds.polyNormalPerVertex(f"{ball}.vtx[30:33]", xyz=(0.2, 0.9, 0.3))
        cmds.polyNormalPerVertex(f"{ball}.vtxFace[40][40]", xyz=(0.6, 0.0, 0.8))
        cmds.delete(ball, constructionHistory=True)
        return ball

    def _half_hard_ball(self):
        ball = cmds.polySphere(name="nrmBall", sx=12, sy=8)[0]
        cmds.polySoftEdge(ball, angle=180)
        cmds.polySoftEdge(f"{ball}.e[0:90]", angle=0)
        cmds.delete(ball, constructionHistory=True)
        return ball

    def test_locking_leaves_the_look(self):
        """Bug: beside a normal locked before, locking turned others by up to 158
        degrees, and it marked every edge hard, which showed once unlocked.
        Fixed: 2026-12-23
        """
        ball = self._mixed_ball()
        look = Components.get_surface_check(ball)
        self.assertIs(Components.toggle_normal_lock([ball]), True)
        self.assertTrue(all(cmds.polyNormalPerVertex(f"{ball}.vtx[*]", q=True, freezeNormal=True)))
        self.assertEqual(looks_unlike(ball, look), [])
        cmds.undo()
        self.assertEqual(looks_unlike(ball, look), [])

    def test_locking_some_of_it_leaves_the_look(self):
        ball = self._mixed_ball()
        look = Components.get_surface_check(ball)
        cmds.select(f"{ball}.f[30:44]")
        self.assertIs(Components.toggle_normal_lock(None), True)
        self.assertEqual(looks_unlike(ball, look), [])
        self.assertEqual(cmds.ls(sl=True), [f"{ball}.f[30:44]"])

    def test_locked_and_unlocked_again_is_as_it_was(self):
        ball = self._half_hard_ball()
        cmds.select(clear=True)
        joints = [cmds.joint(p=(0, y, 0)) for y in (-1, 0, 1)]
        cmds.skinCluster(joints, ball)  # what is under a deformer is worked out anew
        look = Components.get_surface_check(ball)
        self.assertIs(Components.toggle_normal_lock([ball]), True)
        self.assertEqual(looks_unlike(ball, look), [])
        self.assertIs(Components.toggle_normal_lock([ball]), False)
        self.assertEqual(looks_unlike(ball, look), [])

    def _turned_ball(self, name):
        """A ball (its middle at 1, 2, 3) with every other edge hard, turned and
        scaled unevenly by its transform."""
        ball = cmds.polySphere(name=name, sx=12, sy=8)[0]
        cmds.polySoftEdge(ball, angle=180)
        cmds.polySoftEdge([f"{ball}.e[{e}]" for e in range(0, 180, 2)], angle=0)
        cmds.delete(ball, constructionHistory=True)
        cmds.xform(ball, translation=(1, 2, 3), rotation=(20, 30, 40), scale=(1, 0.5, 2))
        return ball

    def test_transferred_normals_look_the_same_in_the_world(self):
        """Bug: Maya gave a target its source's normals by their direction on the
        object, so a copy whose transform is frozen looked wrong all over.
        Fixed: 2026-12-23
        """
        for frozen in ("source", "target"):
            for scale in ((1, 0.5, 2), (-1, 1, 1)):
                with self.subTest(frozen=frozen, scale=scale):
                    source = self._turned_ball("nrmSource")
                    cmds.setAttr(f"{source}.scale", *scale)
                    target = cmds.duplicate(source, name="nrmTarget")[0]
                    cmds.polySoftEdge(target, angle=180)
                    # A mirrored mesh is frozen by turning its Opposite on.
                    cmds.makeIdentity(source if frozen == "source" else target, apply=True)
                    Components.transfer_normals([source, target])
                    self.assertEqual(looks_unlike(target, source), [])

    def test_transferred_normals_do_not_cross_a_hard_edge(self):
        """Bug: beside a hard edge a target that stood a little off, or was cut
        into other faces, took the normals of the other side.
        Fixed: 2026-12-23
        """
        source, near = (cmds.polyCube(name=n, ch=False)[0] for n in ("nrmSource", "nrmNear"))
        cmds.polySoftEdge(near, angle=180)
        cmds.move(0.01, 0.01, 0.01, near)
        turned = cmds.polyCube(name="nrmTurned", ch=False)[0]  # its corners by other numbers
        cmds.xform(turned, rotation=(0, 90, 0))
        cmds.polySoftEdge(turned, angle=180)
        look = Components.get_surface_check(source)
        Components.transfer_normals([source, near, turned])
        for target in (near, turned):
            with self.subTest(target=target):
                cmds.makeIdentity(target)  # corner by corner, as it stands where the source does
                self.assertEqual(looks_unlike(target, look), [])

    def test_transferred_normals_bring_their_hard_edges_and_no_other(self):
        """Onto a plain target and a skinned one alike.

        Bug: writing them left every edge hard on a skinned target.
        Fixed: 2026-12-23
        """
        source = self._half_hard_ball()
        for skinned in (False, True):
            for angle in (0, 180):  # the target all hard, all soft
                with self.subTest(skinned=skinned, angle=angle):
                    target = cmds.polySphere(name="nrmTarget", sx=12, sy=8)[0]
                    cmds.polySoftEdge(target, angle=angle)
                    cmds.delete(target, constructionHistory=True)
                    if skinned:
                        cmds.select(clear=True)
                        joints = [cmds.joint(p=(0, y, 0)) for y in (-1, 0, 1)]
                        cmds.skinCluster(joints, target)
                    before = Components.get_surface_check(target)
                    Components.transfer_normals([source, target])
                    self.assertEqual(looks_unlike(target, source), [])
                    if skinned:
                        self.assertSkinIntact(target)
                    cmds.undo()
                    cmds.dgdirty(allPlugs=True)
                    self.assertEqual(looks_unlike(target, before), [])
                    locked = cmds.polyNormalPerVertex(f"{target}.vtx[*]", q=True, freezeNormal=True)
                    self.assertFalse(any(locked), "locked before the undo, and after it")

    def test_normals_are_never_transferred_onto_the_source(self):
        """Bug: an instance of the source among the targets had the source's own normals rewritten, up to
        134 degrees off, and locked. A mesh shown twice takes them once, as the one named first stands.
        Fixed: 2026-12-24
        """
        for space in ("world", "local", "component"):
            with self.subTest(space=space):
                source = self._half_hard_ball()
                beside = cmds.instance(source)[0]
                cmds.xform(beside, translation=(1, 0, 0), rotation=(0, 0, 90))
                first = cmds.polySphere(sx=12, sy=8, ch=False)[0]
                second = cmds.instance(first)[0]
                cmds.xform(second, rotation=(50, 0, 0))
                before = Components.get_surface_check(source)
                Components.transfer_normals([source, beside, first, second], space=space)
                self.assertEqual(looks_unlike(source, before), [])
                self.assertFalse(any(cmds.polyNormalPerVertex(f"{source}.vtx[*]", q=True, freezeNormal=True)))
                self.assertEqual(looks_unlike(first, before), [])

    def test_normals_are_transferred_by_place_whatever_the_vertices(self):
        """Bug: matched by place too, a target of another vertex count was refused. By number it still is,
        before any other target is changed.
        Fixed: 2026-12-24
        """
        source, finer = (cmds.polyCube(sx=n, sy=n, sz=n, ch=False)[0] for n in (1, 3))
        twin = cmds.duplicate(source)[0]
        for target in (finer, twin):
            cmds.polySoftEdge(target, angle=180, ch=False)
        before = Components.get_surface_check(twin)
        for space in ("component", "topology"):
            with self.assertRaisesRegex(ValueError, "same topology"):
                Components.transfer_normals([source, twin, finer], space=space)
            self.assertEqual(looks_unlike(twin, before), [])
        hard = cmds.polyCube(sx=3, sy=3, sz=3, ch=False)[0]
        for space in ("world", "local"):
            with self.subTest(space=space):
                target = cmds.duplicate(finer)[0]
                Components.transfer_normals([source, target], space=space)
                self.assertEqual(looks_unlike(target, hard), [])

    def test_like_parts_joined_in_another_order_take_their_own_normals(self):
        """Bug: two like parts of a mesh that had each other's numbers took each other's normals.
        Fixed: 2026-12-24
        """

        def joined(*names):
            parts = [cmds.polyCube(w=6, ch=False)[0]]
            for name in names:
                parts.append(cmds.polySphere(sx=8, sy=6, r=0.5, ch=False)[0])
                cmds.polySoftEdge(parts[-1], angle={"hard": 0, "soft": 180}[name], ch=False)
                cmds.move({"hard": -2, "soft": 2}[name], 3, 0, parts[-1])
            return cmds.polyUnite(parts, ch=False)[0]

        source, other = joined("hard", "soft"), joined("soft", "hard")
        self.assertEqual(looks_unlike(other, source), [])
        target = cmds.duplicate(other)[0]
        cmds.polySoftEdge(target, angle=180, ch=False)
        Components.transfer_normals([source, target])
        self.assertEqual(looks_unlike(target, source), [])

    def test_a_referenced_target_with_history_is_left_and_named(self):
        """Its history cannot be deleted, and over one no undo takes the normals back."""
        path = os.path.join(ptk.TempArtifacts.scoped("mtk_normals").dir_path(), "ball.ma")
        ball = cmds.polySphere(name="ball", sx=12, sy=8, ch=False)[0]
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(path, reference=True, namespace="R")
        plain = f"R:{ball}"
        source = cmds.polySphere(sx=12, sy=8, ch=False)[0]
        cmds.polySoftEdge(source, angle=0, ch=False)
        cmds.polyMoveVertex(f"{plain}.vtx[0]", translateY=0.0)
        before = Components.get_surface_check(plain)
        with mock.patch.object(cmds, "warning") as said:
            Components.transfer_normals([source, plain])
        self.assertTrue([call for call in said.call_args_list if "R:ball" in call.args[0]], said.call_args_list)
        self.assertEqual(looks_unlike(plain, before), [])

    def test_toggle_normal_lock_takes_a_group_and_two_shapes(self):
        from mayatk.testing.trial import Trial

        group = cmds.group(self.cube, name="nrmGroup")
        self.assertIs(Components.toggle_normal_lock(group), True)
        given = Trial.scene(data="two shapes")
        self.assertIs(Components.toggle_normal_lock(given), True)
        for shape in cmds.listRelatives(given[0], shapes=True, fullPath=True, noIntermediate=True):
            self.assertTrue(all(cmds.polyNormalPerVertex(f"{shape}.vtx[*]", q=True, freezeNormal=True)))

    def test_toggle_normal_lock_on_nothing_reports_none(self):
        self.assertIsNone(Components.toggle_normal_lock([]))

    def test_each_operation_is_one_undo(self):
        Components.set_edge_softness(self.cube, soft=True)
        cmds.undoInfo(state=True)
        Components.set_edge_softness(self.cube, soft=False)
        cmds.undo()
        self.assertEqual(self._hard_edges(self.cube), 0)


class TestNormalsOfAwkwardObjects(MayaTkTestCase):
    """Two meshes under one hidden transform, and a camera picked along, are no error."""

    def test_every_mesh_is_done_and_the_rest_left_out(self):
        from mayatk.testing.trial import Trial

        for tool, option in (
            (Components.reverse_normals, {}),
            (Components.average_normals, {}),
            (Components.average_normals, {"by_uv_shell": True}),
            (Components.set_edge_softness, {"soft": False}),
        ):
            for conditions in ({"data": "two shapes", "shown": "hidden"}, {"given": "a camera too"}):
                with self.subTest(tool=tool.__name__, **option, **conditions):
                    given = Trial.scene(**conditions)
                    shapes = cmds.listRelatives(given[0], shapes=True, fullPath=True)
                    tool(given, **option)
                    for shape in shapes:
                        self.assertTrue(cmds.ls(cmds.listHistory(shape), type=("polyNormal", "polySoftEdge")))


class TestCreaseOperations(MayaTkTestCase):
    """crease_edges / transfer_creased_edges as tentacle's composed crease panel
    calls them: ``None`` for the selection, ``[]`` back when it is empty."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="crs_cube")[0]

    def _creases(self, node):
        return cmds.polyCrease(f"{node}.e[*]", query=True, value=True) or []

    def test_none_creases_every_edge_of_a_selected_object(self):
        cmds.select(self.cube)
        self.assertEqual(len(Components.crease_edges(None, amount=5)), 12)
        self.assertEqual(self._creases(self.cube), [5.0] * 12)

    def test_none_creases_only_the_selected_edges(self):
        cmds.select(f"{self.cube}.e[0:2]")
        self.assertEqual(len(Components.crease_edges(None, amount=3)), 3)
        values = self._creases(self.cube)
        self.assertEqual(values[:3], [3.0] * 3)
        self.assertTrue(all(v <= 0 for v in values[3:]), values)

    def test_an_explicit_object_takes_all_its_edges(self):
        self.assertEqual(len(Components.crease_edges(self.cube, amount=2)), 12)
        self.assertEqual(self._creases(self.cube), [2.0] * 12)

    def test_nothing_selected_returns_an_empty_list(self):
        cmds.select(clear=True)
        self.assertEqual(Components.crease_edges(None, amount=5), [])

    def test_amount_none_leaves_the_crease(self):
        Components.crease_edges(self.cube, amount=4)
        Components.crease_edges(self.cube, angle=0)
        self.assertEqual(self._creases(self.cube), [4.0] * 12)

    def test_crease_is_one_undo(self):
        cmds.undoInfo(state=True)
        Components.crease_edges(self.cube, amount=5, angle=30)
        cmds.undo()
        self.assertTrue(all(v <= 0 for v in self._creases(self.cube)))

    def test_transfer_from_the_first_selected(self):
        tgt = cmds.polyCube(name="crs_tgt")[0]
        cmds.polyCrease(f"{self.cube}.e[0]", value=5.0)
        cmds.select([self.cube, tgt])
        self.assertEqual(Components.transfer_creased_edges(None), [tgt])
        self.assertEqual(self._creases(tgt)[0], 5.0)

    def test_transfer_with_nothing_selected_returns_an_empty_list(self):
        cmds.select(clear=True)
        self.assertEqual(Components.transfer_creased_edges(None), [])

    def test_transfer_of_one_object_asks_for_a_target(self):
        cmds.select(self.cube)
        with self.assertRaises(ValueError) as caught:
            Components.transfer_creased_edges(None)
        self.assertIn("target", str(caught.exception))


class TestTransferMenu(MayaTkTestCase):
    """``Components.get_transfer_types`` / ``transfer``: the shared Edit panel's
    Transfer menu; ``_transfer_surfaces`` resolves the selection, source first."""

    def setUp(self):
        super().setUp()
        self.a = cmds.polyCube(name="A")[0]
        self.b = cmds.polySphere(name="B")[0]
        self.c = cmds.polyCylinder(name="C")[0]

    def test_surfaces_keep_the_selection_order(self):
        cmds.select([self.c, self.a, self.b], replace=True)
        self.assertEqual(Components._transfer_surfaces(), ["C", "A", "B"])

    def test_a_component_counts_as_its_surface(self):
        cmds.select([self.b + ".vtx[0:3]", self.a], replace=True)
        self.assertEqual(Components._transfer_surfaces(), ["B", "A"])

    def test_surfaces_are_each_listed_once(self):
        cmds.select([self.a, self.a + ".f[0]"], replace=True)
        self.assertEqual(Components._transfer_surfaces(), ["A"])

    def test_the_menu_is_mayas_transfer_items(self):
        self.assertEqual(
            list(Components.get_transfer_types()),
            ["Maps", "Attribute Values", "Shading Sets", "Vertex Order"],
        )

    def test_nothing_selected_is_empty(self):
        cmds.select(clear=True)
        self.assertEqual(Components.transfer(None, "Shading Sets"), [])

    def test_one_surface_asks_for_a_target(self):
        cmds.select(self.a)
        with self.assertRaises(ValueError) as caught:
            Components.transfer(None, "Shading Sets")
        self.assertIn("1 of 2", str(caught.exception))

    def test_shading_sets_reach_the_target(self):
        shader = cmds.shadingNode("lambert", asShader=True, name="xferLambert")
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="xferSG")
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets(self.a, edit=True, forceElement=group)
        cmds.select([self.a, self.b], replace=True)
        try:
            got = Components.transfer(None, "Shading Sets")
        except RuntimeError as error:  # a MEL proc mayapy has not sourced
            self.skipTest(f"performTransferShadingSets unavailable here: {error}")
        self.assertEqual(got, ["A", "B"])
        shapes = cmds.listRelatives(self.b, shapes=True) or []
        self.assertIn(group, cmds.listConnections(shapes, type="shadingEngine") or [])


class TestPolygonOperations(MayaTkTestCase):
    """The polygon operations tentacle's composed polygons panel calls with
    ``None``: ``[]`` back when nothing fits, each one undo step."""

    def setUp(self):
        super().setUp()
        self.plane = cmds.polyPlane(sx=3, sy=3, name="pg_plane")[0]  # 16 verts

    def _verts(self, node=None):
        return cmds.polyEvaluate(node or self.plane, vertex=True)

    def _faces(self, node=None):
        return cmds.polyEvaluate(node or self.plane, face=True)

    def test_nothing_selected_is_an_empty_list(self):
        cmds.select(clear=True)
        for op in (
            Components.extrude,
            Components.inset_faces,
            Components.divide_faces,
            Components.circularize,
            Components.fill_holes,
            Components.symmetrize,
            Components.bridge_edges,
            Components.poke_faces,
            Components.offset_edge_loops,
            Components.edit_edge_flow,
            Components.toggle_face_holes,
        ):
            with self.subTest(op=op.__name__):
                self.assertEqual(op(None), [])
        self.assertEqual(Components.collapse_components(None), ([], []))

    def test_an_object_is_no_face(self):
        cmds.select(self.plane)
        self.assertEqual(Components.inset_faces(None), [])
        self.assertEqual(Components.collapse_components(None), ([], []))
        self.assertEqual(self._verts(), 16)

    def test_extrude_swaps_its_settings_in_and_restores_maya_s(self):
        names = ("polyExtrudeFaceDivisions", "polyExtrudeFaceThickness")
        saved = {n: cmds.optionVar(q=n) for n in names if cmds.optionVar(exists=n)}
        cmds.select(f"{self.plane}.f[4]")
        Components.extrude(None, keep_faces_together=False, divisions=3, thickness=0.5)
        node = (cmds.ls(type="polyExtrudeFace") or [None])[0]
        self.assertIsNotNone(node)
        self.assertEqual(cmds.getAttr(f"{node}.divisions"), 3)
        self.assertAlmostEqual(cmds.getAttr(f"{node}.thickness"), 0.5, places=4)
        self.assertFalse(cmds.getAttr(f"{node}.keepFacesTogether"))
        for n in names:
            if n in saved:
                self.assertEqual(cmds.optionVar(q=n), saved[n], n)
            else:
                self.assertFalse(cmds.optionVar(exists=n), n)

    def test_inset_faces_offsets_and_raises_the_region(self):
        result = Components.inset_faces(f"{self.plane}.f[4]", offset=0.05, depth=0.2)
        node = cmds.ls(result, type="polyExtrudeFace")[0]
        self.assertAlmostEqual(cmds.getAttr(f"{node}.offset"), 0.05, places=4)
        self.assertAlmostEqual(cmds.getAttr(f"{node}.thickness"), 0.2, places=4)
        self.assertTrue(cmds.getAttr(f"{node}.keepFacesTogether"))
        Components.inset_faces(f"{self.plane}.f[0]", individual=True)
        node = cmds.ls(type="polyExtrudeFace")[-1]
        self.assertFalse(cmds.getAttr(f"{node}.keepFacesTogether"))

    def test_divide_faces_both_ways_makes_four_quads(self):
        before = self._faces()
        self.assertEqual(Components.divide_faces(f"{self.plane}.f[4]"), [f"{self.plane}.f[4]"])
        self.assertEqual(self._faces(), before + 3)

    def test_divide_faces_one_way_splits_in_strips(self):
        before = self._faces()
        Components.divide_faces(f"{self.plane}.f[4]", u=True, v=False, cuts=2)
        self.assertEqual(self._faces(), before + 2)

    def test_collapse_faces_each_to_its_own_point(self):
        collapsed, skipped = Components.collapse_components(
            [f"{self.plane}.f[0]", f"{self.plane}.f[8]"]
        )
        self.assertEqual(len(collapsed), 2)
        self.assertEqual(skipped, [])
        self.assertEqual(self._verts(), 10)

    def test_collapse_names_the_edges_picked_beside_faces(self):
        collapsed, skipped = Components.collapse_components(
            [f"{self.plane}.f[0]", f"{self.plane}.e[20]"]
        )
        self.assertTrue(collapsed)
        self.assertTrue(skipped)

    def test_collapse_edges_merge_at_one_center(self):
        collapsed, _ = Components.collapse_components(f"{self.plane}.e[0]")
        self.assertTrue(collapsed)
        self.assertEqual(self._verts(), 15)

    def test_toggle_face_holes_round_trips(self):
        holes, faces = Components.toggle_face_holes(f"{self.plane}.f[4]")
        self.assertTrue(holes)
        self.assertEqual(faces, [f"{self.plane}.f[4]"])
        self.assertFalse(Components.toggle_face_holes(f"{self.plane}.f[4]")[0])

    def test_distance_of_the_two_selected_vertices(self):
        cmds.select([f"{self.plane}.vtx[0]", f"{self.plane}.vtx[1]"])
        a = cmds.pointPosition(f"{self.plane}.vtx[0]", world=True)
        b = cmds.pointPosition(f"{self.plane}.vtx[1]", world=True)
        gap = sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5
        got = Components.adjusted_distance_between_vertices(
            None, None, adjust=0.1, as_percentage=True
        )
        self.assertAlmostEqual(got, gap * 1.001, places=5)

    def test_distance_needs_exactly_two_vertices(self):
        cmds.select(f"{self.plane}.vtx[0]")
        self.assertIsNone(Components.adjusted_distance_between_vertices(None, None))
        cmds.select(self.plane)
        self.assertIsNone(Components.adjusted_distance_between_vertices(None, None))

    def test_poke_is_one_undo(self):
        cmds.undoInfo(state=True)
        cmds.select(f"{self.plane}.f[4]")
        Components.poke_faces(None)
        self.assertEqual(self._verts(), 17)
        cmds.undo()
        self.assertEqual(self._verts(), 16)


if __name__ == "__main__":
    unittest.main()
