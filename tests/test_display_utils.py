# !/usr/bin/python
# coding=utf-8
"""
Test Suite for mayatk.display_utils module

Tests for DisplayUtils class functionality including:
- Visibility operations
- Template mode
- Isolation sets
- Visible geometry queries
"""

import unittest
import maya.cmds as cmds
import mayatk as mtk

from base_test import MayaTkTestCase, skipIfBatch


class TestDisplayUtils(MayaTkTestCase):
    """Tests for DisplayUtils class."""

    def setUp(self):
        """Set up test scene."""
        super().setUp()
        self.cube = cmds.polyCube(name="test_display_cube")[0]
        self.sphere = cmds.polySphere(name="test_display_sphere")[0]

    def tearDown(self):
        """Clean up."""
        for obj in ["test_display_cube", "test_display_sphere"]:
            if cmds.objExists(obj):
                cmds.delete(obj)
        super().tearDown()

    def test_set_visibility_show(self):
        """Test making objects visible."""
        cmds.hide(self.cube)
        mtk.set_visibility(self.cube, visibility=True)
        self.assertTrue(cmds.getAttr(f"{self.cube}.visibility"))

    def test_set_visibility_hide(self):
        """Test hiding objects."""
        mtk.set_visibility(self.cube, visibility=False)
        self.assertFalse(cmds.getAttr(f"{self.cube}.visibility"))

    def test_is_templated(self):
        """Test checking if object is templated."""
        result = mtk.is_templated(self.cube)
        self.assertFalse(result)

        cmds.setAttr(f"{self.cube}.template", True)
        result = mtk.is_templated(self.cube)
        self.assertTrue(result)

    def test_get_visible_geometry(self):
        """Test getting visible geometry in scene."""
        result = mtk.get_visible_geometry()
        self.assertIsInstance(result, list)
        # get_visible_geometry returns full DAG paths (unambiguous under
        # duplicate leaf names); compare by leaf name.
        self.assertIn(self.cube, [r.split("|")[-1] for r in result])

    def test_get_visible_geometry_shapes_mode(self):
        """Regression: shapes=True compared nodeType (concrete: 'mesh') to
        the abstract type 'geometry', so it ALWAYS returned []."""
        result = mtk.get_visible_geometry(shapes=True)
        # Returns full DAG paths; compare by leaf name.
        leaves = [r.split("|")[-1] for r in result]
        self.assertIn("test_display_cubeShape", leaves)
        self.assertIn("test_display_sphereShape", leaves)
        # Intermediate (Orig) shapes must not appear.
        for s in result:
            self.assertFalse(
                cmds.getAttr(f"{s}.intermediateObject"),
                f"intermediate shape leaked into result: {s}",
            )


class TestIsVisibleMatchesTheRenderer(MayaTkTestCase):
    """``is_visible`` answers "will the renderer see this?".

    A display layer, a drawing override and level-of-detail visibility hide a
    node from Arnold as surely as ``.visibility`` does -- measured on mtoa:
    each is "not exported to Arnold world", and a lightmap bake of such a mesh
    wrote no map and stopped the whole bake. Read through every ancestor, like
    the flag, and a layer's Template is a template like the attribute.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.ls(cmds.polyCube(name="visProbe")[0], long=True)[0]
        self.shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]

    def test_a_hidden_display_layer_hides_its_members(self):
        layer = cmds.createDisplayLayer(self.cube, name="visHidden", noRecurse=True)
        self.assertTrue(mtk.DisplayUtils.is_visible(self.shape))
        cmds.setAttr(f"{layer}.visibility", False)
        self.assertFalse(mtk.DisplayUtils.is_visible(self.shape))

    def test_a_drawing_override_hides_what_is_under_it(self):
        group = cmds.ls(cmds.group(self.cube, name="visOverride"), long=True)[0]
        shape = cmds.listRelatives(
            cmds.listRelatives(group, children=True, fullPath=True)[0],
            shapes=True,
            fullPath=True,
        )[0]
        cmds.setAttr(f"{group}.overrideEnabled", True)
        cmds.setAttr(f"{group}.overrideVisibility", False)
        self.assertFalse(mtk.DisplayUtils.is_visible(shape))

    def test_level_of_detail_visibility_hides_the_node(self):
        cmds.setAttr(f"{self.cube}.lodVisibility", False)
        self.assertFalse(mtk.DisplayUtils.is_visible(self.shape))

    def _lod_group_showing_its_last_level(self):
        """A lodGroup on the persp camera, thresholds set so the camera shows
        LOD1 (measured 2026-11-10: the group drives each child's
        ``.lodVisibility`` from the camera)."""
        lod1 = cmds.polyCube(name="visLod_LOD1")[0]
        lod0 = cmds.rename(self.cube, "visLod_LOD0")
        group = cmds.createNode("lodGroup", name="visLod")
        cmds.parent([lod0, lod1], group)
        cam = cmds.listRelatives("persp", shapes=True)[0]
        cmds.connectAttr(f"{cam}.worldMatrix[0]", f"{group}.cameraMatrix")
        cmds.connectAttr(f"{cam}.focalLength", f"{group}.focalLength")
        cmds.setAttr(f"{group}.useScreenHeightPercentage", True)
        cmds.setAttr(f"{group}.percentageThreshold[0]", 99.0)  # LOD0 only above 99%
        cmds.dgdirty(allPlugs=True)
        shapes = [
            cmds.listRelatives(f"|visLod|{name}", shapes=True, fullPath=True)[0]
            for name in ("visLod_LOD0", "visLod_LOD1")
        ]
        return group, shapes

    def test_a_lod_groups_level_switch_is_display_state_when_asked(self):
        """A LOD group hides all but the level its camera shows: display state,
        not authoring. An export asks for every level (the Scene Exporter's
        visible scope shipped only the camera's level)."""
        _group, (lod0, lod1) = self._lod_group_showing_its_last_level()
        self.assertFalse(mtk.DisplayUtils.is_visible(lod0), "the camera shows LOD1")
        self.assertTrue(mtk.DisplayUtils.is_visible(lod1))
        self.assertTrue(mtk.DisplayUtils.is_visible(lod0, consider_lod_visible=True))

    def test_a_hand_set_lod_visibility_still_hides_when_asked(self):
        """Only a LOD group's switch is display state: ``.lodVisibility`` turned
        off by hand (nothing drives it) still hides the node."""
        cmds.setAttr(f"{self.cube}.lodVisibility", False)
        self.assertFalse(mtk.DisplayUtils.is_visible(self.shape, consider_lod_visible=True))

    def test_what_names_no_dag_object_is_refused(self):
        """Never a guess: a material or a deleted node raises. Added: 2026-12-22"""
        for name in ("gone_geo", "lambert1"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                mtk.DisplayUtils.is_visible(name)

    def test_visible_geometry_keeps_every_level_when_asked(self):
        _group, _shapes = self._lod_group_showing_its_last_level()
        names = lambda result: sorted(n.rsplit("|", 1)[-1] for n in result)  # noqa: E731
        kept = mtk.DisplayUtils.get_visible_geometry(inherit_parent_visibility=True)
        self.assertNotIn("visLod_LOD0", names(kept))
        kept = mtk.DisplayUtils.get_visible_geometry(
            inherit_parent_visibility=True, consider_lod_visible=True
        )
        self.assertIn("visLod_LOD0", names(kept))
        self.assertIn("visLod_LOD1", names(kept))

    def test_a_template_display_layer_templates_its_members(self):
        layer = cmds.createDisplayLayer(self.cube, name="visTemplate", noRecurse=True)
        cmds.setAttr(f"{layer}.displayType", 1)
        self.assertFalse(mtk.DisplayUtils.is_visible(self.shape))
        self.assertTrue(
            mtk.DisplayUtils.is_visible(self.shape, consider_templated_visible=True)
        )
        # The attribute the Template macro drives is not what the layer sets.
        self.assertFalse(mtk.DisplayUtils.is_templated(self.cube))


class TestSetSmoothPreview(MayaTkTestCase):
    """Smooth-preview attrs live on the mesh SHAPE.

    A transform accepts getAttr/setAttr on them (the plug resolves down) but
    reports ``attributeQuery(exists=True)`` as False — the trap that left both
    of tentacle's subdivision spinboxes silently inert.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="smooth_cube")[0]
        self.shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]

    def test_attribute_query_is_false_on_the_transform(self):
        """Pins the platform behavior the guard bug relied on."""
        self.assertFalse(
            cmds.attributeQuery("smoothLevel", node=self.cube, exists=True)
        )
        self.assertTrue(
            cmds.attributeQuery("smoothLevel", node=self.shape, exists=True)
        )

    def test_sets_the_requested_attrs_only(self):
        before = cmds.getAttr(f"{self.shape}.smoothTessLevel")

        touched = mtk.DisplayUtils.set_smooth_preview(self.cube, display=2, level=3)

        self.assertEqual(touched, [self.shape])
        self.assertEqual(cmds.getAttr(f"{self.shape}.displaySmoothMesh"), 2)
        self.assertEqual(cmds.getAttr(f"{self.shape}.smoothLevel"), 3)
        # untouched: adaptive was not requested
        self.assertEqual(cmds.getAttr(f"{self.shape}.smoothTessLevel"), before)
        self.assertTrue(cmds.getAttr(f"{self.shape}.useGlobalSmoothDrawType"))

    def test_adaptive_level_enables_the_adaptive_draw_type(self):
        """``smoothTessLevel`` is inert on any other draw type, and a mesh
        follows the GLOBAL draw type until that flag is cleared."""
        mtk.DisplayUtils.set_smooth_preview(self.cube, adaptive_level=4)

        self.assertEqual(cmds.getAttr(f"{self.shape}.smoothTessLevel"), 4)
        self.assertEqual(
            cmds.getAttr(f"{self.shape}.smoothDrawType"),
            mtk.DisplayUtils.SMOOTH_DRAW_ADAPTIVE,
        )
        self.assertFalse(cmds.getAttr(f"{self.shape}.useGlobalSmoothDrawType"))

    def test_resolves_groups_and_skips_non_meshes(self):
        curve = cmds.curve(name="smooth_curve", degree=1, point=[(0, 0, 0), (1, 0, 0)])
        grp = cmds.group(self.cube, curve, name="smooth_grp")

        touched = mtk.DisplayUtils.set_smooth_preview(grp, level=2)

        self.assertEqual([t.split("|")[-1] for t in touched], ["smooth_cubeShape"])
        self.assertEqual(cmds.getAttr(f"{touched[0]}.smoothLevel"), 2)

    def test_a_locked_plug_does_not_abort_the_selection(self):
        """One referenced/locked mesh must not cost the rest of the selection
        its write — the same contract m_cycle_display_state holds."""
        other = cmds.polyCube(name="smooth_other")[0]
        other_shape = cmds.listRelatives(other, shapes=True, fullPath=True)[0]
        cmds.setAttr(f"{self.shape}.smoothLevel", lock=True)
        before = cmds.getAttr(f"{self.shape}.smoothLevel")

        mtk.DisplayUtils.set_smooth_preview([self.cube, other], display=2, level=4)

        self.assertEqual(cmds.getAttr(f"{self.shape}.smoothLevel"), before)
        self.assertEqual(cmds.getAttr(f"{other_shape}.smoothLevel"), 4)
        # the unlocked plugs on the locked mesh are still written
        self.assertEqual(cmds.getAttr(f"{self.shape}.displaySmoothMesh"), 2)

    def test_nothing_to_do_returns_empty(self):
        curve = cmds.curve(
            name="smooth_only_curve", degree=1, point=[(0, 0, 0), (1, 0, 0)]
        )
        self.assertEqual(mtk.DisplayUtils.set_smooth_preview(curve, level=2), [])
        self.assertEqual(mtk.DisplayUtils.set_smooth_preview([], level=2), [])


class TestExplodedView(MayaTkTestCase):
    """Regression: ExplodedView must operate on cmds-style string node names.

    Bug fixed 2026-05-07: ``arrange_objects``, ``un_explode``, and
    ``un_explode_all`` called ``node.name()`` / ``obj.original_position`` /
    ``obj_attr.node()`` — PyMEL idioms — against plain strings.
    """

    def setUp(self):
        super().setUp()
        from mayatk.display_utils.exploded_view import ExplodedView

        self.ExplodedView = ExplodedView
        # Reset the class-level cache so tests don't leak state.
        ExplodedView.exploded_objects = {}

        self.parent = cmds.group(empty=True, name="ev_parent")
        self.cubes = []
        for i in range(3):
            c = cmds.polyCube(name=f"ev_cube_{i}")[0]
            cmds.parent(c, self.parent)
            cmds.xform(c, translation=[i * 2.0, 0, 0], worldSpace=True)
            self.cubes.append(c)

    def test_arrange_objects_accepts_string_nodes(self):
        """arrange_objects builds its cache key from string names without crashing."""
        ev = self.ExplodedView()
        # Children come back from get_unique_children as strings.
        children = [
            c
            for c in cmds.listRelatives(self.parent, children=True, fullPath=False)
            or []
        ]
        # Should not raise AttributeError on .name()
        ev.arrange_objects(children)

        # Cache key must be a tuple of node-name strings.
        keys = list(self.ExplodedView.exploded_objects.keys())
        self.assertTrue(keys, "arrange_objects should populate the cache")
        self.assertTrue(
            all(isinstance(k, str) for k in keys[0]),
            f"Cache key should hold strings, got {keys[0]!r}",
        )

    def test_explode_un_explode_round_trip(self):
        """explode followed by un_explode_all must restore world positions."""
        ev = self.ExplodedView(objects=[self.parent])
        original_positions = {
            c: cmds.xform(c, query=True, translation=True, worldSpace=True)
            for c in self.cubes
        }

        ev.explode()
        # Every cube should now carry the original_position attr.
        for c in self.cubes:
            self.assertTrue(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"explode() should set original_position on {c}",
            )

        ev.un_explode_all()

        for c in self.cubes:
            restored = cmds.xform(c, query=True, translation=True, worldSpace=True)
            for axis, expected in enumerate(original_positions[c]):
                self.assertAlmostEqual(
                    restored[axis],
                    expected,
                    places=3,
                    msg=f"{c} axis {axis}: restored {restored[axis]} != original {expected}",
                )
            self.assertFalse(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"un_explode_all should remove original_position from {c}",
            )

    def test_explode_actually_moves_objects(self):
        """explode() must change world positions, not just stamp attrs.

        Without this, an inverse round-trip can pass trivially (move nothing,
        restore nothing).
        """
        ev = self.ExplodedView(objects=[self.parent])
        before = {
            c: cmds.xform(c, query=True, translation=True, worldSpace=True)
            for c in self.cubes
        }

        ev.explode()

        moved = [
            c
            for c in self.cubes
            if cmds.xform(c, query=True, translation=True, worldSpace=True) != before[c]
        ]
        self.assertTrue(
            moved,
            "explode() should change world positions of at least one child",
        )

    def test_re_explode_uses_cached_positions(self):
        """A second explode of the same node-set replays cached positions.

        Locks in the documented cache-restore behavior in
        ``arrange_objects``: same nodes → same final pose, no re-simulation.
        """
        ev = self.ExplodedView(objects=[self.parent])
        ev.explode()
        first_positions = {
            c: cmds.xform(c, query=True, translation=True, worldSpace=True)
            for c in self.cubes
        }

        ev.un_explode_all()
        ev.explode()

        for c in self.cubes:
            replayed = cmds.xform(c, query=True, translation=True, worldSpace=True)
            for axis, expected in enumerate(first_positions[c]):
                self.assertAlmostEqual(
                    replayed[axis],
                    expected,
                    places=3,
                    msg=(
                        f"re-explode of {c} axis {axis} should hit cache "
                        f"({replayed[axis]} != {expected})"
                    ),
                )

    def test_un_explode_only_affects_targeted_hierarchy(self):
        """un_explode(objects=[group_a]) leaves group_b's exploded cubes alone."""
        parent_b = cmds.group(empty=True, name="ev_parent_b")
        cubes_b = []
        for i in range(3):
            c = cmds.polyCube(name=f"ev_cube_b_{i}")[0]
            cmds.parent(c, parent_b)
            cmds.xform(c, translation=[i * 2.0, 5.0, 0], worldSpace=True)
            cubes_b.append(c)

        ev = self.ExplodedView()
        ev.explode(objects=[self.parent, parent_b])

        ev.un_explode(objects=[self.parent])

        for c in self.cubes:
            self.assertFalse(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"{c} (group_a) should be un-exploded",
            )
        for c in cubes_b:
            self.assertTrue(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"{c} (group_b) should still be exploded",
            )

    def test_un_explode_skips_unexploded_objects(self):
        """un_explode filters to nodes carrying original_position only.

        Pre-explode one cube manually, then un_explode the parent: the bare
        cubes are ignored, the marked cube is restored to the stamped value.
        """
        from mayatk.node_utils.attributes._attributes import Attributes

        target_cube = self.cubes[0]
        original = cmds.xform(
            target_cube, query=True, translation=True, worldSpace=True
        )
        # Stamp original_position and push the cube somewhere obviously wrong.
        Attributes.set_attributes(target_cube, create=True, original_position=original)
        cmds.xform(target_cube, translation=[99.0, 99.0, 99.0], worldSpace=True)

        ev = self.ExplodedView()
        ev.un_explode(objects=[self.parent])

        restored = cmds.xform(
            target_cube, query=True, translation=True, worldSpace=True
        )
        for axis, expected in enumerate(original):
            self.assertAlmostEqual(
                restored[axis],
                expected,
                places=3,
                msg=f"marked cube axis {axis}: {restored[axis]} != {expected}",
            )
        # Untouched cubes should still lack the attr.
        for c in self.cubes[1:]:
            self.assertFalse(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"{c} should not have been touched by un_explode",
            )

    def test_toggle_explode_unexploded_to_exploded(self):
        """toggle on a fully-unexploded group runs explode()."""
        ev = self.ExplodedView(objects=[self.parent])
        ev.toggle_explode()

        for c in self.cubes:
            self.assertTrue(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"toggle should have exploded {c}",
            )

    def test_toggle_explode_exploded_to_unexploded(self):
        """toggle on a fully-exploded group runs un_explode()."""
        ev = self.ExplodedView(objects=[self.parent])
        ev.explode()
        self.assertTrue(
            all(
                cmds.attributeQuery("original_position", node=c, exists=True)
                for c in self.cubes
            ),
            "precondition: all cubes exploded",
        )

        ev.toggle_explode()

        for c in self.cubes:
            self.assertFalse(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"toggle should have un-exploded {c}",
            )

    def test_empty_selection_is_noop(self):
        """No selection and no objects arg → warns, returns without raising."""
        cmds.select(clear=True)
        ev = self.ExplodedView()
        # Should not raise; cmds.warning is non-fatal.
        ev.explode()
        ev.un_explode()
        # No cube should have been touched.
        for c in self.cubes:
            self.assertFalse(
                cmds.attributeQuery("original_position", node=c, exists=True),
                f"empty-selection explode should not have touched {c}",
            )

    def test_namespaced_nodes_round_trip(self):
        """Round-trip works on nodes inside a namespace."""
        cmds.namespace(addNamespace="ev_ns")
        ns_parent = cmds.group(empty=True, name="ev_ns:ns_parent")
        ns_cubes = []
        for i in range(3):
            c = cmds.polyCube(name=f"ev_ns:ns_cube_{i}")[0]
            cmds.parent(c, ns_parent)
            cmds.xform(c, translation=[i * 2.0, 0, 0], worldSpace=True)
            ns_cubes.append(c)

        original_positions = {
            c: cmds.xform(c, query=True, translation=True, worldSpace=True)
            for c in ns_cubes
        }

        ev = self.ExplodedView(objects=[ns_parent])
        ev.explode()
        ev.un_explode_all()

        for c in ns_cubes:
            restored = cmds.xform(c, query=True, translation=True, worldSpace=True)
            for axis, expected in enumerate(original_positions[c]):
                self.assertAlmostEqual(
                    restored[axis],
                    expected,
                    places=3,
                    msg=f"{c} axis {axis}: {restored[axis]} != {expected}",
                )


class TestColorIdSets(MayaTkTestCase):
    """Set Per Color — the ``ID_<HEX>`` objectSet grouping (blendertk's ID-collection twin).

    Membership discovery keys on the ``mtk_color_id`` stamp, never the ``ID_`` name, so a
    user's own set called ``ID_*`` is never adopted or deleted."""

    RED = (0.8, 0.1, 0.1)
    BLUE = (0.1, 0.2, 0.9)

    def setUp(self):
        super().setUp()
        from mayatk.display_utils.color_id import ColorId

        self.ColorId = ColorId
        self.a = cmds.polyCube(name="cid_a")[0]
        self.b = cmds.polyCube(name="cid_b")[0]

    def test_add_stamps_and_round_trips_the_exact_color(self):
        node = self.ColorId.add_to_color_set([self.a], self.RED)
        self.assertTrue(cmds.objExists(node))
        self.assertTrue(cmds.sets(self.a, isMember=node))
        got = self.ColorId.get_color_set_color(self.a)
        self.assertIsNotNone(got)
        self.assertLess(self.ColorId.get_color_difference(got, self.RED), 1e-6)
        self.assertIsNone(self.ColorId.get_color_set_color(self.b))

    def test_recolor_moves_between_sets_and_gcs_the_emptied_one(self):
        self.ColorId.add_to_color_set([self.a], self.RED)
        self.ColorId.add_to_color_set([self.a], self.BLUE)
        self.assertEqual(len(self.ColorId._stamped_sets()), 1)
        got = self.ColorId.get_color_set_color(self.a)
        self.assertLess(self.ColorId.get_color_difference(got, self.BLUE), 1e-6)

    def test_select_by_set_color(self):
        self.ColorId.add_to_color_set([self.a], self.RED)
        found = self.ColorId.get_objects_by_color(self.RED, check_set=True)
        self.assertEqual([n.split("|")[-1] for n in found], ["cid_a"])

    def test_apply_color_routes_set_per_color(self):
        self.ColorId.apply_color([self.b], self.RED, set_per_color=True)
        self.assertIsNotNone(self.ColorId.get_color_set_color(self.b))

    def test_user_named_id_set_is_never_adopted_or_deleted(self):
        user = cmds.sets(name="ID_CC1919", empty=True)
        cmds.sets(self.b, add=user)
        self.ColorId.add_to_color_set([self.a], self.RED)  # same color -> same ID_ name
        self.assertFalse(
            cmds.attributeQuery(self.ColorId._ID_SET_ATTR, node=user, exists=True)
        )
        self.ColorId.reset_colors([self.a, self.b])
        self.assertTrue(cmds.objExists(user))
        self.assertTrue(cmds.sets(self.b, isMember=user))

    def test_reset_clears_sets_without_touching_members(self):
        self.ColorId.add_to_color_set([self.a, self.b], self.RED)
        self.ColorId.reset_colors([self.a, self.b])
        self.assertEqual(self.ColorId._stamped_sets(), [])
        self.assertTrue(cmds.objExists(self.a) and cmds.objExists(self.b))
        self.assertIsNone(self.ColorId.get_color_set_color(self.a))

    def test_empty_batch_is_a_no_op(self):
        before = len(cmds.ls(sets=True) or [])
        self.assertIsNone(self.ColorId.add_to_color_set([], self.RED))
        self.assertEqual(len(cmds.ls(sets=True) or []), before)


class TestColorIdChannelScope(MayaTkTestCase):
    """Each channel resets on its own, and the API the shared Color ID panel calls
    (tentacle's ``slots/tools/color_id.py``, whose channel wiring is tested there).

    Regression: the panel's Reset called ``reset_colors(objects)`` with no flags, so all
    five ``reset_*`` defaults (True) fired — clearing a wireframe tint also reassigned
    lambert1, deleted the object's materials, its vertex-color sets and its ID set."""

    RED = (0.8, 0.1, 0.1)
    BLUE = (0.1, 0.2, 0.9)

    def setUp(self):
        super().setUp()
        from mayatk.display_utils.color_id import ColorId

        self.ColorId = ColorId
        self.cube = cmds.polyCube(name="cid_scope")[0]
        self.shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]

    def _apply_every_channel(self):
        self.ColorId.apply_color(
            [self.cube],
            self.RED,
            apply_to_wireframe=True,
            apply_to_outliner=True,
            apply_to_material=True,
            apply_to_vertex=True,
            set_per_color=True,
        )
        cmds.select(self.cube)

    def _reset(self, objects, **channels):
        """``reset_colors`` with every channel off but *channels*."""
        flags = dict.fromkeys(
            ("reset_wireframe", "reset_outliner", "reset_material", "reset_vertex", "reset_sets"),
            False,
        )
        flags.update(channels)
        self.ColorId.reset_colors(objects, **flags)

    def test_reset_leaves_unchecked_channels_alone(self):
        self._apply_every_channel()
        self._reset([self.cube], reset_wireframe=True)  # only the wireframe channel

        self.assertFalse(cmds.getAttr(f"{self.cube}.overrideEnabled"))
        # material kept (a reset would have swapped in lambert1's gray)
        mat_color = self.ColorId.get_material_color(self.cube)
        self.assertIsNotNone(mat_color)
        self.assertLess(self.ColorId.get_color_difference(mat_color, self.RED), 0.05)
        self.assertTrue(cmds.getAttr(f"{self.cube}.useOutlinerColor"))
        self.assertTrue(cmds.polyColorSet(self.shape, query=True, allColorSets=True))
        self.assertIsNotNone(self.ColorId.get_color_set_color(self.cube))

    def test_reset_clears_every_enabled_channel(self):
        self._apply_every_channel()
        self.ColorId.reset_colors([self.cube])  # every channel defaults on

        self.assertFalse(cmds.getAttr(f"{self.cube}.overrideEnabled"))
        self.assertFalse(cmds.getAttr(f"{self.cube}.useOutlinerColor"))
        self.assertFalse(cmds.polyColorSet(self.shape, query=True, allColorSets=True))
        self.assertIsNone(self.ColorId.get_color_set_color(self.cube))
        mat_color = self.ColorId.get_material_color(self.cube)
        self.assertGreater(self.ColorId.get_color_difference(mat_color, self.RED), 0.05)

    def test_material_channel_is_readable_from_the_transform(self):
        """Shading engines connect to the SHAPE — a transform-only lookup found nothing, so
        the Material channel's Select By Color matched no object at all."""
        self.ColorId.apply_color([self.cube], self.RED, apply_to_material=True)
        mat_color = self.ColorId.get_material_color(self.cube)
        self.assertIsNotNone(mat_color)
        self.assertLess(self.ColorId.get_color_difference(mat_color, self.RED), 1e-3)
        found = self.ColorId.get_objects_by_color(self.RED, check_material_color=True)
        self.assertEqual([n.split("|")[-1] for n in found], ["cid_scope"])

    def test_scene_objects_reach_the_transforms(self):
        """The panel's Ctrl+click Reset covers ``scene_objects()``. It used to sweep
        ``cmds.ls(geometry=True)`` — shapes — but Set Color writes the outliner and
        wireframe channels on the transform, so that sweep cleared nothing."""
        self.ColorId.apply_color(
            [self.cube], self.RED, apply_to_wireframe=True, apply_to_outliner=True
        )
        cmds.select(clear=True)  # scene-wide: no selection involved
        objects = self.ColorId.scene_objects()
        self.assertIn(cmds.ls(self.cube, long=True)[0], objects)
        self._reset(objects, reset_wireframe=True, reset_outliner=True)

        self.assertFalse(cmds.getAttr(f"{self.cube}.overrideEnabled"))
        self.assertFalse(cmds.getAttr(f"{self.cube}.useOutlinerColor"))

    def test_reset_vertex_colors_accepts_shapes(self):
        """Ctrl+click reset used to pass ``cmds.ls(geometry=True)`` — shapes, not transforms."""
        self.ColorId.apply_color([self.cube], self.RED, apply_to_vertex=True)
        self.assertTrue(cmds.polyColorSet(self.shape, query=True, allColorSets=True))
        self.ColorId.reset_vertex_colors([self.shape])
        self.assertFalse(cmds.polyColorSet(self.shape, query=True, allColorSets=True))

    def test_set_color_and_reset_are_one_undo_step_each(self):
        prior = cmds.undoInfo(query=True, state=True)
        # Standalone Maya starts with recording OFF: the undo below would pass vacuously.
        cmds.undoInfo(state=True, infinity=True)
        self.addCleanup(cmds.undoInfo, state=prior)
        cmds.setAttr(f"{self.cube}.translateZ", 9.0)

        self.ColorId.apply_color(
            [self.cube], self.RED, apply_to_wireframe=True, apply_to_outliner=True
        )
        cmds.undo()
        self.assertFalse(cmds.getAttr(f"{self.cube}.overrideEnabled"))
        self.assertFalse(cmds.getAttr(f"{self.cube}.useOutlinerColor"))
        self.assertEqual(
            cmds.getAttr(f"{self.cube}.translateZ"), 9.0, "undid the edit BEFORE it"
        )

        self.ColorId.apply_color(
            [self.cube], self.RED, apply_to_wireframe=True, apply_to_outliner=True
        )
        self._reset([self.cube], reset_wireframe=True, reset_outliner=True)
        cmds.undo()
        self.assertTrue(cmds.getAttr(f"{self.cube}.overrideEnabled"))
        self.assertTrue(cmds.getAttr(f"{self.cube}.useOutlinerColor"))

    def test_get_color_reads_the_enabled_channels_in_order(self):
        self.ColorId.apply_color([self.cube], self.RED, apply_to_wireframe=True)
        self.ColorId.apply_color([self.cube], self.BLUE, apply_to_outliner=True)

        both = self.ColorId.get_color(
            self.cube, check_wireframe_color=True, check_outliner_color=True
        )
        self.assertLess(self.ColorId.get_color_difference(both, self.BLUE), 1e-3)
        wire = self.ColorId.get_color(self.cube, check_wireframe_color=True)
        self.assertLess(self.ColorId.get_color_difference(wire, self.RED), 1e-3)
        self.assertIsNone(self.ColorId.get_color(self.cube))  # no channel: no read

        self.ColorId.apply_color([self.cube], self.RED, apply_to_vertex=True)
        vertex = self.ColorId.get_color(self.cube, check_vertex_color=True)
        self.assertIsNotNone(vertex)
        self.assertLess(self.ColorId.get_color_difference(vertex, self.RED), 0.05)

    def test_lead_object_is_the_last_selected(self):
        other = cmds.polyCube(name="cid_other")[0]
        cmds.select([other, self.cube])
        self.assertEqual(self.ColorId.lead_object(), cmds.ls(self.cube, long=True)[0])
        cmds.select(clear=True)
        self.assertIsNone(self.ColorId.lead_object())

    def test_select_by_color_replaces_the_selection(self):
        other = cmds.polyCube(name="cid_other")[0]
        self.ColorId.apply_color([self.cube], self.RED, apply_to_wireframe=True)
        cmds.select(other)

        found = self.ColorId.select_by_color(self.RED, check_wireframe_color=True)
        self.assertEqual(found, cmds.ls(self.cube, long=True))
        self.assertEqual(cmds.ls(selection=True, long=True), cmds.ls(self.cube, long=True))

        self.assertEqual(
            self.ColorId.select_by_color(self.BLUE, check_wireframe_color=True), []
        )
        self.assertEqual(cmds.ls(selection=True) or [], [])


class TestHiddenInOutliner(MayaTkTestCase):
    """DisplayUtils.set_hidden_in_outliner — the Outliner-row display flag."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="hio_cube")[0]
        self.shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]

    def _flag(self, node):
        return bool(cmds.getAttr(f"{node}.hiddenInOutliner"))

    def test_hides_transform_and_shape(self):
        changed = mtk.DisplayUtils.set_hidden_in_outliner(self.cube)
        self.assertTrue(self._flag(self.cube))
        self.assertTrue(self._flag(self.shape))
        self.assertEqual(len(changed), 2)

    def test_shapes_opt_out(self):
        mtk.DisplayUtils.set_hidden_in_outliner(self.cube, shapes=False)
        self.assertTrue(self._flag(self.cube))
        self.assertFalse(self._flag(self.shape))

    def test_idempotent_reports_no_change(self):
        """A second call must not write (nothing changed → no panel redraw)."""
        mtk.DisplayUtils.set_hidden_in_outliner(self.cube)
        self.assertEqual(mtk.DisplayUtils.set_hidden_in_outliner(self.cube), [])

    def test_restores_row(self):
        mtk.DisplayUtils.set_hidden_in_outliner(self.cube)
        changed = mtk.DisplayUtils.set_hidden_in_outliner(self.cube, state=False)
        self.assertEqual(len(changed), 2)
        self.assertFalse(self._flag(self.cube))
        self.assertFalse(self._flag(self.shape))

    def test_component_input_resolves_to_node(self):
        mtk.DisplayUtils.set_hidden_in_outliner(f"{self.cube}.f[0]")
        self.assertTrue(self._flag(self.cube))

    def test_non_dag_node_skipped(self):
        """A DG node has no hiddenInOutliner — skip it, don't raise."""
        network = cmds.createNode("network", name="hio_network")
        self.assertEqual(mtk.DisplayUtils.set_hidden_in_outliner(network), [])

    def test_missing_node_skipped(self):
        self.assertEqual(
            mtk.DisplayUtils.set_hidden_in_outliner("hio_does_not_exist"), []
        )

    def test_duplicate_short_name_flags_every_match(self):
        """A short name matching two nodes must not silently no-op.

        ``getAttr`` on an ambiguous plug hands back a *list* of values (whose
        truthiness reads as "already hidden") and ``setAttr`` raises — so the
        names are resolved to full paths before any plug is touched.
        """
        for parent in ("hio_grp1", "hio_grp2"):
            cmds.group(empty=True, name=parent)
            cmds.group(empty=True, name="hio_dupe", parent=parent)
        paths = cmds.ls("hio_dupe", long=True)
        self.assertEqual(len(paths), 2, "test needs a genuinely ambiguous name")

        changed = mtk.DisplayUtils.set_hidden_in_outliner("hio_dupe")

        self.assertCountEqual(changed, paths)
        for path in paths:
            self.assertTrue(self._flag(path))

    def test_wildcard_input(self):
        """Names go through ``cmds.ls``, so wildcards work as in set_visibility."""
        cmds.group(empty=True, name="hio_wild_a")
        cmds.group(empty=True, name="hio_wild_b")
        changed = mtk.DisplayUtils.set_hidden_in_outliner("hio_wild_*")
        self.assertEqual(len(changed), 2)
        self.assertTrue(self._flag("hio_wild_a"))
        self.assertTrue(self._flag("hio_wild_b"))

    def test_locked_plug_not_reported_as_changed(self):
        """A locked plug is skipped, not force-written — so it must not be claimed."""
        cmds.setAttr(f"{self.cube}.hiddenInOutliner", lock=True)
        changed = mtk.DisplayUtils.set_hidden_in_outliner(self.cube)
        self.assertEqual(changed, [self.shape])
        self.assertFalse(self._flag(self.cube))

    def test_hidden_node_stays_listable_and_selectable(self):
        """The flag is display-only — ls/select (and therefore export sets) still see it."""
        mtk.DisplayUtils.set_hidden_in_outliner(self.cube)
        self.assertIn(self.cube, cmds.ls(self.cube))
        cmds.select(self.cube, replace=True)
        self.assertIn(self.cube, cmds.ls(selection=True))

    def test_flat_alias(self):
        """Exposed flat off the wildcard root, like the rest of display_utils."""
        mtk.set_hidden_in_outliner(self.cube)
        self.assertTrue(self._flag(self.cube))


class TestXray(MayaTkTestCase):
    """The x-ray flag is per-SHAPE and its query refuses more than one at a
    time, so every entry point resolves the input down to surface shapes first.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="xr_cube")[0]
        self.shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]

    def test_group_resolves_to_the_shapes_below_it(self):
        grp = cmds.group(self.cube, name="xr_grp")
        # listRelatives(allDescendents, shapes) is empty for a group -- the
        # shapes are grandchildren; walk the child transform instead.
        child = cmds.listRelatives(grp, children=True, fullPath=True)[0]
        shape = cmds.listRelatives(child, shapes=True, fullPath=True)
        self.assertEqual(mtk.DisplayUtils.get_surface_shapes(grp), shape)

    def test_locator_parenting_geometry_resolves(self):
        """A locator is not a group — it owns a shape — so a descend-stops-at-a-
        shape walk misses the geometry hanging under a rig node."""
        loc = cmds.spaceLocator(name="xr_loc")[0]
        cube = cmds.parent(self.cube, loc)[0]
        shape = cmds.listRelatives(cube, shapes=True, fullPath=True)[0]
        self.assertEqual(mtk.DisplayUtils.get_surface_shapes(loc), [shape])

    def test_component_selection_resolves_to_its_shape(self):
        self.assertEqual(
            mtk.DisplayUtils.get_surface_shapes(f"{self.cube}.f[0:3]"), [self.shape]
        )

    def test_intermediate_shapes_are_excluded(self):
        cmds.cluster(self.cube)  # leaves an orig (intermediate) shape behind
        every = cmds.listRelatives(self.cube, shapes=True, fullPath=True)
        self.assertGreater(len(every), 1, "expected an intermediate shape")
        self.assertEqual(mtk.DisplayUtils.get_surface_shapes(self.cube), [self.shape])

    def test_non_surface_input_resolves_to_nothing(self):
        loc = cmds.spaceLocator(name="xr_bare_loc")[0]
        self.assertEqual(mtk.DisplayUtils.get_surface_shapes(loc), [])
        self.assertEqual(mtk.DisplayUtils.get_surface_shapes([]), [])
        self.assertFalse(mtk.DisplayUtils.is_xray(loc))
        self.assertIsNone(mtk.DisplayUtils.toggle_xray(loc))

    def test_set_and_read_round_trip(self):
        grp = cmds.group(self.cube, name="xr_set_grp")
        # listRelatives(allDescendents, shapes) is empty for a group -- the
        # shapes are grandchildren; walk the child transform instead.
        child = cmds.listRelatives(grp, children=True, fullPath=True)[0]
        shape = cmds.listRelatives(child, shapes=True, fullPath=True)
        self.assertEqual(mtk.DisplayUtils.set_xray(grp, True), shape)
        self.assertTrue(mtk.DisplayUtils.is_xray(grp))
        mtk.DisplayUtils.set_xray(grp, False)
        self.assertFalse(mtk.DisplayUtils.is_xray(grp))

    def test_is_xray_is_uniform_not_first_object(self):
        """Topology ops drop the flag silently, so a set arrives mixed."""
        other = cmds.polyCube(name="xr_other")[0]
        mtk.DisplayUtils.set_xray(self.cube, True)
        self.assertFalse(mtk.DisplayUtils.is_xray([self.cube, other]))

    def test_toggle_turns_a_mixed_set_fully_on(self):
        other = cmds.polyCube(name="xr_mixed_other")[0]
        mtk.DisplayUtils.set_xray(self.cube, True)

        state, count = mtk.DisplayUtils.toggle_xray([self.cube, other])

        self.assertTrue(state)
        self.assertEqual(count, 2)
        self.assertTrue(mtk.DisplayUtils.is_xray([self.cube, other]))

    def test_toggle_turns_a_uniform_set_off(self):
        mtk.DisplayUtils.set_xray(self.cube, True)
        state, count = mtk.DisplayUtils.toggle_xray(self.cube)
        self.assertFalse(state)
        self.assertFalse(mtk.DisplayUtils.is_xray(self.cube))

    def test_resync_is_a_noop_without_a_panel(self):
        mtk.DisplayUtils.resync_viewport_xray()  # batch has no model panel


class TestIsolationSet(MayaTkTestCase):
    """Isolate Select ("view selected") membership.

    Objects created while a viewport is isolated land outside the isolation
    set and render as if deleted. ``add_to_isolation_set`` is the fix; these
    cover both the batch-safe contract and, under the GUI pass, the real
    per-panel behavior.
    """

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="iso_cube")[0]

    # ------------------------------------------------------- batch-safe
    def test_no_isolated_panels_in_batch(self):
        """The resolver enumerates panels rather than probing one pane, so it
        answers cleanly with no UI at all instead of raising."""
        self.assertEqual(mtk.DisplayUtils.get_isolated_panels(), [])

    def test_add_is_a_silent_noop_with_nothing_isolated(self):
        self.assertEqual(mtk.DisplayUtils.add_to_isolation_set(self.cube), [])

    def test_add_tolerates_missing_and_nested_input(self):
        """A nested list used to be stringified whole by ``as_strings`` and
        silently match nothing; a deleted name must not raise."""
        mtk.DisplayUtils.add_to_isolation_set([[self.cube], ["does_not_exist"]])

    def test_add_never_raises(self):
        """Callers add from inside a broad ``try`` whose ``except`` reports the
        OPERATION as failed (separate_mirrored_mesh warns "polySeparate
        operation failed" and returns None) or from a ``try/finally`` with no
        ``except`` (AutoInstancer.run, DynamicPipe). A raise here would be
        misreported as the op failing and would swallow its result."""

        def _boom():
            raise RuntimeError("panel query blew up")

        original = mtk.DisplayUtils.get_isolated_panels
        mtk.DisplayUtils.get_isolated_panels = staticmethod(_boom)
        self.addCleanup(
            setattr, mtk.DisplayUtils, "get_isolated_panels", staticmethod(original)
        )
        self.assertEqual(mtk.DisplayUtils.add_to_isolation_set(self.cube), [])

    def test_decorator_returns_the_wrapped_result_unchanged(self):
        @mtk.DisplayUtils.add_to_isolation
        def make():
            return cmds.polySphere(name="iso_sphere")[0]

        self.assertTrue(cmds.objExists(make()))

    def test_decorator_survives_a_dict_return(self):
        """ImageToPlane returns {stem: plane}; the resolver must not be handed
        the keys (which are not node names)."""

        @mtk.DisplayUtils.add_to_isolation
        def make():
            return {"cube": self.cube}

        self.assertEqual(make(), {"cube": self.cube})

    def test_dag_roots_keeps_parents_and_drops_dg_and_descendants(self):
        """Preview's node diff mixes long DAG paths with short DG names and
        lists every descendant; only the shallowest DAG paths are isolatable."""
        from mayatk.core_utils.preview import MayaPreviewSession

        roots = MayaPreviewSession._dag_roots(
            {"|grp", "|grp|child", "|grp|child|leaf", "|other", "lambert1", "polyCube1"}
        )
        self.assertEqual(roots, ["|grp", "|other"])

    # ------------------------------------------------------ needs a viewport
    @skipIfBatch("isolateSelect needs a real model panel")
    def test_created_object_joins_the_isolation_set(self):
        """The reported bug: an object built while isolated stays invisible."""
        panel = mtk.UiUtils.get_model_panel()
        cmds.isolateSelect(panel, state=1)
        self.addCleanup(cmds.isolateSelect, panel, state=0)

        cmds.select(self.cube, replace=True)
        cmds.isolateSelect(panel, addSelected=1)

        new = cmds.polySphere(name="iso_new")[0]
        self.assertEqual(mtk.DisplayUtils.get_isolated_panels(), [panel])
        self.assertEqual(mtk.DisplayUtils.add_to_isolation_set(new), [panel])
        self.assertIn("iso_new", self._members(panel))

    @skipIfBatch("isolateSelect needs a real model panel")
    def test_isolating_an_empty_viewport_still_takes_new_objects(self):
        """`isolateSelect -state 1` alone does NOT create the isolation set --
        a viewport isolated on an empty selection answers ``viewObjects`` with
        "", and ``sets(add="")`` raises. The helper reported success while
        adding nothing; `-addDagObject` is what creates the set."""
        panel = mtk.UiUtils.get_model_panel()
        cmds.select(clear=True)
        cmds.isolateSelect(panel, state=1)
        self.addCleanup(cmds.isolateSelect, panel, state=0)
        self.assertEqual(
            cmds.modelEditor(panel, query=True, viewObjects=True) or "",
            "",
            "premise changed: an empty isolate now creates a set",
        )

        new = cmds.polySphere(name="iso_empty")[0]
        self.assertEqual(mtk.DisplayUtils.add_to_isolation_set(new), [panel])
        self.assertIn("iso_empty", self._members(panel))

    def test_nothing_is_isolated_in_batch(self):
        """None, not an empty list: "not isolated" shows everything."""
        if cmds.about(batch=True):
            self.assertIsNone(mtk.DisplayUtils.get_isolated_objects())

    @skipIfBatch("isolateSelect needs a real model panel")
    def test_what_a_viewport_isolates(self):
        """Full paths, a component as its object; None once isolation is off.
        Added: 2026-12-22 (the Materials panel's Visible scope ignored it)."""
        read = mtk.DisplayUtils.get_isolated_objects
        panel = mtk.UiUtils.get_model_panel()
        self.assertIsNone(read())
        cmds.select(clear=True)
        cmds.isolateSelect(panel, state=1)
        self.addCleanup(cmds.isolateSelect, panel, state=0)
        self.assertEqual(read(), [], "isolated on nothing")
        ball = cmds.polySphere(name="iso_ball")[0]
        cube = cmds.ls(self.cube, long=True)[0]
        cmds.isolateSelect(panel, addDagObject=cube)
        self.assertEqual(read(), [cube])
        self.assertEqual(read(panel), [cube])
        cmds.select(f"{ball}.f[0:3]")
        cmds.isolateSelect(panel, addSelected=1)
        self.assertEqual(
            {path.split("|")[1] for path in read()}, {cube.strip("|"), "iso_ball"}
        )
        cmds.isolateSelect(panel, state=0)
        self.assertIsNone(read())

    @skipIfBatch("isolateSelect needs a real model panel")
    def test_the_viewport_in_use_is_found_from_another_panel(self):
        """Focus in the Outliner, or a click in a Qt panel, leaves the last
        viewport used the one in use. Added: 2026-12-22"""
        on_screen = mtk.UiUtils.get_model_panel(with_focus=False)
        self.addCleanup(cmds.setFocus, on_screen)
        last = next(
            view for view in cmds.getPanel(type="modelPanel") if view != on_screen
        )
        cmds.setFocus(last)
        cmds.setFocus("outlinerPanel1")
        self.assertEqual(cmds.getPanel(withFocus=True), "outlinerPanel1", "premise")
        self.assertEqual(mtk.UiUtils.get_model_panel(), last)

    @staticmethod
    def _members(panel):
        """Leaf names in *panel*'s isolation set ([] when it owns none)."""
        iso_set = cmds.modelEditor(panel, query=True, viewObjects=True)
        if not iso_set:
            return []
        members = cmds.ls(cmds.sets(iso_set, query=True) or []) or []
        return [m.split("|")[-1] for m in members]

    @skipIfBatch("isolateSelect needs a real model panel")
    def test_every_isolated_panel_is_updated_not_just_the_first_pane(self):
        """Isolate is per-model-editor state; the old pane1-only probe went
        blind the moment the user isolated in any other viewport."""
        panels = cmds.getPanel(type="modelPanel") or []
        if len(panels) < 2:
            self.skipTest("needs at least two model panels")
        for panel in panels[:2]:
            cmds.isolateSelect(panel, state=1)
            self.addCleanup(cmds.isolateSelect, panel, state=0)

        new = cmds.polySphere(name="iso_multi")[0]
        updated = mtk.DisplayUtils.add_to_isolation_set(new)
        self.assertEqual(sorted(updated), sorted(panels[:2]))

    @skipIfBatch("isolateSelect needs a real model panel")
    def test_curve_to_tube_result_is_isolated(self):
        """Curve to Tube builds a brand-new tube from a curve -- the curve is
        the input Preview already isolated, the tube is what went missing."""
        panel = mtk.UiUtils.get_model_panel()
        cmds.isolateSelect(panel, state=1)
        self.addCleanup(cmds.isolateSelect, panel, state=0)

        curve = cmds.curve(d=1, p=[(0, 0, 0), (0, 5, 0)], name="iso_curve")
        tubes = mtk.CurveToTube.create(curve, output_type="polygon")

        members = self._members(panel)
        for tube in tubes:
            self.assertIn(tube.split("|")[-1], members, f"{tube} not isolated")


class TestDisplayToggles(MayaTkTestCase):
    """The Display menu's toggles (``tentacle/slots/display.py`` calls them
    through ``self.tk``; blendertk's twins answer the same in Blender)."""

    def setUp(self):
        super().setUp()
        self.a = cmds.polyCube(name="dt_a")[0]
        self.b = cmds.polyCube(name="dt_b")[0]
        self.c = cmds.polyCube(name="dt_c")[0]
        cmds.select(clear=True)

    def _xray(self, node):
        shape = cmds.listRelatives(node, shapes=True, fullPath=True)[0]
        return bool(cmds.displaySurface(shape, query=True, xRay=True)[0])

    def test_hide_and_show_act_on_the_selection(self):
        cmds.select(self.a)
        self.assertEqual(mtk.DisplayUtils.hide_objects(), ["dt_a"])
        self.assertFalse(cmds.getAttr(f"{self.a}.visibility"))
        cmds.select(self.a)  # Maya selects a hidden node (the Outliner)
        self.assertEqual(mtk.DisplayUtils.show_objects(), ["dt_a"])
        self.assertTrue(cmds.getAttr(f"{self.a}.visibility"))

    def test_nothing_selected_is_an_empty_list(self):
        for op in (
            mtk.DisplayUtils.hide_objects,
            mtk.DisplayUtils.show_objects,
            mtk.DisplayUtils.toggle_xray,
            mtk.DisplayUtils.toggle_wireframe,
            mtk.DisplayUtils.toggle_template,
            mtk.DisplayUtils.toggle_uv_border_edges,
        ):
            with self.subTest(op=op.__name__):
                self.assertEqual(op(), [])
        self.assertTrue(cmds.getAttr(f"{self.a}.visibility"))

    def test_toggle_xray_takes_the_selection(self):
        cmds.select([self.a, f"{self.b}.f[0]"])  # a component stands for its mesh
        self.assertEqual(mtk.DisplayUtils.toggle_xray(), (True, 2))
        self.assertTrue(self._xray(self.a) and self._xray(self.b))
        self.assertFalse(self._xray(self.c))

    def test_xray_others_and_clear(self):
        cmds.select(self.a)
        self.assertEqual(mtk.DisplayUtils.toggle_xray_others(), (True, 2))
        self.assertEqual(
            [self._xray(n) for n in (self.a, self.b, self.c)], [False, True, True]
        )
        cmds.select(clear=True)  # nothing selected: every shape is "other"
        self.assertEqual(mtk.DisplayUtils.toggle_xray_others(), (True, 3))
        mtk.DisplayUtils.clear_xray()
        self.assertFalse(any(self._xray(n) for n in (self.a, self.b, self.c)))

    def test_wireframe_toggles_together_and_set_shades_again(self):
        mtk.DisplayUtils.set_wireframe([self.b])
        cmds.select([self.a, self.b])  # the first, shaded, decides: all wireframe
        self.assertIs(mtk.DisplayUtils.toggle_wireframe(), True)
        for node in (self.a, self.b):
            self.assertEqual(cmds.getAttr(f"{node}.overrideShading"), 0)
        self.assertIs(mtk.DisplayUtils.toggle_wireframe(), False)
        self.assertEqual(cmds.getAttr(f"{self.a}.overrideShading"), 1)
        mtk.DisplayUtils.set_wireframe([self.c])
        self.assertEqual(mtk.DisplayUtils.set_wireframe([self.c], False), ["dt_c"])
        self.assertEqual(cmds.getAttr(f"{self.c}.overrideShading"), 1)

    def test_template_is_uniform(self):
        cmds.setAttr(f"{self.b}.template", True)
        cmds.select([self.a, self.b])  # mixed: template both
        state, nodes = mtk.DisplayUtils.toggle_template()
        self.assertTrue(state)
        self.assertEqual(sorted(nodes), ["dt_a", "dt_b"])
        self.assertTrue(mtk.DisplayUtils.is_templated(self.a))
        state, _nodes = mtk.DisplayUtils.toggle_template([self.a, self.b])
        self.assertFalse(state)
        self.assertFalse(mtk.DisplayUtils.is_templated(self.b))

    def test_uv_border_edges_toggle_uniformly(self):
        cmds.select([self.a, self.b])
        shown = mtk.DisplayUtils.toggle_uv_border_edges()
        self.assertTrue(shown)
        self.assertTrue(all(cmds.polyOptions(self.a, query=True, displayMapBorder=True)))
        self.assertFalse(mtk.DisplayUtils.toggle_uv_border_edges())
        locator = cmds.spaceLocator()[0]
        self.assertIsNone(mtk.DisplayUtils.toggle_uv_border_edges([locator]))

    def test_polygon_display_cycles(self):
        cmds.select(self.a)
        ids = [mtk.DisplayUtils.cycle_component_ids() for _ in range(5)]
        self.assertEqual(ids, ["vertex", "edge", "face", "uv", "off"])
        normals = [mtk.DisplayUtils.cycle_normals_display() for _ in range(4)]
        self.assertEqual(normals, ["face", "vertex", "tangent", "off"])
        first = mtk.DisplayUtils.toggle_soft_edge_display()
        self.assertIsInstance(first, bool)
        self.assertEqual(mtk.DisplayUtils.toggle_soft_edge_display(), not first)
        cmds.select(clear=True)
        self.assertIsNone(mtk.DisplayUtils.cycle_component_ids())
        self.assertIsNone(mtk.DisplayUtils.cycle_normals_display())
        self.assertIsNone(mtk.DisplayUtils.toggle_soft_edge_display())

    @skipIfBatch("needs a model panel and the UV Editor's")
    def test_viewport_toggles_flip_and_return(self):
        for op in (
            mtk.DisplayUtils.toggle_material_override,
            mtk.DisplayUtils.toggle_wireframe_inactive,
            mtk.DisplayUtils.toggle_uv_checker,
        ):
            with self.subTest(op=op.__name__):
                first = op()
                self.assertIsInstance(first, bool)
                self.assertEqual(op(), not first)
        first = mtk.DisplayUtils.toggle_uv_distortion()
        self.assertIn(first, ("on", "off"))
        self.assertNotEqual(mtk.DisplayUtils.toggle_uv_distortion(), first)

    def test_the_wireframe_color_editor_has_a_friendly_name(self):
        self.assertEqual(
            mtk.UiUtils.get_editor_types()["Wireframe Color"], "objectColorPalette"
        )


class TestSmoothLevel(MayaTkTestCase):
    """get_smooth_level / set_smooth_level: the subdivision panel's level controls."""

    def setUp(self):
        super().setUp()
        self.cube = cmds.polyCube(name="smooth_level_cube")[0]
        self.shape = cmds.listRelatives(self.cube, shapes=True, fullPath=True)[0]

    def test_get_reads_the_first_mesh(self):
        cmds.setAttr(f"{self.shape}.smoothLevel", 3)
        self.assertEqual(mtk.DisplayUtils.get_smooth_level(self.cube)["level"], 3)
        cmds.select(clear=True)
        self.assertIsNone(mtk.DisplayUtils.get_smooth_level())

    def test_set_turns_the_preview_on_and_reports_the_meshes(self):
        took = mtk.DisplayUtils.set_smooth_level(self.cube, level=4)
        self.assertEqual(len(took), 1)
        self.assertEqual(cmds.getAttr(f"{self.shape}.smoothLevel"), 4)
        self.assertEqual(cmds.getAttr(f"{self.shape}.displaySmoothMesh"), 2)
        self.assertEqual(cmds.optionVar(q="proxyDivisions"), 4)

    def test_a_locked_plug_raises_value_error(self):
        cmds.setAttr(f"{self.shape}.smoothLevel", lock=True)
        try:
            with self.assertRaises(ValueError):
                mtk.DisplayUtils.set_smooth_level(self.cube, level=5)
        finally:
            cmds.setAttr(f"{self.shape}.smoothLevel", lock=False)

    def test_no_mesh_returns_empty(self):
        curve = cmds.curve(degree=1, point=[(0, 0, 0), (1, 0, 0)])
        self.assertEqual(mtk.DisplayUtils.set_smooth_level(curve, level=2), [])
        cmds.select(clear=True)
        self.assertEqual(mtk.DisplayUtils.set_smooth_level(None, level=2), [])


class TestToggleLocalAxes(MayaTkTestCase):
    """``DisplayUtils.toggle_local_axes`` / ``joint_display_scale``: the Rigging
    panel's Local Rotation Axes button and its Maya display scale."""

    def test_joints_with_nothing_selected_toggle_every_joint(self):
        cmds.select(clear=True)
        a = cmds.joint(name="axes_a")
        cmds.select(clear=True)
        b = cmds.joint(name="axes_b", position=(0, 2, 0))
        cmds.select(clear=True)
        self.assertIs(mtk.DisplayUtils.toggle_local_axes(None, joints=True), True)
        self.assertTrue(cmds.getAttr(f"{a}.displayLocalAxis"))
        self.assertTrue(cmds.getAttr(f"{b}.displayLocalAxis"))
        self.assertIs(mtk.DisplayUtils.toggle_local_axes(None, joints=True), False)
        self.assertFalse(cmds.getAttr(f"{a}.displayLocalAxis"))

    def test_selected_joints_toggle_alone(self):
        cmds.select(clear=True)
        a = cmds.joint(name="only_a")
        cmds.select(clear=True)
        b = cmds.joint(name="only_b", position=(0, 2, 0))
        cmds.select(a)
        mtk.DisplayUtils.toggle_local_axes(None, joints=True)
        self.assertTrue(cmds.getAttr(f"{a}.displayLocalAxis"))
        self.assertFalse(cmds.getAttr(f"{b}.displayLocalAxis"))

    def test_objects_toggle_their_own_axes_and_nothing_is_none(self):
        cube = cmds.polyCube(name="axes_cube")[0]
        cmds.select(cube)
        self.assertIs(mtk.DisplayUtils.toggle_local_axes(None), True)
        self.assertTrue(cmds.getAttr(f"{cube}.displayLocalAxis"))
        cmds.select(clear=True)
        self.assertIsNone(mtk.DisplayUtils.toggle_local_axes(None))
        self.assertIsNone(mtk.DisplayUtils.toggle_local_axes(None, joints=True))

    @skipIfBatch("Joint display scales are a GUI session's display preference")
    def test_joint_display_scale_reads_and_sets(self):
        before = mtk.DisplayUtils.joint_display_scale("joint")
        self.addCleanup(mtk.DisplayUtils.joint_display_scale, "joint", before)
        self.assertAlmostEqual(mtk.DisplayUtils.joint_display_scale("joint", 1.5), 1.5)
        with self.assertRaises(ValueError):
            mtk.DisplayUtils.joint_display_scale("bone")


if __name__ == "__main__":
    unittest.main(verbosity=2)
