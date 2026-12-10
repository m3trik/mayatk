# !/usr/bin/python
# coding=utf-8
"""Undo steps (OpenMaya edits included), working units, components, ``AutoInstancer``, the MASH bridge, the
scene audit, live preview.

- ``CoreUtils``: undo chunks, suspended refresh, the selection; ``BoundingBox``.
- ``Components``: mesh components mapped to their objects, contiguous edges, islands and borders.
- ``Units``: Maya's lengths and angles, converted by the kind of query that read them.
- ``UndoRecorder``: OpenMaya edits as one ordinary undo step; ``ScriptJobManager``: Maya's events, subscribed in one
  place.
- ``Preview``: an operation previewed, and replayed on commit.
- ``MeshRays``: rays through the scene's meshes; ``MashToolkit``: MASH networks built and baked.
- :mod:`.auto_instancer`, :mod:`.diagnostics`, :mod:`.plugins`: identical meshes instanced, the scene's checks and
  repairs, and the plug-ins mayatk loads.
"""
