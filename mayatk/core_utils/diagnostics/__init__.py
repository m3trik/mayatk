# !/usr/bin/python
# coding=utf-8
"""Checks and repairs: a scene's meshes, transforms, UVs, curves and settings, and a game-readiness audit.

- ``MeshDiagnostics``, ``TransformDiagnostics``, ``UvDiagnostics``, ``AnimCurveDiagnostics``: each kind checked, with
  its optional repair.
- ``SceneDiagnostics``: color management, unknown nodes and plug-ins.
- ``SceneAnalyzer``: the audit over meshes, materials and textures; ``audit_records``: its profiles, records and
  report.
"""

# Lazy-loaded via parent package (mayatk.core_utils or mayatk root)
# No explicit imports needed - bootstrap_package handles attribute resolution
