# !/usr/bin/python
# coding=utf-8
import html
import os
import re
import shutil
import logging
import contextlib
from typing import (
    Optional,
    Dict,
    Any,
    FrozenSet,
    List,
    Iterable,
    Iterator,
    Callable,
    NamedTuple,
    Tuple,
    Set,
)

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    om = cmds = mel = None

import pythontk as ptk

from mayatk.core_utils.plugins._plugins import Plugins

logger = logging.getLogger(__name__)


class _BracketDepth:
    """Class-attribute view of the process-wide export-bracket depth.

    Reads answer from :meth:`FbxUtils._bracket_state`, so every copy of the
    class a reload leaves behind reports the same number; writes go through
    :meth:`FbxUtils._bracket_depth_add` (assigning the attribute would replace
    this descriptor).
    """

    def __get__(self, obj, owner=None) -> int:
        return FbxUtils._bracket_state()["depth"]


class _AutoTakesIds:
    """Class-attribute view of the process-wide auto-export callback ids.

    Same reason as :class:`_BracketDepth`, one step further. A live dev reload
    rebinds this class AND ``ScriptJobManager`` -- whose singleton is a CLASS
    attribute, so the new manager holds none of the previous copy's
    subscriptions. The install path's reload guard unsubscribed through that
    manager and therefore removed nothing, leaving Maya firing BOTH copies'
    ``kBeforeExport`` callbacks: measured, every preparer ran twice per export
    after one reload. Holding the raw callback ids where a reload cannot reach
    lets the incoming copy remove the outgoing one's callbacks by id, which
    needs no surviving object at all.

    Writes go through :meth:`FbxUtils._set_auto_takes_ids`; assigning the
    attribute would replace this descriptor.
    """

    def __get__(self, obj, owner=None) -> tuple:
        return tuple(FbxUtils._bracket_state()["auto_takes_ids"])


class FbxUtils(ptk.HelpMixin):
    """Low-level utilities for FBX import/export operations in Maya.

    This module owns the MEL-level FBX commands (plugin loading, preset
    application, option setting, and the ``cmds.file`` import/export call).
    Higher-level orchestration (task management, UI, logging to files,
    namespace sandboxing) belongs in ``SceneExporter``, ``NamespaceSandbox``
    or calling code.
    """

    _AUTO_TAKES_OWNER = "fbx.auto_takes"  # stable owner key for SJM teardown
    #: (before_id, after_id) when the hook is active -- process-wide, so a
    #: reload can still find and remove the previous copy's callbacks.
    _auto_takes_ids = _AutoTakesIds()
    _explicit_auto_takes = False  # enable_auto_takes() with no producer or stager
    # Exporter state captured by apply_takes, restored by reset_takes:
    # (bake_enabled, bake_start, bake_end, animation_flipped, resample_prior),
    # or None when nothing is pending. The fourth member is whether
    # apply_takes had to turn the Animation include group
    # (:attr:`ANIMATION_INCLUDE_PROPERTY`) ON -- it has to guarantee that or
    # every other member is a no-op. Recorded as the CHANGE rather than the
    # prior value so the restore writes only what was actually changed; the
    # fifth likewise -- Resample All's value before apply_takes changed it,
    # None when it did not.
    _saved_bake_state = None

    # Sensible defaults applied by import_scene when no options are supplied.
    # Only commands that exist on Maya 2025 are listed — materials/textures
    # import unconditionally (there is no FBXImportMaterials command). Callers
    # override via ``options``.
    _DEFAULT_IMPORT_OPTIONS = {
        "FBXImportMode": "add",
        "FBXImportConvertDeformingNullsToJoint": True,
        "FBXImportMergeAnimationLayers": True,
        "FBXImportConstraints": True,
        "FBXImportCameras": True,
        "FBXImportLights": True,
        "FBXImportGenerateLog": False,
        "FBXImportUpAxis": "y",
    }

    #: Where :meth:`import_scene` parks a take that disagrees with the takes it
    #: plays: ``(module, class, classmethod)`` naming the store whose
    #: ``stash(targets=, label=, metadata=)`` keeps it -- Key Stash. Resolved
    #: lazily (:meth:`_resolve_row`), as :attr:`PRODUCERS` are: the store sits
    #: in a layer above this one, and a store that cannot be imported leaves the
    #: take out with a warning instead of failing the import.
    TAKE_STASH: Tuple[str, str, str] = (
        "mayatk.anim_utils.key_stash._key_stash",
        "KeyStash",
        "active",
    )

    #: The tool code this module reaches, one ``(module, class, method)`` row
    #: per role, resolved lazily (:meth:`hook`): a tool that moves out of this
    #: library takes its row with it and registers it as an entry point
    #: (``ptk.SceneRecords.hook_row``), so these calls never import upward.
    HOOKS: Dict[str, Tuple[str, str, str]] = {
        "take_stash": TAKE_STASH,
        "deformation": ("mayatk.anim_utils.deformation", "Deformation", "over"),
        "dependency_dirs": ("mayatk.light_utils.lightmap_baker.lightmap_records", "LightmapRecords", "search_dirs"),
        "shadow_planes": ("mayatk.rig_utils.shadow_rig._shadow_rig", "ShadowRig", "find_shadow_planes"),
        "mangled_names": ("mayatk.core_utils.diagnostics.scene_diag", "SceneDiagnostics", "repair_mangled_names"),
        "offset_fold": ("mayatk.anim_utils.smart_bake._smart_bake", "SmartBake", "fold_offsets"),
        "stated_fades": ("mayatk.rig_utils.shadow_rig._shadow_rig", "ShadowRig", "stated_fades"),
    }

    @classmethod
    def hook(cls, role: str) -> Optional[Callable]:
        """The callable :attr:`HOOKS` names for *role*, else the one an installed
        package registers for :attr:`HOST`; ``None`` when neither resolves (the
        caller then does without it, as for an unimportable producer)."""
        row = ptk.SceneRecords.hook_row(cls.HOOKS.get(role), cls.HOST, role)
        resolved = cls._resolve_row(f"Hook {role!r}", *row) if row else None
        return resolved[0] if resolved else None

    @staticmethod
    def load_plugin():
        """Ensure the fbxmaya plugin is loaded, its writes under :meth:`install_asset_content`."""
        Plugins.load("fbxmaya")
        FbxUtils.install_asset_content()

    @staticmethod
    def media_write_root() -> str:
        """The folder an FBX write wrapped in :meth:`embed_media_write_cwd`
        resolves a relative texture path from: the workspace root while the
        live FBX settings embed media (and the root exists), else the process
        CWD. The one rule the write and a check that probes ahead of it share,
        so the two never disagree.
        """
        try:
            embed = bool(mel.eval("FBXExportEmbeddedTextures -q"))
        except Exception:
            embed = False
        ws_root = cmds.workspace(query=True, rootDirectory=True) if embed else ""
        return ws_root if ws_root and os.path.isdir(ws_root) else os.getcwd()

    @staticmethod
    @contextlib.contextmanager
    def embed_media_write_cwd():
        """Yield with the process CWD at :meth:`media_write_root` (the
        workspace root when the live FBX settings embed media); restore the
        caller's CWD afterward.

        The fbxmaya plugin locates embed-media textures with plain OS path
        resolution — relative ``fileTextureName`` values resolve against the
        process CWD, never the workspace (probe-proven 2026-08-04: with a
        correct workspace and a foreign CWD every relative texture is silently
        dropped from the embed; with a foreign workspace and the CWD at the
        project root, embedding succeeds).  GUI Maya never chdirs on Set
        Project, so any embed-media write with project-relative texture paths
        needs this.  Wrap the actual FBX write (``cmds.file(type="FBX
        export")`` or MEL ``FBXExport``) *after* presets/options are applied,
        since the gate queries the live ``FBXExportEmbeddedTextures`` value.
        No change when embedding is off or the workspace root is unavailable.
        """
        original_cwd = os.getcwd()
        try:
            os.chdir(FbxUtils.media_write_root())
            yield
        finally:
            os.chdir(original_cwd)

    #: What asks and sets each export option, in the plug-in's order: filled once a
    #: session (:meth:`_session_options`).
    _option_commands: Tuple[str, ...] = ()

    #: The plug-in's units property, and each of its choices as
    #: ``FBXExportConvertUnitString`` takes it.
    _UNITS_PROPERTY = '"Export|AdvOptGrp|UnitsGrp|UnitsSelector"'
    _UNITS = {
        **{"Millimeters": "mm", "Centimeters": "cm", "Decimeters": "dm", "Meters": "m", "Kilometers": "km"},
        **{"Inches": "In", "Feet": "ft", "Yards": "yd", "Miles": "mi"},
    }

    @classmethod
    @contextlib.contextmanager
    def session_options_kept(cls):
        """The plug-in's export options back after the block as it found them. They
        outlive the call that sets them, so a write that sets its own inside a block
        leaves none to the session's next: Export Scene without skins left every later
        export without them.

        Not the plug-in's own ``FBXPushSettings`` / ``FBXPopSettings``: those go through
        one file every Maya of the account shares, so two that write at once take each
        other's options.
        """
        cls.load_plugin()
        was = cls._session_options()
        try:
            yield
        finally:
            cls._put_options_back(was)

    @classmethod
    def _session_options(cls) -> Dict[str, Any]:
        """The value of each export option, by the command that asks and sets it: every
        property the plug-in lists, and the two values that are none. Its list
        (``FBXProperties``) is only printed, so it is taken from what Maya prints; asked
        while the import take is -1 (:meth:`_default_import_take`), it can end Maya."""
        if not cls._option_commands:
            import maya.api.OpenMaya as om

            printed: List[str] = []
            quiet = {name: cmds.scriptEditorInfo(query=True, **{name: True}) for name in ("suppressInfo", "suppressResults")}
            heard = om.MCommandMessage.addCommandOutputCallback(lambda text, *_: printed.append(text))
            try:
                cmds.scriptEditorInfo(**dict.fromkeys(quiet, True))
                mel.eval("FBXImportSetTake -ti 0")
                mel.eval("FBXProperties")
            finally:
                om.MMessage.removeCallback(heard)
                cmds.scriptEditorInfo(**quiet)
                cls._default_import_take()
            paths = re.findall(r"PATH: (Export\|[^\t(]+?)\s*\( TYPE: (?!Alias)", "".join(printed))
            cls._option_commands = (
                *(f'FBXProperty "{path}"' for path in paths),
                *("FBXExportFileVersion", "FBXExportScaleFactor"),
            )
        return {command: mel.eval(f"{command} -q") for command in cls._option_commands}

    @classmethod
    def _put_options_back(cls, was: Dict[str, Any]) -> None:
        """Set each option that is not as in *was* (:meth:`_session_options`), then the
        unit: files are written in one no option states, which only a preset load or
        its command sets. One that will not go back is said, never raised."""
        try:
            for _ in range(2):  # one can reset another: the bake switch, its range
                for command, value in was.items():
                    if value != "" and mel.eval(f"{command} -q") != value:
                        flag = "" if command == "FBXExportScaleFactor" else "-v "  # which it ignores, unsaid
                        mel.eval(f'{command} {flag}"{value}"' if isinstance(value, str) else f"{command} {flag}{value}")
            automatic = was.get(f"FBXProperty {cls._AUTOMATIC_UNITS_PROPERTY}", True)
            unit = "cm" if automatic else cls._UNITS.get(was.get(f"FBXProperty {cls._UNITS_PROPERTY}"), "cm")
            mel.eval(f"FBXExportConvertUnitString {unit}")
        except Exception as error:  # noqa: BLE001 -- the write's own result comes first
            logger.warning("The session's FBX export options were not all put back: %s", error)

    #: Maya's "Referenced Asset Content".
    ASSET_CONTENT = "FBXExportReferencedAssetsContent"

    @classmethod
    def install_asset_content(cls) -> None:
        """Have every FBX the session writes ship the objects of a referenced asset:
        :attr:`ASSET_CONTENT` is turned on before one, a person's own File > Export
        included, and stays on: between that check and the write another tool's check may
        run Maya's idle events or an export of its own, so no moment to put it back is safe.

        A write with it off leaves those objects out, unsaid, and its harm outlives the
        option: the next selection write of a referenced node crashes Maya inside the
        plug-in (Maya 2025, FBX 2020.3.6). Only a new load of the plug-in takes that
        back, and that crashes the next save of a scene which references an FBX. So no
        such write is made. Turned on in the check before an export: in ``kBeforeExport``
        that too crashes. The plug-in's own ``FBXExport`` command (the Game Exporter's
        write) fires neither.

        Installed where a session's UI starts (``MayaUiHandler``), for a person's own
        write may come before any of ours, and at the plug-in's first use by ours
        (:meth:`load_plugin`), for a session without one; never on import. Idempotent."""
        state = cls._bracket_state()
        if state.get("asset_content_ids"):
            return
        import maya.api.OpenMaya as om

        message = om.MSceneMessage
        state["asset_content_ids"] = [
            message.addCheckFileCallback(message.kBeforeExportCheck, cls._asset_content_on),
        ]

    @classmethod
    def _asset_content_on(cls, *_) -> bool:
        """Before an export: :attr:`ASSET_CONTENT` on, and said, once a session. Whatever
        the export writes, for its path does not say: Maya adds ``.fbx`` to one without
        it only later. Never refuses one: Maya takes a check that raises for a refusal."""
        try:
            if not cmds.pluginInfo("fbxmaya", query=True, loaded=True) or cls.export_flag(cls.ASSET_CONTENT):
                return True
            state = cls._bracket_state()
            cls.set_fbx_options({cls.ASSET_CONTENT: True})
            if not state.get("asset_content_said"):
                state["asset_content_said"] = True
                logger.warning(
                    "Referenced Asset Content was off in the FBX options and is turned on. "
                    "Off, the objects of a referenced asset would be left out, and Maya can crash "
                    "in a later export."
                )
        except Exception:  # noqa: BLE001 -- see above
            logger.debug("Referenced Asset Content was not turned on.", exc_info=True)
        return True

    @staticmethod
    def reset_import():
        """Reset the FBX plugin's global IMPORT options to factory defaults.

        Import options are sticky across the session -- whatever the last
        (often interactive) FBX import set silently shapes every later
        ``cmds.file(i=True, type="FBX")``. Call before applying options so an
        import starts deterministic: the import twin of ``FBXResetExport``.
        Note the factory default mode is ``merge`` ("add and update
        animation"), which can retarget animation onto same-named nodes
        already in the scene -- pair with ``FBXImportMode: add`` (the
        :attr:`_DEFAULT_IMPORT_OPTIONS` choice) when pre-existing scene state
        must never be touched.
        """
        FbxUtils.load_plugin()
        mel.eval("FBXResetImport")
        # Maya 2025 / FBX 2020.3.6 quirk (probed 2026-08-14): the factory
        # state ``FBXResetImport`` restores selects the **"No Animation"**
        # import take (``Import|IncludeGrp|Animation|ExtraGrp|Take``), where a
        # fresh session imports the file's last take — so after any reset,
        # every raw FBX import silently drops its animCurves while the attrs
        # themselves land. Re-select the take with index **-1**, which the
        # importer resolves per file at import time (probed 2026-08-17):
        # last take when the file has any (the fresh-session choice, also for
        # multi-take files), and simply "none" for a takeless file. A FIXED
        # index (``-ti 1``, index 0 being the "No Animation" entry) is NOT
        # equivalent: it is a hard requirement at import time, so a file with
        # zero takes — every static-asset export with animation off — aborts
        # with ``FBXImport error: take not found`` and ``cmds.file`` returns
        # NO nodes without raising, silently emptying every later import
        # (the hierarchy-sync "won't load an FBX reference" failure).
        FbxUtils._default_import_take()

    @staticmethod
    def _default_import_take(if_loaded: bool = False) -> None:
        """Leave the importer's sticky take selector at ``-1``, which it
        resolves per file at read time (:meth:`reset_import`): the last take,
        as a fresh session reads it. Any fixed index binds every later read of
        every file -- one past a file's take count reads NOTHING, silently.

        Parameters:
            if_loaded: Only when the plug-in is already loaded -- before a read
                that MAY reach an FBX (a scene that references one): a plug-in
                that loads for it starts at the fresh-session choice anyway.
        """
        if if_loaded and not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            return
        FbxUtils.load_plugin()
        mel.eval("FBXImportSetTake -ti -1")

    @staticmethod
    def reset_export():
        """Reset the FBX plugin's global EXPORT options to factory defaults.

        The twin :meth:`reset_import` already named. Export options are sticky
        across the session in the same way import options are, and the ones
        that leak decide a deliverable's STRUCTURE rather than a detail of it:
        ``FBXExportInstances`` is the measured case -- the substance bridge
        turns it off for its own exports, which is exactly why
        :meth:`MayaExportMixin._fbx_options` pins it back. A writer that pins
        nothing then inherits whatever ran before it, and the same scene
        exported twice in one session ships a different mesh count.

        Call before applying options (or before an unconfigured write) so an
        export starts deterministic. The unit is part of it
        (:attr:`FACTORY_UNIT_OPTIONS`): the plug-in's own reset leaves the
        unit and the scale factor an earlier export chose.
        """
        FbxUtils.load_plugin()
        mel.eval("FBXResetExport")
        FbxUtils.set_fbx_options(FbxUtils.FACTORY_UNIT_OPTIONS)

    #: The unit half of the plug-in's factory state, stated: centimeters,
    #: unscaled. Centimeters is Maya's internal unit, which the plug-in's
    #: Automatic writes whatever the scene works in (a fresh session's file
    #: states centimeters in a meter scene). ``FBXResetExport`` and a preset
    #: load both leave what an earlier export chose (measured 2026-12-12,
    #: Maya 2025 / FBX 2020.3.6: after ``FBXExportConvertUnitString m`` every
    #: later file stated meters and scaled each root node by 0.01, through any
    #: number of resets and loads; the unit properties read the same
    #: throughout), so :meth:`reset_export` and :meth:`load_preset` state it.
    FACTORY_UNIT_OPTIONS = {
        "FBXExportConvertUnitString": "cm",
        "FBXExportScaleFactor": 1.0,
    }

    #: The property a preset's Automatic units checkbox sets.
    _AUTOMATIC_UNITS_PROPERTY = '"Export|AdvOptGrp|UnitsGrp|DynamicScaleConversion"'

    #: A file's axis and unit, stated: Y up, centimeters, unscaled, whatever
    #: the scene's. For a writer whose reader measures in the file's units (a
    #: baker's cage and ray distances), over a preset as over a reset.
    AXIS_UNIT_OPTIONS = {"FBXExportUpAxis": "y", **FACTORY_UNIT_OPTIONS}

    @staticmethod
    def set_fbx_options(options: Dict[str, Any]):
        """Apply FBX export options via MEL commands.

        Maya's FBX setters use inconsistent syntax. Most accept a bare value
        (``FBXExportUpAxis y``); some require ``-v`` (``FBXExportQuaternion
        -v euler``); and a few reject the quoted form entirely — e.g.
        ``FBXExportQuaternion -v "euler"`` errors, only ``-v euler`` works.
        For non-bool values we try bare, then unquoted ``-v``, then quoted
        ``-v`` to cover all observed variants.

        Parameters:
            options: Mapping of FBX MEL command names to values.
        """
        for option, value in options.items():
            if isinstance(value, bool):
                mel.eval(f"{option} -v {'true' if value else 'false'}")
            elif isinstance(value, (int, float)):
                try:
                    mel.eval(f"{option} {value}")
                except RuntimeError:
                    mel.eval(f"{option} -v {value}")
            else:
                try:
                    mel.eval(f'{option} "{value}"')
                except RuntimeError:
                    try:
                        mel.eval(f"{option} -v {value}")
                    except RuntimeError:
                        mel.eval(f'{option} -v "{value}"')

    #: Names a folder that stands in for Maya's user app directory as the
    #: root of a person's FBX presets (:meth:`user_preset_root`): a test
    #: run's, so no run reads a person's edited preset or writes one into
    #: their folder (blendertk's store moves with ``UITK_PRESETS_ROOT``).
    PRESET_ROOT_ENV = "MAYATK_FBX_PRESET_ROOT"

    @classmethod
    def user_preset_root(cls) -> Optional[str]:
        """The root a person's FBX presets live under: Maya's user app
        directory, where the plug-in keeps them in ``FBX/Presets`` and
        artists keep them loose (or the folder :attr:`PRESET_ROOT_ENV`
        names). ``None`` when Maya cannot say."""
        override = os.environ.get(cls.PRESET_ROOT_ENV)
        if override:
            return override
        try:
            return os.path.normpath(cmds.internalVar(userAppDir=True))
        except (AttributeError, RuntimeError):
            return None

    #: The plug-in's own factory export preset, from the plug-in's folder:
    #: the one its editor lists first, stating what ``FBXResetExport`` restores.
    _FACTORY_EXPORT_PRESET = os.path.join(
        "FBX", "Presets", "export", "Autodesk Media and Entertainment.fbxexportpreset"
    )

    @staticmethod
    def export_preset_subdir() -> str:
        """Where the plug-in's own preset editor lists this version's export
        presets, under ``FBX/Presets`` of Maya's user app directory:
        ``<plug-in version>/export``."""
        FbxUtils.load_plugin()
        version = cmds.pluginInfo("fbxmaya", query=True, version=True)
        return os.path.join(version, "export")

    @classmethod
    def write_export_preset(cls, path: str, switches: Dict[str, bool]) -> bool:
        """Write *path* as the plug-in's factory export preset with *switches*
        set: the plug-in has no command that saves a preset, so one of ours is
        its own file with our switches, made on this machine from this plug-in.

        Parameters:
            path: The ``.fbxexportpreset`` to write; its folder is made.
            switches: ``{element: on}``, each an on/off property of the preset
                by its element name (``"Instances"``, ``"EmbedTexture"``).

        Returns:
            Whether the file was written. False, and nothing written, where
            the plug-in ships no factory preset here or that preset states a
            switch other than once.
        """
        cls.load_plugin()
        plugin = cmds.pluginInfo("fbxmaya", query=True, path=True)
        factory = os.path.join(os.path.dirname(plugin), cls._FACTORY_EXPORT_PRESET)
        try:  # newline="": the file's own line endings, read and written
            with open(factory, "r", encoding="utf-8", newline="") as f:
                text = f.read()
        except OSError:
            return False
        for element, on in switches.items():
            text, stated = re.subn(
                rf'(<{re.escape(element)}\b[^>]*\bv=")[01](")',
                rf"\g<1>{int(bool(on))}\g<2>",
                text,
            )
            if stated != 1:
                return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return True

    @staticmethod
    def load_preset(preset_path: str):
        """Load an FBX export preset file.

        Parameters:
            preset_path: Absolute path to the ``.fbxexportpreset`` file.

        Raises:
            FileNotFoundError: If *preset_path* does not exist.
            RuntimeError: If the MEL command fails.
        """
        if not os.path.isfile(preset_path):
            raise FileNotFoundError(f"FBX preset not found: {preset_path}")
        formatted = preset_path.replace("\\", "/")
        mel.eval(f'FBXLoadExportPresetFile -f "{formatted}"')
        FbxUtils._state_loaded_units()
        logger.info(f"Loaded FBX export preset: {formatted}")

    @staticmethod
    def _state_loaded_units() -> None:
        """Finish a preset load's unit: a load leaves the unit and the scale
        factor an earlier export chose, as the plug-in's reset does
        (:attr:`FACTORY_UNIT_OPTIONS`). A preset that names a unit does set
        it, so the unit is stated only where the preset's is Automatic; no
        preset holds a scale factor, so that is always put back."""
        options = dict(FbxUtils.FACTORY_UNIT_OPTIONS)
        try:
            automatic = mel.eval(f"FBXProperty {FbxUtils._AUTOMATIC_UNITS_PROPERTY} -q")
        except RuntimeError:  # a plug-in without the property: its factory unit
            automatic = True
        if not automatic:
            del options["FBXExportConvertUnitString"]
        FbxUtils.set_fbx_options(options)

    @classmethod
    def export(
        cls,
        file_path: str,
        objects: Optional[List] = None,
        preset_file: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
        selection_only: bool = True,
        plan: Optional["FbxUtils.WritePlan"] = None,
        reset: bool = False,
        takes: bool = False,
        records: Optional[Dict[str, str]] = None,
    ) -> str:
        """Export geometry to an FBX file.

        A write that does not bake ships every ``offsetParentMatrix`` folded
        into its node's own channels, and every write ships a node that
        ignores its parent re-anchored under it (:meth:`offsets_folded`), put
        back once the file is written. The written file then takes the repair
        every Maya write takes (:meth:`finish_write`) and ships exactly its
        declared takes, a shotless one declaring what it holds
        (:meth:`drop_undeclared_takes`). The options it is given are this write's
        alone: the session's are back after it (:meth:`session_options_kept`).

        Parameters:
            file_path: Destination ``.fbx`` path (directories are created automatically).
            objects: Nodes to export.  If *None*, the current selection is used.
            preset_file: Optional FBX export preset to load before exporting.
            options: Additional FBX MEL options applied *after* the preset.
            selection_only: If True export selected; if False export entire scene.
            plan: The writer's :meth:`write_plan`, already applied; None reads
                what the settings hold once *preset_file* and *options* are in.
            reset: Start from the plug-in's factory options
                (:meth:`reset_export`), then *preset_file* and *options*: a
                writer that arms nothing first asks for it, so what it does
                not pin is never the session's last export's. Off by default:
                a caller's bake range or take split, set before this call, is
                export state a reset would wipe.
            takes: Split this write by the takes the scene's shots declare
                (:meth:`apply_takes_from_node`), once the settings are in, and
                clear the split after it: what the session hook does for a write
                it sees, for one inside a bracket.
            records: What the file states (:meth:`finish_write`).

        Returns:
            The absolute path of the exported file.

        Raises:
            RuntimeError: On export failure.
        """
        cls.load_plugin()

        file_path = os.path.abspath(os.path.expandvars(file_path))
        if not file_path.lower().endswith(".fbx"):
            file_path += ".fbx"

        export_dir = os.path.dirname(file_path)
        os.makedirs(export_dir, exist_ok=True)

        if objects:
            names = [str(o) for o in objects]
            cmds.select(names, replace=True)

        if selection_only and not cmds.ls(selection=True):
            raise RuntimeError(
                "Export requested for selection, but nothing is selected."
            )

        from mayatk.core_utils._core_utils import CoreUtils

        shipped = None if selection_only else cmds.ls(assemblies=True, long=True) or []
        state = cls._bracket_state()
        state.pop("takes_shipped", None)
        with cls.session_options_kept():
            if reset:
                cls.reset_export()
            if preset_file:
                cls.load_preset(preset_file)
            if options:
                cls.set_fbx_options(options)
            try:
                if takes:
                    cls.apply_takes_from_node()
                # Write from the workspace root when embedding media, so
                # project-relative texture paths resolve exactly as Maya resolves
                # them (see embed_media_write_cwd).
                with ptk.FileUtils.previous_kept(file_path):
                    with cls.write_seen(file_path), cls.embed_media_write_cwd(), cls.offsets_folded(shipped, plan):
                        if selection_only:  # its history and channels stated: see SELECTION_CONTENT
                            CoreUtils.export_selected(file_path, "FBX export", options="v=0;")
                        else:
                            cmds.file(
                                file_path, force=True, options="v=0;", type="FBX export", exportAll=True
                            )
                    # While the write's own options are in: what it says of the file is by them.
                    cls.finish_write(file_path, records=records)
                    # The session hook's after-export step does the rest for a write it saw
                    # (outside a bracket); this one does it for the others, once.
                    took = state.pop("takes_shipped", None)
                    if not (took and ptk.FileUtils.is_same_file(took, file_path)):
                        cls.drop_undeclared_takes(file_path)
                        ptk.FbxMedia.state_presence(file_path, logger=logger)
            finally:
                if takes:
                    cls.reset_takes()
        logger.info(f"Exported FBX: {file_path}")
        return file_path

    @classmethod
    @contextlib.contextmanager
    def write_seen(cls, file_path: str):
        """The block writes *file_path* with ``cmds.file``, or this raises why it did not.
        Maya returns from an export that a check refused, or whose file the session hook
        could not finish, as from one it wrote: what follows then took the file from
        before for the new one."""

        def stamp():
            try:
                found = os.stat(file_path)
            except OSError:
                return None
            return found.st_mtime_ns, found.st_size

        state, was = cls._bracket_state(), stamp()
        state.pop("export_error", None)
        yield
        error = state.pop("export_error", None)
        if error is not None:
            raise error
        if stamp() == was:
            raise RuntimeError(
                "Nothing was written: another tool's check, which Maya runs before every export, refused it."
            )

    @staticmethod
    def finish_write(
        file_path: str,
        logger: Optional[logging.Logger] = None,
        records: Optional[Dict[str, str]] = None,
    ) -> Dict[str, int]:
        """What every Maya FBX write takes before anything reads the file.

        The file first states the scene's records (``ptk.FbxMedia.state_records``):
        a publish composed them (``ptk.ExportSnapshot.compose``) and wrote nothing in
        the scene, so what the scene's own nodes brought into the file is what a tool
        last stored.

        Maya writes a ``(0, 0, 0)`` normal, binormal and tangent for each corner
        of a zero-area face (an extrude never moved), and a reader that checks --
        Substance Painter's (Assimp) -- then drops that mesh's whole normal
        layer, every hard edge with it. :meth:`ptk.FbxMedia.repair_null_normals`
        fills them in the written file; the scene is never touched. A mesh that
        deforms by more than a skin or blend shapes then plays in it
        (:meth:`state_deformation`). What is private to the scene leaves it first
        (:meth:`ptk.FbxMedia.drop_private`). Run by :meth:`export`, the Scene Exporter's
        write and Blender's conversion of a Maya scene, before the GLB build or a
        bridge reads the file.

        Parameters:
            file_path: The FBX just written.
            logger: Where a repair is reported; this module's otherwise.
            records: What the file states, each key with its text; empty for a file
                that states none. ``None``: what the open bracket published, and
                a file written outside one is left as it holds them.

        Returns:
            ``{mesh: vectors filled}``; ``{}`` when nothing needed it or the
            file is not a binary FBX.
        """
        log = logger or logging.getLogger(__name__)
        if records is None and FbxUtils._export_depth:
            records = FbxUtils._bracket_state().get("written")
        if records is not None:
            ptk.FbxMedia.state_records(file_path, records)
        ptk.FbxMedia.drop_private(file_path)
        try:
            filled = ptk.FbxMedia.repair_null_normals(file_path)
        except ValueError:  # not a binary FBX (an ASCII write): nothing to read
            return {}
        if filled:
            log.warning(
                "Zero-area faces wrote null normals; filled so FBX readers keep "
                "the mesh's normals (Maya's Mesh > Cleanup, Faces with zero "
                "geometry area, fixes the mesh itself): "
                + ", ".join(f"{mesh} ({count})" for mesh, count in sorted(filled.items()))
            )
        FbxUtils.state_deformation(file_path, logger=log)
        return filled

    @classmethod
    def state_deformation(
        cls, file_path: str, logger: Optional[logging.Logger] = None
    ) -> Dict[str, int]:
        """Make each mesh that deforms by more than a skin or blend shapes play in
        the FBX just written from this scene, as blend shapes keyed on every frame.

        FBX states no other deformer, so a mesh under a lattice, a wave, a wire or
        a cache was written once, as it stood, and landed frozen everywhere, with
        nothing said. Its points are sampled over the frames the write baked
        (``Deformation``) and stated in the file, or the mesh is named in a warning
        (``ptk.FbxMedia.play_deformation``). The scene keeps its deformers. A write
        with no animation is left as it is. Mirror of blendertk's.

        Parameters:
            file_path: The FBX just written.
            logger: Where the outcome is said; this module's otherwise.

        Returns:
            ``{mesh: shapes}`` of the meshes that now play. Never raises: the
            file is already written.
        """
        log = logger or logging.getLogger(__name__)
        deformation = cls.hook("deformation") if cls.animation_export_enabled() else None
        if deformation is None:
            return {}
        start, end = cls.bake_range() or (
            cmds.playbackOptions(query=True, minTime=True),
            cmds.playbackOptions(query=True, maxTime=True),
        )
        try:
            moving, sample = deformation(start, end)
        except Exception:  # noqa: BLE001 - the write already happened
            log.warning("The meshes an FBX would freeze could not be looked for.", exc_info=True)
            return {}
        return ptk.FbxMedia.play_deformation(file_path, moving, sample, logger=log)

    @staticmethod
    def drop_rig_apparatus(
        file_path: str,
        scope: Optional[Iterable[str]] = None,
        logger: Optional[logging.Logger] = None,
        records: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Remove the apparatus of the rigs a written FBX or USD layer baked, in place.

        A carrier ships every node of the scene, so a baked rig arrives twice:
        its motion on the joints and meshes, and the controls, IK, constraint
        helpers, dead joints and the groups holding only those -- each still
        animated, and each baked again by FBX2glTF at every frame (measured on a
        production assembly: ~600 of ~2480 GLB nodes, half its animation data).
        :meth:`RigCensus.machinery` names what this scene's rigs left inert, and ``ptk.FbxMedia.drop_apparatus`` (a USD layer:
        ``ptk.UsdDelivery.drop_apparatus``) removes what the file agrees on --
        refusing, by name, anything it can see is still load-bearing (a mesh
        below, a live skin influence, a scene-record carrier, a node a record
        names). The Scene Exporter's Exclude Rig Helpers row and the WebXR
        preview both run it between their write and the GLB conversion.

        The scene is never touched: the apparatus still drives the motion the
        write sampled, and the next export needs it again. Never raises -- a
        failure is a warning and the file stays as written: a cleanup never
        costs the deliverable.

        Parameters:
            file_path: The FBX, or the USD layer, just written from this scene.
            scope: The export's DAG roots -- what was selected for the write;
                ``None`` reads the whole scene.
            logger: Where the outcome is said; this module's otherwise.
            records: What a USD delivery will state, ``{key: payload}``: its layer
                holds none yet, and what they name stays.

        Returns:
            The pass's report (``"models"``, ``"kinds"``, ``"refused"``; an
            FBX's ``"objects"`` and ``"connections"`` too) plus ``"kept"``:
            the apparatus kept because a surviving node shares its short name.
            ``None`` when the pass failed. The file is not rewritten when
            nothing qualifies.
        """
        from mayatk.env_utils.rig_census import RigCensus

        log = logger or logging.getLogger(__name__)
        usd = ptk.UsdFile.is_usd_file(file_path)
        try:
            scope = None if scope is None else list(scope)
            section, kept = RigCensus().machinery(scope)
            if usd:  # its records join it after this
                report = ptk.UsdDelivery.drop_apparatus(file_path, section=section, records=[records or {}])
            else:
                report = ptk.FbxMedia.drop_apparatus(file_path, section=section)
        except Exception as error:  # noqa: BLE001 -- a cleanup, never the export
            log.warning(f"Rig helpers: the file keeps them -- the pass failed: {error}")
            log.debug("Rig-helper pass failed.", exc_info=True)
            return None
        report["kept"] = list(kept)
        if report["models"]:
            kinds = ", ".join(f"{n} {kind}" for kind, n in report["kinds"].items())
            log.info(
                f"Rig helpers: excluded {report['models']} node(s) from the file "
                f"({kinds}); their motion is already on what they drove."
            )
            if not usd:
                # Their keys left with them: a shotless take declares what the
                # file still holds (a no-op when it already does).
                FbxUtils.drop_undeclared_takes(file_path, logger=log)
        else:
            log.debug("Rig helpers: the export carries none.")
        spared = sorted(set(report["refused"]) | set(report["kept"]))
        if spared:
            log.info(
                f"Rig helpers: kept {len(spared)} node(s) something still needs "
                "(a mesh below, a live skin, scene data, or a name a kept node "
                "shares): "
                + ", ".join(spared[:10])
                + (" …" if len(spared) > 10 else "")
            )
        return report

    @staticmethod
    def state_lights(
        file_path: str,
        objects: Optional[Iterable[str]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> Dict[str, List[str]]:
        """Set each light of the FBX just written from its statement, so the
        file, the GLB converted from it and the USD of the same scene state
        one light (``ptk.MeshConvert.state_fbx_lights``; the FBX twin of
        ``UsdUtils.state_lights``, mirror of blendertk's).

        Maya's FBX writer states a plain light's intensity as the stock
        readers read it, but it knows neither Arnold's exposure nor its color
        temperature: a point of intensity 10 at exposure 2 and one at 3200 K
        both wrote ``Intensity`` 1000, where their statements give 4000, and
        1368 in an orange ``Color``; it wrote no ``Color`` for white and no
        ``DecayType`` (measured 2026-12-08, Maya 2025). Each light is read by
        ``LightStatements.read`` and its FBX light set from the statement,
        joined by its DAG path, which the writer spells as the scene does,
        namespaces and a selection's ancestors included, each instance its
        own light (else by its name). The writer keeps a light's aim (a spot
        or a sun gets a ``PostRotation``), so no placement is passed. Run
        right after the write, before the GLB conversion or a reader opens
        the file; the scene is not touched.

        The writer keys a light's intensity and color: a light the file
        animates keeps the writer's numbers (``"animated"``). One keyed only
        in what the writer does not key (an Arnold control) is stated at the
        scene's frame, and named. A light the file holds that the read states
        nothing of keeps the writer's numbers, and is named once with the
        read's reason.

        Parameters:
            file_path: The FBX just written.
            objects: The write's DAG nodes, what is under them included;
                ``None`` every light of the scene, for a write of the whole
                scene (a light the file lacks would be joined by its name to
                one it holds under another parent). One the file does not
                hold is passed over.
            logger: Where a light left as written or animated is named; this
                module's otherwise.

        Returns:
            ``ptk.MeshConvert.state_fbx_lights``' report: the lights
            ``"stated"``, and those left as written (``"unstated"``,
            ``"ambiguous"``, ``"animated"``), each by its DAG path.
        """
        from mayatk.light_utils.light_statements import LightStatements

        log = logger or logging.getLogger(__name__)
        entries, refused = LightStatements._file_entries(objects)
        report = ptk.MeshConvert.state_fbx_lights(file_path, entries, logger=log, refused=refused)
        LightStatements._name_animated("FBX", report["stated"], log)
        return report

    @staticmethod
    def finish_deliverable(
        file_path: str,
        glb: Optional[str] = None,
        search_dirs: Optional[Iterable[str]] = None,
        logger: Optional[logging.Logger] = None,
        walk_root: Optional[str] = None,
        files: Optional[Iterable[Any]] = None,
        lights: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """The passes a written FBX deliverable takes, in place.

        What the Scene Exporter and the Unity bridge run on the FBX they ship,
        after the GLB built from it (*glb*, whose highlight copies it then
        shares; ``None`` builds them): an instance whose pivots differ from
        its siblings' gets a mesh of its own -- Unity moved the shared one by
        another instance's pivots -- StingrayPBS's environment maps leave the
        file, the reflection probe's highlight copies go in, every file
        the records name is embedded (``ptk.FbxMedia.embed_dependencies``, from
        the scene's folders, with its audio), and the folders of the machine that wrote it leave the
        file (``ptk.FbxMedia.strip_machine_paths``: the staging path, the
        project folder, each embedded map's source).
        ``ptk.MeshConvert.finish_fbx_deliverable`` is the sequence.

        Never raises -- a pass that fails is a warning and the next still runs.

        Parameters:
            file_path: The FBX just written from this scene.
            glb: The GLB this export built from it, if any.
            search_dirs: Folders the records' files are resolved against;
                ``None`` asks the scene.
            walk_root: Where a name they miss is searched for, recursively;
                ``None`` takes the scene's texture root, ``""`` none.
            files: Further files to embed; ``None`` takes the events' audio.
            logger: Where the outcome is said; this module's otherwise.
            lights: The lights drawn into the probe and its copies as
                highlights, in memory (``LightmapRecords.highlight_lights``,
                read by the export that wrote the file); ``None`` draws none.

        Returns:
            ``ptk.MeshConvert.finish_fbx_deliverable``'s report (an ASCII
            write's the paths pass alone), or ``None`` when the file is no
            FBX. A scene that cannot say where
            its files are is warned about, and the passes run on what was
            given: the split, the copies and the drop need none of it.
        """
        report = ptk.MeshConvert.finish_fbx_deliverable(
            file_path, glb, search_dirs=search_dirs, walk_root=walk_root, files=files,
            logger=logger or logging.getLogger(__name__), inputs=FbxUtils._dependency_inputs,
            lights=None if lights is None else list(lights),
        )
        return report or None

    @classmethod
    def dependency_dirs(cls, objects: Optional[Iterable[Any]] = None) -> List[str]:
        """Where the files the records of *objects* (the whole scene's without
        any) name are, a referenced shadow rig's in its own file's project
        (``ptk.SceneRecords.dependency_dirs``)."""
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.mat_utils._mat_utils import MatUtils

        return ptk.SceneRecords.dependency_dirs(
            cls.hook,
            objects,
            images_of=lambda plane: MatUtils.get_texture_paths(objects=[plane], exclude_bundled=True),
            texture_dirs=EnvUtils.texture_search_dirs,
        )

    @staticmethod
    def _dependency_inputs(
        file_path: str,
        search_dirs: Optional[Iterable[str]],
        walk_root: Optional[str],
        files: Optional[Iterable[Any]],
        log: logging.Logger,
    ) -> Tuple[List[str], str, Iterable[Any]]:
        """Where :meth:`finish_deliverable`'s embedded files are looked for, each ``None`` asked of the scene."""
        from mayatk.env_utils._env_utils import EnvUtils

        if search_dirs is None:
            search_dirs = FbxUtils.dependency_dirs()
        if walk_root is None:
            walk_root = EnvUtils.get_env_info("sourceimages") or ""
        if files is None:
            files = FbxUtils._shipped_audio(file_path, log)
        return list(search_dirs), walk_root, files

    @staticmethod
    def _shipped_audio(file_path: str, log) -> List[Tuple[str, str]]:
        """``(file name, path)`` of the audio the FBX's cues play: the sounds
        its ``audio`` record names (each a track's file under the track id),
        resolved through this scene's tracks (``ptk.FbxMedia.audio_files``).
        """
        from mayatk.audio_utils._audio_utils import AudioUtils

        return ptk.FbxMedia.audio_files(file_path, AudioUtils.track_files, log)

    @classmethod
    def import_scene(
        cls,
        file_path: str,
        namespace: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
        return_new_nodes: bool = True,
        *,
        stash: bool = True,
        file_options: Optional[Dict[str, Any]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> List[str]:
        """Import an FBX file -- ALL of its animation -- optionally into a namespace.

        Maya's FBX translator **ignores** the ``cmds.file(namespace=...)``
        flag, but it honors the *active* namespace: setting it before the
        import cleanly isolates every imported node — transforms, shapes,
        materials and shading engines — under that namespace (verified on
        Maya 2025). This is the same native isolation ``.ma/.mb`` imports get
        for free, so no manual per-node namespace moves are needed. The active
        namespace is always restored afterward, even on failure.

        **Every take.** The importer plays the ONE take ``FBXImportSetTake``
        names and no flag merges takes, so a file whose animation is split
        across takes lost all but one: a Shots Only export imported its last
        shot, a Blender push (its scene stack beside a stack per shot) its last
        shot window, a file of per-object stacks only what the last stack
        moves. :meth:`pythontk.FbxFile.take_layout` sorts the takes and the
        import follows it:

        - ``none`` / ``single``: the file as it is.
        - ``covered``: the one take covering the others (they are its slices),
          picked by index.
        - ``merged``: the takes that agree, made ONE take
          (:meth:`pythontk.FbxMedia.merge_takes`) in a scoped copy that is
          imported and deleted. The importer extracts embedded media beside the
          file it reads and finds a texture whose recorded path is gone from
          that file's folder, so both are pointed where an import of
          *file_path* itself puts them (:meth:`_rehome_files`).
        - ``conflicted``: the takes that agree play as above, and each take
          that disagrees with them -- same channel, overlapping frames,
          different motion: a clip library's alternatives -- is parked WHOLE
          in Key Stash (:attr:`TAKE_STASH`) as a clip named after it:
          export-inert, previewable, retrievable onto the imported objects.

        A material named as one of Maya's own (``standardSurface1``) is imported
        under a free number, from a scoped copy too
        (:meth:`_default_named_materials`).

        Not undoable, as Maya's own import is not: the import clears the undo
        queue, so nothing after it is recorded either (the repointed media, the
        parked takes). Recorded, each was a Ctrl+Z that unpicked the import.

        A file pythontk cannot read (ASCII) imports the take whose span covers
        every other take's (:meth:`_covering_take`), else its last take with a
        warning naming the rest. One INFO line says what was imported. The
        take selector is sticky, so it is left at :meth:`reset_import`'s
        per-file ``-1``.

        A dual quaternion skin follows its joints' scale
        (:meth:`_skin_stretched_joints`).

        What the importer leaves wrong of the nodes is put right
        (:meth:`_repair_read`): the file's name before a name the scene held, the
        names it escaped, the attributes and remap nodes it adds, and of a file
        Blender wrote, the groups it read as locators.

        Then what a reader says of the file (``ptk.FbxMedia.report``): each
        record its note names and it lacks, or records with no note, a
        warning; a plain file, the usual import, at DEBUG; a file holding all
        its note names, nothing.

        Parameters:
            file_path: Source ``.fbx`` path (``$VAR``/``~`` expanded).
            namespace: If given, it is created if absent and set active so the
                whole import lands under it. If *None*, imports into the
                current namespace (usually root).
            options: FBX import MEL options applied before importing (see
                :func:`set_fbx_options`). Defaults to
                :attr:`_DEFAULT_IMPORT_OPTIONS`. Applied best-effort — a
                version-specific option that is unavailable never blocks the
                import.
            return_new_nodes: Return the new nodes; ``False`` returns ``[]``.
            stash: Park conflicting takes in Key Stash. ``False`` for an import
                that is thrown away afterwards (a sandbox compare): they are
                left out, with a warning naming them, and the scene's Key Stash
                is not written.
            file_options: ``cmds.file`` flags overriding this method's own
                (``i``, ``type``, ``ignoreVersion``, ``returnNewNodes`` ...).
            logger: Where the take report and its warnings go; defaults to
                this module's.

        Returns:
            The newly created node names (namespace-prefixed when *namespace*
            is given), or ``[]``.

        Raises:
            FileNotFoundError: If *file_path* does not exist.
            RuntimeError: On import failure.
        """
        log = logger or logging.getLogger(__name__)
        file_path = os.path.abspath(
            os.path.expandvars(os.path.expanduser(str(file_path)))
        )
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"FBX not found: {file_path}")

        cls.load_plugin()
        # Factory baseline first: sticky options OUTSIDE the applied dict
        # (scale factor, axis conversion, ...) must not leak into this import.
        try:
            cls.reset_import()
        except RuntimeError:
            log.debug("FBXResetImport unavailable (OK).")
        cls._apply_import_options(
            options if options is not None else cls._DEFAULT_IMPORT_OPTIONS
        )

        flags: Dict[str, Any] = {
            "i": True,
            "type": "FBX",
            "ignoreVersion": True,
            "returnNewNodes": True,  # the take steps need them, whatever is returned
            "mergeNamespacesOnClash": False,
            "preserveReferences": False,
        }
        flags.update(file_options or {})

        def load(path: str) -> List[str]:
            nodes = cmds.file(path.replace("\\", "/"), **flags)
            # cmds.file returns the new-node list only with returnNewNodes;
            # without it the return is the filename string.
            return nodes if isinstance(nodes, list) else []

        restore_ns = None
        if namespace:
            if not cmds.namespace(exists=namespace):
                cmds.namespace(add=namespace)
            restore_ns = cmds.namespaceInfo(currentNamespace=True, absoluteName=True)
            cmds.namespace(setNamespace=namespace)
        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.node_utils.data_nodes import DataNodes

        try:
            with CoreUtils.undo_disabled():
                new_nodes, report = cls._import_takes(file_path, load, stash, log)
                settings = cls._drop_format_settings(new_nodes)
                new_nodes = cls._drop_deformation_targets(new_nodes)
                cls._skin_stretched_joints(new_nodes)
                new_nodes = cls._repair_read(file_path, new_nodes, log)
        finally:
            if restore_ns is not None:
                cmds.namespace(setNamespace=restore_ns)

        DataNodes.note_nodes(brought=new_nodes)
        log.info(
            f"Imported FBX: {file_path.replace(os.sep, '/')}"
            + (f" into namespace '{namespace}'" if namespace else "")
            + f" -- takes: {report}."
        )
        if settings:
            log.debug(f"FBX's own node settings removed from {ptk.StrUtils.counted(settings, 'instance')}.")
        ptk.HandoffRecord.say(
            lambda: ptk.FbxMedia.report(file_path),
            log,
            f"FBX {os.path.basename(file_path)}",
        )
        return new_nodes if return_new_nodes else []

    #: FBX Model properties Blender's exporter writes for EVERY mesh it ships
    #: (``export_fbx_bin.py``: ``Primary Visibility`` / ``Casts Shadows`` /
    #: ``Receive Shadows``, unconditional and not artist data). Maya's importer has no
    #: template for them, so it makes each a KEYABLE user attribute with the space
    #: FBXASC-escaped: measured on a production module, 3 057 junk channels on the
    #: transforms of 1 019 meshes after ONE round trip (an FBX Model is the transform),
    #: all of them in the Channel Box. Stripped by exact name: a custom property an
    #: artist DID author is content, so this is the three, never a FBXASC032 sweep.
    _BLENDER_RENDER_STAT_ATTRS = (
        "PrimaryFBXASC032Visibility",
        "CastsFBXASC032Shadows",
        "ReceiveFBXASC032Shadows",
    )

    #: Utility node types the importer creates that go ANYWHERE among what it read
    #: once they drive nothing. It builds one ``setRange`` per imported mesh to remap a
    #: roughness map onto specular power, and a remap with no consumer is the
    #: importer's leftover -- unlike a ``file`` node reaching no shader, which may be
    #: an artist's unassigned texture.
    _IMPORT_UTILITY_NODE_TYPES = ("setRange",)
    #: What fed one of those goes with it where it feeds nothing else.
    _IMPORT_FEED_NODE_TYPES = ("file", "place2dTexture")

    @classmethod
    def _repair_read(cls, file_path: str, nodes: List[str], log: logging.Logger) -> List[str]:
        """Put right what Maya's importer leaves wrong of *nodes*, which it read from
        *file_path*; return them as they are named now.

        Each repair is fidelity, after the file landed: one that fails is logged and
        the nodes stay as they came. Whoever imports an FBX gets them, a file of
        another program's too: none reads a document or names a caller.
        """
        from mayatk.core_utils._core_utils import CoreUtils

        try:
            fbx = ptk.FbxFile.load(file_path, raw_payloads=False)
            by_blender = "blender" in fbx.creator().lower()
        except Exception as error:  # noqa: BLE001 -- a text FBX, or one this cannot parse: nothing is read of it here
            log.debug(f"The FBX was not read for its repairs ({error}).")
            fbx, by_blender = None, False
        # Each step says whether it renamed or removed a node: the names are read again then.
        steps: List[Tuple[str, Callable[[List[str]], Any]]] = [
            ("Import name cleanup", lambda live: cls._unprefixed(live, file_path, fbx, log))
        ]
        if by_blender:
            steps.append(("Restoring empty groups", cls._restore_empty_groups))
        steps.append(("Import name/attribute cleanup", lambda live: cls._clean_import_residue(live, log)))
        handles = CoreUtils.node_handles(nodes)
        for what, step in steps:
            try:
                if step(nodes):
                    nodes = CoreUtils.resolve_handles(handles)
            except Exception as error:  # noqa: BLE001 -- fidelity, never the import
                log.warning(f"{what} failed ({error}); skipped.")
        return nodes

    @staticmethod
    def _unprefixed(nodes: List[str], file_path: str, fbx: Any, log: logging.Logger) -> int:
        """Take the file's name off those of *nodes* the scene held a name for
        already; return how many were renamed.

        Maya puts the file's name before every name the scene already holds
        (``crate_wood`` for a ``wood`` out of ``crate.fbx``): it is taken off, so a
        clash is numbered (``wood1``) as Maya numbers any other. Not by merging into
        the namespace (``cmds.file``'s ``mergeNamespacesOnClash``), which numbers them
        too and wires the texture of a material named ``standardSurface1`` into Maya's
        own. A name the file states itself keeps it: ``crate.fbx`` may hold a
        ``crate_lid``.
        """
        prefix = re.sub(r"\W", "_", os.path.splitext(os.path.basename(str(file_path)))[0]) + "_"

        def leaf_of(node: str) -> str:
            return node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]

        clashed = [n for n in nodes if leaf_of(n).startswith(prefix)]
        if clashed:
            made = set(cmds.ls(nodes, long=True) or [])
            held = {leaf_of(n) for n in cmds.ls(long=True) or [] if n not in made}
            clashed = [n for n in clashed if leaf_of(n)[len(prefix) :] in held]
        if clashed and fbx is not None:
            own = {fbx.object_name(record) or "" for record in fbx.iter_objects()}
            clashed = [n for n in clashed if leaf_of(n) not in own]
        renamed = 0
        # Deepest first: a rename changes the path of what is below it.
        for node in sorted(clashed, key=lambda n: n.count("|"), reverse=True):
            space, _, leaf = node.rsplit("|", 1)[-1].rpartition(":")
            wanted = leaf[len(prefix) :]
            try:
                cmds.rename(node, f":{space}:{wanted}" if space else wanted, ignoreShape=True)
                renamed += 1
            except RuntimeError as error:  # locked: it keeps the name it landed with
                log.debug(f"{node} keeps its import name: {error}")
        return renamed

    @staticmethod
    def _restore_empty_groups(new_nodes: List[str]) -> int:
        """Turn the Empties of an FBX Blender wrote back into the CORRECT Maya node types.

        Blender Empties travel as FBX nulls, and Maya's FBX importer gives EVERY
        null a locator shape -- so a Blender scene's whole group hierarchy arrives
        as locators (live production report). A Blender Empty with children IS a
        Maya group: drop the locator shape and leave the plain transform. A
        CHILDLESS Empty stays a locator -- it marks a point, and a shapeless leaf
        transform would be invisible and unpickable.
        For a file Blender wrote alone (``ptk.FbxFile.creator``): a locator another
        program wrote, with what it holds, is the locator its author made.

        Scoped to *new_nodes* so a pre-existing user locator is never touched.
        Skips transforms with any non-locator shape (not a null translation).
        Returns the number of shapes stripped.
        """
        stripped = 0
        for shape in cmds.ls(new_nodes, exactType="locator", long=True) or []:
            transform = (
                cmds.listRelatives(shape, parent=True, fullPath=True) or [None]
            )[0]
            if not transform:
                continue
            shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
            if len(shapes) != 1:
                continue
            if cmds.listRelatives(transform, children=True, type="transform", fullPath=True):
                cmds.delete(shape)
                stripped += 1
        return stripped

    @classmethod
    def _clean_import_residue(cls, new_nodes: List[str], log: logging.Logger) -> int:
        """Undo what Maya's FBX importer escaped or added in *new_nodes*; return how
        many nodes and attributes were renamed or removed (the renames make the
        paths handed in stale).

        Three kinds of residue, all measured on a production module over a
        ``.ma -> .blend -> .ma`` round trip by FBX, the first two COMPOUNDING (the
        source scene contained no ``FBXASC`` at all; one round trip produced
        13 063 occurrences and two produced 13 683):

        * **Names.** A character Maya's names cannot hold is spelled ``FBXASC<nnn>``:
          Blender's duplicate suffix, a dot, came back as ``FBXASC046`` on 786 DAG
          nodes. The repair is the one the Scene Exporter's ``check_mangled_names``
          already demands
          (:meth:`mayatk.core_utils.diagnostics.SceneDiagnostics.repair_mangled_names`,
          whose ``MANGLED_NAME_RE`` matches ``FBXASC\\d{3}``; reached by its
          :attr:`HOOKS` row, as it sits in a layer above this one). Scoped to the escape,
          NOT to everything that repair can rename (see below).
        * **Attributes.** :attr:`_BLENDER_RENDER_STAT_ATTRS` -- see there -- and the
          stamp a Blender scene keeps on each Empty for the Maya node it stands for
          (``ptk.HandoffManifest.NODE_TYPE_KEY``), which Blender's writer ships as a
          custom property. Here the node IS that type; left on a returning records
          carrier, the carrier held more than the scene's own and stayed beside it.
        * **Dead utility nodes.** The importer builds a ``setRange`` per imported
          mesh to remap roughness onto specular power, and most are born reaching no
          shader at all. Swept, scoped to this import's own nodes and only where
          ``NodeUtils.drives`` says nothing is left downstream, with the textures
          that fed nothing else.

        Best-effort by contract: a scene whose geometry landed must never be lost
        to cosmetics.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        # ONE walk of what was read: a production file carries thousands of nodes
        # and both questions below are asked of each of them.
        #
        # The rename scope is what the IMPORTER mangled, not everything the repair CAN
        # rename. ``MANGLED_NAME_RE`` also matches ``__uninst`` / ``__RZTMP`` (Maya
        # scratch tokens) and ``_{3,}`` -- and that last one is authored content: an
        # object an artist named ``FOO___BAR`` is not mangled, and an import must not
        # quietly rewrite it. So only nodes carrying the importer's own escape are
        # handed over, a mangled shape through its TRANSFORM (the repair derives
        # shape names from there).
        ours = cmds.ls(new_nodes, long=True) or []

        # Names the importer escaped. A string walk: the Maya calls below are asked
        # only of the few that match.
        offenders, seen = [], set()
        for node in ours:
            if "FBXASC" not in node.rsplit("|", 1)[-1]:
                continue
            owner = node
            if cmds.ls(node, shapes=True):
                owner = (
                    cmds.listRelatives(node, parent=True, fullPath=True) or [node]
                )[0]
            if owner not in seen:
                seen.add(owner)
                offenders.append(owner)

        # The render-stat attributes, found by PLUG PATTERN rather than by asking
        # every node about every one of them: three `ls` calls instead of one
        # `attributeQuery` per node per attribute. Measured on a production
        # file, which carries 3 057 of them across 4 742 new nodes: 14 226 calls
        # and 1.178s became 3 calls and 0.031s, for the identical set of plugs.
        # Scene-wide, so the result is intersected with what this import created --
        # a pre-existing node wearing the same attribute is not ours to strip.
        stripped = 0
        imported_nodes = set(ours)
        for attr in (*cls._BLENDER_RENDER_STAT_ATTRS, ptk.HandoffManifest.NODE_TYPE_KEY):
            # ``recursive`` is what makes ``*`` reach into namespaces: without it the
            # pattern matches the root namespace only, so an import that landed in
            # one would keep every attribute -- silently, and faster, which is how a
            # sweep that stops working looks exactly like one that had nothing to do.
            for plug in cmds.ls(f"*.{attr}", long=True, recursive=True) or []:
                if plug.rsplit(".", 1)[0] not in imported_nodes:
                    continue
                try:
                    cmds.setAttr(plug, lock=False)
                    cmds.deleteAttr(plug)
                    stripped += 1
                except RuntimeError as e:  # locked/referenced -- never fatal
                    log.debug(f"Could not strip {plug}: {e}")
        if stripped:
            log.info(f"Stripped {stripped} attribute(s) Blender's FBX writer added.")

        removed = 0
        dead = [
            n
            for n in (cmds.ls(new_nodes, type=cls._IMPORT_UTILITY_NODE_TYPES) or [])
            if not NodeUtils.drives(n)
        ]
        if dead:
            # Nearest first: a texture, then what places it.
            fed = [
                n
                for n in cmds.listHistory(dead) or []
                if n not in dead and n in imported_nodes and cmds.nodeType(n) in cls._IMPORT_FEED_NODE_TYPES
            ]
            try:
                cmds.delete(dead)
                removed = len(dead)
                for node in fed:
                    if cmds.objExists(node) and not NodeUtils.drives(node):
                        cmds.delete(node)
                log.info(f"Removed {len(dead)} utility node(s) the importer left driving nothing.")
            except RuntimeError as e:  # referenced/locked -- never fatal
                log.debug(f"Could not remove dead utility nodes: {e}")

        # Exactly the escaped nodes, decoded rather than cleaned: as roots with
        # descendants the repair renamed an authored ``Sword___Blade`` under an
        # escaped bone, and cleaning collapsed ``DEF__spine`` to ``DEF_spine``.
        repair = cls.hook("mangled_names") if offenders else None
        repaired = repair(offenders, descend=False, decode_only=True) if repair is not None else {}
        if repaired.get("renamed"):
            log.info(
                f"Repaired {len(repaired['renamed'])} name(s) the FBX importer "
                f"escaped, and conformed {repaired.get('shapes_conformed', 0)} shape(s)."
            )
        return stripped + removed + len(repaired.get("renamed") or ())

    @staticmethod
    def _drop_deformation_targets(nodes: List[str]) -> List[str]:
        """*nodes* less the meshes Maya's importer makes for shapes a write made
        (``ptk.FbxMedia.state_deformation``): a hidden one per shape, dozens for a
        wave, which nobody modeled. Each blendShape keeps its shapes without them.
        A person's own targets stay.
        """
        targets = [
            target
            for node in cmds.ls(nodes, type="blendShape") or []
            if node.endswith(ptk.FbxMedia.DEFORMATION)
            for target in cmds.blendShape(node, query=True, target=True) or []
        ]
        # A target with no mesh left answers its weight's name instead, which a mesh
        # of the scene's own may have: only what arrived goes.
        meshes = cmds.ls(targets, type="mesh", dagObjects=True, long=True) if targets else None
        meshes = set(meshes or ()) & set(cmds.ls(nodes, type="mesh", long=True) or ())
        if not meshes:
            return nodes
        cmds.delete(cmds.listRelatives(sorted(meshes), parent=True, fullPath=True))
        return [node for node in nodes if cmds.objExists(node)]

    @staticmethod
    def _skin_stretched_joints(nodes: List[str]) -> None:
        """Let each dual quaternion skin of *nodes* follow its joints' scale, as
        Blender's does and no FBX states: without Maya's switch for it, a mesh on a
        joint that stretches leaves its rig (9 cm on a hose, 126 on a production
        module)."""
        for skin in cmds.ls(nodes, type="skinCluster") or []:
            if cmds.getAttr(f"{skin}.skinningMethod"):  # dual quaternion, or a blend with it
                cmds.setAttr(f"{skin}.dqsSupportNonRigid", True)

    @staticmethod
    def _drop_format_settings(nodes: Iterable[str]) -> int:
        """Remove FBX's own node settings (``ptk.FbxFile.own_properties``) from the
        custom attributes of *nodes*; return how many nodes had them.

        For a mesh several nodes share, Maya's importer gives every node after the
        first each setting the format keeps on a node as an attribute, 124 of them
        (measured, Maya 2025 / FBX 2020.3.6). Nobody made them, and the next file
        states them as a person's properties: through Blender such a part came back
        at the world's origin. A node's own attributes stay.
        """
        marked = {
            plug.rsplit(".", 1)[0] for plug in cmds.ls("*.InheritType", recursive=True, long=True) or []
        } & set(cmds.ls(list(nodes), long=True) or [])
        for node in marked:
            for name in ptk.FbxFile.own_properties(cmds.listAttr(node, userDefined=True) or []):
                if cmds.attributeQuery(name, node=node, exists=True):  # a child goes with its parent
                    try:
                        cmds.setAttr(f"{node}.{name}", lock=False)
                        cmds.deleteAttr(node, attribute=name)
                    except RuntimeError as error:
                        logging.getLogger(__name__).debug(f"{node}.{name} kept: {error}")
        return len(marked)

    @classmethod
    def _import_takes(
        cls,
        file_path: str,
        load: Callable[[str], List[str]],
        stash: bool,
        log: logging.Logger,
    ) -> Tuple[List[str], str]:
        """Run *load* so the scene gets every take of *file_path*.

        :meth:`import_scene`'s take rules. *load* imports the path it is
        handed with the caller's flags, under the take selector this pins,
        and returns the new nodes.

        Returns:
            ``(new nodes, report)`` -- *report* the clause the INFO line ends
            with.
        """
        fbx, layout = cls._take_layout(file_path, log)
        index, path = -1, file_path
        with ptk.TempArtifacts("fbx_takes", policy="scoped") as scratch:
            if layout is None:
                index, report = cls._unread_take(file_path, log)
            else:
                report = cls._take_report(layout)
                live = layout["live"]
                if len(live) > 1:
                    # Named as the source: a clash on import prefixes the new
                    # nodes with the file's name.
                    copy = os.path.join(scratch.dir_path(), os.path.basename(file_path))
                    try:
                        ptk.FbxMedia.merge_takes(file_path, copy, takes=live)
                        path = ptk.AppLauncher.ansi_safe_path(copy)
                    except (OSError, ValueError) as error:
                        # One live take, by index: the importer's own pick is
                        # the file's LAST take, which can be one parked below.
                        first = live[0]
                        index = next(
                            t["index"] for t in layout["takes"] if t["name"] == first
                        )
                        log.warning(
                            f"FBX takes could not be merged ({error}): imported "
                            f"{first!r} only; left out: "
                            + ", ".join(repr(t) for t in live[1:])
                        )
                        report = f"merge failed, {first!r} imported"
                elif live and len(layout["takes"]) > 1:
                    index = next(
                        t["index"] for t in layout["takes"] if t["name"] == live[0]
                    )
            taken = cls._default_named_materials(fbx) if fbx is not None else {}
            if taken:
                copy = os.path.join(scratch.dir_path(), os.path.basename(file_path))
                try:
                    # At none renamed the copy is not written: the file stays as read.
                    if ptk.FbxMedia.rename_materials(path, taken, copy):
                        path = ptk.AppLauncher.ansi_safe_path(copy)
                    else:
                        log.warning(f"Maya's own {', '.join(taken)} may take this file's look: none was renamed")
                except (OSError, ValueError) as error:
                    log.warning(f"Maya's own {', '.join(taken)} may take this file's look: {error}")
            mel.eval(f"FBXImportSetTake -ti {index}")
            try:
                nodes = load(path)
            finally:
                # Sticky: a pinned take would shape every later raw import.
                mel.eval("FBXImportSetTake -ti -1")
            if path != file_path:
                cls._rehome_files(nodes, path, file_path, fbx, log)
        if layout and layout["stash"]:
            reasons = "; ".join(layout["conflicts"].get(t, t) for t in layout["stash"])
            names = ", ".join(repr(t) for t in layout["stash"])
            if not stash:
                log.warning(
                    f"FBX {os.path.basename(file_path)}: {names} left out of this "
                    "import, which parks nothing in Key Stash -- they disagree "
                    f"with the takes it plays: {reasons}"
                )
                report += f"; left out: {names}"
            else:
                parked = cls._park_takes(file_path, layout, nodes, log)
                if parked:
                    report += (
                        "; parked in Key Stash: "
                        + ", ".join(repr(t) for t in parked)
                        + f" ({reasons})"
                    )
                missed = [t for t in layout["stash"] if t not in parked]
                if missed:  # each already warned about
                    report += "; NOT parked: " + ", ".join(repr(t) for t in missed)
        return nodes, report

    @staticmethod
    def _default_named_materials(fbx: Any) -> Dict[str, str]:
        """``{name: a free one}`` of *fbx*'s materials named as one of Maya's own
        (``standardSurface1``, ``lambert1``), numbered as Maya numbers a clash.

        The importer makes no second node of such a name: it hangs the file's
        shading groups and textures on Maya's own, which every object of the
        scene with no material of its own wears (measured, Maya 2025).
        """
        held = set(fbx.object_names("Material"))
        found: Dict[str, str] = {}
        for name in sorted(held & set(cmds.ls(defaultNodes=True) or [])):
            stem = name.rstrip("0123456789")
            number = int(name[len(stem) :] or 0) + 1
            while f"{stem}{number}" in held or cmds.objExists(f"{stem}{number}"):
                number += 1
            found[name] = f"{stem}{number}"
            held.add(found[name])
        return found

    @staticmethod
    def _take_layout(file_path: str, log: logging.Logger) -> Tuple[Any, Any]:
        """``(FbxFile, take_layout())`` of a binary FBX, its curve arrays read
        once; ``(None, None)`` for a file pythontk cannot read (ASCII, damaged).
        """
        if not ptk.FbxFile.is_fbx(file_path):
            return None, None
        try:
            fbx = ptk.FbxFile.load(
                file_path, decode_arrays=ptk.FbxFile.CURVE_ARRAYS, raw_payloads=False
            )
            return fbx, fbx.take_layout()
        except Exception as error:  # noqa: BLE001 - only refines the import
            # A file the parser trips on still imports as it did before the
            # layout was read: the importer's own take rules (_unread_take).
            log.warning(
                f"FBX takes not read ({error}); the importer picks one.",
                exc_info=not isinstance(error, ValueError),
            )
            return None, None

    @staticmethod
    def _take_report(layout: Dict[str, Any]) -> str:
        """What a :meth:`pythontk.FbxFile.take_layout` imports, in a clause."""
        live, redundant = layout["live"], layout["redundant"]
        kind = layout["kind"]
        if not live:
            return f"{kind}, nothing animated"
        if len(live) > 1:
            text = f"{len(live)} takes merged into one (" + ", ".join(live) + ")"
        else:
            text = f"{live[0]!r} imported"
        if redundant:
            text += ", covering " + ", ".join(repr(t) for t in redundant)
        return f"{kind}: {text}"

    @classmethod
    def _unread_take(cls, file_path: str, log: logging.Logger) -> Tuple[int, str]:
        """``(take index, report)`` for a file pythontk cannot read, by the
        importer's own take spans (:meth:`_covering_take`)."""
        try:
            index, names = cls._covering_take(mel, file_path)
        except Exception as error:  # noqa: BLE001 - the import itself still runs
            log.debug(f"FBX take spans unreadable ({error}).")
            return -1, "not read"
        if len(names) < 2:
            return -1, f"unread, {len(names)} take(s)"
        if index != -1:
            others = [n for i, n in enumerate(names, 1) if i != index]
            return index, f"unread: {names[index - 1]!r} imported, covering " + (
                ", ".join(repr(n) for n in others)
            )
        log.warning(
            f"FBX {os.path.basename(file_path)} cannot be read by pythontk "
            f"(ASCII?), so its {len(names)} takes cannot be merged and none "
            f"covers the rest: imported {names[-1]!r} only; left out: "
            + ", ".join(repr(n) for n in names[:-1])
        )
        return -1, f"unread: {names[-1]!r} imported, {len(names) - 1} left out"

    #: :meth:`_native_read_gap` verdicts by file identity (path, mtime, size):
    #: a large file's take layout takes seconds to read.
    _NATIVE_READ_MEMO: Dict[str, Optional[str]] = {}

    @staticmethod
    def _native_read_key(file_path: str) -> str:
        return ptk.CachedArtifact.key(files=[os.path.abspath(file_path)])

    @classmethod
    def _native_read_known(cls, file_path: str) -> bool:
        """True when :meth:`_native_read` answers *file_path* without reading it."""
        return cls._native_read_key(file_path) in cls._NATIVE_READ_MEMO

    @classmethod
    def _native_read(cls, file_path: str, log: logging.Logger) -> Optional[str]:
        """Ready Maya's own reader for *file_path*: pin the per-file take
        (:meth:`_default_import_take`) and return what that read misses
        (:meth:`_native_read_gap`), read once per version of the file."""
        key = cls._native_read_key(file_path)
        if key not in cls._NATIVE_READ_MEMO:
            cls._NATIVE_READ_MEMO[key] = cls._native_read_gap(file_path, log)
        cls._default_import_take()
        return cls._NATIVE_READ_MEMO[key]

    @classmethod
    def _native_read_gap(cls, file_path: str, log: logging.Logger) -> Optional[str]:
        """What Maya's own FBX reader misses of *file_path* that
        :meth:`import_scene` imports, as a report clause; ``None`` for nothing.

        The native reader -- a reference, which re-reads its file at every
        load, reload and scene open -- plays the ONE take the session's sticky
        selector names when it reads, never a merge, and ``-1`` (the last
        take, :meth:`_default_import_take`) is the only selector a session can
        be relied on to hold. So a file reads whole natively when nothing in it
        is keyed, or when its last take is the one the import plays and no
        take is parked; a file whose import merges takes, parks one, or plays
        a cover listed before its slices reads whole under no single take. A
        file pythontk cannot read (ASCII) is judged by the importer's own spans
        (:meth:`_covering_take`), as its import is.
        """
        _fbx, layout = cls._take_layout(file_path, log)
        if layout is not None:
            live, stash = layout["live"], layout["stash"]
            if not stash and (not live or live == [layout["takes"][-1]["name"]]):
                return None
            parks = ", ".join(repr(t) for t in stash)
            return cls._take_report(layout) + (f"; parks {parks}" if parks else "")
        try:
            cls.load_plugin()
            index, names = cls._covering_take(mel, file_path)
        except Exception as error:  # noqa: BLE001 - its import falls back to -1 too
            log.debug(f"FBX take spans unreadable ({error}).")
            return None
        if index in (-1, len(names)):
            return None
        return (
            f"unread: {names[index - 1]!r} covers the rest, but the last take is "
            f"{names[-1]!r}"
        )

    @staticmethod
    def _covering_take(mel, path):
        """``(index, names)``: the 1-based index of the take whose span covers
        every other take's span, else ``-1`` (the importer's own pick: the last
        take); *names* are the file's takes, in file order.

        The rule for a file pythontk cannot read (ASCII): the spans are the
        ones the importer itself reports (``FBXGetTakeLocalTimeSpan``), and a
        whole-timeline take beside its shot slices -- Maya's ``Take 001``, a
        Blender push's scene stack -- covers them. ``FBXRead`` parses the file
        once more to say so.
        """
        mel.eval('FBXRead -f "{}"'.format(path.replace("\\", "/")))
        try:
            count = int(mel.eval("FBXGetTakeCount") or 0)
            names = [
                mel.eval("FBXGetTakeName {}".format(i)) for i in range(1, count + 1)
            ]
            spans = [
                mel.eval("FBXGetTakeLocalTimeSpan {}".format(i))
                for i in range(1, count + 1)
            ]
        finally:
            mel.eval("FBXClose")
        for index, (start, end) in enumerate(spans, 1):
            if count > 1 and all(start <= s and e <= end for s, e in spans):
                return index, names
        return -1, names

    @staticmethod
    def _source_media_dir(source: str, project: Optional[str] = None) -> Optional[str]:
        """Where a project keeps the media of the scene file *source* that has
        no home of its own (``ptk.Workspace.media_dir``): *project*, default the
        open scene's -- or None without a project. An FBX's embedded media an
        import cannot extract beside it, and the textures an import or bake
        would read from temp (``BlenderSceneImport._media_home``)."""
        from mayatk.node_utils.data_nodes import DataNodes

        home = ptk.Workspace.load(project) if project else DataNodes.scene_workspace()
        return home.media_dir(source) if home is not None else None

    @staticmethod
    def _rehome_files(
        nodes: List[str], copy: str, source: str, fbx: Any, log: logging.Logger
    ) -> None:
        """Point what an import of the scoped *copy* placed or found relative
        to itself where an import of *source* places or finds it.

        The importer extracts embedded media to ``<file>.fbm`` beside the file
        it reads, and finds a texture whose recorded path is gone at its
        recorded RELATIVE path from that file's folder (measured, Maya 2025:
        imported from a copy elsewhere, the nodes kept the copy's ``.fbm`` --
        deleted with it -- or the stale absolute path). So the extracted files
        are copied to ``<source>.fbm`` and every filename attribute of the new
        nodes follows them, and a path that is gone is resolved as the import
        of *source* resolves it, from *fbx*'s ``RelativeFilename`` records.
        When ``<source>.fbm`` cannot be written (a read-only delivery folder)
        the media goes to ``<sourceimages>/<source stem>`` in the open
        scene's project (:meth:`_source_media_dir`) -- never temp, which the
        nodes would name in a saved scene -- with a warning; to temp only when
        no project resolves.
        """

        def key(path: str) -> str:
            return os.path.normcase(os.path.normpath(path))

        copy_fbm = os.path.splitext(copy)[0] + ".fbm"
        media = os.path.splitext(source)[0] + ".fbm"
        if os.path.isdir(copy_fbm):
            try:
                shutil.copytree(copy_fbm, media, dirs_exist_ok=True)
            except OSError as error:
                media = FbxUtils._source_media_dir(source)
                if media is not None:
                    shutil.copytree(copy_fbm, media, dirs_exist_ok=True)
                    log.warning(
                        f"Embedded media could not be extracted beside {source} "
                        f"({error}); it is in the project's {media}."
                    )
                else:
                    media = ptk.TempArtifacts("fbx_media", policy="detached").dir_path()
                    shutil.copytree(copy_fbm, media, dirs_exist_ok=True)
                    log.warning(
                        f"Embedded media could not be extracted beside {source} "
                        f"({error}) and no project resolves; it is in {media}, "
                        "which is cleaned up within days -- copy it somewhere "
                        "permanent."
                    )
        relative: Dict[str, str] = {}
        for record in fbx.iter_objects() if fbx is not None else ():
            if record["name"] not in ("Texture", "Video"):
                continue
            found = {}
            for child in record["children"]:
                if child["name"] in ("FileName", "Filename", "RelativeFilename"):
                    value = child["props"][0] if child["props"] else None
                    if isinstance(value, (bytes, bytearray)):
                        value = bytes(value).decode("utf-8", "replace")
                    found[child["name"]] = value
            absolute = found.get("FileName") or found.get("Filename")
            if absolute and found.get("RelativeFilename"):
                relative[key(absolute)] = found["RelativeFilename"]
        inside = key(copy_fbm) + os.sep
        for node in cmds.ls(nodes) or []:
            for attr in cmds.listAttr(node, usedAsFilename=True) or []:
                plug = f"{node}.{attr}"
                try:
                    value = cmds.getAttr(plug)
                except (RuntimeError, ValueError):
                    continue
                if not isinstance(value, str) or not value:
                    continue
                new = None
                if key(value).startswith(inside):
                    new = os.path.join(media, os.path.relpath(value, copy_fbm))
                elif not os.path.exists(value) and key(value) in relative:
                    found_path = os.path.normpath(
                        os.path.join(os.path.dirname(source), relative[key(value)])
                    )
                    new = found_path if os.path.exists(found_path) else None
                if new:
                    try:
                        cmds.setAttr(plug, new, type="string")
                    except RuntimeError as error:
                        log.debug(f"{plug} not repointed to {new}: {error}")

    @classmethod
    def _park_takes(
        cls, file_path: str, layout: Dict[str, Any], nodes: List[str], log
    ) -> List[str]:
        """Park each of *layout*'s ``stash`` takes WHOLE in Key Stash, as a
        clip on the just-imported *nodes*; return the takes parked.

        Each take is imported on its own into a throwaway namespace, its
        curves are paired with the imported nodes (:meth:`_take_counterparts`)
        and stand in for the live ones while :attr:`TAKE_STASH`'s ``stash``
        copies them (copy-before-cut) -- the live curves are back right after.
        Unrecorded, as the import is (:meth:`import_scene` runs it so). A take
        that cannot be parked is named in a warning; the import never fails for
        it.
        """
        names = ", ".join(repr(t) for t in layout["stash"])
        active = cls.hook("take_stash")
        if active is None:
            log.warning(f"Key Stash is unavailable: {names} left out of the import.")
            return []
        store = active()
        index = {take["name"]: take["index"] for take in layout["takes"]}
        parked = []
        for take in layout["stash"]:
            try:
                if cls._park_take(store, file_path, take, index[take], nodes, log):
                    parked.append(take)
            except Exception as error:  # noqa: BLE001 - the import already landed
                log.warning(
                    f"FBX take {take!r} could not be parked in Key Stash "
                    f"({error}); it is not in the scene.",
                    exc_info=True,
                )
        return parked

    @classmethod
    def _park_take(
        cls,
        store: Any,
        file_path: str,
        take: str,
        index: int,
        nodes: List[str],
        log,
    ) -> bool:
        """:meth:`_park_takes` for one take; True when its clip was stored."""
        sandbox, n = "_fbx_take", 1
        while cmds.namespace(exists=f":{sandbox}"):
            sandbox, n = f"_fbx_take{n}", n + 1
        prior_ns = cmds.namespaceInfo(currentNamespace=True, absoluteName=True)
        prior_mode = mel.eval("FBXImportMode -q")
        cmds.namespace(add=sandbox, parent=":")
        try:
            cmds.namespace(setNamespace=f":{sandbox}")
            # "add": a merge would update the same-named imported nodes.
            mel.eval("FBXImportMode -v add")
            mel.eval(f"FBXImportSetTake -ti {index}")
            try:
                take_nodes = (
                    cmds.file(
                        file_path.replace("\\", "/"),
                        i=True,
                        type="FBX",
                        ignoreVersion=True,
                        returnNewNodes=True,
                    )
                    or []
                )
            finally:
                # The namespace first: the outer finally removes the sandbox,
                # which must not be current if a restore below raises.
                cmds.namespace(setNamespace=prior_ns)
                mel.eval("FBXImportSetTake -ti -1")
                mel.eval(f"FBXImportMode -v {prior_mode}")
            pairs = cls._take_counterparts(nodes, take_nodes)
            plan, unplaced = [], []
            for curve in cmds.ls(take_nodes, type="animCurve") or []:
                for dst in (
                    cmds.listConnections(
                        f"{curve}.output",
                        source=False,
                        destination=True,
                        plugs=True,
                        skipConversionNodes=True,
                    )
                    or []
                ):
                    node, _, attr = dst.partition(".")
                    mine = pairs.get((cmds.ls(node, long=True) or [node])[0])
                    if mine:
                        plan.append((curve, mine, attr))
                    else:
                        unplaced.append(dst.split(":", 1)[-1])
            if unplaced:
                log.warning(
                    f"FBX take {take!r}: no imported node to park "
                    + ", ".join(sorted(set(unplaced)))
                    + " on; those curves are not in the scene."
                )
            if not plan:
                return False
            return cls.stash_curves(store, file_path, take, plan)
        finally:
            if cmds.namespace(exists=f":{sandbox}"):
                cmds.namespace(
                    removeNamespace=f":{sandbox}", deleteNamespaceContent=True
                )

    @staticmethod
    def stash_curves(
        store: Any, file_path: str, take: str, plan: List[Tuple[str, str, str]]
    ) -> bool:
        """Store the curves of one take of *file_path* as ONE Key Stash clip on the
        imported nodes; whether it was stored. *store*: :attr:`TAKE_STASH`'s.

        Each ``(curve, node, attr)`` of *plan* drives ``node.attr`` for the
        stash, under the name of the live curve it stands in for -- so the
        clip's record names that curve, as a stash of the live animation
        would, and a retrieve pastes back onto it. The live wiring, names and
        static values are restored afterwards, whatever the stash did.
        """
        swaps: List[Dict[str, Any]] = []
        targets: Dict[str, Tuple[List[str], Any, Any]] = {}
        clip = None
        try:
            for curve, node, attr in plan:
                plug = f"{node}.{attr}"
                source = (
                    cmds.listConnections(
                        plug,
                        source=True,
                        destination=False,
                        plugs=True,
                        skipConversionNodes=True,
                    )
                    or [None]
                )[0]
                live = source.partition(".")[0] if source else None
                if live and not cmds.nodeType(live).startswith("animCurve"):
                    live = None
                swap: Dict[str, Any] = {
                    "plug": plug,
                    "source": source,
                    "value": None if source else cmds.getAttr(plug),
                    "live": cmds.ls(live, uuid=True)[0] if live else None,
                    "name": live,
                    "curve": None,
                }
                swaps.append(swap)
                if live:
                    cmds.rename(live, f"{live}_takeLive")
                    curve = cmds.rename(curve, live)
                else:
                    space = node.rsplit("|", 1)[-1].rpartition(":")[0]
                    curve = cmds.rename(curve, f"{space}:{curve.rpartition(':')[2]}")
                swap["curve"] = cmds.ls(curve, uuid=True)[0]
                cmds.connectAttr(f"{curve}.output", plug, force=True)
                times = cmds.keyframe(curve, query=True, timeChange=True) or []
                attrs, start, end = targets.get(node, ([], None, None))
                attrs.append(attr)
                if times:
                    start = min(times) if start is None else min(start, min(times))
                    end = max(times) if end is None else max(end, max(times))
                targets[node] = (attrs, start, end)
            clip = store.stash(
                targets=[
                    (node, attrs, start, end)
                    for node, (attrs, start, end) in targets.items()
                    if start is not None
                ],
                label=take,
                metadata={
                    "source": os.path.splitext(file_path)[1][1:].lower(),
                    "path": os.path.basename(file_path),
                    "take": take,
                },
            )
        finally:
            for swap in reversed(swaps):
                left = cmds.ls(swap["curve"]) if swap["curve"] else []
                if left:  # a curve the stash did not empty
                    cmds.delete(left)
                live = cmds.ls(swap["live"]) if swap["live"] else []
                if live and live[0] != swap["name"]:
                    cmds.rename(live[0], swap["name"])
                if swap["source"]:
                    if not cmds.isConnected(swap["source"], swap["plug"]):
                        cmds.connectAttr(swap["source"], swap["plug"], force=True)
                elif swap["value"] is not None:
                    try:
                        cmds.setAttr(swap["plug"], swap["value"])
                    except RuntimeError:
                        pass
        return clip is not None

    @staticmethod
    def _take_counterparts(nodes: List[str], take_nodes: List[str]) -> Dict[str, str]:
        """``{take-import node: imported node}`` for two imports of one file.

        Paired by node type in import order -- the importer creates a file's
        nodes in one order whichever take it plays, and only the animation
        curves differ between takes -- and kept where the leaf names agree
        once namespaces, Maya's clash prefix (``<file name>_``) and trailing
        numbers are set aside: a pair that disagrees means the two orders did
        not line up, and its curves are reported rather than parked on the
        wrong node. Both sides are long names (DAG) as ``cmds.ls`` spells them.
        """

        def typed(names: List[str]) -> Dict[str, List[str]]:
            out: Dict[str, List[str]] = {}
            for name in names or []:
                if cmds.objExists(name):
                    kind = cmds.nodeType(name)
                    if not kind.startswith("animCurve"):
                        out.setdefault(kind, []).append(name)
            return out

        def leaf(name: str) -> str:
            return name.rsplit("|", 1)[-1].rpartition(":")[2].rstrip("0123456789")

        ours, theirs = typed(nodes), typed(take_nodes)
        pairs: Dict[str, str] = {}
        for kind, names in theirs.items():
            mine = ours.get(kind, [])
            if len(mine) != len(names):
                continue
            for take_node, node in zip(names, mine):
                a, b = leaf(take_node), leaf(node)
                if a == b or b.endswith("_" + a):
                    long = (cmds.ls(take_node, long=True) or [take_node])[0]
                    pairs[long] = (cmds.ls(node, long=True) or [node])[0]
        return pairs

    @classmethod
    def _apply_import_options(cls, options: Dict[str, Any]) -> None:
        """Apply FBX import options best-effort and quietly.

        Import setters share the export setters' inconsistent syntax
        (``FBXImportMode -v add`` but bare ``FBXImportUpAxis y``), so each is
        delegated to :func:`set_fbx_options` — the single owner of that
        syntax-probing — rather than reimplemented here. Each is applied in
        isolation so a command absent on this Maya version (there is no
        ``FBXImportMaterials``, for instance) is skipped instead of blocking the
        rest, and the script-editor error noise the probing emits is
        suppressed.
        """
        suppressed = False
        try:
            cmds.scriptEditorInfo(suppressErrors=True, suppressWarnings=True)
            suppressed = True
        except Exception:
            pass
        try:
            for opt, val in options.items():
                try:
                    cls.set_fbx_options({opt: val})
                except Exception:
                    logger.debug("FBX import option %r unavailable (OK).", opt)
        finally:
            if suppressed:
                try:
                    cmds.scriptEditorInfo(suppressErrors=False, suppressWarnings=False)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Animation takes (generic — any tool can declare takes on a node)
    # ------------------------------------------------------------------

    @staticmethod
    def set_bake_range_from_scene() -> Tuple[float, float]:
        """Point the bake range at the scene's ANIMATION range.

        ``animationStartTime``/``animationEndTime`` -- the authored extent --
        not ``minTime``/``maxTime``, which is the playback slider the artist
        happens to have narrowed. An export wants everything that was authored,
        and a scrubbed-in slider is not a statement about the deliverable.

        ``FBXResetExport`` leaves the range at the plugin's factory **1-48**
        (measured on Maya 2025), which is not the scene's anything: an animated
        export that nothing else configured ships 48 frames of whatever
        timeline it actually had. :meth:`apply_takes` sets a union range
        whenever the scene DECLARES takes, so this is the fallback for the case
        it cannot cover -- animation requested, no shots declared.

        Returns:
            The ``(start, end)`` it set, so a caller can report it.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        FbxUtils.load_plugin()
        start, end = AnimUtils.scene_animation_range()
        mel.eval(f"FBXExportBakeComplexStart -v {start}")
        mel.eval(f"FBXExportBakeComplexEnd -v {end}")
        return start, end

    @staticmethod
    def baking_enabled() -> bool:
        """Whether the next write will BAKE complex animation.

        Reads through this, never ``bool(mel.eval(...))``: the FBX plugin
        answers this query with the STRING ``"true"``/``"false"`` (measured on
        Maya 2025), and ``bool("false")`` is **True** -- so every direct
        truthiness test on it silently read as ON. That made
        ``set_bake_animation_range``'s "baking is disabled, skipping" branch
        unreachable, and made the take-apply capture record a bake flag that
        was off as on, so restoring it turned baking ON for the user.
        ``FBXExportEmbeddedTextures`` answers with an int and is unaffected.
        """
        return FbxUtils.export_flag("FBXExportBakeComplexAnimation")

    @staticmethod
    def export_flag(command: str) -> bool:
        """An ``FBXExport*`` switch's current value, read the one safe way.

        The plugin answers some of these queries with the STRING
        ``"true"``/``"false"`` (see :meth:`baking_enabled`), others with an
        int, so a direct ``bool(mel.eval(...))`` reads every string answer as
        ON. Unreadable reads False.
        """
        try:
            FbxUtils.load_plugin()
            value = mel.eval(f"{command} -q")
        except Exception as e:
            logger.debug(f"Could not read the FBX flag {command}: {e}")
            return False
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1")
        return bool(value)

    @staticmethod
    def bake_range() -> Optional[Tuple[float, float]]:
        """The ``(start, end)`` frames the next write will actually BAKE.

        The reader for what :meth:`set_bake_range_from_scene` and
        :meth:`apply_takes` (its declared-take union) put there -- and NOT
        ``playbackOptions``, which stays wherever the scene left it and
        routinely starts earlier than anything that ships.

        Anyone describing the exported stack's ORIGIN needs this one: the bake
        writes a key on every frame of the range, so its start IS the stack's
        first key, and a glTF converter rebases every stack onto its first
        key. Publishing the scene's earliest key instead slid every shot in a
        production deliverable by 33 frames (see the 2026-09-01 CHANGELOG
        entry).

        Returns:
            The range, or None when the write will not bake -- the file then
            carries the scene's own keys and there is no single range to name.
        """
        try:
            if not FbxUtils.baking_enabled():
                return None
            FbxUtils.load_plugin()
            return (
                float(mel.eval("FBXExportBakeComplexStart -q")),
                float(mel.eval("FBXExportBakeComplexEnd -q")),
            )
        except Exception as e:
            logger.debug(f"Could not read the FBX bake range: {e}")
            return None

    class WritePlan(NamedTuple):
        """What ONE FBX write does with animation, decided before it.

        :meth:`FbxUtils.write_plan` builds it, and every reader of "does this
        write bake, over what, resampled?" reads it rather than the plugin's
        live flags, which the write's own configuration moves part-way through
        a run: a take split turns the bake on, and any write of the bake flag
        resets the range (:meth:`FbxUtils.apply_write_plan`).
        """

        #: Whether the write bakes complex animation
        #: (``FBXExportBakeComplexAnimation``).
        bakes: bool
        #: Why, in words a log line can carry.
        reason: str = ""
        #: The ``(start, end)`` frames it bakes over; None when it does not
        #: bake, or sets no range of its own.
        range: Optional[Tuple[float, float]] = None
        #: Whether it keys every animated curve on every frame of the range
        #: (:attr:`FbxUtils.RESAMPLE_ALL`).
        resample_all: bool = False

    @staticmethod
    def write_plan(
        bakes: Optional[bool] = None,
        reason: str = "",
        takes: Optional[Tuple[float, float]] = None,
        span: Optional[Tuple[float, float]] = None,
        resample_all: Optional[bool] = None,
    ) -> "FbxUtils.WritePlan":
        """THE plan of one FBX write: whether it bakes, why, over what, resampled.

        A take split always bakes (:meth:`apply_takes`), over at least the
        takes' union. Otherwise the writer says so (*bakes*), or, given None,
        the FBX settings as they stand do -- a loaded preset's, or a reset's
        factory OFF. The Scene Exporter builds one per run (its task manager's
        ``write_plan``) and the hand-off writers one per send; both put the
        settings in place from it and read it back, never the live flags.

        Parameters:
            bakes: Whether the writer bakes; None reads the current settings.
            reason: Why, for the log; derived when empty.
            takes: The ``(start, end)`` union a take split realizes, or None.
            span: The range the writer sets -- its Bake Range reading, a
                hand-off's scene range -- widened to cover *takes*. None keeps
                what the settings hold when they decide, and sets no range when
                *bakes* is given.
            resample_all: Resample All for the write; None takes a split's
                default (on: every take an exact slice) or the settings' value.

        Returns:
            FbxUtils.WritePlan
        """
        if takes:
            start, end = takes
            if span:
                start, end = min(start, span[0]), max(end, span[1])
            return FbxUtils.WritePlan(
                True,
                reason or "it splits the declared takes",
                (start, end),
                True if resample_all is None else bool(resample_all),
            )
        if bakes is None:
            if not FbxUtils.baking_enabled():
                return FbxUtils.WritePlan(
                    False, reason or "the FBX settings do not bake"
                )
            return FbxUtils.WritePlan(
                True,
                reason or "the FBX settings bake",
                span or FbxUtils.bake_range(),
                FbxUtils.export_flag(FbxUtils.RESAMPLE_ALL)
                if resample_all is None
                else bool(resample_all),
            )
        if not bakes:
            return FbxUtils.WritePlan(False, reason or "the writer does not bake")
        return FbxUtils.WritePlan(
            True, reason or "the writer bakes", span, bool(resample_all)
        )

    @staticmethod
    def apply_write_plan(plan: "FbxUtils.WritePlan") -> None:
        """Put *plan* into the FBX settings: the bake flag FIRST, then its range.

        The order is the point. Any write of ``FBXExportBakeComplexAnimation``
        -- on, off, or the value it already holds -- resets the bake range to
        the scene's animation range (measured on Maya 2025 / FBX 2020.3.6: a
        7-9 range read 2-310 after it), so a range set before the flag is lost.
        The hand-off pinned the flag after its take split had set the shots'
        union, and every split hand-off baked its whole animation range.
        """
        FbxUtils.load_plugin()
        mel.eval(
            f"FBXExportBakeComplexAnimation -v {'true' if plan.bakes else 'false'}"
        )
        if not plan.bakes:
            return
        if plan.range:
            mel.eval(f"FBXExportBakeComplexStart -v {plan.range[0]}")
            mel.eval(f"FBXExportBakeComplexEnd -v {plan.range[1]}")
        resample = "true" if plan.resample_all else "false"
        mel.eval(f"{FbxUtils.RESAMPLE_ALL} -v {resample}")

    @staticmethod
    def _take_window(ctx: ptk.ExportContext) -> Optional[Tuple[float, float]]:
        """The window a shotless file's one take declares, in timeline frames
        -- what its audio cues count from (``AudioClips.export_record``;
        mirror of blendertk's): measured off the written file
        (``ctx.take_window``, :meth:`drop_undeclared_takes`), else what Maya's
        writer declares by itself, the playback range (measured on Maya 2025
        / FBX 2020.3.6, 2026-11-05: keys 10-100 under a 1-120 playback range
        declared 1-120, the bake on or off, its range read nowhere). Read
        off the scene alone -- no FBX setting, no plug-in -- so an authoring
        publish asks nothing of a writer. ``None`` for a write that carries
        no animation: it has no take -- unless its writer states the take it
        plays the file on (``ctx.take_window``: a WebXR push's one clip).
        """
        if ctx.take_window:
            return (float(ctx.take_window[0]), float(ctx.take_window[1]))
        if ctx.animated is False:
            return None
        return (
            float(cmds.playbackOptions(q=True, min=True)),
            float(cmds.playbackOptions(q=True, max=True)),
        )

    @classmethod
    @contextlib.contextmanager
    def offsets_folded(
        cls,
        objects: Optional[Iterable[str]] = None,
        plan: Optional["FbxUtils.WritePlan"] = None,
        logger: Optional[logging.Logger] = None,
    ):
        """Around ONE FBX write: ship every node where Maya draws it.

        The plug-in writes a node's TRS and never its offset. A write that
        bakes folds the offset into the baked channels; one that does not
        drops it, and the node ships displaced by it -- measured on Maya 2025 /
        FBX 2020.3.6, a static translate-3 offset at world 0 and a keyed prop
        under a driven-locator rig 3.3 units off. And FBX has no "do not
        inherit": a node with ``inheritsTransform`` off ships as though it
        inherited -- its world keyed as its local in a baking write, its TRS
        alone in a plain one -- and lands its parent's world away (measured
        2026-10-17 through the Unity, Blender and WebXR hand-offs: a pinned
        rig mesh 98-161 cm off).

        So for the write, and put back when the block exits (on an exception
        too), :meth:`SmartBake.fold_offsets` re-anchors each node that ignores
        a parent off the origin under it, inheriting, whatever *plan* (read
        from the current settings when None) says; and when the write does not
        bake it folds every other non-identity offset into its node's own
        channels. A static node takes plain values, no key; a moving one is
        keyed per frame. The bake flag and a loaded preset are never touched:
        turning the bake on instead keys every static offset node on every
        frame, and overrules a preset that chose not to bake. The scope is
        what the plug-in writes: the export set's subtrees and the ancestors
        it carries along. What cannot fold exactly is warned about by name: it
        ships displaced. The Scene Exporter's Flatten Sheared Chains
        re-anchors before its write, which leaves this nothing to do.

        Of a node's meshes the plug-in writes the first, construction history or
        not: the one Maya draws is put before it, and back
        (:meth:`_drawn_meshes_first`). And it can write an instance in another's
        materials: what stands in its way is put after it, and back
        (:meth:`_instances_told_apart`).

        Undo is not recorded, and the selection (the export set), the current
        frame and a held viewport are kept.

        Parameters:
            objects: The export set's roots; None reads the selection.
            plan: This write's :meth:`write_plan`.
            logger: Where the outcome is said; this module's otherwise.

        Yields:
            The nodes folded for the write.
        """
        from mayatk.core_utils._core_utils import CoreUtils

        log = logger or logging.getLogger(__name__)
        plan = plan if plan is not None else cls.write_plan()
        roots = cmds.ls(selection=True, long=True) or [] if objects is None else list(objects)
        shipped = cls._shipped_transforms(roots) if roots else []
        bake_range = None
        if plan.bakes and shipped:
            # The plug-in folds every offset itself: a node that ignores its
            # parent is all a baking write can still ship displaced.
            shipped = [
                node
                for node in shipped
                if not cmds.getAttr(f"{node}.inheritsTransform")
            ]
            if shipped:
                from mayatk.anim_utils._anim_utils import AnimUtils

                bake_range = (
                    plan.range or cls.bake_range() or AnimUtils.scene_animation_range()
                )
        restore = None
        folded: List[str] = []
        fold = cls.hook("offset_fold") if shipped else None
        if shipped and fold is None:
            log.warning(
                "offsetParentMatrix: no offset fold is installed, so this write "
                "ships every offset and every node that ignores its parent as the "
                "plug-in writes them."
            )
        if fold is not None:
            try:
                with contextlib.ExitStack() as held:
                    held.enter_context(CoreUtils.undo_disabled())
                    held.enter_context(CoreUtils.preserved_selection())
                    held.enter_context(CoreUtils.suspended_refresh())
                    result, restore = fold(shipped, bake_range=bake_range)
            except Exception as error:  # noqa: BLE001 -- the write still ships
                log.warning(
                    "offsetParentMatrix: the fold failed and was undone, so this "
                    "write ships every offset and every node that ignores its "
                    f"parent as the plug-in writes them ({error})."
                )
            else:
                declined = result.declined
                folded = [node for node in result.baked if node not in declined]
                anchored = [node for node in folded if node in result.flattened]
                if anchored:
                    log.info(
                        f"Re-anchored {len(anchored)} node(s) that ignore their "
                        "parent (inheritsTransform off) under it for this write "
                        "-- FBX has no 'do not inherit'; put back after it."
                    )
                if len(anchored) < len(folded):
                    log.info(
                        "Folded the offsetParentMatrix of "
                        f"{len(folded) - len(anchored)} node(s) into their own "
                        f"channels for this write -- it does not bake "
                        f"({plan.reason}); put back after it."
                    )
                if declined:
                    cls._warn_offsets_dropped(declined, plan, log)
        try:
            with cls._drawn_meshes_first(roots), cls._instances_told_apart(roots):
                yield folded
        finally:
            if restore is not None:
                try:
                    with CoreUtils.undo_disabled(), CoreUtils.preserved_selection():
                        for warning in restore():
                            log.warning(f"offsetParentMatrix restore: {warning}")
                except Exception as error:  # noqa: BLE001 -- never masks the write's
                    log.error(f"offsetParentMatrix: the fold was not undone: {error}")

    @staticmethod
    @contextlib.contextmanager
    def _drawn_meshes_first(roots: Iterable[str]):
        """Hold the mesh each node under *roots* draws before the history it was
        made from; put each back on the way out.

        Maya's plug-in writes a node's first mesh shape. An edit leaves its input as a
        hidden mesh behind the drawn one, but instancing and unparenting can leave it
        in front: the part then shipped as it was before the edit (measured on a
        production scene, 8 points for 15).
        """
        from mayatk.core_utils._core_utils import CoreUtils

        moved: List[Tuple[str, int]] = []
        roots = list(roots)  # handed nothing, ``ls`` reads the whole scene
        under = dict(dag=True, allPaths=True, type="mesh", intermediateObjects=True, long=True)
        history = cmds.ls(roots, **under) or [] if roots else []
        try:
            with CoreUtils.undo_disabled():
                for node in sorted({path.rsplit("|", 1)[0] for path in history}):
                    children = cmds.listRelatives(node, children=True, fullPath=True) or []
                    meshes = [c for c in children if cmds.nodeType(c) == "mesh"]
                    drawn = next((m for m in meshes if not cmds.getAttr(f"{m}.intermediateObject")), None)
                    if drawn and drawn != meshes[0]:
                        try:
                            cmds.reorder(drawn, front=True)
                        except RuntimeError as error:
                            logger.warning(f"{node}: ships the mesh it was made from, not the one it draws ({error}).")
                        else:
                            moved.append((drawn, children.index(drawn)))
            yield
        finally:
            with CoreUtils.undo_disabled():
                for drawn, place in moved:
                    try:
                        cmds.reorder(drawn, relative=place)
                    except Exception as error:  # noqa: BLE001 -- never masks the write's
                        logger.warning(f"{drawn}: not put back among its siblings ({error}).")

    @staticmethod
    def _instances_mistaken(roots: Iterable[str]) -> List[Tuple[str, str]]:
        """``(node, place)`` for each instance the plug-in would write in another's
        materials: a write of *roots* ships it or one it shares its mesh with, and
        *place*, its sibling, is or holds an earlier instance whose path starts
        with its own (``|bolt_10`` before ``|bolt_1``). The shorter names first."""
        roots = list(roots)  # handed nothing, ``ls`` reads the whole scene
        meshes = cmds.ls(roots, dag=True, type="mesh", noIntermediate=True, long=True) or [] if roots else []
        selection = om.MSelectionList()
        for mesh in meshes:
            selection.add(mesh)
        found: List[Tuple[str, str]] = []
        seen = set()
        for path in (selection.getDagPath(i) for i in range(selection.length())):
            if not path.isInstanced():
                continue
            placed = sorted(om.MDagPath.getAllPathsTo(path.node()), key=lambda p: p.instanceNumber())
            shape = placed[0].fullPathName()
            if shape in seen:
                continue
            seen.add(shape)
            paths = [p.fullPathName().rsplit("|", 1)[0] for p in placed]
            pairs = [
                (later, earlier) for i, later in enumerate(paths) for earlier in paths[:i] if earlier.startswith(later)
            ]
            if not pairs:
                continue
            mesh = om.MFnMesh(path)
            worn = {}
            for node, p in zip(paths, placed):
                groups, faces = mesh.getConnectedShaders(p.instanceNumber())
                worn[node] = [om.MFnDependencyNode(g).name() for g in groups], list(faces)
            if any(worn[later] != worn[earlier] for later, earlier in pairs):
                # All of its names that start alike, so a move undoes no other's.
                found += [
                    (a, a + b[len(a) :].split("|", 1)[0]) for a in paths for b in paths if a != b and b.startswith(a)
                ]
        return sorted(dict.fromkeys(found), key=lambda pair: len(pair[0]))

    @classmethod
    @contextlib.contextmanager
    def _instances_told_apart(cls, roots: Iterable[str]):
        """Hold each instance the plug-in mistakes for another
        (:meth:`_instances_mistaken`) before that one; put each back on the way out.

        Maya's plug-in finds the materials of an instance by the start of its path,
        so one whose name begins an earlier instance's of the same mesh shipped in
        that one's, its own left out of the file
        (``upstream_patches.INSTANCE_MATERIALS``). In the other order each is found.
        """
        from mayatk.core_utils._core_utils import CoreUtils

        def siblings(node: str) -> List[str]:
            parent = node.rsplit("|", 1)[0]
            if not parent:
                return cmds.ls(assemblies=True, long=True) or []
            return cmds.listRelatives(parent, children=True, fullPath=True) or []

        moved: List[Tuple[str, int]] = []
        try:
            with CoreUtils.undo_disabled():
                for node, other in cls._instances_mistaken(roots):
                    order = siblings(node)
                    try:
                        # A negative step moves it up.
                        step = order.index(other) - order.index(node)
                        if not step:
                            raise ValueError("it holds the other")
                        if step < 0:
                            cmds.reorder(node, relative=step)
                            moved.append((node, -step))
                    except (RuntimeError, ValueError) as error:
                        logger.warning(
                            f"{node}: may ship in the materials of {other}, whose name starts with its own; "
                            f"a name that starts no other's avoids it ({error})."
                        )
            yield
        finally:
            with CoreUtils.undo_disabled():
                for node, step in reversed(moved):
                    try:
                        cmds.reorder(node, relative=step)
                    except Exception as error:  # noqa: BLE001 -- never masks the write's
                        logger.warning(f"{node}: not put back among its siblings ({error}).")

    @staticmethod
    def _shipped_transforms(roots: Iterable[str]) -> List[str]:
        """Every transform a write of *roots* ships: their subtrees, and the
        ancestors the plug-in carries along (measured on Maya 2025 / FBX
        2020.3.6: a selected child shipped with its parent)."""
        roots = cmds.ls(list(roots), long=True) or []
        if not roots:
            return []
        above = {
            "|".join(parts[:depth])
            for parts in (path.split("|") for path in roots)
            for depth in range(2, len(parts))
        }
        nodes = []
        if above:  # handed nothing, ``ls`` reads the whole scene
            nodes += cmds.ls(sorted(above), type="transform", long=True) or []
        nodes += cmds.ls(roots, dag=True, type="transform", long=True) or []
        return list(dict.fromkeys(nodes))

    @staticmethod
    def _warn_offsets_dropped(
        declined: Dict[str, str], plan: "FbxUtils.WritePlan", log
    ) -> None:
        """Name each node the write ships displaced, and why: one that ignores
        its parent, or one whose offset an unbaked write drops."""
        link = getattr(log, "log_link", None)

        def named(items: List[Tuple[str, str]]) -> str:
            entries = []
            for node, why in items[:10]:
                leaf = node.rsplit("|", 1)[-1]
                name = link(leaf, "select", node=node) if link else leaf
                why = why.replace("matrix: ", "").replace("inheritance: ", "")
                entries.append(f"{name} ({why})")
            more = f" … and {len(items) - 10} more" if len(items) > 10 else ""
            return f"{'; '.join(entries)}{more}"

        loose = [(n, w) for n, w in declined.items() if w.startswith("inheritance:")]
        offsets = [(n, w) for n, w in declined.items() if (n, w) not in loose]
        if loose:
            log.warning(
                f"This export ships {len(loose)} node(s) that ignore their parent "
                f"(inheritsTransform off) displaced -- {named(loose)}: FBX has no "
                "'do not inherit', so each lands its parent's world away. Parent "
                "it where it should ride, or export through the Scene Exporter "
                "with Flatten Sheared Chains, which re-targets it."
            )
        if offsets:
            log.warning(
                f"This export drops the offsetParentMatrix of {len(offsets)} "
                f"node(s) it could not fold exactly -- {named(offsets)}: the FBX "
                f"write does not bake ({plan.reason}), so each ships displaced by "
                "its offset. A preset with Bake Animation on folds it; a USD "
                "export keeps it."
            )

    #: The plugin property that decides whether an export carries ANY animation.
    #: It is not one of the ``FBXExport*`` commands -- it is the Include-group
    #: checkbox ("Animation" in the export dialog), reachable only through
    #: ``FBXProperty``. Measured on Maya 2025: with it off, an export writes
    #: **zero** AnimationStacks whatever the bake flags say, so every
    #: ``FBXExportBakeComplexAnimation``/``SplitAnimationIntoTakes`` call is
    #: silently discarded. ``FBXResetExport`` restores it to on, but a loaded
    #: EXPORT PRESET carries its own value and bypasses that reset entirely --
    #: which is how a production assembly shipped a 70 MB FBX declaring 12
    #: shots and containing no animation at all (2026-08-30).
    ANIMATION_INCLUDE_PROPERTY = "Export|IncludeGrp|Animation"

    @staticmethod
    def animation_export_enabled() -> bool:
        """Whether this export will carry animation at all.

        The one question every animation option depends on and none of them
        ask. Best-effort: an unreadable property answers ``True``, because the
        factory value is on and a false alarm on every static export is worse
        than the silence this exists to end.
        """
        FbxUtils.load_plugin()
        try:
            return bool(
                mel.eval(f"FBXProperty {FbxUtils.ANIMATION_INCLUDE_PROPERTY} -q")
            )
        except Exception as error:  # noqa: BLE001 — a probe must not fail a write
            logger.debug(
                f"Could not read {FbxUtils.ANIMATION_INCLUDE_PROPERTY}: {error}"
            )
            return True

    @staticmethod
    def set_animation_export(enabled: bool) -> None:
        """Turn the Animation include group on or off (see :attr:`ANIMATION_INCLUDE_PROPERTY`)."""
        FbxUtils.load_plugin()
        value = "true" if enabled else "false"
        mel.eval(f"FBXProperty {FbxUtils.ANIMATION_INCLUDE_PROPERTY} -v {value}")

    @classmethod
    def drop_undeclared_takes(
        cls, fbx_path: str, logger: Optional[logging.Logger] = None
    ) -> Optional[Dict[str, Any]]:
        """Leave *fbx_path* exactly its declared takes, each declaring what it
        should: the ones the shots hold, or a shotless file's one take over what
        it holds.

        The one post-write step every Maya FBX write takes, last before
        anything reads the file (the Scene Exporter's, :meth:`export`'s, the
        hand-offs' and the session hook's: a GLB is converted from its takes).

        With shots: Maya writes its whole-timeline take (``Take 001``) beside
        the takes a split declares (:meth:`apply_takes`), so a scene with
        shots would ship a clip no shot names -- Unity imports one clip per
        take, and a GLB is converted from the file, one animation per take.
        Every take the scene's shots do not declare (:meth:`declared_takes`)
        is dropped, in place (``ptk.FbxMedia.keep_takes``, the rule both
        hosts share); a file the split never reached keeps its one take. A
        shot that moves nothing is then held on the carrier, so its take is a
        clip wherever the file goes (``ptk.FbxMedia.hold_takes``).

        With none: Maya's writer declares the one take's window as the
        playback range whatever the take holds (:meth:`_take_window`), and
        Unity cuts its clip by that window while a GLB plays the keys. The
        file is MEASURED -- every curve it holds, an ancestor the plug-in
        carried along included -- and its window fitted to them
        (``ptk.FbxMedia.fit_take_windows``); the records that count from the
        take's start are then cut again over that window, in the file
        (:meth:`_recut_records`). Nothing in the scene moves.

        Never raises: a take left in the file is the old file, not a broken
        one (the verifier's ``fbx_takes`` gate names it).

        Returns:
            The ``drop_takes`` report, or ``None`` when nothing was dropped.
        """
        log = logger if logger is not None else logging.getLogger(__name__)
        try:
            declared = [take["name"] for take in cls.declared_takes()]
        except Exception:  # noqa: BLE001 - the write already happened
            log.warning("The declared takes could not be read.", exc_info=True)
            return None
        if declared:
            dropped = ptk.FbxMedia.keep_takes(fbx_path, declared, logger=log)
            if cls.animation_export_enabled():
                ptk.FbxMedia.hold_takes(fbx_path, logger=log)
            return dropped
        cls._fit_shotless_take(fbx_path, log)
        return None

    @classmethod
    def _fit_shotless_take(
        cls, fbx_path: str, log: logging.Logger
    ) -> Optional[Tuple[float, float]]:
        """Fit the one take of the shotless FBX at *fbx_path* to what it
        holds (``ptk.FbxMedia.fit_take_windows``) and cut the records that
        count from its start over that window (:meth:`_recut_records`).
        An emissive group's weight is keyed in its material, whose curve the
        file does not hold, so the take covers the effects' keys as well; and
        where a record plays on a take nothing moves in, the carrier holds it
        (``ptk.FbxMedia.hold_takes``). Skipped for a write that holds no keys:
        its Animation include group off, or nothing keyed and no bake to
        sample.

        Returns:
            The window it declares now, in timeline frames, or ``None``.
        """
        try:
            if not cls.animation_export_enabled() or not (
                cmds.ls(type="animCurve") or cls.baking_enabled()
            ):
                return None
            windows = ptk.FbxMedia.fit_take_windows(fbx_path, logger=log)
            if len(windows) != 1:
                return None
            ((take, (start, end)),) = windows.items()
            fps = float(mel.eval("currentTimeUnitToFPS"))
            frames = cls._effect_frames(fbx_path)
            if frames is not None:
                start, end = min(start, frames[0] / fps), max(end, frames[1] / fps)
            window = (round(start * fps, 6), round(end * fps, 6))
            log.debug(f"The shotless take declares {window[0]:g}-{window[1]:g}, what it holds.")
            cls._recut_records(fbx_path, window, log)
            ptk.FbxMedia.hold_takes(fbx_path, {take: (start, end)}, shotless=True, logger=log)
            return window
        except Exception:  # noqa: BLE001 - the write already happened
            log.warning("The shotless take could not be fitted.", exc_info=True)
            return None

    @staticmethod
    def _held_nodes(fbx_path: str) -> FrozenSet[str]:
        """The nodes the FBX at *fbx_path* holds, each by its path in it."""
        fbx = ptk.FbxFile.load(fbx_path, raw_payloads=False)
        return frozenset(filter(None, (fbx.object_path(node) for node in fbx.iter_objects() if node["name"] == "Model")))

    @classmethod
    def _effect_frames(cls, fbx_path: str) -> Optional[Tuple[float, float]]:
        """The timeline frames the render effects the FBX at *fbx_path* carries
        are keyed over, or ``None`` when it carries none."""
        if not ptk.FbxMedia.record(fbx_path, ptk.SceneRecords.VISIBILITY.key):
            return None
        from mayatk.mat_utils.render_opacity.render_effects import RenderEffects

        stated = RenderEffects.effect_curves(ptk.ExportContext(nodes=cls._held_nodes(fbx_path)))
        frames = [float(key[0]) for curve in stated.get("curves") or () for key in curve["keys"]]
        return (min(frames), max(frames)) if frames else None

    @classmethod
    def _recut_records(
        cls, fbx_path: str, window: Tuple[float, float], log: logging.Logger
    ) -> None:
        """Cut the records that count from the take's start -- ``audio`` and
        ``render_effects`` -- the shotless FBX at *fbx_path* carries over the
        window its one take declares, measured off the file (*window*,
        timeline frames): each producer runs again with ``ctx.take_window``
        and the result replaces the file's copy (``ptk.FbxMedia.set_record``),
        the audio's ``media`` kept.

        Published after measuring rather than rebased: a record written before
        the write was cut over the window Maya's writer declares (the playback
        range), and a sound or a key that window cut off is gone from it -- a
        shift by the difference cannot bring it back. The producers cut the
        scene's own sounds and curves over the measured window, so nothing is
        predicted, scoped to the nodes the file holds (``render_effects`` is
        export-scoped: the write's scope is the file's). A record the file
        does not carry is left alone.
        """
        stored = {
            spec: ptk.FbxMedia.record(fbx_path, spec.key)
            for spec in (ptk.SceneRecords.AUDIO, ptk.SceneRecords.VISIBILITY)
        }
        # (Without the ids its entries point by, which set_record writes for its own.)
        stored = {spec: spec.without_ids(payload) for spec, payload in stored.items() if isinstance(payload, dict)}
        if not stored:
            return
        ctx = ptk.ExportContext(animated=True, take_window=window, nodes=cls._held_nodes(fbx_path))
        for spec, stored_payload in stored.items():
            producer = next(iter(cls.producers([spec]).values()), None)
            if producer is None:
                continue
            record = producer(ctx)
            if record is None and spec is ptk.SceneRecords.AUDIO:
                record = spec.make({"cues": []})  # no sound in the measured take
            if record is None:
                continue
            payload = dict(record.payload)
            if "media" in stored_payload:
                payload["media"] = stored_payload["media"]
            if spec.without_ids(payload) != stored_payload:
                ptk.FbxMedia.set_record(fbx_path, spec.key, payload)
                log.debug(
                    f"The {spec.key} record counts from the shotless take's "
                    f"{window[0]:g}, where the file declares it."
                )

    @staticmethod
    def reset_takes() -> None:
        """Clear FBX take definitions and restore pre-takes bake-complex state.

        Take splits *and* the bake-complex enable/range are global, sticky
        exporter options: without the restore, the ``-v true`` + union range
        that :meth:`apply_takes` set would leak into every later export this
        session (and flip ``set_bake_animation_range``'s enabled check). The
        Animation include group :meth:`apply_takes` turns on, and the Resample
        All it sets for the write, are restored with them, for the same reason
        and from the same capture -- but only when that call actually CHANGED
        them, so a property this build could not read is never written back on
        a guess.
        """
        FbxUtils.load_plugin()
        mel.eval("FBXExportSplitAnimationIntoTakes -c")
        saved = FbxUtils._saved_bake_state
        if saved is not None:
            FbxUtils._saved_bake_state = None
            enabled, start, end, animation_flipped, resample_prior = saved
            mel.eval(
                f"FBXExportBakeComplexAnimation -v {'true' if enabled else 'false'}"
            )
            mel.eval(f"FBXExportBakeComplexStart -v {start}")
            mel.eval(f"FBXExportBakeComplexEnd -v {end}")
            if animation_flipped:
                FbxUtils.set_animation_export(False)
            if resample_prior is not None:
                prior = "true" if resample_prior else "false"
                mel.eval(f"{FbxUtils.RESAMPLE_ALL} -v {prior}")

    #: The plugin's "Resample All": bake EVERY animated curve on every frame
    #: of the bake range, not only the complex ones. What makes a take split
    #: exact (:meth:`apply_takes`).
    RESAMPLE_ALL = "FBXExportBakeResampleAnimation"

    @staticmethod
    def apply_takes(takes: Iterable[Any], resample: bool = True) -> int:
        """Configure FBX export to emit one AnimStack (Unity clip) per take.

        Enables bake-complex, sets the **union** bake range over all takes (safe
        regardless of whether Maya bakes per-take or clips from the global
        range), clears prior take state, then declares each take.

        With *resample* (the default) every take is an exact slice of the
        animation. ``FBXExportSplitAnimationIntoTakes`` restricts each curve to
        a take's window before writing it and bake-complex bakes only complex
        animation, so a plainly keyed curve with no key inside a take
        contributes NO channel to it -- the node plays its rest pose for that
        whole shot -- and a take's keys stop at its last in-window key. Unity
        plays those takes as the shot clips: measured in Unity 6000.3, a
        50-frame shot imported 40 frames long with two of its three nodes
        frozen and the shot after it as a clip with no curves at all, while
        the whole-timeline take was right. Resample All
        (:attr:`RESAMPLE_ALL`) keys every animated curve on every frame of the
        bake range first, and the split then carries every channel across
        every take's window (measured: 0 channels missing, every take keyed on
        each of its frames). The takes are every deliverable's clips -- the
        FBX's for Unity, the GLB's converted from them -- so a split always
        resamples; *resample* off ships the curves as keyed, and then OFF,
        not merely left alone: a loaded preset's Resample All would still
        resample that write.

        Also guarantees the Animation include group
        (:attr:`ANIMATION_INCLUDE_PROPERTY`), because without it every line
        above is discarded by the plugin: an export preset that excludes
        animation made this method configure 12 takes, log that it had, and
        ship a file with zero AnimationStacks (measured on a production
        assembly, 2026-08-30). Forcing it is the same call this method already
        makes for bake-complex -- a caller asking for animation TAKES has asked
        for animation -- and :meth:`reset_takes` restores the user's value with
        the rest of the capture. The flip is WARNED rather than silent: it
        means the loaded preset disagrees with the export about what ships.

        Parameters:
            takes: Sequence of ``{"name","start","end"}`` mappings (what
                ``ShotStore.declared_takes`` returns: the ones the shots hold) or
                ``(name, start, end)`` tuples.
            resample: Resample All for the write, whatever a preset left:
                on, so every take carries every channel; off, so the curves
                ship as keyed. Restored by :meth:`reset_takes`.

        Returns:
            int: Number of takes defined.  Empty input only clears state.
        """
        FbxUtils.reset_takes()  # also ensures the fbxmaya plugin is loaded

        norm = FbxUtils._normalized_takes(takes)
        if not norm:
            return 0

        union_start, union_end = FbxUtils.takes_span(norm)
        # Capture the user's bake-complex settings once (reset_takes restores
        # them); reset_takes above already consumed any prior capture, so a
        # repeated apply never overwrites the true pre-takes state.
        # The include group is recorded as "did THIS call turn it on", not as
        # its prior value: reset_takes then writes only what was actually
        # changed, so a property this build could not read is never written
        # back on a guess (`animation_export_enabled` answers True when it
        # cannot read it). Resample All likewise: its prior value, kept only
        # when this call changes it.
        flipping = not FbxUtils.animation_export_enabled()
        resample = bool(resample)
        resample_prior = (
            not resample
            if FbxUtils.export_flag(FbxUtils.RESAMPLE_ALL) != resample
            else None
        )
        if FbxUtils._saved_bake_state is None:
            FbxUtils._saved_bake_state = (
                FbxUtils.baking_enabled(),
                mel.eval("FBXExportBakeComplexStart -q"),
                mel.eval("FBXExportBakeComplexEnd -q"),
                flipping,
                resample_prior,
            )
        mel.eval("FBXExportBakeComplexAnimation -v true")
        mel.eval(f"FBXExportBakeComplexStart -v {union_start}")
        mel.eval(f"FBXExportBakeComplexEnd -v {union_end}")
        if resample_prior is not None:
            value = "true" if resample else "false"
            mel.eval(f"{FbxUtils.RESAMPLE_ALL} -v {value}")
        if flipping:
            # The one setting that makes everything above a no-op. Warned, not
            # whispered: it is the loaded preset overruling the export, and the
            # only visible symptom is a deliverable that plays nothing.
            FbxUtils.set_animation_export(True)
            logger.warning(
                "FBX animation export was DISABLED "
                f"({FbxUtils.ANIMATION_INCLUDE_PROPERTY} off -- an export preset "
                f"that excludes animation); enabled it for the {len(norm)} "
                "declared take(s), which would otherwise have shipped a file "
                "with no animation at all. Restored after the write."
            )

        for name, start, end in norm:
            safe = name.replace('"', "")  # MEL string guard
            mel.eval(f'FBXExportSplitAnimationIntoTakes -v "{safe}" {start} {end}')

        logger.info(
            f"Configured {len(norm)} FBX take(s); bake range {union_start}-{union_end}."
        )
        return len(norm)

    @staticmethod
    def _normalized_takes(takes: Iterable[Any]) -> List[Tuple[str, int, int]]:
        """*takes* (``{"name","start","end"}`` mappings or ``(name, start,
        end)`` tuples) as ``(name, start, end)`` on whole frames -- the form
        :meth:`apply_takes` declares them in."""
        norm = []
        for take in takes or []:
            if isinstance(take, dict):
                name, start, end = take["name"], take["start"], take["end"]
            else:
                name, start, end = take
            norm.append((str(name), int(round(start)), int(round(end))))
        return norm

    @staticmethod
    def takes_span(takes: Iterable[Any]) -> Optional[Tuple[int, int]]:
        """The ``(start, end)`` union of *takes* -- the bake range
        :meth:`apply_takes` sets for them -- or None when there are none.

        Parameters:
            takes: What :meth:`apply_takes` takes (or its normalized triples).
        """
        norm = FbxUtils._normalized_takes(takes)
        if not norm:
            return None
        return min(s for _, s, _ in norm), max(e for _, _, e in norm)

    @staticmethod
    def declared_takes() -> list:
        """The takes an export of this scene splits: the ones the scene's shots
        hold (a shot that names none is its own), each named by its clip and
        spanning its range (``ShotStore.declared_takes``) -- what
        :meth:`apply_takes_from_node`
        realizes by default. The shot record states no frames (each shot's
        take holds them), so the store is the one source of the ranges at
        export time. ``[]`` when the scene has no shots: the write then ships
        Maya's one whole-timeline take.

        The store is the shots producer's class (:attr:`PRODUCERS`), resolved
        as every producer is -- lazily, so an uninstalled subsystem declares
        nothing rather than blocking an export. A store that cannot be read
        raises: an FBX that splits takes must not ship one whole-timeline take
        in their place. A probe that can do without them catches it (the USD
        write's sampling range)."""
        module, name, _method = FbxUtils.PRODUCERS[ptk.SceneRecords.SHOTS]
        try:
            store = ptk.SceneRecords.resolve_class(module, name)
        except ImportError:
            logger.debug("No shot store to declare takes.", exc_info=True)
            return []
        return store.declared_takes()

    @staticmethod
    def apply_takes_from_node(
        node: Optional[str] = None, attr: Optional[str] = None, resample: bool = True
    ) -> int:
        """Realize the takes the scene declares into FBX export state.

        Defaults to the scene's shots -- one take per shot, named after it
        and spanning its range (:meth:`declared_takes`) -- so this realizes
        whatever takes the scene declares.  An
        explicit *attr* reads a JSON take list off *node* (the carrier when
        ``None``) instead; a *node* alone names no list: it arms nothing, and
        warns why.

        Parameters:
            node: Node to read a JSON take list from (with *attr*).
            attr: Attribute holding that list.
            resample: Forwarded to :meth:`apply_takes` -- whether every take
                is an exact slice (on unless nothing reads the takes).

        Returns:
            int: Number of takes defined (0 if nothing is declared).
        """
        import json
        from mayatk.node_utils.data_nodes import DataNodes

        if node is None and attr is None:
            defs = FbxUtils.declared_takes()
        else:
            if not attr:
                # Until 0.28.0 a node alone read the retired ``fbx_takes``
                # channel; say why nothing is armed rather than return 0.
                logger.warning(
                    f"apply_takes_from_node(node={node!r}) armed no takes: a take "
                    "list is read only from an explicit attr=, and the retired "
                    "'fbx_takes' channel is no default."
                )
                return 0
            node = node or DataNodes.get_export_node(create=False)
            if (
                node is None
                or not cmds.objExists(node)
                or not cmds.attributeQuery(attr, node=node, exists=True)
            ):
                return 0
            raw = cmds.getAttr(f"{node}.{attr}")
            try:
                defs = json.loads(raw) if raw else None
            except (ValueError, TypeError):
                logger.warning(f"Could not parse take defs from {node}.{attr}")
                return 0
        if not defs:
            return 0
        return FbxUtils.apply_takes(defs, resample=resample)

    # ------------------------------------------------------------------
    # Export metadata: producers, stagers, the bracket and the session hook
    # ------------------------------------------------------------------
    #
    # A PRODUCER computes one scene record from live scene state and RETURNS
    # it; it never writes.  ``ptk.ExportSnapshot`` orders the producers by
    # the records' declared dependencies, hands each the ``ptk.ExportContext``
    # (the exporter's decisions as input, plus every record produced before
    # it) and commits the carrier ONCE, handoff block included -- so an
    # exporter's decision (whether the write carries animation) is an input the
    # producer reads, never a patch applied after it that a second run would
    # overwrite.  A STAGER mutates the scene for the write (a preview
    # standing down) and undoes it after; it produces no record.  The export
    # bracket owns both lifecycles.  The session hook runs the subsystems
    # that opted in for ANY FBX export (File > Export, the Game Exporter, a
    # raw ``cmds.file``), so their records ride out fresh.

    #: The host a tool outside this library registers its producers, stagers
    #: and record owners under (``ptk.SceneRecords.registered_hooks``): an
    #: installed one joins :attr:`PRODUCERS` and :attr:`STAGERS` unimported.
    HOST = "maya"

    #: The records this DCC produces: ``ptk.SceneRecords`` spec -> (module,
    #: class, classmethod taking the ExportContext).  Add a producer HERE and
    #: declare its record THERE; an unregistered key fails
    #: ``SceneRecords.check_producers`` (pinned by test_fbx_export_preparers).
    #: Resolved lazily, so an uninstalled subsystem is skipped rather than
    #: blocking an export.  Order is irrelevant: the snapshot orders by the
    #: records' ``after``.
    PRODUCERS: Dict[Any, Tuple[str, str, str]] = {
        ptk.SceneRecords.SHOTS: (
            "mayatk.anim_utils.shots._shots",
            "ShotStore",
            "produce_export_records",
        ),
        ptk.SceneRecords.VISIBILITY: (
            "mayatk.mat_utils.render_opacity.render_effects",
            "RenderEffects",
            "export_record",
        ),
        ptk.SceneRecords.AUDIO: (
            "mayatk.audio_utils.audio_clips._audio_clips",
            "AudioClips",
            "export_record",
        ),
        ptk.SceneRecords.SHADOWS: (
            "mayatk.rig_utils.shadow_rig._shadow_rig",
            "ShadowRig",
            "export_record",
        ),
        ptk.SceneRecords.ARTICULATION: (
            "mayatk.rig_utils.articulated_rig._articulated_rig",
            "ArticulatedRig",
            "export_record",
        ),
        ptk.SceneRecords.LIGHTMAPS: (
            "mayatk.light_utils.lightmap_baker.lightmap_records",
            "LightmapRecords",
            "export_record",
        ),
        ptk.SceneRecords.LODS: (
            "mayatk.edit_utils.lods",
            "LodUtils",
            "export_record",
        ),
        ptk.SceneRecords.MATERIALS: (
            "mayatk.env_utils.material_records",
            "MaterialRecords",
            "export_record",
        ),
    }

    #: Export stagers: name -> (module, class, prepare, finish).  ``prepare``
    #: runs when a bracket opens (after which the producers see the staged
    #: scene), ``finish`` when it closes -- AFTER the FBX write and the GLB
    #: conversion that follows it, in reverse order, so the artist gets the
    #: scene back as it was.  A ``None`` finish is a one-way stage: old data
    #: moved to its new home once.
    STAGERS: Dict[str, Tuple[str, str, str, Optional[str]]] = {
        # One-way: a marker baked before 2026-09-23 still carries its map's
        # folder, and markers ride every FBX -- lifted into the private record
        # before the write, so an old scene ships clean without a re-bake.
        "lightmap_folder_hints": (
            "mayatk.light_utils.lightmap_baker.lightmap_records",
            "LightmapRecords",
            "migrate_folder_hints",
            None,
        ),
        # A live preview puts its own shader on the shadow plane it draws.
        # Whether a plane wears one is read off the scene, so one saved with a
        # preview on ships the plane's material from a session that turned none
        # on.
        "shadow_preview": (
            "mayatk.rig_utils.shadow_rig.shadow_preview",
            "ShadowPreview",
            "hold_previews",
            "release_previews",
        ),
    }

    #: The :attr:`STAGERS` of what only the viewport shows: they run wherever the
    #: scene is read for a write -- in every bracket, around a publish, before a
    #: File > Export -- whatever stagers a call names, as the session's do.
    DISPLAY_STAGERS: Tuple[str, ...] = ("shadow_preview",)

    #: Record keys whose producer runs on the any-export session hook
    #: (``enable_export_producer``): authoring a shot, creating an audio
    #: track opts that subsystem in, so a File > Export carries its record.
    _session_producers: Set[str] = set()
    #: Session stagers: name -> (prepare, finish), either may be None.  Run
    #: by every bracket AND by the session hook.
    _session_stagers: Dict[str, Tuple[Optional[Callable], Optional[Callable]]] = {}

    @staticmethod
    def _resolve_row(
        label: str, module_path: str, cls_name: str, *methods: Optional[str]
    ) -> Optional[Tuple[Optional[Callable], ...]]:
        """The callables a :attr:`PRODUCERS` / :attr:`STAGERS` row names.

        ``None`` when the row's module or class cannot be imported -- an
        uninstalled subsystem is fine, and only debug-logged.  A method the
        class does not have resolves to ``None`` with a WARNING: that is a
        misspelt row, and skipping it quietly would stop a record shipping (or
        a stager finishing) with no sign of why.  A column the row leaves
        ``None`` resolves to ``None`` quietly: a declared one-way stage. The
        rule is ``ptk.SceneRecords.resolve_row``, logged here.
        """
        return ptk.SceneRecords.resolve_row(
            label, module_path, cls_name, *methods, log=logger
        )

    @classmethod
    def producers(cls, only: Optional[Iterable[Any]] = None) -> Dict[Any, Callable]:
        """:attr:`PRODUCERS` resolved to callables, unimportable ones skipped;
        *only* (specs or keys) narrows the table."""
        return ptk.SceneRecords.resolved_producers(
            cls.PRODUCERS, cls.HOST, only, log=logger
        )

    @classmethod
    def export_context(
        cls,
        mode: str = ptk.ExportContext.PIPELINE,
        writer: str = "fbx",
        writer_options: Optional[Dict[str, Any]] = None,
        **decisions,
    ) -> ptk.ExportContext:
        """A context for this scene: provenance filled in, *decisions*
        (``rendering``, ``scope``) as given.

        A *scope* names the nodes the write ships as well (``nodes``: every
        DAG node under its roots, and for the FBX writer their ancestors,
        :meth:`_shipped_nodes`), what the snapshot
        narrows each export-scoped record by -- once, here, so no producer
        walks the export set again. The *writer* (``"fbx"``, ``"usd"``) and
        its *writer_options* state the meters one scene unit is in the file,
        which a producer turns its lengths into meters by (``unit_scale``:
        ``ptk.ExportContext.WRITER_UNITS``), so no producer reads the scene's
        unit for it, and whether it carries animation at all
        (``animated``: :meth:`animation_export_enabled`, the FBX plug-in's
        Animation include group as the loaded preset left it; ``None`` for
        another writer, with the plug-in unloaded -- no FBX write is under
        way, and none is loaded to ask -- or outside Maya). *omit* names
        nodes under the scope the write leaves out, by path (the Scene Exporter's Most
        Detailed Only levels): none of them ships, so no record names them.
        *excluded* names the records the write ships none of, by key (the
        Scene Exporter's Exclude Audio, ``ExportRun.excluded_records``):
        ``ptk.ExportContext.excluded``, never produced."""
        from mayatk.env_utils._env_utils import EnvUtils

        source = {"application": "maya"}
        try:  # ``cmds`` is None outside Maya (the module's import guard)
            source["version"] = cmds.about(version=True)
            # Provenance, not identity -- see ``HandoffSource`` (ptk.HandoffRecord).
            source["scene"] = (
                os.path.basename(EnvUtils.saved_scene_path() or "") or None
            )
        except Exception:  # noqa: BLE001 - provenance never costs an export
            pass
        omit = frozenset(decisions.pop("omit", None) or ())
        if decisions.get("scope") is not None and "nodes" not in decisions:
            # The FBX writer ships each node's parent chain; a USD write keeps
            # an ancestor as a bare Xform, its geometry left out.
            decisions["nodes"] = cls._shipped_nodes(decisions["scope"], parent_chain=writer == "fbx")
        if omit and decisions.get("nodes") is not None:
            decisions["nodes"] = frozenset(decisions["nodes"]) - omit
        if "unit_scale" not in decisions:
            decisions["unit_scale"] = cls._writer_unit(writer, writer_options)
        if "animated" not in decisions and mode != ptk.ExportContext.AUTHORING:
            # Not for an authoring publish, which writes nothing (and must not
            # load the FBX plug-in after every shot edit to say so).
            decisions["animated"] = cls._writer_animates(writer)
        return ptk.ExportContext(mode=mode, source=source, **decisions)

    @classmethod
    def _writer_animates(cls, writer: str) -> Optional[bool]:
        """Whether Maya's *writer* will write animation
        (``ptk.ExportContext.animated``): for the FBX writer, its Animation
        include group (:meth:`animation_export_enabled`); ``None`` for another
        writer, or outside Maya."""
        if cmds is None or writer != "fbx":
            return None
        if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            # No FBX write is in progress without it (a .ma export fires the
            # same hook): nothing to state, and nothing to load.
            return None
        return cls.animation_export_enabled()

    @classmethod
    def _writer_unit(
        cls, writer: str, options: Optional[Dict[str, Any]] = None
    ) -> Optional[float]:
        """The meters one working unit is in the file Maya's *writer* writes
        (``ptk.ExportContext.writer_unit``); ``None`` outside Maya, where the
        scene states no unit."""
        from mayatk.core_utils.units import Units

        if cmds is None:
            return None
        return ptk.ExportContext.writer_unit(
            cls.HOST, writer, Units.metres_per("working"), options
        )

    @staticmethod
    def _shipped_nodes(roots: Iterable[str], parent_chain: bool = False) -> Optional[frozenset]:
        """The path of every DAG node a write of *roots* ships
        (``ptk.ExportContext.nodes``): each root and everything under it, shapes
        included, and with *parent_chain* its ancestors too (the FBX writer keeps a
        selected node's parents whole, ``ptk.SceneDataSidecarBase.with_ancestors``: a
        LOD group above levels chosen alone ships); ``None`` outside Maya, where no
        node can be named."""
        if cmds is None:
            return None
        roots = [str(root) for root in roots or ()]
        if not roots:
            return frozenset()
        nodes = cmds.ls(roots, dag=True, long=True) or []
        if parent_chain:
            nodes = ptk.SceneDataSidecarBase.with_ancestors(nodes)
        return frozenset(filter(None, nodes))

    @classmethod
    def publish(
        cls,
        ctx: Optional[ptk.ExportContext] = None,
        only: Optional[Iterable[Any]] = None,
    ) -> ptk.ExportSnapshot:
        """Assemble every producer's record, ONCE for a write.

        The one call an export pipeline makes for what its file states: the records
        are composed (``ptk.ExportSnapshot.compose``) and the scene is left as it is.
        In a bracket they are what :meth:`finish_write` puts in the file. An AUTHORING
        publish, a tool's own, stores them instead (``ptk.ExportSnapshot.commit``).
        *ctx* carries the exporter's decisions (a pipeline context for this
        scene by default); *only* narrows the run to the named records, the others
        as the scene has them stored.  What
        the scene has stored of an authored record stands where its producer
        states nothing in its place: a delivery opened again holds its bakes'
        records and none of the marks they are read from (measured: a preview
        push wiped a lightmap manifest and previewed the asset unlit).  Each
        producer is isolated -- one failing
        subsystem never blocks the others, and its record is left out of the
        write, or as stored by an authoring publish.

        Producers always see the STAGED scene: outside a bracket, the stagers
        that always run are prepared for the publish (a shadow preview detaches
        before the shadow record is read -- the preview must never reach the
        record) and those it prepared are finished after it, for no write follows one
        (an authoring publish stood the preview down until the next export).
        A writer that publishes before its bracket opens
        stages first (:meth:`stage`), and its stagers stay prepared through
        its write.

        The selection is preserved, and outside an AUTHORING publish the undo queue
        left alone: a stager may make a node, and the selection IS the export set of
        a selected-only write (measured: a bracketed ``FBXExport -s`` shipped only
        ``data_export``).

        Returns:
            ptk.ExportSnapshot: What was produced and is stated -- the sidecar,
            the export log and the verifier read this object, not the node.
        """
        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.node_utils.data_nodes import DataNodes

        ctx = ctx or cls.export_context()
        authoring = ctx.mode == ptk.ExportContext.AUTHORING
        staged = (
            contextlib.nullcontext()  # the bracket staged, and finishes
            if cls._export_depth
            else ptk.SceneRecords.staged(
                cls.stagers(()), cls._bracket_state()["standing"], logger
            )
        )
        recorded = contextlib.nullcontext() if authoring else CoreUtils.undo_disabled()
        with recorded, CoreUtils.preserved_selection(), staged:
            snapshot = ptk.ExportSnapshot.assemble(cls.producers(only), ctx)
            (snapshot.commit if authoring else snapshot.compose)(DataNodes)
        if cls._export_depth and not authoring:
            cls._bracket_state()["written"] = snapshot.written
        return snapshot

    @classmethod
    def publish_authored(
        cls, records: Dict[Any, Any], taken_back: Optional[Dict[Any, Any]] = None
    ) -> ptk.ExportSnapshot:
        """Commit a tool's own records at AUTHORING time, with this scene's
        provenance.

        *records* maps a record spec (or key) to a ``ptk.Record``, a payload,
        or a falsy value (the tool states nothing now), and *taken_back* what
        the tool removed -- what ``ptk.ExportSnapshot.publish`` takes; this adds the context
        (:meth:`export_context` in ``AUTHORING`` mode), so the handoff block
        it restamps names the application and scene rather than ``null``.
        Runs no stager: an authoring publish is not a write.

        Returns:
            ptk.ExportSnapshot: The committed snapshot.
        """
        from mayatk.node_utils.data_nodes import DataNodes

        return ptk.ExportSnapshot.publish(
            DataNodes,
            records,
            cls.export_context(mode=ptk.ExportContext.AUTHORING),
            taken_back=taken_back,
        )

    # -- stagers ---------------------------------------------------------

    @classmethod
    def stagers(
        cls, names: Optional[Iterable[str]] = None
    ) -> Dict[str, Tuple[Optional[Callable], Optional[Callable]]]:
        """The stager table for a bracket: the known stagers (*names* narrows
        them; ``None`` = all) resolved to callables, then every session stager
        -- those and :attr:`DISPLAY_STAGERS` always run."""
        if names is not None:
            names = {*names, *cls.DISPLAY_STAGERS}
        table = ptk.SceneRecords.resolved_stagers(cls.STAGERS, cls.HOST, names, log=logger)
        table.update(cls._session_stagers)
        return table

    @classmethod
    def stage(
        cls, names: Optional[Iterable[str]] = None
    ) -> Dict[str, Tuple[Optional[Callable], Optional[Callable]]]:
        """Run every stager's ``prepare`` now and return the table that ran.

        The scene as the write will see it, without opening a bracket: the
        Scene Exporter stages from its publishing task, so the checks that
        run after that task and the hierarchy baseline the write records see
        the same scene. The bracket that follows
        stages again -- ``prepare`` is idempotent -- and finishes after the
        write. A cancel in a ``prepare`` finishes the whole table first.
        *names* narrows the known stagers; session stagers always run.
        """
        table = cls.stagers(names)
        try:
            cls._run_stagers("prepare", table)
        except BaseException:
            cls._run_stagers("finish", table)
            raise
        return table

    @staticmethod
    def _run_stagers(phase: str, table) -> None:
        """``ptk.SceneRecords.run_stagers`` of *table* for this write.

        The selection is preserved: it IS the export set of a selected-only
        write, and a stager that creates a node (a preview's shader) would
        replace it -- before the write, or the user's own after it. Outside the
        undo queue, the selection put back too: the finish puts back what the
        prepare changed, so an undo has nothing of either to go through.
        """
        from mayatk.core_utils._core_utils import CoreUtils

        standing = FbxUtils._bracket_state()["standing"]
        with CoreUtils.undo_disabled(), CoreUtils.preserved_selection():
            ptk.SceneRecords.run_stagers(phase, table, log=logger, standing=standing)

    # -- the bracket -------------------------------------------------------

    @classmethod
    def begin_export(
        cls,
        ctx: Optional[ptk.ExportContext] = None,
        only: Optional[Iterable[Any]] = None,
        stagers: Optional[Iterable[str]] = None,
    ) -> Optional[ptk.ExportSnapshot]:
        """Open an export bracket (outermost only): stage the scene, then --
        when a *ctx* or *only* is given -- publish.

        Pair with :meth:`end_export` in a ``finally``; :meth:`export_prepared`
        is the context-manager form.  While a bracket is open the session's
        before/after hooks stand down -- the bracket owns the lifecycle.  A
        pipeline that published from its own task opens the bracket with no
        context: the stagers run, nothing is produced twice.
        *stagers* names the known stagers to run (``None`` = all); session
        stagers always run.

        *only* narrows the publish to those records (specs or keys); given
        without a *ctx* it publishes with a pipeline context for this scene,
        which is what ``only`` meant before the bracket took a context.  Stager
        names belong in *stagers*, not here.

        Returns:
            The snapshot published here, or ``None``.
        """
        if cls._bracket_depth_add(1) != 1:
            return None
        try:
            if isinstance(ctx, (list, tuple, set, frozenset)):
                ctx, only = None, ctx  # the pre-2026-09-18 positional ``only``
            if only is not None:
                only = list(only)
                ctx = ctx or cls.export_context()
            # Kept before it runs: a cancel in a ``prepare`` finishes it below.
            table = cls.stagers(stagers)
            cls._bracket_state()["stager_table"] = table
            cls._run_stagers("prepare", table)
            return cls.publish(ctx, only) if ctx is not None else None
        except BaseException:
            # The caller's ``finally: end_export()`` is not reached when the
            # bracket fails to OPEN: finish what was staged and leave the
            # depth as it was found.
            cls._bracket_depth_add(-1)
            cls._bracket_state().pop("written", None)
            cls._run_stagers("finish", cls._bracket_state().pop("stager_table", None) or {})
            raise

    @classmethod
    def end_export(cls) -> None:
        """Close an export bracket (outermost only): forget what was published for
        its write, and run the stagers' finish."""
        if cls._export_depth <= 0:
            return
        if cls._bracket_depth_add(-1) == 0:
            state = cls._bracket_state()
            state.pop("written", None)
            table = state.pop("stager_table", None)
            cls._run_stagers("finish", table if table is not None else cls.stagers())

    @classmethod
    @contextlib.contextmanager
    def export_prepared(
        cls,
        ctx: Optional[ptk.ExportContext] = None,
        only: Optional[Iterable[Any]] = None,
        stagers: Optional[Iterable[str]] = None,
    ):
        """Stage the scene (and publish, given a *ctx* or *only* -- see
        :meth:`begin_export`) for an export; finish on exit -- AFTER
        everything inside the block, so an FBX write followed by a GLB
        conversion both see the staged scene.  Nested use is fine; the
        outermost bracket owns the lifecycle.  Yields the snapshot
        :meth:`begin_export` published, or ``None``."""
        snapshot = cls.begin_export(ctx, only, stagers)
        try:
            yield snapshot
        finally:
            cls.end_export()

    @staticmethod
    @contextlib.contextmanager
    def scratch_export():
        """Bracket for a THROWAWAY FBX write: the session hooks stand down.

        A UV round-trip's duplicates or a bake source is not a deliverable,
        so nothing inside prepares the scene for one: no stager runs, no
        producer publishes, no declared take is applied -- the scene is left
        exactly as the caller found it. Measured 2026-09-04: with a Shots
        producer enabled, the RizomUV round-trip's plain ``cmds.file`` export
        created ``data_export`` in the user's scene and undo brought it back.
        Nests inside :meth:`export_prepared` (an outer bracket keeps
        ownership); an ``export_prepared`` opened INSIDE it prepares nothing,
        which is what "scratch" means.
        """
        FbxUtils._bracket_depth_add(1)
        try:
            yield
        finally:
            FbxUtils._bracket_depth_add(-1)

    # -- the session hook: opt-in producers and stagers for ANY export --------

    @classmethod
    def enable_export_producer(cls, spec) -> None:
        """Run *spec*'s producer before every FBX export this session
        (installs the shared hook).  Idempotent; see
        :meth:`disable_export_producer`."""
        cls._session_producers.add(ptk.SceneRecords.resolve(spec).key)
        cls._sync_auto_export_hook()

    @classmethod
    def disable_export_producer(cls, spec) -> None:
        """Opt *spec* out of the session hook; the hook is torn down when
        nothing needs it."""
        cls._session_producers.discard(ptk.SceneRecords.resolve(spec).key)
        cls._sync_auto_export_hook()

    @classmethod
    def register_export_stager(
        cls,
        name: str,
        prepare: Optional[Callable[[], Any]] = None,
        finish: Optional[Callable[[], Any]] = None,
    ) -> None:
        """Run *prepare* before and *finish* after every FBX export this
        session, in every bracket, and around a publish with no write to
        follow (:meth:`publish`).  *prepare* must be idempotent: a writer
        that stages before its bracket opens runs it again there.
        Registering *name* again replaces the half given and keeps the other;
        see :meth:`unregister_export_stager`."""
        cls._bracket_state()["standing"].discard(name)  # nothing of it is prepared
        old_prepare, old_finish = cls._session_stagers.get(name, (None, None))
        cls._session_stagers[name] = (prepare or old_prepare, finish or old_finish)
        cls._sync_auto_export_hook()

    @classmethod
    def unregister_export_stager(cls, name: str) -> None:
        cls._session_stagers.pop(name, None)
        cls._sync_auto_export_hook()

    @staticmethod
    def enable_auto_takes() -> None:
        """Realize declared takes on **every** FBX export -- shot-agnostic.

        Installs the shared before-export hook directly: it applies the takes
        the scene's shots hold (:meth:`declared_takes`), and
        after the write drops the whole-timeline take Maya writes beside them
        (:meth:`drop_undeclared_takes`, the Scene Exporter's and the
        hand-offs' step too), so the file ships exactly the shots' takes; a
        scene with no shots ships its one whole-timeline take.  A producer that must
        regenerate its record fresh at export time opts in through
        :meth:`enable_export_producer` instead (``ShotStore.enable_auto_export``
        does).  Idempotent.
        """
        FbxUtils._explicit_auto_takes = True
        FbxUtils._sync_auto_export_hook()

    @staticmethod
    def disable_auto_takes() -> None:
        """Clear the explicit enable; removes the hook if nothing else holds it."""
        FbxUtils._explicit_auto_takes = False
        FbxUtils._sync_auto_export_hook()

    @classmethod
    @contextlib.contextmanager
    def export_hooked(cls) -> Iterator[None]:
        """The export hook in place for the block, whether or not a tool in use holds
        it: a write of ours that opens no bracket (Export Scene) states the scene's
        records in every session, not only in one that has authored some."""
        if not cls._auto_takes_are_current():
            cls._install_auto_export_hook(quiet=True)
        try:
            yield
        finally:
            cls._sync_auto_export_hook(quiet=True)

    @staticmethod
    def _sync_auto_export_hook(quiet: bool = False) -> None:
        """Install/remove the shared hook to match the registries + explicit flag."""
        want = (
            FbxUtils._explicit_auto_takes
            or bool(FbxUtils._session_producers)
            or bool(FbxUtils._session_stagers)
        )
        if want and not FbxUtils._auto_takes_are_current():
            # Not just "is anything installed": a pair left by a previous copy
            # of this module is installed and useless, calling a handler whose
            # registries no longer exist.
            FbxUtils._install_auto_export_hook(quiet)
        elif not want and FbxUtils._auto_takes_ids:
            FbxUtils._remove_auto_export_hook(quiet)

    @staticmethod
    def _on_before_export(*_):
        """Realize the declared takes on the scene :meth:`_on_export_check`
        staged for this write (:meth:`_on_after_export` finishes it). The FBX
        plug-in's own ``FBXExport`` command -- the Game Exporter's write --
        fires no scene event, so it never reaches this hook (measured
        2026-10-31). Stands down while a bracket is open -- the bracket
        already did all of it.  A write in ASCII is warned about
        (:meth:`_warn_ascii_carrier`)."""
        # The file this write goes to, as the check before it named it; taken
        # even when a bracket stands the hook down, so no later write reads it.
        state = FbxUtils._bracket_state()
        path = state.pop("hook_export_path", None)
        if FbxUtils._export_depth:
            return
        if not state.pop("hook_staged", False):  # no check came before it
            FbxUtils._stage_raw_export(path)
            state.pop("hook_staged", None)
        FbxUtils._warn_ascii_carrier()
        if path and path.lower().endswith(".fbx"):
            state["hook_takes_path"] = path
            state.pop("hook_kept", contextlib.ExitStack()).close()  # a write no after-export ended
            state["hook_kept"] = kept = contextlib.ExitStack()
            kept.enter_context(ptk.FileUtils.previous_kept(path))
        FbxUtils.apply_takes_from_node()

    @staticmethod
    def _stage_raw_export(path: Optional[str]) -> None:
        """Stage the scene for a write outside any bracket, to *path*: the
        session stagers, and for an FBX the known ones too, then publish: every
        record, as File > Export (any ``cmds.file`` write) states what the Scene
        Exporter does. A scene file or another format is written as the scene
        stands, its records included.  An Export Selection is scoped to what it writes
        (:meth:`_raw_export_scope`), so the file states the records of the
        selection alone, and none where the selection leaves the data node out
        (``ptk.ExportContext.ships_carrier``).  Undone by :meth:`_unstage_raw_export`."""
        from mayatk.node_utils.data_nodes import DataNodes

        state = FbxUtils._bracket_state()
        state["hook_staged"] = True
        fbx = (path or ".fbx").lower().endswith(".fbx")
        state["hook_stagers"] = FbxUtils.stage(None if fbx else ())
        ctx = FbxUtils.export_context(scope=FbxUtils._raw_export_scope(), stored=True) if fbx else None
        if ctx is not None and ctx.ships_carrier:
            state["hook_snapshot"] = FbxUtils.publish(ctx)
        elif ctx is not None and (lacks := DataNodes.unshipped(ctx)):
            FbxUtils._tell_raw_export(lacks, logging.WARNING)

    @staticmethod
    def _unstage_raw_export() -> None:
        """Undo :meth:`_stage_raw_export`: what its stagers changed."""
        state = FbxUtils._bracket_state()
        state.pop("hook_staged", None)
        state.pop("hook_snapshot", None)
        FbxUtils._run_stagers("finish", state.pop("hook_stagers", None) or FbxUtils.stagers(()))

    @staticmethod
    def _unstage_refused_export() -> None:
        """Undo the staging of a write that never began: another check hook
        refused it after ours staged it, so no after-export follows."""
        if FbxUtils._bracket_state().get("hook_staged"):
            FbxUtils._unstage_raw_export()

    @staticmethod
    def _tell_raw_export(text: str, level: int) -> None:
        """Say *text* of a File > Export, which has no report of its own: in
        the Script Editor at the logging *level*, and in view."""
        logger.log(level, text)
        if not cmds.about(batch=True):
            shown = html.escape(text)
            cmds.inViewMessage(assistMessage=shown, position="topCenter", fade=True, fadeStayTime=6000)

    @staticmethod
    def _raw_export_scope() -> Optional[Tuple[str, ...]]:
        """The roots the write this hook fires for ships: the selection of an
        Export Selection, ``None`` (the whole scene) for any other write.

        ``MFileIO.exportType`` says which (1 for ``file -exportSelected``, 0
        for ``-exportAll``; measured 2026-10-31); API 2.0 has no binding."""
        import maya.OpenMaya as om1

        if om1.MFileIO.exportType() != om1.MFileIO.kExportTypeSelected:
            return None
        return tuple(cmds.ls(selection=True, long=True) or ())

    @staticmethod
    def _on_export_check(file_object, *_) -> bool:
        """Before every export's own hooks: note the file it goes to
        (``kBeforeExportCheck`` hands the ``MFileObject``), stage the scene for
        it and publish (:meth:`_stage_raw_export`), and refuse the write when
        that fails: a file is written with what the scene says now, or not at
        all. Here, not in :meth:`_on_before_export`, because only a check can
        stop Maya's export: the file on disk stays as it is, no other export
        hook fires, and ``cmds.file`` returns without raising (measured on
        Maya 2025), as it does for one that raises: a person's cancel here puts
        the scene back and goes on up. A write that is no FBX publishes nothing (a
        scene file holds its records as they stand): one the stagers fail goes on,
        with a warning. A bracket stands it down.

        The file is read here rather than off ``MFileIO.beforeExportFilename``, which
        crashes Maya when no export is under way (measured on Maya 2025: a
        call after ``file -new`` ended the session) -- as a direct call of the
        hook from a test, or a reload mid-session, makes it -- and once another
        callback has exported a file (``upstream_patches.EXPORT_NAME``)."""
        try:
            FbxUtils._bracket_state()["hook_export_path"] = file_object.resolvedFullName()
        except Exception:  # noqa: BLE001 - a note, never a refusal
            logger.debug("The export's file was not read.", exc_info=True)
        if FbxUtils._export_depth:
            return True
        state = FbxUtils._bracket_state()
        path = state.get("hook_export_path")
        FbxUtils._unstage_refused_export()  # an earlier write's
        try:
            FbxUtils._stage_raw_export(path)
        except BaseException as error:  # noqa: BLE001 - said, and the write stopped
            FbxUtils._unstage_raw_export()
            if not isinstance(error, Exception):  # a cancel: nothing to say
                state.pop("hook_export_path", None)
                raise
            logger.debug("The scene was not prepared for the export.", exc_info=True)
            if not path or path.lower().endswith(".fbx"):
                state.pop("hook_export_path", None)
                state["export_error"] = stopped = ptk.HandoffBridge.unpublished(error, "written")
                stopped.__cause__ = error
                FbxUtils._tell_raw_export(str(stopped), logging.ERROR)
                return False
            state["hook_staged"] = True  # done: the write is not staged again
            FbxUtils._tell_raw_export(
                "The scene could not be prepared for the export, so the file is written "
                f"with it as it stands: {type(error).__name__}: {error}",
                logging.WARNING,
            )
        if not cmds.about(batch=True):
            # Every check hook runs whatever the others answer: one that
            # refuses after this one leaves the write staged, and Maya's next
            # idle finds it so.
            cmds.evalDeferred(FbxUtils._unstage_refused_export, lowestPriority=True)
        return True

    @staticmethod
    def _warn_ascii_carrier() -> None:
        """Warn when a write that states records is about to go out in ASCII.

        Unity's ASCII FBX reader drops the scene, or truncates the string,
        once a carrier channel passes ~6 KB (measured in batch Unity 6000.3),
        and the handoff record alone is past that. The Scene Exporter pins
        binary over a preset (``SceneExporter._pin_carrier_requirements``); a
        File > Export writes the format its dialog chose, so this says it rather
        than overruling the dialog.
        """
        if not FbxUtils._raw_records() or not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
            return  # the plug-in is loaded for every FBX write
        if FbxUtils.export_flag("FBXExportInAscii"):
            logger.warning(
                f"FBX export is ASCII and the file holds '{ptk.SceneStoreBase.name(ptk.Scope.DELIVERABLE)}': "
                "Unity's ASCII FBX reader loses its metadata (the shots, the handoff) past "
                "~6 KB. Export binary for Unity."
            )

    @staticmethod
    def _raw_records() -> Dict[str, str]:
        """What the file of the write :meth:`_stage_raw_export` staged states: nothing
        for one that leaves the data node out."""
        snapshot = FbxUtils._bracket_state().get("hook_snapshot")
        return snapshot.written if snapshot is not None else {}

    @staticmethod
    def _on_after_export(*_):
        """Clear take state, state the scene's records in the written FBX
        (:meth:`_raw_records`, ``ptk.FbxMedia.state_records``), leave it exactly its
        declared takes
        and each object's ``Visibility`` what its record says
        (``ptk.FbxMedia.state_presence``: Maya writes the scene's own keys, an
        old shadow bake's too), and undo the hook's staging, whatever became
        of the file. Maya fires this for a write that failed too (measured on Maya
        2025, a path that is not there); one that fails here leaves the file that was
        there before it, and is said.

        The takes are shipped by the step the Scene Exporter, :meth:`export`
        and the hand-offs take after theirs (:meth:`drop_undeclared_takes`):
        a split write drops Maya's whole-timeline ``Take 001``, and a shotless
        one declares what its take holds, its audio cues counted from there."""
        FbxUtils.reset_takes()
        if FbxUtils._export_depth:
            return
        state = FbxUtils._bracket_state()
        snapshot = state.get("hook_snapshot")
        kept = state.pop("hook_kept", contextlib.ExitStack())
        try:
            written = state.pop("hook_takes_path", None)
            if written:
                with kept:
                    there = os.path.isfile(written)  # a write that failed left none
                    if there:
                        ptk.FbxMedia.state_records(written, FbxUtils._raw_records())
                        ptk.FbxMedia.drop_private(written)
                    FbxUtils.drop_undeclared_takes(written)
                    if there:
                        ptk.FbxMedia.state_presence(written, logger=logger)
                state["takes_shipped"] = written
        except Exception as error:  # noqa: BLE001 - Maya only prints what a hook raises
            logger.debug("The written FBX was not finished.", exc_info=True)
            state["export_error"] = stopped = RuntimeError(
                f"Not exported: the file could not be finished ({type(error).__name__}: {error}). "
                "What was there before is as it was."
            )
            stopped.__cause__ = error
            FbxUtils._tell_raw_export(str(stopped), logging.ERROR)
        finally:
            FbxUtils._unstage_raw_export()
        if snapshot is not None and snapshot.lost:
            FbxUtils._tell_raw_export(
                f"Exported without {', '.join(snapshot.lost)}: the Script "
                "Editor's earlier warnings say why.",
                logging.WARNING,
            )

    #: Depth of :meth:`export_prepared` / :meth:`scratch_export` brackets.
    #: While one is open it owns the stage/finish lifecycle, and the
    #: session's before/after hooks step aside -- otherwise the FBX write
    #: inside the context would finalize (re-binding previews) before the
    #: GLB conversion that follows it has read the scene.
    #: ONE counter for the whole process, not a class attribute: a module
    #: reload (or the test harness's between-module purge) rebinds
    #: ``FbxUtils`` to a new class while the hooks an earlier copy registered
    #: with OpenMaya keep running, and a depth kept on the class was invisible
    #: across copies -- measured 2026-09-05, the RizomUV round-trip's
    #: bracketed write still ran the shots preparer. Read here, written
    #: through :meth:`_bracket_depth_add`.
    _export_depth = _BracketDepth()

    @staticmethod
    def _bracket_state() -> dict:
        """The process-wide bracket state, kept where a reload cannot reach."""
        import __main__

        state = getattr(__main__, "_mayatk_fbx_bracket_state", None)
        if state is None:
            state = {"depth": 0}
            __main__._mayatk_fbx_bracket_state = state
        # setdefault, not a literal: a session that started on a build without
        # the ids already has a state dict, and replacing it would lose the depth.
        state.setdefault("auto_takes_ids", [])
        # The stagers prepared and not finished (``ptk.SceneRecords.staged``).
        state.setdefault("standing", set())
        return state

    @staticmethod
    def _set_auto_takes_ids(ids, handler=None) -> None:
        """Record the live callback ids and WHOSE handler they call.

        The handler is the identity check: ids alone cannot say whether the
        registered callbacks belong to this copy of the module or to one a
        reload left behind.
        """
        state = FbxUtils._bracket_state()
        state["auto_takes_ids"] = list(ids or [])
        state["auto_takes_handler"] = handler

    @staticmethod
    def _auto_takes_are_current() -> bool:
        """Do the live callbacks call THIS copy's handler?

        Every reload shape produces a new function object, so identity answers
        it for both: `importlib.reload` (the live dev path) re-executes into the
        same module dict, and a purge-and-reimport (what the test harness does
        between modules) builds a new one. Either way the pair Maya still holds
        calls the outgoing copy, and reinstalling is the only way to make the
        hook run current code.
        """
        state = FbxUtils._bracket_state()
        return bool(state["auto_takes_ids"]) and (
            state.get("auto_takes_handler") is FbxUtils._on_before_export
        )

    @staticmethod
    def _bracket_depth_add(delta: int) -> int:
        """Move the bracket depth by *delta* (floored at 0); return the new depth."""
        state = FbxUtils._bracket_state()
        state["depth"] = max(state["depth"] + delta, 0)
        return state["depth"]

    @staticmethod
    def _install_auto_export_hook(quiet: bool = False) -> None:
        import maya.api.OpenMaya as om
        from mayatk.node_utils.data_nodes import DataNodes

        # Its hooks too: put in by the first record a preparer reads, in the middle of the
        # session's first export, they are not told what that one writes.
        DataNodes.ensure_path_rebase()
        # Reload guard, and it has to work without a surviving object: whatever
        # a previous copy of this module left registered is removed by ID from
        # the process-wide store. Going through ScriptJobManager did not, because
        # a live reload rebinds that class too and its singleton is a class
        # attribute -- the new manager holds nothing, unsubscribes nothing, and
        # both copies' hooks stay live (every preparer ran twice per export).
        FbxUtils._remove_auto_export_hook(quiet=True)
        # Registered straight with OpenMaya rather than through the manager: the
        # ids ARE the handle, this hook is session-scoped with no widget to hang
        # a lifetime on, and the owner key was never used outside this module.
        FbxUtils._set_auto_takes_ids(
            [
                om.MSceneMessage.addCheckFileCallback(
                    om.MSceneMessage.kBeforeExportCheck, FbxUtils._on_export_check
                ),
                om.MSceneMessage.addCallback(
                    om.MSceneMessage.kBeforeExport, FbxUtils._on_before_export
                ),
                om.MSceneMessage.addCallback(
                    om.MSceneMessage.kAfterExport, FbxUtils._on_after_export
                ),
            ],
            handler=FbxUtils._on_before_export,
        )
        if not quiet:
            logger.info(
                "Auto-export hook enabled (%d session producer(s)).",
                len(FbxUtils._session_producers),
            )

    @staticmethod
    def _remove_auto_export_hook(quiet: bool = False) -> None:
        """Remove the live pair by id. *quiet* suppresses the log for a reinstall, and
        for one write's hook (:meth:`export_hooked`)."""
        import maya.api.OpenMaya as om

        live = FbxUtils._bracket_state()["auto_takes_ids"]
        for cb_id in list(live):
            try:
                om.MMessage.removeCallback(cb_id)
            except Exception:  # noqa: BLE001 - a stale id is already gone
                logger.debug("auto-export callback %r already removed", cb_id)
        FbxUtils._set_auto_takes_ids([])
        # A session that reloaded ACROSS this change still has the old pair in a
        # surviving manager under the owner key; clear it once so the upgrade
        # does not leave a hook behind. Harmless when there is nothing to clear.
        try:
            from mayatk.core_utils.script_job_manager import ScriptJobManager

            ScriptJobManager.instance().unsubscribe_all(FbxUtils._AUTO_TAKES_OWNER)
        except Exception:  # noqa: BLE001 - the manager is optional to this path
            pass
        if not quiet:
            logger.info("Auto-export hook disabled.")

    @staticmethod
    def is_auto_takes_enabled() -> bool:
        """Return whether the auto-takes export hook is currently registered."""
        return bool(FbxUtils._auto_takes_ids)
