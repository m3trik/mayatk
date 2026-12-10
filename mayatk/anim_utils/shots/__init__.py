# !/usr/bin/python
# coding=utf-8
"""Shots in Maya: the DCC layer under pythontk's one shot store.

- ``MayaShotsHost``, ``MayaScenePersistence``: the store's Maya host.
- ``Detection``: shot regions found in the scene, over pythontk's engine math.
- ``ShotApply``: a multi-shot change, planned in ``_shot_plan``, committed to the scene.
- :mod:`.shot_manifest`, :mod:`.shot_sequencer`: the Shot Manifest's and the Shot Sequencer's Maya halves.
"""
