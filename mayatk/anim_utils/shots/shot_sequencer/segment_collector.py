# !/usr/bin/python
# coding=utf-8
"""Segment collection and attribute extraction for the shot sequencer.

pythontk's ``SegmentCollector`` over Maya's anim curves.  The panel calls these
directly, passing in only the data they need.
"""

from __future__ import annotations

import logging

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

from pythontk.core_utils.engines.shots.segment_collector import (
    SegmentCollector as _SegmentCollectorCore,
)

__all__ = [
    "SegmentCollector",
]


class SegmentCollector(_SegmentCollectorCore):
    """The shared collector, and what reads a Maya anim curve."""

    @staticmethod
    def abbreviate_attrs(attrs) -> str:
        """Compact, sorted summary of attribute names for a clip's center
        label (``translateX`` -> ``tx``): :meth:`Attributes.abbreviate_attrs`,
        its short-name overrides included.  blendertk's twin abbreviates its
        Maya-style channel labels the same way.
        """
        from mayatk.node_utils.attributes._attributes import Attributes

        return Attributes.abbreviate_attrs(attrs)

    @staticmethod
    def extract_attributes(segments) -> list:
        """Extract attribute names from animation curves in the given segments.

        Only includes attributes whose curves actually have keyframes
        within the segment's time range.  Uses a curve→attr cache to
        avoid repeated ``listConnections`` calls, and checks the
        segment's own ``keyframes`` list (already collected upstream)
        instead of issuing per-curve ``cmds.keyframe`` queries.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        attrs: set = set()
        _curve_attr_cache: dict = {}

        for seg in segments:
            seg_start = seg.get("start")
            seg_end = seg.get("end")
            seg_keys = seg.get("keyframes")
            for curve in seg.get("curves", []):
                try:
                    crv_str = str(curve)
                    if crv_str not in _curve_attr_cache:
                        plugs = AnimUtils.driven_plugs(crv_str)
                        _curve_attr_cache[crv_str] = (
                            plugs[0].rsplit(".", 1)[-1] if plugs else None
                        )

                    attr = _curve_attr_cache[crv_str]
                    if attr is None:
                        continue

                    if seg_start is not None and seg_end is not None:
                        if seg_keys:
                            if attr not in attrs:
                                crv_keys = cmds.keyframe(
                                    crv_str,
                                    query=True,
                                    timeChange=True,
                                    time=(seg_start, seg_end),
                                )
                                if not crv_keys:
                                    continue
                        else:
                            crv_keys = cmds.keyframe(
                                crv_str,
                                query=True,
                                timeChange=True,
                                time=(seg_start, seg_end),
                            )
                            if not crv_keys:
                                continue

                    attrs.add(attr)
                except Exception:
                    # Attribute discovery is best-effort, but a failing curve
                    # (deleted mid-query, ambiguous name) is worth a trace.
                    logging.getLogger(__name__).debug(
                        "extract_attributes: skipped curve '%s'", curve, exc_info=True
                    )
        return sorted(attrs)

    @staticmethod
    def has_key_at(curve, t: float) -> bool:
        """Whether *curve* carries a key at *t* (within 1e-3 frames):
        :meth:`summary_times`' reader."""
        try:
            return bool(
                cmds.keyframe(
                    str(curve),
                    query=True,
                    keyframeCount=True,
                    time=(t - 1e-3, t + 1e-3),
                )
            )
        except RuntimeError:  # the curve went away under the query
            return False

    @staticmethod
    def build_curve_preview(crv, t_start, t_end, hidden_times=()):
        """Bezier shape data for one anim curve, clipped to ``[t_start, t_end]``.

        The curve read as a host-free ``pythontk.KeyCurve``
        (:meth:`AnimUtils.get_key_curves`) and windowed by
        ``KeyCurve.to_preview``: the keys in range plus one bounding key each
        side, ``{keys, segments, broken, hidden, weighted, val_min, val_max}``
        -- the DCC-agnostic dict the widget painter draws with
        ``QPainterPath.cubicTo`` / ``lineTo``.  Every span but a ``step`` /
        ``stepnext`` one is the cubic Maya evaluates (a ``linear`` tangent is
        an angle like any other), its control points from the tangent angles
        and weights.

        Parameters
        ----------
        crv : str
            Maya animCurve node name.
        t_start, t_end : float
            Visible time range to clip to.
        hidden_times : iterable of float
            Key times the widget draws without a dot (``hidden``): keys that
            shape the curve but are not the animator's -- the shot system's
            claimed bound samples.

        Returns
        -------
        dict or None
            *None* when the curve has no usable data in the range.
        """
        if cmds is None:
            return None
        from mayatk.anim_utils._anim_utils import AnimUtils

        try:
            curves = AnimUtils.get_key_curves([str(crv)])
        except RuntimeError:  # the curve went away under the query
            return None
        if not curves:
            return None
        return curves[0].to_preview(t_start, t_end, hidden_times)
