# !/usr/bin/python
# coding=utf-8
"""A file Maya reads itself, brought into the open scene: an FBX, a USD.

The neutral importer. Each format has ONE reader, which holds every correction of how
Maya reads it (``FbxUtils.import_scene``, ``UsdUtils.import_scene``); :class:`SceneImport`
picks the reader by the file's extension and adds what every import shares: the scene's
clock, baked keys thinned when asked, the records carriers settled, textures out of temp and
progress. It names no other application and reads no hand-off document. Another application's scene is the bridge's
(``blender_bridge.BlenderSceneImport``), which stands on this for the files it does not
convert. A glTF is converted (Maya ships no reader of it), so it is the bridge's too.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import pythontk as ptk


class SceneImport(ptk.LoggingMixin):
    """Import a file this application reads itself. Mirror of blendertk's ``SceneImport``."""

    FBX_EXTENSIONS: Tuple[str, ...] = (".fbx",)
    USD_EXTENSIONS: Tuple[str, ...] = tuple(ptk.USD_EXTENSIONS)
    #: Every file :meth:`import_scene` takes.
    EXTENSIONS: Tuple[str, ...] = FBX_EXTENSIONS + USD_EXTENSIONS

    #: The FBX plug-in's options an ``.fbx`` imports with, over its factory state
    #: (``FbxUtils.reset_import``). The plug-in's options are global and sticky (a
    #: person's last interactive FBX import shapes the next one), and the factory mode
    #: "merge" can RETARGET animation onto same-named nodes already in the scene: reset,
    #: then "add", and nothing else.
    FBX_IMPORT_OPTIONS: Dict[str, Any] = {"FBXImportMode": "add"}

    #: How imported, per-frame animation is thinned before it is a person's to edit.
    REDUCE_KEYS_DEFAULT: Optional[str] = ptk.ForeignSceneImport.REDUCE_KEYS_DEFAULT
    #: The largest deviation an ``"extremes"`` key reduction may leave on a curve, by
    #: its type: in centimeters, radians and scale factor. Mirror of blendertk's one
    #: number (1e-4 m, radians, factor), in the units Maya's curves hold.
    KEY_REDUCTION_MAX_ERROR: Dict[str, float] = {"animCurveTL": 1e-2, "animCurveTA": 1e-4, "animCurveTU": 1e-4}
    #: The key reduction this reaches: ``(module, class, the level's check, the
    #: reduction)``, resolved when used (:meth:`_key_reduction`). It sits in a layer
    #: above this one, and an import without it keeps every key.
    KEY_REDUCTION: Tuple[str, str, str, str] = (
        "mayatk.anim_utils._anim_utils",
        "AnimUtils",
        "normalize_optimize_level",
        "thin_baked_keys",
    )

    def __init__(self, log_level: Union[str, int] = "INFO"):
        super().__init__()
        self.logger.setLevel(log_level)

    @classmethod
    def reads(cls, path: str) -> bool:
        """Whether the file at *path* is one this application reads itself."""
        return os.path.splitext(str(path))[1].lower() in cls.EXTENSIONS

    def import_scene(
        self,
        src_path: str,
        *,
        scene_settings: Union[bool, str] = "auto",
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
        progress: Optional[Callable[[int, int, str], Optional[bool]]] = None,
        fbx_options: Optional[Dict[str, Any]] = None,
        usd_options: Optional[Dict[str, Any]] = None,
        media_home: Optional[str] = None,
    ) -> List[str]:
        """Import the file at *src_path* into the open scene; return the transforms created.

        Not undoable, as Maya's own import is not: it clears the undo queue, so nothing
        after it is recorded either.

        Parameters:
            src_path: An ``.fbx``, or a USD layer or package.
            scene_settings: Adopt the file's time setup (frame rate, ranges). ``"auto"``
                (default) only into a scene that holds nothing, which takes the file's
                clock; a scene that holds work keeps its own. ``True`` always, ``False``
                never. An FBX's is the importer's own to apply: nothing here reads it.
            reduce_keys: How an FBX's per-frame animation is thinned: an
                ``AnimUtils.OPTIMIZE_LEVELS`` key (``True`` the default level, falsy keeps
                every key). An unknown level raises before anything is imported. Keys a
                person set stay as they were set; a USD's stay as its samples state them.
            progress: ``progress(current, total, message) -> bool``; False before the file
                lands stops the import (``ptk.OperationCancelled``).
            fbx_options: ``cmds.file`` flags over ``FbxUtils.import_scene``'s own.
            usd_options: ``UsdUtils.import_scene`` options.
            media_home: Where a texture the import reads from temp is copied, its file
                node repointed there (:meth:`rehome_temp_media`): a saved scene must not
                name a file the temp sweep reclaims. ``None`` leaves each where it is.

        Raises:
            ValueError: A file of a kind this does not read.
            FileNotFoundError: No file at *src_path*.
        """
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.node_utils.data_nodes import DataNodes

        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        ext = os.path.splitext(src)[1].lower()
        if ext not in self.EXTENSIONS:
            raise ValueError(f"Unsupported file: {src} (this reads {', '.join(self.EXTENSIONS)})")
        is_fbx = ext in self.FBX_EXTENSIONS
        if not os.path.isfile(src):
            raise FileNotFoundError(f"{'FBX' if is_fbx else 'USD'} file not found: {src}")
        # Resolved first: an unknown level is a setup to fix, before anything is imported.
        check = self._key_reduction()[0]
        level = check(reduce_keys) if check is not None else None
        adopt = ptk.SceneLanding.adopts(scene_settings, EnvUtils.scene_has_content)

        files_before = set(cmds.ls(type="file") or []) if media_home else set()

        def scene(landing: "ptk.SceneLanding") -> None:
            if is_fbx:
                from mayatk.env_utils.fbx_utils import FbxUtils

                nodes = FbxUtils.import_scene(
                    # Maya opens files through the ANSI code page: the 8.3 form where
                    # that cannot spell the path ("File not found" under a Cyrillic folder).
                    ptk.AppLauncher.ansi_safe_path(src),
                    options=dict(self.FBX_IMPORT_OPTIONS),
                    file_options=fbx_options,
                    logger=self.logger,
                )
            else:
                from mayatk.env_utils.usd import UsdUtils

                # A file of anyone's: conformed into this scene's unit and up axis (a
                # Blender default export is meter / Z-up, which mayaUsd reads 100x
                # small, lying down).
                nodes = UsdUtils.import_scene(src, **{"conform": True, **(usd_options or {})})
            landing.objects = cmds.ls(nodes, type="transform") or []

        def media(landing: "ptk.SceneLanding") -> None:
            fresh = [n for n in cmds.ls(type="file") or [] if n not in files_before]
            self.rehome_temp_media(fresh, media_home)

        # The steps and their order are every importer's (``ptk.SceneLanding.STEPS``);
        # these are the parts a file Maya reads itself has.
        landing = ptk.SceneLanding(
            parts={
                "scene": scene,
                "clock": lambda landing: self.adopt_clock(src),
                "keys": lambda landing: self.thin_keys(landing.objects, level, self.logger),
                # A records carrier the file brought beside the scene's own is settled as
                # an open settles it: one holding nothing the scene's own lacks goes.
                "settle": lambda landing: DataNodes.migrate(),
                "media": media,
            },
            options={"adopt_clock": adopt, "reduce_keys": level and is_fbx, "media_home": media_home},
            logger=self.logger,
            labels={"scene": f"Importing the {'FBX' if is_fbx else 'USD'}"},
        )
        with CoreUtils.undo_disabled():
            imported = landing.run(progress)
        self.logger.info(f"Imported {len(imported)} object(s) from {src_path}.")
        return imported

    @classmethod
    def stated_settings(cls, path: str) -> Dict[str, Any]:
        """The time setup the file at *path* states (``EnvUtils.scene_settings``' keys),
        ``{}`` for one that states none. A USD stage's is the one reading every
        application shares (``ptk.UsdLayers.clock``, through the ``pxr`` bindings
        mayaUsd ships); a ``.ma``'s is read of the file with no Maya (``ptk.MaFile.clock``),
        since Maya takes a clock only from a file it opens; an FBX's has no reader here,
        so it keeps the importer's result."""
        extension = os.path.splitext(str(path))[1].lower()
        if extension in cls.USD_EXTENSIONS:
            return dict(ptk.UsdLayers.clock(path))
        if extension == ".ma":
            return dict(ptk.MaFile.clock(path))
        return {}

    def adopt_clock(self, path: str) -> Dict[str, Any]:
        """Give the scene the time setup the file at *path* states; return what was
        applied."""
        from mayatk.env_utils._env_utils import EnvUtils

        settings = dict(self.stated_settings(path) or {})
        if not settings:
            return {}
        applied = EnvUtils.apply_scene_settings(settings)
        self.logger.info("Adopted scene settings: " + ", ".join(f"{k}={settings[k]}" for k in applied if k in settings))
        return settings

    @classmethod
    def _key_reduction(cls) -> Tuple[Optional[Callable], Optional[Callable]]:
        """:attr:`KEY_REDUCTION` resolved: the level's check and the reduction, each
        ``None`` where the animation tools are not here."""
        return ptk.SceneRecords.resolve_row("Key reduction", *cls.KEY_REDUCTION, log=cls.logger) or (None, None)

    @classmethod
    def thin_keys(cls, objects: List[str], reduction: Union[bool, str, None], logger: Any = None) -> None:
        """Thin the baked keys of *objects* at the level *reduction*, an
        ``AnimUtils.OPTIMIZE_LEVELS`` key (``True`` the default level, falsy keeps
        every key); ``"extremes"`` within :attr:`KEY_REDUCTION_MAX_ERROR`, whatever the
        scene's units. Only a curve keyed on every frame is a bake: an author's keys
        stay as set. Mirror of blendertk's ``SceneImport.thin_keys``."""
        thin = cls._key_reduction()[1]
        if thin is not None and reduction:
            thin(objects, reduction, cls.KEY_REDUCTION_MAX_ERROR, logger)

    @classmethod
    def rehome_temp_media(cls, file_nodes: List[str], media_home: str) -> int:
        """Copy every texture of the file nodes *file_nodes* that lives in temp
        into *media_home* and repoint the node there; return how many moved.

        Maya extracts an FBX's embedded media, and a conversion unpacks a glTF's
        images, into the temp root, so the imported nodes -- and a scene saved from
        them -- named files the age sweep reclaims. One copy per file; a same-named
        different file takes a free name (``ptk.FileUtils.copy_into``).
        """
        import maya.cmds as cmds

        copied: Dict[str, str] = {}
        moved = 0
        for node in cmds.ls(file_nodes, type="file") or []:
            plug = f"{node}.fileTextureName"
            path = cmds.getAttr(plug) or ""
            if not (path and os.path.isfile(path) and ptk.TempArtifacts.contains(path)):
                continue
            cmds.setAttr(plug, ptk.FileUtils.copy_into(path, media_home, copied), type="string")
            moved += 1
        if moved:
            cls.logger.info(f"Moved {len(copied)} texture(s) out of temp to {media_home}.")
        return moved


__all__ = ["SceneImport"]
