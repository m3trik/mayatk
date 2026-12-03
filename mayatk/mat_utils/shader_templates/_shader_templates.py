# !/usr/bin/python
# coding=utf-8
"""Shader templates: save a shading network as a reusable template, rebuild it.

:class:`ShaderTemplates` is what the Shader Templates panel saves and restores
through (blendertk's mirrors it by name and behavior). A template is a
``ptk.MaterialGraph`` document, the one form both hosts write (YAML here),
captured by
:class:`~mayatk.mat_utils.shader_templates.graph_collector.GraphCollector` and
rebuilt by
:class:`~mayatk.mat_utils.shader_templates.graph_restorer.GraphRestorer`, its
images rebound to fresh textures by map type. The shipped templates and every
template saved before the document had a version are still read
(``GraphRestorer.upgrade``).
"""

import logging
import os
from typing import Any, List, Mapping

import yaml

try:
    import maya.cmds as cmds
except ImportError:
    pass
import pythontk as ptk

# from this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.mat_utils.shader_templates.graph_collector import GraphCollector
from mayatk.mat_utils.shader_templates.graph_restorer import GraphRestorer

# Default logger for library (non-panel) use. The slots pass their own
# LoggingMixin logger in so save/restore feedback lands in the panel's
# text widget: a stdlib logger here would never reach that handler.
_LOGGER = logging.getLogger("ShaderTemplateManager")


class ShaderTemplates:
    """
    Facade class for managing shader templates.
    Provides high-level methods to save and restore shader graphs.

    Templates live in a ``ptk.PresetStore`` (:meth:`store`, as blendertk's
    do): the shipped ones in the package's read-only ``templates/`` folder,
    the user's in the per-user config, where an upgrade cannot remove them.
    """

    #: The shipped, read-only templates (the store's built-in tier).
    BUILTIN_DIR: str = os.path.join(os.path.dirname(__file__), "templates")

    #: The names mayatk ships in :attr:`BUILTIN_DIR`. Any other ``.yaml`` there
    #: was saved into the installed package by an older version, and
    #: :meth:`migrate_package_templates` moves it to the user tier -- so a new
    #: built-in must be added here (a test holds the folder to this list).
    SHIPPED_TEMPLATES = (
        "Godot",
        "PBR Metallic Roughness",
        "Unity HDRP Lit",
        "Unity URP Lit",
        "Unreal Engine ORM",
        "glTF 2.0",
    )

    #: Templates are YAML: the document, as :meth:`save_template` writes it.
    YAML_CODEC = ptk.Codec(
        ext=".yaml",
        load=yaml.safe_load,
        dump=lambda data: yaml.dump(data, default_flow_style=False),
    )

    #: The node types Save Template leaves out of a captured network: the scene
    #: around the material (its shading group, the objects it is on), not the
    #: material. blendertk's twin excludes none (a material's tree holds shader
    #: nodes only).
    EXCLUDE_TYPES: tuple = (
        "shadingEngine",
        "transform",
        "mesh",
        "nurbsCurve",
        "camera",
        "light",
    )

    #: Plug-ins whose node types a template may use (ShaderFX's StingrayPBS,
    #: Arnold's ``ai*`` shaders). :meth:`restore_template` loads them only when a
    #: template names a type Maya does not know yet: mtoa boots the whole Arnold
    #: renderer.
    SHADER_PLUGINS: tuple = ("shaderFXPlugin", "mtoa")

    @classmethod
    def store(cls) -> "ptk.PresetStore":
        """The template store: shipped templates read-only, the user's in
        ``<user config>/mayatk/shader_templates/``. A template an older
        version saved into the package moves there first
        (:meth:`migrate_package_templates`)."""
        store = ptk.PresetStore(
            "shader_templates",
            package="mayatk",
            builtin_dir=cls.BUILTIN_DIR,
            codec=cls.YAML_CODEC,
        )
        cls.migrate_package_templates(store)
        return store

    @classmethod
    def migrate_package_templates(cls, store: "ptk.PresetStore") -> List[str]:
        """Move user templates out of *store*'s built-in folder into its user
        tier: every ``.yaml`` not in :attr:`SHIPPED_TEMPLATES` (one an older
        version saved into the installed package). A name the user tier holds
        already is left where it is. Copies instead when the package folder
        is read-only (the install dir of a system-wide Maya).

        Returns:
            The names moved (or copied).
        """
        import shutil

        package = store.builtin_dir
        if not package or not os.path.isdir(package):
            return []
        moved = []
        for name in sorted(store.list(tier="builtin")):
            if name in cls.SHIPPED_TEMPLATES or store.source(name) == "user":
                continue
            src = str(store.path(name, "builtin"))
            dst = str(store.path(name, "user"))
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    shutil.move(src, dst)
                except PermissionError:
                    shutil.copy2(src, dst)
            except OSError as e:
                _LOGGER.warning(f"Could not move template {src!r} to {dst!r}: {e}")
                continue
            moved.append(name)
        if moved:
            _LOGGER.info(
                f"Moved {len(moved)} saved template(s) to {store.user_dir}: "
                + ", ".join(moved)
            )
        return moved

    @staticmethod
    def suggested_name(nodes) -> str:
        """The name Save Template offers for *nodes*: the first node's leaf name,
        its namespace colons made underscores (a template name is a file name);
        ``""`` for none. Twin of blendertk's, which offers the captured material's.
        """
        nodes = [nodes] if isinstance(nodes, str) else list(nodes or [])
        return CoreUtils.leaf_name(nodes[0]).replace(":", "_") if nodes else ""

    @staticmethod
    def save_template(nodes, file_path, exclude_types=None, logger=None) -> None:
        """Save the network *nodes* end as a template at *file_path*.

        Parameters:
            nodes: Maya nodes (the selection); each is saved with its history.
            file_path: The template file to write: the network's
                ``ptk.MaterialGraph`` document (``GraphCollector.collect``), as
                YAML.
            exclude_types: Node types to leave out
                (:attr:`EXCLUDE_TYPES`: what the panel leaves out).
            logger: Destination for progress and errors (e.g. a panel's
                redirected logger).
        """
        logger = logger or _LOGGER
        network = GraphCollector.network(nodes, exclude_types)
        if not network:
            logger.warning("No nodes selected or provided for template saving.")
            return
        document = GraphCollector.collect(network)
        path = str(file_path)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                yaml.safe_dump(document, handle, default_flow_style=False, sort_keys=False)
        except (OSError, yaml.YAMLError) as e:
            logger.error(f"Failed to save graph to {path}. Error: {e}")
            return
        # The ONE announcement of the save (the panel adds nothing on top):
        # the node count and the path, a link that opens it where the logger
        # renders links (the label truncated, never the href).
        shown = path
        if hasattr(logger, "log_link"):
            shown = logger.log_link(ptk.truncate(path, 60), "open", path=path)
        logger.info(f"Graph information saved to {shown} ({len(document['nodes'])} node(s))")

    @staticmethod
    def load_template(file_path, logger=None) -> dict:
        """The document the template at *file_path* holds, one of the older
        form read as one (``GraphRestorer.upgrade``); ``{}`` for a file that
        cannot be read, said on *logger*."""
        logger = logger or _LOGGER
        try:
            with open(str(file_path), "r", encoding="utf-8") as handle:
                data = yaml.safe_load(handle)
        except (OSError, yaml.YAMLError) as e:
            logger.error(f"Failed to load YAML file: {file_path}. Error: {e}")
            return {}
        if not data:
            return {}
        if not isinstance(data, Mapping):
            logger.error(f"Malformed template (expected a mapping): {file_path}")
            return {}
        return dict(data) if "version" in data else GraphRestorer.upgrade(data)

    @classmethod
    def restore_template(cls, file_path, texture_paths=None, name=None, logger=None):
        """Rebuild the template at *file_path* as a new network.

        Loads the plug-ins its node types need first (:attr:`SHADER_PLUGINS`, only
        for a type Maya lacks, never fatally), then rebuilds the network in ONE
        undo chunk -- a partial failure must not leave half-built nodes needing N
        undos -- and announces the result on *logger*: the node count and the
        surface shader, a link that selects it where the logger renders links
        (as :meth:`save_template` announces a save).

        Parameters:
            file_path: The template file (YAML).
            texture_paths: Texture files to rebind by map type.
            name: The surface shader's name.
            logger: Destination for progress and errors (e.g. a panel's
                redirected logger).

        Returns:
            dict: ``{node id: the node made}``; empty when the file cannot be
            read or is no sound document. A template of the older form keeps
            its placeholders as ids.
        """
        logger = logger or _LOGGER
        document = cls.load_template(file_path, logger=logger)
        if not document:
            logger.warning("Graph configuration is empty. Nothing to restore.")
            return {}
        # Outside the undo chunk: a plug-in load is no undoable edit.
        cls._load_plugins_for(
            {n.get("type") for n in document.get("nodes") or () if isinstance(n, Mapping)}, logger
        )
        try:
            nodes = cls._restore(document, name, list(texture_paths or []), logger)
        except ValueError as e:
            logger.error(f"Malformed template: {file_path}. {e}")
            return {}
        cls._announce_restore(nodes, logger)
        return nodes

    @staticmethod
    @CoreUtils.undoable
    def _restore(document: Mapping[str, Any], name, textures, logger) -> dict:
        """Rebuild *document*'s network as one undo chunk."""
        return GraphRestorer.restore(document, name=name, textures=textures, logger=logger)

    @classmethod
    def _load_plugins_for(cls, node_types, logger) -> None:
        """Load :attr:`SHADER_PLUGINS` when *node_types* names a type Maya does
        not know yet. A plug-in that fails to load is logged, never raised: a
        template that doesn't use its types still restores, and one that does
        reports the nodes it cannot make."""
        wanted = {t for t in node_types or () if t}
        if not wanted or wanted <= set(cmds.allNodeTypes() or []):
            return
        for plugin in cls.SHADER_PLUGINS:
            try:
                Plugins.load(plugin)
            except Plugins.LoadError as e:
                logger.debug(str(e))

    @staticmethod
    def _announce_restore(nodes: dict, logger) -> None:
        """The ONE announcement of a restore: the node count and the surface
        shader, as a link that selects it on a logger that renders links. A
        quiet logger (below INFO) gets nothing."""
        if not logger.isEnabledFor(logging.INFO):
            return
        shader = None
        for node in nodes.values():
            # Never let the summary raise: nodeType() throws on a name the
            # restore renamed or failed to create.
            try:
                if node and cmds.objExists(node):
                    classes = cmds.getClassification(cmds.nodeType(node)) or []
                    if any("shader/surface" in c for c in classes):
                        shader = node
                        break
            except Exception:  # noqa: BLE001 - a cosmetic lookup only
                continue
        lines = [f"Nodes created : {len(nodes)}"]
        if shader:
            label = CoreUtils.short_name(shader)
            if hasattr(logger, "log_link"):
                label = logger.log_link(label, "select", node=str(shader))
            lines.append(f"Shader        : {label}")
        if hasattr(logger, "log_box"):
            logger.log_box("NETWORK CREATED", lines, level="SUCCESS")
        else:
            logger.info(
                "Network created: "
                + "; ".join(" ".join(line.split()) for line in lines)
            )
