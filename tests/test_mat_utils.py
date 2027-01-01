# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.mat_utils module

Tests for MatUtils class functionality including:
- Material querying and assignment
- Scene material management
- Material creation
- Material ID operations
- Shading group operations
- File node and texture path operations
"""

import os
import unittest
from unittest import mock
import maya.cmds as cmds
import mayatk as mtk
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils._node_utils import NodeUtils

from base_test import MayaTkTestCase, skipIfBatch


class TestMatUtils(MayaTkTestCase):
    """Comprehensive tests for MatUtils class."""

    def setUp(self):
        """Set up test scene with geometries and materials."""
        super().setUp()
        # Create test geometries
        self.sphere = cmds.polySphere(name="test_sphere")[0]
        self.cube = cmds.polyCube(name="test_cube")[0]

        # Create test materials
        self.lambert1 = cmds.shadingNode("lambert", asShader=True, name="test_lambert1")
        self.lambert2 = cmds.shadingNode("lambert", asShader=True, name="test_lambert2")

        # Create shading groups
        self.sg1 = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="test_sg1"
        )
        cmds.connectAttr(f"{self.lambert1}.outColor", f"{self.sg1}.surfaceShader")

        self.sg2 = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="test_sg2"
        )
        cmds.connectAttr(f"{self.lambert2}.outColor", f"{self.sg2}.surfaceShader")

    def tearDown(self):
        """Clean up test materials and geometry."""
        super().tearDown()

    # -------------------------------------------------------------------------
    # Shading-assignment snapshot / copy (used by Preview's geometry restore)
    # -------------------------------------------------------------------------

    def test_get_shading_assignments_whole_object(self):
        """A single (object-level) material reads back as {sg: None}."""
        cmds.sets(self.cube, edit=True, forceElement=self.sg1)
        self.assertEqual(MatUtils.get_shading_assignments(self.cube), {self.sg1: None})

    def test_get_shading_assignments_per_face(self):
        """A per-face (multi-material) mesh reads back as {sg: [indices]}."""
        cmds.sets(self.cube, edit=True, forceElement=self.sg1)
        cmds.sets(f"{self.cube}.f[1]", edit=True, forceElement=self.sg2)
        data = MatUtils.get_shading_assignments(self.cube)
        self.assertEqual(data.get(self.sg2), [1])
        self.assertCountEqual(data.get(self.sg1), [0, 2, 3, 4, 5])

    def test_get_shading_assignments_reads_only_its_own_path(self):
        """The snapshot is this object's own membership: a mesh sharing the groups
        never leaks in, and each instance path of a shared shape reads its own (the
        Blender bridge's instance replay snapshots per path). The members are
        filtered BEFORE the flatten: flattening a group's scene-wide membership
        cost 0.68 s a snapshot beside 500 split meshes (measured)."""
        shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]
        other = cmds.group(empty=True, name="test_cube_instance")
        cmds.parent(shape, other, add=True, shape=True)
        cmds.sets(f"{self.cube}.f[0:2]", edit=True, forceElement=self.sg1)
        cmds.sets(f"{self.cube}.f[3:5]", edit=True, forceElement=self.sg2)
        cmds.sets(other, edit=True, forceElement=self.sg1)
        cmds.sets(f"{self.sphere}.f[0:9]", edit=True, forceElement=self.sg2)

        got = MatUtils.get_shading_assignments(self.cube)
        self.assertEqual(
            {sg: faces and sorted(faces) for sg, faces in got.items()},
            {self.sg1: [0, 1, 2], self.sg2: [3, 4, 5]},
        )
        self.assertEqual(MatUtils.get_shading_assignments(other), {self.sg1: None})

    def test_get_apply_round_trip(self):
        """Per-face assignments survive a get -> apply onto an identical mesh."""
        cmds.sets(self.cube, edit=True, forceElement=self.sg1)
        cmds.sets(f"{self.cube}.f[1]", edit=True, forceElement=self.sg2)
        snap = MatUtils.get_shading_assignments(self.cube)
        target = cmds.polyCube(name="copy_target")[0]
        MatUtils.apply_shading_assignments(target, snap)
        self.assertEqual(MatUtils.get_shading_assignments(target), snap)

    def test_apply_base_coats_uncovered_faces(self):
        """Faces beyond the snapshot (e.g. a bevel's new faces) are base-coated
        with the dominant material rather than left unshaded."""
        # Snapshot from a 6-face cube, applied to a 12-face target: the extra
        # faces must still land on a shading group (no unshaded/green faces).
        cmds.sets(self.cube, edit=True, forceElement=self.sg1)
        cmds.sets(f"{self.cube}.f[1]", edit=True, forceElement=self.sg2)
        snap = MatUtils.get_shading_assignments(self.cube)

        target = cmds.polyCube(name="base_target", sx=2, sy=2)[0]  # >6 faces
        total = cmds.polyEvaluate(target, face=True)
        MatUtils.apply_shading_assignments(target, snap)

        tshape = cmds.listRelatives(target, shapes=True, noIntermediate=True)[0]
        owners = (
            {target, tshape}
            | set(cmds.ls(target, long=True) or [])
            | set(cmds.ls(tshape, long=True) or [])
        )
        covered = set()
        for sg in cmds.ls(type="shadingEngine"):
            for m in (
                cmds.ls(cmds.sets(sg, q=True) or [], long=True, flatten=True) or []
            ):
                if m.split(".f[")[0] in owners:
                    if ".f[" in m:
                        covered.add(int(m.split(".f[")[1].rstrip("]")))
                    else:
                        covered.update(range(total))
        self.assertEqual(len(covered), total, "apply left faces unshaded")

    # -------------------------------------------------------------------------
    # Material Query Tests
    # -------------------------------------------------------------------------

    def test_get_mats_from_object(self):
        """Test getting materials assigned to an object."""
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        mats = MatUtils.get_mats(self.sphere)
        self.assertIn(self.lambert1, mats)

    def test_get_mats_from_face(self):
        """Test getting materials from a face component."""
        # Assign to face explicitly to ensure component-level assignment is tested
        cmds.sets(f"{self.sphere}.f[0]", edit=True, forceElement=self.sg1)
        face = f"{self.sphere}.f[0]"
        face_mats = MatUtils.get_mats(face)
        self.assertIn(self.lambert1, face_mats)

    def test_get_mats_from_group_root(self):
        """A group root resolves the materials of the geometry beneath it.

        Reported against a production module scene whose meshes sit three
        transforms deep (``|STATIC|SOURCE|WALLS|WALL_A``): selecting any group
        in the Outliner resolved zero materials, so the Material Converter
        reported "No supported materials found in the selection".
        """
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        inner = cmds.group(self.sphere, name="inner_grp")
        outer = cmds.group(inner, name="outer_grp")

        self.assertIn(self.lambert1, MatUtils.get_mats(inner))
        self.assertIn(
            self.lambert1,
            MatUtils.get_mats(outer),
            "Nested group root must descend past intermediate groups.",
        )

    def test_get_mats_group_does_not_leak_sibling_materials(self):
        """Descending is scoped to the group — a sibling's material stays out."""
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        cmds.sets(self.cube, edit=True, forceElement=self.sg2)
        grp = cmds.group(self.sphere, name="scoped_grp")

        mats = MatUtils.get_mats(grp)
        self.assertIn(self.lambert1, mats)
        self.assertNotIn(self.lambert2, mats)

    def test_get_mats_group_descent_keeps_non_surface_shapes(self):
        """Descent must accept any shaded shape, not just surfaces.

        A ``fluidShape`` takes a shading engine (measured) but is not in
        ``NodeUtils.SURFACE_TYPES`` -- filtering the descent by surface type
        made a group pick narrower than picking the transform directly.
        """
        fluid = cmds.createNode("fluidShape", name="test_fluidShape")
        fluid_xform = cmds.listRelatives(fluid, parent=True, fullPath=True)[0]
        grp = cmds.group(fluid_xform, name="fluid_grp")
        cmds.sets(fluid, edit=True, forceElement=self.sg1)

        self.assertIn(
            self.lambert1,
            MatUtils.get_mats(grp),
            "Group descent dropped a shaded non-surface shape.",
        )

    def test_get_mats_shape_owner_ignores_descendants(self):
        """A transform carrying its own shape contributes only that shape.

        Parenting geometry under geometry is legal; the parent must not pick up
        its child's material, which is why the descent is gated on the node
        having no shape of its own.
        """
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        cmds.sets(self.cube, edit=True, forceElement=self.sg2)
        cmds.parent(self.cube, self.sphere)

        mats = MatUtils.get_mats(self.sphere)
        self.assertIn(self.lambert1, mats)
        self.assertNotIn(self.lambert2, mats)

    def test_get_mats_with_no_assignment(self):
        """Test getting materials from object with only default material."""
        # Cube has initialShadingGroup by default
        mats = MatUtils.get_mats(self.cube)
        self.assertTrue(len(mats) > 0)
        # Production returns strings; verify it is a shader-graph node.
        self.assertTrue(cmds.objExists(mats[0]))

    def test_get_mats_returns_materials_in_discovery_order(self):
        """The list follows the objects' order, not a set's.

        A set iterates in the process's string-hash order, so the scene
        exporter's per-material texture pass -- which walks this list -- built
        its packed ORM maps in a different order every run, and a production
        GLB shipped the same 54 images in a different order each export.
        Added: 2026-09-12
        """
        names = [f"order_mat_{c}" for c in "qzbmxahdkwrc"]  # not sorted either
        objects = []
        for name in names:
            mat = cmds.shadingNode("lambert", asShader=True, name=name)
            sg = cmds.sets(
                renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
            )
            cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader")
            geo = cmds.polyCube(name=f"{name}_geo")[0]
            cmds.sets(geo, edit=True, forceElement=sg)
            objects.append(geo)

        self.assertEqual(MatUtils.get_mats(objects), names)
        self.assertEqual(MatUtils.get_mats(objects[::-1]), names[::-1])

    def test_get_scene_mats(self):
        """Test getting all materials in the scene."""
        scene_mats = MatUtils.get_scene_mats()
        self.assertIn(self.lambert1, scene_mats)
        self.assertIn(self.lambert2, scene_mats)

        # Test filtering
        filtered_mats = MatUtils.get_scene_mats(inc=["*lambert1*"])
        self.assertIn(self.lambert1, filtered_mats)
        self.assertNotIn(self.lambert2, filtered_mats)

    def test_get_scene_mats_excludes_defaults_by_default(self):
        """Maya defaults (lambert1, standardSurface1, ...) are dropped unless opted in."""
        default_names = {
            "lambert1",
            "particleCloud1",
            "shaderGlow1",
            "standardSurface1",
        }

        scene_mats = MatUtils.get_scene_mats()
        leaked = default_names.intersection({str(m).split("|")[-1] for m in scene_mats})
        self.assertFalse(leaked, f"Default materials leaked into result: {leaked}")

        # Opt-in: defaults should reappear.
        all_mats = MatUtils.get_scene_mats(exclude_defaults=False)
        all_short = {str(m).split("|")[-1] for m in all_mats}
        # lambert1 exists in every Maya scene; the others may not, depending on plugins.
        self.assertIn("lambert1", all_short)

    def test_get_scene_mats_excludes_utility_nodes(self):
        """Utility nodes parked in the shader list are not materials.

        ``shadingNode -asShader`` registers ANY node type in
        ``defaultShaderList1``, which is precisely what ``cmds.ls(materials=True)``
        reports — so a ``bump2d`` (classified ``utility/general/bump``) created
        that way showed up as a material. Regression: the Arnold bridge's
        ``aiMultiply`` / ``bump2d`` helpers leaking into the materials combo.
        """
        bump = cmds.shadingNode("bump2d", asShader=True, name="test_util_bump")
        # Maya itself considers it a material — the filter is ours to apply.
        self.assertIn(bump, cmds.ls(materials=True) or [])

        # A shader whose classification embeds "utility" deeper in the path
        # (surfaceShader and StingrayPBS are both 'shader/surface/utility')
        # must survive — the shader role is tested first.
        surf = cmds.shadingNode("surfaceShader", asShader=True, name="test_surf_shader")

        names = {str(m).split("|")[-1] for m in MatUtils.get_scene_mats()}
        self.assertNotIn(bump, names)
        self.assertIn(self.lambert1, names)  # real shaders unaffected
        self.assertIn(surf, names)

        # Opt-out: Maya's raw view is still reachable.
        raw = {
            str(m).split("|")[-1]
            for m in MatUtils.get_scene_mats(exclude_utility_nodes=False)
        }
        self.assertIn(bump, raw)

    def test_get_scene_mats_includes_shaders_outside_the_shader_list(self):
        """A shader wired to a shading engine is a scene material either way.

        ``cmds.ls(materials=True)`` reports ``defaultShaderList1``, and only
        ``shadingNode -asShader`` registers a node there — a shader built with
        ``createNode``, or wired up by an importer/plugin, is assigned to
        geometry yet invisible to Maya's query. It was therefore missing from
        the materials combo, and "Get Material" on the object using it reported
        the material as hidden by a list filter that wasn't even enabled.
        """
        raw = cmds.createNode("lambert", name="test_raw_mat")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="test_raw_sg"
        )
        cmds.connectAttr(f"{raw}.outColor", f"{sg}.surfaceShader")
        cmds.sets(self.cube, edit=True, forceElement=sg)

        # Maya itself doesn't report it — that's the whole point.
        self.assertNotIn(raw, cmds.ls(materials=True) or [])

        self.assertIn(raw, MatUtils.get_scene_mats())
        self.assertIn(raw, MatUtils.get_scene_mats(as_dict=True).values())
        # The object's material must be resolvable in the scene list — the exact
        # condition the materials panel's "Get Material" checks.
        self.assertIn(
            MatUtils.get_mats(self.cube)[0],
            [str(m) for m in MatUtils.get_scene_mats(exclude_defaults=False)],
        )

    def test_get_scene_mats_keeps_both_sides_of_a_name_collision(self):
        """Materials sharing a short name across namespaces both survive.

        The name filter used to run over a ``{short_name: material}`` dict, so
        ``nsA:mat`` and ``nsB:mat`` collapsed to whichever came last — the other
        vanished from every return path and could never be made current.
        """
        cmds.namespace(add="nsA")
        cmds.namespace(add="nsB")
        a = cmds.shadingNode("lambert", asShader=True, name="nsA:dup_mat")
        b = cmds.shadingNode("lambert", asShader=True, name="nsB:dup_mat")

        mats = [str(m) for m in MatUtils.get_scene_mats()]
        self.assertIn(a, mats)
        self.assertIn(b, mats)

        # as_dict keys the colliding group on the qualified name so neither is
        # dropped and the two rows stay tellable apart.
        dct = MatUtils.get_scene_mats(as_dict=True)
        self.assertEqual({k for k, v in dct.items() if v in (a, b)}, {a, b})
        self.assertNotIn("dup_mat", dct)

        # Non-colliding materials keep their plain short-name key.
        self.assertIn("test_lambert1", MatUtils.get_scene_mats(as_dict=True))

    def test_get_scene_mats_name_filter_matches_the_short_name(self):
        """inc/exc still match on the short name, namespace or not."""
        cmds.namespace(add="nsC")
        c = cmds.shadingNode("lambert", asShader=True, name="nsC:filter_mat")

        self.assertIn(c, MatUtils.get_scene_mats(inc="filter_mat"))
        self.assertNotIn(c, MatUtils.get_scene_mats(exc="filter_mat"))

    def test_get_scene_mats_exc_classification(self):
        """``exc_classification`` drops materials whose type matches a pattern."""
        kept = {
            str(m).split("|")[-1]
            for m in MatUtils.get_scene_mats(exc_classification="shader/surface*")
        }
        self.assertNotIn(self.lambert1, kept)
        self.assertNotIn(self.lambert2, kept)

        # A non-matching pattern leaves the list intact.
        kept = {
            str(m).split("|")[-1]
            for m in MatUtils.get_scene_mats(exc_classification="rendernode/nosuch*")
        }
        self.assertIn(self.lambert1, kept)

    def test_get_file_nodes_exc_classification(self):
        """``exc_classification`` drops file nodes used only by matching shaders.

        Backs the Texture Path Editor's "Exclude Arnold Nodes" toggle: an
        Arnold preview shader owns a dedicated file node per texture, so every
        bridged material contributes a duplicate row. Uses ``surfaceShader``
        (``shader/surface/utility``) vs ``lambert`` (``shader/surface``) so the
        mechanism is testable without the Arnold plugin.
        """
        sur = cmds.shadingNode("surfaceShader", asShader=True, name="tpe_surface")
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="tpe_surfaceSG"
        )
        cmds.connectAttr(f"{sur}.outColor", f"{sg}.surfaceShader")

        def _file(name):
            return cmds.shadingNode("file", asTexture=True, name=name)

        own_lambert = _file("tpe_fileL")
        cmds.connectAttr(f"{own_lambert}.outColor", f"{self.lambert1}.color")
        own_surface = _file("tpe_fileS")
        cmds.connectAttr(f"{own_surface}.outColor", f"{sur}.outColor")
        shared = _file("tpe_fileShared")
        cmds.connectAttr(f"{shared}.outColor", f"{self.lambert1}.incandescence")
        cmds.connectAttr(f"{shared}.outColor", f"{sur}.outTransparency")

        nodes = MatUtils.get_file_nodes(
            return_type="fileNodeName", exc_classification="shader/surface/utility*"
        )
        self.assertIn(own_lambert, nodes)
        self.assertNotIn(own_surface, nodes)
        # Shared with a non-excluded shader — hiding a renderer must not hide a
        # texture something else still uses.
        self.assertIn(shared, nodes)

        # Unfiltered, all three are present.
        nodes = MatUtils.get_file_nodes(return_type="fileNodeName")
        for n in (own_lambert, own_surface, shared):
            self.assertIn(n, nodes)

    def test_get_fav_mats(self):
        """Test getting favorite materials."""
        try:
            fav_mats = MatUtils.get_fav_mats()
            self.assertIsInstance(fav_mats, (list, tuple))
        except (AttributeError, NotImplementedError, ImportError):
            self.skipTest("get_fav_mats not implemented or unavailable")

    # -------------------------------------------------------------------------
    # Material Creation & Assignment Tests
    # -------------------------------------------------------------------------

    def test_create_mat_random(self):
        """Test creating a random material type."""
        random_mat = MatUtils.create_mat(mat_type="random", name="random_mat")
        self.assertTrue(cmds.objExists(random_mat))
        # Handle both string and PyNode return types
        mat_name = random_mat if hasattr(random_mat, "name") else random_mat
        self.assertTrue(mat_name.startswith("random_mat"))

    def test_create_mat_specific(self):
        """Test creating specific material types."""
        blinn = MatUtils.create_mat("blinn", name="test_blinn")
        self.assertEqual(cmds.nodeType(blinn), "blinn")

        # Test standardSurface if available (Maya 2020+)
        try:
            std = MatUtils.create_mat("standardSurface", name="test_std")
            self.assertEqual(cmds.nodeType(std), "standardSurface")
        except RuntimeError:
            pass  # standardSurface might not be available in older Maya versions

    def test_assign_mat(self):
        """Test assigning material to objects."""
        # Assign existing material
        MatUtils.assign_mat(self.cube, "test_lambert1")
        mats = MatUtils.get_mats(self.cube)
        self.assertIn(self.lambert1, mats)

        # Assign new material (should be created)
        MatUtils.assign_mat(self.cube, "new_created_mat")
        self.assertTrue(cmds.objExists("new_created_mat"))
        mats = MatUtils.get_mats(self.cube)
        self.assertEqual(mats[0], "new_created_mat")

    def test_is_mat_assigned(self):
        """``is_mat_assigned`` reports True only when an SG has DAG members."""
        # lambert1 from setUp has a shading group but no geometry yet.
        self.assertFalse(MatUtils.is_mat_assigned(self.lambert1))

        # Wire the sphere into lambert1's shading group.
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        self.assertTrue(MatUtils.is_mat_assigned(self.lambert1))
        # lambert2's SG is still empty.
        self.assertFalse(MatUtils.is_mat_assigned(self.lambert2))

        # Material with no shading engine at all is also unassigned.
        orphan = cmds.shadingNode("blinn", asShader=True, name="orphan_mat")
        self.assertFalse(MatUtils.is_mat_assigned(orphan))

    def test_is_mat_assigned_displacement_shader(self):
        """Non-surface shaders (displacement) wire through other attrs but still count."""
        # Build a displacementShader and route it into sg1 alongside lambert1.
        disp = cmds.shadingNode("displacementShader", asShader=True, name="test_disp")
        cmds.connectAttr(
            f"{disp}.displacement", f"{self.sg1}.displacementShader", force=True
        )

        # SG is still empty — both shaders should report unassigned.
        self.assertFalse(MatUtils.is_mat_assigned(disp))
        # Wire geometry into the SG; now the surface AND the displacement
        # shader connected to it both count as assigned.
        cmds.sets(self.cube, edit=True, forceElement=self.sg1)
        self.assertTrue(MatUtils.is_mat_assigned(disp))

    def test_a_material_inside_an_assigned_layered_network_is_in_use(self):
        """A lambert feeding an assigned layeredShader has no shading engine of
        its own, yet geometry renders it -- Maya's Delete Unused keeps it. Read
        off its OWN shading engines it was unassigned, and ``is_connected(delete=
        True)`` deleted it out of the network."""
        layer = cmds.shadingNode("lambert", asShader=True, name="layer_mat")
        layered = cmds.shadingNode("layeredShader", asShader=True, name="layered_mat")
        cmds.connectAttr(f"{layer}.outColor", f"{layered}.inputs[0].color")
        MatUtils.assign_mat(self.cube, layered)

        self.assertTrue(MatUtils.is_mat_assigned(layer))
        self.assertFalse(MatUtils.is_connected(layer, delete=True))
        self.assertTrue(cmds.objExists(layer), "deleted out of an assigned network")
        # An unwired material still reads unassigned while other shading
        # engines in the scene have members.
        cmds.sets(self.sphere, edit=True, forceElement=self.sg2)
        loose = cmds.shadingNode("blinn", asShader=True, name="loose_mat")
        self.assertFalse(MatUtils.is_mat_assigned(loose))
        self.assertTrue(MatUtils.is_connected(loose))

    def test_get_mat_info_filter_flags(self):
        """``get_mat_info`` honors exclude_defaults / exclude_unassigned / field toggles."""
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        # lambert2 stays unassigned (empty SG from setUp).

        # Baseline: all materials, full detail.
        all_records = MatUtils.get_mat_info(
            include_image_metadata=False  # avoid PIL on textureless mats
        )
        all_names = {r["material"] for r in all_records}
        self.assertIn(self.lambert1, all_names)
        self.assertIn(self.lambert2, all_names)
        self.assertIn("lambert1", all_names)  # default included by default

        # exclude_defaults drops lambert1/standardSurface1/etc.
        no_defaults = MatUtils.get_mat_info(
            exclude_defaults=True, include_image_metadata=False
        )
        no_default_names = {r["material"] for r in no_defaults}
        self.assertNotIn("lambert1", no_default_names)
        self.assertIn(self.lambert1, no_default_names)  # test_lambert1 != default

        # exclude_unassigned drops materials with empty shading engines.
        only_assigned = MatUtils.get_mat_info(
            exclude_unassigned=True, include_image_metadata=False
        )
        assigned_names = {r["material"] for r in only_assigned}
        self.assertIn(self.lambert1, assigned_names)
        self.assertNotIn(self.lambert2, assigned_names)

        # include_textures=False yields empty texture lists regardless of wiring.
        no_tex = MatUtils.get_mat_info(
            materials=[self.lambert1], include_textures=False
        )
        self.assertEqual(no_tex[0]["textures"], [])

    def test_get_mat_info_skip_image_metadata(self):
        """``include_image_metadata=False`` omits PIL-derived fields per texture."""
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("PIL not available")

        import shutil
        import tempfile

        tmp_dir = tempfile.mkdtemp(prefix="matinfo_tex_")
        tex_path = os.path.join(tmp_dir, "tiny.png")
        Image.new("RGB", (8, 8), color=(255, 0, 0)).save(tex_path)
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

        file_node = cmds.shadingNode("file", asTexture=True, name="meta_test_file")
        cmds.setAttr(f"{file_node}.fileTextureName", tex_path, type="string")
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)

        records = MatUtils.get_mat_info(
            materials=[self.lambert1],
            include_image_metadata=False,
            optimize_check=False,
        )
        textures = records[0]["textures"]
        self.assertEqual(len(textures), 1)
        t = textures[0]
        self.assertIn("path", t)
        self.assertNotIn("width", t)
        self.assertNotIn("mode", t)
        self.assertNotIn("bit_depth", t)

        # Formatter must not emit "Res: NonexNone" lines when metadata is absent.
        text = MatUtils.format_mat_info_text(records)
        self.assertNotIn("Res:", text)

    def test_is_connected(self):
        """Test checking if material is connected to shading group."""
        # lambert1 is connected in setUp
        # Note: is_connected returns True if the material is NOT connected (unused)
        self.assertFalse(MatUtils.is_connected(self.lambert1))

        # Create unconnected material
        unconnected = cmds.shadingNode("blinn", asShader=True, name="unconnected_mat")
        self.assertTrue(MatUtils.is_connected(unconnected))

        # Test delete option
        self.assertTrue(
            MatUtils.is_connected(unconnected, delete=True)
        )  # Returns True if deleted
        self.assertFalse(cmds.objExists("unconnected_mat"))

    # -------------------------------------------------------------------------
    # Texture & File Node Tests
    # -------------------------------------------------------------------------

    def test_get_connected_shaders(self):
        """Test retrieving shaders connected to file nodes."""
        file_node = cmds.shadingNode("file", asTexture=True, name="test_file")
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)

        shaders = MatUtils.get_connected_shaders(file_node)
        self.assertIn(self.lambert1, shaders)

    def test_get_file_nodes(self):
        """Test retrieving file nodes from materials."""
        file_node = cmds.shadingNode("file", asTexture=True, name="test_file_node")
        cmds.setAttr(
            f"{file_node}.fileTextureName", "c:/test/texture.jpg", type="string"
        )
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)

        # Test basic retrieval
        nodes = MatUtils.get_file_nodes(materials=[self.lambert1])
        # Default return type is 'fileNode' (object)
        self.assertIn(file_node, nodes)

        # Test return types
        info = MatUtils.get_file_nodes(
            materials=[self.lambert1], return_type="shaderName|fileNodeName"
        )
        self.assertTrue(len(info) > 0)
        self.assertEqual(info[0], (self.lambert1, file_node))

    def test_apply_uv_tiling_sets_the_mode_a_tile_path_names(self):
        """A file node reading ONE tile of a set tiles from it, in its token's mode.

        Maya finds the sibling tiles itself once the mode is set (measured: a
        ``.1001`` path at UDIM reads back as the ``.<UDIM>`` pattern). A tile
        alone on disk is one image, not a set: tiled, ``wall.1024.png`` would
        leave 0-1 UVs for tile 1024 and render black. The labels are Maya
        2025's own, so the test does not lean on enum indices.
        """
        import pythontk as ptk
        from PIL import Image

        store = ptk.TempArtifacts("mtk_uv_tiling", policy="scoped")
        self.addCleanup(store.cleanup, True)
        root = store.dir_path()
        cases = {  # the node's tile: (the set's other tiles on disk, its mode)
            "rock_BaseColor.1001.png": (["rock_BaseColor.1002.png"], "UDIM (Mari)"),
            "mud_BaseColor.u1_v1.png": (
                ["mud_BaseColor.u2_v1.png"],
                "1-based (Mudbox)",
            ),
            "zb_BaseColor.u0_v0.png": (["zb_BaseColor.u1_v0.png"], "0-based (ZBrush)"),
            "wall_BaseColor.1024.png": ([], "Off"),
            "plain_BaseColor.png": ([], "Off"),
        }
        nodes = {}
        for index, (name, (siblings, _mode)) in enumerate(cases.items()):
            for file_name in (name, *siblings):
                Image.new("RGB", (4, 4)).save(os.path.join(root, file_name))
            node = cmds.shadingNode("file", asTexture=True, name=f"tiling_{index}")
            cmds.setAttr(
                f"{node}.fileTextureName",
                os.path.join(root, name).replace("\\", "/"),
                type="string",
            )
            nodes[node] = name

        changed = MatUtils.apply_uv_tiling(list(nodes))

        for node, name in nodes.items():
            self.assertEqual(
                cmds.getAttr(f"{node}.uvTilingMode", asString=True),
                cases[name][1],
                name,
            )
        self.assertEqual(
            sorted(changed),
            sorted(node for node, name in nodes.items() if cases[name][1] != "Off"),
        )

    def test_collect_material_paths(self):
        """Test collecting file paths from materials."""
        file_node = cmds.shadingNode("file", asTexture=True, name="path_test_file")
        test_path = "c:/textures/test.jpg"
        cmds.setAttr(f"{file_node}.fileTextureName", test_path, type="string")
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)

        # Test collection
        paths = MatUtils.collect_material_paths(materials=[self.lambert1])
        # Note: Paths might be normalized/resolved, so check for substring or basename
        # collect_material_paths returns a list of tuples
        self.assertTrue(any("test.jpg" in p[0] for p in paths))

    def test_get_texture_paths_from_object(self):
        """Resolves texture paths via object → material → file-node chain
        without opening the image files (path-only fast path)."""
        file_node = cmds.shadingNode("file", asTexture=True, name="tp_test_file")
        cmds.setAttr(
            f"{file_node}.fileTextureName", "c:/textures/albedo.png", type="string"
        )
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)

        paths = MatUtils.get_texture_paths(objects=[self.sphere])
        self.assertTrue(any("albedo.png" in p for p in paths))

    def test_get_texture_paths_traverses_bump2d(self):
        """File nodes wired through utility nodes (bump2d) must still resolve."""
        bump = cmds.shadingNode("bump2d", asUtility=True, name="tp_bump")
        file_node = cmds.shadingNode("file", asTexture=True, name="tp_height_file")
        cmds.setAttr(
            f"{file_node}.fileTextureName", "c:/textures/height.png", type="string"
        )
        cmds.connectAttr(f"{file_node}.outAlpha", f"{bump}.bumpValue", force=True)
        cmds.connectAttr(
            f"{bump}.outNormal", f"{self.lambert1}.normalCamera", force=True
        )
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)

        paths = MatUtils.get_texture_paths(objects=[self.sphere])
        self.assertTrue(any("height.png" in p for p in paths))

    def test_get_texture_paths_no_scene_fallback_when_scoped(self):
        """Regression: any explicit scope (even an empty list) must NOT
        fall back to scanning every file node in the scene. That caused
        the optimize-selection hang on a polygon whose material had no
        textures wired in (or whose scope query was empty)."""
        # Scene has unrelated textures (simulates "real" scene)
        unrelated = cmds.shadingNode("file", asTexture=True, name="unrelated_file")
        cmds.setAttr(
            f"{unrelated}.fileTextureName", "c:/textures/unrelated.png", type="string"
        )

        # Case 1: scoped object whose material has no textures → []
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        self.assertEqual(MatUtils.get_texture_paths(objects=[self.sphere]), [])

        # Case 2: explicit empty list (e.g. caller's selection was empty)
        # must also be treated as "scoped to nothing", NOT "no scope"
        self.assertEqual(MatUtils.get_texture_paths(objects=[]), [])
        self.assertEqual(MatUtils.get_texture_paths(materials=[]), [])
        self.assertEqual(MatUtils.get_texture_paths(file_nodes=[]), [])

        # Case 3: no-arg call still scans the whole scene (legitimate fallback)
        scene_paths = MatUtils.get_texture_paths()
        self.assertTrue(any("unrelated.png" in p for p in scene_paths))

    def test_is_bundled_texture_detects_maya_install_images(self):
        """Textures under MAYA_LOCATION are Maya's own, not project assets."""
        install = mtk.EnvUtils.get_env_info("install_path")
        self.assertTrue(install, "MAYA_LOCATION must be set inside Maya")

        bundled = os.path.join(
            install,
            "presets",
            "ShaderFX",
            "Images",
            "PBS",
            "midday",
            "specular_cube.dds",
        )
        self.assertTrue(MatUtils.is_bundled_texture(bundled), bundled)
        # Case/separator insensitivity — stored paths are forward-slashed.
        self.assertTrue(MatUtils.is_bundled_texture(bundled.replace("\\", "/").upper()))
        self.assertFalse(MatUtils.is_bundled_texture("C:/proj/sourceimages/a.png"))
        self.assertFalse(MatUtils.is_bundled_texture(""))
        # A sibling directory that merely *starts* with the install path must
        # not match — that's what the separator in the prefix test is for.
        self.assertFalse(
            MatUtils.is_bundled_texture(install.rstrip("/\\") + "_bak/x.png")
        )

    def test_get_texture_paths_can_exclude_bundled_textures(self):
        """Regression (2026-08-05): a StingrayPBS selection fed Maya's own
        read-only preset cube maps to the Map Converter, which then died with
        PermissionError trying to rewrite files under Program Files."""
        install = mtk.EnvUtils.get_env_info("install_path")
        bundled = os.path.join(
            install,
            "presets",
            "ShaderFX",
            "Images",
            "PBS",
            "midday",
            "specular_cube.dds",
        ).replace("\\", "/")

        f_user = cmds.shadingNode("file", asTexture=True, name="tp_user_file")
        f_bundled = cmds.shadingNode("file", asTexture=True, name="tp_bundled_file")
        cmds.setAttr(
            f"{f_user}.fileTextureName", "c:/proj/sourceimages/rock.png", type="string"
        )
        cmds.setAttr(f"{f_bundled}.fileTextureName", bundled, type="string")
        cmds.connectAttr(f"{f_user}.outColor", f"{self.lambert1}.color", force=True)
        cmds.connectAttr(
            f"{f_bundled}.outColor", f"{self.lambert1}.ambientColor", force=True
        )

        default_paths = MatUtils.get_texture_paths(materials=[self.lambert1])
        self.assertTrue(
            any("specular_cube" in p for p in default_paths),
            "default must stay inclusive — inventory callers want every map",
        )

        filtered = MatUtils.get_texture_paths(
            materials=[self.lambert1], exclude_bundled=True
        )
        self.assertFalse([p for p in filtered if "specular_cube" in p], filtered)
        self.assertTrue(any("rock.png" in p for p in filtered), filtered)

    def test_get_texture_paths_workspace_relative_not_doubled(self):
        """A project-relative ``fileTextureName`` resolves against the project ROOT.

        Regression (2026-08-05): relative values were joined onto the
        *sourceimages* directory, so the usual stored form
        ``sourceimages/tex.png`` came back as
        ``<root>/sourceimages/sourceimages/tex.png`` — a path that exists
        nowhere. Every consumer then dropped the texture: the Map Converter's
        Maya scopes reported "Skipping (file not found)", MatManifest handed
        the Marmoset/Substance bridges dead paths, and
        copy_textures_to_sourceimages skipped files that were right there.
        """
        import shutil
        import tempfile

        ws_root = tempfile.mkdtemp(prefix="tex_paths_ws_")
        si = os.path.join(ws_root, "sourceimages")
        os.makedirs(si, exist_ok=True)
        real = os.path.join(si, "rel_tex.png")
        with open(real, "w") as f:
            f.write("dummy")

        file_node = cmds.shadingNode("file", asTexture=True, name="tp_rel_file")
        cmds.setAttr(
            f"{file_node}.fileTextureName", "sourceimages/rel_tex.png", type="string"
        )
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)

        original_ws = cmds.workspace(q=True, rd=True)
        try:
            cmds.workspace(ws_root, openWorkspace=True)
            paths = MatUtils.get_texture_paths(materials=[self.lambert1])
            self.assertEqual(len(paths), 1, paths)
            resolved = paths[0]
            self.assertNotIn(
                "sourceimages" + os.sep + "sourceimages",
                os.path.normpath(resolved),
                f"rule folder doubled: {resolved}",
            )
            self.assertTrue(
                os.path.isfile(resolved),
                f"resolved path must exist on disk: {resolved}",
            )
            self.assertEqual(os.path.normcase(resolved), os.path.normcase(real))

            # The relative form must round-trip back to what Maya stored.
            rel = MatUtils.get_texture_paths(materials=[self.lambert1], absolute=False)
            self.assertEqual(rel, ["sourceimages/rel_tex.png"])
        finally:
            try:
                if original_ws and os.path.isdir(original_ws):
                    cmds.workspace(original_ws, openWorkspace=True)
            except Exception:
                pass
            shutil.rmtree(ws_root, ignore_errors=True)

    def test_get_texture_paths_sourceimages_relative_still_resolves(self):
        """A value stored relative to sourceimages keeps working (fallback).

        The fix makes project-root expansion primary; the old
        sourceimages-relative join stays as a fallback so pipelines that
        stored bare ``tex.png`` don't regress.
        """
        import shutil
        import tempfile

        ws_root = tempfile.mkdtemp(prefix="tex_paths_bare_")
        si = os.path.join(ws_root, "sourceimages")
        os.makedirs(si, exist_ok=True)
        real = os.path.join(si, "bare_tex.png")
        with open(real, "w") as f:
            f.write("dummy")

        file_node = cmds.shadingNode("file", asTexture=True, name="tp_bare_file")
        cmds.setAttr(f"{file_node}.fileTextureName", "bare_tex.png", type="string")
        cmds.connectAttr(f"{file_node}.outColor", f"{self.lambert1}.color", force=True)

        original_ws = cmds.workspace(q=True, rd=True)
        try:
            cmds.workspace(ws_root, openWorkspace=True)
            paths = MatUtils.get_texture_paths(materials=[self.lambert1])
            self.assertEqual(len(paths), 1, paths)
            self.assertTrue(os.path.isfile(paths[0]), paths[0])
            self.assertEqual(os.path.normcase(paths[0]), os.path.normcase(real))
        finally:
            try:
                if original_ws and os.path.isdir(original_ws):
                    cmds.workspace(original_ws, openWorkspace=True)
            except Exception:
                pass
            shutil.rmtree(ws_root, ignore_errors=True)

    def test_get_texture_paths_dedup_and_order(self):
        """Duplicates removed, first-seen order preserved."""
        f1 = cmds.shadingNode("file", asTexture=True, name="tp_f1")
        f2 = cmds.shadingNode("file", asTexture=True, name="tp_f2")
        cmds.setAttr(f"{f1}.fileTextureName", "c:/textures/a.png", type="string")
        cmds.setAttr(f"{f2}.fileTextureName", "c:/textures/b.png", type="string")
        cmds.connectAttr(f"{f1}.outColor", f"{self.lambert1}.color", force=True)
        cmds.connectAttr(f"{f2}.outColor", f"{self.lambert1}.ambientColor", force=True)

        paths = MatUtils.get_texture_paths(
            materials=[self.lambert1],
            texture_names=["c:/textures/a.png"],  # duplicate of f1
        )
        # No duplicates
        self.assertEqual(len(paths), len(set(paths)))
        # Both unique entries present
        self.assertTrue(any("a.png" in p for p in paths))
        self.assertTrue(any("b.png" in p for p in paths))

    # -------------------------------------------------------------------------
    # Material ID Tests
    # -------------------------------------------------------------------------

    def test_find_by_mat_id(self):
        """Test finding objects by material assignment."""
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        cmds.sets(self.cube, edit=True, forceElement=self.sg2)

        # Find sphere by lambert1
        found = MatUtils.find_by_mat_id(self.lambert1)
        # Result might be faces or transforms depending on assignment
        # Since we assigned to whole object, it might return the transform or shape
        transforms = [NodeUtils.get_transform_node(x) for x in found]
        self.assertIn(self.sphere, transforms)

        # Test shell=True (should return transforms)
        found_shell = MatUtils.find_by_mat_id(self.lambert1, shell=True)
        # Normalize to short leaf names: production may return long DAG paths.
        leaves = [str(x).split("|")[-1] for x in found_shell]
        self.assertIn(str(self.sphere).split("|")[-1], leaves)

        # Test face assignment
        cmds.sets(f"{self.sphere}.f[0]", edit=True, forceElement=self.sg2)
        found_faces = MatUtils.find_by_mat_id(
            self.lambert2, objects=[self.sphere], shell=False
        )
        self.assertTrue(len(found_faces) > 0)
        # Production returns strings like "node.f[N]".
        self.assertIn(".f[", str(found_faces[0]))

    def test_find_unassigned_reports_default_shaded_and_orphans(self):
        """ "No material" in Maya is two states, and both must be found.

        New geometry joins ``initialShadingGroup``, so it reports the default
        shader rather than nothing; geometry pulled out of every shading engine
        reports nothing at all. Both read as "unshaded" to a user.
        """
        default_shaded = cmds.polyCube(name="unassigned_default")[0]
        orphan = cmds.polyCube(name="unassigned_orphan")[0]
        orphan_shape = cmds.listRelatives(orphan, shapes=True, fullPath=True)[0]
        for sg in cmds.listConnections(orphan_shape, type="shadingEngine") or []:
            cmds.sets(orphan_shape, remove=sg)
        cmds.sets(self.cube, edit=True, forceElement=self.sg1)  # a real material

        leaves = [str(o).split("|")[-1] for o in MatUtils.find_unassigned()]
        self.assertIn(default_shaded, leaves)
        self.assertIn(orphan, leaves)
        self.assertNotIn(self.cube, leaves)

    def test_find_unassigned_include_default_false_is_orphans_only(self):
        """Opting out of the default-shaded case leaves only truly orphaned shapes."""
        default_shaded = cmds.polyCube(name="unassigned_default_only")[0]
        orphan = cmds.polyCube(name="unassigned_orphan_only")[0]
        orphan_shape = cmds.listRelatives(orphan, shapes=True, fullPath=True)[0]
        for sg in cmds.listConnections(orphan_shape, type="shadingEngine") or []:
            cmds.sets(orphan_shape, remove=sg)

        leaves = [
            str(o).split("|")[-1]
            for o in MatUtils.find_unassigned(include_default=False)
        ]
        self.assertIn(orphan, leaves)
        self.assertNotIn(default_shaded, leaves)

    def test_find_unassigned_scopes_to_given_objects(self):
        """A pool restricts the search; transforms and shapes both resolve."""
        inside = cmds.polyCube(name="unassigned_inside")[0]
        outside = cmds.polyCube(name="unassigned_outside")[0]

        leaves = [str(o).split("|")[-1] for o in MatUtils.find_unassigned([inside])]
        self.assertEqual(leaves, [inside])

        shape = cmds.listRelatives(inside, shapes=True, fullPath=True)[0]
        by_shape = [str(o).split("|")[-1] for o in MatUtils.find_unassigned([shape])]
        self.assertEqual(by_shape, [inside])
        self.assertNotIn(outside, leaves)

    def test_find_unassigned_accepts_components_like_find_by_mat_id(self):
        """A face selection must resolve to its object, not silently scope to nothing."""
        cube = cmds.polyCube(name="unassigned_component")[0]
        found = [
            str(o).split("|")[-1] for o in MatUtils.find_unassigned([f"{cube}.f[0]"])
        ]
        self.assertEqual(found, [cube])

    def test_find_unassigned_scoped_to_nothing_is_not_a_scene_scan(self):
        """An input that resolves to no object must return [] — an argless
        ``cmds.ls`` would list the whole scene instead."""
        cmds.polyCube(name="unassigned_bystander")
        self.assertEqual(MatUtils.find_unassigned(["does_not_exist"]), [])

    def test_find_unassigned_skips_partially_assigned_objects(self):
        """Partially shaded geometry is assigned — its unshaded faces are a
        different question than "which objects did I forget to shade"."""
        partial = cmds.polyCube(name="unassigned_partial")[0]
        cmds.sets(f"{partial}.f[0:2]", edit=True, forceElement=self.sg1)

        leaves = [str(o).split("|")[-1] for o in MatUtils.find_unassigned()]
        self.assertNotIn(partial, leaves)

    def test_find_unassigned_is_the_complement_of_find_by_mat_id(self):
        """No object can be both unassigned and a user of a real material."""
        cmds.sets(self.sphere, edit=True, forceElement=self.sg1)
        users = {
            str(o).split("|")[-1]
            for o in MatUtils.find_by_mat_id(self.lambert1, shell=True)
        }
        unassigned = {str(o).split("|")[-1] for o in MatUtils.find_unassigned()}
        self.assertEqual(users & unassigned, set())

    def test_module_exposure(self):
        """Test that MatUtils methods are exposed at the module level."""
        # Test assign_mat exposure
        mtk.assign_mat(self.cube, "exposed_mat")
        self.assertTrue(cmds.objExists("exposed_mat"))

        # Test create_mat exposure
        mtk.create_mat("blinn", name="exposed_blinn")
        self.assertTrue(cmds.objExists("exposed_blinn"))

        # Test get_mats exposure
        mats = mtk.get_mats(self.cube)
        self.assertTrue(mats)
        self.assertEqual(mats[0], "exposed_mat")

        # Test find_by_mat_id exposure
        # Ensure we pass the name string, as find_by_mat_id expects a string name or we need to verify PyNode support
        found = mtk.find_by_mat_id(mats[0], [self.cube])
        self.assertTrue(found)

    def test_assign_mat_with_pynode(self):
        """Test assign_mat with PyNode input for material."""
        # Create a material
        mat = MatUtils.create_mat("blinn", name="pynode_mat")
        # Assign using the PyNode object
        MatUtils.assign_mat(self.cube, mat)

        mats = MatUtils.get_mats(self.cube)
        self.assertEqual(mats[0], mat)

    def test_find_by_mat_id_with_pynode(self):
        """Test find_by_mat_id with PyNode input for material."""
        # Assign material
        MatUtils.assign_mat(self.cube, self.lambert1)

        # Search using PyNode
        # This is expected to fail if find_by_mat_id doesn't handle PyNodes,
        # but we want to know if it does or if we need to fix it.
        try:
            found = MatUtils.find_by_mat_id(self.lambert1, [self.cube])
            self.assertTrue(found)
        except TypeError:
            self.fail("find_by_mat_id failed with PyNode input")

        # Test get_scene_mats exposure
        scene_mats = mtk.get_scene_mats()
        self.assertTrue(len(scene_mats) > 0)

        # Test get_mat_swatch_color exposure
        try:
            mtk.get_mat_swatch_color(scene_mats[0])
        except Exception as e:
            self.fail(f"get_mat_swatch_color raised exception: {e}")

        # Test reload_textures exposure
        try:
            mtk.reload_textures()
        except Exception as e:
            self.fail(f"reload_textures raised exception: {e}")

    # -------------------------------------------------------------------------
    # Regression: _resolve_texture_targets traverses utility nodes
    # -------------------------------------------------------------------------

    def test_resolve_texture_targets_finds_file_nodes_behind_utility_nodes(self):
        """Verify _resolve_texture_targets finds file nodes connected through
        intermediate utility nodes (bump2d, colorCorrect, etc.).

        Bug: listConnections(material, type='file') only finds directly
        connected file nodes. File nodes behind bump2d, colorCorrect,
        aiNormalMap, etc. were silently missed, causing find_texture_files
        and related helpers to skip one or two textures.
        Fixed: 2026-02-23
        """
        from maya import cmds

        # Create material with a directly-connected diffuse file node
        mat = cmds.shadingNode("lambert", asShader=True, name="resolve_test_mat")
        diffuse_file = cmds.shadingNode("file", asTexture=True, name="diffuse_file")
        cmds.setAttr(f"{diffuse_file}.fileTextureName", "diffuse.png", type="string")
        cmds.connectAttr(f"{diffuse_file}.outColor", f"{mat}.color", force=True)

        # Create a bump map behind a bump2d node (indirect connection)
        bump_file = cmds.shadingNode("file", asTexture=True, name="bump_file")
        cmds.setAttr(f"{bump_file}.fileTextureName", "bump.png", type="string")
        bump2d = cmds.shadingNode("bump2d", asUtility=True, name="test_bump2d")
        cmds.connectAttr(f"{bump_file}.outAlpha", f"{bump2d}.bumpValue", force=True)
        cmds.connectAttr(f"{bump2d}.outNormal", f"{mat}.normalCamera", force=True)

        # Resolve — both file nodes should be found
        result = MatUtils._resolve_texture_targets(materials=[mat], as_strings=True)
        file_node_names = result["file_nodes"]

        self.assertIn(
            "diffuse_file",
            file_node_names,
            "Directly connected file node should be found",
        )
        self.assertIn(
            "bump_file",
            file_node_names,
            "File node behind bump2d should be found (was missed by listConnections)",
        )

    def test_resolve_texture_targets_finds_file_behind_color_correct(self):
        """Verify file nodes behind colorCorrect utility nodes are found.

        Bug: Same as above — listConnections missed any file node not
        directly connected to the material.
        Fixed: 2026-02-23
        """
        from maya import cmds

        mat = cmds.shadingNode("lambert", asShader=True, name="cc_test_mat")

        # File -> gammaCorrect -> material.color
        # (gammaCorrect is universally available; colorCorrect may lack
        # the expected attribute name across Maya versions)
        cc_file = cmds.shadingNode("file", asTexture=True, name="cc_file")
        cmds.setAttr(f"{cc_file}.fileTextureName", "diffuse_cc.png", type="string")
        gc = cmds.shadingNode("gammaCorrect", asUtility=True, name="test_gc")
        cmds.connectAttr(f"{cc_file}.outColor", f"{gc}.value", force=True)
        cmds.connectAttr(f"{gc}.outValue", f"{mat}.color", force=True)

        result = MatUtils._resolve_texture_targets(materials=[mat], as_strings=True)
        self.assertIn(
            "cc_file",
            result["file_nodes"],
            "File node behind colorCorrect should be found",
        )

    # -------------------------------------------------------------------------
    # Regression: get_file_nodes shader deduplication optimization
    # -------------------------------------------------------------------------

    def test_get_file_nodes_shared_shader_across_shading_engines(self):
        """Verify get_file_nodes returns correct results when a shader is
        connected to multiple shading engines.

        Bug: get_file_nodes called listHistory for every shading engine
        connection, causing redundant work when the same shader appeared
        in multiple SGs. With the deduplication fix, each unique shader
        is traversed only once.
        Fixed: 2026-02-27
        """
        from maya import cmds

        # Create a shader with a file node
        shared_mat = cmds.shadingNode("lambert", asShader=True, name="shared_mat")
        shared_file = cmds.shadingNode("file", asTexture=True, name="shared_file")
        cmds.setAttr(f"{shared_file}.fileTextureName", "shared_tex.png", type="string")
        cmds.connectAttr(f"{shared_file}.outColor", f"{shared_mat}.color", force=True)

        # Connect the same shader to TWO shading engines
        sg1 = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="shared_sg1"
        )
        cmds.connectAttr(f"{shared_mat}.outColor", f"{sg1}.surfaceShader", force=True)
        sg2 = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="shared_sg2"
        )
        cmds.connectAttr(f"{shared_mat}.outColor", f"{sg2}.surfaceShader", force=True)

        # Query file nodes — shared_file should appear exactly once
        result = MatUtils.get_file_nodes(
            materials=[shared_mat], return_type="shaderName|fileNodeName"
        )
        file_node_names = [row[1] for row in result]
        self.assertIn(
            "shared_file",
            file_node_names,
            "File node connected to shared shader must be found",
        )
        self.assertEqual(
            file_node_names.count("shared_file"),
            1,
            "File node should appear exactly once despite shader in multiple SGs",
        )

    def test_get_file_nodes_batch_type_filter(self):
        """Verify get_file_nodes correctly filters file nodes using batch
        cmds.ls(type='file') instead of per-node cmds.nodeType(cmds) calls.

        Bug: Per-node nodeType calls were O(N) in the shader history size
        and added massive overhead in heavy scenes. Replaced with batch
        cmds.ls(history, type='file').
        Fixed: 2026-02-27
        """
        from maya import cmds

        # Create a shader with a file node AND a non-file utility node
        mat = cmds.shadingNode("lambert", asShader=True, name="batch_mat")
        file_node = cmds.shadingNode("file", asTexture=True, name="batch_file")
        cmds.setAttr(f"{file_node}.fileTextureName", "batch_tex.png", type="string")
        # Insert a bump2d between file and material
        bump = cmds.shadingNode("bump2d", asUtility=True, name="batch_bump")
        cmds.connectAttr(f"{file_node}.outAlpha", f"{bump}.bumpValue", force=True)
        cmds.connectAttr(f"{bump}.outNormal", f"{mat}.normalCamera", force=True)

        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="batch_sg"
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)

        # get_file_nodes should find the file node through utility chain
        result = MatUtils.get_file_nodes(
            materials=[mat], return_type="shaderName|fileNodeName"
        )
        file_node_names = [row[1] for row in result]
        self.assertIn(
            "batch_file",
            file_node_names,
            "File node behind utility node must be found via batch ls filter",
        )

    def test_get_file_nodes_multiple_files_per_shader(self):
        """Verify get_file_nodes returns all file nodes when a single shader
        has multiple file textures (e.g. diffuse + bump).

        Ensures the deduplication optimization doesn't accidentally skip
        file nodes that share the same parent shader.
        Fixed: 2026-02-27
        """
        from maya import cmds

        mat = cmds.shadingNode("lambert", asShader=True, name="multi_mat")

        # Diffuse file node
        diff_file = cmds.shadingNode("file", asTexture=True, name="multi_diffuse")
        cmds.setAttr(f"{diff_file}.fileTextureName", "diffuse.png", type="string")
        cmds.connectAttr(f"{diff_file}.outColor", f"{mat}.color", force=True)

        # Bump file node (through bump2d)
        bump_file = cmds.shadingNode("file", asTexture=True, name="multi_bump")
        cmds.setAttr(f"{bump_file}.fileTextureName", "bump.png", type="string")
        bump = cmds.shadingNode("bump2d", asUtility=True, name="multi_bump2d")
        cmds.connectAttr(f"{bump_file}.outAlpha", f"{bump}.bumpValue", force=True)
        cmds.connectAttr(f"{bump}.outNormal", f"{mat}.normalCamera", force=True)

        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="multi_sg"
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)

        result = MatUtils.get_file_nodes(materials=[mat], return_type="fileNodeName")
        self.assertIn("multi_diffuse", result, "Diffuse file node must be found")
        self.assertIn("multi_bump", result, "Bump file node must be found")
        self.assertEqual(len(result), 2, "Exactly two file nodes expected")

    def test_get_file_nodes_no_duplicates_in_scene_scan(self):
        """Verify a full scene scan (no material filter) returns each file
        node exactly once, even when the same file is reachable through
        multiple shading engines.

        Fixed: 2026-02-27
        """
        from maya import cmds

        mat = cmds.shadingNode("lambert", asShader=True, name="dedup_mat")
        fn = cmds.shadingNode("file", asTexture=True, name="dedup_file")
        cmds.setAttr(f"{fn}.fileTextureName", "dedup.png", type="string")
        cmds.connectAttr(f"{fn}.outColor", f"{mat}.color", force=True)

        for i in range(3):
            sg = cmds.sets(
                renderable=True,
                noSurfaceShader=True,
                empty=True,
                name=f"dedup_sg{i}",
            )
            cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)

        # Full scene scan
        result = MatUtils.get_file_nodes(return_type="shaderName|fileNodeName")
        dedup_rows = [r for r in result if r[1] == "dedup_file"]
        self.assertEqual(
            len(dedup_rows),
            1,
            "File node connected via 3 SGs should appear exactly once",
        )


class TestConnectToChannels(MayaTkTestCase):
    """connect_to_channels — drive a compound slot from a single-channel source.

    The shared primitive behind the GameShader wiring, the viewport-opacity path
    and the bridge's manifest rebuild. Its contract is a bool, so a slot that
    refuses must REPORT rather than raise — and must not leave the compound
    half-driven, which is worse than not connecting at all.
    """

    def setUp(self):
        super().setUp()
        self.shader = cmds.shadingNode("standardSurface", asShader=True, name="ctc_ss")
        self.file_node = cmds.shadingNode("file", asTexture=True, name="ctc_file")

    def _sources(self, attr):
        return (
            cmds.listConnections(
                f"{self.shader}.{attr}", source=True, destination=False, plugs=True
            )
            or []
        )

    def test_scalar_source_drives_every_child_of_a_compound(self):
        self.assertTrue(
            MatUtils.connect_to_channels(
                f"{self.file_node}.outAlpha", self.shader, "opacity"
            )
        )
        for child in ("opacityR", "opacityG", "opacityB"):
            self.assertEqual(
                [p.split(".")[-1] for p in self._sources(child)], ["outAlpha"]
            )

    def test_scalar_slot_connects_directly(self):
        self.assertTrue(
            MatUtils.connect_to_channels(
                f"{self.file_node}.outAlpha", self.shader, "specularRoughness"
            )
        )
        self.assertEqual(
            [p.split(".")[-1] for p in self._sources("specularRoughness")], ["outAlpha"]
        )

    def test_missing_attribute_returns_false(self):
        self.assertFalse(
            MatUtils.connect_to_channels(
                f"{self.file_node}.outAlpha", self.shader, "notAnAttribute"
            )
        )

    def test_refused_child_rolls_back_instead_of_raising(self):
        """A locked child must yield False, not a half-driven compound."""
        cmds.setAttr(f"{self.shader}.opacityB", lock=True)
        try:
            self.assertFalse(
                MatUtils.connect_to_channels(
                    f"{self.file_node}.outAlpha", self.shader, "opacity"
                )
            )
            for child in ("opacityR", "opacityG", "opacityB"):
                self.assertEqual(self._sources(child), [], f"{child} left connected")
        finally:
            cmds.setAttr(f"{self.shader}.opacityB", lock=False)

    def test_failed_broadcast_restores_the_parent_it_broke(self):
        """The parent is disconnected up front to avoid two textures driving one
        slot; if the children then refuse, that disconnect must be undone."""
        prior = cmds.shadingNode("file", asTexture=True, name="ctc_prior")
        cmds.connectAttr(f"{prior}.outColor", f"{self.shader}.opacity", force=True)
        cmds.setAttr(f"{self.shader}.opacityB", lock=True)
        try:
            self.assertFalse(
                MatUtils.connect_to_channels(
                    f"{self.file_node}.outAlpha", self.shader, "opacity"
                )
            )
            self.assertEqual(
                [p.split(".")[-1] for p in self._sources("opacity")],
                ["outColor"],
                "the pre-existing parent connection was not restored",
            )
        finally:
            cmds.setAttr(f"{self.shader}.opacityB", lock=False)


class TestViewportOpacity(MayaTkTestCase):
    """Wiring an opacity map into the slot the viewport honors."""

    def setUp(self):
        super().setUp()
        import tempfile

        self.tmp = tempfile.mkdtemp(prefix="vpo_")
        self.cube = cmds.polyCube(name="vpo_cube")[0]

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _png(self, name):
        from PIL import Image

        path = os.path.join(self.tmp, name)
        Image.new("RGBA", (8, 8), (128, 128, 128, 255)).save(path)
        return path

    def _file_node(self, path, name):
        node = cmds.shadingNode("file", asTexture=True, name=name)
        cmds.setAttr(f"{node}.fileTextureName", path, type="string")
        return node

    def _mat(self, node_type, name):
        mat = cmds.shadingNode(node_type, asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG"
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(self.cube, edit=True, forceElement=sg)
        return mat

    def test_find_opacity_source_in_network(self):
        """An Opacity map already in the network is the source."""
        mat = self._mat("standardSurface", "vpo_std")
        color = self._file_node(self._png("set_Base_color.png"), "vpo_color")
        opacity = self._file_node(self._png("set_Opacity.png"), "vpo_opacity")
        cmds.connectAttr(f"{color}.outColor", f"{mat}.baseColor", force=True)
        cmds.connectAttr(f"{opacity}.outColor", f"{mat}.coatColor", force=True)

        self.assertEqual(MatUtils.find_opacity_source(mat), opacity)

    def test_find_opacity_source_none_without_opacity_map(self):
        """A material with no opacity map reports none."""
        mat = self._mat("standardSurface", "vpo_std_plain")
        color = self._file_node(self._png("set_Base_color.png"), "vpo_color_only")
        cmds.connectAttr(f"{color}.outColor", f"{mat}.baseColor", force=True)

        self.assertIsNone(MatUtils.find_opacity_source(mat))

    def test_enable_viewport_opacity_standard_surface(self):
        """standardSurface: alpha drives every opacity channel."""
        mat = self._mat("standardSurface", "vpo_std_wire")
        opacity = self._file_node(self._png("set_Opacity.png"), "vpo_op_wire")
        cmds.connectAttr(f"{opacity}.outColor", f"{mat}.coatColor", force=True)

        results = MatUtils.enable_viewport_opacity([mat])

        self.assertEqual(results, {"vpo_std_wire": "enabled"})
        for channel in ("opacityR", "opacityG", "opacityB"):
            self.assertEqual(
                cmds.listConnections(
                    f"{mat}.{channel}", source=True, destination=False, plugs=True
                ),
                [f"{opacity}.outAlpha"],
                f"{channel} not driven by the opacity map",
            )

    def test_enable_viewport_opacity_inverts_for_classic_shader(self):
        """lambert has no opacity slot — drive transparency with 1-alpha."""
        mat = self._mat("lambert", "vpo_lambert")
        opacity = self._file_node(self._png("set_Opacity.png"), "vpo_op_lam")
        cmds.connectAttr(f"{opacity}.outColor", f"{mat}.color", force=True)

        results = MatUtils.enable_viewport_opacity([mat])

        self.assertEqual(results, {"vpo_lambert": "enabled"})
        rev = cmds.listConnections(
            f"{mat}.transparencyR", source=True, destination=False, type="reverse"
        )
        self.assertTrue(rev, "transparency should be driven through a reverse node")

    def test_enable_viewport_opacity_stingray_loads_transparent_graph(self):
        """StingrayPBS gains its opacity slots and keeps its other textures."""
        shader = mtk.GameShader()
        sr_node = shader.setup_stringray_node("vpo_sr")
        color = self._file_node(self._png("set_Base_color.png"), "vpo_sr_color")
        opacity = self._file_node(self._png("set_Opacity.png"), "vpo_sr_opacity")
        cmds.connectAttr(f"{color}.outColor", f"{sr_node}.TEX_color_map", force=True)
        cmds.setAttr(f"{sr_node}.use_color_map", 1)
        # The opacity map is in the network but has nowhere to go on this graph.
        cmds.connectAttr(
            f"{opacity}.outColor", f"{sr_node}.TEX_emissive_map", force=True
        )

        results = MatUtils.enable_viewport_opacity([sr_node])

        self.assertEqual(results, {"vpo_sr": "enabled"})
        self.assertTrue(cmds.attributeQuery("opacity", node=sr_node, exists=True))
        self.assertEqual(cmds.getAttr(f"{sr_node}.use_opacity_map"), 1)
        self.assertTrue(
            cmds.listConnections(f"{sr_node}.opacity", source=True, destination=False),
            "opacity slot left unconnected",
        )
        # The base color survived the graph swap.
        self.assertTrue(
            cmds.listConnections(f"{sr_node}.TEX_color_map", source=True),
            "base color lost when the transparent graph was loaded",
        )

    def test_enable_viewport_opacity_finds_map_on_disk(self):
        """An opacity map beside the material's textures is imported."""
        mat = self._mat("standardSurface", "vpo_disk")
        color_path = self._png("set_Base_color.png")
        self._png("set_Opacity.png")  # on disk only — not in the network
        color = self._file_node(color_path, "vpo_disk_color")
        cmds.connectAttr(f"{color}.outColor", f"{mat}.baseColor", force=True)

        results = MatUtils.enable_viewport_opacity([mat])

        self.assertEqual(results, {"vpo_disk": "enabled"})
        source = cmds.listConnections(f"{mat}.opacityR", source=True, destination=False)
        self.assertTrue(source)
        self.assertTrue(
            cmds.getAttr(f"{source[0]}.fileTextureName").endswith("set_Opacity.png")
        )

    def test_enable_viewport_opacity_alpha_source_per_map_type(self):
        """Grayscale Opacity reads luminance; packed albedo reads real alpha."""
        gray = self._mat("standardSurface", "vpo_gray")
        gray_map = self._file_node(self._png("set_Opacity.png"), "vpo_gray_op")
        cmds.connectAttr(f"{gray_map}.outColor", f"{gray}.coatColor", force=True)
        cmds.setAttr(f"{gray_map}.alphaIsLuminance", 0)

        packed = self._mat("standardSurface", "vpo_packed")
        packed_map = self._file_node(
            self._png("other_Albedo_Transparency.png"), "vpo_packed_at"
        )
        cmds.connectAttr(f"{packed_map}.outColor", f"{packed}.baseColor", force=True)
        cmds.setAttr(f"{packed_map}.alphaIsLuminance", 1)

        MatUtils.enable_viewport_opacity([gray, packed])

        self.assertEqual(
            cmds.getAttr(f"{gray_map}.alphaIsLuminance"),
            1,
            "a grayscale Opacity map must be read as luminance",
        )
        self.assertEqual(
            cmds.getAttr(f"{packed_map}.alphaIsLuminance"),
            0,
            "a packed Albedo_Transparency map must read its real alpha",
        )

    def test_enable_viewport_opacity_is_idempotent(self):
        """A second run rewires nothing and builds no duplicate reverse node."""
        mat = self._mat("lambert", "vpo_twice")
        opacity = self._file_node(self._png("set_Opacity.png"), "vpo_twice_op")
        cmds.connectAttr(f"{opacity}.outColor", f"{mat}.color", force=True)

        MatUtils.enable_viewport_opacity([mat])
        before = len(cmds.ls(type="reverse") or [])
        results = MatUtils.enable_viewport_opacity([mat])

        self.assertEqual(results, {"vpo_twice": "already enabled"})
        self.assertEqual(len(cmds.ls(type="reverse") or []), before)

    def test_enable_viewport_opacity_skips_materials_without_a_map(self):
        """No opacity map anywhere — the material is left untouched."""
        mat = self._mat("standardSurface", "vpo_skip")
        color = self._file_node(self._png("set_Base_color.png"), "vpo_skip_color")
        cmds.connectAttr(f"{color}.outColor", f"{mat}.baseColor", force=True)

        results = MatUtils.enable_viewport_opacity([mat])

        self.assertEqual(results, {"vpo_skip": "no opacity map"})
        self.assertFalse(
            cmds.listConnections(f"{mat}.opacityR", source=True, destination=False)
        )

    def test_enable_viewport_opacity_accepts_objects(self):
        """Objects resolve to their materials (same call, either input)."""
        mat = self._mat("standardSurface", "vpo_obj")
        opacity = self._file_node(self._png("set_Opacity.png"), "vpo_obj_op")
        cmds.connectAttr(f"{opacity}.outColor", f"{mat}.coatColor", force=True)

        results = MatUtils.enable_viewport_opacity([self.cube])

        self.assertEqual(results.get("vpo_obj"), "enabled")

    def test_get_mats_by_scope(self):
        """Scope resolves selection / scene consistently."""
        mat = self._mat("standardSurface", "vpo_scope")

        cmds.select(self.cube, replace=True)
        self.assertIn(mat, MatUtils.get_mats_by_scope("selected"))

        cmds.select(clear=True)
        self.assertEqual(MatUtils.get_mats_by_scope("selected"), [])
        self.assertIn(mat, MatUtils.get_mats_by_scope("scene"))
        with self.assertRaises(ValueError):
            MatUtils.get_mats_by_scope("everything")

    def test_set_transparency_algorithm(self):
        """Named viewport transparency modes map to their index."""
        self.assertTrue(MatUtils.set_transparency_algorithm("depth_peeling"))
        self.assertEqual(
            cmds.getAttr("hardwareRenderingGlobals.transparencyAlgorithm"), 3
        )
        self.assertFalse(MatUtils.set_transparency_algorithm("nonsense"))


class TestTextureFileNodeCompoundPlugs(MayaTkTestCase):
    """A packed map wired per-CHANNEL must still resolve to its file node.

    Reproduces the ROOM_ENV production topology exactly (read off the ASCII
    scene): one packed ORM feeds three StingrayPBS slots, but only the AO slot
    takes the whole ``outColor`` -- roughness and metallic take ``outColorG`` /
    ``outColorB`` into the CHILD plugs of their float3 compounds
    (``TEX_roughness_mapX/Y/Z``). ``listConnections`` on a compound does not
    report its children's connections, so the resolver saw the AO binding and
    nothing else, ``_read_metallic_roughness`` emitted no section (it refuses an
    occlusion-only entry, correctly), and the GLB shipped FBX2glTF's scalar
    fallback: roughness flat 0.329 and metallic flat 0.0 against a source
    carrying 223 and 256 distinct values.

    Built with addAttr rather than a real StingrayPBS so it runs without the
    plugin -- the compound shape is what matters, not the shader type.
    """

    def setUp(self):
        super().setUp()
        self.mat = cmds.shadingNode("lambert", asShader=True, name="packedMat")
        self.file = cmds.shadingNode("file", asTexture=True, name="packedORM")

    def _compound(self, name):
        cmds.addAttr(self.mat, longName=name, attributeType="float3", usedAsColor=True)
        for axis in "XYZ":
            cmds.addAttr(
                self.mat,
                longName=f"{name}{axis}",
                attributeType="float",
                parent=name,
            )
        return f"{self.mat}.{name}"

    def test_a_child_plug_connection_resolves_to_the_file_node(self):
        plug = self._compound("TEX_roughness_map")
        for axis in "XYZ":
            cmds.connectAttr(f"{self.file}.outColorG", f"{plug}{axis}")
        # The parent plug itself is deliberately left unconnected: that is the
        # whole point, and querying it is what used to return nothing.
        self.assertEqual(
            cmds.listConnections(plug, source=True, destination=False, type="file"),
            None,
            "precondition: Maya does not surface child connections on the parent",
        )
        self.assertEqual(
            MatUtils.get_texture_file_node(self.mat, "TEX_roughness_map"), self.file
        )

    def test_a_parent_plug_connection_still_resolves(self):
        """The AO slot's whole-outColor wiring must be unaffected."""
        plug = self._compound("TEX_ao_map")
        cmds.connectAttr(f"{self.file}.outColor", plug)
        self.assertEqual(
            MatUtils.get_texture_file_node(self.mat, "TEX_ao_map"), self.file
        )

    def test_an_unconnected_compound_still_resolves_to_nothing(self):
        """Descending into children must not invent a binding."""
        self._compound("TEX_metallic_map")
        self.assertIsNone(MatUtils.get_texture_file_node(self.mat, "TEX_metallic_map"))

    def test_the_parent_binding_keeps_precedence_over_a_child(self):
        """Both can be connected at once, so the order is a real decision.

        Probe-measured on Maya 2025: connecting a child AFTER the parent is
        ALLOWED and both survive -- the mutual exclusion this fix was first
        written assuming does not exist. The parent is the primary binding, so
        the child descent runs only once the parent (including its follow
        chain) has yielded nothing, which keeps the change purely additive to
        every graph that already resolved.
        """
        plug = self._compound("TEX_color_map")
        parent_file = cmds.shadingNode("file", asTexture=True, name="parentFile")
        cmds.connectAttr(f"{parent_file}.outColor", plug, force=True)
        cmds.connectAttr(f"{self.file}.outColorG", f"{plug}X", force=True)

        self.assertEqual(
            cmds.listConnections(plug, source=True, destination=False, type="file"),
            [parent_file],
            "precondition: Maya kept BOTH connections",
        )
        self.assertEqual(
            MatUtils.get_texture_file_node(self.mat, "TEX_color_map"), parent_file
        )


def _stingray_graph():
    """Path to the shipped Standard.sfx, or None when ShaderFX is unavailable.

    Discovered rather than hard-coded: the presets path is version-specific,
    and a wrong constant would turn a real failure into a skip.
    """
    import glob

    try:
        if not cmds.pluginInfo("shaderFXPlugin", query=True, loaded=True):
            cmds.loadPlugin("shaderFXPlugin", quiet=True)
    except RuntimeError:
        return None
    root = os.environ.get("MAYA_LOCATION")
    if not root:
        return None
    hits = glob.glob(
        os.path.join(
            root, "presets", "ShaderFX", "Scenes", "StingrayPBS", "Standard.sfx"
        )
    )
    return hits[0] if hits else None


class TestStingrayPackedOrmReachesTheRecord(MayaTkTestCase):
    """The production topology, end to end through three layers.

    The compound-plug tests above use a synthetic float3 on a lambert, which
    pins the MECHANISM but takes StingrayPBS's attribute names on trust. This
    builds the real thing and walks resolver -> MatManifest -> the materials
    record (``MaterialRecords``),
    because that whole chain is what shipped a room with flat roughness and
    metallic: `ShaderAttributeMap` naming a slot StingrayPBS does not actually
    expose would fail here and nowhere else.

    Note StingrayPBS's slots are GRAPH-DEPENDENT -- a bare node has no `TEX_*`
    attributes at all until a ShaderFX graph is loaded, so the graph load is
    part of the fixture rather than an optimization.
    """

    def setUp(self):
        super().setUp()
        self.graph = _stingray_graph()
        if not self.graph:
            self.skipTest("ShaderFX / StingrayPBS unavailable in this Maya")
        self.mat = cmds.shadingNode("StingrayPBS", asShader=True, name="MAT_PROBE")
        cmds.shaderfx(sfxnode=self.mat, loadGraph=self.graph)

    def test_one_packed_orm_feeding_three_slots_states_all_three(self):
        from mayatk.mat_utils.mat_manifest import MatManifest
        from mayatk.env_utils.material_records import MaterialRecords

        f = cmds.shadingNode("file", asTexture=True, name="PROBE_ORM")
        cmds.setAttr(f + ".fileTextureName", "C:/probe/PROBE_ORM.png", type="string")

        # Exactly as the production scene wires it: the whole outColor into the
        # AO parent, single channels into the roughness/metallic CHILD plugs.
        cmds.connectAttr(f"{f}.outColor", f"{self.mat}.TEX_ao_map", force=True)
        for attr, src in (
            ("TEX_roughness_map", "outColorG"),
            ("TEX_metallic_map", "outColorB"),
        ):
            for axis in "XYZ":
                cmds.connectAttr(f"{f}.{src}", f"{self.mat}.{attr}{axis}", force=True)

        # A StingrayPBS samples a map only while its use switch is on.
        for switch in ("use_ao_map", "use_roughness_map", "use_metallic_map"):
            cmds.setAttr(f"{self.mat}.{switch}", 1)

        cube = cmds.polyCube(name="probeCube")[0]
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name="probeSG"
        )
        cmds.connectAttr(f"{self.mat}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(cube, edit=True, forceElement=sg)

        slots = (MatManifest.build([cube]).get("materials", {}) or {}).get(self.mat, {})
        self.assertIn("roughness", slots)
        self.assertIn("metallic", slots)
        self.assertIn("ambientOcclusion", slots)

        entry = next(e for e in MaterialRecords.entries([cube]) if e["name"] == self.mat)
        self.assertEqual(
            {
                entry.get(field)
                for field in ("metallicTexture", "roughnessTexture", "occlusionTexture")
            },
            {"PROBE_ORM.png"},
            "the one packed map states all three slots, by file name",
        )


class TestTexturePathTokens(MayaTkTestCase):
    """Every token a Maya file node can carry must resolve, not just ``<UDIM>``.

    ``_texture_exists`` is the shared validity-check primitive behind
    ``resolve_path(search=False)``, its repair hunt, ``_absolute_texture_path``
    and ``check_valid_paths``.  It used to substitute only the literal,
    case-sensitive string ``"<UDIM>"`` before ``os.path.exists``, so a
    ``<uvtile>`` / ``<u>_<v>`` / ``<f>`` pattern failed the check and every one
    of those callers reported a perfectly good texture as unresolvable --
    ``TaskManager._export_texture_sources`` dropped such nodes outright at its
    ``if not resolved: continue`` gate.

    Added: 2026-08-17
    """

    def setUp(self):
        super().setUp()
        import pythontk as ptk

        store = ptk.TempArtifacts("mtk_tex_tokens", policy="scoped")
        self.addCleanup(store.cleanup, True)
        self.tex_dir = store.dir_path()
        for name in (
            "tex.1001.png",
            "tex.u1_v1.png",
            "seq.0010.exr",
            "seq.0011.exr",
        ):
            with open(os.path.join(self.tex_dir, name), "wb") as f:
                f.write(b"DATA")

    def _p(self, name):
        return os.path.join(self.tex_dir, name).replace("\\", "/")

    def test_texture_exists_accepts_every_tile_and_frame_token(self):
        """One token table, not one special case per token."""
        for pattern in (
            "tex.<UDIM>.png",
            "tex.<udim>.png",  # case-insensitive: Maya writes either
            "tex.<uvtile>.png",
            "tex.<UVTILE>.png",
            "tex.<u>_<v>.png",
            "tex.<U>_<V>.png",
            "seq.<f>.exr",
            "seq.<frame>.exr",
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(
                    MatUtils._texture_exists(self._p(pattern)),
                    f"{pattern} has a matching file on disk",
                )

    def test_texture_exists_still_rejects_a_pattern_with_no_file(self):
        """Generalizing must not turn the check into "any token is fine"."""
        for pattern in (
            "nope.<UDIM>.png",
            "nope.<uvtile>.png",
            "nope.<u>_<v>.png",
            "nope.<f>.exr",
        ):
            with self.subTest(pattern=pattern):
                self.assertFalse(MatUtils._texture_exists(self._p(pattern)))

    def test_probe_path_maps_each_token_to_its_own_candidate(self):
        """``<uvtile>`` is NOT ``1001``; ``<f>`` has no fixed first value."""
        probe = MatUtils.probe_texture_path
        self.assertEqual(
            os.path.normcase(probe(self._p("tex.<UDIM>.png"))),
            os.path.normcase(self._p("tex.1001.png")),
        )
        self.assertEqual(
            os.path.normcase(probe(self._p("tex.<uvtile>.png"))),
            os.path.normcase(self._p("tex.u1_v1.png")),
        )
        self.assertEqual(
            os.path.normcase(probe(self._p("tex.<u>_<v>.png"))),
            os.path.normcase(self._p("tex.u1_v1.png")),
        )
        # <f> globs for the first frame ACTUALLY on disk (0010, not 0001).
        self.assertEqual(
            os.path.normcase(probe(self._p("seq.<f>.exr"))),
            os.path.normcase(self._p("seq.0010.exr")),
        )
        self.assertIsNone(probe(self._p("gone.<f>.exr")))
        # Token-free paths pass through untouched, existing or not.
        self.assertEqual(probe(self._p("plain.png")), self._p("plain.png"))
        self.assertIsNone(probe(""))

    def test_resolve_path_no_search_returns_the_pattern_for_every_token(self):
        """The pattern comes back intact -- callers collapse it themselves."""
        for pattern in (
            "tex.<UDIM>.png",
            "tex.<uvtile>.png",
            "tex.<u>_<v>.png",
            "seq.<f>.exr",
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    MatUtils.resolve_path(self._p(pattern), search=False),
                    self._p(pattern),
                )
        self.assertIsNone(
            MatUtils.resolve_path(self._p("gone.<f>.exr"), search=False),
            "a frame token with no frame on disk is still unresolvable",
        )

    def test_texture_exists_tolerates_glob_magic_in_the_directory(self):
        """A ``[`` in a folder name must not silently break the frame glob."""
        odd_dir = os.path.join(self.tex_dir, "sh[ot]_01")
        os.makedirs(odd_dir, exist_ok=True)
        with open(os.path.join(odd_dir, "odd.0005.exr"), "wb") as f:
            f.write(b"DATA")
        pattern = os.path.join(odd_dir, "odd.<f>.exr").replace("\\", "/")
        self.assertTrue(MatUtils._texture_exists(pattern))
        self.assertEqual(
            os.path.normcase(MatUtils.probe_texture_path(pattern)),
            os.path.normcase(os.path.join(odd_dir, "odd.0005.exr").replace("\\", "/")),
        )

    # -- the public probe, and the comparison contract that hangs off it -----

    def test_probe_texture_path_is_the_one_name_for_the_token_table(self):
        """There is exactly ONE probe method, and it is the public one.

        TaskManager.check_valid_paths needs a CONCRETE file (resolve_path
        deliberately keeps the token), and every caller that rolled its own
        collapse handled only <UDIM>. This used to be a public name forwarding
        verbatim to a private twin; the pair is collapsed, and a re-introduced
        alias would put callers back to guessing which one to reach for.
        """
        pattern = os.path.join(self.tex_dir, "tile.<UDIM>.png").replace("\\", "/")
        self.assertEqual(
            os.path.normcase(MatUtils.probe_texture_path(pattern)),
            os.path.normcase(
                os.path.join(self.tex_dir, "tile.1001.png").replace("\\", "/")
            ),
        )
        self.assertFalse(hasattr(MatUtils, "_texture_probe_path"))

    def test_probe_falls_back_to_a_real_tile_when_the_stand_in_is_absent(self):
        """A set does not have to START at 1001 -- 1002-1005 is routine.

        The probe substituted the fixed stand-in and returned it WITHOUT
        asking the disk, so such a set probed to a name that is not there.
        Everything built on it then called the set missing: the Scene
        Exporter's check_valid_paths reported it and
        resolve_invalid_texture_paths rebound the node by basename, while the
        Texture Path Editor -- which asks texture_tiles -- painted it green.
        Added: 2026-08-25
        """
        for name in ("late.1002.png", "late.1003.png"):
            with open(os.path.join(self.tex_dir, name), "wb") as f:
                f.write(b"DATA")
        pattern = os.path.join(self.tex_dir, "late.<UDIM>.png").replace("\\", "/")

        self.assertEqual(
            os.path.normcase(MatUtils.probe_texture_path(pattern)),
            os.path.normcase(
                os.path.join(self.tex_dir, "late.1002.png").replace("\\", "/")
            ),
        )
        self.assertTrue(MatUtils._texture_exists(pattern))

    def test_probe_prefers_the_stand_in_when_it_is_really_there(self):
        """The representative must stay stable across a run, so 1001 wins."""
        for name in ("both.1001.png", "both.1002.png"):
            with open(os.path.join(self.tex_dir, name), "wb") as f:
                f.write(b"DATA")
        pattern = os.path.join(self.tex_dir, "both.<UDIM>.png").replace("\\", "/")

        self.assertEqual(
            os.path.normcase(MatUtils.probe_texture_path(pattern)),
            os.path.normcase(
                os.path.join(self.tex_dir, "both.1001.png").replace("\\", "/")
            ),
        )

    def test_a_set_with_nothing_on_disk_still_probes_to_the_stand_in(self):
        """``probe != path`` is the "carries a token" test -- it must hold even
        when the set is genuinely missing, or check_valid_paths misclassifies
        it as an FBX working-directory problem."""
        pattern = os.path.join(self.tex_dir, "ghost.<UDIM>.png").replace("\\", "/")
        self.assertEqual(
            os.path.normcase(MatUtils.probe_texture_path(pattern)),
            os.path.normcase(
                os.path.join(self.tex_dir, "ghost.1001.png").replace("\\", "/")
            ),
        )
        self.assertFalse(MatUtils._texture_exists(pattern))

    def test_a_token_free_path_probes_back_unchanged(self):
        """``probe == path`` is how a caller tells "no token" from "token".

        check_valid_paths classifies on exactly this: a path that probes back
        unchanged and does not exist is an FBX working-directory problem, while
        one that probed to something else (or to None) carries a tile/frame
        pattern, for which "Auto Set Workspace" is the wrong remedy. If this
        ever returns None for a token-free missing path, that classification
        silently inverts.
        """
        missing = os.path.join(self.tex_dir, "no_such_texture.png").replace("\\", "/")
        self.assertEqual(MatUtils.probe_texture_path(missing), missing)

        for token in ("<UDIM>", "<uvtile>", "<u>_<v>", "<f>", "<frame>"):
            with self.subTest(token=token):
                pattern = os.path.join(self.tex_dir, "t.{}.png".format(token)).replace(
                    "\\", "/"
                )
                self.assertNotEqual(
                    MatUtils.probe_texture_path(pattern),
                    pattern,
                    "a tokened path must not probe back unchanged",
                )

    # -- the SET the pattern denotes, not just its representative -----------

    def test_texture_tiles_returns_every_file_a_token_pattern_denotes(self):
        """The set counterpart of ``probe_texture_path``.

        A caller that has to RELOCATE a texture needs every tile, not the one
        representative -- and each that rolled its own glob substituted only
        ``<UDIM>``, so a ``<uvtile>`` / ``<f>`` set relocated nothing while
        its node was repathed to the destination regardless (the Texture Path
        Editor's Set Texture Directory, verified 2026-08-25).

        Added: 2026-08-25
        """
        for token, expected in (
            ("<UDIM>", ["tex.1001.png"]),
            ("<uvtile>", ["tex.u1_v1.png"]),
        ):
            with self.subTest(token=token):
                tiles = MatUtils.texture_tiles(self._p("tex.{}.png".format(token)))
                self.assertEqual([os.path.basename(t) for t in tiles], expected)

    def test_texture_tiles_returns_a_frame_sequence_in_order(self):
        tiles = MatUtils.texture_tiles(self._p("seq.<f>.exr"))
        self.assertEqual(
            [os.path.basename(t) for t in tiles], ["seq.0010.exr", "seq.0011.exr"]
        )

    def test_texture_tiles_of_a_token_free_path_is_the_file_itself(self):
        """...and empty when it is not on disk -- the list IS the existence
        verdict, so a caller never has to ask twice."""
        self.assertEqual(
            MatUtils.texture_tiles(self._p("tex.1001.png")), [self._p("tex.1001.png")]
        )
        self.assertEqual(MatUtils.texture_tiles(self._p("nope.png")), [])
        self.assertEqual(MatUtils.texture_tiles(""), [])

    def test_is_frame_sequence_tells_frames_from_tiles(self):
        """Frames load one at a time, tiles all at once -- a cost needs the split."""
        for path in ("fire.<f>.png", "fire.<FRAME>.png", "a.<UDIM>.<f>.png"):
            self.assertTrue(MatUtils.is_frame_sequence(path), path)
        for path in ("rock.<UDIM>.png", "t_<u>_<v>.png", "t.<uvtile>.png", "a.png", ""):
            self.assertFalse(MatUtils.is_frame_sequence(path), path)

    def test_texture_tiles_finds_a_set_that_does_not_start_at_1001(self):
        """A set running 1002-1005 is there, and BOTH primitives now say so.

        This used to pin the opposite: ``_texture_exists`` probed the fixed
        stand-in (``1001``) and nothing else, so the same set read as MISSING
        through it while reading as present here. That divergence is what let
        the Scene Exporter report a healthy tile set as a missing texture and
        rebind its node by basename, while the Texture Path Editor -- which
        asks the tiles -- painted it green (reported 2026-08-25, alongside the
        rule-relative case). ``probe_texture_path`` now prefers the stand-in
        but falls back to the set's first real tile, so the two agree.

        Added: 2026-08-25
        """
        import pythontk as ptk

        store = ptk.TempArtifacts("mtk_tex_tiles_1002", policy="scoped")
        self.addCleanup(store.cleanup, True)
        tex_dir = store.dir_path()  # a fresh directory per CALL — resolve once
        for tile in ("1002", "1003"):
            with open(os.path.join(tex_dir, f"rock.{tile}.png"), "wb") as f:
                f.write(b"DATA")
        pattern = os.path.join(tex_dir, "rock.<UDIM>.png").replace("\\", "/")

        self.assertEqual(
            [os.path.basename(t) for t in MatUtils.texture_tiles(pattern)],
            ["rock.1002.png", "rock.1003.png"],
        )
        self.assertTrue(
            MatUtils._texture_exists(pattern),
            "the probe must fall back to a real tile, or every consumer of it "
            "calls this set missing while texture_tiles calls it present",
        )

    def test_texture_tiles_of_a_pattern_with_nothing_on_disk_is_empty(self):
        self.assertEqual(MatUtils.texture_tiles(self._p("absent.<UDIM>.png")), [])

    def test_texture_tiles_does_not_treat_the_directory_as_a_glob(self):
        """A folder named ``sh[ot]_01`` must not swallow the match -- the same
        escaping ``probe_texture_path`` does for the frame branch."""
        import pythontk as ptk

        store = ptk.TempArtifacts("mtk_tex_tiles_glob", policy="scoped")
        self.addCleanup(store.cleanup, True)
        odd = os.path.join(store.dir_path(), "sh[ot]_01")
        os.makedirs(odd, exist_ok=True)
        with open(os.path.join(odd, "t.1001.png"), "wb") as f:
            f.write(b"DATA")
        pattern = os.path.join(odd, "t.<UDIM>.png").replace("\\", "/")
        self.assertEqual(
            [os.path.basename(t) for t in MatUtils.texture_tiles(pattern)],
            ["t.1001.png"],
        )


class TestRenameTextures(MayaTkTestCase):
    """Renaming a texture file, and syncing a material's names to one base.

    A texture is referenced by NAME, so renaming its file in Explorer left
    every node reading it pointing at nothing. ``rename_texture_file`` renames
    and repoints together; ``sync_material_names`` names a material, its
    textures and their file nodes for one base. Added: 2026-10-04
    """

    def setUp(self):
        super().setUp()
        import pythontk as ptk

        store = ptk.TempArtifacts("mtk_tex_rename", policy="scoped")
        self.addCleanup(store.cleanup, True)
        self.dir = store.dir_path().replace("\\", "/")
        # The folder is the project: sync renames only the project's own files.
        self.addCleanup(cmds.workspace, cmds.workspace(q=True, rd=True), o=True)
        cmds.workspace(self.dir, openWorkspace=True)
        for name in (
            "rock_Base_Color.1001.png",
            "rock_Base_Color.1002.png",
            "rock_Normal.png",
        ):
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(b"DATA")
        self.mat = cmds.shadingNode("lambert", asShader=True, name="rock_MAT")
        self.color = self._file("rock_Base_Color_file", "rock_Base_Color.<UDIM>.png")
        cmds.connectAttr(f"{self.color}.outColor", f"{self.mat}.color")
        self.normal = self._file("rock_Normal_file", "rock_Normal.png")
        cmds.connectAttr(f"{self.normal}.outAlpha", f"{self.mat}.diffuse")

    def _file(self, name, texture):
        from mayatk.node_utils.attributes._attributes import Attributes

        node = cmds.shadingNode("file", asTexture=True, name=name)
        Attributes.set_plug_literal(f"{node}.fileTextureName", f"{self.dir}/{texture}")
        return node

    def listing(self):
        return sorted(os.listdir(self.dir))

    def test_a_rename_repoints_every_node_on_the_file_and_undoes_whole(self):
        twin = self._file("twin_file", "rock_Normal.png")  # another reader
        cmds.undoInfo(state=True)
        cmds.undoInfo(openChunk=True)
        try:
            result = MatUtils.rename_texture_file(
                f"{self.dir}/rock_Normal.png", "stone_Normal.png"
            )
        finally:
            cmds.undoInfo(closeChunk=True)
        self.assertEqual(sorted(result["nodes"]), sorted([self.normal, twin]))
        self.assertIn("stone_Normal.png", self.listing())
        for node in (self.normal, twin):
            self.assertEqual(
                cmds.getAttr(f"{node}.fileTextureName"), f"{self.dir}/stone_Normal.png"
            )
        cmds.undo()
        self.assertIn("rock_Normal.png", self.listing(), "undo renames it back")
        self.assertEqual(
            cmds.getAttr(f"{self.normal}.fileTextureName"),
            f"{self.dir}/rock_Normal.png",
        )

    def test_a_backslash_path_keeps_its_folder(self):
        """The folder split took only ``/``: a Windows-spelled path was
        repointed at the bare new NAME, its folder gone."""
        from mayatk.node_utils.attributes._attributes import Attributes

        windows = self.dir.replace("/", "\\")
        Attributes.set_plug_literal(
            f"{self.normal}.fileTextureName", f"{windows}\\rock_Normal.png"
        )
        MatUtils.rename_texture_file(f"{self.dir}/rock_Normal.png", "stone_Normal.png")
        self.assertEqual(
            cmds.getAttr(f"{self.normal}.fileTextureName"),
            f"{windows}\\stone_Normal.png",
        )

    def test_a_tile_set_renames_every_tile_and_keeps_its_token(self):
        MatUtils.rename_texture_file(
            cmds.getAttr(f"{self.color}.fileTextureName"), "stone_Base_Color.<UDIM>.png"
        )
        self.assertIn("stone_Base_Color.1001.png", self.listing())
        self.assertIn("stone_Base_Color.1002.png", self.listing())
        self.assertTrue(
            cmds.getAttr(f"{self.color}.fileTextureName").endswith(
                "/stone_Base_Color.<UDIM>.png"
            )
        )

    def test_sync_names_the_material_textures_and_file_nodes_for_one_base(self):
        result = MatUtils.sync_material_names(
            self.mat,
            "stone",
            material_affix=("", "_MAT"),
            file_node_affix=("", "_file"),
        )
        self.assertEqual(result["material"][1], "stone_MAT")
        self.assertTrue(cmds.objExists("stone_MAT"))
        self.assertEqual(
            self.listing(),
            [
                "stone_Base_Color.1001.png",
                "stone_Base_Color.1002.png",
                "stone_Normal.png",
            ],
        )
        self.assertTrue(cmds.objExists("stone_Base_Color_file"))
        self.assertTrue(cmds.objExists("stone_Normal_file"))
        self.assertTrue(
            cmds.getAttr("stone_Normal_file.fileTextureName").endswith(
                "/stone_Normal.png"
            )
        )

    def test_sync_refuses_the_lot_when_one_rename_would_collide(self):
        with open(os.path.join(self.dir, "stone_Normal.png"), "wb") as f:
            f.write(b"OTHER")
        with self.assertRaises(ValueError):
            MatUtils.sync_material_names(self.mat, "stone", material_affix=("", "_MAT"))
        self.assertTrue(cmds.objExists("rock_MAT"), "nothing renamed")
        self.assertIn("rock_Base_Color.1001.png", self.listing())

    def test_a_sync_failing_part_way_puts_back_what_it_renamed(self):
        """A file held open by another app (WinError 32) failed the second
        rename of a sync, leaving the first file on its new name while the
        material, its nodes and lightmap kept the old (review, 2026-10-05). The
        done renames are put back before the error is raised, which says so."""
        from unittest import mock

        import pythontk as ptk

        before = self.listing()
        stored = {
            node: cmds.getAttr(f"{node}.fileTextureName")
            for node in (self.color, self.normal)
        }
        real = ptk.TiledPath.rename
        calls = []

        def locked(path, new_name, dry_run=False):
            if not dry_run:
                calls.append(new_name)
                if len(calls) == 2:  # the second file is held open
                    raise PermissionError(13, "in use by another process", path)
            return real(path, new_name, dry_run=dry_run)

        with mock.patch.object(ptk.TiledPath, "rename", side_effect=locked):
            with self.assertRaises((ValueError, OSError)) as caught:
                MatUtils.sync_material_names(
                    self.mat, "stone", material_affix=("", "_MAT")
                )
        self.assertIn("put back", str(caught.exception))
        self.assertEqual(self.listing(), before)
        self.assertTrue(cmds.objExists("rock_MAT"), "the material keeps its name")
        for node, path in stored.items():
            self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), path)

    def test_sync_follows_the_material_s_own_texture_set_only(self):
        """A StingrayPBS wears environment maps (``diffuse_cube.dds``) beside
        its own set; sync renamed those to the material's base too -- a file
        three materials and another project read, under a name meaning
        nothing. The set is the baker's (``MapFactory.dominant_texture_set``).
        Production PLAYGROUND scene, 2026-10-04.

        Left alone AND reported, as the toggle's tooltip says: it was skipped
        silently, so a sync that left a map behind did not say so.
        """
        with open(os.path.join(self.dir, "env_cube.dds"), "wb") as f:
            f.write(b"CUBE")
        cube = self._file("env_cube_file", "env_cube.dds")
        cmds.connectAttr(f"{cube}.outAlpha", f"{self.mat}.translucence")
        result = MatUtils.sync_material_names(
            self.mat, "stone", material_affix=("", "_MAT")
        )
        self.assertIn("env_cube.dds", self.listing())
        self.assertIn("stone_Normal.png", self.listing())
        self.assertTrue(cmds.objExists("env_cube_file"), "its node keeps its name")
        self.assertEqual(
            len([r for r in result["skipped"] if "env_cube.dds" in r]), 1, "reported"
        )

    def test_sync_leaves_a_file_outside_the_project_its_name(self):
        """Another project's file is that project's too: renaming it broke
        every scene reading it there."""
        import pythontk as ptk

        store = ptk.TempArtifacts("mtk_tex_outside", policy="scoped")
        self.addCleanup(store.cleanup, True)
        outside = store.dir_path().replace("\\", "/")
        with open(os.path.join(outside, "rock_Roughness.png"), "wb") as f:
            f.write(b"DATA")
        node = cmds.shadingNode("file", asTexture=True, name="rough_file")
        cmds.setAttr(
            f"{node}.fileTextureName", f"{outside}/rock_Roughness.png", type="string"
        )
        cmds.connectAttr(f"{node}.outColor", f"{self.mat}.ambientColor")
        result = MatUtils.sync_material_names(
            self.mat, "stone", material_affix=("", "_MAT")
        )
        self.assertEqual(os.listdir(outside), ["rock_Roughness.png"])
        node = dict(result["file_nodes"])[node]
        self.assertEqual(node, "rock_Roughness", "named after the file it reads")
        self.assertTrue(
            cmds.getAttr(f"{node}.fileTextureName").endswith("/rock_Roughness.png")
        )
        self.assertTrue([r for r in result["skipped"] if "rock_Roughness" in r])
        self.assertIn("stone_Normal.png", self.listing(), "the project's own follow")

    def _baked_lightmaps(self):
        """Two baked sets' maps on disk, bound by their markers: this set's
        ``rock_Lightmap_1.exr`` and another set's ``rockery_Lightmap.exr``."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import (
            LightmapRecords,
        )

        maps = {
            "rock_GEO": "rock_Lightmap_1.exr",
            "rockery_GEO": "rockery_Lightmap.exr",
        }
        for obj, name in maps.items():
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(b"EXR")
            cmds.polyCube(name=obj)
            LightmapRecords._write_marker(
                obj,
                {"map": name, "uv_set": "map1", "intensity": 1.0, "mode": "separated"},
            )
        LightmapRecords._save_folder_hints({n.lower(): self.dir for n in maps.values()})
        return LightmapRecords

    def test_sync_takes_the_set_s_lightmap_along(self):
        """A bake names its map after the texture set it lights
        (``<base>_Lightmap[_N].exr``) and the markers bind it by that name, so
        a renamed set left its lightmap on the old name."""
        LightmapRecords = self._baked_lightmaps()
        result = MatUtils.sync_material_names(
            self.mat, "stone", material_affix=("", "_MAT"), lightmaps=LightmapRecords
        )
        self.assertEqual(
            [(old, new) for _path, old, new in result["lightmaps"]],
            [("rock_Lightmap_1.exr", "stone_Lightmap_1.exr")],
        )
        self.assertIn("stone_Lightmap_1.exr", self.listing())
        self.assertIn("rockery_Lightmap.exr", self.listing(), "another set stays")
        self.assertEqual(
            LightmapRecords.lightmap_info("rock_GEO")["map"], "stone_Lightmap_1.exr"
        )

    def test_sync_without_the_lightmap_records_leaves_the_lightmap(self):
        """The records are injected (the Texture Path Editor passes the ones it
        holds): mat_utils sits below light_utils, and importing them broke the
        layer gate. Without them the set's lightmap is not followed."""
        LightmapRecords = self._baked_lightmaps()
        result = MatUtils.sync_material_names(
            self.mat, "stone", material_affix=("", "_MAT")
        )
        self.assertEqual(result["lightmaps"], [])
        self.assertIn("rock_Lightmap_1.exr", self.listing())
        self.assertEqual(
            LightmapRecords.lightmap_info("rock_GEO")["map"], "rock_Lightmap_1.exr"
        )

    def test_sync_renames_the_shading_group_and_its_companion_shaders(self):
        """Names built on the material's (Maya's ``<material>SG``, an Arnold
        ``<material>_ai`` beside it) follow it; the members are not its names."""
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        sg = cmds.rename(sg, "rock_MATSG")
        cmds.connectAttr(f"{self.mat}.outColor", f"{sg}.surfaceShader")
        ai = cmds.shadingNode("lambert", asShader=True, name="rock_MAT_ai")
        cmds.connectAttr(f"{ai}.outColor", f"{sg}.volumeShader")
        cube = cmds.polyCube(name="rock_MAT_GEO")[0]
        cmds.sets(cube, edit=True, forceElement=sg)
        MatUtils.sync_material_names(self.mat, "stone", material_affix=("", "_MAT"))
        for name in ("stone_MAT", "stone_MATSG", "stone_MAT_ai", "rock_MAT_GEO"):
            self.assertTrue(cmds.objExists(name), name)

    def test_a_shading_group_named_after_an_older_material_takes_maya_s_spelling(self):
        """The production table's group still carried a long-gone material's
        name (``..._UVChannel_1_MATSG`` under ``SolderingTable_MAT``)."""
        sg = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        sg = cmds.rename(sg, "long_gone_MATSG")
        cmds.connectAttr(f"{self.mat}.outColor", f"{sg}.surfaceShader")
        result = MatUtils.sync_material_names(
            self.mat, "stone", material_affix=("", "_MAT")
        )
        self.assertEqual(result["companions"], [("long_gone_MATSG", "stone_MATSG")])

    def test_a_default_material_refuses_before_anything_changes(self):
        node = self._file("lambert1_file", "rock_Normal.png")
        cmds.connectAttr(f"{node}.outColor", "lambert1.color", force=True)
        with self.assertRaises(ValueError):
            MatUtils.sync_material_names("lambert1", "stone")
        self.assertTrue(cmds.objExists("lambert1"))
        self.assertIn("rock_Normal.png", self.listing(), "no file renamed either")


class TestStingrayGraphIdentity(MayaTkTestCase):
    """``get_stingray_opacity_mode`` reads the loaded graph back off the node.

    A StingrayPBS node's attributes come from its ShaderFX graph, so the
    graph is identified by the slot only it exposes. Every route that has to
    NAME the graph (a slot-miss report, a transparency check) reads it here
    rather than probing an attribute of its own.
    """

    def test_each_stock_graph_reads_back_as_its_mode(self):
        for mode in ("none", "masked", "transparent"):
            with self.subTest(mode=mode):
                mat = MatUtils.create_stingray_shader(f"sgi_{mode}", opacity_mode=mode)
                self.assertEqual(MatUtils.get_stingray_opacity_mode(mat), mode)

    def test_bare_and_foreign_nodes_read_as_none(self):
        cmds.loadPlugin("shaderFXPlugin", quiet=True)
        bare = cmds.shadingNode("StingrayPBS", asShader=True, name="sgi_bare")
        self.assertIsNone(
            MatUtils.get_stingray_opacity_mode(bare), "no graph loaded yet"
        )
        std = cmds.shadingNode("standardSurface", asShader=True, name="sgi_std")
        self.assertIsNone(
            MatUtils.get_stingray_opacity_mode(std),
            "standardSurface has an `opacity` attribute of its own",
        )

    def test_ensure_transparent_graph_upgrades_a_masked_material(self):
        """``use_opacity_map`` exists on the MASKED graph too.

        Keying on it let a masked material (what ``ShaderConverter`` builds
        from any standardSurface with opacity) pass as transparent, so the
        fade-material path went on to connect a ``.opacity`` that was never
        there. The test is the scalar slot itself.
        """
        mat = MatUtils.create_stingray_shader("sgi_upgrade", opacity_mode="masked")
        self.assertFalse(
            cmds.attributeQuery("opacity", node=mat, exists=True), "premise"
        )
        self.assertTrue(MatUtils.ensure_transparent_graph(mat))
        self.assertEqual(MatUtils.get_stingray_opacity_mode(mat), "transparent")
        self.assertTrue(cmds.attributeQuery("opacity", node=mat, exists=True))


class TestStingrayOpacityPresetsCarryAo(MayaTkTestCase):
    """mayatk's opacity presets are Autodesk's plus the opaque preset's AO chain.

    Probed live (Maya 2025): Autodesk's ``Standard_Masked.sfx`` and
    ``Standard_Transparent.sfx`` leave the Standard Base's 'Ambient Occlusion'
    socket free, so every opacity material lost its AO in the viewport, the FBX
    (no ``Maya|TEX_ao_map``) and the GLB's ORM. The shipped ``_AO`` presets add
    the chain with Autodesk's own slot names.
    """

    def test_resolves_to_the_shipped_presets(self):
        for mode in ("masked", "transparent"):
            path = MatUtils.resolve_stingray_graph(mode)
            self.assertTrue(path and os.path.exists(path), mode)
            self.assertIn(os.sep + "shaderfx" + os.sep, path, f"{mode}: {path}")
        opaque = MatUtils.resolve_stingray_graph("none")
        self.assertTrue(opaque and opaque.endswith("Standard.sfx"))

    def test_opacity_graphs_expose_ao_and_their_own_slots(self):
        for mode, own in (("masked", "TEX_mask_map"), ("transparent", "opacity")):
            mat = MatUtils.create_stingray_shader(f"ao_{mode}", opacity_mode=mode)
            for attr in ("TEX_ao_map", "use_ao_map", own, "TEX_color_map"):
                self.assertTrue(
                    cmds.attributeQuery(attr, node=mat, exists=True), f"{mode}.{attr}"
                )
            self.assertEqual(MatUtils.get_stingray_opacity_mode(mat), mode)
            self.assertIn(
                "ao_map",
                cmds.shaderfx(sfxnode=mat, getCode=True) or "",
                f"{mode}: the AO chain must reach the shader code",
            )

    def test_augmented_graph_survives_a_scene_round_trip(self):
        import pythontk as ptk

        mat = MatUtils.create_stingray_shader("ao_persist", opacity_mode="masked")
        artifacts = ptk.TempArtifacts("stingray_ao_preset", policy="scoped")
        self.addCleanup(artifacts.cleanup)
        scene = os.path.join(artifacts.dir_path(), "ao_persist.ma").replace("\\", "/")
        cmds.file(rename=scene)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(scene, open=True, force=True)
        self.assertTrue(cmds.attributeQuery("TEX_ao_map", node=mat, exists=True))
        self.assertTrue(cmds.attributeQuery("TEX_mask_map", node=mat, exists=True))
        self.assertIn("ao_map", cmds.shaderfx(sfxnode=mat, getCode=True) or "")


class TestFindTextureFilesByName(MayaTkTestCase):
    """``find_texture_files`` searches by basename too, through every token.

    Added 2026-08-26 for the lightmap dependencies (a map a bake marker names
    has no file node to search from) -- and because the walk only ever
    expanded ``<udim>``: a ``<uvtile>`` or ``<f>`` node searched for a literal
    file that cannot exist and was silently never found.
    """

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile

        self.root = tempfile.mkdtemp(prefix="find_by_name_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def _write(self, *parts):
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
        return path.replace("\\", "/")

    def test_filenames_alone_find_files_with_no_file_node(self):
        wanted = self._write("deep", "er", "room_LightMap.exr")
        self._write("deep", "other.exr")

        found = MatUtils.find_texture_files(
            filenames=["ROOM_lightmap.EXR"], source_dir=self.root, quiet=True
        )

        self.assertEqual([p.lower() for p in found], [wanted.lower()])

    def test_a_folder_of_stale_copies_is_never_searched(self):
        """The walk prunes what ``ptk.FileDependencies.WALK_SKIP_DIRS`` names,
        without case: the list here spelled ``$RECYCLE.BIN`` as FAT does, so
        NTFS's ``$Recycle.Bin`` -- and a freedesktop ``.Trash-1000`` -- were
        walked, and a deleted copy of a texture could be bound (2026-09-27)."""
        wanted = self._write("maps", "wood.png")
        for folder in ("$Recycle.Bin", ".Trash-1000", "_superseded", ".dropbox.cache"):
            self._write(folder, "wood.png")

        found = MatUtils.find_texture_files(
            filenames=["wood.png"], source_dir=self.root, quiet=True
        )

        self.assertEqual([p.lower() for p in found], [wanted.lower()])

    def test_every_token_spelling_matches_its_tiles(self):
        tiles = [
            self._write("t_u1_v1.png"),
            self._write("seq.0001.png"),
            self._write("seq.0002.png"),
        ]
        self._write("t_u1_v1.jpg")  # a different set with the same stem
        node = cmds.shadingNode("file", asTexture=True, name="seq_file")
        cmds.setAttr(
            f"{node}.fileTextureName",
            os.path.join(self.root, "seq.<f>.png"),
            type="string",
        )

        found = MatUtils.find_texture_files(
            file_nodes=[node],
            filenames=["t_<uvtile>.png"],
            source_dir=self.root,
            quiet=True,
        )

        self.assertEqual(
            sorted(p.lower() for p in found), sorted(p.lower() for p in tiles)
        )

    def test_a_udim_token_is_exactly_four_digits(self):
        """The name match is as strict as the disk glob: ``rock.<UDIM>.png``
        collects the tiles and never ``rock.thumb.png`` beside them."""
        tiles = [self._write("rock.1001.png"), self._write("rock.1012.png")]
        self._write("rock.thumb.png")

        found = MatUtils.find_texture_files(
            filenames=["rock.<UDIM>.png"], source_dir=self.root, quiet=True
        )

        self.assertEqual(
            sorted(p.lower() for p in found), sorted(p.lower() for p in tiles)
        )
        self.assertEqual(
            MatUtils.token_wildcard("rock.<UDIM>.png", None),
            "rock.[0-9][0-9][0-9][0-9].png",
        )

    def test_move_texture_files_refuses_a_different_size_collision(self):
        """The Texture Path Editor's documented collision policy, on the
        primitive that does the copying: a destination file with IDENTICAL
        content is reused (reported ok), anything else is left alone and the
        source stays out of the copied set -- it used to be overwritten.

        The "reused" fixture must be byte-identical, not merely the same
        length: equality decided on size alone is what let Move delete an
        artist's only copy of a different texture.
        """
        src_dir = os.path.join(self.root, "src")
        dest = os.path.join(self.root, "dest")
        os.makedirs(dest, exist_ok=True)
        clash = self._write("src", "clash.png")
        with open(clash, "wb") as fh:
            fh.write(b"new bytes")
        with open(os.path.join(dest, "clash.png"), "wb") as fh:
            fh.write(b"different length")
        same = self._write("src", "same.png")
        with open(same, "wb") as fh:
            fh.write(b"12345")
        with open(os.path.join(dest, "same.png"), "wb") as fh:
            fh.write(b"12345")

        copied = MatUtils.move_texture_files([clash, same], dest)

        self.assertEqual([os.path.basename(d) for _s, d in copied], ["same.png"])
        with open(os.path.join(dest, "clash.png"), "rb") as fh:
            self.assertEqual(fh.read(), b"different length", "the external survived")
        with open(os.path.join(dest, "same.png"), "rb") as fh:
            self.assertEqual(fh.read(), b"12345", "identical = reused, not rewritten")
        self.assertTrue(os.path.isfile(clash), "the refused source is untouched")
        self.assertTrue(os.path.isdir(src_dir))

    def test_move_mode_never_deletes_a_source_on_a_size_only_match(self):
        """Two different textures of the same name and size is routine.

        Uncompressed TGA/DDS/EXR/BMP at a fixed resolution always share a byte
        count, so a size-only equality test plus Move's delete_old removed the
        artist's ONLY copy of the external file and rebound the node to the
        project's unrelated image -- reported as "already up-to-date". Disk
        work sits outside the undo chunk, so nothing could be undone.
        """
        dest = os.path.join(self.root, "dest_move")
        os.makedirs(dest, exist_ok=True)

        src = self._write("src", "Metal_BaseColor.tga")
        with open(src, "wb") as fh:
            fh.write(b"AAAAAAAAAAAAAAAA")  # 16 bytes
        other = os.path.join(dest, "Metal_BaseColor.tga")
        with open(other, "wb") as fh:
            fh.write(b"BBBBBBBBBBBBBBBB")  # same 16 bytes, different image

        copied = MatUtils.move_texture_files([src], dest, delete_old=True)

        self.assertTrue(
            os.path.isfile(src), "Move deleted the artist's only copy of the source"
        )
        with open(other, "rb") as fh:
            self.assertEqual(fh.read(), b"BBBBBBBBBBBBBBBB", "destination untouched")
        self.assertEqual(
            [os.path.basename(d) for _s, d in copied],
            [],
            "a refused collision must stay out of the copied set, or the node "
            "gets repathed onto the wrong image",
        )

    def test_move_mode_into_the_same_folder_by_another_name_keeps_the_file(self):
        """A junction (or a subst / mapped drive) naming the source's own folder
        is the SAME folder. Compared as strings it read as a second one, the
        file there was "proven identical" -- it was the file itself -- and Move
        removed the redundant source: the only copy."""
        src_dir = os.path.join(self.root, "junction_src")
        os.makedirs(src_dir, exist_ok=True)
        src = os.path.join(src_dir, "only.png")
        with open(src, "wb") as fh:
            fh.write(b"the only copy")
        alias = os.path.join(self.root, "junction_alias")
        import pythontk as ptk

        if ptk.TestSandbox.link_folder(alias, src_dir) is None:
            self.skipTest("no folder link can be made here")

        copied = MatUtils.move_texture_files([src], alias, delete_old=True)

        self.assertTrue(os.path.isfile(src), "Move deleted the only copy")
        with open(src, "rb") as fh:
            self.assertEqual(fh.read(), b"the only copy")
        self.assertEqual([os.path.basename(d) for _s, d in copied], ["only.png"])

    def test_move_mode_never_deletes_a_source_whose_namesake_differs_mid_file(self):
        """Size plus a hash of the first and last 64 KB was the identity Move
        deleted on: two bakes of one map that differ only between them (a
        repaint in the middle of an uncompressed map) passed it, and the new
        bake -- the artist's only copy -- was removed for the stale one."""
        dest = os.path.join(self.root, "dest_mid")
        os.makedirs(dest, exist_ok=True)
        head, tail = b"H" * 65536, b"T" * 65536
        src = self._write("src", "Wall_BaseColor.tga")
        with open(src, "wb") as fh:
            fh.write(head + b"NEW PAINT" + tail)
        other = os.path.join(dest, "Wall_BaseColor.tga")
        with open(other, "wb") as fh:
            fh.write(head + b"OLD PAINT" + tail)

        copied = MatUtils.move_texture_files([src], dest, delete_old=True)

        self.assertTrue(os.path.isfile(src), "Move deleted the new bake")
        with open(other, "rb") as fh:
            self.assertIn(b"OLD PAINT", fh.read(), "destination untouched")
        self.assertEqual(copied, [], "the node would be repathed onto the stale bake")

    def test_copy_to_sourceimages_calls_a_same_size_namesake_a_collision(self):
        """A same-named sourceimages file of the same SIZE was taken for the
        texture and passed over silently ("the relative path will resolve to
        it") -- the relative remap after it bound the node to the other image.
        It is a collision, and said."""
        from unittest import mock

        si = os.path.join(self.root, "sourceimages")
        os.makedirs(si, exist_ok=True)
        with open(os.path.join(si, "metal.tga"), "wb") as fh:
            fh.write(b"THEIRS!!")
        src = self._write("ext", "metal.tga")
        with open(src, "wb") as fh:
            fh.write(b"OURS!!!!")
        node = cmds.shadingNode("file", asTexture=True, name="tex_si_namesake")
        cmds.setAttr(f"{node}.fileTextureName", src, type="string")

        with mock.patch.object(cmds, "warning") as warned:
            copied = MatUtils.copy_textures_to_sourceimages(
                file_nodes=[node], sourceimages_dir=si
            )

        self.assertEqual(copied, [])
        self.assertTrue(
            any("metal.tga" in str(call) for call in warned.call_args_list),
            f"no collision was reported: {warned.call_args_list}",
        )

    def test_move_mode_removes_a_source_proven_identical(self):
        """The short-circuit still earns its keep when content really matches."""
        dest = os.path.join(self.root, "dest_same")
        os.makedirs(dest, exist_ok=True)
        src = self._write("src", "dup.png")
        with open(src, "wb") as fh:
            fh.write(b"identical bytes")
        with open(os.path.join(dest, "dup.png"), "wb") as fh:
            fh.write(b"identical bytes")

        copied = MatUtils.move_texture_files([src], dest, delete_old=True)

        self.assertFalse(os.path.isfile(src), "a proven-identical source is redundant")
        self.assertEqual([os.path.basename(d) for _s, d in copied], ["dup.png"])


class TestNamedMaterialOperations(MayaTkTestCase):
    """The name-based operations a material list drives (tentacle's Materials
    panel, through ``self.tk``): one material fine, its duplicate, one missing
    its texture, one nothing uses.
    Added: 2026-10-28 (were the hooks of tentacle's per-host material slots)."""

    def setUp(self):
        super().setUp()
        import pythontk as ptk

        store = ptk.TempArtifacts.scoped("mtk_named_mats")
        self.addCleanup(store.cleanup, force=True)
        tex = os.path.join(store.dir_path(), "Crate_BaseColor.png").replace("\\", "/")
        with open(tex, "wb") as fh:
            fh.write(b"crate")
        gone = os.path.join(store.dir_path(), "gone", "Wood_BaseColor.png")
        gone = gone.replace("\\", "/")
        for name, path in (("crateA", tex), ("crateB", tex), ("wood", gone)):
            cube = cmds.polyCube(name=f"{name}_geo")[0]
            mat = cmds.shadingNode("lambert", asShader=True, name=f"{name}_mat")
            node = cmds.shadingNode("file", asTexture=True, name=f"{name}_file")
            cmds.setAttr(f"{node}.fileTextureName", path, type="string")
            cmds.connectAttr(f"{node}.outColor", f"{mat}.color")
            MatUtils.assign_mat(cube, mat)
        cmds.shadingNode("lambert", asShader=True, name="old_mat")
        cmds.select(clear=True)

    def test_the_swatch_color_is_the_materials_base_color(self):
        """A plain value the panel paints (the library builds no QIcon): the
        color's value in 0..1, ``None`` when there is none to read."""
        cmds.setAttr("old_mat.color", 0.25, 0.5, 1.0, type="double3")
        color = MatUtils.get_mat_swatch_color("old_mat")
        self.assertEqual(len(color), 3)
        for got, want in zip(color, (0.25, 0.5, 1.0)):
            self.assertAlmostEqual(got, want, places=5)
        self.assertIsNone(MatUtils.get_mat_swatch_color("no_such_mat"))

    def test_scene_mat_names_are_sorted_names(self):
        names = MatUtils.get_scene_mat_names()
        self.assertLessEqual({"crateA_mat", "crateB_mat", "wood_mat", "old_mat"}, set(names))
        self.assertEqual(names, sorted(names, key=mtk.CoreUtils.short_name))
        self.assertIn("lambert1", names)
        self.assertNotIn("lambert1", MatUtils.get_scene_mat_names(exclude_defaults=True))

    def test_mat_names_of_the_selection_or_given_objects(self):
        self.assertEqual(MatUtils.get_mat_names(), [], "nothing selected")
        cmds.select("crateA_geo", "wood_geo")
        self.assertEqual(sorted(MatUtils.get_mat_names()), ["crateA_mat", "wood_mat"])
        self.assertEqual(MatUtils.get_mat_names(["wood_geo"]), ["wood_mat"])

    def test_the_visible_scope_is_what_shows(self):
        """A material counts when some geometry wearing it shows: hidden by its
        shape, a parent or a display layer, or under a shown parent, it does not.
        Added: 2026-12-22 (a hidden shape's material was listed)."""

        def visible():
            names = MatUtils.get_mats_by_scope("visible")
            return sorted(n for n in names if n.endswith("_mat"))

        self.assertEqual(visible(), ["crateA_mat", "crateB_mat", "wood_mat"])
        shape = cmds.listRelatives("crateA_geo", shapes=True)[0]
        cmds.setAttr(f"{shape}.visibility", 0)
        self.assertEqual(visible(), ["crateB_mat", "wood_mat"], "a hidden shape")
        cmds.parent("crateB_geo", "wood_geo")
        cmds.setAttr("crateB_geo.visibility", 0)
        self.assertEqual(visible(), ["wood_mat"], "hidden under a shown parent")
        cmds.select("wood_geo")
        layer = cmds.createDisplayLayer(name="hidden_layer", noRecurse=True)
        cmds.setAttr(f"{layer}.visibility", 0)
        self.assertEqual(visible(), [], "a hidden layer")

    def test_a_material_on_some_faces_or_one_shown_instance_is_visible(self):
        """Added: 2026-12-22"""
        cmds.hide("crateA_geo", "crateB_geo")
        MatUtils.assign_mat(["wood_geo.f[0:1]"], "old_mat")
        names = MatUtils.get_mats_by_scope("visible")
        self.assertLessEqual({"old_mat", "wood_mat"}, set(names))
        self.assertNotIn("crateA_mat", names)
        cmds.showHidden("crateA_geo")
        cmds.instance("crateA_geo", name="crateA_twin")
        cmds.hide("crateA_geo")
        self.assertIn("crateA_mat", MatUtils.get_mats_by_scope("visible"))

    def test_an_instance_shows_the_material_it_wears_itself(self):
        """Its hidden twin's is not on screen. Added: 2026-12-22"""
        cmds.instance("crateA_geo", name="crateA_twin")
        MatUtils.assign_mat("crateA_twin", "old_mat")
        cmds.hide("crateA_geo")
        names = MatUtils.get_mats_by_scope("visible")
        self.assertIn("old_mat", names)
        self.assertNotIn("crateA_mat", names)

    def test_the_selected_scope_is_what_is_selected_wears(self):
        """A group stands for all it holds, some faces for their own material, and a
        selected material for itself. Added: 2026-12-22"""

        def selected(*nodes):
            cmds.select(*nodes)
            return sorted(MatUtils.get_mats_by_scope("selected"))

        MatUtils.assign_mat(["wood_geo.f[0:1]"], "old_mat")
        cmds.group("crateA_geo", "wood_geo", name="props")
        cmds.hide("crateA_geo")  # hidden is still selected
        self.assertEqual(selected("props"), ["crateA_mat", "old_mat", "wood_mat"])
        self.assertEqual(selected("wood_geo"), ["old_mat", "wood_mat"])
        self.assertEqual(selected("wood_geo.f[0]"), ["old_mat"])
        self.assertEqual(selected("crateB_geo", "wood_geo.f[3]"), ["crateB_mat", "wood_mat"])
        self.assertEqual(selected("crateB_mat"), ["crateB_mat"])

    def test_scene_mat_names_within_a_scope(self):
        """The list both hosts' material panel shows: sorted, its filters kept.
        Added: 2026-12-22"""
        cube = cmds.polyCube(name="plain_geo")[0]  # wears the default material
        cmds.hide("crateB_geo")
        shown = MatUtils.get_scene_mat_names(scope="visible")
        self.assertEqual(shown, sorted(shown, key=mtk.CoreUtils.short_name))
        self.assertLessEqual({"crateA_mat", "wood_mat"}, set(shown))
        self.assertTrue({"crateB_mat", "old_mat"}.isdisjoint(shown))
        cmds.select(cube, "wood_geo")
        self.assertEqual(
            MatUtils.get_scene_mat_names(exclude_defaults=True, scope="selected"),
            ["wood_mat"],
        )
        self.assertEqual(len(MatUtils.get_scene_mat_names(scope="selected")), 2)
        cmds.select(clear=True)
        self.assertEqual(MatUtils.get_scene_mat_names(scope="selected"), [])

    def _wear(self, mat, *objects):
        for obj in objects:
            MatUtils.assign_mat([obj], mat)

    def test_select_by_mat_stays_within_a_scope(self):
        """What a scope leaves out is not selected, whatever wears the material.
        Added: 2026-12-22 (it reached hidden objects from a list of visible ones)."""
        self._wear("wood_mat", "crateA_geo", "crateB_geo")
        shape = cmds.listRelatives("crateA_geo", shapes=True)[0]
        cmds.setAttr(f"{shape}.visibility", 0)
        found = MatUtils.select_by_mat("wood_mat", shell=True, scope="visible")
        self.assertEqual(sorted(found), ["|crateB_geo", "|wood_geo"], "a hidden shape")
        self.assertEqual(sorted(cmds.ls(sl=True)), ["crateB_geo", "wood_geo"])
        cmds.select("crateB_geo")
        layer = cmds.createDisplayLayer(name="hidden_layer", noRecurse=True)
        cmds.setAttr(f"{layer}.visibility", 0)
        MatUtils.select_by_mat("wood_mat", shell=True, scope="visible")
        self.assertEqual(cmds.ls(sl=True), ["wood_geo"], "a hidden layer")
        MatUtils.select_by_mat("wood_mat", shell=True)
        self.assertEqual(len(cmds.ls(sl=True)), 3, "the scene, by default")

    def test_the_visible_scope_is_what_isolate_select_leaves(self):
        """Isolate Select hides nothing on the object: one it leaves out read
        visible, was listed and was selected. Added: 2026-12-22"""
        self._wear("wood_mat", "crateA_geo")
        cmds.polyCube(name="bare_geo")
        group = cmds.group("wood_geo", name="wood_grp")
        held = {"objects": [f"|{group}"]}
        isolated = mock.patch.object(
            mtk.DisplayUtils, "get_isolated_objects", lambda *a, **k: held["objects"]
        )
        with isolated:
            self.assertEqual(MatUtils.get_mats_by_scope("visible"), ["wood_mat"])
            found = MatUtils.select_by_mat("wood_mat", shell=True, scope="visible")
            self.assertEqual(found, ["|wood_grp|wood_geo"], "beneath a held group")
            self.assertEqual(MatUtils.find_unassigned(scope="visible"), [])
            cmds.hide("wood_geo")
            self.assertEqual(MatUtils.find_by_mat_id("wood_mat", scope="visible"), [])
            held["objects"] = []
            self.assertEqual(MatUtils.get_mats_by_scope("visible"), [], "isolated on nothing")
            held["objects"] = None
            self.assertIn("crateB_mat", MatUtils.get_mats_by_scope("visible"))
            self.assertEqual(len(MatUtils.find_by_mat_id("wood_mat")), 2, "the scene")

    @skipIfBatch("isolateSelect needs a real model panel")
    def test_a_face_outside_the_isolated_ones_is_not_selected(self):
        """Added: 2026-12-22"""
        MatUtils.assign_mat(["wood_geo.f[2:4]"], "old_mat")
        panel = mtk.UiUtils.get_model_panel()
        self.addCleanup(cmds.isolateSelect, panel, state=0)
        cmds.select("wood_geo.f[0:2]")
        cmds.isolateSelect(panel, state=1)
        cmds.isolateSelect(panel, addSelected=1)
        for mat, faces in (("old_mat", [2]), ("wood_mat", [0, 1])):
            MatUtils.select_by_mat(mat, scope="visible")
            self.assertEqual(
                cmds.ls(sl=True, flatten=True), [f"wood_geo.f[{i}]" for i in faces]
            )

    def test_select_by_mat_within_the_selection_scope(self):
        """A group holds what is under it, as in the list of its materials.
        Added: 2026-12-22"""
        self._wear("wood_mat", "crateA_geo", "crateB_geo")
        cmds.select("crateA_geo.f[0:2]", "wood_geo")
        MatUtils.select_by_mat("wood_mat", shell=True, scope="selected")
        self.assertEqual(sorted(cmds.ls(sl=True)), ["crateA_geo", "wood_geo"])
        group = cmds.group("crateA_geo", "crateB_geo", name="crates_grp")
        cmds.select(group)
        self.assertEqual(MatUtils.get_mats_by_scope("selected"), ["wood_mat"])
        MatUtils.select_by_mat("wood_mat", shell=True, scope="selected")
        self.assertEqual(sorted(cmds.ls(sl=True)), ["crateA_geo", "crateB_geo"])
        cmds.select(clear=True)
        self.assertEqual(MatUtils.select_by_mat("wood_mat", scope="selected"), [])
        self.assertEqual(cmds.ls(sl=True), [], "nothing selected holds nothing")

    def test_select_by_mat_takes_the_faces_and_instances_that_show(self):
        """Added: 2026-12-22"""
        MatUtils.assign_mat(["wood_geo.f[0:1]", "crateA_geo.f[3]"], "old_mat")
        cmds.hide("crateA_geo")
        found = MatUtils.select_by_mat("old_mat", scope="visible")
        self.assertEqual(found, ["|wood_geo.f[0:1]"])
        cmds.instance("crateB_geo", name="crateB_twin")
        cmds.hide("crateB_geo")
        found = MatUtils.select_by_mat("crateB_mat", shell=True, scope="visible")
        self.assertEqual(found, ["|crateB_twin"])

    def test_a_scope_and_objects_hold_together(self):
        """Added: 2026-12-22"""
        self._wear("wood_mat", "crateA_geo", "crateB_geo")
        cmds.hide("crateA_geo")
        found = MatUtils.select_by_mat(
            "wood_mat", ["crateA_geo", "crateB_geo"], shell=True, scope="visible"
        )
        self.assertEqual(found, ["|crateB_geo"])

    def test_the_unassigned_within_a_scope(self):
        """Added: 2026-12-22"""
        for name in ("bareA_geo", "bareB_geo"):
            cmds.polyCube(name=name)
        cmds.hide("bareB_geo")
        cmds.select(clear=True)
        self.assertEqual(MatUtils.select_unassigned(scope="selected"), [])
        self.assertEqual(MatUtils.select_unassigned(scope="visible"), ["|bareA_geo"])
        self.assertEqual(cmds.ls(sl=True), ["bareA_geo"])
        cmds.select("bareB_geo", "wood_geo")
        self.assertEqual(MatUtils.select_unassigned(scope="selected"), ["|bareB_geo"])
        self.assertEqual(
            sorted(MatUtils.find_unassigned()), ["|bareA_geo", "|bareB_geo"]
        )

    def test_an_unassigned_instance_is_judged_by_itself(self):
        """Added: 2026-12-22 (a mesh went by its first instance alone)."""
        cmds.polyCube(name="bare_geo")
        cmds.instance("bare_geo", name="bare_twin")
        cmds.hide("bare_geo")
        self.assertEqual(MatUtils.find_unassigned(scope="visible"), ["|bare_twin"])
        cmds.select("bare_twin")
        self.assertEqual(MatUtils.find_unassigned(scope="selected"), ["|bare_twin"])

    def test_a_scope_unknown_is_refused_by_every_reader(self):
        """Added: 2026-12-22"""
        cmds.polyCube(name="bare_geo")
        for read in (
            lambda: MatUtils.get_mats_by_scope("everything"),
            lambda: MatUtils.get_scene_mat_names(scope="everything"),
            lambda: MatUtils.select_by_mat("wood_mat", scope="everything"),
            lambda: MatUtils.select_unassigned(scope="everything"),
        ):
            with self.assertRaisesRegex(ValueError, "everything"):
                read()

    def test_the_facts_flag_what_needs_attention(self):
        names = ["crateA_mat", "crateB_mat", "wood_mat", "old_mat", "lambert1", "nope"]
        facts = MatUtils.get_mat_facts(names)
        self.assertNotIn("nope", facts, "a name gone is left out")
        self.assertEqual(facts["crateB_mat"]["duplicate_of"], "crateA_mat")
        self.assertIsNone(facts["crateA_mat"]["duplicate_of"])
        self.assertEqual(facts["wood_mat"]["missing"], ["Wood_BaseColor.png"])
        self.assertEqual(facts["crateA_mat"]["missing"], [])
        self.assertTrue(facts["old_mat"]["unused"])
        self.assertFalse(facts["lambert1"]["unused"], "a default is never unused")
        self.assertEqual(
            (facts["crateA_mat"]["users"], facts["crateA_mat"]["textures"]), (1, 1)
        )
        self.assertEqual(facts["crateA_mat"]["type"], "lambert")

    def test_a_material_inside_an_assigned_layered_network_is_in_use(self):
        """A lambert feeding an assigned layeredShader is used (Maya's Delete
        Unused keeps it)."""
        cube = cmds.polyCube(name="layered_geo")[0]
        layer = cmds.shadingNode("lambert", asShader=True, name="layer_mat")
        layered = cmds.shadingNode("layeredShader", asShader=True, name="layered_mat")
        cmds.connectAttr(f"{layer}.outColor", f"{layered}.inputs[0].color")
        MatUtils.assign_mat(cube, layered)
        facts = MatUtils.get_mat_facts(["layer_mat", "layered_mat"])
        self.assertFalse(facts["layer_mat"]["unused"])
        self.assertEqual(facts["layer_mat"]["users"], 1)
        self.assertFalse(facts["layered_mat"]["unused"])

    def test_a_duplicate_is_found_and_merged_into_its_original(self):
        self.assertEqual(MatUtils.find_duplicate_materials(), {"crateB_mat": "crateA_mat"})
        self.assertEqual(MatUtils.find_duplicate_materials([]), {})
        self.assertEqual(MatUtils.merge_duplicate_materials({"crateB_mat": "crateA_mat"}), 1)
        self.assertFalse(cmds.objExists("crateB_mat"))
        self.assertEqual(MatUtils.get_mat_names(["crateB_geo"]), ["crateA_mat"])

    def test_the_merge_counts_what_went_not_what_was_asked(self):
        """An original with no shading engine: the merge skips the pair."""
        for mat in ("crateA_mat", "crateB_mat"):
            cmds.delete(sorted(set(cmds.listConnections(mat, type="shadingEngine"))))
        self.assertEqual(MatUtils.merge_duplicate_materials({"crateB_mat": "crateA_mat"}), 0)
        self.assertTrue(cmds.objExists("crateB_mat"))
        self.assertEqual(MatUtils.merge_duplicate_materials({"nope": "crateA_mat"}), 0)

    def test_delete_mats_is_one_undo(self):
        cmds.undoInfo(state=True)
        self.assertEqual(
            MatUtils.delete_mats(["old_mat", "wood_mat", "nope"]), ["old_mat", "wood_mat"]
        )
        self.assertFalse(cmds.objExists("old_mat") or cmds.objExists("wood_mat"))
        cmds.undo()
        self.assertTrue(cmds.objExists("old_mat") and cmds.objExists("wood_mat"))

    def test_rename_mat_returns_the_name_maya_gave(self):
        self.assertEqual(MatUtils.rename_mat("old_mat", "retired_mat"), "retired_mat")
        self.assertTrue(cmds.objExists("retired_mat"))
        with self.assertRaises(ValueError):
            MatUtils.rename_mat("nope", "anything")

    def test_assign_mat_without_create_refuses_a_missing_material(self):
        with self.assertRaises(ValueError):
            MatUtils.assign_mat(["wood_geo"], "nope", create=False)
        self.assertFalse(cmds.objExists("nope"))
        MatUtils.assign_mat(["wood_geo"], "made_mat")  # the historic default
        self.assertEqual(MatUtils.get_mat_names(["wood_geo"]), ["made_mat"])

    def test_select_by_mat_selects_its_objects_and_add_keeps_the_rest(self):
        self.assertEqual(len(MatUtils.select_by_mat("wood_mat", shell=True)), 1)
        self.assertEqual(cmds.ls(sl=True), ["wood_geo"])
        MatUtils.select_by_mat("crateA_mat", shell=True, add=True)
        self.assertEqual(sorted(cmds.ls(sl=True)), ["crateA_geo", "wood_geo"])
        with self.assertRaises(ValueError):
            MatUtils.select_by_mat("nope")

    def test_select_by_mat_within_objects_and_nothing_found_keeps_the_selection(self):
        cmds.select("crateA_geo.f[0]")
        self.assertEqual(
            MatUtils.select_by_mat("wood_mat", ["crateA_geo.f[0]"], shell=True), []
        )
        self.assertEqual(cmds.ls(sl=True), ["crateA_geo.f[0]"])
        found = MatUtils.select_by_mat("crateA_mat", ["crateA_geo.f[0]"], shell=True)
        self.assertEqual(len(found), 1)
        self.assertEqual(cmds.ls(sl=True), ["crateA_geo"])

    def test_select_unassigned(self):
        bare = cmds.polyCube(name="bare_geo")[0]
        found = MatUtils.select_unassigned()
        self.assertEqual([n.rsplit("|", 1)[-1] for n in found], [bare])
        self.assertEqual(cmds.ls(sl=True), [bare])

    def test_assign_random_mat_replaces_what_the_last_one_made(self):
        cube = cmds.polyCube(name="rnd_geo")[0]
        cmds.select(cube)
        first = MatUtils.assign_random_mat()
        self.assertEqual(MatUtils.get_mat_names([cube]), [first])
        self.assertEqual(cmds.ls(sl=True), [cube], "the selection is kept")
        second = MatUtils.assign_random_mat([cube], previous=first)
        self.assertFalse(cmds.objExists(first), "nothing used it any more")
        self.assertEqual(MatUtils.get_mat_names([cube]), [second])
        third = MatUtils.assign_random_mat(["wood_geo"], previous=second)
        self.assertTrue(cmds.objExists(second), "still on rnd_geo")
        self.assertNotEqual(third, second)

    def test_assign_random_and_new_mat_need_something_selected(self):
        cmds.select(clear=True)
        with self.assertRaises(ValueError):
            MatUtils.assign_random_mat()
        with self.assertRaises(ValueError):
            MatUtils.assign_new_mat()

    def test_delete_unused_materials_names_what_went(self):
        removed = MatUtils.delete_unused_materials()
        self.assertIn("old_mat", removed)
        self.assertFalse(cmds.objExists("old_mat"))
        self.assertNotIn("crateA_mat", removed)
        self.assertTrue(cmds.objExists("crateA_mat"))

    def test_texture_scopes_read_the_current_selection(self):
        scopes = MatUtils.get_texture_scopes()
        self.assertEqual(
            list(scopes), ["Selected Objects", "Selected Materials", "Selected File Nodes"]
        )
        self.assertTrue(all(scope() == [] for scope in scopes.values()), "nothing selected")
        cmds.select("crateA_geo")
        self.assertEqual(
            [os.path.basename(p) for p in scopes["Selected Objects"]()],
            ["Crate_BaseColor.png"],
        )


if __name__ == "__main__":
    unittest.main()
