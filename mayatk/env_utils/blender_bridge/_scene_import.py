# !/usr/bin/python
# coding=utf-8
"""Import a Blender scene (.blend) or a glTF container (.glb/.gltf) into Maya.

Only Blender's own code reads a .blend, so it is opened there with no window and written
as a ``.ma``, Maya's own scene text (blendertk's ``MayaBridge.convert_scene``), which Maya
reads as any of its own. An FBX or a USD file is imported as it is.

Maya ships no glTF importer, and a Maya operation never relies on a Blender install, so a
glTF converts through ``pythontk.MeshConvert.gltf_to_ma``: in pure Python, whatever is
installed, to a ``.ma`` too, its packed images unpacked to a source-keyed texture dir.

The pull-direction sibling of :class:`BlenderBridge` (which pushes the Maya selection
to a fresh interactive Blender), and the mayatk mirror of blendertk's
``MayaSceneImport`` (name + behavior, per the ecosystem parity rule). A pull inverts
the hand-off pipeline -- the input is a *path*, the payload is produced
*Blender-side*, and the caller needs the result -- so it deliberately does NOT
subclass :class:`pythontk.ScriptLaunchBridge`; the shared pieces are the
:class:`pythontk.AppSpec` discovery (borrowed from ``BlenderBridge.spec``),
the ``__KEY__`` template renderer, and pythontk's blocking
:func:`~pythontk.run_script_to_artifact` runner.

Flow: render the conversion template (``templates/_import_scene.py``) -> run it under
``blender --background --factory-startup`` (fresh process every time -- the ecosystem
session-safety rule; factory startup also skips the user's addons/config), or, where no
Blender is installed, under Maya's own Python with Blender's Python module
(:attr:`BlenderSceneImport.module`, downloaded once) -> the script opens the .blend and
writes the ``.ma`` -> ``cmds.file`` brings it in, and what a plain import cannot do is
finished here (:meth:`BlenderSceneImport.import_payload`). The temp payload is removed on
success, kept + logged on failure (``TempArtifacts`` scoped policy).

``import maya.cmds`` stays deferred (inside the import methods) so this surface
resolves without a running Maya. Neither way of opening a .blend takes a license.
"""

from __future__ import annotations

import os
import shutil
import sys
from contextlib import contextmanager
from typing import Mapping, Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union

import pythontk as ptk

from mayatk.env_utils.blender_bridge._blender_bridge import BlenderBridge
from mayatk.env_utils.blender_bridge._carrier_landing import _CarrierLanding
from mayatk.env_utils.blender_bridge._light_landing import _LightLanding
from mayatk.env_utils.blender_bridge._material_landing import _MaterialLanding
from mayatk.env_utils.blender_bridge._landed_names import _LandedNames
from mayatk.env_utils.scene_import import SceneImport

_IMPORT_TEMPLATE = BlenderBridge.TEMPLATE_DIR / "_import_scene.py"
_BAKE_TEMPLATE = BlenderBridge.TEMPLATE_DIR / "_bake_scene.py"
#: What Blender's Python module is to download, with what it needs.
_MODULE_SIZE = "about 350 MB"
#: ``fileInfo`` keys the bake template writes into every bake -- readable from the
#: ``.ma`` header without opening it (:meth:`BlenderSceneImport.bake_info`): the
#: source it was baked from (relative to the bake's folder when inside the
#: project) and the content key of the source version it holds.
BAKE_INFO_SOURCE = "mtk_bake_source"
BAKE_INFO_KEY = "mtk_bake_key"


# Blender scene format bpy.ops.wm.open_mainfile accepts.
SUPPORTED_EXTENSIONS = (".blend",)

# glTF containers. Maya ships no glTF importer of its own, and a Maya operation
# never relies on a Blender install, so import_scene converts one through
# pythontk's built-in converter alone (``MeshConvert.gltf_to_ma``). Kept OUT of
# SUPPORTED_EXTENSIONS on purpose: that tuple answers "which files are Blender
# *scenes*" for get_importable_scenes (the Reference Manager's browse), and a glTF
# is a delivery container, not a scene. A glTF's images are PACKED in the container,
# so the conversion unpacks them to a source-keyed texture dir first (the payload
# references textures on disk -- see _texture_dir); a .blend's are unpacked there
# too where one is stored in the file with no file of its own on disk.
GLTF_EXTENSIONS = (".glb", ".gltf")

# Everything import_scene converts: a Blender scene in Blender, a glTF by the
# built-in converter (convert(), the headless-Blender half, opens a scene alone).
CONVERTIBLE_EXTENSIONS = SUPPORTED_EXTENSIONS + GLTF_EXTENSIONS

# Read as it is, with no conversion: the neutral importer's (``SceneImport``).
_DIRECT_EXTENSIONS = SceneImport.FBX_EXTENSIONS

# Sources bake_scene turns into a referenceable .ma. A .blend needs the headless-Blender
# conversion first; the rest are baked as they are.
BAKE_SOURCE_EXTENSIONS = SUPPORTED_EXTENSIONS + _DIRECT_EXTENSIONS

# USD sources short-circuit the whole pipeline: both DCCs speak USD natively,
# so there is no conversion (and no Blender install) involved at all.
USD_EXTENSIONS = SceneImport.USD_EXTENSIONS

#: How far from identity, per matrix element and per key value, a nested level may
#: sit and still count as inert: what float32 leaves of a level that moves nothing.
#: Two orders below anything visible (1e-4 cm = 1 micron).
_INERT_TOLERANCE = 1e-4

# As a default argument below, which a class attribute cannot be in a subclass.
REDUCE_KEYS_DEFAULT = ptk.ForeignSceneImport.REDUCE_KEYS_DEFAULT


class _SceneHost(ptk.PureForeignSceneHost):
    """The open Maya scene, as ``ptk.ForeignSceneHost`` asks of it: the binding of
    ``BlenderSceneImport.SCENE_HOST``."""

    @staticmethod
    def normalize_optimize_level(level: Any) -> Any:
        from mayatk.anim_utils._anim_utils import AnimUtils

        return AnimUtils.normalize_optimize_level(level)

    @staticmethod
    def scene_has_content() -> bool:
        from mayatk.env_utils._env_utils import EnvUtils

        return EnvUtils.scene_has_content()

    @staticmethod
    def apply_scene_settings(settings: Mapping[str, Any]) -> Iterable[str]:
        from mayatk.env_utils._env_utils import EnvUtils

        return EnvUtils.apply_scene_settings(settings)

    @staticmethod
    def scene_project_root() -> Optional[str]:
        from mayatk.node_utils.data_nodes import DataNodes

        return DataNodes.scene_project_root()

    @staticmethod
    def land_channels(section: Mapping[str, Any], resolve: Callable[[str], Optional[str]]) -> int:
        from mayatk.anim_utils.shots._shots import ShotStore

        return ShotStore.land_channels(section, resolve=resolve)

    @staticmethod
    def receive_sections(manifest: Any, **adapters: Any) -> Any:
        from mayatk.node_utils.data_nodes import DataNodes

        return DataNodes.receive_sections(manifest, **adapters)

    @staticmethod
    def resolver(imported: List[Any]) -> Callable[[str], Optional[str]]:
        """``resolve(name) -> node``, an import namespace or a clash rename aside
        (``_LandedNames.resolver``)."""
        return _LandedNames.resolver(imported)

    @staticmethod
    def is_root(imported: List[Any]) -> Callable[[str], bool]:
        import maya.cmds as cmds

        return lambda node: not cmds.listRelatives(node, parent=True)

    @staticmethod
    def open_files() -> Iterable[str]:
        """The open scene's live references: one not saved since an import names
        its bake nowhere on disk."""
        try:
            import maya.cmds as cmds

            return cmds.file(q=True, reference=True) or []
        except (ImportError, AttributeError):
            # No Maya here (headless tooling), or mayapy before initialize: no
            # open scene. Any other failure stops the purge, which would else
            # take a bake the open scene still references.
            return []


class _BlenderSceneImportInternal(object):
    """Internal helpers for BlenderSceneImport."""

    @staticmethod
    def _is_gltf(src: str) -> bool:
        """True when *src* is a glTF container (opened by import, images packed)."""
        return os.path.splitext(str(src))[1].lower() in GLTF_EXTENSIONS

    @staticmethod
    def _texture_dir(src: str) -> str:
        """Where a source's PACKED images are unpacked to: all of a glTF's (by
        the built-in converter), and a .blend's that have no file of their own on
        disk (by the conversion template).

        Keyed on the SOURCE's identity (path + mtime + size) rather than on the
        conversion's cache slot: a cache HIT skips production entirely, so a
        dir living inside the conversion's scratch would be swept out from under
        the payload that references it. Detached policy on the cache's
        OWN threshold (:attr:`CONVERSION_MAX_AGE_DAYS`, passed to both stores): the dir
        and the payload that points into it are created together and must age out
        together, so a hit counts both as used now (:meth:`_cached`), and a miss
        regenerates both.
        """
        key = ptk.CachedArtifact.key(files=[src])
        return ptk.TempArtifacts(
            "blender_to_mtk_tex",
            policy="detached",
            max_age_days=ptk.ForeignSceneImport.CONVERSION_MAX_AGE_DAYS,
        ).dir_path(name=key)


class BlenderSceneImport(_BlenderSceneImportInternal, ptk.ForeignSceneImport):
    """Engine: have a .blend written as a ``.ma`` by Blender, with no window, and import it.

    The conversion, its cache, the bakes and the sections every host lands alike are
    ``ptk.ForeignSceneImport``'s; here is what Maya does its own way. ``.blend1``
    backups never match ``*.blend``. Maya references FBX natively, so a bake of one
    is no capability gap: both panels reference a cached *native* scene, so edits,
    namespaces, reload and relocate behave alike whichever application a row is from.
    """

    HOST, APP = "Maya", "Blender"
    SCENE_HOST = _SceneHost()
    HOST_PACKAGE, APP_PACKAGE = "mayatk", "blendertk"
    # Headless, factory settings (no user add-ons or config: deterministic, and no
    # startup toolkit the user's Blender autoloads).
    APP_ARGS = ("--background", "--factory-startup", "--python")
    SCENE_EXTENSIONS = SUPPORTED_EXTENSIONS
    DIRECT_EXTENSIONS = _DIRECT_EXTENSIONS
    IMPORT_TEMPLATE = _IMPORT_TEMPLATE
    BAKE_TEMPLATE = _BAKE_TEMPLATE
    CONVERSION_STORE = "blender_to_mtk"
    BAKE_EXTENSION = ".ma"
    #: Its slots are ``<project>/cache/bridge/mtk_bake_cache_<source stem>_<hash8>.ma``.
    BAKE_STORE = "mtk_bake"
    BAKE_INFO_SOURCE, BAKE_INFO_KEY = BAKE_INFO_SOURCE, BAKE_INFO_KEY
    BAKE_USER_EXTENSIONS = (".ma", ".mb")

    def __init__(
        self,
        blender_path: Optional[str] = None,
        log_level: str = "INFO",
        mayapy_path: Optional[str] = None,
    ):
        super().__init__(log_level=log_level)
        self._blender_path = blender_path
        # Host interpreter for the .ma bake (see the mayapy_path property).
        self._mayapy_path = mayapy_path

    # ------------------------------------------------- what the shared half asks
    def _app_executable(self) -> str:
        return self.require_blender()

    def _host_executable(self) -> str:
        return self.require_mayapy()

    def _app_env(self) -> Optional[Dict[str, str]]:
        """Maya's environment without its OCIO: one pointing inside Maya's own
        install would put a Maya config over Blender's color management (a studio
        config outside it passes through)."""
        return BlenderBridge.spec.launch_env()

    def _host_env(self) -> Dict[str, str]:
        from mayatk.env_utils._env_utils import EnvUtils

        return {**os.environ, **EnvUtils.HEADLESS_ENV}

    @staticmethod
    def _child_path(path: Any) -> str:
        """Blender opens any path as it is, and writes the ones it resolves from
        it into the transfer file: never an 8.3 form."""
        return str(path).replace("\\", "/")

    def _bake_options(self, src: str, project: str) -> Dict[str, Any]:
        return {"media_home": self._media_home(src, project), "project": project}

    def _bake_path(self, slot: str) -> str:
        """Maya opens files through the ANSI code page: a project path it cannot
        hold loads nothing, so its 8.3 form where that differs."""
        return ptk.AppLauncher.ansi_safe_path(slot)

    # ------------------------------------------------------------------ discovery
    @property
    def blender_path(self) -> Optional[str]:
        """The Blender executable (explicit, or discovered via the bridge's AppSpec)."""
        if not self._blender_path:
            self._blender_path = BlenderBridge.spec.app.resolve()
        return self._blender_path

    @property
    def module(self) -> Optional["ptk.ChildModule"]:
        """Blender as the Python package its makers publish, which Maya's own Python
        opens a .blend with; ``None`` where Blender is installed, which reads its
        own files whatever release wrote them."""
        if self.blender_path:
            return None
        return ptk.ChildModule("bpy", _MODULE_SIZE, needs=("numpy",))

    @blender_path.setter
    def blender_path(self, value: Optional[str]) -> None:
        self._blender_path = value

    def require_blender(self) -> str:
        """Return :attr:`blender_path` or raise the spec's not-found error."""
        blender_exe = self.blender_path
        if not blender_exe:
            raise FileNotFoundError(
                f"{BlenderBridge.spec.app.not_found_message} Maya can open a .blend without it, through "
                f"Blender's own Python module ({_MODULE_SIZE}, downloaded once): it offers to "
                "when one is opened; mayatk.BlenderSceneImport().module.fetch() does at any time."
            )
        return blender_exe

    @classmethod
    def scene_has_complex_animation(cls, src_path: str) -> bool:
        """Cheap pre-conversion probe: does the ``.blend`` carry rig logic
        (constraints, IK, drivers) that a Transfer-rig conversion could carry and a
        bake would flatten to keys? Lets a browser prompt rig-vs-bake WITHOUT
        launching Blender. Mirror of blendertk's (which scans Maya scenes).

        Read from the file itself (``ptk.BlendFile.has_rig_logic``): a ``.blend``
        that cannot be read here counts as True -- the cost of that guess is one
        unneeded question, never a wrong conversion. ``False`` for anything that is
        not an existing ``.blend``.
        """
        return ptk.BlendFile.has_rig_logic(src_path)

    def render_script(
        self, src_path: str, out_path: str, *, texture_dir: str = "", **options: Any
    ) -> str:
        """The Blender-side conversion script (exposed for tests/preview).

        *texture_dir*: where an image stored in the source, with no file of its own,
        is written; empty, beside the transfer file. The rest are the shared
        :meth:`ptk.ForeignSceneImport.render_script`'s.
        """
        return super().render_script(
            src_path,
            out_path,
            placeholders={"MEDIA_DIR": self._child_path(texture_dir)},
            **options,
        )

    def convert(
        self, src_path: str, out_path: str, *, texture_dir: Optional[str] = None, **options: Any
    ) -> "ptk.ScriptRunResult":
        """:meth:`ptk.ForeignSceneImport.convert`, with the .blend's stored images
        written to *texture_dir* (default: :meth:`_texture_dir`, kept by the source).
        A glTF is refused: it comes into Maya through pythontk's converter alone."""
        src = self._absolute(src_path)
        if self._is_gltf(src):
            raise ValueError(
                f"{src}: a glTF comes into Maya through pythontk's converter "
                "(ptk.MeshConvert.gltf_to_ma, which import_scene runs), never "
                "through Blender"
            )
        if texture_dir is None and os.path.isfile(src):
            texture_dir = self._texture_dir(src)
        return super().convert(src, out_path, texture_dir=texture_dir or "", **options)

    def _cached(self, src: str, *args: Any) -> "ptk.CachedArtifact.Result":
        got = super()._cached(src, *args)
        if got.hit:
            os.utime(self._texture_dir(src))  # the images it names last as long as it does
        return got

    def _cached_gltf_conversion(
        self, src: str, *, use_cache: bool, script_opts: Dict[str, Any], up_axis: str
    ) -> "ptk.CachedArtifact.Result":
        """The conversion of glTF *src*, its one way into Maya (no Blender):
        ``ptk.MeshConvert.gltf_to_ma``.

        A ``.ma`` as a .blend's conversion is one, its images in the source-keyed
        :meth:`_texture_dir` that uses too, in the same store under its own key:
        the code that converts joins the identity (:meth:`conversion_code`, no
        Blender in it), so a converter fix invalidates what it wrote.
        """
        include_animation = bool(script_opts.get("include_animation", True))
        key = ptk.CachedArtifact.key(
            ("gltf_to_ma", include_animation, up_axis, self.conversion_code(app=False)),
            files=[src],
        )
        return self._cached(
            src,
            key,
            lambda out: ptk.MeshConvert.gltf_to_ma(
                src,
                out,
                texture_dir=self._texture_dir(src),
                include_animation=include_animation,
                up_axis=up_axis,
                overwrite=True,
            ),
            use_cache,
            ".ma",
        )

    # ------------------------------------------------------------------ import
    def import_scene(
        self,
        src_path: str,
        *,
        cleanup: bool = True,
        use_cache: bool = True,
        timeout: Optional[float] = None,
        fbx_options: Optional[Dict[str, Any]] = None,
        shader_type: str = "auto",
        scene_settings: Any = "auto",
        scene_data: bool = True,
        progress: Optional[Callable[..., Optional[bool]]] = None,
        rig_mode: str = "auto",
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
        **script_opts: Any,
    ) -> List[str]:
        """Import the Blender scene at *src_path*; return the transforms created.

        Parameters:
            src_path: A ``.blend`` file, a glTF container (``.glb``/``.gltf``), an
                ``.fbx`` (imported as it is, :meth:`import_payload`; the options
                below that a USD ignores are inert for it too, ``fbx_options`` aside)
                or a USD file (``.usd``/``.usda``/``.usdc``/``.usdz``), which
                short-circuits the round-trip entirely: Maya imports USD natively
                (mayaUsd, through :class:`mayatk.SceneImport`, as it does the
                ``.fbx``), so no headless Blender, cache or manifest is involved
                (``cleanup``/``use_cache``/``timeout``/``fbx_options``/
                ``rig_mode`` are inert for USD sources).

                A glTF never touches Blender: Maya ships no glTF importer, and a
                Maya operation never relies on a Blender install, so
                ``ptk.MeshConvert.gltf_to_ma`` writes it as a ``.ma`` in pure Python
                (its packed images unpacked to a source-keyed texture dir; see that
                method for what crosses), whether or not Blender is installed.
            cleanup: Remove the intermediate artifact on success (kept on
                failure either way, with its path logged, for debugging). Not
                applied to cached payloads -- persistence is the cache's point.
            use_cache: Reuse a prior conversion of the identical scene
                (path + mtime + size + options + the code that converts) --
                a cache hit skips the Blender launch entirely. Cached payloads
                live in the temp dir under the detached-policy lifecycle
                (stale-swept after ``max_age_days``). Texture edits flow
                through even on a hit: the payload references textures on
                disk, so Maya always loads the current files.
            timeout: Max seconds for the Blender-side conversion; unset by default
                (see :meth:`convert`).
            fbx_options: Forwarded to ``cmds.file`` for the FBX import.
            shader_type: Which shader the manifest rebuild targets: ``auto``
                (each material's own, the one that names the source's images
                as they are: ``MatManifest.shader_for``), or one for all in
                ``GameShader``'s own vocabulary (``stingray`` / ``open_pbr`` /
                ``standard_surface``). Same knob, same default and same
                fallback as the Blender-side send panel's "Rebuild Shader":
                pulling a .blend and being sent one run the identical rebuild,
                so they must not disagree.
            scene_settings: Adopt the source scene's time setup — fps, playback
                + animation ranges, current frame (the manifest's ``scene``
                section, :meth:`_apply_scene_manifest`; a file Maya reads itself
                states its own, ``SceneImport.adopt_clock``). ``"auto"`` (default) adopts it
                only into a scene with no content of its own (a fresh file
                takes the source's clock; a populated scene keeps its own —
                retiming someone's existing animation is never implicit);
                ``True`` always, ``False`` never.
            progress: ``progress(current, total, message) -> bool`` -- the shape
                uitk's ``progress_adapter`` gives a footer bar -- fed by
                :class:`pythontk.ProgressRelay` over the Blender conversion and the
                import; returning ``False`` stops the conversion (the child is
                killed) or the import before its payload lands, with
                :class:`pythontk.OperationCancelled`; once it has landed, the
                import finishes and the request is logged (:meth:`import_payload`).
            scene_data: Land the source scene's records -- its shots, its
                emissive groups -- from the conversion's ``shots`` / ``records``
                sections (:meth:`_apply_scene_data`; on by default, the
                conversion decides what travels). Was ``shots``.
            rig_mode: How the source's rig logic travels
                (:data:`pythontk.RIG_MODES`). Motion a rig makes is written as
                keys, so ``"auto"`` (default), ``"bake"`` and ``"raw"`` are one on
                this direction; ``"rig"`` also writes the rig, as Maya's own
                constraints and nodes, each checked against the source's motion
                and left to its keys on a miss. Mirror of blendertk's.
            reduce_keys: How the imported (baked, per-frame) animation is reduced
                before it is yours to edit: an ``AnimUtils.OPTIMIZE_LEVELS`` key
                (``True`` = the default level, falsy = keep every key); the default
                ``"extremes"`` holds each curve's shape within
                :attr:`KEY_REDUCTION_MAX_ERROR`. An unknown level raises before
                anything runs. Mirror of blendertk's. A USD *source* imports as it is.
            **script_opts: ``include_animation`` (its motion, on by default).
        """
        src = self._absolute(src_path)
        takes = CONVERTIBLE_EXTENSIONS + _DIRECT_EXTENSIONS + USD_EXTENSIONS
        if os.path.splitext(src)[1].lower() not in takes:
            # Refused here, naming all it takes: convert() names only the Blender scenes.
            raise ValueError(
                f"Unsupported scene format: {src} (import_scene takes {', '.join(takes)})"
            )
        if os.path.splitext(src)[1].lower() in USD_EXTENSIONS:
            # A file Maya reads itself: the neutral importer's, with no Blender, cache
            # or document.
            relay = ptk.ProgressRelay(progress, stages=1)
            return SceneImport(log_level=self.logger.level).import_scene(
                src, scene_settings=scene_settings, progress=self._stage_progress(relay, 0, "Maya")
            )

        reduce_keys = self.SCENE_HOST.normalize_optimize_level(reduce_keys)
        self._rig_mode_opts(script_opts, rig_mode)
        # The textures a glTF's conversion unpacked (or an FBX's extracted media)
        # sit in temp: the imported nodes are moved onto a project copy.
        project = self.SCENE_HOST.scene_project_root()
        landing = dict(
            fbx_options=fbx_options,
            shader_type=shader_type,
            scene_settings=scene_settings,
            scene_data=scene_data,
            media_home=self._media_home(src, project) if project else None,
            reduce_keys=reduce_keys,
        )
        if src.lower().endswith(_DIRECT_EXTENSIONS):
            if not os.path.isfile(src):
                raise FileNotFoundError(f"FBX file not found: {src}")
            relay = ptk.ProgressRelay(progress, stages=1)
            return self.import_payload(src, progress=self._stage_progress(relay, 0, "Maya"), **landing)
        import maya.cmds as cmds

        relay = ptk.ProgressRelay(progress, stages=2)
        up_axis = cmds.upAxis(query=True, axis=True)  # a .ma is read in the session's own, whatever it was written in
        if self._is_gltf(src):
            # A Maya operation never relies on a Blender install: a glTF converts
            # through the built-in converter alone, whatever is installed.
            if not os.path.isfile(src):
                raise FileNotFoundError(f"glTF not found: {src}")
            self._step(relay, 0, 0, 1, "Converting the glTF")
            got = self._cached_gltf_conversion(src, use_cache=use_cache, script_opts=script_opts, up_axis=up_axis)
            converter = "pythontk"
        else:
            script_opts["up_axis"] = up_axis
            got = self._cached_conversion(
                src,
                use_cache=use_cache,
                timeout=timeout,
                script_opts=script_opts,
                on_output=relay.reader(0, "Blender"),
            )
            converter = "Blender"
        imported = self._import_converted(got, relay, by=converter, cleanup=cleanup, **landing)
        self.logger.info(f"Imported {len(imported)} object(s) from {src_path}.")
        return imported

    def import_payload(
        self,
        payload_path: str,
        *,
        fbx_options: Optional[Dict[str, Any]] = None,
        shader_type: str = "auto",
        scene_settings: Union[bool, str] = "auto",
        scene_data: bool = True,
        progress: Optional[Callable[[int, int, str], Any]] = None,
        media_home: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
    ) -> List[str]:
        """Import the payload at *payload_path* and finish what a plain import of it
        cannot; return the transforms created.

        The ONE reader of a Blender payload, whichever way it came: a pull
        (:meth:`import_scene`), the bake (``_bake_scene.py``, in a headless mayapy), a
        send and a saved scene (blendertk's receiving templates). Mirror of blendertk's
        ``MayaSceneImport.import_payload``. Two kinds of file come here:

        * a ``.ma``, blendertk's of a Blender scene or ``ptk.MeshConvert.gltf_to_ma``'s of
          a glTF, whose nodes are Maya's own. What is left to do for it is what needs this
          scene or Maya itself, said in its manifest (``ptk.HandoffManifest``): the clock,
          the settings of a light only its renderer has,
          the custom attributes with a way of their own to be made, a material that asks
          for another shader, the clips that do not play, and the scene's shots and
          emissive groups;
        * an FBX, which says nothing beside its own nodes: the neutral importer's whole
          (:class:`mayatk.SceneImport`, whose reader puts right what Maya's importer
          leaves wrong of it), with no step of the transfer.

        The landing is one file operation, as Maya's own import is. Maya's import
        clears the undo queue and cannot be undone (measured), so nothing the replay
        does is recorded: an edit left on the queue was a Ctrl+Z that unpicked the
        import (a texture pointed back into temp, an escaped name restored). Nor is any of it left half done:
        a stop is honored until the payload lands, and from then on each step that
        fails is logged and skipped, so the scene holds the whole import or none.

        Parameters:
            payload_path: The ``.ma``, or a file :class:`mayatk.SceneImport` reads.
            fbx_options, shader_type, scene_settings, scene_data, reduce_keys: As
                :meth:`import_scene`.
            progress: ``progress(done, total, text) -> bool``, called before each step
                and once at the end; ``False`` asks to stop. Before the payload lands that raises
                :class:`pythontk.OperationCancelled` with nothing imported; once it
                has landed, the landing finishes and the request is logged.
            media_home: Where the textures the import would read from temp
                (a glTF's unpacked images, an FBX's extracted ``.fbm``) are
                copied, the new file nodes repointed there
                (``SceneImport.rehome_temp_media``) -- a saved scene must not name a
                file the temp sweep reclaims. ``None`` leaves them.

        Raises:
            RuntimeError: The manifest is of a version this reader does not
                read (``ptk.Sidecar.refused``, naming both numbers); nothing
                was imported.
            pythontk.OperationCancelled: *progress* asked to stop before the payload
                landed; nothing was imported.
        """
        import maya.cmds as cmds
        from mayatk.core_utils._core_utils import CoreUtils

        files_before = set(cmds.ls(type="file") or [])
        if not payload_path.lower().endswith(".ma"):
            # A file Maya reads itself is the neutral importer's, whole: no document and
            # no step of the transfer, so it lands as any other caller's import of it.
            return SceneImport(log_level=self.logger.level).import_scene(
                payload_path,
                scene_settings=scene_settings,
                reduce_keys=reduce_keys,
                progress=progress,
                fbx_options=fbx_options,
                media_home=media_home,
            )
        # First: an unknown level is a setup to fix, before anything is imported.
        level = self.SCENE_HOST.normalize_optimize_level(reduce_keys)
        adopt_scene = self._adopts(scene_settings)
        its_place = adopt_scene or self._adopts("auto")  # this scene takes the sender's place
        manifest = self._read_manifest(payload_path)
        # Every node from before the pull, so the records land on what it made.
        nodes_before = self._standing()
        # What Maya's importer is handed: Maya opens files through the
        # ANSI code page, and the payload sits under %TEMP% ("File not found" under
        # a Cyrillic TEMP on cp1252). The 8.3 form where that differs.
        maya_path = ptk.AppLauncher.ansi_safe_path(payload_path)
        carriers = _CarrierLanding(self.logger)

        def scene(landing: Any) -> None:
            nodes = self._import_ma(maya_path, fbx_options)
            # Its housekeeping is this step's: a carrier taken or a clip parked removes
            # nodes, so both are done before a path or a name is read off what landed.
            nodes = landing.attempt("Taking its records", lambda: carriers.take(nodes, its_place)) or nodes
            nodes = landing.attempt("Parking its other clips", lambda: carriers.park(nodes, payload_path)) or nodes
            landing.kept["nodes"] = nodes
            # Each transform by its path as the importer made it (``_landed_paths``):
            # what the lights section's paths name, read before a later step renames.
            landing.kept["paths"] = self._landed_paths(nodes)
            landing.objects = self._transforms(nodes)

        def media(landing: Any) -> None:
            fresh = [n for n in cmds.ls(type="file") or [] if n not in files_before]
            SceneImport.rehome_temp_media(fresh, media_home)

        # The landing: the steps, their order, their gates and what a failure costs are
        # ``ptk.SceneLanding.STEPS`` (blendertk's importer registers its parts on the same
        # rows); here is only what does each step in Maya. Each after the scene is
        # fidelity: said and skipped where it fails, never the import.
        landing = ptk.SceneLanding(
            manifest,
            parts={
                "scene": scene,
                "materials": lambda landing: _MaterialLanding(self.logger).rebuild(
                    landing.manifest, landing.kept["nodes"], shader_type=shader_type, media_home=media_home
                ),
                # A document with no ``scene`` section leaves the clock as it is.
                "clock": lambda landing: self._adopt_scene(landing.manifest, maya_path),
                "lights": lambda landing: _LightLanding(self.logger).build(landing.manifest, landing.kept["paths"]),
                "channels": lambda landing: self._key_custom_attributes(landing.manifest, landing.objects),
                "keys": lambda landing: SceneImport.thin_keys(landing.objects, level, self.logger),
                # Onto every node the pull added.
                "records": lambda landing: self._apply_scene_data(landing.manifest, self._landed(nodes_before)),
                # A records carrier the import left beside the scene's own (the one a
                # send took there, come home) is settled as an open settles it -- one
                # holding nothing the scene's own lacks goes, another is named.
                "settle": lambda landing: carriers.settle(),
                "media": media,
            },
            options={
                "adopt_clock": adopt_scene,
                "scene_data": scene_data,
                "channels": scene_data
                and bool((manifest.get(ptk.HandoffManifest.SHOTS) or {}).get(ptk.ShotTransfer.CHANNELS_KEY)),
                "reduce_keys": level,
                "media_home": media_home,
            },
            logger=self.logger,
        )
        with CoreUtils.undo_disabled(), self._beside_the_session():
            return landing.run(progress)

    @staticmethod
    @contextmanager
    def _beside_the_session() -> Iterator[None]:
        """Make what is made in the root namespace, whichever is current: that, and the
        selection, are as they were when it ends."""
        import maya.cmds as cmds

        current, selection = cmds.namespaceInfo(currentNamespace=True), cmds.ls(selection=True, long=True)
        cmds.namespace(set=":")
        try:
            yield
        finally:
            if cmds.namespace(exists=f":{current}"):
                cmds.namespace(set=f":{current}")
            selection = cmds.ls(selection)
            cmds.select(selection, replace=True) if selection else cmds.select(clear=True)

    @staticmethod
    def release_payload(payload_path: str) -> bool:
        """Remove the hand-off at *payload_path* (its file and everything written
        beside it under its name) now that the open scene has it; did it go?

        Called by the script the sending app launched, the one reader that knows
        when it is done (``ptk.TempArtifacts.reclaim``). Kept whole where the
        scene still opens a file of it: a texture no project took in
        (``SceneImport.rehome_temp_media``). Mirror of blendertk's
        ``MayaSceneImport.release_payload``."""
        import maya.cmds as cmds

        return ptk.TempArtifacts.reclaim(
            payload_path, still_read=cmds.file(query=True, list=True) or ()
        )

    #: The largest deviation an ``"extremes"`` key reduction may leave on a curve, by
    #: its type: the neutral importer's (``SceneImport.KEY_REDUCTION_MAX_ERROR``).
    KEY_REDUCTION_MAX_ERROR = SceneImport.KEY_REDUCTION_MAX_ERROR

    @staticmethod
    def _step(
        relay: "ptk.ProgressRelay", stage: int, done: int, total: int, text: str
    ) -> None:
        """Report an in-process step into *relay*; a stop request raises between steps."""
        if relay.report(stage, done, total, text) is False:
            raise ptk.OperationCancelled(f"Import stopped before: {text}")

    @staticmethod
    def _standing(**kinds: Any) -> Set[str]:
        """The UUID of each node the scene holds now (of *kinds*, ``ls``'s
        filters). Named, so ``ls`` answers UUIDs: with no node named it lists
        names, measured, and a name a later node of the same name lengthens
        would read as new."""
        import maya.cmds as cmds

        names = cmds.ls(long=True, **kinds)
        return set(cmds.ls(names, uuid=True) or []) if names else set()

    @classmethod
    def _landed(cls, before: Iterable[str]) -> List[str]:
        """What a pull landed, by long name: each transform whose UUID is not
        in *before* (``_standing``)."""
        import maya.cmds as cmds

        ids = sorted(cls._standing(type="transform") - set(before))
        return sorted(set(cmds.ls(ids, long=True) or [])) if ids else []

    @staticmethod
    def _landed_paths(nodes: List[str]) -> List[Tuple[Any, Tuple[str, ...]]]:
        """``(handle, path)`` for each transform among *nodes*: its DAG path as
        the importer landed it, each name's namespace dropped (an import
        namespace never travels), its handle
        (``CoreUtils.node_handles``) tracking it through the renames, merges and
        collapses the replay makes after."""
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils

        out = []
        for node in cmds.ls(nodes, long=True, type="transform") or []:
            handles = CoreUtils.node_handles([node])
            if handles:
                path = tuple(n.rsplit(":", 1)[-1] for n in node.split("|") if n)
                out.append((handles[0], path))
        return out

    # ------------------------------------------------------------------ bake
    @property
    def mayapy_path(self) -> Optional[str]:
        """The headless ``mayapy`` used for the bake — this host's own interpreter.

        Unlike :attr:`blender_path` (a foreign app, discovered through an ``AppSpec``),
        the bake runs the SAME Maya the panel runs in, so the interpreter ships beside
        the running binary: ``sys.executable``'s ``bin`` dir, else ``MAYA_LOCATION/bin``.
        """
        if not self._mayapy_path:
            candidates = []
            if sys.executable:
                candidates.append(os.path.dirname(sys.executable))
            location = os.environ.get("MAYA_LOCATION")
            if location:
                candidates.append(os.path.join(location, "bin"))
            name = "mayapy.exe" if os.name == "nt" else "mayapy"
            for directory in candidates:
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    self._mayapy_path = candidate
                    break
            else:
                self._mayapy_path = shutil.which("mayapy")
        return self._mayapy_path

    @mayapy_path.setter
    def mayapy_path(self, value: Optional[str]) -> None:
        self._mayapy_path = value

    def require_mayapy(self) -> str:
        """Return :attr:`mayapy_path` or raise an error naming what's missing."""
        mayapy = self.mayapy_path
        if not mayapy:
            raise FileNotFoundError(
                "No mayapy interpreter found for the bake (not beside sys.executable, "
                "not under MAYA_LOCATION/bin, not on PATH). Set "
                "BlenderSceneImport.mayapy_path."
            )
        return mayapy

    def render_bake_script(
        self,
        src_path: str,
        out_path: str,
        info: Optional[Mapping[str, str]] = None,
        media_home: Optional[str] = None,
        project: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = None,
    ) -> str:
        """Render the Maya-side bake script (exposed for tests/preview). *info* is written into the bake as ``fileInfo``
        (:data:`BAKE_INFO_SOURCE` / :data:`BAKE_INFO_KEY`); *media_home* is where
        the bake's textures that live in temp are copied (``import_payload``);
        *project* is the host project the child opens before it imports, so
        what it resolves from "the scene's project" lands there, never in the
        user's default Maya project; *reduce_keys* as :meth:`bake_scene`, resolved
        to its level's name here."""
        return ptk.ScriptTemplate.render_template(
            _BAKE_TEMPLATE,
            {
                # child_path: forward slashes, and the 8.3 form of any folder the
                # ANSI code page cannot hold -- mayapy opens files through it.
                "SRC_FILE": ptk.ScriptTemplate.child_path(src_path),
                "OUT_MA": ptk.ScriptTemplate.child_path(out_path),
                # The save's part, renamed to OUT_MA last (ScriptRunner.part_path).
                "OUT_PART": ptk.ScriptTemplate.child_path(
                    ptk.ScriptRunner.part_path(str(out_path))
                ),
                "BAKE_INFO": repr(dict(info or {})),
                "MEDIA_HOME": (
                    ptk.ScriptTemplate.child_path(media_home) if media_home else ""
                ),
                "PROJECT": ptk.ScriptTemplate.child_path(project) if project else "",
                "REDUCE_KEYS": repr(self.SCENE_HOST.normalize_optimize_level(reduce_keys)),
                # The child is the same Maya build, so the parent's importable set
                # is valid there -- this is what makes the shared manifest replay
                # (mayatk in the child) reliable rather than best-effort.
                #
                # Minus the parent's OWN interpreter directories: that assumption
                # holds only while the parent IS this app, and driven from a
                # workspace venv the parent's stdlib would land AHEAD of the
                # child's (measured: a bake dying on `ModuleNotFoundError:
                # _sha512`). Dropping them is inert in production -- the child has
                # its own copies -- so one call serves both cases.
                # Roots FIRST, then the rest of the parent's set: the parent may
                # only be able to import mayatk through its own site-packages
                # (an editable install contributing to a namespace package), which
                # the filter below drops -- so the roots are named explicitly.
                "EXTRA_SYS_PATH": repr(
                    ptk.HandoffBridge.import_roots("mayatk", "pythontk")
                    + ptk.HandoffBridge.child_sys_path()
                ),
            },
        )

    @classmethod
    def _media_home(cls, src: str, project: str) -> str:
        """Where the textures an import or bake of *src* would read from temp go:
        the project's texture folder, ``<sourceimages>/<source stem>/``
        (``FbxUtils._source_media_dir``, the one convention for a source's
        media)."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        return FbxUtils._source_media_dir(src, project)

    @classmethod
    def _current_bake(
        cls,
        src_path: str,
        project: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
        **script_opts: Any,
    ) -> Optional[str]:
        """The project's bake of *src_path* when it holds the source as it is NOW
        (what :meth:`bake_scene` would reuse), else None. A reference reading any
        other version reads an old file, or one an older bake format made."""
        src = cls._absolute(src_path)
        if not os.path.isfile(src):
            return None
        try:
            root = cls._bake_project(project)
        except RuntimeError:
            return None
        level = cls.SCENE_HOST.normalize_optimize_level(reduce_keys)
        return cls._bakes().current(src, root, cls._bake_key(src, script_opts, level))

    def _adopt_scene(self, manifest: Any, payload_path: str) -> None:
        """Take the source's clock, and the up axis a ``.ma`` says it was written in: Maya
        turns none it opens, so a Y-up scene would lie down in a Z-up session."""
        import maya.cmds as cmds

        self._apply_scene_manifest(manifest)
        up = self.bake_info(payload_path).get(ptk.MaEval.UP)
        if up and up != cmds.upAxis(query=True, axis=True):
            cmds.upAxis(axis=up, rotateView=True)

    @classmethod
    def bake_info(cls, baked_path: str) -> Dict[str, str]:
        """The ``fileInfo`` records of the ``.ma`` at *baked_path*, read from its
        header without opening it (``{}`` when unreadable or not a ``.ma``:
        ``ptk.MaFile.file_info``).

        A bake carries :data:`BAKE_INFO_SOURCE` and :data:`BAKE_INFO_KEY`.
        """
        return ptk.MaFile.file_info(baked_path)

    @classmethod
    def stamp_bake_info(cls, baked_path: str, info: Mapping[str, str]) -> None:
        """Write *info* into the ``.ma`` *baked_path*'s header as ``fileInfo``
        records, replacing the same keys -- for a bake that was made without
        them (a temp bake re-homed into the project: :meth:`rehome_bake`).
        Every other byte of the file is kept (``ptk.MaFile.stamp_file_info``).

        Raises:
            OSError: The file could not be rewritten (it is left as it was).
            ValueError: A value the file's codeset cannot spell.
        """
        ptk.MaFile.stamp_file_info(baked_path, info)

    @staticmethod
    def _rehome_ma_media(baked_path: str, media_home: str, project: str) -> int:
        """Copy every texture the ``.ma`` *baked_path*'s file nodes name in temp
        into *media_home* and rewrite those lines to name the copy -- what
        ``SceneImport.rehome_temp_media`` does to a live import, for a bake on disk.
        A texture already in *project*, or gone, is left as it is. Returns how
        many lines changed."""
        copied: Dict[str, str] = {}

        def home(path: str) -> Optional[str]:
            if not (path and os.path.isfile(path) and ptk.TempArtifacts.contains(path)):
                return None
            if ptk.FileUtils.is_under(path, project):
                return None
            return ptk.FileUtils.copy_into(path, media_home, copied)

        return ptk.MaFile.repath_textures(baked_path, home)

    def rehome_bake(
        self, baked_path: str, project: Optional[str] = None
    ) -> Optional[str]:
        """The project bake standing in for the bake *baked_path* that lives in
        temp (a bake made before 2026-10-13), or None when it has no source.

        The project's slot for its source when that already holds a bake, else
        a copy of *baked_path* moved into the slot with its source recorded
        (no key: the next bake of the source replaces it), every texture its
        file nodes name in temp -- which the age sweep deletes -- copied to the
        source's media folder (:meth:`_media_home`) and named there
        (:meth:`_rehome_ma_media`). The caller repoints its reference there
        (:meth:`ReferenceManager.follow_bake_sources`).
        """
        source = self.bake_source(baked_path)
        if not source or not os.path.isfile(baked_path):
            return None
        root = self._bake_project(project)

        def _copy(baked: str, out: str, info: Dict[str, str]) -> None:
            shutil.copyfile(baked, out)
            self._rehome_ma_media(out, self._media_home(source, root), root)
            self.stamp_bake_info(out, info)

        return self._bakes().rehome(baked_path, root, _copy)

    # ------------------------------------------------------------------ Maya side
    @staticmethod
    def _transforms(nodes: List[str]) -> List[str]:
        """The transform subset of *nodes* (behavior parity: blendertk's
        ``import_scene`` returns Blender objects, i.e. transform-level items)."""
        import maya.cmds as cmds

        return cmds.ls(nodes, type="transform") or []

    def _import_ma(self, ma_path: str, options: Optional[Dict[str, Any]] = None) -> List[str]:
        """Import the ``.ma`` at *ma_path* into the current scene and return ALL new
        nodes; *options* are ``cmds.file`` flags. Into the root namespace, named so: each
        node keeps its name there, a clash numbered, where Maya's plain import puts the file's
        name before a clash and renames a shape called as another's parent is (a skin's
        ``tubeShape1Orig`` under ``tube1``). A name of Maya's own (``persp``) is
        numbered as any other is. The clock it would open with is left out, and so is what a
        plug-in this Maya lacks made, said in the log."""
        import maya.cmds as cmds

        from mayatk.env_utils.ma_saving import MaSaving

        flags = {"type": "mayaAscii", "ignoreVersion": True, "namespace": ":", "mergeNamespacesOnClash": True, **(options or {})}
        nodes = cmds.file(ma_path, i=True, returnNewNodes=True, **flags) or []
        scripts = cmds.ls(nodes, type="script") or []
        if scripts:
            cmds.delete(scripts)
            nodes = [node for node in nodes if node not in scripts]
        left = MaSaving.drop_unknown(nodes)
        if left:
            self.logger.warning(" ".join(left))
            nodes = cmds.ls(nodes) or []
        return nodes

    @classmethod
    @ptk.Deprecation.parameter(
        "joints",
        drop=True,
        remove_in="0.41.0",
        since="2026-12-07",
        reason="It folds around joints alone: an import reads an object and its shape as one.",
    )
    def collapse_nested_levels(cls, nodes: List[str]) -> int:
        """Remove the transform a round trip leaves around a skeleton's root joint,
        from those among *nodes*; return how many went.

        A tool of its own: a pull lands a skeleton at the level it stood at, so none
        calls it. It stays while its notice runs.

        What qualifies is narrow, and every clause is load-bearing:

        * the transform has exactly ONE child, a ``joint``, of the SAME short name:
          Blender's object names are unique, so a pair whose names differ at all is
          two authored objects. The same rule keeps out the group the FBX export
          flatten deliberately builds (``<mesh>_skeleton_GRP`` holding
          ``<mesh>_skeleton``),
        * it is INERT: its local matrix within ``_INERT_TOLERANCE`` of identity,
          every key held at its channel's default within the same tolerance (the
          carriers' float noise), no user attributes, not hidden. It may carry a
          show/hide track: its single child inherits it anyway, so the track moves
          onto the joint -- or goes, when the joint already carries the same one
          (the visibility replay keys every node of a name) -- and a joint with a
          different track, or a hidden or otherwise driven one, keeps its wrapper.

        Only the transform ever goes: dissolving the joint instead would lift its
        chain under a transform and take the skeleton's root with it. So this cannot
        move, reveal or hide anything, and a scene with nothing nested is untouched.
        """
        import maya.cmds as cmds

        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.xform_utils.matrices import Matrices

        def visibility_curve(node: str) -> Optional[str]:
            curves = cmds.listConnections(
                f"{node}.visibility", source=True, destination=False, type="animCurve"
            )
            return curves[0] if curves else None

        def keys(curve: str) -> List[Tuple[float, float]]:
            times = cmds.keyframe(curve, query=True, timeChange=True) or []
            values = cmds.keyframe(curve, query=True, valueChange=True) or []
            return [(round(t, 6), round(v, 6)) for t, v in zip(times, values)]

        def inert(node: str) -> bool:
            if not Matrices.places_nothing(node, _INERT_TOLERANCE):
                return False
            # Keys held at the channel's default are the carriers' float noise; any
            # other curve moves the node -- except a show/hide track, which is
            # handed down instead (:func:`hand_down_visibility`).
            curves = set(AnimUtils.objects_to_curves([node]))
            moving = curves - set(
                AnimUtils.get_static_curves([node], value_tolerance=_INERT_TOLERANCE)
            )
            spared = visibility_curve(node)
            if moving - {spared}:
                return False
            # A hidden level hides its subtree: removing it would UNHIDE what it
            # holds (the USD route lands a hidden object's prim as visibility off).
            if spared not in moving and not cmds.getAttr(f"{node}.visibility"):
                return False
            return not (cmds.listAttr(node, userDefined=True) or [])

        def hand_down_visibility(wrapper: str, child: str) -> bool:
            """Give *child* the wrapper's show/hide track; False when it cannot. A
            track that never hides is noise and goes with the wrapper."""
            curve = visibility_curve(wrapper)
            if curve is None or AnimUtils.get_static_curves(
                [curve], value_tolerance=_INERT_TOLERANCE
            ):
                return True
            own = visibility_curve(child)
            if own is not None:
                return keys(own) == keys(curve)  # the same track: the wrapper's goes
            if cmds.listConnections(
                f"{child}.visibility", source=True, destination=False
            ) or not cmds.getAttr(f"{child}.visibility"):
                return False  # driven by something else, or hidden in its own right
            cmds.connectAttr(f"{curve}.output", f"{child}.visibility", force=True)
            return True

        def delete_level(level: str) -> None:
            # Its noise curves go with it rather than lingering as orphans -- but
            # only a curve that drove nothing else (a handed-down track survives).
            curves = AnimUtils.objects_to_curves([level])
            cmds.delete(level)
            orphans = [
                curve
                for curve in curves
                if cmds.objExists(curve)
                and not cmds.listConnections(curve, source=False, destination=True)
            ]
            if orphans:
                cmds.delete(orphans)

        removed = 0
        # Deepest first: collapsing an inner level leaves the outer pair intact and
        # still addressable, where the reverse invalidates the paths below it.
        for node in sorted(
            cmds.ls(nodes, type="transform", long=True) or [],
            key=lambda path: -path.count("|"),
        ):
            if not cmds.objExists(node) or cmds.nodeType(node) != "transform":
                continue
            children = cmds.listRelatives(node, children=True, fullPath=True) or []
            if len(children) != 1 or cmds.nodeType(children[0]) != "joint":
                continue
            child = children[0]
            if node.rsplit("|", 1)[-1] != child.rsplit("|", 1)[-1]:
                continue
            try:
                if inert(node) and hand_down_visibility(node, child):
                    # RELATIVE: the parent being identity makes the child's own
                    # local values already world-correct under the grandparent, and
                    # a non-relative reparent would RECOMPUTE and write them --
                    # which fights a keyed channel for no gain.
                    #
                    # The wrapper still HOLDS the child's name at this moment, so
                    # Maya uniquifies the child on the way out ("X" -> "X1"). It
                    # takes its own name back once the wrapper is gone -- without
                    # this the collapse silently renames the very objects it is
                    # meant to leave untouched, and every later by-name replay
                    # misses them.
                    wanted = child.rsplit("|", 1)[-1]
                    parents = cmds.listRelatives(node, parent=True, fullPath=True)
                    if parents:
                        moved = cmds.parent(child, parents[0], relative=True)
                    else:
                        moved = cmds.parent(child, world=True, relative=True)
                    moved = (cmds.ls(moved[0], long=True) or moved)[0]
                    delete_level(node)
                    if moved.rsplit("|", 1)[-1] != wanted:
                        cmds.rename(moved, wanted)
                else:
                    continue
                removed += 1
            except RuntimeError as error:  # locked/referenced -- never fatal
                cls.logger.debug(f"Wrapper collapse skipped for {node}: {error}")
        if removed:
            cls.logger.info(
                f"Collapsed {removed} redundant transform level(s) a round trip "
                "left around a skeleton."
            )
        return removed

__all__ = ["BlenderSceneImport"]
