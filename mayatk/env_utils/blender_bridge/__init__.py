# !/usr/bin/python
# coding=utf-8
"""The Blender bridge: the Maya selection exported, and an import template run on it in Blender (``BlenderBridge``).

- ``BlenderSceneImport``: a ``.blend``, ``.glb`` or ``.gltf`` brought back into Maya.
- ``Parameters``: what its panel exposes; :mod:`.templates`: the scripts it runs in Blender.
- ``BlenderLightmapBake``: the tool the bake's script names (``BlenderBridge.TOOLS``), with the
  settings of its own (their rows: ``blender_lightmap_parameters``); the bridge holds none of it.
"""
