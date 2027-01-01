# !/usr/bin/python
# coding=utf-8
"""What one pass of mayaUsd leaves out of a USD write: what hangs on a joint, where it stops, and an
object whose name the file spells as another's."""

import contextlib
import logging
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

try:
    import maya.cmds as cmds
except ImportError:  # the surface imports without Maya (the registry, the docs tooling)
    pass

import pythontk as ptk

logger = logging.getLogger(__name__)


class UsdJointTrees:
    """The joint trees of one USD write with something hanging on them, and how each is written.

    mayaUsd writes a joint tree as one ``Skeleton`` prim and goes no further (0.30: skinned or not,
    ``exportSkels`` on or off): the parts of a lamp arm, a light on a hinge and a locator at a
    socket were all missing from a file it called written. What a tree is for decides what it gets:

    * **One that skins nothing** (a rigid prop's) is a hierarchy, as the scene's FBX and GLB have
      it: each joint a transform with its parts under it (:attr:`rigid`, :meth:`as_transforms`).
    * **One that skins a mesh** keeps its ``Skeleton``, and what hangs on it is set beside that,
      standing and moving where it did (:attr:`riders`, :meth:`add_riders`), the shape Blender's
      writer gives a bone's child.

    A tree with nothing on it is mayaUsd's as it was.

    An object whose name a USD spells as that of one beside it (``ns:fan`` and ``ns_fan``) is written
    beside that one the same way, under a number (:attr:`twins`): mayaUsd makes one prim of the two.

    Adopted: mayaUsd's own extension point, a prim writer registered for the one write, so what hangs
    on a joint gets the exporter's materials, sampling and visibility. Weighed against it:
    ``exportRoots`` at each part, which binds no material (measured on 0.30) and cannot write two
    parts of one name in a pass.

    Parameters:
        nodes: The DAG nodes the write carries, each with what is under it; None: the scene.
        opts: The write's ``mayaUSDExport`` options.
    """

    #: Children of a joint that are its rig's, no part.
    APPARATUS = ("constraint", "ikEffector")

    def __init__(self, nodes: Optional[Iterable[str]], opts: Dict[str, Any]):
        self._opts = opts
        self._nodes: Optional[Set[str]] = None if nodes is None else set(nodes)
        joints = set(cmds.ls(type="joint", long=True) or [])
        scope: Optional[Set[str]] = None
        if nodes is not None:
            scope = {"|".join(names[:i]) for names in (n.split("|") for n in self._nodes) for i in range(2, len(names) + 1)}

        def root(node: str) -> Optional[str]:
            """The joint mayaUsd stops at on its way down to *node*."""
            names = node.split("|")
            return next((p for p in ("|".join(names[:i]) for i in range(2, len(names) + 1)) if p in joints), None)

        children = cmds.listRelatives(list(joints), children=True, fullPath=True) or [] if joints else []
        children = set(cmds.ls(children, long=True, noIntermediate=True) or []) if children else set()
        children -= joints
        if children:
            children -= set(cmds.ls(list(children), long=True, type=self.APPARATUS) or [])
        #: ``{part: its tree's root joint}``: what hangs on a joint, the outermost of each branch.
        self.parts: Dict[str, str] = {}
        for part in sorted(children, key=lambda p: (p.count("|"), p)):
            if scope is not None and part not in scope:
                continue
            names = part.split("|")
            if not any("|".join(names[:i]) in self.parts for i in range(2, len(names))):
                self.parts[part] = root(part)

        skinned: Set[Optional[str]] = set()
        if self.parts and "none" not in (opts.get("exportSkels", "none"), opts.get("exportSkin", "none")):
            for cluster in cmds.ls(type="skinCluster") or []:
                shapes = cmds.ls(cmds.skinCluster(cluster, query=True, geometry=True) or [], long=True) or []
                if scope is None or scope.intersection(s.rpartition("|")[0] for s in shapes):
                    influences = cmds.skinCluster(cluster, query=True, influence=True) or []
                    skinned.update(root(j) for j in cmds.ls(influences, long=True, type="joint") or [])
        #: The root joints of the trees written as transforms.
        self.rigid: Set[str] = set(self.parts.values()) - skinned
        #: The objects the write would put at the prim of another beside them.
        self.twins: List[str] = []
        merged: List[str] = []
        for node in self._alike(scope):
            under = root(node) or next((t for t in self.twins if node.startswith(t + "|")), None)
            (merged if under else self.twins).append(node)
        if merged:
            logger.warning(
                "USD: one prim each with an object beside it whose name a USD spells alike, so name them apart: "
                + ptk.StrUtils.listed(merged)
            )
        #: ``{part: the DAG path its prim is written at}``, for the :attr:`twins` and for what a skin's
        #: skeleton carries.
        self.riders: Dict[str, str] = {}
        taken: Dict[str, Set[str]] = {}
        homes = {twin: twin.rpartition("|")[0] for twin in self.twins}
        homes.update((part, r.rpartition("|")[0]) for part, r in self.parts.items() if r not in self.rigid)
        for part, home in homes.items():
            if home not in taken:
                beside = (
                    cmds.listRelatives(home, children=True, fullPath=True) if home else cmds.ls(assemblies=True, long=True)
                ) or []
                taken[home] = {self._spelled(n) for n in beside}
            name, n = self._spelled(part), 0
            while name in taken[home]:
                n += 1
                name = f"{self._spelled(part)}_{n}"
            taken[home].add(name)
            self.riders[part] = f"{self.path(home)}|{name}"

    @staticmethod
    def under(chosen: Iterable[str]) -> List[str]:
        """The DAG paths at and under those of *chosen*: ``ls`` gives what an instance holds by its
        first path alone, wherever that is."""
        tops = {node.partition(".")[0] for node in chosen}
        found = cmds.ls(list(tops), dag=True, long=True, allPaths=True) or [] if tops else []
        ends = ((n, [i for i, c in enumerate(n) if c == "|" and i] + [len(n)]) for n in found)
        return [n for n, at in ends if any(n[:i] in tops for i in at)]

    def _alike(self, scope: Optional[Set[str]]) -> List[str]:
        """The transforms of *scope* (None: the scene) whose prim's name is that of one beside them, the
        outermost first: all but the one named so, or the first."""
        apparatus = set(cmds.ls(type=self.APPARATUS, long=True, allPaths=True) or [])
        nodes = [n for n in cmds.ls(type="transform", long=True, allPaths=True) or [] if n not in apparatus]
        if not any(":" in node.rpartition("|")[2] for node in nodes):
            return []  # nothing else in a node's name is respelled
        beside: Dict[Any, List[str]] = {}
        for node in nodes:
            if scope is None or node in scope:
                beside.setdefault((node.rpartition("|")[0], self._spelled(node)), []).append(node)
        found: List[str] = []
        for (_home, name), held in beside.items():
            if len(held) > 1:
                first = next((n for n in held if n.rpartition("|")[2] == name), held[0])
                found += [n for n in held if n != first]
        return sorted(found, key=lambda n: n.count("|"))

    def _spelled(self, node: str) -> str:
        """*node*'s name as the write spells its prim."""
        name = node.rpartition("|")[2]
        return ptk.UsdLayers.spelled(name.rpartition(":")[2] if self._opts.get("stripNamespaces") else name)

    def path(self, node: str) -> str:
        """The DAG path *node*'s prim is written at: its own, but for the :attr:`riders`."""
        for part, at in reversed(list(self.riders.items())):  # what hangs on a joint of a twin, before the twin
            if node == part or node.startswith(part + "|"):
                return at + node[len(part) :]
        return node

    @contextlib.contextmanager
    def as_transforms(self, roots: Optional[Iterable[str]] = None):
        """Have mayaUsd write the trees under *roots* (default :attr:`rigid`) as transforms, with what
        hangs on them, for the writes inside."""
        roots = frozenset(self.rigid if roots is None else roots)
        writers = None
        if roots:
            try:
                import mayaUsd.lib

                writers = mayaUsd.lib.PrimWriter
                writer = self._writer(writers, roots)
                writers.Register(writer, "joint")
            except (ImportError, AttributeError) as error:
                writers = None
                logger.warning(f"USD: this mayaUsd takes no writer for joints ({error}): what hangs on one is left out.")
        try:
            yield
        finally:
            if writers is not None:
                writers.Unregister(writer, "joint")

    @staticmethod
    def _writer(base: Any, roots: Iterable[str]) -> Any:
        """The prim writer (over *base*, mayaUsd's) of the joints at and under *roots*: an ``Xform`` at the joint's
        place under its parent, read off its world matrix, so what moves a joint by other than its channels (its
        orient, its parent's scale, a matrix) is in it."""
        import maya.api.OpenMaya as om
        from pxr import Gf, UsdGeom

        class JointWriter(base):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                xform = UsdGeom.Xform.Define(self.GetUsdStage(), self.GetUsdPath())
                self._SetUsdPrim(xform.GetPrim())
                self._ops = (xform.AddTranslateOp(), xform.AddRotateXYZOp(), xform.AddScaleOp())
                self._turn = None

            @classmethod
            def CanExport(cls, args, node=None):
                path = om.MDagPath.getAPathTo(node).fullPathName() if node is not None else ""
                mine = any(path == r or path.startswith(r + "|") for r in roots)
                return cls.ContextSupport.Supported if mine else cls.ContextSupport.Unsupported

            def Write(self, time):
                super().Write(time)  # its visibility
                dag = self.GetDagPath()
                place = om.MTransformationMatrix(dag.inclusiveMatrix() * dag.exclusiveMatrixInverse())
                turn = place.rotation()
                if self._turn is not None:  # the angles nearest the last frame's: no flip to play through
                    turn.setToClosestSolution(self._turn)
                self._turn = turn
                values = (
                    Gf.Vec3d(*place.translation(om.MSpace.kTransform)),
                    Gf.Vec3f(*(om.MAngle(a).asDegrees() for a in (turn.x, turn.y, turn.z))),
                    Gf.Vec3f(*place.scale(om.MSpace.kTransform)),
                )
                for op, value in zip(self._ops, values):
                    self._GetSparseValueWriter().SetAttribute(op.GetAttr(), value, time)

        return JointWriter

    def add_riders(self, layer_path: str, write: Callable[[str], Any], prim_path: Callable[[str], str]) -> None:
        """Write the :attr:`riders` into the layer at *layer_path*: a twin beside the object it is spelled as,
        what hangs on a skin's skeleton beside that.

        Parameters:
            layer_path: The layer the rest of the scene was just written to.
            write: Writes the selection to a layer's path, as the rest was.
            prim_path: The prim a DAG path is written at, what hangs on a joint where it is in the scene.
        """
        # A write for each twin, ahead of what hangs in one: two in one write can be spelled alike,
        # or the one as what holds the other. The rest is one write, that of a twin its own.
        hung: Dict[Optional[str], List[str]] = {}
        for part in self.riders:
            if part not in self.twins:
                hung.setdefault(next((t for t in self.twins if part.startswith(t + "|")), None), []).append(part)
        writes = [([twin], self.rigid) for twin in self.twins]
        writes += [(parts, set(self.parts.values())) for parts in hung.values()]
        lost: List[str] = []
        for parts, trees in writes:
            moves = {prim_path(part): prim_path(self.riders[part]) for part in parts}
            written = self._ride(layer_path, write, parts, moves, trees)
            lost += [own for own, at in moves.items() if at not in written]
        if lost:
            logger.warning(
                "USD: left out, beside an object spelled alike or on a skin's joint: " + ", ".join(lost)
            )

    def _ride(
        self, layer_path: str, write: Callable[[str], Any], riders: List[str], moves: Dict[str, str], trees: Set[str]
    ) -> Set[str]:
        """Write *riders* alone, the joint *trees* as transforms, and graft each into the layer at
        *layer_path* as *moves* says; the prims written."""
        chosen: List[str] = []
        for part in riders:
            if self._nodes is None or part in self._nodes:
                chosen.append(part)
            else:  # it stands above what the write carries: that alone
                under = sorted(n for n in self._nodes if n.startswith(part + "|"))
                chosen.extend(n for n in under if n.rpartition("|")[0] not in self._nodes)
        prior = cmds.ls(selection=True, long=True) or []
        with ptk.TempArtifacts.scoped("mtk_usd_riders") as store:
            side = store.path(extension=".usdc")
            try:
                cmds.select(chosen, replace=True)
                with self.as_transforms(trees):
                    write(side)
            finally:
                if prior:
                    cmds.select(prior, replace=True, noExpand=True)
                else:
                    cmds.select(clear=True)
            from pxr import Sdf

            layer = Sdf.Layer.FindOrOpen(side)
            for own, at in list(moves.items()):  # what mayaUsd plays a mesh's blend shapes on, beside it
                if layer.GetPrimAtPath(own + "_Skeleton"):
                    moves.setdefault(own + "_Skeleton", at + "_Skeleton")
            return set(ptk.UsdJoints.graft(side, layer_path, moves))

    def missing(self, held: Callable[[str], bool]) -> List[str]:
        """The meshes the write carries that the layer has no prim for, as *held* says of a DAG path's."""
        found = cmds.ls(*([list(self._nodes)] if self._nodes is not None else []), type="mesh", long=True, noIntermediate=True) or []
        return [s for s in found if not (held(self.path(s)) or held(self.path(s.rpartition("|")[0])))]
