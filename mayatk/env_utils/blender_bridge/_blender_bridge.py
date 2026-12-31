# !/usr/bin/python
# coding=utf-8
"""Blender bridge engine -- save the Maya selection and run a chosen template on it in Blender.

The Maya half of the Maya<->Blender object hand-off (``mtk.BlenderBridge`` <-> ``btk.MayaBridge``).
A thin :class:`pythontk.ScriptLaunchBridge` subclass: the shared ``send()`` skeleton (resolve ->
preflight -> produce payload -> deliver), the template discovery / a script's header / ``__KEY__``
substitution machinery, and the render-script-then-launch-a-fresh-app deliverer all live upstream in
:mod:`pythontk.core_utils.handoff`. The Maya-side selection comes from
:class:`mayatk.env_utils.handoff_export.MayaExportMixin` (shared with the Unity bridge), the file
from :class:`mayatk.MaSaving`: Maya's own ``.ma``, which Blender's side of the toolkit (blendertk)
reads itself. This file owns only the Blender-specific bits, declared as a :class:`pythontk.ScriptLaunchSpec` dataclass
(executable discovery + the ``--python`` launch args) plus the parameter bindings.

Picking a different template is the "dynamic script selection": the scripts of ``templates/``
(``import``, a single options-driven script whose ``CLEAR_SCENE`` / ``FRAME_VIEW`` booleans cover
what used to be three near-identical templates, and each tool's own), plus any extra
``templates/*.py`` the user drops in, discovered the same way.

Three delivery *modes* ride the one export pipeline (:attr:`spec` / :attr:`run_spec`, dispatched by
``HandoffBridge.deliverers``, named by ``pythontk.core_utils.handoff.script_template``'s ecosystem-wide
constants): ``send_to`` launches an interactive Blender on the ``import`` template, while
``save_as`` and ``round_trip`` both run Blender headlessly and wait for an artifact. Those two
share a spec and a deliverer because the mechanics are identical -- what differs is where the
artifact goes. ``save_as`` (:meth:`~pythontk.ScriptLaunchBridge.save_as`) hands the user a written
``.blend`` (``templates/_save_scene.py``); ``round_trip``
(:meth:`~pythontk.ScriptLaunchBridge.round_trip`) hands what the script wrote to the tool the
script names, which takes it into this scene and leaves no deliverable at all. One file, read
one way, whatever the mode.

**The bridge is the vehicle; a script's tool is the script's.** A script that asks more of Maya
than a payload names a tool in its header (``# Tool:``), found by that name in
:attr:`BlenderBridge.TOOLS` (:class:`pythontk.ScriptTool`): it shapes what is sent through
:meth:`BlenderBridge.scene_payload` and takes what comes back, and its settings and their rows
are its own (:class:`pythontk.ScriptTools`). The table is the one place this module names a
tool: neither this class nor ``parameters.py`` holds a word of what one does.

Its panel is tentacle's DCC Bridge (the Blender Bridge in Maya, ``slots/tools/dcc_bridge.py``),
which reads :meth:`BlenderBridge.params_registry` and :attr:`BlenderBridge.TEMPLATE_DIR` off this
engine. ``import maya.cmds`` is deferred so resolving the package surface never needs a running
Maya.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import pythontk as ptk
from pythontk import ROUND_TRIP, SAVE_AS, SEND_TO

from mayatk.env_utils.handoff_export import MayaExportMixin


_PKG_DIR = Path(__file__).resolve().parent
_TEMPLATE_DIR = _PKG_DIR / "templates"


# Parameter defaults, declared HERE (Qt-free) rather than inside the widget specs:
# ``parameters.py`` reads them for its ``AttributeSpec`` defaults, so there is one source
# of truth, and the engine can still answer ``params_defaults()`` where the panel's Qt
# stack is unavailable -- a headless ``blender --background`` / ``mayapy`` calling
# ``save_as`` must not need a UI toolkit to know that materials default to on.
# The bridge's own only: what a send, a save or an import reads. A script's tool states
# the settings of its own (``TOOLS``), which ``params_defaults()`` gathers beside these.
DEFAULTS: Dict[str, Any] = {
    "SCOPE": "selected",
    # What a transfer offers, whichever door it goes through, but for the shader, which is
    # Maya's to make. No row for how rigs travel and how the keys baked are thinned: a panel
    # asks where the send has rig logic.
    **{name: value for name, value in ptk.TransferOptions.params().items() if name != "SHADER_TYPE"},
    # A selection is sent as it stands, and with its motion where that is asked for.
    "INCLUDE_ANIMATION": False,
    # A send opens an app of its own: what it starts with is no scene of the person's.
    "CLEAR_SCENE": True,
    "FRAME_VIEW": False,
}


# Declarative Blender hand-off config (target discovery + the ``--python`` launch args). Blender
# runs the rendered template on startup, detached, as an interactive GUI (NOT ``--background``): it
# opens for the artist and Maya returns control immediately. A FRESH instance every time
# (session-safety rule).
_SPEC = ptk.ScriptLaunchSpec(
    # ``$BLENDER_EXE`` / ``$BLENDER`` -> ``AppLauncher.find_app`` (PATH, App
    # Paths, the Linux application menu) -> a scan of every OS's install roots
    # (highest version wins): Program Files, a Linux tarball under /opt,
    # /usr/local or the home folder, macOS /Applications.
    app=ptk.AppSpec(
        name="Blender",
        env_vars=("BLENDER_EXE", "BLENDER"),
        app_names=("blender",),
        scan_globs=(
            r"{program_files}\Blender Foundation\Blender *\blender.exe",
            "/opt/blender*/blender",
            "/usr/local/blender*/blender",
            "~/blender-*/blender",
            "/Applications/Blender*.app/Contents/MacOS/Blender",
        ),
        not_found_msg=(
            "Blender executable not found. Install Blender or set $BLENDER_EXE / "
            "BlenderBridge.blender_path."
        ),
    ),
    template_dir=_TEMPLATE_DIR,
    launch_args=lambda script_path: ["--python", script_path],
    # The spec default, stated because it is load-bearing rather than incidental:
    # ``template_modes_allowed`` derives from it, and its FIRST entry is what an
    # unrecognized declaration falls back to.
    modes=(SEND_TO,),
    payload_prefix="mtk_to_blender",
    # The launched Blender inherits Maya's whole environment; an OCIO var pointing
    # inside Maya's own install would override Blender's color management with a
    # config authored for Maya. Strip exactly that case (mirror of MayaBridge's).
    launch_env=lambda: ptk.AppLauncher.handoff_env(os.environ.get("MAYA_LOCATION")),
)


# The BLOCKING route (``save_as``): the same Blender binary, run headlessly on the same
# rendered-template contract, with the caller waiting for the artifact. ``--factory-startup``
# keeps the user's addons/config out of a file they will open later -- the same reasoning
# the pull-direction conversion uses (``BlenderSceneImport.APP_ARGS``).
_RUN_SPEC = ptk.ScriptLaunchSpec(
    app=_SPEC.app,
    template_dir=_TEMPLATE_DIR,
    launch_args=lambda script_path: [
        "--background",
        "--factory-startup",
        "--python",
        script_path,
    ],
    # BOTH blocking modes, because they are mechanically identical -- run headlessly,
    # write ONE artifact, wait for it. They differ only in where that artifact goes:
    # ``save_as`` hands the user a ``.blend``; ``round_trip`` hands what the script wrote
    # to the script's tool, which takes it into this scene and leaves no deliverable
    # behind. One spec, one deliverer; declaring a second would only duplicate the
    # launch args.
    modes=(SAVE_AS, ROUND_TRIP),
    launch_env=_SPEC.launch_env,
)


class BlenderBridge(MayaExportMixin, ptk.ScriptLaunchBridge):
    """Export the Maya selection and run a chosen Blender import template.

    Named after its target app (``BlenderBridge``), mirroring ``MarmosetBridge``; the Blender-side
    counterpart is ``blendertk.MayaBridge``. All Blender-specific config is the :data:`_SPEC` /
    :data:`_RUN_SPEC` dataclasses; this class adds only the Maya parameter bindings.

    Three ways out::

        bridge.send(objects)                     # -> a fresh interactive Blender
        bridge.save_as("C:/out/asset.blend")     # -> a .blend on disk (blocking, headless)
        bridge.write_transfer("C:/out/asset.ma")  # -> what both hand Blender, as one file

    ``save_as`` is Maya's "export to Blender's native format": no Blender window, no manual
    import step, and ``objects=None`` means the whole scene rather than the selection; so it
    does to ``write_transfer``, which needs no Blender and is read by
    ``blendertk.MayaSceneImport``.
    A ``round_trip`` is the same headless run whose artifact the script's tool takes back
    into the Maya scene (:attr:`TOOLS`), so what the artist gets is committed scene state
    rather than a file.
    """

    spec = _SPEC
    run_spec = _RUN_SPEC
    #: The template folder (``templates/*.py``, both specs' ``template_dir``): what
    #: tentacle's Blender Bridge lists, reads each template's rows from, and opens.
    TEMPLATE_DIR = _TEMPLATE_DIR
    target_package = "blendertk"
    # Maya's own scene file, which Blender's side reads itself.
    carriers = ("ma",)
    # ``save_as`` writes Blender's native scene format (a bare path gets ".blend").
    # The bridge's own ending only: what a script declares it writes (its header's
    # ``Extension``) is accepted because the script declares it.
    save_extensions = (".blend",)
    # The tools a script may name in its header (``# Tool:``), imported when one asks.
    TOOLS = {"lightmap": "mayatk.env_utils.blender_bridge.blender_lightmap_bake:BlenderLightmapBake"}
    # A whole scene crosses with its motion; a few chosen objects only when asked.
    scene_params = {"INCLUDE_ANIMATION": True}

    def __init__(self, blender_path: Optional[str] = None):
        super().__init__(app_path=blender_path)

    # Back-compat alias: existing callers / tests use ``.blender_path``.
    @property
    def blender_path(self) -> Optional[str]:
        return self.app_path

    @blender_path.setter
    def blender_path(self, value: Optional[str]) -> None:
        self.app_path = value

    # ------------------------------------------------------------------ parameter bindings
    @classmethod
    def params_registry(cls):
        """The parameter registry (``parameters.Parameters``, a
        ``uitk.bridge.ParamRegistry``): what tentacle's Blender Bridge builds its rows
        from, and :meth:`params_defaults` / :meth:`render_context` read. Imported on
        use: the registry is uitk's, and the engine surface imports without it (a
        headless run has no Qt, so both readers fall back without it)."""
        from mayatk.env_utils.blender_bridge import parameters as _params

        return _params.Parameters

    def params_defaults(self) -> Dict[str, Any]:
        # DEFAULTS and the tools' own (``super()``) are what every script is rendered
        # with; the widget specs are the PANEL SUBSET of them. A value with no widget
        # (``RIG_MODE``) is stated there alone, so it still substitutes into every
        # template. The overlay keeps a spec-side default authoritative for keys that
        # have a widget.
        stated = ptk.ScriptTools.defaults(self.TOOLS, beside=DEFAULTS)
        try:
            registry = self.params_registry()
        except ImportError:  # no Qt -- see DEFAULTS
            return stated
        return {**stated, **registry.defaults()}

    def render_context(self, params: Dict[str, Any]) -> Dict[str, str]:
        try:
            context = self.params_registry().render_context(params)
        except ImportError:  # no Qt -- pythontk's plain Python-literal formatting
            context = super().render_context(params)
        context.update(self.toolkit_context(_TEMPLATE_DIR / "_landing.py"))
        context["SCENE_NAME"] = repr(self._scene_name())
        return context

    @staticmethod
    def _scene_name() -> str:
        """What this scene is called, by its file: ``"untitled"`` before its first save."""
        import maya.cmds as cmds

        return Path(cmds.file(query=True, sceneName=True) or "").stem or "untitled"

    # ------------------------------------------------------------------ payload
    def _includes_animation(self, params: Dict[str, Any]) -> bool:
        """As asked, where anything reads time: a scene nothing does in holds one
        pose, however long its range (a rig with no animation crossed as 160 MB of
        constant keys)."""
        from mayatk import AnimUtils

        return super()._includes_animation(params) and AnimUtils.scene_has_animation()

    def _produce(self, objects: Sequence[str], request) -> Optional["ptk.Payload"]:
        """What a script that names no tool is handed: :meth:`scene_payload`, as asked."""
        return self.scene_payload(objects, request)

    def scene_payload(
        self,
        objects: Sequence[str],
        request,
        *,
        still: bool = False,
        beside: Optional[Callable[[List[str]], List[str]]] = None,
    ) -> Optional["ptk.Payload"]:
        """Write *objects* as Maya's own scene file (:class:`mayatk.MaSaving`), which
        Blender's side reads whole; what a request turns off is left unread there.

        The bridge's one writer, which a script's tool shapes by what it passes
        (``ptk.ScriptTool.produce``): the bridge asks nothing of any tool.

        How rigs travel (``ptk.RIG_MODES``) is a request's choice with no panel row: a
        panel asks where the send has rig logic (:meth:`has_rig_logic`).

        Parameters:
            objects: What is sent.
            request: The run's request.
            still: One pose, whatever the request asks of motion.
            beside: Given what is sent, other nodes written with it.

        Returns:
            The payload, or ``None`` for a failure already said.
        """
        from mayatk import MaSaving

        rig_mode = request.params.get("RIG_MODE") or "rig"
        if rig_mode not in ptk.RIG_MODES:
            raise ValueError(f"RIG_MODE must be one of {ptk.RIG_MODES}, not {rig_mode!r}")
        if not self.toolkit.roots():
            self.logger.error(
                "Blender reads this scene with its side of the toolkit (blendertk), which was not "
                "found: BlenderBridge().toolkit.fetch() downloads it once, about 6 MB."
            )
            return None
        path = request.get("payload_path") or self._make_payload_path(self.payload_extension(request))
        try:
            notices = MaSaving.save(
                [*objects, *(beside(objects) if beside else [])],
                path,
                animation=not still and self._includes_animation(request.params),
            )
        except (OSError, RuntimeError, ValueError) as error:
            self.logger.error(f"The scene could not be saved for Blender: {error}")
            return None
        for notice in notices:
            self.logger.warning(notice)
        return ptk.Payload(primary=path)

    @staticmethod
    def importer():
        """The engine CLASS that pulls a file of the other app into this scene:
        :class:`BlenderSceneImport`. Twin of blendertk's ``MayaBridge.importer``.

        Its ``import_scene(src)`` reads a .blend through Blender's Python (an installed
        Blender with no window, else the ``bpy`` module) as a ``.ma``, an .fbx and a USD as
        they are, and converts a glTF to a ``.ma`` (``ptk.MeshConvert.gltf_to_ma``, no Blender);
        ``SCENE_EXTENSIONS`` are the scene files it converts.
        """
        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        return BlenderSceneImport

    def has_rig_logic(self, objects: Sequence[str]) -> bool:
        """Whether rig logic moves what a send of *objects* ships
        (``RigCensus.has_rig_logic``): the question a panel asks before
        it offers its other ``RIG_MODE`` choices; a scope with none sends ``"rig"``
        unasked. A probe that fails answers True: its cost is one question,
        never a rig sent as a bake unasked."""
        from mayatk.env_utils.rig_census import RigCensus

        try:
            return RigCensus().has_rig_logic(objects)
        except Exception:  # noqa: BLE001 -- the probe never stops a send
            self.logger.warning(
                "Could not tell whether the send has rig logic: asking.", exc_info=True
            )
            return True

    #: The way back of :meth:`check_trip`, run in a mayapy the tooling starts.
    _TRIP_BACK = (
        "import json\n"
        "import maya.cmds as cmds\n"
        "from mayatk import BlenderSceneImport, SceneCensus\n"
        "cmds.file(new=True, force=True)\n"
        "BlenderSceneImport().import_scene({blend!r}, rig_mode={rig_mode!r}, use_cache=False, reduce_keys=False)\n"
        "cmds.currentTime({frame!r})\n"
        "with open({out!r}, 'w', encoding='utf-8') as fh:\n"
        "    json.dump(SceneCensus.of_scene().to_dict(), fh)\n"
    )

    def check_trip(self, objects: Optional[Sequence[str]] = None, rig_mode: str = "rig") -> List["ptk.CensusDifference"]:
        """Send *objects* (the scene where None) to Blender and back, and say how what
        returns differs from what left (``ptk.SceneCensus.differences``; none: intact).

        The way back lands in a mayapy the tooling starts (``MayaSceneFiles``), never in
        this scene, which the check leaves as it was. Twin of blendertk's
        ``MayaBridge.check_trip``.

        Raises:
            RuntimeError: The send or the way back failed (the log says why).
        """
        import maya.cmds as cmds

        from mayatk.env_utils.maya_scene_files import MayaSceneFiles
        from mayatk.env_utils.scene_census import SceneCensus

        frame = cmds.currentTime(query=True)
        before = SceneCensus.of_scene(objects)
        with ptk.TempArtifacts.scoped("trip_check") as tmp:
            blend, out = tmp.path(extension=".blend"), tmp.path(extension=".json")
            sent = self.save_as(blend, None if objects is None else list(objects), params={"RIG_MODE": rig_mode, "INCLUDE_ANIMATION": True})
            if not sent or not os.path.exists(blend):
                raise RuntimeError("The send to Blender failed: its log says why.")
            code = self._TRIP_BACK.format(blend=blend, rig_mode=rig_mode, frame=frame, out=out)
            catalog = ptk.OperationCatalog.discover(["mayatk.operations"], hosts={"maya": MayaSceneFiles.operation_host()})
            back = catalog.run("maya.python.exec", {"code": code}, apply=True)
            if not back.ok or not os.path.exists(out):
                raise RuntimeError(f"The way back from Blender failed: {back.error}")
            with open(out, encoding="utf-8") as fh:
                after = SceneCensus.from_dict(json.load(fh))
        return after.differences(before)

    @classmethod
    def default_output_path(cls, template: str) -> str:
        """Derive where the artifact of a template whose header says ``Output: auto`` goes.

        Tracked temp storage, named after the scene: an ``auto`` artifact is pipeline
        plumbing -- what a run sends home is read once, on the way back into the scene,
        and never opened again -- so the project is the wrong home for it. Derived beside
        the files a tool makes it would drop a machine-readable JSON into ``sourceimages``
        on every run with nothing to ever clean it up; ``ptk.TempArtifacts`` keeps the run
        identifiable in a log line and sweeps the namespace by age.

        Entirely driven by the template's own ``Extension`` (a compound suffix is
        honored verbatim): no template is named here, so the next ``auto`` recipe works
        without touching this.
        """
        ext = cls.template_output_ext(cls.template_path(template))
        return ptk.TempArtifacts("blender_bridge").path(extension=ext, name=cls._scene_name())

#: The bridge to the other app, by the one name both toolkits give theirs: a panel
#: that serves both hosts asks the toolkit for it (blendertk's is its MayaBridge).
ForeignSceneBridge = BlenderBridge

# -----------------------------------------------------------------------------

if __name__ == "__main__":
    bridge = BlenderBridge()
    try:
        import maya.cmds as cmds

        sel = cmds.ls(selection=True, long=True) or []
    except ModuleNotFoundError:
        sel = []
    # bridge.send(sel)                                       # into an empty scene
    # bridge.send(sel, params={"CLEAR_SCENE": False})        # into the startup file's scene
    # bridge.send(sel, params={"FRAME_VIEW": True})          # import + frame in view
    # bridge.send(sel, params={"INCLUDE_MATERIALS": False})  # geometry only
    # bridge.save_as("C:/out/asset.blend")                   # whole scene -> .blend (blocking)
    # bridge.save_as("C:/out/asset.blend", sel)              # just the selection
    bridge.send(sel)
