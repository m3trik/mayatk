# !/usr/bin/python
# coding=utf-8
"""What a file carries beside its scene, settled once it has landed: the nodes that hold
the sender's records, and those that hold its other clips.

One part of what :class:`~mayatk.env_utils.blender_bridge._scene_import.BlenderSceneImport` lands.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pythontk as ptk


class _CarrierLanding:
    """Takes or drops the sender's records, parks its other clips, and settles the carriers left."""

    def __init__(self, logger: Any) -> None:
        self.logger = logger

    @staticmethod
    def take(nodes: List[str], takes: bool) -> List[str]:
        """Settle the carriers of the sender's records among *nodes*, which a ``.ma`` brought:
        where this scene *takes* the sender's place they are its own, made as it makes them;
        another scene keeps its own records, and they go. Returns the nodes still here."""
        import maya.cmds as cmds

        from mayatk.node_utils.data_nodes import DataNodes

        if not nodes:
            return nodes
        makes = {ptk.Scope.PRIVATE: ("network", DataNodes.ensure_internal), ptk.Scope.DELIVERABLE: ("transform", DataNodes.ensure_export)}
        for scope, (kind, ensure) in makes.items():
            for node in cmds.ls(nodes, type=kind) or []:
                if not DataNodes.is_carrier(node, scope):
                    continue
                if not takes:
                    DataNodes.discard_carriers({scope: node})
                elif node == DataNodes.name(scope):
                    ensure()
        return cmds.ls(nodes) or []

    def park(self, nodes: List[str], path: str) -> List[str]:
        """Put each clip the file holds beside what plays (``ptk.GltfToMa.CLIP``) in Key
        Stash, on the nodes it keys, as a multi-take FBX's are
        (:meth:`FbxUtils.import_scene`); return *nodes* without what held them."""
        import maya.cmds as cmds

        from mayatk.env_utils.fbx_utils import FbxUtils

        said = ptk.GltfToMa
        holders = [n for n in cmds.ls(nodes, type="network") or [] if cmds.attributeQuery(said.CLIP, node=n, exists=True)]
        if not holders:
            return nodes
        active, parked = FbxUtils.hook("take_stash"), []
        for holder in sorted(holders, key=ptk.StrUtils.natural_sort_key):  # the file's order: numbered as they were written
            clip = cmds.getAttr(f"{holder}.{said.CLIP}")
            curves, on = (self._held(f"{holder}.{word}") for word in (said.CURVES, said.NODES))
            plan = [(curves[i], on[node], plug) for i, (node, plug) in enumerate(json.loads(cmds.getAttr(f"{holder}.{said.KEYED}")))]
            try:
                if active and FbxUtils.stash_curves(active(), path, clip, plan):
                    parked.append(clip)
                else:
                    self.logger.warning(f"The clip {clip!r} is not in the scene: Key Stash did not take it.")
            except Exception as error:  # noqa: BLE001 - the import already landed
                self.logger.warning(f"The clip {clip!r} could not be parked in Key Stash ({error}).", exc_info=True)
            cmds.delete([n for n in cmds.ls(list(curves.values())) or []] + [holder])
        if parked:
            self.logger.info("Parked in Key Stash: " + ", ".join(map(repr, parked)))
        return cmds.ls(nodes) or []

    @staticmethod
    def _held(plug: str) -> Dict[int, str]:
        """``{index: the node}`` wired to each element of the array *plug*."""
        import maya.cmds as cmds

        pairs = cmds.listConnections(plug, source=True, destination=False, connections=True, fullNodeName=True) or []
        return {int(into.rsplit("[", 1)[-1][:-1]): node for into, node in zip(pairs[::2], pairs[1::2])}

    @staticmethod
    def settle() -> None:
        """Settle the records carriers an import left (``DataNodes.migrate``)."""
        from mayatk.node_utils.data_nodes import DataNodes

        DataNodes.migrate()
