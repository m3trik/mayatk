# !/usr/bin/python
# coding=utf-8
import os
import socket
import sys
from typing import Dict, ClassVar, List, Optional, Union, Any

try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:
    pass
import pythontk as ptk

from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.core_utils.units import Units


class EnvUtils(ptk.HelpMixin):
    """ """

    SCENE_UNIT_VALUES: ClassVar[Dict[str, str]] = {
        "millimeter": "mm",
        "centimeter": "cm",
        "meter": "m",
        "kilometer": "km",
        "inch": "in",
        "foot": "ft",
        "yard": "yd",
        "mile": "mi",
    }

    #: The host application's display name, for UI text naming the app a panel
    #: drives ("Maya Preferences"). Twin of blendertk's ``EnvUtils.APP_NAME``.
    APP_NAME: ClassVar[str] = "Maya"

    #: Glob patterns that make a workspace "non-empty" for :meth:`find_workspaces`
    #: (also the default scan set for :meth:`get_workspace_scenes`). A consumer
    #: referencing more formats overrides it — the Reference Manager adds FBX and USD.
    SCENE_FILE_TYPES: ClassVar[tuple] = ("*.ma", "*.mb")

    #: Maya's own scene formats: extension -> the ``cmds.file(save=True, type=...)`` string.
    #: Membership is also the test for "is this a scene Maya can save over" — an .fbx opens
    #: as a scene but saving one would write Maya scene data over it.
    SCENE_SAVE_TYPES: ClassVar[Dict[str, str]] = {
        ".ma": "mayaAscii",
        ".mb": "mayaBinary",
    }

    @staticmethod
    def get_env_info(key=None):
        """Fetch information about the current Maya environment.

        Parameters:
            key (str, optional): The key to fetch, or several joined by '|'.
                ``None`` returns every key as a dict -- the form a hand-off or
                a bug report wants, where the point is to capture the host as
                it stands rather than to ask it one question. It mirrors
                ``btk.EnvUtils.get_env_info()``, whose no-key call has always
                returned the whole dict; asking Maya for ~30 facts one call at
                a time was the only way to get the same answer here.
        Returns:
            The value for *key*; a list of values for a '|'-joined key; or, with
            no key, ``{key: value}`` for every key. In the dict form a key whose
            probe raises or resolves to nothing is reported as ``None`` rather
            than failing the sweep -- a scene-dependent value being unavailable
            is itself part of the picture, and one bad key must not cost the
            other twenty-nine.
        """
        if key is not None and "|" in key:
            return [EnvUtils.get_env_info(k) for k in key.split("|")]

        available_keys = {
            "install_path": lambda: os.environ.get("MAYA_LOCATION"),
            # This Maya's own interpreter (bin/mayapy[.exe]).
            "mayapy": lambda: (
                os.path.join(
                    os.environ["MAYA_LOCATION"],
                    "bin",
                    "mayapy.exe" if sys.platform == "win32" else "mayapy",
                )
                if os.environ.get("MAYA_LOCATION")
                else None
            ),
            "presets_path": lambda: os.path.normpath(
                cmds.internalVar(userPresetsDir=True)
            ),
            "user_app_path": lambda: os.path.normpath(
                cmds.internalVar(userAppDir=True)
            ),
            "prefs_path": lambda: os.path.normpath(cmds.internalVar(userPrefDir=True)),
            "version": lambda: cmds.about(version=True),
            "renderer": lambda: cmds.getAttr("defaultRenderGlobals.currentRenderer"),
            "workspace": lambda: cmds.workspace(q=True, rd=True),
            "workspace_dir": lambda: ptk.format_path(
                cmds.workspace(q=True, rd=True), "dir"
            ),
            "workspace_path": lambda: ptk.format_path(
                cmds.workspace(q=True, rd=True), "path"
            ),
            # Rule-fed, not hardcoded: a project may map sourceImages anywhere
            # (a blendertk-promoted project maps it to "textures"). Falls back to
            # the conventional folder when the project declares no rule.
            "sourceimages": lambda: EnvUtils.source_images_dir(),
            "scene": lambda: cmds.file(q=True, sceneName=True) or "",
            "scene_name": lambda: ptk.format_path(
                cmds.file(q=True, sceneName=True) or "", "name"
            ),
            "scene_path": lambda: ptk.format_path(
                cmds.file(q=True, sceneName=True) or "", "path"
            ),
            "scene_modified": lambda: bool(mel.eval("file -q -modified")),
            "user_name": lambda: cmds.optionVar(q="PTglobalUserName"),
            "ui_language": lambda: cmds.about(uiLanguage=True),
            "os_type": lambda: cmds.about(os=True),
            "linear_units": lambda: cmds.currentUnit(q=True, fullName=True),
            "time_units": lambda: cmds.currentUnit(q=True, t=True),
            "loaded_plugins": lambda: cmds.pluginInfo(q=True, listPlugins=True),
            "api_version": lambda: cmds.about(api=True),
            "host_name": lambda: socket.gethostname(),
            "batch_mode": lambda: cmds.about(batch=True),
            "build_path": lambda: cmds.about(buildDirectory=True),
            "build_version": lambda: cmds.about(version=True),
            "build_varient": lambda: cmds.about(buildVariant=True),
            "application": lambda: cmds.about(application=True),
            "current_frame": lambda: cmds.currentTime(q=True),
            "frame_range": lambda: (
                cmds.playbackOptions(q=True, min=True),
                cmds.playbackOptions(q=True, max=True),
            ),
            "viewport_renderer": lambda: cmds.modelEditor(
                "modelPanel4", q=True, rendererName=True
            ),
            "current_camera": lambda: cmds.modelEditor(
                "modelPanel4", q=True, camera=True
            ),
            "available_cameras": lambda: cmds.listCameras(),
            "active_layers": lambda: [
                layer
                for layer in (cmds.ls(type="displayLayer") or [])
                if cmds.getAttr(f"{layer}.visibility")
            ],
            "current_tool": lambda: cmds.currentCtx(),
            "up_axis": lambda: cmds.upAxis(q=True, axis=True),
            "maya_uptime": lambda: cmds.timerX(),
            "total_polys": lambda: sum(
                cmds.polyEvaluate(m, triangle=True) or 0
                for m in (cmds.ls(type="mesh", long=True) or [])
            ),
            "total_nodes": lambda: len(cmds.ls(dag=True) or []),
        }

        if key is None:
            info = {}
            for name, probe in available_keys.items():
                try:
                    info[name] = probe()
                except Exception:  # noqa: BLE001 -- one bad key, not the sweep
                    info[name] = None
            return info

        if key not in available_keys:
            raise KeyError(
                "Invalid key. Available keys are: {}".format(
                    ", ".join(available_keys.keys())
                )
            )

        value = available_keys[key]()
        if value is None:
            raise ValueError(f"The value for {key} could not be found.")

        return value

    @staticmethod
    def saved_scene_path() -> str:
        """The open scene's path, or ``""`` when it has never been saved.

        NOT simply ``cmds.file(q=True, sceneName=True)``, which is only ``""`` for an
        unsaved scene in the GUI: batch/standalone reports a phantom EXTENSIONLESS
        ``<project>/untitled`` instead (verified in mayapy), so every ``if not
        scene_path`` guard written against the documented behavior silently passes
        there and the caller writes into the default project. A real scene name always
        carries a type extension — Maya cannot save without one, and the phantom never
        has one. Deliberately does NOT probe the disk: a stray file left at the phantom
        path must not re-legitimize it.
        """
        scene_path = cmds.file(query=True, sceneName=True) or ""
        return scene_path if os.path.splitext(scene_path)[1] else ""

    @staticmethod
    def scene_has_unsaved_changes() -> bool:
        """True if replacing the open scene (open / close / new) would lose work:
        Maya's own modified flag (``file -q -modified``), which tracks real edits.
        Twin of blendertk's, which corrects Blender's undo-driven dirty flag."""
        return bool(cmds.file(query=True, modified=True))

    @classmethod
    def save_open_scene(cls) -> Optional[bool]:
        """Save the open scene to its own file, so its unsaved edits reach disk.

        Twin of blendertk's ``EnvUtils.save_open_scene``.

        Returns:
            (bool | None): True when the file on disk is up to date (nothing to
                save, or saved); None when the scene cannot be written where it
                came from: never saved, or opened from a format Maya only reads
                (an ``.fbx`` or USD it opened keeps that file as its scene name,
                which :attr:`SCENE_SAVE_TYPES` has no save type for).

        Raises:
            RuntimeError: The save failed.
        """
        path = cls.saved_scene_path()
        file_type = cls.SCENE_SAVE_TYPES.get(os.path.splitext(path)[1].lower())
        if not file_type:
            return None
        if not cls.scene_has_unsaved_changes():
            return True
        cmds.file(save=True, type=file_type)
        return True

    @staticmethod
    def get_linear_unit() -> str:
        """The working linear unit's full name (``"centimeter"``), a key of
        :attr:`SCENE_UNIT_VALUES`. Twin of blendertk's ``EnvUtils.get_linear_unit``."""
        return cmds.currentUnit(query=True, fullName=True, linear=True)

    @staticmethod
    def set_linear_unit(unit: str) -> str:
        """Set the working linear unit: *unit* a key of :attr:`SCENE_UNIT_VALUES`,
        in any case. Twin of blendertk's ``EnvUtils.set_linear_unit``.

        Returns:
            (str): The unit set.

        Raises:
            ValueError: *unit* is no key of :attr:`SCENE_UNIT_VALUES`.
        """
        unit = str(unit).lower()
        if unit not in EnvUtils.SCENE_UNIT_VALUES:
            raise ValueError(
                f"Unknown linear unit {unit!r}; use one of "
                f"{list(EnvUtils.SCENE_UNIT_VALUES)}."
            )
        cmds.currentUnit(linear=unit)
        return unit

    @staticmethod
    def frame_rates() -> Dict[str, float]:
        """``{time unit: fps}`` for the rates the working time unit takes: Maya's
        named units (``ptk.VidUtils.FRAME_RATES``), each set from its fps by
        :meth:`apply_scene_settings`. Twin of blendertk's ``EnvUtils.frame_rates``.
        """
        return dict(ptk.VidUtils.FRAME_RATES)

    @staticmethod
    def autosave_settings() -> Dict[str, float]:
        """Maya's autosave as ``{"max_backups": int, "interval": minutes}``;
        ``max_backups`` is 0 while autosave is off. Twin of blendertk's
        ``EnvUtils.autosave_settings``."""
        enabled = cmds.autoSave(query=True, enable=True)
        return {
            "max_backups": cmds.autoSave(query=True, maxBackups=True) if enabled else 0,
            "interval": cmds.autoSave(query=True, int=True) / 60.0,
        }

    @staticmethod
    def set_autosave_settings(
        max_backups: Optional[int] = None, interval: Optional[float] = None
    ) -> None:
        """Set Maya's autosave; ``None`` leaves a setting as it is. Twin of
        blendertk's ``EnvUtils.set_autosave_settings``.

        Parameters:
            max_backups (int): The autosave files kept (``limitBackups``); 0 turns
                autosave off.
            interval (float): Minutes between autosaves.
        """
        if max_backups is not None:
            if max_backups <= 0:
                cmds.autoSave(enable=False)
            else:
                cmds.autoSave(
                    enable=True, maxBackups=int(max_backups), limitBackups=True
                )
        if interval is not None:
            cmds.autoSave(int=int(interval * 60))

    @classmethod
    def default_artifact_dir(cls) -> str:
        """Return a sensible default directory for exported/baked artifacts.

        Resolution order: current scene's directory (if saved), else the
        active workspace root. Returns empty string when neither is set
        (untitled scene, no workspace). Used by DCC-bridge slot panels
        as the fallback when the user leaves their Output Dir field
        empty. Catches a broad Exception per probe so this never
        crashes the slot init when called outside a live Maya session
        (mock test contexts, headless tooling).
        """
        for key in ("scene_path", "workspace"):
            try:
                path = cls.get_env_info(key)
            except Exception:  # noqa: BLE001
                continue
            if path and os.path.isdir(path):
                return path
        return ""

    @classmethod
    def scene_artifact_path(cls, suffix: str) -> str:
        """A file named for the open scene, beside it: ``<scene dir>/<stem><suffix>``.

        An unsaved scene is ``untitled`` in :meth:`default_artifact_dir` (the
        workspace root). The suggested path a Save dialog opens on, e.g.
        ``scene_artifact_path("_scene_metadata.json")``. Mirror of blendertk's.
        """
        scene = cls.saved_scene_path()
        stem = os.path.splitext(os.path.basename(scene))[0] or "untitled"
        folder = os.path.dirname(scene) or cls.default_artifact_dir()
        # normpath: Maya reports forward slashes, so a bare join mixes separators.
        return os.path.normpath(os.path.join(folder, stem + suffix))

    @staticmethod
    def append_maya_paths(maya_version=None):
        """Appends various Maya-related paths to the system's Python environment and sys.path.
        This function sets environment variables and extends sys.path to include paths
        for Maya's Python API, libraries, and related functionalities. It aims to
        facilitate the integration of Maya with external Python scripts.

        Parameters:
        maya_version (int, str, optional): The version of Maya to add the paths for.
                                          If None, the function will query the version
                                          using cmds. Defaults to None.
        Raises:
        EnvironmentError: If the MAYA_LOCATION environment variable is not set.

        Example:
        >>> append_maya_paths()
        This will set paths for the current Maya version in use.

        >>> append_maya_paths(2023)
        This will set paths explicitly for Maya version 2023.

        Returns:
        None
        """
        # Query Maya version if not provided
        if maya_version is None:
            maya_version = cmds.about(version=True)

        maya_install_path = os.environ.get("MAYA_LOCATION")
        if not maya_install_path:
            raise EnvironmentError("MAYA_LOCATION environment variable not set.")

        os.environ["PATH"] = (
            os.path.join(maya_install_path, "bin") + os.pathsep + os.environ["PATH"]
        )
        if sys.platform != "win32":
            # Linux/macOS Maya keeps its interpreter under lib/python3.x, found
            # by mayapy itself: the Windows layout below does not exist there,
            # and a PYTHONHOME pointed at it breaks every python child process.
            return

        # Setting Environment Variables (Windows layout)
        os.environ["PYTHONHOME"] = os.path.join(maya_install_path, "Python")

        # List of paths to append
        paths_to_add = [
            os.path.join(maya_install_path, "bin"),
            os.path.join(maya_install_path, "Python"),
            os.path.join(maya_install_path, "Python", str(maya_version), "DLLs"),
            os.path.join(maya_install_path, "Python", str(maya_version), "lib"),
            os.path.join(
                maya_install_path, "Python", str(maya_version), "lib", "lib-tk"
            ),
            os.path.join(
                maya_install_path, "Python", str(maya_version), "lib", "plat-win"
            ),
            os.path.join(
                maya_install_path, "Python", str(maya_version), "lib", "site-packages"
            ),
        ]

        # Append paths only if they are not already in sys.path
        for path in paths_to_add:
            if path not in sys.path:
                sys.path.append(path)

    @staticmethod
    def vray_plugin(load=False, unload=False, query=False):
        """Load/Unload/Query the Maya Vray Plugin.

        Parameters:
            load (bool): Load the VRay plugin.
            unload (bool): Unload the VRay plugin.
            query (bool): Query the status of the VRay plugin.
        """

        # No extension: Maya resolves .mll / .so / .bundle per OS.
        if query:
            return Plugins.is_loaded("vrayformaya")

        vray = ["vrayformaya", "vrayformayapatch"]
        try:
            if load:
                for plugin in vray:
                    Plugins.load(plugin)
            if unload:
                for plugin in vray:
                    if Plugins.is_loaded(plugin):
                        cmds.unloadPlugin(plugin)
        except Exception as error:
            print(error)

    #: What a Maya of our own with no window is started with, over the environment, to skip
    #: what it never needs: ``userSetup.py``, which on a pipeline machine can start a whole
    #: toolkit, and the analytics, which go to the network. Mirror of the blendertk side's.
    HEADLESS_ENV = {
        "MAYA_SKIP_USERSETUP_PY": "1",
        "MAYA_DISABLE_CIP": "1",
        "MAYA_DISABLE_CER": "1",
        "MAYA_DISABLE_CLIC_IPM": "1",
    }

    @staticmethod
    def python_executable() -> Optional[str]:
        """This Maya's own interpreter (``bin/mayapy``): the one pip must drive to
        install into Maya's environment. Twin of blendertk's
        ``EnvUtils.python_executable`` (Blender's bundled Python).

        Returns:
            (str/None): The path; None without ``MAYA_LOCATION``.
        """
        return EnvUtils.get_env_info("mayapy")

    @staticmethod
    def get_recent_files(index=None):
        """Get a list of recent files sorted by modification time.

        Parameters:
            index (slice or int): Return the recent file directory path at the given index or slice.
                    Index 0 would be the most recent file.
                    For example, use index=slice(0, 5) to get the 5 most recent files.
                    If there are only 3 files, it will return those 3 files without throwing an error.
        Returns:
            (list): A list of recent files sorted by last modification time.

        Examples:
            get_recent_files() --> Returns all recent files sorted by modification time
            get_recent_files(0) --> Returns the most recent file
            get_recent_files(slice(0, 5)) --> Returns the 5 most recent files
        """
        files = cmds.optionVar(q="RecentFilesList")
        if not files:
            return []

        # Extend file data with modification times and filter invalid or autosave files
        file_data = []
        for f in files:
            if ptk.is_valid(f, "file") and "Autosave" not in f:
                try:
                    mod_time = os.path.getmtime(f)
                    file_data.append((f, mod_time))
                except OSError:
                    continue  # Skip files that cause errors (e.g., not found)

        # Sort files by modification time, most recent first
        file_data.sort(key=lambda x: x[1], reverse=True)

        # Format paths and extract as a list
        result = [ptk.format_path(f[0]) for f in file_data]

        if index is not None:
            try:
                result = result[index]
            except (IndexError, TypeError) as e:
                print(f"Incorrect index or slice: {e}. Returning empty list.")
                return []

        return result

    @staticmethod
    def get_recent_projects(index=None, format="standard"):
        """Get a list of recently set projects.

        Parameters:
            index (slice or int): Return the recent project directory path at the given index or slice.
                    Index 0 would be the most recent project.
                    For example, use index=slice(0, 5) to get the 5 most recent projects.
                    If there are only 3 projects, it will return those 3 projects without throwing an error.
            format (str): Defines the format of the returned paths. Possible options are 'standard', 'timestamp',
                    'standard|timestamp', 'timestamp|standard'. 'standard' returns paths as strings, 'timestamp'
                    returns timestamped paths, 'standard|timestamp' returns a dictionary with standard paths as
                    keys and timestamped paths as values, 'timestamp|standard' does the opposite.

        Returns:
            (list or dict): A list or dictionary of recent projects depending on the 'format' parameter.

        Examples:
            get_recent_projects() --> Returns all recent projects in standard format
            get_recent_projects(0) --> Returns the most recent project in standard format
            get_recent_projects(slice(0, 5)) --> Returns the 5 most recent projects in standard format.
            get_recent_projects(format='timestamp') --> Returns all recent projects in timestamp format.
            get_recent_projects(format='standard|timestamp') --> Returns a dictionary with standard paths as keys and timestamped paths as values.
        """
        dirs = cmds.optionVar(q="RecentProjectsList")
        if not dirs:
            return []

        result = [ptk.format_path(d) for d in reversed(dirs) if ptk.is_valid(d, "dir")]
        if index is not None:
            try:
                result = result[index]
            except (IndexError, TypeError):
                print("Incorrect index or slice. Returning empty list.")
                return []

        format = format.split("|")
        # Normalize to a list for the format transforms so a scalar (int) index
        # is not iterated character-by-character; unwrap it again below.
        scalar = isinstance(index, int)
        items = [result] if scalar else result

        if len(format) == 2 and "timestamp" in format and "standard" in format:
            if format[0] == "timestamp":
                result = {ptk.time_stamp(res): res for res in items}
            else:
                result = {res: ptk.time_stamp(res) for res in items}
        elif "timestamp" in format:
            result = [ptk.time_stamp(res) for res in items]
            if scalar:
                result = result[0]
        # else return the standard format (unchanged)

        return result

    @staticmethod
    def find_autosave_directories():
        """Search for and compile a list of existing autosave directories based on
        predefined locations: the folder Maya's own autosave preference names
        (``autoSave -folder``, when its destination is a named folder), the
        current workspace's autosave directory, the autosave directory specified
        in the MAYA_AUTOSAVE_FOLDER environment variable, and the user's home
        directory autosave folder.

        The named folder is where Maya WRITES once it is set -- a local temp
        folder keeps backups out of a synced project, where they cost every
        teammate the sync -- so the recovery tools must look there first.

        Returns:
            list: A list of strings, each being a path to an existing autosave
            directory, each once.
        """
        import itertools

        named = None
        if cmds.autoSave(q=True, destination=True) == 1:
            named = cmds.autoSave(q=True, folder=True) or None

        # Directories to check for autosave files
        potential_dirs = [
            named,  # Maya's own autosave preference
            os.path.join(
                cmds.workspace(q=True, rd=True), "autosave"
            ),  # Workspace autosave
            os.environ.get("MAYA_AUTOSAVE_FOLDER"),  # Environment variable autosave
            os.path.expanduser("~/maya/autosave"),  # Home directory autosave
        ]

        # Split environment autosave paths, filter out non-existing paths, and
        # keep each directory once (the named folder may be one of the others).
        found = {}
        for directory in itertools.chain.from_iterable(
            (d.split(";") if d else [] for d in potential_dirs)
        ):
            if os.path.exists(directory):
                found.setdefault(
                    os.path.normcase(os.path.normpath(directory)), directory
                )
        return list(found.values())

    @classmethod
    def get_recent_autosave(
        cls, filter_time=None, timestamp_format="%Y-%m-%d %H:%M:%S"
    ):
        """Retrieves a list of recent autosave files from Maya autosave directories, optionally filtered by age and sorted.

        Parameters:
            filter_time (int, optional): Maximum age of the autosave files to include, in hours. Files older than
                                         this will be omitted. If None, all autosave files are included.
            timestamp_format (str): The strftime format to use for displaying the file timestamps.
                                    Defaults to '%Y-%m-%d %H:%M:%S'.

        Returns:
            list: A list of tuples, where each tuple contains:
                  (str 'filepath', str 'formatted timestamp')
                  representing each autosave file.
        """
        from glob import glob
        from datetime import datetime

        autosave_dirs = cls.find_autosave_directories()
        files = []
        for dir in autosave_dirs:
            files.extend(
                glob(os.path.join(dir, "*.mb")) + glob(os.path.join(dir, "*.ma"))
            )

        # Get file info including paths and timestamps
        file_info = ptk.get_file_info(
            files, ["filepath", "unixtimestamp"], force_tuples=True
        )

        # Prepare cutoff time for filtering
        cutoff_timestamp = (
            datetime.now().timestamp() - (filter_time * 3600)
            if filter_time is not None
            else None
        )

        # Filter and format in a single step
        recent_files = []
        for filepath, unixtimestamp in file_info:
            if cutoff_timestamp is None or unixtimestamp > cutoff_timestamp:
                formatted_time = datetime.fromtimestamp(unixtimestamp).strftime(
                    timestamp_format
                )
                recent_files.append((filepath, formatted_time))

        # Sort by unixtimestamp without additional conversion
        recent_files.sort(
            key=lambda x: datetime.strptime(x[1], timestamp_format), reverse=True
        )

        return recent_files

    @staticmethod
    @ptk.filter_results
    def find_workspaces(
        root_dir: str,
        return_type: str = "dir",
        ignore_empty: bool = True,
        recursive: bool = True,
        file_types: Optional[tuple] = None,
    ) -> list:
        """Find Maya workspaces under a root directory.

        A workspace is a folder containing ``workspace.mel``. Discovery runs
        through the shared ``pythontk.Workspace`` model (the same primitive
        blendertk's ``find_workspaces`` uses), so a project authored in either
        DCC is found by both.

        Parameters:
            root_dir (str): Folder to search from.
            return_type (str): 'dir', 'dirname', 'dirname|dir', or 'dir|dirname'.
            ignore_empty (bool): Only include workspaces holding at least one
                scene file. The scan honors the project's own ``scene`` file
                rule (``Workspace.scene_dir``) rather than assuming ``scenes/``
                — a project mapping scenes to ``shots`` or to its own root (how
                blendertk promotes a flat folder) is a real project, not an
                empty one.
            recursive (bool): Search the whole tree. False looks at *root_dir*
                and its immediate children only (twin of ``btk.find_workspaces``).
            file_types: Scene globs counted by *ignore_empty*; defaults to
                :data:`SCENE_FILE_TYPES`. A caller referencing more formats
                widens it without reimplementing the scan.

        Returns:
            list: Filtered results in the requested format.
        """
        results = []
        for ws in ptk.Workspace.find(
            root_dir, recursive=recursive, require_marker=True
        ):
            if ignore_empty and not EnvUtils.get_workspace_scenes(
                root_dir=ws.scene_dir,
                recursive=True,
                file_types=file_types,  # None → SCENE_FILE_TYPES, resolved there
            ):
                continue
            dirpath = ptk.format_path(ws.root)
            results.append((os.path.basename(os.path.normpath(ws.root)), dirpath))

        # Handle return format (dir, dirname, or both)
        if "|" in return_type:
            a, b = return_type.split("|")
            idx = {"dirname": 0, "dir": 1}
            return [(r[idx[a]], r[idx[b]]) for r in results]

        return [r[0] if return_type == "dirname" else r[1] for r in results]

    @staticmethod
    @ptk.filter_results
    def get_workspace_scenes(
        root_dir: Optional[str] = None,
        full_path: bool = True,
        recursive: bool = False,
        omit_autosave: bool = True,
        file_types=None,
    ) -> list[str]:
        """Return a list of Maya scene files (.ma/.mb) from the given or current workspace directory.

        Parameters:
            root_dir (Optional[str]): Directory to scan. Defaults to current workspace.
            full_path (bool): If True, returns full paths; else returns file names.
            recursive (bool): Whether to include subdirectories.
            omit_autosave (bool): Exclude autosave files like name.0001.ma
            file_types: Globs to include, e.g. ``['*.ma', '*.mb']``. Defaults to
                :data:`SCENE_FILE_TYPES` (a mutable default would be shared
                across calls).

        Returns:
            list[str]: Maya scene file paths or names.
        """
        root_dir = root_dir or str(cmds.workspace(q=True, rd=True))
        if not os.path.isdir(root_dir):
            return []

        files = ptk.get_dir_contents(
            root_dir,
            content="filepath" if full_path else "file",
            recursive=recursive,
            inc_files=list(file_types or EnvUtils.SCENE_FILE_TYPES),
        )

        if omit_autosave:
            files = [f for f in files if not ptk.Workspace.is_backup(f)]

        return [ptk.format_path(f) for f in files]

    # ------------------------------------------------------------------ scene settings
    #: The DCC-agnostic ``scene`` record the bridges carry beside a converted scene — the
    #: time setup neither FBX nor USD round-trips whole. Same keys on both sides
    #: (``mtk.scene_settings`` ↔ ``btk.scene_settings``): ``fps`` (float frames per
    #: second), the playback range the timeline plays (``frame_start``/``frame_end`` =
    #: min/max), the full animation range (``anim_start``/``anim_end`` = ast/aet),
    #: ``frame_current``, the units the scene is worked in, None where nobody chose one
    #: (``linear_unit``, ``angular_unit``: ``Units.said``, by ``ptk.SceneUnit``), the image it is
    #: rendered at (``image_size``: ``"1080x1920"``, by ``ptk.SceneImage``), and how its colors are
    #: managed (``color_management``, by ``ptk.SceneColors``): an import into a scene, unlike a file
    #: opened, takes neither of the file.
    SCENE_SETTINGS_KEYS: ClassVar[tuple] = (
        "fps",
        "frame_start",
        "frame_end",
        "anim_start",
        "anim_end",
        "frame_current",
        "linear_unit",
        "angular_unit",
        "image_size",
        "color_management",
    )

    @staticmethod
    def _startup_cameras() -> set:
        """The paths of Maya's startup cameras (persp/top/front/side), renamed or not."""
        startup = set()
        for shape in cmds.ls(cameras=True) or []:
            try:
                if cmds.camera(shape, query=True, startupCamera=True):
                    startup.update(
                        cmds.listRelatives(shape, parent=True, fullPath=True) or []
                    )
            except RuntimeError:
                continue
        return startup

    @staticmethod
    def scene_has_content() -> bool:
        """True if the open scene holds authored data — any transform beyond Maya's
        startup cameras (persp/top/front/side). Twin of ``btk.scene_has_content``; the
        gate for adopting a pulled scene's time setup only into an empty scene."""
        startup = EnvUtils._startup_cameras()
        return any(t not in startup for t in cmds.ls(type="transform", long=True) or [])

    @staticmethod
    def scene_status() -> Dict[str, Any]:
        """The scene's modeling and session state as plain values: what a
        status readout (tentacle's HUD) shows and warns on. Twin of blendertk's
        ``EnvUtils.scene_status``; a fact a host has no answer for is ``None``.

        Returns:
            dict: ``symmetry`` (the symmetry axis, upper case) and
            ``xform_constraint`` (the active transform constraint), each None
            when off; ``workspace`` (the project folder's name, None for the
            default); ``units`` (the linear working unit's name); ``fps``
            (float) and ``time_unit`` (Maya's name for it); ``default_fps``
            (the time unit is the one new scenes get); ``autosave`` (autosave
            is on); ``autosave_scene`` (the open scene is an autosave);
            ``saved`` (the scene is a file on disk).
        """
        scene = str(cmds.file(query=True, sceneName=True) or "")
        symmetry = None
        if cmds.symmetricModelling(query=True, symmetry=True):
            symmetry = str(cmds.symmetricModelling(query=True, axis=True)).upper()
        constraint = cmds.xformConstraint(query=True, type=True)
        workspace = EnvUtils.get_env_info("workspace_dir")
        time_unit = cmds.currentUnit(query=True, time=True)
        # The unit new scenes get (Preferences); an unset optionVar reads 0,
        # which is Maya's factory film.
        default_unit = cmds.optionVar(query="workingUnitTimeDefault") or "film"
        try:
            folders = EnvUtils.find_autosave_directories() if scene else []
        except Exception:  # a folder probe must not break a status readout
            folders = []
        return {
            "symmetry": symmetry,
            "xform_constraint": constraint if constraint not in (None, "none") else None,
            "workspace": workspace if workspace and workspace != "default" else None,
            "units": cmds.currentUnit(query=True, fullName=True, linear=True),
            "fps": EnvUtils.scene_settings()["fps"],
            "time_unit": time_unit,
            "default_fps": time_unit == default_unit,
            "autosave": bool(cmds.autoSave(query=True, enable=True)),
            # is_under: case folds only where the filesystem does, on a folder
            # boundary (a startswith put /proj/autosave2 inside /proj/autosave).
            "autosave_scene": any(ptk.FileUtils.is_under(scene, f) for f in folders),
            "saved": bool(scene) and os.path.isfile(scene),
        }

    @staticmethod
    def scene_settings() -> Dict[str, Any]:
        """The live scene's time setup and units as the bridges' ``scene`` record (see
        :attr:`SCENE_SETTINGS_KEYS`). Twin of ``btk.scene_settings``."""

        def playback(**flag):
            return cmds.playbackOptions(query=True, **flag)

        return {
            "fps": EnvUtils._rate(),
            "frame_start": playback(minTime=True),
            "frame_end": playback(maxTime=True),
            "anim_start": playback(animationStartTime=True),
            "anim_end": playback(animationEndTime=True),
            "frame_current": cmds.currentTime(query=True),
            **Units.said(),
            "image_size": EnvUtils._image_size(),
            "color_management": EnvUtils._color_management(),
        }

    @staticmethod
    def _rate() -> float:
        """The frames a second the scene plays, by the API, so a custom rate needs no table of
        unit names; the one the scene was given where Maya has no unit for it
        (:meth:`apply_scene_settings`) and it still plays at the nearest."""
        import maya.api.OpenMaya as om

        kept = cmds.fileInfo(ptk.SceneUnit.KEPT_RATE, query=True)
        if kept and ptk.MaEval.rate(float(kept[0]))[0] == cmds.currentUnit(query=True, time=True):
            return float(kept[0])
        return om.MTime(1.0, om.MTime.kSeconds).asUnits(om.MTime.uiUnit())

    @staticmethod
    def _image_size() -> Optional[str]:
        """The size the scene is rendered at (``ptk.SceneImage``), ``None`` where nobody chose
        one. Maya frames a camera by the shape of the image, whatever its pixel says."""
        wide, high, shape = (cmds.getAttr(f"defaultResolution.{word}") for word in ("width", "height", "deviceAspectRatio"))
        kept = cmds.fileInfo(ptk.SceneImage.KEPT, query=True)
        return ptk.MaTextScene.IMAGE.says(ptk.SceneImage.word(wide, high, shape * high / wide), kept[0] if kept else None)

    @staticmethod
    def _color_management() -> Optional[Dict[str, Any]]:
        """How the scene has its colors managed (``ptk.SceneColors``), ``None`` where it does as a
        new scene of Maya's."""
        node, managed = ptk.MaTextScene.MANAGES[0], ptk.MaTextScene.managed()
        own = {name: cmds.getAttr(f"{node}.{name}") for name in managed.default if cmds.attributeQuery(name, node=node, exists=True)}
        return managed.says({name: value for name, value in own.items() if value not in (None, "")})

    @staticmethod
    def apply_scene_settings(settings: Dict[str, Any]) -> list:
        """Apply a ``scene`` record (any subset of :attr:`SCENE_SETTINGS_KEYS`) to the
        live scene; returns the keys applied. Twin of ``btk.apply_scene_settings``.

        ``fps`` becomes the time unit Maya has for it, or the nearest (``ptk.MaEval.rate``:
        30 is ``ntsc``, 17 plays at ``16fps``), and the log says where it is another. The unit change REMAPS keys to
        keep their real time (``updateAnimation``, Maya's default): every importer
        (FBX, mayaUsd) has already placed keys seconds-correct in the unit the scene
        had, so a key at 0.333 s must read frame 10 at ntsc, not stay at film's 8 —
        measured. Ranges are applied after the unit, outer-first (ast/aet, then
        min/max), so Maya's clamping never trims the inner range, and a record
        naming one range sets the other to it: the importer's range, remapped
        by the unit change, would otherwise stay (a 30 fps USD stage from frame
        1 kept a playback start of 1.25).
        """
        import logging

        settings = settings or {}
        applied = []
        fps = settings.get("fps")
        if fps and float(fps) > 0:
            unit, plays = ptk.MaEval.rate(float(fps))
            cmds.currentUnit(time=unit, updateAnimation=True)
            applied.append("fps")
            cmds.fileInfo(remove=ptk.SceneUnit.KEPT_RATE)
            if abs(plays - float(fps)) > 1e-3:
                cmds.fileInfo(ptk.SceneUnit.KEPT_RATE, f"{float(fps):.9g}")
                logging.getLogger(__name__).warning(f"Maya has no unit for {float(fps):g} frames a second: the scene plays at {plays:g}.")

        def _frames(start_key, end_key):
            start, end = settings.get(start_key), settings.get(end_key)
            if start is None or end is None:
                return None
            start, end = float(start), float(end)
            return (start, max(start, end))

        playback = _frames("frame_start", "frame_end")
        anim = _frames("anim_start", "anim_end") or playback
        playback = playback or anim
        if anim:
            cmds.playbackOptions(animationStartTime=anim[0], animationEndTime=anim[1])
            applied += ["anim_start", "anim_end"]
        if playback:
            cmds.playbackOptions(minTime=playback[0], maxTime=playback[1])
            applied += ["frame_start", "frame_end"]
        current = settings.get("frame_current")
        if current is not None:
            cmds.currentTime(float(current), edit=True)
            applied.append("frame_current")
        size = settings.get("image_size")
        if size:
            wide, high, pixel = ptk.SceneImage.sizes(size)
            for word, value in (("width", wide), ("height", high), ("deviceAspectRatio", wide * pixel / high)):
                cmds.setAttr(f"defaultResolution.{word}", value)
            applied.append("image_size")
        if "image_size" in settings:
            cmds.fileInfo(remove=ptk.SceneImage.KEPT)
            if ptk.MaTextScene.IMAGE.rides(size):
                cmds.fileInfo(ptk.SceneImage.KEPT, size)
        managed = settings.get("color_management")
        if managed:
            node = ptk.MaTextScene.MANAGES[0]
            for name, value in managed.items():
                if cmds.attributeQuery(name, node=node, exists=True):
                    cmds.setAttr(f"{node}.{name}", value, **({"type": "string"} if isinstance(value, str) else {}))
            applied.append("color_management")
        return applied + Units.give(settings)

    @classmethod
    def find_workspace_using_path(
        cls, scene_path: Optional[str] = None
    ) -> Optional[str]:
        """Determine the workspace directory for a given scene by moving up directory levels until a workspace.mel file is found.

        Parameters:
            scene_path (Optional[str]): The path to the scene file. If None, the current scene path is used.

        Returns:
            Optional[str]: The directory containing the workspace.mel file, or None if not found.
        """
        if scene_path is None:
            scene_path = cls.get_env_info("scene_path")

        # Handle case where scene_path might be empty or None
        if not scene_path or not os.path.isabs(scene_path):
            return None

        ws = ptk.Workspace.find_containing(scene_path)
        return ws.root if ws is not None else None

    @staticmethod
    def is_workspace(path: str) -> bool:
        """True if *path* is a Maya workspace root: a folder holding a
        ``workspace.mel``, what :meth:`set_current_workspace` opens as it is. Twin
        of blendertk's ``EnvUtils.is_workspace`` (which also takes a folder of
        .blend files).
        """
        return bool(path) and os.path.isfile(os.path.join(str(path), "workspace.mel"))

    # ----------------------------------------------------------- shared project workspace
    # Maya owns the ACTIVE project natively (`cmds.workspace`), so these are not a second
    # project system — they are the creation / template / rule-resolution half that
    # `cmds.workspace` has no API for, expressed over the shared `pythontk.Workspace`
    # model. Names + behavior mirror `btk.*` one for one, so a tentacle slot (or any
    # cross-DCC tool) reads the same on both sides.

    @staticmethod
    def current_workspace(path: Optional[str] = None) -> Optional[ptk.Workspace]:
        """The active project as a ``pythontk.Workspace`` (root + parsed file rules), or None.

        ``path=None`` answers for Maya's own active project (``workspace -q -rd``); an
        explicit *path* resolves THAT path — the nearest marked ancestor, else its own
        folder as an unmarked workspace. Twin of ``btk.current_workspace``.
        """
        if path is None:
            try:
                path = cmds.workspace(q=True, rd=True) or ""
            except Exception:  # noqa: BLE001 - no Maya (headless tooling / mock tests)
                path = ""
            if not path or not os.path.isdir(path):
                return None
            return ptk.Workspace.load(os.path.normpath(path))
        return ptk.Workspace.for_path(path)

    @staticmethod
    def set_current_workspace(root: str) -> str:
        """Make *root* Maya's active project the way File > Set Project does:
        through MEL ``setProject`` (its no-prompt form), so Maya's recent-projects
        list, the Project Window and the file browsers follow. Twin of
        ``btk.set_current_workspace``.

        ``workspace -openWorkspace`` opens it instead in batch, which has none of
        those and where ``setProject``'s GUI tail (``savePrefs``) errors, and for a
        folder that is no workspace yet (:meth:`is_workspace`), which
        ``setProject`` would mark with Maya's bare default ``workspace.mel``;
        callers that want the template's folders build them first
        (:meth:`create_workspace`).

        Returns:
            (str): The opened root, or '' when *root* is no folder.
        """
        if not (root and os.path.isdir(root)):
            return ""
        root = os.path.normpath(root)
        if cmds.about(batch=True) or not EnvUtils.is_workspace(root):
            cmds.workspace(root, openWorkspace=True)
        else:
            mel_path = root.replace("\\", "/").replace('"', '\\"')
            mel.eval(f'setProject "{mel_path}"')
        return root

    @staticmethod
    def workspace_root(path: Optional[str] = None) -> str:
        """Absolute root of the current workspace, or ''."""
        ws = EnvUtils.current_workspace(path)
        return ws.root if ws else ""

    @staticmethod
    def scenes_dir(path: Optional[str] = None) -> str:
        """The workspace's scene folder — its ``scene`` rule → an existing ``scenes/`` →
        the root itself. '' when there is no workspace."""
        ws = EnvUtils.current_workspace(path)
        return ws.scene_dir if ws else ""

    @staticmethod
    def source_images_dir(path: Optional[str] = None) -> str:
        """The workspace's texture folder — its ``sourceImages`` rule → an existing
        ``sourceimages``/``textures`` folder → ``sourceimages``. '' when there is no
        workspace. Backs ``get_env_info("sourceimages")``."""
        ws = EnvUtils.current_workspace(path)
        if ws is None:
            return ""
        return ws.resolve_dir(
            ("sourceImages",), ("sourceimages", "textures"), default="sourceimages"
        )

    @staticmethod
    def texture_search_dirs(path: Optional[str] = None) -> List[str]:
        """Where this scene's map files can be found NOW, most specific first.

        The workspace's texture folder then the scene's own folder, absolute,
        de-duplicated, and filtered to directories that actually exist.

        Exists because several consumers resolve a map by BASENAME against a
        recorded authoring directory — most visibly the GLB lightmap applier,
        whose manifest stores the folder the bake was committed from. That
        record is history, not a contract: reorganize the project (measured — a
        room whose maps moved from ``production/maya/sourceimages`` to
        ``production/sourceimages``) and every lookup misses, so the deliverable
        ships unlit while the EXRs sit one folder away. The host knows where its
        textures are today; this is that answer, in one place, so the exporter
        and the preview cannot drift into disagreeing about it.
        """
        # saved_scene_path over a raw sceneName query: standalone/batch reports
        # a phantom "<project>/untitled" for an unsaved scene, whose dirname is
        # the project root -- a real directory, so the existence filter below
        # would wave it through as a texture folder.
        #
        # isdir before dirname because ``current_workspace`` (which resolves the
        # first candidate) documents *path* as either a file or a folder, and a
        # blind dirname on a folder yields its PARENT.
        scene = path or EnvUtils.saved_scene_path()
        folders = (
            EnvUtils.source_images_dir(path),
            scene if os.path.isdir(scene) else os.path.dirname(scene),
        )
        return ptk.FileDependencies.search_dirs((), then=[os.path.abspath(f) for f in folders if f])

    @staticmethod
    def list_workspace_templates() -> list:
        """Saved workspace-template names. The store is shared with blendertk — a template
        saved from its Workspace Editor builds Maya projects too."""
        return ptk.WorkspaceTemplates.list()

    @staticmethod
    def workspace_template_rules(name: Optional[str] = None) -> dict:
        """File rules for building a NEW workspace: the *name*d (default: active /
        last-saved) template, falling back to ``ptk.DEFAULT_FILE_RULES``."""
        return ptk.WorkspaceTemplates.rules(name)

    @staticmethod
    def save_workspace_template(name: str, rules: Optional[dict] = None) -> str:
        """Save *rules* as workspace template *name* and make it the active default for new
        workspaces. ``rules=None`` captures the ACTIVE project's own rules — the Maya-side
        way to publish a hand-tuned Project Window layout as the studio template."""
        if rules is None:
            ws = EnvUtils.current_workspace()
            rules = dict(ws.rules) if ws is not None else {}
            if not rules:
                raise ValueError(
                    "No file rules to save — the active project has no workspace.mel rules."
                )
        return ptk.WorkspaceTemplates.save(name, rules)

    @staticmethod
    def delete_workspace_template(name: str) -> bool:
        """Delete the user template *name*. True when a file was removed."""
        return ptk.WorkspaceTemplates.delete(name)

    @staticmethod
    def create_workspace(
        root: str, rules: Optional[dict] = None, create_dirs: bool = True
    ) -> Optional[ptk.Workspace]:
        """Create a marked workspace at *root* — File ▸ Project Window ▸ New, scripted.

        ``rules=None`` seeds from :meth:`workspace_template_rules` (the active saved
        template, else the Maya-standard defaults) and creates the rule subfolders. Maya's
        own Project Window cannot build from a saved template; this is that missing half,
        and it is the same template blendertk builds from. Idempotent on an existing
        project (its rules win). Twin of ``btk.create_workspace``.
        """
        if not root:
            return None
        if rules is None:
            rules = EnvUtils.workspace_template_rules()
        return ptk.Workspace.create(root, rules=rules, create_dirs=create_dirs)

    @staticmethod
    def promote_workspace(root: Optional[str] = None) -> Optional[ptk.Workspace]:
        """Mark *root* (default: the active project's folder) as a shared Maya/Blender
        project by writing a ``workspace.mel`` describing the layout it ALREADY has —
        scene rule ``.`` when scenes sit at the root, ``sourceImages`` → ``textures`` when
        that is the existing texture folder. Creates no subfolders and never clobbers an
        existing marker's rules. Twin of ``btk.promote_workspace`` — the layout
        heuristics live in ``ptk.Workspace.promote`` so both DCCs describe the same
        folder identically; only the scene extensions differ.
        """
        if root is None:
            root = EnvUtils.workspace_root()
        return ptk.Workspace.promote(
            root, scene_exts=[t.lstrip("*") for t in EnvUtils.SCENE_FILE_TYPES]
        )

    @staticmethod
    def reference_scene(file_path):
        """Reference a scene file — a Maya scene, an FBX, or a USD layer.

        A USD layer reads through mayaUsd's translator, named, and only once the stage
        is proven safe to read live (:meth:`UsdUtils.live_read_options`): left to pick
        the translator by extension, Maya reads it with animation off. One in another
        unit or up axis goes under a ``<file>_conform`` group that brings it into this
        scene's (:meth:`UsdUtils.conform_reference`). An FBX reads
        through the plugin under the per-file take selector (the last take); a file
        that take does not read whole -- its takes merged on import, one parked --
        is warned about (``ReferenceManager.add_reference`` references a baked
        ``.ma`` of it instead).

        Parameters:
            file_path (str): The path to the file to reference.

        Raises:
            FileNotFoundError: *file_path* does not exist.
            UsdReadRefused: A USD stage whose skins would crash mayaUsd's reader
                (``UsdUtils.import_scene`` reads it safely).
            RuntimeError: A USD layer pxr cannot read at all.
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"No such file: '{file_path}'")
        read = {}
        if os.path.splitext(file_path)[1].lower() in ptk.USD_EXTENSIONS:
            from mayatk.env_utils.usd import UsdUtils

            read = UsdUtils.live_read_options(file_path)
        else:
            import logging

            from mayatk.env_utils.fbx_utils import FbxUtils

            if os.path.splitext(file_path)[1].lower() == ".fbx":
                log = logging.getLogger(__name__)
                gap = FbxUtils._native_read(file_path, log)
                if gap:
                    log.warning(
                        f"{os.path.basename(file_path)} ({gap}): a native FBX "
                        "reference plays its last take only."
                    )
            else:  # a scene that references an FBX reads it under the selector too
                FbxUtils._default_import_take(if_loaded=True)
        cmds.file(file_path, reference=True, **read)
        if read:
            UsdUtils.conform_reference(
                cmds.file(file_path, query=True, referenceNode=True),
                file_path,
                f"{UsdUtils.sanitize_prim_name(os.path.splitext(os.path.basename(file_path))[0])}_conform",
            )

    @staticmethod
    def remove_reference(file_path):
        """Remove a reference to a Maya scene.

        Parameters:
            file_path (str): The path to the Maya scene file to remove the reference to.
        """
        try:
            rn = cmds.file(file_path, q=True, referenceNode=True)
            if rn:
                cmds.file(file_path, removeReference=True)
                EnvUtils.clear_orphan_foster_parents()
        except RuntimeError:
            pass

    @staticmethod
    def clear_orphan_foster_parents() -> list:
        """Dissolve the foster parents no reference owns any more.

        When a reference unloads or is removed, Maya moves the local nodes parented
        under its nodes into a ``<RN>fosterParent#`` node, linked from
        ``<RN>.fosterParent``. Removing the reference drops the link but keeps the
        foster parent, with the user's nodes inside it. Each orphan is dissolved:
        its transforms are parented to the world, keeping their world position, and
        its shapes are deleted with it. Those shapes are local deformed copies of
        geometry whose transform left with the reference. A foster parent that a
        reference still owns (one that is unloaded) is kept, because a reload
        puts its nodes back. So is one whose transforms cannot all be moved (a
        locked node): deleting it would delete them, and raising would make the
        removal that called this look failed.

        Returns:
            (list): The transforms moved to the world, by their new names.
        """
        released = []
        for fp in cmds.ls(type="fosterParent") or []:
            if cmds.listConnections(f"{fp}.message", type="reference"):
                continue  # an unloaded reference's: the reload needs it
            stuck = []
            for kid in (
                cmds.listRelatives(fp, children=True, type="transform", fullPath=True)
                or []
            ):
                try:
                    released += cmds.parent(kid, world=True)
                except RuntimeError as e:
                    stuck.append(f"{kid}: {e}")
            if stuck:
                cmds.warning(f"Kept foster parent '{fp}': {'; '.join(stuck)}")
            else:
                cmds.delete(fp)
        return released

    @staticmethod
    def is_referenced(file_path):
        """Check if a Maya scene is referenced.

        Parameters:
            file_path (str): The path to the Maya scene file to check.

        Returns:
            (bool): True if the scene is referenced, False otherwise.
        """
        try:
            return bool(cmds.file(file_path, q=True, referenceNode=True))
        except RuntimeError:
            return False

    @staticmethod
    def get_reference_nodes(file_path):
        """Get the nodes from a referenced Maya scene.

        Parameters:
            file_path (str): The path to the Maya scene file to get the nodes from.

        Returns:
            (list): A list of nodes in the referenced scene.
        """
        try:
            rn = cmds.file(file_path, q=True, referenceNode=True)
            if rn:
                return cmds.referenceQuery(rn, nodes=True) or []
        except RuntimeError:
            pass
        return []

    @staticmethod
    def list_reference_nodes(top_level: bool = True, file_less: bool = False) -> list:
        """The scene's reference nodes, screened to the ones Maya can answer for.

        ``cmds.ls(type="reference")`` is scene-wide, and two kinds of node it hands
        back are not usable as "a reference to a file":

        - **File-less** nodes. A reference Maya declined to resolve — most often a
          scene referencing a file that is ALREADY the open scene ("You cannot form
          a reference to the root scene file") — survives as a node with nothing
          behind it. EVERY ``referenceQuery`` flag on one raises "is not associated
          with a reference file" EXCEPT ``-isNodeReferenced``, so it has to be
          screened before any caller asks for its path. Importing its parent
          PROMOTES it to a top-level file-less node, so nesting alone cannot screen
          it — the ``-filename`` probe is what catches it.
        - **Nested** references, when *top_level* (the default) — matching Maya's own
          ``file -q -reference``. They belong to the parent reference's file and
          ``file -removeReference`` refuses them outright ("This reference cannot be
          removed since its parent is a reference."), so a caller that lists one can
          never act on it. They go when their parent does.

        Parameters:
            top_level (bool): Exclude nested references. False lists every reference
                node with a file behind it, nested ones included.
            file_less (bool): List the nodes the ``-filename`` probe REJECTS instead
                (screened by *top_level* the same way) -- for a caller that clears
                them up. Maya's bookkeeping nodes are never listed either way:
                ``sharedReferenceNode``, and ``_UNKNOWN_REF_NODE_``, which holds the
                edits of references Maya could not identify.

        Returns:
            (list): Reference node names.
        """
        result = []
        for rn in cmds.ls(type="reference") or []:
            if rn == "sharedReferenceNode" or rn.startswith("_UNKNOWN_REF_NODE_"):
                continue  # Maya's bookkeeping, not a file reference
            try:
                # -isNodeReferenced is the one flag a file-less node still answers, so
                # it leads; -filename then proves a file is behind everything else.
                if top_level and cmds.referenceQuery(rn, isNodeReferenced=True):
                    continue
            except RuntimeError:
                continue
            try:
                cmds.referenceQuery(rn, filename=True)
                has_file = True
            except RuntimeError:
                has_file = False
            if has_file != file_less:
                result.append(rn)
        return result

    @classmethod
    def list_references(cls, top_level: bool = True) -> list:
        """The file behind each reference in the current Maya scene.

        Parameters:
            top_level (bool): See :meth:`list_reference_nodes`.

        Returns:
            (list): One path per reference, WITHOUT Maya's copy-number suffix —
                ``scene.ma``, never ``scene.ma{1}``, which is not a path anything can
                open. Two references to the same file are therefore two equal entries.
        """
        return [
            cmds.referenceQuery(rn, filename=True, withoutCopyNumber=True)
            for rn in cls.list_reference_nodes(top_level=top_level)
        ]

    @staticmethod
    def export_scene_as_fbx(
        file_path: str = None,
        *,
        selection_only: bool = False,
        takes: bool = False,
        **fbx_options: Any,
    ) -> None:
        """Export the Maya scene as an FBX file with flexible MEL command options.

        The options below over :meth:`FbxUtils.export`, the one write every Maya FBX
        takes: every node ships where Maya draws it, and the written file takes the
        same repairs.

        Parameters:
            file_path (str): The path where the FBX file will be saved. If None, uses the current scene name.
            selection_only (bool): If True, only the current selection is exported.
                Defaults to False (entire scene).
            takes (bool): Split the file by the takes the scene's shots declare
                (``FbxUtils.export``).
            **fbx_options: Additional FBX export options as MEL commands (e.g., FBXExportIncludeChildren=True).
        """
        # Set comprehensive default FBX export options
        default_options = {
            "FBXExportCameras": False,  # Export cameras
            "FBXExportLights": False,  # Export lights
            "FBXExportSkins": False,  # Export skinning data
            "FBXExportShapes": False,  # Export shape deformers
            "FBXExportSmoothingGroups": True,  # Export smoothing groups
            "FBXExportSmoothMesh": True,  # Export smooth mesh
            # "Split per-vertex Normals": splits a vertex at every hard edge.
            # On a fully-faceted (all-hard) dense mesh — e.g. a photogrammetry
            # scan — this splits nearly every vertex, and the FBX SDK's
            # algorithm for it is pathologically super-linear: a ~15M-tri mesh
            # hangs for 90+ minutes (measured: a 2M-tri faceted mesh already
            # exceeds 200s with this on, ~3s with it off). Hard-edge shading is
            # already carried by the exported normals, so default it off
            # (Autodesk likewise flags it "not recommended"). Pass
            # FBXExportHardEdges=True explicitly to force split-normal output.
            "FBXExportHardEdges": False,
            "FBXExportTangents": True,  # Export tangent information
            "FBXExportInstances": True,  # Export instance information
            "FBXExportInputConnections": True,  # Export input connections
            "FBXExportUseSceneName": True,  # Use scene name for export
            "FBXExportUpAxis": "y",  # Set up axis
            "FBXExportScaleFactor": 1.0,  # Scale factor for export
            "FBXExportConvertUnitString": "cm",  # Convert units to centimeters
            "FBXExportTriangulate": False,  # Triangulate meshes
            "FBXExportEmbeddedTextures": True,  # Embed textures in the FBX file
            "FBXExportConstraints": False,  # Export constraints
            "FBXExportAnimationOnly": False,  # Export animation only
            "FBXExportApplyConstantKeyReducer": False,  # Apply constant key reducer
            "FBXExportBakeComplexAnimation": False,  # Bake complex animations
            "FBXExportBakeComplexStart": int(
                cmds.playbackOptions(q=True, min=True)
            ),  # Start frame for baking
            "FBXExportBakeComplexEnd": int(
                cmds.playbackOptions(q=True, max=True)
            ),  # End frame for baking
        }

        # Update default options with user-specified options
        default_options.update(fbx_options)

        # Determine the file path if not provided
        if not file_path:
            # saved_scene_path, not cmds.file(sceneName=True): batch reports an
            # unsaved scene as a phantom "<project>/untitled" that this guard would
            # pass, dumping the FBX into the default project instead of erroring.
            scene_name = EnvUtils.saved_scene_path()
            if not scene_name:
                raise ValueError(
                    "Scene has not been saved yet.\nPlease save the scene first, or specify a file path."
                )
            file_path = os.path.splitext(scene_name)[0] + ".fbx"

        from mayatk.env_utils.fbx_utils import FbxUtils

        with FbxUtils.export_hooked():
            FbxUtils.export(file_path, options=default_options, selection_only=selection_only, takes=takes)

    @staticmethod
    def export_scene_as_obj(
        file_path: str = None,
        *,
        selection_only: bool = False,
        materials: bool = True,
        smoothing: bool = True,
        normals: bool = True,
        groups: bool = True,
    ) -> str:
        """Export the Maya scene as a Wavefront OBJ.

        The OBJ sibling of :meth:`export_scene_as_fbx`, for the same reason it exists:
        a caller should not have to know that the translator is named ``OBJexport``,
        that its options are a semicolon string, or that the plugin needs loading
        first. ``blendertk.export_scene_as_obj`` is the twin.

        A note on what OBJ *cannot* carry, since the format is often picked by
        habit: no transforms hierarchy (everything is flattened into world space),
        no skinning, no animation, and no textures beyond a ``.mtl`` sidecar
        referencing them by path. It is a geometry interchange, not a scene one.

        Parameters:
            file_path (str): Destination ``.obj``. ``None`` derives it from the open
                scene (which must therefore have been saved).
            selection_only (bool): Export only the current selection. Defaults to
                False (the whole scene).
            materials (bool): Write the ``.mtl`` sidecar beside the OBJ.
            smoothing (bool): Write smoothing-group records.
            normals (bool): Write vertex normals.
            groups (bool): Write ``g``/``o`` group records. Off yields one flat mesh,
                which is what most external tools want back.

        Returns:
            str: The written path (both twins return it; ``export_scene_as_fbx``
            predates the convention and still returns None).

        Raises:
            ValueError: When *file_path* is None and the scene has never been saved.
        """
        Plugins.load("objExport")

        if not file_path:
            scene_name = EnvUtils.saved_scene_path()  # see its note on the phantom path
            if not scene_name:
                raise ValueError(
                    "Scene has not been saved yet.\nPlease save the scene first, or "
                    "specify a file path."
                )
            file_path = os.path.splitext(scene_name)[0] + ".obj"

        options = ";".join(
            f"{key}={int(bool(value))}"
            for key, value in (
                ("groups", groups),
                ("ptgroups", groups),
                ("materials", materials),
                ("smoothing", smoothing),
                ("normals", normals),
            )
        )
        # exportAll vs exportSelected: the translator has no "-s" equivalent, so the
        # scope is chosen by which cmds.file flag is set.
        scope = {"exportSelected": True} if selection_only else {"exportAll": True}
        cmds.file(
            file_path.replace("\\", "/"),
            force=True,
            type="OBJexport",
            options=options,
            **scope,
        )
        return file_path

    @staticmethod
    def open_scene(path: str, **options) -> bool:
        """Open *path* in place of the current scene, its unsaved changes discarded
        (``file -open -force``, with *options* of ``cmds.file``). Twin of blendertk's
        ``EnvUtils.open_scene``.

        Returns:
            (bool): True when it opened, with what Maya complained of warned (a
                missing renderer, an unknown node: it raises for a scene that
                loaded); False when *path* is no file or Maya refused it.
        """
        if not (path and os.path.isfile(path)):
            return False
        try:
            cmds.file(path, open=True, force=True, **options)
        except RuntimeError as error:
            opened = cmds.file(query=True, sceneName=True) or ""
            if not ptk.FileUtils.is_same_file(opened, path):
                cmds.warning(f"EnvUtils.open_scene: could not open {path}: {error}")
                return False
            cmds.warning(f"EnvUtils.open_scene: {path} opened with errors: {error}")
        return True

    @staticmethod
    def scene_import():
        """The engine CLASS that reads a file Maya reads itself, an ``.fbx`` or a USD:
        ``SceneImport``. Twin of blendertk's, which reads a glTF too: its
        ``reads(path)`` says whether a file is its own or
        ``ForeignSceneBridge.importer()``'s."""
        from mayatk.env_utils.scene_import import SceneImport

        return SceneImport

    @classmethod
    def import_scene_file(cls, path: str) -> List[str]:
        """Import another of Maya's own scenes, a ``.ma`` or a ``.mb``, into the open
        one; return the transforms that came. Twin of blendertk's (a ``.blend`` there).

        Into the root namespace: each node keeps its name, a clash is numbered, and a
        file the scene references stays a reference. The clock and the panel layout it
        would open with are left out. Maya empties the undo queue on an import, and
        nothing of this is put on it.

        Raises:
            FileNotFoundError: No file at *path*.
            ValueError: *path* is not one of Maya's scenes (:attr:`SCENE_SAVE_TYPES`).
            RuntimeError: Maya read nothing of it.
        """
        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.node_utils.data_nodes import DataNodes

        file_type = cls._scene_file_type(path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"No such scene: {path}")
        before = set(cmds.ls(long=True))
        with CoreUtils.undo_disabled():
            try:
                cmds.file(
                    path,
                    i=True,
                    type=file_type,
                    ignoreVersion=True,
                    namespace=":",
                    mergeNamespacesOnClash=True,
                    preserveReferences=True,
                )
            except RuntimeError as error:
                # Maya raises for a scene that loaded too: a missing renderer, an unknown node.
                if not set(cmds.ls(long=True)) - before:
                    raise
                cmds.warning(f"EnvUtils.import_scene_file: {path} came in with errors: {error}")
            new = [node for node in cmds.ls(long=True) if node not in before]
            config = [
                node
                for node in cmds.ls(new, type="script") or []
                if node.startswith(("sceneConfigurationScriptNode", "uiConfigurationScriptNode"))
            ]
            if config:
                cmds.delete(config)
        new = cmds.ls([n for n in new if n not in config], type="transform") or []
        DataNodes.note_nodes(brought=new)
        return new

    #: Maya's own import / export commands by the name a panel lists them under:
    #: the MEL each runs, the plug-in it loads first (its failure an error unless
    #: ``plugin_optional``) and the one platform it exists on. Twin of blendertk's
    #: ``EnvUtils.FILE_COMMANDS`` (Blender's operators there).
    FILE_COMMANDS: ClassVar[Dict[str, Dict[str, Dict[str, Any]]]] = {
        "import": {
            "Import File": {"mel": "Import"},
            "Import Options": {"mel": "ImportOptions"},
            "FBX Import Presets": {
                "mel": 'FBXUICallBack -1 "editImportPresetInNewWindow" "fbx"',
                "plugin": "fbxmaya",
            },
            "OBJ Import Presets": {
                "mel": 'FBXUICallBack -1 "editImportPresetInNewWindow" "obj"',
                "plugin": "fbxmaya",
            },
        },
        "export": {
            # fbxmaya first so FBX shows in the dialog's type list; the dialog
            # serves every other type without it.
            "Export Selection": {
                "mel": "ExportSelection",
                "plugin": "fbxmaya",
                "plugin_optional": True,
            },
            "Export All": {"mel": "Export"},
            "Send to Unreal": {"mel": "SendToUnrealSelection"},
            "Send to Unity": {"mel": "SendToUnitySelection"},
            # ZBrush's GoZ bridge and 3ds Max exist only on Windows.
            "GoZ": {
                "mel": 'source "C:/Users/Public/Pixologic/GoZApps/Maya/'
                'GoZBrushFromMaya.mel"; source "C:/Users/Public/Pixologic/GoZApps/'
                'Maya/GoZScript.mel";',
                "platform": "win32",
            },
            "Send to 3dsMax: As New Scene": {
                "mel": "SendAsNewScene3dsMax",
                "platform": "win32",
            },
            "Send to 3dsMax: Update Current": {
                "mel": "UpdateCurrentScene3dsMax",
                "platform": "win32",
            },
            "Send to 3dsMax: Add to Current": {
                "mel": "AddToCurrentScene3dsMax",
                "platform": "win32",
            },
            "Export to Offline File": {"mel": "ExportOfflineFileOptions"},
            "Export Options": {"mel": "ExportSelectionOptions"},
            "FBX Export Presets": {
                "mel": 'FBXUICallBack -1 "editExportPresetInNewWindow" "fbx"',
                "plugin": "fbxmaya",
            },
            "OBJ Export Presets": {
                "mel": 'FBXUICallBack -1 "editExportPresetInNewWindow" "obj"',
                "plugin": "fbxmaya",
            },
        },
    }

    @classmethod
    def get_file_commands(cls, direction: str = "import") -> List[str]:
        """The names of Maya's own import (*direction* ``"import"``) or export
        (``"export"``) commands this session can run, in menu order: what
        :meth:`run_file_command` takes. Twin of blendertk's.

        Raises:
            ValueError: *direction* is neither.
        """
        commands = cls.FILE_COMMANDS.get(direction)
        if commands is None:
            raise ValueError(
                f"Unknown direction {direction!r}: expected 'import' or 'export'."
            )
        return [
            name
            for name, command in commands.items()
            if command.get("platform", sys.platform) == sys.platform
        ]

    @classmethod
    def run_file_command(cls, name: str) -> None:
        """Run Maya's own import / export command *name* (:meth:`get_file_commands`):
        its dialog opens, or its send runs. Twin of blendertk's.

        Raises:
            ValueError: No command of that name.
            RuntimeError: The plug-in it needs will not load, or Maya refused it.
        """
        command = next(
            (group[name] for group in cls.FILE_COMMANDS.values() if name in group),
            None,
        )
        if command is None:
            raise ValueError(f"No file command named {name!r}.")
        plugin = command.get("plugin")
        if plugin:
            try:
                Plugins.load(plugin)
            except Exception as error:  # noqa: BLE001 - whatever stops the load
                if not command.get("plugin_optional"):
                    raise RuntimeError(
                        f"Could not load the {plugin} plug-in: {error}"
                    ) from error
        try:
            mel.eval(command["mel"])
        except RuntimeError as error:
            raise RuntimeError(f"{name} failed: {error}") from error

    @staticmethod
    def scene_triangle_count(selection_only: bool = False) -> int:
        """Triangles in the scene's meshes -- or, *selection_only*, in the selected
        objects' and those below them -- intermediate shapes left out: the cost a
        dense-export warning weighs. Twin of blendertk's."""
        meshes = (
            cmds.ls(selection=True, dag=True, type="mesh", noIntermediate=True)
            if selection_only
            else cmds.ls(type="mesh", noIntermediate=True)
        ) or []
        if not meshes:
            return 0
        tris = cmds.polyEvaluate(meshes, triangle=True)
        # polyEvaluate answers a sentence, not a count, when nothing counts.
        return tris if isinstance(tris, int) else 0

    #: Export Scene's writers: format -> the method writing the scene (or the
    #: selection) in it (:meth:`export_scene`). Twin of blendertk's.
    SCENE_WRITERS: ClassVar[Dict[str, str]] = {
        "fbx": "_write_scene_fbx",
        "obj": "_write_scene_obj",
        "glb": "_write_scene_glb",
        "usd": "_write_scene_usd",
        "ma": "_write_scene_ma",
    }

    @classmethod
    def export_scene(
        cls,
        file_path: str,
        file_format: str = "fbx",
        *,
        selection_only: bool = False,
        include_cameras: bool = False,
        include_lights: bool = False,
        include_skins: bool = False,
        include_animation: bool = True,
        include_tangents: bool = True,
        include_materials: bool = True,
        embed_textures: bool = True,
        progress=None,
    ) -> str:
        """Write the scene, or the selection, to *file_path* in *file_format*: the
        writer behind the Scene panel's Export Scene and its Export-list one-shots.
        Twin of blendertk's ``EnvUtils.export_scene`` (the same options, each host's
        route).

        Maya has no glTF writer, so a GLB is an FBX converted by FBX2glTF
        (:meth:`_write_scene_glb`); a USD is the interchange export
        (``UsdUtils.DELIVERABLE_EXPORT_OPTIONS``), sampled only where it moves; a
        ``.ma`` / ``.mb`` is Maya's own file of what is written, whole: the options
        under *selection_only* do not apply to it. Blend shapes ride every format
        that states them.

        Parameters:
            file_path (str): The file to write, in a folder made where there is none.
            file_format (str): ``"fbx"``, ``"obj"``, ``"glb"``, ``"usd"`` or ``"ma"``
                (:attr:`SCENE_WRITERS`).
            selection_only (bool): Write the selection, not the whole scene.
            include_cameras (bool): Cameras (FBX, GLB, USD).
            include_lights (bool): Lights (FBX, GLB, USD).
            include_skins (bool): Skinning (FBX, GLB, USD).
            include_animation (bool): What moves (FBX, GLB, USD); what a constraint, an
                expression or IK moves is baked over the scene's range.
            include_tangents (bool): Per-vertex tangents and binormals (FBX, GLB).
            include_materials (bool): The ``.mtl`` beside an OBJ, with its maps.
            embed_textures (bool): Embed the maps in an FBX (a GLB always holds its own).
            progress (callable): ``progress(text=...)`` paints a status before a
                slow leg (the GLB conversion).

        Returns:
            (str): *file_path*.

        Raises:
            ValueError: An unknown *file_format*, or a scene file written over the
                open scene; the writer's own errors otherwise.
        """
        from mayatk.xform_utils._xform_utils import XformUtils

        options = {
            "selection_only": selection_only,
            "include_cameras": include_cameras,
            "include_lights": include_lights,
            "include_skins": include_skins,
            "include_animation": include_animation,
            "include_tangents": include_tangents,
            "include_materials": include_materials,
            "embed_textures": embed_textures,
        }
        return ptk.ExportProfile.write_scene(
            cls, file_path, file_format, options, progress, at_rest=XformUtils.at_rest
        )

    @staticmethod
    def _moving_range(options):
        """The frames what *options* write moves over, or None where it holds still or
        the animation is not asked for (``UsdUtils.sampling_frame_range``)."""
        from mayatk.env_utils.usd import UsdUtils

        if not options["include_animation"]:
            return None
        return UsdUtils.sampling_frame_range(
            cmds.ls(selection=True, long=True) if options["selection_only"] else None
        )

    @classmethod
    def _write_scene_fbx(cls, file_path, options, progress):
        """Export Scene's FBX: :meth:`export_scene_as_fbx` with its options;
        each light it writes then its statement (``FbxUtils.state_lights``),
        as the Scene Exporter's FBX states it. Twin of blendertk's.

        The animation is the plug-in's Include switch, which no option of the write
        states: set here, and put back with the rest."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        scope = cmds.ls(selection=True, long=True) if options["selection_only"] else None
        moving = cls._moving_range(options)
        bake = {"FBXExportBakeComplexAnimation": moving is not None}
        if moving:
            bake.update(
                FBXExportBakeComplexStart=int(moving[0]), FBXExportBakeComplexEnd=int(moving[1])
            )
        with FbxUtils.session_options_kept():
            FbxUtils.set_animation_export(options["include_animation"])
            cls.export_scene_as_fbx(
                file_path=file_path,
                selection_only=options["selection_only"],
                takes=options["include_animation"],
                FBXExportCameras=options["include_cameras"],
                FBXExportLights=options["include_lights"],
                FBXExportSkins=options["include_skins"],
                FBXExportShapes=True,
                FBXExportTangents=options["include_tangents"],
                FBXExportEmbeddedTextures=options["embed_textures"],
                **bake,
            )
        if options["include_lights"]:
            FbxUtils.state_lights(file_path, scope)

    @classmethod
    def _write_scene_obj(cls, file_path, options, progress):
        """Export Scene's OBJ: :meth:`export_scene_as_obj`, its ``.mtl`` with the maps."""
        cls.export_scene_as_obj(
            file_path=file_path,
            selection_only=options["selection_only"],
            materials=options["include_materials"],
        )

    @classmethod
    def _write_scene_usd(cls, file_path, options, progress):
        """Export Scene's USD: the interchange set of the Scene Exporter's USD format,
        under one root prim (``UsdUtils.single_root``). A layer references its
        textures, and states no tangents.

        A camera or a light left out leaves its transform, as it does in an FBX, so
        what hangs under it stays (``filterTypes``; ``excludeExportTypes`` drops both)."""
        from mayatk.env_utils.usd import UsdUtils

        usd_options = dict(UsdUtils.DELIVERABLE_EXPORT_OPTIONS)
        if not options["include_skins"]:
            usd_options["exportSkin"] = "none"
            # Blend shapes are a skeleton's in USD: mayaUsd refuses the export without.
            shaped = cmds.ls(type="blendShape")
            if shaped and options["selection_only"]:
                meshes = cmds.ls(selection=True, dag=True, type="mesh", long=True)
                shaped = meshes and cmds.ls(cmds.listHistory(meshes), type="blendShape")
            if not shaped:
                usd_options.update(exportSkels="none", exportBlendShapes=False)
        left_out = [] if options["include_cameras"] else ["camera"]
        if not options["include_lights"]:
            from mayatk.light_utils._light_utils import LightUtils

            left_out.extend(LightUtils.light_types())
        if left_out:
            usd_options["filterTypes"] = left_out
        frame_range = cls._moving_range(options)
        if frame_range:
            usd_options["frameRange"] = frame_range
        UsdUtils.export(
            file_path=file_path,
            options=usd_options,
            selection_only=options["selection_only"],
            single_root=True,  # a deliverable: whole through a reference
        )

    @classmethod
    def _scene_file_type(cls, path: str) -> str:
        """``cmds.file``'s name for the Maya scene at *path*, by its extension
        (:attr:`SCENE_SAVE_TYPES`).

        Raises:
            ValueError: *path* is not a ``.ma`` or a ``.mb``.
        """
        ext = os.path.splitext(path)[1].lower()
        if ext not in cls.SCENE_SAVE_TYPES:
            raise ValueError(
                f"{os.path.basename(path)} is not a Maya scene: expected "
                f"{' or '.join(cls.SCENE_SAVE_TYPES)}."
            )
        return cls.SCENE_SAVE_TYPES[ext]

    @classmethod
    def _write_scene_ma(cls, file_path, options, progress):
        """Export Scene's Maya scene, a ``.ma`` or a ``.mb`` by its extension: Maya's own
        file of the scene, its references kept, or of the selection, what it reads with
        it. The open scene is left as it was, and no export hook stages into it.

        Written over the open scene it would replace it on disk, a selection's with
        all the rest gone, so that is refused."""
        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.env_utils.fbx_utils import FbxUtils
        from mayatk.env_utils.ma_saving import MaSaving

        file_type = cls._scene_file_type(file_path)
        opened = cls.saved_scene_path()
        if opened and ptk.FileUtils.is_same_file(opened, file_path):
            raise ValueError(
                f"{os.path.basename(file_path)} is the open scene: export it under "
                "another name, or save the scene."
            )
        if options["selection_only"] and not cmds.ls(selection=True):
            raise RuntimeError("Nothing selected to export.")
        selected = options["selection_only"]
        with MaSaving.beside(), FbxUtils.scratch_export():
            if file_type == "mayaAscii":
                write = MaSaving.write_selection if selected else MaSaving.write_scene
                for left_out in write(file_path):
                    cmds.warning(left_out)
            elif selected:
                CoreUtils.export_selected(file_path, file_type)
            else:
                cmds.file(
                    file_path, force=True, type=file_type, exportAll=True, preserveReferences=True
                )

    @classmethod
    def _write_scene_glb(cls, file_path, options, progress):
        """Export Scene's GLB: an FBX converted by FBX2glTF.

        The intermediate goes to a TEMP dir, never beside the deliverable (that would
        overwrite whatever .fbx the user keeps there); the dir is scoped -- removed
        once the GLB is delivered, kept for a look on a failure, swept by age if the
        process dies mid-convert -- the rule ``SceneExporter`` follows for its own
        GLB. The deliverable is touched only on success. The intermediate states what
        the scene says now, as every deliverable FBX does (its records put in the
        file: ``FbxUtils.finish_write``), and what a delivery opened again has nothing
        left to compute from as it holds it (``ptk.ExportContext.stored``).
        """
        import shutil

        from mayatk.env_utils.fbx_utils import FbxUtils

        with ptk.TempArtifacts.scoped("scene_export_glb") as tmp:
            write_path = os.path.join(
                tmp.dir_path(),
                os.path.splitext(os.path.basename(file_path))[0] + ".fbx",
            )
            prior = cmds.ls(selection=True, long=True) or []
            ctx = FbxUtils.export_context(
                scope=tuple(prior) if options["selection_only"] else None,
                animated=options["include_animation"],
                stored=True,
            )
            with FbxUtils.export_prepared(ctx):
                cls._write_scene_fbx(write_path, options, progress)
            progress(text="Converting to GLB…")
            # Where the maps the records name are, and the lights the probe
            # draws as highlights, as the Scene Exporter hands its build them.
            from mayatk.light_utils.lightmap_baker.lightmap_records import (
                LightmapRecords,
            )

            scope = (prior or None) if options["selection_only"] else None
            glb_path = ptk.MeshConvert.fbx_to_glb(
                write_path,
                overwrite=True,
                auto_install=True,
                prompt=False,
                lightmap_dirs=FbxUtils.dependency_dirs(scope),
                lights=LightmapRecords.highlight_lights(scope),
            )
            if not (glb_path and os.path.isfile(glb_path)):
                raise RuntimeError("FBX to GLB conversion produced no file.")
            shutil.move(glb_path, file_path)

    @staticmethod
    def sanitize_namespace(namespace: str) -> str:
        """Sanitize the namespace by replacing or removing illegal characters.

        Parameters:
            namespace (str): The namespace string to sanitize

        Returns:
            str: Sanitized namespace containing only valid characters
        """
        import re

        return re.sub(r"[^a-zA-Z0-9_]", "_", namespace)

    @staticmethod
    def resolve_file_path_in_workspaces(
        selected_file: str, workspace_files: dict
    ) -> Optional[str]:
        """Resolve a file name to its full path by searching in workspace files.

        Parameters:
            selected_file (str): The file name to resolve
            workspace_files (dict): Dictionary mapping workspace paths to file lists

        Returns:
            Optional[str]: Full file path if found, None otherwise
        """
        return next(
            (
                fp
                for files in workspace_files.values()
                for fp in files
                if os.path.basename(fp) == selected_file
            ),
            None,
        )

    @classmethod
    def get_workspace_file_cache(cls, workspaces: list, recursive: bool = True) -> dict:
        """Build a cache of workspace files for multiple workspaces.

        Parameters:
            workspaces (list): List of (dirname, workspace_path) tuples
            recursive (bool): Whether to search recursively for scene files

        Returns:
            dict: Dictionary mapping workspace paths to their scene file lists
        """
        workspace_files = {}

        for _, ws_path in workspaces:
            if os.path.isdir(ws_path):
                scenes = cls.get_workspace_scenes(
                    root_dir=ws_path,
                    full_path=True,
                    recursive=recursive,
                    omit_autosave=True,
                )
                workspace_files[ws_path] = scenes

        return workspace_files

    @staticmethod
    def matches_autosave_pattern(filename: str) -> bool:
        """Check if a file matches the Maya autosave pattern.

        Parameters:
            filename (str): The filename to check

        Returns:
            bool: True if the file matches autosave pattern, False otherwise
        """
        return ptk.Workspace.is_backup(filename)

    @staticmethod
    def save_scene_backup(
        backup_path: Optional[Union[str, bool]] = True,
        suffix: str = "_backup",
        file_type: str = "mayaAscii",
        force: bool = True,
        preserve_scene_name: bool = True,
    ) -> Optional[str]:
        """Save a backup copy of the current scene.

        Creates a backup of the current scene without changing the active scene.
        Useful before destructive operations like baking or cleanup.

        Parameters:
            backup_path: Where to save the backup:
                - True: Save to the scene's incremental-save folder
                  (``ptk.Workspace.backup_dir``:
                  ``<scene dir>/incrementalSave/<scene file>/``, where Maya's
                  Increment & Save keeps its versions) with an auto-generated
                  name using suffix
                - False/None: Skip backup, return None
                - str: Custom absolute path for the backup file
            suffix: Suffix to append to scene name when backup_path=True.
                Default is "_backup" (e.g., "myScene_backup.ma").
            file_type: Maya file type ("mayaAscii" or "mayaBinary").
            force: Overwrite existing backup file without prompting.
            preserve_scene_name: If True, restores the original scene name after
                saving the backup (recommended). If False, the scene remains
                "renamed" to the backup path.

        Returns:
            Absolute path to the saved backup file, or None if:
                - backup_path is False/None
                - Scene has never been saved
                - Save operation failed

        Raises:
            No exceptions raised; failures are reported via cmds.warning().

        Example:
            >>> # Auto-generate backup path
            >>> path = EnvUtils.save_scene_backup()
            >>> print(path)  # "/scenes/incrementalSave/myScene.ma/myScene_backup.ma"

            >>> # Custom suffix
            >>> path = EnvUtils.save_scene_backup(suffix="_prebake")
            >>> print(path)  # ".../incrementalSave/myScene.ma/myScene_prebake.ma"

            >>> # Custom path
            >>> path = EnvUtils.save_scene_backup("/backups/archive.ma")

            >>> # Skip backup
            >>> path = EnvUtils.save_scene_backup(False)  # Returns None
        """
        if not backup_path:
            return None

        # saved_scene_path, never the raw sceneName: batch reports a phantom
        # "<active project>/untitled" for an unsaved scene, and the backup of
        # one landed as untitled_prebake.ma in the user's default project.
        scene_path = EnvUtils.saved_scene_path()
        if not scene_path:
            cmds.warning(
                "EnvUtils.save_scene_backup: Cannot save backup - "
                "scene has not been saved yet."
            )
            return None

        # Determine backup path
        if isinstance(backup_path, str):
            final_path = backup_path
            # Ensure parent directory exists
            backup_dir = os.path.dirname(final_path)
            if backup_dir and not os.path.exists(backup_dir):
                os.makedirs(backup_dir, exist_ok=True)
        else:
            # backup_path is True - auto-generate path in the scene's
            # incremental-save folder (shared with blendertk's backups).
            backup_dir = ptk.Workspace.backup_dir(scene_path, create=True)
            scene_name = os.path.splitext(os.path.basename(scene_path))[0]
            ext = ".ma" if file_type == "mayaAscii" else ".mb"
            final_path = os.path.join(backup_dir, f"{scene_name}{suffix}{ext}")

        try:
            # Temporarily rename scene to backup path, save, then restore
            cmds.file(rename=final_path)
            cmds.file(save=True, type=file_type, force=force)

            if preserve_scene_name:
                cmds.file(rename=scene_path)

            return final_path

        except Exception as e:
            cmds.warning(f"EnvUtils.save_scene_backup: Failed to save backup: {e}")
            # Attempt to restore original scene name on failure
            if preserve_scene_name:
                try:
                    cmds.file(rename=scene_path)
                except Exception:
                    pass
            return None

    @classmethod
    def find_original_for_autosave(
        cls, autosave_path: Optional[str] = None
    ) -> Optional[str]:
        """Resolve the original scene file an autosave was generated from.

        Combines four signals in priority order: a `fileInfo "originalScene"`
        stamp on the open scene, Maya's RecentFilesList optionVar, the active
        workspace, and mtime as a tiebreaker (older-than-autosave preferred,
        then nearest in time).

        Parameters:
            autosave_path: Path to an autosave file. Defaults to the currently
                open scene.

        Returns:
            Absolute path to the most likely original, or None if unresolved.
        """
        import re

        if autosave_path is None:
            autosave_path = cmds.file(query=True, sceneName=True) or ""
        if not autosave_path or not cls.matches_autosave_pattern(
            os.path.basename(autosave_path)
        ):
            return None

        autosave_mtime = (
            os.path.getmtime(autosave_path) if os.path.exists(autosave_path) else None
        )

        # 1) fileInfo stamp on currently open scene (strongest signal)
        current = cmds.file(query=True, sceneName=True) or ""
        if current and ptk.FileUtils.is_same_file(current, autosave_path):
            stamp = cmds.fileInfo("originalScene", q=True) or []
            stamped = stamp[0] if stamp else ""
            if stamped and os.path.isfile(stamped):
                return stamped

        # Strip ".NNNN" to derive candidate original basename(s)
        m = re.match(r"(.+)\.\d{4}\.(ma|mb)$", os.path.basename(autosave_path))
        if not m:
            return None
        stem, ext = m.group(1), m.group(2)
        other = "mb" if ext == "ma" else "ma"
        candidate_basenames = {f"{stem}.{ext}", f"{stem}.{other}"}

        def _exists(p: str) -> bool:
            return bool(p) and os.path.isfile(p)

        # 2) RecentFilesList — order is most-recent-first
        try:
            recent = cmds.optionVar(q="RecentFilesList") or []
        except RuntimeError:
            recent = []
        for entry in recent:
            if (
                entry
                and os.path.basename(entry) in candidate_basenames
                and _exists(entry)
            ):
                return entry

        # 3) Active workspace search
        try:
            workspace = cmds.workspace(q=True, rd=True) or ""
        except RuntimeError:
            workspace = ""
        if workspace and os.path.isdir(workspace):
            scenes = cls.get_workspace_scenes(
                root_dir=workspace,
                full_path=True,
                recursive=True,
                omit_autosave=True,
            )
            matches = [
                s
                for s in scenes
                if os.path.basename(s) in candidate_basenames and _exists(s)
            ]
            if len(matches) == 1:
                return matches[0]
            # 4) mtime tiebreak — prefer originals older than the autosave,
            # then nearest in time. Use a (newer_than_autosave, |diff|) key so
            # all "older" candidates sort before any "newer" candidate, and
            # within each group the closest-in-time wins.
            if matches and autosave_mtime is not None:

                def _key(p):
                    diff = autosave_mtime - os.path.getmtime(p)
                    return (diff < 0, abs(diff))

                matches.sort(key=_key)
                return matches[0]
            if matches:
                return matches[0]

        return None

    @classmethod
    def save_autosave_to_original(
        cls,
        original_path: Optional[str] = None,
        backup_existing: bool = True,
    ) -> Optional[str]:
        """Save the currently open autosave scene back to its original path.

        Renames the in-memory scene to `original_path` and saves. The autosave
        file on disk is left untouched. The existing original is optionally
        copied to `<name>.bak` in its incremental-save folder first
        (``ptk.Workspace.backup_dir``; `<name>.<timestamp>.bak` if a `.bak`
        already exists, so prior backups are never clobbered). Stamps
        `fileInfo "originalScene"` so future autosaves of this scene are
        self-identifying.

        Parameters:
            original_path: Target path. If None, resolved via
                `find_original_for_autosave`.
            backup_existing: Copy the existing original to
                `<scene dir>/incrementalSave/<name>/<name>.bak` before
                overwriting.

        Returns:
            Saved absolute path, or None on failure.
        """
        import shutil

        current = cmds.file(query=True, sceneName=True) or ""
        if not current or not cls.matches_autosave_pattern(os.path.basename(current)):
            cmds.warning(
                "EnvUtils.save_autosave_to_original: current scene is not an autosave."
            )
            return None

        if original_path is None:
            original_path = cls.find_original_for_autosave(current)
        if not original_path:
            cmds.warning(
                "EnvUtils.save_autosave_to_original: could not resolve an original."
            )
            return None

        if backup_existing and os.path.isfile(original_path):
            from datetime import datetime

            name = os.path.basename(original_path)
            try:
                folder = ptk.Workspace.backup_dir(original_path, create=True)
                backup_path = os.path.join(folder, f"{name}.bak")
                # Never overwrite an existing .bak — it may hold the *real*
                # original from a prior recovery attempt.
                if os.path.exists(backup_path):
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    backup_path = os.path.join(folder, f"{name}.{stamp}.bak")
                shutil.copy2(original_path, backup_path)
            except OSError as e:
                cmds.warning(f"EnvUtils.save_autosave_to_original: backup failed: {e}")

        file_type = cls.SCENE_SAVE_TYPES.get(
            os.path.splitext(original_path)[1].lower(), "mayaAscii"
        )
        try:
            cmds.file(rename=original_path)
            cmds.fileInfo("originalScene", original_path)
            return cmds.file(save=True, type=file_type, force=True)
        except Exception as e:
            cmds.warning(f"EnvUtils.save_autosave_to_original: save failed: {e}")
            return None


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass

# -----------------------------------------------------------------------------
# Notes
# -----------------------------------------------------------------------------
