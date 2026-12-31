# !/usr/bin/python
# coding=utf-8
"""Capture a shading network as a ``ptk.MaterialGraph`` document.

:class:`GraphCollector` reads what Maya's own nodes hold, with no list of node
types or attributes to keep: every attribute a node carries off its default
(``Attributes.get_attributes``), every string it holds, the attributes a
person added (each with its declaration, so a rebuild can add it again), each
image by its map type, its color space and its tiles, and every connection
between the nodes by plug name (a plug that is one component of another, a
color's red, says which: ``output_of``, ``input_of``). A node's id is its name.

A reader of a network that rebuilds nothing takes its outline instead
(:meth:`GraphCollector.outline`): the same document, less every value it did
not ask for.

What a document does not carry: an attribute another node drives (the
connection is kept instead), a message attribute, a node's outputs, what Maya
itself would not save with the scene (an attribute that is not storable) or
keeps hidden as its own working state (the sample a bump node last read), and
where a node sits in the Hypershade (Maya keeps that in the editor, not the
node).

Mirror of blendertk's ``GraphCollector`` (name and job); the document is the
one form both write (``ptk.MaterialGraph``).
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    pass
import pythontk as ptk

from mayatk.node_utils.attributes._attributes import Attributes


class _GraphCollectorInternal:
    """The reading of Maya's own nodes, kept apart from the document."""

    #: The node types that read an image, and the attribute holding its file.
    IMAGE_ATTRS = {"file": "fileTextureName", "aiImage": "filename"}

    #: String attributes that are Maya's own bookkeeping, never a setting: a
    #: node's bin, and the scene's color management as each file node caches
    #: it. ``colorSpace`` is stated with the image.
    STRING_SKIP = frozenset(
        {
            "binMembership",
            "fileTextureNamePattern",
            "workingSpace",
            "viewNameStr",
            "colorManagementConfigFilePath",
            "colorSpace",
        }
    )

    #: Node types whose dynamic attributes are their own graph's (a ShaderFX
    #: graph makes its texture slots), never ones a person added.
    GENERATED_ATTR_TYPES = frozenset({"StingrayPBS", "ShaderfxShader"})

    #: The attribute types whose children are the components of one value
    #: (a color's red, a vector's X).
    COMPONENT_TYPES = frozenset({"float3", "double3"})

    _INDEX = re.compile(r"\[\d+\]")
    _UV_TILE = re.compile(r"u(\d+)_v(\d+)\Z", re.IGNORECASE)

    @classmethod
    def _leaf(cls, attr: str) -> str:
        """The attribute an element plug names (``colorEntryList[2].colorR`` -> ``colorR``)."""
        return cls._INDEX.sub("", attr).rsplit(".", 1)[-1]

    @staticmethod
    def _plain(value: Any) -> Any:
        """*value* as plain data (``getAttr`` returns a compound as a list of one tuple)."""
        if isinstance(value, (list, tuple)):
            return [_GraphCollectorInternal._plain(v) for v in value]
        return value

    @classmethod
    def _values(cls, node: str, image_attr: Optional[str]) -> Dict[str, Any]:
        """Each attribute of *node* a rebuild sets: the scalars off their
        defaults and the strings it holds, less what another node drives, a
        message, an output, and the image's own file."""
        values: Dict[str, Any] = dict(Attributes.get_attributes(node, exc_defaults=True))
        for attr in cmds.listAttr(node, hasData=True, settable=True, multi=True) or []:
            if attr in values or attr == image_attr or cls._leaf(attr) in cls.STRING_SKIP:
                continue
            try:
                if cmds.getAttr(f"{node}.{attr}", type=True) != "string":
                    continue
                text = cmds.getAttr(f"{node}.{attr}")
            except (RuntimeError, ValueError):
                continue
            if text:
                values[attr] = text
        incoming = cmds.listConnections(node, source=True, destination=False, connections=True, plugs=True) or []
        driven = {plug.partition(".")[2] for plug in incoming[0::2]}
        added = set(cmds.listAttr(node, userDefined=True) or [])
        kept: Dict[str, Any] = {}
        for attr, value in values.items():
            if value is None or attr == image_attr or cls._is_driven(node, attr, driven):
                continue
            leaf = cls._leaf(attr)
            try:
                if cmds.getAttr(f"{node}.{attr}", type=True) == "message":
                    continue
                if not cmds.attributeQuery(leaf, node=node, writable=True):
                    continue
                if not cmds.attributeQuery(leaf, node=node, storable=True):
                    continue
                if leaf not in added and cmds.attributeQuery(leaf, node=node, hidden=True):
                    continue
            except (RuntimeError, ValueError):
                pass
            kept[attr] = cls._plain(value)
        return kept

    @classmethod
    def _is_driven(cls, node: str, attr: str, driven) -> bool:
        """Does another node drive *attr*: itself, or the compound it is a
        child of (``baseColorR`` under a connected ``baseColor``)?"""
        if attr in driven:
            return True
        head, _, last = attr.rpartition(".")
        parent = cls._INDEX.sub("", last)
        for _ in range(4):
            try:
                parent = (cmds.attributeQuery(parent, node=node, listParent=True) or [None])[0]
            except (RuntimeError, ValueError):
                return False
            if not parent:
                return False
            if (f"{head}.{parent}" if head else parent) in driven:
                return True
        return False

    @classmethod
    def _component(cls, node: str, node_type: str, attr: str, known: Dict[Tuple[str, str], Any]) -> Optional[List[Any]]:
        """``[the plug, which component]`` where *attr* is one component of a
        three-part plug of *node* (``outColorG`` is ``["outColor", 1]``), else
        None. *known* keeps each answer by node type and attribute."""
        head, _, last = attr.rpartition(".")
        leaf = cls._INDEX.sub("", last)
        key = (node_type, leaf)
        if key not in known:
            found = None
            try:
                parent = (cmds.attributeQuery(leaf, node=node, listParent=True) or [None])[0]
                if parent and cmds.attributeQuery(parent, node=node, attributeType=True) in cls.COMPONENT_TYPES:
                    children = cmds.attributeQuery(parent, node=node, listChildren=True) or []
                    found = (parent, children.index(leaf))
            except (RuntimeError, ValueError):
                found = None
            known[key] = found
        if known[key] is None:
            return None
        parent, index = known[key]
        return [f"{head}.{parent}" if head else parent, index]

    @classmethod
    def _links(cls, name: str, types: Dict[str, str], known: Dict[Tuple[str, str], Any]) -> List[Dict[str, Any]]:
        """Each connection from *name* into a node of *types* (the network's
        nodes, by name), by plug name; an end that is one component of a plug
        says which (:meth:`_component`)."""
        pairs = (
            cmds.listConnections(
                name, connections=True, plugs=True, source=False, destination=True, skipConversionNodes=True
            )
            or []
        )
        links: List[Dict[str, Any]] = []
        for source, target in zip(pairs[0::2], pairs[1::2]):
            target_node, _, target_attr = target.partition(".")
            if target_node not in types:
                continue
            link: Dict[str, Any] = {
                "source": name,
                "output": source.partition(".")[2],
                "target": target_node,
                "input": target_attr,
            }
            for key, node, attr in (("output_of", name, link["output"]), ("input_of", target_node, target_attr)):
                part = cls._component(node, types[node], attr, known)
                if part:
                    link[key] = part
            links.append(link)
        return links

    @classmethod
    def _custom(cls, node: str) -> List[Dict[str, Any]]:
        """The attributes a person added to *node*, each as its declaration:
        the fields of ``Attributes.Template``, which a rebuild adds it by
        (``Attributes.ensure_attribute``). Its value is among the node's values."""
        found: List[Dict[str, Any]] = []
        if cmds.nodeType(node) in cls.GENERATED_ATTR_TYPES:
            return found
        for attr in cmds.listAttr(node, userDefined=True) or []:
            if cmds.attributeQuery(attr, node=node, listParent=True):
                continue  # a compound's child comes with it
            plug = f"{node}.{attr}"
            kind = cmds.addAttr(plug, query=True, attributeType=True)
            if kind == "typed":
                kind = (cmds.addAttr(plug, query=True, dataType=True) or ["string"])[0]
            if kind == "message":
                continue
            declared: Dict[str, Any] = {
                "long_name": attr,
                "attribute_type": kind,
                "keyable": bool(cmds.getAttr(plug, keyable=True)),
            }
            scalar = kind not in Attributes._DATA_TYPES and kind not in Attributes._COMPOUND_TYPES
            if kind == "enum":
                names = (cmds.attributeQuery(attr, node=node, listEnum=True) or [""])[0]
                declared["enum_names"] = names.split(":")
            elif scalar and kind != "bool":
                if cmds.attributeQuery(attr, node=node, minExists=True):
                    declared["min_value"] = cmds.attributeQuery(attr, node=node, minimum=True)[0]
                if cmds.attributeQuery(attr, node=node, maxExists=True):
                    declared["max_value"] = cmds.attributeQuery(attr, node=node, maximum=True)[0]
            if scalar:
                default = cmds.attributeQuery(attr, node=node, listDefault=True)
                if default:
                    declared["default_value"] = default[0]
            if cmds.addAttr(plug, query=True, usedAsColor=True):
                declared["used_as_color"] = True
            found.append(declared)
        return found

    @classmethod
    def _tile_number(cls, path: str) -> Optional[int]:
        """The UDIM number of the tile *path* is (``u2_v1`` is 1002)."""
        spelled = ptk.MapFactory.get_tile_token(path).lstrip("._")
        if spelled.isdigit():
            return int(spelled)
        match = cls._UV_TILE.match(spelled)
        if match is None:
            return None
        u, v = int(match.group(1)), int(match.group(2))
        return 1001 + (u - 1) + (v - 1) * 10

    @classmethod
    def _image(cls, node: str, attr: str, map_types: Dict[str, Optional[str]], files: bool) -> Dict[str, Any]:
        """The image *node* reads. Its file is kept when *files* asks, and for
        an image of no map type: a fixed resource every machine has (the
        environment maps a StingrayPBS reads), which no fresh texture set
        would bring."""
        path = cmds.getAttr(f"{node}.{attr}") or ""
        entry: Dict[str, Any] = {}
        map_type = map_types.get(path)
        if map_type:
            entry["map_type"] = map_type
        if cmds.attributeQuery("colorSpace", node=node, exists=True):
            colorspace = cmds.getAttr(f"{node}.colorSpace")
            if colorspace:
                entry["colorspace"] = colorspace
        tiled = cmds.attributeQuery("uvTilingMode", node=node, exists=True) and bool(
            cmds.getAttr(f"{node}.uvTilingMode")
        )
        if tiled:
            numbers = [n for n in map(cls._tile_number, ptk.MapFactory.get_tile_paths(path)) if n]
            if numbers:
                entry["tiles"] = numbers
            pattern = cmds.getAttr(f"{node}.computedFileTextureNamePattern") or ""
            if ptk.TiledPath.has_token(pattern):
                path = pattern
        if path and (files or not map_type):
            entry["file"] = path.replace("\\", "/")
        return entry


class GraphCollector(_GraphCollectorInternal):
    """Captures a shading network as a ``ptk.MaterialGraph`` document."""

    #: The word the document carries for whose node types these are.
    APP = "maya"

    @staticmethod
    def network(nodes, exclude_types=None) -> List[str]:
        """The nodes of the network *nodes* end: each with its history, less
        the node types named (the scene around a material: its shading group,
        the objects it is on)."""
        nodes = [str(n) for n in ptk.make_iterable(nodes) if n]
        if not nodes:
            return []
        excluded = {t.lower() for t in ptk.make_iterable(exclude_types) if t}
        found = cmds.listHistory(nodes) or []
        return [n for n in dict.fromkeys(found) if cmds.nodeType(n).lower() not in excluded]

    @classmethod
    def collect(cls, nodes, files: bool = False) -> Dict[str, Any]:
        """The document of the network *nodes* are; ``{}`` for none.

        Parameters:
            nodes: The network's nodes (:meth:`network` gathers them from a
                selection). Connections to a node outside them are left out.
            files: Keep each image's file. Off, an image of a known map type
                is stated by that type alone, which is what a template rebinds
                a fresh file by; on, the network rebuilds on the same files.
        """
        names = list(dict.fromkeys(str(n) for n in ptk.make_iterable(nodes) if n))
        if not names:
            return {}
        types = {name: cmds.nodeType(name) for name in names}
        known: Dict[Tuple[str, str], Any] = {}
        paths = [
            cmds.getAttr(f"{name}.{cls.IMAGE_ATTRS[types[name]]}") or ""
            for name in names
            if types[name] in cls.IMAGE_ATTRS
        ]
        # The network's textures are one set, read together (a set named for a
        # lobe, ``Hero_Coat``, states its roughness as Roughness): the reading
        # a rebuild gives the files it rebinds by type.
        map_types = ptk.MapFactory.resolve_map_types([p for p in dict.fromkeys(paths) if p])

        document: Dict[str, Any] = {"version": ptk.MaterialGraph.VERSION, "app": cls.APP}
        surface = next((n for n in names if cls._is_surface(types[n])), names[0])
        document["name"] = surface
        entries: List[Dict[str, Any]] = []
        links: List[Dict[str, str]] = []
        for name in names:
            image_attr = cls.IMAGE_ATTRS.get(types[name])
            entry: Dict[str, Any] = {"id": name, "type": types[name]}
            values = cls._values(name, image_attr)
            if values:
                entry["values"] = values
            settings: Dict[str, Any] = {}
            if any(cmds.nodeType(c) == "shadingEngine" for c in cmds.listConnections(name) or []):
                settings["shading_group"] = True
            custom = cls._custom(name)
            if custom:
                settings["custom"] = custom
            if settings:
                entry["settings"] = settings
            if image_attr:
                entry["image"] = cls._image(name, image_attr, map_types, files)
            entries.append(entry)
            links.extend(cls._links(name, types, known))
        document["nodes"] = entries
        document["links"] = links
        return document

    @classmethod
    def outline(cls, nodes, values: Iterable[str] = ()) -> Dict[str, Any]:
        """The network *nodes* are, as a reader walks it; ``{}`` for none.

        The document :meth:`collect` writes, less what only a rebuild needs: a
        node states the *values* named alone, no setting and no attribute a
        person added, and an image states its file. Reading every value of
        every node is nearly all of a capture's cost (measured on a material
        of thirteen nodes: 286 ms captured, 7 ms outlined), which a reader of
        each material of a scene cannot pay.

        Parameters:
            nodes: The network's nodes (:meth:`network` gathers them).
                Connections to a node outside them are left out.
            values: The attributes to state, where a node has them: what the
                reader's table follows (``ptk.MaterialWalk.asks``).
        """
        names = list(dict.fromkeys(str(n) for n in ptk.make_iterable(nodes) if n))
        if not names:
            return {}
        asked = tuple(values)
        types = {name: cmds.nodeType(name) for name in names}
        known: Dict[Tuple[str, str], Any] = {}
        entries: List[Dict[str, Any]] = []
        links: List[Dict[str, Any]] = []
        for name in names:
            entry: Dict[str, Any] = {"id": name, "type": types[name]}
            held = {
                attr: cls._plain(cmds.getAttr(f"{name}.{attr}"))
                for attr in asked
                if cmds.objExists(f"{name}.{attr}")  # not a part of a list's entries: a ramp's color
            }
            if held:
                entry["values"] = held
            image_attr = cls.IMAGE_ATTRS.get(types[name])
            if image_attr:
                entry["image"] = cls._image(name, image_attr, {}, True)
            entries.append(entry)
            links.extend(cls._links(name, types, known))
        surface = next((n for n in names if cls._is_surface(types[n])), names[0])
        return {
            "version": ptk.MaterialGraph.VERSION,
            "app": cls.APP,
            "name": surface,
            "nodes": entries,
            "links": links,
        }

    @staticmethod
    def _is_surface(node_type: str) -> bool:
        return any("shader/surface" in c for c in cmds.getClassification(node_type) or [])
