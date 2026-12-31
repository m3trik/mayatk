# !/usr/bin/python
# coding=utf-8
"""Maya's half of the Blendshape Animator: a morph as one weight of a blendShape
node, keyed, with in-between targets for its tweens.

What a tween edit is, which weights it may take and in what order edits apply are
pythontk's (``math_utils/blendshape_animator.py``), over
:class:`MayaBlendshapeHost`.
"""

import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Dict, List, Optional, Sequence, Tuple

import pythontk as ptk

try:
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
    from maya import cmds
except ImportError:
    pass

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.edit_utils.naming._naming import Naming
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils.attributes._attributes import Attributes


@dataclass
class MayaBlendshapeSetup(ptk.BlendshapeSetup):
    """A setup on one weight of a blendShape: a node holds a target at each of its
    weights, so its name alone does not say which morph a tween belongs to.

    Attributes:
        weight_index: The weight's logical index.
        geometry: Which of the meshes the node deforms is the base.
    """

    #: The tag that says which: saved in scenes.
    INDEX_TAG: ClassVar[str] = "weightIndex"
    #: The item the target itself is, at the whole weight. An in-between is at 5000
    #: and a thousand times its weight.
    WHOLE: ClassVar[int] = 6000

    weight_index: int = 0
    geometry: int = 0

    @property
    def weight_plug(self) -> str:
        """The weight, as a plug."""
        return f"{self.morph}.weight[{self.weight_index}]"

    @property
    def items(self) -> str:
        """The plug of the weight's shapes on the base: its in-betweens and its target."""
        return (
            f"{self.morph}.inputTarget[{self.geometry}]"
            f".inputTargetGroup[{self.weight_index}].inputTargetItem"
        )

    @property
    def painted(self) -> Tuple[str, ...]:
        """The plugs of what is painted for each vertex: how much of the node, of all its
        targets and of this one the base takes there."""
        targets = f"{self.morph}.inputTarget[{self.geometry}]"
        return (
            f"{self.morph}.weightList[{self.geometry}].weights",
            f"{targets}.baseWeights",
            f"{targets}.inputTargetGroup[{self.weight_index}].targetWeights",
        )

    @property
    def falloff(self) -> str:
        """The plug a falloff is connected to: how much of the node each vertex takes."""
        return f"{self.morph}.weightFunction[{self.geometry}]"


class MayaBlendshapeHost(ptk.LoggingMixin):
    """What the Blendshape Animator asks of Maya (:class:`pythontk.BlendshapeHost`).

    A mesh is held by its node's UUID, which a rename and another parent leave it.

    A tween is connected to the blendShape as an in-between, so its vertices' moves
    are in the morph as they are made. That is so of the base's own vertices on a
    tween that was given more, too; what was added is on that mesh alone.
    """

    MORPH_TAG = "blendShapeNode"
    #: A blendShape takes an in-between only inside its weight's range.
    TWEENS_AT_ENDS = False
    #: Maya keeps the order of a selection.
    PAIR = "the source first, the target second"
    #: None: a tween's shape has a target of its own, which it alone is in, and the node
    #: plays every one.
    displaced = remarks = ()

    #: The groups tweens have gone under unless one was named: the one they do, and
    #: the one those made at a frame once did.
    TWEEN_GROUPS = ("_morphInbetweens_GRP", "_preciseTweens_GRP")

    #: Where a mesh is connected to a blendShape: node, geometry, weight and item.
    _PLUG = re.compile(
        r"(.+)\.inputTarget\[(\d+)\]\.inputTargetGroup\[(\d+)\]\.inputTargetItem\[(\d+)\]"
    )

    # ------------------------------------------------------------------ meshes
    def find(self, ref: Any) -> Optional[str]:
        """Its UUID; its path where two nodes have one (a file referenced twice)."""
        paths = cmds.ls(str(ref), long=True, objectsOnly=True) if ref else []
        if len(paths) != 1:
            if paths:
                self.logger.error(f"{len(paths)} objects are called {ref}")
            return None
        uuid = cmds.ls(paths[0], uuid=True)[0]
        return uuid if len(cmds.ls(uuid)) == 1 else paths[0]

    def name(self, obj: str) -> Optional[str]:
        """The shortest that names it alone, which every command takes."""
        names = cmds.ls(obj) if obj else []
        return names[0] if len(names) == 1 else None

    @staticmethod
    def _mesh_shape(node: str) -> Optional[str]:
        """The mesh shape *node* is drawn as, or ``None`` when it is no mesh."""
        shape = NodeUtils.get_shape(node) if node else None
        return shape if shape and cmds.nodeType(shape) == "mesh" else None

    def counts(self, obj: str) -> Optional[Tuple[int, int]]:
        name = self.name(obj)
        if not self._mesh_shape(name):
            return None
        return cmds.polyEvaluate(name, vertex=True), cmds.polyEvaluate(name, face=True)

    def base_counts(self, base: str) -> Optional[Tuple[int, int]]:
        """Those of the mesh its blendShape gives out: a smooth on top has more."""
        blendshape = self.blendshape_of(self.name(base))
        if blendshape is None:
            return self.counts(base)
        index = self._geometry_index(blendshape, self.name(base))
        plug = om.MSelectionList().add(f"{blendshape}.outputGeometry[{index}]")
        mesh = om.MFnMesh(plug.getPlug(0).asMObject())
        return mesh.numVertices, mesh.numPolygons

    def selected(self) -> List[str]:
        paths = NodeUtils.resolve_transforms(cmds.ls(selection=True))
        return [self.find(path) for path in paths if self._mesh_shape(path)]

    def active(self) -> None:
        """None: in Maya what is worked on is selected."""

    # ------------------------------------------------------------------ setup
    @classmethod
    def _geometry_index(cls, blendshape: str, mesh: str) -> Optional[int]:
        """Which of the meshes *blendshape* deforms *mesh* is, or ``None``."""
        shape = cls._mesh_shape(mesh)
        if not shape:
            return None
        nodes = om.MSelectionList().add(blendshape).add(shape)
        node = oma.MFnGeometryFilter(nodes.getDependNode(0))
        try:
            return node.indexForOutputShape(nodes.getDependNode(1))
        except RuntimeError:
            return None

    @classmethod
    def blendshape_of(cls, mesh: str) -> Optional[str]:
        """The nearest blendShape that deforms *mesh*, or ``None``: a target's own is
        in its history too."""
        nodes = cmds.ls(cmds.listHistory(mesh) or [], type="blendShape") or []
        return next((n for n in nodes if cls._geometry_index(n, mesh) is not None), None)

    def setups(self, base: str) -> List[MayaBlendshapeSetup]:
        """Every weight of its blendShape that has a target for *base*: first those
        with tweens, then those keyed as a setup's is, then as the node has them. One
        the base had before the animator came is not taken for the animator's.

        A target is read from the plug it is connected to (``None`` where it was
        deleted and its shape is kept). The weight's alias keeps the name a target
        had, and ``blendShape -query -target`` lists the in-betweens among them.
        """
        mesh = self.name(base)
        blendshape = self.blendshape_of(mesh)
        if blendshape is None:
            return []
        geometry = self._geometry_index(blendshape, mesh)
        found = []
        root = f"{blendshape}.inputTarget[{geometry}].inputTargetGroup"
        for index in cmds.getAttr(root, multiIndices=True) or []:
            setup = MayaBlendshapeSetup(base, None, blendshape, index, geometry)
            if cmds.getAttr(setup.items, multiIndices=True):
                setup.target = self._connected(setup, self._whole(setup))
                found.append(setup)
        if len(found) > 1:
            tweens = self.tagged()
            found.sort(
                key=lambda setup: (
                    not any(self._is_of(tween, setup) for tween in tweens),
                    len(self.keys(setup)) < 2,
                )
            )
        return found

    def adopt(self, setup: MayaBlendshapeSetup) -> None:
        """Nothing: a tween is told by the in-between it is connected as."""

    @staticmethod
    def _whole(setup: MayaBlendshapeSetup) -> int:
        """The item *setup*'s target is: the whole weight's, or else the last there is."""
        shapes = cmds.getAttr(setup.items, multiIndices=True) or [setup.WHOLE]
        return setup.WHOLE if setup.WHOLE in shapes else max(shapes)

    @staticmethod
    def _item(weight: float) -> int:
        """The item the in-between at *weight* is."""
        return 5000 + round(weight * 1000)

    def _connected(self, setup: MayaBlendshapeSetup, item: int) -> Optional[str]:
        """The mesh *setup*'s shape *item* is read from, or ``None``."""
        plug = f"{setup.items}[{item}].inputGeomTarget"
        mesh = cmds.listConnections(plug, source=True, destination=False)
        return self.find(mesh[0]) if mesh else None

    def bind(self, base: str, target: str, name: str) -> MayaBlendshapeSetup:
        """The base's blendShape is used where it has one, with the target added at
        a weight of its own: those it had, and their keys, are another morph's."""
        mesh, shape = self.name(base), self.name(target)
        blendshape = self.blendshape_of(mesh)
        if blendshape is None:
            blendshape = cmds.blendShape(
                shape,
                mesh,
                name=ptk.NamingConvention.apply(name, "blendShape"),
                frontOfChain=True,
                origin="world",
            )[0]
            index = 0
            self.logger.info(f"Created blendShape: {blendshape}")
        else:
            index = next(
                (s.weight_index for s in self.setups(base) if s.target == target), None
            )
            if index is None:
                # before the target is on it, unkeyed, for the next Create to find
                self._refuse_locked(blendshape, f"{blendshape}.weight")
                taken = cmds.getAttr(f"{blendshape}.weight", multiIndices=True) or [-1]
                index = max(taken) + 1
                self._add_shape(blendshape, base, target=(mesh, index, shape, 1.0))
                self.logger.info(f"Added {shape} to {blendshape} at weight {index}")
            else:
                self._own_keys_only(f"{blendshape}.weight[{index}]")

        geometry = self._geometry_index(blendshape, mesh)
        envelope = cmds.getAttr(f"{blendshape}.envelope")
        if envelope != 1.0:
            self.logger.warning(
                f"{blendshape}'s envelope is {envelope:g}: the base takes as much of its "
                "shapes, no more"
            )
        return MayaBlendshapeSetup(base, target, blendshape, index, geometry)

    def _add_shape(self, blendshape: str, base: str, **shape) -> None:
        """Add a shape to *blendshape*. Maya compares its mesh with the base as it is
        drawn, which a smooth on top gives other vertices than the node moves."""
        plain = self.counts(base) == self.base_counts(base)
        cmds.blendShape(blendshape, edit=True, topologyCheck=plain, **shape)

    def lost(self, setup: MayaBlendshapeSetup) -> Optional[str]:
        if self.name(setup.base) is None:
            return "Base mesh"
        return None if cmds.objExists(setup.morph) else f"BlendShape {setup.morph}"

    # ------------------------------------------------------------------ keys
    def keys(self, setup: MayaBlendshapeSetup) -> List[float]:
        """On every animation layer: ``keyframe`` reads one layer's of a weight on several.
        Those of a muted channel and of a character set's are the morph's all the same."""
        layers = cmds.nodeType("animBlendNodeBase", derived=True, isTypeName=True)
        curves = Attributes.upstream_anim_curves(
            setup.weight_plug,
            passthrough_types={*layers, "pairBlend", "mute", "character"},
        )
        curves = [curve for curve in curves if not self._feeding(f"{curve}.input")]
        return sorted({t for c in curves for t in cmds.keyframe(c, query=True) or ()})

    @staticmethod
    def _feeding(plug: str) -> Optional[str]:
        """The plug connected to *plug*, a unit conversion aside, or ``None``; the scene's
        own time is none, for a curve with no input reads that."""
        fed = cmds.listConnections(
            plug, source=True, destination=False, plugs=True, skipConversionNodes=True
        )
        return fed[0] if fed and cmds.nodeType(fed[0]) != "time" else None

    @classmethod
    def moved_by(cls, plug: str) -> Optional[str]:
        """What moves *plug* other than one curve of keys on time, in words, or ``None``:
        keys set there would take its place, and a driver is a person's rig. A character
        set's member is keyed as any; keys set on a muted one would take the mute off."""
        source = cls._feeding(plug)
        if source is None:
            return None
        node = source.partition(".")[0]
        if cmds.nodeType(node) == "mute":
            if cmds.getAttr(f"{node}.mute"):
                return "is muted: unmute it first"
            return cls.moved_by(f"{node}.input")
        if cls.character_of(plug):
            return cls.moved_by(source)
        if cmds.objectType(node, isAType="animBlendNodeBase"):
            return "is keyed on animation layers: merge them first"
        if cmds.objectType(node, isAType="animCurve"):
            source = cls._feeding(f"{node}.input")  # as one of driven keys has
        return source and f"is driven by {source}: disconnect it first"

    @classmethod
    def character_of(cls, plug: str) -> Optional[str]:
        """The character set that moves *plug*, a member of it, or ``None``."""
        node = (cls._feeding(plug) or "").partition(".")[0]
        return node if node and cmds.nodeType(node) == "character" else None

    def _own_keys_only(self, plug: str) -> None:
        """Raise ``RuntimeError`` where anything else moves *plug* (:meth:`moved_by`), or
        where it is locked: Maya takes its keys away there and sets none, unsaid."""
        self._refuse_locked(plug.partition(".")[0], plug)
        why = self.moved_by(plug)
        if why:
            raise RuntimeError(f"{plug} {why}")

    @staticmethod
    def _refuse_locked(node: str, plug: str) -> None:
        """Raise ``RuntimeError`` where *node*, or its *plug*, is locked."""
        locked = node if cmds.lockNode(node, query=True, lock=True)[0] else None
        if locked is None and cmds.getAttr(plug, lock=True):
            locked = plug
        if locked:
            raise RuntimeError(f"{locked} is locked: unlock it first")

    def set_keys(self, setup: MayaBlendshapeSetup, start: int, end: int) -> None:
        plug = setup.weight_plug
        self._own_keys_only(plug)
        cmds.cutKey(plug, clear=True)
        for frame, value in ((start, 0.0), (end, 1.0)):
            cmds.setKeyframe(plug, value=value, time=frame)
        cmds.keyTangent(
            plug, time=(start, end), inTangentType="linear", outTangentType="linear"
        )

    def try_weight(self, setup: MayaBlendshapeSetup, weight: float) -> None:
        with self._posed({setup.weight_plug: weight}):
            cmds.refresh()

    @staticmethod
    @contextmanager
    def _posed(values: Dict[str, float], frame: Optional[int] = None):
        """Hold each plug of *values* at its value, and the time at *frame* if one is given.
        Then each has its own again, with the lock and the connection that were in the way.
        Auto Key is off meanwhile: it keys each value set on what has keys."""
        keying = cmds.autoKeyframe(query=True, state=True)
        now = cmds.currentTime(query=True)
        was = {plug: cmds.getAttr(plug) for plug in values}
        locked, sources = [], {}
        cmds.autoKeyframe(state=False)
        try:
            if frame is not None:
                cmds.currentTime(frame)
            for plug, value in values.items():
                if cmds.getAttr(plug, lock=True):
                    cmds.setAttr(plug, lock=False)
                    locked.append(plug)
                if not cmds.getAttr(plug, settable=True):  # keys let a value be set
                    source = cmds.connectionInfo(plug, sourceFromDestination=True)
                    cmds.disconnectAttr(source, plug)
                    sources[plug] = source
                cmds.setAttr(plug, value)
            yield
        finally:
            if frame is not None:
                cmds.currentTime(now)
            for plug, source in sources.items():
                cmds.connectAttr(source, plug)
            for plug, value in was.items():
                if cmds.getAttr(plug, settable=True):
                    cmds.setAttr(plug, value)
            for plug in locked:
                cmds.setAttr(plug, lock=True)
            cmds.autoKeyframe(state=keying)

    @classmethod
    @contextmanager
    def _unweighed(cls, setup: MayaBlendshapeSetup):
        """Hold what the node weighs each vertex by at 1, the whole: what is painted
        (:attr:`MayaBlendshapeSetup.painted`), and a falloff's. Then it is as it was
        again, with its locks and connections."""
        locked = [plug for plug in setup.painted if cmds.getAttr(plug, lock=True)]
        falloff = cmds.connectionInfo(setup.falloff, sourceFromDestination=True)
        try:
            for plug in locked:
                cmds.setAttr(plug, lock=False)
            if falloff:
                cmds.disconnectAttr(falloff, setup.falloff)
            with cls._posed(dict.fromkeys(cls._fixed(setup), 1.0)), cls._unpainted(setup):
                yield
        finally:
            if falloff:
                cmds.connectAttr(falloff, setup.falloff)
            for plug in locked:
                cmds.setAttr(plug, lock=True)

    @staticmethod
    def _fixed(setup: MayaBlendshapeSetup) -> List[str]:
        """The plugs of the painted weights that are locked or connected, each by itself:
        Maya sets no span of them that has one."""
        fixed = []
        for plug in setup.painted:
            locked = cmds.listAttr(plug, multi=True, locked=True) or ()
            fixed.extend(f"{setup.morph}.{name}" for name in locked)
            fed = cmds.listConnections(
                plug, source=True, destination=False, connections=True, plugs=True
            )
            fixed.extend((fed or ())[::2])
        return fixed

    @staticmethod
    @contextmanager
    def _unpainted(setup: MayaBlendshapeSetup):
        """Hold each painted weight at 1, all of them free to be set (:meth:`_fixed`)."""
        held = {}
        for plug in setup.painted:
            painted = cmds.getAttr(plug, multiIndices=True) or []
            for span in ptk.collapse_integer_sequence(
                painted, compress=False, to_string=False
            ):
                held[f"{plug}[{str(span).replace('..', ':')}]"] = None
        try:
            for plug in held:
                values = cmds.getAttr(plug)
                values = values if isinstance(values, list) else [values]
                held[plug] = values
                cmds.setAttr(plug, *[1.0] * len(values), size=len(values))
            yield
        finally:
            for plug, values in held.items():
                if values is not None:
                    cmds.setAttr(plug, *values, size=len(values))

    # ------------------------------------------------------------------ tweens
    def make_tween(
        self,
        setup: MayaBlendshapeSetup,
        name: str,
        weight: float,
        group: str,
        frame: Optional[int] = None,
    ) -> str:
        """The mesh is the blendShape's in-between from the start, so a sculpt shows
        on the base as it is made: Blender has it only once applied. It is this morph's
        shape alone: the node's other weights stand at 0 while it is taken. And it is the
        whole of it: the node weighs an in-between by its envelope, by what is painted and
        by a falloff, so one taken through those would be weighed twice."""
        from mayatk.display_utils._display_utils import DisplayUtils

        mesh, weights = None, f"{setup.morph}.weight"
        pose = {
            f"{weights}[{index}]": 0.0
            for index in cmds.getAttr(weights, multiIndices=True) or ()
        }
        pose[setup.weight_plug] = weight
        pose[f"{setup.morph}.envelope"] = 1.0
        try:
            with self._posed(pose, frame), self._unweighed(setup):
                cmds.refresh()
                copies = cmds.duplicate(
                    self.name(setup.base),
                    name=Naming.strip_illegal_chars(name),
                    returnRootsOnly=True,
                )
                mesh = self.find(copies[0])
                under = self._under(self.name(mesh))
                if under:  # a copy of the base alone
                    cmds.delete(under)
                cmds.delete(self.name(mesh), constructionHistory=True)
                self._take_shape(setup, mesh)
            self._add_inbetween(setup, mesh, weight)
            cmds.parent(self.name(mesh), self._group(group))
            # never the group: it holds the other setups' tweens too
            DisplayUtils.add_to_isolation_set(self.name(mesh))
        except (RuntimeError, TypeError, ValueError) as e:
            if mesh:
                cmds.delete(self.name(mesh))
            raise RuntimeError(e) from e
        return mesh

    def _take_shape(self, setup: MayaBlendshapeSetup, mesh: str) -> None:
        """Give *mesh*, a copy of the base as it is drawn, the shape the blendShape
        gives out, where a smooth, a skin or another deformer stands between: an
        in-between is an offset for each vertex the node moves, before those."""
        given = f"{setup.morph}.outputGeometry[{setup.geometry}]"
        drawn = f"{NodeUtils.get_shape(self.name(setup.base))}.inMesh"
        if cmds.isConnected(given, drawn):
            return
        shape = NodeUtils.get_shape(self.name(mesh))
        cmds.connectAttr(given, f"{shape}.inMesh")
        cmds.polyEvaluate(shape, vertex=True)  # read, it is the mesh's own
        cmds.disconnectAttr(given, f"{shape}.inMesh")

    def _group(self, name: str) -> str:
        """The group called *name*, made when missing, by the name Maya gives it: it
        takes no space, no sign and no digit in front."""
        if not cmds.objExists(name):
            name = Naming.strip_illegal_chars(name).lstrip("0123456789")
            name = name or self.TWEEN_GROUPS[0]
        if not cmds.objExists(name):
            return cmds.group(empty=True, name=name)
        if not cmds.objectType(name, isAType="transform"):
            raise RuntimeError(f"{name} is no group")
        return name

    def _add_inbetween(
        self, setup: MayaBlendshapeSetup, mesh: str, weight: float
    ) -> None:
        """Make *mesh* the weight's in-between at *weight*, in place of one there.

        Maya takes no second mesh at a weight and only prints that it did not, so the
        one there is taken off first, and which is there after is read.

        Raises:
            RuntimeError: Maya did not take it; the one there is as it was.
        """
        item = self._item(weight)
        there = self._connected(setup, item)
        if there == mesh:
            return
        source, plug = "", f"{setup.items}[{item}].inputGeomTarget"
        if there:
            if self.tag(there, ptk.BlendshapeTween.TWEEN):
                # it was told by its connection alone
                self.set_tags(there, self.setup_tags(setup))
            source = cmds.connectionInfo(plug, sourceFromDestination=True)
            cmds.disconnectAttr(source, plug)
        try:
            place = self.name(setup.base), setup.weight_index, self.name(mesh), weight
            self._add_shape(setup.morph, setup.base, inBetween=True, target=place)
        finally:
            taken = self._connected(setup, item) == mesh
            if source and not taken:
                cmds.connectAttr(source, plug, force=True)
        if not taken:
            raise RuntimeError(f"{setup.morph} did not take it at weight {weight:.3f}")
        if there and not self.tag(there, ptk.BlendshapeTween.TWEEN):  # a person's own
            self.logger.warning(
                f"'{self.name(there)}' was the in-between of '{setup.morph}' at {weight:g}: "
                f"'{self.name(mesh)}' takes its place, and that mesh keeps its shape"
            )

    def apply(
        self, setup: MayaBlendshapeSetup, tweens: Sequence[ptk.BlendshapeTween]
    ) -> List[ptk.TweenStatus]:
        statuses = []
        for tween in tweens:
            try:
                self._add_inbetween(setup, tween.obj, tween.weight)
                statuses.append(ptk.TweenStatus.APPLIED)
            except (RuntimeError, ValueError) as e:
                self.logger.error(f"Error applying {tween.mesh}: {e}")
                statuses.append(ptk.TweenStatus.ERROR)
        return statuses

    def holds_target(self, setup: MayaBlendshapeSetup) -> bool:
        """While it is connected: the node reads it as it is."""
        return (
            self._connected(setup, self._whole(setup)) == setup.target
            and self.counts(setup.target) == self.base_counts(setup.base)
        )

    def holder(self, setup: MayaBlendshapeSetup, obj: str) -> Optional[str]:
        """None: a target that differs has other vertices than the base, which no morph
        moves."""
        return None

    def loose(self, setup: MayaBlendshapeSetup) -> List[str]:
        """None: a target's connection says which weight it is of."""
        return []

    def holds(
        self, setup: MayaBlendshapeSetup, tweens: Sequence[ptk.BlendshapeTween]
    ) -> List[bool]:
        """While it is connected: a sculpt shows on the base as it is made."""
        counts = self.base_counts(setup.base)
        return [
            self._connected(setup, self._item(tween.weight)) == tween.obj
            and self.counts(tween.obj) == counts
            for tween in tweens
        ]

    def tagged(self) -> List[str]:
        plugs = f"*.{ptk.BlendshapeTween.TWEEN}"
        paths = cmds.ls(plugs, objectsOnly=True, recursive=True, long=True) or []
        return [self.find(path) for path in paths]

    def tag(self, obj: str, name: str) -> Any:
        node = self.name(obj)
        return cmds.getAttr(f"{node}.{name}") if Attributes.has_attr(node, name) else None

    def setup_tags(self, setup: MayaBlendshapeSetup) -> Dict[str, Any]:
        return {setup.INDEX_TAG: setup.weight_index}

    def set_tags(self, obj: str, tags: Dict[str, Any]) -> None:
        Attributes.create_or_set(self.name(obj), keyable=False, **tags)

    def owners(
        self, objs: Sequence[str], setups: Sequence[MayaBlendshapeSetup]
    ) -> List[Optional[MayaBlendshapeSetup]]:
        return [next((s for s in setups if self._is_of(obj, s)), None) for obj in objs]

    def _is_of(self, obj: str, setup: MayaBlendshapeSetup) -> bool:
        """By the in-between it is connected as, which no rename touches. A copy, and
        one another took the weight of, is connected as none: by its tags, which are
        nobody's where they do not say which weight of several it is for."""
        places = self._inbetweens_of(self.name(obj))
        if places:
            return (setup.morph, setup.geometry, setup.weight_index) in places

        if not self._is_called(setup, self._said(obj, self.MORPH_TAG)):
            return False
        index = self.tag(obj, setup.INDEX_TAG)
        if index is None:
            weights = cmds.getAttr(setup.items.rpartition("[")[0], multiIndices=True)
            index = weights[0] if len(weights) == 1 else None
        if index != setup.weight_index:
            return False
        # A tag may hold the path the base had. One renamed since is still the base
        # where the node deforms no other mesh.
        said = self._said(obj, ptk.BlendshapeTween.BASE)
        meshes = cmds.blendShape(setup.morph, query=True, geometry=True)
        return said == CoreUtils.leaf_name(self.name(setup.base)) or len(meshes) == 1

    def _said(self, obj: str, tag: str) -> str:
        """The name *obj*'s *tag* holds, in the namespace *obj* came in under with its file:
        the tag was written without that."""
        said = CoreUtils.leaf_name(self.tag(obj, tag))
        space = CoreUtils.leaf_name(self.name(obj)).rpartition(":")[0]
        inside = f"{space}:{said}"
        within = ":" not in said or cmds.objExists(inside)  # else it was made in this scene
        return inside if space and within else said

    def _is_called(self, setup: MayaBlendshapeSetup, name: str) -> bool:
        """Whether *name*, as a tag has it, is *setup*'s node: its own, or the one it had
        before a rename, which a tween connected to it still says."""
        if name == setup.morph or cmds.objExists(name):
            return name == setup.morph
        return any(
            self._said(obj, self.MORPH_TAG) == name
            for obj in self.tagged()
            if any(at[0] == setup.morph for at in self._inbetweens_of(self.name(obj)))
        )

    def strays(self, setup: MayaBlendshapeSetup) -> List[Tuple[str, Optional[str]]]:
        """Copies, and what another took the weight of: a tween that is connected is its
        node's, whatever that is called."""
        base, found = CoreUtils.leaf_name(self.name(setup.base)), []
        setups = self.setups(setup.base)
        for obj in self.tagged():
            said = self._said(obj, self.MORPH_TAG)
            if (
                self._said(obj, ptk.BlendshapeTween.BASE) == base
                and self.tag(obj, setup.INDEX_TAG) is not None
                and (said == setup.morph or not cmds.objExists(said))
                and not self._inbetweens_of(self.name(obj))
                and not any(self._is_of(obj, other) for other in setups)
            ):
                found.append((obj, None))
        return found

    def guesses(self, setup: MayaBlendshapeSetup) -> List[Tuple[str, str]]:
        """None: the connection of a tween says whose it is."""
        return []

    def flaw(self, setup: MayaBlendshapeSetup) -> Optional[str]:
        """None: an in-between is the node's own, whatever anything is called."""
        return None

    def _inbetweens_of(self, mesh: str) -> List[Tuple[str, int, int]]:
        """The node, the geometry and the weight of each in-between *mesh* is."""
        shape, found = self._mesh_shape(mesh), []
        plugs = shape and cmds.listConnections(
            shape, source=False, destination=True, plugs=True, type="blendShape"
        )
        for plug in plugs or ():
            at = self._PLUG.match(plug)
            if at and int(at[4]) != MayaBlendshapeSetup.WHOLE:
                found.append((at[1], int(at[2]), int(at[3])))
        return found

    def newest(self, objs: Sequence[str]) -> str:
        """Maya walks its nodes in the order they were made; in a scene opened again,
        in the outliner's, a copy after its original."""
        named = om.MSelectionList()
        for obj in objs:
            named.add(self.name(obj))
        nodes = [named.getDependNode(i) for i in range(len(objs))]
        last, walk = 0, om.MItDependencyNodes(om.MFn.kTransform)
        while not walk.isDone():
            if walk.thisNode() in nodes:
                last = nodes.index(walk.thisNode())
            walk.next()
        return objs[last]

    # ------------------------------------------------------------------ scene
    def show(self, obj: str, shown: bool) -> None:
        cmds.setAttr(f"{self.name(obj)}.visibility", shown)

    @staticmethod
    def _under(node: str) -> List[str]:
        """What stands under the mesh *node*, its own shape aside."""
        found = cmds.listRelatives(node, children=True, type="transform", fullPath=True)
        return found or []

    @staticmethod
    def _would_move(node: str, out_of: str) -> Optional[str]:
        """The channel that *node* would not keep its place for, out from under *out_of*, or
        ``None``. Maya writes there what *out_of* did to it, and one that is locked, keyed or
        driven keeps its value: the node jumps, at once or at the next frame."""
        placed = [
            om.MMatrix(cmds.getAttr(f"{out_of}.{attr}"))
            for attr in ("worldMatrix[0]", "parentInverseMatrix[0]")
        ]
        placed = om.MTransformationMatrix(placed[0] * placed[1])
        space, near = om.MSpace.kTransform, 1e-6
        changed = {
            "translate": placed.translation(space).length() > near,
            "rotate": not placed.rotation(True).isEquivalent(om.MQuaternion(), near),
            "scale": max(abs(size - 1.0) for size in placed.scale(space)) > near,
        }
        # turned or scaled about the parent, a node is moved too
        changed["translate"] = any(changed.values())
        for channel in (name for name, does in changed.items() if does):
            for axis in ("", "X", "Y", "Z"):
                plug = f"{node}.{channel}{axis}"
                drivers = cmds.listConnections(plug, source=True, destination=False)
                held = cmds.ls(drivers, type="constraint") if drivers else []
                if cmds.getAttr(plug, lock=True) or len(held) < len(drivers or ()):
                    return plug
        return None

    def delete(self, objs: Sequence[str]) -> List[str]:
        """What stands under one is moved to its parent, where it stands: it is another's.
        A constraint of its own goes with it. One that cannot give it up, or that it would
        jump out from under, stays."""
        deleted = []
        for obj in objs:
            name = self.name(obj)
            if name is None:
                continue
            try:
                under = self._under(name)
                own = cmds.ls(under, type="constraint", long=True)
                under = [node for node in under if node not in own]
                held = next(filter(None, (self._would_move(n, name) for n in under)), None)
                if held:
                    raise RuntimeError(f"{held} is locked, keyed or driven: it would jump")
                if under:
                    parent = cmds.listRelatives(name, parent=True, fullPath=True)
                    place = {"world": True} if parent is None else {}
                    with CoreUtils.preserved_selection():  # Maya selects what it moves
                        moved = cmds.parent(under, *(parent or ()), **place)
                    self.logger.info(f"Moved out from under {name}: {', '.join(moved)}")
                cmds.delete(self.name(obj))
            except (RuntimeError, ValueError) as e:
                self.logger.warning(f"Could not delete {name}: {e}")
            if self.name(obj) is None:
                deleted.append(name)
        for group in self.TWEEN_GROUPS:
            if cmds.objExists(group) and not cmds.listRelatives(group, children=True):
                cmds.delete(group)
        return deleted

    def select(self, objs: Sequence[str]) -> List[str]:
        names = [self.name(obj) for obj in objs]
        cmds.select(names, replace=True)
        return names

    def clean_history(self, setup: MayaBlendshapeSetup) -> None:
        """Bake what is not a deformer: deleting the history by type would take the
        weight's animCurve, the animation being exported, with it."""
        base = self.name(setup.base)
        before = set(cmds.listHistory(base) or [])
        if not NodeUtils.delete_history(base):  # which warned of why
            self.logger.warning("Could not clean the history completely.")
        removed = before - set(cmds.listHistory(base) or [])
        self.logger.info(f"Cleaned {len(removed)} history nodes")

    def one_undo(self, name: str, edit: Callable[[], Any]) -> Any:
        with CoreUtils.undo_chunk(name):
            return edit()
