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
from typing import Dict, List, Any, Optional, Tuple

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


def _shader_rows() -> Dict[str, Dict[str, Any]]:
    """Each shader type ``ShaderAttributeMap`` declares, as a row of the walk's
    table: its slots by logical channel (the alternates a node may carry
    instead too), a slot declared on ``outTransparency`` as the inverse of the
    opacity it holds, and the scalars it reads a plain map of from the red."""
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
        rows[node_type] = {"kind": "shader", "inputs": inputs, "plain": plain}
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
    #: a ``multiplyDivide`` that multiplies, and a ``blendColors``, is its one
    #: image's map; a shader reads a plain scalar map from its red.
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
            "kind": {"by": "operation", "when": {"1": "mix"}},
            "inputs": {"input1": "a", "input2": "b"},
            "outputs": {"output": "out"},
        },
        **{
            node_type: {"kind": "pass", "inputs": {taken: "in"}, "outputs": {given: "out" for given in gives}}
            for node_type, (taken, gives) in _PASS_NODES.items()
        },
        **_shader_rows(),
    }

    #: What the table's choices follow: the values a listing states of a node.
    _ASKED: Tuple[str, ...] = ptk.MaterialWalk.asks(NODE_TABLE)

    @classmethod
    def build(cls, objects: List) -> Dict[str, Any]:
        """Build a manifest from the materials assigned to *objects*.

        Parameters:
            objects: Maya transform/shape nodes (strings or nodes).

        Returns:
            Manifest dict ready for serialisation.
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

        The one read of a Maya material (``ptk.MaterialWalk`` over its network
        as data): through a correction, a component plug (a packed map's
        green), a ``reverse``, a ``bump2d`` (a tangent normal map, or a height
        map: the ``bump`` channel, never the normal), a multiply or a blend
        one image feeds. A scalar read from an image's red is its plain map,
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
        data: Dict[str, str] = {}
        for field, file_node in cls._channel_file_nodes(mat_name).items():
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

        try:
            node_type = cmds.nodeType(mat_name)
        except RuntimeError:
            return 0

        if node_type not in ShaderAttributeMap.SHADER_ATTRS:
            return 0

        restored = 0

        # Opacity last, whatever the producer's key order: on a StingrayPBS it
        # can resolve to the colour map's alpha (``select_color_alpha``), which
        # is recognisable only once that file drives ``TEX_color_map``. Listed
        # first, it was refused on the uniform and the cutout rendered opaque.
        # The bump after the normal map, likewise: it goes over the one this
        # restore built (``under``), which it then perturbs.
        ordered = sorted(mat_data.items(), key=lambda item: (item[0] == "opacity", item[0] == "bump"))
        under = False
        for field, tex_path in ordered:
            # A height map is the normal input's, through a bump node.
            logical = "normal" if field == "bump" else field
            # None for an unknown key, an undeclared slot, or one this node lacks.
            slot_def = ShaderAttributeMap.resolve_live_slot(mat_name, logical, node_type)
            if not slot_def:
                continue

            attr_name, _ = slot_def
            full_attr = f"{mat_name}.{attr_name}"

            # Find an existing file node that points to this path, or create one.
            file_node = cls._find_or_create_file_node(tex_path)
            if not file_node:
                continue

            if field == "bump":
                if cls._connect_height(file_node, mat_name, attr_name, over_normal=under):
                    restored += 1
                continue

            # ShaderAttributeMap owns the plug mechanics (arity broadcast,
            # alpha-source prep, the slot's ShaderFX ``use_*`` toggle) -- this
            # used to retry a failed connection on "outColor", which swapped the
            # SOURCE data to make the types line up and so wired a texture's RGB
            # into opacity (color drove transparency on every rescued cutout
            # material).
            if not ShaderAttributeMap.connect_channel(
                file_node, field, mat_name, shader_type=node_type
            ):
                logger.debug(
                    f"Could not reconnect {file_node} -> {full_attr} ({field})"
                )
                continue
            restored += 1
            under = under or field == "normal"

        if restored:
            logger.info(
                f"Restored {restored} texture slot(s) on '{mat_name}' from manifest."
            )
        return restored

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _connect_height(file_node: str, mat_name: str, attr_name: str, over_normal: bool = False) -> bool:
        """Drive ``mat_name.attr_name`` (a normal input) with *file_node* as a
        height map: through a ``bump2d`` in bump mode, fed the image's gray
        value as Maya's own bump setup feeds it. *over_normal*: what drives
        the input now is the material's normal map, which the bump then
        perturbs (it moves to the bump's ``normalCamera``); else the bump
        replaces it. False, with nothing built, on a ShaderFX sampler slot
        (it binds a file alone)."""
        if attr_name.startswith("TEX_"):
            return False
        ShaderAttributeMap._prepare_alpha_source(file_node)
        target = f"{mat_name}.{attr_name}"
        normal = (cmds.listConnections(target, source=True, destination=False, plugs=True) or []) if over_normal else []
        bump = cmds.shadingNode("bump2d", asUtility=True)
        try:
            cmds.connectAttr(f"{file_node}.outAlpha", f"{bump}.bumpValue", force=True)
            if normal:
                cmds.connectAttr(normal[0], f"{bump}.normalCamera", force=True)
            cmds.connectAttr(f"{bump}.outNormal", target, force=True)
        except RuntimeError:
            cmds.delete(bump)
            return False
        return True

    @staticmethod
    def _find_or_create_file_node(tex_path: str) -> Optional[str]:
        """Return an existing file node for *tex_path*, or create a new one.

        Searches all ``file`` nodes in the scene first to avoid duplicates.
        """
        import os

        norm = os.path.normpath(tex_path)
        for fn in cmds.ls(type="file") or []:
            existing = cmds.getAttr(f"{fn}.fileTextureName") or ""
            if os.path.normpath(existing) == norm:
                return fn

        # Create a new file node + place2dTexture
        file_node = cmds.shadingNode("file", asTexture=True, isColorManaged=True)
        cmds.setAttr(f"{file_node}.fileTextureName", tex_path, type="string")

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
