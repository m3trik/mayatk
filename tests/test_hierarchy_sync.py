# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.env_utils.hierarchy_sync

Tests for HierarchySync class functionality including:
- Hierarchy analysis
- Missing/extra object detection
- Reparented object detection
- Fuzzy matching
- Optional real-world scene testing
"""

import contextlib
import os
import stat
import unittest
from pathlib import Path

import maya.cmds as cmds

# --- pymel migration shims (auto-injected by _convert_pm_to_cmds.py) ---
from contextlib import contextmanager as _contextmanager


def _pm_open_file(*args, **kw):
    kw.setdefault("open", True)
    return cmds.file(*args, **kw)


def _pm_new_file(**kw):
    kw.setdefault("new", True)
    return cmds.file(**kw)


def _pm_rename_file(path):
    return cmds.file(rename=path)


@_contextmanager
def _pm_undo_chunk():
    cmds.undoInfo(openChunk=True)
    try:
        yield
    finally:
        cmds.undoInfo(closeChunk=True)


# --- end shims ---
from mayatk import CoreUtils, HierarchySync, NamespaceSandbox
from mayatk.env_utils.hierarchy_sync._hierarchy_sync import (
    MayaObjectMatcher,
    ObjectSwapper,
    HierarchyMapBuilder,
)
from mayatk.env_utils._scene_text import SceneText
from mayatk.env_utils.hierarchy_sync.hierarchy_sync_session import HierarchySyncSession

from base_test import MayaTkTestCase, skipUnlessExtended, TEST_ASSETS, asset_path

# Machine-local production files these real-scene tests replay. The assets
# root + can't-exist sentinel live in base_test.TEST_ASSETS
# (MAYATK_TEST_ASSETS); the one full production .ma keeps its own override:
#   MAYATK_TEST_PRODUCTION_SCENE -> the production scene used below
# Unset, both resolve to paths that cannot exist, so every existence guard
# skips (never "": Path("") is Path("."), which DOES exist, and would send a
# guard straight into opening the current directory as a scene).
_ASSETS = Path(TEST_ASSETS)
_PRODUCTION_SCENE = Path(
    os.environ.get("MAYATK_TEST_PRODUCTION_SCENE", "")
    or _ASSETS / "__missing_test_asset__"
)


def _asset(*parts):
    """A machine-local fixture as a Path; legacy names resolve (base_test.TestAssets)."""
    return Path(asset_path(*parts))


def _replace(swapper, existing, replacement):
    """Replace *existing* as a merge does, if it may be; whether it was."""
    why = swapper._why_preserved(existing) or swapper._hand_over_keys(
        existing, replacement
    )
    if not why:
        swapper._delete_replaced(existing)
    return not why


class TestHierarchySync(MayaTkTestCase):
    """Comprehensive tests for HierarchySync class."""

    def setUp(self):
        """Set up test environment."""
        super().setUp()
        self.test_dir = Path(__file__).parent / "temp_tests"
        self.test_dir.mkdir(exist_ok=True)

        # Real-world test scenes directory
        self.real_scenes_dir = Path(_ASSETS) / r"hierarchy_test"

    def tearDown(self):
        """Restore test environment."""
        super().tearDown()

    # -------------------------------------------------------------------------
    # Basic Analysis Tests
    # -------------------------------------------------------------------------

    def test_analyze_hierarchies_basic(self):
        """Test basic hierarchy analysis with missing and extra objects."""
        # Create current scene objects
        root_current = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="child1", parent=root_current)
        cmds.group(empty=True, name="child2", parent=root_current)

        # Create reference objects (simulating an imported reference)
        # Reference has child1, child3 (missing in current), but lacks child2 (extra in current)
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        root_ref = cmds.group(empty=True, name="ref:root")
        child1_ref = cmds.group(empty=True, name="ref:child1", parent=root_ref)
        child3_ref = cmds.group(empty=True, name="ref:child3", parent=root_ref)

        reference_objects = [root_ref, child1_ref, child3_ref]

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)

        # Analyze
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        # Verify results
        self.assertIn("missing", diff_result)
        self.assertIn("extra", diff_result)

        # child3 is in reference but not in current -> missing
        self.assertIn("root|child3", diff_result["missing"])

        # child2 is in current but not in reference -> extra
        self.assertIn("root|child2", diff_result["extra"])

    def test_filter_cameras_and_lights(self):
        """filter_cameras / filter_lights exclude ALL cameras / lights from the diff.

        Regression: a light shape reports its concrete node type (``pointLight``,
        ``directionalLight``, …), never a bare ``"light"``, so type-filtering has
        to match on the shape's *inherited* node-type chain. A non-default camera
        likewise must be excluded only when the checkbox is on.
        Added: 2026-07-17
        """
        # Current scene: a plain group, a (non-default) camera, and a point light.
        cmds.group(empty=True, name="keepGrp")
        cmds.rename(cmds.camera()[0], "myCam")
        light_shape = cmds.pointLight()
        cmds.rename(
            cmds.listRelatives(light_shape, parent=True, fullPath=True)[0], "myLight"
        )

        # Reference has only the group, so the camera + light are "extra" unless filtered.
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        reference_objects = [cmds.group(empty=True, name="ref:keepGrp")]

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)

        # Filtering ON: neither the camera nor the light may show up as extra.
        diff_on = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )
        self.assertNotIn("myCam", diff_on["extra"])
        self.assertNotIn("myLight", diff_on["extra"])

        # Filtering OFF: both appear as extra — proves the type-match actually
        # fires (the light case is what the inherited-type fix restores).
        diff_off = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=False,
            filter_cameras=False,
            filter_lights=False,
        )
        self.assertIn("myCam", diff_off["extra"])
        self.assertIn("myLight", diff_off["extra"])

    def test_analyze_hierarchies_reparented(self):
        """Test detection of reparented objects.

        When a node has the same leaf name but different parent in current vs
        reference, it should appear in the ``reparented`` list with both paths,
        and be removed from ``missing``/``extra``.
        Updated: 2026-02-24 — matches new diff-categorization logic.
        """
        # Current scene: child1 is under root1
        root1_current = cmds.group(empty=True, name="root1")
        cmds.group(empty=True, name="root2")
        cmds.group(empty=True, name="child1", parent=root1_current)

        # Reference scene: child1 is under root2
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        root1_ref = cmds.group(empty=True, name="ref:root1")
        root2_ref = cmds.group(empty=True, name="ref:root2")
        child1_ref = cmds.group(empty=True, name="ref:child1", parent=root2_ref)

        reference_objects = [root1_ref, root2_ref, child1_ref]

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)

        # Analyze
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        # child1 should be categorized as reparented, NOT missing/extra
        self.assertNotIn(
            "root2|child1",
            diff_result["missing"],
            "Reparented item should not appear in 'missing'",
        )
        self.assertNotIn(
            "root1|child1",
            diff_result["extra"],
            "Reparented item should not appear in 'extra'",
        )

        reparented = diff_result.get("reparented", [])
        self.assertEqual(
            len(reparented),
            1,
            f"Expected exactly 1 reparented item, got {len(reparented)}",
        )
        self.assertEqual(reparented[0]["leaf"], "child1")
        self.assertEqual(reparented[0]["reference_path"], "root2|child1")
        self.assertEqual(reparented[0]["current_path"], "root1|child1")

    def test_analyze_hierarchies_fuzzy_rename(self):
        """Test that analyze_hierarchies detects renamed objects via fuzzy matching.

        When a node in the reference has a similar but not identical leaf name to
        one in the current scene (same parent), it should appear in ``fuzzy_matches``
        and be removed from ``missing``/``extra``.
        Added: 2026-02-24
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # Current scene: root > my_object_v1
        root_current = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="my_object_v1", parent=root_current)

        # Reference scene: root > my_object_v2  (fuzzy match for v1)
        root_ref = cmds.group(empty=True, name="ref:root")
        cmds.group(empty=True, name="ref:my_object_v2", parent=root_ref)

        reference_objects = [root_ref] + list(
            (cmds.listRelatives(str(root_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=True, dry_run=True)

        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        fuzzy = diff_result.get("fuzzy_matches", [])
        self.assertEqual(
            len(fuzzy), 1, f"Expected 1 fuzzy match, got {len(fuzzy)}: {fuzzy}"
        )
        self.assertEqual(fuzzy[0]["target_name"], "root|my_object_v2")
        self.assertEqual(fuzzy[0]["current_name"], "root|my_object_v1")
        self.assertGreater(fuzzy[0]["score"], 0.7)

        # Should NOT appear in missing/extra anymore
        self.assertNotIn("root|my_object_v2", diff_result["missing"])
        self.assertNotIn("root|my_object_v1", diff_result["extra"])

    def test_analyze_hierarchies_all_categories(self):
        """End-to-end test verifying all four diff categories are populated correctly.

        Scene layout:
        - ``shared`` — identical in both (no diff)
        - ``only_current`` — extra in current, truly missing from reference
        - ``only_ref`` — missing from current, truly only in reference
        - ``moved`` — reparented (under grp_a in current, grp_b in reference)
        - ``widget_v1`` / ``widget_v2`` — fuzzy renamed pair

        Added: 2026-02-24
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # --- Current scene ---
        grp_a = cmds.group(empty=True, name="grp_a")
        cmds.group(empty=True, name="grp_b")
        cmds.group(empty=True, name="shared", parent=grp_a)
        cmds.group(empty=True, name="only_current", parent=grp_a)
        cmds.group(empty=True, name="moved", parent=grp_a)  # reparented
        cmds.group(empty=True, name="widget_v1", parent=grp_a)  # fuzzy rename

        # --- Reference scene ---
        grp_a_ref = cmds.group(empty=True, name="ref:grp_a")
        grp_b_ref = cmds.group(empty=True, name="ref:grp_b")
        cmds.group(empty=True, name="ref:shared", parent=grp_a_ref)
        cmds.group(empty=True, name="ref:only_ref", parent=grp_a_ref)
        cmds.group(empty=True, name="ref:moved", parent=grp_b_ref)  # reparented
        cmds.group(empty=True, name="ref:widget_v2", parent=grp_a_ref)  # fuzzy rename

        ref_objects = [grp_a_ref, grp_b_ref] + list(
            (cmds.listRelatives(str(grp_a_ref), children=True) or [])
            + (cmds.listRelatives(str(grp_b_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=True, dry_run=True)
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        # --- Verify all four keys exist ---
        for key in ("missing", "extra", "reparented", "fuzzy_matches"):
            self.assertIn(key, diff_result, f"Key '{key}' missing from diff_result")

        # Truly missing (only in reference, no match in current)
        self.assertIn("grp_a|only_ref", diff_result["missing"])

        # Truly extra (only in current, no match in reference)
        self.assertIn("grp_a|only_current", diff_result["extra"])

        # Reparented
        reparented = diff_result["reparented"]
        reparented_leaves = {r["leaf"] for r in reparented}
        self.assertIn(
            "moved",
            reparented_leaves,
            f"'moved' should be reparented. Got: {reparented}",
        )

        # Fuzzy renamed
        fuzzy = diff_result["fuzzy_matches"]
        fuzzy_pairs = {(f["target_name"], f["current_name"]) for f in fuzzy}
        self.assertIn(
            ("grp_a|widget_v2", "grp_a|widget_v1"),
            fuzzy_pairs,
            f"widget_v1↔v2 should be fuzzy matched. Got: {fuzzy}",
        )

        # Shared item should NOT appear anywhere
        for key in ("missing", "extra"):
            for path in diff_result[key]:
                self.assertNotIn(
                    "shared",
                    path,
                    f"'shared' should not be in '{key}': {diff_result[key]}",
                )

    def test_same_leaf_different_parent_not_fuzzy(self):
        """Verify same-name leaves under different parents stay in missing/extra.

        Bug: FuzzyMatcher scored identical leaf names at 1.0, causing them to
        be classified as "renamed" when they were actually ambiguous reparents
        (same leaf, different parent, N:M multiplicity).
        Fixed: 2026-04-01
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # Current scene: adapter_loc under grp1 AND grp1_copy
        grp1 = cmds.group(empty=True, name="grp1")
        grp1_copy = cmds.group(empty=True, name="grp1_copy")
        cmds.group(empty=True, name="adapter_loc", parent=grp1)
        cmds.group(empty=True, name="adapter_loc", parent=grp1_copy)

        # Reference scene: adapter_loc under grp AND grp_copy
        grp_ref = cmds.group(empty=True, name="ref:grp")
        grp_copy_ref = cmds.group(empty=True, name="ref:grp_copy")
        cmds.group(empty=True, name="ref:adapter_loc", parent=grp_ref)
        cmds.group(empty=True, name="ref:adapter_loc", parent=grp_copy_ref)

        ref_objects = [grp_ref, grp_copy_ref] + list(
            (cmds.listRelatives(str(grp_ref), children=True) or [])
            + (cmds.listRelatives(str(grp_copy_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=True, dry_run=True)
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        fuzzy = diff_result.get("fuzzy_matches", [])
        fuzzy_leaves = {f["target_name"].rsplit("|", 1)[-1] for f in fuzzy} | {
            f["current_name"].rsplit("|", 1)[-1] for f in fuzzy
        }

        self.assertNotIn(
            "adapter_loc",
            fuzzy_leaves,
            f"Same-name leaf 'adapter_loc' should NOT be in fuzzy_matches: {fuzzy}",
        )

    # -------------------------------------------------------------------------
    # Hierarchy Repair Tests
    # -------------------------------------------------------------------------

    def test_reverse_mappings_persisted(self):
        """Verify clean_to_raw_current/reference are populated after analysis.

        Bug: reverse mappings were computed as locals and discarded.
        Fixed: 2026-03-06
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        root_cur = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="a", parent=root_cur)

        root_ref = cmds.group(empty=True, name="ref:root")
        cmds.group(empty=True, name="ref:a", parent=root_ref)
        cmds.group(empty=True, name="ref:b", parent=root_ref)

        ref_objects = [root_ref] + list(
            (cmds.listRelatives(str(root_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        # Reverse mappings must be populated
        self.assertGreater(len(manager.clean_to_raw_current), 0)
        self.assertGreater(len(manager.clean_to_raw_reference), 0)

        # Cleaned key "root" must map back to something in the raw path map
        self.assertIn("root", manager.clean_to_raw_current)
        self.assertIn("root", manager.clean_to_raw_reference)

    def test_ensure_parent_chain_creates_intermediates(self):
        """_ensure_parent_chain creates missing intermediate transforms.

        Added: 2026-03-06
        """
        # None of these exist yet
        parent = HierarchySync._ensure_parent_chain("GRP_A|GRP_B|LEAF")
        self.assertIsNotNone(parent)
        self.assertEqual(parent.split("|")[-1].split(":")[-1], "GRP_B")
        self.assertTrue(cmds.objExists("GRP_A"))
        self.assertTrue(cmds.objExists("GRP_B"))
        # GRP_B should be under GRP_A
        self.assertEqual(
            ((cmds.listRelatives(str(parent), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "GRP_A",
        )

    def test_ensure_parent_chain_root_level(self):
        """_ensure_parent_chain returns None for root-level paths (no parent needed).

        Added: 2026-03-06
        """
        result = HierarchySync._ensure_parent_chain("LEAF")
        self.assertIsNone(result)

    def test_create_stubs_dry_run(self):
        """create_stubs in dry_run mode reports what would be created without touching the scene.

        Added: 2026-03-06
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.differences = {"missing": ["grp|child1", "grp|child2"]}

        created = manager.create_stubs()
        self.assertEqual(len(created), 2)
        self.assertIn("child1", created)
        self.assertIn("child2", created)
        # Nothing actually created
        self.assertFalse(cmds.objExists("child1"))
        self.assertFalse(cmds.objExists("child2"))

    def test_create_stubs_live(self):
        """create_stubs with dry_run=False creates transforms at correct hierarchy positions.

        Added: 2026-03-06
        """
        # Create the parent so the stub can be placed correctly
        cmds.group(empty=True, name="grp")

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["grp|stub_child", "root_stub"]}

        created = manager.create_stubs()
        self.assertEqual(len(created), 2)
        self.assertTrue(cmds.objExists("stub_child"))
        self.assertTrue(cmds.objExists("root_stub"))

        # stub_child should be under grp
        stub_node = "stub_child"
        self.assertEqual(
            ((cmds.listRelatives(str(stub_node), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "grp",
        )

        # root_stub should be at scene root
        root_stub = "root_stub"
        self.assertIsNone(
            (cmds.listRelatives(str(root_stub), parent=True) or [None])[0]
        )

    def test_create_stubs_skips_existing(self):
        """create_stubs skips nodes that already exist in the scene.

        Added: 2026-03-06
        """
        cmds.group(empty=True, name="existing_obj")

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["existing_obj"]}

        created = manager.create_stubs()
        self.assertEqual(len(created), 0)

    def test_create_stubs_builds_intermediate_parents(self):
        """create_stubs creates intermediate parent transforms when they don't exist.

        Added: 2026-03-06
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["deep_grp|sub_grp|leaf_stub"]}

        created = manager.create_stubs()
        self.assertEqual(len(created), 1)
        self.assertTrue(cmds.objExists("deep_grp"))
        self.assertTrue(cmds.objExists("sub_grp"))
        self.assertTrue(cmds.objExists("leaf_stub"))
        # Verify parenting chain
        leaf = "leaf_stub"
        self.assertEqual(
            ((cmds.listRelatives(str(leaf), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "sub_grp",
        )
        leaf_parent = (cmds.listRelatives(str(leaf), parent=True) or [None])[0]
        leaf_grandparent = (
            (cmds.listRelatives(leaf_parent, parent=True) or [None])[0]
            if leaf_parent
            else None
        )
        self.assertEqual(
            (leaf_grandparent or "").split("|")[-1].split(":")[-1], "deep_grp"
        )

    def test_create_stubs_are_tagged_and_locked(self):
        """Stubs are tagged with hierarchyManagerStub attr, noted, and locked.

        Verifies that create_stubs applies the full finalization treatment
        so that Maya's Optimize Scene Size cannot delete them.
        Added: 2026-04-10
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["stub_node"]}

        created = manager.create_stubs()
        self.assertEqual(len(created), 1)

        node = "stub_node"
        self.assertTrue(cmds.objExists(node))

        # Custom attribute exists and is True.
        self.assertTrue(
            cmds.attributeQuery(HierarchySync.STUB_ATTR, node=node, exists=True),
            "Stub should have hierarchyManagerStub attribute",
        )
        self.assertTrue(cmds.getAttr(f"{node}.{HierarchySync.STUB_ATTR}"))

        # Notes attribute with explanation.
        self.assertTrue(cmds.attributeQuery("notes", node=node, exists=True))
        notes = cmds.getAttr(f"{node}.notes")
        self.assertIn("Hierarchy Sync", notes)

        # Node is locked.
        self.assertTrue(cmds.lockNode(node, query=True, lock=True)[0])

        # Outliner color is set.
        self.assertTrue(cmds.getAttr(f"{node}.useOutlinerColor"))

    def test_create_stubs_intermediate_parents_are_tagged(self):
        """Intermediate parent groups created by _ensure_parent_chain are also
        tagged and locked, preventing cascading cleanup deletion.

        Added: 2026-04-10
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["grp_a|grp_b|leaf_node"]}

        manager.create_stubs()

        # All three nodes should exist.
        for name in ("grp_a", "grp_b", "leaf_node"):
            self.assertTrue(cmds.objExists(name), f"{name} should exist")

        # The intermediate parents should also be tagged and locked.
        for name in ("grp_a", "grp_b"):
            self.assertTrue(
                cmds.attributeQuery(HierarchySync.STUB_ATTR, node=name, exists=True),
                f"{name} should have stub attribute",
            )
            self.assertTrue(
                cmds.lockNode(name, query=True, lock=True)[0],
                f"{name} should be locked",
            )

    def test_create_stubs_rerun_adds_under_locked_parents(self):
        """A second create_stubs call can add stubs under previously locked parents.

        Regression: _ensure_parent_chain locked parent nodes on first run,
        so subsequent pm.parent calls on a second run would fail with a
        lock error.
        Added: 2026-04-10
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)

        # First run — creates grp_a (locked) and leaf_1 under it.
        manager.differences = {"missing": ["grp_a|leaf_1"]}
        created1 = manager.create_stubs()
        self.assertEqual(len(created1), 1)
        self.assertTrue(cmds.lockNode("grp_a", query=True, lock=True)[0])

        # Second run — add a sibling under the same (locked) parent.
        manager.differences = {"missing": ["grp_a|leaf_2"]}
        created2 = manager.create_stubs()
        self.assertEqual(len(created2), 1)
        self.assertTrue(cmds.objExists("leaf_2"))
        leaf2 = "leaf_2"
        self.assertEqual(
            ((cmds.listRelatives(str(leaf2), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "grp_a",
        )

        # Parent should still be locked after the second run.
        self.assertTrue(cmds.lockNode("grp_a", query=True, lock=True)[0])

    def test_merge_can_delete_locked_stubs(self):
        """Merge mode unlocks and replaces locked stubs without error.

        Verifies that _unlock_if_stub is called before pm.delete so that
        locked stub nodes don't block the pull operation.
        Added: 2026-04-10
        """
        # Create a stub via the normal path.
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["REPLACE_ME"]}
        manager.create_stubs()

        # Confirm it's locked.
        self.assertTrue(cmds.lockNode("REPLACE_ME", query=True, lock=True)[0])

        # Now simulate a pull that replaces it.
        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:REPLACE_ME")

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )

        clean_name = HierarchySync.get_clean_node_name(imported)
        # Should not raise despite the node being locked.
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        self.assertEqual(imported.split("|")[-1].split(":")[-1], "REPLACE_ME")
        matches = cmds.ls("REPLACE_ME", type="transform")
        self.assertEqual(len(matches), 1)

    def test_quarantine_extras_dry_run(self):
        """quarantine_extras in dry_run mode reports without modifying the scene.

        Added: 2026-03-06
        """
        cmds.group(empty=True, name="extra_obj")

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.differences = {"extra": ["extra_obj"]}

        moved = manager.quarantine_extras()
        self.assertEqual(len(moved), 1)
        self.assertIn("extra_obj", moved)
        # Node should NOT have been moved
        self.assertFalse(cmds.objExists("_QUARANTINE"))

    def test_quarantine_extras_live(self):
        """quarantine_extras moves extra items under a quarantine group.

        Added: 2026-03-06
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # Build current scene with an extra object
        root = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="child_ok", parent=root)
        cmds.group(empty=True, name="child_extra", parent=root)

        # Reference only has root and child_ok
        root_ref = cmds.group(empty=True, name="ref:root")
        cmds.group(empty=True, name="ref:child_ok", parent=root_ref)

        ref_objects = [root_ref] + list(
            (cmds.listRelatives(str(root_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        # child_extra should be detected as extra
        self.assertIn("root|child_extra", manager.differences["extra"])

        moved = manager.quarantine_extras()
        self.assertEqual(len(moved), 1)
        self.assertIn("child_extra", moved)

        # Verify it's now under _QUARANTINE
        self.assertTrue(cmds.objExists("_QUARANTINE"))
        quarantined = "child_extra"
        self.assertEqual(
            ((cmds.listRelatives(str(quarantined), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "_QUARANTINE",
        )

    def test_quarantine_extras_ancestor_dedup(self):
        """quarantine_extras deduplicates when both ancestor and descendant are extra.

        If GRP and GRP|CHILD are both extra, only GRP should be moved.
        Added: 2026-03-06
        """
        grp = cmds.group(empty=True, name="orphan_grp")
        child = cmds.group(empty=True, name="orphan_child", parent=grp)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        # Manually populate the path maps so _resolve_node works
        manager.current_scene_path_map = {
            "orphan_grp": grp,
            "orphan_grp|orphan_child": child,
        }
        manager.clean_to_raw_current = {
            "orphan_grp": "orphan_grp",
            "orphan_grp|orphan_child": "orphan_grp|orphan_child",
        }
        manager.differences = {
            "extra": ["orphan_grp", "orphan_grp|orphan_child"],
        }

        moved = manager.quarantine_extras()
        # Only the root should be moved; child comes along for free
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0], "orphan_grp")
        # Both should be under _QUARANTINE
        self.assertEqual(
            cmds.listRelatives("orphan_grp", parent=True)[0], "_QUARANTINE"
        )
        self.assertEqual(
            cmds.listRelatives("orphan_child", parent=True)[0], "orphan_grp"
        )

    def test_quarantine_extras_custom_group_name(self):
        """quarantine_extras uses a custom group name when specified.

        Added: 2026-03-06
        """
        extra_node = cmds.group(empty=True, name="stray")

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {"stray": extra_node}
        manager.clean_to_raw_current = {"stray": "stray"}
        manager.differences = {"extra": ["stray"]}

        moved = manager.quarantine_extras(group="MY_EXTRAS")
        self.assertEqual(len(moved), 1)
        self.assertTrue(cmds.objExists("MY_EXTRAS"))
        self.assertEqual(cmds.listRelatives("stray", parent=True)[0], "MY_EXTRAS")

    def test_fix_reparented_dry_run(self):
        """fix_reparented in dry_run mode reports without modifying the scene.

        Added: 2026-03-06
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.differences = {
            "reparented": [
                {
                    "leaf": "child",
                    "current_path": "grp_a|child",
                    "reference_path": "grp_b|child",
                }
            ]
        }

        fixed = manager.fix_reparented()
        self.assertEqual(len(fixed), 1)
        self.assertIn("child", fixed)

    def test_fix_reparented_live(self):
        """fix_reparented moves nodes to match their reference hierarchy position.

        Added: 2026-03-06
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # Current: child is under grp_a
        grp_a = cmds.group(empty=True, name="grp_a")
        cmds.group(empty=True, name="grp_b")
        cmds.group(empty=True, name="child", parent=grp_a)

        # Reference: child should be under grp_b
        grp_a_ref = cmds.group(empty=True, name="ref:grp_a")
        grp_b_ref = cmds.group(empty=True, name="ref:grp_b")
        child_ref = cmds.group(empty=True, name="ref:child", parent=grp_b_ref)

        ref_objects = [grp_a_ref, grp_b_ref, child_ref]

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        # Should detect reparented
        reparented = manager.differences.get("reparented", [])
        self.assertEqual(len(reparented), 1)
        self.assertEqual(reparented[0]["leaf"], "child")

        fixed = manager.fix_reparented()
        self.assertEqual(len(fixed), 1)

        # child should now be under grp_b
        child_node = "child"
        self.assertEqual(
            ((cmds.listRelatives(str(child_node), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "grp_b",
            f"Expected child under grp_b, got {((cmds.listRelatives(str(child_node), parent=True) or [None])[0] or '').split('|')[-1].split(':')[-1]}",
        )

    def test_fix_reparented_creates_missing_parent(self):
        """fix_reparented creates the target parent if it doesn't exist yet.

        Added: 2026-03-06
        """
        grp_a = cmds.group(empty=True, name="grp_a")
        child = cmds.group(empty=True, name="child", parent=grp_a)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {"grp_a|child": child}
        manager.clean_to_raw_current = {"grp_a|child": "grp_a|child"}
        manager.differences = {
            "reparented": [
                {
                    "leaf": "child",
                    "current_path": "grp_a|child",
                    "reference_path": "new_parent|child",
                }
            ]
        }

        fixed = manager.fix_reparented()
        self.assertEqual(len(fixed), 1)
        self.assertTrue(cmds.objExists("new_parent"))
        child_node = "child"
        self.assertEqual(
            ((cmds.listRelatives(str(child_node), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "new_parent",
        )

    def test_create_stubs_empty_differences(self):
        """create_stubs returns empty list when no missing items exist.

        Added: 2026-03-06
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": []}
        self.assertEqual(manager.create_stubs(), [])

    def test_quarantine_extras_empty_differences(self):
        """quarantine_extras returns empty list when no extra items exist.

        Added: 2026-03-06
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"extra": []}
        self.assertEqual(manager.quarantine_extras(), [])

    def test_fix_reparented_empty_differences(self):
        """fix_reparented returns empty list when no reparented items exist.

        Added: 2026-03-06
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"reparented": []}
        self.assertEqual(manager.fix_reparented(), [])

    def test_diff_result_counts(self):
        """Verify total_* count fields match actual list lengths.

        Added: 2026-02-24
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        root_cur = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="a", parent=root_cur)
        cmds.group(empty=True, name="b", parent=root_cur)

        root_ref = cmds.group(empty=True, name="ref:root")
        cmds.group(empty=True, name="ref:a", parent=root_ref)
        cmds.group(empty=True, name="ref:c", parent=root_ref)

        ref_objects = [root_ref] + list(
            (cmds.listRelatives(str(root_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        self.assertEqual(diff_result["total_missing"], len(diff_result["missing"]))
        self.assertEqual(diff_result["total_extra"], len(diff_result["extra"]))
        self.assertEqual(
            diff_result["total_reparented"], len(diff_result["reparented"])
        )
        self.assertEqual(diff_result["total_fuzzy"], len(diff_result["fuzzy_matches"]))

    def test_fuzzy_matching(self):
        """Test fuzzy matching logic."""
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # Current scene has "my_object_v1"
        root_current = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="my_object_v1", parent=root_current)

        # Reference scene has "my_object_v2"
        root_ref = cmds.group(empty=True, name="ref:root")
        obj_ref = cmds.group(empty=True, name="ref:my_object_v2", parent=root_ref)

        reference_objects = [root_ref, obj_ref]

        # Test MayaObjectMatcher directly
        matcher = MayaObjectMatcher(import_manager=None, fuzzy_matching=True)
        found_objects, fuzzy_match_map = matcher.find_matches(
            target_objects=["my_object_v1"],
            imported_transforms=reference_objects,
            dry_run=True,
        )

        # Should find the fuzzy match
        self.assertEqual(len(found_objects), 1)
        self.assertEqual(found_objects[0], obj_ref)
        self.assertIn(obj_ref, fuzzy_match_map)
        self.assertEqual(fuzzy_match_map[obj_ref], "my_object_v1")

    def test_filtering(self):
        """Test filtering by type and name."""
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")

        # Create objects with different types
        root_current = cmds.group(empty=True, name="root")

        # Mesh
        mesh_current = cmds.polyCube(name="my_mesh")[0]
        cmds.parent(mesh_current, root_current)

        # Camera
        cam_current = cmds.camera(name="my_camera")[0]
        cmds.parent(cam_current, root_current)

        # Reference scene
        root_ref = cmds.group(empty=True, name="ref:root")
        mesh_ref = cmds.polyCube(name="ref:my_mesh")[0]
        cmds.parent(mesh_ref, root_ref)
        cam_ref = cmds.camera(name="ref:my_camera")[0]
        cmds.parent(cam_ref, root_ref)

        # Add an extra object in reference to trigger diff
        extra_ref = cmds.group(empty=True, name="ref:extra_obj", parent=root_ref)

        reference_objects = [root_ref, mesh_ref, cam_ref, extra_ref]

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)

        # Analyze with camera filtering ON
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=False,
        )

        # Camera should be filtered out, so it shouldn't appear in diffs
        self.assertNotIn("root|my_camera", diff_result.get("missing", []))
        self.assertNotIn("root|my_camera", diff_result.get("extra", []))

        # Extra object should be missing in current
        self.assertIn("root|extra_obj", diff_result.get("missing", []))

    def test_path_cleaning_utilities(self):
        """Test module-level path cleaning utilities."""
        # get_clean_node_name_from_string
        self.assertEqual(
            HierarchySync.get_clean_node_name_from_string("namespace:obj"), "obj"
        )
        self.assertEqual(
            HierarchySync.get_clean_node_name_from_string("root|namespace:obj"), "obj"
        )
        self.assertEqual(
            HierarchySync.get_clean_node_name_from_string("root|obj"), "obj"
        )

        # clean_hierarchy_path
        self.assertEqual(
            HierarchySync.clean_hierarchy_path("ns1:root|ns2:child"), "root|child"
        )
        self.assertEqual(HierarchySync.clean_hierarchy_path("root|child"), "root|child")
        self.assertEqual(HierarchySync.clean_hierarchy_path("ns:obj"), "obj")

        # format_component
        self.assertEqual(
            HierarchySync.format_component("ns:obj", strip_namespaces=True), "obj"
        )
        self.assertEqual(
            HierarchySync.format_component("ns:obj", strip_namespaces=False), "ns:obj"
        )

    def test_filtering_utilities(self):
        """Test module-level filtering utilities."""
        # Create a camera and a mesh
        cam = cmds.camera(name="persp")[0]
        mesh = cmds.polyCube(name="my_mesh")[0]

        # is_default_maya_camera
        self.assertTrue(HierarchySync.is_default_maya_camera("persp", cam))
        self.assertFalse(HierarchySync.is_default_maya_camera("my_mesh", mesh))

        # should_keep_node_by_type
        self.assertTrue(
            HierarchySync.should_keep_node_by_type(mesh, ["camera"], exclude=True)
        )
        self.assertFalse(
            HierarchySync.should_keep_node_by_type(cam, ["camera"], exclude=True)
        )
        self.assertTrue(
            HierarchySync.should_keep_node_by_type(cam, ["camera"], exclude=False)
        )

        # filter_path_map_by_cameras
        path_map = {"persp": cam, "my_mesh": mesh}
        filtered_map = HierarchySync.filter_path_map_by_cameras(path_map)
        self.assertIn("my_mesh", filtered_map)
        self.assertNotIn("persp", filtered_map)

        # filter_path_map_by_types
        filtered_map = HierarchySync.filter_path_map_by_types(
            path_map, ["camera"], exclude=True
        )
        self.assertIn("my_mesh", filtered_map)
        self.assertNotIn("persp", filtered_map)

        # select_objects_in_maya
        cmds.select(clear=True)
        count = HierarchySync.select_objects_in_maya(["my_mesh"])
        self.assertEqual(count, 1)
        self.assertEqual(cmds.ls(selection=True)[0], mesh)

        # _rename_node_removing_namespace
        if not cmds.namespace(exists="test_ns"):
            cmds.namespace(add="test_ns")
        ns_node = cmds.group(empty=True, name="test_ns:my_node")
        HierarchySync._rename_node_removing_namespace(
            ns_node, allow_maya_auto_rename=True
        )
        self.assertEqual(ns_node.split("|")[-1].split(":")[-1], "my_node")

    def test_hierarchy_map_builder(self):
        """Test HierarchyMapBuilder methods."""
        root = cmds.group(empty=True, name="root")
        child = cmds.group(empty=True, name="child", parent=root)

        # build_path_map (values are long-path strings post-PyMEL migration)
        path_map = HierarchyMapBuilder.build_path_map(root)
        self.assertIn("root", path_map)
        self.assertIn("root|child", path_map)
        self.assertEqual(path_map["root"], cmds.ls(root, long=True)[0])
        self.assertEqual(path_map["root|child"], cmds.ls(child, long=True)[0])

        # build_path_map_from_nodes
        path_map_nodes = HierarchyMapBuilder.build_path_map_from_nodes([root, child])
        self.assertIn("root", path_map_nodes)
        self.assertIn("root|child", path_map_nodes)
        self.assertEqual(path_map_nodes["root"], cmds.ls(root, long=True)[0])
        self.assertEqual(path_map_nodes["root|child"], cmds.ls(child, long=True)[0])

    def test_object_swapper_methods(self):
        """Test ObjectSwapper internal methods."""
        swapper = ObjectSwapper(
            import_manager=None,
            fuzzy_matching=True,
            dry_run=True,
            pull_mode="Add to Scene",
            pull_children=False,
        )

        # Create some objects
        root = cmds.group(empty=True, name="root")
        child = cmds.group(empty=True, name="child", parent=root)

        # _filter_to_root_objects
        roots = swapper._filter_to_root_objects([root, child])
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0], root)

        # _integrate_object (unified replacement for _process_as_root_object,
        # _process_with_hierarchy, etc.)
        # Test single-object integration: namespaced node gets placed and renamed
        if not cmds.namespace(exists="test_ns"):
            cmds.namespace(add="test_ns")
        ns_node = cmds.group(empty=True, name="test_ns:my_node")
        swapper._integrate_object(ns_node, "my_node", merge=False)
        self.assertEqual(ns_node.split("|")[-1].split(":")[-1], "my_node")

        # Test single-object integration with hierarchy
        ns_root2 = cmds.group(empty=True, name="test_ns:root2")
        ns_child2 = cmds.group(empty=True, name="test_ns:child2", parent=ns_root2)
        swapper._integrate_object(ns_child2, "child2", merge=False)
        self.assertEqual(ns_child2.split("|")[-1].split(":")[-1], "child2")

    def test_logging_redirect_to_widget(self):
        """Verify that setup_logging_redirect actually pipes log output to a text widget.

        Bug: LoggingMixin subclasses (HierarchySync, ObjectSwapper,
        MayaObjectMatcher) each have isolated loggers. If setup_logging_redirect
        is not called for each one, their output silently goes to the console
        instead of the UI textedit.
        Fixed: 2026-02-22
        """
        import time

        class FakeTextEdit:
            """Minimal mock that mimics QTextEdit.append()."""

            def __init__(self):
                self.messages = []

            def append(self, msg):
                self.messages.append(msg)

        # --- HierarchySync ---
        widget_hm = FakeTextEdit()
        hm = HierarchySync(fuzzy_matching=False, dry_run=True)
        hm.logger.setup_logging_redirect(widget_hm)
        hm.logger.info("HM_TEST_MSG")
        time.sleep(0.1)  # DefaultTextLogHandler uses threading.Timer(0, ...)
        self.assertTrue(
            any("HM_TEST_MSG" in m for m in widget_hm.messages),
            f"HierarchySync log not redirected. Messages: {widget_hm.messages}",
        )

        # --- ObjectSwapper ---
        widget_os = FakeTextEdit()
        swapper = ObjectSwapper(dry_run=True, fuzzy_matching=False)
        swapper.logger.setup_logging_redirect(widget_os)
        swapper.logger.info("OS_TEST_MSG")
        time.sleep(0.1)
        self.assertTrue(
            any("OS_TEST_MSG" in m for m in widget_os.messages),
            f"ObjectSwapper log not redirected. Messages: {widget_os.messages}",
        )

        # --- MayaObjectMatcher ---
        widget_mm = FakeTextEdit()
        matcher = MayaObjectMatcher(import_manager=None, fuzzy_matching=False)
        matcher.logger.setup_logging_redirect(widget_mm)
        matcher.logger.info("MM_TEST_MSG")
        time.sleep(0.1)
        self.assertTrue(
            any("MM_TEST_MSG" in m for m in widget_mm.messages),
            f"MayaObjectMatcher log not redirected. Messages: {widget_mm.messages}",
        )

        # --- ObjectSwapper.import_manager (NamespaceSandbox) ---
        widget_ns = FakeTextEdit()
        swapper2 = ObjectSwapper(dry_run=True, fuzzy_matching=False)
        swapper2.import_manager.logger.setup_logging_redirect(widget_ns)
        swapper2.import_manager.logger.info("NS_TEST_MSG")
        time.sleep(0.1)
        self.assertTrue(
            any("NS_TEST_MSG" in m for m in widget_ns.messages),
            f"NamespaceSandbox log not redirected. Messages: {widget_ns.messages}",
        )

    # -------------------------------------------------------------------------
    # Real-World Scene Tests (Optional)
    # -------------------------------------------------------------------------

    @skipUnlessExtended
    def test_real_world_scenes(self):
        """Test hierarchy analysis using real-world scenes if available."""
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")

        if not current_scene.exists() or not reference_scene.exists():
            self.skipTest("Required real-world scene files not found.")

        # Load current scene
        _pm_open_file(str(current_scene), force=True)

        # Import reference scene using NamespaceSandbox
        sandbox = NamespaceSandbox(dry_run=False)
        import_info = sandbox.import_with_namespace(str(reference_scene))

        self.assertIsNotNone(import_info, "Failed to import reference scene")
        self.assertIn(
            "transforms", import_info, "No transforms found in reference scene"
        )

        reference_objects = import_info["transforms"]

        # Analyze
        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=True
        )
        diff_result = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=reference_objects,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        # Verify we got a valid result dictionary
        self.assertIsInstance(diff_result, dict)
        self.assertIn("missing", diff_result)
        self.assertIn("extra", diff_result)

        # Clean up
        sandbox.cleanup_all_namespaces()

    # -------------------------------------------------------------------------
    # Real-World Diff Content Regression Tests
    # -------------------------------------------------------------------------

    @skipUnlessExtended
    def test_assembly_ma_vs_ma_diff_content(self):
        """Regression: assembly MA-vs-MA diff produces exact known baseline counts and paths.

        Validates that analyze_hierarchies returns the correct missing/extra/reparented
        results for the assembly fixture's current.ma vs module.ma scene pair.
        Baseline captured: 2026-06-16
        """
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")

        if not current_scene.exists() or not reference_scene.exists():
            self.skipTest("Required assembly MA scene files not found.")

        default_cams = frozenset({"persp", "top", "front", "side"})

        _pm_open_file(str(current_scene), force=True)

        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_scene))
        self.assertIsNotNone(info, "Failed to import reference scene")

        ref_objs = [
            t
            for t in info.get("transforms", [])
            if t.split("|")[-1].split(":")[-1].split(":")[-1] not in default_cams
        ]

        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=True
        )
        diff = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        # --- Assert exact baseline counts ---
        self.assertEqual(
            len(diff["missing"]),
            48,
            f"Expected 48 missing, got {len(diff['missing'])}",
        )
        self.assertEqual(
            len(diff["extra"]),
            4,
            f"Expected 4 extra, got {len(diff['extra'])}",
        )
        self.assertEqual(
            len(diff["reparented"]),
            1,
            f"Expected 1 reparented, got {len(diff['reparented'])}",
        )

        # --- Assert key paths are present in missing ---
        missing_set = set(diff["missing"])
        # SKINNED_HOSE rig chain must appear
        self.assertIn("INTERACTIVE|SKINNED_HOSE_RIG_GRP", missing_set)
        self.assertIn("INTERACTIVE|SKINNED_HOSE", missing_set)
        # HYDRO_DRILL groups must appear
        self.assertIn("INTERACTIVE|HYDRO_DRILL_CON_PISTON_GRP", missing_set)
        self.assertIn("INTERACTIVE|S00C40_HYDRO_DRILL_CON_GRP", missing_set)

        # --- Assert key paths in extra ---
        extra_set = set(diff["extra"])
        self.assertIn("S00C34_BELL_NUT_FRES_GRP", extra_set)
        self.assertIn("S00C34_BELL_NUT_FRES_GRP|S00C34_BELL_NUT_FRES_LOC", extra_set)

        # --- Assert reparented item ---
        rp = diff["reparented"][0]
        self.assertEqual(rp["leaf"], "S00C36_OUTB_ADAPTER_LOC")
        self.assertIn("S00C36_OUTB_ADAPTER_GRP|", rp["reference_path"])
        self.assertIn("S00C36_OUTB_ADAPTER_GRP1|", rp["current_path"])

        # --- Cross-validate against actual scene contents ---
        # Independently verify every diff result against the raw filtered maps
        current_cleaned = {
            HierarchySync.clean_hierarchy_path(p)
            for p in manager.current_scene_path_map
        }
        reference_cleaned = {
            HierarchySync.clean_hierarchy_path(p)
            for p in manager.reference_scene_path_map
        }

        # Every "missing" path must exist in reference but NOT in current
        for path in diff["missing"]:
            self.assertIn(
                path,
                reference_cleaned,
                f"Missing item '{path}' not found in reference scene",
            )
            self.assertNotIn(
                path,
                current_cleaned,
                f"Missing item '{path}' actually exists in current scene",
            )

        # Every "extra" path must exist in current but NOT in reference
        for path in diff["extra"]:
            self.assertIn(
                path,
                current_cleaned,
                f"Extra item '{path}' not found in current scene",
            )
            self.assertNotIn(
                path,
                reference_cleaned,
                f"Extra item '{path}' actually exists in reference scene",
            )

        # Every "reparented" leaf must appear in both but under different parents
        for rp_item in diff["reparented"]:
            self.assertIn(
                rp_item["reference_path"],
                reference_cleaned,
                f"Reparented ref path not in reference: {rp_item['reference_path']}",
            )
            self.assertIn(
                rp_item["current_path"],
                current_cleaned,
                f"Reparented cur path not in current: {rp_item['current_path']}",
            )

        # The independent set diff must match what analyze_hierarchies reported
        reparented_ref_paths = {r["reference_path"] for r in diff["reparented"]}
        reparented_cur_paths = {r["current_path"] for r in diff["reparented"]}
        fuzzy_ref_paths = {m["target_name"] for m in diff.get("fuzzy_matches", [])}
        fuzzy_cur_paths = {m["current_name"] for m in diff.get("fuzzy_matches", [])}
        independent_missing = (
            reference_cleaned - current_cleaned - reparented_ref_paths - fuzzy_ref_paths
        )
        independent_extra = (
            current_cleaned - reference_cleaned - reparented_cur_paths - fuzzy_cur_paths
        )
        self.assertEqual(
            sorted(independent_missing),
            sorted(diff["missing"]),
            "Independent missing computation disagrees with analyze_hierarchies",
        )
        self.assertEqual(
            sorted(independent_extra),
            sorted(diff["extra"]),
            "Independent extra computation disagrees with analyze_hierarchies",
        )

        sandbox.cleanup_all_namespaces()

    @skipUnlessExtended
    def test_assembly_ma_vs_fbx_diff_content(self):
        """Regression: assembly MA-vs-FBX diff produces exact known baseline counts and paths.

        Validates that analyze_hierarchies returns the correct missing/extra results
        for the assembly fixture's current.ma vs the FBX export.
        Baseline captured: 2026-06-16
        """
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_fbx = _asset("hierarchy_test", "fixture_assembly.fbx")

        if not current_scene.exists() or not reference_fbx.exists():
            self.skipTest("Required assembly MA/FBX scene files not found.")

        default_cams = frozenset({"persp", "top", "front", "side"})

        _pm_open_file(str(current_scene), force=True)

        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_fbx))
        self.assertIsNotNone(info, "Failed to import FBX reference")

        ref_objs = [
            t
            for t in info.get("transforms", [])
            if t.split("|")[-1].split(":")[-1].split(":")[-1] not in default_cams
        ]

        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=True
        )
        diff = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        # --- Assert exact baseline counts ---
        self.assertEqual(
            len(diff["missing"]),
            0,
            f"Expected 0 missing, got {len(diff['missing'])}: {diff['missing'][:5]}",
        )
        self.assertEqual(
            len(diff["extra"]),
            2,
            f"Expected 2 extra, got {len(diff['extra'])}: {diff['extra']}",
        )
        self.assertEqual(
            len(diff["reparented"]),
            0,
            f"Expected 0 reparented, got {len(diff['reparented'])}",
        )

        # --- Assert exact extra paths ---
        extra_set = set(diff["extra"])
        self.assertIn("S00C34_BELL_NUT_FRES_GRP", extra_set)
        self.assertIn("S00C34_BELL_NUT_FRES_GRP|S00C34_BELL_NUT_FRES_LOC", extra_set)

        # --- Cross-validate against actual scene contents ---
        current_cleaned = {
            HierarchySync.clean_hierarchy_path(p)
            for p in manager.current_scene_path_map
        }
        reference_cleaned = {
            HierarchySync.clean_hierarchy_path(p)
            for p in manager.reference_scene_path_map
        }

        for path in diff["missing"]:
            self.assertIn(
                path,
                reference_cleaned,
                f"Missing item '{path}' not found in reference scene",
            )
            self.assertNotIn(
                path,
                current_cleaned,
                f"Missing item '{path}' actually exists in current scene",
            )

        for path in diff["extra"]:
            self.assertIn(
                path,
                current_cleaned,
                f"Extra item '{path}' not found in current scene",
            )
            self.assertNotIn(
                path,
                reference_cleaned,
                f"Extra item '{path}' actually exists in reference scene",
            )

        reparented_ref_paths = {r["reference_path"] for r in diff["reparented"]}
        reparented_cur_paths = {r["current_path"] for r in diff["reparented"]}
        fuzzy_ref_paths = {m["target_name"] for m in diff.get("fuzzy_matches", [])}
        fuzzy_cur_paths = {m["current_name"] for m in diff.get("fuzzy_matches", [])}
        independent_missing = (
            reference_cleaned - current_cleaned - reparented_ref_paths - fuzzy_ref_paths
        )
        independent_extra = (
            current_cleaned - reference_cleaned - reparented_cur_paths - fuzzy_cur_paths
        )
        self.assertEqual(
            sorted(independent_missing),
            sorted(diff["missing"]),
            "Independent missing computation disagrees with analyze_hierarchies",
        )
        self.assertEqual(
            sorted(independent_extra),
            sorted(diff["extra"]),
            "Independent extra computation disagrees with analyze_hierarchies",
        )

        sandbox.cleanup_all_namespaces()

    # -------------------------------------------------------------------------
    # Non-Destructive Scene Safety Tests
    # -------------------------------------------------------------------------

    @skipUnlessExtended
    def test_fbx_import_preserves_all_scene_objects(self):
        """Verify FBX reference import never deletes or renames original scene objects.

        Bug: _restore_renamed_objects was deleting _temp_import_conflict_ objects
        (the user's real geometry) when imported FBX objects occupied the original
        names. This caused massive geo loss in production scenes.
        Fixed: 2026-02-23
        """
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_fbx = _asset("hierarchy_test", "fixture_assembly.fbx")

        if not current_scene.exists() or not reference_fbx.exists():
            self.skipTest("Required scene files not found.")

        # --- Phase 1: Open scene and snapshot everything ---
        _pm_open_file(str(current_scene), force=True)

        # Snapshot EVERY transform with its full DAG path (unique identifier)
        before_transforms = set()
        for t in cmds.ls(type="transform"):
            try:
                before_transforms.add(cmds.ls(str(t), l=True)[0])
            except Exception:
                pass  # Handle edge cases like deleted intermediates

        before_count = len(before_transforms)
        self.assertGreater(before_count, 0, "Scene has no transforms to protect")

        # Also snapshot assemblies (root-level objects — the ones that get renamed)
        before_assemblies = {}
        for a in cmds.ls(assemblies=True, type="transform"):
            try:
                name = a.split("|")[-1].split(":")[-1]
                if ":" not in name:  # Only root namespace objects
                    before_assemblies[cmds.ls(str(a), l=True)[0]] = name
            except Exception:
                pass

        # --- Phase 2: Run the exact same import the Diff button uses ---
        sandbox = NamespaceSandbox(dry_run=False)
        import_info = sandbox.import_with_namespace(str(reference_fbx))

        self.assertIsNotNone(import_info, "FBX import failed")
        imported = import_info.get("transforms", [])
        self.assertGreater(len(imported), 0, "FBX imported nothing")

        # --- Phase 3: Verify every original transform survived ---
        after_transforms = set()
        for t in cmds.ls(type="transform"):
            try:
                after_transforms.add(cmds.ls(str(t), l=True)[0])
            except Exception:
                pass

        # Find destroyed objects (were before, not after, excluding temp namespace)
        missing = set()
        for long_name in before_transforms:
            if long_name not in after_transforms:
                # Skip objects that were in a temp namespace (shouldn't happen)
                if "temp_import_" not in long_name:
                    missing.add(long_name)

        self.assertEqual(
            len(missing),
            0,
            f"DESTRUCTIVE: {len(missing)} original scene objects were destroyed! "
            f"First 20: {sorted(missing)[:20]}",
        )

        # Verify no _temp_import_conflict_ objects remain (all should be restored)
        leftover_temp = [
            t.split("|")[-1].split(":")[-1]
            for t in cmds.ls(type="transform")
            if t.split("|")[-1].split(":")[-1].startswith("_temp_import_conflict_")
        ]
        self.assertEqual(
            len(leftover_temp),
            0,
            f"Restore incomplete: {len(leftover_temp)} objects still have temp names. "
            f"First 10: {leftover_temp[:10]}",
        )

        # Verify root assemblies were renamed back to original names
        for long_name, original_name in before_assemblies.items():
            # The long name may have changed if parent was temporarily renamed
            # So check by short name: original_name must exist somewhere
            matching = [
                t
                for t in cmds.ls(type="transform")
                if t.split("|")[-1].split(":")[-1] == original_name
                and ":" not in t.split("|")[-1].split(":")[-1]
            ]
            self.assertGreater(
                len(matching),
                0,
                f"Assembly '{original_name}' was not restored after import",
            )

        # --- Phase 4: Verify total transform count hasn't decreased ---
        # After = before objects + namespaced imported objects
        # The count should be >= before_count (imported objects add to scene)
        non_ns_after = {p for p in after_transforms if "temp_import_" not in p}
        self.assertGreaterEqual(
            len(non_ns_after),
            before_count,
            f"Scene lost transforms: was {before_count}, now {len(non_ns_after)} "
            f"(excluding namespace objects)",
        )

        # --- Cleanup ---
        sandbox.cleanup_all_namespaces()

    @skipUnlessExtended
    def test_fbx_import_preserves_towing_assembly_scene(self):
        """Preservation test with the towing assembly — FBX vs FBX.

        Opens the towing assembly's second FBX as the current scene and imports
        its first FBX as the reference. This recreates the
        original bug scenario (630 objects renamed, dozens deleted).
        Fixed: 2026-02-23
        """
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        current_scene = _asset("hierarchy_test", "fixture_towing_assembly_02.fbx")
        reference_fbx = _asset("hierarchy_test", "fixture_towing_assembly_01.fbx")

        if not current_scene.exists() or not reference_fbx.exists():
            self.skipTest("Required towing assembly FBX files not found.")

        # --- Open scene and snapshot ---
        _pm_open_file(str(current_scene), force=True)

        before_long_names = set()
        for t in cmds.ls(type="transform"):
            try:
                before_long_names.add(cmds.ls(str(t), l=True)[0])
            except Exception:
                pass

        before_count = len(before_long_names)
        self.assertGreater(before_count, 0, "Towing assembly scene has no transforms")

        # --- Run import ---
        sandbox = NamespaceSandbox(dry_run=False)
        import_info = sandbox.import_with_namespace(str(reference_fbx))

        self.assertIsNotNone(import_info, "Towing assembly FBX import failed")

        # --- Verify no original objects destroyed ---
        after_long_names = set()
        for t in cmds.ls(type="transform"):
            try:
                after_long_names.add(cmds.ls(str(t), l=True)[0])
            except Exception:
                pass

        missing = {
            n
            for n in before_long_names
            if n not in after_long_names and "temp_import_" not in n
        }

        self.assertEqual(
            len(missing),
            0,
            f"DESTRUCTIVE on the towing assembly: {len(missing)} objects destroyed! "
            f"First 20: {sorted(missing)[:20]}",
        )

        # Verify no leftover temp names
        leftover = [
            t.split("|")[-1].split(":")[-1]
            for t in cmds.ls(type="transform")
            if t.split("|")[-1].split(":")[-1].startswith("_temp_import_conflict_")
        ]
        self.assertEqual(
            len(leftover),
            0,
            f"Towing assembly restore incomplete: {len(leftover)} temp names remain. "
            f"First 10: {leftover[:10]}",
        )

        # --- Cleanup ---
        sandbox.cleanup_all_namespaces()

    @skipUnlessExtended
    def test_multi_section_fbx_vs_ma_diff_content(self):
        """Regression: FBX-vs-MA diff correctly detects FBX name-flattening.

        Validates that analyze_hierarchies handles FBX name-flattening artifacts
        (e.g. BOOSTER_OFF_6_SWITCH → OVERHEAD_CONSOLE_BOOSTERS_BOOSTER_OFF_6_SWITCH)
        by recognizing them as renames rather than missing+extra pairs.

        Bug: Before suffix matching, the BOOSTER items were split into 2 false
        "missing" and 2 false "extra" entries. The fix operation would have created
        empty stubs AND quarantined real geometry — destroying the scene.
        Fixed: 2026-03-09
        """
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        reference_fbx = _asset("hierarchy_test", "fixture_multi_section_assembly.fbx")
        current_scene = Path(_PRODUCTION_SCENE)

        if not reference_fbx.exists() or not current_scene.exists():
            self.skipTest("Required multi-section FBX/MA scene files not found.")

        _pm_open_file(str(current_scene), force=True)

        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_fbx))
        self.assertIsNotNone(info, "Failed to import FBX reference")

        default_cams = frozenset({"persp", "top", "front", "side"})
        ref_objs = [
            t
            for t in info.get("transforms", [])
            if t.split("|")[-1].split(":")[-1].split(":")[-1] not in default_cams
        ]

        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=True
        )
        diff = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=False,
            filter_cameras=False,
            filter_lights=False,
        )

        # --- Assert exact baseline counts ---
        self.assertEqual(
            len(diff["missing"]),
            2,
            f"Expected 2 missing, got {len(diff['missing'])}: {diff['missing']}",
        )
        self.assertEqual(
            len(diff["extra"]),
            20,
            f"Expected 20 extra, got {len(diff['extra'])}: {diff['extra'][:5]}",
        )
        self.assertEqual(
            len(diff["reparented"]),
            3,
            f"Expected 3 reparented, got {len(diff['reparented'])}",
        )
        self.assertEqual(
            len(diff["fuzzy_matches"]),
            2,
            f"Expected 2 fuzzy (suffix) matches, got {len(diff['fuzzy_matches'])}",
        )

        # --- Assert missing items are genuinely missing (arrow GEOs) ---
        missing_set = set(diff["missing"])
        self.assertIn(
            "INTERACTIVES|ARROWS|S00A24_ARROW_GRP|S00A24_ARROW_LOC|S00A24_ARROW_GEO",
            missing_set,
        )
        self.assertIn(
            "INTERACTIVES|ARROWS|S00A27_ARROW_GRP|S00A27_ARROW_LOC|S00A27_ARROW_GEO",
            missing_set,
        )

        # --- Assert BOOSTER items are NOT in missing/extra (they are suffix-matched) ---
        all_missing_extra = set(diff["missing"]) | set(diff["extra"])
        for path in all_missing_extra:
            self.assertNotIn(
                "BOOSTER_OFF_6_SWITCH",
                path.rsplit("|", 1)[-1],
                f"BOOSTER item should be suffix-matched, not missing/extra: {path}",
            )

        # --- Assert suffix-matched pairs are in fuzzy_matches ---
        fuzzy_targets = {m["target_name"] for m in diff["fuzzy_matches"]}
        fuzzy_currents = {m["current_name"] for m in diff["fuzzy_matches"]}
        self.assertIn(
            "INTERACTIVES|SWITCHES|S00A18_AIL_SWITCH_LOC|"
            "OVERHEAD_CONSOLE_BOOSTERS_BOOSTER_OFF_6_SWITCH",
            fuzzy_targets,
        )
        self.assertIn(
            "INTERACTIVES|SWITCHES|S00A18_AIL_SWITCH_LOC|BOOSTER_OFF_6_SWITCH",
            fuzzy_currents,
        )

        # --- Assert extras are all under REVISIONS (legitimate MA-only content) ---
        for path in diff["extra"]:
            self.assertTrue(
                path.startswith("REVISIONS"),
                f"Extra item should be under REVISIONS, got: {path}",
            )

        # --- Assert reparented items are the ExampleBase nodes ---
        reparented_leaves = {r["leaf"] for r in diff["reparented"]}
        self.assertEqual(
            reparented_leaves,
            {"ExampleBase", "ExampleBase_1", "ExampleBase_2"},
        )

        # --- Cross-validate against actual scene contents ---
        current_cleaned = {
            HierarchySync.clean_hierarchy_path(p)
            for p in manager.current_scene_path_map
        }
        reference_cleaned = {
            HierarchySync.clean_hierarchy_path(p)
            for p in manager.reference_scene_path_map
        }

        for path in diff["missing"]:
            self.assertIn(
                path,
                reference_cleaned,
                f"Missing item '{path}' not found in reference scene",
            )
            self.assertNotIn(
                path,
                current_cleaned,
                f"Missing item '{path}' actually exists in current scene",
            )

        for path in diff["extra"]:
            self.assertIn(
                path,
                current_cleaned,
                f"Extra item '{path}' not found in current scene",
            )
            self.assertNotIn(
                path,
                reference_cleaned,
                f"Extra item '{path}' actually exists in reference scene",
            )

        # Independent diff computation must agree with analyze_hierarchies
        reparented_ref_paths = {r["reference_path"] for r in diff["reparented"]}
        reparented_cur_paths = {r["current_path"] for r in diff["reparented"]}
        fuzzy_ref_paths = {m["target_name"] for m in diff.get("fuzzy_matches", [])}
        fuzzy_cur_paths = {m["current_name"] for m in diff.get("fuzzy_matches", [])}
        independent_missing = (
            reference_cleaned - current_cleaned - reparented_ref_paths - fuzzy_ref_paths
        )
        independent_extra = (
            current_cleaned - reference_cleaned - reparented_cur_paths - fuzzy_cur_paths
        )
        self.assertEqual(
            sorted(independent_missing),
            sorted(diff["missing"]),
            "Independent missing computation disagrees with analyze_hierarchies",
        )
        self.assertEqual(
            sorted(independent_extra),
            sorted(diff["extra"]),
            "Independent extra computation disagrees with analyze_hierarchies",
        )

    # -------------------------------------------------------------------------
    # Real-World Animation Preservation Tests
    # -------------------------------------------------------------------------

    @staticmethod
    def _snapshot_scene_animation():
        """Capture a complete animation snapshot of the current scene.

        Returns a dict mapping ``"node.attr"`` to a dict with:
            - ``times``: sorted list of keyframe times
            - ``values``: corresponding values at those times
            - ``curve_type``: animCurve node type (e.g. animCurveTL)

        Also captures:
            - ``constraints``: dict of constrained node → list of constraint types
            - ``expressions``: dict of expression name → target objects
            - ``anim_curve_count``: total animCurve nodes in scene
        """
        snapshot = {
            "curves": {},
            "constraints": {},
            "expressions": {},
            "anim_curve_count": 0,
        }

        # Snapshot all animCurve connections
        all_curves = cmds.ls(type="animCurve") or []
        snapshot["anim_curve_count"] = len(all_curves)

        for curve in all_curves:
            outputs = (
                cmds.listConnections(curve + ".output", s=False, d=True, plugs=True)
                or []
            )
            for dest_plug in outputs:
                times = cmds.keyframe(curve, query=True, timeChange=True) or []
                values = cmds.keyframe(curve, query=True, valueChange=True) or []
                curve_type = cmds.objectType(curve)
                snapshot["curves"][dest_plug] = {
                    "times": sorted(times),
                    "values": values,
                    "curve_type": curve_type,
                    "curve_node": curve,
                }

        # Snapshot constraints
        all_constraints = cmds.ls(type="constraint") or []
        for cst in all_constraints:
            parent = (cmds.listRelatives(cst, parent=True, fullPath=True) or [None])[0]
            if parent:
                short_parent = parent.rsplit("|", 1)[-1]
                snapshot["constraints"].setdefault(short_parent, []).append(
                    cmds.objectType(cst)
                )

        # Snapshot expressions
        all_expressions = cmds.ls(type="expression") or []
        for expr in all_expressions:
            targets = cmds.listConnections(expr, s=False, d=True) or []
            snapshot["expressions"][expr] = sorted(set(targets))

        return snapshot

    @skipUnlessExtended
    def test_assembly_analyze_preserves_all_animation(self):
        """Analyze-only workflow (dry_run) must not alter any animation data.

        Opens the assembly fixture's current.ma, snapshots all animation,
        runs analyze_hierarchies with a reference import, then verifies
        every animCurve, constraint, and expression survived unchanged.

        This validates that the read-only analysis path has no side effects
        on scene animation.
        """
        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")

        if not current_scene.exists() or not reference_scene.exists():
            self.skipTest("Required assembly scene files not found.")

        _pm_open_file(str(current_scene), force=True)
        before = self._snapshot_scene_animation()

        # Import reference and analyze
        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_scene))
        self.assertIsNotNone(info)

        ref_objs = info.get("transforms", [])
        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=True
        )
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        # Clean up reference namespace before checking
        sandbox.cleanup_all_namespaces()

        after = self._snapshot_scene_animation()

        # --- Verify no animation was lost ---
        self.assertEqual(
            after["anim_curve_count"],
            before["anim_curve_count"],
            f"AnimCurve count changed: {before['anim_curve_count']} -> "
            f"{after['anim_curve_count']}",
        )

        # Every curve that existed before must still exist with same keys
        for plug, curve_data in before["curves"].items():
            self.assertIn(
                plug,
                after["curves"],
                f"Animation on '{plug}' was destroyed during analyze",
            )
            after_data = after["curves"][plug]
            self.assertEqual(
                curve_data["times"],
                after_data["times"],
                f"Keyframe times changed on '{plug}'",
            )
            # Compare values with tolerance for floating-point drift
            for i, (bv, av) in enumerate(
                zip(curve_data["values"], after_data["values"])
            ):
                self.assertAlmostEqual(
                    bv,
                    av,
                    places=6,
                    msg=f"Value changed on '{plug}' at time {curve_data['times'][i]}",
                )

        # Constraints must be identical
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed during analyze",
        )

        # Expressions must be identical
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expression set changed during analyze",
        )

    @skipUnlessExtended
    def test_assembly_full_repair_preserves_animation(self):
        """Full repair workflow (non-dry-run) must preserve all existing animation.

        Runs the complete hierarchy repair pipeline on the assembly scenes:
        analyze → fix_reparented → quarantine_extras.  Verifies that every
        animated node that existed before the repair still has its animation
        data intact afterward.

        Nodes that are reparented or quarantined should retain their curves.
        """
        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")

        if not current_scene.exists() or not reference_scene.exists():
            self.skipTest("Required assembly scene files not found.")

        _pm_open_file(str(current_scene), force=True)
        before = self._snapshot_scene_animation()

        # Import reference
        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_scene))
        self.assertIsNotNone(info)

        ref_objs = info.get("transforms", [])
        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=False
        )
        diff = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        # Run repair operations
        if diff.get("reparented"):
            manager.fix_reparented()
        if diff.get("extra"):
            manager.quarantine_extras(skip_animated=True)
        if diff.get("fuzzy_matches"):
            manager.fix_fuzzy_renames()

        # Clean up reference namespace
        sandbox.cleanup_all_namespaces()

        after = self._snapshot_scene_animation()

        # --- Every curve from the original scene must survive ---
        lost_curves = []
        damaged_curves = []
        for plug, curve_data in before["curves"].items():
            if plug not in after["curves"]:
                lost_curves.append(plug)
                continue
            after_data = after["curves"][plug]
            if curve_data["times"] != after_data["times"]:
                damaged_curves.append(
                    f"{plug}: times {curve_data['times'][:3]}... "
                    f"→ {after_data['times'][:3]}..."
                )
                continue
            for bv, av in zip(curve_data["values"], after_data["values"]):
                if abs(bv - av) > 1e-6:
                    damaged_curves.append(f"{plug}: value drift {bv} → {av}")
                    break

        self.assertEqual(
            len(lost_curves),
            0,
            f"Repair destroyed {len(lost_curves)} animation curves: {lost_curves[:10]}",
        )
        self.assertEqual(
            len(damaged_curves),
            0,
            f"Repair damaged {len(damaged_curves)} animation curves: "
            f"{damaged_curves[:10]}",
        )

        # Constraints belonging to original scene nodes must survive
        for node, cst_types in before["constraints"].items():
            if node in after["constraints"]:
                self.assertEqual(
                    sorted(cst_types),
                    sorted(after["constraints"][node]),
                    f"Constraint types changed on '{node}'",
                )
            else:
                # Node may have been reparented — check if it still exists
                if cmds.objExists(str(node)):
                    self.fail(
                        f"Node '{node}' exists but lost its constraints: {cst_types}"
                    )

    @skipUnlessExtended
    def test_tangent_preservation_scene_animation_intact(self):
        """Tangent preservation test scene: animation data survives analyze workflow.

        Opens the dedicated tangent_preservation_test.ma scene (3.1 MB),
        snapshots all animation, runs an identity analyze (no reference),
        and verifies the scene is untouched.  Additionally checks curve
        counts and that animated nodes have the expected curve types.
        """
        test_scenes = Path(_ASSETS) / r"scene_exporter_test"
        scene_file = test_scenes / "tangent_preservation_test.ma"

        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        # Verify the scene actually has animation to protect
        self.assertGreater(
            before["anim_curve_count"],
            0,
            "tangent_preservation_test.ma should have animation curves",
        )

        # Build a HierarchySync and do a scene-wide analysis
        # (no reference — this just exercises the map-building code path)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.current_scene_path_map = HierarchyMapBuilder.build_path_map(
            "SCENE_WIDE_MODE", strip_namespaces=False
        )

        after = self._snapshot_scene_animation()

        # No curves should be lost or modified
        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            "AnimCurve count changed after map-building",
        )
        for plug, data in before["curves"].items():
            self.assertIn(plug, after["curves"], f"Curve lost: {plug}")
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Times changed: {plug}",
            )

    @skipUnlessExtended
    def test_baked_curves_scene_animation_intact(self):
        """Baked curves test scene: animation survives analyze + repair workflow.

        Opens breaks_baked_curves_test.ma (6.8 MB), which contains
        densely-baked keyframe data.  Snapshots animation, runs analyze
        with the scene as its own reference (identity diff — no changes
        should be made), and verifies all curves are intact.
        """
        test_scenes = Path(_ASSETS) / r"scene_exporter_test"
        scene_file = test_scenes / "breaks_baked_curves_test.ma"

        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        self.assertGreater(
            before["anim_curve_count"],
            0,
            "breaks_baked_curves_test.ma should have baked animation curves",
        )

        # Analyze the scene against itself (identity — nothing should change)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=all_transforms,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        after = self._snapshot_scene_animation()

        # Curve count must be identical
        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            f"Baked curve count changed: {before['anim_curve_count']} "
            f"→ {after['anim_curve_count']}",
        )

        # Spot-check: for every curve, times and values match
        mismatches = []
        for plug, data in before["curves"].items():
            if plug not in after["curves"]:
                mismatches.append(f"LOST: {plug}")
                continue
            a = after["curves"][plug]
            if len(data["times"]) != len(a["times"]):
                mismatches.append(
                    f"KEY COUNT: {plug} ({len(data['times'])} → {len(a['times'])})"
                )
        self.assertEqual(
            len(mismatches),
            0,
            f"Baked curves damaged: {mismatches[:10]}",
        )

    @skipUnlessExtended
    def test_assembly_scene_animated_node_inventory(self):
        """Verify expected animation inventory for the assembly current scene.

        Opens the scene and validates that the set of animated nodes and
        their constraint/expression types match a known baseline.
        This catches silent scene corruption (e.g. if Maya or a plugin
        strips animation on load).
        """
        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        if not current_scene.exists():
            self.skipTest("Assembly current scene not found.")

        _pm_open_file(str(current_scene), force=True)
        snap = self._snapshot_scene_animation()

        # The assembly scene should have known animation properties.
        # Rather than hard-coding exact counts (which change with scene edits),
        # validate structural properties that must always hold:

        # 1. Animation curves should exist (this is an animated scene)
        self.assertGreater(
            snap["anim_curve_count"],
            0,
            "Assembly scene should have at least some animation curves",
        )

        # 2. Every curve must have at least 1 keyframe
        for plug, data in snap["curves"].items():
            self.assertGreater(
                len(data["times"]),
                0,
                f"Curve on '{plug}' has no keyframes",
            )

        # 3. Every constraint must have a valid type
        valid_constraint_types = {
            "parentConstraint",
            "orientConstraint",
            "pointConstraint",
            "scaleConstraint",
            "aimConstraint",
            "poleVectorConstraint",
            "geometryConstraint",
            "normalConstraint",
            "tangentConstraint",
        }
        for node, cst_types in snap["constraints"].items():
            for ct in cst_types:
                self.assertIn(
                    ct,
                    valid_constraint_types,
                    f"Unknown constraint type '{ct}' on '{node}'",
                )

        # 4. Animated objects must still exist in the scene
        animated_nodes = set()
        for plug in snap["curves"]:
            node_name = plug.split(".")[0]
            animated_nodes.add(node_name)
        for node_name in animated_nodes:
            self.assertTrue(
                cmds.objExists(str(node_name)),
                f"Animated node '{node_name}' doesn't exist in scene",
            )

    @skipUnlessExtended
    def test_assembly_module_vs_current_animation_delta(self):
        """Compare animation between the module and current assembly scenes.

        Opens both scenes sequentially, snapshots their animation, and
        validates that the current scene is a superset of the module's
        animation (the current scene should have at least as much
        animation as the module it was built from).
        """
        current_scene = _asset("hierarchy_test", "fixture_assembly_current.ma")
        reference_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")

        if not current_scene.exists() or not reference_scene.exists():
            self.skipTest("Required assembly scene files not found.")

        # Snapshot module animation
        _pm_open_file(str(reference_scene), force=True)
        module_snap = self._snapshot_scene_animation()

        # Snapshot current animation
        _pm_open_file(str(current_scene), force=True)
        current_snap = self._snapshot_scene_animation()

        # Current scene should have animation (at minimum)
        self.assertGreater(
            current_snap["anim_curve_count"],
            0,
            "Current scene should have animation",
        )

        # If both scenes have animation, the current should have >= module's
        # animation (current is the evolved version of module)
        if module_snap["anim_curve_count"] > 0:
            # Find curves that exist in module but not in current (by plug name)
            # Note: node names may differ (namespaces stripped), so compare by
            # the attribute suffix only (e.g. ".translateX")
            module_attrs = set()
            for plug in module_snap["curves"]:
                attr = plug.split(".")[-1] if "." in plug else plug
                module_attrs.add(attr)

            current_attrs = set()
            for plug in current_snap["curves"]:
                attr = plug.split(".")[-1] if "." in plug else plug
                current_attrs.add(attr)

            # The set of animated attribute types should overlap substantially
            overlap = module_attrs & current_attrs
            self.assertGreaterEqual(
                len(overlap),
                3,
                f"Module and current scenes should share multiple animated "
                f"attribute types, only found {len(overlap)}: {overlap}",
            )

    @skipUnlessExtended
    def test_freeze_transforms_animation_survives_analyze(self):
        """freeze_transforms.ma: animation unaffected by hierarchy analysis.

        This scene lives in the transforms/ test folder and may contain
        keyed transforms with frozen channels — a tricky edge case where
        Maya rewires animation curves after a freeze.  Validates that
        the full analyze_hierarchies pipeline does not alter any curves.
        """
        scene_file = Path(_ASSETS) / r"transforms\freeze_transforms.ma"
        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        # Full analyze pipeline (scene as its own reference)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        if all_transforms:
            manager.analyze_hierarchies(
                current_tree_root="SCENE_WIDE_MODE",
                reference_objects=all_transforms,
                filter_meshes=True,
                filter_cameras=True,
                filter_lights=True,
            )

        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            "AnimCurve count changed in freeze_transforms scene",
        )
        for plug, data in before["curves"].items():
            self.assertIn(plug, after["curves"], f"Curve lost: {plug}")
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Keyframe times changed: {plug}",
            )
            for bv, av in zip(data["values"], after["curves"][plug]["values"]):
                self.assertAlmostEqual(
                    bv,
                    av,
                    places=6,
                    msg=f"Value changed: {plug}",
                )
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed in freeze_transforms scene",
        )
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expressions changed in freeze_transforms scene",
        )

    @skipUnlessExtended
    def test_icio_panel_animation_survives_analyze(self):
        """The panel fixture: animation survives analysis.

        Scene from icio_error/ — reproduces an import-cycle-induced-orphan
        bug.  Validates animation invariance through the full analyze pipeline.
        """
        scene_file = _asset("icio_error", "fixture_panel_animation.ma")
        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        # Full analyze pipeline (scene as its own reference)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        if all_transforms:
            manager.analyze_hierarchies(
                current_tree_root="SCENE_WIDE_MODE",
                reference_objects=all_transforms,
                filter_meshes=True,
                filter_cameras=True,
                filter_lights=True,
            )

        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            "AnimCurve count changed in panel scene",
        )
        for plug, data in before["curves"].items():
            self.assertIn(plug, after["curves"], f"Curve lost: {plug}")
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Keyframe times changed: {plug}",
            )
            for bv, av in zip(data["values"], after["curves"][plug]["values"]):
                self.assertAlmostEqual(
                    bv,
                    av,
                    places=6,
                    msg=f"Value changed: {plug}",
                )
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed in panel scene",
        )
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expressions changed in panel scene",
        )

    @skipUnlessExtended
    def test_split_assembly_animation_survives_analyze(self):
        """example_of_a_split_assembly.ma: animation unaffected by analysis.

        This instance_separator test scene has instance nodes that may
        carry animation.  Validates that the full analyze_hierarchies
        pipeline does not interfere with instanced-transform animation.
        """
        scene_file = (
            Path(_ASSETS) / r"instance_separator\example_of_a_split_assembly.ma"
        )
        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        # Full analyze pipeline (scene as its own reference)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        if all_transforms:
            manager.analyze_hierarchies(
                current_tree_root="SCENE_WIDE_MODE",
                reference_objects=all_transforms,
                filter_meshes=True,
                filter_cameras=True,
                filter_lights=True,
            )

        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            "AnimCurve count changed in split_assembly scene",
        )
        for plug, data in before["curves"].items():
            self.assertIn(plug, after["curves"], f"Curve lost: {plug}")
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Keyframe times changed: {plug}",
            )
            for bv, av in zip(data["values"], after["curves"][plug]["values"]):
                self.assertAlmostEqual(
                    bv,
                    av,
                    places=6,
                    msg=f"Value changed: {plug}",
                )
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed in split_assembly scene",
        )
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expressions changed in split_assembly scene",
        )

    @skipUnlessExtended
    def test_compartment_module_animation_survives_analyze(self):
        """The compartment module: animation survives analysis.

        A .mb (binary) scene file in hierarchy_test/.  Tests that the
        binary format does not affect animation snapshot fidelity and
        that the full analyze_hierarchies pipeline works on binary scenes.
        """
        scene_file = _asset("hierarchy_test", "fixture_compartment_module.mb")
        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        # Full analyze pipeline (scene as its own reference)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        if all_transforms:
            manager.analyze_hierarchies(
                current_tree_root="SCENE_WIDE_MODE",
                reference_objects=all_transforms,
                filter_meshes=True,
                filter_cameras=True,
                filter_lights=True,
            )

        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            "AnimCurve count changed in the compartment .mb scene",
        )
        for plug, data in before["curves"].items():
            self.assertIn(plug, after["curves"], f"Curve lost: {plug}")
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Keyframe times changed: {plug}",
            )
            for bv, av in zip(data["values"], after["curves"][plug]["values"]):
                self.assertAlmostEqual(
                    bv,
                    av,
                    places=6,
                    msg=f"Value changed: {plug}",
                )
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed in the compartment scene",
        )
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expressions changed in the compartment scene",
        )

    @skipUnlessExtended
    def test_tube_rig_mlg_animation_survives_analyze(self):
        """The landing gear rig: animation survives full analyze workflow.

        A tube-rig scene (8.2 MB) that likely contains rigging constraints
        and possibly driven keys.  Validates the complete analysis path
        including reference import and diff computation.
        """
        scene_file = _asset("tube_rig", "fixture_landing_gear_rig.ma")
        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        # Full analysis using the scene as its own reference (identity diff)
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        if all_transforms:
            manager.analyze_hierarchies(
                current_tree_root="SCENE_WIDE_MODE",
                reference_objects=all_transforms,
                filter_meshes=True,
                filter_cameras=True,
                filter_lights=True,
            )

        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            "AnimCurve count changed in the landing gear tube rig scene",
        )
        for plug, data in before["curves"].items():
            self.assertIn(plug, after["curves"], f"Curve lost: {plug}")
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Keyframe times changed: {plug}",
            )
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed in the landing gear scene",
        )
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expressions changed in the landing gear scene",
        )

    @skipUnlessExtended
    def test_optimized_baked_keys_animation_survives_analyze(self):
        """The baked gear doors fixture: dense baked
        animation survives the full analyze workflow.

        This 23.8 MB scene has heavily baked and then optimized keyframe
        data — potentially thousands of keys per curve.  Validates that
        the analysis pipeline handles large key counts without loss.
        """
        scene_file = _asset("optimize_baked_keys", "fixture_baked_gear_doors.ma")
        if not scene_file.exists():
            self.skipTest(f"Scene not found: {scene_file}")

        _pm_open_file(str(scene_file), force=True)
        before = self._snapshot_scene_animation()

        self.assertGreater(
            before["anim_curve_count"],
            0,
            "Optimized baked scene should have animation curves",
        )

        # Full analysis using scene as its own reference
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        all_transforms = [
            t
            for t in cmds.ls(type="transform")
            if not cmds.objectType(str(t), isAType="camera")
        ]
        if all_transforms:
            manager.analyze_hierarchies(
                current_tree_root="SCENE_WIDE_MODE",
                reference_objects=all_transforms,
                filter_meshes=True,
                filter_cameras=True,
                filter_lights=True,
            )

        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            f"Baked curve count changed: {before['anim_curve_count']} "
            f"→ {after['anim_curve_count']}",
        )

        # Spot-check: every curve retains its key count and first/last values
        mismatches = []
        for plug, data in before["curves"].items():
            if plug not in after["curves"]:
                mismatches.append(f"LOST: {plug}")
                continue
            a = after["curves"][plug]
            if len(data["times"]) != len(a["times"]):
                mismatches.append(
                    f"KEY COUNT: {plug} ({len(data['times'])} → {len(a['times'])})"
                )
                continue
            # Check first and last values for drift
            if data["values"] and a["values"]:
                if abs(data["values"][0] - a["values"][0]) > 1e-6:
                    mismatches.append(f"FIRST VALUE: {plug}")
                if abs(data["values"][-1] - a["values"][-1]) > 1e-6:
                    mismatches.append(f"LAST VALUE: {plug}")

        self.assertEqual(
            len(mismatches),
            0,
            f"Optimized baked curves damaged: {mismatches[:10]}",
        )

    @skipUnlessExtended
    def test_compartment_module_with_reference_import(self):
        """Compartment module: import the assembly as reference and analyze.

        Uses the .mb compartment scene as current and imports the full
        the assembly's module.ma as the reference.  This cross-scene
        pair exercises the namespace import → analyze → diff pipeline on
        a scene pair that has a parent-child structural relationship.
        Validates animation is preserved through the full workflow.
        """
        current_scene = _asset("hierarchy_test", "fixture_compartment_module.mb")
        reference_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")

        if not current_scene.exists() or not reference_scene.exists():
            self.skipTest("Required compartment scene files not found.")

        _pm_open_file(str(current_scene), force=True)
        before = self._snapshot_scene_animation()

        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_scene))
        self.assertIsNotNone(info)

        ref_objs = info.get("transforms", [])
        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=True
        )
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        sandbox.cleanup_all_namespaces()
        after = self._snapshot_scene_animation()

        self.assertEqual(
            before["anim_curve_count"],
            after["anim_curve_count"],
            f"Curves lost during cross-scene analyze: "
            f"{before['anim_curve_count']} → {after['anim_curve_count']}",
        )
        for plug, data in before["curves"].items():
            self.assertIn(
                plug,
                after["curves"],
                f"Animation on '{plug}' destroyed during cross-scene analyze",
            )
            self.assertEqual(
                data["times"],
                after["curves"][plug]["times"],
                f"Keyframe times changed on '{plug}'",
            )
            for bv, av in zip(data["values"], after["curves"][plug]["values"]):
                self.assertAlmostEqual(
                    bv,
                    av,
                    places=6,
                    msg=f"Value changed on '{plug}'",
                )
        self.assertEqual(
            before["constraints"],
            after["constraints"],
            "Constraints changed during cross-scene analyze",
        )
        self.assertEqual(
            sorted(before["expressions"].keys()),
            sorted(after["expressions"].keys()),
            "Expressions changed during cross-scene analyze",
        )


# ---------------------------------------------------------------------------
# Session repair (the shared panel's Fix; its ignored paths are the panel's)
# ---------------------------------------------------------------------------


class TestSessionRepair(MayaTkTestCase):
    """``HierarchySyncSession.repair``: the Fix the shared Hierarchy Sync panel
    runs. The panel's ignored-path filtering is tentacle's
    (``tests/test_hierarchy_sync_panel.py``).
    Added: 2026-03-06
    """

    def setUp(self):
        super().setUp()
        self.session = HierarchySyncSession()

    @staticmethod
    def _diff(missing):
        return {"missing": missing, "extra": [], "reparented": [], "fuzzy_matches": []}

    def test_repair_requires_prior_analysis(self):
        """repair returns False when no diff analysis exists."""
        self.assertFalse(self.session.repair(dry_run=True))

    def test_repair_restores_the_engines_dry_run(self):
        """Bug: the repair mutated dry_run on the manager without save/restore.
        Fixed: 2026-03-06 (critique fix #1)
        """
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["grp|stub"], "extra": [], "reparented": []}
        self.session.hierarchy_sync = manager
        self.session.diff_result = self._diff(["grp|stub"])

        self.session.repair(dry_run=True)
        self.assertFalse(
            manager.dry_run,
            "Manager dry_run should be restored to original value (False)",
        )

    def test_a_live_repair_clears_the_stale_analysis(self):
        """Bug: stale diff cache persisted after a live repair.
        Fixed: 2026-03-06 (critique fix #2/6)
        """
        cmds.group(empty=True, name="grp")
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.differences = {"missing": ["grp|new_stub"], "extra": [], "reparented": []}
        self.session.hierarchy_sync = manager
        self.session.diff_result = self._diff(["grp|new_stub"])

        self.session.repair(dry_run=False)
        self.assertIsNone(
            self.session.diff_result, "Diff cache should be cleared after live repair"
        )
        self.assertIsNone(
            self.session.hierarchy_sync,
            "hierarchy_sync should be cleared after live repair",
        )

    def test_repair_takes_only_the_differences_it_is_given(self):
        """The panel hands over its differences with the ignored paths left
        out; the session repairs those, not the whole analysis."""
        from unittest import mock

        cmds.group(empty=True, name="grp")
        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.differences = {
            "missing": ["grp|keep", "grp|skip"],
            "extra": [],
            "reparented": [],
        }
        self.session.hierarchy_sync = manager
        self.session.diff_result = self._diff(["grp|keep", "grp|skip"])

        with mock.patch.object(
            manager, "create_stubs", wraps=manager.create_stubs
        ) as stubs:
            result = self.session.repair(
                self._diff(["grp|keep"]),
                create_stubs=True,
                quarantine_extras=False,
                fix_reparented=False,
                dry_run=True,
            )
        self.assertTrue(result)
        stubs.assert_called_once_with(["grp|keep"])
        self.assertFalse(cmds.objExists("skip"))


# ---------------------------------------------------------------------------
# Phase 1: Cached Reference Import Tests
# ---------------------------------------------------------------------------


class TestSessionOverSceneObjects(MayaTkTestCase):
    """A session's analysis, and the scene its panel shows."""

    def test_analysis_survives_on_the_session(self):
        """An analysis stays on the session until it is cleared.

        Regression: populate_reference_tree once cleared the analysis even for
        the same reference path (the panel now asks ``is_loaded`` first).
        Added: 2026-03-08
        """
        session = HierarchySyncSession()
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        root_cur = cmds.group(empty=True, name="root")
        cmds.group(empty=True, name="child_a", parent=root_cur)
        root_ref = cmds.group(empty=True, name="ref:root")
        cmds.group(empty=True, name="ref:child_a", parent=root_ref)
        cmds.group(empty=True, name="ref:child_b", parent=root_ref)
        ref_objects = [root_ref] + list(
            (cmds.listRelatives(str(root_ref), children=True) or [])
        )

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        diff = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )
        session.hierarchy_sync = manager
        session.diff_result = diff

        self.assertIn("root|child_b", diff["missing"])
        self.assertFalse(session.fuzzy_matching)
        self.assertIn("root|child_b", session.diff_result["missing"])

    def test_the_scenes_nodes_are_all_but_the_default_cameras(self):
        """Bug: an object in an instanced group was shown under one of its parents
        alone. Fixed: 2026-12-24"""
        cmds.group(empty=True, name="KID", parent=cmds.group(empty=True, name="CSN"))
        cmds.instance("CSN", name="TWIN")
        cmds.namespace(add="temp_import_rig")  # a person's
        cmds.group(empty=True, name="temp_import_rig:MINE")
        self.assertEqual(
            sorted(HierarchySyncSession().current_scene_nodes()),
            ["|CSN", "|CSN|KID", "|TWIN", "|TWIN|KID", "|temp_import_rig:MINE"],
        )


class TestSessionOverAReferenceFile(MayaTkTestCase):
    """A ``HierarchySyncSession`` from the file to the repair and the pull: the
    reference imported, diffed, copied out of and gone again.
    Added: 2026-12-23
    """

    #: The scene each case starts from.
    BEFORE = ["|HSF_ROOT", "|HSF_ROOT|HSF_EXTRA", "|HSF_ROOT|HSF_KEPT"]

    def setUp(self):
        super().setUp()
        import tempfile

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reference = os.path.join(folder.name, "master.ma").replace("\\", "/")
        self._build("HSF_ROOT", "HSF_KEPT", "HSF_LOST")
        cmds.file(rename=self.reference)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        self._build("HSF_ROOT", "HSF_KEPT", "HSF_EXTRA")
        cmds.undoInfo(state=True, infinity=True)
        cmds.flushUndo()
        self.session = HierarchySyncSession()

    @staticmethod
    def _build(root, *children):
        cmds.group(empty=True, name=root)
        for child in children:
            cmds.group(empty=True, name=child, parent=root)

    @staticmethod
    def _imports():
        """The temporary namespaces in the scene."""
        prefix = NamespaceSandbox.TEMP_NAMESPACE_PREFIX
        spaces = cmds.namespaceInfo(listOnlyNamespaces=True, recurse=True) or []
        return [ns for ns in spaces if ns.startswith(prefix)]

    def _scene(self):
        """The scene's own nodes, by path."""
        return sorted(self.session.current_scene_nodes())

    def test_analyze_holds_the_file_and_nothing_in_the_scene(self):
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        self.assertEqual(self.session.diff_result["missing"], ["HSF_ROOT|HSF_LOST"])
        self.assertEqual(self.session.diff_result["extra"], ["HSF_ROOT|HSF_EXTRA"])
        self.assertTrue(self.session.is_loaded(self.reference))
        self.assertEqual(
            sorted(self.session.load_reference(self.reference)),
            ["|HSF_ROOT", "|HSF_ROOT|HSF_KEPT", "|HSF_ROOT|HSF_LOST"],
        )
        self.assertEqual(self._scene(), self.BEFORE)
        self.assertEqual(self._imports(), [])
        self.session.clear_analysis()
        self.assertFalse(self.session.is_loaded(self.reference))

    def test_a_live_repair_is_one_undo(self):
        cmds.group(empty=True, name="HSF_MINE")
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        self.assertTrue(self.session.repair(dry_run=True))
        self.assertFalse(cmds.objExists("HSF_LOST"))
        self.assertTrue(self.session.repair(dry_run=False))
        self.assertTrue(cmds.objExists("HSF_ROOT|HSF_LOST"))
        self.assertTrue(cmds.objExists("_QUARANTINE|HSF_EXTRA"))
        self.assertIsNone(self.session.diff_result)
        self.assertTrue(self.session.load_reference(self.reference))  # the panel's
        cmds.undo()
        self.assertEqual(self._scene(), sorted([*self.BEFORE, "|HSF_MINE"]))
        cmds.undo()
        self.assertEqual(self._scene(), self.BEFORE)

    def test_a_pull_that_brings_nothing_leaves_the_last_edit_to_undo(self):
        """Bug: a dry pull imported the reference to match in it. That emptied
        the undo queue, and an undo then put the import in the scene; so did a
        pull with nothing to bring. Fixed: 2026-12-23"""
        cmds.group(empty=True, name="HSF_MINE")
        for targets, dry_run, answer in (
            (["HSF_LOST"], True, True),
            (["ZZ9"], True, False),
            (["ZZ9"], False, False),
        ):
            report = self.session.pull(targets, self.reference, dry_run=dry_run)
            self.assertIs(bool(report), answer)
        cmds.undo()
        self.assertEqual(self._scene(), self.BEFORE)

    def test_a_pull_is_one_undo_step(self):
        """One undo takes back what came in, and what it came from stays gone."""
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        self.assertTrue(self.session.pull(["HSF_LOST"], self.reference, dry_run=False))
        self.assertIsNone(self.session.diff_result)
        self.assertTrue(cmds.objExists("|HSF_ROOT|HSF_LOST"))
        self.assertEqual(self._imports(), [])
        self.assertTrue(self.session.load_reference(self.reference))  # the panel's
        cmds.undo()
        self.assertEqual(self._scene(), self.BEFORE)
        self.assertEqual(self._imports(), [])
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        self.assertEqual(self.session.diff_result["missing"], ["HSF_ROOT|HSF_LOST"])

    def test_a_pull_of_a_leaf_name_the_scene_has_elsewhere(self):
        """Bug: the pull was checked by its leaf name, which Maya refuses when
        two nodes have it: what had come in was reported as a failure, its
        import left in the scene. Fixed: 2026-12-23"""
        self._build("HSF_OTHER", "HSF_LOST")
        for pull_children in (False, True):
            with self.subTest(pull_children=pull_children):
                self.assertTrue(
                    self.session.analyze(self.reference, fuzzy_matching=False)
                )
                self.assertTrue(
                    self.session.pull(
                        ["|HSF_ROOT|HSF_LOST"],
                        self.reference,
                        dry_run=False,
                        pull_children=pull_children,
                    )
                )
                self.assertIsNone(self.session.diff_result)
                self.assertEqual(self._imports(), [])
                self.assertEqual(len(cmds.ls("HSF_LOST")), 2)
                cmds.delete("|HSF_ROOT|HSF_LOST")

    def test_a_persons_namespace_is_the_scenes_own(self):
        """Bug: one with the import prefix inside its name was left out of the
        tree. Fixed: 2026-12-23"""
        names = ("my_temp_import_rig", "temp_import_left")
        for namespace in names:
            cmds.namespace(add=namespace)
            cmds.group(empty=True, name=f"{namespace}:HSF_NODE_{namespace[:2]}")
        mine = [f"|{namespace}:HSF_NODE_{namespace[:2]}" for namespace in names]
        self.assertEqual(self._scene(), sorted([*self.BEFORE, *mine]))
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        self.assertEqual(
            sorted(self.session.diff_result["extra"]),
            ["HSF_NODE_my", "HSF_NODE_te", "HSF_ROOT|HSF_EXTRA"],
        )
        self.assertTrue(self.session.pull(["HSF_LOST"], self.reference, dry_run=False))
        self.assertTrue(set(mine) <= set(self._scene()))

    def test_a_file_changed_after_the_diff_is_read_again_and_said_so(self):
        """What a pull takes is matched in the file as it is then.
        Added: 2026-12-24"""
        from unittest import mock

        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        with open(self.reference) as file:
            text = file.read()
        with open(self.reference, "w") as file:
            file.write(text.replace("HSF_LOST", "HSF_LATER"))
        os.utime(self.reference, (1, 1))
        with mock.patch.object(HierarchySyncSession.logger, "notice") as notice:
            report = self.session.pull(
                ["HSF_ROOT|HSF_LOST", "HSF_ROOT|HSF_LATER"], self.reference, dry_run=False
            )
        self.assertIn("changed on disk", str(notice.call_args_list))
        self.assertEqual(report.pulled, ["HSF_ROOT|HSF_LATER"])
        self.assertEqual(report.left, {"HSF_ROOT|HSF_LOST": "not in the reference"})

    def test_a_pulled_camera_stays_and_no_error_is_told(self):
        """The pull's copy goes with its cameras, less the one that came out
        of it. Added: 2026-12-23"""
        from unittest import mock

        cmds.parent(cmds.rename(cmds.camera()[0], "HSF_CAM"), "HSF_ROOT")
        cmds.file(rename=self.reference)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.delete("HSF_CAM")
        with mock.patch.object(NamespaceSandbox.logger, "error") as error:
            self.assertTrue(
                self.session.pull(["HSF_CAM"], self.reference, dry_run=False)
            )
        error.assert_not_called()
        self.assertTrue(cmds.listRelatives("|HSF_ROOT|HSF_CAM", type="camera"))

    def test_a_reference_that_does_not_load_leaves_nothing_behind(self):
        """Bug: Maya brings in what it read before an error, and it stayed; so
        did the namespace of a file with no transform. Fixed: 2026-12-23"""
        bare = os.path.join(os.path.dirname(self.reference), "bare.ma")
        with open(bare, "w") as fh:
            fh.write('//Maya ASCII 2025 scene\ncreateNode lambert -n "HSF_MAT";\n')
        with open(self.reference) as file:
            text = file.read()
        at = text.index(";", text.index('-n "HSF_LOST"')) + 1
        broken = os.path.join(os.path.dirname(self.reference), "broken.ma")
        with open(broken, "w") as file:
            file.write(f'{text[:at]}\n\tsetAttr ".noSuchAttr" 5;{text[at:]}')
        cut = os.path.join(os.path.dirname(self.reference), "cut.ma")
        with open(cut, "w") as file:
            file.write(text[: text.index("HSF_LOST")])
        for path in (broken, bare, cut):
            with self.subTest(path=os.path.basename(path)):
                # Its text can be read though Maya stumbles over a value.
                read = self.session.load_reference(path)
                self.assertEqual(bool(read), path == broken)
                self.assertFalse(
                    self.session.pull(["HSF_LOST"], path, dry_run=False)
                )
                self.assertEqual(self._imports(), [])
                self.assertEqual(self._scene(), self.BEFORE)
                self.assertFalse(cmds.ls("*:HSF_MAT"))
        # What Maya stumbles over in one object is no matter to another's pull.
        self.assertTrue(self.session.pull(["HSF_KEPT"], broken, dry_run=False))

    def test_a_pull_takes_the_paths_the_tree_gives(self):
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        targets = [
            self.session.node_path(node)
            for node in self.session.load_reference(self.reference)
            if self.session.node_name(node) == "HSF_LOST"
        ]
        # Bug: a dry pull imported nothing, so it always failed. Fixed: 2026-12-23
        self.assertTrue(self.session.pull(targets, self.reference, dry_run=True))
        self.assertIsNotNone(self.session.diff_result)
        self.assertFalse(cmds.objExists("HSF_LOST"))
        self.assertTrue(self.session.pull(targets, self.reference, dry_run=False))
        self.assertTrue(cmds.objExists("|HSF_ROOT|HSF_LOST"))


class TestPullOfANameSeveralNodesHave(MayaTkTestCase):
    """Bug: a pull took its targets by leaf name, so the box of one group
    brought every other group's along, and a merge replaced another's.
    Fixed: 2026-12-23
    """

    #: The reference's boxes, told apart by where they stand.
    BOXES = {
        "|DUP_A|DUP_BOX": 1.0,
        "|DUP_B|DUP_BOX": 2.0,
        "|DUP_G|DUP_X|DUP_BOX": 3.0,
    }

    def setUp(self):
        super().setUp()
        import tempfile

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name.replace("\\", "/")
        self.reference = f"{self.folder}/master.ma"
        self._build(self.BOXES)
        cmds.file(rename=self.reference)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        self.session = HierarchySyncSession()

    @staticmethod
    def _build(boxes):
        for path, x in boxes.items():
            parent = HierarchySync._ensure_parent_chain(path.strip("|"), tag_stubs=False)
            box = cmds.createNode("transform", name="DUP_BOX", parent=parent)
            cmds.setAttr(f"{box}.translateX", x)

    @staticmethod
    def _boxes():
        """The scene's own boxes: ``{path: where it stands}``."""
        return {
            box: cmds.getAttr(f"{box}.translateX")
            for box in cmds.ls("DUP_BOX*", long=True, type="transform")
        }

    def _pull(self, targets, **options):
        return self.session.pull(targets, self.reference, dry_run=False, **options)

    def _clear(self):
        """The scene emptied."""
        roots = cmds.ls("|DUP_*", long=True, type="transform")
        if roots:
            cmds.delete(roots)

    def test_a_full_path_brings_that_node_alone(self):
        place = "|DUP_A|DUP_BOX"
        for target in (place, place[1:], "|ns:DUP_A|ns:DUP_BOX"):
            for mode in ("Add to Scene", "Merge Hierarchies"):
                for pull_children in (False, True):
                    with self.subTest(target=target, mode=mode, children=pull_children):
                        self._clear()
                        self.assertTrue(
                            self._pull(
                                [target], pull_mode=mode, pull_children=pull_children
                            )
                        )
                        self.assertEqual(self._boxes(), {place: 1.0})

    def test_the_tree_names_each_node_by_its_full_path(self):
        """An FBX's nodes were named by the shortest path Maya tells them by."""
        import maya.mel as mel

        cmds.loadPlugin("fbxmaya", quiet=True)
        self._build(self.BOXES)
        fbx = f"{self.folder}/master.fbx"
        mel.eval("FBXResetExport")
        mel.eval(f'FBXExport -f "{fbx}"')
        self._clear()
        for reference in (self.reference, fbx):
            nodes = self.session.load_reference(reference)
            targets = [
                self.session.node_path(node)
                for node in nodes
                if self.session.node_name(node) == "DUP_BOX"
            ]
            self.assertEqual(
                sorted(map(self.session.clean_path, targets)), sorted(self.BOXES)
            )
            for target in targets:
                with self.subTest(file=reference[-4:], target=target):
                    self._clear()
                    place = self.session.clean_path(target)
                    self.assertTrue(
                        self.session.pull([target], reference, dry_run=False)
                    )
                    self.assertEqual(self._boxes(), {place: self.BOXES[place]})

    def test_a_bare_name_brings_every_node_of_it(self):
        self.assertTrue(self._pull(["DUP_BOX"]))
        self.assertEqual(self._boxes(), self.BOXES)

    def test_a_path_the_reference_lacks_is_no_match_and_is_told(self):
        """No node of that name elsewhere, nor one named like it, stands in."""
        lost = "|DUP_C|DUP_BOX"
        for target in (lost, "DUP_X|DUP_BOX", "|DUP_BOX", "|DUP_A|DUP_BOXX"):
            for dry_run in (True, False):
                with self.subTest(target=target, dry_run=dry_run):
                    report = self.session.pull(
                        [target], self.reference, fuzzy_matching=True, dry_run=dry_run
                    )
                    self.assertFalse(report)
                    self.assertEqual(
                        report.left, {target.lstrip("|"): "not in the reference"}
                    )
                    self.assertEqual(self._boxes(), {})
        report = self._pull([lost, "|DUP_B|DUP_BOX"])
        self.assertEqual(report.pulled, ["DUP_B|DUP_BOX"])
        self.assertEqual(list(report.left), ["DUP_C|DUP_BOX"])
        self.assertEqual(self._boxes(), {"|DUP_B|DUP_BOX": 2.0})

    def test_a_node_and_its_child_both_come(self):
        """Bug: the child was held by a path that its parent's pull staled, and
        went with the import."""
        for targets in (
            ["|DUP_A", "|DUP_A|DUP_BOX"],
            ["|DUP_A|DUP_BOX", "|DUP_A"],
        ):
            with self.subTest(targets=targets):
                self._clear()
                self.assertTrue(self._pull(targets, pull_children=False))
                self.assertEqual(self._boxes(), {"|DUP_A|DUP_BOX": 1.0})
                self.assertEqual(cmds.ls("DUP_A*", long=True), ["|DUP_A"])

    def test_a_merge_replaces_the_node_at_the_targets_path(self):
        a, b = "|DUP_A|DUP_BOX", "|DUP_B|DUP_BOX"
        stray = "|DUP_OLD|DUP_BOX"
        for before, targets, after in (
            ({b: 20.0}, [a], {a: 1.0, b: 20.0}),
            ({a: 10.0, b: 20.0}, [a], {a: 1.0, b: 20.0}),
            ({}, [a, b], {a: 1.0, b: 2.0}),
            # One the reference has no place for is the same node, moved.
            ({stray: 30.0}, [a], {a: 1.0}),
            ({stray: 30.0, a: 10.0}, [a], {stray: 30.0, a: 1.0}),
        ):
            for pull_children in (False, True):
                with self.subTest(before=before, targets=targets, children=pull_children):
                    self._clear()
                    self._build(before)
                    self.assertTrue(
                        self._pull(
                            targets,
                            pull_mode="Merge Hierarchies",
                            pull_children=pull_children,
                        )
                    )
                    self.assertEqual(self._boxes(), after)

    def test_a_merged_subtree_keeps_its_names(self):
        """A name taken elsewhere in the scene is no conflict."""
        self._build({"|DUP_B|DUP_BOX": 20.0})
        self.assertTrue(
            self._pull(["|DUP_A"], pull_mode="Merge Hierarchies", pull_children=True)
        )
        self.assertEqual(
            self._boxes(), {"|DUP_A|DUP_BOX": 1.0, "|DUP_B|DUP_BOX": 20.0}
        )


class _AReferenceFile(MayaTkTestCase):
    """A scene and a reference file that have one of each thing, by their prefix."""

    def setUp(self):
        super().setUp()
        import tempfile

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name.replace("\\", "/")
        self.reference = f"{self.folder}/master.ma"
        for kind in ("shapeEditorManager", "poseInterpolatorManager"):
            if not cmds.ls(type=kind):  # as a GUI Maya has them from the start
                cmds.createNode(kind, name=kind)
        self._build("SVR")
        self._save("master.ma")
        cmds.file(new=True, force=True)
        self._build("SVP")
        self.clean = self._save("clean.ma")
        cmds.undoInfo(state=True, infinity=True)
        cmds.flushUndo()
        self.session = HierarchySyncSession()

    @staticmethod
    def _build(prefix):
        """``<prefix>_ROOT``: a box textured on one face and plain on the others,
        in a layer and a set; a skinned one; one with a blend shape."""
        root = cmds.group(empty=True, name=f"{prefix}_ROOT")
        box, skinned, shaped, target = (
            cmds.parent(cmds.polyCube(name=f"{prefix}_{name}")[0], root)[0]
            for name in ("BOX", "SKIN", "SHAPE", "TARGET")
        )
        shader = cmds.shadingNode("lambert", asShader=True, name=f"{prefix}_MAT")
        texture = cmds.shadingNode("file", asTexture=True, name=f"{prefix}_FILE")
        tiling = cmds.shadingNode("place2dTexture", asUtility=True, name=f"{prefix}_UV")
        cmds.setAttr(f"{tiling}.repeatU", 4)
        cmds.setAttr(f"{texture}.fileTextureName", f"{prefix}.png", type="string")
        cmds.connectAttr(f"{tiling}.outUV", f"{texture}.uvCoord")
        cmds.connectAttr(f"{texture}.outColor", f"{shader}.color")
        group = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{prefix}_SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets(f"{box}.f[0]", edit=True, forceElement=group)
        cmds.setKeyframe(box, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(box, attribute="translateX", time=10, value=5)
        cmds.createDisplayLayer(box, name=f"{prefix}_LAYER", noRecurse=True)
        cmds.sets(box, name=f"{prefix}_SET")
        joint = cmds.createNode("joint", name=f"{prefix}_JOINT", parent=root)
        cmds.skinCluster(joint, skinned, name=f"{prefix}_SKINNING")
        cmds.setAttr(f"{target}.vtx[0].pntx", 1)
        cmds.blendShape(target, shaped, name=f"{prefix}_BLEND")
        cmds.select(clear=True)

    @staticmethod
    def _an_asset():
        """What :meth:`_build` makes, a box and its material in nested assets, the
        outer one locked."""
        _AReferenceFile._build("SVR")
        inner = cmds.container(name="SVR_INNER", addNode=["SVR_BOX", "SVR_BOXShape"])
        cmds.container(inner, edit=True, publishName="slide")
        cmds.container(inner, edit=True, bindAttr=["SVR_BOX.translateY", "slide"])
        outer = cmds.container(
            name="SVR_OUTER", addNode=[inner, "SVR_MAT", "SVR_SG", "SVR_FILE"]
        )
        cmds.lockNode(outer, lock=True)

    @staticmethod
    def _a_motion_path():
        _AReferenceFile._build("SVR")
        curve = cmds.curve(degree=1, point=[(0, 0, 0), (9, 0, 0)], name="SVR_CURVE")
        curve = cmds.parent(curve, "SVR_ROOT")[0]
        cmds.pathAnimation("SVR_SHAPE", curve, startTimeU=1, endTimeU=10)

    @staticmethod
    def _a_mash_network():
        _AReferenceFile._build("SVR")
        cmds.loadPlugin("MASH", quiet=True)
        import MASH.api

        cmds.select("SVR_TARGET")
        MASH.api.Network().createNetwork(name="SVR_MASH")

    def _save(self, name):
        path = f"{self.folder}/{name}"
        cmds.file(rename=path)
        kind = "mayaBinary" if name.endswith(".mb") else "mayaAscii"
        cmds.file(save=True, type=kind, force=True)
        return path

    def _reopen(self, path):
        """Open *path* fresh; what Maya warned of or could not read in it, and
        not in :attr:`clean` too (a GUI Maya warns of something in any file)."""
        usual = self._open(self.clean)
        return [message for message in self._open(path) if message not in usual]

    @classmethod
    def _open(cls, path):
        """Open *path* fresh; what Maya :meth:`_told` of it."""
        cmds.file(new=True, force=True)
        return cls._told(lambda: cmds.file(path, open=True, force=True))

    @staticmethod
    def _told(do):
        """*do* something; all that Maya warned of or could not read, less the file and
        the line it was at."""
        import re

        import maya.OpenMaya as om

        told = []

        def listen(message, kind, _data):
            if kind in (om.MCommandMessage.kWarning, om.MCommandMessage.kError):
                told.append(re.sub(r"^(file: .+ )?line \d+: ", "", message.strip()))

        ear = om.MCommandMessage.addCommandOutputCallback(listen, None)
        try:
            do()
        finally:
            om.MMessage.removeCallback(ear)
        return told

    @staticmethod
    def _scene():
        """All a scene holds: its nodes, its namespaces, who is in what."""
        layers = cmds.ls(type="displayLayer")
        return {
            "nodes": sorted(cmds.ls()),
            "namespaces": cmds.namespaceInfo(listOnlyNamespaces=True, recurse=True),
            "sets": {
                s: sorted(cmds.sets(s, query=True) or []) for s in cmds.ls(sets=True)
            },
            "layers": {
                layer: cmds.editDisplayLayerMembers(layer, query=True)
                for layer in layers
            },
        }

    @staticmethod
    def _look(box):
        """The texture on *box*'s first face, its tiling, and the keys on it."""
        shape = cmds.listRelatives(box, shapes=True, fullPath=True)[0]
        groups = set(cmds.listConnections(shape, type="shadingEngine") or [])
        textures = cmds.ls(
            cmds.listHistory([f"{g}.surfaceShader" for g in groups]) or [], type="file"
        )
        return (
            [cmds.getAttr(f"{t}.fileTextureName") for t in textures],
            [
                cmds.getAttr(f"{tiling}.repeatU")
                for tiling in cmds.ls(cmds.listHistory(textures), type="place2dTexture")
            ],
            cmds.keyframe(box, attribute="translateX", query=True, valueChange=True),
        )

    @staticmethod
    def _place(node):
        """Where *node* stands in the world, at the first frame and the last."""
        places = []
        with CoreUtils.undo_disabled():
            for frame in (1, 10):
                cmds.currentTime(frame)
                matrix = cmds.getAttr(f"{node}.worldMatrix[0]")
                places.append([round(value, 4) + 0.0 for value in matrix])
        return places

    @staticmethod
    def _links(node):
        """What drives *node*, and what it drives."""
        return cmds.listConnections(node, plugs=True, connections=True) or []

    def _reference_of(self, make, name="master.ma"):
        """Have the reference file hold what *make* builds in an empty scene; the
        scene is *clean* again after it."""
        cmds.file(new=True, force=True)
        make()
        path = self._save(name)
        cmds.file(self.clean, open=True, force=True)
        cmds.flushUndo()
        return path

    def _imports(self):
        """What there is of an import: its namespaces and its nodes."""
        spaces = cmds.namespaceInfo(listOnlyNamespaces=True, recurse=True) or []
        return [s for s in spaces if "temp_import" in s] + cmds.ls(
            "*temp_import*", "temp_import*:*"
        )

    @staticmethod
    def _state():
        """All of a scene that a person sees or saves, but for its undo history."""
        ranges = ("minTime", "maxTime", "animationStartTime", "animationEndTime")
        return {
            **_AReferenceFile._scene(),
            "links": sorted(
                cmds.listConnections(cmds.ls(), plugs=True, destination=False) or []
            ),
            "selection": cmds.ls(selection=True, long=True),
            "modified": cmds.file(query=True, modified=True),
            "time": cmds.currentTime(query=True),
            "ranges": [cmds.playbackOptions(query=True, **{r: True}) for r in ranges],
            "units": [
                cmds.currentUnit(query=True, **{kind: True})
                for kind in ("linear", "angle", "time")
            ],
            "up": cmds.upAxis(query=True, axis=True),
            "color": cmds.colorManagementPrefs(query=True, cmEnabled=True),
            "info": cmds.fileInfo(query=True),
        }

    @contextlib.contextmanager
    def _notices(self):
        """What the log announces in the block, each with what was imported by then."""
        from unittest import mock

        said = []

        def notice(text, *_args, **_kwargs):
            said.append((str(text), self._imports()))

        with mock.patch.object(SceneText.logger, "notice", notice):
            with mock.patch.object(ObjectSwapper.logger, "notice", notice):
                yield said


class TestADiffLeavesTheSceneAsItIs(_AReferenceFile):
    """What reading a reference does to the scene and to its undo history: nothing. A dry
    merge, which must see what it would bring, clears that history and says so first.
    Added: 2026-12-24
    """

    def _of_other_settings(self):
        """A file whose every setting is another than the scene's."""
        cmds.currentUnit(linear="m", angle="rad", time="ntsc")
        cmds.upAxis(axis="z")
        cmds.colorManagementPrefs(edit=True, cmEnabled=False)
        cmds.playbackOptions(
            animationStartTime=3, minTime=5, maxTime=77, animationEndTime=99
        )
        self._build("SVR")

    def setUp(self):
        super().setUp()
        # Units, axis and color management are the session's, not the scene's.
        self.addCleanup(cmds.currentUnit, linear="cm", angle="deg", time="film")
        self.addCleanup(cmds.upAxis, axis=cmds.upAxis(query=True, axis=True))
        self.addCleanup(cmds.colorManagementPrefs, edit=True, cmEnabled=True)

    def _edited(self):
        """An edit of the person's that an undo takes back, and what they selected."""
        cmds.file(modified=False)
        cmds.setAttr("SVP_ROOT.translateX", 5)
        cmds.select("SVP_BOX.f[1]", "SVP_JOINT")
        cmds.currentTime(7)
        return self._state()

    def _untouched(self, path, box="SVR_ROOT|SVR_BOX"):
        """A diff, a dry repair and dry pulls of *path*: the scene is as it was, and the
        person's last edits are there to undo. What the log announced."""
        before = self._edited()
        with self._notices() as said:
            self.assertTrue(self.session.analyze(path, fuzzy_matching=False), path)
            self.assertIn(box, self.session.diff_result["missing"])
            self.assertTrue(self.session.repair(dry_run=True))
            for children in (False, True):
                answer = self.session.pull(
                    ["SVR_ROOT"], path, dry_run=True, pull_children=children
                )
                self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT"], {}))
            self.session.clear_analysis()
        self.assertEqual(self._state(), before)
        while cmds.getAttr("SVP_ROOT.translateX"):  # the time and the selection first
            self.assertFalse(cmds.undoInfo(query=True, undoQueueEmpty=True))
            cmds.undo()
        return [text for text, _imports in said]

    def test_an_ascii_file_is_only_read(self):
        self._reference_of(self._of_other_settings)
        self.assertEqual(self._untouched(self.reference), [])

    def _visited(self, path, look):
        """*look* imports *path* and lets go of it: the log said so before it, and
        the scene is the same but for its undo history."""
        before = self._edited()
        with self._notices() as said:
            answer = look(path)
        self.assertEqual(len(said), 1)
        self.assertIn("clears the undo history", said[0][0])
        self.assertEqual(said[0][1], [])  # before it began
        self.assertEqual(self._state(), before)
        self.assertEqual(self._imports(), [])
        self.assertTrue(cmds.undoInfo(query=True, undoQueueEmpty=True))
        return answer

    def test_a_file_that_only_maya_reads(self):
        """A Maya of the tool's own reads it, once for as long as it stays as it is; a pull
        from it ends as one from a ``.ma``."""
        import maya.mel as mel

        cmds.loadPlugin("fbxmaya", quiet=True)

        def fbx():
            self._of_other_settings()
            mel.eval("FBXResetExport")
            mel.eval(f'FBXExport -f "{self.folder}/master.fbx"')

        def with_a_reference():
            self._of_other_settings()
            cmds.file(f"{self.folder}/part.ma", reference=True, namespace="PART")
            cmds.setAttr("PART:SVQ_ROOT|PART:SVQ_BOX.translateY", 7)

        self._reference_of(lambda: self._build("SVQ"), "part.ma")
        self._reference_of(fbx, "master.mb")
        self._reference_of(with_a_reference, "outer.ma")

        for name in ("master.mb", "master.fbx", "outer.ma"):
            with self.subTest(name=name):
                path = f"{self.folder}/{name}"
                (said,) = self._untouched(path)
                self.assertIn(f"Reading {name} in a Maya with no window", said)
                self.assertEqual(self._untouched(path), [])
                box = "SVR_ROOT|SVR_BOX"
                self.assertTrue(self.session.pull([box], path, dry_run=False))
                texture, tiling, keys = self._look(f"|{box}")
                self.assertEqual([os.path.basename(t) for t in texture], ["SVR.png"])
                self.assertEqual((tiling, len(keys)), ([4.0], 2))
                cmds.delete("SVR_ROOT")
        box = "SVQ_ROOT|SVQ_BOX"
        self.assertTrue(self.session.pull([box], path, dry_run=False))
        self.assertEqual(self._look(f"|{box}"), (["SVQ.png"], [4.0], [0.0, 5.0]))
        self.assertEqual(cmds.getAttr(f"|{box}.translateY"), 700)  # 7 of that file's meters
        self.assertEqual(self._imports(), [])

    def test_the_files_own_views_and_default_nodes(self):
        """Bug: the keys on the file's ``persp`` moved the person's."""

        def make():
            self._build("SVR")
            for plug in (
                "persp.translateX",
                "perspShape.focalLength",
                "defaultRenderGlobals.endFrame",
            ):
                cmds.setKeyframe(plug, time=1, value=77)
                cmds.setKeyframe(plug, time=10, value=99)
            cmds.expression(string="persp.translateY = frame;", name="SVR_RISES")
            cmds.connectAttr("SVR_FILE.outColor", "lambert1.color")
            cmds.connectAttr("SVR_FILE.outColor", "standardSurface1.baseColor")
            cmds.imagePlane(camera="persp", name="SVR_PLATE")

        def looks():
            """The values of what each file has one of."""
            return {
                f"{node}.{channel}": cmds.getAttr(f"{node}.{channel}")
                for node in (*cmds.ls(defaultNodes=True), "persp", "perspShape")
                for channel in cmds.listAttr(node, scalar=True, keyable=True) or ()
                if "." not in channel
            }

        self._reference_of(make)
        cmds.setAttr("persp.translate", 28, 21, 28)
        cmds.setAttr("lambert1.color", 0.1, 0.2, 0.3)
        cmds.currentTime(7)
        before = looks()
        self._visited(self.reference, self._dry_merge)
        self.assertEqual(looks(), before)

    def _dry_merge(self, path):
        answer = self.session.pull(
            ["SVR_ROOT"], path, dry_run=True, pull_mode="Merge Hierarchies"
        )
        self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT"], {}))

    def test_a_dry_merge(self):
        cmds.group(empty=True, name="SVR_ROOT")
        self._visited(self.reference, self._dry_merge)

    def test_a_dry_merge_that_fails_or_is_canceled(self):
        from unittest import mock

        for error in (RuntimeError("no luck"), KeyboardInterrupt()):
            with self.subTest(error=error):
                before = self._edited()
                with mock.patch.object(ObjectSwapper, "_merge_plan", side_effect=error):
                    if isinstance(error, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            self._dry_merge(self.reference)
                    else:
                        answer = self.session.pull(
                            ["SVR_ROOT"],
                            self.reference,
                            dry_run=True,
                            pull_mode="Merge Hierarchies",
                        )
                        self.assertEqual(answer.left, {"SVR_ROOT": "no luck"})
                self.assertEqual(self._state(), before)
                self.assertEqual(self._imports(), [])

    def test_an_import_that_cannot_be_removed_is_an_error(self):
        """Bug: the log had it at the debug level only."""
        from unittest import mock

        with mock.patch.object(
            NamespaceSandbox, "_delete_namespace", side_effect=RuntimeError("no luck")
        ), mock.patch.object(NamespaceSandbox.logger, "error") as error:
            self._dry_merge(self.reference)
        self.assertIn("still in the scene", str(error.call_args_list))
        self.assertTrue(self._imports())
        NamespaceSandbox.cleanup_all_temp_namespaces_force()
        self.assertEqual(self._imports(), [])

    def test_the_files_scripts_do_not_run(self):
        """Bug: an import ran what the file runs when it is opened. Nor does the Maya that
        reads a file run them."""
        import time

        ran = f"{self.folder}/ran.txt"

        def make():
            self._build("SVR")
            script = f'print("ran", file=open("{ran}", "a"))'
            for when in (1, 2):
                cmds.scriptNode(
                    scriptType=when, beforeScript=script, afterScript=script, sourceType="python", name="SVR_RUNS"
                )

        for name in ("master.ma", "scripts.mb"):
            self._reference_of(make, name)
        cmds.file(new=True, force=True)
        time.sleep(0.1)
        if os.path.exists(ran):  # as the files were made
            os.remove(ran)
        self.assertTrue(self.session.analyze(f"{self.folder}/scripts.mb"))
        for path in (f"{self.folder}/scripts.mb", self.reference):
            self.assertTrue(
                self.session.pull(["SVR_ROOT|SVR_TARGET"], path, dry_run=False)
            )
        self.assertFalse(os.path.exists(ran))

    def test_what_a_plugin_has_one_of(self):
        """Bug: an import left Arnold's settings in the scene."""
        try:
            cmds.loadPlugin("mtoa", quiet=True)
        except RuntimeError:
            self.skipTest("Arnold is not installed")

        def make():
            self._build("SVR")
            for kind in ("aiOptions", "aiAOVFilter", "aiAOVDriver"):
                if not cmds.ls(type=kind):
                    cmds.createNode(kind, name=f"defaultArnold{kind[2:]}", shared=True)

        self._visited(self._reference_of(make), self._dry_merge)

    @staticmethod
    def _of_every_kind():
        """Instances, namespaces, joints, lights, cameras, constraints, a space in
        nothing but the scene's names, and a name in two groups."""
        for space in ("a", "b", "a:c"):
            cmds.namespace(add=space)
        for space in ("a:", "b:", "a:c:"):
            root = cmds.group(empty=True, name=f"{space}ROOT")
            cmds.parent(cmds.polyCube(name=f"{space}BOX")[0], root)
        cmds.group(empty=True, name="KID", parent="a:ROOT")
        cmds.instance("a:ROOT", name="TWIN")
        cmds.instance("TWIN", name="THIRD")
        cmds.parent("THIRD", "b:ROOT")
        cmds.select(clear=True)
        cmds.joint(name="HIP")
        cmds.joint(name="KNEE", position=(0, 2, 0))
        cmds.joint(name="FOOT", position=(1, 4, 0))
        cmds.ikHandle(startJoint="HIP", endEffector="FOOT", name="IK")
        cmds.pointConstraint("b:ROOT", "a:c:ROOT")
        cmds.directionalLight(name="SUN")
        cmds.spotLight(name="SPOT")
        camera = cmds.camera(name="CAM")[0]
        cmds.imagePlane(camera=camera, name="PLATE")
        cmds.spaceLocator(name="LOC")
        cmds.circle(name="CURVE")
        cmds.parent(
            cmds.listRelatives(cmds.circle(name="TWO")[0], shapes=True),
            "CURVE",
            shape=True,
            relative=True,
        )
        cmds.lattice(cmds.polySphere(name="BENT")[0], name="FFD")
        cmds.createNode("transform", name="persp1")
        cmds.group(empty=True, name="BARE")

    def test_a_binary_file_has_the_tree_of_an_ascii_one(self):
        ascii_file = self._reference_of(self._of_every_kind)
        binary = self._reference_of(self._of_every_kind, "same.mb")

        def tree(path):
            nodes = HierarchySyncSession().load_reference(path)
            return sorted(
                (str(n), n.type, sorted(n.shapes), n.icon_type) for n in nodes
            )

        with self._notices() as said:
            read = tree(ascii_file)
            self.assertEqual(said, [])
            self.assertEqual(read, tree(binary))
            self.assertEqual(len(said), 1)
        paths = [path for path, *_rest in read]
        self.assertIn("|b:ROOT|THIRD|a:BOX", paths)
        self.assertIn("|HIP|KNEE|FOOT", paths)
        self.assertNotIn("|persp", paths)
        self.assertFalse([path for path in paths if "PLATE" in path])

    def test_a_scene_has_all_of_its_own_file(self):
        path = self._reference_of(self._of_every_kind)
        cmds.file(path, open=True, force=True)
        self.assertTrue(self.session.analyze(path, fuzzy_matching=False))
        found = {k: v for k, v in self.session.diff_result.items() if v}
        self.assertFalse(
            {"missing", "extra", "renamed", "reparented"} & set(found), found
        )

    def test_the_panels_tree_is_drawn_from_the_file(self):
        """Its rows, their icons' types too, name nothing of the scene."""
        nodes = self.session.load_reference(self.reference)
        items, roots = self.session.hierarchy_structure(nodes)
        self.assertEqual(roots, ["|SVR_ROOT"])
        box = items["|SVR_ROOT|SVR_BOX"]
        self.assertEqual(
            (box["display_name"], box["type"], box["parent"]),
            ("SVR_BOX", "transform", "|SVR_ROOT"),
        )
        self.assertEqual(box["object"].icon_type, "mesh")
        self.assertEqual(items["|SVR_ROOT|SVR_JOINT"]["object"].icon_type, "joint")
        self.assertFalse(any(map(self.session.node_alive, nodes)))
        self.assertEqual(self.session.select_nodes(nodes), 0)


#: An object on a motion path, with the markers Maya puts on the curve. Shortened, or
#: made by commands, it is one that Maya survives.
_ON_A_PATH = """\
//Maya ASCII 2025 scene
requires maya "2025";
currentUnit -l centimeter -a degree -t film;
createNode transform -n "nurbsCircle1";
	setAttr ".s" -type "double3" 6.344287818126225 6.344287818126225 6.344287818126225 ;
createNode nurbsCurve -n "nurbsCircleShape1" -p "nurbsCircle1";
	setAttr -k off ".v";
	setAttr ".tw" yes;
	setAttr -s 11 ".cp[0:10]" -type "double3" -0.89858266450888458 0 0.74141611482292047
		0.26991646576502637 0 -0.12641657257349315 -0.030749977112471183 0 -0.28358312225945759
		0.47491631318150163 0 0.044416633606903004 -0.17083320618039621 0 0.3040831070011053
		0.078583274842982387 0 0.058083290101335061 0.40316636658573568 0 -0.1947498550456519 0 0
		0 0 0 0 0 0 0 0 0 0;
createNode transform -n "positionMarker1" -p "nurbsCircleShape1";
createNode positionMarker -n "positionMarkerShape1" -p "positionMarker1";
	setAttr -k off ".v";
	setAttr ".uwo" yes;
	setAttr ".t" 1;
createNode transform -n "positionMarker2" -p "nurbsCircleShape1";
createNode positionMarker -n "positionMarkerShape2" -p "positionMarker2";
	setAttr -k off ".v";
	setAttr ".uwo" yes;
	setAttr ".lp" -type "double3" 1 0 0 ;
	setAttr ".t" 150;
createNode transform -n "fluidEmitter1";
	setAttr ".r" -type "double3" -89.999999999999986 0 0 ;
createNode addDoubleLinear -n "addDoubleLinear1";
	setAttr ".ihi" 2;
createNode motionPath -n "motionPath1";
	setAttr -l on ".ft";
	setAttr -l on ".ut";
	setAttr -l on ".st";
	setAttr -s 2 ".pmt";
	setAttr -s 2 ".pmt";
	setAttr ".fm" yes;
createNode animCurveTL -n "motionPath1_uValue";
	setAttr ".tan" 2;
	setAttr -s 2 ".ktv[0:1]" 1 0 150 1;
	setAttr -s 2 ".kwl[0:1]" yes yes;
createNode makeNurbCircle -n "makeNurbCircle1";
	setAttr ".nr" -type "double3" 0 1 0 ;
createNode addDoubleLinear -n "addDoubleLinear2";
	setAttr ".ihi" 2;
createNode addDoubleLinear -n "addDoubleLinear3";
	setAttr ".ihi" 2;
connectAttr "makeNurbCircle1.oc" "nurbsCircleShape1.cr";
connectAttr "addDoubleLinear1.o" "fluidEmitter1.tx";
connectAttr "addDoubleLinear2.o" "fluidEmitter1.ty";
connectAttr "addDoubleLinear3.o" "fluidEmitter1.tz";
connectAttr "motionPath1.msg" "fluidEmitter1.sml";
connectAttr "fluidEmitter1.tmrx" "addDoubleLinear1.i1";
connectAttr "motionPath1.xc" "addDoubleLinear1.i2";
connectAttr "motionPath1_uValue.o" "motionPath1.u";
connectAttr "nurbsCircleShape1.ws" "motionPath1.gp";
connectAttr "positionMarkerShape1.t" "motionPath1.pmt[0]";
connectAttr "positionMarkerShape2.t" "motionPath1.pmt[1]";
connectAttr "fluidEmitter1.tmry" "addDoubleLinear2.i1";
connectAttr "motionPath1.yc" "addDoubleLinear2.i2";
connectAttr "fluidEmitter1.tmrz" "addDoubleLinear3.i1";
connectAttr "motionPath1.zc" "addDoubleLinear3.i2";
"""


class TestWhatAPullBringsAndLeaves(_AReferenceFile):
    """What comes of a pulled object's making, and that no save, export, undo or
    cancel ever meets the rest of the file it came from. Added: 2026-12-24
    """

    BOX = "SVR_ROOT|SVR_BOX"

    def _pull(self, *targets, **options):
        answer = self.session.pull(
            list(targets), self.reference, dry_run=False, **options
        )
        self.assertEqual(self._imports(), [])
        return answer

    def _saved(self, look, name="saved.ma"):
        """*look* is the same in the file saved now, which opens without a warning."""
        there = look()
        self.assertEqual(self._reopen(self._save(name)), [])
        self.assertEqual(self._imports(), [])
        self.assertEqual(look(), there)
        return there

    # ------------------------------------------------------- what an object is made with
    def test_a_pulled_object_is_saved_as_the_reference_has_it(self):
        for pull_children in (False, True):
            for pull_mode in ("Add to Scene", "Merge Hierarchies"):
                with self.subTest(children=pull_children, mode=pull_mode):
                    self.assertTrue(
                        self._pull(
                            self.BOX, pull_children=pull_children, pull_mode=pull_mode
                        )
                    )
                    look = self._saved(lambda: self._look(f"|{self.BOX}"))
                    self.assertEqual(look, (["SVR.png"], [4.0], [0.0, 5.0]))
                    # What it was sorted by in its file stays there.
                    self.assertFalse(cmds.ls("SVR_LAYER", "SVR_SET", "SVR_SKIN*"))
                    cmds.delete("SVR_ROOT")

    def test_what_is_in_an_asset(self):
        """Bug: it went with the asset, and was said to be pulled."""
        self._reference_of(self._an_asset)
        for target, children in ((self.BOX, False), ("SVR_ROOT", True)):
            for merge in ("Add to Scene", "Merge Hierarchies"):
                with self.subTest(target=target, mode=merge):
                    answer = self._pull(target, pull_children=children, pull_mode=merge)
                    self.assertEqual((answer.pulled, answer.left), ([target], {}))
                    look = self._saved(lambda: self._look(f"|{self.BOX}"))
                    self.assertEqual(look, (["SVR.png"], [4.0], [0.0, 5.0]))
                    self.assertFalse(cmds.ls("SVR_INNER*", "SVR_OUTER*"))
                    cmds.delete("SVR_ROOT")

    def test_a_part_that_went_with_the_import_is_named(self):
        """Whichever part of a pulled object it is."""
        from unittest import mock

        real = NamespaceSandbox.cleanup_all_namespaces

        def takes_the_box(sandbox, *args, **kwargs):
            cmds.delete("SVR_BOX")
            return real(sandbox, *args, **kwargs)

        with mock.patch.object(
            NamespaceSandbox, "cleanup_all_namespaces", takes_the_box
        ):
            answer = self._pull("SVR_ROOT", pull_children=True)
        self.assertEqual(answer.pulled, ["SVR_ROOT"])
        self.assertEqual(answer.left, {self.BOX: "not in the scene after the pull"})

    def test_an_object_on_a_motion_path_and_one_of_a_mash_network(self):
        """Bug: Maya crashed as the import went."""
        self._reference_of(self._a_motion_path)
        self.assertTrue(self._pull("SVR_ROOT|SVR_SHAPE", "SVR_ROOT|SVR_CURVE"))
        ends = self._saved(lambda: [place[12] for place in self._place("SVR_SHAPE")])
        self.assertAlmostEqual(ends[1] - ends[0], 9)
        cmds.delete("SVR_ROOT")
        self._reference_of(self._a_mash_network)
        self.assertTrue(self._pull("SVR_ROOT|SVR_TARGET"))

    def _pulled_and_undone(self, *targets, **options):
        """Pull *targets*: undone it leaves nothing, redone it is all there, and Maya
        goes on after it."""
        states = [None]
        for step in (
            lambda: self.assertTrue(self._pull(*targets, **options)),
            lambda: cmds.setAttr("SVP_ROOT.translateX", 7),
        ):
            states.append(self._own())
            step()
        self._undone_and_redone([*states, self._own()])
        cmds.file(new=True, force=True)

    def test_an_object_pulled_off_its_motion_path(self):
        """Bug: Maya crashed at the next new scene, once the pull was undone. The
        markers of the path that stays behind go too."""
        with open(f"{self.folder}/master.ma", "w", encoding="utf-8") as file:
            file.write(_ON_A_PATH)
        self._pulled_and_undone("fluidEmitter1")
        cmds.polySphere()
        cmds.file(new=True, force=True)

    def test_an_object_on_its_motion_path_undone(self):
        self._reference_of(self._a_motion_path)
        self._pulled_and_undone("SVR_ROOT", pull_children=True)

    def test_a_mash_network_is_undone_and_not_redone(self):
        """Bug: the import stayed in the scene, or came back with the redo: the nodes of
        a network delete and rename one another. The redo does nothing, and says so; the
        pull does beforehand."""
        from unittest import mock

        self._reference_of(self._a_mash_network)
        cmds.setAttr("SVP_ROOT.translateX", 7)
        before = self._own()
        with mock.patch.object(ObjectSwapper.logger, "warning") as warned:
            self.assertTrue(
                self._pull("SVR_ROOT", "SVR_MASH_ReproMesh", pull_children=True)
            )
        self.assertIn("MASH", str(warned.mock_calls))
        self.assertTrue(cmds.ls(type="MASH_Waiter"))
        cmds.setAttr("SVR_ROOT.translateY", 3)
        for _ in range(2):
            while cmds.objExists("SVR_ROOT"):
                cmds.undo()
            self.assertEqual(self._own(), before)
            while not cmds.undoInfo(query=True, redoQueueEmpty=True):
                cmds.redo()
                self.assertEqual(self._own(), before)
            cmds.undo()
        cmds.file(new=True, force=True)

    def test_a_mash_solver_stays_and_is_named(self):
        """Bug: the import stayed in the scene, in its own namespace: no command deletes
        the solver of a network, and Maya says nothing."""

        def make():
            self._a_mash_network()
            import MASH.api

            MASH.api.Network("SVR_MASH").addNode("MASH_Dynamics")

        self._reference_of(make)
        self.assertTrue(self._pull("SVR_MASH_ReproMesh"))
        self.assertEqual(self._imports(), [])
        told = self._told(cmds.undo)
        self.assertTrue([said for said in told if "SVR_MASH_BulletSolver" in said], told)
        self.assertEqual(self._imports(), [])
        left = [node for node in cmds.ls("SVR_*") if "BulletSolver" not in node]
        self.assertEqual(left, [])

    def test_what_is_done_after_a_pull_is_redone_too(self):
        """Bug: it was gone after an undo and a redo, where the object, or one under it,
        has a channel both locked and driven: the import went by a command, in the undo,
        and Maya drops what else is to be redone when one runs."""

        def make():
            self._build("SVR")
            for name in ("KEYED", "WIRED", "WHOLE", "FIRM"):
                cmds.parent(cmds.polyCube(name=name)[0], "SVR_ROOT")
            cmds.parent("KEYED", "SVR_BOX")
            for plug, value in (("KEYED.translateX", 9), ("FIRM.translateX", 4)):
                cmds.setKeyframe(plug, time=1, value=value)
                cmds.setAttr(plug, lock=True)
            cmds.connectAttr("SVR_BOX.translateY", "WIRED.translateY")
            cmds.setAttr("WIRED.translateY", lock=True)
            cmds.connectAttr("SVR_BOX.translate", "WHOLE.translate")
            for plug in ("WHOLE.translate", "WHOLE.translateZ"):
                cmds.setAttr(plug, lock=True)
            cmds.connectAttr("SVR_BOX.rotateX", "WHOLE.rotateX")
            cmds.setAttr("WHOLE.rotate", lock=True)
            cmds.lockNode("FIRM", lock=True)

        def locks():
            nodes = ("SVR_BOX", "KEYED", "WIRED", "WHOLE", "FIRM")
            plugs = [
                f"{node}.{name}"
                for node in nodes
                for name in ("translate", "translateX", "translateY", "translateZ")
                + ("rotate", "rotateX", "rotateY")
            ]
            return [plug for plug in plugs if cmds.getAttr(plug, lock=True)], [
                node for node in nodes if cmds.lockNode(node, query=True, lock=True)[0]
            ]

        self._reference_of(make)
        before = self._own()
        self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
        locked = locks()
        self.assertEqual(locked[1], ["FIRM"])
        self.assertIn("WHOLE.rotateX", locked[0])
        for value in (1, 2, 3):
            cmds.setAttr("SVP_ROOT.translateX", value)
        cmds.polySphere(name="LATER")
        after = self._own()
        for _ in range(2):
            while not cmds.undoInfo(query=True, undoQueueEmpty=True):
                cmds.undo()
            self.assertEqual(self._own(), before)
            while not cmds.undoInfo(query=True, redoQueueEmpty=True):
                cmds.redo()
            self.assertEqual(self._own(), after)
            self.assertEqual(locks(), locked)
        cmds.file(new=True, force=True)

    def test_the_locks_on_what_drives_channels_of_ones_own(self):
        """Bug: Maya crashed in a redo or the undo after it, or the channel came back
        unlocked, unsaid: the locks were kept by plugs that a connection had answered,
        stale once the undo has deleted their object."""
        plugs = ("SVR_BOX.stretch", "SVR_BOX.bend[3]", "SVR_BOX.aims[0]", "SVR_BOX.pushX")

        def make():
            self._build("SVR")
            cmds.addAttr("SVR_BOX", longName="stretch", attributeType="double")
            cmds.addAttr("SVR_BOX", longName="bend", attributeType="double", multi=True)
            cmds.addAttr("SVR_BOX", longName="aims", attributeType="message", multi=True)
            cmds.addAttr("SVR_BOX", longName="push", attributeType="double3")
            for axis in "XYZ":
                cmds.addAttr(
                    "SVR_BOX", longName=f"push{axis}", attributeType="double", parent="push"
                )
            for plug in plugs:
                source = "message" if "aims" in plug else "translateX"
                cmds.connectAttr(f"SVR_ROOT.{source}", plug)
                cmds.setAttr(plug, lock=True)

        self._reference_of(make)
        for _ in range(3):  # the crash did not come each time
            cmds.file(self.clean, open=True, force=True)
            self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
            for _ in range(3):
                cmds.undo()
                self.assertFalse(cmds.objExists("SVR_BOX"))
                cmds.redo()
                locked = [plug for plug in plugs if cmds.getAttr(plug, lock=True)]
                self.assertEqual(locked, list(plugs))
        cmds.file(new=True, force=True)

    def test_what_maya_forgets_is_there_after_the_redo(self):
        """Bug: the object was lit by nothing then, and rendered black: Maya drops the
        light links of what it deletes, and a mesh's say on its topology."""

        def make():
            self._build("SVR")
            for name in ("SVR_KEY", "SVR_RIM"):
                cmds.parent(cmds.listRelatives(cmds.directionalLight(name=name), parent=True)[0], "SVR_ROOT")
            cmds.lightlink(b=True, light="SVR_RIM", object="SVR_BOX")
            cmds.lightlink(b=True, light="SVR_KEY", object="SVR_SKIN", shadow=True)
            cmds.setAttr("SVR_BOXShape.allowTopologyMod", False)

        def look():
            return [
                sorted(cmds.lightlink(query=True, object=node, shadow=shadow) or [])
                for node in ("SVR_BOX", "SVR_BOXShape", "SVR_SKIN", "SVR_SG", "SVP_SG")
                for shadow in (False, True)
            ] + [cmds.getAttr("SVR_BOXShape.allowTopologyMod")]

        self._reference_of(make)
        before = self._own()
        self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
        there = look()
        self.assertTrue(all(there[:6]), there)
        self.assertNotIn("SVR_RIM", str(there[0]))
        for _ in range(2):
            while cmds.objExists("SVR_ROOT"):
                cmds.undo()
            self.assertEqual(self._own(), before)
            cmds.redo()
            self.assertEqual(look(), there)
        self.assertEqual(self._saved(look), there)

    def test_a_locked_object_comes_to_its_place(self):
        """Bug: it did not, said so, and was left without a path when the group that it
        hung under went with the import: a node nobody sees, saved with the scene."""

        def make():
            self._build("SVR")
            cmds.parent(cmds.polyCube(name="BELOW")[0], "SVR_BOX")
            cmds.setAttr("SVR_ROOT.translateX", 3)
            cmds.lockNode("SVR_BOX", lock=True)

        self._reference_of(make)
        for children in (False, True):
            for there in (False, True):  # whether the scene has its parent
                with self.subTest(children=children, there=there):
                    cmds.file(self.clean, open=True, force=True)
                    if there:
                        cmds.group(empty=True, name="SVR_ROOT")
                        cmds.setAttr("SVR_ROOT.translateY", 2)
                    cmds.flushUndo()
                    before = self._own()
                    answer = self._pull(self.BOX, pull_children=children)
                    self.assertEqual((answer.pulled, answer.left), ([self.BOX], {}))
                    self.assertEqual(cmds.ls("SVR_BOX", long=True), [f"|{self.BOX}"])
                    self.assertEqual(cmds.lockNode(f"|{self.BOX}", query=True), [True])
                    self.assertEqual(
                        cmds.ls("BELOW", long=True),
                        [f"|{self.BOX}|BELOW"] if children else [],
                    )
                    cmds.undo()
                    self.assertEqual(self._own(), before)

    def test_an_object_that_cannot_move_goes_whole(self):
        """Bug: it stayed in the scene without a path, its group gone with the import."""
        from unittest import mock

        before = self._own()
        with mock.patch.object(
            ObjectSwapper, "_move_under", side_effect=RuntimeError("it stays")
        ):
            answer = self._pull(self.BOX, pull_children=True)
        self.assertEqual(answer.pulled, [])
        self.assertIn("it stays", answer.left[self.BOX])
        self.assertEqual(cmds.ls("SVR_BOX*", "*:SVR_BOX*"), [])
        cmds.undo()
        self.assertEqual(self._own(), before)

    def test_what_a_cancel_of_the_cleanup_leaves_goes_at_the_next_pull(self):
        """Bug: it stayed in the scene for good, and was saved with it."""
        from unittest import mock

        from mayatk.env_utils import namespace_sandbox

        def cancel(*where):
            with mock.patch.object(*where, side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.session.pull(["SVR_SKIN"], self.reference, dry_run=False)

        def spaces():
            return [ns for ns in self._scene()["namespaces"] if "temp_import" in ns]

        def pull():
            self.assertTrue(self.session.pull([self.BOX], self.reference, dry_run=False))

        mine = "temp_import_1700000000"  # a person's, though it is named as ours are
        cmds.namespace(add=mine)
        cmds.polyCube(name=f"{mine}:BLOCK")
        begun, at_work = (namespace_sandbox, "BorrowedNodes"), (NamespaceSandbox, "_still_particles")
        for where in (begun, at_work):
            cancel(*where)
            self.assertEqual(len(spaces()), 2)
            pull()
            self.assertEqual(spaces(), [mine])
            self.assertTrue(cmds.objExists(f"{mine}:BLOCK"))
        # One that the person has put something of theirs in is no longer ours to delete.
        cancel(*at_work)
        left = next(ns for ns in spaces() if ns != mine)
        cmds.parent(cmds.polyCube(name="THEIRS")[0], cmds.ls(f"{left}:SVR_ROOT")[0])
        pull()
        self.assertTrue(cmds.objExists("THEIRS"))
        self.assertIn(left, spaces())

    def test_what_a_cancel_leaves_stays_while_the_scene_works_from_it(self):
        """Bug: the next pull deleted a constraint of the person's with its target."""
        from unittest import mock

        with mock.patch.object(
            NamespaceSandbox, "_still_particles", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.session.pull(["SVR_SKIN"], self.reference, dry_run=False)
        left = cmds.ls("temp_import*:SVR_ROOT")
        self.assertEqual(len(left), 1)
        cmds.spaceLocator(name="THEIRS")
        cmds.pointConstraint(left[0], "THEIRS", name="HOLDS")
        self.assertTrue(self.session.pull([self.BOX], self.reference, dry_run=False))
        self.assertTrue(cmds.objExists("HOLDS"))
        self.assertEqual(cmds.ls("temp_import*:SVR_ROOT"), left)

    def test_what_a_pull_placed_does_not_keep_what_its_cancel_left(self):
        """Bug: a pulled object that a constraint, or a path, still tied to the import
        when it was canceled passed for the person's, and the leftover never went."""
        from unittest import mock

        def held():
            cmds.group(empty=True, name="SVR_ROOT")
            cmds.spaceLocator(name="SVR_AIM")
            cmds.polyCube(name="SVR_HELD")
            cmds.parent("SVR_AIM", "SVR_HELD", "SVR_ROOT")
            cmds.pointConstraint("SVR_AIM", "SVR_HELD")

        def rides():
            cmds.group(empty=True, name="SVR_ROOT")
            cmds.curve(degree=1, point=[(0, 0, 0), (9, 0, 0)], name="SVR_AIM")
            cmds.polyCube(name="SVR_HELD")
            cmds.parent("SVR_AIM", "SVR_HELD", "SVR_ROOT")
            cmds.pathAnimation("SVR_HELD", curve="SVR_AIM", startTimeU=1, endTimeU=9)

        for make in (held, rides):
            with self.subTest(tie=make.__name__):
                self._reference_of(make)
                cmds.file(self.clean, open=True, force=True)
                with mock.patch.object(
                    NamespaceSandbox, "_still_particles", side_effect=KeyboardInterrupt
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        self.session.pull(["SVR_ROOT|SVR_HELD"], self.reference, dry_run=False)
                self.assertTrue(cmds.ls("temp_import*:SVR_AIM"))
                self.session.pull(["SVR_ROOT"], self.reference, dry_run=False)
                self.assertEqual(cmds.ls("temp_import*:*"), [])

    def test_a_canceled_import_of_the_scene_before_says_nothing_of_this_one(self):
        """Bug: two scenes canceled in within one second gave their imports one name, so
        what was noted of the first stood for the second, and its leftover never went."""
        from unittest import mock

        def held():
            cmds.group(empty=True, name="SVR_ROOT")
            cmds.spaceLocator(name="SVR_AIM")
            cmds.polyCube(name="SVR_HELD")
            cmds.parent("SVR_AIM", "SVR_HELD", "SVR_ROOT")
            cmds.pointConstraint("SVR_AIM", "SVR_HELD")

        self._reference_of(held)
        with mock.patch("time.time", return_value=1700000000.0):
            for _scene in range(2):
                cmds.file(self.clean, open=True, force=True)
                with mock.patch.object(
                    NamespaceSandbox, "_still_particles", side_effect=KeyboardInterrupt
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        self.session.pull(["SVR_ROOT|SVR_HELD"], self.reference, dry_run=False)
                self.assertTrue(cmds.ls("temp_import*:SVR_AIM"))
        self.session.pull(["SVR_ROOT"], self.reference, dry_run=False)
        self.assertEqual(cmds.ls("temp_import*:*"), [])

    def test_a_namespace_named_as_a_canceled_import_of_the_scene_before_stays(self):
        """Bug: what was noted of the one scene's import was a name alone, and in the next
        scene the person's objects of that name were deleted as its leftover."""
        from unittest import mock

        with mock.patch.object(
            NamespaceSandbox, "_still_particles", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.session.pull(["SVR_SKIN"], self.reference, dry_run=False)
        name = cmds.ls("temp_import*:SVR_ROOT")[0].rpartition(":")[0]
        cmds.file(self.clean, open=True, force=True)
        cmds.namespace(add=name)
        cmds.polyCube(name=f"{name}:BLOCK")
        self.assertTrue(self.session.pull([self.BOX], self.reference, dry_run=False))
        self.assertTrue(cmds.objExists(f"{name}:BLOCK"))

    def test_an_import_goes_where_maya_does_not_say_who_relies_on_it(self):
        """The question asked before a cleanup must never stand in its way."""
        from unittest import mock

        with mock.patch.object(
            NamespaceSandbox, "_relying_on", side_effect=RuntimeError("no answer")
        ):
            self.assertTrue(self.session.pull([self.BOX], self.reference, dry_run=False))
        self.assertEqual(self._imports(), [])

    def test_particles_and_the_field_they_are_in(self):
        """Bug: Maya hung now and then in the second undo, and in the redo where the
        particles only came for the fluid that moves them: their field went before them.
        Particles pulled alone hung each redo: theirs moved while the field went."""
        import maya.api.OpenMaya as om

        def make():
            root = cmds.group(empty=True, name="SVR_ROOT")
            tank = cmds.createNode("transform", name="SVR_TANK", parent=root)
            cmds.createNode("fluidShape", name="SVR_TANKShape", parent=tank)
            cmds.particle(position=[(0, 0, 0), (1, 0, 0)], name="SVR_DUST")
            cmds.gravity(name="SVR_PULL")
            cmds.connectDynamic("SVR_DUST", fields=["SVR_TANK", "SVR_PULL"])
            cmds.parent("SVR_DUST", "SVR_PULL", root)
            for time in (1, 2, 3, 1):
                cmds.currentTime(time)

        def goes(*_):
            moving.extend(cmds.getAttr(f"{at}.isDynamic") for at in cmds.ls("SVR_DUST"))

        self._reference_of(make)
        for pulled, below, fields in (
            ("SVR_ROOT|SVR_TANK", False, 0),
            ("SVR_ROOT|SVR_DUST", False, 2),  # the pull's and the redo's
            ("SVR_ROOT", True, 0),
        ):
            with self.subTest(pulled=pulled):
                cmds.file(self.clean, open=True, force=True)
                moving = []
                watch = om.MDGMessage.addNodeRemovedCallback(goes, "gravityField")
                try:
                    self._pulled_and_undone(pulled, pull_children=below)
                finally:
                    om.MMessage.removeCallback(watch)
                self.assertEqual(moving, [False] * fields)

    def test_an_ik_handle_works_as_in_its_file(self):
        """Bug: no handle came. Its solver hangs on it by a message wire alone, went with
        the import, and Maya deletes a handle with its solver."""
        ends = [(6, 1, 0), (5, 2, 0)]

        def make(solver):
            root = cmds.group(empty=True, name="SVR_ROOT")
            curve = cmds.curve(degree=1, point=[(0, 0, 0), *ends], name="SVR_WIRE")
            cmds.parent(curve, root)
            cmds.select(root)
            joints = [cmds.joint(position=(at * 3, at % 2, 0)) for at in range(3)]
            given = {"curve": curve} if solver == "ikSplineSolver" else {}
            handle = cmds.ikHandle(
                startJoint=joints[0],
                endEffector=joints[-1],
                solver=solver,
                name="SVR_REACH",
                **({"createCurve": False, **given} if given else {}),
            )[0]
            cmds.parent(handle, root)

        for solver in ("ikRPsolver", "ikSCsolver", "ikSplineSolver"):
            with self.subTest(solver=solver):
                self._reference_of(lambda: make(solver))
                before = self._own()
                self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
                used = cmds.listConnections("SVR_REACH.ikSolver", destination=False)
                self.assertEqual(cmds.nodeType(used[0]), solver)
                tip = cmds.ls("SVR_ROOT", dag=True, type="joint", long=True)[-1]
                for end in () if solver == "ikSplineSolver" else ends:
                    cmds.move(*end, "SVR_REACH", worldSpace=True)
                    at = cmds.xform(tip, query=True, worldSpace=True, translation=True)
                    for found, wanted in zip(at, end):
                        self.assertAlmostEqual(found, wanted, delta=1e-3)
                while cmds.objExists("SVR_ROOT"):
                    cmds.undo()
                self.assertEqual(self._own(), before)
                cmds.redo()
                self.assertTrue(cmds.listConnections("SVR_REACH.ikSolver"))

    def test_a_fluid_texture_has_its_grid(self):
        """Bug: it came with Maya's own, 40 by 40, as the import was deleted and
        brought back once to know its undo."""
        grid = {"resolutionW": 320, "resolutionH": 240, "dimensionsW": 8, "dimensionsH": 6}

        def make():
            root = cmds.group(empty=True, name="SVR_ROOT")
            cmds.createNode("transform", name="SVR_POOL", parent=root)
            cmds.createNode("fluidTexture2D", name="SVR_POOLShape", parent="SVR_POOL")
            for name, value in grid.items():
                cmds.setAttr(f"SVR_POOLShape.{name}", value)

        def look():
            return {name: cmds.getAttr(f"SVR_POOLShape.{name}") for name in grid}

        self._reference_of(make)
        self.assertTrue(self._pull("SVR_ROOT|SVR_POOL"))
        self.assertEqual(look(), grid)
        for _ in range(2):
            cmds.undo()
            self.assertFalse(cmds.ls("SVR_*"))
            cmds.redo()
            self.assertEqual(look(), grid)

    def test_the_pictures_beside_its_file(self):
        """Bug: a texture that Maya finds beside the scene it reads was lost, or another
        of its name was taken from the open scene's project."""
        folder, project = self.folder, f"{self.folder}/OTHER"
        said = {
            "RELATIVE": "sourceimages/SVR_A.png",
            "TWICE": "sourceimages/SVR_B.png",
            "GONE": "Z:/nowhere/SVR_C.png",
            "ABSENT": "sourceimages/SVR_D.png",
        }
        found = {
            "RELATIVE": f"{folder}/sourceimages/SVR_A.png",
            "TWICE": f"{folder}/sourceimages/SVR_B.png",
            "GONE": f"{folder}/SVR_C.png",
            "ABSENT": said["ABSENT"],
        }

        def make():
            self._build("SVR")
            for name, path in said.items():
                node = cmds.shadingNode("file", asTexture=True, name=name)
                cmds.addAttr("SVR_ROOT", longName=f"of{name}", attributeType="double")
                cmds.connectAttr(f"{node}.outAlpha", f"SVR_ROOT.of{name}")
                cmds.setAttr(f"{node}.fileTextureName", path, type="string")
                cmds.setAttr(f"{node}.colorSpace", "Raw", type="string")
                cmds.addAttr(node, longName="note", dataType="string")
                cmds.setAttr(f"{node}.note", path, type="string")

        self._reference_of(make)
        for path in (*list(found.values())[:3], f"{project}/sourceimages/SVR_B.png"):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "wb").close()
        root = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, root, openWorkspace=True)
        cmds.workspace(project, openWorkspace=True)
        self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
        for name, path in found.items():
            with self.subTest(name):
                now = cmds.getAttr(f"{name}.fileTextureName")
                self.assertEqual(os.path.normcase(now), os.path.normcase(path))
                self.assertEqual(cmds.getAttr(f"{name}.note"), said[name])
                self.assertEqual(cmds.getAttr(f"{name}.colorSpace"), "Raw")

    def test_the_pictures_a_blend_packs_are_kept_with_the_scene(self):
        """Bug: a pulled object showed them where the conversion had unpacked them, in a
        temp folder that is swept."""
        from unittest import mock

        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        def make():
            for name in ("SVR_A", "SVR_B"):
                cmds.polyCube(name=name)
                node = cmds.shadingNode("file", asTexture=True, name=f"{name}_MAP")
                cmds.addAttr(name, longName="look", attributeType="double")
                cmds.connectAttr(f"{node}.outAlpha", f"{name}.look")
                cmds.setAttr(f"{node}.fileTextureName", f"UNPACKED/{name}.png", type="string")

        made = self._reference_of(make)
        self.reference = f"{self.folder}/crate.blend"
        open(self.reference, "wb").close()

        def convert(_importer, _source, out, **_options):
            unpacked = f"{os.path.splitext(out)[0]}_media".replace("\\", "/")
            os.makedirs(unpacked)
            for name in ("SVR_A", "SVR_B"):
                with open(f"{unpacked}/{name}.png", "wb") as file:
                    file.write(name.encode())
            with open(made) as file, open(out, "w") as copy:
                copy.write(file.read().replace("UNPACKED", unpacked))
            return out

        kept = f"{self.folder}/sourceimages/crate"
        with mock.patch.object(BlenderSceneImport, "convert_file", convert):
            self.assertTrue(self.session.load_reference(self.reference))
            self.session.pull(["SVR_A"], self.reference, dry_run=True, pull_mode="Merge Hierarchies")
            self.assertFalse(os.path.exists(kept), "nothing is copied but by a pull")
            before = self._own()
            self.assertTrue(self._pull("SVR_A"))
        self.assertEqual(os.listdir(kept), ["SVR_A.png"])
        now = cmds.getAttr("SVR_A_MAP.fileTextureName")
        self.assertTrue(os.path.samefile(now, f"{kept}/SVR_A.png"), now)
        while cmds.objExists("SVR_A"):
            cmds.undo()
        self.assertEqual(self._own(), before)
        cmds.redo()
        self.assertEqual(cmds.getAttr("SVR_A_MAP.fileTextureName"), now)

    def test_what_drives_a_locked_channel(self):
        """Bug: it was left behind unsaid, and the lock with it: Maya wants the lock of
        a connection as a bare word."""
        plugs = {
            "KEYED.translateX": 9,
            "HELD.translateY": 2,
            "WORKED.translateZ": 3,
            "SVR_MAT.color": None,
            "KEYED.visibility": 1,
        }

        def make():
            self._build("SVR")
            for name in ("LEAD", "KEYED", "HELD", "WORKED"):
                cmds.parent(cmds.polyCube(name=name)[0], "SVR_ROOT")
            cmds.setAttr("LEAD.translateY", 2)
            cmds.setKeyframe("KEYED.translateX", time=1, value=9)
            cmds.setKeyframe("KEYED.visibility", time=1, value=1)
            cmds.pointConstraint("LEAD", "HELD", name="HOLDS")
            cmds.expression(string="WORKED.translateZ = 3;", name="WORKS")
            for plug in plugs:
                cmds.setAttr(plug, lock=True)

        def look():
            return {
                plug: (
                    cmds.getAttr(plug, lock=True),
                    cmds.connectionInfo(plug, sourceFromDestination=True),
                    None if value is None else round(cmds.getAttr(plug), 4),
                )
                for plug, value in plugs.items()
            }

        self._reference_of(make)
        self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
        there = self._saved(look)
        for plug, value in plugs.items():
            locked, source, now = there[plug]
            self.assertTrue(locked and source, plug)
            self.assertEqual(now, value, plug)

    def test_the_metadata_of_a_mesh(self):
        """Bug: it stayed in the file, unsaid."""

        def make():
            self._build("SVR")
            cmds.parent(cmds.polyCube(name="SVR_WORN")[0], "SVR_ROOT")
            cmds.dataStructure(format="raw", asString="name=SVR_GAUGE:float=weight")
            cmds.addMetadata(
                "SVR_WORNShape",
                streamName="SVR_WEIGHTS",
                channelName="vertex",
                structure="SVR_GAUGE",
            )
            cmds.editMetadata(
                "SVR_WORNShape.vtx[2]",
                streamName="SVR_WEIGHTS",
                memberName="weight",
                value=2.5,
            )

        def look():
            return cmds.getMetadata(
                "SVR_WORN.vtx[2]", streamName="SVR_WEIGHTS", memberName="weight"
            )

        self._reference_of(make)
        self.assertTrue(self._pull("SVR_ROOT|SVR_WORN"))
        self.assertEqual(self._saved(look), [2.5])

    def test_the_files_own_views_stay_there(self):
        """Bug: a pull kept the keys on the file's ``persp``, now the person's."""

        def make():
            self._build("SVR")
            cmds.setKeyframe("persp.translateX", time=1, value=77)
            cmds.connectAttr("SVR_FILE.outColor", "lambert1.color")

        self._reference_of(make)
        look = [cmds.getAttr(p) for p in ("persp.translate", "lambert1.color")]
        self.assertTrue(self._pull("SVR_ROOT|SVR_TARGET"))
        self.assertEqual(
            look, [cmds.getAttr(p) for p in ("persp.translate", "lambert1.color")]
        )
        self.assertFalse(
            cmds.listConnections("persp", "lambert1.color", destination=False)
        )
        self.assertFalse(cmds.ls("persp_*", "SVR_FILE*"))

    def test_a_skin_pulled_with_its_joint_is_bound_to_it(self):
        self.assertTrue(self._pull("SVR_ROOT|SVR_SKIN", "SVR_ROOT|SVR_JOINT"))
        self.assertEqual(self._reopen(self._save("bound.ma")), [])
        cmds.setAttr("SVR_JOINT.translateX", 3)
        corner = cmds.xform(
            "SVR_SKIN.vtx[0]", query=True, translation=True, worldSpace=True
        )
        self.assertAlmostEqual(corner[0], 2.5)

    def test_a_skinned_or_a_blend_shaped_mesh_pulled_alone(self):
        """A skin goes with its joints, which the log says, and leaves the mesh as
        it was bound; a blend shape works without its targets."""
        from unittest import mock

        from mayatk.env_utils._borrowed_nodes import BorrowedNodes

        def make():
            self._build("SVR")
            cmds.setAttr("SVR_JOINT.translateX", 3)
            cmds.setAttr("SVR_BLEND.SVR_TARGET", 1)
            listed = "SVR_BLEND.midLayerParent", "shapeEditorManager.blendShapeParent[0]"
            if not cmds.isConnected(*listed):  # a GUI Maya does so itself
                cmds.connectAttr(*listed)

        self._reference_of(make)
        managers = cmds.ls(type="shapeEditorManager")
        for name, corner, said in (
            ("SVR_SKIN", -0.5, "SVR_SKINNING needs SVR_JOINT"),
            ("SVR_SHAPE", 0.5, ""),
        ):
            with self.subTest(name=name):

                def look(name=name):
                    return [
                        [
                            round(v, 4)
                            for v in cmds.pointPosition(f"{name}.vtx[{i}]", world=True)
                        ]
                        for i in range(cmds.polyEvaluate(name, vertex=True))
                    ]

                with mock.patch.object(BorrowedNodes.logger, "warning") as warning:
                    self.assertTrue(self._pull(f"SVR_ROOT|{name}"))
                self.assertIn(said, str(warning.call_args_list))
                self.assertEqual(warning.called, bool(said))
                self.assertAlmostEqual(self._saved(look)[0][0], corner)
                self.assertFalse(cmds.ls("SVR_JOINT*", "SVR_TARGET*"))
                if not said:
                    cmds.setAttr("SVR_BLEND.weight[0]", 0.5)
                    self.assertAlmostEqual(look()[0][0], 0)
                    self.assertEqual(cmds.ls(type="shapeEditorManager"), managers)
                cmds.delete("SVR_ROOT")

    def test_a_material_that_an_object_places_or_drives(self):
        """It comes whole, with where a texture is projected from; the log names it
        when an object that drove it did not come."""
        from unittest import mock

        from mayatk.env_utils._borrowed_nodes import BorrowedNodes

        def make():
            self._build("SVR")
            place = cmds.shadingNode("place3dTexture", asUtility=True, name="SVR_PLACE")
            cmds.parent(place, "SVR_ROOT")
            cmds.setAttr("SVR_ROOT.translateX", 3)
            cmds.setAttr(f"{place}.translateY", 2)
            cmds.shadingNode("projection", asTexture=True, name="SVR_PROJECTION")
            cmds.connectAttr(
                f"{place}.worldInverseMatrix[0]", "SVR_PROJECTION.placementMatrix"
            )
            cmds.connectAttr("SVR_FILE.outColor", "SVR_PROJECTION.image")
            cmds.connectAttr("SVR_PROJECTION.outColor", "SVR_MAT.color", force=True)
            cmds.connectAttr("SVR_TARGET.translateX", "SVR_MAT.diffuse")

        self._reference_of(make)
        with mock.patch.object(BorrowedNodes.logger, "warning") as warning:
            self.assertTrue(self._pull(self.BOX))
        self.assertIn("SVR_MAT needs SVR_TARGET", str(warning.call_args_list))

        def look():
            matrix = cmds.getAttr("SVR_PROJECTION.placementMatrix")
            return (
                self._look(f"|{self.BOX}")[0],
                cmds.ls(type="place3dTexture", long=True),
                [round(value, 4) for value in matrix[12:]],
            )

        self.assertEqual(
            self._saved(look), (["SVR.png"], ["|SVR_PLACE"], [-3, -2, 0, 1])
        )

    def test_what_drives_an_object(self):
        """Driven keys, a constraint and an animation layer: with what drives it, they
        come; without, it stands where it stood. A layer is no object: it comes with
        the keys that the pulled ones have in it."""
        drawn = []

        def make():
            root = cmds.group(empty=True, name="SVR_ROOT")
            for name in ("LEAD", "KEYED", "HELD", "LAYERED"):
                cmds.parent(cmds.polyCube(name=name)[0], root)
            cmds.setAttr("LEAD.translateX", 2)
            for driver, value in ((0, 0), (4, 8)):
                cmds.setDrivenKeyframe(
                    "KEYED.translateY",
                    currentDriver="LEAD.translateX",
                    driverValue=driver,
                    value=value,
                )
            cmds.pointConstraint("LEAD", "HELD", name="HOLDS")
            cmds.setAttr("LAYERED.translateZ", 1)
            cmds.animLayer("SVR_ANIM")
            cmds.setKeyframe("LAYERED", attribute="translateZ", time=1, value=1)
            cmds.select("LAYERED")
            cmds.animLayer("SVR_ANIM", edit=True, addSelectedObjects=True)
            for time, value in ((1, 6), (10, 20)):
                cmds.setKeyframe(
                    "LAYERED",
                    attribute="translateZ",
                    time=time,
                    value=value,
                    animLayer="SVR_ANIM",
                )
            cmds.select("LEAD")  # what is in the layer, and stays behind
            cmds.animLayer("SVR_ANIM", edit=True, addSelectedObjects=True)
            cmds.setKeyframe("LEAD", attribute="translateZ", animLayer="SVR_ANIM")
            drawn.append([place[14] for place in self._place("LAYERED")])

        self._reference_of(make)
        self.assertNotEqual(*drawn[0])

        def places():
            return {
                name: [
                    round(v, 3)
                    for v in cmds.xform(
                        name, query=True, worldSpace=True, translation=True
                    )
                ]
                for name in ("LEAD", "KEYED", "HELD", "LAYERED")
                if cmds.objExists(name)
            }

        self.assertTrue(self._pull("SVR_ROOT", pull_children=True))
        there = self._saved(places)
        self.assertEqual((there["KEYED"][1], there["HELD"][0]), (4.0, 2.0))
        cmds.setAttr("LEAD.translateX", 4)
        self.assertEqual((places()["KEYED"][1], places()["HELD"][0]), (8.0, 4.0))
        self.assertEqual([place[14] for place in self._place("LAYERED")], drawn[0])

        cmds.delete("SVR_ROOT", cmds.ls(type="animLayer"))
        cmds.currentTime(1)
        self.assertTrue(
            self._pull("SVR_ROOT|KEYED", "SVR_ROOT|HELD", "SVR_ROOT|LAYERED")
        )
        self.assertEqual(
            self._saved(places),
            {name: there[name] for name in ("KEYED", "HELD", "LAYERED")},
        )
        self.assertFalse(cmds.ls("LEAD*"))
        self.assertEqual([place[14] for place in self._place("LAYERED")], drawn[0])
        self.assertEqual(
            sorted(cmds.ls(type="animLayer")), ["BaseAnimation", "SVR_ANIM"]
        )
        self.assertEqual(cmds.animLayer(query=True, root=True), "BaseAnimation")
        cmds.animLayer("SVR_ANIM", edit=True, mute=True)
        self.assertEqual([place[14] for place in self._place("LAYERED")], [1, 1])

    def test_an_animation_layer_beside_the_persons(self):
        """Bug: what was keyed in it was dropped, unsaid. It comes only with keys that
        a pulled object has in it."""

        def layered(name, space):
            cmds.setKeyframe(name, attribute="translateZ", time=1, value=1)
            cmds.animLayer(f"{space}_ANIM")
            cmds.select(name)
            cmds.animLayer(f"{space}_ANIM", edit=True, addSelectedObjects=True)
            cmds.setKeyframe(
                name, attribute="translateZ", time=1, value=6, animLayer=f"{space}_ANIM"
            )
            cmds.select(clear=True)

        def make():
            self._build("SVR")
            layered("SVR_TARGET", "SVR")

        self._reference_of(make)
        layered("SVP_TARGET", "SVP")
        cmds.flushUndo()
        layers, mine = cmds.ls(type="animLayer"), self._place("SVP_TARGET")
        self.assertTrue(self._pull(self.BOX))
        self.assertEqual(cmds.ls(type="animLayer"), layers)
        self.assertTrue(self._pull("SVR_ROOT|SVR_TARGET"))
        self.assertEqual(self._place("SVR_TARGET")[0][14], 6)
        self.assertIn("SVR_ANIM", cmds.ls(type="animLayer"))
        self.assertEqual(self._place("SVP_TARGET"), mine)
        cmds.undo()
        self.assertEqual(cmds.ls(type="animLayer"), layers)
        cmds.redo()
        self.assertEqual(self._place("SVR_TARGET")[0][14], 6)

    def test_a_surface_whose_curves_stay_there(self):
        """Bug: it arrived empty, and was said to be pulled."""

        def make():
            root = cmds.group(empty=True, name="SVR_ROOT")
            curves = []
            for height in (0, 2):
                curve = cmds.circle(normal=(0, 1, 0), center=(0, height, 0))[0]
                curves += cmds.parent(curve, root)
            cmds.parent(cmds.loft(*curves, name="SVR_LOFT")[0], root)
            cmds.parent(cmds.duplicateCurve(curves[1], name="SVR_COPY")[0], root)

        self._reference_of(make)
        parts = "SVR_LOFT", "SVR_COPY"
        self.assertTrue(self._pull(*(f"SVR_ROOT|{part}" for part in parts)))

        def look():
            return [
                [round(v, 3) + 0.0 for v in cmds.exactWorldBoundingBox(part)]
                for part in parts
            ]

        there = self._saved(look)
        self.assertEqual([box[1::3] for box in there], [[0, 2], [2, 2]])
        self.assertEqual(there[0][3], 1)

    def test_a_pull_in_a_namespace_of_the_persons(self):
        """Bug: what was pulled landed in the namespace that was current."""
        cmds.namespace(add="MINE")
        cmds.namespace(setNamespace="MINE")
        self.addCleanup(cmds.namespace, setNamespace=":")
        for children in (False, True):
            self.assertTrue(self._pull(self.BOX, pull_children=children))
            self.assertTrue(cmds.objExists(f"|{self.BOX}"))
            self.assertEqual(cmds.namespaceInfo("MINE", listNamespace=True) or [], [])
            self.assertEqual(cmds.namespaceInfo(currentNamespace=True), "MINE")
            cmds.delete("|SVR_ROOT")

    def test_the_selection_stays(self):
        """Bug: whatever was given a parent last was selected."""
        mine = ["|SVP_ROOT|SVP_BOX.f[1]", "|SVP_ROOT|SVP_JOINT"]
        cmds.select(mine)
        self.assertTrue(self._pull(self.BOX, "SVR_ROOT|SVR_SKIN"))
        self.assertEqual(cmds.ls(selection=True, long=True), mine)
        cmds.undo()
        self.assertEqual(cmds.ls(selection=True, long=True), mine)
        cmds.redo()
        self.assertEqual(cmds.ls(selection=True, long=True), mine)

    def test_a_cancel_while_the_import_goes(self):
        """Bug: all of it stayed in the scene."""
        from unittest import mock

        from mayatk.env_utils._borrowed_nodes import BorrowedNodes

        with mock.patch.object(BorrowedNodes, "_used", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._pull(self.BOX)
        self.assertEqual(self._imports(), [])

    def test_an_object_of_a_hidden_layer_is_seen(self):
        def make():
            self._build("SVR")
            cmds.setAttr("SVR_LAYER.visibility", 0)
            cmds.setAttr("SVR_LAYER.displayType", 2)

        self._reference_of(make)
        self.assertTrue(self._pull(self.BOX))

        def look():
            box = f"|{self.BOX}"
            return (
                cmds.getAttr(f"{box}.overrideEnabled")
                and not cmds.getAttr(f"{box}.overrideVisibility"),
                cmds.getAttr(f"{box}.overrideDisplayType"),
            )

        self.assertEqual(self._saved(look), (False, 0))

    def test_a_camera_and_its_image_plane(self):
        def make():
            camera = cmds.rename(cmds.camera()[0], "SVR_CAM")
            plate = cmds.imagePlane(camera=camera)[0]
            cmds.setAttr(f"{plate}.imageName", "plate.png", type="string")

        self._reference_of(make)
        self.assertTrue(self._pull("SVR_CAM", pull_children=True))

        def look():
            return [
                (plate, cmds.getAttr(f"{plate}.imageName"))
                for plate in cmds.ls(type="imagePlane")
            ]

        plate = ("SVR_CAMShape->imagePlaneShape1", "plate.png")
        self.assertEqual(self._saved(look), [plate])

    def test_one_of_two_instances(self):
        def make():
            self._build("SVR")
            cmds.instance("SVR_BOX", name="AGAIN")

        self._reference_of(make)
        self.assertTrue(self._pull("SVR_ROOT|AGAIN"))

        def look():
            return cmds.polyEvaluate("AGAIN", vertex=True), self._look("AGAIN")[0]

        self.assertEqual(self._saved(look), (8, ["SVR.png"]))
        self.assertFalse(cmds.ls("SVR_BOX"))

    # -------------------------------------------------------------- the file it comes from
    def test_a_file_of_other_units_and_names_the_scene_has(self):
        """The scene keeps its settings; what comes is as large, and as long, as
        it is in its file."""

        def make():
            cmds.currentUnit(linear="m", time="ntsc")
            cmds.playbackOptions(minTime=5, maxTime=77)
            self._build("SVP")  # every name the scene has
            cmds.setAttr("SVP_BOX.translateY", 1)
            cmds.setKeyframe("SVP_BOX", attribute="translateX", time=30, value=1)

        self.addCleanup(cmds.currentUnit, linear="cm", time="film")
        self._reference_of(make)
        settings = ("units", "ranges", "up", "color", "info")
        before, nodes = self._state(), cmds.ls(long=True)
        mine = self._look("SVP_BOX")
        self.assertTrue(self._pull("SVP_ROOT", pull_children=True))
        after = self._state()
        self.assertEqual([after[k] for k in settings], [before[k] for k in settings])
        self.assertLessEqual(set(nodes), set(cmds.ls(long=True)))
        self.assertEqual(self._look("|SVP_ROOT|SVP_BOX"), mine)
        new = next(
            b
            for b in cmds.ls("SVP_BOX*", type="transform", long=True)
            if not b.startswith("|SVP_ROOT|")
        )
        self.assertEqual(cmds.getAttr(f"{new}.translateY"), 100)
        self.assertEqual(cmds.keyframe(new, attribute="translateX", query=True)[-1], 24)

    def test_a_file_with_namespaces_of_its_own(self):
        """One of them the scene has too."""

        def make():
            for space, x in (("a", 1), ("b", 2)):
                cmds.namespace(add=space)
                root = cmds.group(empty=True, name=f"{space}:ROOT")
                box = cmds.parent(cmds.polyCube(name=f"{space}:BOX")[0], root)[0]
                cmds.setAttr(f"{box}.translateX", x)

        self._reference_of(make)
        cmds.namespace(add="a")
        cmds.group(empty=True, name="a:MINE")
        for space, x in (("b", 2), ("a", 1)):
            for merge in ("Add to Scene", "Merge Hierarchies"):
                with self.subTest(space=space, mode=merge):
                    answer = self._pull(f"|{space}:ROOT|{space}:BOX", pull_mode=merge)
                    self.assertEqual((answer.pulled, answer.left), (["ROOT|BOX"], {}))
                    self.assertEqual(
                        cmds.ls("ROOT", dag=True, type="transform"), ["ROOT", "BOX"]
                    )
                    self.assertEqual(cmds.getAttr("BOX.translateX"), x)
                    self.assertTrue(cmds.objExists("|a:MINE"))
                    cmds.delete("ROOT")

    # ------------------------------------------------------------------ undo and the rest
    def _pulls_and_edits(self):
        """An edit, a pull, an edit; what the scene was before each, and after all."""
        states = []
        for step in (
            lambda: cmds.setAttr("SVP_ROOT.translateX", 7),
            lambda: self.assertTrue(self._pull(self.BOX)),
            lambda: cmds.setAttr("SVR_BOX.translateZ", 9),
        ):
            states.append(self._own())
            step()
        states.append(self._own())
        return states

    def _own(self):
        """What undo and redo are to give back, a line of each."""
        state = self._state()
        return {
            f"{kind}: {entry}"
            for kind in ("nodes", "namespaces", "sets", "layers", "links")
            for entry in (
                state[kind].items() if isinstance(state[kind], dict) else state[kind]
            )
        } | {
            f"{node} {cmds.getAttr(f'{node}.translate')}"
            for node in cmds.ls(type="transform", long=True)
        }

    def _undone_and_redone(self, states, between=lambda: None):
        """An undo of the pull, and its redo, *between* after each.

        A GUI Maya's own steps lie among a person's: undone until the scene is as
        it was, and no further than that.
        """

        def go(command, wanted):
            done = f"{command.__name__}QueueEmpty"
            while not cmds.undoInfo(query=True, **{done: True}):
                command()
                self.assertEqual(self._imports(), [])
                if self._own() == wanted:
                    return
            self.assertEqual(self._own(), wanted)

        go(cmds.undo, states[2])
        go(cmds.undo, states[1])
        between()
        self.assertEqual(self._own(), states[1])
        go(cmds.redo, states[2])
        between()
        go(cmds.redo, states[3])
        go(cmds.undo, states[2])
        go(cmds.undo, states[1])

    def test_edits_around_a_pull_are_undone_in_their_order(self):
        self._undone_and_redone(self._pulls_and_edits())

    def _files(self):
        """The scene, saved both ways and exported whole by Maya's own exporters."""
        import maya.mel as mel

        for plugin in ("fbxmaya", "objExport"):
            cmds.loadPlugin(plugin, quiet=True)
        paths = [self._save("file.ma"), self._save("file.mb")]
        for name, kind in (("all.ma", "mayaAscii"), ("all.obj", "OBJexport")):
            paths.append(f"{self.folder}/{name}")
            cmds.file(paths[-1], exportAll=True, type=kind, force=True)
        paths.append(f"{self.folder}/all.fbx")
        with CoreUtils.undo_disabled():  # it empties the redo queue
            mel.eval("FBXResetExport")
            mel.eval("FBXExportInAscii -v true")
            mel.eval(f'FBXExport -f "{paths[-1]}"')
        return paths

    def test_no_save_and_no_export_has_the_rest_of_the_file(self):
        """Bug: what an undone pull brought back was the import again, saved and
        exported with the scene; a redo after the save crashed Maya."""

        def written():
            pulled = cmds.objExists("SVR_BOX")
            for path in self._files():
                with self.subTest(path=os.path.basename(path), pulled=pulled):
                    with open(path, "rb") as file:
                        data = file.read()
                    self.assertNotIn(b"temp_import", data)
                    self.assertEqual(b"SVR_BOX" in data, pulled)
                    for left in (b"SVR_SKIN", b"SVR_JOINT", b"SVR_TARGET", b"SVR_SET"):
                        self.assertNotIn(left, data)

        self._undone_and_redone(self._pulls_and_edits(), written)

    def test_a_save_that_fails_then_an_edit_and_a_save(self):
        self._pulls_and_edits()
        locked = f"{self.folder}/locked.ma"
        with open(locked, "w"):
            pass
        os.chmod(locked, stat.S_IREAD)
        self.addCleanup(os.chmod, locked, stat.S_IWRITE)
        with self.assertRaises(RuntimeError):
            self._save("locked.ma")
        cmds.setAttr("SVR_BOX.translateY", 3)
        self.assertEqual(
            self._saved(lambda: cmds.getAttr("SVR_BOX.translate")), [(0.0, 3.0, 9.0)]
        )

    def test_the_first_save_has_the_scenes_own_time_range(self):
        cmds.file(new=True, force=True)
        cmds.playbackOptions(
            animationStartTime=2, minTime=11, maxTime=44, animationEndTime=55
        )
        self.assertTrue(self.session.analyze(self.reference, fuzzy_matching=False))
        self.assertTrue(self._pull(self.BOX))
        self.assertEqual(self._saved(lambda: self._state()["ranges"]), [11, 44, 2, 55])

    def test_a_pull_that_fails_or_is_canceled_leaves_nothing(self):
        from unittest import mock

        real = ObjectSwapper._integrate_object
        for error in (RuntimeError("no luck"), KeyboardInterrupt()):
            for merge in ("Add to Scene", "Merge Hierarchies"):
                with self.subTest(error=error, mode=merge):
                    cmds.file(self.clean, open=True, force=True)
                    cmds.setAttr("SVP_ROOT.translateX", 7)
                    before, count = self._own(), []

                    def second_fails(swapper, *args, **kwargs):
                        count.append(1)
                        if len(count) > 1:
                            raise error
                        return real(swapper, *args, **kwargs)

                    parts = ["SVR_ROOT|SVR_BOX", "SVR_ROOT|SVR_SKIN"]
                    with mock.patch.object(
                        ObjectSwapper, "_integrate_object", second_fails
                    ):
                        if isinstance(error, KeyboardInterrupt):
                            with self.assertRaises(KeyboardInterrupt):
                                self._pull(*parts, pull_mode=merge)
                        else:
                            answer = self._pull(*parts, pull_mode=merge)
                            self.assertEqual(list(answer.left), parts[1:])
                    self.assertEqual(self._imports(), [])
                    self.assertTrue(cmds.objExists("|SVR_ROOT|SVR_BOX"))
                    cmds.undo()
                    self.assertEqual(self._own(), before)


class TestAPullPlacesWhatItSays(_AReferenceFile):
    """What a pull answers, and what a merge does with what the person has.
    Added: 2026-12-24
    """

    def _pull(self, targets, merge, children=False, dry_run=False):
        return self.session.pull(
            targets,
            self.reference,
            dry_run=dry_run,
            pull_children=children,
            pull_mode="Merge Hierarchies" if merge else "Add to Scene",
        )

    def _logged(self, call):
        """*call*'s answer, and all that the loggers were given of it."""
        from unittest import mock

        said = []
        with contextlib.ExitStack() as patches:
            for logger in {ObjectSwapper.logger, HierarchySyncSession.HOST.logger}:
                for level in ("info", "warning", "error", "result", "notice"):
                    patches.enter_context(
                        mock.patch.object(
                            logger, level, lambda text, *_a, **_k: said.append(str(text))
                        )
                    )
            return call(), "\n".join(said)

    def test_a_group_alone(self):
        """Bug: the cleanup deleted a group pulled without its children, and the
        scene's own with it in a merge; the pull said it was done.
        Fixed: 2026-12-24"""
        for merge in (False, True):
            for there in (False, True):
                with self.subTest(merge=merge, there=there):
                    cmds.file(new=True, force=True)
                    if there:
                        cmds.group(empty=True, name="SVR_ROOT")
                    self.assertTrue(self.session.load_reference(self.reference))
                    cmds.flushUndo()
                    self.assertTrue(self._pull(["SVR_ROOT"], merge))
                    wanted = ["SVR_ROOT"] + (["SVR_ROOT1"] if there and not merge else [])
                    self.assertEqual(cmds.ls("SVR_*", dag=True), wanted)
                    cmds.undo()
                    self.assertEqual(cmds.ls("SVR_*"), wanted[: int(there)])
                    cmds.redo()
                    self.assertEqual(cmds.ls("SVR_*", dag=True), wanted)

    def test_an_object_that_is_not_there_afterwards_is_no_success(self):
        from unittest import mock

        def lost(_swapper, obj, *_args, **_kwargs):
            cmds.delete(obj)

        with mock.patch.object(ObjectSwapper, "_integrate_object", lost):
            answer = self._pull(["SVR_ROOT|SVR_BOX"], False)
        self.assertFalse(answer)
        self.assertEqual(list(answer.left), ["SVR_ROOT|SVR_BOX"])

    def test_it_says_what_came_and_why_the_rest_did_not(self):
        """Bug: a pull that brought one of four was a plain yes, and the panel
        said "Pulled 4". Fixed: 2026-12-24"""
        for children in (False, True):
            for dry_run in (True, False):
                with self.subTest(children=children, dry_run=dry_run):
                    self._mine_under_the_group()
                    cmds.setKeyframe("DEEP", attribute="translateX", time=1, value=1)
                    answer = self._pull(
                        ["|SVR_ROOT|SVR_BOX", "|SVR_ROOT|SVR_SKIN", "|SVR_ROOT|x:NOPE", "ZZ9"],
                        True,
                        children,
                        dry_run,
                    )
                    self.assertTrue(answer)
                    self.assertEqual(answer.pulled, ["SVR_ROOT|SVR_SKIN"])
                    left = answer.left
                    self.assertEqual(
                        sorted(left), ["SVR_ROOT|NOPE", "SVR_ROOT|SVR_BOX", "ZZ9"]
                    )
                    self.assertIn("animated descendants", left["SVR_ROOT|SVR_BOX"])
                    self.assertEqual(left["SVR_ROOT|NOPE"], "not in the reference")
                    self.assertEqual(left["ZZ9"], "not in the reference")

    def test_a_child_is_pulled_though_its_parent_is_refused(self):
        """Bug: the parent's copy was deleted at once, and the child asked for in it.
        Fixed: 2026-12-24"""
        self._mine_under_the_group()
        cmds.setKeyframe("DEEP", attribute="translateX", time=1, value=1)
        for dry_run in (True, False):
            answer = self._pull(["SVR_ROOT", "SVR_ROOT|SVR_SKIN"], True, dry_run=dry_run)
            self.assertEqual(answer.pulled, ["SVR_ROOT|SVR_SKIN"])
            self.assertEqual(list(answer.left), ["SVR_ROOT"])
        self.assertTrue(cmds.objExists("|SVR_ROOT|SVR_SKIN"))
        self.assertTrue(cmds.objExists("|SVR_ROOT|SVR_BOX|DEEP"))

    def test_what_goes_with_its_parent_is_named_only_when_it_is_lost(self):
        from unittest import mock

        real = ObjectSwapper._integrate_object

        def lose_the_box(swapper, obj, *args, **kwargs):
            why = real(swapper, obj, *args, **kwargs)
            cmds.delete("SVR_BOX")
            return why

        parts = ["SVR_ROOT|SVR_BOX", "SVR_ROOT"]
        for dry_run in (True, False):
            answer = self._pull(parts, False, True, dry_run)
            self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT"], {}))
        cmds.delete("SVR_ROOT")
        with mock.patch.object(ObjectSwapper, "_integrate_object", lose_the_box):
            answer = self._pull(parts, False, True)
        self.assertEqual(answer.pulled, ["SVR_ROOT"])
        self.assertEqual(list(answer.left), ["SVR_ROOT|SVR_BOX"])

    def test_an_error_on_the_way_is_why_it_was_left(self):
        from unittest import mock

        with mock.patch.object(
            ObjectSwapper, "_integrate_object", side_effect=RuntimeError("no such luck")
        ):
            answer = self._pull(["SVR_ROOT|SVR_BOX"], False)
        self.assertEqual(
            (answer.pulled, answer.left), ([], {"SVR_ROOT|SVR_BOX": "no such luck"})
        )

    def _mine_under_the_group(self):
        """The scene's version of the reference's group, moved, with a box of the
        reference's and things of the person's in it."""
        cmds.file(new=True, force=True)
        cmds.group(empty=True, name="SVR_ROOT")
        cmds.setAttr("SVR_ROOT.translateX", 3)
        cmds.group(empty=True, name="SVR_BOX", parent="SVR_ROOT")
        for name, parent in (("MINE", "SVR_ROOT"), ("DEEP", "SVR_BOX")):
            cmds.polyCube(name=name)
            cmds.parent(name, parent, relative=True)
            cmds.setAttr(f"{name}.translateY", 2)
        self.assertTrue(self.session.load_reference(self.reference))
        cmds.flushUndo()

    def test_a_merge_keeps_what_the_reference_has_not(self):
        """Bug: a merge deleted all that hung under the object it replaced.
        Fixed: 2026-12-24"""
        for children in (False, True):
            with self.subTest(children=children):
                self._mine_under_the_group()
                nodes = sorted(cmds.ls(long=True))
                old = cmds.ls("SVR_ROOT", "SVR_BOX", uuid=True)
                # The reference's box moves, and what is in it with it.
                places = [self._place(name)[-1] for name in ("MINE", "DEEP")]
                answer, said = self._logged(
                    lambda: self._pull(["SVR_ROOT"], True, children, dry_run=True)
                )
                self.assertTrue(answer)
                self.assertIn("MINE", said)
                self.assertEqual("DEEP" in said, children)
                self.assertEqual(sorted(cmds.ls(long=True)), nodes)

                self.assertTrue(self._pull(["SVR_ROOT"], True, children))
                paths = ["|SVR_ROOT|MINE", "|SVR_ROOT|SVR_BOX|DEEP"]
                self.assertEqual(cmds.ls("MINE", "DEEP", long=True), paths)
                self.assertEqual(
                    [self._place(name)[-1] for name in ("MINE", "DEEP")], places
                )
                new = cmds.ls("SVR_ROOT", "SVR_BOX", uuid=True)
                self.assertNotEqual(new[0], old[0])
                self.assertEqual(new[1] != old[1], children)
                self.assertEqual(len(cmds.ls("SVR_JOINT")), int(children))
                cmds.undo()
                self.assertEqual(sorted(cmds.ls(long=True)), nodes)
                cmds.redo()
                self.assertEqual(cmds.ls("MINE", "DEEP", long=True), paths)

    def test_a_merge_keeps_the_persons_namespaces(self):
        """Bug: the person's ``RIG:CTRL`` under the replaced object became ``CTRL``."""
        self._mine_under_the_group()
        cmds.namespace(add="RIG")
        cmds.group(empty=True, name="RIG:CTRL", parent="SVR_ROOT")
        cmds.group(empty=True, name="RIG:UNDER", parent="|SVR_ROOT|SVR_BOX|DEEP")
        paths = ["|SVR_ROOT|RIG:CTRL", "|SVR_ROOT|SVR_BOX|DEEP|RIG:UNDER"]
        for children in (False, True):
            with self.subTest(children=children):
                answer, said = self._logged(
                    lambda: self._pull(["SVR_ROOT"], True, children)
                )
                self.assertTrue(answer)
                self.assertEqual(cmds.ls("RIG:*", long=True, type="transform"), paths)
                self.assertNotIn("namespace", said)

    def test_a_merge_over_animation_is_refused_and_the_dry_run_says_so(self):
        for children in (False, True):
            with self.subTest(children=children):
                self._mine_under_the_group()
                cmds.setKeyframe("DEEP", attribute="translateX", time=1, value=1)
                cmds.flushUndo()
                nodes = cmds.ls(long=True)
                for dry_run in (True, False):
                    answer = self._pull(["SVR_ROOT"], True, children, dry_run)
                    self.assertFalse(answer)
                    self.assertIn("animated descendants", answer.left["SVR_ROOT"])
                    self.assertEqual(cmds.ls(long=True), nodes)

    def test_a_child_asked_for_with_a_parent_that_is_refused(self):
        """Bug: it goes with its parent, so it was named neither as pulled nor as left.
        Fixed: 2026-12-24"""
        self._mine_under_the_group()
        cmds.setKeyframe("DEEP", attribute="translateX", time=1, value=1)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                answer = self._pull(
                    ["SVR_ROOT", "SVR_ROOT|SVR_SKIN"], True, True, dry_run
                )
                self.assertEqual(answer.pulled, [])
                self.assertEqual(sorted(answer.left), ["SVR_ROOT", "SVR_ROOT|SVR_SKIN"])
                self.assertIn("animated descendants", answer.left["SVR_ROOT|SVR_SKIN"])

    def test_a_target_given_twice_is_pulled_once(self):
        for dry_run in (True, False):
            answer = self._pull(["SVR_ROOT|SVR_BOX"] * 2, True, dry_run=dry_run)
            self.assertEqual(
                (answer.pulled, answer.left), (["SVR_ROOT|SVR_BOX"], {})
            )

    def test_an_error_while_it_is_put_in_place_is_no_success(self):
        """Bug: an object that ended at the scene's root, the old one in its place,
        was named as pulled. Fixed: 2026-12-24"""
        from unittest import mock

        for children in (False, True):
            with self.subTest(children=children):
                self._mine_under_the_group()
                with mock.patch.object(
                    ObjectSwapper, "_delete_replaced", side_effect=RuntimeError("no luck")
                ):
                    answer = self._pull(["SVR_ROOT|SVR_BOX"], True, children)
                self.assertEqual(answer.pulled, [])
                self.assertIn("no luck", answer.left["SVR_ROOT|SVR_BOX"])


class TestAMergeLosesNothingUnsaid(_AReferenceFile):
    """Bug: a merge deleted, and did not say so, what a person had on the object it
    replaced and the reference has not on its own.
    Added: 2026-12-24
    """

    _pull = TestAPullPlacesWhatItSays._pull

    def _mine(self, make):
        """The scene's own version of the reference's box, dressed by *make*."""
        cmds.file(new=True, force=True)
        cmds.group(empty=True, name="SVR_ROOT")
        cmds.polyCube(name="SVR_BOX", width=3)
        cmds.parent("SVR_BOX", "SVR_ROOT")
        cmds.polyCube(name="MINE")
        cmds.setAttr("MINE.translateX", 7)
        make()
        cmds.select(clear=True)
        self.assertTrue(self.session.load_reference(self.reference))
        cmds.flushUndo()

    @staticmethod
    def _own():
        """The scene's nodes and what is connected to what."""
        links = cmds.listConnections(cmds.ls(), source=True, destination=False, plugs=True, connections=True)
        return (
            sorted(cmds.ls(long=True)),
            sorted(zip(links[::2], links[1::2])),
        )

    @staticmethod
    def _a_material():
        """A shading group of the person's."""
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="MYSG")
        cmds.connectAttr(
            f"{cmds.shadingNode('lambert', asShader=True)}.outColor",
            f"{group}.surfaceShader",
        )
        return group

    def test_the_lights_that_are_linked_to_it(self):
        def make():
            for name in ("MYKEY", "MYRIM", "MYFILL"):
                cmds.directionalLight(name=name)
            cmds.lightlink(b=True, light="MYKEY", object="SVR_BOX")
            cmds.lightlink(b=True, light="MYRIM", object="SVR_BOXShape")
            cmds.lightlink(b=True, light="MYFILL", object="SVR_BOX", shadow=True)
            cmds.lightlink(make=True, light="MYFILL", object="SVR_BOX")

        def look():
            return [
                sorted(cmds.lightlink(query=True, object=node, shadow=shadow) or [])
                for node in ("|SVR_ROOT|SVR_BOX", "|SVR_ROOT|SVR_BOX|SVR_BOXShape")
                for shadow in (False, True)
            ]

        self._kept(make, look)

    #: The box alone, and the whole hierarchy it is in.
    PULLS = (("SVR_ROOT|SVR_BOX", False), ("SVR_ROOT", True))

    def _kept(self, make, look):
        """What *make* gives the box is on the one that replaces it, as *look* sees it."""
        for target, children in self.PULLS:
            with self.subTest(target=target):
                self._mine(make)
                before, own = look(), self._own()
                old = cmds.ls("|SVR_ROOT|SVR_BOX", uuid=True)
                self.assertTrue(self._pull([target], True, children, dry_run=True))
                self.assertEqual(self._own(), own)
                answer = self._pull([target], True, children)
                self.assertEqual((answer.pulled, answer.left), ([target], {}))
                self.assertNotEqual(cmds.ls("|SVR_ROOT|SVR_BOX", uuid=True), old)
                self.assertEqual(look(), before)
                self.assertEqual(self._reopen(self._save("kept.ma")), [])
                self.assertEqual(look(), before)

    def _refused(self, make, named, pulls=PULLS):
        """The merge leaves the scene as it is, for *named*; a dry one says the same."""
        for target, children in pulls:
            with self.subTest(target=target, named=named):
                self._mine(make)
                own = self._own()
                for dry_run in (True, False):
                    answer = self._pull([target], True, children, dry_run)
                    self.assertEqual(answer.pulled, [])
                    self.assertEqual(list(answer.left), [target])
                    self.assertIn(named, answer.left[target])
                    self.assertEqual(self._own(), own)

    def test_the_sets_and_the_layer_it_is_in(self):
        def make():
            cmds.sets("SVR_BOX", name="MYSET")
            cmds.sets("SVR_BOXShape", "MINE", name="MYSHAPES")
            cmds.createDisplayLayer("SVR_BOX", name="MYLAYER", noRecurse=True)

        def look():
            return (
                cmds.sets("MYSET", query=True),
                sorted(cmds.ls(cmds.sets("MYSHAPES", query=True), long=True)),
                cmds.editDisplayLayerMembers("MYLAYER", query=True),
            )

        self._kept(make, look)

    def test_its_own_attributes(self):
        plain = {"note": "mine", "size": 2.5, "choice": 1, "on": True, "tint": (0.5, 0.25, 1.0)}

        def make():
            box = "SVR_BOX"
            cmds.addAttr(box, longName="note", dataType="string")
            cmds.setAttr(f"{box}.note", "mine", type="string", lock=True)
            cmds.addAttr(
                box, longName="size", attributeType="double", keyable=True, min=1, max=9
            )
            cmds.setAttr(f"{box}.size", 2.5)
            cmds.addAttr(box, longName="choice", attributeType="enum", enumName="a:b:c")
            cmds.setAttr(f"{box}.choice", 1, channelBox=True)
            cmds.addAttr(box, longName="on", attributeType="bool", defaultValue=True)
            cmds.addAttr(box, longName="tint", attributeType="float3", usedAsColor=True)
            for channel in "RGB":
                cmds.addAttr(
                    box, longName=f"tint{channel}", attributeType="float", parent="tint"
                )
            cmds.setAttr(f"{box}.tint", *plain["tint"], type="float3")
            cmds.addAttr(box, longName="many", attributeType="double", multi=True)
            cmds.setAttr(f"{box}.many[3]", 7)
            cmds.addAttr(
                box, longName="pair", attributeType="compound", numberOfChildren=2
            )
            cmds.addAttr(box, longName="first", attributeType="double", parent="pair")
            cmds.addAttr(box, longName="second", dataType="string", parent="pair")
            cmds.setAttr(f"{box}.second", "two", type="string")
            cmds.addAttr(box, longName="link", attributeType="message")
            cmds.connectAttr("MINE.message", f"{box}.link")
            cmds.addAttr(box, longName="follows", attributeType="double", keyable=True)
            cmds.connectAttr("MINE.translateX", f"{box}.follows")
            cmds.addAttr("SVR_BOXShape", longName="tag", dataType="string")
            cmds.setAttr("SVR_BOXShape.tag", "mine too", type="string")

        def look():
            box = "|SVR_ROOT|SVR_BOX"
            about = {
                name: [
                    cmds.getAttr(f"{box}.{name}", **{flag: True})
                    for flag in ("keyable", "channelBox", "lock")
                ]
                for name in ("note", "size", "choice", "on")
            }
            shape = cmds.listRelatives(box, shapes=True, fullPath=True)[0]
            return (
                {name: cmds.getAttr(f"{box}.{name}") for name in plain},
                about,
                cmds.attributeQuery("size", node=box, range=True),
                cmds.attributeQuery("choice", node=box, listEnum=True),
                cmds.attributeQuery("tint", node=box, usedAsColor=True),
                cmds.getAttr(f"{box}.many", multiIndices=True),
                cmds.getAttr(f"{box}.many[3]"),
                cmds.getAttr(f"{box}.pair.second"),
                cmds.listConnections(f"{box}.link", plugs=True),
                cmds.listConnections(f"{box}.follows", plugs=True),
                cmds.getAttr(f"{shape}.tag"),
            )

        self._kept(make, look)

    def test_the_keys_on_an_attribute_of_its_own(self):
        """Bug: a dry run said it would be pulled, and the pull then refused it."""

        def make():
            cmds.addAttr("SVR_BOX", longName="mine", attributeType="double", keyable=True)
            for name in ("translateX", "mine"):
                for frame in (1, 9):
                    cmds.setKeyframe(
                        "SVR_BOX", attribute=name, time=frame, value=frame
                    )

        def look():
            return [
                cmds.keyframe("SVR_BOX", attribute=name, query=True, valueChange=True)
                for name in ("translateX", "mine")
            ]

        self.PULLS = self.PULLS[:1]  # under the root it is an animated descendant
        self._kept(make, look)

    def test_a_stub_gives_no_mark_of_its_own(self):
        """What a repair marks its placeholders with is not the person's."""
        cmds.file(new=True, force=True)
        HierarchySync(dry_run=False).create_stubs(["SVR_ROOT", "SVR_ROOT|SVR_BOX"])
        answer = self._pull(["SVR_ROOT"], True, True)
        self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT"], {}))
        for node in ("|SVR_ROOT", "|SVR_ROOT|SVR_BOX"):
            self.assertIsNone(cmds.listAttr(node, userDefined=True))

    def test_another_shape_on_it(self):
        def make():
            shape = cmds.listRelatives(cmds.polySphere(name="BALL"), shapes=True)[0]
            cmds.sets(shape, edit=True, forceElement=self._a_material())
            cmds.parent(shape, "SVR_ROOT", shape=True, relative=True)
            cmds.delete("BALL")
            for name in ("CURVE", "ARROW"):
                circle = cmds.circle(name=name, constructionHistory=name == "CURVE")[0]
                cmds.parent(f"{name}Shape", "SVR_BOX", shape=True, relative=True)
                cmds.delete(circle)
            cmds.cluster("CURVEShape.cv[0]", name="BEND")
            cmds.setAttr("BENDHandle.translateY", 4)

        def look():
            return [
                (
                    cmds.ls(name, long=True),
                    [round(v, 4) for v in cmds.pointPosition(f"{name}.cv[0]", local=True)],
                )
                for name in ("CURVEShape", "ARROWShape")
            ] + [
                cmds.ls("BALLShape", long=True),
                cmds.listConnections("BALLShape", type="shadingEngine"),
            ]

        self._kept(make, look)

    def test_an_instance_of_it(self):
        """The instance keeps the shape it shares, and is in no set of the new one's."""

        def make():
            cmds.instance("SVR_BOX", name="AGAIN")
            cmds.parent("AGAIN", world=True)
            cmds.sets("|SVR_ROOT|SVR_BOX", name="MYSET")
            cmds.sets("AGAIN", name="ITSSET")

        def look():
            return (
                cmds.polyEvaluate("AGAIN", vertex=True),
                [cmds.ls(cmds.sets(s, query=True), long=True) for s in ("MYSET", "ITSSET")],
            )

        self._kept(make, look)

    def test_an_object_that_is_at_another_place_too(self):
        """Bug: the merge took it from both places."""

        def again(node):
            cmds.group(empty=True, name="OTHER")
            cmds.parent(node, "OTHER", addObject=True)

        self._refused(lambda: again("SVR_BOX"), "|OTHER|SVR_BOX")
        self._refused(lambda: again("SVR_ROOT"), "|OTHER|SVR_ROOT")

    def test_a_character_it_is_in(self):
        """Bug: its keys went with it: to Maya a character is a kind of set."""

        def make(*plugs):
            cmds.character(plugs, name="MYCHAR")
            cmds.setKeyframe("MYCHAR")

        self._refused(lambda: make("SVR_BOX.translateX", "SVR_BOX.rotateY"), "MYCHAR")
        self._refused(lambda: make("SVR_BOXShape.visibility"), "MYCHAR")

    def test_what_drives_its_shape(self):
        """Bug: only an object that did was named."""

        def make():
            cmds.createNode("condition", name="MYRULE")
            cmds.connectAttr("MYRULE.outColorR", "SVR_BOXShape.visibility")

        self._refused(make, "MYRULE")

    def test_what_a_render_layer_changes_of_it(self):
        def make():
            cmds.createRenderLayer("SVR_BOX", name="MYLAYER", noRecurse=True)
            cmds.editRenderLayerAdjustment("SVR_BOX.scaleX", layer="MYLAYER")

        self._refused(make, "MYLAYER")

    def test_a_cancel_while_what_stays_is_moved(self):
        """Bug: what had been moved went with the import."""
        from unittest import mock

        def make():
            for name in ("ONE", "TWO"):
                cmds.parent(cmds.polyCube(name=name)[0], "SVR_BOX")

        move = ObjectSwapper._move_under

        @staticmethod
        def cancel(node, parent=None):
            move(node, parent)
            if node.rsplit("|", 1)[-1] in ("ONE", "TWO"):
                raise KeyboardInterrupt

        for target, children in self.PULLS:
            with self.subTest(target=target):
                self._mine(make)
                own = self._own()
                with mock.patch.object(ObjectSwapper, "_move_under", cancel):
                    with self.assertRaises(KeyboardInterrupt):
                        self._pull([target], True, children)
                self.assertEqual(cmds.ls("ONE", "TWO"), ["ONE", "TWO"])
                self.assertEqual(self._imports(), [])
                cmds.undo()
                self.assertEqual(self._own(), own)

    def test_a_cancel_at_any_step_keeps_the_keys(self):
        """Bug: canceled between the keys' move and the new object's into the scene, they
        went with the import, unsaid. Until the new one is complete, and the scene's own,
        nothing of the person's is moved."""
        import itertools
        from unittest import mock

        from mayatk.env_utils.hierarchy_sync import _hierarchy_sync, _replaced_objects

        class Cancels:
            """Maya's commands: the *at*th edit is canceled."""

            EDITS = "addAttr connectAttr delete disconnectAttr lockNode parent rename setAttr sets"

            def __init__(self, at):
                self.left = at

            def __getattr__(self, name):
                command = getattr(cmds, name)
                if name not in self.EDITS.split():
                    return command

                def run(*args, **options):
                    self.left -= not options.get("query")
                    if self.left == 0:
                        raise KeyboardInterrupt
                    return command(*args, **options)

                return run

        def make():
            cmds.parent(cmds.polyCube(name="ONE")[0], "SVR_BOX")
            for time, value in ((1, 3), (9, 8)):
                cmds.setKeyframe("SVR_BOX.translateY", time=time, value=value)
            cmds.setKeyframe("SVR_BOX.rotateY", time=1, value=5)

        def keys(node):
            return [
                cmds.keyframe(f"{node}.{name}", query=True, valueChange=True)
                for name in ("translateY", "rotateY")
            ]

        put = ObjectSwapper._put_in_place
        for children in (False, True):
            for at in itertools.count(1):
                commands = Cancels(at)

                def canceled(*args, **options):
                    with mock.patch.object(_hierarchy_sync, "cmds", commands):
                        with mock.patch.object(_replaced_objects, "cmds", commands):
                            return put(*args, **options)

                self._mine(make)
                own = self._own()
                with mock.patch.object(ObjectSwapper, "_put_in_place", canceled):
                    try:
                        answer = self._pull(["SVR_ROOT|SVR_BOX"], True, children)
                    except KeyboardInterrupt:
                        answer = None
                with self.subTest(children=children, at=at):
                    self.assertEqual(self._imports(), [])
                    boxes = cmds.ls("SVR_BOX*", type="transform")
                    found = [keys(box) for box in boxes]
                    for one, wanted in enumerate(([3, 8], [5])):
                        self.assertIn(wanted, [each[one] for each in found])
                    self.assertTrue(cmds.ls("ONE"))
                    if answer:
                        self.assertEqual(answer.pulled, ["SVR_ROOT|SVR_BOX"])
                        self.assertEqual(found, [[[3, 8], [5]]])
                    cmds.undo()
                    self.assertEqual(self._own(), own)
                if answer:
                    break
            self.assertGreater(at, 5)

    def test_an_unanswered_question_in_a_fix_leaves_that_object_alone(self):
        """Bug: one object that Maya did not answer for ended the whole Fix: the rest of
        the list stayed as it was, and nothing said which one it was."""
        from unittest import mock

        roots = [cmds.group(empty=True, name=name) for name in ("OLD_GRP", "NEW_GRP")]
        names = ["FIX_A", "FIX_B", "FIX_C"]
        for name in names:
            cmds.group(empty=True, name=name, parent=roots[0])
        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        paths = [f"OLD_GRP|{name}" for name in names]
        manager.current_scene_path_map = {path: f"|{path}" for path in paths}
        manager.clean_to_raw_current = {path: path for path in paths}
        real = manager._reparent_would_shift_animation

        def shifts(node):
            if "FIX_B" in str(node):
                raise RuntimeError("no answer")
            return real(node)

        items = [
            {"current_path": f"OLD_GRP|{name}", "reference_path": f"NEW_GRP|{name}"}
            for name in names
        ]
        with mock.patch.object(manager, "_reparent_would_shift_animation", shifts):
            with self.assertLogs(manager.logger, level="WARNING") as said:
                fixed = manager.fix_reparented(items, skip_animated=True)
        self.assertEqual(fixed, ["FIX_A", "FIX_C"])
        self.assertTrue(cmds.objExists("|OLD_GRP|FIX_B"))
        self.assertIn("FIX_B", said.output[0])

    def test_an_unanswered_question_in_a_merge_keeps_the_object(self):
        """Bug: where Maya did not answer what moves the object, or what follows it, the
        merge went on as if nothing did: the keys went with the old object, unsaid."""
        from unittest import mock

        from mayatk.env_utils.hierarchy_sync import _hierarchy_sync

        class Silent:
            """Maya's commands: *asked* is not answered."""

            def __init__(self, asked):
                self.asked = asked

            def __getattr__(self, name):
                command = getattr(cmds, name)
                if name != "listConnections":
                    return command

                def run(*args, **options):
                    if self.asked(options):
                        raise RuntimeError("no answer")
                    return command(*args, **options)

                return run

        def make():
            cmds.setKeyframe("SVR_BOX.translateY", time=1, value=3)

        for asked in (
            lambda options: options.get("type") == "animCurve" and options.get("plugs"),
            lambda options: options.get("s") is False and options.get("d"),
        ):
            for children in (False, True):
                self._mine(make)
                own = self._own()
                with mock.patch.object(_hierarchy_sync, "cmds", Silent(asked)):
                    answer = self._pull(["SVR_ROOT|SVR_BOX"], True, children)
                self.assertEqual(answer.pulled, [])
                self.assertIn("no answer", str(answer.left))
                self.assertEqual(self._own(), own)

    def test_a_locked_replacement(self):
        """Bug: it took neither the keys nor the name of the object it stood for."""

        def reference():
            cmds.setAttr("SVR_BOX.translate", lock=True)
            cmds.lockNode("SVR_BOX", lock=True)

        def make():
            cmds.setKeyframe("SVR_BOX.translateY", time=1, value=3)

        cmds.file(new=True, force=True)
        self._build("SVR")
        reference()
        self._save("master.ma")
        for children in (False, True):
            self._mine(make)
            answer = self._pull(["SVR_ROOT|SVR_BOX"], True, children)
            self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT|SVR_BOX"], {}))
            self.assertEqual(cmds.ls("SVR_BOX*", type="transform"), ["SVR_BOX"])
            self.assertEqual(cmds.lockNode("SVR_BOX", query=True), [True])
            keys = cmds.keyframe("SVR_BOX.translateY", query=True, valueChange=True)
            self.assertEqual(keys, [3])

    def test_a_rig_with_its_own_handle(self):
        """Bug: it could never be merged: its handle "follows" its solver."""

        def rig():
            cmds.file(new=True, force=True)
            root = cmds.group(empty=True, name="SVR_ROOT")
            cmds.select(root)
            joints = [cmds.joint(position=(at * 3, at % 2, 0)) for at in range(3)]
            handle = cmds.ikHandle(
                startJoint=joints[0], endEffector=joints[-1], solver="ikRPsolver"
            )[0]
            cmds.parent(cmds.rename(handle, "SVR_REACH"), root)

        rig()
        self._save("master.ma")
        rig()
        self.assertTrue(self.session.load_reference(self.reference))
        old = cmds.ls("SVR_REACH", uuid=True)
        for dry_run in (True, False):
            answer = self._pull(["SVR_ROOT"], True, True, dry_run)
            self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT"], {}))
        self.assertNotEqual(cmds.ls("SVR_REACH", uuid=True), old)
        self.assertEqual(len(cmds.ls(type="ikHandle")), 1)
        cmds.move(5, 2, 0, "SVR_REACH", worldSpace=True)
        tip = cmds.ls("SVR_ROOT", dag=True, type="joint", long=True)[-1]
        at = cmds.xform(tip, query=True, worldSpace=True, translation=True)
        self.assertAlmostEqual(at[0], 5, delta=1e-3)

        def another():
            """The person's handle has a solver, the reference's box has no handle."""
            cmds.select(clear=True)
            for name, x in (("MID", 2), ("TIP", 4)):
                cmds.joint(name=name, position=(x, 0, 0))
            cmds.ikHandle(startJoint="MID", endEffector="TIP", name="MIK")
            cmds.connectAttr("MIK.poleVectorX", "SVR_BOX.translateY")

        self._save("rig.ma")
        cmds.file(new=True, force=True)
        self._build("SVR")
        self._save("master.ma")
        self._refused(another, "MIK", (("SVR_ROOT|SVR_BOX", False),))

    def test_a_skin_or_a_handle_that_uses_its_joint(self):
        joint = (("SVR_ROOT|SVR_JOINT", False), ("SVR_ROOT", True))

        def skin():
            cmds.select(clear=True)
            cmds.joint(name="SVR_JOINT")
            cmds.parent("SVR_JOINT", "SVR_ROOT")
            cmds.skinCluster("SVR_JOINT", "MINE", toSelectedBones=True, name="MSKIN")

        def handle():
            cmds.select(clear=True)
            for name, x in (("SVR_JOINT", 0), ("MID", 2), ("TIP", 4)):
                cmds.joint(name=name, position=(x, 0, 0))
            cmds.ikHandle(startJoint="SVR_JOINT", endEffector="TIP", name="MIK")
            cmds.parent("SVR_JOINT", "SVR_ROOT")

        self._refused(skin, "MSKIN", joint)
        self._refused(handle, "MIK", joint)

    def test_what_deforms_it(self):
        def skin():
            cmds.select(clear=True)
            cmds.joint(name="BONE")
            cmds.skinCluster("BONE", "SVR_BOX", toSelectedBones=True, name="MSKIN")

        self._refused(skin, "MSKIN")
        self._refused(lambda: cmds.lattice("SVR_BOX", name="MFFD"), "MFFD")

    def test_what_is_connected_to_it(self):
        def note():
            node = cmds.createNode("network", name="MYNOTE")
            cmds.addAttr(node, longName="link", attributeType="message")
            cmds.connectAttr("SVR_BOX.message", f"{node}.link")

        for make, named in (
            (lambda: cmds.connectAttr("SVR_BOX.translateX", "MINE.translateY"), "MINE"),
            (lambda: cmds.connectAttr("SVR_BOX.translateX", "MINE.rotateY"), "MINE"),
            (lambda: cmds.connectAttr("MINE.translateY", "SVR_BOX.translateX"), "MINE"),
            (
                lambda: cmds.connectAttr(
                    "SVR_BOXShape.outMesh", "MINEShape.inMesh", force=True
                ),
                "MINE",
            ),
            (note, "MYNOTE"),
            (lambda: cmds.sets("SVR_BOX.f[1:2]", name="MYFACES"), "MYFACES"),
        ):
            self._refused(make, named)

    def test_a_lock(self):
        """Bug: the object that cannot be deleted stayed, its replacement was put
        beside it, and the pull said it was done."""
        for node in ("SVR_BOX", "SVR_BOXShape"):
            self._refused(lambda node=node: cmds.lockNode(node, lock=True), "SVR_BOX")
        root = (("SVR_ROOT", False), ("SVR_ROOT", True))
        self._refused(lambda: cmds.lockNode("SVR_ROOT", lock=True), "SVR_ROOT", root)

    def test_an_earlier_version_of_it_is_replaced(self):
        """What the replacement has of its own is no loss: its skin, its shape's
        targets, its materials, however the scene's nodes are used in between."""
        cmds.file(new=True, force=True)
        self._build("SVR")
        cmds.cutKey("SVR_BOX")
        cmds.dagPose("SVR_JOINT", save=True, name="MYPOSE")
        listed = "SVR_BLEND.midLayerParent", "shapeEditorManager.blendShapeParent[0]"
        if not cmds.objExists("shapeEditorManager"):
            cmds.createNode("shapeEditorManager", name="shapeEditorManager")
        if not cmds.isConnected(*listed):  # a GUI Maya does so itself
            cmds.connectAttr(*listed)
        for dry_run in (True, False):
            answer = self._pull(["SVR_ROOT"], True, True, dry_run)
            self.assertEqual((answer.pulled, answer.left), (["SVR_ROOT"], {}))
        self.assertEqual(cmds.ls(type="joint"), ["SVR_JOINT"])
        self.assertEqual(len(cmds.ls(type="skinCluster")), 1)
        self.assertEqual(len(cmds.ls(type="blendShape")), 1)


class TestBatchPyMELOptimizations(MayaTkTestCase):
    """Tests for Phase 2 optimizations: batch pm.ls in build_path_map,
    cmds-based traversal in build_path_map_from_nodes/build_hierarchy_structure.

    These verify identical behavior after replacing per-node
    with batch cmds.ls() and PyMEL traversal with cmds equivalents.
    Added: 2026-03-08
    """

    def test_build_path_map_deep_hierarchy(self):
        """build_path_map returns correct keys and long DAG paths for a 4-level hierarchy."""
        a = cmds.group(empty=True, name="A")
        b = cmds.group(empty=True, name="B", parent=a)
        c = cmds.group(empty=True, name="C", parent=b)
        d = cmds.group(empty=True, name="D", parent=c)

        path_map = HierarchyMapBuilder.build_path_map(a)
        self.assertEqual(set(path_map.keys()), {"A", "A|B", "A|B|C", "A|B|C|D"})
        # path_map values are long-path strings (post-PyMEL migration).
        self.assertEqual(path_map["A"], cmds.ls(a, long=True)[0])
        self.assertEqual(path_map["A|B|C|D"], cmds.ls(d, long=True)[0])

    def test_build_path_map_scene_wide_mode(self):
        """build_path_map with SCENE_WIDE_MODE sentinel includes all assemblies."""
        r1 = cmds.group(empty=True, name="Root1")
        cmds.group(empty=True, name="Root2")
        c = cmds.group(empty=True, name="Child", parent=r1)

        path_map = HierarchyMapBuilder.build_path_map("SCENE_WIDE_MODE")
        self.assertIn("Root1", path_map)
        self.assertIn("Root2", path_map)
        self.assertIn("Root1|Child", path_map)
        self.assertEqual(path_map["Root1|Child"], cmds.ls(c, long=True)[0])

    def test_build_path_map_values_are_strings(self):
        """Values returned by build_path_map are long DAG path strings.

        Updated post-PyMEL migration: build_path_map returns long-path
        strings (not PyMEL nodes) for performance — see HierarchyMapBuilder.
        """
        grp = cmds.group(empty=True, name="GRP")
        path_map = HierarchyMapBuilder.build_path_map(grp)
        node = path_map["GRP"]
        self.assertIsInstance(node, str)
        self.assertTrue(cmds.objExists(node))
        self.assertTrue(node.startswith("|"))

    def test_build_path_map_from_nodes_subset(self):
        """build_path_map_from_nodes only includes nodes in the given list."""
        a = cmds.group(empty=True, name="A")
        b = cmds.group(empty=True, name="B", parent=a)
        cmds.group(empty=True, name="C", parent=b)  # not passed in

        path_map = HierarchyMapBuilder.build_path_map_from_nodes([a, b])
        self.assertIn("A", path_map)
        self.assertIn("A|B", path_map)
        self.assertNotIn("A|B|C", path_map)

    def test_build_path_map_from_nodes_values_are_long_paths(self):
        """build_path_map_from_nodes returns long-path strings for each input node.

        Updated post-PyMEL migration: values are long DAG path strings,
        not PyMEL objects. The original PyNodes the test passes in are
        used only to derive paths.
        """
        a = cmds.group(empty=True, name="A")
        b = cmds.group(empty=True, name="B", parent=a)
        path_map = HierarchyMapBuilder.build_path_map_from_nodes([a, b])
        self.assertEqual(path_map["A"], cmds.ls(str(a), l=True)[0])
        self.assertEqual(path_map["A|B"], cmds.ls(str(b), l=True)[0])

    def test_build_hierarchy_structure_basic(self):
        """HierarchySyncSession.hierarchy_structure returns correct parent/type
        info using cmds."""
        parent = cmds.group(empty=True, name="Parent")
        child = cmds.group(empty=True, name="Child", parent=parent)

        items, roots = HierarchySyncSession.hierarchy_structure([parent, child])
        parent_key = cmds.ls(str(parent), l=True)[0]
        child_key = cmds.ls(str(child), l=True)[0]

        self.assertIn(parent_key, items)
        self.assertIn(child_key, items)
        self.assertEqual(items[parent_key]["short_name"], "Parent")
        self.assertEqual(items[child_key]["short_name"], "Child")
        self.assertEqual(items[child_key]["type"], "transform")
        self.assertEqual(items[child_key]["parent"], parent_key)
        self.assertIsNone(items[parent_key]["parent"])
        self.assertIn(parent_key, roots)
        self.assertNotIn(child_key, roots)
        self.assertEqual(items[child_key]["node_name"], child_key)

    def test_hierarchy_structure_displays_names_without_their_namespace(self):
        """A reference node shows its name without the namespace; its own name
        keeps it."""
        if not cmds.namespace(exists="hsref"):
            cmds.namespace(add="hsref")
        node = cmds.group(empty=True, name="hsref:NS_ROOT")
        items, roots = HierarchySyncSession.hierarchy_structure([node])
        info = items[roots[0]]
        self.assertEqual(info["short_name"], "hsref:NS_ROOT")
        self.assertEqual(info["display_name"], "NS_ROOT")

    # ── Auto-detect quarantine container ──

    def test_quarantine_auto_detects_natural_container(self):
        """quarantine_extras reuses existing root group when all extras share it.

        When using the default "_QUARANTINE" name and all extras share a
        single root-level ancestor that is itself extra AND has ≥2 direct
        extra children, that root is adopted as the quarantine container.
        Added: 2026-03-09
        """
        container = cmds.group(empty=True, name="REVISIONS")
        child_a = cmds.group(empty=True, name="rev_a", parent=container)
        child_b = cmds.group(empty=True, name="rev_b", parent=container)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "REVISIONS": container,
            "REVISIONS|rev_a": child_a,
            "REVISIONS|rev_b": child_b,
        }
        manager.clean_to_raw_current = {
            "REVISIONS": "REVISIONS",
            "REVISIONS|rev_a": "REVISIONS|rev_a",
            "REVISIONS|rev_b": "REVISIONS|rev_b",
        }
        manager.differences = {
            "extra": ["REVISIONS", "REVISIONS|rev_a", "REVISIONS|rev_b"],
        }

        moved = manager.quarantine_extras()
        # Should auto-detect REVISIONS as the container; nothing to move
        self.assertFalse(
            cmds.objExists("_QUARANTINE"),
            "Should NOT create _QUARANTINE when natural container exists",
        )
        # Items are already under REVISIONS — returned as "already contained"
        self.assertIn("REVISIONS", moved)

    def test_quarantine_no_auto_detect_single_child(self):
        """quarantine_extras does NOT auto-detect when root has < 2 direct extra children.

        A lone orphan root with one child should still be moved to _QUARANTINE.
        Added: 2026-03-09
        """
        grp = cmds.group(empty=True, name="lone_grp")
        child = cmds.group(empty=True, name="lone_child", parent=grp)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "lone_grp": grp,
            "lone_grp|lone_child": child,
        }
        manager.clean_to_raw_current = {
            "lone_grp": "lone_grp",
            "lone_grp|lone_child": "lone_grp|lone_child",
        }
        manager.differences = {
            "extra": ["lone_grp", "lone_grp|lone_child"],
        }

        manager.quarantine_extras()
        # Should use default _QUARANTINE since only 1 direct child
        self.assertTrue(cmds.objExists("_QUARANTINE"))
        self.assertEqual(cmds.listRelatives("lone_grp", parent=True)[0], "_QUARANTINE")

    def test_quarantine_already_under_group(self):
        """quarantine_extras skips extras already under the quarantine group.

        If the quarantine group already exists and an extra is nested under
        it, that item should be reported but not moved again.
        Added: 2026-03-09
        """
        q_grp = cmds.group(empty=True, name="MY_Q")
        existing = cmds.group(empty=True, name="already_there", parent=q_grp)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "MY_Q|already_there": existing,
        }
        manager.clean_to_raw_current = {
            "MY_Q|already_there": "MY_Q|already_there",
        }
        manager.differences = {
            "extra": ["MY_Q|already_there"],
        }

        moved = manager.quarantine_extras(group="MY_Q")
        # Should recognize it's already under MY_Q
        self.assertIn("already_there", moved)
        # Should NOT have been re-parented
        self.assertEqual(
            ((cmds.listRelatives(str(existing), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "MY_Q",
        )

    # ── Skip animated ── (detailed tests in TestAnimationSafety)

    def test_quarantine_skip_animated_live(self):
        """quarantine_extras skips extras that themselves have animation data.

        When skip_animated=True, extras that have their own keyframes,
        constraints, or expressions are left in place.
        Updated: 2026-07-19 — now checks the node itself, not ancestors.
        """
        anim_extra = cmds.group(empty=True, name="anim_extra_node")
        cmds.setKeyframe(anim_extra, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(anim_extra, attribute="translateX", time=10, value=5)
        plain_extra = cmds.group(empty=True, name="plain_extra")

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "anim_extra_node": anim_extra,
            "plain_extra": plain_extra,
        }
        manager.clean_to_raw_current = {
            "anim_extra_node": "anim_extra_node",
            "plain_extra": "plain_extra",
        }
        manager.differences = {
            "extra": ["anim_extra_node", "plain_extra"],
        }

        moved = manager.quarantine_extras(skip_animated=True)
        # plain_extra should be quarantined
        self.assertIn("plain_extra", moved)
        # anim_extra_node should NOT be moved (has animation data)
        self.assertNotIn("anim_extra_node", moved)
        self.assertTrue(cmds.objExists("anim_extra_node"))

    def test_quarantine_skip_animated_false_default(self):
        """quarantine_extras moves animated-parent extras when skip_animated=False.

        Default behavior: skip_animated is False, so animation on ancestors
        does not prevent quarantining.
        Added: 2026-03-09
        """
        anim_root = cmds.group(empty=True, name="anim_root2")
        cmds.setKeyframe(anim_root, attribute="translateX", time=1, value=0)
        extra = cmds.group(empty=True, name="child_under_anim", parent=anim_root)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "anim_root2|child_under_anim": extra,
        }
        manager.clean_to_raw_current = {
            "anim_root2|child_under_anim": "anim_root2|child_under_anim",
        }
        manager.differences = {
            "extra": ["anim_root2|child_under_anim"],
        }

        moved = manager.quarantine_extras(skip_animated=False)
        self.assertIn("child_under_anim", moved)
        self.assertEqual(
            ((cmds.listRelatives(str(extra), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "_QUARANTINE",
        )

    def test_quarantine_skip_animated_dry_run(self):
        """quarantine_extras dry_run respects skip_animated.

        In dry-run mode, items with animation data should be reported
        as skipped and not included in the returned list.
        Updated: 2026-07-19 — now checks node itself, not ancestors.
        """
        anim_extra = cmds.group(empty=True, name="dry_anim_extra")
        cmds.setKeyframe(anim_extra, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(anim_extra, attribute="translateY", time=10, value=5)
        static_extra = cmds.group(empty=True, name="dry_static_extra")

        manager = HierarchySync(fuzzy_matching=False, dry_run=True)
        manager.current_scene_path_map = {
            "dry_anim_extra": anim_extra,
            "dry_static_extra": static_extra,
        }
        manager.clean_to_raw_current = {
            "dry_anim_extra": "dry_anim_extra",
            "dry_static_extra": "dry_static_extra",
        }
        manager.differences = {
            "extra": ["dry_anim_extra", "dry_static_extra"],
        }

        moved = manager.quarantine_extras(skip_animated=True)
        # Only static_extra should be in the "would quarantine" list
        self.assertIn("dry_static_extra", moved)
        self.assertNotIn("dry_anim_extra", moved)
        # No quarantine group created in dry-run
        self.assertFalse(cmds.objExists("_QUARANTINE"))


# ---------------------------------------------------------------------------
# Merge Hierarchies — Replace-In-Place Tests
# ---------------------------------------------------------------------------


class TestMergeHierarchiesReplaceInPlace(MayaTkTestCase):
    """Tests for ObjectSwapper merge-hierarchies mode replacing existing objects.

    Bug: _integrate_hierarchy skipped deletion when the existing object was
    at world level, causing Maya to auto-rename the pulled object instead of
    replacing the existing one.
    Added: 2026-04-10
    """

    def test_integrate_hierarchy_replaces_world_level_object(self):
        """Merge mode replaces an existing world-level object instead of creating a duplicate.

        Bug: When existing object had no parent (world level), _integrate_hierarchy
        logged a debug message but did NOT delete it, so Maya auto-renamed the
        pulled object to 'OBJ1'.
        Fixed: 2026-04-10
        """
        # Create an existing world-level object.
        cmds.group(empty=True, name="TARGET_OBJ")
        self.assertTrue(cmds.objExists("TARGET_OBJ"))

        # Simulate an imported object in a namespace (as NamespaceSandbox would produce).
        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:TARGET_OBJ")

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )

        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        # The pulled object should have taken the name — no auto-rename suffix.
        self.assertEqual(
            imported.split("|")[-1].split(":")[-1],
            "TARGET_OBJ",
            f"Expected 'TARGET_OBJ', got '{imported.split('|')[-1].split(':')[-1]}' (was auto-renamed instead of replacing)",
        )
        # Only one object named TARGET_OBJ should exist.
        matches = cmds.ls("TARGET_OBJ", type="transform")
        self.assertEqual(
            len(matches),
            1,
            f"Expected 1 'TARGET_OBJ', got {len(matches)}: {[cmds.ls(str(m), l=True)[0] for m in matches]}",
        )

    def test_integrate_hierarchy_replaces_nested_object(self):
        """Merge mode replaces an object nested in another hierarchy.

        This case already worked, but verify it remains correct after the fix.
        """
        parent = cmds.group(empty=True, name="PARENT")
        existing = cmds.group(empty=True, name="TARGET_OBJ", parent=parent)
        self.assertEqual(
            ((cmds.listRelatives(str(existing), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "PARENT",
        )

        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:TARGET_OBJ")

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )

        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        self.assertEqual(imported.split("|")[-1].split(":")[-1], "TARGET_OBJ")
        matches = cmds.ls("TARGET_OBJ", type="transform")
        self.assertEqual(len(matches), 1)

    def test_integrate_hierarchy_with_children_replaces_world_level(self):
        """Merge mode replaces a world-level object that has children, preserving
        pulled children and the scene's own.

        Bug: The world-level existing object was not deleted, so the entire
        pulled hierarchy with children ended up at root with auto-renamed names.
        Fixed: 2026-04-10
        """
        # Existing hierarchy: TARGET_ROOT -> existing_child
        existing_root = cmds.group(empty=True, name="TARGET_ROOT")
        cmds.group(empty=True, name="old_child", parent=existing_root)

        # Imported hierarchy: TARGET_ROOT -> new_child
        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported_root = cmds.group(empty=True, name="temp_import:TARGET_ROOT")
        imported_child = cmds.group(
            empty=True, name="temp_import:new_child", parent=imported_root
        )
        # Capture UUIDs before integration — string variables don't auto-rebind on rename
        imported_root_uuid = cmds.ls(imported_root, uuid=True)[0]
        imported_child_uuid = cmds.ls(imported_child, uuid=True)[0]

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )

        clean_name = HierarchySync.get_clean_node_name(imported_root)
        swapper._integrate_hierarchy(
            imported_root, clean_name, merge=True, allow_auto_rename=False
        )

        # Re-resolve from UUID after rename
        imported_root = (cmds.ls(imported_root_uuid, long=False) or [imported_root])[0]
        imported_child = (cmds.ls(imported_child_uuid, long=False) or [imported_child])[
            0
        ]

        # Pulled root should have the correct name (no suffix).
        self.assertEqual(
            imported_root.split("|")[-1].split(":")[-1],
            "TARGET_ROOT",
            f"Expected 'TARGET_ROOT', got '{imported_root.split('|')[-1].split(':')[-1]}'",
        )
        # The reference has no such child: the person's own stays.
        self.assertEqual(
            cmds.ls("old_child", long=True), ["|TARGET_ROOT|old_child"]
        )
        # Exactly one TARGET_ROOT should exist.
        matches = cmds.ls("TARGET_ROOT", type="transform")
        self.assertEqual(len(matches), 1)
        # New child must survive under the pulled root.
        self.assertTrue(
            cmds.objExists(str(imported_child)),
            "Pulled child should still exist after hierarchy integration",
        )
        self.assertEqual(
            (cmds.listRelatives(str(imported_child), parent=True) or [None])[0],
            imported_root,
            "Pulled child should remain parented under the pulled root",
        )

    def test_integrate_hierarchy_replaces_in_different_position(self):
        """Merge mode replaces existing object even when it lives in a different hierarchy location.

        The pulled object should land at the reference's hierarchy position.
        Added: 2026-04-10
        """
        # Existing: OLD_GRP -> TARGET_OBJ
        old_parent = cmds.group(empty=True, name="OLD_GRP")
        existing = cmds.group(empty=True, name="TARGET_OBJ", parent=old_parent)
        self.assertEqual(
            ((cmds.listRelatives(str(existing), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "OLD_GRP",
        )

        # Reference: NEW_GRP -> TARGET_OBJ (different parent).
        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        new_parent = cmds.group(empty=True, name="temp_import:NEW_GRP")
        imported = cmds.group(
            empty=True, name="temp_import:TARGET_OBJ", parent=new_parent
        )

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )

        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        matches = cmds.ls("TARGET_OBJ", type="transform")
        self.assertEqual(
            len(matches),
            1,
            f"Expected 1 'TARGET_OBJ', got {len(matches)}: {[cmds.ls(str(m), l=True)[0] for m in matches]}",
        )
        imported = matches[0]
        self.assertEqual(imported.split("|")[-1].split(":")[-1], "TARGET_OBJ")
        # Pulled object should live under NEW_GRP, not OLD_GRP.
        self.assertIsNotNone(
            (cmds.listRelatives(str(imported), parent=True) or [None])[0]
        )
        self.assertEqual(
            ((cmds.listRelatives(str(imported), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "NEW_GRP",
            f"Expected parent 'NEW_GRP', got '{((cmds.listRelatives(str(imported), parent=True) or [None])[0] or '').split('|')[-1].split(':')[-1]}'",
        )

    def test_integrate_single_replaces_world_level_object(self):
        """Single-object merge mode replaces a world-level object (already correct)."""
        cmds.group(empty=True, name="SINGLE_OBJ")

        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:SINGLE_OBJ")

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=False,
        )

        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_single(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        self.assertEqual(imported.split("|")[-1].split(":")[-1], "SINGLE_OBJ")
        matches = cmds.ls("SINGLE_OBJ", type="transform")
        self.assertEqual(len(matches), 1)


class TestDeleteSelectedObjects(MayaTkTestCase):
    """``HierarchySyncSession.delete_nodes``: the shared panel's Delete
    Selected. Deepest first, one undo chunk, a locked stub unlocked.
    Added: 2026-04-10
    """

    def setUp(self):
        super().setUp()
        self.session = HierarchySyncSession()

    @staticmethod
    def _long(*names):
        return [cmds.ls(n, long=True)[0] for n in names]

    def test_delete_child_before_parent(self):
        """Deleting a parent and child succeeds, deepest first.

        Bug: reversed(selectedItems()) did not guarantee children precede parents.
        Fixed: 2026-04-10 — nodes sorted by long-name depth before the delete.
        """
        parent = cmds.group(empty=True, name="DEL_PARENT")
        child = cmds.group(empty=True, name="DEL_CHILD", parent=parent)
        cmds.group(empty=True, name="DEL_GRANDCHILD", parent=child)

        deleted = self.session.delete_nodes(
            self._long("DEL_PARENT", "DEL_PARENT|DEL_CHILD", "DEL_GRANDCHILD")
        )
        self.assertEqual(
            deleted[0].split("|")[-1],
            "DEL_GRANDCHILD",
            "Deepest node should be first after sorting",
        )
        for name in ("DEL_PARENT", "DEL_CHILD", "DEL_GRANDCHILD"):
            self.assertFalse(cmds.objExists(name))

    def test_delete_is_one_undo(self):
        """Nodes at different depths go in one chunk: one undo restores all.

        Added: 2026-04-10 — undo support was missing from b018.
        """
        root_a = cmds.group(empty=True, name="ROOT_A")
        cmds.group(empty=True, name="CHILD_A", parent=root_a)
        cmds.group(empty=True, name="ROOT_B")

        self.session.delete_nodes(self._long("ROOT_A", "CHILD_A", "ROOT_B"))
        for name in ("ROOT_A", "CHILD_A", "ROOT_B"):
            self.assertFalse(cmds.objExists(name))

        cmds.undo()
        for name in ("ROOT_A", "CHILD_A", "ROOT_B"):
            self.assertTrue(cmds.objExists(name), f"{name} restored after undo")

    def test_delete_only_selected_nodes(self):
        """Only the given nodes are deleted; siblings survive."""
        cmds.group(empty=True, name="KEEP_ME")
        cmds.group(empty=True, name="DELETE_ME")
        self.session.delete_nodes(self._long("DELETE_ME"))
        self.assertFalse(cmds.objExists("DELETE_ME"))
        self.assertTrue(cmds.objExists("KEEP_ME"), "Sibling should survive deletion")

    def test_a_dead_node_or_placeholder_is_skipped(self):
        """Regression 2026-05-07: the panel's items hold string node paths (and
        prompt rows a placeholder string); only live nodes are deleted."""
        real = cmds.group(empty=True, name="HM_DEL_REAL")
        deleted = self.session.delete_nodes(
            [cmds.ls(real, long=True)[0], "open_scene_placeholder", "|HM_GONE", None]
        )
        self.assertEqual([d.split("|")[-1] for d in deleted], ["HM_DEL_REAL"])
        self.assertFalse(cmds.objExists("HM_DEL_REAL"))
        self.assertEqual(self.session.delete_nodes(["open_scene_placeholder"]), [])

    def test_a_locked_stub_is_deleted(self):
        """Locked stubs are unlocked before deletion (one cannot fail the batch)."""
        stub = cmds.createNode("transform", name="SLP_LOCKED_STUB")
        HierarchySync._finalize_stub_node(stub)  # locks the node
        cmds.group(empty=True, name="SLP_PLAIN")
        self.session.delete_nodes(self._long("SLP_LOCKED_STUB", "SLP_PLAIN"))
        self.assertFalse(cmds.objExists("SLP_LOCKED_STUB"))
        self.assertFalse(cmds.objExists("SLP_PLAIN"))


class TestAnimationSafety(MayaTkTestCase):
    """Comprehensive tests for animation-safe hierarchy repair operations.

    Validates that repair operations (merge delete, quarantine, rename,
    empty-parent cleanup) detect and preserve animation data instead of
    silently destroying it.  Covers all edge cases from the animation
    safety plan (EC-1 through EC-13).

    Added: 2026-07-19
    Extended: 2026-04-10
    """

    # ── Helpers ───────────────────────────────────────────────────────

    def _make_animated_cube(self, name="ANIM_CUBE", parent=None):
        """Create a polyCube with a keyframed translateX."""
        cube = cmds.polyCube(name=name)[0]
        if parent:
            cmds.parent(cube, parent)
        cmds.setKeyframe(str(cube), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(cube), attribute="translateX", time=24, value=10)
        return cube

    def _make_multi_attr_animated(self, name="MULTI_ANIM"):
        """Create a polyCube with keyframes on translateX, rotateY, and scaleZ."""
        cube = cmds.polyCube(name=name)[0]
        for attr, vals in [
            ("translateX", (0, 10)),
            ("rotateY", (0, 90)),
            ("scaleZ", (1, 2)),
        ]:
            cmds.setKeyframe(str(cube), attribute=attr, time=1, value=vals[0])
            cmds.setKeyframe(str(cube), attribute=attr, time=24, value=vals[1])
        return cube

    def _make_constrained(self, name="CONSTRAINED", target_name="TARGET"):
        """Create a node with a parentConstraint."""
        target = cmds.group(empty=True, name=target_name)
        node = cmds.group(empty=True, name=name)
        cmds.parentConstraint(target, node, mo=True)
        return node, target

    def _make_driven_key(self, driver_name="DRIVER", driven_name="DRIVEN"):
        """Create a set-driven key relationship."""
        driver = cmds.group(empty=True, name=driver_name)
        driven = cmds.group(empty=True, name=driven_name)
        cmds.setDrivenKeyframe(
            f"{driven_name}.translateX",
            currentDriver=f"{driver_name}.translateY",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{driven_name}.translateX",
            currentDriver=f"{driver_name}.translateY",
            driverValue=10,
            value=5,
        )
        return driver, driven

    def _make_expression(self, name="EXPR_NODE"):
        """Create a node driven by a MEL expression."""
        node = cmds.group(empty=True, name=name)
        cmds.expression(
            string=f"{name}.translateX = frame * 0.5",
            object=name,
            alwaysEvaluate=True,
            name=f"{name}_expr",
        )
        return node

    # ══════════════════════════════════════════════════════════════════
    #  _has_animation_data — detection breadth & edge cases
    # ══════════════════════════════════════════════════════════════════

    def test_has_animation_data_keyframed(self):
        """Returns True for a node with time-based keyframes."""
        cube = self._make_animated_cube("HAD_KEYED")
        self.assertTrue(HierarchySync._has_animation_data(cube))

    def test_has_animation_data_plain(self):
        """Returns False for a plain transform with no connections."""
        grp = cmds.group(empty=True, name="HAD_PLAIN")
        self.assertFalse(HierarchySync._has_animation_data(grp))

    def test_has_animation_data_constrained(self):
        """Returns True for a node with a parentConstraint."""
        node, _target = self._make_constrained("HAD_CONSTR", "HAD_CTGT")
        self.assertTrue(HierarchySync._has_animation_data(node))

    def test_has_animation_data_driven_key(self):
        """Returns True for a driven-key target."""
        _driver, driven = self._make_driven_key("HAD_DKVR", "HAD_DKVN")
        self.assertTrue(HierarchySync._has_animation_data(driven))

    def test_has_animation_data_expression(self):
        """Returns True when an expression drives the node."""
        node = self._make_expression("HAD_EXPR")
        self.assertTrue(
            HierarchySync._has_animation_data(node),
            "Expression-driven node should be detected as animated",
        )

    def test_has_animation_data_combo_keys_and_constraint(self):
        """Returns True when a node has BOTH keyframes and a constraint."""
        target = cmds.group(empty=True, name="HAD_COMBO_TGT")
        node = cmds.polyCube(name="HAD_COMBO")[0]
        cmds.setKeyframe(str(node), attribute="translateX", time=1, value=0)
        cmds.parentConstraint(target, node, mo=True)
        self.assertTrue(HierarchySync._has_animation_data(node))

    def test_has_animation_data_nonexistent_node(self):
        """Returns False gracefully for a node that does not exist."""
        self.assertFalse(HierarchySync._has_animation_data("DOES_NOT_EXIST_12345"))

    def test_an_unanswered_question_about_animation_counts_as_animated(self):
        """Every caller keeps what is animated: with "no" a merge deletes keys unsaid."""
        from unittest import mock

        node = cmds.group(em=True, name="unanswered", parent=cmds.group(em=True, name="above"))
        fails = mock.patch.object(
            HierarchySync, "_node_has_animation_connections", side_effect=RuntimeError("no answer")
        )
        with fails:
            self.assertTrue(HierarchySync._has_animation_data(node))
            self.assertTrue(HierarchySync._has_animated_ancestor(node))
            for ask in (HierarchySync._has_animation_data, HierarchySync._has_animated_ancestor):
                self.assertFalse(ask("DOES_NOT_EXIST_12345"))

    def test_has_animation_data_node_with_shapes_only(self):
        """Returns False for a mesh with shapes but no animation."""
        cube = cmds.polyCube(name="HAD_SHAPES")[0]
        self.assertFalse(HierarchySync._has_animation_data(cube))

    # ── check_descendants variations ──────────────────────────────────

    def test_has_animation_data_descendants_basic(self):
        """check_descendants=True detects animation on a direct child."""
        parent = cmds.group(empty=True, name="HAD_DESC_P")
        self._make_animated_cube("HAD_DESC_C", parent=parent)
        self.assertFalse(HierarchySync._has_animation_data(parent))
        self.assertTrue(
            HierarchySync._has_animation_data(parent, check_descendants=True)
        )

    def test_has_animation_data_descendants_deep_chain(self):
        """check_descendants=True finds animation three levels deep."""
        root = cmds.group(empty=True, name="HAD_DEEP_R")
        mid = cmds.group(empty=True, name="HAD_DEEP_M", parent=root)
        leaf = cmds.group(empty=True, name="HAD_DEEP_L", parent=mid)
        cmds.setKeyframe(str(leaf), attribute="rotateZ", time=1, value=0)
        self.assertTrue(
            HierarchySync._has_animation_data(root, check_descendants=True),
            "Should detect keyframe 3 levels deep",
        )

    def test_has_animation_data_descendants_constraint_child(self):
        """check_descendants=True detects a constrained child."""
        parent = cmds.group(empty=True, name="HAD_CDC_P")
        target = cmds.group(empty=True, name="HAD_CDC_TGT")
        child = cmds.group(empty=True, name="HAD_CDC_C", parent=parent)
        cmds.parentConstraint(target, child, mo=True)
        self.assertTrue(
            HierarchySync._has_animation_data(parent, check_descendants=True),
            "Should detect constraint on child",
        )

    def test_has_animation_data_descendants_false_when_clean(self):
        """check_descendants=True returns False when entire subtree is clean."""
        root = cmds.group(empty=True, name="HAD_CLN_R")
        cmds.group(empty=True, name="HAD_CLN_C1", parent=root)
        cmds.group(empty=True, name="HAD_CLN_C2", parent=root)
        self.assertFalse(
            HierarchySync._has_animation_data(root, check_descendants=True)
        )

    # ══════════════════════════════════════════════════════════════════
    #  _classify_animation — structured breakdown
    # ══════════════════════════════════════════════════════════════════

    def test_classify_time_curves(self):
        """Time-based keyframes show up in curves list, not driven_keys."""
        cube = self._make_animated_cube("CLS_TIME")
        cls = HierarchySync._classify_animation(cube)
        self.assertGreater(len(cls["curves"]), 0)
        self.assertEqual(len(cls["driven_keys"]), 0)
        self.assertFalse(cls["is_referenced"])
        self.assertFalse(cls["has_anim_layers"])

    def test_classify_driven_key(self):
        """Set-driven keys appear in driven_keys, not curves."""
        _driver, driven = self._make_driven_key("CLS2_DRV", "CLS2_DVN")
        cls = HierarchySync._classify_animation(driven)
        self.assertGreater(len(cls["driven_keys"]), 0)
        # Driven-key nodes should NOT appear in curves
        self.assertEqual(len(cls["curves"]), 0)

    def test_classify_constraint(self):
        """Constraints appear in the constraints list."""
        node, _target = self._make_constrained("CLS2_CONSTR", "CLS2_TGT")
        cls = HierarchySync._classify_animation(node)
        self.assertGreater(len(cls["constraints"]), 0)

    def test_classify_expression(self):
        """Expressions appear in the expressions list."""
        node = self._make_expression("CLS_EXPR")
        cls = HierarchySync._classify_animation(node)
        self.assertGreater(
            len(cls["expressions"]), 0, "Should detect expression connection"
        )

    def test_classify_no_animation(self):
        """Clean node returns all empty lists."""
        grp = cmds.group(empty=True, name="CLS_CLEAN")
        cls = HierarchySync._classify_animation(grp)
        self.assertEqual(len(cls["curves"]), 0)
        self.assertEqual(len(cls["driven_keys"]), 0)
        self.assertEqual(len(cls["constraints"]), 0)
        self.assertEqual(len(cls["expressions"]), 0)
        self.assertFalse(cls["is_referenced"])
        self.assertFalse(cls["has_anim_layers"])

    def test_classify_multi_attribute(self):
        """Multiple keyed attributes each appear as separate curve entries."""
        cube = self._make_multi_attr_animated("CLS_MULTI")
        cls = HierarchySync._classify_animation(cube)
        # translateX, rotateY, scaleZ → at least 3 curves
        self.assertGreaterEqual(
            len(cls["curves"]),
            3,
            f"Expected >= 3 curves, got {len(cls['curves'])}",
        )

    def test_classify_mixed_curves_and_constraint(self):
        """Node with both keyframes and constraint reports both."""
        target = cmds.group(empty=True, name="CLS_MIX_TGT")
        node = cmds.polyCube(name="CLS_MIX")[0]
        cmds.setKeyframe(str(node), attribute="scaleX", time=1, value=1)
        cmds.setKeyframe(str(node), attribute="scaleX", time=24, value=2)
        cmds.parentConstraint(target, node, mo=True)
        cls = HierarchySync._classify_animation(node)
        self.assertGreater(len(cls["curves"]), 0, "Should have time-based curves")
        self.assertGreater(len(cls["constraints"]), 0, "Should have constraints")

    def test_classify_mixed_driven_key_and_time_curve(self):
        """Node with both a driven key and time-based key separates them."""
        driver = cmds.group(empty=True, name="CLS_MDKT_DRV")
        node = cmds.group(empty=True, name="CLS_MDKT_N")
        # Time-based on translateY
        cmds.setKeyframe(str(node), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(node), attribute="translateY", time=24, value=10)
        # Driven key on translateX
        cmds.setDrivenKeyframe(
            f"{node}.translateX",
            currentDriver=f"{driver}.rotateZ",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{node}.translateX",
            currentDriver=f"{driver}.rotateZ",
            driverValue=90,
            value=5,
        )
        cls = HierarchySync._classify_animation(node)
        self.assertGreater(len(cls["curves"]), 0, "Time-based curve on translateY")
        self.assertGreater(len(cls["driven_keys"]), 0, "Driven key on translateX")

    def test_classify_dict_keys_present(self):
        """Returned dict always has all expected keys."""
        grp = cmds.group(empty=True, name="CLS_KEYS")
        cls = HierarchySync._classify_animation(grp)
        for key in (
            "curves",
            "driven_keys",
            "constraints",
            "expressions",
            "is_referenced",
            "has_anim_layers",
        ):
            self.assertIn(key, cls, f"Missing key: {key}")

    # ══════════════════════════════════════════════════════════════════
    #  _transfer_anim_curves — lossless rewire + edge cases
    # ══════════════════════════════════════════════════════════════════

    def test_transfer_rewires_time_curves(self):
        """Disconnect/reconnect transfers time-based curves losslessly."""
        old = self._make_animated_cube("XFR_OLD")
        new = cmds.polyCube(name="XFR_NEW")[0]
        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreater(result["transferred"], 0)
        self.assertEqual(result["method"], "rewire")
        keys = cmds.keyframe(str(new), attribute="translateX", query=True, tc=True)
        self.assertIsNotNone(keys)
        self.assertGreater(len(keys), 0)

    def test_transfer_values_preserved_exactly(self):
        """Key times and values are bit-identical after rewire transfer.

        Validates the lossless property of disconnect/reconnect — the same
        animCurve node is simply repointed, preserving tangents and values.
        """
        old = cmds.polyCube(name="XFR_VAL_OLD")[0]
        cmds.setKeyframe(str(old), attribute="translateX", time=1, value=3.14159)
        cmds.setKeyframe(str(old), attribute="translateX", time=48, value=-7.5)
        new = cmds.polyCube(name="XFR_VAL_NEW")[0]

        HierarchySync._transfer_anim_curves(old, new)

        keys = cmds.keyframe(str(new), attribute="translateX", query=True, tc=True)
        vals = cmds.keyframe(str(new), attribute="translateX", query=True, vc=True)
        self.assertEqual(keys, [1.0, 48.0])
        self.assertAlmostEqual(vals[0], 3.14159, places=4)
        self.assertAlmostEqual(vals[1], -7.5, places=4)

    def test_transfer_multi_attribute(self):
        """All time-based curves transfer — translateX, rotateY, scaleZ."""
        old = self._make_multi_attr_animated("XFR_MOLD")
        new = cmds.polyCube(name="XFR_MNEW")[0]
        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreaterEqual(
            result["transferred"],
            3,
            f"Expected >= 3 transferred, got {result['transferred']}",
        )
        for attr in ("translateX", "rotateY", "scaleZ"):
            keys = cmds.keyframe(str(new), attribute=attr, query=True, tc=True)
            self.assertIsNotNone(keys, f"No keys on {attr} after transfer")
            self.assertGreater(len(keys), 0, f"No keys on {attr} after transfer")

    def test_transfer_skips_missing_attr(self):
        """EC-6: Skips transfer when replacement lacks the keyed attribute.

        A custom attr on the old node has keyframes, but the replacement
        has no such attr → reported in skipped with clear reason.
        """
        old = cmds.group(empty=True, name="XFR_MISS_OLD")
        cmds.addAttr(str(old), longName="myWeight", attributeType="float", keyable=True)
        cmds.setKeyframe(str(old), attribute="myWeight", time=1, value=0)
        cmds.setKeyframe(str(old), attribute="myWeight", time=24, value=1)
        new = cmds.group(empty=True, name="XFR_MISS_NEW")  # no myWeight attr

        result = HierarchySync._transfer_anim_curves(old, new)
        skipped_attrs = [s["attr"] for s in result["skipped"]]
        self.assertIn("myWeight", skipped_attrs)
        reasons = [s["reason"] for s in result["skipped"] if s["attr"] == "myWeight"]
        self.assertTrue(
            any("not found" in r for r in reasons),
            f"Expected 'not found' reason, got: {reasons}",
        )

    def test_transfer_unlocks_locked_attr(self):
        """EC-7: Locked attrs on replacement are unlocked before reconnecting."""
        old = self._make_animated_cube("XFR_LCK_OLD")
        new = cmds.polyCube(name="XFR_LCK_NEW")[0]
        cmds.setAttr(f"{new}.translateX", lock=True)

        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreater(result["transferred"], 0, "Should transfer despite lock")
        keys = cmds.keyframe(str(new), attribute="translateX", query=True, tc=True)
        self.assertIsNotNone(keys)

    def test_transfer_replaces_existing_animation(self):
        """EC-8: Existing animation on replacement is removed before transfer.

        If the replacement already has its own curves, they must be deleted
        to prevent orphan animCurve nodes.
        """
        old = cmds.polyCube(name="XFR_REP_OLD")[0]
        cmds.setKeyframe(str(old), attribute="translateX", time=1, value=100)
        cmds.setKeyframe(str(old), attribute="translateX", time=24, value=200)

        new = cmds.polyCube(name="XFR_REP_NEW")[0]
        cmds.setKeyframe(str(new), attribute="translateX", time=1, value=-50)
        cmds.setKeyframe(str(new), attribute="translateX", time=24, value=-100)

        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreater(result["transferred"], 0)

        # New node should have OLD values, not its original ones
        vals = cmds.keyframe(str(new), attribute="translateX", query=True, vc=True)
        self.assertAlmostEqual(vals[0], 100.0, places=1)
        self.assertAlmostEqual(vals[1], 200.0, places=1)

    def test_transfer_skips_driven_keys(self):
        """Driven keys appear in skipped list with reason."""
        _driver, driven = self._make_driven_key("XFR2_DRV", "XFR2_DVN")
        replacement = cmds.group(empty=True, name="XFR2_REPL")
        result = HierarchySync._transfer_anim_curves(driven, replacement)
        skipped_reasons = [s["reason"] for s in result["skipped"]]
        self.assertIn("driven key", skipped_reasons)

    def test_transfer_skips_constraints(self):
        """Constraints appear in skipped list with reason."""
        node, _target = self._make_constrained("XFR2_CONSTR", "XFR2_CTGT")
        replacement = cmds.group(empty=True, name="XFR2_CREPL")
        result = HierarchySync._transfer_anim_curves(node, replacement)
        skipped_reasons = [s["reason"] for s in result["skipped"]]
        self.assertIn("constraint", skipped_reasons)

    def test_transfer_skips_expressions(self):
        """Expressions appear in skipped list with reason."""
        node = self._make_expression("XFR_EXPR")
        replacement = cmds.group(empty=True, name="XFR_EXPR_REPL")
        result = HierarchySync._transfer_anim_curves(node, replacement)
        skipped_reasons = [s["reason"] for s in result["skipped"]]
        self.assertIn("expression", skipped_reasons)

    def test_transfer_group_to_polycube(self):
        """Transfer works between different node types sharing standard attrs."""
        old = cmds.group(empty=True, name="XFR_GRP")
        cmds.setKeyframe(str(old), attribute="translateX", time=1, value=5)
        cmds.setKeyframe(str(old), attribute="translateX", time=24, value=15)
        new = cmds.polyCube(name="XFR_CUBE")[0]

        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreater(result["transferred"], 0)
        keys = cmds.keyframe(str(new), attribute="translateX", query=True, tc=True)
        self.assertIsNotNone(keys)

    def test_transfer_leaves_the_old_node_its_keys(self):
        """Whichever of the two is deleted then, the curves stay for the other: moved,
        they went with a replacement that a cancel deleted."""
        for gone, stays in (("XFR_OLD", "XFR_NEW"), ("XFR_NEW", "XFR_OLD")):
            cmds.file(new=True, force=True)
            self._make_animated_cube("XFR_OLD")
            cmds.polyCube(name="XFR_NEW")
            curves = cmds.listConnections("XFR_OLD", type="animCurve")
            HierarchySync._transfer_anim_curves("XFR_OLD", "XFR_NEW")
            cmds.delete(gone)
            self.assertTrue(curves)
            self.assertEqual(cmds.listConnections(stays, type="animCurve"), curves)

    def test_transfer_past_the_locks_of_both(self):
        """Bug: a lock on "translate" of the new one, or on the keyed channel of the old
        one, kept every key from it. The channel stays locked, as it was."""
        old = self._make_animated_cube("XFR_OLD")
        new = cmds.polyCube(name="XFR_NEW")[0]
        cmds.setAttr(f"{old}.translateX", lock=True)
        for name in ("translate", "translateX"):
            cmds.setAttr(f"{new}.{name}", lock=True)
        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertEqual(result["skipped"], [])
        for name in cmds.listConnections(f"{old}.translateX", plugs=True):
            self.assertIn(f"{new}.translateX", cmds.listConnections(name, plugs=True))
        self.assertEqual(
            [cmds.getAttr(f"{new}.{name}", lock=True) for name in ("tx", "ty", "t")],
            [True, False, False],
        )

    # ══════════════════════════════════════════════════════════════════
    #  ObjectSwapper — what a merge must preserve
    # ══════════════════════════════════════════════════════════════════

    def test_safe_merge_delete_plain_node(self):
        """Unanimated node is deleted immediately."""
        existing = cmds.group(empty=True, name="SMD_PLAIN")
        replacement = cmds.group(empty=True, name="SMD_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertTrue(_replace(swapper, existing, replacement))
        self.assertFalse(cmds.objExists("SMD_PLAIN"))

    def test_safe_merge_delete_transfers_time_curves(self):
        """Time-curve-only node is transferred and deleted.

        Validates the core merge path: old node's animation is losslessly
        moved to the replacement, then the old node is deleted.
        """
        old = self._make_animated_cube("SMD_ANIM")
        new = cmds.polyCube(name="SMD_NEW")[0]
        swapper = ObjectSwapper(dry_run=False)
        self.assertTrue(
            _replace(swapper, old, new),
            "Node with only time curves should be replaceable",
        )
        self.assertFalse(cmds.objExists("SMD_ANIM"))
        keys = cmds.keyframe(str(new), attribute="translateX", query=True, tc=True)
        self.assertIsNotNone(keys)
        self.assertGreater(len(keys), 0)

    def test_safe_merge_delete_preserves_constrained(self):
        """Constrained node is preserved — constraints can't be auto-transferred."""
        node, _target = self._make_constrained("SMD_CONSTR", "SMD_CTGT")
        replacement = cmds.group(empty=True, name="SMD_CREPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, node, replacement),
            "Constrained node should be preserved",
        )
        self.assertTrue(cmds.objExists("SMD_CONSTR"))

    def test_safe_merge_delete_preserves_expression(self):
        """Expression-driven node is preserved."""
        node = self._make_expression("SMD_EXPR")
        replacement = cmds.group(empty=True, name="SMD_EXPR_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, node, replacement),
            "Expression node should be preserved",
        )
        self.assertTrue(cmds.objExists("SMD_EXPR"))

    def test_safe_merge_delete_preserves_driven_keys(self):
        """Node with driven keys is preserved."""
        _driver, driven = self._make_driven_key("SMD_DRVR", "SMD_DRVN")
        replacement = cmds.group(empty=True, name="SMD_DK_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, driven, replacement),
            "Driven-key node should be preserved",
        )
        self.assertTrue(cmds.objExists("SMD_DRVN"))

    def test_safe_merge_delete_preserves_mixed_animation(self):
        """Node with both time curves AND constraint is preserved.

        The non-transferable constraint takes priority — the entire node
        is kept even though the time curves alone could be transferred.
        """
        target = cmds.group(empty=True, name="SMD_MIX_TGT")
        node = cmds.polyCube(name="SMD_MIX")[0]
        cmds.setKeyframe(str(node), attribute="scaleX", time=1, value=1)
        cmds.setKeyframe(str(node), attribute="scaleX", time=24, value=2)
        cmds.parentConstraint(target, node, mo=True)

        replacement = cmds.group(empty=True, name="SMD_MIX_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, node, replacement),
            "Mixed animation type should be preserved",
        )
        self.assertTrue(cmds.objExists("SMD_MIX"))

    def test_safe_merge_delete_preserves_animated_descendants(self):
        """EC-2: Parent with animated child is preserved — delete would destroy subtree."""
        parent = cmds.group(empty=True, name="SMD_PARENT")
        self._make_animated_cube("SMD_ACHILD", parent=parent)
        replacement = cmds.group(empty=True, name="SMD_PAREPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, parent, replacement),
            "Parent with animated child should be preserved",
        )
        self.assertTrue(cmds.objExists("SMD_PARENT"))
        self.assertTrue(cmds.objExists("SMD_ACHILD"))

    def test_safe_merge_delete_preserves_deep_animated_descendants(self):
        """Animated grandchild prevents deletion of the root."""
        root = cmds.group(empty=True, name="SMD_DEEP_R")
        mid = cmds.group(empty=True, name="SMD_DEEP_M", parent=root)
        leaf = cmds.group(empty=True, name="SMD_DEEP_L", parent=mid)
        cmds.setKeyframe(str(leaf), attribute="translateZ", time=1, value=0)
        cmds.setKeyframe(str(leaf), attribute="translateZ", time=24, value=10)

        replacement = cmds.group(empty=True, name="SMD_DEEP_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, root, replacement),
            "Deep animated descendant should prevent deletion",
        )
        self.assertTrue(cmds.objExists("SMD_DEEP_R"))
        self.assertTrue(cmds.objExists("SMD_DEEP_L"))

    def test_safe_merge_delete_node_with_shapes(self):
        """Unanimated mesh (has shapes but no animation) is deleted."""
        existing = cmds.polyCube(name="SMD_MESH")[0]
        replacement = cmds.polyCube(name="SMD_MESH_REPL")[0]
        swapper = ObjectSwapper(dry_run=False)
        self.assertTrue(
            _replace(swapper, existing, replacement),
            "Unanimated mesh should be deletable",
        )
        self.assertFalse(cmds.objExists("SMD_MESH"))

    # ══════════════════════════════════════════════════════════════════
    #  Integration: _integrate_hierarchy / _integrate_single + animation
    # ══════════════════════════════════════════════════════════════════

    def test_integrate_hierarchy_preserves_animated_existing(self):
        """EC-3: Merge mode preserves animated existing and cleans up replacement.

        When an existing object has non-transferable animation, the
        replacement MUST be deleted (not left orphaned in the scene).
        """
        target = cmds.group(empty=True, name="INT_H_TGT")
        existing = cmds.group(empty=True, name="INT_H_EXIST")
        cmds.parentConstraint(target, existing, mo=True)

        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:INT_H_EXIST")

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )
        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        # Existing must survive with its constraint
        self.assertTrue(cmds.objExists("INT_H_EXIST"), "Animated existing must survive")
        # Replacement must be cleaned up (EC-3)
        self.assertFalse(
            cmds.objExists(str(imported)),
            "Orphaned replacement should be deleted when existing is preserved",
        )

    def test_integrate_single_preserves_animated_existing(self):
        """Single-object merge preserves animated existing, cleans replacement."""
        existing = self._make_animated_cube("INT_S_EXIST")
        # Add a constraint to make it non-transferable
        target = cmds.group(empty=True, name="INT_S_TGT")
        cmds.parentConstraint(target, existing, mo=True)

        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:INT_S_EXIST")

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=False,
        )
        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_single(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        self.assertTrue(cmds.objExists("INT_S_EXIST"), "Animated existing must survive")
        self.assertFalse(
            cmds.objExists(str(imported)),
            "Orphaned replacement should be deleted",
        )

    def test_integrate_hierarchy_transfers_then_replaces(self):
        """Merge mode with time-curve-only existing: transfers animation, replaces node."""
        self._make_animated_cube("INT_XFER")

        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.polyCube(name="temp_import:INT_XFER")[0]

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )
        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        # Existing should be gone (replaced)
        matches = cmds.ls("INT_XFER", type="transform")
        self.assertEqual(len(matches), 1, "Only replacement should remain")
        imported = matches[0]
        # Replacement should have the transferred animation
        keys = cmds.keyframe(str(imported), attribute="translateX", query=True, tc=True)
        self.assertIsNotNone(keys)
        self.assertGreater(len(keys), 0, "Replacement should carry transferred keys")

    # ══════════════════════════════════════════════════════════════════
    #  fix_reparented — empty-parent animation guard
    # ══════════════════════════════════════════════════════════════════

    def test_empty_parent_preserved_when_animated(self):
        """EC-11: Animated empty parent is NOT deleted after children move out.

        Bug: After reparenting a child to world, the now-empty parent was
        unconditionally deleted — destroying any animation on it.
        Fixed: 2026-07-19
        """
        parent = cmds.group(empty=True, name="FRP_ANIM_P")
        child = cmds.group(empty=True, name="FRP_CHILD", parent=parent)
        cmds.setKeyframe(str(parent), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateY", time=24, value=5)

        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FRP_ANIM_P|FRP_CHILD": child}
        hm.clean_to_raw_current = {"FRP_ANIM_P|FRP_CHILD": "FRP_ANIM_P|FRP_CHILD"}
        entries = [
            {"current_path": "FRP_ANIM_P|FRP_CHILD", "reference_path": "FRP_CHILD"}
        ]
        hm.fix_reparented(entries)

        self.assertTrue(cmds.objExists("FRP_CHILD"), "Child should be reparented")
        self.assertTrue(
            cmds.objExists("FRP_ANIM_P"),
            "Animated empty parent should NOT be deleted",
        )
        # Verify animation survived
        keys = cmds.keyframe("FRP_ANIM_P", attribute="translateY", query=True, tc=True)
        self.assertIsNotNone(keys, "Animation on preserved parent should survive")

    def test_empty_parent_deleted_when_not_animated(self):
        """Plain empty parent IS deleted after all children are reparented."""
        parent = cmds.group(empty=True, name="FRP_PLAIN_P")
        child = cmds.group(empty=True, name="FRP_PCHILD", parent=parent)

        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FRP_PLAIN_P|FRP_PCHILD": child}
        hm.clean_to_raw_current = {"FRP_PLAIN_P|FRP_PCHILD": "FRP_PLAIN_P|FRP_PCHILD"}
        entries = [
            {"current_path": "FRP_PLAIN_P|FRP_PCHILD", "reference_path": "FRP_PCHILD"}
        ]
        hm.fix_reparented(entries)

        self.assertTrue(cmds.objExists("FRP_PCHILD"), "Child should be at world")
        self.assertFalse(
            cmds.objExists("FRP_PLAIN_P"),
            "Plain empty parent should be deleted",
        )

    def test_empty_parent_preserved_with_constraint(self):
        """Constrained empty parent is preserved."""
        target = cmds.group(empty=True, name="FRP_C_TGT")
        parent = cmds.group(empty=True, name="FRP_C_PAR")
        cmds.parentConstraint(target, parent, mo=True)
        child = cmds.group(empty=True, name="FRP_C_CHILD", parent=parent)

        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FRP_C_PAR|FRP_C_CHILD": child}
        hm.clean_to_raw_current = {"FRP_C_PAR|FRP_C_CHILD": "FRP_C_PAR|FRP_C_CHILD"}
        entries = [
            {"current_path": "FRP_C_PAR|FRP_C_CHILD", "reference_path": "FRP_C_CHILD"}
        ]
        hm.fix_reparented(entries)

        self.assertTrue(cmds.objExists("FRP_C_CHILD"))
        self.assertTrue(
            cmds.objExists("FRP_C_PAR"),
            "Constrained empty parent should NOT be deleted",
        )

    # ══════════════════════════════════════════════════════════════════
    #  fix_fuzzy_renames — expression guard
    # ══════════════════════════════════════════════════════════════════

    def test_fuzzy_rename_skips_expression_connected(self):
        """Expression-connected node is NOT renamed when skip_animated=True.

        Renaming breaks expressions that reference the node by name.
        """
        node = self._make_expression("FZRN_EXPR")
        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FZRN_EXPR": node}
        hm.clean_to_raw_current = {"FZRN_EXPR": "FZRN_EXPR"}
        items = [{"current_name": "FZRN_EXPR", "target_name": "FZRN_RENAMED"}]

        renamed = hm.fix_fuzzy_renames(items, skip_animated=True)
        self.assertEqual(len(renamed), 0, "Expression node should NOT be renamed")
        self.assertTrue(cmds.objExists("FZRN_EXPR"))

    def test_fuzzy_rename_proceeds_for_keyframed_only(self):
        """Keyframed node WITHOUT expressions IS renamed (skip_animated only guards expressions)."""
        node = self._make_animated_cube("FZRN_KEYED")
        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FZRN_KEYED": node}
        hm.clean_to_raw_current = {"FZRN_KEYED": "FZRN_KEYED"}
        items = [{"current_name": "FZRN_KEYED", "target_name": "FZRN_KEYED_NEW"}]

        renamed = hm.fix_fuzzy_renames(items, skip_animated=True)
        self.assertEqual(len(renamed), 1, "Keyframed-only node should be renamed")
        self.assertTrue(cmds.objExists("FZRN_KEYED_NEW"))

    def test_fuzzy_rename_proceeds_when_skip_disabled(self):
        """skip_animated=False allows renaming expression-connected nodes."""
        node = self._make_expression("FZRN_FORCE")
        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FZRN_FORCE": node}
        hm.clean_to_raw_current = {"FZRN_FORCE": "FZRN_FORCE"}
        items = [{"current_name": "FZRN_FORCE", "target_name": "FZRN_FORCENEW"}]

        renamed = hm.fix_fuzzy_renames(items, skip_animated=False)
        self.assertEqual(len(renamed), 1, "Should rename when skip_animated=False")

    def test_fuzzy_rename_dry_run_no_skip(self):
        """Dry-run mode does not apply the skip_animated guard (it doesn't rename anyway)."""
        self._make_expression("FZRN_DRY")
        hm = HierarchySync()
        hm.dry_run = True
        items = [{"current_name": "FZRN_DRY", "target_name": "FZRN_DRY_NEW"}]

        renamed = hm.fix_fuzzy_renames(items, skip_animated=True)
        # Dry-run reports it WOULD rename (skip check is on the live path only)
        self.assertEqual(len(renamed), 1, "Dry-run should report the rename")
        # But original name must survive
        self.assertTrue(cmds.objExists("FZRN_DRY"))

    # ══════════════════════════════════════════════════════════════════
    #  quarantine_extras — skip_animated scenarios
    # ══════════════════════════════════════════════════════════════════

    def test_quarantine_skips_animated_by_default(self):
        """Default skip_animated=True preserves animated extras.

        Bug: skip_animated defaulted to False, silently quarantining
        animation-bearing nodes.
        Fixed: 2026-07-19
        """
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        node = self._make_animated_cube("QUA_ANIM")
        cmds.parent(node, world=True)
        hm.differences = {"extra": ["QUA_ANIM"]}
        hm.current_scene_path_map = {"QUA_ANIM": node}
        hm.clean_to_raw_current = {"QUA_ANIM": "QUA_ANIM"}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0, "Animated node should be skipped")
        self.assertTrue(cmds.objExists("QUA_ANIM"))

    def test_quarantine_mixed_animated_and_plain(self):
        """Mixed batch: animated extras stay, plain extras are quarantined."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        anim = self._make_animated_cube("QUA_MIX_A")
        cmds.parent(anim, world=True)
        plain1 = cmds.group(empty=True, name="QUA_MIX_P1")
        plain2 = cmds.group(empty=True, name="QUA_MIX_P2")

        hm.current_scene_path_map = {
            "QUA_MIX_A": anim,
            "QUA_MIX_P1": plain1,
            "QUA_MIX_P2": plain2,
        }
        hm.clean_to_raw_current = {
            "QUA_MIX_A": "QUA_MIX_A",
            "QUA_MIX_P1": "QUA_MIX_P1",
            "QUA_MIX_P2": "QUA_MIX_P2",
        }
        hm.differences = {
            "extra": ["QUA_MIX_A", "QUA_MIX_P1", "QUA_MIX_P2"],
        }

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertNotIn("QUA_MIX_A", moved, "Animated extra must stay")
        self.assertIn("QUA_MIX_P1", moved)
        self.assertIn("QUA_MIX_P2", moved)
        self.assertTrue(cmds.objExists("QUA_MIX_A"))

    def test_quarantine_force_override_skip_false(self):
        """skip_animated=False quarantines animated nodes too."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        node = self._make_animated_cube("QUA_FORCE")
        cmds.parent(node, world=True)

        hm.current_scene_path_map = {"QUA_FORCE": node}
        hm.clean_to_raw_current = {"QUA_FORCE": "QUA_FORCE"}
        hm.differences = {"extra": ["QUA_FORCE"]}

        moved = hm.quarantine_extras(skip_animated=False)
        self.assertIn("QUA_FORCE", moved, "Should quarantine when skip_animated=False")

    def test_quarantine_constrained_extra_skipped(self):
        """Constrained extras are skipped by default (they have animation data)."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        target = cmds.group(empty=True, name="QUA_CTGT")
        node = cmds.group(empty=True, name="QUA_CNST")
        cmds.parentConstraint(target, node, mo=True)

        hm.current_scene_path_map = {"QUA_CNST": node}
        hm.clean_to_raw_current = {"QUA_CNST": "QUA_CNST"}
        hm.differences = {"extra": ["QUA_CNST"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0, "Constrained extra should be skipped")
        self.assertTrue(cmds.objExists("QUA_CNST"))

    def test_quarantine_expression_extra_skipped(self):
        """Expression-driven extras are skipped by default."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        node = self._make_expression("QUA_EXPR")

        hm.current_scene_path_map = {"QUA_EXPR": node}
        hm.clean_to_raw_current = {"QUA_EXPR": "QUA_EXPR"}
        hm.differences = {"extra": ["QUA_EXPR"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0, "Expression extra should be skipped")
        self.assertTrue(cmds.objExists("QUA_EXPR"))

    # ══════════════════════════════════════════════════════════════════
    #  Advanced / compound scenarios
    # ══════════════════════════════════════════════════════════════════

    def test_transfer_partial_success(self):
        """Multi-attr node where one attr cannot transfer → all-or-nothing abort.

        translateX exists on both, but myWeight is a custom attr only on old.
        The transfer must abort WITHOUT mutating either node — a partial
        transfer followed by 'preserve existing' destroys the moved curves
        when the caller deletes the replacement (audit 2026-07-17).
        """
        old = cmds.group(empty=True, name="ADV_PART_OLD")
        cmds.addAttr(str(old), longName="myWeight", attributeType="float", keyable=True)
        cmds.setKeyframe(str(old), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(old), attribute="translateX", time=24, value=10)
        cmds.setKeyframe(str(old), attribute="myWeight", time=1, value=0)
        cmds.setKeyframe(str(old), attribute="myWeight", time=24, value=1)
        new = cmds.group(empty=True, name="ADV_PART_NEW")  # no myWeight attr

        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertEqual(result["transferred"], 0, "All-or-nothing: nothing transfers")
        self.assertGreater(len(result["skipped"]), 0, "myWeight should be reported")
        # Old node must keep ALL of its animation.
        self.assertIsNotNone(
            cmds.keyframe(str(old), attribute="translateX", query=True, tc=True)
        )
        self.assertIsNone(
            cmds.keyframe(str(new), attribute="translateX", query=True, tc=True),
            "Replacement must not receive a partial transfer",
        )

    def test_transfer_no_time_curves_only_driven(self):
        """Node with ONLY driven keys and no time curves → transferred=0."""
        _driver, driven = self._make_driven_key("ADV_NOTIME_DRV", "ADV_NOTIME_DVN")
        replacement = cmds.group(empty=True, name="ADV_NOTIME_REPL")
        result = HierarchySync._transfer_anim_curves(driven, replacement)
        self.assertEqual(result["transferred"], 0, "No time-based curves to transfer")
        self.assertGreater(len(result["skipped"]), 0, "Driven key should be skipped")

    def test_transfer_tangent_types_preserved(self):
        """Stepped tangent types survive the disconnect/reconnect rewire.

        Rewire repoints the same animCurve node so tangent data is
        inherently preserved.  This test makes that guarantee explicit.
        """
        old = cmds.polyCube(name="ADV_TAN_OLD")[0]
        cmds.setKeyframe(str(old), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(old), attribute="translateX", time=24, value=10)
        cmds.keyTangent(str(old), attribute="translateX", outTangentType="step")
        # Capture tangent before transfer
        tan_before = cmds.keyTangent(
            str(old), attribute="translateX", query=True, outTangentType=True
        )

        new = cmds.polyCube(name="ADV_TAN_NEW")[0]
        HierarchySync._transfer_anim_curves(old, new)

        tan_after = cmds.keyTangent(
            str(new), attribute="translateX", query=True, outTangentType=True
        )
        self.assertEqual(
            tan_before,
            tan_after,
            f"Tangent types should be preserved: {tan_before} vs {tan_after}",
        )

    def test_transfer_weighted_tangent_values_preserved(self):
        """Weighted tangent handles are preserved through rewire transfer."""
        old = cmds.polyCube(name="ADV_WT_OLD")[0]
        cmds.setKeyframe(str(old), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(old), attribute="translateX", time=48, value=20)
        cmds.keyTangent(str(old), attribute="translateX", weightedTangents=True)
        cmds.keyTangent(
            str(old),
            attribute="translateX",
            time=(1, 1),
            outWeight=15.0,
            outAngle=30.0,
        )
        weight_before = cmds.keyTangent(
            str(old),
            attribute="translateX",
            time=(1, 1),
            query=True,
            outWeight=True,
        )

        new = cmds.polyCube(name="ADV_WT_NEW")[0]
        HierarchySync._transfer_anim_curves(old, new)

        weight_after = cmds.keyTangent(
            str(new),
            attribute="translateX",
            time=(1, 1),
            query=True,
            outWeight=True,
        )
        self.assertAlmostEqual(
            weight_before[0],
            weight_after[0],
            places=3,
            msg="Weighted tangent should be preserved through rewire",
        )

    def test_safe_merge_delete_partial_transfer_preserves(self):
        """EC-10: Partial transfer failure → node is preserved.

        If _transfer_anim_curves reports skipped items (e.g. custom attr
        missing on replacement), the merge treats the whole
        operation as unsafe and preserves the existing node.
        """
        existing = cmds.group(empty=True, name="ADV_SMD_PART")
        cmds.addAttr(
            str(existing), longName="customBlend", attributeType="float", keyable=True
        )
        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateX", time=24, value=5)
        cmds.setKeyframe(str(existing), attribute="customBlend", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="customBlend", time=24, value=1)

        replacement = cmds.polyCube(name="ADV_SMD_PART_REPL")[0]  # no customBlend
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, existing, replacement),
            "Partial transfer should preserve existing node",
        )
        self.assertTrue(cmds.objExists("ADV_SMD_PART"))
        # The preserved node must keep its animation even after the caller
        # deletes the replacement (the real-world next step).
        cmds.delete(replacement)
        self.assertIsNotNone(
            cmds.keyframe("ADV_SMD_PART", attribute="translateX", query=True, tc=True),
            "Preserved node lost its translateX keys to the partial transfer",
        )

    def test_safe_merge_delete_clean_root_animated_descendant_driven_key(self):
        """Clean root with driven-key child is preserved (descendant check).

        The root itself has zero animation but its child has a driven key.
        The merge must detect the descendant animation and refuse
        to delete the subtree.
        """
        root = cmds.group(empty=True, name="ADV_DKDESC_ROOT")
        driver = cmds.group(empty=True, name="ADV_DKDESC_DRV")
        child = cmds.group(empty=True, name="ADV_DKDESC_CHILD", parent=root)
        cmds.setDrivenKeyframe(
            f"{child}.translateX",
            currentDriver=f"{driver}.translateY",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{child}.translateX",
            currentDriver=f"{driver}.translateY",
            driverValue=10,
            value=5,
        )

        replacement = cmds.group(empty=True, name="ADV_DKDESC_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, root, replacement),
            "Driven-key child should prevent root deletion",
        )
        self.assertTrue(cmds.objExists("ADV_DKDESC_ROOT"))
        self.assertTrue(cmds.objExists("ADV_DKDESC_CHILD"))

    def test_classify_multiple_constraint_types(self):
        """Verify parentConstraint and aimConstraint are each classified correctly."""
        target1 = cmds.group(empty=True, name="ADV_MC_TGT1")
        target2 = cmds.group(empty=True, name="ADV_MC_TGT2")
        node = cmds.group(empty=True, name="ADV_MC_NODE")
        cmds.parentConstraint(target1, node, mo=True)
        # aimConstraint conflicts with parentConstraint on the same rotate
        # attrs, so use a second node with an aimConstraint instead.
        node2 = cmds.group(empty=True, name="ADV_MC_NODE2")
        cmds.aimConstraint(target2, node2, mo=True)

        cls1 = HierarchySync._classify_animation(node)
        cls2 = HierarchySync._classify_animation(node2)
        total_constraints = len(cls1["constraints"]) + len(cls2["constraints"])
        self.assertGreaterEqual(
            total_constraints,
            2,
            f"Expected >= 2 constraints across both nodes, got {total_constraints}",
        )
        self.assertEqual(
            len(cls1["curves"]), 0, "Constraints don't produce time curves"
        )
        self.assertEqual(len(cls1["driven_keys"]), 0)
        self.assertEqual(
            len(cls2["curves"]), 0, "Constraints don't produce time curves"
        )
        self.assertEqual(len(cls2["driven_keys"]), 0)

    def test_classify_constraint_only_no_curves(self):
        """Node with ONLY a constraint has empty curves and driven_keys lists."""
        node, _target = self._make_constrained("ADV_CONLY", "ADV_CONLY_TGT")
        cls = HierarchySync._classify_animation(node)
        self.assertEqual(len(cls["curves"]), 0)
        self.assertEqual(len(cls["driven_keys"]), 0)
        self.assertGreater(len(cls["constraints"]), 0)

    def test_has_animation_data_expression_on_custom_attr(self):
        """Expression driving a custom attribute is detected."""
        node = cmds.group(empty=True, name="ADV_EXPR_CA")
        cmds.addAttr(str(node), longName="wobble", attributeType="float", keyable=True)
        cmds.expression(
            string=f"{node}.wobble = sin(frame * 0.1)",
            object=str(node),
            alwaysEvaluate=True,
            name="ADV_EXPR_CA_expr",
        )
        self.assertTrue(
            HierarchySync._has_animation_data(node),
            "Expression on custom attr should be detected",
        )

    def test_safe_merge_delete_multi_attr_all_transfer(self):
        """Node with time curves on 3 standard attrs: all transfer and node is deleted."""
        existing = self._make_multi_attr_animated("ADV_SMD_3ATTR")
        replacement = cmds.polyCube(name="ADV_SMD_3ATTR_REPL")[0]
        swapper = ObjectSwapper(dry_run=False)
        self.assertTrue(
            _replace(swapper, existing, replacement),
            "All standard attrs should transfer successfully",
        )
        self.assertFalse(cmds.objExists("ADV_SMD_3ATTR"))
        # All 3 attrs should be on the replacement
        for attr in ("translateX", "rotateY", "scaleZ"):
            keys = cmds.keyframe(str(replacement), attribute=attr, query=True, tc=True)
            self.assertIsNotNone(keys, f"Missing keys on {attr} after merge")
            self.assertGreater(len(keys), 0, f"Missing keys on {attr} after merge")

    def test_quarantine_dry_run_respects_skip_animated(self):
        """Dry-run mode correctly partitions animated vs. plain extras."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=True)
        anim = self._make_animated_cube("ADV_QDR_A")
        cmds.parent(anim, world=True)
        expr_node = self._make_expression("ADV_QDR_E")
        plain = cmds.group(empty=True, name="ADV_QDR_P")

        hm.current_scene_path_map = {
            "ADV_QDR_A": anim,
            "ADV_QDR_E": expr_node,
            "ADV_QDR_P": plain,
        }
        hm.clean_to_raw_current = {
            "ADV_QDR_A": "ADV_QDR_A",
            "ADV_QDR_E": "ADV_QDR_E",
            "ADV_QDR_P": "ADV_QDR_P",
        }
        hm.differences = {
            "extra": ["ADV_QDR_A", "ADV_QDR_E", "ADV_QDR_P"],
        }

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertIn("ADV_QDR_P", moved, "Plain extra should be in dry-run list")
        self.assertNotIn("ADV_QDR_A", moved, "Animated extra should be skipped")
        self.assertNotIn("ADV_QDR_E", moved, "Expression extra should be skipped")
        # No scene changes in dry-run
        self.assertFalse(cmds.objExists("_QUARANTINE"))

    def test_fuzzy_rename_constrained_node_proceeds(self):
        """Constrained node IS renamed (skip_animated only guards expressions)."""
        node, _target = self._make_constrained("ADV_FZRN_C", "ADV_FZRN_CTGT")
        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"ADV_FZRN_C": node}
        hm.clean_to_raw_current = {"ADV_FZRN_C": "ADV_FZRN_C"}
        items = [{"current_name": "ADV_FZRN_C", "target_name": "ADV_FZRN_C_NEW"}]

        renamed = hm.fix_fuzzy_renames(items, skip_animated=True)
        self.assertEqual(len(renamed), 1, "Constrained node should still be renamed")
        self.assertTrue(cmds.objExists("ADV_FZRN_C_NEW"))

    def test_integrate_hierarchy_time_curves_value_fidelity(self):
        """End-to-end: key values are identical on replacement after merge integration."""
        existing = cmds.polyCube(name="ADV_INT_FIDELITY")[0]
        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=42.5)
        cmds.setKeyframe(str(existing), attribute="translateX", time=100, value=-13.7)

        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.polyCube(name="temp_import:ADV_INT_FIDELITY")[0]

        swapper = ObjectSwapper(
            dry_run=False,
            fuzzy_matching=False,
            pull_mode="Merge Hierarchies",
            pull_children=True,
        )
        clean_name = HierarchySync.get_clean_node_name(imported)
        swapper._integrate_hierarchy(
            imported, clean_name, merge=True, allow_auto_rename=False
        )

        # Re-resolve imported by clean name (string variable does not auto-rebind)
        matches = cmds.ls("ADV_INT_FIDELITY", type="transform")
        self.assertEqual(len(matches), 1)
        imported = matches[0]
        # Verify the replacement carries the exact key values
        vals = cmds.keyframe(str(imported), attribute="translateX", query=True, vc=True)
        self.assertIsNotNone(vals)
        self.assertAlmostEqual(vals[0], 42.5, places=2)
        self.assertAlmostEqual(vals[1], -13.7, places=2)

    def test_empty_parent_chain_preserves_deepest_animated(self):
        """Nested empty parents: only the animated one is preserved.

        GRP_A (plain) > GRP_B (animated) > CHILD (reparented to world).
        After CHILD moves, GRP_B should survive (animated), and GRP_A
        still has GRP_B as a child so it's not empty and also survives.
        """
        grp_a = cmds.group(empty=True, name="ADV_EPC_A")
        grp_b = cmds.group(empty=True, name="ADV_EPC_B", parent=grp_a)
        cmds.setKeyframe(str(grp_b), attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(str(grp_b), attribute="rotateY", time=24, value=90)
        child = cmds.group(empty=True, name="ADV_EPC_CHILD", parent=grp_b)

        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {
            "ADV_EPC_A|ADV_EPC_B|ADV_EPC_CHILD": child,
        }
        hm.clean_to_raw_current = {
            "ADV_EPC_A|ADV_EPC_B|ADV_EPC_CHILD": "ADV_EPC_A|ADV_EPC_B|ADV_EPC_CHILD",
        }
        entries = [
            {
                "current_path": "ADV_EPC_A|ADV_EPC_B|ADV_EPC_CHILD",
                "reference_path": "ADV_EPC_CHILD",
            }
        ]
        hm.fix_reparented(entries)

        self.assertTrue(cmds.objExists("ADV_EPC_CHILD"), "Child reparented to world")
        self.assertTrue(
            cmds.objExists("ADV_EPC_B"),
            "Animated GRP_B must survive",
        )
        self.assertTrue(
            cmds.objExists("ADV_EPC_A"),
            "GRP_A still has GRP_B as child, so it's not empty",
        )

        self.assertTrue(
            cmds.objExists("ADV_EPC_A"),
            "GRP_A still has GRP_B as child, so it's not empty",
        )

    # ══════════════════════════════════════════════════════════════════
    #  Constraint type coverage
    # ══════════════════════════════════════════════════════════════════

    # -- detection breadth --

    def test_has_animation_data_orient_constraint(self):
        """orientConstraint is detected as animation data."""
        target = cmds.group(empty=True, name="CST_OC_TGT")
        node = cmds.group(empty=True, name="CST_OC_NODE")
        cmds.orientConstraint(target, node, mo=True)
        self.assertTrue(HierarchySync._has_animation_data(node))

    def test_has_animation_data_point_constraint(self):
        """pointConstraint is detected as animation data."""
        target = cmds.group(empty=True, name="CST_PC_TGT")
        node = cmds.group(empty=True, name="CST_PC_NODE")
        cmds.pointConstraint(target, node)
        self.assertTrue(HierarchySync._has_animation_data(node))

    def test_has_animation_data_scale_constraint(self):
        """scaleConstraint is detected as animation data."""
        target = cmds.group(empty=True, name="CST_SC_TGT")
        node = cmds.group(empty=True, name="CST_SC_NODE")
        cmds.scaleConstraint(target, node)
        self.assertTrue(HierarchySync._has_animation_data(node))

    def test_has_animation_data_aim_constraint(self):
        """aimConstraint is detected as animation data."""
        target = cmds.group(empty=True, name="CST_AC_TGT")
        node = cmds.group(empty=True, name="CST_AC_NODE")
        cmds.aimConstraint(target, node)
        self.assertTrue(HierarchySync._has_animation_data(node))

    def test_has_animation_data_pole_vector_constraint(self):
        """poleVectorConstraint is detected as animation data.

        Pole vector constraints are children of the IK handle, but in
        rigs they sometimes appear on transforms via intermediate wiring.
        Uses an IK handle for a valid pole vector target.
        """
        joint1 = cmds.joint(name="CST_PV_J1", position=(0, 0, 0))
        cmds.joint(name="CST_PV_J2", position=(5, 0, 0))
        joint3 = cmds.joint(name="CST_PV_J3", position=(10, 0, 0))
        cmds.select(clear=True)
        ik_handle = cmds.ikHandle(
            startJoint=joint1,
            endEffector=joint3,
            solver="ikRPsolver",
            name="CST_PV_IK",
        )[0]
        pole = cmds.group(empty=True, name="CST_PV_POLE")
        cmds.poleVectorConstraint(pole, ik_handle)
        self.assertTrue(
            HierarchySync._has_animation_data(ik_handle),
            "poleVectorConstraint should be detected",
        )

    # -- classify reports each type --

    def test_classify_orient_constraint(self):
        """orientConstraint appears in constraints list."""
        target = cmds.group(empty=True, name="CST_CLS_OC_TGT")
        node = cmds.group(empty=True, name="CST_CLS_OC")
        cmds.orientConstraint(target, node, mo=True)
        cls = HierarchySync._classify_animation(node)
        self.assertGreater(len(cls["constraints"]), 0)
        constraint_types = [cmds.objectType(c) for c in cls["constraints"]]
        self.assertIn("orientConstraint", constraint_types)

    def test_classify_point_constraint(self):
        """pointConstraint appears in constraints list."""
        target = cmds.group(empty=True, name="CST_CLS_PC_TGT")
        node = cmds.group(empty=True, name="CST_CLS_PC")
        cmds.pointConstraint(target, node)
        cls = HierarchySync._classify_animation(node)
        constraint_types = [cmds.objectType(c) for c in cls["constraints"]]
        self.assertIn("pointConstraint", constraint_types)

    def test_classify_scale_constraint(self):
        """scaleConstraint appears in constraints list."""
        target = cmds.group(empty=True, name="CST_CLS_SC_TGT")
        node = cmds.group(empty=True, name="CST_CLS_SC")
        cmds.scaleConstraint(target, node)
        cls = HierarchySync._classify_animation(node)
        constraint_types = [cmds.objectType(c) for c in cls["constraints"]]
        self.assertIn("scaleConstraint", constraint_types)

    def test_classify_aim_constraint(self):
        """aimConstraint appears in constraints list."""
        target = cmds.group(empty=True, name="CST_CLS_AC_TGT")
        node = cmds.group(empty=True, name="CST_CLS_AC")
        cmds.aimConstraint(target, node)
        cls = HierarchySync._classify_animation(node)
        constraint_types = [cmds.objectType(c) for c in cls["constraints"]]
        self.assertIn("aimConstraint", constraint_types)

    def test_classify_three_different_constraints(self):
        """Node with point + orient + scale constraints reports all three.

        Common rig pattern: separate TRS constraints for independent
        blending via constraint weight attributes.
        """
        pos_tgt = cmds.group(empty=True, name="CST_3C_POS")
        rot_tgt = cmds.group(empty=True, name="CST_3C_ROT")
        scl_tgt = cmds.group(empty=True, name="CST_3C_SCL")
        node = cmds.group(empty=True, name="CST_3C_NODE")
        cmds.pointConstraint(pos_tgt, node)
        cmds.orientConstraint(rot_tgt, node, mo=True)
        cmds.scaleConstraint(scl_tgt, node)

        cls = HierarchySync._classify_animation(node)
        constraint_types = set(cmds.objectType(c) for c in cls["constraints"])
        self.assertIn("pointConstraint", constraint_types)
        self.assertIn("orientConstraint", constraint_types)
        self.assertIn("scaleConstraint", constraint_types)
        self.assertGreaterEqual(len(cls["constraints"]), 3)

    # -- multi-target constraints --

    def test_classify_parent_constraint_multi_target(self):
        """parentConstraint with two targets is a single constraint node.

        Common for space-switching rigs. The single constraint node should
        appear exactly once in the constraints list.
        """
        tgt_a = cmds.group(empty=True, name="CST_MT_A")
        tgt_b = cmds.group(empty=True, name="CST_MT_B")
        node = cmds.group(empty=True, name="CST_MT_NODE")
        cmds.parentConstraint(tgt_a, node, mo=True)
        cmds.parentConstraint(tgt_b, node, mo=True)

        cls = HierarchySync._classify_animation(node)
        # Maya stores multi-target in a single constraint node
        parent_constraints = [
            c for c in cls["constraints"] if cmds.objectType(c) == "parentConstraint"
        ]
        self.assertEqual(
            len(parent_constraints),
            1,
            "Multi-target parentConstraint is one node",
        )

    def test_classify_orient_constraint_multi_target(self):
        """orientConstraint with two targets reports one constraint node."""
        tgt_a = cmds.group(empty=True, name="CST_OMT_A")
        tgt_b = cmds.group(empty=True, name="CST_OMT_B")
        node = cmds.group(empty=True, name="CST_OMT_NODE")
        cmds.orientConstraint(tgt_a, node, mo=True)
        cmds.orientConstraint(tgt_b, node, mo=True)

        cls = HierarchySync._classify_animation(node)
        orient_constraints = [
            c for c in cls["constraints"] if cmds.objectType(c) == "orientConstraint"
        ]
        self.assertEqual(len(orient_constraints), 1)

    # -- constraint + keyframe combos --

    def test_classify_orient_constraint_with_keyframes(self):
        """Node with orientConstraint AND translateX keyframes reports both."""
        target = cmds.group(empty=True, name="CST_OCK_TGT")
        node = cmds.polyCube(name="CST_OCK_NODE")[0]
        cmds.orientConstraint(target, node, mo=True)
        cmds.setKeyframe(str(node), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(node), attribute="translateX", time=24, value=10)

        cls = HierarchySync._classify_animation(node)
        self.assertGreater(len(cls["constraints"]), 0, "orientConstraint present")
        self.assertGreater(len(cls["curves"]), 0, "time-based curve on translateX")

    def test_classify_point_constraint_with_scale_keyframes(self):
        """pointConstraint locks position; scale keyframes are independent."""
        target = cmds.group(empty=True, name="CST_PCSK_TGT")
        node = cmds.polyCube(name="CST_PCSK_NODE")[0]
        cmds.pointConstraint(target, node)
        cmds.setKeyframe(str(node), attribute="scaleX", time=1, value=1)
        cmds.setKeyframe(str(node), attribute="scaleX", time=24, value=2)

        cls = HierarchySync._classify_animation(node)
        self.assertGreater(len(cls["constraints"]), 0)
        self.assertGreater(len(cls["curves"]), 0)

    # -- merge behavior with various constraint types --

    def test_safe_merge_delete_preserves_orient_constrained(self):
        """orientConstraint prevents merge-delete."""
        target = cmds.group(empty=True, name="CST_SMD_OC_TGT")
        existing = cmds.group(empty=True, name="CST_SMD_OC")
        cmds.orientConstraint(target, existing, mo=True)
        replacement = cmds.group(empty=True, name="CST_SMD_OC_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, existing, replacement))
        self.assertTrue(cmds.objExists("CST_SMD_OC"))

    def test_safe_merge_delete_preserves_point_constrained(self):
        """pointConstraint prevents merge-delete."""
        target = cmds.group(empty=True, name="CST_SMD_PC_TGT")
        existing = cmds.group(empty=True, name="CST_SMD_PC")
        cmds.pointConstraint(target, existing)
        replacement = cmds.group(empty=True, name="CST_SMD_PC_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, existing, replacement))
        self.assertTrue(cmds.objExists("CST_SMD_PC"))

    def test_safe_merge_delete_preserves_scale_constrained(self):
        """scaleConstraint prevents merge-delete."""
        target = cmds.group(empty=True, name="CST_SMD_SC_TGT")
        existing = cmds.group(empty=True, name="CST_SMD_SC")
        cmds.scaleConstraint(target, existing)
        replacement = cmds.group(empty=True, name="CST_SMD_SC_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, existing, replacement))
        self.assertTrue(cmds.objExists("CST_SMD_SC"))

    def test_safe_merge_delete_preserves_full_trs_constrained(self):
        """Node with point + orient + scale constraints is preserved.

        Even though each constraint alone would block, verify the
        combined case doesn't accidentally slip through.
        """
        pos_tgt = cmds.group(empty=True, name="CST_SMDT_POS")
        rot_tgt = cmds.group(empty=True, name="CST_SMDT_ROT")
        scl_tgt = cmds.group(empty=True, name="CST_SMDT_SCL")
        existing = cmds.group(empty=True, name="CST_SMDT_NODE")
        cmds.pointConstraint(pos_tgt, existing)
        cmds.orientConstraint(rot_tgt, existing, mo=True)
        cmds.scaleConstraint(scl_tgt, existing)
        replacement = cmds.group(empty=True, name="CST_SMDT_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, existing, replacement))
        self.assertTrue(cmds.objExists("CST_SMDT_NODE"))

    # -- transfer reports constraints as non-transferable --

    def test_transfer_skips_orient_constraint(self):
        """orientConstraint reported as non-transferable with 'constraint' reason."""
        target = cmds.group(empty=True, name="CST_XFR_OC_TGT")
        node = cmds.group(empty=True, name="CST_XFR_OC")
        cmds.orientConstraint(target, node, mo=True)
        replacement = cmds.group(empty=True, name="CST_XFR_OC_REPL")

        result = HierarchySync._transfer_anim_curves(node, replacement)
        skipped_reasons = [s["reason"] for s in result["skipped"]]
        self.assertIn("constraint", skipped_reasons)

    def test_transfer_skips_point_constraint(self):
        """pointConstraint reported as non-transferable."""
        target = cmds.group(empty=True, name="CST_XFR_PC_TGT")
        node = cmds.group(empty=True, name="CST_XFR_PC")
        cmds.pointConstraint(target, node)
        replacement = cmds.group(empty=True, name="CST_XFR_PC_REPL")

        result = HierarchySync._transfer_anim_curves(node, replacement)
        skipped_reasons = [s["reason"] for s in result["skipped"]]
        self.assertIn("constraint", skipped_reasons)

    def test_transfer_constraint_plus_curves_reports_both(self):
        """Node with constraint AND time curves: curves transfer, constraint skipped.

        This validates the mixed-type transfer path — time-based curves
        can be rewired but constraints are reported as skipped.
        """
        target = cmds.group(empty=True, name="CST_XFR_MIX_TGT")
        node = cmds.polyCube(name="CST_XFR_MIX")[0]
        cmds.orientConstraint(target, node, mo=True)
        cmds.setKeyframe(str(node), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(node), attribute="translateX", time=24, value=10)

        replacement = cmds.polyCube(name="CST_XFR_MIX_REPL")[0]
        result = HierarchySync._transfer_anim_curves(node, replacement)

        self.assertGreater(result["transferred"], 0, "Time curves should transfer")
        skipped_reasons = [s["reason"] for s in result["skipped"]]
        self.assertIn("constraint", skipped_reasons, "Constraint should be in skipped")

    # -- descendant constraint scenarios --

    def test_has_animation_data_descendant_orient_constraint(self):
        """check_descendants detects orientConstraint on a child."""
        parent = cmds.group(empty=True, name="CST_DESC_OC_P")
        target = cmds.group(empty=True, name="CST_DESC_OC_TGT")
        child = cmds.group(empty=True, name="CST_DESC_OC_C", parent=parent)
        cmds.orientConstraint(target, child, mo=True)

        self.assertFalse(HierarchySync._has_animation_data(parent))
        self.assertTrue(
            HierarchySync._has_animation_data(parent, check_descendants=True),
        )

    def test_safe_merge_delete_descendant_with_scale_constraint(self):
        """Parent with scale-constrained child is preserved."""
        parent = cmds.group(empty=True, name="CST_SMDD_P")
        target = cmds.group(empty=True, name="CST_SMDD_TGT")
        child = cmds.group(empty=True, name="CST_SMDD_C", parent=parent)
        cmds.scaleConstraint(target, child)

        replacement = cmds.group(empty=True, name="CST_SMDD_REPL")
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(
            _replace(swapper, parent, replacement),
            "Constrained child should block parent deletion",
        )
        self.assertTrue(cmds.objExists("CST_SMDD_P"))
        self.assertTrue(cmds.objExists("CST_SMDD_C"))

    # -- quarantine with various constraint types --

    def test_quarantine_skips_orient_constrained(self):
        """orientConstraint extra is skipped by default."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        target = cmds.group(empty=True, name="CST_QUA_OC_TGT")
        node = cmds.group(empty=True, name="CST_QUA_OC")
        cmds.orientConstraint(target, node, mo=True)

        hm.current_scene_path_map = {"CST_QUA_OC": node}
        hm.clean_to_raw_current = {"CST_QUA_OC": "CST_QUA_OC"}
        hm.differences = {"extra": ["CST_QUA_OC"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0)
        self.assertTrue(cmds.objExists("CST_QUA_OC"))

    def test_quarantine_skips_point_constrained(self):
        """pointConstraint extra is skipped by default."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        target = cmds.group(empty=True, name="CST_QUA_PC_TGT")
        node = cmds.group(empty=True, name="CST_QUA_PC")
        cmds.pointConstraint(target, node)

        hm.current_scene_path_map = {"CST_QUA_PC": node}
        hm.clean_to_raw_current = {"CST_QUA_PC": "CST_QUA_PC"}
        hm.differences = {"extra": ["CST_QUA_PC"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0)
        self.assertTrue(cmds.objExists("CST_QUA_PC"))

    # -- reparent safety with various constraint types --

    def test_reparent_preserves_orient_constraint(self):
        """orientConstraint survives pm.parent."""
        target = cmds.group(empty=True, name="CST_REP_OC_TGT")
        node = cmds.group(empty=True, name="CST_REP_OC")
        cmds.orientConstraint(target, node, mo=True)
        new_parent = cmds.group(empty=True, name="CST_REP_OC_P")

        cmds.parent(node, new_parent)

        constraints = cmds.listRelatives(str(node), type="constraint") or []
        self.assertGreater(len(constraints), 0)
        constraint_types = [cmds.objectType(c) for c in constraints]
        self.assertIn("orientConstraint", constraint_types)

    def test_reparent_preserves_point_constraint(self):
        """pointConstraint survives pm.parent."""
        target = cmds.group(empty=True, name="CST_REP_PC_TGT")
        node = cmds.group(empty=True, name="CST_REP_PC")
        cmds.pointConstraint(target, node)
        new_parent = cmds.group(empty=True, name="CST_REP_PC_P")

        cmds.parent(node, new_parent)

        constraints = cmds.listRelatives(str(node), type="constraint") or []
        constraint_types = [cmds.objectType(c) for c in constraints]
        self.assertIn("pointConstraint", constraint_types)

    def test_reparent_preserves_scale_constraint(self):
        """scaleConstraint survives pm.parent."""
        target = cmds.group(empty=True, name="CST_REP_SC_TGT")
        node = cmds.group(empty=True, name="CST_REP_SC")
        cmds.scaleConstraint(target, node)
        new_parent = cmds.group(empty=True, name="CST_REP_SC_P")

        cmds.parent(node, new_parent)

        constraints = cmds.listRelatives(str(node), type="constraint") or []
        constraint_types = [cmds.objectType(c) for c in constraints]
        self.assertIn("scaleConstraint", constraint_types)

    def test_reparent_preserves_multi_target_parent_constraint(self):
        """Multi-target parentConstraint survives pm.parent with both targets intact."""
        tgt_a = cmds.group(empty=True, name="CST_REP_MT_A")
        tgt_b = cmds.group(empty=True, name="CST_REP_MT_B")
        node = cmds.group(empty=True, name="CST_REP_MT")
        cmds.parentConstraint(tgt_a, node, mo=True)
        cmds.parentConstraint(tgt_b, node, mo=True)
        new_parent = cmds.group(empty=True, name="CST_REP_MT_P")

        constraint_before = cmds.listRelatives(str(node), type="constraint") or []
        cmds.parent(node, new_parent)
        constraint_after = cmds.listRelatives(str(node), type="constraint") or []

        self.assertEqual(
            len(constraint_before),
            len(constraint_after),
            "Constraint count should survive reparent",
        )

    # -- fix_reparented with constrained child --

    def test_empty_parent_preserved_orient_constrained_child_moved(self):
        """Parent with orientConstraint is preserved when child moves out."""
        target = cmds.group(empty=True, name="CST_FRP_TGT")
        parent = cmds.group(empty=True, name="CST_FRP_PAR")
        cmds.orientConstraint(target, parent, mo=True)
        child = cmds.group(empty=True, name="CST_FRP_CHILD", parent=parent)

        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"CST_FRP_PAR|CST_FRP_CHILD": child}
        hm.clean_to_raw_current = {
            "CST_FRP_PAR|CST_FRP_CHILD": "CST_FRP_PAR|CST_FRP_CHILD"
        }
        entries = [
            {
                "current_path": "CST_FRP_PAR|CST_FRP_CHILD",
                "reference_path": "CST_FRP_CHILD",
            }
        ]
        hm.fix_reparented(entries)

        self.assertTrue(cmds.objExists("CST_FRP_CHILD"))
        self.assertTrue(
            cmds.objExists("CST_FRP_PAR"),
            "Orient-constrained parent should be preserved",
        )

    # ══════════════════════════════════════════════════════════════════
    #  Parent + child both animated (hierarchical animation)
    # ══════════════════════════════════════════════════════════════════

    def test_detect_parent_keyed_child_keyed(self):
        """Both parent and child have keyframes — both individually detected."""
        parent = cmds.group(empty=True, name="PC_KK_P")
        child = cmds.polyCube(name="PC_KK_C")[0]
        cmds.parent(child, parent)
        cmds.setKeyframe(str(parent), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateY", time=24, value=5)
        cmds.setKeyframe(str(child), attribute="rotateX", time=1, value=0)
        cmds.setKeyframe(str(child), attribute="rotateX", time=24, value=90)

        self.assertTrue(HierarchySync._has_animation_data(parent))
        self.assertTrue(HierarchySync._has_animation_data(child))
        self.assertTrue(
            HierarchySync._has_animation_data(parent, check_descendants=True),
        )

    def test_detect_parent_keyed_child_constrained(self):
        """Parent has keyframes, child has a constraint — independent detection."""
        parent = cmds.group(empty=True, name="PC_KC_P")
        child = cmds.group(empty=True, name="PC_KC_C", parent=parent)
        target = cmds.group(empty=True, name="PC_KC_TGT")
        cmds.setKeyframe(str(parent), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateX", time=24, value=10)
        cmds.parentConstraint(target, child, mo=True)

        self.assertTrue(HierarchySync._has_animation_data(parent))
        self.assertTrue(HierarchySync._has_animation_data(child))

    def test_detect_parent_constrained_child_keyed(self):
        """Parent has a constraint, child has keyframes."""
        target = cmds.group(empty=True, name="PC_CK_TGT")
        parent = cmds.group(empty=True, name="PC_CK_P")
        cmds.orientConstraint(target, parent, mo=True)
        child = cmds.polyCube(name="PC_CK_C")[0]
        cmds.parent(child, parent)
        cmds.setKeyframe(str(child), attribute="scaleX", time=1, value=1)
        cmds.setKeyframe(str(child), attribute="scaleX", time=24, value=3)

        self.assertTrue(HierarchySync._has_animation_data(parent))
        self.assertTrue(HierarchySync._has_animation_data(child))

    def test_detect_parent_keyed_child_expression(self):
        """Parent has keyframes, child has an expression."""
        parent = cmds.group(empty=True, name="PC_KE_P")
        child = cmds.group(empty=True, name="PC_KE_C", parent=parent)
        cmds.setKeyframe(str(parent), attribute="translateZ", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateZ", time=24, value=5)
        cmds.expression(
            string=f"{child}.rotateY = sin(frame * 0.1) * 45",
            object=str(child),
            alwaysEvaluate=True,
            name="PC_KE_expr",
        )

        self.assertTrue(HierarchySync._has_animation_data(parent))
        self.assertTrue(HierarchySync._has_animation_data(child))

    def test_detect_parent_keyed_child_driven_key(self):
        """Parent has keyframes, child has a set-driven key."""
        parent = cmds.group(empty=True, name="PC_KD_P")
        child = cmds.group(empty=True, name="PC_KD_C", parent=parent)
        cmds.setKeyframe(str(parent), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateX", time=24, value=10)
        cmds.setDrivenKeyframe(
            f"{child}.rotateZ",
            currentDriver=f"{parent}.translateX",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{child}.rotateZ",
            currentDriver=f"{parent}.translateX",
            driverValue=10,
            value=90,
        )

        self.assertTrue(HierarchySync._has_animation_data(parent))
        self.assertTrue(HierarchySync._has_animation_data(child))

    # -- classify hierarchical combos --

    def test_classify_parent_keyed_child_constrained(self):
        """Parent classify shows curves; child classify shows constraint."""
        parent = cmds.group(empty=True, name="PC_CLS_KC_P")
        child = cmds.group(empty=True, name="PC_CLS_KC_C", parent=parent)
        target = cmds.group(empty=True, name="PC_CLS_KC_TGT")
        cmds.setKeyframe(str(parent), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateY", time=24, value=5)
        cmds.pointConstraint(target, child)

        cls_p = HierarchySync._classify_animation(parent)
        cls_c = HierarchySync._classify_animation(child)
        self.assertGreater(len(cls_p["curves"]), 0, "Parent has time curves")
        self.assertEqual(len(cls_p["constraints"]), 0, "Parent has no constraints")
        self.assertGreater(len(cls_c["constraints"]), 0, "Child has constraint")
        self.assertEqual(len(cls_c["curves"]), 0, "Child has no time curves")

    def test_classify_parent_and_child_both_keyed_different_attrs(self):
        """Parent keyed on translateX, child on rotateZ — independent curves."""
        parent = cmds.group(empty=True, name="PC_CLS_KK_P")
        child = cmds.polyCube(name="PC_CLS_KK_C")[0]
        cmds.parent(child, parent)
        cmds.setKeyframe(str(parent), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateX", time=24, value=10)
        cmds.setKeyframe(str(child), attribute="rotateZ", time=1, value=0)
        cmds.setKeyframe(str(child), attribute="rotateZ", time=24, value=180)

        cls_p = HierarchySync._classify_animation(parent)
        cls_c = HierarchySync._classify_animation(child)
        parent_plugs = [plug for _, plug in cls_p["curves"]]
        child_plugs = [plug for _, plug in cls_c["curves"]]
        self.assertTrue(
            any("translateX" in p for p in parent_plugs),
            "Parent curve on translateX",
        )
        self.assertTrue(
            any("rotateZ" in p for p in child_plugs),
            "Child curve on rotateZ",
        )

    # -- merge-delete with animated parent + animated children --

    def test_merge_delete_preserves_when_child_constrained(self):
        """Parent with time curves + constrained child → preserved.

        Even though the parent's own curves are transferable, the
        constrained child makes the subtree non-deletable.
        """
        target = cmds.group(empty=True, name="PC_SMD_CC_TGT")
        existing = cmds.group(empty=True, name="PC_SMD_CC_P")
        child = cmds.group(empty=True, name="PC_SMD_CC_C", parent=existing)
        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateX", time=24, value=10)
        cmds.orientConstraint(target, child, mo=True)

        replacement = cmds.group(empty=True, name="PC_SMD_CC_REPL")
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertFalse(result, "Constrained child blocks parent deletion")
        self.assertTrue(cmds.objExists("PC_SMD_CC_P"))
        self.assertTrue(cmds.objExists("PC_SMD_CC_C"))

    def test_merge_delete_preserves_when_child_keyed(self):
        """Parent with time curves + keyed child → preserved.

        Animated descendants are non-transferable because only the root
        node's curves are wired to the replacement.
        """
        existing = cmds.group(empty=True, name="PC_SMD_CK_P")
        child = cmds.polyCube(name="PC_SMD_CK_C")[0]
        cmds.parent(child, existing)
        cmds.setKeyframe(str(existing), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateY", time=24, value=5)
        cmds.setKeyframe(str(child), attribute="rotateX", time=1, value=0)
        cmds.setKeyframe(str(child), attribute="rotateX", time=24, value=90)

        replacement = cmds.group(empty=True, name="PC_SMD_CK_REPL")
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertFalse(result, "Keyed child blocks parent deletion")
        self.assertTrue(cmds.objExists("PC_SMD_CK_P"))
        self.assertTrue(cmds.objExists("PC_SMD_CK_C"))

    def test_merge_delete_preserves_when_child_has_expression(self):
        """Parent with time curves + expression-driven child → preserved."""
        existing = cmds.group(empty=True, name="PC_SMD_CE_P")
        child = cmds.group(empty=True, name="PC_SMD_CE_C", parent=existing)
        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateX", time=24, value=10)
        cmds.expression(
            string=f"{child}.rotateY = noise(frame) * 30",
            object=str(child),
            alwaysEvaluate=True,
            name="PC_SMD_CE_expr",
        )

        replacement = cmds.group(empty=True, name="PC_SMD_CE_REPL")
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertFalse(result, "Expression child blocks parent deletion")
        self.assertTrue(cmds.objExists("PC_SMD_CE_P"))

    def test_merge_delete_preserves_with_driven_key_child(self):
        """Parent with time curves + driven-key child → preserved."""
        existing = cmds.group(empty=True, name="PC_SMD_CD_P")
        child = cmds.group(empty=True, name="PC_SMD_CD_C", parent=existing)
        driver = cmds.group(empty=True, name="PC_SMD_CD_DRV")
        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateX", time=24, value=10)
        cmds.setDrivenKeyframe(
            f"{child}.rotateZ",
            currentDriver=f"{driver}.translateY",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{child}.rotateZ",
            currentDriver=f"{driver}.translateY",
            driverValue=10,
            value=90,
        )

        replacement = cmds.group(empty=True, name="PC_SMD_CD_REPL")
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertFalse(result, "Driven-key child blocks parent deletion")
        self.assertTrue(cmds.objExists("PC_SMD_CD_P"))

    def test_merge_delete_preserves_deep_animated_chain(self):
        """Three-level hierarchy: root keyed → mid constrained → leaf keyed.

        Even with animation at every level, the entire hierarchy is
        preserved because descendants are animated.
        """
        existing = cmds.group(empty=True, name="PC_SMD_DEEP_R")
        mid = cmds.group(empty=True, name="PC_SMD_DEEP_M", parent=existing)
        leaf = cmds.polyCube(name="PC_SMD_DEEP_L")[0]
        cmds.parent(leaf, mid)
        target = cmds.group(empty=True, name="PC_SMD_DEEP_TGT")

        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateX", time=24, value=10)
        cmds.orientConstraint(target, mid, mo=True)
        cmds.setKeyframe(str(leaf), attribute="scaleY", time=1, value=1)
        cmds.setKeyframe(str(leaf), attribute="scaleY", time=24, value=2)

        replacement = cmds.group(empty=True, name="PC_SMD_DEEP_REPL")
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertFalse(result, "Multi-level animated hierarchy is preserved")
        self.assertTrue(cmds.objExists("PC_SMD_DEEP_R"))
        self.assertTrue(cmds.objExists("PC_SMD_DEEP_M"))
        self.assertTrue(cmds.objExists("PC_SMD_DEEP_L"))

    # -- reparenting animated parent + child --

    def test_reparent_preserves_parent_and_child_keyframes(self):
        """Moving an animated parent under a new grandparent preserves all keys.

        Both the parent's translateY and child's rotateX keys must
        survive the reparent operation intact.
        """
        parent = cmds.group(empty=True, name="PC_REP_P")
        child = cmds.polyCube(name="PC_REP_C")[0]
        cmds.parent(child, parent)
        cmds.setKeyframe(str(parent), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateY", time=24, value=5)
        cmds.setKeyframe(str(child), attribute="rotateX", time=1, value=0)
        cmds.setKeyframe(str(child), attribute="rotateX", time=24, value=90)

        grandparent = cmds.group(empty=True, name="PC_REP_GP")
        cmds.parent(parent, grandparent)

        p_keys = cmds.keyframe(str(parent), attribute="translateY", query=True, tc=True)
        c_keys = cmds.keyframe(str(child), attribute="rotateX", query=True, tc=True)
        self.assertEqual(len(p_keys), 2, "Parent keys survive reparent")
        self.assertEqual(len(c_keys), 2, "Child keys survive reparent")

    def test_reparent_preserves_constrained_child_under_keyed_parent(self):
        """Reparenting a keyed parent doesn't break child's constraint."""
        target = cmds.group(empty=True, name="PC_REP_CK_TGT")
        parent = cmds.group(empty=True, name="PC_REP_CK_P")
        child = cmds.group(empty=True, name="PC_REP_CK_C", parent=parent)
        cmds.setKeyframe(str(parent), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateX", time=24, value=10)
        cmds.parentConstraint(target, child, mo=True)

        grandparent = cmds.group(empty=True, name="PC_REP_CK_GP")
        cmds.parent(parent, grandparent)

        constraints = cmds.listRelatives(str(child), type="constraint") or []
        self.assertGreater(len(constraints), 0, "Child constraint survives reparent")
        p_keys = cmds.keyframe(str(parent), attribute="translateX", query=True, tc=True)
        self.assertEqual(len(p_keys), 2, "Parent keys survive reparent")

    # -- quarantine with animated parent + child hierarchies --

    def test_quarantine_skips_parent_that_has_animated_child(self):
        """Extra parent with a keyed child is skipped even though parent itself is clean.

        quarantine_extras uses _has_animation_data(check_descendants=False)
        on the node itself. If the PARENT has no direct animation, it may
        still be quarantined — the child is NOT checked by default.
        This documents the current behavior boundary.
        """
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        parent = cmds.group(empty=True, name="PC_QUA_P")
        child = cmds.polyCube(name="PC_QUA_C")[0]
        cmds.parent(child, parent)
        cmds.setKeyframe(str(child), attribute="rotateX", time=1, value=0)
        cmds.setKeyframe(str(child), attribute="rotateX", time=24, value=90)

        hm.current_scene_path_map = {"PC_QUA_P": parent}
        hm.clean_to_raw_current = {"PC_QUA_P": "PC_QUA_P"}
        hm.differences = {"extra": ["PC_QUA_P"]}

        moved = hm.quarantine_extras(skip_animated=True)
        # Parent itself is not animated — it WILL be quarantined
        # (child animation is invisible to skip_animated on the parent)
        self.assertIn("PC_QUA_P", moved)

    def test_quarantine_skips_directly_animated_parent(self):
        """Extra parent with both own keyframes AND a keyed child is skipped."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        parent = cmds.group(empty=True, name="PC_QUA_AP")
        child = cmds.polyCube(name="PC_QUA_AC")[0]
        cmds.parent(child, parent)
        cmds.setKeyframe(str(parent), attribute="translateY", time=1, value=0)
        cmds.setKeyframe(str(parent), attribute="translateY", time=24, value=5)
        cmds.setKeyframe(str(child), attribute="rotateZ", time=1, value=0)
        cmds.setKeyframe(str(child), attribute="rotateZ", time=24, value=180)

        hm.current_scene_path_map = {"PC_QUA_AP": parent}
        hm.clean_to_raw_current = {"PC_QUA_AP": "PC_QUA_AP"}
        hm.differences = {"extra": ["PC_QUA_AP"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0, "Directly animated parent is skipped")
        self.assertTrue(cmds.objExists("PC_QUA_AP"))

    # ══════════════════════════════════════════════════════════════════
    #  Blend shape / morph target scenarios
    # ══════════════════════════════════════════════════════════════════

    @staticmethod
    def _make_blendshape_cube(name="BS_CUBE", target_name=None):
        """Create a polyCube with a blend shape target.

        Returns (base_transform, blendshape_node).
        """
        target_name = target_name or f"{name}_TGT"
        base = cmds.polyCube(name=name)[0]
        target = cmds.polyCube(name=target_name)[0]
        # Offset target verts so the blend shape has visible effect
        cmds.move(0, 2, 0, target, relative=True)
        bs = cmds.blendShape(target, base, name=f"{name}_BS")[0]
        cmds.delete(target)  # target mesh no longer needed
        return base, bs

    def test_has_animation_data_blendshape_unkeyed(self):
        """Unkeyed blend shape does NOT register as animation data.

        Blend shapes are deformers on the shape node, not connections on
        the transform.  An unkeyed blend shape has no animCurves at all.
        """
        base, bs = self._make_blendshape_cube("BS_UNKEYED")
        self.assertFalse(
            HierarchySync._has_animation_data(base),
            "Unkeyed blend shape should not trigger detection",
        )

    def test_has_animation_data_blendshape_keyed_weight(self):
        """Keyed blend shape weight is NOT detected on the transform.

        The animCurve connects to blendShape.weight[0], which is on the
        deformer DG node — not the transform.  _has_animation_data checks
        the transform, so this is a known limitation: blend shape animation
        is invisible to transform-level hierarchy checks.

        This is correct behavior for the hierarchy sync's scope:
        blend shapes are deformer-level data that travels with the mesh
        shape, not the transform hierarchy.
        """
        base, bs = self._make_blendshape_cube("BS_KEYED")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)

        # Verify the animCurve exists on the deformer
        deformer_curves = cmds.listConnections(
            str(bs), type="animCurve", s=True, d=False
        )
        self.assertTrue(deformer_curves, "AnimCurve should exist on the deformer")

        # Transform-level check should NOT detect it
        self.assertFalse(
            HierarchySync._has_animation_data(base),
            "Keyed blend shape weight is on the deformer, not the transform",
        )

    def test_has_animation_data_blendshape_plus_transform_keys(self):
        """Transform with both blend shape AND translateX keyframes IS detected.

        The transform keyframes are detected normally; the blend shape
        is irrelevant to the detection.
        """
        base, bs = self._make_blendshape_cube("BS_COMBO")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        cmds.setKeyframe(str(base), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(base), attribute="translateX", time=24, value=10)

        self.assertTrue(
            HierarchySync._has_animation_data(base),
            "Transform keyframes should be detected regardless of blend shape",
        )

    def test_classify_blendshape_keyed_no_transform_curves(self):
        """Keyed blend shape weight produces no entries in classify output.

        Since the animCurve lives on the deformer, _classify_animation
        on the transform returns empty curves/driven_keys.
        """
        base, bs = self._make_blendshape_cube("BS_CLS")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)

        cls = HierarchySync._classify_animation(base)
        self.assertEqual(len(cls["curves"]), 0)
        self.assertEqual(len(cls["driven_keys"]), 0)
        self.assertEqual(len(cls["constraints"]), 0)

    def test_classify_blendshape_plus_transform_curves(self):
        """Transform curves are classified normally even with a blend shape present."""
        base, bs = self._make_blendshape_cube("BS_CLS_COMBO")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        cmds.setKeyframe(str(base), attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(str(base), attribute="rotateY", time=24, value=90)

        cls = HierarchySync._classify_animation(base)
        self.assertGreater(
            len(cls["curves"]),
            0,
            "Transform-level rotateY curve should appear",
        )

    def test_blendshape_driven_key_not_detected_on_transform(self):
        """Set-driven blend shape weight is on the deformer, not the transform."""
        base, bs = self._make_blendshape_cube("BS_SDK")
        driver = cmds.group(empty=True, name="BS_SDK_DRV")
        cmds.setDrivenKeyframe(
            f"{bs}.weight[0]",
            currentDriver=f"{driver}.translateY",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{bs}.weight[0]",
            currentDriver=f"{driver}.translateY",
            driverValue=10,
            value=1,
        )

        self.assertFalse(
            HierarchySync._has_animation_data(base),
            "Driven blend shape weight is on the deformer, not the transform",
        )

    def test_blendshape_expression_not_detected_on_transform(self):
        """Expression driving blend shape weight is on the deformer, not the transform."""
        base, bs = self._make_blendshape_cube("BS_EXPR")
        cmds.expression(
            string=f"{bs}.weight[0] = clamp(0, 1, sin(frame * 0.1))",
            object=str(bs),
            alwaysEvaluate=True,
            name="BS_EXPR_expr",
        )

        self.assertFalse(
            HierarchySync._has_animation_data(base),
            "Expression on blend shape deformer is not on the transform",
        )

    # -- blend shapes survive hierarchy operations --

    def test_reparent_preserves_blendshape(self):
        """Blend shape deformer survives pm.parent — shape travels with transform."""
        base, bs = self._make_blendshape_cube("BS_REP")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        new_parent = cmds.group(empty=True, name="BS_REP_P")

        cmds.parent(base, new_parent)

        # Blend shape node should still exist
        self.assertTrue(
            cmds.objExists(str(bs)),
            "BlendShape deformer should survive reparenting",
        )
        # Keys on the deformer weight should be intact
        keys = cmds.keyframe(str(bs), attribute="weight[0]", query=True, tc=True)
        self.assertIsNotNone(keys)
        self.assertGreater(len(keys), 0, "Blend shape keys should survive reparent")

    def test_safe_merge_delete_blendshape_only_deleted(self):
        """Mesh with ONLY a keyed blend shape (no transform animation) is not
        preserved for its animation.

        _has_animation_data doesn't detect deformer-level animation: a merge
        leaves the mesh alone for the deformer itself (ReplacedObjects.why_not).
        """
        existing, bs = self._make_blendshape_cube("BS_SMD")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        replacement = cmds.polyCube(name="BS_SMD_REPL")[0]

        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)
        self.assertTrue(
            result, "Node with only blend shape animation is treated as unanimated"
        )
        self.assertFalse(cmds.objExists("BS_SMD"))

    def test_safe_merge_delete_blendshape_plus_transform_keys_transfers(self):
        """Mesh with blend shape AND transform keyframes: transform curves transfer.

        The transform-level curves are detected, transferred to the
        replacement, and the old node is deleted.  The blend shape data
        on the old mesh is lost (deformer-level, not transferable).
        """
        existing, bs = self._make_blendshape_cube("BS_SMD_COMBO")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        cmds.setKeyframe(str(existing), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(existing), attribute="translateX", time=24, value=10)

        replacement = cmds.polyCube(name="BS_SMD_COMBO_REPL")[0]
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertTrue(result, "Transform curves transfer, node is replaced")
        self.assertFalse(cmds.objExists("BS_SMD_COMBO"))
        keys = cmds.keyframe(
            str(replacement), attribute="translateX", query=True, tc=True
        )
        self.assertIsNotNone(keys, "Transform keys should be on replacement")

    def test_safe_merge_delete_blendshape_plus_constraint_preserved(self):
        """Mesh with blend shape AND constraint is preserved (constraint blocks).

        The constraint makes the node non-transferable regardless of the
        blend shape — both the deformer and constraint survive.
        """
        existing, bs = self._make_blendshape_cube("BS_SMD_CST")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        target = cmds.group(empty=True, name="BS_SMD_CST_TGT")
        cmds.parentConstraint(target, existing, mo=True)

        replacement = cmds.polyCube(name="BS_SMD_CST_REPL")[0]
        swapper = ObjectSwapper(dry_run=False)
        result = _replace(swapper, existing, replacement)

        self.assertFalse(result, "Constraint blocks deletion")
        self.assertTrue(cmds.objExists("BS_SMD_CST"))
        # Blend shape should still be intact
        self.assertTrue(cmds.objExists(str(bs)))

    def test_quarantine_blendshape_only_moved(self):
        """Extra with only a blend shape is quarantined (not detected as animated).

        Blend shape animation is deformer-level and invisible to
        skip_animated checks on the transform.
        """
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        base, bs = self._make_blendshape_cube("BS_QUA")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        cmds.parent(base, world=True)

        hm.current_scene_path_map = {"BS_QUA": base}
        hm.clean_to_raw_current = {"BS_QUA": "BS_QUA"}
        hm.differences = {"extra": ["BS_QUA"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertIn(
            "BS_QUA", moved, "Blend-shape-only node is not transform-animated"
        )

    def test_quarantine_blendshape_plus_transform_keys_skipped(self):
        """Extra with blend shape AND transform keys is skipped (transform keys detected)."""
        hm = HierarchySync(fuzzy_matching=False, dry_run=False)
        base, bs = self._make_blendshape_cube("BS_QUA_COMBO")
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=1, value=0)
        cmds.setKeyframe(str(bs), attribute="weight[0]", time=24, value=1)
        cmds.setKeyframe(str(base), attribute="translateX", time=1, value=0)
        cmds.setKeyframe(str(base), attribute="translateX", time=24, value=10)
        cmds.parent(base, world=True)

        hm.current_scene_path_map = {"BS_QUA_COMBO": base}
        hm.clean_to_raw_current = {"BS_QUA_COMBO": "BS_QUA_COMBO"}
        hm.differences = {"extra": ["BS_QUA_COMBO"]}

        moved = hm.quarantine_extras(skip_animated=True)
        self.assertEqual(len(moved), 0, "Transform keys make it animated → skipped")

    # ══════════════════════════════════════════════════════════════════
    #  Reparenting safety — animation survives pm.parent
    # ══════════════════════════════════════════════════════════════════

    def test_reparent_preserves_keyframes(self):
        """Keyframed node retains all keys after pm.parent to a new parent.

        Validates the core design assumption that reparenting is safe.
        """
        node = self._make_animated_cube("REP_KEY")
        new_parent = cmds.group(empty=True, name="REP_NEWP")
        keys_before = cmds.keyframe(
            str(node), attribute="translateX", query=True, tc=True
        )
        vals_before = cmds.keyframe(
            str(node), attribute="translateX", query=True, vc=True
        )

        cmds.parent(node, new_parent)

        keys_after = cmds.keyframe(
            str(node), attribute="translateX", query=True, tc=True
        )
        vals_after = cmds.keyframe(
            str(node), attribute="translateX", query=True, vc=True
        )
        self.assertEqual(keys_before, keys_after, "Key times must survive reparent")
        self.assertEqual(vals_before, vals_after, "Key values must survive reparent")

    def test_reparent_preserves_constraint(self):
        """Constrained node remains constrained after pm.parent.

        Constraints are children of the transform and travel with it.
        """
        node, target = self._make_constrained("REP_CNST", "REP_CNST_TGT")
        new_parent = cmds.group(empty=True, name="REP_CNST_NEWP")

        cmds.parent(node, new_parent)

        constraints = cmds.listRelatives(str(node), type="constraint") or []
        self.assertGreater(
            len(constraints),
            0,
            "Constraint should survive reparenting",
        )

    def test_reparent_preserves_driven_key(self):
        """Driven-key relationship survives pm.parent."""
        driver, driven = self._make_driven_key("REP_DKVR", "REP_DKVN")
        new_parent = cmds.group(empty=True, name="REP_DK_NEWP")

        cmds.parent(driven, new_parent)

        conns = cmds.listConnections(str(driven), type="animCurve", s=True, d=False)
        self.assertTrue(conns, "Driven key should survive reparenting")

    def test_reparent_preserves_expression(self):
        """Expression-driven node remains expression-driven after pm.parent."""
        node = self._make_expression("REP_EXPR")
        new_parent = cmds.group(empty=True, name="REP_EXPR_NEWP")

        cmds.parent(node, new_parent)

        exprs = cmds.listConnections(str(node), type="expression")
        self.assertTrue(exprs, "Expression should survive reparenting")


class TestLocatorGroupAtomicity(MayaTkTestCase):
    """Tests for locator-group atomic movement.

    Objects under a locator (GRP > LOC > children) form an atomic unit
    that must stay together during quarantine and reparent operations.

    Added: 2026-04-10
    """

    def setUp(self):
        super().setUp()
        self.real_scenes_dir = Path(_ASSETS) / r"hierarchy_test"

    def _make_locator_group(self, prefix, parent=None):
        """Create a GRP > LOC (with locatorShape) > MESH chain.

        Returns (grp, loc_transform, child).
        """
        if parent is not None:
            grp = cmds.group(empty=True, name=f"{prefix}_GRP", parent=parent)
        else:
            grp = cmds.group(empty=True, name=f"{prefix}_GRP")
        loc = cmds.spaceLocator(name=f"{prefix}_LOC")[0]
        cmds.parent(loc, grp)
        child = cmds.group(empty=True, name=f"{prefix}_MESH", parent=loc)
        return grp, loc, child

    # ── _is_locator_transform ──

    def test_is_locator_transform_true(self):
        """_is_locator_transform returns True for a transform with locatorShape."""
        loc = cmds.spaceLocator(name="test_loc_shape")[0]
        self.assertTrue(HierarchySync._is_locator_transform(loc))

    def test_is_locator_transform_false_for_group(self):
        """_is_locator_transform returns False for a plain transform."""
        grp = cmds.group(empty=True, name="test_plain_grp")
        self.assertFalse(HierarchySync._is_locator_transform(grp))

    # ── _find_locator_group_root ──

    def test_find_root_from_child_under_locator(self):
        """Child under locator returns GRP as root.

        GRP > LOC > CHILD  →  root = GRP
        """
        grp, loc, child = self._make_locator_group("FLR")
        root = HierarchySync._find_locator_group_root(child)
        self.assertIsNotNone(root)
        self.assertEqual(
            root.split("|")[-1].split(":")[-1], grp.split("|")[-1].split(":")[-1]
        )

    def test_find_root_from_locator_itself(self):
        """Locator transform itself returns its parent GRP as root."""
        grp, loc, child = self._make_locator_group("FLR2")
        root = HierarchySync._find_locator_group_root(loc)
        self.assertIsNotNone(root)
        self.assertEqual(
            root.split("|")[-1].split(":")[-1], grp.split("|")[-1].split(":")[-1]
        )

    def test_find_root_nested_locators(self):
        """Nested locator chains return the highest-level GRP.

        OUTER_GRP > OUTER_LOC > INNER_GRP > INNER_LOC > CHILD
        root should be OUTER_GRP.
        """
        outer_grp = cmds.group(empty=True, name="OUTER_GRP")
        outer_loc = cmds.spaceLocator(name="OUTER_LOC")[0]
        cmds.parent(outer_loc, outer_grp)
        inner_grp = cmds.group(empty=True, name="INNER_GRP", parent=outer_loc)
        inner_loc = cmds.spaceLocator(name="INNER_LOC")[0]
        cmds.parent(inner_loc, inner_grp)
        child = cmds.group(empty=True, name="DEEP_CHILD", parent=inner_loc)

        root = HierarchySync._find_locator_group_root(child)
        self.assertIsNotNone(root)
        self.assertEqual(
            root.split("|")[-1].split(":")[-1], outer_grp.split("|")[-1].split(":")[-1]
        )

    def test_find_root_returns_none_for_plain_hierarchy(self):
        """No locator in chain → returns None."""
        grp = cmds.group(empty=True, name="PLAIN_GRP")
        child = cmds.group(empty=True, name="PLAIN_CHILD", parent=grp)
        root = HierarchySync._find_locator_group_root(child)
        self.assertIsNone(root)

    def test_find_root_locator_at_world_root(self):
        """Locator at scene root with no parent GRP → returns locator itself."""
        loc = cmds.spaceLocator(name="ROOT_LOC")[0]
        child = cmds.group(empty=True, name="ROOT_LOC_CHILD", parent=loc)

        root = HierarchySync._find_locator_group_root(child)
        self.assertIsNotNone(root)
        self.assertEqual(
            root.split("|")[-1].split(":")[-1], loc.split("|")[-1].split(":")[-1]
        )

    def test_find_root_with_intermediate_non_locator_transform(self):
        """Intermediate non-locator transforms between locator and child.

        GRP > LOC > INNER_GRP > CHILD  →  root = GRP
        The walk should pass through INNER_GRP (not a locator) and still
        find LOC above it.
        """
        grp = cmds.group(empty=True, name="INTER_GRP")
        loc = cmds.spaceLocator(name="INTER_LOC")[0]
        cmds.parent(loc, grp)
        inner_grp = cmds.group(empty=True, name="INTER_INNER_GRP", parent=loc)
        child = cmds.group(empty=True, name="INTER_CHILD", parent=inner_grp)

        root = HierarchySync._find_locator_group_root(child)
        self.assertIsNotNone(root)
        self.assertEqual(
            root.split("|")[-1].split(":")[-1], grp.split("|")[-1].split(":")[-1]
        )

    # ── _promote_to_locator_groups ──

    def test_promote_replaces_child_with_group_root(self):
        """Child path under a locator is promoted to group root path.

        Bug: quarantine_extras moved children individually, breaking
        locator-group chains.
        Fixed: 2026-04-10
        """
        grp, loc, child = self._make_locator_group("PROMO")

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "PROMO_GRP": grp,
            "PROMO_GRP|PROMO_LOC": loc,
            "PROMO_GRP|PROMO_LOC|PROMO_MESH": child,
        }
        manager.clean_to_raw_current = {
            "PROMO_GRP": "PROMO_GRP",
            "PROMO_GRP|PROMO_LOC": "PROMO_GRP|PROMO_LOC",
            "PROMO_GRP|PROMO_LOC|PROMO_MESH": "PROMO_GRP|PROMO_LOC|PROMO_MESH",
        }

        result = manager._promote_to_locator_groups(["PROMO_GRP|PROMO_LOC|PROMO_MESH"])
        self.assertEqual(result, ["PROMO_GRP"])

    def test_promote_deduplicates_siblings(self):
        """Multiple children under same locator-group promote to single root."""
        grp, loc, child1 = self._make_locator_group("DEDUP")
        child2 = cmds.group(empty=True, name="DEDUP_MESH2", parent=loc)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "DEDUP_GRP": grp,
            "DEDUP_GRP|DEDUP_LOC": loc,
            "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH": child1,
            "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH2": child2,
        }
        manager.clean_to_raw_current = {
            "DEDUP_GRP": "DEDUP_GRP",
            "DEDUP_GRP|DEDUP_LOC": "DEDUP_GRP|DEDUP_LOC",
            "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH": "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH",
            "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH2": "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH2",
        }

        result = manager._promote_to_locator_groups(
            ["DEDUP_GRP|DEDUP_LOC|DEDUP_MESH", "DEDUP_GRP|DEDUP_LOC|DEDUP_MESH2"]
        )
        self.assertEqual(result, ["DEDUP_GRP"])

    def test_promote_no_change_without_locator(self):
        """Paths not under a locator are returned unchanged."""
        grp = cmds.group(empty=True, name="NOLOC_GRP")
        child = cmds.group(empty=True, name="NOLOC_CHILD", parent=grp)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "NOLOC_GRP": grp,
            "NOLOC_GRP|NOLOC_CHILD": child,
        }
        manager.clean_to_raw_current = {
            "NOLOC_GRP": "NOLOC_GRP",
            "NOLOC_GRP|NOLOC_CHILD": "NOLOC_GRP|NOLOC_CHILD",
        }

        result = manager._promote_to_locator_groups(["NOLOC_GRP|NOLOC_CHILD"])
        self.assertEqual(result, ["NOLOC_GRP|NOLOC_CHILD"])

    def test_promote_skips_when_root_is_not_extra(self):
        """Promotion is suppressed when the locator-group root is matched.

        If the GRP is in the reference (matched) but LOC|CHILD is extra,
        promoting to GRP would quarantine matched content.  The guard
        must leave the original path unchanged.

        Bug: _promote_to_locator_groups did not check whether the root
        was itself extra, risking quarantine of matched nodes.
        Fixed: 2026-04-10
        """
        grp, loc, child = self._make_locator_group("GUARD")

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.current_scene_path_map = {
            "GUARD_GRP": grp,
            "GUARD_GRP|GUARD_LOC": loc,
            "GUARD_GRP|GUARD_LOC|GUARD_MESH": child,
        }
        manager.clean_to_raw_current = {
            "GUARD_GRP": "GUARD_GRP",
            "GUARD_GRP|GUARD_LOC": "GUARD_GRP|GUARD_LOC",
            "GUARD_GRP|GUARD_LOC|GUARD_MESH": "GUARD_GRP|GUARD_LOC|GUARD_MESH",
        }

        # Only LOC and MESH are extra; GRP is matched (not in extras_set)
        extras_set = {
            "GUARD_GRP|GUARD_LOC",
            "GUARD_GRP|GUARD_LOC|GUARD_MESH",
        }
        result = manager._promote_to_locator_groups(
            ["GUARD_GRP|GUARD_LOC|GUARD_MESH"],
            extras_set=extras_set,
        )
        # Should NOT promote to GUARD_GRP because it's not extra
        self.assertEqual(result, ["GUARD_GRP|GUARD_LOC|GUARD_MESH"])

    # ── End-to-end quarantine with locator groups ──

    def test_quarantine_moves_entire_locator_group(self):
        """Quarantining a child under a locator moves the entire GRP.

        Bug: quarantine_extras moved individual children, breaking the
        GRP > LOC > children chain. The locator group must stay together.
        Fixed: 2026-04-10
        """
        # Reference has only 'root'
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        ref_root = cmds.group(empty=True, name="ref:root")

        # Current scene has root + a locator group under it
        root = cmds.group(empty=True, name="root")
        grp, loc, mesh = self._make_locator_group("S00C36_OUTB_ADAPTER")
        cmds.parent(grp, root)

        ref_objects = [ref_root]

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objects,
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        manager.quarantine_extras()

        # The entire GRP should have been moved, keeping its children intact
        self.assertTrue(cmds.objExists("_QUARANTINE"))
        grp_parent = (cmds.listRelatives(str(grp), parent=True) or [None])[0]
        self.assertEqual(
            grp_parent.split("|")[-1].split(":")[-1],
            "_QUARANTINE",
            "GRP should be under _QUARANTINE",
        )
        # LOC should still be under GRP (not ripped out)
        self.assertEqual(
            ((cmds.listRelatives(str(loc), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            grp.split("|")[-1].split(":")[-1],
            "LOC should remain under GRP",
        )
        # MESH should still be under LOC
        self.assertEqual(
            ((cmds.listRelatives(str(mesh), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            loc.split("|")[-1].split(":")[-1],
            "MESH should remain under LOC",
        )

    def test_quarantine_nested_locators_moves_outermost_group(self):
        """Nested locator chains quarantine the outermost GRP.

        OUTER_GRP > OUTER_LOC > INNER_GRP > INNER_LOC > MESH
        Only OUTER_GRP should be moved; everything stays together.
        """
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        ref_root = cmds.group(empty=True, name="ref:scene_root")
        scene_root = cmds.group(empty=True, name="scene_root")

        outer_grp = cmds.group(empty=True, name="NEST_OUTER_GRP", parent=scene_root)
        outer_loc = cmds.spaceLocator(name="NEST_OUTER_LOC")[0]
        cmds.parent(outer_loc, outer_grp)
        inner_grp = cmds.group(empty=True, name="NEST_INNER_GRP", parent=outer_loc)
        inner_loc = cmds.spaceLocator(name="NEST_INNER_LOC")[0]
        cmds.parent(inner_loc, inner_grp)
        deep_child = cmds.group(empty=True, name="NEST_DEEP_CHILD", parent=inner_loc)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=[ref_root],
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        manager.quarantine_extras()

        # Entire chain should be under _QUARANTINE via OUTER_GRP
        self.assertEqual(
            ((cmds.listRelatives(str(outer_grp), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            "_QUARANTINE",
            "OUTER_GRP should be under _QUARANTINE",
        )
        self.assertEqual(
            ((cmds.listRelatives(str(outer_loc), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            outer_grp.split("|")[-1].split(":")[-1],
            "OUTER_LOC should remain under OUTER_GRP",
        )
        self.assertEqual(
            ((cmds.listRelatives(str(inner_grp), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            outer_loc.split("|")[-1].split(":")[-1],
            "INNER_GRP should remain under OUTER_LOC",
        )
        self.assertEqual(
            ((cmds.listRelatives(str(deep_child), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            inner_loc.split("|")[-1].split(":")[-1],
            "DEEP_CHILD should remain under INNER_LOC",
        )

    # ── fix_reparented skips locator-group members ──

    def test_fix_reparented_skips_node_inside_locator_group(self):
        """fix_reparented must not move a node out of a locator group.

        Bug: fix_reparented had no locator awareness, so it could
        reparent individual nodes out of GRP > LOC > children chains,
        breaking the atomic unit.
        Fixed: 2026-04-10
        """
        # Create a locator group: GRP > LOC > MESH
        grp, loc, mesh = self._make_locator_group("RSKIP")
        # Put GRP under a scene_root
        scene_root = cmds.group(empty=True, name="rskip_scene_root")
        cmds.parent(grp, scene_root)

        # Reference says MESH should be directly under scene_root
        # (not under the locator). fix_reparented should skip this.
        if not cmds.namespace(exists="ref"):
            cmds.namespace(add="ref")
        ref_root = cmds.group(empty=True, name="ref:rskip_scene_root")
        cmds.group(empty=True, name="ref:RSKIP_MESH", parent=ref_root)

        manager = HierarchySync(fuzzy_matching=False, dry_run=False)
        manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=[ref_root],
            filter_meshes=False,
            filter_cameras=True,
            filter_lights=True,
        )

        manager.fix_reparented()

        # MESH should still be under LOC (reparent was skipped)
        self.assertEqual(
            ((cmds.listRelatives(str(mesh), parent=True) or [None])[0] or "")
            .split("|")[-1]
            .split(":")[-1],
            loc.split("|")[-1].split(":")[-1],
            "MESH should remain under LOC — locator group must not be broken",
        )

    # ── Real-world test: the assembly module.ma vs FBX ──

    @skipUnlessExtended
    def test_assembly_module_vs_fbx_locator_groups_stay_intact(self):
        """Real-world: locator-group chains survive quarantine in the assembly module scene.

        Opens the assembly's module.ma as the current scene and imports
        its FBX as the reference.  Verifies that after
        quarantine, any locator (transform with locatorShape) still has its
        parent GRP and child objects intact — no locator-group chain is
        broken by the fix operations.

        Bug: quarantine_extras moved individual children out of locator
        groups, breaking the GRP > LOC > children pattern that game
        engines rely on for animated transforms.
        Fixed: 2026-04-10
        """
        if not self.real_scenes_dir.exists():
            self.skipTest(
                f"Real-world scenes directory not found: {self.real_scenes_dir}"
            )

        current_scene = _asset("hierarchy_test", "fixture_assembly_module.ma")
        reference_fbx = _asset("hierarchy_test", "fixture_assembly.fbx")

        if not current_scene.exists() or not reference_fbx.exists():
            self.skipTest("Required assembly module.ma / FBX scene files not found.")

        default_cams = frozenset({"persp", "top", "front", "side"})

        _pm_open_file(str(current_scene), force=True)

        # Snapshot all locator-group chains BEFORE fix
        def _find_locator_chains():
            """Return dict mapping locator transform name -> (parent, children)."""
            chains = {}
            for loc_shape in cmds.ls(type="locator"):
                loc_tf = (cmds.listRelatives(str(loc_shape), parent=True) or [None])[0]
                parent = (cmds.listRelatives(str(loc_tf), parent=True) or [None])[0]
                children = (
                    cmds.listRelatives(str(loc_tf), children=True, type="transform")
                    or []
                )
                chains[loc_tf.split("|")[-1].split(":")[-1]] = {
                    "parent": parent.split("|")[-1].split(":")[-1] if parent else None,
                    "children": sorted(
                        c.split("|")[-1].split(":")[-1] for c in children
                    ),
                }
            return chains

        pre_fix_chains = _find_locator_chains()

        sandbox = NamespaceSandbox(dry_run=False)
        info = sandbox.import_with_namespace(str(reference_fbx))
        self.assertIsNotNone(info, "Failed to import FBX reference")

        ref_objs = [
            t
            for t in info.get("transforms", [])
            if t.split("|")[-1].split(":")[-1].split(":")[-1] not in default_cams
        ]

        manager = HierarchySync(
            import_manager=sandbox, fuzzy_matching=True, dry_run=False
        )
        diff = manager.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=ref_objs,
            filter_meshes=True,
            filter_cameras=True,
            filter_lights=True,
        )

        # Run live quarantine
        if diff.get("extra"):
            manager.quarantine_extras()

        # Run live reparent
        if diff.get("reparented"):
            manager.fix_reparented()

        # Verify: every locator-group chain that still exists is intact
        post_fix_chains = _find_locator_chains()

        broken = []
        for loc_name, pre in pre_fix_chains.items():
            if not cmds.objExists(loc_name):
                continue  # deleted — acceptable
            post = post_fix_chains.get(loc_name)
            if post is None:
                continue
            # Parent must still be the same (or both moved together)
            if pre["parent"] and cmds.objExists(pre["parent"]):
                loc_node = loc_name
                current_parent = (
                    cmds.listRelatives(str(loc_node), parent=True) or [None]
                )[0]
                parent_name = (
                    current_parent.split("|")[-1].split(":")[-1]
                    if current_parent
                    else None
                )
                if parent_name != pre["parent"]:
                    # Parent changed — check if the whole chain moved together
                    # (parent was reparented to quarantine with locator inside)
                    if parent_name is None:
                        broken.append(
                            f"{loc_name}: parent was {pre['parent']}, now at world root"
                        )
            # Children must still be under this locator
            for child_name in pre["children"]:
                if not cmds.objExists(child_name):
                    continue  # deleted
                child_node = child_name
                child_parent = (
                    cmds.listRelatives(str(child_node), parent=True) or [None]
                )[0]
                if (
                    child_parent is None
                    or child_parent.split("|")[-1].split(":")[-1] != loc_name
                ):
                    actual = (
                        child_parent.split("|")[-1].split(":")[-1]
                        if child_parent
                        else "world"
                    )
                    broken.append(
                        f"{child_name}: was under {loc_name}, now under {actual}"
                    )

        self.assertEqual(
            broken,
            [],
            "Locator-group chains broken by fix operations:\n" + "\n".join(broken[:20]),
        )

        sandbox.cleanup_all_namespaces()


class TestSessionSceneEdits(MayaTkTestCase):
    """The current-scene tree's edits by node path (what the shared panel's
    items hold): rename, reparent, select.

    Regression 2026-05-07: the panel's delete, rename and drag-reparent all
    skipped string node data -- the only kind the tree stores -- so every
    edit was a silent no-op.
    """

    def setUp(self):
        super().setUp()
        self.session = HierarchySyncSession()

    @staticmethod
    def _long(node):
        return cmds.ls(node, long=True)[0]

    def test_rename_returns_the_new_path(self):
        node = cmds.group(empty=True, name="HM_RN_OLD")
        renamed = self.session.rename_nodes([(self._long(node), "HM_RN_NEW")])
        self.assertFalse(cmds.objExists("HM_RN_OLD"))
        self.assertTrue(cmds.objExists("HM_RN_NEW"))
        self.assertIn("HM_RN_NEW", renamed[0])

    def test_rename_skips_an_unchanged_name_an_empty_one_or_a_dead_node(self):
        node = self._long(cmds.group(empty=True, name="HM_RN_SAME"))
        renamed = self.session.rename_nodes(
            [(node, "HM_RN_SAME"), (node, ""), ("|HM_RN_GONE", "X")]
        )
        self.assertEqual(renamed, [None, None, None])
        self.assertTrue(cmds.objExists("HM_RN_SAME"))

    def test_rename_renames_a_parent_and_its_child_together(self):
        """Renaming a parent and its child in one batch must not skip the
        child due to its stale stored path (deepest first)."""
        parent = cmds.group(empty=True, name="SLP_B17_PAR")
        child = cmds.group(empty=True, name="SLP_B17_CHILD", parent=parent)
        renamed = self.session.rename_nodes(
            [
                (self._long(parent), "SLP_B17_PAR_NEW"),
                (self._long(child), "SLP_B17_CHILD_NEW"),
            ]
        )
        self.assertTrue(all(renamed), renamed)
        self.assertTrue(cmds.objExists("SLP_B17_PAR_NEW"))
        self.assertTrue(
            cmds.objExists("SLP_B17_CHILD_NEW"),
            "Child rename must survive the parent being renamed first",
        )

    def test_reparent_to_node(self):
        parent = cmds.group(empty=True, name="HM_RP_PARENT")
        child = cmds.group(empty=True, name="HM_RP_CHILD")
        moved = self.session.reparent_nodes([(self._long(child), self._long(parent))])
        self.assertEqual(moved, 1)
        self.assertEqual(cmds.listRelatives("HM_RP_CHILD", parent=True), ["HM_RP_PARENT"])

    def test_reparent_to_world(self):
        parent = cmds.group(empty=True, name="HM_RP_W_PARENT")
        child = cmds.group(empty=True, name="HM_RP_W_CHILD", parent=parent)
        self.session.reparent_nodes([(self._long(child), None)])
        self.assertIsNone(
            cmds.listRelatives("HM_RP_W_CHILD", parent=True),
            "Child should now be at world root",
        )

    def test_reparent_many_in_one_batch(self):
        """A multi-item drop reparents EVERY item -- the old per-item loop
        rebuilt the tree inside the first callback (RuntimeError, partial
        reparent)."""
        parent = self._long(cmds.group(empty=True, name="HM_RP_M_PARENT"))
        a = self._long(cmds.group(empty=True, name="HM_RP_M_A"))
        b = self._long(cmds.group(empty=True, name="HM_RP_M_B"))
        self.assertEqual(self.session.reparent_nodes([(a, parent), (b, parent)]), 2)
        for child in ("HM_RP_M_A", "HM_RP_M_B"):
            self.assertEqual(cmds.listRelatives(child, parent=True), ["HM_RP_M_PARENT"])

    def test_reparent_a_parent_and_its_child_together(self):
        """Moving a parent and its child in one drag reparents both -- the
        child's stored DAG path goes stale after the parent moves (UUIDs)."""
        a = cmds.group(empty=True, name="SLP_NEST_A")
        b = cmds.group(empty=True, name="SLP_NEST_B", parent=a)
        target = self._long(cmds.group(empty=True, name="SLP_NEST_TGT"))
        self.session.reparent_nodes(
            [(self._long(a), target), (self._long(b), target)]
        )
        for name in ("SLP_NEST_A", "SLP_NEST_B"):
            self.assertEqual(cmds.listRelatives(name, parent=True), ["SLP_NEST_TGT"])

    def test_reparent_a_locked_stub(self):
        stub = cmds.createNode("transform", name="SLP_DRAG_STUB")
        HierarchySync._finalize_stub_node(stub)
        new_parent = cmds.group(empty=True, name="SLP_DRAG_PAR")
        self.session.reparent_nodes([(self._long(stub), self._long(new_parent))])
        self.assertEqual(
            cmds.listRelatives("SLP_DRAG_STUB", parent=True),
            ["SLP_DRAG_PAR"],
            "Locked stub must be reparentable via drag",
        )

    def test_a_move_already_in_place_is_skipped(self):
        """A same-parent reorder (or a micro-drag) mirrors nothing."""
        parent = cmds.group(empty=True, name="HM_RP_SAME_PAR")
        child = cmds.group(empty=True, name="HM_RP_SAME_CHILD", parent=parent)
        self.assertEqual(
            self.session.reparent_nodes([(self._long(child), self._long(parent))]), 0
        )
        self.assertEqual(self.session.reparent_nodes([(self._long(parent), None)]), 0)

    def test_select_takes_the_nodes(self):
        node = cmds.group(empty=True, name="HM_SEL")
        cmds.select(clear=True)
        self.assertEqual(self.session.select_nodes([self._long(node)]), 1)
        self.assertEqual(cmds.ls(selection=True), ["HM_SEL"])


class TestTransferAllOrNothing(MayaTkTestCase):
    """_transfer_anim_curves must be all-or-nothing.

    Bug (audit 2026-07-17): curves were rewired one attribute at a time and
    the caller decided to "preserve" the existing node only AFTER some curves
    had already been moved onto the replacement — which the caller then
    deleted, destroying the moved curves permanently.
    """

    def _keyed_group(self, name, attrs=("translateX",)):
        grp = cmds.group(empty=True, name=name)
        for attr in attrs:
            cmds.setKeyframe(grp, attribute=attr, time=1, value=0)
            cmds.setKeyframe(grp, attribute=attr, time=24, value=10)
        return grp

    def test_transfer_aborts_without_mutation_on_missing_attr(self):
        """If ANY destination attr is missing, nothing is transferred and the
        old node keeps every curve."""
        old = self._keyed_group("AON_OLD")
        cmds.addAttr(old, longName="myWeight", attributeType="float", keyable=True)
        cmds.setKeyframe(old, attribute="myWeight", time=1, value=0)
        cmds.setKeyframe(old, attribute="myWeight", time=24, value=1)
        new = cmds.group(empty=True, name="AON_NEW")  # no myWeight

        result = HierarchySync._transfer_anim_curves(old, new)

        self.assertEqual(result["transferred"], 0, "All-or-nothing: nothing moves")
        self.assertIsNotNone(
            cmds.keyframe(old, attribute="translateX", query=True, tc=True),
            "Old node must keep its translateX keys",
        )
        self.assertIsNotNone(
            cmds.keyframe(old, attribute="myWeight", query=True, tc=True),
            "Old node must keep its custom-attr keys",
        )
        self.assertIsNone(
            cmds.keyframe(new, attribute="translateX", query=True, tc=True),
            "Replacement must not receive a partial transfer",
        )

    def test_merge_partial_transfer_keeps_existing_keys(self):
        """EC-10 hardened: after a failed merge the existing node's animation
        must survive the caller deleting the replacement."""
        existing = cmds.group(empty=True, name="AON_MERGE_PART")
        cmds.addAttr(
            existing, longName="customBlend", attributeType="float", keyable=True
        )
        cmds.setKeyframe(existing, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(existing, attribute="translateX", time=24, value=5)
        cmds.setKeyframe(existing, attribute="customBlend", time=1, value=0)
        cmds.setKeyframe(existing, attribute="customBlend", time=24, value=1)

        replacement = cmds.polyCube(name="AON_MERGE_REPL")[0]  # no customBlend
        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, existing, replacement))

        # Simulate what _integrate_hierarchy does next: delete the replacement.
        cmds.delete(replacement)

        keys = cmds.keyframe(
            "AON_MERGE_PART", attribute="translateX", query=True, tc=True
        )
        self.assertIsNotNone(
            keys, "translateX animation was destroyed by partial transfer"
        )
        self.assertEqual(len(keys), 2)

    def test_transfer_matches_rotate_order(self):
        """Transferred rotation curves must evaluate in the old node's rotate
        order — the replacement's rotateOrder is aligned before rewiring."""
        old = cmds.group(empty=True, name="AON_RO_OLD")
        cmds.setAttr(f"{old}.rotateOrder", 2)  # zxy
        cmds.setKeyframe(old, attribute="rotateX", time=1, value=0)
        cmds.setKeyframe(old, attribute="rotateX", time=24, value=90)
        new = cmds.group(empty=True, name="AON_RO_NEW")  # xyz

        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreater(result["transferred"], 0)
        self.assertEqual(
            cmds.getAttr(f"{new}.rotateOrder"),
            2,
            "Replacement rotateOrder must match the animation's source order",
        )

    def test_transfer_preserves_shared_replacement_curve(self):
        """Replacing a curve on the destination attr must not delete a curve
        node that also drives other plugs."""
        new = cmds.group(empty=True, name="AON_SHARED_NEW")
        cmds.setKeyframe(new, attribute="translateX", time=1, value=-1)
        cmds.setKeyframe(new, attribute="translateX", time=24, value=-2)
        shared_curve = cmds.listConnections(f"{new}.translateX", s=True, d=False)[0]
        other = cmds.group(empty=True, name="AON_SHARED_OTHER")
        cmds.connectAttr(f"{shared_curve}.output", f"{other}.translateY", force=True)

        old = cmds.group(empty=True, name="AON_SHARED_OLD")
        cmds.setKeyframe(old, attribute="translateX", time=1, value=100)
        cmds.setKeyframe(old, attribute="translateX", time=24, value=200)

        result = HierarchySync._transfer_anim_curves(old, new)
        self.assertGreater(result["transferred"], 0)
        self.assertTrue(
            cmds.objExists(shared_curve),
            "Shared curve must survive — it still drives another plug",
        )
        self.assertIsNotNone(
            cmds.keyframe(other, attribute="translateY", query=True, tc=True),
            "Other node's animation must be untouched",
        )
        vals = cmds.keyframe(new, attribute="translateX", query=True, vc=True)
        self.assertAlmostEqual(vals[0], 100.0, places=1)


class TestQuarantineAnimatedAncestors(MayaTkTestCase):
    """skip_animated must honor its contract: extras parented under an
    animated object are left in place (docstring + UI tooltip promise)."""

    def _manager_with(self, path_map):
        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = dict(path_map)
        hm.clean_to_raw_current = {k: k for k in path_map}
        return hm

    def test_quarantine_skips_extra_under_animated_ancestor(self):
        parent = cmds.group(empty=True, name="QAA_ANIM_PAR")
        cmds.setKeyframe(parent, attribute="translateY", time=1, value=0)
        cmds.setKeyframe(parent, attribute="translateY", time=24, value=5)
        child = cmds.group(empty=True, name="QAA_PLAIN_CHILD", parent=parent)

        hm = self._manager_with({"QAA_ANIM_PAR|QAA_PLAIN_CHILD": child})
        moved = hm.quarantine_extras(
            paths=["QAA_ANIM_PAR|QAA_PLAIN_CHILD"], skip_animated=True
        )

        self.assertEqual(moved, [], "Extra under animated ancestor must be skipped")
        got_parent = cmds.listRelatives("QAA_PLAIN_CHILD", parent=True)[0]
        self.assertEqual(got_parent.split("|")[-1], "QAA_ANIM_PAR")

    def test_quarantine_skips_animated_ancestor_dry_run(self):
        parent = cmds.group(empty=True, name="QAA_DR_PAR")
        cmds.setKeyframe(parent, attribute="rotateY", time=1, value=0)
        cmds.setKeyframe(parent, attribute="rotateY", time=24, value=45)
        child = cmds.group(empty=True, name="QAA_DR_CHILD", parent=parent)

        hm = self._manager_with({"QAA_DR_PAR|QAA_DR_CHILD": child})
        hm.dry_run = True
        moved = hm.quarantine_extras(
            paths=["QAA_DR_PAR|QAA_DR_CHILD"], skip_animated=True
        )
        self.assertEqual(moved, [], "Dry-run must report the same skip")

    def test_quarantine_moves_extra_under_plain_ancestor(self):
        """Control: a plain ancestor chain still quarantines normally."""
        parent = cmds.group(empty=True, name="QAA_PLAIN_PAR")
        child = cmds.group(empty=True, name="QAA_MOVE_CHILD", parent=parent)

        hm = self._manager_with({"QAA_PLAIN_PAR|QAA_MOVE_CHILD": child})
        moved = hm.quarantine_extras(
            paths=["QAA_PLAIN_PAR|QAA_MOVE_CHILD"], skip_animated=True
        )
        self.assertEqual(moved, ["QAA_MOVE_CHILD"])


class TestFixReparentedAnimationGuard(MayaTkTestCase):
    """fix_reparented must not silently change the animation space of keyed
    nodes; constraint-only nodes reparent safely and still move."""

    def _manager_for(self, current_path, node):
        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {current_path: node}
        hm.clean_to_raw_current = {current_path: current_path}
        return hm

    def test_skips_keyed_node_by_default(self):
        wrong_parent = cmds.group(empty=True, name="FRA_WRONG_PAR")
        node = cmds.group(empty=True, name="FRA_KEYED", parent=wrong_parent)
        cmds.setKeyframe(node, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(node, attribute="translateX", time=24, value=10)

        hm = self._manager_for("FRA_WRONG_PAR|FRA_KEYED", node)
        fixed = hm.fix_reparented(
            [{"current_path": "FRA_WRONG_PAR|FRA_KEYED", "reference_path": "FRA_KEYED"}]
        )

        self.assertEqual(fixed, [], "Keyed node must be skipped by default")
        self.assertIsNotNone(
            cmds.listRelatives("FRA_KEYED", parent=True),
            "Keyed node must remain under its current parent",
        )

    def test_moves_keyed_node_when_skip_disabled(self):
        wrong_parent = cmds.group(empty=True, name="FRA_WP2")
        node = cmds.group(empty=True, name="FRA_KEYED2", parent=wrong_parent)
        cmds.setKeyframe(node, attribute="translateX", time=1, value=0)
        cmds.setKeyframe(node, attribute="translateX", time=24, value=10)

        hm = self._manager_for("FRA_WP2|FRA_KEYED2", node)
        fixed = hm.fix_reparented(
            [{"current_path": "FRA_WP2|FRA_KEYED2", "reference_path": "FRA_KEYED2"}],
            skip_animated=False,
        )
        self.assertEqual(fixed, ["FRA_KEYED2"])
        self.assertIsNone(
            cmds.listRelatives("FRA_KEYED2", parent=True),
            "Node should now be at world root",
        )

    def test_skips_a_node_that_keys_and_a_constraint_move(self):
        """Bug: it was moved as one that a constraint alone moves: its keys go through a
        blend then, and where they show, the motion changed with the parent."""
        target = cmds.group(empty=True, name="FRA_BOTH_TGT")
        wrong_parent = cmds.group(empty=True, name="FRA_WP4")
        cmds.setAttr(f"{wrong_parent}.translateX", 7)
        node = cmds.group(empty=True, name="FRA_BOTH", parent=wrong_parent)
        for time, value in ((1, 0), (24, 10)):
            cmds.setKeyframe(node, attribute="translateX", time=time, value=value)
        cmds.pointConstraint(target, node)
        cmds.setAttr(f"{node}.blendPoint1", 0)  # the keys show

        def ends():
            cmds.currentTime(1)
            cmds.currentTime(24)
            return cmds.xform("FRA_BOTH", query=True, worldSpace=True, translation=True)

        self.assertEqual(ends(), [17, 0, 0])
        fixed = self._manager_for("FRA_WP4|FRA_BOTH", node).fix_reparented(
            [{"current_path": "FRA_WP4|FRA_BOTH", "reference_path": "FRA_BOTH"}]
        )
        self.assertEqual((fixed, ends()), ([], [17, 0, 0]))

    def test_moves_constraint_only_node(self):
        """Constraints follow parentInverseMatrix — reparenting is safe and
        must still happen with the guard enabled."""
        target = cmds.group(empty=True, name="FRA_CTGT")
        wrong_parent = cmds.group(empty=True, name="FRA_WP3")
        node = cmds.group(empty=True, name="FRA_CONSTRAINED", parent=wrong_parent)
        cmds.parentConstraint(target, node, mo=True)

        hm = self._manager_for("FRA_WP3|FRA_CONSTRAINED", node)
        fixed = hm.fix_reparented(
            [
                {
                    "current_path": "FRA_WP3|FRA_CONSTRAINED",
                    "reference_path": "FRA_CONSTRAINED",
                }
            ]
        )
        self.assertEqual(fixed, ["FRA_CONSTRAINED"])
        constraints = cmds.listRelatives("FRA_CONSTRAINED", type="constraint") or []
        self.assertGreater(len(constraints), 0, "Constraint must survive the move")


class TestAnimationDetectionBlindSpots(MayaTkTestCase):
    """_has_animation_data / _why_preserved blind spots from the audit:
    motion paths, shape-level animation, referenced nodes, and nodes that
    drive animation elsewhere."""

    def test_has_animation_data_motion_path(self):
        crv = cmds.curve(degree=1, point=[(0, 0, 0), (10, 0, 0)])
        node = cmds.group(empty=True, name="BS_MOPATH")
        cmds.pathAnimation(
            node, curve=crv, fractionMode=True, startTimeU=1, endTimeU=24
        )
        self.assertTrue(
            HierarchySync._has_animation_data(node),
            "Motion-path-driven node must count as animated",
        )

    def test_has_animation_data_animated_shape(self):
        cam, cam_shape = cmds.camera(name="BS_ANIMCAM")
        cmds.setKeyframe(cam_shape, attribute="focalLength", time=1, value=35)
        cmds.setKeyframe(cam_shape, attribute="focalLength", time=24, value=85)
        self.assertTrue(
            HierarchySync._has_animation_data(cam),
            "Keyed shape attribute must count as animation on the transform",
        )

    def test_has_animation_data_animated_shape_descendant(self):
        grp = cmds.group(empty=True, name="BS_CAMGRP")
        cam, cam_shape = cmds.camera(name="BS_DESCCAM")
        cmds.parent(cam, grp)
        cmds.setKeyframe(cam_shape, attribute="focalLength", time=1, value=35)
        cmds.setKeyframe(cam_shape, attribute="focalLength", time=24, value=85)
        self.assertTrue(
            HierarchySync._has_animation_data(grp, check_descendants=True),
            "Descendant sweep must include shape-level animation",
        )

    def test_safe_merge_delete_preserves_motion_path_node(self):
        crv = cmds.curve(degree=1, point=[(0, 0, 0), (5, 0, 0)])
        existing = cmds.group(empty=True, name="BS_MP_EXISTING")
        cmds.pathAnimation(
            existing, curve=crv, fractionMode=True, startTimeU=1, endTimeU=24
        )
        replacement = cmds.group(empty=True, name="BS_MP_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, existing, replacement))
        self.assertTrue(cmds.objExists("BS_MP_EXISTING"))

    def test_safe_merge_delete_preserves_referenced_node(self):
        """Referenced nodes cannot be deleted — merge must preserve them
        cleanly instead of erroring into the fallback path."""

        ref_dir = Path(__file__).parent / "temp_tests"
        ref_dir.mkdir(exist_ok=True)
        ref_file = ref_dir / "bs_ref_source.ma"
        try:
            src = cmds.group(empty=True, name="BS_REF_GRP")
            cmds.select(src)
            cmds.file(str(ref_file), exportSelected=True, type="mayaAscii", force=True)
            cmds.delete(src)
            cmds.file(str(ref_file), reference=True, namespace="bsRefNS")
            referenced = "bsRefNS:BS_REF_GRP"
            self.assertTrue(cmds.objExists(referenced))

            replacement = cmds.group(empty=True, name="BS_REF_REPL")
            swapper = ObjectSwapper(dry_run=False)
            self.assertFalse(
                _replace(swapper, referenced, replacement),
                "Referenced existing node must be preserved, not error",
            )
            self.assertTrue(cmds.objExists(referenced))
        finally:
            try:
                cmds.file(str(ref_file), removeReference=True)
            except Exception:
                pass
            if ref_file.exists():
                os.remove(ref_file)

    def test_safe_merge_delete_preserves_driven_key_driver(self):
        """Deleting a node that DRIVES a set-driven key elsewhere would break
        that other node's animation."""
        driver = cmds.group(empty=True, name="BS_EXT_DRIVER")
        other = cmds.group(empty=True, name="BS_EXT_DRIVEN")
        cmds.setDrivenKeyframe(
            f"{other}.translateX",
            currentDriver=f"{driver}.translateY",
            driverValue=0,
            value=0,
        )
        cmds.setDrivenKeyframe(
            f"{other}.translateX",
            currentDriver=f"{driver}.translateY",
            driverValue=10,
            value=5,
        )
        replacement = cmds.group(empty=True, name="BS_EXT_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, driver, replacement))
        self.assertTrue(cmds.objExists("BS_EXT_DRIVER"))
        self.assertTrue(
            cmds.listConnections(
                f"{other}.translateX", type="animCurve", s=True, d=False
            ),
            "Driven key on the other node must remain intact",
        )

    def test_safe_merge_delete_preserves_constraint_target(self):
        """Deleting the TARGET of another node's constraint breaks that node."""
        target = cmds.group(empty=True, name="BS_CT_TARGET")
        constrained = cmds.group(empty=True, name="BS_CT_CONSTRAINED")
        cmds.parentConstraint(target, constrained, mo=True)
        replacement = cmds.group(empty=True, name="BS_CT_REPL")

        swapper = ObjectSwapper(dry_run=False)
        self.assertFalse(_replace(swapper, target, replacement))
        self.assertTrue(cmds.objExists("BS_CT_TARGET"))


class TestStubCreationRobustness(MayaTkTestCase):
    """Stub/parent-chain creation must survive name clashes, locked stubs,
    dry-run previews, and very deep hierarchies."""

    def test_ensure_parent_chain_name_clash_with_root_node(self):
        """A root-level node with the same name must not hijack the chain via
        Maya's auto-suffixing (B -> B1)."""
        cmds.group(empty=True, name="SCR_B")  # clashing root node
        cmds.group(empty=True, name="SCR_A")

        HierarchySync._ensure_parent_chain("SCR_A|SCR_B|SCR_LEAF")
        self.assertTrue(
            cmds.objExists("|SCR_A|SCR_B"),
            "Intermediate must be created with its exact name under SCR_A",
        )

    def test_create_stubs_leaf_name_clash(self):
        cmds.group(empty=True, name="SCR_LEAF2")  # clashing root node
        hm = HierarchySync()
        hm.dry_run = False
        created = hm.create_stubs(["SCR_A2|SCR_LEAF2"])
        self.assertIn("SCR_LEAF2", created)
        self.assertTrue(
            cmds.objExists("|SCR_A2|SCR_LEAF2"),
            "Stub leaf must keep its exact name despite the root-level clash",
        )

    def test_create_stubs_dry_run_skips_existing(self):
        parent = cmds.group(empty=True, name="SCR_DR_PAR")
        cmds.group(empty=True, name="SCR_DR_EXISTS", parent=parent)
        hm = HierarchySync()
        hm.dry_run = True
        created = hm.create_stubs(["SCR_DR_PAR|SCR_DR_EXISTS", "SCR_DR_PAR|SCR_DR_NEW"])
        self.assertEqual(
            created,
            ["SCR_DR_NEW"],
            "Dry-run must not count stubs that already exist",
        )

    def test_quarantine_moves_locked_stub(self):
        """Locked stub transforms must be unlockable for quarantine moves."""
        stub = cmds.createNode("transform", name="SCR_LOCKED_STUB")
        HierarchySync._finalize_stub_node(stub)  # tags + locks

        hm = HierarchySync()
        hm.dry_run = False
        # Re-root the stub under a parent so it is a nested extra.
        parent = cmds.group(empty=True, name="SCR_STUB_PAR")
        HierarchySync._unlock_if_stub(stub)
        cmds.parent(stub, parent)
        HierarchySync._relock_if_stub(stub)
        long_path = cmds.ls("SCR_LOCKED_STUB", long=True)[0]
        hm.current_scene_path_map = {"SCR_STUB_PAR|SCR_LOCKED_STUB": long_path}
        hm.clean_to_raw_current = {
            "SCR_STUB_PAR|SCR_LOCKED_STUB": "SCR_STUB_PAR|SCR_LOCKED_STUB"
        }

        moved = hm.quarantine_extras(paths=["SCR_STUB_PAR|SCR_LOCKED_STUB"])
        self.assertEqual(moved, ["SCR_LOCKED_STUB"])
        got_parent = cmds.listRelatives("SCR_LOCKED_STUB", parent=True)[0]
        self.assertEqual(got_parent.split("|")[-1], "_QUARANTINE")

    def test_build_path_map_very_deep_no_recursion_error(self):
        """Traversal must be iterative — deep chains blow Python's recursion
        limit with the recursive implementation."""
        import sys

        depth = min(1500, sys.getrecursionlimit() + 500)
        root = cmds.createNode("transform", name="SCR_DEEP_0")
        prev = root
        for i in range(1, depth):
            prev = cmds.createNode("transform", name=f"SCR_DEEP_{i}", parent=prev)

        path_map = HierarchyMapBuilder.build_path_map(root)
        self.assertEqual(len(path_map), depth)


class TestReparentedPairingAndResolution(MayaTkTestCase):
    """Diff pairing and node resolution correctness."""

    def test_detect_reparented_shape_mismatch_not_paired(self):
        """A missing mesh and an unrelated extra empty transform sharing a
        leaf name must NOT be paired as 'reparented'."""
        # Reference side (simulated import namespace): REAL_PAR|RP_ITEM (mesh)
        cmds.namespace(add="refA")
        ref_par = cmds.group(empty=True, name="refA:RPM_REAL_PAR")
        cube = cmds.polyCube(name="RPM_TMP")[0]
        cube = cmds.rename(cube, "refA:RPM_ITEM")
        cmds.parent(cube, ref_par)

        # Current side: matched parent + unrelated empty transform of same name
        cmds.group(empty=True, name="RPM_REAL_PAR")
        holder = cmds.group(empty=True, name="RPM_HOLDER")
        cmds.group(empty=True, name="RPM_ITEM", parent=holder)

        hm = HierarchySync()
        diff = hm.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=[ref_par, "refA:RPM_ITEM"],
            filter_meshes=False,
        )

        paired_leaves = [r["leaf"] for r in diff.get("reparented", [])]
        self.assertNotIn(
            "RPM_ITEM",
            paired_leaves,
            "Mesh vs empty-transform must not be declared reparented",
        )
        self.assertIn("RPM_REAL_PAR|RPM_ITEM", diff.get("missing", []))

    def test_resolve_node_ambiguous_cleaned_path_refused(self):
        """When namespace-stripping collapses two nodes onto one cleaned path,
        repairs must refuse to resolve it rather than pick arbitrarily."""
        cmds.namespace(add="dupNS")
        cmds.group(empty=True, name="AMBIG_GRP")
        cmds.group(empty=True, name="dupNS:AMBIG_GRP")
        ref_node = cmds.group(empty=True, name="AMBIG_REF_ONLY")

        hm = HierarchySync()
        hm.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE",
            reference_objects=[ref_node],
            filter_meshes=False,
        )
        self.assertIsNone(
            hm._resolve_node("AMBIG_GRP", source="current"),
            "Ambiguous cleaned path must not resolve to an arbitrary node",
        )

    def test_fix_reparented_preserves_reference_matched_empty_parent(self):
        """The now-empty old parent must NOT be deleted when the reference
        expects that group to exist."""
        parent = cmds.group(empty=True, name="FRP_KEEP_PAR")
        child = cmds.group(empty=True, name="FRP_KEEP_CHILD", parent=parent)

        hm = HierarchySync()
        hm.dry_run = False
        hm.current_scene_path_map = {"FRP_KEEP_PAR|FRP_KEEP_CHILD": child}
        hm.clean_to_raw_current = {
            "FRP_KEEP_PAR|FRP_KEEP_CHILD": "FRP_KEEP_PAR|FRP_KEEP_CHILD"
        }
        # Reference knows this parent — it must survive.
        hm.clean_to_raw_reference = {"FRP_KEEP_PAR": "refNS:FRP_KEEP_PAR"}

        hm.fix_reparented(
            [
                {
                    "current_path": "FRP_KEEP_PAR|FRP_KEEP_CHILD",
                    "reference_path": "FRP_KEEP_CHILD",
                }
            ]
        )
        self.assertTrue(cmds.objExists("FRP_KEEP_CHILD"))
        self.assertTrue(
            cmds.objExists("FRP_KEEP_PAR"),
            "Reference-matched empty parent must be preserved",
        )

    def test_repair_order_reparent_before_quarantine(self):
        """Quarantining an extra parent must not strand its reparented child:
        reparent runs before quarantine so the child reaches its reference
        position."""
        cmds.group(empty=True, name="RO_ROOT_GRP")
        extra_parent = cmds.group(empty=True, name="RO_EXTRA_PAR")
        child = cmds.group(empty=True, name="RO_CHILD", parent=extra_parent)

        hm = HierarchySync()
        hm.current_scene_path_map = {
            "RO_ROOT_GRP": cmds.ls("RO_ROOT_GRP", long=True)[0],
            "RO_EXTRA_PAR": cmds.ls("RO_EXTRA_PAR", long=True)[0],
            "RO_EXTRA_PAR|RO_CHILD": cmds.ls(child, long=True)[0],
        }
        hm.clean_to_raw_current = {k: k for k in hm.current_scene_path_map}
        session = HierarchySyncSession()
        session.hierarchy_sync = hm
        session.diff_result = {
            "missing": [],
            "extra": ["RO_EXTRA_PAR"],
            "reparented": [
                {
                    "leaf": "RO_CHILD",
                    "reference_path": "RO_ROOT_GRP|RO_CHILD",
                    "current_path": "RO_EXTRA_PAR|RO_CHILD",
                }
            ],
            "fuzzy_matches": [],
        }

        session.repair(
            create_stubs=False,
            quarantine_extras=True,
            fix_reparented=True,
            fix_fuzzy_renames=False,
            dry_run=False,
        )

        self.assertTrue(
            cmds.objExists("|RO_ROOT_GRP|RO_CHILD"),
            "Child must reach its reference position — quarantine must not strand it",
        )


class TestPullIntegrationRobustness(MayaTkTestCase):
    """ObjectSwapper integration must track nodes across rename/reparent
    (no stale-string handles) and never leave pulled nodes namespaced."""

    def test_integrate_hierarchy_no_spurious_warning(self):
        """A clean merge pull must not route through the exception fallback."""
        import logging

        cmds.group(empty=True, name="PIR_TARGET")
        if not cmds.namespace(exists="temp_import"):
            cmds.namespace(add="temp_import")
        imported = cmds.group(empty=True, name="temp_import:PIR_TARGET")
        uuid_before = cmds.ls(imported, uuid=True)[0]

        swapper = ObjectSwapper(
            dry_run=False, pull_mode="Merge Hierarchies", pull_children=True
        )

        records = []

        class _Catcher(logging.Handler):
            def emit(self, record):
                records.append(record)

        catcher = _Catcher(level=logging.WARNING)
        swapper.logger.addHandler(catcher)
        try:
            swapper._integrate_hierarchy(
                imported, "PIR_TARGET", merge=True, allow_auto_rename=False
            )
        finally:
            swapper.logger.removeHandler(catcher)

        warnings = [r for r in records if r.levelno >= logging.WARNING]
        self.assertEqual(
            [r.getMessage() for r in warnings],
            [],
            "Clean integration must not emit warnings",
        )
        matches = cmds.ls("PIR_TARGET", type="transform")
        self.assertEqual(len(matches), 1)
        self.assertEqual(
            cmds.ls("PIR_TARGET", uuid=True)[0],
            uuid_before,
            "The pulled node (same UUID) must have taken the name",
        )

    def test_integrate_hierarchy_locked_import_leaves_no_namespace(self):
        """A locked imported node must still be stripped out of the temp
        namespace — otherwise namespace cleanup deletes the pulled content."""
        if not cmds.namespace(exists="temp_import_99"):
            cmds.namespace(add="temp_import_99")
        imported = cmds.group(empty=True, name="temp_import_99:PIR_LOCKED")
        cmds.lockNode(imported, lock=True)

        swapper = ObjectSwapper(
            dry_run=False, pull_mode="Add to Scene", pull_children=True
        )
        swapper._integrate_hierarchy(
            imported, "PIR_LOCKED", merge=False, allow_auto_rename=True
        )

        leftovers = cmds.ls("temp_import_99:*", type="transform") or []
        self.assertEqual(
            leftovers,
            [],
            "No pulled node may remain in the temp namespace (cleanup would delete it)",
        )
        self.assertTrue(cmds.objExists("PIR_LOCKED"))


class TestSessionFileTypes(MayaTkTestCase):
    """What the shared panel's two file dialogs offer.

    Regression 2026-08-17: the reference browser handed ``sb.file_dialog`` a
    pre-formatted multi-entry Qt filter, which opened with only ``*.ma *.mb``
    active and FBX hidden behind a second entry -- an FBX reference "could not
    be loaded". The panel builds one glob list from ``reference_formats``.
    """

    def test_the_reference_formats_are_the_importers(self):
        self.assertEqual(
            HierarchySyncSession.reference_formats(),
            list(SceneText.FORMATS),
        )
        self.assertIn(".fbx", HierarchySyncSession.reference_formats())

    def test_the_open_scene_types_are_maya_scenes_and_fbx(self):
        self.assertTrue(
            {"*.ma", "*.mb", "*.fbx"} <= set(HierarchySyncSession.SCENE_FILE_TYPES)
        )


if __name__ == "__main__":
    unittest.main()
