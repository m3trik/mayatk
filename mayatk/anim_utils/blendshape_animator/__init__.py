# !/usr/bin/python
# coding=utf-8
"""Morph animation on a blendShape's in-between targets (:class:`BlendshapeAnimator`).

- ``_blendshape_animator``: pythontk's animator bound to Maya, and the recovery of a setup.
- ``blendshape_host``: what that animator asks of Maya: the blendShape, its weight's keys, the tween meshes.
- ``recovery``: a corrupted blendShape node rebuilt.
"""
