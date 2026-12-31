# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.node_utils module

Tests for NodeUtils class functionality including:
- Node type detection
- Transform and shape node queries
- Parent/child relationships
- Group detection and management
- Locator utilities
- Node attribute operations
- Node connections
- Instancing operations
- Assembly creation
"""

import unittest
from unittest import mock
import maya.api.OpenMaya as om
import maya.cmds as cmds
import maya.mel as mel
import mayatk as mtk
import numpy as np
import pythontk as ptk
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils._shape_record import ShapeRecord
from mayatk.node_utils._skin_record import SkinRecord
from mayatk.node_utils.attributes._attributes import Attributes
from base_test import MayaTkTestCase
from test_separate_objects import SkinnedMeshes


class TestNodeUtils(MayaTkTestCase):
    """Comprehensive tests for NodeUtils class."""

    def setUp(self):
        """Set up test scene with standard geometry."""
        super().setUp()
        # Create test cylinder
        self.cyl = cmds.polyCylinder(
            radius=5,
            height=10,
            subdivisionsX=12,
            subdivisionsY=1,
            subdivisionsZ=1,
            name="cyl",
        )[0]
        self.cyl_shape = cmds.listRelatives(self.cyl, shapes=True)[0]

    # -------------------------------------------------------------------------
    # Node Type Detection Tests
    # -------------------------------------------------------------------------

    def test_get_type(self):
        """Test getting type of various nodes."""
        self.assertEqual(NodeUtils.get_type("cyl"), "mesh")
        self.assertEqual(NodeUtils.get_type(self.cyl_shape), "mesh")
        self.assertEqual(NodeUtils.get_type(f"{self.cyl_shape}.vtx[0]"), "vtx")

        # Test list input
        types = NodeUtils.get_type(["cyl", self.cyl_shape])
        self.assertEqual(types, ["mesh", "mesh"])

    def test_is_geometry(self):
        """Test is_geometry method."""
        self.assertTrue(NodeUtils.is_geometry("cyl"))

        # Create a group (transform but no shape)
        grp = cmds.group(empty=True, name="empty_grp")
        self.assertFalse(NodeUtils.is_geometry(grp))

        # Create a locator (has shape but is locator)
        loc = cmds.spaceLocator(name="loc")[0]
        # is_geometry checks for ANY shape, so locator is technically geometry in this context?
        # Let's check implementation: "Return True for each object that has a shape node and is not a group."
        # Locator has a shape, so it should be True unless specifically excluded.
        self.assertTrue(NodeUtils.is_geometry(loc))

        # Filter mode
        result = NodeUtils.is_geometry(["cyl", grp, loc], filter=True)
        self.assertIn(self.cyl, result)
        self.assertNotIn(grp, result)

    # -------------------------------------------------------------------------
    # Transform, Shape, History Queries
    # -------------------------------------------------------------------------

    def test_get_transform_node(self):
        """Test get_transform_node."""
        # From transform
        self.assertEqual(NodeUtils.get_transform_node("cyl"), self.cyl)
        # From shape
        self.assertEqual(NodeUtils.get_transform_node(self.cyl_shape), self.cyl)
        # From component
        self.assertEqual(NodeUtils.get_transform_node(f"{self.cyl}.vtx[0]"), self.cyl)

        # Test with attributes=True
        attrs = NodeUtils.get_transform_node(
            "cyl", attributes=True, returned_type="str"
        )
        self.assertIsInstance(attrs, list)
        self.assertIn("translateX", attrs)

    def test_get_transform_node_keeps_a_transform_subtype(self):
        """A joint IS a transform node, so it resolves to itself.

        Bug: only the exact type ``transform`` was kept; a joint fell through
        to the history walk and came back as its PARENT, so every control
        ``Controls.create(match=joint)`` built sat on the joint above (an
        articulated rig's telescope control buried in the collar hinge).
        Fixed: 2026-10-03.
        """
        root = cmds.createNode("joint", name="tn_root_jnt")
        child = cmds.createNode("joint", name="tn_child_jnt", parent=root)
        for joint in (child, root):
            got = NodeUtils.get_transform_node(joint)
            self.assertEqual(cmds.ls(got, long=True), cmds.ls(joint, long=True))

    def test_get_shape_node(self):
        """Test get_shape_node."""
        # From transform
        self.assertEqual(NodeUtils.get_shape_node("cyl"), self.cyl_shape)
        # From shape
        self.assertEqual(NodeUtils.get_shape_node(self.cyl_shape), self.cyl_shape)

        # Test with attributes=True
        attrs = NodeUtils.get_shape_node("cyl", attributes=True, returned_type="str")
        self.assertIsInstance(attrs, list)

    def test_get_shape_node_order_is_deterministic(self):
        """Results follow DAG/input order, not str-hash order.

        A bare ``set`` here made the order vary PER PROCESS, so a caller taking
        ``[0]`` off a deformed mesh (live shape + its orig) got a different shape
        run to run -- a coin flip that reads as a scene problem, not a code one.
        """
        cube = cmds.polyCube(name="orderCube")[0]
        cmds.select(cube)
        cmds.nonLinear(type="bend")  # deformer -> the transform gains an orig shape
        cmds.select(clear=True)
        want = cmds.listRelatives(cube, shapes=True, fullPath=True) or []
        self.assertEqual(len(want), 2, "test needs a mesh with an orig shape")

        got = NodeUtils.get_shape_node(cube, returned_type="str", no_intermediate=False)
        self.assertEqual([cmds.ls(s, long=True)[0] for s in got], want)

        # Several nodes: input order preserved, no duplicates.
        other = cmds.polyCube(name="orderCube2")[0]
        pair = NodeUtils.get_shape_node(
            [cube, other, cube], returned_type="str", no_intermediate=False
        )
        self.assertEqual(
            [cmds.ls(s, long=True)[0] for s in pair],
            want + (cmds.listRelatives(other, shapes=True, fullPath=True) or []),
        )

    def test_get_shape_node_drops_orig_shapes(self):
        """A deformed mesh resolves to its live shape only, by default.

        Bug: the orig (intermediate) shape came back too, so callers that
        iterate the result -- merge_vertices, the component-inverse
        expansion, ``get_mfn_mesh(api_version=1)`` -- also ran their mesh
        ops on the deformer's input mesh. Fixed: 2026-10-02.
        """
        cube = cmds.polyCube(name="origCube")[0]
        cmds.select(cube)
        cmds.nonLinear(type="bend")
        cmds.select(clear=True)
        live = cmds.listRelatives(cube, shapes=True, noIntermediate=True, fullPath=True)

        got = NodeUtils.get_shape_node(cube, returned_type="str")

        self.assertEqual(cmds.ls(got, long=True), live)

    def test_get_shape_node_history_node_resolves_its_own_shape(self):
        """A history node resolves to the shape it feeds, not every same-named one.

        Bug: the history fallback re-resolved ``listRelatives(parent=True)``'s
        bare leaf name, which matches every node of that name, so a polyCube
        feeding ``|dup|dupShape`` also returned ``|grp|dup|dupShape`` (the
        Channels footer's Shape button selected both). Fixed: 2026-10-02.
        """
        _, hist = cmds.polyCube(name="dup")
        grp = cmds.group(empty=True, name="dupGrp")
        other = cmds.parent(cmds.polyCube(name="tmp")[0], grp)[0]
        other = cmds.rename(other, "dup")
        cmds.rename(
            cmds.listRelatives(other, shapes=True, fullPath=True)[0], "dupShape"
        )

        got = NodeUtils.get_shape_node(hist, returned_type="str")

        self.assertEqual(cmds.ls(got, long=True), ["|dup|dupShape"])

    def test_get_shape_node_component_input(self):
        """A component resolves to its owning shape."""
        got = NodeUtils.get_shape_node(f"{self.cyl}.vtx[0:3]", returned_type="str")
        self.assertEqual(cmds.ls(got, long=True), cmds.ls(self.cyl_shape, long=True))

    def test_get_history_node(self):
        """Test get_history_node."""
        hist = NodeUtils.get_history_node("cyl")
        self.assertEqual(cmds.nodeType(hist), "polyCylinder")

    # -------------------------------------------------------------------------
    # Group & Hierarchy Tests
    # -------------------------------------------------------------------------

    def test_is_group(self):
        """Test is_group detection."""
        self.assertFalse(NodeUtils.is_group("cyl"))

        grp = cmds.group(empty=True, name="test_grp")
        self.assertTrue(NodeUtils.is_group(grp))

        # Group with children
        cmds.parent(self.cyl, grp)
        self.assertTrue(NodeUtils.is_group(grp))

    def test_get_groups(self):
        """Test get_groups."""
        grp1 = cmds.group(empty=True, name="grp1")
        grp2 = cmds.group(empty=True, name="grp2")
        cmds.parent(self.cyl, grp1)

        groups = NodeUtils.get_groups()
        self.assertIn(grp1, groups)
        self.assertIn(grp2, groups)

        # Test empty=True
        empty_groups = NodeUtils.get_groups(empty=True)
        self.assertIn(grp2, empty_groups)
        self.assertNotIn(grp1, empty_groups)

    def test_get_unique_children(self):
        """Test get_unique_children."""
        c1 = cmds.polyCube(n="c1")[0]
        c2 = cmds.polyCube(n="c2")[0]
        grp = cmds.group(c1, c2, n="parent_grp")

        children = NodeUtils.get_unique_children(grp)
        self.assertEqual(len(children), 2)
        # get_unique_children returns full DAG paths (listRelatives fullPath=True),
        # so compare by leaf name rather than the bare creation name.
        leaves = {c.split("|")[-1] for c in children}
        self.assertIn(c1, leaves)
        self.assertIn(c2, leaves)

    def test_get_unique_children_preserves_hierarchy_order(self):
        """Callers key decisions off the first element, so order must be stable."""
        a = cmds.polyCube(n="ord_a")[0]
        b = cmds.polyCube(n="ord_b")[0]
        c = cmds.polyCube(n="ord_c")[0]
        grp = cmds.group(a, b, c, n="ord_grp")

        expected = cmds.listRelatives(grp, children=True, fullPath=True)
        self.assertEqual(NodeUtils.get_unique_children(grp), expected)

    def test_get_unique_children_resolves_components(self):
        cube = cmds.polyCube(n="comp_cube")[0]

        children = NodeUtils.get_unique_children([f"{cube}.f[0]", f"{cube}.f[1]"])

        self.assertEqual([c.split("|")[-1] for c in children], [cube])

    def test_get_unique_children_expands_object_sets(self):
        """A set node has no DAG attributes -- it must resolve to its members.

        Compared unordered: ``cmds.sets(query=True)`` hands members back in
        Maya's own (hash) order, so a set has no membership order to preserve.
        """
        a = cmds.polyCube(n="set_a")[0]
        b = cmds.polyCube(n="set_b")[0]
        s = cmds.sets([a, b], n="set_members")

        children = NodeUtils.get_unique_children(s)

        self.assertEqual(sorted(c.split("|")[-1] for c in children), sorted([a, b]))

    def test_get_unique_children_preserves_argument_order(self):
        """Callers key off the first element, so input order must survive."""
        a = cmds.polyCube(n="arg_a")[0]
        b = cmds.polyCube(n="arg_b")[0]

        self.assertEqual(
            [c.split("|")[-1] for c in NodeUtils.get_unique_children([b, a])], [b, a]
        )

    def test_get_unique_children_expands_nested_sets_and_groups(self):
        """Members may themselves be sets, groups, or components."""
        leaf = cmds.polyCube(n="nest_leaf")[0]
        grp_child = cmds.polyCube(n="nest_grouped")[0]
        grp = cmds.group(grp_child, n="nest_grp")
        comp_owner = cmds.polyCube(n="nest_comp")[0]

        inner = cmds.sets([leaf], n="nest_inner")
        outer = cmds.sets([inner, grp, f"{comp_owner}.f[0]"], n="nest_outer")

        children = NodeUtils.get_unique_children(outer)

        self.assertEqual(
            sorted(c.split("|")[-1] for c in children),
            sorted([leaf, grp_child, comp_owner]),
        )

    def test_get_unique_children_dedupes_a_shared_subtree(self):
        """Two sets sharing a group must yield its leaves once, in order."""
        a = cmds.polyCube(n="shared_a")[0]
        b = cmds.polyCube(n="shared_b")[0]
        grp = cmds.group(a, b, n="shared_grp")
        s1 = cmds.sets([grp], n="shared_set_1")
        s2 = cmds.sets([grp], n="shared_set_2")

        children = NodeUtils.get_unique_children([s1, s2])

        self.assertEqual([c.split("|")[-1] for c in children], [a, b])

    def test_get_shapes(self):
        """get_shapes returns non-intermediate shape children of a transform."""
        shapes = NodeUtils.get_shapes("cyl")
        self.assertEqual(len(shapes), 1)
        self.assertEqual(cmds.nodeType(shapes[0]), "mesh")

        # Empty transform (group) returns []
        grp = cmds.group(empty=True, name="empty_grp")
        self.assertEqual(NodeUtils.get_shapes(grp), [])

    def test_get_shapes_accepts_a_list(self):
        """A mixed list of transforms and shapes resolves in one pass."""
        cube = cmds.polyCube(name="batchCube")[0]
        cube_shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
        cyl_shape = NodeUtils.get_shapes("cyl")[0]

        got = NodeUtils.get_shapes([cube, cyl_shape])
        self.assertCountEqual(got, [cube_shape, cyl_shape])

        # Naming the same geometry twice (transform AND its shape) yields it once.
        self.assertEqual(NodeUtils.get_shapes([cube, cube_shape]), [cube_shape])
        self.assertEqual(NodeUtils.get_shapes([]), [])

    def test_get_shapes_descend_is_opt_in_and_gated(self):
        """descend=True resolves groups; the default stays direct-children only."""
        cube = cmds.polyCube(name="descendCube")[0]
        inner = cmds.group(cube, name="descend_inner")
        outer = cmds.group(inner, name="descend_outer")
        cube_shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]

        self.assertEqual(NodeUtils.get_shapes(outer), [])
        self.assertEqual(NodeUtils.get_shapes(outer, descend=True), [cube_shape])

        # Gated: a transform carrying its own shape contributes only that shape,
        # never its children's.
        child = cmds.polyCube(name="descendChild")[0]
        cmds.parent(child, cube)
        self.assertEqual(NodeUtils.get_shapes(cube, descend=True), [cube_shape])

    def test_get_shapes_descend_treats_a_locator_control_as_a_group(self):
        """A rig control's own shape is not geometry, so the walk continues.

        The ``GRP > LOC > GEO`` locator rig keys its render effects on the LOC;
        with the LOC's locator shape counted as "its own geometry" the descend
        gate stopped one level above the mesh and every material lookup on the
        control came back empty (measured on a production ``*_LOC``).
        """
        geo = cmds.polyCube(name="descendRigGeo")[0]
        loc = cmds.spaceLocator(name="descendRigLoc")[0]
        cmds.parent(geo, loc)
        geo_shape = cmds.listRelatives(geo, shapes=True, fullPath=True)[0]
        loc_shape = cmds.listRelatives(loc, shapes=True, fullPath=True)[0]
        self.assertEqual(
            NodeUtils.get_shapes(loc, descend=True), [loc_shape, geo_shape]
        )
        self.assertEqual(
            NodeUtils.get_shapes(loc, descend=True, type="mesh"), [geo_shape]
        )
        # The direct-children contract is untouched.
        self.assertEqual(NodeUtils.get_shapes(loc), [loc_shape])

    def test_get_shapes_descend_dedupes_overlapping_inputs(self):
        """Naming a group AND a mesh under it yields that mesh once.

        The descend branch and the direct-children branch both reach it, so the
        two have to agree on spelling for the dedupe to hold -- they do, in both
        path modes and for an ambiguous leaf name (measured).
        """
        mesh = cmds.polyCube(name="dedupeCube")[0]
        grp = cmds.group(mesh, name="dedupe_grp")

        for full_path in (True, False):
            got = NodeUtils.get_shapes([grp, mesh], full_path=full_path, descend=True)
            self.assertEqual(
                len(got), 1, f"full_path={full_path} returned duplicates: {got}"
            )

    def test_get_shapes_descend_excludes_intermediates(self):
        """noIntermediate is honored through the descent (orig shapes stay out)."""
        deformed = cmds.polyCube(name="descendDeformed")[0]
        cmds.cluster(deformed)
        grp = cmds.group(deformed, name="descend_deform_grp")

        shapes = NodeUtils.get_shapes(grp, descend=True)
        self.assertEqual(len(shapes), 1, f"orig shape leaked: {shapes}")
        self.assertFalse(NodeUtils.is_intermediate(shapes[0]))

    def test_get_shapes_type_filters_every_branch(self):
        """The type filter is applied last, so it covers all three branches."""
        cube = cmds.polyCube(name="typed_cube")[0]
        curve = cmds.curve(name="typed_curve", degree=1, point=[(0, 0, 0), (1, 0, 0)])
        grp = cmds.group(cube, curve, name="typed_grp")
        # after the group: re-parenting invalidates any path captured earlier
        cube_shape = NodeUtils.get_shapes(cube)[0]
        curve_shape = NodeUtils.get_shapes(curve)[0]

        # direct children, an already-a-shape input, and a group descent
        self.assertEqual(NodeUtils.get_shapes(cube, type="mesh"), [cube_shape])
        self.assertEqual(NodeUtils.get_shapes(curve_shape, type="mesh"), [])
        self.assertEqual(
            NodeUtils.get_shapes(grp, descend=True, type="mesh"), [cube_shape]
        )
        # unfiltered still returns both
        self.assertEqual(len(NodeUtils.get_shapes(grp, descend=True)), 2)

    def test_get_shapes_type_preserves_input_order(self):
        """The filter runs through ``cmds.ls``, which must not re-sort."""
        cubes = [cmds.polyCube(name=f"ordered_{i}")[0] for i in range(4)]
        want = [NodeUtils.get_shapes(c)[0] for c in reversed(cubes)]

        self.assertEqual(NodeUtils.get_shapes(list(reversed(cubes)), type="mesh"), want)

    def test_get_shape_singular(self):
        """get_shape returns the first shape, or None."""
        shape = NodeUtils.get_shape("cyl")
        self.assertIsNotNone(shape)
        self.assertEqual(cmds.nodeType(shape), "mesh")

        grp = cmds.group(empty=True, name="empty_grp2")
        self.assertIsNone(NodeUtils.get_shape(grp))

    def test_get_shape_input_flexibility(self):
        """get_shape(s) accepts a transform, a shape, or a component."""
        cube = cmds.polyCube(name="flexCube")[0]
        shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
        want = cmds.ls(shape, long=True)

        def norm(r):
            return cmds.ls(r, long=True)

        self.assertEqual(
            norm(NodeUtils.get_shape(cube)), want
        )  # transform (regression)
        self.assertEqual(norm(NodeUtils.get_shape(shape)), want)  # shape -> itself
        self.assertEqual(norm(NodeUtils.get_shape(f"{cube}.f[0]")), want)  # component
        self.assertEqual(
            [cmds.ls(s, long=True)[0] for s in NodeUtils.get_shapes(shape)], want
        )

        # A direct shape respects no_intermediate just like the transform path.
        cmds.setAttr(f"{shape}.intermediateObject", 1)
        self.assertIsNone(NodeUtils.get_shape(shape))
        self.assertEqual(norm(NodeUtils.get_shape(shape, no_intermediate=False)), want)

    def test_is_intermediate(self):
        """is_intermediate flips with the intermediateObject attr."""
        shape = NodeUtils.get_shape("cyl")
        self.assertFalse(NodeUtils.is_intermediate(shape))

        cmds.setAttr(f"{shape}.intermediateObject", 1)
        self.assertTrue(NodeUtils.is_intermediate(shape))
        cmds.setAttr(f"{shape}.intermediateObject", 0)

    def test_get_parent_extended_kwargs(self):
        """get_parent honors full_path and type filter."""
        grp = cmds.group(empty=True, name="parent_grp")
        cmds.parent(str(self.cyl), grp)

        # Default: short path, transform-only
        parent = NodeUtils.get_parent("cyl")
        self.assertEqual(parent, grp)

        # full_path=True returns a path beginning with "|"
        parent_long = NodeUtils.get_parent("cyl", full_path=True)
        self.assertTrue(parent_long.startswith("|"))
        self.assertTrue(parent_long.endswith(grp))

        # type=None returns immediate parent regardless of type — for a
        # transform-under-transform that's still the same parent.
        self.assertEqual(NodeUtils.get_parent("cyl", type=None), grp)

    def test_get_children_extended_kwargs(self):
        """get_children honors type filter and full_path."""
        grp = cmds.group(empty=True, name="children_grp")
        cmds.parent(str(self.cyl), grp)

        # Default returns transform children
        children = NodeUtils.get_children(grp)
        self.assertIn(str(self.cyl), [c.split("|")[-1] for c in children])

        # type=None returns all children
        children_all = NodeUtils.get_children(grp, type=None)
        self.assertTrue(any(c.endswith("cyl") for c in children_all))

        # full_path=True
        children_long = NodeUtils.get_children(grp, full_path=True)
        for c in children_long:
            self.assertTrue(c.startswith("|"))

    def test_list_transforms(self):
        """list_transforms walks shape hits up to their transform parent."""
        # cyl has a mesh shape
        result = NodeUtils.list_transforms(type="mesh")
        # Should contain cyl's transform, not its shape
        self.assertIn(str(self.cyl), result)
        self.assertNotIn(str(self.cyl_shape), result)

    def test_list_transforms_returns_every_instance(self):
        """An instanced shape is ONE node worn by MANY transforms.

        Walking to the first parent alone reported an instanced scene at a
        fraction of its real size, every entry sitting at instance 0's world
        position (measured on ROOM_ENV: 46 source meshes came back as 9).
        """
        src = cmds.polyCube(name="instSrc")[0]
        expected = {src}
        for i in range(3):
            inst = cmds.instance(src, name="instCopy%d" % i)[0]
            cmds.xform(inst, translation=(i * 5 + 5, 0, 0), worldSpace=True)
            expected.add(inst)

        result = NodeUtils.list_transforms(type="mesh")
        self.assertTrue(
            expected.issubset(set(result)),
            "instances dropped: wanted %s, got %s" % (sorted(expected), sorted(result)),
        )
        # No shape may leak into a transform list, and nothing may be duplicated.
        self.assertNotIn(str(self.cyl_shape), result)
        self.assertEqual(len(result), len(set(result)), "duplicate paths returned")

    def test_list_transforms_single_parent_format_unchanged(self):
        """A non-instanced shape must keep the exact name spelling it had.

        The instance fix widens ``parent=True`` to ``allParents=True``; that may
        not turn every existing caller's short name into a full DAG path, so
        this pins the un-instanced spelling against a format regression.
        """
        grp = cmds.group(str(self.cyl), name="fmtGrp")
        result = NodeUtils.list_transforms(type="mesh")
        self.assertIn(str(self.cyl), result)
        self.assertNotIn("|%s|%s" % (grp, self.cyl), result)

    def test_list_transforms_visible_filter_excludes_hidden_instance(self):
        """A hidden instance must not ride in on its visible twin's shape.

        ``visible=True`` filters SHAPES, but visibility lives on the transform
        chain -- so expanding one visible shape to all its parents would drag
        every hidden sibling in with it. Same trap, and same per-path rule, as
        ``BridgeHost.resolve_scope("visible")``.
        """
        src = cmds.polyCube(name="visSrc")[0]
        shown = cmds.instance(src, name="visShown")[0]
        hidden = cmds.instance(src, name="visHidden")[0]
        cmds.setAttr("%s.visibility" % hidden, False)

        result = NodeUtils.list_transforms(type="mesh", visible=True)
        self.assertIn(shown, result)
        self.assertNotIn(hidden, result)

    def test_list_transforms_visible_keeps_templated(self):
        """``visible=True`` must not quietly also mean "not templated".

        The per-path re-check delegates to ``DisplayUtils.is_visible``, whose
        DEFAULT drops templated nodes -- but ``cmds.ls -visible`` keeps them
        (a templated object is still drawn, just unselectable). Taking that
        default would widen the caller's flag behind its back.
        """
        cube = cmds.polyCube(name="tmplCube")[0]
        cmds.setAttr("%s.template" % cube, True)

        result = NodeUtils.list_transforms(type="mesh", visible=True)
        self.assertIn(cube, result)
        # ...and the hidden case must still be excluded, so this is not just
        # "the filter does nothing".
        gone = cmds.polyCube(name="tmplHidden")[0]
        cmds.setAttr("%s.visibility" % gone, False)
        self.assertNotIn(gone, NodeUtils.list_transforms(type="mesh", visible=True))

    def test_node_is(self):
        """node_is matches exact objectType."""
        self.assertTrue(NodeUtils.node_is(self.cyl_shape, "mesh"))
        self.assertFalse(NodeUtils.node_is(self.cyl_shape, "transform"))
        self.assertTrue(NodeUtils.node_is(self.cyl, "transform"))

    def test_node_tests_answer_each_kind_of_input(self):
        """A name answers with a bool, a list or tuple with one per node, and
        ``filter`` with the nodes that pass; a missing node passes no test."""
        joints = [cmds.joint(name=f"j{i}", position=(i, 0, 0)) for i in range(2)]
        handle, effector = cmds.ikHandle(startJoint=joints[0], endEffector=joints[1])
        curve = cmds.curve(point=[(0, 0, 0), (1, 0, 0)], degree=1)
        path = cmds.pathAnimation(self.cyl, curve=curve)
        cube = cmds.polyCube(name="cube")[0]
        constraint = cmds.pointConstraint(joints[0], cube)[0]
        expression = cmds.expression(string="cube.scaleX = 1 + time")
        for value in (0, 1):
            cmds.setDrivenKeyframe(
                "cube.scaleY", currentDriver="j0.scaleX", driverValue=value, value=value
            )
        driven = cmds.listConnections("cube.scaleY", type="animCurve")[0]
        cmds.setKeyframe(cube, attribute="scaleZ", time=1)
        keyed = cmds.listConnections("cube.scaleZ", type="animCurve")[0]
        cmds.setAttr(f"{constraint}.nodeState", 1)

        for test, passes, fails in (
            (NodeUtils.is_constraint, constraint, cube),
            (NodeUtils.is_expression, expression, cube),
            (NodeUtils.is_ik_effector, effector, handle),
            (NodeUtils.is_ik_handle, handle, effector),
            (NodeUtils.is_motion_path, path, curve),
            (NodeUtils.is_driven_key_curve, driven, keyed),
            (NodeUtils.is_muted, constraint, cube),
        ):
            with self.subTest(test=test.__name__):
                self.assertIs(test(passes), True)
                self.assertIs(test(fails), False)
                self.assertEqual(test([passes]), [True])
                self.assertEqual(test([fails, passes]), [False, True])
                self.assertEqual(sorted(test((fails, passes))), [False, True])
                self.assertEqual(test([passes, "missing"]), [True, False])
                self.assertEqual(test("missing"), [])
                self.assertEqual(test([]), [])
                self.assertEqual(test([fails, passes], filter=True), [passes])
                self.assertEqual(test(passes, filter=True), [passes])
                self.assertEqual(test(fails, filter=True), [])

    # -------------------------------------------------------------------------
    # Attribute Operations
    # -------------------------------------------------------------------------

    def test_get_maya_attribute_type(self):
        """Test get_maya_attribute_type."""
        self.assertEqual(Attributes.get_type(1), "long")
        self.assertEqual(Attributes.get_type(1.0), "double")
        self.assertEqual(Attributes.get_type("s"), "string")
        self.assertEqual(Attributes.get_type(True), "bool")
        self.assertEqual(Attributes.get_type([1.0, 2.0, 3.0]), "double3")
        self.assertEqual(Attributes.get_type(["a", "b"]), "stringArray")

    def test_has_attr(self):
        """has_attr returns True only for attrs that exist on the node."""
        self.assertTrue(Attributes.has_attr(self.cyl, "translateX"))
        self.assertFalse(Attributes.has_attr(self.cyl, "doesNotExist"))

    def test_has_attr_answers_as_attribute_query_does_without_asking_it(self):
        """A Pack of 20 shadow planes made 5182 ``attributeQuery`` calls, 0.4 to 2 ms
        each: more than half its time. Added: 2026-12-25"""
        cube = cmds.ls(cmds.polyCube(name="askedCube")[0], long=True)[0]
        cmds.addAttr(cube, longName="mine", shortName="mn", attributeType="double")
        cmds.addAttr(cube, longName="pair", attributeType="compound", numberOfChildren=2)
        for name in ("pairA", "pairB"):
            cmds.addAttr(cube, longName=name, attributeType="double", parent="pair")
        cmds.addAttr(cube, longName="links", attributeType="message", multi=True)
        cmds.aliasAttr("nick", f"{cube}.mine")
        names = ("mine", "mn", "pair", "pairA", "links", "nick", "tx", "translate", "nope", "")
        # A shape's attribute is not its transform's, as ``objExists`` has it.
        asked = [(cube, name) for name in (*names, "castsShadows")]
        asked += [("askedCubeShape", "castsShadows"), ("lambert1", "outColorR")]
        expected = [bool(cmds.attributeQuery(a, node=n, exists=True)) for n, a in asked]
        self.assertEqual(sum(expected), 10)
        with mock.patch.object(cmds, "attributeQuery", side_effect=AssertionError("asked")):
            self.assertEqual([Attributes.has_attr(n, a) for n, a in asked], expected)
        for group in ("one", "two"):
            cmds.parent(cmds.spaceLocator(name="both")[0], cmds.group(empty=True, name=group))
        for lost in ("noSuchNode", "both"):
            with self.assertRaises(TypeError):
                Attributes.has_attr(lost, "translateX")

    def test_set_plug_unlocks_when_forced(self):
        """set_plug bypasses a lock when force=True and re-locks afterwards."""
        plug = f"{self.cyl}.translateX"
        cmds.setAttr(plug, lock=True)
        try:
            # Without force, the locked plug must not change.
            Attributes.set_plug(plug, 7.0, force=False)
            self.assertEqual(cmds.getAttr(plug), 0.0)

            # With force, the write goes through and the lock is restored.
            Attributes.set_plug(plug, 7.0, force=True)
            self.assertAlmostEqual(cmds.getAttr(plug), 7.0)
            self.assertTrue(cmds.getAttr(plug, lock=True))
        finally:
            cmds.setAttr(plug, lock=False)

    def test_set_plug_skips_connected_plug(self):
        """A connected plug is unwritable — skip it rather than raising.

        ``force`` deliberately does NOT help here: unlike a lock, clearing a
        connection is destructive.
        """
        driver = cmds.createNode("multiplyDivide", name="drv")
        cmds.setAttr(f"{driver}.input1X", 5.0)
        plug = f"{self.cyl}.translateX"
        cmds.connectAttr(f"{driver}.outputX", plug)

        Attributes.set_plug(plug, 7.0)
        Attributes.set_plug(plug, 7.0, force=True)

        self.assertTrue(cmds.isConnected(f"{driver}.outputX", plug))
        self.assertAlmostEqual(cmds.getAttr(plug), 5.0)

    def test_set_plug_writes_float3_tuple(self):
        """set_plug expands a 3-tuple into a double3 setAttr."""
        Attributes.set_plug(f"{self.cyl}.translate", (1.0, 2.0, 3.0))
        self.assertEqual(
            tuple(cmds.getAttr(f"{self.cyl}.translate")[0]),
            (1.0, 2.0, 3.0),
        )

    def test_set_plug_writes_a_string(self):
        """A string plug needs type="string" — set_plug supplies it.

        Added: 2026-08-16
        """
        node = cmds.shadingNode("file", asTexture=True, name="set_plug_file")
        Attributes.set_plug(f"{node}.fileTextureName", "a/b.png")
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "a/b.png")

    def test_set_plug_literal_stores_a_relative_path_verbatim(self):
        """``fileTextureName`` auto-expands a RESOLVABLE relative path back to
        absolute under plain ``cmds.setAttr`` -- which is why a relativized
        scene could never be written, or restored, through it.
        ``set_plug_literal`` stores the string as given.

        Added: 2026-08-16
        """
        node = cmds.shadingNode("file", asTexture=True, name="literal_file")
        rel = "sourceimages/rel_probe.png"

        Attributes.set_plug_literal(f"{node}.fileTextureName", rel)

        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), rel)

    def test_set_plug_literal_is_one_undo_step(self):
        """``MPlug.setString`` alone does not enter the undo queue: the write is
        recorded, so undo puts the previous path back AND redo writes the
        literal again. The ``cmds.setAttr`` anchor this replaced undid the
        write but redid the OLD value.

        Added: 2026-08-16
        """
        cmds.undoInfo(state=True, infinity=True)
        node = cmds.shadingNode("file", asTexture=True, name="literal_undo_file")
        cmds.setAttr(f"{node}.fileTextureName", "orig.png", type="string")

        cmds.undoInfo(openChunk=True)
        try:
            Attributes.set_plug_literal(f"{node}.fileTextureName", "sourceimages/x.png")
        finally:
            cmds.undoInfo(closeChunk=True)
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "sourceimages/x.png")

        cmds.undo()
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "orig.png")
        cmds.redo()
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "sourceimages/x.png")

    def test_set_plug_literal_raises_on_a_locked_plug(self):
        """It must RAISE rather than skip: MatSnapshot.restore_network counts
        successful restores, and a silent skip would inflate that tally the
        same way the optimize_textures repath count was inflated.

        Added: 2026-08-16
        """
        node = cmds.shadingNode("file", asTexture=True, name="literal_locked_file")
        cmds.setAttr(f"{node}.fileTextureName", "orig.png", type="string")
        cmds.setAttr(f"{node}.fileTextureName", lock=True)
        try:
            with self.assertRaises(RuntimeError):
                Attributes.set_plug_literal(f"{node}.fileTextureName", "new.png")
        finally:
            cmds.setAttr(f"{node}.fileTextureName", lock=False)

    def test_pinned_restores_a_relative_texture_path_unexpanded(self):
        """ "Export Copies (Scene Untouched)" pins fileTextureName around an
        export. The restore must put the RELATIVE path back verbatim -- a
        plain cmds.setAttr would expand it to absolute and hand the user a
        scene the mode promised not to touch.

        Added: 2026-08-16
        """
        node = cmds.shadingNode("file", asTexture=True, name="pinned_rel_file")
        rel = "sourceimages/pinned_rel.png"
        Attributes.set_plug_literal(f"{node}.fileTextureName", rel)
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), rel)

        with Attributes.pinned(node, fileTextureName="C:/staged/abs.png"):
            self.assertEqual(
                cmds.getAttr(f"{node}.fileTextureName"), "C:/staged/abs.png"
            )

        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), rel)

    def test_pinned_sets_for_the_block_and_restores_on_exit(self):
        """Attributes.pinned: snapshot -> set -> restore, including on a raise.

        Added: 2026-08-16
        """
        node = cmds.shadingNode("file", asTexture=True, name="pinned_file")
        cmds.setAttr(f"{node}.fileTextureName", "orig.png", type="string")
        cmds.setAttr(f"{node}.alphaIsLuminance", 0)
        with Attributes.pinned(node, fileTextureName="staged.png", alphaIsLuminance=1):
            self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "staged.png")
            self.assertEqual(cmds.getAttr(f"{node}.alphaIsLuminance"), 1)
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "orig.png")
        self.assertEqual(cmds.getAttr(f"{node}.alphaIsLuminance"), 0)

        with self.assertRaises(RuntimeError):
            with Attributes.pinned(node, fileTextureName="staged.png"):
                raise RuntimeError("body failed")
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "orig.png")

    def test_pinned_skips_an_unknown_attribute_and_still_restores_the_rest(self):
        node = cmds.shadingNode("file", asTexture=True, name="pinned_file2")
        cmds.setAttr(f"{node}.alphaIsLuminance", 0)
        with Attributes.pinned(node, alphaIsLuminance=1, noSuchAttr=5):
            self.assertEqual(cmds.getAttr(f"{node}.alphaIsLuminance"), 1)
        self.assertEqual(cmds.getAttr(f"{node}.alphaIsLuminance"), 0)

    def test_pinned_round_trips_a_compound_and_refuses_a_locked_plug(self):
        """A double3 reads back as [(x, y, z)] and must restore through
        set_plug; a locked plug is reported, not silently 'pinned'."""
        cmds.setAttr(f"{self.cyl}.translate", 1.0, 2.0, 3.0, type="double3")
        with Attributes.pinned(self.cyl, translate=(4.0, 5.0, 6.0)):
            self.assertEqual(
                tuple(cmds.getAttr(f"{self.cyl}.translate")[0]), (4.0, 5.0, 6.0)
            )
        self.assertEqual(
            tuple(cmds.getAttr(f"{self.cyl}.translate")[0]), (1.0, 2.0, 3.0)
        )

        cmds.setAttr(f"{self.cyl}.visibility", lock=True)
        with self.assertLogs("mayatk.node_utils.attributes._attributes", "WARNING"):
            with Attributes.pinned(self.cyl, visibility=0):
                self.assertEqual(cmds.getAttr(f"{self.cyl}.visibility"), 1)
        cmds.setAttr(f"{self.cyl}.visibility", lock=False)

    def test_pinned_composes_lifo_under_an_exit_stack(self):
        import contextlib

        node = cmds.shadingNode("file", asTexture=True, name="pinned_file3")
        cmds.setAttr(f"{node}.fileTextureName", "orig.png", type="string")
        with contextlib.ExitStack() as stack:
            stack.enter_context(Attributes.pinned(node, fileTextureName="one.png"))
            stack.enter_context(Attributes.pinned(node, fileTextureName="two.png"))
            self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "two.png")
        self.assertEqual(cmds.getAttr(f"{node}.fileTextureName"), "orig.png")

    def test_pinned_restores_a_string_plug_that_was_empty(self):
        """An empty string plug reads back ``None``, and that is the value
        ``pinned`` snapshots. Restored through a plain ``setAttr`` it raised
        (logged, swallowed), so the pinned value stayed: a reflection-probe
        render left ``defaultRenderGlobals.imageFilePrefix`` -- empty in a
        fresh scene -- pointing into its deleted temp folder.

        Added: 2026-10-03
        """
        cmds.addAttr(self.cyl, longName="pinNote", dataType="string")
        plug = f"{self.cyl}.pinNote"
        self.assertIsNone(cmds.getAttr(plug))

        with Attributes.pinned(self.cyl, pinNote="C:/staged/prefix"):
            self.assertEqual(cmds.getAttr(plug), "C:/staged/prefix")

        self.assertFalse(cmds.getAttr(plug))
        Attributes.set_plug(plug, "kept")
        Attributes.set_plug(plug, None)
        self.assertFalse(cmds.getAttr(plug))

    def test_set_node_custom_attributes(self):
        """Test set_node_custom_attributes."""
        # Simple attribute
        Attributes.create_or_set(self.cyl, myFloat=1.5)
        self.assertTrue(cmds.attributeQuery("myFloat", node=str(self.cyl), exists=True))
        self.assertEqual(cmds.getAttr(f"{self.cyl}.myFloat"), 1.5)

        # Compound attribute (vector)
        Attributes.create_or_set(self.cyl, myVec=[1.0, 2.0, 3.0])
        self.assertTrue(cmds.attributeQuery("myVec", node=str(self.cyl), exists=True))
        self.assertEqual(tuple(cmds.getAttr(f"{self.cyl}.myVec")[0]), (1.0, 2.0, 3.0))

    def test_create_or_set_string_and_array_attributes(self):
        """String / data-type array attributes must round-trip.

        Regression for two bugs:
        - ``_set_value`` omitted ``type=`` for string/array attrs, so the
          ``setAttr`` raised ``RuntimeError`` (uncaught) on creation.
        - ``get_type``/``_set_value`` used ``"int32Array"`` for integer arrays,
          but Maya's canonical spelling is the capital-I ``"Int32Array"`` (the
          lone casing exception vs ``doubleArray``/``stringArray``); the wrong
          case made ``addAttr``/``setAttr`` raise "Invalid/Unknown data type".
        """
        # String data type
        Attributes.create_or_set(self.cyl, myStr="hello")
        self.assertEqual(cmds.getAttr(f"{self.cyl}.myStr"), "hello")

        # Integer array -> Maya's Int32Array (length != 2/3 avoids the long2/3
        # compound path).
        Attributes.create_or_set(self.cyl, myInts=[1, 2, 3, 4])
        self.assertTrue(cmds.attributeQuery("myInts", node=str(self.cyl), exists=True))
        self.assertEqual(list(cmds.getAttr(f"{self.cyl}.myInts") or []), [1, 2, 3, 4])

        # Double array
        Attributes.create_or_set(self.cyl, myDbls=[1.0, 2.0, 3.0, 4.0])
        self.assertEqual(
            list(cmds.getAttr(f"{self.cyl}.myDbls") or []), [1.0, 2.0, 3.0, 4.0]
        )

        # String array
        Attributes.create_or_set(self.cyl, myTags=["a", "b"])
        self.assertEqual(list(cmds.getAttr(f"{self.cyl}.myTags") or []), ["a", "b"])

    def test_get_node_attributes_filtering(self):
        """Test get_node_attributes with filtering."""
        # Set a non-default value
        cmds.setAttr(f"{self.cyl}.translateX", 5.0)

        # Test exc_defaults=True
        attrs = Attributes.get_attributes(self.cyl, exc_defaults=True)
        self.assertIn("translateX", attrs)
        self.assertNotIn(
            "translateY", attrs
        )  # Should be excluded as it's 0.0 (default)

    # -------------------------------------------------------------------------
    # Connection Tests
    # -------------------------------------------------------------------------

    def test_get_connected_nodes(self):
        """Test get_connected_nodes."""
        cube = cmds.polyCube()[0]
        cmds.connectAttr(f"{self.cyl}.tx", f"{cube}.tx")

        # Outgoing from cyl
        outgoing = NodeUtils.get_connected_nodes(self.cyl, direction="outgoing")
        self.assertIn(cube, outgoing)

        # Incoming to cube
        incoming = NodeUtils.get_connected_nodes(cube, direction="incoming")
        self.assertIn(self.cyl, incoming)

        # Filter by type
        connected = NodeUtils.get_connected_nodes(self.cyl, node_type="transform")
        self.assertIn(cube, connected)

    def test_connect_multi_attr(self):
        """Test connect_multi_attr."""
        cube = cmds.polyCube()[0]
        Attributes.connect_multi(
            (f"{self.cyl}.tx", f"{cube}.tx"), (f"{self.cyl}.ty", f"{cube}.ty")
        )
        self.assertTrue(cmds.isConnected(f"{self.cyl}.tx", f"{cube}.tx"))
        self.assertTrue(cmds.isConnected(f"{self.cyl}.ty", f"{cube}.ty"))

    # -------------------------------------------------------------------------
    # Instancing Tests
    # -------------------------------------------------------------------------

    def test_instancing_operations(self):
        """Test instance creation, retrieval, and uninstancing."""
        # Create instance
        target = cmds.polyCube()[0]
        instances = NodeUtils.replace_with_instances([self.cyl, target])
        inst = instances[0]

        # Verify it is an instance
        self.assertTrue(
            len(
                cmds.ls(
                    cmds.listRelatives(inst, shapes=True, ni=True)[0], allPaths=True
                )
            )
            > 1
        )

        # Get instances
        found_instances = NodeUtils.get_instances(self.cyl)
        # Production returns long paths; compare on short name
        inst_short = str(inst).split("|")[-1]
        found_short = [str(f).split("|")[-1] for f in found_instances]
        self.assertIn(inst_short, found_short)

        # Filter duplicate instances
        filtered = NodeUtils.filter_duplicate_instances([self.cyl, inst])
        # Should return only one transform per instance group
        self.assertEqual(len(filtered), 1)

        # Uninstance
        NodeUtils.uninstance(inst)
        self.assertFalse(
            len(
                cmds.ls(
                    cmds.listRelatives(inst, shapes=True, ni=True)[0], allPaths=True
                )
            )
            > 1
        )

    def test_uninstance_preserves_transform_and_siblings(self):
        """Regression: uninstance must NOT delete the transform or its children,
        and the sibling instance must keep the original shape.
        """
        src = cmds.polyCube()[0]
        target = cmds.polyCube()[0]
        instances = NodeUtils.replace_with_instances([src, target])
        inst = instances[0]
        # Source shape long path is shared with inst pre-uninstance.
        src_shape_long = cmds.listRelatives(src, shapes=True, fullPath=True)[0]

        # Anchor: a child locator under the instance. Pre-fix code deleted
        # the transform and took the child with it.
        child = cmds.spaceLocator()[0]
        child = cmds.parent(child, inst)[0]
        child_short = child.split("|")[-1]

        result = NodeUtils.uninstance(inst)

        # Transform survives.
        self.assertTrue(cmds.objExists(inst), "uninstance deleted the transform")

        # Child survives and is still parented under inst.
        inst_children = cmds.listRelatives(inst, children=True, type="transform") or []
        self.assertIn(
            child_short,
            [c.split("|")[-1] for c in inst_children],
            "child was deleted or reparented away from inst",
        )

        # Forked shape is unique to inst (no longer shared).
        new_shape = cmds.listRelatives(inst, shapes=True, ni=True, fullPath=True)[0]
        self.assertEqual(
            len(cmds.listRelatives(new_shape, allParents=True, fullPath=True) or []),
            1,
            "new shape is still instanced",
        )

        # Source kept its original shape.
        self.assertTrue(
            cmds.objExists(src_shape_long),
            "source's original shape was destroyed",
        )

        # Result contract: returns the same transform identity.
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].split("|")[-1], inst.split("|")[-1])

    def test_an_instance_of_a_skinned_mesh_that_loses_the_skin_is_named(self):
        mesh, _joints, skin = self.create_skinned_mesh("uninst_skinned")
        inst = cmds.instance(mesh, name="uninst_other")[0]
        with mock.patch.object(cmds, "warning") as warned:
            NodeUtils.uninstance(inst)
        self.assertIn("uninst_other lost the skin", str(warned.call_args_list))
        self.assertEqual(self.assertSkinIntact(mesh), skin)
        with mock.patch.object(cmds, "warning") as warned:
            NodeUtils.uninstance(mesh)
        warned.assert_not_called()

    def test_uninstance_is_one_undo_step(self):
        """The fork cuts the instance link through ``MFnDagNode.removeChild``:
        recorded, so one undo re-links the instance and one redo forks it
        again."""
        cmds.undoInfo(state=True, infinity=True)
        src = cmds.polyCube(name="uninst_undo_src")[0]
        target = cmds.polyCube(name="uninst_undo_target")[0]
        inst = NodeUtils.replace_with_instances([src, target])[0]

        def state():
            shapes = cmds.listRelatives(inst, shapes=True, fullPath=True) or []
            return sorted(
                (
                    shape.split("|")[-1],
                    len(cmds.listRelatives(shape, allParents=True) or []),
                )
                for shape in shapes
            )

        before = state()
        NodeUtils.uninstance(inst)
        after = state()
        self.assertNotEqual(after, before, "fixture: nothing was forked")
        cmds.undo()
        self.assertEqual(state(), before, "one undo re-links the instance")
        cmds.redo()
        self.assertEqual(state(), after, "one redo forks it again")

    def test_uninstance_all_siblings_each_become_unique(self):
        """Uninstance applied to every member of an instance set leaves each
        with its own unique shape.
        """
        src = cmds.polyCube()[0]
        t1 = cmds.polyCube()[0]
        t2 = cmds.polyCube()[0]
        instances = NodeUtils.replace_with_instances([src, t1, t2])
        # Set is now {src, instances[0], instances[1]} sharing src's shape.
        members = [src] + instances

        NodeUtils.uninstance(members)

        for t in members:
            self.assertTrue(cmds.objExists(t), f"{t} was deleted")
            shp = cmds.listRelatives(t, shapes=True, ni=True, fullPath=True)[0]
            parents = cmds.listRelatives(shp, allParents=True, fullPath=True) or []
            self.assertEqual(len(parents), 1, f"{t} shape still instanced")

    def test_replace_with_instances_duplicate_parent_names(self):
        """Regression: targets whose parents share a non-unique short name must
        not raise 'More than one object matches name'. The op must resolve
        parents by full path, not the ambiguous short name.
        """
        src = cmds.polyCube(name="src")[0]

        # Two sibling-group hierarchies whose inner parent transforms collide
        # on short name 'dup' (distinct only by full path). Each holds a target.
        top1 = cmds.group(empty=True, name="top1")
        top2 = cmds.group(empty=True, name="top2")
        dupA = cmds.ls(
            cmds.parent(cmds.group(empty=True, name="dup"), top1), long=True
        )[0]
        dupB = cmds.ls(
            cmds.parent(cmds.group(empty=True, name="dup"), top2), long=True
        )[0]
        # Sanity: the short name really is ambiguous scene-wide.
        self.assertEqual(len(cmds.ls("dup")), 2)

        tA_long = cmds.ls(cmds.parent(cmds.polyCube(name="tgtA")[0], dupA), long=True)[
            0
        ]
        tB_long = cmds.ls(cmds.parent(cmds.polyCube(name="tgtB")[0], dupB), long=True)[
            0
        ]

        # Pre-fix this raised ValueError: More than one object matches name: dup
        instances = NodeUtils.replace_with_instances([src, tA_long, tB_long])

        self.assertEqual(len(instances), 2)
        # Each instance must land under its target's OWN 'dup' parent (resolved
        # by full path), not an arbitrary same-named one. Instance order follows
        # target order, so instances[0] -> dupA, instances[1] -> dupB.
        parents = [
            cmds.listRelatives(i, parent=True, fullPath=True)[0] for i in instances
        ]
        self.assertEqual(parents, [dupA, dupB])

    def test_replace_with_instances_retain_bbox_scale(self):
        """retain_bbox_scale keeps each target's apparent size when the size
        lives in the geometry (identical scale channels, different mesh size).
        Without it, matchTransform copies only the scale channels, so the
        instance comes back at the SOURCE's size.
        """
        src = cmds.polyCube(name="src", width=1, height=1, depth=1)[0]
        # Target is 3x bigger at the vertex level; its scale channels stay 1.
        tgt = cmds.polyCube(name="tgt", width=3, height=3, depth=3)[0]
        cmds.move(20, 0, 0, tgt)

        # Off (default): instance takes the source's size.
        plain = mtk.NodeUtils.replace_with_instances([src, cmds.duplicate(tgt)[0]])
        sx, sy, sz = mtk.XformUtils.get_bounding_box(plain[0], "size", world_space=True)
        for axis, v in zip("xyz", (sx, sy, sz)):
            self.assertAlmostEqual(v, 1.0, places=3, msg=f"default size {axis}")

        # On: instance is rescaled to the size of the object it replaced.
        instances = mtk.NodeUtils.replace_with_instances(
            [src, tgt], retain_bbox_scale=True
        )
        rx, ry, rz = mtk.XformUtils.get_bounding_box(
            instances[0], "size", world_space=True
        )
        for axis, v in zip("xyz", (rx, ry, rz)):
            self.assertAlmostEqual(v, 3.0, places=3, msg=f"retained size {axis}")

        # Still a real instance of the source shape.
        shape = cmds.listRelatives(instances[0], shapes=True, ni=True, fullPath=True)[0]
        self.assertGreater(
            len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []), 1
        )

    def test_replace_with_instances_retain_bbox_per_axis(self):
        """retain_bbox_per_axis fits each axis independently — and does it in
        the LOCAL frame, so a rotated target still lands on its own size
        (a world-axis ratio would be wrong there).
        """
        src = cmds.polyCube(name="src", width=1, height=1, depth=1)[0]
        # Target's proportions differ per axis (1 x 2 x 4), baked into geometry.
        tgt = cmds.polyCube(name="tgt", width=1, height=2, depth=4)[0]
        cmds.move(20, 0, 0, tgt)
        cmds.rotate(0, 45, 0, tgt)  # local frame != world frame

        want = mtk.XformUtils.get_bounding_box(tgt, "size", world_space=True)
        instances = mtk.NodeUtils.replace_with_instances(
            [src, tgt], retain_bbox_scale=True, retain_bbox_per_axis=True
        )
        got = mtk.XformUtils.get_bounding_box(instances[0], "size", world_space=True)
        for axis, g, w in zip("xyz", got, want):
            self.assertAlmostEqual(g, w, places=3, msg=f"world size {axis}")

        # Local scale really is non-uniform (1 x 2 x 4 against a unit cube).
        sx, sy, sz = cmds.getAttr(f"{instances[0]}.scale")[0]
        self.assertAlmostEqual(sy / sx, 2.0, places=3)
        self.assertAlmostEqual(sz / sx, 4.0, places=3)

    def test_replace_with_instances_retain_bbox_scale_rotated(self):
        """The uniform path goes through a relative world-space xform — pin
        that it still lands on the target's own size when the target is
        rotated off-axis."""
        src = cmds.polyCube(name="src", width=1, height=1, depth=1)[0]
        tgt = cmds.polyCube(name="tgt", width=4, height=4, depth=4)[0]
        cmds.move(20, 0, 0, tgt)
        cmds.rotate(15, 45, 30, tgt)

        want = mtk.XformUtils.get_bounding_box(tgt, "size", world_space=True)
        instances = mtk.NodeUtils.replace_with_instances(
            [src, tgt], retain_bbox_scale=True
        )
        got = mtk.XformUtils.get_bounding_box(instances[0], "size", world_space=True)
        for axis, g, w in zip("xyz", got, want):
            self.assertAlmostEqual(g, w, places=3, msg=f"world size {axis}")

    def test_replace_with_instances_retain_scale_preserves_mirroring(self):
        """The scale fit must never introduce or cancel a mirror: bounding-box
        extents are unsigned, so the ratio is always positive and each scale
        channel keeps the sign ``matchTransform`` copied off the target.
        (A negative determinant can't be corrected per-instance anyway —
        ``opposite`` is a SHAPE attribute, shared by every sibling.)
        """
        for per_axis in (False, True):
            with self.subTest(per_axis=per_axis):
                cmds.file(new=True, force=True)
                src = cmds.polyCube(name="src", width=1, height=1, depth=1)[0]
                tgt = cmds.polyCube(name="tgt", width=3, height=3, depth=3)[0]
                cmds.move(20, 0, 0, tgt)
                cmds.setAttr(f"{tgt}.scaleX", -1)  # mirrored target

                instances = mtk.NodeUtils.replace_with_instances(
                    [src, tgt],
                    retain_bbox_scale=True,
                    retain_bbox_per_axis=per_axis,
                )
                sx, sy, sz = cmds.getAttr(f"{instances[0]}.scale")[0]
                self.assertLess(sx, 0, "mirror was cancelled")
                self.assertGreater(sy, 0)
                self.assertGreater(sz, 0)
                # ...and it still lands on the target's size.
                size = mtk.XformUtils.get_bounding_box(
                    instances[0], "size", world_space=True
                )
                for axis, v in zip("xyz", size):
                    self.assertAlmostEqual(v, 3.0, places=3, msg=f"world size {axis}")
                # The shared shape is untouched — the source is not mirrored.
                self.assertGreater(cmds.getAttr(f"{src}.scaleX"), 0)

    def test_replace_with_instances_per_axis_falls_back_for_groups(self):
        """A group has no single shape, so there's no unambiguous local frame
        to fit per-axis in — the request must degrade to the uniform fit
        rather than raise or silently skip the retention."""
        src = cmds.group(cmds.polyCube(width=1, height=1, depth=1)[0], name="src_grp")
        tgt = cmds.group(cmds.polyCube(width=3, height=3, depth=3)[0], name="tgt_grp")
        cmds.move(20, 0, 0, tgt)

        self.assertIsNone(mtk.NodeUtils._local_bbox_size(tgt))  # no single shape

        instances = mtk.NodeUtils.replace_with_instances(
            [src, tgt], retain_bbox_scale=True, retain_bbox_per_axis=True
        )
        size = mtk.XformUtils.get_bounding_box(instances[0], "size", world_space=True)
        for axis, v in zip("xyz", size):
            self.assertAlmostEqual(v, 3.0, places=3, msg=f"world size {axis}")

    def test_replace_with_instances_per_axis_skips_degenerate_axis(self):
        """An axis with no extent on one side has no reproducible ratio — it
        keeps the target's own scale instead of collapsing the instance."""
        src = cmds.polyCube(name="src", width=1, height=1, depth=1)[0]
        tgt = cmds.polyPlane(name="tgt", width=3, height=3, axis=(0, 1, 0))[0]
        # Plane has zero Y extent; X/Z are 3.
        instances = mtk.NodeUtils.replace_with_instances(
            [src, tgt], retain_bbox_scale=True, retain_bbox_per_axis=True
        )
        sx, sy, sz = cmds.getAttr(f"{instances[0]}.scale")[0]
        self.assertAlmostEqual(sx, 3.0, places=3)
        self.assertAlmostEqual(sz, 3.0, places=3)
        self.assertAlmostEqual(sy, 1.0, places=3, msg="degenerate axis collapsed")

    def test_replace_with_instances_preserves_frozen_rotation(self):
        """A target whose rotation was frozen (orientation baked into the
        geometry, rotate channels zeroed) must come back at its own apparent
        orientation. matchTransform alone copies the channels (0,0,0) and
        silently snaps the instance to the SOURCE's orientation — the fix
        places identical geometry by geometric registration instead."""
        src = cmds.polyCube(name="src", width=4, height=2, depth=1)[0]
        tgt = cmds.duplicate(src)[0]
        cmds.setAttr(f"{tgt}.translateX", 20)
        cmds.setAttr(f"{tgt}.rotateZ", 90)
        cmds.makeIdentity(tgt, apply=True, rotate=True)  # bake the rotation

        want = mtk.XformUtils.get_bounding_box(tgt, "size", world_space=True)
        want_center = mtk.XformUtils.get_bounding_box(tgt, "center", world_space=True)

        instances = mtk.NodeUtils.replace_with_instances([src, tgt])

        got = mtk.XformUtils.get_bounding_box(instances[0], "size", world_space=True)
        got_center = mtk.XformUtils.get_bounding_box(
            instances[0], "center", world_space=True
        )
        for axis, g, w in zip("xyz", got, want):
            self.assertAlmostEqual(g, w, places=3, msg=f"world size {axis}")
        for axis, g, w in zip("xyz", got_center, want_center):
            self.assertAlmostEqual(g, w, places=3, msg=f"world center {axis}")

        # Still a real instance of the source shape.
        shape = cmds.listRelatives(instances[0], shapes=True, ni=True, fullPath=True)[0]
        self.assertGreater(
            len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []), 1
        )

    def test_replace_with_instances_registers_a_target_of_another_material(self):
        """The matcher tells meshes apart by the materials their faces wear and by how
        they are drawn; an instance is as its source here, so a frozen turned target of
        another material is laid where it was all the same. Added: 2026-12-24"""
        src = cmds.polyCube(name="src", width=4, height=2, depth=1)[0]
        tgt = cmds.duplicate(src)[0]
        cmds.setAttr(f"{tgt}.rotateZ", 90)
        cmds.makeIdentity(tgt, apply=True, rotate=True)
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="otherSG")
        cmds.sets(tgt, edit=True, forceElement=group)
        shape = cmds.listRelatives(tgt, shapes=True, fullPath=True)[0]
        cmds.setAttr(f"{shape}.castsShadows", False)

        instances = mtk.NodeUtils.replace_with_instances([src, tgt])

        got = mtk.XformUtils.get_bounding_box(instances[0], "size", world_space=True)
        for axis, g, w in zip("xyz", got, (2.0, 4.0, 1.0)):
            self.assertAlmostEqual(g, w, places=3, msg=f"world size {axis}")

    def test_replace_with_instances_center_pivot_without_freeze(self):
        """center_pivot must act even when freeze_transforms is False —
        passing translate=False into freeze_transforms is an explicit
        'freeze nothing' request, which returned before the centering step
        and made the option a silent no-op."""
        src = cmds.polyCube(name="src")[0]
        cmds.xform(src, ws=True, rotatePivot=(5, 5, 5))
        tgt = cmds.duplicate(src)[0]
        cmds.setAttr(f"{tgt}.translateX", 20)

        instances = mtk.NodeUtils.replace_with_instances(
            [src, tgt], center_pivot=True, freeze_transforms=False
        )

        rp = cmds.xform(instances[0], q=True, ws=True, rotatePivot=True)
        center = mtk.XformUtils.get_bounding_box(
            instances[0], "center", world_space=True
        )
        for axis, p, c in zip("xyz", rp, center):
            self.assertAlmostEqual(p, c, places=3, msg=f"pivot {axis} not centered")

    def test_replace_with_instances_frozen_rotation_under_rotated_parent(self):
        """The registration path sets the world matrix while the instance is
        still under the SOURCE's parent, then reparents under the target's —
        pin that the two steps compose under a transformed parent."""
        src = cmds.polyCube(name="src", width=4, height=2, depth=1)[0]
        tgt = cmds.duplicate(src)[0]
        cmds.setAttr(f"{tgt}.rotateZ", 90)
        cmds.makeIdentity(tgt, apply=True, rotate=True)
        grp = cmds.group(tgt, name="grp")
        cmds.setAttr(f"{grp}.rotate", 30, 40, 10)
        cmds.setAttr(f"{grp}.translateY", 5)
        tgt = cmds.listRelatives(grp, children=True, fullPath=True)[0]

        want = mtk.XformUtils.get_bounding_box(tgt, "size", world_space=True)
        want_center = mtk.XformUtils.get_bounding_box(tgt, "center", world_space=True)

        instances = mtk.NodeUtils.replace_with_instances([src, tgt])

        got = mtk.XformUtils.get_bounding_box(instances[0], "size", world_space=True)
        got_center = mtk.XformUtils.get_bounding_box(
            instances[0], "center", world_space=True
        )
        for axis, g, w in zip("xyz", got, want):
            self.assertAlmostEqual(g, w, places=3, msg=f"world size {axis}")
        for axis, g, w in zip("xyz", got_center, want_center):
            self.assertAlmostEqual(g, w, places=3, msg=f"world center {axis}")
        self.assertEqual(
            cmds.listRelatives(instances[0], parent=True)[0], grp, "wrong parent"
        )

    def test_replace_with_instances_mirrored_identical_target(self):
        """A mirrored (negative-scale) target whose object-space geometry is
        identical to the source takes the registration path and must come
        back with its exact world matrix — negative determinant included.
        (Which CHANNEL carries the mirror may differ from the target's own
        decomposition; the world matrix is the contract.)"""
        src = cmds.polyCube(name="src", width=4, height=2, depth=1)[0]
        tgt = cmds.duplicate(src)[0]
        cmds.setAttr(f"{tgt}.translateX", 20)
        cmds.setAttr(f"{tgt}.scaleX", -1)
        want = cmds.xform(tgt, q=True, ws=True, m=True)

        instances = mtk.NodeUtils.replace_with_instances([src, tgt])

        got = cmds.xform(instances[0], q=True, ws=True, m=True)
        for i, (g, w) in enumerate(zip(got, want)):
            self.assertAlmostEqual(g, w, places=4, msg=f"world matrix [{i}]")

    def test_replace_with_instances_keeps_target_name(self):
        """The replacement takes over the target's exact name: the target is
        deleted BEFORE the rename — renaming against the still-living target
        auto-suffixed ('my_wall' came back as 'my_wall1')."""
        src = cmds.polyCube(name="src")[0]
        tgt = cmds.polyCube(name="my_wall")[0]
        cmds.setAttr(f"{tgt}.translateX", 20)

        instances = mtk.NodeUtils.replace_with_instances([src, tgt])

        self.assertEqual(instances[0].split("|")[-1], "my_wall")

    def test_replace_with_instances_no_center_pivot_keeps_target_pivot(self):
        """With center_pivot off, the instance keeps the pivot of the object
        it replaced — including on the geometric-registration path."""
        src = cmds.polyCube(name="src")[0]
        tgt = cmds.duplicate(src)[0]
        cmds.setAttr(f"{tgt}.translateX", 20)
        cmds.xform(tgt, ws=True, rotatePivot=(22, 3, 1))
        want_rp = cmds.xform(tgt, q=True, ws=True, rotatePivot=True)

        instances = mtk.NodeUtils.replace_with_instances([src, tgt], center_pivot=False)

        got_rp = cmds.xform(instances[0], q=True, ws=True, rotatePivot=True)
        for axis, g, w in zip("xyz", got_rp, want_rp):
            self.assertAlmostEqual(g, w, places=3, msg=f"pivot {axis}")

    # -------------------------------------------------------------------------
    # Assembly Tests
    # -------------------------------------------------------------------------

    def test_create_assembly(self):
        """create_assembly parents the nodes under a new assembly node.

        Bug: it relied on the ``sceneAssembly`` plugin already being loaded;
        under mayapy it is not, so ``cmds.assembly`` raised "No object matches
        name" -- which this test used to swallow and pass. Fixed: 2026-10-02.
        """
        asm = NodeUtils.create_assembly([self.cyl], assembly_name="test_asm")

        self.assertEqual(cmds.nodeType(asm), "assemblyDefinition")
        self.assertEqual([c.split("|")[-1] for c in asm.children()], [self.cyl])

    # -------------------------------------------------------------------------
    # Render Node Tests
    # -------------------------------------------------------------------------

    def test_get_classification_tokens_drops_draw_overrides(self):
        """Draw-override / swatch tokens are not roles and must be dropped.

        Matching them is how ``aiBump2d`` (``drawdb/shader/surface/...``, role
        ``utility/shader``) reads as a surface shader.
        """
        tokens = NodeUtils.get_classification_tokens("bump2d")
        self.assertIn("utility/general/bump", tokens)
        self.assertFalse([t for t in tokens if t.startswith(("drawdb/", "swatch/"))])

        # Unknown type: empty, not an exception.
        self.assertEqual(NodeUtils.get_classification_tokens("noSuchNodeType"), [])

    def test_get_classification_tokens_draw_only_fallback(self):
        """A type classified ONLY by its draw override still reports a role."""
        raw = cmds.getClassification("adskMaterial") or []
        if not raw or any(
            not tok.startswith(("drawdb/", "swatch/"))
            for entry in raw
            for tok in entry.split(":")
        ):
            self.skipTest("adskMaterial is absent or no longer draw-only")
        # 'drawdb/shader/surface/adskMaterial' -> 'shader/surface/adskMaterial'
        self.assertEqual(
            NodeUtils.get_classification_tokens("adskMaterial"),
            ["shader/surface/adskMaterial"],
        )

    def test_create_render_node_flags_utility_types_as_utility(self):
        """A utility type must not be created as a shader.

        ``shadingNode -asShader`` parks the node in ``defaultShaderList1``,
        which is what ``cmds.ls(materials=True)`` reports — so a bump2d created
        that way shows up as a material (and gets a spurious shading group).
        """
        bump = NodeUtils.create_render_node("bump2d", name="test_render_bump")
        self.assertEqual(cmds.nodeType(bump), "bump2d")
        self.assertNotIn(bump, cmds.ls(materials=True) or [])
        self.assertFalse(cmds.listConnections(bump, type="shadingEngine"))

    def test_create_render_node_leaves_unset_creation_prefs_unset(self):
        """It restored both creation prefs as ints, so a pref the user never
        set was written into their saved prefs. Added: 2026-09-26
        """
        prefs = ("createMaterialsWithShadingGroup", "createTexturesWithPlacement")
        saved = {n: cmds.optionVar(q=n) for n in prefs if cmds.optionVar(exists=n)}
        self.addCleanup(
            lambda: [cmds.optionVar(intValue=(n, v)) for n, v in saved.items()]
        )
        for n in prefs:
            cmds.optionVar(remove=n)
        # Placement nodes take the createRenderNodeCB path, which reads them.
        NodeUtils.create_render_node(
            "file", name="test_render_prefs", create_placement_nodes=True
        )
        self.assertEqual([n for n in prefs if cmds.optionVar(exists=n)], [])

    def test_create_render_node(self):
        """Test create_render_node."""
        # Try to source the MEL script required
        try:
            mel.source("createRenderNode.mel")
        except Exception:
            pass

        try:
            # Create a shader
            shader = NodeUtils.create_render_node("lambert", name="test_lambert")
            if shader:
                self.assertNodeExists("test_lambert")
                self.assertEqual(cmds.nodeType(shader), "lambert")

            # Create a texture with placement
            tex = NodeUtils.create_render_node(
                "checker", name="test_checker", create_placement_nodes=True
            )
            if tex:
                self.assertNodeExists("test_checker")
                # Check for placement node connection
                self.assertTrue(cmds.listConnections(tex, type="place2dTexture"))
        except RuntimeError as e:
            if "Cannot find procedure" in str(e):
                print("Skipping create_render_node test: MEL procedure missing")
            else:
                raise e

    def test_get_constraint_targets_returns_only_the_targets(self):
        """Neither the constrained node (the constraint reads its pivots and
        parent matrix) nor the constraint itself (its weight plugs feed its
        own target compound) is a target."""
        a = cmds.spaceLocator(name="tgt_a")[0]
        b = cmds.spaceLocator(name="tgt_b")[0]
        cube = cmds.polyCube(name="driven_cube")[0]
        constraint = cmds.parentConstraint(a, b, cube)[0]

        self.assertEqual(NodeUtils.get_constraint_targets(constraint), [a, b])
        self.assertEqual(NodeUtils.get_constraint_targets("no_such_node"), [])
        self.assertEqual(NodeUtils.get_constraint_targets(cube), [])

    def test_classify_driver_names_every_driver_kind(self):
        """The one driver taxonomy: constraint, expression, driven key, keyed
        curve, IK, motion path, a passthrough walked to its source, and a raw
        nodeType for anything else -- with or without the batched facts."""
        loc = cmds.spaceLocator(name="src_loc")[0]
        cmds.setKeyframe(loc, attribute="tx", time=1, value=0)
        cmds.setKeyframe(loc, attribute="tx", time=10, value=5)
        keyed = cmds.listConnections(f"{loc}.tx", type="animCurve")[0]
        cube = cmds.polyCube(name="cls_cube")[0]
        constraint = cmds.pointConstraint(loc, cube)[0]
        driven = cmds.polyCube(name="cls_driven")[0]
        cmds.setDrivenKeyframe(f"{driven}.ty", currentDriver=f"{loc}.tx", dv=0, v=0)
        cmds.setDrivenKeyframe(f"{driven}.ty", currentDriver=f"{loc}.tx", dv=5, v=2)
        sdk = cmds.listConnections(f"{driven}.ty", type="animCurve")[0]
        expr_cube = cmds.polyCube(name="cls_expr")[0]
        expression = cmds.expression(s=f"{expr_cube}.tz = time;", name="cls_expression")
        through_raw = cmds.createNode("multiplyDivide", name="cls_mult_raw")
        cmds.connectAttr(f"{loc}.tx", f"{through_raw}.input1X")
        through_semantic = cmds.createNode("multiplyDivide", name="cls_mult_sem")
        cmds.connectAttr(f"{loc}.tx", f"{through_semantic}.input1X")
        cmds.connectAttr(
            f"{constraint}.constraintTranslateY", f"{through_semantic}.input1Y"
        )
        dist = cmds.createNode("distanceBetween", name="cls_dist")

        expect = {
            constraint: (constraint, "constraint"),
            expression: (expression, "expression"),
            sdk: (sdk, "driven_key"),
            keyed: (keyed, "keyframe"),
            dist: (dist, "distanceBetween"),
        }
        for node, want in expect.items():
            self.assertEqual(Attributes.classify_driver(node), want, node)
        # A passthrough walks to what feeds it: a node with no semantic type
        # is reported raw (the locator, whose plug carries the value), and a
        # semantic driver anywhere among the inputs wins over such a fallback.
        self.assertEqual(Attributes.classify_driver(through_raw), (loc, "transform"))
        self.assertEqual(
            Attributes.classify_driver(through_semantic), (constraint, "constraint")
        )
        # Batched facts short-circuit the per-node queries, same answers.
        self.assertEqual(
            Attributes.classify_driver(
                constraint, node_type="pointConstraint", is_constraint=True
            ),
            (constraint, "constraint"),
        )
        self.assertEqual(
            Attributes.classify_driver(
                sdk, node_type=cmds.nodeType(sdk), is_driven=True
            ),
            (sdk, "driven_key"),
        )
        self.assertEqual(
            Attributes.classify_driver(keyed, is_constraint=False, is_driven=False),
            (keyed, "keyframe"),
        )
        # trace_upstream is the plug-level form of the same answer.
        self.assertEqual(
            Attributes.trace_upstream(f"{cube}.translateX"), (constraint, "constraint")
        )


class TestUpstreamAnimCurves(MayaTkTestCase):
    """``Attributes.upstream_anim_curves``: exactly the curves that drive the
    attribute asked for, through layers and utility nodes, and nothing of
    another attribute or another node."""

    @staticmethod
    def _curves(plug: str) -> list:
        return cmds.listConnections(plug, source=True, destination=False) or []

    def _layered_pair(self):
        """Two cubes keyed on the base layer and on one animation layer."""
        cubes = [cmds.polyCube(name=name)[0] for name in ("up_a", "up_b")]
        for cube in cubes:
            cmds.setKeyframe(cube, attribute="translateX", time=1, value=0)
            cmds.setKeyframe(cube, attribute="translateX", time=10, value=5)
            cmds.setKeyframe(cube, attribute="rotateX", time=1, value=0)
        cmds.setKeyframe(cubes[0], attribute="translateY", time=1, value=1)
        layer = cmds.animLayer("up_layer")
        cmds.select(cubes)
        cmds.animLayer(layer, edit=True, addSelectedObjects=True)
        for cube in cubes:
            for attr, value in (("translateX", 9), ("rotateX", 30)):
                cmds.setKeyframe(
                    cube, attribute=attr, time=5, value=value, animLayer=layer
                )
        return cubes, layer

    def _layer_curves(self, cube: str, attr: str) -> set:
        """The base and layer curves of *cube*.*attr*, read off its blend node."""
        blend = self._curves(f"{cube}.{attr}")[0]
        self.assertTrue(cmds.nodeType(blend).startswith("animBlendNode"), blend)
        curves = cmds.listConnections(
            blend, source=True, destination=False, type="animCurve"
        )
        self.assertEqual(len(curves), 2, curves)
        return set(curves)

    def test_a_key_on_an_animation_layer_is_found_through_its_blend_node(self):
        (cube, other), layer = self._layered_pair()
        for attr in ("translateX", "rotateX"):
            want = self._layer_curves(cube, attr)
            self.assertEqual(
                set(Attributes.upstream_anim_curves(f"{cube}.{attr}")), want, attr
            )
        # A keyed layer weight drives the attribute too.
        cmds.setKeyframe(f"{layer}.weight", time=1, value=1)
        weight = self._curves(f"{layer}.weight")
        self.assertEqual(
            set(Attributes.upstream_anim_curves(f"{cube}.translateX")),
            self._layer_curves(cube, "translateX") | set(weight),
        )

    def test_no_curve_of_another_node_keyed_on_the_same_layer(self):
        (cube, other), _ = self._layered_pair()
        theirs = set().union(
            *(self._layer_curves(other, attr) for attr in ("translateX", "rotateX"))
        )
        for plug_precise in (True, False):
            for target, depth in ((f"{cube}.translateX", None), (cube, 8)):
                found = set(
                    Attributes.upstream_anim_curves(
                        target, plug_precise=plug_precise, depth=depth
                    )
                )
                self.assertTrue(found, (target, plug_precise))
                self.assertFalse(found & theirs, (target, plug_precise, found))
        # Read off the node, every curve of its own channels and none of the other's.
        ty_blend = self._curves(f"{cube}.translateY")[0]
        mine = (
            self._layer_curves(cube, "translateX")
            | self._layer_curves(cube, "rotateX")
            | set(cmds.listConnections(ty_blend, source=True, type="animCurve"))
        )
        found = set(Attributes.upstream_anim_curves(cube))
        self.assertTrue(mine <= found, found)
        self.assertFalse(found & theirs, found)

    def test_utility_nodes_and_compound_connections_keep_to_the_one_attribute(self):
        ctrl = cmds.spaceLocator(name="up_ctrl")[0]
        cmds.addAttr(ctrl, longName="switch", attributeType="double", keyable=True)
        cmds.addAttr(ctrl, longName="relay", attributeType="double", keyable=True)
        cmds.setKeyframe(ctrl, attribute="switch", time=1, value=0)
        cmds.setKeyframe(ctrl, attribute="switch", time=10, value=1)
        cmds.connectAttr(f"{ctrl}.switch", f"{ctrl}.relay")
        reverse = cmds.createNode("reverse", name="up_reverse")
        cmds.connectAttr(f"{ctrl}.relay", f"{reverse}.inputX")
        cmds.setKeyframe(ctrl, attribute="translateZ", time=1, value=0)
        cmds.setKeyframe(ctrl, attribute="rotateY", time=1, value=0)
        cube = cmds.polyCube(name="up_driven")[0]
        cmds.connectAttr(f"{reverse}.outputX", f"{cube}.visibility")
        cmds.connectAttr(f"{ctrl}.translate", f"{cube}.translate")
        switch = self._curves(f"{ctrl}.switch")
        tz = self._curves(f"{ctrl}.translateZ")

        self.assertEqual(Attributes.upstream_anim_curves(f"{cube}.visibility"), switch)
        self.assertEqual(Attributes.upstream_anim_curves(f"{cube}.translateZ"), tz)
        self.assertEqual(Attributes.upstream_anim_curves(f"{cube}.translateX"), [])
        # A key under a pairBlend (keyed and constrained): its own curve, and
        # the constraint ends the branch when only passthrough nodes are walked.
        loc = cmds.spaceLocator(name="up_target")[0]
        cmds.setKeyframe(loc, attribute="translateX", time=20, value=4)
        blended = cmds.polyCube(name="up_blended")[0]
        cmds.setKeyframe(blended, attribute="translateX", time=1, value=0)
        own = self._curves(f"{blended}.translateX")
        cmds.pointConstraint(loc, blended)
        self.assertEqual(
            Attributes.upstream_anim_curves(
                f"{blended}.translateX", passthrough_types=Attributes.PASSTHROUGH_TYPES
            ),
            own,
        )
        self.assertEqual(
            set(Attributes.upstream_anim_curves(f"{blended}.translateX")),
            set(own) | set(self._curves(f"{loc}.translateX")),
        )

    def test_a_deformer_chain_and_a_matrix_network_reach_the_keys(self):
        cmds.select(clear=True)
        root = cmds.joint(position=(0, 0, 0), name="up_root")
        tip = cmds.joint(position=(0, 5, 0), name="up_tip")
        cmds.setKeyframe(tip, attribute="translateY", time=1, value=5)
        cmds.setKeyframe(tip, attribute="translateY", time=10, value=8)
        curve = cmds.curve(degree=1, point=[(0, 0, 0), (0, 5, 0)], name="up_curve")
        cmds.skinCluster(root, tip, curve)
        info = cmds.arclen(curve, constructionHistory=True)
        tip_ty = self._curves(f"{tip}.translateY")
        for plug_precise in (True, False):
            self.assertEqual(
                Attributes.upstream_anim_curves(
                    f"{info}.arcLength", plug_precise=plug_precise
                ),
                tip_ty,
            )

        ctrl = cmds.spaceLocator(name="up_matrix_ctrl")[0]
        cmds.setKeyframe(ctrl, attribute="translateZ", time=1, value=0)
        cmds.addAttr(ctrl, longName="unused", attributeType="double", keyable=True)
        cmds.setKeyframe(ctrl, attribute="unused", time=1, value=0)
        mult = cmds.createNode("multMatrix", name="up_mult")
        cmds.connectAttr(f"{ctrl}.worldMatrix[0]", f"{mult}.matrixIn[0]")
        cube = cmds.polyCube(name="up_opm")[0]
        cmds.connectAttr(f"{mult}.matrixSum", f"{cube}.offsetParentMatrix")
        self.assertEqual(
            Attributes.upstream_anim_curves(f"{cube}.offsetParentMatrix"),
            self._curves(f"{ctrl}.translateZ"),
        )


class TestInstancedShapeHelpers(MayaTkTestCase):
    """Instanced-shape detection and the safe uninstance path."""

    def _make_history_group(self, name="pih"):
        """An instanced pair whose shape carries a deformer — so both the
        visible shape AND the intermediate (orig) shape are shared."""
        src = cmds.polyCube(name=f"{name}_m0")[0]
        cmds.select(src)
        cmds.nonLinear(type="bend")
        sib = cmds.instance(src, name=f"{name}_m1")[0]
        cmds.setAttr(f"{sib}.translateX", 8)
        cmds.setAttr(f"{src}.rotateY", 30)
        cmds.setAttr(f"{src}.scaleX", 2)
        return cmds.ls([src, sib], long=True)

    def test_get_instanced_shapes_includes_intermediates(self):
        """Regression: a shared orig shape blocks makeIdentity exactly like a
        shared visible shape, so it must be reported as instanced."""
        src, _ = self._make_history_group("gis")
        all_inst = NodeUtils.get_instanced_shapes(src)
        visible_inst = NodeUtils.get_instanced_shapes(src, intermediate=False)

        self.assertEqual(len(all_inst), 2)
        self.assertEqual(len(visible_inst), 1)
        self.assertTrue(any(NodeUtils.is_intermediate(s) for s in all_inst))

    def test_get_instanced_shapes_descendants_sees_a_group_of_instances(self):
        """A GROUP of instances must report as instanced when scanning the subtree.

        Every export guard scans the selection, but an export ships the whole
        subtree -- so without this the common case (select a group of instanced
        walls) reported nothing, and the flat USD carrier shipped N independent
        meshes with no refusal and no warning.
        """
        wall = cmds.polyCube(name="gid_wall")[0]
        copies = [cmds.instance(wall)[0] for _ in range(3)]
        grp = cmds.ls(cmds.group([wall, *copies], name="gid_grp"), long=True)[0]

        # Blind without the flag: the group has no child SHAPE of its own.
        self.assertEqual(NodeUtils.get_instanced_shapes(grp), [])

        found = NodeUtils.get_instanced_shapes(grp, descendants=True)
        # One shape, worn four times -- and an instanced shape has one full DAG
        # path PER instance, so the paths count instances, not distinct shapes.
        self.assertEqual(len(found), 4)
        self.assertEqual({p.split("|")[-1] for p in found}, {"gid_wallShape"})
        # A list of roots is accepted too -- that is what save_as hands in.
        self.assertEqual(NodeUtils.get_instanced_shapes([grp], descendants=True), found)

    def test_uninstance_with_delete_history_detaches_and_freezes(self):
        """Regression: uninstance forked visible shapes only, so the shared
        orig shape survived and uninstance(freeze=True) silently did
        nothing. Baking the history away is what actually detaches it."""
        src, sib = self._make_history_group("uif")

        NodeUtils.uninstance(src, freeze=True, delete_history=True)

        self.assertEqual(NodeUtils.get_instanced_shapes(src), [])
        for v in cmds.getAttr(f"{src}.scale")[0]:
            self.assertAlmostEqual(v, 1.0, places=4)
        # The sibling keeps real geometry (a fork of the orig shape would
        # have invalidated the deformer's per-instance input and left it
        # evaluating to an empty mesh).
        sib_shape = cmds.listRelatives(
            sib, shapes=True, fullPath=True, noIntermediate=True
        )[0]
        self.assertGreater(cmds.polyEvaluate(sib_shape, vertex=True), 0)

    def test_uninstance_leaves_shared_intermediate_alone_by_default(self):
        """Forking a live-history orig shape empties the remaining
        instances, so it must be left shared (and reported) unless the
        caller opts into baking the history away."""
        src, sib = self._make_history_group("uil")

        NodeUtils.uninstance(src)

        remaining = NodeUtils.get_instanced_shapes(src)
        self.assertTrue(remaining)
        self.assertTrue(all(NodeUtils.is_intermediate(s) for s in remaining))
        sib_shape = cmds.listRelatives(
            sib, shapes=True, fullPath=True, noIntermediate=True
        )[0]
        self.assertGreater(cmds.polyEvaluate(sib_shape, vertex=True), 0)

    def test_a_kept_shared_intermediate_is_reported_as_maya_info(self):
        """Not quiet, the shape left shared is reported as the class's other
        reports are, through ``MGlobal.displayInfo``. Bug: it was printed, the
        one quiet-gated report the 2026-12-02 pass missed. Fixed: 2026-12-03"""
        import contextlib
        import io
        from unittest import mock

        import maya.api.OpenMaya as om

        src, _sib = self._make_history_group("uiq")
        mglobal = mock.MagicMock(wraps=om.MGlobal)
        mglobal.displayInfo = mock.Mock()
        printed = io.StringIO()
        with mock.patch.object(om, "MGlobal", mglobal):
            with contextlib.redirect_stdout(printed):
                NodeUtils.uninstance(src, quiet=False)

        said = " ".join(str(c.args[0]) for c in mglobal.displayInfo.call_args_list)
        self.assertIn("keeps a shared intermediate", said)
        self.assertNotIn("keeps a shared intermediate", printed.getvalue())


class TestPreserveInstancing(MayaTkTestCase):
    """``NodeUtils.preserve_instancing`` — localize a shape-editing op to the
    objects it was aimed at, then re-instance in place."""

    def _group(self, n=3, name="pi"):
        """*n* instances of one cube, spaced along X."""
        master = cmds.polyCube(name=f"{name}_m0")[0]
        members = [master]
        for i in range(1, n):
            sib = cmds.instance(master, name=f"{name}_m{i}")[0]
            cmds.setAttr(f"{sib}.translateX", 10 * i)
            members.append(sib)
        return cmds.ls(members, long=True)

    @staticmethod
    def _bbox(node):
        return [round(v, 5) for v in cmds.exactWorldBoundingBox(node)]

    @staticmethod
    def _shape(node):
        """The shape's NODE identity, not its path — two instances resolve to
        different DAG paths for the very same node."""
        path = cmds.listRelatives(node, shapes=True, fullPath=True, ni=True)[0]
        return cmds.ls(path, uuid=True)[0]

    @staticmethod
    def _nudge(node, delta=(0, 1, 0)):
        """Move the object's POINTS — the shared-datablock write that drags
        every sibling along when it isn't scoped."""
        cmds.move(*delta, f"{node}.vtx[*]", relative=True, objectSpace=True)

    def test_scoped_edit_leaves_untargeted_siblings_alone(self):
        """The bug behind the pivot-bake report: editing one instance's
        points moved every other member of its group."""
        master, sib1, sib2 = self._group(3, "pia")
        before = [self._bbox(sib1), self._bbox(sib2)]

        with NodeUtils.preserve_instancing(master):
            self._nudge(master)

        self.assertEqual([self._bbox(sib1), self._bbox(sib2)], before)
        # The edited member had to fork to hold its own points...
        self.assertNotEqual(self._shape(master), self._shape(sib1))
        # ...but the members nobody touched are still instances of each other.
        self.assertEqual(self._shape(sib1), self._shape(sib2))

    def test_group_edited_as_a_whole_is_re_instanced_in_place(self):
        """Every member edited identically still describes ONE datablock, so
        the scope must hand the instancing back rather than leave three
        unique shapes behind."""
        members = self._group(3, "pib")
        before = [self._bbox(m) for m in members]

        with NodeUtils.preserve_instancing(members):
            for m in members:
                self._nudge(m)

        self.assertEqual(len({self._shape(m) for m in members}), 1)
        # In place: the edit applied, and no transform was moved to achieve it.
        after = [self._bbox(m) for m in members]
        for b, a in zip(before, after):
            self.assertAlmostEqual(a[1] - b[1], 1.0, places=5)
            self.assertAlmostEqual(a[0], b[0], places=5)

    def test_divergent_edits_stay_unique(self):
        """Two members that no longer agree cannot share one datablock — the
        scope must leave them forked rather than snap one onto the other."""
        master, sib = self._group(2, "pic")

        with NodeUtils.preserve_instancing([master, sib]):
            self._nudge(master, (0, 1, 0))
            self._nudge(sib, (0, 5, 0))

        self.assertNotEqual(self._shape(master), self._shape(sib))
        self.assertAlmostEqual(
            cmds.exactWorldBoundingBox(sib)[4] - cmds.exactWorldBoundingBox(master)[4],
            4.0,
            places=5,
        )

    def test_partial_group_edited_together_re_instances_among_itself(self):
        """A subset edited identically re-instances within the subset, while
        the members left out keep the original shape."""
        m0, m1, m2 = self._group(3, "pid")
        untouched_before = self._bbox(m2)

        with NodeUtils.preserve_instancing([m0, m1]):
            self._nudge(m0)
            self._nudge(m1)

        self.assertEqual(self._shape(m0), self._shape(m1))
        self.assertNotEqual(self._shape(m0), self._shape(m2))
        self.assertEqual(self._bbox(m2), untouched_before)

    def test_non_instanced_objects_round_trip_untouched(self):
        """The scope has to be free to wrap unconditionally."""
        cube = cmds.polyCube(name="pie_lone")[0]
        shape, before = self._shape(cube), self._bbox(cube)

        with NodeUtils.preserve_instancing(cube):
            pass

        self.assertEqual(self._shape(cube), shape)
        self.assertEqual(self._bbox(cube), before)

    def test_shapes_without_points_are_left_alone(self):
        """A locator has no points for an op to write through, and no way to
        prove two copies identical afterwards — forking it would be a scene
        change the scope could never take back."""
        loc = cmds.spaceLocator(name="pih_loc")[0]
        sib = cmds.instance(loc, name="pih_loc1")[0]
        shape = cmds.listRelatives(loc, shapes=True, fullPath=True)[0]

        with NodeUtils.preserve_instancing([loc, sib]):
            pass

        self.assertEqual(len(cmds.listRelatives(shape, allParents=True) or []), 2)

    def test_restores_even_when_the_operation_raises(self):
        """A failed op must not strand the scene mid-fork."""
        members = self._group(2, "pif")

        with self.assertRaises(RuntimeError):
            with NodeUtils.preserve_instancing(members):
                raise RuntimeError("boom")

        self.assertEqual(len({self._shape(m) for m in members}), 1)

    @staticmethod
    def _make_sg(name):
        shader = cmds.shadingNode("lambert", asShader=True, name=name)
        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{name}_SG"
        )
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        return sg

    @staticmethod
    def _assigned_sgs(node):
        path = cmds.listRelatives(node, shapes=True, fullPath=True, ni=True)[0]
        return [
            s
            for s in (cmds.listSets(object=path, type=1) or [])
            if cmds.nodeType(s) == "shadingEngine"
        ]

    def test_per_instance_shading_survives_the_round_trip(self):
        """Two members of one group on DIFFERENT materials — the case
        ``freeze_instanced_group`` documents as the way instance surgery goes
        wrong. Adding/removing DAG instance edges renumbers ``instObjGroups``,
        so the re-link has to re-apply each assignment BY PATH or the members
        come back sharing one material."""
        m0, m1 = self._group(2, "pig")
        sg_a, sg_b = self._make_sg("pigA"), self._make_sg("pigB")
        for node, sg in ((m0, sg_a), (m1, sg_b)):
            cmds.sets(
                cmds.listRelatives(node, shapes=True, fullPath=True, ni=True)[0],
                edit=True,
                forceElement=sg,
            )

        with NodeUtils.preserve_instancing([m0, m1]):
            self._nudge(m0)
            self._nudge(m1)

        self.assertEqual(self._shape(m0), self._shape(m1))  # still instanced
        self.assertEqual(self._assigned_sgs(m0), [sg_a])
        self.assertEqual(self._assigned_sgs(m1), [sg_b])

    def test_deformed_instance_keeps_its_deformer_and_its_siblings(self):
        """The visible shape is deformer OUTPUT and shared. Forking it must
        not empty the sibling (the failure mode ``uninstance`` documents for
        a shared ORIG shape), and the sibling must not move."""
        src = cmds.polyCube(name="pid_m0", sx=4, sy=4, sz=4)[0]
        cmds.select(src)
        cmds.nonLinear(type="bend")
        sib = cmds.instance(src, name="pid_m1")[0]
        cmds.setAttr(f"{sib}.translateX", 10)
        before = self._bbox(sib)
        verts = cmds.polyEvaluate(
            cmds.listRelatives(sib, shapes=True, fullPath=True, ni=True)[0], vertex=True
        )

        with NodeUtils.preserve_instancing(src):
            self._nudge(src)

        self.assertEqual(self._bbox(sib), before)
        for node in (src, sib):
            shape = cmds.listRelatives(node, shapes=True, fullPath=True, ni=True)[0]
            self.assertEqual(cmds.polyEvaluate(shape, vertex=True), verts)


class TestGetInputShape(MayaTkTestCase):
    """``NodeUtils.get_input_shape`` — where a geometry write has to land."""

    def test_undeformed_mesh_returns_its_renderable_shape(self):
        mesh = cmds.polyCube(name="isPlain")[0]
        self.assertEqual(NodeUtils.get_input_shape(mesh), self.live_shape(mesh))

    def test_deformed_mesh_returns_the_shape_feeding_the_deformer(self):
        mesh, _joints, skin = self.create_skinned_mesh("isSkin")
        picked = NodeUtils.get_input_shape(mesh)

        self.assertNotEqual(picked, self.live_shape(mesh))
        self.assertTrue(cmds.getAttr(f"{picked}.intermediateObject"))
        # The authority: what the deformer actually reads.
        feeding = (
            cmds.listConnections(
                f"{skin}.input[0].inputGeometry",
                source=True,
                destination=False,
                shapes=True,
            )
            or []
        )
        self.assertTrue(feeding)
        self.assertEqual(picked.split("|")[-1], feeding[0].split("|")[-1])

    def test_a_stray_intermediate_is_not_mistaken_for_the_input(self):
        """An orphan intermediate must not win over the deformer's real input.

        Picking the first intermediate in DAG order would write the data into
        a shape nothing reads — silently, with no error.
        """
        mesh, _joints, skin = self.create_skinned_mesh("isStray")
        real = NodeUtils.get_input_shape(mesh)

        # A second intermediate wired to nothing. It must come FIRST in DAG
        # order or this test is vacuous: a new shape is appended LAST, where
        # even the old first-intermediate-wins code picked correctly.
        stray = cmds.createNode("mesh", name="strayShape", parent=mesh, skipSelect=True)
        cmds.setAttr(f"{stray}.intermediateObject", 1)
        cmds.reorder(stray, front=True)

        intermediates = [
            s
            for s in cmds.listRelatives(mesh, shapes=True, fullPath=True) or []
            if cmds.getAttr(f"{s}.intermediateObject")
        ]
        self.assertNotEqual(intermediates[0], real, "fixture is not discriminating")
        self.assertEqual(NodeUtils.get_input_shape(mesh), real)


class TestStaticCopy(MayaTkTestCase):
    """``NodeUtils.static_copy`` — a throwaway copy that shares NOTHING with
    its source.

    Bridges duplicate a mesh to export it. ``cmds.duplicate(ic=True)`` on a
    skinned mesh wires the copy in as a SECOND OUTPUT of the source's
    skinCluster, so the FBX export walks the influence skeleton — which is
    how the RizomUV round-trip left a tube rig's joints stale (measured:
    first pose after Pack off by 2.0 units, cleared only by a scene-wide
    dgdirty or undo).
    """

    def test_copy_is_not_wired_into_the_source_deformer(self):
        mesh, _joints, skin = self.create_skinned_mesh("scSkin")
        copy = NodeUtils.static_copy(mesh)

        driven = cmds.skinCluster(skin, query=True, geometry=True) or []
        self.assertEqual(len(driven), 1, f"copy became a deformer output: {driven}")
        self.assertEqual(cmds.ls(cmds.listHistory(copy) or [], type="skinCluster"), [])
        self.assertSkinIntact(mesh)

    def test_copy_carries_no_intermediate_shape(self):
        mesh, _joints, _skin = self.create_skinned_mesh("scOrig")
        copy = NodeUtils.static_copy(mesh)
        shapes = cmds.listRelatives(copy, shapes=True, fullPath=True) or []
        self.assertEqual(len(shapes), 1, shapes)
        self.assertFalse(NodeUtils.is_intermediate(shapes[0]))

    def test_copy_strips_child_transforms(self):
        parent = cmds.polyCube(name="scParent")[0]
        child = cmds.polyCube(name="scChild")[0]
        cmds.parent(child, parent)
        copy = NodeUtils.static_copy(parent)
        self.assertEqual(
            cmds.listRelatives(copy, children=True, type="transform") or [], []
        )
        # The source keeps its child.
        self.assertTrue(cmds.objExists(f"{parent}|{child}"))

    def test_copy_keeps_geometry_and_takes_a_name(self):
        mesh, _joints, _skin = self.create_skinned_mesh("scGeo")
        copy = NodeUtils.static_copy(mesh, name="scGeo_payload")
        self.assertEqual(copy.rsplit("|", 1)[-1], "scGeo_payload")
        self.assertEqual(
            cmds.polyEvaluate(copy, vertex=True), cmds.polyEvaluate(mesh, vertex=True)
        )
        # Full path, resolvable even beside a same-named node elsewhere.
        self.assertTrue(copy.startswith("|"))
        self.assertEqual(len(cmds.ls(copy)), 1)

    def test_a_shape_resolves_to_its_transform(self):
        """Deriving the path from a SHAPE's parent would file the copy under
        the source transform instead of beside it."""
        mesh = cmds.polyCube(name="scViaShape")[0]
        shape = cmds.listRelatives(mesh, shapes=True, fullPath=True)[0]
        copy = NodeUtils.static_copy(shape)
        self.assertTrue(cmds.objExists(copy), copy)
        self.assertEqual(cmds.listRelatives(copy, parent=True), None)
        self.assertNotEqual(copy.rsplit("|", 1)[-1], "scViaShape")

    def test_strip_children_false_keeps_the_subtree(self):
        grp = cmds.group(empty=True, name="scTree")
        kid = cmds.polyCube(name="scLeaf")[0]
        cmds.parent(kid, grp)
        copy = NodeUtils.static_copy(grp, strip_children=False)
        meshes = cmds.listRelatives(copy, allDescendents=True, type="mesh") or []
        self.assertEqual(len(meshes), 1)

    def test_copy_lands_beside_its_source(self):
        grp = cmds.group(empty=True, name="scGrp")
        mesh = cmds.polyCube(name="scUnder")[0]
        mesh = cmds.parent(mesh, grp)[0]
        copy = NodeUtils.static_copy(f"{grp}|{mesh}")
        self.assertEqual(
            cmds.listRelatives(copy, parent=True, fullPath=True), [f"|{grp}"]
        )


class TestDeformersPreserved(MayaTkTestCase):
    """``NodeUtils.deformers_preserved`` — a bridge's tripwire.

    Every bridge write-back (UVs from RizomUV, an external unwrap) is meant
    to touch ONE attribute of the original mesh. This guard makes any path
    that unbinds a rigged mesh fail loudly inside the bridge's undo chunk
    instead of shipping a silently dead rig.
    """

    def test_passes_when_nothing_changes(self):
        mesh, _joints, _skin = self.create_skinned_mesh("dpOk")
        with NodeUtils.deformers_preserved([mesh]):
            cmds.polyEditUV(f"{mesh}.map[*]", uValue=0.1)
        self.assertSkinIntact(mesh)

    def test_raises_naming_the_lost_deformer(self):
        mesh, _joints, skin = self.create_skinned_mesh("dpLost")
        with self.assertRaises(RuntimeError) as ctx:
            with NodeUtils.deformers_preserved([mesh], label="Test bridge"):
                cmds.delete(mesh, constructionHistory=True)  # the old bug
        message = str(ctx.exception)
        self.assertIn(skin, message)
        self.assertIn("Test bridge", message)

    def test_raises_when_the_deformer_no_longer_drives_the_mesh(self):
        """A cluster that still exists but was disconnected is just as dead."""
        mesh, _joints, skin = self.create_skinned_mesh("dpUnwired")
        with self.assertRaises(RuntimeError):
            with NodeUtils.deformers_preserved([mesh]):
                # Unbind keeps the joints but the mesh no longer deforms.
                cmds.skinCluster(skin, edit=True, unbind=True)

    def test_raises_on_a_topology_change(self):
        mesh, _joints, _skin = self.create_skinned_mesh("dpTopo")
        with self.assertRaises(RuntimeError):
            with NodeUtils.deformers_preserved([mesh]):
                cmds.polyReduce(mesh, percentage=50, constructionHistory=False)

    def test_an_inner_exception_is_not_masked(self):
        mesh, _joints, _skin = self.create_skinned_mesh("dpInner")
        with self.assertRaises(ValueError):
            with NodeUtils.deformers_preserved([mesh]):
                cmds.delete(mesh, constructionHistory=True)
                raise ValueError("the real error")

    def test_undeformed_meshes_are_simply_ignored(self):
        cube = cmds.polyCube(name="dpPlain")[0]
        with NodeUtils.deformers_preserved([cube, "dpNoSuchNode"]):
            cmds.delete(cube, constructionHistory=True)


class TestDeleteHistory(MayaTkTestCase):
    """``NodeUtils.delete_history`` — the deformer-safe *Delete History*.

    The primitive every tool reaches for instead of a bare
    ``cmds.delete(obj, ch=True)``, which silently unbinds a rigged mesh.
    """

    def _poly_history(self, mesh):
        shape = self.live_shape(mesh)
        return [
            n
            for n in cmds.listHistory(shape) or []
            if cmds.nodeType(n).startswith("poly")
        ]

    def test_clears_construction_history_by_default(self):
        mesh = cmds.polyCylinder(name="dhPlain", r=1, h=4, ch=True)[0]
        cmds.polySoftEdge(mesh, angle=0, ch=True)
        self.assertTrue(self._poly_history(mesh))

        NodeUtils.delete_history(mesh)

        self.assertEqual(self._poly_history(mesh), [])

    def test_preserves_the_deformer_stack_by_default(self):
        mesh, _joints, skin = self.create_skinned_mesh("dhSkin")
        cmds.polySoftEdge(mesh, angle=0, ch=True)

        NodeUtils.delete_history(mesh)

        self.assertSkinIntact(mesh)
        self.assertTrue(cmds.objExists(skin))

    def test_preserve_deformers_false_wipes_everything(self):
        """The explicit opt-out still behaves like Maya's Delete History."""
        mesh, _joints, _skin = self.create_skinned_mesh("dhWipe")

        NodeUtils.delete_history(mesh, preserve_deformers=False)

        shape = self.live_shape(mesh)
        self.assertEqual(cmds.ls(cmds.listHistory(shape) or [], type="skinCluster"), [])

    def test_deformation_is_unchanged(self):
        mesh, joints, _skin = self.create_skinned_mesh("dhPose")
        cmds.setAttr(f"{joints[1]}.rotateZ", 45)
        before = cmds.xform(f"{mesh}.vtx[*]", query=True, ws=True, t=True)
        cmds.setAttr(f"{joints[1]}.rotateZ", 0)

        NodeUtils.delete_history(mesh)

        cmds.setAttr(f"{joints[1]}.rotateZ", 45)
        after = cmds.xform(f"{mesh}.vtx[*]", query=True, ws=True, t=True)
        self.assertLess(max(abs(a - b) for a, b in zip(before, after)), 1e-5)

    def test_accepts_many_objects_and_ignores_missing(self):
        skinned, _joints, _skin = self.create_skinned_mesh("dhBatch")
        plain = cmds.polyCube(name="dhBatchCube", ch=True)[0]

        NodeUtils.delete_history([skinned, plain, "dhBatch_no_such_node"])

        self.assertSkinIntact(skinned)
        self.assertEqual(self._poly_history(plain), [])


class TestDeleteHistoryKeepsASkin(SkinnedMeshes, MayaTkTestCase):
    """``NodeUtils.delete_history`` on a skin that was modeled over: Maya's bake rounds the weights, blends the
    vertices a split made like another vertex, and those made anew not at all."""

    def setUp(self):
        super().setUp()
        self.body, self.joints, self.skin = self.create_skinned_mesh("dhBody")
        rows = np.random.default_rng(3).random((cmds.polyEvaluate(self.body, vertex=True), len(self.joints)))
        mtk.SkinUtils.set_weights(self.skin, (rows / rows.sum(axis=1, keepdims=True)).ravel(), normalize=False)
        cmds.setAttr(f"{self.skin}.skinningMethod", 2)  # each vertex goes by dual quaternions as far as it says
        SkinRecord.write_blend(self.skin, np.random.default_rng(4).uniform(0.2, 0.8, len(rows)))
        self._pose(self.joints, 40)
        self.own = self._held()

    def _held(self):
        """A row a vertex: its weights, and its blend."""
        record = SkinRecord(self.skin)
        return np.column_stack([record.weights, record.blend])

    def _went(self):
        """Where the rig takes the mesh, in two poses."""
        here = self._corners(self.body)
        self._pose(self.joints, -25)
        there = self._corners(self.body)
        self._pose(self.joints, 40)
        return here, there

    def _split(self, **moved):
        cmds.polyChipOff(f"{self.body}.f[0:20]", duplicate=False, keepFacesTogether=True, **moved)

    def _rows_off(self, rows):
        """How far each of *rows* is from the nearest one the skin was given."""
        return np.abs(rows[:, None] - self.own[None]).max(axis=2).min(axis=1)

    def _delete_history(self):
        self.assertEqual(NodeUtils.delete_history(self.body), [self.body])
        self.assertEqual(cmds.listHistory(self.body, pruneDagObjects=True), [self.skin])
        self.assertEqual(cmds.getAttr(f"{self.skin}.normalizeWeights"), 1)
        return self._held()

    def test_split_vertices_and_those_left_by_deleted_faces_hold_what_they_held(self):
        for kind, model in (
            ("split", self._split),
            ("deleted", lambda: cmds.delete(f"{self.body}.f[0:20]")),
            ("deleted by a node", lambda: cmds.polyDelFacet(f"{self.body}.f[0:20]")),
        ):
            with self.subTest(kind=kind):
                self.setUp()
                model()
                here, there = self._went()
                held = self._delete_history()
                self.assertEqual(self._rows_off(held).max(), 0)
                now, then = self._went()
                self.assertLess(np.linalg.norm(now - here, axis=1).max(), 1e-5)
                self.assertLess(np.linalg.norm(then - there, axis=1).max(), 1e-5)

    def test_vertices_moved_beside_deleted_faces_hold_what_they_held(self):
        """No vertex has another number: where it was is not asked."""
        cmds.polyDelFacet(f"{self.body}.f[30]")
        cmds.polyMoveVertex(f"{self.body}.vtx[0:40]", translate=(0, 0.1, 0))
        np.testing.assert_array_equal(self._delete_history(), self.own)

    def test_split_vertices_moved_apart_hold_what_they_held(self):
        self._split(localTranslateZ=0.3)
        self.assertEqual(self._rows_off(self._delete_history()).max(), 0)

    def test_two_vertices_in_one_place_each_hold_their_own(self):
        """A seam: which of the two a vertex was is told by the weights Maya hands it."""
        self._split()
        self.own = self._delete_history()  # the seam's vertices are the skin's own now
        apart = np.random.default_rng(5).random(self.own.shape)
        apart[:, :-1] /= apart[:, :-1].sum(axis=1, keepdims=True)
        mtk.SkinUtils.set_weights(self.skin, apart[:, :-1].ravel(), normalize=False)
        SkinRecord.write_blend(self.skin, apart[:, -1])
        self.own = self._held()
        cmds.polyDelFacet(f"{self.body}.f[0:4]")
        here, there = self._went()
        self.assertEqual(self._rows_off(self._delete_history()).max(), 0)
        now, then = self._went()
        self.assertLess(np.linalg.norm(now - here, axis=1).max(), 1e-5)
        self.assertLess(np.linalg.norm(then - there, axis=1).max(), 1e-5)

    def test_vertices_made_anew_blend_as_the_skin_does_there(self):
        """Maya blended them not at all: 0, on a skin that has no less than 0.2 anywhere."""
        cmds.polyExtrudeFacet(f"{self.body}.f[30:32]", localTranslateZ=0.2, ch=True)
        held = self._delete_history()
        new = self._rows_off(held) > 0
        self.assertEqual(new.sum(), len(held) - len(self.own))
        np.testing.assert_allclose(held[:, :-1].sum(axis=1), 1, atol=1e-6)
        self.assertGreater(held[new, -1].min(), 0.2 - 1e-9)
        self.assertLess(held[new, -1].max(), 0.8 + 1e-9)

    def _layers(self, name, gap):
        """Two waving sheets *gap* apart as one mesh, looking at each other as two lips do, and its skin: the
        upper one goes with the first joint alone, the lower one with the second."""
        sheets = [cmds.polyPlane(sx=12, sy=12 + more, w=10, h=10, ch=False)[0] for more in (0, 1)]
        cmds.rotate(180, 0, 0, sheets[0])
        cmds.move(0, gap, 0, sheets[0])
        mesh = cmds.polyUnite(sheets, ch=False, name=name)[0]
        fn = CoreUtils.get_mfn_mesh(mesh)
        points = np.array(fn.getPoints())
        points[:, 1] += 0.4 * np.sin(points[:, 0]) * np.cos(points[:, 2])
        fn.setPoints(om.MPointArray(points.tolist()))
        skin = cmds.skinCluster(self.joints[:2], mesh, tsb=True)[0]
        upper = np.arange(len(points)) < 13 * 13
        SkinRecord.write(skin, np.stack([upper, ~upper], axis=1), None)
        return mesh, skin

    def _layer_of(self, mesh):
        """Which vertices of a :meth:`_layers` mesh are the upper sheet's, by what they are joined to."""
        fn = CoreUtils.get_mfn_mesh(mesh)
        edges = [fn.getEdgeVertices(edge) for edge in range(fn.numEdges)]
        part = np.asarray(ptk.MathUtils.connected_components(fn.numVertices, np.array(edges)))
        self.assertEqual(len(np.unique(part)), 2)
        height = np.array(SkinRecord(SkinRecord.cluster_of(mesh)).rest)[:, 1]
        return part == max(np.unique(part), key=lambda each: height[part == each].mean())

    def test_a_reduced_lip_keeps_its_own_weights(self):
        """Maya gave most of what a reduction moved the weights of the other lip."""
        for act in (
            lambda mesh: cmds.polyReduce(mesh, version=0, percentage=50),
            lambda mesh: mtk.EditUtils.decimate([mesh], target=50.0, preserve_quads=False),
        ):
            mesh, skin = self._layers("dhLips", 0.1)
            act(mesh)
            NodeUtils.delete_history(mesh)
            upper, held = self._layer_of(mesh), SkinRecord(skin).weights
            np.testing.assert_allclose(held, np.stack([upper, ~upper], axis=1), atol=1e-6)

    def test_what_is_pulled_far_out_of_the_surface_keeps_what_maya_gives_it(self):
        """A face of one rod pulled near another rod stays with its own: the nearest place is the other's."""
        rods = [cmds.polyCube(sy=6, h=6, ch=False)[0] for _ in range(2)]
        cmds.move(2, 0, 0, rods[1])
        mesh = cmds.polyUnite(rods, ch=False, name="dhRods")[0]
        skin = cmds.skinCluster(self.joints[:2], mesh, tsb=True)[0]
        first = np.arange(2 * 28) < 28
        SkinRecord.write(skin, np.stack([first, ~first], axis=1), None)
        fn = CoreUtils.get_mfn_mesh(mesh)
        inner = [face for face in range(26) if fn.getPolygonNormal(face).x > 0.9]
        cmds.polyExtrudeFacet([f"{mesh}.f[{face}]" for face in inner[2:4]], localTranslateZ=0.8, divisions=2)
        NodeUtils.delete_history(mesh)
        held = SkinRecord(skin).weights
        self.assertEqual(held.sum(axis=0).round(6).tolist(), [28 + 12, 28])

    def test_a_vertex_made_anew_keeps_to_the_influence_limit(self):
        ends = np.eye(len(self.joints))[np.arange(len(self.own)) % len(self.joints)]
        SkinRecord.write(self.skin, ends, None)  # one influence a vertex, another one beside it
        cmds.setAttr(f"{self.skin}.maxInfluences", 1)
        cmds.setAttr(f"{self.skin}.maintainMaxInfluences", True)
        cmds.polyReduce(self.body, version=0, percentage=30)
        held = self._delete_history()[:, :-1]
        self.assertEqual((held > 0).sum(axis=1).max(), 1)
        np.testing.assert_allclose(held.sum(axis=1), 1, atol=1e-6)

    def test_a_skin_over_another_holds_too(self):
        cmds.select(clear=True)
        over = cmds.skinCluster([cmds.joint(), cmds.joint(p=(1, 0, 0))], self.body, tsb=True, multi=True)[0]
        above = SkinRecord(over).weights
        self._split()
        NodeUtils.delete_history(self.body)
        self.assertEqual(self._rows_off(self._held()).max(), 0)
        now = SkinRecord(over).weights
        self.assertEqual(np.abs(now[:, None] - above[None]).max(axis=2).min(axis=1).max(), 0)

    def test_one_undo_takes_it_back_and_a_redo_does_it_again(self):
        self._split()
        history = cmds.listHistory(self.body, pruneDagObjects=True)
        here = self._corners(self.body)
        after = self._delete_history()
        cmds.undo()
        self.assertEqual(cmds.listHistory(self.body, pruneDagObjects=True), history)
        np.testing.assert_array_equal(self._held(), self.own)
        np.testing.assert_allclose(self._corners(self.body), here, atol=1e-6)
        cmds.redo()
        self.assertEqual(cmds.listHistory(self.body, pruneDagObjects=True), [self.skin])
        np.testing.assert_array_equal(self._held(), after)

    def test_nothing_is_read_where_no_skin_was_modeled_over(self):
        plain = cmds.polyCube(name="dhShaped")[0]
        cmds.blendShape(cmds.duplicate(plain)[0], plain)
        cmds.polyChipOff(f"{plain}.f[0:1]", duplicate=False)
        with mock.patch.object(SkinRecord, "__init__", side_effect=AssertionError("read")):
            self.assertEqual(NodeUtils.delete_history([plain, self.body]), [plain, self.body])


class TestDeleteHistoryComesBack(MayaTkTestCase):
    """``NodeUtils.delete_history`` undone, on a deformed mesh of several materials: undone, Maya's own bake
    left a second mesh in the object's place, and the undo queue empty."""

    def _box(self, deformer="skin"):
        """A box of 54 faces in two materials, its faces and vertices in a set, and then deformed."""
        cmds.file(new=True, force=True)
        box = cmds.polyCube(name="box", sx=3, sy=3, sz=3, ch=False)[0]
        self._paint(box)
        cmds.sets(f"{box}.f[0:9]", f"{box}.vtx[0:9]", name="picked")
        cmds.sets(f"{box}.vtx[20:30]", name="corners")
        if deformer == "skin":
            cmds.select(clear=True)
            joints = [cmds.joint(name=f"bone{y}", position=(0, y, 0)) for y in (0, 1)]
            cmds.skinCluster(joints, box, toSelectedBones=True)
        else:
            target = cmds.duplicate(box)[0]
            cmds.move(0, 0.2, 0, f"{target}.vtx[0:5]", relative=True)
            cmds.blendShape(target, box, weight=(0, 0.5))
            cmds.delete(target)
        cmds.flushUndo()
        return box

    @staticmethod
    def _paint(box, bare=(), red="f[0:19]", green="f[20:53]"):
        for name, faces in (("red", red), ("green", green)):
            group = cmds.sets(name=name, renderable=True, noSurfaceShader=True, empty=True)
            cmds.sets(f"{box}.{faces}", edit=True, forceElement=group)
        for faces in bare:
            cmds.sets(f"{box}.{faces}", remove="green")

    @staticmethod
    def _read(box):
        """Every object as it is drawn and picked: each instance's points, faces, and what each wears."""
        cmds.dgdirty(allPlugs=True)  # what is asked for is worked out, not remembered
        found = {"shapes": len(cmds.listRelatives(box, shapes=True, noIntermediate=True, fullPath=True))}
        for path in cmds.ls(type="mesh", noIntermediate=True, allPaths=True, long=True):
            fn = mtk.CoreUtils.get_mfn_mesh(path)
            groups, faces = fn.getConnectedShaders(fn.dagPath().instanceNumber())
            names = [om.MFnDependencyNode(group).name() for group in groups] + [None]
            corners = [list(array) for array in fn.getVertices()]
            found[path] = [names[face] for face in faces], np.round(np.array(fn.getPoints()), 4).tolist(), corners
        for name in cmds.ls("picked", "corners"):
            found[name] = sorted(cmds.ls(cmds.sets(name, query=True) or [], flatten=True))
        return found

    @staticmethod
    def _cut(box):
        cmds.polyDelFacet(f"{box}.f[0:4]")

    def _comes_back(self, box, act):
        """Do *act*, undo it once and do it again: what it made, in between what was there."""
        before = self._read(box)
        cmds.flushUndo()
        act(box)
        made = self._read(box)
        self.assertEqual(made["shapes"], before["shapes"])
        cmds.undo()
        self.assertEqual(self._read(box), before)
        cmds.redo()
        self.assertEqual(self._read(box), made)
        return before, made

    def test_one_undo_gives_the_mesh_back(self):
        for deformer in ("skin", "blend shape"):
            for edit in ("none", "over", "in the same step"):
                with self.subTest(deformer=deformer, edit=edit):
                    box = self._box(deformer)
                    if edit == "over":
                        self._cut(box)

                    @mtk.CoreUtils.undoable
                    def act(box):
                        if edit == "in the same step":
                            self._cut(box)
                        self.assertEqual(NodeUtils.delete_history(box), [box])

                    before, made = self._comes_back(box, act)
                    if edit != "in the same step":
                        self.assertEqual(made, before)
                    kinds = [cmds.nodeType(node) for node in cmds.listHistory(box, pruneDagObjects=True)]
                    self.assertFalse([kind for kind in kinds if kind.startswith("poly")])

    def test_a_tool_that_bakes_comes_back_with_one_undo(self):
        for deformer in ("skin", "blend shape"):
            for tool in (
                lambda box: mtk.EditUtils.decimate([box], percentage=50),
                lambda _box: mtk.MeshDiagnostics.cleanup_meshes(repair=True, checks=["quads"], delete_history=True),
            ):
                with self.subTest(deformer=deformer):
                    box = self._box(deformer)
                    cmds.delete("picked")  # Maya's own triangulate, undone, leaves a set more faces than it had
                    cmds.select(box)
                    before, made = self._comes_back(box, tool)
                    path = "|box|boxShape"
                    self.assertNotEqual(len(made[path][0]), len(before[path][0]))
                    self.assertEqual(set(made[path][0]), {"red", "green"})

    def _histories(self):
        """Meshes made in many ways, a deformer in each: a function each that makes one and returns its transform."""

        def skin(mesh):
            cmds.select(clear=True)
            joints = cmds.ls("bone0", "bone1") or [cmds.joint(name=f"bone{y}", position=(0, y, 0)) for y in (0, 1)]
            cmds.skinCluster(joints, mesh, toSelectedBones=True)
            return mesh

        def cluster(mesh):
            cmds.cluster(mesh)
            return mesh

        def shaped(mesh, live=False):
            target = cmds.duplicate(mesh, name="target")[0]
            cmds.move(0, 0.3, 0, f"{target}.vtx[0:3]", relative=True)
            cmds.blendShape(target, mesh, weight=(0, 0.5))
            return mesh if live else cmds.delete(target) or mesh

        def cube(name="box", ch=True):
            mesh = cmds.polyCube(name=name, sx=3, sy=3, sz=3, ch=ch)[0]
            self._paint(mesh)
            return mesh

        def picked(mesh):
            cmds.sets(f"{mesh}.f[3:12]", f"{mesh}.vtx[3:12]", name="picked")
            cmds.sets(f"{mesh}.e[3:12]", name="corners")
            return mesh

        def cut(mesh, faces="f[2:6]"):
            cmds.polyDelFacet(f"{mesh}.{faces}")
            return mesh

        def modeled(mesh, act, *args, **kwargs):
            act(*args, **kwargs)
            return mesh

        def united():
            sheets = [cmds.polyPlane(sx=2, sy=2)[0] for _ in range(2)]
            cmds.move(3, 0, 0, sheets[1])
            for sheet in sheets:
                self._paint(sheet, red="f[0:1]", green="f[2:3]")
            return cmds.polyUnite(sheets, ch=True, name="box")[0]

        def wrapped(command):
            skin(picked(cube("body")))
            cloth = cube("cloth")
            cmds.select(cloth, "body")
            mel.eval(command)
            return cloth

        return {
            "made by a node": lambda: skin(cube()),
            "in sets": lambda: skin(picked(cube())),
            "faces deleted before": lambda: skin(cut(picked(cube()))),
            "faces deleted before, no node": lambda: skin(cut(cube(ch=False))),
            "a material no face is left of": lambda: skin(cut(cube(), "f[0:19]")),
            "modeled before and after": lambda: cut(skin(cut(picked(cube()))), "f[10:12]"),
            "united": lambda: cluster(united()),
            "united, then faces deleted": lambda: cluster(cut(united(), "f[1]")),
            "beveled": lambda: modeled(cube(), lambda: skin(cmds.polyBevel3("box.e[0:8]", offset=0.05) and "box")),
            "extruded, then deleted": lambda: skin(
                cut(modeled(cube(), cmds.polyExtrudeFacet, "box.f[0:3]", localTranslateZ=0.2), "f[30:33]")
            ),
            "collapsed": lambda: skin(modeled(cube(), cmds.polyCollapseFacet, "box.f[4]")),
            "two deformers, modeled between": lambda: cluster(picked(cut(shaped(cube())))),
            "a target that is still there": lambda: shaped(cube(), live=True),
            "given materials after the bind": lambda: cut(modeled(skin(cube()), self._paint, "box")),
            "a mark is locked": lambda: modeled(skin(cube()), cmds.lockNode, cmds.ls(type="groupParts")),
            "a set of sets": lambda: skin(modeled(picked(cube()), cmds.sets, "picked", "corners", name="both")),
            "wrapped": lambda: cut(wrapped("CreateWrap")),
            "wrapped by nearness": lambda: wrapped("ProximityWrap"),
        }

    def test_whatever_made_the_mesh_it_loses_nothing_and_comes_back(self):
        """Not of the mesh, nor of any other in the scene: its materials, sets, points and faces."""
        for name, make in self._histories().items():
            with self.subTest(history=name):
                cmds.file(new=True, force=True)
                mesh = make()
                before, made = self._comes_back(mesh, NodeUtils.delete_history)
                self.assertEqual(made, before)

    def test_what_each_shape_and_each_instance_wears_stays(self):
        box = self._box()
        twin = cmds.instance(box, name="twin")[0]
        self._paint(twin, bare=["f[50:53]"])  # makes red1 and green1; four faces wear nothing
        second = cmds.polyCube(name="second", sx=3, sy=3, sz=3, ch=False)[0]
        self._paint(second)
        cmds.parent(cmds.listRelatives(second, shapes=True, fullPath=True)[0], box, shape=True, relative=True)
        cmds.skinCluster("bone0", "bone1", cmds.listRelatives(box, shapes=True, noIntermediate=True)[1], tsb=True)
        before, made = self._comes_back(box, NodeUtils.delete_history)
        self.assertEqual(made, before)

    def test_a_bake_maya_refuses_changes_nothing(self):
        box = self._box()
        self._cut(box)
        before = self._read(box)
        with mock.patch.object(cmds, "bakePartialHistory", side_effect=RuntimeError("no")):
            self.assertEqual(NodeUtils.delete_history(box), [])
        self.assertEqual(self._read(box), before)

    def test_a_mesh_made_of_several_a_skin_moves_is_left_and_named(self):
        """Maya's bake of a combine keeps the parts no skin moves alone, and of a boolean nothing."""
        for name, make in (("polyUnite", cmds.polyUnite), ("polyCBoolOp", cmds.polyCBoolOp)):
            for skinned in (0, 1):
                with self.subTest(made_by=name, skinned=skinned):
                    box = self._box()
                    other = cmds.polyCube(name="other", width=0.4, depth=3, ch=False)[0]
                    self._paint(other, red="f[0:2]", green="f[3:5]")
                    both = make(*((box, other) if not skinned else (other, box)), ch=True, name="both")[0]
                    before = self._read(both)
                    with mock.patch.object(cmds, "warning") as warned:
                        self.assertEqual(NodeUtils.delete_history(both), [])
                    self.assertIn("skinCluster1", warned.call_args[0][0])
                    self.assertEqual(self._read(both), before)
                    self.assertTrue(cmds.ls(cmds.listHistory(both), type="skinCluster"))


class TestDeleteHistoryOfWhatIsUnder(SkinnedMeshes, MayaTkTestCase):
    """``NodeUtils.delete_history`` on what has deformed meshes under it: Maya's takes the history of those too, so
    a character lost its skin by its group."""

    def _kid(self, name):
        """A mesh with history over a blend shape and a skin, free to go under another."""
        cmds.select(clear=True)
        joints = [cmds.joint(name=f"{name}_joint{y}", position=(0, y, 0)) for y in (0, 3)]
        mesh = cmds.polyCylinder(name=name, radius=1, height=6, sx=8, sy=6, ch=False)[0]
        self._shape(mesh, "smile", {v: (0, 0, 1) for v in range(24, 32)}, f"{name}_shapes")
        cmds.skinCluster(joints, mesh, toSelectedBones=True, name=f"{name}_skin")
        for channel in ("translate", "rotate", "scale"):
            for axis in "XYZ":
                cmds.setAttr(f"{mesh}.{channel}{axis}", lock=False)
        cmds.polyTriangulate(mesh)
        self._pose(joints, 35)
        return mesh

    def test_a_mesh_under_it_keeps_what_deforms_it(self):
        for name, make in (
            ("group", lambda: cmds.group(empty=True, name="lead")),
            ("mesh", lambda: cmds.polyCube(name="lead")[0]),
            ("deformed mesh", lambda: self._kid("lead")),
        ):
            with self.subTest(under=name):
                cmds.file(new=True, force=True)
                lead, kid, plain = make(), self._kid("kid"), cmds.polySphere(name="plain", sx=6, sy=4)[0]
                cmds.parent(kid, plain, lead, relative=True)
                shown = [kid, plain] if name == "group" else [lead, kid, plain]
                plugs = [f"{node}.smile" for node in cmds.ls(type="blendShape")]
                through = self._through(shown, plugs)
                with mock.patch.object(cmds, "warning") as warned:
                    self.assertEqual(NodeUtils.delete_history(lead), [lead])
                self.assertFalse(warned.called)
                self.assertGoThrough(shown, through)
                for mesh in shown:
                    deformed = [] if mesh == plain or name == "mesh" and mesh == lead else ["skin", "shapes"]
                    left = cmds.listHistory(self.live_shape(mesh), pruneDagObjects=True) or []
                    self.assertEqual(left, [f"{mesh}_{each}" for each in deformed])

    def test_without_the_deformers_all_of_it_goes(self):
        lead = cmds.group(self._kid("kid"), name="lead")
        self.assertEqual(NodeUtils.delete_history(lead, preserve_deformers=False), [lead])
        self.assertFalse(cmds.listHistory(self.live_shape("kid"), pruneDagObjects=True))

    def test_a_tool_that_clears_a_mesh_leaves_the_rigged_one_under_it(self):
        def rigged(mesh):
            cmds.select(clear=True)
            cmds.skinCluster(cmds.joint(name=f"{mesh}_root"), mesh, toSelectedBones=True)

        def unshared():
            NodeUtils.uninstance("lead", delete_history=True)

        def bound():
            rigged("other")
            mtk.SkinUtils.add_to_skin("other", "lead", combine=False)

        for name, use in (
            ("transfer_normals", lambda: mtk.Components.transfer_normals(["other", "lead"])),
            ("transfer_uvs", lambda: mtk.UvUtils.transfer_uvs("other", "lead")),
            ("replace_with_instances", lambda: NodeUtils.replace_with_instances(["lead", "other"])),
            ("uninstance", unshared),
            ("add_to_skin", bound),
        ):
            with self.subTest(tool=name):
                cmds.file(new=True, force=True)
                for mesh in ("lead", "other"):
                    cmds.polySphere(name=mesh, sx=8, sy=6)
                if use is unshared:  # first: Maya crashes at the delete of an instance that has the rigged one too
                    rigged("lead")
                    cmds.instance("lead", name="again")
                cmds.parent(self._kid("kid"), "lead", relative=True)
                use()
                kid = cmds.ls("kid", long=True)[0]
                left = cmds.listHistory(self.live_shape(kid), pruneDagObjects=True) or []
                self.assertLessEqual({"kid_skin", "kid_shapes"}, set(left))


class TestDeleteHistoryKeepsShapes(MayaTkTestCase):
    """``NodeUtils.delete_history`` on a blend shape that was modeled over: Maya does the modeling again on each
    target and pairs the vertices by number, so after a reduction each went where another one is."""

    WEIGHTS = (0, 0.5, 1)

    @staticmethod
    def _target(mesh, name="smile", at=(3, -1, 3), way=(0, 1.5, 0.6), reach=3.0):
        """A copy of *mesh* with a smooth bulge that goes *way* round the place *at*."""
        target = cmds.duplicate(mesh, name=name)[0]
        fn = CoreUtils.get_mfn_mesh(target)
        points = np.array(fn.getPoints())[:, :3]
        much = np.clip(1 - np.linalg.norm(points - at, axis=1) / reach, 0, None)
        fn.setPoints(om.MPointArray((points + much[:, None] * way).tolist()))
        return target

    def _face(self, sx=24, sy=16, live=False, **kwargs):
        """A ball under a blendShape of one target, half on."""
        cmds.file(new=True, force=True)
        face = cmds.polySphere(name="face", radius=5, sx=sx, sy=sy, ch=False)[0]
        smile = self._target(face)
        cmds.blendShape(smile, face, name="shapes", weight=(0, 0.5), **kwargs)
        if not live:
            cmds.delete(smile)
        cmds.flushUndo()
        return face

    @classmethod
    def _went(cls, mesh, read, targets=("shapes.smile",)):
        """What *read* makes of *mesh* and the key it is filed by: each of *targets* in turn at each of
        :attr:`WEIGHTS`, the others off. Nothing of it is on the undo queue."""
        with CoreUtils.undo_disabled():
            had, found = {plug: cmds.getAttr(plug) for plug in targets}, {}
            for key in ((each, weight) for each in targets for weight in cls.WEIGHTS):
                for plug in targets:
                    cmds.setAttr(plug, key[1] if plug == key[0] else 0)
                found[key] = read(mesh, key)
            for plug, value in had.items():
                cmds.setAttr(plug, value)
        return found

    @staticmethod
    def _points(mesh, _key=None):
        return np.array(CoreUtils.get_mfn_mesh(mesh).getPoints(om.MSpace.kWorld))[:, :3]

    def _surfaces(self, mesh, targets=("shapes.smile",)):
        return self._went(mesh, lambda m, _key: mtk.Components.get_shape_check(m), targets)

    def assertGoesWith(self, mesh, whole, targets=("shapes.smile",), more=0.6):
        """At every weight *mesh* lies on what it was made of (*whole*, its :meth:`_surfaces`) as near as it does
        with every target off, and *more* percent of the size; no face is turned over that was not then."""
        reports = self._went(mesh, lambda m, key: mtk.Components.compare_shape(m, whole[key]), targets)
        for (target, weight), report in reports.items():
            with self.subTest(target=target, weight=weight):
                self.assertLess(report.stray, reports[target, 0].stray + more)
                self.assertLessEqual(set(report.turned), set(reports[target, 0].turned))

    @staticmethod
    def _held(at=0):
        return ShapeRecord("shapes", at)

    def test_it_goes_with_its_target_at_every_weight(self):
        for name, act in (
            ("reduced", lambda face: cmds.polyReduce(face, version=1, percentage=60)),
            ("reduced the older way", lambda face: cmds.polyReduce(face, version=0, percentage=50)),
            ("cut", lambda face: cmds.polyCut(face, cutPlaneCenter=(0, 0.13, 0), cutPlaneRotate=(80, 0, 0))),
            ("decimate", lambda face: mtk.EditUtils.decimate([face], target=40.0, preserve_quads=False)),
        ):
            with self.subTest(how=name):
                face = self._face()
                whole = self._surfaces(face)
                act(face)
                NodeUtils.delete_history(face)
                self.assertEqual(cmds.listHistory(face, pruneDagObjects=True), ["shapes"])
                self.assertGoesWith(face, whole)

    def test_what_maya_works_out_right_is_left_as_it_is(self):
        """A smoothed or an extruded vertex: the place it stands on says less than the modeling of the target."""
        for name, act in (
            ("smoothed", lambda face: cmds.polySmooth(face, divisions=1)),
            ("extruded", lambda face: cmds.polyExtrudeFacet(f"{face}.f[80:90]", localTranslateZ=0.15)),
            ("extruded far", lambda face: cmds.polyExtrudeFacet(f"{face}.f[80:90]", localTranslateZ=1.5)),
            ("beveled", lambda face: cmds.polyBevel3(f"{face}.e[150:160]", offset=0.05)),
        ):
            with self.subTest(how=name):
                baked = []
                for bake in (NodeUtils.delete_history, lambda f: cmds.bakePartialHistory(f, prePostDeformers=True)):
                    face = self._face(20, 14)
                    act(face)
                    bake(face)
                    baked.append(self._went(face, self._points))
                for key, points in baked[0].items():
                    np.testing.assert_allclose(points, baked[1][key], atol=1e-5)

    def _paint(self):
        """Weights of every kind on the vertices of ``face``; and a delta of its own for each, but where they are
        read from a mesh."""
        count, some = len(self._held().rest), np.random.default_rng(7)
        for plugs in () if self._held().links() else self._held().deltas:
            ShapeRecord.write_deltas(plugs, some.uniform(-0.2, 0.2, (count, 3)))
        targets = "shapes.inputTarget[0]"
        for plug in (
            "shapes.weightList[0].weights",
            f"{targets}.baseWeights",
            f"{targets}.inputTargetGroup[0].targetWeights",
        ):
            ShapeRecord.write_painted(plug, some.uniform(0.2, 0.8, count))

    def _rows(self):
        """A row a vertex: its deltas, and the weights painted on it."""
        held = self._held()
        count = len(held.rest)
        return held.rest, np.column_stack([*held.deltas.values(), *(each[:count] for each in held.painted.values())])

    def test_vertices_that_were_there_hold_what_they_held(self):
        for name, act in (
            ("deleted", lambda: cmds.polyDelFacet("face.f[60:130]")),
            ("split", lambda: cmds.polyChipOff("face.f[60:80]", duplicate=False, keepFacesTogether=True)),
            ("a few taken out", lambda: cmds.polyReduce("face", version=0, percentage=10)),
        ):
            with self.subTest(how=name):
                face = self._face(20, 14)
                self._paint()
                rest, rows = self._rows()
                act()
                NodeUtils.delete_history(face)
                now, held = self._rows()
                self.assertEqual(held.shape[1], 6)
                apart = np.abs(now[:, None] - rest[None]).max(axis=2)
                still = apart.min(axis=1) == 0
                self.assertGreater(still.sum(), 20)
                np.testing.assert_array_equal(held[still], rows[apart.argmin(axis=1)[still]])
                self.assertGreater(held[:, 3:].min(), 0.2 - 1e-6)  # those made anew: between what is round them
                self.assertLess(held[:, 3:].max(), 0.8 + 1e-6)

    def test_in_betweens_go_with_it_too(self):
        for kind in ("absolute", "relative"):
            with self.subTest(kind=kind), mock.patch.object(type(self), "WEIGHTS", (0, 0.25, 0.5, 0.75, 1)):
                face = self._face(live=True)
                between = self._target(face, "half_smile", way=(1.0, 0.3, 0))
                cmds.blendShape(
                    "shapes", edit=True, inBetween=True, inBetweenType=kind, target=(face, 0, between, 0.5)
                )
                cmds.delete("smile", between)
                whole = self._surfaces(face)
                cmds.polyReduce(face, version=1, percentage=60)
                NodeUtils.delete_history(face)
                self.assertGoesWith(face, whole)
                items = cmds.getAttr("shapes.inputTarget[0].inputTargetGroup[0].inputTargetItem", multiIndices=True)
                self.assertEqual(items, [5500, 6000])

    def test_each_target_of_each_node_goes_with_it(self):
        face = self._face()
        for name, at, way in (("frown", (-3, 1, 3), (0, -1.5, 0.6)), ("blink", (0, 4, 3), (0, -1, 0))):
            added = self._target(face, name, at, way)
            if name == "frown":
                cmds.blendShape("shapes", edit=True, target=(face, 1, added, 1.0))
            else:
                cmds.blendShape(added, face, name="more")
            cmds.delete(added)
        targets = ("shapes.smile", "shapes.frown", "more.blink")
        whole = self._surfaces(face, targets)
        cmds.polyReduce(face, version=1, percentage=60)
        NodeUtils.delete_history(face)
        self.assertGoesWith(face, whole, targets)

    def test_a_target_that_is_a_mesh_is_left_alone(self):
        """Maya did the modeling to it as well, and put a new shape in its place."""
        for name, act, linked in (
            ("same vertices", lambda: cmds.polyTriangulate("face"), True),
            ("other vertices", lambda: cmds.polyReduce("face", version=1, percentage=60), False),
        ):
            with self.subTest(how=name):
                face = self._face(live=True)
                whole = self._surfaces(face)
                target = cmds.ls("smile", dag=True, long=True), self._points("smile"), cmds.polyEvaluate("smile")
                act()
                with mock.patch.object(cmds, "warning") as warned:
                    NodeUtils.delete_history(face)
                self.assertGoesWith(face, whole)
                now = cmds.ls("smile", dag=True, long=True), self._points("smile"), cmds.polyEvaluate("smile")
                self.assertEqual(now[::2], target[::2])
                np.testing.assert_array_equal(now[1], target[1])
                self.assertEqual(bool(self._held().links()), linked)
                self.assertEqual(warned.called, not linked)
                if linked:
                    before = self._points(face)
                    cmds.move(0, 5, 0, "smile", "smile.vtx[200]", relative=True)
                    self.assertAlmostEqual(np.abs(self._points(face) - before).max(), 2.5, 4)
                else:
                    self.assertIn("smile", warned.call_args[0][0])

    def test_what_deforms_a_target_is_not_of_the_mesh(self):
        """It is in the history of the mesh too, with other vertices than the mesh has."""
        for name, deform in (
            ("a blend shape", lambda: cmds.blendShape(self._target("smile", "raised"), "smile", name="own")),
            ("a skin", lambda: cmds.skinCluster(cmds.joint(name="bone"), "smile", toSelectedBones=True, name="own")),
        ):
            with self.subTest(of=name):
                face = self._face(20, 14, live=True)
                cmds.select(clear=True)
                deform()
                whole, target = self._surfaces(face), self._points("smile")
                cmds.polyReduce(face, version=1, percentage=40)
                NodeUtils.delete_history(face)
                self.assertGoesWith(face, whole)
                np.testing.assert_array_equal(self._points("smile"), target)
                self.assertTrue(cmds.ls(cmds.listHistory("smile"), "own"))

    def test_its_keys_names_and_drivers_stay(self):
        face = self._face(20, 14)
        frown = self._target(face, "frown")
        cmds.blendShape("shapes", edit=True, target=(face, 1, frown, 1.0))
        cmds.delete(frown)
        for time, value in ((1, 0), (10, 1)):
            cmds.setKeyframe("shapes.smile", time=time, value=value)
        cmds.connectAttr(cmds.spaceLocator(name="handle")[0] + ".translateX", "shapes.frown")
        had = cmds.listConnections("shapes.weight", plugs=True, connections=True), cmds.aliasAttr("shapes", query=True)
        cmds.polyReduce(face, version=1, percentage=40)
        NodeUtils.delete_history(face)
        now = cmds.listConnections("shapes.weight", plugs=True, connections=True), cmds.aliasAttr("shapes", query=True)
        self.assertEqual(now, had)
        self.assertEqual(cmds.keyframe("shapes.smile", query=True, valueChange=True), [0, 1])

    def test_it_sets_no_key_with_auto_key_on(self):
        """Maya's bake keys a weight that was set since the frame last changed."""
        face = self._face(20, 14)
        for time in (1, 10):
            cmds.setKeyframe("shapes.smile", time=time, value=time / 10)
        cmds.currentTime(5)
        cmds.setAttr("shapes.smile", 0.7)
        self.addCleanup(cmds.autoKeyframe, state=cmds.autoKeyframe(query=True, state=True))
        for state in (True, False):
            cmds.polySmooth(face)
            cmds.autoKeyframe(state=state)
            NodeUtils.delete_history(face)
            self.assertEqual(cmds.keyframe("shapes.smile", query=True), [1, 10])
            self.assertAlmostEqual(cmds.getAttr("shapes.smile"), 0.7)
            self.assertEqual(cmds.autoKeyframe(query=True, state=True), state)

    def test_a_skin_beside_it_goes_with_it_too(self):
        """Over the blend shape or under it, the rig posed."""
        for order in ("skin over", "skin under"):
            with self.subTest(order=order), mock.patch.object(type(self), "WEIGHTS", (0, 1)):
                cmds.file(new=True, force=True)
                face = cmds.polySphere(name="face", radius=5, sx=24, sy=16, ch=False)[0]
                smile = self._target(face)
                cmds.select(clear=True)
                joints = [cmds.joint(name=f"bone{y}", position=(0, y, 0)) for y in (-4, 1)]
                steps = [
                    lambda: cmds.blendShape(smile, face, name="shapes", weight=(0, 0.5)),
                    lambda: cmds.skinCluster(joints, face, toSelectedBones=True, name="skin"),
                ]
                for step in steps if order == "skin over" else steps[::-1]:
                    step()
                cmds.delete(smile)
                held = [node for node in cmds.listHistory(face, pruneDagObjects=True) if node in ("shapes", "skin")]
                self.assertEqual(held, ["skin", "shapes"] if order == "skin over" else ["shapes", "skin"])
                cmds.setAttr(f"{joints[1]}.rotateZ", 35)
                posed = self._surfaces(face)
                cmds.setAttr(f"{joints[1]}.rotateZ", 0)
                whole = self._surfaces(face)
                cmds.polyReduce(face, version=1, percentage=60)
                NodeUtils.delete_history(face)
                self.assertGoesWith(face, whole)
                cmds.setAttr(f"{joints[1]}.rotateZ", 35)
                self.assertGoesWith(face, posed)

    def test_modeling_that_leaves_the_vertices_alone_changes_nothing(self):
        """Not in a node that is turned down, or painted, either: Maya made that part of the target, each time."""
        for name, act in (
            ("its uvs", lambda: cmds.polyEditUV("face.map[0:20]", uValue=0.1)),
            ("its normals", lambda: cmds.polySoftEdge("face", angle=0)),
        ):
            for live, envelope in ((True, 1), (False, 1), (False, 0.3), (False, 0)):
                with self.subTest(what=name, live=live, envelope=envelope):
                    face = self._face(20, 14, live=live)
                    self._paint()
                    (rest, rows), went = self._rows(), self._went(face, self._points)
                    cmds.setAttr("shapes.envelope", envelope)
                    act()
                    self.assertEqual(NodeUtils.delete_history(face), [face])
                    self.assertEqual(cmds.getAttr("shapes.envelope"), np.float32(envelope))
                    cmds.setAttr("shapes.envelope", 1)
                    now, held = self._rows()
                    np.testing.assert_array_equal(now, rest)
                    np.testing.assert_array_equal(held, rows)
                    self.assertEqual(bool(self._held().links()), live)
                    for key, points in self._went(face, self._points).items():
                        np.testing.assert_array_equal(points, went[key])

    def test_a_bake_that_maya_refuses_changes_nothing(self):
        face = self._face(20, 14, live=True)
        self._paint()
        cmds.setAttr("shapes.envelope", 0.5)
        cmds.polyTriangulate(face)
        had = self._rows()[1], self._points(face), self._held().links()
        with mock.patch.object(cmds, "bakePartialHistory", side_effect=RuntimeError("refused")):
            self.assertEqual(NodeUtils.delete_history(face), [])
        now = self._rows()[1], self._points(face), self._held().links()
        np.testing.assert_array_equal(now[0], had[0])
        np.testing.assert_array_equal(now[1], had[1])
        self.assertEqual(now[2], had[2])

    def test_a_target_in_another_space_goes_with_it(self):
        """In the frames of the surface, which are others where the faces are; and in a transform's space."""
        for space in ("surface", "transform"):
            for name, act in (
                ("triangulated", lambda: cmds.polyTriangulate("face")),
                ("reduced", lambda: cmds.polyReduce("face", version=1, percentage=60)),
            ):
                with self.subTest(space=space, how=name), mock.patch.object(type(self), "WEIGHTS", (0, 1)):
                    face = self._face(20, 14, tangentSpace=space == "surface")
                    if space == "transform":
                        group = "shapes.inputTarget[0].inputTargetGroup[0]"
                        cmds.setAttr(f"{group}.postDeformersMode", 2)
                        cmds.spaceLocator(name="space")
                        cmds.connectAttr("space.worldMatrix[0]", f"{group}.targetMatrix")
                        cmds.setAttr("space.rotateZ", 70)
                    whole = self._surfaces(face)
                    act()
                    NodeUtils.delete_history(face)
                    self.assertGoesWith(face, whole)
                    cmds.dgdirty(allPlugs=True)  # as a file that is opened: nothing is remembered
                    self.assertGoesWith(face, whole)

    def test_an_instance_shows_the_same(self):
        face = self._face()
        whole = self._surfaces(face)
        twin = cmds.instance(face, name="twin")[0]
        cmds.move(20, 0, 0, twin)
        cmds.polyReduce(face, version=1, percentage=60)
        NodeUtils.delete_history(twin)
        self.assertGoesWith(face, whole)
        for points, beside in zip(*(self._went(mesh, self._points).values() for mesh in (face, twin))):
            np.testing.assert_allclose(points + (20, 0, 0), beside, atol=1e-5)

    def test_one_undo_takes_it_back_and_a_redo_does_it_again(self):
        def read(mesh):
            held, shown = self._held(), [self._points(each) for each in (mesh, *cmds.ls("smile"))]
            arrays = [*shown, *self._went(mesh, self._points).values(), *held.deltas.values(), *held.painted.values()]
            return arrays, sorted(held.links())

        for space in (False, True):
            for live in (False, True):
                with self.subTest(live=live, in_frames=space):
                    face = self._face(20, 14, live=live, tangentSpace=space)
                    if not space:
                        self._paint()
                    cmds.polyReduce(face, version=1, percentage=50)
                    read(face)
                    cmds.flushUndo()
                    states = [read(face)]
                    NodeUtils.delete_history(face)
                    states.append(read(face))
                    for again, state in ((cmds.undo, 0), (cmds.redo, 1), (cmds.undo, 0)):
                        again()
                        (arrays, links), (had, linked) = read(face), states[state]
                        self.assertEqual(links, linked)
                        for now, then in zip(arrays, had):
                            np.testing.assert_array_equal(now, then)
                    self.assertEqual(len(cmds.ls(type="mesh", noIntermediate=True)), 2 if live else 1)


class TestDeleteHistoryKeepsMaterials(MayaTkTestCase):
    """What Maya's own Delete History takes off a boolean's faces, where a mesh in it had no history and several
    materials: ``NodeUtils.delete_history`` puts it back."""

    def _cut(self):
        """A box of 54 faces in two materials, a third box cut out of it."""
        cmds.file(new=True, force=True)
        box = cmds.polyCube(name="box", sx=3, sy=3, sz=3, ch=False)[0]
        cutter = cmds.polyCube(name="cutter", width=0.5, height=0.5, depth=3, ch=False)[0]
        for name, faces in (("red", "box.f[0:19]"), ("green", "box.f[20:53]"), ("blue", cutter)):
            cmds.sets(name=name, renderable=True, noSurfaceShader=True, empty=True)
            cmds.sets(faces, edit=True, forceElement=name)
        cut = cmds.polyCBoolOp(box, cutter, op=2, ch=True, name="cut")[0]
        cmds.flushUndo()
        return cut

    @staticmethod
    def _worn():
        found = {}
        for path in cmds.ls("cut*", type="mesh", noIntermediate=True, allPaths=True, long=True):
            fn = mtk.CoreUtils.get_mfn_mesh(path)
            groups, faces = fn.getConnectedShaders(fn.dagPath().instanceNumber())
            names = [om.MFnDependencyNode(group).name() for group in groups] + [None]
            found[path] = [names[face] for face in faces]
        return found

    def test_a_booleans_faces_keep_theirs(self):
        for asked in ("the mesh", "its group", "its shape", "an instance"):
            with self.subTest(asked=asked):
                cut = self._cut()
                if asked == "an instance":
                    cmds.sets(cmds.instance(cut, name="cut_twin")[0], edit=True, forceElement="blue")
                node = {
                    "its group": lambda: cmds.group(cut, name="held"),
                    "its shape": lambda: cmds.listRelatives(cut, shapes=True, noIntermediate=True)[0],
                }.get(asked, lambda: cut)()
                worn = self._worn()
                self.assertEqual(set(worn[min(worn, key=len)]), {"red", "green", "blue"})
                cmds.flushUndo()

                self.assertEqual(NodeUtils.delete_history(node), [node])

                self.assertEqual(self._worn(), worn)
                cmds.undo()
                self.assertEqual(self._worn(), worn)
                self.assertTrue(cmds.ls(cmds.listHistory(cut), type="polyCBoolOp"))
                cmds.redo()
                self.assertEqual(self._worn(), worn)


class TestIncomingConnections(MayaTkTestCase):
    """``NodeUtils.incoming_connections`` -- the batched (dest, src) pair read
    behind the scene exporter's scans and ``AnimUtils.keyed_nodes``.
    Added: 2026-09-02
    """

    def test_pairs_mixed_inputs_and_dead_names(self):
        a = cmds.polyCube(name="inc_a")[0]
        b = cmds.polyCube(name="inc_b")[0]
        cmds.polyCube(name="inc_quiet")
        cmds.connectAttr(f"{a}.translateX", f"{b}.translateY")
        cmds.setKeyframe(a, attribute="translateZ", t=1, value=0)
        curve = cmds.listConnections(f"{a}.translateZ", type="animCurve")[0]

        pairs = mtk.NodeUtils.incoming_connections([b, f"{a}.translateZ", "inc_quiet"])
        self.assertEqual(
            {(d.split(".", 1)[1], s) for d, s in pairs},
            {("translateY", f"{a}.translateX"), ("translateZ", f"{curve}.output")},
        )
        # A name that no longer resolves is dropped, not raised on.
        self.assertEqual(
            mtk.NodeUtils.incoming_connections(["no_such_node", b]),
            mtk.NodeUtils.incoming_connections([b]),
        )
        self.assertEqual(mtk.NodeUtils.incoming_connections(["no_such_node"]), [])
        self.assertEqual(mtk.NodeUtils.incoming_connections([]), [])


class TestInstancingFromTheSelection(MayaTkTestCase):
    """The selection paths the Duplicate menu calls through ``self.tk``
    (blendertk's twins answer the same in Blender)."""

    def setUp(self):
        super().setUp()
        self.src = cmds.polyCube(name="sel_inst_src")[0]
        self.tgt = cmds.polyCube(name="sel_inst_tgt")[0]
        cmds.select(clear=True)

    def test_replace_with_instances_reads_the_selection_source_first(self):
        self.assertEqual(NodeUtils.replace_with_instances(None), [])
        cmds.select(self.src)
        with self.assertRaises(ValueError):
            NodeUtils.replace_with_instances(None)
        cmds.select([self.src, self.tgt])
        made = NodeUtils.replace_with_instances(None)
        self.assertEqual(len(made), 1)
        self.assertTrue(NodeUtils.get_instances(self.src))
        with self.assertRaises(ValueError):
            NodeUtils.replace_with_instances([self.src])

    def test_select_instances(self):
        lonely = cmds.polyCube(name="sel_inst_lonely")[0]
        inst = cmds.instance(self.src, name="sel_inst_copy")[0]
        cmds.select(clear=True)
        self.assertEqual(NodeUtils.select_instances([lonely]), [])
        cmds.select(self.src)
        selected = NodeUtils.select_instances()
        names = {n.split("|")[-1] for n in cmds.ls(selection=True, long=True)}
        self.assertTrue(selected)
        self.assertEqual(names, {self.src, inst})
        cmds.select(lonely)
        self.assertTrue(NodeUtils.select_instances(whole_scene=True))
        self.assertNotIn(lonely, cmds.ls(selection=True))

    def test_uninstance_takes_the_selection(self):
        inst = cmds.instance(self.src, name="sel_inst_un")[0]
        cmds.select(clear=True)  # instance selects what it made
        self.assertEqual(NodeUtils.uninstance(), [])
        cmds.select(inst)
        NodeUtils.uninstance()
        self.assertFalse(NodeUtils.get_instances(self.src))


class TestSelectionSummary(MayaTkTestCase):
    """``NodeUtils.selection_summary``: what tentacle's HUD lists (blendertk's
    twin answers the same keys in Blender)."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="hud_cube")[0]
        cmds.select(clear=True)

    def tearDown(self):
        cmds.selectMode(object=True)
        super().tearDown()

    def test_nothing_selected_is_none(self):
        self.assertIsNone(NodeUtils.selection_summary())

    def test_an_object(self):
        cmds.select(self.cube)
        summary = NodeUtils.selection_summary()
        self.assertEqual(summary["mode"], "object")
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["objects"], [("hud_cube", "transform")])
        self.assertEqual((summary["faces"], summary["tris"]), (6, 12))
        self.assertEqual(summary["uvs"], cmds.polyEvaluate(self.cube, uvcoord=True))
        self.assertFalse(summary["normals_locked"])
        self.assertEqual(summary["instances"], 1)

    def test_instances_locks_and_the_limit(self):
        cmds.instance(self.cube, name="hud_cube_inst")
        cmds.polyNormalPerVertex(f"{self.cube}.vtx[*]", freezeNormal=True)
        cmds.select(self.cube)
        summary = NodeUtils.selection_summary()
        self.assertEqual(summary["instances"], 2)
        self.assertTrue(summary["normals_locked"])
        cmds.select(self.cube, cmds.spaceLocator()[0])
        self.assertEqual(NodeUtils.selection_summary(limit=1)["objects"], [])

    @unittest.skipIf(cmds.about(batch=True), "selectMode queries read False in batch")
    def test_component_mode_counts(self):
        cmds.selectMode(component=True)
        cmds.selectType(facet=True)
        cmds.select(f"{self.cube}.f[0:1]")
        summary = NodeUtils.selection_summary()
        self.assertEqual(
            (summary["mode"], summary["component"], summary["selected"], summary["total"]),
            ("component", "Faces", 2, 6),
        )


class TestDeleteHistoryInScope(MayaTkTestCase):
    """``NodeUtils.delete_history_in_scope``: what the shared Edit panel's Delete
    History calls (its slot-level regressions run in tentacle's test_edit.py)."""

    def test_selected_scope_limits_deletion_to_the_selection(self):
        a = cmds.polyCube(name="histA")[0]
        cmds.polyCube(name="histB")
        cmds.select(a)
        done = NodeUtils.delete_history_in_scope("selected", preserve_deformers=False)
        self.assertTrue(done)
        self.assertEqual(len(cmds.ls(type="polyCube")), 1)

    def test_an_empty_scope_returns_nothing(self):
        cmds.polyCube(name="histC")
        cmds.select(clear=True)
        self.assertEqual(NodeUtils.delete_history_in_scope("selected"), [])
        self.assertEqual(len(cmds.ls(type="polyCube")), 1)

    def test_delete_unused_spares_rig_nodes_and_connected_groups(self):
        cmds.polyCube(name="histKeep")
        start = cmds.joint(name="histStart", position=(0, 0, 0))
        end = cmds.joint(name="histEnd", position=(0, 5, 0))
        handle = cmds.ikHandle(sj=start, ee=end)[0]
        source = cmds.group(empty=True, name="histMatrixSource")
        mult = cmds.createNode("multMatrix", name="histConsumer")
        cmds.connectAttr(f"{source}.worldMatrix[0]", f"{mult}.matrixIn[0]")
        cmds.connectAttr(f"{mult}.matrixSum", "histKeep.offsetParentMatrix")
        junk = cmds.group(empty=True, name="histJunk")
        NodeUtils.delete_history_in_scope("all", delete_unused=True)
        self.assertTrue(all(cmds.objExists(n) for n in (handle, end, source)))
        self.assertFalse(cmds.objExists(junk))

    def test_optimize_restores_the_env_flag(self):
        mel.eval('putenv "MAYA_TESTING_CLEANUP" "preexisting";')
        try:
            NodeUtils.delete_history_in_scope("selected", optimize_scene=True)
            self.assertEqual(mel.eval('getenv "MAYA_TESTING_CLEANUP"'), "preexisting")
        finally:
            mel.eval('putenv "MAYA_TESTING_CLEANUP" "";')

    def test_never_combines_dag_with_exact_type(self):
        """``ls -dag -exactType`` is NOT exact: under -dag the type test inherits,
        matching joints, ikHandles and constraints, which the empty-group sweep
        once deleted scene-wide. AST guard over the sweep and its helpers."""
        import ast
        import inspect
        import textwrap

        offenders = []
        for fn in (
            NodeUtils.delete_history_in_scope,
            NodeUtils._is_disposable_group,
            NodeUtils._history_scope,
        ):
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            for call in ast.walk(tree):
                if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "ls":
                    flags = {kw.arg for kw in call.keywords}
                    if "exactType" in flags and flags & {"dag", "dagObjects"}:
                        offenders.append(fn.__name__)
        self.assertEqual(offenders, [])


class TestLockNodes(MayaTkTestCase):
    """``NodeUtils.lock_nodes``: the shared Edit panel's Lock / Unlock."""

    def test_locks_and_unlocks_the_selection(self):
        cube = cmds.polyCube(name="lockCube")[0]
        cmds.select(cube)
        self.assertEqual(NodeUtils.lock_nodes(None, lock=True), [cube])
        self.assertTrue(cmds.lockNode(cube, q=True, lock=True)[0])
        cmds.select(cube)
        NodeUtils.lock_nodes(None, lock=False)
        self.assertFalse(cmds.lockNode(cube, q=True, lock=True)[0])

    def test_nothing_selected_takes_every_node(self):
        cube = cmds.polyCube(name="lockAll")[0]
        cmds.select(clear=True)
        try:
            self.assertIn(cube, NodeUtils.lock_nodes(None, lock=True))
            self.assertTrue(cmds.lockNode(cube, q=True, lock=True)[0])
        finally:
            NodeUtils.lock_nodes(None, lock=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
