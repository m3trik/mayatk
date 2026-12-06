# !/usr/bin/python
# coding=utf-8
import re
from typing import Dict, List, Optional, Sequence, Tuple
import pythontk as ptk

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None  # type: ignore[assignment]

from mayatk.node_utils.attributes._attributes import Attributes
from mayatk.mat_utils.render_opacity.channels import (
    CHANNELS,
    OPACITY,
    HIGHLIGHT,
    PRESENCE,
    ChannelSpec,
)


class OpacityAttributeMode(ptk.LoggingMixin):
    """
    Implements the 'attribute' mode for the render-effect channels.

    This mode adds a custom keyable float per channel (``opacity``,
    ``highlight``, ...) to each object's transform, from the channel's
    ``Attributes`` YAML preset. Recommended for per-object control in Game
    Engines. Every method takes the channel as a :class:`ChannelSpec` or its
    name and defaults to ``opacity``, which is what the class was written for.

    Visibility is managed through **direct keyframe mirroring** rather than
    a condition-node driver, and only for the channel that *drives presence*
    (``opacity``).  When it is keyed (either manually or via the behavior
    system), a matching visibility keyframe is set at the same time.  This
    produces real animation curves on both channels that FBX can export and
    game engines can read natively.

    The behavior system in ``shots.behaviors`` performs this mirroring
    automatically: when a template targets ``visibility`` and the object
    has an ``opacity`` attribute, the behavior keys ``opacity`` and mirrors
    the value to ``visibility`` at the same time.
    """

    ATTR_NAME = OPACITY.name
    #: Every render-effect channel (``{name: ChannelSpec}``), and the one whose
    #: keys a visibility key mirrors: what a caller outside this package reads
    #: through the class rather than the ``channels`` module.
    CHANNELS = CHANNELS
    PRESENCE = PRESENCE
    """The presence channel's attribute name (kept for its callers)."""

    _VIS_DRIVER_RE = re.compile(r"_VisDriver\d*$")
    """Matches legacy condition node names including Maya auto-incremented variants."""

    # ------------------------------------------------------------------
    # Create / remove
    # ------------------------------------------------------------------

    @classmethod
    def create(cls, objects, spec: ChannelSpec = OPACITY) -> Dict[str, Dict]:
        """Add the channel's attribute(s) on each transform (no keyframes).

        No condition-node driver is created.  Visibility mirroring is
        handled by the behavior system or by calling
        :meth:`sync_visibility_from_opacity` explicitly after keying.

        Authoring a channel opts the ``render_effects`` record into the
        any-export hook (``RenderEffects.enable_auto_export``), as authoring a
        shot or a sound does: its curves change with every key, so a File >
        Export carries them only when the producer runs for that write.
        """
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        spec = ChannelSpec.resolve(spec)
        results = {}

        Attributes.apply_preset(spec.preset, objects)
        RenderEffects.enable_auto_export()

        for obj in cmds.ls(objects):
            if spec.drives_presence:
                # Remove any legacy condition-node driver left from older versions
                cls._remove_legacy_vis_driver(obj)

            short = obj.split("|")[-1].split(":")[-1]
            attrs = [f"{short}.{spec.name}"]
            if spec.color_stops:
                attrs.extend(f"{short}.{a}" for a in spec.color_stops.keys)
            results[short] = {"attrs_created": attrs}
            cls.logger.info(f"Verified {spec.name} on {obj}")

        return results

    @classmethod
    def has_channel(cls, obj, spec: ChannelSpec = OPACITY) -> bool:
        """Whether *obj* carries the channel's attribute."""
        return bool(
            cmds.attributeQuery(ChannelSpec.resolve(spec).name, node=str(obj), exists=True)
        )

    @classmethod
    def channels_on(cls, obj) -> List[ChannelSpec]:
        """Every channel *obj* carries."""
        return [spec for spec in CHANNELS.values() if cls.has_channel(obj, spec)]

    @staticmethod
    def _long_plug(obj, attr: str) -> str:
        """``<long name>.<attr>`` -- the plug form that targets the TRANSFORM only.

        The kwarg form (``attribute=``) also hits the shape node.
        """
        return f"{(cmds.ls(obj, long=True) or [obj])[0]}.{attr}"

    # ------------------------------------------------------------------
    # Color
    # ------------------------------------------------------------------

    @classmethod
    def set_color(
        cls, objects, color, spec: ChannelSpec = HIGHLIGHT, stop: str = "hi"
    ) -> List[str]:
        """Write the channel's color attribute on *objects*, leaving keys alone.

        Parameters:
            objects: Nodes carrying the channel. One that does not is skipped
                with a warning: the color attribute is authored by the create
                path, so a miss means the channel was never added.
            color: ``(r, g, b)`` in the linear 0-1 range the consumers read
                (see the channel table). Extra components are ignored, so a
                picker's RGBA passes straight in.
            spec: The channel name or spec; ``highlight`` is the only channel
                that owns a color today.
            stop: Which end of the channel's color ramp to write -- ``"hi"``
                (the default; the color at intensity 1) or ``"lo"`` (at 0).

        Returns:
            The short names of the objects written.

        Raises:
            ValueError: When the channel has no such color attribute, or
                *color* is not three components.
        """
        spec = ChannelSpec.resolve(spec)
        attr = spec.stop_attr(stop)
        if not attr:
            raise ValueError(f"Channel {spec.name!r} has no {stop!r} colour attribute.")
        rgb = tuple(float(c) for c in tuple(color)[:3])
        if len(rgb) != 3:
            raise ValueError(f"Expected an (r, g, b) colour, got {color!r}.")

        written: List[str] = []
        for obj in cmds.ls(objects) or []:
            if not cls.has_channel(obj, spec):
                cls.logger.warning(f"No {spec.name} channel on {obj}; skipped.")
                continue
            Attributes.set_plug(cls._long_plug(obj, attr), rgb)
            written.append(obj.split("|")[-1].split(":")[-1])
        return written

    @classmethod
    def get_color(
        cls, obj, spec: ChannelSpec = HIGHLIGHT, stop: str = "hi"
    ) -> Optional[Tuple[float, float, float]]:
        """One end of the channel's authored color ramp on *obj*.

        ``None`` when the channel has no color, no such end, or is not on
        *obj* -- and also when the attribute is simply absent, which is how an
        object authored before a channel grew a second stop reads: the caller
        then falls back to that stop's own default rather than to the other
        end's color.
        """
        spec = ChannelSpec.resolve(spec)
        attr = spec.stop_attr(stop)
        if not attr or not cls.has_channel(obj, spec):
            return None
        plug = cls._long_plug(obj, attr)
        if not cmds.objExists(plug):
            return None
        value = cmds.getAttr(plug)
        # getAttr on a float3 returns ``[(r, g, b)]``.
        rgb = value[0] if value and isinstance(value[0], (list, tuple)) else value
        return tuple(float(c) for c in tuple(rgb)[:3])

    @classmethod
    def get_color_stops(cls, obj, spec: ChannelSpec = HIGHLIGHT) -> Tuple:
        """Every end of the channel's color ramp on *obj*, high first.

        An end the object does not carry reads as ``None`` rather than as its
        default, so a caller can tell "never authored" from "authored black" --
        which is the difference between seeding a picker and overwriting a
        deliberate choice.
        """
        spec = ChannelSpec.resolve(spec)
        if spec.color_stops is None:
            return ()
        stops = ("hi", "lo")[: len(spec.color_stops.keys)]
        return tuple(cls.get_color(obj, spec, stop) for stop in stops)

    # ------------------------------------------------------------------
    # Keying
    # ------------------------------------------------------------------

    @classmethod
    def key_fade(
        cls,
        objects,
        start: float,
        end: float,
        direction: str = "in",
        auto_create: bool = True,
        tangent: str = "linear",
        spec: ChannelSpec = OPACITY,
        whole_frames: bool = True,
    ) -> List[Tuple[str, str]]:
        """Key a two-key ramp on the channel; mirror to visibility if it gates presence.

        Creates two keyframes on the channel (smooth) and, for the presence
        channel, two matching keyframes on ``visibility`` (stepped binary) so
        that FBX export produces native tracks for both channels.

        Parameters:
            objects: Maya nodes to key.
            start: First frame of the fade.
            end: Last frame of the fade.
            direction: ``"in"`` (0→1), ``"out"`` (1→0), or ``"auto"``
                (detect from the last keyed value).
            auto_create: When ``True``, create the attribute on objects that
                lack it before keying.
            tangent: Tangent type for the keys (default ``"linear"``).
            spec: The channel (name or :class:`ChannelSpec`); ``opacity``.
            whole_frames: Snap the keys to whole frames (the default). Pass
                ``False`` to author a sub-frame ramp.

        Returns:
            List of ``(object_name, "in"|"out")`` for each keyed object.
        """
        spec = ChannelSpec.resolve(spec)
        objects = cmds.ls(objects)
        if not objects:
            return []
        start, end = ptk.RampKeys.frames(whole_frames, start, end)

        if auto_create:
            missing = [o for o in objects if not cls.has_channel(o, spec)]
            if missing:
                cls.create(missing, spec)

        keyed: List[Tuple[str, str]] = []
        for obj in objects:
            if not cls.has_channel(obj, spec):
                continue

            # Resolve direction
            if direction == "auto":
                fade_in = cls._resolve_auto_fade(obj, start, spec)
            else:
                fade_in = direction == "in"
            # Already snapped above, where ``auto`` read its reference frame.
            plan = ptk.RampKeys.fade(
                start, end, "in" if fade_in else "out", whole_frames=False
            )
            cls.write_keys(obj, plan, spec, tangent=tangent)
            keyed.append(
                (obj.split("|")[-1].split(":")[-1], "in" if fade_in else "out")
            )

        return keyed

    @classmethod
    def key_pulse(
        cls,
        objects,
        start: float,
        end: float,
        period: float,
        bright_fraction: float = 0.59,
        ramp_fraction: float = 0.25,
        lead_in: Optional[float] = None,
        lead_out: Optional[float] = None,
        color: Optional[Sequence[float]] = None,
        dim_color: Optional[Sequence[float]] = None,
        auto_create: bool = True,
        spec: ChannelSpec = HIGHLIGHT,
        whole_frames: bool = True,
        cycles: Optional[int] = None,
    ) -> List[str]:
        """Key a repeating bright/dim pulse on the channel over ``start..end``.

        The shape is the one measured on the WebXR reference: a period of
        2.86 s with the object bright for 59% of it, eased at both ends. Keys
        are written with LINEAR tangents at each transition rather than as a
        spline through the extrema, because the reference's shape is a dwell
        joined by ramps, and the curve ships as keyed -- the record states
        its linear segments as they are -- so a spline would round the dwell away. Four keys per cycle: bright hold
        start, dim ramp end, dim hold end, bright ramp end.

        **The pulse is bracketed by dim keys**, and that is not cosmetic: Maya
        holds a curve's first key value backwards to the start of time and its
        last forwards, so a train that merely BEGAN bright made the object glow
        for the whole timeline before it -- measured on a production board
        keyed over frames 725-845 of a 3468 frame scene, which previewed blue
        from frame 1. The gap at each end is the ramp between dim and the
        train, and it defaults to the cycle's OWN ramp, so the ends are shaped
        like every interior transition and the pulse reads as periodic from its
        first cycle.

        Parameters:
            objects: Maya nodes to key.
            start: First frame of the pulse; the channel is dim here.
            end: Last frame; the channel is dim here too.
            period: One cycle, in FRAMES.
            bright_fraction: Share of the cycle spent bright (0-1).
            ramp_fraction: Share of the cycle spent in EACH transition (0-0.5);
                the holds take what remains.
            lead_in: Frames the pulse takes to come up from dim at *start*.
                None takes the cycle's own ramp; 0 cuts as hard as the
                floor allows (one frame under *whole_frames*).
            lead_out: The same at *end*, going back down to dim.
            color: Optional ``(r, g, b)`` written to the channel's BRIGHT
                color attr -- what the object reads at intensity 1.
            dim_color: Optional ``(r, g, b)`` for the other end, read at
                intensity 0. ``None`` leaves whatever the object carries, which
                for a freshly created channel is black: the pulse then fades to
                unlit exactly as it did before this end existed.
            auto_create: Create the channel on objects that lack it.
            spec: The channel; ``highlight``.
            whole_frames: Snap every key to a whole frame (the default), and
                widen the dim brackets to :attr:`WHOLE_FRAME_GAP_MIN` so they
                cannot land on a train key. The cadence is unchanged -- the
                cycle still advances by the exact *period*, so only each key's
                own placement is rounded. Pass ``False`` for the exact
                sub-frame cadence.
            cycles: How many times it beats before it holds bright to the
                trail-out; ``None`` or below 0: as long as the window holds
                (``ptk.RampKeys.pulse``).

        Returns:
            The keyed objects' short names.
        """
        spec = ChannelSpec.resolve(spec)
        objects = cmds.ls(objects)
        # The shape is planned once, host-free (``ptk.RampKeys.pulse``): the
        # WebXR preview publishes the same plan without keying, so the pulse
        # and its preview cannot drift apart.
        plan = ptk.RampKeys.pulse(
            start,
            end,
            period,
            bright_fraction=bright_fraction,
            ramp_fraction=ramp_fraction,
            lead_in=lead_in,
            lead_out=lead_out,
            whole_frames=whole_frames,
            cycles=cycles,
        )
        if not objects or not plan:
            return []
        if auto_create:
            missing = [o for o in objects if not cls.has_channel(o, spec)]
            if missing:
                cls.create(missing, spec)

        window = (plan[0][0], plan[-1][0])
        keyed: List[str] = []
        for obj in objects:
            if not cls.has_channel(obj, spec):
                continue
            # An explicit keying replaces the pulse it lands on.
            cmds.cutKey(cls._long_plug(obj, spec.name), time=window, clear=True)
            # A blink on the presence channel stays one: no visibility mirror.
            cls.write_keys(obj, plan, spec, mirror=False)
            for stop, value in (("hi", color), ("lo", dim_color)):
                attr = spec.stop_attr(stop)
                if value is None or not attr:
                    continue
                Attributes.set_plug(
                    cls._long_plug(obj, attr),
                    tuple(float(c) for c in value[:3]),
                )
            keyed.append(obj.split("|")[-1].split(":")[-1])
        return keyed

    #: The pulse brackets' floors, owned by the planner (``ptk.RampKeys``) and
    #: named here too because the writer's docs and callers quote them.
    PULSE_GAP_MIN = ptk.RampKeys.PULSE_GAP_MIN
    WHOLE_FRAME_GAP_MIN = ptk.RampKeys.WHOLE_FRAME_GAP_MIN

    @classmethod
    def write_keys(
        cls,
        obj,
        keys,
        spec: ChannelSpec = OPACITY,
        tangent: str = "linear",
        mirror: Optional[bool] = None,
    ) -> List[Tuple[str, float]]:
        """Key a planned ``[(frame, value), ...]`` on *obj*'s channel -- the one
        writer every render effect keys through.

        The fade, the pulse and the manifest's behaviors all plan their keys
        host-free (``ptk.RampKeys`` / ``ptk.EffectRecipe``) and land them here,
        so a hand-keyed effect and a built one are written the same way. It
        deletes nothing: a caller replacing keys takes out its own first.

        Parameters:
            obj: A node carrying the channel.
            keys: The plan.
            spec: The channel (name or :class:`ChannelSpec`).
            tangent: Both tangents of every key (Maya's in-tangent spells
                ``step`` as ``stepnext``).
            mirror: Key the stepped ``visibility`` mirror too; default: when
                the channel drives presence.

        Returns:
            ``(anim curve, time)`` for every key set, the mirror's included --
            what the manifest records as its own.
        """
        spec = ChannelSpec.resolve(spec)
        if mirror is None:
            mirror = spec.drives_presence
        itt = "stepnext" if tangent == "step" else tangent
        plug = cls._long_plug(obj, spec.name)
        written: List[Tuple[str, float]] = []
        for t, v in keys:
            cmds.setKeyframe(
                plug, time=t, value=v, inTangentType=itt, outTangentType=tangent
            )
        curve = cls._curve_of(plug)
        written.extend((curve, float(t)) for t, _v in keys)
        if mirror:
            cls._mirror_visibility(obj, keys)
            vis = cls._curve_of(cls._long_plug(obj, "visibility"))
            written.extend((vis, float(t)) for t, _v in keys)
        return written

    @staticmethod
    def _curve_of(plug: str) -> str:
        """The anim curve keying *plug* (the plug itself when none yet)."""
        return (cmds.keyframe(plug, q=True, name=True) or [plug])[0]

    @classmethod
    def _mirror_visibility(cls, obj, keys) -> None:
        """Set stepped ``visibility`` keys mirroring ``keys`` (``(time, value)``)."""
        vis_plug = cls._long_plug(obj, "visibility")
        for t, v in keys:
            cmds.setKeyframe(
                vis_plug,
                time=t,
                value=1.0 if v > 0 else 0.0,
                inTangentType="stepnext",
                outTangentType="step",
            )
            cmds.keyTangent(
                vis_plug,
                edit=True,
                time=(t, t),
                inTangentType="stepnext",
                outTangentType="step",
            )

    @classmethod
    def _clear_visibility_keys(cls, obj) -> None:
        """Clear *obj*'s ``visibility`` keys and leave it shown.

        The presence channel's mirror goes with the channel (``create`` refuses
        an object whose visibility is already keyed, so its keys ARE the
        mirror). The keys go even from a locked ``visibility`` (``cutKey``
        ignores the lock); a locked or driven one just keeps its value.
        """
        vis_plug = cls._long_plug(obj, "visibility")
        cmds.cutKey(vis_plug, clear=True)
        if not cmds.getAttr(vis_plug, lock=True) and not cmds.listConnections(
            vis_plug, source=True, destination=False
        ):
            cmds.setAttr(vis_plug, True)

    @classmethod
    def _resolve_auto_fade(
        cls, obj, reference_time: float, spec: ChannelSpec = OPACITY
    ) -> bool:
        """Return ``True`` for fade-in, ``False`` for fade-out.

        Inspects the most recent key at or before *reference_time*.
        If its value is >= 0.5 (opaque), the object needs a fade-out.
        Defaults to fade-in when no previous key exists.
        """
        plug = cls._long_plug(obj, ChannelSpec.resolve(spec).name)
        key_times = cmds.keyframe(plug, query=True, timeChange=True) or []
        prev_time = None
        for t in sorted(key_times):
            if t <= reference_time:
                prev_time = t
            else:
                break
        if prev_time is None:
            return True
        vals = cmds.keyframe(
            plug, query=True, time=(prev_time, prev_time), valueChange=True
        )
        if vals:
            return vals[0] < 0.5
        return True

    @classmethod
    def _remove_legacy_vis_driver(cls, obj):
        """Disconnect and delete any condition-node visibility driver.

        Handles condition nodes created by older versions of this module
        so that visibility is free for direct keyframing.
        """
        vis_plug = f"{obj}.visibility"
        if cmds.getAttr(vis_plug, lock=True):
            return
        inputs = cmds.listConnections(vis_plug, source=True, destination=False) or []
        if (
            inputs
            and cmds.objectType(inputs[0]) == "condition"
            and cls._VIS_DRIVER_RE.search(inputs[0].split("|")[-1].split(":")[-1])
        ):
            cmds.delete(inputs[0])
            try:
                cmds.setAttr(vis_plug, True)
            except Exception:
                pass

        # Also clean orphaned VisDrivers still connected via opacity
        if cmds.attributeQuery(cls.ATTR_NAME, node=obj, exists=True):
            conds = (
                cmds.listConnections(f"{obj}.{cls.ATTR_NAME}", type="condition") or []
            )
            for c in conds:
                if cls._VIS_DRIVER_RE.search(c.split("|")[-1].split(":")[-1]):
                    cmds.delete(c)

    # ------------------------------------------------------------------
    # Visibility mirror (the presence channel only)
    # ------------------------------------------------------------------

    @staticmethod
    def fade_windows(keys, eps: float = 1e-3) -> List[Tuple[float, float]]:
        """Reduce a DENSE opacity curve to the sparse visibility keys that
        bound each fade: ``[(time, 1.0|0.0), ...]``.

        A per-frame ramp (a baked expression, say) mirrored key-for-key gives
        the engines nothing to work with: Unity's opacity importer rebuilds a
        fade from consecutive OPPOSITE-value visibility keys — the gap is the
        fade window — so per-frame keys read as one-frame cuts. This keeps
        only the boundaries: for every run of zero opacity, the last
        fully-opaque key before it (fade-out start), the run's first and last
        keys, and the first fully-opaque key after it (fade-in end). The
        first key is always emitted so a ramp that never reaches zero still
        leaves the node with keyed visibility — the GLB route publishes a
        node's ``opacity`` ramp only beside a visibility track.

        Partial fades (a ramp that never hits zero) are therefore visible in
        the GLB, whose ramp is exact, and lost in Unity, whose fades are
        boolean-derived — the documented approximation.

        Parameters:
            keys: ``(time, value)`` pairs, any order.
            eps: Values at or below this are "zero"; at or above ``1 - eps``
                are "full".

        Returns:
            Sorted ``(time, 1.0 | 0.0)`` pairs (empty for no keys).
        """
        keys = sorted((float(t), float(v)) for t, v in keys)
        if not keys:
            return []
        n = len(keys)

        def visible(v):
            return v > eps

        def full(v):
            return v >= 1.0 - eps

        out = [(keys[0][0], 1.0 if visible(keys[0][1]) else 0.0)]
        i = 0
        while i < n:
            if visible(keys[i][1]):
                i += 1
                continue
            i0 = i
            while i + 1 < n and not visible(keys[i + 1][1]):
                i += 1
            i1 = i
            if i0 > 0:
                j = i0 - 1
                while j > 0 and not full(keys[j][1]):
                    j -= 1
                out.append((keys[j][0], 1.0))
                out.append((keys[i0][0], 0.0))
            if i1 < n - 1:
                k = i1 + 1
                while k < n - 1 and not full(keys[k][1]):
                    k += 1
                out.append((keys[i1][0], 0.0))
                out.append((keys[k][0], 1.0))
            elif i0 > 0 or i1 > i0:
                out.append((keys[i1][0], 0.0))
            i += 1

        merged: Dict[float, float] = {}
        for t, v in out:
            merged.setdefault(t, v)
        return sorted(merged.items())

    @classmethod
    def _visibility_matches(cls, vis_attr, desired, eps: float = 1e-4) -> bool:
        """Whether *vis_attr*'s curve already IS the stepped mirror *desired*.

        Compares key times, values and out-tangents — enough to tell a
        rebuild from a no-op.  In-tangents are not compared: they carry no
        meaning on a stepped boolean channel, and a mismatch there is not
        worth destroying the curve node over.

        Parameters:
            vis_attr: Full ``<longName>.visibility`` plug path.
            desired: ``[(time, 0.0|1.0), ...]`` the mirror would write.
            eps: Float tolerance for time and value comparison.
        """
        times = cmds.keyframe(vis_attr, q=True, tc=True) or []
        if len(times) != len(desired):
            return False
        values = cmds.keyframe(vis_attr, q=True, vc=True) or []
        if len(values) != len(desired):
            return False
        for (want_t, want_v), got_t, got_v in zip(desired, times, values):
            if abs(want_t - got_t) > eps or abs(want_v - got_v) > eps:
                return False
        out_tangents = cmds.keyTangent(vis_attr, q=True, outTangentType=True) or []
        return all(t == "step" for t in out_tangents)

    @classmethod
    def sync_visibility_from_opacity(cls, objects, windows: bool = False) -> None:
        """Create visibility keyframes that mirror the opacity animation curve.

        For each keyframe on ``opacity``, a matching keyframe is set on
        ``visibility`` with the same value and tangent type.  This produces
        real animation curves that FBX can export and game engines can read
        natively — unlike the deprecated condition-node approach which was
        Maya-only.

        Safe to call repeatedly: an object whose visibility curve already IS
        this mirror is skipped outright, so a no-op call writes nothing to the
        DG and the animCurve node survives (a rebuild deletes it, taking any
        Graph Editor key selection with it).  Otherwise the existing keys are
        cleared and rebuilt from the current opacity curve.

        Parameters:
            objects: Transforms carrying the ``opacity`` attribute.
            windows: Mirror only the fade BOUNDARIES (:meth:`fade_windows`)
                instead of every key — for a dense, baked ramp, whose
                per-frame mirror the engines would read as one-frame cuts.

        .. warning:: This replaces **all** visibility keyframes with those
           derived from opacity.  Any hand-keyed visibility animation that
           does not correspond to an opacity key will be lost.
        """
        for obj in cmds.ls(objects):
            if not cmds.attributeQuery(cls.ATTR_NAME, node=obj, exists=True):
                continue
            if cmds.getAttr(f"{obj}.visibility", lock=True):
                continue

            # Remove any legacy condition-node driver first
            cls._remove_legacy_vis_driver(obj)

            times = cmds.keyframe(obj, attribute=cls.ATTR_NAME, q=True, tc=True)
            if not times:
                continue
            values = cmds.keyframe(obj, attribute=cls.ATTR_NAME, q=True, vc=True)
            pairs = (
                cls.fade_windows(zip(times, values))
                if windows
                else list(zip(times, values))
            )

            # Visibility is a binary stepped channel — it mirrors the opacity
            # key TIMES but always uses stepped tangents (not the opacity
            # curve's tangents).
            vis_attr = cls._long_plug(obj, "visibility")
            desired = [(t, 1.0 if v > 0 else 0.0) for t, v in pairs]
            # Nothing to write when the curve already says exactly this.  The
            # rebuild below DELETES the animCurve node (``cutKey -clear``) and
            # creates a new one, so anything holding a reference to the old
            # node loses it — including a Graph Editor key selection.
            if cls._visibility_matches(vis_attr, desired):
                continue

            # Clear existing visibility keys so repeated calls don't
            # accumulate duplicates.  Use full DAG path to target the
            # transform only — short names also match the shape.
            cmds.cutKey(vis_attr, clear=True)

            # Maya rejects "step" for IN-tangents (wants "stepnext");
            # matches key_fade.
            for t, v in desired:
                cmds.setKeyframe(
                    vis_attr,
                    time=t,
                    value=v,
                    inTangentType="stepnext",
                    outTangentType="step",
                )

    @classmethod
    def ensure_connections(cls, objects) -> None:
        """Repair opacity → visibility mirroring on objects that already have
        the ``opacity`` attribute (e.g. after a duplicate operation).

        Removes any legacy condition-node driver, then mirrors the opacity
        curve onto ``visibility`` **only for objects whose visibility is
        unkeyed** — the case an object can actually be broken in.

        .. note:: This is a repair, not a re-sync: an object that already has
           a visibility curve is left alone.  Callers reach this from a
           ``SelectionChanged`` subscriber (``RenderEffectsSlots``), where
           rewriting the curve would silently discard hand-authored
           visibility animation and the sparse ``windows=True`` encoding
           :class:`~mayatk.rig_utils.shadow_rig.ShadowRig` writes — and would
           drop the user's Graph Editor key selection with it.  Call
           :meth:`sync_visibility_from_opacity` explicitly to re-mirror.
        """
        needs_mirror = []
        for obj in cmds.ls(objects):
            if not cmds.attributeQuery(cls.ATTR_NAME, node=obj, exists=True):
                continue
            if cmds.getAttr(f"{obj}.visibility", lock=True):
                continue
            cls._remove_legacy_vis_driver(obj)
            vis_attr = cls._long_plug(obj, "visibility")
            if not cmds.keyframe(vis_attr, q=True, keyframeCount=True):
                needs_mirror.append(obj)
        if needs_mirror:
            cls.sync_visibility_from_opacity(needs_mirror)

    @classmethod
    def remove(cls, objects, spec: Optional[ChannelSpec] = None):
        """Delete the channel's attribute(s) and their curves from *objects*.

        *spec* ``None`` removes every channel the object carries. The presence
        channel also takes its ``visibility`` mirror, leaving the object shown.
        """
        specs = [ChannelSpec.resolve(spec)] if spec is not None else list(CHANNELS.values())
        for obj in objects:
            obj = str(obj)
            for one in specs:
                if not cls.has_channel(obj, one):
                    continue
                if one.drives_presence:
                    # Clean up any legacy condition-node visibility driver
                    cls._remove_legacy_vis_driver(obj)
                    cls._clear_visibility_keys(obj)
                stop_attrs = one.color_stops.keys if one.color_stops else ()
                for attr in (one.name,) + tuple(stop_attrs):
                    if not attr or not cmds.attributeQuery(attr, node=obj, exists=True):
                        continue
                    # Delete anim curves first (deleteAttr errors on connected attrs)
                    curves = cmds.listConnections(f"{obj}.{attr}", type="animCurve")
                    if curves:
                        cmds.delete(curves)
                    cmds.deleteAttr(f"{obj}.{attr}")
                cls.logger.info(f"Removed {one.name} from {obj}")
