# What reads a sent Maya scene in Blender, for every script that does: BlenderBridge.render_context
# puts this text where a template names LANDING, after the lines that let this Blender import
# the sender's blendertk and pythontk. Hidden from the panel (the underscore), never run alone.
import pythontk


def scene_import():
    """blendertk's importer. Raises ImportError where it, or the pythontk it runs on, was
    loaded here before and is older than the sender's."""
    from blendertk.env_utils.maya_bridge._scene_import import MayaSceneImport

    if not hasattr(pythontk, "MaReading"):
        raise ImportError("the blendertk or pythontk here is older than the sender's: update both")
    return MayaSceneImport


def import_payload(path, **options):
    """Bring the scene at *path* in and return the new objects
    (``blendertk.MayaSceneImport.import_payload``, which says what *options* are)."""
    return scene_import()(log_level="WARNING").import_payload(path, **options)
