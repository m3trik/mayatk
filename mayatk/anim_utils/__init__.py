# !/usr/bin/python
# coding=utf-8
"""Keys and curves, the shots system (Shot Sequencer, Shot Manifest; shots in the FBX, and in Unity), Smart
Bake, Key Stash, blendshape animation, playblast.

- ``AnimUtils``: keys found, made, retimed, copied and reduced; tangents, bookend keys, animation layers and the
  playback clock, each in its internal module (``_key_query``, ``_key_edit``, ``_key_timing``, ``_key_transfer``,
  ``_curve_optimize``, ``_curve_snapshot``, ``_tangents``, ``_tied_keys``, ``_anim_layers``, ``_timeline``).
- ``ScaleKeys``, ``StaggerKeys``, ``SegmentKeys``: keys scaled, staggered, and read as segments.
- ``WorldFitBake``: nodes reparented under a chosen target and keyed to keep their world motion.
- ``PlayblastExporter``: playblast capture, encoding and preview-render exports.
- :mod:`.blendshape_animator`, :mod:`.key_stash`, :mod:`.shots`, :mod:`.smart_bake`: morph animation, parked keys,
  shots, and the bake before export.
"""
