# !/usr/bin/python
# coding=utf-8
"""The Blendshape Animator on a blendShape node: :class:`BlendshapeAnimator`."""

from typing import Optional

import pythontk as ptk

try:
    from maya import cmds
except ImportError:
    pass

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.anim_utils.blendshape_animator.blendshape_host import MayaBlendshapeHost
from mayatk.anim_utils.blendshape_animator.recovery import Recovery


class BlendshapeAnimator(ptk.BlendshapeAnimatorBase):
    """A morph between two meshes on a blendShape's weight, with in-between shapes
    to sculpt: :class:`pythontk.BlendshapeAnimatorBase` over
    :class:`~.blendshape_host.MayaBlendshapeHost`.

    Maya alone has a node that can break: :meth:`recover_setup` rebuilds it.
    """

    HOST = MayaBlendshapeHost()

    TWEEN_GROUP = HOST.TWEEN_GROUPS[0]

    @property
    def weight_index(self) -> Optional[int]:
        """The index of the weight the setup keys (``None`` unbound)."""
        return self._setup.weight_index if self._setup else None

    @classmethod
    @CoreUtils.undoable(name="Blendshape Animator: Recover Setup")
    def recover_setup(
        cls, base_mesh: Optional[str] = None, target_mesh: Optional[str] = None
    ) -> Optional["BlendshapeAnimator"]:
        """Rebuild a corrupted blendShape with its keys and its in-between shapes,
        and apply the setup's tweens to the new one.

        Parameters:
            base_mesh: The mesh it deforms; the first selected if none is given.
            target_mesh: The mesh it turns into; the second selected.

        Returns:
            The animator bound to it, or ``None`` (logged, the old one left as it was).
        """
        if base_mesh is None or target_mesh is None:
            selection = cmds.ls(selection=True) or []
            if len(selection) < 2:
                cls.logger.error("Give a base and a target mesh, or select the two")
                return None
            base_mesh = base_mesh or selection[0]
            target_mesh = target_mesh or selection[1]

        host, base = cls.HOST, cls.HOST.find(base_mesh)
        if base is None or host.find(target_mesh) is None:
            cls.logger.error(f"{base_mesh} or {target_mesh} cannot be found")
            return None
        before = host.setups(base)  # asked while the node its tweens are on is there
        tagged = host.tagged()
        owners = host.owners(tagged, before)
        tweens = [mesh for mesh, owner in zip(tagged, owners) if owner is not None]
        if not Recovery.fix_corrupted_animation(base_mesh, target_mesh):
            return None
        animator = cls.from_existing(base)
        if animator is not None:
            setup = animator._setup
            for mesh in tweens:
                host.set_tags(mesh, {host.MORPH_TAG: setup.morph, **host.setup_tags(setup)})
            animator.apply_tweens()
        return animator
