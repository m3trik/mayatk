# !/usr/bin/python
# coding=utf-8
"""How each awkward scene of Maya is made."""

from contextlib import contextmanager
from typing import Any, Iterator, List, Mapping, Sequence, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    pass
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils


class MayaTrialScenes:
    """Makes the scenes of ``MayaTrialHost``, in a Maya that holds no work of a person's."""

    #: Whether a trial is at work, whose tools leave each scene changed: those hold no person's work.
    _running = False

    @contextmanager
    def session(self) -> Iterator[None]:
        self._refuse_to_lose_work()
        state, infinite, length = (cmds.undoInfo(q=True, **{flag: True}) for flag in ("state", "infinity", "length"))
        settings, self._running = self.settings(), True
        try:
            yield
        finally:
            self._running = False
            cmds.file(new=True, force=True)
            self._set(*settings)
            cmds.undoInfo(state=True, infinity=infinite, length=length)
            cmds.undoInfo(state=state)

    @staticmethod
    def settings() -> Tuple[Any, ...]:
        return (
            cmds.currentUnit(q=True, linear=True),
            cmds.upAxis(q=True, axis=True),
            cmds.currentTime(q=True),
            cmds.autoKeyframe(q=True, state=True),
        )

    @staticmethod
    def _set(unit: str, up: str, time: float, autokey: bool) -> None:
        cmds.currentUnit(linear=unit)
        cmds.upAxis(axis=up)
        cmds.currentTime(time)
        cmds.autoKeyframe(state=autokey)

    def _refuse_to_lose_work(self) -> None:
        """A new scene would take a person's with it, and what they did in one of these since it was made."""
        if not (self._running or cmds.about(batch=True)):
            if cmds.file(q=True, sceneName=True) or cmds.file(q=True, modified=True):
                raise RuntimeError(
                    "A trial starts new scenes, and this one holds work. Run it in a Maya of its own (mayapy)."
                )

    def _start(self) -> None:
        self._refuse_to_lose_work()
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)

    def build(self, scene: Mapping[str, str]) -> List[str]:
        self._start()
        self._set(scene["unit"], scene["up"], 1, False)
        self._per = 1.0 / om.MDistance(1.0, om.MDistance.uiUnit()).asCentimeters()
        self._cube("bystander", (20, 0, 0))
        box = self._mesh(scene["mesh"])
        self._shade(box, scene["shading"])
        cmds.xform(box, rotation=(10, 20, 0))
        self._own(box, scene["own"])
        if scene["history"] != "live":
            cmds.delete(box, constructionHistory=True)
        # By its id from here on: what follows parents and renames it.
        uid = cmds.ls(box, uuid=True)[0]

        def node() -> str:
            return cmds.ls(uid, long=True)[0]

        if scene["parent"] != "none":
            group = cmds.group(node(), name="grp")
            if scene["parent"] == "uneven group":
                cmds.xform(group, rotation=(0, 30, 0), scale=(2, 1, 1))
        self._data(node(), scene["data"])
        self._deform(node(), scene["history"])
        if scene["child"] != "none":
            kid = self._cube("kid", (5, 3, 2)) if scene["child"] == "mesh" else cmds.spaceLocator(name="kid")[0]
            cmds.parent(kid, node())
        self._name(node(), scene["name"])
        self._hold(node(), scene["held"])
        if scene.get("motion") == "animation layer":
            cmds.select(node())
            layer = cmds.animLayer("layer", addSelectedObjects=True)
            for time, value in ((1, 0), (10, 4)):
                cmds.setKeyframe(node(), attribute="translateY", time=time, value=value * self._per, animLayer=layer)
        elif scene.get("motion") == "IK switch":
            self._ride(node())
        self._show(node(), scene["shown"])
        if scene["held"] == "locked":
            for channel in ("tx", "ty", "tz", "rx"):
                cmds.setAttr(f"{node()}.{channel}", lock=True)
        more = [cmds.ls(self._cube("more", (0, 0, 12)), long=True)[0]] if scene["count"] == "two" else []
        if scene.get("file") == "referenced":
            uid = self._as_reference(node())
        given = self._given(node(), scene.get("given", "")) + more
        cmds.currentTime(int(scene["time"]))
        cmds.select(clear=True)
        cmds.autoKeyframe(state=scene["autokey"] == "on")
        cmds.flushUndo()
        cmds.file(modified=False)  # what is done in it from here on is work
        return given

    def _cube(self, name: str, at: Sequence[float], parts: int = 1, history: bool = False) -> str:
        per = self._per
        cube = cmds.polyCube(name=name, w=2 * per, h=per, d=3 * per, sx=parts, sy=parts, sz=parts)[0]
        cmds.xform(cube, worldSpace=True, translation=[v * per for v in at])
        if not history:
            cmds.delete(cube, constructionHistory=True)
        return cube

    def _mesh(self, kind: str) -> str:
        box = self._cube("box", (3, 1, 2), 60 if kind == "dense" else 3, history=True)
        if kind == "ngon and hole":
            cmds.delete(f"{box}.f[0]")
            cmds.polyDelEdge(f"{box}.e[40]", cleanVertices=True)
        elif kind == "locked normals":
            cmds.polySoftEdge(box, angle=0)
            cmds.polyNormalPerVertex(f"{box}.vtx[0:3]", xyz=(0, 1, 0))
        elif kind == "no uvs":
            cmds.polyMapDel(box)
        elif kind == "two uv sets":
            cmds.polyUVSet(box, create=True, uvSet="lightmap")
            cmds.polyCopyUV(box, uvSetNameInput="map1", uvSetName="lightmap")
            cmds.polyColorPerVertex(box, rgb=(1, 0.5, 0), colorDisplayOption=True)
        elif kind == "degenerate":
            # An edge of no length and a face of no area, on a cube still flat: the vertices slide in the
            # planes they lie in (a face bent out of its plane is a condition of its own).
            for moved, onto in ((1, 2), (5, 6)):
                corner = cmds.xform(f"{box}.vtx[{onto}]", q=True, worldSpace=True, translation=True)
                cmds.xform(f"{box}.vtx[{moved}]", worldSpace=True, translation=corner)
        return box

    @staticmethod
    def _shade(box: str, kind: str) -> None:
        if kind == "one":
            return
        count = cmds.polyEvaluate(box, face=True)
        for i, faces in enumerate((f"{box}.f[0:9]", f"{box}.f[10:{count - 1}]")):
            shader = cmds.shadingNode("lambert", asShader=True, name=f"paint{i}")
            group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=f"paint{i}SG")
            cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
            cmds.sets(faces, edit=True, forceElement=group)

    def _own(self, box: str, kind: str) -> None:
        if kind == "mirrored":
            cmds.setAttr(f"{box}.scaleX", -1)
        elif kind == "uneven":
            cmds.setAttr(f"{box}.scale", 1, 2, 0.5)
        elif kind == "pivot off":
            cmds.xform(box, worldSpace=True, pivots=(6 * self._per, 0, 0))
        elif kind == "frozen":
            cmds.makeIdentity(box, apply=True, translate=True, rotate=True, scale=True)

    def _data(self, box: str, kind: str) -> None:
        if kind == "instance":
            twin = cmds.instance(box, name="twin")[0]
            cmds.move(-9 * self._per, 0, 0, twin, relative=True)
        elif kind == "two shapes":
            extra = self._cube("extra", (3, 4, 2))
            cmds.parent(cmds.listRelatives(extra, shapes=True, fullPath=True)[0], box, shape=True, relative=True)
            cmds.delete(extra)

    def _deform(self, box: str, kind: str) -> None:
        if kind == "skin":
            cmds.select(clear=True)
            joints = [
                cmds.joint(name=f"joint{i}", position=(3 * self._per, 2 * i * self._per, 2 * self._per)) for i in (0, 1)
            ]
            cmds.skinCluster(joints, box, toSelectedBones=True)
        elif kind == "blend shape":
            target = cmds.duplicate(box, name="target")[0]
            cmds.move(0.2 * self._per, 0.3 * self._per, 0, f"{target}.vtx[0:5]", relative=True)
            cmds.blendShape(target, box, weight=(0, 0.5))
            cmds.delete(target)

    def _name(self, box: str, kind: str) -> None:
        if kind == "same name":
            other = cmds.group(self._cube("stranger", (-5, 0, 8)), name="other")
            cmds.rename(cmds.listRelatives(other, fullPath=True)[0], "box")
        elif kind == "namespace":
            cmds.namespace(add="ns")
            cmds.rename(box, "ns:box")
        elif kind == "digits":
            self._cube("box2", (-5, 0, 8))
            cmds.rename(box, "box1")

    def _hold(self, box: str, kind: str) -> None:
        if kind in ("keyed", "turning"):  # by keys that move another object too, which no tool is given
            start = cmds.getAttr(f"{box}.translateX")
            channel, values = ("translateX", (start, start + 5 * self._per)) if kind == "keyed" else ("rotateY", (20, 70))
            for time, value in zip((1, 10), values):
                cmds.setKeyframe(box, attribute=channel, time=time, value=value)
            played = cmds.listConnections(f"{box}.{channel}", plugs=True)[0]
            cmds.connectAttr(played, f"{cmds.spaceLocator(name='fellow')[0]}.{channel}")
        elif kind == "constrained":
            cmds.pointConstraint(cmds.spaceLocator(name="holder")[0], box, maintainOffset=True)

    def _ride(self, box: str) -> None:
        """The box on the end of a leg that plants its foot, and swings from the hip from frame 4 to 7 on."""
        ends = []
        for leg in ("ik", "fk"):
            cmds.select(clear=True)
            joints = [
                cmds.joint(name=f"{leg}{i}", position=[v * self._per for v in (0, 4 - 2 * i, i % 2)]) for i in range(3)
            ]
            ends.append(joints[-1])
        for time, turn in ((1, 0), (10, 40)):
            cmds.setKeyframe("fk0", attribute="rotateX", time=time, value=turn)
        handle = cmds.ikHandle(startJoint="ik0", endEffector="ik2", solver="ikRPsolver", name="foot")[0]
        for time, step in ((1, 0), (10, 2)):
            cmds.setKeyframe(handle, attribute="translateZ", time=time, value=step * self._per)
        hold = cmds.parentConstraint(*ends, box, maintainOffset=True)[0]
        for weight, start in zip(cmds.parentConstraint(hold, q=True, weightAliasList=True), (1, 0)):
            for time, value in ((4, start), (7, 1 - start)):
                cmds.setKeyframe(hold, attribute=weight, time=time, value=value)

    @staticmethod
    def _show(box: str, kind: str) -> None:
        if kind == "hidden":
            cmds.setAttr(f"{box}.visibility", False)
        elif kind == "layer":
            layer = cmds.createDisplayLayer(name="layer", empty=True)
            cmds.editDisplayLayerMembers(layer, box, noRecurse=True)
            cmds.setAttr(f"{layer}.displayType", 2)

    def _as_reference(self, box: str) -> str:
        """The scene's box in a file of its own, referenced here in its place."""
        path = ptk.TempArtifacts("mayatk_trial", policy="session").path(extension=".ma").replace("\\", "/")
        cmds.select(box)
        CoreUtils.export_selected(path, "mayaAscii")
        cmds.delete(box)
        cmds.file(path, reference=True, namespace="ref")
        return cmds.ls("ref:box", uuid=True)[0]

    @staticmethod
    def _given(box: str, kind: str) -> List[str]:
        return {
            "nothing": lambda: [],
            "faces": lambda: [f"{box}.f[0:3]"],
            "a shape": lambda: cmds.listRelatives(box, shapes=True, fullPath=True),
            "a group": lambda: cmds.ls(cmds.group(box, name="grp"), long=True),
            "a camera too": lambda: [box, "|persp"],
            "a name that is gone": lambda: ["gone"],
        }.get(kind, lambda: [box])()
