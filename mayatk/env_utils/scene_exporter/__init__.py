# !/usr/bin/python
# coding=utf-8
"""The Scene Exporter's Maya half: the export, its scope and its FBX and USD options over pythontk's
``SceneExporterBase`` (``SceneExporter``).

- ``TaskManager``: the tasks and checks a run performs, declared as the panel's rows in ``task_definitions``.
- ``_task_scene``, ``_task_animation``, ``_task_textures``, ``_task_checks``, ``_task_data``: the tasks by phase, the
  checks, and the state a run shares.
"""
