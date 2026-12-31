# coding=utf-8
"""Shot Sequencer — manages per-shot animation with ripple editing.

Shots are contiguous keyframe ranges ("blocks") along the timeline.
Changing one shot's duration or position ripples downstream shots.
"""

import bisect
import contextlib
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    # Maya-soft: planner/tests import this module headless.
    cmds = None
    logging.getLogger(__name__).debug("maya.cmds unavailable — headless mode")


from pythontk import ShotSequencer as _ShotSequencerCore

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.anim_utils.shots._shots import (
    Detection,
    MayaShotsHost,
    ShotBlock,
    ShotStore,
)
from mayatk.anim_utils.shots._detection import CONTENT_ATTRS
from mayatk.anim_utils._tangents import _NEIGHBOUR_DERIVED_TANGENTS

# Half-width both key movers pad their envelope by, and therefore the
# tolerance membership adoption must use: adopting on a tighter window than
# the writer moves would list an object whose key the writer then leaves
# behind.  One constant so the two cannot drift.
_BATCH_MOVE_EPS = 1e-3

# Two poses count as the same pose below this.  Used only to decide whether
# samples converging on one frame can merge losslessly or must be refused.
_POSE_TOL = 1e-4

# Out-tangent types that hold their key's value across the whole segment that
# follows, so the segment's shape does not depend on any angle.
_STEP_TANGENTS = ("step", "stepnext")

# A tangent this close to horizontal is flat.  Degrees: Maya reports tangent
# angles in degrees, and an angle below this cannot bow a segment between two
# keys of equal value by anything an animator could see.
_FLAT_ANGLE_TOL = 1e-4

# ...and a tangent that MOVED by less than this did not really move: the one
# threshold of the shot system's tangent hold (``_hold_half``).  Holding a
# half converts it to ``fixed``, so it must sit above the float noise of
# Maya's own re-derivation -- measured 2026-10-11 over every production-scene
# op at gap 0 and 10, every drift the hold was asked about was 0 or under
# 1e-12 -- and below the smallest real one: a 1-frame slide of a production
# curve re-derived a slope by 0.003 degrees and played the shot 0.0004 off,
# which the old 0.01 let through.
_TANGENT_MOVED_TOL = 1e-6


# ---------------------------------------------------------------------------
# ShotSequencer
# ---------------------------------------------------------------------------


class ShotSequencer(_ShotSequencerCore):
    """Manages a :class:`ShotStore` and provides ripple editing and
    keyframe manipulation on top of it.

    The timeline operations themselves (define / ripple / slide / resize /
    insert / delete / merge / split / pad / respace / move sequences / fit)
    are the DCC-free :class:`pythontk.ShotSequencer` orchestration, shared
    with blendertk; this class supplies the Maya scene I/O it reaches
    through hooks (key movers and retimers, the boundary-sample ledger,
    gap holds, audio carriers, content scans).

    Parameters:
        shots: Initial shot list (creates an internal ShotStore).
        store: Existing ShotStore to wrap.  Takes precedence over *shots*.
    """

    #: The Maya store: scene persistence plus the Maya acquisition hooks.
    STORE_CLASS = ShotStore

    # ---- scene hooks (the pythontk ShotSequencer contract) ----------------

    def _scene_available(self) -> bool:
        """Maya is importable; headless (``cmds`` is ``None``) edits bounds only."""
        return cmds is not None

    def _curve_for_key(self, key: str) -> Optional[str]:
        """A ledger key is the anim curve's node name."""
        return key if cmds is None or cmds.objExists(key) else None

    def _keyed_curves(self, objects) -> List[Tuple[str, str]]:
        """Every curve that keys a channel of *objects*, whatever stands between
        (:meth:`AnimUtils.channel_curves`): what every edit carries.  A node's
        name is both the ledger's key and the curve."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        names = sorted(objects or ())
        if cmds is None or not names:
            return []
        curves = {crv for _plug, crv in AnimUtils.channel_curves(names)}
        return [(crv, crv) for crv in sorted(curves)]

    def _object_curves(self, obj: str, attr: Optional[str] = None) -> list:
        """:meth:`_anim_curves_of`, each beside its ledger key (its name)."""
        return [(crv, crv) for crv in self._anim_curves_of(obj, attr)]

    def _content_curves(self, obj: str) -> List[Tuple[str, str]]:
        """*obj*'s anim curves that drive a content channel.

        The per-node form of :meth:`_find_keyed_transforms`'s map -- one
        node's curves rather than a scene-wide one -- so the motion test and
        the mark scan read the same channels.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        matches = cmds.ls(obj, long=True)
        channels = matches and AnimUtils.channel_curves(
            self._disambiguate_matches(matches)
        )
        return [
            (crv, crv)
            for crv in dict.fromkeys(
                crv
                for plug, crv in channels or ()
                if plug.rsplit(".", 1)[-1] in CONTENT_ATTRS
            )
        ]

    def _object_key_times(self, obj: str, window=None) -> List[float]:
        """``keyframe -query`` over the node, which reads its layers' keys too."""
        span = {} if window is None else {"time": tuple(window)}
        return sorted(set(cmds.keyframe(obj, q=True, timeChange=True, **span) or []))

    @staticmethod
    def _key_times(curve: str, window=None) -> List[float]:
        if window is not None and window[0] > window[1]:
            return []  # Maya reads the frames between the two
        span = {} if window is None else {"time": tuple(window)}
        return sorted(cmds.keyframe(curve, q=True, timeChange=True, **span) or [])

    @staticmethod
    def _key_values(curve: str, lo: float, hi: float) -> List[float]:
        return cmds.keyframe(curve, q=True, time=(lo, hi), valueChange=True) or []

    @staticmethod
    def _key_shapes(curve: str, lo: float, hi: float) -> List[Tuple[bool, str, str]]:
        """A half is level by its tangent ANGLE, whatever its type."""

        def read(flag: str) -> list:
            return cmds.keyTangent(curve, q=True, time=(lo, hi), **{flag: True}) or []

        def half(kind: str, angle: float) -> str:
            if abs(float(angle)) <= _FLAT_ANGLE_TOL:
                return "level"
            return "derived" if kind in _NEIGHBOUR_DERIVED_TANGENTS else "set"

        return [
            (out_kind in _STEP_TANGENTS, half(in_kind, in_ang), half(out_kind, out_ang))
            for in_kind, in_ang, out_kind, out_ang in zip(
                read("inTangentType"),
                read("inAngle"),
                read("outTangentType"),
                read("outAngle"),
            )
        ]

    @staticmethod
    def _holds_past(curve: str, last: bool) -> bool:
        """Constant infinity (0) on that side."""
        return cmds.getAttr(f"{curve}.{'post' if last else 'pre'}Infinity") == 0

    @staticmethod
    def _repeats_keys(curve: str) -> bool:
        """Cycle, cycle with offset or oscillate (3, 4, 5) on either side."""
        return any(
            cmds.getAttr(f"{curve}.{side}Infinity") in (3, 4, 5)
            for side in ("pre", "post")
        )

    @staticmethod
    def _curve_moves_in(curve: str, lo: float, hi: float) -> bool:
        return Detection.curve_moves_in(curve, lo, hi)

    @staticmethod
    def _plays(curve: str, frames: List[float]) -> List[float]:
        """Through ``MFnAnimCurve``, four times as fast as ``cmds.keyframe``;
        its radians and centimeters put in the unit the keys are read in."""
        import maya.api.OpenMaya as om
        import maya.api.OpenMayaAnim as oma

        sel = om.MSelectionList()
        try:
            sel.add(curve)
            fn = oma.MFnAnimCurve(sel.getDependNode(0))
        except (RuntimeError, TypeError):
            return [0.0] * len(frames)  # gone, or not a curve this API reads
        unit, scale = om.MTime.uiUnit(), 1.0
        if fn.animCurveType == fn.kAnimCurveTA:
            scale = om.MAngle(1.0).asUnits(om.MAngle.uiUnit())
        elif fn.animCurveType == fn.kAnimCurveTL:
            scale = om.MDistance(1.0).asUnits(om.MDistance.uiUnit())
        return [fn.evaluate(om.MTime(float(t), unit)) * scale for t in frames]

    @staticmethod
    def _open_curves(curves) -> list:
        """Not one whose keys are locked, whose layer is, or that is a
        reference's while the preference that lets those be edited is off:
        Maya's own edit of its node writes none, and says nothing."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        curves = list(curves)
        shut = AnimUtils._locked_layer_curves(curves)
        curves = [c for c in curves if c not in shut]
        if curves and not cmds.animDisplay(q=True, refAnimCurvesEditable=True):
            theirs = set(cmds.ls(curves, referencedNodes=True) or ())
            curves = [c for c in curves if c not in theirs]
        return [c for c in curves if cmds.getAttr(f"{c}.keyTimeValue", settable=True)]

    def _half_held(self, lo, hi, obj=None, attr=None) -> str:
        """Keys on a locked layer; or, of a channel on layers, some that Maya
        keeps (:meth:`_keeps_keys`: a reference's, say) beside some it moves.
        A channel it keeps whole stays whole, as one with no layer does."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        if not cmds.animLayer(q=True, root=True):
            return ""  # no layers in the scene
        channels: Dict[str, list] = {}
        for plug, crv in AnimUtils.channel_curves(
            self._content_objects() if obj is None else self._keyed_node(obj, attr)
        ):
            if getattr(attr, "curve", crv) == crv:
                channels.setdefault(plug, []).append(crv)
        shut = AnimUtils._locked_layer_curves({c for crvs in channels.values() for c in crvs})
        for plug, crvs in channels.items():
            if len(crvs) == 1 and crvs[0] not in shut:
                continue
            crvs = [c for c in crvs if self._key_times(c, (lo, hi))]
            layer = next((shut[c] for c in crvs if c in shut), None)
            if layer:
                return (
                    f"Nothing was changed: {plug} has keys here on {layer}, a "
                    "locked animation layer. Unlock it first."
                )
            takes = self._open_curves(crvs) if len(crvs) > 1 else crvs
            kept = [c for c in crvs if c not in takes]
            if kept and len(kept) < len(crvs):
                return (
                    f"Nothing was changed: {plug} is on animation layers, and its "
                    f"keys on {kept[0]} are locked or a reference's. They would "
                    "stay while the others move. Make them editable first."
                )
        return ""

    @staticmethod
    def _cut_keys(curve: str, lo: float, hi: float) -> bool:
        """``cutKey``: with its last key the curve node goes too, and its
        connection along with it.  Where the keys are locked it cuts nothing
        and does not say so, so they are counted again."""
        window = {"q": True, "time": (lo, hi), "keyframeCount": True}
        held = cmds.keyframe(curve, **window)
        if not held:
            return False
        try:
            cmds.cutKey(curve, time=(lo, hi), clear=True)
        except RuntimeError:
            return False  # refused -- leave it as it was
        return not cmds.objExists(curve) or cmds.keyframe(curve, **window) < held

    def _copy_keys(self, key: str, curve: str, times: list, delta: float) -> int:
        """Whole records (:meth:`_snapshot_curve_keys` /
        :meth:`_restore_curve_keys`: value, tangents, breakdown)."""
        eps = _BATCH_MOVE_EPS
        # A run is one snapshot; hand-picked keys are taken one by one, so a
        # key between two of them stays behind.
        spans = (
            [(min(times) - eps, max(times) + eps)]
            if self._is_contiguous_run(curve, times)
            else [(t - eps, t + eps) for t in sorted(times)]
        )
        weighted, records = False, []
        for span in spans:
            w, recs = self._snapshot_curve_keys(curve, span)
            weighted = weighted or w
            records.extend(recs)
        if records:
            self._clear_destination(
                curve, [r["time"] for r in records], delta, ledger=self.ledger
            )
            self._restore_curve_keys(curve, records, weighted, delta)
        return len(records)

    def _remember_keys(self, curve: str, beside):
        times = self._key_times(curve)
        near = {i for t in beside for at in [bisect.bisect_left(times, t)] for i in (at - 1, at)}
        eps = _BATCH_MOVE_EPS
        held = [
            self._snapshot_curve_keys(curve, (times[i] - eps, times[i] + eps))
            for i in sorted(near)
            if 0 <= i < len(times)
        ]

        def as_it_was() -> None:
            for weighted, records in held:
                self._restore_curve_keys(curve, records, weighted)

        return as_it_was

    @staticmethod
    def _driven_plug(curve: str) -> Optional[str]:
        """The first plug *curve* drives."""
        return (cmds.listConnections(curve, plugs=True, d=True, s=False) or [None])[0]

    def _insert_pins(self, wanted) -> Tuple[List[Tuple[str, float]], int]:
        """Maya's own ``setKeyframe -insert`` (:meth:`AnimUtils.insert_keys`),
        for the frames :meth:`_pinnable_frames` says it can key, the curves
        wanting the same frames in one call.  Almost every seam offered is
        already pinned or held: measured 2026-10-11 on a production assembly,
        190 ``insert_keys`` calls per New Shot -- 1.0 s of 1.5 -- inserted
        nothing."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        batches: Dict[tuple, list] = {}
        shut = AnimUtils._locked_layer_curves([crv for _key, crv, _frames in wanted])
        for _key, crv, frames in wanted:
            frames = () if crv in shut else tuple(self._pinnable_frames(crv, frames))
            if frames:
                batches.setdefault(frames, []).append(crv)
        return [
            pin
            for frames, curves in batches.items()
            for pin in AnimUtils.insert_keys(curves, frames, report=True)
        ], 0

    def _motion_segments(
        self, nodes, shot, ignore, motion_rate, ignore_holds
    ) -> List[Dict[str, Any]]:
        from mayatk.anim_utils.segment_keys import SegmentKeys

        segments = SegmentKeys.collect_segments(
            nodes,
            split_static=True,
            ignore=ignore,
            time_range=(shot.start, shot.end),
            ignore_holds=ignore_holds,
            ignore_visibility_holds=True,
            motion_only=True,
            motion_rate=motion_rate,
        )
        for seg in segments:  # callers historically passed nodes
            seg["obj"] = str(seg["obj"])
        return segments

    def _audio_events(self) -> dict:
        if cmds is None:
            return {}
        from mayatk.audio_utils._audio_utils import AudioUtils

        return AudioUtils.read_all_events()

    def _is_gap_hold(self, curve: str, t: float, claim) -> bool:
        """Still a ``step`` out, on the key the claim describes."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        tt = (t, t)
        kind = cmds.keyTangent(curve, q=True, time=tt, outTangentType=True) or [""]
        if kind[0] != "step":
            return False
        value = cmds.keyframe(curve, q=True, time=tt, valueChange=True) or [0.0]
        in_kind, *in_half = AnimUtils.tangent_half(curve, t, "in")
        return self.ledger.is_same_key(claim, in_kind, value[0], in_half=in_half)

    def _take_back_hold(self, curve: str, t: float, claim) -> None:
        """The out tangent as it was -- a fixed one's angle and weight, which
        the step discarded -- and a derived in half free to derive again: no
        longer a seam, nothing holds it (maintainer 2026-10-11)."""
        tt = (t, t)
        in_type, out_type = claim[:2]
        self._try_key_tangent(
            curve, tt, {"outTangentType": self._own_tangent_type(out_type)}
        )
        if out_type == "fixed" and claim.out_half is not None:
            angle, weight = claim.out_half[:2]
            self._try_key_tangent(curve, tt, {"lock": False})
            self._try_key_tangent(curve, tt, {"outWeight": weight})
            self._try_key_tangent(curve, tt, {"outAngle": angle})
        elif out_type == "fixed":
            self._restore_fixed_out_tangent(curve, t)  # format 1
        if claim.in_half is not None and in_type in _NEIGHBOUR_DERIVED_TANGENTS:
            self._try_key_tangent(curve, tt, {"inTangentType": in_type})

    def _content_batch(self):
        """One audio batch around a multi-step edit, so derived DG audio nodes
        re-render exactly once."""
        from mayatk.audio_utils._audio_utils import AudioUtils

        return AudioUtils.batch()

    def _move_audio_sequence(self, seq: Dict[str, Any], delta: float) -> None:
        """Shift one audio track's events inside the sequence's range."""
        from mayatk.audio_utils._audio_utils import AudioUtils

        with AudioUtils.batch() as b:
            tids = AudioUtils.shift_keys_in_range(
                seq["start"],
                seq["end"],
                delta,
                track_ids=[seq["obj"]],
                ledger=self.ledger,
            )
            if tids:
                b.mark_dirty(tids)

    def _curves_keyed_in(self, objects, window) -> list:
        """``(object, times, plays)`` for each curve of *objects* the animator
        keyed inside *window*: those key times, and the value the curve plays
        at a frame.  Read through ``MFnAnimCurve`` in one pass: asked object by
        object (:meth:`_animator_times_in`), 540 objects took 8 seconds."""
        import maya.api.OpenMaya as om
        from mayatk.anim_utils._anim_utils import AnimUtils

        names = sorted(set(cmds.ls(sorted(objects or ()), long=True) or []))
        if not names:
            return []
        owners: Dict[str, str] = {}
        for plug, crv in AnimUtils.channel_curves(names):
            owners.setdefault(crv, plug.split(".", 1)[0])
        unit = om.MTime.uiUnit()
        lo, hi = window
        eps = self.ledger.eps
        out = []
        for crv, fn in zip(owners, AnimUtils._anim_curve_fns(owners)):
            count = fn.numKeys
            if not count:
                continue
            i = max(0, fn.findClosest(om.MTime(lo, unit)) - 1)
            times = []
            while i < count:
                t = fn.input(i).asUnits(unit)
                if t > hi:
                    break
                if t >= lo:
                    times.append(t)
                i += 1
            if times:
                claimed = self.ledger.key_times(crv)
                times = [t for t in times if not any(abs(t - k) <= eps for k in claimed)]
            if not times:
                continue

            def plays(frame, fn=fn) -> float:
                return fn.evaluate(om.MTime(float(frame), unit))

            out.append((owners[crv], times, plays))
        return out

    # ---- helpers ---------------------------------------------------------

    @staticmethod
    def _find_keyed_transforms(
        start: float,
        end: float,
        value_tolerance: float = 1e-4,
        require_motion: bool = True,
        evaluated: bool = False,
    ) -> List[str]:
        """Return names of all transforms that MOVE in [start, end].

        Only content attributes count (``Detection.CONTENT_ATTRS``: the
        standard transform/visibility channels and the render-effect
        channels) — any other custom attribute (e.g. ``audio_trigger``) is
        ignored so marker objects don't appear as scene content.

        Membership needs motion: at least one standard curve whose values
        vary by more than *value_tolerance* inside the range.  Keys alone
        are not content -- a baked rig carries a key on every frame of every
        shot and holds still through most of them.  Measured on a production
        assembly: 531 of the 603 memberships across 12 shots were objects
        whose keys in that shot were all flat (forty proxy joints in every
        shot), and every one of them drew a track.  Discovery used to accept
        any key in range so a hold-only object would not be stranded when
        its shot moved; the movers now carry the whole keyed content of an
        envelope whatever the list says (:meth:`_content_objects`), so that
        guarantee no longer needs the list.  ``require_motion=False`` is the
        old rule, for a caller that wants every keyed object.  *evaluated*
        is ``Detection.curve_moves_in``'s: the curve's values at the range's
        ends count too (the frames a bound hands over).
        """
        import maya.cmds as cmds
        from mayatk.anim_utils.shots._shots import Detection

        transform_curves = Detection._map_standard_curves_to_transforms()
        if not transform_curves:
            return []

        result = []
        for xform, crvs in sorted(transform_curves.items()):
            for crv in crvs:
                if require_motion:
                    hit = Detection.curve_moves_in(
                        crv, start, end, value_tolerance, evaluated=evaluated
                    )
                else:
                    hit = bool(
                        cmds.keyframe(
                            crv, q=True, time=(start, end), keyframeCount=True
                        )
                    )
                if hit:
                    result.append(xform)
                    break
        return result

    def _member_names(self, shot: ShotBlock, names: List[str]) -> tuple:
        """``(listed, unlisted)`` matched by NODE: a member stored as a short
        name and the long path a scan found are one object, so the long one
        is neither added again nor missed when the stored one is re-decided."""
        if cmds is None:
            return super()._member_names(shot, names)
        by_node: dict = {}
        for member in shot.objects:
            for path in cmds.ls(member, long=True) or []:
                by_node.setdefault(path, member)
        listed: list = []
        unlisted: list = []
        for name in names:
            paths = cmds.ls(name, long=True) or [name]
            member = next((by_node[p] for p in paths if p in by_node), None)
            if member is None:
                unlisted.append(name)
            elif member not in listed:
                listed.append(member)
        return listed, unlisted

    # ---- manual definition -----------------------------------------------

    @staticmethod
    def _disambiguate_matches(matches: list) -> str:
        """Pick a single node from several same-named DAG matches.

        Shared disambiguation policy: prefer the match carrying anim
        curves — that's the node a shot actually animates — else fall
        back to the first.  *matches* must be non-empty.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        for m in matches if len(matches) > 1 else ():
            if AnimUtils.channel_curves(m):
                return m
        return matches[0]

    @staticmethod
    def _shot_nodes(shot: ShotBlock) -> list:
        """Return validated, unambiguous names for a shot's objects.

        Non-existent names are dropped.  A name that resolves to a single
        scene node is returned in its stored form (callers historically
        pass short names; downstream consumers like SegmentKeys roundtrip
        those names back into segment dicts).

        A stored short name can turn **non-unique** when the scene later
        gains a second node with the same leaf name (duplicate, import,
        namespace merge).  ``cmds.objExists`` still reports such a name as
        valid, but handing it to a query that demands a unique node
        (``cmds.listConnections`` et al. inside ``SegmentKeys``) raises
        ``More than one object matches name``.  Resolve those to one long
        DAG path via :meth:`_disambiguate_matches` so no ambiguous name
        ever reaches the segment collector.
        """
        import maya.cmds as cmds

        if not shot.objects:
            return []
        nodes: list = []
        for n in shot.objects:
            matches = cmds.ls(n, long=True) or []
            if not matches:
                continue  # non-existent → drop
            if len(matches) == 1:
                nodes.append(n)  # unique → preserve stored form
            else:
                nodes.append(ShotSequencer._disambiguate_matches(matches))
        return nodes

    @staticmethod
    def _renamed_target(leaf: str, memo: Optional[dict] = None):
        """Curve-name rename lookup, memoised across one reconcile pass.

        Every miss otherwise costs a full ``cmds.ls(type="animCurve")`` DG
        scan — and since reconciliation now KEEPS what it cannot resolve,
        those misses recur on every refresh, once per member.  The ``None``
        key caches the scan itself (never a valid leaf name).
        """
        from mayatk.anim_utils.shots._shots import Detection

        if memo is None:
            return Detection.transform_from_curve_names(leaf)
        if leaf not in memo:
            curves = memo.get(None)
            if curves is None:
                import maya.cmds as cmds

                curves = memo[None] = cmds.ls(type="animCurve") or []
            memo[leaf] = Detection.transform_from_curve_names(leaf, curves=curves)
        return memo[leaf]

    @staticmethod
    def _resolved_name(name: str, rename_memo=None) -> Optional[str]:
        """The long path *name* should now be stored by, or ``None`` to keep it.

        A name that answers to ONE node is stored as that node's long path.  A
        build keeps a doc name it cannot resolve as written, and once the node
        exists the scene scan -- which names nodes by long path -- adds it
        beside that name: one object, two members, shipped twice.  A name that
        answers to several nodes is kept: which one the doc meant is a finding
        (Assess's ``ambiguous_object``), never a silent pick.

        A name that answers to nothing is a stale path (a parent renamed):
        re-resolved by its leaf; when the leaf is gone too -- the object itself
        was renamed -- through :meth:`Detection.transform_from_curve_names`,
        which follows the anim curves Maya named after the old node.  What
        resolves to nothing is **kept as stored**: "renamed" and "deleted" are
        indistinguishable from a name alone, this runs unattended on every
        refresh, and an unresolvable name is inert (every consumer filters
        through :meth:`_shot_nodes` / ``cmds.ls``) while dropping it destroys
        the shot's record of its own content.  Pruning belongs to an explicit,
        user-driven action.  (blendertk holds the same line: its
        ``follow_renames`` keeps what resolves to nothing, leaving deletions to
        ``assess``.)
        """
        import maya.cmds as cmds

        matches = cmds.ls(name, long=True) or []
        if len(matches) == 1:
            return None if matches[0] == name else matches[0]
        if matches:
            return None
        # A doc name the scene holds only inside a namespace (a referenced
        # asset, ``AC:door_geo`` for ``door_geo``): the store's own lookup
        # (``ShotStore.member_nodes``, answered by its host), so a build and a
        # reconcile agree.  Unkeyed it had no curve to follow and was never
        # re-pointed (BACKLOG 2026-10-10).
        matches = MayaShotsHost.member_nodes(name)
        if len(matches) == 1:
            return matches[0]
        if matches:
            return None
        leaf = CoreUtils.leaf_name(name)
        matches = cmds.ls(leaf, long=True, type="transform") or []
        if len(matches) == 1:
            return matches[0]
        if matches:
            return ShotSequencer._disambiguate_matches(matches)
        return ShotSequencer._renamed_target(leaf, rename_memo)

    def reconcile_all_shots(self) -> bool:
        """Point every name the store holds an object by at the node it is now.

        Call once per refresh cycle *before* segment collection, so the store
        and the scan name each node alike.  Re-pointing only -- membership is
        never dropped (:meth:`_resolved_name`) -- and through
        ``ShotStore.rename_members``, so a pin and the hidden / locked state
        follow their member (a pin left on a stale path keeps nothing).

        Returns ``True`` if anything was re-pointed.
        """
        rename_memo: dict = {}  # shared across the pass — see _renamed_target
        renames = {}
        for name in sorted(self.store.held_names()):
            resolved = self._resolved_name(name, rename_memo)
            if resolved:
                renames[name] = resolved
        return self.store.rename_members(renames)

    # ---- automatic shot detection ----------------------------------------

    def detect_shots(
        self,
        objects: Optional[List[str]] = None,
        gap_threshold: float = 5.0,
        ignore: Optional[str] = None,
        motion_rate: float = 1e-3,
        min_duration: float = 2.0,
    ) -> List[Dict[str, Any]]:
        """Detect shot boundaries from existing animation on *objects*.

        Delegates to :func:`~mayatk.anim_utils.shots._shots.detect_shot_regions`
        for the actual clustering.  Flat/constant-value intervals are
        always excluded.

        Parameters:
            objects: Transform node names to scan.  If ``None``, all
                transforms with animation curves are discovered.
            gap_threshold: Minimum gap (frames) between clusters to
                split them into separate shots.
            ignore: Attribute pattern(s) to exclude.
            motion_rate: Per-frame rate-of-change threshold.
            min_duration: Minimum shot duration in frames.

        Returns:
            A list of candidate shot dicts, each with ``"name"``,
            ``"start"``, ``"end"``, and ``"objects"`` keys — suitable
            for passing to :meth:`define_shot`.
        """
        return Detection.detect_shot_regions(
            objects=objects,
            gap_threshold=gap_threshold,
            ignore=ignore,
            motion_rate=motion_rate,
            min_duration=min_duration,
        )

    # ---- per-object keyframe editing -------------------------------------

    def _keyed_node(self, obj: str, attr: Optional[str]) -> List[str]:
        """``[obj]``, or ``[obj.attr]``, by the path of the one *obj* names that
        carries anim curves (:meth:`_disambiguate_matches`); ``[]`` when it is
        gone."""
        matches = cmds.ls(obj, long=True)
        if not matches:
            return []
        return [self._disambiguate_matches(matches) + (f".{attr}" if attr else "")]

    def _anim_curves_of(self, obj: str, attr: Optional[str]) -> List[str]:
        """The anim curves keying ``obj.attr``, or every channel of *obj*
        (:meth:`AnimUtils.channel_curves`), or the one *attr* itself names (one
        layer's row, ``SequencerHost.attribute_curves``); an absent plug is no
        curves."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        one = getattr(attr, "curve", None)
        if one is not None:
            return [one] if cmds.objExists(one) else []

        channels = AnimUtils.channel_curves(self._keyed_node(obj, attr))
        return sorted({crv for _plug, crv in channels})

    # ---- key motion primitives -------------------------------------------
    #
    # Moving keys and re-creating them are NOT equivalent: a re-created key is
    # born with default tangents, so a cut-and-recreate silently discards the
    # hand-tuned angles, weights, lock flags and breakdown markers that make a
    # curve look the way an animator left it.  Everything below therefore
    # prefers a real move (`keyframe -e -relative -timeChange -option over`,
    # which carries the whole key record) and falls back to cut-and-recreate --
    # with a FULL state snapshot/restore -- only for the two things a move
    # cannot express: a sparse selection inside a span, and a key landing
    # exactly on a frame that another key is keeping.

    #: Per-key tangent properties captured for a full-fidelity snapshot.
    #: ``keyTangent -q`` returns one entry per key in the queried range for
    #: each of these, in time order.
    _TANGENT_PROPS = (
        "inAngle",
        "outAngle",
        "inWeight",
        "outWeight",
        "inTangentType",
        "outTangentType",
        "weightLock",
        "lock",
    )

    @classmethod
    def _destination_occupied(
        cls, crv: str, times: list, delta: float, eps: float = 1e-3
    ) -> bool:
        """True when a moved key would land exactly on a key that is staying put.

        ``keyframe(edit=True, relative=True, option="over")`` slides keys past
        neighbors happily — but two keys cannot share a frame, so an exact
        landing makes Maya nudge the arrival a hair short of the occupant,
        leaving a sub-frame twin instead of the intended overwrite.  That is
        the one case the move cannot express, and the only one that needs the
        cut-and-recreate path (whose ``setKeyframe`` overwrites, which is what
        a move onto an occupied frame should do).
        """
        stationary = cls._keys_besides(cls._key_times(crv), times, eps)
        return any(
            cls._nearest_index(stationary, t + delta, eps) is not None for t in times
        )

    @classmethod
    def _snapshot_curve_keys(cls, crv: str, time_range: tuple) -> tuple:
        """Capture ``(weighted, records)`` for every key of *crv* in *time_range*.

        Each record holds the value, every entry of :attr:`_TANGENT_PROPS` and
        the breakdown flag — i.e. everything :meth:`_restore_curve_keys` needs
        to rebuild the key exactly as it was.  ``weighted`` is the curve-level
        ``weightedTangents`` state, which has to be re-applied first because a
        curve re-created by ``setKeyframe`` is born unweighted.
        """
        times = cmds.keyframe(crv, q=True, time=time_range) or []
        if not times:
            return False, []
        vals = cmds.keyframe(crv, q=True, time=time_range, valueChange=True) or []
        props = {
            name: (cmds.keyTangent(crv, q=True, time=time_range, **{name: True}) or [])
            for name in cls._TANGENT_PROPS
        }
        breakdowns = cmds.keyframe(crv, q=True, time=time_range, breakdown=True) or []
        weighted = bool(
            (cmds.keyTangent(crv, q=True, weightedTangents=True) or [False])[0]
        )

        records = []
        for i, t in enumerate(times):
            rec = {
                "time": t,
                "value": vals[i] if i < len(vals) else 0.0,
                "breakdown": any(abs(t - b) < 1e-6 for b in breakdowns),
            }
            for name, seq in props.items():
                if i < len(seq):
                    rec[name] = seq[i]
            records.append(rec)
        return weighted, records

    @classmethod
    def _restore_curve_keys(
        cls, target: str, records: list, weighted: bool, delta: float = 0.0
    ) -> None:
        """Re-create *records* on *target*, each shifted by *delta*.

        *target* is the anim curve, or the driven plug when ``cutKey`` deleted
        the curve along with its last key.

        Order matters: setting an angle on a key converts its tangent type to
        ``fixed``, so angles/weights go on FIRST and the recorded types are
        re-applied afterwards (a derived type then recomputes its own angle,
        which is what it did originally).  Locks are cleared up front because
        a locked tangent silently ignores angle and weight edits.
        """
        if not records:
            return
        for rec in records:
            cmds.setKeyframe(target, time=rec["time"] + delta, value=rec["value"])
        if weighted:
            cmds.keyTangent(target, edit=True, weightedTangents=True)

        for rec in records:
            tt = (rec["time"] + delta,) * 2
            # ``weightLock`` is rejected outright on a non-weighted curve, so
            # each lock is cleared on its own rather than as one edit.
            cls._try_key_tangent(target, tt, {"lock": False})
            cls._try_key_tangent(target, tt, {"weightLock": False})
            for group in (
                ("inAngle", "outAngle"),
                ("inWeight", "outWeight"),
                ("inTangentType", "outTangentType"),
                ("weightLock",),
                ("lock",),
            ):
                kw = {n: rec[n] for n in group if n in rec}
                if "outTangentType" in kw and rec.get("outWeight") == 0.0:
                    # No length, on a key once stepped: a step alone gives it.
                    cls._try_key_tangent(target, tt, {"outTangentType": "step"})
                if kw:
                    cls._try_key_tangent(target, tt, kw)
            if rec["breakdown"]:
                cmds.keyframe(target, edit=True, time=tt, breakdown=True)

    @staticmethod
    def _try_key_tangent(target: str, time_tuple: tuple, kwargs: dict) -> None:
        """``keyTangent`` edit that tolerates a property the curve won't take.

        Weights on an unweighted curve and angles on a stepped tangent are
        both rejected; neither is worth aborting the whole restore for.
        """
        try:
            cmds.keyTangent(target, edit=True, time=time_tuple, **kwargs)
        except RuntimeError:
            pass

    @classmethod
    def _hold_interior_tangents(
        cls,
        crv: str,
        times: list,
        delta: float,
        eps: float = _BATCH_MOVE_EPS,
        ledger=None,
        ledger_key: Optional[str] = None,
    ) -> Callable[[], int]:
        """Snapshot the run's INTERIOR-facing boundary tangents; return a restore.

        A moved run has two boundary tangents that face inward -- the first
        key's OUT and the last key's IN -- and those shape spans that live
        entirely inside the run.  A rigid slide moves both of their endpoints
        together, so the motion they describe cannot have changed and must
        come out identical.

        Maya disagrees, because a derived tangent (see
        :attr:`_NEIGHBOUR_DERIVED_TANGENTS`) is ONE unbroken slope computed
        from the keys on both sides.  Slide the run away from whatever
        precedes it and that outside key -- which did not move, and is not
        part of the run -- re-computes the inward half too, quietly reshaping
        the segment's own animation.  Measured: a three-key run slid 20
        frames came out with its first interior span 0.086 units off and its
        tangent down from 13.13 to 9.93 degrees, and on a production assembly
        the same effect walked one key from 2.12 to 0.81 degrees over four
        drags -- "the dragged segment's starting key tangent went flat".

        Only the inward half is held (:meth:`_hold_half`), and only when it
        actually moved.

        Returns a zero-argument callable (the number of halves it held).
        """
        moving = sorted(times)
        if len(moving) < 2:
            return lambda: 0  # a lone key has no interior to protect
        held = cls._held_halves(
            crv, ((moving[0], "out"), (moving[-1], "in")), delta, eps
        )
        return lambda: cls._hold_halves(held, eps=eps)

    @staticmethod
    def _derived_half(
        crv: str, t: float, half: str, kinds: tuple = _NEIGHBOUR_DERIVED_TANGENTS
    ) -> Optional[Tuple[float, float]]:
        """``(angle, weight)`` of *half* of *crv*'s key at *t* when its type is
        one of *kinds* -- by default the ones Maya re-derives from both
        neighbors (:attr:`_NEIGHBOUR_DERIVED_TANGENTS`), the halves a move or
        a split disturbs -- else ``None``.  Read through
        :meth:`AnimUtils.tangent_half`."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        got = AnimUtils.tangent_half(crv, t, half)
        return (got[1], got[2]) if got and got[0] in kinds else None

    @classmethod
    def _held_halves(
        cls,
        crv: str,
        halves,
        delta: float = 0.0,
        eps: float = _BATCH_MOVE_EPS,
        kinds: tuple = _NEIGHBOUR_DERIVED_TANGENTS,
    ) -> list:
        """``[(crv, t + delta, half, (angle, weight)), ...]`` for each ``(t,
        half)`` of *halves* whose type is one of *kinds*: what
        :meth:`_hold_halves` puts back once the key has moved by *delta*.

        The key's ACTUAL time is read first: a time can reach here from a
        widget's drag record as readily as from a curve query, and the two
        agree only to rounding -- an exact-time read would come back empty
        and silently skip the hold."""
        held = []
        for t, half in halves:
            src = cls._key_time_at(crv, t, eps)
            got = None if src is None else cls._derived_half(crv, src, half, kinds)
            if got is not None:
                held.append((crv, src + delta, half, got))
        return held

    @classmethod
    def _hold_halves(
        cls,
        held,
        tol: float = _TANGENT_MOVED_TOL,
        kinds: Optional[tuple] = None,
        eps=_BATCH_MOVE_EPS,
    ) -> int:
        """:meth:`_hold_half` over :meth:`_held_halves`' list; the number held."""
        return sum(
            cls._hold_half(crv, t, half, angle_weight, tol, kinds, eps)
            for crv, t, half, angle_weight in held
        )

    @classmethod
    def _hold_half(
        cls,
        crv: str,
        t: float,
        half: str,
        held: Tuple[float, float],
        tol: float = _TANGENT_MOVED_TOL,
        kinds: Optional[tuple] = None,
        eps: float = _BATCH_MOVE_EPS,
    ) -> int:
        """Put *held* ``(angle, weight)`` back on *half* of *crv*'s key within
        *eps* of *t* where it drifted past *tol* -- a negative *tol* holds it
        whatever (a freeze) -- and return 1, else 0.

        The ONE tangent hold of the shot system: the drag's interior hold, the
        plan writer's boundary hold, a split's held halves and the respace's
        hold freeze all end here.  It BREAKS the tangent first, so the other
        half (facing the gap, or a new neighbor, which genuinely changed)
        keeps its own type and stays derived; a half that did not really move
        keeps its type too.  The weight is compared, and put back where it
        drifted, only on a weighted curve (an unweighted one reports a fixed
        1.0); setting the angle has never been seen to move it -- the drag
        hold, which never set it, kept every weight of four derived types
        exact (2026-10-11).  *kinds*: hold only while the half's current type
        is one of them (a pin or a copy set outright since is its own now).
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        landed = cls._key_time_at(crv, t, eps)
        now = None if landed is None else AnimUtils.tangent_half(crv, landed, half)
        if now is None or (kinds is not None and now[0] not in kinds):
            return 0
        angle, weight = held
        tt = (landed, landed)
        weighted, out_type, whole = cmds.keyTangent(
            crv, q=True, time=tt, weightedTangents=True, outTangentType=True, lock=True
        )
        if (
            tol >= 0
            and abs(now[1] - angle) <= tol
            and not (weighted and abs(now[2] - weight) > tol)
        ):
            return 0  # Maya left it alone, so leave the type alone too
        # Maya's own undo and redo ask two things.  Undoing the unlock of a
        # broken key makes it whole; and a redo loses an in angle set where the
        # curve goes on straight (this key's out half and the next key's in both
        # linear), so the out half is fixed while the angle is set.
        straight = half == "in" and out_type == "linear"
        if whole:
            cls._try_key_tangent(crv, tt, {"lock": False})
        if straight:
            cls._try_key_tangent(crv, tt, {"outTangentType": "fixed"})
        cls._try_key_tangent(crv, tt, {f"{half}Angle": angle})
        if straight:
            cls._try_key_tangent(crv, tt, {"outTangentType": "linear"})
        if weighted:  # read after the angle is set, in case it moved the weight
            after = AnimUtils.tangent_half(crv, landed, half)
            if after is not None and abs(after[2] - weight) > tol:
                cls._try_key_tangent(crv, tt, {f"{half}Weight": weight})
        return 1

    @classmethod
    def _commit_curve_move(
        cls,
        crv: str,
        times: list,
        delta: float,
        eps: float = _BATCH_MOVE_EPS,
        ledger=None,
        ledger_key: Optional[str] = None,
    ) -> bool:
        """A real relative move, so every key record travels untouched; a
        full-fidelity cut-and-recreate only where the move cannot express what
        was asked for."""
        from mayatk.anim_utils.shots._shot_apply import _ShotApplyInternal

        # The range edit shifts EVERY key in the span, so it can only stand in
        # for the requested move when the moved set IS that whole span.  A
        # sparse selection (keys inside the span staying put) goes to the
        # recreate path, which carries a destination per key.
        span = (min(times) - eps, max(times) + eps)
        if cls._is_contiguous_run(crv, times, eps) and not cls._destination_occupied(
            crv, times, delta, eps
        ):
            # ``option="over"`` lets the cluster slide past keys that are
            # staying put — the default clamps against the first one — and the
            # whole key record travels with it: angles, weights, lock flags,
            # and an enclosed breakdown key still riding its neighbors.
            try:
                cmds.keyframe(
                    crv,
                    edit=True,
                    relative=True,
                    timeChange=delta,
                    time=span,
                    option="over",
                )
            except RuntimeError:
                pass  # fall through to the recreate path
            else:
                went = not _ShotApplyInternal._keys_stayed(cmds, crv, times, delta)
                if went and ledger is not None:
                    ledger.remap(ledger_key or crv, [(t, t + delta) for t in times])
                return went

        return cls.recreate_curve_keys(
            crv, [(t, t + delta) for t in times], eps, ledger, ledger_key
        )

    @classmethod
    def recreate_curve_keys(
        cls,
        crv: str,
        pairs: list,
        eps: float = _BATCH_MOVE_EPS,
        ledger=None,
        ledger_key: Optional[str] = None,
    ) -> bool:
        """Cut the keys named by *pairs* and rebuild them at their new times.

        *pairs* is ``[(old_time, new_time), ...]``; the deltas need not agree.
        Every key is snapshotted and cut before any is re-created, so a key
        landing on another key's vacated slot can't corrupt the later read.
        One Maya will not cut (a locked or referenced curve) is not rebuilt
        either, and keeps its claims.

        *ledger* is remapped alongside, for the same reason
        :meth:`move_curve_keys` takes one -- and a key ``setKeyframe``
        OVERWRITES on a destination takes every claim on it along: left on the
        frame, its step and a behavior's authored claim passed to the key that
        landed there (the next Build's ``release_authored`` then deleted it).
        """
        pairs = sorted((p for p in pairs if abs(p[1] - p[0]) >= 1e-6))
        if not pairs:
            return False
        old_times = [o for o, _ in pairs]
        span = (old_times[0] - eps, old_times[-1] + eps)
        weighted, records = cls._snapshot_curve_keys(crv, span)
        if not records:
            return False

        plug = cls._driven_plug(crv)  # where they land when the node goes
        moved = []
        for pair in pairs:
            # cutKey deletes the curve node along with its last key, so stop
            # addressing it the moment it goes away.
            if not cmds.objExists(crv):
                break
            if cls._cut_keys(crv, pair[0] - eps, pair[0] + eps):
                moved.append(pair)
        # The span can also cover keys that are staying put; keep only ours,
        # and carry each one's own destination.
        cut_times = [old_t for old_t, _new_t in moved]
        moving = []
        for rec in records:
            i = cls._nearest_index(cut_times, rec["time"], eps)
            if i is not None:
                rec["time"] = moved[i][1]
                moving.append(rec)
        target = crv if cmds.objExists(crv) else plug
        if not moving or not target:
            return False
        key = ledger_key or crv
        if ledger is not None and target == crv:
            # Claims of the keys about to be overwritten go before the remap
            # below lands the arrivals' own claims on the same frames.
            for _old_t, new_t in moved:
                landed = cls._key_time_at(crv, new_t, eps)
                if landed is not None:
                    ledger.release(key, landed)
        cls._restore_curve_keys(target, moving, weighted)
        if ledger is not None:
            ledger.remap(key, moved)
        return True

    @classmethod
    @contextlib.contextmanager
    def _keys_held(cls, curves, ledger, window):
        """Keep the keys a behavior wrote (*ledger*'s ``authored`` claims) on
        their frames through a ``scaleKey`` of *curves* over *window*.

        ``scaleKey`` takes a curve's every key in a time range, so a held key
        is lifted off its curve for the scale and put back after it, the key
        it was (:meth:`_snapshot_curve_keys` / :meth:`_restore_curve_keys`).
        Its claim never moves: ``_claims_follow`` carries the claims of the
        keys it finds in the window, and a lifted key is not there.  A curve
        with no other key in the window has nothing to scale, and is left
        out of the scale instead: cutting a curve's last key deletes the node
        its claims are keyed by.

        Yields the curves to leave out of the scale.  ``None`` for *ledger*
        holds nothing.
        """
        import maya.cmds as cmds

        eps = 1e-3
        hold = ledger.authored_in(*window) if ledger is not None else {}
        still, lifted = set(), []
        for crv in curves if hold else ():
            mine = [t for t, _ in hold.get(crv, ())]
            if not mine:
                continue
            times = cmds.keyframe(crv, q=True, time=window, timeChange=True) or []
            held = [t for t in times if any(abs(t - m) <= eps for m in mine)]
            if len(held) == len(times):
                if held:
                    still.add(crv)
                continue
            for t in held:
                span = (t - eps, t + eps)
                weighted, records = cls._snapshot_curve_keys(crv, span)
                cmds.cutKey(crv, time=span, clear=True)
                lifted.append((crv, records, weighted))
        try:
            yield still
        finally:
            for crv, records, weighted in lifted:
                cls._restore_curve_keys(crv, records, weighted)

    def scale_object_keys(
        self,
        obj: str,
        old_start: float,
        old_end: float,
        new_start: float,
        new_end: float,
        _scaled: Optional[set] = None,
    ) -> None:
        """Scale (and optionally shift) keyframes of *obj* from
        [old_start, old_end] into [new_start, new_end].

        A key a behavior wrote stays on its frame (:meth:`_keys_held`): one
        object's retime leaves the takes where they are, and its build places
        it over one (``ShotSequencer.looks_on``).

        The shot system's claims on the keys it retimes travel with them
        (``_ShotApplyInternal._claims_follow``): a respace pin on the shot's
        end scaled onto the new end is still the system's sample there, and
        a gap hold stepped onto a retimed seam is still the system's to take
        back.  Left on the frame the key left, the reconcile released each
        one and the sample became an animator key -- measured on the
        production assembly as one key more per pinned curve after a -6
        duration change.

        Parameters:
            obj: Transform node name.
            old_start: Original first frame.
            old_end: Original last frame.
            new_start: Desired first frame.
            new_end: Desired last frame.
            _scaled: The curves a pass over several nodes already scaled
                (:meth:`scale_shot_keys`); this node's are added to it, and
                a curve in it is not scaled again.  A shot's pass carries a
                behavior's keys too: its takes scale with it.
        """
        import maya.cmds as cmds
        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.anim_utils.shots._shot_apply import ShotApply

        # Resolve to a single DAG path first — shot.objects entries may be
        # short names that turn ambiguous when the scene gains a same-named
        # node, and cmds.scaleKey raises on ambiguity (see _shot_nodes).
        matches = cmds.ls(obj, long=True)
        if not matches:
            return
        if abs(old_end - old_start) < 1e-6:
            return
        node = self._disambiguate_matches(matches)
        ratio = (new_end - new_start) / (old_end - old_start)
        # The curves, not the node: a layered channel's scaleKey takes the keys
        # of one layer alone.
        curves = self._anim_curves_of(node, None)
        if _scaled is not None:
            curves = [c for c in curves if c not in _scaled]  # the shared are done
            _scaled.update(curves)
        window = (old_start, old_end)
        looks = self.ledger if _scaled is None else None
        with self._keys_held(curves, looks, window) as still:
            curves = [c for c in curves if c not in still]  # nothing on these scales
            if not curves:
                return
            with ShotApply._claims_follow(
                self.ledger,
                curves,
                window,
                lambda t: new_start + (t - old_start) * ratio,
            ):
                with AnimUtils.exact_scale():  # GUI Maya rounds a scaled key
                    cmds.scaleKey(
                        curves,
                        time=window,
                        newStartTime=new_start,
                        newEndTime=new_end,
                    )

    # ---- system-authored edits (ledger-backed) ---------------------------
    #
    # The two writes the shot system makes on the animator's curves — a gap
    # hold and a boundary sample — are claimed in ``store.edit_ledger`` as
    # they are made.  That is what lets them be RELEASED when the boundary
    # that justified them moves: without a claim a step is just a step and a
    # key is just a key, and the only safe thing to do with either is leave it
    # behind on every adjust.  Anything the system did not write is never
    # touched — a hold the animator put in is intentional by definition.

    @staticmethod
    def _own_tangent_type(recorded: Optional[str]) -> str:
        """The out-tangent type a released hold restores, from the type its
        claim recorded.  A claim can come from Blender: ``ShotTransfer``
        carries the ledger verbatim, so a pushed scene's holds name Blender
        interpolations -- which ``keyTangent`` refused, silently, and the hold
        stayed stepped once it was no longer a seam.  Mirror of blendertk's
        ``_own_interpolation``: a foreign type maps by kind (CONSTANT steps,
        LINEAR stays linear, any curved segment is ``auto``)."""
        kind = str(recorded or "")
        if kind.islower() or not kind:
            return kind  # Maya's own (every Maya tangent type is lowercase)
        if kind == "CONSTANT":
            return "step"
        return "linear" if kind == "LINEAR" else "auto"

    @classmethod
    def _restore_fixed_out_tangent(cls, crv: str, t: float) -> None:
        """Give a released FIXED out-tangent its slope back from its in side.

        Maya's ``step`` discards the out-tangent's angle and weight, so the
        ``fixed`` type restored alone comes back flat and weightless -- and
        the seam key beside a pin is fixed (``setKeyframe -insert`` fixes the
        inserted key's neighbors, in and out alike, one slope).  Measured
        2026-10-05: a merge that released such a hold played the shot's last
        10 frames 0.8 off.  The out side is refilled from a FIXED in side --
        exact for that one-slope key on an unweighted curve, the angle alone
        on a weighted one, and for a tangent that was broken before its hold
        the continuation of its in side rather than a flat one.  The hold
        broke the tangent (``AnimUtils.step_keys``); it is left broken, as
        every release leaves it.
        """
        tt = (t, t)
        in_type = cmds.keyTangent(crv, q=True, time=tt, inTangentType=True) or [""]
        if in_type[0] != "fixed":
            return  # a derived in side is no record of the out side's slope
        angle = cmds.keyTangent(crv, q=True, time=tt, inAngle=True) or []
        weight = cmds.keyTangent(crv, q=True, time=tt, inWeight=True) or []
        if not angle or not weight:
            return
        # The weight first: a zero-weight out side takes no angle.
        cls._try_key_tangent(crv, tt, {"lock": False})
        cls._try_key_tangent(crv, tt, {"outWeight": weight[0]})
        cls._try_key_tangent(crv, tt, {"outAngle": angle[0]})

    def _apply_gap_holds(self, seams: Dict[str, list]) -> int:
        """Step every seam in *seams* that is not stepped already.

        A key that ALREADY carries a step is left alone and, crucially, not
        claimed: it is either this system's own hold from an earlier pass
        (already claimed — re-recording would capture ``step`` as the
        original and make the release a no-op) or the animator's, which the
        system must never take back.

        Returns:
            The number of keys stepped.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        led = self.ledger
        step_dict: Dict[str, list] = {}
        claims: list = []
        shut = AnimUtils._locked_layer_curves(seams)
        for crv, times in seams.items():
            for t in times if crv not in shut else ():
                out_half = AnimUtils.tangent_half(crv, t, "out")
                if out_half is None:
                    # No key there to read a tangent from, so there is nothing
                    # to restore it TO later.  Stepping without a recoverable
                    # original is exactly the permanent edit this pass exists
                    # to avoid.
                    continue
                if out_half[0] == "step":
                    continue
                itt = AnimUtils.tangent_half(crv, t, "in")[0]
                value = cmds.keyframe(crv, q=True, time=(t, t), valueChange=True)
                # The OUT half the step discards (a weighted tangent's weight
                # with it), and the IN half frozen where it plays: derived, it
                # re-derived from the next shot's every move and re-shaped the
                # held shot's last segment (ledger format 2, maintainer
                # 2026-10-11; BACKLOG 2026-10-11, the held tail).
                self._freeze_derived_half(crv, t, "in")
                claims.append((crv, t, itt, value[0], out_half))
                step_dict.setdefault(crv, []).append(t)
        if step_dict:
            AnimUtils.step_keys(keys=step_dict, tangent="out")
        for crv, t, itt, value, (ott, *out_half) in claims:
            # The in half as the key carries it once held: the claim knows its
            # key by that and the value (ShotEditLedger.is_same_key).
            _kind, *in_half = AnimUtils.tangent_half(crv, t, "in")
            led.record_step(crv, t, itt, ott, value, in_half=in_half, out_half=out_half)
        return sum(len(v) for v in step_dict.values())

    def _pin_bound_poses(
        self, objects, window, pins, attr=None, crossing=False, cut=False, moving=False
    ) -> int:
        """Key the pose each of *objects*' (*attr*'s) curves plays on every
        bound frame *pins* names (``[(frame, shot_id, edge), ...]``), on the
        curves keyed inside *window* -- content about to LEAVE a shot, so the
        shots beside it keep what it gave them (the pythontk hook behind
        ``ShotSequencer._hold_neighbour_poses``).

        Where the curve has shape on the bound, the respace pin's writer
        (:meth:`AnimUtils.insert_keys`); where it does not, the pose the
        leaving keys made is keyed outright, because those keys are going:

        * a NEXT shot's start inside a hold -- the held value, stepping on as
          the hold did (a flat hold: flat), the key after it held at its
          slopes so it plays on unchanged;
        * a next shot's start past the last key, or a previous shot's end
          before the first one -- the value the curve goes on to there, the
          level or the line it goes on in running straight to the end key.

        A previous shot's end inside a hold is left alone: that hold is its
        own held tail (BACKLOG 2026-10-11, the held tail's derived in-half).
        Unless *cut*, the keys inside *window* about to be deleted, takes the
        key that closes it (:meth:`_hold_loses_its_end`): the pose was then
        lost to a ramp toward the next key left.  Every key put in is claimed
        for its bound, ``stays``.  Returns the number of keys put in.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        lo, hi = window
        eps = _BATCH_MOVE_EPS
        curves = sorted(
            {c for obj in objects or () for c in self._anim_curves_of(obj, attr)}
        )
        pinned = 0
        for crv in curves:
            times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
            if not any(lo <= t <= hi for t in times) and not (
                crossing and times and times[0] < lo and times[-1] > hi
            ):
                continue  # nothing of this curve leaves, nor runs across
            if moving and (self._plays_one_pose(crv, times) or self._keeps_keys(crv)):
                continue  # one pose whatever moves, or none of its keys do
            steps = self.ledger.step_times(crv)
            for frame, shot_id, edge in pins:
                frame = float(frame)
                on = [t for t in times if abs(t - frame) <= eps]
                if on:
                    # Keyed: the pose is its own, but a derived slope there is
                    # re-derived from whatever replaces the keys leaving -- the
                    # half facing the neighbor's own content is held (a gap
                    # hold's stepped key's IN half excepted: BACKLOG
                    # 2026-10-11, the held tail).
                    half = "in" if edge == "end" else "out"
                    if half == "out" or not any(abs(on[0] - s) <= eps for s in steps):
                        self._freeze_derived_half(crv, on[0], half)
                    continue
                last = max([t for t in times if t < frame], default=frame)
                if moving and edge == "end" and any(abs(last - s) <= eps for s in steps):
                    continue  # the gap's hold keeps it, wherever the shot goes
                put = bool(
                    self._pinnable_frames(crv, [frame])
                    and AnimUtils.insert_keys([crv], [frame], report=True)
                ) or self._key_held_pose(
                    crv, frame, None if moving else edge, times, window if cut else None
                )
                if put:
                    self.ledger.record_key(crv, frame, shot_id, edge, stays=True)
                    pinned += 1
                    times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
        return pinned

    def _freeze_left_behind(self, objects, window, attr=None) -> int:
        """Hold the derived slope of the keys a run inside *window* leaves
        behind, on each of *objects*' (*attr*'s) curves keyed there: the key
        before it keeps its IN half, the key after it its OUT half, at the
        angle each plays now (:meth:`_freeze_derived_half`; the pythontk hook
        behind Move to Shot).  Maya derives an auto / spline / clamped
        tangent from both neighbors, so with the run gone the key before it
        re-derived from whatever followed it instead -- measured: a run
        leaving its shot's tail re-shaped the 10 frames into the shot's last
        stayed key, 0.29 off.  A gap hold's stepped key keeps its IN half
        derived (BACKLOG 2026-10-11, the held tail).  Returns the halves held.
        """
        lo, hi = window
        eps = _BATCH_MOVE_EPS
        held = 0
        for obj in objects or ():
            for crv in self._anim_curves_of(obj, attr):
                times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
                i0 = bisect.bisect_left(times, lo)
                i1 = bisect.bisect_right(times, hi)
                if i1 <= i0:
                    continue  # nothing of this curve leaves
                if i0 > 0 and not any(
                    abs(times[i0 - 1] - s) <= eps for s in self.ledger.step_times(crv)
                ):
                    held += self._freeze_derived_half(crv, times[i0 - 1], "in")
                if i1 < len(times):
                    held += self._freeze_derived_half(crv, times[i1], "out")
        return held

    @classmethod
    def _hold_loses_its_end(cls, crv: str, frame: float, times: list, cut) -> bool:
        """Whether the hold *crv* plays at *frame*, between two of its keys
        *times*, is one no longer once the keys inside the window *cut* are
        deleted: its far key is among them, its near key does not step, and
        the next key left is not on the same level."""
        i = bisect.bisect_right(times, frame) - 1
        left = [t for t in times if t > cut[1]]
        if not (left and cut[0] <= times[i + 1] <= cut[1]):
            return False
        near, far = (times[i],) * 2, (left[0],) * 2
        if (cmds.keyTangent(crv, q=True, time=near, outTangentType=True) or [""])[
            0
        ] in _STEP_TANGENTS:
            return False
        slopes = [
            *(cmds.keyTangent(crv, q=True, time=near, outAngle=True) or [90.0]),
            *(cmds.keyTangent(crv, q=True, time=far, inAngle=True) or [90.0]),
        ]
        a, b = (cmds.keyframe(crv, q=True, eval=True, time=t)[0] for t in (near, far))
        return abs(a - b) > _POSE_TOL or any(
            abs(float(slope)) > _FLAT_ANGLE_TOL for slope in slopes
        )

    @classmethod
    def _key_held_pose(
        cls, crv: str, frame: float, edge: Optional[str], times: list, cut=None
    ) -> bool:
        """Key on *crv* at *frame* the value it holds there with no shape to
        split -- a hold, or the level or line it goes on in past an end -- for a
        ``"start"`` bound inside or past its keys, or an ``"end"`` bound before
        its first, or inside a hold the window *cut* takes the far key of
        (:meth:`_pin_bound_poses`); ``None``: either bound, whatever is beside
        it is about to change.  True when a key went in."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        if not times:
            return False
        before = [t for t in times if t < frame]
        end = None  # the end key it goes on from, and that key's half on that side
        if times[0] < frame < times[-1]:
            if edge == "end":
                if cut is None or not cls._hold_loses_its_end(crv, frame, times, cut):
                    return False
                # It goes on past the bound as the last key cut did.
                before = [t for t in times if t <= cut[1]]
        else:
            end = (times[-1], "out") if before else (times[0], "in")
            goes_on = cmds.getAttr(f"{crv}.{'post' if before else 'pre'}Infinity")
            if edge == ("end" if before else "start") or goes_on > 1:
                return False  # its own tail or head, or a cycle
        value = cmds.keyframe(crv, q=True, eval=True, time=(frame, frame)) or []
        if not value:
            return False
        out_type = "flat"
        if before:
            kind = cmds.keyTangent(
                crv, q=True, time=(before[-1], before[-1]), outTangentType=True
            ) or [""]
            if kind[0] in ("step", "stepnext"):
                out_type = kind[0]
        after = [t for t in times if t > frame]
        # The keys beside it keep the slopes their old neighbor gave them.
        for t in [t for t in times if t < frame][-1:]:
            cls._freeze_derived_half(crv, t, "in")
        for half in ("in", "out") if after else ():
            cls._freeze_derived_half(crv, after[0], half)
        held = []
        if end is not None and out_type == "flat":
            # Straight from the end key, whose half on that side may slope any
            # way: a level never read it.  Its other half stays.
            _type, angle, weight = AnimUtils.tangent_half(crv, *end)
            held = [
                (crv, *at, (angle if goes_on else 0.0, weight))
                for at in (end, (frame, "in"), (frame, "out"))
            ]
            held += cls._held_halves(crv, [(end[0], "in" if before else "out")])
        try:
            cmds.setKeyframe(
                crv,
                time=frame,
                value=float(value[0]),
                inTangentType="flat",
                outTangentType=out_type,
            )
        except RuntimeError:
            return False  # locked or referenced curve -- left as it was
        cls._hold_halves(held)
        return bool(cmds.keyframe(crv, q=True, time=(frame, frame)))

    @staticmethod
    def _pinnable_frames(crv: str, frames: list, tol: float = 1e-4) -> list:
        """The *frames* :meth:`AnimUtils.insert_keys` could key on *crv*: strictly
        inside its key range, not on a key (within *tol*, insert_keys' own),
        and not after a key that steps.  The cheap half of that writer's
        rules, read from the curve as it is now (mirror of blendertk's
        ``_pinnable``); a frame it lets through may still be a flat hold,
        which ``insert_keys`` declines itself."""
        times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
        if len(times) < 2:
            return []
        out = []
        for t in frames:
            if not times[0] < t < times[-1]:
                continue
            i = bisect.bisect_right(times, t)
            if abs(times[i - 1] - t) <= tol or abs(times[i] - t) <= tol:
                continue  # already keyed
            left = (times[i - 1], times[i - 1])
            kind = cmds.keyTangent(crv, q=True, time=left, outTangentType=True) or []
            if kind[:1] in (["step"], ["stepnext"]):
                continue  # inside a hold
            out.append(t)
        return out

    def scale_shot_keys(
        self,
        old_start: float,
        old_end: float,
        new_start: float,
        new_end: float,
    ) -> None:
        """Retime every key inside ``[old_start, old_end]`` into the new span.

        Acts on the scene's keyed CONTENT (:meth:`_content_objects`), not on
        a shot's member list: membership is a label, and a retime that read
        the list left every unlisted object's keys where they were.  Measured
        on the production assembly: a Shift-drag of "Step 6" to 2145 scaled
        nothing on ``DA1_LOC``, whose highlight pulse the saved list never
        named.  The one retime under :meth:`resize_shot` and the gap
        handles' Shift drag.
        """
        import maya.cmds as cmds

        # The content set names a member as the shot listed it (often short)
        # AND as the keyed walk found it (a long path); scaling both scaled
        # the node twice.  Resolve to DAG paths first.
        nodes = sorted(set(cmds.ls(self._content_objects(), long=True) or []))
        restore = self._hold_retimed_bounds(
            nodes, old_start, old_end, new_start, new_end
        )
        # A curve two nodes share (a duplicate with input connections) is
        # scaled once: per node, every sharer scaled it again (BACKLOG
        # 2026-10-05: [10, 15] retimed to [10, 20] played [10, 12.5]).
        done: set = set()
        for obj in nodes:
            self.scale_object_keys(
                obj, old_start, old_end, new_start, new_end, _scaled=done
            )
        restore()

    def _hold_retimed_bounds(self, nodes, old_start, old_end, new_start, new_end):
        """Before a retime of ``[old_start, old_end]``: what the neighbors
        play across its bounds, to put back once it is done.  Returns the
        restore (a zero-argument callable).

        The key on each bound faces OUT of the shot with one half -- the
        next shot's opening slope on its end, the previous shot's closing one
        on its start -- and ``scaleKey`` scaled that half with the shot's own.
        A seam the retime's ripple already split left the neighbor's copy
        exactly where the shot's own sample lands: the copy (same pose) is
        cut first and its half is the one put back, so one key holds the seam
        (BACKLOG 2026-10-11: two keys at 60; SOL "A01_1" +8 stacked KEYS).  A
        gap hold's stepped key is the hold's to restore (the held-tail
        decision), and a stepped OUT half is put back by type.
        """
        eps = _BATCH_MOVE_EPS
        held: list = []
        stepped: list = []
        led = self.ledger
        curves = sorted({c for n in nodes for c in self._anim_curves_of(n, None)})
        for crv in curves:
            times = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
            inside = [t for t in times if old_start - eps <= t <= old_end + eps]
            for bound, dest, half in (
                (old_end, new_end, "out"),
                (old_start, new_start, "in"),
            ):
                own = next((t for t in inside if abs(t - bound) <= eps), None)
                if own is None or led.owns_step(crv, own):
                    continue
                src = own
                stack = next(
                    (t for t in times if abs(t - dest) <= eps and t not in inside), None
                )
                if stack is not None:
                    vals = [
                        (
                            cmds.keyframe(crv, q=True, time=(t, t), valueChange=True)
                            or [None]
                        )[0]
                        for t in (own, stack)
                    ]
                    if None not in vals and abs(vals[0] - vals[1]) <= _POSE_TOL:
                        src = stack
                kind = (
                    cmds.keyTangent(crv, q=True, time=(src, src), outTangentType=True)
                    or [""]
                )[0]
                if half == "out" and kind in ("step", "stepnext"):
                    stepped.append((crv, dest, kind))
                else:
                    held += self._held_halves(
                        crv, [(src, half)], dest - src, kinds=self._ANY_TANGENT
                    )
                if src == stack:
                    self._cut_sample(crv, stack, led, keep=1)

        def restore() -> int:
            done = self._hold_halves(held)
            for crv, frame, kind in stepped:
                landed = self._key_time_at(crv, frame, eps)
                if landed is not None:
                    self._try_key_tangent(
                        crv, (landed, landed), {"outTangentType": kind}
                    )
            return done

        return restore

    # ---- timing redistribution -------------------------------------------

    @staticmethod
    def _keyed_transform_times() -> dict:
        """Map every unambiguous transform's long path to the first and last
        key time of each of its curves.

        Content channels only (the shared
        :meth:`Detection._map_standard_curves_to_transforms` rule: standard
        transform/visibility plus the render-effect channels), so
        marker/trigger attributes never make an object look like content.

        Read through ``MFnAnimCurve``: every shot edit asks this, and
        ``cmds.keyframe``, which reads every key, took 3.2 of its 3.3 seconds
        on 1,620 baked curves.
        """
        import maya.api.OpenMaya as om
        import maya.cmds as cmds
        from mayatk.anim_utils._anim_utils import AnimUtils

        unit = om.MTime.uiUnit()
        transform_curves = Detection._map_standard_curves_to_transforms()
        if not transform_curves:
            return {}
        keyed: dict = {}
        for xform, crvs in transform_curves.items():
            matches = cmds.ls(xform, long=True) or []
            if len(matches) != 1:
                # Defensive.  Measured: the names reaching here come from
                # listConnections(plugs=True), which Maya returns in
                # SHORTEST-UNIQUE form — two objects sharing a leaf name
                # arrive as `gA|dupe` / `gB|dupe` and each resolves to one
                # node — so duplicates are adopted correctly rather than
                # skipped.  If a genuinely ambiguous name ever does arrive,
                # never guess which node a shot owns.
                continue
            times = [
                fn.input(i).asUnits(unit)
                for fn in AnimUtils._anim_curve_fns(crvs)
                if fn.numKeys and not fn.isUnitlessInput
                for i in (0, fn.numKeys - 1)
            ]
            if times:
                keyed[matches[0]] = times
        return keyed

    def _pin_held_bounds(self, content) -> int:
        """Pin every shot bound a HOLD spans at its held pose: the respace's
        pin where ``insert_keys`` declines a key.

        A shot's frames after its last key HOLD its pose (the gap hold steps
        that key), so a bound inside the hold has no shape to key -- but the
        two keys around it still do: each derived half facing its own shot
        (the held key's IN, the next key's OUT) is one slope Maya computes
        from both neighbors, the other one across the gap.  The respace's
        bound pin used to fix them as a side effect of keying the curve
        played ON toward the next shot (``setKeyframe -insert`` fixes its
        neighbors); held first (``ShotSequencer.respace``), the tail is a
        hold the pin declines, and moving the next shot re-derived the held
        shot's last segment -- 0.34 off for a 190-frame respace (2026-10-11).
        Each such half is held at its angle instead (``fixed``, broken from
        the other half), so the respace reshapes neither side and the tail
        keeps holding (BACKLOG 2026-10-05; maintainer 2026-10-10).

        Returns the number of halves held.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        bounds = sorted(
            {float(b) for shot in self.store.shots for b in (shot.start, shot.end)}
        )
        held = 0
        for _key, crv in self._keyed_curves(content):
            times = cmds.keyframe(crv, q=True, timeChange=True) or []
            if len(times) < 2:
                continue
            holds = None
            for b in bounds:
                if not times[0] < b < times[-1]:
                    continue
                if any(abs(b - k) <= _BATCH_MOVE_EPS for k in times):
                    continue  # keyed: nothing spans it
                if holds is None:
                    holds = AnimUtils.hold_segments(crv, times)
                i = bisect.bisect_right(times, b) - 1
                if not holds[i]:
                    continue  # shape: insert_keys pinned it
                for t, half in ((times[i], "in"), (times[i + 1], "out")):
                    held += self._freeze_derived_half(crv, t, half)
        return held

    def _hold_moved_slopes(self, plan, content) -> Callable[[], int]:
        """Snapshot the inward boundary halves of every run *plan* moves --
        each moving shot's first key's OUT, last key's IN -- and return the
        restore, which holds each one that came out changed at its angle.

        The plan writer's form of :meth:`_hold_interior_tangents` (the drag
        path's): a derived tangent is one slope Maya computes from the keys
        on both sides, so a shot moved away from a key it does not take
        along re-derives the half facing its own content, and plays
        differently inside its own span.  Measured 2026-10-11 on a
        production assembly at gap 10: a pose held from frame 12 to "B06_1"
        at 941 re-derived 941's out slope (-2.984 -> -2.996 degrees) on
        every op that moved B06_1 and not frame 12 -- SCREWDRIVER 0.003 to
        0.1 off over its first 46 frames.  Compared after the WHOLE plan,
        so a neighbor that moved by the same delta (every ripple) leaves
        nothing changed and nothing held.  The IN half of a key the gap hold
        steps is left alone: holding it breaks the step claim's key identity
        (BACKLOG 2026-10-11, the held tail's derived in-half).

        Returns the restore; it returns the number of halves it held.
        """
        from mayatk.anim_utils.shots._shot_plan import ShotPlanner

        windows = [w for w in ShotPlanner.move_windows(plan) if abs(w[4]) >= 1e-6]
        if not windows or not content:
            return lambda: 0
        eps = _BATCH_MOVE_EPS
        spans = [
            (
                lo + eps if lo_open else lo - eps,
                hi + eps if hi_closed else hi - eps,
                delta,
            )
            for lo, hi, lo_open, hi_closed, delta in windows
        ]

        def moves(t: float) -> bool:
            return any(a <= t <= b for a, b, _d in spans)

        held: list = []
        for _key, crv in self._keyed_curves(content):
            # One read per curve: every window's run is cut from it.
            keyed = sorted(cmds.keyframe(crv, q=True, timeChange=True) or [])
            if len(keyed) < 2:
                continue
            steps = self.ledger.step_times(crv)

            def stepped(t: float, steps=steps) -> bool:  # a gap hold's IN half
                return any(abs(t - s) <= eps for s in steps)

            # The keys the runs leave behind re-derive too, facing their own
            # shots: the closing key of a shot a run moved away from (a seam
            # left one frame apart, 2026-10-11) and the opening one of the
            # shot after it.  Gathered once per key: every window a sparse
            # curve keys nothing in names the same two (a ripple of 30 shots
            # read them 30 times).
            still: dict = {}
            for w_lo, w_hi, delta in spans:
                i0 = bisect.bisect_left(keyed, w_lo)
                i1 = bisect.bisect_right(keyed, w_hi)
                halves = []
                if i1 - i0 >= 2:  # a lone key has no interior to protect
                    halves.append((keyed[i0], "out"))
                    if not stepped(keyed[i1 - 1]):
                        halves.append((keyed[i1 - 1], "in"))
                held += self._held_halves(crv, halves, delta, eps)
                if i0 > 0 and not moves(keyed[i0 - 1]) and not stepped(keyed[i0 - 1]):
                    still[(keyed[i0 - 1], "in")] = None
                if i1 < len(keyed) and not moves(keyed[i1]):
                    still[(keyed[i1], "out")] = None
            held += self._held_halves(crv, list(still), 0.0, eps)
        # A half set outright since (a pin, a copy) is its own now.
        return lambda: self._hold_halves(held, kinds=_NEIGHBOUR_DERIVED_TANGENTS)

    @classmethod
    def _freeze_derived_half(cls, crv: str, t: float, half: str) -> int:
        """Hold *half* of *crv*'s key at *t* at its current angle and weight
        when its type is derived (:attr:`_NEIGHBOUR_DERIVED_TANGENTS`),
        breaking the tangent so the other half keeps its own type
        (:meth:`_hold_half`).  Returns 1 when it was held, else 0."""
        return cls._hold_halves(cls._held_halves(crv, [(t, half)]), tol=-1.0)

    #: Every tangent type a merged key's half can take over: what it plays,
    #: not only what Maya would re-derive (see :meth:`_merge_halves`).
    _ANY_TANGENT = _NEIGHBOUR_DERIVED_TANGENTS + ("fixed", "linear", "flat")

    @classmethod
    def _merge_halves(cls, merges, held_steps=None) -> tuple:
        """``(held, stepped)``: the halves a lossless merge keeps for each
        ``(key, curve, frame, movers, still)`` of *merges* -- the merged key's IN
        half from the EARLIEST key landing on the frame, its OUT half from
        the LATEST.  *held* as :meth:`_held_halves` reports angles; a stepped
        OUT half is its type, not an angle, so *stepped* is ``[(curve,
        frame, type), ...]`` (an angle set on a ``stepnext`` made it fixed,
        and a shot's held opening ramped: SOL "C02" 69.5 off, 2026-10-11).
        A survivor a gap hold claims (*held_steps*: ``(curve, time) ->
        bool``) is the hold's: its release puts its own halves back, and a
        half set here first made the release pass it by (SOL, a respace
        0 -> 10 -> 0: "C02_2" 0.17 off).

        Two shots meeting on one frame with the same pose share one key, and
        the one that survives the merge is the first mover -- whose own
        halves face the gap it crossed, not the shot on that side.  The key
        it replaced closed the shot before (or opened the shot after), so
        its slope there is what that shot plays.  Measured 2026-10-11: B
        band-moved flush onto A, the poses agreeing, played A's last 40
        frames 0.67 off on B's opening key's derived in half (0.37 with a
        linear one).  The survivor's own half is read here too, before the
        cut re-derives it against its new neighbor (B 0.59 off).
        """
        held: list = []
        stepped: list = []
        for _key, crv, dest, movers, still in merges:
            if held_steps is not None and held_steps(crv, movers[0]):
                continue
            times = movers + still
            first, last = min(times), max(times)
            held += cls._held_halves(
                crv, [(first, "in")], dest - first, kinds=cls._ANY_TANGENT
            )
            src = cls._key_time_at(crv, last, _BATCH_MOVE_EPS)
            kind = (
                cmds.keyTangent(crv, q=True, time=(src, src), outTangentType=True)
                if src is not None
                else None
            ) or [""]
            if kind[0] in ("step", "stepnext"):
                stepped.append((crv, dest, kind[0]))
            else:
                held += cls._held_halves(
                    crv, [(last, "out")], dest - last, kinds=cls._ANY_TANGENT
                )
        return held, stepped

    def _retime_closing_gaps(self, retimes) -> int:
        """The pythontk hook behind a slide's closed gap: the shrink stage of
        ``ShotApply.retime_gaps`` over the scene's content, before anything
        moves, the ledger's claims with the keys."""
        if cmds is None or not retimes:
            return 0
        from mayatk.anim_utils.shots._shot_apply import ShotApply

        return ShotApply.retime_gaps(
            retimes, self._content_objects(), after_move=False, ledger=self.ledger
        )

    def _reconcile_boundaries(self, plan, retimes=()):
        """Keep fencepost samples whole across boundaries *plan* changes.

        *retimes* names the gaps whose content a later stage will RESCALE into
        a new width. Keys strictly inside one are excluded from the collision
        analysis below, because the rescale places them strictly inside the
        NEW gap -- a span disjoint from every shot -- so they cannot land on a
        shot's sample whatever the plan does to the shots. Predicting them from
        where they sit right now instead reports a collision with the very
        content they are about to make room for: a shot's opening pose moving
        onto a gap key that has not been retimed yet, which refused a respace
        that had nothing wrong with it.

        Contiguous shots share one sample — the preceding shot's closing
        pose IS the following shot's opening pose, on the same frame.  A
        plan that changes a gap therefore has to split that sample in two
        or merge two into one, and neither happens by itself:

        * **Split** (gap opened).  The sample stays with the preceding shot,
          leaving the following shot opening on nothing.  Its value is
          captured here, before anything moves, and re-keyed at that shot's
          new start once the moves are done — so both shots keep a
          fencepost and the following shot's first segment keeps its
          timing.  Only curves with a key after the boundary -- the segment
          the following shot plays, keyed in it or not -- get a copy; a
          curve that only holds the pose on needs none.  A derived tangent (:attr:`_NEIGHBOUR_DERIVED_TANGENTS`)
          on the sample is held too: the original's IN half and the copy's
          OUT half, each at the angle it had while shared -- after the split
          each has a new neighbor, and Maya re-derives the slope from it
          (measured: a spline sample played 0.343 off in the preceding shot
          and 0.197 off in the following one; :meth:`_hold_half`).
          A sample with no key before it -- nothing the preceding shot
          plays into -- is not copied but CARRIED: re-keyed at the new start, its OUT half held the same way
          (it too re-derives against a neighbor that is now further away),
          and only then cut from its old frame (:meth:`_cut_carried_sample`).
        * **Merge** (gap collapsed).  Two samples converge on one frame.
          Maya would neither refuse nor overwrite — it stacks a duplicate a
          fraction of a frame away, and the pair then travels together
          forever — so the loser is cut here, before the move, leaving the
          destination clear.  When the two poses disagree the merge is
          lossy no matter who wins, so the whole operation is refused
          (:class:`ShotBoundaryConflict`) before it writes anything.

        Every stage reads the curves the writer moves -- the whole keyed
        content (:meth:`_content_objects`), not the moving shots' members:
        a collision is predicted for every key inside a moving window, and
        that only matches what the writer does over the same set.  (It once
        read the members, back-filled with everything keyed in the window;
        the back-fill went and the narrower read stayed, 2026-10-11.)

        Returns a callable to invoke after the plan has been applied.
        """
        import maya.cmds as cmds
        from mayatk.anim_utils.shots._shot_plan import (
            ShotBoundaryConflict,
            ShotPlanner,
        )

        def _noop():
            return None

        windows = ShotPlanner.move_windows(plan)
        if not windows:
            return _noop

        # ---- merges: detect every conflict BEFORE cutting anything -------
        conflicts, merges = self._pose_collisions(plan, retimes)
        if conflicts:
            raise ShotBoundaryConflict(conflicts)
        merged, merged_steps = self._merge_halves(merges, self.ledger.owns_step)

        # ---- keyless seams: pin the preceding shot's own pose first --------
        # A seam the split opens with NO key on it is a segment both shots
        # share, so the move re-timed the preceding shot from its first frame.
        # Pinned, it is a keyed seam: the capture below copies it.
        pins = self._pin_keyless_seams(self._opened_seams(plan))

        # ---- splits: capture while the shared sample still exists ---------
        # Over every content curve, not the following shot's members: a shot
        # PLAYS a segment it keys nothing of (2026-10-11, a production door
        # ramp through 30 flush shots), and the sample opening it is its pose.
        captures: list = []
        content_curves = None
        for prev_id, shot_id, boundary, new_start in ShotPlanner.boundary_splits(
            self.store, plan
        ):
            shot = self.shot_by_id(shot_id)
            prev_shot = self.shot_by_id(prev_id)
            if shot is None or prev_shot is None:
                continue
            # The shared sample is the preceding shot's, so it moves with that
            # shot's content -- by its delta, or not at all.
            prev_move = plan.moves.get(prev_id)
            prev_delta = (
                prev_move.delta if prev_move is not None and prev_move.moves else 0.0
            )
            # A window the plan moves the following shot by that reaches back
            # over the seam (a ripple carrying the gap: Move to Shot's room)
            # takes the sample with that shot -- it is not left behind.
            next_move = plan.moves.get(shot_id)
            if next_move is not None and not next_move.moves:
                next_move = None
            if content_curves is None:
                content_curves = self._keyed_curves(self._content_objects())
            parted = self._parted(plan, prev_id, shot_id)
            for _key, crv in content_curves:
                # Find the key BY TOLERANCE, then work from its own time: a
                # key sits where the last move left it, which is the shot
                # bound plus float noise, so an exact-frame query would miss
                # it and silently skip the split.
                window = (
                    boundary - _BATCH_MOVE_EPS,
                    boundary + _BATCH_MOVE_EPS,
                )
                found = cmds.keyframe(crv, q=True, time=window, timeChange=True) or []
                if not found:
                    continue  # this curve has no pose on the shared sample
                key_t = float(found[0])
                if next_move is not None and ShotPlanner.in_window(
                    key_t,
                    next_move.env_start,
                    next_move.env_end,
                    next_move.env_lo_open,
                    next_move.env_hi_closed,
                    _BATCH_MOVE_EPS,
                ):
                    continue  # it rides the following shot's own window
                at = (
                    cmds.keyframe(crv, q=True, time=(key_t, key_t), valueChange=True)
                    or []
                )
                if not at:
                    continue
                # The following shot plays the segment from the sample to the
                # next key, wherever that key is.
                all_times = cmds.keyframe(crv, q=True, timeChange=True) or []
                before = any(
                    t < key_t - _BATCH_MOVE_EPS for t in all_times
                ) or self._runs_past(crv, False)
                after = any(
                    t > key_t + _BATCH_MOVE_EPS for t in all_times
                ) or self._runs_past(crv, True)
                if not (after or (parted and before)):
                    continue  # nothing after: the curve holds the pose on
                tangents = (
                    cmds.keyTangent(
                        crv, q=True, time=(key_t, key_t), itt=True, ott=True
                    )
                    or []
                )
                # Shared wherever the PRECEDING shot plays into it: a key
                # before it, however far back -- the ramp from there is that
                # shot's motion (the one rule; the old test, a key inside the
                # preceding shot, carried the sample off a ramp it closed:
                # 0.2 to 0.6 off, 2026-10-11).  With nothing before it the
                # sample was never shared -- it is the following shot's
                # opening pose alone, the curve holds it before, so it
                # travels with that shot instead of being duplicated and left
                # behind on a curve its neighbor has no stake in -- unless the
                # two part: then both play it (:meth:`_parted`).
                shared = before or parted
                if shared and self.ledger.owns_key(crv, key_t):
                    # The sample stays the preceding shot's closing pose, so a
                    # claim on it serves THAT shot's end from here, whoever it
                    # was made for.  Left naming the following shot's start (a
                    # copy an earlier split made), deleting the preceding shot
                    # never found it, and the ripple landed the following
                    # shot over it: 0.0 held mid-ramp (measured 2026-09-23).
                    stays = self.ledger.key_stays(crv, key_t)
                    self.ledger.release_key(crv, key_t)
                    self.ledger.record_key(crv, key_t, prev_id, "end", stays=stays)
                captures.append(
                    (
                        crv,
                        float(new_start),
                        float(at[0]),
                        tuple(tangents),
                        shared,
                        key_t + prev_delta,
                        # The halves a split disturbs, FIXED ones too: re-keyed
                        # with setKeyframe and set fixed, a copy freezes the slope
                        # Maya derives at its new frame, not the original's (a
                        # keyless seam's pin is all fixed, and its copy opened
                        # the next shot ~1.0 off until angle and weight came).
                        {
                            half: got
                            for half in ("in", "out")
                            if (
                                got := self._derived_half(
                                    crv,
                                    key_t,
                                    half,
                                    _NEIGHBOUR_DERIVED_TANGENTS + ("fixed",),
                                )
                            )
                        },
                        # A copy is the system's; a carried sample stays whose
                        # it was -- claimed, an animator's opening pose would be
                        # skipped by content scans and moved or cut with the bound.
                        shared or self.ledger.owns_key(crv, key_t),
                    )
                )
                # A carried sample is NOT cut here with the merge losers: see
                # the end of _finish.

        # Never cut a curve down to nothing: Maya deletes a keyless animCurve
        # node, which would take the connection with it.  A cut key's claims
        # go with it: the move remaps only the keys it finds, so a claim left
        # on the frame is inherited by whatever lands there next.
        for key, crv, t in self._pins_landed_on(plan, pins) + self._merge_losers(merges):
            self._cut_sample(crv, t, self.ledger, key, keep=1)

        if not captures and not merged and not merged_steps:
            return _noop

        # Which shot each capture is opening, so the sample it creates can be
        # claimed FOR that shot's start bound and follow it from then on.
        owners = {
            float(new_start): shot_id
            for _prev, shot_id, _boundary, new_start in ShotPlanner.boundary_splits(
                self.store, plan
            )
        }
        led = self.ledger

        def _finish():
            # A merged key closes the earlier side and opens the later one.
            self._hold_halves(merged)
            for crv, frame, kind in merged_steps:
                landed = self._key_time_at(crv, frame, _BATCH_MOVE_EPS)
                if landed is not None:
                    self._try_key_tangent(
                        crv, (landed, landed), {"outTangentType": kind}
                    )
            for crv, frame, value, tangents, shared, original, held, claim in captures:
                if not cmds.objExists(crv):
                    continue
                occupied = cmds.keyframe(
                    crv,
                    q=True,
                    time=(frame - _BATCH_MOVE_EPS, frame + _BATCH_MOVE_EPS),
                    keyframeCount=True,
                )
                keyed = bool(occupied)  # something already landed here
                if not occupied:
                    try:
                        cmds.setKeyframe(crv, time=(frame,), value=value)
                        if self._key_time_at(crv, frame) is None:
                            continue  # a locked curve took none, and did not say
                        if len(tangents) >= 2:
                            cmds.keyTangent(
                                crv,
                                e=True,
                                time=(frame, frame),
                                itt=tangents[0],
                                ott=tangents[1],
                            )
                    except RuntimeError:
                        pass  # locked or referenced curve — the move still stands
                    else:
                        keyed = True
                        if claim:
                            led.record_key(crv, frame, owners.get(frame, -1), "start")
                        # Each side plays on as it did before the gap opened:
                        # the following shot's opening pose (a copy, or the
                        # carried sample itself) and, where it stays, the
                        # preceding shot's closing one.
                        if shared and "in" in held:
                            self._hold_half(crv, original, "in", held["in"])
                        if "out" in held:
                            self._hold_half(crv, frame, "out", held["out"])
                        # A FIXED in half (a seam pin's) goes onto the copy as
                        # well: it faces the held gap, so it plays nothing
                        # while the gap is open -- and when the gap closes
                        # again the merge keeps the copy, which then closes
                        # the preceding shot exactly as the pin did
                        # (measured: 0.20 off when it kept its own slope).
                        if shared and tangents[:1] == ("fixed",) and "in" in held:
                            self._hold_half(crv, frame, "in", held["in"])
                if not shared and keyed:
                    # Only now does a carried sample leave its old frame, and
                    # only once the new start holds a pose. Cut before the
                    # moves, its absence re-derived the following shot's first
                    # key while the move was snapshotting that key's tangents,
                    # and _hold_interior_tangents then pinned the damaged
                    # angle (measured: 0.48 degrees where the curve had -1.43,
                    # the shot 0.099 off).
                    self._cut_carried_sample(crv, crv, original, value)

        return _finish

    def _apply_plan(self, plan, retime_gaps: bool = False) -> None:
        """Execute *plan* over the scene's keyed content, fenceposts reconciled.

        The single chokepoint for every whole-shot mutation (respace,
        reorder, ripple, slide) so no path can move a shot while leaving
        part of its animation behind, or split/collapse a shared sample
        without accounting for it.

        ``retime_gaps`` is opt-in, and asked for by the caller rather than
        inferred from the store, because only the caller knows whether the
        bounds it is handing over are the ones the edit STARTED from. A
        bounds-only resize writes the new bounds before planning the ripple
        that follows it, so a gap that the user sees as unchanged reads as
        changed from here -- and would be retimed on the strength of that
        misreading. :meth:`respace` is the operation whose definition is
        "change every gap", so it is the one that asks.

        With it, a move that changes any GAP's width gets two more stages,
        because a rigid move is only lossless while every gap keeps its width:

        1. Each shot is PINNED -- a key on both of its bounds, inserted
           shape-preservingly -- so nothing outside a shot can change what
           plays inside it.
        2. Each changed gap's content is RETIMED into its new width, before
           the moves where the gap shrinks and after them where it grows.

        Both are no-ops for a pure translation (every shot moving by the same
        delta keeps every gap), so ripple and slide are untouched.

        Ordering is load-bearing. The pin is lossless, so it can run before
        the boundary check; the RETIME is not, so it runs after it. A collapsed
        gap is refused (:class:`ShotBoundaryConflict`) and a refusal has to
        leave the scene evaluating exactly as it did -- pinning it does, having
        retimed half its gaps does not. Pinning first is also what lets the
        check see the conflict at all: it is the shots' opening and closing
        poses that cannot share one frame, and until the pin those poses are
        not keys.
        """
        from mayatk.anim_utils.shots._shot_apply import ShotApply
        from mayatk.anim_utils.shots._shot_plan import ShotPlanner

        retimes = ShotPlanner.plan_gap_retimes(self.store, plan) if retime_gaps else []
        # ONE object set for every stage: what each envelope moves, what a
        # boundary can cut, what the retime has to reach. Resolved once,
        # before the pin adds keys, because no stage's set depends on
        # another's writes.
        content = self._content_objects() if cmds is not None else []
        if content and retimes:
            # Claimed as they are inserted: a pin is the system's own sample,
            # and once the bound it pins moves the claim is what lets it be
            # moved with it (or cleaned up) instead of left behind.
            bound_owner = {}
            for shot in self.store.sorted_shots():
                bound_owner.setdefault(float(shot.start), (shot.shot_id, "start"))
                bound_owner.setdefault(float(shot.end), (shot.shot_id, "end"))
            # EVERY bound, not only the edges of the gaps this edit retimes:
            # the gap hold that follows (_enforce_gap_holds) steps each gap's
            # last key, and it is the key on the NEXT shot's start that stops
            # the hold there -- measured 2026-09-07, pinning only the changed
            # gaps' edges let the hold reshape the first 20 frames of a shot
            # the respace never moved.  What keeps this from planting a key on
            # every flat curve is insert_keys itself, which declines a hold.
            pinned = ShotApply.pin_shot_bounds(self.store, content, report=True)
            for crv, frame in pinned:
                owner, edge = bound_owner.get(float(frame), (-1, ""))
                self.ledger.record_key(crv, frame, owner, edge)
            # A bound a HOLD spans gets no key (insert_keys declines one): it
            # is pinned at its held pose instead (_pin_held_bounds).
            self._pin_held_bounds(content)
            if pinned:
                logging.getLogger(__name__).debug(
                    "Respace: pinned %d shot-boundary key(s) so each shot's "
                    "content is its own.",
                    len(pinned),
                )

        hold_slopes = (
            self._hold_moved_slopes(plan, content)
            if cmds is not None
            else (lambda: 0)
        )
        finish = self._reconcile_boundaries(plan, retimes) if cmds is not None else None
        if retimes:
            ShotApply.retime_gaps(
                retimes, content, after_move=False, ledger=self.ledger
            )
        # Every envelope moves the whole keyed content, so nothing keyed
        # inside a moving shot is left behind whatever its member list says
        # -- and the list is not written to.  It used to be BACKFILLED with
        # everything keyed in the envelope to get the same guarantee, which
        # made a baked rig's forty proxy joints members of all twelve shots.
        ShotApply.apply(self.store, plan, objects=content or None)
        if finish is not None:
            finish()

        if retimes:
            ShotApply.retime_gaps(retimes, content, after_move=True, ledger=self.ledger)
        hold_slopes()
