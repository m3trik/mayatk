# !/usr/bin/python
# coding=utf-8
"""Tests for edit_utils/duplicate_radial.py — the regroup-on-commit flow.

``DuplicateRadial.regroup_copies`` is the panel Preview's ``finalize_func``:
it must regroup the committed copies under a fresh ``*_array`` group. It was
a silent no-op in every mode: ``duplicate_radial`` returned names that went
stale the moment ``_finalize_output`` grouped the copies (pre-group ``|name``
world paths) or the suffix pass renamed them (return value dropped), so the
``objExists`` guard always tripped. Fixing the staleness alone would have
exposed a worse defect in the old loop — it deleted the SHARED radial group
while sibling copies were still parented under it.
"""

import unittest

from base_test import MayaTkTestCase

import maya.cmds as cmds
from mayatk.edit_utils.duplicate_radial import DuplicateRadial


class TestRegroupCopies(MayaTkTestCase):
    def _duplicate_and_regroup(self, suffix):
        cube = cmds.polyCube(name="radSrc")[0]
        mapping = DuplicateRadial.duplicate_radial([cube], num_copies=4, suffix=suffix)
        DuplicateRadial.regroup_copies(mapping)
        return [c for lst in mapping.values() for c in lst]

    def _assert_regrouped(self, copies):
        # (The mapping entries themselves may legitimately change paths
        # during the regroup — the contract is the OUTCOME below, which can
        # only happen if the mapping was live when regroup_copies ran.)
        # All copies live under one fresh *_array group…
        arrays = [
            t for t in cmds.ls(type="transform") if t.split("|")[-1].endswith("_array")
        ]
        self.assertEqual(len(arrays), 1, f"expected one _array group, got {arrays}")
        children = cmds.listRelatives(arrays[0], children=True) or []
        self.assertEqual(len(children), len(copies), "every copy must be regrouped")
        # …no copy was destroyed (the old loop deleted the shared group while
        # sibling copies were still inside)…
        meshes = cmds.listRelatives(arrays[0], allDescendents=True, type="mesh") or []
        self.assertEqual(len(meshes), len(copies), "every copy's mesh must survive")
        # …and the shared radial group is gone.
        self.assertFalse(
            cmds.ls("*radialGroup*"), "shared radial group must be deleted"
        )

    def test_regroup_after_suffixed_duplicate(self):
        self._assert_regrouped(self._duplicate_and_regroup(suffix=True))

    def test_regroup_after_plain_duplicate(self):
        self._assert_regrouped(self._duplicate_and_regroup(suffix=False))


class TestTheSource(MayaTkTestCase):
    """The source is the pattern's first position."""

    def test_a_locked_one_stays_as_it_is(self):
        """Bug: Maya gives a locked transform the part of a matrix its free channels take, so a mirrored
        source, or a bound mesh, was left leaning. Fixed: 2026-12-23"""
        cube = cmds.polyCube(name="radSrc")[0]
        cmds.xform(cube, translation=(3, 1, 2), rotation=(20, 30, 40), scale=(-1, 2, 1))
        for channel in ("tx", "ty", "tz", "rx"):
            cmds.setAttr(f"{cube}.{channel}", lock=True)
        stood = cmds.xform(cube, query=True, worldSpace=True, matrix=True)
        DuplicateRadial.duplicate_radial([cube], num_copies=3)
        for was, now in zip(stood, cmds.xform(cube, query=True, worldSpace=True, matrix=True)):
            self.assertAlmostEqual(was, now, places=6)

    def test_a_locked_one_leaves_the_pattern_as_it_is(self):
        """Bug: the copies had its locks, so in a group scaled unevenly each came to stand elsewhere, and the
        source with them. Fixed: 2026-12-23"""
        stand = []
        for lock in (False, True):
            cube = cmds.polyCube(name="radSrc")[0]
            cmds.xform(cube, translation=(3, 1, 2), rotation=(20, 30, 40), scale=(-1, 2, 1))
            cube = cmds.parent(cube, cmds.group(empty=True))[0]
            cmds.setAttr(f"{cmds.listRelatives(cube, parent=True)[0]}.scale", 1, 2, 1)
            for channel in ("tx", "ty", "tz", "rx"):
                cmds.setAttr(f"{cube}.{channel}", lock=lock)
            copies = DuplicateRadial.duplicate_radial([cube], num_copies=3)
            nodes = [cube, *next(iter(copies.values()))]
            stand.append([cmds.xform(node, query=True, worldSpace=True, matrix=True) for node in nodes])
            cmds.delete(cmds.ls("*radSrc*", type="transform"))
        for free, locked in zip(*stand):
            for a, b in zip(free, locked):
                self.assertAlmostEqual(a, b, places=6)

    def test_a_locked_locator(self):
        """Bug: a locator's locks were read off what is under it, so its copies kept them and all sat on it."""
        for name, locks in (("axes", ("tx", "tz", "ry")), ("whole", ("translate", "rotate"))):
            with self.subTest(name):
                locator = cmds.spaceLocator(name=f"radLoc_{name}")[0]
                cmds.xform(locator, translation=(3, 1, 0))
                for channel in locks:
                    cmds.setAttr(f"{locator}.{channel}", lock=True)
                copies = next(iter(DuplicateRadial.duplicate_radial([locator], num_copies=4, pivot=(0, 0, 0)).values()))
                spots = [cmds.xform(n, query=True, worldSpace=True, rotatePivot=True) for n in (locator, *copies)]
                self.assertEqual(4, len({tuple(round(v, 3) for v in spot) for spot in spots}))
                self.assertTrue(all(cmds.getAttr(f"{locator}.{channel}", lock=True) for channel in locks))

    def test_it_is_redone_beneath_a_turned_parent(self):
        """Maya redoes ``xform -worldSpace -matrix`` as if nothing stood above
        the node. Fixed: 2026-12-24"""
        (cube,) = self.beneath_a_turned_parent(cmds.polyCube(name="radSrc")[0])
        self.assertRedone(
            lambda: DuplicateRadial.duplicate_radial([cube], num_copies=3, start_angle=30, end_angle=90)
        )

    def test_one_that_something_holds_stays_and_a_copy_takes_its_place(self):
        """Bug: a locked source was moved all the same, and a keyed or constrained one was back where it
        stood at the next frame, which left the pattern a gap. Fixed: 2026-12-24"""

        def locked(cube):
            cmds.setAttr(f"{cube}.rotateY", lock=True)

        def keyed(cube):
            for frame, value in ((1, 0), (10, 5)):
                cmds.setKeyframe(cube, attribute="translateX", time=frame, value=value)

        def constrained(cube):
            cmds.pointConstraint(cmds.spaceLocator()[0], cube, maintainOffset=True)

        for hold, made in ((None, 2), (locked, 3), (keyed, 3), (constrained, 3)):
            with self.subTest(hold and hold.__name__):
                cmds.file(new=True, force=True)
                cube = cmds.polyCube(name="radSrc")[0]
                cmds.move(3, 0, 0, cube)
                if hold:
                    hold(cube)
                stood = cmds.xform(cube, query=True, worldSpace=True, matrix=True)
                copies = next(
                    iter(
                        DuplicateRadial.duplicate_radial(
                            [cube], num_copies=3, start_angle=30, end_angle=90, pivot="world"
                        ).values()
                    )
                )
                self.assertEqual(made, len(copies))
                now = cmds.xform(cube, query=True, worldSpace=True, matrix=True)
                self.assertEqual(bool(hold), max(abs(a - b) for a, b in zip(stood, now)) < 1e-6)

    def test_the_suffix_letters_run_from_the_source(self):
        """Bug: they ran from the first copy, so the one on the source's other side came last."""
        cube = cmds.polyCube(name="radSrc")[0]
        cmds.move(5, 0, 0, cube)
        copies = next(iter(DuplicateRadial.duplicate_radial([cube], num_copies=6, pivot="world").values()))
        at = {n: cmds.xform(n, query=True, worldSpace=True, rotatePivot=True) for n in (cube, *copies)}
        away = [round(sum((a - b) ** 2 for a, b in zip(at[n], at[cube])), 3) for n in sorted(copies)]
        self.assertEqual(sorted(away), away)


if __name__ == "__main__":
    unittest.main()
