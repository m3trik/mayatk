# !/usr/bin/python
# coding=utf-8
"""Smart bake module for intelligent pre-bake animation processing.

Analyzes scene objects to detect what requires baking:
- Constraints (parent, point, orient, scale, aim)
- Set Driven Keys (animCurveU* with input connections)
- Expressions
- IK chains (joints driven by ikHandle/ikEffector)
- Motion paths
- Animation layers (anim blend nodes)
- Blend shape weights driven by SDKs/expressions

Auto-detects optimal time range from driver animation.
Designed for Unity/game engine export workflows.
"""

import math
import re
import collections
from contextlib import contextmanager
from typing import (
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
    Union,
    TYPE_CHECKING,
)
from dataclasses import dataclass, field, replace

try:
    from maya import cmds
except ImportError:
    pass

if TYPE_CHECKING:
    import maya.api.OpenMaya as om2  # annotations only; imported per method

    # Resolves the ``restore()`` return annotation for type-checkers only; the
    # real import is done lazily inside the method, keeping bake_session out of
    # module load like the other deferred imports here.
    from mayatk.anim_utils.smart_bake.bake_session import RestoreResult

import pythontk as ptk
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.anim_utils._anim_utils import STANDARD_TRANSFORM_ATTRS
from mayatk.node_utils.attributes._attributes import Attributes


@dataclass
class BakeAnalysis:
    """Analysis result for a single object's bake requirements."""

    object: str
    """The object name being analyzed."""

    driven_channels: Dict[str, List[str]] = field(default_factory=dict)
    """Channels driven by non-keyframe sources. {source_type: [channel_names]}"""

    source_nodes: Dict[str, List[str]] = field(default_factory=dict)
    """Source nodes driving this object. {source_type: [node_names]}"""

    already_keyed: List[str] = field(default_factory=list)
    """Channels that already have direct time-based keyframes."""

    @property
    def requires_bake(self) -> bool:
        """Return True if this object has any driven channels needing bake."""
        return bool(self.driven_channels)

    @property
    def all_driven_channels(self) -> List[str]:
        """Return flat list of all channels that need baking."""
        channels = []
        for ch_list in self.driven_channels.values():
            channels.extend(ch_list)
        return list(set(channels))


@dataclass
class BakeResult:
    """Result container for SmartBake.bake() operation."""

    baked: Dict[str, List[str]] = field(default_factory=dict)
    """Objects that were baked. {object: [channels]}"""

    skipped: List[str] = field(default_factory=list)
    """Objects skipped (no driven channels or bake failed). Every analysed
    object ends in ``baked`` or here -- one that needed nothing included -- so
    nothing the bake was asked about can go unreported."""

    skip_reasons: Dict[str, str] = field(default_factory=dict)
    """Why each object in ``skipped`` was not baked, ``{object: reason}``;
    reasons from more than one phase are joined with ``"; "``."""

    time_range: Tuple[int, int] = (0, 0)
    """Time range used for baking (start, end): the union over every baked
    object, and the range any object with an unknowable driver was baked
    over (see ``object_time_ranges``)."""

    object_time_ranges: Dict[str, Tuple[int, int]] = field(default_factory=dict)
    """The range each baked object was actually sampled over. Narrower than
    ``time_range`` for an object whose drivers all resolve to keyed curves
    (their extent), and a single frame ``(start, start)`` for an object
    whose drivers are provably static -- see ``SmartBake.get_object_time_ranges``."""

    deleted: List[str] = field(default_factory=list)
    """Source nodes deleted (if delete_inputs=True)."""

    optimized: List[str] = field(default_factory=list)
    """Objects whose baked curves went through ``AnimUtils.optimize_keys()``
    (when ``optimize_keys`` names a level). A visibility the bake merged into
    the artist's own curve is not reduced, so an object baked for it alone
    is not here."""

    override_layer: Optional[str] = None
    """Name of override layer created (if use_override_layer=True)."""

    visibility_curves: Dict[str, str] = field(default_factory=dict)
    """Base-layer visibility animCurves **created** by the inherited-vis bake.
    Maps ``{object_long_name: animCurve_node}`` so the caller can
    delete them after export to restore the scene.

    Deliberately excludes objects that already had their own ``.visibility``
    curve: there the baked keys MERGED into the artist's curve, so deleting
    it would destroy authored animation.  Those objects still appear in
    ``baked``; reverse them with ``SmartBake.restore()``, never by deletion
    (and a non-restorable session refuses to bake them at all)."""

    visibility_originals: Dict[str, float] = field(default_factory=dict)
    """Original ``.visibility`` values before bake, for cleanup restoration.
    Maps ``{object_long_name: original_value}``."""

    backup_path: Optional[str] = None
    """Path to backup file saved (if backup_file was used)."""

    muted_drivers: List[str] = field(default_factory=list)
    """Driver nodes that were muted (if mute_drivers=True), and on the base
    layer each expression the bake took every output of
    (:meth:`SmartBake._hold_expressions`)."""

    kept_drivers: Dict[str, str] = field(default_factory=dict)
    """Drivers ``mute_drivers`` or ``delete_inputs`` left as they were,
    ``{node: reason}``: one that also drives something this bake did not key
    (muting or deleting it would freeze that), a scene object the trace
    reports as a driver (a keyed locator at the head of a utility chain), and
    one that refused (a locked node or ``nodeState``, a referenced node)."""

    flattened: Dict[str, str] = field(default_factory=dict)
    """Nodes world-fitted under an ancestor instead of baked in place,
    ``{path before: path after}``: matrix drives whose folded local SHEARS,
    under their nearest shear-free ancestor; and, in a write's fold
    (``SmartBake.fold_offsets``), nodes that ignore their parent, keyed under
    it where they stand (``{path: path}``). Their keys are listed in ``baked``
    under the new path; the session reverses the reparent with the rest of the
    bake."""

    session_id: Optional[str] = None
    """Id of the restore-manifest session recorded for this bake (if
    restorable=True). Pass to ``SmartBake.restore()`` to reverse the bake —
    the manifest persists on the ``data_internal`` node, so restore works
    even after scene save/reopen."""

    restorable: bool = False
    """Whether :meth:`SmartBake.restore` can fully reverse the session in
    ``session_id``: ``False`` for a ``delete_inputs`` Base Layer bake, whose
    session records only what Unbake then reports it cannot rebuild (and the
    backup)."""

    _refused: Set[str] = field(default_factory=set, repr=False)
    """The skipped objects SmartBake declined (see :attr:`declined`)."""

    def skip(self, obj: str, reason: str, declined: bool = True) -> None:
        """Record *obj* as skipped, and why -- the one way into ``skipped``.

        *declined* False marks an object that had nothing to bake (its
        channels are keyed, or nothing drives them): skipped, reported in
        ``skip_reasons``, but not a refusal -- :attr:`declined` leaves it out.
        """
        self.skipped.append(obj)
        if declined:
            self._refused.add(obj)
        prior = self.skip_reasons.get(obj)
        if not prior:
            self.skip_reasons[obj] = reason
        elif reason not in prior.split("; "):
            self.skip_reasons[obj] = f"{prior}; {reason}"

    @property
    def declined(self) -> Dict[str, str]:
        """``{object: reason}`` for the objects SmartBake REFUSED or failed to
        bake -- the ones the user has to act on.  An object skipped because
        there was nothing to bake is in ``skipped`` but not here: counting
        every already-keyed object as "skipped" buried the refusals."""
        return {
            obj: self.skip_reasons.get(obj, "")
            for obj in self.skipped
            if obj in self._refused
        }

    @property
    def baked_count(self) -> int:
        """Number of objects successfully baked."""
        return len(self.baked)

    @property
    def success(self) -> bool:
        """Return True if any objects were baked."""
        return bool(self.baked)

    def describe(self) -> List[str]:
        """What the bake did, one line per fact, for a report (the Smart Bake
        panel's output): each baked object with its channels; what was declined
        and why -- never what merely had nothing to bake: every already-keyed
        object is skipped too, and a count of those buried the refusals; the
        sheared chain nodes flattened; the override layer; the drivers muted or
        deleted, and each one kept and why; the backup. The session is the
        caller's to word (:attr:`session_id`, :attr:`restorable`). Twin of
        blendertk's.

        Returns:
            List[str]: The lines, in that order.
        """
        lines = [f"{obj}: {', '.join(chans)}" for obj, chans in self.baked.items()]
        lines.extend(
            f"Declined {obj}: {reason}" for obj, reason in self.declined.items()
        )
        if self.flattened:
            lines.append(
                f"Flattened {len(self.flattened)} sheared chain node(s): they "
                "fold to a sheared local no key can hold, so they were keyed "
                "exactly under their nearest shear-free ancestor. Unbake returns "
                "them to their chains."
            )
        if self.override_layer:
            lines.append(f"Override layer: {self.override_layer}")
        if self.muted_drivers:
            lines.append(f"Muted {len(self.muted_drivers)} driver(s).")
        if self.deleted:
            lines.append(f"Deleted {len(self.deleted)} driver node(s).")
        lines.extend(
            f"Kept {node}: {reason}" for node, reason in self.kept_drivers.items()
        )
        if self.backup_path:
            lines.append(f"Backup saved: {self.backup_path}")
        return lines


class _SmartBakeInternal:
    """Internal helpers for SmartBake."""

    #: The most nodes :meth:`_unkeyed_consumers` walks from one driver before
    #: it stops trying to prove the driver is the bake's alone.
    CONSUMER_WALK_LIMIT: int = 2000

    @classmethod
    def _keep_reason(cls, node: str, keyed: Set[str]) -> Optional[str]:
        """Why muting or deleting the driver *node* would reach past the bake,
        or None when it is the bake's alone to mute or delete.

        A DAG node other than a constraint or an IK handle is a scene object
        the trace reached through a passthrough (a keyed locator feeding a
        multiplyDivide), never a driver node. Any other node is the bake's
        when everything it drives is keyed (*keyed*: long names, see
        :meth:`_unkeyed_consumers`).
        """
        if cmds.objectType(node, isAType="dagNode") and not any(
            cmds.objectType(node, isAType=kind) for kind in ("constraint", "ikHandle")
        ):
            return "a scene object, not a driver node"
        outside = cls._unkeyed_consumers(node, keyed)
        if outside is None:
            return (
                f"it feeds more than {cls.CONSUMER_WALK_LIMIT} nodes, too many "
                "to prove this bake keyed everything it drives"
            )
        if not outside:
            return None
        names = cmds.ls(outside) or outside
        more = f" and {len(names) - 3} more" if len(names) > 3 else ""
        shown = ", ".join(names[:3])
        return f"it also drives {shown}{more}, which this bake did not key"

    @classmethod
    def _unkeyed_consumers(cls, node: str, keyed: Set[str]) -> Optional[List[str]]:
        """The DAG nodes *node* drives that are not in *keyed*.

        Follows *node*'s outgoing wires through DG nodes and constraints until
        each branch ends at a keyed node or at another DAG node; a message
        link carries no value and is not followed. *keyed* holds long names
        (a DG node, a blendShape, by its name).

        Returns:
            The unkeyed DAG nodes reached (long names), or None past
            :attr:`CONSUMER_WALK_LIMIT` nodes.
        """
        seen = {node}
        frontier = [node]
        outside: List[str] = []
        while frontier:
            pairs = (
                cmds.listConnections(
                    frontier,
                    source=False,
                    destination=True,
                    connections=True,
                    plugs=True,
                    skipConversionNodes=False,
                    fullNodeName=True,
                )
                or []
            )
            reached = [
                dst.split(".", 1)[0]
                for src, dst in zip(pairs[0::2], pairs[1::2])
                if src.rsplit(".", 1)[-1] != "message"
            ]
            reached = [n for n in dict.fromkeys(reached) if n not in seen]
            if not reached:
                break
            seen.update(reached)
            if len(seen) > cls.CONSUMER_WALK_LIMIT:
                return None
            # The objects a branch ends at: DAG nodes, but a constraint is
            # walked through like the DG nodes.
            ends = set(cmds.ls(reached, type="dagNode", long=True) or [])
            if ends:
                ends -= set(cmds.ls(list(ends), type="constraint", long=True) or [])
            frontier = []
            for n in reached:
                if n in keyed:
                    continue
                if n in ends:
                    outside.append(n)
                else:
                    frontier.append(n)
        return outside

    @staticmethod
    def _baked_curves(
        baked: Dict[str, List[str]],
        layer: Optional[str] = None,
        skip_visibility: Iterable[str] = (),
    ) -> Dict[str, Set[str]]:
        """``{object: the curves keying its baked channels}``, for each
        object with any.

        A plug the override *layer* holds keeps its curve behind the layer's
        blend node, which a direct connection query does not see; every other
        baked plug (a base-layer bake, the matrix pass, which no layer can
        hold, the inherited-visibility keys) is keyed directly. The visibility
        of an object in *skip_visibility* is the artist's curve the bake
        merged into, not the bake's.
        """
        layer = layer if layer and cmds.objExists(layer) else None
        skip_visibility = set(skip_visibility)
        found: Dict[str, Set[str]] = {}
        for obj, channels in baked.items():
            for ch in channels:
                if ch == "v" and obj in skip_visibility:
                    continue
                plug = f"{obj}.{ch}"
                curves = cmds.listConnections(
                    plug, type="animCurve", source=True, destination=False
                )
                if not curves and layer:
                    curves = cmds.animLayer(layer, query=True, findCurveForPlug=plug)
                if curves:
                    found.setdefault(obj, set()).update(curves)
        return found

    @staticmethod
    def _long_names(names: List[str]) -> Dict[str, str]:
        """``{name: long DAG path}`` for *names*, each resolved as given.

        One ``ls -long`` over the batch; only a shortfall (a name that no
        longer resolves, or resolves to several) falls back to one query per
        name, so a stale path costs its own lookup and nothing else.
        """
        names = list(names)
        longs = cmds.ls(names, long=True) or []
        if len(longs) == len(names):
            return dict(zip(names, longs))
        return {n: (cmds.ls(n, long=True) or [n])[0] for n in names}

    @staticmethod
    def _node_types(nodes: List[str]) -> Dict[str, str]:
        """``{node: nodeType}`` from one ``ls -showType`` over *nodes*."""
        flat = cmds.ls(list(nodes), showType=True) or []
        return dict(zip(flat[0::2], flat[1::2]))

    @staticmethod
    def _curves_with_input(curves: List[str]) -> Set[str]:
        """The animCurves among *curves* whose ``.input`` is connected -- the
        set-driven keys -- from one ``listConnections`` over the batch."""
        if not curves:
            return set()
        pairs = (
            cmds.listConnections(
                [f"{curve}.input" for curve in curves],
                source=True,
                destination=False,
                connections=True,
                plugs=True,
            )
            or []
        )
        return {dest.split(".")[0] for dest in pairs[0::2]}

    @staticmethod
    def _fed_by_pair_blend(obj: str, channels: List[str]) -> bool:
        """Whether any of *obj*'s *channels* reads a ``pairBlend`` output."""
        for channel in channels:
            sources = (
                cmds.listConnections(
                    f"{obj}.{channel}",
                    source=True,
                    destination=False,
                    skipConversionNodes=True,
                )
                or []
            )
            if any(cmds.nodeType(src) == "pairBlend" for src in sources):
                return True
        return False

    @staticmethod
    def _blend_shapes_of(objects: List[str]) -> Set[str]:
        """blendShape deformers in the deformer chains of the shapes under
        *objects* -- one ``listRelatives`` and one ``findDeformers`` over the
        batch. A face's blend shape sits in front of its skinCluster, feeding
        the skinCluster rather than the shape, so the chain is read, not the
        shape's own inputs."""
        try:
            shapes = (
                cmds.listRelatives(
                    objects, shapes=True, noIntermediate=True, fullPath=True
                )
                or []
            )
        except (RuntimeError, ValueError):
            # A name that no longer resolves fails the batch inside Maya.
            shapes = []
            for obj in objects:
                try:
                    shapes += (
                        cmds.listRelatives(
                            obj, shapes=True, noIntermediate=True, fullPath=True
                        )
                        or []
                    )
                except (RuntimeError, ValueError):
                    continue
        if not shapes:
            return set()
        deformers = cmds.findDeformers(shapes) or []
        return set(cmds.ls(deformers, type="blendShape") or [])

    @staticmethod
    def _layer_sample_kind(plug) -> Optional[str]:
        """How the one-pass layer bake keys *plug*, or ``None`` if it cannot.

        ``"angle"`` (a doubleAngle -- Euler-unwrapped like ``bakeResults
        -minimizeRotation``), ``"linear"`` (a doubleLinear) or ``"scalar"``
        (a plain double/float). Everything else -- bool, enum, int, time,
        compound, array, a locked plug, or a child whose COMPOUND parent is the
        connected one -- keeps the ``bakeResults`` path, whose behavior on
        those was never measured against this one.
        """
        import maya.api.OpenMaya as om2

        if plug.isCompound or plug.isArray or plug.isLocked:
            return None
        if not plug.isDestination and plug.isChild and plug.parent().isDestination:
            return None
        attr = plug.attribute()
        if attr.hasFn(om2.MFn.kUnitAttribute):
            unit = om2.MFnUnitAttribute(attr).unitType()
            if unit == om2.MFnUnitAttribute.kAngle:
                return "angle"
            if unit == om2.MFnUnitAttribute.kDistance:
                return "linear"
            return None
        if attr.hasFn(om2.MFn.kNumericAttribute):
            numeric = om2.MFnNumericAttribute(attr).numericType()
            if numeric in (om2.MFnNumericData.kDouble, om2.MFnNumericData.kFloat):
                return "scalar"
        return None

    #: ``MEulerRotation.order`` (the ``rotateOrder`` enum) -> its axes, the
    #: first applied first: ``ptk.Quaternion``'s spelling of an order.
    _EULER_ORDERS = ("xyz", "yzx", "zxy", "xzy", "yxz", "zyx")

    @classmethod
    def _nearest_euler(cls, euler, previous):
        """*euler* spelled to sit nearest *previous* (``ptk.Quaternion.euler_near``,
        the rule pythontk's glTF reader keys with too).

        The Euler filter a per-frame decomposition needs: each frame's split
        is independent, so without it a rotation passing 180 degrees flips to
        its twin triple and the curve jumps, and at gimbal lock
        ``MEulerRotation`` puts the whole turn on the inner angle, which spiked
        both curves of a sweep riding the outer one for a frame.
        """
        import maya.api.OpenMaya as om2

        if previous is None:
            return euler
        near = ptk.Quaternion.euler_near(
            cls._EULER_ORDERS[euler.order],
            [math.degrees(v) for v in (euler.x, euler.y, euler.z)],
            [math.degrees(v) for v in (previous.x, previous.y, previous.z)],
        )
        return om2.MEulerRotation([math.radians(v) for v in near], euler.order)

    @staticmethod
    def _set_doubles(pairs) -> None:
        """``MPlug.setDouble`` each ``(plug, value)`` whose plug holds another value.

        An undo replay: a plug the edit never moved, a locked one included, is
        never set.
        """
        for plug, value in pairs:
            if plug.asDouble() != value:
                plug.setDouble(value)

    @classmethod
    def _write_matrix_keys(
        cls,
        obj: str,
        channels: List[str],
        frames: List[int],
        samples: Dict[int, "om2.MMatrix"],
        keys: bool = True,
        replace: bool = False,
    ) -> bool:
        """Key *channels* of *obj* from per-frame local matrices through om2.

        Per frame: ``MTransformationMatrix`` (Maya's own decomposition) gives
        scale and the full rotation; ``rotateAxis`` and ``jointOrient`` are
        factored back out, the result expressed in the node's rotate order
        and kept Euler-continuous with the previous frame. Scale and rotation
        are then set on the node's plugs with translation zeroed, so the
        node ITSELF resolves whatever else shapes its matrix -- pivots, pivot
        translates, orient -- and the translation is the difference between
        the sampled matrix and that partial one. The node's ``matrix`` plug
        must then reproduce the sample exactly, every frame, or nothing is
        written and the caller takes the cmds path (a locked plug refuses
        the set the same way; shear is not modeled, so a sheared sample
        fails the check by construction). Keys land through one
        ``MFnAnimCurve.addKeys`` per channel: no ``currentTime``, ``xform``
        or ``setKeyframe`` in the loop -- measured 11-14x the cmds pair,
        which was 69 s of a 118 s production-scale bake.

        The cmds pair cannot do this for a pivoted transform at all:
        ``xform -matrix`` folds the pivot compensation into
        ``rotatePivotTranslate``, which is never keyed, so every frame
        inherits the last frame's value (pinned by
        ``test_matrix_bake_on_pivoted_transform_matches_worlds``).

        *keys* False leaves the decomposition of the (single) frame on the
        plugs as plain values -- a static fold, which must ship no curve.
        *replace* clears an existing curve's keys before keying it, so a key
        between the sampled frames (a fractional one) cannot survive holding
        the unfolded value.

        Returns:
            True when the keys were written; False when none was, and the
            caller keys the channels through cmds instead.
        """
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2

        from mayatk.core_utils.undo_recorder import UndoRecorder

        sel = om2.MSelectionList()
        sel.add(obj)
        dep = om2.MFnDependencyNode(sel.getDependNode(0))
        order = cmds.getAttr(f"{obj}.rotateOrder")
        ra_inv = (
            om2.MEulerRotation(
                *[math.radians(v) for v in cmds.getAttr(f"{obj}.rotateAxis")[0]]
            )
            .asQuaternion()
            .inverse()
        )
        jo_inv = om2.MQuaternion()
        if cmds.attributeQuery("jointOrient", node=obj, exists=True):
            jo_inv = (
                om2.MEulerRotation(
                    *[math.radians(v) for v in cmds.getAttr(f"{obj}.jointOrient")[0]]
                )
                .asQuaternion()
                .inverse()
            )
        plugs = [dep.findPlug(name, False) for name in cls.MATRIX_BAKE_CHANNELS]
        matrix_plug = dep.findPlug("matrix", False)

        # matrix = [S][RA][R][JO][T] (pivot terms aside): the full rotation
        # Maya reports is RA * R * JO, so R = RA^-1 * (RA R JO) * JO^-1 in
        # Maya's row order.
        rows: List[List[float]] = []
        previous = None
        with UndoRecorder.record() as recorder:
            # The trial sets move the plugs' own values. An undo puts back the
            # ones that moved -- what a channel shows once the undo deletes the
            # curve made on it -- and a redo moves them again.
            with recorder.state(
                lambda: [plug.asDouble() for plug in plugs],
                lambda values: cls._set_doubles(zip(plugs, values)),
            ):
                try:
                    for frame in frames:
                        target = samples[frame]
                        mt = om2.MTransformationMatrix(target)
                        s = mt.scale(om2.MSpace.kTransform)
                        q = ra_inv * mt.rotation(asQuaternion=True) * jo_inv
                        euler = _SmartBakeInternal._nearest_euler(
                            q.asEulerRotation().reorder(order), previous
                        )
                        previous = euler
                        partial_values = (0.0, 0.0, 0.0, euler.x, euler.y, euler.z, *s)
                        for plug, value in zip(plugs, partial_values):
                            plug.setDouble(value)
                        partial = om2.MFnMatrixData(matrix_plug.asMObject()).matrix()
                        t = [
                            target.getElement(3, axis) - partial.getElement(3, axis)
                            for axis in range(3)
                        ]
                        for plug, value in zip(plugs[:3], t):
                            plug.setDouble(value)
                        rebuilt = om2.MFnMatrixData(matrix_plug.asMObject()).matrix()
                        if not rebuilt.isEquivalent(target, 1e-5):
                            return False
                        rows.append([*t, euler.x, euler.y, euler.z, *s])
                except RuntimeError:
                    return False  # a locked or connected plug refused the set

            if not keys:
                return True  # the plugs hold the folded values
            unit = om2.MTime.uiUnit()
            times = om2.MTimeArray([om2.MTime(frame, unit) for frame in frames])
            for index, (name, plug) in enumerate(zip(cls.MATRIX_BAKE_CHANNELS, plugs)):
                if name not in channels:
                    continue
                values = [row[index] for row in rows]
                existing = (
                    cmds.listConnections(
                        f"{obj}.{name}",
                        type="animCurve",
                        source=True,
                        destination=False,
                    )
                    or []
                )
                if existing:
                    # setKeyframe semantics on the artist's curve: replace or
                    # insert at each sampled time, every other key kept.
                    sel.clear()
                    sel.add(existing[0])
                    curve = oma2.MFnAnimCurve(sel.getDependNode(0))
                    if replace:
                        for key in reversed(range(curve.numKeys)):
                            curve.remove(key, **recorder.anim)
                    for time_value, value in zip(times, values):
                        curve.addKey(time_value, value, **recorder.anim)
                else:
                    curve = oma2.MFnAnimCurve()
                    modifier = om2.MDGModifier()
                    curve.create(plug, modifier=modifier)
                    modifier.doIt()
                    recorder.modifier(modifier)
                    curve.addKeys(times, values, **recorder.anim)
        return True


class _TimeDependency:
    """Over which frames can a plug change?

    The walk behind :meth:`SmartBake.get_object_time_ranges`, run upstream
    from whatever drives an object until every wire reaches one of three
    answers:

    - **known** + key times -- the wire reduces to time-driven animCurves
      with constant infinity, so its value can only change between their
      first and last key.
    - **static** -- nothing time-dependent anywhere upstream.
    - **unknown** -- a node the walk cannot reason about.

    Combining is pessimistic: one unknown makes the whole answer unknown and
    the caller falls back to the global range, which is what every object got
    before this existed. An omission here therefore costs frames, never
    motion -- the only error that matters is a range too narrow for the
    motion in it.

    Results are memoised per plug and per node; a cycle (a constraint reading
    the node it constrains, a target-weight alias feeding its own compound,
    an IK chain joint reporting the handle that solves it) resolves as
    unknown rather than recursing.
    """

    #: Nodes whose output is a pure function of their incoming connections.
    #: The walk continues THROUGH these to whatever animates them; a type not
    #: listed ends the walk as unknown. Deliberately a whitelist -- a node
    #: nobody vetted stays conservative. This asks what a driver DEPENDS ON,
    #: a different question from ``Attributes.PASSTHROUGH_TYPES`` (what a
    #: driver IS: a matrix network is reported as a matrix drive, not as
    #: whatever feeds it).
    DERIVED_TYPES: Set[str] = set(Attributes.PASSTHROUGH_TYPES) | {
        # scalar math beyond the passthrough set
        "remapColor",
        "remapHsv",
        "choice",
        "gammaCorrect",
        # matrix
        "multMatrix",
        "addMatrix",
        "wtAddMatrix",
        "composeMatrix",
        "decomposeMatrix",
        "inverseMatrix",
        "transposeMatrix",
        "blendMatrix",
        "pickMatrix",
        "aimMatrix",
        "parentMatrix",
        "holdMatrix",
        "passMatrix",
        "fourByFourMatrix",
        "pointMatrixMult",
        "rowFromMatrix",
        "columnFromMatrix",
        # measurement
        "distanceBetween",
        "curveInfo",
        "arcLengthDimension",
        "angleBetween",
        "vectorProduct",
        "pointOnCurveInfo",
        "pointOnSurfaceInfo",
        "closestPointOnMesh",
        "closestPointOnSurface",
        "nearestPointOnCurve",
        "uvPin",
        "proximityPin",
        # deformers -- pure functions of their influences and input geometry
        "skinCluster",
        "blendShape",
        "cluster",
        "ffd",
        "lattice",
        "wire",
        "deltaMush",
        "softMod",
        "sculpt",
        "nonLinear",
        "tweak",
        "groupParts",
        "groupId",
        "transformGeometry",
    }

    #: A DAG node's WORLD placement: its own locals and every ancestor.
    _WORLD_MATRIX_ATTRS: Set[str] = {"worldMatrix", "worldInverseMatrix"}

    #: Its PARENT's placement -- the ancestors WITHOUT the node itself, which
    #: is what lets a constraint read ``constraintParentInverseMatrix``
    #: without walking back into the node it drives.
    _PARENT_MATRIX_ATTRS: Set[str] = {"parentMatrix", "parentInverseMatrix"}

    #: Its LOCAL matrix only.
    _LOCAL_MATRIX_OUT_ATTRS: Set[str] = {"matrix", "inverseMatrix", "xformMatrix"}

    #: Wiring that describes an IK handle's STRUCTURE rather than its input;
    #: :meth:`ik` follows these explicitly and skips them in its generic walk.
    _IK_STRUCTURAL_ATTRS: Set[str] = {
        "ikSolver",
        "startJoint",
        "endEffector",
        "inCurve",
    }

    #: Transform attributes whose input can move a node's LOCAL matrix. An
    #: incoming wire on any of them decides the node's state.
    _LOCAL_MATRIX_ATTRS: Set[str] = {
        "translate",
        "translateX",
        "translateY",
        "translateZ",
        "rotate",
        "rotateX",
        "rotateY",
        "rotateZ",
        "scale",
        "scaleX",
        "scaleY",
        "scaleZ",
        "shear",
        "shearXY",
        "shearXZ",
        "shearYZ",
        "rotatePivot",
        "rotatePivotTranslate",
        "scalePivot",
        "scalePivotTranslate",
        "rotateAxis",
        "rotateOrder",
        "jointOrient",
        "inheritsTransform",
        "offsetParentMatrix",
        "inverseScale",
        "segmentScaleCompensate",
    }

    #: Expression text that makes its output time-dependent or
    #: non-deterministic however static its inputs are.
    _DYNAMIC_EXPRESSION = re.compile(
        r"\b(time|frame|rand|noise|gauss|sphrand|seed|dnoise)\b"
    )

    #: Wires deep past which the walk gives up. A rig does not nest this
    #: far, and unknown is the safe answer for a graph that does. Kept well
    #: under Python's own recursion limit: each wire costs about six frames,
    #: and a RecursionError here would abort the bake rather than widen a
    #: range.
    _MAX_DEPTH: int = 100

    UNKNOWN: Tuple[str, List[float]] = ("unknown", [])
    STATIC: Tuple[str, List[float]] = ("static", [])

    def __init__(self):
        from mayatk.anim_utils._anim_utils import AnimUtils

        self._time_curve_types = set(AnimUtils.TIME_CURVE_TYPES)
        self._wired_cache: Dict[str, Tuple[str, List[float]]] = {}
        self._local_cache: Dict[str, Tuple[str, List[float]]] = {}
        self._plug_cache: Dict[str, Tuple[str, List[float]]] = {}
        self._source_cache: Dict[str, Tuple[str, List[float]]] = {}
        self._driver_cache: Dict[Tuple[str, str], Tuple[str, List[float]]] = {}
        self._curve_cache: Dict[str, Optional[List[float]]] = {}
        self._type_cache: Dict[str, str] = {}
        self._constraint_cache: Dict[str, bool] = {}
        self._long_cache: Dict[str, str] = {}
        self._ik_handles: Optional[Dict[str, List[str]]] = None
        self._scene_reads_time: Optional[bool] = None
        self._visiting: Set[str] = set()

    # -- primitives ---------------------------------------------------------

    def combine(
        self, parts: Iterable[Tuple[str, List[float]]]
    ) -> Tuple[str, List[float]]:
        """Every dependency of one thing, folded into a single answer.

        Collapsed to ``[first, last]`` at every step, not accumulated: only
        the extremes are ever read, and a rig reaches the same curve down
        hundreds of paths -- keeping each path's times ran a production
        scene out of memory before it finished resolving.
        """
        first = last = None
        state = "static"
        for part_state, part_times in parts:
            if part_state == "unknown":
                return self.UNKNOWN
            if part_state == "known":
                state = "known"
                if part_times:
                    low, high = min(part_times), max(part_times)
                    first = low if first is None else min(first, low)
                    last = high if last is None else max(last, high)
        return (state, [] if first is None else [first, last])

    def node_type(self, node: str) -> str:
        if node not in self._type_cache:
            try:
                self._type_cache[node] = cmds.nodeType(node)
            except Exception:  # a name that no longer resolves
                self._type_cache[node] = ""
        return self._type_cache[node]

    def is_constraint(self, node: str) -> bool:
        from mayatk.node_utils._node_utils import NodeUtils

        if node not in self._constraint_cache:
            self._constraint_cache[node] = bool(NodeUtils.is_constraint(node))
        return self._constraint_cache[node]

    def long_name(self, node: str) -> str:
        if node not in self._long_cache:
            self._long_cache[node] = (cmds.ls(node, long=True) or [node])[0]
        return self._long_cache[node]

    def ik_handles_of(self, node: str) -> List[str]:
        """The IK handles whose chain spans *node*, whose solutions move it
        without any connection to say so."""
        if self._ik_handles is None:
            from mayatk.rig_utils._rig_utils import RigUtils

            self._ik_handles = RigUtils.ik_handles_by_joint()
        return self._ik_handles.get(self.long_name(node), [])

    @staticmethod
    def _split(plug: str) -> Tuple[str, str]:
        """``(node, root attribute)`` of a plug, indices and children dropped."""
        node, _, attr = plug.partition(".")
        return node, attr.split(".")[0].split("[")[0]

    @staticmethod
    def _sources(node_or_plug: str) -> List[str]:
        return (
            cmds.listConnections(
                node_or_plug, source=True, destination=False, plugs=True
            )
            or []
        )

    @staticmethod
    def ancestors_of(node: str) -> List[str]:
        parts = (cmds.ls(node, long=True) or [node])[0].split("|")[1:]
        return ["|" + "|".join(parts[:depth]) for depth in range(1, len(parts))]

    def curve_extent(self, curve: str) -> Optional[List[float]]:
        """[first, last] key time of a time curve, or None when its infinity
        keeps it moving past its keys."""
        if curve not in self._curve_cache:
            # 0 = constant; linear / cycle / cycleRelative / oscillate keep
            # the curve moving past its keys.
            if cmds.getAttr(f"{curve}.preInfinity") or cmds.getAttr(
                f"{curve}.postInfinity"
            ):
                self._curve_cache[curve] = None
            else:
                first = cmds.findKeyframe(curve, which="first")
                last = cmds.findKeyframe(curve, which="last")
                self._curve_cache[curve] = [float(first), float(last)]
        return self._curve_cache[curve]

    # -- the walk -----------------------------------------------------------

    def source(self, src_plug: str) -> Tuple[str, List[float]]:
        """State of one incoming wire, traced to its animated leaves.

        The dispatch every other method funnels through: an animCurve ends
        the walk with its key extent, a driver kind defers to :meth:`driver`,
        a DAG node's plug asks what that attribute (or that placement)
        depends on, a derived node recurses into everything feeding it, and
        anything else is unknown.
        """
        cached = self._source_cache.get(src_plug)
        if cached is not None:
            return cached
        if src_plug in self._visiting or len(self._visiting) > self._MAX_DEPTH:
            return self.UNKNOWN  # a cycle, or a graph too deep to be real
        self._visiting.add(src_plug)
        try:
            found = self._resolve_source(src_plug)
        finally:
            self._visiting.discard(src_plug)
        self._source_cache[src_plug] = found
        return found

    #: Node types read as the driver kind they are (:meth:`driver`).
    _NODE_TYPE_KINDS: Dict[str, str] = {
        "expression": "expression",
        "motionPath": "motion_path",
        "ikHandle": "ik",
    }

    def _resolve_source(self, src_plug: str) -> Tuple[str, List[float]]:
        node, attr = self._split(src_plug)
        if attr == "message":
            # An identity reference, not data -- a skinCluster naming its
            # bindPose, a shader naming its material info. Nothing can
            # change through it, so it says nothing about time.
            return self.STATIC
        node_type = self.node_type(node)
        if not node_type:
            return self.UNKNOWN
        if node_type in self._time_curve_types:
            extent = self.curve_extent(node)
            return ("known", extent) if extent is not None else self.UNKNOWN
        kind = self._NODE_TYPE_KINDS.get(node_type)
        if kind:
            return self.driver(kind, node)
        if node_type == "ikEffector":
            # A solver writes an effector's translation with no wire to
            # follow; the handle above it carries the chain's timing.
            return self.UNKNOWN
        if self.is_constraint(node):
            return self.driver("constraint", node)
        if cmds.objectType(node, isAType="dagNode"):
            return self._dag_source(node, attr)
        return self.node_output(node)

    def _dag_source(self, node: str, attr: str) -> Tuple[str, List[float]]:
        """What a plug ON a DAG node depends on.

        Which question to ask is the attribute's business: a world matrix
        carries the whole lineage, a parent matrix carries the ancestors
        WITHOUT the node (so a constraint reading it cannot walk back into
        the node it drives), a local matrix carries only that node, geometry
        carries its deformer chain, and anything else is just that attribute.
        """
        if attr in self._WORLD_MATRIX_ATTRS:
            return self.lineage(node)
        if attr in self._PARENT_MATRIX_ATTRS:
            return self.combine(self.local(a) for a in self.ancestors_of(node))
        if attr in self._LOCAL_MATRIX_OUT_ATTRS:
            return self.local(node)
        if cmds.objectType(node, isAType="geometryShape"):
            return self.geometry(node, attr)
        return self.plug(f"{node}.{attr}")

    def node_output(self, node: str) -> Tuple[str, List[float]]:
        """What a whole node's output can depend on: everything wired into
        it, for the node types whose output is a pure function of that."""
        if self.node_type(node) not in self.DERIVED_TYPES:
            return self.UNKNOWN
        sources = self._sources(node)
        return self.combine(self.source(s) for s in sources) if sources else self.STATIC

    def geometry(self, shape: str, attr: str) -> Tuple[str, List[float]]:
        """A shape's points: its deformer chain, plus -- for a world-space
        attribute -- where the shape is placed."""
        parts = [self.source(s) for s in self._sources(shape)]
        if attr.startswith("world"):
            parent = cmds.listRelatives(shape, parent=True, fullPath=True) or []
            if parent:
                parts.append(self.lineage(parent[0]))
        return self.combine(parts) if parts else self.STATIC

    @staticmethod
    def _wired_with(plug: str) -> List[str]:
        """*plug*, and each plug whose wire feeds it too: the numbers it is made of,
        and the compound it is a number of. Maya lists a wire only at its own plug,
        but at a list's those of every number in it."""
        node, _, attr = plug.partition(".")
        if "." in attr or "[" in attr:
            return [plug]
        try:
            if cmds.attributeQuery(attr, node=node, multi=True):
                return [plug]
            parts = cmds.attributeQuery(attr, node=node, listChildren=True) or []
            whole = cmds.attributeQuery(attr, node=node, listParent=True) or []
        except RuntimeError:  # an alias (a blend shape's weight) cannot be asked
            return [plug]
        return [plug] + [f"{node}.{name}" for name in parts + whole]

    def plug(self, plug: str) -> Tuple[str, List[float]]:
        """State of one attribute: what feeds it, or static when nothing does."""
        if plug not in self._plug_cache:
            sources = [s for p in self._wired_with(plug) for s in self._sources(p)]
            self._plug_cache[plug] = (
                self.combine(self.source(s) for s in sources)
                if sources
                else self.STATIC
            )
        return self._plug_cache[plug]

    def wired(self, node: str) -> Tuple[str, List[float]]:
        """Every wire into a node's matrix-shaping attributes, combined.

        The connections only -- :meth:`local` adds what solves the node
        without one. Kept separate so :meth:`ik` can ask about a chain joint
        without asking about the handle it is in the middle of resolving.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        if node not in self._wired_cache:
            parts = []
            for dest, src in NodeUtils.incoming_connections([node]):
                attr = dest.split(".")[-1].split("[")[0]
                if attr in self._LOCAL_MATRIX_ATTRS:
                    parts.append(self.source(src))
            self._wired_cache[node] = self.combine(parts) if parts else self.STATIC
        return self._wired_cache[node]

    def local(self, node: str) -> Tuple[str, List[float]]:
        """A DAG node's own local matrix: its wiring, plus any IK handle
        whose solver writes its rotation with no connection to show for it."""
        if node not in self._local_cache:
            parts = [self.wired(node)]
            parts.extend(self.driver("ik", h) for h in self.ik_handles_of(node))
            self._local_cache[node] = self.combine(parts)
        return self._local_cache[node]

    def lineage(self, node: str) -> Tuple[str, List[float]]:
        """A node and every ancestor: what its WORLD matrix depends on."""
        if not cmds.objExists(node):
            return self.UNKNOWN
        return self.combine(self.local(n) for n in [node] + self.ancestors_of(node))

    def constraint(self, node: str) -> Tuple[str, List[float]]:
        """Everything a constraint solves from: its targets in world space
        and every other wire into it -- an aim constraint's up object, a
        keyed target weight, the constrained node's parent space.

        Its own weight aliases feed its own target compound; those are
        skipped rather than resolved as a cycle.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        targets = NodeUtils.get_constraint_targets(node)
        if not targets:
            return self.UNKNOWN  # nothing to follow: nothing can be proven
        parts = [self.lineage(t) for t in targets]
        own = self.long_name(node)
        for src in self._sources(node):
            if self.long_name(self._split(src)[0]) != own:
                parts.append(self.source(src))
        return self.combine(parts)

    def ik(self, handle: str) -> Tuple[str, List[float]]:
        """An IK handle's solution: the handle's own placement and wiring
        (goal, twist, pole vector, up matrix), the curve a spline solver
        follows, the chain's root, and every chain joint's own locals -- a
        keyed bone length re-solves the chain.

        The chain is read through :meth:`wired`, never :meth:`local`: those
        joints name this handle, and asking them about it again would only
        find the answer being computed here.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        parts = [self.lineage(handle)]
        for dest, src in NodeUtils.incoming_connections([handle]):
            attr = dest.split(".")[-1].split("[")[0]
            if attr not in self._IK_STRUCTURAL_ATTRS:
                parts.append(self.source(src))
        # A spline solver's chain follows the SHAPE of its curve, which is
        # usually skinned to driver joints animated somewhere else entirely.
        parts.extend(self.source(s) for s in self._sources(f"{handle}.inCurve"))
        start = cmds.listConnections(
            f"{handle}.startJoint", source=True, destination=False
        )
        effector = cmds.listConnections(
            f"{handle}.endEffector", source=True, destination=False
        )
        end = (
            cmds.listConnections(
                f"{effector[0]}.translateX", source=True, destination=False
            )
            if effector
            else None
        )
        if not start or not end:
            return self.UNKNOWN
        parts.append(self.wired(start[0]))
        above = self.ancestors_of(start[0])
        if above:
            parts.append(self.lineage(above[-1]))  # the parent covers the rest
        start_long = self.long_name(start[0])
        current = self.long_name(end[0])
        while current and current != start_long:
            parts.append(self.wired(current))
            parent = cmds.listRelatives(
                current, parent=True, type="joint", fullPath=True
            )
            current = parent[0] if parent else None
        return self.combine(parts)

    #: The reader of each driver kind ``analyze()`` names (its
    #: ``source_nodes`` key), by method: a new kind lands as a reader and its
    #: row. A kind named after the node type itself -- a matrix or utility
    #: network, a measurement node -- is read by what feeds it
    #: (:meth:`node_output`).
    _DRIVER_READERS: Dict[str, str] = {
        "constraint": "constraint",
        "driven_key": "driven_key",
        "expression": "expression",
        "ik": "ik",
        "motion_path": "motion_path",
        "inherited_visibility": "inherited_visibility",
        "inherited_visibility_plugs": "inherited_visibility_plugs",
    }

    def driver(self, source_type: str, node: str) -> Tuple[str, List[float]]:
        """State of one driver, read as its kind's row of
        :attr:`_DRIVER_READERS` says."""
        key = (source_type, node)
        if key in self._driver_cache:
            return self._driver_cache[key]
        self._driver_cache[key] = self.UNKNOWN  # breaks a walk back to itself
        if cmds.objExists(node):
            reader = self._DRIVER_READERS.get(source_type, "node_output")
            found = getattr(self, reader)(node)
        else:
            found = self.UNKNOWN
        self._driver_cache[key] = found
        return found

    def driven_key(self, node: str) -> Tuple[str, List[float]]:
        """A driven key's curve: whatever feeds its input."""
        inputs = (
            cmds.listConnections(
                f"{node}.input", source=True, destination=False, plugs=True
            )
            or []
        )
        return self.combine(self.source(p) for p in inputs) if inputs else self.UNKNOWN

    def expression(self, node: str) -> Tuple[str, List[float]]:
        """An expression: unknown when its text reads time or a random source
        (:attr:`_DYNAMIC_EXPRESSION`), else whatever is wired into it."""
        from mayatk.node_utils._node_utils import NodeUtils

        text = cmds.expression(node, query=True, string=True) or ""
        if self._DYNAMIC_EXPRESSION.search(text):
            return self.UNKNOWN
        return self.combine(
            self.source(src)
            for dest, src in NodeUtils.incoming_connections([node])
            if dest.split(".")[-1].split("[")[0] != "time"
        )

    def motion_path(self, node: str) -> Tuple[str, List[float]]:
        """A pure function of its inputs: the uValue, the curve's world space
        (its transform and deformers walked too) and an up object's matrix or
        a twist -- each moves what rides the path."""
        sources = self._sources(node)
        return self.combine(self.source(s) for s in sources) if sources else self.STATIC

    def inherited_visibility(self, node: str) -> Tuple[str, List[float]]:
        """An ancestor's visibility driver: the extent of its keys."""
        return self._key_extent(node, "inherited_visibility")

    def inherited_visibility_plugs(self, plug: str) -> Tuple[str, List[float]]:
        """An ancestor's ``.visibility`` plug: the extent of its keys."""
        return self._key_extent(plug, "inherited_visibility_plugs")

    def _key_extent(self, node: str, driver_type: str) -> Tuple[str, List[float]]:
        from mayatk.anim_utils._anim_utils import AnimUtils

        times = AnimUtils.get_driver_animation_range(node, driver_type=driver_type)
        return ("known", [min(times), max(times)]) if times else self.UNKNOWN

    def object_state(self, obj: str, data: "BakeAnalysis") -> Tuple[str, List[float]]:
        """Everything one analyzed object's baked channels depend on."""
        parts = [
            self.driver(source_type, node)
            for source_type, nodes in data.source_nodes.items()
            for node in nodes
        ]
        parts.append(self.combine(self.local(a) for a in self.ancestors_of(obj)))
        found = self.combine(parts)
        if found[0] == "unknown" and not self.scene_reads_time():
            # Whatever the walk could not rule on, nothing behind it varies.
            return self.STATIC
        return found

    def scene_reads_time(self) -> bool:
        """Whether anything in the scene can change with the frame
        (``AnimUtils.scene_has_animation``), asked once.

        The floor under every "unknown": a node type nobody vetted, a cycle or
        a solver is a function of its inputs, and where no curve and no node
        reads time there is no input that varies. Measured on a real tube rig
        with no animation: 305 such objects baked over 11,251 frames, 2,745
        constant curves, 160 MB of a 166 MB FBX.
        """
        if self._scene_reads_time is None:
            from mayatk.anim_utils._anim_utils import AnimUtils

            self._scene_reads_time = bool(AnimUtils.scene_has_animation())
        return self._scene_reads_time


class SmartBake(_SmartBakeInternal):
    """Intelligent baking with automatic detection of what needs to be baked.

    Analyzes objects to find:
    - Constraint-driven channels (parentConstraint, pointConstraint, etc.)
    - Set Driven Key channels (animCurveU* with input connections)
    - Expression-driven channels
    - IK-driven joint rotations

    Only bakes the specific channels that are driven, leaving already-keyed
    channels untouched. Auto-detects optimal time range from driver animation.

    Example:
        >>> baker = SmartBake()
        >>> result = baker.execute()
        >>> print(result.baked)  # Objects that were baked
        >>> print(result.time_range)  # Time range used
    """

    # Attributes considered for baking (override in subclass to extend).
    # Extends the shared per-axis constant with compound names so that
    # compound plugs like ".translate" are also recognized.
    TRANSFORM_ATTRS: Set[str] = set(STANDARD_TRANSFORM_ATTRS) | {
        "translate",
        "rotate",
        "scale",
    }

    #: Matrix inputs that displace a transform WITHOUT touching its scalar
    #: t/r/s plugs. A rig that places joints through ``offsetParentMatrix``
    #: (a multMatrix network -- standard since Maya 2020) leaves every t/r/s
    #: plug unconnected, so a TRANSFORM_ATTRS-only scan sees nothing and the
    #: object reports ``requires_bake=False`` while moving tens of units.
    MATRIX_ATTRS: Set[str] = {"offsetParentMatrix"}

    #: Scalar channels a matrix drive resolves onto once baked.
    MATRIX_BAKE_CHANNELS: List[str] = [
        "tx",
        "ty",
        "tz",
        "rx",
        "ry",
        "rz",
        "sx",
        "sy",
        "sz",
    ]

    #: Shear past which a folded local is world-fitted under a shear-free
    #: ancestor instead of baked in place (``_flatten_sheared``). Tight on
    #: purpose, on the shear factors a TRS bake would discard: the flatten is
    #: exact, while every dropped shear compounds down a chain.
    SHEAR_TOLERANCE: float = 1e-4

    #: Neutralizes a baked-away ``offsetParentMatrix``.
    IDENTITY_MATRIX: List[float] = [
        1.0,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
    ]

    # Intermediate node types to trace through when finding drivers
    # These are utility nodes that pass values through without being true "drivers"
    PASSTHROUGH_TYPES: Set[str] = set(Attributes.PASSTHROUGH_TYPES)

    def __init__(
        self,
        objects: Optional[List[str]] = None,
        sample_by: int = 1,
        preserve_outside_keys: bool = True,
        delete_inputs: bool = False,
        optimize_keys: Union[bool, str, None] = False,
        bake_blend_shapes: bool = True,
        bake_inherited_visibility: bool = False,
        use_override_layer: bool = True,
        mute_drivers: bool = False,
        backup_file: Union[bool, str, None] = None,
        restorable: bool = True,
    ):
        """Initialize SmartBake with configuration.

        Parameters:
            objects: Objects to analyze/bake. If None, uses all DAG transforms.
            sample_by: Keyframe sample interval (1 = every frame).
            preserve_outside_keys: Keep existing keys outside bake range.
            delete_inputs: Delete constraint/expression nodes after baking.
                Destructive — the restore manifest cannot rebuild deleted
                drivers, so the session is marked non-restorable and a scene
                backup is saved by default (see backup_file).
                Ignored when use_override_layer=True (use mute_drivers instead).
                A driver that also drives something this bake did not key,
                and a scene object the trace reports as a driver (a keyed
                locator feeding a utility node), stay: see
                ``BakeResult.kept_drivers``.
            optimize_keys: Optimization level for the baked output, run
                through ``AnimUtils.optimize_keys()``. A key of
                ``AnimUtils.OPTIMIZE_LEVELS`` (``"static"``, ``"flat"``,
                ``"simplify"``, ``"extremes"``); ``True`` selects the default
                level and anything falsy is OFF. An unknown level raises
                here, before the scene is touched, rather than mid-bake.
                ``"extremes"`` is the one worth knowing about: this bake writes
                a key per frame, which is exactly the input the other levels
                have nothing to delete from.
            bake_blend_shapes: Analyze and bake driven blend shape weights.
                Required for Unity if blend shapes are driven by SDKs/expressions.
            bake_inherited_visibility: Walk ancestor transforms to detect
                inherited ``.visibility`` animation and bake it onto child
                mesh transforms.  API-only — deliberately NOT exposed in the
                Smart Bake panel; see the CAUTION below before enabling it.

                NOT needed for FBX/Unity.  Measured live (Unity 6000.3.10f1):
                Maya's FBX exporter already RESOLVES ancestor visibility onto
                renderable descendants, and Unity binds the result to
                ``m_Enabled@Renderer`` on the child.  A production asset with
                27 keyed ``_LOC`` parents exported 78 visibility curves, every
                one of them on a ``_GEO`` child and none on a ``_LOC``.  A
                statically hidden ancestor resolves at import too.  The only
                gap is a child carrying its OWN ``.visibility`` keys under a
                keyed ancestor: there the exporter writes the child's curve
                alone and drops the ancestor's contribution.

                CAUTION — that gap is also the shape a RenderOpacity fade has.
                ``RenderOpacity.key_fade`` encodes a fade as the GAP between
                two opposite-value ``.visibility`` keys; a key written inside
                it splits one ramp into several.  Measured: an authored 10f
                fade-in + 60f fade-out under an ancestor keyed mid-fade
                reconstructed in Unity as FOUR ramps instead of two — the
                object flickered.  The bake now refuses any object carrying an
                ``opacity`` attribute, no longer keys the bake-range
                boundaries, and refuses a child with its own ``.visibility``
                curve when ``restorable=False`` (nothing could reverse the
                merge).  Ancestor key times can still land inside an
                UNMARKED fade gap, so keep ``opacity`` on faded objects.

                Its one real consumer is the Maya->Blender bridge, which needs
                it for an unrelated reason: Blender's FBX importer drops
                visibility animation entirely, so the values travel in the
                conversion manifest instead.
            use_override_layer: Bake to a new override animation layer instead
                of the base layer (default: True — nondestructive). Original
                constraints/expressions remain connected on base but are
                overridden by the baked layer. Toggle layer mute to compare
                baked vs. live results. FBX export will flatten layers when
                FBXExportBakeComplexAnimation=True. Base-layer mode
                (use_override_layer=False) converts SDK curves in place and
                disconnects drivers — recoverable only via the restore
                manifest (restorable=True) or a backup. An expression it
                takes every output of is kept, muted, where Maya's
                ``bakeResults`` would delete it.
            mute_drivers: Mute (disable) driver nodes after baking instead of
                deleting them. Useful with use_override_layer for better playback
                performance while keeping drivers recoverable. Sets nodeState=2;
                prior states are recorded in the restore manifest. The drivers
                ``delete_inputs`` keeps run on too.
            backup_file: Save scene backup before any destructive operations.
                - None (default): auto — backup only when delete_inputs=True
                  in base-layer mode (the one non-restorable path).
                - False: never back up.
                - True: Save as 'scenename_prebake.ma' in the scene's
                  incremental-save folder (``<scene dir>/incrementalSave/
                  <scene file>/``, ``ptk.Workspace.backup_dir``).
                - str: Custom file path for backup.
            restorable: Record a restore-manifest session for this bake
                (default: True). The manifest persists on the data_internal
                node; ``SmartBake.restore()`` reverses the bake — deletes the
                override layer, unmutes drivers, re-enables IK handles,
                restores visibility, and rebuilds base-layer driver networks
                from stashed curves. Costs a few small nodes/attrs per bake.
        """
        self.objects = objects
        self.sample_by = sample_by
        self.preserve_outside_keys = preserve_outside_keys
        self.delete_inputs = delete_inputs
        self.optimize_keys = optimize_keys
        # Resolve NOW, not at the call site: an unknown level is a config
        # error and must fail before the first scene mutation, not after N
        # objects have been baked.  Falsy resolves to None, which is what
        # the optimization pass tests to decide whether to run at all.
        from mayatk.anim_utils._anim_utils import AnimUtils

        self._optimize_kwargs = AnimUtils.resolve_optimize_level(optimize_keys)
        self.bake_blend_shapes = bake_blend_shapes
        self.bake_inherited_visibility = bake_inherited_visibility
        self.use_override_layer = use_override_layer
        self.mute_drivers = mute_drivers
        if backup_file is None:
            backup_file = bool(delete_inputs and not use_override_layer)
        self.backup_file = backup_file
        self.restorable = restorable

    # -------------------------------------------------------------------------
    # Connection Tracing
    # -------------------------------------------------------------------------

    def _trace_upstream_driver(
        self, plug: str, visited: Optional[Set[str]] = None
    ) -> Tuple[Optional[str], Optional[str]]:
        """Trace upstream through passthrough nodes to find the true driver.

        Delegates to Attributes.trace_upstream() for the actual
        tracing logic.

        Returns:
            Tuple of (driver_node, driver_type) or (None, None) if not found.
        """
        return Attributes.trace_upstream(
            plug, passthrough_types=self.PASSTHROUGH_TYPES, visited=visited
        )

    # -------------------------------------------------------------------------
    # Analysis
    # -------------------------------------------------------------------------

    def _get_objects(self) -> List[str]:
        """Get objects to analyze, defaulting to all transforms and joints.

        ``ls(type="transform")`` already includes joints (joint derives from
        transform); the explicit joint query is kept as a safety net for any
        Maya version where it doesn't, with duplicates removed.
        """
        if self.objects:
            return list(self.objects)
        transforms = cmds.ls(type="transform", long=True) or []
        joints = cmds.ls(type="joint", long=True) or []
        return ptk.remove_duplicates(transforms + joints)

    def analyze(self) -> Dict[str, BakeAnalysis]:
        """Analyze objects to determine what needs baking.

        Returns:
            Dict mapping object names to their BakeAnalysis results.
        """
        results: Dict[str, BakeAnalysis] = {}
        objects = self._get_objects()

        if not objects:
            return results

        for obj, analysis in self._analyze_objects(objects).items():
            if analysis.requires_bake or analysis.already_keyed:
                results[obj] = analysis

        # Detect inherited visibility from ancestor transforms.
        # NOTE: the FBX exporter already resolves ancestor visibility onto
        # renderable descendants on its own (measured — see the CAUTION on
        # bake_inherited_visibility in __init__), so this pass is NOT needed
        # for a Maya->Unity export. It exists for the Maya->Blender bridge,
        # and to cover the one case the exporter drops: a child carrying its
        # OWN .visibility keys under a keyed ancestor.
        if self.bake_inherited_visibility:
            inherited = self._analyze_inherited_visibility(objects, results)
            for obj, analysis in inherited.items():
                if obj in results:
                    # Merge into existing analysis
                    existing = results[obj]
                    for k, v in analysis.driven_channels.items():
                        if k not in existing.driven_channels:
                            existing.driven_channels[k] = v
                    for k, v in analysis.source_nodes.items():
                        if k not in existing.source_nodes:
                            existing.source_nodes[k] = v
                else:
                    results[obj] = analysis

        # Analyze blend shapes separately (they're on deformers, not transforms)
        if self.bake_blend_shapes:
            blendshape_results = self._analyze_blend_shapes(objects)
            for bs, analysis in blendshape_results.items():
                if analysis.requires_bake:
                    results[bs] = analysis

        return results

    def _analyze_blend_shapes(self, objects: List[str]) -> Dict[str, BakeAnalysis]:
        """Analyze blend shape deformers for driven weights.

        Unity can import blend shapes (morph targets) but needs the weights
        baked if driven by expressions or SDKs.

        Returns:
            Dict mapping blendShape node names to their BakeAnalysis.
        """
        results: Dict[str, BakeAnalysis] = {}

        # Find blend shapes connected to our objects: two batched queries,
        # not a listRelatives + listConnections per object.
        blend_shapes = self._blend_shapes_of(objects)

        for bs in blend_shapes:
            analysis = BakeAnalysis(object=bs)

            # Get weight aliases (target names)
            aliases = cmds.aliasAttr(bs, query=True) or []
            weight_attrs = [aliases[i] for i in range(0, len(aliases), 2)]

            for weight_attr in weight_attrs:
                plug = f"{bs}.{weight_attr}"
                driver_node, driver_type = self._trace_upstream_driver(plug)

                if driver_type and driver_type != "keyframe":
                    if driver_type not in analysis.driven_channels:
                        analysis.driven_channels[driver_type] = []
                    analysis.driven_channels[driver_type].append(weight_attr)

                    if driver_type not in analysis.source_nodes:
                        analysis.source_nodes[driver_type] = []
                    if driver_node not in analysis.source_nodes[driver_type]:
                        analysis.source_nodes[driver_type].append(driver_node)
                elif driver_type == "keyframe":
                    analysis.already_keyed.append(weight_attr)

            if analysis.requires_bake:
                results[bs] = analysis

        return results

    def _analyze_inherited_visibility(
        self,
        objects: List[str],
        existing_results: Dict[str, BakeAnalysis],
    ) -> Dict[str, BakeAnalysis]:
        """Detect visibility animation on ancestor transforms.

        For each export object, walk up the DAG hierarchy. If any
        ancestor's ``.visibility`` plug has incoming animation (animCurve,
        expression, constraint, driven key, etc.) the effective visibility
        of the export object depends on something outside itself.

        Maya evaluates inherited visibility at runtime. The FBX exporter
        resolves it onto renderable descendants by itself EXCEPT when the
        child carries its own ``.visibility`` keys — then the child's curve
        is written alone and the ancestor's contribution is lost. Flagging
        such objects here lets ``bake()`` sample the effective (ancestor x
        self) visibility and key it directly on the mesh transform.

        The analysis stores **all** ancestor ``.visibility`` plugs on
        ``source_nodes["inherited_visibility_plugs"]`` — including
        statically-set parents — so the bake phase can reuse them
        without re-walking the hierarchy.

        Flagging is not a promise to bake: ``_bake_inherited_visibility``
        refuses objects carrying an ``opacity`` attribute, and (in a
        non-restorable session) objects with their own ``.visibility``
        curve.  Those land in ``BakeResult.skipped``.

        Parameters:
            objects: The list of export objects (typically mesh transforms).
            existing_results: Already-analyzed results from ``_analyze_object``.

        Returns:
            Dict of *new* ``BakeAnalysis`` entries for objects that need
            inherited-visibility baking. Does not include objects whose
            own ``.visibility`` is already keyed or driven (handled by
            the normal analysis path).
        """
        results: Dict[str, BakeAnalysis] = {}
        driver_cache: Dict[str, List[str]] = {}

        def ancestor_drivers(parent: str) -> List[str]:
            """Nodes feeding *parent*.visibility: animCurves first, else any
            driver (an expression, say). Ancestors are shared across a subtree,
            so each is asked once per analysis."""
            if parent not in driver_cache:
                plug = f"{parent}.visibility"
                found = (
                    cmds.listConnections(
                        plug, source=True, destination=False, type="animCurve"
                    )
                    or []
                )
                if not found:
                    found = (
                        cmds.listConnections(plug, source=True, destination=False) or []
                    )
                driver_cache[parent] = found
            return driver_cache[parent]

        for obj in objects:
            # Skip only if visibility is already driven by a non-keyframe
            # source (constraint, expression, etc.) — those are handled
            # by the normal bake path.  Do NOT skip objects whose own
            # .visibility is merely keyed: their keys may represent only
            # the object's *own* show/hide state and not account for an
            # ancestor being hidden.  We need to multiply ancestor
            # visibility into the bake.
            if obj in existing_results:
                existing = existing_results[obj]
                vis_driven = any(
                    "v" in ch_list for ch_list in existing.driven_channels.values()
                )
                if vis_driven:
                    continue

            # Walk up the DAG hierarchy collecting ALL ancestor vis plugs
            # and any driver nodes. The ancestors are read off the long path
            # (immediate parent first), no listRelatives per level.
            ancestor_curves: List[str] = []
            ancestor_plugs: List[str] = []
            parts = (cmds.ls(obj, long=True) or [obj])[0].split("|")[1:]
            for depth in range(len(parts) - 1, 0, -1):
                parent = "|" + "|".join(parts[:depth])
                # Always track the plug — even statically-set parents
                # affect inherited visibility.
                ancestor_plugs.append(f"{parent}.visibility")
                ancestor_curves.extend(ancestor_drivers(parent))

            if ancestor_curves:
                analysis = BakeAnalysis(object=obj)
                analysis.driven_channels["inherited_visibility"] = ["v"]
                analysis.source_nodes["inherited_visibility"] = ancestor_curves
                # Store all ancestor plugs for the bake phase to reuse.
                analysis.source_nodes["inherited_visibility_plugs"] = ancestor_plugs
                results[obj] = analysis

        return results

    #: Driver types the taxonomy names. Anything else is a raw ``nodeType``
    #: string returned by ``trace_upstream`` as a last-resort fallback.
    SEMANTIC_DRIVER_TYPES: Set[str] = {
        "constraint",
        "expression",
        "driven_key",
        "keyframe",
        "ik",
        "motion_path",
    }

    def _plug_has_upstream_animation(self, plug: str, depth: int = 6) -> bool:
        """Return True if any animCurve feeds *plug*, however indirectly.

        Plug-precise by necessity: a node-level walk conflates every attribute
        on a shared node, so a rig's ``settings_CTRL`` -- keyless display
        switches sitting beside a keyed transform -- would report
        ``controlsVis`` as animated because some *other* attribute has a curve.
        """
        return bool(
            Attributes.upstream_anim_curves(plug, plug_precise=True, depth=depth)
        )

    def _analyze_object(self, obj: str, check_ik: bool = True) -> BakeAnalysis:
        """Analyze a single object for bake requirements.

        The one-object form of :meth:`_analyze_objects`; ``analyze()`` runs
        the batched form over the whole set.
        """
        return self._analyze_objects([obj], check_ik=check_ik).get(
            obj, BakeAnalysis(object=obj)
        )

    def _analyze_objects(
        self, objects: List[str], check_ik: Optional[bool] = None
    ) -> Dict[str, BakeAnalysis]:
        """One :class:`BakeAnalysis` per object, from a handful of batched queries.

        The per-object form asked Maya ~9 questions per object -- its incoming
        wires, then per plug a trace, four type tests and a mute check, plus a
        full IK-chain scan for every object -- 33k calls and 2.4 s on a
        4189-transform scene, on every export and every panel Bake. Here the
        wires come from ONE ``listConnections`` over the set, node types from
        one ``ls -showType``, set-driven-key inputs from one more
        ``listConnections``, and IK membership from one walk per handle
        (:meth:`RigUtils.ik_handles_by_joint`); only passthrough networks are
        still traced one at a time, and each driver node is classified once
        however many plugs it feeds.

        Parameters:
            objects: Transforms/joints to analyze, in the caller's spelling
                (the keys of the result).
            check_ik: Scan IK-chain membership. None (default) scans only
                when the scene has an ikHandle.

        Returns:
            ``{object: BakeAnalysis}`` for every object given, driven or not.
        """
        from mayatk.node_utils._node_utils import NodeUtils
        from mayatk.rig_utils._rig_utils import RigUtils

        results: Dict[str, BakeAnalysis] = {
            obj: BakeAnalysis(object=obj) for obj in objects
        }
        if not objects:
            return results
        long_of = self._long_names(objects)
        obj_of_long = {long: obj for obj, long in long_of.items()}

        # An ikEffector is IK plumbing, never an animation target. Maya wires
        # ``effector.translate`` straight from the chain's last joint, which
        # the trace below would otherwise report as a joint-driven channel and
        # queue for bake -- keying an effector accomplishes nothing and writes
        # onto a node no exporter reads.
        effectors = set(cmds.ls(objects, type="ikEffector", long=True) or [])
        targets = [obj for obj in objects if long_of[obj] not in effectors]
        if not targets:
            return results

        # IK chain membership (joints in IK chains need rotation baking).
        if check_ik is None:
            check_ik = bool(cmds.ls(type="ikHandle"))
        if check_ik:
            joints = set(cmds.ls(targets, type="joint", long=True) or [])
            if joints:
                by_joint = RigUtils.ik_handles_by_joint()
                for obj in targets:
                    handles = (
                        by_joint.get(long_of[obj]) if long_of[obj] in joints else None
                    )
                    if handles:
                        results[obj].driven_channels["ik"] = ["rx", "ry", "rz"]
                        results[obj].source_nodes["ik"] = list(handles)

        # Every incoming wire of the whole set, then per object.
        pairs = NodeUtils.incoming_connections(targets)
        if not pairs:
            return results
        dest_long = self._long_names(
            list(dict.fromkeys(dest.split(".")[0] for dest, _ in pairs))
        )
        by_object: Dict[str, List[Tuple[str, str]]] = {}
        for dest_plug, src_plug in pairs:
            obj = obj_of_long.get(dest_long.get(dest_plug.split(".")[0]))
            if obj is not None:
                by_object.setdefault(obj, []).append((dest_plug, src_plug))

        # Classify each driver node once, from batched facts.
        src_nodes = list(dict.fromkeys(src.split(".")[0] for _, src in pairs))
        node_types = self._node_types(src_nodes)
        driven_curves = self._curves_with_input(
            [n for n, t in node_types.items() if t.startswith("animCurve")]
        )
        constraints = set(cmds.ls(src_nodes, type="constraint") or [])
        classified: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        muted: Dict[str, bool] = {}
        short_names: Dict[str, str] = {}

        def classify(node: str) -> Tuple[Optional[str], Optional[str]]:
            # The one taxonomy (Attributes.classify_driver), handed the two
            # facts the batches above already answered.
            if node not in classified:
                node_type = node_types.get(node)
                classified[node] = Attributes.classify_driver(
                    node,
                    node_type=node_type,
                    passthrough_types=self.PASSTHROUGH_TYPES,
                    is_constraint=node in constraints,
                    is_driven=(node in driven_curves)
                    if node_type and node_type.startswith("animCurve")
                    else None,
                )
            return classified[node]

        for obj, obj_pairs in by_object.items():
            analysis = results[obj]
            for dest_plug, src_plug in obj_pairs:
                attr_long = dest_plug.split(".")[-1]
                # Handle compound attrs like .translate -> .translateX, ...
                base_attr = attr_long.split("[")[0]  # Handle indexed attrs

                # A matrix input displaces the object without ever touching a
                # scalar t/r/s plug, so it needs its own detection pass and its
                # own bake (see _bake_matrix_drivers).
                if base_attr in self.MATRIX_ATTRS:
                    driver_node = src_plug.split(".")[0]
                    channels = analysis.driven_channels.setdefault("matrix", [])
                    for channel in self.MATRIX_BAKE_CHANNELS:
                        if channel not in channels:
                            channels.append(channel)
                    sources = analysis.source_nodes.setdefault("matrix", [])
                    if driver_node not in sources:
                        sources.append(driver_node)
                    continue

                if base_attr not in self.TRANSFORM_ATTRS:
                    continue

                driver_node, driver_type = classify(src_plug.split(".")[0])
                if not driver_node or not driver_type:
                    continue

                # Skip muted nodes
                if driver_type in ("constraint", "expression"):
                    if driver_node not in muted:
                        muted[driver_node] = bool(NodeUtils.is_muted(driver_node))
                    if muted[driver_node]:
                        continue

                if attr_long not in short_names:
                    short_names[attr_long] = Attributes.attr_short_name(attr_long)
                attr_short = short_names[attr_long]

                # A .visibility wired straight off another node's attribute -- a
                # rig's ``settings_CTRL.controlsVis`` display switch -- is a plain
                # scalar copy with no parent contribution. When nothing upstream
                # carries a key it is a CONSTANT, and baking it writes a flat value
                # across the whole range onto controls that never export.
                #
                # Deliberately narrow: it does NOT generalize to constraints. A
                # constraint whose targets own no curves can still move, because
                # the targets are driven by animated PARENTS -- measured on a
                # production scene, 217 constraint drivers reported no animation
                # while the rig they drive traveled tens of units. "Driver owns no
                # animCurve" is not a proxy for "produces no motion" anywhere but
                # this direct-connect case.
                if (
                    attr_short == "v"
                    and driver_type not in self.SEMANTIC_DRIVER_TYPES
                    and not self._plug_has_upstream_animation(dest_plug)
                ):
                    continue

                if driver_type == "keyframe":
                    # Already has time-based keyframes
                    if attr_short not in analysis.already_keyed:
                        analysis.already_keyed.append(attr_short)
                else:
                    # Needs baking - constraint, driven key, expression, or IK
                    if driver_type not in analysis.driven_channels:
                        analysis.driven_channels[driver_type] = []
                    if attr_short not in analysis.driven_channels[driver_type]:
                        analysis.driven_channels[driver_type].append(attr_short)

                    if driver_type not in analysis.source_nodes:
                        analysis.source_nodes[driver_type] = []
                    if driver_node not in analysis.source_nodes[driver_type]:
                        analysis.source_nodes[driver_type].append(driver_node)

        return results

    # -------------------------------------------------------------------------
    # Time Range Detection
    # -------------------------------------------------------------------------

    def get_time_range(
        self, analysis: Optional[Dict[str, BakeAnalysis]] = None
    ) -> Tuple[int, int]:
        """Determine optimal bake time range from driver animation.

        Traces constraint targets and driven key drivers to find their
        animation range. Falls back to playback range if no animation found.

        Parameters:
            analysis: Pre-computed analysis dict. If None, runs analyze().

        Returns:
            Tuple of (start_frame, end_frame) as integers.
        """
        if analysis is None:
            analysis = self.analyze()

        all_times: List[float] = []

        for obj, data in analysis.items():
            for source_type, nodes in data.source_nodes.items():
                for node in nodes:
                    times = self._get_driver_time_range(node, source_type)
                    all_times.extend(times)

        if all_times:
            # floor/ceil — int() truncates toward zero and would drop
            # fractional driver keys at the range boundaries.
            return math.floor(min(all_times)), math.ceil(max(all_times))

        # Fallback to playback range
        start = cmds.playbackOptions(query=True, minTime=True)
        end = cmds.playbackOptions(query=True, maxTime=True)
        return math.floor(start), math.ceil(end)

    def _get_driver_time_range(self, node: str, source_type: str) -> List[float]:
        """Get keyframe times from a driver node's animation curves.

        Delegates to AnimUtils.get_driver_animation_range() for the actual logic.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        return AnimUtils.get_driver_animation_range(node, driver_type=source_type)

    def get_object_time_ranges(
        self,
        analysis: Dict[str, BakeAnalysis],
        fallback: Tuple[int, int],
    ) -> Dict[str, Tuple[int, int]]:
        """The frames each driven object in *analysis* actually needs sampled.

        ``bakeResults`` cost tracks FRAMES (measured: halving the range halves
        it, halving the channels saves 17%, regrouping saves nothing), and one
        global range bakes every object over the union of every driver's keys.
        :class:`_TimeDependency` walks upstream from each object's drivers --
        through constraints to their targets, through matrix, math and
        measurement networks, through a deformed curve to the joints that
        shape it -- and this turns the answer into frames:

        - **known** -- every wire reaches time-driven animCurves with
          constant infinity: the union of their key extents, plus the
          object's animated ancestors (a constraint keeps a child pinned in
          world space, so a moving parent changes the child's locals).
        - **static** -- nothing time-dependent anywhere: a constraint to an
          unkeyed target under unkeyed parents, a driven key off an unkeyed
          attribute. Sampled at ONE frame; the layer holds it everywhere.
        - **unknown** -- anything the walk cannot prove: an expression that
          reads ``time``, a node type outside
          :attr:`_TimeDependency.DERIVED_TYPES`, a cycling or linear
          infinity, a constraint with no targets. These get *fallback*, the
          global range -- exactly what every object got before this existed,
          so a wrong guess can only cost frames, never motion.

        Parameters:
            analysis: The analysis to resolve, as ``analyze()`` returns it.
            fallback: The global range (``get_time_range``); unknown objects
                bake over it and a static object is keyed at its start.

        Returns:
            ``{object: (start, end)}`` for every object that requires a bake.
        """
        resolver = _TimeDependency()
        ranges: Dict[str, Tuple[int, int]] = {}
        for obj, data in analysis.items():
            if not data.requires_bake:
                continue
            state, times = resolver.object_state(obj, data)
            if state == "unknown":
                ranges[obj] = fallback
            elif state == "static":
                ranges[obj] = (fallback[0], fallback[0])
            else:
                ranges[obj] = (math.floor(min(times)), math.ceil(max(times)))
        return ranges

    # -------------------------------------------------------------------------
    # Baking
    # -------------------------------------------------------------------------

    def _save_backup(self) -> Optional[str]:
        """Save a backup of the current scene before baking.

        Delegates to EnvUtils.save_scene_backup() for the actual operation.

        Returns:
            Path to the saved backup file, or None if backup was skipped/failed.
        """
        if not self.backup_file:
            return None

        from mayatk.env_utils._env_utils import EnvUtils

        # Determine suffix based on backup type
        if isinstance(self.backup_file, str):
            return EnvUtils.save_scene_backup(backup_path=self.backup_file)
        else:
            return EnvUtils.save_scene_backup(
                backup_path=True,
                suffix="_prebake",
            )

    def _bake_inherited_visibility(
        self,
        objects: Dict[str, "BakeAnalysis"],
        start: int,
        end: int,
        result: "BakeResult",
        session: Optional[dict] = None,
    ) -> Set[str]:
        """Sample effective ancestor visibility and key it on each object.

        Keys are written directly on the **base layer** (no animation
        layer) because FBX ``BakeComplexAnimation`` does not evaluate
        visibility through animation-layer blend nodes — it only reads
        direct animCurve connections.  The caller is responsible for
        deleting the curves listed in ``result.visibility_curves`` after
        export to restore the scene — that dict therefore lists only
        curves this bake CREATED (see below).

        The effective visibility is the product of **all** ancestor
        ``.visibility`` values (including statically-set parents) **and**
        the child's own ``.visibility`` at each frame.  This ensures
        that:

        - A child under a statically-hidden parent is never made visible.
        - A child with its own independent show/hide keys retains them
          (merged with ancestor state) rather than being overwritten.

        Ancestor plugs are reused from the analysis phase stored on
        ``data.source_nodes["inherited_visibility_plugs"]`` to avoid
        re-walking the hierarchy.

        Uses stepped tangents since visibility is boolean.

        Two refusals protect authored data (BACKLOG 2026-08-02):

        - **``opacity`` attribute** — ``RenderOpacity`` encodes an opacity
          fade as the GAP between two opposite-value ``.visibility`` keys.
          Any key written inside that gap splits one ramp into several
          (measured in Unity: two authored ramps reconstructed as four).
          Objects carrying the attribute are warned about and skipped.
        - **Own visibility curve in a non-restorable session** — keying
          merges into the child's ORIGINAL curve.  Without a session there
          is no pristine stash to reverse it, and the curve would be listed
          for deletion, destroying the artist's keys.  Such objects are
          skipped; run with ``restorable=True`` to bake them reversibly.

        Sampling is limited to the child's own key times and the ancestor
        key times.  The bake-range boundaries are deliberately NOT keyed:
        step tangents already hold the first/last sampled value outward, so
        a boundary key only invents a transition — inside a fade gap, a
        wrong one.  An ancestor driven by something other than an animCurve
        (an expression, say) therefore contributes no sample times; such an
        object is skipped rather than keyed from two boundary samples that
        never described its motion.

        Parameters:
            objects: ``{obj: BakeAnalysis}`` for objects needing bake.
            start: First frame of the bake range.
            end: Last frame of the bake range (inclusive).
            result: Live ``BakeResult`` to update with baked/skipped info.
            session: Restorable-session manifest to record visibility
                stashes into, or ``None`` to skip stash bookkeeping (the
                caller passes None for non-restorable sessions — restore()
                refuses those, so their stash nodes could never be
                reclaimed).

        Returns:
            The objects whose baked keys were MERGED into a pre-existing
            (artist-authored) visibility curve — never listed in
            ``result.visibility_curves`` and never optimized.
        """
        merged: Set[str] = set()

        for i, (obj, data) in enumerate(objects.items()):
            self._step(i, len(objects), f"Keying inherited visibility: {obj}")
            # Reuse plugs from analysis; fall back to source_nodes curves.
            ancestor_plugs: List[str] = data.source_nodes.get(
                "inherited_visibility_plugs", []
            )
            ancestor_curves: List[str] = data.source_nodes.get(
                "inherited_visibility", []
            )

            if not ancestor_plugs:
                result.skip(obj, "inherited visibility: no ancestor plug to bake from")
                continue

            try:
                if cmds.attributeQuery("opacity", node=obj, exists=True):
                    result.skip(
                        obj,
                        "inherited visibility: its .visibility keys encode a "
                        "RenderOpacity fade that a baked key would split",
                    )
                    cmds.warning(
                        f"SmartBake: {obj} carries an 'opacity' attribute - "
                        f"its .visibility keys encode a RenderOpacity fade as "
                        f"the gap between them. Refusing to bake inherited "
                        f"visibility onto it (any inserted key splits the fade)."
                    )
                    continue

                child_vis_curves = (
                    cmds.listConnections(
                        f"{obj}.visibility",
                        source=True,
                        destination=False,
                        type="animCurve",
                    )
                    or []
                )

                if child_vis_curves and session is None:
                    result.skip(
                        obj,
                        "inherited visibility: its own .visibility keys would "
                        "merge irreversibly (the session is not restorable)",
                    )
                    cmds.warning(
                        f"SmartBake: {obj} has its own .visibility animation and "
                        f"this session is not restorable - baking would merge "
                        f"into the artist's curve irreversibly. Skipped; use "
                        f"restorable=True to bake it."
                    )
                    continue

                # Snapshot original visibility for cleanup restoration.
                original_vis = cmds.getAttr(f"{obj}.visibility")
                result.visibility_originals[obj] = float(original_vis)

                # Sample ONLY at the ancestor key times and the child's own
                # key times — never at the bake-range boundaries.
                sample_times: Set[float] = set()
                for curve in ancestor_curves:
                    if cmds.objExists(curve):
                        times = cmds.keyframe(curve, query=True, timeChange=True) or []
                        for t in times:
                            if start <= t <= end:
                                sample_times.add(t)

                # Include the child's own vis key times.
                for cvc in child_vis_curves:
                    times = cmds.keyframe(cvc, query=True, timeChange=True) or []
                    for t in times:
                        if start <= t <= end:
                            sample_times.add(t)

                if not sample_times:
                    result.visibility_originals.pop(obj, None)
                    result.skip(
                        obj,
                        "inherited visibility: no ancestor key falls inside the "
                        "bake range",
                    )
                    cmds.warning(
                        f"SmartBake: nothing to sample for {obj} - no ancestor "
                        f"visibility keys fall inside {start}-{end} (an ancestor "
                        f"driven by something other than an animCurve "
                        f"contributes no key times)."
                    )
                    continue

                # Keying below mutates the child's OWN vis curve in place —
                # stash a pristine duplicate first so restore can bring the
                # original animation back instead of deleting it with the
                # baked keys.
                if session is not None:
                    from mayatk.anim_utils.smart_bake import bake_session

                    vis_stash = (
                        bake_session.BakeSessionStore.stash_curve(child_vis_curves[0])
                        if child_vis_curves
                        else None
                    )
                    session["visibility"].append(
                        {
                            "object": bake_session.BakeSessionStore.node_ref(obj),
                            "had_curve": bool(child_vis_curves),
                            "stash": vis_stash,
                            "original_value": float(original_vis),
                        }
                    )

                sorted_times = sorted(sample_times)

                # Snapshot the child's own visibility at ALL sample
                # times BEFORE writing any keys.  Once we start keying
                # the curve, later getAttr reads would return values
                # from the modified curve rather than the original.
                child_vis_snapshot = {
                    frame: float(cmds.getAttr(f"{obj}.visibility", time=frame))
                    for frame in sorted_times
                }

                for frame in sorted_times:
                    # Start with the child's original visibility.
                    effective = child_vis_snapshot[frame]
                    if effective == 0:
                        pass  # Already 0, skip ancestor evaluation.
                    else:
                        for plug in ancestor_plugs:
                            val = cmds.getAttr(plug, time=frame)
                            if val == 0:
                                effective = 0.0
                                break
                            effective *= val

                    cmds.setKeyframe(
                        obj,
                        attribute="visibility",
                        time=frame,
                        value=effective,
                        shape=False,
                    )

                # Track the created base-layer curve for cleanup.  A curve
                # that pre-existed this bake is the ARTIST's — the baked keys
                # merged into it, so it must NOT be advertised under the
                # delete-after-export contract; ``restore()`` reverses that
                # merge from the pristine stash instead.
                vis_curve = cmds.listConnections(
                    f"{obj}.visibility",
                    source=True,
                    destination=False,
                    type="animCurve",
                )
                if vis_curve:
                    if child_vis_curves:
                        merged.add(obj)
                    else:
                        result.visibility_curves[obj] = vis_curve[0]
                    cmds.keyTangent(vis_curve[0], outTangentType="step")
                    result.baked[obj] = ["v"]
                else:
                    cmds.warning(
                        f"SmartBake: No animCurve found on "
                        f"{obj}.visibility after keying — "
                        f"curve may have been renamed."
                    )
                    result.skip(
                        obj, "inherited visibility: no .visibility curve after keying"
                    )
            except Exception as e:
                result.skip(obj, f"inherited visibility: the bake failed ({e})")
                cmds.warning(
                    f"SmartBake: Failed to bake inherited visibility for {obj}: {e}"
                )

        return merged

    def _writable_matrix_channels(self, obj: str) -> List[str]:
        """Return the t/r/s channels of *obj* the matrix bake will key.

        Only LOCKED channels are excluded. Channels driven by a live
        network are included on purpose: the folded local
        (``TRS x offsetParentMatrix``) is only consistent when EVERY
        channel lands, so the bake severs those inputs (recorded;
        restore reconnects). The previous design left network-driven
        channels to their drivers -- the production _01 wire looms'
        curveInfo-driven scale then dropped the OPM's own scale content
        entirely, and the folded-R/T-beside-unfolded-S hybrid drifted
        worlds up to 3.1 cm at the chain tip (probe-pinned).
        """
        writable: List[str] = []
        for channel in self.MATRIX_BAKE_CHANNELS:
            plug = f"{obj}.{channel}"
            try:
                if cmds.getAttr(plug, lock=True):
                    continue
            except (RuntimeError, ValueError):
                continue
            writable.append(channel)
        return writable

    @CoreUtils.preserved_frame()
    def _bake_matrix_drivers(
        self,
        objects: Dict[str, BakeAnalysis],
        start: int,
        end: int,
        result: BakeResult,
        session: Optional[dict] = None,
        object_ranges: Optional[Dict[str, Tuple[int, int]]] = None,
        fold: bool = False,
        static: Optional[Set[str]] = None,
    ) -> Optional[dict]:
        """Bake ``offsetParentMatrix``-driven objects onto their t/r/s channels.

        ``bakeResults`` cannot do this. It samples the scalar t/r/s plugs, and
        a matrix-driven object's local TRS is identity, so it writes zeros --
        the animation reads correct only while the matrix network is still
        connected, and is lost the instant it isn't.

        Samples the EFFECTIVE local matrix (``localTRS * offsetParentMatrix``)
        at every frame first, then disconnects the network, resets the plug to
        identity, and writes the sampled transforms as keys. Verified against a
        matrix-driven joint to reproduce the driven motion exactly.

        Both passes go through om2: the sample pass reads the two matrix
        plugs directly (16x ``getAttr`` + ``xform -q``), and the write pass
        decomposes and keys in bulk (:meth:`_write_matrix_keys`; 11-14x
        ``xform`` + ``setKeyframe``), falling back to that cmds pair per
        object when the closed-form split cannot be trusted. The cmds pair
        was 69 s of a 118 s production-scale bake. Keys written through
        ``MFnAnimCurve`` are recorded on the undo queue (``UndoRecorder``), so
        an undo reverts them with the rest of the bake; ``SmartBake.restore()``
        reverses a bake later, from the session manifest.

        Runs in BOTH layer and base modes. A layer cannot hold it (no matrix
        blend node exists), and leaving the network live for the FBX exporter
        ships FROZEN motion whenever the matrix upstream does not translate
        to FBX -- BakeComplexAnimation then samples the plug once at the
        export-time frame (``TestFbxMatrixOpmExport`` pins this).

        The frame it walks comes back when it returns or raises
        (:meth:`CoreUtils.preserved_frame`).

        Parameters:
            objects: ``{object: BakeAnalysis}`` carrying a "matrix" drive.
            start: First frame to sample.
            end: Last frame to sample.
            result: Mutated in place -- baked/skipped are recorded here.
            session: Restore manifest to append to, or None when the bake is
                not restorable.
            object_ranges: Per-object ``(start, end)`` to key over, within
                *start*..*end*; anything absent gets the whole span. The
                timeline is still walked ONCE -- every ``currentTime`` is a
                full DG evaluation, so splitting the set into one pass per
                range measured 3.8x the evaluations on a production scene to
                save a third of the plug reads. Only the reads and the keys
                are narrowed.
            fold: The write fold (:meth:`fold_offsets`): an UNCONNECTED offset
                is folded too, its value recorded as the entry's ``offset``
                (put back on restore) where a drive records its ``source``;
                and an object whose fold cannot be exact -- a locked t/r/s
                channel, a sheared local -- is skipped and reported, never
                world-fitted under an ancestor (that moves the node).
            static: Objects whose fold is one frame of plain values, no key
                (:meth:`_write_matrix_keys` ``keys=False``).

        Returns:
            The world-fit plan for sheared drives (``None`` in *fold* mode).
        """
        import maya.api.OpenMaya as om2

        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        static = set(static or ())
        step = max(1, int(self.sample_by))
        frames = list(range(int(start), int(end) + 1, step))
        if frames and frames[-1] != int(end):
            frames.append(int(end))
        ranges = object_ranges or {}

        def window(obj: str) -> Tuple[int, int]:
            low, high = ranges.get(obj, (start, end))
            low, high = max(int(start), int(low)), min(int(end), int(high))
            # A range clamped to nothing would key nothing, and the drive is
            # disconnected either way -- that is motion silently lost, so a
            # window that does not overlap falls back to the whole span.
            return (low, high) if low <= high else (int(start), int(end))

        # Resolve the bakeable set up front:
        # (object, matrix plug, source plug, writable channels).
        targets: List[Tuple[str, str, str, List[str]]] = []
        for obj in objects:
            if not cmds.objExists(obj):
                result.skip(obj, "matrix: the object no longer exists")
                continue
            plug = f"{obj}.offsetParentMatrix"
            sources = (
                cmds.listConnections(plug, source=True, destination=False, plugs=True)
                or []
            )
            if not sources and not fold:  # disconnected after analyze()
                result.skip(
                    obj, "matrix: offsetParentMatrix was disconnected after analyze()"
                )
                continue
            channels = self._writable_matrix_channels(obj)
            if fold and len(channels) != len(self.MATRIX_BAKE_CHANNELS):
                result.skip(obj, "matrix: a locked t/r/s channel cannot take the fold")
                continue
            if not channels:
                result.skip(obj, "matrix: no writable channel to bake onto")
                continue
            targets.append((obj, plug, sources[0] if sources else None, channels))

        if not targets:
            return

        # Snapshot what the t/r/s channels held BEFORE the bake overwrites
        # them, so restore can put it back: an existing curve is stashed, a
        # static value recorded verbatim, and any non-curve driver captured as
        # a connection (writing keys below would sever it).
        pending: Dict[str, dict] = {}
        if session is not None:
            for obj, _, source_plug, channels in targets:
                originals: Dict[str, float] = {}
                to_stash: List[str] = []
                connections: List[List[dict]] = []
                for channel in channels:
                    channel_plug = f"{obj}.{channel}"
                    curves = (
                        cmds.listConnections(
                            channel_plug,
                            type="animCurve",
                            source=True,
                            destination=False,
                        )
                        or []
                    )
                    if curves:
                        to_stash.append(curves[0])
                    else:
                        originals[channel] = cmds.getAttr(channel_plug)
                    connections.extend(
                        BakeSessionStore.snapshot_connections(channel_plug)
                    )
                pending[obj] = {
                    "object": BakeSessionStore.node_ref(obj),
                    "source": (
                        BakeSessionStore.plug_ref(source_plug) if source_plug else None
                    ),
                    "channels": list(channels),
                    "originals": originals,
                    "stashes": [],  # filled as the object joins the session
                    "_to_stash": to_stash,
                    "_connections": connections,
                }
                if source_plug is None:  # the fold of an unconnected offset
                    pending[obj]["offset"] = list(
                        cmds.getAttr(f"{obj}.offsetParentMatrix")
                    )

        # Sample with the TIMELINE outermost: one scene evaluation per frame
        # for the whole set, not one per object per frame. Every currentTime
        # forces a full DG evaluation, so the object-outer form cost
        # objects x frames of them -- on the production rig that found this bug
        # (182 matrix-driven joints over 1134 frames) roughly 206,000
        # evaluations instead of 1,134.
        readers: Dict[str, Tuple["om2.MPlug", "om2.MPlug"]] = {}
        selection = om2.MSelectionList()
        for obj, _, _, _ in targets:
            selection.clear()
            selection.add(obj)
            dep = om2.MFnDependencyNode(selection.getDependNode(0))
            readers[obj] = (
                dep.findPlug("offsetParentMatrix", False),
                dep.findPlug("matrix", False),
            )
        sampled: Dict[str, Dict[int, om2.MMatrix]] = {
            obj: {} for obj, _, _, _ in targets
        }
        windows = {obj: window(obj) for obj, _, _, _ in targets}
        # Each window's own ends join the one walk: a grid laid from the
        # bake's start steps over them, so a window between two samples had no
        # frame to key (the bake raised) and a wider one lost its ends.
        frames = sorted(set(frames).union(*windows.values()))
        object_frames = {
            obj: [f for f in frames if low <= f <= high]
            for obj, (low, high) in windows.items()
        }
        for i, frame in enumerate(frames):
            self._step(i, len(frames), f"Sampling matrix drivers: frame {frame}")
            cmds.currentTime(frame)
            for obj, _, _, _ in targets:
                low, high = windows[obj]
                if not low <= frame <= high:
                    continue  # outside this object's own range
                opm_plug, matrix_plug = readers[obj]
                offset = om2.MFnMatrixData(opm_plug.asMObject()).matrix()
                local = om2.MFnMatrixData(matrix_plug.asMObject()).matrix()
                sampled[obj][frame] = local * offset

        # A folded local that SHEARS has no translate/rotate/scale form: a
        # write in place sets the shear, nothing keys it, and it is zeroed at
        # the end -- real transform content dropped, compounding down a chain
        # (measured on a production wire loom: 0.32 per link, 7.8 cm at the
        # tip of 22 joints, translate and rotate exact). The authored local of
        # such a node is clean TRS, so only the FOLD says so. EVERY sampled
        # frame is judged, stopping at the first sheared one: the production
        # looms shear only inside their own shot, which a handful of probe
        # frames can step over, and the answer now decides a reparent.
        sheared: List[str] = [
            obj
            for obj, _, _, _ in targets
            if any(
                max(
                    abs(v)
                    for v in om2.MTransformationMatrix(sampled[obj][frame]).shear(
                        om2.MSpace.kTransform
                    )
                )
                > self.SHEAR_TOLERANCE
                for frame in object_frames[obj]
            )
        ]
        # Relative to a shear-free ancestor every orthogonal world is exact
        # TRS, so those drives are world-fitted there instead. The fit is
        # SAMPLED here, from the untouched scene, before anything below
        # neutralizes a drive; the nodes MOVE only once every other pass is
        # done (``bake`` -> ``_apply_flatten``), so each pass works on the
        # hierarchy it analyzed. What has no exact fit falls through to the
        # in-place bake and its warning.
        if fold and sheared:
            # A write's fold never moves a node: a sheared local has no t/r/s
            # form, so it stays unfolded and the caller says so.
            for obj in sheared:
                result.skip(obj, "matrix: the folded local shears; no t/r/s holds it")
            targets = [e for e in targets if e[0] not in sheared]
            sheared = []
        flatten = (
            None
            if fold
            else self._prepare_flatten(sheared, frames, [e[0] for e in targets])
        )
        if flatten:
            # The flatten records its own cuts and values; the in-place bake it
            # replaces has stashed nothing yet (stashes are made as an object
            # joins the session, below).
            targets = [e for e in targets if e[0] not in flatten["objects"]]
            sheared = [obj for obj in sheared if obj not in flatten["objects"]]

        # Neutralize every drive before writing any keys -- a half-disconnected
        # set would sample-and-write against a moving target.
        surviving: List[Tuple[str, str, str, List[str]]] = []
        for obj, plug, source_plug, channels in targets:
            # Joined BEFORE this object's first mutation: a raise part-way
            # through the set then still finds every cut drive in the session
            # (bake's rollback). A refusal below takes it back out.
            joined = pending.get(obj)
            mark = len(session["connections"]) if joined is not None else 0
            if joined is not None:
                session["connections"].extend(joined.pop("_connections", []))
                session["matrix"].append(joined)
                # Stashed only once joined: a stash node made up front was
                # left behind, locked and registered, by a raise before this
                # object's turn (the sampling, the flatten's plan).
                for curve in joined.pop("_to_stash", []):
                    joined["stashes"].append(BakeSessionStore.stash_curve(curve))
            # What this object's turn cuts, newest last: a refusal below puts
            # it back, since its record then leaves the session and neither
            # the rollback nor a restore would.
            undo: List[Callable[[], None]] = []
            try:
                if source_plug is not None:
                    cmds.disconnectAttr(source_plug, plug)
                    undo.append(
                        lambda s=source_plug, p=plug: cmds.connectAttr(s, p, force=True)
                    )
                else:
                    held = cmds.getAttr(plug)
                    undo.append(
                        lambda p=plug, m=held: cmds.setAttr(p, m, type="matrix")
                    )
                cmds.setAttr(plug, self.IDENTITY_MATRIX, type="matrix")
                # The folded local is the COMPLETE transform: any channel a
                # live network keeps driving would stay unfolded beside it.
                # Sever every non-animCurve input on the bake channels (the
                # pairs are already in the session via snapshot_connections;
                # restore reconnects them). animCurve inputs stay -- the
                # stash mechanism owns those.
                cut_pairs = set()
                for channel in channels:
                    child = f"{obj}.{channel}"
                    probe_plugs = [child]
                    try:
                        parents = (
                            cmds.attributeQuery(channel, node=obj, listParent=True)
                            or []
                        )
                    except RuntimeError:
                        parents = []
                    if parents:
                        probe_plugs.append(f"{obj}.{parents[0]}")
                    for probe in probe_plugs:
                        conns = (
                            cmds.listConnections(
                                probe,
                                source=True,
                                destination=False,
                                plugs=True,
                                connections=True,
                            )
                            or []
                        )
                        for k in range(0, len(conns), 2):
                            dst, src = conns[k], conns[k + 1]
                            if (dst, src) in cut_pairs:
                                continue
                            if cmds.nodeType(src.partition(".")[0]).startswith(
                                "animCurve"
                            ):
                                continue
                            try:
                                cmds.disconnectAttr(src, dst)
                                cut_pairs.add((dst, src))
                                undo.append(
                                    lambda s=src, d=dst: cmds.connectAttr(
                                        s, d, force=True
                                    )
                                )
                            except RuntimeError:
                                pass  # locked/refused: setKeyframe will skip it
                # segmentScaleCompensate is part of the drive being
                # neutralized: with SSC live, xform(matrix=) folds the
                # inverseScale compensation into the SHEAR channel -- which
                # is never keyed, so the last-written value sticks and
                # shears the local at every other frame (0.10-0.35 residue
                # on the production wire looms, re-blocking the export the
                # flatten had just fixed). The sampled effective local
                # already contains the compensation, so keys written with
                # SSC off reproduce the same worlds exactly.
                if cmds.attributeQuery("segmentScaleCompensate", node=obj, exists=True):
                    prior_ssc = cmds.getAttr(f"{obj}.segmentScaleCompensate")
                    if prior_ssc:
                        cmds.setAttr(f"{obj}.segmentScaleCompensate", False)
                        undo.append(
                            lambda o=obj, v=prior_ssc: cmds.setAttr(
                                f"{o}.segmentScaleCompensate", v
                            )
                        )
                        record = pending.get(obj)
                        if record is not None:
                            record["ssc"] = int(prior_ssc)
                if cmds.attributeQuery("shear", node=obj, exists=True):
                    prior_shear = cmds.getAttr(f"{obj}.shear")[0]
                    if any(abs(v) > 1e-9 for v in prior_shear):
                        record = pending.get(obj)
                        if record is not None:
                            record["shear_was"] = list(prior_shear)
                surviving.append((obj, plug, source_plug, channels))
            except RuntimeError as e:
                for step in reversed(undo):
                    try:
                        step()
                    except RuntimeError as error:
                        cmds.warning(
                            f"SmartBake: could not put back a cut on '{obj}': {error}"
                        )
                cmds.warning(f"SmartBake: could not neutralise '{plug}': {e}")
                if joined is not None:  # the last joined, nothing since
                    del session["matrix"][-1]
                    del session["connections"][mark:]
                for record in pending.pop(obj, {}).get("stashes", []):
                    BakeSessionStore.discard_stash(record)
                result.skip(obj, f"matrix: could not neutralise {plug} ({e})")

        # Every bake channel's live input was severed above, so the complete
        # folded local lands on the plugs whichever writer keys it.
        through_cmds: List[Tuple[str, str, str, List[str]]] = []
        for entry in surviving:
            obj, _, _, channels = entry
            if not self._write_matrix_keys(
                obj,
                channels,
                object_frames[obj],
                sampled[obj],
                keys=obj not in static,
                replace=fold,
            ):
                through_cmds.append(entry)
        # xform -matrix parks a pivoted node's compensation in the pivot
        # translates, which are not keyed: only the last frame's value would
        # survive (as with shear below). Put the pre-bake values back, after
        # a stop inside the loop too: no session record holds them.
        pivot_translates = {
            obj: (
                cmds.getAttr(f"{obj}.rotatePivotTranslate")[0],
                cmds.getAttr(f"{obj}.scalePivotTranslate")[0],
            )
            for obj, _, _, _ in through_cmds
        }
        try:
            for i, frame in enumerate(frames if through_cmds else []):
                self._step(i, len(frames), f"Keying matrix drivers: frame {frame}")
                cmds.currentTime(frame)
                for obj, _, _, channels in through_cmds:
                    low, high = windows[obj]
                    if not low <= frame <= high:
                        continue
                    # xform applies the whole matrix (jointOrient/rotateAxis
                    # included -- probe-verified identity on orient-carrying
                    # joints). A LOCKED channel still refuses and keeps its
                    # value.
                    cmds.xform(obj, matrix=list(sampled[obj][frame]))
                    if obj not in static:
                        cmds.setKeyframe(obj, attribute=channels, time=frame)
        finally:
            for obj, (rpt, spt) in pivot_translates.items():
                try:
                    cmds.setAttr(f"{obj}.rotatePivotTranslate", *rpt)
                    cmds.setAttr(f"{obj}.scalePivotTranslate", *spt)
                except RuntimeError:
                    pass  # locked/connected: keeps whatever it holds

        for obj, _, _, channels in surviving:
            prior = result.baked.get(obj, [])
            result.baked[obj] = sorted(set(prior) | set(channels))
            # Whatever shear the per-frame xform writes, only the LAST value
            # survives (shear is not keyed) -- and FBX/glTF drop shear
            # anyway. Zero it so the static leftover cannot skew the local
            # at other frames; the pre-bake value is in the session record.
            # A sample that SHEARS cannot be reproduced by any t/r/s bake;
            # `sheared` (measured from the samples above) reports that.
            try:
                cmds.setAttr(f"{obj}.shear", 0.0, 0.0, 0.0)
            except RuntimeError:
                pass  # locked/connected shear keeps its own value

        written = {obj for obj, _, _, _ in surviving}
        sheared = [obj for obj in sheared if obj in written]
        if sheared:
            cmds.warning(
                f"SmartBake: {len(sheared)} matrix-driven object(s) fold to a "
                "SHEARED local that could not be world-fitted exactly (no "
                "shear-free ancestor, or a world matrix that itself shears), so "
                "they were baked in place -- no translate/rotate/scale key can "
                "hold the shear (FBX and glTF drop it too), their worlds will "
                "drift, and the drift compounds down a chain. First: "
                f"{', '.join(sheared[:3])}"
            )
        return flatten

    def _prepare_flatten(
        self, sheared: List[str], frames: List[int], candidates: List[str]
    ) -> Optional[dict]:
        """Plan and sample the world-fit of the *sheared* matrix drives under
        their nearest shear-free ancestor -- the read half of the flatten
        :meth:`_apply_flatten` finishes once every other pass is done.

        A sheared fold has no TRS form in its own hierarchy, but its WORLD is
        orthogonal, so relative to a similarity ancestor it is exact TRS -- the
        exporter's ``flatten_sheared_chains`` proved it on the production
        looms (1.1e-13 at every frame). This is that flatten
        (:meth:`WorldFitBake.prepare`), kept AS the bake, keyed over the whole
        bake range at this bake's step like the matrix pass.

        Each sheared node takes every JOINT below it along, the exporter's
        chain rule: a joint child compensating its parent's scale
        (segmentScaleCompensate) would start dividing out the fitted scale --
        its parent's world content now -- and lose its own world (measured: the
        whole stretch, 0.5 on a 1.5x chain). Exact or not at all: a node with
        no shear-free ancestor, or whose own world shears (its fit would still
        shear), stays where it is rather than being restructured for nothing.

        Parameters:
            sheared: The matrix-driven objects whose fold shears.
            frames: The bake's frames.
            candidates: Every object the matrix pass would bake in place -- the
                ones a move takes over are reported, so no node is handled by
                two passes.

        Returns:
            ``{"prepared": WorldFitBake.prepare(...), "paths": {every moving
            path}, "objects": {candidate: its path}}`` for the candidates that
            will move, or None when nothing will.
        """
        if not sheared:
            return None
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        chain = {(cmds.ls(obj, long=True) or [obj])[0] for obj in sheared}
        for path in list(chain):
            chain.update(
                cmds.listRelatives(
                    path, allDescendents=True, type="joint", fullPath=True
                )
                or []
            )
        qualifies = WorldFitBake.similarity_ancestors(chain, frames)
        plan: List[Tuple[str, str, str, bool]] = []
        for path in sorted(chain, key=lambda p: p.count("|")):
            target = WorldFitBake.flatten_target(path, qualifies)
            uuid = (cmds.ls(path, uuid=True) or [None])[0]
            if not target or not uuid:
                continue
            parent = (cmds.listRelatives(path, parent=True, fullPath=True) or [None])[0]
            plan.append((path, uuid, target, target != parent))
        prepared = WorldFitBake.prepare(
            plan, [float(f) for f in frames], max_residual=self.SHEAR_TOLERANCE
        )
        moving = {path for path, _, _, _ in prepared["plan"]}
        if not moving:
            return None
        objects = {
            obj: path
            for obj in candidates
            for path in [(cmds.ls(obj, long=True) or [obj])[0]]
            if path in moving
        }
        return {"prepared": prepared, "paths": moving, "objects": objects}

    def _apply_flatten(
        self,
        flatten: Optional[dict],
        result: BakeResult,
        session: Optional[dict],
    ) -> Dict[str, str]:
        """Move and key the nodes :meth:`_prepare_flatten` sampled, LAST: every
        other pass has run on the hierarchy it analyzed.

        The records join the session, so :meth:`restore` (Unbake) and
        :meth:`session` put the hierarchy, drives and values back. The moved
        nodes -- and everything below them -- change path, so *result* is
        re-keyed to the paths they have now; the fitted curves are reduced
        like every other base-layer bake when key optimization is on.

        Returns:
            ``{path before: path after}`` for every node moved (what
            :meth:`_repath` resolves a descendant's path through).
        """
        if not flatten:
            return {}
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        records = session.setdefault("flatten", []) if session is not None else None
        outcome = WorldFitBake.apply(flatten["prepared"], records=records)
        for path, reason in outcome["failed"]:
            cmds.warning(f"SmartBake: could not flatten '{path}' ({reason}).")
        for warning in outcome["warnings"]:
            cmds.warning(f"SmartBake: {warning}")

        moved: Dict[str, str] = {}
        curves: List[str] = []
        for path, uuid, _ in outcome["baked"]:
            now = (cmds.ls(uuid, long=True) or [None])[0]
            if now:
                moved[path] = now
        result.flattened.update(moved)
        for record in outcome["records"]:
            if record.get("curves"):
                curves.extend(cmds.ls(record["curves"]) or [])
        self._repath_result(result, moved)
        for now in moved.values():
            # A union: the node may already report the channels an earlier
            # pass baked on it (a driven custom attribute), re-keyed under
            # its new path just above.
            result.baked[now] = sorted(
                set(result.baked.get(now, ())) | set(self.MATRIX_BAKE_CHANNELS)
            )
            result.object_time_ranges.setdefault(now, tuple(result.time_range))
        if self._optimize_kwargs and curves:
            from mayatk.anim_utils._anim_utils import AnimUtils

            AnimUtils.optimize_keys(
                curves, recursive=False, quiet=True, **self._optimize_kwargs
            )
            # A moved node the standard pass also optimized (its visibility,
            # say) is already listed, under the path it has now.
            result.optimized.extend(
                now for now in moved.values() if now not in result.optimized
            )
        return moved

    @staticmethod
    def _repath(path: str, moved: Dict[str, str]) -> str:
        """*path* under the moves in *moved* (``{old path: new path}``): the
        deepest moved ancestor-or-self decides."""
        best = None
        for old in moved:
            if (path == old or path.startswith(old + "|")) and (
                best is None or len(old) > len(best)
            ):
                best = old
        return path if best is None else moved[best] + path[len(best) :]

    def _repath_result(self, result: BakeResult, moved: Dict[str, str]) -> None:
        """Re-key *result*'s per-object fields to the paths a flatten gave the
        moved nodes and their descendants."""
        if not moved:
            return

        def keyed(mapping: dict) -> dict:
            return {self._repath(k, moved): v for k, v in mapping.items()}

        result.baked = keyed(result.baked)
        result.object_time_ranges = keyed(result.object_time_ranges)
        result.skip_reasons = keyed(result.skip_reasons)
        result.visibility_curves = keyed(result.visibility_curves)
        result.visibility_originals = keyed(result.visibility_originals)
        result.skipped = [self._repath(p, moved) for p in result.skipped]
        result.optimized = [self._repath(p, moved) for p in result.optimized]
        result._refused = {self._repath(p, moved) for p in result._refused}

    @staticmethod
    def _hand_chains_to_their_keys(
        result: BakeResult,
        analysis: Dict[str, BakeAnalysis],
        solved: Dict[str, Set[str]],
    ) -> None:
        """Disable the IK handle of each chain joint keyed on a solved
        channel, as ``bakeResults -disableImplicitControl`` does, so the keys
        drive it: a live solver writes over a base curve and a layer curve
        alike (measured). Run once every group is baked, so none samples a
        chain another group already handed over. ``ikBlend`` is set to 0 only
        where nothing drives it: a keyed blend (an IK/FK switch) is left, as
        Maya leaves it (measured), and its solver keeps the chain. The session
        records each blend, and :meth:`restore` puts it back."""
        handles = [
            handle
            for obj, channels in solved.items()
            if channels.intersection(result.baked.get(obj, ()))
            for handle in analysis[obj].source_nodes.get("ik", [])
        ]
        for handle in dict.fromkeys(handles):
            plug = f"{handle}.ikBlend"
            if not cmds.objExists(plug) or cmds.listConnections(
                plug, source=True, destination=False
            ):
                continue
            try:
                cmds.setAttr(plug, 0.0)
            except RuntimeError as error:
                cmds.warning(f"SmartBake: could not disable '{handle}': {error}")

    #: Layer-mode standard bake through :meth:`_sample_layer_channels` (one
    #: om2 timeline pass) rather than one ``bakeResults`` per channel group.
    #: A class switch, so a test can pin the two against each other.
    SAMPLE_LAYER_BAKE: bool = True

    def _sample_layer_channels(
        self,
        groups: Dict[tuple, List[str]],
        solved: Optional[Dict[str, Set[str]]] = None,
    ) -> Tuple[List[list], Dict[tuple, List[str]], Dict[str, List[str]]]:
        """Sample the standard-pass channels in ONE timeline pass.

        ``bakeResults`` costs per call, per frame: grouped by channel set and
        per-object range (so every object bakes only its own span), a
        production assembly made one call per group and spent 974 s of a
        67-minute export there. Every ``currentTime`` is a full evaluation
        shared by the whole set, so this walks the timeline once and reads
        each plug through om2 inside its object's own window -- the matrix
        pass's shape. Measured against ``bakeResults`` on the production
        scene (80 objects over 4659 frames: constraint, IK, curveInfo and
        distanceBetween drives, metres/ntsc): identical keys on every curve
        -- 1,220,658 values, worst 5.7e-14, same ``auto`` tangents -- in 4.8 s
        against 144.8 s.

        Reproduces the keys of a ``bakeResults`` that keys every driven plug:
        a plug with an incoming connection (262 of 262 got a layer curve on
        that scene), and a rotation an IK solver writes with no wire, which
        ``bakeResults`` keys only in a ``simulation`` bake (0 of 108 got one
        without it). The read of a solved rotation after each ``currentTime``
        is the solver's, in DG and parallel evaluation alike (measured). A
        rotation is unwrapped per channel to sit nearest the previous frame
        (``-minimizeRotation``).

        Runs before any layer write -- see :meth:`_create_override_layer` for
        what registering attributes ahead of ``bakeResults`` does to a layer.

        Parameters:
            groups: ``{(channels, (low, high), simulate): objects}``.
            solved: ``{object: channels}`` an IK solver writes
                (:meth:`_hand_chains_to_their_keys` disables the handles once
                the keys are written).

        Returns:
            ``(rows, leftover, sampled)``: rows for
            :meth:`_write_layer_samples`; the groups this pass declined (a
            plug it cannot resolve or key exactly -- see
            :meth:`_layer_sample_kind` -- or ``sample_by != 1``), still for
            ``bakeResults``; and ``{object: channels}`` it took.
        """
        import array

        import maya.api.OpenMaya as om2

        if int(self.sample_by) != 1:
            return [], groups, {}
        solved = solved or {}
        leftover: Dict[tuple, List[str]] = collections.defaultdict(list)
        sampled: Dict[str, List[str]] = {}
        rows: List[list] = []  # [plug name, MPlug, low, high, is_angle, values]
        selection = om2.MSelectionList()
        for key, objects in groups.items():
            channels, (low, high) = key[0], key[1]
            for obj in objects:
                solves = solved.get(obj, ())
                resolved: Optional[List[tuple]] = []
                for channel in channels:
                    name = f"{obj}.{channel}"
                    try:
                        selection.clear()
                        selection.add(name)
                        plug = selection.getPlug(0)
                    except (RuntimeError, TypeError):
                        resolved = None
                        break
                    kind = self._layer_sample_kind(plug)
                    if kind is None:
                        resolved = None
                        break
                    if plug.isDestination or channel in solves:
                        resolved.append((name, plug, kind == "angle"))
                if resolved is None:
                    leftover[key].append(obj)
                    continue
                # The channels it keys, never merely the ones it was handed.
                sampled[obj] = [
                    name.rsplit(".", 1)[1] for name, _plug, _angle in resolved
                ]
                for name, plug, is_angle in resolved:
                    rows.append(
                        [name, plug, int(low), int(high), is_angle, array.array("d")]
                    )
        if not rows:
            return rows, dict(leftover), sampled

        windows: Dict[Tuple[int, int], List[list]] = collections.defaultdict(list)
        for row in rows:
            windows[(row[2], row[3])].append(row)
        first = min(low for low, _ in windows)
        last = max(high for _, high in windows)
        turn = 2.0 * math.pi
        with CoreUtils.preserved_frame():
            for frame in range(first, last + 1):
                self._step(
                    frame - first, last - first + 1, f"Sampling channels: frame {frame}"
                )
                cmds.currentTime(frame)
                for (low, high), members in windows.items():
                    if not low <= frame <= high:
                        continue
                    for row in members:
                        value = row[1].asDouble()
                        values = row[5]
                        if row[4] and values:
                            value += turn * round((values[-1] - value) / turn)
                        values.append(value)
        return rows, dict(leftover), sampled

    def _write_layer_samples(self, rows: List[list], layer: str) -> Set[str]:
        """Key :meth:`_sample_layer_channels`' rows onto *layer*.

        One ``animLayer -attribute`` for the whole set, one ``setKeyframe`` per
        plug to make its layer curve, then the curve's keys REPLACED by one
        ``MFnAnimCurve.addKeys`` in internal units with ``auto`` tangents --
        what ``bakeResults`` writes. The om2 keys need no undo recording: the
        ``setKeyframe`` that made the curve takes it away on undo, keys and all,
        and puts the same curve back on redo (measured with the recorder off);
        the session manifest's layer delete reverses the bake as well.

        Returns:
            The plugs it keyed. A plug the layer refuses is warned about, taken
            back out of the layer so it keeps its own motion, and left out, so
            the caller reports only what took keys.
        """
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2

        try:
            cmds.animLayer(layer, edit=True, attribute=[row[0] for row in rows])
        except RuntimeError:
            # One refused plug must not cost every other plug its keys: add
            # them one at a time, and let the per-plug write below report the
            # ones that still fail.
            for row in rows:
                try:
                    cmds.animLayer(layer, edit=True, attribute=row[0])
                except RuntimeError:
                    pass
        unit = om2.MTime.uiUnit()
        auto = oma2.MFnAnimCurve.kTangentAuto
        spans: Dict[Tuple[int, int], "om2.MTimeArray"] = {}
        selection = om2.MSelectionList()
        keyed: Set[str] = set()
        for name, _plug, low, high, _is_angle, values in rows:
            try:
                cmds.setKeyframe(name, animLayer=layer, time=low)
                curve = (
                    cmds.animLayer(layer, query=True, findCurveForPlug=name) or [None]
                )[0]
                if curve is None:
                    raise RuntimeError("the layer made no curve for it")
                times = spans.get((low, high))
                if times is None:
                    times = spans[(low, high)] = om2.MTimeArray(
                        [om2.MTime(float(f), unit) for f in range(low, high + 1)]
                    )
                selection.clear()
                selection.add(curve)
                oma2.MFnAnimCurve(selection.getDependNode(0)).addKeys(
                    times, om2.MDoubleArray(values.tolist()), auto, auto, False
                )
            except RuntimeError as error:
                # Take it back out of the layer. The add above made it a member,
                # and a member with no curve -- or only setKeyframe's one key --
                # holds the value live when it joined, at full weight: the plug
                # stood frozen while the layer was live (measured: a constrained
                # tx read 0.0 at every frame while its driver ran 0 to 5).
                # Removal deletes any layer curve and reconnects the plug's own
                # input; on a plug the add refused it is a silent no-op.
                try:
                    cmds.animLayer(layer, edit=True, removeAttribute=name)
                except RuntimeError:
                    pass
                cmds.warning(f"SmartBake: could not key '{name}' on '{layer}': {error}")
                continue
            keyed.add(name)
        return keyed

    def _create_override_layer(self) -> str:
        """Create an empty override animation layer for baking.

        Delegates to AnimUtils.create_animation_layer() for layer creation.
        Deliberately does NOT pre-register attributes onto the layer (no
        ``attributes=`` kwarg): pre-registering via ``cmds.animLayer(edit=True,
        attribute=...)`` and then ``bakeResults(destinationLayer=...)`` onto
        the SAME freshly-created layer corrupts the bake — every sampled key
        comes back as one flat constant (whatever value was live at
        registration time) instead of the true per-frame curve. Proven live:
        a locator animated 0->5 baked through a pre-registered layer read
        back flat at every frame; handing bakeResults the empty layer and
        letting it wire the attributes itself reproduces the original motion
        exactly, including non-linear ("auto") tangent shape.

        Returns:
            Name of the created (empty) animation layer.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        # Maya makes its root layer with a scene's first layer and keeps it when
        # that layer goes: marked here when the bake made it, so whichever
        # removal of the override layer comes last takes it too.
        had_root = AnimUtils._has_root_layer()
        layer = AnimUtils.create_animation_layer(
            name="SmartBake_Override",
            override=True,
            preferred=True,
            timestamp_suffix=True,
            unique_name=True,
        )
        AnimUtils._mark_made_root(had_root)
        return layer

    #: The node that holds expressions and math through a base-layer bake
    #: (:meth:`_hold_expressions`).
    _EXPRESSION_HOLDER: str = "smartBakeExpressionHold"

    @staticmethod
    def _math_output(plug: str) -> str:
        """The output to hold of the utility node whose *plug* drives a baked channel
        (a motion path's ``addDoubleLinear``, two driven keys' ``blendWeighted``, a
        rig's math): *plug*, or the first number of a compound. ``""`` where none is
        due: a curve, a scene object, an expression (held of itself), and the blend of
        an animation layer or of keys, which a bake writes through."""
        node, _, attr = plug.partition(".")
        kinds = cmds.nodeType(node, inherited=True) or [""]
        kept = {"animCurve", "dagNode", "expression", "pairBlend"} & set(kinds)
        if kept or kinds[-1].startswith("animBlend"):
            return ""
        name = attr.rpartition(".")[2].partition("[")[0]
        numbers = cmds.attributeQuery(name, node=node, listChildren=True)
        return f"{plug}.{numbers[0]}" if numbers else plug

    @classmethod
    def _hold_expressions(
        cls, to_bake: Dict[str, BakeAnalysis], outputs: Iterable[str] = ()
    ) -> Optional[str]:
        """Hold each expression driving *to_bake* through a base-layer bake, and each
        utility node of which *outputs* holds one (:meth:`_math_output`).

        ``bakeResults`` deletes either once it has baked its every output
        (measured, whatever ``disableImplicitControl`` says), and nothing
        rebuilds it: a restorable bake lost it for good. One output it does
        not bake keeps it, so each is given one more output, into a holder
        node, until :meth:`_release_expressions`.

        All or nothing: a hold refused part-way releases the ones made
        (:meth:`_release_or_warn`), and the refusal is raised.

        Returns:
            The holder node, or ``None`` when neither drives *to_bake*.
        """
        expressions = sorted(
            {
                node
                for data in to_bake.values()
                for node in data.source_nodes.get("expression", ())
                if cmds.objExists(node) and cmds.nodeType(node) == "expression"
            }
        )
        outputs = list(dict.fromkeys(outputs))
        if not expressions and not outputs:
            return None
        holder = cmds.createNode(
            "network", name=cls._EXPRESSION_HOLDER, skipSelect=True
        )
        try:
            cmds.addAttr(holder, longName="hold", attributeType="double", multi=True)
            for i, node in enumerate(expressions):
                used = cmds.getAttr(f"{node}.output", multiIndices=True) or []
                cmds.connectAttr(
                    f"{node}.output[{max(used) + 1 if used else 0}]",
                    f"{holder}.hold[{i}]",
                )
            for i, plug in enumerate(outputs):  # of its own type, so no conversion is made
                kind = cmds.getAttr(plug, type=True)
                kind = "long" if kind == "enum" else kind
                cmds.addAttr(holder, longName=f"math{i}", attributeType=kind)
                cmds.connectAttr(plug, f"{holder}.math{i}")
        except Exception:
            cls._release_or_warn(holder)
            raise
        return holder

    @staticmethod
    def _release_expressions(holder: Optional[str]) -> List[str]:
        """End :meth:`_hold_expressions`: each hold is disconnected and an
        expression's output removed before the holder goes, since deleting the
        holder with a hold in place deletes what it holds too (measured).

        Returns:
            The expressions released.
        """
        if not holder or not cmds.objExists(holder):
            return []
        pairs = (
            cmds.listConnections(
                holder,
                source=True,
                destination=False,
                plugs=True,
                connections=True,
            )
            or []
        )
        released: List[str] = []
        for dst, src in zip(pairs[::2], pairs[1::2]):
            cmds.disconnectAttr(src, dst)
            if ".hold[" in dst:
                cmds.removeMultiInstance(src, b=True)
                released.append(src.partition(".")[0])
        cmds.delete(holder)
        return released

    @classmethod
    def _release_or_warn(cls, holder: Optional[str]) -> List[str]:
        """:meth:`_release_expressions` while another outcome is in flight (the
        bake's own error or stop, a hold's refusal): a release that fails warns
        what it left, and never raises over that outcome.

        Returns:
            The expressions released; none when the release failed.
        """
        try:
            return cls._release_expressions(holder)
        except Exception as error:  # noqa: BLE001 -- never masks the outcome in flight
            cmds.warning(
                f"SmartBake: the drivers held through the bake could not be "
                f"released ({error}); '{holder}' still holds them, so disconnect "
                f"its hold inputs before deleting it, or it deletes them."
            )
            return []

    @staticmethod
    def _mute_spent_expressions(
        expressions: Iterable[str],
    ) -> Tuple[List[Tuple[str, int]], Dict[str, str]]:
        """Mute each of *expressions* the bake left driving nothing.

        Running on, it would only cost time each frame or repeat its side
        effects; muted, it is the driver a restore reconnects and unmutes.

        Returns:
            ``(muted, kept)``: ``(node, prior_nodeState)`` tuples for the
            restore manifest, and ``{node: reason}`` for one left running.
        """
        muted: List[Tuple[str, int]] = []
        kept: Dict[str, str] = {}
        for node in expressions:
            if not cmds.objExists(node) or cmds.listConnections(
                f"{node}.output", source=False, destination=True
            ):
                continue  # gone, or still driving what this bake did not key
            try:
                prior = cmds.getAttr(f"{node}.nodeState")
                cmds.setAttr(f"{node}.nodeState", 2)  # Blocking
                muted.append((node, int(prior)))
            except RuntimeError as error:  # a locked nodeState
                kept[node] = f"could not mute it ({str(error).strip()})"
        return muted, kept

    def _mute_driver_nodes(
        self,
        to_bake: Dict[str, BakeAnalysis],
        live: Iterable[str] = (),
        keyed: Iterable[str] = (),
    ) -> Tuple[List[Tuple[str, int]], Dict[str, str]]:
        """Mute driver nodes by setting nodeState=2 (Blocking).

        A blocked driver freezes everything it drives -- evaluated by stepping
        time, as playback and an export do, a skipped object held one value
        until restore (measured) -- so a *live* object's drivers keep running,
        and so does any driver that also drives something this bake did not
        key, or that is a scene object (:meth:`_keep_reason`).

        Parameters:
            to_bake: Dict of {object: BakeAnalysis} for objects being baked.
            live: Objects that still move by their drivers: the ones the bake
                skipped or did not key.
            keyed: The objects this bake keyed.

        Returns:
            ``(muted, kept)``: ``(node, prior_nodeState)`` tuples for the
            restore manifest, and ``{node: reason}`` for each driver left
            running.
        """
        live = set(live)
        keyed = list(keyed)
        keyed_long = set(self._long_names(keyed).values()) if keyed else set()
        muted: List[Tuple[str, int]] = []
        kept: Dict[str, str] = {}
        # Seeded with every live object's driver nodes, so none is muted.
        seen: Set[str] = {
            node
            for obj in live
            if obj in to_bake
            for nodes in to_bake[obj].source_nodes.values()
            for node in nodes
        }
        for obj, data in to_bake.items():
            if obj in live:
                continue
            for source_type, nodes in data.source_nodes.items():
                if source_type.startswith("inherited_visibility"):
                    continue  # ancestor curves/plugs, not driver nodes
                if source_type == "matrix":
                    # The direct matrix bake (both modes) has already
                    # disconnected this object's offsetParentMatrix, so there
                    # is nothing left to mute -- and the multMatrix may still
                    # feed OTHER consumers, which muting would freeze.
                    continue
                for node in nodes:
                    if node in seen or not cmds.objExists(node):
                        continue
                    seen.add(node)
                    reason = self._keep_reason(node, keyed_long)
                    if reason:
                        kept[node] = reason
                        continue
                    try:
                        if cmds.attributeQuery("nodeState", node=node, exists=True):
                            prior = cmds.getAttr(f"{node}.nodeState")
                            cmds.setAttr(f"{node}.nodeState", 2)  # Blocking
                            muted.append((node, int(prior)))
                    except RuntimeError as error:  # a locked nodeState
                        kept[node] = f"could not mute it ({str(error).strip()})"
        return muted, kept

    #: The bake in progress, ``(result, session)``, from the moment its manifest
    #: exists until :meth:`bake` returns: what :meth:`_roll_back` reverses when a
    #: phase raises.
    _in_flight: Optional[Tuple[BakeResult, Optional[dict]]] = None

    #: The ``progress_callback`` :meth:`bake` was given, for :meth:`_step`.
    _progress_callback: Optional[Callable[..., object]] = None

    #: The most progress reports one pass makes: each pumps the panel's
    #: events, so a pass of thousands of frames reports every
    #: ``total // _PROGRESS_REPORTS``-th step and only checks the rest.
    _PROGRESS_REPORTS: int = 100

    def _step(self, done: int, total: int, text: str) -> None:
        """A checkpoint of the bake (``ptk.CancelScope.report``): Esc, or a
        ``False`` from the caller's ``progress_callback``, stops it here, and
        :meth:`bake` rolls it back."""
        if done % max(1, total // self._PROGRESS_REPORTS):
            ptk.CancelScope.check()
        else:
            ptk.CancelScope.report(self._progress_callback, done, total, text)

    @CoreUtils.undoable(suspend_refresh=True)
    def bake(
        self,
        analysis: Optional[Dict[str, BakeAnalysis]] = None,
        time_range: Optional[Tuple[int, int]] = None,
        progress_callback: Optional[Callable[..., object]] = None,
    ) -> BakeResult:
        """Execute baking on analyzed objects.

        Transactional: each phase records what it changes in the session
        manifest BEFORE changing it, so a phase that raises is reversed from
        that manifest (:meth:`_roll_back`) and its error re-raised -- the scene
        is handed back as the bake found it, override layer or Scene Keys.
        That takes a restorable bake (the default): with ``restorable=False``
        or ``delete_inputs`` nothing is recorded to reverse, so only the
        override layer goes, and a base-layer bake stopped part-way says so,
        naming what it baked and the ways back (Ctrl+Z, a saved backup). A
        bake that keys nothing removes its own override layer.

        The viewport holds still while it runs (``suspend_refresh``): each of
        its frame changes would otherwise redraw an interactive Maya.

        Parameters:
            analysis: Pre-computed analysis. If None, runs analyze().
            time_range: Custom time range. If None, auto-detects from drivers.
            progress_callback: Called ``(current, total, message)`` at each
                step: a frame sampled or keyed, a group of channels baked, the
                curves optimized. Its ``False`` cancels the bake there, as Esc
                does in a panel's armed ``ptk.CancelScope``.

        Returns:
            BakeResult dataclass with baked, skipped, time_range, deleted,
            override_layer (None when nothing was baked), backup_path, and
            muted_drivers.

        Raises:
            ptk.OperationCancelled: The callback returned ``False``, or the
                ambient scope was canceled; after the rollback.
            Whatever a phase raised, after the rollback.
        """
        self._in_flight = None
        self._progress_callback = progress_callback
        try:
            return self._bake(analysis, time_range)
        except BaseException:
            if self._in_flight is not None:
                self._roll_back(*self._in_flight)
            raise
        finally:
            self._in_flight = None
            self._progress_callback = None

    @staticmethod
    def _roll_back(result: BakeResult, session: Optional[dict]) -> None:
        """Reverse a bake that raised part-way, from the manifest it had built.

        Every phase records its change before making it, so the session holds
        whatever ran, and :meth:`BakeSessionStore.restore_session` reverses it
        under whatever working unit is live (it re-pins the recorded conversion
        factors -- the exporter's meters made a bare layer delete a cf=100).
        Without a restorable session only the override layer is removed; on
        the base layer nothing is, and a warning names what was baked and the
        ways back.

        Never raises: the caller re-raises the bake's own error, which a
        rollback failure must not mask. A session it could not reverse is
        persisted instead, so ``SmartBake.restore('<id>')`` can finish it.
        """
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        try:
            if session is not None and session.get("restorable", True):
                restored = BakeSessionStore.restore_session(session)
                for warning in restored.warnings:
                    cmds.warning(f"SmartBake rollback: {warning}")
            elif result.override_layer:
                BakeSessionStore.remove_override_layer(
                    session or {}, layer=result.override_layer
                )
            else:  # the base layer, with nothing recorded to reverse it from
                ways = "Ctrl+Z reverts it"
                if result.backup_path:
                    ways += f", or open the backup saved before it: {result.backup_path}"
                cmds.warning(
                    "SmartBake: the bake stopped part-way and was not rolled back "
                    "-- it recorded no restorable session (restorable=False or "
                    f"delete_inputs). Baked so far: {sorted(result.baked) or 'nothing'}"
                    f"; {ways}."
                )
        except Exception as error:  # noqa: BLE001 -- never masks the bake's error
            if session is None:
                cmds.warning(f"SmartBake: rolling back a failed bake failed ({error}).")
                return
            try:
                BakeSessionStore.push(session)
            except Exception as push_error:  # noqa: BLE001 -- see above
                cmds.warning(
                    f"SmartBake: rolling back a failed bake failed ({error}), and "
                    f"its session could not be saved either ({push_error})."
                )
                return
            cmds.warning(
                f"SmartBake: rolling back a failed bake failed ({error}); its "
                f"session is saved -- finish it with "
                f"SmartBake.restore('{session['id']}')."
            )

    def _bake(
        self,
        analysis: Optional[Dict[str, BakeAnalysis]],
        time_range: Optional[Tuple[int, int]],
    ) -> BakeResult:
        """:meth:`bake`'s phases, run under its rollback."""
        if analysis is None:
            analysis = self.analyze()

        # An explicit range is honored for every object; auto resolves one per
        # object (a keyed driver's extent, one frame for a provably static
        # one) and widens the global range to cover them all.
        object_ranges: Dict[str, Tuple[int, int]] = {}
        if time_range is None:
            time_range = self.get_time_range(analysis)
            object_ranges = self.get_object_time_ranges(analysis, time_range)
            if object_ranges:
                time_range = (
                    min([time_range[0]] + [r[0] for r in object_ranges.values()]),
                    max([time_range[1]] + [r[1] for r in object_ranges.values()]),
                )

        result = BakeResult(time_range=time_range)

        # Collect objects that need baking
        to_bake = {obj: data for obj, data in analysis.items() if data.requires_bake}

        if not to_bake:
            self._account_for_unbaked(result, analysis)
            return result

        # Warn about conflicting options
        if self.use_override_layer and self.delete_inputs:
            cmds.warning(
                "SmartBake: delete_inputs is ignored when use_override_layer=True. "
                "Use mute_drivers=True instead to disable drivers without deleting."
            )

        # Save backup before any destructive operations
        result.backup_path = self._save_backup()

        # Restore-manifest session: records everything this bake changes so
        # SmartBake.restore() can reverse it (persisted on data_internal).
        from mayatk.anim_utils.smart_bake import bake_session

        session: Optional[dict] = None
        if self.restorable:
            # delete_inputs removes the driver nodes themselves — nothing to
            # reconnect afterwards, so the session is recorded but flagged
            # non-restorable (restore() then points at the backup instead).
            # mute_drivers takes precedence over delete_inputs at cleanup
            # time, so drivers survive (and the session stays restorable).
            will_delete = (
                self.delete_inputs
                and not self.use_override_layer
                and not self.mute_drivers
            )
            session = {
                "version": bake_session.BakeSessionStore.SCHEMA_VERSION,
                "id": bake_session.BakeSessionStore.new_session_id(),
                "restorable": not will_delete,
                "time_range": list(time_range),
                "override_layer": None,
                "baked_plugs": [],
                "layer_conversions": [],
                "connections": [],
                "whole_wires": [],
                "stashed_curves": [],
                "visibility": [],
                "matrix": [],
                "flatten": [],
                "ik_handles": [],
                "muted_drivers": [],
                "backup_path": result.backup_path,
            }

            # A baked chain is handed to its keys, on a layer as on the base
            # (ikBlend 0, see _hand_chains_to_their_keys): record each
            # handle's blend so restore hands it back to its solver.
            if session["restorable"]:
                seen_handles: Set[str] = set()
                for obj, data in to_bake.items():
                    for handle in data.source_nodes.get("ik", []):
                        if handle in seen_handles or not cmds.objExists(handle):
                            continue
                        seen_handles.add(handle)
                        if not cmds.attributeQuery("ikBlend", node=handle, exists=True):
                            continue
                        had_incoming = bool(
                            cmds.listConnections(
                                f"{handle}.ikBlend",
                                source=True,
                                destination=False,
                                type="animCurve",
                            )
                        )
                        session["ik_handles"].append(
                            {
                                "ref": bake_session.BakeSessionStore.node_ref(handle),
                                "ik_blend": float(cmds.getAttr(f"{handle}.ikBlend")),
                                "had_incoming": had_incoming,
                            }
                        )

        # Nothing is mutated above this line; from here on a raise is reversed
        # from `session` (bake's rollback), which every phase below writes
        # BEFORE it changes the scene.
        self._in_flight = (result, session)

        # No key can take the place of a wire into a whole translate: its numbers
        # get their own for the bake, joined again by the restore.
        whole_wires = session["whole_wires"] if session is not None else []
        numbered = {
            obj: self._split_whole_wires(data, whole_wires, result)
            for obj, data in to_bake.items()
        }
        to_bake = {obj: data for obj, data in numbered.items() if data.requires_bake}

        # Split inherited-visibility objects from standard driven channels.
        # These get their own dedicated layer and frame-by-frame sampling.
        inherited_vis_objects = {}
        remaining_to_bake = {}

        for obj, data in to_bake.items():
            if "inherited_visibility" in data.driven_channels:
                inherited_vis_objects[obj] = data
                # If the object also has other driven channels, include
                # it in the standard bake pass for those channels.
                other_channels = {
                    k: v
                    for k, v in data.driven_channels.items()
                    if k != "inherited_visibility"
                }
                if other_channels:
                    other_analysis = BakeAnalysis(object=obj)
                    other_analysis.driven_channels = other_channels
                    other_analysis.source_nodes = {
                        k: v
                        for k, v in data.source_nodes.items()
                        if not k.startswith("inherited_visibility")
                    }
                    other_analysis.already_keyed = list(data.already_keyed)
                    remaining_to_bake[obj] = other_analysis
            else:
                remaining_to_bake[obj] = data

        # Split matrix-driven objects out of the standard pass. bakeResults
        # samples the scalar t/r/s plugs, and for a matrix drive those are
        # identity -- it would write nine channels of zeros and the motion
        # would vanish the moment the matrix network was disconnected. Only an
        # explicit effective-local-matrix sample can bake these, and that
        # requires neutralizing offsetParentMatrix (see _bake_matrix_drivers).
        matrix_objects: Dict[str, BakeAnalysis] = {}
        for obj in list(remaining_to_bake):
            data = remaining_to_bake[obj]
            if "matrix" not in data.driven_channels:
                continue
            matrix_objects[obj] = data
            # The object may ALSO be constraint- or IK-driven; those channels
            # still belong in the standard bakeResults pass.
            other_channels = {
                k: v for k, v in data.driven_channels.items() if k != "matrix"
            }
            if other_channels:
                other_analysis = BakeAnalysis(object=obj)
                other_analysis.driven_channels = other_channels
                other_analysis.source_nodes = {
                    k: v for k, v in data.source_nodes.items() if k != "matrix"
                }
                other_analysis.already_keyed = list(data.already_keyed)
                remaining_to_bake[obj] = other_analysis
            else:
                del remaining_to_bake[obj]

        # A base-layer bake cannot write through a pairBlend (an object keyed
        # AND constrained): bakeResults keys the blend's INPUT-1 curve and
        # leaves the blend running, so a partial weight blends the baked values
        # with the live constraint a second time, and a channel with no input-1
        # curve is not keyed at all (measured: 2.0 off at weight 0.5; 8.0 once
        # delete_inputs removed the constraint and the blend with it). The
        # override layer bakes these exactly, so base-layer mode declines them:
        # they keep their live drivers and are reported, never corrupted.
        if not self.use_override_layer:
            for obj in list(remaining_to_bake):
                channels = remaining_to_bake[obj].all_driven_channels
                if self._fed_by_pair_blend(obj, channels):
                    del remaining_to_bake[obj]
                    result.skip(
                        obj,
                        "keyed AND constrained (a pairBlend): a base-layer bake "
                        "cannot write through one -- bake to an override layer",
                    )

        # Create override layer for standard channels (excludes visibility)
        override_layer = None
        if self.use_override_layer and remaining_to_bake:
            override_layer = self._create_override_layer()
            result.override_layer = override_layer
            if session is not None:
                # Recorded now, not at the push: the rollback deletes it.
                session["override_layer"] = bake_session.BakeSessionStore.node_ref(
                    override_layer
                )

        start, end = time_range

        from mayatk.anim_utils._anim_utils import AnimUtils

        # -----------------------------------------------------------
        # Phase 1: Bake inherited visibility via frame-by-frame sampling.
        #
        # bakeResults cannot resolve ancestor-inherited visibility; it
        # only evaluates the attribute's own value at each time.  We
        # manually sample the effective visibility (product of all
        # ancestor .visibility values) and key it on the mesh transform.
        # Keys are written on the BASE LAYER (not an override layer)
        # because FBX BakeComplexAnimation does not evaluate visibility
        # through animation-layer blend nodes.
        # -----------------------------------------------------------
        merged_vis_objects: Set[str] = set()
        if inherited_vis_objects:
            # Only record/stash for restorable sessions: restore() refuses
            # non-restorable (delete_inputs) sessions outright, so any stash
            # created for one could never be reclaimed and would leak locked
            # nodes into the scene.
            merged_vis_objects = self._bake_inherited_visibility(
                inherited_vis_objects,
                start,
                end,
                result,
                session=session if session and session["restorable"] else None,
            )

        # -----------------------------------------------------------
        # Phase 1b: Matrix drives (offsetParentMatrix).
        #
        # Baked DIRECTLY (base level) in BOTH modes. An animation layer
        # blends keyable scalars -- Maya has no matrix blend node -- so a
        # layer can never neutralize a matrix plug. And leaving the network
        # live for FBX does NOT work: FBXExportBakeComplexAnimation samples
        # the t/r/s plugs per frame but evaluates a CONNECTED
        # offsetParentMatrix only when its whole upstream translates to FBX.
        # A plain animCurve network bakes; anything constraint- or IK-driven
        # upstream (constraints are stripped on export) is sampled ONCE at
        # the export-time frame. Verified: a minimal repro shipped worldX
        # 0/0 for a live 0/25 (test_unbaked_opm_freezes_through_fbx), and
        # the production wire looms shipped 15.9 cm off exactly while their shot
        # animated. The direct bake is recorded in the session manifest and
        # reversed with the rest of the restore.
        # -----------------------------------------------------------
        flatten: Optional[dict] = None
        if matrix_objects:
            # This pass reads two matrix plugs per object per FRAME, so it
            # takes the same per-object ranges bakeResults does -- but over
            # ONE timeline pass, since the scene evaluation each frame costs
            # is shared by the whole set.
            for obj in matrix_objects:
                result.object_time_ranges.setdefault(
                    obj, object_ranges.get(obj, (start, end))
                )
            flatten = self._bake_matrix_drivers(
                matrix_objects,
                start,
                end,
                result,
                session=session if session and session["restorable"] else None,
                object_ranges=object_ranges,
            )
            # A node the flatten will move gets its whole WORLD keyed there, so
            # its t/r/s leave the standard pass; whatever else drives it (a
            # custom attribute, say) is still baked below, where it is now.
            trs = set(self.MATRIX_BAKE_CHANNELS) | {
                f"{kind}{axis}"
                for kind in ("translate", "rotate", "scale")
                for axis in ("", "X", "Y", "Z")
            }
            moving_paths = set((flatten or {}).get("paths") or ())
            if not self.use_override_layer:  # what it keyed is on this layer already
                folded = [obj for obj in matrix_objects if trs & set(result.baked.get(obj, ()))]
                moving_paths.update(cmds.ls(folded, long=True) if folded else ())
            for obj in list(remaining_to_bake) if moving_paths else []:
                if (cmds.ls(obj, long=True) or [obj])[0] not in moving_paths:
                    continue
                data = remaining_to_bake[obj]
                data.driven_channels = {
                    kind: kept
                    for kind, channels in data.driven_channels.items()
                    for kept in [[ch for ch in channels if ch not in trs]]
                    if kept
                }
                if not data.driven_channels:
                    del remaining_to_bake[obj]

        # -----------------------------------------------------------
        # Phase 2: Standard channel bake via bakeResults.
        # -----------------------------------------------------------

        # Bake each object with its specific channels over its own range:
        # one bakeResults per (channels, range) group. Merging groups buys
        # nothing (measured 0.99x: the cost is per frame evaluated, not per
        # timeline pass), so the groups only exist to hand each object the
        # narrowest range it needs.
        grouped_by_channels = collections.defaultdict(
            list
        )  # (tuple(channels), (start, end), simulate) -> list[objects]

        # A solver writes an IK chain's rotations with no wire to follow, and
        # bakeResults keys such a plug only in a simulation bake (measured: 0
        # channels without it), so a chain joint's group simulates.
        solved: Dict[str, Set[str]] = {
            obj: set(data.driven_channels["ik"])
            for obj, data in remaining_to_bake.items()
            if data.driven_channels.get("ik")
        }

        for obj, data in remaining_to_bake.items():
            channels = data.all_driven_channels
            if not channels:
                result.skip(obj, "no driven channel left to bake", declined=False)
                continue

            # SmartBake logic: explicit channel lists derived from analysis
            obj_range = object_ranges.get(obj, (start, end))
            result.object_time_ranges[obj] = obj_range
            grouped_by_channels[
                (tuple(sorted(channels)), obj_range, obj in solved)
            ].append(obj)

        # Base-layer mode is destructive: bakeResults converts SDK curves in
        # place (the original animCurveU node is DELETED and replaced by a
        # same-named animCurveT) and disconnects driver networks.  Before
        # baking, snapshot each plug's incoming connections and stash a
        # locked duplicate of every animCurve feeding it (directly or
        # through passthrough nodes) so restore can rebuild the network.
        # Layer mode keeps the original connections live under the layer's
        # blend node, so there is nothing to reconnect — but DELETING that layer
        # makes Maya rebuild the direct link itself and re-derive any implicit
        # unitConversion from the working unit in force at that moment. The
        # exporter's is meters while the scene authored them in centimeters, so
        # record each plug's factor for restore_session to re-pin (this is what
        # scaled the wire-loom auto-bend channels by 100).
        if session is not None and session["restorable"] and self.use_override_layer:
            for obj, data in remaining_to_bake.items():
                if not data.all_driven_channels:
                    continue
                session["layer_conversions"].append(
                    bake_session.BakeSessionStore.snapshot_conversions(
                        obj, data.all_driven_channels
                    )
                )

        math_outputs: List[str] = []
        if (
            session is not None
            and session["restorable"]
            and not self.use_override_layer
        ):
            stashed_curve_nodes: Set[str] = set()
            for obj, data in remaining_to_bake.items():
                channels = data.all_driven_channels
                if not channels:
                    continue
                session["baked_plugs"].append(
                    {
                        "ref": bake_session.BakeSessionStore.node_ref(obj),
                        "channels": channels,
                    }
                )
                for channel in channels:
                    plug = f"{obj}.{channel}"
                    wires = bake_session.BakeSessionStore.snapshot_connections(plug)
                    session["connections"].extend(wires)
                    held = [self._math_output(f"{src['name']}.{src['attr']}") for src, _ in wires]
                    math_outputs.extend(filter(None, held))
                    if any(held):  # what feeds it is left as it is, its curves too
                        continue
                    for curve in bake_session.BakeSessionStore.collect_upstream_curves(
                        plug, self.PASSTHROUGH_TYPES
                    ):
                        if curve not in stashed_curve_nodes:
                            stashed_curve_nodes.add(curve)
                            session["stashed_curves"].append(
                                bake_session.BakeSessionStore.stash_curve(curve)
                            )

        # Layer mode samples every channel it can in ONE timeline pass BEFORE
        # anything below touches the layer (see _sample_layer_channels); only
        # what that pass declines still goes through bakeResults, and the
        # sampled keys are written after it (see _write_layer_samples).
        layer_rows: List[list] = []
        sampled: Dict[str, List[str]] = {}
        if self.use_override_layer and override_layer and self.SAMPLE_LAYER_BAKE:
            layer_rows, grouped_by_channels, sampled = self._sample_layer_channels(
                grouped_by_channels, solved
            )

        # bakeResults deletes an expression or a math node whose every output it
        # bakes: on the base layer each is held through it (_hold_expressions).
        holder, held = None, []
        try:
            if not self.use_override_layer:
                holder = self._hold_expressions(remaining_to_bake, math_outputs)
            batches = list(grouped_by_channels.items())
            for k, ((channels, obj_range, simulate), objects) in enumerate(batches):
                self._step(k, len(batches), f"Baking {len(objects)} object(s)")
                try:
                    dest_layer = None
                    if self.use_override_layer and override_layer:
                        dest_layer = override_layer

                    # Using the unified bake command
                    baked = AnimUtils.bake(
                        objects,
                        attributes=list(channels),
                        time_range=obj_range,
                        sample_by=self.sample_by,
                        preserve_outside_keys=self.preserve_outside_keys,
                        simulation=simulate,
                        destination_layer=dest_layer,
                        remove_baked_attr_from_layer=False,
                        bake_on_override_layer=False,
                        sparse_anim_curve_bake=False,
                        minimize_rotation=True,
                        # A chain stays live for every group that samples it, and
                        # is handed to its keys once all are baked (it changes
                        # nothing else: a wired plug's curve replaces its input
                        # either way, measured).
                        disable_implicit_control=not simulate,
                        control_points=False,
                        shape=False,
                        # The analysis already found the driven channels.
                        only_keyed=False,
                    )

                    if baked:
                        for obj in objects:
                            # Merge, don't assign: the inherited-visibility pass
                            # may already have recorded ["v"] for this object.
                            prior = result.baked.get(obj, [])
                            result.baked[obj] = sorted(set(prior) | set(channels))
                    else:
                        for obj in objects:
                            result.skip(obj, "bakeResults keyed nothing")

                except Exception as e:
                    for obj in objects:
                        result.skip(obj, f"bakeResults failed ({e})")
                    cmds.warning(f"SmartBake: Failed to batch bake {channels}: {e}")
        finally:
            held = self._release_or_warn(holder)

        if sampled:
            # Reported from what the write KEYED, not from what was sampled: a
            # plug the layer refuses only warns there. An object missing any of
            # its keys is skipped whole, as a failed bakeResults group above is.
            refused = {row[0] for row in layer_rows}
            if layer_rows:
                refused -= self._write_layer_samples(layer_rows, override_layer)
            for obj, channels in sampled.items():
                if not channels:
                    if obj not in result.baked:  # its visibility may be
                        result.skip(obj, "none of its channels has an input to key")
                    continue
                if any(f"{obj}.{channel}" in refused for channel in channels):
                    result.skip(obj, "the override layer refused some of its keys")
                    continue
                prior = result.baked.get(obj, [])
                result.baked[obj] = sorted(set(prior) | set(channels))

        if solved:
            self._hand_chains_to_their_keys(result, remaining_to_bake, solved)

        # Handle driver node cleanup after all baking is complete. A node the
        # flatten will move counts as keyed: its world is, once it moves.
        moving_paths = (flatten or {}).get("paths") or set()
        moving = {
            obj
            for obj in to_bake
            if moving_paths and (cmds.ls(obj, long=True) or [obj])[0] in moving_paths
        }
        keyed = set(result.baked) | moving
        if result.baked or moving:
            if self.mute_drivers:
                # Mute drivers (set nodeState=2) - keeps them recoverable. Only
                # a keyed object's: a skipped one moves by its drivers alone.
                skipped = set(result.skipped)
                muted_with_states, result.kept_drivers = self._mute_driver_nodes(
                    to_bake,
                    live=[o for o in to_bake if o in skipped or o not in keyed],
                    keyed=keyed,
                )
                result.muted_drivers = [node for node, _ in muted_with_states]
                if session is not None:
                    session["muted_drivers"] = [
                        {
                            "ref": bake_session.BakeSessionStore.node_ref(node),
                            "prior_state": prior,
                        }
                        for node, prior in muted_with_states
                    ]
            elif self.delete_inputs and not self.use_override_layer:
                # Delete drivers (destructive).
                # IMPORTANT: bakeResults converts SDK curves (animCurveU*)
                # in-place to time-based curves (animCurveT*), reusing the
                # same node.  We must NOT delete nodes that are now the
                # baked result.  Check the current nodeType before deleting.
                # A driver that also drives what this bake did not key, or
                # that is a scene object, stays (_keep_reason).
                keyed_long = set(self._long_names(list(keyed)).values())
                checked: Set[str] = set()
                for obj, data in to_bake.items():
                    if obj not in keyed:
                        continue
                    for source_type, nodes in data.source_nodes.items():
                        # Ancestor vis curves/plugs are NOT driver inputs to
                        # this object — the parent's own animation was never
                        # baked away and must survive.
                        if source_type.startswith("inherited_visibility"):
                            continue
                        # The matrix bake already disconnected
                        # offsetParentMatrix; the multMatrix may still feed
                        # other consumers, so leave the network standing.
                        if source_type == "matrix":
                            continue
                        for node in nodes:
                            if node in checked or not cmds.objExists(node):
                                continue
                            checked.add(node)
                            # Skip SDK curves that bakeResults converted
                            # in-place from animCurveU* to animCurveT*.
                            if source_type == "driven_key":
                                node_type = cmds.nodeType(node)
                                if node_type.startswith("animCurveT"):
                                    # bakeResults converted this SDK
                                    # curve — it's now the baked result.
                                    continue
                            reason = self._keep_reason(node, keyed_long)
                            if reason:
                                result.kept_drivers[node] = reason
                                continue
                            try:
                                cmds.delete(node)
                                result.deleted.append(node)
                            except RuntimeError as error:  # locked, referenced
                                result.kept_drivers[node] = (
                                    f"could not delete it ({str(error).strip()})"
                                )
            elif not self.use_override_layer:
                # Base layer, nothing muted or deleted: an expression the bake
                # took every output of is kept (_hold_expressions), muted.
                spent, kept = self._mute_spent_expressions(held)
                result.muted_drivers = [node for node, _ in spent]
                result.kept_drivers.update(kept)
                if session is not None:
                    session["muted_drivers"] = [
                        {
                            "ref": bake_session.BakeSessionStore.node_ref(node),
                            "prior_state": prior,
                        }
                        for node, prior in spent
                    ]

        # Optimize keys if requested -- on every curve this bake wrote, read
        # plug by plug from the channels it baked, never the whole object:
        # that would let optimize_keys delete pre-existing curves (e.g.
        # stepped keys the user placed manually) that happen to be
        # constant-valued.
        if self._optimize_kwargs and result.baked:
            optimizing = self._baked_curves(
                result.baked, override_layer, skip_visibility=merged_vis_objects
            )
            baked_curves = sorted(set().union(*optimizing.values()))
            if baked_curves:
                # The callback is not handed on: optimize_keys ignores its
                # False, and a cancel the bar consumed there would be reported
                # for a bake that went on to finish.
                self._step(0, 1, f"Optimizing {len(baked_curves)} baked curve(s)")
                AnimUtils.optimize_keys(
                    baked_curves,
                    recursive=False,
                    quiet=True,
                    **self._optimize_kwargs,
                )
            result.optimized = list(optimizing)

        # The flatten moves its nodes LAST, once every pass above has run on
        # the hierarchy it analyzed (see _prepare_flatten); the result's
        # per-object paths follow the moves.
        moved = self._apply_flatten(
            flatten, result, session if session and session["restorable"] else None
        )

        # Persist the restore manifest — only when the bake actually
        # changed something worth reversing.
        baked_anything = bool(result.baked or result.visibility_curves)
        if session is not None:
            if baked_anything:
                if not (override_layer and cmds.objExists(override_layer)):
                    session["override_layer"] = None  # recorded at creation; gone
                bake_session.BakeSessionStore.push(session)
                result.session_id = session["id"]
                result.restorable = bool(session["restorable"])
            else:
                # Bake was a no-op — discard any stashes created for it.
                for record in session["stashed_curves"]:
                    bake_session.BakeSessionStore.discard_stash(record)
                for entry in session["visibility"]:
                    if entry.get("stash"):
                        bake_session.BakeSessionStore.discard_stash(entry["stash"])
        if override_layer and not baked_anything:
            # A bake that keyed nothing leaves no layer: the calls that failed
            # may have wired plugs into it, and a caller holding only its name
            # could delete it only under its own working unit -- the exporter's
            # meters rebuilt the auto-bend link at cf=100. The recorded factors
            # are re-pinned here instead.
            bake_session.BakeSessionStore.remove_override_layer(
                session or {}, layer=override_layer
            )
            result.override_layer = None
        if not baked_anything:  # after the layer goes: that wires the numbers again
            for wire in whole_wires:
                bake_session.BakeSessionStore.join_whole_wire(*wire)

        # An object can be skipped by more than one phase — report it once.
        self._account_for_unbaked(
            result, {self._repath(obj, moved): data for obj, data in analysis.items()}
        )
        result.skipped = ptk.remove_duplicates(result.skipped)

        return result

    @staticmethod
    def _split_whole_wires(
        data: BakeAnalysis, wires: List[list], result: BakeResult
    ) -> BakeAnalysis:
        """*data* with each channel wired as a whole (``t``) given as its numbers
        (``tx``, ``ty``, ``tz``), each with a wire of its own now; *wires* gets what
        was cut (:meth:`BakeSessionStore.split_whole_wire`). One that cannot be cut
        is left out, and *result* told: the object's other channels still bake."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        split = {
            channel: BakeSessionStore.split_whole_wire(f"{data.object}.{channel}", wires)
            for channel in data.all_driven_channels
        }
        stuck = sorted(channel for channel, names in split.items() if names is None)
        if stuck:
            result.skip(
                data.object,
                f"{', '.join(stuck)} wired as a whole and cannot be split "
                "(is a number of it locked, or the object referenced?)",
            )
        if not stuck and not any(split.values()):
            return data
        driven = {
            kind: [name for ch in channels if ch not in stuck for name in split[ch] or [ch]]
            for kind, channels in data.driven_channels.items()
        }
        return replace(data, driven_channels={k: names for k, names in driven.items() if names})

    @staticmethod
    def _account_for_unbaked(
        result: BakeResult, analysis: Dict[str, BakeAnalysis]
    ) -> None:
        """Skip, with a reason, every analyzed object no phase baked or skipped.

        ``analysis`` also carries objects that need NO bake (their channels are
        keyed or undriven); when anything else did bake they used to leave in
        neither list, which is how a misclassified keyed-and-constrained object
        stayed invisible (backlog 2026-09-15). An object due a bake that no
        phase accounted for is named as such rather than dropped.
        """
        for obj, data in analysis.items():
            if obj in result.baked or obj in result.skip_reasons:
                continue
            if data.requires_bake:
                result.skip(obj, "due a bake, but no phase keyed it")
            elif data.already_keyed:
                result.skip(
                    obj, "nothing to bake: its channels are keyed", declined=False
                )
            else:
                result.skip(obj, "nothing to bake: no driven channel", declined=False)

    def execute(
        self, progress_callback: Optional[Callable[..., object]] = None
    ) -> BakeResult:
        """High-level entry point: analyze and bake in one call.

        Parameters:
            progress_callback: Hears the bake's steps (see :meth:`bake`).

        Returns:
            BakeResult dataclass with bake operation results.
        """
        analysis = self.analyze()
        return self.bake(analysis, progress_callback=progress_callback)

    # -------------------------------------------------------------------------
    # Restore
    # -------------------------------------------------------------------------

    @classmethod
    def list_sessions(cls) -> List[str]:
        """Return ids of restorable bake sessions recorded in this scene,
        oldest first."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        return BakeSessionStore.list_ids()

    @classmethod
    @CoreUtils.undoable
    def restore(cls, session_id: Optional[str] = None) -> "RestoreResult":
        """Reverse a bake session recorded by ``bake(restorable=True)``.

        Restores from the manifest persisted on the ``data_internal`` node,
        so this works in a later Maya session after scene save/reopen:

        - Deletes the override animation layer (drivers resume).
        - Unmutes drivers to their recorded nodeState values.
        - Re-enables IK handles: puts back each ``ikBlend`` the bake set to 0
          to hand a chain to its keys (:meth:`_hand_chains_to_their_keys`, on
          a layer too).
        - Restores visibility: deletes baked curves, reconnects the stashed
          original curve or resets the recorded static value.
        - Base-layer bakes: deletes the baked curves and rebuilds the driver
          network — reconnects recorded constraint/expression/motion-path
          plugs and unstashes SDK / blended key curves.

        Known limitation: if bake deleted an intermediate blend node (e.g. a
        pairBlend), its wiring cannot be rebuilt — the stashed curve is
        reconnected directly to the channel where possible and a warning is
        reported. Restore never raises on missing nodes; per-item issues are
        collected in ``RestoreResult.warnings``.

        Parameters:
            session_id: Session to restore. None (default) restores the most
                recent session (LIFO). The session is removed from the
                manifest either way — including non-restorable
                (delete_inputs) sessions, so older sessions stay reachable.

        Returns:
            RestoreResult with success flag, per-category restore lists, and
            warnings. ``success=False`` means the session was missing or
            recorded as non-restorable.
        """
        from mayatk.anim_utils.smart_bake.bake_session import (
            BakeSessionStore,
            RestoreResult,
        )

        session = BakeSessionStore.peek(session_id)
        if session is None:
            result = RestoreResult(session_id=session_id)
            result.warnings.append(
                "No bake session found to restore."
                if session_id is None
                else f"Bake session '{session_id}' not found."
            )
            cmds.warning(f"SmartBake: {result.warnings[0]}")
            return result

        result = BakeSessionStore.restore_session(session)
        # Pop only after the restore pass completes — an unexpected failure
        # mid-restore leaves the session in place so it can be retried, and a
        # session this mayatk cannot read (a newer schema) stays for one that
        # can: nothing of it was touched.
        if not result.refused:
            BakeSessionStore.pop(session.get("id"))
        for warning in result.warnings:
            cmds.warning(f"SmartBake restore: {warning}")
        return result

    @classmethod
    def restore_matrix_wiring(cls, session_id: Optional[str] = None) -> "RestoreResult":
        """Restore ONLY the matrix (offsetParentMatrix) bakes of a session.

        The keep-bake consumer: the scene exporter's "Scene Keys (In Place)"
        mode keeps the override layer and every scalar bake -- but baked
        matrix channels cannot stay. Their keys were written in whatever
        parent space the flatten task staged, and the deferred flatten
        restore reinstates the original offsetParentMatrix wiring, which
        would then compose ON TOP of the baked keys (a double transform).
        This hands exactly those channels back to their live drivers:
        deletes the baked t/r/s curves, unstashes what the channels held,
        and reconnects the recorded matrix source and driver plugs.

        The session manifest is left in place (not popped) and unmodified: a
        later full :meth:`restore` re-applies these sections harmlessly --
        curve deletion is a no-op, an already-made connection is skipped,
        and a since-deleted matrix source only logs a warning while the
        plug keeps the wiring the flatten restore gave it.

        Parameters:
            session_id: Session to slice. None restores from the most recent.

        Returns:
            RestoreResult for the slice; ``success=False`` when the session
            was missing or recorded as non-restorable.
        """
        from mayatk.anim_utils.smart_bake.bake_session import (
            BakeSessionStore,
            RestoreResult,
        )

        session = BakeSessionStore.peek(session_id)
        if session is None:
            result = RestoreResult(session_id=session_id)
            result.warnings.append(
                "No bake session found to restore."
                if session_id is None
                else f"Bake session '{session_id}' not found."
            )
            cmds.warning(f"SmartBake: {result.warnings[0]}")
            return result

        result = BakeSessionStore.restore_session(
            {
                "version": session.get("version"),
                "id": session.get("id"),
                "restorable": session.get("restorable", True),
                "matrix": session.get("matrix", []),
                "connections": session.get("connections", []),
            }
        )
        for warning in result.warnings:
            cmds.warning(f"SmartBake matrix-wiring restore: {warning}")
        return result

    #: Per element: an ``offsetParentMatrix`` this close to identity places
    #: nothing a consumer could see, so a write has nothing to fold.
    OFFSET_TOLERANCE: float = 1e-6

    @classmethod
    def fold_offsets(
        cls,
        objects: List[str],
        bake_range: Optional[Tuple[float, float]] = None,
    ) -> Tuple[BakeResult, Callable[[], List[str]]]:
        """Put each node among *objects* where an FBX write would not, for
        that write only: a non-identity ``offsetParentMatrix`` folded into the
        node's own t/r/s, and a node that ignores its parent re-anchored
        under it.

        **Offsets.** The FBX plug-in writes a node's TRS and never its
        offset; only a baking write folds the matrix in. Measured on Maya
        2025 / FBX 2020.3.6: a static translate-3 offset shipped at world 0
        and a keyed prop under a driven-locator rig 3.3 units off, both exact
        through a baking write -- which also turns a static offset node into
        nine channels keyed on every frame. So for a write that does not bake
        (*bake_range* None) this is the matrix pass
        (:meth:`_bake_matrix_drivers`) in its *fold* mode, and nothing more:

        - nothing drives the node's t/r/s or its offset: the local at the
          current frame lands as plain channel values, no key -- a static
          prop stays static;
        - keyed (or layered) t/r/s: per frame over the extent of the curves
          behind them, each re-keyed on every frame of it;
        - a driven offset (a matrix network): per frame over its drivers'
          range, as the bake's matrix pass samples it.

        **Inheritance.** FBX has no "do not inherit", and the writer ships a
        node with ``inheritsTransform`` off as though it inherited -- a
        baking write keys its WORLD as its local, a plain one its TRS alone
        -- so it lands its parent's world away. Measured 2026-10-17 through
        the hand-offs' shared write: a pinned, locked cube under a keyed
        module 121.6 cm off baked and 98.7 plain, and folding its TRS x
        offset -- its world -- still shipped it 121.6 off. In either kind of
        write, each such node under a parent off the origin
        (:meth:`WorldFitBake.non_inheriting`) is keyed relative to that
        parent with inheritance on, in place, its locked plugs unlocked for
        the write (:meth:`_anchor_to_parents`): over *bake_range* when the
        write bakes, else over the curves behind it and its ancestors and
        its offset's drivers -- and as plain values, no key, when every
        sample is one pose. ``result.flattened`` names them, each to itself.

        A fold that cannot be exact -- a locked t/r/s channel under an
        offset, a sheared local (an offset's, or a re-anchor's under a
        non-uniformly scaled parent), a result that misses the node's world
        -- is reported in ``result.declined`` (``"matrix: ..."`` or
        ``"inheritance: ..."``) for the caller to warn about, the node left as
        it was. The record lives in memory only (never on ``data_internal``)
        and *restore* reverses it: every matrix, key, offset, lock and
        inheritance flag comes back, and a stash registry the fold had to
        create goes with it.

        Parameters:
            objects: Transforms to consider -- each one, not its subtree.
            bake_range: The ``(start, end)`` a baking write bakes over: the
                plug-in folds every offset itself, so only the nodes that
                ignore their parent are re-anchored, keyed over it. None for a
                write that does not bake.

        Returns:
            ``(result, restore)``: ``result.baked`` names every folded node;
            ``restore()`` reverses the fold and returns its warnings.
        """
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore
        from mayatk.anim_utils.world_fit_bake import WorldFitBake
        from mayatk.xform_utils.matrices import Matrices

        result = BakeResult()
        seen: Set[str] = set()
        nodes: List[str] = []
        for node in cmds.ls(objects or [], type="transform", long=True) or []:
            uuid = (cmds.ls(node, uuid=True) or [node])[0]
            if uuid in seen:  # an instanced transform: one node, many paths
                continue
            seen.add(uuid)
            nodes.append(node)
        loose = [
            node
            for node in nodes
            if not cmds.getAttr(f"{node}.inheritsTransform")
            and cmds.listRelatives(node, parent=True)
        ]
        offsets = [
            node
            for node in ([] if bake_range else nodes)
            if not Matrices.is_identity(
                Matrices.to_mmatrix(Matrices.get_matrix(node, "offsetParentMatrix")),
                cls.OFFSET_TOLERANCE,
            )
        ]
        if not loose and not offsets:
            return result, lambda: []

        frame = cmds.currentTime(query=True)
        now = int(round(frame))
        drives = sorted(
            node
            for node in set(offsets) | (set() if bake_range else set(loose))
            if cmds.listConnections(
                f"{node}.offsetParentMatrix", source=True, destination=False
            )
        )
        drive_ranges: Dict[str, Tuple[int, int]] = {}
        if drives:
            reader = cls(objects=drives, use_override_layer=False)
            analysis = {
                obj: data
                for obj, data in reader.analyze().items()
                if "matrix" in data.driven_channels
            }
            if analysis:
                drive_ranges = reader.get_object_time_ranges(
                    analysis, reader.get_time_range(analysis)
                )

        anchors: Dict[str, str] = {}
        frames: List[int] = []
        if loose:
            if bake_range:
                low = int(math.floor(bake_range[0]))
                high = int(math.ceil(bake_range[1]))
            else:
                # What a plain write ships of the motion around it: the curves
                # behind the node and every ancestor, and the drives.
                held: Dict[str, Optional[Tuple[int, int]]] = {}
                spans = []
                for node in loose:
                    parts = node.split("|")
                    for depth in range(2, len(parts) + 1):
                        path = "|".join(parts[:depth])
                        if path not in held:
                            held[path] = cls._channel_key_span(path)
                        spans += [held[path], drive_ranges.get(path)]
                spans = [span for span in spans if span and span[0] != span[1]]
                low = min((s[0] for s in spans), default=now)
                high = max((s[1] for s in spans), default=now)
            frames = list(range(low, high + 1))
            anchors = WorldFitBake.non_inheriting(loose, frames)
        candidates = [node for node in offsets if node not in anchors]
        if not anchors and not candidates:
            return result, lambda: []

        records: List[dict] = []  # the re-anchors' (WorldFitBake.restore)
        session: Optional[dict] = None  # the offsets' (BakeSessionStore)
        registries = cls._stash_registries()
        worlds = {
            node: cmds.getAttr(f"{node}.worldMatrix[0]")
            for node in list(anchors) + candidates
        }

        def restore() -> List[str]:
            warnings: List[str] = []
            if session is not None:
                warnings += BakeSessionStore.restore_session(session).warnings
                for node in cls._stash_registries() - registries:
                    if not cmds.listConnections(node, source=True, destination=False):
                        try:
                            cmds.lockNode(node, lock=False, lockName=False)
                            cmds.delete(node)
                        except RuntimeError:
                            pass  # an empty registry costs nothing
            _, errors = WorldFitBake.restore(records)
            return warnings + list(errors)

        try:
            if anchors:
                cls._anchor_to_parents(anchors, frames, result, records)
            if candidates:
                ranges: Dict[str, Tuple[int, int]] = {}
                static: Set[str] = set()
                for node in candidates:
                    own = cls._channel_key_span(node)
                    spans = [own, drive_ranges.get(node)]
                    spans = [span for span in spans if span and span[0] != span[1]]
                    if spans:
                        ranges[node] = (
                            min(s[0] for s in spans),
                            max(s[1] for s in spans),
                        )
                    elif own:
                        # Keyed once: a plain value under the curve lasts only
                        # to the next evaluation, so the curve takes the fold
                        # (one key, at the frame a static fold samples).
                        ranges[node] = (now, now)
                    else:
                        ranges[node] = (now, now)
                        static.add(node)
                start = min(span[0] for span in ranges.values())
                end = max(span[1] for span in ranges.values())
                session = {
                    "version": BakeSessionStore.SCHEMA_VERSION,
                    "id": BakeSessionStore.new_session_id(),
                    "restorable": True,
                    "time_range": [start, end],
                    "override_layer": None,
                    "baked_plugs": [],
                    "layer_conversions": [],
                    "connections": [],
                    "stashed_curves": [],
                    "visibility": [],
                    "matrix": [],
                    "flatten": [],
                    "ik_handles": [],
                    "muted_drivers": [],
                    "backup_path": None,
                }
                cls(objects=candidates, use_override_layer=False)._bake_matrix_drivers(
                    {node: BakeAnalysis(object=node) for node in candidates},
                    start,
                    end,
                    result,
                    session=session,
                    object_ranges=ranges,
                    fold=True,
                    static=static,
                )
        except BaseException:
            restore()
            raise
        for node in list(result.baked):
            anchored = node in result.flattened
            if anchored and now not in frames:
                continue  # keyed over the write's range; the scene's frame is not
            after = cmds.getAttr(f"{node}.worldMatrix[0]")
            if max(abs(a - b) for a, b in zip(worlds[node], after)) > 1e-4:
                result.skip(
                    node,
                    f"{'inheritance' if anchored else 'matrix'}: the fold misses "
                    f"its world at frame {now}",
                )
        return result, restore

    #: Per channel: samples of a re-anchored node this close together are one
    #: pose, written as plain values rather than keys.
    STATIC_TOLERANCE: float = 1e-9

    @classmethod
    def _anchor_to_parents(
        cls,
        anchors: Dict[str, str],
        frames: List[int],
        result: BakeResult,
        records: List[dict],
    ) -> None:
        """Key each of *anchors* (``{node: parent}``) relative to its parent,
        inheriting -- the re-anchor half of :meth:`fold_offsets`.

        :meth:`WorldFitBake.prepare` samples every node over *frames* from the
        untouched scene and :meth:`WorldFitBake.apply` keys them without a
        reparent (inheritance on, offset at identity, locked plugs unlocked:
        all recorded). A node whose samples are all one pose takes plain
        values, no key; one whose local under its parent shears (a
        non-uniformly scaled parent) is declined untouched. *records* gets
        each restore record as it is made, so a raise part-way leaves every
        node done so far reversible.
        """
        from mayatk.anim_utils.world_fit_bake import WorldFitBake

        plan = [
            (node, (cmds.ls(node, uuid=True) or [None])[0], parent, False)
            for node, parent in sorted(
                anchors.items(), key=lambda item: item[0].count("|")
            )
        ]
        prepared = WorldFitBake.prepare(plan, frames, max_residual=cls.SHEAR_TOLERANCE)
        for path, residual in prepared["unfit"]:
            result.skip(
                path,
                f"inheritance: its local under its parent shears ({residual:.3g}); "
                "no t/r/s holds it",
            )
        static: Set[str] = set()
        for path, _, target, _ in prepared["plan"]:
            rows = prepared["samples"][(path, target)]
            if all(
                abs(a - b) <= cls.STATIC_TOLERANCE
                for row in rows
                for a, b in zip(row, rows[0])
            ):
                static.add(path)
        outcome = WorldFitBake.apply(prepared, records, static=static)
        for path, reason in outcome["failed"]:
            result.skip(path, f"inheritance: the re-anchor failed ({reason})")
        for warning in outcome["warnings"]:
            cmds.warning(f"SmartBake: {warning}")
        for path, _, _ in outcome["baked"]:
            result.baked[path] = list(cls.MATRIX_BAKE_CHANNELS)
            result.flattened[path] = path

    @classmethod
    def _channel_key_span(cls, node: str) -> Optional[Tuple[int, int]]:
        """The frames the time curves behind *node*'s t/r/s span, or None.

        Walks through what sits between a channel and its curves -- an
        animation layer's blend, a pairBlend, a unit conversion -- so a
        layered channel (a Smart Bake override) reads its layers' extent. A
        channel only a constraint or expression drives has none: an FBX write
        that does not bake ships its value at the write frame.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        plugs = [f"{node}.{channel}" for channel in cls.MATRIX_BAKE_CHANNELS]
        plugs += [f"{node}.{compound}" for compound in ("translate", "rotate", "scale")]
        sources = set()
        for plug in plugs:
            sources.update(
                cmds.listConnections(plug, source=True, destination=False) or []
            )
        if not sources:
            return None
        history = cmds.listHistory(list(sources), pruneDagObjects=True) or []
        curves = cmds.ls(history, type=list(AnimUtils.TIME_CURVE_TYPES)) or []
        times: List[float] = []
        for curve in curves:
            keyed = cmds.keyframe(curve, query=True, timeChange=True) or []
            if keyed:
                times.extend((min(keyed), max(keyed)))
        if not times:
            return None
        return math.floor(min(times)), math.ceil(max(times))

    @staticmethod
    def _stash_registries() -> Set[str]:
        """The stash registry nodes in the scene (``BakeSessionStore``)."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        return {
            node
            for node in cmds.ls(f"{BakeSessionStore.REGISTRY_NODE}*", type="network")
            or []
            if cmds.attributeQuery(
                BakeSessionStore._REGISTRY_MARKER, node=node, exists=True
            )
        }

    @classmethod
    @contextmanager
    def session(cls, **kwargs):
        """Context manager: bake on enter, restore on exit.

        The scene is returned to its pre-bake state even if the body raises —
        made for export workflows::

            with SmartBake.session(objects=meshes) as result:
                export_fbx(...)
            # layer deleted, drivers unmuted, IK re-enabled

        Parameters:
            **kwargs: Forwarded to SmartBake.__init__ (restorable is forced
                True — the exit restore depends on the manifest).

        Yields:
            BakeResult from the enter-time bake.
        """
        kwargs["restorable"] = True
        result = cls(**kwargs).execute()
        try:
            yield result
        finally:
            if result.session_id:
                cls.restore(result.session_id)

    @classmethod
    def run(cls, **kwargs) -> BakeResult:
        """Class method for quick smart baking without explicit instantiation.

        Parameters:
            **kwargs: Forwarded to SmartBake.__init__:
                - objects: Objects to analyze/bake (default: all transforms/joints)
                - sample_by: Keyframe sample interval (default: 1)
                - preserve_outside_keys: Keep keys outside range (default: True)
                - delete_inputs: Delete driver nodes after bake (default: False)
                - optimize_keys: Optimization level for the baked output —
                  an AnimUtils.OPTIMIZE_LEVELS key, True for the default
                  level, falsy for OFF (default: False)
                - bake_blend_shapes: Bake driven blend shape weights (default: True)
                - use_override_layer: Bake to override layer (default: True)
                - mute_drivers: Mute drivers instead of deleting (default: False)
                - backup_file: Save backup before baking (default: None = auto)
                - restorable: Record a restore-manifest session (default: True)

        Returns:
            BakeResult dataclass with bake operation results.

        Example:
            >>> result = SmartBake.run()
            >>> result = SmartBake.run(objects=["pCube1"], delete_inputs=True)
            >>> # Non-destructive bake to layer with backup:
            >>> result = SmartBake.run(use_override_layer=True, backup_file=True)
            >>> if result.success:
            ...     print(f"Baked {result.baked_count} objects")
            ...     if result.override_layer:
            ...         print(f"Baked to layer: {result.override_layer}")
        """
        return cls(**kwargs).execute()


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass
