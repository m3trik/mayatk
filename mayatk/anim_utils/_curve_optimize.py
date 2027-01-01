# !/usr/bin/python
# coding=utf-8
"""Key reduction behind :class:`mayatk.AnimUtils`.

The :attr:`AnimUtils.OPTIMIZE_LEVELS` resolution and the passes each level
runs: static-curve removal, redundant flat keys, ``filterCurve`` simplify,
reduce-to-extremes with refit tangents, and the corrupted-curve repair.

Reached through :class:`mayatk.AnimUtils`; nothing here is called directly.
"""

import math
from typing import TYPE_CHECKING, Callable, List, Sequence

if TYPE_CHECKING:
    import numpy as np

try:
    import maya.cmds as cmds
except Exception:
    cmds = None

import pythontk as ptk


class _CurveOptimizeInternal:
    """Private helpers and ``AnimUtils`` method bodies; see the module docstring."""

    @staticmethod
    def _curve_value_to_ui(fn) -> Callable[[float], float]:
        """Return a converter from *fn*'s internal value units to UI units
        (radians -> UI angle for angular curves, cm -> UI distance for linear
        ones, identity for unitless)."""
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2

        kind = fn.animCurveType
        if kind in (oma2.MFnAnimCurve.kAnimCurveTA, oma2.MFnAnimCurve.kAnimCurveUA):
            ui = om2.MAngle.uiUnit()
            return lambda v: om2.MAngle(v, om2.MAngle.kRadians).asUnits(ui)
        if kind in (oma2.MFnAnimCurve.kAnimCurveTL, oma2.MFnAnimCurve.kAnimCurveUL):
            ui = om2.MDistance.uiUnit()
            return lambda v: om2.MDistance(v, om2.MDistance.kCentimeters).asUnits(ui)
        if kind in (oma2.MFnAnimCurve.kAnimCurveTT, oma2.MFnAnimCurve.kAnimCurveUT):
            # Time-valued curves evaluate to an MTime.
            ui = om2.MTime.uiUnit()
            return lambda v: v.asUnits(ui)
        return lambda v: v

    @staticmethod
    def _own_tolerance(fn, value_tolerance: float) -> float:
        """*value_tolerance* in the numbers the API gives the values of *fn* in: one
        of an angle is stated in degrees and held in radians. A length is in
        centimeters in both, whatever the scene's unit. ``filterCurve`` measures in
        the same numbers."""
        import maya.api.OpenMayaAnim as oma2

        angular = fn.animCurveType in (
            oma2.MFnAnimCurve.kAnimCurveTA,
            oma2.MFnAnimCurve.kAnimCurveUA,
        )
        return math.radians(value_tolerance) if angular else value_tolerance

    @staticmethod
    def _tolerance_unit(curve: str) -> float:
        """What a value ``cmds`` reads off *curve* is multiplied by to be in the units
        a tolerance is stated in, centimeters and degrees: ``cmds`` answers in the
        scene's. Its values shrink 100 times in a scene of meters, and 57 in one of
        radians, where real slow motion read as flat: a wire loom froze at its rest
        pose, 2.7 cm from truth, in a shipped deliverable."""
        import maya.api.OpenMaya as om2

        kind = cmds.nodeType(curve)[-1]  # animCurve<input><output>
        if kind == "L":
            return om2.MDistance(1.0, om2.MDistance.uiUnit()).asCentimeters()
        if kind == "A":
            return om2.MAngle(1.0, om2.MAngle.uiUnit()).asDegrees()
        return 1.0

    @classmethod
    def _free_curves(cls, curves, objects=(), whole=False) -> List[str]:
        """The curves of *curves* a pass may thin, each judged by its own keys alone:
        the one place that says so, which every pass asks.

        The others stay as they are:

        - a locked one: its node, its keys or its animation layer. Maya drops an edit
          of it unsaid, or makes it all the same. So does one of a referenced file.
        - one whose keys are not its own to give. The three curves of a rotation in
          quaternions are played as one, whatever each says; of a synchronized Euler
          rotation a key goes from all three at once.

        Parameters:
            curves: The curves a pass found.
            objects: What the pass was called with. A locked curve named there is
                warned of; one reached through its node is passed over.
            whole: Whether the pass deletes curves whole: one of a synchronized Euler
                rotation can go, the other two keep their keys.
        """
        held = cls._locked_layer_curves(curves)
        independent, synchronized = 1, 2  # the values of rotationInterpolation; 3 to 5: quaternions
        free, locked = [], []
        for curve in dict.fromkeys(curves):
            fns = cls._anim_curve_fns([curve])
            if not fns:
                continue
            fn = fns[0]
            if (
                curve in held
                or fn.isLocked
                or fn.isFromReferencedFile
                or fn.findPlug("keyTimeValue", False).isLocked
            ):
                locked.append(curve)
            elif fn.findPlug("rotationInterpolation", False).asInt() <= (
                synchronized if whole else independent
            ):
                free.append(curve)
        named = {objects} if isinstance(objects, str) else {str(o) for o in objects or ()}
        named = [curve for curve in locked if curve in named]
        if named:
            cmds.warning(
                f"{len(named)} locked curve(s) left as they are: {', '.join(named[:5])}"
                f"{', ...' if len(named) > 5 else ''}"
            )
        return free

    @staticmethod
    def _shows_between_frames(fn, times: Sequence[float]) -> bool:
        """Whether the curve of *fn*, keyed at *times*, is ever shown off the frames its
        keys are set by: on a clock of its own (a driver, a time warp), or in a cycle
        that comes round between two frames. What it plays between any two keys then
        counts, not only where a frame falls between them."""
        import maya.api.OpenMayaAnim as oma2

        if not fn.isTimeInput or fn.findPlug("input", False).isDestination:
            return True
        kinds = (fn.preInfinityType, fn.postInfinityType)
        turned = oma2.MFnAnimCurve.kOscillate
        # A frame past an end is as far past the other in a cycle, and mirrored in the
        # end it passed where it turns back.
        lengths = []
        if any(k in (oma2.MFnAnimCurve.kCycle, oma2.MFnAnimCurve.kCycleRelative) for k in kinds):
            lengths.append(times[-1] - times[0])
        if turned in kinds:
            lengths += (2.0 * times[0], 2.0 * times[-1])
        return any(abs(length - round(length)) > 1e-4 for length in lengths)

    @classmethod
    def _shown_spans(cls, fn, times: Sequence[float]) -> "np.ndarray":
        """Which spans between the keys at *times* a frame can show: a flag for each."""
        import numpy as np

        if cls._shows_between_frames(fn, times):
            return np.ones(len(times) - 1, dtype=bool)
        return ptk.MathUtils.spans_with_a_frame(times)

    @staticmethod
    def _sloped_spans(fn, spans: Sequence[int]) -> List[int]:
        """Those of *spans* (the key each starts at) that a tangent facing them slopes
        into. The others stay between their two keys' values, whatever their shape:
        asked first, at 1 us a span where :meth:`_span_strays` takes 6."""
        tangent = fn.getTangentXY
        return [i for i in spans if tangent(i, False)[1] or tangent(i + 1, True)[1]]

    @staticmethod
    def _is_per_frame_dense(times: Sequence[float], tol: float = 1e-6) -> bool:
        """True if consecutive key *times* are never more than one frame apart.

        The shape a ``sample_by=1`` bake has, and the one shape on which a
        tangent type cannot change the motion at frame resolution.
        """
        return len(times) >= 2 and all(
            b - a <= 1.0 + tol for a, b in zip(times, times[1:])
        )

    @staticmethod
    def _span_strays(fn, segments: Sequence[int]) -> "np.ndarray":
        """How far the curve of *fn* strays, between two neighboring keys, from
        the straight line that joins them: what the keys' values do not say.

        Read off the two tangents that face the segment
        (``ptk.MathUtils.bezier_stray``), at about 3 us each, so only the
        segments whose answer matters are asked. A stepped segment holds its
        key's value and strays by nothing. A weighted handle over three segments
        long is pulled in by a rule of Maya's own, which lets a short one beside it
        grow: there the answer is the most the two directions allow.

        Parameters:
            fn: The curve's ``MFnAnimCurve``.
            segments: The index of the key each segment starts at.

        Returns:
            One distance per segment, in the units a tolerance is stated in
            whatever the scene's are: centimeters, degrees, frames for a curve
            of times, else the curve's own.
        """
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2
        import numpy as np

        anim = oma2.MFnAnimCurve
        kind = fn.animCurveType
        # The API answers in centimeters and radians, over seconds; for a curve
        # of times, in ticks for a key and 6000ths of a second for a tangent.
        unit = rise_unit = 1.0
        if kind in (anim.kAnimCurveTA, anim.kAnimCurveUA):
            unit = math.degrees(1.0)
        elif kind in (anim.kAnimCurveTT, anim.kAnimCurveUT):
            unit = om2.MTime(1.0, om2.MTime.k6000FPS).asUnits(om2.MTime.uiUnit())
            rise_unit = 6000.0 / om2.MTime.ticksPerSecond()
        stepped = (anim.kTangentStep, anim.kTangentStepNext)
        rows = []
        for i in segments:
            if fn.outTangentType(i) in stepped:
                rows.append((1.0, 0.0, 0.0, 0.0, 0.0, 0.0))
                continue
            span = fn.input(i + 1) - fn.input(i)
            if fn.isTimeInput:
                span = span.asUnits(om2.MTime.kSeconds)
            tangents = fn.getTangentXY(i, False) + fn.getTangentXY(i + 1, True)
            rows.append((span, fn.value(i + 1) - fn.value(i), *tangents))
        span, rise, x0, y0, x1, y1 = np.array(rows, dtype=float).reshape(-1, 6).T
        chord = rise * rise_unit / span
        if not fn.isWeighted:  # a direction alone, which reaches across the segment
            slope0, slope1 = (
                np.divide(y, x, out=np.zeros_like(x), where=x > 0)
                for x, y in ((x0, y0), (x1, y1))
            )
            x0 = x1 = span
            y0, y1 = slope0 * span, slope1 * span
        # A tangent is three times its Bezier handle.
        first, second = (y0 - chord * x0) / 3.0, (chord * x1 - y1) / 3.0
        strays = ptk.MathUtils.bezier_stray(first, second)
        pulled_in = np.maximum(x0, x1) > 3.0 * span
        if fn.isWeighted and pulled_in.any():
            # No handle reaches past the segment, so the curve stays within what the
            # steeper of the two climbs over it: 0.62 of that at most, measured.
            steepest = 0.0 * span
            for x, y in ((x0, y0), (x1, y1)):
                rise = np.abs(y - chord * x)
                climb = np.divide(rise * span, x, out=np.full_like(x, np.inf), where=x > 0)
                steepest = np.maximum(steepest, np.where(rise > 0, climb, 0.0))
            strays = np.where(pulled_in, steepest, strays)
        return unit * strays

    @classmethod
    def _plays_one_value(cls, fn, value_tolerance: float) -> bool:
        """Whether a curve plays one value at every frame, within *value_tolerance*
        (degrees for an angle): at its keys, between them, and past its ends, where a
        linear infinity runs on along the end's tangent and a cycle with an offset
        climbs by what lies between the two ends."""
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2

        last = fn.numKeys - 1
        near = cls._own_tolerance(fn, value_tolerance)
        first = fn.value(0)
        # The last and the middle key first: most curves that move show it there.
        if any(abs(fn.value(i) - first) > near for i in (last, last // 2)):
            return False
        values = [fn.value(i) for i in range(last + 1)]
        spread = max(values) - min(values)
        if spread > near:
            return False
        linear, climbs = oma2.MFnAnimCurve.kLinear, oma2.MFnAnimCurve.kCycleRelative
        if climbs in (fn.preInfinityType, fn.postInfinityType) and values[last] != first:
            return False
        for infinity, key, into in (
            (fn.preInfinityType, 0, True),
            (fn.postInfinityType, last, False),
        ):
            if infinity == linear:
                x, y = fn.getTangentXY(key, into)
                if abs(y) > 1e-6 * abs(x):
                    return False
        sloped = cls._sloped_spans(fn, range(last))
        frame = om2.MTime.uiUnit()
        # Deleted, it leaves its value at the current time, which may stand off the frames.
        now = oma2.MAnimControl.currentTime().asUnits(frame)
        if sloped and fn.isTimeInput and abs(now - round(now)) < 1e-4:
            shown = cls._shown_spans(fn, [fn.input(i).asUnits(frame) for i in range(last + 1)])
            sloped = [i for i in sloped if shown[i]]
        left = value_tolerance * (1.0 - spread / near) if near else 0.0
        return not (cls._span_strays(fn, sloped) > left).any()

    @classmethod
    def _normalize_optimize_level(cls, level):
        """Body of :meth:`AnimUtils.normalize_optimize_level`."""
        if not level:  # None/False/0/"" -- OFF.  Tested BEFORE the string
            return None  # branch: "" is a falsy config value, not a bad level
        if not isinstance(level, str):  # True, or a legacy truthy bool flag
            return cls.DEFAULT_OPTIMIZE_LEVEL
        key = level.strip().lower()
        if key not in cls.OPTIMIZE_LEVELS:
            raise ValueError(
                f"Unknown optimize level {level!r}; expected one of "
                f"{', '.join(cls.OPTIMIZE_LEVELS)}."
            )
        return key

    @classmethod
    def _resolve_optimize_level(cls, level):
        """Body of :meth:`AnimUtils.resolve_optimize_level`."""
        key = cls.normalize_optimize_level(level)
        return dict(cls.OPTIMIZE_LEVELS[key]) if key else None

    @classmethod
    def _get_static_curves(cls, objects, value_tolerance, recursive):
        """Body of :meth:`AnimUtils.get_static_curves`."""
        curves = cls._free_curves(
            cls.objects_to_curves(objects, recursive=recursive), objects, whole=True
        )
        static_curves = []

        # Read through OpenMaya: a value is 0.1 us there and 6 through cmds.
        for curve, fn in zip(curves, cls._anim_curve_fns(curves)):
            n = fn.numKeys
            # A 0-key curve holds no value at all -- nothing to compare and
            # nothing to preserve, so it is not this function's business.
            # A 1-key curve is the MOST static curve possible (one value held
            # forever); a single key off its default is still preserved, by the
            # default-value guard below.
            if n == 0 or not cls._plays_one_value(fn, value_tolerance):
                continue

            # Check whether the constant value matches the driven
            # attribute's default.  Use cmds for both sides so the
            # units agree (e.g. degrees for rotations).
            driven = cmds.listConnections(
                curve, source=False, destination=True, plugs=True
            )
            if not driven:
                continue

            try:
                node, attr = driven[0].split(".", 1)
                defaults = cmds.attributeQuery(attr, node=node, listDefault=True)
                if defaults is not None:
                    default_val = defaults[0]
                    first_ui = cmds.keyframe(
                        curve, index=(0, 0), q=True, valueChange=True
                    )
                    unit = cls._tolerance_unit(curve)
                    if not first_ui or abs(first_ui[0] - default_val) * unit > value_tolerance:
                        continue
            except (ValueError, RuntimeError):
                continue

            static_curves.append(curve)

        return static_curves

    @classmethod
    def _get_redundant_flat_keys(
        cls,
        objects,
        value_tolerance,
        remove,
        recursive,
        time_range,
        selected_only,
    ):
        """Body of :meth:`AnimUtils.get_redundant_flat_keys`."""
        import maya.api.OpenMayaAnim as oma2
        import numpy as np

        from mayatk.core_utils.undo_recorder import UndoRecorder

        curves = cls._free_curves(cls.objects_to_curves(objects, recursive=recursive), objects)
        redundant = []
        for curve in curves:
            if not cmds.objExists(curve):
                continue
            times = cmds.keyframe(curve, query=True, timeChange=True) or []
            if len(times) < 3:
                continue

            values = cmds.keyframe(curve, query=True, valueChange=True) or []
            if len(values) != len(times):
                continue

            unit = cls._tolerance_unit(curve)
            if unit != 1.0:
                values = [v * unit for v in values]

            remove_indices, seg_starts, seg_lasts = ptk.find_flat_interior_indices(
                values, value_tolerance
            )
            if len(remove_indices) == 0:
                continue

            # Equal keys do not say that the curve holds between them: under
            # sloped tangents it swings there, and the run ends at such a
            # segment.  Asked of the segments a run could take in and that
            # a frame can show -- on a per-frame bake, none.
            fn = cls._anim_curve_fns([curve])[0]
            asked = np.flatnonzero(
                cls._shown_spans(fn, times) & (np.abs(np.diff(values)) < value_tolerance)
            )
            sloped = cls._sloped_spans(fn, asked.tolist())
            if sloped:
                strays = np.zeros(len(times) - 1)
                strays[sloped] = cls._span_strays(fn, sloped)
                remove_indices, seg_starts, seg_lasts = ptk.find_flat_interior_indices(
                    values, value_tolerance, strays
                )
                if len(remove_indices) == 0:
                    continue

            scoped = time_range is not None or selected_only
            if scoped:
                allowed = set(range(len(times)))
                if time_range is not None:
                    lo, hi = time_range
                    allowed &= {i for i, t in enumerate(times) if lo <= t <= hi}
                if selected_only:
                    sel = cmds.keyframe(
                        curve, query=True, selected=True, timeChange=True
                    )
                    sel_set = {round(t, 6) for t in (sel or ())}
                    allowed &= {
                        i for i, t in enumerate(times) if round(t, 6) in sel_set
                    }
                remove_indices = [int(i) for i in remove_indices if int(i) in allowed]
                if not remove_indices:
                    continue
                # Re-derive the boundary pairs from what SURVIVED the scope:
                # each contiguous block of removable keys is faced by the key
                # before it and the key after it, which is exactly what an
                # unscoped run's (start, last) pair already means.
                seg_pairs = []
                block = [remove_indices[0]]
                for i in remove_indices[1:]:
                    if i == block[-1] + 1:
                        block.append(i)
                    else:
                        seg_pairs.append((block[0] - 1, block[-1] + 1))
                        block = [i]
                seg_pairs.append((block[0] - 1, block[-1] + 1))
            else:
                seg_pairs = [(int(s), int(e)) for s, e in zip(seg_starts, seg_lasts)]

            if remove:
                # --- Removal: boundary tangents are frozen first (flat on
                # the hold-facing side, fixed on the interior-facing side)
                # so the curve keeps its shape when its neighbors vanish;
                # keys away from a run keep both neighbors and recompute
                # their auto tangents to identical values.  Every edit
                # lands in the undo chunk opened by @CoreUtils.undoable --
                # the cmds ones natively, the MFnAnimCurve ones through
                # UndoRecorder. ---
                _AUTO_TANGENTS = {"auto", "spline", "clamped", "autoease", "automix"}
                _SLOPED_TANGENTS = _AUTO_TANGENTS | {"fixed"}

                # No lock handling needed: cutKey/keyTangent addressed at
                # the CURVE NODE edit keys even when the driven attribute
                # (or its parent compound) is locked — locks only guard the
                # plug connection the old delete/reconnect rebuild touched.
                in_types = cmds.keyTangent(curve, query=True, inTangentType=True) or []
                out_types = (
                    cmds.keyTangent(curve, query=True, outTangentType=True) or []
                )

                try:
                    # 1) Freeze auto tangents to 'fixed' (locks each key's
                    # current angle).  Unscoped, on a sparse curve: EVERY
                    # key, not just the boundary ones — downstream FBX export
                    # reinterprets 'auto' tangents with its own algorithm,
                    # corrupting the curve shape between sparse keys, so no
                    # survivor may remain auto.  Contiguous runs are edited
                    # with one index-range call.
                    #
                    # Otherwise only the two keys left facing each vanished
                    # block.  An auto tangent re-solves from its neighbors,
                    # so those two would shift when the run between them goes
                    # — every other key keeps both neighbors and cannot
                    # move.  SCOPED: freezing the rest would re-type tangents
                    # OUTSIDE the user's selection, which is the whole thing a
                    # scoped edit promises not to do.  PER-FRAME DENSE (a
                    # sample_by=1 bake): every survivor but those two keeps
                    # neighbors one frame away, where no tangent algorithm
                    # can move a frame, so the whole-curve freeze was pure
                    # cost -- two keyTangent edits across every key of every
                    # baked curve (measured: the same removal, the same
                    # drift in Maya and through an FBX round trip).
                    if scoped or cls._is_per_frame_dense(times):
                        for s, e in seg_pairs:
                            for idx, tt_in, tt_out in (
                                (s, in_types, out_types),
                                (e, in_types, out_types),
                            ):
                                if not 0 <= idx < len(tt_in):
                                    continue
                                for flag, tlist in (
                                    ("inTangentType", tt_in),
                                    ("outTangentType", tt_out),
                                ):
                                    if tlist[idx] in _AUTO_TANGENTS:
                                        cmds.keyTangent(
                                            curve,
                                            edit=True,
                                            index=(idx, idx),
                                            **{flag: "fixed"},
                                        )
                    else:
                        for flag, tlist in (
                            ("inTangentType", in_types),
                            ("outTangentType", out_types),
                        ):
                            run = None
                            for i, tt in enumerate(tlist):
                                if tt in _AUTO_TANGENTS:
                                    if run is None:
                                        run = i
                                elif run is not None:
                                    cmds.keyTangent(
                                        curve,
                                        edit=True,
                                        index=(run, i - 1),
                                        **{flag: "fixed"},
                                    )
                                    run = None
                            if run is not None:
                                cmds.keyTangent(
                                    curve,
                                    edit=True,
                                    index=(run, len(tlist) - 1),
                                    **{flag: "fixed"},
                                )

                    # A linear infinity runs on along the end key's outer
                    # tangent, whatever its type: one that is solved from the
                    # neighbor (linear, plateau) would turn as that one goes.
                    last = len(times) - 1
                    for side, at_end, infinity in (
                        ("inTangentType", seg_pairs[0][0] == 0, fn.preInfinityType),
                        ("outTangentType", seg_pairs[-1][1] == last, fn.postInfinityType),
                    ):
                        if at_end and infinity == oma2.MFnAnimCurve.kLinear:
                            key = 0 if side == "inTangentType" else last
                            cmds.keyTangent(curve, edit=True, index=(key, key), **{side: "fixed"})

                    # 2) Boundary tangents facing a flat run go flat for
                    # proper hold handles — where the original type was
                    # auto-computed, or 'fixed': a slope a bake left there
                    # moved nothing over the one frame it faced, and would
                    # swing the whole hold it faces now.  Stepped sides
                    # stay put.
                    # 3) Then the interiors go, by index, highest first so
                    # earlier indices stay valid.  One recorded block per
                    # curve, committed right after the cmds freeze above, so
                    # the queue holds the two in the order they were made.
                    flat_type = oma2.MFnAnimCurve.kTangentFlat
                    with UndoRecorder.record() as recorder:
                        for s, e in seg_pairs:
                            if s < len(out_types) and out_types[s] in _SLOPED_TANGENTS:
                                fn.setOutTangentType(s, flat_type, **recorder.anim)
                            if e < len(in_types) and in_types[e] in _SLOPED_TANGENTS:
                                fn.setInTangentType(e, flat_type, **recorder.anim)
                        for index in sorted(
                            (int(i) for i in remove_indices), reverse=True
                        ):
                            fn.remove(index, **recorder.anim)
                except RuntimeError as exc:
                    # Skip this curve rather than aborting the whole
                    # batch (and every later optimize phase) — the
                    # remaining curves are independent.
                    cmds.warning(
                        f"AnimUtils.get_redundant_flat_keys: key removal on "
                        f"'{curve}' failed ({exc}); curve skipped."
                    )
                    continue

            redundant.append((curve, [times[int(i)] for i in remove_indices]))

        return redundant

    @classmethod
    def _simplify_curve(
        cls,
        objects,
        value_tolerance,
        recursive,
        time_range,
        selected_only,
        on_delete=None,
    ):
        """Body of :meth:`AnimUtils.simplify_curve`.

        ``filterCurve(keyReducer)`` holds its precision AT the keys it drops, by the
        tangents their neighbors have at the time. So those are frozen first: ``auto``
        ones, solved anew as each neighbor went, left a bake of poses and holds 25
        tolerances off, and frozen it stays within one at 0.001, 0.01 and 0.1 alike.
        What it does between keys that stand apart it never sees (a hold the flat
        pass had emptied swung by 44 tolerances), nor what a weighted handle does.
        Such a curve is tried on a copy, read at every frame: a tenth of the
        precision holds most that the whole does not (0.3 of a tolerance at worst on
        those holds), and a curve neither holds keeps its keys. No share held all of
        them (a hundredth left an ease keyed by eights 332 tolerances off).

        A stepped key that repeats the last one kept goes too, off the filter's hands:
        that one's step holds on past it.
        """
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2

        from mayatk.core_utils.undo_recorder import UndoRecorder

        anim = oma2.MFnAnimCurve
        # The curves reduced, and what a copy of each drives: one that drives nothing
        # the filter passes over, without a word.
        drives = {
            anim.kAnimCurveTL: "translateX",
            anim.kAnimCurveTA: "rotateX",
            anim.kAnimCurveTU: "scaleX",
        }
        stepped = (anim.kTangentStep, anim.kTangentStepNext)
        frame = om2.MTime.uiUnit()

        def reduce(target, spans, precision):
            for start, end, last_smooth in spans:
                cmds.keyTangent(target, edit=True, time=(start, end), inTangentType="fixed")
                cmds.keyTangent(
                    target, edit=True, time=(start, last_smooth), outTangentType="fixed"
                )
                cmds.filterCurve(
                    target,
                    filter="keyReducer",
                    precisionMode=0,  # value precision
                    precision=precision,
                    startTime=start,
                    endTime=end,
                )

        simplified_curves = []
        for curve in cls._free_curves(
            cls.objects_to_curves(objects, recursive=recursive), objects
        ):
            fns = cls._anim_curve_fns([curve])
            if not fns or fns[0].animCurveType not in drives:
                continue
            fn = fns[0]
            times = cmds.keyframe(curve, q=True, timeChange=True) or []
            if len(times) < 3 or cls._shows_between_frames(fn, times):
                continue  # the filter, and the trial below, know of whole frames alone
            kinds = [(fn.inTangentType(i), fn.outTangentType(i)) for i in range(len(times))]
            picked = None
            if selected_only:
                picked = set(cmds.keyframe(curve, q=True, selected=True, timeChange=True) or [])

            scope = [
                (picked is None or t in picked)
                and (time_range is None or time_range[0] <= t <= time_range[1])
                for t in times
            ]
            near = precision = cls._own_tolerance(fn, value_tolerance)

            # The stepped keys, inside the scope, that repeat the last one kept.
            repeats, held = [], 0
            for i in range(1, len(times) - 1):
                if (
                    kinds[i - 1][1] == kinds[i][1] == anim.kTangentStep
                    and all(scope[i - 1 : i + 2])
                    and abs(fn.value(i) - fn.value(held)) <= near
                ):
                    repeats.append(i)
                else:
                    held = i

            # The runs of three keys and more in scope, with no step inside one: the
            # reducer takes a step for a slope. Each keeps its two ends.
            runs = [[]]
            for i, within in enumerate(scope):
                if runs[-1] and kinds[i - 1][1] in stepped:
                    runs.append([])
                if within:
                    runs[-1].append(i)
                elif runs[-1]:
                    runs.append([])
            runs = [(run[0], run[-1]) for run in runs if len(run) > 2]
            if not runs and not repeats:
                continue
            spans = [
                (times[a], times[b], times[b - 1 if kinds[b][1] in stepped else b])
                for a, b in runs
            ]

            try:
                if repeats:
                    gone = set(repeats)
                    for i in repeats:  # a neighbor's slope is not solved anew
                        if i - 1 not in gone:
                            cmds.keyTangent(
                                curve, edit=True, index=(i - 1, i - 1), inTangentType="fixed"
                            )
                        if i + 1 not in gone and kinds[i + 1][1] not in stepped:
                            cmds.keyTangent(
                                curve, edit=True, index=(i + 1, i + 1), outTangentType="fixed"
                            )
                    with UndoRecorder.record() as recorder:
                        for i in reversed(repeats):
                            fn.remove(i, **recorder.anim)
                if runs and fn.isWeighted and not ptk.MathUtils.spans_with_a_frame(times).any():
                    # A bake: its keys say every frame, and weights mislead the filter.
                    cmds.keyTangent(curve, edit=True, weightedTangents=False)
                if (runs and fn.isWeighted) or any(
                    ptk.MathUtils.spans_with_a_frame(times[a : b + 1]).any() for a, b in runs
                ):
                    frames = [
                        om2.MTime(f, frame)
                        for start, end, _last in spans
                        for f in range(math.ceil(start), math.floor(end) + 1)
                    ]
                    played = [fn.evaluate(f) for f in frames]
                    for precision in (near, 0.1 * near):
                        trial = cmds.duplicate(
                            curve, inputConnections=False, upstreamNodes=False
                        )[0]
                        carrier = cmds.createNode("transform", skipSelect=True)
                        try:
                            cmds.connectAttr(
                                f"{trial}.output", f"{carrier}.{drives[fn.animCurveType]}"
                            )
                            reduce(trial, spans, precision)
                            plays = cls._anim_curve_fns([trial])[0].evaluate
                            if all(
                                abs(plays(f) - v) <= 1.001 * near
                                for f, v in zip(frames, played)
                            ):
                                break
                        finally:
                            cmds.delete(trial, carrier)
                    else:
                        spans = []  # neither holds: it keeps its keys
                reduce(curve, spans, precision)
            except RuntimeError:
                pass  # one Maya refuses: the others are independent

            # A key whose two neighbors stayed plays by its own tangent types, so it
            # has them back; one facing a gap keeps the slope it was given.
            left = cmds.keyframe(curve, q=True, timeChange=True) or []
            at = {t: i for i, t in enumerate(times)}
            was = [-1, *(at[t] for t in left), len(times)]
            with UndoRecorder.record() as recorder:
                for i in range(len(left)):
                    before, key, after = was[i : i + 3]
                    if (before, after) != (key - 1, key + 1):
                        continue
                    into, out = kinds[key]
                    if fn.inTangentType(i) != into:
                        fn.setInTangentType(i, into, **recorder.anim)
                    if fn.outTangentType(i) != out:
                        fn.setOutTangentType(i, out, **recorder.anim)
            if len(left) < len(times):
                simplified_curves.append(curve)
                if on_delete is not None:
                    # The reducer only removes keys: the times gone are its cut.
                    kept = set(left)
                    on_delete(curve, [t for t in times if t not in kept])

        return simplified_curves

    @classmethod
    def _repair_corrupted_curves(
        cls,
        objects,
        recursive,
        delete_corrupted,
        fix_infinite,
        fix_invalid_times,
        time_range_threshold,
        value_threshold,
        quiet,
        on_delete=None,
    ):
        """Body of :meth:`AnimUtils.repair_corrupted_curves`."""

        from mayatk.core_utils.diagnostics.animation_diag import AnimCurveDiagnostics

        return AnimCurveDiagnostics.repair_corrupted_curves(
            objects=objects,
            recursive=recursive,
            delete_corrupted=delete_corrupted,
            fix_infinite=fix_infinite,
            fix_invalid_times=fix_invalid_times,
            time_range_threshold=time_range_threshold,
            value_threshold=value_threshold,
            quiet=quiet,
            on_delete=on_delete,
        )

    @classmethod
    def _samples_between_keys(cls, curve, fn, times, values):
        """``[(time, value)]`` of what *curve* plays between the keys at *times*, on
        every whole frame it has no key on: a reduction judges by its samples alone,
        and keys more than a frame apart are none of what plays between them, on a
        straight line or an eased one (mirror of blendertk's). A driver stops
        anywhere, so a driven curve is sampled where it has no key for a fortieth of its
        range."""
        import maya.api.OpenMaya as om2
        import numpy as np

        t = np.asarray(times, dtype=float)
        if fn.isTimeInput:
            at = ptk.MathUtils.unkeyed_frames(t)
        else:
            parts = np.maximum(1, np.ceil(40 * np.diff(t) / (t[-1] - t[0]) - 1e-6)).astype(int)
            at = np.concatenate(
                [np.linspace(a, b, n + 1)[1:-1] for a, b, n in zip(t, t[1:], parts)]
            )
        span = np.searchsorted(t, at) - 1
        # A still span plays its key's value: the frames a bake dropped are told by it,
        # at no cost, where one read off the curve takes 3 us.
        v = np.asarray(values, dtype=float)
        still = np.diff(v) == 0.0
        still[cls._sloped_spans(fn, np.flatnonzero(still).tolist())] = False
        played = v[span]
        to_ui, unit = cls._curve_value_to_ui(fn), om2.MTime.uiUnit()
        for i in np.flatnonzero(~still[span]).tolist():
            spot = float(at[i])
            played[i] = to_ui(fn.evaluate(om2.MTime(spot, unit) if fn.isTimeInput else spot))
        return list(zip(at.tolist(), played.tolist()))

    @classmethod
    def _reduce_to_extremes(
        cls,
        objects,
        value_tolerance,
        recursive,
        quiet,
        stats,
        max_error,
        on_delete=None,
        baked_only=False,
    ):
        """Body of :meth:`AnimUtils.reduce_to_extremes`."""
        import maya.api.OpenMaya as om2
        import maya.api.OpenMayaAnim as oma2

        from mayatk.core_utils.undo_recorder import UndoRecorder

        curves = cls._free_curves(
            cls.objects_to_curves(cls._resolve_keyed_objects(objects), recursive=recursive),
            objects,
        )
        if baked_only:
            curves = cls._baked_curves(curves)

        step_types = {"step", "stepnext"}
        reduced: List[str] = []
        keys_removed = 0
        worst_error = 0.0
        sel = om2.MSelectionList()
        for curve in curves:
            if not cmds.objExists(curve):
                continue
            sel.clear()
            sel.add(curve)
            fn = oma2.MFnAnimCurve(sel.getDependNode(0))
            # A driven curve (unitless input) answers to the float flags,
            # not the time ones.
            time_input = fn.isTimeInput
            range_kw = "time" if time_input else "float"
            if fn.numKeys < 3:
                continue
            # One query per property pair rather than per property: on a
            # production bake (~10M keys) the four separate reads were 90 s.
            tangent_types = (
                cmds.keyTangent(curve, q=True, inTangentType=True, outTangentType=True)
                or []
            )
            if step_types.intersection(tangent_types):
                continue
            pairs = (
                cmds.keyframe(
                    curve, q=True, valueChange=True, **{f"{range_kw}Change": True}
                )
                or []
            )
            times, values = pairs[0::2], pairs[1::2]
            if len(times) < 3 or len(values) != len(times):
                continue
            if time_input and cls._shows_between_frames(fn, times):
                continue  # a refit is held to the frames alone
            own = set(times)
            between = cls._samples_between_keys(curve, fn, times, values)
            if between:
                times, values = map(list, zip(*sorted([*zip(times, values), *between])))

            keep, in_slopes, out_slopes = ptk.MathUtils.reduce_samples(
                times, values, value_tolerance=value_tolerance, max_error=max_error
            )
            if len(keep) >= len(own):
                continue
            # A linear infinity runs on along the end key's outer tangent, which the
            # refit has no say in.
            linear = oma2.MFnAnimCurve.kLinear
            runs_on = {
                into: fn.getTangentXY(end, into)
                for infinity, end, into in (
                    (fn.preInfinityType, 0, True),
                    (fn.postInfinityType, fn.numKeys - 1, False),
                )
                if infinity == linear
            }
            new = [times[i] for i in keep if times[i] not in own]
            if new:
                cmds.setKeyframe(curve, insert=True, **{range_kw: new})
            keyed = sorted(own.union(new))
            at = {t: i for i, t in enumerate(keyed)}
            kept_keys = [at[times[i]] for i in keep]

            if fn.isWeighted:
                cmds.keyTangent(curve, edit=True, weightedTangents=False)
            # The tweens go through om2, recorded with the tangents below. With
            # the undo queue off, a time-input curve is REPLACED by its kept
            # keys in one addKeys call: removing tweens one index at a time was
            # 56 s of a production pass (~10M keys at ~3 us each). A driven
            # (unitless-input) curve cannot take an MTimeArray, and a recorded
            # edit must not replace -- MAnimCurveChange undoes a replacing
            # addKeys one key short (measured, Maya 2025: 39 of 40 keys back) --
            # so both remove per index, highest first so lower indices stay valid.
            with UndoRecorder.record() as recorder:
                if time_input and not recorder.recording:
                    ui_unit = om2.MTime.uiUnit()
                    kept_times = om2.MTimeArray()
                    kept_values = om2.MDoubleArray()
                    for index in kept_keys:
                        kept_times.append(om2.MTime(keyed[index], ui_unit))
                        kept_values.append(fn.value(index))  # internal units
                    fn.addKeys(
                        kept_times,
                        kept_values,
                        oma2.MFnAnimCurve.kTangentFixed,
                        oma2.MFnAnimCurve.kTangentFixed,
                        False,  # keepExistingKeys: replace the curve's keys
                        **recorder.anim,
                    )
                else:
                    kept = set(kept_keys)
                    for index in range(len(keyed) - 1, -1, -1):
                        if index not in kept:
                            fn.remove(index, **recorder.anim)
                keys_removed += len(own) - len(keep)
                if time_input and on_delete is not None:
                    left = {times[i] for i in keep}
                    on_delete(curve, [t for t in keyed if t not in left])

                # setTangent reads x as UI-time frames and y as UI value units
                # (probed exact for TL/TA/TU at film and ntsc, cm and m).  It
                # applies the frames->seconds conversion to a unitless-input
                # (driven) curve as well, whose x is plain driver units, so one
                # driver unit has to be handed over as one second's worth of
                # frames.
                x_unit = (
                    1.0
                    if time_input
                    else om2.MTime(1.0, om2.MTime.kSeconds).asUnits(om2.MTime.uiUnit())
                )
                fixed = oma2.MFnAnimCurve.kTangentFixed
                flat = oma2.MFnAnimCurve.kTangentFlat
                for k in range(len(keep)):
                    m_in, m_out = in_slopes[k], out_slopes[k]
                    fn.setTangentsLocked(k, False, **recorder.anim)
                    fn.setInTangentType(
                        k, flat if m_in == 0.0 else fixed, **recorder.anim
                    )
                    fn.setOutTangentType(
                        k, flat if m_out == 0.0 else fixed, **recorder.anim
                    )
                    if m_in != 0.0:
                        fn.setTangent(k, x_unit, m_in, True, **recorder.anim)
                    if m_out != 0.0:
                        fn.setTangent(k, x_unit, m_out, False, **recorder.anim)
                    fn.setTangentsLocked(k, m_in == m_out, **recorder.anim)
                for into, (x, y) in runs_on.items():
                    k = 0 if into else len(keep) - 1
                    fn.setTangentsLocked(k, False, **recorder.anim)
                    set_type = fn.setInTangentType if into else fn.setOutTangentType
                    set_type(k, fixed, **recorder.anim)
                    fn.setTangent(k, x, y, into, convertUnits=False, **recorder.anim)

            # Largest deviation of the refit curve from the bake, in UI units --
            # read back off the LIVE curve (so a tangent-unit slip shows), and
            # only when someone reads it: one evaluate per baked sample was
            # 24 s of a quiet production pass that reported nothing.
            if stats is not None or not quiet:
                to_ui = cls._curve_value_to_ui(fn)
                for t, v in zip(times, values):
                    at = om2.MTime(t, om2.MTime.uiUnit()) if time_input else t
                    worst_error = max(worst_error, abs(to_ui(fn.evaluate(at)) - v))
            reduced.append(curve)

        if not quiet:
            print(
                f"[extremes] {len(reduced)} curves reduced, {keys_removed} keys removed, "
                f"max deviation {worst_error:.6f}"
            )
        if stats is not None:
            stats.update(
                {
                    "reduced": len(reduced),
                    "reduce_keys_removed": keys_removed,
                    "reduce_max_error": worst_error,
                }
            )
        return reduced

    #: The curves a frame drives: only these can be a bake's samples.
    _TIME_CURVE_TYPES = ("animCurveTL", "animCurveTA", "animCurveTU", "animCurveTT")

    @classmethod
    def _baked_curves(cls, curves: Sequence[str]) -> List[str]:
        """The curves of *curves* keyed on every frame, a bake's samples
        (``ptk.MathUtils.keyed_every_frame``), in their order: what a
        ``baked_only`` pass touches."""
        timed = set(cmds.ls(list(curves), type=cls._TIME_CURVE_TYPES) or []) if curves else set()
        out = []
        for curve in curves:
            if curve not in timed:
                continue
            times = cmds.keyframe(curve, query=True, timeChange=True) or []
            values = cmds.keyframe(curve, query=True, valueChange=True) or []
            if ptk.MathUtils.keyed_every_frame(times, values):
                out.append(curve)
        return out

    @classmethod
    def _optimize_keys(
        cls,
        objects,
        value_tolerance,
        remove_flat_keys,
        remove_static_curves,
        simplify_keys,
        simplify_tolerance,
        recursive,
        quiet,
        stats,
        progress_callback,
        through_blends,
        on_delete=None,
        baked_only=False,
    ):
        """Body of :meth:`AnimUtils.optimize_keys`."""
        # Guard: Maya's lazy initialization (triggered on first use)
        # runs initialStartup.mel which can reset the scene time-unit
        # to Maya's default (film/24fps), rescaling all keyframe times.
        # Capture the time-unit now (before any cmds call) and restore
        # it at the end if it changed.
        _saved_time_unit = cmds.currentUnit(query=True, time=True)

        # The extremes sentinel carries no magnitude: the static/flat passes
        # keep the default tolerance.
        extremes = value_tolerance < 0
        if extremes:
            value_tolerance = 0.001

        if objects is None:  # the whole scene
            objects = cmds.ls(type="transform") or []
        # Convert the input objects into curves once (avoid 3 redundant calls)
        if isinstance(objects, str):
            objects = [objects]
        elif isinstance(objects, (list, tuple, set)):
            objects = [str(o) for o in objects]
        else:
            objects = [str(objects)]

        targets = cmds.ls(objects, flatten=True)
        anim_curves = cls.objects_to_curves(
            targets, recursive=recursive, through_blends=through_blends
        )
        if baked_only:
            anim_curves = cls._baked_curves(anim_curves)

        curves_before_count = len(anim_curves)
        # For ``stats`` alone, so counted only when asked for -- and off the
        # curves' own counts: ``keyframeCount`` walks each curve's keys, and
        # the scene exporter's calls run over thousands of dense fitted curves.
        keys_before_count = (
            sum(fn.numKeys for fn in cls._anim_curve_fns(anim_curves))
            if stats is not None
            else None
        )

        # Asked here once more: the passes would warn of a named curve one by one.
        free_curves = cls._free_curves(anim_curves, objects, whole=True)
        if not quiet:
            print(f"[optimize] Processing {len(free_curves)} curves...")
            if len(free_curves) < curves_before_count:
                print(
                    f"[optimize] {curves_before_count - len(free_curves)} curves left as "
                    "they are: locked, or of a quaternion rotation"
                )

        # Suspend viewport refresh for the duration of the optimization: in
        # interactive Maya per-operation viewport updates dominate wall-clock
        # time. Re-entrant, so a caller's own suspension (the scene exporter
        # holds one for the whole run) survives this call: a raw
        # refresh(suspend=False) here released it early.
        from mayatk.core_utils._core_utils import CoreUtils

        with CoreUtils.suspended_refresh():
            return cls._optimize_keys_inner(
                free_curves,
                asked_curves=anim_curves,
                value_tolerance=value_tolerance,
                remove_flat_keys=remove_flat_keys,
                remove_static_curves=remove_static_curves,
                simplify_keys=simplify_keys,
                simplify_tolerance=simplify_tolerance,
                quiet=quiet,
                keys_before_count=keys_before_count,
                curves_before_count=curves_before_count,
                stats=stats,
                _saved_time_unit=_saved_time_unit,
                progress_callback=progress_callback,
                extremes=extremes,
                on_delete=on_delete,
            )

    @classmethod
    def _optimize_keys_inner(
        cls,
        anim_curves,
        *,
        asked_curves,
        value_tolerance,
        remove_flat_keys,
        remove_static_curves,
        simplify_keys,
        simplify_tolerance,
        quiet,
        keys_before_count,
        curves_before_count,
        stats,
        _saved_time_unit,
        progress_callback=None,
        extremes=False,
        on_delete=None,
    ):
        # Recorded like any other edit, so one undo reverts the call: the
        # OpenMaya key edits go on the queue through UndoRecorder, and a batch
        # caller that wants no undo turns the queue off around its own run.
        # This used to run under undo_disabled(), which left Ctrl+Z to skip the
        # optimization and revert the edit BEFORE it, against the optimized
        # curves (measured 2026-09-14).
        _autokey_was_on = cmds.autoKeyframe(q=True, state=True)
        try:
            if _autokey_was_on:
                cmds.autoKeyframe(state=False)
            return cls.__optimize_keys_body(
                anim_curves,
                asked_curves=asked_curves,
                value_tolerance=value_tolerance,
                remove_flat_keys=remove_flat_keys,
                remove_static_curves=remove_static_curves,
                simplify_keys=simplify_keys,
                simplify_tolerance=simplify_tolerance,
                quiet=quiet,
                keys_before_count=keys_before_count,
                curves_before_count=curves_before_count,
                stats=stats,
                _saved_time_unit=_saved_time_unit,
                progress_callback=progress_callback,
                extremes=extremes,
                on_delete=on_delete,
            )
        finally:
            if _autokey_was_on:
                cmds.autoKeyframe(state=True)

    @classmethod
    def __optimize_keys_body(
        cls,
        anim_curves,
        *,
        asked_curves,
        value_tolerance,
        remove_flat_keys,
        remove_static_curves,
        simplify_keys,
        simplify_tolerance,
        quiet,
        keys_before_count,
        curves_before_count,
        stats,
        _saved_time_unit,
        progress_callback=None,
        extremes=False,
        on_delete=None,
    ):
        # on_delete(curve, frames): the keys every phase removes (each only
        # removes); frames None for a static curve deleted outright.
        static_curves_deleted = 0
        flat_keys_deleted = 0
        simplified_curves_count = 0

        # Phase 1: Remove static curves (if remove_static_curves is True)
        if progress_callback:
            progress_callback(0, 4, "Removing static curves")
        if remove_static_curves:
            static_curves = cls.get_static_curves(
                anim_curves, value_tolerance=value_tolerance
            )
            static_curves_deleted += len(static_curves)
            if static_curves:
                cmds.delete(static_curves)
                if on_delete is not None:
                    for curve in static_curves:
                        on_delete(curve, None)  # the whole curve went
                # Remove deleted curves from anim_curves list
                static_set = set(static_curves)
                anim_curves = [c for c in anim_curves if c not in static_set]

        # Phase 2: Simplify curves (if simplify_keys is True).
        # Before the flat pass: the reducer sees a curve at its keys alone, so a
        # hold the flat pass had emptied is one it could swing unseen.
        if progress_callback:
            progress_callback(1, 4, "Simplifying curves")
        simplified = set()
        if simplify_keys and not extremes:
            simplified.update(
                cls.simplify_curve(
                    anim_curves, value_tolerance=simplify_tolerance, on_delete=on_delete
                )
            )
            simplified_curves_count += len(simplified)

        # Phase 3: Remove redundant flat keys (if remove_flat_keys is True).
        # In extremes mode the smooth curves are reduced to their extrema with
        # refit tangents instead; only the stepped curves it leaves alone
        # still go through the flat-key pass.
        if progress_callback:
            progress_callback(
                2,
                4,
                "Reducing curves to extremes" if extremes else "Removing flat keys",
            )
        rebuilt_curves = set()
        extremes_stats: dict = {}
        flat_candidates = anim_curves
        if extremes:
            reduced = cls.reduce_to_extremes(
                anim_curves,
                value_tolerance=value_tolerance,
                recursive=False,
                quiet=True,
                # The deviation measure costs an evaluate per baked sample;
                # ask for it only when it will be printed or returned.
                stats=extremes_stats if (stats is not None or not quiet) else None,
                on_delete=on_delete,
            )
            rebuilt_curves.update(reduced)  # tangents already explicit
            flat_candidates = [c for c in anim_curves if c not in rebuilt_curves]
        if remove_flat_keys and flat_candidates:
            # A simplified curve is off by its tolerance already, so the flat pass has
            # what is left of its own, a hundredth at least for the holds the fit does
            # not read (stepped ones): with the whole of it again, motion capture ended
            # 1.6 tolerances off, for 1% fewer keys.
            left = max(value_tolerance - simplify_tolerance, 0.01 * value_tolerance)
            redundant_keys_to_delete = [
                found
                for curves, near in (
                    ([c for c in flat_candidates if c not in simplified], value_tolerance),
                    ([c for c in flat_candidates if c in simplified], left),
                )
                if curves
                for found in cls.get_redundant_flat_keys(
                    curves, value_tolerance=near, remove=True
                )
            ]
            flat_keys_deleted += sum(len(keys) for _, keys in redundant_keys_to_delete)
            if on_delete is not None:
                for curve, keys in redundant_keys_to_delete:
                    if keys:
                        on_delete(curve, list(keys))
            # The flat pass froze what these curves need for export -- every
            # survivor of a sparse curve, a per-frame-dense one's holds'
            # boundaries -- so Phase 4 skips them.
            rebuilt_curves.update(c for c, keys in redundant_keys_to_delete if keys)

        # Phase 4: Freeze auto tangent types to fixed.
        # Maya's auto tangent recomputes based on neighbors, which
        # produces correct results in Maya.  However FBX maps 'auto'
        # to eTangentAuto — a different algorithm that corrupts
        # sparse curves (after flat-key removal).  Freezing to 'fixed'
        # captures the exact current angle as eTangentUser.
        #
        # A PER-FRAME-DENSE curve is left alone: every tangent algorithm passes through
        # every sample, so at frame resolution 'auto' and 'fixed' describe
        # the same motion and eTangentAuto has no room to bend it.  The
        # freeze exists for SPARSE survivors -- the flat pass froze those at
        # rebuild and the extremes pass wrote theirs explicitly.  Measured:
        # freezing every tangent of every dense baked curve was 55% of a
        # flat pass (2.3 s of 4.2 s over 1130 curves x 300 keys; ~25 s at
        # 1580 x 1134).  A sparse hand-keyed curve still freezes as before.
        if progress_callback:
            progress_callback(3, 4, "Freezing tangents")
        auto_tangents_frozen = 0
        for curve in anim_curves:
            if curve in rebuilt_curves:  # frozen during rebuild
                continue
            if not cmds.objExists(curve):
                continue
            times = cmds.keyframe(curve, q=True, timeChange=True) or []
            if not times:
                continue
            if cls._is_per_frame_dense(times):
                continue
            out_types = cmds.keyTangent(curve, q=True, outTangentType=True) or []
            in_types = cmds.keyTangent(curve, q=True, inTangentType=True) or []

            for types_list, kw in [
                (out_types, {"outTangentType": "fixed"}),
                (in_types, {"inTangentType": "fixed"}),
            ]:
                # Group consecutive auto keys into time ranges for
                # batch keyTangent calls instead of per-key overhead.
                seg_start = None
                for i, tt in enumerate(types_list):
                    if tt == "auto":
                        if seg_start is None:
                            seg_start = i
                        auto_tangents_frozen += 1
                    elif seg_start is not None:
                        cmds.keyTangent(
                            curve,
                            time=(times[seg_start], times[i - 1]),
                            lock=False,
                            **kw,
                        )
                        seg_start = None
                if seg_start is not None:
                    cmds.keyTangent(
                        curve,
                        time=(times[seg_start], times[len(types_list) - 1]),
                        lock=False,
                        **kw,
                    )

        if progress_callback:
            progress_callback(4, 4, "Done")
        if not quiet:
            print(f"[optimize] {static_curves_deleted} static curves deleted")
            print(f"[optimize] {flat_keys_deleted} flat keys removed")
            print(f"[optimize] {simplified_curves_count} curves simplified")
            print(f"[optimize] {auto_tangents_frozen} auto tangents frozen")
            if extremes:
                print(
                    f"[optimize] {extremes_stats.get('reduced', 0)} curves reduced "
                    f"({extremes_stats.get('reduce_keys_removed', 0)} tweens removed, "
                    f"max deviation {extremes_stats.get('reduce_max_error', 0.0):.6f})"
                )

        # Restore time-unit if Maya init changed it during this call.
        if cmds.currentUnit(query=True, time=True) != _saved_time_unit:
            cmds.currentUnit(time=_saved_time_unit)

        surviving = [c for c in asked_curves if cmds.objExists(c)]

        if stats is not None:
            keys_after_count = sum(fn.numKeys for fn in cls._anim_curve_fns(surviving))
            stats.update(
                {
                    "keys_before": keys_before_count,
                    "keys_after": keys_after_count,
                    "curves_before": curves_before_count,
                    "curves_after": len(surviving),
                    "static_deleted": static_curves_deleted,
                    "flat_removed": flat_keys_deleted,
                    "simplified": simplified_curves_count,
                    "auto_frozen": auto_tangents_frozen,
                    **extremes_stats,
                }
            )

        return surviving
