# !/usr/bin/python
# coding=utf-8
"""The awkward scenes of Maya: their conditions, and the parts that make, read and check them."""

from typing import Any, Callable, ContextManager, Dict, List, Mapping, Sequence, Set, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    pass

from mayatk.testing._trial_checks import MayaTrialChecks
from mayatk.testing._trial_reading import MayaTrialReading
from mayatk.testing._trial_scenes import MayaTrialScenes


class MayaTrialHost:
    """``pythontk.TrialHost`` for Maya.

    Every scene holds ``box``, the object a tool is given, and ``bystander``, one it is not. Lengths are
    one real size whatever the scene's unit, and are read in centimeters.
    """

    CONDITIONS = {
        "parent": ("none", "group", "uneven group"),
        "own": ("plain", "mirrored", "uneven", "pivot off", "frozen"),
        "data": ("own", "instance", "two shapes"),
        "mesh": ("cube", "ngon and hole", "locked normals", "no uvs", "two uv sets", "degenerate"),
        "shading": ("one", "per face"),
        "history": ("none", "live", "skin", "blend shape"),
        "name": ("unique", "same name", "namespace", "digits"),
        "held": ("free", "locked", "keyed", "turning", "constrained"),
        "shown": ("yes", "hidden", "layer"),
        "child": ("none", "mesh", "locator"),
        "unit": ("cm", "m"),
        "up": ("y", "z"),
        "time": ("1", "7"),
        "autokey": ("off", "on"),
        "count": ("one", "two"),
    }
    _SHARED = "Maya deforms one mesh of an object: an instanced or a second shape takes no deformer cleanly"
    IMPOSSIBLE = (
        ({"data": "instance", "history": "skin"}, _SHARED),
        ({"data": "instance", "history": "blend shape"}, _SHARED),
        ({"data": "two shapes", "history": "skin"}, _SHARED),
        ({"data": "two shapes", "history": "blend shape"}, _SHARED),
        ({"history": "skin", "held": "constrained"}, "a skin locks the channels a constraint would drive"),
        ({"history": "skin", "held": "keyed"}, "a skin locks the channels keys would go on"),
        ({"history": "skin", "held": "turning"}, "a skin locks the channels keys would go on"),
    )
    ALONE = {
        "given": ("nothing", "faces", "a shape", "a group", "a camera too", "a name that is gone"),
        "motion": ("animation layer", "IK switch"),
        "file": ("referenced",),
        "mesh": ("dense",),
    }
    SLOW = {("file", "referenced"), ("mesh", "dense")}
    MAY_REFUSE = {"given"}
    NEUTRAL = {
        "unit": ("m",),
        "up": ("z",),
        "name": ("same name", "namespace", "digits"),
        "shown": ("hidden", "layer"),
        "autokey": ("on",),
        "shading": ("per face",),
        "time": ("7",),
        "history": ("live",),
    }
    AWRY = {"parent": "uneven group", "own": "pivot off", "count": "two"}
    PLACES = {"points", "facing", "pivot"}
    CHECKS = {
        "shape": MayaTrialChecks.shape,
        "uvs": MayaTrialChecks.uvs,
        "surface": MayaTrialChecks.surface,
        "motion": MayaTrialChecks.motion,
        "deform": MayaTrialChecks.deform,
    }

    def __init__(self) -> None:
        self._scenes, self._reading = MayaTrialScenes(), MayaTrialReading()

    def session(self) -> ContextManager[None]:
        return self._scenes.session()

    def build(self, scene: Mapping[str, str]) -> List[str]:
        return self._scenes.build(scene)

    def read(self) -> Dict[Tuple[str, str], Any]:
        return self._reading.read()

    def owned(self, given: Sequence[str]) -> Set[Tuple[str, str]]:
        return self._reading.owned(given)

    def act(self, tool: Callable[[List[str]], Any], given: Sequence[str]) -> Any:
        return tool(list(given))  # no chunk about it: a panel's click opens none either

    def undo(self) -> None:
        if not cmds.undoInfo(q=True, undoQueueEmpty=True):
            cmds.undo()
