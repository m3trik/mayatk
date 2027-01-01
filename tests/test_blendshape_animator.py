# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk.anim_utils.blendshape_animator.

The rules both hosts share are pythontk's (its ``test_blendshape_animator``);
here they are held on a live blendShape, with what Maya alone has. Where a test
targets a known bug, its comment names it.
"""

import unittest
from unittest import mock

import maya.cmds as cmds

from base_test import MayaTkTestCase
from mayatk.anim_utils.blendshape_animator._blendshape_animator import (
    BlendshapeAnimator,
)
from mayatk.anim_utils.blendshape_animator.blendshape_host import MayaBlendshapeHost
from mayatk.anim_utils.blendshape_animator.recovery import Recovery
from pythontk import Weights


def _tagged():
    """Every tween mesh in the scene, whichever setup it belongs to."""
    return cmds.ls("*.isInbetweenTarget", objectsOnly=True, recursive=True, long=True) or []


def _weights(animator):
    """The weights of the setup's own tweens, lowest first."""
    return [tween.weight for tween, _count in animator.tween_topology()[1]]


def _init_maya_standalone():
    """Idempotent standalone bootstrap for classes run outside the suite driver."""
    try:
        from maya import standalone

        standalone.initialize(name="python")
    except (RuntimeError, TypeError):
        pass


class TestBlendshapeAnimatorBugs(MayaTkTestCase):
    """Behavioral tests for known bugs. Each test name references a bug number."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            from maya import standalone

            standalone.initialize(name="python")
        except (RuntimeError, TypeError):
            pass

    def _make_animator(self, n_keys=10):
        """Create a base+target sphere pair and a fully-set-up BlendshapeAnimator."""
        base = cmds.polySphere(name="base_mesh")[0]
        target = cmds.polySphere(name="target_mesh")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        ok = animator.create(
            base_mesh=base,
            target_mesh=target,
            start_frame=1,
            end_frame=n_keys,
            name="test",
            test_setup=False,
        )
        self.assertTrue(ok, "setup precondition failed")
        return animator

    # -------------------------------------------------------------------------
    # Bug 1: the registry double-counts (group children + scene scan)
    # -------------------------------------------------------------------------
    def test_bug1_each_tween_is_listed_once(self):
        animator = self._make_animator()
        animator.edit_weight_based(count=2)

        self.assertEqual(len(_weights(animator)), 2)

    # -------------------------------------------------------------------------
    # Bug 2: _validate_setup fails after _cleanup_target_mesh sets target=None
    # -------------------------------------------------------------------------
    def test_bug2_validate_setup_survives_target_cleanup(self):
        animator = self._make_animator()
        animator._cleanup_target_mesh()

        self.assertTrue(
            animator._validate_setup(),
            "_validate_setup should still pass after target mesh is cleaned up "
            "(blendshape + base mesh are sufficient)",
        )

    # -------------------------------------------------------------------------
    # Bug 3: edit_weight_based crashes mid-batch on duplicate weights
    # -------------------------------------------------------------------------
    def test_bug3_a_taken_weight_does_not_stop_the_batch(self):
        animator = self._make_animator()
        animator.edit_weight_based([0.5])
        animator.edit_weight_based([0.5, 0.7])
        self.assertEqual(_weights(animator), [0.5, 0.501, 0.7])

    # -------------------------------------------------------------------------
    # Bug 4: apply_tweens default validate_topology should be False (no silent
    # filtering). Original behavior was to fail loudly per-tween.
    # -------------------------------------------------------------------------
    def test_bug4_apply_tweens_default_does_not_silently_filter(self):
        import inspect

        sig = inspect.signature(BlendshapeAnimator.apply_tweens)
        default = sig.parameters["validate_topology"].default
        self.assertFalse(
            default,
            "apply_tweens default validate_topology should be False "
            "(do not silently mask topology mismatches)",
        )

    # -------------------------------------------------------------------------
    # Bug 6: Weights.generate_weights is inconsistent across include_endpoints
    # -------------------------------------------------------------------------
    def test_bug6_generate_weights_consistent_count(self):
        n = 3
        without = Weights.generate_weights(n, include_endpoints=False)
        with_ends = Weights.generate_weights(n, include_endpoints=True)
        self.assertEqual(
            len(without),
            n,
            f"generate_weights({n}, include_endpoints=False) should yield {n} weights, got {len(without)}",
        )
        self.assertEqual(
            len(with_ends),
            n,
            f"generate_weights({n}, include_endpoints=True) should yield {n} weights, got {len(with_ends)}",
        )

    # -------------------------------------------------------------------------
    # Bug 7: bare except clauses across the subpackage
    # -------------------------------------------------------------------------
    def test_bug7_no_bare_excepts_in_subpackage(self):
        import inspect
        from mayatk.anim_utils import blendshape_animator as pkg
        import pkgutil
        import importlib

        bare_locations = []
        for _, modname, _ in pkgutil.iter_modules(pkg.__path__):
            # Skip Designer-generated UI compilation output (depends on Qt at
            # module load and contains no logic the bug 7 rule applies to).
            if modname.endswith("_ui"):
                continue
            mod = importlib.import_module(f"{pkg.__name__}.{modname}")
            src = inspect.getsource(mod)
            for i, line in enumerate(src.splitlines(), 1):
                if line.strip() == "except:":
                    bare_locations.append(f"{modname}:{i}")
        self.assertEqual(
            bare_locations,
            [],
            f"Bare 'except:' clauses found: {bare_locations}",
        )


class TestAuditRegressionFixes(MayaTkTestCase):
    """Regression tests for the 2026-07 anim_utils audit fixes."""

    def _make_animator(self, n_keys=10):
        base = cmds.polySphere(name="audit_base_mesh")[0]
        target = cmds.polySphere(name="audit_target_mesh")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        ok = animator.create(
            base_mesh=base,
            target_mesh=target,
            start_frame=1,
            end_frame=n_keys,
            name="audit",
            test_setup=False,
        )
        self.assertTrue(ok, "setup precondition failed")
        return animator

    def test_finalize_for_export_preserves_weight_animation(self):
        """finalize_for_export's history cleanup deleted the weight
        animCurve (proven live: keys went 2 -> 0 while it reported
        'EXPORT READY')."""
        animator = self._make_animator()
        bs = animator.blendshape
        keys_before = cmds.keyframe(f"{bs}.weight[0]", query=True, keyframeCount=True)
        self.assertGreater(keys_before, 0, "setup should key weight[0]")

        self.assertTrue(animator.finalize_for_export())

        self.assertTrue(cmds.objExists(bs), "blendShape must survive")
        keys_after = cmds.keyframe(f"{bs}.weight[0]", query=True, keyframeCount=True)
        self.assertEqual(
            keys_after,
            keys_before,
            "history cleanup must not delete the weight animCurve",
        )

    def test_create_none_frames_uses_defaults(self):
        """basic_workflow passes start/end=None into create(); None used to
        flow into create_keyframes and crash."""
        base = cmds.polySphere(name="none_base_mesh")[0]
        target = cmds.polySphere(name="none_target_mesh")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        ok = animator.create(
            base_mesh=base,
            target_mesh=target,
            start_frame=None,
            end_frame=None,
            test_setup=False,
        )
        self.assertTrue(ok)
        times = cmds.keyframe(
            f"{animator.blendshape}.weight[0]", query=True, timeChange=True
        )
        self.assertEqual(times, [1.0, 100.0])  # blendertk's and the panel's

    def test_failed_create_clears_setup_state(self):
        """A failed create must not leave a half-bound animator (the UI
        gates edit/export groups on this state)."""
        animator = BlendshapeAnimator()
        # Invalid meshes -> validate fails before state is bound.
        ok = animator.create(
            base_mesh="does_not_exist_a", target_mesh="does_not_exist_b"
        )
        self.assertFalse(ok)
        self.assertIsNone(animator.base_mesh)
        self.assertIsNone(animator.blendshape)


class TestBlendshapeAnimatorImprovements(MayaTkTestCase):
    """TDD tests for the 2026-07 improvement pass.

    Covers: setup-scoped tween queries (multi-setup scenes), tag-based
    ``from_existing`` target detection, ``find_nearby_weight`` tolerance,
    frame-0 recovery, weight range guards, frame-based group/prefix
    overrides, and the shared delete helpers.
    """

    def _make_setup(self, prefix, start=1, end=10):
        """Create an independent base+target sphere pair and animator."""
        base = cmds.polySphere(name=f"{prefix}_base")[0]
        target = cmds.polySphere(name=f"{prefix}_target")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        ok = animator.create(
            base_mesh=base,
            target_mesh=target,
            start_frame=start,
            end_frame=end,
            name=prefix,
            test_setup=False,
        )
        self.assertTrue(ok, f"setup precondition failed for {prefix}")
        return animator

    # -- Setup-scoped queries -------------------------------------------------

    def test_taken_weights_are_scoped_per_setup(self):
        """Two setups in one scene must not see each other's weights as taken."""
        a = self._make_setup("sa")
        b = self._make_setup("sb")
        a.edit_weight_based([0.5])

        created = b.edit_weight_based([0.5])
        self.assertEqual(len(created), 1)
        self.assertEqual(
            created[0].weight,
            0.5,
            "setup B's weight 0.5 must not be offset by setup A's tween",
        )

    def test_a_setup_lists_its_own_tweens_alone(self):
        a = self._make_setup("sc")
        b = self._make_setup("sd")
        a.edit_weight_based([0.3])
        b.edit_weight_based([0.7])

        self.assertEqual(len(_tagged()), 2)
        self.assertEqual(_weights(a), [0.3])
        self.assertEqual(_weights(b), [0.7])

    def test_finalize_for_export_spares_other_setups(self):
        """finalize_for_export must only delete its OWN setup's tweens."""
        a = self._make_setup("se")
        b = self._make_setup("sf")
        a.edit_weight_based([0.4])
        b_tweens = b.edit_weight_based([0.6])
        b_mesh = b_tweens[0].mesh

        self.assertTrue(a.finalize_for_export())
        self.assertTrue(
            cmds.objExists(b_mesh),
            "finalize on setup A deleted setup B's tween mesh",
        )

    def test_recover_setup_rebuilds_and_spares_other_setups(self):
        """A recovery rebuilds one setup's blendShape, keeps its keys and applies
        its sculpted tweens to the new node; another setup's stay as they are."""
        a = self._make_setup("sg")
        b = self._make_setup("sh")
        (tween,) = a.edit_weight_based([0.3])
        b.edit_weight_based([0.7])
        base = a.base_mesh
        cmds.move(0, 0, 5, f"{tween.mesh}.vtx[*]", relative=True, objectSpace=True)
        a.apply_tweens()

        recovered = BlendshapeAnimator.recover_setup(base, a.target_mesh)
        self.assertIsNotNone(recovered)
        self.assertTrue(recovered.has_setup())
        self.assertEqual(
            cmds.keyframe(f"{recovered.blendshape}.weight[0]", query=True), [1.0, 10.0]
        )
        self.assertEqual(_weights(recovered), [0.3])
        self.assertEqual(_weights(b), [0.7])

        rest = cmds.pointPosition(f"{base}.vtx[0]", local=True)
        cmds.setAttr(f"{recovered.blendshape}.weight[0]", 0.3)
        self.assertAlmostEqual(
            cmds.pointPosition(f"{base}.vtx[0]", local=True)[2] - rest[2], 5.0, places=3
        )

    def test_recover_setup_needs_two_meshes(self):
        cmds.select(clear=True)
        self.assertIsNone(BlendshapeAnimator.recover_setup())

    # -- from_existing target detection ---------------------------------------

    def test_from_existing_skips_tagged_tweens_any_name(self):
        """Tag-based detection: a tween with an arbitrary prefix must never be
        adopted as the target mesh (the old name-pattern heuristic missed it)."""
        a = self._make_setup("si")
        a.edit_weight_based([0.5], name_prefix="zz")

        loaded = BlendshapeAnimator.from_existing(a.base_mesh)
        self.assertIsNotNone(loaded)
        self.assertEqual(
            loaded.target_mesh,
            "si_target",
            "from_existing must resolve the real target transform, not a tween",
        )

    # -- Adding tweens ---------------------------------------------------------

    def test_frame_based_tween_group_and_prefix(self):
        """edit_frame_based accepts group_name/name_prefix overrides."""
        a = self._make_setup("sk")
        (tween,) = a.edit_frame_based(
            [5], group_name="_customTweens_GRP", name_prefix="ftw"
        )
        self.assertEqual(tween.target_frame, 5)
        # tween.mesh is a full DAG path (unambiguous across setups sharing a
        # tween group); check the leaf name for the prefix.
        self.assertTrue(
            tween.mesh.split("|")[-1].startswith("ftw_f5"),
            f"expected ftw_f5* name, got {tween.mesh}",
        )
        parent = (cmds.listRelatives(tween.mesh, parent=True) or [None])[0]
        self.assertEqual(parent, "_customTweens_GRP")

    def test_weight_based_rejects_out_of_range(self):
        """Weights outside (0, 1) are skipped with a warning, not sent to Maya."""
        a = self._make_setup("sl")
        created = a.edit_weight_based([1.5, -0.2, 0.0, 1.0, 0.5])
        self.assertEqual(
            [t.weight for t in created],
            [0.5],
            "only the in-range weight should be created",
        )
        self.assertFalse(cmds.objExists("morph_ib_w1500"))

    def test_weight_based_survives_untagged_weight_collision(self):
        """An in-between occupying a weight WITHOUT a tagged tween mesh (added
        outside the tool) slips past the tag-based pre-check. Verified live on
        Maya 2025: the add silently REPLACES the occupied slot (no 'Weights
        must be unique' error), so the batch must complete and the tool's
        tagged tween takes ownership of the weight."""
        a = self._make_setup("so")
        foreign = cmds.duplicate(a.base_mesh, name="foreign_ib", returnRootsOnly=True)[
            0
        ]
        cmds.delete(foreign, constructionHistory=True)
        cmds.blendShape(
            a.blendshape,
            edit=True,
            inBetween=True,
            target=(a.base_mesh, 0, foreign, 0.5),
        )

        created = a.edit_weight_based([0.5, 0.7])
        self.assertEqual(
            [t.weight for t in created],
            [0.5, 0.7],
            "batch must complete; the tool tween adopts the occupied slot",
        )
        self.assertTrue(
            cmds.objExists(foreign), "the foreign in-between mesh must survive"
        )
        self.assertIn(0.5, _weights(a), "the tag SSoT must now own weight 0.5")

    # -- Recovery --------------------------------------------------------------

    def test_recover_animation_gives_the_lost_range_back(self):
        """Two tweens made at frames hold the line the keys drew, a frame 0 and a
        negative one included: its ends are the keys lost, not the tweens' own
        frames."""
        a = self._make_setup("sm", start=-10, end=10)
        self.assertEqual(len(a.edit_frame_based([0, 5])), 2)

        cmds.cutKey(a.blendshape, attribute="weight[0]", clear=True)
        self.assertTrue(a.recover_animation())
        self.assertEqual(
            cmds.keyframe(f"{a.blendshape}.weight[0]", query=True), [-10.0, 10.0]
        )

    # -- Deleting --------------------------------------------------------------

    def test_delete_takes_the_group_left_empty(self):
        a = self._make_setup("sn")
        tweens = a.edit_weight_based([0.3, 0.7])
        meshes = [t.mesh for t in tweens]

        self.assertEqual(a.delete_tweens(tweens[:1]), meshes[:1])
        self.assertTrue(cmds.objExists("_morphInbetweens_GRP"))  # one is left in it
        self.assertEqual(a.delete_tweens(tweens[1:]), meshes[1:])
        self.assertEqual(_tagged(), [])
        self.assertFalse(cmds.objExists("_morphInbetweens_GRP"))


class TestCreateOnExistingBlendshape(MayaTkTestCase):
    """create() on a base already carrying a blendShape must add and key the
    user's target — not silently animate whatever occupies weight[0]."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def test_create_adds_and_keys_new_target(self):
        base = cmds.polySphere(name="pre_base")[0]
        prior = cmds.polySphere(name="prior_target")[0]
        cmds.move(0, 2, 0, prior)
        pre_bs = cmds.blendShape(
            prior, base, name="pre_BS", frontOfChain=True, origin="world"
        )[0]

        new_target = cmds.polySphere(name="new_target")[0]
        cmds.move(2, 0, 0, new_target)
        animator = BlendshapeAnimator()
        ok = animator.create(
            base_mesh=base,
            target_mesh=new_target,
            start_frame=1,
            end_frame=10,
            name="pre",
            test_setup=False,
        )
        self.assertTrue(ok)
        self.assertEqual(animator.blendshape, pre_bs)

        targets = cmds.blendShape(pre_bs, query=True, target=True) or []
        self.assertIn(
            new_target,
            targets,
            "create() must add the user's target to the existing blendShape",
        )

        aliases = cmds.aliasAttr(pre_bs, query=True) or []
        alias_map = dict(zip(aliases[::2], aliases[1::2]))
        new_plug = alias_map[new_target]
        self.assertNotEqual(new_plug, "weight[0]")
        self.assertTrue(
            cmds.keyframe(f"{pre_bs}.{new_plug}", query=True),
            "the new target's weight must be keyed",
        )
        self.assertFalse(
            cmds.keyframe(f"{pre_bs}.weight[0]", query=True),
            "the pre-existing target's weight must stay unkeyed",
        )

    def test_create_reuses_index_when_target_already_on_blendshape(self):
        """Re-running create() on the tool's own setup must not add a
        duplicate target entry."""
        base = cmds.polySphere(name="re_base")[0]
        target = cmds.polySphere(name="re_target")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        self.assertTrue(
            animator.create(
                base_mesh=base,
                target_mesh=target,
                start_frame=1,
                end_frame=10,
                name="re",
                test_setup=False,
            )
        )
        bs = animator.blendshape

        rerun = BlendshapeAnimator()
        self.assertTrue(
            rerun.create(
                base_mesh=base,
                target_mesh=target,
                start_frame=1,
                end_frame=10,
                name="re",
                test_setup=False,
            )
        )
        self.assertEqual(rerun.blendshape, bs)
        targets = cmds.blendShape(bs, query=True, target=True) or []
        self.assertEqual(
            targets.count(target),
            1,
            "re-running create() must reuse the target's existing index",
        )


class TestRecoveryPreservesOriginal(MayaTkTestCase):
    """A recovery attempt whose rebuild fails must leave the original
    blendShape (and its keys) intact."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def test_failed_rebuild_leaves_original_blendshape_intact(self):
        base = cmds.polySphere(name="rec_base")[0]
        target = cmds.polySphere(name="rec_target")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        self.assertTrue(
            animator.create(
                base_mesh=base,
                target_mesh=target,
                start_frame=1,
                end_frame=10,
                name="rec",
                test_setup=False,
            )
        )
        bs = animator.blendshape
        keys_before = cmds.keyframe(f"{bs}.weight[0]", query=True, timeChange=True)
        self.assertTrue(keys_before)

        mismatched = cmds.polyCube(name="rec_bad_target")[0]
        ok = Recovery.fix_corrupted_animation(base, mismatched)
        self.assertFalse(
            ok, "rebuild against a topology-mismatched target must report failure"
        )
        self.assertTrue(
            cmds.objExists(bs),
            "failed recovery must leave the original blendShape intact",
        )
        self.assertEqual(
            cmds.keyframe(f"{bs}.weight[0]", query=True, timeChange=True),
            keys_before,
            "failed recovery must leave the original keyframes intact",
        )


class TestFromExisting(MayaTkTestCase):
    """Which of a blendShape's targets a setup is loaded on."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def _two_targets(self):
        """A base whose blendShape has another target on weight[0] and the keyed
        one on weight[1]."""
        base = cmds.polySphere(name="fe_base")[0]
        other = cmds.polySphere(name="fe_other")[0]
        target = cmds.polySphere(name="fe_target")[0]
        bs = cmds.blendShape(other, base, name="fe_BS", frontOfChain=True)[0]
        self.assertTrue(BlendshapeAnimator().create(base, target, 1, 10))
        return base, target, bs

    def test_the_keyed_target_is_loaded_not_the_first(self):
        """create() on a mesh that had a blendShape keys the target it added:
        loading must find that one, or an edit cuts another target's keys."""
        base, target, _bs = self._two_targets()
        loaded = BlendshapeAnimator.from_existing(base)
        self.assertEqual((loaded.target_mesh, loaded.weight_index), (target, 1))

    def test_a_renamed_target_is_still_its_weights(self):
        base, target, bs = self._two_targets()
        renamed = cmds.rename(target, "fe_renamed")
        loaded = BlendshapeAnimator.from_existing(base)
        self.assertIsNotNone(loaded)
        self.assertEqual((loaded.target_mesh, loaded.weight_index), (renamed, 1))
        self.assertTrue(BlendshapeAnimator().create(base, renamed, 1, 20))
        self.assertEqual(len(cmds.blendShape(bs, query=True, target=True)), 2)

    def test_targets_that_share_a_name_are_told_apart(self):
        """Maya numbers the second one's alias, so its name does not find it."""
        base = cmds.polySphere(name="fs_base")[0]
        first, second = (
            cmds.ls(cmds.parent(cmds.polySphere(name="fs_same")[0], cmds.group(empty=True)), long=True)[0]
            for _side in "ab"
        )
        self.assertTrue(BlendshapeAnimator().create(base, first, 1, 10))
        for _again in range(2):
            animator = BlendshapeAnimator()
            self.assertTrue(animator.create(base, second, 1, 10))
            self.assertEqual(animator.weight_index, 1)

    def test_a_setup_whose_target_is_gone_is_loaded(self):
        """The blendShape holds the shape: Remove Target Mesh takes the mesh away
        and the setup is still one, as blendertk's is."""
        base = cmds.polySphere(name="fg_base")[0]
        target = cmds.polySphere(name="fg_target")[0]
        animator = BlendshapeAnimator()
        self.assertTrue(animator.create(base, target, 1, 10))
        self.assertTrue(animator.remove_target_for_export())
        loaded = BlendshapeAnimator.from_existing(base)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded.has_setup())
        self.assertIsNone(loaded.target_mesh)

    def test_the_selection_loads_its_first_base(self):
        base, target, _bs = self._two_targets()
        cmds.select(target, base)
        loaded = BlendshapeAnimator.from_existing()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.base_mesh, base)

    def test_a_mesh_with_no_blendshape_loads_nothing(self):
        self.assertIsNone(
            BlendshapeAnimator.from_existing(cmds.polySphere(name="fn_base")[0])
        )
        self.assertIsNone(BlendshapeAnimator.from_existing("fn_gone"))


class TestRecoveryRefusesMultiTarget(MayaTkTestCase):
    """fix_corrupted_animation hardcodes weight[0] and deletes the ENTIRE old
    blendShape node before rebuilding with only ONE target — on a
    multi-target node that destroys every other target and its animation.
    Recovery must refuse rather than silently drop them.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def test_multi_target_blendshape_recovery_refused(self):
        base = cmds.polySphere(name="mt_base")[0]
        target_a = cmds.polySphere(name="mt_target_a")[0]
        cmds.move(2, 0, 0, target_a)
        target_b = cmds.polySphere(name="mt_target_b")[0]
        cmds.move(0, 2, 0, target_b)

        bs = cmds.blendShape(
            target_a,
            target_b,
            base,
            name="mt_BS",
            frontOfChain=True,
            origin="world",
        )[0]
        cmds.setKeyframe(bs, attribute="weight[1]", time=1, value=0)
        cmds.setKeyframe(bs, attribute="weight[1]", time=10, value=1)

        ok = Recovery.fix_corrupted_animation(base, target_b)

        self.assertFalse(
            ok,
            "recovery on a multi-target blendShape must refuse, not rebuild "
            "with only one target",
        )
        self.assertTrue(
            cmds.objExists(bs),
            "a refused recovery must leave the original blendShape intact",
        )
        self.assertTrue(
            cmds.objExists(target_a),
            "the OTHER target must survive a refused recovery",
        )
        self.assertEqual(
            cmds.keyframe(f"{bs}.weight[1]", query=True, timeChange=True),
            [1.0, 10.0],
            "a refused recovery must leave the original keyframes intact",
        )


class TestPlayheadAndCurve(MayaTkTestCase):
    """What a setup does to the timeline and to the mesh it plays."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def _animator(self, prefix):
        base = cmds.polySphere(name=f"{prefix}_base")[0]
        target = cmds.polySphere(name=f"{prefix}_target")[0]
        cmds.move(2, 0, 0, f"{target}.vtx[*]", relative=True)
        animator = BlendshapeAnimator()
        self.assertTrue(animator.create(base, target, 1, 11, prefix))
        return animator

    def test_the_playhead_and_the_weight_stay_where_they_were(self):
        """Keys are set at explicit times, and a tween made at a frame goes there
        and comes back."""
        cmds.currentTime(6)
        animator = self._animator("ph")
        plug = f"{animator.blendshape}.weight[0]"
        self.assertEqual(cmds.keyframe(plug, query=True, timeChange=True), [1.0, 11.0])
        self.assertEqual(cmds.keyframe(plug, query=True, valueChange=True), [0.0, 1.0])
        self.assertEqual(
            set(cmds.keyTangent(plug, query=True, outTangentType=True)), {"linear"}
        )
        self.assertEqual(len(animator.edit_frame_based([4])), 1)
        self.assertEqual(len(animator.edit_weight_based([0.8])), 1)
        self.assertEqual(cmds.currentTime(query=True), 6.0)
        self.assertAlmostEqual(cmds.getAttr(plug), 0.5, places=5)

    def test_a_tween_is_the_base_at_its_weight(self):
        animator = self._animator("aw")
        rest = cmds.pointPosition("aw_target.vtx[0]", local=True)[0] - 2.0
        for tween in animator.edit_weight_based([0.25, 0.5]):
            x = cmds.pointPosition(f"{tween.mesh}.vtx[0]", local=True)[0]
            self.assertAlmostEqual(x - rest, 2.0 * tween.weight, places=4)

    def test_a_sculpted_tween_bends_the_curve(self):
        """Between the base, the tweens and the target the mesh runs straight:
        blendertk's correctives are held to the same curve."""
        animator = self._animator("cu")
        base = animator.base_mesh
        (tween,) = animator.edit_weight_based([0.5])
        cmds.move(0, 0, 4, f"{tween.mesh}.vtx[*]", relative=True, objectSpace=True)
        results = animator.apply_tweens()
        self.assertEqual([status.value for _t, status in results], ["applied"])

        plug = f"{animator.blendshape}.weight[0]"
        cmds.cutKey(plug, clear=True)
        played = []
        for weight in (0.0, 0.25, 0.5, 0.75, 1.0):
            cmds.setAttr(plug, weight)
            played.append(cmds.pointPosition(f"{base}.vtx[0]", local=True))
        rest = played[0]
        bent = [(round(x - rest[0], 3), round(z - rest[2], 3)) for x, _y, z in played]
        self.assertEqual(bent, [(0.0, 0.0), (0.5, 2.0), (1.0, 4.0), (1.5, 2.0), (2.0, 0.0)])


class TestSharedRules(MayaTkTestCase):
    """What the shared model decides, held in Maya: a tween list that is this
    setup's alone, and an edit refused rather than raised or half done."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def _animator(self, prefix="sr", base=None):
        base = base or cmds.polySphere(name=f"{prefix}_base")[0]
        target = cmds.polySphere(name=f"{prefix}_target")[0]
        animator = BlendshapeAnimator()
        self.assertTrue(animator.create(base, target, 1, 11, prefix))
        return animator

    def test_a_setup_whose_blendshape_is_gone_is_refused(self):
        animator = self._animator()
        tweens = animator.edit_weight_based([0.5])
        cmds.delete(animator.blendshape)
        self.assertFalse(animator.has_setup())
        self.assertEqual(animator.edit_weight_based([0.3]), [])
        self.assertEqual(animator.edit_frame_based([5]), [])
        self.assertEqual(animator.apply_tweens(tweens), [])
        self.assertFalse(animator.recover_animation())
        self.assertFalse(animator.finalize_for_export())

    def test_two_targets_of_one_blendshape_keep_their_tweens_apart(self):
        """A second setup on a base shares its blendShape: the tweens of one are
        never the other's to apply, as with two shape keys in Blender."""
        a = self._animator("ta")
        b = self._animator("tb", base=a.base_mesh)
        self.assertEqual(a.blendshape, b.blendshape)
        a.edit_weight_based([0.5])
        (tween,) = b.edit_weight_based([0.5])
        self.assertEqual(tween.weight, 0.5)
        self.assertEqual((_weights(a), _weights(b)), ([0.5], [0.5]))
        self.assertTrue(a.finalize_for_export())
        self.assertEqual((_weights(a), _weights(b)), ([], [0.5]))

    def test_a_tween_with_other_vertices_is_an_error_and_not_applied(self):
        """Maya takes such a mesh without a word and the morph turns to noise."""
        animator = self._animator()
        good, bad = animator.edit_weight_based([0.3, 0.7])
        cmds.polyExtrudeFacet(f"{bad.mesh}.f[0]")
        self.assertFalse(animator.diagnose_topology_issues())
        statuses = [(t.weight, s.value) for t, s in animator.apply_tweens()]
        self.assertEqual(statuses, [(0.3, "applied"), (0.7, "error")])
        self.assertTrue(animator.cleanup_topology_mismatches())
        self.assertEqual([t.mesh for t, _s in animator.unapplied], [bad.mesh])
        self.assertEqual(_weights(animator), [0.3, 0.7])
        self.assertTrue(animator.cleanup_topology_mismatches(delete_mismatched=True))
        self.assertEqual(_weights(animator), [0.3])
        self.assertEqual(animator.unapplied, [])

    def test_kept_tweens_are_hidden_wherever_they_are_and_no_others(self):
        a, b = self._animator("ka"), self._animator("kb")
        (kept,) = a.edit_weight_based([0.5], group_name="mine")
        (theirs,) = b.edit_weight_based([0.5])
        self.assertTrue(a.finalize_for_export(delete_inbetween_meshes=False))
        self.assertFalse(cmds.getAttr(f"{kept.mesh}.visibility"))
        self.assertFalse(cmds.getAttr(f"{a.target_mesh}.visibility"))
        self.assertEqual(cmds.ls(theirs.mesh, visible=True), [theirs.mesh])

    def test_a_namesake_elsewhere_does_not_hide_a_tween(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        cmds.group(cmds.polyCube(name="morph_ib_w500")[0], name="elsewhere")
        self.assertEqual(_weights(animator), [0.5])
        mesh = tween.mesh
        self.assertEqual(animator.delete_tweens([tween]), [mesh])
        self.assertTrue(cmds.objExists("elsewhere|morph_ib_w500"))

    def test_sculpted_meshes_are_taken_as_tweens(self):
        base = cmds.polySphere(name="wf_base")[0]
        target = cmds.polySphere(name="wf_target")[0]
        good = cmds.polySphere(name="wf_good")[0]
        cmds.move(0, 0, 4, f"{good}.vtx[*]", relative=True)
        wrong = cmds.polyCube(name="wf_wrong")[0]
        animator = BlendshapeAnimator.basic_workflow(
            base, target, inbetween_meshes=[good, wrong], frame_range=(1, 31)
        )
        self.assertEqual(_weights(animator), [0.333])
        self.assertFalse(cmds.attributeQuery("isInbetweenTarget", node=wrong, exists=True))
        rest = cmds.pointPosition(f"{base}.vtx[0]", local=True)[2]
        cmds.cutKey(f"{animator.blendshape}.weight[0]", clear=True)
        cmds.setAttr(f"{animator.blendshape}.weight[0]", 0.333)
        moved = cmds.pointPosition(f"{base}.vtx[0]", local=True)[2]
        self.assertAlmostEqual(moved - rest, 4.0, places=3)

    def test_each_edit_is_one_undo_step(self):
        cmds.undoInfo(state=True, infinity=True)
        animator = self._animator()
        animator.edit_weight_based([0.3, 0.7])
        cmds.undo()
        self.assertEqual(_tagged(), [])
        self.assertFalse(cmds.objExists("_morphInbetweens_GRP"))
        cmds.redo()
        self.assertEqual(_weights(animator), [0.3, 0.7])
        self.assertTrue(animator.finalize_for_export())
        cmds.undo()
        self.assertEqual(_weights(animator), [0.3, 0.7])
        self.assertTrue(cmds.getAttr(f"{animator.target_mesh}.visibility"))


class TestNothingSculptedIsLost(MayaTkTestCase):
    """A mesh a person sculpted goes only when its shape is in the morph, and a
    mesh the tool was not asked about keeps its deformation."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    @staticmethod
    def _grid(name, height=0.0):
        mesh = cmds.polyPlane(name=name, w=2, h=2, sx=2, sy=2)[0]
        cmds.delete(mesh, constructionHistory=True)
        if height:
            cmds.move(0, height, 0, f"{mesh}.vtx[0:8]", relative=True)
        return cmds.ls(mesh)[0]

    @staticmethod
    def _raise(mesh, height, vertices="*"):
        cmds.move(0, height, 0, f"{mesh}.vtx[{vertices}]", relative=True)

    @staticmethod
    def _height(mesh, vertex=0):
        return round(cmds.pointPosition(f"{mesh}.vtx[{vertex}]", local=True)[1], 3)

    def _played(self, animator, *weights, mesh=None, vertex=0):
        """How high the base stands at each of *weights*, its keys taken off."""
        plug = f"{animator.blendshape}.weight[{animator.weight_index}]"
        cmds.cutKey(plug, clear=True)
        heights = []
        for weight in weights:
            cmds.setAttr(plug, weight)
            heights.append(self._height(mesh or animator.base_mesh, vertex))
        cmds.setAttr(plug, 0)
        return heights

    def _animator(self, base="base", target="target", height=10.0, name="morph"):
        """A setup from the grid *base* to *target*, *height* over it."""
        for mesh, at in ((base, 0.0), (target, height)):
            if not cmds.objExists(mesh):
                self._grid(mesh, at)
        animator = BlendshapeAnimator()
        self.assertTrue(animator.create(base, target, 1, 11, name, test_setup=False))
        return animator

    @staticmethod
    def _left(animator):
        """What the last apply or export left out of the morph, by name."""
        return sorted(tween.mesh for tween, _status in animator.unapplied)

    def _face(self):
        """A blendShape over a group of two meshes, *body* and *teeth*."""
        for name, height in (("", 0.0), ("_smile", 10.0)):
            meshes = [self._grid(f"{part}{name}", height) for part in ("body", "teeth")]
            cmds.group(meshes, name=f"face{name}")
        return cmds.blendShape("face_smile", "face", name="face_BS", frontOfChain=True)[0]

    # -- finalize ---------------------------------------------------------------
    def test_a_tween_with_other_vertices_stays_when_the_rest_is_finalized(self):
        """Its own vertices' moves are in the morph, for Maya reads it as it is
        sculpted; what was added to it is only on the mesh, which must not go."""
        animator = self._animator()
        good, bad = animator.edit_weight_based([0.25, 0.75])
        good, mesh = good.mesh, bad.mesh
        self._raise(mesh, 3)
        cmds.polySubdivideEdge(f"{mesh}.e[0]", divisions=1)
        cmds.setAttr(f"{mesh}.visibility", False)

        self.assertFalse(animator.finalize_for_export())
        self.assertFalse(cmds.objExists(good))
        self.assertTrue(cmds.objExists(mesh))
        self.assertTrue(cmds.getAttr(f"{mesh}.visibility"))
        self.assertEqual(self._left(animator), [mesh])
        self.assertEqual(self._played(animator, 0.75), [10.5])

    def test_the_copy_made_last_is_the_shape_whatever_it_is_called(self):
        """Maya takes no second mesh at a weight, and only prints that it did not."""
        for name in (None, "a_copy", "zz_copy"):
            with self.subTest(name=name):
                cmds.file(new=True, force=True)
                animator = self._animator()
                (tween,) = animator.edit_weight_based([0.5])
                copy = cmds.duplicate(tween.mesh, **({"name": name} if name else {}))[0]
                self._raise(copy, 3)
                results = {t.mesh: s.value for t, s in animator.apply_tweens()}
                self.assertEqual(
                    results, {tween.mesh: "skipped_duplicate", copy: "applied"}
                )
                self.assertEqual(self._left(animator), [tween.mesh])
                self.assertEqual(self._played(animator, 0.25, 0.5), [4.0, 8.0])

    def test_a_persons_own_in_between_that_a_tween_replaces_is_named(self):
        """It is taken off the node as the tween is made: of two tweens the log tells already."""
        animator = self._animator()
        own = self._grid("mine", 9.0)
        node, base = animator.blendshape, animator.base_mesh
        cmds.blendShape(node, edit=True, inBetween=True, target=(base, 0, own, 0.5))
        with self.assertLogs(animator.HOST.logger, "WARNING") as said:
            (tween,) = animator.edit_weight_based([0.5])
        (told,) = [line for line in said.output if "takes its place" in line]
        self.assertIn(f"'mine' was the in-between of '{node}' at 0.5: '{tween.mesh}'", told)
        self.assertTrue(cmds.objExists("mine"))
        self.assertEqual([s.value for _t, s in animator.apply_tweens()], ["applied"])

    def test_a_finalize_leaves_two_at_one_weight_to_the_person(self):
        """Were the one that counts deleted, the next finalize would put the other's
        shape over it."""
        animator = self._animator()
        first, second = animator.edit_weight_based([0.5, 0.75])
        copy = cmds.duplicate(first.mesh)[0]
        self._raise(copy, 3)
        for _again in range(2):
            self.assertFalse(animator.finalize_for_export())
            self.assertTrue(cmds.objExists(first.mesh) and cmds.objExists(copy))
            self.assertEqual(self._left(animator), [first.mesh])
        self.assertIsNone(second.mesh)
        animator.delete_tweens([first])
        self.assertTrue(animator.finalize_for_export())
        self.assertFalse(cmds.objExists(copy))
        self.assertEqual(self._left(animator), [])
        self.assertEqual(self._played(animator, 0.5), [8.0])

    def test_a_tween_maya_does_not_take_stays_with_the_one_it_was_to_replace(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        copy = cmds.duplicate(tween.mesh)[0]
        self._raise(copy, 3)
        with mock.patch.object(MayaBlendshapeHost, "_add_shape"):  # said, not raised
            self.assertFalse(animator.finalize_for_export())
        self.assertEqual(
            {t.mesh: s.value for t, s in animator.unapplied},
            {tween.mesh: "skipped_duplicate", copy: "error"},
        )
        self.assertTrue(cmds.objExists(tween.mesh) and cmds.objExists(copy))
        self._raise(tween.mesh, 1)  # the one there is still read
        self.assertEqual(self._played(animator, 0.5), [6.0])

    def test_one_tween_applied_by_itself_takes_its_weight(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        copy = cmds.duplicate(tween.mesh)[0]
        self._raise(copy, 3)
        self._raise(tween.mesh, 1)
        animator.apply_tweens()
        ((_tween, status),) = animator.apply_tweens([tween])
        self.assertEqual(status.value, "applied")
        self.assertEqual(self._played(animator, 0.5), [6.0])

    def test_a_target_the_morph_does_not_hold_stays(self):
        animator = self._animator()
        cmds.polySubdivideEdge("target.e[0]", divisions=1)
        self.assertFalse(animator.remove_target_for_export())
        self.assertTrue(cmds.objExists("target"))
        self.assertEqual(animator.target_mesh, "target")

    def test_what_a_person_put_under_a_tween_stays_where_it_stood(self):
        """Under a tween that applied: one that did not, a mesh of theirs, a joint."""
        animator = self._animator()
        good, bad = animator.edit_weight_based([0.25, 0.75])
        good, bad = good.mesh, bad.mesh
        cmds.polySubdivideEdge(f"{bad}.e[0]", divisions=1)
        cmds.move(5, 0, 0, good)
        cmds.pointConstraint(cmds.spaceLocator(name="aim")[0], good, maintainOffset=True)
        cmds.group(self._grid("mine"), name="theirs")
        cmds.select(clear=True)
        joint = cmds.joint(position=(1, 2, 3))
        cmds.parent("theirs", joint, bad, good)
        stood = {n: cmds.xform(n, query=True, matrix=True, worldSpace=True)
                 for n in ("theirs", "mine", joint, bad)}  # fmt: skip

        self.assertFalse(animator.finalize_for_export())
        self.assertFalse(cmds.objExists(good))
        self.assertEqual(self._left(animator), [bad])
        group = BlendshapeAnimator.TWEEN_GROUP
        self.assertEqual(
            sorted(cmds.listRelatives(group, children=True)),
            sorted(["theirs", joint, bad]),
        )
        for node, matrix in stood.items():
            now = cmds.xform(node, query=True, matrix=True, worldSpace=True)
            for was, at in zip(matrix, now):
                self.assertAlmostEqual(was, at, places=4)

    def test_a_tween_that_cannot_give_up_what_is_under_it_stays(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        cmds.parent(self._grid("mine"), tween.mesh)
        cmds.lockNode("mine", lock=True)
        self.assertEqual(animator.delete_tweens([tween]), [])
        self.assertTrue(cmds.objExists(tween.mesh) and cmds.objExists("mine"))

    def test_what_would_move_out_from_under_a_tween_keeps_it(self):
        """Maya writes the tween's place into a child's channels, and one that is locked,
        keyed or driven keeps its value: the child would jump, at once or at the next frame."""

        def key(plug):
            for frame, value in ((1, 1), (11, 3)):
                cmds.setKeyframe(plug, time=frame, value=value)

        def connect(plug):
            cmds.connectAttr(f"{cmds.spaceLocator()[0]}.translateX", plug)

        def lock(plug):
            cmds.setAttr(plug, lock=True)

        for hold, attr, put, stays in (
            (lock, "translateX", (5, 0, 0), True),
            (lock, "translate", (5, 0, 0), True),
            (key, "translateX", (5, 0, 0), True),
            (connect, "translateX", (5, 0, 0), True),
            (lock, "scaleX", (5, 0, 0), False),  # a move leaves it as it is
            (key, "translateX", (0, 0, 0), False),
        ):
            with self.subTest(hold=hold.__name__, attr=attr, put=put):
                cmds.file(new=True, force=True)
                animator = self._animator()
                (tween,) = animator.edit_weight_based([0.5])
                mesh, group = tween.mesh, BlendshapeAnimator.TWEEN_GROUP
                cmds.move(*put, mesh)
                cmds.parent(self._grid("free"), self._grid("mine"), mesh, relative=True)
                hold(f"mine.{attr}")

                def places():
                    found = []
                    for frame in (1, 11):
                        cmds.currentTime(frame)
                        found += [cmds.xform(n, query=True, translation=True, worldSpace=True)
                                  for n in ("free", "mine")]  # fmt: skip
                    return found

                stood = places()
                with self.assertLogs(MayaBlendshapeHost.logger, "INFO") as said:
                    deleted = animator.delete_tweens([tween])
                self.assertEqual(deleted, [] if stays else [mesh])
                self.assertEqual(places(), stood)
                for node in ("free", "mine"):
                    self.assertEqual(
                        cmds.listRelatives(node, parent=True), [mesh if stays else group]
                    )
                if stays:
                    self.assertIn(f"mine.{attr}", " ".join(said.output))

    def test_a_child_a_constraint_holds_is_moved_out(self):
        """In world space, so whatever it stands under."""
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        mesh = tween.mesh
        cmds.move(5, 0, 0, mesh)
        cmds.parent(self._grid("mine"), mesh)
        cmds.parentConstraint(cmds.spaceLocator()[0], "mine", maintainOffset=True)
        stood = cmds.xform("mine", query=True, translation=True, worldSpace=True)
        self.assertEqual(animator.delete_tweens([tween]), [mesh])
        cmds.currentTime(5)
        self.assertEqual(
            cmds.xform("mine", query=True, translation=True, worldSpace=True), stood
        )

    def test_a_tween_is_the_base_alone_not_what_stands_under_it(self):
        animator = self._animator()
        cmds.parent(self._grid("hat"), "base")
        cmds.pointConstraint(cmds.spaceLocator()[0], "base", maintainOffset=True)
        (tween,) = animator.edit_weight_based([0.5])
        self.assertEqual(
            cmds.listRelatives(tween.mesh, children=True, type="transform"), None
        )

    def test_a_target_added_below_the_whole_weight_is_the_morphs(self):
        """A shape added by hand, the weight's last, though not at 1."""
        self._animator()
        cmds.blendShape("morph_BS", edit=True, target=("base", 1, self._grid("half", 3), 0.5))
        animator = BlendshapeAnimator.from_existing("base", "half")
        self.assertFalse(animator.target_differs)
        self.assertTrue(animator.finalize_for_export())
        self.assertFalse(cmds.getAttr("half.visibility"))
        cmds.polySubdivideEdge("half.e[0]", divisions=1)
        self.assertFalse(animator.finalize_for_export())
        self.assertTrue(cmds.getAttr("half.visibility"))

    # -- a node over several meshes -----------------------------------------------
    def test_a_recover_that_would_kill_another_meshs_deformation_is_refused(self):
        node = self._face()
        self.assertIsNone(BlendshapeAnimator.recover_setup("body", "body_smile"))
        cmds.setAttr(f"{node}.weight[0]", 1)
        self.assertEqual([self._height("body"), self._height("teeth")], [10.0, 10.0])

    def test_the_second_mesh_of_a_node_has_its_own_targets(self):
        node = self._face()
        self._grid("teeth_wide", 4)
        for _pressed in range(2):
            animator = self._animator("teeth", "teeth_wide")
            self.assertEqual(animator.weight_index, 1)
        self.assertEqual(cmds.getAttr(f"{node}.weight", multiIndices=True), [0, 1])
        self.assertEqual(self._played(animator, 1), [4.0])
        self.assertEqual(self._height("body"), 0.0)

        loaded = BlendshapeAnimator.from_existing("teeth", "teeth_smile")
        self.assertEqual((loaded.target_mesh, loaded.weight_index), ("teeth_smile", 0))

    def test_two_meshes_of_one_node_keep_their_tweens_apart(self):
        self._face()
        body, teeth = (
            BlendshapeAnimator.from_existing(name) for name in ("body", "teeth")
        )
        self.assertEqual(teeth.target_mesh, "teeth_smile")
        (ours,) = body.edit_weight_based([0.5])
        (theirs,) = teeth.edit_weight_based([0.25])
        self._raise(theirs.mesh, 3)
        cmds.duplicate(theirs.mesh)
        self.assertEqual((_weights(body), _weights(teeth)), ([0.5], [0.25, 0.25]))
        self.assertTrue(body.finalize_for_export())
        self.assertTrue(cmds.objExists(theirs.mesh))
        self.assertEqual(self._played(teeth, 0.25), [5.5])
        self.assertEqual(self._played(body, 0.25), [2.5])

    # -- making tweens ----------------------------------------------------------
    def test_a_group_name_maya_rewrites_is_the_group(self):
        animator = self._animator()
        for weight in (0.25, 0.75):
            (tween,) = animator.edit_weight_based([weight], group_name="my tweens")
            self.assertEqual(
                cmds.listRelatives(tween.mesh, parent=True), ["my_tweens"]
            )
        (tween,) = animator.edit_weight_based([0.5], group_name="2nd|pass", name_prefix="my ib")
        self.assertEqual(cmds.listRelatives(tween.mesh, parent=True), ["nd_pass"])

    def test_a_tween_that_cannot_be_made_leaves_nothing(self):
        """The parent named is no transform: the mesh made for it goes again."""
        animator = self._animator()
        before = cmds.ls(type="mesh")
        self.assertEqual(animator.edit_weight_based([0.5], group_name="lambert1"), [])
        self.assertEqual(cmds.ls(type="mesh"), before)
        self.assertEqual(self._played(animator, 0.5), [5.0])

    def test_a_tween_made_while_another_morph_is_on_is_its_own_shape_alone(self):
        """The other stands at 0 while the copy is taken, and is put back whatever keys,
        drives or locks it. Auto Key, which keys each value set, gets none of it."""

        def on(plug, value=1):
            cmds.cutKey(plug, clear=True)
            cmds.setAttr(plug, value)

        def keyed(plug):
            pass  # as a setup is

        def poked(plug):
            cmds.setAttr(plug, 0.5)

        def driven(plug):
            on(plug)
            cmds.setAttr(cmds.spaceLocator(name="ctl")[0] + ".translateX", 1)
            cmds.connectAttr("ctl.translateX", plug)

        def turned(plug):  # through the unit conversion Maya puts between
            on(plug)
            cmds.setAttr(cmds.spaceLocator(name="ctl")[0] + ".rotateX", 57.29578)
            cmds.connectAttr("ctl.rotateX", plug)

        def locked(plug):
            on(plug)
            cmds.setAttr(plug, lock=True)

        def keyed_and_locked(plug):
            cmds.setAttr(plug, lock=True)

        def layered(plug):
            cmds.animLayer(cmds.animLayer("L"), edit=True, attribute=plug)
            cmds.setKeyframe(plug, time=11, value=1, animLayer="L")

        for drive in (on, keyed, poked, driven, turned, locked, keyed_and_locked, layered):
            with self.subTest(drive=drive.__name__):
                cmds.file(new=True, force=True)
                cmds.autoKeyframe(state=False)
                first, second = self._two_setups()
                cmds.currentTime(11)
                plug = f"{second.blendshape}.weight[1]"
                drive(plug)
                cmds.setAttr(f"{first.blendshape}.weight[0]", 0.5)  # set, not keyed

                def state():
                    return (
                        cmds.connectionInfo(plug, sourceFromDestination=True),
                        round(cmds.getAttr(plug), 4),
                        cmds.getAttr(plug, lock=True),
                        cmds.keyframe(plug, query=True),
                        cmds.keyframe(f"{first.blendshape}.weight[0]", query=True),
                        self._height("base"),
                        cmds.currentTime(query=True),
                    )

                before = state()
                cmds.autoKeyframe(state=True)
                (tween,) = first.edit_weight_based([0.25])
                self.assertEqual(state(), before)
                (framed,) = first.edit_frame_based([6])
                first.HOST.try_weight(first._setup, 0.75)
                self.assertTrue(cmds.autoKeyframe(query=True, state=True))
                cmds.autoKeyframe(state=False)
                self.assertEqual(
                    (self._height(tween.mesh), self._height(framed.mesh)), (2.5, 5.0)
                )
                if drive is not poked:  # the time moved and came back: its keys say
                    self.assertEqual(state()[:4], before[:4])
                self.assertEqual(state()[4], before[4])
                cmds.setAttr(f"{first.blendshape}.weight[0]", 0.5)
                self.assertEqual(self._height("base"), before[5])

    def test_a_new_tween_shows_on_the_base_as_it_is_sculpted(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        self._raise(tween.mesh, 3)
        self.assertEqual(self._played(animator, 0.5), [8.0])

    def test_a_tween_is_the_base_before_what_stands_on_top_of_the_morph(self):
        """An in-between is an offset for each vertex the blendShape moves: neither a
        smooth's added ones nor a skin's pose is in it."""
        animator = self._animator()
        joint = cmds.joint(position=(0, 0, 0))
        cmds.skinCluster(joint, "base", toSelectedBones=True)
        cmds.move(0, 100, 0, joint)
        cmds.polySmooth("base", divisions=1)
        self.assertGreater(cmds.polyEvaluate("base", vertex=True), 9)
        (tween,) = animator.edit_weight_based([0.5])
        self.assertEqual(cmds.polyEvaluate(tween.mesh, vertex=True), 9)
        self.assertEqual(self._height(tween.mesh), 5.0)
        self.assertTrue(animator.diagnose_topology_issues())
        self._raise(tween.mesh, 3)
        self.assertTrue(self._animator().has_setup())  # created again, on the same two
        self.assertTrue(animator.finalize_for_export())
        self.assertEqual(self._played(animator, 0, 0.5), [100.0, 108.0])

    # -- whose tween it is -------------------------------------------------------
    def _two_setups(self):
        """Two setups on one blendShape, the second's morph 4 high."""
        return self._animator(), self._animator(target="other", height=4.0)

    def test_tweens_from_before_the_index_tag_are_their_own_weights(self):
        """The in-between a mesh is connected as says whose it is; a copy that says
        nothing is no setup's while the node has several morphs."""
        first, second = self._two_setups()
        (ours,) = first.edit_weight_based([0.5])
        (theirs,) = second.edit_weight_based([0.25])
        self._raise(theirs.mesh, 3)
        stray = cmds.duplicate(theirs.mesh)[0]
        for mesh in (ours.mesh, theirs.mesh, stray):
            cmds.deleteAttr(f"{mesh}.weightIndex")
        self.assertEqual((_weights(first), _weights(second)), ([0.5], [0.25]))
        self.assertTrue(first.finalize_for_export())
        self.assertTrue(cmds.objExists(theirs.mesh) and cmds.objExists(stray))
        self.assertEqual(self._played(first, 0.25), [2.5])
        self.assertEqual(self._played(second, 0.25), [4.0])

    def test_a_tween_from_before_the_index_tag_that_is_replaced_stays_its_setups(self):
        first, second = self._two_setups()
        (tween,) = second.edit_weight_based([0.5])
        copy = cmds.duplicate(tween.mesh)[0]
        cmds.deleteAttr(f"{tween.mesh}.weightIndex")
        second.apply_tweens()
        self.assertEqual(self._left(second), [tween.mesh])
        self.assertEqual(_weights(second), [0.5, 0.5])
        self.assertEqual(_weights(first), [])
        self.assertTrue(cmds.objExists(copy))

    def test_renaming_the_base_keeps_its_tweens(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        copy = cmds.duplicate(tween.mesh)[0]
        cmds.rename("base", "hero")
        self.assertEqual(animator.base_mesh, "hero")
        loaded = BlendshapeAnimator.from_existing("hero")
        for one in (animator, loaded):
            self.assertEqual(
                sorted(t.mesh for t, _n in one.tween_topology()[1]),
                sorted([tween.mesh, copy]),
            )

    def test_a_tween_moved_to_another_group_is_still_the_rows(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        self.assertEqual(tween.mesh, "morph_ib_w500")
        cmds.parent(tween.mesh, cmds.group(empty=True, name="shelf"))
        self._raise(tween.mesh, 3)
        ((_tween, status),) = animator.apply_tweens([tween])
        self.assertEqual(status.value, "applied")
        self.assertEqual(animator.delete_tweens([tween]), ["morph_ib_w500"])

    # -- loading ------------------------------------------------------------------
    def test_the_weight_its_tweens_name_is_loaded(self):
        """Another weight stands before the animator's, and no keys are left to go by."""
        self._grid("base")
        cmds.blendShape(self._grid("smile", 2), "base", name="hand_BS")
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        cmds.cutKey("hand_BS.weight[1]", clear=True)
        loaded = BlendshapeAnimator.from_existing("base")
        self.assertEqual((loaded.weight_index, _weights(loaded)), (1, [0.5]))
        self.assertTrue(loaded.recover_animation())
        self.assertIsNone(cmds.keyframe("hand_BS.weight[0]", query=True))

    def test_the_second_of_two_setups_can_be_loaded(self):
        first, second = self._two_setups()
        first.edit_weight_based([0.5])
        (tween,) = second.edit_weight_based([0.25])
        self.assertEqual(BlendshapeAnimator.from_existing("base").weight_index, 0)
        for other in ("other", tween.mesh):
            with self.subTest(other=other):
                loaded = BlendshapeAnimator.from_existing("base", other)
                self.assertEqual((loaded.weight_index, _weights(loaded)), (1, [0.25]))
                cmds.select("base", other)
                self.assertEqual(BlendshapeAnimator.from_existing().weight_index, 1)
        self.assertIsNone(BlendshapeAnimator.from_existing("base", "persp"))

    def test_only_a_mesh_the_node_deforms_is_a_base(self):
        animator = self._animator()
        cmds.select(animator.blendshape)
        self.assertIsNone(BlendshapeAnimator.selected_base())
        cmds.select("target")
        self.assertIsNone(BlendshapeAnimator.selected_base())

    # -- recovering ---------------------------------------------------------------
    def test_a_recover_keeps_the_shapes_whose_meshes_are_gone(self):
        animator = self._animator()
        for tween in animator.edit_weight_based([0.25, 0.5]):
            self._raise(tween.mesh, 3)
        self.assertTrue(animator.finalize_for_export())
        by_hand = cmds.duplicate("base", name="by_hand")[0]
        self._raise(by_hand, 9.0)
        cmds.blendShape("morph_BS", edit=True, inBetween=True, target=("base", 0, by_hand, 0.9))
        (tween,) = animator.edit_weight_based([0.75])
        self._raise(tween.mesh, 1)
        cmds.percent("morph_BS", "base.vtx[4]", value=0.5)
        cmds.setAttr("morph_BS.inputTarget[0].inputTargetGroup[0].targetWeights[5]", 0.25)
        weights = (0.125, 0.25, 0.5, 0.75, 0.9, 1.0)
        before = [self._played(animator, *weights, vertex=v) for v in (0, 4, 5)]
        self.assertEqual([at[-1] for at in before], [10.0, 5.0, 2.5])

        recovered = BlendshapeAnimator.recover_setup("base", "target")
        self.assertIsNotNone(recovered)
        self.assertEqual(_weights(recovered), [0.75])
        self.assertEqual(
            [self._played(recovered, *weights, vertex=v) for v in (0, 4, 5)], before
        )
        self._raise(by_hand, 1)  # one connected before still is
        self.assertEqual(self._played(recovered, 0.9), [before[0][4] + 1])

    def test_a_recover_connects_a_tween_that_came_loose(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        (plug,) = cmds.listConnections(tween.mesh + "Shape", type="blendShape", plugs=True)
        cmds.disconnectAttr(f"{tween.mesh}Shape.worldMesh[0]", plug)
        self._raise(tween.mesh, 3)
        self.assertEqual(self._played(animator, 0.5), [5.0])
        recovered = BlendshapeAnimator.recover_setup("base", "target")
        self.assertEqual(self._played(recovered, 0.5), [8.0])

    def test_a_recover_takes_its_tweens_to_the_new_nodes_weight(self):
        """The morph was the node's second weight, its first long removed."""
        self._grid("base")
        cmds.blendShape(self._grid("smile", 2), "base", name="hand_BS")
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        self._raise(tween.mesh, 3)
        copy = cmds.duplicate(tween.mesh)[0]
        cmds.blendShape("hand_BS", edit=True, remove=True, target=("base", 0, "smile", 1.0))
        recovered = BlendshapeAnimator.recover_setup("base", "target")
        self.assertEqual(recovered.weight_index, 0)
        self.assertEqual(
            [cmds.getAttr(f"{mesh}.weightIndex") for mesh in (tween.mesh, copy)], [0, 0]
        )
        self.assertEqual(_weights(recovered), [0.5, 0.5])
        self.assertEqual(self._played(recovered, 0.5), [8.0])


    def _refused(self, base, target, heights, node="morph_BS"):
        """A recover of *base* is refused, and the scene is as it was."""
        nodes = set(cmds.ls())
        self.assertIsNone(BlendshapeAnimator.recover_setup(base, target))
        self.assertEqual(set(cmds.ls()), nodes)
        self.assertEqual(cmds.ls(type="blendShape"), [node])
        for frame, height in heights.items():
            cmds.currentTime(frame)
            self.assertEqual(self._height(base), height)

    def test_a_recover_of_a_node_that_cannot_go_is_refused(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        self._raise(tween.mesh, 3)
        as_it_was = {1: 0.0, 6: 8.0, 11: 10.0}
        cmds.lockNode("morph_BS", lock=True)
        with mock.patch.object(Recovery, "_carry_shapes") as built:
            self._refused("base", "target", as_it_was)
        built.assert_not_called()
        with mock.patch.object(Recovery, "_refusal", return_value=None):  # found out late
            self._refused("base", "target", as_it_was)
        cmds.lockNode("morph_BS", lock=False)

        path = self.temp_path("blendshape_recover_reference.ma")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii")
        cmds.file(new=True, force=True)
        cmds.file(path, reference=True, namespace="hero")
        with mock.patch.object(Recovery, "_carry_shapes") as built:
            self._refused("hero:base", "hero:target", as_it_was, "hero:morph_BS")
        built.assert_not_called()

    # -- what the node weighs the shapes by -----------------------------------------
    def _weighed(self, plug, *values):
        """*plug* of the node at *values*, one for each vertex from the first."""
        for index, value in enumerate(values):
            cmds.setAttr(plug if len(values) == 1 else f"{plug}[{index}]", value)

    def test_a_tween_is_the_whole_shape_not_what_is_let_through(self):
        """The node lets half of each shape through, by its envelope or by what is painted: a
        tween taken through it, and played through it, came out at a quarter."""
        group = "morph_BS.inputTarget[0].inputTargetGroup[0].targetWeights"
        for plug, values in (
            ("morph_BS.envelope", (0.5,)),
            (group, (0.5, 1.0, 0.0)),
            ("morph_BS.weightList[0].weights", (0.5, 1.0, 0.0)),
        ):
            with self.subTest(plug=plug):
                cmds.file(new=True, force=True)
                animator = self._animator()
                self._weighed(plug, *values)
                plays = [5.0] * 3 if len(values) == 1 else [5.0, 10.0, 0.0]
                painted = cmds.getAttr(plug, multiIndices=True)
                (tween,) = animator.edit_weight_based([0.5])
                self.assertEqual([self._height(tween.mesh, v) for v in (0, 1, 2, 8)], [5.0] * 4)
                self.assertEqual(cmds.getAttr(plug, multiIndices=True), painted)
                for index, value in enumerate(values):
                    at = plug if len(values) == 1 else f"{plug}[{index}]"
                    self.assertAlmostEqual(cmds.getAttr(at), value)
                cmds.currentTime(6)
                self.assertEqual(
                    [self._height("base", v) for v in range(3)], [y / 2 for y in plays]
                )
                self._raise(tween.mesh, 3)
                self.assertEqual(self._height("base"), 4.0)
                self.assertTrue(animator.finalize_for_export())
                self.assertEqual(self._height("base"), 4.0)

    def test_a_tween_is_the_whole_shape_under_a_falloff(self):
        """The falloff was in the tween, and weighed it once more as it played."""
        animator = self._animator()
        falloff = cmds.createNode("primitiveFalloff")
        plugs = f"{falloff}.outputWeightFunction", "morph_BS.weightFunction[0]"
        cmds.connectAttr(*plugs)
        cmds.currentTime(6)
        plays = [self._height("base", vertex) for vertex in range(9)]
        self.assertNotEqual(plays, [5.0] * 9)
        (tween,) = animator.edit_weight_based([0.5])
        self.assertEqual([self._height(tween.mesh, v) for v in range(9)], [5.0] * 9)
        self.assertTrue(cmds.isConnected(*plugs))
        cmds.currentTime(6)
        self.assertEqual([self._height("base", v) for v in range(9)], plays)

    def test_a_painted_weight_that_is_locked_or_connected_is_held_too(self):
        """Maya sets none of them where one is, and no tween was made."""
        paints = (
            "morph_BS.weightList[0].weights",
            "morph_BS.inputTarget[0].baseWeights",
            "morph_BS.inputTarget[0].inputTargetGroup[0].targetWeights",
        )
        for plug in paints:
            with self.subTest(plug=plug):
                cmds.file(new=True, force=True)
                animator = self._animator()
                self._weighed(plug, *[0.5] * 9)
                cmds.setAttr(f"{plug}[1]", lock=True)
                driver = cmds.createNode("multiplyDivide")
                cmds.setAttr(f"{driver}.input1X", 0.25)
                cmds.connectAttr(f"{driver}.outputX", f"{plug}[2]")
                for whole in (False, True):
                    cmds.setAttr(plug, lock=whole)
                    (tween,) = animator.edit_weight_based([0.25 if whole else 0.5])
                    height = 2.5 if whole else 5.0
                    self.assertEqual(
                        [self._height(tween.mesh, v) for v in range(9)], [height] * 9
                    )
                    self.assertEqual(cmds.getAttr(plug, lock=True), whole)
                    cmds.setAttr(plug, lock=False)
                    locked = [cmds.getAttr(f"{plug}[{v}]", lock=True) for v in range(9)]
                    self.assertEqual(locked, [v == 1 for v in range(9)])
                    self.assertTrue(cmds.isConnected(f"{driver}.outputX", f"{plug}[2]"))
                    self.assertEqual(
                        [cmds.getAttr(f"{plug}[{v}]") for v in range(9)],
                        [0.5, 0.5, 0.25] + [0.5] * 6,
                    )

    def test_what_is_painted_is_as_it_was_where_a_tween_cannot_be_made(self):
        animator = self._animator()
        group = "morph_BS.inputTarget[0].inputTargetGroup[0].targetWeights"
        self._weighed(group, 0.25, 0.5, 0.75)
        cmds.setAttr(f"{group}[6]", 0.5)
        cmds.setAttr("morph_BS.envelope", 0.5)
        with mock.patch.object(animator.HOST, "_take_shape", side_effect=RuntimeError("no")):
            self.assertFalse(animator.edit_weight_based([0.5]))
        self.assertEqual(cmds.getAttr(group, multiIndices=True), [0, 1, 2, 6])
        held = [cmds.getAttr(f"{group}[{vertex}]") for vertex in (0, 1, 2, 6)]
        self.assertEqual(held, [0.25, 0.5, 0.75, 0.5])
        self.assertEqual(cmds.getAttr("morph_BS.envelope"), 0.5)

    # -- a weight that takes no keys, or takes them by another node -------------------
    def test_a_create_refused_by_a_locked_node_leaves_nothing_on_it(self):
        """A second target was on it, unkeyed, for the next Create to take for its own."""
        animator = self._animator()
        node = animator.blendshape
        target = cmds.duplicate("target", name="second")[0]
        before = cmds.getAttr(f"{node}.weight", multiIndices=True)
        cmds.lockNode(node, lock=True)
        other = BlendshapeAnimator()
        with self.assertLogs(other.logger, "ERROR") as said:
            self.assertFalse(other.create("base", target, 1, 51, "second"))
        self.assertIn(f"{node} is locked: unlock it first", str(said.output))
        self.assertEqual(cmds.getAttr(f"{node}.weight", multiIndices=True), before)
        cmds.lockNode(node, lock=False)
        self.assertTrue(other.create("base", target, 1, 51, "second"))
        self.assertEqual(
            cmds.getAttr(f"{node}.weight", multiIndices=True), [*before, before[-1] + 1]
        )

    def test_a_locked_weight_is_not_keyed_and_stays_locked(self):
        """Maya takes the keys of a locked weight away and sets none, and says neither."""
        animator = self._animator()
        cmds.setAttr("morph_BS.envelope", 0.5)
        for lock, unlock, named in (
            (lambda: cmds.setAttr("morph_BS.weight[0]", lock=True),
             lambda: cmds.setAttr("morph_BS.weight[0]", lock=False), "weight[0] is locked"),
            (lambda: cmds.lockNode("morph_BS", lock=True),
             lambda: cmds.lockNode("morph_BS", lock=False), "morph_BS is locked"),
        ):  # fmt: skip
            for keyed in (True, False):
                with self.subTest(named=named, keyed=keyed):
                    if not keyed:
                        cmds.cutKey("morph_BS.weight[0]", clear=True)
                    was = animator.frame_range()
                    lock()
                    with self.assertLogs(animator.logger, "ERROR") as said:
                        self.assertFalse(animator.create("base", "target", 1, 50, "morph"))
                    self.assertIn(named, said.output[-1])
                    self.assertEqual(animator.frame_range(), was)
                    if not keyed:
                        with self.assertLogs(animator.logger, "ERROR") as said:
                            self.assertFalse(animator.recover_animation())
                        self.assertIn(named, said.output[-1])
                        self.assertIsNone(animator.frame_range())
                    self.assertEqual(cmds.getAttr("morph_BS.envelope"), 0.5)
                    unlock()
                    self.assertTrue(animator.recover_animation())

    def test_a_create_refused_by_locked_weights_adds_no_target(self):
        animator = self._animator()
        target = cmds.duplicate("target", name="second")[0]
        cmds.setAttr("morph_BS.weight", lock=True)
        with self.assertLogs(animator.logger, "ERROR") as said:
            self.assertFalse(BlendshapeAnimator().create("base", target, 1, 51, "second"))
        self.assertIn("morph_BS.weight is locked: unlock it first", str(said.output))
        self.assertEqual(cmds.getAttr("morph_BS.weight", multiIndices=True), [0])

    def test_a_recover_gives_the_weight_back_as_the_node_had_it(self):
        """Its lock was gone, and so was what the whole node is weighed by."""
        self._animator()
        falloff = cmds.createNode("primitiveFalloff")
        cmds.connectAttr(f"{falloff}.outputWeightFunction", "morph_BS.weightFunction[0]")
        cmds.setAttr("morph_BS.envelope", 0.5)
        cmds.setAttr("morph_BS.weight[0]", lock=True)
        cmds.currentTime(6)
        plays = [self._height("base", vertex) for vertex in range(9)]
        recovered = BlendshapeAnimator.recover_setup("base", "target")
        self.assertTrue(cmds.getAttr("morph_BS.weight[0]", lock=True))
        self.assertEqual(recovered.frame_range(), (1, 11))
        self.assertEqual([self._height("base", v) for v in range(9)], plays)
        cmds.setKeyframe("morph_BS.envelope", value=0.25, time=1)
        cmds.setKeyframe("morph_BS.envelope", value=0.75, time=11)
        cmds.currentTime(1)
        cmds.currentTime(6)
        plays = [self._height("base", vertex) for vertex in range(9)]
        self.assertIsNotNone(BlendshapeAnimator.recover_setup("base", "target"))
        cmds.currentTime(1)
        cmds.currentTime(6)
        self.assertEqual([self._height("base", v) for v in range(9)], plays)

    def test_a_create_leaves_the_envelope_and_says_what_it_does(self):
        self._animator()
        cmds.setAttr("morph_BS.envelope", 0.5)
        animator = BlendshapeAnimator()
        with self.assertLogs(animator.HOST.logger, "WARNING") as said:
            self.assertTrue(animator.create("base", "target", 1, 21, "morph"))
        self.assertIn("envelope is 0.5", str(said.output))
        self.assertEqual(cmds.getAttr("morph_BS.envelope"), 0.5)
        self.assertEqual(animator.frame_range(), (1, 21))

    def test_the_keys_of_a_muted_weight_are_its_own(self):
        animator = self._animator()
        plug = "morph_BS.weight[0]"
        cmds.mute(plug)
        self.assertEqual(animator.frame_range(), (1, 11))
        self.assertTrue(animator.recover_animation())
        with self.assertLogs(animator.logger, "ERROR") as said:
            self.assertFalse(animator.create("base", "target", 1, 50, "morph"))
        self.assertIn("is muted: unmute it first", said.output[-1])
        self.assertTrue(cmds.mute(plug, query=True))
        self.assertEqual(animator.frame_range(), (1, 11))
        cmds.mute(plug, disable=True)
        self.assertTrue(animator.create("base", "target", 1, 50, "morph"))
        self.assertEqual(animator.frame_range(), (1, 50))

    def test_a_weight_in_a_character_set_is_keyed_there(self):
        for nested in (False, True):
            with self.subTest(nested=nested):
                cmds.file(new=True, force=True)
                animator = self._animator()
                cmds.character("morph_BS.weight[0]", name="hero")
                if nested:
                    cmds.character("hero", name="all")
                self.assertEqual(animator.frame_range(), (1, 11))
                self.assertTrue(animator.create("base", "target", 1, 21, "morph"))
                self.assertEqual(animator.frame_range(), (1, 21))
                cmds.cutKey("morph_BS.weight[0]", clear=True)
                self.assertTrue(animator.recover_animation())
                self.assertIsNotNone(animator.frame_range())
                again = BlendshapeAnimator.recover_setup("base", "target")
                self.assertEqual(again.frame_range(), animator.frame_range())
                self.assertEqual(cmds.character("hero", query=True), ["morph_BS.target"])
                self.assertEqual(
                    cmds.nodeType(cmds.listConnections("morph_BS.weight[0]", destination=False)[0]),
                    "character",
                )

    # -- what an export leaves as it was ------------------------------------------------
    def test_a_finalize_sets_no_key_with_auto_key_on(self):
        """Maya's bake keys a weight that was set at this frame, as making a tween does."""
        animator = self._animator()
        cmds.currentTime(4)
        animator.edit_weight_based([0.5])
        cmds.polySmooth("base")
        self.addCleanup(cmds.autoKeyframe, state=cmds.autoKeyframe(query=True, state=True))
        cmds.autoKeyframe(state=True)
        self.assertTrue(animator.finalize_for_export())
        self.assertEqual(cmds.keyframe("morph_BS.weight[0]", query=True), [1.0, 11.0])
        self.assertTrue(cmds.autoKeyframe(query=True, state=True))

    def test_a_finalize_leaves_the_selection(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        cmds.parent(self._grid("mine"), tween.mesh)
        cmds.polySmooth("base")
        self._grid("other")
        cmds.select("other.f[0:2]", replace=True)
        self.assertTrue(animator.finalize_for_export())
        self.assertEqual(cmds.ls(selection=True), ["other.f[0:2]"])
        for step in (cmds.undo, cmds.redo):
            step()
            self.assertEqual(cmds.ls(selection=True), ["other.f[0:2]"])

    def test_a_tween_that_cannot_be_deleted_is_named_as_in_view(self):
        animator = self._animator()
        (tween, other) = animator.edit_weight_based([0.5, 0.75])
        cmds.lockNode(tween.mesh, lock=True)
        name = tween.mesh
        with self.assertLogs(animator.logger, "WARNING") as said:
            self.assertTrue(animator.finalize_for_export())
        self.assertFalse(cmds.objExists(other.mesh or "morph_ib_w750"))
        self.assertEqual(animator.left_in_view, [name])
        self.assertIn(f"Still in view: {name}", str(said.output))

    # -- which tweens a setup has ---------------------------------------------------------
    def test_a_tween_is_in_the_morph_while_the_node_reads_it(self):
        animator = self._animator()
        (tween, other) = animator.edit_weight_based([0.5, 0.75])
        self.assertEqual(animator.in_morph([tween, other]), [True, True])
        self._raise(tween.mesh, 3)  # Maya has it as it is made
        self.assertEqual(animator.in_morph([tween]), [True])
        cmds.polySubdivideEdge(f"{tween.mesh}.e[0]", divisions=1)
        self.assertEqual(animator.in_morph([tween, other]), [False, True])
        cmds.disconnectAttr(
            f"{other.mesh}.worldMesh[0]",
            "morph_BS.inputTarget[0].inputTargetGroup[0].inputTargetItem[5750].inputGeomTarget",
        )
        self.assertEqual(animator.in_morph([other]), [False])

    def test_a_mesh_worked_on_is_told_by_its_vertices_too(self):
        """As a person sculpts one: with its vertices selected, not the mesh."""
        animator = self._animator()
        (tween, other) = animator.edit_weight_based([0.5, 0.75])
        for picked in (tween.mesh, f"{tween.mesh}.vtx[0:3]"):
            cmds.select([picked, "base"])
            self.assertEqual(sorted(animator.worked_on()), ["base", tween.mesh], picked)

    def test_a_copy_of_a_tween_of_a_renamed_node_is_still_its_own(self):
        animator = self._animator()
        (tween,) = animator.edit_weight_based([0.5])
        copy = cmds.duplicate(tween.mesh, name="copy")[0]
        cmds.rename("morph_BS", "smile_BS")
        again = BlendshapeAnimator.from_existing("base")
        self.assertEqual(sorted(t.mesh for t, _ in again.tween_topology()[1]), [copy, tween.mesh])

    def test_a_tween_no_node_is_told_by_is_named_and_stays(self):
        """Its node was renamed and no tween that is connected says what it was called."""
        animator = self._animator()
        (tween, other) = animator.edit_weight_based([0.5, 0.75])
        self._raise(tween.mesh, 3)
        cmds.duplicate(tween.mesh, name="copy")
        gone = [tween.mesh, other.mesh]
        cmds.delete(gone)
        cmds.rename("morph_BS", "smile_BS")
        again = BlendshapeAnimator.from_existing("base")
        with self.assertLogs(again.logger, "ERROR") as said:
            self.assertFalse(again.finalize_for_export())
        self.assertIn("copy", str(said.output))
        self.assertIn("morph_BS", str(said.output))
        self.assertTrue(cmds.objExists("copy"))
        cmds.rename("smile_BS", "morph_BS")
        again = BlendshapeAnimator.from_existing("base")
        self.assertEqual([t.mesh for t, _ in again.tween_topology()[1]], ["copy"])

    def test_the_tweens_of_another_node_are_no_strays(self):
        animator = self._animator()
        self._animator("base2", "target2", name="other")
        animator.edit_weight_based([0.5])
        cmds.duplicate("morph_ib_w500", name="copy")
        cmds.rename("morph_BS", "smile_BS")
        other = BlendshapeAnimator.from_existing("base2")
        self.assertTrue(other.finalize_for_export())

    def test_a_base_called_as_another_was_has_none_of_its_tweens(self):
        """The copy says the name the first base had, and the node that is still there."""
        first = self._animator()
        first.edit_weight_based([0.5])
        cmds.duplicate("morph_ib_w500", name="copy")
        cmds.rename("base", "old")
        second = self._animator("base", "target2", name="other")
        self.assertEqual(second.tween_topology()[1], [])
        self.assertTrue(second.finalize_for_export())
        self.assertEqual(
            sorted(t.mesh for t, _ in first.tween_topology()[1]), ["copy", "morph_ib_w500"]
        )

    def test_a_copy_of_a_tween_keeps_its_setup_through_an_import(self):
        """A file that comes in under a namespace has the names in its tags without one."""
        self._animator().edit_weight_based([0.5])
        cmds.duplicate("morph_ib_w500", name="copy")
        path = self.temp_path("blendshape_import.ma")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii")
        cmds.file(new=True, force=True)
        self._animator()  # another of the same names
        for space in ("hero", "villain"):
            cmds.file(path, i=True, namespace=space)
            loaded = BlendshapeAnimator.from_existing(f"{space}:base")
            self.assertEqual(
                sorted(t.mesh for t, _ in loaded.tween_topology()[1]),
                [f"{space}:copy", f"{space}:morph_ib_w500"],
            )
        plain = BlendshapeAnimator.from_existing("base")
        self.assertEqual(plain.tween_topology()[1], [])
        cmds.rename("villain:morph_BS", "villain:smile_BS")
        cmds.delete("villain:morph_ib_w500")
        self.assertTrue(plain.finalize_for_export())
        self.assertFalse(BlendshapeAnimator.from_existing("villain:base").finalize_for_export())
        self.assertTrue(cmds.objExists("villain:copy"))

    # -- keys on animation layers ---------------------------------------------------
    def test_keys_on_an_animation_layer_are_the_morphs(self):
        for base_layer in (True, False):
            with self.subTest(base_layer=base_layer):
                cmds.file(new=True, force=True)
                animator = self._animator()
                plug = f"{animator.blendshape}.weight[0]"
                if not base_layer:
                    cmds.cutKey(plug, clear=True)
                cmds.animLayer(cmds.animLayer("L"), edit=True, attribute=plug)
                for frame, value in ((3, 0), (21, 1)):
                    cmds.setKeyframe(plug, time=frame, value=value, animLayer="L")
                self.assertEqual(
                    animator.frame_range(), (1, 21) if base_layer else (3, 21)
                )
                curves = cmds.ls(type="animCurve")
                self.assertTrue(animator.recover_animation())
                self.assertEqual(cmds.ls(type="animCurve"), curves)
                self.assertIsNone(BlendshapeAnimator.recover_setup("base", "target"))
                self.assertEqual(cmds.ls(type="animCurve"), curves)
                self.assertEqual(cmds.ls(type="blendShape"), ["morph_BS"])

                times = [cmds.keyframe(curve, query=True) for curve in curves]
                with self.assertLogs(animator.logger, "ERROR") as said:
                    self.assertFalse(animator.create("base", "target", 1, 50, "morph"))
                self.assertIn("animation layers", said.output[-1])
                self.assertEqual(cmds.ls(type="animCurve"), curves)
                self.assertEqual([cmds.keyframe(c, query=True) for c in curves], times)
                self.assertTrue(animator.has_setup())

    def test_what_drives_the_weight_is_not_keyed_over(self):
        """A driver is a person's rig: neither a recover nor a create takes its place."""

        def driven_key(plug, driver):
            for value in (0, 1):
                cmds.setDrivenKeyframe(
                    plug, currentDriver=driver, driverValue=value, value=value
                )

        def connection(plug, driver):
            cmds.connectAttr(driver, plug)

        def expression(plug, driver):
            cmds.expression(string=f"{plug} = {driver};", name="says")

        def own_clock(plug, driver):  # keys on time, read at another's
            for frame, value in ((0, 0), (1, 1)):
                cmds.setKeyframe(plug, time=frame, value=value)
            (curve,) = cmds.listConnections(plug, source=True, destination=False)
            cmds.connectAttr(driver, f"{curve}.input")

        for drive, named, moved in (
            (driven_key, "control.translateX", 5.0),
            (connection, "control.translateX", 5.0),
            (expression, "says", 5.0),
            (own_clock, "control.translateX", None),
        ):
            with self.subTest(drive=drive.__name__):
                cmds.file(new=True, force=True)
                animator = self._animator()
                plug = f"{animator.blendshape}.weight[0]"
                cmds.cutKey(plug, clear=True)
                cmds.spaceLocator(name="control")
                drive(plug, "control.translateX")
                cmds.setAttr(f"{animator.blendshape}.envelope", 0.5)

                def scene():
                    cmds.setAttr("control.translateX", 0.5)
                    source = cmds.connectionInfo(plug, sourceFromDestination=True)
                    return sorted(cmds.ls()), source, self._height("base")

                was = scene()
                if moved is not None:
                    self.assertEqual(was[2], moved / 2)  # half the envelope
                for act in (
                    animator.recover_animation,
                    lambda: animator.create("base", "target", 1, 50, "morph"),
                    lambda: BlendshapeAnimator.recover_setup("base", "target"),
                ):
                    with mock.patch.object(animator.logger, "error") as said, \
                            mock.patch.object(Recovery.logger, "error") as told:  # fmt: skip
                        self.assertFalse(act())
                    self.assertIn(named, str(said.call_args_list + told.call_args_list))
                    self.assertEqual(scene(), was)

    def test_what_drives_the_weight_is_not_its_keys(self):
        animator = self._animator()
        plug = f"{animator.blendshape}.weight[0]"
        cmds.cutKey(plug, clear=True)
        control = cmds.spaceLocator()[0]
        for value in (0, 1):
            cmds.setDrivenKeyframe(
                plug, currentDriver=f"{control}.translateX", driverValue=value, value=value
            )
        self.assertIsNone(animator.frame_range())

    def test_a_curve_wired_to_the_scenes_time_holds_keys_as_any(self):
        animator = self._animator()
        (curve,) = cmds.listConnections(f"{animator.blendshape}.weight[0]", source=True)
        cmds.connectAttr("time1.outTime", f"{curve}.input")
        self.assertEqual(animator.frame_range(), (1, 11))
        self.assertTrue(animator.create("base", "target", 1, 50, "morph"))
        self.assertEqual(animator.frame_range(), (1, 50))

    def test_a_tween_beside_a_taken_weight_remembers_the_frame_it_got(self):
        animator = self._animator()
        tweens = animator.edit_frame_based([3, 9, 9])
        self.assertEqual(sorted(t.target_frame for t in tweens), [3, 9, 9])
        self.assertAlmostEqual(cmds.getAttr(f"{tweens[-1].mesh}.targetFrame"), 9.01)
        animator.delete_tweens([tweens[1]])
        cmds.cutKey(f"{animator.blendshape}.weight[0]", clear=True)
        self.assertEqual(animator.remembered_range(), (1, 11, 0))


class TestPanelApi(MayaTkTestCase):
    """What tentacle's shared Blendshape Animator panel reads through mtk:
    ``has_setup``, ``selected_base``, ``tween_topology``, ``apply_tweens``,
    ``delete_tweens``, ``select_tweens`` and ``TWEEN_GROUP``. The panel itself
    is tentacle's ``tests/test_blendshape_animator_panel.py``."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _init_maya_standalone()

    def _animator(self):
        base = cmds.polySphere(name="pa_base")[0]
        target = cmds.polySphere(name="pa_target")[0]
        cmds.move(2, 0, 0, target)
        animator = BlendshapeAnimator()
        ok = animator.create(
            base_mesh=base,
            target_mesh=target,
            start_frame=1,
            end_frame=10,
            name="pa",
            test_setup=False,
        )
        self.assertTrue(ok, "setup precondition failed")
        return animator

    def test_has_setup_follows_the_bound_nodes(self):
        self.assertFalse(BlendshapeAnimator().has_setup())
        animator = self._animator()
        self.assertTrue(animator.has_setup())
        cmds.delete(animator.blendshape)
        self.assertFalse(animator.has_setup())

    def test_selected_base_skips_tween_meshes(self):
        animator = self._animator()
        tween = animator.edit_weight_based(weights=[0.5])[0]
        cmds.select(tween.mesh)
        self.assertIsNone(BlendshapeAnimator.selected_base())
        cmds.select(tween.mesh, animator.base_mesh)
        self.assertEqual(BlendshapeAnimator.selected_base(), animator.base_mesh)
        cmds.select(f"{animator.base_mesh}.vtx[0:3]")  # its vertices stand for it
        self.assertEqual(BlendshapeAnimator.selected_base(), animator.base_mesh)
        cmds.select(clear=True)
        self.assertIsNone(BlendshapeAnimator.selected_base())

    def test_tween_topology_reports_each_tweens_vertex_count(self):
        self.assertEqual(BlendshapeAnimator().tween_topology(), (None, []))
        animator = self._animator()
        animator.edit_weight_based(weights=[0.25, 0.75])
        base_count, rows = animator.tween_topology()
        self.assertEqual(base_count, cmds.polyEvaluate(animator.base_mesh, vertex=True))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(count == base_count for _, count in rows))

    def test_apply_reports_each_tween_and_delete_is_one_undo_step(self):
        cmds.undoInfo(state=True, infinity=True)
        animator = self._animator()
        tweens = animator.edit_weight_based(weights=[0.5])
        results = animator.apply_tweens(tweens)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][1].value, "applied")

        mesh = tweens[0].mesh
        self.assertEqual(animator.delete_tweens(tweens), [mesh])
        self.assertFalse(cmds.objExists(mesh))
        self.assertFalse(cmds.objExists(BlendshapeAnimator.TWEEN_GROUP))  # left empty
        cmds.undo()
        self.assertTrue(cmds.objExists(mesh), "one undo brings the tween back")

    def test_select_tweens_selects_the_live_meshes(self):
        animator = self._animator()
        tweens = animator.edit_weight_based(weights=[0.25, 0.75])
        selected = BlendshapeAnimator.select_tweens(tweens)
        self.assertEqual(len(selected), 2)
        self.assertEqual(
            sorted(cmds.ls(selection=True, long=True)),
            sorted(cmds.ls(selected, long=True)),
        )


if __name__ == "__main__":
    unittest.main()
