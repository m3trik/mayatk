# !/usr/bin/python
# coding=utf-8
"""A Blender scene in, a Maya file out, from a command line::

    python -m mayatk scene.blend scene.ma

Runs Maya with no window (``BlenderSceneImport.convert_file``); no Blender is needed for a .blend.
"""

import sys

from mayatk import BlenderSceneImport

if __name__ == "__main__":
    sys.exit(BlenderSceneImport.main())
