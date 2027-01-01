# !/usr/bin/python
# coding=utf-8
"""Write what pythontk knows of HumanIK from Maya: its network and what its solve measures.

A character HumanIK solves from its control rig is a network of HumanIK's nodes, wired to
its skeleton, its controls and its effectors by the role each plays. A file that states one
must state that network (``ma_humanik_network.json.gz``). A limb reaching near full extension
lands with a give, the hips reaching part way turn and move by weights, and a digit's
joint bends one way about an axis, that no published formula states
(``ma_humanik_measured.json.gz``). All are harvested once from a
Maya that builds a character with every role HumanIK's character node declares, and
shipped::

    mayapy -m mayatk.env_utils._humanik_table
"""

import gzip
import json
import math
import os
from typing import Any, Dict, List, Optional, Sequence

import pythontk as ptk

from mayatk.core_utils.plugins._plugins import Plugins


class HumanIkTable:
    """Build the character :meth:`pythontk.MaHumanIk.network` is read from: every role
    HumanIK's character node declares, its keying groups made, its control rig its source.
    What a file says of it (:meth:`pythontk.MaHumanIk.network_of`) is pythontk's to read;
    a character with fewer roles is wired as this one restricted to its own (measured: a
    character of the quick rig's options, 2,400 of 2,400 wires; the transfer matrix's)."""

    #: The skeleton generator's counts at the most HumanIK holds; each of its switches on.
    COUNTS = {
        "SpineCount": 10, "NeckCount": 10, "ShoulderCount": 2, "FingerJointCount": 4, "ToeJointCount": 4,
        "NbUpperArmRollBones": 5, "NbLowerArmRollBones": 5, "NbUpperLegRollBones": 5, "NbLowerLegRollBones": 5,
    }  # fmt: skip
    #: The character node's message attributes that are no role.
    NOT_ROLES = frozenset(("message", "SkeletonGenerator", "propertyState"))
    #: Where the give is measured (``pythontk.MaHumanIk.landed``): each product of a middle
    #: joint's resist to full extension and its effector's stiffness, and each sum of its FK
    #: bend and the bend its reach alone needs (degrees).
    GIVE_PRODUCTS = (0.001, 0.0025, 0.005, 0.01, 0.02, 0.03, 0.05, 0.075, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0)
    GIVE_SUMS = tuple(5.0 * k for k in range(37))
    #: What the table is held to, measured apart from it: ``(limb, product, FK bend, reach's
    #: bend)``, the arm's, the bend split another way (past full reach, and between), and
    #: points between the table's, each bent a few degrees at least (a limb within a degree
    #: of straight lands by the solver's float noise); and how far each may land from what
    #: the table gives (degrees).
    GIVE_HELD = (
        (0, 0.05, 0.0, 20.0), (0, 0.5, 0.0, 45.0), (0, 1.0, 0.0, 30.0), (2, 0.5, 30.0, 0.0), (2, 0.1, 15.0, 0.0),
        (2, 0.35, 10.0, 27.0), (2, 0.0125, 0.0, 12.5), (0, 0.7, 17.0, 23.0),
    )  # fmt: skip
    GIVE_HELD_TO = 0.05
    #: The hips' reach (``pythontk.MaHumanIk.hips_tables``): each count of the solver's
    #: iterations it is measured at, the Chebyshev points it is measured at along each axis
    #: of each series (the stiffness, the angle, the turn reach; the reach), and the axis
    #: the effector turns about (the weights hold for any: measured).
    HIPS_PULLS = tuple(range(31))
    HIPS_POINTS = {"turn": (5, 7, 15), "place": (15,)}
    HIPS_DOMAINS = {"turn": ((0.0, 1.0), (0.0, 180.0), (0.0, 1.0)), "place": ((0.0, 1.0),)}
    HIPS_AXIS = (0.2, 0.1, 1.0)
    #: What the series are held to, measured apart from them: ``(pulls, stiffness, angle,
    #: turn reach, reach)``; and how far each may land from what they give (a turn, in
    #: degrees; the effector frame's share of the way, in parts).
    HIPS_HELD = ((10, 0.0, 37.0, 0.33, 0.41), (0, 0.6, 150.0, 0.8, 0.07), (25, 1.0, 95.0, 0.12, 0.9), (3, 0.25, 170.0, 0.55, 0.25), (10, 0.5, 5.0, 0.95, 0.6))
    HIPS_HELD_TO = (0.01, 1e-4)
    #: The FK's one-way joints (``pythontk.MaHumanIk.hinges``): how many turns each control
    #: is posed at, how far about each axis (degrees), their seed; how far a joint may stand
    #: from its control's turn and be free, and from the rule its axis gives and be held
    #: (degrees: HumanIK's own noise is 0.08).
    HINGE_POSES, HINGE_SPREAD, HINGE_SEED = 24, 85.0, 7
    HINGE_FREE_TO, HINGE_HELD_TO = 0.2, 0.2
    #: The measured file's parts, in the order they are measured: the hips first (they read
    #: the character's FK at rest), the give last (it leaves an effector reaching).
    PARTS = ("hips", "hinges", "give")

    def build(self) -> str:
        """Make a character with every role in the open scene, its control rig the source
        it solves from (HumanIK's "Control Rig"), and give its name.

        Raises:
            RuntimeError: Maya made fewer roles than the character node declares.
        """
        import maya.cmds as cmds
        import maya.mel as mel
        from maya.app.quickRig import quickRigUI

        for plugin in ("mayaHIK", "mayaCharacterization", "OneClick"):
            Plugins.load(plugin)
        for script in ("hikGlobalUtils", "hikCharacterControlsUI", "hikDefinitionOperations", "hikInputSourceUtils"):
            mel.eval(f'source "{script}.mel";')
        generator = cmds.createNode("HIKSkeletonGeneratorNode")
        switches = {attr: 1 for attr in cmds.listAttr(generator) if attr.startswith("Want")}
        cmds.delete(generator)
        cmds.optionVar(intValue=("hikCreateKeyingGroups", 1))
        character = mel.eval('hikCreateCharacter("c")')
        quickRigUI.createHikSkeleton(character, {**switches, **self.COUNTS})
        quickRigUI.hikCreateControlRig(character)
        mel.eval(f'hikSetCurrentCharacter("{character}"); hikUpdateCharacterList(); hikSetRigInput("{character}");')
        rows = ptk.MaNodeTypes.get().rows("HIKCharacterNode")
        declared = {attr for attr, row in rows.items() if row[1] == "message"} - self.NOT_ROLES
        made = {attr for attr in declared if cmds.listConnections(f"{character}.{attr}", source=True, destination=False)}
        if declared - made:
            raise RuntimeError(f"HumanIK made no {sorted(declared - made)}")
        return character

    def give(self, character: str) -> Dict[str, Any]:
        """Measure HumanIK's give on *character*'s left leg, as the table
        ``pythontk.MaHumanIk.landed`` reads: ``-ln W`` at each product and sum, where a middle
        joint bent *b* by its FK, whose reach alone would bend it *t*, lands at
        ``t + (b - t) W``. Each point: the FK straight, the effector on the line from the
        limb's root through its end, as far as bends it the sum.

        Raises:
            RuntimeError: the FK bends the limb otherwise than its control's turn, or a
                held point (:attr:`GIVE_HELD`) lands off the table: HumanIK's give is no
                longer this one.
        """
        values: List[List[float]] = []
        for product in self.GIVE_PRODUCTS:
            row: List[float] = []
            for total in self.GIVE_SUMS:
                kept = 1.0 - self._landed(character, ptk.MaHumanIk.LIMBS[2], product, 0.0, total) / total if total else 1.0
                # Given all the way, the measure is the solver's noise: the row goes on as it ran.
                row.append(math.log(1.0 / kept) if kept > 1e-6 else 2.0 * row[-1] - row[-2])
            values.append(row)
        table = {
            "about": (
                "HumanIK's give near full extension: -ln W, where a middle joint (a knee, an elbow) bent b by its FK, "
                "whose reach alone would bend it t, lands at t + (b - t) W; by the product of its resist to full "
                "extension (CtrlResistMaximumExtension<side><joint>) and its effector's stiffness, and by b + t "
                "(degrees). None where the product is 0. Harvested in Maya on the left leg; the arm, and the bend "
                "split otherwise, held to it."
            ),
            "named": ["product", "sum"],
            "axes": [list(self.GIVE_PRODUCTS), list(self.GIVE_SUMS)],
            "values": values,
        }
        missed = []
        for limb, product, fk, ik in self.GIVE_HELD:
            said = ptk.MaHumanIk.landed(fk, ik, product, table)
            got = self._landed(character, ptk.MaHumanIk.LIMBS[limb], product, fk, ik)
            if abs(got - said) > self.GIVE_HELD_TO:
                missed.append(f"{ptk.MaHumanIk.LIMBS[limb][1]} at {product} with {fk} and {ik}: {got:.4f}, the table {said:.4f}")
        if missed:
            raise RuntimeError("HumanIK's give is not the table's: " + "; ".join(missed))
        return table

    @staticmethod
    def _landed(character: str, limb: tuple, product: float, fk: float, ik: float) -> float:
        """The bend (degrees) *limb*'s middle joint lands at, its FK bent *fk* and its
        effector reaching where its reach alone bends it *ik* (past full reach at 0)."""
        import maya.cmds as cmds

        upper, middle, end, effector, stiff = limb

        def joint(role: str) -> str:
            return f"{character}_{role}"

        def control(role: str) -> str:
            return f"{character}_Ctrl_{role}"

        def at(node: str) -> list:
            return cmds.xform(node, query=True, worldSpace=True, translation=True)

        def bend(a, b, c) -> float:
            u, v = [b[i] - a[i] for i in range(3)], [c[i] - b[i] for i in range(3)]
            cos = sum(x * y for x, y in zip(u, v)) / (math.dist(a, b) * math.dist(b, c))
            return math.degrees(math.acos(max(-1.0, min(1.0, cos))))

        state = cmds.listConnections(f"{character}.propertyState", source=True, destination=False)[0]
        cmds.setAttr(f"{state}.{ptk.MaHumanIk.resist_plug(stiff)}", 1.0)
        cmds.setAttr(f"{control(stiff)}.stiffness", product)
        reach = f"{control(effector)}.reachTranslation"
        cmds.setAttr(reach, 0.0)
        cmds.setAttr(f"{control(effector)}.reachRotation", 0.0)
        cmds.setAttr(f"{control(middle)}.rotateZ", fk)
        root, knee, tip = at(joint(upper)), at(joint(middle)), at(joint(end))
        if abs(bend(root, knee, tip) - fk) > 1e-3:
            raise RuntimeError(f"{control(middle)}'s turn of {fk} bends {joint(middle)} {bend(root, knee, tip):.4f}")
        l1, l2 = math.dist(root, knee), math.dist(knee, tip)
        far = 1.01 * (l1 + l2) if not ik else math.sqrt(l1 * l1 + l2 * l2 + 2.0 * l1 * l2 * math.cos(math.radians(ik)))
        run = [b - a for a, b in zip(root, tip)]
        size = math.sqrt(sum(x * x for x in run))
        cmds.setAttr(reach, 1.0)
        cmds.xform(control(effector), worldSpace=True, translation=[a + x / size * far for a, x in zip(root, run)])
        return bend(at(joint(upper)), at(joint(middle)), at(joint(end)))

    def hips(self, character: str) -> Dict[str, Any]:
        """The hips of *character* reaching part way, measured: for each count of the
        solver's iterations, the share ``g`` (``w = x + x (1 - x) g``) of the hips' turn
        weight and the body's, by the hips' effector's stiffness, the angle between the
        hips' FK turn and the turn the effector gives them, and the turn reach; and of the
        effector frame's place weight, by the reach. Each a series
        (``pythontk.RigProgram.lookup``) of its values at Chebyshev points.

        Raises:
            RuntimeError: a held point (:attr:`HIPS_HELD`) lands farther than
                :attr:`HIPS_HELD_TO` from what the series give.
        """
        import maya.cmds as cmds

        probe = _HipsProbe(character)
        pulls = []
        for count in self.HIPS_PULLS:
            probe.pulls(count)
            turn, body = self._series(self.HIPS_DOMAINS["turn"], self.HIPS_POINTS["turn"], probe.turn_shares, 2)
            place = self._series(self.HIPS_DOMAINS["place"], self.HIPS_POINTS["place"], probe.place_share, 1)
            pulls.append({"turn": turn, "body": body, "place": place})
        table = {
            "about": (
                "HumanIK's hips reaching part way toward their effector: each weight w = x + x (1 - x) g, 0 at no reach "
                "x and 1 at whole reach, and g a Chebyshev series (pythontk.RigProgram.lookup): the hips' turn from their "
                "FK turn toward the turn the effector gives them (turn), the body's above them (body), and the "
                "effector's frame's place from where the FK hips put it toward the effector (place); one of each for "
                "every count of the solver's iterations (PullIterationCount, 0 to 30). Harvested in Maya; points "
                "between the series' held to them."
            ),
            "named": {"turn": ["stiffness", "angle", "reach"], "body": ["stiffness", "angle", "reach"], "place": ["reach"]},
            "pulls": pulls,
        }
        missed = []
        for count, stiffness, angle, reach, place_reach in self.HIPS_HELD:
            probe.pulls(count)
            held = pulls[count]
            for part, got in zip(("turn", "body"), probe.turn_shares((stiffness, angle, reach), weights=True)):
                said = reach + reach * (1.0 - reach) * ptk.RigProgram.lookup(held[part], stiffness, angle, reach)
                if abs(got - said) * angle > self.HIPS_HELD_TO[0]:
                    missed.append(f"the {part} at {count} pulls, {stiffness}, {angle}, {reach}: {got:.6f}, the series {said:.6f}")
            got = probe.place_share((place_reach,), weight=True)
            said = place_reach + place_reach * (1.0 - place_reach) * ptk.RigProgram.lookup(held["place"], place_reach)
            if abs(got - said) > self.HIPS_HELD_TO[1]:
                missed.append(f"the place at {count} pulls, {place_reach}: {got:.6f}, the series {said:.6f}")
        probe.pulls(ptk.MaHumanIk.property_default(ptk.MaHumanIk.PULLS))
        cmds.setAttr(f"{probe.effector}.stiffness", 0.0)
        if missed:
            raise RuntimeError("HumanIK's hips are not the series': " + "; ".join(missed))
        return table

    def hinges(self, character: str) -> Dict[str, Any]:
        """Find each joint of *character* HumanIK's FK bends one way, and its axis: every
        control but the hips' and the knees' and elbows' (their own hinge,
        ``pythontk.MaHumanIk.pose``), each in turn, posed at random. A joint that stands
        where its control's turn puts it (by their rest offset) on every pose is free; one
        that does not must be held by the rule ``pythontk.MaHumanIkHinges`` states, about
        one of the character's own axes, which is measured: the one that holds on every
        pose.

        Raises:
            RuntimeError: a joint that bends one way has no parent or child the character
                defines, or no axis holds it: HumanIK's hinge is no longer this one.
        """
        import random

        import maya.api.OpenMaya as om
        import maya.cmds as cmds

        hik = ptk.MaHumanIk
        for effector in cmds.ls(type="hikIKEffector"):  # the FK alone
            for plug in ("reachTranslation", "reachRotation", "pull"):
                cmds.setAttr(f"{effector}.{plug}", 0.0)
        rows = ptk.MaNodeTypes.get().rows("HIKCharacterNode")
        roles = {}
        for attr in sorted(attr for attr, row in rows.items() if row[1] == "message"):
            held = cmds.listConnections(f"{character}.{attr}", source=True, destination=False) or []
            if held and cmds.objectType(held[0], isAType="joint"):
                roles[cmds.ls(held[0], long=True)[0]] = attr
        turn = lambda node: om.MTransformationMatrix(om.MMatrix(cmds.getAttr(f"{node}.worldMatrix[0]"))).rotation(asQuaternion=True).asMatrix()  # noqa: E731

        def stance(role):
            r = om.MEulerRotation(*(math.radians(v) for v in cmds.getAttr(f"{character}.{role}R")[0])).asMatrix()
            return r, om.MVector(*cmds.getAttr(f"{character}.{role}T")[0])

        def apart(a, b) -> float:
            q = om.MTransformationMatrix(a * b.inverse()).rotation(asQuaternion=True)
            return math.degrees(2.0 * math.acos(min(1.0, abs(q.w))))

        axes = [om.MVector(*(s if i == k else 0.0 for i in range(3))) for k in range(3) for s in (1.0, -1.0)]
        middles = {limb[1] for limb in hik.LIMBS}
        found, missed, rng = {}, [], random.Random(self.HINGE_SEED)
        for joint, role in roles.items():
            control = f"{character}_Ctrl_{role}"
            if role in middles or role in ("Hips", hik.HIPS_PLACE) or not cmds.objExists(control):
                continue
            rest = cmds.getAttr(f"{control}.rotate")[0]
            parent = cmds.listRelatives(joint, parent=True, fullPath=True)
            above = roles.get(parent[0]) if parent else None
            ridden = f"{character}_Ctrl_{above}" if above and cmds.objExists(f"{character}_Ctrl_{above}") else None
            # The joint as its control turns it on its parent as the parent stands (a parent
            # held back by its own hinge carries it): each by its stance's offset from its control.
            offset = stance(role)[0] * turn(control).inverse()
            back = (stance(above)[0] * turn(ridden).inverse()).inverse() if ridden else None
            poses = []
            for _ in range(self.HINGE_POSES):
                cmds.setAttr(f"{control}.rotate", *(rng.uniform(-self.HINGE_SPREAD, self.HINGE_SPREAD) for _axis in range(3)))
                on = turn(parent[0]) if parent else om.MMatrix()
                fk = offset * turn(control) * turn(ridden).inverse() * back * on if ridden else offset * turn(control)
                poses.append((fk, turn(joint), on))
            cmds.setAttr(f"{control}.rotate", *rest)
            if max(apart(fk, got) for fk, got, _on in poses) <= self.HINGE_FREE_TO:
                continue
            below = [roles[kid] for kid in cmds.listRelatives(joint, children=True, type="joint", fullPath=True) or () if kid in roles]
            if above is None or len(below) != 1:
                missed.append(f"{role} bends one way, its parent {above} and children {below}")
                continue
            (into, at), (above_turn, above_at), (_kid, kid_at) = stance(role), stance(above), stance(below[0])
            cb = ((kid_at - at) * into.inverse()).normal()  # the child's bone, fixed in the joint
            pb = ((at - above_at) * above_turn.inverse()).normal()  # the parent's, fixed in it
            held = []
            for axis in axes:
                across = axis * into.inverse()
                across = across - cb * (across * cb)
                if across.length() < 1e-3:
                    continue
                h, worst = across.normal(), 0.0
                for fk, got, on in poses:
                    hw, cw, pw = h * fk, cb * fk, pb * on
                    if pw * (hw ^ cw) > 0.0:
                        onto = pw - hw * (pw * hw)
                        fk = fk * om.MQuaternion(math.atan2(hw * (cw ^ onto), cw * onto), hw).asMatrix()
                    worst = max(worst, apart(fk, got))
                held.append((worst, [axis.x, axis.y, axis.z]))
            worst, axis = min(held)
            if worst > self.HINGE_HELD_TO:
                missed.append(f"{role} bends one way about none of the character's axes: {worst:.3f} degrees at best")
                continue
            part = next((end for end in (limb[2] for limb in hik.LIMBS) if role.startswith(end)), role)
            found[role] = {"axis": axis, "parent": above, "child": below[0], "part": part}
        if missed:
            raise RuntimeError("HumanIK's FK is not free or hinged as measured: " + "; ".join(missed))
        return {
            "about": (
                "HumanIK's FK joints that bend one way: each turns as its control does until its child's bone "
                "crosses the line of its parent's, then back about the axis (one of the character's own at its "
                "stance, seen across the child's bone) onto that line (pythontk.MaHumanIkHinges); free where the "
                "character defines no parent or child for it. Harvested in Maya, every control posed at random."
            ),
            "roles": found,
        }

    @staticmethod
    def _series(domains, points, measure, parts: int):
        """Series (``{"domain", "terms"}``) of *measure* (each of its *parts* values at a
        point of every axis) from its values at *points* Chebyshev points along each axis
        of *domains*: the terms by the cosine sum the points make exact."""
        import itertools

        nodes = [[0.5 * (lo + hi) + 0.5 * (hi - lo) * math.cos((2 * j + 1) * math.pi / (2 * n)) for j in range(n)] for (lo, hi), n in zip(domains, points)]
        grids = [{} for _ in range(parts)]
        for index in itertools.product(*(range(n) for n in points)):
            got = measure(tuple(nodes[axis][j] for axis, j in enumerate(index)))
            for part in range(parts):
                grids[part][index] = got[part]

        def terms(grid):
            for axis, n in enumerate(points):  # the cosine sum along each axis in turn
                out = {}
                for index in grid:
                    k = index[axis]
                    total = sum(grid[index[:axis] + (j,) + index[axis + 1:]] * math.cos(k * (2 * j + 1) * math.pi / (2 * n)) for j in range(n))
                    out[index] = total * (1.0 if k == 0 else 2.0) / n
                grid = out

            def nest(prefix):
                if len(prefix) == len(points):  # to 1e-7: a turn within 0.002 degrees
                    return round(grid[prefix], 7) + 0.0
                return [nest(prefix + (k,)) for k in range(points[len(prefix)])]

            return nest(())

        series = [{"domain": [list(d) for d in domains], "terms": terms(grid)} for grid in grids]
        return series if parts > 1 else series[0]

    def write(self, path: Optional[str] = None, measured_path: Optional[str] = None, measure: Optional[Sequence[str]] = None) -> str:
        """Build the character, save it, and write its network to *path* and what its solve
        measures (:meth:`give`, :meth:`hips`, :meth:`hinges`) to *measured_path*
        (pythontk's own by default): of :attr:`PARTS`, those in *measure* (every one by
        default) measured anew, the rest kept as the file has them."""
        import maya.cmds as cmds

        with ptk.TempArtifacts.scoped("humanik_table") as tmp:
            character = self.build()
            saved = tmp.path(extension=".ma")
            cmds.file(rename=saved)
            cmds.file(save=True, type="mayaAscii", force=True)
            table = ptk.MaHumanIk.network_of(ptk.MaText.load(saved))
        path = path or ptk.MaHumanIk.NETWORK_PATH
        raw = json.dumps(table, separators=(",", ":")).encode()
        with open(path, "wb") as fh:
            fh.write(gzip.compress(raw, 9, mtime=0))
        measure = self.PARTS if measure is None else tuple(measure)
        kept = {} if set(self.PARTS) <= set(measure) else ptk.MaHumanIk._measured_data()
        measured = {"version": ptk.MaHumanIk.MEASURED_VERSION}
        for part in self.PARTS:  # the hips first: they read the character's FK at rest; the give last: it reaches
            measured[part] = getattr(self, part)(character) if part in measure else kept[part]
        raw = json.dumps(measured, separators=(",", ":")).encode()
        with open(measured_path or ptk.MaHumanIk.MEASURED_PATH, "wb") as fh:
            fh.write(gzip.compress(raw, 9, mtime=0))
        return path


class _HipsProbe:
    """A character's hips reaching part way, measured (:meth:`HumanIkTable.hips`): every
    effector reaching nothing but the hips', and the hips' turned or moved from rest."""

    def __init__(self, character: str):
        import maya.api.OpenMaya as om
        import maya.cmds as cmds

        self.effector = f"{character}_Ctrl_HipsEffector"
        self.joints = (f"{character}_Hips", f"{character}_{ptk.MaHumanIk.BODY}")
        self.state = cmds.listConnections(f"{character}.propertyState", source=True, destination=False)[0]
        for effector in cmds.ls(type="hikIKEffector"):
            for plug in ("reachTranslation", "reachRotation", "pull"):
                cmds.setAttr(f"{effector}.{plug}", 0.0)
        self.rest_at = cmds.getAttr(f"{self.effector}.translate")[0]
        self.rest = om.MTransformationMatrix(om.MMatrix(cmds.getAttr(f"{self.effector}.matrix"))).rotation(asQuaternion=True)
        self.axis = om.MVector(*HumanIkTable.HIPS_AXIS).normal()
        low, high = (cmds.xform(f"{character}_{role}", query=True, worldSpace=True, translation=True)[1] for role in ("LeftFoot", "Head"))
        self.away = [0.1 * (high - low) * v for v in (0.4, -0.7, 0.3)]
        self._ends: Dict[tuple, list] = {}

    def pulls(self, count: float) -> None:
        import maya.cmds as cmds

        cmds.setAttr(f"{self.state}.{ptk.MaHumanIk.PULLS}", count)
        self._ends.clear()

    def _turns(self) -> list:
        import maya.api.OpenMaya as om
        import maya.cmds as cmds

        return [om.MTransformationMatrix(om.MMatrix(cmds.getAttr(f"{node}.worldMatrix[0]"))).rotation(asQuaternion=True) for node in self.joints]

    @staticmethod
    def _log(q) -> list:
        axis, angle = q.asAxisAngle()
        return [axis.x * angle, axis.y * angle, axis.z * angle]

    def _weight(self, a, b, x) -> float:
        """How far *x* lies from turn *a* toward *b*, along the short way between."""
        u, v = self._log(a.conjugate() * b), self._log(a.conjugate() * x)
        return sum(i * j for i, j in zip(u, v)) / sum(i * i for i in u)

    def turn_shares(self, at, weights: bool = False) -> tuple:
        """``(the hips' share, the body's)`` at ``(stiffness, angle, turn reach)`` (their
        weights with *weights*)."""
        import maya.api.OpenMaya as om
        import maya.cmds as cmds

        stiffness, angle, reach = at
        cmds.setAttr(f"{self.effector}.stiffness", stiffness)
        cmds.setAttr(f"{self.effector}.translate", *self.rest_at)
        cmds.setAttr(f"{self.effector}.reachTranslation", 0.0)
        turned = (om.MQuaternion(math.radians(angle), self.axis) * self.rest).asEulerRotation()
        turned.reorderIt(cmds.getAttr(f"{self.effector}.rotateOrder"))
        cmds.setAttr(f"{self.effector}.rotate", *(math.degrees(v) for v in (turned.x, turned.y, turned.z)))
        ends = self._ends.get((stiffness, angle))
        if ends is None:  # the same for every turn reach
            ends = []
            for whole in (0.0, 1.0):
                cmds.setAttr(f"{self.effector}.reachRotation", whole)
                ends.append(self._turns())
            between = math.degrees(2.0 * math.acos(min(1.0, abs(sum(getattr(ends[0][0], c) * getattr(ends[1][0], c) for c in "xyzw")))))
            if abs(between - angle) > 1e-3:
                raise RuntimeError(f"the hips' effector turned {angle} turns them {between:.5f}")
            self._ends[(stiffness, angle)] = ends
        cmds.setAttr(f"{self.effector}.reachRotation", reach)
        got = [self._weight(a, b, x) for a, b, x in zip(ends[0], ends[1], self._turns())]
        cmds.setAttr(f"{self.effector}.reachRotation", 0.0)
        cmds.setAttr(f"{self.effector}.rotate", *self._rest_euler())
        return tuple(got) if weights else tuple((w - reach) / (reach * (1.0 - reach)) for w in got)

    def _rest_euler(self) -> list:
        import maya.cmds as cmds

        rest = self.rest.asEulerRotation()
        rest.reorderIt(cmds.getAttr(f"{self.effector}.rotateOrder"))
        return [math.degrees(v) for v in (rest.x, rest.y, rest.z)]

    def place_share(self, at, weight: bool = False) -> tuple:
        """The effector frame's share at ``(reach,)`` (its weight with *weight*)."""
        import maya.cmds as cmds

        (reach,) = at
        hips = self.joints[0]
        cmds.setAttr(f"{self.effector}.stiffness", 0.0)
        cmds.setAttr(f"{self.effector}.reachRotation", 0.0)
        cmds.setAttr(f"{self.effector}.translate", *(a + b for a, b in zip(self.rest_at, self.away)))
        ends = []
        for whole in (0.0, 1.0):
            cmds.setAttr(f"{self.effector}.reachTranslation", whole)
            ends.append(cmds.xform(hips, query=True, worldSpace=True, translation=True))
        cmds.setAttr(f"{self.effector}.reachTranslation", reach)
        got = cmds.xform(hips, query=True, worldSpace=True, translation=True)
        cmds.setAttr(f"{self.effector}.reachTranslation", 0.0)
        cmds.setAttr(f"{self.effector}.translate", *self.rest_at)
        run = [b - a for a, b in zip(*ends)]
        share = sum((g - a) * d for g, a, d in zip(got, ends[0], run)) / sum(d * d for d in run)
        return share if weight else ((share - reach) / (reach * (1.0 - reach)),)


if __name__ == "__main__":
    # A Maya of no one's preferences. It holds its log there until it exits, so the folder
    # is left to the store's age sweep.
    os.environ["MAYA_APP_DIR"] = ptk.TempArtifacts("humanik_table_prefs").dir_path()
    import maya.standalone

    maya.standalone.initialize()
    import sys

    print(HumanIkTable().write(measure=sys.argv[1:] or None))
