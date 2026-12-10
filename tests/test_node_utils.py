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
import maya.cmds as cmds
import maya.mel as mel
import mayatk as mtk
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils.attributes._attributes import Attributes
from base_test import MayaTkTestCase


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
