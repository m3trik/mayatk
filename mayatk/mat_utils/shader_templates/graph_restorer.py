# !/usr/bin/python
# coding=utf-8
"""Build a shading network from a ``ptk.MaterialGraph`` document.

:class:`GraphRestorer` is :class:`GraphCollector`'s other half: every node of
the document made again under its own name, the attributes a person added
declared again, its values set, its image bound, and the connections made by
plug name.

Each image takes the fresh file of its map type from the textures given
(``ptk.MaterialGraph.rebind``: two images of one type take two files); an
image whose type no file has is made from the others where a conversion
exists (an ORM from its three maps, pythontk's ``TextureProcessor``); else it takes
the file the document kept. An image bound to a file takes the color space the
document states, or its map type's where it states none, since Maya's own rule
reads every PNG as sRGB.

A template saved before the document had a version (a mapping of
``{{NODE_<type>_<n>}}`` to attributes and connections) is read through
:meth:`GraphRestorer.upgrade`, which states it as a document: one build, both
forms.

Mirror of blendertk's ``GraphRestorer`` (name and job).
"""

import inspect
import logging
import os
import re
from typing import Any, Dict, List, Mapping, Optional

try:
    import maya.cmds as cmds
except ImportError:
    pass
import pythontk as ptk
from pythontk.core_utils.engines.textures.map_factory import ConversionRegistry, TextureProcessor

from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.mat_utils.shader_templates.graph_collector import GraphCollector
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils.attributes._attributes import Attributes

# Default logger for library (non-panel) use. A panel passes its own, so the
# feedback lands in its text widget.
_LOGGER = logging.getLogger("ShaderTemplateManager")


class _GraphRestorerInternal:
    """The writing of plain data back onto Maya's nodes."""

    _NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

    @staticmethod
    def _set(node: str, attr: str, value: Any) -> bool:
        """Set *node*'s *attr*; ``False`` where this node has no such
        attribute or will not take the value."""
        plug = f"{node}.{attr}"
        try:
            if isinstance(value, str):
                cmds.setAttr(plug, value, type="string")
            elif isinstance(value, (list, tuple)):
                flat = value[0] if len(value) == 1 and isinstance(value[0], (list, tuple)) else value
                if len(flat) == 16:
                    cmds.setAttr(plug, *flat, type="matrix")
                else:
                    cmds.setAttr(plug, *flat)
            else:
                cmds.setAttr(plug, value)
            return True
        except (RuntimeError, TypeError, ValueError):
            return False

    @classmethod
    def _node_name(cls, node_id: str) -> Optional[str]:
        """The name a node is made under: its id, without a namespace, where
        that can be a Maya name; else Maya's own."""
        leaf = str(node_id).rsplit(":", 1)[-1]
        return leaf if cls._NAME.match(leaf) else None

    @staticmethod
    def _declare(node: str, custom) -> None:
        """Add the attributes a person had added (``Attributes.Template`` fields)."""
        known = set(inspect.signature(Attributes.Template.__init__).parameters) - {"self"}
        for declared in custom or ():
            if isinstance(declared, Mapping) and declared.get("long_name"):
                Attributes.ensure_attribute(
                    node, Attributes.Template(**{k: v for k, v in declared.items() if k in known})
                )

    @staticmethod
    def _load_stingray_graph(node: str, logger) -> None:
        """Give a new StingrayPBS its graph: its texture slots (``TEX_color_map``
        ...) exist only once ``Standard.sfx`` is loaded, and loading it resets
        every attribute, so it comes before the node's values."""
        try:
            Plugins.load("shaderFXPlugin")
            from mayatk.mat_utils._mat_utils import MatUtils

            graph = MatUtils.resolve_stingray_graph("none")
            if graph:
                cmds.shaderfx(sfxnode=str(node), loadGraph=graph)
        except Exception as e:  # noqa: BLE001 -- the node still stands, without its slots
            logger.warning(f"Failed to load Standard.sfx into StingrayPBS '{node}': {e}")


class GraphRestorer(_GraphRestorerInternal, ptk.TableMixin):
    """Builds a shading network from a ``ptk.MaterialGraph`` document."""

    def __init__(self, logger: Optional[logging.Logger] = None):
        self.logger = logger or _LOGGER

    @staticmethod
    def upgrade(config: Mapping[str, Any]) -> Dict[str, Any]:
        """A template of the older form as a document. Its placeholders stay
        the nodes' ids, so what a build returns is keyed as it always was.

        An image of a known map type keeps no file: the older form sometimes
        held one, a path on the machine that saved it.
        """
        nodes: List[Dict[str, Any]] = []
        links: List[Dict[str, str]] = []
        for placeholder, info in (config or {}).items():
            if not isinstance(info, Mapping):
                continue
            metadata = info.get("metadata") or {}
            values = dict(info.get("attributes") or {})
            entry: Dict[str, Any] = {"id": str(placeholder), "type": info.get("type")}
            image_attr = GraphCollector.IMAGE_ATTRS.get(info.get("type"))
            if image_attr == "fileTextureName":  # the one image node the older form knew
                path = values.pop(image_attr, None)
                image: Dict[str, Any] = {}
                if metadata.get("map_type"):
                    image["map_type"] = metadata["map_type"]
                elif path:
                    image["file"] = path
                entry["image"] = image
            if values:
                entry["values"] = values
            if metadata.get("connected_to_shading_engine"):
                entry["settings"] = {"shading_group": True}
            nodes.append(entry)
            for connection in info.get("connections") or ():
                source, _, output = str(connection.get("source", "")).partition(".")
                target, _, slot = str(connection.get("target", "")).partition(".")
                links.append({"source": source, "output": output, "target": target, "input": slot})
        return {"version": ptk.MaterialGraph.VERSION, "app": GraphCollector.APP, "nodes": nodes, "links": links}

    @classmethod
    def restore(
        cls, document: Mapping[str, Any], name: Optional[str] = None, textures=None, logger=None
    ) -> Dict[str, str]:
        """The network *document* describes, made new.

        Parameters:
            document: A ``ptk.MaterialGraph`` document, or a template of the
                older form.
            name: The surface shader's name (default: the texture set's base
                name where textures are given, else the document's own).
            textures: Files each image is rebound to by map type.
            logger: Where progress and what could not be built are said.

        Returns:
            ``{node id: the node made}``; empty for an empty document.

        Raises:
            ValueError: *document* is not sound (``ptk.MaterialGraph.problems``).
        """
        if "version" not in document:
            document = cls.upgrade(document)
        problems = ptk.MaterialGraph.problems(document)
        if problems:
            raise ValueError("not a graph a network can be built from: " + "; ".join(problems[:6]))
        return cls(logger)._build(document, name, [str(t) for t in textures or () if t])

    def _build(self, document: Mapping[str, Any], name: Optional[str], textures: List[str]) -> Dict[str, str]:
        logger = self.logger
        entries = list(document.get("nodes") or ())
        if not entries:
            logger.warning("Graph configuration is empty. Nothing to restore.")
            return {}
        # ``log_group`` writes past level filtering by design, so the report
        # gates itself: a quiet logger gets no per-node dump.
        report = logger.isEnabledFor(logging.INFO)
        if textures and not any(isinstance(e.get("image"), Mapping) for e in entries):
            logger.warning(
                "Texture paths provided but no file nodes found in template. "
                "The template might be incomplete or saved with an older version."
            )

        # The paths are one set, read together: a set named for a lobe
        # (``Hero_Coat``) rebinds its roughness to the template's Roughness.
        readings = ptk.MapFactory.classify_textures(textures)
        inventory: Dict[str, str] = {}
        resolved: List[str] = []
        for path in textures:
            map_type = readings[path][0]
            if map_type:
                inventory[map_type] = path
                resolved.append(f"{map_type:<24} {os.path.basename(path)}")
            else:
                logger.warning(f"Could not resolve map type for '{os.path.basename(path)}'")
        if report and resolved:
            self.log_group(f"Resolved {len(resolved)} texture(s)", resolved)

        # ONE processor for the build: its conversion cache is its own, so a
        # derived map several images share is made once.
        first = next(iter(inventory.values()), None)
        processor = TextureProcessor(
            inventory=inventory,
            config={},
            # abspath: a bare file name would send a made map to the working folder.
            output_dir=os.path.dirname(os.path.abspath(first)) if first else "",
            base_name=readings[first][1] if first else "generated_map",
            ext=os.path.splitext(first)[1].lstrip(".") if first else "png",
            logger=logger,
            conversion_registry=ConversionRegistry(),
        )
        bound = ptk.MaterialGraph.rebind(document, textures)
        shader_name = name or (readings[textures[0]][1] if textures else None)

        made: Dict[str, str] = {}
        filled: List[str] = []
        for entry in entries:
            node = self._node(entry, shader_name, bound, processor, filled)
            if node:
                made[entry["id"]] = node
            else:
                logger.error(f"Failed to create node: {entry['id']}")
        if report and filled:
            self.log_group(f"Texture slots filled ({len(filled)} of {len(made)} nodes)", filled)

        for link in document.get("links") or ():
            source, target = made.get(link["source"]), made.get(link["target"])
            if not source or not target:
                missing = link["source"] if not source else link["target"]
                logger.warning(
                    f"Node {missing} not found for connection "
                    f"{link['source']}.{link['output']} -> {link['target']}.{link['input']}"
                )
                continue
            try:
                cmds.connectAttr(f"{source}.{link['output']}", f"{target}.{link['input']}", force=True)
            except Exception as e:  # noqa: BLE001 -- one connection never stops the rest
                logger.error(
                    f"Failed to connect {link['source']}.{link['output']} to "
                    f"{link['target']}.{link['input']}: {e}"
                )
        return made

    def _node(self, entry, shader_name, bound, processor, filled) -> Optional[str]:
        """One node of the document, made: its graph (a StingrayPBS), the
        attributes a person added, its values, its image."""
        node_type = entry["type"]
        settings = entry.get("settings") or {}
        surface = GraphCollector._is_surface(node_type)
        node = NodeUtils.create_render_node(
            node_type,
            name=(shader_name if surface else None) or self._node_name(entry["id"]),
            create_shading_group=bool(settings.get("shading_group")),
        )
        if not node:
            return None
        if node_type == "StingrayPBS":
            self._load_stingray_graph(node, self.logger)
        self._declare(node, settings.get("custom"))

        image = entry.get("image") if isinstance(entry.get("image"), Mapping) else None
        fresh = self._fresh_file(entry, image, bound, processor, filled) if image is not None else None
        for attr, value in (entry.get("values") or {}).items():
            if fresh and attr == "uvTilingMode":
                continue  # the fresh file says whether it is one of a tile set
            self._set(node, attr, value)
        if image is not None:
            self._bind(node, GraphCollector.IMAGE_ATTRS.get(node_type, "fileTextureName"), image, fresh)
        return node

    def _fresh_file(self, entry, image, bound, processor, filled) -> Optional[str]:
        """The fresh file an image takes: the one of its map type, in its
        turn; else one made from the others, or a safe substitute."""
        map_type = image.get("map_type")
        if not map_type:
            return None
        path = bound.get(entry["id"])
        if not path:
            path = processor.resolve_map(
                map_type, *ptk.MapFactory.get_map_fallbacks(map_type), allow_conversion=True
            )
            # A conversion can return an image in memory: it is saved beside
            # the source textures under the processor's own naming.
            if path and not isinstance(path, (str, bytes, os.PathLike)):
                try:
                    path = processor.save_map(path, map_type)
                except Exception as e:  # noqa: BLE001
                    self.logger.error(f"Failed to save generated '{map_type}' map: {e}")
                    path = None
        if path:
            filled.append(f"{entry['id']:<24} {map_type} → {os.path.basename(str(path))}")
            return str(path)
        if not image.get("file"):
            self.logger.warning(f"Node '{entry['id']}': Missing texture for '{map_type}'")
        return None

    def _bind(self, node: str, attr: str, image: Mapping[str, Any], fresh: Optional[str]) -> None:
        """Give *node* its image: the fresh file, else the one the document
        kept, then the color space, which Maya's own rule would otherwise
        decide from the file's name."""
        path = fresh or image.get("file")
        if path and ptk.TiledPath.has_token(path) and image.get("tiles"):
            path = ptk.TiledPath.spell(path, image["tiles"][0])  # Maya tiles from one real tile
        if not path:
            return
        if not self._set(node, attr, str(path)):
            self.logger.warning(f"Failed to set {attr} on {node}")
            return
        if fresh and attr == "fileTextureName":
            from mayatk.mat_utils._mat_utils import MatUtils

            MatUtils.apply_uv_tiling([node])
        colorspace = image.get("colorspace")
        if not colorspace and fresh and image.get("map_type"):
            definition = ptk.MapRegistry().get(image["map_type"])
            colorspace = "sRGB" if getattr(definition, "color_space", "") == "sRGB" else "Raw"
        if colorspace and cmds.attributeQuery("colorSpace", node=node, exists=True):
            self._set(node, "colorSpace", colorspace)
