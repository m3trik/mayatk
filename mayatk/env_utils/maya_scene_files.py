# !/usr/bin/python
# coding=utf-8
"""MayaSceneFiles -- the ``maya`` operation host: calls in a mayapy the tooling starts.

mayatk's runner for ``python -m pythontk ops`` and every other front end of
``ptk.OperationCatalog``: an operation declared with ``host="maya"`` (see
``mayatk/operations.py``) runs in a NEW mayapy per call, or, for a front end
that lives long (the MCP server), in the one mayapy ``ptk.SessionOperationHost``
keeps for its session; never in a Maya a person has open (the workspace's
session-safety rule, held by construction).
:meth:`MayaSceneFiles.operation_host` is the ``ptk.BatchOperationHost``
registered under the ``pythontk.operation_hosts`` entry points; the class
itself is the ``ptk.SceneFiles`` that runner builds inside mayapy: it starts
Maya's standalone session, opens the request's scene and saves it when a
finished live run changed it. Blender's twin is blendertk's
``BlenderSceneFiles``.

``MayaWindowSceneFiles`` is the same runner in a whole Maya, window and all, for
what a mayapy does not do: a viewport, a window's tests, a recording, and Arnold,
whose license in Maya covers a render there and marks one made in a mayapy with
its name. It is hidden unless someone asks to see it.
"""

import sys
from typing import Callable, List, Mapping, Optional, Sequence

import pythontk as ptk


class MayaSceneFiles:
    """A batch run's scene, inside a fresh mayapy (see the module docstring).

    Constructing one starts Maya's standalone session, so it is built only in
    the runner's own mayapy, never in a Maya session. It opens a scratch
    project: mayapy opens the one the user's preferences name, and a write by a
    relative name would land there. A Qt application that holds widgets is made
    first, so a panel can open in it unseen (``uitk.testing.PanelStage``): Maya's
    own, made as the session starts, holds none.
    """

    #: The program's name in a machine's settings (``ptk.RemoteWorkspace.hosts``).
    PROGRAM = "maya"

    #: How a Maya is found: ``$MAYA_EXE``, ``$MAYA_LOCATION``, ``PATH``, then every OS's
    #: install layout, the newest version first. On Linux ``bin/maya`` is the launcher
    #: script ``maya.bin`` runs behind.
    APP = ptk.AppSpec(
        name="Maya",
        env_vars=("MAYA_EXE",),
        location_env_vars=(("MAYA_LOCATION", ("bin", "maya{exe}")),),
        app_names=("maya",),
        scan_globs=(
            r"{program_files}\Autodesk\Maya*\bin\maya.exe",
            "/usr/autodesk/maya*/bin/maya",
            "/Applications/Autodesk/maya*/Maya.app/Contents/bin/maya",
        ),
    )

    def __init__(self):
        import maya.standalone
        from uitk import OffscreenApp

        from mayatk.env_utils._scratch_project import ScratchProject

        OffscreenApp.ensure()
        maya.standalone.initialize(name="python")

        root = ptk.TempArtifacts("maya_workspace", policy="session").dir_path()
        ptk.Workspace.create(root)
        ScratchProject.open(root)

    @classmethod
    def find_mayapy(cls) -> Optional[str]:
        """The mayapy beside the Maya found (:attr:`APP`), or ``None`` when none is installed."""
        maya = cls.APP.resolve()
        return ptk.AppLauncher.companion_python(maya) if maya else None

    @classmethod
    def operation_host(
        cls,
        app: Optional[str] = None,
        timeout: Optional[float] = 600.0,
        env: Optional[Mapping[str, str]] = None,
        on_output: Optional[Callable[[str], None]] = None,
    ) -> "ptk.BatchOperationHost":
        """The ``maya`` runner: a fresh mayapy per call (``pythontk.operation_hosts``).

        Parameters:
            app: The mayapy to run (default: :meth:`find_mayapy`'s, looked for per call).
            timeout: Seconds a run may take.
            env: Its environment (default: this process's).
            on_output: Called with what it prints, as it comes.
        """
        return ptk.BatchOperationHost(
            app or cls.find_mayapy,
            timeout=timeout,
            env=env,
            on_output=on_output,
            scene_files="mayatk:MayaSceneFiles",
            packages=("mayatk", "uitk"),  # its application is uitk's
        )

    @classmethod
    def run_on(
        cls,
        machine: str,
        code: str,
        scene: Optional[str] = None,
        packages: Sequence[str] = (),
        timeout: Optional[float] = 7200.0,
        on_output: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[float, str], None]] = None,
    ) -> "ptk.Outcome":
        """Run *code* in a Maya on another machine, on a scene brought there with its project, and bring back what it
        made: a bake or an export that leaves this machine free.

        Parameters:
            machine: The machine, as this user named it (``ptk.RemoteWorkspace.hosts``).
            code: Python for that Maya, as ``maya.python.exec`` takes it: its last expression is the result. It saves
                the scene itself when the scene is to come back changed.
            scene: The scene file. Default: the open one, which has to be saved, and which is opened again when the
                run changed it (with work done in it meanwhile, or another scene open: said in the outcome's issues).
            packages: Packages *code* imports beyond mayatk, uitk and pythontk.
            timeout: Seconds the run may take.
            on_output: Called with each line it prints.
            on_progress: Called with ``(fraction, message)``.

        Raises:
            RuntimeError: The open scene has unsaved changes, or was never saved.
        """
        own = scene is None
        if own:
            import maya.cmds as cmds

            scene = cmds.file(query=True, sceneName=True)
            if not scene or cmds.file(query=True, modified=True):
                raise RuntimeError("save the scene first: the other machine works on its file")
        runner = cls.operation_host(timeout=timeout)
        with ptk.RemoteWorkspace.named(machine) as remote:
            there = ptk.RemoteOperationHost(runner, remote, cls.PROGRAM, packages=packages, on_output=on_output)
            outcome = ptk.PythonConsole.run_in(there, code, [scene], "maya", on_progress=on_progress)
        if own and any(ptk.FileUtils.is_same_file(change.target, scene) for change in outcome.changes):
            now = cmds.file(query=True, sceneName=True)  # a run takes minutes or hours: work may have gone on here
            if now and ptk.FileUtils.is_same_file(now, scene) and not cmds.file(query=True, modified=True):
                cmds.file(scene, open=True, force=True)
            else:
                text = "the run changed this scene's file; it was not opened again over the work done here since"
                outcome.issues.append(ptk.Issue("scene.not_reopened", text, severity="warning", location=scene))
        return outcome

    def moved(self, pairs: Sequence[Sequence[str]]) -> None:
        """Have a scene brought from another machine find its files: each folder it names, and where that is here
        (Maya's own directory mapping)."""
        import maya.cmds as cmds

        cmds.dirmap(enable=True)
        for there, here in pairs:
            cmds.dirmap(mapDirectory=(there, here))

    def open(self, paths: Sequence[str]) -> None:
        """Open the one scene *paths* names (Maya holds one scene at a time).

        Raises:
            ValueError: More than one scene was asked for.
        """
        import maya.cmds as cmds

        if len(paths) > 1:
            raise ValueError(f"Maya opens one scene per run; the request names {len(paths)}")
        for path in paths:
            cmds.file(path, open=True, force=True)

    def modified(self) -> List[str]:
        """The open scene, when it has unsaved changes."""
        import maya.cmds as cmds

        name = cmds.file(query=True, sceneName=True)
        return [name] if name and cmds.file(query=True, modified=True) else []

    def unsaved(self) -> bool:
        """Whether the open scene (an untitled one included) has changes no file has."""
        import maya.cmds as cmds

        return bool(cmds.file(query=True, modified=True))

    def save(self, paths: Sequence[str]) -> None:
        """Save the open scene where it is, in its own format (``.ma`` / ``.mb``)."""
        import maya.cmds as cmds

        if paths:
            cmds.file(save=True, force=True)

    def close(self) -> None:
        """End the standalone session before mayapy exits."""
        import maya.standalone

        maya.standalone.uninitialize()


class _MayaWindowSceneFilesInternal(MayaSceneFiles):
    """Internal helpers for :class:`MayaWindowSceneFiles`: its viewports, and the dialogs nobody is there to answer."""

    #: Seconds a dialog stands before it is dismissed: what opens one may close it itself. A script that answers
    #: dialogs of its own, at its own pace, sets ``float("inf")`` first.
    ASKED_FOR = 3.0
    #: Seconds a viewport is waited for before the script is let in.
    VIEWPORT_TIMEOUT = 60.0

    @classmethod
    def _await_viewport(cls) -> bool:
        """Keep Maya's events going until a viewport shows. Returns whether one does.

        The panes come up as Maya idles, on a loaded machine up to 30 s after it lets a script in, and not while the
        script runs. A layout with no viewport is used as it is, once :attr:`VIEWPORT_TIMEOUT` is up.
        """
        import maya.cmds as cmds
        from uitk.testing import QtWait

        def shows():
            visible = set(cmds.getPanel(visiblePanels=True) or ())
            return visible & set(cmds.getPanel(type="modelPanel") or ())

        if QtWait.reached(shows, timeout_ms=cls.VIEWPORT_TIMEOUT * 1000, poll_ms=50):
            return True
        print("Maya shows no viewport; used as it is.")
        return False

    @classmethod
    def _watch_dialogs(cls):
        """Dismiss each modal dialog that stays, printing what it asked. Returns the timer, to be kept.

        Maya opens some whatever ``file -prompt`` says (a scene's color settings, a plug-in's notice), and a run would
        wait on one until its time was up.
        """
        from qtpy import QtCore, QtWidgets

        seen = {}

        def look():
            dialog = QtWidgets.QApplication.activeModalWidget()
            key = id(dialog) if dialog is not None else None
            ticks = seen.get(key, 0) + 1
            seen.clear()
            if dialog is None:
                return
            seen[key] = ticks
            if ticks * timer.interval() < cls.ASKED_FOR * 1000:
                return
            seen.clear()
            print("Maya asked, with nobody there to answer: %s (dismissed)" % cls._asked(dialog))
            dialog.reject() if isinstance(dialog, QtWidgets.QDialog) else dialog.close()

        timer = QtCore.QTimer()
        timer.setInterval(500)
        timer.timeout.connect(look)
        timer.start()
        return timer

    @staticmethod
    def _asked(dialog) -> str:
        """A dialog's title, its text and its buttons, on one line."""
        from qtpy import QtWidgets

        texts = [label.text() for label in dialog.findChildren(QtWidgets.QLabel)]
        texts += [edit.toPlainText() for edit in dialog.findChildren(QtWidgets.QTextEdit)]
        texts += [edit.toPlainText() for edit in dialog.findChildren(QtWidgets.QPlainTextEdit)]
        buttons = [b.text() for b in dialog.findChildren(QtWidgets.QAbstractButton) if b.text()]
        said = " ".join(" ".join(t.split()) for t in texts if t.strip())
        return "%s: %s [%s]" % (dialog.windowTitle(), said, " | ".join(buttons))


class MayaWindowSceneFiles(_MayaWindowSceneFilesInternal):
    """A batch run's scene, inside a whole Maya started for it (see the module docstring).

    Its window opens where no one sees it (:meth:`operation_host`), and over SSH (``ptk.RemoteOperationHost``) the
    session has no screen: a dialog that stays open is dismissed, and what it asked is printed.
    """

    PROGRAM = "maya_window"

    def __init__(self):
        import maya.cmds as cmds

        from mayatk.env_utils._scratch_project import ScratchProject

        cmds.file(prompt=False)  # nobody is there to answer one
        # Maya sends Python's output to its Script Editor; a runner reads the process's own.
        try:
            sys.stdout = sys.stderr = open(1, "w", encoding="utf-8", buffering=1, closefd=False)
        except OSError:  # started with none
            pass
        self._dialogs = self._watch_dialogs()
        root = ptk.TempArtifacts("maya_workspace", policy="session").dir_path()
        ptk.Workspace.create(root)
        ScratchProject.open(root)
        self._await_viewport()

    @classmethod
    def find_maya(cls) -> Optional[str]:
        """The Maya found (:attr:`APP`), or ``None`` when none is installed."""
        return cls.APP.resolve()

    @classmethod
    def operation_host(
        cls,
        app: Optional[str] = None,
        timeout: Optional[float] = 600.0,
        env: Optional[Mapping[str, str]] = None,
        on_output: Optional[Callable[[str], None]] = None,
        show: bool = False,
    ) -> "ptk.BatchOperationHost":
        """The runner: a whole Maya per call, ended with it.

        Parameters:
            app: The Maya to run (default: :meth:`find_maya`'s, looked for per call).
            timeout: Seconds a run may take.
            env: Its environment (default: this process's).
            on_output: Called with what it prints, as it comes.
            show: Open its window on the person's screen. Without it the window is where no one sees it (Windows:
                a private desktop, ``ptk.AppLauncher.run``) and takes neither their focus nor their input.
        """
        return ptk.BatchOperationHost(
            app or cls.find_maya,
            timeout=timeout,
            env=ptk.AppLauncher.window_environ(env) if show else env,  # a hidden one gets it as it is launched
            on_output=on_output,
            hidden=not show,
            scene_files="mayatk:MayaWindowSceneFiles",
            launch_args=cls._launch_args,
            packages=("mayatk", "uitk"),
        )

    @staticmethod
    def _launch_args(script: str) -> List[str]:
        """Maya's arguments that run *script* once its window is up, and end Maya however the script ends."""

        def mel(text: str) -> str:
            return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')

        run = (
            "try:\n    __import__('runpy').run_path(%r, run_name='__main__')\n"
            "except SystemExit:\n    pass\n"  # how a run ends
            "except BaseException:\n    __import__('traceback').print_exc()\n"
            "finally:\n    __import__('mayatk').MayaWindowSceneFiles._end()\n"
        ) % script.replace("\\", "/")
        # Queued once more, from Python: a MEL command is one undo step until it ends, so in one that ran the script
        # nothing the script did could be undone. (``repr``: MEL takes no line break in a string.)
        queue = "__import__('maya.utils').utils.executeDeferred(%r)" % run
        return ["-command", "evalDeferred -lowestPriority " + mel("python(%s)" % mel(queue))]

    def close(self) -> None:
        """Nothing to release: :meth:`_end` follows."""

    @staticmethod
    def _end() -> None:
        """End this process at once: a Maya that quits waits on its plug-ins, and one never came back from it.

        ``hard_exit`` is the one way out every instance shares; a kill of its own followed by ``os._exit`` races it.
        """
        ptk.ProcessExit.hard_exit(0)
