# Blender scene -> Maya's own text. Rendered by BlenderSceneImport -- do not edit by hand.

"""Open a .blend with no window and write it as a ``.ma``, with what that has no place for
in a block at its top.

blendertk writes it (``MayaBridge.convert_scene``), by the one writer a send and a Save As
from an open Blender use, so a scene arrives alike whichever way it comes.

Runs under ``blender --background --factory-startup``, or under Maya's own Python with
Blender's Python module where no Blender is installed. The run is judged by its
artifact, never by the exit code (Blender exits 0 after a script that raised), so a
failed one leaves none.
"""

import logging
import sys

if "bpy" not in sys.modules:  # Maya's Python, not Blender's own process
    # Qt for Python wraps every import once loaded, which stops Blender's module from
    # starting; nothing here opens a window.
    sys.modules.update(dict.fromkeys(("PySide6", "shiboken6")))

__TOOLKITS__
import pythontk as ptk

SRC_PATH = r"__SRC_PATH__"
OUT_PATH = r"__OUT_PATH__"
# Where an image stored in the .blend, with no file of its own, is written.
MEDIA_DIR = r"__MEDIA_DIR__"
# What the writer is asked over a whole scene's defaults (``MayaBridge`` params).
PARAMS = __PARAMS__


def progress(done, total, text):
    """A marker the parent's footer follows while the conversion runs."""
    print(ptk.ProgressRelay.line(done, total, text), flush=True)


def warn(text):
    """A marked line reaches the person who pulled (``ptk.ScriptRunResult.warnings``)."""
    print("::WARNING:: " + text, flush=True)


def main():
    import bpy

    # blendertk's own warnings and errors, marked as warn's are.
    logging.basicConfig(level=logging.INFO, format="::%(levelname)s:: %(message)s", stream=sys.stdout)
    try:
        from blendertk.env_utils.maya_bridge._maya_bridge import MayaBridge
    except ImportError as error:
        raise RuntimeError(
            f"the part of this toolkit that runs in Blender (blendertk) could not be loaded ({error}); "
            "mayatk.BlenderSceneImport().toolkit.fetch() downloads it"
        ) from error
    progress(0, 2, "Converting the scene")
    if not MayaBridge().convert_scene(SRC_PATH, OUT_PATH, params=PARAMS, media_dir=MEDIA_DIR or None):
        raise RuntimeError("nothing was written; the lines above say why")
    saved, here = tuple(bpy.data.version[:2]), bpy.app.version[:2]
    if saved > here:
        warn(
            "The scene was saved by Blender {}.{} and read by {}.{}: what the newer one "
            "added may be missing.".format(*saved, *here)
        )
    progress(2, 2, "Converted")


ptk.ProcessExit.run(main)
