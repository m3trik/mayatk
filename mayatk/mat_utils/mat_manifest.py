# !/usr/bin/python
# coding=utf-8
"""Material-to-texture manifest for bridge workflows.

A material is read by the one walk every reader shares (``ptk.MaterialWalk``):
its network is listed as data (``GraphCollector.outline``), mapped onto the
walk's form by :attr:`MatManifest.NODE_TABLE`, and read into a
``ptk.MaterialReading`` (:meth:`MatManifest.reading`). The manifest, the
delivery's record and the bridge's hand-off are views of that reading, so a
network one reads the others read.

Mirror of blendertk's ``mat_utils.mat_manifest`` (name + behavior; each reads
its own host's nodes).
"""
import logging
from typing import Dict, List, Any, Mapping, Optional, Tuple

try:
    from maya import cmds
except ImportError:
    pass

import pythontk as ptk
from mayatk.mat_utils.shader_attribute_map import ShaderAttributeMap
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.core_utils._core_utils import CoreUtils

logger = logging.getLogger(__name__)


class MatManifest(ptk.HelpMixin):
    """Builds and restores a material-to-texture manifest for bridge workflows.

    The output is a plain dict suitable for ``json.dump`` and consumption
    by external tools (Marmoset Toolbag, Unreal, Unity, etc.).

    Manifest structure::

        {
            "materials": {
                "MAT_Body": {
                    "baseColor": "C:/tex/body_BaseColor.png",
                    "normal":    "C:/tex/body_Normal.png",
                    ...
                }
            }
        }

    Slot keys match the field names defined in
    ``ptk.MaShaders.SHADER_ATTRS``, plus ``bump``
    for a height map behind a ``bump2d`` in bump mode.
    """

    #: What each node of a shading network gives, the table a ``.ma`` read without Maya uses too.
    NODE_TABLE = ptk.MaMaterials.NODE_TABLE
    _ASKED = ptk.MaMaterials.ASKED

    @classmethod
    def build(cls, objects: List) -> Dict[str, Any]:
        """Build a manifest from the materials assigned to *objects*.

        Parameters:
            objects: Maya transform/shape nodes (strings or nodes).

        Returns:
            Manifest dict ready for serialization.
        """
        manifest: Dict[str, Any] = {"materials": {}}

        # A group counts as its contents: expand each input to the transforms
        # beneath it before the material lookup -- ``get_mats`` reads direct
        # shapes only, so a hierarchy root (the common bridge selection) would
        # otherwise produce an empty manifest.
        obj_strings: List[str] = []
        for o in objects:
            o = str(o)
            obj_strings.append(o)
            try:
                obj_strings.extend(
                    cmds.listRelatives(
                        o, allDescendents=True, type="transform", fullPath=True
                    )
                    or []
                )
            except Exception:  # noqa: BLE001 -- components/shapes pass through
                pass
        materials = MatUtils.get_mats(list(dict.fromkeys(obj_strings)))

        for mat_name in materials:
            mat_data = cls._process_material(mat_name)
            if mat_data:
                manifest["materials"][mat_name] = mat_data

        return manifest

    @classmethod
    def reading(cls, mat) -> Dict[str, Any]:
        """*mat* read into a ``ptk.MaterialReading``'s mapping: each image by
        the channel of its shader it drives and how it reaches it (the output
        read, a scale and bias), and, in ``unread``, each channel no one image
        drives, with why.

        Its ``props`` are the values its shader holds beside those maps, in
        the ``pbr`` family's vocabulary (:attr:`NODE_TABLE`): a surface
        shader's, a StingrayPBS's and a classic one's, each where no map drives
        its channel and nothing feeds its attribute, and what a classic one is by
        its type (``ptk.MaMaterials.complete``: no highlight on a Lambert, a
        Surface Shader ``unlit``).

        The one read of a Maya material (``ptk.MaterialWalk`` over its network
        as data): through a correction, a component plug (a packed map's
        green), a ``reverse``, a ``bump2d`` (a tangent normal map, or a height
        map: the ``bump`` channel, never the normal), a multiply or a blend
        one image feeds. An occlusion multiplied into the base color (what a
        surface shader has in place of an occlusion input) is the
        ``ambientOcclusion`` map, told by its file node reading as data
        (``Raw``), and a flat color under it is the ``base_color`` value. A
        scalar read from an image's red is its plain map,
        stated as the whole image. Each file is an absolute path of this
        machine; a tiled image keeps its pattern (``<UDIM>``).

        Parameters:
            mat: A shader node. One of a type ``ShaderAttributeMap`` does not
                declare, or that is not there, reads as no maps.
        """
        return cls._read(mat)[0]

    @classmethod
    def _process_material(cls, mat_name: str) -> Dict[str, str]:
        """``{slot: texture path}`` for every channel of *mat_name* its
        :meth:`reading` states a map for, each file as its file node names it
        (a tile set by the tile the node holds): what a manifest's consumers
        open."""
        return cls._files_of(cls._channel_file_nodes(mat_name))

    @staticmethod
    def _files_of(file_nodes: Mapping[str, str]) -> Dict[str, str]:
        """``{slot: texture path}`` of *file_nodes* (``{slot: file node}``,
        :meth:`_read`'s second half), each file as its node names it."""
        data: Dict[str, str] = {}
        for field, file_node in file_nodes.items():
            paths = MatUtils._paths_from_file_nodes([file_node], absolute=True)
            if paths:
                data[field] = paths[0]
        return data

    @classmethod
    def _channel_file_nodes(cls, mat_name: str) -> Dict[str, str]:
        """``{slot: file node}`` behind each map :meth:`reading` states of
        *mat_name*: where a caller finds a map's placement (mirror of
        blendertk's ``MatManifest._channel_image_nodes``)."""
        return cls._read(mat_name)[1]

    @classmethod
    def _read(cls, mat) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """``(reading, {channel: file node})`` of *mat*, from one listing of
        its network (:meth:`reading`), its maps in the attribute map's channel
        order."""
        graph = cls._graph(mat)
        reading = ptk.MaterialWalk.read(graph, name=str(mat))
        if graph["nodes"]:
            ptk.MaMaterials.complete(reading, cmds.nodeType(str(mat)))
        group = cls.given_name(cls._group_of(str(mat)))
        if group:  # what binds it to its surfaces, where a person named that
            reading["group"] = group
        found = ptk.MaterialWalk.images(graph)
        return reading, {stated["channel"]: found[stated["channel"]] for stated in reading["maps"]}

    @classmethod
    def _graph(cls, mat) -> Dict[str, Any]:
        """*mat*'s network in the walk's form (``ptk.MaterialWalk.graph`` over
        ``GraphCollector.outline``, by :attr:`NODE_TABLE`), each image stated
        by its file as a path of this machine; an image node's id is its name.
        The network ends where the scene begins (:meth:`_network`): each plug
        of the scene's that feeds it is a ``value`` of its own."""
        from mayatk.mat_utils.shader_templates.graph_collector import GraphCollector

        mat = str(mat)
        try:
            node_type = cmds.nodeType(mat)
        except RuntimeError:
            return {"nodes": [], "links": []}
        if node_type not in ShaderAttributeMap.SHADER_ATTRS:
            logger.debug(f"Unmapped shader type '{node_type}' on '{mat}', skipping.")
            return {"nodes": [], "links": []}
        network, scene = cls._network(mat)
        document = GraphCollector.outline(network + scene, values=cls._ASKED)
        cls._state_scene(document, scene)
        cls._state_files(document)
        cls._state_names(document)
        return ptk.MaterialWalk.graph(document, cls.NODE_TABLE, shader=mat)

    @classmethod
    def given_name(cls, node) -> Optional[str]:
        """The name a person gave *node*, a node of a material's network; ``None`` where it
        has only the one Maya makes up, or is not there.

        Maya's own name for a node is its type and a number (``file1``), and for a shading
        group its shader's name and ``SG`` (``ptk.MaMaterials.given_name``, the rule a
        ``.ma``'s reader tells one by). A name an app makes up does not cross a hand-off:
        the receiver's own stands for it (mirror of blendertk's ``MatManifest.given_name``).
        """
        node = str(node or "")
        if not node or not cmds.objExists(node):
            return None
        node_type = cmds.nodeType(node)
        shader = ""
        if node_type == "shadingEngine":
            shader = next(iter(cmds.listConnections(f"{node}.surfaceShader", source=True, destination=False) or ()), "")
        return ptk.MaMaterials.given_name(node, node_type, shader)

    @classmethod
    def name_group(cls, mat, name: Optional[str]) -> Optional[str]:
        """Name what binds *mat* to its surfaces, its shading group, *name*: a reading's
        ``group``. Nothing where it states none: Maya's own name stands. Returns that
        group, ``None`` where *mat* has none."""
        return cls._named(cls._group_of(str(mat)), name)

    @staticmethod
    def _group_of(mat: str) -> Optional[str]:
        """The shading group *mat* is the surface of; ``None`` for a shader no group has,
        or one that is not there."""
        if not cmds.objExists(mat):
            return None
        return next(iter(cmds.listConnections(mat, type="shadingEngine", source=False, destination=True) or ()), None)

    @staticmethod
    def _named(node: Optional[str], name: Optional[str]) -> Optional[str]:
        """*node* under the *name* a material states of it, spelled as Maya takes one
        (``ptk.MaText.spelled``); as it is where none is stated. Maya numbers a name
        another node has."""
        if not node or not name:
            return node
        spelled = ptk.MaText.spelled(name)
        if node.rsplit("|", 1)[-1] == spelled:
            return node
        try:
            return cmds.rename(node, spelled)
        except RuntimeError:
            return node  # a node Maya does not rename (a referenced one) keeps its own

    @classmethod
    def _made(cls, node_type: str, name: Optional[str] = None, **how) -> str:
        """A new shading node of *node_type*, under the *name* a map states of it
        (:meth:`_named`), else as Maya names one."""
        return cls._named(cmds.shadingNode(node_type, **how), name)

    @staticmethod
    def _placer(file_node: str) -> Optional[str]:
        """The ``place2dTexture`` that places *file_node*'s image; ``None`` for one placed
        by nothing."""
        placed = cmds.listConnections(f"{file_node}.uvCoord", source=True, destination=False, type="place2dTexture")
        return placed[0] if placed else None

    @classmethod
    def _state_names(cls, document: Dict[str, Any]) -> None:
        """State in *document* the name a person gave each node (:meth:`given_name`), and
        of an image the one they gave what places it: what a reading's maps then state of
        their nodes (``names``). A name Maya makes up is none."""
        for entry in document.get("nodes") or ():
            if entry.get("kind") == "value":
                continue  # a plug of the scene's: no node of the material
            name = cls.given_name(entry["id"])
            if name:
                entry["name"] = name
            image = entry.get("image")
            if entry.get("type") == "file" and isinstance(image, dict):
                placement = cls.given_name(cls._placer(entry["id"]))
                if placement:
                    image["placement"] = placement

    @classmethod
    def driven(cls, mat, keys: bool = True) -> bool:
        """Whether the scene gives *mat*'s material a number: a rig, an
        expression or keys feed one of its nodes (:meth:`_network`). A rebuild
        of such a material would leave what drives it behind.

        Parameters:
            keys: False to count no curve keyed over time: what is left is a rig's.
        """
        try:
            scene = cls._network(str(mat))[1]
        except (RuntimeError, ValueError):
            return False
        return any(keys or not cls._keyed_over_time(node) for node in scene)

    @classmethod
    def _keyed_over_time(cls, node: str, _seen: Tuple[str, ...] = ()) -> bool:
        """Whether keys over time alone give what the scene's *node* gives: a curve
        nothing feeds, or math every source of which is so. A node of the scene's own
        (a control, an expression) is more than keys, whatever keys it."""
        inherited = cmds.nodeType(node, inherited=True) or ()
        if "animCurve" in inherited:
            return not cmds.listConnections(f"{node}.input", destination=False)
        if node in _seen or ptk.MaMaterials.scene_leaf(cmds.nodeType(node), inherited):
            return False
        sources = cls._sources(node)
        return bool(sources) and all(cls._keyed_over_time(source, (*_seen, node)) for source in sources)

    @classmethod
    def _network(cls, mat: str) -> Tuple[List[str], List[str]]:
        """``(*mat* and each node of its material that feeds it, the nearest
        first; the nodes of the scene that feed those)``. What a node gives is
        the scene's by the rule a ``.ma`` read without Maya follows
        (``ptk.MaMaterials.of_scene``), asked here of live nodes: a material a
        rig drives ends where the rig begins."""
        known: Dict[str, bool] = {}
        found: Dict[str, None] = {}
        scene: Dict[str, None] = {}
        going = [mat]
        while going:
            node = going.pop(0)
            if node in found:
                continue
            found[node] = None
            for source in cls._sources(node):
                if cls._of_scene(source, known):
                    scene[source] = None
                else:
                    going.append(source)
        return list(found), list(scene)

    @staticmethod
    def _sources(node: str) -> List[str]:
        """The nodes wired into *node*, past the nodes Maya puts between two
        units; one that only refers to it (a ``message``) is none."""
        pairs = cmds.listConnections(
            node, connections=True, plugs=True, source=True, destination=False, skipConversionNodes=True
        ) or []
        return list(dict.fromkeys(p.partition(".")[0] for p in pairs[1::2] if p.partition(".")[2] != "message"))

    @classmethod
    def _of_scene(cls, node: str, known: Dict[str, bool], _seen: Tuple[str, ...] = ()) -> bool:
        """``ptk.MaMaterials.of_scene`` of a live *node*; *known* holds what
        was already asked."""
        if node not in known:
            node_type = cmds.nodeType(node)
            if ptk.MaMaterials.scene_leaf(node_type, cmds.nodeType(node, inherited=True) or ()):
                known[node] = True
            elif node in _seen:
                return False  # a loop: not said of the nodes still being asked
            else:
                sources = cls._sources(node)
                known[node] = (
                    bool(sources)
                    and not ptk.MaMaterials.samples(":".join(cmds.getClassification(node_type) or ()))
                    and all(cls._of_scene(source, known, (*_seen, node)) for source in sources)
                )
        return known[node]

    @staticmethod
    def _state_scene(document: Dict[str, Any], scene: List[str]) -> None:
        """State in *document* each plug of a *scene* node that feeds the
        network as a ``value`` (the walk's) of its own, by its whole name,
        holding the number it gives now; the scene's nodes themselves, and
        what feeds them, are no part of the document."""
        outside = set(scene)
        if not outside:
            return
        types = {node["id"]: node.get("type") for node in document.get("nodes") or ()}
        given: Dict[str, Dict[str, Any]] = {}
        links: List[Dict[str, Any]] = []
        for link in document.get("links") or ():
            if link["target"] in outside:
                continue
            if link["source"] in outside:
                plug = f"{link['source']}.{link['output']}"
                if plug not in given:
                    given[plug] = {"id": plug, "type": types.get(link["source"]), "kind": "value"}
                    try:
                        number = cmds.getAttr(plug)
                    except (RuntimeError, ValueError):
                        number = None
                    if isinstance(number, (int, float)):
                        given[plug]["value"] = float(number)
                link = {key: value for key, value in link.items() if key != "output_of"}
                link.update(source=plug, output="out")
            links.append(link)
        document["nodes"] = [node for node in document["nodes"] if node["id"] not in outside] + list(given.values())
        document["links"] = links

    @staticmethod
    def _state_files(document: Dict[str, Any]) -> None:
        """State each file node's image of *document* by its file as this
        machine opens it (``MatUtils._paths_from_file_nodes``, the project's
        own resolution); a tiled one keeps its pattern, in that folder."""
        for entry in document.get("nodes") or ():
            image = entry.get("image")
            if entry.get("type") != "file" or not isinstance(image, dict):
                continue
            paths = MatUtils._paths_from_file_nodes([entry["id"]], absolute=True)
            if not paths:
                image.pop("file", None)
                continue
            path, pattern = paths[0], image.get("file") or ""
            if ptk.TiledPath.has_token(pattern):
                leaf = pattern.replace("\\", "/").rsplit("/", 1)[-1]
                path = path[: len(path) - len(ptk.MaterialFamilies.file_name(path))] + leaf
            image["file"] = path

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------

    @classmethod
    def restore(
        cls,
        mat_name: str,
        manifest: Dict[str, Any],
        source_mat_name: Optional[str] = None,
    ) -> int:
        """Reconnect file textures to *mat_name* from a previously built manifest.

        After a ShaderFX ``loadGraph`` call every external connection is lost.
        This method looks up the texture paths stored in *manifest* and
        reconnects the corresponding file nodes.

        Parameters:
            mat_name: The material to restore textures onto.
            manifest: A manifest dict as returned by :meth:`build`.
            source_mat_name: Key to look up in the manifest. Defaults to
                *mat_name*. Useful when the material was duplicated/renamed
                after the manifest was captured.

        Returns:
            Number of texture slots successfully reconnected.
        """
        key = source_mat_name or mat_name
        mat_data = manifest.get("materials", {}).get(key, {})
        if not mat_data:
            logger.debug(f"No manifest entry for '{key}', nothing to restore.")
            return 0

        maps = cls.slot_maps(mat_data)
        refused = cls.wire(mat_name, maps)
        for why in refused:
            logger.debug(f"Not restored on '{mat_name}': {why}")
        restored = len(maps) - len(refused)
        if restored:
            logger.info(
                f"Restored {restored} texture slot(s) on '{mat_name}' from manifest."
            )
        return restored

    @classmethod
    def slot_maps(cls, slots: Dict[str, str]) -> List[Dict[str, Any]]:
        """A manifest's ``{slot: file}`` as the maps :meth:`wire` builds.

        A slot names its file and no more, so its opacity is the image's alpha
        where it has one, else its gray value: what a file node's alpha is to
        every converter here."""
        return [
            dict(
                {"channel": slot, "file": path},
                **({"output": "a"} if slot == "opacity" and cls._has_alpha(path) else {}),
            )
            for slot, path in slots.items()
            if path
        ]

    # ------------------------------------------------------------------
    # Wire
    # ------------------------------------------------------------------

    @classmethod
    def wire(cls, mat, maps, own_nodes: bool = False) -> List[str]:
        """Build *maps* on *mat* with nodes, each as a ``ptk.MaterialReading``
        states a map (its image, the channel it drives and how it reaches it:
        the output read, an inversion), so that :meth:`reading` then states of
        *mat* the maps it was given.

        A whole image goes as ``ShaderAttributeMap`` declares its channel; one
        component from the file node's own plug of it; an inversion through a
        ``reverse``; a normal map through a tangent-space ``bump2d``, and a
        bump over it; opacity from the image's alpha where the map says so,
        else from its gray value; an occlusion on a shader with no input for
        one multiplied into its base color, as the engine builds it
        (``ShaderAttributeMap.multiply_into``), over or under the base color's
        own map, whichever is wired first. One image is one file node, a new
        one read as data unless its channel is a color. A map's ``names`` are
        its nodes' (``ptk.MaterialReading.MAP_NODES``; a multiply's is the one
        that puts an occlusion in, else its first gain's), spelled as Maya
        takes a name; an image named is a node of its own under that name.

        Parameters:
            mat: The shader node to build on.
            maps: The maps, in any order.
            own_nodes: Read each image from a node of *mat*'s own, as color or
                as data as its channel is: for a material that comes from
                another scene. False takes the node this scene has for the
                image, whatever else reads it: a graph put back.

        Returns:
            What could not be built, a sentence each (``channel: why``): a
            channel this shader has no input for and nothing here multiplies
            in, with the shader types that take it; a read a ShaderFX texture
            input cannot make (it binds one whole image).
        """
        mat, maps = str(mat), list(maps or ())
        try:
            node_type = cmds.nodeType(mat)
        except RuntimeError:
            return [f"{stated['channel']}: no shader '{mat}' is there to build it on" for stated in maps]
        if node_type not in ShaderAttributeMap.SHADER_ATTRS:
            return [f"{stated['channel']}: {node_type} is no shader type a map is built on" for stated in maps]

        refused: List[str] = []
        # Opacity last, whatever the order given: on a StingrayPBS it can be
        # the color map's alpha (``select_color_alpha``), recognizable only
        # once that file drives ``TEX_color_map``. The bump after the normal
        # map, likewise: it goes over the one built here, which it perturbs.
        under = False
        for stated in sorted(maps, key=lambda m: (m["channel"] == "opacity", m["channel"] == "bump")):
            why = cls._wire_map(mat, node_type, stated, under, own_nodes)
            if why:
                refused.append(f"{stated['channel']}: {why}")
            under = under or (not why and stated["channel"] == "normal")
        return refused

    # ------------------------------------------------------------------
    # Values
    # ------------------------------------------------------------------

    @classmethod
    def set_values(cls, mat, props: Optional[Mapping[str, Any]]) -> List[str]:
        """Set *mat* to a reading's values: each on the attribute of its
        shader that holds it, by the row of :attr:`NODE_TABLE` :meth:`reading`
        reads it by (``ptk.MaterialWalk.inputs``), so a value set here reads
        back as the number it was given.

        Parameters:
            mat: A shader node.
            props: A ``ptk.MaterialReading``'s ``props``, in the ``pbr``
                family's vocabulary.

        A value the shader has no attribute for is not set (a StingrayPBS
        holds a color, metal, roughness and emission; its base weight goes
        into the color). An attribute a node feeds is left as it is: a map
        wired first keeps its channel. A color into a number is its mean, and
        a number into a color fills it. A base color under an occlusion
        multiplied into it is set where the network holds it, on the
        multiply's other input (``ptk.MaterialWalk.holders``).

        Returns:
            The attributes set; one of another node as ``node.attribute``.
        """
        mat = str(mat)
        try:
            node_type = cmds.nodeType(mat)
        except RuntimeError:
            return []
        done: List[str] = []
        row = cls.NODE_TABLE.get(node_type)
        for node, attr, number in cls._held(mat, row, props) if row and props else ():
            if ShaderAttributeMap.set_constant(node, attr, number):
                done.append(f"{node}.{attr}")
        for attr, number in ptk.MaterialWalk.inputs(row, props).items():
            if not cmds.attributeQuery(attr, node=mat, exists=True):
                continue
            plugs = [attr, *(cmds.attributeQuery(attr, node=mat, listChildren=True) or ())]
            if any(cmds.listConnections(f"{mat}.{plug}", source=True, destination=False) for plug in plugs):
                continue
            if ShaderAttributeMap.set_constant(mat, attr, number):
                done.append(attr)
        return done

    @classmethod
    def builds(cls, node_type: str, stated: Mapping[str, Any]) -> bool:
        """Whether a shader of *node_type* takes *stated* (a
        ``ptk.MaterialReading``'s map) from its image as it is: what
        :meth:`wire` builds there, asked before a shader exists, so a receiver
        knows which maps need nothing prepared.

        False for a channel the type has no input for (an occlusion is
        multiplied into a base color a node can feed), a normal map not read
        whole as it is, and a ShaderFX input asked for anything but one whole
        image. Any scale and bias is built: a gain before and after an inversion.
        """
        read = ptk.MaterialFamilies.read_of(stated)
        turned = ptk.MaterialFamilies.turn_of(stated) != ptk.MaterialFamilies.AS_IT_IS
        channel = str(stated.get("channel"))
        attrs = ShaderAttributeMap.SHADER_ATTRS.get(node_type)

        def slot_of(logical: Optional[str]):
            return getattr(attrs, logical, None) if logical in getattr(attrs, "_fields", ()) else None

        slot = slot_of("normal" if channel == "bump" else channel)  # a height map is the normal input's
        if channel == "bump" and slot and (node_type, slot[0]) in ShaderAttributeMap.TANGENT_NORMAL_INPUTS:
            return False  # it takes a tangent-space normal, never a height
        if not slot:
            under = slot_of(cls._multiplied_into(channel))
            return bool(under) and not cls._binds_an_image(node_type, under[0])
        if cls._binds_an_image(node_type, slot[0]):
            # An opacity in an image of its own is the cutout graph's input alone.
            alone = channel == "opacity" and read.get("output") != "a"
            return not alone and cls._takes_whole(channel, read.get("output"), turned)
        return not (channel in ShaderAttributeMap.VECTOR_CHANNELS and (read.get("output") or turned))

    @staticmethod
    def _multiplied_into(channel: str) -> Optional[str]:
        """The channel *channel* is multiplied into where a shader has no
        input of its own for it (an occlusion: the base color)."""
        return next((over for over, what in ptk.MaterialWalk.MULTIPLIED.items() if what == channel), None)

    @staticmethod
    def _takes_whole(channel: str, output: Optional[str], turned: bool) -> bool:
        """Whether a ShaderFX input takes *channel* read so: one whole image as
        it is (never *turned*: gained or inverted), the red a scalar's sampler
        reads of one itself, or the color map's alpha for an opacity."""
        if turned or channel == "bump":
            return False
        taken = {"opacity": "a", "metallic": "r", "roughness": "r", "ambientOcclusion": "r"}
        return output is None or output == taken.get(channel)

    @classmethod
    def shader_for(cls, entry: Mapping[str, Any]) -> str:
        """The shader (``GameShader``'s vocabulary) that *entry*, a
        ``ptk.MaterialReading``'s, is: the one its ``shader_type`` names (:attr:`SHADERS`),
        else ``standard_surface``, what a file states a material as."""
        return cls.SHADERS.get(str(entry.get("shader_type") or ""), cls.SHADERS[ptk.MaShading.SHADER])

    #: ``{Maya shader type: GameShader's word}``: the shaders a rebuild makes.
    SHADERS = {"StingrayPBS": "stingray", "standardSurface": "standard_surface", "openPBRSurface": "open_pbr"}

    @staticmethod
    def _binds_an_image(node_type: str, attr: str) -> bool:
        """Whether ``attr`` of a *node_type* shader is a ShaderFX input: a
        sampler, which binds one whole image as it is, or the opacity uniform,
        which reads the color map's alpha alone."""
        return attr.startswith("TEX_") or (node_type, attr) in ShaderAttributeMap.UNIFORM_SLOTS

    @classmethod
    def _wire_map(
        cls, mat: str, node_type: str, stated: Dict[str, Any], under: bool, own_nodes: bool = False
    ) -> Optional[str]:
        """Build one map of :meth:`wire`; why not, where it cannot be built
        (nothing is left behind then). *under*: a normal map built before it
        drives the normal input, for a bump to go over."""
        channel, path = str(stated["channel"]), str(stated["file"])
        said = stated.get("names") or {}  # what a person named of its nodes (``MaterialReading.MAP_NODES``)
        image = {"name": said.get("image"), "placement": said.get("placement")}
        read = ptk.MaterialFamilies.read_of(stated)
        output = read.get("output")
        turn = ptk.MaterialFamilies.turn_of(stated)
        turned = turn != ptk.MaterialFamilies.AS_IT_IS

        # A height map is the normal input's, through a bump node.
        logical = "normal" if channel == "bump" else channel
        others = [
            other
            for other, attrs in ShaderAttributeMap.SHADER_ATTRS.items()
            if other != node_type and getattr(attrs, logical, None)
        ]
        takers = f" ({', '.join(others)} can)" if others else ""
        slot = ShaderAttributeMap.resolve_live_slot(mat, logical, node_type)
        held = ptk.MapRegistry().get(ptk.MapRegistry.resolve_type_from_channel(channel))
        data = held is None or held.color_space != "sRGB"
        before = cls._map_nodes()
        among = cmds.ls(cmds.listHistory(mat) or (), type="file") if own_nodes else None
        # An alpha is the same value however the node reads the color.
        reads = data if own_nodes and output != "a" else None
        if not slot:
            # No input for it: multiplied into the channel that takes it so
            # (an occlusion into the base color), as the engine builds one.
            into = cls._multiplied_into(channel)
            under_it = ShaderAttributeMap.resolve_live_slot(mat, into, node_type) if into else None
            if not under_it or cls._binds_an_image(node_type, under_it[0]):
                return f"this {node_type} has no input for it{takers}"
            # Its node is one read as data: that alone tells it from the map it is over.
            file_node = cls._find_or_create_file_node(path, data=True, among=among, reads=True, **image)
            # The multiply is the occlusion's node: it takes the one name the map states of one.
            source = cls._source_plug(file_node, output, turn, "outColor", dict(said, multiply=None))
            built = cls._named(ShaderAttributeMap.multiply_into(mat, under_it[0], source), said.get("multiply"))
            return None if built else cls._refused(before, f"'{mat}.{under_it[0]}' did not take it")
        attr, declared = slot
        if channel == "bump" and (node_type, attr) in ShaderAttributeMap.TANGENT_NORMAL_INPUTS:
            return f"this {node_type}'s normal input takes a tangent-space normal, never a height{takers}"

        if cls._binds_an_image(node_type, attr):
            if not cls._takes_whole(channel, output, turned):
                return f"a {node_type} input takes one whole image as it is{takers}"
            file_node = cls._find_or_create_file_node(path, data=data, among=among, reads=reads, **image)
            if channel == "opacity" and output == "a":
                built = ShaderAttributeMap.select_color_alpha(mat, file_node)
            else:
                built = ShaderAttributeMap.connect_channel(file_node, channel, mat, shader_type=node_type)
            return None if built else cls._refused(before, f"this {node_type} did not take it on '{attr}'{takers}")

        if channel in ShaderAttributeMap.VECTOR_CHANNELS and (output or turned):
            return "a normal map is read whole, as it is"
        file_node = cls._find_or_create_file_node(path, data=data, among=among, reads=reads, **image)
        if channel in ShaderAttributeMap.VECTOR_CHANNELS:
            built = ShaderAttributeMap._connect_tangent_normal(file_node, mat, attr)
            if built:  # the bump node it goes through, where the input takes one
                cls._named(next(iter(cmds.listConnections(f"{mat}.{attr}", source=True, destination=False, type="bump2d") or ()), None), said.get("normal_map"))
        elif channel == "bump":
            source = cls._source_plug(file_node, output, turn, "outAlpha", said)
            built = cls._connect_height(source, mat, attr, over_normal=under, name=said.get("bump"))
        else:
            if declared == "outTransparency":
                # The slot holds the channel's inverse: one minus the read.
                scale, bias = read.get("scale", 1.0), read.get("bias", 0.0)
                turn = ptk.MaterialFamilies.turn_of({"scale": -scale, "bias": 1.0 - bias})
            source = cls._source_plug(file_node, output, turn, declared, said)
            gain = ShaderAttributeMap._texture_gain(file_node, node_type, channel)
            if gain is not None:
                ShaderAttributeMap._apply_gain(file_node, gain)
            # ``_connect_plug`` reconciles the arity: a source of another data
            # (the old retry on ``outColor``) drove opacity with an image's color.
            target = (mat, attr)
            if channel in ptk.MaterialWalk.MULTIPLIED:
                # Under an occlusion multiplied into it, never in its place.
                value = next(v for v, c in ptk.MaterialFamilies.VALUE_CHANNELS["pbr"].items() if c == channel)
                holders = cls._held(mat, cls.NODE_TABLE.get(node_type), {value: [1.0, 1.0, 1.0]})
                target = holders[0][:2] if holders else target
            built = ShaderAttributeMap._connect_plug(source, *target)
        return None if built else cls._refused(before, f"'{mat}.{attr}' did not take it")

    @classmethod
    def _held(cls, mat: str, row, props) -> List[Tuple[str, str, Any]]:
        """``[(node, attribute, number)]``: the attributes of the nodes before
        the shader that hold a value of *props*, each with the number fitted
        to it (``ptk.MaterialWalk.holders``): a base color under an occlusion
        multiplied into it is on the multiply's other input."""
        found: List[Tuple[str, str, Any]] = []
        for (node, slot), number in ptk.MaterialWalk.holders(cls._graph(mat), row, props).items():
            if not cmds.objExists(str(node)):
                continue  # a lane of a node: no node of the scene
            named = cls.NODE_TABLE.get(cmds.nodeType(node), {}).get("values") or {}
            found += [(str(node), attr, number) for attr, answer in named.items() if answer == slot]
        return found

    #: The nodes one map's build makes: its file, the file's placement, an
    #: inversion, a gain (a bump cleans up after itself).
    _MAP_NODE_TYPES = ("file", "place2dTexture", "reverse", "multiplyDivide")

    @classmethod
    def _map_nodes(cls) -> set:
        return set(cmds.ls(type=cls._MAP_NODE_TYPES) or ())

    @classmethod
    def _refused(cls, before: set, reason: str) -> str:
        """*reason*, with each node made since *before* deleted: a map its
        input refused leaves nothing behind (:meth:`_wire_map`)."""
        made = cls._map_nodes() - before
        if made:
            cmds.delete(sorted(made))
        return reason

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @classmethod
    def _source_plug(
        cls,
        file_node: str,
        output: Optional[str],
        turn: Tuple[float, bool, float],
        declared: str,
        names: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """The plug that carries *file_node*'s image as a map reads it: one
        component (*output*: ``r``, ``g``, ``b`` or ``a``) or, with none, the
        whole image as the slot's *declared* plug takes it (for one declared
        on an alpha plug, its gray value: the node's alpha, read from
        luminance), through what *turn* asks (``ptk.MaterialFamilies.turn_of``):
        a gain, a ``reverse`` where it is inverted, a gain on that, each under
        the name *names* states of it (a map's ``names``: its ``invert``, and
        for its first gain its ``multiply``). Sets the node's alpha to the
        image's own or to its gray value, as the read says."""
        before, inverted, after = turn
        names = names or {}
        gray = output is None and declared in ShaderAttributeMap.ALPHA_DERIVED_PLUGS
        if gray or output == "a":
            cmds.setAttr(f"{file_node}.alphaIsLuminance", gray)
            if declared == "outTransparency" and turn == (1.0, True, 1.0):
                return f"{file_node}.outTransparency"  # the node's own inverse, a color as the slot is
            plug = f"{file_node}.outAlpha"
        elif output:
            plug = f"{file_node}.outColor{output.upper()}"
        else:
            plug = f"{file_node}.{declared}"
        plug = cls._gained(plug, before, names.get("multiply"))
        if inverted:
            whole = cls._is_whole(plug)
            reverse = cls._made("reverse", names.get("invert"), asUtility=True)
            cmds.connectAttr(plug, f"{reverse}.input" if whole else f"{reverse}.inputX", force=True)
            plug = f"{reverse}.output" if whole else f"{reverse}.outputX"
        return cls._gained(plug, after, names.get("multiply") if before == 1.0 else None)

    @staticmethod
    def _is_whole(plug: str) -> bool:
        """Whether *plug* carries three components (a color), not one number."""
        node, attr = plug.split(".", 1)
        return bool(cmds.attributeQuery(attr, node=node, numberOfChildren=True))

    @classmethod
    def _gained(cls, plug: str, gain: float, name: Optional[str] = None) -> str:
        """*plug* times *gain*: itself at a gain of 1, else the output of a
        ``multiplyDivide`` (under *name*, where a map states one) that holds
        the number on its second input (on all three for a color), the node
        ``ptk.MaShading`` writes for the same read."""
        if gain == 1.0:
            return plug
        whole = cls._is_whole(plug)
        node = cls._made("multiplyDivide", name, asUtility=True)
        cmds.connectAttr(plug, f"{node}.input1" if whole else f"{node}.input1X", force=True)
        if whole:
            cmds.setAttr(f"{node}.input2", gain, gain, gain, type="double3")
        else:
            cmds.setAttr(f"{node}.input2X", gain)
        return f"{node}.output" if whole else f"{node}.outputX"

    @staticmethod
    def _has_alpha(tex_path: str) -> bool:
        """Whether the image at *tex_path* carries an alpha channel, as a file
        node of it reports (the one this scene has for it, or a new one)."""
        file_node = MatManifest._find_or_create_file_node(tex_path)
        try:
            return bool(cmds.getAttr(f"{file_node}.fileHasAlpha"))
        except (RuntimeError, ValueError):
            return False

    @staticmethod
    def _connect_height(
        source: str, mat_name: str, attr_name: str, over_normal: bool = False, name: Optional[str] = None
    ) -> bool:
        """Drive ``mat_name.attr_name`` (a normal input) with *source*, the
        plug of a height map's value: through a ``bump2d`` in bump mode, under
        *name* where a map states one.
        *over_normal*: what drives the input now is the material's normal map,
        which the bump then perturbs (it moves to the bump's
        ``normalCamera``); else the bump replaces it. False, with nothing
        built, where a connection is refused."""
        target = f"{mat_name}.{attr_name}"
        normal = (cmds.listConnections(target, source=True, destination=False, plugs=True) or []) if over_normal else []
        bump = MatManifest._made("bump2d", name, asUtility=True)
        try:
            cmds.connectAttr(source, f"{bump}.bumpValue", force=True)
            if normal:
                cmds.connectAttr(normal[0], f"{bump}.normalCamera", force=True)
            cmds.connectAttr(f"{bump}.outNormal", target, force=True)
        except RuntimeError:
            cmds.delete(bump)
            return False
        return True

    @staticmethod
    def _find_or_create_file_node(
        tex_path: str,
        data: bool = False,
        among: Optional[List[str]] = None,
        reads: Optional[bool] = None,
        name: Optional[str] = None,
        placement: Optional[str] = None,
    ) -> str:
        """Return an existing file node for *tex_path*, or create a new one.

        Searches *among*, or all ``file`` nodes in the scene, first to avoid
        duplicates. *data*: a new node reads the image's values as they are
        (``Raw``), never through the color space Maya's rules give its
        extension (a PNG is sRGB to them, so a roughness map arrived
        gamma-decoded); one that is there keeps its own. *reads*: only one
        that reads the image as data (True) or as color (False) is taken, as
        a map needs that a reading tells by its node being data (an occlusion
        multiplied into the base color). *name*: the node's name, where a map
        states one (its ``names``): only a node of that name is taken, so two
        images of one file named apart stay two (or of Maya's clash spelling of
        it, where another node holds the name: a material rebuilt while the one
        it replaces still has its nodes); *placement*: the name of a new node's
        ``place2dTexture``.
        """
        import os

        norm = os.path.normpath(tex_path)
        as_data = MatManifest.NODE_TABLE["file"]["data"]["when"]
        wanted = ptk.MaText.spelled(name) if name else None
        held = bool(wanted) and cmds.objExists(wanted)  # Maya spells a name another node has anew

        def named(fn: str) -> bool:
            leaf = fn.rsplit("|", 1)[-1]
            return wanted in (None, leaf) or (held and CoreUtils.is_clash_variant(leaf, wanted))

        for fn in (cmds.ls(type="file") or []) if among is None else among:
            existing = cmds.getAttr(f"{fn}.fileTextureName") or ""
            if (
                os.path.normpath(existing) == norm
                and reads in (None, cmds.getAttr(f"{fn}.colorSpace") in as_data)
                and named(fn)
            ):
                return fn

        # Create a new file node + place2dTexture
        file_node = MatManifest._made("file", name, asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{file_node}.fileTextureName", tex_path, type="string")
        if data:
            try:
                cmds.setAttr(f"{file_node}.ignoreColorSpaceFileRules", True)
                cmds.setAttr(f"{file_node}.colorSpace", "Raw", type="string")
            except (RuntimeError, ValueError):
                pass  # a configuration with no Raw space keeps the rule's

        p2d = MatManifest._made("place2dTexture", placement, asUtility=True)
        _PAIRS = [
            ("outUV", "uvCoord"),
            ("outUvFilterSize", "uvFilterSize"),
            ("coverage", "coverage"),
            ("translateFrame", "translateFrame"),
            ("rotateFrame", "rotateFrame"),
            ("mirrorU", "mirrorU"),
            ("mirrorV", "mirrorV"),
            ("stagger", "stagger"),
            ("wrapU", "wrapU"),
            ("wrapV", "wrapV"),
            ("repeatUV", "repeatUV"),
            ("vertexUvOne", "vertexUvOne"),
            ("vertexUvTwo", "vertexUvTwo"),
            ("vertexUvThree", "vertexUvThree"),
            ("vertexCameraOne", "vertexCameraOne"),
            ("noiseUV", "noiseUV"),
            ("offset", "offset"),
            ("rotateUV", "rotateUV"),
        ]
        for src, dst in _PAIRS:
            try:
                cmds.connectAttr(f"{p2d}.{src}", f"{file_node}.{dst}", force=True)
            except Exception:
                pass

        return file_node
