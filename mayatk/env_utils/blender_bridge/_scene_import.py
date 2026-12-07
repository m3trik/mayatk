# !/usr/bin/python
# coding=utf-8
"""Import a Blender scene (.blend) or a glTF container (.glb/.gltf) into Maya via a
headless-Blender round-trip (FBX intermediate by default; USD per call via ``via="usd"``).

glTF rides the same pipeline because Maya ships no glTF importer at all. Headless
Blender is the preferred converter: it differs from a .blend only in how the
conversion opens it (import into an emptied factory scene, and its packed images
unpacked to a source-keyed texture dir so both intermediates can point at real files),
and a KTX2 file -- which Blender's importer refuses -- reaches it as a copy with those
images decoded. Without a Blender, or when the Blender at hand fails on the file,
``pythontk.MeshConvert.gltf_to_fbx`` writes the SAME payload (FBX + manifest) in
pure Python. Everything downstream -- cache, manifest, instancing -- is shared.

FBX is the default because its instancing is carried by the format itself on both
sides -- no manifest replay stands between a linked duplicate and a real Maya
instance. The USD route reaches parity by replaying a recorded grouping from the
conversion's manifest, and that replay is GUARANTEED-OR-FAIL: the import happens
in an isolation namespace (clash-proof name matching) that is deleted wholesale on
a failed replay and merged to the root on success, so a USD pull either preserves
the sharing exactly or fails loudly -- never a silently flattened scene. Pick USD
per call/panel for look-heavy scenes.

The pull-direction sibling of :class:`BlenderBridge` (which pushes the Maya selection
to a fresh interactive Blender), and the mayatk mirror of blendertk's
``MayaSceneImport`` (name + behavior, per the ecosystem parity rule). A pull inverts
the hand-off pipeline -- the input is a *path*, the payload is produced
*Blender-side*, and the caller needs the result -- so it deliberately does NOT
subclass :class:`pythontk.ScriptLaunchBridge`; the shared pieces are the
:class:`pythontk.AppSpec` discovery (borrowed from ``_blender_bridge._SPEC``),
the ``__KEY__`` template renderer, and pythontk's blocking
:func:`~pythontk.run_script_to_artifact` runner.

Flow: render the per-route conversion template (``_TEMPLATES``) -> run it under
``blender --background --factory-startup`` (fresh process every time -- the ecosystem
session-safety rule; factory startup also skips the user's addons/config) -> the
script opens the .blend and exports the intermediate. USD route: materials /
instancing / animation import natively (``UsdUtils``) -- no manifest. FBX route: an
FBX + texture manifest; ``cmds.file`` (FBX plugin) brings it in and materials whose
textures FBX cannot carry are rebuilt natively from the manifest via the
:class:`~mayatk.mat_utils.game_shader.GameShader` engine. Either way the temp payload
is removed on success, kept + logged on failure (``TempArtifacts`` scoped policy).

``import maya.cmds`` stays deferred (inside the import methods) so this surface
resolves without a running Maya. Requires a local Blender install (no license --
unlike the reverse direction, the conversion is free and fast).
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import sys
from functools import partial
from typing import Mapping, Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import pythontk as ptk

from mayatk.env_utils.blender_bridge._blender_bridge import _SPEC, _TEMPLATE_DIR

# Module-level: the rescue below runs inside a @staticmethod (kept static as a
# test stub seam), so there is no ``self.logger`` to reach for.
_logger = logging.getLogger(__name__)

_IMPORT_TEMPLATE = _TEMPLATE_DIR / "_import_scene.py"
_IMPORT_TEMPLATE_USD = _TEMPLATE_DIR / "_import_scene_usd.py"
#: The texts both conversion templates share, by the placeholder each is placed
#: at when a script is rendered (``BlenderSceneImport.render_script``): one text
#: in place of a copy per template.
_SHARED_TEXTS = {
    "MATERIAL_READERS": _TEMPLATE_DIR / "_material_readers.py",
    "SCENE_READERS": _TEMPLATE_DIR / "_scene_readers.py",
}
_BAKE_TEMPLATE = _TEMPLATE_DIR / "_bake_scene.py"
#: What a bake makes of one source: BUMP it whenever the bake changes for the same
#: input -- this engine's import_payload, the bake template, the FBX take engine
#: (``FbxUtils.import_scene``, ``ptk.FbxFile.take_layout`` / ``FbxMedia.merge_takes``)
#: or the conversion templates. A bake's key is otherwise its SOURCE's identity, so
#: a package upgrade that changes nothing about bakes keeps every scene's bake (the
#: engine files' own mtimes, the key before, re-baked every reference on upgrade).
_BAKE_FORMAT = 3
#: The project bake store's name: its slots are ``<project>/cache/bridge/
#: mtk_bake_cache_<source stem>_<hash8>.ma`` (``CachedArtifact`` prefixes
#: ``<name>_cache_``), scratch under the temp root. blendertk's is ``btk_bake``.
_BAKE_STORE = "mtk_bake"
#: The project cache kind bakes live in (``Workspace.cache_dir``: a
#: ``bridgeCache`` rule, else ``cache/bridge``), shared with blendertk.
BAKE_CACHE_KIND = "bridge"
#: ``fileInfo`` keys the bake template writes into every bake -- readable from the
#: ``.ma`` header without opening it (:meth:`BlenderSceneImport.bake_info`): the
#: source it was baked from (relative to the bake's folder when inside the
#: project) and the content key of the source version it holds.
BAKE_INFO_SOURCE = "mtk_bake_source"
BAKE_INFO_KEY = "mtk_bake_key"


# Conversion intermediates by route: "fbx" = classic material model + texture-
# manifest rebuilt via the GameShader engine; "usd" = native materials /
# animation through each DCC's USD runtime, plus a REQUIRED instance manifest
# (v2) replayed guaranteed-or-fail — see the templates' docstrings.
_TEMPLATES = {"fbx": _IMPORT_TEMPLATE, "usd": _IMPORT_TEMPLATE_USD}

# Blender scene format bpy.ops.wm.open_mainfile accepts; FBX would be imported directly.
SUPPORTED_EXTENSIONS = (".blend",)

# glTF containers the conversion opens by IMPORT (into an emptied factory scene)
# rather than by open_mainfile -- Maya ships no glTF importer of its own, so a .glb
# comes in through the headless-Blender pull, else through pythontk's built-in
# converter (see import_scene). Kept OUT of
# SUPPORTED_EXTENSIONS on purpose: that tuple answers "which files are Blender
# *scenes*" for get_importable_scenes (the Reference Manager's browse), and a glTF
# is a delivery container, not a scene. A glTF's images are PACKED in the container,
# so the conversion unpacks them to a source-keyed texture dir first (both routes
# reference textures on disk -- see _texture_dir); a .blend's are unpacked there
# too where one is stored in the file with no file of its own on disk.
GLTF_EXTENSIONS = (".glb", ".gltf")

# Everything convert() will open, whatever it is called with.
CONVERTIBLE_EXTENSIONS = SUPPORTED_EXTENSIONS + GLTF_EXTENSIONS

# Stale-sweep threshold shared by the conversion cache and the glTF texture dir the
# cached payload POINTS INTO. One constant rather than two defaults: if the textures
# aged out first, a cache hit would import an intermediate whose every texture path
# had been swept -- the two must expire together, so they cannot be left to drift.
_CACHE_MAX_AGE_DAYS = 7

# Sources bake_scene turns into a referenceable .ma. A .blend needs the headless-Blender
# conversion first; an .fbx is already the bake's own input, so it skips that hop.
BAKE_SOURCE_EXTENSIONS = (".blend", ".fbx")

# The sidecar a bake made before 2026-10-13 carried beside it, naming the scene it came
# from (its own fileInfo does now: BAKE_INFO_SOURCE). Read until the notice in
# ptk.BakeCache.source_of ends it, so a scene that references an old temp bake still
# maps it back to its row (and re-homes it).
BAKE_SOURCE_SUFFIX = ".source.json"

# USD sources short-circuit the whole pipeline: both DCCs speak USD natively,
# so there is no conversion (and no Blender install) involved at all.
USD_EXTENSIONS = ptk.USD_EXTENSIONS

# FBX Model properties Blender's exporter writes for EVERY mesh it ships
# (``export_fbx_bin.py``: ``Primary Visibility`` / ``Casts Shadows`` /
# ``Receive Shadows``, unconditional and not artist data). Maya's importer has no
# template for them, so it materializes each as a KEYABLE user attribute with the
# space FBXASC-escaped -- measured on the production module, 3 057 junk channels
# on the transforms of 1 019 meshes after ONE round trip (an FBX Model is the
# transform), all of them in the Channel Box.
# Stripped by exact name: a Blender custom property an artist DID author is content
# and must survive, so this is a denylist of the three, never a FBXASC032 sweep.
_BLENDER_FBX_RENDER_STAT_ATTRS = (
    "PrimaryFBXASC032Visibility",
    "CastsFBXASC032Shadows",
    "ReceiveFBXASC032Shadows",
)

# Utility node types the FBX import creates that are safe to sweep ANYWHERE in the
# payload once they drive nothing (``_clean_import_residue``). Maya's importer builds
# one ``setRange`` per imported mesh to remap a roughness map onto specular power, and
# a remap with no consumer is unambiguously the importer's leftover -- unlike a ``file``
# node reaching no shader, which may be an artist's unassigned texture.
_IMPORT_UTILITY_NODE_TYPES = ("setRange",)

#: A transform's local matrix as Maya reports an untouched one -- what makes a
#: nested level provably free to remove (see ``_collapse_usd_wrappers``).
_IDENTITY_MATRIX = (
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
)

#: How far from identity, per matrix element and per key value, a nested level may
#: sit and still count as inert. The carriers round-trip through float32, so a level
#: that moves nothing still comes back carrying noise: measured on a production
#: module, a Blender armature object's keys at +-3e-5 cm / 3.4e-6 deg and a static
#: scale of 1.0000001. Two orders below anything visible (1e-4 cm = 1 micron).
_INERT_TOLERANCE = 1e-4

# How far apart the samples of a channel may lie and still be one value: what a
# carrier's float32 matrices leave of a part that does not move, its steps growing with
# the part's distance from the origin. In centimeters of world space, radians and scale
# factor, by the curve's type: the floor the USD conversion holds a whole prim to
# (``collapse_static_xforms``: 1e-5 m, 1e-4), which knows no joint.
_STILL = {"animCurveTL": 1e-3, "animCurveTA": 1e-4, "animCurveTU": 1e-4}

# How a foreign scene's baked keys are reduced unless told otherwise: an
# ``AnimUtils.OPTIMIZE_LEVELS`` key. Mirror of blendertk's: both conversions sample the
# evaluated scene, so every moving channel arrives with a key per frame, and
# ``"extremes"`` keeps each smooth curve's shape-defining keys, its tangents refit
# (within ``BlenderSceneImport.KEY_REDUCTION_MAX_ERROR``).
REDUCE_KEYS_DEFAULT = "extremes"
#: The plugs whose inputs place (or show) what a transform holds -- anything but
#: an animCurve driving one means the level is not inert (see
#: ``collapse_nested_levels``). A prefix match: ``rotate`` covers the pivots,
#: the axis and the order too.
_PLACEMENT_PLUGS = (
    "translate",
    "rotate",
    "scale",
    "shear",
    "visibility",
    "offsetParentMatrix",
    "inheritsTransform",
)

# Node types that belong to a shading network the manifest REPLACED, and so go with
# it once nothing is left wired to them (see ``_purge_orphans``). A superset: inside a
# network that is being torn down, the texture nodes go too.
_REPLACED_NETWORK_NODE_TYPES = (
    "file",
    "place2dTexture",
    "bump2d",
) + _IMPORT_UTILITY_NODE_TYPES

# Child-process argv for the conversion Blender: headless, factory settings (no
# user addons/config -- deterministic AND skips any startup toolkit the user's
# Blender autoloads), then our rendered script.
_LAUNCH_ARGS = ("--background", "--factory-startup", "--python")

# Child-process env for the bake mayapy: skip the startup baggage a headless one-shot
# baker never needs. userSetup.py is the big one on pipeline machines (it can bootstrap a
# whole toolkit); the CIP/CER/CLIC analytics trio adds network round-trips. Mirror of the
# blendertk side's conversion env.
_FAST_MAYA_ENV = {
    "MAYA_SKIP_USERSETUP_PY": "1",
    "MAYA_DISABLE_CIP": "1",
    "MAYA_DISABLE_CER": "1",
    "MAYA_DISABLE_CLIC_IPM": "1",
}


class _BlenderSceneImportInternal(object):
    """Internal helpers for BlenderSceneImport."""

    @staticmethod
    def _fbx_safe_name(name: str) -> str:
        """*name* as Maya's FBX importer will spell it (illegal chars -> ``FBXASC###``).

        Blender allows ``.`` / spaces / leading digits in datablock names
        ("Material.001"); Maya's FBX plugin encodes each illegal character as
        ``FBXASC`` + its 3-digit ASCII code, a leading digit included (verified
        live against Maya 2025: ``dotted.001`` -> ``dottedFBXASC046001``,
        ``1digit`` -> ``FBXASC049digit``).
        """
        out = []
        for i, ch in enumerate(name):
            legal = (
                "a" <= ch <= "z"
                or "A" <= ch <= "Z"
                or ch == "_"
                or (ch.isdigit() and i > 0)
            )
            out.append(ch if legal else "FBXASC%03d" % ord(ch))
        return "".join(out)

    @staticmethod
    def _maya_safe_name(name: str) -> str:
        """A readable legal Maya node name for a REBUILT network (illegal -> ``_``).

        Distinct from :func:`_fbx_safe_name`: that models the importer for
        *matching*; this is the cosmetic spelling for nodes we create ourselves.
        """
        safe = re.sub(r"[^0-9A-Za-z_]", "_", name) or "rebuilt_material"
        return ("_" + safe) if safe[0].isdigit() else safe

    @staticmethod
    def _is_gltf(src: str) -> bool:
        """True when *src* is a glTF container (opened by import, images packed)."""
        return os.path.splitext(str(src))[1].lower() in GLTF_EXTENSIONS

    @staticmethod
    def _texture_dir(src: str) -> str:
        """Where a source's PACKED images are unpacked to, for both routes: all
        of a glTF's, and a .blend's that have no file of their own on disk.

        Keyed on the SOURCE's identity (path + mtime + size) rather than on the
        conversion's cache slot, for two reasons: the unpacked set is identical
        whichever intermediate is being written, so an fbx and a usd pull of the
        same .glb share one copy; and a cache HIT skips production entirely, so a
        dir living inside the conversion's scratch would be swept out from under
        the payload that references it (the exact trap that made the USD template
        choose ``export_textures_mode="KEEP"``). Detached policy on the cache's
        OWN threshold (:data:`_CACHE_MAX_AGE_DAYS`, passed to both stores): the dir
        and the payload that points into it are created together and must age out
        together, and a miss regenerates both.
        """
        key = ptk.CachedArtifact.key(files=[src])
        return ptk.TempArtifacts(
            "blender_to_mtk_tex",
            policy="detached",
            max_age_days=_CACHE_MAX_AGE_DAYS,
        ).dir_path(name=key)

    @staticmethod
    def _carrier_spelling(carrier: str):
        """The importer's name spelling for *carrier*: how a Blender datablock name
        arrives in Maya -- ``FBXASC###``-encoded off an FBX, prim-sanitized off a
        USD layer. Every by-name repair matches through this, so the two carriers
        share one applier."""
        if str(carrier).lower() == "usd":
            from mayatk.env_utils.usd import UsdUtils

            return UsdUtils.sanitize_prim_name
        return _BlenderSceneImportInternal._fbx_safe_name

    @staticmethod
    def _taken_before(nodes, node_type: Optional[str] = "transform") -> set:
        """The leaf names (namespace aside) of the scene's nodes of *node_type*
        (``None``: every node) that are not in *nodes*, what an import created:
        the names its clash renames can stand for."""
        import maya.cmds as cmds

        made = set(cmds.ls(nodes, long=True) or [])
        listed = cmds.ls(type=node_type, long=True) if node_type else cmds.ls(long=True)
        return {
            node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
            for node in listed or []
            if node not in made
        }

    @staticmethod
    def _landed_as(leaf: str, want: str, taken: set) -> bool:
        """Whether the import's *leaf* is *want* as Maya renamed it on a clash
        (``CoreUtils.is_clash_variant``). Only where a node from before the import
        holds *want* (*taken*, :meth:`_taken_before`): Maya renames only then, so
        a name the import lacks never claims another object's."""
        from mayatk.core_utils._core_utils import CoreUtils

        return want in taken and CoreUtils.is_clash_variant(leaf, want)

    @staticmethod
    def _claim_material_name(sg: str, desired: str) -> str:
        """Reclaim *desired* for the network behind *sg* -- see
        :meth:`mayatk.mat_utils.MatUtils.claim_material_name`.

        Kept as a named seam on this class (the import's own vocabulary, and
        what its tests drive) over the shared primitive, which the Marmoset
        bake roundtrip reaches for the same reason: a rebuild created while
        the material it replaces still holds the name gets Maya's clash
        spelling, and the digit would compound on every re-send.
        """
        from mayatk.mat_utils._mat_utils import MatUtils

        return MatUtils.claim_material_name(sg, desired)

    @staticmethod
    def _blend_block_structs(path: str) -> Optional[set]:
        """The DNA struct names of every data block written to the ``.blend`` at *path*.

        Walks the block headers (skipping each payload) and resolves their SDNA
        indices through the file's own ``DNA1`` catalog, so it reads what the file
        declares without Blender. Handles both header layouts: the legacy 12-byte
        ``BLENDER<ptr><endian><ver>`` (4/8-byte pointers, 20/24-byte block headers)
        and Blender 5.0+'s ``BLENDER<size>-<fmt>v<ver>`` (32-byte block headers).
        ``None`` when the file cannot be read (unknown compression, truncated,
        not a ``.blend``) -- the caller decides what "unknown" costs.

        Built, not adopted. Blender reads the file exactly, but sparing the
        browser a Blender launch is the probe's whole point; Blender Asset
        Tracer, the maintained reader, runs inside Blender since 2.0 and is GPL
        (2.x GPL-3.0-or-later, 1.x GPL-2.0-or-later), a dependency mayatk's
        license (MIT with the Commons Clause) does not take. The block headers
        and the file's own DNA catalog are all this needs.
        """
        import struct

        try:
            fh = ptk.FileDependencies.open_decompressed(path)
        except OSError:
            return None
        if fh is None:
            return None
        try:
            with fh:
                if fh.read(7) != b"BLENDER":
                    return None
                head = fh.read(10)
                if head[:2].isdigit():  # 5.0+: the header states its own size
                    fh.seek(int(head[:2]))
                    endian, bhead = "<", struct.Struct("<4siQqq")
                    code_i, sdna_i, len_i = 0, 1, 3
                else:
                    endian = "<" if head[1:2] == b"v" else ">"
                    ptr = "Q" if head[0:1] == b"-" else "I"
                    fh.seek(12)
                    bhead = struct.Struct(f"{endian}4si{ptr}ii")
                    code_i, sdna_i, len_i = 0, 3, 1
                seen, dna = set(), None
                while True:
                    raw = fh.read(bhead.size)
                    if len(raw) < bhead.size:
                        break
                    fields = bhead.unpack(raw)
                    code, size = fields[code_i], fields[len_i]
                    if code == b"ENDB":
                        break
                    if code == b"DNA1":
                        dna = fh.read(size)
                        continue
                    seen.add(fields[sdna_i])
                    fh.seek(size, 1)
            if dna is None:
                return None
            # DNA1: SDNA NAME <n> names TYPE <n> types TLEN <shorts> STRC <n> structs,
            # each section 4-aligned; a struct is (type, n_fields, n x (type, name)).
            pos = 8

            def strings(count):
                nonlocal pos
                out = []
                for _ in range(count):
                    end = dna.index(b"\0", pos)
                    out.append(dna[pos:end].decode("ascii", "replace"))
                    pos = end + 1
                pos = (pos + 3) & ~3
                return out

            def count():
                nonlocal pos
                value = struct.unpack_from(endian + "i", dna, pos)[0]
                pos += 4
                return value

            strings(count())  # field names: not needed
            pos += 4  # TYPE
            types = strings(count())
            pos += 4 + 2 * len(types)  # TLEN
            pos = (pos + 3) & ~3
            pos += 4  # STRC
            structs = []
            for _ in range(count()):
                type_index, n_fields = struct.unpack_from(endian + "hh", dna, pos)
                pos += 4 + 4 * n_fields
                structs.append(types[type_index])
            return {structs[i] for i in seen if 0 <= i < len(structs)}
        except (OSError, struct.error, ValueError, IndexError, EOFError):
            return None


class BlenderSceneImport(ptk.LoggingMixin, _BlenderSceneImportInternal):
    """Engine: convert a .blend to FBX via headless Blender, then import it.

    Scriptable and synchronous; async affordances belong to the calling UI layer.
    """

    #: The scene files this engine converts (Blender's own): what an Import Blender
    #: Scene browser offers. Twin of blendertk's ``MayaSceneImport.SCENE_EXTENSIONS``.
    SCENE_EXTENSIONS = SUPPORTED_EXTENSIONS

    def __init__(
        self,
        blender_path: Optional[str] = None,
        log_level: str = "INFO",
        mayapy_path: Optional[str] = None,
    ):
        super().__init__()
        self.logger.setLevel(log_level)
        self._blender_path = blender_path
        # Host interpreter for the FBX -> .ma bake (see the mayapy_path property).
        self._mayapy_path = mayapy_path

    # ------------------------------------------------------------------ discovery
    @property
    def blender_path(self) -> Optional[str]:
        """The Blender executable (explicit, or discovered via the bridge's AppSpec)."""
        if not self._blender_path:
            self._blender_path = _SPEC.app.resolve()
        return self._blender_path

    @blender_path.setter
    def blender_path(self, value: Optional[str]) -> None:
        self._blender_path = value

    def require_blender(self) -> str:
        """Return :attr:`blender_path` or raise the spec's not-found error."""
        blender_exe = self.blender_path
        if not blender_exe:
            raise FileNotFoundError(_SPEC.app.not_found_message)
        return blender_exe

    # ------------------------------------------------------------------ discovery (browser API)
    @staticmethod
    def find_scenes(
        root_dir: str,
        recursive: bool = False,
        extensions: Optional[Sequence[str]] = None,
    ) -> List[str]:
        """Every importable Blender scene (``.blend``) under *root_dir* — sorted abs paths.

        The discovery half of the import: pairs with :meth:`import_scene` so a browser can
        list convertible Blender scenes with one call, using the SAME extension set the
        importer accepts. USD sources are import-capable too but are not *Blender scenes*, so
        they are intentionally excluded here. ``.blend1`` backups never match ``*.blend``.

        *extensions* narrows or widens that default — a browser listing *bakeable* rows
        passes :data:`BAKE_SOURCE_EXTENSIONS` (which adds ``.fbx``), one listing every
        convertible source passes :data:`CONVERTIBLE_EXTENSIONS` (which adds the glTF
        containers ``import_scene`` also accepts), or the subset the user has enabled.
        """
        if not (root_dir and os.path.isdir(root_dir)):
            return []
        inc = [f"*{ext}" for ext in (extensions or SUPPORTED_EXTENSIONS)]
        found = ptk.FileUtils.get_dir_contents(
            root_dir, content="filepath", recursive=recursive, inc_files=inc
        )
        return sorted(os.path.normpath(p) for p in found)

    # DNA structs whose presence means the scene carries rig LOGIC that ``rig_mode
    # "rig"`` could transfer: every constraint (object or pose bone -- IK included)
    # writes a ``bConstraint``, every driver a ``ChannelDriver``.
    _RIG_LOGIC_STRUCTS = frozenset({"bConstraint", "ChannelDriver"})

    @classmethod
    def scene_has_complex_animation(cls, src_path: str) -> bool:
        """Cheap pre-conversion probe: does the ``.blend`` carry rig logic
        (constraints, IK, drivers) that a Transfer-rig conversion could carry and a
        bake would flatten to keys? Lets a browser prompt rig-vs-bake WITHOUT
        launching Blender. Mirror of blendertk's (which scans Maya scenes).

        Reads the file's block headers against its own DNA catalog
        (:meth:`_blend_block_structs`). A ``.blend`` that cannot be read here --
        zstd-compressed with no decoder in this interpreter
        (``ptk.FileDependencies.open_decompressed``) -- counts as True: the cost
        of that guess is one unneeded question, never a wrong conversion.
        ``False`` for anything that is not an existing ``.blend``.
        """
        ext = os.path.splitext(str(src_path))[1].lower()
        if ext not in SUPPORTED_EXTENSIONS or not os.path.isfile(src_path):
            return False
        structs = cls._blend_block_structs(src_path)
        return structs is None or bool(structs & cls._RIG_LOGIC_STRUCTS)

    # ------------------------------------------------------------------ conversion
    @staticmethod
    def _shared_texts() -> Dict[str, str]:
        """``{placeholder: text}`` for the texts both conversion templates share
        (:data:`_SHARED_TEXTS`): what a template's text needs placed in it to be
        the script it describes."""
        return {
            key: path.read_text(encoding="utf-8") for key, path in _SHARED_TEXTS.items()
        }

    @staticmethod
    def _template(via: str):
        """The conversion template for *via*; raises on an unknown route."""
        try:
            return _TEMPLATES[via]
        except KeyError:
            raise ValueError(
                f"via must be one of {sorted(_TEMPLATES)}, got {via!r}"
            ) from None

    def render_script(
        self,
        src_path: str,
        out_path: str,
        *,
        via: str = "fbx",
        embed_textures: bool = False,
        include_animation: bool = True,
        texture_dir: str = "",
        rig_mode: str = "auto",
    ) -> str:
        """Render the Blender-side conversion script (exposed for tests/preview).

        The script is its route's template with the texts both routes share
        placed in it (:meth:`_shared_texts`) and this run's values filled in.

        *texture_dir*: where the template unpacks the source's packed images
        (empty = no unpack). See :meth:`_texture_dir`.

        *rig_mode* (:data:`pythontk.RIG_MODES`): how the rig logic travels, on
        BOTH routes. Under ``rig`` this package's capability manifest rides into
        the template as ``RIG_CAPABILITY`` so the Blender side plans against what
        Maya can build and bakes only the rest (schema section 15); otherwise the
        template gets an empty capability and the mode alone.
        """
        if rig_mode not in ptk.RIG_MODES:
            raise ValueError(
                f"rig_mode must be one of {ptk.RIG_MODES}, not {rig_mode!r}"
            )
        capability = ""
        if rig_mode == "rig":
            import json

            from mayatk.rig_utils.rig_graph_build import RigGraphBuilder

            capability = json.dumps(RigGraphBuilder.capability())
        context = {
            # First: a shared text holds no placeholder of its own.
            **self._shared_texts(),
            "SRC_PATH": str(src_path).replace("\\", "/"),
            "INCLUDE_ANIMATION": repr(bool(include_animation)),
            "TEX_DIR": str(texture_dir or "").replace("\\", "/"),
            # Roots for the templates' one OPTIONAL toolkit pass (the scene-data
            # sections). Blender ignores PYTHONPATH, so they ride the script as the
            # bridge's do -- never the parent's whole sys.path (Maya's 3.11
            # site-packages would shadow Blender's stdlib). Not part of the
            # conversion's cache identity: the same scene converts the same.
            "EXTRA_SYS_PATH": repr(
                ptk.HandoffBridge.import_roots("blendertk", "pythontk")
            ),
            "RIG_MODE": repr(rig_mode),
            "RIG_CAPABILITY": repr(capability),
            # The manifest's version is pythontk's: no template states its own.
            "MANIFEST_VERSION": repr(ptk.HandoffManifest.VERSION),
        }
        if via == "usd":
            context["OUT_USD"] = str(out_path).replace("\\", "/")
            if embed_textures:
                self.logger.info(
                    "embed_textures has no USD-route equivalent (textures are "
                    "referenced on disk); ignored."
                )
        else:
            context["OUT_FBX"] = str(out_path).replace("\\", "/")
            context["EMBED_TEXTURES"] = repr(bool(embed_textures))
        return ptk.ScriptTemplate.render_template(self._template(via), context)

    def convert(
        self,
        src_path: str,
        out_path: str,
        *,
        via: str = "fbx",
        timeout: Optional[float] = None,
        texture_dir: Optional[str] = None,
        on_output: Optional[Callable[[Optional[str]], Optional[bool]]] = None,
        **script_opts: Any,
    ) -> "ptk.ScriptRunResult":
        """Convert *src_path* to *out_path* in a fresh headless Blender (blocking).

        *on_output* streams the child's output while it runs
        (:meth:`pythontk.ScriptRunner.run_script_to_artifact`): the conversion templates
        print :class:`pythontk.ProgressRelay` markers into it, and returning ``False``
        stops the run. *timeout* is unset by default -- a production scene converts for
        minutes, and a fixed budget kills one that is still working (measured on the
        mirror pull); a caller with a UI stops the run through *on_output* instead.

        *texture_dir*: destination for the source's unpacked images (a glTF's, and
        a .blend's that are stored in it with no file on disk); defaults to the
        source-keyed dir :meth:`_texture_dir` allocates.
        """
        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        if not os.path.isfile(src):
            raise FileNotFoundError(f"Blender scene not found: {src}")
        if not src.lower().endswith(CONVERTIBLE_EXTENSIONS):
            raise ValueError(
                f"Unsupported scene format: {src} (expected {CONVERTIBLE_EXTENSIONS})"
            )
        if texture_dir is None:
            texture_dir = self._texture_dir(src)
        blender_exe = self.require_blender()
        self.logger.info(f"Converting {os.path.basename(src)} via {blender_exe} ...")
        scratch = ptk.TempArtifacts("blender_to_mtk_src", policy="scoped")
        try:
            opened = src
            if self._is_gltf(src) and src.lower().endswith(".glb"):
                # Blender's glTF importer refuses a file whose textures need
                # KHR_texture_basisu -- every KTX2 deliverable -- so it opens a copy
                # with those images decoded (None: the file reads as it is). An
                # assist, never a gate: a file this cannot parse or decode goes to
                # Blender as it is, and Blender says what is wrong with it.
                try:
                    opened = (
                        ptk.MeshConvert.decode_glb_textures(
                            src, scratch.path(extension=".glb"), overwrite=True
                        )
                        or src
                    )
                except (ValueError, OSError, RuntimeError) as e:
                    self.logger.warning(f"KTX2 textures not decoded for Blender: {e}")
            # The conversion Blender is launched FROM Maya, so it inherits Maya's
            # environment -- an OCIO var pointing inside Maya's own install would
            # override Blender's color management with a Maya-authored config. Same
            # hand-off hazard the send path already handles; reuse the spec's helper
            # (a studio config outside Maya's tree passes through untouched).
            try:
                result = self._run_script(
                    blender_exe,
                    self.render_script(
                        opened,
                        out_path,
                        via=via,
                        texture_dir=texture_dir or "",
                        **{
                            k: v
                            for k, v in script_opts.items()
                            if k not in self._KEY_ONLY_OPTS
                        },
                    ),
                    artifact=out_path,
                    timeout=timeout,
                    env=_SPEC.launch_env(),  # None when there is nothing to strip
                    on_output=on_output,
                )
            except RuntimeError as e:
                failure = self._conversion_failure(src, e)
                if failure is e:
                    raise
                raise failure from e
        finally:
            scratch.cleanup()
        # Blender writes the manifest beside the payload: it runs without pythontk.
        ptk.HandoffManifest.fold(out_path)
        self.logger.info(
            f"Converted to {via.upper()} in {result.duration:.1f}s "
            f"({os.path.getsize(result.artifact) // 1024} KB)."
        )
        return result

    # Seam for tests (stub the Blender run without patching pythontk internals).
    @staticmethod
    def _run_script(
        app_exe, script_text, *, artifact, timeout, env=None, on_output=None
    ):
        return ptk.ScriptRunner.run_script_to_artifact(
            app_exe,
            script_text,
            artifact=artifact,
            launch_args=lambda script_path: [*_LAUNCH_ARGS, script_path],
            timeout=timeout,
            env=env,
            on_output=on_output,
        )

    def _conversion_failure(self, src: str, error: RuntimeError) -> RuntimeError:
        """*error* from a failed conversion run, as one line a person can read.

        The runner's message carries the child's whole output tail -- right for
        the log, where it goes, and 1 200 characters of traceback and temp paths in
        the message box every panel shows it in (one refusal reported three times
        over, measured on a KTX2 .glb). The box gets the child's own last word
        (``pythontk.ScriptRunner.failure_summary``). An error that is not the
        runner's (a test stub, a bug) passes through as raised.
        """
        if not hasattr(error, "output"):
            return error
        self.logger.warning(str(error))
        reason = getattr(error, "summary", None) or (
            f"exit code {getattr(error, 'returncode', '?')}; its output is in the log"
        )
        concise = RuntimeError(
            f"Blender could not convert {os.path.basename(src)}: {reason}"
        )
        concise.script_path = getattr(error, "script_path", None)
        concise.output = error.output
        return concise

    @classmethod
    def _cache_key(cls, src: str, script_opts: Dict[str, Any], via: str = "usd") -> str:
        """Deterministic tag for the conversion cache: scene identity (path +
        mtime + size), the Blender-side options that shape the artifact, the
        conversion template's own identity (per *via*, with the texts it
        shares) -- a template fix must invalidate stale cached payloads, or a
        retry after an upgrade replays the old bug -- and pythontk's version:
        the walk, the readers and every other pythontk call the script makes
        are outside its file, and an upgrade can change what they write while
        the manifest keeps its shape."""
        return ptk.CachedArtifact.key(
            sorted(script_opts.items()),
            ptk.__version__,
            ptk.HandoffManifest.VERSION,
            files=[src, cls._template(via), *_SHARED_TEXTS.values()],
        )

    def _cached_conversion(
        self,
        src: str,
        *,
        via: str,
        use_cache: bool,
        timeout: Optional[float],
        script_opts: Dict[str, Any],
        on_output: Optional[Callable[[Optional[str]], Optional[bool]]] = None,
    ) -> "ptk.CachedArtifact.Result":
        """The cached FBX/USD conversion of *src*, produced on a miss.

        Shared by :meth:`import_scene` and :meth:`bake_scene`: both need the SAME
        intermediate, so a scene that was already imported bakes without a second
        Blender launch.
        """
        ext = ".usd" if via == "usd" else ".fbx"
        self._template(via)  # validate the route before any work
        return ptk.CachedArtifact(
            "blender_to_mtk", extension=ext, max_age_days=_CACHE_MAX_AGE_DAYS
        ).get(
            self._cache_key(src, script_opts, via),
            lambda out: self.convert(
                src, out, via=via, timeout=timeout, on_output=on_output, **script_opts
            ),
            sidecars=(ptk.HandoffManifest.SUFFIX,),
            use_cache=use_cache and os.path.isfile(src),
        )

    def _gltf_fallback(self, src: str, use_cache: bool, script_opts: Dict[str, Any]):
        """``(result, via, converter label)`` of :meth:`_cached_gltf_fallback`:
        the payload is FBX whatever route was asked for."""
        return (
            self._cached_gltf_fallback(
                src, use_cache=use_cache, script_opts=script_opts
            ),
            "fbx",
            "pythontk",
        )

    def _cached_gltf_fallback(
        self, src: str, *, use_cache: bool, script_opts: Dict[str, Any]
    ) -> "ptk.CachedArtifact.Result":
        """The Blender-free conversion of glTF *src*: ``ptk.MeshConvert.gltf_to_fbx``.

        The same payload the Blender route writes -- an FBX, its texture-manifest
        manifest, images in the same source-keyed :meth:`_texture_dir` -- in the
        same store, under its own key: the converter's module joins the identity
        the way a template does, so a converter fix invalidates what it wrote.
        """
        import inspect

        include_animation = bool(script_opts.get("include_animation", True))
        key = ptk.CachedArtifact.key(
            # The version covers the converter's own helpers (the FBX writer),
            # which the module file alone does not.
            ("gltf_to_fbx", include_animation, ptk.__version__),
            files=[src, inspect.getsourcefile(ptk.MeshConvert.gltf_to_fbx)],
        )
        return ptk.CachedArtifact(
            "blender_to_mtk", extension=".fbx", max_age_days=_CACHE_MAX_AGE_DAYS
        ).get(
            key,
            lambda out: ptk.MeshConvert.gltf_to_fbx(
                src,
                out,
                texture_dir=self._texture_dir(src),
                include_animation=include_animation,
                overwrite=True,
            ),
            sidecars=(ptk.HandoffManifest.SUFFIX,),
            use_cache=use_cache and os.path.isfile(src),
        )

    # ------------------------------------------------------------------ import
    def import_scene(
        self,
        src_path: str,
        *,
        via: str = "fbx",
        cleanup: bool = True,
        use_cache: bool = True,
        timeout: Optional[float] = None,
        fbx_options: Optional[Dict[str, Any]] = None,
        shader_type: str = "auto",
        scene_settings: Any = "auto",
        scene_data: bool = True,
        progress: Optional[Callable[..., Optional[bool]]] = None,
        rig_mode: str = "auto",
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
        **script_opts: Any,
    ) -> List[str]:
        """Import the Blender scene at *src_path*; return the transforms created.

        Parameters:
            src_path: A ``.blend`` file, a glTF container (``.glb``/``.gltf``) —
                or a USD file (``.usd``/``.usda``/``.usdc``/``.usdz``), which
                short-circuits the round-trip entirely: Maya imports USD natively
                (mayaUsd), so no headless Blender, cache or manifest is involved
                (``via``/``cleanup``/``use_cache``/``timeout``/``fbx_options``/
                ``rig_mode`` are inert for USD sources).

                A glTF takes the SAME round-trip as a .blend and honours the same
                ``via`` — Maya ships no glTF importer, so headless Blender is the
                preferred way in. Two things differ, both handled Blender-side: the
                container is opened by *import* into an emptied factory scene
                rather than by ``open_mainfile``, and its images (packed in the
                container by definition) are unpacked to a source-keyed texture
                dir so both intermediates can reference them on disk. A glTF's
                metallic/roughness therefore survives the FBX route through the
                texture manifest exactly as a .blend's does. A KTX2 glTF reaches
                Blender as a copy with its images decoded (Blender's importer
                refuses ``KHR_texture_basisu``). With no Blender installed, or when
                Blender fails on the file, ``ptk.MeshConvert.gltf_to_fbx`` writes
                the same FBX + manifest payload in pure Python (``via`` is then
                FBX; see that method for what crosses).
            via: Conversion intermediate for ``.blend`` and glTF sources. ``"fbx"``
                (default) = the classic material model + texture-manifest
                manifest rebuilt through the ``GameShader`` engine; instancing
                is carried by the FBX format itself, so linked duplicates
                arrive as real Maya instances with no replay in the path.
                ``"usd"`` = ``wm.usd_export`` → mayaUsd import: materials
                arrive as native UsdPreviewSurface conversions (metallic /
                roughness / normal textures included, no texture manifest)
                and animation survives. Instancing is a recorded grouping
                (the conversion's REQUIRED manifest) replayed on import,
                GUARANTEED-OR-FAIL: the import lands in an isolation
                namespace, and a failed replay rolls it back wholesale and
                raises instead of leaving a silently flattened scene.
            cleanup: Remove the intermediate artifact on success (kept on
                failure either way, with its path logged, for debugging). Not
                applied to cached payloads -- persistence is the cache's point.
            use_cache: Reuse a prior conversion of the identical scene
                (path + mtime + size + options + per-``via`` template key) --
                a cache hit skips the Blender launch entirely. Cached payloads
                live in the temp dir under the detached-policy lifecycle
                (stale-swept after ``max_age_days``). Texture edits flow
                through even on a hit: the payload references textures on
                disk (``embed_textures`` defaults off), so Maya always loads
                the current files.
            timeout: Max seconds for the Blender-side conversion; unset by default
                (see :meth:`convert`).
            fbx_options: Forwarded to ``cmds.file`` for the FBX import
                (``via="fbx"`` only; the USD route imports with the native
                defaults).
            shader_type: Which shader the manifest rebuild targets: ``auto``
                (each material's own, the one that names the source's images
                as they are: ``MatManifest.shader_for``), or one for all in
                ``GameShader``'s own vocabulary (``stingray`` / ``open_pbr`` /
                ``standard_surface``). Same knob, same default and same
                fallback as the Blender-side send panel's "Rebuild Shader":
                pulling a .blend and being sent one run the identical rebuild,
                so they must not disagree. ``via="fbx"`` only -- the USD route
                imports native UsdPreviewSurface conversions with no manifest.
            scene_settings: Adopt the source scene's time setup — fps, playback
                + animation ranges, current frame (the manifest's ``scene``
                section, else what the intermediate itself carries; see
                :meth:`_apply_scene_manifest`). ``"auto"`` (default) adopts it
                only into a scene with no content of its own (a fresh file
                takes the source's clock; a populated scene keeps its own —
                retiming someone's existing animation is never implicit);
                ``True`` always, ``False`` never.
            progress: ``progress(current, total, message) -> bool`` -- the shape
                uitk's ``progress_adapter`` gives a footer bar -- fed by
                :class:`pythontk.ProgressRelay` over the Blender conversion and the
                import; returning ``False`` stops the conversion (the child is
                killed) or the import before its payload lands, with
                :class:`pythontk.OperationCancelled`; once it has landed, the
                import finishes and the request is logged (:meth:`import_payload`).
            scene_data: Land the source scene's records -- its shots, its
                emissive groups -- from the conversion's ``shots`` / ``records``
                sections (:meth:`_apply_scene_data`; on by default, the
                conversion decides what travels). Was ``shots``.
            rig_mode: How the source's rig logic travels, on EITHER route
                (:data:`pythontk.RIG_MODES`). Both Blender exporters sample
                the EVALUATED scene, so driven motion always arrives as keys
                and ``"auto"`` (default) / ``"bake"`` / ``"raw"`` convert
                identically on this direction; ``"rig"`` additionally ships the
                rig as a RigGraph planned against THIS package's capability and
                rebuilds it here as native constraints / drivers, each verified
                against the source's samples and left to its keys on a miss.
                Mirror of blendertk's.
            reduce_keys: How the imported (baked, per-frame) animation is reduced
                before it is yours to edit: an ``AnimUtils.OPTIMIZE_LEVELS`` key
                (``True`` = the default level, falsy = keep every key); the default
                ``"extremes"`` holds each curve's shape within
                :attr:`KEY_REDUCTION_MAX_ERROR`. An unknown level raises before
                anything runs. Mirror of blendertk's. A USD *source* imports as it is.
            **script_opts: Blender-side knobs (``embed_textures`` /
                ``include_animation``; ``embed_textures`` is FBX-route only).
        """
        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.env_utils._env_utils import EnvUtils
        from mayatk.node_utils.data_nodes import DataNodes

        # Decided BEFORE the import: "no content" must describe the scene the
        # user had, not the one the import just filled.
        adopt_scene = scene_settings is True or (
            scene_settings == "auto" and not EnvUtils.scene_has_content()
        )
        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        if os.path.splitext(src)[1].lower() in USD_EXTENSIONS:
            # USD fast path: native import, no headless-Blender round-trip at all.
            from mayatk.env_utils.usd import UsdUtils

            if not os.path.isfile(src):
                raise FileNotFoundError(f"USD file not found: {src}")
            self.logger.info(
                f"USD source — importing natively (no Blender conversion): {src}"
            )
            relay = ptk.ProgressRelay(progress, stages=1)
            self._step(relay, 0, 0, 1, "Maya: Importing the USD")
            # A foreign layer -- the user's own file, not the bridge's payload:
            # conformed into this scene's unit and up axis (a Blender default
            # export is metre / Z-up, which mayaUsd reads 100x small, lying down).
            imported = self._transforms(UsdUtils.import_scene(src, conform=True))
            if adopt_scene:
                self._apply_scene_manifest(None, src)
            relay.report(0, 1, 1, "Maya: Imported")
            self.logger.info(f"Imported {len(imported)} object(s) from {src_path}.")
            return imported

        reduce_keys = AnimUtils.normalize_optimize_level(reduce_keys)
        self._rig_mode_opts(script_opts, rig_mode)
        relay = ptk.ProgressRelay(progress, stages=2)
        converter = "Blender"
        if self._is_gltf(src) and not self.blender_path:
            # Blender is preferred for a glTF, never required.
            if not os.path.isfile(src):
                raise FileNotFoundError(f"glTF not found: {src}")
            self.logger.info(
                "No Blender found; converting with pythontk's built-in glTF -> FBX."
            )
            got, via, converter = self._gltf_fallback(src, use_cache, script_opts)
        else:
            try:
                got = self._cached_conversion(
                    src,
                    via=via,
                    use_cache=use_cache,
                    timeout=timeout,
                    script_opts=script_opts,
                    on_output=relay.reader(0, "Blender"),
                )
            except ptk.OperationCancelled:
                raise
            except Exception as e:  # noqa: BLE001 -- any Blender failure on a glTF
                if not (self._is_gltf(src) and os.path.isfile(src)):
                    raise
                self.logger.warning(
                    f"{e} -- converting with pythontk's built-in glTF -> FBX instead."
                )
                try:
                    got, via, converter = self._gltf_fallback(
                        src, use_cache, script_opts
                    )
                except Exception as fallback:  # noqa: BLE001 -- report both
                    raise RuntimeError(
                        f"{e}; the built-in converter failed too: {fallback}"
                    ) from fallback
        out_path, tmp = got.path, got.scratch
        relay.report(
            0,
            1,
            1,
            f"{converter}: "
            + ("reused the cached conversion" if got.hit else "converted"),
        )

        # Both routes' manifest states what their format cannot. FBX: the
        # textures (metallic/roughness/ao and the packed game-engine maps).
        # USD: materials arrive natively, but instance RELATIONSHIPS do not
        # survive a flattened export -- they are replayed below as real Maya
        # instances (shared shapes under multiple transforms).
        if via == "usd" and not ptk.HandoffManifest.read(out_path).present:
            # The conversion ALWAYS writes it (empty groups included) and
            # withholds the USD when it can't -- a missing manifest means a
            # stale or hand-damaged payload, and importing it could silently
            # flatten linked duplicates. Refuse before touching the scene.
            raise RuntimeError(
                f"The USD conversion carries no manifest: {out_path}. Nothing was "
                "imported (a flat import could silently lose instancing); clear "
                "the conversion cache or re-pull via FBX."
            )
        # The textures a glTF's conversion unpacked (or an FBX's extracted media)
        # sit in temp: the imported nodes are moved onto a project copy.
        project = DataNodes.scene_project_root()
        try:
            imported = self.import_payload(
                out_path,
                via=via,
                fbx_options=fbx_options,
                shader_type=shader_type,
                adopt_scene=adopt_scene,
                scene_data=scene_data,
                step=lambda done, total, text: relay.report(
                    1, done, total, "Maya: " + text
                ),
                media_home=self._media_home(src, project) if project else None,
                reduce_keys=reduce_keys,
            )
        except Exception:
            if tmp is not None and os.path.isfile(out_path):
                self.logger.warning(
                    f"Keeping intermediate {via.upper()} for debugging: {out_path}"
                )
            raise
        if cleanup and tmp is not None:
            tmp.cleanup()
        relay.report(1, 1, 1, "Maya: Imported")
        self.logger.info(f"Imported {len(imported)} object(s) from {src_path}.")
        return imported

    def import_payload(
        self,
        payload_path: str,
        *,
        via: str = "fbx",
        fbx_options: Optional[Dict[str, Any]] = None,
        shader_type: str = "auto",
        adopt_scene: bool = False,
        scene_data: bool = True,
        step: Optional[Callable[[int, int, str], Any]] = None,
        media_home: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = False,
    ) -> List[str]:
        """Import the conversion payload at *payload_path* -- the FBX or USD plus
        the manifest it carries (``ptk.HandoffManifest``) -- and replay every
        section of it onto what arrived; return the transforms created.

        The ONE consumer of a conversion's payload: :meth:`import_scene` calls it
        in-process and the bake template (``_bake_scene.py``) calls it in a
        headless mayapy, so both routes rebuild empties, instances, materials,
        the scene clock, the scene records and the rig the same way whichever way the
        scene comes in (the mirror of blendertk's ``MayaSceneImport.import_payload``).

        The landing is one file operation, as Maya's own import is. Maya's import
        clears the undo queue and cannot be undone (measured: the FBX route's
        import and the USD route's ``file -import`` alike), so nothing the replay
        does is recorded: an edit left on the queue was a Ctrl+Z that unpicked the
        import (a texture pointed back into temp, an escaped name restored, a USD
        import back in its isolation namespace). Nor is any of it left half done:
        a stop is honored until the payload lands, and from then on each step that
        fails is logged and skipped, so the scene holds the whole import or none.

        Parameters:
            payload_path: The intermediate. A USD that carries no manifest is a
                hand-fed stage with nothing to replay (the bridge's own
                conversions always carry one, and :meth:`import_scene` refuses
                before touching the scene).
            via: ``"fbx"`` / ``"usd"`` -- which importer runs, and how the
                manifest's names are spelled.
            fbx_options, shader_type, scene_data: As :meth:`import_scene`.
            adopt_scene: Adopt the source scene's time setup -- the caller's
                decision (:meth:`import_scene`'s ``scene_settings`` policy;
                always, for a fresh bake).
            step: ``step(done, total, text) -> bool`` called between the phases;
                ``False`` asks to stop. Before the payload lands that raises
                :class:`pythontk.OperationCancelled` with nothing imported; once it
                has landed, the landing finishes and the request is logged.
            media_home: Where the textures the import would read from temp
                (a glTF's unpacked images, an FBX's extracted ``.fbm``) are
                copied, the new file nodes repointed there
                (:meth:`_rehome_temp_media`) -- a saved scene must not name a
                file the temp sweep reclaims. ``None`` leaves them.
            reduce_keys: As :meth:`import_scene`; off here: a hand-off a person
                sends lands with the keys it was written with.

        Raises:
            RuntimeError: The manifest is of a version this reader does not
                read (``ptk.HandoffManifest.refused``, naming both numbers), or
                a USD's is unreadable; nothing was imported.
            pythontk.OperationCancelled: *step* asked to stop before the payload
                landed; nothing was imported.
        """
        import maya.cmds as cmds
        from mayatk.anim_utils._anim_utils import AnimUtils
        from mayatk.core_utils._core_utils import CoreUtils

        # First: an unknown level is a setup to fix, before anything is imported.
        level = AnimUtils.normalize_optimize_level(reduce_keys)
        manifest = ptk.HandoffManifest.read(payload_path)
        if manifest.refused:
            # A hand-off from a toolkit newer or older than this one (the refusal
            # names the side that updates): a setup to fix,
            # never a scene landed without what its manifest held.
            raise RuntimeError(manifest.refused)
        if via == "usd" and manifest.unreadable:
            # A USD flattens its instancing and the manifest replays it: a damaged
            # one is refused as import_scene refuses a missing one, never a
            # scene landed flat.
            raise RuntimeError(
                f"Unreadable USD manifest: {manifest.path}. Nothing was imported "
                "(a flat import could silently lose instancing); clear the "
                "conversion cache or re-pull via FBX."
            )
        files_before = set(cmds.ls(type="file") or [])
        # What Maya's importers (and pxr) are handed: Maya opens files through the
        # ANSI code page, and the payload sits under %TEMP% ("File not found" under
        # a Cyrillic TEMP on cp1252). The 8.3 form where that differs.
        maya_path = ptk.AppLauncher.ansi_safe_path(payload_path)
        if manifest.unreadable:
            # Not fatal -- the payload's geometry still lands -- but every
            # section the producer meant to send is about to be skipped.
            self.logger.warning(
                f"Unreadable manifest {manifest.path}; its sections are skipped."
            )
        # The scene sections that follow the carrier-specific rebuild, declared
        # once: each names the section it replays, the gate that admits it and
        # what its failure costs. Built here, before the import, so the progress
        # total counts the steps that will really run; the closures read
        # ``imported`` when the plan runs it, not now. Adding a section to the
        # hand-off is a line here (see ``pythontk.ManifestPlan``).
        plan = manifest.plan(
            on_error=self._section_failed, cancel_prefix="Import stopped before"
        )
        # NOT section-gated: with no ``scene`` section this falls back to the
        # payload file's own time setup, which is the point of the option.
        plan.add(
            None,
            "Adopting the scene clock",
            lambda: self._apply_scene_manifest(manifest, maya_path),
            when=bool(adopt_scene),
            best_effort=True,
        )
        # Before the records: a claim names the curves this replay creates (an
        # opacity fade is encoded as the gap between two ``.visibility`` keys).
        plan.add(
            manifest.VISIBILITY,
            "Replaying visibility",
            lambda: self._apply_visibility_manifest(manifest, imported, via),
            best_effort=True,
        )
        # Each light built once, by the adapter, on the node that arrived on its
        # path -- whatever the importer made of it. Gated on the section being
        # there, empty or not: an empty one still names the importer's lights
        # that no statement claims.
        plan.add(
            None,
            "Building the lights",
            lambda: self._apply_lights(manifest, landed, carrier=via),
            when=manifest.LIGHTS in manifest,
            best_effort=True,
        )
        plan.add(
            None,
            "Reducing baked keys",
            lambda: self._reduce_keys(imported, level),
            when=bool(level),
            best_effort=True,
        )
        # Memberships and claims name what every step above rebuilt. Gated on
        # either section the records ride (``pythontk.RecordTransfer``).
        plan.add(
            None,
            "Landing the scene data",
            lambda: self._apply_scene_data(manifest, imported, carrier=via),
            when=bool(scene_data)
            and (
                manifest.carries(manifest.SHOTS) or manifest.carries(manifest.RECORDS)
            ),
            best_effort=True,
        )
        # After the clock and the shots: the build verifies at source frames.
        plan.add(
            manifest.RIG,
            "Building the rig",
            lambda: self._apply_rig_section(manifest, imported, is_usd=via == "usd"),
            best_effort=True,
        )
        total = 2 + len(plan)

        stop_asked = False

        def report(done: int, text: str) -> None:
            nonlocal stop_asked
            if step is None or step(done, total, text) is not False:
                return
            if not done:
                raise ptk.OperationCancelled(f"Import stopped before: {text}")
            if not stop_asked:
                stop_asked = True
                self.logger.warning(
                    "Asked to stop after the payload landed; finishing the import "
                    "(Maya cannot undo an import, so a stop would leave half of it)."
                )

        # Each transform the import lands, by its path as the importer made it
        # (``_landed_paths``): what the lights section's paths name.
        landed: List[Tuple[Any, Tuple[str, ...]]] = []
        with CoreUtils.undo_disabled():
            report(0, f"Importing the {via.upper()}")
            ns = ""
            try:
                if via == "usd":
                    from mayatk.env_utils.usd import UsdUtils

                    # Isolation namespace: prim->node names stay exact for the
                    # replay below no matter what the open scene already contains
                    # (merged back to the root on success, clash renames and all).
                    ns, n = "_usd_pull", 1
                    while cmds.namespace(exists=ns):
                        ns, n = f"_usd_pull{n}", n + 1
                    # mayaUsd's own shading names: the replay below keys each
                    # material on its shading GROUP (the Material prim's name).
                    new_nodes = UsdUtils.import_scene(
                        maya_path,
                        namespace=ns,
                        material_names="shading_group",
                        conform=False,  # the conversion wrote it in this scene's frame
                    )
                    # In the isolation namespace, before any replay renames,
                    # merges or collapses: the prims' own names.
                    landed = self._landed_paths(new_nodes)
                    # A stated light whose prim mayaUsd reads as nothing (a
                    # DiskLight) lands as a transform at its prim, for the build:
                    # first, so its parent reads as the group it is.
                    made = self._land_unread_lights(maya_path, manifest, landed, ns)
                    # Empties -> correct node types, the USD way round: every
                    # Empty arrives SHAPELESS (Xform prims), so the point markers
                    # get their locator shapes back from the manifest's ``empties``
                    # section / the children heuristic (see the method). The
                    # landed lights are no Empties.
                    self._restore_usd_locators(new_nodes, manifest)
                    new_nodes = list(new_nodes) + made
                    landed += self._landed_paths(made)
                else:
                    new_nodes = self._import_fbx(maya_path, fbx_options)
                    landed = self._landed_paths(new_nodes)
                    # Empties -> correct node types (the importer makes every FBX
                    # null a locator; see the method). The manifest's ``empties``
                    # section, when the conversion wrote one, overrides the
                    # children-based heuristic. Fidelity, after the payload landed:
                    # logged, never the import (this route has no namespace to roll
                    # back).
                    self._best_effort(
                        "Restoring empty groups",
                        lambda: self._restore_empty_groups(new_nodes, manifest),
                    )
            except Exception:
                # UsdUtils creates the isolation namespace BEFORE the file command,
                # so a failed import (corrupt payload) would leak an empty namespace
                # into the scene. Cleanup must never mask the real error.
                try:
                    if ns and cmds.namespace(exists=ns):
                        cmds.namespace(removeNamespace=ns, deleteNamespaceContent=True)
                except Exception:  # noqa: BLE001
                    pass
                raise
            report(1, "Rebuilding instances and materials")
            if via == "usd":
                # Rebuild real Maya instances from Blender's linked duplicates.
                # GUARANTEED-OR-FAIL: a partially-shared scene renders correctly and
                # only betrays itself when an artist edits one "instance" and its
                # siblings don't follow -- so a failed replay rolls the whole import
                # back (the isolation namespace makes that atomic) and raises.
                # Gated on the section being THERE, as blendertk's twin gates it:
                # an empty one is a producer that looked and found none (replayed,
                # its spelling checked), while a manifest without one -- a Blender
                # send's with no linked duplicate in it -- has nothing to replay
                # and no spelling to check.
                try:
                    if manifest.INSTANCES in manifest:
                        self._apply_instance_manifest(manifest, new_nodes)
                    merged = self._merge_import_namespace(ns, new_nodes, all_nodes=True)
                    imported = self._transforms(merged)
                except Exception:
                    cmds.namespace(removeNamespace=ns, deleteNamespaceContent=True)
                    raise
                # Before the materials, and before anything matches by name: the round
                # trip nests an inert transform around an object every pass, without
                # bound (see the method).
                imported_handles = CoreUtils.node_handles(imported)
                merged_handles = CoreUtils.node_handles(merged)
                self._best_effort(
                    "Collapsing nested transform levels",
                    lambda: self._collapse_usd_wrappers(imported),
                )
                # The collapse deletes levels and lifts what they held: captured
                # before it, the list this returns (and every "Imported N object(s)"
                # count built on it) named deleted nodes and stale paths.
                imported = self._transforms(CoreUtils.resolve_handles(imported_handles))
                merged = CoreUtils.resolve_handles(merged_handles)
                # Materials: the native usdPreviewSurface networks are the baseline;
                # the manifest (the FBX route's) rebuilds the textured ones as the
                # requested SHADER_TYPE -- Blender's exporter writes only
                # Principled-direct images, and the pipeline downstream reads the
                # game shader's declared slots, not usdPreviewSurface. Non-fatal.
                if manifest:
                    self._best_effort(
                        "Texture-manifest rebuild (keeping the USD materials)",
                        lambda: self._apply_texture_manifest(
                            manifest,
                            merged,
                            shader_type=shader_type,
                            carrier="usd",
                            media_home=media_home,
                        ),
                    )
                # What the manifest did not rebuild (flat materials) still wears
                # mayaUsd's usdPreviewSurface node, named after its Blender BSDF.
                self._best_effort(
                    "usdPreviewSurface conversion",
                    lambda: self._convert_usd_preview_shaders(merged),
                )
            else:
                if manifest:
                    # Before the materials: re-instancing routes shading through
                    # instObjGroups, and the replay re-asserts each member's own
                    # assignment once the group is rebuilt.
                    #
                    # Gated on the SECTION, not just the manifest: the replay's first
                    # act is to refuse one whose `format` is not the spelling it
                    # reads, and every payload written before this route carried
                    # instances has no `format` at all -- so an ungated call would warn
                    # about a missing spelling on scenes that simply have nothing to
                    # replay. A payload that DOES carry the section and spells it
                    # wrongly still fails, which is the point of the gate there.
                    #
                    # Best-effort HERE, where the USD route rolls the import back and
                    # raises. That guarantee rests on the isolation namespace, which
                    # makes prim->node names exact AND the rollback atomic; this route
                    # has neither, so the replay is not strict: a member Maya renamed
                    # on a clash (an import into a populated scene) resolves by its
                    # clash digit where that is unambiguous, and a set it cannot
                    # resolve is named and left as the carrier landed it. Under-
                    # delivering is never silent: the replay logs what it rebuilt, what
                    # the carrier had already shared, and what it left.
                    if manifest.carries(manifest.INSTANCES):
                        self._best_effort(
                            "Instance rebuild (keeping the carrier's own sharing)",
                            lambda: self._apply_instance_manifest(
                                manifest, new_nodes, strict=False, carrier=via
                            ),
                        )
                    # Structurally non-fatal: a bad manifest must never abort an
                    # import whose FBX already landed (materials just stay classic).
                    self._best_effort(
                        "Texture-manifest rebuild (keeping the FBX materials)",
                        lambda: self._apply_texture_manifest(
                            manifest, new_nodes, shader_type=shader_type, media_home=media_home
                        ),
                    )
                imported = self._transforms(new_nodes)
            # Before any step reads a curve.
            self._best_effort("Holding still channels", lambda: self._hold_still_channels(imported))
            plan.run(progress=lambda done, _total, text: report(2 + done, text))
            # LAST, and deliberately: every replay above matches nodes by the
            # importer's spelling (``_carrier_spelling`` / ``_landed_as``), so
            # the names may only be repaired once none of them will look again. FBX
            # only -- both residues are that importer's, and a USD prim name arrives
            # already sanitized (running the repair there would rename on signatures
            # the USD route never produces).
            if via != "usd":
                imported = (
                    self._best_effort(
                        "Import name/attribute cleanup",
                        lambda: self._clean_import_residue(imported, new_nodes),
                    )
                    or imported
                )
            if media_home:
                fresh = [n for n in cmds.ls(type="file") or [] if n not in files_before]
                self._best_effort(
                    "Moving the textures out of temp",
                    lambda: self._rehome_temp_media(fresh, media_home),
                )
            return imported

    @staticmethod
    def release_payload(payload_path: str) -> bool:
        """Remove the hand-off at *payload_path* (its file and everything written
        beside it under its name) now that the open scene has it; did it go?

        Called by the script the sending app launched, the one reader that knows
        when it is done (``ptk.TempArtifacts.reclaim``). Kept whole where the
        scene still opens a file of it: a texture no project took in
        (:meth:`_rehome_temp_media`). Mirror of blendertk's
        ``MayaSceneImport.release_payload``."""
        import maya.cmds as cmds

        return ptk.TempArtifacts.reclaim(
            payload_path, still_read=cmds.file(query=True, list=True) or ()
        )

    @staticmethod
    def _rehome_temp_media(file_nodes: List[str], media_home: str) -> int:
        """Copy every texture of the file nodes *file_nodes* that lives in temp
        into *media_home* and repoint the node there; return how many moved.

        The conversion unpacks a glTF's images, and Maya extracts an FBX's
        embedded media, into the temp root, so the imported nodes -- and a bake
        saved from them -- named files the age sweep reclaims. One copy per
        file; a same-named different file takes a free name.
        """
        import maya.cmds as cmds

        copied: Dict[str, str] = {}
        moved = 0
        for node in cmds.ls(file_nodes, type="file") or []:
            plug = f"{node}.fileTextureName"
            path = cmds.getAttr(plug) or ""
            if not (path and os.path.isfile(path) and ptk.TempArtifacts.contains(path)):
                continue
            key = os.path.normcase(os.path.realpath(path))
            target = copied.get(key)
            if target is None:
                os.makedirs(media_home, exist_ok=True)
                stem, ext = os.path.splitext(os.path.basename(path))
                target = os.path.join(media_home, stem + ext)
                if os.path.isfile(target) and not ptk.FileUtils.has_same_content(
                    path, target
                ):
                    target = ptk.FileUtils.unique_path(
                        media_home, stem, ext, claims=os.listdir(media_home)
                    )
                if not os.path.isfile(target):
                    shutil.copy2(path, target)
                copied[key] = target
            cmds.setAttr(plug, target, type="string")
            moved += 1
        if moved:
            _logger.info(f"Moved {len(copied)} texture(s) out of temp to {media_home}.")
        return moved

    def _clean_import_residue(
        self, imported: List[str], new_nodes: List[str]
    ) -> List[str]:
        """Undo what Maya's FBX importer escaped in *new_nodes*; return *imported*
        re-resolved (the renames invalidate the paths handed in). FBX route only
        (see the call site).

        Three kinds of residue, all measured on the production module over a
        ``.ma -> .blend -> .ma`` round trip, and the first two COMPOUNDING (the
        source scene contained no ``FBXASC`` at all; one round trip produced
        13 063 occurrences and two produced 13 683):

        * **Names.** Blender's duplicate suffix is a dot, which Maya's FBX importer
          spells ``FBXASC046`` -- ``WIRE_LOOMS`` came back as
          ``WIRE_LOOMSFBXASC046001`` on 786 DAG nodes. The repair is the one the
          Scene Exporter's ``check_mangled_names`` already demands
          (:meth:`mayatk.core_utils.diagnostics.SceneDiagnostics.repair_mangled_names`,
          whose ``MANGLED_NAME_RE`` matches ``FBXASC\\d{3}``) -- so without this the
          bridge was handing the exporter scenes its own check rejects. Scoped to
          the escape, NOT to everything that repair can rename (see below).
        * **Attributes.** :data:`_BLENDER_FBX_RENDER_STAT_ATTRS` -- see there.
        * **Dead utility nodes.** Maya's importer builds a ``setRange`` per
          imported mesh to remap roughness onto specular power, and most are born
          reaching no shader at all -- so they are in NO material's history and
          ``_purge_orphans`` (which walks the REPLACED materials) provably cannot
          see them: it cleared 8 of 486 on the production module. Swept here
          instead, scoped to this import's own nodes and only where
          :meth:`_is_wired` says nothing is left downstream, with the textures
          that fed nothing else.

        Best-effort by contract: a scene whose geometry landed must never be lost
        to cosmetics.
        """
        import maya.cmds as cmds

        from mayatk.core_utils.diagnostics.scene_diag import SceneDiagnostics

        # ONE walk of the payload: a production pull carries thousands of nodes and
        # both questions below are asked of each of them.
        #
        # The rename scope is what the CARRIER mangled, not everything the repair CAN
        # rename. ``MANGLED_NAME_RE`` also matches ``__uninst`` / ``__RZTMP`` (Maya
        # scratch tokens a Blender payload cannot contain) and ``_{3,}`` -- and that
        # last one is authored content: a Blender object an artist named ``FOO___BAR``
        # is not mangled, and an import must not quietly rewrite it. So only nodes
        # carrying the importer's own escape are handed over, a mangled shape through
        # its TRANSFORM (the repair derives shape names from there).
        ours = cmds.ls(new_nodes, long=True) or []

        # Names the importer escaped. A string walk: the Maya calls below are asked
        # only of the few that match.
        offenders, seen = [], set()
        for node in ours:
            if "FBXASC" not in node.rsplit("|", 1)[-1]:
                continue
            owner = node
            if cmds.ls(node, shapes=True):
                owner = (
                    cmds.listRelatives(node, parent=True, fullPath=True) or [node]
                )[0]
            if owner not in seen:
                seen.add(owner)
                offenders.append(owner)

        # The render-stat attributes, found by PLUG PATTERN rather than by asking
        # every node about every one of them: three `ls` calls instead of one
        # `attributeQuery` per node per attribute. Measured on the production
        # payload, which carries 3 057 of them across 4 742 new nodes: 14 226 calls
        # and 1.178s became 3 calls and 0.031s, for the identical set of plugs.
        # Scene-wide, so the result is intersected with what this import created --
        # a pre-existing node wearing the same attribute is not ours to strip.
        stripped = 0
        imported_nodes = set(ours)
        for attr in _BLENDER_FBX_RENDER_STAT_ATTRS:
            # ``recursive`` is what makes ``*`` reach into namespaces: without it the
            # pattern matches the root namespace only, so an import that landed in
            # one (a caller with a current namespace set, a payload imported under
            # its own) would keep every attribute -- silently, and faster, which is
            # how a sweep that stops working looks exactly like one that had nothing
            # to do. The per-node check this replaced had no such blind spot.
            for plug in cmds.ls(f"*.{attr}", long=True, recursive=True) or []:
                if plug.rsplit(".", 1)[0] not in imported_nodes:
                    continue
                try:
                    cmds.setAttr(plug, lock=False)
                    cmds.deleteAttr(plug)
                    stripped += 1
                except RuntimeError as e:  # locked/referenced -- never fatal
                    self.logger.debug(f"Could not strip {plug}: {e}")
        if stripped:
            self.logger.info(
                f"Stripped {stripped} FBX render-stat attribute(s) the carrier added."
            )

        self._strip_fabricated_shear(imported)

        dead = [
            n
            for n in (cmds.ls(new_nodes, type=_IMPORT_UTILITY_NODE_TYPES) or [])
            if not self._is_wired(n)
        ]
        if dead:
            # Nearest first: a texture, then what places it.
            fed = [
                n
                for n in cmds.listHistory(dead) or []
                if n not in dead and n in imported_nodes and cmds.nodeType(n) in _REPLACED_NETWORK_NODE_TYPES
            ]
            try:
                cmds.delete(dead)
                for node in fed:
                    if cmds.objExists(node) and not self._is_wired(node):
                        cmds.delete(node)
                self.logger.info(
                    f"Removed {len(dead)} utility node(s) the importer left driving "
                    "nothing."
                )
            except RuntimeError as e:  # referenced/locked -- never fatal
                self.logger.debug(f"Could not remove dead utility nodes: {e}")

        # UUIDs: the repair renames deepest-first, so every path handed in is stale
        # on the way out. Re-resolved in the SAME spelling ``_transforms`` returns
        # (shortest-unique, not long) -- this is the value callers get back.
        uuids = cmds.ls(imported, uuid=True) or []
        # Exactly the escaped nodes, decoded rather than cleaned: as roots with
        # descendants the repair renamed an authored ``Sword___Blade`` under an
        # escaped bone, and cleaning collapsed ``DEF__spine`` to ``DEF_spine``.
        repaired = SceneDiagnostics.repair_mangled_names(
            offenders, descend=False, decode_only=True
        )
        if repaired.get("renamed"):
            self.logger.info(
                f"Repaired {len(repaired['renamed'])} name(s) the FBX importer "
                f"escaped, and conformed {repaired.get('shapes_conformed', 0)} shape(s)."
            )
        return (cmds.ls(uuids) or []) if uuids else imported

    def _strip_fabricated_shear(self, imported: List[str]) -> int:
        """Delete shear animation the carrier cannot have sent; return the count.

        FBX has no shear channel -- Blender's exporter writes Lcl Translation,
        Rotation and Scaling and nothing else -- so a shear CURVE on an FBX import
        was fabricated downstream by decomposing a sampled matrix. One whose
        values never leave zero is the denormal residue of that decomposition:
        measured on a production module, 9 curves of 4742 keys each, every value
        ``-3.7e-30``, on 3 of ~1800 objects. They are invisible in the viewport and
        cost ~42 000 keys, and they appear on some conversions and not others --
        which is what kept an otherwise-settled round trip from reaching a fixed
        point (`anim_curves` 1801 -> 1828 -> 1819 with every other channel stable).

        Only all-but-zero curves go. A shear curve carrying a real value is left
        alone: it cannot have come from this carrier, so something else authored it
        and this is not the pass to second-guess that.

        Deliberately not ``AnimUtils.get_static_curves``, which finds curves that are
        merely CONSTANT: a constant translate curve an artist keyed is not junk, while
        the question here is narrower -- constant AT ZERO, on a channel the carrier
        cannot send at all.

        Asked of the three CHILD plugs, not the ``shear`` compound:
        ``listConnections`` on a compound reports the compound's own connections and
        says nothing about its children, so the compound form silently found nothing.
        """
        import maya.cmds as cmds

        # Long and short: a plug listConnections hands back is not promised to
        # spell its attribute either way.
        shear_plugs = ("shearXY", "shearXZ", "shearYZ", "shxy", "shxz", "shyz")
        transforms = cmds.ls(imported, type="transform", long=True) or []
        # ONE query for the whole payload, filtered to the shear channels here:
        # asked per node and per plug it was ~5 400 calls on a production pull,
        # in the release that removed 14 000 per-node queries from this path.
        pairs = (
            cmds.listConnections(
                transforms,
                source=True,
                destination=False,
                type="animCurve",
                connections=True,
                plugs=True,
            )
            if transforms
            else None
        ) or []
        driving = list(
            dict.fromkeys(
                source.split(".", 1)[0]
                for plug, source in zip(pairs[::2], pairs[1::2])
                if plug.rsplit(".", 1)[-1] in shear_plugs
            )
        )
        removed: List[str] = []
        for curve in driving:
            # One curve can drive more than one plug. Deleting it because ONE of
            # them is shear would take the other channels' animation with it.
            driven = (
                cmds.listConnections(
                    f"{curve}.output", source=False, destination=True, plugs=True
                )
                or []
            )
            if any(d.rsplit(".", 1)[-1] not in shear_plugs for d in driven):
                continue
            values = cmds.keyframe(curve, query=True, valueChange=True) or []
            if values and max(abs(v) for v in values) < 1e-12:
                removed.append(curve)
        if removed:
            try:
                cmds.delete(removed)
                self.logger.info(
                    f"Removed {len(removed)} all-zero shear curve(s) a matrix "
                    "decomposition left behind (FBX carries no shear)."
                )
            except RuntimeError as e:  # referenced/locked -- never fatal
                self.logger.debug(f"Could not remove fabricated shear: {e}")
                return 0
        return len(removed)

    #: The largest deviation an ``"extremes"`` key reduction may leave on a curve, by
    #: its type: in centimeters, radians and scale factor. Mirror of blendertk's one
    #: number (1e-4 m, radians, factor), in the units Maya's curves hold.
    KEY_REDUCTION_MAX_ERROR = {"animCurveTL": 1e-2, "animCurveTA": 1e-4, "animCurveTU": 1e-4}

    #: The channels :meth:`_hold_still_channels` judges, as a plug may spell them.
    _TRS_PLUGS = frozenset(
        f"{long_or_short}{axis}"
        for pair in (("translate", "t"), ("rotate", "r"), ("scale", "s"))
        for long_or_short, axes in zip(pair, ("XYZ", "xyz"))
        for axis in axes
    )

    def _hold_still_channels(self, imported: List[str]) -> int:
        """Hold each transform channel whose samples all lie within :data:`_STILL`
        at its first value, its curve deleted; return how many.

        A translation is judged in world space, through its parent's scale. A
        curve that drives anything but transform channels is left alone."""
        import maya.api.OpenMaya as om
        import maya.api.OpenMayaAnim as oma
        import maya.cmds as cmds

        transforms = cmds.ls(imported, type="transform", long=True) or []
        # ONE query for the whole payload, as _strip_fabricated_shear asks it.
        pairs = (
            cmds.listConnections(
                transforms, source=True, destination=False, type="animCurve", connections=True, plugs=True
            )
            if transforms
            else None
        ) or []
        scales: Dict[str, float] = {}
        held: List[Tuple[str, List[str], float]] = []
        for curve in dict.fromkeys(source.split(".", 1)[0] for source in pairs[1::2]):
            floor = _STILL.get(cmds.nodeType(curve))
            driven = cmds.listConnections(f"{curve}.output", source=False, destination=True, plugs=True) or []
            if floor is None or any(d.rsplit(".", 1)[-1] not in self._TRS_PLUGS for d in driven):
                continue
            keys = oma.MFnAnimCurve(om.MGlobal.getSelectionListByName(curve).getDependNode(0))
            values = [keys.value(i) for i in range(keys.numKeys)]  # centimeters, radians, factor
            if not values:
                continue
            if cmds.nodeType(curve) == "animCurveTL":
                for plug in driven:
                    node = plug.split(".", 1)[0]
                    if node not in scales:
                        world = om.MGlobal.getSelectionListByName(node).getDagPath(0).exclusiveMatrix()
                        axes = (om.MVector(*(world.getElement(row, n) for n in range(3))) for row in range(3))
                        scales[node] = max(axis.length() for axis in axes) or 1.0
                floor /= max(scales[plug.split(".", 1)[0]] for plug in driven)
            if max(values) - min(values) <= floor:
                held.append((curve, driven, cmds.keyframe(curve, query=True, valueChange=True)[0]))
        for curve, driven, value in held:
            cmds.delete(curve)
            for plug in driven:
                cmds.setAttr(plug, value)
        if held:
            self.logger.info(f"Held {len(held)} channel(s) still that only the carrier's rounding moved.")
        return len(held)

    def _reduce_keys(self, imported: List[str], level: str) -> None:
        """Reduce the baked keys of *imported* at *level*, an
        ``AnimUtils.OPTIMIZE_LEVELS`` key; ``"extremes"`` within
        :attr:`KEY_REDUCTION_MAX_ERROR`, whatever the scene's units."""
        import maya.api.OpenMaya as om
        import maya.cmds as cmds

        from mayatk.anim_utils._anim_utils import AnimUtils

        options = AnimUtils.resolve_optimize_level(level)
        if options.get("value_tolerance", 0.0) >= 0:
            AnimUtils.optimize_keys(imported, quiet=True, recursive=False, **options)
            return
        shown = {  # a key's value is in the scene's units
            "animCurveTL": om.MDistance(1.0, om.MDistance.kCentimeters).asUnits(om.MDistance.uiUnit()),
            "animCurveTA": om.MAngle(1.0, om.MAngle.kRadians).asUnits(om.MAngle.uiUnit()),
        }
        curves = AnimUtils.objects_to_curves(imported)
        before = int(cmds.keyframe(curves, query=True, keyframeCount=True) or 0) if curves else 0
        for kind, error in self.KEY_REDUCTION_MAX_ERROR.items():
            of_kind = cmds.ls(curves, type=kind) if curves else []
            if of_kind:
                bound = error * shown.get(kind, 1.0)
                AnimUtils.reduce_to_extremes(
                    of_kind, value_tolerance=bound, max_error=bound, recursive=False, quiet=True
                )
        if before:
            after = int(cmds.keyframe(curves, query=True, keyframeCount=True) or 0)
            self.logger.info(f"Reduced baked keys: {before} -> {after} on {len(curves)} curve(s).")

    def _section_failed(self, what: str, error: BaseException) -> None:
        """Report a fidelity step's failure -- logged, never fatal.

        The ``on_error`` handed to :class:`~pythontk.ManifestPlan`, and the one
        place the wording lives, so a step reports the same way whether the plan
        ran it or :meth:`_best_effort` did.
        """
        self.logger.warning(f"{what} failed ({error}); skipped.")

    def _best_effort(self, what: str, step: Callable[[], Any]) -> Any:
        """Run a fidelity step whose failure must never cost the import (logged)."""
        try:
            return step()
        except Exception as e:  # noqa: BLE001 -- fidelity, never the import
            self._section_failed(what, e)
            return None

    @staticmethod
    def _step(
        relay: "ptk.ProgressRelay", stage: int, done: int, total: int, text: str
    ) -> None:
        """Report an in-process step into *relay*; a stop request raises between steps."""
        if relay.report(stage, done, total, text) is False:
            raise ptk.OperationCancelled(f"Import stopped before: {text}")

    # Manifest section carrying the source scene's time setup (see the Blender-side
    # templates' ``scene_settings`` and ``EnvUtils.SCENE_SETTINGS_KEYS``).
    SCENE_SECTION = ptk.HandoffManifest.SCENE
    # Manifest section carrying the source rig's logic (RigGraph, schema section
    # 15.3): the graph the Blender side extracted, its plan against THIS package's
    # capability, and the world-space samples the build is verified against.
    RIG_SECTION = ptk.HandoffManifest.RIG
    # Conversion-cache-only options: part of the payload's identity (a consumer
    # whose capability changed must not replay a payload planned without it),
    # never a ``render_script`` parameter -- the template gets the capability itself.
    _KEY_ONLY_OPTS = ("rig_capability",)

    def _rig_mode_opts(self, script_opts: Dict[str, Any], rig_mode: str) -> None:
        """Surface *rig_mode* into the cache key and the render context on BOTH
        routes. Under ``rig`` the consumer's capability joins the conversion
        identity too: the Blender side planned against it, so a builder that
        gains an op must not replay a payload planned without it."""
        if rig_mode not in ptk.RIG_MODES:
            raise ValueError(
                f"rig_mode must be one of {ptk.RIG_MODES}, not {rig_mode!r}"
            )
        script_opts["rig_mode"] = rig_mode
        if rig_mode == "rig":
            from pythontk import RigTransfer

            from mayatk.rig_utils.rig_graph_build import RigGraphBuilder

            script_opts["rig_capability"] = RigTransfer.capability_key(
                RigGraphBuilder.capability()
            )

    def _apply_rig_section(
        self,
        manifest: Mapping[str, Any],
        imported: List[str],
        is_usd: bool,
        frame_offset: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        """Build and verify the manifest's ``rig`` section (schema 15.3).

        The ORDER of operations, what counts as verified, which records survive
        and what the log says are one shared implementation
        (``pythontk.RigTransfer``); this side contributes only its builder, so
        the two importers cannot drift on what "transferred" means. Mirror of blendertk's.
        """
        from pythontk import RigTransfer

        from mayatk.rig_utils.rig_graph_build import RigGraphBuilder

        return RigTransfer.apply(
            manifest.get(self.RIG_SECTION),
            RigGraphBuilder(),
            imported,
            is_usd=is_usd,
            frame_offset=frame_offset,
            # What a graph that omits its own units was sampled in: Blender's
            # convention, because Blender is the producer on this leg.
            source_unit="m",
            source_up_axis="z",
            logger=self.logger,
        )

    def _apply_scene_data(
        self, manifest: Any, nodes: List[str], carrier: str = "fbx"
    ) -> "ptk.TransferContext":
        """Land the source scene's records from the manifest -- the ``shots``
        section and the generic ``records`` one -- in this scene
        (``DataNodes.receive_sections`` over ``pythontk.RecordTransfer``);
        return the crossing's context, whose notes name what arrived renamed,
        re-slotted or not at all.

        Mirror of blendertk's ``MayaSceneImport._apply_scene_data``. Neither
        carrier has a place for a shot or an emissive group's membership, so
        they cross as data. Names resolve against *nodes* only, through the
        importer's spelling for *carrier* (``FBXASC`` off an FBX, the sanitized
        prim off a USD), or Maya's clash rename of it where a node from before
        the import holds the name (``_landed_as``), so a pre-existing node of
        the same name is never claimed. Ledger claims land on the animCurves
        now driving those nodes, and only where a key sits. A scene that
        already has shots or groups keeps them and gains these beside them.
        Best-effort by contract: a bad record never costs the import.

        Parameters:
            manifest: The ``ptk.HandoffManifest``, or its payload's path.
            nodes: What the import created.
            carrier: ``"fbx"`` / ``"usd"`` -- how the manifest spells names.
        """
        import maya.cmds as cmds

        from mayatk.node_utils.data_nodes import DataNodes

        manifest = ptk.HandoffManifest.of(manifest)
        spell = self._carrier_spelling(carrier)
        by_leaf: Dict[str, List[str]] = {}
        for node in cmds.ls(nodes, long=True, type="transform") or []:
            leaf = node.rsplit("|", 1)[-1]
            by_leaf.setdefault(leaf, []).append(node)
            short = leaf.rsplit(":", 1)[-1]  # an import namespace never travels
            if short != leaf:
                by_leaf.setdefault(short, []).append(node)

        taken = self._taken_before(nodes)

        def resolve(want: str) -> Optional[str]:
            target = spell(want)
            hits = list(by_leaf.get(target) or [])
            if not hits:
                hits = [
                    node
                    for leaf, nodes_ in by_leaf.items()
                    if self._landed_as(leaf, target, taken)
                    for node in nodes_
                ]
            hits = list(dict.fromkeys(hits))
            return hits[0] if len(hits) == 1 else None

        def converted(node: str) -> bool:
            # Both exporters apply the Z-up -> Y-up crossing to root objects
            # only; a child keeps its parent-space channels (measured on both
            # routes -- see ``ptk.ShotTransfer.UP_AXIS_SWAP``).
            return not cmds.listRelatives(node, parent=True)

        payload = manifest.payload_path or ""
        ctx = DataNodes.receive_sections(
            manifest,
            resolve=resolve,
            source=os.path.basename(payload),
            converted=converted,
        )
        self.logger.info(
            "Landed the source scene's data"
            + (f" ({len(ctx.notes)} note(s) above)." if ctx.notes else ".")
        )
        return ctx

    @staticmethod
    def _landed_paths(nodes: List[str]) -> List[Tuple[Any, Tuple[str, ...]]]:
        """``(handle, path)`` for each transform among *nodes*: its DAG path as
        the importer landed it, each name's namespace dropped (the USD route's
        isolation namespace; an import namespace never travels), its handle
        (``CoreUtils.node_handles``) tracking it through the renames, merges and
        collapses the replay makes after."""
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils

        out = []
        for node in cmds.ls(nodes, long=True, type="transform") or []:
            handles = CoreUtils.node_handles([node])
            if handles:
                path = tuple(n.rsplit(":", 1)[-1] for n in node.split("|") if n)
                out.append((handles[0], path))
        return out

    @staticmethod
    def _orient_light(node: str, entry: Mapping[str, Any]) -> None:
        """Turn *node* so its -Z is the entry's ``aim`` and its X its ``right``
        (``ptk.LightTransfer``), from the sender's axes (``axis_up``) into this
        scene's, keeping its world position and scale, and its children where
        they stand (mirror of blendertk's ``_aim_light``): the carrier lost the
        light's rotation."""
        import maya.cmds as cmds

        def unit(v):
            length = math.sqrt(sum(c * c for c in v)) or 1.0
            return [c / length for c in v]

        up = str(entry.get(ptk.LightTransfer.AXIS_UP) or "Y").upper()
        here = cmds.upAxis(query=True, axis=True).upper()

        def axes(v):
            x, y, z = (float(c) for c in v)
            if up == "Z" and here == "Y":
                return [x, z, -y]
            if up == "Y" and here == "Z":
                return [x, -z, y]
            return [x, y, z]

        z = unit([-c for c in axes(entry[ptk.LightTransfer.AIM])])
        right = entry.get(ptk.LightTransfer.RIGHT)
        x = axes(right) if right else ([0.0, 1.0, 0.0] if abs(z[1]) < 0.9 else [1.0, 0.0, 0.0])
        if not right:  # any X square to the aim: a roll the entry does not state
            x = [x[1] * z[2] - x[2] * z[1], x[2] * z[0] - x[0] * z[2], x[0] * z[1] - x[1] * z[0]]
        dot = sum(a * b for a, b in zip(x, z))
        x = unit([a - dot * b for a, b in zip(x, z)])
        y = [z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0]]
        m = cmds.xform(node, query=True, matrix=True, worldSpace=True)
        sx, sy, sz = (math.sqrt(sum(v * v for v in m[i : i + 3])) for i in (0, 4, 8))
        children = [
            (child, cmds.xform(child, query=True, matrix=True, worldSpace=True))
            for child in cmds.listRelatives(node, children=True, type="transform", fullPath=True)
            or []
        ]
        cmds.xform(
            node,
            worldSpace=True,
            matrix=[c * sx for c in x] + [0.0]
            + [c * sy for c in y] + [0.0]
            + [c * sz for c in z] + [0.0]
            + list(m[12:15]) + [1.0],
        )
        for child, world in children:
            cmds.xform(child, worldSpace=True, matrix=world)

    def _land_unread_lights(
        self,
        usd_path: str,
        manifest: Any,
        landed: List[Tuple[Any, Tuple[str, ...]]],
        namespace: str = "",
    ) -> List[str]:
        """A transform for each light the manifest states whose prim is in the
        layer at *usd_path* but landed as no node; return them (long names).

        mayaUsd 0.30 reads no ``DiskLight`` or ``DomeLight`` prim, not even its
        transform (measured 2026-12-05, with or without MtoA), so the build
        (:meth:`_apply_lights`) met no node for the statement. The build makes
        the carrier's node the light whatever the importer made of it, nothing
        included: each such prim gets a transform of its name, in *namespace*
        (the import's isolation namespace), under the node its parent prim
        landed as (a prim whose parent did not land is left to the build's
        notice), at the prim's local transform in the layer's own numbers, as
        mayaUsd reads every other prim (``conform`` off), and hidden where the
        prim is. A prim whose transform moves is placed at its default time,
        and said."""
        import maya.api.OpenMaya as om
        import maya.cmds as cmds
        from pxr import Usd, UsdGeom

        from mayatk.core_utils._core_utils import CoreUtils

        transfer = ptk.LightTransfer
        entries, _notices = transfer.read(manifest)
        if not entries:
            return []
        spell = self._carrier_spelling("usd")
        nodes = CoreUtils.resolve_handles([h for h, _ in landed], drop_dead=False)
        at = {path: node for node, (_h, path) in zip(nodes, landed) if node}
        stage = None
        made: List[str] = []
        for entry in entries:
            path = tuple(spell(str(name)) for name in entry[transfer.PATH])
            if path in at:
                continue
            if stage is None:
                stage = Usd.Stage.Open(str(usd_path))
            prim = stage.GetPrimAtPath("/" + "/".join(path))
            parent = at.get(path[:-1]) if len(path) > 1 else None
            if not (prim and prim.IsA(UsdGeom.Xformable)) or (len(path) > 1 and not parent):
                continue
            name = f"{namespace}:{path[-1]}" if namespace else path[-1]
            node = cmds.createNode(
                "transform", name=name, skipSelect=True, **({"parent": parent} if parent else {})
            )
            node = cmds.ls(node, long=True)[0]
            xformable = UsdGeom.Xformable(prim)
            local = xformable.GetLocalTransformation(Usd.TimeCode.Default())
            om.MFnTransform(om.MSelectionList().add(node).getDagPath(0)).setTransformation(
                om.MTransformationMatrix(om.MMatrix([local[r][c] for r in range(4) for c in range(4)]))
            )
            if UsdGeom.Imageable(prim).ComputeVisibility() == UsdGeom.Tokens.invisible:
                cmds.setAttr(node + ".visibility", False)
            if xformable.TransformMightBeTimeVarying():
                self.logger.warning(
                    f"The light {transfer.spelled(path)} was placed where it starts; "
                    "its motion did not cross (mayaUsd reads nothing of its prim)."
                )
            at[path] = node
            made.append(node)
        if made:
            self.logger.info(
                f"{len(made)} light prim(s) mayaUsd reads as nothing landed for the build."
            )
        return made

    def _apply_lights(
        self,
        manifest: Any,
        landed: List[Tuple[Any, Tuple[str, ...]]],
        carrier: str = "fbx",
    ) -> int:
        """Make each node the manifest's ``lights`` section names the light its
        statement states (``LightStatements.build``); return how many statements
        met their node (what was not built of them is in the notices).

        Mirror of blendertk's lights build. Each entry's path, spelled by the
        sender as its exporter writes the carrier, is spelled again as this
        importer lands it (:meth:`_carrier_spelling`), and met with the
        transform that landed on it (*landed*, :meth:`_landed_paths`; a name
        Maya renamed on a clash with a node from before the import reads as the
        name it took, ``_landed_as``) through ``ptk.LightTransfer.match``. So
        each light is built once, keyed by its path, on both routes, whatever
        the importer made of it; where the carrier lost its rotation the entry's
        aim turns it first. A ``hidden`` entry is built hidden, as blendertk's
        build hides the light object: its light shape, so the node's children
        stay as they are. Every notice is logged by name: a statement whose
        node did not arrive, a light the importer made that no statement
        claims, a light Maya cannot build.

        Parameters:
            manifest: The ``ptk.HandoffManifest``.
            landed: ``(handle, path)`` for each transform the import landed.
            carrier: ``"fbx"`` / ``"usd"`` -- how this importer spells names.
        """
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.light_utils._light_utils import LightUtils
        from mayatk.light_utils.light_statements import LightStatements

        transfer = ptk.LightTransfer
        entries, notices = transfer.read(manifest)
        spell = self._carrier_spelling(carrier)
        entries = [
            dict(e, **{transfer.PATH: [spell(str(n)) for n in e[transfer.PATH]]})
            for e in entries
        ]
        nodes = CoreUtils.resolve_handles([h for h, _ in landed], drop_dead=False)
        live = [n for n in nodes if n]
        wanted = {name for e in entries for name in e[transfer.PATH]}
        taken = self._taken_before(live)

        def as_sent(name: str) -> str:
            if name in wanted:
                return name
            hits = [w for w in wanted if self._landed_as(name, w, taken)]
            return hits[0] if len(hits) == 1 else name

        arrived = {
            node: [as_sent(name) for name in path]
            for node, (_h, path) in zip(nodes, landed)
            if node
        }
        lit = set(LightUtils.all_lights())
        lights = [
            node
            for node in arrived
            if lit.intersection(
                cmds.listRelatives(node, shapes=True, fullPath=True) or []
            )
        ]
        match = transfer.match(entries, arrived, lights)
        notices += match.notices
        hidden = []
        for node, entry in match.pairs:
            if entry.get(transfer.AIM):
                self._orient_light(node, entry)
            built, said = LightStatements.build(node, entry[transfer.LIGHT])
            notices += said
            if entry.get(transfer.HIDDEN):
                hidden.append(built)
        if hidden:
            lit = set(LightUtils.all_lights())  # a build that refused made none
            for shape in lit.intersection(
                cmds.listRelatives(hidden, shapes=True, fullPath=True) or []
            ):
                cmds.setAttr(f"{shape}.visibility", False)
        for notice in notices:
            self.logger.warning(notice)
        self.logger.info(
            f"Lights: {len(match.pairs)} of {len(entries)} statement(s) met their node."
        )
        return len(match.pairs)

    def _apply_shots_manifest(
        self, manifest: Any, nodes: List[str], carrier: str = "fbx"
    ) -> int:
        """:meth:`_apply_scene_data` for a caller that predates it -- blendertk's
        ``import`` / ``_save_scene`` templates of an earlier release call this
        name across the package boundary.  Returns the shots the store holds
        afterwards, ``0`` when the manifest carries no scene data."""
        manifest = ptk.HandoffManifest.of(manifest)
        if not (manifest.carries(manifest.SHOTS) or manifest.carries(manifest.RECORDS)):
            return 0
        self._apply_scene_data(manifest, nodes, carrier=carrier)
        from mayatk.anim_utils.shots._shots import ShotStore

        return len(ShotStore.active().shots)

    def _apply_scene_manifest(
        self, manifest: Any = None, intermediate: Optional[str] = None
    ) -> Dict[str, Any]:
        """Adopt the source scene's time setup: the manifest's ``scene`` section,
        else what *intermediate* itself carries (a USD stage's
        ``timeCodesPerSecond`` + authored time-code range through the ``pxr``
        bindings mayaUsd ships; an FBX's ``GlobalSettings`` has no Python reader
        here, so a manifest-less ``.fbx`` keeps the importer's result). Applied
        through ``EnvUtils.apply_scene_settings``; returns the record applied
        (``{}`` when nothing was found). Mirror of blendertk's (which measured
        the loss: a pulled scene arrived on the host's default clock — Maya's
        FBX importer never touches the time unit or the ranges, mayaUsd only
        the ranges). Best-effort by contract — a bad record never costs the
        import. No frame shift: Blender's exporters write frame N at time N.
        """
        section = ptk.HandoffManifest.of(manifest).get(self.SCENE_SECTION)
        settings: Dict[str, Any] = dict(section) if isinstance(section, dict) else {}
        if (
            not settings
            and intermediate
            and os.path.isfile(intermediate)
            and os.path.splitext(intermediate)[1].lower() in USD_EXTENSIONS
        ):
            try:
                from pxr import Usd

                stage = Usd.Stage.Open(intermediate)
                if stage is not None:
                    if stage.HasAuthoredMetadata("timeCodesPerSecond"):
                        settings["fps"] = float(stage.GetTimeCodesPerSecond())
                    if stage.HasAuthoredTimeCodeRange():
                        settings["anim_start"] = stage.GetStartTimeCode()
                        settings["anim_end"] = stage.GetEndTimeCode()
            except Exception as e:  # noqa: BLE001 — a record, never a failed import
                self.logger.warning(
                    f"Could not read scene settings from {intermediate}: {e}"
                )
        if not settings:
            return {}
        try:
            from mayatk.env_utils._env_utils import EnvUtils

            applied = EnvUtils.apply_scene_settings(settings)
        except Exception as e:  # noqa: BLE001
            self.logger.warning(f"Scene settings not applied ({e}); skipped.")
            return {}
        self.logger.info(
            "Adopted scene settings: "
            + ", ".join(f"{k}={settings[k]}" for k in applied if k in settings)
        )
        return settings

    # ------------------------------------------------------------------ bake (FBX -> .ma)
    @property
    def mayapy_path(self) -> Optional[str]:
        """The headless ``mayapy`` used for the bake — this host's own interpreter.

        Unlike :attr:`blender_path` (a foreign app, discovered through an ``AppSpec``),
        the bake runs the SAME Maya the panel runs in, so the interpreter ships beside
        the running binary: ``sys.executable``'s ``bin`` dir, else ``MAYA_LOCATION/bin``.
        """
        if not self._mayapy_path:
            candidates = []
            if sys.executable:
                candidates.append(os.path.dirname(sys.executable))
            location = os.environ.get("MAYA_LOCATION")
            if location:
                candidates.append(os.path.join(location, "bin"))
            name = "mayapy.exe" if os.name == "nt" else "mayapy"
            for directory in candidates:
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    self._mayapy_path = candidate
                    break
            else:
                self._mayapy_path = shutil.which("mayapy")
        return self._mayapy_path

    @mayapy_path.setter
    def mayapy_path(self, value: Optional[str]) -> None:
        self._mayapy_path = value

    def require_mayapy(self) -> str:
        """Return :attr:`mayapy_path` or raise an error naming what's missing."""
        mayapy = self.mayapy_path
        if not mayapy:
            raise FileNotFoundError(
                "No mayapy interpreter found for the bake (not beside sys.executable, "
                "not under MAYA_LOCATION/bin, not on PATH). Set "
                "BlenderSceneImport.mayapy_path."
            )
        return mayapy

    def render_bake_script(
        self,
        src_path: str,
        out_path: str,
        info: Optional[Mapping[str, str]] = None,
        media_home: Optional[str] = None,
        project: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = None,
    ) -> str:
        """Render the Maya-side intermediate->.ma bake script (exposed for
        tests/preview). *src_path* may be a USD or FBX intermediate -- the template
        dispatches on extension. *info* is written into the bake as ``fileInfo``
        (:data:`BAKE_INFO_SOURCE` / :data:`BAKE_INFO_KEY`); *media_home* is where
        the bake's textures that live in temp are copied (``import_payload``);
        *project* is the host project the child opens before it imports, so
        what it resolves from "the scene's project" lands there, never in the
        user's default Maya project; *reduce_keys* as :meth:`bake_scene`, resolved
        to its level's name here."""
        from mayatk.anim_utils._anim_utils import AnimUtils

        return ptk.ScriptTemplate.render_template(
            _BAKE_TEMPLATE,
            {
                # child_path: forward slashes, and the 8.3 form of any folder the
                # ANSI code page cannot hold -- mayapy opens files through it.
                "SRC_FILE": ptk.ScriptTemplate.child_path(src_path),
                "OUT_MA": ptk.ScriptTemplate.child_path(out_path),
                "BAKE_INFO": repr(dict(info or {})),
                "MEDIA_HOME": (
                    ptk.ScriptTemplate.child_path(media_home) if media_home else ""
                ),
                "PROJECT": ptk.ScriptTemplate.child_path(project) if project else "",
                "REDUCE_KEYS": repr(AnimUtils.normalize_optimize_level(reduce_keys)),
                "HAS_MANIFEST": repr(ptk.HandoffManifest.read(src_path).present),
                # The child is the same Maya build, so the parent's importable set
                # is valid there -- this is what makes the shared manifest replay
                # (mayatk in the child) reliable rather than best-effort.
                #
                # Minus the parent's OWN interpreter directories: that assumption
                # holds only while the parent IS this app, and driven from a
                # workspace venv the parent's stdlib would land AHEAD of the
                # child's (measured: a bake dying on `ModuleNotFoundError:
                # _sha512`). Dropping them is inert in production -- the child has
                # its own copies -- so one call serves both cases.
                # Roots FIRST, then the rest of the parent's set: the parent may
                # only be able to import mayatk through its own site-packages
                # (an editable install contributing to a namespace package), which
                # the filter below drops -- so the roots are named explicitly.
                "EXTRA_SYS_PATH": repr(
                    ptk.HandoffBridge.import_roots("mayatk", "pythontk")
                    + ptk.HandoffBridge.child_sys_path()
                ),
            },
        )

    def bake(
        self,
        src_path: str,
        out_path: str,
        *,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[Optional[str]], Optional[bool]]] = None,
        info: Optional[Mapping[str, str]] = None,
        media_home: Optional[str] = None,
        project: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = None,
    ) -> Any:
        """Bake the USD/FBX intermediate *src_path* into the .ma at *out_path* in a
        fresh ``mayapy`` (blocking; *on_output* as :meth:`convert`; *info* /
        *media_home* / *project* / *reduce_keys* as :meth:`render_bake_script`)."""
        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        if not os.path.isfile(src):
            raise FileNotFoundError(f"Bake source not found: {src}")
        mayapy = self.require_mayapy()
        self.logger.info(f"Baking {os.path.basename(src)} to .ma via {mayapy} ...")
        env = dict(os.environ)
        env.update(_FAST_MAYA_ENV)
        result = self._run_bake_script(
            mayapy,
            self.render_bake_script(
                src,
                out_path,
                info=info,
                media_home=media_home,
                project=project,
                reduce_keys=reduce_keys,
            ),
            artifact=out_path,
            timeout=timeout,
            env=env,
            on_output=on_output,
        )
        self.logger.info(
            f"Baked to .ma in {result.duration:.1f}s "
            f"({os.path.getsize(result.artifact) // 1024} KB)."
        )
        return result

    # Seam for tests (stub the mayapy run without patching pythontk internals).
    @staticmethod
    def _run_bake_script(
        app_exe, script_text, *, artifact, timeout, env=None, on_output=None
    ):
        return ptk.ScriptRunner.run_script_to_artifact(
            app_exe,
            script_text,
            artifact=artifact,
            timeout=timeout,
            env=env,
            on_output=on_output,
        )

    def bake_scene(
        self,
        src_path: str,
        *,
        via: str = "fbx",
        use_cache: bool = True,
        timeout: Optional[float] = None,
        progress: Optional[Callable[..., Optional[bool]]] = None,
        rig_mode: str = "auto",
        project: Optional[str] = None,
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
        **script_opts: Any,
    ) -> str:
        """Bake *src_path* to a ``.ma`` in the project's bake cache and return its
        path — the reference path.

        Maya references FBX natively, so this is not a capability gap the way the
        Blender side's is; it is deliberate **symmetry**. Both panels reference a cached
        *native* scene, so the referenced-file surface (edits, namespaces, reload,
        relocate, display overrides) behaves identically no matter which DCC the row came
        from. A ``.blend`` is converted to an FBX (default) or USD intermediate in a
        headless Blender (the cached intermediate :meth:`import_scene` already uses),
        then baked to a ``.ma`` in a headless ``mayapy``; an ``.fbx`` source skips
        straight to the bake.

        The bake is a permanent project file -- a saved scene references it -- in
        the host scene's project (:meth:`bake_dir`: ``<project>/cache/bridge/``),
        never age-swept. ONE slot per source (:meth:`bake_slot`), so a re-bake
        replaces the old file instead of leaving it behind; the bake records
        which source it holds and that source's content key inside itself
        (``fileInfo``, :meth:`bake_info`), which is how a current bake is told
        from a stale one without a conversion. The key is the source's identity
        (its size + mtime, a sidecar manifest's beside an FBX), the options that shape
        the bake and :data:`_BAKE_FORMAT` -- not the engine's files, so an
        upgrade that changes nothing about bakes keeps them.

        Parameters:
            src_path: A ``.blend`` / ``.fbx`` file.
            via: Conversion intermediate for ``.blend`` sources — ``"fbx"`` (default:
                format-native instancing + classic model / manifest replay) or
                ``"usd"`` (native materials / animation, instancing replayed
                guaranteed-or-fail from the conversion's required manifest; see
                :meth:`import_scene`).
            use_cache: Reuse the project's bake of the identical source version
                (and the conversion of it); ``False`` bakes again into the slot.
            timeout: Max seconds for EACH headless stage; unset by default (see
                :meth:`convert`).
            progress: ``progress(current, total, message) -> bool`` over both stages
                (see :meth:`import_scene`); ``False`` kills the running child and
                raises :class:`pythontk.OperationCancelled`.
            rig_mode: How a ``.blend`` source's rig logic travels (see
                :meth:`import_scene`); inert for an ``.fbx`` source.
            project: The project root whose bake cache holds it; default the
                open scene's (``DataNodes.scene_project_root``: an unsaved scene's
                is the active project).
            reduce_keys: How the bake's per-frame keys are reduced before the save
                (see :meth:`import_scene`).
            **script_opts: Blender-side conversion knobs (``embed_textures`` /
                ``include_animation``); inert for an ``.fbx`` source.

        Returns:
            str: Path to the bake — pass it to ``cmds.file(reference=True)``.

        Raises:
            RuntimeError: No project resolves (nothing is written to temp instead).
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        ext = os.path.splitext(src)[1].lower()
        if ext not in BAKE_SOURCE_EXTENSIONS:
            raise ValueError(
                f"Unsupported bake source: {src} (expected {BAKE_SOURCE_EXTENSIONS})"
            )
        if not os.path.isfile(src):
            raise FileNotFoundError(f"Scene not found: {src}")

        self._rig_mode_opts(script_opts, rig_mode)
        root = self._bake_project(project)
        bakes = self._bakes()
        level = AnimUtils.normalize_optimize_level(reduce_keys)
        key = self._bake_key(src, via, script_opts, level)
        stages = 1 if ext == ".fbx" else 2
        relay = ptk.ProgressRelay(progress, stages=stages)
        if use_cache:
            current = bakes.current(src, root, key)
            if current is not None:
                relay.report(stages - 1, 1, 1, "Maya: reused the project's bake")
                self.logger.info(f"Reused the bake of {src_path}: {current}")
                return ptk.AppLauncher.ansi_safe_path(current)

        if ext == ".fbx":
            inter_path, conversion = src, None
        else:
            conversion = self._cached_conversion(
                src,
                via=via,
                use_cache=use_cache,
                timeout=timeout,
                script_opts=script_opts,
                on_output=relay.reader(0, "Blender"),
            )
            inter_path = conversion.path
            relay.report(
                0,
                1,
                1,
                "Blender: "
                + ("reused the cached conversion" if conversion.hit else "converted"),
            )
        if (
            conversion is not None
            and via == "usd"
            and not ptk.HandoffManifest.read(inter_path).present
        ):
            # The conversion always writes it; without it the bake could
            # silently cache a flattened .ma (see the bake template's
            # apply_instances).
            raise RuntimeError(
                f"The USD conversion carries no manifest: {inter_path}. "
                "Refusing to bake (a flat bake could silently lose "
                "instancing); clear the conversion cache or bake via FBX."
            )

        # Produced into scratch under the temp root and only then moved into the
        # slot (a killed bake never leaves a partial slot), carrying the record
        # of the source it holds (BakeCache.write).
        try:
            slot = bakes.write(
                src,
                root,
                lambda out, info: self.bake(
                    inter_path,
                    out,
                    timeout=timeout,
                    on_output=relay.reader(stages - 1, "Maya"),
                    info=info,
                    media_home=self._media_home(src, root),
                    project=root,
                    reduce_keys=level,
                ),
                key=key,
            )
        finally:
            # The intermediate scratch is consumed once the bake has read it.
            if conversion is not None and conversion.scratch is not None:
                conversion.scratch.cleanup()
        relay.report(stages - 1, 1, 1, "Maya: baked")
        self.logger.info(f"Baked {src_path} -> {slot}")
        # The host references this file through Maya, which opens files through the
        # ANSI code page: a project path it cannot hold loads nothing. Its 8.3 form,
        # where that differs.
        return ptk.AppLauncher.ansi_safe_path(slot)

    @staticmethod
    def _bake_project(project: Optional[str] = None) -> str:
        """The project root a bake belongs to: *project*, else the open scene's.

        Raises:
            RuntimeError: Neither resolves -- a bake a saved scene references
                must not be written to temp.
        """
        if not project:
            from mayatk.node_utils.data_nodes import DataNodes

            project = DataNodes.scene_project_root()
        if not project or not os.path.isdir(project):
            raise RuntimeError(
                "No project to keep the bake in: save the scene or set a project "
                "first (a referenced bake is a project file, never a temp one)."
            )
        return os.path.abspath(project)

    @classmethod
    def bake_dir(
        cls, project: Optional[str] = None, create: bool = False
    ) -> Optional[str]:
        """Where the bakes of *project* (default: the open scene's) live: its
        ``bridgeCache`` rule, else ``<project>/cache/bridge`` -- shared with
        blendertk's bakes. ``None`` when no project resolves.

        Parameters:
            project: The project root.
            create: Create the folder.

        Returns:
            The folder (absolute), or ``None``.
        """
        if not project:
            from mayatk.node_utils.data_nodes import DataNodes

            project = DataNodes.scene_project_root()
        if not project:
            return None
        return cls._bakes().cache_dir(project, create=create)

    @classmethod
    def _bakes(cls) -> "ptk.BakeCache":
        """The project bake store (``ptk.BakeCache``: one never-aged slot per
        source), its record read from a bake's ``fileInfo`` (:meth:`bake_info`)."""
        return ptk.BakeCache(
            _BAKE_STORE,
            ".ma",
            read_info=cls.bake_info,
            source_field=BAKE_INFO_SOURCE,
            key_field=BAKE_INFO_KEY,
            kind=BAKE_CACHE_KIND,
            legacy_suffix=BAKE_SOURCE_SUFFIX,
        )

    @staticmethod
    def _bake_key(
        src: str, via: str = "fbx", script_opts: Mapping = (), reduce_keys: Optional[str] = REDUCE_KEYS_DEFAULT
    ) -> str:
        """The content key of a bake of *src* as it is now: :data:`_BAKE_FORMAT`,
        the source's size + mtime (and, for an ``.fbx``, a sidecar manifest's:
        a payload can land before its sidecar on a synced drive), the options
        that shape a ``.blend``'s conversion and the level its keys are reduced
        at. No path: a moved project keeps it
        (``ptk.BakeCache.source_key``)."""
        fbx = os.path.splitext(src)[1].lower() == ".fbx"
        opts = () if fbx else (via, sorted(dict(script_opts).items()))
        companions = [ptk.HandoffManifest.path_for(src)] if fbx else []
        return ptk.BakeCache.source_key(src, _BAKE_FORMAT, opts, reduce_keys, companions=companions)

    @classmethod
    def _media_home(cls, src: str, project: str) -> str:
        """Where the textures an import or bake of *src* would read from temp go:
        the project's texture folder, ``<sourceimages>/<source stem>/``
        (``FbxUtils._source_media_dir``, the one convention for a source's
        media)."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        return FbxUtils._source_media_dir(src, project)

    @classmethod
    def bake_slot(cls, src_path: str, project: Optional[str] = None) -> Optional[str]:
        """Where *project*'s (default: the open scene's) bake of *src_path* lives
        -- there or not; ``None`` without a project. One per source: every
        version of it is baked into this one file."""
        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        try:
            root = cls._bake_project(project)
        except RuntimeError:
            return None
        return cls._bakes().slot(src, root)

    @classmethod
    def _current_bake(
        cls,
        src_path: str,
        project: Optional[str] = None,
        via: str = "fbx",
        reduce_keys: Union[bool, str, None] = REDUCE_KEYS_DEFAULT,
        **script_opts: Any,
    ) -> Optional[str]:
        """The project's bake of *src_path* when it holds the source as it is NOW
        (what :meth:`bake_scene` would reuse), else None. A reference reading any
        other version reads an old file, or one an older bake format made."""
        src = os.path.abspath(os.path.expanduser(os.path.expandvars(str(src_path))))
        if not os.path.isfile(src):
            return None
        try:
            root = cls._bake_project(project)
        except RuntimeError:
            return None
        from mayatk.anim_utils._anim_utils import AnimUtils

        level = AnimUtils.normalize_optimize_level(reduce_keys)
        return cls._bakes().current(src, root, cls._bake_key(src, via, script_opts, level))

    # The .ma header line a fileInfo record is written as (MEL-escaped strings).
    _FILE_INFO_LINE = re.compile(
        r'^fileInfo\s+"((?:[^"\\]|\\.)*)"\s+"((?:[^"\\]|\\.)*)"\s*;'
    )

    @classmethod
    def bake_info(cls, baked_path: str) -> Dict[str, str]:
        """The ``fileInfo`` records of the ``.ma`` at *baked_path*, read from its
        header without opening it (``{}`` when unreadable or not a ``.ma``).

        A bake carries :data:`BAKE_INFO_SOURCE` and :data:`BAKE_INFO_KEY`. The
        records sit above the first ``createNode``, so only the header is read
        (bounded: a header is a few hundred lines). Values are decoded in the
        file's own codeset (its ``//Codeset:`` line: a Maya on a cp1252 locale
        writes cp1252), UTF-8 when it names none.
        """
        found: Dict[str, str] = {}
        if os.path.splitext(str(baked_path))[1].lower() != ".ma":
            return found
        try:
            # latin-1: every byte is one character, so a line reads whatever
            # its codeset, and encodes back to the bytes it was.
            with open(baked_path, "r", encoding="latin-1", newline="") as fh:
                lines = []
                for count, line in enumerate(fh):
                    if line.startswith("createNode") or count > 20000:
                        break
                    lines.append(line)
            codec = cls._ma_codec(lines)
            for line in lines:
                match = cls._FILE_INFO_LINE.match(line)
                if match:
                    key, value = (
                        cls._mel_unescape(
                            group.encode("latin-1").decode(codec, "replace")
                        )
                        for group in match.groups()
                    )
                    found[key] = value
        except (OSError, ValueError):
            return {}
        return found

    @staticmethod
    def _ma_codec(header: List[str]) -> str:
        """The Python codec of a ``.ma`` header's ``//Codeset:`` line (``1252``
        -> ``cp1252``), ``utf-8`` when it names none Python knows."""
        import codecs

        for line in header:
            if line.startswith("//Codeset:"):
                name = line.split(":", 1)[1].strip()
                name = f"cp{name}" if name.isdigit() else name
                try:
                    return codecs.lookup(name).name
                except LookupError:
                    break
        return "utf-8"

    @staticmethod
    def _mel_unescape(text: str) -> str:
        """A MEL string literal's body as the string it spells."""
        escapes = {"n": "\n", "t": "\t"}
        return re.sub(r"\\(.)", lambda m: escapes.get(m.group(1), m.group(1)), text)

    @classmethod
    def bake_source(cls, baked_path: str) -> Optional[str]:
        """The foreign scene *baked_path* was baked from, or None if it is not a bake.

        The inverse of :meth:`bake_scene` — lets a browser map a reference back to the
        source row the user actually sees. Read from the bake's own ``fileInfo``
        (:meth:`bake_info`); a bake made before 2026-10-13 from its
        ``.source.json`` sidecar (:data:`BAKE_SOURCE_SUFFIX`).
        """
        # Only a file named as a bake is read: a refresh asks this of every
        # reference, and a native scene's header is not a bake's.
        return cls._bakes().source_of(baked_path)

    @classmethod
    def stamp_bake_info(cls, baked_path: str, info: Mapping[str, str]) -> None:
        """Write *info* into the ``.ma`` *baked_path*'s header as ``fileInfo``
        records, replacing the same keys -- for a bake that was made without
        them (a temp bake re-homed into the project: :meth:`rehome_bake`).

        Byte-preserving: every other line keeps its bytes and line ending, and
        the records are written in the file's codeset (:meth:`_ma_codec`).

        Raises:
            OSError: The file could not be rewritten (it is left as it was).
            ValueError: A value the file's codeset cannot spell.
        """
        lines = cls._read_ma_lines(baked_path)
        codec = cls._ma_codec(lines)
        newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
        stamped = [
            cls._ma_text(
                'fileInfo "{}" "{}";'.format(
                    k.replace("\\", "\\\\").replace('"', '\\"'),
                    str(v).replace("\\", "\\\\").replace('"', '\\"'),
                )
                + newline,
                codec,
            )
            for k, v in info.items()
        ]
        out, inserted = [], False
        for line in lines:
            match = None if inserted else cls._FILE_INFO_LINE.match(line)
            if match and cls._mel_unescape(match.group(1)) in info:
                continue
            if not inserted and line.startswith("createNode"):
                out.extend(stamped)
                inserted = True
            out.append(line)
        if not inserted:
            out.extend(stamped)
        cls._write_ma_lines(baked_path, out)

    @staticmethod
    def _read_ma_lines(path: str) -> List[str]:
        """The ``.ma`` at *path* as lines, one character per byte (latin-1),
        each with its own line ending: what :meth:`_write_ma_lines` writes back
        byte for byte."""
        with open(path, "r", encoding="latin-1", newline="") as fh:
            return fh.readlines()

    @staticmethod
    def _write_ma_lines(path: str, lines: List[str]) -> None:
        """Write :meth:`_read_ma_lines`' *lines* back to *path*, atomically."""
        data = "".join(lines).encode("latin-1")

        def write(part: str) -> None:
            with open(part, "wb") as fh:
                fh.write(data)

        ptk.FileUtils.atomic_write(path, write)

    @staticmethod
    def _ma_text(text: str, codec: str) -> str:
        """*text* as :meth:`_read_ma_lines` holds a line of a file in *codec*."""
        return text.encode(codec).decode("latin-1")

    #: A file node's texture path in a ``.ma`` (``setAttr ".ftn" -type "string" "..."``).
    _FILE_TEXTURE_LINE = re.compile(
        r'^(\s*setAttr\s+"\.(?:ftn|fileTextureName)"\s+-type\s+"string"\s+")'
        r'((?:[^"\\]|\\.)*)("\s*;.*)$',
        re.S,
    )

    @classmethod
    def _rehome_ma_media(cls, baked_path: str, media_home: str, project: str) -> int:
        """Copy every texture the ``.ma`` *baked_path*'s file nodes name in temp
        into *media_home* and rewrite those lines to name the copy -- what
        :meth:`_rehome_temp_media` does to a live import, for a bake on disk.
        A texture already in *project*, or gone, is left as it is. Returns how
        many lines changed."""
        lines = cls._read_ma_lines(baked_path)
        codec = cls._ma_codec(lines)
        copied: Dict[str, str] = {}
        changed = 0
        for index, line in enumerate(lines):
            match = cls._FILE_TEXTURE_LINE.match(line)
            if not match:
                continue
            path = cls._mel_unescape(match.group(2).encode("latin-1").decode(codec))
            if not (path and os.path.isfile(path) and ptk.TempArtifacts.contains(path)):
                continue
            if ptk.FileUtils.is_under(path, project):
                continue
            key = os.path.normcase(os.path.realpath(path))
            target = copied.get(key)
            if target is None:
                os.makedirs(media_home, exist_ok=True)
                stem, ext = os.path.splitext(os.path.basename(path))
                target = os.path.join(media_home, stem + ext)
                if os.path.isfile(target) and not ptk.FileUtils.has_same_content(
                    path, target
                ):
                    target = ptk.FileUtils.unique_path(
                        media_home, stem, ext, claims=os.listdir(media_home)
                    )
                if not os.path.isfile(target):
                    shutil.copy2(path, target)
                copied[key] = target
            # Maya's own spelling: forward slashes, a quote MEL-escaped.
            spelled = target.replace("\\", "/").replace('"', '\\"')
            lines[index] = (
                match.group(1) + cls._ma_text(spelled, codec) + match.group(3)
            )
            changed += 1
        if changed:
            cls._write_ma_lines(baked_path, lines)
        return changed

    def rehome_bake(
        self, baked_path: str, project: Optional[str] = None
    ) -> Optional[str]:
        """The project bake standing in for the bake *baked_path* that lives in
        temp (a bake made before 2026-10-13), or None when it has no source.

        The project's slot for its source when that already holds a bake, else
        a copy of *baked_path* moved into the slot with its source recorded
        (no key: the next bake of the source replaces it), every texture its
        file nodes name in temp -- which the age sweep deletes -- copied to the
        source's media folder (:meth:`_media_home`) and named there
        (:meth:`_rehome_ma_media`). The caller repoints its reference there
        (:meth:`ReferenceManager.follow_bake_sources`).
        """
        source = self.bake_source(baked_path)
        if not source or not os.path.isfile(baked_path):
            return None
        root = self._bake_project(project)

        def _copy(baked: str, out: str, info: Dict[str, str]) -> None:
            shutil.copyfile(baked, out)
            self._rehome_ma_media(out, self._media_home(source, root), root)
            self.stamp_bake_info(out, info)

        return self._bakes().rehome(baked_path, root, _copy)

    #: Scene types whose bytes can name a bake (the purge's scan).
    _SCENE_SCAN_EXTENSIONS = (".ma", ".mb")

    def purge_unused_bakes(
        self, project: Optional[str] = None, dry_run: bool = False
    ) -> List[str]:
        """Remove the bakes in *project*'s bake cache that no scene references.

        A bake is a project file a saved scene reads, so nothing ages it out;
        a source dropped from every scene leaves its bake behind until this
        runs. Every Maya scene in the project is scanned TEXTUALLY for the bake
        file names (a ``.ma``'s header, an ``.mb``'s bytes -- no scene is
        opened), and so is the open scene's live reference list; a bake any of
        them names stays, with anything named for it. A scene that cannot be
        scanned stops the purge (``ptk.BakeCache.purge``). Only *project*'s
        own scenes are scanned: a scene in an unmarked folder outside it that
        references one of its bakes is not seen (no panel runs the purge; a
        caller scripting it across such folders checks them first).

        Parameters:
            project: The project root (default: the open scene's).
            dry_run: Report what would go without removing it.

        Returns:
            The paths removed (or that would be).
        """
        root = self._bake_project(project)
        try:
            import maya.cmds as cmds

            live = cmds.file(q=True, reference=True) or []
        except (ImportError, AttributeError):
            # No Maya here (headless tooling), or mayapy before initialize: no
            # open scene. Any other failure stops the purge: a scene not saved
            # since an import names its bake nowhere on disk, so an unread one
            # would purge a bake it still references.
            live = []
        return self._bakes().purge(
            root, self._SCENE_SCAN_EXTENSIONS, live=live, dry_run=dry_run
        )

    # ------------------------------------------------------------------ Maya side
    @staticmethod
    def _transforms(nodes: List[str]) -> List[str]:
        """The transform subset of *nodes* (behavior parity: blendertk's
        ``import_scene`` returns Blender objects, i.e. transform-level items)."""
        import maya.cmds as cmds

        return cmds.ls(nodes, type="transform") or []

    def _merge_import_namespace(
        self, ns: str, new_nodes: List[str], all_nodes: bool = False
    ) -> List[str]:
        """Dissolve the USD import's isolation namespace *ns* into the root and
        return the surviving transform paths (every surviving node, shading
        engines included, with *all_nodes* -- what a material replay needs).

        The merge renames on clash (Maya appends a numeric suffix), which is
        safe HERE -- after the instance replay -- because sharing and shading
        travel with the nodes, not their names. ``CoreUtils.node_handles`` tracks
        the renames; string paths captured before the merge would go stale.
        """
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils

        handles = CoreUtils.node_handles(
            new_nodes if all_nodes else self._transforms(new_nodes)
        )
        # Absolute: cmds.namespace resolves a bare name against the CURRENT
        # namespace, so a session pointing anywhere but root skips the merge.
        cmds.namespace(removeNamespace=f":{ns.strip(':')}", mergeNamespaceWithRoot=True)
        return CoreUtils.resolve_handles(handles)

    def _import_fbx(
        self, fbx_path: str, fbx_options: Optional[Dict[str, Any]] = None
    ) -> List[str]:
        """Import *fbx_path* into the current scene; return ALL new nodes
        (the manifest apply needs the shading engines, not just transforms).

        Through :meth:`FbxUtils.import_scene`, so ALL of the file's animation
        lands: a multi-take file (a push before 2026-10-13 carried its whole
        timeline beside a take per shot) plays only its LAST take through the
        importer alone (a cube keyed 1-100 with shots 1-30 / 50-70 arrived as
        21 keys, 50-70).
        Deterministic baseline first: the plugin's import options are global
        and sticky (the user's last interactive FBX import shapes this one),
        and the factory default mode "merge" can RETARGET animation onto
        same-named nodes already in the scene -- reset, then pin "add" (and
        nothing else, as before). *fbx_options* are ``cmds.file`` flags.

        Maya puts the file's name before every name the scene already holds,
        here a temp payload's (``blender_to_mtk_<id>_wood``): it is taken off
        where the scene held the rest, so a clash is numbered (``wood1``) as the
        by-name steps read it (:meth:`_landed_as`). Not by merging into the namespace (``cmds.file``'s
        ``mergeNamespacesOnClash``), which numbers them too and wires the
        texture of a material named ``standardSurface1`` into Maya's own.
        """
        import maya.cmds as cmds

        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.env_utils.fbx_utils import FbxUtils

        nodes = FbxUtils.import_scene(
            fbx_path,
            options={"FBXImportMode": "add"},
            file_options=fbx_options,
            logger=self.logger,
        )
        prefix = re.sub(r"\W", "_", os.path.splitext(os.path.basename(str(fbx_path)))[0]) + "_"

        def leaf_of(node: str) -> str:
            return node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]

        clashed = [n for n in nodes if leaf_of(n).startswith(prefix)]
        if clashed:
            held = self._taken_before(nodes, node_type=None)
            clashed = [n for n in clashed if leaf_of(n)[len(prefix) :] in held]
        if clashed:  # or the file's own name for it, or for what it holds: ``crate.fbx`` may hold a ``crate_lid``
            try:
                fbx = ptk.FbxFile.load(fbx_path, raw_payloads=False)
                own = {leaf_of(fbx.object_name(record) or "") for record in fbx.iter_objects()}
            except (OSError, ValueError):  # a text FBX
                own = set()
            own = tuple(name for name in own if name.startswith(prefix))
            clashed = [n for n in clashed if not leaf_of(n).startswith(own)]
        if not clashed:
            return nodes
        handles = CoreUtils.node_handles(nodes)
        # Deepest first: a rename changes the path of what is below it.
        for node in sorted(clashed, key=lambda n: n.count("|"), reverse=True):
            space, _, leaf = node.rsplit("|", 1)[-1].rpartition(":")
            wanted = leaf[len(prefix) :]
            try:
                cmds.rename(node, f":{space}:{wanted}" if space else wanted, ignoreShape=True)
            except RuntimeError as error:  # locked: it keeps the name it landed with
                self.logger.debug(f"{node} keeps its import name: {error}")
        return CoreUtils.resolve_handles(handles)

    @staticmethod
    def _manifest_empty_rules(
        manifest: Any, carrier: str = "fbx"
    ) -> Dict[str, Optional[bool]]:
        """``{importer-spelled name: keep locator (None = heuristic)}`` from ``empties``.

        The sender records each exported Empty's ``display_type`` (and, for
        round-tripped scenes, a ``maya_node_type`` custom property). The
        decision this feeds: an explicit ``maya_node_type`` wins outright; a
        non-``PLAIN_AXES`` display type is a deliberate author marker and stays
        a locator even with children; ``PLAIN_AXES`` (Blender's default) maps
        to ``None`` -- the children-based heuristic. EVERY listed Empty gets an
        entry, unmarked ones included: the exact name pins the lookup, so the
        rename-on-clash digit-suffix match can never hand a real sibling
        ("grp2") another Empty's rule ("grp") -- the same sibling guard the
        materials applier's ``wants`` set enforces. A manifest without the
        section returns empty -- pure heuristic.
        """
        spell = _BlenderSceneImportInternal._carrier_spelling(carrier)
        rules: Dict[str, Optional[bool]] = {}
        manifest_cls = ptk.HandoffManifest
        for entry in manifest_cls.of(manifest).get(manifest_cls.EMPTIES) or []:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            name = spell(entry["name"])
            node_type = str(entry.get(manifest_cls.NODE_TYPE_KEY) or "").lower()
            if node_type:
                rules[name] = node_type == "locator"
            elif str(entry.get("display_type") or "PLAIN_AXES") != "PLAIN_AXES":
                rules[name] = True
            else:
                rules[name] = None
        return rules

    @staticmethod
    def _restore_empty_groups(
        new_nodes: List[str], manifest: Any = None
    ) -> int:
        """Turn imported Empties back into the CORRECT Maya node types.

        Blender Empties travel as FBX nulls, and Maya's FBX importer gives EVERY
        null a locator shape -- so a Blender scene's whole group hierarchy arrives
        as locators (live production report). A Blender Empty with children IS a
        Maya group: drop the locator shape and leave the plain transform. A
        CHILDLESS Empty stays a locator -- it marks a point, and a shapeless leaf
        transform would be invisible and unpickable. The manifest's ``empties``
        section (see :meth:`_manifest_empty_rules`) overrides the heuristic:
        an Empty the author marked as a locator keeps its shape even as a
        parent, and one marked as a group is stripped even as a leaf.

        Scoped to *new_nodes* so a pre-existing user locator is never touched.
        Skips transforms with any non-locator shape (not a null translation).
        Returns the number of shapes stripped. blendertk's ``maya_bridge``
        send templates (the send direction's Maya-side scripts) delegate here,
        falling back to the children heuristic alone without mayatk; that loop
        is pinned identical across both templates and executed against this
        method (``test_scene_import``, ``test_blender_bridge``).
        """
        import maya.cmds as cmds

        rules = BlenderSceneImport._manifest_empty_rules(manifest)
        taken = _BlenderSceneImportInternal._taken_before(new_nodes) if rules else set()
        stripped = 0
        for shape in cmds.ls(new_nodes, exactType="locator", long=True) or []:
            transform = (
                cmds.listRelatives(shape, parent=True, fullPath=True) or [None]
            )[0]
            if not transform:
                continue
            shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
            if len(shapes) != 1:
                continue
            short = transform.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
            if short in rules:  # exact manifest name pins the decision
                keep = rules[short]
            else:  # Maya's clash rename of a manifest name: one decision only
                keeps = {
                    k
                    for want, k in rules.items()
                    if _BlenderSceneImportInternal._landed_as(short, want, taken)
                }
                keep = keeps.pop() if len(keeps) == 1 else None
            if keep is None:
                keep = not cmds.listRelatives(
                    transform, children=True, type="transform", fullPath=True
                )
            if not keep:
                cmds.delete(shape)
                stripped += 1
        return stripped

    @staticmethod
    def _restore_usd_locators(
        new_nodes: List[str], manifest: Any = None
    ) -> int:
        """The USD mirror of :meth:`_restore_empty_groups`: CREATE the locator shapes.

        Off a USD layer every Blender Empty arrives as a SHAPELESS transform
        (Xform prims; ``mayaUSDExport``'s locator shapes never exist on this
        side), so groups are already right and it is the point markers that are
        wrong -- a shapeless leaf is invisible and unpickable. The same
        manifest rules decide (``empties``, USD-spelled): an Empty the author
        marked as a locator gets a locator shape even as a parent; an unmarked
        childless one gets it by the heuristic; a group stays a plain transform.

        Scoped to *new_nodes* (shapeless transforms among them only). Returns the
        number of shapes created. blendertk's ``maya_bridge`` send templates
        delegate here, falling back to the children heuristic without mayatk;
        that loop is pinned token-identical across the three templates carrying
        it (``test_scene_import``).
        """
        import maya.cmds as cmds

        rules = BlenderSceneImport._manifest_empty_rules(manifest, carrier="usd")
        taken = _BlenderSceneImportInternal._taken_before(new_nodes) if rules else set()
        created = 0
        # exactType: a joint IS a transform, and a shapeless leaf joint is a
        # skeleton tip, not a point marker.
        for transform in cmds.ls(new_nodes, exactType="transform", long=True) or []:
            if cmds.listRelatives(transform, shapes=True, fullPath=True):
                continue
            short = transform.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
            if short in rules:  # exact manifest name pins the decision
                keep = rules[short]
            else:  # Maya's clash rename of a manifest name: one decision only
                keeps = {
                    k
                    for want, k in rules.items()
                    if _BlenderSceneImportInternal._landed_as(short, want, taken)
                }
                keep = keeps.pop() if len(keeps) == 1 else None
            if keep is None:
                keep = not cmds.listRelatives(
                    transform, children=True, type="transform", fullPath=True
                )
            if keep:
                cmds.createNode("locator", name=f"{short}Shape", parent=transform)
                created += 1
        return created

    def _apply_visibility_manifest(
        self, manifest: Any, imported: List[str], carrier: str = "fbx"
    ) -> int:
        """Replay the manifest's ``visibility`` section on the imported transforms:
        stepped ``.visibility`` keys, or, for an object hidden throughout (a number,
        not keys), the attribute off (:meth:`_hide_objects`); return the number of
        objects touched.

        Blender's FBX exporter bakes only Lcl Translation / Rotation / Scaling, so a
        show/hide crosses as NOTHING. Measured on a production module: 54 objects
        carried ``hide_viewport`` keys and every one arrived static -- 39 of them with
        no animation at all, which is how the loss first read. The producer therefore
        writes them to the manifest (``collect_visibility`` in the conversion
        template) and they land here. The exact mirror of the send direction's pair,
        where ``btk.MayaSceneImport._apply_visibility_manifest`` replays Maya's baked
        ``.visibility`` as ``hide_*`` keys from this same section.

        No frame offset, unlike that twin: Blender's importer shifts every FBX curve
        by ``anim_offset`` and Maya's importer shifts nothing, so these frames land
        where the producer read them.

        Values are Maya's own convention (``1`` = visible) and the curves are forced
        to STEP tangents through
        :meth:`~mayatk.core_utils.diagnostics.AnimCurveDiagnostics.repair_visibility_tangents`
        -- the one existing engine for it, reused: visibility is boolean, and an
        interpolated toggle leaves an object part-drawn between keys. Objects match by
        importer-spelled short name, the convention every by-name replay here shares
        (``_carrier_spelling``), so a payload whose producer predates the name
        sanitizing still matches on the escaped spelling.

        Best-effort by contract: a failed replay must never break an import whose
        geometry and transform animation already landed. What it skips is named in
        one warning: a name no imported object answers to, one several do, and an
        object whose visibility is locked or driven (``setKeyframe`` returns success
        there and sets nothing, measured).
        """
        import maya.cmds as cmds

        from mayatk.core_utils.diagnostics.animation_diag import AnimCurveDiagnostics

        manifest = ptk.HandoffManifest.of(manifest)
        if manifest.unreadable:
            self.logger.warning("Visibility manifest unreadable; skipped.")
        vis = manifest.get(manifest.VISIBILITY)
        if not isinstance(vis, dict) or not vis:
            return 0
        spell = _BlenderSceneImportInternal._carrier_spelling(carrier)
        taken = _BlenderSceneImportInternal._taken_before(imported)
        by_short: Dict[str, List[str]] = {}
        for node in cmds.ls(imported, type="transform") or []:
            short = node.split("|")[-1].split(":")[-1]
            by_short.setdefault(spell(short), []).append(node)

        keyed: List[str] = []
        hidden: List[str] = []
        skipped: List[str] = []
        for name, keys in vis.items():
            want = spell(str(name))
            nodes = by_short.get(want)
            if nodes is None:
                # Maya's clash rename -- an import into a populated scene, or
                # the USD namespace merge -- as the scene-data replay tolerates
                # it: a UNIQUE hit, never a guess.
                hits = [k for k in by_short if self._landed_as(k, want, taken)]
                if len(hits) != 1:
                    many = ptk.StrUtils.counted(len(hits), "imported object")
                    skipped.append(
                        f"{name} ({many} match)"
                        if hits
                        else f"{name} (no imported object matches)"
                    )
                    continue
                nodes = by_short[hits[0]]
            if isinstance(keys, (int, float)):
                hidden += [] if keys else nodes
                continue
            for node in nodes:
                try:
                    if not cmds.getAttr(f"{node}.visibility", settable=True):
                        skipped.append(f"{node} (its visibility is locked or driven)")
                        continue
                    for frame, value in keys:
                        cmds.setKeyframe(
                            node,
                            attribute="visibility",
                            time=float(frame),
                            value=float(value),
                        )
                    keyed.append(node)
                except Exception as e:  # noqa: BLE001
                    skipped.append(f"{node} ({e})")
        if keyed:
            # Only the curves this replay just made: a scene-wide sweep would also
            # restep visibility the payload itself carried.
            AnimCurveDiagnostics.repair_visibility_tangents(
                keyed, recursive=False, quiet=True
            )
            self.logger.info(
                f"Replayed visibility onto {ptk.StrUtils.counted(len(keyed), 'object')}."
            )
        if hidden:
            skipped += self._hide_objects(hidden, imported)
            self.logger.info(f"Hid {ptk.StrUtils.counted(len(hidden), 'object')} the sender's screen does not show.")
        if skipped:
            self.logger.warning(
                "Visibility not replayed for "
                f"{ptk.StrUtils.counted(len(skipped), 'object')}: "
                f"{ptk.StrUtils.listed(skipped)}."
            )
        return len(keyed) + len(hidden)

    @staticmethod
    def _hide_objects(nodes: List[str], imported: List[str]) -> List[str]:
        """Hide each of *nodes*, and nothing the sender shows; return what could not
        be hidden.

        Blender hides an object by itself, Maya a transform with all it holds. So
        where all of it is hidden, the topmost node is switched off, as an artist
        hides a group, and what it holds keeps its own switch on. Where something
        shown hangs under a hidden object (a rig hidden, the mesh it deforms not),
        only what that object draws goes: its shapes, its joints.
        """
        import maya.cmds as cmds

        hidden = set(cmds.ls(nodes, long=True) or [])
        arrived = set(cmds.ls(imported, type="transform", long=True) or [])
        below: Dict[str, List[str]] = {}
        shows: Dict[str, bool] = {}
        # Deepest first: what a node holds is known when it is asked.
        for node in sorted(
            set(cmds.listRelatives(list(hidden), allDescendents=True, type="transform", fullPath=True) or [])
            | hidden,
            key=lambda path: -path.count("|"),
        ):
            above = node.rsplit("|", 1)[0]
            below.setdefault(above, []).append(node)
            own = node in arrived and node not in hidden and cmds.nodeType(node) != "joint"
            shows[node] = own or any(shows[child] for child in below.get(node, ()))
        refused: List[str] = []
        off: set = set()

        def switch_off(node: str) -> None:
            if any(node.startswith(done + "|") for done in off):
                return
            if not shows.get(node):
                targets = [node]
            else:
                targets = cmds.listRelatives(node, shapes=True, noIntermediate=True, fullPath=True) or []
            for target in targets:
                if cmds.getAttr(f"{target}.visibility", settable=True):
                    cmds.setAttr(f"{target}.visibility", False)
                else:
                    refused.append(f"{target} (its visibility is locked or driven)")
            if not shows.get(node):
                off.add(node)
                return
            for child in below.get(node, ()):
                if cmds.nodeType(child) == "joint":
                    switch_off(child)

        for node in sorted(hidden, key=lambda path: path.count("|")):
            switch_off(node)
        return refused

    def _collapse_usd_wrappers(self, imported: List[str]) -> int:
        """The import's pass of :meth:`collapse_nested_levels`, joints KEPT: a
        Blender armature object lands as its transform holding its root joint, and
        the return leg's rig ids (``<armature>/<bone>``) resolve through that
        transform (``TestUsdContainerSkeletons``)."""
        return self.collapse_nested_levels(imported, joints=False)

    @classmethod
    def collapse_nested_levels(cls, nodes: List[str], joints: bool = False) -> int:
        """Remove the redundant level a round trip nests around a node; return how
        many levels went.

        A Maya transform and its shape cross to Blender as one object and come
        back as a transform INSIDE a transform: the pair reaches Maya as
        ``LIGHT_A_areaLight/LIGHT_A_areaLight/areaLightShape`` where the scene
        authored ``LIGHT_A_areaLight/areaLightShape``. Left alone it is not a
        cosmetic extra level, it is UNBOUNDED -- measured on a production module,
        the same four lights nested one level deeper on every round trip
        (``LIGHT_A_areaLight`` -> ``..._001`` -> ``...``), and the scene's object
        count rose with it on every pass.

        Skeletons accrete one step removed, and on the OTHER leg. A Blender armature
        OBJECT lands in Maya as a transform holding its same-named root joint --
        deliberately: the return leg's rig ids (``<armature>/<bone>``) resolve
        through that transform, so an import keeps it (*joints* False). It is the
        next PULL that nests: Blender's importer turns the pair into an Empty holding
        an armature renamed ``.001``, and the next return lands one level deeper --
        measured +7 levels per round trip on the production module. The pull
        therefore folds the pair on its scratch scene (*joints* True, blendertk's
        ``_import_scene_usd``) before anything reads it, so every pull sees the shape
        the first one saw.

        What qualifies is narrow, and every clause is load-bearing:

        * the parent carries NO shape of its own and has exactly ONE child,
        * that child is a ``transform`` -- or, with *joints*, ONLY a ``joint``, which
          only ever loses its WRAPPER: dissolving the joint instead would lift its
          chain under a transform and take the skeleton's root with it. The pull
          folds nothing else: transform pairs are the import's, folded before a
          scene can reach a pull, so there a same-named pair is authored structure
          (Maya allows the repeat),
        * the two share the SAME short name. A carrier splits ONE object into two
          levels of one name, and Blender's object names are unique, so a pair
          whose names differ at all is two authored objects -- an Empty ``Crate``
          holding the mesh ``Crate.001`` lands as ``Crate|Crate_001`` (measured
          through the real route), and matching modulo a ``_NNN`` deleted the mesh
          object. The same rule keeps out the group the FBX export flatten
          deliberately builds (``<mesh>_skeleton_GRP`` holding ``<mesh>_skeleton``),
          and
        * the one removed is INERT: its local matrix within ``_INERT_TOLERANCE`` of
          identity, every key held at its channel's default within the same
          tolerance (the carriers' float noise), no user attributes, not hidden. A
          removed WRAPPER may carry a show/hide track: its single child inherits it
          anyway, so the track moves onto the child -- or goes, when the child
          already carries the same one (the visibility replay keys every node of a
          name) -- and a child with a different track, or a hidden or otherwise
          driven one, keeps its wrapper.

        So this cannot move, reveal or hide anything. Idempotent: a scene with
        nothing nested is untouched, so it is safe to run on every import.
        """
        import maya.cmds as cmds

        from mayatk.anim_utils._anim_utils import AnimUtils

        def visibility_curve(node: str) -> Optional[str]:
            curves = cmds.listConnections(
                f"{node}.visibility", source=True, destination=False, type="animCurve"
            )
            return curves[0] if curves else None

        def keys(curve: str) -> List[Tuple[float, float]]:
            times = cmds.keyframe(curve, query=True, timeChange=True) or []
            values = cmds.keyframe(curve, query=True, valueChange=True) or []
            return [(round(t, 6), round(v, 6)) for t, v in zip(times, values)]

        def identity(values) -> bool:
            return len(values or []) == 16 and all(
                abs(a - b) <= _INERT_TOLERANCE for a, b in zip(values, _IDENTITY_MATRIX)
            )

        def placed_elsewhere(node: str) -> bool:
            """Whether something past its local TRS keys places what it holds.

            ``xform -m -os`` reads the local TRS alone, so a level zeroed through
            its offset parent matrix (the OPM idiom), one that ignores its parent
            (``inheritsTransform`` off -- ``pin_world_matrix``), or one driven by
            an expression or a constraint passed as inert, and removing it MOVED
            its children.
            """
            if not cmds.getAttr(f"{node}.inheritsTransform"):
                return True
            if cmds.attributeQuery("offsetParentMatrix", node=node, exists=True):
                if not identity(cmds.getAttr(f"{node}.offsetParentMatrix")):
                    return True
            links = (
                cmds.listConnections(
                    node,
                    source=True,
                    destination=False,
                    connections=True,
                    plugs=True,
                    skipConversionNodes=True,
                )
                or []
            )
            for plug, source in zip(links[::2], links[1::2]):
                attr = plug.split(".", 1)[-1]
                if attr.startswith(_PLACEMENT_PLUGS) and not cmds.objectType(
                    source.split(".", 1)[0], isAType="animCurve"
                ):
                    return True
            return False

        def inert(node: str, spare_visibility: bool = False) -> bool:
            matrix = cmds.xform(node, query=True, matrix=True, objectSpace=True) or []
            if not identity(matrix) or placed_elsewhere(node):
                return False
            # Keys held at the channel's default are the carriers' float noise; any
            # other curve moves the node -- except, when asked, a show/hide track,
            # which the caller hands down instead (:func:`hand_down_visibility`).
            curves = set(AnimUtils.objects_to_curves([node]))
            moving = curves - set(
                AnimUtils.get_static_curves([node], value_tolerance=_INERT_TOLERANCE)
            )
            spared = visibility_curve(node) if spare_visibility else None
            if moving - {spared}:
                return False
            # A hidden level hides its subtree: removing it would UNHIDE what it
            # holds (the USD route lands a hidden object's prim as visibility off).
            if spared not in moving and not cmds.getAttr(f"{node}.visibility"):
                return False
            return not (cmds.listAttr(node, userDefined=True) or [])

        def hand_down_visibility(wrapper: str, child: str) -> bool:
            """Give *child* the wrapper's show/hide track; False when it cannot. A
            track that never hides is noise and goes with the wrapper."""
            curve = visibility_curve(wrapper)
            if curve is None or AnimUtils.get_static_curves(
                [curve], value_tolerance=_INERT_TOLERANCE
            ):
                return True
            own = visibility_curve(child)
            if own is not None:
                return keys(own) == keys(curve)  # the same track: the wrapper's goes
            if cmds.listConnections(
                f"{child}.visibility", source=True, destination=False
            ) or not cmds.getAttr(f"{child}.visibility"):
                return False  # driven by something else, or hidden in its own right
            cmds.connectAttr(f"{curve}.output", f"{child}.visibility", force=True)
            return True

        def delete_level(level: str) -> None:
            # Its noise curves go with it rather than lingering as orphans -- but
            # only a curve that drove nothing else (a handed-down track survives).
            curves = AnimUtils.objects_to_curves([level])
            cmds.delete(level)
            orphans = [
                curve
                for curve in curves
                if cmds.objExists(curve)
                and not cmds.listConnections(curve, source=False, destination=True)
            ]
            if orphans:
                cmds.delete(orphans)

        child_types = ("joint",) if joints else ("transform",)
        removed = 0
        # Deepest first: collapsing an inner level leaves the outer pair intact and
        # still addressable, where the reverse invalidates the paths below it.
        for node in sorted(
            cmds.ls(nodes, type="transform", long=True) or [],
            key=lambda path: -path.count("|"),
        ):
            if not cmds.objExists(node) or cmds.nodeType(node) != "transform":
                continue
            # One query, not two: a transform carrying a shape either has more than
            # one child or its single child IS that shape, so both are refused below
            # without asking separately.
            children = cmds.listRelatives(node, children=True, fullPath=True) or []
            if len(children) != 1:
                continue
            child = children[0]
            child_type = cmds.nodeType(child)
            if child_type not in child_types:
                continue
            if node.rsplit("|", 1)[-1] != child.rsplit("|", 1)[-1]:
                continue
            try:
                if child_type == "transform" and inert(child):
                    # The child adds nothing: lift ITS children into the parent.
                    for grandchild in (
                        cmds.listRelatives(child, children=True, fullPath=True) or []
                    ):
                        shape = bool(cmds.ls(grandchild, shapes=True))
                        cmds.parent(grandchild, node, relative=True, shape=shape)
                    delete_level(child)
                elif inert(node, spare_visibility=True) and hand_down_visibility(
                    node, child
                ):
                    # The parent adds nothing: lift the child out of it. RELATIVE,
                    # like the branch above: the parent being identity makes the
                    # child's own local values already world-correct under the
                    # grandparent, and a non-relative reparent would RECOMPUTE and
                    # write them -- which fights a keyed channel for no gain.
                    #
                    # The wrapper still HOLDS the child's name at this moment, so
                    # Maya uniquifies the child on the way out ("X" -> "X1"). It
                    # takes its own name back once the wrapper is gone -- without
                    # this the collapse silently renames the very objects it is
                    # meant to leave untouched, and every later by-name replay
                    # misses them.
                    wanted = child.rsplit("|", 1)[-1]
                    parents = cmds.listRelatives(node, parent=True, fullPath=True)
                    if parents:
                        moved = cmds.parent(child, parents[0], relative=True)
                    else:
                        moved = cmds.parent(child, world=True, relative=True)
                    moved = (cmds.ls(moved[0], long=True) or moved)[0]
                    delete_level(node)
                    if moved.rsplit("|", 1)[-1] != wanted:
                        cmds.rename(moved, wanted)
                else:
                    continue
                removed += 1
            except RuntimeError as error:  # locked/referenced -- never fatal
                cls.logger.debug(f"Wrapper collapse skipped for {node}: {error}")
        if removed:
            cls.logger.info(
                f"Collapsed {removed} redundant transform level(s) the USD round "
                "trip nested around an object."
            )
        return removed

    def _apply_instance_manifest(
        self,
        manifest: Any,
        new_nodes: List[str],
        strict: bool = True,
        carrier: str = "usd",
    ) -> int:
        """Rebuild real Maya instances from Blender's linked-duplicate groups.

        Mirror of blendertk's method. The sharing relationship travels in the
        manifest and is replayed here: for each group, one transform's shape is
        instanced under the others (Maya's shared-shape model) and their own
        shapes are deleted. Without it a .blend whose props are linked duplicates
        lands as N independent shapes and the scene's memory profile is wrong.

        BOTH carriers need it, for different reasons. The USD export is flat, so
        every transform arrives with its own shape. The FBX export carries the
        sharing natively and Maya's importer then honours MOST of it and breaks the
        rest: measured on a production module, 105 of 1111 Models on a shared
        Geometry arrived as unique shapes with no shading assigned at all, and
        Maya's own exporter invented a ``Default_Material`` for their bare faces on
        the next hop. The payload was symmetric (identical Model properties, same
        Geometry, same Material connection on both the member that shared and the
        one that did not), and the loss is not the names either -- it survives a
        payload sanitized to carry nothing Maya has to escape -- so there is nothing
        to fix on the producer side and the section is the fix.

        Idempotent, which the FBX route requires: a member already carrying the
        master's shape is left alone, because the "delete its own shape" step would
        otherwise remove the shared instance and leave that transform empty, and a
        group nothing changed in keeps its shading untouched.

        Shading is re-asserted for every member of a group that DID change, from
        assignments captured before the first re-parent -- per face, so a member
        split across materials keeps the split. An instanced shape is shaded
        per instance PATH and adding an instance renumbers those entries, so the
        members that arrived correctly shaded are the ones at risk: on the production
        module, 105 rebuilt instances stranded 321 paths, and Maya's own exporter
        covered them with a ``Default_Material`` on the next hop -- a loss that
        compounded, 8 materials becoming 9 then 10.

        The conversion records SANITIZED prim names -- what Blender's exporter
        actually writes (probe-verified: ``Chair.001`` -> ``Chair_001``) -- and
        the matcher strips the import's isolation namespace, so names match 1:1
        no matter what the open scene already contained. A Blender send records
        its members as Blender spells them, as every other section of its manifest
        does (``Box.001``, which an FBX lands as ``BoxFBXASC046001``): each member
        is matched as *carrier*'s importer spells it (:meth:`_carrier_spelling`),
        which leaves a sanitized name as it is.

        Shading is re-applied per transform afterwards: instancing routes
        assignments through ``instObjGroups``, and the surviving shape carries
        the master's shader, so a follower with its own material would
        otherwise inherit the master's.

        GUARANTEED-OR-FAIL when *strict* (the USD route): any member the import
        can't account for raises. A partially-shared scene renders correctly and
        only betrays itself when an artist edits one "instance" and its siblings
        don't follow, so the conversion must fail loudly instead (callers roll the
        import back). Not *strict* (the FBX route, which imports into the open
        scene with no namespace to isolate it), a member Maya renamed on a clash
        resolves by its clash digit where exactly one imported transform can be it
        -- never another member's own name -- and a group with a member that
        resolves to none or to several is left as it landed, named in one warning,
        while the others are rebuilt.

        Returns the number of transforms re-instanced.
        """
        from maya import cmds

        manifest = ptk.HandoffManifest.of(manifest)
        # The SPELLING is the whole gate. `version` names the schema and says
        # nothing about how a group's members are written; a Blender producer
        # spells them as names, a Maya one as DAG paths, and replaying one as the
        # other silently matches nothing -- which is a flat scene that betrays
        # itself only when an artist edits one "instance".
        if manifest.format != manifest.FORMAT_NAMES:
            raise RuntimeError(
                f"The instance section spells its members {manifest.format!r}; this "
                f"replay reads {manifest.FORMAT_NAMES!r}. A manifest "
                "spelled any other way was written for the other direction "
                "of the hand-off and cannot be replayed here; re-pull this "
                "scene."
            )
        groups = manifest.get(manifest.INSTANCES) or []
        if not groups:
            return 0
        # Each member as the importer spells it, and the manifest's own spelling
        # of it for what the replay reports.
        spell = self._carrier_spelling(carrier)
        recorded: Dict[str, str] = {}
        for group in groups:
            recorded.update((spell(n), n) for n in group)
        groups = [[spell(n) for n in group] for group in groups]

        # Imported transforms by leaf name (isolation namespace stripped) --
        # sanitized prim names import 1:1, and Blender's global name uniqueness
        # plus the exporter's collision gate make leaves unique; the ambiguity
        # check is defense in depth.
        by_name: Dict[str, str] = {}
        ambiguous: set = set()
        for node in self._transforms(new_nodes):
            leaf = node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
            if leaf in by_name:
                ambiguous.add(leaf)
            else:
                by_name[leaf] = node

        wanted = [n for group in groups for n in group]
        if strict:
            problems = sorted({n for n in wanted if n in ambiguous})
            if problems:
                raise RuntimeError(
                    "Instance names are ambiguous in the import (duplicate "
                    "leaf names): " + ", ".join(problems)
                )
            problems = sorted({n for n in wanted if n not in by_name})
            if problems:
                raise RuntimeError(
                    "Instance members not found in the import: "
                    + ", ".join(problems)
                )
        exact = set(wanted)
        taken = self._taken_before(new_nodes)

        def member(name: str) -> Optional[str]:
            """The transform *name* landed as: its own leaf, else Maya's clash
            rename of it where exactly one leaf can be that, and never a leaf that
            is another member's own name (the materials replay's sibling guard)."""
            if name in ambiguous:
                return None
            if name in by_name:
                return by_name[name]
            hits = [
                leaf
                for leaf in by_name
                if leaf not in exact
                and leaf not in ambiguous
                and self._landed_as(leaf, name, taken)
            ]
            return by_name[hits[0]] if len(hits) == 1 else None

        from mayatk.mat_utils._mat_utils import MatUtils

        def as_sets(shading: dict) -> dict:
            """A shading snapshot comparable regardless of face order."""
            return {sg: faces and set(faces) for sg, faces in shading.items()}

        def instance_paths(transform: str) -> int:
            """How many transforms already share *transform*'s shape (-1: none)."""
            shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
            return (
                len(cmds.listRelatives(shapes[0], allParents=True) or [])
                if shapes
                else -1
            )

        rebuilt = 0
        shared_already = 0
        failures: List[str] = []
        unresolved: List[str] = []
        for group in groups:
            if len(group) < 2:
                raise RuntimeError(
                    f"Malformed instance group (needs >= 2 members): {group}"
                )
            members = [member(n) for n in group]
            if None in members:  # off the strict route only: that one raised above
                unresolved.append(
                    ", ".join(
                        recorded[n] for n, node in zip(group, members) if node is None
                    )
                )
                continue
            # Whose shape the rest take. NOT the section's first member: that is just
            # an order, and on the FBX route the carrier has already shared most of
            # the group, so the first member is as likely as any to be one the
            # importer DE-shared -- which has neither the shape the others use nor
            # any shading to give them. Prefer the member the most instances already
            # point at, so the replay rebuilds only what is actually broken.
            master = max(members, key=instance_paths)
            rest = [member for member in members if member != master]
            master_shapes = cmds.listRelatives(master, shapes=True, fullPath=True) or []
            if not master_shapes:
                raise RuntimeError(f"Instance master has no shape to share: {master}")
            shape = master_shapes[0]
            shape_id = cmds.ls(shape, uuid=True)
            # Every member's shading, read BEFORE any re-parenting. An instanced
            # shape is shaded PER INSTANCE PATH (``instObjGroups[i]``), and adding an
            # instance renumbers those entries -- so this has to be captured up front
            # and re-asserted below, or members that arrived correctly shaded lose it.
            # The WHOLE assignment, per face: a linked duplicate split Wood + Metal by
            # faces kept only its first group and came back one material (measured).
            # A transform reads and writes its own instance path, and the members
            # share one topology, so the face indices carry across the re-parent.
            wanted = {t: MatUtils.get_shading_assignments(t) for t in members}
            # What a member that arrived with NO shading takes: any member's, not the
            # master's, because the master is chosen for its geometry and may itself
            # be one the importer left unshaded.
            group_shading = next((wanted[t] for t in members if wanted[t]), None)
            changed = False
            for transform in rest:
                try:
                    own = (
                        cmds.listRelatives(transform, shapes=True, fullPath=True) or []
                    )
                    # Already carrying the master's shape (what the FBX route gets
                    # for the members its importer did honour): there is nothing to
                    # rebuild, and deleting "its own" shape below would remove the
                    # instance itself and leave the transform with no geometry.
                    if any(cmds.ls(o, uuid=True) == shape_id for o in own):
                        shared_already += 1
                        continue
                    # Instance the master's shape under this transform, then drop
                    # the transform's own geometry.
                    cmds.parent(shape, transform, add=True, shape=True)
                    if own:
                        cmds.delete(own)
                    rebuilt += 1
                    changed = True
                except Exception as error:  # noqa: BLE001 -- collect, then fail loud
                    failures.append(f"{transform}: {error}")
            if not changed:
                continue
            # Last, and for EVERY member: the inserts above renumbered this shape's
            # per-instance shading, so a member that arrived shaded can be left
            # pointing at nothing -- measured, 105 rebuilt instances stranded 321
            # paths, which Maya's own exporter then covered with a Default_Material
            # on the next hop. A member that arrived with no shading at all (exactly
            # the ones the importer de-shared) takes the GROUP's; the texture
            # manifest replay that follows still overrides by material -> objects.
            for transform in members:
                shading = wanted[transform] or group_shading
                if not shading:
                    continue
                # A path that already reads EXACTLY as wanted (usually the master)
                # is left alone: re-assigning a dense split is Maya's costliest
                # step here. Exact, so an overlapping whole + per-face state is
                # never taken for correct.
                if as_sets(MatUtils.get_shading_assignments(transform)) == as_sets(
                    shading
                ):
                    continue
                MatUtils.apply_shading_assignments(transform, shading)
                # The primitive is best-effort, so read the path back: a split is
                # judged by its faces (a whole-object group beside one is only the
                # base coat), a single material by its group.
                got = MatUtils.get_shading_assignments(transform)
                split = {sg: faces for sg, faces in shading.items() if faces}
                lost = (
                    [sg for sg, f in split.items() if not set(f) <= set(got.get(sg) or ())]
                    if split
                    else [sg for sg in shading if sg not in got]
                )
                if lost:
                    failures.append(f"{transform}: shading re-assign lost {lost}")
        if unresolved:
            self.logger.warning(
                "Instances not rebuilt for "
                f"{ptk.StrUtils.counted(len(unresolved), 'linked-duplicate set')}, "
                "a member matching no imported object or several: "
                f"{ptk.StrUtils.listed(unresolved, sep='; ')}."
            )
        if failures:
            raise RuntimeError("Instance rebuild failed for: " + "; ".join(failures))
        if rebuilt or shared_already:
            self.logger.info(
                f"Instances rebuilt: {rebuilt} transform(s) re-instanced across "
                f"{len(groups)} Blender linked-duplicate set(s) "
                f"({shared_already} already shared by the carrier)."
            )
        return rebuilt

    #: usdPreviewSurface plug -> standardSurface plug, for the flat values.
    _PREVIEW_SURFACE_PLUGS = (
        ("diffuseColor", "baseColor"),
        ("emissiveColor", "emissionColor"),
        ("metallic", "metalness"),
        ("roughness", "specularRoughness"),
        ("ior", "specularIOR"),
    )

    def _convert_usd_preview_shaders(self, new_nodes: List[str]) -> int:
        """Replace each imported ``usdPreviewSurface`` with a ``standardSurface``
        carrying its flat values, named after the MATERIAL (its shading group's
        name -- mayaUsd names the shader after the Blender BSDF node,
        ``Principled_BSDF1``). Return the conversion count.

        Only shaders with no incoming texture connections qualify -- a textured
        one is the manifest replay's job, and one the replay skipped keeps its
        network rather than losing it. A flat material on the FBX route lands as
        the translation phong; standardSurface is the better floor on both.
        """
        import maya.cmds as cmds

        converted = 0
        for sg in cmds.ls(new_nodes, exactType="shadingEngine") or []:
            shaders = (
                cmds.listConnections(
                    f"{sg}.surfaceShader", source=True, destination=False
                )
                or []
            )
            if not shaders or cmds.nodeType(shaders[0]) != "usdPreviewSurface":
                continue
            old = shaders[0]
            if cmds.listConnections(old, source=True, destination=False, type="file"):
                continue  # textured: not ours to flatten
            name = sg.split(":")[-1]
            if name.endswith("SG") and len(name) > 2:
                name = name[:-2]
            # mayaUsd names the SG after the Blender material, so the material's
            # own name is taken by its SG: move the SG to Maya's ``<name>SG``
            # spelling first (the FBX route's shape), then the shader can own it.
            if not cmds.objExists(f"{name}SG"):
                sg = cmds.rename(sg, f"{name}SG")
            new = cmds.shadingNode("standardSurface", asShader=True, name=name)
            for src_plug, dst_plug in self._PREVIEW_SURFACE_PLUGS:
                try:
                    value = cmds.getAttr(f"{old}.{src_plug}")
                except Exception:
                    continue
                if isinstance(value, list):  # color: [(r, g, b)]
                    r, g, b = value[0]
                    cmds.setAttr(f"{new}.{dst_plug}", r, g, b, type="double3")
                else:
                    cmds.setAttr(f"{new}.{dst_plug}", float(value))
            try:
                if any(cmds.getAttr(f"{old}.emissiveColor")[0]):
                    cmds.setAttr(f"{new}.emission", 1.0)
            except Exception:
                pass
            cmds.connectAttr(f"{new}.outColor", f"{sg}.surfaceShader", force=True)
            cmds.delete(old)
            converted += 1
        if converted:
            self.logger.info(
                f"Converted {converted} flat usdPreviewSurface shader(s) to standardSurface."
            )
        return converted

    def _apply_texture_manifest(
        self,
        manifest: Any,
        new_nodes: List[str],
        shader_type: str = "auto",
        carrier: str = "fbx",
        media_home: Optional[str] = None,
    ) -> None:
        """Rebuild manifest materials natively.

        The FBX carries only the classic-model approximation (color / normal /
        emissive); the manifest carries each material as its source read it (a
        ``ptk.MaterialReading`` and what binds it, ``MaterialReading.entry``;
        an older manifest is refused whole): its maps, and the
        values its shader holds beside them (``props``), which are set on the
        rebuilt shader wherever no map placed here drives the channel
        (``MatManifest.set_values``). A material of values alone is rebuilt
        from them.
        The sender's images are named where they live and only read. Each map
        is built from its image as it is wherever the shader takes it so
        (``MatManifest.builds``, :meth:`MatManifest.wire`): as the entry states
        it, or as its file's name tells it (``MaterialReading.placement``,
        ``named_maps``; the entry's unstated ``files`` are read by name, as a
        folder of textures is). So a hop there and back names the same images.
        Where a chosen shader cannot (a packed or an inverted image on a
        StingrayPBS, a DirectX normal map known by its name alone), the
        game-shader engine (:class:`GameShader`) prepares the material's set
        from copies, and what it writes goes to *media_home*
        (:meth:`_engine_network`). An image that is not on disk is named all
        the same, where the source's material names it (said in one warning),
        so a person relinks the one path. What cannot be placed is logged by
        material: what the source's reader could not read, a file left
        unwired, a map this shader has no input for. An entry that places
        nothing and states no value keeps its FBX material (logged); one whose
        images could not be placed is built from its values, and warned of by
        name. Per-entry failures degrade, never abort the import.

        *shader_type* selects which shader the rebuild targets: ``auto``, the
        one each material's images need (``MatManifest.shader_for``: a shader
        that binds whole images alone would name files the source never did),
        or one for every material (``standard_surface`` / ``open_pbr`` /
        ``stingray`` -- ``GameShader``'s vocabulary); see :meth:`_rebuild_material` for the fallback when this
        Maya cannot build the requested one. *carrier* names how the import
        spelled the names being matched (``fbx`` / ``usd``, see
        :meth:`_carrier_spelling`) -- off a USD layer most materials already
        arrived natively, and the replay rebuilds only what the manifest lists.
        It also decides the rescue: when no shading group carries an entry's
        material, the FBX route assigns it whole-object to the entry's
        ``objects`` by SHORT name (the importer renamed the material); a USD
        layer's bindings are exact per prim path, and a short name is
        ambiguous across hierarchies (a module beside its hidden bake-source
        set carried one leaf name twice, 2026-08-22), so the USD route never
        assigns by name.
        """
        import maya.cmds as cmds

        from mayatk.mat_utils.mat_manifest import MatManifest
        from mayatk.mat_utils.shader_converter import ShaderConverter

        spell = _BlenderSceneImportInternal._carrier_spelling(carrier)
        manifest = ptk.HandoffManifest.of(manifest)
        if manifest.unreadable or manifest.refused:
            why = manifest.refused or f"Texture manifest unreadable ({manifest.path})."
            self.logger.warning(f"{why} Keeping the carrier's materials.")
            return

        # Imported shading engines by the MATERIAL's short name -- the Maya
        # analogue of blendertk's slot scan. Off an FBX the importer names the
        # surface shader after the material (and its SG "<name>SG"); off a USD
        # layer mayaUsd names the SHADING GROUP after the Material prim and the
        # shader after its Blender node ("Principled_BSDF"), so the SG itself
        # is the name to key on there. Restricting to NEW nodes keeps a
        # pre-existing same-named scene material out of the swap.
        sgs_by_material: Dict[str, List[str]] = {}
        for sg in cmds.ls(new_nodes, exactType="shadingEngine") or []:
            if str(carrier).lower() == "usd":
                sgs_by_material.setdefault(sg.split(":")[-1], []).append(sg)
                continue
            sources = cmds.listConnections(
                f"{sg}.surfaceShader", source=True, destination=False
            )
            if sources:
                short = sources[0].split("|")[-1].split(":")[-1]
                sgs_by_material.setdefault(short, []).append(sg)

        # The groups something wears as they land: one empty from the start is the
        # source's unused slot, not something this replaced.
        worn = {sg for sgs in sgs_by_material.values() for sg in sgs if cmds.sets(sg, query=True)}

        # Fallback matching only (see below): new transforms by importer-spelled
        # short name.
        by_short: Dict[str, List[str]] = {}
        for node in cmds.ls(new_nodes, type="transform") or []:
            short = node.split("|")[-1].split(":")[-1]
            by_short.setdefault(spell(short), []).append(node)

        entries = [
            e for e in manifest.get(ptk.HandoffManifest.MATERIALS) or [] if isinstance(e, dict)
        ]

        def carried(entry) -> str:
            """The material's name in the carrier: its own where no other is stated."""
            return spell(entry.get("carrier_material") or entry.get("name") or "")

        # Every entry's exact FBX-spelled target. The clash-rename suffix match
        # below must never claim a name that is ANOTHER entry's exact target --
        # "M_test" (renamed by the importer) must not steal "M_test2"'s SGs.
        wants = {carried(entry) for entry in entries}
        # Nor a name that truly exists in the .blend at all: the importer only
        # renames on CLASH, so an exact .blend spelling seen among the imported
        # SGs is its own material -- an UNTEXTURED "Mat2" beside textured "Mat"
        # has no manifest entry, and without this it would read as "Mat renamed
        # to Mat2" and get repainted with Mat's rebuilt textures. Older
        # manifests lack the key; the entries-only guard above still applies.
        wants |= {
            spell(n)
            for n in manifest.get(ptk.HandoffManifest.SCENE_MATERIALS, [])
            if isinstance(n, str)
        }

        # A material's name clashes with any node's, not only a material's.
        taken = _BlenderSceneImportInternal._taken_before(new_nodes, node_type=None)

        def target_sgs(want: str) -> Dict[str, List[str]]:
            """Shading groups for *want*: exact importer spelling first; else
            Maya's clash rename of it (sibling-safe)."""
            if want in sgs_by_material:
                return {want: sgs_by_material[want]}
            return {
                short: sgs
                for short, sgs in sgs_by_material.items()
                if _BlenderSceneImportInternal._landed_as(short, want, taken)
                and short not in wants
            }

        for entry in entries:
            name = entry.get("name") or "?"
            # What the rebuilt network should END UP called: the source
            # material's own name, in the spelling _rebuild_material asks for.
            desired = (
                _BlenderSceneImportInternal._maya_safe_name(name)
                if entry.get("name")
                else ""
            )
            try:
                want = carried(entry)
                arrived = [sg for sgs in target_sgs(want).values() for sg in sgs] if want else []
                if arrived and not any(cmds.sets(sg, query=True) for sg in arrived):
                    # A slot its object does not use: never the fallback below,
                    # which would give the whole object to it.
                    self.logger.info(f"{name}: no face wears it; left out.")
                    self._purge_orphans(
                        cmds.listConnections([f"{sg}.surfaceShader" for sg in arrived], destination=False) or []
                    )
                    continue
                for line in entry.get("unread") or ():
                    self.logger.info(f"{name}: not read at its source: {line}")
                target = shader_type if shader_type and shader_type != "auto" else MatManifest.shader_for(entry)
                # The node type the rebuild targets, for what it builds with nodes.
                node_type = ShaderConverter.TARGETS.get(target, "")
                takes = partial(MatManifest.builds, node_type)
                placed = ptk.MaterialReading.placement(entry, built=takes)
                # What a name alone tells of the rest, built the same way. Where the
                # shader cannot take one of them as it is, its engine prepares the
                # whole set (an opacity goes into the color map beside it).
                told = ptk.MaterialReading.named_maps(placed["named"])
                prepared = not all(
                    takes(m) and not self._needs_preparing(m["file"]) for m in told if os.path.isfile(m["file"])
                )
                if prepared:
                    placed = ptk.MaterialReading.placement(entry)
                    told = ptk.MaterialReading.named_maps(placed["named"])
                listed = list(placed["named"]) + [m["file"] for m in placed["stated"]]
                missing = [f for f in dict.fromkeys(listed) if not os.path.isfile(f)]
                # The engine opens what it is given: a lost image is built by its path.
                files = [f for f in placed["named"] if prepared and f not in missing]
                maps = list(placed["stated"])
                driven = {m["channel"] for m in maps}
                maps += [m for m in told if m["channel"] not in driven and m["file"] not in files]
                for file in placed["left"]:
                    self.logger.info(
                        f"{name}: {file} is left unwired: it is named for a "
                        "channel a stated map drives."
                    )
                props = entry.get("props") or {}
                if not files and not maps:
                    # Never silent: untextured materials with no explanation
                    # cost a debugging session (live production report on the
                    # mirror direction). A material that never had an image
                    # is its values, and warns of nothing.
                    stays = "is built from its values alone" if props else "stays untextured"
                    unread = list(entry.get("unread") or ())
                    if missing:
                        self.logger.warning(
                            f"{name}: manifest texture file(s) missing on disk, "
                            f"e.g. {missing[0]} -- material {stays}."
                        )
                    elif not props:
                        self.logger.warning(
                            f"{name}: no texture paths resolved during conversion "
                            "-- the .blend's images may be packed into the file "
                            "or need relinking. Material stays untextured."
                        )
                    elif unread:
                        self.logger.warning(
                            f"{name}: none of its images could be placed "
                            f"({len(unread)} not read at its source, e.g. "
                            f"{unread[0]}) -- material {stays}."
                        )
                    if not props:
                        continue
                else:
                    kept = {m["file"] for m in maps}
                    for said, lost in (
                        ("the material names it all the same", [f for f in missing if f in kept]),
                        ("left out", [f for f in missing if f not in kept]),
                    ):
                        if lost:
                            self.logger.warning(
                                f"{name}: {len(lost)} texture file(s) not on disk, "
                                f"e.g. {lost[0]} -- {said}."
                            )
                new_sg = self._rebuild_material(
                    files, name, maps, shader_type=target, props=props, media_home=media_home
                )
                if new_sg is None:  # nothing placed -- keep the FBX material
                    self.logger.warning(
                        f"{name}: no texture classified by filename and no map "
                        "stated in the manifest; keeping the FBX-carried material."
                    )
                    continue
                count = len(files) + len({m["file"] for m in maps})
                # What it was rebuilt from, for the log.
                built = " and ".join(
                    part
                    for part in (f"{count} file(s)" if count else "", "its values" if props else "")
                    if part
                )

                # Primary: transfer members at the SHADING-GROUP level, keyed by
                # the FBX-spelled material name (the importer may rename-on-clash
                # with a digit suffix). Renderable sets are exclusive, so
                # forceElement moves per-face assignments intact -- the Maya
                # analogue of blendertk's slot-level swap.
                replaced, swapped = [], 0
                for old_sg in arrived:
                    members = cmds.sets(old_sg, query=True) or []
                    if members:
                        cmds.sets(members, forceElement=new_sg)
                        swapped += 1
                    old_mats = (
                        cmds.listConnections(
                            f"{old_sg}.surfaceShader",
                            source=True,
                            destination=False,
                        )
                        or []
                    )
                    for old in old_mats:
                        if old not in replaced:
                            replaced.append(old)
                if swapped:
                    # Purge FIRST: the source material's name is only free once
                    # the FBX-carried one it clashed with is gone.
                    self._purge_orphans(replaced)
                    self._claim_material_name(new_sg, desired)
                    self.logger.info(
                        f"Rebuilt material {name} from {built} "
                        f"into {swapped} shading group(s)."
                    )
                    continue

                # Fallback (importer renamed the material): whole-object assign
                # -- the FBX route's rescue; identity only off a USD layer.
                targets = (
                    [
                        node
                        for member in entry.get("objects", [])
                        for node in by_short.get(spell(member), [])
                    ]
                    if carrier != "usd"
                    else []
                )
                if not targets:
                    self._purge_rebuilt(new_sg)  # nothing to attach it to
                    self.logger.warning(
                        f"{name}: no matching shading group or object found."
                    )
                    continue
                cmds.sets(targets, forceElement=new_sg)
                self._claim_material_name(new_sg, desired)
                self.logger.info(
                    f"Rebuilt material {name} from {built} "
                    f"on {len(targets)} object(s) (object-level fallback)."
                )
            except Exception as e:
                self.logger.warning(f"Manifest entry {name} skipped: {e}")
        if str(carrier).lower() != "usd":
            # What the object-level fallback took every face from, and the copy
            # nothing is wired to of a material named as one of Maya's defaults
            # (``standardSurface1``): the importer hangs its groups on Maya's own.
            left = []
            for mat in cmds.ls(new_nodes, materials=True) or []:
                sgs = cmds.listConnections(mat, type="shadingEngine") or []
                if not sgs or (worn.issuperset(sgs) and not any(cmds.sets(sg, query=True) for sg in sgs)):
                    left.append(mat)
            self._purge_orphans(left)

    @staticmethod
    def _needs_preparing(file: str) -> bool:
        """Whether *file*, known by its name alone, holds what no Maya shader
        reads as it is: a DirectX normal map (no node here turns its green)."""
        return ptk.MapFactory.resolve_map_types([file]).get(file) == "Normal_DirectX"

    @staticmethod
    def _engine_network(engine, files: List[str], name: str, media_home: Optional[str], **kwargs) -> Optional[str]:
        """``GameShader.create_network`` from *files*, which are only read.

        The engine writes the images its shader needs beside the ones it is
        given, and a sending scene's are another project's. So it works on
        copies in temp: a node that reads an untouched copy is put back on the
        original, and what the engine wrote moves to *media_home* (default: the
        open project's ``sourceimages``)."""
        import maya.cmds as cmds

        from mayatk.env_utils._env_utils import EnvUtils

        scratch = ptk.TempArtifacts("blender_to_mtk_maps", policy="scoped")
        before = set(cmds.ls(type="file") or ())
        try:
            folder = scratch.dir_path()
            taken: set = set()
            copies: Dict[str, str] = {}
            for file in files:
                copy = ptk.FileUtils.unique_path(folder, *os.path.splitext(os.path.basename(file)), taken=taken)
                shutil.copy2(file, copy)
                copies[os.path.normcase(os.path.abspath(copy))] = file
            node = engine.create_network(list(copies), name=name, **kwargs)
            made = [n for n in cmds.ls(type="file") or () if n not in before]
            for file_node in made:
                plug = f"{file_node}.fileTextureName"
                own = copies.get(os.path.normcase(os.path.abspath(cmds.getAttr(plug) or "")))
                if own:
                    cmds.setAttr(plug, own, type="string")
            BlenderSceneImport._rehome_temp_media(made, media_home or EnvUtils.get_env_info("sourceimages"))
            return node
        finally:
            scratch.cleanup()

    # Seam for tests (stub the GameShader build without live texture prep).
    @staticmethod
    def _rebuild_material(
        files: List[str],
        name: str,
        maps: Optional[List[Dict[str, Any]]] = None,
        shader_type: str = "stingray",
        props: Optional[Dict[str, Any]] = None,
        media_home: Optional[str] = None,
    ) -> Optional[str]:
        """Build a native shader network from *files* (placed by name),
        *maps* (built as stated) and *props* (the values the source's shader
        held beside them); return its shading group, or None where there is
        nothing of the three to build from.

        *shader_type* is ``GameShader``'s own vocabulary -- ``stingray``
        (default), ``open_pbr`` or ``standard_surface`` -- so the bridge exposes
        the engine's existing shader support rather than a second one. Stingray
        is the default because these hand-offs feed a game engine, it matches
        ``GameShader``'s own default, and it is the only family that DECLARES
        its texture slots, so its maps survive the trip back out instead of
        being re-guessed from filenames. ``standardSurface`` remains the
        universal floor: a type this Maya cannot build (openPBR needs a recent
        2025+, Stingray needs the ShaderFX plugin) degrades to it with a NAMED
        warning rather than losing the material. The packed-map config flags
        are enabled per detected map type
        -- they gate each packed map as a desired OUTPUT in ``MapFactory``'s prep
        (MSAO's flag is ``mask_map`` per the registry SSoT).

        *maps* are the entry's maps built as stated (a
        ``ptk.MaterialReading``'s: the image, its channel, the output read, an
        inversion): those this shader takes through nodes, whatever their file
        is named (``MatManifest.builds``), and those no file name places -- a
        texture named after a product, a packed image read by component. Each
        is built on the engine's shader with nodes (:meth:`MatManifest.wire`,
        which resolves a channel to the shader's real attribute via the
        ``ShaderAttributeMap`` SSoT), over whatever a named file put on that
        channel: the reading is what the source held. One this shader cannot
        take is logged, with the shader types that can.

        *files* go through the engine, which may write the images its shader
        needs: into *media_home*, never beside them (:meth:`_engine_network`).
        A stated map's image is read where it lives, and none is written for
        it.

        *props* are a ``ptk.MaterialReading``'s, in the ``pbr`` family's
        vocabulary: each is set on the attribute of the built shader that
        holds it (:meth:`MatManifest.set_values`), after the maps and never on
        an attribute one of them feeds. Values
        alone build a bare shader of the type asked for. An opacity under 1
        asks a StingrayPBS for its transparent graph, the one that holds an
        opacity; it makes no surface shader thin-walled, which is a cutout
        map's.
        """
        import maya.cmds as cmds

        from mayatk.mat_utils._mat_utils import MatUtils
        from mayatk.mat_utils.game_shader import GameShader
        from mayatk.mat_utils.mat_manifest import MatManifest

        flags = {
            "Metallic_Smoothness": "metallic_smoothness",
            "MSAO": "mask_map",
            "ORM": "orm_map",
            "Albedo_Transparency": "albedo_transparency",
            "Emissive": "emissive",
            "Ambient_Occlusion": "ambient_occlusion",
            "Opacity": "opacity",
        }
        kwargs: Dict[str, Any] = {"shader_type": shader_type or "stingray"}
        # The material's files read as one set (`GameShader` reads them so too):
        # a set named for a lobe keeps its `Hero_Coat_Opacity` an Opacity.
        map_types = ptk.MapFactory.resolve_map_types(files)
        for path in files:
            map_type = map_types[path]
            if map_type in flags:
                kwargs[flags[map_type]] = True

        # An opacity only the MANIFEST knows about (a product-named cutout map,
        # which classifies to nothing) still has to be declared before the build:
        # StingrayPBS gets its `opacity` slot from the transparent ShaderFX graph,
        # chosen at creation, so a map built afterwards would find no slot at all
        # and the cutout would arrive fully opaque. The MODE is what carries the
        # declaration -- `GameShader._wants_opacity` confirms a bare `opacity`
        # flag against the texture set (a workflow preset sets that flag as a
        # capability, not as an assertion), and this file is not in the set by
        # then: `MapFactory.prepare_maps` drops every file the filename taxonomy
        # cannot place. Naming the graph IS the assertion. "transparent" is
        # alpha-blend, what the boolean has always resolved to here.
        maps = list(maps or ())
        opacity = any(stated.get("channel") == "opacity" for stated in maps)
        if opacity:
            kwargs["opacity"] = True
            kwargs["opacity_mode"] = "transparent"

        # The same for an opacity only a VALUE states: a StingrayPBS holds one
        # on its transparent graph alone. Asked of that shader only -- to a
        # surface shader the mode means a cutout (thin walls), which a number
        # is not.
        props = dict(props or {})
        see_through = "opacity" in props and ptk.MaterialFamilies.opacity_scalar(props["opacity"]) < 1.0
        # ... and only where no map asked for one: a stated map above, or a
        # file whose name does (the engine picks that graph itself).
        named = kwargs.get("opacity") or kwargs.get("albedo_transparency")
        by_value = see_through and not named and kwargs["shader_type"] == "stingray"
        if by_value:
            kwargs["opacity_mode"] = "transparent"

        # Blender datablock names ("Material.001") are not legal Maya node
        # names -- sanitize for the created network (matching elsewhere uses
        # the manifest strings, so this is cosmetic only).
        safe = _BlenderSceneImportInternal._maya_safe_name(name)

        engine = GameShader(log_level="WARNING")
        build = partial(BlenderSceneImport._engine_network, engine, files, safe, media_home)
        try:
            # No file to place by name (stated maps or values alone): the
            # engine is not asked, which it answers with an ERROR.
            node = build(**kwargs) if files else None
        except RuntimeError as error:
            # openPBRSurface needs a recent Maya 2025+; StingrayPBS needs the
            # ShaderFX plugin. Probed by ATTEMPT rather than by capability query
            # -- StingrayPBS only registers as a node type once the plugin
            # loads, so a pre-flight check would report a false negative.
            if kwargs["shader_type"] == "standard_surface":
                raise
            _logger.warning(
                f"{name}: '{kwargs['shader_type']}' unavailable in this Maya "
                f"({error}); falling back to standardSurface."
            )
            kwargs["shader_type"] = "standard_surface"
            if by_value:
                del kwargs["opacity_mode"]
            node = build(**kwargs)
        if not node and not maps and not props:
            return None

        if not node:
            # No file was placed by name, but the manifest states where these
            # images belong, or what the shader holds -- stand up a bare
            # surface of the REQUESTED type (each setup_* builds its own
            # shading group) rather than dropping them. Falls back the same
            # way the network build above does.
            builders = {
                "open_pbr": lambda: engine.setup_open_pbr_node(safe, opacity),
                "stingray": lambda: engine.setup_stringray_node(
                    safe, opacity_mode="transparent" if opacity or by_value else None
                ),
            }
            builder = builders.get(kwargs["shader_type"])
            node = None
            if builder is not None:
                try:
                    node = builder()
                except RuntimeError as error:
                    _logger.warning(
                        f"{name}: bare '{kwargs['shader_type']}' unavailable "
                        f"({error}); falling back to standardSurface."
                    )
            if not node:
                node = engine.setup_standard_surface_node(safe, opacity)

        node = str(node)
        shader = node
        if cmds.nodeType(node) == "shadingEngine":
            sources = cmds.listConnections(
                f"{node}.surfaceShader", source=True, destination=False
            )
            shader = sources[0] if sources else None

        before = set(cmds.ls(type="file") or ())
        if maps and shader:
            # ``wire`` owns what a stated map needs of this node: the slot it
            # HAS (openPBR's normal is declared on the spec's ``geometryNormal``
            # and Maya 2025's node exposes ``normalCamera``), a bump node for a
            # height map, and a sentence for a channel it has no input for.
            try:
                refused = MatManifest.wire(shader, maps, own_nodes=True)
                for why in refused:
                    _logger.warning(f"{name}: {why}")
                if len(refused) < len(maps):
                    _logger.info(
                        f"{name}: {len(maps) - len(refused)} map(s) built as the "
                        "manifest states them."
                    )
            except Exception as e:  # noqa: BLE001
                _logger.warning(
                    f"{name}: building the manifest's stated maps failed ({e}); "
                    "the maps placed by name are unaffected."
                )

        # One tile of a set is stated for the set: its node reads them all.
        MatUtils.apply_uv_tiling([n for n in cmds.ls(type="file") or () if n not in before])

        if props and shader:
            # After the maps: a value is the shader's wherever none feeds it.
            try:
                MatManifest.set_values(shader, props)
            except Exception as e:  # noqa: BLE001
                _logger.warning(
                    f"{name}: setting the manifest's values failed ({e}); "
                    "the maps are unaffected."
                )

        if cmds.nodeType(node) == "shadingEngine":
            return node
        sgs = cmds.listConnections(node, type="shadingEngine") or []
        return sgs[0] if sgs else None

    @staticmethod
    def _is_wired(node: str) -> bool:
        """True when *node* still DRIVES something.

        ``.message`` does not count. Maya wires every utility node's message plug
        into a default list (``defaultRenderUtilityList1``) purely so the Hypershade
        can enumerate it, and reading that as "still in use" is what kept the
        replaced networks' remap nodes alive: measured on the production module,
        486 orphan ``setRange`` nodes -- all fed by two roughness files, none of them
        reaching a shader -- survived every purge after one round trip.
        """
        import maya.cmds as cmds

        # connections=True pairs them up as [own_plug, other_plug, ...]; the node
        # is wired when any of ITS OWN plugs driving something is not `.message`.
        paired = (
            cmds.listConnections(
                node, source=False, destination=True, connections=True, plugs=True
            )
            or []
        )
        return any(
            paired[i].split(".", 1)[-1] != "message" for i in range(0, len(paired), 2)
        )

    def _purge_orphans(self, materials: List[str]) -> None:
        """Remove replaced materials (their emptied shading groups and
        now-exclusive texture nodes included) once unused.

        Maya's own default material is never one to remove: the importer hangs
        the shading groups of a material of its name on it, so only those go.

        Hygiene only -- every step is best-effort and must never break the
        import.
        """
        import maya.cmds as cmds

        kept = set(cmds.ls(defaultNodes=True) or [])
        for mat in materials:
            try:
                if not cmds.objExists(mat):
                    continue
                sgs = [sg for sg in cmds.listConnections(mat, type="shadingEngine") or [] if sg not in kept]
                if any(cmds.sets(sg, query=True) for sg in sgs):
                    continue  # still assigned somewhere -- keep it
                textures = [
                    n
                    for n in (cmds.listHistory(mat) or [])
                    if n != mat and cmds.nodeType(n) in _REPLACED_NETWORK_NODE_TYPES
                ]
                cmds.delete(list(set(sgs)) + [m for m in (mat,) if m not in kept])
                for node in textures:
                    if cmds.objExists(node) and not self._is_wired(node):
                        cmds.delete(node)
            except Exception as e:  # noqa: BLE001
                self.logger.debug(f"Orphan purge skipped: {e}")

    def _purge_rebuilt(self, sg: str) -> None:
        """Delete an unattachable rebuilt network (SG + its surface material)."""
        import maya.cmds as cmds

        try:
            mats = (
                cmds.listConnections(
                    f"{sg}.surfaceShader", source=True, destination=False
                )
                or []
            )
            self._purge_orphans(mats)
            if cmds.objExists(sg):
                cmds.delete(sg)
        except Exception as e:  # noqa: BLE001
            self.logger.debug(f"Rebuilt-network purge skipped: {e}")


__all__ = ["BlenderSceneImport"]
