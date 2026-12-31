# !/usr/bin/python
# coding=utf-8
"""Hierarchy Sync's Maya half: the reference a diff runs against, read from its
file, and every scene operation the Hierarchy Sync panel performs.

The panel is tentacle's shared tool (``slots/tools/hierarchy_sync.py``), one
class for both hosts: it holds a :class:`HierarchySyncSession`
(``mtk.HierarchySyncSession``) and calls only this API; blendertk's
``HierarchySyncSession`` answers the same calls for Blender. What a session
keeps, reports and repairs, and in what order, is pythontk's
(``core_utils/hierarchy_utils/hierarchy_sync_session.py``), over
:class:`MayaHierarchySyncHost`. In Maya nothing of the reference is held in the
scene: a diff reads the file's objects as data
(:class:`~mayatk.env_utils._reference_file.ReferenceFile`), and a pull imports what was
asked for, and what that is worked out from, into a temporary namespace
(:class:`~mayatk.env_utils.namespace_sandbox.NamespaceSandbox`), takes what was
asked for and removes the rest in the same step. A tree node is named by its DAG
path (a string).
"""

import contextlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import maya.cmds as cmds
except Exception:
    cmds = None
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.env_utils._borrowed_nodes import BorrowedNodes
from mayatk.env_utils._env_utils import EnvUtils
from mayatk.env_utils._reference_file import ReferenceFile, ReferenceNode
from mayatk.env_utils._scene_text import SceneText
from mayatk.env_utils.namespace_sandbox import NamespaceSandbox
from mayatk.env_utils.hierarchy_sync._hierarchy_sync import (
    HierarchySync,
    MayaObjectMatcher,
    ObjectSwapper,
)


class MayaHierarchySyncHost(ptk.LoggingMixin):
    """What a Hierarchy Sync session asks of Maya
    (:class:`pythontk.HierarchySyncHost`). A reference is a file read as data, its
    objects without Maya's default cameras."""

    def loggers(self) -> list:
        return [
            self.logger,
            HierarchySync.logger,
            ObjectSwapper.logger,
            MayaObjectMatcher.logger,
            NamespaceSandbox.logger,
            BorrowedNodes.logger,
            SceneText.logger,
        ]

    # ------------------------------------------------------------------ reference
    def load_reference(
        self, path: str, progress: Optional[Callable[..., Optional[bool]]] = None
    ) -> Optional[ReferenceFile]:
        """Read the file at *path* as text: the scene and its undo history stay as they are.
        What only Maya reads (a ``.mb``, an ``.fbx``, a ``.ma`` with references of its own) is
        written as text first by a Maya with no window (:class:`SceneText`)."""
        try:
            reference = ReferenceFile(path, progress)
        except Exception as e:
            self.logger.error(f"Could not read the reference: {e}")
            return None
        nodes = reference.nodes
        if not nodes:
            self.logger.error("The reference has no objects")
            return None
        reference.nodes = [node for node in nodes if not self._is_default_camera(node)]
        self.logger.result(
            f"Read {len(nodes)} objects from the reference "
            f"({len(nodes) - len(reference.nodes)} default cameras excluded)"
        )
        return reference

    def reference_nodes(self, reference: ReferenceFile) -> List[ReferenceNode]:
        """Its objects; none once a file that it references has changed."""
        return reference.nodes if reference.stands() else []

    def release_reference(self, reference: Optional[ReferenceFile]) -> None:
        """Nothing: none of it is in the scene."""

    @staticmethod
    def _is_default_camera(transform) -> bool:
        """Whether *transform* is one of Maya's default cameras."""
        try:
            node_name = str(transform).split("|")[-1]
            return HierarchySync.is_default_maya_camera(node_name, transform)
        except Exception:
            return False

    def scene_nodes(self, reference: Optional[ReferenceFile]) -> List[str]:
        """The scene's transforms the panel's tree shows, an instanced one by each of
        its paths, Maya's default cameras and a camera's image planes left out."""
        if cmds is None:
            return []
        transforms = cmds.ls(type="transform", long=True, allPaths=True) or []
        nodes = [
            node
            for node in transforms
            if "->" not in node and not self._is_default_camera(node)
        ]
        self.logger.debug(
            f"Current scene: {len(nodes)} transforms "
            f"({len(transforms) - len(nodes)} left out)"
        )
        return nodes

    # ------------------------------------------------------------------ analysis
    def compare(
        self,
        reference: ReferenceFile,
        fuzzy_matching: bool,
        dry_run: bool,
        **filters: bool,
    ) -> Tuple[HierarchySync, Dict[str, Any]]:
        """Diff the whole scene against the reference's objects."""
        engine = HierarchySync(fuzzy_matching=fuzzy_matching, dry_run=dry_run)
        return engine, engine.analyze_hierarchies(
            current_tree_root="SCENE_WIDE_MODE", reference_objects=reference.nodes, **filters
        )

    # ------------------------------------------------------------------ edits
    def one_undo(self, name: str, edit: Callable[[], Any]) -> Any:
        """Run *edit* in one undo chunk (Maya drops an empty one)."""
        with CoreUtils.undo_chunk(name):
            return edit()

    def pull(
        self,
        reference: ReferenceFile,
        targets: List[str],
        path: str,
        fuzzy_matching: bool,
        dry_run: bool,
        pull_children: bool,
        pull_mode: str,
    ) -> Tuple[List[str], Dict[str, str]]:
        """Import the targets, and what they are worked out from, out of *reference* into a
        namespace of their own, move them out of it and remove the rest, whatever came of
        it (:class:`ObjectSwapper`): one undo step. A dry pull imports nothing, but a
        merge's, to be weighed, which clears the undo history."""
        self._log_ask(targets, path, pull_mode, fuzzy_matching, dry_run)
        swapper = ObjectSwapper(
            dry_run=dry_run,
            fuzzy_matching=fuzzy_matching,
            pull_mode=pull_mode,
            pull_children=pull_children,
        )

        def edit() -> bool:
            return swapper.pull_objects_from_scene(targets, reference)

        if not dry_run:
            if self.one_undo("Hierarchy Sync: Pull Objects", edit):
                with contextlib.suppress(RuntimeError):  # the pull is done, drawn or not
                    cmds.refresh()
        else:
            modified = cmds.file(query=True, modified=True)
            with CoreUtils.undo_disabled():
                try:
                    edit()
                finally:
                    cmds.file(modified=modified)

        left = dict(swapper.left)
        if not dry_run:
            # After the cleanup: what went with the import was not pulled.
            parts = {p: u for some in swapper.pulled.values() for p, u in some.items()}
            there = cmds.ls(list(parts.values()), long=True) if parts else []
            there = set(cmds.ls(there, uuid=True)) if there else ()
            gone = [place for place, uuid in parts.items() if uuid not in there]
            left.update(dict.fromkeys(gone, "not in the scene after the pull"))
        return (
            [root.lstrip("|") for root in swapper.pulled if root not in left],
            {
                HierarchySync.clean_hierarchy_path(p).lstrip("|"): why
                for p, why in left.items()
            },
        )

    def _log_ask(
        self,
        targets: List[str],
        reference_path: str,
        pull_mode: str,
        fuzzy_matching: bool,
        dry_run: bool,
    ) -> None:
        """Log a pull's settings and the nodes it asks for."""
        self.logger.log_divider()
        self.log_table(
            data=[
                ["Source", Path(reference_path).name],
                ["Requested", f"{len(targets)} objects"],
                ["Pull Mode", pull_mode],
                ["Fuzzy Matching", "Enabled" if fuzzy_matching else "Disabled"],
                ["Dry Run", "Yes" if dry_run else "No"],
            ],
            headers=["Setting", "Value"],
            title="PULL OPERATION",
        )
        shown = list(targets[:10])
        if len(targets) > 10:
            shown.append(f"... and {len(targets) - 10} more")
        self.logger.log_box("REQUESTED OBJECTS", shown)
        self.logger.log_divider()


class HierarchySyncSession(ptk.HierarchySyncSessionBase):
    """The reference held for a diff, the last analysis, and the scene calls
    the Hierarchy Sync panel makes.

    :class:`pythontk.HierarchySyncSessionBase` bound to
    :class:`MayaHierarchySyncHost`; what it adds is the tree's own reads and
    edits of the Maya scene.
    """

    HOST = MayaHierarchySyncHost()

    #: Globs the current scene's Open Scene dialog offers: Maya's own scene
    #: formats plus FBX, which Maya opens as a scene. The reference browser is
    #: a different contract: :meth:`reference_formats`.
    SCENE_FILE_TYPES = (*EnvUtils.SCENE_FILE_TYPES, "*.fbx")

    # ------------------------------------------------------------------ the scene
    @staticmethod
    def hierarchy_structure(nodes) -> Tuple[Dict[str, dict], List[str]]:
        """The tree a panel draws from *nodes*.

        Returns:
            ``({key: info}, root keys)``: each key is the node's DAG long path, in
            the scene or in the reference's file; ``info`` holds ``object`` (the
            node, what a tree item carries), ``short_name`` (its name, namespace
            kept), ``display_name`` (its name without the namespace), ``node_name``
            (what ``NodeIcons`` resolves it by), ``type`` and ``parent`` (the
            parent's key, or ``None``).
        """
        items: Dict[str, dict] = {}
        roots: List[str] = []
        if cmds is None:
            return items, roots
        for node in nodes:
            try:
                of_file = isinstance(node, ReferenceNode)
                key = node if of_file else cmds.ls(str(node), long=True)[0]
                parent, _, name = key.rpartition("|")
                items[key] = {
                    "object": node,
                    "short_name": name,
                    "display_name": name.split(":")[-1],
                    "node_name": key,
                    "type": node.type if of_file else cmds.nodeType(key),
                    "parent": parent or None,
                }
                if not parent:
                    roots.append(key)
            except Exception:
                continue
        return items, roots

    @staticmethod
    def clean_path(path: str) -> str:
        """*path* as the diff compares it: each component's namespace dropped."""
        return HierarchySync.clean_hierarchy_path(path)

    @staticmethod
    def node_path(node) -> str:
        """The name a pull or a selection takes *node* by: its DAG path."""
        return str(node) if node else ""

    @staticmethod
    def node_name(node) -> str:
        """*node*'s name: its DAG path's leaf, namespace dropped."""
        return str(node).split("|")[-1].split(":")[-1] if node else ""

    @staticmethod
    def node_alive(node) -> bool:
        """Whether *node* (a tree item's node) names a node in the scene."""
        if cmds is None or not isinstance(node, str) or not node:
            return False
        try:
            return bool(cmds.objExists(node))
        except Exception:
            return False

    def rename_nodes(self, pairs: Sequence[Tuple[Any, str]]) -> List[Optional[str]]:
        """Rename each ``(node, new_name)`` pair, as one undo chunk.

        Deepest first, so a parent's rename never stales the path a child is
        held by. A dead node, an empty name or the name it already has is
        skipped; a failure is logged.

        Returns:
            Per pair, in order: the renamed node (its new DAG path), or
            ``None`` when it was not renamed.
        """
        results: List[Optional[str]] = [None] * len(pairs)
        order = sorted(
            range(len(pairs)),
            key=lambda i: self.node_path(pairs[i][0]).count("|"),
            reverse=True,
        )
        with CoreUtils.undo_chunk("Hierarchy Sync: Rename"):
            for i in order:
                node, new_name = pairs[i]
                if not new_name or not self.node_alive(node):
                    continue
                old_name = self.node_name(node)
                if new_name == old_name:
                    continue
                try:
                    new_path = cmds.rename(node, new_name)
                except Exception as e:
                    self.logger.error(f"Failed to rename '{node}': {e}")
                    continue
                self.logger.info(f"Renamed '{old_name}' → '{self.node_name(new_path)}'")
                results[i] = new_path
        return results

    def reparent_nodes(self, moves: Sequence[Tuple[Any, Any]]) -> int:
        """Reparent each ``(node, parent)`` move (``parent=None``: to the
        world), as one undo chunk.

        Moves are resolved by UUID up front, since moving one node stales the
        DAG path of any other moved node beneath it. A move already in place
        (a same-parent reorder) is skipped; a node with animation is warned
        about (its motion may change), not refused; a locked stub is unlocked
        for the move and locked again.

        Returns:
            How many moves were attempted (a failed one is logged).
        """
        if cmds is None:
            return 0
        pending = []  # (node uuid, parent uuid or None for the world, label)
        for node, parent in moves:
            if not self.node_alive(node):
                continue
            node_uuid = (cmds.ls(node, uuid=True) or [None])[0]
            if not node_uuid:
                continue
            cur_parent = (
                cmds.listRelatives(node, parent=True, fullPath=True) or [None]
            )[0]
            if parent is None:
                if cur_parent is not None:
                    pending.append((node_uuid, None, node))
                continue
            if not self.node_alive(parent):
                self.logger.warning("Drop target has no scene node — reparent skipped.")
                continue
            if (
                cur_parent is not None
                and cur_parent == (cmds.ls(parent, long=True) or [None])[0]
            ):
                continue
            parent_uuid = (cmds.ls(parent, uuid=True) or [None])[0]
            pending.append((node_uuid, parent_uuid, node))
        if not pending:
            return 0

        with CoreUtils.undo_chunk("Drag Reparent"):
            for node_uuid, parent_uuid, label in pending:
                node = (cmds.ls(node_uuid, long=True) or [None])[0]
                if not node:
                    continue
                try:
                    if HierarchySync._has_animation_data(node):
                        self.logger.warning(
                            f"'{node.split('|')[-1]}' has animation — its "
                            "motion may change under the new parent."
                        )
                    HierarchySync._unlock_if_stub(node)
                    if parent_uuid is None:
                        new_path = (cmds.parent(node, world=True) or [node])[0]
                        self.logger.info(f"Reparented '{label}' to world")
                    else:
                        parent = (cmds.ls(parent_uuid, long=True) or [None])[0]
                        if not parent:
                            continue
                        new_path = (cmds.parent(node, parent) or [node])[0]
                        self.logger.info(
                            f"Reparented '{label}' under '{parent.split('|')[-1]}'"
                        )
                    HierarchySync._relock_if_stub(new_path)
                except Exception as e:
                    self.logger.error(f"Reparent failed for '{label}': {e}")
        return len(pending)

    def delete_nodes(self, nodes: Sequence[Any]) -> List[str]:
        """Delete *nodes* (and so their subtrees), as one undo chunk.

        Deepest first; a locked stub is unlocked so it cannot fail the batch.

        Returns:
            The deleted nodes. Raises what the delete raises.
        """
        live = [n for n in nodes if self.node_alive(n)]
        if not live:
            return []

        def _depth(node):
            try:
                return len((cmds.ls(node, long=True) or [node])[0].split("|"))
            except Exception:
                return 0

        live.sort(key=_depth, reverse=True)
        with CoreUtils.undo_chunk("Delete Selected Objects"):
            for node in live:
                HierarchySync._unlock_if_stub(node)
            cmds.delete(live)
        return live

    @staticmethod
    def select_nodes(nodes: Sequence[Any]) -> int:
        """Select *nodes* in the scene (an ambiguous name is skipped).

        Returns:
            How many were selected.
        """
        return HierarchySync.select_objects_in_maya([str(n) for n in nodes if n])

    @staticmethod
    def scene_path() -> str:
        """The open scene's file, or ``""`` (unsaved, or no Maya)."""
        if cmds is None:
            return ""
        return cmds.file(q=True, sceneName=True) or ""

    @staticmethod
    def workspace() -> str:
        """The current project's root, or ``""``."""
        if cmds is None:
            return ""
        try:
            return EnvUtils.get_env_info("workspace") or ""
        except Exception:
            return ""

    @staticmethod
    def recent_scenes() -> List[str]:
        """The recently opened scenes, most recent first."""
        if cmds is None:
            return []
        return EnvUtils.get_recent_files() or []

    @staticmethod
    def open_scene(path: str) -> None:
        """Open *path* as the current scene (unsaved changes discarded, as
        Maya's own Open does when forced). Raises ``RuntimeError`` on failure."""
        cmds.file(path, open=True, force=True)

    @staticmethod
    def reference_formats() -> List[str]:
        """The extensions a reference may have."""
        return list(SceneText.FORMATS)


# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    ...

# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------
