# !/usr/bin/python
# coding=utf-8
"""ScratchProject -- the project a Maya the tooling launched works in.

``MayaSceneFiles`` (and ``MayaWindowSceneFiles``) has the Maya it launches run this file by its path, before
anything else reaches it: that Maya may not have mayatk on its path, so the
module imports nothing but Maya.
"""


class ScratchProject:
    """Opens a scratch project and keeps it out of the person's preferences."""

    #: Maya's own procedure, run before every write of the preferences.
    SYNC = "syncGlobalOptVars"
    #: The preference naming the project the next Maya opens.
    LAST = "lastLocalWS"

    @classmethod
    def open(cls, folder: str) -> None:
        """Make *folder*, a project's root, the current project.

        Opened, not set (``setProject``), which would list it among the
        person's recent projects.
        """
        import maya.cmds as cmds

        cls.keep_last()
        cmds.workspace(folder, openWorkspace=True)

    @classmethod
    def keep_last(cls) -> None:
        """Have this session save the last project it started with, not its own.

        :data:`SYNC` records the current project as :data:`LAST` each time the
        preferences are saved, a clean exit included, and the person's next
        Maya opened the scratch folder. It has no hook, so its own text is read
        under another name and the preference put back after it, also where it
        fails (in a Maya with no window, once it has written this one).

        Raises:
            RuntimeError: This Maya has no :data:`SYNC` script to read.
        """
        import maya.cmds as cmds
        import maya.mel as mel

        own = f"mtk_{cls.SYNC}"
        if mel.eval(f'exists "{own}"'):
            return
        path = mel.eval(f'whatIs "{cls.SYNC}"').partition("found in: ")[2]
        if not path:
            raise RuntimeError(f"no {cls.SYNC} script: the last project would be lost")
        with open(path, encoding="utf-8", errors="replace") as script:
            mel.eval(script.read().replace(cls.SYNC, own))

        back = f"optionVar -remove {cls.LAST}"
        if cmds.optionVar(exists=cls.LAST):
            last = cmds.encodeString(cmds.optionVar(query=cls.LAST))
            back = f'optionVar -category "Files/Projects" -sv {cls.LAST} "{last}"'
        fails = f'if ($failed) error "{cls.SYNC} failed"'
        mel.eval(
            f"global proc {cls.SYNC}() "
            f"{{ int $failed = catch(`{own}`); {back}; {fails}; }}"
        )
