# !/usr/bin/python
# coding=utf-8
"""Game Shader, material converter, shader converter, Arnold preview, render effects (per-object opacity and highlight),
shader templates, emissive groups, texture path editor, image to plane, the Marmoset Bridge and the Substance Bridge.

- ``MatUtils``: assignment, queries, duplicates, opacity, shading networks, texture files and paths, each in its
  internal module.
- ``GameShader``, ``ShaderConverter``, ``ShaderAttributeMap``: game shader networks built from texture maps, materials
  retyped to an exportable PBR shader, each channel's attribute per shader.
- ``MatConverter``, ``TexturePathEditor``, ``MatManifest``, ``MatSnapshot``: materials converted to a target workflow,
  texture paths repaired, the material-to-texture manifest, a material's state kept and restored.
- ``TextureBaker``, ``EmissiveGroups``, ``BakeSet``: a shaded surface baked to a texture, emissive groups, the bake sets.
- ``ArnoldBridge``: Arnold's render bridge.
- :mod:`.marmoset_bridge`, :mod:`.substance_bridge`, :mod:`.shader_templates`, :mod:`.render_opacity`,
  :mod:`.image_to_plane`: the Toolbag and Painter bridges, shader templates, render effects, images on planes.
"""
