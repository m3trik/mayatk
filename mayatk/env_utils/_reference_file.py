# !/usr/bin/python
# coding=utf-8
"""A scene file held as data, nothing of it in the scene, and any part of it as a small file
to import (internal)."""

import contextlib
import functools
import os
import re
from typing import Callable, FrozenSet, Iterable, Iterator, List, Optional

try:
    import maya.cmds as cmds
except Exception:
    cmds = None
import pythontk as ptk

from mayatk.env_utils._scene_text import SceneText


class ReferenceNode(str):
    """An object of a reference file: its full path there, namespaces kept.

    Attributes:
        type: Its node type.
        shapes: The node types of its shapes, each once, in their order.
    """

    def __new__(cls, path: str, node_type: str, shapes: Iterable[str] = ()):
        node = super().__new__(cls, path)
        node.type = node_type
        node.shapes = tuple(dict.fromkeys(shapes))
        return node

    @property
    def icon_type(self) -> str:
        """The node type its icon is of (``NodeIcons``)."""
        return next(iter(self.shapes), self.type)


class ReferenceFile:
    """A scene file read as text (:class:`SceneText`).

    Attributes:
        path: The file, and its ``name``.
        converted: Whether it was written as a ``.ma`` first. What it packs (a ``.blend``'s
            pictures) is then in a temp folder that is swept.
        nodes: Its objects, an instanced one by each of its paths. What hangs in a shape, a
            camera's image plane, is of that object and none itself.
        namespaces: Those its nodes are in, each after the one it is in.
    """

    #: The statement of a text value: what is before the text, the attribute, the text, the end.
    _TEXT = re.compile(
        r'(\s*setAttr [^"]*"\.([^"]+)"\s+-type\s+"string"\s+")((?:[^"\\]|\\.)+)("\s*;\s*)'
    )

    def __init__(
        self, path: str, progress: Optional[Callable[..., Optional[bool]]] = None
    ):
        """
        Parameters:
            path: The file.
            progress: As :class:`SceneText` takes it.

        Raises:
            RuntimeError, ValueError, OSError: It could not be read.
            pythontk.OperationCancelled: It was canceled.
        """
        self.path = os.path.abspath(path)
        self.name = os.path.basename(self.path)
        self._folder = os.path.dirname(self.path).replace("\\", "/")
        self._text = SceneText(self.path, progress)
        self.converted = self._text.path != self._text.source
        self._cut = ptk.MaCut(self._text.path)
        self.nodes = self._objects()
        self.namespaces = self._namespaces()

    def stands(self) -> bool:
        """Whether the files it references are as they were read."""
        return self._text.stands()

    @staticmethod
    @functools.lru_cache(maxsize=None)
    def kinds(node_type: str) -> FrozenSet[str]:
        """*node_type* and every type it is one of: Maya's answer, or for a plug-in
        that is not loaded, pythontk's table's (at the least the type itself)."""
        try:
            kinds = cmds.nodeType(node_type, isTypeName=True, inherited=True)
        except RuntimeError:
            kinds = None
        return frozenset(kinds or ptk.MaNodeTypes.get().kinds(node_type))

    def _namespaces(self) -> List[str]:
        found = set()
        for node in self._cut.scene.nodes.values():
            space = node.name.rpartition(":")[0]
            while space and space not in found:
                found.add(space)
                space = space.rpartition(":")[0]
        return sorted(found)

    def _objects(self) -> List[ReferenceNode]:
        scene = self._cut.scene
        nodes = scene.nodes

        def is_object(node) -> bool:
            kinds = self.kinds(node.type)
            if "dagNode" in kinds:
                return "transform" in kinds
            return bool(node.children)  # of a plug-in that nothing knows

        return [
            ReferenceNode(
                "|" + "|".join(nodes[step].name for step in way),
                node.type,
                [nodes[k].type for k in node.children if not is_object(nodes[k])],
            )
            for uid, node in nodes.items()
            if is_object(node)
            for way in scene.chains(uid)
            if all(is_object(nodes[step]) for step in way)
        ]

    @contextlib.contextmanager
    def part(
        self, paths: Optional[Iterable[str]] = None, below: bool = True
    ) -> Iterator[str]:
        """The ``.ma`` of some objects alone and what they are worked out from
        (:class:`pythontk.MaCut`), there for the block.

        Parameters:
            paths: Each object's, as :attr:`nodes` has it. Default: all but Maya's own
                cameras.
            below: With all that hangs under them.
        """
        scene = self._cut.scene
        if paths is None:
            roots = [scene.nodes[uid] for uid in scene.roots]
            paths, below = (
                [
                    f"|{node.name}"
                    for node in roots
                    if not (node.default or node.shared)
                ],
                True,
            )
        with ptk.TempArtifacts.scoped("mtk_reference_part") as store:
            yield self._cut.write(paths, store.path(".ma"), below, self._said)

    def _said(self, node: "ptk.MaNode") -> List[str]:
        """The statements of *node*, each path in them that Maya finds beside the file it
        reads written in full: a part of the file stands elsewhere."""
        text = list(node.text)
        for i, said in enumerate(text):
            match = self._TEXT.fullmatch(said)
            path = match and self._beside(match[3])
            if path and self._names_a_file(node, match[2]):
                text[i] = f"{match[1]}{path}{match[4]}"
        return text

    def _beside(self, path: str) -> str:
        """What Maya takes *path* for as it reads the file: what is there by it from the
        file's folder, else by its name alone. Empty where that is nothing, or *path* is
        there itself."""
        path = path.replace("\\\\", "/")
        whole = path.startswith("/") or ":" in path
        project, _mark, inside = path.partition("//")  # as an old Maya wrote it
        ways = [(project and inside) if whole else path, os.path.basename(path)]
        found = (f"{self._folder}/{way}" for way in ways if way and "$" not in path)
        beside = next(filter(os.path.exists, found), "")
        return "" if whole and beside and os.path.exists(path) else beside

    @staticmethod
    def _names_a_file(node: "ptk.MaNode", attribute: str) -> bool:
        """Whether the text of *attribute* is a path to Maya."""
        name = attribute.rpartition(".")[2].partition("[")[0]
        for said in node.text:
            if said.lstrip().startswith("addAttr") and f'"{name}"' in said:
                return "-uaf" in said or "-usedAsFilename" in said
        try:
            return cmds.attributeQuery(name, type=node.type, usedAsFilename=True)
        except RuntimeError:  # of a plug-in that is not loaded
            return True
