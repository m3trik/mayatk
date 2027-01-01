# !/usr/bin/python
# coding=utf-8
"""What the scene's own objects need of a temporary import, kept when it goes."""

import contextlib
from typing import Callable, Dict, Iterable, List, Set, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except ImportError:
    cmds = om = None
import pythontk as ptk


class BorrowedNodes(ptk.LoggingMixin):
    """The nodes of a temporary import that the scene's own objects are made with.

    An object pulled out of an import (``NamespaceSandbox``) leaves its namespace;
    what it is made with stays there, and would go with it: a material and its
    textures, keys, history, a shape it is an instance of. A node is the import's by
    its own namespace, whatever it hangs under.
    """

    #: What orders a scene and makes no node: it goes with the import.
    _ORDER_TYPES = (
        "displayLayer",
        "renderLayer",
        "shapeEditorManager",
        "poseInterpolatorManager",
    )

    def __init__(self, namespace: str):
        """
        Parameters:
            namespace: The import's.
        """
        super().__init__()
        self._prefix = f"{namespace.strip(':')}:"

    def keep(self) -> List[str]:
        """Take them out of the namespace, as the scene's own, so that what is left
        in it can be deleted.

        Returns:
            Their new names.
        """
        nodes = self._nodes()
        if not nodes:
            return []
        selected = om.MGlobal.getActiveSelectionList()
        kept = self._take_out(self._instanced(nodes))
        kept += self._take_out(self._hung(self._nodes()))
        kept += self._take_out(self._used(self._nodes()))
        # One in a group of the import would go with it.
        for path in self._unique(cmds.ls(kept, type="place3dTexture") if kept else []):
            if path().count("|") > 1:
                cmds.parent(path(), world=True)
        # Under an object of the scene's own, a part left behind would take that one
        # with it: Maya deletes a group with its last child.
        objects = self._objects()
        lone = [
            path
            for path in objects
            if path.count("|") > 1 and not self._inside(path.rsplit("|", 1)[0])
        ]
        for path in self._unique(lone):
            with self._unlocked(path()):
                cmds.parent(path(), world=True, relative=True)
        for path in self._shared_shapes(self._objects() if lone else objects):
            cmds.parent(path, removeObject=True, shape=True)
        formed = self._formed_there()
        if formed:
            cmds.delete(formed, constructionHistory=True)
        om.MGlobal.setActiveSelectionList(selected)
        if kept:
            self.logger.info(f"Kept with the objects that use it: {', '.join(kept)}")
        return kept

    # ------------------------------------------------------------ what is the import's
    def _inside(self, node: str) -> bool:
        """Whether *node* (a name or a path) is the import's. A shape goes by its
        object: each of an instanced one's paths by its own."""
        *above, name = node.rsplit("|", 2)[-2:]
        inside = name.startswith(self._prefix)
        if above and above[0] and above[0].startswith(self._prefix) != inside:
            if cmds.objectType(node.split(".")[0], isAType="shape"):
                return not inside
        return inside

    def _nodes(self) -> List[str]:
        """All that is in the namespace, each object by its path."""
        found = cmds.namespaceInfo(
            f":{self._prefix[:-1]}",
            listOnlyDependencyNodes=True,
            recurse=True,
            dagPath=True,
        )
        return cmds.ls(found, long=True) if found else []

    def _objects(self) -> List[str]:
        """The path of each object in the namespace."""
        nodes = self._nodes()
        return cmds.ls(nodes, type="transform", long=True) if nodes else []

    @staticmethod
    def _leaf(path: str) -> str:
        """The name of the node at *path*, without its namespaces."""
        return path.rsplit("|", 1)[-1].rsplit(":", 1)[-1]

    @staticmethod
    def _unique(paths: Iterable[str]) -> List[Callable[[], str]]:
        """What answers each of *paths*' path now, whatever its parents become."""
        uuids = cmds.ls(list(paths), uuid=True) if paths else []
        return [lambda uuid=uuid: cmds.ls(uuid, long=True)[0] for uuid in uuids]

    # ------------------------------------------------------------------ what is borrowed
    def _instanced(self, nodes: List[str]) -> List[str]:
        """The shapes among *nodes* that an object of the scene's own is an instance
        of, each by its path there."""
        shapes = cmds.ls(nodes, shapes=True, long=True) or []
        found: Dict[str, str] = {}
        for path in cmds.ls(shapes, allPaths=True, long=True) if shapes else []:
            if not self._inside(path):
                found.setdefault(cmds.ls(path, uuid=True)[0], path)
        return list(found.values())

    def _hung(self, nodes: List[str]) -> List[str]:
        """What of *nodes* hangs in a shape of the scene's own: a camera's image
        plane."""
        return [
            path
            for path in nodes
            if "->" in path and not self._inside(path.split("->")[0])
        ]

    def _formed_there(self) -> List[str]:
        """The scene's own NURBS shapes that something left in the import makes. A mesh
        keeps its form when that goes; one of these would be empty."""
        shapes = cmds.ls(type=("nurbsCurve", "nurbsSurface"), long=True)
        links = shapes and cmds.listConnections(
            [f"{shape}.create" for shape in shapes if not self._inside(shape)],
            destination=False,
            connections=True,
        )
        links = links or []
        return [
            plug.rsplit(".", 1)[0]
            for plug, source in zip(links[::2], links[1::2])
            if self._inside(source)
        ]

    def _shared_shapes(self, objects: List[str]) -> List[str]:
        """Under *objects*, the import's, the paths of shapes that an object of the
        scene's own has too."""
        shapes = (
            cmds.listRelatives(objects, shapes=True, fullPath=True) if objects else []
        )
        own = self._own(shapes or [])
        return [path for path in shapes or [] if path in own]

    @staticmethod
    def _paths(node: str) -> List[str]:
        """Every path of *node*; none for one that is no DAG node. Maya's API answers
        for the tens of thousands of a large file, one ``cmds.ls`` each does not."""
        found = om.MSelectionList().add(node).getDependNode(0)
        if not found.hasFn(om.MFn.kDagNode):
            return []
        return [path.fullPathName() for path in om.MDagPath.getAllPathsTo(found)]

    def _own(self, nodes: Iterable[str]) -> Set[str]:
        """Those of *nodes* that are the scene's own by one of their paths."""
        return {n for n in nodes if not all(map(self._inside, self._paths(n)))}

    def _used(self, nodes: List[str]) -> List[str]:
        """Those of *nodes*, objects left out, that the scene's own are made with:
        materials and textures, keys and the layers they are in, history. What is
        worked out from an object of the import goes with it: a skin whose joints are
        left behind. A material is kept whole, and a blend shape has its targets'
        forms itself. The log names what lost an object it works from."""
        plain = [node for node in nodes if not node.startswith("|")]
        if not plain:
            return []

        def serves_own(node: str) -> bool:
            """Whether what *node* makes is more than an object of the import."""
            made = cmds.listHistory(node, future=True, allFuture=True) or []
            made = cmds.ls(made, dag=True, allPaths=True, long=True) or []
            return not made or not all(map(self._inside, made))

        readers: Dict[str, set] = {}
        links = cmds.listConnections(
            [node for node in nodes if self._inside(node)],
            source=False,
            connections=True,
            plugs=True,
        )
        links = [
            (plug.split(".")[0], reader.split(".")[0])
            for plug, reader in zip(*[iter(links or [])] * 2)
            # Maya deletes an IK handle with its solver.
            if not plug.endswith(".message") or reader.endswith(".ikSolver")
        ]
        groups = {
            group: {member.split(".")[0] for member in cmds.sets(group, query=True) or ()}
            for group in cmds.ls(plain, type="shadingEngine")
        }
        ends = {reader for _node, reader in links}.union(*groups.values())
        # The scene's own, and what serves something that is.
        own = self._own(ends)
        apart = set(cmds.ls(defaultNodes=True)) | set(cmds.ls(type="partition"))
        own |= {
            node
            for node in ends - own - apart
            if not self._inside(node) and not self._paths(node) and serves_own(node)
        }
        # One is what the keys in it are played by, never used for itself.
        layers = set(cmds.ls(plain, type="animLayer"))
        for node, reader in links:
            if reader in own and node not in layers:
                readers.setdefault(node, set()).add(reader)
        new = set(readers)
        new |= {group for group, members in groups.items() if members & own}

        def reads(readers: List[str]) -> List[Tuple[str, str]]:
            """``(node, one it reads)``, for each of *readers*."""
            links = cmds.listConnections(
                readers, source=True, destination=False, connections=True
            )
            links = [(*p.split(".", 1), n) for p, n in zip(*[iter(links or [])] * 2)]
            # A layer lists its members, their keys and the layers in it.
            return [(n, s) for n, at, s in links if n not in layers or "[" not in at]

        found: set = set()
        behind: set = set()
        shaders: set = set()
        while new:
            new -= set(cmds.ls(list(new), type=self._ORDER_TYPES) or [])
            objects = {node for node in new if self._paths(node)}
            objects -= set(cmds.ls(list(new), type="place3dTexture") or [])
            behind |= objects
            new -= objects
            found |= new
            if not new:
                break
            # A set reads its members, which are not what it is made of.
            sets = set(cmds.ls(list(new), type="objectSet") or [])
            links = [
                (node, source)
                for node, source in reads(list(new))
                if node not in sets
                or not (
                    cmds.nodeType(source) == "groupId"
                    or cmds.objectType(source, isAType="dagNode")
                )
            ]
            for node, source in links:
                if node in sets:
                    shaders.add(source)
                elif (  # what a skin and a blend shape do without
                    cmds.nodeType(source) != "dagPose"
                    and cmds.nodeType(node) != "blendShape"
                ):
                    readers.setdefault(source, set()).add(node)
            new = {source for _node, source in links if self._inside(source)}
            new -= found | behind
        needs: Dict[str, List[str]] = {}
        for node in sorted(behind):
            for reader in readers.get(node, ()):
                needs.setdefault(self._leaf(reader), []).append(self._leaf(node))
        if needs:
            said = "; ".join(
                f"{reader} needs {', '.join(names[:3])}"
                + (f" and {len(names) - 3} more" if names[3:] else "")
                for reader, names in sorted(needs.items())
            )
            self.logger.warning(f"Not all that is in use was pulled: {said}")
        worn = set(cmds.listHistory(list(shaders)) or []) if shaders else set()
        while behind:
            behind = set().union(*(readers.pop(n, ()) for n in behind)) & found - worn
            found -= behind
        return sorted(found)

    # ------------------------------------------------------------------- taking it out
    @classmethod
    def _take_out(cls, nodes: List[str]) -> List[str]:
        """Rename *nodes* out of their namespaces: their new names. Maya numbers one
        whose name is taken."""
        names = []
        for path in cls._unique(nodes):
            with cls._unlocked(path()):
                cmds.rename(path(), cls._leaf(path()))
            names.append(path().rsplit("|", 1)[-1])
        return names

    @staticmethod
    @contextlib.contextmanager
    def _unlocked(path: str):
        """Have the node at *path* unlocked for the block."""
        uuid = cmds.ls(path, uuid=True)[0]
        locked = cmds.lockNode(path, query=True, lock=True)[0]
        if locked:
            cmds.lockNode(path, lock=False)
        yield
        if locked:
            cmds.lockNode(cmds.ls(uuid, long=True)[0], lock=True)
