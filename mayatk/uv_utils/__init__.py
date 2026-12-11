# !/usr/bin/python
# coding=utf-8
"""UV tools, Shell Xform, Texture Combine (atlas combine, UV and texture transfer), the RizomUV bridge.

- Packing with two engines (``_uv_pack``), an external auto-unwrap round trip (``_auto_unwrap``), and texture-budget
  analysis (``_uv_budget``).
- ``TextureTransfer``: a mesh's textures moved from one UV layout to another, with no bake.
- :mod:`.rizom_bridge`, :mod:`.texture_combine`: RizomUV, and several materials combined into one.
"""

# Lazy-loaded via parent package - no explicit imports needed
