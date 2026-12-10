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

logger = logging.getLogger(__name__)

# Nodes that hand on what they are given, by the input and the outputs that do
# it: the corrections no reading states, and a projection of the image.
_PASS_NODES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "gammaCorrect": ("value", ("outValue",)),
    "luminance": ("value", ("outValue",)),
    "clamp": ("input", ("output",)),
    "colorCorrect": ("inColor", ("outColor",)),
    "aiColorCorrect": ("input", ("outColor",)),
    "remapHsv": ("color", ("outColor",)),
    "remapColor": ("color", ("outColor",)),
    "remapValue": ("inputValue", ("outValue", "outColor")),
    "projection": ("image", ("outColor",)),
    "stencil": ("image", ("outColor",)),
}

# A file node's alpha: the image's own, or its gray value where the node
# derives alpha from luminance (an image with no alpha channel).
_ALPHA = {"by": "alphaIsLuminance", "when": {"True": "rgb"}, "else": "a"}

# The channels a ShaderFX sampler reads from its texture's red, though its
# slot binds the whole image (``ShaderAttributeMap``: a ``TEX_*`` slot samples
# only through its compound plug).
_SAMPLER_SCALARS = ("roughness", "metallic", "ambientOcclusion", "opacity")

# Inputs fed for the shader's own sake, which are no map of the material: a
# ShaderFX graph's lighting lookups, and the attributes the engine parks a
# packed image on so an FBX writer keeps it (``GameShader``).
_SET_ASIDE: Dict[str, Tuple[str, ...]] = {
    "StingrayPBS": ("TEX_global_diffuse_cube", "TEX_global_specular_cube", "TEX_brdf_lut"),
    **{
        node_type: ("Metallic_Smoothness_Map", "ORM_Map", "MSAO_Map")
        for node_type in ("standardSurface", "aiStandardSurface", "openPBRSurface")
    },
}


def _shader_rows() -> Dict[str, Dict[str, Any]]:
    """Each shader type ``ShaderAttributeMap`` declares, as a row of the walk's
    table: its slots by logical channel (the alternates a node may carry
    instead too), a slot declared on ``outTransparency`` as the inverse of the
    opacity it holds, the scalars it reads a plain map of from the red, a
    channel it samples off another slot's image by a selector
    (``ShaderAttributeMap.SELECTED_SOURCES``: that slot then holds both
    channels, and the channel's own slots are passed by), the
    inputs set aside (``None``: no channel, and nothing to say of them), and
    the attributes that hold its values (``ShaderAttributeMap.value_attrs``),
    one kept in another unit with its scale (``VALUE_SCALES``)."""
    rows: Dict[str, Dict[str, Any]] = {}
    for node_type, attrs in ShaderAttributeMap.SHADER_ATTRS.items():
        slots = [(channel, slot) for channel, slot in attrs._asdict().items() if slot]
        slots += [
            (channel, slot)
            for (kind, channel), alternates in ShaderAttributeMap.SLOT_ALTERNATES.items()
            if kind == node_type
            for slot in alternates
        ]
        inputs: Dict[str, Any] = {}
        plain: Dict[str, str] = {}
        for channel, (attr, plug) in slots:
            inputs[attr] = {"name": channel, "invert": True} if plug == "outTransparency" else channel
            if plug == "outColorR" or (attr.startswith("TEX_") and channel in _SAMPLER_SCALARS):
                plain[channel] = "r"
        for (kind, channel), (selector, selects, slot, output) in ShaderAttributeMap.SELECTED_SOURCES.items():
            if kind != node_type:
                continue
            chosen = str(selects)
            for attr, answer in list(inputs.items()):
                if answer == channel:
                    inputs[attr] = {"by": selector, "when": {chosen: None}, "else": channel}
            inputs[slot] = [inputs[slot], {"by": selector, "when": {chosen: {"name": channel, "output": output}}}]
        inputs.update(dict.fromkeys(_SET_ASIDE.get(node_type, ())))
        rows[node_type] = {"kind": "shader", "inputs": inputs, "plain": plain}
        values = ShaderAttributeMap.value_attrs(node_type)
        scales = ShaderAttributeMap.VALUE_SCALES.get(node_type, {})
        if values:
            rows[node_type]["values"] = {
                attr: {"name": value, "scale": scales[value]} if value in scales else value
                for attr, value in values.items()
            }
    return rows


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
    :class:`~mayatk.mat_utils.shader_attribute_map.ShaderAttrs`, plus ``bump``
    for a height map behind a ``bump2d`` in bump mode.
    """

    #: Maya's node types in the walk's terms (``ptk.MaterialWalk.graph``):
    #: what each is, and its plugs by the walk's names. Plain data, so a script
    #: that runs where mayatk is not installed carries a copy of it, held
    #: equal under test. A file's alpha is its gray value where the node
    #: derives it from luminance, and its ``outTransparency`` the inverse of
    #: that; a ``bump2d`` is a normal map in either tangent mode, else a bump;
    #: a ``blendColors`` is its one image's map, and so is a ``multiplyDivide``
    #: that multiplies (or Arnold's ``aiMultiply``), but into the base color:
    #: there the image Maya reads as
    #: data (a file node in ``Raw``) is the occlusion a surface shader has no
    #: input for, and what the multiply's other input holds is the color under
    #: it (its ``values``); a shader reads a plain scalar map from its red, and an
    #: input of its own that it lists with no channel is no map of the material.
    #: A StingrayPBS whose ``use_opacity_map`` is 1 reads its opacity off the
    #: color map's alpha: its color slot then holds both channels.
    #: A shader's ``values`` are the attributes that hold what a reading states
    #: of it beside its maps, read and set by this one row.
    NODE_TABLE: Dict[str, Dict[str, Any]] = {
        "file": {
            "kind": "image",
            "outputs": {
                "outColor": "rgb",
                "outColorR": "r",
                "outColorG": "g",
                "outColorB": "b",
                "outAlpha": _ALPHA,
                "outTransparency": {
                    "by": "alphaIsLuminance",
                    "when": {"True": {"name": "rgb", "invert": True}},
                    "else": {"name": "a", "invert": True},
                },
            },
            "data": {"by": "colorspace", "when": {"Raw": True}},
        },
        "reverse": {"kind": "invert", "inputs": {"input": "in"}, "outputs": {"output": "out"}},
        "bump2d": {
            "kind": {"by": "bumpInterp", "when": {"1": "normal_map", "2": "normal_map"}, "else": "bump"},
            "inputs": {"bumpValue": "in", "normalCamera": "normal"},
            "outputs": {"outNormal": "out"},
        },
        "aiNormalMap": {"kind": "normal_map", "inputs": {"input": "in"}, "outputs": {"outValue": "out"}},
        "blendColors": {
            "kind": "mix",
            "inputs": {"color1": "a", "color2": "b", "blender": "factor"},
            "outputs": {"output": "out"},
        },
        "multiplyDivide": {
            "kind": {"by": "operation", "when": {"1": "multiply"}},
            "inputs": {"input1": "a", "input2": "b"},
            "outputs": {"output": "out"},
            "values": {"input1": "a", "input2": "b"},
        },
        "aiMultiply": {
            "kind": "multiply",
            "inputs": {"input1": "a", "input2": "b"},
            "outputs": {"outColor": "out"},
            "values": {"input1": "a", "input2": "b"},
        },
        **{
            node_type: {"kind": "pass", "inputs": {taken: "in"}, "outputs": {given: "out" for given in gives}}
            for node_type, (taken, gives) in _PASS_NODES.items()
        },
        **_shader_rows(),
    }

    #: What the table's choices follow and its shaders' values are read from:
    #: the attributes a listing states of a node.
    _ASKED: Tuple[str, ...] = ptk.MaterialWalk.asks(NODE_TABLE)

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
        the ``pbr`` family's vocabulary (``ShaderAttributeMap.value_attrs``): a
        surface shader's and a StingrayPBS's, each where no map drives its
        channel and nothing feeds its attribute.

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
        order = {channel: i for i, channel in enumerate(ShaderAttributeMap.logical_channels())}
        reading["maps"].sort(key=lambda stated: order.get(stated["channel"], len(order)))
        found = ptk.MaterialWalk.images(graph)
        return reading, {stated["channel"]: found[stated["channel"]] for stated in reading["maps"]}

    @classmethod
    def _graph(cls, mat) -> Dict[str, Any]:
        """*mat*'s network in the walk's form (``ptk.MaterialWalk.graph`` over
        ``GraphCollector.outline``, by :attr:`NODE_TABLE`), each image stated
        by its file as a path of this machine; an image node's id is its name."""
        from mayatk.mat_utils.shader_templates.graph_collector import GraphCollector

        mat = str(mat)
        try:
            node_type = cmds.nodeType(mat)
        except RuntimeError:
            return {"nodes": [], "links": []}
        if node_type not in ShaderAttributeMap.SHADER_ATTRS:
            logger.debug(f"Unmapped shader type '{node_type}' on '{mat}', skipping.")
            return {"nodes": [], "links": []}
        document = GraphCollector.outline(GraphCollector.network(mat), values=cls._ASKED)
        cls._state_files(document)
        return ptk.MaterialWalk.graph(document, cls.NODE_TABLE, shader=mat)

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
        one read as data unless its channel is a color.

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
            input cannot make (it binds one whole image); a scale and bias
            that is no inversion.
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

    #: A map's scale and bias as a node here makes them: as it is, or inverted.
    _TURNS = ((1.0, 0.0), (-1.0, 1.0))

    @classmethod
    def builds(cls, node_type: str, stated: Mapping[str, Any]) -> bool:
        """Whether a shader of *node_type* takes *stated* (a
        ``ptk.MaterialReading``'s map) from its image as it is: what
        :meth:`wire` builds there, asked before a shader exists, so a receiver
        knows which maps need nothing prepared.

        False for a channel the type has no input for (an occlusion is
        multiplied into a base color a node can feed), a read no node here
        makes, and a ShaderFX input asked for anything but one whole image.
        """
        read = ptk.MaterialFamilies.read_of(stated)
        turn = (read.get("scale", 1.0), read.get("bias", 0.0))
        channel = str(stated.get("channel"))
        attrs = ShaderAttributeMap.SHADER_ATTRS.get(node_type)

        def slot_of(logical: Optional[str]):
            return getattr(attrs, logical, None) if logical in getattr(attrs, "_fields", ()) else None

        slot = slot_of("normal" if channel == "bump" else channel)  # a height map is the normal input's
        if turn not in cls._TURNS:
            return False
        if channel == "bump" and slot and (node_type, slot[0]) in ShaderAttributeMap.TANGENT_NORMAL_INPUTS:
            return False  # it takes a tangent-space normal, never a height
        if not slot:
            under = slot_of(cls._multiplied_into(channel))
            return bool(under) and not cls._binds_an_image(node_type, under[0])
        if cls._binds_an_image(node_type, slot[0]):
            # An opacity in an image of its own is the cutout graph's input alone.
            alone = channel == "opacity" and read.get("output") != "a"
            return not alone and cls._takes_whole(channel, read.get("output"), turn != cls._TURNS[0])
        return not (channel in ShaderAttributeMap.VECTOR_CHANNELS and (read.get("output") or turn != cls._TURNS[0]))

    @staticmethod
    def _multiplied_into(channel: str) -> Optional[str]:
        """The channel *channel* is multiplied into where a shader has no
        input of its own for it (an occlusion: the base color)."""
        return next((over for over, what in ptk.MaterialWalk.MULTIPLIED.items() if what == channel), None)

    @staticmethod
    def _takes_whole(channel: str, output: Optional[str], inverted: bool) -> bool:
        """Whether a ShaderFX input takes *channel* read so: one whole image as
        it is, the red a scalar's sampler reads of one itself, or the color
        map's alpha for an opacity."""
        if inverted or channel == "bump":
            return False
        taken = {"opacity": "a", "metallic": "r", "roughness": "r", "ambientOcclusion": "r"}
        return output is None or output == taken.get(channel)

    @classmethod
    def shader_for(cls, entry: Mapping[str, Any]) -> str:
        """The shader (``GameShader``'s vocabulary) that holds *entry*, a
        ``ptk.MaterialReading``'s, with each of its images named as it is:
        ``stingray`` where every map is one whole image for an input it has,
        else ``standard_surface``, which reads a packed image by component
        through nodes."""
        inputs = ShaderAttributeMap.SHADER_ATTRS["StingrayPBS"]
        held = all(getattr(inputs, str(m.get("channel")), None) for m in entry.get("maps") or () if m.get("file"))
        return "stingray" if held and ptk.MaterialReading.whole_images(entry) else "standard_surface"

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
        read = ptk.MaterialFamilies.read_of(stated)
        output = read.get("output")
        turn = (read.get("scale", 1.0), read.get("bias", 0.0))
        if turn not in cls._TURNS:
            return f"a scale of {turn[0]:g} with a bias of {turn[1]:g} is no inversion, and no node here builds it"
        inverted = turn != cls._TURNS[0]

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
            file_node = cls._find_or_create_file_node(path, data=True, among=among, reads=True)
            source = cls._source_plug(file_node, output, inverted, "outColor")
            built = ShaderAttributeMap.multiply_into(mat, under_it[0], source)
            return None if built else cls._refused(before, f"'{mat}.{under_it[0]}' did not take it")
        attr, declared = slot
        if channel == "bump" and (node_type, attr) in ShaderAttributeMap.TANGENT_NORMAL_INPUTS:
            return f"this {node_type}'s normal input takes a tangent-space normal, never a height{takers}"

        if cls._binds_an_image(node_type, attr):
            if not cls._takes_whole(channel, output, inverted):
                return f"a {node_type} input takes one whole image as it is{takers}"
            file_node = cls._find_or_create_file_node(path, data=data, among=among, reads=reads)
            if channel == "opacity" and output == "a":
                built = ShaderAttributeMap.select_color_alpha(mat, file_node)
            else:
                built = ShaderAttributeMap.connect_channel(file_node, channel, mat, shader_type=node_type)
            return None if built else cls._refused(before, f"this {node_type} did not take it on '{attr}'{takers}")

        if channel in ShaderAttributeMap.VECTOR_CHANNELS and (output or inverted):
            return "a normal map is read whole, as it is"
        file_node = cls._find_or_create_file_node(path, data=data, among=among, reads=reads)
        if channel in ShaderAttributeMap.VECTOR_CHANNELS:
            built = ShaderAttributeMap._connect_tangent_normal(file_node, mat, attr)
        elif channel == "bump":
            source = cls._source_plug(file_node, output, inverted, "outAlpha")
            built = cls._connect_height(source, mat, attr, over_normal=under)
        else:
            # A slot declared on ``outTransparency`` holds the channel's inverse.
            source = cls._source_plug(file_node, output, inverted != (declared == "outTransparency"), declared)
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
    #: inversion (a bump cleans up after itself).
    _MAP_NODE_TYPES = ("file", "place2dTexture", "reverse")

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

    @staticmethod
    def _source_plug(file_node: str, output: Optional[str], inverted: bool, declared: str) -> str:
        """The plug that carries *file_node*'s image as a map reads it: one
        component (*output*: ``r``, ``g``, ``b`` or ``a``) or, with none, the
        whole image as the slot's *declared* plug takes it (for one declared
        on an alpha plug, its gray value: the node's alpha, read from
        luminance), through a ``reverse`` where *inverted*. Sets the node's
        alpha to the image's own or to its gray value, as the read says."""
        gray = output is None and declared in ShaderAttributeMap.ALPHA_DERIVED_PLUGS
        if gray or output == "a":
            cmds.setAttr(f"{file_node}.alphaIsLuminance", gray)
            if inverted and declared == "outTransparency":
                return f"{file_node}.outTransparency"  # the node's own inverse, a color as the slot is
            plug = f"{file_node}.outAlpha"
        elif output:
            plug = f"{file_node}.outColor{output.upper()}"
        else:
            plug = f"{file_node}.{declared}"
        if not inverted:
            return plug
        whole = plug.endswith(".outColor")
        reverse = cmds.shadingNode("reverse", asUtility=True)
        cmds.connectAttr(plug, f"{reverse}.input" if whole else f"{reverse}.inputX", force=True)
        return f"{reverse}.output" if whole else f"{reverse}.outputX"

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
    def _connect_height(source: str, mat_name: str, attr_name: str, over_normal: bool = False) -> bool:
        """Drive ``mat_name.attr_name`` (a normal input) with *source*, the
        plug of a height map's value: through a ``bump2d`` in bump mode.
        *over_normal*: what drives the input now is the material's normal map,
        which the bump then perturbs (it moves to the bump's
        ``normalCamera``); else the bump replaces it. False, with nothing
        built, where a connection is refused."""
        target = f"{mat_name}.{attr_name}"
        normal = (cmds.listConnections(target, source=True, destination=False, plugs=True) or []) if over_normal else []
        bump = cmds.shadingNode("bump2d", asUtility=True)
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
        tex_path: str, data: bool = False, among: Optional[List[str]] = None, reads: Optional[bool] = None
    ) -> str:
        """Return an existing file node for *tex_path*, or create a new one.

        Searches *among*, or all ``file`` nodes in the scene, first to avoid
        duplicates. *data*: a new node reads the image's values as they are
        (``Raw``), never through the color space Maya's rules give its
        extension (a PNG is sRGB to them, so a roughness map arrived
        gamma-decoded); one that is there keeps its own. *reads*: only one
        that reads the image as data (True) or as color (False) is taken, as
        a map needs that a reading tells by its node being data (an occlusion
        multiplied into the base color).
        """
        import os

        norm = os.path.normpath(tex_path)
        as_data = MatManifest.NODE_TABLE["file"]["data"]["when"]
        for fn in (cmds.ls(type="file") or []) if among is None else among:
            existing = cmds.getAttr(f"{fn}.fileTextureName") or ""
            if os.path.normpath(existing) == norm and reads in (None, cmds.getAttr(f"{fn}.colorSpace") in as_data):
                return fn

        # Create a new file node + place2dTexture
        file_node = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{file_node}.fileTextureName", tex_path, type="string")
        if data:
            try:
                cmds.setAttr(f"{file_node}.ignoreColorSpaceFileRules", True)
                cmds.setAttr(f"{file_node}.colorSpace", "Raw", type="string")
            except (RuntimeError, ValueError):
                pass  # a configuration with no Raw space keeps the rule's

        p2d = cmds.shadingNode("place2dTexture", asUtility=True)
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
