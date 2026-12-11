# !/usr/bin/python
# coding=utf-8
"""``Selection``, naming, primitives, snap, bevel, bridge, mirror, cut on axis, duplicate linear, duplicate radial,
duplicate grid, dynamic pipe, curtain, rack builder, LODs.

- ``Bevel``, ``Bridge``, ``CutOnAxis``, ``TargetWeld``, ``Snap``: edges beveled and bridged, a mesh cut on an axis,
  vertices welded and snapped.
- ``DuplicateLinear``, ``DuplicateRadial``, ``DuplicateGrid``: copies in a line, a circle, a grid.
- ``Primitives``, ``DynamicPipe``, ``RackBuilder``: primitives, a pipe lofted along locators, a 19-inch rack.
- ``LodUtils``: LOD groups read, made and conformed to the one convention.
- ``Selection``: selection by type, hierarchy and rig.
- :mod:`.naming`, :mod:`.curtain`, :mod:`.macros`: renaming, draped cloth, hotkey macros.
"""

# Lazy-loaded via parent package - no explicit imports needed
