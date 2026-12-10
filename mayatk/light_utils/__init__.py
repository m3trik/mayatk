# !/usr/bin/python
# coding=utf-8
"""Lightmap Baker, light rigs, light layer baker, HDR manager, lights from geometry.

- ``LightRig``: named light rigs saved, swapped and restored.
- ``LightStatements``: Maya's read and build of pythontk's ``LightStatement``.
- ``LightLayerBaker``: each light of a rig baked alone, for a look match.
- ``HdrManager``: Arnold's HDR environment.
- :mod:`.lightmap_baker`: lightmaps baked for game engines.
"""

# Lazy-loaded via parent package - no explicit imports needed
