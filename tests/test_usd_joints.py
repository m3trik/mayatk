# !/usr/bin/python
# coding=utf-8
"""What hangs on a joint is in the USD (``UsdJointTrees``): mayaUsd writes a joint tree as a
skeleton and leaves out what is under it. A rigid prop's joints are the hierarchy the scene has,
a skin's keep their skeleton with the parts beside it, and each part stands where Maya has it at
every frame.
"""

import logging
import os
import shutil
import tempfile
import unittest

import maya.cmds as cmds
import pythontk as ptk

from mayatk.env_utils._usd_joint_trees import UsdJointTrees
from mayatk.env_utils.usd import UsdUtils

from base_test import MayaTkTestCase


class TestUsdJointParts(MayaTkTestCase):
    FRAMES = (1, 2, 3, 4)

    def setUp(self):
        super().setUp()
        UsdUtils.load_plugin()
        self.tempdir = tempfile.mkdtemp(prefix="usd_joints_")
        self.group = cmds.group(empty=True, name="PROP")
        cmds.move(3, 0, 0, self.group)

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)
        super().tearDown()

    # ------------------------------------------------------------------ the scene
    def chain(self, names, parent=None):
        """Joints named *names*, five apart up Y, the first keyed to turn and the second oriented."""
        cmds.select(parent or self.group)
        joints = [cmds.joint(name=n, relative=True, position=(0, 5 if i else 0, 0)) for i, n in enumerate(names)]
        for frame in self.FRAMES:
            cmds.setKeyframe(joints[0], attribute="rotateZ", time=frame, value=35 * (frame - 1))
        if len(joints) > 1:
            cmds.setAttr(joints[1] + ".jointOrient", 10, 20, 30)
        return cmds.ls(joints, long=True)

    def mesh(self, name, parent, at=(0, 0, 2), shader=None):
        node = cmds.polyCube(name=name, constructionHistory=False)[0]
        node = cmds.ls(cmds.parent(node, parent, relative=True), long=True)[0]
        cmds.setAttr(node + ".translate", *at)
        if shader:
            group = shader + "SG"
            if not cmds.objExists(shader):
                cmds.shadingNode("lambert", asShader=True, name=shader)
                cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=group)
                cmds.connectAttr(shader + ".outColor", group + ".surfaceShader")
            cmds.sets(node, edit=True, forceElement=group)
        return node

    def hose(self, joints, name="Hose", parent=None):
        mesh = cmds.polyCylinder(name=name, height=10, subdivisionsY=6, constructionHistory=False)[0]
        if parent:  # moved by its skin alone, not by what it is under as well
            cmds.setAttr(mesh + ".inheritsTransform", False)
        mesh = cmds.ls(cmds.parent(mesh, parent or self.group), long=True)[0]
        cmds.skinCluster(joints, mesh, toSelectedBones=True)
        return mesh

    # ------------------------------------------------------------------ what is written
    def export(self, name="out.usda", objects=None, still=False, **kwargs):
        path = os.path.join(self.tempdir, name)
        options = dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS)
        if not still:
            options["frameRange"] = (self.FRAMES[0], self.FRAMES[-1])
        UsdUtils.export(path, objects=objects or [self.group], options=options, **kwargs)
        return path

    @staticmethod
    def shape(path):
        from pxr import Usd

        stage = Usd.Stage.Open(path)
        return {str(p.GetPath()): p.GetTypeName() for p in stage.TraverseAll()}

    def assertStands(self, path, places):
        """Each prim of *places* (``{prim: node}``) stands where Maya has its node, at every frame and between two."""
        from pxr import Usd, UsdGeom

        stage = Usd.Stage.Open(path)
        for frame in self.FRAMES:
            cmds.currentTime(frame)
            for prim, node in places.items():
                want = cmds.xform(node, query=True, worldSpace=True, matrix=True)
                at = stage.GetPrimAtPath(prim)
                self.assertTrue(at, f"{prim} is not in the file")
                got = UsdGeom.Xformable(at).ComputeLocalToWorldTransform(frame)
                for i in range(16):
                    self.assertAlmostEqual(got[i // 4][i % 4], want[i], 4, f"{prim} at frame {frame}")

    def material(self, path, prim):
        from pxr import Usd, UsdShade

        stage = Usd.Stage.Open(path)
        bound, _ = UsdShade.MaterialBindingAPI(stage.GetPrimAtPath(prim)).ComputeBoundMaterial()
        return bound.GetPrim().GetName() if bound else None

    # ------------------------------------------------------------------ a rigid prop
    def test_a_rigid_props_joints_are_its_hierarchy_with_their_parts(self):
        base, arm = self.chain(["base", "arm"])
        shade = self.mesh("shade", arm, shader="paint")
        rim = self.mesh("rim", shade, (1, 0, 0), shader="steel")
        light = cmds.ls(cmds.parent(cmds.createNode("transform", name="bulb"), arm, relative=True), long=True)[0]
        cmds.createNode("pointLight", name="bulbShape", parent=light)
        socket = cmds.ls(cmds.parent(cmds.spaceLocator(name="socket")[0], base, relative=True), long=True)[0]
        between = cmds.ls(cmds.parent(cmds.group(empty=True, name="between"), arm, relative=True), long=True)[0]
        tip = self.chain(["tip"], between)[0]
        knob = self.mesh("knob", tip)
        twin = self.mesh("shade", base, (0, 0, -2))  # another joint's part of the same name
        path = self.export()

        shape = self.shape(path)
        self.assertEqual({shape[p] for p in ("/PROP", "/PROP/base", "/PROP/base/arm", "/PROP/base/arm/between/tip")}, {"Xform"})
        self.assertNotIn("Skeleton", shape.values())
        self.assertEqual(shape["/PROP/base/arm/bulb"], "SphereLight")
        nodes = {"shade": shade, "twin": twin}
        self.assertStands(
            path,
            {
                "/PROP/base/arm/shade": nodes["shade"],
                "/PROP/base/shade": nodes["twin"],
                "/PROP/base/arm/shade/rim": rim,
                "/PROP/base/arm/bulb": light,
                "/PROP/base/socket": socket,
                "/PROP/base/arm/between/tip/knob": knob,
            },
        )
        self.assertEqual((self.material(path, "/PROP/base/arm/shade/shadeShape"), self.material(path, "/PROP/base/arm/shade/rim")), ("paint", "steel"))

    def test_a_joint_turned_past_half_a_turn_plays_on_between_its_frames(self):
        from pxr import Usd, UsdGeom

        base = self.chain(["base"])[0]
        for frame in self.FRAMES:
            cmds.setKeyframe(base, attribute="rotateZ", time=frame, value=100 * (frame - 1))
        self.mesh("part", base)
        path = self.export()
        stage = Usd.Stage.Open(path)
        turn = UsdGeom.Xformable(stage.GetPrimAtPath("/PROP/base")).GetOrderedXformOps()[1]
        self.assertEqual([round(turn.Get(f)[2]) for f in self.FRAMES], [0, 100, 200, 300])

    def test_a_hidden_joint_hides_what_hangs_on_it(self):
        from pxr import Usd, UsdGeom

        base, arm = self.chain(["base", "arm"])
        self.mesh("shown", base)
        self.mesh("part", arm)
        for frame, value in ((1, 1), (3, 0)):
            cmds.setKeyframe(arm, attribute="visibility", time=frame, value=value, outTangentType="step", inTangentType="stepnext")
        path = self.export()
        stage = Usd.Stage.Open(path)
        seen = {
            name: [UsdGeom.Imageable(stage.GetPrimAtPath(prim)).ComputeVisibility(f) for f in self.FRAMES]
            for name, prim in (("part", "/PROP/base/arm/part"), ("shown", "/PROP/base/shown"))
        }
        self.assertEqual(seen["part"], ["inherited", "inherited", "invisible", "invisible"])
        self.assertEqual(set(seen["shown"]), {"inherited"})

    def test_what_a_rig_leaves_under_a_joint_is_no_object_of_the_file(self):
        base, arm, tip = self.chain(["base", "arm", "tip"])
        self.mesh("part", arm)
        target = self.mesh("target", self.group)
        cmds.orientConstraint(target, tip)
        cmds.pointConstraint(target, self.mesh("held", self.group), maintainOffset=True)
        cmds.ikHandle(startJoint=base, endEffector=arm)
        path = self.export()
        rig = [p for p in self.shape(path) if "onstraint" in p or "effector" in p]
        self.assertEqual(rig, [])

    def test_a_mesh_shape_right_under_a_joint_is_written(self):
        for children in (1, 2):
            with self.subTest(children=children):
                joint = self.chain([f"only{children}"])[0]
                mesh = cmds.polyCube(name=f"bare{children}", constructionHistory=False)[0]
                shape = cmds.listRelatives(mesh, shapes=True, fullPath=True)[0]
                cmds.parent(shape, joint, shape=True, relative=True)
                cmds.delete(mesh)
                if children == 2:
                    self.mesh("other", joint)
                path = self.export(f"bare{children}.usda")
                found = [p for p, kind in self.shape(path).items() if kind == "Mesh" and f"only{children}" in p]
                self.assertEqual(len(found), children, found)
                self.assertStands(path, {f"/PROP/only{children}": joint})

    def test_a_joint_tree_with_nothing_on_it_is_a_skeleton(self):
        self.chain(["base", "arm"])
        self.assertEqual(self.shape(self.export())["/PROP/base"], "Skeleton")

    def test_a_rigid_prop_whose_root_joint_is_the_scenes_root(self):
        cmds.select(clear=True)
        joint = cmds.ls(cmds.joint(name="lonely"), long=True)[0]
        part = self.mesh("part", joint)
        path = self.export("root.usda", objects=[joint], single_root=True)
        self.assertStands(path, {"/lonely/part": part})

    # ------------------------------------------------------------------ a skin's tree
    def skinned(self):
        joints = self.chain(["root", "mid", "end"])
        hose = self.hose(joints)
        plug = self.mesh("plug", joints[2], shader="brass")  # wearing what nothing else does
        pin = self.mesh("pin", plug, (0.5, 0, 0), shader="steel")
        self.mesh("plug", self.group, (9, 0, 0), shader="steel")  # bears the name the part would take
        light = cmds.ls(cmds.parent(cmds.createNode("transform", name="led"), joints[1], relative=True), long=True)[0]
        cmds.createNode("pointLight", name="ledShape", parent=light)
        return joints, hose, plug, pin, light

    def test_what_hangs_on_a_skins_joint_stands_beside_its_skeleton(self):
        from pxr import Usd, UsdSkel

        _joints, _hose, plug, pin, light = self.skinned()
        path = self.export()
        shape = self.shape(path)
        self.assertEqual((shape["/PROP/root"], shape["/PROP/Hose"], shape["/PROP/led"]), ("Skeleton", "Mesh", "SphereLight"))
        self.assertStands(path, {"/PROP/plug_1": plug, "/PROP/plug_1/pin": pin, "/PROP/led": light})
        self.assertEqual(
            (
                self.material(path, "/PROP/plug_1/plugShape"),
                self.material(path, "/PROP/plug_1/pin"),
                self.material(path, "/PROP/plug"),
            ),
            ("brass", "steel", "steel"),
        )
        self.assertEqual(len([p for p, kind in shape.items() if kind == "Material" and p.endswith("/steel")]), 1, "one steel")
        stage = Usd.Stage.Open(path)
        binding = UsdSkel.BindingAPI(stage.GetPrimAtPath("/PROP/Hose"))
        self.assertEqual(str(binding.GetInheritedSkeleton().GetPath()), "/PROP/root")

    def test_a_figure_spelled_as_the_one_beside_it_is_written_whole(self):
        """Bug (2026-12-29): the two were one prim. Its skin, its skeleton and what hangs on
        its joint come with it, its material the file's one."""
        cmds.namespace(add="ns")
        nodes = {}
        for index, name in enumerate(("ns_fig", "ns:fig")):
            figure = cmds.ls(cmds.group(empty=True, name=name, parent=self.group), long=True)[0]
            cmds.move(4 * index, 0, 0, figure, relative=True)
            arm = self.chain(["hip", "knee"], figure)[1]
            self.hose(cmds.ls(arm.rpartition("|")[0], arm), f"Hose{index}", figure)
            nodes[name] = figure, self.mesh("cuff", arm, shader="paint")
        path = self.export(name="figures.usda")
        shape = self.shape(path)
        for name, index in (("ns_fig", 0), ("ns_fig_1", 1)):
            kinds = {p.rpartition("/")[2]: kind for p, kind in shape.items() if p.startswith(f"/PROP/{name}/")}
            self.assertEqual((kinds["hip"], kinds[f"Hose{index}"]), ("Skeleton", "Mesh"), shape)
            figure, cuff = nodes["ns:fig" if index else "ns_fig"]
            self.assertStands(path, {f"/PROP/{name}": figure, f"/PROP/{name}/cuff": cuff})
            self.assertEqual(self.material(path, f"/PROP/{name}/cuff"), "paint")
        from pxr import Usd, UsdSkel

        stage = Usd.Stage.Open(path)
        skin = UsdSkel.BindingAPI(stage.GetPrimAtPath("/PROP/ns_fig_1/Hose1"))
        self.assertEqual([str(t) for t in skin.GetSkeletonRel().GetTargets()], ["/PROP/ns_fig_1/hip"])
        self.assertFalse([p for p in shape if p.count("fig") > 1], shape)

    def test_lod_groups_spelled_alike_are_a_prim_each(self):
        """Bug (2026-12-29): a LOD group is a transform of its own kind, which was not looked
        at: the levels of both stood in the first one's place, and nothing said so."""
        cmds.namespace(add="ns")
        nodes = {}
        for index, name in enumerate(("ns_crate", "ns:crate")):
            group = cmds.createNode("lodGroup", name=name, parent=self.group)
            group = cmds.ls(group, long=True)[0]
            cmds.move(4 * index, 0, 0, group, relative=True)
            nodes[f"/PROP/ns_crate{'_1' * index}"] = group
            nodes[f"/PROP/ns_crate{'_1' * index}/level{index}"] = self.mesh(f"level{index}", group)
        self.assertStands(self.export(name="lods.usda"), nodes)

    def test_a_blended_object_spelled_as_the_one_beside_it_keeps_its_shapes(self):
        """Bug (2026-12-29): mayaUsd writes the weights on a prim beside the mesh, which the
        second one's was left without: it was bound to the first one's, if that had any."""
        from pxr import Usd, UsdSkel

        cmds.namespace(add="ns")
        for shaped in (("ns_face", "ns:face"), ("ns:face",)):
            with self.subTest(shaped=shaped):
                room = cmds.group(empty=True, name=f"Room{len(shaped)}", parent=self.group)
                room, stands = cmds.ls(room, long=True)[0], {}
                for index, name in enumerate(("ns_face", "ns:face")):
                    face = self.mesh(f"f{index}", room, at=(3 * index, 0, 0))
                    if name in shaped:
                        smile = cmds.polyCube(constructionHistory=False)[0]
                        cmds.move(0, 1, 0, smile + ".vtx[0:3]", relative=True)
                        blend = cmds.blendShape(smile, face)[0]
                        cmds.delete(smile)
                        for frame in (1, 4):
                            cmds.setKeyframe(blend, attribute="w[0]", time=frame, value=float((frame == 4) == bool(index)))
                    face = f"{room}|{cmds.rename(face, name).rpartition('|')[2]}"
                    stands[f"/PROP/Room{len(shaped)}/ns_face{'_1' * index}"] = face
                path = self.export(name=f"faces{len(shaped)}.usda", objects=[room])
                self.assertStands(path, stands)
                stage, played = Usd.Stage.Open(path), []
                for prim in map(stage.GetPrimAtPath, stands):
                    skeleton = UsdSkel.BindingAPI(prim).GetInheritedSkeleton()
                    if skeleton:
                        self.assertTrue(UsdSkel.Root.Find(prim), prim)
                        source = UsdSkel.BindingAPI(skeleton).GetAnimationSource()
                        weights = UsdSkel.Animation(source).GetBlendShapeWeightsAttr()
                        played.append([list(weights.Get(frame)) for frame in (1, 4)])
                    else:
                        played.append(None)
                self.assertEqual(played, [[[1], [0]] if len(shaped) > 1 else None, [[0], [1]]])

    def test_two_spelled_alike_in_an_instanced_group_are_two_in_each(self):
        """Bug (2026-12-29): they were one prim in every instance but the first."""
        cmds.namespace(add="ns")
        first = cmds.ls(cmds.group(empty=True, name="A", parent=self.group), long=True)[0]
        for index, name in enumerate(("ns_cup", "ns:cup")):
            cmds.rename(self.mesh(f"c{index}", first, at=(index, 0, 0)), name)
        cmds.move(0, 0, 9, cmds.instance(first, name="B")[0], relative=True)
        nodes = {f"/PROP/{g}/{p}": f"|PROP|{g}|{n}" for g in "AB" for p, n in (("ns_cup", "ns_cup"), ("ns_cup_1", "ns:cup"))}
        for objects in (None, ["|PROP|B"]):
            with self.subTest(objects=objects):
                here = {p: n for p, n in nodes.items() if not objects or "/B/" in p}
                self.assertStands(self.export(name=f"cups{len(here)}.usda", objects=objects), here)

    def test_two_spelled_alike_under_one_spelled_as_another_are_written_once(self):
        """Bug (2026-12-29): written in one go, the one room took the other's place and a
        second copy of its cup, and nothing said so."""
        for namespace in ("ns", "n"):
            cmds.namespace(add=namespace)
        nodes = {}
        for index, name in enumerate(("ns_Room", "ns:Room")):
            room = cmds.ls(cmds.group(empty=True, name=name, parent=self.group), long=True)[0]
            cmds.move(100 - 100 * index, 0, 0, room, relative=True)
            for at, part in enumerate(("box",) if index else ("n_cup", "n:cup")):
                held = self.mesh(f"m{index}{at}", room, at=(1 + at, 0, 0), shader=f"paint{index}{at}")
                held = f"{room}|{cmds.rename(held, part).rpartition('|')[2]}"
                nodes[f"/PROP/ns_Room{'_1' * index}/{part.replace(':', '_')}{'_1' * at}"] = held
        path = self.export(name="rooms.usda")
        self.assertStands(path, nodes)
        meshes = [p for p, kind in self.shape(path).items() if kind == "Mesh"]
        self.assertEqual(sorted(meshes), sorted(nodes))
        self.assertEqual([self.material(path, p) for p in nodes], ["paint00", "paint01", "paint10"])

    def test_a_joint_spelled_as_the_one_beside_it_is_named(self):
        """No write of its own cures these two: the export says so."""
        cmds.namespace(add="ns")
        self.chain(["ns:hip"])
        self.chain(["ns_hip"])
        with self.assertLogs("mayatk.env_utils._usd_joint_trees", "WARNING") as said:
            self.export()
        self.assertIn("|PROP|ns:hip", "".join(said.output))

    def test_a_skin_parented_under_its_own_joint_is_written_bound(self):
        from pxr import Usd, UsdSkel

        joints = self.chain(["root", "mid", "end"])
        inner = self.hose(joints, "Inner", joints[1])
        at = {}
        for frame in self.FRAMES:
            cmds.currentTime(frame)
            at[frame] = cmds.xform(inner + ".vtx[*]", query=True, worldSpace=True, translation=True)
        path = self.export()
        stage = Usd.Stage.Open(path)
        prim = next(p for p in stage.TraverseAll() if p.GetTypeName() == "Mesh")
        self.assertEqual(str(UsdSkel.BindingAPI(prim).GetInheritedSkeleton().GetPath()), "/PROP/root")
        root = next(p for p in stage.TraverseAll() if p.GetTypeName() == "SkelRoot")
        self.assertTrue(prim.GetPath().HasPrefix(root.GetPath()))
        from pxr import UsdGeom, Vt

        cache = UsdSkel.Cache()
        cache.Populate(UsdSkel.Root(root), Usd.PrimDefaultPredicate)
        skin = cache.GetSkinningQuery(prim)
        skel = cache.GetSkelQuery(UsdSkel.BindingAPI(prim).GetInheritedSkeleton())
        for frame in self.FRAMES:
            points = Vt.Vec3fArray(UsdGeom.Mesh(prim).GetPointsAttr().Get(frame))
            self.assertTrue(skin.ComputeSkinnedPoints(skel.ComputeSkinningTransforms(frame), points, frame))
            world = UsdGeom.Xformable(skel.GetPrim()).ComputeLocalToWorldTransform(frame)
            got = [c for p in points for c in world.Transform(p)]
            self.assertLess(max(abs(a - b) for a, b in zip(got, at[frame])), 1e-3, f"frame {frame}")

    def test_a_light_on_a_skins_joint_is_stated_and_found_where_it_is_written(self):
        from pxr import Usd, UsdGeom, UsdLux

        from mayatk.light_utils.light_statements import LightStatements

        light = self.skinned()[-1]
        cmds.setAttr("ledShape.intensity", 3)
        options = UsdUtils.INTERCHANGE_EXPORT_OPTIONS
        self.assertEqual(UsdUtils.light_prim_path(light, options), "/PROP/led")
        path = self.export()
        stage = Usd.Stage.Open(path)
        statement = dict(LightStatements.read([light])[0])[light]
        written = UsdLux.LightAPI(stage.GetPrimAtPath("/PROP/led")).GetIntensityAttr().Get()
        stated = written / ptk.UsdLightPass.intensity_scale(statement, UsdGeom.GetStageMetersPerUnit(stage))
        self.assertAlmostEqual(stated, statement["intensity"], delta=1e-5 * statement["intensity"])

    def test_the_selection_and_a_still_export(self):
        _joints, _hose, plug, pin, _light = self.skinned()
        cmds.select(plug)
        path = self.export(still=True)
        cmds.currentTime(1)
        self.assertEqual(self.shape(path)["/PROP/plug_1/pin"], "Mesh")
        path = self.export("alone.usda", objects=[pin])  # selected by itself, its skin not with it
        shape = self.shape(path)
        self.assertEqual([p for p, kind in shape.items() if kind == "Mesh"], ["/PROP/root/mid/end/plug/pin"])
        self.assertStands(path, {"/PROP/root/mid/end/plug/pin": pin})
        self.assertEqual(cmds.ls(selection=True, long=True), [pin])

    def test_the_package_holds_them_too(self):
        self.skinned()
        path = self.export("out.usdz", single_root=True, material_names="shading_group")
        self.assertEqual(self.shape(path)["/PROP/plug_1/pin"], "Mesh")

    # ------------------------------------------------------------------ what is left out is said
    def test_a_mesh_the_file_lacks_is_named(self):
        self.mesh("kept", self.group)
        self.mesh("lost", self.group)
        with self.assertNoLogs("mayatk.env_utils", logging.WARNING):
            path = self.export()
        from pxr import Sdf

        layer = Sdf.Layer.FindOrOpen(path)
        del layer.GetPrimAtPath("/PROP").nameChildren["lost"]
        with self.assertLogs("mayatk.env_utils.usd", logging.WARNING) as logs:
            options = dict(UsdUtils.INTERCHANGE_EXPORT_OPTIONS)
            UsdUtils._name_missing(path, UsdJointTrees(None, options), options, "out.usda")
        self.assertIn("lost", logs.output[0])
        self.assertNotIn("kept", logs.output[0])


if __name__ == "__main__":
    unittest.main()
