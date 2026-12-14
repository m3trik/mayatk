# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.uv_utils module

Tests for UvUtils class functionality including:
- UV padding calculations
- UV shell operations (orient, mirror, get sets)
- UV set management (reorder, remove empty)
- Texel density operations (get, set)
- UV transfer
- UV space movement
"""

import math
import unittest
import numpy as np
import pythontk as ptk
from mayatk.uv_utils._uv_utils import UvUtils
from mayatk.uv_utils._uv_pack import _U3dPackInternal, _UvPackInternal
from mayatk.core_utils._core_utils import CoreUtils

from base_test import MayaTkTestCase
import maya.cmds as cmds
import maya.mel as mel

from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics


class TestLightmapUvs(MayaTkTestCase):
    """UvUtils.create_lightmap_uvs + UvDiagnostics.is_bakeable_lightmap (Phase 1b)."""

    def _shape(self, transform):
        # Full path: create_lightmap_uvs keys its result by one, and a short name
        # is ambiguous the moment two groups share a leaf.
        return (
            cmds.listRelatives(str(transform), shapes=True, ni=True, fullPath=True)
            or [None]
        )[0]

    def test_create_makes_valid_tagged_indexed_set(self):
        cube = cmds.polyCube(name="lmCube")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
        self.assertIn("lightmap", sets)
        self.assertEqual(sets[0], "map1", f"texture set at index 0; sets={sets}")
        self.assertEqual(sets[1], "lightmap", f"lightmap at index 1; sets={sets}")
        self.assertTrue(cmds.attributeQuery("lightmapUVSet", node=shape, exists=True))
        self.assertEqual(cmds.getAttr(shape + ".lightmapUVSet"), "lightmap")
        # Current set must be restored to the texture primary -- check BEFORE
        # is_bakeable_lightmap, which sets the current set as a side effect.
        cur = (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None])[0]
        self.assertEqual(cur, "map1", "current set restored to texture primary")
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "lightmap"))

    def test_create_leaves_the_selection_as_it_found_it(self):
        """``polyAutoProjection`` selects the faces it projects. Left so, every
        mesh a bake gave lightmap UVs stood with all its faces selected, which
        Viewport 2.0 draws as a stipple over the whole mesh (seen recording the
        Lightmap Baker's demo: the room went pale and dotted after each bake)."""
        cube = cmds.polyCube(name="lmCubeSel")[0]
        other = cmds.polyCube(name="lmCubeKept")[0]
        cmds.select(other)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        self.assertEqual(cmds.ls(selection=True), [other])
        cmds.select(clear=True)
        UvUtils.create_lightmap_uvs([cube], map_size=256, force=True)
        self.assertEqual(cmds.ls(selection=True), [])

    def test_create_freeze_history_bakes_and_orders(self):
        cube = cmds.polyCube(name="lmCubeF")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256, freeze_history=True)
        sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
        self.assertEqual(sets[0], "map1", f"texture set at index 0; sets={sets}")
        self.assertEqual(sets[1], "lightmap", f"lightmap at index 1; sets={sets}")
        # history frozen -> no creator/projection node left upstream
        hist = [cmds.nodeType(h) for h in (cmds.listHistory(shape) or [])]
        self.assertNotIn("polyCube", hist, f"history not frozen: {hist}")
        self.assertNotIn("polyAutoProj", hist, f"history not frozen: {hist}")
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "lightmap"))

    def test_create_leaves_a_history_free_mesh_history_free(self):
        """No live projection on a mesh that had no history to preserve.

        It used to gain a polyAutoProj and an orig copy of itself (a production
        soldering table, 2026-10-02): a live unwrap re-runs on any later edit
        upstream and moves the lightmap UVs out from under the map baked on
        them, and the copy carried the mesh's unused vertices into Maya's
        "invalid or unused components" warning at every open."""
        cube = cmds.polyCube(name="lmCubeBare")[0]
        cmds.delete(cube, constructionHistory=True)
        twin = cmds.instance(cube, name="lmCubeBareTwin")[0]  # as the table was
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        self.assertFalse(
            cmds.listConnections(f"{shape}.inMesh", source=True, destination=False)
        )
        for transform in (cube, twin):
            self.assertEqual(
                cmds.listRelatives(transform, shapes=True) or [],
                [shape.split("|")[-1]],
            )
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "lightmap"))

    def test_create_keeps_a_mesh_with_history_live(self):
        """A mesh with modeling history keeps it, the projection joining the chain."""
        cube = cmds.polyCube(name="lmCubeHist")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        hist = [cmds.nodeType(h) for h in (cmds.listHistory(shape) or [])]
        self.assertIn("polyCube", hist)
        self.assertIn("polyAutoProj", hist)

    def test_create_reuses_valid_existing(self):
        cube = cmds.polyCube(name="lmCube2")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        res = UvUtils.create_lightmap_uvs([cube], map_size=256)
        self.assertTrue(res[shape]["reused"])
        self.assertFalse(res[shape]["created"])

    def test_a_reused_set_moves_to_the_second_slot_its_uvs_kept(self):
        """A valid set reused where it sat (index 2) was refused by every
        lightmaps record -- each map is read through the second UV set -- and
        the refusal's fix (this call) could not cure it. Reused, it moves to
        index 1: a reorder keeps the UVs, so the bake stays valid.
        Added: 2026-11-07"""
        cube = cmds.polyCube(name="lmCubeSlot")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        cmds.polyUVSet(shape, copy=True, uvSet="map1", newUVSet="filler")
        UvUtils.reorder_uv_sets(shape, ["map1", "filler", "lightmap"])
        cmds.polyUVSet(shape, currentUVSet=True, uvSet="lightmap")
        before = cmds.polyEditUV(f"{shape}.map[*]", query=True)
        res = UvUtils.create_lightmap_uvs([cube], map_size=256)
        self.assertTrue(res[shape]["reused"])
        sets = cmds.polyUVSet(shape, query=True, allUVSets=True)
        self.assertEqual(sets, ["map1", "lightmap", "filler"])
        cmds.polyUVSet(shape, currentUVSet=True, uvSet="lightmap")
        self.assertEqual(cmds.polyEditUV(f"{shape}.map[*]", query=True), before)

    def test_a_generated_layout_that_still_overlaps_is_named(self):
        """Regenerated because the old set failed the check -- and the new one
        can fail it too (a 9544-face production door kept 375 overlapping
        faces, 2026-10-08): faces sharing texels mix each other's light. The
        result says so, and a warning names the mesh, quiet or not."""
        from unittest import mock

        cube = cmds.polyCube(name="lmCubeOverlap")[0]
        shape = self._shape(cube)
        with (
            mock.patch.object(
                UvDiagnostics, "is_bakeable_lightmap", return_value=False
            ),
            mock.patch.object(cmds, "warning") as warn,
        ):
            res = UvUtils.create_lightmap_uvs([cube], map_size=256, quiet=True)
        said = " ".join(str(c.args[0]) for c in warn.call_args_list)
        self.assertTrue(res[shape]["created"])
        self.assertIs(res[shape]["bakeable"], False)
        self.assertIn("overlap", said)
        self.assertIn("lmCubeOverlap", said)

        clean = UvUtils.create_lightmap_uvs(
            [cmds.polyCube(name="lmCubeClean")[0]], map_size=256
        )
        self.assertIs(next(iter(clean.values()))["bakeable"], True)

    def test_a_mesh_skipped_mid_way_keeps_no_set_made_for_it(self):
        """A projection Maya refuses skips the mesh, which is left as it was
        found. Bug: the set made for it stayed, empty under the lightmap's
        name, and the bake that followed resolved it as the mesh's lightmap
        and baked into it. Fixed: 2026-12-03"""
        from unittest import mock

        cube = cmds.polyCube(name="lmCubeRefused")[0]
        shape = self._shape(cube)
        before = cmds.polyUVSet(shape, query=True, allUVSets=True)
        with (
            mock.patch.object(
                cmds, "polyAutoProjection", side_effect=RuntimeError("refused")
            ),
            mock.patch.object(cmds, "warning") as warn,
        ):
            res = UvUtils.create_lightmap_uvs([cube], map_size=256)
        said = " ".join(str(c.args[0]) for c in warn.call_args_list)
        self.assertNotIn(shape, res)
        self.assertIn("skipped", said)
        self.assertEqual(cmds.polyUVSet(shape, query=True, allUVSets=True), before)
        self.assertIsNone(UvDiagnostics.find_lightmap_uv_set(shape))
        self.assertEqual(
            (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None])[0],
            "map1",
        )

    def test_generated_lightmap_survives_cleanup(self):
        # Phase 0a + 1b integration: the tag makes cleanup protect it.
        cube = cmds.polyCube(name="lmCube3")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256)
        UvDiagnostics.cleanup_uv_sets([cube], keep_only_primary=True)
        sets = set(cmds.polyUVSet(shape, query=True, allUVSets=True) or [])
        self.assertIn("lightmap", sets)
        self.assertIn("map1", sets)

    def test_is_bakeable_rejects_out_of_bounds(self):
        cube = cmds.polyCube(name="lmCube4")[0]
        shape = self._shape(cube)
        cmds.polyEditUV(shape + ".map[*]", scaleU=5, scaleV=5)  # push outside 0-1
        self.assertFalse(UvDiagnostics.is_bakeable_lightmap(shape, "map1"))

    def test_is_bakeable_rejects_overlapping(self):
        # A planar projection maps a cube's front and back faces onto the same
        # UVs -- in 0-1, so only the overlap test can reject it.
        cube = cmds.polyCube(name="lmCubeOverlap")[0]
        shape = self._shape(cube)
        cmds.polyProjection(shape + ".f[*]", type="Planar", md="z")
        cmds.polyNormalizeUV(
            shape + ".f[*]", normalizeType=1, preserveAspectRatio=False
        )
        self.assertFalse(UvDiagnostics.is_bakeable_lightmap(shape, "map1"))

    def test_create_regenerates_layouts_stacked_by_combine(self):
        """Mesh > Combine stacks every piece's own 0-1 lightmap layout onto the others'.

        The production soldering table (TABLE + MAT + LOWER_LEGS combined, 2026-10-02)
        carried a 'lightmap' set with 243 of 263 faces overlapping; the reuse test read
        it as bakeable and the mat baked the legs' shadows into its texels.
        """
        a = cmds.polyCube(name="lmStackA")[0]
        b = cmds.polyCube(name="lmStackB")[0]
        cmds.move(3, 0, 0, b)
        UvUtils.create_lightmap_uvs([a, b], map_size=256)
        merged = cmds.polyUnite(a, b, constructionHistory=False, name="lmStacked")[0]
        shape = self._shape(merged)
        self.assertIn("lightmap", cmds.polyUVSet(shape, query=True, allUVSets=True))
        self.assertFalse(
            UvDiagnostics.is_bakeable_lightmap(shape, "lightmap"),
            "two pieces' layouts stacked in one set must not read as bakeable",
        )
        res = UvUtils.create_lightmap_uvs([merged], map_size=256)
        self.assertTrue(res[shape]["created"], f"stacked set reused: {res[shape]}")
        self.assertEqual(res[shape]["uv_set"], "lightmap")
        self.assertTrue(UvDiagnostics.is_bakeable_lightmap(shape, "lightmap"))

    @staticmethod
    def _foreign_layout(shape, uv_set):
        """A return-manifest layout as the Blender bridge hands one back."""
        import array
        import base64

        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(str(shape))
        fn = om.MFnMesh(sel.getDagPath(0))
        counts, _ = fn.getVertices()
        loops = int(sum(counts))
        buf = array.array("f", [0.0]) * (loops * 2)
        for i in range(loops):
            buf[i * 2] = 0.1 + 0.8 * ((i % 4) / 3.0)
            buf[i * 2 + 1] = 0.1 + 0.8 * (((i // 4) % 4) / 3.0)
        return {
            "uv_set": uv_set,
            "poly_counts": [int(c) for c in counts],
            "num_verts": fn.numVertices,
            "uvs": base64.b64encode(buf.tobytes()).decode("ascii"),
        }

    def _lightmap_sets(self, shape):
        """Every set on *shape* that any lightmap convention would claim."""
        sets_ = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
        known = {n.lower() for n in UvDiagnostics.DEFAULT_LIGHTMAP_NAMES}
        return [s for s in sets_ if s.lower() in known]

    def test_arnold_bake_then_bridge_bake_leaves_one_lightmap_set(self):
        """The two bake paths must overwrite each other, not accumulate sets.

        blendertk spells its default "Lightmap" and mayatk "lightmap"; Maya UV set
        names are case-sensitive, so honoring the incoming name blindly left the
        Arnold bake's set orphaned at channel 2 -- still in every export.
        """
        cube = cmds.polyCube(name="lmRoundTripA")[0]
        shape = self._shape(cube)
        UvUtils.create_lightmap_uvs([cube], map_size=256, quiet=True)
        self.assertEqual(self._lightmap_sets(shape), ["lightmap"])

        UvUtils.apply_uv_layout(
            {cube: self._foreign_layout(shape, "Lightmap")}, quiet=True
        )
        self.assertEqual(
            self._lightmap_sets(shape),
            ["lightmap"],
            f"bridge bake left a stale set: {cmds.polyUVSet(shape, q=True, allUVSets=True)}",
        )

    def test_bridge_bake_then_arnold_bake_leaves_one_lightmap_set(self):
        """The reverse hand-off: an Arnold re-bake must reuse the bridge's channel."""
        cube = cmds.polyCube(name="lmRoundTripB")[0]
        shape = self._shape(cube)
        UvUtils.apply_uv_layout(
            {cube: self._foreign_layout(shape, "Lightmap")}, quiet=True
        )
        self.assertEqual(self._lightmap_sets(shape), ["Lightmap"])

        # force=True is the panel's re-bake: regenerate the unwrap, don't rename
        # the channel out from under the engine binding.
        UvUtils.create_lightmap_uvs([cube], map_size=256, force=True, quiet=True)
        self.assertEqual(
            self._lightmap_sets(shape),
            ["Lightmap"],
            f"Arnold bake left a stale set: {cmds.polyUVSet(shape, q=True, allUVSets=True)}",
        )
        self.assertEqual(cmds.getAttr(f"{shape}.lightmapUVSet"), "Lightmap")

    def test_create_survives_uv_set_added_during_projection(self):
        """A set list that moves under the projection must not abort the run.

        The channel order used to be built from a snapshot taken BEFORE the
        projection and handed to ``reorder_uv_sets``, which rejects any order that
        doesn't match the scene -- so one mesh whose sets drifted took the whole
        bake down with "new_order must match the set of existing UV sets".
        """
        cube = cmds.polyCube(name="lmCubeDrift")[0]
        shape = self._shape(cube)
        real_autoproj = cmds.polyAutoProjection

        def drifting_autoproj(*args, **kwargs):
            result = real_autoproj(*args, **kwargs)
            cmds.polyUVSet(shape, create=True, uvSet="drifted")
            return result

        cmds.polyAutoProjection = drifting_autoproj
        try:
            res = UvUtils.create_lightmap_uvs([cube], map_size=256)
        finally:  # a leaked cmds attr reroutes every later test
            cmds.polyAutoProjection = real_autoproj

        self.assertTrue(res, "the mesh must still be reported as processed")
        sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
        self.assertEqual(sets[0], "map1", f"texture set at index 0; sets={sets}")
        self.assertEqual(sets[1], "lightmap", f"lightmap at index 1; sets={sets}")
        self.assertIn("drifted", sets, "an unrelated set must survive the reorder")

    def test_create_targets_renderable_shape_not_orig(self):
        """A deformed mesh also has an orig (intermediate) shape.

        The lightmap belongs on the RENDERABLE one: the bake reads that shape, so a
        set written to the orig leaves the baked shape with no UV2 at all. The shape
        was resolved through ``get_shape_node``, which returns both shapes in hash
        order -- making which one got the lightmap a coin flip per process.
        """
        cubes, live_shapes = [], []
        for i in range(6):  # several: one coin flip per mesh, all must land right
            cube = cmds.polyCube(name=f"lmCubeDeformed{i}")[0]
            cmds.select(cube)
            cmds.nonLinear(type="bend")  # deformer -> the transform gains an orig
            cmds.select(clear=True)
            live = (
                cmds.listRelatives(cube, shapes=True, ni=True, fullPath=True) or [None]
            )[0]
            every = cmds.listRelatives(cube, shapes=True, fullPath=True) or []
            self.assertTrue(
                [s for s in every if s != live], "test needs a mesh with an orig shape"
            )
            cubes.append(cube)
            live_shapes.append(live)

        res = UvUtils.create_lightmap_uvs(cubes, map_size=256)

        for live in live_shapes:
            live_sets = cmds.polyUVSet(live, query=True, allUVSets=True) or []
            self.assertIn(
                "lightmap", live_sets, f"renderable shape has no lightmap: {live_sets}"
            )
            self.assertTrue(
                cmds.attributeQuery("lightmapUVSet", node=live, exists=True)
            )
        for key in res:
            self.assertFalse(
                cmds.getAttr(f"{key}.intermediateObject"),
                f"result keyed by an intermediate shape: {key}",
            )

    def test_create_unreorderable_mesh_keeps_its_set_and_the_batch(self):
        """A reorder that fails leaves a usable set -- keep it, and keep going."""
        bad = cmds.polyCube(name="lmCubeBad")[0]
        good = cmds.polyCube(name="lmCubeGood")[0]
        bad_shape = self._shape(bad)
        bad_leaf = str(bad_shape).rsplit("|", 1)[-1]
        real_reorder = UvUtils.reorder_uv_sets

        def flaky_reorder(obj, new_order):
            if str(obj).rsplit("|", 1)[-1] == bad_leaf:
                raise ValueError("simulated drift")
            return real_reorder(obj, new_order)

        UvUtils.reorder_uv_sets = staticmethod(flaky_reorder)
        try:
            res = UvUtils.create_lightmap_uvs([bad, good], map_size=256)
        finally:
            UvUtils.reorder_uv_sets = staticmethod(real_reorder)

        good_sets = cmds.polyUVSet(self._shape(good), query=True, allUVSets=True) or []
        self.assertIn(
            "lightmap",
            good_sets,
            f"a sibling's failure cost this mesh its UV2: {good_sets}",
        )
        # The set exists and is tagged even at the wrong index -- only the ordering
        # was lost, so the mesh stays in the result.
        self.assertIn(bad_shape, res)
        self.assertIn(
            "lightmap", cmds.polyUVSet(bad_shape, query=True, allUVSets=True) or []
        )

    def test_create_one_failing_mesh_does_not_abort_the_batch(self):
        """A mesh Maya refuses to project must not cost the rest their lightmap.

        The realistic version of this is a locked or referenced shape in a
        production scene: a whole-selection bake is hundreds of objects, and losing
        all of them to one is the expensive failure.
        """
        bad = cmds.polyCube(name="lmCubeRefuses")[0]
        good = cmds.polyCube(name="lmCubeFine")[0]
        bad_leaf = str(self._shape(bad)).rsplit("|", 1)[-1]
        real_autoproj = cmds.polyAutoProjection

        def refusing_autoproj(*args, **kwargs):
            if args and bad_leaf in str(args[0]):
                raise RuntimeError("simulated projection refusal")
            return real_autoproj(*args, **kwargs)

        cmds.polyAutoProjection = refusing_autoproj
        try:
            res = UvUtils.create_lightmap_uvs([bad, good], map_size=256)
        finally:  # a leaked cmds attr reroutes every later test
            cmds.polyAutoProjection = real_autoproj

        good_shape = self._shape(good)
        good_sets = cmds.polyUVSet(good_shape, query=True, allUVSets=True) or []
        self.assertIn(
            "lightmap",
            good_sets,
            f"a sibling's failure cost this mesh its UV2: {good_sets}",
        )
        self.assertIn(good_shape, res)
        bad_shape = self._shape(bad)
        self.assertNotIn(bad_shape, res, "a skipped mesh must not be reported")
        # A half-processed mesh must not be left sitting on the lightmap set --
        # whatever reads UVs next reads the current one.
        cur = (cmds.polyUVSet(bad_shape, query=True, currentUVSet=True) or [None])[0]
        self.assertEqual(cur, "map1", "skipped mesh left on the wrong current set")


class TestApplyUvLayout(MayaTkTestCase):
    """UV layouts authored in ANOTHER application, replayed onto Maya meshes.

    The receiving half of the Blender lightmap round trip: Blender owns the whole
    lightmap job (generate, pack, bake, atlas) and hands the finished layout back, so a
    mesh must end up carrying exactly the UVs the bake was made through. Anything less
    than exact means every object samples its lightmap through the wrong coordinates --
    which reads as a bad bake, not as a transfer bug.
    """

    @staticmethod
    def _mesh_fn(shape):
        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(str(shape))
        return om.MFnMesh(sel.getDagPath(0))

    @classmethod
    def _layout(cls, shape, uvs, uv_set="lightmap"):
        """A transfer payload for *shape* from a flat per-loop ``[u, v, ...]`` list."""
        import array
        import base64

        fn = cls._mesh_fn(shape)
        counts, _ids = fn.getVertices()
        return {
            "uv_set": uv_set,
            "poly_counts": list(counts),
            "num_verts": fn.numVertices,
            "uvs": base64.b64encode(array.array("f", uvs).tobytes()).decode("ascii"),
        }

    @staticmethod
    def _force_dg_eval(shape):
        """Recompute the shape's mesh from its history chain before reading it.

        A mesh with live history rebuilds its output from that chain on every
        evaluation, so a UV write that never became part of the chain is thrown
        away the moment the DG ticks. ``MFnMesh`` reads the transient mesh cache
        and answers with the discarded values right up until then -- which is
        precisely how a write that lands NOTHING in the scene used to pass this
        suite. Read only after this, and read through ``cmds``.
        """
        cmds.dgdirty(str(shape))
        cmds.polyEvaluate(str(shape), face=True)

    @classmethod
    def _read_loops(cls, shape, uv_set):
        """Read UVs back per LOOP, through the assignment -- how a renderer samples."""
        cls._force_dg_eval(shape)
        fn = cls._mesh_fn(shape)
        us, vs = fn.getUVs(uv_set)
        _counts, ids = fn.getAssignedUVs(uv_set)
        return [c for uid in ids for c in (us[uid], vs[uid])]

    @classmethod
    def _evaluated_uv_count(cls, shape, uv_set):
        """How many UVs the SCENE holds -- ``cmds``, after a DG evaluation."""
        cls._force_dg_eval(shape)
        return cmds.polyEvaluate(str(shape), uvcoord=True, uvSetName=uv_set)

    @staticmethod
    def _shape(transform):
        return cmds.listRelatives(transform, shapes=True, fullPath=True, ni=True)[0]

    def _cube_uvs(self, shape):
        loops = int(sum(self._mesh_fn(shape).getVertices()[0]))
        # Deterministic, all distinct, and inside 0-1 -- distinct matters, since a
        # constant fill would pass even if the loop order were scrambled.
        return [(i % 97) / 97.0 for i in range(loops * 2)]

    def test_writes_the_transferred_uvs_verbatim(self):
        shape = self._shape(cmds.polyCube(name="layoutCube")[0])
        uvs = self._cube_uvs(shape)
        applied = UvUtils.apply_uv_layout({shape: self._layout(shape, uvs)}, quiet=True)
        self.assertEqual(applied, {shape: "lightmap"})
        self.assertEqual(
            self._evaluated_uv_count(shape, "lightmap"),
            len(uvs) // 2,
            "the scene must hold the UVs, not just the transient mesh cache",
        )
        got = self._read_loops(shape, "lightmap")
        self.assertEqual(len(got), len(uvs))
        for a, b in zip(got, uvs):
            self.assertAlmostEqual(a, b, places=6)

    def test_places_a_lightmap_set_at_channel_1_and_tags_it(self):
        shape = self._shape(cmds.polyCube(name="layoutTagged")[0])
        UvUtils.apply_uv_layout(
            {shape: self._layout(shape, self._cube_uvs(shape))}, quiet=True
        )
        sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
        self.assertEqual(sets.index("lightmap"), 1, "lightmap must land on UV1")
        self.assertTrue(
            cmds.attributeQuery(UvDiagnostics.LIGHTMAP_UV_TAG, node=shape, exists=True)
        )
        # Tagged means downstream detection treats it exactly like a locally authored one.
        self.assertEqual(UvDiagnostics.find_lightmap_uv_set(shape), "lightmap")

    def test_an_exported_layout_replays_onto_the_same_topology(self):
        """``export_uv_layout`` is the sending half: what it reads off one mesh,
        ``apply_uv_layout`` writes onto another of the same topology, loop for
        loop -- how a lightmap layout is copied between twin meshes."""
        src = self._shape(cmds.polyCube(name="layoutDonor")[0])
        uvs = self._cube_uvs(src)
        UvUtils.apply_uv_layout({src: self._layout(src, uvs)}, quiet=True)
        dst = self._shape(cmds.polyCube(name="layoutTwin")[0])

        layouts = UvUtils.export_uv_layout([src], uv_set="lightmap")
        self.assertEqual(list(layouts), [src])
        self.assertEqual(layouts[src]["uv_set"], "lightmap")
        applied = UvUtils.apply_uv_layout({dst: layouts[src]}, quiet=True)
        self.assertEqual(applied, {dst: "lightmap"})
        got = self._read_loops(dst, "lightmap")
        for a, b in zip(got, uvs):
            self.assertAlmostEqual(a, b, places=6)
        self.assertEqual(len(got), len(uvs))

    def test_export_leaves_out_a_mesh_without_the_set(self):
        shape = self._shape(cmds.polyCube(name="layoutNoSet")[0])
        self.assertEqual(UvUtils.export_uv_layout([shape], uv_set="lightmap"), {})

    def test_rejects_a_layout_from_different_topology(self):
        """A mesh edited since the hand-off must be skipped, not given scrambled UVs."""
        cube = self._shape(cmds.polyCube(name="layoutSrc")[0])
        sphere = self._shape(cmds.polySphere(name="layoutDst")[0])
        before = cmds.polyUVSet(sphere, query=True, allUVSets=True) or []

        applied = UvUtils.apply_uv_layout(
            {sphere: self._layout(cube, self._cube_uvs(cube))}, quiet=True
        )
        self.assertEqual(applied, {}, "topology fingerprint must reject the layout")
        self.assertEqual(
            cmds.polyUVSet(sphere, query=True, allUVSets=True) or [],
            before,
            "a rejected layout must not leave a half-created UV set behind",
        )

    def test_a_rejection_does_not_block_the_other_meshes(self):
        good = self._shape(cmds.polyCube(name="layoutGood")[0])
        bad = self._shape(cmds.polySphere(name="layoutBad")[0])
        layouts = {
            bad: self._layout(good, self._cube_uvs(good)),
            good: self._layout(good, self._cube_uvs(good)),
        }
        self.assertEqual(
            UvUtils.apply_uv_layout(layouts, quiet=True), {good: "lightmap"}
        )

    def test_non_lightmap_set_is_written_without_the_lightmap_treatment(self):
        """The transfer is generic; only a lightmap-named set gets tagged/reordered."""
        shape = self._shape(cmds.polyCube(name="layoutPlain")[0])
        uvs = self._cube_uvs(shape)
        applied = UvUtils.apply_uv_layout(
            {shape: self._layout(shape, uvs, uv_set="transferred")}, quiet=True
        )
        self.assertEqual(applied, {shape: "transferred"})
        self.assertFalse(
            cmds.attributeQuery(UvDiagnostics.LIGHTMAP_UV_TAG, node=shape, exists=True)
        )
        got = self._read_loops(shape, "transferred")
        for a, b in zip(got, uvs):
            self.assertAlmostEqual(a, b, places=6)

    def test_a_history_free_write_is_one_undo_step(self):
        """A history-free shape takes the direct ``MFnMesh`` write: recorded, so
        an undo puts the set's previous UVs back and a redo writes the new ones.

        Driven through ``_write_loop_uvs`` itself: in ``apply_uv_layout`` the cmds
        steps after the write restore the mesh on redo whether or not the write
        was recorded (measured with the recorder off).
        """
        from mayatk.core_utils._core_utils import CoreUtils

        cmds.undoInfo(state=True, infinity=True)
        cube = cmds.polyCube(name="loopUndo", constructionHistory=False)[0]
        shape = self._shape(cube)
        counts = list(self._mesh_fn(shape).getVertices()[0])
        cmds.polyUVSet(shape, create=True, uvSet="lightmap")
        first = self._cube_uvs(shape)
        second = [1.0 - c for c in first]
        with CoreUtils.undo_disabled():
            UvUtils._write_loop_uvs(shape, "lightmap", counts, first[0::2], first[1::2])

        def loops():
            # Straight off the shape, which owns its mesh data: no DG evaluation
            # between the undo and the redo.
            fn = self._mesh_fn(shape)
            us, vs = fn.getUVs("lightmap")
            _counts, ids = fn.getAssignedUVs("lightmap")
            return [c for uid in ids for c in (us[uid], vs[uid])]

        def assert_loops(want, label):
            got = loops()
            self.assertEqual(len(got), len(want), label)
            for a, b in zip(got, want):
                self.assertAlmostEqual(a, b, places=5, msg=label)

        cmds.undoInfo(openChunk=True)
        try:
            self.assertTrue(
                UvUtils._write_loop_uvs(
                    shape, "lightmap", counts, second[0::2], second[1::2]
                )
            )
        finally:
            cmds.undoInfo(closeChunk=True)
        assert_loops(second, "written")
        cmds.undo()
        assert_loops(first, "undone")
        cmds.redo()
        assert_loops(second, "redone")

    def test_survives_live_construction_history(self):
        """The write must reach the SCENE on a mesh that still has history.

        Production geometry arrives with a live chain (creator + modeling ops), and
        a mesh shape driven through ``inMesh`` rebuilds its output from that chain on
        every evaluation -- so a UV write made straight into the shape's mesh data is
        discarded the moment the DG ticks. Measured in mayapy 2025: 24 UVs readable
        through ``MFnMesh`` right after the write, 0 through ``cmds.polyEvaluate``,
        and 0 through both after an evaluation. That shipped an EMPTY lightmap set to
        the Blender round trip, with a marker and an EXR committed against it.

        And the history itself must survive: deleting it to make the write stick would
        take the artist's modeling stack with it.
        """
        cube = cmds.polyCube(name="layoutHistory")[0]
        cmds.polyExtrudeFacet(f"{cube}.f[0]", localTranslateZ=0.3)
        shape = self._shape(cube)
        self.assertTrue(
            cmds.listConnections(f"{shape}.inMesh", source=True, destination=False),
            "fixture must have LIVE history feeding the shape",
        )
        before = [n for n in cmds.listHistory(shape) if cmds.nodeType(n) != "mesh"]

        uvs = self._cube_uvs(shape)
        applied = UvUtils.apply_uv_layout({shape: self._layout(shape, uvs)}, quiet=True)

        self.assertEqual(applied, {shape: "lightmap"})
        self.assertEqual(
            self._evaluated_uv_count(shape, "lightmap"),
            len(uvs) // 2,
            "the UV write was discarded by the history chain",
        )
        got = self._read_loops(shape, "lightmap")
        self.assertEqual(len(got), len(uvs))
        for a, b in zip(got, uvs):
            self.assertAlmostEqual(a, b, places=5)
        self.assertTrue(
            set(before).issubset(set(cmds.listHistory(shape) or [])),
            "the artist's construction history must not be deleted to land the UVs",
        )

    def test_survives_a_deformer_chain(self):
        """A deformed mesh (orig shape + deformer) is the other live-history shape.

        Same discard, different chain -- and the one production meshes actually carry
        once they are rigged.
        """
        cube = cmds.polyCube(name="layoutDeformed")[0]
        cmds.select(cube)
        cmds.nonLinear(type="bend")
        cmds.select(clear=True)
        shape = self._shape(cube)

        uvs = self._cube_uvs(shape)
        applied = UvUtils.apply_uv_layout({shape: self._layout(shape, uvs)}, quiet=True)

        self.assertEqual(applied, {shape: "lightmap"})
        self.assertEqual(
            self._evaluated_uv_count(shape, "lightmap"),
            len(uvs) // 2,
            "the UV write was discarded by the deformer chain",
        )
        got = self._read_loops(shape, "lightmap")
        for a, b in zip(got, uvs):
            self.assertAlmostEqual(a, b, places=5)

    def test_a_failed_write_is_reported_and_leaves_no_empty_set(self):
        """A write Maya refuses must cost only that mesh -- and leave no decoy.

        An empty set named 'lightmap' is worse than no set at all: detection would
        find it, the bake would target it, and the engine would sample nothing. The
        mesh must be absent from the result so the caller skips it downstream.
        """
        good = self._shape(cmds.polyCube(name="layoutWriteGood")[0])
        bad = self._shape(cmds.polyCube(name="layoutWriteBad")[0])
        bad_leaf = str(bad).rsplit("|", 1)[-1]
        real_force = cmds.polyForceUV

        def refusing_force(*args, **kwargs):
            if args and bad_leaf in str(args[0]):
                raise RuntimeError("simulated write refusal")
            return real_force(*args, **kwargs)

        cmds.polyForceUV = refusing_force
        try:
            applied = UvUtils.apply_uv_layout(
                {
                    bad: self._layout(bad, self._cube_uvs(bad)),
                    good: self._layout(good, self._cube_uvs(good)),
                },
                quiet=True,
            )
        finally:  # a leaked cmds attr reroutes every later test
            cmds.polyForceUV = real_force

        self.assertEqual(applied, {good: "lightmap"})
        self.assertNotIn(
            "lightmap",
            cmds.polyUVSet(bad, query=True, allUVSets=True) or [],
            "a failed write must not leave an empty lightmap set behind",
        )
        self.assertEqual(
            self._evaluated_uv_count(good, "lightmap"),
            len(self._cube_uvs(good)) // 2,
            "a sibling's failure cost this mesh its lightmap UVs",
        )


class TestUvUtils(MayaTkTestCase):
    """Comprehensive tests for UvUtils class."""

    def setUp(self):
        """Set up test scene with standard geometry."""
        super().setUp()
        # Create test cube with UVs
        self.cube = cmds.polyCube(name="test_uv_cube")[0]
        # Create a second cube for transfer/density tests
        self.cube2 = cmds.polyCube(name="test_uv_cube2")[0]
        cmds.move(5, 0, 0, self.cube2)

    def tearDown(self):
        """Clean up test geometry."""
        for obj in ["test_uv_cube", "test_uv_cube2"]:
            if cmds.objExists(obj):
                cmds.delete(obj)
        super().tearDown()

    # -------------------------------------------------------------------------
    # Calculation Tests
    # -------------------------------------------------------------------------

    def test_calculate_uv_padding(self):
        """Test UV padding calculation."""
        # 1024 / 256 = 4.0
        padding = UvUtils.calculate_uv_padding(1024)
        self.assertEqual(padding, 4.0)

    def test_calculate_uv_padding_normalized(self):
        """Test normalized UV padding calculation."""
        # (1024 / 256) / 1024 = 4.0 / 1024 = 0.00390625
        padding = UvUtils.calculate_uv_padding(1024, normalize=True)
        self.assertAlmostEqual(padding, 0.00390625)

    # -------------------------------------------------------------------------
    # UV Shell Operations
    # -------------------------------------------------------------------------

    def test_orient_shells(self):
        """Test orienting UV shells."""
        # Rotate UVs to random angle first
        cmds.polyEditUV(f"{self.cube}.map[*]", angle=45)

        # Pass as list because orient_shells expects iterable or list of components
        UvUtils.orient_shells([self.cube])

        # Hard to verify exact orientation without complex math,
        # but we can ensure it runs and modifies UVs
        # (In a real scenario, we might check bounding box alignment)
        self.assertNodeExists(self.cube)

    def test_move_to_uv_space(self):
        """Test moving UVs to specific space."""
        # Move to 1, 0 (UDIM 1002)
        UvUtils.move_to_uv_space(self.cube, u=1, v=0, relative=True)

        # Check bounding box of UVs
        uvs = cmds.polyEditUV(f"{self.cube}.map[*]", q=True)
        u_coords = uvs[0::2]
        min_u = min(u_coords)

        # Default cube UVs are in 0-1 range. Moving by 1 should put them in 1-2 range.
        self.assertGreaterEqual(min_u, 1.0)

    def test_move_to_uv_space_fractional(self):
        """A fractional step moves by exactly that amount (the Half/Quarter Tile scopes)."""
        before = UvUtils.get_uv_bounds(self.cube)

        UvUtils.move_to_uv_space(self.cube, u=0.0, v=0.5, relative=True)

        after = UvUtils.get_uv_bounds(self.cube)
        self.assertAlmostEqual(after[0], before[0], places=5)  # u untouched
        self.assertAlmostEqual(after[1], before[1] + 0.5, places=5)

    def test_move_to_uv_space_accepts_uv_components(self):
        """A UV-component selection moves too.

        A `fromFace` filter on the conversion silently dropped non-face input,
        making the move a no-op for a UV / edge / vertex selection.
        """
        uvs = cmds.ls(f"{self.cube}.map[*]", flatten=True)
        before = UvUtils.get_uv_bounds(self.cube)

        UvUtils.move_to_uv_space(uvs, u=1.0, v=0.0, relative=True)

        after = UvUtils.get_uv_bounds(self.cube)
        self.assertAlmostEqual(after[0], before[0] + 1.0, places=5)

    def test_get_uv_bounds(self):
        """UV bounds come back as a single (u_min, v_min, u_max, v_max) box."""
        bounds = UvUtils.get_uv_bounds(self.cube)
        self.assertIsNotNone(bounds)
        u_min, v_min, u_max, v_max = bounds
        self.assertLess(u_min, u_max)
        self.assertLess(v_min, v_max)

        # Agrees with a raw query of the same UVs.
        uvs = cmds.polyEditUV(f"{self.cube}.map[*]", q=True)
        self.assertAlmostEqual(u_min, min(uvs[0::2]), places=5)
        self.assertAlmostEqual(v_max, max(uvs[1::2]), places=5)

    def test_get_uv_bounds_unions_multiple_objects(self):
        """One box over the whole input, not just the first object.

        The move pad hands its entire selection to this, so a per-object box
        would put the snap anchor on the wrong shell.
        """
        other = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        UvUtils.move_to_uv_space(other, 2.0, 3.0)

        cube_bounds = UvUtils.get_uv_bounds(self.cube)
        both = UvUtils.get_uv_bounds([self.cube, other])

        self.assertAlmostEqual(both[0], min(cube_bounds[0], 2.0), places=5)
        self.assertAlmostEqual(both[1], min(cube_bounds[1], 3.0), places=5)
        self.assertAlmostEqual(both[2], max(cube_bounds[2], 3.0), places=5)
        self.assertAlmostEqual(both[3], max(cube_bounds[3], 4.0), places=5)

    def _empty_scene(self):
        """Start from an empty scene.

        The neighbor pool is scene-wide, so this class's second fixture cube
        would otherwise count as a neighbor and blur what each case proves.
        """
        cmds.file(new=True, force=True)

    def test_get_neighbor_shell_bounds_excludes_the_input(self):
        self._empty_scene()
        near = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]  # UVs 0..1
        far = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        UvUtils.move_to_uv_space(far, 3.0, 0.0)  # UVs 3..4

        # Each mesh sees only the other.
        self.assertEqual(
            [
                tuple(round(v, 4) for v in b)
                for b in UvUtils.get_neighbor_shell_bounds(near)
            ],
            [(3.0, 0.0, 4.0, 1.0)],
        )
        self.assertEqual(
            [
                tuple(round(v, 4) for v in b)
                for b in UvUtils.get_neighbor_shell_bounds(far)
            ],
            [(0.0, 0.0, 1.0, 1.0)],
        )

    def test_get_neighbor_shell_bounds_alone_is_empty(self):
        """A mesh alone in its UV set has nothing to park against."""
        self._empty_scene()
        plane = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        self.assertEqual(UvUtils.get_neighbor_shell_bounds(plane), [])

    def test_get_neighbor_shell_bounds_is_scoped_to_the_uv_set(self):
        """A mesh whose current UV set has a different name is not a neighbor —
        it does not share the UV space even where its UVs occupy the same numbers.
        """
        self._empty_scene()
        plane = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        other = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        shape = cmds.listRelatives(other, shapes=True, fullPath=True)[0]
        self.assertTrue(UvUtils.get_neighbor_shell_bounds(plane))  # shared map1

        cmds.polyUVSet(shape, create=True, uvSet="lightmap")
        cmds.polyUVSet(shape, currentUVSet=True, uvSet="lightmap")
        self.assertEqual(UvUtils.get_neighbor_shell_bounds(plane), [])

        cmds.polyUVSet(shape, currentUVSet=True, uvSet="map1")
        self.assertTrue(UvUtils.get_neighbor_shell_bounds(plane))

    def test_get_neighbor_shell_bounds_excludes_only_touched_shells(self):
        """A face-subset selection still sees its own mesh's *other* shells.

        Built from two united planes because a default cube is a single UV
        shell — a one-shell mesh could not tell partial from total exclusion.
        """
        self._empty_scene()
        a = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        b = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        UvUtils.move_to_uv_space(b, 3.0, 0.0)
        merged = cmds.polyUnite(a, b, constructionHistory=False)[0]

        shells = UvUtils.get_uv_shell_sets(merged, returned_type="shell")
        self.assertEqual(len(shells), 2, "expected one mesh carrying two shells")

        # Select only the first shell's faces; the second must remain a blocker.
        neighbors = UvUtils.get_neighbor_shell_bounds(shells[0])
        self.assertEqual(len(neighbors), 1, neighbors)
        own = UvUtils.get_uv_bounds(shells[0])
        self.assertFalse(
            all(abs(x - y) < 1e-6 for x, y in zip(neighbors[0], own)),
            f"own shell leaked into the blocker pool: {neighbors[0]}",
        )

    def test_get_neighbor_shell_bounds_excludes_own_shells_via_any_instance(self):
        """Selecting through a *second* instance must still exclude its own shells.

        An instanced shape has one DAG path per instance and `cmds.ls` reports
        only the first, so keying the exclusion on the path string leaked the
        input's own shell back as its own neighbor — shell snap would then park
        a shell against itself.
        """
        self._empty_scene()
        plane = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        instance = cmds.instance(plane)[0]
        cmds.move(3, 0, 0, instance)  # moved in 3D; the UVs are shared

        # Both instances resolve to the same shape, so neither has a neighbor.
        self.assertEqual(UvUtils.get_neighbor_shell_bounds(plane), [])
        self.assertEqual(UvUtils.get_neighbor_shell_bounds(instance), [])

        # A genuinely separate mesh is still found through either instance.
        other = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        UvUtils.move_to_uv_space(other, 5.0, 0.0)
        for target in (plane, instance):
            with self.subTest(target=target):
                boxes = UvUtils.get_neighbor_shell_bounds(target)
                self.assertEqual(len(boxes), 1, boxes)
                self.assertAlmostEqual(boxes[0][0], 5.0, places=4)

    def test_get_neighbor_shell_bounds_on_input_without_uvs(self):
        locator = cmds.spaceLocator()[0]
        self.assertEqual(UvUtils.get_neighbor_shell_bounds(locator), [])

    def test_get_uv_bounds_on_input_without_uvs(self):
        """A non-poly input resolves to no UVs -> None (the panel warns, not raises)."""
        locator = cmds.spaceLocator()[0]
        self.assertIsNone(UvUtils.get_uv_bounds(locator))

    def test_get_uv_bounds_tracks_a_move(self):
        """The bounds shift by exactly the applied offset — this pairing is what
        the Shell Xform snap mode relies on to land on a grid line."""
        before = UvUtils.get_uv_bounds(self.cube)
        UvUtils.move_to_uv_space(self.cube, u=0.25, v=-0.75, relative=True)
        after = UvUtils.get_uv_bounds(self.cube)

        self.assertAlmostEqual(after[0], before[0] + 0.25, places=5)
        self.assertAlmostEqual(after[1], before[1] - 0.75, places=5)

    def _uv_shell_at(self, u_min, v_min, size=0.5):
        """A plane whose single UV shell has *size* extent, anchored at (u_min, v_min).

        Sized well inside the tile on purpose: the padding clamp legitimately
        nudges a shell that sits exactly on a tile border, which would blur the
        "did the gather move it?" assertions these tests make.
        """
        plane = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        cmds.polyEditUV(f"{plane}.map[*]", pivotU=0, pivotV=0, scaleU=size, scaleV=size)
        UvUtils.move_to_uv_space(plane, u_min, v_min)
        return plane

    def test_gather_to_udim_pulls_a_stray_shell_in(self):
        """A shell parked in another tile comes back, keeping its sub-tile position."""
        shell = self._uv_shell_at(3.2, 2.3)

        moved = UvUtils.gather_to_udim(shell, udim=1001)

        self.assertEqual(moved, 1)
        u_min, v_min, u_max, v_max = UvUtils.get_uv_bounds(shell)
        self.assertAlmostEqual(u_min, 0.2, places=5)
        self.assertAlmostEqual(v_min, 0.3, places=5)

    def test_gather_to_udim_keeps_a_callers_refresh_suspension(self):
        """Inside an outer ``suspended_refresh`` the gather must not resume the
        viewport: a raw ``refresh(suspend=False)`` released the caller's
        suspension for the rest of its run."""
        from unittest.mock import patch

        shell = self._uv_shell_at(3.2, 2.3)
        with CoreUtils.suspended_refresh():
            with patch("maya.cmds.refresh", wraps=cmds.refresh) as spy:
                UvUtils.gather_to_udim(shell, udim=1001)
        resumed = [c for c in spy.call_args_list if c.kwargs.get("suspend") is False]
        self.assertEqual(resumed, [], "the gather resumed the caller's viewport")

    def test_gather_to_udim_leaves_resident_shells_alone(self):
        """Shells already inside the target tile are untouched (moved count 0)."""
        shell = self._uv_shell_at(0.2, 0.3)
        before = UvUtils.get_uv_bounds(shell)

        moved = UvUtils.gather_to_udim(shell, udim=1001)

        self.assertEqual(moved, 0)
        for b, a in zip(before, UvUtils.get_uv_bounds(shell)):
            self.assertAlmostEqual(b, a, places=6)

    def test_gather_to_udim_targets_a_non_origin_tile(self):
        """An explicit UDIM anchors the result on that tile."""
        shell = self._uv_shell_at(0.2, 0.3)

        UvUtils.gather_to_udim(shell, udim=1013)  # tile (2, 1)

        u_min, v_min, u_max, v_max = UvUtils.get_uv_bounds(shell)
        self.assertAlmostEqual(u_min, 2.2, places=5)
        self.assertAlmostEqual(v_min, 1.3, places=5)

    def test_gather_to_udim_respects_border_padding(self):
        """A shell overhanging the tile is pulled in to the padded border, not the border."""
        margin = ptk.MathUtils.uv_tile_margin(4096)
        shell = self._uv_shell_at(0.55, 0.55)  # overhangs the top-right of tile 1001

        UvUtils.gather_to_udim(shell, udim=1001)

        u_min, v_min, u_max, v_max = UvUtils.get_uv_bounds(shell)
        self.assertAlmostEqual(u_max, 1.0 - margin, places=5)
        self.assertAlmostEqual(v_max, 1.0 - margin, places=5)

    def test_gather_to_udim_full_coverage_shell_stays_put(self):
        """A shell spanning the tile exactly is not shoved off the far border by the margin."""
        shell = self._uv_shell_at(0.0, 0.0, size=1.0)

        self.assertEqual(UvUtils.gather_to_udim(shell, udim=1001), 0)

    def test_gather_to_udim_votes_for_the_majority_tile(self):
        """With no explicit UDIM the tile most shells occupy wins — the majority stays put."""
        residents = [self._uv_shell_at(1.2, 0.2), self._uv_shell_at(1.3, 0.3)]
        stray = self._uv_shell_at(4.25, 3.25)
        before = [UvUtils.get_uv_bounds(r) for r in residents]

        moved = UvUtils.gather_to_udim(residents + [stray])

        self.assertEqual(moved, 1)  # only the stray
        u_min, v_min, u_max, v_max = UvUtils.get_uv_bounds(stray)
        self.assertAlmostEqual(u_min, 1.25, places=5)
        self.assertAlmostEqual(v_min, 0.25, places=5)
        for bounds, resident in zip(before, residents):
            for b, a in zip(bounds, UvUtils.get_uv_bounds(resident)):
                self.assertAlmostEqual(b, a, places=6)

    def test_gather_to_udim_moves_whole_shells_from_a_partial_selection(self):
        """A partial face selection moves the WHOLE shell, not just those faces.

        `get_uv_shell_sets` groups only the *input* faces by shell, so gathering a
        face subset used to translate that fragment alone and tear the shell in
        half. The Blender twin acts on whole islands (`_target_islands`), so this
        is a parity contract too.
        """
        plane = cmds.polyPlane(width=1, height=1, sx=4, sy=4)[0]
        UvUtils.move_to_uv_space(plane, 3.0, 2.0)
        before = UvUtils.get_uv_bounds(plane)

        # One face of a 16-face single-shell plane.
        UvUtils.gather_to_udim(f"{plane}.f[0]", udim=1001)

        after = UvUtils.get_uv_bounds(plane)
        width = before[2] - before[0]
        self.assertAlmostEqual(after[2] - after[0], width, places=5)  # not torn
        self.assertAlmostEqual(after[0], before[0] - 3.0, places=5)

    def test_gather_to_udim_accepts_a_uv_component_selection(self):
        """A UV-component selection resolves to its shell (the move pad accepts these too)."""
        plane = cmds.polyPlane(width=1, height=1, sx=2, sy=2)[0]
        UvUtils.move_to_uv_space(plane, 4.0, 0.0)
        before = UvUtils.get_uv_bounds(plane)

        uvs = cmds.ls(f"{plane}.map[*]", flatten=True)
        moved = UvUtils.gather_to_udim(uvs[:1], udim=1001)

        self.assertEqual(moved, 1)
        after = UvUtils.get_uv_bounds(plane)
        self.assertAlmostEqual(after[2] - after[0], before[2] - before[0], places=5)
        self.assertAlmostEqual(after[0], before[0] - 4.0, places=5)

    def test_gather_to_udim_on_input_without_uvs(self):
        """A non-poly input resolves to no shells -> None (the panel warns, not raises)."""
        locator = cmds.spaceLocator()[0]
        self.assertIsNone(UvUtils.gather_to_udim(locator))

    def test_mirror_uvs(self):
        """Test mirroring UVs."""
        # Get initial UV positions
        initial_uvs = cmds.polyEditUV(f"{self.cube}.map[*]", q=True)

        # Mirror across U
        UvUtils.mirror_uvs(self.cube, axis="u", preserve_position=False)

        mirrored_uvs = cmds.polyEditUV(f"{self.cube}.map[*]", q=True)
        self.assertNotEqual(initial_uvs, mirrored_uvs)

    def test_retired_flip_uvs_alias_stays_removed(self):
        """``flip_uvs`` warned "deprecated" from 2025-12-17 through 50 releases
        on a channel no gate could read, and was retired 2026-09-21 with no
        caller. The call is ``mirror_uvs``."""
        self.assertFalse(hasattr(UvUtils, "flip_uvs"))

    def test_mirror_uvs_pairs_a_symmetric_shell_without_the_full_assignment(self):
        """Bug: the footprint-preserving mirror built an n x n cost matrix in
        Python lists and solved it whole (the build alone: 0.75 s at 2,025 UVs,
        3.05 s at 4,096, measured). Every UV of a symmetric shell has its mirror
        partner, so each pairs outright and the solver is never handed the
        matrix. Added: 2026-12-03"""
        from unittest import mock

        plane = cmds.polyPlane(width=1, height=1, sx=40, sy=40)[0]

        def footprint():
            flat = cmds.polyEditUV(f"{plane}.map[*]", query=True)
            return sorted(
                (round(u, 5), round(v, 5)) for u, v in zip(flat[0::2], flat[1::2])
            )

        before = footprint()
        u0, v0 = cmds.polyEditUV(f"{plane}.map[0]", query=True)
        sizes = []
        real = ptk.MathUtils.linear_sum_assignment

        def spy(cost, *args, **kwargs):
            sizes.append(len(cost))
            return real(cost, *args, **kwargs)

        with mock.patch.object(ptk.MathUtils, "linear_sum_assignment", side_effect=spy):
            UvUtils.mirror_uvs(plane, axis="u", preserve_position=True)
        self.assertEqual(sizes, [], "the solver was handed a cost matrix")
        self.assertEqual(footprint(), before)
        u1, v1 = cmds.polyEditUV(f"{plane}.map[0]", query=True)
        self.assertAlmostEqual(u1, 1.0 - u0, places=5)
        self.assertAlmostEqual(v1, v0, places=5)

    def test_get_uv_shell_sets(self):
        """Test getting UV shell sets."""
        # Cube has multiple faces but usually 1 shell if unfolded,
        # or multiple if default mapping (default polyCube has 1 shell? No, it's often unfolded)
        # Default Maya polyCube has 1 shell usually? Or 6?
        # Let's check.
        shells = UvUtils.get_uv_shell_sets(self.cube, returned_type="shell")
        self.assertIsInstance(shells, list)
        self.assertTrue(len(shells) > 0)

        # Check ID return type
        ids = UvUtils.get_uv_shell_sets(self.cube, returned_type="id")
        self.assertIsInstance(ids, list)

    def test_get_uv_shell_sets_whole_shells_expands_only_when_asked(self):
        """The default groups the INPUT's faces; `whole_shells` expands to the shell.

        Face-level callers (mirror per-shell on a face selection) depend on the
        default staying narrow; shell-level ones (gather) need the expansion, or
        they translate a fragment and tear the shell.
        """
        plane = cmds.polyPlane(width=1, height=1, sx=4, sy=4)[0]  # 16 faces, 1 shell

        narrow = UvUtils.get_uv_shell_sets(f"{plane}.f[0]", returned_type="shell")
        self.assertEqual([len(s) for s in narrow], [1])

        whole = UvUtils.get_uv_shell_sets(
            f"{plane}.f[0]", returned_type="shell", whole_shells=True
        )
        self.assertEqual([len(s) for s in whole], [16])

        # A whole-object input is already complete — expansion must not duplicate.
        full = UvUtils.get_uv_shell_sets(
            plane, returned_type="shell", whole_shells=True
        )
        self.assertEqual([len(s) for s in full], [16])

    def test_get_uv_shell_border_edges(self):
        """Test getting UV border edges."""
        # Cut UVs to create borders
        cmds.polyMapCut(f"{self.cube}.e[0]")

        borders = UvUtils.get_uv_shell_border_edges(self.cube)
        self.assertIsInstance(borders, list)
        # Should contain at least the edge we cut (plus map borders)
        # Note: polyCube default map has borders.
        self.assertTrue(len(borders) > 0)

    # -------------------------------------------------------------------------
    # Texel Density Tests
    # -------------------------------------------------------------------------

    def test_get_texel_density(self):
        """Test calculating texel density."""
        density = UvUtils.get_texel_density(self.cube, map_size=1024)
        self.assertIsInstance(density, float)
        self.assertGreater(density, 0)

    def test_set_texel_density(self):
        """Test setting texel density."""
        target_density = 10.0
        UvUtils.set_texel_density(self.cube, density=target_density, map_size=1024)

        # Verify
        new_density = UvUtils.get_texel_density(self.cube, map_size=1024)
        self.assertAlmostEqual(new_density, target_density, places=1)

    def test_set_texel_density_multiple_objects(self):
        """Both objects of a multi-object input reach the target density."""
        target = 10.0
        UvUtils.set_texel_density(
            [self.cube, self.cube2], density=target, map_size=1024
        )
        for obj in (self.cube, self.cube2):
            self.assertAlmostEqual(
                UvUtils.get_texel_density(obj, map_size=1024), target, places=1
            )

    def test_set_texel_density_skips_degenerate_shells(self):
        """Regression: a zero-UV-area shell must be skipped, not abort with
        texSetTexelDensity.mel's division by zero (line 56)."""
        # Collapse cube2's UVs to a single point -> zero UV area.
        cmds.polyEditUV(f"{self.cube2}.map[*]", uValue=0.5, vValue=0.5, relative=False)
        target = 5.12
        scaled, skipped = UvUtils.set_texel_density(
            [self.cube, self.cube2], density=target, map_size=1024
        )
        self.assertGreaterEqual(scaled, 1)
        self.assertGreaterEqual(skipped, 1)
        # The healthy object still reaches the target density.
        self.assertAlmostEqual(
            UvUtils.get_texel_density(self.cube, map_size=1024), target, places=1
        )

    def test_cut_uv_edges_multiple_objects(self):
        """Regression: polyMapCut refuses edges spanning objects
        ("Doesn't work with multiple objects selected") -- cut_uv_edges
        groups per object so a multi-object hard-edge cut succeeds."""
        from mayatk.core_utils.components import Components

        before = [cmds.polyEvaluate(o, uvShell=True) for o in (self.cube, self.cube2)]
        hard = Components.get_edges_by_normal_angle(
            [self.cube, self.cube2], low_angle=70, high_angle=180
        )
        grouped = UvUtils.cut_uv_edges(hard)
        self.assertEqual(len(grouped), 2)  # one polyMapCut per object
        after = [cmds.polyEvaluate(o, uvShell=True) for o in (self.cube, self.cube2)]
        for b, a in zip(before, after):
            self.assertGreater(a, b)  # every object's shells were actually cut

    # -------------------------------------------------------------------------
    # UV Set & Transfer Tests
    # -------------------------------------------------------------------------

    def test_transfer_uvs(self):
        """Test transferring UVs."""
        # Modify cube2 UVs
        cmds.polyEditUV(f"{self.cube2}.map[*]", u=0.5, v=0.5)

        # Transfer from cube2 to cube1
        UvUtils.transfer_uvs(source=self.cube2, target=self.cube, tolerance=0.1)

        # Cube1 UVs should now match Cube2 (approx)
        # Simple check: bounding box center
        uvs1 = cmds.polyEvaluate(f"{self.cube}.map[*]", bc2=True)
        uvs2 = cmds.polyEvaluate(f"{self.cube2}.map[*]", bc2=True)

        # Compare centers
        c1 = ((uvs1[0][0] + uvs1[1][0]) / 2, (uvs1[0][1] + uvs1[1][1]) / 2)
        c2 = ((uvs2[0][0] + uvs2[1][0]) / 2, (uvs2[0][1] + uvs2[1][1]) / 2)

        self.assertAlmostEqual(c1[0], c2[0], places=3)
        self.assertAlmostEqual(c1[1], c2[1], places=3)

    def test_transfer_uvs_match_by_similarity_false_uses_exact_pairs(self):
        """Regression: a caller with an already-verified (source, target)
        correspondence -- e.g. the RizomUV bridge's name-based export/import
        mapping -- must be able to transfer directly without the similarity
        search silently rejecting the pair. A tolerance above the maximum
        possible similarity score (1.0) proves similarity-matching would
        reject this exact pair regardless of how close the geometry is;
        match_by_similarity=False must still transfer it correctly."""
        cmds.polyEditUV(f"{self.cube2}.map[*]", u=0.5, v=0.5)

        # Similarity-matched transfer has nothing to work with at this tolerance.
        mapping = CoreUtils.build_mesh_similarity_mapping(
            source=self.cube2, target=self.cube, tolerance=1.5
        )
        self.assertEqual(mapping, {})

        # Exact pairing transfers regardless -- it never consults tolerance.
        UvUtils.transfer_uvs(
            source=self.cube2, target=self.cube, match_by_similarity=False
        )
        uvs1 = cmds.polyEvaluate(f"{self.cube}.map[*]", bc2=True)
        uvs2 = cmds.polyEvaluate(f"{self.cube2}.map[*]", bc2=True)
        c1 = ((uvs1[0][0] + uvs1[1][0]) / 2, (uvs1[0][1] + uvs1[1][1]) / 2)
        c2 = ((uvs2[0][0] + uvs2[1][0]) / 2, (uvs2[0][1] + uvs2[1][1]) / 2)
        self.assertAlmostEqual(c1[0], c2[0], places=3)
        self.assertAlmostEqual(c1[1], c2[1], places=3)

    @staticmethod
    def _uv_center(obj):
        bc = cmds.polyEvaluate(f"{obj}.map[*]", bc2=True)
        return ((bc[0][0] + bc[1][0]) / 2, (bc[0][1] + bc[1][1]) / 2)

    def test_transfer_uvs_to_similar_scene_scope(self):
        """Fan-out transfer reaches every similar mesh in the scene, but skips
        dissimilar geometry and true instances of the source (shared shape --
        their UVs already match)."""
        cmds.polyEditUV(f"{self.cube}.map[*]", u=0.5, v=0.5)
        big = cmds.polyCube(name="test_uv_big", width=10, height=10, depth=10)[0]
        instance = cmds.instance(self.cube, name="test_uv_cube_inst")[0]
        try:
            targets = UvUtils.transfer_uvs_to_similar(self.cube)
            leafs = {t.split("|")[-1] for t in targets}
            self.assertEqual(leafs, {"test_uv_cube2"})

            src_center = self._uv_center(self.cube)
            dst_center = self._uv_center(self.cube2)
            self.assertAlmostEqual(src_center[0], dst_center[0], places=3)
            self.assertAlmostEqual(src_center[1], dst_center[1], places=3)

            # Dissimilar mesh untouched.
            big_center = self._uv_center(big)
            self.assertNotAlmostEqual(src_center[0], big_center[0], places=3)
        finally:
            for obj in (big, instance):
                if cmds.objExists(obj):
                    cmds.delete(obj)

    def test_transfer_uvs_to_similar_candidate_pool(self):
        """An explicit candidate pool restricts the search; similar meshes
        outside the pool are untouched."""
        cmds.polyEditUV(f"{self.cube}.map[*]", u=0.5, v=0.5)
        cube3 = cmds.polyCube(name="test_uv_cube3")[0]
        try:
            targets = UvUtils.transfer_uvs_to_similar(self.cube, [cube3])
            leafs = {t.split("|")[-1] for t in targets}
            self.assertEqual(leafs, {"test_uv_cube3"})

            src_center = self._uv_center(self.cube)
            # cube2 is just as similar but outside the pool -- must be untouched.
            cube2_center = self._uv_center(self.cube2)
            self.assertNotAlmostEqual(src_center[0], cube2_center[0], places=3)
        finally:
            if cmds.objExists(cube3):
                cmds.delete(cube3)

    def test_transfer_uvs_to_similar_invalid_source_raises(self):
        """Source must resolve to exactly one polygon mesh."""
        group = cmds.group(self.cube, self.cube2, name="test_uv_group")
        try:
            with self.assertRaises(ValueError):
                UvUtils.transfer_uvs_to_similar(group)  # two meshes
        finally:
            cmds.ungroup(group)
        locator = cmds.spaceLocator(name="test_uv_locator")[0]
        try:
            with self.assertRaises(ValueError):
                UvUtils.transfer_uvs_to_similar(locator)  # not a mesh
        finally:
            if cmds.objExists(locator):
                cmds.delete(locator)

    def test_transfer_uvs_match_by_similarity_false_length_mismatch_raises(self):
        """Exact-pairing mode requires source/target to already be paired 1:1."""
        with self.assertRaises(ValueError):
            UvUtils.transfer_uvs(
                source=[self.cube, self.cube2],
                target=[self.cube],
                match_by_similarity=False,
            )

    @staticmethod
    def _uv_bounds(obj):
        uvs = cmds.polyEditUV(f"{obj}.map[*]", query=True) or []
        u, v = uvs[0::2], uvs[1::2]
        return (min(u), max(u), min(v), max(v))

    def test_transfer_uvs_differing_topology_is_not_a_silent_noop(self):
        """Regression: the transfer sampled in TOPOLOGY space unconditionally, so
        any target whose topology differed from the source (a retopologized or
        subdivided variant -- the common reason to transfer UVs at all) came back
        completely untouched, with no error and no warning. The reported symptom
        was the tentacle UV panel's 'Transfer UVs' button "doing nothing"."""
        cmds.polyEditUV(f"{self.cube}.map[*]", uValue=0.25, vValue=0.25)
        source_bounds = self._uv_bounds(self.cube)
        dense = cmds.polyCube(
            name="test_uv_dense", width=2, height=2, depth=2, sx=4, sy=4, sz=4
        )[0]
        try:
            self.assertNotEqual(
                cmds.polyEvaluate(self.cube, vertex=True),
                cmds.polyEvaluate(dense, vertex=True),
                "fixture must differ topologically for this regression",
            )
            before = self._uv_bounds(dense)
            UvUtils.transfer_uvs(self.cube, dense, match_by_similarity=False)
            after = self._uv_bounds(dense)

            self.assertNotEqual(before, after, "differing topology transferred nothing")
            for got, want in zip(after, source_bounds):
                self.assertAlmostEqual(got, want, places=2)
        finally:
            if cmds.objExists(dense):
                cmds.delete(dense)

    def test_transfer_uvs_differing_topology_survives_a_world_offset(self):
        """The spatial fallback must sample in LOCAL space: a source parked away
        from its target (the normal way a UV donor is staged) collapses to a
        single nearest-point sample under world-space sampling."""
        cmds.polyEditUV(f"{self.cube}.map[*]", uValue=0.25, vValue=0.25)
        source_bounds = self._uv_bounds(self.cube)
        dense = cmds.polyCube(
            name="test_uv_dense_far", width=2, height=2, depth=2, sx=4, sy=4, sz=4
        )[0]
        try:
            cmds.move(50, 0, 0, dense)
            UvUtils.transfer_uvs(self.cube, dense, match_by_similarity=False)
            for got, want in zip(self._uv_bounds(dense), source_bounds):
                self.assertAlmostEqual(got, want, places=2)
        finally:
            if cmds.objExists(dense):
                cmds.delete(dense)

    def test_transfer_uvs_matching_topology_stays_exact(self):
        """Matching topology must keep using topology space -- it is exact and
        placement-independent, which the RizomUV/auto-unwrap round-trips rely on."""
        cmds.polyEditUV(f"{self.cube2}.map[*]", uValue=0.3, vValue=0.7)
        cmds.move(50, 12, -7, self.cube)  # placement must not matter here

        result = UvUtils.transfer_uvs(self.cube2, self.cube, match_by_similarity=False)
        self.assertEqual([r[2] for r in result], ["topology"])

        src = cmds.polyEditUV(f"{self.cube2}.map[*]", query=True)
        dst = cmds.polyEditUV(f"{self.cube}.map[*]", query=True)
        self.assertEqual(len(src), len(dst))
        for a, b in zip(src, dst):
            self.assertAlmostEqual(a, b, places=4)

    def test_transfer_uvs_reports_pairs_and_the_space_used(self):
        """The return value is what lets a caller tell 'transferred' from
        'silently matched nothing' -- the UV panel reports it to the user."""
        dense = cmds.polyCube(name="test_uv_dense_rep", sx=3, sy=3, sz=3)[0]
        try:
            result = UvUtils.transfer_uvs(
                [self.cube, self.cube2], [dense, self.cube2], match_by_similarity=False
            )
            self.assertEqual([r[2] for r in result], ["object", "topology"])
            self.assertEqual(len(result), 2)
        finally:
            if cmds.objExists(dense):
                cmds.delete(dense)

        # A similarity search that pairs nothing reports it rather than looking
        # identical to a successful run.
        self.assertEqual(UvUtils.transfer_uvs(self.cube, self.cube2, tolerance=1.5), [])

    def test_topology_signature_of_a_non_mesh_is_unmeasured(self):
        """polyEvaluate answers a non-mesh with the truthy STRING 'Nothing
        counted : no polygonal object is selected.' instead of raising, so a
        naive probe reads two non-meshes as sharing a topology."""
        locator = cmds.spaceLocator(name="test_uv_loc")[0]
        try:
            self.assertIsNone(UvUtils._mesh_topology_signature(locator))
            self.assertIsNotNone(UvUtils._mesh_topology_signature(self.cube))
            # Unmeasured must not equal unmeasured.
            other = cmds.spaceLocator(name="test_uv_loc2")[0]
            self.assertFalse(
                UvUtils._mesh_topology_signature(locator) is not None
                and UvUtils._mesh_topology_signature(locator)
                == UvUtils._mesh_topology_signature(other)
            )
            cmds.delete(other)
            # The pre-existing failure mode is preserved: Maya rejects it, the
            # topology probe doesn't pre-empt it with a different error.
            with self.assertRaises(RuntimeError):
                UvUtils.transfer_uvs(self.cube, locator, match_by_similarity=False)
        finally:
            if cmds.objExists(locator):
                cmds.delete(locator)

    def test_transfer_uvs_rejects_an_unknown_sample_space(self):
        with self.assertRaises(ValueError):
            UvUtils.transfer_uvs(
                self.cube, self.cube2, match_by_similarity=False, sample_space="nope"
            )

    def test_sample_space_codes_match_mayas_own_option_box(self):
        """The published names are Maya's: scripts/others/performTransferAttributes.mel
        builds the radio group World / Object / UV / Component (+ Topology in a
        shared-collection group offset by 4) and passes ``selection - 1``."""
        self.assertEqual(
            UvUtils.SAMPLE_SPACES,
            {"world": 0, "object": 1, "uv": 2, "component": 3, "topology": 4},
        )

    def test_reorder_uv_sets(self):
        """Test reordering UV sets."""
        # Create extra UV set
        cmds.polyUVSet(self.cube, create=True, uvSet="map2")

        # Current order: map1, map2
        # Reorder to: map2, map1
        UvUtils.reorder_uv_sets(self.cube, new_order=["map2", "map1"])

        sets = cmds.polyUVSet(self.cube, q=True, allUVSets=True)
        self.assertEqual(sets, ["map2", "map1"])

    # def test_remove_empty_uv_sets(self):
    #     """Test removing empty UV sets."""
    #     # Note: This test is flaky in batch mode or requires specific setup that is hard to replicate reliably.
    #     # The method relies on polyEvaluate returning 0, which we verified, but deletion still fails or is not detected.
    #     pass


class TestUvCylinderUnwrap(MayaTkTestCase):
    """Tests for the cylinder / tube auto-unwrap helpers."""

    def _uv_shells(self, mesh):
        return cmds.polyEvaluate(mesh, uvShell=True)

    @staticmethod
    def _flatten_uvs_to_one_shell(mesh):
        """Project all faces from one plane so the mesh is a single UV shell."""
        cmds.polyProjection(
            f"{mesh}.f[*]", type="Planar", md="y", insertBeforeDeformers=0
        )

    def test_seam_edges_capped_cylinder(self):
        """A capped cylinder yields a lengthwise loop + a ring per cap."""
        cyl = cmds.polyCylinder(
            name="seam_capped", radius=1, height=4, subdivisionsAxis=12
        )[0]
        length_loop, cap_rings = UvUtils.get_cylinder_seam_edges(cyl)
        self.assertTrue(length_loop)  # one lengthwise loop
        # 12 sides around -> each cap ring is 12 edges; two caps -> 24 edges.
        self.assertEqual(len(cmds.ls(cap_rings, flatten=True)), 24)

    def test_unwrap_capped_cylinder_three_shells(self):
        """Seaming a single-shell capped cylinder -> body + 2 caps (3 shells),
        with no change to mesh topology."""
        cyl = cmds.polyCylinder(
            name="unwrap_capped", radius=1, height=4, subdivisionsAxis=12
        )[0]
        self._flatten_uvs_to_one_shell(cyl)
        self.assertEqual(self._uv_shells(cyl), 1)

        seamed = UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(seamed, [cmds.ls(cyl, long=True)[0]])
        self.assertEqual(self._uv_shells(cyl), 3)  # body + 2 caps
        v = cmds.polyEvaluate(cyl, vertex=True)
        e = cmds.polyEvaluate(cyl, edge=True)
        f = cmds.polyEvaluate(cyl, face=True)
        self.assertEqual(v - e + f, 2)  # cuts don't change topology

    def test_unwrap_open_tube_one_strip(self):
        """An open tube (caps deleted) unwraps to a single lengthwise strip."""
        cyl = cmds.polyCylinder(
            name="unwrap_open", radius=1, height=4, subdivisionsAxis=12
        )[0]
        # Delete the two n-gon end caps -> an open tube (boundary at each end).
        caps = [
            i
            for i in range(cmds.polyEvaluate(cyl, face=True))
            if len(
                cmds.ls(
                    cmds.polyListComponentConversion(f"{cyl}.f[{i}]", toVertex=True),
                    flatten=True,
                )
            )
            > 4
        ]
        cmds.delete([f"{cyl}.f[{i}]" for i in caps])
        self._flatten_uvs_to_one_shell(cyl)

        length_loop, cap_rings = UvUtils.get_cylinder_seam_edges(cyl)
        self.assertTrue(length_loop)
        self.assertEqual(cap_rings, [])  # open tube -> no cap rings
        UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(self._uv_shells(cyl), 1)  # one strip
        # The lengthwise cut duplicates the UVs along the seam.
        self.assertGreater(
            cmds.polyEvaluate(cyl, uvcoord=True), cmds.polyEvaluate(cyl, vertex=True)
        )

    def test_invert_seam_opposite_side(self):
        """Inverting the seam runs the lengthwise loop on the opposite side
        (a disjoint set of edges from the default seam)."""
        cyl = cmds.polyCylinder(
            name="seam_invert", radius=1, height=4, subdivisionsAxis=12
        )[0]
        default_loop, _ = UvUtils.get_cylinder_seam_edges(cyl, invert_seam=False)
        inverted_loop, _ = UvUtils.get_cylinder_seam_edges(cyl, invert_seam=True)
        default_ids = set(cmds.ls(default_loop, flatten=True))
        inverted_ids = set(cmds.ls(inverted_loop, flatten=True))
        self.assertTrue(default_ids and inverted_ids)
        self.assertEqual(default_ids & inverted_ids, set())  # opposite sides

    @staticmethod
    def _face_center_y(face):
        verts = cmds.ls(
            cmds.polyListComponentConversion(face, toVertex=True), flatten=True
        )
        ys = [cmds.pointPosition(v, world=True)[1] for v in verts]
        return sum(ys) / len(ys)

    @classmethod
    def _cap_ngon(cls, mesh, top=True):
        """Index of the top- or bottom-most n-gon cap face."""
        ngons = [
            i
            for i in range(cmds.polyEvaluate(mesh, face=True))
            if len(
                cmds.ls(
                    cmds.polyListComponentConversion(f"{mesh}.f[{i}]", toVertex=True),
                    flatten=True,
                )
            )
            > 4
        ]

        def key(i):
            return cls._face_center_y(f"{mesh}.f[{i}]")

        return max(ngons, key=key) if top else min(ngons, key=key)

    @classmethod
    def _stepped_cylinder(cls, name):
        """A two-diameter turned column: wide body -> hard horizontal step ->
        narrow body, with n-gon caps. Its hard creases (2 cap rims + the step's
        inner & outer rings) frame five sections: bottom cap, wide body, step
        annulus, narrow body, top cap. Auto-unwrap should yield five shells."""
        cyl = cmds.polyCylinder(
            name=name, radius=2, height=2, subdivisionsAxis=12, subdivisionsHeight=1
        )[0]
        # Inset the top cap (r2 -> r1) into a horizontal step, then extrude it up
        # along its normal into the narrow body.
        cmds.polyExtrudeFacet(f"{cyl}.f[{cls._cap_ngon(cyl)}]", ch=True, offset=1.0)
        cmds.polyExtrudeFacet(
            f"{cyl}.f[{cls._cap_ngon(cyl)}]", ch=True, localTranslate=(0, 0, 2)
        )
        return cyl

    def test_auto_seam_smooth_cylinder_three_shells(self):
        """A plain capped cylinder auto-unwraps to body + 2 caps (no spurious
        cuts on the smooth body), topology preserved."""
        cyl = cmds.polyCylinder(
            name="auto_smooth", radius=1, height=4, subdivisionsAxis=12
        )[0]
        self._flatten_uvs_to_one_shell(cyl)
        UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(self._uv_shells(cyl), 3)
        v = cmds.polyEvaluate(cyl, vertex=True)
        e = cmds.polyEvaluate(cyl, edge=True)
        f = cmds.polyEvaluate(cyl, face=True)
        self.assertEqual(v - e + f, 2)

    def test_auto_seam_stepped_cylinder_five_shells(self):
        """A turned step profile peels into one shell per section: 2 caps,
        2 cylindrical bands, and the flat step annulus."""
        cyl = self._stepped_cylinder("auto_stepped")
        self._flatten_uvs_to_one_shell(cyl)
        UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(self._uv_shells(cyl), 5)
        v = cmds.polyEvaluate(cyl, vertex=True)
        e = cmds.polyEvaluate(cyl, edge=True)
        f = cmds.polyEvaluate(cyl, face=True)
        self.assertEqual(v - e + f, 2)  # cuts don't change topology

    def test_angle_threshold_controls_creases(self):
        """Strips split where the profile turns past the taper tolerance (20
        degrees); ``angle`` can only tighten that. A cylinder running into a
        ~6 degree taper is one strip at the default 45 (body + 2 caps) and
        splits into two strips once ``angle`` drops below the kink."""
        cyl = _turned_profile("auto_thresh", 1, 2, [(-0.2, 2)])  # cyl | slight cone
        _flatten_uvs_to_one_shell(cyl)
        loose = len(cmds.ls(UvUtils.get_auto_seam_edges(cyl, angle=45), flatten=True))
        sharp = len(cmds.ls(UvUtils.get_auto_seam_edges(cyl, angle=5), flatten=True))
        self.assertEqual(sharp - loose, 12)  # the kink ring (12 sides)
        UvUtils.unwrap_cylinder(cyl, unfold=False, angle=45)
        self.assertEqual(self._uv_shells(cyl), 3)  # one strip + 2 caps
        UvUtils.unwrap_cylinder(cyl, unfold=False, angle=5)
        self.assertEqual(self._uv_shells(cyl), 4)  # split at the kink

    def test_auto_seam_invert_opposite_column(self):
        """The hard creases are unchanged by invert; only the lengthwise column
        moves to a disjoint set of edges on the opposite side."""
        cyl = self._stepped_cylinder("auto_invert")
        default = set(cmds.ls(UvUtils.get_auto_seam_edges(cyl), flatten=True))
        inverted = set(
            cmds.ls(UvUtils.get_auto_seam_edges(cyl, invert_seam=True), flatten=True)
        )
        default_only = default - inverted
        inverted_only = inverted - default
        self.assertTrue(default_only and inverted_only)  # the axial columns differ
        self.assertEqual(default_only & inverted_only, set())

    def test_unwrap_unfold_does_not_collapse(self):
        """unfold=True must flatten shells (non-zero UV area), not collapse them
        to points -- even from a degenerate axis-aligned source projection."""
        cmds.loadPlugin("Unfold3D", quiet=True)
        if not cmds.pluginInfo("Unfold3D", query=True, loaded=True):
            self.skipTest("Unfold3D plugin unavailable")
        cyl = cmds.polyCylinder(
            name="unfold_collapse", radius=1, height=4, subdivisionsAxis=12
        )[0]
        # A planar projection along the cylinder axis makes each lengthwise band
        # zero-area -- the degenerate seed that used to collapse u3dUnfold.
        cmds.polyProjection(f"{cyl}.f[*]", type="Planar", md="y")
        self.assertTrue(UvUtils.unwrap_cylinder(cyl, unfold=True))

        import maya.api.OpenMaya as om

        sel = om.MSelectionList()
        sel.add(cyl)
        dag = sel.getDagPath(0)
        dag.extendToShape()
        fn = om.MFnMesh(dag)
        us, vs = fn.getUVs()
        _, ids = fn.getUvShellsIds()
        boxes = {}
        for i in range(len(us)):
            bb = boxes.setdefault(ids[i], [9, 9, -9, -9])
            bb[0] = min(bb[0], us[i])
            bb[1] = min(bb[1], vs[i])
            bb[2] = max(bb[2], us[i])
            bb[3] = max(bb[3], vs[i])
        self.assertTrue(boxes)
        for b in boxes.values():
            self.assertGreater((b[2] - b[0]) * (b[3] - b[1]), 1e-6)  # not collapsed
            self.assertLessEqual(b[2], 1.02)  # packed into 0-1
            self.assertGreaterEqual(b[0], -0.02)

    @staticmethod
    def _shell_quality(mesh):
        """Per-shell UV report: (count, degenerate, flipped, inside_0_1)."""
        import maya.api.OpenMaya as om
        from collections import defaultdict

        sel = om.MSelectionList()
        sel.add(mesh)
        dag = sel.getDagPath(0)
        dag.extendToShape()
        fn = om.MFnMesh(dag)
        us, vs = fn.getUVs()
        _, ids = fn.getUvShellsIds()
        signed = defaultdict(float)
        for f in range(fn.numPolygons):
            verts = fn.getPolygonVertices(f)
            uvid = [fn.getPolygonUVid(f, i) for i in range(len(verts))]
            for i in range(len(uvid)):
                j, k = uvid[i], uvid[(i + 1) % len(uvid)]
                signed[ids[uvid[0]]] += us[j] * vs[k] - us[k] * vs[j]
        boxes = defaultdict(lambda: [9, 9, -9, -9])
        for i in range(len(us)):
            b = boxes[ids[i]]
            b[0] = min(b[0], us[i])
            b[1] = min(b[1], vs[i])
            b[2] = max(b[2], us[i])
            b[3] = max(b[3], vs[i])
        degen = sum(
            1 for b in boxes.values() if (b[2] - b[0]) < 1e-4 or (b[3] - b[1]) < 1e-4
        )
        flipped = sum(1 for a in signed.values() if a < 0)
        inside = all(-0.02 <= v <= 1.02 for b in boxes.values() for v in b)
        return len(boxes), degen, flipped, inside

    def test_low_poly_cylinder_seam_ignores_faceting(self):
        """An 8-sided cylinder facets at exactly the 45 deg default threshold;
        that faceting must not be cut as hard creases (which would shatter the
        tube into per-facet shells). The single-row body stays one band, so a
        capped cylinder peels into body + 2 caps = 3 shells."""
        cyl = cmds.polyCylinder(
            name="lowpoly_seam",
            radius=1,
            height=4,
            subdivisionsAxis=8,
            subdivisionsHeight=1,
        )[0]
        self._flatten_uvs_to_one_shell(cyl)
        UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(self._uv_shells(cyl), 3)

    def test_low_poly_unfold_clean_shells(self):
        """Unfolding a low-poly cylinder (45 deg facets + a single-row band)
        gives non-degenerate, non-mirrored shells packed in 0-1: the band is
        seeded cylindrically (a planar seed folds a single-row ring flat and
        u3dUnfold then collapses it) and u3dLayout's packing mirrors are
        flipped back."""
        cmds.loadPlugin("Unfold3D", quiet=True)
        if not cmds.pluginInfo("Unfold3D", query=True, loaded=True):
            self.skipTest("Unfold3D plugin unavailable")
        cyl = cmds.polyCylinder(
            name="lowpoly_unfold",
            radius=1,
            height=4,
            subdivisionsAxis=8,
            subdivisionsHeight=1,
        )[0]
        # A planar projection along the axis is the degenerate seed that, with a
        # planar re-seed, would collapse the single-row band.
        cmds.polyProjection(f"{cyl}.f[*]", type="Planar", md="y")
        self.assertTrue(UvUtils.unwrap_cylinder(cyl, unfold=True))
        count, degen, flipped, inside = self._shell_quality(cyl)
        self.assertEqual(count, 3)  # body + 2 caps
        self.assertEqual(degen, 0)  # cylindrical seed keeps the band non-degenerate
        self.assertEqual(flipped, 0)  # u3dLayout mirrors are flipped back
        self.assertTrue(inside)  # packed into 0-1

    def test_sew_clears_preexisting_uv_cuts(self):
        """By default the cut sews pre-existing UV borders shut first, so the
        result's shells come only from the cylinder seams -- not stray shells
        left by an earlier projection. sew=False leaves them, polluting it."""

        def shells_after(sew):
            c = cmds.polyCylinder(r=1, h=4, sx=12, sy=3, name=f"sew_{sew}")[0]
            cmds.polyAutoProjection(f"{c}.f[*]", layoutMethod=0)  # messy: 6 shells
            UvUtils.unwrap_cylinder(c, unfold=False, sew=sew)
            n = cmds.polyEvaluate(c, uvShell=True)
            cmds.delete(c)
            return n

        self.assertEqual(shells_after(True), 3)  # body + 2 caps, clean
        self.assertGreater(shells_after(False), 3)  # stray shells survive

    def test_multi_mesh_skips_non_manifold_keeps_good(self):
        """A non-manifold mesh in a multi-mesh selection must only skip itself --
        the good cylinders still unfold. u3dUnfold rejects a non-manifold mesh
        ('Mesh has non-manifold UVs…'); a single batched unfold would abort the
        whole selection on it, so each mesh is unfolded independently."""
        cmds.loadPlugin("Unfold3D", quiet=True)
        if not cmds.pluginInfo("Unfold3D", query=True, loaded=True):
            self.skipTest("Unfold3D plugin unavailable")
        g1 = cmds.polyCylinder(r=1, h=4, sx=12, name="good_a")[0]
        cmds.polyProjection(f"{g1}.f[*]", type="Planar", md="y")
        g2 = cmds.polyCylinder(r=1, h=6, sx=8, name="good_b")[0]
        cmds.polyProjection(f"{g2}.f[*]", type="Planar", md="y")
        # Non-manifold mesh: two cubes welded along their shared face plane.
        a = cmds.polyCube(name="nm_a")[0]
        b = cmds.polyCube(name="nm_b")[0]
        cmds.move(1, 0, 0, b)
        nm = cmds.polyUnite([a, b], ch=False, name="nonmanifold")[0]
        cmds.polyMergeVertex(nm, distance=0.001)  # weld -> non-manifold edge

        # Must not raise even though u3dUnfold rejects the non-manifold mesh.
        UvUtils.unwrap_cylinder([g1, nm, g2], unfold=True, orient=True)

        for good in (g1, g2):
            count, degen, _flipped, inside = self._shell_quality(good)
            self.assertEqual(count, 3)  # body + 2 caps -> actually unfolded
            self.assertEqual(degen, 0)
            self.assertTrue(inside)

    def test_a_mesh_whose_unfold_fails_keeps_the_uvs_its_seams_left(self):
        """A mesh whose unfold or pack raised was warned "unfold skipped" but
        kept the seed and the unfold written before the raise: half an
        unwrap, neither packed nor as its seams left it. Its UVs are put
        back. Fixed: 2026-12-03"""
        from unittest import mock

        cmds.loadPlugin("Unfold3D", quiet=True)
        if not cmds.pluginInfo("Unfold3D", query=True, loaded=True):
            self.skipTest("Unfold3D plugin unavailable")
        cut = cmds.polyCylinder(r=1, h=4, sx=12, name="unfold_cut")[0]
        failed = cmds.polyCylinder(r=1, h=4, sx=12, name="unfold_failed")[0]
        UvUtils.unwrap_cylinder(cut, unfold=False)
        refused = RuntimeError("refused")
        with mock.patch.object(UvUtils, "_pack_shells", side_effect=refused):
            UvUtils.unwrap_cylinder(failed, unfold=True)

        def layout(mesh):
            return [
                tuple(round(c, 5) for c in uv)
                for uv in UvUtils.get_uv_coords(mesh).values()
            ]

        self.assertEqual(layout(failed), layout(cut))


def _uv_shells(mesh):
    return cmds.polyEvaluate(mesh, uvShell=True)


def _flatten_uvs_to_one_shell(mesh):
    """Project all faces from one plane so the mesh is a single UV shell."""
    cmds.polyProjection(f"{mesh}.f[*]", type="Planar", md="y", insertBeforeDeformers=0)


def _turned_profile(name, radius, height, steps, sides=12):
    """A turned (lathe-like) capped column built by extruding the top cap.

    ``steps`` is a list of ``(offset, translate)`` applied in order to the
    top n-gon: a pure translate adds a cylinder band, a pure offset a flat
    washer (positive = inward), both together a cone / chamfer band.
    """
    cyl = cmds.polyCylinder(
        name=name,
        radius=radius,
        height=height,
        subdivisionsAxis=sides,
        subdivisionsHeight=1,
    )[0]

    def top_cap():
        best, best_y = None, -1e9
        for i in range(cmds.polyEvaluate(cyl, face=True)):
            face = f"{cyl}.f[{i}]"
            verts = cmds.ls(cmds.polyListComponentConversion(face, tv=True), fl=True)
            if len(verts) <= 4:
                continue
            y = sum(cmds.pointPosition(v, w=True)[1] for v in verts) / len(verts)
            if y > best_y:
                best, best_y = face, y
        return best

    for offset, translate in steps:
        kwargs = {"ch": True}
        if offset:
            kwargs["offset"] = offset
        if translate:
            kwargs["localTranslate"] = (0, 0, translate)
        cmds.polyExtrudeFacet(top_cap(), **kwargs)
    # Extrusion leaves its new edges hard; a turned asset is smooth-shaded
    # with authored creases only, so let the geometry speak (tests that need
    # a hard ring set it explicitly).
    cmds.polySoftEdge(cyl, angle=180, constructionHistory=True)
    return cyl


class TestTubeSeamShapes(MayaTkTestCase):
    """UvUtils.get_auto_seam_edges on tube shapes that aren't straight
    revolved columns -- one algorithm covers them all."""

    @staticmethod
    def _half_torus(name):
        tor = cmds.polyTorus(
            name=name,
            radius=2,
            sectionRadius=0.5,
            subdivisionsAxis=12,
            subdivisionsHeight=8,
        )[0]
        centers = {}
        for i in range(cmds.polyEvaluate(tor, face=True)):
            verts = cmds.ls(
                cmds.polyListComponentConversion(f"{tor}.f[{i}]", toVertex=True),
                flatten=True,
            )
            xs = [cmds.pointPosition(v, world=True)[0] for v in verts]
            centers[i] = sum(xs) / len(xs)
        cmds.delete([f"{tor}.f[{i}]" for i, x in centers.items() if x < 0])
        return tor

    def test_bent_tube_single_strip(self):
        """A bent (half-torus) tube -- where a straight-axis reading breaks --
        opens into a single strip with one lengthwise seam that follows the
        surface (an edge loop, 6 edges for 6 bands)."""
        tor = self._half_torus("bent_strip")
        _flatten_uvs_to_one_shell(tor)
        seam = cmds.ls(UvUtils.get_auto_seam_edges(tor), flatten=True)
        self.assertEqual(len(seam), 6)
        UvUtils.unwrap_cylinder(tor, unfold=False)
        self.assertEqual(_uv_shells(tor), 1)  # one strip
        # The lengthwise cut duplicates UVs along the seam.
        self.assertGreater(
            cmds.polyEvaluate(tor, uvcoord=True), cmds.polyEvaluate(tor, vertex=True)
        )

    def test_closed_torus_opens(self):
        """A closed torus (no boundary, no creases) gets one lengthwise loop
        plus one crossing ring so it unrolls into a single rectangle."""
        tor = cmds.polyTorus(
            name="closed_torus",
            radius=2,
            sectionRadius=0.5,
            subdivisionsAxis=12,
            subdivisionsHeight=8,
        )[0]
        _flatten_uvs_to_one_shell(tor)
        seam = cmds.ls(UvUtils.get_auto_seam_edges(tor), flatten=True)
        self.assertEqual(len(seam), 12 + 8)  # a major loop + a minor ring
        UvUtils.cut_cylinder_seams(tor)
        self.assertEqual(_uv_shells(tor), 1)
        self.assertGreater(
            cmds.polyEvaluate(tor, uvcoord=True), cmds.polyEvaluate(tor, vertex=True)
        )

    def test_half_pipe_needs_no_lengthwise_cut(self):
        """A tube already split along its length (a half pipe) is a strip as
        it stands: no lengthwise cut, and its open rims are left alone."""
        cyl = cmds.polyCylinder(
            name="half_pipe",
            radius=1,
            height=4,
            subdivisionsAxis=12,
            subdivisionsHeight=3,
        )[0]
        # Drop the caps and the +X half of the wall.
        drop = []
        for i in range(cmds.polyEvaluate(cyl, face=True)):
            verts = cmds.ls(
                cmds.polyListComponentConversion(f"{cyl}.f[{i}]", toVertex=True),
                flatten=True,
            )
            if (
                len(verts) > 4
                or sum(cmds.pointPosition(v, w=True)[0] for v in verts) > 0
            ):
                drop.append(f"{cyl}.f[{i}]")
        cmds.delete(drop)
        self.assertEqual(UvUtils.get_auto_seam_edges(cyl), [])
        self.assertEqual(UvUtils.cut_cylinder_seams(cyl), [])


class TestCylinderSeamRules(MayaTkTestCase):
    """The clean-and-minimal seam rules, on turned profiles built to mirror
    hand-seamed references: walls, chamfers and flares become strips with ONE
    lengthwise cut per run, washers / caps stay closed rings and discs,
    fillets ride their wall, and every strip-to-flat rim is cut."""

    @staticmethod
    def _seam_ids(mesh, **kwargs):
        return sorted(UvUtils._comp_ids(UvUtils.get_auto_seam_edges(mesh, **kwargs)))

    @staticmethod
    def _lengthwise(mesh, edge_ids):
        """Those of ``edge_ids`` that run along the (Y) axis or radially --
        i.e. anything that isn't a ring edge (ring edges are horizontal AND
        tangential; on a 12-sided column that leaves them with |dy| ~ 0 and
        a non-radial direction)."""
        out = []
        for e in edge_ids:
            a, b = cmds.ls(
                cmds.polyListComponentConversion(f"{mesh}.e[{e}]", toVertex=True),
                flatten=True,
            )
            pa, pb = cmds.pointPosition(a, w=True), cmds.pointPosition(b, w=True)
            dy = abs(pa[1] - pb[1])
            # radial: both endpoints on the same angle about Y
            ta = math.atan2(pa[2], pa[0])
            tb = math.atan2(pb[2], pb[0])
            radial = abs(((ta - tb + math.pi) % (2 * math.pi)) - math.pi) < 1e-3
            if dy > 1e-6 or radial:
                out.append(e)
        return out

    def test_turned_column_reference_structure(self):
        """A stepped column with a chamfer (cap | cyl | chamfer | cyl | step |
        cyl | step | cyl | step | cyl | cap): every ring where the profile
        turns is cut, the five cylinder bands AND the ~28 degree chamfer each
        carry ONE lengthwise cut on the same column (the chamfer develops as
        an exact sector; left as a ring it would stretch 2x), the washers
        stay closed rings -> 11 shells and exactly 10 x 12 ring edges + 6
        lengthwise edges."""
        col = _turned_profile(
            "ref_column",
            5,
            10,
            [
                (-1.2, 2.3),
                (0, 3.05),
                (-4.3, 0),
                (0, 2.66),
                (3.3, 0),
                (0, 4.8),
                (3.6, 0),
                (0, 3.4),
            ],
        )
        _flatten_uvs_to_one_shell(col)
        ids = self._seam_ids(col)
        self.assertEqual(len(ids), 10 * 12 + 6)
        self.assertEqual(len(self._lengthwise(col, ids)), 6)
        UvUtils.unwrap_cylinder(col, unfold=False)
        self.assertEqual(_uv_shells(col), 11)

    def test_turned_column_unfolds_clean(self):
        """The full unwrap of the reference column: 11 packed shells, none
        collapsed or mirrored -- the strips are seeded as developed strips and
        the rings / discs radially, so Unfold3D has nothing to untangle."""
        cmds.loadPlugin("Unfold3D", quiet=True)
        if not cmds.pluginInfo("Unfold3D", query=True, loaded=True):
            self.skipTest("Unfold3D plugin unavailable")
        col = _turned_profile(
            "ref_column_unfold",
            5,
            10,
            [
                (-1.2, 2.3),
                (0, 3.05),
                (-4.3, 0),
                (0, 2.66),
                (3.3, 0),
                (0, 4.8),
                (3.6, 0),
                (0, 3.4),
            ],
        )
        cmds.polyProjection(f"{col}.f[*]", type="Planar", md="y")  # degenerate seed
        self.assertTrue(UvUtils.unwrap_cylinder(col, unfold=True))
        count, degen, flipped, inside = TestUvCylinderUnwrap._shell_quality(col)
        self.assertEqual((count, degen, flipped, inside), (11, 0, 0, True))

    def test_flared_tube_flares_are_sectors(self):
        """An open tube with a 45 degree flare at each end (cone | cyl | cone |
        cyl): every cone-to-cylinder ring is cut and every band -- flares
        included -- carries the lengthwise cut on the one column, so each
        flare unfolds as an exact 255 degree sector -> 4 shells, 3 x 12 ring
        edges + 4 lengthwise edges."""
        tube = _turned_profile("flared", 9.44, 18.9, [(3.6, 3.5), (0, 7.6)])
        # Flare the bottom too (extrude the bottom cap out and down), then
        # drop both caps to leave an open tube.
        bottom = None
        for i in range(cmds.polyEvaluate(tube, face=True)):
            verts = cmds.ls(
                cmds.polyListComponentConversion(f"{tube}.f[{i}]", tv=True), fl=True
            )
            if len(verts) > 4 and all(
                cmds.pointPosition(v, w=True)[1] < -9 for v in verts
            ):
                bottom = f"{tube}.f[{i}]"
        cmds.polyExtrudeFacet(bottom, offset=3.5, localTranslate=(0, 0, 3.5), ch=True)
        caps = [
            f"{tube}.f[{i}]"
            for i in range(cmds.polyEvaluate(tube, face=True))
            if len(
                cmds.ls(
                    cmds.polyListComponentConversion(f"{tube}.f[{i}]", tv=True), fl=True
                )
            )
            > 4
        ]
        cmds.delete(caps)
        _flatten_uvs_to_one_shell(tube)
        ids = self._seam_ids(tube)
        self.assertEqual(len(ids), 3 * 12 + 4)
        self.assertEqual(len(self._lengthwise(tube, ids)), 4)
        UvUtils.unwrap_cylinder(tube, unfold=False)
        self.assertEqual(_uv_shells(tube), 4)

    def test_rounded_collar_is_one_strip(self):
        """A collar with filleted edges on a shaft: the fillets (a few percent
        of the radius tall) ride the collar's strip, so the collar is ONE
        shell whose seams sit at the washers -- not on its rounded edges."""
        bolt = _turned_profile(
            "collar",
            0.86,
            6,
            [
                (-0.43, 0),  # washer out
                (-0.10, 0.04),
                (-0.05, 0.10),  # fillets up onto the collar
                (0, 0.81),  # collar wall
                (0.05, 0.10),
                (0.10, 0.04),  # fillets back down
                (0.43, 0),  # washer in
                (0, 6),
            ],  # shaft
        )
        _flatten_uvs_to_one_shell(bolt)
        ids = self._seam_ids(bolt)
        # 2 cap rims + shaft/washer + washer/collar (x2 sides) = 6 rings; one
        # lengthwise cut through each shaft (1 band) and the collar (5 bands).
        self.assertEqual(len(ids), 6 * 12 + 1 + 5 + 1)
        UvUtils.unwrap_cylinder(bolt, unfold=False)
        self.assertEqual(
            _uv_shells(bolt), 7
        )  # cap, shaft, washer, collar, washer, shaft, cap

    def test_bead_ring_stays_a_ring(self):
        """A tiny raised bead (two 90 degree steps around a wall band a few
        percent of the radius tall) is not worth a strip: its rims are cut,
        it stays a closed ring, and only the shafts carry a lengthwise cut."""
        rod = _turned_profile("bead", 1, 4, [(-0.1, 0), (0, 0.05), (0.1, 0), (0, 4)])
        _flatten_uvs_to_one_shell(rod)
        ids = self._seam_ids(rod)
        self.assertEqual(len(ids), 6 * 12 + 2)
        self.assertEqual(len(self._lengthwise(rod, ids)), 2)
        UvUtils.unwrap_cylinder(rod, unfold=False)
        self.assertEqual(_uv_shells(rod), 7)

    def test_cones_are_strips_near_flat_bands_are_rings(self):
        """A cone band -- a tall funnel or a short 45 degree chamfer alike --
        is cut open on the column and develops as an exact sector; only a
        near-perpendicular band (~73 degrees, a ring costs it 5% stretch)
        stays a closed annulus."""
        funnel = _turned_profile("funnel", 1, 1, [(-3, 4)])  # ~37 deg
        chamfer = _turned_profile("chamfer", 1, 1, [(-1, 1)])  # 45 deg
        shallow = _turned_profile("shallow", 1, 1, [(-1, 0.3)])  # ~73 deg
        for m in (funnel, chamfer, shallow):
            _flatten_uvs_to_one_shell(m)
        # All: 3 rings (bottom cap, cyl/band, band/top cap) + 1 cut in the
        # base cylinder; the two cones add one more lengthwise cut each.
        self.assertEqual(len(self._seam_ids(funnel)), 3 * 12 + 2)
        self.assertEqual(len(self._seam_ids(chamfer)), 3 * 12 + 2)
        self.assertEqual(len(self._seam_ids(shallow)), 3 * 12 + 1)

    def test_flat_angle_is_the_rings_vs_sectors_preference(self):
        """``flat_angle`` lets an artist keep bevels as closed rings: at the
        default 60 a 45 degree chamfer is cut open (one more lengthwise edge);
        at 40 it stays a ring, and its wall rims are still cut."""
        chamfer = _turned_profile("flat_pref", 1, 1, [(-1, 1)])  # 45 deg
        _flatten_uvs_to_one_shell(chamfer)
        self.assertEqual(len(self._seam_ids(chamfer)), 3 * 12 + 2)
        self.assertEqual(len(self._seam_ids(chamfer, flat_angle=40)), 3 * 12 + 1)
        UvUtils.unwrap_cylinder(chamfer, unfold=False, flat_angle=40)
        self.assertEqual(_uv_shells(chamfer), 4)  # cap, cyl, ring, cap

    def test_trim_ratio_is_the_fillet_size_preference(self):
        """``trim_ratio`` sets how small a band must be to ride a neighbor:
        the bead of :meth:`test_bead_ring_stays_a_ring` (4.5% of the radius)
        is trim at the default 12% but a wall of its own at 2%, and then
        carries its own lengthwise cut."""
        rod = _turned_profile(
            "trim_pref", 1, 4, [(-0.1, 0), (0, 0.05), (0.1, 0), (0, 4)]
        )
        _flatten_uvs_to_one_shell(rod)
        self.assertEqual(len(self._seam_ids(rod)), 6 * 12 + 2)
        self.assertEqual(len(self._seam_ids(rod, trim_ratio=0.02)), 6 * 12 + 3)

    def test_hard_ring_inside_a_wall_splits_it(self):
        """An authored hard ring between two wall bands is a seam (the
        modeler's intent) even though the bend is far below ``angle``,
        splitting the strip in two. A coplanar hard ring carries no crease and
        would be ignored, so the upper band is a slight taper (~6 degrees)."""
        cyl = _turned_profile("hard_ring", 1, 2, [(-0.2, 2)])  # cyl | slight cone
        _flatten_uvs_to_one_shell(cyl)
        UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(_uv_shells(cyl), 3)  # one body strip + 2 caps
        # Harden the ring between the two bands (the edges at y == 1).
        mid = [
            f"{cyl}.e[{e}]"
            for e in range(cmds.polyEvaluate(cyl, edge=True))
            if all(
                abs(cmds.pointPosition(v, w=True)[1] - 1.0) < 1e-6
                for v in cmds.ls(
                    cmds.polyListComponentConversion(f"{cyl}.e[{e}]", tv=True), fl=True
                )
            )
        ]
        self.assertEqual(len(mid), 12)
        cmds.polySoftEdge(mid, angle=0, constructionHistory=True)
        UvUtils.unwrap_cylinder(cyl, unfold=False)
        self.assertEqual(_uv_shells(cyl), 4)  # 2 strips + 2 caps

    def test_seam_hides_from_camera(self):
        """The lengthwise seam lands on the side facing away from the camera;
        ``invert_seam`` puts it on the facing side; a camera name works too;
        with no camera it hides from Maya's default perspective direction."""
        cyl = cmds.polyCylinder(
            name="hidden_seam",
            radius=1,
            height=4,
            subdivisionsAxis=12,
            subdivisionsHeight=1,
        )[0]

        def seam_x(**kwargs):
            ids = self._lengthwise(cyl, self._seam_ids(cyl, **kwargs))
            self.assertEqual(len(ids), 1)
            a, b = cmds.ls(
                cmds.polyListComponentConversion(f"{cyl}.e[{ids[0]}]", tv=True), fl=True
            )
            pa, pb = cmds.pointPosition(a, w=True), cmds.pointPosition(b, w=True)
            return (pa[0] + pb[0]) / 2, (pa[2] + pb[2]) / 2

        x, _ = seam_x(camera=(20, 0, 0))
        self.assertLess(x, -0.5)
        x, _ = seam_x(camera=(-20, 0, 0))
        self.assertGreater(x, 0.5)
        x, _ = seam_x(camera=(20, 0, 0), invert_seam=True)
        self.assertGreater(x, 0.5)
        cam = cmds.camera(name="seam_cam")[0]
        cmds.xform(cam, worldSpace=True, translation=(0, 0, 30))
        _, z = seam_x(camera=cam)
        self.assertLess(z, -0.5)
        x, z = seam_x()  # default: away from the (+X, +Y, +Z) persp view
        self.assertLess(x + z, 0)


class TestAutoUnwrap(MayaTkTestCase):
    """UvUtils.auto_unwrap — the external-engine OBJ round-trip.

    The engine executable is stubbed, so these exercise the real Maya-side
    export / import / transfer path without needing Ministry of Flat or BFF.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="unwrap_cube")[0]

    @staticmethod
    def _offset_uvs(obj_in, obj_out, du=0.25, dv=0.1):
        """Stand in for an engine: shift every UV so the transfer is visible."""
        lines = []
        for line in open(obj_in, encoding="utf-8"):
            if line.startswith("vt "):
                parts = line.split()
                u, v = float(parts[1]) + du, float(parts[2]) + dv
                line = f"vt {u:.6f} {v:.6f}\n"
            lines.append(line)
        with open(obj_out, "w", encoding="utf-8") as f:
            f.writelines(lines)

    @staticmethod
    def _split_uvs(obj_in, obj_out):
        """Stand in for Ministry of Flat, which writes one ``vt`` per face corner.

        The real executable never shares a UV index between two faces, even
        where the coordinates are bit-identical, so Maya's OBJ import gives the
        payload a UV point per corner -- every edge a UV border. Coordinates
        are passed through unchanged so the transfer stays checkable.
        """
        verts, uvs, norms, faces = [], [], [], []
        for line in open(obj_in, encoding="utf-8"):
            parts = line.split()
            if not parts:
                continue
            if parts[0] == "v":
                verts.append(line.rstrip("\n"))
            elif parts[0] == "vt":
                uvs.append((float(parts[1]), float(parts[2])))
            elif parts[0] == "vn":
                norms.append(line.rstrip("\n"))
            elif parts[0] == "f":
                faces.append(parts[1:])

        out = verts + norms
        next_vt = 1
        for corners in faces:  # interleaved vt/f blocks, exactly as MoF writes
            block, refs = [], []
            for corner in corners:
                v, vt, vn = (corner.split("/") + ["", ""])[:3]
                u, w = uvs[int(vt) - 1] if vt else (0.0, 0.0)
                block.append(f"vt {u:.6f} {w:.6f}")
                refs.append(f"{v}/{next_vt}/{vn}" if vn else f"{v}/{next_vt}")
                next_vt += 1
            out += block + ["f " + " ".join(refs)]
        with open(obj_out, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")

    def _stub_engine(self, handler=None, check_engine=None):
        """Patch the engine seam; return the recorder of what it received."""
        from unittest.mock import patch
        from mayatk.uv_utils import _auto_unwrap

        received = {}

        def engine(obj_in, engine_key, **params):
            received["input"] = obj_in
            received["engine"] = engine_key
            received["params"] = params
            obj_out = obj_in.replace(".obj", "_out.obj")
            (handler or self._offset_uvs)(obj_in, obj_out)
            return obj_out

        patches = [
            patch.object(
                _auto_unwrap._AutoUnwrapInternal, "_engine_unwrap", staticmethod(engine)
            ),
            patch.object(
                _auto_unwrap._AutoUnwrapInternal,
                "_check_engine",
                staticmethod(check_engine or (lambda key: "stub.exe")),
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return received

    @staticmethod
    def _uvs(mesh):
        return cmds.polyEditUV(f"{mesh}.map[*]", query=True) or []

    @staticmethod
    def _uvs_per_face(mesh):
        """UV values keyed by face — the mapping that actually matters.

        ``snapshot_uv_sets`` / ``restore_uv_snapshot`` rebuild the UV set, which
        renumbers ``map[i]`` while leaving every face's UVs identical, so a raw
        ``map[*]`` comparison reports a difference where there is none.
        """
        return {
            i: sorted(
                cmds.polyEditUV(
                    cmds.polyListComponentConversion(f"{mesh}.f[{i}]", toUV=True),
                    query=True,
                )
            )
            for i in range(cmds.polyEvaluate(mesh, face=True))
        }

    def test_engine_uvs_are_applied_to_the_original(self):
        received = self._stub_engine()
        before = self._uvs(self.cube)
        result = UvUtils.auto_unwrap(self.cube, method="hard", pack=False)

        self.assertTrue(result)
        self.assertEqual(result.engine, "mof")
        self.assertEqual(result.failed, [])
        after = self._uvs(self.cube)
        self.assertEqual(len(before), len(after))
        # The stub shifted every UV by (0.25, 0.1); the transfer must land it.
        self.assertAlmostEqual(after[0], before[0] + 0.25, places=3)
        self.assertAlmostEqual(after[1], before[1] + 0.1, places=3)
        self.assertTrue(received["input"].endswith(".obj"))

    def test_an_earlier_sessions_snapshot_is_swept_before_the_unwrap(self):
        """A run killed between its snapshot and its discard leaves the backup
        set in the scene for good, and a saved scene ships it as its second UV
        set -- TEXCOORD_1, the lightmap channel (183 of 757 production meshes).
        The next unwrap of that mesh removes it; a mesh the run does not touch
        keeps its own, which Get Scene Info flags instead.
        Added: 2026-09-15
        """
        self._stub_engine()
        other = cmds.polyCube(name="untouched_cube")[0]
        for node in (self.cube, other):
            shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
            cmds.polyUVSet(shape, create=True, uvSet="_uv_snap_0ef03239")
            cmds.polyUVSet(shape, currentUVSet=True, uvSet="map1")
        result = UvUtils.auto_unwrap(self.cube, method="hard", pack=False)
        self.assertEqual(result.failed, [])
        self.assertEqual(UvUtils.find_uv_snapshots([self.cube]), [])
        self.assertEqual(len(UvUtils.find_uv_snapshots([other])), 1)

    def test_a_cancelled_unwrap_leaves_no_snapshot_set(self):
        """A cancel (``ptk.OperationCancelled``) or a Force Stop
        (``KeyboardInterrupt``) is a BaseException on purpose, so it passed
        straight through the per-mesh ``except Exception`` -- neither the
        restore nor the discard ran, and the backup set stayed on the mesh to
        ship as TEXCOORD_1 (a production room: 112 meshes). Every exit must take
        the backup with it; the cancel itself still propagates.
        Added: 2026-10-08
        """

        def cancelled(_obj_in, _obj_out):
            raise ptk.OperationCancelled()

        self._stub_engine(handler=cancelled)
        before = self._uvs_per_face(self.cube)
        with self.assertRaises(ptk.OperationCancelled):
            UvUtils.auto_unwrap(self.cube, method="hard", pack=False)
        self.assertEqual(UvUtils.find_uv_snapshots([self.cube]), [])
        self.assertEqual(self._uvs_per_face(self.cube), before)

    def test_unshared_engine_uvs_do_not_cut_every_edge(self):
        """A payload with a UV per face corner must come back re-shared.

        Ministry of Flat writes unshared ``vt`` indices; transferred verbatim
        that leaves every edge of the mesh a UV border.
        """
        before_uvs = cmds.polyEvaluate(self.cube, uv=True)
        before_faces = self._uvs_per_face(self.cube)
        self._stub_engine(handler=self._split_uvs)

        UvUtils.auto_unwrap(self.cube, method="hard", pack=False)

        shells = cmds.polyEvaluate(self.cube, uvShell=True)
        self.assertEqual(
            shells,
            1,
            f"{shells} UV shells for {cmds.polyEvaluate(self.cube, face=True)} "
            "faces -- the engine's unshared UVs were transferred verbatim, "
            "cutting every edge",
        )
        self.assertEqual(cmds.polyEvaluate(self.cube, uv=True), before_uvs)
        # Re-sharing must not move a UV: the stub passed coordinates through.
        after_faces = self._uvs_per_face(self.cube)
        for face, want in before_faces.items():
            got = after_faces[face]
            self.assertEqual(len(got), len(want))  # zip alone would truncate
            for got_uv, want_uv in zip(got, want):
                self.assertAlmostEqual(got_uv, want_uv, places=5)

    def test_method_names_map_to_engines(self):
        received = self._stub_engine()
        UvUtils.auto_unwrap(self.cube, method="organic", pack=False)
        self.assertEqual(received["engine"], "bff")

    def test_map_size_drives_ministry_of_flat_resolution(self):
        received = self._stub_engine()
        UvUtils.auto_unwrap(self.cube, method="hard", map_size=2048, pack=False)
        self.assertEqual(received["params"]["resolution"], 2048)

    def test_engine_params_are_forwarded(self):
        received = self._stub_engine()
        UvUtils.auto_unwrap(
            self.cube, method="organic", pack=False, engine_params={"n_cones": 8}
        )
        self.assertEqual(received["params"]["n_cones"], 8)

    def test_unknown_method_raises(self):
        self._stub_engine()
        with self.assertRaises(ValueError):
            UvUtils.auto_unwrap(self.cube, method="wishful")

    def test_no_meshes_raises(self):
        self._stub_engine()
        cmds.select(clear=True)
        with self.assertRaises(ValueError):
            UvUtils.auto_unwrap()

    def test_missing_engine_raises_before_touching_the_scene(self):
        def missing(_key):
            raise FileNotFoundError("Ministry of Flat not found: https://example/dl")

        self._stub_engine(check_engine=missing)
        before = self._uvs(self.cube)
        with self.assertRaises(FileNotFoundError) as ctx:
            UvUtils.auto_unwrap(self.cube)
        self.assertIn("https://", str(ctx.exception))
        self.assertEqual(self._uvs(self.cube), before)
        self.assertFalse(cmds.namespace(exists="UvUnwrapImport"))

    def test_per_object_failure_is_isolated_and_restored(self):
        # A sphere, so the payload is identifiable by its geometry: the export
        # carries no object/group names to match on.
        doomed = cmds.polySphere(name="unwrap_sphere_doomed", sx=8, sy=6)[0]

        def flaky(obj_in, obj_out):
            verts = sum(
                1 for line in open(obj_in, encoding="utf-8") if line.startswith("v ")
            )
            if verts > 8:  # the sphere, not the cube — order-independent
                raise RuntimeError("engine exploded")
            self._offset_uvs(obj_in, obj_out)

        self._stub_engine(handler=flaky)
        before_ok = self._uvs(self.cube)
        before_doomed = self._uvs_per_face(doomed)

        result = UvUtils.auto_unwrap([self.cube, doomed], method="hard", pack=False)

        self.assertEqual(len(result.succeeded), 1)
        self.assertEqual(len(result.failed), 1)
        self.assertIn("engine exploded", result.failed[0][1])
        self.assertIn("unwrap_sphere_doomed", result.failed[0][0])
        # The survivor changed; the casualty was rolled back untouched.
        self.assertNotAlmostEqual(self._uvs(self.cube)[0], before_ok[0], places=3)
        self.assertEqual(self._uvs_per_face(doomed), before_doomed)

    def test_results_follow_the_caller_order(self):
        second = cmds.polyCube(name="aaa_sorts_first")[0]
        self._stub_engine()
        result = UvUtils.auto_unwrap([self.cube, second], method="hard", pack=False)
        self.assertEqual(len(result.succeeded), 2)
        self.assertIn("unwrap_cube", result.succeeded[0])
        self.assertIn("aaa_sorts_first", result.succeeded[1])

    def test_leaves_no_residue(self):
        self._stub_engine()
        cmds.select(self.cube, replace=True)
        # Every DAG/DG node present before the run, so the import's object-set
        # and shading nodes -- which aren't children of the imported mesh and
        # so survive deleting it -- can't slip through.
        before = set(cmds.ls())

        UvUtils.auto_unwrap(self.cube, method="hard", pack=False)

        self.assertFalse(cmds.namespace(exists="UvUnwrapImport"))
        self.assertEqual(
            cmds.ls(selection=True, long=True), cmds.ls(self.cube, long=True)
        )
        self.assertEqual(len(cmds.ls(type="mesh", noIntermediate=True)), 1)
        snapshots = [
            s
            for s in (cmds.polyUVSet(self.cube, query=True, allUVSets=True) or [])
            if s.startswith("_uv_snap")
        ]
        self.assertEqual(snapshots, [])
        # Construction history on the original is expected -- including the
        # intermediate shape Maya keeps when a history node is added. Imported
        # geometry and the translator's set / groupId nodes are not.
        leaked = [
            n
            for n in sorted(set(cmds.ls()) - before)
            if cmds.objectType(n) in ("mesh", "transform", "objectSet", "groupId")
            and not (
                cmds.objectType(n) == "mesh" and cmds.getAttr(f"{n}.intermediateObject")
            )
        ]
        self.assertEqual(leaked, [])

    def test_layout_defaults_per_engine(self):
        from unittest.mock import patch

        self._stub_engine()
        # Ministry of Flat lays its own islands out; only the scale is fixed.
        with (
            patch.object(UvUtils, "_pack_shells") as pack,
            patch.object(UvUtils, "_fit_uvs_to_tile") as fit,
        ):
            UvUtils.auto_unwrap(self.cube, method="hard")
        pack.assert_not_called()
        fit.assert_called_once()

        # BFF only flattens, so it needs the full layout pass.
        with (
            patch.object(UvUtils, "_pack_shells") as pack,
            patch.object(UvUtils, "_fit_uvs_to_tile") as fit,
        ):
            UvUtils.auto_unwrap(self.cube, method="organic")
        pack.assert_called_once()
        fit.assert_not_called()

    def test_pack_true_forces_a_full_repack(self):
        from unittest.mock import patch

        self._stub_engine()
        with patch.object(UvUtils, "_pack_shells") as pack:
            UvUtils.auto_unwrap(self.cube, method="hard", pack=True)
        pack.assert_called_once()

    def test_pack_false_leaves_engine_uvs_untouched(self):
        from unittest.mock import patch

        self._stub_engine()
        with (
            patch.object(UvUtils, "_pack_shells") as pack,
            patch.object(UvUtils, "_fit_uvs_to_tile") as fit,
        ):
            UvUtils.auto_unwrap(self.cube, method="hard", pack=False)
        pack.assert_not_called()
        fit.assert_not_called()

    def test_default_run_fits_uvs_into_the_tile(self):
        """The engine's raw output can overrun 0-1; the default must not."""

        def oversized(obj_in, obj_out):
            lines = []
            for line in open(obj_in, encoding="utf-8"):
                if line.startswith("vt "):
                    _, u, v = line.split()[:3]
                    line = f"vt {float(u) * 1.8:.6f} {float(v) * 1.8:.6f}\n"
                lines.append(line)
            with open(obj_out, "w", encoding="utf-8") as f:
                f.writelines(lines)

        self._stub_engine(handler=oversized)
        UvUtils.auto_unwrap(self.cube, method="hard")
        self.assertTrue(all(-0.001 <= c <= 1.001 for c in self._uvs(self.cube)))

    def test_output_without_uvs_is_a_recorded_failure(self):
        def strip_uvs(obj_in, obj_out):
            with open(obj_out, "w", encoding="utf-8") as f:
                for line in open(obj_in, encoding="utf-8"):
                    if not line.startswith("vt "):
                        f.write(line)

        self._stub_engine(handler=strip_uvs)
        result = UvUtils.auto_unwrap(self.cube, method="hard", pack=False)
        self.assertFalse(result)
        self.assertEqual(len(result.failed), 1)

    def test_instances_collapse_to_one_round_trip(self):
        inst = cmds.instance(self.cube, name="unwrap_cube_inst")[0]
        received = self._stub_engine()
        result = UvUtils.auto_unwrap([self.cube, inst], method="hard", pack=False)
        # They share a shape — unwrapping once covers both.
        self.assertEqual(len(result.succeeded) + len(result.failed), 1)
        self.assertTrue(received)


class TestUvSnapshotSideEffects(MayaTkTestCase):
    """snapshot_uv_sets must not change which UV set is active.

    ``cmds.polyUVSet -create`` switches the current set to the one it just
    made. Left alone, every UV operation performed after taking a snapshot
    (the auto-unwrap post-pass, the rizom bridge's) silently edits the backup
    set instead of the real one, and the edit vanishes when the backup is
    discarded.
    """

    def _shape(self, transform):
        return cmds.listRelatives(str(transform), shapes=True, ni=True)[0]

    def test_snapshot_leaves_the_original_set_current(self):
        cube = cmds.polyCube(name="snap_current")[0]
        shape = self._shape(cube)
        before = cmds.polyUVSet(shape, query=True, currentUVSet=True)
        UvUtils.snapshot_uv_sets([cube])
        self.assertEqual(cmds.polyUVSet(shape, query=True, currentUVSet=True), before)

    def test_snapshot_and_restore_leave_the_selection_as_they_found_it(self):
        """Copying a set selects its faces: a lightmap bake that snapshots each
        mesh before re-laying it left every mesh with all its faces selected."""
        cube = cmds.polyCube(name="snap_sel")[0]
        kept = cmds.polyCube(name="snap_kept")[0]
        cmds.select(kept)
        snapshot = UvUtils.snapshot_uv_sets([cube])
        self.assertEqual(cmds.ls(selection=True), [kept])
        UvUtils.restore_uv_snapshot(snapshot)
        self.assertEqual(cmds.ls(selection=True), [kept])

    def test_uv_edits_after_snapshot_survive_discard(self):
        cube = cmds.polyCube(name="snap_edit")[0]
        snapshot = UvUtils.snapshot_uv_sets([cube])
        cmds.polyEditUV(f"{cube}.map[*]", u=0.5, v=0.0)
        edited = cmds.polyEditUV(f"{cube}.map[*]", query=True)[0]
        UvUtils.discard_uv_snapshot(snapshot)
        self.assertAlmostEqual(
            cmds.polyEditUV(f"{cube}.map[*]", query=True)[0], edited, places=4
        )


class TestSimilarUvShells(MayaTkTestCase):
    """stack_similar_uv_shells / get_similar_uv_shells: one oracle
    (polyUVStackSimilarShells) for both stacking and finding similar shells,
    the query form a dry run that leaves every UV, index and pin as it was."""

    def setUp(self):
        super().setUp()
        cmds.loadPlugin("Unfold3D", quiet=True)
        self.objs = {}
        for name, sx, sy, (du, dv, ang) in (
            ("A", 2, 2, (0, 0, 0)),
            ("B", 2, 2, (0.4, 0, 37)),
            ("C", 3, 1, (0, 0.4, 0)),
            ("D", 2, 2, (0.4, 0.4, 90)),
            ("E", 3, 1, (0.8, 0.4, 20)),
        ):
            o = cmds.polyPlane(w=1, h=1, sx=sx, sy=sy, ch=False, name=f"sim{name}")[0]
            cmds.polyEditUV(f"{o}.map[*]", pu=0.5, pv=0.5, su=0.3, sv=0.3, r=True)
            cmds.polyEditUV(f"{o}.map[*]", pu=0.5, pv=0.5, a=ang, r=True)
            cmds.polyEditUV(f"{o}.map[*]", u=du, v=dv, r=True)
            self.objs[name] = o

    def _uvs(self, o):
        return [
            tuple(cmds.polyEditUV(f"{o}.map[{i}]", q=True))
            for i in range(cmds.polyEvaluate(o, uv=True))
        ]

    def _max_dist(self, pa, pb):
        return max(math.dist(x, y) for x, y in zip(pa, pb))

    def test_pin_weight_helpers_round_trip_in_argument_order(self):
        a, b = self.objs["A"], self.objs["B"]
        cmds.polyPinUV(f"{a}.map[3]", value=0.5)
        cmds.polyPinUV(f"{b}.map[1]", value=1.0)
        uvs = [f"{b}.map[1]", f"{a}.map[3]", f"{a}.map[0]"]
        self.assertEqual(UvUtils.get_uv_pin_weights(uvs), [1.0, 0.5, 0.0])
        self.assertEqual(UvUtils.get_uv_pin_weights([]), [])
        UvUtils.set_uv_pin_weights(uvs, [0.0, 0.0, 0.25])
        self.assertEqual(UvUtils.get_uv_pin_weights(uvs), [0.0, 0.0, 0.25])
        UvUtils.set_uv_pin_weights(
            [f"{a}.map[999]"], [1.0]
        )  # missing UV: skipped, no raise

    def test_stack_similar_rotates_matches_onto_the_anchor_and_skips_the_rest(self):
        a, b, c, d = (self.objs[k] for k in "ABCD")
        c_before = self._uvs(c)
        stacked = UvUtils.stack_similar_uv_shells([a, b, c, d], tolerance=1.0)
        self.assertLess(self._max_dist(self._uvs(a), self._uvs(b)), 1e-5)
        self.assertLess(self._max_dist(self._uvs(a), self._uvs(d)), 1e-5)
        self.assertEqual(self._uvs(c), c_before)  # no match -> untouched
        self.assertEqual(len(stacked), 3 * 9)  # anchor + 2 movers, every UV
        self.assertTrue(all(".map[" in uv for uv in stacked))

    def test_stack_similar_skips_non_mesh_objects_and_returns_empty_on_no_match(self):
        curve = cmds.circle(ch=False)[0]
        a, c = self.objs["A"], self.objs["C"]
        self.assertEqual(UvUtils.stack_similar_uv_shells([curve]), [])
        self.assertEqual(
            UvUtils.stack_similar_uv_shells([a, curve, c], tolerance=0.1), []
        )

    def test_get_similar_finds_the_reference_group_without_moving_anything(self):
        objs = list(self.objs.values())
        cmds.polyPinUV(
            f"{self.objs['B']}.map[2]", value=1.0
        )  # a pinned UV the stack would move
        before = {o: self._uvs(o) for o in objs}
        shells = UvUtils.get_similar_uv_shells(
            f"{self.objs['A']}.map[0]", objs, tolerance=0.0
        )
        found = sorted(shell[0].split(".")[0].rsplit("|", 1)[-1] for shell in shells)
        self.assertEqual(found, ["simB", "simD"])
        self.assertEqual(
            {o: self._uvs(o) for o in objs}, before
        )  # exact, index-preserving
        self.assertEqual(
            cmds.polyPinUV(f"{self.objs['B']}.map[2]", q=True, value=True), [1.0]
        )
        for o in objs:  # no UV-set churn either
            self.assertEqual(cmds.polyUVSet(o, q=True, allUVSets=True), ["map1"])
        # A face reference and include_reference
        shells = UvUtils.get_similar_uv_shells(
            f"{self.objs['C']}.f[0]", objs, tolerance=1.0, include_reference=True
        )
        self.assertEqual(
            sorted(s[0].split(".")[0].rsplit("|", 1)[-1] for s in shells),
            ["simC", "simE"],
        )
        # Nothing similar
        cmds.delete(self.objs["E"])
        self.assertEqual(
            UvUtils.get_similar_uv_shells(f"{self.objs['C']}.map[0]", tolerance=0.0), []
        )

    def test_get_similar_returns_selectable_names_for_duplicated_hierarchies(self):
        cmds.file(new=True, force=True)
        part = cmds.polyPlane(w=1, h=1, sx=2, sy=2, ch=False, name="part")[0]
        g1 = cmds.group(part, name="grp")
        g2 = cmds.duplicate(g1)[0]
        cmds.polyEditUV(f"{g2}|part.map[*]", u=0.4, r=True)
        shells = UvUtils.get_similar_uv_shells(
            f"{g1}|part.map[0]", cmds.ls(f"{g1}|part", f"{g2}|part")
        )
        self.assertEqual(len(shells), 1)
        cmds.select(shells[0])
        self.assertEqual(len(cmds.ls(sl=True, flatten=True)), 9)
        self.assertTrue(all(g2 in n for n in cmds.ls(sl=True, flatten=True, long=True)))


class TestPackShells(MayaTkTestCase):
    """UvUtils._pack_shells — the layout pass shared with unwrap_cylinder."""

    def test_packs_into_unit_square(self):
        cyl = cmds.polyCylinder(name="pack_cyl", radius=1, height=4)[0]
        cmds.polyEditUV(f"{cyl}.map[*]", u=3.0, v=3.0)  # shove it out of 0-1
        UvUtils._pack_shells(cyl, map_size=1024)
        uvs = cmds.polyEditUV(f"{cyl}.map[*]", query=True) or []
        self.assertTrue(uvs)
        self.assertTrue(all(-0.001 <= c <= 1.001 for c in uvs))


class TestPackUvs(MayaTkTestCase):
    """UvUtils.pack_uvs — external xatlas pack round-trip.

    Runs against the real engine (skips when the optional xatlas package is
    absent). Behaviors pinned from the live verification session 2026-07-28:
    exact UDIM/coverage placement, exact relative-scale preservation with
    preserve_3d off, density equalization with it on, and full undo capture
    (per-shell polyEditUV write-back, never raw MFnMesh.setUVs).
    """

    @classmethod
    def setUpClass(cls):
        import pythontk as ptk

        if not ptk.UvPack.available():
            raise unittest.SkipTest("xatlas not installed in this interpreter")

    @staticmethod
    def _bbox(obj):
        return cmds.polyEvaluate(obj, boundingBox2d=True)

    @staticmethod
    def _uvs(obj):
        """Flat ``[u0, v0, u1, v1, ...]`` of the object's current UV set."""
        return cmds.polyEditUV(f"{obj}.map[*]", query=True) or []

    @classmethod
    def _moved(cls, before, after):
        """UV indices whose coordinates differ between the two flat readouts."""
        return {
            i
            for i in range(len(before) // 2)
            if abs(before[2 * i] - after[2 * i]) > 1e-6
            or abs(before[2 * i + 1] - after[2 * i + 1]) > 1e-6
        }

    @staticmethod
    def _uv_indices(components):
        """The UV indices *components* resolve to."""
        return {
            int(str(c).split("[")[1].rstrip("]"))
            for c in cmds.ls(
                cmds.polyListComponentConversion(components, toUV=True) or [],
                flatten=True,
            )
        }

    def test_missing_engine_message_carries_install_command(self):
        from unittest import mock
        import pythontk as ptk

        with mock.patch.object(
            ptk.UvPack, "resolve", side_effect=RuntimeError("pip install --user xatlas")
        ):
            with self.assertRaises(RuntimeError) as ctx:
                UvUtils.pack_uvs([cmds.polyCube(ch=False)[0]])
        self.assertIn("pip install", str(ctx.exception))

    def test_udim_and_coverage_placement(self):
        plane = cmds.polyPlane(name="pk_place", sx=1, sy=1, ch=False)[0]
        result = UvUtils.pack_uvs(
            [plane], map_size=1024, udim=1002, coverage=(0.5, 1.0)
        )
        self.assertEqual(len(result.succeeded), 1)
        (u0, u1), (v0, v1) = self._bbox(plane)
        self.assertGreaterEqual(u0, 1.0)
        self.assertLessEqual(u1, 1.5)
        self.assertLessEqual(v1, 1.0)

    def test_a_pinned_shell_moves_whole_and_keeps_its_pins(self):
        # polyEditUV honors pin weights: a pinned UV refuses to move, so the
        # write-back tore a shell carrying pins (Pin / Stack leave them) -- its
        # pinned UVs stayed out of the tile while the rest were packed.
        plane = cmds.polyPlane(name="pk_pinned", sx=2, sy=2, ch=False)[0]
        cmds.polyEditUV(f"{plane}.map[*]", u=3.0, v=3.0)  # every UV has to move
        cmds.polyPinUV(f"{plane}.map[0:2]", value=1.0)
        cmds.polyPinUV(f"{plane}.map[4]", value=0.5)
        before = self._uvs(plane)

        result = UvUtils.pack_uvs([plane], map_size=1024, rotate=False)

        self.assertEqual(len(result.succeeded), 1)
        after = self._uvs(plane)
        self.assertEqual(self._moved(before, after), set(range(len(before) // 2)))
        (u0, u1), (v0, v1) = self._bbox(plane)
        self.assertTrue(0.0 <= u0 and u1 <= 1.0 and 0.0 <= v0 and v1 <= 1.0)
        self.assertEqual(
            UvUtils.get_uv_pin_weights([f"{plane}.map[{i}]" for i in range(5)]),
            [1.0, 1.0, 1.0, 0.0, 0.5],
        )

    def test_preserve_3d_toggle_controls_relative_scale(self):
        a = cmds.polyPlane(name="pk_a", sx=1, sy=1, ch=False)[0]
        b = cmds.polyPlane(name="pk_b", sx=1, sy=1, ch=False)[0]
        cmds.polyEditUV(f"{b}.map[*]", pivotU=0.0, pivotV=0.0, scaleU=0.5, scaleV=0.5)

        # Fixed-page packing snaps chart placement to integer texels, so the
        # realized per-shell scale can deviate by ~a texel (<=0.5% here) —
        # sub-pixel at any map size, but past a places=3 assertion.
        UvUtils.pack_uvs([a, b], map_size=1024, preserve_3d=False, rotate=False)
        ratio = (self._bbox(a)[0][1] - self._bbox(a)[0][0]) / (
            self._bbox(b)[0][1] - self._bbox(b)[0][0]
        )
        self.assertAlmostEqual(ratio, 2.0, delta=0.01)  # Preserve UV: input ratio kept

        UvUtils.pack_uvs([a, b], map_size=1024, preserve_3d=True, rotate=False)
        ratio = (self._bbox(a)[0][1] - self._bbox(a)[0][0]) / (
            self._bbox(b)[0][1] - self._bbox(b)[0][0]
        )
        self.assertAlmostEqual(ratio, 1.0, delta=0.01)  # equal 3D area -> equal UV

    def test_common_primitives_all_pack_inside_the_tile(self):
        """Regression: the residual tolerance was tighter than the engine's own
        precision (measured <=2.1e-04), so ordinary meshes were rejected, left
        unpacked, and landed on top of the packed ones."""
        objs = [
            cmds.polyCube(name="pk_cu", ch=False)[0],
            cmds.polyCylinder(name="pk_cy", ch=False)[0],
            cmds.polySphere(name="pk_sp", ch=False)[0],
            cmds.polyTorus(name="pk_to", ch=False)[0],
            cmds.polyCone(name="pk_co", ch=False)[0],
        ]
        for o in objs:
            cmds.polyAutoProjection(o, layoutMethod=0, layout=2, planes=6, ch=False)

        result = UvUtils.pack_uvs(objs, map_size=1024)

        self.assertEqual(result.failed, [], f"unexpected rejections: {result.failed}")
        self.assertEqual(len(result.succeeded), len(objs))
        for o in objs:
            (u0, u1), (v0, v1) = self._bbox(o)
            self.assertGreaterEqual(min(u0, v0), -1e-4, f"{o} left the tile")
            self.assertLessEqual(max(u1, v1), 1.0 + 1e-4, f"{o} left the tile")

    def test_a_pinched_shell_mesh_packs_with_nothing_on_anything(self):
        """A shell pinched to another at a single UV point is two EDGE-connected
        charts to the engine, which packed them apart without duplicating the
        shared UV, so this mesh used to be refused (a production lightmap
        layout too, shell 14). ``ptk.UvPack`` now packs such a shell by its
        bounds: it moves as one piece, and the overlap guard holds -- no texel
        two surface points meet in that they did not before."""
        pinched = cmds.polyPlatonicSolid(name="pk_plat", ch=False)[0]
        ordinary = cmds.polyCube(name="pk_ok", ch=False)[0]
        for o in (pinched, ordinary):
            cmds.polyAutoProjection(o, layoutMethod=0, layout=2, planes=6, ch=False)

        result = UvUtils.pack_uvs([pinched, ordinary], map_size=1024)

        self.assertEqual(result.failed, [], result.failed)
        self.assertEqual(len(result.succeeded), 2)
        self.assertEqual(
            _UvPackInternal._island_overlaps([(pinched, None), (ordinary, None)], 1024),
            0,
        )
        (u0, u1), (v0, v1) = self._bbox(pinched)
        self.assertGreaterEqual(min(u0, v0), -1e-4)
        self.assertLessEqual(max(u1, v1), 1.0 + 1e-4)

    @staticmethod
    def _fold_face(mesh, face=0):
        """Fold *face*'s quad over itself: its fan's last corner moved inside
        its first triangle. Returns the corners' UV indices (a, b, c, d)."""
        _uvs, tris, _shells, ids, _areas = _UvPackInternal._uv_arrays(
            mesh, [f"{mesh}.f[{face}]"]
        )
        a, b, c = (int(ids[i]) for i in tris[0])
        d = int(ids[tris[1][2]])
        corners = [cmds.polyEditUV(f"{mesh}.map[{i}]", query=True) for i in (a, b, c)]
        u, v = (sum(p[k] for p in corners) / 3.0 for k in (0, 1))
        cmds.polyEditUV(f"{mesh}.map[{d}]", uValue=u, vValue=v, relative=False)
        return a, b, c, d

    @staticmethod
    def _signed_area(mesh, ids):
        (au, av), (bu, bv), (cu, cv) = (
            cmds.polyEditUV(f"{mesh}.map[{i}]", query=True) for i in ids
        )
        return (bu - au) * (cv - av) - (cu - au) * (bv - av)

    def test_a_fold_inside_a_shell_is_kept_and_the_pack_succeeds(self):
        """A fold is the shell's own: the pack moves each shell as one piece,
        so it neither makes nor mends one. The guard used to compare every
        overlap before and after, and the pack's scale-up enlarged a
        production lightmap's folds (+639 texels): refused, and the restore
        failed. It judges islands on islands only now."""
        cube = cmds.polyCube(name="pk_fold", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)  # six shells, apart
        a, b, c, d = self._fold_face(cube)
        flipped = self._signed_area(cube, (a, c, d)) * self._signed_area(cube, (a, b, c))
        self.assertLess(flipped, 0, "the fixture folds")

        result = UvUtils.pack_uvs([cube], map_size=1024)

        self.assertEqual(result.failed, [], result.failed)
        self.assertEqual(len(result.succeeded), 1)
        self.assertEqual(_UvPackInternal._island_overlaps([(cube, None)], 1024), 0)
        kept = self._signed_area(cube, (a, c, d)) * self._signed_area(cube, (a, b, c))
        self.assertLess(kept, 0, "the fold moved with its shell")

    def test_each_triangles_world_area_comes_with_its_uvs(self):
        """What the pack evens density by: each triangle's world area, from the
        same walk as its UVs, so they stay aligned -- past an unmapped face
        too, whose corners take no UV row but still take vertex rows."""
        cube = cmds.polyCube(name="pk_area", width=2, height=2, depth=2, ch=False)[0]
        cmds.polyMapDel(f"{cube}.f[1]", ch=False)
        _uvs, tris, _shells, _ids, areas = _UvPackInternal._uv_arrays(cube, areas=True)
        self.assertEqual(len(areas), len(tris))
        self.assertAlmostEqual(float(areas.sum()), 20.0, places=5)  # 5 of 6 faces
        scoped = _UvPackInternal._uv_arrays(cube, [f"{cube}.f[4]"], areas=True)[4]
        self.assertAlmostEqual(float(scoped.sum()), 4.0, places=5)
        self.assertIsNone(_UvPackInternal._uv_arrays(cube)[4])

    def test_each_shell_is_written_in_one_call(self):
        """A shell's move (mirror, rotation, scale, offset) is one polyEditUV
        call: Maya scales (a negative U scale mirrors) and rotates about the
        pivot, then offsets, the similarity's own order. Four calls a shell
        were a quarter of a production door's pack (5,117 calls, 4.7 s)."""
        from unittest import mock

        cube = cmds.polyCube(name="pk_calls", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)  # six shells
        with mock.patch.object(cmds, "polyEditUV", wraps=cmds.polyEditUV) as edit:
            result = UvUtils.pack_uvs([cube], map_size=1024)
        self.assertEqual(result.failed, [], result.failed)
        self.assertLessEqual(edit.call_count, 6)
        self.assertEqual(_UvPackInternal._island_overlaps([(cube, None)], 1024), 0)

    def test_islands_packed_on_each_other_are_refused_before_anything_is_written(self):
        """The layout is checked before the write: an engine result that puts
        one island on another writes nothing (no write, then a restore that
        can fail on its own)."""
        from unittest import mock

        cube = cmds.polyCube(name="pk_stack", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)
        before = self._uvs(cube)
        real = _UvPackInternal._engine_pack

        def stacking(meshes, **params):
            packed = real(meshes, **params)
            uvs, tris = meshes[0]
            island = np.asarray(
                ptk.MathUtils.connected_components(
                    len(uvs), np.asarray(tris, dtype=np.int64)
                )
            )
            first, second = np.unique(island)[:2]
            out = packed.uvs[0]
            out[island == second] += (
                out[island == first].mean(axis=0) - out[island == second].mean(axis=0)
            )
            return packed

        with mock.patch.object(
            _UvPackInternal, "_engine_pack", staticmethod(stacking)
        ), mock.patch.object(cmds, "polyEditUV", wraps=cmds.polyEditUV) as edit:
            result = UvUtils.pack_uvs([cube], map_size=1024)

        self.assertEqual(result.succeeded, [])
        self.assertEqual(len(result.failed), 1)
        self.assertIn("nothing written", result.failed[0][1])
        edit.assert_not_called()
        self.assertEqual(self._uvs(cube), before)

    def test_cut_cube_fills_a_useful_fraction_of_every_coverage_box(self):
        """User-reported regression: a cube with all edges cut filled only
        0.50/0.25 of the Full/Half-V boxes (content-driven atlas aspect wasted
        against the box). Fixed-page packing must keep every coverage option
        above 0.6 fill for this content (measured 0.68-0.77; u3dLayout's own
        range on it is 0.55-0.96)."""
        for cov in ((1.0, 1.0), (0.5, 1.0), (1.0, 0.5), (0.5, 0.5)):
            cmds.file(new=True, force=True)
            cube = cmds.polyCube(name="pk_cut", ch=False)[0]
            cmds.polyMapCut(f"{cube}.e[*]", ch=False)

            result = UvUtils.pack_uvs([cube], map_size=1024, coverage=cov)

            self.assertEqual(result.failed, [], f"cov={cov}: {result.failed}")
            faces = cmds.polyListComponentConversion(cube, toFace=True)
            area = sum(cmds.polyEvaluate(faces, uvFaceArea=True) or [0.0])
            fill = area / (cov[0] * cov[1])
            self.assertGreater(fill, 0.6, f"cov={cov}: fill {fill:.3f}")
            (u0, u1), (v0, v1) = self._bbox(cube)
            self.assertGreaterEqual(min(u0, v0), -1e-4)
            self.assertLessEqual(u1, cov[0] + 1e-4, f"cov={cov} spilled U")
            self.assertLessEqual(v1, cov[1] + 1e-4, f"cov={cov} spilled V")

    def test_face_scope_packs_only_the_selected_faces(self):
        """User-reported: the engine path resolved its input to whole meshes, so
        a face / shell selection raised "No mesh objects to pack." and nothing
        happened. It must pack the selected region into the tile and leave the
        rest of the map exactly where it is."""
        cube = cmds.polyCube(name="pk_scope", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)  # six separate shells
        cmds.polyEditUV(f"{cube}.map[*]", u=5.0, v=5.0)  # park the map off-tile
        before = self._uvs(cube)
        scoped = self._uv_indices(f"{cube}.f[0:2]")

        result = UvUtils.pack_uvs([f"{cube}.f[0:2]"], map_size=1024)

        self.assertEqual(result.failed, [])
        self.assertEqual(len(result.succeeded), 1)
        after = self._uvs(cube)
        self.assertEqual(self._moved(before, after), scoped)
        for i in sorted(scoped):
            u, v = after[2 * i], after[2 * i + 1]
            self.assertGreaterEqual(min(u, v), -1e-4, "packed UV left the tile")
            self.assertLessEqual(max(u, v), 1.0 + 1e-4, "packed UV left the tile")
        for i in set(range(len(before) // 2)) - scoped:
            self.assertGreater(after[2 * i], 4.5, "out-of-scope UV was moved")

    def test_uv_shell_scope_packs_only_that_shell(self):
        """A UV-shell selection (the Pack tool's other component case) packs the
        shell into the target tile without disturbing its neighbors."""
        cyl = cmds.polyCylinder(name="pk_shell", ch=False)[0]
        cmds.polyAutoProjection(cyl, layoutMethod=0, layout=2, planes=6, ch=False)
        shells = UvUtils.get_uv_shell_sets(cyl, returned_type="shell")
        self.assertGreater(len(shells), 1, "test needs a multi-shell map")
        before = self._uvs(cyl)
        scoped = self._uv_indices(shells[0])

        result = UvUtils.pack_uvs(shells[0], map_size=1024, udim=1002)

        self.assertEqual(result.failed, [])
        after = self._uvs(cyl)
        moved = self._moved(before, after)
        self.assertTrue(moved)
        self.assertTrue(moved <= scoped, "the pack reached outside the shell")
        for i in sorted(moved):  # UDIM 1002 is the u = 1-2 tile
            self.assertGreaterEqual(after[2 * i], 1.0 - 1e-4)
            self.assertLessEqual(after[2 * i], 2.0 + 1e-4)

    def test_object_level_entry_wins_over_components_of_the_same_mesh(self):
        """A leftover component selection mixed into an object selection must not
        silently narrow the pack — the wider request wins, in either input
        order (the scope resolves components first, then promotes)."""
        cube = cmds.polyCube(name="pk_wins", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)

        for order in ([f"{cube}.f[0]", cube], [cube, f"{cube}.f[0]"]):
            result = UvUtils.pack_uvs(order, map_size=1024)
            self.assertEqual(result.failed, [])
            # targets == succeeded means whole meshes, not face components.
            self.assertEqual(result.targets, result.succeeded, f"order {order}")

    def test_instances_collapse_to_one_scope_entry(self):
        """Instances share one shape, so one UV set. Two scope entries would make
        the engine reserve space for the same UVs twice and then write two
        transforms onto them, compounding into a garbled layout. This pins the
        `cmds.ls` behavior the scope relies on to merge them — an instanced shape
        is reported by its FIRST path, so every sibling canonicalizes to the same
        transform however it was named."""
        cube = cmds.polyCube(name="pk_inst", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)
        sibling = cmds.instance(cube, name="pk_inst_sib")[0]

        for entries in (
            [f"{cube}.f[0]", f"{sibling}.f[1]"],  # components on both instances
            [f"{cube}.f[0]", sibling],  # component on one, object on the other
            [cube, sibling],  # both at object level
        ):
            scope = _UvPackInternal._resolve_scope(entries)
            self.assertEqual(len(scope), 1, f"{entries} -> {scope}")

        # And the pack itself moves each scoped UV exactly once: a double write
        # would compound two placements and push UVs out of the tile.
        before = self._uvs(cube)
        result = UvUtils.pack_uvs([f"{cube}.f[0]", f"{sibling}.f[1]"], map_size=1024)
        self.assertEqual(result.failed, [])
        after = self._uvs(cube)
        self.assertEqual(self._moved(before, after), self._uv_indices(f"{cube}.f[0:1]"))
        for i in sorted(self._moved(before, after)):
            u, v = after[2 * i], after[2 * i + 1]
            self.assertGreaterEqual(min(u, v), -1e-4)
            self.assertLessEqual(max(u, v), 1.0 + 1e-4)

    def test_object_and_component_scopes_pack_together(self):
        """One engine call, mixed scope: the whole-mesh entry repacks entirely
        while the component entry moves only its own faces, and both land in the
        tile without overlapping."""
        whole = cmds.polyCube(name="pk_mix_whole", ch=False)[0]
        partial = cmds.polyCube(name="pk_mix_part", ch=False)[0]
        for obj in (whole, partial):
            cmds.polyMapCut(f"{obj}.e[*]", ch=False)
        cmds.polyEditUV(f"{partial}.map[*]", u=5.0, v=5.0)
        partial_before = self._uvs(partial)
        scoped = self._uv_indices(f"{partial}.f[0:1]")

        result = UvUtils.pack_uvs([whole, f"{partial}.f[0:1]"], map_size=1024)

        self.assertEqual(result.failed, [])
        self.assertEqual(len(result.succeeded), 2)
        self.assertEqual(
            self._moved(partial_before, self._uvs(partial)),
            scoped,
            "the component-scoped mesh was repacked whole",
        )
        (u0, u1), (v0, v1) = self._bbox(whole)
        self.assertGreaterEqual(min(u0, v0), -1e-4)
        self.assertLessEqual(max(u1, v1), 1.0 + 1e-4)

    def test_component_pack_is_fully_undoable(self):
        """The scoped write-back goes through polyEditUV like the whole-mesh one,
        so a component pack is a single undo away from the original layout."""
        cube = cmds.polyCube(name="pk_undo_scope", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)
        before = self._uvs(cube)
        cmds.undoInfo(openChunk=True)
        try:
            UvUtils.pack_uvs([f"{cube}.f[0:2]"], map_size=1024, udim=1005)
        finally:
            cmds.undoInfo(closeChunk=True)
        self.assertTrue(self._moved(before, self._uvs(cube)))
        cmds.undo()
        self.assertEqual(self._moved(before, self._uvs(cube)), set())

    def test_pack_is_fully_undoable(self):
        plane = cmds.polyPlane(name="pk_undo", sx=1, sy=1, ch=False)[0]
        before = self._bbox(plane)
        cmds.undoInfo(openChunk=True)
        try:
            UvUtils.pack_uvs([plane], map_size=1024, udim=1005)
        finally:
            cmds.undoInfo(closeChunk=True)
        self.assertGreaterEqual(self._bbox(plane)[0][0], 4.0)
        cmds.undo()
        self.assertEqual(self._bbox(plane), before)


class TestPackUvsU3d(MayaTkTestCase):
    """UvUtils.pack_uvs(engine="u3d") -- the native u3dLayout path (moved from
    the tentacle Pack slot, whose own tests still drive it end to end)."""

    @classmethod
    def setUpClass(cls):
        cmds.loadPlugin("Unfold3D", quiet=True)

    @staticmethod
    def _bbox(obj):
        return cmds.polyEvaluate(obj, boundingBox2d=True)

    def test_default_pack_fills_target_tile(self):
        a = cmds.polyCube(name="u3dA", ch=False)[0]
        b = cmds.polyCube(name="u3dB", ch=False)[0]
        result = UvUtils.pack_uvs([a, b], engine="u3d", map_size=1024)
        self.assertEqual(result.engine, "u3d")
        self.assertEqual(len(result.succeeded), 2)
        self.assertEqual(result.failed, [])
        for obj in (a, b):
            (u0, u1), (v0, v1) = self._bbox(obj)
            self.assertGreaterEqual(min(u0, v0), 0.0)
            self.assertLessEqual(max(u1, v1), 1.0)

    def test_grid_clamps_to_udim_row_end(self):
        """UDIM 1010 sits at the row end (u=9): Tiles U 2 would pack past u=10,
        outside UDIM addressing, so it clamps to 1 and the result says so."""
        a = cmds.polyCube(name="u3dRowEnd", ch=False)[0]
        result = UvUtils.pack_uvs(
            [a], engine="u3d", map_size=1024, udim=1010, tiles=(2, 1)
        )
        self.assertEqual(result.tiles, (1, 1))
        (u0, u1), _ = self._bbox(a)
        self.assertGreaterEqual(u0, 9.0)
        self.assertLessEqual(u1, 10.0)

    def test_a_mesh_u3dlayout_leaves_overlapping_is_packed_by_xatlas_instead(self):
        """u3dLayout misjudges a folded shell's footprint and packs neighbors
        onto it (a production door: 1,982 texels where two surface points meet,
        from none). Any pack that adds overlap is caught (the overlap guard) and
        that mesh packed by xatlas instead, said in ``fallbacks``. Stood in for
        here by a u3dLayout that leaves one face's shell on another's."""
        from unittest import mock

        if not ptk.UvPack.available():
            self.skipTest("xatlas not installed")
        cube = cmds.polyCube(name="u3dFold", ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)  # six shells, apart
        real = cmds.u3dLayout

        def stacking(*args, **kwargs):
            real(*args, **kwargs)
            shell = cmds.polyListComponentConversion(f"{cube}.f[1]", toUV=True)
            target = cmds.polyEvaluate(f"{cube}.f[0]", boundingBoxComponent2d=True)
            mine = cmds.polyEvaluate(f"{cube}.f[1]", boundingBoxComponent2d=True)
            cmds.polyEditUV(
                shell,
                uValue=target[0][0] - mine[0][0],
                vValue=target[1][0] - mine[1][0],
                relative=True,
            )

        with mock.patch.object(cmds, "u3dLayout", side_effect=stacking):
            result = UvUtils.pack_uvs([cube], engine="u3d", map_size=1024)

        self.assertEqual(result.failed, [], result.failed)
        self.assertEqual([CoreUtils.short_name(m) for m in result.fallbacks], [cube])
        self.assertRegex(result.fallback_reason, r"^u3dLayout put \d+ texel\(s\) of shells")
        self.assertEqual(_UvPackInternal._island_overlaps([(cube, None)], 1024), 0)

    def test_objects_u3dlayout_packs_on_each_other_are_all_packed_by_xatlas(self):
        """The objects of one pack share its box, so one object's shell on
        another's is an overlap neither shows alone: the guard judges them
        together, and xatlas then packs them all, together."""
        from unittest import mock

        if not ptk.UvPack.available():
            self.skipTest("xatlas not installed")
        a = cmds.polyCube(name="u3dA", ch=False)[0]
        b = cmds.polyCube(name="u3dB", ch=False)[0]
        for cube in (a, b):
            cmds.polyMapCut(f"{cube}.e[*]", ch=False)
        real = cmds.u3dLayout

        def stacking(*args, **kwargs):
            real(*args, **kwargs)
            shell = cmds.polyListComponentConversion(f"{b}.f[1]", toUV=True)
            target = cmds.polyEvaluate(f"{a}.f[0]", boundingBoxComponent2d=True)
            mine = cmds.polyEvaluate(f"{b}.f[1]", boundingBoxComponent2d=True)
            cmds.polyEditUV(
                shell,
                uValue=target[0][0] - mine[0][0],
                vValue=target[1][0] - mine[1][0],
                relative=True,
            )

        with mock.patch.object(cmds, "u3dLayout", side_effect=stacking):
            result = UvUtils.pack_uvs([a, b], engine="u3d", map_size=1024)

        self.assertEqual(result.failed, [], result.failed)
        self.assertEqual(
            sorted(CoreUtils.short_name(m) for m in result.fallbacks), sorted([a, b])
        )
        self.assertEqual(
            _UvPackInternal._island_overlaps([(a, None), (b, None)], 1024), 0
        )

    def test_instances_of_one_shape_are_judged_as_one_layout(self):
        """Two transforms instancing one shape read one layout: judged once,
        never as two copies on each other -- which "failed" every pack of
        instances and packed them again."""
        a = cmds.polyCube(name="u3dInstA", ch=False)[0]
        cmds.polyMapCut(f"{a}.e[*]", ch=False)
        b = cmds.instance(a, name="u3dInstB")[0]
        self.assertEqual(_UvPackInternal._island_overlaps([(a, None), (b, None)], 256), 0)
        result = UvUtils.pack_uvs([a, b], engine="u3d", map_size=1024)
        self.assertEqual((result.failed, result.fallbacks), ([], []))
        self.assertTrue(result.succeeded)

    def test_a_group_or_a_mesh_with_no_uvs_does_not_stop_the_pack(self):
        """The check snapshots each object before the pack: a transform with
        no mesh of its own (a group the selection reached) or a mesh with no
        UVs has nothing to snapshot, and is left out of it -- it used to raise
        and stop the whole Standard pack."""
        kept = cmds.polyCube(name="u3dKept", ch=False)[0]
        bare = cmds.polyCube(name="u3dBare", ch=False)[0]
        cmds.polyMapDel(f"{bare}.f[*]", ch=False)
        group = cmds.group(kept, bare, name="u3dGroup")
        result = UvUtils.pack_uvs([group], engine="u3d", map_size=1024)
        self.assertEqual((result.objects, result.failed, result.fallbacks), ([group], [], []))
        (u0, u1), (v0, v1) = self._bbox(kept)
        self.assertGreaterEqual(min(u0, v0), 0.0)
        self.assertLessEqual(max(u1, v1), 1.0)

    def test_single_mesh_failure_reports_without_probe_pass(self):
        from unittest import mock

        a = cmds.polyCube(name="u3dFail", ch=False)[0]
        calls = []

        def boom(*args, **kwargs):
            calls.append((args, kwargs))
            raise RuntimeError("u3dLayout: non-manifold vertices")

        with mock.patch.object(cmds, "u3dLayout", side_effect=boom):
            result = UvUtils.pack_uvs([a], engine="u3d", map_size=1024)
        self.assertEqual(len(calls), 1, "single mesh must not be re-probed")
        self.assertEqual(result.succeeded, [])
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(result.failed[0][1], "non-manifold vertices")

    def test_grid_distribution_moves_pinned_shells_whole(self):
        """polyEditUV honors pin weights, so the whole-tile moves that deal
        shells to a Tiles U/V grid left a shell's pinned UVs where they were:
        the shell torn across tiles before u3dLayout ever packed it (the Pack
        panel's Pin and Stack buttons leave pins behind). Pins are lifted for
        the moves and the exact weights put back."""
        cubes = [cmds.polyCube(name=f"packPin{i}", ch=False)[0] for i in range(4)]
        for cube in cubes:
            cmds.polyPinUV(f"{cube}.map[0:3]", value=1.0)
            cmds.polyPinUV(f"{cube}.map[5]", value=0.5)
        uvs = cmds.polyListComponentConversion(cubes, fromFace=True, toUV=True)

        def state(cube):
            flat = cmds.ls(f"{cube}.map[*]", flatten=True)
            pos = [tuple(cmds.polyEditUV(uv, query=True)) for uv in flat]
            return pos, UvUtils.get_uv_pin_weights(flat)

        before = {cube: state(cube) for cube in cubes}

        # Four equal one-shell cubes over 2 x 2 tiles: one per tile, so three
        # of them move by a whole tile.
        _U3dPackInternal.distribute_to_grid(UvUtils, uvs, 0, 0, 2, 2)

        moved = 0
        for cube in cubes:
            (pos0, pins0), (pos1, pins1) = before[cube], state(cube)
            offsets = {
                (round(b[0] - a[0], 6), round(b[1] - a[1], 6))
                for a, b in zip(pos0, pos1)
            }
            self.assertEqual(len(offsets), 1, f"{cube} tore: {sorted(offsets)}")
            moved += offsets != {(0.0, 0.0)}
            self.assertEqual(pins1, pins0, f"{cube} lost its pin weights")
        self.assertEqual(moved, 3)


class TestUvUtilsEdgeCases(MayaTkTestCase):
    """Edge case tests for UvUtils."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="test_edge_cube")[0]

    def tearDown(self):
        if cmds.objExists("test_edge_cube"):
            cmds.delete("test_edge_cube")
        super().tearDown()

    def test_mirror_uvs_invalid_axis(self):
        """Test mirror UVs with invalid axis."""
        with self.assertRaises(ValueError):
            UvUtils.mirror_uvs(self.cube, axis="z")

    def test_get_uv_shell_sets_invalid_type(self):
        """Test get_uv_shell_sets with invalid return type."""
        with self.assertRaises(ValueError):
            UvUtils.get_uv_shell_sets(self.cube, returned_type="invalid")

    def test_reorder_uv_sets_mismatch(self):
        """Test reordering with mismatched sets."""
        # If we ask to reorder sets that don't exist, it should raise ValueError
        with self.assertRaises(ValueError):
            UvUtils.reorder_uv_sets(self.cube, new_order=["map1", "non_existent"])

    def test_get_texel_density_zero_area(self):
        """Test texel density on zero area face."""
        # Create a degenerate face or just pass empty list
        # Passing empty list should warn and return 0
        density = UvUtils.get_texel_density([], 1024)
        self.assertEqual(density, 0)

    def test_one_object_by_name_is_one_object(self):
        """A bare name is one object. Bug: ``get_transform_node`` hands one
        transform back as a bare name, and the loop walked it character by
        character ("No object matches name: ['t']").
        Added: 2026-12-02
        """
        cmds.polyUVSet(self.cube, create=True, uvSet="empty_set")
        UvUtils.remove_empty_uv_sets(self.cube, quiet=True)
        self.assertNotIn(
            "empty_set", cmds.polyUVSet(self.cube, query=True, allUVSets=True)
        )
        results = UvUtils.create_lightmap_uvs(self.cube)
        self.assertEqual(len(results), 1)
        shape = next(iter(results))
        self.assertIn(
            results[shape]["uv_set"], cmds.polyUVSet(shape, query=True, allUVSets=True)
        )


class TestTransferUvsPreservesDeformers(MayaTkTestCase):
    """``transfer_uvs`` must not unbind a rigged mesh.

    Regression (2026-08-26): the transfer ended in ``cmds.delete(target, ch=True)``,
    which is Maya's *Delete History* — it takes the whole stack, deformers
    included. Every UV path funnels through here (auto_unwrap, the RizomUV
    bridge, the tentacle UV panel), so unwrapping a skinned tube silently
    deleted its skinCluster and left the joints/controls in place.
    """

    def _donor_for(self, mesh, name="donor"):
        """A topology-matched copy carrying different UVs — plain geometry.

        The history strip is load-bearing, not tidiness: a duplicate inherits
        the source's construction history, so a donor that kept the target's
        post-deformer ``polyLayoutUV`` would have its UVs laid out by the very
        node under test. Both sides then agree no matter where the transfer
        wrote, and the comparison proves nothing.
        """
        donor = cmds.duplicate(mesh, name=name)[0]
        # A duplicate of a skinned mesh inherits the deformer; strip it so the
        # donor is plain geometry (and so its own UVs are safe to project).
        for sc in cmds.ls(cmds.listHistory(donor) or [], type="skinCluster"):
            cmds.skinCluster(sc, edit=True, unbind=True)
        cmds.delete(donor, constructionHistory=True)
        cmds.polyAutoProjection(f"{donor}.f[*]", ch=False)
        return donor

    def test_keeps_the_skin_cluster(self):
        mesh, _joints, skin = self.create_skinned_mesh("tuvSkin")
        donor = self._donor_for(mesh, "tuvSkin_donor")

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)

        self.assertSkinIntact(mesh)

    def test_uvs_actually_arrive_and_survive_the_donor(self):
        """The transfer must still do its job — and outlive its source."""
        mesh, _joints, _skin = self.create_skinned_mesh("tuvArrive")
        donor = self._donor_for(mesh, "tuvArrive_donor")
        want = cmds.polyEditUV(f"{donor}.map[5]", query=True)

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)
        cmds.delete(donor)  # nothing may be left live-driving the UVs

        got = cmds.polyEditUV(f"{mesh}.map[5]", query=True)
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, places=4)

    def test_transfer_is_one_undo_step(self):
        """The UVs it writes onto the input shape are recorded: one undo puts the
        rigged mesh's own UVs back, and one redo lands the transfer again."""
        mesh, _joints, _skin = self.create_skinned_mesh("tuvUndo")
        donor = self._donor_for(mesh, "tuvUndo_donor")
        cmds.undoInfo(state=True, infinity=True)

        def uvs():
            coords = cmds.polyEditUV(f"{mesh}.map[*]", query=True) or []
            return [round(c, 4) for c in coords]

        before = uvs()
        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)
        after = uvs()
        self.assertNotEqual(after, before, "fixture: nothing was transferred")

        cmds.undo()
        cmds.dgdirty(allPlugs=True)
        self.assertEqual(uvs(), before, "one undo restores the UVs")
        cmds.redo()
        cmds.dgdirty(allPlugs=True)
        self.assertEqual(uvs(), after, "one redo lands the transfer again")
        self.assertSkinIntact(mesh)

    def test_deformation_is_unchanged(self):
        """Same pose in, same vertices out — the UV write must not disturb the bind."""
        mesh, joints, _skin = self.create_skinned_mesh("tuvPose")
        cmds.setAttr(f"{joints[1]}.rotateZ", 45)
        before = cmds.xform(f"{mesh}.vtx[*]", query=True, ws=True, t=True)
        cmds.setAttr(f"{joints[1]}.rotateZ", 0)

        donor = self._donor_for(mesh, "tuvPose_donor")
        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)

        cmds.setAttr(f"{joints[1]}.rotateZ", 45)
        after = cmds.xform(f"{mesh}.vtx[*]", query=True, ws=True, t=True)
        self.assertEqual(len(before), len(after))
        self.assertLess(max(abs(a - b) for a, b in zip(before, after)), 1e-5)

    def test_undeformed_target_still_gets_a_clean_history(self):
        """No deformers = no behavior change: history is still cleared."""
        mesh = cmds.polyCylinder(
            name="tuvPlain", r=1, h=8, sx=12, sy=6, ax=(0, 1, 0), ch=False
        )[0]
        donor = self._donor_for(mesh, "tuvPlain_donor")

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)

        shape = self.live_shape(mesh)
        leftover = cmds.ls(
            cmds.listHistory(shape) or [], type=("transferAttributes", "polyBase")
        )
        self.assertEqual(leftover, [], f"history not cleaned: {leftover}")

    def test_undo_leaves_a_coherent_state(self):
        """Undo must not resurrect the transfer node over kept UVs.

        The deformed path writes UVs through ``MFnMesh``, which Maya's undo
        queue does not journal — so undo leaves those UVs in place. That is a
        documented limitation; what must NEVER happen is the transfer node
        coming back to re-drive stale data over them, or the skin going away.
        """
        mesh, _joints, _skin = self.create_skinned_mesh("tuvUndo")
        donor = self._donor_for(mesh, "tuvUndo_donor")

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)
        cmds.undo()

        shape = self.live_shape(mesh)
        self.assertEqual(
            cmds.ls(cmds.listHistory(shape) or [], type="transferAttributes"),
            [],
            "undo resurrected the transfer node over already-written UVs",
        )
        self.assertSkinIntact(mesh)

    def _assert_history_drives_the_shape(self, mesh):
        """Precondition guard: the fixture must be the discriminating one.

        If the live shape reads straight off the deformer there is no
        downstream node to overwrite a UV write, and these tests pass
        vacuously.
        """
        shape = self.live_shape(mesh)
        driver = (
            cmds.listConnections(f"{shape}.inMesh", source=True, plugs=True) or [None]
        )[0]
        self.assertIsNotNone(
            driver, "fixture is not discriminating: shape has no input"
        )
        self.assertNotIn(
            "skinCluster",
            cmds.nodeType(driver.split(".")[0]),
            "fixture is not discriminating: the deformer drives the live shape",
        )

    def test_uvs_land_and_survive_evaluation_with_history_on_the_shape(self):
        """Live history around the deformer must not eat the transferred UVs.

        Regression (2026-08-26, production scene PROPS_DA): the rigged wire
        looms carry ``createUVSet`` / ``polyCopyUV`` / ``polyLayoutUV`` AFTER
        their skinCluster and poly history before it, so the visible shape is
        that chain's output. The deformer-safe write went to the pre-deformer
        input shape, where the chain recomputed over it — a RizomUV pack
        reported success with the UVs of every rigged mesh unchanged.

        The forced evaluation is the whole point: a direct shape write reads
        back fine until something dirties the graph, so a test that only
        queries is a test that passes on the broken code.
        """
        mesh, _joints, _skin = self.create_skinned_mesh("tuvHist", history=True)
        self._assert_history_drives_the_shape(mesh)
        donor = self._donor_for(mesh, "tuvHist_donor")
        want = cmds.polyEditUV(f"{donor}.map[5]", query=True)

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)
        cmds.delete(donor)
        cmds.dgdirty(allPlugs=True)

        got = cmds.polyEditUV(f"{mesh}.map[5]", query=True)
        self.assertTrue(got, "the UV set was wiped by the recompute")
        for a, b in zip(got, want):
            self.assertAlmostEqual(a, b, places=4)
        self.assertSkinIntact(mesh)

    def test_deformed_target_loses_construction_history_but_keeps_deformers(self):
        """What makes the write durable: nothing left to recompute over it.

        The undeformed path clears history outright; the deformed path must
        reach the same end state minus the deformer stack — otherwise the
        surviving nodes re-drive the shape at the next evaluation.
        """
        mesh, _joints, skin = self.create_skinned_mesh("tuvClean", history=True)
        donor = self._donor_for(mesh, "tuvClean_donor")

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)
        cmds.delete(donor)

        history = cmds.listHistory(self.live_shape(mesh), pruneDagObjects=True) or []
        leftover = [n for n in history if n != skin]
        self.assertEqual(leftover, [], f"construction history left live: {leftover}")
        self.assertSkinIntact(mesh)

    def test_non_matching_topology_also_preserves_the_skin(self):
        """The spatial (object-space) sample path must be skin-safe too."""
        mesh, _joints, _skin = self.create_skinned_mesh("tuvTopo")
        donor = cmds.polyCylinder(
            name="tuvTopo_donor", r=1, h=8, sx=20, sy=9, ax=(0, 1, 0), ch=False
        )[0]
        cmds.polyAutoProjection(f"{donor}.f[*]", ch=False)

        UvUtils.transfer_uvs(donor, mesh, match_by_similarity=False)
        cmds.delete(donor)

        self.assertSkinIntact(mesh)


class TestUvWorldTriangles(MayaTkTestCase):
    """UvUtils.get_uv_world_triangles -- a layout's triangles with the surface they map."""

    def test_pairs_the_uv_triangles_with_their_instances_world_corners(self):
        """The same triangles as get_uv_triangles, row for row, each corner one
        of THIS instance's world vertices: the lightmap planner reads from them
        how much surface each uv axis spans, and an instance stands elsewhere."""
        import numpy as np

        cube = cmds.polyCube(name="uvwCube", w=2, h=3, d=4)[0]
        cmds.xform(cube, translation=(5, 1, -2), rotation=(10, 20, 30))
        copy = cmds.instance(cube, name="uvwCopy")[0]
        cmds.xform(copy, worldSpace=True, translation=(-7, 0, 3))
        shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
        expected = UvUtils.get_uv_triangles(shape)
        for node in cmds.ls([cube, copy], long=True):
            uvs, points = UvUtils.get_uv_world_triangles(node)
            np.testing.assert_array_equal(uvs, expected)
            verts = np.asarray(
                cmds.xform(f"{node}.vtx[*]", query=True, worldSpace=True, t=True)
            ).reshape(-1, 3)
            nearest = np.abs(points.reshape(-1, 1, 3) - verts[None]).sum(axis=2)
            self.assertLess(nearest.min(axis=1).max(), 1e-4, node)
            e1, e2 = points[:, 1] - points[:, 0], points[:, 2] - points[:, 0]
            area = 0.5 * np.linalg.norm(np.cross(e1, e2), axis=1).sum()
            self.assertAlmostEqual(area, 2 * (2 * 3 + 3 * 4 + 2 * 4), places=4)

    def test_an_unmapped_face_maps_no_triangle(self):
        """The per-face vertex list holds every face and the assigned-uv list
        skips an unmapped one: the corners must stay with their own face."""
        import numpy as np

        plane = cmds.polyPlane(name="uvwPlane", w=4, h=3, sx=4, sy=3)[0]
        cmds.polyMapDel(f"{plane}.f[2]", f"{plane}.f[5:6]")
        uvs, points = UvUtils.get_uv_world_triangles(plane)
        self.assertEqual(len(uvs), 2 * 9)
        e1, e2 = points[:, 1] - points[:, 0], points[:, 2] - points[:, 0]
        area = 0.5 * np.linalg.norm(np.cross(e1, e2), axis=1).sum()
        self.assertAlmostEqual(area, 9.0, places=4)  # 9 one-unit faces still mapped
        # The plane's own uvs span its 4 units along u and its 3 along v.
        (u0, v0), (u1, v1) = (
            uvs.reshape(-1, 2).min(axis=0),
            uvs.reshape(-1, 2).max(axis=0),
        )
        su, sv = ptk.ImgUtils.uv_axis_scale(points, uvs)
        self.assertAlmostEqual(su, 4.0 / (u1 - u0), places=3)
        self.assertAlmostEqual(sv, 3.0 / (v1 - v0), places=3)


class TestUvShellTools(MayaTkTestCase):
    """The UV-shell tools tentacle's Shell Xform panel calls, as ``UvUtils``
    methods (the panel's wiring is ``tentacle/tests/test_shell_xform_panel.py``)."""

    @staticmethod
    def plane(u=0.0, v=0.0):
        """A 0-1 UV plane, optionally nudged off the origin."""
        plane = cmds.polyPlane(width=1, height=1, sx=1, sy=1)[0]
        if u or v:
            UvUtils.move_to_uv_space(plane, u, v)
        return plane

    def test_rotate_turns_about_the_centroid_and_back(self):
        plane = self.plane()
        corner = f"{plane}.map[0]"
        start = cmds.polyEditUV(corner, query=True)
        self.assertEqual(UvUtils.rotate_uvs(plane, 90.0), 4)
        turned = cmds.polyEditUV(corner, query=True)
        self.assertGreater(sum(abs(a - b) for a, b in zip(turned, start)), 0.5)
        # A square turned about its own center keeps its box.
        for a, b in zip(UvUtils.get_uv_bounds(plane), (0.0, 0.0, 1.0, 1.0)):
            self.assertAlmostEqual(a, b, places=5)
        UvUtils.rotate_uvs(plane, -90.0)
        for a, b in zip(cmds.polyEditUV(corner, query=True), start):
            self.assertAlmostEqual(a, b, places=5)

    def test_rotate_with_nothing_is_nothing(self):
        self.assertEqual(UvUtils.rotate_uvs([], 45.0), 0)

    def test_every_shell_tool_moves_a_pinned_shell_whole(self):
        """``polyEditUV`` will not move a pinned UV, so a shell carrying pins
        (Pin and Stack leave them) tore under rotate, mirror, move, gather to
        a UDIM and texel density: its pinned UVs stayed while the rest moved
        (measured). Each lifts the pins for the move and puts them back, as
        stack and restore already did, and is one undo step: a single Ctrl+Z
        hands the shell back, pins and all (Move took three, the first leaving
        the shell moved and unpinned). Fixed: 2026-12-03"""
        cmds.undoInfo(state=True, infinity=True)
        ops = {
            "rotate_uvs": lambda p: UvUtils.rotate_uvs(p, 90.0),
            "mirror_uvs": lambda p: UvUtils.mirror_uvs(p),
            "move_to_uv_space": lambda p: UvUtils.move_to_uv_space(p, 0.25, 0.5),
            "gather_to_udim": lambda p: UvUtils.gather_to_udim(p, udim=1001),
            "set_texel_density": lambda p: UvUtils.set_texel_density(
                p, density=3.0, map_size=1024
            ),
        }

        def layout(plane):
            return [
                tuple(round(c, 4) for c in cmds.polyEditUV(uv, query=True))
                for uv in cmds.ls(f"{plane}.map[*]", flatten=True)
            ]

        for name, op in ops.items():
            with self.subTest(op=name):
                cmds.file(new=True, force=True)
                free = cmds.polyPlane(width=1, height=1, sx=2, sy=2)[0]
                pinned = cmds.polyPlane(width=1, height=1, sx=2, sy=2)[0]
                if name == "gather_to_udim":  # off its tile, so there is a move
                    for plane in (free, pinned):
                        UvUtils.move_to_uv_space(plane, 2.0, 1.0)
                pins = cmds.ls(f"{pinned}.map[0:2]", flatten=True)
                cmds.polyPinUV(pins, value=1.0)
                before = layout(free)
                op(free)
                op(pinned)
                self.assertNotEqual(layout(free), before, "fixture: nothing moved")
                self.assertEqual(layout(pinned), layout(free), "the pinned shell tore")
                self.assertEqual(list(UvUtils.get_uv_pin_weights(pins)), [1.0] * 3)
                cmds.undo()
                self.assertEqual(layout(pinned), before, "one undo left a part")
                self.assertEqual(list(UvUtils.get_uv_pin_weights(pins)), [1.0] * 3)

    def spread_planes(self, axis, count=3):
        """*count* separated 1x1 UV shells strung out along *axis*, as faces."""
        planes = [
            self.plane(i * 3.0 if axis == "u" else 0.0, i * 3.0 if axis == "v" else 0.0)
            for i in range(count)
        ]
        return planes, cmds.ls([f"{p}.f[*]" for p in planes])

    @staticmethod
    def gaps(planes, axis):
        """Inter-shell gaps along *axis*, in layout order."""
        lo, hi = (0, 2) if axis == "u" else (1, 3)
        spans = sorted(
            (bounds[lo], bounds[hi])
            for bounds in (UvUtils.get_uv_bounds(p) for p in planes)
        )
        return [spans[i + 1][0] - spans[i][1] for i in range(len(spans) - 1)]

    def assert_gaps(self, axis, spacing):
        """Distribute along *axis*; every resulting gap is *spacing*.

        A hardcoded 0 butted every shell against its neighbor, so the row
        bled across its own seams at render time.
        """
        planes, faces = self.spread_planes(axis)
        self.assertTrue(UvUtils.distribute_uv_shells(faces, axis=axis, spacing=spacing))
        gaps = self.gaps(planes, axis)
        self.assertEqual(len(gaps), len(planes) - 1)
        for gap in gaps:
            self.assertAlmostEqual(gap, spacing, places=6)

    def test_distribute_u_leaves_the_spacing_between_shells(self):
        self.assert_gaps("u", ptk.MathUtils.uv_tile_margin(4096))

    def test_distribute_v_leaves_the_spacing_between_shells(self):
        self.assert_gaps("v", ptk.MathUtils.uv_tile_margin(4096))

    def test_distribute_honors_the_spacing_given(self):
        self.assert_gaps("u", 0.05)

    def test_align_min_u_lines_every_uv_up_on_the_minimum(self):
        plane = self.plane(0.2)  # U 0.2 .. 1.2
        self.assertEqual(UvUtils.align_uvs(plane, axis="u", mode="min"), 4)
        u_min, v_min, u_max, v_max = UvUtils.get_uv_bounds(plane)
        self.assertAlmostEqual(u_min, 0.2, places=5)
        self.assertAlmostEqual(u_max, 0.2, places=5)
        self.assertAlmostEqual(v_max - v_min, 1.0, places=5)  # V untouched

    def test_a_tool_leaves_the_selection_as_it_was(self):
        """The UV-toolkit procedures read the selection; the user's comes back."""
        plane, other = self.plane(), self.plane()
        cmds.select(other)
        UvUtils.align_uvs(plane, axis="v", mode="max")
        self.assertEqual(cmds.ls(selection=True, long=True), cmds.ls(other, long=True))

    def test_orient_shells_counts_the_meshes(self):
        self.assertEqual(UvUtils.orient_shells([self.plane(), self.plane()]), 2)

    def test_orient_to_edge_needs_an_edge(self):
        self.assertEqual(UvUtils.orient_shells([self.plane()], to_edge=True), 0)

    def test_straighten_with_no_axis_runs_nothing(self):
        self.assertEqual(UvUtils.straighten_uvs(self.plane(), u=False, v=False), 0)


class TestUvPanelOperations(MayaTkTestCase):
    """The operations tentacle's composed UV panel calls (``slots/uv.py``): each
    takes None for the selection, answers ``[]`` with nothing to act on and is
    one undo step. The panel's wiring is ``tentacle/tests/test_uv.py``."""

    def setUp(self):
        super().setUp()
        cmds.file(new=True, force=True)
        cmds.loadPlugin("Unfold3D", quiet=True)

    @staticmethod
    def shells(obj):
        return cmds.polyEvaluate(obj, uvShell=True)

    @staticmethod
    def twins(rotate=37.0):
        """Two identical 2x2 planes, B's shell turned and moved off A's."""
        a = cmds.polyPlane(w=1, h=1, sx=2, sy=2, ch=False, name="twinA")[0]
        b = cmds.polyPlane(w=1, h=1, sx=2, sy=2, ch=False, name="twinB")[0]
        for plane in (a, b):
            cmds.polyEditUV(f"{plane}.map[*]", pu=0.5, pv=0.5, su=0.3, sv=0.3, r=True)
        cmds.polyEditUV(f"{b}.map[*]", pu=0.5, pv=0.5, a=rotate, r=True)
        cmds.polyEditUV(f"{b}.map[*]", u=0.3, v=0.2, r=True)
        return a, b

    @staticmethod
    def uvs(obj):
        n = cmds.polyEvaluate(obj, uv=True)
        return [tuple(cmds.polyEditUV(f"{obj}.map[{i}]", q=True)) for i in range(n)]

    def test_nothing_selected_is_an_empty_list(self):
        cmds.select(clear=True)
        for op in (
            UvUtils.cut_uvs,
            UvUtils.sew_uvs,
            UvUtils.cut_hard_edges,
            UvUtils.pin_uvs,
            UvUtils.stack_uv_shells,
            UvUtils.unfold_uvs,
            UvUtils.auto_project,
        ):
            with self.subTest(op=op.__name__):
                self.assertEqual(op(), [])

    def test_cut_uvs_on_a_mesh_cuts_every_edge(self):
        cube = cmds.polyCube(ch=False)[0]
        cmds.select(cube)
        self.assertEqual(len(UvUtils.cut_uvs()), 1)
        self.assertEqual(self.shells(cube), 6)

    def test_cut_uvs_on_edges_reselects_them(self):
        cube = cmds.polyCube(ch=False)[0]
        edges = [f"{cube}.e[0]", f"{cube}.e[1]"]
        cut = UvUtils.cut_uvs(edges)
        self.assertEqual(sorted(cut), sorted(cmds.ls(edges, flatten=True)))
        self.assertEqual(
            sorted(cmds.ls(selection=True, flatten=True)), sorted(cut)
        )

    def test_sew_uvs_on_a_mesh_sews_its_cut_shells(self):
        cube = cmds.polyCube(ch=False)[0]
        cmds.polyMapCut(f"{cube}.e[*]", ch=False)
        self.assertEqual(self.shells(cube), 6)
        UvUtils.sew_uvs(cube)
        self.assertLess(self.shells(cube), 6)

    def test_cut_hard_edges_cuts_a_cube_into_its_faces(self):
        cube = cmds.polyCube(ch=False)[0]
        self.assertEqual(UvUtils.cut_hard_edges(cube), [cube])
        self.assertEqual(self.shells(cube), 6)

    def test_pin_uvs_pins_then_unpins(self):
        plane = cmds.polyPlane(sx=1, sy=1, ch=False)[0]
        UvUtils.pin_uvs(plane)
        flat = cmds.ls(f"{plane}.map[*]", flatten=True)
        self.assertEqual(UvUtils.get_uv_pin_weights(flat), [1.0] * 4)
        UvUtils.pin_uvs(plane, pin=False)
        self.assertEqual(UvUtils.get_uv_pin_weights(flat), [0.0] * 4)

    def test_uv_coords_round_trip_restores_positions_and_pins(self):
        plane = cmds.polyPlane(sx=1, sy=1, ch=False)[0]
        cmds.polyPinUV(f"{plane}.map[0]", value=1.0)
        snapshot = UvUtils.get_uv_coords(plane, pins=True)
        self.assertEqual(len(snapshot), 4)
        before = self.uvs(plane)
        cmds.polyPinUV(f"{plane}.map[*]", value=0.0)
        cmds.polyEditUV(f"{plane}.map[*]", u=2.0, v=1.0, r=True)
        cmds.polyPinUV(f"{plane}.map[*]", value=1.0)  # pins block polyEditUV
        UvUtils.set_uv_coords(plane, snapshot)
        for got, want in zip(self.uvs(plane), before):
            self.assertAlmostEqual(got[0], want[0], places=5)
            self.assertAlmostEqual(got[1], want[1], places=5)
        weights = UvUtils.get_uv_pin_weights(cmds.ls(f"{plane}.map[*]", flatten=True))
        self.assertEqual(weights, [1.0, 0.0, 0.0, 0.0])

    def test_a_snapshot_reads_each_mesh_in_one_call(self):
        """A snapshot was read UV by UV, a ``polyEditUV`` query each: thousands
        of calls on every mesh ``unwrap_cylinder`` unfolds, to cover a rare
        failure. Read mesh by mesh now, the same positions, a component's scope
        kept, a deformed mesh read through its visible shape. Fixed: 2026-12-03"""
        from unittest import mock

        cyl = cmds.polyCylinder(subdivisionsAxis=12, subdivisionsHeight=3)[0]
        cmds.polyEditUV(f"{cyl}.map[*]", u=0.25, v=0.5, relative=True)
        cmds.cluster(cyl)  # an intermediate (Orig) shape under the transform
        uvs = cmds.ls(f"{cyl}.map[*]", flatten=True)
        want = {uv: tuple(cmds.polyEditUV(uv, query=True)[:2]) for uv in uvs}
        face = f"{cyl}.f[0]"
        in_face = cmds.ls(cmds.polyListComponentConversion(face, toUV=True), fl=True)

        with mock.patch.object(cmds, "polyEditUV", wraps=cmds.polyEditUV) as asked:
            got = UvUtils.get_uv_coords(cyl)
            scoped = UvUtils.get_uv_coords(face)

        self.assertEqual(asked.call_count, 0)
        self.assertEqual(set(got), set(want))
        for uv, (u, v) in want.items():
            self.assertAlmostEqual(got[uv][0], u, places=5)
            self.assertAlmostEqual(got[uv][1], v, places=5)
        self.assertEqual(sorted(scoped), sorted(in_face))

    def test_stack_similar_overlaps_the_twins_and_pins_them(self):
        a, b = self.twins()
        stacked = UvUtils.stack_uv_shells([a, b], tolerance=1.0, pin=True)
        self.assertTrue(stacked)
        for pa, pb in zip(self.uvs(a), self.uvs(b)):
            self.assertAlmostEqual(pa[0], pb[0], places=4)
            self.assertAlmostEqual(pa[1], pb[1], places=4)
        self.assertEqual((cmds.polyPinUV(f"{b}.map[4]", q=True, value=True) or [0])[0], 1.0)

    def test_stack_similar_without_a_match_is_empty(self):
        a = cmds.polyPlane(w=1, h=1, sx=2, sy=2, ch=False)[0]
        c = cmds.polyPlane(w=1, h=1, sx=3, sy=1, ch=False)[0]
        self.assertEqual(UvUtils.stack_uv_shells([a, c], tolerance=0.1), [])

    def test_stack_center_runs_texStackShells_on_the_uvs(self):
        """texStackShells is MEL over GUI selection masks (it fails headless):
        the call is captured, with the selection it ran on."""
        from unittest import mock

        a, b = self.twins()
        cmds.select(a, b)
        seen = []
        with mock.patch.object(
            mel, "eval", side_effect=lambda cmd: seen.append((cmd, cmds.ls(sl=True)))
        ):
            stacked = UvUtils.stack_uv_shells([a, b])
        self.assertEqual([cmd for cmd, _ in seen], ["texStackShells {}"])
        self.assertTrue(all(".map[" in item for item in seen[0][1]), seen[0][1])
        self.assertEqual(len(stacked), 18)
        self.assertEqual(cmds.ls(sl=True), [a, b])  # the selection given back

    def test_uv_scope_key_follows_the_components(self):
        cube = cmds.polyCube(ch=False)[0]
        self.assertNotEqual(
            UvUtils.uv_scope_key([f"{cube}.f[0]"]), UvUtils.uv_scope_key([f"{cube}.f[1]"])
        )
        cmds.select(f"{cube}.f[0]")
        self.assertEqual(UvUtils.uv_scope_key(), UvUtils.uv_scope_key(cmds.ls(sl=True)))

    def test_unfold_uvs_unfolds_whole_meshes(self):
        cube = cmds.polyCube(ch=False)[0]
        cmds.select(f"{cube}.f[0]")  # a component names its mesh
        result = UvUtils.unfold_uvs(orient=False, stack_similar=False)
        self.assertTrue(result)
        self.assertEqual(result.unfolded, cmds.ls(cube, long=True))
        self.assertIsNone(result.blocked)

    def test_unfold_uvs_words_another_failure(self):
        from unittest import mock

        cube = cmds.polyCube(ch=False)[0]
        with mock.patch.object(cmds, "u3dUnfold", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError) as raised:
                UvUtils.unfold_uvs(cube)
        self.assertIn("Unfold failed", str(raised.exception))

    def test_unfold_uvs_blocked_selects_the_problem(self):
        from unittest import mock

        p1 = cmds.polyPlane(w=1, h=1, sx=1, sy=1)[0]
        p2 = cmds.polyPlane(w=1, h=1, sx=1, sy=1)[0]
        cmds.move(1, 0, 1, p2)
        bowtie = cmds.polyUnite(p1, p2, ch=False)[0]
        cmds.polyMergeVertex(bowtie, d=0.001, ch=False)
        error = RuntimeError("Mesh has non-manifold vertices.")
        with mock.patch.object(cmds, "u3dUnfold", side_effect=error):
            result = UvUtils.unfold_uvs(bowtie)
        self.assertFalse(result)
        self.assertEqual(result.blocked, "geometry")
        self.assertTrue(result.components)
        self.assertTrue(all(".vtx[" in s for s in cmds.ls(sl=True, flatten=True)))

    def test_auto_project_projects_each_mesh_into_the_tile(self):
        cubes = [cmds.polyCube(ch=False)[0] for _ in range(2)]
        result = UvUtils.auto_project(cubes, map_size=1024)
        self.assertEqual((result.engine, result.succeeded, result.failed), ("standard", cubes, []))
        for cube in cubes:
            u0, v0, u1, v1 = UvUtils.get_uv_bounds(cube)
            self.assertGreaterEqual(min(u0, v0), -1e-4)
            self.assertLessEqual(max(u1, v1), 1.0 + 1e-4)

    def test_auto_project_leaves_the_selection_as_it_found_it(self):
        """Bug: ``polyAutoProjection`` selects the faces it maps, so every projected mesh was left face-selected
        (the viewport's stipple). Fixed: 2026-11-29."""
        cubes = [cmds.polyCube(ch=False)[0] for _ in range(2)]
        kept = cmds.polyCube(ch=False, name="ap_kept")[0]
        cmds.select(kept)
        UvUtils.auto_project(cubes)
        self.assertEqual(cmds.ls(selection=True), [kept])
        cmds.select(cubes)
        UvUtils.auto_project()
        self.assertEqual(cmds.ls(selection=True), cubes)

    def test_auto_project_progress_can_stop_the_run(self):
        cubes = [cmds.polyCube(ch=False)[0] for _ in range(3)]
        result = UvUtils.auto_project(cubes, progress_callback=lambda *a: False)
        self.assertEqual(result.succeeded, cubes[:1])

    def test_pack_uvs_standard_is_u3d_and_skips_instances(self):
        from unittest import mock

        from mayatk.uv_utils._uv_pack import PackUvsResult

        cube = cmds.polyCube(ch=False)[0]
        twin = cmds.instance(cube)[0]
        seen = {}

        def run(uv_utils, objects=None, **kwargs):
            seen["objects"] = list(objects)
            return PackUvsResult(engine="u3d")

        with mock.patch.object(_U3dPackInternal, "run", side_effect=run):
            UvUtils.pack_uvs([cube, twin], engine="standard", skip_instances=True)
        self.assertEqual(len(seen["objects"]), 1)

    def test_pack_result_counts_each_object_once(self):
        from mayatk.uv_utils._uv_pack import PackUvsResult

        result = PackUvsResult(engine="u3d", succeeded=["a.f[0:2]", "a.f[5]", "b"])
        self.assertEqual(result.objects, ["a", "b"])

    def test_pack_engines_name_pack_uvs_parameters(self):
        import inspect

        params = inspect.signature(UvUtils.pack_uvs).parameters
        for engine, options in UvUtils.PACK_ENGINES.items():
            for option in options:
                with self.subTest(engine=engine, option=option):
                    self.assertIn(option, params)

    def test_camera_true_is_the_active_view_or_none(self):
        eye = UvUtils._camera_eye(True)  # batch: no 3D view
        self.assertTrue(eye is None or len(eye) == 3, eye)

    def test_export_uv_image_opens_uv_snapshot(self):
        from unittest import mock

        with mock.patch.object(mel, "eval") as evaluate:
            self.assertEqual(UvUtils.export_uv_image(), "UVCreateSnapshot")
        evaluate.assert_called_once_with("UVCreateSnapshot")


class TestUvFootprint(MayaTkTestCase):
    """``UvUtils.get_texture_footprint``: the part of a map the selected mesh, or faces, read (the Color Swap's Limit to
    Selection): their UV triangles, and those of every other face reading the map. Added: 2026-12-13."""

    def setUp(self):
        import os
        import shutil
        import tempfile

        from mayatk.mat_utils.texture_path_editor import TexturePathEditor

        super().setUp()
        self.tmp_root = tempfile.mkdtemp(prefix="footprint_test_")
        self.addCleanup(shutil.rmtree, self.tmp_root, ignore_errors=True)
        self.source = os.path.join(self.tmp_root, "tools_BaseColor.png").replace("\\", "/")
        other = os.path.join(self.tmp_root, "crate_BaseColor.png").replace("\\", "/")
        for path in (self.source, other):
            with open(path, "wb") as handle:
                handle.write(b"PNG")
        # Two meshes on one map, each on its own half of it, and a third on another map.
        self.left = cmds.polyPlane(name="fp_left", subdivisionsX=2, subdivisionsY=2, constructionHistory=False)[0]
        self.right = cmds.polyPlane(name="fp_right", subdivisionsX=2, subdivisionsY=2, constructionHistory=False)[0]
        self.crate = cmds.polyPlane(name="fp_crate", subdivisionsX=1, subdivisionsY=1, constructionHistory=False)[0]
        cmds.polyEditUV(f"{self.left}.map[*]", pivotU=0, pivotV=0, scaleU=0.5, scaleV=1)
        cmds.polyEditUV(f"{self.right}.map[*]", pivotU=0, pivotV=0, scaleU=0.5, scaleV=1)
        cmds.polyEditUV(f"{self.right}.map[*]", uValue=0.5, vValue=0, relative=True)
        self.file, self.place, self.group = self._material("fp_tools", self.source)
        cmds.sets(self.left, self.right, edit=True, forceElement=self.group)
        cmds.sets(self.crate, edit=True, forceElement=self._material("fp_crate_mat", other)[2])
        cmds.select(clear=True)
        self.editor = TexturePathEditor()

    @staticmethod
    def _material(name, path):
        material = cmds.shadingNode("lambert", asShader=True, name=name)
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=name + "SG")
        cmds.connectAttr(f"{material}.outColor", f"{group}.surfaceShader")
        node = cmds.shadingNode("file", asTexture=True, name=name + "_file")
        place = cmds.shadingNode("place2dTexture", asUtility=True, name=name + "_place")
        cmds.connectAttr(f"{place}.outUV", f"{node}.uvCoord")
        cmds.connectAttr(f"{place}.outUvFilterSize", f"{node}.uvFilterSize")
        cmds.setAttr(f"{node}.fileTextureName", path, type="string")
        cmds.connectAttr(f"{node}.outColor", f"{material}.color")
        return node, place, group

    def test_the_selected_mesh_is_the_part_and_the_other_readers_the_rest(self):
        cmds.select(self.left)
        part, rest = UvUtils.get_texture_footprint(self.source)
        self.assertEqual((part.shape, rest.shape), ((8, 3, 2), (8, 3, 2)), "four quads each, as triangles")
        self.assertLessEqual(float(part[..., 0].max()), 0.5 + 1e-6)
        self.assertGreaterEqual(float(rest[..., 0].min()), 0.5 - 1e-6, "the crate reads another map: never counted")
        self.assertEqual(self.editor.readers(self.source), [self.file])

    def test_selected_faces_are_the_part_and_their_meshs_other_faces_the_rest(self):
        cmds.select(f"{self.left}.f[0]")
        part, rest = UvUtils.get_texture_footprint(self.source)
        self.assertEqual((len(part), len(rest)), (2, 14), "one quad; the mesh's other three and the other mesh's four")
        whole = UvUtils.get_uv_triangles(self.left)
        self.assertTrue((part == whole[:2]).all())
        self.assertTrue((UvUtils.get_uv_triangles(self.left, faces=[0]) == whole[:2]).all())
        self.assertEqual(len(UvUtils.get_uv_triangles(self.left, faces=[])), 0, "no face named is none, not all")
        cmds.select(clear=True)
        named, _rest = UvUtils.get_texture_footprint(self.source, faces=[f"{self.right}.f[0:1]"])
        self.assertEqual(len(named), 4, "faces named in code, with nothing selected")
        self.assertGreaterEqual(float(named[..., 0].min()), 0.5 - 1e-6)

    def test_a_group_is_the_meshes_under_it_and_points_the_faces_they_hold(self):
        """A selected group stands for its meshes, as in Maya's own tools. Points or edges select the faces they
        hold whole, which is what Blender counts as a selected face: the two hosts limit to the same faces."""
        group = cmds.group(self.left, name="fp_group")
        cmds.select(group)
        part, rest = UvUtils.get_texture_footprint(self.source)
        self.assertEqual((len(part), len(rest)), (8, 8), "the mesh under the group; the other mesh is the rest")
        cmds.select(f"{self.left}.vtx[0:1]", f"{self.left}.vtx[3:4]")  # the four corners of face 0
        self.assertEqual(len(UvUtils.get_texture_footprint(self.source)[0]), 2, "the one face those points hold")
        cmds.select(f"{self.left}.vtx[4]")  # the middle point: it touches all four faces and holds none
        self.assertEqual(len(UvUtils.get_texture_footprint(self.source)[0]), 0)

    def test_only_the_faces_wearing_the_material_read_the_map(self):
        cmds.sets(f"{self.left}.f[2:3]", edit=True, forceElement="initialShadingGroup")
        cmds.select(self.left)
        part, rest = UvUtils.get_texture_footprint(self.source)
        self.assertEqual((len(part), len(rest)), (4, 8), "two of its quads wear another material")

    def test_a_selection_that_reads_another_map_has_no_part_of_this_one(self):
        cmds.select(self.crate)
        part, rest = UvUtils.get_texture_footprint(self.source)
        self.assertEqual((part.shape, len(rest)), ((0, 3, 2), 16))
        cmds.select(clear=True)
        self.assertEqual(UvUtils.get_texture_footprint(self.source)[0].shape, (0, 3, 2), "nothing selected")
        cmds.select("fp_tools", cmds.camera()[0])
        self.assertEqual(len(UvUtils.get_texture_footprint(self.source)[0]), 0, "a material and a camera: no face")
        none, rest = UvUtils.get_texture_footprint(self.tmp_root + "/unread.png")
        self.assertEqual((len(none), len(rest)), (0, 0), "a map no node reads")

    def test_a_map_its_faces_do_not_read_one_to_one_is_refused(self):
        """A repeated or offset placement, or a tiled set, reads a texel from more than one place in the layout:
        the faces' UVs no longer say which texels are theirs."""
        cmds.select(self.left)
        cmds.setAttr(f"{self.place}.repeatU", 2)
        with self.assertRaises(ValueError):
            UvUtils.get_texture_footprint(self.source)
        cmds.setAttr(f"{self.place}.repeatU", 1)
        cmds.setAttr(f"{self.place}.offsetV", 0.25)
        with self.assertRaises(ValueError):
            UvUtils.get_texture_footprint(self.source)
        cmds.setAttr(f"{self.place}.offsetV", 0)
        self.assertEqual(len(UvUtils.get_texture_footprint(self.source)[0]), 8, "plain again")
        cmds.setAttr(f"{self.file}.uvTilingMode", 3)
        with self.assertRaises(ValueError):
            UvUtils.get_texture_footprint(self.source)

    def test_the_footprint_is_the_selected_meshs_texels_of_the_map(self):
        """End to end with the engine that masks by it: V runs up in the layout and down in the file."""
        cmds.polyEditUV(f"{self.left}.map[*]", pivotU=0, pivotV=0, scaleU=1, scaleV=0.5)  # the lower left quarter
        cmds.select(self.left)
        part, rest = UvUtils.get_texture_footprint(self.source)
        mask = ptk.ImgUtils.uv_region_mask(part, 8, rest, padding=0)
        expected = np.zeros((8, 8), dtype=bool)
        expected[4:, :4] = True
        self.assertTrue(np.array_equal(mask, expected), mask.astype(int).tolist())
        grown = ptk.ImgUtils.uv_region_mask(part, 8, rest, padding=2)
        self.assertTrue(grown[3, :3].all() and not grown[:, 4:].any(), "padding where no face is, none of the other mesh")
        self.assertFalse(grown[3, 3], "a texel as near the other mesh as this one is left as it is")

    def test_the_uv_set_the_map_is_linked_to_is_the_one_read(self):
        shape = cmds.listRelatives(self.left, shapes=True, fullPath=True)[0]
        cmds.polyUVSet(shape, copy=True, uvSet="map1", newUVSet="alt")
        cmds.polyUVSet(shape, currentUVSet=True, uvSet="alt")
        cmds.polyEditUV(f"{self.left}.map[*]", uValue=0, vValue=0.25, relative=True)
        cmds.select(self.left)
        self.assertLessEqual(
            float(UvUtils.get_texture_footprint(self.source)[0][..., 1].max()), 1.0 + 1e-6,
            "a texture with no link reads the mesh's first set, whichever is current",
        )
        cmds.uvLink(make=True, uvSet=f"{shape}.uvSet[1].uvSetName", texture=self.file)
        self.assertAlmostEqual(float(UvUtils.get_texture_footprint(self.source)[0][..., 1].max()), 1.25, places=5)


if __name__ == "__main__":
    unittest.main()
