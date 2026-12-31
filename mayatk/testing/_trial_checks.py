# !/usr/bin/python
# coding=utf-8
"""What a tool can be asked to keep in a scene of Maya."""

from functools import partial
from typing import Any, Callable, Dict, Iterable, List, Sequence, Set

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
    import maya.api.OpenMayaAnim as oma
except ImportError:
    pass
import pythontk as ptk

from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.components import Components
from mayatk.node_utils._skin_record import SkinRecord
from mayatk.rig_utils.skinning import SkinUtils
from mayatk.uv_utils._uv_utils import UvUtils


class MayaTrialChecks:
    """The ``CHECKS`` of ``MayaTrialHost``: Maya's half of ``pythontk.TrialChecks``. Each takes the objects given
    and its limits, its own when ``None``."""

    @staticmethod
    def shape(given: List[str], limits: Any = None) -> Callable[[], List[str]]:
        """The surface each object given had, where it stood in the world, and each instance of one."""
        nodes = cmds.ls(given, objectsOnly=True, long=True) if given else []
        shapes = cmds.ls(nodes, dagObjects=True, type="mesh", long=True) if nodes else []
        wearers = {path.rpartition("|")[0] for path in cmds.ls(shapes, allPaths=True, long=True)} if shapes else set()
        linked = sorted(w for w in wearers if not any(f"{w}|".startswith(f"{node}|") for node in nodes))
        shown = [*nodes, *linked] if not any(cmds.objectType(n, isAType="shape") for n in nodes) else nodes
        held = {uid: Components.get_world_triangles(node) for node in shown for uid in cmds.ls(node, uuid=True)}
        held = {uid: surface for uid, surface in held.items() if len(surface[1])}

        def read() -> Dict[str, Any]:
            there = {uid: cmds.ls(uid, long=True) for uid in held}
            return {uid: Components.get_world_triangles(node[0]) if node else None for uid, node in there.items()}

        def play() -> None:
            now = oma.MAnimControl.currentTime()
            for frame in (now + om.MTime(1, om.MTime.uiUnit()), now):
                oma.MAnimControl.setCurrentTime(frame)

        return ptk.TrialChecks.shape(held, read, play, limits)

    @staticmethod
    def _mesh_uuids() -> Set[str]:
        """Every mesh's. ``cmds.ls`` gives a UUID only of what it is given by name."""
        meshes = cmds.ls(type="mesh", long=True)
        return set(cmds.ls(meshes, uuid=True)) if meshes else set()

    @staticmethod
    def _uv_sets(nodes: Sequence[str]) -> Dict[str, Any]:
        """Each UV set of the meshes *nodes* hold, all of them read as one layout; none of a mesh
        with no faces."""
        names = {name for shape in Components._drawn_shapes(nodes) for name in cmds.polyUVSet(shape, q=True, allUVSets=True) or ()}
        checks = {name: UvUtils.get_uv_check(nodes, name) for name in sorted(names)}
        return {name: check for name, check in checks.items() if check}

    @classmethod
    def uvs(cls, given: List[str], limits: Any = None) -> Callable[[], List[str]]:
        """The UVs each object given had, in every set."""
        nodes = cmds.ls(given, objectsOnly=True) if given else []
        sets = {uid: cls._uv_sets([node]) for node in nodes for uid in cmds.ls(node, uuid=True)}
        held_by = cmds.ls(nodes, dagObjects=True, type="mesh", uuid=True) if nodes else ()
        others = cls._mesh_uuids() - set(held_by)

        def read(uid: Any) -> Dict[str, Any]:
            holders = [uid] if uid else [*sets, *cls._mesh_uuids() - others]
            return cls._uv_sets(cmds.ls(holders, long=True))

        return ptk.TrialChecks.uvs({uid: before for uid, before in sets.items() if before}, read, limits=limits)

    @classmethod
    def surface(cls, given: List[str], limits: Any = None) -> Callable[[], List[str]]:
        """The normals, hard edges and color sets each object given had. A shape, or a part of one, is read by
        its transform: named by itself it is every instance that wears it."""
        nodes = cmds.ls(given, objectsOnly=True, long=True) if given else []
        nodes = [n.rpartition("|")[0] if cmds.objectType(n, isAType="shape") else n for n in nodes]
        checks = {uid: Components.get_surface_check(node) for node in nodes for uid in cmds.ls(node, uuid=True)}
        held, whole = {uid: check for uid, check in checks.items() if check}, Components.get_surface_check(nodes)
        others = cls._mesh_uuids() - set(cmds.ls(nodes, dagObjects=True, type="mesh", uuid=True) if nodes else ())

        def left(uid: Any) -> List[str]:
            return cmds.ls([uid] if uid else [*checks, *sorted(cls._mesh_uuids() - others)], long=True)

        return ptk.TrialChecks.surface(held, whole, left, Components.compare_surface, limits) if held else list

    @staticmethod
    def motion(given: List[str], limits: Any = None) -> Callable[[], List[str]]:
        """How each object given moves, and all beneath it."""
        return ptk.TrialChecks.motion(AnimUtils, given, limits)

    @classmethod
    def deform(cls, given: List[str], limits: Any = None) -> Callable[[], List[str]]:
        """How the meshes of the objects given deform: a skin by its weights, as no scene poses one, and with
        each shape of their blend shapes off and wholly on.

        Shapes are not asked of a mesh that stands elsewhere as it is, which :meth:`shape` tells, nor under what
        is modeled over them and still live: Maya models it anew at each weight, with other vertices."""
        nodes = cmds.ls(given, objectsOnly=True) if given else []
        meshes = cmds.ls(nodes, dagObjects=True, type="mesh", long=True) if nodes else []
        shapes = cls._shape_weights(meshes)
        if not shapes and not any(map(SkinUtils.get_skin_cluster, meshes)):
            return list
        uids = cmds.ls(nodes, uuid=True)
        others = cls._mesh_uuids() - set(cmds.ls(meshes, uuid=True))

        def read(every: bool) -> List[str]:
            return cmds.ls([*uids, *(cls._mesh_uuids() - others if every else ())], long=True)

        def compare(objects: Sequence[str], original: Any, most: Any) -> Any:
            report = SkinUtils.compare_deform(objects, original, most)
            there = cmds.ls(objects, dagObjects=True, type="mesh", noIntermediate=True, long=True)
            if report.matched == "number":
                asked = report.apart[0] <= ptk.DeformLimits().stray
            else:
                asked = not any(SkinRecord.modeled_over(mesh, ("blendShape",)) for mesh in there)
            if shapes and asked:
                return cls._with_shapes(objects, shapes, partial(SkinUtils.compare_deform, objects, posed, most))
            return report._replace(moves=True) if shapes else report  # else it is told that no pose was read

        posed = cls._with_shapes(nodes, shapes, partial(SkinUtils.get_deform_check, nodes)) if shapes else None
        return ptk.TrialChecks.deform(SkinUtils.get_deform_check(nodes), read, compare, limits)

    @staticmethod
    def _shape_weights(objects: Sequence[str]) -> Dict[str, List[str]]:
        """The weights of the blend shapes that move the meshes *objects* hold, by the name of the shape."""
        meshes = cmds.ls(objects, dagObjects=True, type="mesh", noIntermediate=True, long=True) if objects else []
        found: Dict[str, List[str]] = {}
        for node in cmds.ls(cmds.listHistory(meshes), type="blendShape") if meshes else ():
            for name in cmds.listAttr(f"{node}.weight", multi=True) or ():
                found.setdefault(name, []).append(f"{node}.{name}")
        return found

    @classmethod
    def _with_shapes(cls, objects: Sequence[str], names: Iterable[str], act: Callable[[Any], Any]) -> Any:
        """What *act* gives for the poses that turn each of the shapes *names* of *objects* off and wholly on:
        nothing where one is gone. Each is as it was then, and nothing of it is there to undo."""
        plugs = cls._shape_weights(objects)
        had = {plug: cmds.getAttr(plug) for each in plugs.values() for plug in each}

        def pose(name: str, weight: float) -> None:
            for plug in plugs.get(name, ()):
                cmds.setAttr(plug, weight)

        poses = {f"{name} at {weight}": partial(pose, name, weight) for name in names for weight in (0, 1)}
        with CoreUtils.undo_disabled():
            try:
                return act(poses)
            finally:
                for plug, weight in had.items():
                    cmds.setAttr(plug, weight)
