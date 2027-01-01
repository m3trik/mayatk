# !/usr/bin/python
# coding=utf-8
"""Recovery utilities for corrupted blendShape setups."""

from typing import Optional

import pythontk as ptk

try:
    from maya import cmds
except ImportError:
    pass

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.anim_utils.blendshape_animator.blendshape_host import (
    MayaBlendshapeHost,
    MayaBlendshapeSetup,
)


class Recovery(ptk.LoggingMixin):
    """Utilities for recovering from corrupted blendShape setups."""

    @classmethod
    @CoreUtils.undoable
    def fix_corrupted_animation(cls, base_mesh: str, target_mesh: str) -> bool:
        """Rebuild the blendShape of *base_mesh* toward *target_mesh*, with its keys,
        the shapes of its in-betweens and what weighs them.

        Returns:
            False with the node as it was (logged): it deforms another mesh too, has
            another target, cannot be deleted, or could not be built again.
        """
        cls.logger.info("=== RECOVERY: Fixing corrupted animation ===")

        host = MayaBlendshapeHost()
        old_blendshape = host.blendshape_of(base_mesh)
        if old_blendshape is None:
            cls.logger.error("No blendShape found to fix")
            return False

        meshes = cmds.blendShape(old_blendshape, query=True, geometry=True)
        if len(meshes) > 1:
            cls.logger.error(
                f"{old_blendshape} deforms {', '.join(meshes)}: built again for "
                f"{base_mesh} alone, the others would lose their shapes. No changes made."
            )
            return False

        # Guard: this recovery rebuilds with only ONE target (target_mesh),
        # then deletes the ENTIRE old node — on a multi-target blendShape
        # that destroys every other target and its animation. Recovery only
        # supports single-target nodes; refuse rather than silently drop the
        # rest. (Full index-aware recovery is a larger change — not
        # attempted here.) An in-between is no target: its shape is carried over.
        setups = host.setups(host.find(base_mesh))
        if len(setups) > 1:
            cls.logger.error(
                f"{old_blendshape} has {len(setups)} targets "
                f"({[host.name(setup.target) for setup in setups]}) - recovery only "
                "supports single-target blendShape setups. Rebuilding would destroy "
                "the other targets and their animation. Aborting; no changes made."
            )
            return False
        old_weight = setups[0].weight_plug if setups else f"{old_blendshape}.weight[0]"

        refusal = cls._refusal(old_blendshape, old_weight)
        if refusal:
            cls.logger.error(f"{old_blendshape} {refusal}. No changes made.")
            return False

        locked, keyframes = cmds.getAttr(old_weight, lock=True), []
        if locked:  # Maya says that a locked one has no keys
            cmds.setAttr(old_weight, lock=False)
        try:
            times = cmds.keyframe(old_weight, query=True, timeChange=True)
            values = cmds.keyframe(old_weight, query=True, valueChange=True)
            if times and values:
                keyframes = list(zip(times, values))
                cls.logger.info(f"  Saved {len(keyframes)} keyframes")
        except RuntimeError:
            cls.logger.warning("No keyframes found to preserve")
        if locked:
            cmds.setAttr(old_weight, lock=True)

        # Build the replacement BEFORE deleting the corrupted node — a failed
        # rebuild (dead/mismatched target) must leave the original setup
        # intact. A temporary name avoids colliding while both nodes exist.
        # Use the short (leaf) name when synthesising a node name — full DAG
        # paths contain "|" which is illegal in Maya node names (Bug 14).
        base_short = base_mesh.rsplit("|", 1)[-1]
        try:
            new_blendshape = cmds.blendShape(
                target_mesh,
                base_mesh,
                name=f"{base_short}_BS_fixed",
                frontOfChain=True,
                origin="world",
            )[0]
        except (RuntimeError, ValueError) as e:
            cls.logger.error(f"Rebuild failed — original blendShape left intact: {e}")
            return False

        old_name, why = old_blendshape, "Maya kept it"
        try:
            if setups:
                new = MayaBlendshapeSetup(setups[0].base, None, new_blendshape)
                cls._carry_shapes(setups[0], new)
            character = host.character_of(old_weight)
            if character:  # first: one without a member goes with its last
                cmds.character(f"{new_blendshape}.weight[0]", forceElement=character)
            cmds.delete(old_blendshape)
        except (RuntimeError, ValueError, TypeError) as e:
            why = e
        if cmds.objExists(old_blendshape):  # the two would move the mesh twice as far
            cmds.delete(new_blendshape)
            cls.logger.error(f"{old_blendshape} could not be replaced: {why}")
            return False
        cls.logger.info("Removed corrupted blendShape")
        new_blendshape = cmds.rename(new_blendshape, old_name)
        cls.logger.info(f"Created fresh blendShape: {new_blendshape}")

        if keyframes:
            for time_val, weight_val in keyframes:
                cmds.setKeyframe(
                    new_blendshape,
                    attribute="weight[0]",
                    time=time_val,
                    value=weight_val,
                )

            start_time, end_time = keyframes[0][0], keyframes[-1][0]
            cmds.keyTangent(
                new_blendshape,
                attribute="weight[0]",
                time=(start_time, end_time),
                inTangentType="linear",
                outTangentType="linear",
            )

            cls.logger.info(f"Restored {len(keyframes)} keyframes with linear tangents")
        if locked:
            cmds.setAttr(f"{new_blendshape}.weight[0]", lock=True)

        cls.logger.info("Animation fixed! Test by scrubbing timeline.")
        return True

    @staticmethod
    def _refusal(blendshape: str, weight: str) -> Optional[str]:
        """Why *blendshape* cannot be replaced by another, or ``None``: what keeps it from
        being deleted, or what moves its *weight* from being given to the other."""
        if cmds.referenceQuery(blendshape, isNodeReferenced=True):
            return "is a referenced file's: recover it there"
        if cmds.lockNode(blendshape, query=True, lock=True)[0]:
            return "is locked: unlock it first"
        return MayaBlendshapeHost.moved_by(weight)

    @classmethod
    def _carry_shapes(cls, old: MayaBlendshapeSetup, new: MayaBlendshapeSetup) -> None:
        """Give *new* the in-betweens of *old* and what weighs its shapes (its envelope, a
        falloff, what is painted): a tween that was finalized is held by the node alone."""
        shapes = f"{old.morph}.inbetweenInfoGroup[{old.weight_index}].inbetweenInfo"
        names = f"{new.morph}.inbetweenInfoGroup[{new.weight_index}].inbetweenInfo"
        carried = 0
        for item in cmds.getAttr(old.items, multiIndices=True) or []:
            if item == old.WHOLE:
                continue
            was, now = f"{old.items}[{item}]", f"{new.items}[{item}]"
            for attr, kind in (
                ("inputPointsTarget", "pointArray"),
                ("inputComponentsTarget", "componentList"),
            ):
                held = cmds.getAttr(f"{was}.{attr}") or []
                cmds.setAttr(f"{now}.{attr}", len(held), *held, type=kind)
            name = cmds.getAttr(f"{shapes}[{item}].inbetweenTargetName") or ""
            cmds.setAttr(f"{names}[{item}].inbetweenTargetName", name, type="string")
            mesh = cmds.connectionInfo(
                f"{was}.inputGeomTarget", sourceFromDestination=True
            )
            if mesh:
                cmds.connectAttr(mesh, f"{now}.inputGeomTarget")
            carried += 1
        if carried:
            cls.logger.info(f"  Carried {carried} in-between shapes over")

        envelope = f"{new.morph}.envelope"
        cmds.setAttr(envelope, cmds.getAttr(f"{old.morph}.envelope"))
        for was, now in ((f"{old.morph}.envelope", envelope), (old.falloff, new.falloff)):
            source = cmds.connectionInfo(was, sourceFromDestination=True)
            if source:
                cmds.connectAttr(source, now)

        for was, now in zip(old.painted, new.painted):
            for vertex in cmds.getAttr(was, multiIndices=True) or []:
                cmds.setAttr(f"{now}[{vertex}]", cmds.getAttr(f"{was}[{vertex}]"))
