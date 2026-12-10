# !/usr/bin/python
# coding=utf-8
"""Per-run state and the scope helpers every Scene Exporter task and check
shares -- the base of the phase mixins (``_task_scene``, ``_task_textures``,
``_task_animation``, ``_task_checks``).
"""

import os
from typing import Optional, Dict, Any, List, Tuple

try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:  # the surface must import without Maya (registry, docs tooling)
    cmds = mel = None
import pythontk as ptk

# From this package:
from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils._node_utils import NodeUtils


class _TaskDataMixin:
    """Per-run state and the scope helpers every task and check shares.

    The base of each phase mixin (``_task_scene``, ``_task_textures``,
    ``_task_animation``, ``_task_checks``): the run's modes, the markers one
    task leaves for a later one, the caches derived from the export set, and
    what a task and its paired check judge through (the orig-shape faults).
    What names no Maya is ``ptk.SceneTasksBase``'s, which the manager is.
    """

    # Markers one task leaves for a later one (or for the post-write API),
    # declared with the value a fresh run has and reset by _reset_run -- never
    # as a side effect of assigning ``objects``, which tasks do mid-run.
    #: ``check_hierarchy_vs_existing_fbx`` ran this run, so the sidecar write
    #: rolls its baseline forward.
    _hierarchy_check_ran: bool = False
    #: The diff that check found, for the sidecar to record.
    _hierarchy_last_diff: Optional[Dict[str, Any]] = None
    #: The workspace ``set_workspace`` switched AWAY from -- the one the run
    #: hands back after the write. None when no switch was staged. A path edit
    #: kept past the run must resolve in this one, not the switched one.
    _home_workspace: Optional[str] = None
    #: ``smart_bake``'s session manifest and (a bake recorded without one)
    #: its override layer, undone by the restore the task stages.
    _bake_session_id: Optional[str] = None
    _bake_override_layer: Optional[str] = None
    #: The FBX settings as the preset (or the default reset) left them, read
    #: once before the pipeline (``capture_write_baseline``) -- the input
    #: ``write_plan`` decides from, so no later task's own write of those
    #: settings feeds back into it. None reads them live (a manager driven
    #: directly).
    _write_baseline: Optional[Any] = None
    #: The span ``apply_declared_takes`` realized (``()`` for none), None
    #: until it ran -- after that the plan reads what was split, not a guess.
    _realized_takes: Optional[tuple] = None
    #: The window a shotless write's one take was armed to bake over
    #: (``_arm_whole_take``; ``()`` for none), None until it ran.
    _realized_whole_take: Optional[tuple] = None
    #: ``convert_textures``' network snapshot, live for the length of its
    #: staged rewire (the texture checks link nodes through it).
    _texture_network_snapshot: Optional[Any] = None
    #: Caches derived from ``objects``; None = not computed this run.
    _cached_materials: Optional[List[str]] = None
    _cached_export_file_nodes: Optional[List[str]] = None
    #: ``(first, last)`` key time of the export, ``()`` for none, None = not
    #: asked this run -- what every range consumer actually needs, without
    #: the key list a full scan used to marshal.
    _key_range: Optional[tuple] = None
    #: The flatten task's scan and outcome, for the shear check to reuse
    #: (see ``_sheared_offenders_after_flatten``). Per-run: ``begin_run``.
    _shear_verdict: Optional[Dict[str, Any]] = None
    #: This run's LOD plan (``prepare_lods``: ``ptk.LodChain.plan``), its
    #: ``drop`` the levels the write leaves out. None: no level-named node.
    #: Per-run.
    _lod_plan: Optional[Dict[str, Any]] = None
    #: The lights this run's deliverables draw as highlights, read at the
    #: first (``_highlight_lights``).
    _highlight_lights_read: Optional[List[Dict[str, Any]]] = None

    def _reset_run(self) -> None:
        """Reset this host's per-run markers (``SceneTasksBase.begin_run``)."""
        self._hierarchy_check_ran = False
        self._hierarchy_last_diff = None
        self._highlight_lights_read = None
        self._home_workspace = None
        self._bake_session_id = None
        self._bake_override_layer = None
        self._write_baseline = None
        self._realized_takes = None
        self._realized_whole_take = None
        self._texture_network_snapshot = None
        self._shear_verdict = None
        self._lod_plan = None
        self._invalidate_material_caches()
        self._invalidate_keyframe_cache()

    #: ``run.texture_max_size`` sentinel: clamp to the active template's own
    #: :class:`~pythontk.DeliveryBudget` (``enforce_budget``) rather than to a
    #: pixel ceiling. Aliases the shared resolver's own sentinel so the combo
    #: row, the exporter and the optimizer cannot drift apart on its value.
    TEXTURE_MAX_SIZE_TEMPLATE = ptk.MapOptimizer.SIZE_CLAMP_TEMPLATE

    #: Texture File Type token for KTX2 PLUS a core-readable PNG/JPEG twin of
    #: every map (``optimize_glb_textures(ktx2_fallback=True)``). The export
    #: parses it into the ``ktx2`` container and the per-run ``run.ktx2_fallback``
    #: flag, so no other consumer ever compares it.
    KTX2_WITH_FALLBACK = ptk.ExportRun.KTX2_WITH_FALLBACK

    # The GLB half of the texture rows -- the container, the ceiling and the
    # two GLB-only rows, resolved against the shared web delivery policy --
    # is ``ptk.ExportRun.glb_texture_params``: ONE method both Scene
    # Exporters and the WebXR preview call, so the same rows make the same
    # images wherever the GLB is built (``create_glb`` passes this run's).

    def _export_texture_sources(
        self, include_tiled: bool = False, say: bool = True
    ) -> Dict[str, Dict[str, Any]]:
        """Deduplicated shipping textures: ``{key: {"path", "users", "tiled"}}``.

        Scoped to the file nodes feeding the export materials and read from
        their CURRENT stored paths, so post-task callers (checks) see what a
        prior task staged. Deduped by normcased resolved path — a map shared
        by several materials is one entry with every consuming node listed.

        Tiled nodes — a ``<UDIM>``/``<f>``/``<uvtile>`` token path, or Maya's
        ``uvTilingMode`` set with a plain tile path — are skipped by default
        (the optimizer is single-file; logged so the skip is auditable).
        ``include_tiled=True`` instead includes them, resolved to a single
        representative tile/frame (see :meth:`_tiled_representative`): the
        budget check wants to MEASURE a tiled set it cannot fix, so an
        oversized one fails aloud instead of slipping past the gate. Paths
        Maya cannot resolve are skipped either way (missing files are
        :meth:`check_valid_paths`' domain). *say* off leaves the notes out: they
        are the optimizer's, and a pass that only reads the names has none.
        """
        sources: Dict[str, Dict[str, Any]] = {}
        skipped_tokens: List[str] = []
        no_frame_nodes: List[str] = []
        for node in self._get_export_file_nodes():
            if not cmds.attributeQuery("fileTextureName", node=node, exists=True):
                continue
            path = cmds.getAttr(f"{node}.fileTextureName")
            if not path:
                continue
            tiled = self._is_tiled_path(path) or bool(
                cmds.attributeQuery("uvTilingMode", node=node, exists=True)
                and cmds.getAttr(f"{node}.uvTilingMode")
            )
            if tiled and not include_tiled:
                skipped_tokens.append(node)
                continue
            resolved = MatUtils.resolve_path(path, search=False)
            if not resolved:
                continue
            if tiled:
                # A concrete file stands in for the set (the same collapse
                # check_valid_paths probes with): <udim>/<uvtile> resolve to
                # their own first tile, <f> globs for the first frame
                # actually on disk (no fixed "first" frame exists to
                # assume). A representative that isn't on disk is the
                # valid-paths check's problem, not this scan's.
                representative = self._tiled_representative(resolved)
                if representative is None:
                    no_frame_nodes.append(node)
                    continue
                resolved = representative
                if not os.path.isfile(resolved):
                    continue
            key = os.path.normcase(os.path.normpath(resolved))
            entry = sources.setdefault(
                key, {"path": resolved, "users": [], "tiled": tiled}
            )
            entry["users"].append(node)
        if not say:
            return sources
        if skipped_tokens:
            self._info_once(
                f"{len(skipped_tokens)} tiled texture node(s) "
                f"(<UDIM>/uvTilingMode) skipped — tiled sets are not "
                f"optimized: {', '.join(sorted(skipped_tokens))}"
            )
        if no_frame_nodes:
            self._info_once(
                f"{len(no_frame_nodes)} tiled texture node(s) with a <f> "
                f"frame token had no frame file on disk — skipped: "
                f"{', '.join(sorted(no_frame_nodes))}"
            )
        return sources

    def _live_objects(self) -> List[str]:
        """``self.objects`` re-resolved to the nodes that still exist.

        Tasks mutate the export set's DAG paths — ``conform_shape_names``
        renames nodes, ``smart_bake`` can delete driver nodes — and a single
        stale path poisons EVERY bulk ``cmds`` call over the list:
        ``cmds.listRelatives(objects, ...)`` raises
        ``ValueError: No object matches name: [<the entire list>]``, an error
        that names every object except the offender and aborts the whole run
        from whichever check happens to run first (alphabetically, the
        duplicate-names check).

        Mutating tasks refresh ``self.objects`` themselves (by UUID, so a
        rename is tracked rather than dropped); this is the read-side guard
        for everything downstream.
        """
        if not self.objects:
            return []
        return cmds.ls([str(o) for o in self.objects], long=True) or []

    def _shipped_objects(self) -> List[str]:
        """:meth:`_live_objects` as the file holds them: no data node where the
        run leaves it out (``ExportRun.plain``)."""
        from mayatk.node_utils.data_nodes import DataNodes

        live = self._live_objects()
        return [o for o in live if not DataNodes.is_carrier(o)] if self.run.plain else live

    @staticmethod
    def _repath_renamed(objects: List[str], uuids: List[str]) -> List[str]:
        """*objects* with every path a rename invalidated re-derived from *uuids*.

        ``uuids`` is the pre-rename snapshot, positionally aligned with
        ``objects``.  Order is preserved; an entry still holding its own node
        is kept VERBATIM (only what actually broke is touched), and one whose
        node is gone outright drops out.

        Identity is decided by UUID, never by ``objExists``: a repair that
        frees up a name (deleting ``FOO`` lets ``FOO_FBXASC03203`` clean to
        ``FOO``) leaves the deleted entry's path occupied by a DIFFERENT
        node, which a path-existence test would silently resurrect — as a
        duplicate of the entry that legitimately moved there.
        """
        refreshed: List[str] = []
        for obj, uuid in zip(objects, uuids):
            if not uuid:  # never resolved to begin with
                continue
            if (cmds.ls(obj, uuid=True) or [None])[0] == uuid:
                refreshed.append(obj)  # same node, same path
                continue
            new = (cmds.ls(uuid, long=True) or [None])[0]
            if new:  # renamed; else deleted
                refreshed.append(new)
        return refreshed

    @property
    def _has_keyframes(self) -> bool:
        """Whether the export set carries any key -- a count, never the times.

        Read from a standing cache when one exists; otherwise ONE
        ``keyframeCount`` query (``AnimUtils.has_keyframes``). It used to
        populate the whole key-time list to answer, which after a bake meant
        marshaling millions of dense keys -- the framerate check alone
        cost 12 s of a production export for a yes/no (2026-09-13).
        """
        if self._key_range is not None:
            return bool(self._key_range)
        return AnimUtils.has_keyframes(self._exported_objects())

    def _keyframe_range(self) -> Optional[Tuple[float, float]]:
        """``(first, last)`` key time of the export, or ``None`` -- cached.

        The bake range, the tie's bookends and the shear scan's frame grid
        need only the ends; ``AnimUtils.keyframe_range`` answers from the
        curves' ends without listing what lies between.
        """
        if self._key_range is None:
            self._key_range = AnimUtils.keyframe_range(self._exported_objects()) or ()
        return self._key_range or None

    def _exported_objects(self) -> List[str]:
        """The export set AND its descendants — what the write actually ships.

        An FBX export ships the selection's whole subtree, and a hierarchy
        export names roots, so every question about "this export's animation"
        has to be asked of the subtree. Measured on a production
        assembly scene (5 roots / 2717 transforms): the roots answer **0**
        keyframe times and the subtree answers **84**, spanning frames 0-1778 —
        so asking the shallow set read a fully animated assembly as static.
        """
        return cmds.ls(self._live_objects(), dag=True, long=True) or []

    def _protect_scene_animation(self, keeps_edits: bool = True) -> bool:
        """Capture the export set's curves so the write can edit them freely.

        The Animation Output gate's whole mechanism, and the animation twin of
        the texture pass's staging: every task that edits keys calls this
        FIRST, the edits are made and read by the write, and one deferred
        restore (post-write, so the FBX and any GLB conversion both see the
        edited curves) puts the scene back.

        Idempotent by construction rather than by a flag: staging is keyed and
        first-wins (:meth:`stage_deferred_restore`), so every task calling this
        (the flatten, the bake, optimize, snap, tie) takes ONE snapshot -- the
        one from before the first of them ran, which is the only correct one
        to restore.

        Taken over the export's whole DAG subtree (:meth:`_exported_objects`),
        SHAPES included, because that is what snap and tie edit: a camera's
        focalLength or a light's intensity is keyed on its shape, and a
        snapshot that probed descendant transforms only handed those curves
        back snapped and tied (2026-09-24).

        Parameters:
            keeps_edits: Whether the caller's key edits stay in the scene in
                write-back mode, and so are recorded as kept there
                (``TaskFactory.record_kept_edit``). The flatten passes False:
                its own restore reverses its fitted curves in every mode.

        Returns:
            True when the animation is protected -- either because this call
            staged the snapshot or because an earlier task already did. False
            in write-back mode, where the edits are the point.
        """
        if self.run.animation_write_back:
            if keeps_edits:
                self.record_kept_edit("key edits")
            return False
        if "animation" in self._deferred_restores:
            return True  # an earlier task already captured the scene
        snapshot = AnimUtils.snapshot_curves(self._exported_objects(), recursive=False)
        self.stage_deferred_restore(
            "animation", lambda: self._restore_animation(snapshot)
        )
        self.logger.debug(
            f"Animation Output: captured {len(snapshot.get('records') or [])} "
            "curve(s); the scene's keys are restored after the write."
        )
        return True

    def _restore_animation(self, snapshot: Dict[str, Any]) -> None:
        """Put the captured curves back and say how many, once per export."""
        restored = AnimUtils.restore_curves(snapshot)
        if restored:
            self.logger.info(
                f"Restored {restored} animation curve(s) — the export's key edits "
                "were staged for the write only (Animation Output: Export Copies)."
            )

    def _invalidate_keyframe_cache(self) -> None:
        """Drop the cached key range (``_key_range``).

        Every task that moves or deletes keys must call this: a later task
        reading the cache would otherwise act on pre-edit ends -- e.g.
        ``tie_all_keyframes`` bookending to the fractional extremes
        ``snap_keys_to_frame`` just removed, re-creating the exact keys the
        snap existed to fix (and then failing ``check_floating_point_keys``).
        """
        self._key_range = None

    def _invalidate_material_caches(self) -> None:
        """Drop the derived material/texture caches.

        Both are derived from the same source (the materials assigned to
        ``self.objects``), so they must always be cleared together — a lone
        ``_cached_materials = None`` would leave the file-node cache describing
        a material set that no longer exists.
        """
        self._cached_materials = None
        self._cached_export_file_nodes = None

    def _get_all_materials(self) -> List[str]:
        """Return a list of all materials assigned to the specified objects.

        Results are cached per export run. The cache is invalidated when
        ``objects`` is reassigned via ``_initialize_objects``.
        """
        if self._cached_materials is None:
            # include_displacement: displacement/volume/aiSurfaceShader maps
            # must be validated, sized, and staged like every other texture —
            # the surface-shader-only default left them invisible to the
            # whole pipeline.
            self._cached_materials = MatUtils.filter_materials_by_objects(
                self._live_objects(), include_displacement=True
            )
        return self._cached_materials

    def _get_export_file_nodes(self) -> List[str]:
        """Return the deduplicated ``file`` nodes feeding the export materials.

        Walks the shading history of the materials assigned to ``self.objects``
        (filtering any an earlier task may have deleted) and collects the
        connected ``file`` texture nodes.  Shared by the texture-oriented tasks
        and checks so they all scope to exactly the textures that will ship,
        rather than every ``file`` node in the scene.

        Cached alongside ``_cached_materials`` and invalidated with it: the walk
        is a ``listHistory`` over every export material, and three tasks/checks
        (``resolve_invalid_texture_paths``, ``check_valid_paths``,
        ``check_texture_file_size``) each want the same answer in one run.
        """
        cached = self._cached_export_file_nodes
        if cached is not None:
            return cached

        materials = [m for m in self._get_all_materials() if cmds.objExists(m)]
        if not materials:
            self._cached_export_file_nodes = []
            return self._cached_export_file_nodes

        history = cmds.listHistory(materials, pruneDagObjects=True) or []
        # Ordered dedupe: a set's order follows the process's hash seed, so
        # every task and check reporting over these nodes read differently
        # run to run.
        self._cached_export_file_nodes = list(
            dict.fromkeys(cmds.ls(history, type="file") or [])
        )
        return self._cached_export_file_nodes

    # ------------------------------------------------------------ orig shapes
    #: The kinds of :meth:`_orig_faults`: an orig listed ahead of its
    #: transform's real shape, and one riding transforms whose real meshes it
    #: does not feed.
    _ORIG_AHEAD = "ahead"
    _ORIG_RIDING = "riding"

    def _orig_faults(self, shape: str) -> List[Tuple[str, List[str], str]]:
        """Each way intermediate *shape* reaches the FBX, as ``(kind,
        parents, reason)`` -- none for an orig that never leaves Maya. The one
        definition ``check_default_materials`` reports and
        ``repair_orig_shapes`` repairs by.

        :attr:`_ORIG_RIDING`: under transforms carrying real meshes it does
        not feed; *parents* are those foreign ones, empty when no transform's
        history holds it (none can be told apart as its own).
        :attr:`_ORIG_AHEAD`: listed ahead of a real mesh, where FBX takes the
        transform's material from it; *parents* are the transforms it leads.
        Several parents alone are NOT a fault: instancing a deformed mesh
        shares its orig across every instance.
        """
        parents = cmds.listRelatives(shape, allParents=True, fullPath=True) or []
        uuid = cmds.ls(shape, uuid=True)
        faults = []
        if len(parents) >= 2:
            # By UUID, not by path: an instanced shape is ONE node with many
            # paths, and every path is the same geometry.
            real = {
                found
                for parent in parents
                for sibling in self._real_meshes(parent)
                for found in cmds.ls(sibling, uuid=True) or []
            }
            if len(real) > 1:
                owners = [p for p in parents if self._feeds(uuid, p)]
                foreign = [p for p in parents if p not in owners] if owners else []
                reason = f"orig shape riding {len(real)} different meshes"
                faults.append((self._ORIG_RIDING, foreign, reason))
        leading = [p for p in parents if self._leads_real_shape(p, uuid)]
        if leading:
            reason = "orig shape ahead of the real shape"
            faults.append((self._ORIG_AHEAD, leading, reason))
        return faults

    @staticmethod
    def _real_meshes(parent: str) -> List[str]:
        """*parent*'s non-intermediate mesh shapes."""
        return (
            cmds.listRelatives(
                parent, shapes=True, type="mesh", fullPath=True, noIntermediate=True
            )
            or []
        )

    @classmethod
    def _feeds(cls, uuid: list, parent: str) -> bool:
        """Whether the shape with *uuid* is upstream of one of *parent*'s real
        meshes."""
        for mesh in cls._real_meshes(parent):
            upstream = cmds.listHistory(mesh, pruneDagObjects=False) or []
            if uuid and uuid[0] in set(cmds.ls(upstream, uuid=True) or []):
                return True
        return False

    @staticmethod
    def _shape_path_under(parent: str, uuid: list) -> Optional[str]:
        """The path of the shape with *uuid* under *parent* (an instanced
        shape's path there is not the one the caller holds)."""
        for child in cmds.listRelatives(parent, shapes=True, fullPath=True) or []:
            if cmds.ls(child, uuid=True) == uuid:
                return child
        return None

    @staticmethod
    def _leads_real_shape(parent: str, uuid: list) -> bool:
        """Whether the shape with *uuid* is *parent*'s first mesh child while a
        real (non-intermediate) mesh follows it. By UUID: an instanced shape's
        path under *parent* is not the path the caller holds."""
        children = (
            cmds.listRelatives(parent, shapes=True, type="mesh", fullPath=True) or []
        )
        return (
            bool(children)
            and cmds.ls(children[0], uuid=True) == uuid
            and any(not NodeUtils.is_intermediate(c) for c in children[1:])
        )
