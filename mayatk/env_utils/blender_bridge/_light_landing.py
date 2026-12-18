# !/usr/bin/python
# coding=utf-8
"""The sender's lights, built on the transforms that arrived: a document's ``lights`` section.

One part of what :class:`~mayatk.env_utils.blender_bridge._scene_import.BlenderSceneImport` lands.
"""

from __future__ import annotations

from typing import Any, List, Tuple

import pythontk as ptk

from mayatk.env_utils.blender_bridge._landed_names import _LandedNames


class _LightLanding:
    """Builds each stated light on the transform that arrived for it."""

    def __init__(self, logger: Any) -> None:
        self.logger = logger

    def build(
        self,
        manifest: Any,
        landed: List[Tuple[Any, Tuple[str, ...]]],
    ) -> int:
        """Give each light the manifest's ``lights`` section states what only Maya sets of
        it (``LightStatements.build``); return how many statements met their node (what
        was not built of them is in the notices).

        The ``.ma`` holds each light already, where and how it stands; its renderer's
        settings, and what another renderer calls them here, take Maya. Each entry's path
        is met with the transform that landed on it (*landed*, :meth:`_landed_paths`; a
        name Maya renamed on a clash with a node from before the import reads as the name
        it took, ``_LandedNames.landed_as``) through ``ptk.LightTransfer.match``. A ``hidden`` entry
        is left hidden, its light shape alone, so the node's children stay as they are.
        Every notice is logged by name: a statement whose node did not arrive, a light
        Maya cannot build.

        Parameters:
            manifest: The ``ptk.HandoffManifest``.
            landed: ``(handle, path)`` for each transform the import landed.
        """
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.light_utils._light_utils import LightUtils
        from mayatk.light_utils.light_statements import LightStatements

        transfer = ptk.LightTransfer
        entries, notices = transfer.read(manifest)
        nodes = CoreUtils.resolve_handles([h for h, _ in landed], drop_dead=False)
        live = [n for n in nodes if n]
        wanted = {name for e in entries for name in e[transfer.PATH]}
        taken = _LandedNames.taken_before(live)

        def as_sent(name: str) -> str:
            if name in wanted:
                return name
            hits = [w for w in wanted if _LandedNames.landed_as(name, w, taken)]
            return hits[0] if len(hits) == 1 else name

        arrived = {
            node: [as_sent(name) for name in path]
            for node, (_h, path) in zip(nodes, landed)
            if node
        }
        lit = set(LightUtils.all_lights())
        lights = [
            node
            for node in arrived
            if lit.intersection(
                cmds.listRelatives(node, shapes=True, fullPath=True) or []
            )
        ]
        match = transfer.match(entries, arrived, lights)
        notices += match.notices
        hidden = []
        for node, entry in match.pairs:
            built, said = LightStatements.build(node, entry[transfer.LIGHT])
            notices += said
            if entry.get(transfer.HIDDEN):
                hidden.append(built)
        if hidden:
            lit = set(LightUtils.all_lights())  # a build that refused made none
            for shape in lit.intersection(
                cmds.listRelatives(hidden, shapes=True, fullPath=True) or []
            ):
                cmds.setAttr(f"{shape}.visibility", False)
        for notice in notices:
            self.logger.warning(notice)
        self.logger.info(
            f"Lights: {len(match.pairs)} of {len(entries)} statement(s) met their node."
        )
        return len(match.pairs)
