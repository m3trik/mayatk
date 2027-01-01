# !/usr/bin/python
# coding=utf-8
"""Keys and curves, shots (Shot Sequencer, Shot Manifest; shots in the FBX, and in Unity), Smart Bake, Key Stash,
Blendshape Animator, playblast.

- ``AnimUtils``: keys found, made, retimed, copied and reduced; tangents, bookend keys, animation layers and the
  playback clock, each in its internal module (``_key_query``, ``_key_edit``, ``_key_timing``, ``_key_transfer``,
  ``_curve_optimize``, ``_curve_snapshot``, ``_tangents``, ``_tied_keys``, ``_anim_layers``, ``_timeline``,
  ``_motion_check``: whether objects still move as they did).
- ``ScaleKeys``, ``StaggerKeys``, ``SegmentKeys``: keys scaled, staggered, and read as segments.
- ``WorldFitBake``: nodes reparented under a chosen target and keyed to keep their world motion.
- ``Deformation``: the meshes an FBX would freeze (a lattice, a wave, a cache), found and sampled for the write.
- ``PlayblastExporter``: playblast capture, encoding and preview-render exports.
- :mod:`.blendshape_animator`, :mod:`.key_stash`, :mod:`.shots`, :mod:`.smart_bake`: morph animation, parked keys,
  shots, and the bake before export.
"""
