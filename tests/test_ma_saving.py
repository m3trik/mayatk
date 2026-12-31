# !/usr/bin/python
# coding=utf-8
"""What Maya saves of a scene for an application that reads it with no Maya: ``MaSaving``,
and what only Maya works out, stated in that file by ``MaSettling``. What a reader then makes
of it is held by ``m3trik/tests/rig_transfer``."""

import os
from unittest import mock

import maya.api.OpenMaya as om
import maya.cmds as cmds
import numpy as np
import pythontk as ptk

from base_test import MayaTkTestCase
from mayatk import CoreUtils, MaSaving, MaSettling


class _Case(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self.folder = self.enterContext(ptk.TempArtifacts.scoped("mtk_ma_saving_test")).dir_path()
        self.path = os.path.join(self.folder, "sent.ma").replace("\\", "/")
        cmds.playbackOptions(minTime=1, maxTime=10, animationStartTime=1, animationEndTime=10)

    @staticmethod
    def points(name, frame):
        cmds.currentTime(frame)
        mesh = om.MFnMesh(om.MGlobal.getSelectionListByName(name).getDagPath(0))
        return np.array(mesh.getPoints(om.MSpace.kObject))[:, :3]

    @staticmethod
    def paint(target, name):
        shader = cmds.shadingNode("lambert", asShader=True, name=name)
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"{name}SG")
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets(target, edit=True, forceElement=group)
        return group


class TestSaving(_Case):
    def test_what_is_sent_and_what_came_along_to_be_read(self):
        """A constrained node brings its target, which is told apart; what stands beside
        them stays home, and what is above them comes as the groups it is."""
        above = cmds.group(empty=True, name="above")
        kid = cmds.parent(cmds.polyCube(name="kid", constructionHistory=False)[0], above)[0]
        cmds.parent(cmds.polyCube(name="beside", constructionHistory=False)[0], above)
        target = cmds.spaceLocator(name="target")[0]
        cmds.setKeyframe(target, attribute="tx", time=1, value=0)
        cmds.setKeyframe(target, attribute="tx", time=10, value=9)
        cmds.pointConstraint(target, kid)
        cmds.sets("|above|kid", name="keepers")
        before = cmds.ls(long=True)

        self.assertEqual(MaSaving.save(["|above|kid"], self.path), [])

        self.assertEqual(cmds.ls(long=True), before)
        reading = ptk.MaReading(self.path)
        self.assertEqual(
            [node.name for node in reading.nodes.nodes.values() if node.kind != "Constraint"], ["above", "kid"]
        )
        self.assertEqual(reading.said.get("source")["unsent"], ["|target"])
        self.assertFalse(reading.text.find("beside"))
        self.assertTrue(reading.text.find("keepers"), "a set of what is sent comes home with it")
        (kid,) = (uid for uid, node in reading.nodes.nodes.items() if node.name == "kid")
        curve = reading.nodes.curves()[kid]["translate"][0]
        self.assertAlmostEqual(float(curve.sample([10])[0]), 9.0, msg="what it is held by is read with it")

    def test_the_time_slider_and_a_still(self):
        cube = cmds.polyCube(name="still", constructionHistory=False)[0]
        cmds.setKeyframe(cube, attribute="ty", time=1, value=0)
        cmds.currentUnit(time="ntsc")
        cmds.playbackOptions(minTime=3, maxTime=7, animationStartTime=2, animationEndTime=9)
        MaSaving.save([cube], self.path, animation=False)
        clock = ptk.MaReading(self.path).clock()
        self.assertEqual(
            [clock[name] for name in ("fps", "frame_start", "frame_end", "anim_start", "anim_end")], [30.0, 3.0, 7.0, 2.0, 9.0]
        )

    def test_the_file_stands_alone(self):
        """What was worked out here is the reader's, and nothing of the scene it was
        taken from rides along: no copy of it, no word of what to bring back."""
        cube = cmds.polyCube(name="edged")[0]
        cmds.polyBevel3(f"{cube}.e[0]", offset=0.1)
        self.assertEqual(MaSaving.save([cube], self.path), [])
        reading = ptk.MaReading(self.path)
        self.assertEqual(reading.unread(), [])
        self.assertFalse(reading.said.carries("native"))
        self.assertNotIn("native", reading.manifest())

    def test_two_nodes_of_one_name_keep_it(self):
        for parent in ("one", "two"):
            group = cmds.group(empty=True, name=parent)
            cmds.parent(cmds.polyCube(name="twin", constructionHistory=False)[0], group)
        MaSaving.save(["|one", "|two"], self.path)
        reading = ptk.MaReading(self.path)
        # Two nodes of one name keep it, and are told apart by their paths.
        self.assertEqual(reading.spell("|two|twin"), "two|twin")
        self.assertEqual(sorted(n.name for n in reading.nodes.nodes.values() if n.name.startswith("twin")), ["twin", "twin"])

    def test_a_texture_is_found_from_the_scene_it_was_taken_from(self):
        project = os.path.join(self.folder, "project")
        os.makedirs(os.path.join(project, "sourceimages"))
        os.makedirs(os.path.join(project, "scenes"))
        for name in ("workspace.mel", "sourceimages/wall.png"):
            with open(os.path.join(project, name), "w") as fh:
                fh.write("//")
        cube = cmds.polyCube(name="wall", constructionHistory=False)[0]
        self.paint(cube, "paint")
        picture = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{picture}.fileTextureName", "sourceimages/wall.png", type="string")
        cmds.connectAttr(f"{picture}.outColor", "paint.color")
        cmds.file(rename=os.path.join(project, "scenes", "room.ma"))
        self.addCleanup(cmds.file, rename="untitled")
        MaSaving.save([cube], self.path)
        (entry,) = ptk.MaReading(self.path).manifest()["materials"]
        self.assertIn(os.path.normcase(os.path.join(project, "sourceimages", "wall.png")), os.path.normcase(str(entry)).replace("\\\\", "\\").replace("/", "\\"))

    def test_the_selection_and_the_undo_queue_stay_the_persons(self):
        cube = cmds.polyCube(name="sent", constructionHistory=False)[0]
        other = cmds.polyCube(name="picked", constructionHistory=False)[0]
        cmds.undoInfo(state=True)
        cmds.flushUndo()
        cmds.select(other)
        cmds.setAttr(f"{other}.tx", 4)
        MaSaving.save([cube], self.path)
        self.assertEqual(cmds.ls(selection=True), [other])
        cmds.undo()
        self.assertEqual(cmds.getAttr(f"{other}.tx"), 0, "one undo takes the person's own last edit")

    def test_a_missing_plugins_data_is_left_out_and_named(self):
        """Opened from a ``.mb``, a scene that holds it is one Maya refuses to write as text."""
        cmds.polyCube(name="kept", constructionHistory=False)
        export, asked = CoreUtils.export_selected, []

        def refuses(path, kind, **flags):
            asked.append(kind)
            if kind == "mayaAscii":
                raise RuntimeError("This file contains unknown data")
            export(path, kind, **flags)

        def elsewhere(binary, path):
            self.assertTrue(os.path.getsize(binary))
            cmds.select("|kept")
            export(path, "mayaAscii")
            return ["Left out: gone"]

        with self.subTest("a Maya of its own saves what this one will not"):
            real, missing = cmds.ls, MaSaving.UNKNOWN
            with ptk_patch(CoreUtils, "export_selected", refuses), ptk_patch(MaSaving, "_elsewhere", elsewhere), ptk_patch(
                cmds, "ls", lambda *a, **k: ["gone"] if k.get("type") == missing else real(*a, **k)
            ):
                self.assertEqual(MaSaving.save(["|kept"], self.path), ["Left out: gone"])
            self.assertEqual(asked, ["mayaAscii", "mayaBinary"])
            self.assertEqual([n.name for n in ptk.MaReading(self.path).nodes.nodes.values()], ["kept"])
        with self.subTest("the whole scene too"):
            asked.clear()
            write = cmds.file

            def refuses_all(*args, **flags):
                if flags.get("exportAll"):
                    asked.append(flags["type"])
                    if flags["type"] == "mayaAscii":
                        raise RuntimeError("This file contains unknown data")
                return write(*args, **flags)

            with ptk_patch(cmds, "file", refuses_all), ptk_patch(MaSaving, "_elsewhere", elsewhere), ptk_patch(
                cmds, "ls", lambda *a, **k: ["gone"] if k.get("type") == missing else real(*a, **k)
            ):
                self.assertEqual(MaSaving.write_scene(self.path), ["Left out: gone"])
            self.assertEqual(asked, ["mayaAscii", "mayaBinary"])
        with self.subTest("any other refusal is the caller's to hear"):
            with ptk_patch(CoreUtils, "export_selected", refuses), self.assertRaisesRegex(RuntimeError, "unknown data"):
                MaSaving.save(["|kept"], self.path)


class TestRewriting(_Case):
    def test_a_binary_scene_becomes_text_in_place_of_what_was_there(self):
        """A program that reads the old file for a moment is waited out."""
        cmds.polyCube(name="crate")
        binary = os.path.join(self.folder, "scene.mb").replace("\\", "/")
        cmds.file(rename=binary)
        cmds.file(save=True, type="mayaBinary", force=True)
        with open(self.path, "w", encoding="ascii") as fh:
            fh.write("old")
        with open(self.path, "rb") as reader, mock.patch("time.sleep", side_effect=lambda _: reader.close()):
            if os.name != "nt":  # a reader blocks no rename there
                reader.close()
            self.assertEqual(MaSaving.rewrite(binary, self.path), [])
            self.assertTrue(reader.closed, "the write met the reader")
        self.assertTrue(ptk.MaText.load(self.path).find("crate"))
        self.assertEqual([n for n in os.listdir(self.folder) if ".part" in n], [])


class TestSettling(_Case):
    def settled(self, span=(1, 10)):
        """The open scene's file with what only Maya works out stated in it, and what was
        said of it."""
        cameras = {"persp", "top", "front", "side"}
        cmds.select([node for node in cmds.ls(assemblies=True) if node not in cameras])
        CoreUtils.export_selected(self.path, "mayaAscii")
        text = ptk.MaText.load(self.path)
        before = cmds.ls(long=True)
        settling = MaSettling(text, span)
        self.assertTrue(settling.waits)
        said = settling.settle()
        text.write(self.path)
        self.assertEqual(cmds.ls(long=True), before, "the scene is as it was")
        self.assertEqual(ptk.MaReading(self.path).unread(), [])
        return said

    def test_modeling_steps_still_live_come_as_their_result(self):
        """Under a skin, which goes on moving it, and its faces wear what they wore."""
        box = cmds.polyCube(name="box")[0]
        cmds.polyExtrudeFacet(f"{box}.f[0]", localTranslateZ=1)
        groups = [self.paint(f"{box}.f[0:2]", "red"), self.paint(f"{box}.f[3:9]", "blue")]
        cmds.polyBevel3(f"{box}.e[0]", fraction=0.2)
        cmds.select(clear=True)
        joints = [cmds.joint(name="hip"), cmds.joint(name="knee", position=(0, 1, 0))]
        cmds.skinCluster(*joints, box, toSelectedBones=True)
        cmds.setKeyframe("knee", attribute="rx", time=1, value=0)
        cmds.setKeyframe("knee", attribute="rx", time=10, value=80)
        truth = {frame: self.points("box", frame) for frame in (1, 5, 10)}
        worn = {group: sorted(cmds.sets(group, query=True)) for group in groups}

        self.assertEqual(self.settled(), [])

        cmds.file(self.path, open=True, force=True)
        made = {cmds.nodeType(node) for node in cmds.listHistory("box")}
        self.assertFalse({"polyBevel3", "polyExtrudeFace", "polyCube"} & made)
        self.assertIn("skinCluster", made)
        for frame, points in truth.items():
            np.testing.assert_allclose(self.points("box", frame), points, atol=1e-5)
        self.assertEqual({group: sorted(cmds.sets(group, query=True)) for group in groups}, worn)

    def test_a_deformer_that_moves_is_played_by_shapes(self):
        cmds.polySphere(name="ball", subdivisionsX=8, subdivisionsY=6)
        # One no reader works out: a lattice, a cluster, a bend and a soft modification cross as themselves.
        cmds.polyCube(name="onto")
        wrap = cmds.deformer("ball", type="shrinkWrap")[0]
        cmds.connectAttr("ontoShape.worldMesh[0]", f"{wrap}.targetGeom")
        cmds.setAttr(f"{wrap}.projection", 4)  # to the closest point
        cmds.setKeyframe(wrap, attribute="envelope", time=1, value=0)
        cmds.setKeyframe(wrap, attribute="envelope", time=10, value=1)
        truth = {frame: self.points("ball", frame) for frame in (1, 4, 10)}
        self.assertGreater(np.abs(np.subtract(truth[10], truth[1])).max(), 0.1)
        self.assertEqual(self.settled(), [])
        cmds.file(self.path, open=True, force=True)
        for frame, points in truth.items():
            np.testing.assert_allclose(self.points("ball", frame), points, atol=1e-3)

    def test_a_motion_only_maya_works_out_is_keyed(self):
        """What a node of Maya's own plays, on a channel and through a compound's wire."""
        cmds.group(empty=True, name="lead")
        cmds.setKeyframe("lead", attribute="tx", time=1, value=0)
        cmds.setKeyframe("lead", attribute="tx", time=10, value=5)
        held = cmds.createNode("frameCache")
        cmds.connectAttr("lead.tx", f"{held}.stream")
        cmds.setAttr(f"{held}.varyTime", 5)
        cmds.group(empty=True, name="late")
        cmds.connectAttr(f"{held}.varying", "late.ty")

        def place(frame):
            cmds.currentTime(frame)
            return cmds.getAttr("late.ty")

        truth = {frame: place(frame) for frame in (1, 5, 10)}
        self.assertNotEqual(truth[1], None)
        self.assertEqual(self.settled(), ["1 object (late) lands as a key a frame: only Maya works out what moves it (frameCache)."])
        cmds.file(self.path, open=True, force=True)
        for frame, value in truth.items():
            self.assertAlmostEqual(place(frame), value, 4)


def ptk_patch(target, name, stand_in):
    """*stand_in* for *target*'s *name*, a class's own included."""
    from unittest import mock

    return mock.patch.object(target, name, staticmethod(stand_in) if isinstance(target, type) else stand_in)


if __name__ == "__main__":
    import unittest

    unittest.main()
