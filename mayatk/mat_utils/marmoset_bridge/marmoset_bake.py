# !/usr/bin/python
# coding=utf-8
"""Maya's half of the Marmoset bake: :class:`MarmosetBake`, the tool the bake script names
(``# Tool: bake`` in ``templates/bake.py``, by its name in ``MarmosetBridge.TOOLS``).

What a bake sends and what becomes of its maps is ``MapBakeTool``'s (pythontk), shared with
blendertk; :class:`MayaMapBakeHost` answers for the Maya scene.
"""

from __future__ import annotations

from typing import Any, ClassVar, Dict, List, Optional, Sequence, Tuple

try:
    from maya import cmds
except ImportError:
    pass

from pythontk.core_utils.engines.textures.map_bake import MapBakeHost, MapBakeTool

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.components import Components
from mayatk.mat_utils.bake_sets import BakeSourceSet
from mayatk.node_utils.data_nodes import DataNodes


class _MayaMapBakeHostInternal(object):
    """What a target wore, and an earlier bake's material replaced."""

    @staticmethod
    def _shader_type_of(mat_name: str, default: str = "stingray") -> str:
        """The ``GameShader`` shader type to rebuild *mat_name* as.

        The bake's job is to hand the scene back the way it found it, so a
        target that wore a StingrayPBS gets a StingrayPBS and one that wore a
        standardSurface gets a standardSurface -- rather than every bake
        silently retyping the scene to the bridge's own default. A material
        Maya no longer has (deleted between export and roundtrip) or a type
        ``GameShader`` cannot build falls back to *default*, which is also
        what the game-bound hand-off wants when there is nothing to preserve.

        The node-type -> vocabulary pairing is inverted from
        :attr:`ShaderConverter.TARGETS` (its SSoT) rather than restated here,
        so a shader family added there is understood by this path too.
        """
        from mayatk.mat_utils.shader_converter import ShaderConverter

        by_node_type = {v: k for k, v in ShaderConverter.TARGETS.items()}
        try:
            if cmds.objExists(mat_name):
                return by_node_type.get(cmds.nodeType(mat_name), default)
        except RuntimeError:
            pass
        return default

    def _retire_previous_network(
        self, previous: str, shading_group: str, wanted_name: str, log: Any
    ) -> str:
        """Delete the earlier bake's *previous* shader once unworn; its name goes to the rebuild.

        Maya uniquifies the rebuild to ``<name>1`` while the old material still
        holds the name, so without this the scene accumulates one dead
        material per bake -- the meshes get the new one, the old one lingers
        wired to the previous maps. Called only after the rebuild is assigned,
        so the meshes are never briefly material-less.

        Only the shader and its shading engine go; the file nodes are left for
        Maya's own cleanup, so a texture shared with another material is never
        yanked out from under it. A shader that refuses to go (referenced,
        locked) is reported and left alone -- the rebuild then keeps its
        uniquified name, which is the pre-existing behavior: degraded, not a
        reason to abandon the remaining texture sets.

        Reclaiming the freed name is :meth:`MatUtils.claim_material_name` --
        the same primitive the Blender scene import uses for the same reason,
        and it carries the shading group's name along so the ``<mat>SG``
        pairing doesn't drift to ``<mat>1SG``.

        Returns the rebuilt shader's name, renamed when the retirement freed it.
        """
        from mayatk.mat_utils._mat_utils import MatUtils

        rebuilt = self._surface_shader(shading_group)
        if not cmds.objExists(previous):
            return rebuilt
        doomed = [previous]
        for sg in cmds.listConnections(previous, type="shadingEngine") or []:
            if sg not in doomed:
                doomed.append(sg)
        # Still worn: a partial re-bake leaves the earlier material on meshes
        # this bake did not touch (the targets have already moved to the
        # rebuild). Deleting it took their shading group with it -- measured,
        # such a mesh came back in NO shading engine at all. It stays until
        # nothing wears it; the rebuild keeps its uniquified name meanwhile.
        worn = [m for sg in doomed[1:] for m in cmds.sets(sg, query=True) or []]
        if worn:
            log.warning(
                f"The previous bake's '{previous}' is still worn by "
                f"{len(worn)} member(s) outside this bake, so it stays; the "
                f"rebuild is '{rebuilt}'."
            )
            return rebuilt
        try:
            cmds.delete(doomed)
        except RuntimeError as e:
            log.warning(
                f"Could not remove the previous '{previous}' ({e}); the "
                f"rebuild stays under its uniquified name '{rebuilt}'."
            )
            return rebuilt

        log.info(
            f"Replaced the previous bake's '{previous}' "
            f"(re-bakes overwrite rather than accumulate)."
        )
        # The reclaim renames the shading group along with the shader
        # (``M_BAKED1SG`` -> ``M_BAKEDSG``) and returns its new name; reading
        # the old one raised on every re-bake, after the delete, and aborted
        # the texture sets still to come.
        shading_group = MatUtils.claim_material_name(shading_group, wanted_name)
        return self._surface_shader(shading_group)

    @staticmethod
    def _source_members(mat_name: str, targets: Sequence[str]) -> List[str]:
        """Where *mat_name* sits on *targets*: whole meshes or face ranges.

        A target wearing several materials (one texture set each) must get
        every baked set back on the faces its source covered; assigning the
        whole mesh let the last set clobber the others (measured: faces 0-2
        of ``MA`` and 3-5 of ``MB`` all came back ``MB_BAKED``). Read from the
        source material's shading groups as Maya stores them -- compact face
        ranges, never flattened -- and filtered to each target's own transform
        and shapes, since a shading group is shared across meshes. A target
        the source no longer sits on (reassigned since the send) is taken
        whole, as before.
        """
        source_sgs = (
            cmds.listConnections(mat_name, type="shadingEngine") or []
            if cmds.objExists(mat_name)
            else []
        )
        members: List[str] = []
        for target in targets:
            owners = set(cmds.ls(target, long=True) or [])
            owners.update(cmds.listRelatives(target, shapes=True, fullPath=True) or [])
            held = [
                m
                for sg in dict.fromkeys(source_sgs)
                for m in cmds.ls(cmds.sets(sg, query=True) or [], long=True) or []
                if m.split(".", 1)[0] in owners
            ]
            members.extend(held or [target])
        return members

    @staticmethod
    def _surface_shader(shading_group: str) -> str:
        """The surface shader behind *shading_group*, or the group itself."""
        shaders = (
            cmds.listConnections(
                f"{shading_group}.surfaceShader", source=True, destination=False
            )
            or []
        )
        return str(shaders[0]) if shaders else str(shading_group)


class MayaMapBakeHost(_MayaMapBakeHostInternal):
    """What a map bake asks of a Maya scene (``MapBakeHost``); an object is a DAG path."""

    SOURCES = "object(s)"
    KEEP = "copy them into the project and re-point the file nodes"
    REMAP = "mayatk TextureTransfer"

    #: The folder of the project's sourceimages the maps go to. Never sourceimages
    #: itself: a bake's map for material ``M`` has the name of the source map it was
    #: baked from (the same material's, at the target's UV layout).
    TEXTURE_SUBDIR = "baked"

    source_path = staticmethod(BakeSourceSet.companion_path)

    def split(self, objects, params, log) -> Tuple[List[str], List[str]]:
        """The sources are the scene's :class:`BakeSourceSet`, selected or not, and the
        targets the rest of *objects*. A group above a source would carry it into the
        targets' file, so it is left out, said."""
        members = BakeSourceSet.members()
        if not members:
            return list(objects), []
        under = tuple(f"{member}|" for member in members)
        targets: List[str] = []
        for obj in objects:
            if obj in members or str(obj).startswith(under):
                continue
            if any(str(member).startswith(f"{obj}|") for member in members):
                log.warning(
                    f"'{obj}' contains Bake Source set members; excluding it "
                    f"from the bake-target export. Select the target "
                    f"geometry itself."
                )
                continue
            targets.append(obj)
        return targets, members

    def exporting(self, sources):
        """An export selects what it writes; hidden geometry is written as it is."""
        return CoreUtils.preserved_selection()

    def meshes(self, objects) -> List[Tuple[str, List[str]]]:
        return [
            (path, [self._name(part) for part in reversed(path.strip("|").split("|"))])
            for path in Components.get_mesh_transforms(objects)
        ]

    def worn(self, objects) -> Dict[str, List[str]]:
        from mayatk.mat_utils._mat_utils import MatUtils

        out: Dict[str, List[str]] = {}
        for mesh in Components.get_mesh_transforms(objects):
            for material in MatUtils.get_mats([mesh]) or []:
                out.setdefault(str(material), []).append(mesh)
        return out

    def standoffs(self, sources, targets) -> Tuple[Dict[str, float], Optional[float]]:
        distances = Components.get_standoff_distances(sources, targets)
        box = cmds.exactWorldBoundingBox(list(targets))
        reach: Dict[str, float] = {}
        for mesh, distance in distances.items():
            name = self._name(mesh)
            reach[name] = max(distance, reach.get(name, 0.0))
        return reach, sum((box[i + 3] - box[i]) ** 2 for i in range(3)) ** 0.5

    @staticmethod
    def _name(path: str) -> str:
        """The name a file gives the node at *path*, all the other app knows it by."""
        return path.rsplit("|", 1)[-1].rsplit(":", 1)[-1]

    def texture_dir(self) -> str:
        """``<scene project>/sourceimages/baked``, of the project the scene is in and not
        merely the active one. The maps are textures its materials read: written elsewhere,
        an export would gather them onto the names of the source maps they were baked from,
        and number them."""
        return DataNodes.scene_source_images_dir(self.TEXTURE_SUBDIR).replace("\\", "/")

    def wearers(self, names) -> List[str]:
        return [name for name in names if cmds.objExists(name)]

    def dress(self, material, name, maps, wearers, packing, log) -> Optional[str]:
        """A network of the type the meshes already wear (:meth:`_shader_type_of`), given to
        the faces *material* covers; the earlier bake's goes once nothing wears it."""
        from mayatk.mat_utils._mat_utils import MatUtils
        from mayatk.mat_utils.game_shader import GameShader

        # Read before anything moves: where the material sits, face by face.
        members = self._source_members(material, wearers)
        shader_type = self._shader_type_of(material)
        # As a material, not by name alone: a transform of that name is no earlier bake.
        previous = next(iter(cmds.ls(name, materials=True) or []), None)
        log.info(f"Building {shader_type} '{name}' from {len(maps)} baked map(s) ...")
        builder = GameShader()
        builder.logger.setLevel("WARNING")  # keep the panel log tight
        node = builder.create_network(
            maps, name=name, shader_type=shader_type, normal_type="OpenGL", ambient_occlusion=True, **packing
        )
        if isinstance(node, (list, tuple)):  # a batch answers with a list
            node = node[0] if node else None
        if node is None:
            log.error(f"Shader network failed for '{material}'.")
            return None
        made, shading_group = str(node), ""
        if cmds.nodeType(made) == "shadingEngine":  # what it returns where there is one
            shading_group = made
            cmds.sets(members, edit=True, forceElement=shading_group)
            made = self._surface_shader(shading_group)
        else:
            MatUtils.assign_mat(members, made)
        # Only now: removed first, a failed build would leave the meshes with nothing. The
        # name it frees is the shading group's to claim, so a re-bake keeps the name.
        if previous and shading_group and previous != made:
            made = self._retire_previous_network(previous, shading_group, name, log)
        log.info(f"Assigned '{made}' to {len(wearers)} mesh(es) (was '{material}').")
        return made


class MarmosetBake(MapBakeTool):
    """The Marmoset bake on Maya's side, a :class:`pythontk.ScriptTool`."""

    HOST: ClassVar[MapBakeHost] = MayaMapBakeHost()
    APP = "Toolbag"
