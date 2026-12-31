# !/usr/bin/python
# coding=utf-8
"""Maya's Auto Instancer: geometrically identical meshes made instances of one shape.

What a run finds, in what order it converts it, what it leaves and what it reports are
pythontk's ``AutoInstancerBase``; :class:`MayaAutoInstancerHost` is the scene it does that
to. An instance is a transform that holds the prototype's own shape.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    pass

import pythontk as ptk
from pythontk.core_utils.engines.instancing.auto_instancer import AutoInstancerBase

# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.auto_instancer.assembly_reconstructor import (
    AssemblyReconstructor,
    MayaAssemblyReconstructorHost,
)
from mayatk.core_utils.auto_instancer.geometry_matcher import GeometryMatcher
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.xform_utils._xform_utils import XformUtils


class MayaAutoInstancerHost(MayaAssemblyReconstructorHost):
    """pythontk's ``AutoInstancerHost`` over the open Maya scene."""

    # ------------------------------------------------------------------ the scene
    def scope(self) -> List[str]:
        return (
            cmds.ls(selection=True, type="transform", long=True)
            or cmds.ls(type="transform", long=True)
            or []
        )

    def editable(self, nodes: Iterable[Any]) -> List[str]:
        """A shape that is locked or referenced holds its transform too."""
        live = list(dict.fromkeys(self.live(nodes)))
        if not live:  # ``ls`` takes no names as every node
            return []
        shapes = cmds.listRelatives(live, shapes=True, fullPath=True) or []
        held = {
            path
            for only in ({"lockedNodes": True}, {"referencedNodes": True})
            for path in cmds.ls(live + shapes, long=True, **only) or []
        }
        held.update(path.rpartition("|")[0] for path in held.intersection(shapes))
        return [node for node in live if node not in held]

    def live(self, nodes: Iterable[Any]) -> List[str]:
        """Each by its first path: a node beneath an instanced group is one, however many
        of its paths are named."""
        return [GeometryMatcher.HOST.first_path(node) for node in super().live(nodes)]

    def tree(self, nodes: Iterable[Any]) -> List[str]:
        found = {}
        for node in self.live(nodes):
            beneath = cmds.listRelatives(
                node, allDescendents=True, type="transform", fullPath=True
            )
            beneath = map(GeometryMatcher.HOST.first_path, beneath or ())
            found.update(dict.fromkeys([node, *beneath]))
        return list(found)

    def ancestors(self, node: str) -> List[str]:
        steps = node.split("|")
        return ["|".join(steps[:end]) for end in range(2, len(steps))]

    def triangle_count(self, node: str) -> int:
        meshes = dict(noIntermediate=True, type="mesh", fullPath=True)
        own = cmds.listRelatives(node, shapes=True, **meshes) or []
        meshes = own[:1] or cmds.listRelatives(node, allDescendents=True, **meshes)
        return sum(int(cmds.polyEvaluate(m, triangle=True)) for m in meshes or ())

    # ------------------------------------------------------------------ edits
    def share(self, node: str, prototype: str, transform: Any) -> None:
        """Have *node* hold *prototype*'s shape too, then drop its own.

        This is ``cmds.instance``'s work, after which Maya (2025) cannot undo a
        ``polyUnite`` of the same undo step: the merged meshes stay, their sources are
        gone, and the next new scene crashes.
        """
        own, shape = NodeUtils.get_shape(node), NodeUtils.get_shape(prototype)
        identity, name = self.identity(own), own.rpartition("|")[2]
        added = f"{node}|{shape.rpartition('|')[2]}"
        stood = self._stood(node) if transform is not None else None
        try:
            if own == added:  # Maya would rename the shared one, wherever it is
                own = f"{node}|{cmds.rename(own, f'{name}_own').rpartition('|')[2]}"
            cmds.parent(shape, node, shape=True, relative=True, addObject=True)
            if stood:
                self._move_frame(node, transform, *stood)
            self._drop(node, own)
        except BaseException:
            if cmds.objExists(own):  # else it is done
                if own != added and cmds.objExists(added):
                    cmds.parent(added, shape=True, removeObject=True)
                if stood:
                    self._set_frame(*stood)
            raise
        finally:
            # Back to its name, on *node* or on what still holds it.
            if cmds.ls(identity) and own.rpartition("|")[2] != name:
                cmds.rename(cmds.ls(identity)[0], name)
        cmds.select(node)  # sharing leaves the shape selected

    @staticmethod
    def _stood(node: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Where *node* and what it holds stand in the world, and *node*'s pivots."""
        beneath = NodeUtils.get_children(node, type="transform", full_path=True)
        places = {n: XformUtils.get_object_matrix(n, world=True) for n in (node, *beneath)}
        pivots = {
            pivot: cmds.xform(node, query=True, objectSpace=True, **{pivot: True})
            for pivot in ("rotatePivot", "scalePivot")
        }
        return places, pivots

    @staticmethod
    def _set_frame(places: Dict[str, Any], pivots: Dict[str, Any]) -> None:
        """Put a node and what it holds where :meth:`_stood` has them."""
        node = next(iter(places))
        for pivot, at in pivots.items():
            cmds.xform(node, objectSpace=True, **{pivot: at})
        for held, matrix in places.items():
            XformUtils.set_object_matrix(held, matrix, world=True)

    def _move_frame(
        self, node: str, transform: Any, places: Dict[str, Any], pivots: Dict[str, Any]
    ) -> None:
        """Move *node*'s frame by *transform* within itself; its pivots and what it holds
        stay where they were."""
        back = transform.inverse()
        pivots = {
            pivot: list(om.MPoint(*at) * back)[:3] for pivot, at in pivots.items()
        }
        places = {**places, node: transform * places[node]}
        self._set_frame(places, pivots)
        for held, matrix in places.items():
            # A channel that is locked or limited is only printed.
            stands = XformUtils.get_object_matrix(held, world=True)
            if not stands.isEquivalent(matrix, 1e-4):
                raise RuntimeError("locked or limited channels")

    @staticmethod
    def _drop(node: str, own: str) -> None:
        """Take the shape *own* from *node*: this instance of it or, with no other, the
        shape and the intermediate ones it was made from."""
        if om.MFnDagNode(GeometryMatcher.HOST.dag(own)).parentCount() > 1:
            cmds.parent(own, shape=True, removeObject=True)
            return
        made = cmds.ls(cmds.listHistory(own), intermediateObjects=True, long=True)
        cmds.delete(own, *(s for s in made or () if s.rpartition("|")[0] == node))
        if cmds.objExists(own):  # a refusal is only printed
            raise RuntimeError("Maya would not delete its shape")

    def unmergeable(self, nodes: List[str]) -> Dict[str, str]:
        """Beside its :meth:`ties`, one that holds a mesh that is not merged with it:
        ``polyUnite`` takes all a node holds."""
        found = dict.fromkeys(
            set(nodes).difference(self.editable(nodes)), "locked or referenced"
        )
        found.update(self.ties([n for n in nodes if n not in found], parting=True))
        merged = set(nodes).difference(found)
        for held in set(self.tree(merged)).difference(merged):
            if GeometryMatcher.HOST.mesh(held):
                over = merged.intersection(self.ancestors(held))
                found.update(dict.fromkeys(over, "holding a mesh that stays"))
        return found

    def combine(
        self, nodes: List[str], by_material: bool, by_distance: bool, threshold: float
    ) -> List[str]:
        from mayatk.edit_utils._edit_utils import EditUtils

        combined = EditUtils.combine_objects(
            nodes,
            group_by_material=by_material,
            cluster_by_distance=by_distance,
            threshold=threshold,
        )
        return self.live(ptk.make_iterable(combined)) if combined else []

    def one_undo(self, name: str, edit: Callable[[], Any]) -> Any:
        with CoreUtils.undo_chunk(name):
            return edit()

    # ------------------------------------------------------------------ the view
    def reveal(self, nodes: List[str]) -> None:
        """Add *nodes* to every isolated view, which shows only its own set."""
        from mayatk.display_utils._display_utils import DisplayUtils

        DisplayUtils.add_to_isolation_set(nodes)

    def select(self, nodes: List[str]) -> List[str]:
        nodes = self.live(nodes)
        if nodes:
            cmds.select(nodes, replace=True)
        return nodes


class AutoInstancer(AutoInstancerBase):
    """Convert matching meshes into Maya instances: pythontk's ``AutoInstancerBase``
    bound to :class:`MayaAutoInstancerHost`.

    Example:
        made, summary = AutoInstancer.run_once(return_summary=True, select=True)
        AutoInstancer(separate_combined=True).run(["|combined_mesh"])
    """

    HOST = MayaAutoInstancerHost()
    MATCHER = GeometryMatcher
    RECONSTRUCTOR = AssemblyReconstructor
