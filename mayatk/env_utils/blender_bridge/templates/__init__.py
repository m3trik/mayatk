# !/usr/bin/python
# coding=utf-8
"""Blender-side import recipes for the Blender bridge.

Each ``*.py`` here is an executable Blender Python script with ``__KEY__`` placeholders that
:class:`BlenderBridge` substitutes (the scene's path + parameter values) before launching Blender with
``--python``. A ``# Mode:`` line in its header declares the supported modes (``ptk.ScriptDeclaration``). Underscore-prefixed
files are ignored by template discovery.
"""
