# !/usr/bin/python
# coding=utf-8
"""The mirror image of transforms as copies beside them: what ``EditUtils.mirror`` (Merge off) and
``EditUtils.mirror_instance`` make. Twin of blendertk's.
"""

from typing import Callable, Dict, Iterable, List, Optional, Tuple

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
except Exception:
    cmds = om = None

import numpy as np

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.xform_utils._xform_utils import XformUtils
from mayatk.xform_utils.matrices import Matrices


class MirroredCopies:
    """Copies of transforms, each the mirror image of its source: its points, its pivots and its axes.

    A reflection turns a frame inside out, so a copy cannot take the source's world matrix ``W`` through the
    plane's ``R`` alone. It is flipped along its own axis too, ``S W R``, and so are its points: the two
    flips cancel in the matrix, and the copy stands in a plain frame that turns as the image of the source's
    does. Between a copied parent and its copied child both are ``S``, which leaves the child's channels
    with a sign changed on some (:meth:`_lines`): exact at any pose, and for the curves that key them.
    Only a copy whose parent is not copied meets the plane itself (:meth:`_seat`).

    *linked* copies share their source's shapes, so their points cannot be flipped: the one that meets the
    plane has the negative scale instead, and those under it are plain copies.

    Works in centimeters and degrees (``Units.internally`` on the caller).

    Parameters:
        axis_index: The mirror's axis, and the one each copy is flipped along.
        flip_mesh: ``flip_mesh(shape, matrix)``, which takes a mesh through a reflection.
        linked: Make instances of the shapes.
        keys: Give each copy its source's keys, mirrored.
    """

    #: The nodes a copy is made of. A constraint, an IK handle or an effector is a transform to Maya too, but
    #: it is what it is wired to.
    NODE_KINDS = ("transform", "joint")

    #: The shapes that can be flipped. A camera or a light looks along one axis, which a flip would turn.
    SHAPE_KINDS = ("mesh", "nurbsCurve", "locator")

    #: The channels that place a transform, each a group of three.
    _PLACED = ("translate", "rotate")

    def __init__(
        self, axis_index: int, flip_mesh: Callable, linked: bool = False, keys: bool = False
    ):
        self.axis = axis_index
        self.flip_mesh = flip_mesh
        self.linked = linked
        self.keys = keys
        self.left_out: Dict[str, str] = {}
        self._copies: Dict[str, "om.MObject"] = {}
        self._worlds: Dict[str, "om.MMatrix"] = {}

    # ------------------------------------------------------------------ public
    def make(self, nodes: Iterable[str], reflections: Dict[str, "om.MMatrix"]) -> None:
        """Copy *nodes* (long paths), each across the plane of the one in *reflections* it is, or is under.

        A copy goes under the copy of the nearest of *nodes* over its source, else beside its source.
        """
        for node in sorted(dict.fromkeys(nodes), key=lambda path: path.count("|")):
            kind = self._refused(node)
            if kind:
                self.left_out[CoreUtils.short_name(node)] = kind
                continue
            over = [path for path in self._over(node) if path in self._copies]
            top = next(path for path in (node, *self._over(node)) if path in reflections)
            self._copy(node, over[0] if over else None, reflections[top])

    def of(self, node: str) -> Optional[str]:
        """The long path of *node*'s copy; None where it has none."""
        copy = self._copies.get(node)
        return None if copy is None else om.MFnDagNode(copy).fullPathName()

    def center_pivots(self) -> None:
        """Center the pivot of each copy with a mesh in it, where nothing plays about it."""
        for node in reversed(list(self._copies)):
            if cmds.ls(self.of(node), dag=True, type="mesh", noIntermediate=True):
                XformUtils._center_if_still(self.of(node))

    def replace_sources(self) -> None:
        """Put each copy in its source's place: its name, and what else was under it, where it stands."""
        for node in reversed(list(self._copies)):
            for child in cmds.listRelatives(node, type="transform", fullPath=True) or []:
                if cmds.nodeType(child) in self.NODE_KINDS:
                    cmds.parent(child, self.of(node))
            cmds.delete(node)
            cmds.rename(self.of(node), node.rpartition("|")[2])

    def say(self, tool: str) -> None:
        """Warn of what was left out, by name, up to six."""
        if self.left_out:
            named = [f"{name} ({why})" for name, why in self.left_out.items()]
            more = f" and {len(named) - 6} more" if len(named) > 6 else ""
            cmds.warning(f"{tool} left out {', '.join(named[:6])}{more}")

    # ---------------------------------------------------------------- one copy
    @staticmethod
    def _over(node: str) -> List[str]:
        """The paths over *node*, the nearest first."""
        parts = node.split("|")
        return ["|".join(parts[:end]) for end in range(len(parts) - 1, 1, -1)]

    def _refused(self, node: str) -> Optional[str]:
        """What *node* is, where it cannot be mirrored."""
        kind = cmds.nodeType(node)
        if kind not in self.NODE_KINDS:
            return kind
        if Matrices.safe_inverse(self._path(node).exclusiveMatrix()) is None:
            return "under a scale of zero"
        if self.linked:
            return None
        shapes = cmds.listRelatives(node, shapes=True, noIntermediate=True, fullPath=True) or []
        return next((k for k in map(cmds.nodeType, shapes) if k not in self.SHAPE_KINDS), None)

    @staticmethod
    def _path(node: str) -> "om.MDagPath":
        return om.MSelectionList().add(node).getDagPath(0)

    def _copy(self, node: str, over: Optional[str], reflection) -> None:
        source = self._path(node)
        world, above = source.inclusiveMatrix(), om.MMatrix()
        if source.length() > 1:  # not its exclusive matrix, which holds its own offsetParentMatrix too
            above = om.MDagPath(source).pop().inclusiveMatrix()
        copy = self._alone(node)
        if over:
            name = node.rpartition("|")[2]
            if cmds.referenceQuery(node, isNodeReferenced=True):
                name = name.rpartition(":")[2]
            copy = cmds.parent(copy, self.of(over), relative=True)[0]
            copy = cmds.rename(copy, name)
        copy = cmds.ls(copy, long=True)[0]
        self._copies[node] = self._path(copy).node()

        # From the space of the source's parent to that of the copy's.
        across = above * reflection * (self._worlds[over] if over else above).inverse()
        plain = self.linked and over is not None
        locked = cmds.listAttr(copy, locked=True) or []
        for attr in locked:
            cmds.setAttr(f"{copy}.{attr}", lock=False)
        if plain:
            self._worlds[node] = world * reflection
            lines, solve = {}, {}
            if not across.isEquivalent(om.MMatrix(), 1e-6):  # a part between them was passed over
                solve = self._between(copy, across)
        else:
            flip, lines, solve = self._seat(node, copy, across)
            self._worlds[node] = (om.MMatrix() if self.linked else flip) * world * reflection
            if not self.linked:
                self._flip_shapes(copy, flip)
                for deformer in cmds.findDeformers(node) or []:  # a skin: the copy has its shape of now
                    self.left_out[deformer] = cmds.nodeType(deformer)
        off = max(abs(a - b) for a, b in zip(self._path(copy).inclusiveMatrix(), self._worlds[node]))
        if off > 1e-4 * max(1.0, *map(abs, self._worlds[node])):
            # A frame no channel states apart (a shear above it, a joint's scale compensated).
            XformUtils.set_object_matrix(copy, self._worlds[node], world=True)
            for pivot in ("rotatePivot", "scalePivot"):
                point = om.MPoint(*cmds.xform(node, q=True, worldSpace=True, **{pivot: True})) * reflection
                cmds.xform(copy, worldSpace=True, **{pivot: list(point)[:3]})
            solve = dict.fromkeys(self._PLACED)
        if self.keys:
            self._mirror_keys(node, copy, lines, solve)
        for attr in locked:
            cmds.setAttr(f"{copy}.{attr}", lock=True)

    def _alone(self, node: str) -> str:
        """A duplicate of *node* where it stands, or an instance: its own shapes, nothing under it."""
        under = cmds.listRelatives(node, type="transform", fullPath=True)
        if under and not cmds.listRelatives(node, shapes=True):
            return cmds.duplicate(node, parentOnly=True)[0]
        if self.linked:
            copy = cmds.ls(cmds.instance(node)[0], long=True)[0]
            for child in cmds.listRelatives(copy, type="transform", fullPath=True) or []:
                cmds.parent(child, removeObject=True)  # that path to it: it stays under its own
            return copy
        copy = cmds.ls(cmds.duplicate(node, returnRootsOnly=True)[0], long=True)[0]
        extra = cmds.listRelatives(copy, type="transform", fullPath=True) or []
        shown = cmds.listRelatives(copy, shapes=True, noIntermediate=True, fullPath=True) or []
        extra += [
            shape
            for shape in cmds.listRelatives(copy, shapes=True, fullPath=True) or []
            if shape not in shown
        ]
        if extra:
            cmds.delete(extra)
        return copy

    # ----------------------------------------------------------------- shapes
    def _flip_shapes(self, copy: str, flip: "om.MMatrix") -> None:
        """Take the points of *copy*'s shapes through *flip*, in its own space."""
        for shape in cmds.listRelatives(copy, shapes=True, fullPath=True) or []:
            kind = cmds.nodeType(shape)
            if kind == "mesh":
                self.flip_mesh(shape, flip)
            elif kind == "locator":
                plug = f"{shape}.localPosition{'XYZ'[self.axis]}"
                cmds.setAttr(plug, flip[12 + self.axis] - cmds.getAttr(plug))
            elif kind == "nurbsCurve":
                for cv in cmds.ls(f"{shape}.cv[*]", flatten=True):
                    point = om.MPoint(cmds.xform(cv, q=True, objectSpace=True, translation=True)) * flip
                    cmds.xform(cv, objectSpace=True, translation=list(point)[:3])

    # -------------------------------------------------------------- the frame
    def _seat(self, node: str, copy: str, across: "om.MMatrix") -> tuple:
        """Give *copy*, which has its source's channels, those of its image, *across* being the way from the
        source's parent space to its own.

        Returns:
            ``(flip, lines, solve)``: the flip of its own space; ``{channel: (sign, offset)}`` for each that
            changed by them; ``{"translate" or "rotate": a function of its values}`` for a group that did not.
        """
        axis = self.axis
        own = om.MMatrix(np.diag([-1.0 if i == axis else 1.0 for i in range(4)]).ravel().tolist())
        offset = om.MMatrix(cmds.getAttr(f"{copy}.offsetParentMatrix"))
        if not offset.isEquivalent(om.MMatrix(), 1e-9):  # it takes the plane, the channels only signs
            cmds.setAttr(f"{copy}.offsetParentMatrix", *(own * offset * across), type="matrix")
            across = own
        turn = own * across  # what is left of the plane once the channels are flipped
        shift = [turn[12 + i] for i in range(3)]
        square = np.allclose(np.array(turn).reshape(4, 4)[:3, :3], np.eye(3), atol=1e-6)

        def get(name):
            return cmds.getAttr(f"{copy}.{name}")[0]

        # Where along the axis its points are flipped. An object frozen where it stands is flipped where that
        # leaves it frozen; an instance about its scale pivot, which is where a negative scale flips it.
        at = 0.0
        if self.linked:
            at = get("scalePivot")[axis]
        elif square and abs(get("rotatePivot")[axis]) > 1e-9:
            local = om.MMatrix(cmds.getAttr(f"{copy}.matrix"))
            at = shift[axis] / 2 if local.isEquivalent(om.MMatrix(), 1e-9) else 0.0
        flip = own * om.MMatrix(
            [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, *(2 * at if i == axis else 0 for i in range(3)), 1]
        )

        lines = self._lines(copy, at, shift if square else (0, 0, 0))
        source = {name: get(name) for name in self._PLACED}
        for channel, (sign, more) in lines.items():
            cmds.setAttr(f"{copy}.{channel}", sign * cmds.getAttr(f"{copy}.{channel}") + more)
        self._mirror_limits(copy, lines)
        if square:
            return flip, lines, {}
        solve = self._between(copy, turn, lines, source)
        return flip, lines, solve

    def _lines(self, copy: str, at: float, shift) -> Dict[str, Tuple[float, float]]:
        """``{channel: (sign, offset)}``: *copy*'s channels under a flip at *at* along its axis, moved by
        *shift* in its parent's space. A length along the axis turns over, as does a turn about another."""
        lines = {}
        joint = cmds.nodeType(copy) == "joint"
        for i, letter in enumerate("XYZ"):
            along = i == self.axis
            lines[f"translate{letter}"] = (-1, shift[i] - 2 * at) if along else (1, shift[i])
            if along:
                for name in ("rotatePivot", "scalePivot"):
                    lines[f"{name}{letter}"] = (-1, 2 * at)
                    lines[f"{name}Translate{letter}"] = (-1, 0)
                if self.linked:
                    lines[f"scale{letter}"] = (-1, 0)
            else:
                for name in ("rotate", "rotateAxis", "jointOrient")[: 3 if joint else 2]:
                    lines[f"{name}{letter}"] = (-1, 0)
        for pair in ("XY", "XZ", "YZ"):
            if "XYZ"[self.axis] in pair:
                lines[f"shear{pair}"] = (-1, 0)
        return {channel: line for channel, line in lines.items() if line != (1, 0)}

    def _between(self, copy: str, turn: "om.MMatrix", lines=None, near=None) -> dict:
        """Take *copy* through *turn*, a rigid move of its parent's space that no sign states, and answer how
        its ``translate`` and ``rotate`` values go through it: ``{group: values -> values}``, of the source's
        values, *lines* applied first. ``None`` for a group where *turn* is not rigid.
        """
        lines = lines or {}
        size = np.array(turn).reshape(4, 4)[:3, :3]
        if not np.allclose(size @ size.T, np.eye(3), atol=1e-6):
            return dict.fromkeys(self._PLACED)
        spin = om.MMatrix(turn)
        for i in range(3):
            spin[12 + i] = 0

        def get(name):
            return cmds.getAttr(f"{copy}.{name}")[0]

        hinge = np.add(get("rotatePivot"), get("rotatePivotTranslate"))
        order = cmds.getAttr(f"{copy}.rotateOrder")
        now = {name: get(name) for name in self._PLACED}

        def lined(group, values):
            pairs = (lines.get(f"{group}{letter}", (1, 0)) for letter in "XYZ")
            return [sign * value + more for value, (sign, more) in zip(values, pairs)]

        def moved(values):
            return np.subtract(list(om.MPoint(*np.add(values, hinge)) * turn)[:3], hinge).tolist()

        def spun(values, close):
            euler = om.MEulerRotation(*np.radians(values), order)
            found = om.MEulerRotation.decompose(euler.asMatrix() * spin, order)
            found = found.closestSolution(om.MEulerRotation(*np.radians(close), order))
            return np.degrees([found.x, found.y, found.z]).tolist()

        if cmds.nodeType(copy) == "joint":  # its orientation takes the turn, its rotation only signs
            orient = om.MEulerRotation(*np.radians(get("jointOrient")))
            orient = om.MEulerRotation.decompose(orient.asMatrix() * spin, om.MEulerRotation.kXYZ)
            cmds.setAttr(f"{copy}.jointOrient", *np.degrees([orient.x, orient.y, orient.z]))
            solve = {}
        else:
            cmds.setAttr(f"{copy}.rotate", *spun(now["rotate"], (near or now)["rotate"]))
            solve = {"rotate": lambda values, close=None: spun(lined("rotate", values), close or values)}
        cmds.setAttr(f"{copy}.translate", *moved(now["translate"]))
        solve["translate"] = lambda values, close=None: moved(lined("translate", values))
        for group in solve:  # a limit on one channel says nothing of the three it is now
            cmds.transformLimits(copy, **{f"e{group[0]}{a}": (False, False) for a in "xyz"})
        return solve

    @staticmethod
    def _mirror_limits(copy: str, lines: dict) -> None:
        """Take the limits of *copy*'s translate and rotate through *lines*."""
        for channel, (sign, more) in lines.items():
            group, letter = channel[:-1], channel[-1].lower()
            if group not in MirroredCopies._PLACED:
                continue
            name = group[0] + letter
            used = cmds.transformLimits(copy, q=True, **{f"e{name}": True})
            if any(used):
                ends = [sign * end + more for end in cmds.transformLimits(copy, q=True, **{name: True})]
                step = sign  # -1 swaps the two ends
                cmds.transformLimits(copy, **{name: ends[::step], f"e{name}": used[::step]})

    # ------------------------------------------------------------------- keys
    def _mirror_keys(self, node: str, copy: str, lines: dict, solve: dict) -> None:
        """Give *copy* a curve of its own for each that keys *node*, mirrored as its channel is.

        What else plays a channel (a constraint, a driven key, an animation layer) is named: the copy stands
        there as its source does now.
        """
        wired = cmds.listConnections(
            node, source=True, destination=False, connections=True, plugs=True, skipConversionNodes=True
        )
        curves = {}
        for plug, feeding in zip((wired or [])[::2], (wired or [])[1::2]):
            channel, source = plug.partition(".")[2], feeding.partition(".")[0]
            group = channel.rstrip("XYZ")
            if cmds.nodeType(source).startswith("animCurveT") and (group not in solve or solve[group]):
                curves[channel] = source
            elif group in ("translate", "rotate", "scale", "shear", "visibility"):
                self.left_out[f"{CoreUtils.short_name(node)}.{channel}"] = "played by something other than keys"
        name = copy.rpartition("|")[2]
        given = {}
        for channel, curve in curves.items():
            given[channel] = cmds.rename(cmds.duplicate(curve)[0], f"{name}_{channel}")
            cmds.connectAttr(f"{given[channel]}.output", f"{copy}.{channel}", force=True)
            sign, more = lines.get(channel, (1, 0))
            if channel.rstrip("XYZ") in solve:
                continue
            if sign < 0:
                cmds.scaleKey(given[channel], valueScale=-1, valuePivot=0)
            if more:
                cmds.keyframe(given[channel], edit=True, relative=True, valueChange=more)
        for group, solved in solve.items():
            keyed = [channel for channel in curves if channel.rstrip("XYZ") == group]
            if keyed:
                self._solve_keys(node, copy, group, solved, [curves[c] for c in keyed])
        if curves:  # Maya holds the values of before until the time changes
            cmds.dgdirty(copy)

    @staticmethod
    def _solve_keys(node: str, copy: str, group: str, solved: Callable, curves: List[str]) -> None:
        """Key the three channels of *group* on *copy* at each time one of the source's *curves* has a key."""
        times = sorted({time for curve in curves for time in cmds.keyframe(curve, q=True) or []})
        close = None
        rows = []
        for time in times:
            close = solved(list(cmds.getAttr(f"{node}.{group}", time=time)[0]), close)
            rows.append(close)
        for i, letter in enumerate("XYZ"):
            plug = f"{copy}.{group}{letter}"
            for time, row in zip(times, rows):
                cmds.setKeyframe(plug, time=(time,), value=row[i])
            # An angle set by hand was of the old curve.
            kinds = cmds.keyTangent(plug, q=True, inTangentType=True, outTangentType=True)
            for index, time in enumerate(times):
                for side, kind in zip(("inTangentType", "outTangentType"), kinds[2 * index : 2 * index + 2]):
                    if kind == "fixed":
                        cmds.keyTangent(plug, time=(time, time), **{side: "auto"})
