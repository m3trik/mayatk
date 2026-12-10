# !/usr/bin/python
# coding=utf-8
"""What hangs on a joint, in a USD write: mayaUsd stops at the joint and leaves it out."""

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
        #: ``{part: the DAG path its prim is written at}``, for what a skin's skeleton carries.
        self.riders: Dict[str, str] = {}
        taken: Dict[str, Set[str]] = {}
        for part, above in self.parts.items():
            if above in self.rigid:
                continue
            home = above.rpartition("|")[0]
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
            self.riders[part] = f"{home}|{name}"

    def _spelled(self, node: str) -> str:
        """*node*'s name as the write spells its prim."""
        name = node.rpartition("|")[2]
        return ptk.UsdLayers.spelled(name.rpartition(":")[2] if self._opts.get("stripNamespaces") else name)

    def path(self, node: str) -> str:
        """The DAG path *node*'s prim is written at: its own, but for what hangs on a skin's skeleton."""
        for part, at in self.riders.items():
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
        """Write what hangs on a skin's skeleton into the layer at *layer_path*, beside the skeleton.

        Parameters:
            layer_path: The layer the rest of the scene was just written to.
            write: Writes the selection to a layer's path, as the rest was.
            prim_path: The prim a DAG path is written at, what hangs on a joint where it is in the scene.
        """
        if not self.riders:
            return
        chosen: List[str] = []
        for part in self.riders:
            if self._nodes is None or part in self._nodes:
                chosen.append(part)
            else:  # it stands above what the write carries: that alone
                under = sorted(n for n in self._nodes if n.startswith(part + "|"))
                chosen.extend(n for n in under if n.rpartition("|")[0] not in self._nodes)
        moves = {prim_path(part): prim_path(at) for part, at in self.riders.items()}
        prior = cmds.ls(selection=True, long=True) or []
        with ptk.TempArtifacts.scoped("mtk_usd_riders") as store:
            side = store.path(extension=".usdc")
            try:
                cmds.select(chosen, replace=True)
                with self.as_transforms(set(self.parts.values())):
                    write(side)
            finally:
                if prior:
                    cmds.select(prior, replace=True, noExpand=True)
                else:
                    cmds.select(clear=True)
            written = set(ptk.UsdJoints.graft(side, layer_path, moves))
        lost = [old for old, new in moves.items() if new not in written]
        if lost:
            logger.warning("USD: what hangs on a skin's joint was left out: " + ", ".join(lost))

    def missing(self, held: Callable[[str], bool]) -> List[str]:
        """The meshes the write carries that the layer has no prim for, as *held* says of a DAG path's."""
        found = cmds.ls(*([list(self._nodes)] if self._nodes is not None else []), type="mesh", long=True, noIntermediate=True) or []
        return [s for s in found if not (held(self.path(s)) or held(self.path(s.rpartition("|")[0])))]
