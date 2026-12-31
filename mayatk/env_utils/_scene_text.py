# !/usr/bin/python
# coding=utf-8
"""A scene file as a ``.ma`` with nothing left to look up elsewhere, whatever its format
(internal). The open scene has no part in it."""

import os
from typing import Any, Callable, ClassVar, Dict, List, Optional, Tuple

try:
    import maya.cmds as cmds
except Exception:
    cmds = None
import pythontk as ptk

import mayatk
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.env_utils._env_utils import EnvUtils
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.env_utils.ma_saving import MaSaving


class SceneText(ptk.LoggingMixin):
    """The ``.ma`` that a scene file is, or is written as by a Maya of the tool's own.

    A ``.ma`` that references no other file is read as it stands, and a ``.blend`` is
    converted as the Reference Manager converts one. What only Maya reads (a ``.mb``, an
    ``.fbx``, a ``.ma`` with references), a Maya with no window opens, runs none of its
    scripts and writes whole. That takes about a minute, so the text is kept for as long as
    the file, and each one it references, stays as it is.

    Attributes:
        path: The ``.ma``: the file itself, or what it was written as.
        files: What was read of other files with it, each with its time and size then
            (``None``: it was not there).
    """

    FORMATS = (".ma", ".mb", ".fbx", ".blend")
    #: How long the Maya with no window may take, in seconds.
    PATIENCE = 3600
    #: Beside a kept text: the ``files`` read with it, the plug-ins ``lacking`` in the Maya
    #: that wrote it and in this one, and what is ``said`` of it.
    NOTE = ".json"

    #: ``{(the .blend, its time, its size): its .ma}``.
    _converted: ClassVar[Dict[Tuple[str, int, int], str]] = {}

    def __init__(self, source: str, progress: Optional[Callable[..., Optional[bool]]] = None):
        """
        Parameters:
            source: The scene file.
            progress: ``(current, total, message)``, told how far a conversion is; it
                cancels by returning ``False``.

        Raises:
            RuntimeError: The file could not be written as a ``.ma``; the message says why, and
                what to do.
            pythontk.OperationCancelled: It was canceled.
        """
        super().__init__()
        self.source = os.path.abspath(source)
        self.files: Dict[str, Any] = {}
        self._name = os.path.basename(self.source)
        kind = os.path.splitext(self.source)[1].lower()
        if kind not in self.FORMATS:
            raise RuntimeError(f"{self._name} is none of {', '.join(self.FORMATS)}")
        if kind == ".blend":
            self.path = self._of_blender(progress)
        elif kind == ".ma" and ptk.MaCut.alone(self.source):
            self.path = self.source
        else:
            self.path = self._of_maya(kind, progress)

    def stands(self) -> bool:
        """Whether each file that was read with the source is as it was."""
        return all(self._stamp(path) == was for path, was in self.files.items())

    @staticmethod
    def _stamp(path: str) -> Optional[List[int]]:
        """The time and the size of the file at *path*, ``None`` when there is none."""
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return [stat.st_mtime_ns, stat.st_size]

    def _of_blender(self, progress) -> str:
        """The ``.ma`` of a ``.blend``, converted once a session."""
        from mayatk.env_utils.blender_bridge._scene_import import BlenderSceneImport

        key = (self.source, *self._stamp(self.source))
        made = self._converted.get(key)
        if not (made and os.path.isfile(made)):
            self.logger.info(f"Converting {self._name} to a Maya scene")
            made = ptk.TempArtifacts("mtk_hier_ref").path(extension=".ma")  # swept by age
            BlenderSceneImport().convert_file(self.source, made, progress=progress)
            self._converted[key] = made
        return made

    # ------------------------------------------------------- a Maya of the tool's own
    @staticmethod
    def _cache() -> ptk.CachedArtifact:
        """The texts kept for this person."""
        return ptk.CachedArtifact(
            "scene_text",
            extension=".ma",
            dir=str(ptk.UserConfig.cache_dir("scene_text")),
            max_age_days=90,
            max_bytes=2 * 1024**3,
        )

    def _of_maya(self, kind: str, progress) -> str:
        """The kept text of the source, written first when there is none that stands."""
        project = cmds.workspace(query=True, rootDirectory=True) or ""
        up = cmds.upAxis(query=True, axis=True) if kind == ".fbx" else ""  # the others say theirs
        cache = self._cache()
        key = cache.key(cmds.about(version=True), mayatk.__version__, project, up, files=[self.source])
        text = cache.peek(key)
        note = ptk.FileUtils.read_json(text + self.NOTE, {}) if text else {}
        self.files = note.get("files", {})
        loaded = {name for name in note.get("lacking", ()) if cmds.pluginInfo(name, query=True, loaded=True)}
        if note and not loaded and self.stands():
            cache.touch(key, (self.NOTE,))
        else:
            self.logger.notice(
                f"Reading {self._name} in a Maya with no window, apart from your scene. This takes about "
                "a minute, once for each saved version of the file"
            )
            with ptk.TempArtifacts.scoped("mtk_scene_text") as store:
                made = store.path(".ma")
                note = self._write_apart(made, project, up, progress)
                text = cache.promote(key, made, sidecars=(self.NOTE,))
            self.files = note["files"]
        for said in note["said"]:
            self.logger.warning(f"{self._name}: {said}")
        return text

    def _write_apart(self, made: str, project: str, up: str, progress) -> Dict[str, Any]:
        """Have a Maya with no window write the source to *made* (:meth:`write`): its note."""
        env = {"MAYA_PLUG_IN_PATH": os.pathsep.join(Plugins.folders())}  # it loads what the source requires
        relay = ptk.ProgressRelay(progress)
        relay.report(0, 0, 4, "Starting a Maya with no window")
        try:
            run = MaSaving._apart(
                self.write, self.source, made, project, up,
                artifact=made, env=env, timeout=self.PATIENCE, on_output=relay.reader(0),
            )  # fmt: skip
        except Exception as error:
            self.logger.debug(str(error))
            alone = " with its references imported" if self.source.lower().endswith(".ma") else ""
            why = getattr(error, "summary", None) or str(error).splitlines()[0]
            raise RuntimeError(
                f"{self._name} is read by a Maya with no window, and that one could not: {why.rstrip('.')}. "
                f"Save it as a .ma file{alone} and choose that instead"
            ) from error
        note = {**ptk.FileUtils.read_json(made + self.NOTE), "said": run.warnings}
        ptk.FileUtils.write_json(made + self.NOTE, note)
        return note

    @classmethod
    def write(cls, source: str, out: str, project: str, up: str) -> List[str]:
        """Open the file at *source* here, replacing what this Maya holds, and write it to the
        ``.ma`` at *out* with what it references in it, and its note beside. For a Maya of
        the tool's own, never a person's.

        Parameters:
            source: The file.
            out: The ``.ma`` to write.
            project: The project its paths are of, or ``""``.
            up: The axis that is up in what an ``.fbx`` is read for, else ``""``.

        Returns:
            What was left out, a sentence each.
        """

        def step(done: int, text: str) -> None:
            print(ptk.ProgressRelay.line(done, 4, f"{text} {os.path.basename(source)}"), flush=True)

        if os.path.isdir(project):
            cmds.workspace(project, openWorkspace=True)
        step(1, "Reading")
        if up:
            cmds.file(new=True, force=True)
            cmds.upAxis(axis=up)
            FbxUtils.import_scene(source, stash=False, logger=cls.logger)
        else:
            cmds.file(source, open=True, force=True, prompt=False, ignoreVersion=True, executeScriptNodes=False)
        of_none = [cmds.unknownNode(node, query=True, plugin=True) for node in cmds.ls(type=MaSaving.UNKNOWN)]
        lacking = {*(cmds.unknownPlugin(query=True, list=True) or ()), *filter(None, of_none)}
        said = []
        files = {}
        for node in EnvUtils.list_reference_nodes(top_level=False):
            path = cmds.referenceQuery(node, filename=True, withoutCopyNumber=True)
            files[path] = cls._stamp(path)
            if not cmds.referenceQuery(node, isLoaded=True):
                why = "is not loaded in it" if files[path] else "is not there"
                said.append(f"Left out: {path}, which it references, {why}.")
        dropped = MaSaving.drop_unknown()
        if dropped and lacking:
            dropped.append(f"To have them, load {', '.join(sorted(lacking))} and read the file again.")
        said += dropped
        step(3, "Writing")
        part = ptk.ScriptRunner.part_path(out)
        cmds.file(part, exportAll=True, type="mayaAscii", force=True, preserveReferences=False)
        ptk.FileUtils.write_json(out + cls.NOTE, {"files": files, "lacking": sorted(lacking)})
        ptk.FileUtils.replace_file(part, out)
        return said
