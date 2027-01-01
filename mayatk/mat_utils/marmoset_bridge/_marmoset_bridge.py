# !/usr/bin/python
# coding=utf-8
"""Maya-side glue for the Marmoset Toolbag engine.

:class:`MarmosetBridge` is the Maya half of the split: a
:class:`pythontk.HandoffBridge` that exports the current selection to FBX with a
:class:`MatManifest` material sidecar, and whose **deliverer** is the
DCC-agnostic :class:`._marmoset_engine.MarmosetEngine` (a
:class:`pythontk.Deliverer`) that renders the Toolbag template and launches /
round-trips Toolbag. It runs any Toolbag script alike; what a bake adds is the
tool its script names (:class:`.marmoset_bake.MarmosetBake`).

Everything Marmoset-specific but DCC-agnostic (Toolbag discovery/launch,
log handling, template rendering, the in-Toolbag helpers, the RPC client)
is bundled alongside this module in the ``marmoset_bridge`` subpackage:
the Toolbag SDK glue is not a generic pythontk utility, so it lives with
its consumer (mirroring ``substance_bridge``). This module owns only what
genuinely needs Maya. extapps' ``marmoset_scripts`` keeps its own copy of the
same engine (for its standalone Marmoset Scripts panel), since it cannot
import mayatk.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from maya import cmds
except ImportError:
    pass

import pythontk as ptk

# DCC-agnostic engine (bundled in this subpackage) + the names the tests
# import from this module.
from mayatk.mat_utils.marmoset_bridge._marmoset_engine import MarmosetEngine, ROUND_TRIP
from mayatk.mat_utils.marmoset_bridge._marmoset_engine import APP
from mayatk.mat_utils.marmoset_bridge.marmoset_rpc.installer import PLUGIN_SPEC as _RPC_PLUGIN

# Re-exported so the tests can ``from ._marmoset_bridge import SEND_TO, _TEMPLATE_DIR``.
from mayatk.mat_utils.marmoset_bridge._marmoset_engine import (  # noqa: F401
    SEND_TO,
    _TEMPLATE_DIR,
)

from mayatk.node_utils.data_nodes import DataNodes
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.env_utils.usd import UsdUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.mat_utils.mat_manifest import MatManifest

logger = logging.getLogger(__name__)

# FBX options tuned for Marmoset Toolbag, in the axis and unit Painter's file
# has: one scene reaches both bakers alike.
_DEFAULT_FBX_OPTIONS: Dict[str, Any] = {
    "FBXExportSmoothingGroups": True,
    "FBXExportTangents": True,
    "FBXExportTriangulate": False,
    "FBXExportEmbeddedTextures": False,
    "FBXExportSkins": False,
    "FBXExportCameras": False,
    "FBXExportLights": False,
    "FBXExportAnimationOnly": False,
    "FBXExportBakeComplexAnimation": False,
    **FbxUtils.AXIS_UNIT_OPTIONS,
}

# USD options tuned for Marmoset Toolbag (the USD carrier): the shared interchange
# set (UsdPreviewSurface is all Toolbag reads; textures referenced in place --
# Toolbag re-reads the manifest's originals anyway), geometry only like the FBX set.
_DEFAULT_USD_OPTIONS: Dict[str, Any] = dict(
    UsdUtils.INTERCHANGE_EXPORT_OPTIONS,
    exportBlendShapes=False,
    exportSkels="none",
    exportSkin="none",
)


class MarmosetBridge(ptk.HandoffBridge):
    """Export the Maya selection to Marmoset Toolbag with templated automation.

    A :class:`pythontk.HandoffBridge` that exports the selection with a
    :class:`MatManifest` sidecar (:meth:`model_payload`), and whose
    deliverer is the DCC-agnostic :class:`MarmosetEngine` (renders the Toolbag
    template + launches / round-trips). A script that needs more of the scene, as
    the bake does, names its tool (:attr:`TOOLS`). The public ``send()`` is the shared
    skeleton; its app-specific knobs (``output_dir`` / ``output_name`` /
    ``toolbag_exe`` / ``fbx_options`` / ``preset_file``) ride as keyword extras.

    Usage::

        MarmosetBridge().send(template="bake", mode="round_trip")
        MarmosetBridge().send(template="lookdev")  # mode defaults to send_to
    """

    #: The tools a script may name in its header (``# Tool:``), a person's own too:
    #: each shapes what its script is sent and takes what comes back
    #: (:class:`pythontk.ScriptTool`).
    TOOLS = {"bake": "mayatk.mat_utils.marmoset_bridge.marmoset_bake:MarmosetBake"}

    #: The plugin in Toolbag (``pythontk.RpcPluginSpec``): a panel over this
    #: bridge offers *Install in Toolbag* / *Uninstall from Toolbag* for it.
    RPC_PLUGIN = _RPC_PLUGIN

    #: Executable discovery for this bridge's target app (:class:`pythontk.AppSpec`),
    #: re-exposed from the engine module so callers reach it through the class
    #: namespace: a panel's ``*_init`` gates its launch button on
    #: ``<Bridge>.APP.available`` and shows ``APP.not_found_message`` when unmet.
    APP = APP

    #: Namespace for this bridge's temp payload + run scratch
    #: (``<temp>/maya_marmoset_bridge_*``), and the scope its stale-leftover
    #: sweep runs over.
    payload_prefix = "maya_marmoset_bridge"

    #: A ROUNDTRIP consumes what it stages: Toolbag runs BLOCKING and its only
    #: durable output -- the maps -- is relocated into the project's texture
    #: folder, so the FBX hand-off, the manifest, the rendered script, the
    #: saved ``.tbscene`` and the unpacked bake inputs are all intermediates of
    #: the run itself and go to a scratch dir it then removes. A ``send_to``
    #: launches a DETACHED Toolbag that reads those files after we return, so
    #: no delete is safe there. Panel-side twin: ``TRANSIENT_OUTPUT_MODES``.
    scoped_scratch_modes = (ROUND_TRIP,)

    def __init__(self, toolbag_path: Optional[str] = None):
        super().__init__()
        # The Toolbag-side launch/roundtrip Strategy (also usable standalone).
        self.deliverer = MarmosetEngine(toolbag_path)
        # The panel redirects only the bridge's logger (`ParamPanelSlots`); route
        # the engine's delivery-phase output (Toolbag launch, output links,
        # roundtrip results) through the SAME logger so it reaches the log panel.
        # `LoggingMixin.logger` is a non-data ClassProperty, so this instance
        # attribute shadows it for this engine only (standalone engines keep
        # their own logger).
        self.deliverer.logger = self.logger

    # Back-compat: expose the engine's resolved Toolbag path on the bridge.
    @property
    def toolbag_path(self) -> Optional[str]:
        return self.deliverer.toolbag_path

    @toolbag_path.setter
    def toolbag_path(self, value: Optional[str]) -> None:
        self.deliverer.toolbag_path = value

    def _tool(self, request) -> ptk.ScriptTool:
        """The tool of :attr:`TOOLS` the script names (:meth:`MarmosetEngine.tool_name`)."""
        name = MarmosetEngine.tool_name(request.template)
        return ptk.ScriptTools.made(self.TOOLS, name, self, script=request.template)

    # Both carriers: Toolbag imports USD (UsdPreviewSurface) beside FBX. Flat is
    # fine here -- a bake wants every instance's own textures anyway, and nothing
    # comes back as geometry.
    carriers = ("fbx", "usd")
    usd_flattens_instances = True

    #: The bundled ``templates/`` folder: what a panel lists and describes.
    TEMPLATE_DIR = _TEMPLATE_DIR

    @classmethod
    def params_registry(cls):
        """The panel's parameter registry (``parameters.Parameters``, a
        ``uitk.bridge.ParamRegistry``): what tentacle's Marmoset Bridge builds its
        rows from, and :meth:`params_defaults` reads. Imported on use: the
        registry is uitk's, and the engine surface imports without it."""
        from . import parameters as _params

        return _params.Parameters

    @staticmethod
    def list_template_modes() -> List[Tuple[str, str]]:
        """``[(template, mode), ...]`` for every bundled template, off the class
        as a panel reads it (:meth:`MarmosetEngine.list_template_modes`)."""
        return MarmosetEngine.list_template_modes()

    @staticmethod
    def template_dirs() -> Tuple[Path, ...]:
        """Where a template name resolves, the person's own scripts first
        (:meth:`MarmosetEngine.template_dirs`): the folders a panel reads."""
        return MarmosetEngine.template_dirs()

    def params_defaults(self) -> Dict[str, Any]:
        return self.params_registry().defaults()

    def _model_writers(
        self,
    ) -> Dict[str, Callable[[str, List[str], ptk.HandoffRequest], None]]:
        """``{carrier: writer(path, objects, request)}`` -- one table for the model
        and any a tool writes beside it, so both always share a format."""
        return {"fbx": self._export_model_fbx, "usd": self._export_model_usd}

    def _export_model(
        self, path: str, objects: List[str], request: ptk.HandoffRequest
    ) -> None:
        """Write *objects* to *path* in the carrier its extension names."""
        self._model_writers()[self.carrier_of(path)](path, objects, request)

    def _export_model_fbx(
        self, path: str, objects: List[str], request: ptk.HandoffRequest
    ) -> None:
        """The Toolbag-tuned flag set, plus the caller's ``fbx_options`` / ``preset_file``,
        over the plug-in's factory options: what the set leaves unpinned
        (instancing, Smooth Mesh) was the session's last export's."""
        options = dict(_DEFAULT_FBX_OPTIONS)
        options.update(request.get("fbx_options") or {})
        FbxUtils.export(
            file_path=path,
            objects=objects,
            preset_file=request.get("preset_file"),
            options=options,
            selection_only=True,
            reset=True,
        )

    def _export_model_usd(
        self, path: str, objects: List[str], request: ptk.HandoffRequest
    ) -> None:
        """The Toolbag USD set plus the ``usd_options`` extra -- flat, with a
        warning when the set holds instances (each bakes as its own mesh)."""
        # descendants=True: a hand-off ships the subtree, so scanning only the
        # handed-in roots is blind to a selected GROUP of instances.
        instanced = set(
            NodeUtils.get_instanced_shapes([str(o) for o in objects], descendants=True)
            or []
        )
        if instanced:
            # instance PATHS, not distinct shapes -- one path per instance.
            self.logger.warning(
                f"USD carrier: {len(instanced)} instance(s) of shared shape(s) are "
                "flattened for this hand-off (each instance bakes as its own mesh)."
            )
        options = dict(_DEFAULT_USD_OPTIONS)
        options.update(request.get("usd_options") or {})
        UsdUtils.export(
            file_path=path, objects=objects, options=options, selection_only=True
        )

    def render_template(self, *args, **kwargs) -> Optional[str]:
        """Render a Toolbag script body (delegates to the engine deliverer)."""
        return self.deliverer.render_template(*args, **kwargs)

    # ------------------------------------------------------------------ hooks
    def _resolve_objects(self, objects):
        """Return the objects to export; ``None`` -> current selection."""
        if not objects:
            objects = cmds.ls(selection=True, long=True)
        return objects or []

    def _produce(self, objects, request) -> Optional[ptk.Payload]:
        """What a script that names no tool is sent: the model and its materials."""
        payload = self.model_payload(objects, request)
        return payload and self.write_manifest(payload, self.material_manifest(objects))

    def model_payload(self, objects, request) -> Optional[ptk.Payload]:
        """*objects* written as the run's model, ``None`` for a failure already said. With
        :meth:`material_manifest` and :meth:`write_manifest` it is all this bridge writes,
        which a script's tool shapes by what it passes (``ScriptTool.produce``)."""
        self._produce_scene_dir(request)
        return self._model_payload(
            request, self._scene_base_name(), lambda path: self._export_model(path, objects, request)
        )

    def material_manifest(self, objects) -> Dict[str, Any]:
        """The materials of *objects*, as a Toolbag script reads them."""
        self.logger.info("Building material manifest ...")
        return MatManifest.build(objects)

    def write_manifest(self, payload: ptk.Payload, manifest: Dict[str, Any]) -> ptk.Payload:
        """*payload* with *manifest* written beside its model."""
        return self._add_sidecar(payload, "manifest", ".materials.json", "Manifest", manifest)

    def _delivered_paths(self, result):
        """The maps, and the folder they were destined for.

        With no project resolved a bake's texture folder is empty and the engine
        writes the maps into the run's own output dir -- which for a scratch
        run IS the scratch, so this is what stops the cleanup from taking the
        bake with it.
        """
        delivered = list((result or {}).get("outputs") or [])
        delivered.append((result or {}).get("texture_dir"))
        return delivered

    #: The folder, under the scene project's export rule (``data/``), where a
    #: roundtrip with no Output Dir saves its Toolbag scene.
    TOOLBAG_SCENE_SUBDIR = "marmoset"

    @classmethod
    def toolbag_scene_dir(cls) -> str:
        """``<scene project>/data/marmoset`` -- where a roundtrip's ``.tbscene``
        goes when its hand-off is scratch: the one artifact of the run a user
        opens again (``ptk.Workspace.export_dir``: Maya's ``FBX export`` /
        ``FBX`` rule, else ``data``). ``""`` without a project (the scene then
        stays beside the hand-off). Mirror of blendertk's."""
        ws = DataNodes.scene_workspace()
        if ws is None:
            return ""
        return os.path.join(ws.export_dir(), cls.TOOLBAG_SCENE_SUBDIR).replace(
            "\\", "/"
        )

    def _produce_scene_dir(self, request) -> None:
        """Point a roundtrip whose hand-off is scratch (no Output Dir named) at
        :meth:`toolbag_scene_dir` for its saved Toolbag scene -- the one
        artifact of the run a user opens again, which the scratch cleanup
        would otherwise take. A send_to saves no scene. Mirror of blendertk's."""
        if (
            request.mode == ROUND_TRIP
            and not request.get("output_dir")
            and not request.get("scene_dir")
        ):
            request.extras["scene_dir"] = self.toolbag_scene_dir() or None

    @staticmethod
    def _scene_base_name() -> str:
        """Return the current scene's base name (no extension), or ``'untitled'``."""
        scene = cmds.file(query=True, sceneName=True)
        if scene:
            return os.path.splitext(os.path.basename(scene))[0]
        return "untitled"


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    bridge = MarmosetBridge()
    bridge.send(template="bake", mode=ROUND_TRIP)
