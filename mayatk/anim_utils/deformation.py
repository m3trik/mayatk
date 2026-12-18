# !/usr/bin/python
# coding=utf-8
"""Meshes that deform over time by something no FBX states, sampled as points.

An FBX holds a skin and blend shapes. What anything else does to a mesh (a
lattice, a wave, a cluster, a wire, a wrap, a cache, a simulation) is left out of
it: the write keeps the one pose the scene stood in. :class:`Deformation` finds
those meshes and samples them; ``ptk.FbxMedia.state_deformation`` states the
samples in the file (:meth:`~mayatk.FbxUtils.state_deformation` runs both, as
every animated write ends).
"""

import contextlib
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

import numpy as np
import pythontk as ptk

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
except Exception:  # read without Maya (the registry, docs tooling, mock tests)
    om = cmds = None

from mayatk.anim_utils.smart_bake._smart_bake import _TimeDependency
from mayatk.core_utils._core_utils import CoreUtils


class _GeometryTime(_TimeDependency):
    """The walk over a shape's construction history too: a polygon operation's
    output is a pure function of what is wired into it."""

    _CONSTRUCTION = {"polyModifier", "polyPrimitive", "polyTweak", "polySeparate", "polyUnite"}

    def __init__(self):
        super().__init__()
        self._construction: Dict[str, bool] = {}

    def node_output(self, node: str) -> Tuple[str, List[float]]:
        kind = self.node_type(node)
        if kind not in self._construction:
            above = set(cmds.nodeType(kind, isTypeName=True, inherited=True) or [kind])
            self._construction[kind] = bool(above & self._CONSTRUCTION)
        if self._construction[kind]:
            return self.combine(self.source(s) for s in self._sources(node))
        return super().node_output(node)


class Deformation:
    """The meshes of the scene an FBX would freeze, and their points over time."""

    class Moving(NamedTuple):
        """One mesh that deforms by more than a skin or blend shapes."""

        #: The plug its points are read from: its shape's, or its skin's input.
        plug: str
        #: The nodes that deform it so, each ``name (type)``, nearest first.
        by: List[str]
        #: Why no FBX can be given it, in words; empty where one can.
        why: str
        #: Whether the plug is what a skin receives.
        skinned: bool
        #: Whether its points come from a node only a played scene solves.
        solved: bool

    #: What an FBX states of a shape's history.
    STATED: Set[str] = {"skinCluster", "blendShape"}
    #: Bookkeeping in a shape's history, which deforms nothing.
    _PLUMBING: Set[str] = {"tweak", "groupParts", "groupId"}

    #: The most coordinates one :meth:`sample` holds in memory (4 bytes each).
    MOST_VALUES = 300_000_000

    @classmethod
    def over(
        cls, start: float, end: float, meshes: Optional[Iterable[str]] = None
    ) -> Tuple[Dict[str, Tuple[List[str], str]], Callable[[List[str]], Tuple[Dict[str, Any], Dict[str, str]]]]:
        """What ``ptk.FbxMedia.play_deformation`` asks of a host, over the frames
        *start* to *end*: the meshes (:meth:`moving`) and what samples them."""
        found = cls.moving(meshes)
        return (
            {name: (mesh.by, mesh.why) for name, mesh in found.items()},
            lambda names: cls.sample({name: found[name] for name in names}, start, end),
        )

    @classmethod
    def moving(cls, meshes: Optional[Iterable[str]] = None) -> Dict[str, "Deformation.Moving"]:
        """``{transform: Moving}``, full DAG paths, of each mesh whose points can
        change over time by a node other than a skin or blend shapes.

        Parameters:
            meshes: Transforms or shapes to look at; the whole scene by default.
                An instanced shape is listed once, under its first parent.
        """
        shapes = cmds.ls(
            *([list(meshes)] if meshes is not None else []),
            type="mesh", noIntermediate=True, long=True, dagObjects=True,
        ) or []
        found: Dict[str, Deformation.Moving] = {}
        time: Optional[_GeometryTime] = None
        for shape in dict.fromkeys(cmds.ls(s, allPaths=True, long=True)[0] for s in shapes):
            if not cmds.listConnections(f"{shape}.inMesh", source=True, destination=False):
                continue
            history = cls._history(shape)
            if not history:
                continue
            time = time or _GeometryTime()
            if not time.scene_reads_time():
                return {}
            skins = [n for n in history if cmds.nodeType(n) == "skinCluster"]
            shaped = any(cmds.nodeType(n) == "blendShape" for n in history)
            movers = {}
            for node in history:
                if cmds.nodeType(node) in cls.STATED:
                    continue
                # An edit of a deformed mesh's faces deforms nothing.
                if (skins or shaped) and not cls._deforms(node):
                    continue
                state = time.combine(time.source(s) for s in time._sources(node))[0]
                if state != "static":
                    movers[node] = state
            if not movers:
                continue
            plug, why = f"{shape}.outMesh", ""
            if shaped:
                why = "its blend shapes are all the file holds of it"
            elif skins:
                plug = f"{skins[-1]}.input[0].inputGeometry"
                if len(skins) > 1 or set(movers) - set(cls._history(skins[-1])):
                    why = "it deforms after its skin, which is all the file holds of it"
            deformers = [n for n in movers if cls._deforms(n)]
            found[cmds.listRelatives(shape, parent=True, fullPath=True)[0]] = cls.Moving(
                plug=plug,
                by=[f"{n} ({cmds.nodeType(n)})" for n in deformers or movers],
                why=why,
                skinned=bool(skins),
                solved="unknown" in movers.values(),
            )
        return found

    @classmethod
    def _history(cls, node: str) -> List[str]:
        """What makes *node*'s geometry, nearest first, itself left out."""
        own = cmds.ls(node, long=True)
        return [
            n
            for n in cmds.listHistory(node, pruneDagObjects=True) or []
            if cmds.nodeType(n) not in cls._PLUMBING and cmds.ls(n, long=True) != own
        ]

    @staticmethod
    def _deforms(node: str) -> bool:
        return "geometryFilter" in (cmds.nodeType(node, inherited=True) or ())

    @classmethod
    def sample(
        cls, moving: Dict[str, "Deformation.Moving"], start: float, end: float
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
        """The points of each of *moving* on every frame of *start* to *end*, as
        ``ptk.FbxMedia.state_deformation`` reads them; and ``{transform: why}`` of
        the ones that cannot be sampled.

        A mesh only curves move is read at each time with the scene where it
        stands; one a solver or a cache moves needs the scene played, which is put
        back at its frame after. Each frame is a checkpoint (``ptk.CancelScope``).
        """
        unit = om.MTime.uiUnit()
        frames = [float(f) for f in np.arange(start, end + 1e-6, 1.0)]
        plugs: Dict[str, om.MPlug] = {}
        samples: Dict[str, Dict[str, Any]] = {}
        refused: Dict[str, str] = {}
        room = cls.MOST_VALUES
        for transform, mesh in moving.items():
            plug = om.MGlobal.getSelectionListByName(mesh.plug).getPlug(0)
            rest = cls._points(plug)
            needs = len(frames) * rest.size
            if needs > room:
                refused[transform] = f"{len(rest)} points over {len(frames)} frames are more than is sampled at once"
                continue
            room -= needs
            plugs[transform] = plug
            samples[transform] = {
                "times": [om.MTime(f, unit).asUnits(om.MTime.kSeconds) for f in frames],
                "points": np.empty((len(frames), len(rest), 3), dtype=np.float32),
                "rest": cls._poses(transform, rest),
                "skinned": mesh.skinned,
            }
        played = any(moving[t].solved for t in plugs)
        now = cmds.currentTime(query=True)
        with CoreUtils.suspended_refresh() if played else contextlib.nullcontext():
            try:
                for index, frame in enumerate(frames if plugs else ()):
                    ptk.CancelScope.check()  # Esc on a panel's armed scope
                    if played:
                        cmds.currentTime(frame)
                    at = om.MDGContext.kNormal if played else om.MDGContext(om.MTime(frame, unit))
                    for transform, plug in list(plugs.items()):
                        points = cls._points(plug, at)
                        count = samples[transform]["points"].shape[1]
                        if len(points) == count:
                            samples[transform]["points"][index] = points
                            continue
                        refused[transform] = f"its points change in number ({count}, {len(points)} at frame {frame:g})"
                        del plugs[transform], samples[transform]
            finally:
                if played:
                    cmds.currentTime(now)
        return samples, refused

    @classmethod
    def at(cls, plugs: Dict[str, str], start: float, end: float) -> Dict[str, Tuple[Any, str]]:
        """What the geometry at each of *plugs* does over the frames *start* to *end*.

        Parameters:
            plugs: ``{a plug that takes geometry: the mesh it is of}``.

        Returns:
            ``{plug: (its points at each frame, or None, and why)}``; one that stands still
            is left out.
        """
        time, moving = _GeometryTime(), {}
        for plug, mesh in plugs.items():
            state = time.combine(time.source(s) for s in time._sources(plug))[0]
            if state != "static":
                moving[mesh] = cls.Moving(plug=plug, by=[], why="", skinned=False, solved=state == "unknown")
        samples, refused = cls.sample(moving, start, end) if moving else ({}, {})
        return {
            mesh.plug: (samples[name]["points"], "") if name in samples else (None, refused[name]) for name, mesh in moving.items()
        }

    @classmethod
    def _poses(cls, mesh: str, rest: Any) -> Any:
        """Each pose the FBX may hold *mesh* in: *rest*, as the scene stands, and
        as it is under no deformer, which is how the plug-in writes a clustered
        one."""
        poses = [rest]
        for plug in cmds.deformableShape(mesh, originalGeometry=True) or []:
            if plug:
                points = cls._points(om.MGlobal.getSelectionListByName(plug).getPlug(0))
                if points.shape == rest.shape:
                    poses.append(points)
        return np.array(poses)

    @staticmethod
    def _points(plug: "om.MPlug", context: Optional["om.MDGContext"] = None) -> Any:
        """The mesh at *plug* in *context* (None: as it stands), its points in its own
        space."""
        points = om.MFnMesh(plug.asMObject(context or om.MDGContext.kNormal)).getPoints(om.MSpace.kObject)
        return np.array(points, dtype=np.float64).reshape(-1, 4)[:, :3]
