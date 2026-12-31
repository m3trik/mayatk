# !/usr/bin/python
# coding=utf-8
"""What of the open scene is a rig: whether one moves what a send holds, and which nodes
serve nothing else. A rig itself is read from the scene's file (``ptk.MaReading``)."""

from __future__ import annotations

from itertools import chain
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    pass

import pythontk as ptk


class _RigCensusInternal:
    """The scene's drivers, and what each one reaches."""

    #: Maya's own plumbing between a driver and the plug it moves: looked through, never a
    #: driver.
    PLUMBING: Tuple[str, ...] = ("unitConversion", "pairBlend", "blendWeighted")
    #: The utility nodes a rig's math and matrices are made of.
    MATH: Tuple[str, ...] = (
        "multiplyDivide", "plusMinusAverage", "addDoubleLinear", "multDoubleLinear", "reverse", "condition",
        "clamp", "remapValue", "blendTwoAttr", "setRange", "blendColors", "distanceBetween", "curveInfo",
        "multMatrix", "blendMatrix", "decomposeMatrix", "composeMatrix", "aimMatrix", "wtAddMatrix", "pickMatrix",
        "inverseMatrix",
    )
    #: A key curve read by another channel: a driver where something is wired into it.
    DRIVEN_KEYS: Tuple[str, ...] = ("animCurveUL", "animCurveUA", "animCurveUU", "animCurveUT")
    #: HumanIK moves a whole skeleton with no constraint, handle or driven curve in sight.
    SOLVERS: Tuple[str, ...] = (
        "HIKState2SK", "HIKState2FK", "HIKState2Effector", "HIKSolverNode", "HIKEffector2State", "HIKFK2State",
        "HIKPinning2State", "HIKProperty2State", "HIKEffectorFromCharacter",
    )
    #: The transforms a plain wire says nothing of: what it sets of one is that node's own to use.
    RECORDED: Tuple[str, ...] = ("constraint", "ikHandle", "ikEffector")
    #: What else a plain wire moves: a channel whole, an attribute a person added, any one number.
    CHANNELS: Tuple[str, ...] = ("translate", "rotate", "scale")
    NUMBERS: Tuple[str, ...] = ("double", "doubleLinear", "doubleAngle", "float", "long", "short", "byte", "bool", "enum")

    @classmethod
    def _near(cls, node: str, source: bool) -> List[str]:
        """The nodes of the scene's tree that feed *node* (*source*) or that it feeds, however
        many utility nodes stand between."""
        from mayatk.node_utils.attributes._attributes import Attributes

        through = {*cls.PLUMBING, *cls.MATH, *Attributes.PASSTHROUGH_TYPES}
        out: Dict[str, None] = {}
        ahead, seen = [node], set()
        while ahead:
            here = ahead.pop()
            if here in seen:
                continue
            seen.add(here)
            for other in cmds.listConnections(here, source=source, destination=not source) or []:
                if cmds.objectType(other, isAType="dagNode"):
                    out[other] = None
                elif cmds.nodeType(other) in through:
                    ahead.append(other)
        return list(out)

    def _drivers(self) -> Iterator[Tuple[str, List[str]]]:
        """Each driver node that moves something, with the nodes it moves."""
        for kind in ("constraint", "ikHandle", "motionPath", "expression", *self.DRIVEN_KEYS, *self.MATH, *self.SOLVERS):
            for node in cmds.ls(type=kind) or []:
                if kind in self.DRIVEN_KEYS and not cmds.listConnections(f"{node}.input", destination=False):
                    continue  # keyed over time
                moved = self._near(node, source=False)
                if kind == "ikHandle":  # it turns its chain with no wire to it
                    moved += cmds.ikHandle(node, query=True, jointList=True) or []
                if moved:
                    yield node, moved

    @staticmethod
    def _sets_worn(shapes: Sequence[str]) -> bool:
        """Whether a rig sets a number of a material one of *shapes* wears: the scene
        feeds its network by more than keys over time (``MatManifest.driven``). No node
        of the scope is moved by it, so no driver's reach finds it."""
        from mayatk.mat_utils.mat_manifest import MatManifest

        groups = set(cmds.listConnections(list(shapes), type="shadingEngine") or []) if shapes else set()
        shaders = {s for group in sorted(groups) for s in cmds.listConnections(f"{group}.surfaceShader", destination=False) or []}
        return any(MatManifest.driven(shader, keys=False) for shader in sorted(shaders))

    def _wires(self) -> Dict[str, Set[str]]:
        """``{node: the nodes a plain wire of it sets}``: an attribute of a transform, or of what
        one draws, read straight from another's, with no driver between for a census to find."""

        def named(**kind) -> Iterator[Tuple[str, str]]:  # each node's path, and its name as a plug says it
            return zip(cmds.ls(long=True, **kind) or [], cmds.ls(**kind) or [])

        own = {path for path, _ in named(type=list(self.RECORDED))}
        holds = {path: name for path, name in named(type="transform") if path not in own}
        wired = {name: name for name in holds.values()}
        wired.update((name, holds[path.rpartition("|")[0]]) for path, name in named(shapes=True, noIntermediate=True) if path.rpartition("|")[0] in holds)
        out: Dict[str, Set[str]] = {}
        ends = cmds.listConnections(list(wired), source=False, plugs=True, connections=True, skipConversionNodes=True) if wired else None
        for plug, set_plug in zip((ends or [])[::2], (ends or [])[1::2]):
            node, (other, _, attr) = plug.partition(".")[0], set_plug.partition(".")
            if other in wired and self._moves(plug, other, attr):
                out.setdefault(wired[node], set()).add(wired[other])
        return out

    def _moves(self, plug: str, node: str, attr: str) -> bool:
        """Whether a wire from *plug* into *attr* of *node* carries a value a person would set
        there, and is none of Maya's own plumbing (a joint's inverse scale, a matrix, a mesh)."""
        kind = cmds.getAttr(plug, type=True)
        if kind in self.NUMBERS or attr in self.CHANNELS:
            return True
        added = attr.split("[")[0] in (cmds.listAttr(node, userDefined=True) or [])
        return added and kind not in ("message", "matrix", "TdataCompound")


class RigCensus(_RigCensusInternal, ptk.HelpMixin):
    """What of the open scene is a rig.

    Example:
        >>> RigCensus().has_rig_logic(["|hero"])
        True
        >>> kinds, kept = RigCensus().machinery(["|hero"])
        >>> kinds
        {'|hero|arm_CTL': 'control', '|hero|arm_IK': 'ik'}
    """

    #: The shapes a rig's apparatus draws with. A transform holding any other is content.
    MACHINERY_SHAPES: Tuple[str, ...] = ("nurbsCurve", "bezierCurve", "locator")

    def has_rig_logic(self, scope: Optional[Sequence[str]] = None) -> bool:
        """Whether rig logic (a constraint, IK, an expression, a driven key, math or matrices, a
        solver, a plain wire) moves anything in *scope*, or sets a number of a material it
        wears (a map's gain a control fades). A skin binding alone is none: every file holds it.

        Parameters:
            scope: DAG roots, each with everything under it; ``None`` is the whole scene.
        """
        reached = chain(([node, *moved] for node, moved in self._drivers()), map(list, self._wires().values()))
        if scope is None:
            return next(reached, None) is not None or self._sets_worn(cmds.ls(dag=True, shapes=True, long=True) or [])
        roots = cmds.ls([str(root) for root in scope], long=True) or []
        inside = set(cmds.ls(roots, dag=True, long=True) or []) if roots else set()
        if not inside:
            return False
        if any(inside.intersection(cmds.ls(nodes, long=True) or []) for nodes in reached):
            return True
        return self._sets_worn(cmds.ls(roots, dag=True, shapes=True, long=True) or [])

    def machinery(self, scope: Optional[Sequence[str]] = None) -> Tuple[Dict[str, str], Tuple[str, ...]]:
        """The nodes that only served a rig whose motion a write samples: its controls, IK,
        constraints, unskinned joints and the groups that hold nothing else.

        A written file holds every node of the scene, so a rig whose motion became keys arrives
        twice: those keys, and the apparatus that made them. ``ptk.RigMachinery`` decides from what
        each node is here; what it names is dropped from the written file
        (``ptk.FbxMedia.drop_apparatus``), never from the scene.

        Parameters:
            scope: DAG roots the answer is limited to, each with everything under it; ``None``
                is the whole scene.

        Returns:
            tuple: ``({dag path: kind}, kept)``: the paths kept are apparatus whose short name a
            node that stays shares.
        """
        if scope is None:
            transforms = cmds.ls(type="transform", long=True) or []
            dag = cmds.ls(dag=True, long=True) or []
        else:
            roots = cmds.ls([str(root) for root in scope], long=True) or []
            if not roots:
                return {}, ()
            transforms = cmds.ls(roots, dag=True, type="transform", long=True) or []
            dag = cmds.ls(roots, dag=True, long=True) or []
        if not transforms:
            return {}, ()
        protected: List[str] = []  # what a skin that deforms content needs
        seeds: Set[str] = set()
        for skin in cmds.ls(type="skinCluster") or []:
            joints = cmds.skinCluster(skin, query=True, influence=True) or []
            shapes = cmds.skinCluster(skin, query=True, geometry=True) or []
            content = any(cmds.nodeType(shape) not in self.MACHINERY_SHAPES for shape in shapes)
            (protected.extend if content else seeds.update)(cmds.ls(joints, long=True) or [])
        for node, moved in self._drivers():
            seeds.update(cmds.ls([node, *moved, *self._near(node, source=True)], long=True) or [])
        for node, moved in self._wires().items():
            seeds.update(cmds.ls([node, *moved], long=True) or [])
        seeds.update(cmds.ls(type=("constraint", "ikHandle", "ikEffector"), long=True) or [])
        # A controller tag names an animation control outright, whatever wires it to what it moves.
        for tag in cmds.ls(type="controller") or []:
            seeds.update(cmds.ls(cmds.listConnections(f"{tag}.controllerObject", destination=False) or [], long=True) or [])
        kinds = ptk.RigMachinery.classify(
            {node: self._kind(node) for node in transforms}, seeds=seeds, protected=protected
        )
        return ptk.RigMachinery.unambiguous(kinds, dag)

    def _kind(self, node: str) -> str:
        """One of ``ptk.RigMachinery.KINDS``, or content."""
        shapes = {
            cmds.nodeType(shape)
            for shape in cmds.listRelatives(node, shapes=True, fullPath=True, noIntermediate=True) or []
        }
        if shapes.difference(self.MACHINERY_SHAPES):
            return ptk.RigMachinery.CONTENT
        kind = cmds.nodeType(node)
        if kind.endswith("Constraint"):
            return "constraint"
        if kind in ("ikHandle", "ikEffector"):
            return "ik"
        if kind == "joint":
            return "joint"
        if shapes:
            return "locator" if shapes == {"locator"} else "control"
        return "group"
