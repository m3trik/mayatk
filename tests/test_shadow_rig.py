# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.rig_utils.shadow_rig module

Tests for ShadowRig: rig build (source/contact/plane/material/texture +
keyable attrs), the expression against the shared projection model
(``pythontk.ShadowProjection`` — the MEL is a transcription of it, so every
placement is checked against the Python reference at several source
positions, a sun included), the physically projected silhouette (the plane
covers exactly the target's projected bounding box; an overhead source
draws the footprint), world-space light reads, the material wiring VP2
renders per pixel, the target/source stamps, re-attaching (for_node /
from_plane), the Utility operations (set_source, unbake, rebuild),
silhouette recalculation, bake-to-keyframes (the transform and the
rotation unroll; the fade is never keyed), the fade against the shared model
(``pythontk.ShadowProjection.fade``), and the export metadata contract
(shadows v3: a horizon map on every plane).

Reference geometry: a 2x2x2 cube at the origin -> contact (0, -1, 0),
objectHeight 2, footprintRadius = hypot(2, 2) / 2 = 1.4142, ground 0.
"""

import functools
import math
import os
import shutil
import stat
import unittest
import unittest.mock

import maya.cmds as cmds
import numpy as np

try:
    from mayatk.rig_utils.shadow_rig import ShadowRig
except ImportError:
    import sys

    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mayatk.rig_utils.shadow_rig import ShadowRig

import pythontk as ptk
from pythontk import HeightFieldMap, ShadowAtlas, ShadowProjection
from pythontk.core_utils.engines.lighting.shadow_images import ShadowImages
from pythontk.core_utils.engines.scene_export.writer_record import WriterRecord
from base_test import MayaTkTestCase

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils.data_nodes import DataNodes

HORIZON_TEXTURE = ShadowAtlas.KINDS["horizon"].texture  # the stamp naming the map


def _drop_fade_node(plane):
    """Turn *plane*'s rig into one built before the fade node (shadows v2):
    its ``opacity`` feeds the silhouette's multiplier itself, and a live
    expression drives it with the preview."""
    fade = ShadowRig._fade_node(plane)
    mult = cmds.listConnections(
        f"{fade}.output", source=False, destination=True, type="multiplyDivide"
    )[0]
    for chan in "XYZ":
        cmds.connectAttr(f"{plane}.opacity", f"{mult}.input2{chan}", force=True)
    expr = f"{plane.split('|')[-1]}_expr"
    text = cmds.expression(expr, query=True, string=True) if cmds.objExists(expr) else None
    cmds.delete(fade)
    if text:
        cmds.expression(
            expr, edit=True, string=text.replace(f"{fade}.input2 =", f"{plane}.opacity =")
        )
    assert ShadowRig._fade_node(plane) is None


def _worn(plane):
    """What *plane* is seen by: its image and its UVs."""
    uvs = cmds.polyEditUV(f"{plane}.map[*]", query=True)
    return ShadowRig.HOST.bound_map(plane), [round(v, 6) for v in uvs]


_project = None  # (the project before, the module's store): setUpModule


def setUpModule():
    """A project of the module's own. A rig writes its maps into the scene's
    texture folder, where a map another module's test left is another scene's
    to it (``ShadowRig._free_path``): it would take a ``_<k>`` name."""
    global _project
    _project = (
        cmds.workspace(query=True, rootDirectory=True),
        ptk.TempArtifacts("mtk_shadow_rig", policy="scoped"),
    )
    folder = _project[1].dir_path()
    ptk.Workspace.create(folder)
    cmds.workspace(folder, openWorkspace=True)


def tearDownModule():
    previous, store = _project
    if previous and os.path.isdir(previous):
        cmds.workspace(previous, openWorkspace=True)
    store.cleanup()


class _ShadowCase(MayaTkTestCase):
    """Removes the files a test writes into the scene's texture folder, so the
    next test's rig never finds one there (another scene's map, to it)."""

    def setUp(self):
        super().setUp()
        maps = ShadowRig.default_texture_dir()
        kept = set(os.listdir(maps)) if os.path.isdir(maps) else set()
        # Registered first, so it runs last: after the test's own cleanups.
        self.addCleanup(self._sweep, maps, kept)

    @staticmethod
    def _sweep(maps, kept):
        if os.path.isdir(maps):
            for name in set(os.listdir(maps)) - kept:
                try:
                    os.remove(os.path.join(maps, name))
                except OSError:
                    pass  # a folder, or held open


class TestShadowRig(_ShadowCase):
    """Tests for the ShadowRig projected-shadow rig."""

    def setUp(self):
        super().setUp()
        # 2x2x2 cube centered at the origin (spans -1..1 on every axis).
        self.cube = cmds.polyCube(name="Box", width=2, height=2, depth=2)[0]
        self._textures = []

    def test_a_new_source_stands_above_what_it_shadows(self):
        """Bug: a source was created at (5, 10, 5) whatever it shadowed: 10 cm off the floor in a centimeter
        scene, under a 1 m cart's top, the first preview fanned its shadow across the room. Fixed: 2026-11-30."""
        cart = cmds.polyCube(name="Cart", width=80, height=100, depth=60)[0]
        cmds.move(22, 50, 74, cart)
        x, y, z = ShadowRig.source_position([cart])
        self.assertGreaterEqual(y, 200.0 - 1e-6, "its top (100) and its size (100) above the floor")
        rise, run = y - 100.0, math.hypot(x - 22.0, z - 74.0)
        self.assertTrue(40.0 <= math.degrees(math.atan2(rise, run)) <= 70.0)
        self.assertEqual(tuple(ShadowRig.source_position([])), ShadowRig.DEFAULT_SOURCE_POSITION, "nothing casts")

    def test_a_source_is_placed_by_what_casts_not_by_the_raw_selection(self):
        """A vertex picks its object, a light in the selection is no caster, and a source made through any path
        stands there; an existing one is never moved (the second review, 2026-11-30)."""
        cart = cmds.polyCube(name="Cart", width=80, height=100, depth=60)[0]
        cmds.move(22, 50, 74, cart)
        light = cmds.spotLight(name="farLight")
        cmds.move(800, 900, 800, cmds.listRelatives(light, parent=True)[0])
        expected = ShadowRig.source_position([cart])
        self.assertEqual(ShadowRig.source_position([cart + ".vtx[0]"]), expected, "a vertex measures its object")
        self.assertEqual(ShadowRig.source_position([cart, "farLight"]), expected, "a light is no caster")
        made = ShadowRig.ensure_source("placedSource", targets=[cart])
        self.assertAlmostEqual(cmds.xform(made, query=True, translation=True, worldSpace=True)[1], expected[1], 3)
        cmds.move(0, 5, 0, made)
        ShadowRig.ensure_source("placedSource", targets=[cart])
        self.assertAlmostEqual(cmds.xform(made, query=True, translation=True, worldSpace=True)[1], 5.0, 3)
        rig = ShadowRig.create([cart], texture_res=32, source_name="createdSource")
        self.assertAlmostEqual(
            cmds.xform(rig.light, query=True, translation=True, worldSpace=True)[1], expected[1], 3,
            "create() places its new source above its targets too",
        )

    def tearDown(self):
        for path in self._textures:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
        super().tearDown()

    def _make(self, **kwargs):
        kwargs.setdefault("light_pos", (5, 10, 5))
        kwargs.setdefault("texture_res", 64)
        rig = ShadowRig.create([self.cube], **kwargs)
        if rig.texture_path:
            self._textures.append(rig.texture_path)
        return rig

    def _sun(self, name="sunShape", rotate=(-45, 0, 0)):
        """A directional light (world -Z is its direction)."""
        shape = cmds.directionalLight(name=name)
        tf = cmds.listRelatives(shape, parent=True, fullPath=True)[0]
        cmds.setAttr(f"{tf}.rotate", *rotate, type="double3")
        return tf

    # ------------------------------------------------------ model reference
    @staticmethod
    def _plane_state(plane):
        state = {
            ch: cmds.getAttr(f"{plane}.{ch}")
            for ch in (
                "translateX",
                "translateY",
                "translateZ",
                "rotateY",
                "scaleX",
                "scaleZ",
            )
        }
        # The fade the material draws (the preview, on its fade node).
        state["opacity"] = ShadowRig.viewport_fade(plane)
        return state

    def assertPlaneMatchesModel(self, plane, places=3):
        """The expression's placement equals the pythontk model's for the
        rig re-attached from the plane (the MEL transcribes the Python)."""
        rig = ShadowRig.from_plane(plane)
        model = rig.current_model()
        (cx, cz), du, dw = model.placement(rig.canvas)
        state = self._plane_state(plane)
        self.assertAlmostEqual(state["translateX"], cx, places=places)
        self.assertAlmostEqual(state["translateZ"], cz, places=places)
        self.assertAlmostEqual(
            state["translateY"],
            rig.ground_height + ShadowRig._ground_lift(ShadowRig.rig_unit(plane)),
            places=places,
        )
        self.assertAlmostEqual(state["scaleZ"], du / rig.plane_size, places=places)
        self.assertAlmostEqual(state["scaleX"], dw / rig.plane_size, places=places)
        ux, uz = model.bearing
        self.assertAlmostEqual(
            state["rotateY"], math.degrees(math.atan2(ux, uz)), places=2
        )
        # The fade: elongation falloff x light-height fade x rise fade.
        contact = rig._contact_point()
        light_y = (
            cmds.xform(rig.light, q=True, ws=True, t=True)[1]
            if not ShadowRig.source_is_directional(rig.light)
            else contact[1] + 1.0  # a sun above the horizon: full
        )
        stretch = max(1.0, model.length / max(1e-4, 2.0 * rig.footprint_radius))
        intensity = cmds.getAttr(f"{plane}.shadowIntensity")
        power = cmds.getAttr(f"{plane}.falloffPower")
        fade_h = cmds.getAttr(f"{plane}.fadeHeight")
        expected = intensity / max(0.001, stretch**power)
        expected *= min(max(light_y - contact[1], 0.0), 1.0)
        expected *= min(
            max(
                1.0 - max(0.0, contact[1] - rig.ground_height) / max(0.001, fade_h), 0.0
            ),
            1.0,
        )
        self.assertAlmostEqual(
            state["opacity"], min(max(expected, 0.0), 1.0), places=places
        )
        return model

    # ------------------------------------------------------------------ build
    def test_build(self):
        """Rig build: nodes, keyable attrs, measured constants, fade channel,
        bearing + canvas stamps, texture."""
        rig = self._make()
        self.assertEqual(rig.mode, "orbit")
        self.assertNodeExists("shadow_source")
        self.assertNodeExists("Box_contact_loc")
        self.assertNodeExists("Box_shadow")
        self.assertNodeExists("Box_shadow_expr")
        self.assertNodeExists("Box_contact_dm")
        self.assertNodeExists("Box_light_dm")
        self.assertNodeExists("Box_shadow_grp")

        plane = rig.shadow_plane
        for attr, val in (
            ("shadowIntensity", 1.0),
            ("falloffPower", 1.2),
            ("maxStretch", ShadowProjection.DEFAULT_MAX_STRETCH),
            ("fadeHeight", 4.0),  # 2 x objectHeight
            ("groundHeight", 0.0),
            ("basePlaneSize", 1.0),
            ("objectHeight", 2.0),
            ("footprintRadius", math.hypot(2, 2) / 2),
        ):
            self.assertAlmostEqual(
                cmds.getAttr(f"{plane}.{attr}"), val, places=3, msg=attr
            )
        self.assertFalse(cmds.attributeQuery("scaleInfluence", node=plane, exists=True))
        # The fade channel is the RenderOpacity preset: keyable, 0..1.
        self.assertTrue(cmds.attributeQuery("opacity", node=plane, exists=True))
        self.assertTrue(cmds.getAttr(f"{plane}.opacity", keyable=True))
        self.assertEqual(
            cmds.attributeQuery("opacity", node=plane, maximum=True), [1.0]
        )
        # The raster bearing (source -> contact, unit 3D) is stamped.
        expected = np.array([0, -1, 0]) - np.array([5, 10, 5])
        expected = expected / np.linalg.norm(expected)
        for attr, val in zip(ShadowRig._BEARING_ATTRS, expected):
            self.assertAlmostEqual(cmds.getAttr(f"{plane}.{attr}"), val, places=3)
        # The canvas the PNG covers, as fractions of the model.
        u0, u1, w0, w1 = (cmds.getAttr(f"{plane}.{a}") for a in ShadowRig._CANVAS_ATTRS)
        self.assertLess(u0, u1)
        self.assertLess(w0, w1)
        self.assertEqual(rig.canvas, (u0, u1, w0, w1))
        self.assertTrue(rig.texture_path and os.path.exists(rig.texture_path))

    def test_maps_land_in_the_scenes_project_not_the_active_one(self):
        """A scene saved in project A while project B is active writes its
        silhouette (and its horizon map) into A's texture folder: the maps
        belong to the scene that samples them. Regression: the rig hard-coded
        ``<active project>/sourceimages``, so mayapy runs littered the user's
        default Maya project. Added: 2026-10-13"""
        import shutil
        import tempfile

        project = os.path.realpath(tempfile.mkdtemp(prefix="shadow_rig_proj_"))
        self.addCleanup(shutil.rmtree, project, True)
        ptk.Workspace.create(project, create_dirs=False)
        os.makedirs(os.path.join(project, "scenes"))
        cmds.file(rename=os.path.join(project, "scenes", "shot.ma"))
        active = os.path.normcase(os.path.normpath(cmds.workspace(q=True, rd=True)))
        self.assertNotEqual(active, os.path.normcase(project))

        rig = self._make(rig_type="horizon", horizon_size=32, horizon_spans=2)
        folder = os.path.normcase(os.path.join(project, "sourceimages"))
        for path in (rig.texture_path, rig.horizon_path):
            self.assertEqual(
                os.path.normcase(os.path.dirname(os.path.normpath(path))), folder
            )

    def test_material_wiring(self):
        """standardSurface with the silhouette in baseColor and
        ``file alpha x plane.opacity x the preview fade`` into opacity (the
        fade on the material's ``<plane>_fade``, never the plane) — the one wiring VP2
        renders per pixel (a Stingray transparent graph draws a solid
        square: measured 2026-09-02)."""
        rig = self._make()
        plane, shader, mult = rig.shadow_plane, rig.shader, rig.opacity_mult
        self.assertEqual(cmds.nodeType(shader), "standardSurface")
        file_node = ShadowRig._plane_texture_node(plane)
        self.assertEqual(cmds.nodeType(file_node), "file")
        self.assertEqual(
            cmds.listConnections(f"{shader}.baseColor", source=True, plugs=True),
            [f"{file_node}.outColor"],
        )
        self.assertEqual(
            cmds.listConnections(f"{mult}.input1X", source=True, plugs=True),
            [f"{file_node}.outAlpha"],
        )
        fade = ShadowRig._fade_node(plane)
        self.assertEqual(cmds.nodeType(fade), "multDoubleLinear")
        for chan in "XYZ":
            self.assertEqual(
                cmds.listConnections(f"{mult}.input2{chan}", source=True, plugs=True),
                [f"{fade}.output"],
            )
        self.assertEqual(
            cmds.listConnections(f"{fade}.input1", source=True, plugs=True),
            [f"{plane}.opacity"],
        )
        self.assertEqual(
            cmds.nodeType(cmds.listConnections(f"{fade}.input2", source=True)[0]),
            "expression",
        )
        self.assertFalse(
            cmds.listConnections(f"{plane}.opacity", source=True, destination=False),
            "the plane's opacity is authored, never the preview's",
        )
        self.assertEqual(
            cmds.listConnections(f"{shader}.opacity", source=True, plugs=True),
            [f"{mult}.output"],
        )
        self.assertFalse(cmds.ls(type="StingrayPBS"))
        # A shadow reflects nothing.
        self.assertEqual(cmds.getAttr(f"{shader}.specular"), 0.0)

    def test_the_retired_stretch_mode_builds_as_orbit(self):
        """``"stretch"`` (the axis-aligned mode) was an alias with a logger
        notice from 2026-09-05 and was retired 2026-09-21: it is now an unknown
        mode, which builds orbit like any other -- the plane's local +Z points
        away from the light -- with no alias table left to consult."""
        self.assertFalse(hasattr(ShadowRig, "_DEPRECATED_MODES"))
        self.assertNotIn("stretch", ShadowRig.MODES)
        rig = self._make(mode="stretch")
        self.assertEqual(rig.mode, "orbit")
        self.assertAlmostEqual(
            cmds.getAttr(f"{rig.shadow_plane}.rotateY"), -135.0, places=1
        )

    def test_retired_stingray_shader_still_builds(self):
        """``shader_type='stingray'`` is kept, for rebuilding old scenes (decided
        2026-09-23): it builds, with the silhouette bound as the colour map
        (the graph's only per-pixel alpha)."""
        rig = self._make(shader_type="stingray")
        self.assertEqual(cmds.nodeType(rig.shader), "StingrayPBS")
        file_node = ShadowRig._plane_texture_node(rig.shadow_plane)
        self.assertEqual(
            cmds.listConnections(
                f"{rig.shader}.TEX_color_map", source=True, plugs=True
            ),
            [f"{file_node}.outColor"],
        )
        self.assertEqual(cmds.getAttr(f"{rig.shader}.use_color_map"), 1.0)

    def test_namespaced_target(self):
        """A namespaced target builds with namespace-free rig node names and
        a legal texture filename (':' is invalid in Windows filenames)."""
        cmds.namespace(add="char")
        cube = cmds.polyCube(name="char:NsBox", width=2, height=2, depth=2)[0]
        rig = ShadowRig.create([cube], light_pos=(5, 10, 5), texture_res=64)
        if rig.texture_path:
            self._textures.append(rig.texture_path)
        self.assertNodeExists("NsBox_shadow")
        self.assertNodeExists("NsBox_shadow_grp")
        self.assertNotIn(":", os.path.basename(rig.texture_path))
        self.assertTrue(os.path.exists(rig.texture_path))

    def test_path_qualified_target(self):
        """Duplicate leaf names force a path-qualified target — '|' must not
        leak into rig node names (illegal in the name flag)."""
        grp = cmds.group(self.cube)
        cmds.polyCube(name="Box", width=2, height=2, depth=2)  # second root "Box"
        rig = ShadowRig.create([f"{grp}|Box"], light_pos=(5, 10, 5), texture_res=64)
        if rig.texture_path:
            self._textures.append(rig.texture_path)
        self.assertTrue(rig.shadow_plane and cmds.objExists(rig.shadow_plane))
        self.assertNotIn("|", os.path.basename(rig.texture_path))
        self.assertPlaneMatchesModel(rig.shadow_plane)

    def test_create_rollback_on_failure(self):
        """A failed create() (mesh-less target) rolls back every node it
        created — no orphan source/locator/plane left behind."""
        empty = cmds.spaceLocator(name="no_mesh_loc")[0]
        before = set(cmds.ls(long=True))
        with self.assertRaises(ValueError):
            ShadowRig.create([empty], texture_res=64)
        self.assertEqual(set(cmds.ls(long=True)), before)

    def test_source_name_conflict(self):
        """An existing non-transform node squatting the source name raises a
        clear ValueError (and rolls back) instead of failing mid-build."""
        cmds.createNode("multiplyDivide", name="taken_src")
        before = set(cmds.ls(long=True))
        with self.assertRaises(ValueError):
            ShadowRig.create([self.cube], source_name="taken_src", texture_res=64)
        self.assertEqual(set(cmds.ls(long=True)), before)

    def test_existing_transform_is_a_source(self):
        """Any transform is a valid source — a light included — and no
        locator is minted for it (the lights-from-geometry path). A light
        SHAPE's name resolves to its transform."""
        light = cmds.pointLight(name="keyLightShape")
        light_tf = cmds.listRelatives(light, parent=True)[0]
        rig = self._make(source_name=light)  # the shape's name
        self.assertEqual(rig.light, cmds.ls(light_tf, long=True)[0])
        self.assertFalse(cmds.ls("shadow_source"))
        # A non-default source joins the naming base: distinct nodes + PNG.
        self.assertNodeExists(f"Box_{light}_shadow")
        self.assertEqual(os.path.basename(rig.texture_path), f"Box_{light}_shadow.png")

    def test_create_for_sources(self):
        """N sources -> N planes on one target, each with its own PNG; the
        default source keeps the plain names."""
        rigs = ShadowRig.create_for_sources(
            [self.cube], ["shadow_source", "fillLight"], texture_res=64
        )
        for rig in rigs:
            self._textures.append(rig.texture_path)
        self.assertEqual(
            [rig.shadow_plane for rig in rigs], ["Box_shadow", "Box_fillLight_shadow"]
        )
        self.assertEqual(len(ShadowRig.find_shadow_planes()), 2)
        self.assertNotEqual(rigs[0].texture_path, rigs[1].texture_path)
        self.assertNodeExists("fillLight")

    # ------------------------------------------------------------- physics
    def test_expression_matches_the_projection_model(self):
        """The expression is the pythontk model: at every source position
        the plane's placement, scale, heading and fade equal the reference
        — including the lowering light growing the reach."""
        rig = self._make()
        plane = rig.shadow_plane
        reach_high = self.assertPlaneMatchesModel(plane).reach
        for pos in ((-4, 6, 2), (3, 3, -6), (0, 12, 0.5), (6, 2.5, 6)):
            cmds.setAttr("shadow_source.translate", *pos, type="double3")
            self.assertPlaneMatchesModel(plane)
        cmds.setAttr("shadow_source.translate", 5, 3, 5, type="double3")
        self.assertGreater(self.assertPlaneMatchesModel(plane).reach, reach_high)

    def test_plane_covers_the_projected_bounding_box(self):
        """The physics: the plane's world rectangle is the target's bounding
        box projected onto the ground through the source (plus the raster
        padding) — no wider, no shorter."""
        rig = self._make(light_pos=(-6, 5, 2))
        plane = rig.shadow_plane
        corners = np.array(
            [[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], dtype=float
        )
        ground, _ = ShadowProjection.project(corners, light=(-6, 5, 2), ground=0.0)
        model = ShadowRig.from_plane(plane).current_model()
        uw = ShadowProjection.to_frame(ground, model)
        # The plane's corners, world -> frame.
        m = np.array(cmds.xform(plane, q=True, ws=True, matrix=True)).reshape(4, 4)
        local = np.array([[x, 0, z, 1] for x in (-0.5, 0.5) for z in (-0.5, 0.5)])
        world = local @ m
        plane_uw = ShadowProjection.to_frame(world[:, [0, 2]], model)
        for axis in (0, 1):
            lo, hi = plane_uw[:, axis].min(), plane_uw[:, axis].max()
            self.assertLessEqual(lo, uw[:, axis].min() + 1e-3)
            self.assertGreaterEqual(hi, uw[:, axis].max() - 1e-3)
            extent = uw[:, axis].max() - uw[:, axis].min()
            self.assertLess((hi - lo) - extent, 0.12 * max(extent, 1.0) + 1e-3)

    def test_overhead_source_draws_the_footprint(self):
        """Straight above there is no bearing: the plane sits centred under
        the target, square, the size of the top face's projection — the
        footprint, not a side view — and the stamp points straight down."""
        rig = self._make(light_pos=(0, 10, 0))
        plane = rig.shadow_plane
        model = self.assertPlaneMatchesModel(plane)
        self.assertTrue(model.overhead)
        self.assertAlmostEqual(cmds.getAttr(f"{plane}.translateX"), 0.0, places=3)
        self.assertAlmostEqual(cmds.getAttr(f"{plane}.translateZ"), 0.0, places=3)
        self.assertAlmostEqual(cmds.getAttr(f"{plane}.rotateY"), 0.0, places=3)
        sx, sz = cmds.getAttr(f"{plane}.scaleX"), cmds.getAttr(f"{plane}.scaleZ")
        self.assertAlmostEqual(sx, sz, places=3)
        # The top face (y = 1) projects at k = 10/9 -> 2.22 wide, + padding.
        self.assertGreater(sx, 2.3)
        self.assertLess(sx, 2.6)
        for attr, val in zip(ShadowRig._BEARING_ATTRS, (0.0, -1.0, 0.0)):
            self.assertAlmostEqual(cmds.getAttr(f"{plane}.{attr}"), val, places=3)
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))

    def test_sun_source_projects_along_its_direction(self):
        """A directional light is a sun: the rays are parallel to its world
        -Z, its position is irrelevant, and the reach is height x cot(elev)."""
        sun = self._sun(rotate=(-45, 0, 0))  # shines down and toward -Z
        rig = self._make(source_name=sun)
        plane = rig.shadow_plane
        self.assertTrue(ShadowRig.source_is_directional(sun))
        self.assertNodeExists(f"Box_{cmds.ls(sun)[0].split('|')[-1]}_light_vp")
        self.assertFalse(cmds.objExists("Box_light_dm"))
        model = self.assertPlaneMatchesModel(plane)
        self.assertAlmostEqual(model.reach, 2.0, places=2)  # 2 x cot 45
        self.assertAlmostEqual(model.bearing[1], -1.0, places=3)
        self.assertAlmostEqual(cmds.getAttr(f"{plane}.rotateY"), 180.0, places=1)
        # Moving the sun changes nothing; rotating it does.
        before = self._plane_state(plane)
        cmds.setAttr(f"{sun}.translate", 8, 3, -2, type="double3")
        after = self._plane_state(plane)
        for ch in ("translateX", "translateZ", "scaleZ", "rotateY"):
            self.assertAlmostEqual(after[ch], before[ch], places=4, msg=ch)
        cmds.setAttr(f"{sun}.rotate", -30, 0, 0, type="double3")
        self.assertGreater(self.assertPlaneMatchesModel(plane).reach, 2.0)

    def test_projected_anchor_and_rise_fade(self):
        """Rising target: the shadow slides away from the light (the anchor
        follows the ray through the contact) and fades with the rise."""
        rig = self._make()
        plane = rig.shadow_plane
        opacity_grounded = ShadowRig.viewport_fade(plane)
        self.assertGreater(opacity_grounded, 0.0)

        cmds.setAttr(f"{self.cube}.translateY", 3)  # contact y = 2
        model = self.assertPlaneMatchesModel(plane)
        self.assertAlmostEqual(model.k_base, 10.0 / 8.0, places=4)
        self.assertAlmostEqual(model.anchor[0], 5 - 5 * 1.25, places=4)
        self.assertLess(ShadowRig.viewport_fade(plane), opacity_grounded * 0.55)

    def _edge_x(self, plane, local_z):
        """World X of the plane's near (``local_z = -0.5``) or far (``+0.5``)
        edge centre — local -Z is the light-side edge (see the file node's V)."""
        m = np.array(cmds.xform(plane, q=True, ws=True, matrix=True)).reshape(4, 4)
        return float((np.array([0.0, 0.0, local_z, 1.0]) @ m)[0])

    def test_shadow_stays_attached_to_the_feet_as_the_source_lowers(self):
        """The reported gap, twice (screenshots): rasterized under a high
        source the drawn feet sat under the box's feet, then slid away as the
        source lowered -- first because the canvas was stamped as fractions
        of the model's LENGTH, then because pinning the canvas's near edge
        in footprint radii let the feet inside it slide with the far edge.
        The anchor keeps its stamped fraction of the canvas at every source
        height, so the drawn feet stay under the box's; the far edge lands
        where the top's far corner projects: at (6, 4, 0) the top (y = 2)
        projects at t = 2, so the far corner x = -1 lands at -1 + (-1 - 6) x
        1 = -8. The part behind the feet stretches with the reach -- the
        cost Follow Source's re-render bounds."""
        cmds.setAttr(f"{self.cube}.translateY", 1)  # resting on the ground
        rig = self._make(light_pos=(6, 20, 0))
        plane = rig.shadow_plane
        u0 = rig.canvas[0]
        feet = -u0 / (1.0 - u0)  # the anchor's fraction of the canvas
        self.assertLess(abs(self._edge_x(plane, -0.5 + feet)), 0.05)
        near_high = self._edge_x(plane, -0.5)
        self.assertLess(abs(near_high - 1.0), 0.2)  # the near face (+X), plus padding
        cmds.setAttr(f"{rig.light}.translate", 6, 4, 0, type="double3")
        self.assertLess(abs(self._edge_x(plane, -0.5 + feet)), 0.05)
        self.assertLess(abs(self._edge_x(plane, 0.5) + 8.0), 0.3)
        # The canvas's back edge, not the feet, moved to keep them.
        self.assertGreater(self._edge_x(plane, -0.5), near_high + 1.0)
        self.assertPlaneMatchesModel(plane)

    def test_light_world_space(self):
        """The expression reads the light's WORLD position — moving a parent
        group of the light must warp the shadow (raw .translate is local)."""
        rig = self._make()
        plane = rig.shadow_plane
        before = cmds.getAttr(f"{plane}.rotateY")
        grp = cmds.group("shadow_source", name="light_grp")
        cmds.setAttr(f"{grp}.translateX", 5)  # light world x: 5 -> 10
        self.assertPlaneMatchesModel(plane)
        self.assertNotAlmostEqual(cmds.getAttr(f"{plane}.rotateY"), before, places=1)

    def test_ground_height_attr_drives_the_plane(self):
        """groundHeight is an attribute the expression reads, so a raised
        floor is a post-create edit: the plane sits on it and the shadow
        projects onto it."""
        rig = self._make()
        plane = rig.shadow_plane
        cmds.setAttr(f"{plane}.groundHeight", 2.0)
        self.assertAlmostEqual(
            cmds.getAttr(f"{plane}.translateY"), 2.0 + ShadowRig._ground_lift("cm"), places=3
        )
        model = self.assertPlaneMatchesModel(plane)
        self.assertAlmostEqual(model.k_base, 8.0 / 11.0, places=4)

    def test_area_light_size_draws_a_penumbra(self):
        """A sized source (an area light, 2x2 local x its scale) is stamped
        and softens the silhouette away from the contact: more partial
        alpha than a point source gives."""
        from PIL import Image

        sharp = self._make()
        sharp_alpha = np.asarray(Image.open(sharp.texture_path))[:, :, 3]
        area = cmds.shadingNode("areaLight", asLight=True)
        cmds.setAttr(f"{area}.translate", 5, 10, 5, type="double3")
        cmds.setAttr(f"{area}.scale", 2, 2, 2, type="double3")
        soft = self._make(source_name=area)
        self.assertAlmostEqual(
            cmds.getAttr(f"{soft.shadow_plane}.sourceSize"), 4.0, places=3
        )
        soft_alpha = np.asarray(Image.open(soft.texture_path))[:, :, 3]

        def partial(a):
            return ((a > 12) & (a < 243)).sum()

        self.assertGreater(partial(soft_alpha), partial(sharp_alpha) * 1.3)

    def test_softness_on_the_source_overrides_its_physical_size(self):
        """Softness lives on the SOURCE: a locator (no physical size) given
        3.0 draws a penumbra like an area light would, every plane it lights
        is reported for a Recalculate, the plane's stamp follows, and a
        directional light takes it in degrees."""
        from PIL import Image

        rig = self._make()
        plane = rig.shadow_plane
        sharp = np.asarray(Image.open(rig.texture_path))[:, :, 3]
        self.assertIsNone(ShadowRig.source_softness("shadow_source"))
        self.assertEqual(ShadowRig.source_size("shadow_source"), 0.0)
        self.assertEqual(ShadowRig.set_source_softness("shadow_source", 3.0), [plane])
        self.assertEqual(ShadowRig.source_softness("shadow_source"), 3.0)
        self.assertEqual(ShadowRig.source_size("shadow_source"), 3.0)
        ShadowRig.refresh_silhouette([plane])
        self.assertAlmostEqual(cmds.getAttr(f"{plane}.sourceSize"), 3.0, places=6)
        soft = np.asarray(Image.open(rig.texture_path))[:, :, 3]

        def partial(a):
            return ((a > 12) & (a < 243)).sum()

        self.assertGreater(partial(soft), partial(sharp) * 1.3)
        self.assertEqual(ShadowRig.plane_record(plane)["source_size"], 0.03)  # m
        # 0 is sharp again, still an override; a stranger is refused
        ShadowRig.set_source_softness("shadow_source", 0.0)
        self.assertEqual(ShadowRig.source_softness("shadow_source"), 0.0)
        with self.assertRaises(ValueError):
            ShadowRig.set_source_softness("no_such_source", 1.0)
        # degrees for a sun
        sun = self._sun()
        rig2 = self._make(source_name=sun)
        ShadowRig.set_source_softness(sun, 2.0)
        self.assertAlmostEqual(ShadowRig.source_size(sun), math.radians(2.0), places=9)
        ShadowRig.refresh_silhouette([rig2.shadow_plane])
        self.assertAlmostEqual(
            ShadowRig.plane_record(rig2.shadow_plane)["source_angle"],
            round(math.radians(2.0), 6),
            places=6,
        )

    def test_follow_source_recalculates_a_moved_source(self):
        """Follow Source: the source's attribute-changed callback queues a
        pass; the pass re-renders only the planes whose source moved past
        the auto thresholds -- a bearing change, or a positional source
        moved in or out along the same bearing (perspective growth)."""
        post = cmds.polyCube(name="Post", width=0.6, height=4, depth=0.6)[0]
        cmds.setAttr(f"{post}.translate", 0.7, 1.0, -0.7, type="double3")
        cmds.parent(post, self.cube)
        # The callback queues the pass through evalDeferred, which mayapy runs
        # at once (no idle loop): count the passes instead of the queue.
        fired = []

        def fire(cls):
            cls._auto_pending = False  # what the real pass does first
            fired.append(1)

        ShadowRig._auto_fire = classmethod(fire)
        ShadowRig.auto_recalculate(True)
        try:
            self.assertTrue(ShadowRig.auto_recalculate_enabled())
            rig = self._make()
            plane = rig.shadow_plane
            self.assertIn(
                cmds.ls("shadow_source", long=True)[0], ShadowRig._auto_watched
            )
            before = open(rig.texture_path, "rb").read()
            self.assertEqual(ShadowRig.recalculate_stale(), [], "nothing moved")
            # a re-arm (a scene opened) replaces the node callbacks, never stacks them
            from mayatk.core_utils.script_job_manager import ScriptJobManager

            mgr = ScriptJobManager.instance()
            ShadowRig._rearm_auto_recalculate()
            ShadowRig._rearm_auto_recalculate()
            node_subs = [
                t
                for t, sub in mgr._om_subs.items()
                if sub.owner == ShadowRig._AUTO_NODES_OWNER
            ]
            self.assertEqual(len(node_subs), len(ShadowRig._auto_watched))
            # the callback fires on a set and queues one pass
            del fired[:]
            cmds.setAttr("shadow_source.translateX", 5.05)
            self.assertEqual(len(fired), 1, "a set queues one pass")
            self.assertEqual(
                ShadowRig.recalculate_stale(), [], "a nudge is under 2 deg"
            )
            # a real move: the pass re-renders and restamps
            cmds.setAttr("shadow_source.translate", -5, 10, -5, type="double3")
            self.assertEqual(ShadowRig.recalculate_stale(), [plane])
            self.assertNotEqual(open(rig.texture_path, "rb").read(), before)
            self.assertFalse(
                ShadowRig.silhouette_is_stale(
                    plane, degrees=ShadowRig.AUTO_RECALCULATE_DEG, distance=0.1
                )
            )
            # same bearing, twice the distance: stale by distance, not bearing
            stamped = cmds.getAttr(f"{plane}.{ShadowRig._DISTANCE_ATTR}")
            self.assertGreater(stamped, 0.0)
            cmds.setAttr("shadow_source.translate", -10, 20, -10, type="double3")
            self.assertFalse(ShadowRig.silhouette_is_stale(plane))
            self.assertTrue(ShadowRig.silhouette_is_stale(plane, distance=0.1))
            self.assertEqual(ShadowRig.recalculate_stale(), [plane])
            restamped = cmds.getAttr(f"{plane}.{ShadowRig._DISTANCE_ATTR}")
            self.assertGreater(restamped, 1.5 * stamped)
            self.assertAlmostEqual(restamped, rig._source_bearing()[1], places=3)
            # a parent's move counts too (the ancestors are watched)
            grp = cmds.group("shadow_source", name="lightRig")
            rig.set_source("shadow_source")
            self.assertIn(cmds.ls(grp, long=True)[0], ShadowRig._auto_watched)
            del fired[:]
            cmds.setAttr(f"{grp}.translateZ", 3.0)
            self.assertEqual(len(fired), 1, "an ancestor's move fires too")
            # the TARGET is watched too: carried to another bearing under
            # the source, or turned, it is another projection
            self.assertIn(cmds.ls(self.cube, long=True)[0], ShadowRig._auto_watched)
            del fired[:]
            cmds.setAttr(f"{self.cube}.translateX", 6.0)
            self.assertEqual(len(fired), 1, "a target's move fires too")
            self.assertEqual(ShadowRig.recalculate_stale(), [plane])
            del fired[:]
            cmds.setAttr(f"{self.cube}.rotateY", 90.0)
            self.assertEqual(len(fired), 1, "a target's turn fires too")
            self.assertTrue(
                ShadowRig.silhouette_is_stale(
                    plane, degrees=ShadowRig.AUTO_RECALCULATE_DEG
                ),
                "a turned target is stale: the bearing is stamped in its frame",
            )
            self.assertEqual(ShadowRig.recalculate_stale(), [plane])
            self.assertFalse(
                ShadowRig.silhouette_is_stale(
                    plane, degrees=ShadowRig.AUTO_RECALCULATE_DEG
                )
            )
        finally:
            ShadowRig._auto_pending = False
            ShadowRig.auto_recalculate(False)
            del ShadowRig._auto_fire  # the shared class's again
        self.assertFalse(ShadowRig.auto_recalculate_enabled())
        self.assertEqual(ShadowRig._auto_watched, set())
        cmds.setAttr("shadow_source.translate", 30, 10, 30, type="double3")
        self.assertEqual(
            ShadowRig.recalculate_stale(), [plane], "the check itself still works"
        )
        del fired[:]
        cmds.setAttr("shadow_source.translateX", 31.0)
        self.assertEqual(fired, [], "off: no callback")

    # ------------------------------------------------------------------ stamps / re-attach
    def test_rig_links_stamped(self):
        """The plane links its targets and source by message — the handles
        Recalculate needs once the Python instance is gone — and a rig
        re-attached from the plane resolves every node it needs."""
        rig = self._make()
        targets, source = ShadowRig._rig_links(rig.shadow_plane)
        self.assertEqual(targets, cmds.ls(self.cube, long=True))
        self.assertEqual(source, cmds.ls("shadow_source", long=True)[0])
        again = ShadowRig.from_plane(rig.shadow_plane)
        self.assertEqual(again.targets, targets)
        self.assertEqual(again.light, source)
        self.assertEqual(again._name_base, "Box")
        self.assertEqual(
            again.contact_locator, cmds.ls("Box_contact_loc", long=True)[0]
        )
        self.assertEqual(again.group, cmds.ls("Box_shadow_grp", long=True)[0])
        self.assertEqual(again.shader, rig.shader)
        self.assertEqual(again.opacity_mult, rig.opacity_mult)
        self.assertEqual(again.texture_path, rig.texture_path)
        self.assertEqual(again.canvas, rig.canvas)
        self.assertAlmostEqual(again.footprint_radius, rig.footprint_radius, places=5)
        # The pre-public ``_from_plane`` spelling was retired 2026-09-21.
        self.assertFalse(hasattr(ShadowRig, "_from_plane"))

    def test_for_node_resolves_from_any_rig_node(self):
        """for_node re-attaches the rig from the plane, its group, a target,
        the source (or its shape), the contact locator or a shading node;
        nothing for an unrelated node."""
        rig = self._make()
        plane = cmds.ls(rig.shadow_plane, long=True)[0]
        for node in (
            rig.shadow_plane,
            "Box_shadow_grp",
            self.cube,
            "shadow_source",
            cmds.listRelatives("shadow_source", shapes=True)[0],
            "Box_contact_loc",
            rig.shader,
        ):
            found = ShadowRig.for_node(node)
            self.assertIsNotNone(found, node)
            self.assertEqual(cmds.ls(found.shadow_plane, long=True)[0], plane, node)
        other = cmds.polyCube(name="Other")[0]
        self.assertIsNone(ShadowRig.for_node(other))
        self.assertEqual(
            len(ShadowRig.planes_for_nodes([self.cube, "shadow_source"])), 1
        )
        self.assertEqual(len(ShadowRig.for_nodes([self.cube, other])), 1)

    def test_refresh_silhouette_follows_the_moved_source(self):
        """Moving the source past the bearing tolerance marks the silhouette
        stale; Recalculate re-rasterizes the same PNG in place and restamps
        the bearing — refitting a live rig's canvas, and drawing into a
        BAKED rig's existing canvas (its keys already place the plane)."""
        # A cube reads the same from every bearing; a post off to one side
        # makes the opposite bearing a different silhouette.
        post = cmds.polyCube(name="Post", width=0.6, height=4, depth=0.6)[0]
        cmds.setAttr(f"{post}.translate", 0.7, 1.0, -0.7, type="double3")
        cmds.parent(post, self.cube)
        rig = self._make()
        plane = rig.shadow_plane
        path = rig.texture_path
        canvas = rig.canvas
        before = open(path, "rb").read()
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))

        cmds.setAttr("shadow_source.translate", -5, 10, -5, type="double3")
        self.assertTrue(ShadowRig.silhouette_is_stale(plane))

        # Live: the canvas is refitted and the plane follows.
        self.assertEqual(ShadowRig.refresh_silhouette([plane]), [plane])
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        refit = tuple(cmds.getAttr(f"{plane}.{a}") for a in ShadowRig._CANVAS_ATTRS)
        self.assertNotEqual(refit, canvas)
        self.assertPlaneMatchesModel(plane)
        self.assertNotEqual(open(path, "rb").read(), before)

        # Baked: the PNG is redrawn, the canvas stamps stay (the keys own the placement).
        cmds.setAttr("shadow_source.translate", 5, 10, 5, type="double3")
        cmds.playbackOptions(min=1, max=2)
        rig.bake(1, 2)  # no expression, no driver nodes any more
        self.assertTrue(ShadowRig.silhouette_is_stale(plane))
        self.assertEqual(ShadowRig.refresh_silhouette([plane]), [plane])
        self.assertEqual(ShadowRig._plane_texture_path(plane), path)
        self.assertEqual(
            tuple(cmds.getAttr(f"{plane}.{a}") for a in ShadowRig._CANVAS_ATTRS), refit
        )
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        bx = cmds.getAttr(f"{plane}.silhouetteBearingX")
        self.assertAlmostEqual(bx, -5 / math.sqrt(25 + 121 + 25), places=3)

    def test_links_that_stand_beside_the_targets_names_are_the_rigs(self):
        """A scene converted from a host that keeps the targets' names under
        ``shadowRigTargets`` holds the links under a name of their own
        (``ptk.ShadowRecord.TARGET_LINKS``): read, followed and stamped there,
        the names left as they are. Added: 2026-12-24"""
        rig = self._make()
        plane, links = rig.shadow_plane, ptk.ShadowRecord.TARGET_LINKS
        cmds.deleteAttr(f"{plane}.{ShadowRig._TARGETS_ATTR}")
        ShadowRig._ensure_string_attr(plane, ShadowRig._TARGETS_ATTR, '["Box"]')
        cmds.addAttr(plane, ln=links, at="message", multi=True, indexMatters=False)
        cmds.connectAttr(f"{self.cube}.message", f"{plane}.{links}", nextAvailable=True)
        cube = cmds.ls(self.cube, long=True)
        self.assertEqual(ShadowRig._rig_links(plane)[0], cube)
        self.assertEqual(ShadowRig.planes_for_nodes([self.cube]), [plane])
        ShadowRig.for_node(self.cube).set_source(self._sun(), size=32)
        self.assertEqual(ShadowRig._rig_links(plane)[0], cube, "linked once")
        self.assertEqual(cmds.getAttr(f"{plane}.{ShadowRig._TARGETS_ATTR}"), '["Box"]')
        # A rig whose names came without the links is given them.
        cmds.deleteAttr(f"{plane}.{links}")
        rig.set_source("shadow_source", size=32)
        self.assertEqual(ShadowRig._rig_links(plane)[0], cube)

    def test_refresh_silhouette_skips_unstamped_rigs(self):
        """A plane built before the stamps has nothing to recompute from."""
        rig = self._make()
        plane = rig.shadow_plane
        cmds.deleteAttr(f"{plane}.{ShadowRig._TARGETS_ATTR}")
        self.assertEqual(ShadowRig.refresh_silhouette([plane]), [])
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        self.assertIsNone(ShadowRig.for_node(plane))

    # ------------------------------------------------------------------ utility
    def test_set_source_relinks_and_reprojects(self):
        """set_source re-points a rig at another source — a sun here — and
        rebuilds the expression and silhouette for it; the new driver node
        joins the teardown manifest."""
        rig = self._make()
        plane = rig.shadow_plane
        sun = self._sun(rotate=(-60, 20, 0))
        rig.set_source(sun, size=64)
        _, source = ShadowRig._rig_links(plane)
        self.assertEqual(source, sun)
        self.assertNodeExists("Box_light_vp")
        self.assertFalse(cmds.objExists("Box_light_dm"))
        self.assertPlaneMatchesModel(plane)
        ShadowRig.delete_rigs([plane])
        self.assertFalse(cmds.objExists("Box_light_vp"))
        self.assertTrue(cmds.objExists(sun))

    def test_unbake_restores_the_expression(self):
        """unbake_planes reverses a bake: keys gone, expression and driver
        nodes back, the plane following the source again."""
        rig = self._make()
        plane = rig.shadow_plane
        cmds.playbackOptions(min=1, max=3)
        rig.bake(1, 3)
        self.assertTrue(ShadowRig.plane_is_baked(plane))
        self.assertEqual(ShadowRig.unbake_planes([plane]), [plane])
        self.assertFalse(ShadowRig.plane_is_baked(plane))
        self.assertTrue(ShadowRig.plane_is_live(plane))
        self.assertNodeExists("Box_shadow_expr")
        self.assertNodeExists("Box_light_dm")
        before = cmds.getAttr(f"{plane}.rotateY")
        cmds.setAttr("shadow_source.translate", -5, 10, 5, type="double3")
        self.assertNotAlmostEqual(cmds.getAttr(f"{plane}.rotateY"), before, places=1)
        self.assertPlaneMatchesModel(plane)
        # A second call finds nothing baked.
        self.assertEqual(ShadowRig.unbake_planes([plane]), [])
        # set_source on a BAKED plane restores the expression itself.
        rig.bake(1, 3)
        rig.set_source("shadow_source", size=64)
        self.assertTrue(ShadowRig.plane_is_live(plane))

    def test_rebuild_keeps_the_name_and_reads_the_new_geometry(self):
        """rebuild tears the rig down and builds it again from its stamps
        against the target's CURRENT geometry, keeping the plane's name and
        its map's: each Rebuild wrote ``Box_shadow_1.png``, ``_2``... beside
        the old map, left on disk (fixed 2026-12-03)."""
        rig = self._make()
        self._textures.append(rig.texture_path)
        cmds.setAttr(f"{self.cube}.scaleY", 2)  # now 4 tall
        new = ShadowRig.rebuild(rig.shadow_plane, texture_res=32)
        self.assertIsNotNone(new)
        self._textures.append(new.texture_path)
        self.assertEqual(
            os.path.normcase(new.texture_path), os.path.normcase(rig.texture_path)
        )
        folder = os.path.dirname(rig.texture_path)
        self.assertEqual(
            sorted(f for f in os.listdir(folder) if f.startswith("Box_shadow")),
            ["Box_shadow.png"],
        )
        self.assertEqual(new.shadow_plane, "Box_shadow")
        self.assertFalse(cmds.objExists("Box_shadow1"))
        self.assertAlmostEqual(cmds.getAttr("Box_shadow.objectHeight"), 4.0, places=3)
        self.assertEqual(
            ShadowRig._rig_links("Box_shadow")[1],
            cmds.ls("shadow_source", long=True)[0],
        )
        self.assertEqual(len(ShadowRig.find_shadow_planes()), 1)
        self.assertEqual(ptk.ImgUtils.get_image_size(new.texture_path), (32, 32))

    # ------------------------------------------------------------------ bake
    def test_bake(self):
        """bake() keys the driven transform channels over the range and
        removes the expression + driver nodes; values survive the bake. The
        fade is not keyed (shadows v3: every reader evaluates it from the
        record): the baked plane's viewport fade holds at its intensity."""
        rig = self._make()
        plane = rig.shadow_plane
        driven_tx = cmds.getAttr(f"{plane}.translateX")
        cmds.setAttr(f"{plane}.shadowIntensity", 0.7)

        cmds.playbackOptions(min=1, max=3)
        baked = rig.bake(1, 3)
        self.assertEqual(baked, [plane])
        self.assertFalse(cmds.objExists("Box_shadow_expr"))
        self.assertFalse(cmds.objExists("Box_contact_dm"))
        self.assertFalse(cmds.objExists("Box_light_dm"))
        self.assertEqual(
            cmds.keyframe(f"{plane}.translateX", q=True, keyframeCount=True), 3
        )
        self.assertEqual(
            cmds.keyframe(f"{plane}.opacity", q=True, keyframeCount=True), 0
        )
        self.assertAlmostEqual(
            cmds.getAttr(f"{plane}.translateX", time=2), driven_tx, places=3
        )
        self.assertAlmostEqual(ShadowRig.viewport_fade(plane), 0.7, places=6)
        # A second bake finds no live expression -> no-op.
        self.assertEqual(ShadowRig.bake_planes([plane]), [])

    def test_bake_unrolls_rotation(self):
        """A light crossing behind the target wraps atan2 at +-180: the baked
        rotateY is euler-unrolled into a continuous curve."""
        rig = self._make(light_pos=(2, 10, 5))
        plane = rig.shadow_plane
        cmds.setKeyframe("shadow_source", attribute="translateX", t=1, v=2)
        cmds.setKeyframe("shadow_source", attribute="translateX", t=3, v=-2)
        cmds.playbackOptions(min=1, max=3)
        rig.bake(1, 3)
        values = cmds.keyframe(f"{plane}.rotateY", q=True, valueChange=True)
        self.assertEqual(len(values), 3)
        jumps = [abs(b - a) for a, b in zip(values, values[1:])]
        self.assertLess(max(jumps), 90.0, values)

    def test_a_baked_plane_takes_no_part_in_render_effects(self):
        """Bug-class: a v2 bake keyed the fade on the plane's ``opacity`` and
        mirrored its zero runs to visibility keys, so every shadow plane rode
        the ``render_effects`` record -- a second statement of a fade the
        record now states once (its terms, ``ShadowProjection.fade``). A
        fade that reaches zero (the target rising past fadeHeight) leaves no
        opacity or visibility key, and the record lists no track for the
        plane. Changed: 2026-11-07."""
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        rig = self._make()
        plane = rig.shadow_plane
        cmds.setKeyframe(self.cube, attribute="translateY", t=1, v=0)
        cmds.setKeyframe(self.cube, attribute="translateY", t=12, v=10)
        cmds.setKeyframe(self.cube, attribute="translateY", t=24, v=0)
        cmds.playbackOptions(min=1, max=24)
        cmds.currentTime(12)
        self.assertEqual(ShadowRig.viewport_fade(plane), 0.0, "the live fade")
        rig.bake(1, 24)
        for channel in ("opacity", "visibility"):
            with self.subTest(channel=channel):
                self.assertEqual(
                    cmds.keyframe(f"{plane}.{channel}", q=True, keyframeCount=True), 0
                )
        self.assertEqual(RenderEffects.effect_curves(), {})

    def test_a_centimetre_rig_exported_in_metres_previews_the_records_fade(self):
        """Bug: the record's lengths are written in the export's unit (the
        working one at the write, which the Scene Exporter switches), while
        the rig's preview ramps the source's rise over ONE RIG UNIT -- so a
        centimetre rig exported in metres stated nothing of its 1 cm ramp and
        every reader ramped over the record's unit, a metre: half its
        preview's fade here, and a hundredth in the ramp. The plane states
        its ramp (``source_ramp``): one rig unit, in the record's. Added:
        2026-11-07."""
        rig = self._make()  # a centimetre rig
        plane = rig.shadow_plane
        cmds.setAttr(f"{plane}.falloffPower", 0.0)  # the ramp alone decides
        C = cmds.xform(rig.contact_locator, q=True, ws=True, t=True)
        cmds.xform(rig.light, ws=True, t=(C[0] + 30.0, C[1] + 0.5, C[2]))
        live = ShadowRig.viewport_fade(plane)
        self.assertAlmostEqual(live, 0.5, places=6, msg="half a centimetre in")
        cmds.currentUnit(linear="m")
        self.addCleanup(cmds.currentUnit, linear="cm")
        rec = ShadowRig.plane_record(plane)
        unit = ShadowRig.unit_scale()
        self.assertEqual(unit, 1.0)
        self.assertAlmostEqual(rec["source_ramp"], 0.01, places=9)
        C = cmds.xform(rig.contact_locator, q=True, ws=True, t=True)
        L = cmds.xform(rig.light, q=True, ws=True, t=True)
        self.assertAlmostEqual(ptk.ShadowRecord.fade(rec, unit, C, L), live, places=6)

    def test_a_failed_rebake_and_a_left_out_plane_are_told_by_each_export(self):
        """Bug: an export that could not re-bake a plane's existing map
        shipped the old one in silence, and a plane left out with no map was
        only logged. Added: 2026-11-07. Bug: only the first export of a session
        said it. Fixed: 2026-12-25"""
        rig = self._make()
        plane = rig.shadow_plane
        self._textures.append(rig.horizon_path)
        ShadowRig.export_record(ptk.ExportContext())  # its map baked
        self.assertTrue(os.path.exists(rig.horizon_path))
        cmds.delete(self.cube)  # no target to re-bake from
        first, second = ptk.ExportContext(), ptk.ExportContext()
        self.assertIsNotNone(ShadowRig.export_record(first))
        ShadowRig.export_record(second)
        told = [n for n in first.notes if "re-baked" in n]
        self.assertEqual(len(told), 1, first.notes)
        self.assertIn("Box_shadow", told[0])
        self.assertEqual([n for n in second.notes if "re-baked" in n], told)
        # Its map gone too: left out, whether or not it still names one. Bug: one
        # that did was said to be left out, and shipped. Fixed: 2026-12-26
        os.remove(rig.horizon_path)
        for named in (True, False):
            with self.subTest(still_names_its_map=named):
                if not named:
                    cmds.setAttr(f"{plane}.{HORIZON_TEXTURE}", "", type="string")
                first, second = ptk.ExportContext(), ptk.ExportContext()
                self.assertIsNone(ShadowRig.export_record(first))
                self.assertIsNone(ShadowRig.export_record(second))
                (left_out,) = [n for n in first.notes if "no horizon map" in n]
                self.assertIn("none could be baked: its targets are gone", left_out)
                self.assertEqual([n for n in second.notes if "no horizon map" in n], [left_out])
                self.assertEqual([n for n in first.notes if "re-baked" in n], [])

    def test_a_plane_left_out_names_why_its_map_was_not_baked(self):
        """Bug: an export dropped the error of a bake that left a plane with
        no map, and the plane it left out was said to have lost its targets,
        whatever had failed. The note carries the bake's own error.
        Fixed: 2026-12-03"""
        from unittest import mock

        rig = self._make()
        plane = rig.shadow_plane
        if rig.horizon_path and os.path.exists(rig.horizon_path):
            os.remove(rig.horizon_path)
        cmds.setAttr(f"{plane}.{HORIZON_TEXTURE}", "", type="string")
        ctx = ptk.ExportContext()
        with mock.patch.object(
            ShadowRig, "_baked_map", side_effect=OSError("the folder is read-only")
        ):
            self.assertIsNone(ShadowRig.export_record(ctx))
        told = [n for n in ctx.notes if "Left out" in n]
        self.assertEqual(len(told), 1, ctx.notes)
        self.assertIn("the folder is read-only", told[0])
        self.assertNotIn("targets are gone", told[0])

    def test_the_live_fade_is_the_shared_models(self):
        """The expression's fade (the viewport preview) equals
        ``ptk.ShadowProjection.fade`` evaluated in metres from the record's
        terms (meters since version 4) at every frame within 1e-6 -- a point
        source and a sun, the source dropping under the contact (the ramp of
        ``source_ramp``, a centimeter) and the target rising (the rise fade).
        Measured 2026-11-07
        against a v2 bake's keys too: 3.4e-8 over 240 keys. Added: 2026-11-07."""
        cmds.setAttr(f"{self.cube}.translateY", 1)
        for kind in ("point", "sun"):
            with self.subTest(source=kind):
                if kind == "point":
                    rig = self._make()
                    for t, p in ((1, (5, 10, 5)), (40, (5, 0.0, 2)), (60, (-3, 6, -2))):
                        for ax, val in zip("XYZ", p):
                            cmds.setKeyframe(
                                rig.light, attribute="translate" + ax, t=t, v=val
                            )
                else:
                    sun = self._sun(name="fadeSunShape")
                    for t, r in ((1, (-45, 20, 0)), (30, (-3, 90, 0)), (40, (5, 120, 0))):
                        for ax, val in zip("XYZ", r):
                            cmds.setKeyframe(sun, attribute="rotate" + ax, t=t, v=val)
                    rig = self._make(source_name=sun)
                for t, v in ((1, 1), (30, 1), (45, 3.5), (60, 1)):
                    cmds.setKeyframe(self.cube, attribute="translateY", t=t, v=v)
                plane = rig.shadow_plane
                cmds.setAttr(f"{plane}.shadowIntensity", 0.8)
                cmds.setAttr(f"{plane}.falloffPower", 1.7)
                cmds.setAttr(f"{plane}.fadeHeight", 3.0)
                rec = ShadowRig.plane_record(plane)
                unit = ShadowRig.unit_scale()
                fades, branches = [], set()
                for t in range(1, 61):
                    cmds.currentTime(t)
                    C = cmds.xform(rig.contact_locator, q=True, ws=True, t=True)
                    terms = dict(
                        max_stretch=rec["max_stretch"],
                        intensity=rec["intensity"],
                        falloff_power=rec["falloff_power"],
                        fade_height=rec["fade_height"],
                        source_ramp=rec["source_ramp"],
                    )
                    args = (
                        [c * unit for c in C],
                        None,
                        rec["ground"],
                        rec["radius"],
                        rec["height"],
                    )
                    if kind == "sun":
                        m = cmds.xform(rig.light, q=True, ws=True, matrix=True)
                        model = ShadowProjection.fade(
                            *args, direction=[-v for v in m[8:11]], **terms
                        )
                    else:
                        L = cmds.xform(rig.light, q=True, ws=True, t=True)
                        model = ShadowProjection.fade(
                            args[0], [c * unit for c in L], *args[2:], **terms
                        )
                        if 0.0 < L[1] - C[1] < 1.0:
                            branches.add("ramp")
                    if C[1] > 0.0:
                        branches.add("rising")
                    live = ShadowRig.viewport_fade(plane)
                    fades.append(abs(live - model))
                self.assertLess(max(fades), 1e-6)
                self.assertIn("rising", branches)
                if kind == "point":
                    self.assertIn("ramp", branches)
                ShadowRig.delete_rigs([plane])

    def test_bake_planes_batch(self):
        """bake_planes(None) bakes every live rig in a single pass."""
        rig1 = self._make()
        cube2 = cmds.polyCube(name="Box2", width=2, height=2, depth=2)[0]
        rig2 = ShadowRig.create([cube2], light_pos=(5, 10, 5), texture_res=64)
        if rig2.texture_path:
            self._textures.append(rig2.texture_path)
        cmds.playbackOptions(min=1, max=3)
        baked = ShadowRig.bake_planes()
        self.assertEqual(sorted(baked), sorted([rig1.shadow_plane, rig2.shadow_plane]))
        for plane in (rig1.shadow_plane, rig2.shadow_plane):
            self.assertEqual(
                cmds.keyframe(f"{plane}.translateX", q=True, keyframeCount=True), 3
            )
            self.assertFalse(
                cmds.listConnections(
                    plane, source=True, destination=False, type="expression"
                )
            )

    # ------------------------------------------------------------------ delete
    def test_delete_rigs(self):
        """delete_rigs tears down the WHOLE rig — plane, group, expression,
        driver nodes, shading network, contact locator — clears the
        metadata channel, and leaves the target + shared source untouched."""
        from mayatk.node_utils.data_nodes import DataNodes

        rig = self._make()
        doomed = (
            "Box_shadow",
            "Box_shadow_grp",
            "Box_shadow_expr",
            "Box_contact_dm",
            "Box_light_dm",
            "Box_contact_loc",
            "Box_shadow_mat",
            "Box_shadow_mat_SG",
            "Box_shadow_tex",
            "Box_shadow_place2d",
            "Box_shadow_opacity_mult",
        )
        written = ShadowRig.WRITTEN.load(DataNodes)
        self.assertEqual(sorted(written), ["box_horizon.png", "box_shadow.png"])
        deleted = ShadowRig.delete_rigs([rig.shadow_plane])
        self.assertEqual(deleted, [rig.shadow_plane])
        # The scene's records outlive the rig whose build wrote the first one.
        self.assertEqual(ShadowRig.WRITTEN.load(DataNodes), written)
        for node in doomed:
            self.assertFalse(cmds.objExists(node), node)
        self.assertTrue(cmds.objExists(self.cube))
        self.assertTrue(cmds.objExists("shadow_source"))
        self.assertIsNone(ptk.SceneRecords.SHADOWS.read_text(DataNodes))

        # A BAKED rig (expression already gone) still tears down fully, and
        # delete_textures removes the silhouette PNG from disk.
        rig2 = self._make()
        cmds.playbackOptions(min=1, max=2)
        rig2.bake(1, 2)
        tex = rig2.texture_path
        self.assertTrue(os.path.exists(tex))
        rig2.delete(delete_textures=True)
        self.assertFalse(cmds.objExists("Box_shadow"))
        self.assertFalse(cmds.objExists("Box_contact_loc"))
        self.assertFalse(os.path.exists(tex))

    def test_referenced_rig_skipped(self):
        """A REFERENCED shadow plane can't have its rig nodes deleted from
        the referencing scene — bake_planes and delete_rigs must skip it
        (with a warning) instead of erroring mid-batch."""
        self._make()
        temp_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "temp_tests"
        )
        os.makedirs(temp_dir, exist_ok=True)
        scene = os.path.join(temp_dir, "shadow_ref_src.ma")
        cmds.file(rename=scene)
        cmds.file(save=True, type="mayaAscii", force=True)
        self.addCleanup(lambda: os.remove(scene) if os.path.exists(scene) else None)
        cmds.file(new=True, force=True)
        cmds.file(scene, reference=True, namespace="ref")

        planes = ShadowRig.find_shadow_planes()
        self.assertEqual(len(planes), 1)
        self.assertEqual(ShadowRig.bake_planes(), [])
        self.assertEqual(ShadowRig.delete_rigs(), [])
        self.assertTrue(cmds.objExists(planes[0]))

    def test_a_referenced_rig_keeps_its_images(self):
        """Bugs: Rebuild on a referenced plane deleted the silhouette of its
        source scene and left a second rig here; Unpack here deleted the
        source's atlases, and packing one local rig wrote both again with its
        tile in them. Fixed: 2026-12-24"""
        marched = dict(rig_type="horizon", horizon_size=16, horizon_spans=2, texture_res=32)
        self._make(**marched)
        ShadowRig.pack_atlas()
        store = ptk.TempArtifacts("mtk_shadow_held", policy="scoped")
        self.addCleanup(store.cleanup)
        scene = store.path(".ma", name="source").replace("\\", "/")
        cmds.file(rename=scene)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        self.addCleanup(lambda: cmds.file(new=True, force=True))
        cmds.file(scene, reference=True, namespace="ref")
        (held,) = ShadowRig.find_shadow_planes()
        folder = os.path.dirname(ShadowRig._plane_texture_path(held))

        def images():
            out = {}
            for name in sorted(os.listdir(folder)):
                with open(os.path.join(folder, name), "rb") as fh:
                    out[name] = fh.read()
            return out

        kept = images()
        self.assertEqual(len(kept), 4, "two maps and two atlases")
        self.assertIsNone(ShadowRig.rebuild(held))
        self.assertEqual(ShadowRig.find_shadow_planes(), [held], "no second rig")
        self.assertEqual(ShadowRig.unpack_atlas(), [])
        self.assertEqual(ShadowRig.own_planes(), [])
        self.assertEqual(images(), kept)

        self.cube = cmds.polyCube(name="Box", width=2, height=4, depth=2)[0]
        local = self._make(**marched).shadow_plane
        packed = ShadowRig.pack_atlas()
        self.assertEqual(
            sorted(map(os.path.basename, packed.values())),
            ["shadow_atlas_1_horizon.png", "shadow_atlas_1_projected.png"],
        )
        self.assertEqual(ShadowRig.unpack_atlas(), [local])
        self.assertEqual({name: images()[name] for name in kept}, kept)

    @staticmethod
    def _images(folder):
        """What every image under *folder* holds, by its path."""
        out = {}
        for where, _dirs, names in os.walk(folder):
            for name in (n for n in names if n.endswith(".png")):
                with open(os.path.join(where, name), "rb") as fh:
                    out[os.path.relpath(os.path.join(where, name), folder)] = fh.read()
        return out

    def _only(self, folder, images):
        """Leave *folder* with *images* alone (:meth:`_images`)."""
        for name in self._images(folder):
            os.remove(os.path.join(folder, name))
        for name, held in images.items():
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(held)

    def _projects(self, *names):
        """A folder for each of *names*, a project of its own."""
        store = ptk.TempArtifacts("mtk_shadow_projects", policy="scoped")
        previous = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.workspace, previous, openWorkspace=True)
        self.addCleanup(cmds.file, new=True, force=True)
        out = [f"{store.dir_path()}/{name}".replace("\\", "/") for name in names]
        for root in out:
            os.makedirs(root)
            ptk.Workspace.create(root)
        return out

    def _saved_rig(self, root, *names):
        """A scene of *root* with a packed rig over a box of each of *names*."""
        cmds.file(new=True, force=True)
        cmds.workspace(root, openWorkspace=True)
        scene = f"{root}/scenes/source.ma"
        os.makedirs(os.path.dirname(scene), exist_ok=True)
        cmds.file(rename=scene)
        for x, name in enumerate(names):
            cube = cmds.polyCube(name=name, width=2, height=2 + x, depth=2)[0]
            cmds.move(6 * x, 1 + x / 2.0, 0, cube)
            ShadowRig.create(
                cube, texture_res=32, rig_type="horizon", horizon_size=16, horizon_spans=2
            )
        ShadowRig.pack_atlas()
        cmds.file(save=True, type="mayaAscii", force=True)
        return scene

    _worn = staticmethod(_worn)

    def test_a_copy_of_a_referenced_plane_keeps_off_the_source_scene(self):
        """A duplicate wears the referenced material. Bugs: packing it put its
        atlas on the referenced plane, a delete with its images removed the
        source's silhouette, and with the reference gone an unpack removed both
        of the source's atlases. Fixed: 2026-12-24"""
        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box")
        before = self._images(first)
        self.assertEqual(len(before), 4)
        acts = {
            "pack": lambda copy: ShadowRig.pack_atlas(),
            "unpack": lambda copy: ShadowRig.unpack_atlas(),
            "pack, unpack": lambda copy: (ShadowRig.pack_atlas(), ShadowRig.unpack_atlas()),
            "recalculate": lambda copy: ShadowRig.refresh_silhouette([copy]),
            "rebuild": lambda copy: ShadowRig.rebuild(copy),
            "detach": lambda copy: ShadowRig.detach_planes([copy]),
            "delete": lambda copy: ShadowRig.delete_rigs([copy], delete_textures=True),
            "pack, delete": lambda copy: (
                ShadowRig.pack_atlas(),
                ShadowRig.delete_rigs([copy], delete_textures=True),
            ),
        }
        for root in (first, second):
            for left in ("referenced", "removed", "imported"):
                if (root, left) == (first, "imported"):
                    continue  # one project, and nothing of a reference left to tell by
                for act, run in acts.items():
                    with self.subTest(act, project=os.path.basename(root), source=left):
                        self._only(second, {})
                        self._only(first, before)
                        cmds.file(new=True, force=True)
                        cmds.workspace(root, openWorkspace=True)
                        cmds.file(rename=f"{root}/scenes/shot.ma")
                        cmds.file(scene, reference=True, namespace="ref")
                        (held,) = ShadowRig.find_shadow_planes()
                        copy = cmds.duplicate(held, name="Copy_shadow")[0]
                        worn = self._worn(held)
                        if left == "removed":
                            cmds.file(scene, removeReference=True)
                        elif left == "imported":
                            cmds.file(scene, importReference=True)
                            cmds.delete(held)
                        run(copy)
                        after = self._images(first)
                        self.assertEqual({k: after.get(k) for k in before}, before)
                        if root == second:
                            self.assertEqual(sorted(after), sorted(before))
                        if left == "referenced":
                            self.assertEqual(self._worn(held), worn)
                            edits = cmds.referenceQuery(scene, editStrings=True) or []
                            self.assertEqual([e for e in edits if "fileTextureName" in e], [])
                        if act.endswith("delete"):
                            self.assertFalse(cmds.objExists(copy))
                            made = set(self._images(root)) - set(before)
                            self.assertEqual(made, set(), "and what was made for it")
                        elif left != "removed":
                            node = ShadowRig._plane_texture_node(copy) or cmds.ls(
                                cmds.listHistory(
                                    cmds.listConnections(cmds.ls(copy, dag=True, s=True), type="shadingEngine")
                                ),
                                type="file",
                            )[0]
                            shown = cmds.getAttr(f"{node}.fileTextureName")
                            self.assertTrue(os.path.isfile(shown), shown)
                            if act not in ("recalculate", "rebuild"):  # it has no targets
                                self.assertFalse(cmds.referenceQuery(node, isNodeReferenced=True))
                        if act == "pack" and left == "referenced":
                            shown = self._worn(copy)
                            cmds.file(save=True, type="mayaAscii", force=True)
                            cmds.file(new=True, force=True)
                            cmds.file(f"{root}/scenes/shot.ma", open=True, force=True)
                            self.assertEqual((self._worn(held), self._worn(copy)), (worn, shown))

    def test_an_instance_of_a_referenced_plane_is_packed_on_a_mesh_of_its_own(self):
        """An instance shares the referenced mesh, so its tile's UVs moved the
        referenced plane's. Fixed: 2026-12-24"""
        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box")
        cmds.file(new=True, force=True)
        cmds.workspace(second, openWorkspace=True)
        cmds.file(scene, reference=True, namespace="ref")
        (held,) = ShadowRig.find_shadow_planes()
        copy = cmds.instance(held, name="Copy_shadow")[0]
        ShadowRig.refresh_export_metadata()
        worn, before = self._worn(held), self._images(first)
        ShadowRig.unpack_atlas()
        self.assertEqual((self._worn(held), self._images(first)), (worn, before))
        shown, uvs = self._worn(copy)
        self.assertEqual((min(uvs), max(uvs)), (0.0, 1.0))
        self.assertTrue(os.path.isfile(shown), shown)
        self.assertEqual(len(cmds.listRelatives(copy, shapes=True)), 1)

    def test_a_duplicate_is_detached_off_the_material_it_shares(self):
        """Bug: Detach deleted the shader a duplicate shares with the plane it
        was made from, which then showed nothing. Fixed: 2026-12-24"""
        rig = self._make()
        copy = cmds.duplicate(rig.shadow_plane, name="Copy_shadow")[0]
        worn = self._worn(rig.shadow_plane)
        ((_plane, path),) = ShadowRig.detach_planes([copy]).items()
        self.addCleanup(ptk.FileUtils.remove_files, [path])
        self.assertEqual(self._worn(rig.shadow_plane), worn)
        self.assertTrue(ShadowRig._plane_shading_groups(rig.shadow_plane))
        ShadowRig.detach_planes([rig.shadow_plane])

    def test_a_packed_scene_saved_into_another_project_keeps_off_the_first(self):
        """Bugs: Pack wrote the first project's atlases again with the new rig
        in them, Unpack and Rebuild deleted its images. Fixed: 2026-12-24"""
        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box", "Tall")
        before = self._images(first)
        for act in ("pack", "unpack", "rebuild", "recalculate", "delete"):
            with self.subTest(act):
                self._only(second, {})
                self._only(first, before)
                cmds.file(scene, open=True, force=True)
                cmds.workspace(second, openWorkspace=True)
                os.makedirs(f"{second}/scenes", exist_ok=True)
                cmds.file(rename=f"{second}/scenes/{act}.ma")
                cmds.file(save=True, type="mayaAscii", force=True)
                cube = cmds.polyCube(name="New", width=2, height=2, depth=2)[0]
                cmds.move(20, 1, 0, cube)
                ShadowRig.create(cube, texture_res=32)
                planes = ShadowRig.find_shadow_planes()
                {
                    "pack": ShadowRig.pack_atlas,
                    "unpack": ShadowRig.unpack_atlas,
                    "rebuild": lambda: [ShadowRig.rebuild(p) for p in planes],
                    "recalculate": ShadowRig.refresh_silhouette,
                    "delete": lambda: ShadowRig.delete_rigs(delete_textures=True),
                }[act]()
                self.assertEqual(self._images(first), before)
                for plane in ShadowRig.find_shadow_planes():
                    for path in (ShadowRig.HOST.bound_map(plane), *ShadowRig._maps(plane)):
                        self.assertTrue(os.path.isfile(path), path)
                        if act != "unpack":
                            self.assertTrue(ShadowImages(ShadowRig).mine(path), path)
        cmds.file(scene, open=True, force=True)
        for plane in ShadowRig.find_shadow_planes():
            self.assertTrue(os.path.isfile(ShadowRig.HOST.bound_map(plane)))

    # ---------------------------------------------- whose images a scene writes
    @staticmethod
    def _save_as(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)

    def _changed(self, step):
        """The target of every rig another shape, and its source elsewhere. A
        horizon map is of the shape less its height: the taller is not another."""
        for plane in ShadowRig.find_shadow_planes():
            targets, source = ShadowRig._rig_links(plane)
            cmds.setAttr(f"{targets[0]}.scaleX", 1 + step / 4.0)
            cmds.move(-6 - 2 * step, 9, 3 + step, source, worldSpace=True)

    def _stranger(self, how, scene, second):
        """Open a scene that reads images *scene* wrote, come to as *how* says."""
        first = os.path.dirname(os.path.dirname(scene))
        root = second if "another project" in how else first
        if how.startswith("saved as") or how == "released, with no record":
            cmds.file(scene, open=True, force=True)
            self._save_as(f"{root}/scenes/{'v2' if how.startswith('saved') else 'released'}.ma")
            if how.startswith("released"):
                DataNodes.write(ptk.Scope.PRIVATE, ShadowRig.WRITTEN.key, None)
                WriterRecord._session.clear()
            return
        cmds.file(new=True, force=True)
        cmds.workspace(root, openWorkspace=True)
        if "unsaved" not in how:
            self._save_as(f"{root}/scenes/shot.ma")
        if how.startswith("imported"):
            cmds.file(scene, i=True, namespace="in")
            return
        cmds.file(scene, reference=True, namespace="ref")
        if "made local" in how:
            cmds.file(scene, importReference=True)

    _STRANGE = (
        "referenced",
        "referenced in another project",
        "referenced, then made local",
        "imported",
        "imported in another project",
        "imported in an unsaved scene",
        "saved as v2",
        "saved as v2 in another project",
        "released, with no record",
    )

    #: What a person does to the rigs of a scene.
    _BUTTONS = {
        "recalculate": lambda: ShadowRig.refresh_silhouette(),
        "export": lambda: ShadowRig.export_record(ptk.ExportContext()),
        "rebuild": lambda: [ShadowRig.rebuild(p) for p in ShadowRig.find_shadow_planes()],
        "pack": lambda: ShadowRig.pack_atlas(),
        "unpack": lambda: ShadowRig.unpack_atlas(),
        "unpack one": lambda: ShadowRig.unpack_atlas(ShadowRig.find_shadow_planes()[:1]),
        "detach": lambda: ShadowRig.detach_planes(),
        "bake maps": lambda: [
            rig.bake_horizon(24)
            for rig in map(ShadowRig.from_plane, ShadowRig.find_shadow_planes())
            if rig  # a plain duplicate has none
        ],
        "delete one": lambda: ShadowRig.delete_rigs(
            ShadowRig.find_shadow_planes()[-1:], delete_textures=True
        ),
        "delete": lambda: ShadowRig.delete_rigs(delete_textures=True),
    }

    @staticmethod
    def _seen(plane):
        """The picture *plane* shows, whatever file and tile hold it, and what its
        horizon map holds; ``None`` where an image is gone."""
        image, uvs = _worn(plane)
        pixels = ShadowRig.HOST.read_png(image)
        horizon = ShadowRig.HOST.read_png(ShadowRig._plane_horizon_path(plane))
        horizon = None if horizon is None else horizon.tobytes()
        if pixels is None:
            return None, horizon
        height, width = pixels.shape[:2]
        u, v = np.array(uvs[::2]) * width, (1 - np.array(uvs[1::2])) * height
        tile = pixels[round(v.min()) : round(v.max()), round(u.min()) : round(u.max())]
        # The texels a packed tile's gutter leaves out are at its border.
        trim = (tile.shape[0] % 32 == 0 and ShadowAtlas.GUTTER) or 0
        tile = tile[trim : tile.shape[0] - trim, trim : tile.shape[1] - trim]
        return tile.tobytes(), horizon

    def _assert_all_shown(self):
        for plane in ShadowRig.find_shadow_planes():
            for path in (ShadowRig.HOST.bound_map(plane), *ShadowRig._reads(plane).values()):
                self.assertTrue(os.path.isfile(path), path)

    def test_a_scene_writes_over_and_deletes_only_images_it_wrote(self):
        """Bug: Recalculate drew over the images of a referenced file, of the
        scene_v1 a scene_v2 was saved from, and of a file imported from, and a
        delete with the images removed them. Fixed: 2026-12-24"""
        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box", "Tall")
        before = self._images(first)
        self.assertEqual(len(before), 6, "four maps and two atlases")
        for how in self._STRANGE:
            for act, run in self._BUTTONS.items():
                with self.subTest(how, act=act):
                    WriterRecord._session.clear()
                    self._only(second, {})
                    self._only(first, before)
                    self._stranger(how, scene, second)
                    root = second if "another project" in how else first
                    self._changed(1)
                    run()
                    after = self._images(first)
                    self.assertEqual({k: after.get(k) for k in before}, before)
                    self._assert_all_shown()
                    if act == "delete" and "referenced" not in (how, how[:10]):
                        self.assertEqual(ShadowRig.find_shadow_planes(), [])
                        self.assertEqual(self._images(second), {})
                    if act == "export":
                        # Drawn for the file alone: each ships the maps of its targets
                        # as they stand, and no project gets one.
                        for step in (1, 2):
                            self._changed(step)
                            planes = ShadowRig.export_record(ptk.ExportContext()).payload["planes"]
                            shipped = [
                                ptk.MaterialFamilies.packed_file(p["horizon"]["texture"]) for p in planes
                            ]
                            fresh = [
                                ShadowRig.from_plane(p)._baked_map(16, 2, False)[0].to_rgba().tobytes()
                                for p in ShadowRig.find_shadow_planes()
                            ]
                            self.assertCountEqual(
                                [ShadowRig.HOST.read_png(path).tobytes() for path in shipped], fresh
                            )
                        self.assertEqual(self._images(first), before)
                        self.assertEqual(self._images(second), {})
                    if act != "recalculate":
                        continue
                    once = self._images(root)
                    self.assertGreater(len(once), len(before) if root == first else 0)
                    self._changed(2)
                    run()
                    again = self._images(root)
                    self.assertEqual(sorted(again), sorted(once), "the same files")
                    self.assertNotEqual(again, once, "drawn again")
                    if "unsaved" not in how:
                        # What was drawn is there, and still its own, once reopened.
                        shown = [self._worn(p) for p in ShadowRig.find_shadow_planes()]
                        cmds.file(save=True, type="mayaAscii", force=True)
                        cmds.file(cmds.file(query=True, sceneName=True), open=True, force=True)
                        planes = ShadowRig.find_shadow_planes()
                        self.assertEqual([self._worn(p) for p in planes], shown)
                        self._changed(3)
                        ShadowRig.refresh_silhouette()
                        self.assertEqual(sorted(self._images(root)), sorted(once))
                    kept = {k: self._images(first).get(k) for k in before}
                    self.assertEqual(kept, before)

    def test_a_scene_goes_on_drawing_over_what_it_wrote(self):
        """Its file renamed or moved with its project, saved for the first time,
        or lost and recovered from its autosave. Added: 2026-12-24"""
        first, _second = self._projects("First", "Second")

        def renamed(scene):
            os.rename(scene, f"{first}/scenes/room.ma")
            cmds.file(f"{first}/scenes/room.ma", open=True, force=True)

        def moved(scene, respell=True):
            shutil.rmtree(f"{first}_moved", ignore_errors=True)
            cmds.file(new=True, force=True)
            cmds.workspace(_second, openWorkspace=True)
            os.rename(first, f"{first}_moved")
            self.addCleanup(shutil.rmtree, f"{first}_moved", True)
            cmds.workspace(f"{first}_moved", openWorkspace=True)
            cmds.file(f"{first}_moved/scenes/source.ma", open=True, force=True)
            for plane in ShadowRig.find_shadow_planes() if respell else ():
                node = ShadowRig._plane_texture_node(plane)
                path = cmds.getAttr(f"{node}.fileTextureName").replace("/First/", "/First_moved/")
                cmds.setAttr(f"{node}.fileTextureName", path, type="string")

        def recovered(scene):
            cmds.file(scene, open=True, force=True)
            autosave = f"{first}/autosave/source.0001.ma"
            os.makedirs(os.path.dirname(autosave), exist_ok=True)
            cmds.file(autosave, exportAll=True, type="mayaAscii", force=True)
            cmds.file(new=True, force=True)
            cmds.file(autosave, open=True, force=True)
            self._save_as(scene)

        def undrawn(scene):
            cmds.file(scene, open=True, force=True)

        for how, arrive in {
            "opened again": undrawn,
            "renamed": renamed,
            "recovered from an autosave": recovered,
            "moved with its project": moved,
            "moved, its paths whole": functools.partial(moved, respell=False),
        }.items():
            with self.subTest(how):
                if not os.path.isdir(first):  # moved away by the case before
                    os.makedirs(first)
                    ptk.Workspace.create(first)
                scene = self._saved_rig(first, "Box", "Tall")
                WriterRecord._session.clear()
                arrive(scene)
                root = f"{first}_moved" if how.startswith("moved") else first
                before = self._images(root)
                self._changed(1)
                self.assertEqual(len(ShadowRig.refresh_silhouette()), 2)
                after = self._images(root)
                self.assertEqual(sorted(after), sorted(before))
                self.assertNotEqual(after, before)

    def test_two_unsaved_scenes_of_one_project_and_the_first_save(self):
        """Neither draws over the other's, and one saved goes on with its own.
        Added: 2026-12-24"""
        (first,) = self._projects("First")
        for number in range(2):
            ptk.PendingFiles._session = ptk.PendingFiles()  # each in a Maya of its own
            cmds.file(new=True, force=True)
            cmds.workspace(first, openWorkspace=True)
            cmds.polyCube(name="Box", width=2, height=4, depth=2)
            before = self._images(first)
            rig = ShadowRig.create("Box", texture_res=32)
            suffix = f"_{number}" if number else ""
            names = {f"Box{suffix}_shadow.png", f"Box{suffix}_horizon.png"}
            self.assertEqual({*map(os.path.basename, self._images(first).keys() - before.keys())}, names)
            self._changed(1)
            ShadowRig.refresh_silhouette()
            made = self._images(first)
            self.assertEqual({*map(os.path.basename, made.keys() - before.keys())}, names)
            self.assertEqual({k: made[k] for k in before}, before)
        self._save_as(f"{first}/scenes/shot.ma")
        WriterRecord._session.clear()
        self._changed(2)
        ShadowRig.refresh_silhouette([rig.shadow_plane])
        self.assertEqual(sorted(self._images(first)), sorted(made))

    def test_an_undo_of_a_redraw_leaves_no_growing_pile(self):
        """The undo takes back the paths and the record, never the files.
        Added: 2026-12-24"""
        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box", "Tall")
        before = self._images(first)
        for how in ("referenced", "saved as v2", "imported in an unsaved scene"):
            with self.subTest(how):
                WriterRecord._session.clear()
                self._only(first, before)
                self._stranger(how, scene, second)
                counts = []
                cmds.undoInfo(state=True)
                worn = [self._worn(p) for p in ShadowRig.find_shadow_planes()]
                for step in range(3):
                    with CoreUtils.undo_chunk("redraw"):
                        self._changed(step)
                        ShadowRig.refresh_silhouette()
                    self._assert_all_shown()
                    cmds.undo()
                    self._assert_all_shown()
                    self.assertEqual([self._worn(p) for p in ShadowRig.find_shadow_planes()], worn)
                    counts.append(sorted(self._images(first)))
                cmds.redo()
                self._assert_all_shown()
                self.assertEqual(counts, counts[:1] * 3)
                after = self._images(first)
                self.assertEqual({k: after[k] for k in before}, before)

    def test_a_rig_in_a_locked_reference_is_left_as_it_is(self):
        """No edit of it would hold. Added: 2026-12-24"""
        first, _second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box")
        cmds.file(new=True, force=True)
        cmds.file(scene, reference=True, namespace="ref", lockReference=True)
        before = self._images(first)
        with self.assertLogs(ShadowRig.logger, "WARNING") as said:
            self.assertEqual(ShadowRig.refresh_silhouette(), [])
        self.assertIn("it is referenced and cannot be changed here", said.output[0])
        self.assertEqual(self._images(first), before)

    def test_an_export_ships_a_right_map_of_a_referenced_rig_and_edits_nothing(self):
        """Its target changed here since its file baked it. Bug: the file held the
        map of the shape it had there. Fixed: 2026-12-24"""
        from mayatk.env_utils.fbx_utils import FbxUtils

        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box")
        before = self._images(first)
        self._stranger("referenced in another project", scene, second)
        self._changed(1)
        (held,) = ShadowRig.find_shadow_planes()
        edits, worn = cmds.referenceQuery(scene, editStrings=True), self._worn(held)
        stamps = {n: cmds.getAttr(f"{held}.{n}") for n in ("horizonTexture", "horizonHash")}
        with FbxUtils.export_prepared(FbxUtils.export_context()) as snapshot:
            (plane,) = snapshot.produced["shadows"].payload["planes"]
        self.assertEqual(self._images(first), before)
        self.assertEqual((cmds.referenceQuery(scene, editStrings=True), self._worn(held)), (edits, worn))
        self.assertEqual({n: cmds.getAttr(f"{held}.{n}") for n in stamps}, stamps)
        name = plane["horizon"]["texture"]
        self.assertNotEqual(name, stamps["horizonTexture"])
        self.assertEqual(self._images(second), {}, "made for the write alone")
        # The map of the target as it stands here.
        local = ShadowRig.from_plane(held)
        fresh, _key = local._baked_map(16, 2, False)
        shown = ShadowRig.HOST.read_png(ptk.MaterialFamilies.packed_file(name))
        self.assertTrue((fresh.to_rgba() == shown).all())

    def test_the_copy_of_a_rig_is_apart_from_the_one_it_was_made_from(self):
        """Bugs: Recalculate, or an export, of a rig duplicated with its inputs
        drew over the images of the original; an unpack of an instance moved the
        original's UVs; to delete the original took the material its copy wears;
        Set Source on the copy raised. Fixed: 2026-12-24"""
        (first,) = self._projects("First")
        original = "|Box_shadow_grp|Box_shadow"
        copies = {
            "duplicate": lambda: cmds.duplicate(original),
            "inputs copied": lambda: (
                cmds.select("Box_shadow_grp", "Box"),
                cmds.duplicate(upstreamNodes=True),
            ),
            "inputs shared": lambda: cmds.duplicate(original, inputConnections=True),
            "instance": lambda: cmds.instance(original),
        }

        def twin():
            planes = cmds.ls(ShadowRig.find_shadow_planes(), long=True)
            return next(p for p in planes if p != original and "|Box" in p)

        acts = {
            **self._BUTTONS,
            "recalculate one": lambda: ShadowRig.refresh_silhouette([twin()]),
            "rebuild one": lambda: ShadowRig.rebuild(twin()),
            "unpack one": lambda: ShadowRig.unpack_atlas([twin()]),
            "delete one": lambda: ShadowRig.delete_rigs([twin()], delete_textures=True),
            "delete the original": lambda: ShadowRig.delete_rigs([original], True),
            "detach the original": lambda: ShadowRig.detach_planes([original]),
            "set source": lambda: [
                rig.set_source("other", (3, 9, 3)) for rig in ShadowRig.for_nodes([twin()])
            ],
            "bake one": lambda: ShadowRig.bake_planes([twin()], 1, 3),
            "set source of the original": lambda: ShadowRig.from_plane(original).set_source(
                "other", (3, 9, 3)
            ),
        }
        scene = {}
        for packed in (True, False):
            scene[packed] = self._saved_rig(first, "Box", "Tall")
            if not packed:
                ShadowRig.unpack_atlas()
            self._save_as(f"{first}/scenes/packed_{packed}.ma")
            scene[packed] = cmds.file(query=True, sceneName=True), self._images(first)
            self._only(first, {})
        for packed, (path, images) in scene.items():
            for how, copied in copies.items():
                for act, run in acts.items():
                    with self.subTest(how, act=act, packed=packed):
                        WriterRecord._session.clear()
                        self._only(first, images)
                        cmds.file(path, open=True, force=True)
                        copied()
                        copy, before = twin(), self._images(first)
                        seen = {p: self._seen(p) for p in (original, copy)}
                        live, follows = map(ShadowRig.plane_is_live, (original, copy))
                        targets, source = ShadowRig._rig_links(copy) if how == "inputs copied" else ((), "")
                        if targets:  # the copy of a target, and of its source, changed
                            cmds.setAttr(f"{targets[0]}.scaleX", 2)
                        run()
                        if "original" not in act and act not in ("delete", "detach"):
                            # Rebuilt, it leaves its group to a copy that is in it.
                            now = original if cmds.objExists(original) else "Box_shadow"
                            self.assertEqual(self._seen(now)[0], seen[original][0])
                            self.assertEqual(ShadowRig.plane_is_live(now), live)
                        if act == "export" or act.endswith(" one"):
                            for name in ("Box_shadow.png", "Box_horizon.png"):
                                name = os.path.join("sourceimages", name)
                                self.assertEqual(self._images(first).get(name), before[name], name)
                        if "original" in act:
                            self.assertEqual(self._seen(copy), seen[copy])
                            self.assertEqual(ShadowRig.plane_is_live(copy), follows)
                        self._assert_all_shown()

    def test_held_rigs_are_left_as_their_files_hold_them(self):
        """Beside a local rig of the same name, two references of one file, and
        one nested in another. Added: 2026-12-24"""
        first, second = self._projects("First", "Second")
        scene = self._saved_rig(first, "Box", "Tall")
        cmds.file(new=True, force=True)
        cmds.workspace(second, openWorkspace=True)
        cmds.file(scene, reference=True, namespace="in")
        nest = f"{second}/scenes/nest.ma"
        self._save_as(nest)
        before = self._images(first)

        def beside():
            cmds.file(scene, reference=True, namespace="ref")
            cube = cmds.polyCube(name="Box", width=2, height=4, depth=2)[0]
            ShadowRig.create(cube, texture_res=32, rig_type="horizon")

        origins = {
            "beside a local one": beside,
            "twice": lambda: [cmds.file(scene, reference=True, namespace=n) for n in ("a", "b")],
            "nested": lambda: cmds.file(nest, reference=True, namespace="ref"),
        }
        for root in (first, second):
            for how, arrive in origins.items():
                for act, run in self._BUTTONS.items():
                    with self.subTest(how, act=act, project=os.path.basename(root)):
                        WriterRecord._session.clear()
                        self._only(first, before)
                        self._only(second, {})
                        cmds.file(new=True, force=True)
                        cmds.workspace(root, openWorkspace=True)
                        self._save_as(f"{root}/scenes/shot.ma")
                        arrive()
                        self._changed(1)
                        held = [p for p in ShadowRig.find_shadow_planes() if ":" in p]
                        run()
                        after = self._images(first)
                        self.assertEqual({k: after.get(k) for k in before}, before)
                        self.assertEqual([p for p in ShadowRig.find_shadow_planes() if ":" in p], held)
                        self._assert_all_shown()

    def test_an_image_a_plain_object_shows_is_kept(self):
        """In a material another file holds, or one of the scene. Bug: it was
        drawn over, and deleted with the rig. Fixed: 2026-12-24"""
        (first,) = self._projects("First")
        scene = self._saved_rig(first, "Box")
        ShadowRig.unpack_atlas()
        cmds.file(save=True, type="mayaAscii", force=True)
        before = self._images(first)
        cmds.file(new=True, force=True)
        node = cmds.shadingNode("file", asTexture=True, name="prop_file")
        cmds.setAttr(f"{node}.fileTextureName", f"{first}/sourceimages/Box_shadow.png", type="string")
        self._save_as(f"{first}/scenes/prop.ma")
        kept = os.path.join("sourceimages", "Box_shadow.png")
        for act, run in self._BUTTONS.items():
            with self.subTest(act):
                WriterRecord._session.clear()
                self._only(first, before)
                cmds.file(scene, open=True, force=True)
                cmds.file(f"{first}/scenes/prop.ma", reference=True, namespace="prop")
                self._changed(1)
                run()
                self.assertEqual(self._images(first).get(kept), before[kept])
                self._assert_all_shown()

    def test_what_an_undo_took_back_is_drawn_again(self):
        """Bugs: after the undo of what wrote an atlas again each plane showed
        another's picture, and Recalculate raised; scaled, recalculated and
        undone, the map on disk was called current and shipped. Fixed: 2026-12-24"""
        (first,) = self._projects("First")
        scene = self._saved_rig(first, "Box", "Tall")
        before = self._images(first)

        def scaled():
            cmds.setAttr("Box.scaleX", 2)
            ShadowRig.refresh_silhouette()

        def joined():
            cube = cmds.polyCube(name="New", width=2, height=5, depth=2)[0]
            ShadowRig.create(cube, texture_res=32, rig_type="horizon")
            ShadowRig.pack_atlas()

        acts = {
            "scaled": scaled,
            "joined": joined,
            "unpack": ShadowRig.unpack_atlas,
            "unpack one": lambda: ShadowRig.unpack_atlas(["Tall_shadow"]),
            "delete one": lambda: ShadowRig.delete_rigs(["Box_shadow"]),
            "detach one": lambda: ShadowRig.detach_planes(["Box_shadow"]),
            "rebuild one": lambda: ShadowRig.rebuild("Box_shadow", texture_res=64),
        }
        for act, run in acts.items():
            with self.subTest(act):
                WriterRecord._session.clear()
                self._only(first, before)
                cmds.file(scene, open=True, force=True)
                planes = ShadowRig.find_shadow_planes()
                seen = {p: self._seen(p) for p in planes}
                cmds.undoInfo(state=True)
                with CoreUtils.undo_chunk(act):
                    run()
                cmds.undo()
                self.assertEqual(ShadowRig.find_shadow_planes(), planes)
                right = [p for p in planes if self._seen(p) == seen[p]]
                stale = set(filter(ShadowRig.silhouette_is_stale, planes))
                self.assertLessEqual(set(planes) - set(right), stale)
                ShadowRig.export_record(ptk.ExportContext())
                self.assertEqual(self._seen("Box_shadow")[1], seen["Box_shadow"][1], "its map")
                self.assertEqual(ShadowRig.refresh_silhouette(), planes)
                self.assertEqual({p: self._seen(p) for p in planes}, seen)
                self.assertFalse(any(map(ShadowRig.silhouette_is_stale, planes)))

    def _unsaved_box(self, root, name="Box"):
        """A new scene of the project *root* with a box, in a folder with no image."""
        cmds.file(new=True, force=True)
        WriterRecord._session.clear()
        self._only(root, {})
        cmds.workspace(root, openWorkspace=True)
        cube = cmds.polyCube(name=name, width=2, height=2, depth=2)[0]
        cmds.move(0, 1, 0, cube)

    _SMALL = {"texture_res": 32, "rig_type": "horizon", "horizon_size": 16, "horizon_spans": 2}

    def _names(self, root):
        return sorted(map(os.path.basename, self._images(root)))

    def test_a_preview_refreshed_and_canceled_leaves_no_image(self):
        """Bug: in an unsaved scene each refresh of the panel's preview drew one more
        set of images, and a cancel left them: what told the scene apart was a node
        the rollback deleted. Fixed: 2026-12-25"""
        from mayatk.core_utils.preview import CleanupContract

        (root,) = self._projects("First")
        pair = ["Box_horizon.png", "Box_shadow.png"]
        for saved in (False, True):
            with self.subTest(saved=saved):
                self._unsaved_box(root)
                if saved:
                    self._save_as(f"{root}/scenes/shot.ma")
                ShadowRig.ensure_source("shadow_source")
                made = set()
                for _pass in range(3):
                    contract = CleanupContract()
                    with contract:
                        rig = ShadowRig.create("Box", source_name="shadow_source", **self._SMALL)
                    made |= {rig.texture_path, rig.horizon_path}
                    self.assertEqual(self._names(root), pair)
                    contract.rollback()
                ShadowRig.delete_orphaned_textures(made)
                self.assertEqual(self._names(root), [])

    def test_a_scene_closed_unsaved_leaves_the_images_it_drew(self):
        """Bug: they were set aside, and a rig pasted into another session showed
        none. Fixed: 2026-12-26"""
        (root,) = self._projects("First")
        self._unsaved_box(root)
        ShadowRig.create("Box", **self._SMALL)
        held = self._names(root)
        self.assertEqual(held, ["Box_horizon.png", "Box_shadow.png"])
        cmds.file(new=True, force=True)
        self.assertEqual(self._names(root), held)

    def test_a_scene_saved_into_another_project_leaves_the_images_there(self):
        """Bug: two scenes drew one picture under one name in two projects, and the
        one saved into the other's took that image for its own. Fixed: 2026-12-25"""
        first, second = self._projects("First", "Second")
        self._unsaved_box(second)
        ShadowRig.create("Box", **self._SMALL)
        self._save_as(f"{second}/scenes/z.ma")
        theirs = self._images(second)
        self._unsaved_box(first)
        ShadowRig.create("Box", **self._SMALL)
        self.assertFalse(set(theirs.values()) & set(self._images(first).values()))
        self._save_as(f"{second}/scenes/a.ma")
        self._changed(1)
        self.assertEqual(len(ShadowRig.refresh_silhouette()), 1)
        now = self._images(second)
        self.assertEqual({name: now[name] for name in theirs}, theirs)
        self.assertEqual(len(now), 4)

    def test_a_silhouette_older_than_its_map_or_drawn_over_is_named(self):
        """Bugs: an export baked the map of a mesh edited in place and shipped it
        beside the old silhouette; an image drawn over by the scene it was imported
        from was called current. Fixed: 2026-12-25"""
        (root,) = self._projects("First")
        self._unsaved_box(root)
        plane = ShadowRig.create("Box", **self._SMALL).shadow_plane
        cmds.move(3, 0, 0, "Box.vtx[0:3]", relative=True)
        for _export in range(2):
            with self.assertLogs(ShadowRig.logger, "WARNING") as said:
                ShadowRig.export_record(ptk.ExportContext())
            self.assertIn("Box_shadow", "".join(said.output))
        ShadowRig.refresh_silhouette()
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        source = f"{root}/scenes/source.ma"
        self._save_as(source)
        cmds.file(new=True, force=True)
        cmds.file(source, i=True)
        self._save_as(f"{root}/scenes/reader.ma")
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        cmds.file(source, open=True, force=True)
        self._changed(2)
        ShadowRig.refresh_silhouette()
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(f"{root}/scenes/reader.ma", open=True, force=True)
        self.assertTrue(ShadowRig.silhouette_is_stale(plane))

    def test_no_order_of_deletes_leaves_a_rigs_shading_nodes(self):
        """Bug: a duplicate that kept the network of the plane it was made from left
        it behind when it was deleted, listed by no plane, and its file node counted
        as a reader of the image from then on. Fixed: 2026-12-25"""
        (root,) = self._projects("First")
        kinds = ("shadingEngine", "standardSurface", "file", "place2dTexture", "multiplyDivide")

        def left():
            return sorted(cmds.ls(type=kinds))

        first, copy = "Box_shadow", "Box_shadow1"
        before = {
            "nothing": lambda: None,
            "recalculate the first": lambda: ShadowRig.refresh_silhouette([first]),
            "recalculate the copy": lambda: ShadowRig.refresh_silhouette([copy]),
            "pack": ShadowRig.pack_atlas,
            "detach the first": lambda: ShadowRig.detach_planes([first]),
        }
        orders = {
            "the first": ([first], [copy]),
            "the copy": ([copy], [first]),
            "both": ([first, copy],),
        }
        for how, act in before.items():
            for order, deletes in orders.items():
                with self.subTest(how, order=order):
                    self._unsaved_box(root)
                    was = left()
                    ShadowRig.create("Box", **self._SMALL)
                    cmds.duplicate(first)
                    act()
                    for planes in deletes:
                        planes = [p for p in planes if p in ShadowRig.find_shadow_planes()]
                        if planes:
                            ShadowRig.delete_rigs(planes, delete_textures=True)
                    if "detach" in how:
                        cmds.delete(first)
                        self.assertFalse(cmds.ls("Box_shadow*_opacity_mult"))
                    else:
                        self.assertEqual(left(), was)
                        self.assertEqual(self._names(root), [])

    def test_what_cannot_be_written_leaves_the_rigs_as_they_are(self):
        """Read-only images, a folder that takes no file, no project. Bugs: a
        Rebuild left the rig half replaced, and one bad file stopped the rest.
        Fixed: 2026-12-24"""
        (first,) = self._projects("First")
        scene = self._saved_rig(first, "Box", "Tall")
        before, folder = self._images(first), f"{first}/sourceimages"

        def read_only(name=""):
            for path in (f"{folder}/{n}" for n in os.listdir(folder) if name in n):
                os.chmod(path, stat.S_IREAD)

        refuses = {
            "file": read_only,
            "folder": lambda: patched(
                ptk.FileUtils, "describe_unwritable", return_value="the folder is not writable"
            ),
            "project": lambda: patched(
                ShadowRig, "default_texture_dir", side_effect=ValueError("no project")
            ),
        }

        def patched(*args, **kwargs):
            patch = unittest.mock.patch.object(*args, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)
            patches.append(patch)

        def whole():
            planes = ShadowRig.find_shadow_planes()
            stamps = [
                (n, cmds.getAttr(f"{p}.{n}"))
                for p in planes
                for n in cmds.listAttr(p, userDefined=True)
                if cmds.attributeQuery(n, node=p, attributeType=True) != "message"
            ]
            return sorted(cmds.ls()), stamps, [_worn(p) for p in planes], self._images(first)

        acts = {
            "rebuild": lambda: [ShadowRig.rebuild("Box_shadow")],
            "recalculate": lambda: ShadowRig.refresh_silhouette(),
            "detach": lambda: ShadowRig.detach_planes(),
        }
        for why, refuse in refuses.items():
            for act, run in acts.items():
                if (why, act) == ("file", "detach"):
                    continue  # which writes a new one
                with self.subTest(why, act=act):
                    WriterRecord._session.clear()
                    self._writable(folder)
                    self._only(first, before)
                    cmds.file(scene, open=True, force=True)
                    self._changed(1)
                    was, patches = whole(), []
                    refuse()
                    with self.assertLogs(ShadowRig.logger, "WARNING") as said:
                        self.assertFalse(any(run()))
                    self.assertEqual(len(said.output), 1 if why != "file" or act == "rebuild" else 2)
                    for patch in patches:
                        patch.stop()
                    self.assertEqual(whole(), was)
        self._writable(folder)
        read_only("Box_shadow")
        with self.assertLogs(ShadowRig.logger, "WARNING"):
            self.assertEqual(ShadowRig.refresh_silhouette(), ["Tall_shadow"])
        self._writable(folder)

    @staticmethod
    def _writable(folder):
        for name in os.listdir(folder):
            os.chmod(f"{folder}/{name}", stat.S_IWRITE | stat.S_IREAD)

    def test_a_rebuild_that_fails_leaves_the_rig_as_it_was(self):
        """Its nodes, its names, its images and its preview. Fixed: 2026-12-24"""
        (first,) = self._projects("First")
        self._saved_rig(first, "Box", "Tall")
        cmds.rename("Box_shadow", "Under_the_table")
        nodes, images = sorted(cmds.ls()), self._images(first)
        seen = self._seen("Under_the_table")
        with unittest.mock.patch.object(ShadowRig, "setup_expression", side_effect=RuntimeError("x")):
            with self.assertRaisesRegex(RuntimeError, "x"):
                ShadowRig.rebuild("Under_the_table")
        self.assertEqual((sorted(cmds.ls()), self._images(first)), (nodes, images))
        self.assertEqual(self._seen("Under_the_table"), seen)
        rebuilt = ShadowRig.rebuild("Under_the_table")
        self.assertEqual(rebuilt.shadow_plane, "Under_the_table", "what an engine finds it by")
        self.assertEqual(self._images(first).keys(), images.keys(), "the saved scene reads those")
        self.assertEqual([n for n in cmds.ls() if "aside_" in n], [])

    def test_a_rebuild_closed_without_a_save_leaves_the_saved_scene_its_images(self):
        """Their names had taken a number, and the names without one were free by then, or the
        plane was renamed since. Bug: the new rig took the names of its own and deleted the
        images the saved scene reads. Fixed: 2026-12-26"""
        (first,) = self._projects("First")
        taken = [f"{first}/sourceimages/Box_{kind}.png" for kind in ("shadow", "horizon")]
        os.makedirs(os.path.dirname(taken[0]), exist_ok=True)
        for path in taken:
            with open(path, "wb") as fh:
                fh.write(b"another scene's")
        scene = self._saved_rig(first, "Box")
        for path in taken:
            os.remove(path)
        images = set(self._images(first))
        ShadowRig.rebuild("Box_shadow")
        self.assertEqual(set(self._images(first)), images)
        cmds.file(scene, open=True, force=True)
        self._assert_all_shown()
        for packed in (True, False):
            with self.subTest(renamed_packed=packed):
                self._only(first, {})
                scene = self._saved_rig(first, "Box", "Tall")
                if not packed:
                    ShadowRig.unpack_atlas()
                cmds.rename("Box_shadow", "Under_the_table")
                cmds.file(save=True, type="mayaAscii", force=True)
                images = set(self._images(first))
                ShadowRig.rebuild("Under_the_table")
                self.assertEqual(set(self._images(first)), images)
                cmds.file(scene, open=True, force=True)
                self._assert_all_shown()

    def test_the_passes_of_a_preview_leave_nothing(self):
        """Each is undone before the next, its files left on disk. Added: 2026-12-24"""
        (first,) = self._projects("First")
        for commit in (False, True):
            with self.subTest(commit=commit):
                self._only(first, {})
                cmds.file(new=True, force=True)
                self._save_as(f"{first}/scenes/shot.ma")
                cmds.polyCube(name="Box", width=2, height=4, depth=2)
                cmds.undoInfo(state=True)
                made = []
                for number in range(3):
                    with CoreUtils.undo_chunk("pass"):
                        cmds.setAttr("Box.scaleX", 1 + number)
                        rig = ShadowRig.create("Box", texture_res=32)
                    made += ShadowRig._maps(rig.shadow_plane)
                    if not (commit and number == 2):
                        cmds.undo()
                ShadowRig.delete_orphaned_textures(dict.fromkeys(made))
                left = {os.path.basename(path) for path in self._images(first)}
                self.assertEqual(left, {"Box_shadow.png", "Box_horizon.png"} if commit else set())

    def test_find_shadow_planes(self):
        """Planes are found by the stamped basePlaneSize attr, including via
        a selected ancestor (the *_shadow_grp); a target alone is not a
        plane (planes_for_nodes follows the links instead)."""
        rig = self._make()
        self.assertIn(rig.shadow_plane, ShadowRig.find_shadow_planes())
        self.assertIn(
            rig.shadow_plane, ShadowRig.find_shadow_planes(["Box_shadow_grp"])
        )
        self.assertEqual(ShadowRig.find_shadow_planes([self.cube]), [])
        self.assertEqual(ShadowRig.planes_for_nodes([self.cube]), [rig.shadow_plane])

    def test_a_scoped_export_names_only_the_export_sets_planes(self):
        """The record is export-scoped: a plane outside the export set would
        ship its silhouette with nothing to bind it to. An empty scope ships
        none (``find_shadow_planes`` would read it as the whole scene).
        Added: 2026-10-09"""
        rig = self._make()
        scoped = ShadowRig.export_record(ptk.ExportContext(scope=("Box_shadow_grp",)))
        self.assertEqual([p["name"] for p in scoped.payload["planes"]], ["Box_shadow"])
        self.assertIsNone(
            ShadowRig.export_record(ptk.ExportContext(scope=(self.cube,)))
        )
        self.assertIsNone(ShadowRig.export_record(ptk.ExportContext(scope=())))
        whole = ShadowRig.export_record(ptk.ExportContext())
        self.assertIn(
            rig.shadow_plane.split("|")[-1],
            [p["name"] for p in whole.payload["planes"]],
        )

    def test_the_export_unit_switch_moves_no_plane(self):
        """The Scene Exporter switches to metres before it bakes and writes:
        the plane's expression keeps the units it was made in, so the plane
        lies where it did -- and the rig's unit is the one it was built in.
        Added: 2026-10-17"""
        rig = self._make()
        before = cmds.xform(rig.shadow_plane, query=True, worldSpace=True, matrix=True)
        cmds.currentUnit(linear="m")
        self.addCleanup(cmds.currentUnit, linear="cm")
        cmds.dgdirty(allPlugs=True)
        after = cmds.xform(rig.shadow_plane, query=True, worldSpace=True, matrix=True)
        for got, want in zip(after, before):
            self.assertAlmostEqual(got, want, places=6)
        self.assertEqual(ShadowRig.rig_unit(rig.shadow_plane), "cm")

    def test_an_older_rig_unit_is_read_off_its_expression(self):
        """A rig built before its unit was stamped: one made in metres reads
        its world inputs through a ``unitConversion``, one made in
        centimetres through none. Added: 2026-10-17"""
        for unit in ("m", "cm"):
            cmds.file(new=True, force=True)
            cmds.currentUnit(linear=unit)
            self.addCleanup(cmds.currentUnit, linear="cm")
            cube = cmds.polyCube(name="Box", width=2, height=2, depth=2)[0]
            rig = ShadowRig.create([cube], light_pos=(5, 10, 5), texture_res=16)
            if rig.texture_path:
                self._textures.append(rig.texture_path)
            cmds.deleteAttr(f"{rig.shadow_plane}.{ShadowRig._UNIT_ATTR}")
            cmds.currentUnit(linear="cm" if unit == "m" else "m")
            self.assertEqual(ShadowRig.rig_unit(rig.shadow_plane), unit)

    def test_the_record_states_meters_whatever_unit_the_rig_or_the_export_works_in(self):
        """Shadows version 4: every length in meters, no ``unit_scale``; a
        rig's stamps (in the unit it was built in) are turned into meters, and
        the export's working unit changes nothing. Changed: 2026-12-05 (the
        record's lengths were in the working unit, beside its unit_scale)"""
        cm_rig = self._make()  # the 2 cm box
        cmds.currentUnit(linear="m")
        self.addCleanup(cmds.currentUnit, linear="cm")
        box = cmds.polyCube(name="MeterBox", width=2, height=2, depth=2)[0]
        m_rig = ShadowRig.create([box], light_pos=(5, 10, 5), texture_res=32)
        self._textures.append(m_rig.texture_path)
        for unit in ("m", "cm"):
            cmds.currentUnit(linear=unit)
            record = ShadowRig.export_record(ptk.ExportContext())
            self.assertEqual(record.payload["version"], ptk.SceneRecords.SHADOWS.version)
            self.assertNotIn("unit_scale", record.payload)
            planes = {p["name"]: p for p in record.payload["planes"]}
            for plane, size in ((cm_rig.shadow_plane, 0.02), (m_rig.shadow_plane, 2.0)):
                with self.subTest(unit=unit, rig=plane):
                    rec = planes[plane.split("|")[-1]]
                    self.assertAlmostEqual(rec["height"], size, places=6)
                    self.assertAlmostEqual(rec["radius"], math.hypot(size, size) / 2, places=6)
                    self.assertEqual(rec["source_ramp"], ptk.ShadowRecord.SOURCE_RAMP)
            self.assertEqual(ptk.ShadowRecord.validate(record.payload).errors, [])

    def test_a_meter_rig_lifts_and_ramps_by_the_records_lengths(self):
        """The quad sits ``GROUND_LIFT`` (0.1 mm) over its ground, and the
        preview ramps the source in over ``SOURCE_RAMP`` (1 cm), as every
        reader does, in a rig of any unit. Bug: a meter rig lifted its quad
        1 cm and ramped over 1 m, where the readers lift 0.1 mm and ramp over
        1 cm. Fixed: 2026-12-05"""
        cmds.currentUnit(linear="m")
        self.addCleanup(cmds.currentUnit, linear="cm")
        rig = self._make()
        plane = rig.shadow_plane
        self.assertAlmostEqual(
            cmds.getAttr(f"{plane}.translateY"),
            rig.ground_height + ptk.ShadowRecord.GROUND_LIFT,
            places=9,
        )
        cmds.setAttr(f"{plane}.falloffPower", 0.0)  # the ramp alone decides
        C = cmds.xform(rig.contact_locator, q=True, ws=True, t=True)
        cmds.xform(rig.light, ws=True, t=(C[0] + 0.3, C[1] + 0.005, C[2]))
        self.assertAlmostEqual(ShadowRig.viewport_fade(plane), 0.5, places=6)
        L = cmds.xform(rig.light, q=True, ws=True, t=True)
        rec = ShadowRig.plane_record(plane)
        self.assertAlmostEqual(ptk.ShadowRecord.fade(rec, 1.0, C, L), 0.5, places=6)

    def test_a_z_up_scene_is_refused_naming_its_up_axis(self):
        """The rig reads height along Y, and its record states +Y up: in a
        Z-up scene it built its plane standing on end, and the readers placed
        it meters off the quad the scene drew. It is refused, naming the up
        axis, and builds nothing. Fixed: 2026-12-05 (BACKLOG: Maya's Shadow
        Rig in a Z-up scene builds its plane along Y and says nothing)"""
        cmds.upAxis(axis="z", rotateView=False)
        self.addCleanup(cmds.upAxis, axis="y", rotateView=False)
        before = set(cmds.ls(long=True))
        with self.assertRaises(ValueError) as caught:
            ShadowRig.create([self.cube], light_pos=(5, 5, 10), texture_res=16)
        self.assertIn("Z up", str(caught.exception))
        self.assertEqual(set(cmds.ls(long=True)) - before, set())

    # ------------------------------------------------------------------ export metadata
    def test_export_metadata(self):
        """create()/bake() publish the shadows channel on the
        data_export carrier (the Scene Exporter hand-off contract); a
        plane-less refresh clears it."""
        from mayatk.node_utils.data_nodes import DataNodes

        rig = self._make()
        payload = ptk.SceneRecords.SHADOWS.load(DataNodes)
        self.assertEqual(payload["version"], ShadowRig.METADATA_VERSION)
        self.assertNotIn("unit_scale", payload)  # v4: meters
        recs = {r["name"]: r for r in payload["planes"]}
        self.assertIn("Box_shadow", recs)
        rec = recs["Box_shadow"]
        self.assertEqual(rec["silhouette"]["texture"], "Box_shadow.png")
        self.assertAlmostEqual(rec["intensity"], 1.0, places=3)
        # v3: the engine's runtime inputs ride the record (the contract in
        # pythontk/docs/reference/formats/shadow_planes.md); a projected rig's type is its
        # silhouette's draw, and it carries a horizon map like any rig.
        self.assertNotIn("type", rec)
        self.assertTrue(rec["silhouette"]["draw"])
        self.assertEqual(rec["horizon"]["texture"], "Box_horizon.png")
        self._textures.append(rig.horizon_path)
        self.assertAlmostEqual(rec["falloff_power"], 1.2, places=6)
        self.assertAlmostEqual(rec["fade_height"], 0.04, places=5)  # 2 x height, m
        self.assertEqual(rec["source"], ShadowRig.DEFAULT_SOURCE_NAME)
        self.assertEqual(rec["source_type"], "point")
        self.assertTrue(rec["follow_source"])
        self.assertEqual(rec["contact"], "Box_contact_loc")
        self.assertAlmostEqual(rec["radius"], math.hypot(0.02, 0.02) / 2, places=5)
        self.assertAlmostEqual(rec["height"], 0.02, places=5)
        self.assertAlmostEqual(rec["max_stretch"], 6.0, places=3)
        self.assertEqual(len(rec["canvas"]), 4)
        self.assertNotIn("canvas", rec["silhouette"])
        self.assertEqual(rec["source_ramp"], ptk.ShadowRecord.SOURCE_RAMP)  # one cm, in m
        self.assertNotIn("atlas", rec["silhouette"])
        self.assertEqual(ptk.ShadowRecord.validate(payload).errors, [])
        # Classmethod texture resolution (feeds the record) works off the plane.
        tex = ShadowRig._plane_texture_path(rig.shadow_plane)
        self.assertTrue(tex and os.path.basename(tex) == "Box_shadow.png")

        # Bake re-refreshes the channel (still one record, expression gone).
        cmds.playbackOptions(min=1, max=3)
        rig.bake(1, 3)
        payload = ptk.SceneRecords.SHADOWS.load(DataNodes)
        self.assertEqual(len(payload["planes"]), 1)

        # Removing the rig clears the channel on the next refresh (an export
        # pipeline's publish does this through FbxUtils.PRODUCERS).
        cmds.delete("Box_shadow_grp")
        ShadowRig.refresh_export_metadata()
        self.assertIsNone(ptk.SceneRecords.SHADOWS.read_text(DataNodes))

    def test_an_export_bakes_the_map_a_plane_lacks(self):
        """Every plane carries its horizon map (shadows v3): a rig with none
        -- built before every rig baked one -- has it baked by the record's
        producer, and an export re-bakes a map whose target changed; a plane
        that cannot be baked (its target gone) is left out, with a warning,
        rather than published without its map. Added: 2026-11-07."""
        rig = self._make()
        plane = rig.shadow_plane
        self._textures.append(rig.horizon_path)
        os.remove(rig.horizon_path)
        cmds.setAttr(f"{plane}.{HORIZON_TEXTURE}", "", type="string")
        self.assertNotIn("horizon", ShadowRig.plane_record(plane))
        record = ShadowRig.export_record(ptk.ExportContext())
        (rec,) = record.payload["planes"]
        self.assertEqual(rec["horizon"]["texture"], "Box_horizon.png")
        self.assertTrue(os.path.exists(rig.horizon_path))
        # The geometry changed: an export re-bakes, an authoring publish does not.
        stamp = cmds.getAttr(f"{plane}.{ptk.ShadowRecord.HORIZON_KEY}")
        cmds.polyExtrudeFacet(f"{self.cube}.f[1]", localTranslateZ=1.0)
        ShadowRig.export_record(ptk.ExportContext(mode=ptk.ExportContext.AUTHORING))
        self.assertEqual(cmds.getAttr(f"{plane}.{ptk.ShadowRecord.HORIZON_KEY}"), stamp)
        ShadowRig.export_record(ptk.ExportContext())
        self.assertNotEqual(cmds.getAttr(f"{plane}.{ptk.ShadowRecord.HORIZON_KEY}"), stamp)
        # No target, no map: left out.
        os.remove(rig.horizon_path)
        cmds.setAttr(f"{plane}.{HORIZON_TEXTURE}", "", type="string")
        cmds.delete(self.cube)
        ctx = ptk.ExportContext()
        self.assertIsNone(ShadowRig.export_record(ctx))
        self.assertTrue(any("no horizon map" in note for note in ctx.notes), ctx.notes)

    # ------------------------------------------------------------------ horizon rig
    def _record(self, plane):
        from mayatk.node_utils.data_nodes import DataNodes

        payload = ptk.SceneRecords.SHADOWS.load(DataNodes)
        return {r["name"]: r for r in payload["planes"]}[plane]

    def test_horizon_rig_bakes_a_map_and_records_it(self):
        """rig_type="horizon" adds the horizon PNG beside the silhouette, the
        type stamp and the record's horizon block (the height-field map's
        size, spans, levels, footprint bounds and height scale, the frame, an
        identity rect); the plane, expression and silhouette are the
        projected rig's."""
        rig = self._make(rig_type="horizon", horizon_size=32, horizon_spans=2)
        self._textures.append(rig.horizon_path)
        self.assertEqual(rig.rig_type, "horizon")
        self.assertTrue(rig.horizon_path.endswith("Box_horizon.png"))
        self.assertTrue(os.path.exists(rig.horizon_path))
        self.assertEqual(ShadowRig.plane_type(rig.shadow_plane), "horizon")
        self.assertPlaneMatchesModel(rig.shadow_plane)
        rec = self._record("Box_shadow")
        self.assertNotIn("type", rec)
        self.assertEqual(rec["silhouette"]["texture"], "Box_shadow.png")
        self.assertFalse(rec["silhouette"]["draw"], "the march's fallback")
        hz = rec["horizon"]
        self.assertEqual(hz["texture"], "Box_horizon.png")
        # Nothing a reader derives: mapping and encoding are the record
        # version's, the pyramid's levels log2(size) (2026-10-20).
        self.assertFalse({"mapping", "encoding", "levels"} & set(hz), hz)
        self.assertEqual((hz["size"], hz["spans"]), (32, 2))
        a0, a1, b0, b1 = hz["bounds"]
        # The 2 x 2 x 2 cm cube's footprint, padded, in the contact's frame,
        # in meters (shadows v4).
        self.assertLess(a0, -0.01)
        self.assertGreater(a1, 0.01)
        self.assertLess(b0, -0.01)
        self.assertGreater(b1, 0.01)
        # The 2 cm cube straddles the world ground: 1 cm of it stands above.
        self.assertAlmostEqual(hz["height_scale"], 0.01, delta=0.0001)
        self.assertEqual((hz["frame_a"], hz["frame_b"]), ([1, 0, 0], [0, 0, 1]))
        self.assertEqual(hz["rect"], [1.0, 1.0, 0.0, 0.0])
        # The PNG holds the K + 2 tiles, S texels square, side by side.
        from PIL import Image

        with Image.open(rig.horizon_path) as im:
            self.assertEqual(im.size, (4 * 32, 32))
        # The map decodes back to the cube: its centre column is one solid
        # span from the ground to the top.
        hmap = HeightFieldMap.from_rgba(
            np.asarray(Image.open(rig.horizon_path).convert("RGBA")),
            size=hz["size"],
            spans=hz["spans"],
            bounds=hz["bounds"],
            ground=0.0,
            up=1,
            height_scale=hz["height_scale"],
        )
        self.assertAlmostEqual(float(hmap.lo[0, 16, 16]), 0.0, places=3)
        self.assertAlmostEqual(float(hmap.hi[0, 16, 16]), 0.01, delta=0.0001)
        self.assertTrue(np.isnan(hmap.hi[1, 16, 16]))
        # from_plane restores the type and the map path.
        again = ShadowRig.from_plane(rig.shadow_plane)
        self.assertEqual(
            (again.rig_type, again.horizon_path), ("horizon", rig.horizon_path)
        )

    def test_recalculate_rebakes_the_map_only_when_the_geometry_changed(self):
        rig = self._make(rig_type="horizon", horizon_size=32, horizon_spans=2)
        self._textures.append(rig.horizon_path)
        before = os.path.getmtime(rig.horizon_path)
        ShadowRig.refresh_silhouette([rig.shadow_plane])
        self.assertEqual(os.path.getmtime(rig.horizon_path), before)
        cmds.setAttr(f"{self.cube}.scaleY", 2.0)
        ShadowRig.refresh_silhouette([rig.shadow_plane])
        self.assertGreater(os.path.getmtime(rig.horizon_path), before)
        rec = self._record("Box_shadow")
        self.assertAlmostEqual(rec["horizon"]["height_scale"], 0.02, delta=0.0002)
        # maxStretch is the plane's placement cap, not a scale the map is
        # encoded against: retuning it leaves the map alone.
        after = os.path.getmtime(rig.horizon_path)
        cmds.setAttr(f"{rig.shadow_plane}.maxStretch", 3.0)
        ShadowRig.refresh_silhouette([rig.shadow_plane])
        self.assertEqual(os.path.getmtime(rig.horizon_path), after)
        self.assertAlmostEqual(self._record("Box_shadow")["max_stretch"], 3.0, places=6)

    def test_the_map_is_rebaked_when_what_it_is_baked_from_changes(self):
        """Bug: the map's stamped key was the target's world geometry, while
        the bake reads the target in the contact's frame and from the ground.
        A moved ground never re-baked the map (Recalculate and an export kept
        one measured from the old floor), and a prop carried whole with its
        contact re-baked an identical one. Added: 2026-12-03"""
        rig = self._make(rig_type="horizon", horizon_size=32, horizon_spans=2)
        self._textures.append(rig.horizon_path)
        baked = os.path.getmtime(rig.horizon_path)
        cmds.setAttr(f"{self.cube}.translate", 3.0, 0.0, -2.0, type="double3")
        ShadowRig.refresh_silhouette([rig.shadow_plane])
        carried = os.path.getmtime(rig.horizon_path)
        ShadowRig.set_ground_height([rig.shadow_plane], -1.0)
        ShadowRig.refresh_silhouette([rig.shadow_plane])
        self.assertGreater(
            os.path.getmtime(rig.horizon_path), carried, "the ground moved"
        )
        self.assertEqual(carried, baked, "carried whole with its contact")

    def test_rebuild_keeps_the_horizon_type(self):
        rig = self._make(rig_type="horizon", horizon_size=32, horizon_spans=2)
        self._textures.append(rig.horizon_path)
        rebuilt = ShadowRig.rebuild(rig.shadow_plane)
        self.assertEqual(rebuilt.rig_type, "horizon")
        self.assertEqual(self._record("Box_shadow")["horizon"]["size"], 32)

    # ------------------------------------------------------------------ per object + atlas
    def test_per_object_builds_one_rig_per_target(self):
        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other], [ShadowRig.DEFAULT_SOURCE_NAME], texture_res=32
        )
        self._textures.extend(r.texture_path for r in rigs)
        self.assertEqual(
            [r.shadow_plane.split("|")[-1] for r in rigs],
            ["Box_shadow", "Crate_shadow"],
        )
        self.assertEqual(
            sorted(self._record(n)["contact"] for n in ("Box_shadow", "Crate_shadow")),
            ["Box_contact_loc", "Crate_contact_loc"],
        )

    # ------------------------------------------------------------------ combined rigs
    def _combined(self, targets, **kwargs):
        kwargs.setdefault("light_pos", (5, 10, 5))
        kwargs.setdefault("texture_res", 32)
        rig = ShadowRig.create(targets, **kwargs)
        self._textures.extend(p for p in (rig.texture_path, rig.horizon_path) if p)
        return rig

    def test_a_combined_rigs_contact_hangs_where_every_target_moves_with_it(self):
        """The contact -- the map's frame, the plane's anchor -- rides what
        moves the WHOLE set: the targets' common parent (a group, or the
        target the others hang under), else the rig's own group at the world
        origin. It hung under the first target, so the set's frame followed
        one member. Added: 2026-10-10"""
        crate = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{crate}.translateX", 3.0)
        grp = cmds.group(self.cube, crate, name="Set")
        cube, crate = f"{grp}|{self.cube}", f"{grp}|{crate}"
        rig = self._combined([cube, crate])
        parent = cmds.listRelatives(rig.contact_locator, parent=True, fullPath=True)
        self.assertEqual(parent, cmds.ls(grp, long=True))
        before = rig._contact_point()
        cmds.setAttr(f"{grp}.translateZ", 2.0)
        self.assertAlmostEqual(rig._contact_point()[2] - before[2], 2.0, places=5)
        # a prop on a table: the table is the parent they share
        cup = cmds.polyCube(name="Cup", width=0.2, height=0.3, depth=0.2)[0]
        cmds.parent(cup, cube)
        on_table = self._combined([cube, f"{cube}|{cup}"], source_name="lamp")
        parent = cmds.listRelatives(
            on_table.contact_locator, parent=True, fullPath=True
        )
        self.assertEqual(parent, cmds.ls(cube, long=True))
        # nothing in common: the rig's own group, which ships with the plane
        a = cmds.polyCube(name="Left")[0]
        b = cmds.polyCube(name="Right")[0]
        cmds.setAttr(f"{b}.translateX", 4.0)
        loose = self._combined([a, b], source_name="sun_loc")
        parent = cmds.listRelatives(loose.contact_locator, parent=True, fullPath=True)
        self.assertEqual(parent, cmds.ls(loose.group, long=True))
        bbox = cmds.exactWorldBoundingBox([a, b])
        for got, want in zip(
            loose._contact_point(),
            ((bbox[0] + bbox[3]) / 2, bbox[1], (bbox[2] + bbox[5]) / 2),
        ):
            self.assertAlmostEqual(got, want, places=4)

    def test_a_combined_rig_over_targets_sharing_no_parent_deletes_whole(self):
        """Targets sharing no parent: the contact hangs in the rig's own
        group. Bug: the group was a deletion root only while it held the
        plane alone, and the contact under it was left out of the teardown
        manifest, so deleting the rig left both behind, and a rebuild took
        their names with a suffix. Fixed: 2026-12-03"""
        a = cmds.polyCube(name="Left")[0]
        b = cmds.polyCube(name="Right")[0]
        cmds.setAttr(f"{b}.translateX", 4.0)
        loose = self._combined([a, b], source_name="sun_loc")
        group, contact = loose.group, loose.contact_locator
        rebuilt = ShadowRig.rebuild(loose.shadow_plane)
        self._textures.extend(p for p in (rebuilt.texture_path, rebuilt.horizon_path) if p)
        leaf = lambda path: path.split("|")[-1]  # noqa: E731
        self.assertEqual(
            (leaf(rebuilt.group), leaf(rebuilt.contact_locator)), (leaf(group), leaf(contact))
        )
        self.assertEqual(ShadowRig.delete_rigs([rebuilt.shadow_plane]), [rebuilt.shadow_plane])
        self.assertEqual(cmds.ls("*_shadow_grp", "*_contact_loc"), [])
        self.assertTrue(cmds.objExists(a) and cmds.objExists(b))

    def test_a_target_moved_on_its_own_restales_a_combined_rig_and_refits_it(self):
        """One member of a Combined rig carried away from the others: stale
        (the source's bearing in the contact's frame never moved, so it never
        was), and Recalculate re-fits -- the contact back on the set's base,
        the bounding cylinder re-measured -- before it re-draws and re-bakes.
        Added: 2026-10-10"""
        crate = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{crate}.translateX", 3.0)
        rig = self._combined(
            [self.cube, crate], rig_type="horizon", horizon_size=32, horizon_spans=2
        )
        plane = rig.shadow_plane
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        radius = cmds.getAttr(f"{plane}.footprintRadius")
        baked = os.path.getmtime(rig.horizon_path)
        cmds.setAttr(f"{crate}.translateX", 7.0)
        self.assertTrue(ShadowRig.silhouette_is_stale(plane), "a member moved")
        self.assertEqual(ShadowRig.recalculate_stale(), [plane])
        self.assertFalse(ShadowRig.silhouette_is_stale(plane))
        bbox = cmds.exactWorldBoundingBox([self.cube, crate])
        contact = ShadowRig.from_plane(plane)._contact_point()
        for got, want in zip(
            contact, ((bbox[0] + bbox[3]) / 2, bbox[1], (bbox[2] + bbox[5]) / 2)
        ):
            self.assertAlmostEqual(got, want, places=4)
        self.assertGreater(cmds.getAttr(f"{plane}.footprintRadius"), radius + 1.5)
        self.assertGreater(os.path.getmtime(rig.horizon_path), baked)
        record = self._record(plane.split("|")[-1])
        a0, a1, _, _ = record["horizon"]["bounds"]
        self.assertGreater(a1 - a0, 0.08, "the map covers the moved crate (m)")

    def test_a_set_scaled_to_nothing_is_not_an_error_for_the_stale_check(self):
        """A set popping in from scale 0 scales the contact with it. Maya clamps
        the zero to 1e-12, so the frame inverts but every offset in it is float
        noise: the digest changed with nothing moved, and the stale check -- run
        by Follow Source's callback -- would call the set moved. The layout is
        unknowable, so it reads as unmoved. Added: 2026-10-10"""
        crate = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{crate}.translateX", 3.0)
        grp = cmds.group(self.cube, crate, name="Set")
        rig = self._combined([f"{grp}|{self.cube}", f"{grp}|{crate}"])
        cmds.setAttr(f"{grp}.scale", 0.0, 0.0, 0.0, type="double3")
        self.assertEqual(rig._layout(), "")
        self.assertFalse(rig._layout_moved())
        self.assertFalse(ShadowRig.silhouette_is_stale(rig.shadow_plane))
        # Bug: the bearing half answered from the same noise, so a light moved
        # while the set was hidden this way had Follow Source draw a silhouette
        # of nothing over the set's own. Fixed: 2026-12-23
        cmds.setAttr("shadow_source.translate", -5.0, 3.0, 2.0, type="double3")
        self.assertFalse(ShadowRig.silhouette_is_stale(rig.shadow_plane))
        self.assertEqual(ShadowRig.recalculate_stale(), [])
        cmds.setAttr(f"{grp}.scale", 1.0, 1.0, 1.0, type="double3")
        self.assertTrue(ShadowRig.silhouette_is_stale(rig.shadow_plane))

    def test_a_set_scaled_flat_is_not_stale_wherever_it_is_carried(self):
        """Maya clamps a scale of 0 to 1e-12, so the frame of a set flattened
        in one direction inverts to terms near 1e12, and the layout under a
        turned group was float noise: stale at every step of a carry.
        Fixed: 2026-12-24"""
        crate = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{crate}.translateX", 3.0)
        grp = cmds.group(self.cube, crate, name="Set")
        cmds.setAttr(f"{grp}.rotate", 10.0, 23.0, 5.0, type="double3")
        rig = self._combined([f"{grp}|{self.cube}", f"{grp}|{crate}"])
        whole = rig._layout()
        for scale in ((1.0, 0.0, 1.0), (0.0, 0.5, 0.5)):
            cmds.setAttr(f"{grp}.scale", *scale, type="double3")
            self.assertEqual(
                ShadowRig.refresh_silhouette([rig.shadow_plane]), [rig.shadow_plane]
            )
            keys = set()
            for step in range(12):
                for node in (grp, "shadow_source"):
                    cmds.move(1.37, 0.0, 0.73, node, relative=True, worldSpace=True)
                keys.add(rig._layout())
                self.assertFalse(
                    ShadowRig.silhouette_is_stale(rig.shadow_plane), (scale, step)
                )
            self.assertEqual(len(keys), 1, scale)
        cmds.setAttr(f"{grp}.scale", 1.0, 1.0, 1.0, type="double3")
        self.assertEqual(rig._layout(), whole, "a set that is not flat keeps its key")

    def test_a_combined_rig_over_targets_animating_on_their_own_warns(self):
        """A Combined rig is ONE rigid caster: its map and frame follow the
        contact, so a member keyed to move on its own leaves its shadow where
        it was drawn at runtime. Said at create, naming Per object.
        Added: 2026-10-10"""
        crate = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setKeyframe(crate, attribute="translateX", time=1, value=3.0)
        cmds.setKeyframe(crate, attribute="translateX", time=10, value=6.0)
        with self.assertLogs(ShadowRig.logger, level="WARNING") as caught:
            self._combined([self.cube, crate])
        text = "\n".join(caught.output)
        self.assertIn("Crate", text)
        self.assertIn("Per object", text)

    def test_pack_atlas_remaps_uvs_and_rewrites_tiles_in_place(self):
        """Two rigs pack into one silhouette atlas: each plane's UVs land in
        its inset rect, its file node names the atlas, its record carries
        the rect, and Recalculate rewrites its tile without moving the
        other's."""
        from PIL import Image

        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other], ["shadow_source"], texture_res=32
        )
        self._textures.extend(r.texture_path for r in rigs)
        packed = ShadowRig.pack_atlas([r.shadow_plane for r in rigs])
        atlas = packed["projected"]
        self._textures.append(atlas)
        self.assertTrue(atlas.endswith("shadow_atlas_projected.png"))
        with Image.open(atlas) as im:
            self.assertEqual(im.size, (64, 32))  # two 32 px cells, side by side
        box, crate = rigs[0].shadow_plane, rigs[1].shadow_plane
        self.assertTrue(ShadowRig.plane_is_atlased(box))
        node = ShadowRig._plane_texture_node(box)
        self.assertEqual(
            os.path.basename(cmds.getAttr(f"{node}.fileTextureName")),
            "shadow_atlas_projected.png",
        )
        # The plane's own PNG is still what the record and Recalculate use.
        self.assertEqual(
            os.path.basename(ShadowRig._plane_texture_path(box)), "Box_shadow.png"
        )
        rec = self._record("Box_shadow")["silhouette"]
        self.assertEqual(rec["texture"], "Box_shadow.png")
        self.assertEqual(rec["atlas"]["texture"], "shadow_atlas_projected.png")
        sx, sy, ox, oy = rec["atlas"]["rect"]
        self.assertLess(sx, 0.5)  # a gutter-inset half
        us = [cmds.polyEditUV(f"{box}.map[{i}]", query=True) for i in range(4)]
        for u, v in us:
            self.assertGreaterEqual(u, ox - 1e-6)
            self.assertLessEqual(u, ox + sx + 1e-6)
            self.assertGreaterEqual(v, oy - 1e-6)
            self.assertLessEqual(v, oy + sy + 1e-6)

        # Each cell holds its plane's own tile, and Recalculate rewrites only
        # that plane's cell — the tile is re-rastered into its own PNG and
        # copied into the atlas in place (never over the atlas itself, which
        # is what the plane's file node now names).
        def cells():
            with Image.open(atlas) as im:
                data = np.asarray(im.convert("RGBA")).copy()
            return data[0:32, 0:32], data[0:32, 32:64]

        def tile(plane):
            with Image.open(ShadowRig._plane_texture_path(plane)) as im:
                return np.asarray(im.convert("RGBA")).copy()

        box_cell, crate_cell = cells()
        self.assertTrue((box_cell == tile(box)).all())
        self.assertTrue((crate_cell == tile(crate)).all())
        crate_before = crate_cell
        cmds.setAttr("shadow_source.translateX", -6.0)
        ShadowRig.refresh_silhouette([box])
        box_cell, crate_cell = cells()
        with Image.open(atlas) as im:
            self.assertEqual(im.size, (64, 32))  # the atlas was not overwritten
        self.assertTrue((box_cell == tile(box)).all())
        self.assertTrue((crate_cell == crate_before).all())
        self.assertEqual(
            os.path.basename(cmds.getAttr(f"{node}.fileTextureName")),
            "shadow_atlas_projected.png",
        )
        # Unpack restores unit UVs and the plane's own PNG.
        ShadowRig.unpack_atlas([box, crate])
        self.assertFalse(ShadowRig.plane_is_atlased(box))
        self.assertEqual(
            os.path.basename(cmds.getAttr(f"{node}.fileTextureName")), "Box_shadow.png"
        )
        self.assertEqual(
            sorted(
                tuple(cmds.polyEditUV(f"{box}.map[{i}]", query=True)) for i in range(4)
            ),
            [(0.0, 0.0), (0.0, 1.0), (1.0, 0.0), (1.0, 1.0)],
        )
        self.assertNotIn("atlas", self._record("Box_shadow")["silhouette"])

    def test_recalculate_at_another_size_keeps_a_packed_tile_its_size(self):
        """A packed plane is drawn at its tile's size: asked for another (Set
        Source passes the panel's resolution), it says so, and its own PNG and
        its atlas cell stay alike. A PNG left at another size is drawn at the
        packed size again. Bug: the tile was drawn at the size asked, the
        atlas refused it (ValueError), and the two disagreed.
        Fixed: 2026-12-03"""
        from PIL import Image

        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other], ["shadow_source"], texture_res=32
        )
        self._textures.extend(r.texture_path for r in rigs)
        atlas = ShadowRig.pack_atlas([r.shadow_plane for r in rigs])["projected"]
        self._textures.append(atlas)
        box = rigs[0].shadow_plane

        def tile_and_cell():
            with Image.open(ShadowRig._plane_texture_path(box)) as im:
                tile = np.asarray(im.convert("RGBA")).copy()
            with Image.open(atlas) as im:
                self.assertEqual(im.size, (64, 32))
                cell = np.asarray(im.convert("RGBA"))[0:32, 0:32].copy()
            return tile, cell

        cmds.setAttr("shadow_source.translateX", -6.0)
        with self.assertLogs(ShadowRig.logger, level="WARNING") as caught:
            self.assertEqual(ShadowRig.refresh_silhouette([box], size=64), [box])
        self.assertIn("32", " ".join(caught.output))
        tile, cell = tile_and_cell()
        self.assertEqual(tile.shape[:2], (32, 32))
        self.assertTrue((tile == cell).all())

        own = ShadowRig._plane_texture_path(box)
        Image.new("RGBA", (16, 16)).save(own)  # another's by now: it stays
        self.assertEqual(ShadowRig.refresh_silhouette([box]), [box])
        self._textures.append(ShadowRig._plane_texture_path(box))
        with Image.open(own) as im:
            self.assertEqual(im.size, (16, 16))
        tile, cell = tile_and_cell()
        self.assertEqual(tile.shape[:2], (32, 32))
        self.assertTrue((tile == cell).all())

    def test_a_packed_plane_whose_tile_vanished_leaves_the_atlas(self):
        """Its rect would otherwise be handed to another plane by the next
        repack, and it would wear that plane's shadow."""
        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other], ["shadow_source"], texture_res=32
        )
        self._textures.extend(r.texture_path for r in rigs)
        box, crate = rigs[0].shadow_plane, rigs[1].shadow_plane
        self._textures.append(ShadowRig.pack_atlas([box, crate])["projected"])
        os.remove(ShadowRig._plane_texture_path(box))
        ShadowRig.pack_atlas([crate])
        self.assertFalse(ShadowRig.plane_is_atlased(box))
        self.assertNotIn("atlas", self._record("Box_shadow")["silhouette"])
        self.assertEqual(
            sorted(
                tuple(cmds.polyEditUV(f"{box}.map[{i}]", query=True)) for i in range(4)
            ),
            [(0.0, 0.0), (0.0, 1.0), (1.0, 0.0), (1.0, 1.0)],
        )
        # The survivor keeps its own tile, now the only one in the atlas: a
        # single 32 px cell, inset by the gutter on each side.
        self.assertTrue(ShadowRig.plane_is_atlased(crate))
        gutter = ShadowAtlas.GUTTER
        self.assertAlmostEqual(
            self._record("Crate_shadow")["silhouette"]["atlas"]["rect"][0],
            (32 - 2 * gutter) / 32,
            places=6,
        )

    def test_a_packed_plane_whose_tile_cannot_be_read_leaves_the_atlas(self):
        """An image on disk that is no image (a sync's half-written file) is a
        tile gone: its plane leaves the atlas with a warning and the rest are
        packed. Bug: it stopped the whole pack. Fixed: 2026-12-23"""
        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other], ["shadow_source"], texture_res=32
        )
        box, crate = rigs[0].shadow_plane, rigs[1].shadow_plane
        atlas = ShadowRig.pack_atlas([box, crate])["projected"]
        with open(ShadowRig._plane_texture_path(box), "wb") as f:
            f.write(b"no image")
        with self.assertLogs(ShadowRig.logger, level="WARNING") as caught:
            packed = ShadowRig.pack_atlas([crate])
        self.assertIn("Box_shadow", " ".join(caught.output))
        self.assertEqual(packed, {"projected": atlas})
        self.assertFalse(ShadowRig.plane_is_atlased(box))
        self.assertTrue(ShadowRig.plane_is_atlased(crate))

    def test_two_planes_of_one_name_each_have_a_tile(self):
        """A duplicated rig group holds a plane of the same name as its
        original's. Bug: the pack knew a plane by that name, so one tile served
        both and the atlas held one. Fixed: 2026-12-24"""
        rig = ShadowRig.create([self.cube], texture_res=32)
        cmds.duplicate(rig.group)
        planes = ShadowRig.find_shadow_planes()
        self.assertEqual([p.split("|")[-1] for p in planes], ["Box_shadow"] * 2)
        atlas = ShadowRig.pack_atlas()["projected"]
        self.assertEqual(ptk.ImgUtils.get_image_size(atlas), (64, 32))
        names = ShadowAtlas.KINDS["projected"].rect
        rects = {tuple(cmds.getAttr(f"{p}.{name}") for name in names) for p in planes}
        self.assertEqual(len(rects), 2, rects)

    def test_a_plane_in_a_namespace_bakes_its_map_to_a_file(self):
        """An imported or referenced plane carries its namespace. Bug: its
        first horizon map was named after it (``ns:Box_horizon.png``), which
        Windows writes into a hidden stream of a file called ``ns``: nothing
        shipped it. Fixed: 2026-12-23"""
        rig = ShadowRig.create([self.cube], texture_res=32)
        cmds.namespace(add="ns")
        plane = cmds.rename(rig.shadow_plane, "ns:Box_shadow")
        for name in (HORIZON_TEXTURE, ptk.ShadowRecord.HORIZON_KEY):
            cmds.setAttr(f"{plane}.{name}", "", type="string")  # as before shadows v3
        self.assertEqual(ShadowRig.bake_horizon_maps([plane]), [plane])
        folder, name = os.path.split(ShadowRig._plane_horizon_path(plane))
        self.assertIn(name, os.listdir(folder))
        self.assertEqual(ShadowRig.plane_record(plane)["horizon"]["texture"], name)

    def test_horizon_maps_pack_into_their_own_atlas(self):
        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other],
            ["shadow_source"],
            texture_res=32,
            rig_type="horizon",
            horizon_size=32,
            horizon_spans=2,
        )
        self._textures.extend(r.texture_path for r in rigs)
        self._textures.extend(r.horizon_path for r in rigs)
        packed = ShadowRig.pack_atlas([r.shadow_plane for r in rigs])
        self._textures.extend(packed.values())
        self.assertEqual(sorted(packed), ["horizon", "projected"])
        hz = self._record("Box_shadow")["horizon"]
        self.assertEqual(hz["texture"], "shadow_atlas_horizon.png")
        self.assertLessEqual(hz["rect"][0], 0.5)
        # A data map's rect is the block's EXACT rect, never gutter-inset:
        # the shader addresses texels through it. Two 128 x 32 blocks pack
        # into a 256 x 32 atlas, so each rect is exactly half the width.
        self.assertAlmostEqual(hz["rect"][0], 0.5, places=6)
        self.assertAlmostEqual(hz["rect"][1], 1.0, places=6)
        self.assertIn(hz["rect"][2], (0.0, 0.5))
        # Deleting one rig repacks the survivor alone (a full-width rect).
        ShadowRig.delete_rigs([rigs[0].shadow_plane])
        hz = self._record("Crate_shadow")["horizon"]
        self.assertGreater(hz["rect"][0], 0.9)

    def test_a_map_of_the_name_no_plane_reads_is_another_scenes(self):
        """Bug: a rig wrote its maps under fixed names into the project's texture folder, which the project's
        scenes share: a second scene's Box rig wrote over the first's Box_shadow.png and its atlases, and an
        unpack or a delete then removed the atlas the first scene samples. Fixed: 2026-12-02."""
        folder = ShadowRig.default_texture_dir()
        os.makedirs(folder, exist_ok=True)
        theirs = [
            os.path.join(folder, name).replace("\\", "/")
            for name in ("Box_shadow.png", "Box_horizon.png", *ShadowRig.ATLAS_BASENAMES.values())
        ]
        for path in theirs:
            with open(path, "wb") as fh:
                fh.write(b"another scene's map")
            self._textures.append(path)
        rig = self._make(rig_type="horizon", horizon_size=32, horizon_spans=2)
        plane = rig.shadow_plane
        self._textures.append(rig.horizon_path)
        self.assertEqual(os.path.basename(rig.texture_path), "Box_1_shadow.png")
        self.assertEqual(os.path.basename(rig.horizon_path), "Box_1_horizon.png")
        packed = ShadowRig.pack_atlas([plane])
        self._textures.extend(packed.values())
        self.assertEqual(
            sorted(os.path.basename(p) for p in packed.values()),
            ["shadow_atlas_1_horizon.png", "shadow_atlas_1_projected.png"],
        )
        self.assertEqual(ShadowRig.pack_atlas([plane]), packed, "a repack rewrites the scene's own atlases")
        # Recalculate re-rasters, and re-bakes a changed target, over the rig's own maps.
        cmds.setAttr(f"{self.cube}.scaleY", 1.5)
        ShadowRig.refresh_silhouette([plane])
        self.assertEqual(os.path.basename(ShadowRig._plane_texture_path(plane)), "Box_1_shadow.png")
        self.assertEqual(os.path.basename(ShadowRig._plane_horizon_path(plane)), "Box_1_horizon.png")
        ShadowRig.unpack_atlas([plane])
        for path in packed.values():
            self.assertFalse(os.path.exists(path), f"{path}: the scene's own atlas goes once nothing samples it")
        ShadowRig.delete_rigs([plane], delete_textures=True)
        self.assertFalse(os.path.exists(rig.texture_path), "delete_textures removes the rig's own maps")
        for path in theirs:
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"another scene's map", path)

    def test_delete_textures_spares_a_map_another_plane_reads(self):
        """A duplicated rig reads its source's maps: deleting one with its textures left the other's
        silhouette gone. Fixed: 2026-12-02."""
        rig = self._make()
        twin = cmds.duplicate(rig.shadow_plane, upstreamNodes=True)[0]
        self.assertEqual(ShadowRig._plane_texture_path(twin), rig.texture_path)
        ShadowRig.delete_rigs([rig.shadow_plane], delete_textures=True)
        self.assertTrue(os.path.exists(rig.texture_path), "the twin still reads it")

    def test_known_producer_registration(self):
        """The shadow producer is wired into FbxUtils.PRODUCERS, so an export
        pipeline's publish refreshes the channel."""
        from mayatk.env_utils.fbx_utils import FbxUtils
        from mayatk.node_utils.data_nodes import DataNodes

        self.assertIn(ptk.SceneRecords.SHADOWS, FbxUtils.PRODUCERS)
        self._make()
        ptk.SceneRecords.SHADOWS.clear(DataNodes)  # stale it
        spec = ptk.SceneRecords.SHADOWS
        payload = spec.decode(FbxUtils.publish().written[spec.key])
        self.assertEqual(len(payload["planes"]), 1)


class TestDetachPlanes(_ShadowCase):
    """``ShadowRig.detach_planes``: a rig becomes a plain unlit textured plane.

    For a shadow whose links were broken on purpose (a static prop's, a
    production scene's floor shadow, 2026-10-15): one quad, one
    ``surfaceShader``, one PNG with the fade multiplied in -- no expression,
    no drivers, no stamps for an exporter to carry.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="DetBox", width=2, height=2, depth=2)[0]
        self.rig = ShadowRig.create([self.cube], light_pos=(5, 10, 5), texture_res=64)
        self.plane = self.rig.shadow_plane
        self.addCleanup(self._remove, self.rig.texture_path)

    @staticmethod
    def _remove(path):
        for candidate in (path, os.path.splitext(path)[0] + "_plane.png"):
            if candidate and os.path.exists(candidate):
                os.remove(candidate)

    def test_a_plane_with_a_dead_expression_is_not_live(self):
        """The member manifest links the expression by message; that is no
        drive. A rig whose expression lost its outputs read as live."""
        expr = cmds.ls(type="expression")[0]
        for plug in (
            cmds.listConnections(
                expr, source=False, destination=True, plugs=True, connections=True
            )
            or []
        )[::2]:
            for dst in (
                cmds.listConnections(plug, source=False, destination=True, plugs=True)
                or []
            ):
                if dst.startswith(f"{self.plane}."):
                    cmds.disconnectAttr(plug, dst)
        self.assertFalse(ShadowRig.plane_is_live(self.plane))

    def test_detach_leaves_a_plain_unlit_textured_plane(self):
        from PIL import Image

        # Its links broken by hand, as on the production plane: the fade
        # holds a value of its own.
        fade = ShadowRig._fade_plug(self.plane)
        for src in (
            cmds.listConnections(fade, source=True, destination=False, plugs=True) or []
        ):
            cmds.disconnectAttr(src, fade)
        cmds.setKeyframe(fade, time=1, value=0.5)
        moved = cmds.xform(self.plane, query=True, worldSpace=True, matrix=True)
        source = self.rig.texture_path
        with Image.open(source) as image:
            peak = image.convert("RGBA").getchannel("A").getextrema()[1]

        result = ShadowRig.detach_planes([self.plane])

        self.assertEqual(list(result), [self.plane])
        path = result[self.plane]
        with Image.open(path) as image:
            alpha = image.convert("RGBA").getchannel("A")
        self.assertAlmostEqual(alpha.getextrema()[1], round(peak * 0.5), delta=1)
        # Nothing of the rig is left on or around it.
        self.assertEqual(ShadowRig.find_shadow_planes(), [])
        self.assertEqual(cmds.ls(type="expression"), [])
        self.assertEqual(
            cmds.listAttr(self.plane, userDefined=True) or [], [], "no stamps"
        )
        self.assertEqual(cmds.ls(type="multiplyDivide"), [])
        self.assertEqual(cmds.ls(type="animCurve"), [], "no orphaned fade keys")
        self.assertEqual(
            cmds.xform(self.plane, query=True, worldSpace=True, matrix=True), moved
        )
        # One unlit material showing the new PNG, colour and transparency.
        shape = cmds.listRelatives(self.plane, shapes=True, fullPath=True)[0]
        sg = cmds.listConnections(shape, type="shadingEngine")[0]
        shader = cmds.listConnections(f"{sg}.surfaceShader")[0]
        self.assertEqual(cmds.nodeType(shader), "surfaceShader")
        tex = cmds.listConnections(f"{shader}.outTransparency", type="file")[0]
        self.assertEqual(cmds.listConnections(f"{shader}.outColor", type="file"), [tex])
        self.assertEqual(cmds.getAttr(f"{tex}.fileTextureName"), path)
        self.assertTrue(cmds.polyEvaluate(self.plane, face=True))

    def test_detach_bakes_a_baked_planes_fade_where_it_stands(self):
        """Bug: a bake holds a plane's ``opacity`` at its intensity (the fade
        is every reader's to evaluate), so detaching a baked plane multiplied
        its intensity into the PNG, not the fade it draws. It bakes the
        model's fade at the current frame, the source and contact where they
        stand (``ShadowRecord.fade`` over the plane's record). Added:
        2026-11-07."""
        from PIL import Image

        cmds.setAttr(f"{self.plane}.shadowIntensity", 0.9)
        cmds.setAttr(f"{self.plane}.falloffPower", 2.0)  # well under the intensity
        cmds.playbackOptions(min=1, max=2)
        ShadowRig.bake_planes([self.plane], 1, 2)
        cmds.currentTime(1)
        self.assertAlmostEqual(ShadowRig.viewport_fade(self.plane), 0.9, places=6)
        want = ptk.ShadowRecord.fade(
            ShadowRig.plane_record(self.plane),
            ShadowRig.unit_scale(),
            cmds.xform(self.rig.contact_locator, q=True, ws=True, t=True),
            cmds.xform(self.rig.light, q=True, ws=True, t=True),
        )
        self.assertLess(want, 0.8)
        with Image.open(self.rig.texture_path) as image:
            peak = image.convert("RGBA").getchannel("A").getextrema()[1]
        path = ShadowRig.detach_planes([self.plane])[self.plane]
        with Image.open(path) as image:
            alpha = image.convert("RGBA").getchannel("A")
        self.assertAlmostEqual(alpha.getextrema()[1], round(peak * want), delta=1)

    def test_detach_is_one_undo_step(self):
        was = cmds.undoInfo(query=True, state=True)
        cmds.undoInfo(state=True, infinity=True)
        self.addCleanup(cmds.undoInfo, state=was)
        ShadowRig.detach_planes([self.plane])
        cmds.undo()
        self.assertEqual(ShadowRig.find_shadow_planes(), cmds.ls(self.plane))


class TestUnlitMaterials(_ShadowCase):
    """What the materials record states unlit -- the GLB's
    ``KHR_materials_unlit`` (``MaterialRecords``).

    A shadow plane reached WebXR as lit PBR: the environment's specular made
    it brighter than the floor under it (production, 2026-10-15).
    """

    def test_a_shadow_planes_material_and_a_surface_shader_read_unlit(self):
        from mayatk.env_utils.material_records import MaterialRecords

        cube = cmds.polyCube(name="UnlitBox")[0]
        rig = ShadowRig.create([cube], light_pos=(5, 10, 5), texture_res=64)
        self.addCleanup(os.remove, rig.texture_path)
        decal = cmds.polyPlane(name="UnlitDecal")[0]
        flat = cmds.shadingNode("surfaceShader", asShader=True, name="flatMat")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{flat}.outColor", f"{sg}.surfaceShader")
        cmds.sets(decal, forceElement=sg)

        entries = MaterialRecords.entries([cube, rig.shadow_plane, decal])
        unlit = {e["name"] for e in entries if e.get("unlit")}

        self.assertEqual(unlit, {rig.shader, flat})
        self.assertNotIn("lambert1", unlit)

    def test_a_surface_shaders_texture_alpha_is_blend(self):
        from mayatk.env_utils.material_records import MaterialRecords

        decal = cmds.polyPlane(name="BlendDecal")[0]
        flat = cmds.shadingNode("surfaceShader", asShader=True, name="blendFlat")
        tex = cmds.shadingNode("file", asTexture=True, name="blendFlatTex")
        cmds.connectAttr(f"{tex}.outTransparency", f"{flat}.outTransparency")
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{flat}.outColor", f"{sg}.surfaceShader")
        cmds.sets(decal, forceElement=sg)

        modes = {
            e["name"]: e.get("alphaMode")
            for e in MaterialRecords.entries([decal])
        }

        self.assertEqual(modes.get(flat), "BLEND")


class TestIntensityAndGround(_ShadowCase):
    """``ShadowRig.set_intensity`` / ``set_ground_height``: the overall darkness
    and the floor's height, on a plane whatever drives it.

    A live rig's expression reads both stamps. A plane it no longer drives --
    baked to keys, or its links broken on purpose (a production
    scene's floor shadow, 2026-10-15) -- carries its fade and
    its height itself, so the change is carried into those: the fade
    rescaled (it already holds the old intensity), the height moved.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="DialBox", width=2, height=2, depth=2)[0]
        self.rig = ShadowRig.create([self.cube], light_pos=(5, 10, 5), texture_res=64)
        self.plane = self.rig.shadow_plane
        self.addCleanup(os.remove, self.rig.texture_path)

    def _cut(self, channel):
        """Break the expression's drive on one channel, as by hand."""
        plug = f"{self.plane}.{channel}"
        for src in (
            cmds.listConnections(plug, source=True, destination=False, plugs=True) or []
        ):
            cmds.disconnectAttr(src, plug)

    def _get(self, attr):
        if attr == "opacity":  # the fade the material draws
            return ShadowRig.viewport_fade(self.plane)
        return cmds.getAttr(f"{self.plane}.{attr}")

    def _cut_fade(self):
        """Break the expression's drive on the preview fade, as by hand; its
        plug."""
        plug = ShadowRig._fade_plug(self.plane)
        for src in (
            cmds.listConnections(plug, source=True, destination=False, plugs=True) or []
        ):
            cmds.disconnectAttr(src, plug)
        return plug

    def test_a_live_rig_takes_the_dial_through_its_expression(self):
        before = self._get("opacity")
        changed = ShadowRig.set_intensity([self.plane], 0.5)
        self.assertEqual(changed, [self.plane])
        self.assertAlmostEqual(self._get("shadowIntensity"), 0.5)
        self.assertAlmostEqual(self._get("opacity"), before * 0.5, places=4)
        record = ShadowRig.plane_record(self.plane)
        self.assertAlmostEqual(record["intensity"], 0.5)

    def test_a_static_fade_is_rescaled(self):
        cmds.setAttr(self._cut_fade(), 0.8)
        ShadowRig.set_intensity([self.plane], 0.5)
        self.assertAlmostEqual(self._get("opacity"), 0.4, places=5)
        ShadowRig.set_intensity([self.plane], 1.0)
        self.assertAlmostEqual(self._get("opacity"), 0.8, places=5)

    def test_a_keyed_fade_keeps_its_shape(self):
        """A version 2 bake's keyed fade (a plane with no fade node)."""
        _drop_fade_node(self.plane)
        self._cut("opacity")
        cmds.setKeyframe(self.plane, attribute="opacity", time=1, value=0.8)
        cmds.setKeyframe(self.plane, attribute="opacity", time=10, value=0.4)
        ShadowRig.set_intensity([self.plane], 0.5)
        values = cmds.keyframe(
            self.plane, attribute="opacity", query=True, valueChange=True
        )
        for got, want in zip(values, (0.4, 0.2)):
            self.assertAlmostEqual(got, want, places=5)

    def test_a_live_rig_lies_on_the_new_ground(self):
        ShadowRig.set_ground_height([self.plane], 2.0)
        self.assertAlmostEqual(self._get("groundHeight"), 2.0)
        self.assertAlmostEqual(
            self._get("translateY"), 2.0 + ShadowRig._ground_lift("cm"), places=5
        )
        self.assertAlmostEqual(ShadowRig.plane_record(self.plane)["ground"], 0.02)

    def test_a_static_plane_is_laid_on_the_ground(self):
        """Absolute: a plane moved by hand has a stale stamp (the production
        plane sat at 1.85 over a stamp of 0), so a difference would miss."""
        self._cut("translateY")
        cmds.setAttr(f"{self.plane}.translateY", 0.25)
        ShadowRig.set_ground_height([self.plane], 1.5)
        self.assertAlmostEqual(
            self._get("translateY"), 1.5 + ShadowRig._ground_lift("cm"), places=5
        )

    def test_keyed_heights_shift(self):
        self._cut("translateY")
        cmds.setKeyframe(self.plane, attribute="translateY", time=1, value=0.0)
        cmds.setKeyframe(self.plane, attribute="translateY", time=10, value=1.0)
        ShadowRig.set_ground_height([self.plane], -0.5)
        values = cmds.keyframe(
            self.plane, attribute="translateY", query=True, valueChange=True
        )
        for got, want in zip(values, (-0.5, 0.5)):
            self.assertAlmostEqual(got, want, places=5)

    def test_a_ground_set_after_a_unit_switch_is_in_the_rigs_unit(self):
        """Regression: the rig's stamps are in the unit its expression was made
        in (``rig_unit``), and a ground height set after the user switched
        Maya's working unit was written in the new unit -- 0.02 m stamped as
        0.02 cm, so the plane sat 2 cm too low and the record said 0.0002 m.
        The value is converted at entry and the edit runs in the rig's unit.
        Fixed: 2026-10-31."""
        self.addCleanup(cmds.currentUnit, linear="cm")
        cmds.currentUnit(linear="m")

        ShadowRig.set_ground_height([self.plane], 0.02)

        self.assertAlmostEqual(self._get("groundHeight"), 2.0, places=5)
        self.assertAlmostEqual(
            self._get("translateY"), 0.02 + ptk.ShadowRecord.GROUND_LIFT, places=6
        )
        self.assertAlmostEqual(ShadowRig.plane_record(self.plane)["ground"], 0.02, places=6)

    def test_a_recalculate_and_a_rebuild_after_a_unit_switch_keep_the_rigs_numbers(self):
        """Regression: a Recalculate's refit and a Rebuild after the user
        switched Maya's working unit wrote working-unit numbers into stamps
        the expression (frozen in the rig's unit) reads. Each plane's edit now
        runs in its rig's unit. Fixed: 2026-10-31."""
        stamps = ("basePlaneSize", "groundHeight", "footprintRadius")
        before = {a: self._get(a) for a in stamps if cmds.objExists(f"{self.plane}.{a}")}
        self.assertTrue(before)
        self.addCleanup(cmds.currentUnit, linear="cm")
        cmds.currentUnit(linear="m")

        ShadowRig.refresh_silhouette([self.plane], refit=True)
        for attr, value in before.items():
            self.assertAlmostEqual(self._get(attr), value, places=4, msg=f"refit {attr}")

        original = self.rig.texture_path  # setUp removes it; a rebuild keeps the name
        rig = ShadowRig.rebuild(self.plane)
        self.assertEqual(os.path.normcase(rig.texture_path), os.path.normcase(original))
        for attr, value in before.items():
            self.assertAlmostEqual(
                cmds.getAttr(f"{rig.shadow_plane}.{attr}"), value, places=4,
                msg=f"rebuild {attr}",
            )

    def test_the_stale_check_after_a_unit_switch_measures_in_the_rigs_unit(self):
        """Bug: Follow Source's check measured the source's distance and the
        layout in the scene's unit against stamps in the rig's, so a unit
        switch called every unmoved rig stale. Fixed: 2026-12-03"""
        self.addCleanup(cmds.currentUnit, linear="cm")
        cmds.currentUnit(linear="m")
        self.assertFalse(
            ShadowRig.silhouette_is_stale(
                self.plane,
                degrees=ShadowRig.AUTO_RECALCULATE_DEG,
                distance=ShadowRig.AUTO_RECALCULATE_DISTANCE,
            )
        )

    def test_a_set_source_after_a_unit_switch_keeps_the_rigs_unit(self):
        """Set Source rebuilds the rig's expression, which stamps the unit it
        is made in. Bug: it ran in the scene's unit, so a centimeter rig in a
        scene switched to meters was stamped meters over its centimeter
        stamps, and its plane read them a hundred times too large. The edit
        now runs in the rig's unit, as a Recalculate's does.
        Fixed: 2026-12-03"""
        stamps = ("basePlaneSize", "groundHeight", "footprintRadius")
        before = {a: self._get(a) for a in stamps if cmds.objExists(f"{self.plane}.{a}")}
        self.assertTrue(before)
        placed = cmds.getAttr(f"{self.plane}.scale")[0]
        self.addCleanup(cmds.currentUnit, linear="cm")
        cmds.currentUnit(linear="m")

        self.rig.set_source(self.rig.light)  # the same source: nothing moves
        self.assertEqual(ShadowRig.rig_unit(self.plane), "cm")
        for attr, value in before.items():
            self.assertAlmostEqual(self._get(attr), value, places=4, msg=attr)
        cmds.currentUnit(linear="cm")
        cmds.dgdirty(allPlugs=True)
        for got, want in zip(cmds.getAttr(f"{self.plane}.scale")[0], placed):
            self.assertAlmostEqual(got, want, places=4)

    def test_one_undo_step(self):
        cmds.setAttr(self._cut_fade(), 0.8)
        was = cmds.undoInfo(query=True, state=True)
        cmds.undoInfo(state=True, infinity=True)
        self.addCleanup(cmds.undoInfo, state=was)
        ShadowRig.set_intensity([self.plane], 0.25)
        cmds.undo()
        self.assertAlmostEqual(self._get("opacity"), 0.8, places=5)
        self.assertAlmostEqual(self._get("shadowIntensity"), 1.0)


class TestPanelReadings(_ShadowCase):
    """What tentacle's Shadow Rig panel reads through the engine (its panel
    half: tentacle's test_shadow_rig_panel.py): the casters in a selection, a
    source by name, the selection as sources, and the PNGs a discarded
    preview pass leaves."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="Box", width=2, height=2, depth=2)[0]

    def _sun(self):
        shape = cmds.directionalLight(name="readSunShape")
        return cmds.listRelatives(shape, parent=True, fullPath=True)[0]

    def test_shadow_targets_skip_the_source_and_a_directional_light(self):
        source = ShadowRig.ensure_source("lamp")
        targets = ShadowRig.shadow_targets(
            [f"{self.cube}.f[0]", source, self._sun()], ["lamp"]
        )
        self.assertEqual(targets, cmds.ls(self.cube, long=True))

    def test_shadow_targets_refuse_saying_why(self):
        from mayatk.core_utils.preview import OperationError

        ShadowRig.ensure_source("lamp")
        with self.assertRaises(OperationError) as ctx:
            ShadowRig.shadow_targets(["lamp"], ["lamp"])
        self.assertTrue(any("shadow source itself" in c for c in ctx.exception.causes))
        loc = cmds.spaceLocator(name="not_a_mesh")[0]
        with self.assertRaises(OperationError) as ctx:
            ShadowRig.shadow_targets([loc], ["lamp"], recursive=False)
        causes = " ".join(ctx.exception.causes)
        self.assertIn("not_a_mesh", causes)
        self.assertIn("Include Children is off", causes)

    def test_find_source_resolves_a_name_or_nothing(self):
        self.assertIsNone(ShadowRig.find_source("lamp"))
        source = cmds.ls(ShadowRig.ensure_source("lamp"), long=True)[0]
        self.assertEqual(ShadowRig.find_source("lamp"), source)
        shape = cmds.listRelatives(source, shapes=True, fullPath=True)[0]
        self.assertEqual(ShadowRig.find_source(shape), source)  # a shape: its transform

    def test_source_selection_reads_objects_or_a_fixtures_faces(self):
        sun = self._sun()
        cmds.select(sun, replace=True)
        self.assertEqual(ShadowRig.source_selection(), ([sun], []))
        cmds.select(cmds.listRelatives(sun, shapes=True, fullPath=True), replace=True)
        self.assertEqual(ShadowRig.source_selection(), ([sun], []))
        cmds.select(f"{self.cube}.f[3]", replace=True)
        names, fixtures = ShadowRig.source_selection()
        self.assertEqual(names, [])
        self.assertEqual(len(fixtures), 1)
        self.assertTrue(fixtures[0].endswith(".f[3]"), fixtures)

    def test_delete_orphaned_textures_spares_what_a_plane_uses(self):
        rig = ShadowRig.create([self.cube], light_pos=(5, 10, 5), texture_res=32)
        self.addCleanup(ShadowRig.delete_rigs, None, True)
        live = rig.texture_path
        folder = os.path.dirname(live)
        stray = os.path.join(folder, "stray_shadow.png")
        theirs = os.path.join(folder, "theirs_shadow.png")
        for path in (stray, theirs):
            with open(path, "wb") as fh:
                fh.write(b"png")
        ShadowRig._written().stamp([stray])
        missing = os.path.join(folder, "gone_shadow.png")
        with self.assertLogs(ShadowRig.logger, "WARNING") as said:
            removed = ShadowRig.delete_orphaned_textures(
                [live, stray, missing, None, stray, theirs]
            )
        self.assertEqual(removed, [stray])
        self.assertTrue(os.path.exists(live))
        self.assertFalse(os.path.exists(stray))
        self.assertTrue(os.path.exists(theirs), "one this scene did not write")
        self.assertIn("theirs_shadow.png", said.output[0])

    def test_a_reopened_rule_relative_link_reads_absolute(self):
        """A ``.ma`` can store the silhouette's path relative to the project's
        sourceImages rule -- the form Normalize Paths wrote in late 2026-08 --
        and Maya hands that one back as stored when the scene opens (a
        root-relative one it expands; a live set absolutizes). Every reader of
        the plane's map opens, writes or deletes the file, so the plane's path
        is the one Maya resolves, never one the process's working folder would.
        Added: 2026-12-03"""
        import re

        rig = ShadowRig.create([self.cube], light_pos=(5, 10, 5), texture_res=32)
        self.addCleanup(ShadowRig.delete_rigs, None, True)
        live = os.path.normcase(os.path.normpath(rig.texture_path))
        root = cmds.workspace(query=True, rootDirectory=True)
        rule = os.path.join(root, cmds.workspace(fileRuleEntry="sourceImages"))
        try:
            relative = os.path.relpath(rig.texture_path, rule).replace("\\", "/")
        except ValueError:  # another drive: no relative form to store
            self.skipTest("the texture folder is on another drive than the project")
        plane = cmds.ls(rig.shadow_plane, long=True)[0]
        node = ShadowRig._plane_texture_node(plane)
        scene = os.path.join(root, "scenes", "relative_link.ma")
        os.makedirs(os.path.dirname(scene), exist_ok=True)
        self.addCleanup(lambda: os.path.exists(scene) and os.remove(scene))
        cmds.file(rename=scene)
        cmds.file(save=True, type="mayaAscii", force=True)
        # Maya writes the .ma in the system code page: latin-1 keeps every byte.
        with open(scene, encoding="latin-1") as fh:
            text = fh.read()
        stored = [
            m
            for m in re.finditer(r'(setAttr "\.ftn" -type "string" ")([^"]+)"', text)
            if os.path.normcase(os.path.normpath(m.group(2))) == live
        ]
        self.assertEqual(len(stored), 1, "the plane's file node stores its path once")
        start, end = stored[0].span(2)
        with open(scene, "w", encoding="latin-1", newline="") as fh:
            fh.write(text[:start] + relative + text[end:])
        cmds.file(scene, open=True, force=True)
        self.assertEqual(
            cmds.getAttr(f"{node}.fileTextureName"), relative, "Maya keeps the stored form"
        )
        got = ShadowRig._plane_texture_path(plane)
        self.assertEqual(os.path.normcase(os.path.normpath(got)), live, got)
        self.assertEqual(ShadowRig.delete_orphaned_textures([live]), [], "it is in use")
        self.assertTrue(os.path.exists(live))

    def test_a_rebake_whose_atlas_is_gone_draws_it_again(self):
        """With every plane's tile. Bug: a warning, and the planes went on
        showing nothing. Fixed: 2026-12-24"""
        other = cmds.polyCube(name="Crate", width=1, height=1, depth=1)[0]
        cmds.setAttr(f"{other}.translateX", 4.0)
        rigs = ShadowRig.create_per_object(
            [self.cube, other], ["shadow_source"], texture_res=32
        )
        self.addCleanup(ShadowRig.delete_rigs, None, True)
        atlas = ShadowRig.pack_atlas([r.shadow_plane for r in rigs])["projected"]
        box, crate = (rig.shadow_plane for rig in rigs)

        def assert_drawn(path):
            self.assertEqual(ShadowRig.refresh_silhouette([box]), [box])
            self.assertEqual({ShadowRig._atlases(p)["projected"] for p in (box, crate)}, {path})
            image = ShadowRig.HOST.read_png(path)
            for plane in (box, crate):
                own = ShadowRig.HOST.read_png(ShadowRig._plane_texture_path(plane))
                rect = ShadowAtlas.KINDS["projected"].pixels_of(ShadowRig._stamps(plane))
                self.assertTrue((image[rect[0] : rect[1], rect[2] : rect[3]] == own).all(), plane)

        os.remove(atlas)
        cmds.setAttr("shadow_source.translateX", -6.0)
        assert_drawn(atlas)
        # There, but no image: another's file, so it stays and the scene draws its
        # own. Bug: the Recalculate stopped half done. Fixed: 2026-12-23
        with open(atlas, "wb") as f:
            f.write(b"no image")
        with self.assertLogs(ShadowRig.logger, level="WARNING") as caught:
            assert_drawn(atlas.replace("_projected", "_1_projected"))
        self.assertIn(os.path.basename(atlas), " ".join(caught.output))
        with open(atlas, "rb") as f:
            self.assertEqual(f.read(), b"no image")

    def test_a_map_the_delete_cannot_remove_is_named(self):
        """Deleting a rig with its maps leaves one it cannot remove (held open
        elsewhere, read-only) on disk, and says which, where it passed in
        silence. Added: 2026-12-03"""
        from unittest import mock

        rig = ShadowRig.create([self.cube], light_pos=(5, 10, 5), texture_res=32)
        self.addCleanup(ShadowRig.delete_rigs, None, True)
        held = PermissionError(13, "in use")
        with mock.patch("os.remove", side_effect=held):
            with self.assertLogs(ShadowRig.logger, level="WARNING") as caught:
                ShadowRig.delete_rigs([rig.shadow_plane], True)
        self.assertTrue(os.path.exists(rig.texture_path))
        self.assertIn(os.path.basename(rig.texture_path), " ".join(caught.output))


class TestTheFadeNeverShips(_ShadowCase):
    """A live shadow rig through the Scene Exporter: the plane's placement
    may ship keyed (its documented FBX export), its fade never -- every
    reader evaluates it from the record (shadows v3) -- with or without
    shots. The preview fade is a lookdev aid on the plane's material
    (``<plane>_fade``), composed over the plane's own ``opacity``, which
    stays the authored value: driven by the preview, the bake that every
    write with a take makes keyed it (``opacity.opacity`` in every take) and
    a reader playing it faded twice. A rig from before the fade node keeps its
    fade there, and ships it as it stands (``test_fbx_export_preparers``).
    Added: 2026-11-08"""

    PLACEMENT = ("Lcl Translation", "Lcl Rotation", "Lcl Scaling")

    def _scene(self):
        cmds.currentUnit(time="film")
        cmds.playbackOptions(minTime=1, maxTime=48, animationStartTime=1, animationEndTime=48)
        cmds.currentTime(1)
        cube = cmds.polyCube(name="Box", width=2, height=2, depth=2)[0]
        cmds.move(0, 1, 0, cube)
        rig = ShadowRig.create([cube], light_pos=(-6, 4, 3), texture_res=32)
        self.addCleanup(
            lambda: rig.texture_path and os.path.exists(rig.texture_path) and os.remove(rig.texture_path)
        )
        for frame, x in ((1, -6.0), (48, 6.0)):
            cmds.setKeyframe(rig.light, attribute="translateX", time=frame, value=x)
        return cube, rig

    def _export(self, rig, cube, shots):
        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        try:
            cmds.loadPlugin("fbxmaya", quiet=True)
        except RuntimeError:
            self.skipTest("FBX plugin not available")
        store = ShotStore()
        ShotStore.set_active(store)
        self.addCleanup(ShotStore.clear_active)
        if shots:
            store.define_shot("Sweep", 1, 48, objects=[rig.light])
        artifacts = ptk.TempArtifacts("shadow_fade_export", policy="scoped")
        self.addCleanup(artifacts.cleanup)
        out = artifacts.dir_path()
        exporter = SceneExporter(log_level="WARNING")
        exporter.confirm = lambda question: False
        name = "shots" if shots else "shotless"
        self.assertTrue(
            exporter.perform_export(
                export_dir=out,
                objects=[cube, rig.light, rig.group],
                output_name=name,
                tasks={"export_data_node": True, "smart_bake": True},
            )
        )
        fbx = ptk.FbxFile.load(
            os.path.join(out, f"{name}.fbx"),
            decode_arrays=("KeyTime",),
            raw_payloads=False,
        )
        leaf = rig.shadow_plane.split("|")[-1]
        return {
            take: {(prop, channel) for node, prop, channel in curves if node == leaf}
            for take, curves in fbx.take_curves().items()
        }

    def test_the_planes_placement_ships_and_its_fade_never(self):
        for shots in (False, True):
            with self.subTest(shots=shots):
                cmds.file(new=True, force=True)
                cube, rig = self._scene()
                plane = rig.shadow_plane
                takes = self._export(rig, cube, shots)
                self.assertEqual(len(takes), 1, takes)
                (channels,) = takes.values()
                self.assertTrue(
                    {prop for prop, _c in channels} & set(self.PLACEMENT),
                    f"the placement ships keyed: {sorted(channels)}",
                )
                shipped_fade = sorted(
                    (prop, c) for prop, c in channels if prop not in self.PLACEMENT
                )
                self.assertEqual(shipped_fade, [], "no fade or visibility channel ships")
                # The preview still fades, on the material, over the authored value.
                self.assertFalse(
                    cmds.listConnections(
                        f"{plane}.{ShadowRig.OPACITY_ATTR}", source=True, destination=False
                    ),
                    "the plane's opacity is the authored value, not the preview",
                )
                fades = []
                for frame in (1, 24, 48):
                    cmds.currentTime(frame)
                    fades.append(ShadowRig.viewport_fade(plane))
                self.assertGreater(max(fades) - min(fades), 1e-3, "the preview fades")


class TestAnExportStagesTheSilhouette(_ShadowCase):
    """Bug: an export that ships copies of the scene's textures (Optimize Textures, a Texture
    File Type, two files of one name) points a plane's material at a copy in a folder of its
    own, and the horizon map and the atlas were looked for there. A map was baked again for
    the file, a packed plane left its atlas, an unchanged silhouette was said to be out of
    date, and a plane whose targets were gone was left out. Fixed: 2026-12-26"""

    def setUp(self):
        super().setUp()
        try:
            cmds.loadPlugin("fbxmaya", quiet=True)
        except RuntimeError:
            self.skipTest("FBX plugin not available")
        self.store = ptk.TempArtifacts("ship", policy="scoped")  # short: a path has a limit
        self.addCleanup(self.store.cleanup)

    def _build(self, *names, width=2):
        """A horizon rig on a cube of each of *names*: their planes."""
        planes = []
        for x, name in enumerate(names):
            cube = cmds.polyCube(name=name, width=width, height=2, depth=2)[0]
            cmds.move(6 * x, 1, 0, cube)
            options = dict(texture_res=256, rig_type="horizon", horizon_size=16, horizon_spans=2)
            planes.append(ShadowRig.create([cube], light_pos=(5, 10, 5), **options).shadow_plane)
        return planes

    def _ship(self, **tasks):
        """Export the scene as an FBX and a GLB of it.

        Returns:
            ``({plane: (what its block names, in the files' pixels)}, the names of the images
            in the FBX, what was said of shadows)``.
        """
        from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter

        exporter, out = SceneExporter(log_level="WARNING"), self.store.dir_path()
        exporter.confirm, self.out = lambda question: False, out
        tops = [
            node
            for node in cmds.ls(assemblies=True, long=True)
            if not cmds.listRelatives(node, children=True, type="camera")
        ]
        tasks = {"export_data_node": True, "output_format": "fbx_glb", **tasks}
        with (
            self.assertLogs(ShadowRig.logger, "WARNING") as rig,
            self.assertLogs(exporter.logger, "WARNING") as run,
        ):
            ShadowRig.logger.warning("a line at least")
            exporter.logger.warning("a line at least")
            self.assertTrue(
                exporter.perform_export(export_dir=out, objects=tops, output_name="ship", tasks=tasks)
            )
        said = {line.partition(":")[2].partition(":")[2] for line in (*rig.output, *run.output)}
        said = sorted(line for line in said if "hadow" in line)
        fbx, inside = f"{out}/ship.fbx", f"{out}/inside"
        os.makedirs(inside)
        ptk.FbxMedia.extract(fbx, inside)
        by_name = ptk.SceneRecords.SHADOWS.without_ids  # each file draws its own ids
        record = by_name(ptk.FbxMedia.record(fbx, "shadows"))
        glb = ptk.GlbReader.load(f"{out}/ship.glb").gltf
        self.assertEqual(by_name(ptk.MeshConvert.glb_record(glb, ptk.SceneRecords.SHADOWS)), record)
        carried = {view.get("name") for view in glb["bufferViews"]}
        shipped = {}
        for block in record["planes"]:
            atlas = block["silhouette"].get("atlas") or block["silhouette"]
            self.assertLessEqual({block["horizon"]["texture"], atlas["texture"]}, carried)
            shipped[block["name"]] = (
                block["horizon"].get("rect"),
                ShadowRig.HOST.read_png(os.path.join(inside, block["horizon"]["texture"])),
                os.path.isfile(os.path.join(inside, atlas["texture"])),
            )
        return shipped, sorted(os.listdir(inside)), said

    def _assert_ships_what_the_scene_reads(self, planes, shipped):
        self.assertEqual(len(shipped), len(planes))
        for plane in planes:
            _rect, pixels, shows = shipped[plane.rpartition("|")[2]]
            reads = ShadowRig._reads(plane)
            tile = ShadowAtlas.KINDS["horizon"]
            own = ShadowRig.HOST.read_png(reads[tile.atlas if tile.atlas in reads else tile.texture])
            self.assertTrue(np.array_equal(pixels, own), plane)
            self.assertTrue(shows, plane)

    def test_what_an_export_ships_of_a_rig_does_not_depend_on_it(self):
        ways = {
            "optimized": {"optimize_textures": True},
            "another file type": {"optimize_textures": True, "texture_file_type": "tga"},
            "a template": {"convert_textures": "glTF 2.0", "optimize_textures": "glTF 2.0"},
        }
        for packed in (False, True):
            for gone in (False, True):
                cmds.file(new=True, force=True)
                planes = self._build("Box", "Crate")
                if packed:
                    ShadowRig.pack_atlas()
                if gone:
                    cmds.delete("Box", "Crate")
                paths = {plane: ShadowRig.HOST.bound_map(plane) for plane in planes}
                plain, media, said = self._ship()
                self.assertEqual(any("could not be re-baked" in line for line in said), gone, said)
                self.assertEqual(len(said) > 0, gone, said)
                self._assert_ships_what_the_scene_reads(planes, plain)
                for way, tasks in ways.items():
                    with self.subTest(way, packed=packed, targets_gone=gone):
                        shipped, names, told = self._ship(**tasks)
                        self.assertEqual(told, said)
                        self.assertEqual(
                            [name.rpartition(".")[0] for name in names],
                            [name.rpartition(".")[0] for name in media],
                        )
                        self._assert_ships_what_the_scene_reads(planes, shipped)
                        self.assertEqual({k: v[0] for k, v in shipped.items()}, {k: v[0] for k, v in plain.items()})
                        self.assertEqual({p: ShadowRig.HOST.bound_map(p) for p in planes}, paths)

    def test_a_referenced_rig_whose_silhouette_has_the_scenes_names(self):
        """Its silhouette ships under a name of its own, and so does the map beside it."""
        root = self.store.dir_path().replace("\\", "/")
        was = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, was, openWorkspace=True)
        for project, width in (("first", 5), ("second", 2)):
            os.makedirs(f"{root}/{project}/sourceimages")
            cmds.workspace(f"{root}/{project}", openWorkspace=True)
            cmds.workspace(fileRule=("sourceImages", "sourceimages"))
            cmds.file(new=True, force=True)
            self._build("Box", width=width)
            cmds.file(rename=f"{root}/{project}/box.ma")
            cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(f"{root}/first/box.ma", reference=True, namespace="ref")
        for gone in (False, True):
            if gone:
                cmds.delete("Box")
            planes = ShadowRig.find_shadow_planes()
            self.assertEqual(len(planes), 2)
            for way, tasks in (("plain", {}), ("optimized", {"optimize_textures": True})):
                with self.subTest(way, targets_gone=gone):
                    shipped, names, said = self._ship(**tasks)
                    self.assertEqual([line for line in said if "re-baked" not in line], [])
                    self._assert_ships_what_the_scene_reads(planes, shipped)
                    self.assertEqual(len([n for n in names if n.endswith("_horizon.png")]), 2, names)

    def test_a_referenced_packed_rig_ships_its_own_atlas(self):
        """Bug: one of the name that lies in the scene's project, another scene's, shipped for
        it beside a rig of the scene's own on an object of the same name: each project holds a
        name the other's rig reads, so no order of folders finds both. Fixed: 2026-12-26"""
        root = self.store.dir_path().replace("\\", "/")
        was = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, was, openWorkspace=True)
        for project in ("theirs", "ours"):
            os.makedirs(f"{root}/{project}/sourceimages")
            cmds.workspace(f"{root}/{project}", openWorkspace=True)
            cmds.workspace(fileRule=("sourceImages", "sourceimages"))
            cmds.file(new=True, force=True)
            self._build("Box")
            if project == "theirs":
                ShadowRig.pack_atlas()
            cmds.file(rename=f"{root}/{project}/box.ma")
            cmds.file(save=True, type="mayaAscii", force=True)
        for kind in ShadowAtlas.KINDS:
            pixels = np.zeros((16, 16, 4), np.uint8)
            ShadowRig.HOST.save_png(f"{root}/ours/sourceimages/shadow_atlas_{kind}.png", pixels, "theirs")
        cmds.file(f"{root}/theirs/box.ma", reference=True, namespace="ref")
        planes = ShadowRig.find_shadow_planes()
        shipped, _names, _said = self._ship()
        self._assert_ships_what_the_scene_reads(planes, shipped)

    def test_an_ordinary_texture_called_as_an_image_of_the_rig_ships_beside_it(self):
        """Bug: only what the planes show claimed a name, so the texture of another folder
        shipped in the place of the rig's horizon map or atlas. Fixed: 2026-12-26"""
        for packed in (False, True):
            with self.subTest(packed=packed):
                cmds.file(new=True, force=True)
                planes = self._build("Box")
                if packed:
                    ShadowRig.pack_atlas()
                elsewhere = f"{self.store.dir_path()}/elsewhere".replace("\\", "/")
                os.makedirs(elsewhere)
                ordinary = {}
                for k, path in enumerate(sorted(set(ShadowRig._reads(planes[0]).values()))):
                    image = f"{elsewhere}/{os.path.basename(path)}"
                    ShadowRig.HOST.save_png(image, np.full((4, 4, 4), 40 * k + 9, np.uint8), f"other{k}")
                    crate = cmds.polyCube(name=f"Crate{k}")[0]
                    cmds.move(0, 0, 9 + 3 * k, crate)
                    shader = cmds.shadingNode("lambert", asShader=True, name=f"Crate{k}_mat")
                    texture = cmds.shadingNode("file", asTexture=True, name=f"Crate{k}_file")
                    cmds.setAttr(f"{texture}.fileTextureName", image, type="string")
                    cmds.connectAttr(f"{texture}.outColor", f"{shader}.color")
                    group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
                    cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
                    cmds.sets(crate, edit=True, forceElement=group)
                    ordinary[crate] = image
                self.assertGreater(len(ordinary), 1)
                shipped, names, said = self._ship()
                self.assertEqual(said, [])
                self._assert_ships_what_the_scene_reads(planes, shipped)
                with ptk.MeshConvert.open_glb(f"{self.out}/ship.glb") as edit:
                    for node in (n for n in edit.gltf["nodes"] if n.get("name") in ordinary):
                        worn = edit.gltf["meshes"][node["mesh"]]["primitives"][0]["material"]
                        shown = edit.gltf["materials"][worn]["pbrMetallicRoughness"]["baseColorTexture"]
                        source = edit.gltf["textures"][shown["index"]]["source"]
                        with open(ordinary[node["name"]], "rb") as file:
                            self.assertEqual(edit.image_bytes(edit.gltf["images"][source]), file.read(), names)

    def test_a_plane_hidden_by_a_key_ships_hidden(self):
        """Bug: a GLB had no gate where the bake scales the plane, so every viewer drew it.
        Fixed: 2026-12-26"""
        cmds.playbackOptions(minTime=1, maxTime=30, animationStartTime=1, animationEndTime=30)
        (plane,) = self._build("Box")
        for frame, x, shown in ((1, 5, 1), (15, 0, 0), (30, -5, 0)):
            cmds.setKeyframe("shadow_source", attribute="translateX", time=frame, value=x)
            cmds.setKeyframe(plane, attribute="visibility", time=frame, value=shown)
        cmds.currentTime(1)
        for bakes in (False, True):
            with self.subTest(smart_bake=bakes):
                self._ship(smart_bake=bakes)
                record = ptk.FbxMedia.record(f"{self.out}/ship.fbx", "render_effects")
                keys = {curve["channel"]: curve["keys"] for curve in record["curves"]}
                self.assertEqual({key[1] for key in keys["visibility"]}, {0, 1})
                played = ptk.GlbReader.load(f"{self.out}/ship.glb")
                early, late = (played.sample(0, plane.rpartition("|")[2], "scale", at) for at in (0.2, 0.9))
                self.assertGreater(min(map(abs, early)), 0.01)
                self.assertEqual(max(map(abs, late)), 0)


class TestAuthoredFadeKeys(_ShadowCase):
    """Bug: an artist's keyed ``opacity`` or ``visibility`` on a shadow plane
    was taken for a bake's -- Unbake and Set Source deleted every curve on
    both (and showed the plane), every export deleted a baked plane's keyed
    opacity as a version 2 bake's fade, and Set Intensity rescaled it. A v2
    bake is a plane with no fade node, which every rig since has; keys on
    any other are authored and stay. Added: 2026-11-08."""

    OPACITY = ((1, 1.0), (2, 0.25), (3, 0.75))
    VISIBILITY = ((1, 1.0), (2, 0.0), (3, 1.0))

    def setUp(self):
        super().setUp()
        cmds.playbackOptions(min=1, max=3)
        self.cube = cmds.polyCube(name="KeyBox", width=2, height=2, depth=2)[0]
        self.rig = self._rig(self.cube)
        self.plane = self.rig.shadow_plane

    def _rig(self, target, **kwargs):
        rig = ShadowRig.create([target], light_pos=(5, 10, 5), texture_res=32, **kwargs)
        for path in (rig.texture_path, rig.horizon_path):
            if path:
                self.addCleanup(lambda p=path: os.path.exists(p) and os.remove(p))
        return rig

    def _key(self, plane=None):
        plane = plane or self.plane
        for t, v in self.OPACITY:
            cmds.setKeyframe(plane, attribute="opacity", time=t, value=v)
        for t, v in self.VISIBILITY:
            cmds.setKeyframe(plane, attribute="visibility", time=t, value=v)

    def _values(self, plane, attr):
        return [
            round(v, 5)
            for v in cmds.keyframe(f"{plane}.{attr}", query=True, valueChange=True) or []
        ]

    def assertKeysKept(self, plane=None):
        plane = plane or self.plane
        for attr, keys in (("opacity", self.OPACITY), ("visibility", self.VISIBILITY)):
            with self.subTest(attr=attr):
                self.assertEqual(self._values(plane, attr), [v for _t, v in keys])

    def test_unbake_keeps_them(self):
        self.rig.bake(1, 3)
        self._key()
        self.assertEqual(ShadowRig.unbake_planes([self.plane]), [self.plane])
        self.assertTrue(ShadowRig.plane_is_live(self.plane))
        self.assertKeysKept()

    def test_set_source_keeps_them(self):
        self.rig.bake(1, 3)
        self._key()
        self.rig.set_source("shadow_source", size=32)
        self.assertTrue(ShadowRig.plane_is_live(self.plane))
        self.assertKeysKept()

    def test_an_export_keeps_them(self):
        from mayatk.env_utils.fbx_utils import FbxUtils

        self.rig.bake(1, 3)
        self._key()
        with FbxUtils.export_prepared(FbxUtils.export_context()):
            self.assertTrue(self._driven(self.plane), "an artist's keys ship")
        self.assertKeysKept()

    def test_set_intensity_leaves_them(self):
        self._key()
        ShadowRig.set_intensity([self.plane], 0.5)
        self.assertKeysKept()

    def test_a_v2_bakes_fade_is_still_cleared_by_unbake(self):
        """The v2 case the rule keeps: a plane with no fade node, its fade
        keyed -- Unbake clears it and the plane draws the live preview over an
        authored opacity of 1."""
        self.rig.bake(1, 3)
        _drop_fade_node(self.plane)
        self._key()
        cmds.setKeyframe(self.plane, attribute="opacity", time=2, value=0)
        ShadowRig.unbake_planes([self.plane])
        for attr in ("opacity", "visibility"):
            with self.subTest(attr=attr):
                self.assertEqual(self._values(self.plane, attr), [])
        self.assertTrue(cmds.getAttr(f"{self.plane}.visibility"))
        self.assertIsNotNone(ShadowRig._fade_node(self.plane))
        self.assertEqual(cmds.getAttr(f"{self.plane}.opacity"), 1.0)

    # {fade: (first frame, the opacity each frame, the visibility keys)}, as
    # mayatk 0.31.0 baked them (0.14.14 the same). The rule kept its last full
    # key before a run of zeros and the first after it, and the range's ends
    # where the shadow never was full.
    BAKED = {
        "in": (1, (0, 0, 0.25, 0.5, 0.75, 1, 1, 1), ((1, 0), (2, 0), (6, 1))),
        "in, never full": (1, (0, 0, 0.063, 0.167, 0.314, 0.511, 0.511, 0.511), ((1, 0), (2, 0), (8, 1))),
        "out": (1, (1, 1, 1, 0.75, 0.5, 0.25, 0, 0, 0, 0), ((1, 1), (3, 1), (7, 0), (10, 0))),
        "in and out": (
            1, (0, 0.167, 0.583, 1, 1, 1, 0.583, 0.167, 0, 0), ((1, 0), (4, 1), (6, 1), (9, 0), (10, 0)),
        ),
        "in and out, never full": (
            1, (0, 0.038, 0.211, 0.511, 0.511, 0.511, 0.211, 0.038, 0, 0), ((1, 0), (9, 0), (10, 1)),
        ),
        "out and in": (1, (1, 1, 0.583, 0.167, 0, 0, 0.167, 0.583, 1, 1), ((1, 1), (2, 1), (5, 0), (6, 0), (9, 1))),
        "partly back": (
            1, (1, 0.375, 0, 0.125, 0.5, 0.125, 0, 0.375, 1, 1), ((1, 1), (3, 0), (7, 0), (9, 1)),
        ),
        "never gone": (1, (1, 0.875, 0.75, 0.625, 0.5, 0.625, 0.75, 0.875, 1), ((1, 1),)),
        "never shown": (1, (0, 0, 0, 0, 0), ((1, 0), (5, 0))),
        "a key short of gone": (
            35, (0.511, 0.235, 0.0047, 0, 0, 0.0047, 0.235, 0.511), ((35, 1), (38, 0), (39, 0), (42, 1)),
        ),
        "a peak short of full": (1, (0.9, 0.9985, 0.9993, 0.5, 0, 0), ((1, 1), (3, 1), (5, 0), (6, 0))),
        "another range": (38, (0, 0, 0, 0.167, 0.583, 1, 1, 1), ((38, 0), (40, 0), (43, 1))),
    }

    def _baked_by_v2(self, fade):
        first, opacity, visibility = self.BAKED[fade]
        cmds.cutKey(self.plane, attribute=("opacity", "visibility"), clear=True)
        for i, value in enumerate(opacity):
            cmds.setKeyframe(self.plane, attribute="opacity", time=first + i, value=value)
        for time, value in visibility:
            cmds.setKeyframe(
                self.plane, attribute="visibility", time=time, value=value,
                inTangentType="stepnext", outTangentType="step",
            )
        return cmds.ls(self.plane, long=True)[0]

    def test_an_old_bakes_visibility_is_told_from_a_persons(self):
        """Bug: every ``visibility`` key on a plane a version 2 bake faded was
        taken for the bake's mirror, so a person's was neither shipped nor
        kept by Unbake. The mirror is that bake's rule over its ``opacity``
        keys, run again. Added: 2026-12-25"""
        self.rig.bake(1, 3)
        _drop_fade_node(self.plane)
        both, fade_alone = ("opacity", "visibility"), ("opacity",)
        for fade in self.BAKED:
            plane = self._baked_by_v2(fade)
            with self.subTest(fade=fade):
                self.assertEqual(ShadowRig.stated_fades(), {plane: both}, "as baked")
            for what, edit in (
                ("retimed with its fade", lambda: cmds.scaleKey(plugs, timeScale=1.5, timePivot=7)),
                ("Set Intensity 0.2", lambda: ShadowRig.set_intensity([plane], 0.2)),
                ("then full", lambda: ShadowRig.set_intensity([plane], 1.0)),
            ):
                plugs = [f"{plane}.{channel}" for channel in both]
                edit()
                with self.subTest(fade=fade, then=what):
                    self.assertEqual(ShadowRig.stated_fades(), {plane: both})
            first = self.BAKED[fade][0]
            for what, keys in (
                ("a switch of the person's between", ((first + 2.2, 0), (first + 2.4, 1), (first + 2.6, 0))),
                ("the person's keys alone", None),
            ):
                self._baked_by_v2(fade)
                if keys is None:
                    cmds.cutKey(plane, attribute="visibility", clear=True)
                    keys = ((first, 1), (first + 1, 0), (first + 3, 1))
                for time, value in keys:
                    cmds.setKeyframe(plane, attribute="visibility", time=time, value=value, outTangentType="step")
                with self.subTest(fade=fade, then=what):
                    self.assertEqual(ShadowRig.stated_fades(), {plane: fade_alone})

    def test_unbake_keeps_a_persons_visibility_beside_an_old_bakes_fade(self):
        """...and clears the fade alone. Added: 2026-12-25"""
        self.rig.bake(1, 3)
        _drop_fade_node(self.plane)
        self._baked_by_v2("in")
        cmds.setKeyframe(self.plane, attribute="visibility", time=7, value=0, outTangentType="step")
        ShadowRig.unbake_planes([self.plane])
        self.assertEqual(self._values(self.plane, "visibility"), [0, 0, 1, 0])
        self.assertEqual(self._values(self.plane, "opacity"), [])

    def test_a_rig_built_before_the_fade_node_bakes_and_unbakes_unsquared(self):
        """Bug: a rig built before the fade node, baked, held its fade (the
        intensity) on the plane's ``opacity`` -- which the exporter reads as
        authored -- and Unbake kept it there under the rebuilt fade, so the
        preview drew the intensity squared. The bake gives it its fade node
        first: the hold lands there, the opacity is 1 again."""
        cmds.setAttr(f"{self.plane}.shadowIntensity", 0.6)
        _drop_fade_node(self.plane)
        self.rig.bake(1, 3)
        node = ShadowRig._fade_node(self.plane)
        self.assertIsNotNone(node)
        self.assertEqual(cmds.getAttr(f"{self.plane}.opacity"), 1.0)
        self.assertAlmostEqual(ShadowRig.viewport_fade(self.plane), 0.6, places=6)
        ShadowRig.unbake_planes([self.plane])
        self.assertEqual(cmds.getAttr(f"{self.plane}.opacity"), 1.0)
        live = cmds.getAttr(f"{node}.input2")
        self.assertAlmostEqual(ShadowRig.viewport_fade(self.plane), live, places=6)

    @staticmethod
    def _driven(plane):
        return bool(cmds.listConnections(f"{plane}.opacity", source=True, destination=False))

    def test_a_failed_horizon_bake_still_builds_a_projected_rig(self):
        """Regression: create() bakes every rig's horizon map inside its
        rollback, so a failed bake aborted a Projected rig that built before
        the map existed. It warns and builds; a Horizon rig, which draws the
        map, still fails and rolls back."""
        from unittest import mock

        cube = cmds.polyCube(name="FailBox", width=2, height=2, depth=2)[0]
        before = len(ShadowRig.find_shadow_planes())
        with mock.patch.object(
            ShadowRig, "bake_horizon", side_effect=ValueError("no mesh")
        ):
            rig = self._rig(cube, source_name="fail_source")
            self.assertTrue(cmds.objExists(rig.shadow_plane))
            self.assertEqual(len(ShadowRig.find_shadow_planes()), before + 1)
            with self.assertRaises(ValueError):
                self._rig(cube, source_name="fail_source2", rig_type="horizon")
        self.assertEqual(len(ShadowRig.find_shadow_planes()), before + 1)

    def test_a_referenced_plane_with_no_map_is_left_out_as_referenced(self):
        """A referenced plane built before shadows v3 has no horizon map. An
        export bakes one for the file alone, so a locked reference, which takes
        no edit, ships whole. One that cannot be baked is left out, and the note
        says why -- it said its targets were gone."""
        for attr in (
            HORIZON_TEXTURE,
            ptk.ShadowRecord.HORIZON_KEY,
            *ptk.ShadowRecord.HORIZON_LAYOUT,
            *ptk.ShadowRecord.HORIZON_EXTENT,
        ):
            if cmds.attributeQuery(attr, node=self.plane, exists=True):
                cmds.deleteAttr(f"{self.plane}.{attr}")
        if self.rig.horizon_path and os.path.exists(self.rig.horizon_path):
            os.remove(self.rig.horizon_path)
        store = ptk.TempArtifacts("shadow_ref_horizon", policy="scoped")
        self.addCleanup(store.cleanup)
        scene = os.path.join(store.dir_path(), "shadow_ref_src.ma")
        cmds.file(rename=scene)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        ref = cmds.file(scene, reference=True, namespace="ref")
        (plane,) = ShadowRig.find_shadow_planes()
        self.assertEqual(ShadowRig.bake_horizon_maps([plane]), [plane])
        horizon = ShadowRig._plane_horizon_path(plane)
        if horizon and os.path.exists(horizon):
            os.remove(horizon)
        cmds.file(ref, removeReference=True)
        cmds.file(new=True, force=True)
        cmds.file(scene, reference=True, namespace="ref", lockReference=True)
        (plane,) = ShadowRig.find_shadow_planes()
        ctx = ptk.ExportContext()
        (shipped,) = ShadowRig.export_record(ctx).payload["planes"]
        self.assertTrue(ptk.MaterialFamilies.packed_file(shipped["horizon"]["texture"]))
        self.assertEqual(ctx.notes, [])
        self.assertIsNone(ShadowRig._plane_horizon_path(plane), "nothing of it changed")
        with unittest.mock.patch.object(ShadowRig, "_baked_map", side_effect=ValueError("no")):
            self.assertIsNone(ShadowRig.export_record(ctx))
        told = [n for n in ctx.notes if "Left out" in n]
        self.assertEqual(len(told), 1, ctx.notes)
        self.assertIn("referenced", told[0])
        self.assertNotIn("targets are gone", told[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
