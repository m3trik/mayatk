# !/usr/bin/python
# coding=utf-8
"""High-level lightmap baking workflow for Maya -> game engines (Unity-first).

:class:`LightmapBaker` is the *workflow orchestrator*. It owns no low-level bake
or UV logic; it composes the ecosystem primitives into one lightmap pipeline:

* :meth:`UvUtils.create_lightmap_uvs` -- packed, non-overlapping lightmap UV (UV2)
* :meth:`TextureBaker.bake` ``(uv_set=)`` -- Arnold RTT into that set. That is
  the generic bake primitive (``mat_utils.texture_baker``) and is reusable on
  its own; the lightmap workflow lives here, the bake mechanics live there.
* :meth:`ImgUtils.dilate_image` -- gutter fill, from the texels the lightmap UV
  layout actually covers (:meth:`UvUtils.get_uv_triangles` ->
  :meth:`ImgUtils.rasterize_uv_triangles`) rather than from RTT's alpha, which
  ``-extend_edges`` leaves at 1.0 across the whole frame
* :class:`LightmapRecords` -- the scene record a bake leaves: markers, the
  export manifest, and the files they name

**One bake level, and it is real lightmapping.** :meth:`LightmapBaker.bake`
bakes white-card irradiance (lighting only) onto a separate UV channel (index 1)
and records it. The object's full PBR material and its texture UV0 are **kept
untouched** -- the engine composites ``albedo x lightmap``. A per-object map is
self-contained (mesh UV2 samples it directly, any engine); an atlas
additionally carries one scaleOffset rect per object -- per INSTANCE -- on the
marker, applied at sample time (Unity ``lightmapScaleOffset`` / glTF
``KHR_texture_transform``). A small manifest rides the FBX on the shared
``data_export`` carrier (no sidecar file); in Unity, a records-aware
Lightmaps importer reads it and binds the *native* lightmap slots.

:meth:`LightmapBaker.bake` is the whole workflow, the same one the panel runs:
the scene checks, the bake, the record, and a verdict on the result.
:meth:`bake_separated` / :meth:`bake_atlas` are its two bake mechanisms, for a
caller that records the maps itself; :meth:`revert` undoes a bake. A *fused
unlit* level (albedo x lighting flattened onto UV0 behind a stock unlit shader)
was removed: it is not lightmapping, it discards every other map, and it only
ever added a mode to choose wrongly from.

Quality tiers come from :meth:`from_preset` (pythontk ``PresetStore``). HDR EXR
throughout; 8-bit/encoded targets are a later (mostly engine-side) stage. For the
bake primitive alone (no lightmap workflow), use :class:`TextureBaker` directly.
Its panel is tentacle's Lightmap Baker (``slots/tools/lightmap_baker.py``): one Slots
class over this engine and blendertk's.

The workflow itself -- its order, the re-bakes, the cells of an atlas, the file names,
Combine -- is ``ptk.LightmapBakerBase``'s, over the scene
(``ptk.LightmapHost``); this module is Maya's half: what lights, renders, lays out and
writes a map.
"""

import contextlib
import math
import os
import shutil
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

import pythontk as ptk
from pythontk import LightmapBakeResult  # noqa: F401 -- what a bake here returns

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.mat_utils.texture_baker import TextureBaker
from mayatk.mat_utils.bake_sets import LightmapExcludeSet, LightmapIsolateSet
from mayatk.light_utils._light_utils import LightUtils
from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
from mayatk.light_utils.lightmap_baker._probe_placement import ProbePlacement
from mayatk.xform_utils._xform_utils import XformUtils
from mayatk.uv_utils._uv_utils import UvUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.display_utils._display_utils import DisplayUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics


class LightmapBaker(ptk.LightmapBakerBase, ptk.LoggingMixin):
    """Orchestrate the lightmap workflow: check -> bake -> dilate -> record.

    Usage::

        baker = LightmapBaker.from_preset("desktop")          # or (resolution=)
        result = baker.bake(objects)                          # atlas by material
        result.maps                                           # {obj: exr_path}
        # The object keeps its full PBR material; the lightmap rides UV channel 1
        # and the wiring rides the FBX on the data_export carrier -- nothing is
        # destroyed, and baker.revert() clears it (the marker lives on the
        # transform, so revert works across save/reload and from a fresh baker).

    The injected/created :class:`TextureBaker` must emit EXR (the default does);
    the alpha-driven seam dilation depends on Arnold's float RGBA output.
    """

    RECORDS = LightmapRecords
    EXCLUDE_SET = LightmapExcludeSet.SET_NAME
    LOG_NAME = "Script Editor"
    HIDDEN_WHY = ("hidden or templated", "Arnold renders neither")
    LIGHT_DIAL = "intensities"
    UNLIT_FIX = (
        "a NORMALIZED area light at fixture scale bakes ~100x dimmer than its "
        "intensity suggests -- turn Normalize OFF on area lights (per-area emission; "
        "the bake does this automatically for lights the tool authored, so a "
        "normalized light here is hand-made) -- and check lights are "
        "visible/unmuted. StingrayPBS emissive lights a bake only when the "
        "translation guard bridges it to Arnold "
        "(TextureBaker.arnold_translation_guard, on by default)."
    )
    _BEYOND_PRESET = ("device", "baker", "record", "refuse_unlit")

    def __init__(
        self,
        resolution: int = 1024,
        samples: int = 4,
        baker: Optional[TextureBaker] = None,
        gi_depth: int = 4,
        gi_samples: int = 2,
        device: Optional[str] = None,
        include_environment: bool = True,
        denoise: bool = True,
        adaptive: Optional[bool] = None,
        beside_textures: bool = False,
        reflection_probe: bool = True,
        include_scene_lights: bool = True,
        include_hidden_lights: bool = False,
        refuse_unlit: bool = True,
        record: bool = True,
    ):
        super().__init__()
        # Whether a bake records itself in the scene (:meth:`bake` steps 5
        # and 7): off for a measurement -- a light layer, a portability check
        # -- whose maps and probe land in the folder it is given: no marker
        # re-pointed, no record written, no map the scene reads set aside as
        # superseded, no atlas cell written in place. (A legacy marker is
        # still migrated on the way in: lossless, as every bake does.)
        # A layer bake that recorded itself set a scene's real lightmaps
        # aside (2026-10-17).
        self.record = bool(record)
        # Whether a bake whose lights are all off is refused as a mistake
        # (:meth:`preflight`). Off when that is the point: a bake meant to be
        # lit by emission alone (an emission light layer, LightLayerBaker).
        self.refuse_unlit = bool(refuse_unlit)
        # The quality dials (properties below): set later, each reaches the
        # baker that renders; set here, an injected baker keeps its own.
        self._resolution = resolution
        self._samples = samples
        # Which of the scene's lights light a bake (see :meth:`_bake_lights`).
        # Every one, wherever it sits, by default: a room's lights are rarely
        # parented inside what is baked. Off, only the lights in the objects
        # handed to the bake or under them -- the rest are switched off for
        # the bake and handed back as found. The environment answers to
        # ``include_environment`` alone, master or not.
        self.include_scene_lights = bool(include_scene_lights)
        # Switch the hidden lights of that set ON for the bake, and back off
        # after -- a light under a hidden group too, without showing what else
        # the group hides (see :meth:`_switched_on`). Off by default: a hidden
        # light is usually hidden on purpose.
        self.include_hidden_lights = bool(include_hidden_lights)
        # Capture the room each bake lit as a reflection probe too (see
        # :meth:`bake_probe`): what a lightmap cannot hold -- the reflections
        # that are a baked metal's whole look, and the light on everything
        # the bake left out. Its size follows the tier (half the resolution,
        # within :attr:`PROBE_WIDTH_RANGE`).
        self.reflection_probe = bool(reflection_probe)
        # Save each finished map in the folder its material's texture maps
        # live in, named after that texture set, instead of all of them in one
        # output folder (see :meth:`_texture_homes`). A material without file
        # textures has no such folder, so its map falls back to the bake's
        # ``output_dir``.
        self.beside_textures = bool(beside_textures)
        # While a re-bake updates a bake (:meth:`_keeping_folders`), each map
        # it rewrites goes back to the folder it is in -- over the output
        # folder and the texture folders alike (see :meth:`_homes`).
        self._keep_folders = False
        # Denoise every map at the resolution it SHIPS at -- the object's own
        # map, or the atlas cell a tile is shrunk into (see _finish_tile) --
        # with ImgUtils.denoise_image. Arnold's bake path has none of its own
        # (the scene's imagers are off), so a map shipped its sampling noise as-is:
        # measured on a production floor, 9% per texel in the cell, read as
        # splotches in the WebXR preview; denoised, 1.8%. The Blender twin's
        # knob of the same name runs Blender's own denoiser over its bakes.
        self.denoise = bool(denoise)
        # Bake the scene's environment (HDRI skydome) along with its lights.
        # ON is the scene as authored -- the historical behavior. OFF mutes
        # the domes for the duration (see :meth:`_muted_environment`): an HDRI
        # is often a backdrop / look-dev convenience rather than the room's
        # real lighting, and baking it in is a flat ambient lift that cannot
        # be removed afterwards.
        self.include_environment = bool(include_environment)
        # GI quality is a scene render setting, not an RTT flag: without
        # pinning it, every bake runs at Arnold's 1-bounce / 2-sample scene
        # defaults (or whatever the user last rendered with). Multi-bounce
        # indirect is the single biggest lightmap quality lever, so it is a
        # first-class dial here and in the presets.
        self._gi_depth = gi_depth
        self._gi_samples = gi_samples
        # Dependency-injected so tests / callers can swap the bake backend;
        # the default targets the HDR path (Arnold + EXR). An injected
        # baker keeps its own resolution, samples and render_settings until
        # a dial is set (caller's responsibility).
        self.baker = baker or TextureBaker(
            resolution=resolution,
            samples=samples,
            file_format="exr",
            # None -> AUTO, as adaptive's None -> True: the default for a baker
            # made here, while an injected one keeps its own (below).
            device="AUTO" if device is None else device,
            adaptive=True if adaptive is None else adaptive,
            render_settings={
                "GIDiffuseDepth": gi_depth,
                "GIDiffuseSamples": gi_samples,
            },
        )
        if baker is not None:
            # An INJECTED baker keeps its own resolution/samples/render_settings
            # (documented above), but an explicit device= / adaptive= was asked
            # for HERE and the properties read the baker back -- leaving it
            # would make the argument and the property disagree in silence.
            if device is not None:
                self.baker.device = device
            if adaptive is not None:
                self.baker.adaptive = bool(adaptive)
        # One no-lights warning per baker instance (a bake fans out to N
        # single-object passes; warning on each would spam the log).
        self._warned_no_lights = False
        # The scene reads one bake repeats per object, held for that bake
        # only (see :meth:`_cached_reads`); ``None`` outside a bake.
        self._reads: Optional[Dict[str, Dict[str, Any]]] = None
        # The lights the bake in progress renders with (see :meth:`_lighting`);
        # ``None`` outside a bake. The last bake's stay readable for the light
        # audit a verdict on its maps carries.
        self._lit: Optional["LightmapBaker._BakeLights"] = None
        self._last_lit: Optional["LightmapBaker._BakeLights"] = None
        # The recorded lighting rule a re-bake lights by (see :meth:`_lit_as`);
        # ``None``: the switches above and the Scope a bake is handed.
        self._rule: Optional[Dict[str, Any]] = None

    @property
    def device(self) -> Optional[str]:
        """Which device Arnold bakes on -- ``"AUTO"`` (the default: the GPU
        wherever Arnold has one), ``"GPU"``, ``"CPU"``, or ``"SCENE"`` for the
        scene's own setting (the constructor's ``None`` means AUTO, and leaves an
        injected baker's own choice alone). ``AUTO`` is the default because the
        scene's own was the CPU on the production office (saved that way), where
        a scripted bake took 48 minutes for 9 of its 49 objects; the panel always
        defaulted to ``AUTO``. Lives on the baker primitive
        (:meth:`TextureBaker._device_settings`); mirrored here so the workflow
        reads and writes it like ``resolution``, and so an INJECTED baker's own
        choice is what answers."""
        return getattr(self.baker, "device", None)

    @device.setter
    def device(self, value: Optional[str]) -> None:
        self.baker.device = value

    @property
    def adaptive(self) -> bool:
        """Whether a GPU bake spends its samples adaptively: the preset's AA on
        every texel, up to AA x GI samples where the noise needs them. Lives on
        the baker primitive (:meth:`TextureBaker._sampling_settings`, which
        also records what it measured); a CPU bake ignores it. Mirrored here
        like :attr:`device`."""
        return bool(getattr(self.baker, "adaptive", False))

    @adaptive.setter
    def adaptive(self, value: bool) -> None:
        self.baker.adaptive = bool(value)

    @property
    def resolution(self) -> int:
        """The map size in px a bake plans, packs and records by. Set, it
        reaches the baker that renders, as :attr:`device` does."""
        return self._resolution

    @resolution.setter
    def resolution(self, value: int) -> None:
        self._resolution = value
        self.baker.resolution = value

    @property
    def samples(self) -> int:
        """Camera (AA) samples per texel; reaches the baker like
        :attr:`resolution`."""
        return self._samples

    @samples.setter
    def samples(self, value: int) -> None:
        self._samples = value
        self.baker.samples = value

    @property
    def gi_depth(self) -> int:
        """Diffuse bounces (``GIDiffuseDepth``), which the bake baseline
        records; reaches the baker's render settings like :attr:`resolution`."""
        return self._gi_depth

    @gi_depth.setter
    def gi_depth(self, value: int) -> None:
        self._gi_depth = value
        self._set_render_setting("GIDiffuseDepth", value)

    @property
    def gi_samples(self) -> int:
        """Diffuse samples per bounce (``GIDiffuseSamples``); reaches the
        baker's render settings like :attr:`resolution`."""
        return self._gi_samples

    @gi_samples.setter
    def gi_samples(self, value: int) -> None:
        self._gi_samples = value
        self._set_render_setting("GIDiffuseSamples", value)

    def _set_render_setting(self, key: str, value: Any) -> None:
        """*key* in the baker's ``render_settings``, which a stand-in baker
        may not have yet."""
        settings = getattr(self.baker, "render_settings", None)
        if settings is None:
            self.baker.render_settings = settings = {}
        settings[key] = value

    # ------------------------------------------------------------------
    # Quality-tier presets (pythontk PresetStore: built-in + user tiers)
    # ------------------------------------------------------------------

    #: What a preset may carry, by type: the quality dials, then the switches.
    #: The panel's preset template saves exactly these (plus ``packing``, the
    #: panel's choice between :meth:`bake_separated` and :meth:`bake_atlas`,
    #: which no constructor takes), so a preset saved in the panel builds the
    #: same baker through :meth:`from_preset`. The device is deliberately not
    #: one: it names one machine's hardware, and a preset travels.
    PRESET_INT_KEYS: Tuple[str, ...] = (
        "resolution",
        "samples",
        "gi_depth",
        "gi_samples",
    )
    #: The Samples range a panel offers, in this renderer's units: Arnold
    #: camera (AA) samples, squared, so a few hundred is already extreme.
    #: blendertk's counts Cycles paths, in the thousands.
    SAMPLES_RANGE: Tuple[int, int] = (1, 256)
    #: The processors (:attr:`device` values) that sample adaptively: Arnold's
    #: GPU only -- a CPU bake ignores :attr:`adaptive`. Cycles adapts on every
    #: one (blendertk's).
    ADAPTIVE_DEVICES: Tuple[str, ...] = ("AUTO", "GPU")

    @staticmethod
    def preset_store() -> "ptk.PresetStore":
        """Shared store of lightmap quality presets (built-in + user tiers).

        Built-ins ship as JSON in this subpackage's ``presets/`` dir; user
        presets live under the consolidated config root (the same one uitk's
        ``PresetManager`` uses), so headless and GUI paths resolve to one place.
        """
        builtin = os.path.join(os.path.dirname(__file__), "presets")
        return ptk.PresetStore("lightmap", package="mayatk", builtin_dir=builtin)

    @classmethod
    def _unrendered(cls, meshes: List[str]) -> List[str]:
        """Those of *meshes* Arnold renders nothing of, said by name: one HIDDEN or
        TEMPLATED by its own flags, its shape's or an ancestor's -- visibility,
        level-of-detail visibility, a display layer (:meth:`DisplayUtils.is_visible`).

        The Blender bridge's lightmap leg keys on what the FBX carries instead
        (``BlenderLightmapBake._bakeable``: the visibility flag alone -- a mesh a
        display layer hides still ships, and Cycles bakes it).
        """

        def rendered(mesh: str) -> bool:
            # Read from the SHAPE's path up: a shape hidden or templated under
            # a shown transform renders nothing either, and a walk from the
            # transform never reads it. The path is the instance's own.
            try:
                shapes = cmds.listRelatives(
                    mesh, shapes=True, fullPath=True, noIntermediate=True, type="mesh"
                )
                return any(DisplayUtils.is_visible(s) for s in shapes or [mesh])
            except (RuntimeError, ValueError, TypeError):
                return True  # unreadable: this gate saves work, it never costs a bake

        hidden = [m for m in meshes if not rendered(m)]
        if hidden:
            cls.logger.warning(
                "Skipping %d hidden or templated mesh(es): Arnold renders "
                "neither, so it could not bake a map. Show them to bake them: %s",
                len(hidden),
                cls._listed(hidden),
            )
        return hidden

    @classmethod
    def _staying(cls, meshes: List[str]) -> List[str]:
        """*meshes* without those the animation moves: the room, as the bake's render
        and probe read it."""
        moving = set(cls._moving(cmds.ls(meshes, long=True) or [])) if meshes else ()
        if not moving:
            return list(meshes)
        return [m for m in meshes if (cmds.ls(m, long=True) or [m])[0] not in moving]

    # ------------------------------------------------------------------
    # The workflow -- what the panel runs, and what a script should
    # ------------------------------------------------------------------

    #: Said when mtoa cannot be loaded. There is no non-Arnold path: every
    #: lightmap bake renders under an Arnold shader override (the white card),
    #: so TextureBaker would drop to convertSolidTx and then refuse the override.
    _NO_ARNOLD = "Arnold (mtoa) could not be loaded — lightmaps bake with Arnold only."

    # ------------------------------------------------------------------
    # Re-bake Changed -- what changed since the last bake, and only that
    # ------------------------------------------------------------------

    def _out_of_bake(self, ids: Optional[List[str]] = None) -> List[str]:
        """The visible meshes no bake renders, sorted: neither baked nor in
        the Exclude set -- what :meth:`_out_of_render` switches off. Under
        *ids* (long names) when given."""
        static = self._staying(
            cmds.ls(
                LightmapRecords.baked_objects() + LightmapExcludeSet.meshes(),
                long=True,
            )
            or []
        )
        unbaked, _shared = self._unbaked_visible(static)
        if ids is not None:
            wanted = set(ids)
            unbaked = [n for n in unbaked if n in wanted]
        return sorted(unbaked)

    @classmethod
    def _atlas_keys(cls, objects: List[str]) -> Dict[str, str]:
        """``{object: its atlas group}`` -- the objects one atlas holds share a key.

        The key is what the object's primary shading group
        (``MayaLightmapHost.primary_material``) renders, not the node: shading groups
        that shade alike, or whose materials duplicate each other, are one
        group (:meth:`_duplicate_groups`), keyed by the one they fold into.
        So one material in two shading groups (an FBX import's habit) or a
        duplicate of it bakes one atlas, as if the duplicate never existed --
        without touching the shading the exporter reads. ``__no_material__``
        for an object with none.

        The one rule the atlas plan (:meth:`atlas_plan`), the in-place plan
        (:meth:`_in_place_plan`) and the split check (:meth:`_splits`)
        group by. Read over *objects* together: a group is a duplicate only of
        another one among them.
        """
        sgs = {obj: cls.RECORDS.HOST.primary_material(obj) for obj in objects}
        into = cls._duplicate_groups(list(sgs.values())) if cmds is not None else {}
        return {
            obj: into.get(sg, sg) if sg else "__no_material__"
            for obj, sg in sgs.items()
        }

    @classmethod
    def _duplicate_groups(cls, groups: List[Optional[str]]) -> Dict[str, str]:
        """``{duplicate: kept}`` among atlas groups -- shading groups, one entry
        per object in it (``None`` skipped).

        Two groups are one when they shade alike (the same shaders in every
        slot: one material split over two shading groups, as an FBX import
        leaves it) or their materials duplicate each other
        (``MatUtils.find_materials_with_duplicate_textures``). Of groups that
        shade alike, the one more objects are in is kept; a default node is
        never a duplicate.
        """
        counts: Dict[str, int] = {}
        for group in groups:
            if group and cmds.objExists(group):
                counts[group] = counts.get(group, 0) + 1
        if len(counts) < 2:
            return {}
        defaults = set(cmds.ls(defaultNodes=True) or [])
        slots = MatUtils._SG_SHADER_SLOTS + MatUtils._SG_EXTRA_SHADER_SLOTS
        alike: Dict[Tuple, List[str]] = {}
        for group in counts:
            shading = tuple(
                tuple(sorted(MatUtils._sg_shaders(group, slots=(slot,))))
                for slot in slots
            )
            if shading[0]:  # no surface shader: nothing to compare
                alike.setdefault(shading, []).append(group)
        kept: Dict[str, str] = {}
        for members in alike.values():
            members.sort(key=lambda g: (g not in defaults, -counts[g], g))
            kept.update((group, members[0]) for group in members)
        by_shader: Dict[str, str] = {}
        for head in sorted(set(kept.values())):
            by_shader.setdefault(cls._surface_shader(head), head)
        if len(by_shader) > 1:
            found = MatUtils.find_materials_with_duplicate_textures(sorted(by_shader))
            into = {dup: by_shader[k] for k, dups in found.items() for dup in dups}
            for group in kept:
                kept[group] = into.get(cls._surface_shader(group), kept[group])
        return {d: k for d, k in kept.items() if d != k and d not in defaults}

    @classmethod
    def _materials_of(cls, objects: List[str]) -> List[str]:
        """The surface shader most faces of each of *objects* wear, each once."""
        groups = {cls.RECORDS.HOST.primary_material(o) for o in objects} - {None}
        return list({cls._surface_shader(group) for group in groups})

    @staticmethod
    def _surface_shader(group: str) -> str:
        """*group*'s surface shader (the shading group itself when it has none)."""
        return next(iter(MatUtils._sg_shaders(group)), group)

    def _lighting_state(self, scope: Optional[List[str]] = None) -> Dict[str, Any]:
        """The lighting a bake of *scope* renders with, as the bake baseline records it.

        ``ptk.BakeBaseline.lighting_state`` over the lights
        :meth:`_bake_lights` resolves -- the one answer the bake, its probe
        and its refusal read, so the baseline fingerprints exactly the lights
        the maps saw -- each by its transform (:meth:`_light_state`): world
        matrix, keyable values, the file feeding it, and whether it lights the
        bake (on as authored, or switched on by Include Hidden Lights). The
        environment's lights ride apart while :attr:`include_environment`
        takes them in; beside them the setting that changes the light,
        :attr:`gi_depth`, and the rule that chose the lights
        (:meth:`_light_rule`). Read as authored -- call it outside
        :meth:`_lighting`, which switches lights for the bake -- and as the
        scene rests (``XformUtils.at_rest``), where the bake renders: a
        keyed light reads as the maps saw it, whatever frame the scene is on.
        """
        settings = {"gi_depth": int(self.gi_depth)}
        if cmds is None:
            return ptk.BakeBaseline.lighting_state(
                {}, None, settings, rule=self._light_rule([])
            )
        lights: Dict[str, Any] = {}
        environment: Dict[str, Any] = {}
        with XformUtils.at_rest():
            plan = self._bake_lights(scope)
            domes = set(LightUtils.environment_lights())
            on = set(LightUtils.contributing_lights())
            for light in plan.lights:
                lit = light in on or (
                    light in plan.hidden and self._hiding_path(light) is not None
                )
                key, state = self._light_state(light, lit)
                (environment if light in domes else lights)[key] = state
        return ptk.BakeBaseline.lighting_state(
            lights,
            environment if self.include_environment else None,
            settings,
            rule=self._light_rule(lights),
        )

    @staticmethod
    def _light_state(shape: str, lit: bool) -> Tuple[str, Dict[str, Any]]:
        """``(transform, state)`` of one light for :meth:`_lighting_state`.

        The state: the transform's world matrix, every keyable scalar of the
        shape (intensity, color, exposure, normalize, every Arnold dial),
        the files upstream of it (an HDRI), and *lit*.
        """
        parents = cmds.listRelatives(shape, parent=True, fullPath=True) or [shape]
        transform = parents[0]
        values: Dict[str, Any] = {}
        for attr in sorted(set(cmds.listAttr(shape, keyable=True, scalar=True) or [])):
            try:
                value = cmds.getAttr(f"{shape}.{attr}")
            except (RuntimeError, ValueError, TypeError):
                continue
            if isinstance(value, (bool, int, float)):
                values[attr] = value
        files = sorted(
            {
                str(cmds.getAttr(f"{node}.fileTextureName") or "")
                for node in cmds.ls(cmds.listHistory(shape) or [], type="file") or []
            }
            - {""}
        )
        matrix = cmds.xform(transform, query=True, matrix=True, worldSpace=True)
        return transform, {
            "matrix": [float(v) for v in matrix],
            "attrs": values,
            "files": files,
            "on": bool(lit),
        }

    # ------------------------------------------------------------------
    # The reflection probe -- the room the bake lit, as an HDR
    # ------------------------------------------------------------------

    def bake_probe(
        self, maps: Optional[Dict[str, str]] = None, room: List[str] = ()
    ) -> Optional[str]:
        """Capture the room the scene's bake lit as a reflection probe, and record it.

        What a lightmap cannot hold. A lightmap is diffuse irradiance with no
        direction, so a baked METAL -- which has no diffuse -- shows only what
        it reflects, and an object the bake left out (one that moves) is lit
        by nothing of the room at all. Measured on a production soldering
        table against Arnold's render of the same room: under the WebXR
        preview's studio, its metal button housing at 0.12 of Arnold's
        luminance and its unbaked magnifier up to 2.8x too bright; reflecting
        and lit by this probe, 0.62 and 0.65-1.45x (2026-10-03, end to end).

        An equirectangular HDR Arnold renders from one point with this baker's
        own settings (:meth:`TextureBaker.render_panorama`), placed by
        :class:`ProbePlacement` so it holds in any scene the baker meets:

        * **Where.** In open air -- never inside a solid (the middle of what
          is baked is inside the car, the statue or the column standing
          there) nor within 0.3 m of a surface -- over what moves in the room
          the bake makes, else the room's middle, else (an open scene) the
          baked objects that are not its ground; at half the room's height,
          at most 2 m above its floor.
        * **What it reflects onto.** The box its reflections project onto is
          the room around that point, measured from it face by face against
          what the render sees: an open face (no ceiling outdoors, a ground
          with no walls) reads as distant while the rest still project, and
          with every face open the probe is read as distant.
        * **What it sees.** The room is what is baked and the scene's
          :class:`LightmapExcludeSet`. The other visible meshes move, and are
          out of its render as they are out of the bake's
          (:meth:`_out_of_render`) -- a probe that carried them, or their
          shadows, would show them where they no longer are; unbaked meshes
          that surround the bake (a sky dome, a ground nobody baked) are the
          room's surroundings and stay in it, and so does an unbaked instance
          of a baked mesh (the render hides a mesh, and with it every
          instance). Every light is visible to it, an Arnold light too; an
          environment the bake left out (:attr:`include_environment`) is left
          out of it as well.

        A Z-up scene gets no probe: its deliverables (the WebXR preview,
        Unity) read a probe in Y-up axes, and one captured in the scene's
        would reflect the room on its side. Written beside the bake's maps as
        ``<scene>_Probe.exr`` and recorded (:meth:`LightmapRecords.commit_probe`);
        the lightmap manifest carries it into the GLB
        (``ptk.MeshConvert.apply_glb_lightmaps``) and Unity.

        Parameters:
            maps: ``{object: map path}`` this bake wrote; the probe lands in the
                folder most of them did. Default: the folder the scene's
                recorded maps are most found in.
            room: Static meshes no map marks: what a bake left unbaked.

        Returns:
            The probe's path, or ``None`` when nothing is baked, the scene is
            Z-up, or Arnold wrote nothing (logged).
        """
        if cmds is None:
            return None
        # What the render sees: a hidden baked object is no wall, and an
        # isolated one moves (LightmapIsolateSet) -- out of the probe as it is
        # out of every other object's bake.
        isolated = set(cmds.ls(LightmapIsolateSet.meshes(), long=True) or [])
        baked = [
            b
            for b in cmds.ls(LightmapRecords.baked_objects(), long=True) or []
            if b not in isolated and DisplayUtils.is_visible(b)
        ]
        if not baked:
            return None
        if str(cmds.upAxis(query=True, axis=True)).lower() != "y":
            self.logger.warning(
                "No reflection probe: the scene is Z-up, and the WebXR preview "
                "and Unity read a probe in Y-up axes."
            )
            return None
        # The Exclude set is the room too: static, in the bake's render.
        baked += [
            m
            for m in [*LightmapExcludeSet.meshes(), *room]
            if m not in baked and m not in isolated and DisplayUtils.is_visible(m)
        ]
        baked = self._staying(baked)  # what moves is no room: the probe is placed over it
        unbaked, shared = self._unbaked_visible(baked)
        lights = LightUtils.all_lights()
        # Lit as the maps were (:meth:`_lighting` -- inside :meth:`bake`, by
        # what that bake was handed; called alone, by what is baked): an
        # environment the bake left out stays out of its probe, muted for the
        # placement (a muted dome is no sky to see) and the render (no sky lift
        # the maps lack), and so do the lights outside its Scope.
        with self._lighting(baked):
            # An unbaked instance of a baked mesh renders with it, so the
            # probe's rays see it as the room (see _unbaked_visible).
            site = ProbePlacement(baked + shared, unbaked).place()
            if site is None:
                return None
            folder = self._probe_folder(maps)
            if not folder:
                self.logger.warning(
                    "No reflection probe: no folder holds this bake's maps."
                )
                return None
            stem = os.path.splitext(
                os.path.basename(cmds.file(query=True, sceneName=True))
            )[0]
            path = os.path.join(folder, f"{stem or 'untitled'}_Probe.exr")
            if self._staging:  # home at the save, as the maps (_stage)
                path = LightmapRecords._stage(path)
            low, high = self.PROBE_WIDTH_RANGE
            width = max(low, min(high, int(self.resolution) // 2))
            # Their own meshes: a transform would hide its baked children.
            # Out of the render, not only see-through: what moves shades
            # neither the maps nor the room they reflect. ``hide`` stays for a
            # mesh whose visibility is locked: see-through at least.
            moving = self._mesh_shapes(site.hide)
            with self._switched_off(moving, "unbaked mesh"):
                written = self.baker.render_panorama(
                    site.position,
                    path,
                    width=width,
                    hide=moving,
                    # Only when there are any: an injected backend need not
                    # know it.
                    **({"lights": lights} if lights else {}),
                )
        if not written:
            return None
        if self.record:  # a measurement's probe is its own file, recorded nowhere
            LightmapRecords.commit_probe(written, site.position, site.box)
        if site.box is None:
            reflects = "an open scene, read as distant"
        elif site.open_faces:
            reflects = (
                f"projected onto the room, {site.open_faces} open "
                f"face{'s' if site.open_faces > 1 else ''} read as distant"
            )
        else:
            reflects = "projected onto the room"
        self.logger.info(
            "Reflection probe: %s (%d px, %s at %s, %s).",
            os.path.basename(written),
            width,
            site.reason,
            [round(c, 2) for c in site.position],
            reflects,
        )
        for note in site.notes:
            self.logger.info("Reflection probe: %s.", note)
        return written

    @staticmethod
    def _unbaked_visible(baked: List[str]) -> Tuple[List[str], List[str]]:
        """``(unbaked, shared)``: the visible mesh transforms no bake marks --
        what moves, and what a probe lights in full, or what surrounds the
        bake (a dome, a ground) -- and apart, those whose mesh a baked
        transform shares.

        Every instance is a transform of its own (``allPaths``: a plain mesh
        listing names an instanced mesh by its first path alone). The render
        hides a mesh, though, not an instance (``primaryVisibility`` is the
        shape's), so hiding an instance of a baked mesh took its baked twin
        out of the probe: such an instance is never hidden -- it renders, and
        the probe's rays see it with the room.
        """
        marked = set(cmds.ls(baked, long=True) or [])
        meshes = LightmapBaker._mesh_shapes(list(marked))
        baked_meshes = set(cmds.ls(meshes, uuid=True) or []) if meshes else set()
        unbaked: List[str] = []
        shared: List[str] = []
        for shape in (
            cmds.ls(
                type="mesh", dag=True, allPaths=True, noIntermediate=True, long=True
            )
            or []
        ):
            parent = shape.rpartition("|")[0]
            if not parent or parent in marked or not DisplayUtils.is_visible(parent):
                continue
            mesh = (cmds.ls(shape, uuid=True) or [None])[0]
            (shared if mesh in baked_meshes else unbaked).append(parent)
        shared = list(dict.fromkeys(shared))
        return [n for n in dict.fromkeys(unbaked) if n not in shared], shared

    def preflight(self, objects: Optional[List[str]] = None) -> Optional[str]:
        """Why this scene cannot bake *objects* now, or ``None``; fixes what it can on the way.

        Each check was added after a production bake that paid its full cost
        for nothing, and each ran only from the panel until it moved here --
        so a scripted :meth:`bake` skipped all three:

        * **Arnold.** Loaded when it is installed but not yet loaded (mtoa is
          often not auto-loaded); a machine without it is refused, because
          there is no non-Arnold lightmap. An injected baker without
          ``ensure_arnold`` owns its own backend and is not asked.
        * **Authored lights.** A saved scene keeps the authored lights'
          marker but not the session that made them: lights authored before
          per-area emission reopen NORMALIZED and bake ~100x dim, and a manual
          Normalize fix evaporates with every reopen. The tool's OWN lights
          are upgraded (:meth:`LightUtils.upgrade_authored_lights`);
          hand-authored ones are never touched.
        * **All lights off.** Refused only on the unambiguous case: the scene
          HAS lights and not one can contribute. Four correctly configured
          area lights with their transforms hidden is not a look, it is a
          mistake, and it costs a full bake to discover (measured on ROOM_ENV
          2026-08-12: the atlas came back 147x dimmer than the same room's
          previous bake). "No lights at all" is NOT refused: emissive
          materials light an Arnold bake with an empty light list
          (:meth:`TextureBaker.arnold_translation_guard`), so it warns and
          proceeds, and :meth:`bake_verdict` covers a genuinely dead result.
          It reads the lights the bake renders with (:meth:`_bake_lights`),
          not the scene's: with :attr:`include_environment` off the render
          mutes every sky dome, so a visible dome is no light here either
          (hidden fixtures beside a visible HDRI dome were baked at full cost,
          unlit); with :attr:`include_scene_lights` off a light outside the
          Scope is switched off, so it cannot stand in for the Scope's; and
          with :attr:`include_hidden_lights` on a hidden light the bake can
          switch on is a light.

        Both sides of the last check come from :meth:`LightUtils.all_lights`,
        never a local ``ls``: it counts Arnold lights, which
        ``cmds.ls(lights=True)`` does not report at all (probed -- an
        aiAreaLight inherits THlocatorShape, not light). A local query would
        read an Arnold-lit room that still holds one legacy hidden native
        light as "lights exist, none contribute", and refuse the bake it is
        the whole point of this workflow to run.

        Parameters:
            objects: What the bake is handed (``None``: the selection) -- its
                lights are the Scope's own (:meth:`_scope_lights`), all that
                counts with :attr:`include_scene_lights` off.
        """
        ensure_arnold = getattr(self.baker, "ensure_arnold", None)
        if ensure_arnold is not None and not ensure_arnold():
            return self._NO_ARNOLD
        upgraded = LightUtils.upgrade_authored_lights()
        if upgraded:
            self.logger.warning(
                "Upgraded %d authored light(s) to per-area emission "
                "(Normalize off): %s",
                len(upgraded),
                ", ".join(n.rsplit("|", 1)[-1] for n in upgraded),
            )
        plan = self._bake_lights(objects)
        on = set(LightUtils.contributing_lights())
        contributing = [
            light
            for light in plan.lights
            if light in on
            or (light in plan.hidden and self._hiding_path(light) is not None)
        ]
        if plan.lights and not contributing and self.refuse_unlit:
            where = "in the scene" if self.include_scene_lights else "in the Scope"
            self.logger.warning(
                "Bake refused: all %d light(s) %s are hidden or at intensity 0, "
                "so Arnold would render no direct light and the maps would "
                "come back essentially unlit. Visibility is INHERITED -- a light "
                "whose own flag is on is still off under a hidden group. "
                "Include Hidden Lights switches them on for the bake.\n"
                "Lights the bake renders with:\n%s",
                len(plan.lights),
                where,
                self._light_audit(plan),
            )
            return (
                f"Bake skipped: all {len(plan.lights)} light(s) {where} are "
                "hidden or at intensity 0 (see Script Editor)."
            )
        return None
    #: The staging folder's prefix (``ptk.TempArtifacts``: ``<temp>/<prefix>/
    #: <prefix>_<tag>``, so it counts twice). Short on purpose: Arnold writes
    #: each map there under its shape's DAG path, and Maya and Arnold keep to
    #: 260 characters -- ``lightmap_bake`` cost a production room's trays
    #: their maps at 265 (2026-10-15; ``TextureBaker._writable_by_arnold``
    #: names what still cannot fit).
    STAGING_PREFIX: str = "lmb"

    @classmethod
    def map_levels(cls, paths) -> Dict[str, Tuple[float, float]]:
        """``{path: (mean RGB, fraction of channels at the half-float ceiling)}``.

        The measurement behind every "is this bake usable" question
        (:meth:`bake_verdict`). A bake has no correct ABSOLUTE level, so
        measuring the RESULT is the only thing that separates a dark look from
        an unlit scene, or a bright room from a broken unit upstream. Mirror of
        blendertk's, which reads through bpy where this reads through cv2.

        An unreadable map is skipped rather than raised on (and without cv2
        nothing is readable), named in one warning: this runs after a finished
        bake and must never be what loses it. Duplicates collapse, so an atlas
        46 objects share is read once.
        """
        levels: Dict[str, Tuple[float, float]] = {}
        unread: List[str] = []
        for path in sorted(set(paths or ())):
            try:
                img = TextureBaker._read_exr(path)
            except Exception:  # held open, cut short: judged without it
                img = None
            if img is None:
                unread.append(os.path.basename(path))
                continue
            rgb = img[..., :3] if img.ndim == 3 else img
            if rgb.size:
                levels[path] = (
                    float(rgb.mean()),
                    float((rgb >= cls.HALF_FLOAT_MAX).mean()),
                )
        if unread:
            cls.logger.warning(
                "The bake's level check could not read %s; %s.",
                ptk.StrUtils.listed(unread),
                "judged by the other maps" if levels else "no verdict",
            )
        return levels

    def _light_audit(self, plan: Optional["LightmapBaker._BakeLights"] = None) -> str:
        """One line per light the bake renders with: the attrs that decide whether it is lit.

        Attached to the unlit verdict and to the pre-bake refusal so a dark
        result carries its own diagnosis -- intensity, exposure, normalize,
        emitter scale and visibility are exactly the dials a black bake was
        traced to in production, and none of them are visible in the bake
        output itself.

        The lights of *plan* (:meth:`_bake_lights`; default: the last bake's,
        else the scene's as this baker would light it) -- the set the refusal
        counts and the render sees -- with the ones it leaves out named on a
        line of their own, so a light the Scope switched off reads as left
        out rather than as a light that failed.

        ``visible`` is the INHERITED answer
        (:meth:`mayatk.DisplayUtils.is_visible`), the same one
        :meth:`mayatk.LightUtils.contributing_lights` gates the refusal on.
        Reporting the transform's own flag instead would contradict the
        refusal that points here: a light hidden by a grandparent group would
        be listed ``visible=True`` beside a message saying every light is
        hidden.
        """
        if plan is None:
            plan = getattr(self, "_last_lit", None) or self._bake_lights()
        rows = []
        # The same population the refusal counts (Maya's AND Arnold's lights):
        # ``ls(lights=True)`` does not report an aiAreaLight at all, so an
        # Arnold-lit room would be refused over an audit reading "<no lights>".
        for shape in plan.lights:
            try:
                t = cmds.listRelatives(shape, parent=True, fullPath=True)[0]
                sx, sy, _sz = cmds.getAttr(f"{t}.scale")[0]
                bits = [
                    f"intensity={cmds.getAttr(f'{shape}.intensity'):g}",
                    f"scale={sx:g}x{sy:g}",
                    f"visible={DisplayUtils.is_visible(shape, consider_templated_visible=True)}",
                ]
                # mtoa spells these ``ai*`` on a native light and bare on its
                # own light nodes; report whichever the shape carries.
                for label, spellings in (
                    ("exposure", ("aiExposure", "exposure")),
                    ("normalize", ("aiNormalize", "normalize")),
                ):
                    for attr in spellings:
                        if cmds.attributeQuery(attr, node=shape, exists=True):
                            bits.append(f"{label}={cmds.getAttr(f'{shape}.{attr}'):g}")
                            break
                if shape in plan.hidden:
                    bits.append("switched on for the bake (Include Hidden Lights)")
                rows.append(f"  {t.rsplit('|', 1)[-1]}: " + "  ".join(bits))
            except Exception:
                rows.append(f"  {shape}: <unreadable>")
        if not rows:
            rows.append(
                "  <no lights in the scene>"
                if self.include_scene_lights
                else "  <no lights in the Scope>"
            )
        if plan.outside:
            rows.append(
                f"  ({len(plan.outside)} light(s) outside the Scope, switched off "
                "for the bake -- Include Scene Lighting is off: "
                + ", ".join(CoreUtils.leaf_name(s) for s in plan.outside[:8])
                + (" ..." if len(plan.outside) > 8 else "")
                + ")"
            )
        return "\n".join(rows)

    # ------------------------------------------------------------------
    # The bake mechanisms
    # ------------------------------------------------------------------

    def _bake_to_lightmap_uvs(
        self,
        objects: Optional[List[str]] = None,
        output_dir: Optional[str] = None,
        uv_set: Optional[str] = None,
        map_size: Optional[int] = None,
        create_uvs: bool = True,
        size: Optional[Any] = None,
        dilate: bool = True,
        dilate_iterations: Optional[int] = None,
        alpha_threshold: float = 0.05,
        prefix: str = "lightmap_",
        suffix: str = "",
        backend: str = "arnold",
        on_progress: Optional[Callable[[int, int, str], bool]] = None,
        stem: Optional[Any] = None,
        shader: Optional[str] = None,
        batch: bool = False,
        keep_coverage: bool = False,
        claims: Optional[Dict[str, Any]] = None,
        region: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
        in_render: List[str] = (),
    ) -> Dict[str, str]:
        """Bake one HDR map per object into the lightmap (UV2) channel.

        The shared bake core -- UV2 preparation, per-object set targeting, the
        RTT call and alpha-mask dilation. Private because what the map MEANS is
        decided by the caller's ``shader``: :meth:`bake_separated` passes a
        white card and gets lighting-only irradiance, which is the only thing
        this workflow produces.

        Parameters:
            objects: Mesh transforms. Defaults to current selection.
            output_dir: Output directory (created if missing). Defaults to
                ``<scene project texture folder>/lightmaps``
                (:attr:`OUTPUT_SUBDIR`, ``TextureBaker.default_output_dir``).
            uv_set: Lightmap UV set name. Default ``LIGHTMAP_UV_SET``.
            map_size: UV-padding target for ``create_lightmap_uvs``. Defaults
                to ``resolution`` so the gutter matches the bake resolution.
            create_uvs: Ensure a packed lightmap UV2 first (reuses a valid one).
            size: Per-object bake size resolver forwarded to
                :meth:`TextureBaker.bake` -- ``{long_name: px}``,
                ``callable(long_name) -> px``, or ``None`` (every object at the
                full square ``resolution``). :meth:`bake_atlas` passes each
                object's atlas footprint times a bounded supersample, so a map
                that is about to be downscaled into 1/50th of an atlas is not
                rendered at 50x the texels it will keep -- only at the few it
                needs to average its noise down.
            dilate: Edge-pad island gutters, keeping only the texels the
                object's lightmap UV layout fully covers and refilling the
                rest (border slivers, gutters, background) from them. See
                :meth:`_dilate_lightmap` for why the UV layout -- not RTT's
                alpha -- is what separates an island from the edge extension
                baked past its border.
            dilate_iterations: Smooth-averaged gutter ring width in px.
                ``None`` -> scaled to each map's OWN size (an atlas bake gives
                every object its footprint, so one figure for the run would
                over-dilate the small tiles); ``-1`` -> flood the whole
                background with the averaging kernel instead. Either
                way, everything the ring did not reach is then nearest-filled
                (:meth:`ImgUtils.fill_empty_texels`) -- background texels are
                what GPU mip chains average into island edges as dark halos,
                so none may survive.
            alpha_threshold: Coverage cutoff; ``alpha > threshold`` is "baked".
                Below it a texel is treated as background and dilation
                replaces it from its neighbors -- which is also why the
                default is 0.05, not epsilon: unpremultiplying a texel by a
                near-zero alpha multiplies mostly filter noise by up to
                1000x, and one such firefly then spreads through the gutter
                averaging. At 5%+ coverage the recovery is bounded (<= 20x)
                and dominated by real signal.
            prefix: Output filename prefix wrapped around the object name.
            suffix: Output filename suffix (e.g. ``"_Lightmap"`` to follow the
                ``<base>_Lightmap`` texture-set convention). Forwarded to
                :meth:`TextureBaker.bake`.
            backend: Forwarded to :meth:`TextureBaker.bake`; ``"arnold"`` in
                practice. Every caller here passes a white-card *shader*, an
                Arnold override, so without mtoa the primitive drops to
                convertSolidTx and then refuses the bake -- there is no
                non-Arnold lightmap.
            on_progress: Forwarded to :meth:`TextureBaker.bake` -- a
                ``(done, total, name) -> bool`` per-object callback (return
                ``False`` to cancel) so a UI can drive a progress bar.
            stem: Output base-name resolver forwarded to :meth:`TextureBaker.bake`.
                ``None`` defaults to :meth:`_stem_of` (name the lightmap
                after the object's material texture set, e.g.
                ``Plants_Metal_Base_01_Lightmap``, not the long node name).
            shader: Optional bake-time shader override forwarded to
                :meth:`TextureBaker.bake` (Arnold ``-shader``; applies per
                shape being baked, neighbors keep their real materials --
                :meth:`bake_separated` passes its white card through this).
            batch: Share RTT calls between objects (forwarded to
                :meth:`TextureBaker.bake`; measured 7.45x on multi-object
                scenes). With a *shader*, instanced objects still bake one per
                call -- the only place the override is guaranteed to land.
            keep_coverage: Write each map with its island coverage as alpha
                and leave the denoise for later: the map is an atlas TILE,
                about to be shrunk into its cell, and the cell is where both
                belong (see :meth:`_finish_tile`). Off, a map is denoised here
                (:attr:`denoise`) and written opaque -- it ships at this size.
            claims: :meth:`LightmapRecords.claims` -- the file names other
                objects read, which no map of this bake may take (forwarded to
                :meth:`TextureBaker.bake`). ``None`` for maps that are not
                deliverables: an atlas's tiles, baked into a work dir.
            region: ``{long_name: (u0, v0, u1, v1)}`` -- the part of the
                lightmap layout each map covers (:meth:`TextureBaker.bake`'s
                *region*); its coverage is rasterized in that frame. Absent
                objects bake the whole square.
            in_render: Meshes that get no map and light the rest all the same:
                the ones :meth:`bake_atlas` found no lightmap UVs on.

        Returns:
            ``{long_object_name: lightmap_path}`` for each successful bake.
            An object without lightmap UVs is not among them (:meth:`_layouts`).
        """
        if cmds is None:
            self.logger.error("maya.cmds not available; bake aborted.")
            return {}

        # Resolve to bakeable meshes HERE, not just inside TextureBaker.bake: the UV
        # generation and the legacy migration below run first, and handing either a
        # light or a locator is a warning per object for a node that was never going
        # to bake. One definition of bakeable, shared with blendertk's twin.
        objects = TextureBaker.resolve_meshes(objects)
        if not objects:
            self.logger.error("Nothing to bake. Pass objects= or select a mesh.")
            return {}

        # A LEGACY atlas commit (pre rect-binding) squeezed the lightmap UVs
        # into an atlas rect; restore the unit square before baking (else the
        # bake would fill only that fraction of the map), folding the rect into
        # the binding so the object's current map still samples right. No-op
        # on scenes packed by the rect-binding code, which never edits UVs.
        LightmapRecords.migrate_legacy(objects)

        self._warn_if_unlit_scene()

        uv_set = uv_set or UvDiagnostics.LIGHTMAP_UV_SET
        map_size = map_size or self.resolution

        if create_uvs:
            UvUtils.create_lightmap_uvs(
                objects, uv_set=uv_set, map_size=map_size, quiet=True
            )

        # A real scene's lightmap set is not named uniformly: create_lightmap_uvs
        # reuses a pre-existing one under its own name (UV2, lightmapUV, ...).
        # Resolve each object's actual set so the bake targets the right channel
        # per object instead of a single hardcoded name.
        targets, _without = self._layouts(objects, uv_set)
        if not targets:
            return {}

        # Every target in the render of every other's: a bake's whole list
        # reaches here once, whether its maps ship apart or as one atlas --
        # save the isolated ones (:class:`LightmapIsolateSet`), each baked in
        # a pass of its own and out of every other pass's render.
        passes, isolated = self._isolation_passes(list(targets))
        result: Dict[str, str] = {}
        done_before = 0
        cancelled = False

        def tick(done: int, _total: int, name: str) -> bool:
            # One count across the passes, so a progress bar runs once.
            nonlocal cancelled
            keep = on_progress(done_before + done, len(targets), name)
            cancelled = cancelled or keep is False
            return keep

        # The scene's lights as this bake renders them (:meth:`_lighting`):
        # already set by the entry point that was handed the Scope, else set
        # here from the meshes (and what is under them).
        with self._lighting(objects):
            for members, keep in passes:
                if cancelled:
                    break
                with self._out_of_render([*objects, *in_render], isolated, keep):
                    result.update(
                        self.baker.bake(
                            members,
                            output_dir=output_dir,
                            prefix=prefix,
                            suffix=suffix,
                            backend=backend,
                            uv_set={m: targets[m] for m in members},
                            on_progress=(
                                tick
                                if on_progress is not None and len(passes) > 1
                                else on_progress
                            ),
                            # Name the lightmap after the object's material
                            # texture set by default (a callable -- the real
                            # materials stay assigned even during a
                            # shader-override bake, so it resolves correctly).
                            stem=stem if stem is not None else self._stem_of,
                            size=size,
                            # The card the receiver shows the bake: its
                            # camera's alone, so its own bounces keep their
                            # real materials (TextureBaker's camera_shader --
                            # as an override, a concave object lit itself as
                            # if it were white).
                            camera_shader=shader,
                            batch=batch,
                            # The earlier passes' maps are taken: a door that
                            # shares its cabinet's texture set would otherwise
                            # be given -- and overwrite -- the cabinet's name.
                            claims=self._claimed_by(claims, result),
                            # Only when there is one: an injected backend need
                            # not know it.
                            **({"region": region} if region else {}),
                        )
                        or {}
                    )
                done_before += len(members)

        if dilate and result:
            # Each map finished -- denoised, its seams grown, the rest filled
            # -- once every render is done: seconds a map at 2K (0.3 s at 512,
            # 0.9 s at 1K, 5.3 s at 2K, measured), so each is reported, as a
            # render is. Not stopped there: a render can already stand where
            # the map its object reads stood (an unsaved bake's session copy),
            # so a map rendered is a map finished; a cancel then stops only
            # what would follow (the reflection probe).
            for i, (name, path) in enumerate(list(result.items())):
                if on_progress is not None:
                    on_progress(
                        i, len(result), f"{CoreUtils.leaf_name(name)} (finishing)"
                    )
                try:
                    self._dilate_lightmap(
                        path,
                        alpha_threshold,
                        dilate_iterations,
                        uv_triangles=self._in_region(
                            self._lightmap_uv_triangles(name), (region or {}).get(name)
                        ),
                        denoise=self.denoise and not keep_coverage,
                        keep_coverage=keep_coverage,
                    )
                except Exception as e:  # never fail the whole bake on one image
                    self.logger.warning("Dilation skipped for %s: %s", path, e)

        return result

    def _layouts(
        self, objects: List[str], uv_set: str
    ) -> Tuple[Dict[str, str], List[str]]:
        """``({object: its lightmap UV set}, [objects without one])``, the
        latter named in the log (``ptk.BakeBaseline.layouts``)."""
        rows = []
        for obj in objects:
            shape = NodeUtils.get_shape(obj)
            sets = cmds.polyUVSet(shape, query=True, allUVSets=True) or []
            rows.append((obj, UvDiagnostics.find_lightmap_uv_set(shape, sets), sets))
        return ptk.BakeBaseline.layouts(rows, uv_set, self.logger)

    def bake_separated(
        self,
        objects: Optional[List[str]] = None,
        output_dir: Optional[str] = None,
        prefix: str = "lightmap_irr_",
        batch: bool = True,
        **kwargs,
    ) -> Dict[str, str]:
        """Bake a **lighting-only** (white-card) irradiance lightmap per object.

        THE bake: albedo stays on UV1, the lightmap on UV2 holds lighting only,
        to be combined ``albedo x lightmap`` by Unity's built-in lightmap system
        or a custom shader.

        Mechanism: the bake runs with a true-white Lambert card (Kd = 1) passed
        as Arnold's ``-shader`` override, so each map captures diffuse
        irradiance normalized to white albedo (Phase 0b measured white-card
        beats divide-by-albedo, which is catastrophic on dark albedo). The
        override applies **per shape being baked** (measured, mtoa 5.4.5):
        every other object in the render -- baked, baked before or excluded;
        what moves is out of it (:meth:`_out_of_render`) -- keeps its real
        material during that shape's render, so indirect light carries the true scene
        albedo/color (correct bounce energy, color bleed, emissive/transparent
        neighbors), with **no material swapping at all** -- the scene's shading
        is never touched. The only white-normalized term left is an object's
        own self-interreflection. Everything else -- UV2 generation, per-object
        set targeting, alpha-mask dilation -- is the shared
        :meth:`_bake_to_lightmap_uvs` core.

        Extra ``**kwargs`` are forwarded to that core (``uv_set``, ``map_size``,
        ``create_uvs``, ``dilate``, ``suffix``, ``stem``, ...). ``batch``
        defaults to True: the UNINSTANCED objects share as few RTT calls as
        their UV sets and sizes allow (measured 7.45x over per-object calls;
        falls back automatically on colliding filenames), while every
        INSTANCED object bakes in a call of its own, the only place the white
        card is guaranteed to land (:meth:`TextureBaker.bake`).

        The objects go through :meth:`bake_targets`, so a member of the
        scene's :class:`LightmapExcludeSet` gets no map (it still lights the
        rest). No map takes a file name another object reads
        (:meth:`LightmapRecords.claims`); an object's own map keeps its name.
        With :attr:`beside_textures`, or under a re-bake that keeps folders
        (:meth:`_keeping_folders`), the maps are baked into a swept work dir
        and each is then placed in its own folder (:meth:`_homes`),
        *output_dir* taking any object without one -- placed, not baked
        there, so a bake that fails partway leaves no stray file in a texture
        folder.

        Returns:
            ``{long_object_name: lightmap_path}`` for each successful bake.
        """
        if cmds is None:
            self.logger.error("maya.cmds not available; bake aborted.")
            return {}

        # Resolved before the white card is created so a selection with nothing
        # bakeable in it doesn't leave a stray card node behind. What was
        # handed stays the Scope its lights are read from (:meth:`_lighting`).
        scope = cmds.ls(selection=True, long=True) if objects is None else objects
        objects = self.bake_targets(scope)
        if not objects:
            self.logger.error("Nothing to bake. Pass objects= or select a mesh.")
            return {}
        claims = LightmapRecords.claims()
        with self._cached_reads(), self._lighting(scope):
            homes = self._homes(objects)
            # A recorded bake places its maps itself, in the session until the
            # save (_place_unpacked): never rendered onto a file the scene on
            # disk reads.
            if homes is None and not self._staging:
                return self._bake_white_card(
                    objects,
                    output_dir=output_dir,
                    prefix=prefix,
                    batch=batch,
                    claims=claims,
                    **kwargs,
                )

            output_dir = output_dir or self.baker.default_output_dir(self.OUTPUT_SUBDIR)
            with ptk.TempArtifacts(self.STAGING_PREFIX, policy="scoped") as tmp:
                baked = self._bake_white_card(
                    objects,
                    output_dir=tmp.dir_path(),
                    prefix=prefix,
                    batch=batch,
                    claims=claims,
                    **kwargs,
                )
                # Moved out before the work dir is swept on exit.
                placed = self._place_unpacked(
                    {name: (path, None) for name, path in baked.items()},
                    output_dir,
                    homes,
                    claims=claims,
                )
            return {name: path for name, (path, _rect) in placed.items()}

    def _bake_white_card(self, objects: List[str], **kwargs) -> Dict[str, str]:
        """Bake *objects* under a fresh white card; the card never outlives it.

        The bake itself behind :meth:`bake_separated` (which decides where the
        maps end up) and :meth:`bake_atlas`'s tiles (which are packed first):
        :meth:`_bake_to_lightmap_uvs` with the card as the per-shape shader
        override, torn down with the shading group it made. *kwargs* go to that
        core (``output_dir``, ``prefix``, ``batch``, ...). The selection is
        left as found: the new card took it, and deleting the card after left
        nothing selected.
        """
        with CoreUtils.preserved_selection():
            card = self._create_white_card()
            try:
                return self._bake_to_lightmap_uvs(objects, shader=card, **kwargs)
            finally:
                self._delete_white_card(card)

    def _delete_white_card(self, card: str) -> None:
        """Delete the bake's card WITH the shading group assigning it made.

        The card normally rides the bake through ``TextureBaker``'s temporary
        ray switches (``camera_shader``), which take it with them; the
        override fallback (no ``aiRaySwitch``) wears it by assignment
        (``TextureBaker._forced_shader`` -> ``MatUtils.assign_mat``), which
        wraps it in a shading group; deleting the lambert alone left that
        group behind, empty and shaderless, one more per bake (the production
        room held three: ``lm_whitecardSG`` .. ``SG2``). A group that
        still holds members is KEPT and reported, and so is the card itself:
        a restore that did not land must not leave faces with no material at
        all -- nor in a group whose shader was deleted out from under it.
        """
        if not cmds.objExists(card):
            return
        groups = list(
            dict.fromkeys(
                cmds.listConnections(f"{card}.outColor", type="shadingEngine") or []
            )
        )
        kept = False
        for sg in groups:
            if not cmds.objExists(sg):
                continue
            members = cmds.sets(sg, query=True) or []
            if members:
                self.logger.warning(
                    "The bake's white card still holds %d member(s) of %s after "
                    "the restore; kept so they are not left unassigned: %s",
                    len(members),
                    sg,
                    ", ".join(members[:5]),
                )
                kept = True
                continue
            infos = cmds.listConnections(f"{sg}.message", type="materialInfo") or []
            cmds.delete([sg] + infos)
        if not kept:
            cmds.delete(card)

    @staticmethod
    def _create_white_card() -> str:
        """A true-white Lambert (Kd = 1) for the ``-shader`` override bake.

        Maya lambert's ``.diffuse`` (Kd) defaults to 0.8: left alone, the
        "white" card is an 80% gray card and every lighting-only map bakes
        ~20% dark (measured 0.8006). Never assigned to anything -- it rides
        the bake as a per-shape render override; the caller deletes it after.
        """
        mat = MatUtils.create_mat("lambert", name="lm_whitecard")
        cmds.setAttr(f"{mat}.color", 1, 1, 1, type="double3")
        cmds.setAttr(f"{mat}.diffuse", 1.0)
        return mat

    @classmethod
    def _texture_set(cls, obj: str) -> Optional[Tuple[str, str]]:
        """``(stem, folder)`` of *obj*'s existing texture set, or ``None``.

        The stem (e.g. ``Plants_Metal_Base_01``) is what a baked lightmap is
        named after (``<base>_Lightmap``) instead of the object's often long,
        import-namespaced node name; the folder is where
        :attr:`beside_textures` puts it. One answer for both, so a map never
        takes its name from one texture set and its folder from another.
        Strips the map-type suffix (``_BaseColor`` / ``_Normal`` / …) via
        ``ptk.MapFactory.get_base_texture_name`` -- the same helper
        ``game_shader`` uses.

        The vote is :meth:`MapFactory.dominant_texture_set`, the one rule
        blendertk's twin uses too: only a real MATERIAL MAP votes (an
        environment cube once named a production bake ``diffuse_cube_LightMap``),
        and the majority set wins, so neither a stray map nor the order Maya
        lists them in decides. Maya's own bundled textures are dropped up
        front: its install tree is no place to write a map.

        Returns ``None`` when nothing qualifies, so the bake falls back to the
        object leaf name -- unique per object, and therefore always safer than
        a shared one.
        """
        try:
            paths = MatUtils.get_texture_paths(
                objects=[obj], absolute=True, exclude_bundled=True
            )
        except Exception as error:
            cls._went_without(
                obj, "its texture paths", "its map is named for the object", error
            )
            return None
        return ptk.MapFactory.dominant_texture_set(paths or [])

    @classmethod
    def _texture_set_stem(cls, obj: str) -> Optional[str]:
        """Base name of *obj*'s texture set (:meth:`_texture_set`), or ``None``."""
        found = cls._texture_set(obj)
        return found[0] if found else None

    def _texture_set_of(self, obj: str) -> Optional[Tuple[str, str]]:
        """:meth:`_texture_set`, read once per bake (:meth:`_cached_reads`)."""
        return self._cached("texture_set", obj, self._texture_set)

    def _stem_of(self, obj: str) -> Optional[str]:
        """The stem of :meth:`_texture_set`, read once per bake
        (:meth:`_texture_set_of`) -- the default map name."""
        found = self._texture_set_of(obj)
        return found[0] if found else None

    def _texture_homes(self, objects: List[str]) -> Dict[str, str]:
        """``{object: folder}`` -- where :attr:`beside_textures` puts each map.

        The folder of the object's texture set (:meth:`_texture_set`), so
        ``<set>_Lightmap.exr`` lands beside ``<set>_BaseColor.png``. Only a
        folder that exists on THIS machine qualifies: a texture path that
        resolves nowhere (another drive, a moved library) must not have a bake
        create it. Nor one outside the scene's PROJECT
        (:meth:`LightmapRecords.project_root`): a texture library two projects
        share would take both projects'
        lightmaps under one name, each bake replacing the other's -- a
        production soldering assembly's room maps beside another project's
        room textures, where that project's own room lightmap lives, and a
        PLAYGROUND bake's table atlas in the soldering project (2026-10-03).
        An object without one is left out, and its map takes the bake's
        ``output_dir``.

        Read BEFORE the bake: during it an instanced target wears the white
        card (``TextureBaker._forced_shader``), and a query then would find
        the card's (absent) textures.
        """
        project = LightmapRecords.project_root() or ""
        homes: Dict[str, str] = {}
        for obj in objects:
            found = self._texture_set_of(obj)
            if (
                found
                and os.path.isdir(found[1])
                and ptk.FileUtils.is_under(os.path.abspath(found[1]), project)
            ):
                homes[obj] = found[1]
        if len(homes) != len(objects):
            self.logger.info(
                "Beside textures: %d of %d object(s) have no texture folder on "
                "disk inside the project; their maps go to the output folder.",
                len(objects) - len(homes),
                len(objects),
            )
        return homes

    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Engine consumption (lighting-only -> keep maps + metadata bridge)
    # ------------------------------------------------------------------

    #: Bake sizes are rounded UP to a multiple of this so near-equal cells
    #: share one ``arnoldRenderToTexture`` call. One RTT call carries one
    #: resolution, and a call costs a full scene translation (measured 19.1s in
    #: a production room) against ~0.11ms per sample-texel -- so paying a few
    #: percent more texels to halve the number of translations is the trade
    #: that wins. Instanced copies of one mesh have equal area anyway and land
    #: in a single call regardless.
    _ATLAS_BAKE_QUANTUM: int = 32

    #: How many times its cell, per axis, an atlas tile is rendered at (never
    #: above :attr:`resolution`) before the assembler's INTER_AREA resize
    #: takes it down into the cell. A bake runs no imager, so Arnold denoises
    #: nothing, and a tile rendered AT its cell keeps every sample's noise at
    #: full strength; the shrink averages it first, and :attr:`denoise` then
    #: works on what survives, at the cell (:meth:`_finish_tile`).
    #: Measured on a production room at 1024 / 4 samples, with two AA seeds
    #: so the difference is pure sampling noise: a floor cell's shadow carried
    #: 21.9% relative noise rendered at the cell, 15.2% at 2x and 9.5% at 4x.
    #: At the cell it read as splotches in the WebXR preview. The cost is the
    #: square of this over the plan's own texels, and never more than a full
    #: map per object.
    #:
    #: The rays the shrink averages are not wasted: they buy what the same
    #: rays spent as camera samples at the cell would (at one budget per
    #: SHIPPED texel, 4x at AA 8, 2x at AA 16 and 1x at AA 32 baked 2.18 /
    #: 2.10 / 1.98% shadow noise). 2x, not the 4x it was, since the tiers
    #: bake four bounces (2026-10-01): on a production floor at AA 4 / GI 4,
    #: 4x took 75 s for 0.39% shadow mottle and 2x 22 s for 0.52%, under a
    #: third of the time for a third more mottle. What the budget IS, and
    #: where it goes, is the texture baker's
    #: (:meth:`TextureBaker._sampling_settings`).
    _ATLAS_SUPERSAMPLE: int = 2

    def bake_atlas(
        self,
        objects: Optional[List[str]] = None,
        output_dir: Optional[str] = None,
        prefix: str = "",
        suffix: str = "_Lightmap",
        **kwargs,
    ) -> Dict[str, Tuple[str, List[float]]]:
        """Bake a material-atlased lighting-only lightmap set -- plan first, then bake to plan.

        The whole "Atlas by Material" path in one call, and the one to prefer
        over :meth:`bake_separated` + :meth:`pack_atlas`. The layout depends
        only on **surface area and material assignment**, both known before a
        single ray is traced, so the plan is computed up front and each object
        is baked at a size derived from the pixel footprint it will occupy.
        Baking every object at the full atlas resolution and then downscaling
        it -- what the two-call form does -- spends N times the rays on the
        objects that share an atlas, which are exactly the ones whose maps
        shrink most: measured in a production room (Arnold, 8 objects), bake
        time is 19.1s of scene translation per RTT call plus ~0.11ms per
        sample-texel on the CPU, so 50 objects sharing a 1024 atlas at 4
        samples cost ~6.7 HOURS baked full-size.

        Not all of those rays are waste, though: the downscale into the cell
        averages this path's sampling noise -- a bake runs no imager, so Arnold
        denoises nothing (blendertk's twin bakes to the bare plan because its
        Cycles bakes go through Blender's denoiser). Tiles baked AT their cell
        shipped 2.3x the shadow noise of the full-size bake and read as
        splotches in the WebXR preview, so each tile renders at
        :attr:`_ATLAS_SUPERSAMPLE` times its cell, never above a full map
        (:meth:`_plan_bake_sizes`): exactly the old path's noise for every cell
        spanning at least 1/:attr:`_ATLAS_SUPERSAMPLE` of the atlas, that same
        per-texel noise for every smaller one (the old path over-served those),
        and a fraction of its rays. What survives the shrink is then denoised
        at the cell (:attr:`denoise`, :meth:`_finish_tile`): each tile is baked
        with its island coverage for that.

        The lightmap UVs are built here rather than inside the bake, and
        BEFORE the plan: the plan sizes and shapes each cell from the layout
        that renders, and a layout built after it -- none before, or one that
        failed ``UvDiagnostics.is_bakeable_lightmap`` -- was planned from the
        layout it replaced (a missing one assumed :attr:`_UNWRAP_FILL`
        covered; a rebuilt one squeezed into a cell shaped for a stretch it no
        longer has). Nothing in the build needs the plan: the islands' gutter
        is a fixed fraction of the layout (``UvUtils.calculate_uv_padding``,
        normalized), whatever map it is built for. A mesh that already has a
        valid lightmap set keeps it (``create_lightmap_uvs`` reuses rather
        than repacks), exactly as the per-object path does -- an artist's
        tuned unwrap is not this method's to throw away.

        Intermediates never reach *output_dir*: the per-object tiles are baked
        into a tracked temp dir and only the finished maps are placed, so a
        bake cannot litter a project's texture folder with files the caller has
        no use for. Anything the pack could not consolidate (cv2 missing, a
        group that failed) is still moved out of the work dir before it is
        swept -- a finished bake is never lost to a packing problem. With
        :attr:`beside_textures` the atlases are packed in the work dir too and
        each is placed in its material group's texture folder
        (:meth:`_texture_homes`), *output_dir* taking a group without one.

        **Part of a group** already in an atlas -- a Selected bake of some of
        its objects, or :meth:`rebake_changed`'s -- is written back into the
        cells those objects own in it (:meth:`_in_place_plan`,
        :meth:`_pack_in_place`): baked at its cell's size, the atlas read,
        their cells replaced, the seams they share with the rest stitched
        one-sided, and every other object's texels kept. So each material
        keeps ONE atlas at one texel density. A target that no longer fits
        its cell (its atlas extent drifted past :attr:`_IN_PLACE_TOLERANCE`),
        one new to the group, an atlas baked before cells were recorded or
        split by an earlier partial bake: the WHOLE group re-bakes into a
        fresh layout instead, logged with why, once -- the next partial bake
        goes in place. A member that cannot bake now (hidden, excluded)
        keeps reading the old atlas, and the rest take the next free name.

        The plan resolves through :meth:`bake_targets`, so members of the
        scene's :class:`LightmapExcludeSet` take no cell (they still light the
        rest). Extra ``kwargs`` are forwarded to the bake core
        (:meth:`_bake_to_lightmap_uvs`). *prefix* / *suffix* name both the
        tiles and the atlas. Returns :meth:`pack_atlas`'s
        ``{object: (atlas_path, rect)}``.
        """
        return self._bake_atlas(
            objects, output_dir=output_dir, prefix=prefix, suffix=suffix, **kwargs
        ).packed

    def _bake_atlas(
        self,
        objects: Optional[List[str]] = None,
        output_dir: Optional[str] = None,
        prefix: str = "",
        suffix: str = "_Lightmap",
        intensity: float = 1.0,
        **kwargs,
    ) -> "LightmapBaker._AtlasBake":
        """:meth:`bake_atlas`, with what :meth:`bake` records beside the maps.

        *intensity* is scaled into what this writes, once: an atlas laid out
        anew after it is written, a cell written in place as its tile before
        it lands -- the atlas around it carries it already.
        """
        done = self._AtlasBake()
        if cmds is None:
            self.logger.error("maya.cmds not available; bake aborted.")
            return done

        # What was handed stays the Scope its lights are read from (:meth:`_lighting`).
        scope = cmds.ls(selection=True, long=True) if objects is None else objects
        targets = self.bake_targets(scope)
        if not targets:
            self.logger.error("Nothing to bake. Pass objects= or select a mesh.")
            return done
        # The layouts are settled BEFORE the plan reads them: the plan sizes
        # and shapes each cell from the lightmap layout that renders. A LEGACY
        # atlas marker's squeezed UVs would plan every tile from its cell's
        # fraction of the layout (see _bake_to_lightmap_uvs, which runs the
        # same migration), and a layout built here -- none before, or one that
        # failed the bakeable check -- is not the one there was to plan from.
        LightmapRecords.migrate_legacy(targets)
        uv_set = kwargs.pop("uv_set", None) or UvDiagnostics.LIGHTMAP_UV_SET
        create_uvs = kwargs.pop("create_uvs", True)
        if create_uvs:
            UvUtils.create_lightmap_uvs(
                targets, uv_set=uv_set, map_size=self.resolution, quiet=True
            )
        # One without a layout takes no cell, and stays in the render.
        layouts, without = self._layouts(targets, uv_set)
        targets = list(layouts)
        if not targets:
            return done

        output_dir = output_dir or self.baker.default_output_dir(self.OUTPUT_SUBDIR)
        claims = LightmapRecords.claims()
        with self._cached_reads(), self._lighting(scope), contextlib.ExitStack() as held:
            homes = self._homes(targets)
            # Part of a group already in an atlas goes back into the cells it
            # owns there; a group that cannot re-bakes whole (_in_place_plan).
            placing = (
                self._in_place_plan(
                    targets,
                    intensity=intensity,
                    folders=self._bake_folders(targets, output_dir, homes),
                )
                if self.record
                else self._InPlacePlan()  # a measurement writes no file the scene reads
            )
            for name, why in placing.repack.items():
                self.logger.info("%s: re-packed whole -- %s", name, why)
            if placing.expand:
                extra, hidden, excluded, moving = self._targets(placing.expand)
                hidden = hidden + moving
                if hidden or excluded:
                    self.logger.warning(
                        "%d member(s) of an atlas that re-packs whole cannot bake "
                        "now (hidden, or in the Exclude set) and keep reading it, "
                        "so the rest of their group takes the next free name: %s",
                        len(hidden) + len(excluded),
                        ", ".join(o.rsplit("|", 1)[-1] for o in hidden + excluded),
                    )
                if extra:
                    LightmapRecords.migrate_legacy(extra)
                    if create_uvs:
                        UvUtils.create_lightmap_uvs(
                            extra, uv_set=uv_set, map_size=self.resolution, quiet=True
                        )
                    layouts, missing = self._layouts(extra, uv_set)
                    extra, without = list(layouts), without + missing
                    if homes is not None:
                        homes.update(self._homes(extra) or {})
                    targets = targets + extra
            done.repacked = dict(placing.repack)
            in_place = set(placing.placed)
            rest = [t for t in targets if t not in in_place]
            # Laid out anew, the layouts that are this bake's to move are
            # re-laid to their cells before anything is sized from them -- not
            # by a measurement, which edits nothing the scene keeps.
            plan = self.atlas_plan(rest, refit=bool(self.record)) if rest else {}
            if plan and self.record:
                # Each re-laid layout's snapshot is held until the bake ends:
                # one whose map did not land (a cancel, a failed render) goes
                # back to the layout the map it keeps was baked on.
                snapshots: Dict[str, Any] = {}
                held.callback(self._settle_layouts, snapshots, done.packed)
                refit = self._fit_layouts(plan, held=snapshots)
                if refit:
                    self.logger.info(
                        "Re-laid %d lightmap layout(s) to fill their cells: %s",
                        len(refit),
                        ", ".join(o.rsplit("|", 1)[-1] for o in refit),
                    )
                # Planned again from the layouts as they now are: a layout of
                # few islands fills fewer pages than its cell holds (six cube
                # faces, four to a page), and one left as it was (refused, or
                # no denser) never took its planned shape.
                plan = self.atlas_plan(rest)
            planned = [n for entries in plan.values() for n, _r in entries]
            planned += placing.placed
            sizes = self.plan_sizes(plan)
            for obj in placing.placed:
                row0, row1, col0, col1 = ptk.ImgUtils.atlas_pixel_rects(
                    [placing.entries[obj]["cell"]], self.resolution
                )[0]
                sizes[obj] = (max(1, col1 - col0), max(1, row1 - row0))
            bake_sizes = self._plan_bake_sizes(sizes)
            regions = self._plan_regions(bake_sizes)

            with ptk.TempArtifacts(self.STAGING_PREFIX, policy="scoped") as tmp:
                baked = self._bake_white_card(
                    planned,
                    output_dir=tmp.dir_path(),
                    prefix=prefix,
                    batch=kwargs.pop("batch", True),
                    suffix=suffix,
                    uv_set=uv_set,
                    create_uvs=False,  # built above, at each object's own size
                    in_render=without,
                    size=bake_sizes,
                    region=regions,
                    # Tiles, not deliverables: each keeps its coverage for the
                    # pack, which denoises it at the cell it ships in. (Still
                    # named after its texture set: a group the pack cannot
                    # consolidate ships its tiles as they are.)
                    keep_coverage=True,
                    **kwargs,
                )
                if not baked:
                    return done
                # A fork names its copy against these claims, read before it
                # existed: each name taken is recorded in them (and in *taken*)
                # before the next fork or pack_atlas names anything.
                taken: set = set()
                for atlas, objs in placing.in_place.items():
                    tiles = {o: baked[o] for o in objs if o in baked}
                    if not tiles:
                        continue
                    try:
                        written = self._write_in_place(
                            atlas, tiles, placing, intensity, regions, claims, taken
                        )
                    except Exception as e:  # held open, unreadable: keep the old
                        self.logger.error(
                            "%s could not be written in place (%s); %s keep the "
                            "map they had.",
                            os.path.basename(atlas),
                            e,
                            ", ".join(o.rsplit("|", 1)[-1] for o in tiles),
                        )
                        continue
                    self.logger.info(
                        "%s: %d cell(s) written in place, every other one kept: %s",
                        os.path.basename(atlas),
                        len(written),
                        ", ".join(o.rsplit("|", 1)[-1] for o in written),
                    )
                    done.packed.update(written)
                    done.in_place.extend(written)
                    for obj in written:
                        entry = placing.entries[obj]
                        done.cells[obj] = {
                            key: entry[key]
                            for key in ("cell", "extent", "size", "packing")
                        }
                anew = {o: p for o, p in baked.items() if o not in in_place}
                if not anew:
                    return done
                try:
                    packed = self.pack_atlas(
                        anew,
                        # Beside the textures, the atlases are staged in a
                        # folder of their own -- never among the tiles, whose
                        # names they share -- and placed per group below.
                        # Otherwise into the session, home at the save
                        # (LightmapRecords._stage).
                        output_dir=(
                            os.path.join(tmp.dir_path(), "atlas")
                            if homes is not None
                            else LightmapRecords._pending().folder(output_dir)
                            if self._staging
                            else output_dir
                        ),
                        prefix=prefix,
                        suffix=suffix,
                        plan=plan,
                        claims=claims,
                        regions=regions,
                    )
                except Exception as e:  # cv2 missing, or an unforeseen pack error
                    self.logger.warning(
                        "Atlas packing failed (%s); keeping per-object maps.", e
                    )
                    # A tile rendered over its region maps that region onto
                    # its 0-1: bound through it, not across the whole layout.
                    packed = {
                        n: (
                            p,
                            self._onto_layout(self._IDENTITY_SCALE_OFFSET, n, regions),
                        )
                        for n, p in anew.items()
                    }
                # The work dir is swept on exit, so nothing may still point
                # into it.
                packed = self._place_unpacked(packed, output_dir, homes, claims=claims)
            if packed and float(intensity) != 1.0:
                self._apply_intensity([p for p, _rect in packed.values()], intensity)
            done.packed.update(packed)
            done.cells.update(self._plan_cells(plan, packed))
        return done

    def _pack_in_place(
        self,
        atlas: str,
        tiles: Dict[str, str],
        placing: "LightmapBaker._InPlacePlan",
        intensity: float = 1.0,
        regions: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
        dest: Optional[str] = None,
    ) -> Dict[str, Tuple[str, List[float]]]:
        """Write *tiles* back into their own cells of *atlas*; every other cell stays.

        Each tile is finished for its recorded cell exactly as a fresh pack
        finishes one (:meth:`_cell_tile`) and scaled by *intensity* there --
        the atlas around it carries it already -- then placed onto the atlas
        as read (``ptk.ImgUtils.assemble_atlas`` ``canvas``). The seams it
        shares with a cell left as it was are stitched ONE-SIDED
        (:meth:`_seam_pairs` ``hold``, ``ptk.ImgUtils.stitch_seams`` ``hold``):
        the new cell meets the held one, which keeps every texel. The gutters
        are then refilled as a fresh pack fills them, and the atlas is
        swapped in whole (:meth:`_write_lightmap_exr`). A bake never changes
        the texels another object reads.

        Parameters:
            atlas: The atlas's path, as :meth:`_in_place_plan` named it.
            tiles: ``{object: tile path}`` -- this bake's renders of its
                targets there.
            placing: The plan (cells, readers, published rects).
            intensity: The multiplier the atlas already carries.
            regions: As :meth:`pack_atlas`.
            dest: Where the result is written; ``None``: *atlas* itself. A
                Save As copy writes its source's atlas into its own copy
                (:attr:`_InPlacePlan.forks`), the source's file untouched.

        Returns:
            ``{object: (the file written, published rect)}`` for each cell
            written.

        Raises:
            RuntimeError: The atlas cannot be read or is another size.
            OSError: It cannot be written (held open): nothing is.
        """
        import numpy as np

        res = int(self.resolution)
        img = TextureBaker._read_exr(atlas)
        if img is None:
            raise RuntimeError(f"cannot read {os.path.basename(atlas)}")
        img = np.asarray(img, dtype=np.float32)
        canvas = img[..., :3] if img.ndim == 3 else np.dstack([img] * 3)
        if canvas.shape[:2] != (res, res):
            raise RuntimeError(
                f"{os.path.basename(atlas)} is {canvas.shape[1]} x "
                f"{canvas.shape[0]} px, this bake {res} px"
            )
        readers = placing.readers[atlas]
        cell_of = {r: [float(v) for v in placing.entries[r]["cell"]] for r in readers}
        images: List[Any] = []
        cells: List[List[float]] = []
        placed: List[Tuple[str, List[float]]] = []
        for obj in readers:
            if obj not in tiles:
                continue
            src = TextureBaker._read_exr(tiles[obj])
            if src is None:
                self.logger.warning("Atlas: unreadable map for %s; skipping.", obj)
                continue
            tile, published = self._cell_tile(obj, src, cell_of[obj], regions)
            if float(intensity) != 1.0:
                tile = tile * float(intensity)
            images.append(tile)
            cells.append(cell_of[obj])
            placed.append((obj, published))
        if not images:
            return {}
        # Held: every reader not written, unless it shares a written cell (a
        # rebound copy reads its source's cell, and follows it).
        written = {obj for obj, _rect in placed}
        written_cells = {tuple(c) for c in cells}
        held = [
            r
            for r in readers
            if r not in written and tuple(cell_of[r]) not in written_cells
        ]
        out = ptk.ImgUtils.assemble_atlas(images, cells, res, canvas=canvas)
        pairs = self._seam_pairs(
            placed + [(r, placing.rects[r]) for r in held], res, hold=held
        )
        if len(pairs):
            out = ptk.ImgUtils.stitch_seams(
                out, pairs, hold=self._cells_mask([cell_of[r] for r in held])
            )
        # The gutters as a fresh pack fills them (_pack_group): from the
        # cells, then every texel still empty.
        union = self._cells_mask(list(cell_of.values()))
        out[~union] = 0.0
        out = ptk.ImgUtils.dilate_image(
            out, mask=union, iterations=self._atlas_gutter() + 1
        )
        out = ptk.ImgUtils.fill_empty_texels(out, mask=(out > 0).any(axis=2))
        dest = dest or atlas
        self._write_lightmap_exr(dest, out)
        return {obj: (dest, published) for obj, published in placed}

    def atlas_plan(
        self, objects: Optional[List[str]] = None, refit: bool = False
    ) -> Dict[str, List[Tuple[str, List[float]]]]:
        """``{material: [(object, rect), ...]}`` -- the atlas layout, decided before baking.

        Groups the meshes by what their primary material renders
        (:meth:`_atlas_keys`: a material in two shading groups, or a duplicate
        of it, is one group) and PACKS each group into its
        atlas (``ptk.ImgUtils.pack_atlas_rects``): every object a cell of its
        layout box's shape ON THE SURFACE, at one texel density for the whole
        group -- the largest at which the group fits -- each cell a whole number of texels
        at least :meth:`_atlas_gutter` from every neighbor and from the atlas
        edge, its padded slot on whole :attr:`_ATLAS_BLOCK` blocks. A solo group
        keeps the identity rect: it is already its own atlas. Instanced
        transforms are FIRST-CLASS: every copy shares one shape / UV set but
        stands somewhere different and receives different light, so each gets
        its own cell over the one shared unwrap -- the rect travels as the
        per-instance ``scaleOffset`` binding, never into the shared UVs.
        Copies take equal cells in name order, however Maya's single-precision
        areas differ between them (:attr:`pythontk.RectPacker.TIE_TOLERANCE`).

        A cell's size is :meth:`_atlas_extent`: the object's world surface
        area over its layout's island coverage, so a scaled copy earns
        proportional texels and a sparse layout keeps its islands' density;
        its shape undoes the layout's stretch (:meth:`_lightmap_stretch`), and
        one too long for the atlas at the group's density is folded toward
        square rather than lowering that density for everyone. It
        replaced a squarified treemap, which tiled the whole square by bending
        each cell away from its content's shape (two texel densities per
        object) and inset its gutter only as far as a cell could afford: at a
        low resolution small cells met their neighbors with none, and a cell
        under a texel was never placed while its object still sampled there.
        A group too big to fit even at :attr:`_ATLAS_MIN_TEXELS` per cell falls
        back to that tiled layout, warned, rather than losing the bake.

        Pure bookkeeping -- nothing is baked, read from disk or written. It
        reads geometry, material assignment and any lightmap layout the
        objects already carry; an object that has none yet (the bake builds it
        after planning, against its cell) is sized as an unwrap covering
        :attr:`_UNWRAP_FILL` of its square. The meshes come from
        :meth:`bake_targets`, so an excluded one takes no cell.

        *refit*: plan for re-laying the layouts that are this bake's to move
        (:meth:`_refittable`), as a fresh pack does before it renders
        (:meth:`_fit_layouts`). Fixed shapes leave a square partly empty
        whatever the density -- a production cabinet's four cells filled 54%
        of their atlas, and re-packing each layout inside its own cell gained
        only 9% -- so each such member takes the whole-number shape that
        packs the group densest (:meth:`_refit_rects`). Never for a pack of
        maps already rendered: their layouts are what they were baked on.
        """
        objects = self.bake_targets(objects)
        names = sorted({(cmds.ls(o, long=True) or [None])[0] for o in objects} - {None})
        keys = self._atlas_keys(names)
        groups: Dict[str, List[str]] = {}
        for name in names:  # deterministic rect order (matches pack_atlas)
            groups.setdefault(keys[name], []).append(name)

        gutter = self._atlas_gutter()
        plan: Dict[str, List[Tuple[str, List[float]]]] = {}
        for key, group in groups.items():
            if len(group) == 1:
                plan[key] = [(group[0], list(self._IDENTITY_SCALE_OFFSET))]
                continue
            # The gutter is the room the pack's dilation fills, so bilinear
            # taps and mip levels read each object's own light; the cells are
            # whole texels, so placement (assemble_atlas) and the published
            # rect derive from one integer window, which publishing then
            # re-aims at border-texel centers (_pack_group).
            flexible = [o for o in group if refit and self._refittable(o)]
            rects = (
                self._refit_rects(group, flexible, gutter)
                if flexible
                else self._pack_extents([self._atlas_extent(o) for o in group], gutter)
            )
            if rects is None:
                self.logger.warning(
                    "Atlas: the %d objects of %s do not fit a %d px atlas even at "
                    "%d texels each; tiling them instead (cells may lose their "
                    "gutter). Bake them at a higher resolution, or split them "
                    "across materials.",
                    len(group),
                    key.rsplit("|", 1)[-1],
                    self.resolution,
                    self._ATLAS_MIN_TEXELS,
                )
                rects = ptk.ImgUtils.snap_atlas_rects(
                    ptk.ImgUtils.inset_atlas_rects(
                        ptk.ImgUtils.compute_atlas_layout(
                            [self._surface_area(o) for o in group]
                        ),
                        self.resolution,
                        gutter,
                    ),
                    self.resolution,
                )
            plan[key] = [(n, [float(v) for v in rect]) for n, rect in zip(group, rects)]
        return plan

    def _atlas_extent(self, obj: str) -> Tuple[float, float]:
        """*obj*'s natural atlas extent: what gives it the group's texel density.

        ``ptk.ImgUtils.atlas_layout_extent`` of its world surface area and its
        lightmap layout's triangles -- the box the pack places (the islands'
        bbox when :meth:`_pack_group` will crop to it, by the same
        :attr:`_CROP_MAX_COVERAGE`) and their coverage -- turned to that box's
        shape on the surface (:meth:`_lightmap_stretch`). No layout yet: a
        square covered to :attr:`_UNWRAP_FILL`.
        """
        return ptk.ImgUtils.atlas_layout_extent(
            self._surface_area(obj),
            self._lightmap_uv_triangles(obj),
            stretch=self._lightmap_stretch(obj),
            max_coverage=self._CROP_MAX_COVERAGE,
            fill=self._UNWRAP_FILL,
        )

    def _pack_extents(self, extents, gutter: int) -> Optional[List[List[float]]]:
        """``ptk.ImgUtils.pack_atlas_rects`` of *extents* under this atlas's
        rules (resolution, gutter, least cell, block grid); ``None``: no fit."""
        return ptk.ImgUtils.pack_atlas_rects(
            extents,
            self.resolution,
            gutter=gutter,
            min_texels=self._ATLAS_MIN_TEXELS,
            align=self._ATLAS_BLOCK,
        )

    def _refit_rects(
        self, group: List[str], flexible: List[str], gutter: int
    ) -> Optional[List[List[float]]]:
        """:meth:`atlas_plan`'s cells for *group*, *flexible* members to be
        re-laid (``ptk.ImgUtils.pack_atlas_shapes``: each takes the
        whole-number shape that packs the group densest); the rest keep their
        :meth:`_atlas_extent`."""
        return ptk.ImgUtils.pack_atlas_shapes(
            [None if o in flexible else self._atlas_extent(o) for o in group],
            [self._surface_area(o) for o in group],
            self.resolution,
            gutter=gutter,
            min_texels=self._ATLAS_MIN_TEXELS,
            align=self._ATLAS_BLOCK,
        )

    def _refittable(self, obj: str) -> bool:
        """Whether *obj*'s lightmap layout is this baker's to re-lay: one it
        marked as made here (``UvDiagnostics.LIGHTMAP_UV_TAG``, stamped by
        ``create_lightmap_uvs`` and by a layout applied from the Blender
        bridge), on a shape no instance shares (copies read one layout from
        cells of their own) and no reference holds -- with
        :attr:`refit_layouts` on and the xatlas engine installed."""
        if not self.refit_layouts or not ptk.UvPack.available():
            return False
        resolved = self._lightmap_set(obj)
        if resolved is None:
            return False
        shape, uv_set = resolved
        try:
            tag = UvDiagnostics.LIGHTMAP_UV_TAG
            if not cmds.attributeQuery(tag, node=shape, exists=True):
                return False
            if cmds.getAttr(f"{shape}.{tag}") != uv_set:
                return False
            if len(cmds.listRelatives(shape, allParents=True, fullPath=True) or []) > 1:
                return False
            return not cmds.referenceQuery(shape, isNodeReferenced=True)
        except Exception:  # noqa: BLE001 - unreadable: left as it is
            return False

    def _fit_layouts(
        self,
        plan: Dict[str, List[Tuple[str, List[float]]]],
        held: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Re-lay each :meth:`_refittable` member's lightmap layout to the cell
        *plan* gives it (:meth:`atlas_plan` ``refit``): xatlas packs its
        islands as ``ptk.UvPack.cell_box`` says -- the whole number of square
        pages nearest the cell's shape, side by side, the rest of the shape
        the layout's stretch (its u scaled before the pack, rotation then off,
        which would turn it), the box's gutter between islands -- one texel
        density from their world areas. The cell takes its box's shape on the
        surface (:meth:`_atlas_extent`), so every texel shows square -- the
        packer folds a cell too long for the atlas toward square, so a cell's
        shape is not always the one asked for. A one-object group fills its
        whole map. Returns the objects re-laid; one the pack refuses, or one
        it would not make denser by ``ptk.UvPack.CELL_GAIN`` (a box
        projection's thousands of shells, their gutters filling the page),
        keeps its layout and is named in the log, a refusal as a warning.

        The bake's reads of a re-laid layout (:meth:`_cached_reads`) are
        dropped, so what follows -- sizes, coverage, crop -- reads it as it now
        is. *held*: each re-laid layout's snapshot (``UvUtils.snapshot_uv_sets``)
        goes in it by object, rather than being let go, for
        :meth:`_settle_layouts` once the caller knows which maps landed.
        """
        fitted: List[str] = []
        for entries in plan.values():
            solo = len(entries) == 1
            cells = ptk.ImgUtils.atlas_pixel_rects(
                [rect for _name, rect in entries], self.resolution
            )
            for (obj, _rect), (row0, row1, col0, col1) in zip(entries, cells):
                if not self._refittable(obj):
                    continue
                box = ptk.UvPack.cell_box(
                    *((self.resolution,) * 2 if solo else (col1 - col0, row1 - row0)),
                    self.resolution,
                )
                stretched = box.stretch != 1.0
                shape, uv_set = self._lightmap_set(obj)
                every = [f"{shape}.map[*]"]
                before = self._fresh_extent_area(obj)
                current = (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None])[0]
                why, log = "no result", self.logger.warning
                try:
                    cmds.polyUVSet(shape, currentUVSet=True, uvSet=uv_set)
                    backup = UvUtils.snapshot_uv_sets([shape])
                    kept = False
                    try:
                        if stretched:
                            with UvUtils.pins_lifted(every):
                                cmds.polyEditUV(
                                    every, pivotU=0.0, pivotV=0.0, scaleU=box.stretch,
                                    scaleV=1.0, relative=True,
                                )
                        result = UvUtils.pack_uvs(
                            [obj],
                            engine="xatlas",
                            map_size=box.map_size,
                            coverage=box.coverage,
                            rotate=not stretched,
                            preserve_3d=True,
                            padding=box.padding,
                        )
                        if not result.succeeded:
                            why = "; ".join(r for _m, r in result.failed) or why
                        elif self._fresh_extent_area(obj) > before * ptk.UvPack.CELL_GAIN:
                            # Islands too many for their gutters (a box
                            # projection's thousands of shells) can cover
                            # less than the layout it had: never a worse map.
                            why, log = "no denser than the layout it has", self.logger.info
                        else:
                            kept = True
                    finally:
                        if kept and held is not None:
                            held[obj] = backup
                        elif kept:
                            UvUtils.discard_uv_snapshot(backup)
                        else:
                            UvUtils.restore_uv_snapshot(backup)
                            self._fresh_extent_area(obj)
                except Exception as error:  # noqa: BLE001 - keeps its layout
                    kept = False
                    why, log = str(error), self.logger.warning
                finally:
                    if current:
                        cmds.polyUVSet(shape, currentUVSet=True, uvSet=current)
                if kept:
                    fitted.append(obj)
                    continue
                log(
                    "%s: its lightmap layout was not re-laid to its cell (%s); "
                    "it keeps the one it has.",
                    obj.rsplit("|", 1)[-1],
                    why,
                )
        return fitted

    def _settle_layouts(self, held: Dict[str, Any], landed: Dict[str, Any]) -> None:
        """Let go of each re-laid layout's snapshot (:meth:`_fit_layouts`
        *held*) whose map *landed*; put back the rest -- a render cancelled or
        failed -- which keep the map they had, and so the layout it was baked
        on (:meth:`bake`: that map is intact)."""
        back = []
        for obj, backup in held.items():
            if obj in landed:
                UvUtils.discard_uv_snapshot(backup)
                continue
            shapes = [shape for shape, _set, _snap in backup]
            current = {
                s: (cmds.polyUVSet(s, query=True, currentUVSet=True) or [None])[0]
                for s in shapes
            }
            UvUtils.restore_uv_snapshot(backup)
            for shape, uv_set in current.items():
                if uv_set:
                    cmds.polyUVSet(shape, currentUVSet=True, uvSet=uv_set)
            self._forget(obj)
            back.append(obj)
        if back:
            self.logger.info(
                "Put back %d re-laid lightmap layout(s) whose map did not land; "
                "they keep the map they had: %s",
                len(back),
                ", ".join(o.rsplit("|", 1)[-1] for o in back),
            )

    def _fresh_extent_area(self, obj: str) -> float:
        """The area of *obj*'s :meth:`_atlas_extent`, its layout read anew."""
        self._forget(obj)
        width, height = self._atlas_extent(obj)
        return float(width) * float(height)

    def _lightmap_stretch(self, obj: str) -> float:
        """How much more surface a unit of u spans than a unit of v on *obj*'s layout.

        ``su / sv`` of ``ptk.ImgUtils.uv_axis_scale`` over the lightmap set's
        triangles and their world corners: 1 for a layout in the mesh's own
        proportions. A layout that fills its square whatever the mesh's shape
        reads its stretch -- every wall and baseboard of a production room
        (WALL_N, u across its 131 cm and v up its 394: 1/3; BASEBOARD_A
        13 x 395 cm: 1/27) -- and
        :meth:`_atlas_extent` gives its cell the surface's shape, so its
        texels are square on the wall rather than in uv. 1.0 when unreadable.
        Read once per bake (:meth:`_cached_reads`).
        """
        return self._cached("uv_stretch", obj, self._read_lightmap_stretch)

    @classmethod
    def _read_lightmap_stretch(cls, obj: str) -> float:
        """:meth:`_lightmap_stretch`, uncached."""
        resolved = cls._lightmap_set(obj)
        if resolved is None:
            return 1.0
        try:
            uvs, points = UvUtils.get_uv_world_triangles(obj, resolved[1])
            scale = ptk.ImgUtils.uv_axis_scale(points, uvs)
        except Exception as error:
            cls._went_without(
                obj, "its lightmap UV stretch", "its cell is shaped unstretched", error
            )
            return 1.0
        return scale[0] / scale[1] if scale else 1.0

    def _plan_bake_sizes(self, sizes: Dict[str, Tuple[int, int]]) -> Dict[str, int]:
        """``{object: px}`` -- the square each object is actually rendered at.

        The cell's own size, with two corrections:

        * **Supersampling** by :attr:`_ATLAS_SUPERSAMPLE`: the resize into the
          cell is the only thing that averages this path's sampling noise, so
          the tile renders above its cell (see that attribute for the
          measurement) -- ``supersample^2`` render texels per cell texel, which
          for an elongated cell (one square frame either way) means the frame
          is sized from the cell's AREA, never under its long side. Capped at
          :attr:`resolution`: a full map is the ceiling either way.
        * **Quantization** to :attr:`_ATLAS_BAKE_QUANTUM`, so near-equal cells
          share one RTT call (see that attribute).

        A layout covering only part of its square needs no third correction:
        it renders just its island's region (:meth:`_plan_regions`), the whole
        tile spread over it. It used to render the whole square magnified by
        the axis it covered least -- a reused artist layout at u 0..0.33 drew
        3x the texels it shipped, a baseboard strip at u 0..0.05 a full map
        for a sliver -- and the crop threw the rest away: 342 of a production
        room's 624 render-seconds went to its walls and baseboards (mobile,
        2026-10-02).
        """
        out: Dict[str, int] = {}
        quantum = max(1, int(self._ATLAS_BAKE_QUANTUM))
        supersample = max(1, int(self._ATLAS_SUPERSAMPLE))
        for name, (width, height) in sizes.items():
            # One square frame per tile, so an ELONGATED cell (a cropped layout
            # the pack keeps at its own aspect) is served unevenly: its short
            # axis gets the frame's every texel. Sized for the same render
            # texels per shipped texel as a square cell of its area -- the
            # supersample's noise averaging -- rather than for its long side:
            # a 1:3 wall cell renders what its near-square tiled cell did,
            # where supersampling the long side would have cost 3x. The long
            # side never drops under one render texel per cell texel.
            px = max(max(width, height), supersample * math.sqrt(width * height))
            px = int(math.ceil(px - 1e-9))
            px = min(int(self.resolution), -(-px // quantum) * quantum)
            out[name] = max(1, px)
        return out

    #: Render texels a region is padded by past its island on every side, so
    #: the island stays clear of the image frame -- the border the coverage
    #: erode, the extension and the filter treat exactly as on a whole square
    #: (whose generated islands sit about a texel in from its edges). At 1,
    #: Arnold's pixel filter corrupted the island's outermost row near the
    #: frame (+3.3% / -1.4% on a production room's wall tiles: a 1-2%
    #: dip-and-ridge at every panel seam at 2K, where Arnold's own camera
    #: render is smooth). At 4 the unclamped side came back clean; the sides
    #: the unit square clamped kept a FRACTION of a texel, so the region is
    #: no longer clamped (:meth:`_plan_regions`).
    _REGION_PAD: float = 4.0

    def _plan_regions(
        self, bake_sizes: Dict[str, int]
    ) -> Dict[str, Tuple[float, float, float, float]]:
        """``{object: (u0, v0, u1, v1)}`` -- the part of its layout each partial tile renders.

        The objects whose lightmap island leaves real dead space in its square
        (``ptk.ImgUtils.uv_crop_extent`` -- the same test the crop takes),
        each its island's bbox padded by :attr:`_REGION_PAD` texels of the
        size it renders at on EVERY side -- past the unit square where the
        island touches its edge: RTT renders a region beyond it (measured:
        u/v_start -0.25, scale 1.5 maps exactly), and a side clamped to it kept
        only a fraction of a texel. A layout that fills its square (every
        generated one) is absent: it renders whole.
        """
        out: Dict[str, Tuple[float, float, float, float]] = {}
        for name, px in bake_sizes.items():
            bbox = self._lightmap_uv_bbox(name)
            if ptk.ImgUtils.uv_crop_extent(bbox, self._CROP_MAX_COVERAGE) == (1.0, 1.0):
                continue
            u0, v0, u1, v1 = (min(max(float(v), 0.0), 1.0) for v in bbox)
            grow = 1.0 / max(1.0, px - 2.0 * self._REGION_PAD)
            pu = (u1 - u0) * grow * self._REGION_PAD
            pv = (v1 - v0) * grow * self._REGION_PAD
            out[name] = (u0 - pu, v0 - pv, u1 + pu, v1 + pv)
        return out

    @classmethod
    def _in_region(cls, triangles, region):
        """*triangles* (``(N, 3, 2)`` layout uv) in *region*'s frame -- as given without one."""
        if triangles is None or region is None:
            return triangles
        sx, sy, ox, oy = cls._to_region_rect(region)
        return triangles * (sx, sy) + (ox, oy)

    def _keep_unpacked(
        self,
        src: str,
        output_dir: str,
        used: set,
        claims: Optional[Dict[str, Any]],
        obj: str,
        keep_sources: bool,
        avoid: "set" = frozenset(),
    ) -> Optional[str]:
        """A failed group's per-object map, kept in *output_dir*: its path there.

        Moved in (copied with *keep_sources*) under its own name, made unique
        by the atlas naming rule (:meth:`_unique_atlas_path`: never onto
        another scene's file of that name, ``LightmapRecords.strangers``),
        unless it is there already: a caller's sources may sit in a folder it
        sweeps on exit (Texture Combine's re-pack stages its crops), and a
        binding into it is a map that stops existing. ``None`` -- it could not
        be placed (logged); the object keeps the map it had.
        """
        source = os.path.abspath(src)
        if os.path.normcase(os.path.dirname(source)) == os.path.normcase(
            os.path.abspath(output_dir)
        ):
            return src
        stem, ext = os.path.splitext(os.path.basename(source))
        ext = ext or ".exr"
        # A session folder is named for as its home (_unique_atlas_path).
        home = LightmapRecords._home(output_dir)
        # Claims know only this scene's readers: another scene's map of this
        # name, sharing the folder, was replaced. The source is never its own.
        strangers = {
            p
            for p in LightmapRecords.strangers(home, stem, ext, claims)
            if os.path.normcase(p) != os.path.normcase(source)
        }
        dst = ptk.FileUtils.unique_path(
            home,
            stem,
            ext,
            used,
            claims=claims,
            owners=(obj,),
            avoid={LightmapRecords._home(p) for p in avoid} | strangers,
        )
        if home != output_dir:
            dst = LightmapRecords._stage(dst)
        try:
            if keep_sources:
                shutil.copy2(source, dst)
            else:
                self._move_into_place(source, dst)
        except OSError as error:
            self.logger.error(
                "Atlas: %s's map could not be placed in %s (%s); it keeps the map "
                "it had.",
                obj.rsplit("|", 1)[-1],
                output_dir,
                error,
            )
            return None
        return dst

    def pack_atlas(
        self,
        mapping: Dict[str, str],
        output_dir: Optional[str] = None,
        prefix: str = "",
        suffix: str = "_Lightmap",
        keep_sources: bool = False,
        plan: Optional[Dict[str, List[Tuple[str, List[float]]]]] = None,
        claims: Optional[Dict[str, Any]] = None,
        regions: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    ) -> Dict[str, Tuple[str, List[float]]]:
        """Consolidate per-object lightmaps into one atlas EXR per primary material.

        Post-process for the **lighting-only** path: takes the ``{object:
        per_object_exr}`` result of :meth:`bake_separated` and packs each
        material group into a single shared atlas. Every object is assigned an
        area-weighted :func:`rect <pythontk.ImgUtils.compute_atlas_layout>` (by
        world surface area, so bigger objects get more texels). **The rect is
        the deliverable, not a UV edit**: the object's 0-1 lightmap unwrap
        stays untouched and the engine applies the rect per object at sample
        time (Unity's ``Renderer.lightmapScaleOffset``; glTF
        ``KHR_texture_transform`` -- commit the rects via
        :meth:`commit_lightmap`'s ``scale_offsets``). Instanced transforms are
        first-class: every copy shares one shape / UV set but keeps its OWN
        rect and its OWN baked lighting (Arnold RTT renders the selected
        instance path at its world transform -- probe-verified), which a
        physical UV repack of the shared set could never express. Each rect is
        inset by a resolution-scaled pixel gutter (the freed border is
        dilate-filled from the content) so mips / bilinear taps can't bleed
        between neighbors, and the PUBLISHED rect aims the island's bbox at
        its border-texel CENTERS -- an edge on a texel boundary would split
        every tap along a shared 3D edge onto the neighboring cell's gutter,
        up to half its weight on another object's lighting. A lightmap unwrap
        that covers only part of 0-1 is
        CROPPED to its island bbox and the crop is folded into the published
        rect (still pure scale/offset, but it may extend past the unit square
        -- the engine only ever samples it at island UVs): the island fills
        its whole cell instead of sharing it with dead black texels that
        would both waste density and darken every border tap. The per-object bake is reused unchanged
        (bake-full-then-pack) -- only the images are composited -- so this
        can't regress the bake itself.

        *regions* (``{object: (u0, v0, u1, v1)}``, what :meth:`bake_atlas`
        renders a partial layout over -- :meth:`_plan_regions`) names the maps
        that cover only that part of their layout: each is read in its
        region's frame and its rect composed back onto the layout.

        One EXR + one scaleOffset per object means re-running with more objects of
        the same material reuses the same texture-set name (the atlas is named
        ``<texture-set-base><suffix>``, deterministic per group), so there is no
        per-object texture explosion. Called without a *plan* (the two-call
        form) by a baker that records (:attr:`record`), objects whose atlas
        cells are recorded are written back into them, in the atlas they read
        wherever it is
        (:meth:`_in_place_plan`, :meth:`_pack_in_place` -- *output_dir* is for
        the rest), every other object's texels kept. Otherwise re-packing only
        PART of a group is the one exception: the members left out -- or
        failed -- still sample the old atlas, so its name stays theirs
        (:meth:`LightmapRecords.claims`) and the new one takes the next free
        ``_<k>`` (:meth:`bake_atlas` re-bakes the whole group instead). A
        single-object group is left as its own map with an identity rect.

        Requires cv2 (EXR IO / resize). Mirrors ``blendertk.LightmapBaker.
        pack_atlas`` (same rect-deliverable contract).

        Parameters:
            mapping: ``{object_long_name: per_object_exr}`` to consolidate.
            output_dir: Where the atlas EXRs go. Defaults to the directory of the
                first input map.
            prefix / suffix: Name affix for the atlas file, wrapped around the
                group's texture-set base (default ``<base>_Lightmap``).
            keep_sources: Leave the per-object maps on disk instead of
                consuming them. They are the expensive half of a bake (a
                production room measured 37.6 min of Arnold time against
                seconds to assemble an atlas from maps already rendered), and
                nothing about them depends on the atlas resolution, the affix
                or the object set -- so keeping them makes a re-pack free:
                change the resolution, add an object, or re-run after a
                packing fix by calling this again with the same *mapping*.
                Off by default because the normal one-shot bake would
                otherwise litter the destination with intermediates.
            plan: An :meth:`atlas_plan` computed earlier -- pass the one the
                sources were BAKED against (:meth:`bake_atlas` does) so the
                layout cannot be re-derived differently from the one that
                decided each map's size. ``None`` computes it here, which is
                the bake-full-then-pack path -- after writing back in place
                what can be.
            claims: :meth:`LightmapRecords.claims` as the bake read it;
                ``None`` reads the scene's now.

        Returns:
            ``{object_long_name: (atlas_path, [scaleX, scaleY, offsetX, offsetY])}``.
            The rect is the object's engine binding (identity for solo groups /
            fallbacks) -- pass it to :meth:`commit_lightmap` as
            ``scale_offsets``. Objects whose source map can't be read are
            dropped (logged).
        """
        if cmds is None or not mapping:
            return {}
        # Fail fast (before ANY side effects) when cv2 is unavailable -- the
        # caller's fallback then commits the per-object maps untouched.
        import cv2  # noqa: F401  (availability gate; used in _pack_group)

        output_dir = output_dir or os.path.dirname(next(iter(mapping.values())))
        # Sources may live anywhere (``bake_atlas`` stages them in a temp dir),
        # so the destination is not guaranteed to exist yet -- and every branch
        # below writes, moves or copies into it.
        os.makedirs(output_dir, exist_ok=True)

        out: Dict[str, Tuple[str, List[float]]] = {}
        if plan is None and self.record:
            # The two-call form re-packs maps rendered whole: what owns a
            # recorded cell goes back into it, at intensity 1 (a pack applies
            # none), and only the rest is laid out below. A measurement
            # (``record=False``) writes no file the scene reads.
            with self._cached_reads():
                placing = self._in_place_plan(
                    list(mapping), intensity=1.0, expand=False
                )
                for atlas, objs in placing.in_place.items():
                    try:
                        written = self._write_in_place(
                            atlas, {o: mapping[o] for o in objs}, placing, 1.0, regions
                        )
                    except Exception as e:
                        self.logger.warning(
                            "Atlas: %s could not be written in place (%s); its "
                            "objects are packed anew.",
                            os.path.basename(atlas),
                            e,
                        )
                        continue
                    out.update(written)
                    for obj in () if keep_sources else written:
                        try:
                            os.remove(mapping[obj])
                        except OSError:
                            pass
            mapping = {o: p for o, p in mapping.items() if o not in out}
            if not mapping:
                return out

        # The layout: material groups and their area-weighted rects. Taken from
        # the caller's plan when it has one, so the rects a bake was SIZED
        # against are the rects it is packed into. Objects the plan knows but
        # this mapping does not (a bake that failed) simply leave their cell
        # empty -- the gutter fill covers it -- rather than re-flowing the
        # layout into rects nothing was rendered for.
        plan = plan if plan is not None else self.atlas_plan(list(mapping))
        groups: Dict[str, List[Tuple[str, List[float]]]] = {}
        for key, entries in plan.items():
            kept = [(n, rect) for n, rect in entries if n in mapping]
            if kept:
                groups[key] = kept
        # A map the layout does not name still has to come out the other side:
        # this method's contract is that a bake is never lost. It reaches here
        # when a name no longer resolves to a mesh (deleted between bake and
        # pack) or when a caller hands in a plan built from a different set --
        # both of which the layout walk above would otherwise drop in silence.
        # Each becomes its own single-object group, i.e. its own map with the
        # identity rect, which is exactly what a solo group already means.
        laid_out = {n for entries in groups.values() for n, _rect in entries}
        orphans = [n for n in sorted(mapping) if n not in laid_out]
        if orphans:
            self.logger.warning(
                "Atlas: %d map(s) are not in the layout; keeping each as its "
                "own map (identity rect): %s",
                len(orphans),
                ", ".join(o.rsplit("|", 1)[-1] for o in orphans[:5]),
            )
            for name in orphans:
                groups[name] = [(name, list(self._IDENTITY_SCALE_OFFSET))]

        # Every source map, so an atlas name can't land on a *different* group's
        # not-yet-consumed source (e.g. duplicated materials sharing a texture
        # set -> same stem, different group). A group may overwrite its OWN
        # sources (read into memory first), so those are excluded per group.
        all_sources = {os.path.abspath(p) for p in mapping.values()}
        # ...and never on an atlas an object outside the group still samples:
        # a partial re-bake of a group gets an atlas of its own.
        if claims is None:
            claims = LightmapRecords.claims()

        used: set = set()
        with self._cached_reads():
            for key, entries in groups.items():
                objs = [name for name, _rect in entries]
                try:
                    self._pack_group(
                        key,
                        entries,
                        mapping,
                        all_sources,
                        output_dir,
                        prefix,
                        suffix,
                        out,
                        used,
                        keep_sources,
                        claims,
                        regions,
                    )
                except Exception as e:
                    # Never lose a bake or leave a half-consumed group: a source
                    # map is only deleted after its object landed in a written
                    # atlas, so everything this group didn't finish still has its
                    # per-object map -- keep it, in the output folder (a source
                    # may sit in a folder its caller sweeps) and bound through
                    # its region (identity otherwise). Objects already
                    # consolidated (in ``out``) stay valid: their atlas was
                    # written before any of their side effects. Other groups are
                    # unaffected.
                    self.logger.warning(
                        "Atlas: packing group %r failed (%s); keeping per-object "
                        "maps for its unfinished objects.",
                        key,
                        e,
                    )
                    own = {os.path.abspath(mapping[o]) for o in objs}
                    placed: Dict[str, str] = {}  # one move per unique file
                    for o in objs:
                        source = os.path.abspath(mapping[o])
                        if o in out or (
                            source not in placed and not os.path.exists(source)
                        ):
                            continue
                        kept = placed.get(source) or self._keep_unpacked(
                            mapping[o],
                            output_dir,
                            used,
                            claims,
                            o,
                            keep_sources,
                            avoid=all_sources - own,
                        )
                        if kept is not None:
                            placed[source] = kept
                            out[o] = (
                                kept,
                                self._onto_layout(
                                    self._IDENTITY_SCALE_OFFSET, o, regions
                                ),
                            )
        return out

    def _pack_group(
        self,
        key: str,
        entries: List[Tuple[str, List[float]]],
        mapping: Dict[str, str],
        all_sources: set,
        output_dir: str,
        prefix: str,
        suffix: str,
        out: Dict[str, Tuple[str, List[float]]],
        used: set,
        keep_sources: bool = False,
        claims: Optional[Dict[str, Any]] = None,
        regions: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    ) -> None:
        """Pack one material group's maps into its atlas (see :meth:`pack_atlas`).

        Consolidates the group's per-object maps into one shared EXR and
        records each object's ``(atlas_path, rect)`` into *out* (mutated;
        *used* tracks atlas paths taken this pack, *claims* the objects
        reading each file name). UVs are never edited -- the rect is the
        engine binding. Split out so :meth:`pack_atlas` can guard each group
        independently -- a group-level failure falls back to per-object maps
        without poisoning other groups.

        *entries* is the group's ``[(object, rect)]`` slice of the plan,
        pre-sorted by the caller; instanced siblings each pack their own map
        into their own rect. A map in *regions* covers only that part of its
        layout (:meth:`_plan_regions`): it is read in the region's frame and
        its published rect composed back onto the layout.
        """
        regions = regions or {}

        def onto_layout(rect, obj):
            # A region tile's rect maps the REGION's 0-1; the engine samples
            # layout uv, so fold the layout -> region step in.
            return self._onto_layout(rect, obj, regions)

        objs = [name for name, _rect in entries]
        foreign = all_sources - {os.path.abspath(mapping[o]) for o in objs}
        base = self._stem_of(objs[0]) or key.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
        name = ptk.StrUtils.apply_affix(base, prefix, suffix)

        if len(objs) == 1:
            atlas_path = self._unique_atlas_path(
                output_dir, name, used, foreign, claims, owners=objs
            )
            # A one-object group is its own atlas (identity rect): adopt the
            # texture-set name without a re-encode -- unless the map still
            # carries exact-zero texels (legacy bakes / no-alpha sources that
            # skipped the dilate rescue: rendered-dead geometry, unfilled
            # background), which every mip level would average into the
            # island as a dark halo, or is a TILE carrying its coverage
            # (bake_atlas), finished at its own size -- the whole map is its
            # cell -- and written opaque.
            src = mapping[objs[0]]
            img = TextureBaker._read_exr(src)
            tile = img is not None and img.ndim == 3 and img.shape[2] == 4
            if tile:
                img = self._finish_tile(img, img.shape[1::-1])
            rgb = img[..., :3] if img is not None and img.ndim == 3 else None
            empty = None if rgb is None else ~(rgb > 0).any(axis=2)
            heal = empty is not None and empty.any() and not empty.all()
            if tile or heal:
                if heal:
                    img = ptk.ImgUtils.fill_empty_texels(img[..., :3], mask=~empty)
                self._write_lightmap_exr(atlas_path, img)
                if not keep_sources and os.path.abspath(src) != os.path.abspath(
                    atlas_path
                ):
                    try:
                        os.remove(src)
                    except OSError:
                        pass
            elif os.path.abspath(src) != os.path.abspath(atlas_path):
                if keep_sources:
                    shutil.copy2(src, atlas_path)
                else:
                    ptk.FileUtils.replace_file(src, atlas_path)
            out[objs[0]] = (
                atlas_path,
                onto_layout(self._IDENTITY_SCALE_OFFSET, objs[0]),
            )
            return

        # The cells come from the plan (see :meth:`atlas_plan` for how they
        # are weighted, gutter-inset and texel-snapped) -- the same rects the
        # bake was sized against, never re-derived here.
        gutter = self._atlas_gutter()
        rects = [rect for _name, rect in entries]

        images: List[Any] = []
        cells: List[List[float]] = []  # placement rects (the layout's cells)
        placed: List[Tuple[str, List[float]]] = []  # published (engine) rects
        for obj, rect in zip(objs, rects):
            img = TextureBaker._read_exr(mapping[obj])
            if img is None:
                self.logger.warning("Atlas: unreadable map for %s; skipping.", obj)
                continue
            cell = [float(v) for v in rect]
            tile, published = self._cell_tile(obj, img, cell, regions)
            images.append(tile)
            cells.append(cell)
            placed.append((obj, published))
        if not images:
            return
        # Reserved for the members actually IN it: a member whose map could
        # not be read gets no new record and keeps sampling its old file with
        # its old rect, so counted as an owner it let the group write over the
        # very atlas it still reads (blendertk's twin had the same order).
        atlas_path = self._unique_atlas_path(
            output_dir, name, used, foreign, claims, owners=[o for o, _so in placed]
        )

        # The coverage mask is exact (the placed pixel rects) -- a luminance
        # mask would treat valid near-black texels as empty.
        mask = self._cells_mask(cells)
        atlas = ptk.ImgUtils.assemble_atlas(images, cells, self.resolution)
        # Members that meet at a 3D edge in one plane -- a wall's grid of
        # panels, a floor's tiles, instances of one -- are separate cells with
        # their own sampling noise, so each edge they share read as a step
        # however well each cell was finished. Stitched: both read one value.
        pairs = self._seam_pairs(placed, self.resolution)
        if len(pairs):
            atlas = ptk.ImgUtils.stitch_seams(atlas, pairs)
        # Fill the gutters from the placed content ...
        atlas = ptk.ImgUtils.dilate_image(atlas, mask=mask, iterations=gutter + 1)
        # ... then EVERYTHING still exactly zero -- background beyond the
        # dilation ring AND any zero that arrived INSIDE a cell (legacy
        # sources that skipped the dilate rescue: geometry below the floor
        # slab / behind trim bakes full-coverage black -- the 12:45 room
        # atlas shipped 1440 such texels, banded along the wall/floor
        # junctions; 0 after this). Cell rects are deliberately NOT
        # blanket-trusted as content; only genuinely non-zero texels
        # spread, and real near-black shadow (> 0) is untouched.
        atlas = ptk.ImgUtils.fill_empty_texels(atlas, mask=(atlas > 0).any(axis=2))
        self._write_lightmap_exr(atlas_path, atlas)

        for obj, so in placed:
            # The atlas file exists on disk before any result is recorded, so
            # a write failure can never hand out rects against a map that was
            # never written. No scene mutation happens here: the rect is
            # carried on the commit marker (scaleOffset) and applied by the
            # engine at sample time.
            out[obj] = (atlas_path, so)
            # Drop the now-consolidated per-object map (kept when the caller
            # wants them as a re-pack cache -- see pack_atlas(keep_sources)).
            if keep_sources:
                continue
            try:
                if os.path.abspath(mapping[obj]) != os.path.abspath(atlas_path):
                    os.remove(mapping[obj])
            except OSError:
                pass

    def _cell_tile(
        self,
        obj: str,
        img: Any,
        cell: List[float],
        regions: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    ) -> Tuple[Any, List[float]]:
        """``(tile, published rect)``: *obj*'s map finished for its atlas *cell*.

        The one per-cell step of every pack -- a fresh layout
        (:meth:`_pack_group`) and a cell written back in place
        (:meth:`_pack_in_place`) alike, so a cell re-baked in place is the
        cell a fresh pack would have made: cropped to the island's bounds,
        its rect published on border-texel centers, finished at the size it
        ships (:meth:`_finish_tile`), and bound onto the layout through its
        region when it was rendered over one.
        """
        import numpy as np

        regions = regions or {}
        # A partial-coverage lightmap island wastes its cell on dead space,
        # and the lit signal gets only coverage-fraction of the cell's
        # texels. Crop the source to the island's bbox and fold the crop
        # into the published rect: the engine's uv*scale+offset lands
        # identically, at full-cell density.
        bbox = self._lightmap_uv_bbox(obj)
        if bbox is not None and obj in regions:
            bbox = tuple(
                self._in_region(np.asarray([[bbox[:2], bbox[2:]]]), regions[obj])
                .reshape(-1)
                .tolist()
            )
        img, published, bounds = ptk.ImgUtils.crop_to_uv_bbox(
            img, bbox, cell, self._CROP_MAX_COVERAGE
        )
        # Publish the rect aimed at border-texel CENTERS: a cell edge
        # published on a texel BOUNDARY makes every engine tap along a shared
        # 3D edge blend onto the neighboring cell's gutter -- up to half its
        # weight on another object's lighting. Aimed at the bounds that map
        # onto the cell (NOT the island bbox, whose sub-texel overhang past a
        # crop would aim outside the cell); placement still uses the snapped
        # cell, only sampling re-aims.
        published = list(
            ptk.ImgUtils.inset_rects_to_texel_centers(
                [published], self.resolution, bboxes=[bounds]
            )[0]
        )
        # At the size it will occupy, its edges on the border-texel centers
        # the rect above publishes, denoised there when the tile carries its
        # coverage -- the SAME rounding the assembler places with, so its
        # resize is then an identity.
        row0, row1, col0, col1 = ptk.ImgUtils.atlas_pixel_rects(
            [cell], self.resolution
        )[0]
        size = (max(1, col1 - col0), max(1, row1 - row0))
        # A region tile's rect maps the REGION's 0-1; the engine samples
        # layout uv, so the layout -> region step is folded in.
        return (
            self._finish_tile(img, size, edge_centers=True),
            self._onto_layout(published, obj, regions),
        )

    #: A texel of a shrunk tile is the object's own when ANY of its footprint
    #: is island: the resample into the cell is coverage-weighted
    #: (``ptk.ImgUtils.resize_into_cell``), so a texel the island only partly
    #: covers already holds the island's own lighting, not a mix with the
    #: gutter. This only keeps float dust (a footprint that grazes the island
    #: by a rounding error) out of the denoise.
    _COVERAGE_OWN: float = 1e-3

    def _finish_tile(
        self, img: Any, size: Tuple[int, int], edge_centers: bool = False
    ) -> Any:
        """*img* as it ships in its cell: opaque RGB, at *size* ``(w, h)``.

        A tile from :meth:`bake_atlas` carries its island coverage as alpha
        (``keep_coverage``); that is what lets it be denoised HERE, at the
        cell's resolution, rather than where it was rendered. At the render's
        supersample the per-texel noise is too high to tell a shadow edge
        from grain, and the shrink averages most of it anyway -- what ships is
        the cell. The coverage is the island's GEOMETRY, not the bake step's
        dead-texel verdict: a noisy contact shadow has texels near zero, and a
        mask that dropped them would refill the shadow from the lit floor
        around it.

        The shrink is ``ptk.ImgUtils.resize_into_cell``: coverage-weighted, so
        a border texel the island only partly covers keeps the island's OWN
        lighting and is not refilled -- only texels with no island in their
        footprint are -- and, with *edge_centers* (an atlas cell, whose rect
        :meth:`_pack_group` publishes with its edges on border-texel
        centers), with the tile's edges landing on those centers. Resized edge
        to edge with the border ring refilled from the ring inside it, every
        edge sample read its lighting 1.5 texels in from the edge: two
        coplanar wall panels of a production room met with a 5-12% step under
        a smooth light field (a measured 21% on the synthetic pair in the
        tests), the room a patchwork of per-panel levels.

        A map without coverage (the two-call form's full-size maps, already
        denoised and refilled at their own size) is only resampled.
        """
        rgb = img[..., :3] if img.ndim == 3 else img
        coverage = img[..., 3] if img.ndim == 3 and img.shape[2] == 4 else None
        if not edge_centers and tuple(rgb.shape[1::-1]) == tuple(size):
            shrunk, covered = rgb, coverage
        else:
            shrunk, covered = ptk.ImgUtils.resize_into_cell(
                rgb, size, coverage=coverage, edge_centers=edge_centers
            )
        if coverage is None:
            return shrunk
        own = covered > self._COVERAGE_OWN
        if not own.any():
            return shrunk
        shrunk, own = self._denoise_and_continue(shrunk, own, self.denoise)
        if not own.all():
            shrunk = ptk.ImgUtils.dilate_image(shrunk, mask=own)
        return shrunk

    #: Texels a denoise window reaches past its centre: ``denoise_image``'s
    #: radius-2 windows fit a line per window, then average the lines of every
    #: window over a texel -- two radii. The island is continued this far
    #: before the denoise so no window an edge would truncate is.
    _DENOISE_REACH: int = 4

    @classmethod
    def _denoise_and_continue(
        cls, rgb: Any, own: Any, denoise: bool
    ) -> Tuple[Any, Any]:
        """Denoise *own*'s texels and grow it one ring, both CONTINUING its slope.

        A denoise window an island's edge truncates averages the light from
        inside the island, and a gutter texel refilled by averaging holds the
        light from further in still: across a 3D edge two cells share, each
        side then shows its own interior, a step. So the island is first
        continued by its own slope (``ptk.ImgUtils.extrapolate_fill``) under
        the denoise -- every window then sees the ramp go on -- and the first
        ring past it, the texels the bake's coverage erode left empty, is
        continued the same way rather than copied. The far gutter stays the
        caller's dilation.

        Returns:
            ``(rgb, own)`` -- *own* grown by the continued ring.
        """
        import numpy as np

        if denoise and own.any():
            padded, reach = ptk.ImgUtils.extrapolate_fill(
                rgb, own, rings=cls._DENOISE_REACH
            )
            clean = ptk.ImgUtils.denoise_image(padded, mask=reach)
            rgb = np.where(own[..., None] if rgb.ndim == 3 else own, clean, rgb)
        return ptk.ImgUtils.extrapolate_fill(rgb, own, rings=1)

    #: Coverage-mask refill (see :meth:`_dilate_lightmap`). A texel is this
    #: object's lighting only if the lightmap UV layout covers ALL of it --
    #: :meth:`pythontk.ImgUtils.rasterize_uv_triangles` reports 255 for that.
    #: A partially covered texel is part island, part edge EXTENSION, and the
    #: extension is not this object's lighting: Arnold renders it physically,
    #: and a point just past a wall panel's edge is coplanar with the
    #: neighboring panel, so its rays hit that panel and it bakes dark. At
    #: 40% island / 60% extension the texel lands at ~0.4x its true value.
    _COVERAGE_FULL: int = 255

    #: Extra texels eroded off the fully-covered mask, in units of the
    #: reconstruction filter's REACH (``TextureBaker.filter_width`` 2.0 spans
    #: +/-1 texel). A texel can be fully covered and still collect extension
    #: samples through the filter tail, and the refill continues the interior
    #: outward over whatever this drops.
    #:
    #: This is LOAD-BEARING, not a refinement -- do not set it to 0 expecting a
    #: milder version of the same fix. A/B over one production bake, 12 panels
    #: at 256: coverage with NO erosion barely moves the delivered border
    #: (mean deviation 5.32% -> 5.00%, texels off by >10% 573 -> 547), because
    #: the texels carrying the contamination are mostly FULLY covered ones
    #: sitting a filter-tail away from the border, not the partial ones. One
    #: ring takes it to 1.87% / 54. A second ring trades further (1.35% / 60):
    #: better on the mean, no better on the count, and a texel of real signal
    #: more expensive -- which stops being free after the plan-first port,
    #: where an island is tens of texels across rather than hundreds.
    _COVERAGE_ERODE: int = 1

    #: Supersampling for the coverage raster, by map size. The rasterizer's
    #: scratch is dominated by its ``(size * ss)^2`` byte grid, so 4 costs ~5 MB
    #: at 512 and ~83 MB at 2048 -- fine -- but ~335 MB at 4096, inside a DCC
    #: already holding the scene being baked. 2 brings that to ~134 MB and
    #: still resolves coverage to a quarter texel, far finer than the
    #: all-or-nothing test it feeds.
    _COVERAGE_SUPERSAMPLE_MAX_SIZE: int = 2048

    @classmethod
    def _went_without(cls, obj: str, what: str, cost: str, error: Exception) -> None:
        """Say that a read of *obj* failed and what the bake does without it
        (CODE_STANDARD §8). Each such read only shapes a bake -- a crop, a
        cell's shape or weight, a stitch, a map's name -- so the bake goes
        on, never silently. The reads a bake repeats are held for it
        (:meth:`_cached_reads`): said once a read, not at each use."""
        cls.logger.warning(
            "%s: %s not read (%s); %s.", CoreUtils.leaf_name(obj), what, error, cost
        )

    @classmethod
    def _lightmap_set(cls, obj: str) -> Optional[Tuple[str, str]]:
        """``(shape, uv_set)`` for *obj*'s lightmap layout, or ``None``.

        THE definition of "the set the bake rendered", shared by every reader
        of that layout (:meth:`_lightmap_uv_bbox` for the crop,
        :meth:`_lightmap_uv_triangles` for the coverage mask). One resolution
        so a crop and the mask applied to the image it crops can never
        disagree about which set they are describing. ``None`` on anything
        missing -- no shape, no lightmap set -- so callers degrade instead of
        raising: a bake must never be lost to a diagnostic. A query that fails
        is named (:meth:`_went_without`).
        """
        try:
            shape = NodeUtils.get_shape(obj)
            if not shape:
                return None
            uv_set = UvDiagnostics.find_lightmap_uv_set(shape)
            return (shape, uv_set) if uv_set else None
        except Exception as error:
            cls._went_without(
                obj, "its lightmap UV set", "it is baked as one with none", error
            )
            return None

    def _lightmap_uv_bbox(
        self, obj: str
    ) -> Optional[Tuple[float, float, float, float]]:
        """``(u0, v0, u1, v1)`` of *obj*'s lightmap-set islands, or ``None``.

        The bounds of the triangles the bake RENDERED
        (:meth:`_lightmap_uv_triangles`), so a crop can never disagree with the
        coverage mask or the layout the engine samples -- and the one read
        serves both. It used to be a read of its own, through a current-UV-set
        switch and ``polyEvaluate -boundingBox2d``, twice per atlas tile. A UV
        no face uses no longer widens it, which is also what the crop wants:
        nothing renders there. ``None`` -- no shape, no lightmap set, or any
        query failure -- means "don't crop"; the pack must never lose a bake
        to a diagnostic.
        """
        triangles = self._lightmap_uv_triangles(obj)
        if triangles is None:
            return None
        try:
            flat = triangles.reshape(-1, 2)
            (u0, v0), (u1, v1) = flat.min(axis=0), flat.max(axis=0)
            return (float(u0), float(v0), float(u1), float(v1))
        except Exception:
            return None

    def _lightmap_uv_triangles(self, obj: str):
        """*obj*'s lightmap-set UV triangles ``(N, 3, 2)``, or ``None``.

        The layout the bake RENDERED, so a coverage mask built from this
        cannot disagree with the image it masks. ``None`` -- no shape, no
        lightmap set, an empty layout, or any query failure -- means "no
        coverage evidence", and the refill falls back to alpha alone: a bake
        must never be lost to a diagnostic. Read once per bake
        (:meth:`_cached_reads`): the tile plan, the coverage mask and the crop
        all ask.
        """
        return self._cached("uv_layout", obj, self._read_lightmap_uv_triangles)

    @classmethod
    def _read_lightmap_uv_triangles(cls, obj: str):
        """:meth:`_lightmap_uv_triangles`, uncached."""
        resolved = cls._lightmap_set(obj)
        if resolved is None:
            return None
        shape, uv_set = resolved
        try:
            triangles = UvUtils.get_uv_triangles(shape, uv_set)
            return triangles if len(triangles) else None
        except Exception as error:
            cls._went_without(
                obj,
                "its lightmap UVs",
                "it is packed uncropped and dilated by its alpha alone",
                error,
            )
            return None

    def _boundary_edges(self, obj: str):
        """*obj*'s open mesh edges in world space with their lightmap UVs, or ``None``.

        ``(E, 16)`` rows ``p0(3) p1(3) uv0(2) uv1(2) normal(3) inward(3)`` --
        *inward* points from the edge into its face, in the face's plane. Per
        INSTANCE path, so each copy of a shared mesh stands where it stands.
        Read once per bake (:meth:`_cached_reads`).
        """
        return self._cached("boundary", obj, self._read_boundary_edges)

    @classmethod
    def _read_boundary_edges(cls, obj: str):
        """:meth:`_boundary_edges`, uncached."""
        import maya.api.OpenMaya as om
        import numpy as np

        resolved = cls._lightmap_set(obj)
        if resolved is None:
            return None
        shape, uv_set = resolved
        try:
            # The INSTANCE's shape path (this transform's, not the shape's
            # first): an instanced mesh is one node under many transforms.
            selection = om.MSelectionList()
            selection.add(f"{obj}|{shape.rsplit('|', 1)[-1]}")
            dag = selection.getDagPath(0)
            # Arrays, never MItMeshPolygon: its getNormal() access-violates in
            # PolyEngine on a mesh carrying invalid components (the production
            # soldering table, 2026-10-02) -- so the open edges are counted off
            # the face loops and each face's normal is its own (Newell's).
            mesh = om.MFnMesh(dag)
            points = np.array(
                [(p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kWorld)]
            )
            counts, verts = mesh.getVertices()
            uv_counts, uv_ids = mesh.getAssignedUVs(uv_set)
            us, vs = mesh.getUVs(uv_set)
            loops, offset, uv_offset = [], 0, 0
            uses: Dict[Tuple[int, int], int] = {}
            for count, uv_count in zip(counts, uv_counts):
                loop = list(verts[offset : offset + count])
                uv_loop = list(uv_ids[uv_offset : uv_offset + uv_count])
                offset += count
                uv_offset += uv_count
                for k, a in enumerate(loop):
                    key = tuple(sorted((a, loop[(k + 1) % count])))
                    uses[key] = uses.get(key, 0) + 1
                if uv_count == count:
                    loops.append((loop, uv_loop))
            rows = []
            for loop, uv_loop in loops:
                corners = points[loop]
                normal = np.cross(corners, np.roll(corners, -1, axis=0)).sum(axis=0)
                if not np.linalg.norm(normal) > 0:
                    continue  # degenerate: faces no way
                centre = corners.mean(axis=0)
                for k, a in enumerate(loop):
                    nxt = (k + 1) % len(loop)
                    b = loop[nxt]
                    if uses.get(tuple(sorted((a, b)))) != 1:
                        continue
                    pa, pb = points[a], points[b]
                    along = (pb - pa) / max(float(np.linalg.norm(pb - pa)), 1e-12)
                    inward = (centre - pa) - ((centre - pa) @ along) * along
                    ia, ib = uv_loop[k], uv_loop[nxt]
                    rows.append(
                        (*pa, *pb, us[ia], vs[ia], us[ib], vs[ib], *normal, *inward)
                    )
            return np.array(rows, dtype=np.float64) if rows else None
        except Exception as error:
            cls._went_without(
                obj,
                "its open edges",
                "its seams are not stitched to its neighbors'",
                error,
            )
            return None

    def _seam_pairs(self, placed: List[Tuple[str, List[float]]], size: int, hold=()):
        """``(N, 4)`` atlas pixel pairs where two members sample one 3D point of a shared edge.

        For :meth:`pythontk.ImgUtils.stitch_seams`. Every open edge of one
        member that runs along an open edge of another (collinear,
        overlapping, faces in one plane on opposite sides --
        :attr:`_SEAM_TOLERANCE`, :attr:`_SEAM_COPLANAR`) is sampled twice per
        atlas texel along the overlap, each sample the same 3D point read
        through each member's own lightmap UVs and published rect. The
        matching is DCC-agnostic and shared with blendertk's twin
        (``ptk.ImgUtils.atlas_seam_pairs``); only the edges are read here
        (:meth:`_boundary_edges`). Empty when nothing is shared.

        *hold* names members whose cells are left as they are (an atlas
        written in place, :meth:`_pack_in_place`): their seams with each other
        were stitched when they were packed, so only a seam with at least one
        free member is paired -- the held members are matched as ONE member,
        each edge already in atlas space.
        """
        hold = set(hold or ())
        edges = [self._boundary_edges(obj) for obj, _rect in placed]
        rects = [list(rect) for _obj, rect in placed]
        if hold:
            free, held = [], []
            for (obj, rect), member in zip(placed, edges):
                if member is not None:
                    (held if obj in hold else free).append(
                        self._edges_in_atlas(member, rect)
                    )
            import numpy as np

            edges = free + ([np.concatenate(held)] if held else [])
            rects = [list(self._IDENTITY_SCALE_OFFSET)] * len(edges)
        return ptk.ImgUtils.atlas_seam_pairs(
            edges,
            rects,
            size,
            tolerance=self._SEAM_TOLERANCE,
            coplanar=self._SEAM_COPLANAR,
        )

    def _surface_area(self, obj: str) -> float:
        """World-space surface area of *obj* (atlas texel weight), read once
        per bake (:meth:`_cached_reads`): the plan, the cell and the pack each
        ask."""
        return self._cached("surface_area", obj, self._read_surface_area)

    @classmethod
    def _read_surface_area(cls, obj: str) -> float:
        """:meth:`_surface_area`, uncached; 1.0 on failure, named
        (:meth:`_went_without`)."""
        try:
            area = cmds.polyEvaluate(obj, worldArea=True)
            area = area[0] if isinstance(area, (list, tuple)) else area
            return float(area) if area and float(area) > 0 else 1.0
        except Exception as error:
            cls._went_without(
                obj, "its surface area", "its atlas cell is weighted as one unit", error
            )
            return 1.0

    def _apply_intensity(self, paths, intensity: float) -> None:
        """Scale each unique lightmap file's texels by *intensity*, once.

        Files shared by several objects (an atlas) are deduped by abspath so
        they scale exactly once per call. :meth:`bake` calls it on the maps it
        has just written, which is what makes it once per map. A file that
        can't be read is left untouched and logged -- the record is worth more
        than the multiplier.
        """
        if TextureBaker._cv2() is None:
            self.logger.warning(
                "Intensity %.3f NOT applied: cv2 is not installed.", intensity
            )
            return

        for path in {os.path.abspath(p) for p in paths}:
            try:
                img = TextureBaker._read_exr(path)
                if img is None:
                    raise RuntimeError("unreadable EXR")
                bgr = img[..., :3] if img.ndim == 3 else img
                self._write_lightmap_exr(path, bgr * float(intensity))
            except Exception as e:
                self.logger.warning(
                    "Intensity %.3f NOT applied to %s: %s",
                    intensity,
                    os.path.basename(path),
                    e,
                )

    # ------------------------------------------------------------------
    # Combine -- a split group's maps packed into one atlas, no render
    # ------------------------------------------------------------------

    def _write_tile(self, path: str, texels: Any, obj: str) -> None:
        """Write *obj*'s tile, its gutters filled as a baked one's are."""
        self._write_lightmap_exr(path, texels)
        self._dilate_lightmap(
            path,
            0.05,
            uv_triangles=self._lightmap_uv_triangles(obj),
            keep_coverage=True,
        )

    @staticmethod
    def _map_dims(path: str) -> Tuple[int, int]:
        """``(width, height)`` of the map at *path* -- ``(0, 0)`` unread."""
        image = TextureBaker._read_exr(path)
        return (0, 0) if image is None else (image.shape[1], image.shape[0])

    @contextlib.contextmanager
    def _at_resolution(self, size: int):
        """This baker at *size* px for the block -- its plan and pack; the
        baker that renders is left alone (nothing renders in one)."""
        was = self._resolution
        self._resolution = int(size)
        try:
            yield
        finally:
            self._resolution = was

    @classmethod
    def _merge_duplicates(cls, objects: List[str]) -> None:
        """Merge the duplicate materials *objects* use into one
        (``MatUtils.reassign_duplicate_materials``: verified, the duplicates
        deleted) -- what split their maps."""
        shaders = sorted(set(cls._materials_of(objects)))
        if len(shaders) > 1:
            MatUtils.reassign_duplicate_materials(shaders, delete=True)

    @contextlib.contextmanager
    def _muted_environment(self):
        """Hide the scene's environment lights for the bake when asked to.

        ``include_environment=False`` means "bake the room's own lights, not
        the world": the HDRI skydome is hidden for the duration and restored
        after, so the scene is handed back exactly as it was found. Hiding the
        TRANSFORM is Maya's own "switched off" for a light, and it is what
        :meth:`LightUtils.light_contributes` already reads, so the mute and the
        "is this scene lit" question cannot disagree.

        A dome whose visibility is locked or connected is left alone with a
        warning rather than failing the bake -- and is then reported by the
        unlit check like any other light that is on.
        """
        domes: List[str] = []
        if not self.include_environment and cmds is not None:
            for shape in LightUtils.environment_lights():
                domes += cmds.listRelatives(shape, parent=True, fullPath=True) or [
                    shape
                ]
        with self._switched_off(domes, "environment light") as muted:
            if muted:
                self.logger.info(
                    "Include Environment is off: %d environment light(s) muted "
                    "for this bake.",
                    len(muted),
                )
            yield

    # ------------------------------------------------------------------
    # Which lights light the bake (Include Scene Lighting / Hidden Lights)
    # ------------------------------------------------------------------

    def _bake_lights(self, scope: Optional[List[str]] = None
    ) -> "LightmapBaker._BakeLights":
        """Which of the scene's lights a bake of *scope* renders with.

        One answer for the bake, its probe, :meth:`preflight`'s refusal and
        :meth:`_light_audit`:

        * the scene's fixtures -- every one with :attr:`include_scene_lights`,
          else the Scope's own (:meth:`_scope_lights`; *scope* ``None`` reads
          the selection; inside :meth:`_lit_as`, the recorded rule's, by
          transform) -- the rest *outside*, switched off for the bake;
        * the environment (:meth:`LightUtils.environment_lights`) by
          :attr:`include_environment` alone: it is the world, in the Scope or
          not (:meth:`_muted_environment` leaves it out);
        * with :attr:`include_hidden_lights`, those of them switched off as
          authored -- inherited visibility (:meth:`DisplayUtils.is_visible`),
          at a non-zero intensity -- which the bake switches on
          (:meth:`_switched_on`).
        """
        plan = self._BakeLights()
        if cmds is None:
            return plan
        environment = set(LightUtils.environment_lights())
        held = (getattr(self, "_rule", None) or {}).get("scope")
        if self.include_scene_lights:
            inside = None
        elif held is not None:
            # A re-bake lit as recorded (:meth:`_lit_as`): the Scope's lights
            # by transform -- one renamed or deleted since is no longer among
            # them.
            ids = set(held)
            inside = {
                light
                for light in LightUtils.all_lights()
                if (cmds.listRelatives(light, parent=True, fullPath=True) or [light])[0]
                in ids
            }
        else:
            inside = set(self._scope_lights(scope))
        for light in LightUtils.all_lights():
            if light in environment:
                if self.include_environment:
                    plan.lights.append(light)
            elif inside is None or light in inside:
                plan.lights.append(light)
            else:
                plan.outside.append(light)
        if self.include_hidden_lights:
            plan.hidden = [
                light for light in plan.lights if self._off_as_authored(light)
            ]
        return plan

    @staticmethod
    def _off_as_authored(light: str) -> bool:
        """Whether *light* is hidden -- by its own flags or a parent's -- at a
        non-zero intensity: a light Include Hidden Lights would switch on.
        Unreadable is not hidden (nothing to switch on)."""
        try:
            if DisplayUtils.is_visible(light, consider_templated_visible=True):
                return False
            return float(cmds.getAttr(f"{light}.intensity")) != 0.0
        except (RuntimeError, ValueError, TypeError):
            return False

    @staticmethod
    def scope_meshes(scope: str = "selected") -> List[str]:
        """The meshes a Scope word names, before the Exclude set: what the
        Lightmap Baker panel's Bake hands :meth:`bake` (its lights ride beside
        them, :meth:`scope_lights`).

        The words are :class:`pythontk.HandoffScope`'s -- ``selected``,
        ``visible``, ``scene`` (its synonym for ``all``); anything unknown
        reads the selection. ``visible`` and ``scene`` gather across the scene
        so a bake needn't be preceded by a manual select-all; ``selected``
        takes the selection, a group standing for the meshes under it (a bake
        set's members are often groups). Every word resolves through
        :meth:`TextureBaker.resolve_meshes` -- the one definition of
        "bakeable" -- so a selection that also holds the room's lights bakes
        the geometry instead of asking Arnold to render a light, and a
        lights-only selection reads as nothing to bake. Mirror of blendertk's
        (mesh objects there).
        """
        if cmds is None:
            return []

        def scene_meshes():
            # Every DAG PATH of every mesh: an instanced shape is ONE node
            # under several transforms, and a listing of nodes names it once
            # -- the production room's Scene scope reached 21 of its 61
            # visible meshes, its 40 instanced walls and props missed (a
            # group instance hides from a transform listing the same way).
            # ``or []``: an empty scene is an answer, not "can't enumerate".
            return (
                cmds.ls(
                    type="mesh", dag=True, allPaths=True, noIntermediate=True, long=True
                )
                or []
            )

        def visible_meshes():
            return [path for path in scene_meshes() if DisplayUtils.is_visible(path)]

        pool = ptk.HandoffScope.resolve(
            scope,
            selected=lambda: cmds.ls(selection=True, long=True),
            all=scene_meshes,
            visible=visible_meshes,
        )
        return TextureBaker.resolve_meshes(pool or [], descendants=True)

    @classmethod
    def scope_lights(cls, scope: str = "selected") -> List[str]:
        """The light shapes a Scope word holds: what lights a bake of
        :meth:`scope_meshes` with :attr:`include_scene_lights` off.

        The same words, read for lights: the lights selected or under the
        selection (:meth:`_scope_lights`), every visible one, or every one in
        the scene. Mirror of blendertk's (light objects there).
        """
        if cmds is None:
            return []
        return list(
            ptk.HandoffScope.resolve(
                scope,
                selected=lambda: cls._scope_lights(None),
                all=LightUtils.all_lights,
                visible=lambda: [
                    light
                    for light in LightUtils.all_lights()
                    if DisplayUtils.is_visible(light, consider_templated_visible=True)
                ],
            )
            or []
        )

    @staticmethod
    def select(objects) -> List[str]:
        """Make *objects* the selection -- those that exist, by name or DAG
        path, hidden ones too -- or clear it when none does: what the Lightmap
        Baker panel's set rows and map picks select with. Returns the long
        names selected. Mirror of blendertk's, which leaves out what its view
        layer cannot select.
        """
        if cmds is None:
            return []
        names = [str(obj) for obj in objects or () if obj]
        # ``cmds.ls([])`` would list the whole scene: no names, nothing selected.
        nodes = (cmds.ls(names, long=True) or []) if names else []
        if nodes:
            cmds.select(nodes, replace=True)
        else:
            cmds.select(clear=True)
        return nodes

    @staticmethod
    def _scope_lights(objects: Optional[List[str]] = None) -> List[str]:
        """The light shapes in *objects* or under them: the Scope's own lights.

        What a bake renders with Include Scene Lighting off, read off what the
        bake was HANDED rather than its meshes: ``TextureBaker.resolve_meshes``
        keeps surfaces only. A set stands for its members
        (:meth:`NodeUtils.expand_sets`) and every node for everything under it
        -- a light parented under a lamp's mesh is the lamp's. ``None`` reads
        the selection. Matched by node, not path, so an instanced light is
        found whichever path names it.
        """
        if cmds is None:
            return []
        if objects is None:
            objects = cmds.ls(selection=True, long=True) or []
        nodes = (
            cmds.ls(NodeUtils.expand_sets(objects), long=True, objectsOnly=True)
            if objects
            else []
        ) or []
        if not nodes:
            return []
        below = cmds.listRelatives(nodes, allDescendents=True, fullPath=True) or []
        held = set(cmds.ls(nodes + below, uuid=True) or [])
        return [
            light
            for light in LightUtils.all_lights()
            if (cmds.ls(light, uuid=True) or [None])[0] in held
        ]

    @contextlib.contextmanager
    def _lighting(self, scope: Optional[List[str]] = None):
        """Light the scene for a bake of *scope* as :meth:`_bake_lights` says;
        hand it back as found after, however the bake ends.

        The environment muted while :attr:`include_environment` is off
        (:meth:`_muted_environment`), the lights outside the Scope switched
        off while :attr:`include_scene_lights` is (by their transforms, as the
        dome is: Maya's own "switched off" for a light, and what
        :meth:`LightUtils.light_contributes` reads), and the hidden ones
        switched on while :attr:`include_hidden_lights` is
        (:meth:`_switched_on`). Re-entrant: the outermost entry decides, so
        :meth:`bake` sets it from what it was HANDED -- lights and groups
        included -- and the mechanisms below it, which see meshes alone, keep
        that. Yields the :class:`_BakeLights` in force.

        The scene is posed as it rests for the block
        (``XformUtils.at_rest``): every render passes here -- the
        bake's, a direct :meth:`bake_atlas`, :meth:`bake_separated` or
        :meth:`bake_probe` -- so none renders the frame the scene was left on.
        """
        if getattr(self, "_lit", None) is not None:
            yield self._lit
            return
        with XformUtils.at_rest():
            plan = self._bake_lights(scope)
            outside = [
                (cmds.listRelatives(light, parent=True, fullPath=True) or [light])[0]
                for light in plan.outside
            ]
            self._lit = self._last_lit = plan
            try:
                with (
                    self._muted_environment(),
                    self._switched_off(outside, "light outside the Scope") as off,
                    self._switched_on(plan.hidden),
                ):
                    if off:
                        self.logger.info(
                            "Include Scene Lighting is off: %d light(s) outside "
                            "the Scope switched off for this bake: %s",
                            len(off),
                            ", ".join(CoreUtils.leaf_name(n) for n in off[:8])
                            + (" ..." if len(off) > 8 else ""),
                        )
                    yield plan
            finally:
                self._lit = None

    @staticmethod
    def _hiding_plugs(node: str) -> List[str]:
        """The plugs that switch *node* itself off -- what
        :meth:`DisplayUtils.is_visible` reads on each node of a path: its
        visibility, its level-of-detail visibility, and an enabled drawing
        override's visibility."""
        plugs = [
            f"{node}.{attr}"
            for attr in ("visibility", "lodVisibility")
            if not cmds.getAttr(f"{node}.{attr}")
        ]
        if cmds.getAttr(f"{node}.overrideEnabled") and not cmds.getAttr(
            f"{node}.overrideVisibility"
        ):
            plugs.append(f"{node}.overrideVisibility")
        return plugs

    @staticmethod
    def _writable(plug: str) -> bool:
        """Whether a ``setAttr`` can move *plug*: not locked, and not driven --
        an animation curve drives a visibility, a display layer the whole
        drawing override (its compound, so its children read as free)."""
        try:
            if cmds.getAttr(plug, lock=True) or cmds.connectionInfo(
                plug, isDestination=True
            ):
                return False
            node, attr = plug.split(".", 1)
            if attr.startswith("override"):
                return not cmds.connectionInfo(
                    f"{node}.drawOverride", isDestination=True
                )
            return True
        except (RuntimeError, ValueError):
            return False

    def _hiding_path(self, light: str) -> Optional[Tuple[List[str], List[str]]]:
        """``(opened, plugs)`` for a hidden *light*, or ``None`` when one cannot be written.

        *plugs* are every :meth:`_hiding_plugs` on its path, the light's own
        and each parent's; *opened* is the path from the light up to the
        highest node one of them hides -- the nodes switching it on shows.
        ``None`` when a plug is locked or driven (:meth:`_writable`).
        """
        try:
            path = [light]
            while True:
                parent = cmds.listRelatives(path[-1], parent=True, fullPath=True)
                if not parent:
                    break
                path.append(parent[0])
            hiders = [
                (index, plug)
                for index, node in enumerate(path)
                for plug in self._hiding_plugs(node)
            ]
        except (RuntimeError, ValueError, TypeError):
            return None
        if not all(self._writable(plug) for _index, plug in hiders):
            return None
        top = max((index for index, _plug in hiders), default=-1)
        return path[: top + 1], [plug for _index, plug in hiders]

    @contextlib.contextmanager
    def _switched_on(self, lights: List[str]):
        """Switch the hidden *lights* on for the duration -- and nothing else with them.

        A light is off by a plug on its path (:meth:`_hiding_plugs`): its own,
        or a group's above it. Each is turned on, and every other child of a
        node that turning shows -- a mesh the same group hides, a light outside
        the set -- is switched off by its own visibility, so the render gains
        the light alone. Handed back as found, however the body ends. A light
        behind a plug that cannot be written (locked; driven by a display
        layer or an animation), or whose group holds a child that cannot be
        switched off, is named and left off: never a failed bake.

        Yields the lights it switched on.
        """
        opened: Dict[str, Tuple[List[str], List[str]]] = {}
        for light in dict.fromkeys(lights or []):
            path = self._hiding_path(light)
            if path is None:
                self.logger.warning(
                    "Include Hidden Lights: could not switch on %s -- its "
                    "visibility, or a parent group's, is locked or driven (a "
                    "display layer, an animation). It stays off for this bake.",
                    CoreUtils.leaf_name(light),
                )
            elif path[1]:
                opened[light] = path
        hide: List[str] = []
        while opened:
            shown = {node for segment, _plugs in opened.values() for node in segment}
            hide, blocked = [], {}
            for light, (segment, _plugs) in opened.items():
                for node in segment[1:]:
                    for child in (
                        cmds.listRelatives(node, children=True, fullPath=True) or []
                    ):
                        if child in shown or not cmds.getAttr(f"{child}.visibility"):
                            continue
                        if self._writable(f"{child}.visibility"):
                            hide.append(child)
                        else:
                            blocked.setdefault(light, child)
            if not blocked:
                break
            for light, child in blocked.items():
                self.logger.warning(
                    "Include Hidden Lights: could not switch on %s -- it would "
                    "show %s, whose visibility is locked or driven. It stays "
                    "off for this bake.",
                    CoreUtils.leaf_name(light),
                    CoreUtils.leaf_name(child),
                )
                del opened[light]
        if not opened:
            hide = []  # every light left off: nothing is opened, so nothing hides
        restore: List[Tuple[str, Any]] = []

        def write(plug: str, value: Any) -> None:
            try:
                was = cmds.getAttr(plug)
                if bool(was) != bool(value):
                    cmds.setAttr(plug, value)
                    restore.append((plug, was))
            except Exception as e:  # never fail a bake over a switch
                self.logger.warning("Could not set %s: %s", plug, e)

        try:
            for child in dict.fromkeys(hide):
                write(f"{child}.visibility", False)
            for _segment, plugs in opened.values():
                for plug in plugs:
                    write(plug, True)
            if opened:
                self.logger.info(
                    "Include Hidden Lights: %d hidden light(s) switched on for "
                    "this bake: %s",
                    len(opened),
                    ", ".join(CoreUtils.leaf_name(n) for n in list(opened)[:8])
                    + (" ..." if len(opened) > 8 else ""),
                )
            yield list(opened)
        finally:
            for plug, was in reversed(restore):
                try:
                    cmds.setAttr(plug, was)
                except Exception as e:  # never leave the scene changed silently
                    self.logger.error("Could not restore %s: %s", plug, e)

    def _isolation_passes(
        self, targets: List[str]
    ) -> Tuple[List[Tuple[List[str], List[str]]], "set"]:
        """``(passes, isolated)``: *targets* as render passes, and every isolated mesh.

        Each pass is ``(bake, render)``: the targets it bakes, and the
        isolated meshes it keeps in its render beside them. The targets no
        :class:`LightmapIsolateSet` member covers go together, then those of
        each member alone, with every mesh of that member in the render
        (:meth:`LightmapIsolateSet.groups` -- a door with the glass under it,
        baked or not) and the members that carry it
        (:meth:`LightmapIsolateSet.carried_by` -- the door a small door is set
        in). One pass, *targets* as given, when none of them is isolated.
        *isolated* holds the long names of the set's meshes, targets or not:
        :meth:`_out_of_render` takes each pass's others out.
        """
        groups = [
            cmds.ls(group, long=True) or [] for group in LightmapIsolateSet.groups()
        ]
        carried = LightmapIsolateSet.carried_by(groups)
        isolated = {m for group in groups for m in group}
        alone = [
            ([t for t in targets if t in group], group + carriers)
            for group, carriers in zip(groups, carried)
        ]
        # By name: a set's member order is Maya's, and a log should repeat.
        alone = sorted((bake, group) for bake, group in alone if bake)
        if not alone:
            return [(list(targets), [])], isolated
        rest = [t for t in targets if t not in isolated]
        self.logger.info(
            "%d isolated object(s) (%s) bake in passes of their own, out of "
            "every other object's render: %s",
            len(alone),
            LightmapIsolateSet.SET_NAME,
            ", ".join(CoreUtils.leaf_name(bake[0]) for bake, _ in alone[:8])
            + (" ..." if len(alone) > 8 else ""),
        )
        return ([(rest, [])] if rest else []) + alone, isolated

    @contextlib.contextmanager
    def _out_of_render(
        self,
        targets: List[str],
        isolated: "set" = frozenset(),
        keep: List[str] = (),
    ):
        """Take what moves out of the render of a bake of *targets*.

        A bake renders what it bakes, what was baked before
        (:meth:`LightmapRecords.baked_objects`) and the scene's
        :class:`LightmapExcludeSet` -- the static scene. Any other visible
        mesh moves (an interactive prop, never baked), and a shadow or bounce
        it cast would stay in the maps wherever it went: props on a production
        cart shadowed the cart's map (2026-10-07). So does every *isolated*
        mesh (:class:`LightmapIsolateSet`, long names) but the pass's own
        member's (*keep*: a door and the glass under it), a target of this
        bake or baked before alike: a locker door's shadow on its cabinet. Each
        is switched off by its own mesh's ``visibility``
        (:meth:`_unbaked_visible`: never an instance of a mesh that stays,
        never a transform with something below it) for the bake, and handed
        back as found. Yields the shapes taken out.
        """
        others = set(isolated) - set(keep)
        # What it is handed stays (the entry point left out what moves); of the
        # rest of the room, what the animation moves does not.
        static = (cmds.ls(list(targets) + list(keep), long=True) or []) + self._staying(
            cmds.ls(LightmapRecords.baked_objects() + LightmapExcludeSet.meshes(), long=True) or []
        )
        movers, _shared = self._unbaked_visible(
            [m for m in static or [] if m not in others]
        )
        with self._switched_off(self._mesh_shapes(movers), "unbaked mesh") as off:
            # Named by what was switched off: a locked one was warned of apart.
            named = list(dict.fromkeys(s.rpartition("|")[0] for s in off))
            if others:
                named = [n for n in named if n not in others]
            if named:
                self.logger.info(
                    "%d unbaked mesh(es) are out of this bake's render: neither "
                    "baked now, baked before, nor in the Exclude set (%s), they "
                    "move, so they cast no shadow into the maps. Add a static "
                    "one to the Exclude set to keep its shadow: %s",
                    len(named),
                    LightmapExcludeSet.SET_NAME,
                    ", ".join(CoreUtils.leaf_name(m) for m in named[:8])
                    + (" ..." if len(named) > 8 else ""),
                )
            yield off

    @staticmethod
    def _mesh_shapes(nodes: List[str]) -> List[str]:
        """The mesh shapes of *nodes* -- their own, never a child's."""
        return [
            shape
            for node in nodes
            for shape in cmds.listRelatives(
                node, shapes=True, noIntermediate=True, fullPath=True, type="mesh"
            )
            or []
        ]

    @contextlib.contextmanager
    def _switched_off(self, nodes: List[str], what: str):
        """Switch *nodes*' ``visibility`` off for the duration; yield those it took.

        Restored as found on the way out, however the body ends. A node whose
        visibility is locked or connected is left alone with a warning naming
        it as *what*, rather than failing the bake.
        """
        restore: Dict[str, Any] = {}
        for node in dict.fromkeys(nodes):
            attr = f"{node}.visibility"
            try:
                was = cmds.getAttr(attr)
                if was:
                    cmds.setAttr(attr, 0)
            except Exception as e:
                self.logger.warning("Could not switch off %s %s: %s", what, node, e)
                continue
            if was:
                restore[attr] = was
        try:
            yield [attr.rpartition(".")[0] for attr in restore]
        finally:
            for attr, was in restore.items():
                try:
                    cmds.setAttr(attr, was)
                except Exception as e:  # never leave the scene changed silently
                    self.logger.error("Could not restore %s: %s", attr, e)

    def _warn_if_unlit_scene(self) -> None:
        """Warn (once per instance) when the scene has no light source to bake.

        A lightless bake silently produces a black lightmap -- worth a loud
        hint. Emissive-material-only scenes still trip this; it is a warning,
        not a gate.
        """
        if self._warned_no_lights or cmds is None:
            return
        # The lights this bake renders with (:meth:`_bake_lights`, the set the
        # refusal reads): Maya's AND Arnold's, from the one enumeration (a
        # local ``ls`` drifted: it lacked aiLightPortal). An environment the
        # bake is about to MUTE is not a light source for it, so a room lit
        # only by an HDRI still gets the warning when Include Environment is
        # off -- which is exactly when it is needed -- and neither is a light
        # outside the Scope with Include Scene Lighting off.
        plan = getattr(self, "_lit", None) or self._bake_lights()
        if plan.lights:
            return
        self._warned_no_lights = True
        if not self.include_scene_lights:
            message = (
                "No lights in the Scope, and Include Scene Lighting is off: "
                "the scene's other lights are switched off for the bake -- the "
                "lightmap will bake black (unless emissive materials"
                + (
                    " or the environment light it)."
                    if self.include_environment
                    else " light it)."
                )
            )
        elif self.include_environment:
            message = (
                "No lights found in the scene -- the lightmap will bake black "
                "(unless emissive materials are the only light source)."
            )
        else:
            message = (
                "No lights found in the scene other than the environment, "
                "which Include Environment is set to leave out -- the lightmap "
                "will bake black (unless emissive materials light it)."
            )
        self.logger.warning(message)

    @classmethod
    def _write_lightmap_exr(cls, path: str, bgr) -> None:
        """Sanitize *bgr* and write it as a half-float EXR (in place policy).

        NaN -> 0 and +/-inf -> clamp: one bad ray in a raw bake would
        otherwise spread through gutter dilation / atlas resize into clean
        texels. Half-float halves disk + Unity import cost with no visible
        loss for lightmap data.
        """
        import numpy as np

        bgr = np.asarray(bgr, dtype=np.float32)
        if not np.isfinite(bgr).all():
            bad = int((~np.isfinite(bgr)).sum())
            cls.logger.warning(
                "%s: %d non-finite texel value(s) sanitized.",
                os.path.basename(path),
                bad,
            )
            bgr = np.nan_to_num(bgr, nan=0.0, posinf=cls.HALF_FLOAT_MAX, neginf=0.0)
        np.clip(bgr, 0.0, cls.HALF_FLOAT_MAX, out=bgr)
        # The atlas path writes into the CALLER's output dir, whose first file
        # may be this one; the write is staged and raises rather than return
        # False (callers delete per-object maps once it returns).
        TextureBaker._write_exr(path, bgr)

    @classmethod
    def _coverage_mask(cls, uv_triangles, size) -> Optional[Any]:
        """Bool mask of the texels the lightmap layout FULLY covers, or ``None``.

        *size* is the map's ``(height, width)`` in texels -- not a Maya shape,
        which is what ``shape`` means everywhere else in this module.

        Rasterizes *uv_triangles* at the map's own resolution and keeps only
        texels reported at complete coverage (:attr:`_COVERAGE_FULL`), then
        erodes the reconstruction filter's reach off that
        (:attr:`_COVERAGE_ERODE`), at the map's own shape: a Combine tile is
        cut at its cell's, which need not be square.

        Both cuts are per-texel, so the fallbacks are per ISLAND: an island
        the erosion empties (thinner than the filter) keeps its fully covered
        texels, and one with no fully covered texel at all keeps its most
        covered ones. Never dropped: a dropped island is refilled from
        whichever island lies nearest in the layout -- on a production
        device, hundreds of key-sized islands at 1024 baked as
        dilation blobs while Cycles kept their lighting. An empty raster (a
        layout that missed the map entirely) returns ``None``: a mask that
        covers no texel would refill the whole image from its own gutters.
        """
        import cv2
        import numpy as np

        h, w = size
        supersample = 4 if max(h, w) <= cls._COVERAGE_SUPERSAMPLE_MAX_SIZE else 2
        cover = ptk.ImgUtils.rasterize_uv_triangles(
            uv_triangles, size=(h, w), supersample=supersample
        )
        touched = cover > 0
        if not touched.any():
            return None
        full = cover >= cls._COVERAGE_FULL
        keep = full
        if cls._COVERAGE_ERODE > 0:
            # Beyond the frame is NOT island: a texel on the frame collects
            # what lies past it through the filter tail as any border texel
            # does, so it is eroded and continued from inside as they are.
            # cv2's default border value (+inf) exempted the frame, and an
            # island running to u/v 0 or 1 kept its outermost ring: on
            # a production room a baseboard strip's end runs ~1 cm into the wall it
            # meets, its frame row leaked the light (1332-16787 at one sample
            # against a 1.9 strip; a ROW of spikes is its own 3x3 median, so
            # the denoiser passes it), and the delivered atlas's joints read
            # 7-23x their strip -- stitched across each joint, dilated into
            # the gutter. The per-island fallback below still keeps an island
            # the erosion empties.
            keep = cv2.erode(
                full.astype(np.uint8),
                np.ones((3, 3), np.uint8),
                iterations=cls._COVERAGE_ERODE,
                borderType=cv2.BORDER_CONSTANT,
                borderValue=0,
            ).astype(bool)
        count, labels = cv2.connectedComponents(touched.astype(np.uint8), 8)
        if count > 1:
            # Islands (connected touched texels) the cuts left nothing of.
            has_keep = np.bincount(labels[keep], minlength=count) > 0
            has_full = np.bincount(labels[full], minlength=count) > 0
            best = np.zeros(count, cover.dtype)
            np.maximum.at(best, labels[touched], cover[touched])
            lost = ~has_keep[labels] & touched
            keep = keep | (lost & full)
            keep |= lost & ~has_full[labels] & (cover >= best[labels])
        return keep

    @classmethod
    def _dilate_lightmap(
        cls,
        path: str,
        alpha_threshold: float,
        iterations: Optional[int] = None,
        uv_triangles: Optional[Any] = None,
        denoise: bool = False,
        keep_coverage: bool = False,
    ) -> bool:
        """Edge-pad one baked EXR in place, keeping only texels the bake owns.

        Four independent pieces of evidence decide which texels are this
        object's lighting; everything else is refilled from those that are:

        * **Alpha** from ``arnoldRenderToTexture`` -- the nominal coverage
          signal. Partial-coverage texels are unpremultiplied first (RTT
          stores ``alpha * L``).
        * **UV coverage** (*uv_triangles*, see :meth:`_coverage_mask`) -- the
          decisive one in practice, because RTT with ``-extend_edges`` writes
          alpha 1.0 across the WHOLE frame (measured, mtoa 5.5): it RENDERS
          the edge extension rather than leaving it uncovered, so alpha cannot
          separate an island's own texels from the ring baked past its border.
          That ring is not this object's lighting -- a point just past a wall
          panel's edge is coplanar with the neighboring panel, so its rays hit
          that panel and it bakes dark. Profiled on a shipped room, island
          border texels ran from 0.015x to 1.09x their interior, and the
          atlas resample folded that into a dashed outline around every panel.
        * **Radiance** -- RENDERED-DEAD texels (full alpha, ~zero radiance:
          geometry below a floor slab, behind trim, inside a panel overlap)
          are occlusion, not signal (see :attr:`_DEAD_TEXEL_FRACTION`).
        * **A number a map holds** -- a texel Arnold could not shade reads
          infinite, or 1e38 (``ptk.ImgUtils.sound_texels``).

        Coverage is applied BEFORE the dead-texel test on purpose: extension
        texels are dark, and leaving them in would drag the lit median the
        test calibrates against.

        The alpha is dropped on write: a lightmap is consumed as opaque RGB,
        and a partial-coverage alpha would be misread as transparency -- unless
        *keep_coverage*: an atlas tile keeps the island's coverage (alpha and
        UV layout, never the dead-texel verdict) as a 0/1 alpha for the pack
        (:meth:`_finish_tile`).

        *denoise* runs ``ImgUtils.denoise_image`` over the texels the bake
        owns, BEFORE the refill, so the gutters are grown from the denoised
        lighting rather than from the grain.

        An image without alpha -- a tile Combine cut from a finished map,
        whose alpha went when that map was written -- takes its UV coverage
        as its alpha. Returns False (a no-op) when nothing says which texels
        are the bake's: no alpha and no *uv_triangles*.
        """
        import numpy as np

        img = TextureBaker._read_exr(path)
        if img is None:
            raise RuntimeError(f"unreadable EXR: {path}")
        if img.ndim != 3:
            return False
        covered = (
            cls._coverage_mask(uv_triangles, img.shape[:2])
            if uv_triangles is not None
            else None
        )
        if img.shape[2] < 4:
            if covered is None:
                return False  # no coverage evidence -> nothing safe to dilate from
            img = np.dstack([img[..., :3], covered.astype(np.float32)])
        if iterations is None:
            # A bounded gutter is enough for mip safety; a full flood (-1) is
            # opt-in. The ring is a width in TEXELS of the image in hand, so
            # it is sized from that image and nowhere else: an atlas bake
            # renders each object at its own footprint, and one figure taken
            # from the baker would over-dilate every small tile.
            # 512 -> 8, 1024 -> 16, 4096 -> 64.
            iterations = max(8, max(img.shape[:2]) // 64)

        alpha = img[..., 3]
        mask = alpha > alpha_threshold
        # A copy, so the map on disk is rewritten only at the end.
        bgr = np.array(img[..., :3], dtype=np.float32)
        # RTT premultiplies RGB by texel coverage: island-edge texels carry
        # alpha-darkened lighting (measured: edge/interior ratio == alpha),
        # and dilation would then smear that darkening into the gutters.
        # Dividing by alpha recovers the radiance estimate -- rgb == alpha*L,
        # so the division is bounded by scene radiance, not a noise blow-up.
        partial = mask & (alpha < 1.0)
        if partial.any():
            bgr[partial] /= alpha[partial][:, None]
        # The UV layout is the only evidence that separates the island from the
        # extension ring rendered past its border (see this method's docstring);
        # intersected here, before the radiance test calibrates on the survivors.
        # Only when something survives: a layout that does not intersect the
        # alpha coverage at all is a mismatched set, not an empty bake, and an
        # empty mask would refill the map from its own gutters.
        if covered is not None and (mask & covered).any():
            mask &= covered
        # The island itself, before any value verdict: what a tile's coverage
        # alpha carries (a dark shadow is still the island's own texels).
        island = mask.copy()
        sound = ptk.ImgUtils.sound_texels(bgr, mask)
        unshaded = int((mask & ~sound).sum())
        if unshaded:
            cls.logger.warning(
                "%s: %d texel(s) the renderer could not shade, filled from their neighbors.",
                os.path.basename(path),
                unshaded,
            )
            mask = sound
        bgr[~np.isfinite(bgr)] = 0.0  # none is read as light below
        # Alpha alone is not sufficient: RTT can write alpha == 1.0 across
        # the WHOLE frame (measured: ROOM_ENV walls, mtoa 5.5), and a texel
        # whose geometry is buried -- below the floor slab, behind a
        # baseboard or door leaf, inside a panel overlap -- renders with full
        # coverage and ~zero radiance. Those texels are not signal: packed
        # and downscaled, they smear into visible dark borders at the
        # junctions they hide behind. Radiance relative to the map's own lit
        # level is the only thing that separates them from real content --
        # the cut sits ~10x above the occluded corridor's GI leak-through and
        # ~20x below genuine contact shadow (see _DEAD_TEXEL_FRACTION).
        lum = bgr.max(axis=-1)
        lit = mask & (lum > cls._DEAD_TEXEL_ABS)
        if lit.any():
            dead = mask & (
                lum
                <= max(
                    cls._DEAD_TEXEL_ABS,
                    cls._DEAD_TEXEL_FRACTION * float(np.median(lum[lit])),
                )
            )
            if dead.any():
                mask &= ~dead
        finished = cls._pad_texels(bgr, mask, iterations, denoise)
        # Opaque RGB, or a tile's coverage.
        if keep_coverage:
            finished = np.dstack([finished, island.astype(finished.dtype)])
        cls._write_lightmap_exr(path, finished)
        return True

    @classmethod
    def _pad_texels(cls, bgr: Any, mask: Any, iterations: int, denoise: bool) -> Any:
        """One image of a map through the denoise, the gutter ring and the fill."""
        if mask.any():
            bgr, mask = cls._denoise_and_continue(bgr, mask, denoise)
        if not mask.all():
            bgr = ptk.ImgUtils.dilate_image(bgr, mask=mask, iterations=iterations)
            # Then fill the REST of the background: anything left at zero is
            # averaged into content by every coarser mip level the engine
            # generates -- a black background reads as a dark halo around the
            # island at distance/grazing angles, i.e. a seam on tiled
            # geometry. The bounded ring above keeps the near-island gutter
            # smooth; nearest-fill covers the far field in one O(n) pass.
            grown = mask | (bgr > 0).any(axis=-1)
            bgr = ptk.ImgUtils.fill_empty_texels(bgr, mask=grown)
        return bgr
