# !/usr/bin/python
# coding=utf-8
"""The sender's materials, each built in place of the plain one its faces arrived with: a
document's ``materials`` section.

One part of what :class:`~mayatk.env_utils.blender_bridge._scene_import.BlenderSceneImport` lands.
"""

from __future__ import annotations

import os
import re
import shutil
from functools import partial
from typing import Any, Dict, List, Mapping, Optional

import pythontk as ptk

from mayatk.env_utils.blender_bridge._landed_names import _LandedNames
from mayatk.env_utils.scene_import import SceneImport

# Node types that belong to a shading network the manifest REPLACED, and so go with
# it once nothing is left wired to them (see ``_purge_orphans``). A superset: inside a
# network that is being torn down, the texture nodes go too.
_REPLACED_NETWORK_NODE_TYPES = (
    "file",
    "place2dTexture",
    "bump2d",
    "multiplyDivide",
    "reverse",
    "uvChooser",
    "setRange",
)


class _MaterialLanding:
    """Rebuilds each stated material, gives it its name and removes the one it replaces."""

    def __init__(self, logger: Any) -> None:
        self.logger = logger

    @staticmethod
    def stood_for(path: str) -> Dict[str, List[str]]:
        """``{shader type: its materials}`` of the ``.ma`` at *path*: each it states as another
        shader, which :meth:`rebuild` would make as itself (a StingrayPBS, whose graph only its
        plug-in fills). Read off the file's lines, with no Maya."""
        from mayatk.mat_utils.mat_manifest import MatManifest

        codec, node = ptk.MaText.codec(path), ""
        named = re.compile(r'createNode \w+ -n "([^"]*)"')
        mark = re.compile(rf'\s*setAttr .*"\.{ptk.MaShaders.SOURCE}" -type "string" "(\w+)"')
        found: Dict[str, List[str]] = {}
        with open(path, encoding=codec, errors="replace") as fh:
            for line in fh:
                if line.startswith("createNode"):
                    node = (named.match(line) or ("", ""))[1]
                    continue
                stands = ptk.MaShaders.SOURCE in line and mark.match(line)
                if stands and stands[1] in MatManifest.SHADERS and stands[1] != ptk.MaShading.SHADER:
                    found.setdefault(stands[1], []).append(node)
        return found

    def rebuild(
        self,
        manifest: Any,
        new_nodes: List[str],
        shader_type: str = "auto",
        media_home: Optional[str] = None,
    ) -> None:
        """Rebuild the materials of a ``.ma`` on another shader, where one is asked for, or
        where one stands for a shader a file cannot hold.

        Each arrived whole, as the shader the file holds, and stays that one. The entry is the
        material as its source read it (``ptk.MaterialReading.entry``): its maps, and the
        values its shader holds beside them (``props``), which are set on the
        rebuilt shader wherever no map placed here drives the channel
        (``MatManifest.set_values``). A material of values alone is rebuilt
        from them.
        The sender's images are named where they live and only read. Each map
        is built from its image as it is wherever the shader takes it so
        (``MatManifest.builds``, :meth:`MatManifest.wire`): as the entry states
        it, or as its file's name tells it (``MaterialReading.placement``,
        ``named_maps``; the entry's unstated ``files`` are read by name, as a
        folder of textures is). So a hop there and back names the same images.
        Where a chosen shader cannot (a packed or an inverted image on a
        StingrayPBS, a DirectX normal map known by its name alone), the
        game-shader engine (:class:`GameShader`) prepares the material's set
        from copies, and what it writes goes to *media_home*
        (:meth:`_engine_network`). An image that is not on disk is named all
        the same, where the source's material names it (said in one warning),
        so a person relinks the one path. What cannot be placed is logged by
        material: what the source's reader could not read, a file left
        unwired, a map this shader has no input for. An entry that places
        nothing and states no value keeps the material that arrived (logged), and so
        does one the scene drives (``MatManifest.driven``: a rig, or keys); one whose
        images could not be placed is built from its values, and warned of by
        name. Per-entry failures degrade, never abort the import.

        *shader_type* selects which shader the rebuild targets: ``auto``, the
        one a material stands for (``ptk.MaShaders.SOURCE``: a StingrayPBS, which
        only its plug-in makes), every other staying as it arrived,
        or one for every material (``standard_surface`` / ``open_pbr`` /
        ``stingray`` -- ``GameShader``'s vocabulary); see :meth:`_rebuild_material` for the fallback when this
        Maya cannot build the requested one.
        """
        import maya.cmds as cmds

        from mayatk.mat_utils.mat_manifest import MatManifest
        from mayatk.mat_utils.shader_converter import ShaderConverter

        manifest = ptk.HandoffManifest.of(manifest)
        # Imported shading engines by the MATERIAL's short name -- the Maya
        # analog of blendertk's slot scan. Restricting to NEW nodes keeps a
        # pre-existing same-named scene material out of the swap.
        sgs_by_material: Dict[str, List[str]] = {}
        for sg in cmds.ls(new_nodes, exactType="shadingEngine") or []:
            sources = cmds.listConnections(
                f"{sg}.surfaceShader", source=True, destination=False
            )
            if sources:
                short = sources[0].split("|")[-1].split(":")[-1]
                sgs_by_material.setdefault(short, []).append(sg)

        entries = [
            e for e in manifest.get(ptk.HandoffManifest.MATERIALS) or [] if isinstance(e, dict)
        ]

        # A name Maya renamed on a clash (below) is never one that is ANOTHER material's
        # own -- "M_test" renamed must not steal "M_test2"'s groups -- whether that one
        # has an entry or not.
        wants = {entry.get("name") for entry in entries}
        wants.update(manifest.get(ptk.HandoffManifest.SCENE_MATERIALS, []))

        # A material's name clashes with any node's, not only a material's.
        taken = _LandedNames.taken_before(new_nodes, node_type=None)

        def target_sgs(want: str) -> Dict[str, List[str]]:
            """Shading groups for *want*: its own name first; else Maya's clash
            rename of it (sibling-safe)."""
            if want in sgs_by_material:
                return {want: sgs_by_material[want]}
            return {
                short: sgs
                for short, sgs in sgs_by_material.items()
                if _LandedNames.landed_as(short, want, taken)
                and short not in wants
            }

        for entry in entries:
            name = entry.get("name") or "?"
            try:
                arrived = [sg for sgs in target_sgs(name).values() for sg in sgs]
                if not arrived:
                    # One named as Maya's own shader wears the group every scene has, as
                    # Maya made it (``ptk.MaShading.material``): none comes with it.
                    if name not in ptk.MaShading.DEFAULT_SHADERS:
                        self.logger.warning(f"{name}: no shading group came with it.")
                    continue
                if not any(cmds.sets(sg, query=True) for sg in arrived):
                    self.logger.info(f"{name}: no face wears it; left out.")
                    self._purge_orphans(
                        cmds.listConnections([f"{sg}.surfaceShader" for sg in arrived], destination=False) or []
                    )
                    continue
                for line in entry.get("unread") or ():
                    self.logger.info(f"{name}: not read at its source: {line}")
                shaders = cmds.listConnections([f"{sg}.surfaceShader" for sg in arrived], destination=False) or []
                if any(MatManifest.driven(shader) for shader in shaders):
                    # A rebuild replaces it, and what drives it would end at the one replaced.
                    self.logger.info(f"{name}: the scene drives it (a rig, or keys); kept as it arrived.")
                    continue
                chosen = shader_type if shader_type and shader_type != "auto" else None
                source = entry.get("shader_type")
                if not chosen and (source not in MatManifest.SHADERS or all(cmds.nodeType(shader) == source for shader in shaders)):
                    continue  # the file made it as the shader it is, or as near as Maya has one
                target = chosen or MatManifest.shader_for(entry)
                if any(stated.get("uv") for stated in entry.get("maps") or ()):
                    continue  # an engine places no image: what arrived has each as it is tiled
                # The node type the rebuild targets, for what it builds with nodes.
                node_type = ShaderConverter.TARGETS.get(target, "")
                takes = partial(MatManifest.builds, node_type)
                placed = ptk.MaterialReading.placement(entry, built=takes)
                # What a name alone tells of the rest, built the same way. Where the
                # shader cannot take one of them as it is, its engine prepares the
                # whole set (an opacity goes into the color map beside it).
                told = ptk.MaterialReading.named_maps(placed["named"])
                prepared = not all(
                    takes(m) and not self._needs_preparing(m["file"]) for m in told if os.path.isfile(m["file"])
                )
                if prepared:
                    placed = ptk.MaterialReading.placement(entry)
                # What is built of it and what is said, decided as Blender's side decides it.
                plan = ptk.MaterialReading.plan(
                    entry,
                    placed,
                    prepared=prepared,
                    unresolved="the .blend's images may be packed into the file or need relinking.",
                )
                for level, text in plan["said"]:
                    getattr(self.logger, level)(f"{name}: {text}")
                if not plan["builds"]:
                    continue
                files, maps, props = plan["files"], plan["maps"], plan["props"]
                if not files and target == "standard_surface":
                    continue
                new_sg = self._rebuild_material(
                    files, name, maps, shader_type=target, props=props, media_home=media_home
                )
                if new_sg is None:  # nothing placed
                    self.logger.warning(
                        f"{name}: no texture classified by filename and no map "
                        "stated in the manifest; keeping the material that arrived."
                    )
                    continue
                count = len(files) + len({m["file"] for m in maps})
                # What it was rebuilt from, for the log.
                built = " and ".join(
                    part
                    for part in (f"{count} file(s)" if count else "", "its values" if props else "")
                    if part
                )

                # Transfer members at the SHADING-GROUP level. Renderable sets are
                # exclusive, so forceElement moves per-face assignments intact -- the
                # Maya analog of blendertk's slot-level swap.
                replaced, swapped = [], 0
                for old_sg in arrived:
                    members = cmds.sets(old_sg, query=True) or []
                    if members:
                        cmds.sets(members, forceElement=new_sg)
                        swapped += 1
                    old_mats = (
                        cmds.listConnections(
                            f"{old_sg}.surfaceShader",
                            source=True,
                            destination=False,
                        )
                        or []
                    )
                    for old in old_mats:
                        if old not in replaced:
                            replaced.append(old)
                # Purge FIRST: the source material's name is only free once the one
                # it clashed with is gone.
                self._purge_orphans(replaced)
                self._claim_node_names(self._claim_material_name(new_sg, name), entry)
                self.logger.info(f"Rebuilt material {name} from {built} into {swapped} shading group(s).")
            except Exception as e:
                self.logger.warning(f"Manifest entry {name} skipped: {e}")

    @staticmethod
    def _needs_preparing(file: str) -> bool:
        """Whether *file*, known by its name alone, holds what no Maya shader
        reads as it is: a DirectX normal map (no node here turns its green)."""
        return ptk.MapFactory.resolve_map_types([file]).get(file) == "Normal_DirectX"

    @staticmethod
    def _engine_network(engine, files: List[str], name: str, media_home: Optional[str], **kwargs) -> Optional[str]:
        """``GameShader.create_network`` from *files*, which are only read.

        The engine writes the images its shader needs beside the ones it is
        given, and a sending scene's are another project's. So it works on
        copies in temp: a node that reads an untouched copy is put back on the
        original, and what the engine wrote moves to *media_home* (default: the
        open project's ``sourceimages``)."""
        import maya.cmds as cmds

        from mayatk.env_utils._env_utils import EnvUtils

        scratch = ptk.TempArtifacts("blender_to_mtk_maps", policy="scoped")
        before = set(cmds.ls(type="file") or ())
        try:
            folder = scratch.dir_path()
            taken: set = set()
            handed: List[str] = []  # as spelled: the engine names what it writes after them
            copies: Dict[str, str] = {}  # normcased, for the lookup alone
            for file in files:
                copy = ptk.FileUtils.unique_path(folder, *os.path.splitext(os.path.basename(file)), taken=taken)
                shutil.copy2(file, copy)
                handed.append(copy)
                copies[os.path.normcase(os.path.abspath(copy))] = file
            node = engine.create_network(handed, name=name, **kwargs)
            made = [n for n in cmds.ls(type="file") or () if n not in before]
            for file_node in made:
                plug = f"{file_node}.fileTextureName"
                own = copies.get(os.path.normcase(os.path.abspath(cmds.getAttr(plug) or "")))
                if own:
                    cmds.setAttr(plug, own, type="string")
            SceneImport.rehome_temp_media(made, media_home or EnvUtils.get_env_info("sourceimages"))
            return node
        finally:
            scratch.cleanup()

    # Seam for tests (stub the GameShader build without live texture prep).
    def _rebuild_material(
        self,
        files: List[str],
        name: str,
        maps: Optional[List[Dict[str, Any]]] = None,
        shader_type: str = "stingray",
        props: Optional[Dict[str, Any]] = None,
        media_home: Optional[str] = None,
    ) -> Optional[str]:
        """Build a native shader network from *files* (placed by name),
        *maps* (built as stated) and *props* (the values the source's shader
        held beside them); return its shading group, or None where there is
        nothing of the three to build from.

        *shader_type* is ``GameShader``'s own vocabulary -- ``stingray``
        (default), ``open_pbr`` or ``standard_surface`` -- so the bridge exposes
        the engine's existing shader support rather than a second one. Stingray
        is the default because these hand-offs feed a game engine, it matches
        ``GameShader``'s own default, and it is the only family that DECLARES
        its texture slots, so its maps survive the trip back out instead of
        being re-guessed from filenames. ``standardSurface`` remains the
        universal floor: a type this Maya cannot build (openPBR needs a recent
        2025+, Stingray needs the ShaderFX plugin) degrades to it with a NAMED
        warning rather than losing the material. The packed-map config flags
        are enabled per detected map type
        -- they gate each packed map as a desired OUTPUT in ``MapFactory``'s prep
        (MSAO's flag is ``mask_map`` per the registry SSoT).

        *maps* are the entry's maps built as stated (a
        ``ptk.MaterialReading``'s: the image, its channel, the output read, an
        inversion): those this shader takes through nodes, whatever their file
        is named (``MatManifest.builds``), and those no file name places -- a
        texture named after a product, a packed image read by component. Each
        is built on the engine's shader with nodes (:meth:`MatManifest.wire`,
        which resolves a channel to the shader's real attribute via the
        ``ShaderAttributeMap`` SSoT), over whatever a named file put on that
        channel: the reading is what the source held. One this shader cannot
        take is logged, with the shader types that can.

        *files* go through the engine, which may write the images its shader
        needs: into *media_home*, never beside them (:meth:`_engine_network`).
        A stated map's image is read where it lives, and none is written for
        it.

        *props* are a ``ptk.MaterialReading``'s, in the ``pbr`` family's
        vocabulary: each is set on the attribute of the built shader that
        holds it (:meth:`MatManifest.set_values`), after the maps and never on
        an attribute one of them feeds. Values
        alone build a bare shader of the type asked for. An opacity under 1
        asks a StingrayPBS for its transparent graph, the one that holds an
        opacity; it makes no surface shader thin-walled, which is a cutout
        map's.
        """
        import maya.cmds as cmds

        from mayatk.mat_utils._mat_utils import MatUtils
        from mayatk.mat_utils.game_shader import GameShader
        from mayatk.mat_utils.mat_manifest import MatManifest

        flags = {
            "Metallic_Smoothness": "metallic_smoothness",
            "MSAO": "mask_map",
            "ORM": "orm_map",
            "Albedo_Transparency": "albedo_transparency",
            "Emissive": "emissive",
            "Ambient_Occlusion": "ambient_occlusion",
            "Opacity": "opacity",
        }
        kwargs: Dict[str, Any] = {"shader_type": shader_type or "stingray"}
        # The material's files read as one set (`GameShader` reads them so too):
        # a set named for a lobe keeps its `Hero_Coat_Opacity` an Opacity.
        map_types = ptk.MapFactory.resolve_map_types(files)
        for path in files:
            map_type = map_types[path]
            if map_type in flags:
                kwargs[flags[map_type]] = True

        # An opacity only the MANIFEST knows about (a product-named cutout map,
        # which classifies to nothing) still has to be declared before the build:
        # StingrayPBS gets its `opacity` slot from the transparent ShaderFX graph,
        # chosen at creation, so a map built afterwards would find no slot at all
        # and the cutout would arrive fully opaque. The MODE is what carries the
        # declaration -- `GameShader._wants_opacity` confirms a bare `opacity`
        # flag against the texture set (a workflow preset sets that flag as a
        # capability, not as an assertion), and this file is not in the set by
        # then: `MapFactory.prepare_maps` drops every file the filename taxonomy
        # cannot place. Naming the graph IS the assertion. "transparent" is
        # alpha-blend, what the boolean has always resolved to here.
        maps = list(maps or ())
        opacity = any(stated.get("channel") == "opacity" for stated in maps)
        if opacity:
            kwargs["opacity"] = True
            kwargs["opacity_mode"] = "transparent"

        # The same for an opacity only a VALUE states: a StingrayPBS holds one
        # on its transparent graph alone. Asked of that shader only -- to a
        # surface shader the mode means a cutout (thin walls), which a number
        # is not.
        props = dict(props or {})
        see_through = "opacity" in props and ptk.MaterialFamilies.opacity_scalar(props["opacity"]) < 1.0
        # ... and only where no map asked for one: a stated map above, or a
        # file whose name does (the engine picks that graph itself).
        named = kwargs.get("opacity") or kwargs.get("albedo_transparency")
        by_value = see_through and not named and kwargs["shader_type"] == "stingray"
        if by_value:
            kwargs["opacity_mode"] = "transparent"

        engine = GameShader(log_level="WARNING")
        build = partial(_MaterialLanding._engine_network, engine, files, name, media_home)
        try:
            # No file to place by name (stated maps or values alone): the
            # engine is not asked, which it answers with an ERROR.
            node = build(**kwargs) if files else None
        except RuntimeError as error:
            # openPBRSurface needs a recent Maya 2025+; StingrayPBS needs the
            # ShaderFX plugin. Probed by ATTEMPT rather than by capability query
            # -- StingrayPBS only registers as a node type once the plugin
            # loads, so a pre-flight check would report a false negative.
            if kwargs["shader_type"] == "standard_surface":
                raise
            self.logger.warning(
                f"{name}: '{kwargs['shader_type']}' unavailable in this Maya "
                f"({error}); falling back to standardSurface."
            )
            kwargs["shader_type"] = "standard_surface"
            if by_value:
                del kwargs["opacity_mode"]
            node = build(**kwargs)
        if not node and not maps and not props:
            return None

        if not node:
            # No file was placed by name, but the manifest states where these
            # images belong, or what the shader holds -- stand up a bare
            # surface of the REQUESTED type (each setup_* builds its own
            # shading group) rather than dropping them. Falls back the same
            # way the network build above does.
            builders = {
                "open_pbr": lambda: engine.setup_open_pbr_node(name, opacity),
                "stingray": lambda: engine.setup_stringray_node(
                    name, opacity_mode="transparent" if opacity or by_value else None
                ),
            }
            builder = builders.get(kwargs["shader_type"])
            node = None
            if builder is not None:
                try:
                    node = builder()
                except RuntimeError as error:
                    self.logger.warning(
                        f"{name}: bare '{kwargs['shader_type']}' unavailable "
                        f"({error}); falling back to standardSurface."
                    )
            if not node:
                node = engine.setup_standard_surface_node(name, opacity)

        node = str(node)
        shader = node
        if cmds.nodeType(node) == "shadingEngine":
            sources = cmds.listConnections(
                f"{node}.surfaceShader", source=True, destination=False
            )
            shader = sources[0] if sources else None

        before = set(cmds.ls(type="file") or ())
        if maps and shader:
            # ``wire`` owns what a stated map needs of this node: the slot it
            # HAS (openPBR's normal is declared on the spec's ``geometryNormal``
            # and Maya 2025's node exposes ``normalCamera``), a bump node for a
            # height map, and a sentence for a channel it has no input for.
            try:
                refused = MatManifest.wire(shader, maps, own_nodes=True)
                for why in refused:
                    self.logger.warning(f"{name}: {why}")
                if len(refused) < len(maps):
                    self.logger.info(
                        f"{name}: {len(maps) - len(refused)} map(s) built as the "
                        "manifest states them."
                    )
            except Exception as e:  # noqa: BLE001
                self.logger.warning(
                    f"{name}: building the manifest's stated maps failed ({e}); "
                    "the maps placed by name are unaffected."
                )

        # One tile of a set is stated for the set: its node reads them all.
        MatUtils.apply_uv_tiling([n for n in cmds.ls(type="file") or () if n not in before])

        if props and shader:
            # After the maps: a value is the shader's wherever none feeds it.
            try:
                MatManifest.set_values(shader, props)
            except Exception as e:  # noqa: BLE001
                self.logger.warning(
                    f"{name}: setting the manifest's values failed ({e}); "
                    "the maps are unaffected."
                )

        if cmds.nodeType(node) == "shadingEngine":
            return node
        sgs = cmds.listConnections(node, type="shadingEngine") or []
        return sgs[0] if sgs else None

    def _purge_orphans(self, materials: List[str]) -> None:
        """Remove replaced materials (their emptied shading groups and
        now-exclusive texture nodes included) once unused.

        Maya's own default material is never one to remove: the importer hangs
        the shading groups of a material of its name on it, so only those go.

        Hygiene only -- every step is best-effort and must never break the
        import.
        """
        import maya.cmds as cmds

        from mayatk.node_utils._node_utils import NodeUtils

        kept = set(cmds.ls(defaultNodes=True) or [])
        for mat in materials:
            try:
                if not cmds.objExists(mat):
                    continue
                sgs = [sg for sg in cmds.listConnections(mat, type="shadingEngine") or [] if sg not in kept]
                if any(cmds.sets(sg, query=True) for sg in sgs):
                    continue  # still assigned somewhere -- keep it
                textures = [
                    n
                    for n in (cmds.listHistory(mat) or [])
                    if n != mat and cmds.nodeType(n) in _REPLACED_NETWORK_NODE_TYPES
                ]
                cmds.delete(list(set(sgs)) + [m for m in (mat,) if m not in kept])
                for node in textures:
                    if cmds.objExists(node) and not NodeUtils.drives(node):
                        cmds.delete(node)
            except Exception as e:  # noqa: BLE001
                self.logger.debug(f"Orphan purge skipped: {e}")

    @staticmethod
    def _claim_node_names(sg: str, entry: Mapping[str, Any]) -> None:
        """Give the nodes behind *sg* the names *entry* states of them: each map's
        ``names`` and the material's ``group``.

        A node built while the material it replaces still held its name got Maya's
        clash spelling of it (``crate_tex1``), as the material's own did
        (:meth:`_claim_material_name`); the purge has freed the name since. Which node
        is which is read off the rebuilt material (``MatManifest.reading``: each map
        names its nodes by what they are), never guessed from a spelling. A name still
        taken is left to its holder.
        """
        import maya.cmds as cmds

        from mayatk.mat_utils.mat_manifest import MatManifest

        shaders = cmds.listConnections(f"{sg}.surfaceShader", source=True, destination=False) or []
        if not shaders:
            return
        built = {stated["channel"]: stated.get("names") or {} for stated in MatManifest.reading(shaders[0])["maps"]}
        for stated in entry.get("maps") or ():
            has = built.get(stated.get("channel")) or {}
            for what, name in (stated.get("names") or {}).items():
                want = ptk.MaText.spelled(str(name))
                if has.get(what) not in (None, want) and not cmds.objExists(want):
                    cmds.rename(has[what], want)
        MatManifest.name_group(shaders[0], entry.get("group"))

    @staticmethod
    def _claim_material_name(sg: str, desired: str) -> str:
        """Reclaim *desired* for the network behind *sg* -- see
        :meth:`mayatk.mat_utils.MatUtils.claim_material_name`.

        Kept as a named seam on this class (the import's own vocabulary, and
        what its tests drive) over the shared primitive, which the Marmoset
        bake roundtrip reaches for the same reason: a rebuild created while
        the material it replaces still holds the name gets Maya's clash
        spelling, and the digit would compound on every re-send.
        """
        from mayatk.mat_utils._mat_utils import MatUtils

        return MatUtils.claim_material_name(sg, desired)
