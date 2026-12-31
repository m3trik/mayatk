# !/usr/bin/python
# coding=utf-8
"""A Blender scene in, a Maya file out, from a command line::

    python -m mayatk scene.blend scene.ma

The file is the one Blender's side writes (``BlenderSceneImport.convert_file``); Maya runs, with no
window, only for what it alone makes and is asked for: another shader, thinned keys.
"""

import sys

from mayatk import BlenderSceneImport

if __name__ == "__main__":
    sys.exit(BlenderSceneImport.main())
