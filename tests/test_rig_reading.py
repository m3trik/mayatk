# !/usr/bin/python
# coding=utf-8
"""A Maya rig read from its saved scene (``ptk.MaReading``), held against Maya.

Run with mayapy:
    & $MAYAPY mayatk\tests\run_tests.py rig_reading

Every driver the scene holds is accounted for: described, or stated as ``opaque``, so
``coverage()`` reports nothing unaccounted; and what a record states is what Maya computes.
"""

import math
import tempfile

import maya.cmds as cmds
import numpy as np
from base_test import MayaTkTestCase

from pythontk import MaEval, MaReading, MaText, RigGraph


def _read():
    """The open scene's rig, as a transfer reads it: saved, and its text read."""
    with tempfile.TemporaryDirectory(prefix="rig_reading_") as folder:
        path = f"{folder}/rig.ma".replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        return MaReading(path).graph()


def _rig():
    """One of every driver shape the production module carries, tiny."""
    cmds.file(new=True, force=True)
    grp = cmds.group(empty=True, name="rig")
    a = cmds.spaceLocator(name="ctrl_a")[0]
    b = cmds.spaceLocator(name="ctrl_b")[0]
    driven = cmds.spaceLocator(name="driven")[0]
    aimed = cmds.spaceLocator(name="aimed")[0]
    up = cmds.spaceLocator(name="up_obj")[0]
    cmds.parent(a, b, driven, aimed, up, grp)
    cmds.setAttr(a + ".translate", 1, 0, 0)
    cmds.setAttr(b + ".translate", 0, 2, 0)
    pc = cmds.parentConstraint(a, b, driven, maintainOffset=True)[0]
    cmds.setAttr(
        pc + "." + cmds.parentConstraint(pc, q=True, weightAliasList=True)[1], 0.25
    )
    ac = cmds.aimConstraint(
        a,
        aimed,
        worldUpType="object",
        worldUpObject=up,
        aimVector=(1, 0, 0),
        upVector=(0, 1, 0),
    )[0]
    cmds.select(clear=True)
    j1 = cmds.joint(p=(0, 0, 0), name="j1")
    j2 = cmds.joint(p=(0, 2, 1), name="j2")
    j3 = cmds.joint(p=(0, 4, 0), name="j3")
    cmds.parent(j1, grp)
    ik = cmds.ikHandle(startJoint=j1, endEffector=j3, solver="ikRPsolver", name="ik1")[
        0
    ]
    cmds.parent(ik, grp)  # ikHandle creates at the root; the rig owns it
    pole = cmds.spaceLocator(name="pole")[0]
    cmds.parent(pole, grp)
    cmds.poleVectorConstraint(pole, ik)
    cmds.addAttr(
        a, longName="stretch", attributeType="double", keyable=True, min=0, max=1
    )
    # On a channel the parentConstraint leaves alone: a key on a constrained
    # plug makes Maya insert a pairBlend -- a SHARED plug, not a curve.
    cmds.setDrivenKeyframe(driven + ".scaleX", currentDriver=a + ".stretch", dv=0, v=0)
    cmds.setDrivenKeyframe(driven + ".scaleX", currentDriver=a + ".stretch", dv=1, v=5)
    md = cmds.createNode("multiplyDivide", name="md1")
    cmds.connectAttr(a + ".stretch", md + ".input1X")
    cmds.setAttr(md + ".input2X", 2.0)
    cmds.connectAttr(md + ".outputX", aimed + ".scaleY")
    # it reads the clock too
    cmds.expression(string="{}.scaleZ = {}.stretch * 3 + time;".format(aimed, a), name="expr1")
    # Chained math: md2 feeds a condition that feeds the rig. On the production
    # module 35 such nodes read as "inert" because the walk stopped at the
    # condition -- a driver called free, the silent-omission bug class.
    md2 = cmds.createNode("multiplyDivide", name="md2")
    cmds.connectAttr(a + ".stretch", md2 + ".input1X")
    cmds.setAttr(md2 + ".input2X", 4.0)
    # ...through a blendColors, the spline-IK stretch idiom: 21 production
    # multiplyDivide nodes feed one, and it was neither censused nor walked.
    bc = cmds.createNode("blendColors", name="bc1")
    cmds.connectAttr(md2 + ".outputX", bc + ".color1R")
    cond = cmds.createNode("condition", name="cond1")
    cmds.connectAttr(bc + ".outputR", cond + ".firstTerm")
    cmds.connectAttr(cond + ".outColorR", driven + ".scaleZ")  # a free channel
    mm = cmds.createNode("multMatrix", name="mm1")
    cmds.connectAttr(a + ".worldMatrix[0]", mm + ".matrixIn[0]")
    cmds.connectAttr(mm + ".matrixSum", up + ".offsetParentMatrix")
    cube = cmds.polyCube(name="skin_mesh", constructionHistory=False)[0]
    cmds.parent(cube, grp)
    cmds.skinCluster(j1, j2, j3, cube, name="skin1", toSelectedBones=True)
    return dict(
        grp=grp,
        a=a,
        b=b,
        driven=driven,
        aimed=aimed,
        up=up,
        ik=ik,
        joints=[j1, j2, j3],
        pc=pc,
        ac=ac,
        md=md,
        mm=mm,
    )


class TestRigReading(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self.rig = _rig()
        self.data = _read()
        self.graph = RigGraph.from_dict(self.data)

    def _records(self, shape, op):
        return [r for r in self.graph.records if r.shape == shape and r.op == op]

    def test_the_graph_is_well_formed(self):
        self.assertEqual(self.graph.problems(), [])
        self.assertEqual(RigGraph.validate(self.data).errors, [])  # the shape it declares
        self.assertEqual(self.data["source"]["app"], "maya")

    def test_the_source_states_its_frame_rate(self):
        """A driven key's tangent angle reads its input as seconds at the
        scene's rate (measured: slope = fps * tan(angle)), so a consumer
        rebuilding the curve needs the rate. Added: 2026-12-14"""
        import maya.mel as mel

        self.assertEqual(self.data["source"]["fps"], float(mel.eval("currentTimeUnitToFPS")))

    def test_angles_are_degrees_whatever_the_scene_prefers(self):
        """The source block declares degrees: a scene working in radians read
        every rotation in radians under that label. Added: 2026-10-17"""
        turned = cmds.spaceLocator(name="turned")[0]
        cmds.setAttr(f"{turned}.rotateY", 30.0)  # degrees, the default unit
        follower = cmds.spaceLocator(name="follower")[0]
        cmds.orientConstraint(turned, follower)  # a driver: the graph lists it
        cmds.currentUnit(angle="rad")
        self.addCleanup(cmds.currentUnit, angle="deg")
        data = _read()
        self.assertEqual(cmds.currentUnit(query=True, angle=True), "rad")
        self.assertEqual(data["source"]["angular_unit"], "deg")
        rest = next(n for n in data["nodes"] if n["path"].endswith("|turned"))["rest"]
        self.assertAlmostEqual(rest["rotate"][1], 30.0, places=6)

    def test_every_driver_is_accounted_for(self):
        cov = self.graph.coverage()
        self.assertGreater(cov["seen"], 0)
        self.assertEqual(cov["unaccounted"], 0, cov)
        self.assertEqual(cov["uncensused"], {}, cov)

    def test_ids_are_sanitised_full_paths(self):
        ids = {n.id for n in self.graph.nodes}
        self.assertIn("/rig/driven", ids)
        self.assertIn("/rig/j1/j2/j3", ids)
        self.assertTrue(
            all(i.startswith("/") and "|" not in i and ":" not in i for i in ids)
        )

    def test_parent_constraint_is_a_blend_with_weighted_spaces(self):
        (rec,) = self._records("transform", "blend")
        self.assertEqual(rec.target["id"], "/rig/driven")
        weights = {s["id"]: s["weight"] for s in rec.sources}
        self.assertEqual(weights, {"/rig/ctrl_a": 1.0, "/rig/ctrl_b": 0.25})
        self.assertTrue(rec.params["maintain_offset"])
        self.assertTrue(any(p.startswith("parentConstraint:") for p in rec.provenance))

    def test_a_parent_constraint_that_leaves_the_turn_alone_drives_the_place(self):
        # Added: 2026-12-16. It claimed the turn too, which the rebuild then drove.
        space, held = (cmds.createNode("transform", name=n) for n in ("space", "held"))
        cmds.parentConstraint(space, held, skipRotate=("x", "y", "z"))
        # Keys meeting a constraint go through a pairBlend: that turn IS driven.
        mixed = cmds.createNode("transform", name="mixed")
        cmds.setKeyframe(mixed, attribute=("translate", "rotate"), time=1)
        cmds.parentConstraint(space, mixed)
        records = _read()["records"]
        self.assertEqual(
            {r["target"]["id"]: r["target"]["channels"] for r in records
             if r["op"] == "blend" and r["target"]["id"] in ("/held", "/mixed")},
            {"/held": ["translate"], "/mixed": ["translate", "rotate"]},
        )

    def test_a_turned_blend_says_how_its_spaces_average(self):
        """Maya averages two turned spaces as the normalized weighted sum of
        their quaternions (``interpType`` Average, its default; measured), a
        slerp off by up to a degree: the record states which. Added: 2026-12-14"""
        (rec,) = self._records("transform", "blend")
        self.assertEqual(rec.params["interp"], "average")
        cmds.setAttr(self.rig["pc"] + ".interpType", 2)
        graph = RigGraph.from_dict(_read())
        (blend,) = [r for r in graph.records if r.op == "blend"]
        self.assertEqual(blend.params["interp"], "shortest")

    def test_a_weight_a_network_drives_is_the_constraints_own_plug(self):
        """Bug: a weight driven through a ``reverse`` (a space switch's other
        side) was written as its value then, while the network's record drove
        the constraint's plug, which named nothing the weight read: the blend
        froze that space's weight. Fixed: 2026-12-14"""
        cmds.addAttr(self.rig["a"], longName="follow", attributeType="double", min=0, max=1, keyable=True)
        alias = cmds.parentConstraint(self.rig["pc"], query=True, weightAliasList=True)[0]
        rev = cmds.createNode("reverse", name="follow_rev")
        cmds.connectAttr(self.rig["a"] + ".follow", rev + ".inputX")
        cmds.connectAttr(rev + ".outputX", f"{self.rig['pc']}.{alias}")
        graph = RigGraph.from_dict(_read())
        (blend,) = [r for r in graph.records if r.op == "blend"]
        weight = {s["id"]: s["weight"] for s in blend.sources}["/rig/ctrl_a"]
        plug = f"/rig/driven/{self.rig['pc']}.{alias}"
        self.assertEqual(weight, {"plug": plug})
        (writer,) = [r for r in graph.records if r.shape == "channel" and r.target == plug]
        self.assertEqual(writer.op, "linear")
        self.assertEqual(writer.sources, [{"plug": "/rig/ctrl_a.follow", "role": "a"}])
        node = next(n for n in graph.nodes if n.id == plug.split(".")[0])
        self.assertIn(alias, node.attrs, "what the weight reads before the network drives it")

    def test_aim_constraint_names_its_up_by_role(self):
        (rec,) = self._records("transform", "aim")
        roles = {s["role"]: s["id"] for s in rec.sources}
        self.assertEqual(roles, {"target": "/rig/ctrl_a", "up": "/rig/up_obj"})
        self.assertEqual(rec.params["up_ref"], {"kind": "object", "role": "up"})
        self.assertEqual(rec.params["aim_axis"], [1.0, 0.0, 0.0])

    def test_ik_targets_the_chain_and_carries_its_pole(self):
        (rec,) = self._records("transform", "ik")
        self.assertEqual(
            rec.target["chain"], ["/rig/j1", "/rig/j1/j2", "/rig/j1/j2/j3"]
        )
        roles = {s["role"]: s["id"] for s in rec.sources}
        self.assertEqual(roles["goal"], "/rig/ik1")
        self.assertEqual(roles["pole"], "/rig/pole")
        self.assertEqual(rec.params["solver"], "rotate_plane")
        self.assertTrue(
            any(p.startswith("poleVectorConstraint:") for p in rec.provenance)
        )

    def test_spline_ik_names_its_curve_and_carries_no_goal(self):
        # A spline handle's own position is inert (the curve drives), and no
        # consumer's `spline_ik` has a `goal` role: emitting one had every
        # production chain planned straight to the bake (`unsupported_role`).
        cmds.select(clear=True)
        s1 = cmds.joint(p=(5, 0, 0), name="s1")
        cmds.joint(p=(5, 2, 0), name="s2")
        s3 = cmds.joint(p=(5, 4, 0), name="s3")
        cmds.parent(s1, self.rig["grp"])
        handle, _effector, curve = cmds.ikHandle(
            startJoint=s1,
            endEffector=s3,
            solver="ikSplineSolver",
            createCurve=True,
            parentCurve=False,
            name="sik1",
        )
        cmds.parent(handle, curve, self.rig["grp"])
        # The production idiom: the IK curve is skinned to a DRIVER joint --
        # the deformer edge that makes the driver's controls part of the rig.
        cmds.select(clear=True)
        drv = cmds.joint(p=(5, 2, 1), name="drv")
        cmds.parent(drv, self.rig["grp"])
        cmds.skinCluster(drv, curve, name="curve_skin", toSelectedBones=True)
        graph = RigGraph.from_dict(_read())
        (skin,) = [
            r
            for r in graph.records
            if r.op == "skin" and r.params.get("geometry") == "curve"
        ]
        self.assertEqual(skin.target["id"], "/rig/" + curve.split("|")[-1])
        self.assertEqual([s["id"] for s in skin.sources], ["/rig/drv"])
        # How the curve deforms, in the words an FBX's skins are read by: a
        # consumer rebuilds the curve from this record alone (a Tube Rig binds
        # its IK curve by dual quaternion).
        for index, word in enumerate(("classicLinear", "dualQuaternion", "weightBlended")):
            cmds.setAttr("curve_skin.skinningMethod", index)
            again = RigGraph.from_dict(_read())
            self.assertEqual(
                [
                    r.params.get("method")
                    for r in again.records
                    if r.op == "skin" and r.params.get("geometry") == "curve"
                ],
                [word],
            )
        (rec,) = [r for r in graph.records if r.op == "spline_ik"]
        roles = {src["role"]: src["id"] for src in rec.sources}
        # The handle is a node of the scene (it is seen), and no goal: the curve leads.
        self.assertEqual(set(roles), {"curve", "handle"})
        self.assertEqual(roles["curve"], "/rig/" + curve.split("|")[-1])
        self.assertEqual(
            rec.target["chain"], ["/rig/s1", "/rig/s1/s2", "/rig/s1/s2/s3"]
        )
        self.assertEqual(graph.problems(), [])

    def _spline_handle(self, name):
        cmds.select(clear=True)
        first = cmds.joint(p=(8, 0, 0), name=f"{name}1")
        for k in (2, 3):
            cmds.joint(p=(8, 2 * (k - 1), 0), name=f"{name}{k}")
        last = cmds.joint(p=(8, 6, 0), name=f"{name}4")
        cmds.parent(first, self.rig["grp"])
        handle, _effector, curve = cmds.ikHandle(
            startJoint=first,
            endEffector=last,
            solver="ikSplineSolver",
            createCurve=True,
            parentCurve=False,
            name=f"{name}_ik",
        )
        cmds.parent(handle, curve, self.rig["grp"])
        return handle

    def _spline_record(self):
        graph = RigGraph.from_dict(_read())
        (rec,) = [r for r in graph.records if r.op == "spline_ik"]
        return graph, rec

    def test_a_spline_chains_advanced_twist_travels_as_its_up_reference(self):
        # Maya's advanced twist turns each solved joint's up axis onto the up
        # vector slerped from the start object's frame to the end one's (a tube
        # rig, measured to 0.00 deg). Unread, a hose's proxy chain turned up to
        # 24 deg off in Blender; and the handle's roll, driven by a control
        # through a unit conversion, froze at its current value.
        handle = self._spline_handle("tw")
        up_s = cmds.spaceLocator(name="tw_up_s")[0]
        up_e = cmds.spaceLocator(name="tw_up_e")[0]
        ctrl = cmds.spaceLocator(name="tw_ctrl")[0]
        cmds.parent(up_s, up_e, ctrl, self.rig["grp"])
        cmds.addAttr(ctrl, longName="roll", attributeType="double", keyable=True)
        cmds.connectAttr(f"{ctrl}.roll", f"{handle}.roll")  # a unitConversion between
        cmds.setAttr(f"{handle}.twist", 15.0)
        cmds.setAttr(f"{handle}.dTwistControlEnable", True)
        cmds.setAttr(f"{handle}.dWorldUpType", 4)  # Object Rotation Up (Start/End)
        cmds.setAttr(f"{handle}.dWorldUpAxis", 3)  # the joint's +Z
        cmds.setAttr(f"{handle}.dWorldUpVector", 0, 0, 1)
        cmds.setAttr(f"{handle}.dWorldUpVectorEnd", 1, 0, 0)
        cmds.connectAttr(f"{up_s}.worldMatrix[0]", f"{handle}.dWorldUpMatrix")
        cmds.connectAttr(f"{up_e}.worldMatrix[0]", f"{handle}.dWorldUpMatrixEnd")
        graph, rec = self._spline_record()
        roles = {src["role"]: src["id"] for src in rec.sources}
        self.assertEqual(roles.get("up_start"), "/rig/tw_up_s")
        self.assertEqual(roles.get("up_end"), "/rig/tw_up_e")
        self.assertEqual(rec.params.get("aim_axis"), [1.0, 0.0, 0.0])
        self.assertEqual(rec.params.get("up_axis"), [0.0, 0.0, 1.0])
        self.assertEqual(
            rec.params.get("up_ref"),
            {
                "kind": "object_axis",
                "role": "up_start",
                "axis": [0.0, 0.0, 1.0],
                "end": {"role": "up_end", "axis": [1.0, 0.0, 0.0]},
            },
        )
        twist = dict(rec.params["twist"])
        self.assertAlmostEqual(twist.pop("end"), 15.0, places=9)  # read as radians
        self.assertEqual(
            twist,
            {
                "distribution": "linear",
                "roll": {"plug": "/rig/tw_ctrl.roll"},
                "start": 0.0,
            },
        )
        self.assertEqual(graph.problems(), [])

    def test_a_spline_twist_no_target_builds_is_named_not_flattened(self):
        # Modes the hub has no exact words for are named, so a target that does
        # not declare them bakes the chain instead of building it wrong.
        handle = self._spline_handle("tm")
        cmds.setAttr(f"{handle}.dTwistControlEnable", True)
        fed = {kind: cmds.createNode(kind, name=f"tm_{kind}") for kind in ("ramp", "checker")}
        cases = [
            ({"dWorldUpType": 0}, "up_ref", {"kind": "axis", "vector": [0.0, 1.0, 0.0]}),
            ({"dWorldUpType": 7}, "up_ref", {"kind": "relative"}),
            # nothing connected: Maya turns it by the matrix left there, one direction
            ({"dWorldUpType": 3}, "up_ref", {"kind": "axis", "vector": [0.0, 1.0, 0.0]}),
            ({"dWorldUpType": 0, "dWorldUpAxis": 2}, "up_axis_closest", True),
            ({"dTwistValueType": 2}, "twist.end", 0.0),  # nothing connected
            ({"dTwistValueType": 2, "dTwistRamp": "ramp"}, "twist.distribution", "ramp"),
            ({"dTwistValueType": 2, "dTwistRamp": "checker"}, "twist.distribution", "texture"),
            # Start/End leaves the FIRST joint out of its ramp (measured):
            ({"dTwistValueType": 1, "dTwistStart": 20.0}, "twist.distribution", "start_end"),
            ({"dTwistValueType": 1, "dTwistStart": 0.0, "dTwistEnd": 40.0}, "twist.end", 40.0),
        ]
        for attrs, path, expected in cases:
            with self.subTest(attrs=attrs):
                for attr in ("dWorldUpType", "dWorldUpAxis", "dTwistValueType"):
                    cmds.setAttr(f"{handle}.{attr}", 0)
                for attr, value in attrs.items():
                    if attr == "dTwistRamp":
                        cmds.connectAttr(f"{fed[value]}.outColor", f"{handle}.{attr}", force=True)
                    else:
                        cmds.setAttr(f"{handle}.{attr}", value)
                _graph, rec = self._spline_record()
                value = rec.params
                for key in path.split("."):
                    value = value.get(key) if isinstance(value, dict) else None
                self.assertEqual(value, expected)

    def test_a_skin_binding_is_a_points_record_naming_its_influences(self):
        # The BINDING, not the weights: which joints deform which geometry, so
        # the deformer edge is a graph edge the component rule can see.
        (rec,) = self._records("points", "skin")
        self.assertEqual(rec.target, {"id": "/rig/skin_mesh", "points": "all"})
        self.assertEqual(
            [s["id"] for s in rec.sources], ["/rig/j1", "/rig/j1/j2", "/rig/j1/j2/j3"]
        )
        self.assertEqual({s["role"] for s in rec.sources}, {"influence"})
        self.assertEqual(rec.params, {"geometry": "mesh"})
        self.assertIn("skinCluster:skin1", rec.provenance)

    def test_set_driven_key_is_a_curve_and_math_is_a_linear(self):
        (curve,) = self._records("channel", "curve")
        self.assertEqual(curve.target, "/rig/driven.scale.x")
        self.assertEqual(curve.sources[0]["plug"], "/rig/ctrl_a.stretch")
        self.assertEqual(
            [p[:2] for p in curve.params["points"]], [[0.0, 0.0], [1.0, 5.0]]
        )
        (linear,) = [r for r in self._records("channel", "linear") if "multiplyDivide:md1" in r.provenance]
        self.assertEqual(linear.target, "/rig/aimed.scale.y")
        self.assertEqual(linear.params, {"scale": 2.0, "offset": 0.0})

    def test_an_expression_reading_the_clock_reads_it_as_a_source(self):
        """2026-12-20: it used to be opaque, and cross baked. Since 2026-12-24 the frame is a
        source like any other, and the expression says what it sets."""
        (said,) = [r for r in self._records("channel", "expr") if r.target == "/rig/aimed.scale.z"]
        self.assertEqual(said.provenance, ["expression:expr1"])
        self.assertIn("clock", [source.get("measure") for source in said.sources])

    def test_chained_math_is_accounted_for_not_called_inert(self):
        # md2 -> bc1 -> cond1 -> driven.scaleZ: ONE expression states the
        # chain, and names all three as what it was read from.
        self.assertEqual(self.data["source"]["inert"], {})
        (rec,) = [
            r for r in self._records("channel", "expr") if r.target == "/rig/driven.scale.z"
        ]
        self.assertEqual(
            set(rec.provenance),
            {"multiplyDivide:md2", "blendColors:bc1", "condition:cond1"},
        )
        self.assertEqual(rec.sources, [{"plug": "/rig/ctrl_a.stretch", "role": "a"}])

    def test_an_offset_parent_network_is_one_matrix_record(self):
        (rec,) = self._records("transform", "matrix")
        self.assertEqual(rec.target, {"id": "/rig/up_obj", "channels": ["offset_parent"]})
        self.assertEqual(rec.params["expr"], "a")
        self.assertEqual(rec.sources, [{"id": "/rig/ctrl_a", "role": "a"}])
        self.assertEqual(rec.provenance, ["multMatrix:mm1"])


class _Evaluate:
    """Evaluate a graph's composed records against the scene they came from:
    the schema's expression grammar, by its own definition, over the values
    Maya holds now. What the conformance tests below compare to Maya's plugs."""

    FUNCTIONS = {
        **{name: getattr(math, name) for name in ("sin", "cos", "tan", "sqrt", "floor", "ceil", "atan2")},
        "abs": abs,
        "min": min,
        "max": max,
        "clamp": lambda x, lo, hi: min(max(x, lo), hi),
        "lerp": lambda a, b, t: a + (b - a) * t,
        "select": lambda c, a, b: a if c else b,
    }

    def __init__(self, data):
        self.paths = {n["id"]: n.get("path") for n in data["nodes"]}
        self.records = {
            r["target"]["id"]: r
            for r in data["records"]
            if r["op"] == "matrix" and r["target"]["channels"] == ["world"]
        }

    def _maya_plug(self, plug):
        node_id, channel = RigGraph.split_plug(plug)
        head, _, axis = channel.partition(".")  # `translate.x` -> `translateX`
        return f"{self.paths[node_id]}.{head}{axis.upper()}"

    def world(self, node_id):
        import maya.api.OpenMaya as om

        if node_id in self.records:
            return self.matrix(self.records[node_id])
        return om.MMatrix(cmds.getAttr(f"{self.paths[node_id]}.worldMatrix[0]"))

    def _source_value(self, source):
        import maya.api.OpenMaya as om

        if "plug" in source:
            return float(cmds.getAttr(self._maya_plug(source["plug"])))
        if source.get("measure") == "distance":
            a = om.MTransformationMatrix(self.world(source["id"])).translation(om.MSpace.kWorld)
            b = om.MTransformationMatrix(self.world(source["to"])).translation(om.MSpace.kWorld)
            return (a - b).length()
        if source.get("measure") == "clock":
            return float(cmds.currentTime(query=True))
        if source.get("measure") == "arc_length":
            shape = cmds.listRelatives(self.paths[source["id"]], shapes=True, fullPath=True)[0]
            fn = om.MFnNurbsCurve(om.MSelectionList().add(shape).getDagPath(0))
            length = fn.length()  # object space
            scale = om.MTransformationMatrix(self.world(source["id"])).scale(om.MSpace.kWorld)[0]
            if source.get("space"):
                scale /= om.MTransformationMatrix(self.world(source["space"])).scale(om.MSpace.kWorld)[0]
            return length * scale
        return om.MMatrix(self.world(source["id"]))

    def scalar(self, record):
        names, params = {s["role"]: self._source_value(s) for s in record["sources"]}, record["params"]
        if record["op"] == "linear":
            return next(iter(names.values())) * params["scale"] + params["offset"]
        return float(eval(params["expr"], {"__builtins__": {}}, {**self.FUNCTIONS, **names}))

    def matrix(self, record):
        import maya.api.OpenMaya as om

        def blend(a, b, t):
            ta, tb = om.MTransformationMatrix(a), om.MTransformationMatrix(b)
            out = om.MTransformationMatrix()
            out.setTranslation(
                ta.translation(om.MSpace.kWorld) * (1 - t) + tb.translation(om.MSpace.kWorld) * t,
                om.MSpace.kWorld,
            )
            out.setRotation(om.MQuaternion.slerp(ta.rotation(True), tb.rotation(True), t))
            sa, sb = ta.scale(om.MSpace.kWorld), tb.scale(om.MSpace.kWorld)
            out.setScale([x + (y - x) * t for x, y in zip(sa, sb)], om.MSpace.kWorld)
            return out.asMatrix()

        names = {s["role"]: self._source_value(s) for s in record["sources"]}
        for index, values in enumerate(record["params"].get("constants") or []):
            names[f"k{index}"] = om.MMatrix(values)
        scope = {**self.FUNCTIONS, **names, "inverse": lambda m: m.inverse(), "blend": blend}
        return eval(record["params"]["expr"], {"__builtins__": {}}, scope)


class TestComposedNetworks(MayaTkTestCase):
    """A utility-node network ending in a DAG plug is ONE record stated in the
    schema's grammar (``channel/expr``, ``transform/matrix``), and the record
    evaluates to what Maya computes -- the conformance check for every node
    template the extractor composes, measures and matrices included."""

    def _assert_conforms(self, data, places=4):
        import maya.api.OpenMaya as om

        evaluate = _Evaluate(data)
        checked = 0
        for record in data["records"]:
            if record["op"] in ("expr", "linear"):
                want = float(cmds.getAttr(evaluate._maya_plug(record["target"])))
                self.assertAlmostEqual(evaluate.scalar(record), want, places=places, msg=record)
                checked += 1
            elif record["op"] == "matrix" and record["target"]["channels"] == ["offset_parent"]:
                path = evaluate.paths[record["target"]["id"]]
                want = om.MMatrix(cmds.getAttr(f"{path}.offsetParentMatrix"))
                got = evaluate.matrix(record)
                for i in range(4):
                    for j in range(4):
                        self.assertAlmostEqual(got[i * 4 + j], want[i * 4 + j], places=places, msg=record)
                checked += 1
        return checked

    def test_every_math_template_states_what_maya_computes(self):
        ctrl = cmds.spaceLocator(name="ctrl")[0]
        cmds.setAttr(f"{ctrl}.translate", 1.5, -2.0, 0.75)
        cmds.setAttr(f"{ctrl}.rotateZ", 30.0)
        cmds.addAttr(ctrl, longName="mode", attributeType="enum", enumName="off:on:both", keyable=True)
        cmds.setAttr(f"{ctrl}.mode", 2)
        out = cmds.group(empty=True, name="out")
        nodes = {}
        for op in (1, 2, 3):
            md = nodes[f"md{op}"] = cmds.createNode("multiplyDivide", name=f"md{op}")
            cmds.setAttr(f"{md}.operation", op)
            cmds.connectAttr(f"{ctrl}.translateX", f"{md}.input1X")
            cmds.setAttr(f"{md}.input2X", 0.5 if op == 3 else 3.0)
        pma = cmds.createNode("plusMinusAverage", name="pma")
        cmds.setAttr(f"{pma}.operation", 2)
        cmds.connectAttr(f"{nodes['md1']}.outputX", f"{pma}.input1D[0]")
        cmds.connectAttr(f"{nodes['md2']}.outputX", f"{pma}.input1D[1]")
        cmds.setAttr(f"{pma}.input1D[2]", 0.25)
        avg = cmds.createNode("plusMinusAverage", name="avg")
        cmds.setAttr(f"{avg}.operation", 3)
        cmds.connectAttr(f"{ctrl}.translate", f"{avg}.input3D[0]")
        cmds.setAttr(f"{avg}.input3D[1]", 1, 2, 3, type="double3")
        cond = cmds.createNode("condition", name="cond")
        cmds.connectAttr(f"{ctrl}.mode", f"{cond}.firstTerm")
        cmds.setAttr(f"{cond}.secondTerm", 2)
        cmds.connectAttr(f"{nodes['md3']}.outputX", f"{cond}.colorIfTrueR")
        clamp = cmds.createNode("clamp", name="clamp")
        cmds.connectAttr(f"{pma}.output1D", f"{clamp}.inputR")
        cmds.setAttr(f"{clamp}.minR", -1)
        cmds.setAttr(f"{clamp}.maxR", 1)
        bc = cmds.createNode("blendColors", name="bc")
        cmds.connectAttr(f"{cond}.outColorR", f"{bc}.color1R")
        cmds.connectAttr(f"{clamp}.outputR", f"{bc}.color2R")
        cmds.setAttr(f"{bc}.blender", 0.3)
        rev = cmds.createNode("reverse", name="rev")
        cmds.connectAttr(f"{bc}.outputR", f"{rev}.inputX")
        adl = cmds.createNode("addDoubleLinear", name="adl")
        cmds.connectAttr(f"{rev}.outputX", f"{adl}.input1")
        cmds.connectAttr(f"{ctrl}.translateY", f"{adl}.input2")
        mdl = cmds.createNode("multDoubleLinear", name="mdl")
        cmds.connectAttr(f"{ctrl}.rotateZ", f"{mdl}.input1")  # through a unit conversion
        cmds.setAttr(f"{mdl}.input2", 2.0)
        bta = cmds.createNode("blendTwoAttr", name="bta")
        cmds.connectAttr(f"{adl}.output", f"{bta}.input[0]")
        cmds.connectAttr(f"{mdl}.output", f"{bta}.input[1]")
        cmds.setAttr(f"{bta}.attributesBlender", 0.6)
        cmds.connectAttr(f"{bta}.output", f"{out}.translateX")
        cmds.connectAttr(f"{avg}.output3Dy", f"{out}.translateY")
        cmds.connectAttr(f"{adl}.output", f"{out}.rotateY")  # into an angle
        data = _read()
        self.assertEqual(RigGraph.from_dict(data).coverage()["unaccounted"], 0)
        self.assertEqual([r for r in data["records"] if r["shape"] == "opaque"], [])
        self.assertEqual(self._assert_conforms(data), 3)

    def test_an_expression_states_each_plug_it_sets_as_maya_computes(self):
        """Bug: every expression was opaque, so a rig's expression (a bobbing
        prop, a wheel's turn) crossed to Blender as the bake, and a control
        posed there left it still. Fixed: 2026-12-14"""
        ctrl = cmds.spaceLocator(name="ctrl")[0]
        cmds.addAttr(ctrl, longName="spin", attributeType="double", keyable=True)
        cmds.setAttr(f"{ctrl}.spin", 70.0)
        cmds.setAttr(f"{ctrl}.translate", 3.0, 0.5, -1.0)
        cmds.setAttr(f"{ctrl}.rotateZ", 30.0)
        bob, wheel, timed = (cmds.group(empty=True, name=n) for n in ("bob", "wheel", "timed"))
        cmds.expression(
            name="bob_EXP",
            string=f"// bobs\n{bob}.translateY = sin({ctrl}.spin * 0.05) * 3 + {ctrl}.translateX;\n"
            f"{bob}.translateZ = clamp(-1, 1, {ctrl}.tz * 2);",
        )
        cmds.expression(
            name="wheel_EXP",
            string=f"float $distance = {ctrl}.translateX;\nfloat $around = 3.14159 * 2.0;\n"
            f"{wheel}.rotateX = ($distance / $around) * 360 + {ctrl}.rotateZ;",
        )
        cmds.expression(name="timed_EXP", string=f"{timed}.translateX = time * 2;")
        data = _read()
        self.assertEqual(RigGraph.from_dict(data).problems(), [])
        self.assertEqual(RigGraph.from_dict(data).coverage()["unaccounted"], 0)
        targets = {r["target"] for r in data["records"] if r["op"] == "expr"}
        self.assertEqual(targets, {"/bob.translate.y", "/bob.translate.z", "/wheel.rotate.x", "/timed.translate.x"})
        for frame in (1, 30):  # the last reads the clock
            cmds.currentTime(frame)
            self.assertEqual(self._assert_conforms(data), 4)

    def test_a_plain_wire_between_transforms_is_a_linear_record(self):
        """Bug: a wire with no driver node on it (``main.spin`` ->
        ``wired.rotateZ``, a unit conversion between) was in no census, so no
        record stated it: its target crossed as the bake alone. Fixed: 2026-12-14"""
        ctrl = cmds.spaceLocator(name="ctrl")[0]
        cmds.addAttr(ctrl, longName="spin", attributeType="double", keyable=True)
        wired = cmds.group(empty=True, name="wired")
        cmds.addAttr(wired, longName="level", attributeType="double", keyable=True)
        cmds.connectAttr(f"{ctrl}.spin", f"{wired}.rotateZ")  # Maya puts a unit conversion between
        cmds.connectAttr(f"{ctrl}.translateX", f"{wired}.translateY")
        cmds.connectAttr(f"{ctrl}.spin", f"{wired}.level")
        cmds.select(clear=True)
        cmds.joint(name="j1"), cmds.joint(name="j2", position=(0, 2, 0))  # scale -> inverseScale
        data = _read()
        self.assertEqual(RigGraph.from_dict(data).problems(), [])
        wires = {
            r["target"]: (r["sources"][0]["plug"], r["params"]["scale"], r["params"]["offset"])
            for r in data["records"]
            if r["op"] == "linear"
        }
        self.assertEqual(set(wires), {"/wired.rotate.z", "/wired.translate.y", "/wired.level"})
        self.assertEqual(wires["/wired.translate.y"], ("/ctrl.translate.x", 1.0, 0.0))
        self.assertEqual(wires["/wired.level"], ("/ctrl.spin", 1.0, 0.0))
        plug, scale, offset = wires["/wired.rotate.z"]
        self.assertEqual((plug, offset), ("/ctrl.spin", 0.0))
        self.assertAlmostEqual(scale, 1.0, places=12, msg="70 is 70 degrees, as Maya shows it")

    def test_matrix_networks_and_measures_state_what_maya_computes(self):
        cmds.loadPlugin("matrixNodes", quiet=True)  # inverseMatrix is a plugin node
        rig = cmds.group(empty=True, name="rig")
        cmds.setAttr(f"{rig}.translate", 3, 1, -2)
        cmds.setAttr(f"{rig}.rotateY", 25)
        cmds.setAttr(f"{rig}.scale", 2, 2, 2)
        a = cmds.parent(cmds.spaceLocator(name="a")[0], rig)[0]
        b = cmds.parent(cmds.spaceLocator(name="b")[0], rig)[0]
        cmds.setAttr(f"{a}.translate", 1, 2, 3)
        cmds.setAttr(f"{a}.rotateX", 40)
        cmds.setAttr(f"{b}.translate", -2, 0.5, 1)
        cmds.addAttr(b, longName="w", attributeType="double", keyable=True)
        cmds.setAttr(f"{b}.w", 0.4)
        driven = cmds.parent(cmds.group(empty=True, name="driven"), rig)[0]
        mm = cmds.createNode("multMatrix", name="mm")
        cmds.setAttr(f"{mm}.matrixIn[0]", [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0.5, 0, 0, 1], type="matrix")
        cmds.connectAttr(f"{a}.worldMatrix[0]", f"{mm}.matrixIn[1]")
        cmds.connectAttr(f"{rig}.worldInverseMatrix[0]", f"{mm}.matrixIn[2]")
        inv = cmds.createNode("inverseMatrix", name="inv")
        cmds.connectAttr(f"{b}.worldMatrix[0]", f"{inv}.inputMatrix")
        blend = cmds.createNode("blendMatrix", name="blend")
        cmds.connectAttr(f"{mm}.matrixSum", f"{blend}.inputMatrix")
        cmds.connectAttr(f"{inv}.outputMatrix", f"{blend}.target[0].targetMatrix")
        cmds.connectAttr(f"{b}.w", f"{blend}.target[0].weight")
        cmds.connectAttr(f"{blend}.outputMatrix", f"{driven}.offsetParentMatrix")
        dist = cmds.createNode("distanceBetween", name="dist")
        cmds.connectAttr(f"{mm}.matrixSum", f"{dist}.inMatrix1")
        cmds.connectAttr(f"{b}.worldMatrix[0]", f"{dist}.inMatrix2")
        cmds.setAttr(f"{dist}.point2", 0, 1, 0)
        curve = cmds.parent(cmds.curve(name="crv", d=3, p=[(0, 0, 0), (1, 2, 0), (3, 2, 1), (4, 0, 2)]), rig)[0]
        info = cmds.createNode("curveInfo", name="info")
        geo = cmds.createNode("transformGeometry", name="geo")
        shape = cmds.listRelatives(curve, shapes=True)[0]
        cmds.connectAttr(f"{shape}.worldSpace[0]", f"{geo}.inputGeometry")
        cmds.connectAttr(f"{rig}.worldInverseMatrix[0]", f"{geo}.transform")
        cmds.connectAttr(f"{geo}.outputGeometry", f"{info}.inputCurve")
        add = cmds.createNode("plusMinusAverage", name="add")
        cmds.connectAttr(f"{dist}.distance", f"{add}.input1D[0]")
        cmds.connectAttr(f"{info}.arcLength", f"{add}.input1D[1]")
        cmds.connectAttr(f"{add}.output1D", f"{driven}.scaleX")
        data = _read()
        self.assertEqual(RigGraph.from_dict(data).problems(), [])
        self.assertEqual(RigGraph.from_dict(data).coverage()["unaccounted"], 0)
        self.assertEqual([r for r in data["records"] if r["shape"] == "opaque"], [])
        # curveInfo's arc length is single precision: 3 places, not 4.
        self.assertEqual(self._assert_conforms(data, places=3), 2)
        (expr,) = [r for r in data["records"] if r["op"] == "expr"]
        measures = {s["measure"]: s for s in expr["sources"]}
        self.assertEqual(measures["arc_length"]["space"], "/rig")
        self.assertTrue(measures["distance"]["id"].startswith("#"))

    def test_an_aim_says_its_offset_never_a_turn_lost(self):
        # Bug/Fixed 2026-12-14: the reader dropped an aim's offset, and the
        # check compares positions, which the offset does not move. A record
        # of the aim says it since 2026-12-22; it was opaque, and baked.
        target = cmds.spaceLocator(name="target")[0]
        cmds.setAttr(f"{target}.translate", 5, 2, 0)
        plain, turned = (cmds.group(empty=True, name=n) for n in ("plain", "turned"))
        cmds.aimConstraint(target, plain)
        cmds.aimConstraint(target, turned, offset=(0, 30, 0))
        data = _read()
        self.assertEqual(RigGraph.from_dict(data).coverage()["unaccounted"], 0)
        ops = {
            node: record["op"]
            for record in data["records"]
            for node in RigGraph.from_dict({**data, "records": [record]}).records[0].target_ids()
        }
        self.assertEqual((ops["/plain"], ops["/turned"]), ("aim", "aim"))
        offsets = {r["target"]["id"]: r["params"].get("offset") for r in data["records"]}
        self.assertIsNone(offsets["/plain"])
        np.testing.assert_allclose(offsets["/turned"]["rotate"], (0, 30, 0), atol=1e-6)

    def test_a_math_nodes_message_wire_is_a_reference_never_an_operand(self):
        # Bug/Fixed 2026-12-14: the Articulated Rig's slide wires its
        # multiplyDivide's ``message`` to the rig's record; the reader composed
        # that wire as an output, asked for ``input1e`` and raised, so the
        # Scene Exporter's apparatus pass failed and shipped the controls.
        ctrl = cmds.spaceLocator(name="ctrl")[0]
        cmds.select(clear=True)
        slide = cmds.joint(name="slide")
        md = cmds.createNode("multiplyDivide", name="slide_tx_MD")
        cmds.setAttr(f"{md}.input2X", 2.0)
        cmds.connectAttr(f"{ctrl}.translateX", f"{md}.input1X")
        cmds.connectAttr(f"{md}.outputX", f"{slide}.translateX")
        record = cmds.group(empty=True, name="rig_record")
        cmds.addAttr(record, longName="drivers", attributeType="message", multi=True)
        cmds.connectAttr(f"{md}.message", f"{record}.drivers[0]")
        data = _read()
        graph = RigGraph.from_dict(data)
        self.assertEqual(graph.coverage()["unaccounted"], 0)
        (linear,) = [r for r in data["records"] if r["op"] == "linear"]
        self.assertEqual(linear["params"], {"scale": 2.0, "offset": 0.0})
        self.assertFalse([r for r in data["records"] if r["op"] == "opaque"])

    def test_a_set_driven_key_on_a_measure_is_a_curve_reading_that_measure(self):
        # Bug/Fixed 2026-12-14: a Telescope Rig keys its segments on the distance
        # between its ends; with no plug carrying the driver straight, the curve
        # read as opaque and the rig shipped baked.
        rig = cmds.group(empty=True, name="rig")
        a = cmds.parent(cmds.spaceLocator(name="a")[0], rig)[0]
        b = cmds.parent(cmds.spaceLocator(name="b")[0], rig)[0]
        cmds.setAttr(f"{b}.translate", 0, 4, 0)
        driven = cmds.parent(cmds.group(empty=True, name="driven"), rig)[0]
        dist = cmds.createNode("distanceBetween", name="dist")
        cmds.connectAttr(f"{a}.worldMatrix[0]", f"{dist}.inMatrix1")
        cmds.connectAttr(f"{b}.worldMatrix[0]", f"{dist}.inMatrix2")
        for length, value in ((2.0, 0.0), (6.0, 3.0)):
            cmds.setDrivenKeyframe(
                f"{driven}.translateY",
                currentDriver=f"{dist}.distance",
                driverValue=length,
                value=value,
            )
        data = _read()
        self.assertEqual(RigGraph.from_dict(data).problems(), [])
        self.assertEqual(RigGraph.from_dict(data).coverage()["unaccounted"], 0)
        self.assertEqual([r for r in data["records"] if r["shape"] == "opaque"], [])
        (curve,) = [r for r in data["records"] if r["op"] == "curve"]
        self.assertEqual(curve["target"], "/rig/driven.translate.y")
        (source,) = curve["sources"]
        self.assertEqual(source["measure"], "distance")
        self.assertEqual({source["id"], source["to"]}, {"/rig/a", "/rig/b"})
        self.assertEqual(
            [p[:2] for p in curve["params"]["points"]], [[2.0, 0.0], [6.0, 3.0]]
        )


def _humanik(cmds):
    """A stock HumanIK character: skeleton + control rig + the control rig set
    as the character's SOURCE, which is what wires the solver into the joints.

    Maya's OWN bundled character system, generated headless in under a second --
    real-world rig complexity with no asset to download, no license to carry and
    no drift from a vendored binary. Returns the character node, or None when
    this Maya cannot provide HumanIK.
    """
    import maya.mel as mel

    try:
        for plug in ("mayaHIK", "mayaCharacterization", "OneClick"):
            cmds.loadPlugin(plug, quiet=True)
        for module in (
            "hikGlobalUtils",
            "hikCharacterControlsUI",
            "hikDefinitionOperations",
        ):
            mel.eval('source "{}.mel";'.format(module))
        from maya.app.quickRig import quickRigUI
    except Exception:
        return None
    # No scene wipe here: `MayaTkTestCase.setUp` already did the ONE per-test
    # reset the harness budgets for.
    character = mel.eval('hikCreateCharacter("probeChar")')
    quickRigUI.createHikSkeleton(
        character,
        {
            "NeckCount": 1,
            "ShoulderCount": 1,
            "SpineCount": 3,
            "WantIndexFinger": 1,
            "WantMiddleFinger": 1,
            "WantRingFinger": 1,
            "WantPinkyFinger": 1,
            "WantThumb": 1,
            "WantHipsTranslation": 1,
        },
    )
    quickRigUI.hikCreateControlRig(character)
    # Unsourced, HIK connects to nothing; sourcing it is the production state.
    mel.eval(
        'hikSetCurrentCharacter("{0}"); hikUpdateCharacterList(); '
        'hikSetCharacterInput("{0}", "{0}");'.format(character)
    )
    return character


class TestAReferencedRig(MayaTkTestCase):
    """What a scene changes of a rig it references is kept apart in its file, by Maya."""

    #: What a scene does to the rigs it references, each as a person would.
    NAMES = ("a:root", "a:ctl", "a:box", "b:root", "b:ctl", "b:box", "c:root", "c:ctl", "m:in:ctl", "pre_ctl", "ctl", "hat", "ball")

    def _rig(self, path, linear):
        cmds.file(new=True, force=True)
        root, box = cmds.group(empty=True, name="root"), cmds.polyCube(name="box", constructionHistory=False)[0]
        ctl, lead = cmds.circle(name="ctl")[0], cmds.spaceLocator(name="lead")[0]
        cmds.parent(box, ctl, root)
        cmds.setAttr(f"{lead}.tx", 9)
        cmds.connectAttr(f"{lead}.tx", f"{ctl}.ty")
        cmds.pointConstraint(ctl, box, maintainOffset=True)
        cmds.setAttr(f"{ctl}.rz", lock=True)
        cmds.currentUnit(linear=linear)
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)

    def test_a_scene_of_them_is_read_as_maya_shows_it(self):
        with tempfile.TemporaryDirectory(prefix="rig_reading_") as folder:
            rig, mid, shot = (f"{folder}/{name}.ma".replace("\\", "/") for name in ("rig", "mid", "shot"))
            self._rig(rig, "meter")
            cmds.file(new=True, force=True)
            cmds.file(rig, reference=True, namespace="in")
            cmds.setKeyframe("in:ctl", attribute="tz", time=1, value=3)
            cmds.file(rename=mid)
            cmds.file(save=True, type="mayaAscii", force=True)

            cmds.file(new=True, force=True)
            for space in ("a", "b", "c", "off"):
                cmds.file(rig, reference=True, namespace=space)
            cmds.file(mid, reference=True, namespace="m")
            cmds.file(rig, reference=True, renamingPrefix="pre")
            cmds.file(rig, reference=True, namespace=":")
            cmds.file(unloadReference="offRN")
            cmds.disconnectAttr("a:lead.tx", "a:ctl.ty")
            cmds.setAttr("a:ctl.ty", 2)
            cmds.setAttr("a:ctl.rz", lock=False)
            cmds.setAttr("a:ctl.rz", 30)
            for frame, value in ((1, 0), (10, 7)):
                cmds.setKeyframe("b:ctl", attribute="tx", time=frame, value=value)
            cmds.connectAttr("a:lead.tx", "b:ctl.tz")
            cmds.connectAttr("pre_lead.tx", "pre_ctl.tz")
            cmds.addAttr("b:ctl", longName="howFar", shortName="hf", attributeType="double", keyable=True)
            cmds.setAttr("b:ctl.howFar", 3)
            cmds.group("c:root", name="under")
            cmds.setAttr("under.tz", 4)
            cmds.setAttr("m:in:root.ty", 6)
            cmds.parent(cmds.spaceLocator(name="hat")[0], "a:ctl", relative=True)
            cmds.setAttr("hat.ty", 1)
            cmds.parentConstraint("a:ctl", cmds.polySphere(name="ball")[0])
            cmds.file(rename=shot)
            cmds.file(save=True, type="mayaAscii", force=True)

            scene = MaText.load(shot)
            values = MaEval(scene)
            for frame in (1, 5, 10):
                cmds.currentTime(frame)
                values.go(frame)
                for name in self.NAMES:
                    (node,) = scene.find(name)
                    theirs = cmds.xform(name, query=True, worldSpace=True, matrix=True)
                    for mine, real in zip(values.world(node), theirs):
                        self.assertAlmostEqual(mine, real, 4, f"{name} at {frame}")
            self.assertEqual(values.number(scene.find("b:ctl")[0], "howFar"), 3.0)
            self.assertFalse(scene.find("off:root"), "a reference nobody loaded is not read")
            self.assertFalse([node.name for node in scene.nodes.values() if node.type in ("reference", "fosterParent")])
            self.assertEqual(scene.missing, [])


class TestHumanIKRig(MayaTkTestCase):
    """A real, third-party-authored rig: Maya's bundled HumanIK.

    The procedural fixture above is ours, so it can only ever test what we
    already thought of. HumanIK is not ours and drives a skeleton the one way
    the extractor did not look -- a solver network, no constraint anywhere.
    Measured when this test was written: 63 joints, 567 driven joint plugs, and
    the extractor read ZERO records while ``coverage()`` answered ``0
    unaccounted`` -- a graph claiming to be complete with the whole rig missing.
    """

    def setUp(self):
        super().setUp()
        self.character = _humanik(cmds)
        if not self.character:
            self.skipTest("HumanIK is unavailable in this Maya")
        self.data = _read()
        self.graph = RigGraph.from_dict(self.data)

    def test_the_skeleton_is_driven_at_all(self):
        # Guards the fixture itself: unsourced, HIK wires nothing, and every
        # assertion below would pass against a rig that does not exist.
        # HIK wires the COMPONENT plugs (`HIKState2SK1.HipsTx -> Hips.translateX`),
        # never the compound, so a check on `.translate` reads zero on a fully
        # driven skeleton -- which is exactly what it did when this was written.
        driven = [
            j
            for j in cmds.ls(type="joint") or []
            if any(
                cmds.listConnections(
                    "{}.{}{}".format(j, channel, axis),
                    source=True,
                    destination=False,
                )
                for channel in ("translate", "rotate")
                for axis in "XYZ"
            )
        ]
        self.assertGreater(len(cmds.ls(type="joint") or []), 20)
        self.assertGreater(len(driven), 20)

    def test_a_solver_driven_skeleton_is_accounted_for_never_silently_empty(self):
        self.assertEqual(self.graph.problems(), [])
        self.assertGreater(len(self.graph.records), 0, "the whole rig read as nothing")
        cov = self.graph.coverage()
        self.assertGreater(cov["seen"], 0, "nothing censused: coverage cannot promise")
        self.assertEqual(cov["unaccounted"], 0, cov)
        self.assertEqual(cov["uncensused"], {}, cov)

    def test_the_joints_the_solver_moves_are_named_by_a_record(self):
        moved = {i for r in self.graph.records for i in r.target_ids()}
        self.assertTrue(
            any(i.endswith("_Hips") for i in moved),
            "the solver's own targets are missing from every record: {}".format(
                sorted(moved)[:6]
            ),
        )
        solver = [
            r
            for r in self.graph.records
            if any(p.startswith("HIKState2SK:") for p in r.provenance)
        ]
        self.assertTrue(solver, "HIKState2SK drove the skeleton and shipped no record")
        # 2026-12-20: one character record (it was opaque, and baked).
        self.assertEqual([(r.shape, r.op) for r in solver], [("transform", "character")])

    def test_the_plan_builds_the_character_never_bakes_it(self):
        from pythontk import MaRigBuilder, RigCapability, RigPlanner

        plan = RigPlanner.plan(self.graph, RigCapability.from_dict(MaRigBuilder.capability()))
        self.assertEqual(plan.bake, [], "a character Maya builds is built, never baked")
        self.assertEqual({e.reason for e in plan.report}, {"built"})
