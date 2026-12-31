# !/usr/bin/python
# coding=utf-8
"""What is sent of the open scene, as the ``.ma`` another application reads with no Maya.

Maya writes its own file of it, and the reader (``ptk.MaReading``) finds in it whatever the
scene says. :class:`MaSaving` adds the little the file does not: the scene it was taken from,
what came along only because something sent reads it, the time slider, and, worked out here,
what only Maya can work out (``MaSettling``). The scene is left as it is.
"""

import contextlib
import os
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set

import pythontk as ptk

try:
    import maya.cmds as cmds
except Exception:  # read without Maya (the registry, docs tooling, mock tests)
    cmds = None

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.env_utils._env_utils import EnvUtils
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.node_utils.data_nodes import DataNodes


class _MaSavingInternal:
    """What Maya writes, and what of it was asked for."""

    #: Node types that read every render node, or every IK solver, and so make none
    #: of them used: the scene's lists, partitions and links, and the editors' records.
    LISTS = frozenset(
        {
            "defaultShaderList",
            "defaultTextureList",
            "defaultRenderUtilityList",
            "materialInfo",
            "partition",
            "lightLinker",
            "nodeGraphEditorInfo",
            "hyperLayout",
            "ikSystem",
        }
    )

    #: What Maya calls a node whose plug-in it lacks.
    UNKNOWN = ("unknown", "unknownDag", "unknownTransform")

    @staticmethod
    @contextlib.contextmanager
    def beside() -> Iterator[None]:
        """Write something beside the scene: the selection comes back as it was, nothing is
        there to undo, and the scene is as saved as it was."""
        selection = cmds.ls(selection=True, long=True) or []
        modified = cmds.file(query=True, modified=True)
        with CoreUtils.undo_disabled():
            try:
                yield
            finally:
                if selection:  # a set as itself, not its members
                    cmds.select(selection, replace=True, noExpand=True)
                else:
                    cmds.select(clear=True)
                cmds.file(modified=modified)

    @classmethod
    def _export(cls, objects: Sequence[str], path: str) -> List[str]:
        """Maya's own file of *objects*, and of what serves them alone, at *path*; returns
        what it left out, a sentence each.

        Written as scratch (``FbxUtils.scratch_export``): no export, so the session's
        export hook publishes nothing into the scene."""
        with cls.beside(), FbxUtils.scratch_export():
            cmds.select(list(objects), replace=True, noExpand=True)
            serving = cls.serving(objects)
            if serving:
                cmds.select(serving, add=True, noExpand=True)
            return cls.write_selection(path)

    @classmethod
    def write_selection(cls, path: str) -> List[str]:
        """Write the selection to the ``.ma`` at *path*; returns what was left out, a
        sentence each (:meth:`_as_text`)."""
        return cls._as_text(path, CoreUtils.export_selected)

    @classmethod
    def write_scene(cls, path: str) -> List[str]:
        """:meth:`write_selection` of the whole scene, its references kept."""
        return cls._as_text(
            path,
            lambda to, kind: cmds.file(
                to, force=True, type=kind, exportAll=True, preserveReferences=True
            ),
        )

    @classmethod
    def _as_text(cls, path: str, export: Callable[[str, str], Any]) -> List[str]:
        """Have *export* ``(path, file type)`` write the ``.ma`` at *path*; returns what was
        left out, a sentence each.

        A scene opened from a ``.mb`` that holds a missing plug-in's data, Maya writes as a
        ``.mb`` alone: another Maya, with no window, then saves that without it
        (:meth:`MaSaving.rewrite`)."""
        try:
            export(path, "mayaAscii")
            return []
        except RuntimeError:
            if not cmds.ls(type=cls.UNKNOWN):
                raise
        with ptk.TempArtifacts.scoped("mtk_ma_saving") as store:
            binary = store.path(".mb")
            export(binary, "mayaBinary")
            return cls._elsewhere(binary, path)

    @classmethod
    def _elsewhere(cls, binary: str, path: str) -> List[str]:
        """:meth:`MaSaving.rewrite` in a Maya of its own; returns what it warned of."""
        return cls._apart(MaSaving.rewrite, binary, path, artifact=path).warnings

    @staticmethod
    def _apart(
        work: Callable[..., List[str]], *args: Any, artifact: str, env: Optional[Mapping[str, str]] = None, **run: Any
    ) -> "ptk.ScriptRunResult":
        """Have *work*, a class method that writes *artifact* and returns what it left out,
        done with *args* in a Maya of its own with no window: the run, its warnings what was
        returned. That Maya starts with this one's environment and *env* over it; *run* is
        ``ptk.ScriptRunner.run_script_to_artifact``'s."""
        name = work.__self__.__name__
        script = "\n".join(
            (
                "import sys",
                f"sys.path[:0] = {ptk.HandoffBridge.import_roots('mayatk', 'pythontk')!r}",
                "import maya.standalone",
                "maya.standalone.initialize(name='python')",
                "import pythontk as ptk",
                f"from {work.__module__} import {name}",
                "def main():",
                f"    for said in {name}.{work.__name__}(*{args!r}):",
                "        print(ptk.ScriptRunResult.WARNING + ' ' + said, flush=True)",
                "ptk.ProcessExit.run(main)",
            )
        )
        run.setdefault("timeout", None)
        env = {**os.environ, **EnvUtils.HEADLESS_ENV, **(env or {})}
        return ptk.ScriptRunner.run_script_to_artifact(
            EnvUtils.python_executable(), script, artifact=artifact, env=env, **run
        )

    @classmethod
    def serving(cls, objects: Sequence[str]) -> List[str]:
        """The nodes outside the DAG that serve only *objects* and what they
        hold: a set of them, a control's tag and the tags it hangs under, and
        what serves those alone (an empty set in a group of them).

        A selection export writes what feeds the selection, never what reads
        it, so a copy without these came home with its controls untagged and
        out of their sets (and the next send took a control for content). A
        node that also reads or feeds something else is not theirs; Maya's
        default nodes and the scene's lists (:attr:`LISTS`) do not count, and shading
        groups are the export's to carry.
        """
        roots = cmds.ls(list(objects), long=True) or []
        inside = set(roots) | set(cmds.listRelatives(roots, allDescendents=True, fullPath=True) or [])
        if not inside:
            return []
        common = set(cmds.ls(defaultNodes=True) or [])

        def ignored(node: str) -> bool:
            return node in common or cmds.nodeType(node) in cls.LISTS

        def outside_the_dag(nodes) -> Set[str]:
            return {
                n
                for n in cmds.ls(list(nodes), long=True) or []
                if n not in inside
                and n not in found
                and not ignored(n)
                and not cmds.ls(n, dagObjects=True)
                and cmds.nodeType(n) != "shadingEngine"
            }

        # What reads them outside the DAG, and every node beside that: what
        # feeds the sent nodes is the export's already.
        found: Set[str] = set()
        frontier = outside_the_dag(cmds.listConnections(list(inside), source=False, destination=True) or [])
        while frontier:
            found |= frontier
            frontier = outside_the_dag(cmds.listConnections(list(frontier)) or [])
        near = {n: set(cmds.ls(cmds.listConnections(n) or [], long=True) or []) - {n} for n in found}
        going = True
        while going:  # only what touches nothing but them and each other
            going = False
            for node in sorted(found):
                if any(n not in inside and n not in found and not ignored(n) for n in near[node]):
                    found.discard(node)
                    going = True
        return sorted(found)

    @staticmethod
    def _unsent(text: "ptk.MaText", sent: Set[str]) -> List[str]:
        """The topmost nodes of *text* that are none of *sent* (long names), nor under one of
        them, nor above one."""
        above = {"|".join(path.split("|")[:depth]) for path in sent for depth in range(2, path.count("|") + 1)}
        out: List[str] = []
        going = [(f"|{text.nodes[uid].name}", text.nodes[uid]) for uid in reversed(text.roots) if not text.nodes[uid].shared]
        while going:
            path, node = going.pop()
            if path in sent or not text.is_a(node, "transform"):
                continue
            if path not in above:
                out.append(path)
                continue
            kids = (text.nodes[uid] for uid in reversed(node.children))
            going += [(f"{path}|{kid.name}", kid) for kid in kids]
        return out


class MaSaving(_MaSavingInternal):
    """Writes objects of the open scene as a ``.ma`` whole without Maya.

    Example:
        >>> MaSaving.save(["|character"], "O:/character.ma")
    """

    @classmethod
    def save(
        cls,
        objects: Sequence[str],
        path: str,
        *,
        animation: bool = True,
    ) -> List[str]:
        """Write *objects*, with all below them, to the ``.ma`` at *path*.

        Parameters:
            objects: What is sent. What it reads of the scene comes along, named as not sent.
            path: The file.
            animation: Its motion travels too, over the scene's own range; else it is a still.

        Returns:
            What could not be given whole, a sentence each.
        """
        from mayatk import MaSettling

        said = ptk.HandoffManifest
        DataNodes.flush_owners()
        carriers = [node for node in (DataNodes.get_internal_node(create=False), *DataNodes.get_export_nodes()) if node]
        sent = cmds.ls([*objects, *carriers], long=True) or []
        left = cls._export(sent, path)
        text = ptk.MaText.load(path)
        clock = EnvUtils.scene_settings()
        ptk.MaLanding(text, {}).clock(clock)
        text.file_info[ptk.MaEval.UP] = cmds.upAxis(query=True, axis=True)
        sections: Dict[str, Any] = {said.SOURCE: {"path": DataNodes.scene_path() or "", "unsent": cls._unsent(text, set(sent))}}
        text.write(path)
        said.build(**sections).write(path)
        settling = MaSettling(text, (clock["anim_start"], clock["anim_end"]) if animation else (clock["frame_current"],) * 2)
        if settling.waits:
            settling.settle()
            text.write(path)
            said.build(**sections).write(path)
        return [*left, *settling.notices]

    @classmethod
    def rewrite(cls, binary: str, path: str) -> List[str]:
        """Open the ``.mb`` at *binary* here, replacing what this Maya holds, and save it as
        the ``.ma`` at *path*, without the nodes of each plug-in this Maya lacks, which it
        would refuse to write as text. For a Maya of the caller's own, never a person's.

        Returns:
            What was left out, a sentence each.
        """
        try:
            cmds.file(binary, open=True, force=True, ignoreVersion=True)
        except RuntimeError:  # raised for a scene that loaded with errors too
            if not cmds.ls(assemblies=True):
                raise
        said = cls.drop_unknown()
        part = ptk.ScriptRunner.part_path(path)
        cmds.file(rename=part)
        cmds.file(save=True, type="mayaAscii", force=True)
        ptk.FileUtils.replace_file(part, path)
        return said

    @classmethod
    def drop_unknown(cls, nodes: Optional[Sequence[str]] = None) -> List[str]:
        """Delete each of *nodes* (default: of the scene) a plug-in this Maya lacks made:
        Maya refuses to save a scene holding one in another format than the file's it came in.

        Returns:
            What was left out, as a sentence; empty where there was none.
        """
        unknown = [] if nodes is not None and not nodes else cmds.ls(*([list(nodes)] if nodes else []), type=cls.UNKNOWN) or []
        for node in unknown:
            if cmds.objExists(node):
                cmds.lockNode(node, lock=False)
                cmds.delete(node)
        more = f" and {len(unknown) - 5} more" if len(unknown) > 5 else ""
        return [f"Left out, of a plug-in this Maya does not have: {', '.join(unknown[:5])}{more}."] if unknown else []


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass
