# !/usr/bin/python
# coding=utf-8
"""Morph animation on a blendShape's in-between targets (``BlendshapeAnimator``, the facade).

- ``Creator``, ``Applicator``: the tween meshes made, and their edits applied back to the targets.
- ``Keyframes``: the blendShape's keys; ``Target``, ``Targets``: the tween meshes and their registry.
- ``Validator``, ``Recovery``: a setup checked, and a corrupted one repaired.
"""
