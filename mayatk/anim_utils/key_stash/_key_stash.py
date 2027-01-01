# !/usr/bin/python
# coding=utf-8
"""Key Stash — park keyframes outside the working animation, retrieve later (Maya).

**Storage.** A stashed curve is a DUPLICATE of the live animCurve trimmed to
the stashed keys, left UNCONNECTED, locked against *Optimize Scene Size*, and
kept alive through a message-multi registry on ``data_internal`` (the carrier
SmartBake parks its curves on).  An unconnected animCurve evaluates nothing
and belongs to no export set, so a clip that is never retrieved has zero
effect on the scene or on an FBX/GLB.  Verified live (Maya 2025): evaluation
identical to a plain delete, absent from the FBX with bake-complex on and off,
survives Optimize Scene Size and save/reopen.

Why not a muted animation layer: layer membership permanently inserts
animBlendNodes on every member attribute, one layer per clip litters the Layer
Editor, and there is no Blender twin.  The layer IS the right tool for the
transient preview (:meth:`AnimUtils.create_preview_layer`), where its
lifetime is the preview's.

**Record.** The clip manifest (:class:`pythontk.KeyStash`) rides
``data_internal.key_stash`` as JSON through :class:`MayaScenePersistence`,
beside the shot store's channel.  Copy-before-cut: the manifest and the stash
nodes exist before a single live key is removed.

**Host.** The store is pythontk's, written once; :class:`MayaKeyStashHost` is
what it asks of Maya (a :class:`pythontk.KeyStashHost`: the persistence, the
scene clock, the deferred flush, the undo chunk and the in-chunk write, the
reconcile, the script jobs).  :class:`KeyStash` binds it and adds the scene
operations; it overrides nothing.

**Retrieve.** Curve-first: keys paste back onto the very curve node they left
(a layered curve that still exists needs no special casing); if that curve is
gone (Maya deletes an animCurve that loses its last key) they paste into the
blend-node socket it left when the channel is layered -- so they land on THEIR
layer, not whichever is active -- else onto the recorded plug, which recreates
it.  Objects are tracked by UUID + name, so a
rename in between is harmless; a deleted object keeps the record so the clip
can later be retrieved onto another target.
"""

import copy
from typing import Any, Callable, ContextManager, Dict, List, Optional, Sequence, Tuple

try:
    import maya.cmds as cmds
except Exception:
    cmds = None

import pythontk as ptk

from mayatk.anim_utils._anim_utils import AnimUtils
from mayatk.anim_utils.shots._detection import Detection
from mayatk.anim_utils.shots._shots import MayaScenePersistence, MayaShotsHost
from mayatk.anim_utils.smart_bake.bake_session import (
    BakeSessionStore,
    _BakeSessionStoreInternal,
)
from mayatk.core_utils._core_utils import CoreUtils


class _KeyStashInternal(object):
    """Scene-side helpers for :class:`KeyStash`."""

    #: message-multi attr on the stash registry node keeping the parked curves
    #: alive (``BakeSessionStore.REGISTRY_NODE`` -- never ``data_internal``).
    REGISTRY_ATTR = "key_stash_curves"
    STASH_SUFFIX = "__keyStash"
    PREVIEW_LAYER = "keyStashPreview"
    #: ``pasteKey -option`` values a retrieve accepts.
    PASTE_OPTIONS = ("merge", "replace", "insert")

    @staticmethod
    def _plug_of(curve: str) -> Optional[str]:
        """The scene plug *curve* ultimately drives (through conversion / blend nodes)."""
        for attr, node in Detection.terminal_destinations(curve):
            if attr and attr != "message":
                return f"{node}.{attr}"
        return None

    @staticmethod
    def _blend_socket(curve: str) -> Optional[str]:
        """The animBlendNode input *curve* feeds, or ``None`` for a plain curve.

        A layered channel's curves plug into an animBlendNode (``inputA`` for
        the base animation, ``inputB`` for the layer).  Maya deletes a curve
        that loses its last key, and a paste onto the channel afterwards
        lands on whichever layer is "best" at the time -- a paste to the base
        by ``animLayer`` silently does nothing -- so the record keeps the
        socket and retrieve pastes there, recreating the curve where it was.
        """
        for dst in (
            cmds.listConnections(f"{curve}.output", d=True, s=False, plugs=True) or []
        ):
            if cmds.nodeType(dst.split(".")[0]).startswith("animBlendNode"):
                return dst
        return None

    @staticmethod
    def _holds_a_mute(curve: str, times: Sequence[float]) -> bool:
        """Whether cutting *times* takes the last key of *curve*, a muted
        channel's: Maya deletes the curve and the mute with it, so nothing
        would put the mute, or the value it holds, back."""
        return len(times) == cmds.keyframe(curve, q=True, keyframeCount=True) and bool(
            cmds.listConnections(f"{curve}.output", d=True, s=False, type="mute")
        )

    @staticmethod
    def _long_name(node: str) -> str:
        found = cmds.ls(node, long=True) or []
        return found[0] if found else str(node)

    @staticmethod
    def _range_key_times(
        curves: Sequence[str], start: float, end: float
    ) -> Dict[str, List[float]]:
        """``{curve: [times]}`` for keys inside ``[start, end]`` (inclusive)."""
        out: Dict[str, List[float]] = {}
        for crv in curves:
            times = cmds.keyframe(crv, query=True, time=(start, end), timeChange=True)
            if times:
                out[crv] = sorted(set(times))
        return out

    @staticmethod
    def _filter_by_attributes(
        curves: Sequence[str], attributes: Sequence[str]
    ) -> List[str]:
        """Keep the curves whose driven plug is one of *attributes*.

        Any spelling: long or short, and any case -- ``_plug_attr_names``
        answers lowercased, so the caller's side is lowered to meet it.
        Comparing it as given made every attribute-scoped stash a no-op.
        """
        wanted = {str(a).lower() for a in attributes}
        kept = []
        for crv in curves:
            plug = _KeyStashInternal._plug_of(crv)
            if plug and not AnimUtils._plug_attr_names(plug).isdisjoint(wanted):
                kept.append(crv)
        return kept

    @classmethod
    def _stash_curve(
        cls, curve: str, times: Sequence[float], plug: str
    ) -> Dict[str, Any]:
        """Duplicate *curve*, keep only *times*, register + lock the copy.

        Returns the clip's curve record (``times`` for the engine; ``curve`` /
        ``plug`` / ``stash`` rename-safe refs for this adapter).  *plug* is the
        channel the curve drives (the caller has already resolved it).
        """
        dup = cmds.duplicate(curve, name=f"{curve}{cls.STASH_SUFFIX}")[0]
        cls._cut_times(dup, times, others=True)
        registry = _BakeSessionStoreInternal._ensure_stash_registry(cls.REGISTRY_ATTR)
        cmds.connectAttr(
            f"{dup}.message", f"{registry}.{cls.REGISTRY_ATTR}", nextAvailable=True
        )
        cmds.lockNode(dup, lock=True)
        rec: Dict[str, Any] = {
            "times": [float(t) for t in times],
            "curve": BakeSessionStore.node_ref(curve),
            "plug": BakeSessionStore.plug_ref(plug),
            "stash": BakeSessionStore.node_ref(dup),
        }
        socket = cls._blend_socket(curve)
        if socket:
            rec["socket"] = BakeSessionStore.plug_ref(socket)
        return rec

    @classmethod
    def _release_stash(cls, rec: Dict[str, Any]) -> Optional[str]:
        """Unlock + deregister a record's stash node; return it (``None`` if gone)."""
        node = BakeSessionStore.resolve_ref(rec.get("stash"))
        if not node:
            return None
        cmds.lockNode(node, lock=False)
        _BakeSessionStoreInternal._deregister(node)
        return node

    @classmethod
    def _delete_stash(cls, rec: Dict[str, Any]) -> bool:
        node = cls._release_stash(rec)
        if node:
            cmds.delete(node)
        return bool(node)

    @staticmethod
    def _cut_times(curve: str, times: Sequence[float], others: bool = False) -> None:
        """Cut *curve*'s keys at *times*, or every other one with *others*: each
        unbroken run of them in one call, since a cut costs the same for one key
        as for a thousand."""
        named = {round(float(t), 6) for t in times}
        run: List[float] = []
        for t in (*(cmds.keyframe(curve, query=True, timeChange=True) or []), None):
            if t is not None and (round(float(t), 6) in named) != others:
                run.append(t)
            elif run:
                cmds.cutKey(curve, time=(run[0], run[-1]), clear=True)
                run = []

    @staticmethod
    def _retrieve_target(rec: Dict[str, Any], target: Optional[str]) -> Optional[str]:
        """Where a record's keys paste back: explicit *target* plug, else the
        original curve node, else its blend-node socket, else the original
        plug.  ``None`` = nowhere."""
        plug_ref = rec.get("plug") or {}
        attr = plug_ref.get("attr")
        if target:
            if not attr:
                return None
            cand = f"{target}.{attr}"
            return cand if cmds.objExists(cand) else None
        curve = BakeSessionStore.resolve_ref(rec.get("curve"))
        if curve and cmds.nodeType(curve).startswith("animCurve"):
            return curve
        # The curve is gone: a layered channel's keys go back into the
        # blend-node socket they left, so they land on THEIR layer.
        socket = BakeSessionStore.resolve_plug(rec.get("socket"))
        if socket and cmds.objExists(socket):
            return socket
        plug = BakeSessionStore.resolve_plug(plug_ref)
        if plug and cmds.objExists(plug):
            return plug
        return None

    @staticmethod
    def _restore_curve_name(plug: str, rec: Dict[str, Any]) -> None:
        """Give the curve a paste just recreated on *plug* its recorded name.

        Maya names it after the plug -- right for ``cube.translateX``, wrong
        for a blend-node socket (``cube_translateX_lyr_inputA``).  A round
        trip should leave the scene's curve names as they were.
        """
        wanted = (rec.get("curve") or {}).get("name")
        made = cmds.listConnections(plug, s=True, d=False, type="animCurve") or []
        if wanted and made and made[0] != wanted and not cmds.objExists(wanted):
            cmds.rename(made[0], wanted)

    @staticmethod
    def _capture_playback() -> List[float]:
        return [
            cmds.playbackOptions(query=True, minTime=True),
            cmds.playbackOptions(query=True, maxTime=True),
        ]

    @staticmethod
    def _restore_playback(payload: Dict[str, Any]) -> None:
        rng = payload.get("playback")
        if rng and len(rng) == 2:
            cmds.playbackOptions(minTime=rng[0], maxTime=rng[1])

    @classmethod
    def _end_scene_preview(cls, payload: Dict[str, Any]) -> None:
        """Tear down the scene side of a preview whose record held *payload*:
        its override layer, and the time slider it clamped."""
        AnimUtils.remove_preview_layer(
            BakeSessionStore.resolve_ref(payload.get("layer"))
        )
        cls._restore_playback(payload)


class MayaKeyStashHost(object):
    """Maya's half of the key stash: the :class:`pythontk.KeyStashHost` the one
    :class:`pythontk.KeyStash` asks about the scene (:attr:`KeyStash.HOST`).
    Each member answers the pure default outside Maya (``maya.cmds`` absent).
    blendertk's ``BlenderKeyStashHost`` is its twin.
    """

    #: Maya keys keep real time when the scene's rate changes (curve keys live
    #: in ticks), so the stashed times rescale to follow them.
    keys_keep_time = True

    @staticmethod
    def persistence(store_cls: type) -> Optional[MayaScenePersistence]:
        """A :class:`MayaScenePersistence` on *store_cls*'s ``data_internal``
        channel, or ``None`` outside Maya."""
        if cmds is None:
            return None
        return MayaScenePersistence(attr_name=store_cls.ATTR_NAME, store_cls=store_cls)

    @staticmethod
    def store_state() -> None:
        """Nothing kept per store: ``evalDeferred`` coalesces Maya's writes."""
        return None

    @staticmethod
    def scene_fps() -> float:
        """The scene's frame rate (the shot store's reading; 24.0 outside Maya)."""
        return MayaShotsHost.scene_fps()

    @staticmethod
    def schedule_flush(store) -> None:
        """Coalesce rapid mutations into one deferred write (the shot store's)."""
        MayaShotsHost.schedule_flush(store)

    @staticmethod
    def undo_chunk(name: str) -> ContextManager[Any]:
        """One Maya undo chunk (:meth:`CoreUtils.undo_chunk`)."""
        return CoreUtils.undo_chunk(name)

    @staticmethod
    def save_in_step(backend, data: Dict[str, Any]) -> bool:
        """Write the record INTO the open undo chunk.

        ``MayaScenePersistence.save`` writes outside the undo queue unless told
        otherwise, and a record written there stayed behind: an undone Retrieve
        left its keys in a stash node the record no longer named (measured
        2026-09-15).  Another backend saves as usual (``False``).
        """
        if not isinstance(backend, MayaScenePersistence):
            return False
        backend.save(data, undoable=True)
        return True

    @staticmethod
    def reconcile(store) -> List[int]:
        """Drop the clips none of whose stash nodes still exist (an undone
        stash, a manual delete) and end a recorded preview's layer
        (``KeyStash.reconcile``); nothing outside Maya."""
        if cmds is None:
            return []
        # A scene saved before the registries left data_internal still parks
        # its clips there; the first reconcile moves them (a no-op after that).
        _BakeSessionStoreInternal._migrate_stash_registries()
        return store._reconcile_with(
            lambda rec: BakeSessionStore.resolve_ref(rec.get("stash")),
            _KeyStashInternal._end_scene_preview,
        )

    @staticmethod
    def script_jobs():
        """Maya's ``ScriptJobManager`` (``KeyStash.watch_undo`` subscribes
        through it)."""
        from mayatk.core_utils.script_job_manager import ScriptJobManager

        return ScriptJobManager.instance()


class KeyStash(ptk.KeyStash, _KeyStashInternal):
    """:class:`pythontk.KeyStash` bound to Maya (:class:`MayaKeyStashHost`),
    plus Maya's scene operations.

    ``KeyStash.active()`` installs :class:`MayaScenePersistence` on the
    ``key_stash`` channel, loads any clips saved in the scene, prunes records
    whose stash nodes are gone and tears down a preview left over from a save
    made mid-preview.

    The scene operations — :meth:`stash`, :meth:`retrieve`, :meth:`drop`,
    :meth:`preview`, :meth:`end_preview` — are each ONE undo chunk, and each
    writes the record inside it: an undo or redo moves the record with the
    scene edit it describes, and :meth:`active` re-reads a record it moved.
    """

    HOST = MayaKeyStashHost()
    #: The sources :meth:`stash_from` reads (the Key Stash panel's Source combo).
    STASH_SOURCES = ("selected_keys", "timeline_selection", "playback_range")

    # ---- scene-record crossings (``DataNodes.OWNERS``) -----------------

    @classmethod
    def discard_carrier(cls, carriers, other, ctx) -> None:
        """Another scene's parked clips were dropped: delete their parked
        curves, which nothing references any more, and reload the active
        stash, which may hold the clips -- a carrier the import adopted was
        this scene's own until the discard."""
        if ptk.SceneRecords.KEY_STASH not in other:
            return
        stash = other.get(ptk.SceneRecords.KEY_STASH) or {}
        deleted = sum(
            1
            for clip in stash.get("clips") or []
            for rec in clip.get("curves") or []
            if cls._delete_stash(rec)
        )
        if deleted:
            ctx.note(
                f"Key Stash: {deleted} parked curve(s) of the other scene deleted."
            )
        cls.invalidate()

    @classmethod
    def landed(cls, record: Dict[str, Any], find: Callable[[Any], Optional[str]]) -> Optional[Dict[str, Any]]:
        """*record*, the ``key_stash`` record of a file whose nodes an import made, told by those
        nodes, its parked copies kept by this scene's registry; ``None`` where nothing of it
        landed. A copy with no channel to go back to goes.

        Parameters:
            record: As the file holds it (``ptk.MaKeyStash``).
            find: ``find(ref) -> node``: what a node it names landed as, or ``None``.
        """
        out = copy.deepcopy(record)
        for clip in out.get("clips") or []:
            curves, objects = [], {}
            for rec in clip.get("curves") or []:
                attr = (rec.get("plug") or {}).get("attr")
                stash, node, live, socket = (find(rec.get(word)) for word in ("stash", "plug", "curve", "socket"))
                if stash is None:
                    continue
                ref = BakeSessionStore.node_ref
                if node is None or not attr or not cmds.objExists(f"{node}.{attr}"):
                    cls._delete_stash({"stash": ref(stash)})
                    continue
                refs = {"curve": live and ref(live), "plug": {**ref(node), "attr": attr}, "stash": ref(stash)}
                if socket:
                    refs["socket"] = {**ref(socket), "attr": rec["socket"]["attr"]}
                curves.append({"times": rec["times"], **refs})
                objects[cls._long_name(node)] = None
            clip.update(curves=curves, objects=list(objects))
        out["clips"] = [clip for clip in out.get("clips") or [] if clip["curves"]]
        kept_by = {
            node
            for clip in out["clips"]
            for rec in clip["curves"]
            for node in cmds.listConnections(f"{BakeSessionStore.resolve_ref(rec['stash'])}.message", source=False, type="network") or []
        }
        for node in kept_by - {_BakeSessionStoreInternal._registry_node()} if kept_by else ():
            _BakeSessionStoreInternal._migrate_stash_registries(node)
            cmds.delete(node)
        return out if out["clips"] else None

    # ---- operations ----------------------------------------------------

    def stash(
        self,
        objects: Optional[Sequence[str]] = None,
        time_range: Optional[Tuple[float, float]] = None,
        selected_keys: bool = False,
        attributes: Optional[Sequence[str]] = None,
        label: Optional[str] = None,
        source_shot_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        targets: Optional[Sequence[Tuple[str, Any, float, float]]] = None,
    ) -> Optional[ptk.StashedClip]:
        """Move keys off the working animation into a stored clip.

        Three selection sources, all of which produce exactly ONE clip:

        * *targets* — ``(object, attributes, start, end)`` scopes, each
          resolved on its own and merged.  For a caller that already knows
          the exact channels and spans it wants (the shot sequencer's Store
          Keys, over a key or clip selection) and wants them stored as one
          thing rather than one clip per channel.
        * ``selected_keys=True`` — the Graph Editor key selection, per curve
          (optionally narrowed to *objects*' curves).
        * otherwise *objects* (default: the scene selection) and *time_range*
          — every key inside the inclusive range, optionally only on
          *attributes*.

        The gap the keys leave is left as-is (neighbors interpolate across
        it, exactly as after Delete Keys); the shots system owns gap holds.

        Parameters:
            objects: Source objects (any name form).
            time_range: ``(start, end)`` frames, inclusive.
            selected_keys: Use the Graph Editor selection instead of a range.
            attributes: Channel names to restrict a range stash to.
            label: Clip name; defaults to ``"<object> <start>-<end>"``.
            source_shot_id: Shot the keys belong to, when driven from the shots
                system.
            metadata: Free-form extras stored on the clip.
            targets: ``(object, attributes, start, end)`` scopes, merged into
                one clip; *attributes* may be ``None`` for every channel.
                Takes precedence over the other two sources.

        Returns:
            The new clip, or ``None`` when the source held no keys.

        Raises:
            ValueError: Range mode without a range, or nothing to stash from.
        """
        if targets:
            # Every target carries its own object, channels and span, so a
            # set of unrelated scopes still resolves to one mapping — and
            # therefore to one clip.  Accumulated per curve because two
            # targets can legitimately name the same curve over spans that
            # touch or overlap.
            per_curve: Dict[str, set] = {}
            for obj, attrs, start, end in targets:
                crvs = AnimUtils.objects_to_curves([obj], through_blends=True)
                if attrs:
                    crvs = self._filter_by_attributes(crvs, attrs)
                for crv, times in self._range_key_times(
                    crvs, float(start), float(end)
                ).items():
                    per_curve.setdefault(crv, set()).update(times)
            mapping = {crv: sorted(ts) for crv, ts in per_curve.items() if ts}
        elif selected_keys:
            curves = (
                AnimUtils.objects_to_curves(list(objects), through_blends=True)
                if objects
                else None
            )
            mapping = AnimUtils.get_selected_key_times(curves)
        else:
            objects = list(objects) if objects else cmds.ls(selection=True, long=True)
            if not objects:
                raise ValueError("stash: no objects given or selected")
            if time_range is None:
                raise ValueError("stash: time_range is required unless selected_keys")
            curves = AnimUtils.objects_to_curves(objects, through_blends=True)
            if attributes:
                curves = self._filter_by_attributes(curves, attributes)
            mapping = self._range_key_times(
                curves, float(time_range[0]), float(time_range[1])
            )
        if not mapping:
            return None

        with self._undo_step("Store Keys"):
            records = []
            owners: List[str] = []
            shut = AnimUtils._locked_layer_curves(mapping)
            for curve, times in mapping.items():
                if curve in shut:
                    cmds.warning(
                        f"KeyStash.stash: {curve} is on {shut[curve]}, a locked "
                        "animation layer — skipped. Unlock it first"
                    )
                    continue
                plug = self._plug_of(curve)
                if plug is None:
                    cmds.warning(f"KeyStash.stash: {curve} drives nothing — skipped")
                    continue
                if self._holds_a_mute(curve, times):
                    cmds.warning(
                        f"KeyStash.stash: {plug} is muted — skipped: Maya drops the "
                        "mute with the channel's last key. Unmute it first"
                    )
                    continue
                owner = self._long_name(plug.partition(".")[0])
                if owner not in owners:
                    owners.append(owner)
                records.append(self._stash_curve(curve, times, plug))
            if not records:
                return None
            clip = self.add_clip(
                owners,
                records,
                label=label,
                source_shot_id=source_shot_id,
                metadata=metadata,
            )
            # Copy-before-cut: the manifest and the stash nodes are on disk-bound
            # state before a single live key goes.
            self._save_in_step()
            for rec in records:
                curve = BakeSessionStore.resolve_ref(rec["curve"])
                if curve:
                    self._cut_times(curve, rec["times"])
        return clip

    def retrieve(
        self,
        clip_id: int,
        at: Optional[float] = None,
        mode: str = "merge",
        target: Optional[str] = None,
    ) -> int:
        """Put a stored clip's keys back and forget the clip.

        Parameters:
            clip_id: The clip.
            at: Frame the clip's first key lands on; ``None`` = original frames.
            mode: ``"merge"`` (keys at the same time are replaced), ``"replace"``
                (existing keys inside the pasted range go), ``"insert"`` (later
                keys shift right) — ``pasteKey -option``.
            target: Paste onto this object's matching channels instead of the
                original (the original may be gone or renamed beyond recovery).

        Returns:
            Number of keys restored.  Records whose destination no longer
            exists, or refuses the paste, stay in the clip so it can be
            retrieved again or onto a *target*.

        Raises:
            KeyError: Unknown *clip_id*.  ValueError: unknown *mode*.
        """
        clip = self.get_clip(clip_id)
        if clip is None:
            raise KeyError(f"no stashed clip {clip_id}")
        if mode not in self.PASTE_OPTIONS:
            raise ValueError(f"mode must be one of {self.PASTE_OPTIONS}, got {mode!r}")
        if self.is_previewing(clip_id):
            self.end_preview()
        offset = self.offset_for(clip, at)
        restored = 0
        remaining: List[Dict[str, Any]] = []
        problems: List[str] = []
        with self._undo_step("Retrieve Stored Keys"):
            for rec in clip.curves:
                stash = BakeSessionStore.resolve_ref(rec.get("stash"))
                if stash is None:
                    problems.append(
                        f"stash node for {(rec.get('plug') or {}).get('name')} is gone"
                    )
                    continue
                dst = self._retrieve_target(rec, target)
                if dst is None:
                    remaining.append(rec)
                    problems.append(
                        f"{(rec.get('plug') or {}).get('name')}."
                        f"{(rec.get('plug') or {}).get('attr')} no longer exists — "
                        "record kept; retrieve onto a target"
                    )
                    continue
                times = [float(t) for t in rec.get("times", ())]
                if times:
                    cmds.copyKey(stash, time=(min(times), max(times)))
                    paste: Dict[str, Any] = {"option": mode}
                    if offset:
                        paste["timeOffset"] = offset
                    try:
                        cmds.pasteKey(dst, **paste)
                    except RuntimeError as exc:
                        # A refused paste (locked or referenced target)
                        # keeps its record and stash node; the rest of
                        # the clip still lands and the clip stays
                        # retrievable, instead of one bad channel
                        # aborting the chunk half-applied.
                        remaining.append(rec)
                        problems.append(f"{dst}: {str(exc).strip()} -- record kept")
                        continue
                    restored += len(times)
                    if target is None and "." in dst:
                        self._restore_curve_name(dst, rec)
                self._delete_stash(rec)
            if remaining:
                clip.curves = remaining
                self.mark_dirty()
            else:
                self.remove_clip(clip_id, kind="retrieved")
        for msg in problems:
            cmds.warning(f"KeyStash.retrieve: {msg}")
        return restored

    def drop(self, clip_id: int) -> None:
        """Discard a stored clip and delete its stash nodes.

        Raises:
            KeyError: Unknown *clip_id*.
        """
        clip = self.get_clip(clip_id)
        if clip is None:
            raise KeyError(f"no stashed clip {clip_id}")
        if self.is_previewing(clip_id):
            self.end_preview()
        with self._undo_step("Drop Stored Keys"):
            for rec in clip.curves:
                self._delete_stash(rec)
            self.remove_clip(clip_id, kind="dropped")

    def stash_from(self, source: str) -> Optional[ptk.StashedClip]:
        """:meth:`stash` the keys one of :attr:`STASH_SOURCES` names, read
        from the scene as it stands (the Key Stash panel's Store Keys).

        * ``"selected_keys"`` -- the Graph Editor key selection.
        * ``"timeline_selection"`` -- the selected objects' keys inside the
          time slider's drag-selected range.
        * ``"playback_range"`` -- theirs inside the playback range.

        Blender's twin reads the two ranges as its preview range and scene
        frame range.

        Returns:
            The new clip, or ``None`` when the source held no keys.

        Raises:
            ValueError: An unknown *source*, or one the scene can't answer yet
                (nothing selected, no drag-selected range), worded for the user.
        """
        if source not in self.STASH_SOURCES:
            raise ValueError(
                f"stash_from: source must be one of {self.STASH_SOURCES}, got {source!r}"
            )
        if source == "selected_keys":
            return self.stash(selected_keys=True)
        objects = cmds.ls(selection=True, long=True)
        if not objects:
            raise ValueError("Select the object(s) whose keys to store.")
        if source == "timeline_selection":
            time_range = AnimUtils.get_timeline_selection()
            if time_range is None:
                raise ValueError("Drag-select a range on the time slider first.")
        else:
            time_range = tuple(self._capture_playback())
        return self.stash(objects=objects, time_range=time_range)

    def select_clip_objects(self, clip_id: int) -> List[str]:
        """Select a stored clip's objects that still exist, replacing the
        selection (the Key Stash panel's double-click on a clip).

        Returns:
            The objects selected; empty, and the selection untouched, when
            none of them exists.

        Raises:
            KeyError: Unknown *clip_id*.
        """
        clip = self.get_clip(clip_id)
        if clip is None:
            raise KeyError(f"no stashed clip {clip_id}")
        present = [o for o in clip.objects if cmds.objExists(o)]
        if present:
            cmds.select(present, replace=True)
        return present

    # ---- preview -------------------------------------------------------

    def preview(
        self,
        clip_id: int,
        in_context: bool = True,
        set_playback_range: bool = True,
    ) -> str:
        """Play a stored clip on its objects without retrieving it.

        A transient override layer at the top of the stack carries the stash
        curves; the base animation is untouched and comes back when the
        preview ends.  Only one preview is active at a time.

        Parameters:
            clip_id: The clip.
            in_context: Gate the layer's weight to the clip's range so the base
                animation plays outside it.  ``False`` holds the clip's end
                poses outside its keys instead (isolated view).
            set_playback_range: Clamp the time slider to the clip's range
                (restored by :meth:`end_preview`).

        Returns:
            The preview layer node.

        Raises:
            KeyError: Unknown *clip_id*.  RuntimeError: nothing of the clip is
            still in the scene to preview on.
        """
        clip = self.get_clip(clip_id)
        if clip is None:
            raise KeyError(f"no stashed clip {clip_id}")
        if self.active_preview:
            self.end_preview()
        sources: Dict[str, str] = {}
        for rec in clip.curves:
            stash = BakeSessionStore.resolve_ref(rec.get("stash"))
            plug = BakeSessionStore.resolve_plug(rec.get("plug"))
            if stash and plug and cmds.objExists(plug):
                sources[plug] = stash
        if not sources:
            raise RuntimeError("preview: none of the clip's objects are in the scene")
        payload: Dict[str, Any] = {"in_context": bool(in_context)}
        with self._undo_step("Preview Stored Keys"):
            layer = AnimUtils.create_preview_layer(
                sources,
                gate=self.gate_range(clip) if in_context else None,
                name=self.PREVIEW_LAYER,
            )
            payload["layer"] = BakeSessionStore.node_ref(layer)
            if set_playback_range and clip.start is not None:
                payload["playback"] = self._capture_playback()
                cmds.playbackOptions(minTime=clip.start, maxTime=clip.end)
            self.set_preview(clip_id, payload)
        return layer

    def end_preview(self) -> bool:
        """Tear the preview layer down and restore the time slider.

        Returns:
            ``True`` if a preview was active.
        """
        if not self.active_preview:
            return False
        with self._undo_step("End Stored Keys Preview"):
            self._end_scene_preview(self.clear_preview())
        return True
