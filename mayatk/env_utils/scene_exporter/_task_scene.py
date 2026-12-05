# !/usr/bin/python
# coding=utf-8
"""Scene-level export tasks: the workspace and working unit, the export-set
filters, name hygiene and the sheared-chain flatten (with the shear scan its
paired check shares).
"""

import os
import math
import logging
from typing import Any, Optional, Dict, List, Tuple

try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:  # the surface must import without Maya (registry, docs tooling)
    cmds = mel = None
import pythontk as ptk

# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.diagnostics.scene_diag import SceneDiagnostics
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.anim_utils.world_fit_bake import WorldFitBake
from mayatk.env_utils._env_utils import EnvUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.env_utils.scene_exporter._task_data import _TaskDataMixin


class _SceneTasksMixin(_TaskDataMixin):
    """Scene-level export tasks: the workspace and working unit, the export-set
    filters, name hygiene and the sheared-chain flatten (with the shear scan its paired check shares)."""

    def set_workspace(self, enable=True):
        """Switch to the workspace matching the scene path, and align the
        process working directory with it, for the export write.

        Two staged mutations, one purpose \u2014 make write-time path resolution
        match Maya's:

        - **Workspace**: how Maya (and the checks) resolve project-relative
          texture paths.
        - **Process CWD**: how the fbxmaya plugin locates those textures when
          it WRITES \u2014 plain OS resolution against the working directory; the
          workspace is never consulted (probe-proven 2026-08-04: with a
          correct workspace and a foreign CWD the plugin silently drops every
          relative texture from the embed \u2014 "The following texture(s) will
          not be embedded" \u2014 while with a foreign workspace and the CWD at
          the project root, embedding succeeds).

        **Staged**: both mutations must still be applied when the FBX is
        written, so the restore rides ``TaskFactory.stage_deferred_restore``
        and the exporter unwinds it after the write.
        """
        original_workspace = cmds.workspace(query=True, rootDirectory=True)

        if enable:
            new_workspace = EnvUtils.find_workspace_using_path()
            # Not a string compare: ``workspace -q -rd`` ends in a slash and
            # the scene-path lookup need not, which read one project as a switch.
            if new_workspace and not ptk.FileUtils.is_same_file(
                new_workspace, original_workspace
            ):
                if self.stage_deferred_restore(
                    "workspace", lambda: self._restore_workspace(original_workspace)
                ):
                    # What the run hands back: a path edit a task KEEPS must
                    # resolve there (see _relativize_texture_paths).
                    self._home_workspace = original_workspace
                cmds.workspace(new_workspace, openWorkspace=True)
                self.logger.debug(
                    f"Changed workspace from {original_workspace} to {new_workspace}"
                )
            elif not new_workspace:
                self.logger.warning(
                    "No workspace.mel found in scene path hierarchy "
                    f"\u2014 using current workspace: {original_workspace}"
                )
            else:
                self.logger.debug("Workspace already matches scene path.")

            # Align the process CWD with the (now) active workspace root \u2014
            # even when the workspace itself needed no switch, the CWD can
            # still be foreign (GUI Maya never chdirs on Set Project).
            ws_root = cmds.workspace(query=True, rootDirectory=True)
            original_cwd = os.getcwd()
            if (
                ws_root
                and os.path.isdir(ws_root)
                and os.path.normcase(os.path.normpath(original_cwd))
                != os.path.normcase(os.path.normpath(ws_root))
            ):
                self.stage_deferred_restore("cwd", lambda: os.chdir(original_cwd))
                os.chdir(ws_root)
                self.logger.debug(
                    "Aligned process working directory with the workspace root "
                    f"for the FBX write: {original_cwd} -> {ws_root}"
                )

        return None

    def _restore_workspace(self, original):
        cmds.workspace(original, openWorkspace=True)
        self.logger.debug(f"Reverted workspace to: {original}")

    def set_linear_unit(self, linear_unit):
        """Set Maya's working linear unit for the export.

        **Staged** -- the restore is deferred past the write, so the tasks,
        checks and write all run in this unit. The delivery is the same size
        in any: Maya's FBX writer converts every length and the records state
        meters. The file's own unit is the FBX preset's Units; on Automatic,
        the plug-in states the unit it last read, an earlier write's (measured
        2026-12-05, FBX 2020.3.6).
        """
        original_linear_unit = cmds.currentUnit(query=True, linear=True)

        if linear_unit and linear_unit != "OFF":
            self.stage_deferred_restore(
                "linear_unit", lambda: self._restore_linear_unit(original_linear_unit)
            )
            cmds.currentUnit(linear=linear_unit)
            self.logger.debug(
                f"Changed linear unit from {original_linear_unit} to {linear_unit}"
            )
        else:
            self.logger.debug(f"Linear unit change skipped (value: {linear_unit})")

        return None

    def _restore_linear_unit(self, original):
        cmds.currentUnit(linear=original)
        self.logger.debug(f"Reverted linear unit to: {original}")

    def conform_shape_names(self):
        """Repair scratch/mangled names in the export set, then conform shapes.

        Delegates to ``SceneDiagnostics.repair_mangled_names``: cleans
        mangled TRANSFORM (and other non-shape) names — accumulated
        ``__uninst_tmp`` tokens, ``__RZTMP`` suffixes, FBXASC escapes,
        underscore runs — then conforms shapes to ``<transform>Shape``.
        Shape-only conforming could never clear ``check_mangled_names``
        (which scans all descendants), leaving the check failing after
        every repair pass.  Permanent scene improvement (deliberately not
        reverted after export).

        The shots follow the rename (:meth:`_repath_shot_members`): a shot
        names its members by path, and a hold shot -- nothing keyed in its
        window -- whose members this repair renamed named no object any more,
        so the export it was repairing names for dropped its take as stale.
        """
        # `or []` — a None/empty export set must stay a no-op; passing None
        # through would repair the WHOLE scene.
        objects = [str(o) for o in (self.objects or [])]
        # Snapshot UUIDs FIRST: a rename invalidates the stored DAG path, and
        # nothing else in the pipeline re-derives it.  Every later cmds call
        # over self.objects — and cmds.select() for the export itself — would
        # then die on the stale path (or, if smart_bake's cmds.ls refresh ran
        # first, silently drop the renamed node from the FBX).  Resolved one
        # at a time so the snapshot stays positionally aligned with `objects`
        # (a bulk cmds.ls silently drops an unresolvable name and expands an
        # ambiguous one, which would shift every pairing after it).
        uuids = [(cmds.ls(o, uuid=True) or [None])[0] for o in objects]
        members = self._shot_member_uuids() if objects else {}

        result = SceneDiagnostics.repair_mangled_names(objects)
        if result["renamed"]:
            self.logger.info(f"Repaired {len(result['renamed'])} mangled node name(s).")
        if result["shapes_conformed"]:
            self.logger.info(f"Conformed {result['shapes_conformed']} shape name(s).")
        # Re-derive on EITHER outcome. Conforming a shape to `<transform>Shape`
        # renames it just as surely as repairing a mangled transform does, and
        # a shape sitting in the export set then holds a path that no longer
        # resolves -- with nothing else re-deriving it. Measured in a
        # production export: `..._settings_CTRL_xzShape` was conformed here and
        # `smart_bake` died on the stale path eleven tasks later, aborting the
        # run after two minutes of texture work.
        if result["renamed"] or result["shapes_conformed"]:
            self.objects = self._repath_renamed(objects, uuids)
            self._repath_shot_members(members)
            self.record_kept_edit("repaired node and shape names")

    def _shot_member_uuids(self) -> Dict[str, str]:
        """``{name: node UUID}`` for every name the active ``ShotStore`` holds
        an object by (``ShotStore.held_names``: members and the pinned /
        hidden / locked sets) that resolves to exactly one node --
        snapshotted before a rename, for :meth:`_repath_shot_members`.  A
        store that cannot be read snapshots nothing: the shots then stay as
        they were, which is never worse than before the repair."""
        try:
            from mayatk.anim_utils.shots._shots import ShotStore

            names = ShotStore.active().held_names()
        except Exception:  # shot bookkeeping must never stop the repair
            self.logger.debug("Shot members not snapshotted.", exc_info=True)
            return {}
        snapshot = {}
        for name in sorted(names):
            found = cmds.ls(name, uuid=True) or []
            if len(found) == 1:
                snapshot[name] = found[0]
        return snapshot

    def _repath_shot_members(self, members: Dict[str, str]) -> int:
        """Point every name a rename moved at its node's new path.

        *members* is :meth:`_shot_member_uuids`' pre-rename snapshot; each
        entry is re-derived as the export set is (:meth:`_repath_renamed`, by
        UUID -- a path a rename freed up may hold a DIFFERENT node now) and
        applied by ``ShotStore.rename_members``, so a pin follows its member.
        Kept like the rename itself.  Returns how many shots changed.
        """
        moved = {}
        for name, uuid in members.items():
            found = self._repath_renamed([name], [uuid])
            if found and found[0] != name:
                moved[name] = found[0]
        if not moved:
            return 0
        try:
            from mayatk.anim_utils.shots._shots import ShotStore

            store = ShotStore.active()
            changed = [s for s in store.shots if moved.keys() & set(s.objects)]
            store.rename_members(moved)
        except Exception:  # the export goes on; say which shots may drop
            self.logger.warning(
                "Could not point the shots at their repaired member names; a "
                "shot keyed nothing in its frames may read as stale.",
                exc_info=True,
            )
            return 0
        self.logger.info(
            f"Pointed {len(changed)} shot(s) at their repaired member names."
        )
        return len(changed)

    def repair_orig_shapes(self):
        """Keep every orig shape in the export set from reaching the FBX.

        The auto-fix for the two orig-shape faults
        :meth:`check_default_materials` reports (:meth:`_orig_faults` is the
        one definition both read):

        - **Ahead of the real shape**: the orig goes behind its transform's
          real shape (``reorder -back``). Measured on the production office's
          ``WALL_A`` (2026-11-24): its orig listed ahead of a real shape
          instanced over 24 walls shipped WALL_A on ``Default_Material``;
          with the orig moved back all 24 carried the authored material, the
          history untouched. Moving the REAL shape to the front instead does
          nothing there: ``reorder -front`` on an instanced shape's path
          silently keeps the order, and deleting the history refuses an
          instanced shape too.
        - **Riding other meshes**: the orig's path under every transform whose
          real shape it does not feed (its own is the one whose history holds
          it) is removed; the node stays with its own mesh. An orig no
          transform's history holds stays on every mesh it rides, for the
          check to report -- still moved behind a real shape it leads.

        Permanent scene improvement, as the name repair is: an orig behind its
        mesh, and off meshes it never fed, is what Maya itself would have made.
        """
        objects = self._live_objects()
        if not objects:
            return
        moved, removed, refused = [], [], []
        for shape in NodeUtils.get_shapes(
            objects, descend=True, type="mesh", no_intermediate=False
        ):
            if not NodeUtils.is_intermediate(shape) or not cmds.objExists(shape):
                continue
            uuid = cmds.ls(shape, uuid=True)
            # Twice at most: an orig taken off a foreign mesh can still lead its own.
            for _ in range(2):
                acted = False
                for kind, parents, _reason in self._orig_faults(
                    cmds.ls(uuid, long=True)[0]
                ):
                    for parent in parents:  # none: no parent can be told apart
                        path = self._shape_path_under(parent, uuid)
                        if path is None:  # taken off it a moment ago
                            continue
                        try:
                            if kind == self._ORIG_RIDING:
                                cmds.parent(path, removeObject=True, shape=True)
                                removed.append(path)
                            else:
                                cmds.reorder(path, back=True)
                                moved.append(path)
                            acted = True
                        except RuntimeError as error:  # a referenced or locked node
                            refused.append(f"{path} ({error})")
                if not acted:
                    break
        for path in moved:
            self.logger.info(f"Moved orig shape behind its real shape: {path}")
        for path in removed:
            self.logger.info(f"Took orig shape off a mesh it does not feed: {path}")
        for entry in refused:
            self.logger.warning(f"Orig shape left as it was: {entry}")
        if moved:
            self.record_kept_edit("orig shapes moved behind their meshes")
        if removed:
            self.record_kept_edit("orig shapes taken off meshes they do not feed")

    def _shear_scan_nodes(self) -> List[str]:
        """Export-set transforms plus every joint under them.

        The scan set shared by the shear check and the flatten task: skin
        influences carry the geometry, but any animated transform loses the
        same way, so the whole export set is included.
        """
        objects = self._live_objects()
        if not objects:
            return []
        nodes = set(cmds.ls(objects, type="transform", long=True) or [])
        if nodes:  # one descendant walk for the whole set, not one per node
            nodes.update(
                cmds.listRelatives(
                    list(nodes), allDescendents=True, type="joint", fullPath=True
                )
                or []
            )
        return sorted(nodes)

    def flatten_sheared_chains(self, tolerance: float = 0.05) -> tuple:
        """Flatten transforms whose parent-relative matrices shear -- the
        auto-fix for what :meth:`check_sheared_local_transforms` detects.

        FBX and glTF store an animated node as translate/rotate/scale; a
        sheared parent-relative matrix has no TRS form, so the shear is
        dropped and the residual compounds down a chain. The flagged nodes'
        WORLD matrices are orthogonal (that is the squash/stretch shape --
        see the check), so relative to a nearest *similarity* ancestor each
        local is exactly TRS-representable. Detection is the shared
        :meth:`_sheared_offenders` scan (coarse grid everywhere plus every
        frame over scale-dynamic candidates) and a flagged joint pulls in
        its whole chain -- half-flattened chains leak sub-tolerance shear
        from every remaining link.

        The transform is a WORLD-FITTED BAKE, not a live rewrap: every
        planned node's world matrix is sampled per frame from the UNTOUCHED
        scene first, then the node is reparented under its target with
        fitted TRS keys written and its offsetParentMatrix, TRS drivers,
        segmentScaleCompensate and joint orients neutralized (all recorded).
        Two disproven alternatives, both shipped and measured on the production
        wire looms: leaving the live offsetParentMatrix rewrap for FBX
        freezes it whenever its upstream does not translate to FBX; and
        keeping it for smart_bake to sample later still fails because an IK
        solver writes the joints' locals FROM the chain's parent structure
        -- the reparent changes the solve itself (15.9 cm exactly during
        the IK-active shot, with direct jumps equal to sequential
        evaluation). Sampling before any mutation is correct by
        construction. A staged deferred restore puts hierarchy, wiring and
        values back after the write.

        Returns:
            tuple: (True, messages) -- a task, not a check: it repairs
            rather than blocks. Nodes with no clean ancestor are left in
            place for the check to report.
        """
        if tolerance is True:
            # The pre-dial QCheckBox hands this its RAW value, and
            # True == 1.0 — the loosest possible cosine tolerance, which
            # would make the task silently fix nothing (same idiom as
            # check_duplicate_names' pre-dial True).
            tolerance = 0.05
        log_messages: List[str] = []
        if not tolerance:
            return True, log_messages
        offenders = self._sheared_offenders(tolerance)
        # What this run's scan found and what became of it, for the shear
        # check to read instead of scanning again (_sheared_offenders_after_flatten).
        verdict: Dict[str, Any] = {
            "tolerance": tolerance,
            "offenders": {},
            "flattened": [],
            "unplaced": [],
            "failed": [],
            "undriven": [],
        }
        self._shear_verdict = verdict
        if not offenders:
            return True, log_messages
        offenders = self._expand_chain_offenders(offenders)
        verdict["offenders"] = dict(offenders)

        frames = self._shear_dense_frames() or self._shear_sample_frames()
        if not frames:
            # The set-scoped key query can answer empty while the members
            # still MOVE -- their driver keys live outside the export set
            # (measured: an ikHandle parented at world level). The playback
            # animation range is the outermost statement of intent.
            start, end = (int(f) for f in AnimUtils.scene_animation_range())
            if end > start:
                frames = [float(f) for f in range(start, end + 1)]
            else:
                frames = [float(cmds.currentTime(query=True))]
        qualifies = WorldFitBake.similarity_ancestors(offenders, frames, tolerance)
        # The scan above may stride past its sample cap; the BAKE below may
        # not. A world-fitted key every OTHER frame leaves the frames between
        # to interpolation, and a fast-moving basis does not interpolate:
        # measured on PROPS_ASSEMBLY (3436 frames, so stride 2), the flattened
        # looms were exact to 1e-13 on the frames sampled and up to 2.0 of
        # world-basis error on the frames between -- the whole of the residual
        # a smart bake was being blamed for.
        bake_frames = self._shear_dense_frames(max_samples=None) or frames
        # Paths go stale the moment the first offender moves, so resolve
        # every later one by UUID; same for the export set itself.
        object_uuids = [(cmds.ls(o, uuid=True) or [None])[0] for o in self.objects]

        plan: List[Tuple[str, str, str, bool]] = []  # (path, uuid, target, reparent)
        unplaced: List[str] = []
        for path in sorted(offenders, key=lambda p: p.count("|")):
            uuid = (cmds.ls(path, uuid=True) or [None])[0]
            if not uuid:
                continue
            target = WorldFitBake.flatten_target(path, qualifies)
            current_parent = (
                cmds.listRelatives(path, parent=True, fullPath=True) or [None]
            )[0]
            if not target:
                unplaced.append(path)
                continue
            if target == current_parent:
                # Chain-complete expansion reaches members already sitting
                # under the target (chain roots). They still need the bake:
                # a solver keeps writing their locals live, against a chain
                # whose other members are about to leave -- so key them in
                # place from the same pristine samples, without reparenting.
                plan.append((path, uuid, target, False))
                continue
            plan.append((path, uuid, target, True))

        if plan:
            # The flatten edits animation -- fitted curves, cut TRS drivers --
            # so like every key task it protects the scene's curves FIRST, and
            # before its own restore is staged: that restore then runs first
            # (LIFO) and deletes its fitted curves while they are still the
            # nodes it made. Left to the first key task after it, the snapshot
            # stashed those dense curves too (17 s of a production export,
            # 2026-09-14) for a restore that deletes them anyway -- in
            # write-back mode too, so the flatten keeps no key edit.
            self._protect_scene_animation(keeps_edits=False)
        records: List[dict] = []
        # Staged BEFORE the first node moves: the lambda closes over the live
        # list, so an exception mid-loop still restores every node already
        # flattened when the export's finally runs the deferred restores.
        self.stage_deferred_restore(
            "flatten_sheared_chains",
            lambda recs=records: self._restore_flattened(recs),
        )
        # The nodes about to be keyed that nothing drove (a pinned mesh under a
        # moving parent): their fitted keys only spell a placement in the file,
        # so the duplicate-name check keeps judging them as the artist left
        # them (_connected_transforms). Read before anything is keyed.
        placement = [c for c in self._CONNECTED_CHANNELS if c != "visibility"]
        verdict["undriven"] = [
            uuid
            for path, uuid, _, _ in plan
            if not cmds.listConnections(
                [f"{path}.{c}" for c in placement + ["offsetParentMatrix"]],
                source=True,
                destination=False,
            )
        ]
        # Census, pristine samples, reparent + fitted keys, and the IK handles
        # the moves would break -- WorldFitBake.flatten, the same reversible
        # flatten SmartBake runs on its own sheared matrix drives. A locked or
        # referenced node refuses the reparent and is left for the check to
        # report rather than aborting the export.
        outcome = WorldFitBake.flatten(plan, bake_frames, records=records)
        per_target: Dict[str, int] = {}
        for _, _, target in outcome["baked"]:
            per_target[target] = per_target.get(target, 0) + 1
        failed: List[str] = [path for path, _ in outcome["failed"]]
        for path, reason in outcome["failed"]:
            self.logger.warning(f"Could not flatten '{path}': {reason}")
        for warning in outcome["warnings"]:
            self.logger.warning(warning)
        baked_uuids: List[str] = [uuid for _, uuid, _ in outcome["baked"]]

        verdict["flattened"] = list(baked_uuids)
        verdict["unplaced"] = list(unplaced)
        verdict["failed"] = list(failed)
        if baked_uuids:
            self.objects = self._repath_renamed(self.objects, object_uuids)
            log_messages.append(
                f"Flattened {len(baked_uuids)} transform(s) whose parent-relative "
                f"matrices shear (> {tolerance:g}): reparented under a clean "
                f"ancestor with world-fitted TRS keys baked at {len(bake_frames)} "
                "frame(s) sampled from the untouched scene. The hierarchy, "
                "wiring and values are restored after the write:"
            )
            for target, count in sorted(per_target.items(), key=lambda kv: -kv[1]):
                log_messages.append(
                    f"    {count} node(s) -> {target.rsplit('|', 1)[-1]}"
                )
        if unplaced:
            log_messages.append(
                f"    {len(unplaced)} sheared node(s) have no similarity "
                "ancestor to flatten under and were left in place (the shear "
                "check will report them):"
            )
            for path in unplaced[:5]:
                log_messages.append(f"        {path.rsplit('|', 1)[-1]}")
        if failed:
            log_messages.append(
                f"    {len(failed)} sheared node(s) refused the reparent "
                "(locked or referenced) and were left in place:"
            )
            for path in failed[:5]:
                log_messages.append(f"        {path.rsplit('|', 1)[-1]}")
        return True, log_messages

    def _restore_flattened(self, records: List[dict]) -> None:
        """Deferred restore: reverse every flatten record (LIFO) --
        :meth:`WorldFitBake.restore`."""
        restored, errors = WorldFitBake.restore(records)
        for error in errors:
            self.logger.warning(f"Flatten restore failed for one node: {error}")
        if restored:
            self.logger.info(
                f"Restored {restored} flattened transform(s) to their original "
                "parents -- the flatten was staged for the write only."
            )

    def ignore_groups(self, names: str, case_sensitive: bool = False) -> None:
        """Exclude top-level groups matching *names* and all their descendants
        from the export object list.

        Parameters:
            names: Comma-separated group name patterns to exclude (e.g.
                ``"temp, proxy"``). Each entry is a shell-style glob, so
                ``"temp*"`` catches ``temp_01``/``tempRig`` and ``"*_proxy"``
                catches ``hull_proxy``. A pattern with no wildcard character
                still matches only that exact name, as before.
            case_sensitive: Match names exactly. Off by default, so ``"temp"``
                catches ``TEMP``. The UI arms it from the Exclude ▸ Groups row's
                option-box toggle; a headless caller passes the pair as the dict the
                task dispatcher unpacks -- ``{"names": "Temp", "case_sensitive": True}``
                -- while a bare string still selects the insensitive default.
        """
        if not self.objects or not names:
            return

        # Parse comma-separated patterns. The parse stays here rather than being
        # handed to ``filter_list`` as a raw string because an all-whitespace
        # field must return early: ``filter_list`` with no patterns is a no-op
        # that returns the list unfiltered, which here would mean matching --
        # and so excluding -- every root.
        patterns = ptk.split_delimited_string(
            str(names), delimiter=",", strip_whitespace=True, remove_empty=True
        )
        if not patterns:
            return

        # self.objects contains only geometry transforms (never assemblies),
        # so derive each object's root ancestor from its long DAG path. Unlike
        # check_root_default_transforms (which requires len(parts) > 2 AND gates
        # on NodeUtils.is_group), this uses len(parts) > 1 and no is_group gate,
        # so it also matches a top-level *ungrouped* node whose short name equals
        # a target — intentional here (a target need not be a group), but note
        # the boundaries deliberately differ.
        root_groups = set()
        for obj in self.objects:
            parts = obj.split("|")  # "|root|...|geo" — root is segment [1]
            if len(parts) > 1:
                root_groups.add("|" + parts[1])

        # Find top-level groups whose short name matches any pattern. The glob,
        # the case fold and the pattern list all live in ``filter_list``, so the
        # match rules stay identical here, in blendertk's mirror of this task,
        # and in every other filter field in the ecosystem. ``map_func`` reduces
        # the long DAG path to its short name for matching while the filter
        # still returns the full paths.
        root_nodes = cmds.ls(list(root_groups), long=True) or []
        matched_roots = ptk.filter_list(
            root_nodes,
            inc=patterns,
            map_func=lambda n: n.split("|")[-1],
            ignore_case=not case_sensitive,
        )

        if not matched_roots:
            self.logger.debug(f"No top-level groups matching {patterns} found.")
            return

        # Gather the matched roots and all their descendants
        exclude = set(matched_roots)
        for root in matched_roots:
            descendants = (
                cmds.listRelatives(root, allDescendents=True, fullPath=True) or []
            )
            exclude.update(descendants)

        original_count = len(self.objects)
        self.objects = [obj for obj in self.objects if obj not in exclude]
        removed = original_count - len(self.objects)

        # ONE grouped record with the summary as its title — a line per group
        # plus a separate total rendered as N+1 blank-line-separated sections.
        # (``matched_roots`` is non-empty here: the early return above covers
        # the no-match case, which logs at debug.)
        if self.logger.isEnabledFor(logging.INFO):
            self._log_group(
                f"Excluded {removed} object(s) under "
                f"{len(matched_roots)} group(s) from export",
                list(matched_roots),
            )

    def exclude_hdr(self) -> None:
        """Remove Arnold HDR environment lights (``aiSkyDomeLight``) from the export set.

        The HDR skydome is image-based scene lighting, not deliverable
        geometry, so it should not ride into a game-engine FBX. In the
        'All Scene Objects' mode the skydome transform is otherwise picked up
        by ``cmds.ls(transforms=True)``; this strips the skydome transform(s)
        and their shapes back out of ``self.objects``.

        A no-op when mtoa is unloaded (no skydome can exist) or the export set
        contains none.
        """
        if not self.objects:
            return

        # Guard the plugin first: querying ``cmds.ls(type="aiSkyDomeLight")``
        # for an unregistered type emits an "Unknown object type" warning, and
        # without mtoa loaded no skydome can exist anyway.
        if not Plugins.is_loaded("mtoa"):
            return

        skydomes = cmds.ls(type="aiSkyDomeLight", long=True) or []
        if not skydomes:
            return

        exclude = set()
        for shape in skydomes:
            exclude.add(shape)
            exclude.update(cmds.listRelatives(shape, parent=True, fullPath=True) or [])

        original_count = len(self.objects)
        self.objects = [obj for obj in self.objects if obj not in exclude]
        removed = original_count - len(self.objects)
        if removed:
            self.logger.info(
                f"Excluded {removed} HDR environment node(s) (aiSkyDomeLight) from export."
            )
        else:
            self.logger.debug("No HDR skydome in the export set — nothing to exclude.")

    def prepare_lods(self, mode: str = "authored") -> None:
        """Read the export set's LOD groups and ship them as the LODs row asks.

        A LOD group is a node ``<base>`` whose children ``<base>_LOD0..n`` are
        its levels (``ptk.LodChain``; a Maya ``lodGroup`` named so is one, and
        the ``LOD_<n>`` containers Maya's Generate LOD Meshes writes are read
        and named, since Unity reads neither). Armed on every export by
        ``ExportRun.from_tasks``; ``ptk.LodChain.plan`` decides, this lists the
        nodes and applies it. A scene with no level-named node costs one name
        scan: triangles are counted for levels alone.

        Parameters:
            mode: ``"authored"`` ships each group as one; ``"lod0"`` (Most
                Detailed Only) takes every lower level out of the export set,
                and :meth:`lod_write_selection` out of the write's selection
                (a selected group carries its whole subtree into the file).
                The scene is never touched.
        """
        objects = [
            o for o in self._live_objects() if cmds.objectType(o, isAType="transform")
        ]
        # The write carries each selected node's whole subtree and its
        # ancestors, so read both around the export set.
        paths: Dict[str, None] = {}
        for obj in objects:
            parts = obj.split("|")
            for end in range(2, len(parts) + 1):
                paths.setdefault("|".join(parts[:end]), None)
        if objects:
            below = cmds.listRelatives(
                objects, allDescendents=True, type="transform", fullPath=True
            )
            for path in below or []:
                paths.setdefault(path, None)
        if not ptk.LodChain.names_levels(paths):
            return
        from mayatk.edit_utils.lods import LodUtils

        plan = ptk.LodChain.plan(LodUtils.nodes(list(paths)), mode)
        self._lod_plan = plan
        for warning in plan["warnings"]:
            self.logger.warning(warning)
        for note in plan["notes"]:
            self.logger.info(note)
        by_distance = [
            g["parent"].rsplit("|", 1)[-1]
            for g in plan["groups"]
            if g["parent"] and LodUtils.switches_by_distance(g["parent"])
        ]
        if by_distance:
            self.logger.warning(
                f"LOD groups switching by camera distance ({', '.join(by_distance)}): a "
                "distance is no screen height, so the file states the default switch "
                "heights for them; set Screen Height Percentage on the lodGroup to state your own."
            )
        if plan["listing"] and self.logger.isEnabledFor(logging.INFO):
            self._log_group(f"LOD groups ({len(plan['groups'])})", plan["listing"])
        drop = plan["drop"]
        if drop:
            self.objects = [
                o
                for o in self.objects
                if not any(o == p or o.startswith(p + "|") for p in drop)
            ]
            self.logger.info(
                f"Most Detailed Only: {len(drop)} lower LOD level(s) left out of the export."
            )

    @staticmethod
    def _lod_ineligible(mesh: str, named) -> Optional[str]:
        """Why Generate Missing leaves *mesh* alone, or None: its levels would
        be renamed and regrouped, so a mesh a scene record names (lightmaps,
        articulation, shadows) needs authored LODs, as does one
        ``LodUtils.ineligible`` names (deforming, instanced, moving, holding
        other transforms, too light)."""
        from mayatk.edit_utils.lods import LodUtils

        leaf = mesh.rsplit("|", 1)[-1]
        if mesh in named or leaf in named or leaf.rsplit(":", 1)[-1] in named:
            return "named by a scene record"
        return LodUtils.ineligible(mesh)

    def generate_lods(self) -> None:
        """Generate Missing (the LODs row): a LOD group for each eligible mesh
        of the export set (``mtk.LodUtils.generate``: ``<name>_LOD0`` and
        reduced copies under a ``lodGroup`` ``<name>``). Authored groups ship
        as authored; a mesh left alone is said, with why (:meth:`_lod_ineligible`).
        LOD Output (``run.lod_write_back``): Export Copies, the default, makes
        the groups for the write and puts each mesh back after it; Scene (In
        Place) keeps them.
        """
        from mayatk.edit_utils.lods import LodUtils
        from mayatk.node_utils.data_nodes import DataNodes

        plan = self._lod_plan or {}
        authored = [p for g in plan.get("groups", []) for p in g["levels"] if p]
        try:
            named = ptk.SceneRecords.named_nodes(
                DataNodes.dump(), skip=(ptk.SceneRecords.LODS.key,)
            )
        except Exception:  # no carrier: nothing names a node
            named = set()
        eligible: List[str] = []
        skipped: Dict[str, List[str]] = {}
        for mesh in self._live_objects():
            if not cmds.objectType(mesh, isAType="transform"):
                continue
            shapes = cmds.listRelatives(
                mesh, shapes=True, type="mesh", noIntermediate=True, fullPath=True
            )
            if not shapes or ptk.LodChain.parse(mesh):
                continue
            if any(mesh == p or mesh.startswith(p + "|") for p in authored):
                continue
            reason = self._lod_ineligible(mesh, named)
            if reason:
                skipped.setdefault(reason, []).append(mesh.rsplit("|", 1)[-1])
                continue
            eligible.append(mesh)
        for reason, names in skipped.items():
            self.logger.info(
                f"Generate Missing left {len(names)} mesh(es) alone ({reason}; "
                f"authored LODs needed): {', '.join(sorted(names))}"
            )
        if not eligible:
            return
        keep = self.run.lod_write_back
        originals: List[tuple] = []  # (uuid, name, parent, sibling index) per mesh grouped
        made: List[str] = []  # the groups' uuids
        orders: Dict[Optional[str], List[str]] = {}  # each touched parent's children, before any moved
        if not keep:
            # Staged before the first mesh: a run that stops midway still puts
            # back every mesh it grouped.
            self.stage_deferred_restore(
                "generated_lods", lambda: self._restore_lod_meshes(originals, made, orders)
            )
        groups: List[str] = []
        grouped: List[str] = []  # the export set's paths of the meshes grouped
        for mesh in eligible:
            leaf = mesh.rsplit("|", 1)[-1]
            parent = (cmds.listRelatives(mesh, parent=True, fullPath=True) or [None])[0]
            # Every child, shapes too: a rig's _LOC holds its locator shape
            # ahead of the mesh, and the restore puts the order back whole.
            siblings = (
                cmds.listRelatives(parent, children=True, fullPath=True)
                if parent
                else cmds.ls(assemblies=True, long=True)
            ) or []
            if parent not in orders:  # before this parent's first mesh moves
                orders[parent] = cmds.ls(siblings, uuid=True) or []
            record = (
                cmds.ls(mesh, uuid=True)[0],
                leaf,
                parent,
                siblings.index(mesh) if mesh in siblings else None,
            )
            originals.append(record)
            try:
                made_here = LodUtils.generate([mesh])
            except Exception as error:  # noqa: BLE001 -- one mesh never costs the rest
                self._restore_lod_meshes([record], [], orders)
                originals.remove(record)
                skipped.setdefault(f"its generation failed: {error}", []).append(leaf)
                continue
            if not made_here:
                originals.remove(record)
                continue
            groups.extend(made_here)
            grouped.append(mesh)
            made.extend(cmds.ls(made_here, uuid=True))
        for reason, names in skipped.items():
            if reason.startswith("its generation failed"):
                self.logger.warning(
                    f"Generate Missing left {len(names)} mesh(es) as they were ({reason}): "
                    f"{', '.join(sorted(names))}"
                )
        if not groups:
            return
        levels = [
            child
            for group in groups
            for child in cmds.listRelatives(group, children=True, fullPath=True) or []
        ]
        # A grouped mesh's path is its group's now, and its shapes moved with
        # it: every set path at or below one goes (each path's prefixes looked
        # up, not every pair compared), the levels come in.
        gone = set(grouped)

        def under_grouped(path: str) -> bool:
            parts = path.split("|")
            return any("|".join(parts[:end]) in gone for end in range(2, len(parts) + 1))

        self.objects = [o for o in self.objects if not under_grouped(o)] + levels
        if keep:
            self.record_kept_edit("generated LOD groups")
        if self.logger.isEnabledFor(logging.INFO):
            self._log_group(
                f"Generated LOD groups ({len(groups)})"
                + ("" if keep else " -- for the write only"),
                [g.rsplit("|", 1)[-1] for g in groups],
            )

    @staticmethod
    def _restore_lod_meshes(
        originals: List[tuple], groups: List[str], orders: Optional[Dict[Optional[str], List[str]]] = None
    ) -> None:
        """Put each grouped mesh back as it was: out of its group to its old
        parent, its local transform as it is (the group sat at identity where
        the parent space was), then the groups go with their copies -- a group
        a failed generation left half made too -- then each name back (the
        group holds it until it is gone), then each parent's children in the
        order *orders* took before any moved (2026-11-10 review: restored one
        index at a time, two generated siblings came back swapped)."""
        doomed = list(groups)
        for uuid, _name, parent, index in originals:
            found = cmds.ls(uuid, long=True)
            if not found:
                continue
            current = (cmds.listRelatives(found[0], parent=True, fullPath=True) or [None])[0]
            if current == parent:
                continue
            if current and cmds.nodeType(current) == "lodGroup":
                doomed.extend(cmds.ls(current, uuid=True))
            if parent:
                moved = cmds.parent(found[0], parent, relative=True)[0]
            else:
                moved = cmds.parent(found[0], world=True, relative=True)[0]
            if index is not None and not orders:
                cmds.reorder(moved, front=True)
                cmds.reorder(moved, relative=index)
        for uuid in dict.fromkeys(doomed):
            found = cmds.ls(uuid, long=True)
            if found:
                cmds.delete(found)
        for uuid, name, _parent, _index in originals:
            found = cmds.ls(uuid, long=True)
            if found and found[0].rsplit("|", 1)[-1] != name:
                cmds.rename(found[0], name)
        for order in (orders or {}).values():
            # Each to the front, last first: the snapshot's order, ahead of any
            # node the run made since (the data carrier).
            for uuid in reversed(order):
                found = cmds.ls(uuid, long=True)
                if found:
                    cmds.reorder(found[0], front=True)

    def lod_omitted(self) -> frozenset:
        """The names of the nodes the write leaves out though its scope holds
        them -- Most Detailed Only's lower levels and all under them -- which
        no record may name (``FbxUtils.export_context(omit=)``)."""
        drop = (self._lod_plan or {}).get("drop") or []
        if not drop:
            return frozenset()
        names = set()
        for path in cmds.ls(drop, long=True) or []:
            for node in [path] + (cmds.listRelatives(path, allDescendents=True, fullPath=True) or []):
                names.add(node.rsplit("|", 1)[-1])
        return frozenset(names)

    def lod_write_selection(self, selection: List[str]) -> List[str]:
        """*selection* without the levels :meth:`prepare_lods` left out.

        Maya's FBX and USD writers carry each selected node's whole subtree, so
        a selected node above a dropped level is replaced by its children
        (shapes included); its ancestors still ship (``ptk.LodChain.
        refine_selection``). A run that dropped nothing gets *selection* back.
        """
        drop = (self._lod_plan or {}).get("drop") or []
        if not drop:
            return list(selection)
        children: Dict[str, List[str]] = {}
        for path in cmds.ls(selection, long=True) or []:
            for node in [path] + (
                cmds.listRelatives(path, allDescendents=True, fullPath=True) or []
            ):
                if any(d.startswith(node + "|") for d in drop):
                    children[node] = (
                        cmds.listRelatives(node, children=True, fullPath=True) or []
                    )
        return ptk.LodChain.refine_selection(
            cmds.ls(selection, long=True) or [], drop, children
        )

    def _shear_sample_frames(self, limit: int = 5) -> List[float]:
        """COARSE grid: *limit* frames spread across the scene's keyed range.

        Catches static shear and anything sheared most of the time. It is NOT
        sufficient alone: production wire looms sheared only inside Shot_2/3
        (f146-250 of 1818) and this grid never landed there -- the dense pass
        over :meth:`_shear_candidates` covers the gaps. Returns an empty list
        for a static scene, which the diagnostic reads as "current frame
        only".
        """
        span = self._keyframe_range()
        if not span:
            return []
        start, end = float(span[0]), float(span[1])
        if end <= start:
            return [start]
        step = (end - start) / (limit - 1)
        return [start + step * i for i in range(limit)]

    def _shear_dense_frames(self, max_samples: Optional[int] = 2000) -> List[float]:
        """Every integer frame across the keyed range (strided past the cap).

        The coarse grid ships broken rigs -- a shear spike between its
        samples is invisible (measured: wire looms sheared only during their
        own shot). Dense scanning is affordable because it only runs over
        :meth:`_shear_candidates`, the small set whose scale can actually
        change over time.

        Parameters:
            max_samples: Cap on the number of frames; the range is strided to
                fit. None asks for EVERY integer frame -- what a bake needs,
                as opposed to a scan, since the frames a strided bake skips
                are left to interpolation.
        """
        span = self._keyframe_range()
        if not span:
            return []
        start = int(math.floor(span[0]))
        end = int(math.ceil(span[1]))
        if end <= start:
            return [float(start)]
        span = end - start
        stride = 1 if not max_samples else max(1, -(-span // max_samples))
        frames = [float(f) for f in range(start, end + 1, stride)]
        if frames[-1] != float(end):
            frames.append(float(end))
        return frames

    def _shear_candidates(self, nodes: List[str]) -> List[str]:
        """The subset of *nodes* whose parent-relative matrix can shear over
        TIME: nodes with a connection-driven scale or offsetParentMatrix on
        themselves or any ancestor.

        Static non-uniform scale shears identically at every frame -- the
        coarse grid already sees it. Only a scale that CHANGES (driven scale
        channels, or a matrix input, which can carry scale) produces the
        frame-local shear the coarse grid misses, and such a drive marks the
        node and every descendant as candidates.
        """
        paths = set(nodes)
        for node in nodes:
            parts = node.split("|")
            for i in range(2, len(parts)):
                paths.add("|".join(parts[:i]))
        # ONE connection query over every plug, read back through the
        # destination side. Per-path attributeQuery + listConnections cost
        # ~0.13 ms x 2 per node (measured 0.32 s over a 2400-path scan, run
        # twice per export -- the flatten task and the check share this);
        # a single batched call is ~10 ms. Every DAG transform carries
        # offsetParentMatrix (Maya 2020+), so the existence probe is gone
        # too; ``cmds.ls`` drops the paths an earlier task has deleted.
        plugs = [
            f"{path}.{attr}"
            for path in (cmds.ls(list(paths), long=True) or [])
            for attr in ("scale", "scaleX", "scaleY", "scaleZ", "offsetParentMatrix")
        ]
        # Destination nodes come back shortest-unique; the keys must be the
        # full paths the caller walks, so map them back through ls.
        dynamic = set(
            cmds.ls(
                [
                    dest.rsplit(".", 1)[0]
                    for dest, _ in NodeUtils.incoming_connections(plugs)
                ],
                long=True,
            )
            or []
        )
        if not dynamic:
            return []
        out = []
        for node in nodes:
            parts = node.split("|")
            if any("|".join(parts[:i]) in dynamic for i in range(2, len(parts) + 1)):
                out.append(node)
        return out

    def _ssc_offenders(
        self, tolerance: float, nodes: Optional[List[str]] = None
    ) -> Dict[str, float]:
        """``{joint: worst |parent scale - 1|}`` for compensated joints whose
        parent actually scales.

        Maya's segmentScaleCompensate cancels the parent joint's scale
        before the child's transform; FBX and glTF recompose plain per-node
        TRS, so the parent scale compounds down the chain instead (measured
        +17.8% bone stretch by the 11th link of a production wire loom).
        The loss needs no shear at all -- a straight compensated chain under
        a scaling parent still ships wrong -- so this scan complements the
        skew metric instead of extending it: active compensation (an
        actually-wired ``inverseScale``) under a parent whose scale leaves
        1.0 beyond *tolerance* -- statically, on a key, or through a
        connection-driven value at any dense-scan frame -- flags the joint
        for the same flatten.
        """
        out: Dict[str, float] = {}
        driven: Dict[str, List[str]] = {}
        scan = self._shear_scan_nodes() if nodes is None else nodes
        # Only joints carry segmentScaleCompensate: one typed ``ls`` instead
        # of a ``nodeType`` per node of the whole export set.
        for node in cmds.ls(scan, type="joint", long=True) or []:
            if not cmds.getAttr(f"{node}.segmentScaleCompensate"):
                continue
            if not cmds.listConnections(
                f"{node}.inverseScale", source=True, destination=False
            ):
                # An UNWIRED inverseScale holds its default (1,1,1) and
                # compensates nothing (non-joint parents are never wired).
                # A hand-set static non-unit value on an unwired plug is out
                # of scope here -- when its shear shows, the skew scan has it.
                continue
            parent = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
            if not parent:
                continue
            worst = max(abs(v - 1.0) for v in cmds.getAttr(f"{parent}.scale")[0])
            keyed = cmds.keyframe(
                parent,
                attribute=["scaleX", "scaleY", "scaleZ"],
                query=True,
                valueChange=True,
            )
            if keyed:
                worst = max(worst, max(abs(v - 1.0) for v in keyed))
            sources = (
                cmds.listConnections(
                    f"{parent}.scale",
                    f"{parent}.scaleX",
                    f"{parent}.scaleY",
                    f"{parent}.scaleZ",
                    source=True,
                    destination=False,
                )
                or []
            )
            if any(not cmds.nodeType(src).startswith("animCurve") for src in sources):
                # Keys are covered by the valueChange query above; anything
                # else driving scale needs evaluation over time.
                driven.setdefault(parent, []).append(node)
            if worst > tolerance:
                out[node] = max(out.get(node, 0.0), worst)
        if driven:
            frames = self._shear_dense_frames()
            if frames:
                import maya.api.OpenMaya as om2

                # Scale plugs resolved once (a parent that cannot be resolved
                # is skipped, as the per-frame objExists used to skip it).
                scale_plugs: Dict[str, list] = {}
                selection = om2.MSelectionList()
                for parent in driven:
                    try:
                        selection.clear()
                        selection.add(parent)
                        dep = om2.MFnDependencyNode(selection.getDependNode(0))
                    except RuntimeError:
                        continue
                    scale_plugs[parent] = [
                        dep.findPlug(a, False) for a in ("scaleX", "scaleY", "scaleZ")
                    ]
                with CoreUtils.preserved_frame():
                    for frame in frames:
                        cmds.currentTime(frame, edit=True)
                        for parent, children in driven.items():
                            plugs = scale_plugs.get(parent)
                            if plugs is None:
                                continue
                            worst = max(abs(p.asDouble() - 1.0) for p in plugs)
                            if worst <= tolerance:
                                continue
                            for node in children:
                                if worst > out.get(node, 0.0):
                                    out[node] = worst
        return out

    def _sheared_offenders(self, tolerance: float) -> Dict[str, float]:
        """``{node: worst skew}`` -- the one scan the check and the flatten
        task share: the coarse grid over everything, plus every integer frame
        over the scale-dynamic candidates.
        """
        from mayatk.core_utils.diagnostics.transform_diag import (
            TransformDiagnostics,
        )

        nodes = self._shear_scan_nodes()
        if not nodes:
            return {}
        offenders = TransformDiagnostics.get_non_orthogonal_local(
            nodes, tolerance=tolerance, frames=self._shear_sample_frames()
        )
        candidates = self._shear_candidates(nodes)
        if candidates:
            dense = self._shear_dense_frames()
            if dense:
                for node, skew in TransformDiagnostics.get_non_orthogonal_local(
                    candidates, tolerance=tolerance, frames=dense
                ).items():
                    if skew > offenders.get(node, 0.0):
                        offenders[node] = skew
        for node, severity in self._ssc_offenders(tolerance, nodes).items():
            if severity > offenders.get(node, 0.0):
                offenders[node] = severity
        for node, severity in self._opm_offenders(tolerance, nodes).items():
            if severity > offenders.get(node, 0.0):
                offenders[node] = severity
        for node, severity in self._inherit_offenders().items():
            if severity > offenders.get(node, 0.0):
                offenders[node] = severity
        return offenders

    #: The severity a node that ignores its parent is reported with: the skew
    #: metric's ceiling. Its written local is not a TRS that lost some shear
    #: but another matrix entirely (:meth:`_inherit_offenders`), so no
    #: tolerance may pass it.
    _NON_INHERITING_SEVERITY: float = 1.0

    def _inherit_offenders(self) -> Dict[str, float]:
        """``{node: _NON_INHERITING_SEVERITY}`` for written nodes that ignore a
        parent which leaves the origin.

        FBX and glTF have no "do not inherit": a node's transform is always
        relative to its parent. Maya's writer ships a node with
        ``inheritsTransform`` off as though it inherited -- a baking write
        keys its WORLD matrix as its local, a plain one its TRS alone -- so
        it lands its parent's world away. Measured 2026-10-17 on the
        production wire looms (skinned meshes pinned by
        ``Matrices.pin_world_matrix`` under an animated module): each loom
        shipped its world as a constant local 118-419 cm off, and a Maya
        re-import bound it 170-720 cm from its skeleton. The flatten keys
        such a node relative to its parent, inheriting -- one meaning for
        every consumer. Every FBX write re-anchors such a node too
        (``FbxUtils.offsets_folded``); this flatten runs first, so the write's
        finds nothing left, and it alone re-targets one whose local under its
        parent shears.

        The write takes the export set's ancestors and descendants along, so
        they are scanned too -- the write's own scope
        (``FbxUtils._shipped_transforms``), never an ancestor's other children.
        The rule is :meth:`WorldFitBake.non_inheriting`, judged at the current
        frame and the coarse grid (:meth:`_shear_sample_frames`).
        """
        from mayatk.env_utils.fbx_utils import FbxUtils

        objects = self._live_objects()
        nodes = FbxUtils._shipped_transforms(objects) if objects else []
        if not nodes:
            return {}
        return {
            node: self._NON_INHERITING_SEVERITY
            for node in WorldFitBake.non_inheriting(nodes, self._shear_sample_frames())
        }

    def _sheared_offenders_after_flatten(self, tolerance: float) -> Dict[str, float]:
        """The shear CHECK's offenders, without re-running the flatten's scan.

        The flatten task and the check share one scan, and the check runs
        after the flatten in every default run -- so it re-measured every
        node the flatten had just measured (31 s of a production export,
        2026-09-13) to learn what the flatten already knew. When the flatten
        ran this run at the same tolerance its verdict stands: the nodes it
        could not place or that refused the reparent are reported with the
        skew it measured, and the nodes it re-anchored are re-checked on the
        coarse grid (they were world-fitted under a similarity ancestor, so a
        residual there is a failed bake, not a missed frame). Any other
        tolerance, or no flatten, means the full scan.
        """
        verdict = self._shear_verdict
        if not verdict or verdict.get("tolerance") != tolerance:
            return self._sheared_offenders(tolerance)
        measured = verdict["offenders"]
        out = {
            path: measured[path]
            for path in verdict["unplaced"] + verdict["failed"]
            if path in measured
        }
        # One query for the lot: ``ls`` skips a UUID no node holds any more.
        flattened = cmds.ls(verdict["flattened"], long=True) or []
        if flattened:
            from mayatk.core_utils.diagnostics.transform_diag import (
                TransformDiagnostics,
            )

            frames = self._shear_sample_frames()
            for node, skew in TransformDiagnostics.get_non_orthogonal_local(
                flattened, tolerance=tolerance, frames=frames
            ).items():
                if skew > out.get(node, 0.0):
                    out[node] = skew
        self.logger.info(
            f"Sheared-transform check: reused the flatten's scan ({len(measured)} "
            f"offender(s) measured; {len(flattened)} re-anchored node(s) "
            f"re-verified on the coarse grid; {len(out)} left to report)."
        )
        return out

    def _opm_offenders(
        self, tolerance: float, nodes: Optional[List[str]] = None
    ) -> Dict[str, float]:
        """``{node: cumulative OPM non-similarity}`` for connected
        ``offsetParentMatrix`` networks a plain TRS cannot carry.

        A CONNECTED offsetParentMatrix never reaches FBX -- the export
        folds ``TRS x OPM`` onto the plugs -- and that product is
        TRS-representable only while the OPM is a SIMILARITY. Non-uniform
        scale (the production _01 wire looms' tweak-follow networks:
        ~3% per link) leaves shear in the folded local that FBX/glTF
        drop. Per link the loss sits under any sane tolerance; down a
        27-joint chain it compounded to 0.65 cm at the tip even after a
        COMPLETE fold -- so severity ACCUMULATES from the nearest
        OPM-connected ancestor (parent's cumulative + this node's
        non-uniformity + shear), evaluated over the dense frames (the
        plug is connection-driven by definition). A flagged node joins
        the same world-fitted flatten, whose similarity-ancestor refit
        is exact.
        """
        import maya.api.OpenMaya as om2

        scan = self._shear_scan_nodes() if nodes is None else nodes
        # One connection query over every OPM plug (a per-node call cost
        # 0.2 s over a 1200-node export set, twice per export); the
        # destination side comes back shortest-unique, so it is mapped to
        # the scan's long paths through ``ls``.
        pairs = NodeUtils.incoming_connections(
            [f"{node}.offsetParentMatrix" for node in scan]
        )
        connected = set(
            cmds.ls([dest.rsplit(".", 1)[0] for dest, _ in pairs], long=True) or []
        )
        targets: List[str] = [node for node in scan if node in connected]
        if not targets:
            return {}
        parent_of = {
            n: (cmds.listRelatives(n, parent=True, fullPath=True) or [None])[0]
            for n in targets
        }
        target_set = set(targets)
        order = sorted(targets, key=lambda p: p.count("|"))
        frames = self._shear_dense_frames() or self._shear_sample_frames()
        if not frames:
            # The set-scoped key query can answer empty while the OPM still
            # ANIMATES -- its driver keys live outside the export set (the
            # unit fixture keys a composeMatrix; production tweak rigs key
            # utility nodes). Same fallback as the flatten task: the
            # playback range is the outermost statement of intent.
            start, end = (int(f) for f in AnimUtils.scene_animation_range())
            frames = (
                [float(f) for f in range(start, end + 1)]
                if end > start
                else [float(cmds.currentTime(query=True))]
            )
        # The OPM plugs resolved once and read through MFnMatrixData, as
        # SmartBake's matrix pass does: a getAttr + objExists per node per
        # frame was ~45 s of a production scan.
        opm_plugs: Dict[str, "om2.MPlug"] = {}
        selection = om2.MSelectionList()
        for node in order:
            try:
                selection.clear()
                selection.add(node)
                dep = om2.MFnDependencyNode(selection.getDependNode(0))
            except RuntimeError:
                continue
            opm_plugs[node] = dep.findPlug("offsetParentMatrix", False)
        out: Dict[str, float] = {}
        with CoreUtils.preserved_frame():
            for frame in frames:
                cmds.currentTime(frame, edit=True)
                cum: Dict[str, float] = {}
                for node in order:
                    plug = opm_plugs.get(node)
                    if plug is None:
                        continue
                    xf = om2.MTransformationMatrix(
                        om2.MFnMatrixData(plug.asMObject()).matrix()
                    )
                    s = xf.scale(om2.MSpace.kWorld)
                    sh = xf.shear(om2.MSpace.kWorld)
                    dev = max(
                        abs(s[0] - s[1]),
                        abs(s[1] - s[2]),
                        abs(s[0] - s[2]),
                        abs(sh[0]),
                        abs(sh[1]),
                        abs(sh[2]),
                    )
                    parent = parent_of[node]
                    total = dev + (
                        cum.get(parent, 0.0) if parent in target_set else 0.0
                    )
                    cum[node] = total
                    if total > tolerance and total > out.get(node, 0.0):
                        out[node] = total
        return out

    def _expand_chain_offenders(self, offenders: Dict[str, float]) -> Dict[str, float]:
        """Flagged joints pull in their ENTIRE chain.

        Sub-tolerance members of a flagged chain each leak up to the
        tolerance in dropped shear, and twenty of them compound to visible
        drift -- the mixed half-flattened chains the first production fix
        shipped. Expansion walks joint-to-joint links both ways; a member
        already sitting under the flatten target is skipped quietly later.
        """
        expanded = dict(offenders)
        for path in list(offenders):
            if not cmds.objExists(path):
                continue
            parts = path.split("|")
            for i in range(len(parts) - 1, 2, -1):
                ancestor = "|".join(parts[:i])
                if not cmds.objExists(ancestor):
                    break
                if cmds.nodeType(ancestor) != "joint":
                    break
                expanded.setdefault(ancestor, 0.0)
            for descendant in (
                cmds.listRelatives(
                    path, allDescendents=True, type="joint", fullPath=True
                )
                or []
            ):
                expanded.setdefault(descendant, 0.0)
        return expanded
