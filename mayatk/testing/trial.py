# !/usr/bin/python
# coding=utf-8
"""``pythontk.Trial`` in Maya."""

import pythontk as ptk

from mayatk.testing.trial_host import MayaTrialHost


class Trial(ptk.Trial):
    """A tool tried over awkward Maya scenes: what it raised, changed that it was not given, left after
    one undo, or made otherwise where nothing should differ. See ``pythontk.Trial``.

    It starts new scenes, so it runs in a Maya of its own (mayapy, ``maya.python.exec``); in a person's
    it refuses to replace a scene that holds work.

    Example:
        print(mtk.Trial(mtk.mirror, options={"axis": ["x", "-z"]}, keeps=["shape"]).run())
        box = mtk.Trial.scene(history="skin", name="same name")   # an awkward scene to work in
    """

    HOST = MayaTrialHost
