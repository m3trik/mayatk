# !/usr/bin/python
# coding=utf-8
"""
Test Suite for Grouping and Combining operations in EditUtils.
"""

import unittest
from unittest import mock

import numpy as np
import pythontk as ptk
from mayatk.edit_utils._edit_utils import EditUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils._shape_record import ShapeRecord
from mayatk.rig_utils.skinning import SkinUtils

from base_test import MayaTkTestCase
from test_separate_objects import SkinnedMeshes
import maya.cmds as cmds


class TestGroupCombine(MayaTkTestCase):
    """Tests for group_objects and combine_objects."""

    def setUp(self):
        super().setUp()
        # Create some test objects
        self.cube1 = cmds.polyCube(n="cube1")[0]
        self.cube2 = cmds.polyCube(n="cube2")[0]
        self.cube3 = cmds.polyCube(n="cube3")[0]

        # Assign materials. Use MatUtils.assign_mat (shading-group connection) rather than
        # cmds.hyperShade(assign=) — hyperShade is a GUI command that silently no-ops under
        # mayapy standalone, so the material grouping would otherwise see one material headless.
        self.mat1 = cmds.shadingNode("lambert", asShader=True, n="mat1")
        self.mat2 = cmds.shadingNode("lambert", asShader=True, n="mat2")

        MatUtils.assign_mat([self.cube1, self.cube2], self.mat1)
        MatUtils.assign_mat([self.cube3], self.mat2)

    def test_group_objects(self):
        """Test EditUtils.group_objects."""
        # Group with explicit list to ensure order
        grp = EditUtils.group_objects([self.cube1, self.cube2])

        self.assertTrue(cmds.objExists(str(grp)))
        self.assertEqual(cmds.nodeType(grp), "transform")

        # Check children
        children = cmds.listRelatives(str(grp), children=True) or []
        c1_short = str(self.cube1).split("|")[-1]
        c2_short = str(self.cube2).split("|")[-1]
        children_short = [c.split("|")[-1] for c in children]
        self.assertIn(c1_short, children_short)
        self.assertIn(c2_short, children_short)

        # Check naming (should be named after first object)
        # Use nodeName() to avoid pipe issues if full path is returned
        self.assertTrue(grp.split("|")[-1].split(":")[-1].startswith("cube1"))

    # ``group_objects`` renames the group after its first child, which makes the
    # short names ambiguous ("|cube1|cube1"). The ungroup tests below build their
    # hierarchies with plain ``cmds.group(name=...)`` so every node stays uniquely
    # addressable by short name.

    def test_ungroup_objects_round_trips_group(self):
        """ungroup_objects dissolves the group and frees its children in place."""
        cmds.move(5, 2, 0, self.cube1)
        pos_before = cmds.xform(
            self.cube1, query=True, worldSpace=True, translation=True
        )
        grp = cmds.group([self.cube1, self.cube2], name="rt_grp")
        cmds.move(0, 3, 0, grp, relative=True)  # group transform the children inherit
        pos_grouped = cmds.xform(
            "rt_grp|cube1", query=True, worldSpace=True, translation=True
        )
        self.assertNotAlmostEqual(pos_before[1], pos_grouped[1], places=5)

        freed = EditUtils.ungroup_objects([grp])

        self.assertFalse(cmds.objExists(grp))
        freed_short = [f.split("|")[-1] for f in freed]
        self.assertIn("cube1", freed_short)
        self.assertIn("cube2", freed_short)
        # Back at the world root, world position preserved (absolute ungroup).
        self.assertIsNone(cmds.listRelatives(self.cube1, parent=True))
        pos_after = cmds.xform(
            self.cube1, query=True, worldSpace=True, translation=True
        )
        for grouped, after in zip(pos_grouped, pos_after):
            self.assertAlmostEqual(grouped, after, places=5)

    def test_ungroup_objects_leaves_children_selected(self):
        """The freed children end up selected — blendertk's mirror asserts the same,
        so a hotkey leaves the user with something to act on in either DCC."""
        grp = cmds.group([self.cube1, self.cube2], name="sel_grp")
        cmds.select(grp)

        EditUtils.ungroup_objects([grp])

        selected = [n.split("|")[-1] for n in cmds.ls(selection=True, long=True)]
        self.assertCountEqual(selected, ["cube1", "cube2"])

    def test_ungroup_objects_skips_non_groups(self):
        """A shape-bearing transform is not a group — it must survive untouched."""
        freed = EditUtils.ungroup_objects([self.cube1])

        self.assertEqual(freed, [])
        self.assertTrue(cmds.objExists(self.cube1))

    def test_ungroup_objects_nested_groups(self):
        """Outer + inner group in one call dissolves both (deepest-first ordering)."""
        inner = cmds.group([self.cube1, self.cube2], name="inner_grp")
        outer = cmds.group([inner, self.cube3], name="outer_grp")

        EditUtils.ungroup_objects([outer, "outer_grp|inner_grp"])

        self.assertFalse(cmds.objExists("outer_grp"))
        self.assertFalse(cmds.objExists("inner_grp"))
        for cube in ("cube1", "cube2", "cube3"):
            self.assertTrue(cmds.objExists(cube))
            self.assertIsNone(cmds.listRelatives(cube, parent=True))

    def test_ungroup_objects_deletes_empty_group(self):
        """A childless group has nothing to reparent — it is simply removed."""
        empty = cmds.group(empty=True, name="empty_grp")

        freed = EditUtils.ungroup_objects([empty])

        self.assertEqual(freed, [])
        self.assertFalse(cmds.objExists("empty_grp"))

    def test_combine_objects_basic(self):
        """Test basic combine (no grouping)."""
        combined = EditUtils.combine_objects([self.cube1, self.cube2])

        self.assertTrue(cmds.objExists(combined))
        self.assertEqual(cmds.nodeType(combined), "transform")

        # Should be one mesh now
        # Note: combine_objects renames the result to the first object's name (cube1)
        self.assertTrue(cmds.objExists("cube1"))
        self.assertFalse(cmds.objExists("cube2"))

    def test_combine_objects_material_grouping(self):
        """Test combine with group_by_material=True."""
        # cube1, cube2 -> mat1
        # cube3 -> mat2
        # Should result in 2 meshes: (cube1+cube2) and (cube3)
        # But combine requires >1 object. cube3 is alone, so it might be skipped or just returned?
        # The logic says: "if len(group_objs) < 2: continue"

        # Let's add another object to mat2 to ensure it combines
        cube4 = cmds.polyCube(n="cube4")[0]
        MatUtils.assign_mat([cube4], self.mat2)

        objects = [self.cube1, self.cube2, self.cube3, cube4]

        results = EditUtils.combine_objects(objects, group_by_material=True)

        self.assertEqual(len(results), 2)

        # Verify materials of results
        # Result 1 should have mat1
        # Result 2 should have mat2

        # We can't easily predict order, so check both
        mats_found = []
        for res in results:
            mats_found.extend(MatUtils.get_mats(res))

        self.assertIn(self.mat1, mats_found)
        self.assertIn(self.mat2, mats_found)

    def test_combine_objects_clustering(self):
        """Test combine with clustering."""
        # Create 2 cubes far apart with same material
        c1 = cmds.polyCube(n="c1")[0]
        c2 = cmds.polyCube(n="c2")[0]
        cmds.move(100, 0, 0, c2)  # Move 100 units away

        # Create 2 cubes close to c1
        c3 = cmds.polyCube(n="c3")[0]
        cmds.move(2, 0, 0, c3)

        # Create 2 cubes close to c2
        c4 = cmds.polyCube(n="c4")[0]
        cmds.move(102, 0, 0, c4)

        # Assign same material to all
        MatUtils.assign_mat([c1, c2, c3, c4], self.mat1)

        # Threshold 10. c1-c3 are close. c2-c4 are close. (c1/c3) far from (c2/c4).
        # Should result in 2 clusters -> 2 combined meshes.

        results = EditUtils.combine_objects(
            [c1, c2, c3, c4],
            group_by_material=True,
            cluster_by_distance=True,
            threshold=50.0,
        )

        self.assertEqual(len(results), 2)

    def test_combine_preserves_parent_group(self):
        """Verify combined object is placed under the same parent group.

        Bug: When all children of a group were combined, the group was
        auto-deleted by Maya (became empty) before _finalize_reparent could
        parent the result back. The temp-null was only created for single-child
        parents, not when all children were consumed by the operation.
        Fixed: 2026-02-26
        """
        grp = cmds.group(em=True, n="container_grp")
        c1 = cmds.polyCube(n="child_a")[0]
        c2 = cmds.polyCube(n="child_b")[0]
        cmds.parent(c1, grp)
        cmds.parent(c2, grp)

        combined = EditUtils.combine_objects([c1, c2])

        self.assertTrue(
            cmds.objExists(grp),
            "Parent group should still exist after combine",
        )
        self.assertTrue(
            cmds.objExists(combined),
            "Combined mesh should exist",
        )
        result_parent = cmds.listRelatives(combined, parent=True)
        self.assertTrue(
            result_parent and result_parent[0] == grp,
            f"Combined mesh should be under '{grp}', got '{result_parent}'",
        )

    def test_combine_preserves_parent_group_full_paths(self):
        """Same as test_combine_preserves_parent_group but with full DAG
        paths as input.

        Bug: ``_prepare_reparent``'s childless-parent check compared
        ``children`` (queried without ``fullPath``) against ``node_set``
        (built from the caller's raw input strings) — a format mismatch in
        either direction (full-path children vs short-name node_set, or vice
        versa) always made ``remaining`` non-empty, so the guarding temp-null
        was never created for whichever input format wasn't tested. Callers
        that resolve full paths before combining (e.g. AutoInstancer's
        remainder-combine) hit Maya's polyUnite-deletes-the-emptied-parent
        behavior with no protection. Fixed: 2026-07-06.
        """
        grp = cmds.group(em=True, n="container_grp_full")
        c1 = cmds.polyCube(n="child_c")[0]
        c2 = cmds.polyCube(n="child_d")[0]
        cmds.parent(c1, grp)
        cmds.parent(c2, grp)
        full_paths = cmds.ls([c1, c2], long=True)

        combined = EditUtils.combine_objects(full_paths)

        self.assertTrue(
            cmds.objExists(grp),
            "Parent group should still exist after combine",
        )
        result_parent = cmds.listRelatives(combined, parent=True)
        self.assertTrue(
            result_parent and result_parent[0] == grp,
            f"Combined mesh should be under '{grp}', got '{result_parent}'",
        )

    def test_combine_preserves_parent_with_extra_children(self):
        """Verify combine works when parent has additional non-combined children.

        The parent group has 3 children but only 2 are combined. The parent
        should survive (it still has a remaining child) and the result should
        be reparented under it.
        """
        grp = cmds.group(em=True, n="mixed_grp")
        c1 = cmds.polyCube(n="combine_a")[0]
        c2 = cmds.polyCube(n="combine_b")[0]
        c3 = cmds.polyCube(n="keep_me")[0]
        cmds.parent(c1, grp)
        cmds.parent(c2, grp)
        cmds.parent(c3, grp)

        combined = EditUtils.combine_objects([c1, c2])

        self.assertTrue(cmds.objExists(grp))
        self.assertTrue(cmds.objExists(combined))
        result_parent = cmds.listRelatives(combined, parent=True)
        self.assertTrue(
            result_parent and result_parent[0] == grp,
            f"Combined mesh should be under '{grp}', got '{result_parent}'",
        )
        # The untouched child should still be there
        self.assertTrue(cmds.objExists("keep_me"))

    # ---- uninstance guard ---------------------------------------------------

    def _make_instanced_trio(self):
        """master + two instances sharing one shape; return (master, i1, i2)."""
        master = cmds.polyCube(n="inst_master")[0]
        i1 = cmds.instance(master, n="inst_a")[0]
        cmds.move(3, 0, 0, i1)
        i2 = cmds.instance(master, n="inst_b")[0]
        cmds.move(6, 0, 0, i2)
        return master, i1, i2

    def test_combine_uninstance_preserves_sibling(self):
        """Combining a subset of instances with ``uninstance=True`` must leave
        sibling instances outside the selection intact.

        ``polyUnite`` on instanced geometry silently deletes siblings that
        share the shape (verified in Maya 2025). Forking the inputs to unique
        shapes first isolates them.
        """
        master, i1, _i2 = self._make_instanced_trio()

        EditUtils.combine_objects([master, i1], uninstance=True)

        self.assertTrue(
            cmds.objExists("inst_b"),
            "uninstance=True must preserve the unselected sibling instance",
        )

    def test_combine_without_uninstance_destroys_sibling(self):
        """Characterization: combining instanced geometry without the guard
        destroys a sibling instance — this is the hazard ``uninstance`` fixes.
        """
        master, i1, _i2 = self._make_instanced_trio()

        EditUtils.combine_objects([master, i1], uninstance=False)

        self.assertFalse(
            cmds.objExists("inst_b"),
            "documents that combine without uninstance deletes the sibling; "
            "if this ever passes, Maya's polyUnite behavior changed and the "
            "guard may no longer be required",
        )

    def test_combine_uninstance_noop_on_non_instanced(self):
        """``uninstance=True`` (the tentacle default) must be a no-op on plain,
        non-instanced geometry: combine still yields the single named mesh.
        """
        combined = EditUtils.combine_objects([self.cube1, self.cube2], uninstance=True)
        self.assertTrue(cmds.objExists(combined))
        self.assertTrue(cmds.objExists("cube1"))
        self.assertFalse(cmds.objExists("cube2"))

    # ---- UV set alignment ---------------------------------------------------

    @staticmethod
    def _uv_counts(mesh):
        """``{uv_set: uv_count}`` for *mesh*, in set order."""
        return {
            s: cmds.polyEvaluate(mesh, uvcoord=True, uvSetName=s)
            for s in cmds.polyUVSet(mesh, query=True, allUVSets=True) or []
        }

    def test_combine_keeps_uvs_of_differently_named_set(self):
        """The second object's UVs must land in the result's primary set even
        when its UV set has a different name (e.g. FBX ``UVChannel_1``).

        Bug: ``polyUnite`` merges UV sets BY NAME, so cube2's UVs went into a
        separate ``UVChannel_1`` set and ``map1`` on the result only carried
        cube1's UVs — the second object looked unmapped. Fixed: 2026-10-02.
        """
        cmds.polyUVSet(self.cube2, rename=True, uvSet="map1", newUVSet="UVChannel_1")

        combined = EditUtils.combine_objects([self.cube1, self.cube2])

        self.assertEqual(self._uv_counts(combined), {"map1": 28})

    def test_combine_aligns_uv_sets_by_index_to_first_object(self):
        """Every set aligns by index to the first object's names — a texture +
        lightmap pair from another source joins the first object's pair."""
        cmds.polyUVSet(self.cube1, copy=True, uvSet="map1", newUVSet="lightmap")
        cmds.polyUVSet(self.cube2, rename=True, uvSet="map1", newUVSet="UVChannel_1")
        cmds.polyUVSet(
            self.cube2, copy=True, uvSet="UVChannel_1", newUVSet="UVChannel_2"
        )

        combined = EditUtils.combine_objects([self.cube1, self.cube2])

        self.assertEqual(self._uv_counts(combined), {"map1": 28, "lightmap": 28})

    def test_combine_never_renames_a_set_already_paired_by_name(self):
        """A member's set that already carries one of the first object's names
        (at another index) stays put — index alignment must not steal it."""
        cmds.polyUVSet(self.cube1, copy=True, uvSet="map1", newUVSet="lightmap")
        cmds.polyUVSet(self.cube2, rename=True, uvSet="map1", newUVSet="UVChannel_1")
        cmds.polyUVSet(self.cube2, copy=True, uvSet="UVChannel_1", newUVSet="map1")

        combined = EditUtils.combine_objects([self.cube1, self.cube2])

        self.assertEqual(self._uv_counts(combined).get("map1"), 28)

    def test_materials_by_object_matches_get_mats(self):
        """Batched material resolver must agree with per-object get_mats.

        group_objects_by_material was optimized from one get_mats() call per
        object (O(N) cmds bursts) to a single scene pass via
        _materials_by_object. This pins the two to the same result so the
        speedup can't silently drift from the grouping semantics.
        """
        # cube1, cube2 -> mat1 ; cube3 -> mat2
        objs = cmds.ls([self.cube1, self.cube2, self.cube3], long=True)

        batched = MatUtils._materials_by_object(objs)
        for obj in objs:
            per = set(MatUtils.get_mats([obj]))
            self.assertEqual(
                set(batched.get(obj, [])),
                per,
                f"Material set mismatch for {obj}",
            )

        # And the grouping keys must split mat1 vs mat2.
        groups = MatUtils.group_objects_by_material(objs)
        self.assertEqual(len(groups), 2)


class TestCombineSkinned(SkinnedMeshes, MayaTkTestCase):
    """combine_objects on meshes a rig moves: what comes out goes where each of them went."""

    def setUp(self):
        super().setUp()
        cmds.select(clear=True)
        self.joints = [cmds.joint(name=f"bone{x}", position=(3 * x, 0, 0)) for x in range(3)]

    def _box(self, x, joints=None, method=0):
        """A box of its own material, each vertex weighted its own way to *joints*."""
        joints = joints or self.joints
        box = cmds.polyCube(sx=2, sy=2, sz=2, name=f"box{x}", ch=False)[0]
        cmds.move(3 * x, 1, 0, box)
        MatUtils.assign_mat(box, MatUtils.create_mat("lambert", name=f"mat{x}"))
        skin = cmds.skinCluster(joints, box, toSelectedBones=True)[0]
        rows = np.random.default_rng(x).random((cmds.polyEvaluate(box, vertex=True), len(joints)))
        SkinUtils.set_weights(skin, (rows / rows.sum(axis=1, keepdims=True)).ravel(), normalize=False)
        cmds.setAttr(f"{skin}.skinningMethod", method)
        return box

    def _boxes(self, **kwargs):
        return [self._box(x, **kwargs) for x in range(3)]

    def _went(self, boxes, back):
        """Where the rig's other pose takes *boxes*; the rig is left at *back*."""
        self._pose(self.joints, -25)
        there = self._corners(*boxes)
        self._pose(self.joints, back)
        return there

    def _binds(self, skin):
        """``{joint: how it was bound}``."""
        names = cmds.skinCluster(skin, query=True, influence=True)
        return {name: cmds.getAttr(f"{skin}.bindPreMatrix[{i}]") for i, name in enumerate(names)}

    def test_skinned_meshes_become_one_skinned_mesh(self):
        """polyUnite drops the skins: the mesh stood still. polyUniteSkinned binds at the pose the rig is in."""
        for method in (0, 1):
            for angle in (0, 40):
                with self.subTest(method=method, angle=angle):
                    self.setUp()
                    boxes = self._boxes(method=method)
                    skin = self.assertSkinIntact(boxes[0])
                    binds, pose = self._binds(skin), cmds.listConnections(f"{skin}.bindPose")
                    there = self._went(boxes, back=angle)
                    here = self._corners(*boxes)

                    combined, said = self._combine(boxes)

                    self.assertEqual((combined, said), ("box0", ""))
                    self.assertEqual(cmds.ls("box*", type="transform"), ["box0"])
                    self.assertInPlace([combined], here)
                    self._pose(self.joints, -25)
                    self.assertInPlace([combined], there)
                    cluster = self.assertSkinIntact(combined)
                    self.assertEqual(self._binds(cluster), binds)
                    self.assertEqual(cmds.listConnections(f"{cluster}.bindPose"), pose)
                    self.assertEqual(cmds.getAttr(f"{cluster}.skinningMethod"), method)
                    self.assertEqual(set(MatUtils.get_mats(combined)), {"mat0", "mat1", "mat2"})

    def test_meshes_on_other_joints_and_by_other_methods_too(self):
        """A hat on one joint, a sleeve on two: each vertex keeps its own weights, and its own way to blend them."""
        boxes = [
            self._box(0, self.joints[:1]),
            self._box(1, self.joints[1:], method=1),
            self._box(2, self.joints[1:]),
        ]
        skins = [self.assertSkinIntact(box) for box in boxes]
        cmds.setAttr(f"{skins[0]}.maintainMaxInfluences", True)
        cmds.setAttr(f"{skins[0]}.maxInfluences", 1)
        there = self._went(boxes, back=40)
        combined, said = self._combine(boxes)
        self.assertEqual(said, "")
        self._pose(self.joints, -25)
        self.assertInPlace([combined], there)
        cluster = self.assertSkinIntact(combined)
        self.assertFalse(cmds.getAttr(f"{cluster}.maintainMaxInfluences"), "the sleeve kept to no such limit")
        self.assertGreater(cmds.getAttr(f"{cluster}.maxInfluences"), 1)

    def test_a_character_moved_since_its_bind_and_its_place_in_the_scene(self):
        boxes = self._boxes()
        for box in boxes:
            for channel in ("translate", "rotate", "scale"):
                for axis in "XYZ":
                    cmds.setAttr(f"{box}.{channel}{axis}", lock=False)
        stage = cmds.group(boxes, name="stage")
        cmds.setAttr(f"{stage}.translate", 5, 0, 2)
        cmds.setAttr(f"{stage}.scale", 2, 2, 2)
        there = self._went(boxes, back=40)
        combined, said = self._combine(boxes)
        self.assertEqual(said, "")
        self.assertEqual(cmds.listRelatives(combined, parent=True), [stage])
        self._pose(self.joints, -25)
        self.assertInPlace([combined], there)

    def test_the_place_in_the_scene_of_a_skinned_mesh_no_one_may_move(self):
        """What a skin is on is locked where it stands, and still goes back under the group it was in."""
        stage = cmds.group(empty=True, name="stage")
        cmds.setAttr(f"{stage}.translate", 5, 0, 2)
        cmds.setAttr(f"{stage}.scale", 2, 2, 2)
        boxes = []
        for x in range(2):
            box = cmds.polyCube(name=f"box{x}", ch=False)[0]
            cmds.move(3 * x, 1, 0, box)
            cmds.parent(box, stage)
            cmds.skinCluster(self.joints, box, toSelectedBones=True)
            boxes.append(box)
        there = self._went(boxes, back=40)
        combined, said = self._combine(boxes)
        self.assertEqual(said, "")
        self.assertEqual(cmds.listRelatives(combined, parent=True), [stage])
        self.assertTrue(cmds.getAttr(f"{combined}.translateX", lock=True))
        self._pose(self.joints, -25)
        self.assertInPlace([combined], there)

    def test_a_referenced_skinned_mesh_is_left_as_it_is(self):
        """Its history cannot go, so its skin was switched off and nothing came of it. Fixed: 2026-12-31"""
        with ptk.TempArtifacts("mayatk_test") as temp:
            path = temp.path(extension=".ma").replace("\\", "/")
            boxes = self._boxes()
            cmds.polyUnite(cmds.polyCube(ch=False)[0], cmds.polyCube(ch=False)[0], name="twin", ch=False)
            cmds.skinCluster(self.joints, "twin", toSelectedBones=True)
            cmds.file(rename=path)
            cmds.file(save=True, type="mayaAscii")
            cmds.file(new=True, force=True)
            cmds.file(path, reference=True, namespace="ref")
            clusters = cmds.ls(type="skinCluster")
            for name, act in {
                "combine": lambda: EditUtils.combine_objects([f"ref:{box}" for box in boxes]),
                "separate": lambda: EditUtils.separate_objects(["ref:twin"]),
            }.items():
                with self.subTest(name), mock.patch.object(cmds, "warning") as warned:
                    act()
                    self.assertEqual(cmds.ls(type="skinCluster"), clusters)
                    self.assertEqual({cmds.getAttr(f"{c}.nodeState") for c in clusters}, {0})
                    self.assertIn("referenced", str(warned.call_args_list))
            cmds.file(new=True, force=True)

    def test_meshes_bound_in_different_poses_are_bound_anew_and_said_so(self):
        """One skin holds one bind a joint: the mesh is right where the rig stands, and said to part from there."""
        boxes = [self._box(0)]
        self._pose(self.joints, 20)
        boxes.append(self._box(1))
        cmds.polyUVSet(boxes[1], rename=True, uvSet="map1", newUVSet="UVChannel_1")
        mush = cmds.deltaMush(boxes[1], name="mush")[0]
        cmds.setAttr(f"{mush}.envelope", 0)
        self._shape(boxes[0], "smile", {0: (0, 1, 0)}, "mouth", frontOfChain=True)
        self._pose(self.joints, 40)
        here = self._corners(*boxes)
        combined, said = self._combine(boxes)
        self.assertIn("box0", said)
        self.assertIn("bound", said)
        self.assertIn("mouth (blendShape: smile)", said)
        self.assertIn("mush (deltaMush)", said)
        self.assertEqual(cmds.polyUVSet(combined, query=True, allUVSets=True), ["map1"])
        self.assertSkinIntact(combined)
        self.assertInPlace([combined], here)

    def test_one_envelope_and_one_driven_bind_go_on_in_the_combined_skin(self):
        boxes = self._boxes()
        for box in boxes:
            skin = self.assertSkinIntact(box)
            cmds.setAttr(f"{skin}.envelope", 0.5)
            self._offset(skin)
        cmds.setAttr("offset.translateX", 0.8)
        there = self._went(boxes, back=40)
        cmds.setAttr("offset.translateX", 0)
        combined, said = self._combine(boxes)
        self.assertEqual((said, cmds.getAttr(f"{self.assertSkinIntact(combined)}.envelope")), ("", 0.5))
        self._pose(self.joints, -25)
        cmds.setAttr("offset.translateX", 0.8)
        self.assertInPlace([combined], there)

    def test_an_envelope_or_a_driver_that_one_skin_cannot_hold_is_named(self):
        """The largest envelope alone was kept, and a driven bind stood still: no word of either."""
        boxes = self._boxes()
        cmds.setAttr(f"{self.assertSkinIntact(boxes[1])}.envelope", 0.5)
        combined, said = self._combine(boxes)
        self.assertIn("box1 (0.5)", said)
        self.assertNotIn("box0", said)
        self.assertEqual(cmds.getAttr(f"{self.assertSkinIntact(combined)}.envelope"), 1)

        self.setUp()
        boxes = self._boxes()
        self._offset(self.assertSkinIntact(boxes[1]))
        combined, said = self._combine(boxes)
        self.assertIn("what drives their binds differs", said)
        self.assertSkinIntact(combined)

    def test_weights_that_do_not_sum_to_one_go_each_as_their_skin_took_them(self):
        """One skin makes them sum to 1 as it deforms (post), another takes them as they are."""
        boxes = self._boxes()
        for box, mode in zip(boxes, (0, 2, 1)):
            skin = self.assertSkinIntact(box)
            cmds.setAttr(f"{skin}.normalizeWeights", 0)
            SkinUtils.set_weights(skin, 0.6 * np.array(SkinUtils.get_weights(skin)[0]), normalize=False)
            cmds.setAttr(f"{skin}.normalizeWeights", mode)
        there = self._went(boxes, back=40)
        combined, said = self._combine(boxes)
        self.assertEqual(said, "")
        self._pose(self.joints, -25)
        self.assertInPlace([combined], there)

    def test_a_locked_mesh_is_refused_with_nothing_changed(self):
        """Maya left it beside the combined one, its skin gone."""
        boxes = self._boxes()
        shape = cmds.listRelatives(boxes[1], shapes=True, noIntermediate=True)[0]
        for node in (shape, boxes[1]):
            cmds.lockNode(node, lock=True)
            there = self._went(boxes, back=40)
            combined, said = self._combine(boxes)
            self.assertIsNone(combined)
            self.assertIn(f"{node} is locked", said)
            for box in boxes:
                self.assertSkinIntact(box)
            self._pose(self.joints, -25)
            self.assertInPlace(boxes, there)
            cmds.lockNode(node, lock=False)

    def test_an_instance_that_was_not_given_keeps_its_skin(self):
        for uninstance in (True, False):
            with self.subTest(uninstance=uninstance):
                self.setUp()
                boxes = self._boxes()[:2]
                another = cmds.instance(boxes[1], name="another")[0]
                its = self._went([another], back=40)
                _combined, said = self._combine(boxes, uninstance=uninstance)
                self.assertIn("box1 lost the skin", said)
                self.assertIn("box0 lost the skin", said)
                self._pose(self.joints, -25)
                self.assertInPlace([another], its)

    def test_a_second_shape_has_no_weights_and_is_said_to_cost_the_skin(self):
        boxes = self._boxes()[:2]
        extra = cmds.polyCube(name="extra", ch=False)[0]
        cmds.parent(cmds.listRelatives(extra, shapes=True, fullPath=True)[0], boxes[1], shape=True, relative=True)
        combined, said = self._combine(boxes)
        self.assertEqual(combined, "box0")
        self.assertIn("box0 lost the skin", said)

    def test_skins_lost_to_a_mesh_without_one_are_named(self):
        boxes = [self._box(0), self._box(1), cmds.polyCube(name="crate", ch=False)[0]]
        self._pose(self.joints, 40)
        here = self._corners(*boxes)
        combined, said = self._combine(boxes)
        self.assertInPlace([combined], here)
        self.assertEqual(cmds.ls(type="skinCluster"), [])
        self.assertIn("box0, box1", said)
        self.assertIn("crate", said)

    def test_a_mesh_modeled_on_over_its_skin(self):
        """The weights are of the mesh before that: a face turned over, drawn out or deleted, still in its history."""
        for kind, tool, within in (
            ("turned", lambda box: cmds.polyNormal(box, normalMode=0, userNormalMode=0, ch=True), 1e-3),
            # Maya takes it in under the skin, drawn out from where the box was bound and not from where it is.
            ("drawn", lambda box: cmds.polyExtrudeFacet(f"{box}.f[0:3]", localTranslateZ=0.2, ch=True), 0.1),
            ("cut open", lambda box: cmds.delete(f"{box}.f[0:3]"), 1e-4),
        ):
            with self.subTest(kind=kind):
                self.setUp()
                boxes = self._boxes()
                tool(boxes[1])
                there = self._went(boxes, back=40)
                combined, said = self._combine(boxes)
                self.assertEqual(said, "")
                self.assertSkinIntact(combined)
                self._pose(self.joints, -25)
                self.assertInPlace([combined], there, within)

    def test_what_else_deforms_the_meshes_is_named_as_it_goes(self):
        boxes = self._boxes()
        cmds.deltaMush(boxes[1], name="mush")
        _combined, said = self._combine(boxes)
        self.assertIn("mush (deltaMush)", said)

    def test_each_group_of_skinned_meshes_is_skinned(self):
        for options in (dict(group_by_material=True), dict(cluster_by_distance=True, threshold=4.0)):
            with self.subTest(options=options):
                self.setUp()
                boxes = self._boxes()
                MatUtils.assign_mat(boxes[1], "mat0")
                cmds.delete(boxes.pop())
                far = [self._box(8), self._box(9)]
                MatUtils.assign_mat(far, "mat8")
                boxes += far
                there = self._went(boxes, back=40)
                combined, said = self._combine(boxes, **options)
                self.assertEqual((sorted(combined), said), (["box0", "box8"], ""))
                self._pose(self.joints, -25)
                self.assertInPlace(combined, there)

    def test_skinned_meshes_under_a_group_and_uvs_by_another_name(self):
        boxes = self._boxes()
        cmds.polyUVSet(boxes[1], rename=True, uvSet="map1", newUVSet="UVChannel_1")
        stage = cmds.group(boxes[1:], name="stage")
        there = self._went(boxes, back=40)
        combined, said = self._combine([boxes[0], stage])
        self.assertEqual(said, "")
        self.assertEqual(cmds.polyUVSet(combined, query=True, allUVSets=True), ["map1"])
        self._pose(self.joints, -25)
        self.assertInPlace([combined], there)

    def test_one_undo_gives_the_skinned_meshes_back_and_a_redo_combines_them_again(self):
        cmds.undoInfo(state=True, infinity=True)
        boxes = self._boxes()
        there = self._went(boxes, back=40)
        here, skins = self._corners(*boxes), set(cmds.ls(type="skinCluster"))
        combined = EditUtils.combine_objects(boxes)
        for _ in range(2):
            cmds.undo()
            self.assertEqual(set(cmds.ls(type="skinCluster")), skins)
            self.assertInPlace(boxes, here)
            cmds.redo()
            cmds.undoInfo(stateWithoutFlush=False)
            self._pose(self.joints, -25)
            self.assertInPlace([combined], there)
            self._pose(self.joints, 40)
            cmds.undoInfo(stateWithoutFlush=True)

    def test_a_skinned_mesh_under_a_skinned_mesh_comes_too(self):
        boxes = [self._box(x) for x in range(3)]
        cmds.setAttr("box1.inheritsTransform", False)
        for channel in ("translate", "rotate", "scale"):
            for axis in "XYZ":
                cmds.setAttr(f"box1.{channel}{axis}", lock=False)
        boxes[1] = cmds.parent("box1", "box0", relative=True)[0]
        there = self._went(boxes, back=40)
        combined, said = self._combine([boxes[0], boxes[2]])
        self.assertEqual(said, "")
        self._pose(self.joints, -25)
        self.assertInPlace([combined], there)

    def test_the_shapes_of_skinned_meshes_go_with_them(self):
        """Those the skin moves on, and those that come after it."""
        boxes = [self._box(x) for x in range(3)]
        up = {v: (0, 0.05 * v, 0) for v in range(12)}
        self._shape(boxes[0], "smile", up, "mouth", frontOfChain=True)
        self._shape(boxes[1], "smile", up, "eyes", after=True)
        plugs = ("mouth.smile", "eyes.smile")
        self._pose(self.joints, -25)
        posed = self._through(boxes, plugs)
        self._pose(self.joints, 40)
        through = self._through(boxes, plugs)
        combined, said = self._combine(boxes)
        self.assertEqual(said, "")
        kinds = [cmds.nodeType(node) for node in self._deformers(combined)]
        self.assertEqual(kinds, ["blendShape", "skinCluster", "blendShape"])
        self.assertGoThrough([combined], through)
        self._pose(self.joints, -25)
        self.assertGoThrough([combined], posed)

    def test_shapes_go_with_the_skin_that_cannot_stay(self):
        boxes = [self._box(0), cmds.polyCube(name="crate", sx=2, sy=2, sz=2, ch=False)[0]]
        cmds.move(0, 0, 5, boxes[1])
        for box, node, name in zip(boxes, ("mouth", "lid"), ("smile", "open")):
            self._shape(box, name, {v: (0, 0.05 * v, 0) for v in range(12)}, node)
        self._pose(self.joints, 40)
        cmds.setAttr("mouth.smile", 0.5)
        through = self._through(boxes, ("lid.open",))
        combined, said = self._combine(boxes)
        self.assertGoThrough([combined], through)
        self.assertEqual(self._deformers(combined), ["lid"])
        self.assertRegex(said, "box0.*mouth.*smile")
        self.assertNotIn("lid", said)


class TestCombineShapes(SkinnedMeshes, MayaTkTestCase):
    """combine_objects on meshes with blend shapes: each keeps its own on what comes out."""

    def _boxes(self, scaled=True, **kwargs):
        """Three boxes that stand each its own way; the first two have a blendShape of their own, with a target of
        the same name in both, the second another one on it."""
        boxes = [cmds.polyCube(name=f"box{x}", sx=2, sy=2, sz=2, ch=False)[0] for x in range(3)]
        for x, box in enumerate(boxes):
            cmds.xform(box, translation=(3 * x, 1, 0), rotation=(0, 30 * x, 20), scale=(1, 1 + x * scaled, 1))
        self._shape(boxes[0], "smile", {v: (0, 0.05 * v, 0) for v in range(12)}, "mouth", **kwargs)
        self._shape(boxes[1], "smile", {v: (0.05 * v, 0, 0) for v in range(8, 20)}, "eyes", **kwargs)
        self._shape(boxes[1], "blink", {v: (0, 0, 0.5) for v in range(8)}, "eyes")
        for plug in self.PLUGS:
            cmds.setAttr(plug, 0.5)
        return boxes

    PLUGS = ("mouth.smile", "eyes.smile", "eyes.blink")

    def test_each_mesh_brings_its_own(self):
        boxes = self._boxes()
        ShapeRecord.write_painted("eyes.weightList[0].weights", np.linspace(0.3, 1, 26))
        cmds.setAttr("eyes.envelope", 0.8)
        for time, value in ((1, 0), (10, 1)):
            cmds.setKeyframe("mouth.smile", time=time, value=value)
        cmds.connectAttr(cmds.spaceLocator(name="handle")[0] + ".translateX", "eyes.smile")
        plugs = ("mouth.smile", "handle.translateX", "eyes.blink")
        through, stood = self._through(boxes, plugs), self._corners(*boxes)
        combined = EditUtils.combine_objects(boxes)
        self.assertInPlace([combined], stood)
        self.assertGoThrough([combined], through)
        self.assertEqual(self._deformers(combined), ["mouth", "eyes"])
        self.assertEqual(cmds.aliasAttr("eyes", query=True), ["smile", "weight[0]", "blink", "weight[1]"])
        self.assertEqual(cmds.keyframe("mouth.smile", query=True, valueChange=True), [0, 1])
        self.assertEqual(cmds.getAttr("eyes.envelope"), np.float32(0.8))

    def test_meshes_under_a_group_and_one_node_that_moves_two(self):
        boxes = self._boxes()
        cmds.blendShape("mouth", edit=True, geometry=boxes[2])
        at = ShapeRecord.index_of("mouth", "box2Shape")
        way = f"mouth.inputTarget[{at}].inputTargetGroup[0].inputTargetItem[6000]"
        ShapeRecord.write_deltas(
            (f"{way}.inputPointsTarget", f"{way}.inputComponentsTarget"), np.linspace(0, 1, 78).reshape(-1, 3)
        )
        group = cmds.group(boxes, name="head")
        cmds.xform(group, rotation=(0, 40, 0), scale=(2, 1, 1))
        through = self._through(boxes, self.PLUGS)
        combined = EditUtils.combine_objects([group, cmds.polyCube(name="hat", ch=False)[0]])
        self.assertEqual(self._deformers(combined), ["mouth", "eyes"])
        hat = self._corners(cmds.polyCube(ch=False)[0])
        self.assertGoThrough([combined], {key: np.concatenate([each, hat]) for key, each in through.items()})

    def test_a_mesh_under_a_mesh_comes_too(self):
        """polyUnite takes it with the one it is under, given or not, and ahead of that where it comes first."""
        for front in (False, True):
            with self.subTest(front=front):
                cmds.file(new=True, force=True)
                boxes = self._boxes()
                kid = cmds.parent(boxes[1], boxes[0])[0]
                cmds.reorder(kid, front=front, back=not front)
                twin = cmds.instance(cmds.polyCube(name="hat", ch=False)[0], name="twin")[0]
                hat = cmds.parent("hat", kid)[0]
                shown = ["box0", kid, hat, "box2"]
                through, stands = self._through(shown, self.PLUGS), self._corners(twin)
                combined, said = self._combine(["box0", "box2"])
                self.assertEqual((said, cmds.ls("box*", "hat*", type="transform")), ("", [combined]))
                self.assertGoThrough([combined], through)
                self.assertEqual(set(self._deformers(combined)), {"mouth", "eyes"})
                self.assertInPlace([twin], stands)

    def test_shapes_in_the_frames_of_the_surface(self):
        """Of a scaled mesh, once the scene is opened again: Maya's node goes by the scale it had until then."""
        for scaled in (False, True):
            with self.subTest(scaled=scaled), ptk.TempArtifacts("mayatk_test") as temp:
                cmds.file(new=True, force=True)
                boxes = self._boxes(scaled, tangentSpace=True)
                through = self._through(boxes, self.PLUGS)
                combined, said = self._combine(boxes)
                if scaled:
                    self.assertRegex(said, "eyes.*smile.*opened again")
                    cmds.file(rename=temp.path(extension=".ma"))
                    path = cmds.file(save=True, type="mayaAscii", force=True)
                    cmds.file(path, open=True, force=True)
                else:
                    self.assertEqual(said, "")
                self.assertGoThrough([combined], through)
                cmds.dgdirty(allPlugs=True)
                self.assertGoThrough([combined], through)
                cmds.file(new=True, force=True)

    def test_an_instance_that_was_not_given_keeps_its_shapes(self):
        for uninstance in (True, False):
            with self.subTest(uninstance=uninstance):
                cmds.file(new=True, force=True)
                boxes = self._boxes()
                twin = cmds.instance(boxes[1], name="twin")[0]
                cmds.move(0, 0, 9, twin)
                through, beside = (self._through(meshes, self.PLUGS) for meshes in (boxes, [twin]))
                combined = EditUtils.combine_objects(boxes, uninstance=uninstance)
                self.assertGoThrough([combined], through)
                self.assertGoThrough([twin], beside)

    def test_a_target_that_is_a_mesh_stays_and_is_named(self):
        boxes = self._boxes()
        target = cmds.duplicate(boxes[0], name="laugh")[0]
        cmds.move(0, 1, 0, f"{target}.vtx[3]", relative=True)
        cmds.blendShape("mouth", edit=True, target=(boxes[0], 1, target, 1.0))
        plugs = (*self.PLUGS, "mouth.laugh")
        through, stands = self._through(boxes, plugs), self._corners(target)
        with mock.patch.object(cmds, "warning") as warned:
            combined = EditUtils.combine_objects(boxes)
        self.assertGoThrough([combined], through)
        self.assertInPlace([target], stands)
        self.assertRegex(warned.call_args[0][0], "mouth.*laugh")

    def test_shapes_of_a_referenced_mesh_are_named(self):
        with ptk.TempArtifacts("mayatk_test") as temp:
            path = temp.path(extension=".ma").replace("\\", "/")
            box = self._boxes()[0]
            cmds.select(box)
            cmds.file(path, exportSelected=True, type="mayaAscii", force=True, constructionHistory=True)
            cmds.file(new=True, force=True)
            cmds.file(path, reference=True, namespace="ref")
            boxes = ["ref:box0", cmds.polyCube(name="hat", ch=False)[0]]
            stood = self._corners(*boxes)
            with mock.patch.object(cmds, "warning") as warned:
                combined = EditUtils.combine_objects(boxes)
            self.assertInPlace([combined], stood)
            self.assertRegex(warned.call_args[0][0], "box0.*mouth.*smile")
            cmds.file(new=True, force=True)

    def test_one_undo_gives_them_back_and_a_redo_combines_them_again(self):
        cmds.undoInfo(state=True, infinity=True)
        for frames in (False, True):
            with self.subTest(in_frames=frames):
                cmds.file(new=True, force=True)
                boxes = self._boxes(not frames, tangentSpace=frames)
                ShapeRecord.write_painted("eyes.weightList[0].weights", np.linspace(0.3, 1, 26))
                through, stood = self._through(boxes, self.PLUGS), self._corners(*boxes)
                cmds.flushUndo()
                combined = EditUtils.combine_objects(boxes)
                for _ in range(2):
                    cmds.undo()
                    self.assertEqual([self._deformers(box) for box in boxes], [["mouth"], ["eyes"], []])
                    self.assertInPlace(boxes, stood)
                    self.assertGoThrough(boxes, through)
                    cmds.redo()
                    self.assertInPlace([combined], stood)
                    self.assertGoThrough([combined], through)


if __name__ == "__main__":
    # Manually run the test runner if executed directly
    # But we'll use the run_tests.py wrapper usually
    unittest.main()
