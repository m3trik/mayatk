# !/usr/bin/python
# coding=utf-8
"""``mayatk.Trial``: its scenes hold what they claim, a tool broken on purpose is caught, and the
standing list (``trials.py``) holds.

``TRIAL_TOOLS`` (tool names, commas between) limits the list to them; ``TRIAL_REPORT`` names a file each
report is added to. ``affected_tests.py`` sets both.
"""

import itertools
import os
import unittest
from unittest import mock

import maya.api.OpenMaya as om
import maya.cmds as cmds

import mayatk as mtk
import pythontk as ptk
from base_test import MayaTkTestCase
from mayatk.testing.trial_host import MayaTrialHost


#: What proves the trial itself is no part of asking it of one tool.
whole = unittest.skipIf(os.environ.get("TRIAL_TOOLS"), "one tool's trial is asked")


@whole
class TestTheScenes(MayaTkTestCase):
    """Each scene, read back with Maya's own commands, holds the conditions it claims."""

    @staticmethod
    def _transform(box):
        parent = cmds.listRelatives(box, parent=True, fullPath=True)
        turned = parent and cmds.getAttr(f"{parent[0]}.scaleX") == 2
        scale = cmds.getAttr(f"{box}.scale")[0]
        own = (
            ("frozen", abs(cmds.getAttr(f"{box}.rotateX")) < 1e-6),
            ("mirrored", scale[0] < 0),
            ("uneven", scale[1] == 2),
            ("pivot off", any(cmds.getAttr(f"{box}.rotatePivot")[0])),
        )
        leaf = box.rpartition("|")[2]
        name = "namespace" if ":" in leaf else "digits" if leaf == "box1" else "unique"
        return {
            "parent": "uneven group" if turned else "group" if parent else "none",
            "own": next((kind for kind, held in own if held), "plain"),
            "name": "same name" if len(cmds.ls("box")) > 1 else name,
        }

    @staticmethod
    def _mesh(box):
        shapes = cmds.listRelatives(box, shapes=True, noIntermediate=True, fullPath=True)
        mesh = om.MFnMesh(om.MGlobal.getSelectionListByName(shapes[0]).getDagPath(0))
        points = mesh.getPoints()
        kinds = (
            ("no uvs", not mesh.numUVs()),
            ("two uv sets", len(mesh.getUVSetNames()) == 2),
            ("locked normals", mesh.isNormalLocked(mesh.getNormalIds()[1][0])),
            ("degenerate", points[1].distanceTo(points[2]) < 1e-6),
            ("ngon and hole", max(mesh.getVertices()[0]) > 4 and any(map(mesh.onBoundary, range(mesh.numPolygons)))),
        )
        history = {cmds.nodeType(node) for node in cmds.listHistory(shapes[0])}
        made = {"skinCluster": "skin", "blendShape": "blend shape", "polyCube": "live"}
        shared = len(cmds.ls(shapes[0], allPaths=True)) > 1
        return {
            "data": "two shapes" if len(shapes) == 2 else "instance" if shared else "own",
            "mesh": next((kind for kind, held in kinds if held), "cube"),
            "shading": "per face" if len(set(cmds.listConnections(shapes[0], type="shadingEngine"))) > 1 else "one",
            "history": next((kind for node, kind in made.items() if node in history), "none"),
        }

    @staticmethod
    def _around(box, given):
        drivers = {cmds.nodeType(n) for n in cmds.listConnections(box, source=True, destination=False) or []}
        layered = "displayLayer" in {cmds.nodeType(n) for n in cmds.listConnections(f"{box}.drawOverride") or []}
        held = (
            ("constrained", "pointConstraint" in drivers),
            ("keyed", "animCurveTL" in drivers and cmds.listConnections("fellow.translateX", type="animCurveTL")),
            ("turning", "animCurveTA" in drivers and cmds.listConnections("fellow.rotateY", type="animCurveTA")),
            ("locked", cmds.getAttr(f"{box}.rotateX", lock=True)),
        )
        kid = cmds.listRelatives("kid", shapes=True, fullPath=True) if cmds.objExists("kid") else None
        if kid and not kid[0].startswith(f"{box}|"):
            raise AssertionError(f"{kid[0]} is not {box}'s child")
        return {
            "held": next((kind for kind, holds in held if holds), "free"),
            "shown": "layer" if layered else "yes" if cmds.getAttr(f"{box}.visibility") else "hidden",
            "child": cmds.nodeType(kid[0]) if kid else "none",
            "unit": cmds.currentUnit(q=True, linear=True),
            "up": cmds.upAxis(q=True, axis=True),
            "time": str(int(cmds.currentTime(q=True))),
            "autokey": "on" if cmds.autoKeyframe(q=True, state=True) else "off",
            "count": "two" if len(given) == 2 else "one",
        }

    def test_each_holds_its_conditions(self):
        for scene in mtk.Trial.scenes():
            given = mtk.Trial.scene(**scene)
            box = given[0]
            found = {**self._transform(box), **self._mesh(box), **self._around(box, given)}
            if scene["history"] == "skin" and scene["held"] == "free":
                found["held"] = "free"  # a skin locks its mesh's channels itself
            self.assertEqual(found, scene)

    def test_every_two_conditions_that_can_meet_do(self):
        scenes = mtk.Trial.scenes()
        held = {pair for scene in scenes for pair in itertools.combinations(scene.items(), 2)}
        apart = [pair for pair, _ in MayaTrialHost.IMPOSSIBLE]
        for (a, some), (b, others) in itertools.combinations(MayaTrialHost.CONDITIONS.items(), 2):
            for x, y in itertools.product(some, others):
                if {a: x, b: y} not in apart:
                    self.assertIn(((a, x), (b, y)), held)

    def test_the_ones_beside_the_pairs(self):
        self.assertEqual(mtk.Trial.scene(given="nothing"), [])
        self.assertIn(".f[", mtk.Trial.scene(given="faces")[0])
        self.assertEqual(cmds.nodeType(mtk.Trial.scene(given="a shape")[0]), "mesh")
        self.assertFalse(cmds.listRelatives(mtk.Trial.scene(given="a group")[0], shapes=True))
        self.assertTrue(cmds.listRelatives(mtk.Trial.scene(given="a camera too")[1], type="camera"))
        self.assertFalse(cmds.objExists(mtk.Trial.scene(given="a name that is gone")[0]))
        self.assertGreater(cmds.polyEvaluate(mtk.Trial.scene(mesh="dense")[0], face=True), 20000)
        self.assertTrue(cmds.referenceQuery(mtk.Trial.scene(file="referenced")[0], isNodeReferenced=True))
        box = mtk.Trial.scene(motion="animation layer")[0]
        self.assertIn(box.strip("|") + ".translateY", cmds.animLayer("layer", q=True, attribute=True))
        hold = cmds.listRelatives(mtk.Trial.scene(motion="IK switch")[0], type="parentConstraint")[0]
        self.assertEqual(cmds.ikHandle("foot", q=True, startJoint=True), "ik0")
        weights = [f"{hold}.{alias}" for alias in cmds.parentConstraint(hold, q=True, weightAliasList=True)]
        self.assertEqual([[cmds.getAttr(plug, time=time) for plug in weights] for time in (4, 7)], [[1, 0], [0, 1]])


@whole
class TestTheTrial(MayaTkTestCase):
    """A tool broken on purpose is caught with its cause; one that does nothing is not."""

    @staticmethod
    def _raises(objects):
        for obj in objects:
            cmds.xform(obj.rpartition("|")[2], q=True, matrix=True)

    @staticmethod
    def _moves_another(objects):
        cmds.move(1, 0, 0, "bystander", relative=True)

    @staticmethod
    def _bends(objects):
        for obj in cmds.ls(objects, transforms=True):
            if cmds.listRelatives(obj, shapes=True, type="mesh"):
                cmds.move(0, 1, 0, f"{obj}.vtx[3]", relative=True)

    @staticmethod
    def _writes_over_keys(objects):
        """Its points stay where they are while its place moves, and its keys keep the old one."""
        for obj in cmds.ls(objects, transforms=True):
            cmds.move(1, 0, 0, obj, relative=True, preserveGeometryPosition=True, preserveChildPosition=True)

    @staticmethod
    def _plays_late(objects):
        for obj in cmds.ls(objects, transforms=True):
            cmds.keyframe(obj, edit=True, relative=True, timeChange=1)

    @staticmethod
    def _escapes_undo(objects):
        cmds.undoInfo(stateWithoutFlush=False)
        cmds.setAttr("bystander.visibility", not cmds.getAttr("bystander.visibility"))
        cmds.undoInfo(stateWithoutFlush=True)

    @staticmethod
    def _reads_the_unit_wrong(objects):
        for obj in cmds.ls(objects, transforms=True, long=True):
            matrix = om.MGlobal.getSelectionListByName(obj).getDagPath(0).inclusiveMatrix()
            cmds.spaceLocator(position=(matrix[12] + 1, matrix[13], matrix[14]))
            cmds.xform(cmds.polyCube()[0], translation=(matrix[12] + 1, matrix[13], matrix[14]))

    def test_each_question_catches_its_fault(self):
        broken = {
            self._raises: ("trial.raised", "name=same name"),
            self._moves_another: ("trial.others", "a plain scene"),
            self._bends: ("trial.shape", "a plain scene"),
            self._writes_over_keys: ("trial.shape", "held=keyed"),
            self._plays_late: ("trial.motion", "held=keyed"),
            self._escapes_undo: ("trial.undo", "a plain scene"),
            self._reads_the_unit_wrong: ("trial.alike", "unit=m"),
        }
        trials = [mtk.Trial(tool, keeps=["shape", "motion"]) for tool in broken]
        reports = mtk.Trial.run_all([*trials, mtk.Trial(lambda objects: None, keeps=["shape", "motion"])])
        for report, expected in zip(reports, broken.values()):
            with self.subTest(tool=report.name):
                self.assertTrue([i for i in report.issues if (i.code, i.location) == expected], f"\n{report}")
        self.assertEqual(reports[-1].issues, [])

    def test_a_person_s_scene_is_refused_and_stays(self):
        """The refusal itself started a new scene on its way out.
        Fixed: 2026-12-23
        """
        for saved in (False, True):
            cmds.file(new=True, force=True)
            cmds.polyCube(name="work")
            if saved:
                path = ptk.TempArtifacts("mayatk_trial", policy="session").path(extension=".ma")
                cmds.file(rename=path.replace("\\", "/"))
                cmds.file(save=True, type="mayaAscii")
            with mock.patch.object(cmds, "about", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "holds work"):
                    mtk.Trial(lambda objects: None).run()
            self.assertTrue(cmds.objExists("work"), f"saved: {saved}")

    def test_work_done_in_a_sample_scene_is_kept(self):
        """The scene was offered to work in, and the next one threw that work away.
        Fixed: 2026-12-24
        """
        cmds.file(new=True, force=True)
        with mock.patch.object(cmds, "about", return_value=False):
            mtk.Trial.scene()
            mtk.Trial.scene(history="skin")  # nothing was done in the one before
            cmds.polyCube(name="work")
            for start in (mtk.Trial.scene, mtk.Trial(lambda objects: None).run):
                with self.assertRaisesRegex(RuntimeError, "holds work"):
                    start()
            self.assertTrue(cmds.objExists("work"))

    def test_a_tool_that_leaves_two_steps_is_told(self):
        """The trial made one step of every tool, which no panel does.
        Fixed: 2026-12-24
        """

        def two(objects):
            cmds.move(1, 0, 0, objects, relative=True)
            cmds.move(0, 1, 0, objects, relative=True)

        @mtk.CoreUtils.undoable
        def one(objects):
            two(objects)

        with mock.patch.object(MayaTrialHost, "CONDITIONS", {k: v[:1] for k, v in MayaTrialHost.CONDITIONS.items()}):
            with mock.patch.multiple(MayaTrialHost, ALONE={}, NEUTRAL={}, AWRY={}):
                self.assertEqual([i.code for i in mtk.Trial(two).run().issues], ["trial.undo"])
                self.assertEqual(mtk.Trial(one).run().issues, [])

    def test_an_instance_not_given_keeps_its_shape(self):
        """What moved the given one and its points against each other showed on the other instance alone.
        Fixed: 2026-12-24
        """

        def slides(objects):
            for obj in cmds.ls(objects, objectsOnly=True, long=True):
                cmds.move(0, 2, 0, obj, relative=True, worldSpace=True)
                cmds.move(0, -2, 0, f"{obj}.vtx[*]", relative=True, worldSpace=True)

        given = mtk.Trial.scene(data="instance")
        after = MayaTrialHost.CHECKS["shape"](given, None)
        slides(given)
        self.assertTrue(after())

    def test_what_a_tool_does_to_a_mesh_is_read(self):
        """Its faces' winding, its normals, where its UVs and what its colors are."""
        shape = lambda: cmds.listRelatives("box", shapes=True, fullPath=True)[0]
        edits = {
            "winding": lambda: cmds.polyNormal(shape(), normalMode=0, userNormalMode=1, ch=False),
            "normals": lambda: cmds.polyNormalPerVertex(f"{shape()}.vtx[5]", xyz=(1, 0, 0)),
            "uvs": lambda: cmds.polyEditUV(f"{shape()}.map[3]", u=0.1),
            "colors": lambda: cmds.polyColorPerVertex(f"{shape()}.vtx[5]", rgb=(0, 0, 1)),
            "which edges are hard": lambda: (cmds.polySoftEdge(shape() + ".e[0]", a=180), cmds.polySoftEdge(shape() + ".e[9]", a=0)),
            "which face wears what": lambda: cmds.sets(f"{shape()}.f[3]", edit=True, forceElement="paint1SG"),
            "a material": lambda: cmds.setAttr("paint0.colorR", 0.9),
            "the order it turns in": lambda: cmds.setAttr("bystander.rotateOrder", 3),
            "what was added to it": lambda: cmds.addAttr("bystander", longName="note", dataType="string"),
        }
        for what, edit in edits.items():
            mtk.Trial.scene(mesh="two uv sets", shading="per face")
            before = repr(MayaTrialHost().read())
            self.assertEqual(repr(MayaTrialHost().read()), before)
            edit()
            self.assertNotEqual(repr(MayaTrialHost().read()), before, what)


class TestStandingList(MayaTkTestCase):
    def test_each_tool(self):
        from trials import TRIALS

        named = [name for name in os.environ.get("TRIAL_TOOLS", "").split(",") if name]
        self.assertLessEqual(set(named), {t.name for t in TRIALS}, "not in the list")
        for report in mtk.Trial.run_all([t for t in TRIALS if not named or t.name in named], slow=bool(named)):
            if os.environ.get("TRIAL_REPORT"):
                with open(os.environ["TRIAL_REPORT"], "a", encoding="utf-8") as file:
                    print(report, file=file)
            with self.subTest(tool=report.name):
                self.assertTrue(report.ok, f"\n{report}")


if __name__ == "__main__":
    unittest.main()
