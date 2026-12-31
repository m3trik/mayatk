# !/usr/bin/python
# coding=utf-8
"""Texture-phase export tasks: material cleanup, path repair, the texture
template conversion and the optimization pass, plus the lightmap hints the
GLB build reads.
"""

import contextlib
import os
from typing import Dict, Any, List, Optional

try:
    import maya.cmds as cmds
except ImportError:  # the surface must import without Maya (registry, docs tooling)
    cmds = None
import pythontk as ptk

# From this package:
from mayatk.env_utils._env_utils import EnvUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils.attributes._attributes import Attributes
from mayatk.env_utils.scene_exporter._task_data import _TaskDataMixin


class _TextureTasksMixin(_TaskDataMixin):
    """Texture-phase export tasks: material cleanup, path repair, the texture
    template conversion and the optimization pass, plus the lightmap hints the GLB build reads."""

    def convert_to_relative_paths(self):
        """Convert texture paths under ``sourceimages`` to project-relative form.

        Scoped to what already lives under ``sourceimages`` (subfolders
        included).  A texture stored ANYWHERE ELSE keeps its absolute path and
        is only reported: an external reference is usually deliberate — a
        shared library, another project's published maps — and this task must
        not quietly relocate it.  (Relativizing it in place is not an
        alternative: the path would resolve to a file that isn't under
        sourceimages and would break the material on import, which is why
        ``external_mode="skip"`` skips rather than rewrites.)

        Consolidating externals INTO the project is the deliberate, separate
        act ``MatUtils.stage_textures_relative`` still performs by default for
        callers that want it.

        The node *path* edits persist by design -- recorded as kept
        (``TaskFactory.record_kept_edit``) for a run that stops before its
        write to name -- unless they would not resolve once the run is over
        (:meth:`_relativize_texture_paths`). An export runs with the undo
        queue off, so nothing records them for undo there.

        Single per-node pass via ``MatUtils.stage_textures_relative`` — the
        same engine as the Texture Path Editor's Normalize Paths. (The old
        copy-then-remap pair coupled two functions through basename keys and
        could rebind a node to an unrelated same-named file the copy step had
        refused, flatten valid ``sourceimages/sub/…`` paths, or remap UDIM sets
        whose tiles were never copied.)
        """
        self.logger.debug("Converting absolute paths to relative")
        file_nodes = self._get_export_file_nodes()
        if not file_nodes:
            self.logger.debug("No export texture file nodes — nothing to convert.")
            return

        results = self._relativize_texture_paths(file_nodes)

        converted = [n for n, s in results.items() if s.endswith("relativized")]
        external = [n for n, s in results.items() if s == "skipped:external"]
        if converted:
            self.logger.info(
                f"Stored project-relative paths on {len(converted)} file node(s)"
                + (
                    " for the write — the scene's own paths come back with "
                    "the workspace."
                    if self._home_workspace is not None
                    else "."
                )
            )
        if external:
            # Not a warning: keeping an external link intact is this task's
            # contract, not a failure. Named so the user can see which maps
            # will ship with absolute paths and consolidate them if they meant
            # to (the Texture Path Editor's "Make Paths Absolute" twin).
            self.logger.info(
                f"{len(external)} texture(s) live outside sourceimages — left on "
                f"their absolute paths: {', '.join(sorted(external))}"
            )
        for node, status in results.items():
            if status.startswith("skipped:") and status != "skipped:external":
                self.logger.warning(
                    f"{node}: {status.split(':', 1)[1]} — path left unchanged."
                )
        self.logger.debug("Path conversion completed.")

    def _relativize_texture_paths(self, file_nodes: List[str]) -> Dict[str, str]:
        """Store project-relative paths on *file_nodes* -- kept only when they
        will still resolve once the run is over.

        A relative path resolves against the ACTIVE project. When
        ``set_workspace`` switched to the scene's own project for the write,
        the rewrite was judged in that project, and the switch is undone after
        the write: a kept ``sourceimages/…`` then resolves against the user's
        project, where the file is not -- a valid link broken by the export
        (reproduced 2026-10-04). So in that case every rewrite is staged
        instead: the write reads the relative form, and each node gets its
        stored path back, verbatim, before the workspace is restored. Without
        a switch the rewrite resolves where the scene stays, and is kept.

        The engine is ``MatUtils.stage_textures_relative`` (externals skipped
        -- the export never relocates a deliberate link), the same pass the
        Texture Path Editor's Normalize Paths drives.

        Returns:
            The engine's ``{file_node: status}``.
        """
        before = {
            node: cmds.getAttr(f"{node}.fileTextureName")
            for node in file_nodes
            if cmds.attributeQuery("fileTextureName", node=node, exists=True)
        }
        results = MatUtils.stage_textures_relative(file_nodes, external_mode="skip")
        changed = [n for n, s in results.items() if s.endswith("relativized")]
        if not changed:
            return results
        if self._home_workspace is None:
            self.record_kept_edit("project-relative texture paths")
            return results
        for node in changed:
            self._stage_texture_path_restore(node, before.get(node) or "")
        return results

    def _stage_texture_path_restore(self, node: str, path: str) -> None:
        """Stage *node*'s stored *path* to come back, verbatim, after the write.

        One key per node, so the first stager wins: a later pass over the same
        node (``convert_to_relative_paths`` over a path the resolve task
        staged, ``convert_textures``' write-back) restores the TRUE original.
        Literal, because the original may itself be a relative spelling the
        plug would otherwise expand.
        """
        self.stage_deferred_restore(
            f"texture_path:{node}",
            lambda: (
                Attributes.set_plug_literal(f"{node}.fileTextureName", path)
                if cmds.objExists(node)
                else None
            ),
        )

    def _point_texture(
        self, node: str, path: str, scope: Optional[contextlib.ExitStack]
    ) -> bool:
        """Point file *node* at *path* until *scope* closes (``None``: for
        good); whether it took.

        ``Attributes.pinned`` declines a plug that is locked or driven by a
        connection (a referenced or published asset), so the path is read
        back: a declined pin must not count as a repoint.
        """
        if scope is None:
            Attributes.set_plug(f"{node}.fileTextureName", path)
            return True
        scope.enter_context(
            Attributes.pinned(node, _logger=self.logger, fileTextureName=path)
        )
        landed = cmds.getAttr(f"{node}.fileTextureName") or ""
        # Normalized: Maya may change a separator or the case.
        if os.path.normcase(os.path.normpath(landed)) == os.path.normcase(
            os.path.normpath(path)
        ):
            return True
        self.logger.warning(
            f"{node}.fileTextureName could not be repointed (locked or "
            f"connected) -- the export ships the texture it names, not "
            f"{os.path.basename(path)}."
        )
        return False

    def _name_materials_apart(self) -> None:
        """Nothing to do: no two materials of a Maya scene share a name, a reference's
        being told apart by its namespace."""

    def reassign_duplicate_materials(self):
        """Reassign duplicate materials in the scene."""
        self.logger.debug("Reassigning duplicate materials")
        materials = self._get_all_materials()
        MatUtils.reassign_duplicate_materials(materials, delete=True)
        # Duplicates were deleted — drop every cache derived from the old set.
        self._invalidate_material_caches()
        # One query for the lot: ``ls`` drops a name that is gone and lists a
        # repeated one once.
        if len(cmds.ls(materials) or []) < len(set(materials)):
            self.record_kept_edit("merged duplicate materials")
        self.logger.debug("Reassignment completed.")

    def resolve_invalid_texture_paths(self):
        """Attempt to resolve missing texture paths via a gated sourceimages hunt.

        Scoped to the file nodes feeding the export materials.  A rebind by
        name is inherently a guess — the original file is gone, so nothing
        can verify content — which is why the hunt is gated: the broken
        basename must match exactly ONE file under the sourceimages tree
        (recursive; the old hunt only saw the root).  A unique match is
        rebound and logged at WARNING (old → new, auditable); an ambiguous
        name is reported instead of guessed at.  ``<UDIM>``/``<f>`` token
        names match by pattern and rebind with the token preserved.

        A path that resolves where the run hands the scene back is not broken.
        With ``set_workspace`` switched to the scene's own project for the
        write, a RELATIVE path valid in the user's active project resolves
        nowhere here, and the hunt traded that working link for a guess -- a
        same-named file of the scene's project, rebound and kept -- or left it
        for ``check_valid_paths`` to fail. Its absolute spelling in the active
        project is staged for the write instead (:meth:`_home_texture_path`):
        the deliverable carries the map the user sees, and the node gets its
        own path back with the workspace.

        The same hunt heals the lightmap markers first
        (:meth:`LightmapRecords.heal_lightmap_paths`): a committed lightmap is
        a texture dependency with no file node -- its marker records the
        folder the bake was committed FROM -- so a project reorganized since
        leaves the FBX manifest pointing at nothing while the EXR sits one
        folder away. A map found by the same unique-match rule gets its
        recorded folder rewritten and the manifest republished; files are
        never touched.
        """
        self._heal_lightmap_hints()

        file_nodes = self._get_export_file_nodes()
        if not file_nodes:
            self.logger.debug(
                "No export texture file nodes found. Skipping texture path resolution."
            )
            return

        import fnmatch

        index: Dict[str, List[str]] = {}
        src_dir = EnvUtils.get_env_info("sourceimages")
        if src_dir and os.path.isdir(src_dir):
            # Never into a folder of stale copies (a set-aside ``_superseded``
            # map, the Recycle Bin, a sync cache): a lone copy there was rebound.
            for walk_root, _dirs, files in ptk.FileDependencies.walk(src_dir):
                for f in files:
                    index.setdefault(f.lower(), []).append(
                        os.path.join(walk_root, f).replace("\\", "/")
                    )

        resolved_count = 0
        unresolved = []
        staged = []  # valid only in the project the run hands back

        for node in file_nodes:
            if not cmds.attributeQuery("fileTextureName", node=node, exists=True):
                continue

            path = cmds.getAttr(f"{node}.fileTextureName")
            if not path:
                continue

            # "Already valid" must mean what check_valid_paths means: env-var
            # + workspace expansion with <UDIM> handling (resolve_path,
            # search=False).  The previous bare os.path.exists test resolved
            # workspace-relative paths against the process CWD, so every valid
            # relative path failed the guard and was rewritten back to
            # absolute on each run.
            if MatUtils.resolve_path(path, search=False):
                continue  # Path is already valid

            # Valid where the user is, so not a repair: the write reads the
            # file it resolves to there, and the restore hands the node its
            # own path back with the workspace.
            # A locked or connected plug (a referenced or published asset)
            # cannot take the staged path: reported, for check_valid_paths to
            # gate, rather than raised -- the task runner re-raises, which
            # killed the whole export over one node.
            home_path = self._home_texture_path(path)
            if home_path:
                try:
                    cmds.setAttr(f"{node}.fileTextureName", home_path, type="string")
                except RuntimeError as e:
                    unresolved.append(
                        f"{node} -> {path} (resolves only in "
                        f"{self._home_workspace}; plug locked/connected: {e})"
                    )
                    continue
                self._stage_texture_path_restore(node, path)
                staged.append(node)
                continue

            basename = os.path.basename(os.path.expandvars(path))
            if MatUtils.has_path_token(basename):
                # Widen to the directories holding any tile of the set; the
                # token itself stays in the candidate path below, so the
                # rebind is still to the PATTERN, never to one tile.
                pattern = MatUtils.token_wildcard(basename).lower()
                tile_dirs = sorted(
                    {
                        os.path.dirname(p)
                        for name, paths in index.items()
                        if fnmatch.fnmatchcase(name, pattern)
                        for p in paths
                    }
                )
                candidates = [f"{d}/{basename}" for d in tile_dirs]
            else:
                candidates = index.get(basename.lower(), [])

            if len(candidates) == 1:
                new_path = candidates[0]
                cmds.setAttr(f"{node}.fileTextureName", new_path, type="string")
                resolved_count += 1
                # WARNING, not INFO: a rebind by name is a guess the user
                # should be able to audit after the export.
                self.logger.warning(
                    f"Rebound texture by unique name match: {node}: "
                    f"{path} -> {new_path}"
                )
            elif candidates:
                unresolved.append(
                    f"{node} -> {path} (ambiguous: {len(candidates)} same-named "
                    "files under sourceimages — not guessing)"
                )
            else:
                unresolved.append(f"{node} -> {path}")

        if staged:
            # INFO: nothing was guessed. Named all the same, because the
            # scene's own project cannot resolve these -- opened there, the
            # scene shows them missing.
            self.logger.info(
                f"{len(staged)} texture path(s) resolve only in the active project "
                f"({self._home_workspace}), not in the scene's own: the write "
                "reads them from there and the scene keeps its paths: "
                f"{', '.join(staged)}"
            )
        if resolved_count:
            self.record_kept_edit("rebound missing texture paths")
            self.logger.info(f"Resolved {resolved_count} broken texture path(s).")
        if unresolved:
            self.logger.warning(
                f"{len(unresolved)} texture path(s) could not be resolved:"
            )
            for entry in unresolved:
                self.logger.warning(f"  {entry}")
        if not resolved_count and not unresolved:
            self.logger.debug("All texture paths are valid.")

    def _home_texture_path(self, path: str) -> Optional[str]:
        """*path* resolved in the project the run hands back, or None.

        Asked only while ``set_workspace`` has switched away from that project
        (``_home_workspace``): its ROOT first and its ``sourceImages`` rule
        second, Maya's own order (:meth:`MatUtils.to_absolute`), with a
        tile/frame pattern found by its tiles (:meth:`MatUtils.texture_tiles`).
        """
        home = self._home_workspace
        if not home:
            return None
        resolved = MatUtils.to_absolute(path, home, EnvUtils.source_images_dir(home))
        return resolved if MatUtils.texture_tiles(resolved) else None

    # -- lightmap dependencies -------------------------------------------
    # The engine is LightmapRecords (mayatk.light_utils); these three are the
    # exporter's thin reads of it, scoped to the live export set. Imported
    # lazily: a headless export that never baked anything should not load the
    # lightmap package at import time.

    def _lightmap_dependencies(self) -> List[Dict[str, Any]]:
        """The lightmaps the export set's markers name, resolved on disk NOW
        (:meth:`LightmapRecords.lightmap_dependencies`); ``[]`` when none."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        objects = self._live_objects()
        if not objects:
            return []
        return LightmapRecords.lightmap_dependencies(objects)

    def _lightmap_search_dirs(self) -> List[str]:
        """Folders the GLB applier joins the manifest's basenames against
        (:meth:`FbxUtils.dependency_dirs`, scoped to the export set)."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        return FbxUtils.dependency_dirs(self._live_objects() or None)

    def _highlight_lights(self) -> List[Dict[str, Any]]:
        """The lights this run's deliverables draw into the probe as
        highlights (:meth:`LightmapRecords.highlight_lights`, scoped to the
        export set): read once a run, at its first deliverable, and handed
        alike to the GLB build and the FBX pass (the reset is ``_reset_run``'s)."""
        if self._highlight_lights_read is None:
            from mayatk.light_utils.lightmap_baker.lightmap_records import (
                LightmapRecords,
            )

            self._highlight_lights_read = LightmapRecords.highlight_lights(
                self._live_objects() or None
            )
        return self._highlight_lights_read

    def _heal_lightmap_hints(self) -> None:
        """Rewrite stale lightmap marker hints to where the maps were found."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        objects = self._live_objects()
        if not objects:
            return
        self._log_healed_lightmaps(LightmapRecords.heal_lightmap_paths(objects))

    def convert_textures(self, template) -> None:
        """Convert the export materials' textures to *template* via the Material Converter.

        The task half of the Texture Template combobox (``cmb005``) -- the check
        half is :meth:`check_material_compatibility`, and ``b000`` folds the one
        selection into both, so there is a single definition to manage.
        Delegates wholesale to
        :meth:`mayatk.mat_utils.mat_converter.MatConverter.convert_materials` with
        the template as its workflow config -- exactly the conversion the Material
        Converter panel runs, scoped to the export materials.

        **Non-destructive by default** (``run.texture_write_back`` unset -- the
        Texture Output combo at "Export Copies"): the export materials'
        upstream wiring is snapshotted verbatim
        (:meth:`~mayatk.mat_utils.mat_snapshot.MatSnapshot.capture_network`),
        the Material Converter runs in its copy mode into this run's staging dir
        (:meth:`_texture_staging_dir`, as ``optimize_textures`` stages), the
        write reads the rewired graph, and ONE deferred restore puts the
        original network back (new nodes gone, stale connections broken,
        recorded ones re-made, file paths reset) and deletes the staging dir.
        The scope
        is :meth:`MatSnapshot.network_scope` -- the same object a script
        would ``with`` -- handed to ``stage_deferred_context`` because the
        write must still see the rewired graph. Sources on disk are never
        touched in this mode.

        **Write-back mode** (Texture Output at "Scene Files (In Place)"): the
        Material Converter's plain in-place migration -- the rewiring persists,
        converted maps land beside their sources, and the rewired paths are
        relativized here if ``convert_to_relative_paths`` is on (this task
        now runs after it, so the staged mode's absolute paths are never
        copied into sourceimages).

        Runs in TASK_ORDER's material-cleanup phase after
        ``resolve_invalid_texture_paths`` (sources must resolve to convert)
        and ``convert_to_relative_paths``, and before ``optimize_textures``
        (which optimizes what will actually ship).
        """
        import shutil

        if not template:
            return None
        from mayatk.mat_utils.mat_converter import MatConverter
        from mayatk.mat_utils.mat_snapshot import MatSnapshot

        materials = self._get_all_materials()
        if not materials:
            self.logger.info("Texture template: no export materials to convert.")
            return None
        write_back = self.run.texture_write_back
        self.logger.info(
            f"Converting textures for {len(materials)} material(s) "
            f"to the {template!r} template"
            + (
                " — migrating the scene's materials..."
                if write_back
                else " — staging for export only (scene restored after)..."
            )
        )
        if write_back:
            config: Any = template
        else:
            staging_dir = self._texture_staging_dir("texconv")
            scope = contextlib.ExitStack()
            scope.callback(shutil.rmtree, staging_dir, ignore_errors=True)
            # Kept for the texture checks, which run while this rewire is live
            # and must link nodes the restore leaves standing
            # (_texture_user_names); forgotten by that same restore.
            snapshot = scope.enter_context(MatSnapshot.network_scope(materials))
            self._texture_network_snapshot = snapshot

            def _forget_snapshot():
                if self._texture_network_snapshot is snapshot:
                    self._texture_network_snapshot = None

            scope.callback(_forget_snapshot)
            self.stage_deferred_context("convert_textures", scope)
            config = {
                "preset": template,
                "move_to_folder": staging_dir,
                "transfer_mode": "copy",
                # One worker per texture SET: serially this was 265 s of a 4K
                # production export (PNG encode alone).
                "max_workers": ptk.ImgUtils.encode_workers(),
            }
        # Guarded because a task exception ABORTS the pipeline (TaskFactory
        # re-raises after logging) -- one unreadable texture would kill the
        # whole export with a traceback. The designed failure path is the
        # paired check instead: it validates the actual post-task state, so
        # masks this conversion could not bring to the template fail the
        # export cleanly, with the residuals named and this error above them.
        try:
            MatConverter.convert_materials(materials=materials, config=config)
        except Exception:  # noqa: BLE001 — the paired check is the gate
            self.logger.error(
                f"Texture conversion to {template!r} failed; "
                "check_material_compatibility will gate on what remains.",
                exc_info=True,
            )
        # The conversion rewires file nodes: every cached read of the material
        # set and its textures is now stale, including the one the
        # post-conversion compatibility check is about to make.
        self._invalidate_material_caches()
        if write_back:
            self.record_kept_edit("textures converted in place")
        if write_back and self.run.relative_paths:
            file_nodes = self._get_export_file_nodes()
            if file_nodes:
                # Same scope and the same keep-or-stage rule as the task itself
                # — re-applying the conversion to the rewired nodes must not
                # consolidate externals the task deliberately left alone, nor
                # keep a path the restored workspace cannot resolve.
                self._relativize_texture_paths(file_nodes)
        return None
