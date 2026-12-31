# !/usr/bin/python
# coding=utf-8
"""The scene record a lightmap bake leaves in Maya: markers, manifest, and the files they name.

:class:`LightmapRecords` binds ``ptk.LightmapRecordsBase``, which holds the rules, to
Maya's scene (:class:`~mayatk.light_utils.lightmap_baker._lightmap_host.MayaLightmapHost`)
and adds the lights an export draws into the probe. :class:`~mayatk.LightmapBaker` renders
the maps; the Texture Path Editor, the Scene Exporter and the FBX producer read the record
here without building a baker.
"""

from typing import Any, Dict, List, Optional

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

import pythontk as ptk

from mayatk.light_utils.lightmap_baker._lightmap_host import MayaLightmapHost


class LightmapRecords(ptk.LightmapRecordsBase, ptk.LoggingMixin):
    """Maya's lightmap markers and manifest, and the files they name."""

    HOST = MayaLightmapHost()

    #: ``UvUtils.create_lightmap_uvs`` moves the set it reuses to index 1, its UVs kept; a
    #: set renamed since the bake is found again under its old name alone, and one removed
    #: took the UVs the map was baked on.
    UV_SET_FIX = (
        "Re-run create_lightmap_uvs on them: it moves each lightmap set to "
        "index 1, keeping its UVs and so the bake (rename a set renamed since "
        "the bake back first; bake again an object whose set was removed), "
        "then export again."
    )

    @classmethod
    def highlight_lights(cls, objects: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """The lights an export draws into the probe as highlights: the
        highlight pass's input (``lights=`` on ``ptk.MeshConvert.fbx_to_glb``
        and ``finish_fbx_deliverable``), read now and handed over in memory.

        A lightmap holds no highlight, and the record no light (lightmaps 4).
        The lights are the bake's own, as its baseline recorded them
        (``ptk.BakeBaseline.lights_used``): a light Include Scene Lighting
        left out draws none, and a hidden one Include Hidden Lights switched
        on for the bake -- hidden again by now -- draws one. A map whose
        lights the baseline does not hold (baked before it did, or brought
        in) leaves it to every light that contributes now. The pass draws
        the strongest of them (``ptk.MeshConvert.HIGHLIGHT_MAX_LIGHTS``).

        Parameters:
            objects: The baked objects whose lights are read, as
                :meth:`_marker_records` scopes them (``None``: the scene's).

        Returns:
            ``[{"name", "light", "matrix"}]``: each light's leaf name, its
            ``ptk.LightStatement`` (``LightStatements.read``; a light the
            statement cannot hold is left out, said at DEBUG) and its node's
            world matrix in the frame (``Units.frame_matrix``: meters, +Y up,
            16 floats). Empty with no lightmap.
        """
        if cmds is None:
            return []
        from mayatk.core_utils.units import Units
        from mayatk.light_utils._light_utils import LightUtils
        from mayatk.light_utils.light_statements import LightStatements

        baked = [transform for transform, _info in cls._marker_records(objects)]
        if not baked:
            return []
        used = ptk.BakeBaseline.lights_used(cls.bake_state(), baked)
        if used is None:
            nodes = LightUtils.contributing_lights()
        else:
            nodes = [node for node in used if cmds.objExists(node)]
        if not nodes:
            return []
        pairs, notices = LightStatements.read(nodes)
        for notice in notices:
            cls.logger.debug("Probe highlights: %s", notice)
        return [
            {
                "name": transform.rsplit("|", 1)[-1],
                "light": statement,
                "matrix": Units.frame_matrix(
                    cmds.xform(transform, query=True, worldSpace=True, matrix=True)
                ),
            }
            for transform, statement in pairs
        ]
