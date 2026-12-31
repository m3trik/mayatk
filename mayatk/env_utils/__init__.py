# !/usr/bin/python
# coding=utf-8
"""Scene Exporter, FBX and USD, scene files, a Maya run from outside, command ports, workspaces, namespace sandbox,
reference manager, hierarchy sync, the DCC Bridge to Blender, the Unity bridge, the live WebXR preview.

- ``EnvUtils``: the scene file and its settings (units, frame rate).
- ``FbxUtils``, ``UsdUtils``: FBX's MEL commands and options, and USD through Maya's ``mayaUsd``, with
  ``upstream_patches`` (the defects of both corrected) and ``UsdJointTrees``.
- ``MaSaving``, ``RigCensus``: objects of the scene as a ``.ma`` whole without Maya, and what of the scene is a rig.
- ``NamespaceSandbox``: a file's objects imported into a namespace of their own, looked at or taken, and cleared.
- ``WorkspaceManager``, ``WorkspaceMap``: workspaces, and Maya's adapter for pythontk's workspace map.
- ``MaterialRecords``, ``MayaExportMixin``: the ``materials`` record's producer, and the export hooks the hand-off
  bridges share.
- ``WebXrPreview``: the selection pushed to a live browser preview.
- ``MayaSceneFiles``, ``MayaWindowSceneFiles``: the ``maya`` operation host, a script run in a Maya of its own, in
  batch or in a whole Maya (what batch cannot do).
- ``CommandPorts``: this session's ports, for an external editor.
- ``DevTools``, ``ScriptConsole``: Maya's environment searched, and its Script Editor output mirrored.
- :mod:`.blender_bridge`, :mod:`.unity_bridge`, :mod:`.scene_exporter`, :mod:`.hierarchy_sync`,
  :mod:`.reference_manager`: the hand-offs, the export, the hierarchy diff, and references.
"""
