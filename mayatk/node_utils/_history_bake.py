# !/usr/bin/python
# coding=utf-8
"""Maya's two ways to delete a mesh's history, without what each loses: package-internal, for
``NodeUtils.delete_history``.
"""

from typing import Iterator, List, Tuple

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
except ImportError:
    pass
import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils._held_deformers import HeldShapes, HeldSkin
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils._skin_record import SkinRecord


class HistoryDelete:
    """Maya's *Delete History*, without what it loses.

    ``cmds.delete(constructionHistory=True)`` leaves the faces of a boolean the first material alone of a mesh
    in it that had several, and no history of its own.
    """

    @classmethod
    def delete(cls, node: str) -> None:
        """Delete the history of *node* and of what is under it, deformers and all: one undo step."""
        with CoreUtils.undo_chunk():
            worn = [(path, *each) for path, *each in cls._worn(node) if len(each[0]) > 1]
            cmds.delete(node, constructionHistory=True)
            for path, groups, faces in worn:
                held, now = next(cls._worn(path))[1:]
                now = np.array([*held, ""])[now]
                for number, group in enumerate(groups):
                    lost = np.flatnonzero((faces == number) & (now != group))
                    if len(lost):
                        spans = ptk.collapse_integer_sequence(lost.tolist(), compress=False, to_string=False)
                        members = [f"{path}.f[{span.replace('..', ':')}]" for span in spans]
                        cmds.sets(members, edit=True, forceElement=group)

    @staticmethod
    def _worn(node: str) -> Iterator[Tuple[str, List[str], np.ndarray]]:
        """Each mesh under *node*, by every path it has, the shading groups it is in, and the number of its own
        for each face, ``-1`` for none."""
        for path in cmds.ls(node, dag=True, type="mesh", noIntermediate=True, long=True, allPaths=True):
            fn = CoreUtils.get_mfn_mesh(path)
            groups, faces = fn.getConnectedShaders(fn.dagPath().instanceNumber())
            yield path, [om.MFnDependencyNode(group).name() for group in groups], np.array(faces, dtype=int)


class HistoryBake:
    """Maya's *Delete Non-Deformer History*, without what it loses.

    ``cmds.bakePartialHistory(prePostDeformers=True)`` alone changes skins (:class:`HeldSkin`)
    and blend shapes (:class:`HeldShapes`). And Maya cannot
    take it back where a mesh was given its materials, or any set of its components, before its deformer: a
    ``groupParts`` node marks each one's there, and the undo stops halfway, with two meshes in the scene and
    nothing more to undo. So the mesh is marked last of all for the bake, with what each has in it now.

    The sets themselves are left alone. To take their members out and put them back would be simpler, but Maya
    refuses it over some histories, and its redo can leave a mesh with no material at all.
    """

    #: What holds something of each vertex, and is read before the bake to have it back, by the type of the node.
    HELD = {"skinCluster": HeldSkin, "blendShape": HeldShapes}

    @staticmethod
    def parts_of(node: str) -> List[str]:
        """What to take the history of, each on its own, for that of *node* and all under it: Maya's own commands
        take the deformers of a mesh under the one they are given. *node* itself where nothing under it is deformed."""
        shapes = cmds.ls(node, dagObjects=True, shapes=True, noIntermediate=True, long=True)
        tops = cmds.ls(node, long=True)
        own = cmds.ls(tops, cmds.listRelatives(tops, shapes=True, fullPath=True) or tops, uuid=True)
        under = [shape for shape, uid in zip(shapes, cmds.ls(shapes, uuid=True) if shapes else ()) if uid not in own]
        history = cmds.listHistory(under, pruneDagObjects=True) if under else None
        return shapes if history and cmds.ls(history, type=NodeUtils.DEFORMER_BASE_TYPE) else [node]

    @classmethod
    def bake(cls, node: str) -> None:
        """Bake what is in the history of the deformed *node*, a transform or a shape, but its deformers: one
        undo step.

        Raises:
            RuntimeError: One of its meshes was made of several, and what deforms one of those is no deformer of
                its own: Maya's bake keeps the parts that nothing deforms, or none. Nothing is changed.
        """
        shapes = cmds.listRelatives(node, shapes=True, noIntermediate=True, fullPath=True) or [node]
        meshes = cmds.ls(shapes, type="mesh")
        meshes = [m for m in meshes if not cmds.referenceQuery(m, isNodeReferenced=True)]  # Maya refuses those
        for mesh in meshes:
            for maker in cmds.listHistory(mesh, pruneDagObjects=True):
                if cls._takes_several(maker) and NodeUtils.get_deformers(maker):
                    under = ", ".join(NodeUtils.get_deformers(maker))
                    raise RuntimeError(f"{maker} made it of several meshes, and {under} deforms one of them")
        with CoreUtils.undo_chunk():
            # The lowest first: the next one moves what it hands on.
            under = [(node, mesh) for mesh in meshes for node in reversed(SkinRecord.modeled_over(mesh, cls.HELD))]
            held = [cls.HELD[cmds.nodeType(node)](node, mesh) for node, mesh in under]
            for mesh in meshes:
                cls._mark_last(mesh)
            keying = cmds.autoKeyframe(query=True, state=True)
            cmds.autoKeyframe(state=False)  # the bake keys each weight set since the frame last changed
            try:
                cmds.bakePartialHistory(node, prePostDeformers=True)
            finally:  # of one Maya refuses too
                for each in held:
                    each.put_back()
                cmds.autoKeyframe(state=keying)

    @classmethod
    def _mark_last(cls, mesh: str) -> None:
        """Have one ``groupParts`` for each group of the shape *mesh*, after all else that makes it, mark the
        members the group has in the mesh as it shows."""
        shown = om.MSelectionList().add(f"{mesh}.inMesh").getPlug(0).asMObject()
        data, path = om.MFnGeometryData(shown), om.MSelectionList().add(mesh).getDagPath(0)
        for group in cls._linked(mesh, source=True, type="groupId"):
            readers = [plug.partition(".")[0] for plug in cls._linked(group, source=False)]
            parts, number = cmds.ls(readers, type="groupParts"), cmds.getAttr(group)
            component = data.objectGroupComponent(number) if data.hasObjectGroup(number) else om.MObject()
            if cmds.ls(readers, type=NodeUtils.DEFORMER_BASE_TYPE):
                continue  # it says what a deformer moves
            if component.hasFn(om.MFn.kMeshVtxFaceComponent):
                continue  # no command marks these
            if not component.isNull():
                names = om.MSelectionList().add((path, component)).getSelectionStrings()
                members = [name.rpartition(".")[2] for name in names]
                last = cmds.createNode("groupParts", skipSelect=True)
                cmds.connectAttr(group, f"{last}.groupId")  # first: an id nothing reads goes with its node
                cmds.setAttr(f"{last}.inputComponents", len(members), *members, type="componentList")
                cmds.connectAttr(cls._linked(f"{mesh}.inMesh", source=True)[0], f"{last}.inputGeometry")
                cmds.connectAttr(f"{last}.outputGeometry", f"{mesh}.inMesh", force=True)
            for node in parts:
                cmds.lockNode(node, lock=False)
                given = cls._linked(f"{node}.inputGeometry", source=True)[0]
                for reader in cls._linked(f"{node}.outputGeometry", source=False):
                    cmds.connectAttr(given, reader, force=True)
                cmds.delete(node)

    @staticmethod
    def _takes_several(maker: str) -> bool:
        """Whether the node *maker* makes one mesh of several (a combine, a boolean)."""
        asked = {"node": maker}
        return cmds.attributeQuery("inputPoly", exists=True, **asked) and cmds.attributeQuery(
            "inputPoly", multi=True, **asked
        )

    @staticmethod
    def _linked(plug: str, source: bool, **kind) -> List[str]:
        """The plugs that feed *plug* and what is under it, or those it feeds, each once."""
        found = cmds.listConnections(plug, source=source, destination=not source, plugs=True, **kind)
        return list(dict.fromkeys(found or []))
