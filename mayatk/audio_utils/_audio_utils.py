# !/usr/bin/python
# coding=utf-8
"""Unified audio system for Maya scenes.

Core audio utilities: schema constants, track identity, carrier
discovery, file-map CRUD, FPS resolution, waveform helpers, and
per-track keyed-event primitives.

Companion modules provide orthogonal concerns:

- :mod:`.nodes`        — low-level DG audio-node primitives
- :mod:`.compositor`   — DG-node reconciliation from keyed state
- :mod:`.batch`        — undo-chunk + compositor-sync orchestration
- :mod:`.migrate`      — legacy schema migration
- :mod:`.segments` — segment discovery for sequencer / manifest
"""

import logging
import os
import re
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

import pythontk as ptk
from pythontk import AudioUtils as _PtkAudioUtils

from mayatk.node_utils.data_nodes import DataNodes


@dataclass
class TrackEvent:
    """One keyed play-event on a track.

    Attributes:
        track_id: Canonical track identifier.
        start: Frame of the ``value=1`` start key.
        stop: Frame of the optional ``value=0`` stop key, or ``None``
            when the clip plays through to the file duration.
    """

    track_id: str
    start: float
    stop: Optional[float] = None


try:  # guarded like every mayatk module: the surface must import without Maya
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:
    cmds = mel = None

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Module-level constants (importable without the class)
# ---------------------------------------------------------------------------

CARRIER_NODE: str = DataNodes.INTERNAL
"""Single carrier: the shared ``data_internal`` network node (SSoT:
:class:`mayatk.node_utils.data_nodes.DataNodes`)."""

ATTR_PREFIX: str = "audio_clip_"
"""Per-track keyed enum attrs have names of the form ``audio_clip_<track_id>``."""

FILE_MAP_ATTR: str = ptk.SceneRecords.AUDIO_FILE_MAP.key
"""Shared JSON map ``{track_id: path}`` on the carrier (the
``ptk.SceneRecords.AUDIO_FILE_MAP`` record)."""

MARKER_ATTR: str = "audio_node_source"
"""String attr stamped on compositor-produced DG audio nodes; value = track_id."""

LEGACY_CACHE_DIR_NAMES: Tuple[str, ...] = ("_maya_audio_cache", "_audio_cache")
"""Folders transcodes were cached in BESIDE their source before the one audio
cache (``ptk.AudioUtils.cache_dir_for``). Never written now; recognised so a
saved scene that still points into one keeps reading."""

RESERVED_TRACK_IDS: FrozenSet[str] = frozenset({"off", "none", ""})
"""Track IDs forbidden by design (clash with enum ``off`` value or empty)."""

_TRACK_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_DEFAULT_FPS: float = 24.0
_WAVEFORM_CACHE: Dict[str, List[Tuple[float, float]]] = {}


class AudioUtils(ptk.HelpMixin):
    """Unified audio system API for Maya scenes.

    Single source of truth for audio clips and game-event triggers:
    keyed enum attrs on ``data_internal`` (one per track), with DG
    ``audio`` nodes derived as a rendered view by the compositor.

    Design rule: no module outside ``audio_utils`` constructs audio
    attr names, parses audio data on the carrier, or writes audio
    scene data directly.
    """

    CARRIER_NODE = CARRIER_NODE
    ATTR_PREFIX = ATTR_PREFIX
    FILE_MAP_ATTR = FILE_MAP_ATTR
    MARKER_ATTR = MARKER_ATTR
    RESERVED_TRACK_IDS = RESERVED_TRACK_IDS

    # ------------------------------------------------------------------
    # The audio cache
    # ------------------------------------------------------------------

    @staticmethod
    def _cache_dirs_for(audio_path: str) -> List[str]:
        """Where a playable transcode of *audio_path* is cached, the folder
        new transcodes go first: ``ptk.AudioUtils.cache_dir_for`` -- the
        source's project ``cache/audio`` -- except that a source no marked
        project holds caches in the open SCENE's project (``cache/audio`` of
        ``DataNodes.scene_workspace``) when it has one, since the saved scene
        names the transcode: the per-user cache would be a path only this
        machine has. The per-user cache follows as a place to READ an older
        transcode, and is the one folder without a scene project.
        """
        default = _PtkAudioUtils.cache_dir_for(audio_path)
        if ptk.Workspace.find_containing(audio_path) is None:
            workspace = DataNodes.scene_workspace()
            if workspace is not None:
                scene = workspace.cache_dir("audio").replace("\\", "/")
                return [scene, default]
        return [default]

    # ------------------------------------------------------------------
    # Global settings
    # ------------------------------------------------------------------

    @staticmethod
    def get_snap_frames() -> bool:
        """Whether audio key writes snap to whole frames -- the scene's effect
        recipe (``audio_snap``), so the Audio Clips panel, a script and the
        Shot Manifest's build place a clip by one rule, saved with the scene."""
        try:
            store = DataNodes.owner(ptk.SceneRecords.SHOT_STORE.key)
            return bool(store.active().effect_recipe.audio_snap)
        except Exception:
            return bool(ptk.EffectRecipe().audio_snap)

    @staticmethod
    def set_snap_frames(value: bool) -> None:
        """Set the scene recipe's whole-frame snap for audio key writes.

        The shot store holds the recipe; it sits above this layer, so it is
        reached through the record owners (``DataNodes.owner``).

        Raises:
            RuntimeError: No shot store is available to hold it.
        """
        store = DataNodes.owner(ptk.SceneRecords.SHOT_STORE.key)
        if store is None:
            raise RuntimeError("No shot store to hold the scene's effect recipe.")
        store.active().update_effect_recipe(audio_snap=bool(value))

    snap_frames = property(
        lambda self: AudioUtils.get_snap_frames(),
        lambda self, v: AudioUtils.set_snap_frames(v),
    )

    # ------------------------------------------------------------------
    # Schema / Identity
    # ------------------------------------------------------------------

    @staticmethod
    def validate_track_id(track_id: str) -> None:
        """Raise ``ValueError`` if *track_id* violates schema rules."""
        if not isinstance(track_id, str):
            raise ValueError(f"track_id must be str, got {type(track_id).__name__}")
        if track_id in RESERVED_TRACK_IDS:
            raise ValueError(f"track_id {track_id!r} is reserved")
        if not _TRACK_ID_RE.match(track_id):
            raise ValueError(
                f"track_id {track_id!r} must match regex {_TRACK_ID_RE.pattern} "
                f"(lowercase alphanumeric + underscore, leading letter)"
            )

    @classmethod
    def normalize_track_id(cls, raw: str) -> str:
        """Derive a canonical ``track_id`` from arbitrary text.

        Rules: lowercase, non-alphanumeric → underscore, collapsed
        consecutive underscores, stripped leading/trailing underscores,
        leading digit → prefixed with ``t_``.
        """
        if not isinstance(raw, str):
            raise ValueError(f"raw must be str, got {type(raw).__name__}")
        s = raw.lower()
        s = re.sub(r"[^a-z0-9]+", "_", s)
        s = re.sub(r"_+", "_", s).strip("_")
        if not s:
            raise ValueError(f"cannot normalize {raw!r} to a valid track_id")
        if s[0].isdigit():
            s = "t_" + s
        if s in RESERVED_TRACK_IDS:
            raise ValueError(f"normalized track_id {s!r} is reserved")
        cls.validate_track_id(s)
        return s

    @classmethod
    def attr_for(cls, track_id: str) -> str:
        """Return the attr name for *track_id* (e.g. ``audio_clip_footstep``)."""
        cls.validate_track_id(track_id)
        return ATTR_PREFIX + track_id

    @classmethod
    def track_id_from_attr(cls, attr_name: str) -> str:
        """Inverse of :meth:`attr_for`.  Raise if *attr_name* lacks the prefix."""
        if not attr_name.startswith(ATTR_PREFIX):
            raise ValueError(
                f"attr {attr_name!r} does not start with prefix {ATTR_PREFIX!r}"
            )
        track_id = attr_name[len(ATTR_PREFIX) :]
        cls.validate_track_id(track_id)
        return track_id

    # ------------------------------------------------------------------
    # Carrier Discovery
    # ------------------------------------------------------------------

    @staticmethod
    def find_carriers() -> List[str]:
        """Return carriers holding audio data (``[CARRIER_NODE]`` or ``[]``)."""
        if cmds is None:
            return []
        if cmds.objExists(CARRIER_NODE):
            return [CARRIER_NODE]
        return []

    @staticmethod
    def list_track_attrs(carrier: str) -> List[str]:
        """List all per-track audio attrs on *carrier* (sorted)."""
        if cmds is None:
            return []
        if not cmds.objExists(carrier):
            return []
        attrs = cmds.listAttr(carrier, userDefined=True) or []
        return sorted(a for a in attrs if a.startswith(ATTR_PREFIX))

    # ------------------------------------------------------------------
    # File Map
    # ------------------------------------------------------------------

    @staticmethod
    def load_file_map(carrier: Optional[str] = None) -> Dict[str, str]:
        """Return the ``{track_id: path}`` dict from the carrier's JSON attr.

        The canonical carrier's map is the ``ptk.SceneRecords.AUDIO_FILE_MAP``
        record in the scene store; another *carrier* keeps its own map in the
        same channel, as every other track method honors *carrier*.  Returns
        an empty dict when the carrier or the map does not exist (or holds no
        readable map).

        A path is STORED relative to the scene's own project (see
        :meth:`set_path`); what this returns is resolved to absolute, so no
        caller sees the stored spelling.  A map written before that rule
        holds absolute paths, which read unchanged.
        """
        data = AudioUtils._load_stored_file_map(carrier)
        if not data:
            return {}
        base = AudioUtils._file_map_base()
        return {
            tid: ptk.FileUtils.resolve_portable_path(path, base)
            if isinstance(path, str)
            else path
            for tid, path in data.items()
        }

    @staticmethod
    def track_files(
        track_ids: List[str], carrier: Optional[str] = None
    ) -> List[Tuple[str, str]]:
        """``(file name, path)`` of each track in *track_ids* whose file exists.

        The file name is the TRACK ID with the file's extension: an
        ``audio`` event names its track, and a consumer matches the
        clip by that name (unitytk's importer, by stem) -- so an FBX
        deliverable embeds each track's audio under it
        (``FbxUtils.embed_dependencies``). A track with no file on disk is
        left out.

        Parameters:
            track_ids: The tracks to look up, in the order wanted.
            carrier: The carrier whose file map is read; the scene's first
                one by default.

        Returns:
            ``[(track id + extension, path), ...]`` in *track_ids* order.
        """
        file_map = AudioUtils.load_file_map(carrier)
        found: List[Tuple[str, str]] = []
        for track_id in track_ids:
            path = file_map.get(track_id)
            if isinstance(path, str) and os.path.isfile(path):
                found.append((f"{track_id}{os.path.splitext(path)[1]}", path))
        return found

    @staticmethod
    def _load_stored_file_map(carrier: Optional[str] = None) -> Dict[str, str]:
        """*carrier*'s map exactly as STORED -- what every writer edits.

        A write re-spells only the entry it writes; the whole map is re-spelled
        only when a save moves the scene into another project
        (``DataNodes.install_path_rebase``).
        """
        if cmds is None:
            return {}
        spec = ptk.SceneRecords.AUDIO_FILE_MAP
        if carrier in (None, CARRIER_NODE):
            data = spec.load(DataNodes, {})
        else:
            plug = f"{carrier}.{FILE_MAP_ATTR}"
            data = spec.decode(cmds.getAttr(plug) if cmds.objExists(plug) else None)
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _file_map_base() -> str:
        """The folder the file map's paths are stored relative to: the
        project the scene FILE lives in (``DataNodes.project_root``) --
        never the session's project, which another scene may have set; the
        lightmap folder record's base too. ``""`` while the scene has no name,
        which stores paths absolute; a scene named and not yet saved spells
        them from its name's project. Its first save re-spells them for the
        project its file has once written (``DataNodes._rebase_before_save``)."""
        return DataNodes.project_root() or ""

    @classmethod
    def _stored_spelling(cls, path: str) -> str:
        """*path* as the map stores it (``ptk.FileUtils.portable_path``):
        relative to the scene's own project wherever a relative spelling
        reaches -- a shared sound library beside the project is a ``../``
        chain -- and absolute on another drive; no machine's drive layout."""
        return ptk.FileUtils.portable_path(path, cls._file_map_base())

    @classmethod
    def add_clip(
        cls,
        path: str,
        frame_start: float,
        name: Optional[str] = None,
        frame_end: Optional[float] = None,
        carrier: Optional[str] = None,
    ) -> str:
        """Register *path* as a track that plays from *frame_start* (to *frame_end*).

        Mirror of blendertk's ``AudioUtils.add_clip``: Blender's one step (a
        strip has a source and a position) over Maya's two-phase carrier --
        :meth:`ensure_track_attr` + :meth:`set_path` + the start key, and the
        stop key when *frame_end* is given (a clip left to play through needs
        none). The track id is *name* through :meth:`normalize_track_id`, else
        the file's stem. Nothing is composited: call :meth:`sync` after a
        batch, as every other mutation does.

        Returns:
            The track id.
        """
        track_id = cls.normalize_track_id(name or Path(path).stem)
        cls.ensure_track_attr(track_id, carrier)
        cls.set_path(track_id, path, carrier)
        cls.write_key(track_id, frame_start, 1, carrier)
        if frame_end is not None and float(frame_end) > float(frame_start):
            cls.write_key(track_id, frame_end, 0, carrier)
        return track_id

    @classmethod
    def set_path(cls, track_id: str, path: str, carrier: Optional[str] = None) -> None:
        """Store *path* for *track_id* in the file map (creates attr if needed)."""
        cls.validate_track_id(track_id)
        if cmds is None:
            return
        carrier = carrier or CARRIER_NODE
        if carrier == CARRIER_NODE or not cmds.objExists(carrier):
            DataNodes.ensure_internal()  # the keep-alive (see ensure_track_attr)
        data = cls._load_stored_file_map(carrier)
        data[track_id] = cls._stored_spelling(path)
        cls._save_file_map(carrier, data)

    @classmethod
    def get_path(cls, track_id: str, carrier: Optional[str] = None) -> Optional[str]:
        """Return the stored path for *track_id*, or ``None``."""
        cls.validate_track_id(track_id)
        return cls.load_file_map(carrier).get(track_id)

    @classmethod
    def remove_path(cls, track_id: str, carrier: Optional[str] = None) -> bool:
        """Remove *track_id* from the file map.  Return True if present."""
        cls.validate_track_id(track_id)
        if cmds is None:
            return False
        carrier = carrier or CARRIER_NODE
        if not cmds.objExists(carrier):
            return False
        data = cls._load_stored_file_map(carrier)
        if track_id not in data:
            return False
        del data[track_id]
        cls._save_file_map(carrier, data)
        return True

    @classmethod
    def _save_file_map(cls, carrier: Optional[str], data: Dict[str, str]) -> None:
        """Overwrite *carrier*'s file map with *data* AS GIVEN -- stored
        spellings (see :meth:`_load_stored_file_map`); an empty map clears it
        rather than storing ``{}``."""
        spec = ptk.SceneRecords.AUDIO_FILE_MAP
        if carrier in (None, CARRIER_NODE):
            spec.save(DataNodes, data)
            return
        if not cmds.attributeQuery(FILE_MAP_ATTR, node=carrier, exists=True):
            cmds.addAttr(carrier, longName=FILE_MAP_ATTR, dataType="string")
        text = spec.encode(data) if data else ""
        cmds.setAttr(f"{carrier}.{FILE_MAP_ATTR}", text, type="string")

    # ------------------------------------------------------------------
    # Time
    # ------------------------------------------------------------------

    @staticmethod
    def get_fps() -> float:
        """Return the current Maya scene framerate (or 24.0 outside Maya)."""
        if cmds is None:
            return _DEFAULT_FPS
        try:
            fps = mel.eval("float $fps = `currentTimeUnitToFPS`")
            return float(fps) if fps else _DEFAULT_FPS
        except Exception:
            return _DEFAULT_FPS

    # ------------------------------------------------------------------
    # Waveform / Duration
    # ------------------------------------------------------------------

    compute_waveform_envelope = staticmethod(_PtkAudioUtils.compute_waveform_envelope)
    """Re-export: ``(wav_path) -> List[(min, max)]``."""

    @staticmethod
    def cached_waveform(wav_path: str) -> List[Tuple[float, float]]:
        """Return the waveform envelope for *wav_path*, computing once per path."""
        if wav_path not in _WAVEFORM_CACHE:
            _WAVEFORM_CACHE[wav_path] = _PtkAudioUtils.compute_waveform_envelope(
                wav_path
            )
        return _WAVEFORM_CACHE[wav_path]

    @staticmethod
    def clear_waveform_cache() -> None:
        """Drop all cached waveform envelopes."""
        _WAVEFORM_CACHE.clear()

    @staticmethod
    def audio_duration_frames(file_path: str, fps: float) -> Tuple[float, str]:
        """Return ``(duration_in_frames, resolved_wav_path)`` for *file_path*.

        Non-WAV sources are resolved against their transcode in the audio
        cache (:meth:`_cache_dirs_for`), then a legacy
        ``_maya_audio_cache`` / ``_audio_cache`` folder beside the source (an
        older scene's).  Returns ``(0.0, file_path)`` when no readable audio is
        found.  Read once per file as it is on disk
        (``pythontk.AudioUtils.memo_duration``: a replaced file reads again).
        """
        return _PtkAudioUtils.memo_duration(
            file_path, fps, AudioUtils._read_duration_frames
        )

    @staticmethod
    def _read_duration_frames(file_path: str, fps: float) -> Tuple[float, str]:
        """:meth:`audio_duration_frames`' reading, every time."""
        p = Path(file_path)
        wav_path = file_path
        if p.suffix.lower() not in (".wav", ".aif", ".aiff"):
            cached = None
            for cache_dir in (
                *(Path(folder) for folder in AudioUtils._cache_dirs_for(file_path)),
                *(p.parent / name for name in LEGACY_CACHE_DIR_NAMES),
            ):
                exact = cache_dir / (p.stem + ".wav")
                if exact.exists():
                    cached = exact
                elif cache_dir.exists():
                    candidates = sorted(cache_dir.glob(f"{p.stem}_*.wav"))
                    if len(candidates) > 1:
                        logger.warning(
                            "Multiple cache hits for %s: %s — using first",
                            p.stem,
                            [c.name for c in candidates],
                        )
                    if candidates:
                        cached = candidates[0]
                if cached:
                    break
            if cached:
                wav_path = str(cached)
            else:
                return 0.0, file_path

        try:
            with wave.open(wav_path, "rb") as wf:
                dur_secs = wf.getnframes() / wf.getframerate()
                return dur_secs * fps, wav_path
        except Exception:
            logger.debug("Cannot read WAV for duration: %s", wav_path)
            return 0.0, file_path

    # ------------------------------------------------------------------
    # Events — attr creation / existence
    # ------------------------------------------------------------------

    @classmethod
    def ensure_track_attr(cls, track_id: str, carrier: Optional[str] = None) -> str:
        """Create the per-track enum attr if missing. Return ``<carrier>.<attr>``.

        Creates the carrier node itself via ``DataNodes.ensure_internal``
        when it doesn't exist yet.  Attr is hidden by default; use
        :meth:`show_track_attrs` to surface it in the Channel Box.
        """
        cls.validate_track_id(track_id)
        if cmds is None:
            return ""
        carrier = carrier or CARRIER_NODE

        # On the shared carrier ALWAYS, not only when it is missing: the ensure
        # (idempotent) is what gives an older scene's ``data_internal`` its
        # keep-alive input, and without it the curve keying this attr becomes
        # the carrier's only input -- Maya deletes the node, and every record
        # on it, with the last such curve.
        if carrier == CARRIER_NODE or not cmds.objExists(carrier):
            DataNodes.ensure_internal()

        attr = cls.attr_for(track_id)
        full = f"{carrier}.{attr}"
        if cmds.attributeQuery(attr, node=carrier, exists=True):
            # Opportunistic migration: older scenes labeled this enum
            # "off:<track_id>"; normalize to "off:on".
            try:
                current = cmds.addAttr(full, query=True, enumName=True) or ""
                if current != "off:on":
                    cmds.addAttr(full, edit=True, enumName="off:on")
            except Exception:
                pass
            return full

        cmds.addAttr(
            carrier,
            longName=attr,
            attributeType="enum",
            enumName="off:on",
            keyable=True,
            hidden=True,
        )
        # Creating a track = authoring audio: install the before-export
        # preparer so any FBX export ships a fresh manifest (respects an
        # explicit AudioClips.disable_auto_export opt-out).
        try:
            from mayatk.audio_utils.audio_clips._audio_clips import AudioClips

            AudioClips._register_export_preparer()
        except Exception:  # never let hook wiring block authoring
            pass
        return full

    @classmethod
    def has_track(cls, track_id: str, carrier: Optional[str] = None) -> bool:
        """Return True if *track_id* has a per-track attr on the carrier."""
        cls.validate_track_id(track_id)
        if cmds is None:
            return False
        carrier = carrier or CARRIER_NODE
        if not cmds.objExists(carrier):
            return False
        return bool(
            cmds.attributeQuery(cls.attr_for(track_id), node=carrier, exists=True)
        )

    @classmethod
    def is_registered(cls, raw: str, carrier: Optional[str] = None) -> bool:
        """True when *raw* (canonical or raw name) resolves to a registered track.

        Convenience for the ubiquitous ``has_track(normalize_track_id(x))``
        idiom; use it when the normalized id itself isn't needed afterwards.
        """
        return cls.has_track(cls.normalize_track_id(raw), carrier)

    @classmethod
    def list_tracks(cls, carrier: Optional[str] = None) -> List[str]:
        """Return all track_ids with attrs on *carrier* (sorted)."""
        if cmds is None:
            return []
        if carrier is None:
            carriers = cls.find_carriers()
            if not carriers:
                return []
            carrier = carriers[0]
        return [cls.track_id_from_attr(a) for a in cls.list_track_attrs(carrier)]

    # ------------------------------------------------------------------
    # Events — key read
    # ------------------------------------------------------------------

    @classmethod
    def read_keys(cls, track_id: str, carrier: Optional[str] = None) -> List[tuple]:
        """Return ``[(frame, value), ...]`` for *track_id* (time-ordered)."""
        cls.validate_track_id(track_id)
        if cmds is None:
            return []
        carrier = carrier or CARRIER_NODE
        if not cls.has_track(track_id, carrier):
            return []
        attr = f"{carrier}.{cls.attr_for(track_id)}"
        frames = cmds.keyframe(attr, q=True) or []
        vals = cmds.keyframe(attr, q=True, valueChange=True) or []
        pairs = list(zip(frames, vals))
        pairs.sort(key=lambda p: p[0])
        return pairs

    @staticmethod
    def pair_on_off_events(pairs) -> List[Tuple[float, Optional[float]]]:
        """Pair time-ordered ``(frame, value)`` keys into on/off spans.

        The single on/off pairing state machine — shared by
        :meth:`read_events` and batch readers (e.g. the shot sequencer's
        all-tracks scan) so the semantics can't drift.  A value rounding
        to >= 1 starts a span; the next off-key closes it.  Back-to-back
        on-keys and a trailing unmatched start yield open spans
        (``stop=None`` — plays to file duration).

        Returns:
            ``[(start, stop_or_None), ...]`` as floats.
        """
        events: List[Tuple[float, Optional[float]]] = []
        pending_start: Optional[float] = None
        for frame, val in pairs:
            is_on = int(round(val)) >= 1
            if is_on:
                if pending_start is not None:
                    events.append((pending_start, None))
                pending_start = float(frame)
            else:
                if pending_start is not None:
                    events.append((pending_start, float(frame)))
                    pending_start = None
        if pending_start is not None:
            events.append((pending_start, None))
        return events

    @classmethod
    def read_events(
        cls, track_id: str, carrier: Optional[str] = None
    ) -> List[TrackEvent]:
        """Return :class:`TrackEvent` list for *track_id*.

        Consecutive start/stop keys are paired into one event.  A trailing
        unmatched start becomes an event with ``stop=None`` (plays to file
        duration).
        """
        return [
            TrackEvent(track_id, start, stop=stop)
            for start, stop in cls.pair_on_off_events(cls.read_keys(track_id, carrier))
        ]

    @classmethod
    def read_all_events(
        cls, carrier: Optional[str] = None
    ) -> Dict[str, List[Tuple[float, Optional[float]]]]:
        """Every track's on/off spans: ``{track_id: [(start, stop), ...]}``.

        The batched form of :meth:`read_events` for a whole-scene scan (the
        shot sequencer's audio lane, the shot store's empty-shot check): the
        track attrs :meth:`list_track_attrs` returns are trusted, skipping the
        per-track ``has_track`` / ``attributeQuery`` round trip, and paired by
        :meth:`pair_on_off_events`.  A track with no key is left out; a
        ``stop`` of ``None`` plays to the file's end.  Mirror of blendertk's.

        Parameters:
            carrier: The carrier to read; the scene's first one by default.
        """
        if cmds is None:
            return {}
        if carrier is None:
            carriers = cls.find_carriers()
            if not carriers:
                return {}
            carrier = carriers[0]
        out: Dict[str, List[Tuple[float, Optional[float]]]] = {}
        for attr_name in cls.list_track_attrs(carrier):
            plug = f"{carrier}.{attr_name}"
            frames = cmds.keyframe(plug, q=True) or []
            if not frames:
                continue
            vals = cmds.keyframe(plug, q=True, valueChange=True) or []
            events = cls.pair_on_off_events(sorted(zip(frames, vals)))
            if events:
                out[cls.track_id_from_attr(attr_name)] = events
        return out

    # ------------------------------------------------------------------
    # Events — key write
    # ------------------------------------------------------------------

    @classmethod
    def write_key(
        cls,
        track_id: str,
        frame: float,
        value: int = 1,
        carrier: Optional[str] = None,
        snap: Optional[bool] = None,
    ) -> None:
        """Set a key at *frame* with *value* (0=off, 1=on) on the track attr.

        Creates the attr if missing.

        Parameters:
            snap: Whether to snap ``frame`` to the nearest whole frame.
                ``None`` (default) uses the scene's :func:`get_snap_frames`.
        """
        cls.validate_track_id(track_id)
        if cmds is None:
            return
        cls.ensure_track_attr(track_id, carrier)
        carrier = carrier or CARRIER_NODE
        attr = f"{carrier}.{cls.attr_for(track_id)}"
        if snap is None:
            snap = cls.get_snap_frames()
        if snap:
            frame = round(float(frame))
        cmds.setKeyframe(attr, time=frame, value=int(bool(value)))

    @classmethod
    def key_clip(
        cls,
        track_id: str,
        start: float,
        end: Optional[float] = None,
        duration: Optional[float] = None,
        auto_end: bool = True,
        carrier: Optional[str] = None,
    ) -> List[Tuple[str, float]]:
        """Key one clip of *track_id*: ON at *start* and, with *auto_end*, OFF
        where it ends -- the one audio key writer.

        The Audio Clips panel's Key and the Shot Manifest's build both place a
        clip through it, so a clip keyed by hand and one a build keys land the
        same way. It deletes nothing: a key already at *start* is overwritten,
        and a caller replacing a clip takes out its own keys first (the build
        releases what it claimed).

        Parameters:
            track_id: The track (its attr is created when missing).
            start: The ON key's frame.
            end: Where the OFF key falls back to when the clip's length cannot
                be measured (the build passes its shot's end); ``None`` keys no
                OFF then.
            duration: The clip's length in frames; measured from its source
                (:meth:`clip_length_frames`) when omitted.
            auto_end: Key the OFF at the clip's natural end (``start`` plus its
                length). Left out when a later start key of the same track
                sits inside the clip -- it would cut that one short.
            carrier: The track carrier; ``data_internal`` by default.

        Returns:
            ``(anim curve, time)`` for every key written -- what the manifest
            records as its own. Times snap as :meth:`get_snap_frames` says
            (to the NEAREST frame, as shot bounds do, so a shot grown to fit
            the clip ends on its OFF key).
        """
        cls.validate_track_id(track_id)
        if cmds is None:
            return []
        carrier = carrier or CARRIER_NODE
        snap = cls.get_snap_frames()

        def at(frame: float) -> float:
            return float(round(float(frame))) if snap else float(frame)

        on = at(start)
        cls.write_key(track_id, on, 1, carrier, snap=False)
        times = [on]
        if auto_end:
            if duration is None:
                duration = cls.clip_length_frames(track_id, carrier)
            off = None
            if duration and duration > 0:
                off = at(on + float(duration))
            elif end is not None and float(end) > on:
                off = at(end)
            if off is not None and off > on:
                eps = 1e-3
                later_start = any(
                    on + eps < f <= off + eps and int(round(v)) >= 1
                    for f, v in cls.read_keys(track_id, carrier)
                )
                if not later_start:
                    cls.write_key(track_id, off, 0, carrier, snap=False)
                    times.append(off)
        curve = cls.track_curve(track_id, carrier)
        return [(curve, t) for t in times] if curve else []

    @classmethod
    def track_curve(cls, track_id: str, carrier: Optional[str] = None) -> Optional[str]:
        """The anim curve keying *track_id*, or ``None`` before its first key."""
        if cmds is None:
            return None
        attr = f"{carrier or CARRIER_NODE}.{cls.attr_for(track_id)}"
        if not cmds.objExists(attr):
            return None
        return (cmds.keyframe(attr, q=True, name=True) or [None])[0]

    @classmethod
    def clip_length_frames(cls, track_id: str, carrier: Optional[str] = None) -> float:
        """*track_id*'s clip length in timeline frames, from its source file;
        ``0.0`` when the source is missing or unreadable."""
        path = cls.get_path(track_id, carrier)
        if not path:
            return 0.0
        try:
            dur, _ = cls.audio_duration_frames(path, cls.get_fps())
            return float(dur or 0.0)
        except Exception:
            return 0.0

    @classmethod
    def remove_key(
        cls,
        track_id: str,
        frame: float,
        carrier: Optional[str] = None,
    ) -> bool:
        """Remove the key at *frame* on the track attr.  Return True if removed."""
        cls.validate_track_id(track_id)
        if cmds is None:
            return False
        carrier = carrier or CARRIER_NODE
        if not cls.has_track(track_id, carrier):
            return False
        attr = f"{carrier}.{cls.attr_for(track_id)}"
        eps = 1e-3
        existing = cmds.keyframe(attr, q=True, time=(frame - eps, frame + eps))
        if not existing:
            return False
        cmds.cutKey(attr, time=(frame - eps, frame + eps), clear=True)
        return True

    @classmethod
    def clear_keys(
        cls,
        track_id: str,
        carrier: Optional[str] = None,
    ) -> bool:
        """Remove every key on *track_id*'s attr.  Return True if any were cleared.

        Used when rewriting a track's start/stop pair so stale keys from
        prior builds or manual authoring don't produce overlapping events.
        The attr itself is preserved.
        """
        cls.validate_track_id(track_id)
        if cmds is None:
            return False
        carrier = carrier or CARRIER_NODE
        if not cls.has_track(track_id, carrier):
            return False
        attr = f"{carrier}.{cls.attr_for(track_id)}"
        if not cmds.keyframe(attr, q=True):
            return False
        cmds.cutKey(attr, clear=True)
        return True

    # ------------------------------------------------------------------
    # Events — range shift
    # ------------------------------------------------------------------

    @classmethod
    def shift_keys_in_range(
        cls,
        old_start: float,
        old_end: float,
        delta: float,
        track_ids: Optional[List[str]] = None,
        carrier: Optional[str] = None,
        ledger=None,
    ) -> List[str]:
        """Shift audio keys in ``[old_start, old_end]`` by *delta*.

        Uses a set-then-cut pattern to work around Maya's broken
        ``cmds.keyframe(edit=True, timeChange=delta)`` for enum attrs.

        *ledger* (a ``ShotEditLedger``) has its claims on the moved keys moved
        with them: the Shot Manifest claims the clips it keys, and a claim left
        on the frame its key moved off would be released onto whatever key
        sits there next.

        When *track_ids* is supplied, the caller asserts every tid has
        a live attr on *carrier*; the per-tid existence check is
        skipped for performance. When ``None`` the attrs are discovered
        and validated once.

        Returns list of track_ids that had at least one key shifted.
        """
        if cmds is None or abs(delta) < 1e-6:
            return []
        carrier = carrier or CARRIER_NODE
        if not cmds.objExists(carrier):
            return []

        # When track_ids is supplied, every tid is assumed to be
        # carrier-resident (the caller derived it from list_tracks) — the
        # existence snapshot is redundant.  Only pay for it when we had to
        # discover the tracks ourselves.
        if track_ids is None:
            track_ids = cls.list_tracks(carrier)
            existing_attrs = set(cls.list_track_attrs(carrier))
        else:
            existing_attrs = None

        eps = 1e-3
        tr = (old_start - eps, old_end + eps)
        shifted: List[str] = []

        for tid in track_ids:
            attr_name = cls.attr_for(tid)
            if existing_attrs is not None and attr_name not in existing_attrs:
                continue
            attr = f"{carrier}.{attr_name}"
            keys = cmds.keyframe(attr, q=True, time=tr) or []
            if not keys:
                continue
            vals = cmds.keyframe(attr, q=True, time=tr, valueChange=True) or []
            pairs = list(zip(keys, vals))
            new_frames = [f + delta for f, _ in pairs]
            any_ok = False
            # Phase 1: write new keys.
            for f, v in pairs:
                try:
                    cmds.setKeyframe(attr, time=f + delta, value=int(round(v)))
                    any_ok = True
                except RuntimeError as exc:
                    logger.debug(
                        "shift set: %s key %s -> %s failed: %s",
                        attr,
                        f,
                        f + delta,
                        exc,
                    )
            # Phase 2: cut old positions not occupied by a new key.
            for f, _ in pairs:
                if any(abs(f - nf) < eps for nf in new_frames):
                    continue
                try:
                    cmds.cutKey(attr, time=(f - eps, f + eps), clear=True)
                except RuntimeError as exc:
                    logger.debug(
                        "shift cut: %s key %s failed: %s",
                        attr,
                        f,
                        exc,
                    )
            if any_ok:
                shifted.append(tid)
                if ledger is not None:
                    curve = cls.track_curve(tid, carrier)
                    if curve:
                        ledger.remap(curve, [(f, f + delta) for f, _ in pairs])
        return shifted

    # ------------------------------------------------------------------
    # Events — playhead / manifest queries
    # ------------------------------------------------------------------

    @classmethod
    def tracks_on_at_frame(
        cls,
        frame: float,
        carrier: Optional[str] = None,
        track_ids: Optional[List[str]] = None,
    ) -> List[str]:
        """Return track_ids currently "on" (value=1) at *frame*.

        A track is on at *frame* when its last key at-or-before *frame*
        has value >= 1.
        """
        if cmds is None:
            return []
        carrier = carrier or CARRIER_NODE
        if track_ids is None:
            track_ids = cls.list_tracks(carrier)
        on: List[str] = []
        for tid in track_ids:
            keys = cls.read_keys(tid, carrier)
            if not keys:
                continue
            val = None
            for f, v in keys:
                if f <= frame + 1e-6:
                    val = v
                else:
                    break
            if val is not None and int(round(val)) >= 1:
                on.append(tid)
        on.sort()
        return on

    @classmethod
    def bake_events(
        cls,
        carrier: Optional[str] = None,
        display_map: Optional[dict] = None,
    ) -> List[tuple]:
        """Return the keyed "on" events as ``[(frame, label), ...]``.

        Iterates all start keys across all tracks, time-sorted. Frames are
        raw Maya frame numbers rounded to int, on the timeline as keyed: the
        ``audio`` record counts each cue from its clip's start instead
        (:meth:`mayatk.audio_utils.audio_clips.AudioClips.export_record` cuts
        the tracks' spans with ``ptk.AudioUtils.clip_cues``), and reads no
        events from here.

        Parameters:
            carrier: Carrier node to read tracks from.  Defaults to the
                canonical :data:`CARRIER_NODE`.
            display_map: Optional ``{track_id: label}`` overrides; the label
                defaults to the track id.
        """
        if cmds is None:
            return []
        carrier = carrier or CARRIER_NODE
        display_map = display_map or {}
        entries: List[tuple] = []
        for tid in cls.list_tracks(carrier):
            label = display_map.get(tid, tid)
            for frame, val in cls.read_keys(tid, carrier):
                if int(round(val)) >= 1:
                    entries.append((int(round(frame)), label))
        entries.sort(key=lambda e: e[0])
        return entries

    # ------------------------------------------------------------------
    # Events — track lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def delete_track(cls, track_id: str, carrier: Optional[str] = None) -> bool:
        """Remove the per-track attr and its keys.  Return True if deleted.

        Does NOT touch the DG audio node — the compositor handles that
        on its next ``sync()`` (orphan cleanup via marker attr).
        """
        cls.validate_track_id(track_id)
        if cmds is None:
            return False
        carrier = carrier or CARRIER_NODE
        if not cls.has_track(track_id, carrier):
            return False
        full = f"{carrier}.{cls.attr_for(track_id)}"
        cmds.deleteAttr(full)
        return True

    @classmethod
    def rename_track(
        cls,
        old_id: str,
        new_id: str,
        carrier: Optional[str] = None,
    ) -> bool:
        """Rename a track's attr + enum labels + file_map key.

        Preserves all keyframes (values 0/1 are integer-valued; the enum
        label string is display-only).  Caller is responsible for calling
        :func:`_compositor.sync` afterwards so the managed DG node marker
        and name stay in step.
        """
        cls.validate_track_id(old_id)
        cls.validate_track_id(new_id)
        if cmds is None:
            return False
        carrier = carrier or CARRIER_NODE
        if not cls.has_track(old_id, carrier):
            return False
        if old_id == new_id:
            return True
        if cls.has_track(new_id, carrier):
            return False

        old_attr = cls.attr_for(old_id)
        new_attr = cls.attr_for(new_id)

        cmds.renameAttr(f"{carrier}.{old_attr}", new_attr)
        cmds.addAttr(f"{carrier}.{new_attr}", edit=True, enumName="off:on")

        data = cls._load_stored_file_map(carrier)  # the spelling moves unchanged
        if old_id in data:
            data[new_id] = data.pop(old_id)
            cls._save_file_map(carrier, data)

        return True

    # ------------------------------------------------------------------
    # Events — visibility
    # ------------------------------------------------------------------

    @classmethod
    def show_track_attrs(
        cls, track_id: Optional[str] = None, carrier: Optional[str] = None
    ) -> List[str]:
        """Un-hide track attrs in the Channel Box."""
        return cls._set_hidden(False, track_id, carrier)

    @classmethod
    def hide_track_attrs(
        cls, track_id: Optional[str] = None, carrier: Optional[str] = None
    ) -> List[str]:
        """Hide track attrs from the Channel Box."""
        return cls._set_hidden(True, track_id, carrier)

    @classmethod
    def _set_hidden(
        cls, hide: bool, track_id: Optional[str], carrier: Optional[str]
    ) -> List[str]:
        if cmds is None:
            return []
        carrier = carrier or CARRIER_NODE
        if not cmds.objExists(carrier):
            return []
        tids = [track_id] if track_id else cls.list_tracks(carrier)
        affected: List[str] = []
        for tid in tids:
            if not cls.has_track(tid, carrier):
                continue
            attr = f"{carrier}.{cls.attr_for(tid)}"
            cmds.setAttr(attr, channelBox=not hide, keyable=not hide)
            affected.append(tid)
        return affected

    # ------------------------------------------------------------------
    # Compositor / batch / migration  (routed to companion modules)
    # ------------------------------------------------------------------

    @staticmethod
    def sync(tracks=None, carrier=None):
        """Reconcile managed DG audio nodes with keyed track state.

        See :func:`._compositor.sync` for full documentation.
        """
        from mayatk.audio_utils.compositor import Compositor

        return Compositor.sync(tracks=tracks, carrier=carrier)

    @staticmethod
    def find_dg_node_for_track(track_id):
        """Return the managed DG audio node for *track_id*, or ``None``."""
        from mayatk.audio_utils.compositor import Compositor

        return Compositor.find_dg_node_for_track(track_id)

    @staticmethod
    def is_managed_dg(node):
        """True if *node* has the ``audio_node_source`` marker attr."""
        from mayatk.audio_utils.compositor import Compositor

        return Compositor.is_managed_dg(node)

    @staticmethod
    def batch(auto_sync=True, undo=True):
        """Context manager grouping audio edits into one undo + one sync.

        See :func:`._batch.batch` for full documentation.
        """
        from mayatk.audio_utils.batch import Batch

        return Batch.batch(auto_sync=auto_sync, undo=undo)

    @staticmethod
    def detect_legacy(obj=CARRIER_NODE, category="audio"):
        """Return True if *obj* has legacy ``<category>_trigger`` attr.

        See :func:`._migrate.detect_legacy` for full documentation.
        """
        from mayatk.audio_utils.migrate import Migrate

        return Migrate.detect_legacy(obj, category)

    @staticmethod
    def migrate_legacy_triggers(obj, category="audio", keep_old_attrs=False):
        """Migrate legacy trigger keys to per-track attrs.

        See :func:`._migrate.migrate_legacy_triggers` for full documentation.
        """
        from mayatk.audio_utils.migrate import Migrate

        return Migrate.migrate_legacy_triggers(obj, category, keep_old_attrs)
