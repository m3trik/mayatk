# !/usr/bin/python
# coding=utf-8
"""What only Maya works out, stated in the ``.ma`` it wrote.

The text of a ``.ma`` is a recipe, and its readers (``ptk.MaReading``) follow the most of it
with no Maya. HumanIK, a simulation, a plug-in's node, a modeling step still live in a
mesh's history they cannot. :class:`MaSettling` finds those in the text (``ptk.MaUnread``),
samples them in the Maya that wrote it, and states what came out in their place. The scene
is left as it is.
"""

import contextlib
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np
import pythontk as ptk

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
except Exception:  # read without Maya (the registry, docs tooling, mock tests)
    om = cmds = None

from mayatk.anim_utils.deformation import Deformation, _GeometryTime
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.env_utils.ma_saving import MaSaving


class _MaSettlingInternal:
    """The text of one file, over the open scene it was written from."""

    CHANNELS = {"translate": "animCurveTL", "rotate": "animCurveTA", "scale": "animCurveTU"}

    def __init__(self, text: "ptk.MaText", span: Tuple[float, float]):
        self.text, self.values = text, ptk.MaEval(text)
        self.frames = [float(f) for f in np.arange(span[0], span[1] + 1e-6, 1.0)]
        self.parts = ptk.MaParts(text)
        #: What could not be given whole, a sentence each.
        self.notices: List[str] = []

    def live(self, node: Any) -> str:
        """*node* of the text as the open scene names it."""
        return self.text.path_to(self.text.chains(node.id)[0]) if node.parents or self.text.is_a(node, "dagNode") else node.name

    # ------------------------------------------------------------------ motion
    def motion(self, moved: Dict[int, Tuple[str, List[str]]]) -> None:
        """Key every channel of *moved* (``MaUnread.motion``) as Maya plays it."""
        wanted = []
        for uid, (_kind, channels) in moved.items():
            node = self.text.nodes[uid]
            path = self.live(node)
            for channel in channels:
                plugs = [channel] if channel not in self.CHANNELS else [f"{channel}{axis}" for axis in "XYZ"]
                wanted += [(node, plug, f"{path}.{plug}") for plug in plugs]
        if not wanted:
            return
        held = self._sampled([plug for _node, _name, plug in wanted])
        for node, plug, path in wanted:
            rows = held[path]
            kept = next((name for name in (plug, plug[:-1]) if name in node.sources), None)  # its own wire, or its compound's
            if kept:
                self.text.unwire([(node, kept)])
            if rows.ndim > 1:
                self._matrix(node, plug, rows)
                continue
            self.text.put(node, plug, *([bool(rows[0])] if plug == "visibility" else [float(rows[0])]))
            self.parts.play(node, plug, self.frames, rows, self.CHANNELS.get(plug[:-1], "animCurveTU"))
        kinds = {self.text.nodes[uid].name: kind for uid, (kind, _channels) in moved.items()}
        self.notices.append(ptk.MaUnread.told(kinds, "object lands", "objects land", "as a key a frame: only Maya works out what moves it"))

    def _matrix(self, node: Any, plug: str, rows: Any) -> None:
        """Play a matrix: composed of what it is made of, each part keyed."""
        rows = rows.reshape(-1, 4, 4)
        if np.ptp(rows, axis=0).max() < 1e-9:
            self.text.put(node, plug, *rows[0].ravel().tolist(), kind="matrix")
            return
        made = self.text.make("composeMatrix", f"{node.name}_{plug}")
        parts = {name: [] for name in ("inputTranslate", "inputRotate", "inputScale", "inputShear")}
        near: Sequence[float] = (0.0, 0.0, 0.0)
        for row in rows:
            size, shear, turn, at = ptk.MaMatrix.parts(row.ravel().tolist())
            near = ptk.MaMatrix.nearest(ptk.MaMatrix.euler(turn, 0), near, 0)
            for name, value in zip(parts, (at, near, size, shear)):
                parts[name].append(value)
        for name, values in parts.items():
            for axis, column in zip("XYZ", np.asarray(values).T):
                self.text.put(made, f"{name}{axis}", float(column[0]))
                self.parts.play(made, f"{name}{axis}", self.frames, column, "animCurveTU")
        self.text.wire(made, "outputMatrix", node, plug)

    def _sampled(self, plugs: Sequence[str]) -> Dict[str, Any]:
        """``{plug: its value at each frame}``, in the scene's own units."""
        time = _GeometryTime()
        states = {time.source(s)[0] for plug in plugs for s in time._sources(plug)}
        rows: Dict[str, List[Any]] = {plug: [] for plug in plugs}
        for at in self._played(not states <= {"static", "keyed", "driven"}):
            for plug, held in rows.items():
                held.append(cmds.getAttr(plug, **({} if at is None else {"time": at})))
        return {plug: np.asarray(held, "f8") for plug, held in rows.items()}

    def _played(self, stepped: bool) -> Iterator[Optional[float]]:
        """Each frame to read at; ``None`` where the scene itself was played to it."""
        if not stepped:
            for frame in self.frames:
                ptk.CancelScope.check()
                yield frame
            return
        now = cmds.currentTime(query=True)
        with CoreUtils.suspended_refresh():
            try:
                for frame in self.frames:
                    ptk.CancelScope.check()
                    cmds.currentTime(frame)
                    yield None
            finally:
                cmds.currentTime(now)

    # ------------------------------------------------------------------ geometry
    def shapes(self, waiting: Dict[int, Tuple[str, Any, str]]) -> None:
        """State the geometry of each of *waiting* (``MaUnread.shapes``) where what is
        carried of it begins, and play it where it moves."""
        ends: Dict[Tuple[int, str], Tuple[int, Any, str]] = {}
        for uid, (_kind, node, plug) in waiting.items():
            ends.setdefault((node.id, plug), (uid, node, plug))
        plugs = {key: f"{self.live(node)}.{plug}" for key, (_uid, node, plug) in ends.items()}
        with self._stills(plugs) as (path, names):
            stills = ptk.MaText.load(path)
        moving = Deformation.at({plug: self.live(self.text.nodes[ends[key][0]]) for key, plug in plugs.items()}, self.frames[0], self.frames[-1])
        for key, (uid, node, plug) in ends.items():
            mesh = self.text.nodes[uid]
            (still,) = stills.find(names[key])
            # Only its shape: what wears it, and where it stands, the file says already.
            shape = stills.nodes[still.children[0]]
            held = self.text.make("mesh", f"{self.text.nodes[mesh.parents[0]].name}ShapeResult", self.text.nodes[mesh.parents[0]])
            for name in ("added", "values", "bulk", "sizes", "text", "units"):
                setattr(held, name, getattr(shape, name))
            self.text.say(held, 'setAttr ".io" yes')
            self.text.unwire([(node, plug)])
            last = (held, "outMesh")
            points, why = moving.get(plugs[key], (None, ""))
            name = self.text.nodes[mesh.parents[0]].name
            if why:
                self.notices.append(f"{name} is as it stands now: {why}")
            elif points is not None:
                rest = Deformation._points(om.MGlobal.getSelectionListByName(plugs[key]).getPlug(0))
                last, off = self.parts.deform(held, last, name, rest, points, self.frames)
                if off:
                    self.notices.append(f"{name} plays near the scene's, up to {off:.3g} of its units off")
            self.text.wire(*last, node, plug)
            self._wear(mesh)

    def _wear(self, mesh: Any) -> None:
        """State which of its faces wear what: its history said so, and is gone."""
        for which, _way in enumerate(self.text.chains(mesh.id)):
            shape = om.MFnMesh(om.MGlobal.getSelectionListByName(self.text.path_to(_way)).getDagPath(0))
            groups, faces = shape.getConnectedShaders(which)
            worn = {om.MFnDependencyNode(group).name(): index for index, group in enumerate(groups)}
            faces = np.asarray(faces)
            for plug, ends in list(mesh.outs.items()):
                held = mesh.sources.get(f"{plug}.objectGroupId")
                if held is None or not plug.startswith(f"instObjGroups[{which}].objectGroups["):
                    continue
                part = self.text.nodes[held[0]]
                was = [(self.text.nodes[uid], into) for ends_ in part.outs.values() for uid, into in ends_ if self.text.nodes[uid].type == "groupParts"]
                self.text.unwire(was)
                index = next((worn[self.text.nodes[uid].name] for uid, _into in ends if self.text.nodes[uid].name in worn), None)
                at = np.flatnonzero(faces == index) if index is not None else ()
                if len(at):
                    self.parts.faces(mesh, part, plug, at)

    @contextlib.contextmanager
    def _stills(self, plugs: Dict[Any, str]) -> Iterator[Tuple[str, Dict[Any, str]]]:
        """The geometry at each of *plugs* as it stands, as meshes of a ``.ma`` of their own:
        yields ``(its path, {key: the mesh's name there})``. Made beside the scene's nodes
        for the write alone, outside the undo queue and no edit of the scene's."""
        names: Dict[Any, str] = {}
        with MaSaving.beside(), ptk.TempArtifacts.scoped("mtk_ma_settling") as store:
            made: List[str] = []
            try:
                for key, plug in plugs.items():
                    transform = cmds.createNode("transform", name="settled_geometry#", skipSelect=True)
                    made.append(transform)
                    names[key] = transform
                    data = om.MGlobal.getSelectionListByName(plug).getPlug(0).asMObject()
                    om.MFnMesh().copy(data, om.MGlobal.getSelectionListByName(transform).getDependNode(0))
                path = store.path(".ma")
                cmds.select(made, replace=True)
                MaSaving.write_selection(path)
                yield path, names
            finally:
                if made:
                    cmds.delete(made)


class MaSettling(_MaSettlingInternal):
    """States in the text of a ``.ma`` what only the Maya that wrote it works out.

    Example:
        >>> settling = MaSettling(text, (1, 120))
        >>> if settling.waits:
        ...     settling.settle()
    """

    def __init__(self, text: "ptk.MaText", span: Tuple[float, float]):
        """
        Parameters:
            text: The file, just written of the open scene.
            span: The frames what moves is sampled over.
        """
        super().__init__(text, span)
        unread = ptk.MaUnread(text, self.values)
        self._moved, self._waiting = unread.motion(), unread.shapes()

    @property
    def waits(self) -> bool:
        """Whether there is anything to settle."""
        return bool(self._moved or self._waiting)

    def settle(self) -> List[str]:
        """State it all. Returns what could not be given whole, a sentence each
        (:attr:`notices`)."""
        if self._waiting:
            self.shapes(self._waiting)
        self.motion(self._moved)
        return self.notices


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass
