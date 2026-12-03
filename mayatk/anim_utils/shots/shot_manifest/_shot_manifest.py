# !/usr/bin/python
# coding=utf-8
"""Maya Shot Manifest adapter — the DCC layer over pythontk's manifest engine.

The CSV parsing, column mapping, build planning (compute-then-commit), and
assessment orchestration all live once, pure, in
``pythontk.core_utils.engines.shots.manifest``; this module subclasses that
engine's :class:`~pythontk.ShotManifest` and overrides only its scene hooks:

- ``_resolve_fps`` → ``cmds.currentUnit`` (via :class:`AudioUtils`);
- ``_measure_audio`` → source-path / registered-track probe against scene FPS;
- ``_audio_grow_duration`` → the Maya-bound ``behaviors.compute_duration``;
- name resolution → the store's ``resolve_member`` (one transform's long DAG
  name -- exactly, else a namespaced reference by its leaf; several are
  ambiguous), which the engine's ``_resolve_object`` asks;
- ``_discover_scene_objects`` / ``_filter_to_animated`` → animCurve walks;
- assess seams (``_object_exists`` / ``_verify_behavior`` / ``_keyframe_range``
  / ``_audio_exists``) → ``cmds`` / audio-track queries;
- the placing hooks (``_placement_scene`` / ``_placement_target`` measure the
  scene, ``_make_helper`` / ``_pose_helper`` make or move what
  ``ptk.ManifestPlacement.plan`` says, ``_helper_pose`` reads one back) → the
  camera (a picture's) or locator (a viewpoint's, a pointer's) a placing row
  happens at, made where the scene has none;
- ``_ensure_state`` → the Emissive Groups model: the group a row's Target
  wears gets the tool's default states where it has none, so a ``set`` row's
  state is one the delivery carries;
- ``apply_behaviors`` / ``_apply_one`` → :func:`behaviors.apply_to_shots` /
  ``apply_behavior`` keying fades, highlights and audio onto each shot's
  objects from the scene's effect recipe (``store.effect_recipe``);
- ``_key_samples`` / ``_delete_keys`` → a behavior's anim-curve keys -- what a
  build claims as its own and releases;
- ``_placed_clip_keys`` → a track's clip keys exactly where a build puts
  them (adopted when no claim covers them);
- ``rewire_audio`` → the audio compositor sync;
- ``_sequencer`` → Maya's ``ShotSequencer``, which ``insert_planned`` inserts
  through: the shots an insert moves take their keys and audio with them.

The pure model classes (:class:`BuilderStep`, :class:`ColumnMap`,
:class:`ManifestModel`, …) are re-exported so existing
``mayatk.anim_utils.shots.shot_manifest._shot_manifest`` imports keep working;
CSV/behavior helpers are called as ``ManifestModel.parse_csv`` etc.
"""

import contextlib
import functools
import logging
from typing import Callable, Dict, List, Optional, Tuple

import pythontk as ptk
from pythontk.core_utils.engines.shots.manifest.manifest_model import (  # noqa: F401 — re-exports
    Action,
    AUDIO_PLACEHOLDER_DURATION,
    BuilderObject,
    BuilderStep,
    ColumnMap,
    DEFAULT_FIT_MODE,
    DEFAULT_INITIAL_SHOT_LENGTH,
    FitMode,
    ManifestModel,
    ObjectStatus,
    PlannedShot,
    ShotPairing,
    StepStatus,
    _ResolvedColumns,
)

from pythontk.core_utils.engines.shots.manifest.manifest_engine import (
    ShotManifest as _EngineShotManifest,
)

from mayatk.anim_utils.shots._shots import ShotStore

# Re-exported so ``from ._shot_manifest import Detection`` keeps working for the
# slots layer (region-detection type lives canonically in ``_shots``).
from mayatk.anim_utils.shots._shots import Detection  # noqa: F401

# Imported at module scope (not deferred like the other AudioUtils uses) so tests
# can patch ``_shot_manifest.AudioUtils`` as the seam for ``_default_audio_exists``.
from mayatk.audio_utils._audio_utils import AudioUtils

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Maya audio measurement (shared by the class hook and the module facades)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shot-region detection  (canonical implementation lives in _shots)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class _ShotManifestInternal(object):
    """Internal helpers for ShotManifest."""

    @staticmethod
    def _measure_audio_obj(obj: BuilderObject, fps: float) -> Optional[float]:
        """Length in frames of *obj*'s audio source (path or registered track)."""
        from mayatk.anim_utils.shots.shot_manifest.behaviors._behaviors import Behaviors

        src = getattr(obj, "source_path", "") or ""
        if not src:
            src = Behaviors._track_source_path(getattr(obj, "name", "") or "")
        if not src:
            return None
        try:
            frames, _ = AudioUtils.audio_duration_frames(src, fps)
        except Exception as exc:
            log.debug("audio duration probe failed for %r: %s", obj.name, exc)
            return None
        return float(frames) if frames > 0 else None

    @staticmethod
    def _shape_bounds(node) -> Optional[Tuple[List[float], List[float]]]:
        """The world box ``(low, high)`` of what *node* (a node, or several) shows: its
        geometry and what is under it, not the helpers riding it (a locator or a camera
        made for an earlier row counts in ``exactWorldBoundingBox`` of the node, and moved
        the next one's aim); ``None`` where nothing under it has a shape."""
        import maya.cmds as _cmds

        shapes = _cmds.listRelatives(
            node,
            allDescendents=True,
            fullPath=True,
            noIntermediate=True,
            type=("mesh", "nurbsSurface", "nurbsCurve", "subdiv"),
        )
        if not shapes:
            return None
        box = _cmds.exactWorldBoundingBox(shapes)
        return box[:3], box[3:]

    @staticmethod
    def _scene_fps() -> float:
        """Scene FPS, or 24 when Maya is unavailable."""
        try:
            return float(AudioUtils.get_fps())
        except Exception:
            return 24.0


class ShotManifest(_EngineShotManifest, _ShotManifestInternal):
    """:class:`pythontk.ShotManifest` with the scene hooks bound to Maya.

    Only the DCC-reaching hooks are overridden; the planner
    (``update`` / ``_compute_plan`` / ``_execute_plan``), the ``sync``
    orchestrator, and ``assess`` are inherited unchanged from the pure engine.
    """

    # ---- scene hooks -------------------------------------------------------

    def _resolve_fps(self) -> float:
        """Return scene FPS, or 24 when Maya is unavailable.

        Cached per instance; cleared at the top of ``update`` so a
        single build call queries ``cmds.currentUnit`` once instead of
        twice per shot.
        """
        if self._fps_cache is not None:
            return self._fps_cache
        self._fps_cache = _ShotManifestInternal._scene_fps()
        return self._fps_cache

    def _measure_audio(self, obj: BuilderObject) -> Optional[float]:
        """Audio-clip length in frames via source path or registered track."""
        return _ShotManifestInternal._measure_audio_obj(obj, self._resolve_fps())

    def _sequencer(self):
        """Maya's ``ShotSequencer``: an insert moves the later shots' keys and
        audio with them.  Imported on use, like the store edits that need it."""
        from mayatk.anim_utils.shots.shot_sequencer._shot_sequencer import (
            ShotSequencer,
        )

        return ShotSequencer(store=self.store)

    def _audio_grow_duration(self, audio_objs: List[BuilderObject]) -> float:
        """Content-driven duration for an existing audio step.

        Routes through the Maya-bound ``behaviors.compute_duration`` (which
        resolves registered track paths and probes files itself) — imported
        lazily from the package, the established mock seam.
        """
        from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors

        return Behaviors.compute_duration(audio_objs, fallback=0.0)

    # ---- behavior application / audio rewire ------------------------------

    def apply_behaviors(self) -> Dict[str, list]:
        """Apply detected behaviors to Maya objects (fades, highlights, audio
        clips), each keyed from the scene's effect recipe.

        Lazy package imports preserve the ``...behaviors.apply_behavior`` /
        ``...behaviors.apply_to_shots`` mock seams.
        """
        from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors

        # Shots a build keeps (locked, or edited by hand) get no behavior
        # pass, and behavior types turned off or marked are neither keyed nor
        # released (``sync`` marks the marked ones).
        return Behaviors.apply_to_shots(
            self._behavior_shots(),
            apply_fn=functools.partial(
                Behaviors.apply_behavior, recipe=self.recipe, fps=self._resolve_fps()
            ),
            store=self.store,
            resolve_fn=lambda name: self._resolve_object(name)[0],
            conflict_fn=lambda node, b, s, e: bool(self.unowned_keys(node, b, s, e)),
            release_fn=lambda shot, name, b: self.release_authored(
                shot.shot_id, name, b
            ),
            skip_behaviors=self.unkeyed_behaviors,
        )

    @staticmethod
    def rewire_audio(tracks: Optional[List[str]] = None) -> Dict[str, List[str]]:
        """Reconcile managed DG audio nodes with keyed track state.

        Delegates to :func:`mayatk.audio_utils.compositor.sync`.  Safe
        to call any time — after a build, after Graph Editor marker
        edits, or standalone from the UI.

        Parameters:
            tracks: When provided, limit reconciliation to these
                ``track_id`` values.  Default: full scan.

        Returns:
            ``{"created": [...], "updated": [...], "deleted": [...]}``
            of DG audio node names, or empty lists if Maya is
            unavailable.
        """
        try:
            from mayatk.audio_utils.compositor import Compositor

            return Compositor.sync(tracks=tracks)
        except Exception as exc:
            log.debug("rewire_audio failed: %s", exc)
            return {"created": [], "updated": [], "deleted": []}

    # ---- assess seams ------------------------------------------------------

    def _object_exists(self, name: str) -> bool:
        import maya.cmds as _cmds

        return _cmds.objExists(name)

    def _verify_behavior(
        self,
        obj: str,
        behavior: str,
        start: float,
        end: float,
        anchor_override: Optional[float] = None,
    ) -> bool:
        # Lazy package import — the established ``...behaviors.verify_behavior``
        # mock seam.
        from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors

        return Behaviors.verify_behavior(
            obj,
            behavior,
            start,
            end,
            anchor_override=anchor_override,
            recipe=self.recipe,
            fps=self._resolve_fps(),
        )

    def _keyframe_range(self, obj_name: str) -> Optional[Tuple[float, float]]:
        return self._default_keyframe_range(obj_name)

    def _audio_exists(self, name: str) -> bool:
        return self._default_audio_exists(name)

    # ---- behavior-key ownership seams --------------------------------------

    def _key_samples(
        self, obj: str, behavior: str, start: float, end: float
    ) -> List[Tuple[str, float]]:
        """Keys in ``[start, end]`` on the plugs *behavior* keys on *obj*
        (``Behaviors._behavior_plugs``), by anim-curve name."""
        import maya.cmds as _cmds
        from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors

        out: List[Tuple[str, float]] = []
        for plug in Behaviors._behavior_plugs(obj, behavior):
            for crv in _cmds.keyframe(plug, q=True, name=True) or []:
                for t in _cmds.keyframe(crv, q=True, time=(start, end), tc=True) or []:
                    out.append((crv, t))
        return out

    def _delete_keys(self, curve: str, times: List[float]) -> None:
        import maya.cmds as _cmds

        if not _cmds.objExists(curve):
            return
        for t in times:
            _cmds.cutKey(curve, time=(t - 1e-3, t + 1e-3), clear=True)

    def _placed_clip_keys(
        self, name: str, start: float, end: float
    ) -> List[Tuple[str, float]]:
        """The track's ON key at *start* and its first OFF key after it, when
        both sit where a build places them (the ``audio_clip`` verification's
        rule); ``[]`` otherwise."""
        try:
            tid = AudioUtils.normalize_track_id(name)
            if not AudioUtils.has_track(tid):
                return []
            keys = AudioUtils.read_keys(tid)
            curve = AudioUtils.track_curve(tid)
        except Exception:
            return []
        on = next(
            (f for f, v in keys if abs(f - start) < 0.5 and int(round(v)) >= 1), None
        )
        if on is None or not curve:
            return []
        off = next(
            (f for f, v in keys if on < f <= end + 0.5 and int(round(v)) == 0),
            None,
        )
        return [(curve, on)] + ([(curve, off)] if off is not None else [])

    def _is_asset_candidate(self, name: str) -> bool:
        """A transform a doc would list: not a joint/IK node, camera or light."""
        import maya.cmds as _cmds

        if not _cmds.objExists(name):
            return False
        if _cmds.nodeType(name) in ("joint", "ikHandle", "ikEffector"):
            return False
        for shape in _cmds.listRelatives(name, shapes=True, fullPath=True) or []:
            kind = _cmds.nodeType(shape)
            classes = " ".join(_cmds.getClassification(kind) or ())
            if kind == "camera" or "light" in classes:
                return False
        return True

    def _apply_one(self, node: str, behavior: str, start: float, end: float, **kwargs):
        from mayatk.anim_utils.shots.shot_manifest.behaviors import Behaviors

        return Behaviors.apply_behavior(node, behavior, start, end, **kwargs)

    def _ensure_state(self, target: str, state: str) -> Tuple[str, str]:
        """Make sure the emissive groups *target* wears have the state *state*:
        ``EmissiveGroups.ensure_state`` of the groups whose faces lie on
        *target* or under it (``EmissiveGroups.groups_on``; the indicator's own
        material per group) -- blendertk's twin.

        Returns:
            ``EmissiveGroups.ensure_state``'s ``(outcome, why)``, or
            ``("skipped", why)`` where *target* is not one node of the scene.
        """
        import maya.cmds as _cmds
        from mayatk.mat_utils.emissive_groups import EmissiveGroups

        node, reason = self._resolve_object(target)
        found = _cmds.ls(node, long=True) if reason == "found" else []
        if len(found) != 1:
            return "skipped", "it is not one node of the scene"
        under = found + (_cmds.listRelatives(found[0], allDescendents=True, type="transform", fullPath=True) or [])
        return EmissiveGroups.ensure_state(EmissiveGroups.groups_on(under), state)

    @contextlib.contextmanager
    def _placing(self):
        """The playhead and the selection as they were, once the helpers are placed."""
        import maya.cmds as _cmds

        was = _cmds.currentTime(query=True)
        selected = _cmds.ls(selection=True, long=True) or []
        try:
            yield
        finally:
            _cmds.currentTime(was, update=True)
            kept = _cmds.ls(selected, long=True) if selected else []  # what of it the scene still holds
            if kept:
                _cmds.select(kept, replace=True)
            else:
                _cmds.select(clear=True)

    def _placement_scene(self, frame: Optional[float]) -> "ptk.PlacementScene":
        """The scene at *frame*, in Maya's internal unit -- the rays' (``MFnMesh``:
        centimeters, whatever the scene's unit): its up axis, its floor (the lowest
        point of everything it shows: a part's own group may start above it) and
        rays through every mesh it shows then (``ptk.SpotPlacement``: a picture
        stands where its part is seen, never behind what hides it)."""
        import maya.cmds as _cmds
        from mayatk.core_utils.units import Units
        from mayatk.core_utils.mesh_rays import MeshRays

        if frame is not None:
            _cmds.currentTime(frame, update=True)
        up = 2 if _cmds.upAxis(query=True, axis=True) == "z" else 1
        k = Units.metres_per("working") / Units.INTERNAL_M  # a scene unit in the internal one
        shown = [n for n in _cmds.ls(assemblies=True, long=True) or [] if n not in ("|persp", "|top", "|front", "|side")]
        floor = self._shape_bounds(shown) if shown else None
        meshes = list(dict.fromkeys(_cmds.listRelatives(_cmds.ls(type="mesh", noIntermediate=True, visible=True, long=True) or [], parent=True, fullPath=True) or []))
        return ptk.PlacementScene(
            up=up,
            unit=1.0 / Units.INTERNAL_M,
            scale=1.0 / k,
            floor=floor[0][up] * k if floor else None,
            rays=MeshRays().rays(meshes) if meshes else None,
        )

    def _placement_target(self, target: str, scene: "ptk.PlacementScene") -> Optional["ptk.PlacementTarget"]:
        """*target* and its delivery (its top-level ancestor) by their world bounds,
        scaled into *scene*'s unit -- a target with no shape under it (an empty
        group) a point where it stands -- with the meshes under it as the rays'
        owners that are it; ``None`` where it is not one node of the scene."""
        import maya.cmds as _cmds

        node, reason = self._resolve_object(target)
        found = _cmds.ls(node, long=True) if reason == "found" else []
        if len(found) != 1:
            return None
        part = found[0]
        delivery = "|" + part.split("|")[1]
        here = _cmds.xform(part, query=True, worldSpace=True, rotatePivot=True)
        box = self._shape_bounds(part) or (here, here)
        whole = self._shape_bounds(delivery) or box
        k = 1.0 / scene.scale

        def scaled(bounds):
            return tuple([c * k for c in corner] for corner in bounds)

        owners = [m for m in getattr(scene.rays, "owners", None) or () if m == part or str(m).startswith(part + "|")]
        return ptk.PlacementTarget(part, delivery, scaled(box), scaled(whole), owners)

    def _target_problem(self, target: str) -> str:
        """Why no helper is placed by *target*: it is not one node of the scene."""
        _node, reason = self._resolve_object(target)
        if reason == "ambiguous":
            return "several nodes of the scene answer to '%s': name it by the end of its path that tells it apart" % target
        return "" if reason == "found" else "'%s' is not in the scene" % target

    def _make_helper(self, name: str, plan: "ptk.HelperPlan") -> Optional[str]:
        """A camera (a picture's) or a locator (a viewpoint's, an arrow's) named
        *name*, as *plan* says: its world matrix, then made a child of what it
        rides with that pose kept.  A camera's lens gives
        ``ManifestPlacement.VIEW_ANGLE`` over its film's height.  A helper it
        could not finish is removed.

        Returns:
            The helper's name.
        """
        import maya.cmds as _cmds
        from mayatk.rig_utils._rig_utils import RigUtils

        made = None
        try:
            if plan.kind == "camera":
                # Named after it is made: `camera -name CAM_A01` makes CAM_A1 (it reads the digits as a count).
                made = _cmds.rename(_cmds.camera()[0], name)
                shape = _cmds.listRelatives(made, shapes=True, fullPath=True)[0]
                film = _cmds.getAttr(shape + ".verticalFilmAperture") * 25.4  # inches, as Maya keeps a film back
                _cmds.setAttr(shape + ".focalLength", ptk.ManifestPlacement.focal_length(film))
            else:
                made = RigUtils.create_locator(name=name, size=plan.size)
            _cmds.xform(made, worldSpace=True, matrix=self._internal_matrix(plan))
            # Parented as the scene stands at its step: it rides its part from there.
            made = _cmds.parent(made, plan.rides)[0]
        except Exception:
            if made and _cmds.objExists(made):
                _cmds.delete(made)
            raise
        return made.split("|")[-1]

    @staticmethod
    def _internal_matrix(plan: "ptk.HelperPlan") -> List[float]:
        """*plan*'s world matrix as ``xform -matrix`` reads one: its position in
        Maya's internal centimeters, whatever the scene's unit."""
        from mayatk.core_utils.units import Units

        k = Units.metres_per("working") / Units.INTERNAL_M
        matrix = plan.matrix
        matrix[12:15] = [c * k for c in plan.position]
        return matrix

    def _pose_helper(self, name: str, plan: "ptk.HelperPlan") -> bool:
        """Helper *name* put where *plan* says, under the parent it has now."""
        import maya.cmds as _cmds

        found = _cmds.ls(name, long=True, type="transform") or []
        if len(found) != 1:
            return False
        _cmds.xform(found[0], worldSpace=True, matrix=self._internal_matrix(plan))
        return True

    def _helper_pose(self, name: str) -> Optional[List[float]]:
        """Helper *name*'s matrix under its parent (``xform -objectSpace``)."""
        import maya.cmds as _cmds

        found = _cmds.ls(name, long=True, type="transform") or []
        if len(found) != 1:
            return None
        return [float(c) for c in _cmds.xform(found[0], query=True, objectSpace=True, matrix=True)]

    # ---- scene walks (animCurve acquisition) -------------------------------

    def _discover_scene_objects(
        self,
        start: float,
        end: float,
        exclude_names: set,
    ) -> List[str]:
        """Find transform nodes with non-flat standard-attribute animation in [start, end].

        Only objects with animation on standard transform/visibility
        attributes whose values actually change (variance > 1e-4) are
        returned.  Objects with flat keys or animated exclusively on
        custom attributes (e.g. ``audio_trigger``) are treated as
        boundary markers and excluded.

        What *exclude_names* -- the step's doc names and its shot's members
        as stored -- names is left out (``ShotStore.name_pairs`` through the
        store's host: a bare leaf every transform of it, a path's tail those
        it ends, a long name itself), as blendertk's twin does.

        The curve-to-transform mapping is built once per assess cycle and
        cached on ``self._animated_transforms`` to avoid redundant
        ``ls``/``listConnections`` calls when multiple steps are checked.
        """
        try:
            import maya.cmds  # noqa: F401 — availability probe
        except ImportError:
            return []

        animated = self._transform_curve_map()
        known = {member for _name, member in ShotStore.name_pairs(exclude_names, animated, self.store.host)}

        found: list = []
        for obj in sorted(animated):
            if obj in known:
                continue
            if any(
                self._curve_varies_in_range(crv, start, end) for crv in animated[obj]
            ):
                found.append(obj)

        return found

    def _transform_curve_map(self) -> Dict[str, List[str]]:
        """Transform → standard-attr anim-curves map, cached per cycle.

        Building this map walks every animCurve in the scene, so it is
        computed at most once per assess/update cycle (both entry points
        clear ``self._animated_transforms``) and shared by every
        per-step animation check.
        """
        if self._animated_transforms is None:
            from mayatk.anim_utils.shots._shots import Detection

            self._animated_transforms = Detection._map_standard_curves_to_transforms()
        return self._animated_transforms

    def _curve_varies_in_range(self, crv: str, start: float, end: float) -> bool:
        """True if *crv*'s value varies by >1e-4 within ``[start, end]``.

        Each curve's full (times, values) arrays are queried from Maya
        once per assess/update cycle and range checks are evaluated in
        Python — S steps × C curves used to mean S×C ranged
        ``cmds.keyframe`` calls; now it's C.
        """
        if self._curve_data is None:
            self._curve_data = {}
        data = self._curve_data.get(crv)
        if data is None:
            import maya.cmds as cmds

            times = cmds.keyframe(crv, q=True, timeChange=True) or []
            values = cmds.keyframe(crv, q=True, valueChange=True) or []
            data = self._curve_data[crv] = (times, values)
        times, values = data
        window = [v for t, v in zip(times, values) if start <= t <= end]
        return bool(window) and (max(window) - min(window)) > 1e-4

    def _filter_to_animated(
        self, objects: List[str], start: float, end: float
    ) -> List[str]:
        """Return only objects that have standard-attribute animation in [start, end].

        Objects animated exclusively on custom attributes (e.g.
        ``audio_trigger``) are treated as boundary markers and excluded.
        """
        if not objects:
            return []

        try:
            import maya.cmds  # noqa: F401 — availability probe
        except ImportError:
            return objects

        transform_curves = self._transform_curve_map()
        result = []
        for obj in objects:
            crvs = transform_curves.get(obj)
            if crvs and any(
                self._curve_varies_in_range(crv, start, end) for crv in crvs
            ):
                result.append(obj)
        return result

    # ---- default seam implementations (kept as named statics for tests) ----

    @staticmethod
    def _default_audio_exists(name: str) -> bool:
        """Return True if *name* is either a registered audio_clips track
        on the canonical carrier, or an audio DG node in the scene.

        The audio_clips workflow registers tracks (attr + file_map) before
        any DG node exists — DG nodes are produced lazily by the compositor
        from keyed start frames.  Checking only for DG nodes would flag
        loaded-but-unkeyed tracks as missing and block the manifest build
        that is supposed to key them.
        """
        try:
            import maya.cmds as cmds

            try:
                if AudioUtils.is_registered(name):
                    return True
            except Exception:
                pass

            matches = cmds.ls(name, type="audio") or []
            if len(matches) > 1:
                log.warning(
                    "Multiple audio nodes match '%s': %s — using first.",
                    name,
                    matches,
                )
            return bool(matches)
        except Exception:
            return False

    @staticmethod
    def _default_keyframe_range(obj_name: str) -> Optional[Tuple[float, float]]:
        """Query the full keyframe time range for an object in Maya."""
        try:
            import maya.cmds as cmds

            times = cmds.keyframe(obj_name, q=True, tc=True)
            if times:
                return (min(times), max(times))
        except Exception:
            pass
        return None

    # ---- from_csv ----------------------------------------------------------

    @classmethod
    def from_csv(
        cls,
        filepath: str,
        store: Optional[ShotStore] = None,
        columns: Optional[ColumnMap] = None,
        post_process: Optional[Callable[[BuilderStep], None]] = None,
    ) -> Tuple["ShotManifest", List[BuilderStep]]:
        """Convenience: parse a CSV and return a ready-to-build engine.

        The default store is the active one (:meth:`ShotStore.active`, which
        installs Maya's scene persistence through the store's host).

        Parameters:
            filepath: Path to the CSV file.
            store: Optional existing ``ShotStore`` to populate.
                If ``None``, the active Maya store is used.
            columns: Column index mapping.
            post_process: Optional callable invoked on each step after
                assembly.

        Returns:
            ``(builder, steps)`` tuple. Call ``builder.sync(steps)`` to
            execute.
        """
        steps = ManifestModel.parse_csv(filepath, columns, post_process=post_process)
        st = store or ShotStore.active()
        return cls(st, source=filepath), steps  # its sheet: the modes the scene keeps for it
