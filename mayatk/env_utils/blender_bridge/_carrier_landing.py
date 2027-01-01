# !/usr/bin/python
# coding=utf-8
"""What a file carries beside its scene, settled once it has landed: the nodes that hold
the sender's records, and the keys parked beside what plays.

One part of what :class:`~mayatk.env_utils.blender_bridge._scene_import.BlenderSceneImport` lands.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

import pythontk as ptk

from mayatk.env_utils.blender_bridge._landed_names import _LandedNames


class _CarrierLanding:
    """Takes or drops the sender's records, parks its clips, and settles the carriers left."""

    def __init__(self, logger: Any) -> None:
        self.logger = logger

    @staticmethod
    def take(nodes: List[str], takes: bool) -> List[str]:
        """Settle the carriers of the sender's records among *nodes*, which a ``.ma`` brought.
        Where this scene *takes* the sender's place they are its own, made as it makes them;
        another scene keeps its own, and they go: what a delivery states of its objects joins
        that first (``DataNodes.merge_carriers``), or no export would know of it. What a hand-off
        carries of the private one goes either way: those records were read of the file, and land
        by their owners in a scene with records of its own as in an empty one. Returns the nodes
        still here."""
        import maya.cmds as cmds

        from mayatk.node_utils.data_nodes import DataNodes

        if not nodes:
            return nodes
        makes = {ptk.Scope.PRIVATE: ("network", DataNodes.ensure_internal), ptk.Scope.DELIVERABLE: ("transform", DataNodes.ensure_export)}
        for scope, (kind, ensure) in makes.items():
            for node in cmds.ls(nodes, type=kind) or []:
                if not DataNodes.is_carrier(node, scope):
                    continue
                played = cmds.listConnections(node, source=True, destination=False, type="animCurve") or []
                own = takes and node == DataNodes.name(scope)
                if own and scope is ptk.Scope.PRIVATE:
                    own = _CarrierLanding._keep_own()
                if own:
                    ensure()
                elif not takes and scope is ptk.Scope.DELIVERABLE:
                    # By a name no scene's own has: one that has none would take it for that.
                    DataNodes.merge_carriers({scope: cmds.rename(node, f"{DataNodes.name(scope)}_sent")}, rename=_CarrierLanding._landed(nodes))
                elif not takes or scope is ptk.Scope.PRIVATE:
                    DataNodes.discard_carriers({scope: node})
                over = [curve for curve in cmds.ls(played) if not cmds.listConnections(curve, source=False)]
                if over:  # Maya warns of a delete with nothing to delete
                    cmds.delete(over)
        return cmds.ls(nodes) or []

    @staticmethod
    def _landed(nodes: List[str]) -> Callable[[str], Optional[str]]:
        """``landed(name)``: what the one of *nodes* a record of the file names is called here, a
        whole path (``|a|b``) by its whole path."""
        resolve = _LandedNames.resolver(nodes, None)

        def landed(name: str) -> Optional[str]:
            node = resolve(name.lstrip("|"))
            return node if node is None or name.startswith("|") else node.rsplit("|", 1)[-1]

        return landed

    @staticmethod
    def _keep_own() -> bool:
        """Take off the scene's private carrier what its owners land; whether anything is left."""
        from mayatk.audio_utils._audio_utils import AudioUtils
        from mayatk.node_utils.data_nodes import DataNodes

        scope, own = ptk.Scope.PRIVATE, ptk.SceneRecords.scene_own()
        for spec in ptk.SceneRecords.all():
            if spec.scope is scope and spec not in own:
                DataNodes.remove(scope, spec.key)
        for track in AudioUtils.list_tracks():
            AudioUtils.delete_track(track)
        return any(DataNodes.read(scope, spec.key) for spec in own)

    @staticmethod
    def clips(nodes: List[str]) -> Optional[Dict[str, Any]]:
        """Take the keys the file keeps parked (``ptk.MaKeyStash``) off the carrier of its
        records among *nodes*, before that is taken or dropped, each told by the nodes that
        landed: what :meth:`park` keeps here. ``None`` for a file with none."""
        import maya.cmds as cmds

        from mayatk.node_utils.data_nodes import DataNodes

        spec, stash = ptk.SceneRecords.KEY_STASH, DataNodes.owners().get(ptk.SceneRecords.KEY_STASH.key)
        for node in cmds.ls(nodes, type="network") or [] if stash else []:
            if DataNodes.is_carrier(node, spec.scope) and cmds.attributeQuery(spec.key, node=node, exists=True):
                record = spec.decode(cmds.getAttr(f"{node}.{spec.key}") or "")
                cmds.deleteAttr(f"{node}.{spec.key}")
                if record:
                    return stash.landed(record, _LandedNames.finder(nodes))
        return None

    def park(self, clips: Optional[Mapping[str, Any]], shots: Mapping[int, int]) -> None:
        """Keep *clips* (:meth:`clips`) in this scene's Key Stash, beside its own; *shots*,
        what each of the file's shots is numbered here."""
        from mayatk.node_utils.data_nodes import DataNodes

        if not clips:
            return
        spec = ptk.SceneRecords.KEY_STASH
        DataNodes.flush_owners()
        ctx = ptk.TransferContext(remaps={"shot_id": dict(shots)})
        ptk.RecordTransfer.merge_record(DataNodes, spec, clips, ctx, respelled=True)
        DataNodes.owners()[spec.key].invalidate()
        for note in ctx.notes:
            self.logger.info(note)
        self.logger.info("Parked in Key Stash: " + ", ".join(repr(clip["label"]) for clip in clips["clips"]))

    @staticmethod
    def settle() -> None:
        """Settle the records carriers an import left (``DataNodes.migrate``)."""
        from mayatk.node_utils.data_nodes import DataNodes

        DataNodes.migrate()
