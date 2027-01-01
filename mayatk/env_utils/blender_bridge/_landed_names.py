# !/usr/bin/python
# coding=utf-8
"""Which node an import made is the one a document names: Maya renames a node that lands
on a name the scene already holds, and an import namespace never travels.

What :class:`~mayatk.env_utils.blender_bridge._scene_import.BlenderSceneImport` and its parts match names by.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence


class _LandedNames:
    """Matches a document's names to the nodes an import made, a clash rename and a namespace aside."""

    @staticmethod
    def taken_before(nodes, node_type: Optional[str] = "transform") -> set:
        """The leaf names (namespace aside) of the scene's nodes of *node_type*
        (``None``: every node) that are not in *nodes*, what an import created:
        the names its clash renames can stand for."""
        import maya.cmds as cmds

        made = set(cmds.ls(nodes, long=True) or [])
        listed = cmds.ls(type=node_type, long=True) if node_type else cmds.ls(long=True)
        return {
            node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
            for node in listed or []
            if node not in made
        }

    @staticmethod
    def landed_as(leaf: str, want: str, taken: set) -> bool:
        """Whether the import's *leaf* is *want* as Maya renamed it on a clash
        (``CoreUtils.is_clash_variant``). Only where a node from before the import
        holds *want* (*taken*, :meth:`taken_before`): Maya renames only then, so
        a name the import lacks never claims another object's."""
        from mayatk.core_utils._core_utils import CoreUtils

        return want in taken and CoreUtils.is_clash_variant(leaf, want)

    @classmethod
    def _under(cls, node: str, above: Sequence[str], taken: set) -> bool:
        """Whether the long path *node* hangs under the steps *above*, the last of them
        its parent (one that starts with ``""`` is the whole way from the root), each
        step read as a name is (:meth:`resolver`)."""
        steps = node.split("|")[1:-1]
        whole, wanted = above[0] == "", [step for step in above if step]
        if len(steps) < len(wanted) or (whole and len(steps) != len(wanted)):
            return False

        def is_step(held: str, want: str) -> bool:
            short = held.rsplit(":", 1)[-1]
            return want in (held, short) or cls.landed_as(short, want, taken)

        return all(is_step(held, want) for held, want in zip(steps[len(steps) - len(wanted) :], wanted))

    @classmethod
    def finder(cls, nodes):
        """``find(ref) -> node``: the one of *nodes* (what an import made, of any type) that a
        reference kept in the file's records names, ``{"name", "uuid"}``: by the id it came
        with, else, where the scene held that id already (the file is here a second time), by
        what its name landed as (:meth:`resolver`)"""
        import maya.cmds as cmds

        made, by_name = set(cmds.ls(nodes, long=True) or []), cls.resolver(nodes, None)

        def find(ref: Optional[Mapping[str, Any]]) -> Optional[str]:
            uuid, name = (ref or {}).get("uuid"), (ref or {}).get("name")
            held = [node for node in cmds.ls(uuid, long=True) or [] if node in made] if uuid else []
            return held[0] if held else by_name(name) if name else None

        return find

    @classmethod
    def resolver(cls, nodes, node_type: Optional[str] = "transform"):
        """``resolve(name) -> node``: the one node of *node_type* (``None``: any) in *nodes* (what an import
        made) that a manifest's *name* landed as -- an import namespace aside, or Maya's
        clash rename of it where a node from before the import holds the name
        (:meth:`landed_as`) -- or ``None`` where none or several did, so a node from
        before the import is never claimed.

        A name is a node's own, or the end of its path where the file keeps one name
        for two nodes (``second|twin``): each step above is read the same way."""
        import maya.cmds as cmds

        by_leaf: Dict[str, List[str]] = {}
        for node in cmds.ls(nodes, long=True, **({"type": node_type} if node_type else {})) or []:
            leaf = node.rsplit("|", 1)[-1]
            by_leaf.setdefault(leaf, []).append(node)
            short = leaf.rsplit(":", 1)[-1]  # an import namespace never travels
            if short != leaf:
                by_leaf.setdefault(short, []).append(node)
        taken = cls.taken_before(nodes, node_type)

        def resolve(want: str) -> Optional[str]:
            *above, want = want.split("|")
            hits = list(by_leaf.get(want) or [])
            if not hits:
                hits = [
                    node
                    for leaf, nodes_ in by_leaf.items()
                    if cls.landed_as(leaf, want, taken)
                    for node in nodes_
                ]
            if above:
                hits = [node for node in hits if cls._under(node, above, taken)]
            hits = [n for n in dict.fromkeys(hits) if cmds.objExists(n)]
            return hits[0] if len(hits) == 1 else None

        return resolve
