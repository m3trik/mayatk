# !/usr/bin/python
# coding=utf-8
"""Several materials into ONE: one atlas, one material, in place -- no duplicated meshes.

The combine itself -- what is gathered, planned, packed, written, transferred,
recorded, restored and re-combined, and in what order -- is host-free and
lives once in pythontk (:class:`pythontk.TextureCombineBase`), shared with
blendertk's twin. :class:`TextureCombine` runs it on Maya's scene through
:class:`~mayatk.uv_utils.texture_combine._combine_host.MayaCombineHost`, and
adds what the Texture Combine panel asks of the selection.

In Maya's terms:

- The meshes are transforms' long names; instances collapse to one shape, and
  every instance still receives the result.
- The texture UV set is the one the maps are ``uvLink``-ed to
  (:meth:`TextureTransfer.auto_source_uv_set`). The packed layout is written
  through the undoable per-shell ``polyEditUV`` write-back the UV pack uses.
- The record is :attr:`MayaCombineHost.SETS`, on the private ``data_internal``
  node (never exported); ``ptk.SceneRecords.TEXTURE_COMBINE`` holds what an
  earlier version recorded.
"""

from typing import List

try:
    import maya.cmds as cmds
except Exception:  # pragma: no cover - registry / docs tooling without Maya
    cmds = None

import pythontk as ptk

from mayatk.uv_utils.texture_combine._combine_host import MayaCombineHost
from mayatk.uv_utils.texture_combine._transfer_host import MayaTransferHost


class TextureCombine(ptk.TextureCombineBase):
    """Combine the selected meshes' materials into one atlas and one material
    (:class:`pythontk.TextureCombineBase`, on Maya's scene)."""

    HOST = MayaCombineHost()
    #: What the scene's store keeps for this tool (``ptk.SceneStoreBase.OWNERS``).
    RECORDS = (HOST.SETS, HOST.WRITTEN, HOST.DRAWN)

    def run_transfer(self, **options) -> "ptk.TransferResult":
        """The panel's Transfer mode: UVs OR textures from the selection's
        source onto its targets, one undo step.

        :meth:`pythontk.TransferRun.run` -- its keywords (the panel's rows as
        plain values) and its :class:`pythontk.TransferResult` -- over this
        host (``MayaTransferHost``; a blank Output Name is :meth:`default_name`'s).
        Twin of blendertk's.
        """
        return ptk.TransferRun(MayaTransferHost(combine=self)).run(**options)

    # ------------------------------------------------------------ selection
    # What the panel sets and reads beside the combine itself: rows of its
    # Sources table name meshes and face components, in Maya's spelling.

    @staticmethod
    def select(nodes) -> int:
        """Replace the selection with those of *nodes* that exist --
        transforms and/or face components (``<mesh>.f[a:b]``, the spelling
        :meth:`material_faces` and an island override row use). With none
        that exists, the selection stays as it is. Twin of blendertk's
        (objects there, faces in Edit Mode).

        Returns:
            How many of *nodes* were selected.
        """
        found = [n for n in ptk.make_iterable(nodes) if n and cmds.ls(n)]
        if found:
            cmds.select(found, replace=True)
        return len(found)

    @staticmethod
    def selected_faces() -> List[str]:
        """The selected faces (long ``<mesh>.f[a:b]`` strings), for an island
        override row: the faces picked, else the selection converted to faces
        (UVs, edges, vertices -- or a whole mesh); ``[]`` when that yields
        none. Twin of blendertk's (the faces selected in Edit Mode)."""
        selection = cmds.ls(selection=True, long=True) or []
        faces = cmds.filterExpand(selection, selectionMask=34) or []
        if not faces:
            faces = cmds.polyListComponentConversion(selection, toFace=True) or []
        faces = cmds.ls(faces, long=True) or []
        return faces if faces and "." in faces[0] else []
