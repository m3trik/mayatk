# !/usr/bin/python
# coding=utf-8
"""How objects move, read for ``pythontk.MotionCheck``: bodies of :meth:`mayatk.AnimUtils.get_motion_check`
and :meth:`~mayatk.AnimUtils.compare_motion`. Reached through :class:`mayatk.AnimUtils`; nothing here is
called directly.

The time is stepped, since a matrix asked for at a time (``getAttr -time``, an ``MDGContext``) is wrong
where an expression asks the current time or a solver plays, and slower besides. It is stepped by
``MAnimControl``: ``cmds.currentTime`` leaves a step to undo, so the next undo would take back the time
and not the tool. As any step of time does, it drops what was posed by hand on a keyed channel and not
keyed. That cannot be put back: a channel keyed at another time shows an old value too, until the time is
set, and one of the two is not told from the other.
"""

import itertools
import math
import re

try:
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
    import maya.cmds as cmds
except Exception:
    om = oma = cmds = None

import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils


class _MotionCheckInternal:
    """Private helpers and ``AnimUtils`` method bodies; see the module docstring."""

    @classmethod
    def _get_motion_check(cls, objects, frames, attributes, readers, curves):
        """Body of :meth:`AnimUtils.get_motion_check`."""
        paths = cls._motion_paths(objects)
        if not paths:
            raise ptk.MotionCheck.NothingPlaced(f"None of these is an object with a place: {objects}")
        if frames is None:
            start, end = cls._scene_animation_range()
            frames = np.arange(start, end + 1e-6)
        frames = list(frames)
        asked = dict(attributes=list(ptk.make_iterable(attributes)), readers=dict(readers or {}), curves=curves)
        check = ptk.MotionCheck(frames, cls._motion_tracks(paths, frames, **asked), asked)
        read = {name for track in check.tracks for name in track.values}
        unread = [name for name in (*asked["attributes"], *asked["readers"]) if name not in read]
        if unread:
            raise ValueError(f"None of these has {', '.join(unread)}: {objects}")
        return check

    @classmethod
    def _compare_motion(cls, objects, original, limits, frames, from_first):
        """Body of :meth:`AnimUtils.compare_motion`."""
        if objects is None:
            known = [track.id for track in original.tracks]
            names = [name for uid in dict.fromkeys(id.partition("#")[0] for id in known) for name in cmds.ls(uid, long=True) or []]
            nodes = [om.MGlobal.getSelectionListByName(name).getDependNode(0) for name in names]
            paths = [path for node in nodes for path in om.MDagPath.getAllPathsTo(node)]
            objects = [path.fullPathName() for path, id in zip(paths, cls._motion_ids(paths, known)) if id in known]
        frames = None if frames is None else list(frames)
        at = original.frames if frames is None else frames
        tracks = cls._motion_tracks(cls._motion_paths(objects), at, original=original.tracks, **original.asked)
        return original.compare(tracks, limits, from_first, frames)

    @staticmethod
    def _motion_paths(objects):
        """The transforms given, and the transforms and joints beneath them, each path of an instance one
        of its own. What only drives others (a constraint, an IK handle) is read where it is given."""
        given = cmds.ls(CoreUtils.as_strings(objects), long=True, objectsOnly=True) if objects else []
        given = [node.rpartition("|")[0] if cmds.objectType(node, isAType="shape") else node for node in given or []]
        given = list(dict.fromkeys(node for node in given if cmds.objectType(node, isAType="transform")))
        under = cmds.ls(given, dag=True, allPaths=True, long=True, type="transform") if given else []
        # Which names every place of an instance, those too that stand under none of the given.
        tops = tuple(f"{name}|" for name in given)
        names = dict.fromkeys([*given, *(name for name in under or () if name.startswith(tops))])
        paths = [om.MGlobal.getSelectionListByName(name).getDagPath(0) for name in names]
        plain = [om.MFnDependencyNode(path.node()).typeName in ("transform", "joint") for path in paths]
        return [path for n, (path, one) in enumerate(zip(paths, plain)) if one or n < len(given)]

    @staticmethod
    def _motion_ids(paths, known=()):
        """What names each of *paths* through a rename or a new parent: its node's own id, and for a node
        that stands at several places the ids of the parents that lead to this one (Maya's number of an
        instance changes when another is deleted). A path that has one of *known* above it keeps that."""
        ids, above = [], []
        for path in paths:
            up, parents, apart = om.MDagPath(path), [], []
            own = om.MFnDependencyNode(up.node()).uuid().asString()
            while up.length():
                several = om.MFnDagNode(up.node()).parentCount() > 1
                up.pop()
                parents.append(om.MFnDependencyNode(up.node()).uuid().asString() if up.length() else "world")
                apart += parents[-1:] if several else []
            ids.append("#".join([own, *apart]))
            above.append({own, *parents})
        left = [id for id in dict.fromkeys(known) if id not in ids]
        for n, leads in enumerate(above):
            own = ids[n].partition("#")[0]
            other = next((id for id in left if id.partition("#")[0] == own and leads.issuperset(id.split("#"))), None)
            if other and ids[n] not in known:
                ids[n] = other
                left.remove(other)
        return ids

    @staticmethod
    def _motion_shapes(path):
        """The paths of the shapes drawn at a transform: none that is only a step of another's history."""
        shapes = [om.MDagPath(path).extendToShape(i) for i in range(path.numberOfShapesDirectlyBelow())]
        return [shape for shape in shapes if not om.MFnDagNode(shape).isIntermediateObject]

    @classmethod
    def _motion_tracks(cls, paths, frames, attributes, readers, curves, original=()):
        """A ``ptk.MotionTrack`` of each of *paths*, over *frames*, in centimeters and degrees."""
        names = [path.fullPathName() for path in paths]
        shapes = [cls._motion_shapes(path) for path in paths]
        nodes = [cls._motion_nodes(path, own) for path, own in zip(paths, shapes)]
        plugs = [cls._motion_plugs(own, attributes) for own in nodes]
        matrices = np.empty((len(paths), len(frames), 16))
        values = [{"visibility": []} for _ in paths]
        now, unit = oma.MAnimControl.currentTime(), om.MTime.uiUnit()
        with CoreUtils.suspended_refresh():
            try:
                for i, frame in enumerate(frames):
                    ptk.CancelScope.check()  # Esc on a panel's armed scope
                    oma.MAnimControl.setCurrentTime(om.MTime(float(frame), unit))
                    for n, path in enumerate(paths):
                        matrices[n, i] = path.inclusiveMatrix()
                        row = values[n]
                        # The share of its shapes that is seen: each can be hidden alone.
                        seen = [shape.isVisible() for shape in shapes[n] or (path,)]
                        row["visibility"].append(sum(seen) / len(seen))
                        for name, own in plugs[n].items():
                            row.setdefault(name, []).append([plug.asDouble() * per for plug, per in own])
                        for name, read in readers.items():
                            row.setdefault(name, []).append(read(names[n]))
            finally:
                oma.MAnimControl.setCurrentTime(now)
        ids = cls._motion_ids(paths, [track.id for track in original])
        # A channel the original keyed holds a number once nothing keys it, keyable or not.
        curve = ptk.KeyCurve
        held = {name for t in original for name, own in (t.curves or {}).items() if isinstance(own, curve)}
        keyed = cls._motion_curves(nodes, held) if curves else itertools.repeat(None)
        return [
            ptk.MotionTrack(
                name,
                matrices[n].reshape(-1, 4, 4).transpose(0, 2, 1),  # Maya's are for row vectors
                cls._motion_box(shapes[n]),
                values[n],
                ids[n],
                own,
            )
            for n, (name, own) in enumerate(zip(names, keyed))
        ]

    @staticmethod
    def _motion_box(shapes):
        """The corners of the box of what is drawn at a transform, in its own space; ``None`` for nothing."""
        solid = (om.MFn.kMesh, om.MFn.kNurbsSurface, om.MFn.kNurbsCurve)
        boxes = [om.MFnDagNode(shape).boundingBox for shape in shapes if any(shape.hasFn(kind) for kind in solid)]
        if not boxes:
            return None
        box = om.MBoundingBox()
        for own in boxes:
            box.expand(own)
        return np.array(list(itertools.product(*zip(list(box.min)[:3], list(box.max)[:3]))))

    # --- channels ------------------------------------------------------------------------------------
    @staticmethod
    def _motion_nodes(path, shapes):
        """``[(what the names of its channels begin with, the node), ...]``: the transform, its *shapes*."""
        named = [(f"shape{i + 1 if i else ''}.", om.MFnDependencyNode(shape.node())) for i, shape in enumerate(shapes)]
        return [("", om.MFnDependencyNode(path.node())), *named]

    @staticmethod
    def _channel_name(nodes, begins, attribute):
        """What a channel is called: plainly the transform's, and the first shape's that the transform has
        none of the name of."""
        plain = begins == "shape." and not nodes[0][1].hasAttribute(attribute)
        return attribute if plain else f"{begins}{attribute}"

    @staticmethod
    def _unit(plug):
        """The ``MFnUnitAttribute`` type of a plug, ``None`` for a plain number."""
        attribute = plug.attribute()
        return om.MFnUnitAttribute(attribute).unitType() if attribute.hasFn(om.MFn.kUnitAttribute) else None

    @classmethod
    def _motion_plugs(cls, nodes, attributes):
        """``{attribute: [(plug, what its number is multiplied by), ...]}`` of those the transform or a
        shape of it has: one of a compound's for each part, an angle's in degrees."""
        found, angle = {}, om.MFnUnitAttribute.kAngle
        for name, (_begins, fn) in itertools.product(attributes, nodes):
            if name == "visibility" or name in found or not fn.hasAttribute(name):
                continue  # visibility is read as it is seen, whatever is asked
            plug = fn.findPlug(name, False)
            parts = [plug.child(i) for i in range(plug.numChildren())] if plug.isCompound else [plug]
            found[name] = [(part, math.degrees(1) if cls._unit(part) == angle else 1.0) for part in parts]
        return found

    @classmethod
    def _keyable(cls, fn, known):
        """The attributes of a node that can be keyed, a number each; those of its type from *known*."""
        count = own = fn.attributeCount()
        while own and om.MFnAttribute(fn.attribute(own - 1)).dynamic:  # what was added to this one is last
            own -= 1
        if fn.typeName not in known:
            known[fn.typeName] = [fn.attribute(i) for i in range(own) if cls._is_channel(fn.attribute(i))]
        return known[fn.typeName] + [fn.attribute(i) for i in range(own, count) if cls._is_channel(fn.attribute(i))]

    @staticmethod
    def _is_channel(attribute):
        fn = om.MFnAttribute(attribute)
        numbers = (om.MFn.kNumericAttribute, om.MFn.kUnitAttribute, om.MFn.kEnumAttribute)
        if not fn.keyable or not any(attribute.hasFn(kind) for kind in numbers):
            return False
        while not fn.array and not fn.parent.isNull():  # a number of each vertex is no channel
            fn = om.MFnAttribute(fn.parent)
        return not fn.array

    @classmethod
    def _held_number(cls, plug):
        """What a channel holds, as the channel box shows it: NaN where something drives it."""
        if plug.isDestination or plug.isChild and plug.parent().isDestination:
            return math.nan
        unit, kinds, per = cls._unit(plug), om.MFnUnitAttribute, 1.0
        if unit == kinds.kTime:  # held in seconds
            per = om.MTime(1.0, om.MTime.kSeconds).asUnits(om.MTime.uiUnit())
        elif unit in (kinds.kAngle, kinds.kDistance):
            per = (om.MAngle if unit == kinds.kAngle else om.MDistance).internalToUI(1.0)
        return plug.asDouble() * per

    @classmethod
    def _motion_curves(cls, tracks, held):
        """``{channel: its KeyCurve, or the number it holds}`` of the nodes of each of *tracks*, as the
        graph editor shows them (degrees, the scene's unit): every channel that can be keyed, and those of
        *held*. One behind a layer or a blend is there once for each curve, named with it."""
        wired, names, known, out = [], {}, {}, []
        for nodes in tracks:
            row, own = {}, {}
            for begins, fn in nodes:
                plugs = [fn.findPlug(attribute, True) for attribute in cls._keyable(fn, known)]
                for channel in held:
                    name = channel[len(begins) :] if channel.startswith(begins) else channel
                    if fn.hasAttribute(name) and cls._channel_name(nodes, begins, name) == channel:
                        plugs.append(fn.findPlug(name, True))
                for plug in plugs:
                    if not plug.isCompound:
                        own[cls._channel_name(nodes, begins, plug.partialName(useLongNames=True))] = cls._held_number(plug)
                for plug in fn.getConnections():
                    source = plug.source()
                    if source.isNull:
                        continue
                    channel = cls._channel_name(nodes, begins, plug.partialName(useLongNames=True))
                    for curve in cls._curves_above(source):
                        name = om.MFnDependencyNode(curve).name()
                        row.setdefault(channel if curve == source.node() else f"{channel} ({name})", name)
                        names[name] = None
            wired.append(row)
            out.append(own)
        read = {curve.curve_id: curve for curve in cls._get_key_curves(names)}
        for own, row in zip(out, wired):
            own.update({channel: read[name] for channel, name in row.items() if name in read})
        return out

    @classmethod
    def _is_key_blend(cls, node):
        # By its type: two objects may go by one name.
        kinds = cmds.nodeType(om.MFnDependencyNode(node).typeName, inherited=True, isTypeName=True) or ()
        return any(kind in kinds for kind in cls._KEY_BLEND_TYPES)

    @staticmethod
    def _blend_part(plug):
        """Which of the channels that one blend works out a plug of it is for; ``None`` for all."""
        said = re.search(r"(Translate|Rotate)?([XYZ])\d?$", plug.partialName(useLongNames=True))
        return said and said.groups()

    @classmethod
    def _curves_above(cls, source, depth=8):
        """The animation curves a plug plays: the one it is of, or those behind a layer or a blend."""
        node = source.node()
        if node.hasFn(om.MFn.kAnimCurve):
            return [node]
        if not depth or not cls._is_key_blend(node):
            return []
        if node.hasFn(om.MFn.kCharacter):  # what goes in at a plug of it is what comes out there
            plugs = [source]
        else:
            part, plugs = cls._blend_part(source), om.MFnDependencyNode(node).getConnections()
            plugs = [plug for plug in plugs if part is None or cls._blend_part(plug) in (None, part)]
        above = [plug.source() for plug in plugs]
        found = [curve for one in above if not one.isNull for curve in cls._curves_above(one, depth - 1)]
        return [curve for n, curve in enumerate(found) if curve not in found[:n]]
