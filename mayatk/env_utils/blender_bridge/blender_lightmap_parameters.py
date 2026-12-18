# !/usr/bin/python
# coding=utf-8
"""The rows of the lightmap bake's settings: what a panel shows for the bake's script.

The settings are the tool's (:class:`~mayatk.BlenderLightmapBake`, whose ``DEFAULTS``
holds each value); these are their rows. The Blender bridge's registry gathers them
from its table of tools, after its own (``ptk.ScriptTools.rows``), and a panel shows a
row where the selected script reads its ``__KEY__``: so these show for the bake alone.
"""

from __future__ import annotations

from uitk.bridge import AttributeSpec

# The values live with the Qt-free tool, so a run with no Qt still knows them; the rows
# read them, so the two cannot drift.
from mayatk.env_utils.blender_bridge.blender_lightmap_bake import DEFAULTS

# Display order is iteration order over this dict.
PARAMS: "dict[str, AttributeSpec]" = {
    # These ARE blendertk ``LightmapBaker``'s panel surface, one row per dial and in
    # that panel's order -- Packing, Processor, Resolution (+ Denoise), Samples
    # (+ Adaptive), Bounces, the output folder (+ Beside Textures), the name affix --
    # because the recipe drives that exact baker. Each switch sits INLINE beside the
    # dial it qualifies, as it rides that field's option box on the panel. Quality
    # leads: on the panel a preset WRITES the dials, which a one-shot headless send
    # cannot, so here the tier is the base and each dial row an override of it --
    # "From Quality" (0, or -1 where 0 is a real value) leaves the tier's.
    #
    # Blender-side lighting (Environment HDRI / World / Scene Light / Emission
    # strength) has no counterpart in the baker's panel and never will: Maya's baker
    # renders the scene's own Arnold lights in place, while this one has to TRANSPORT
    # them into another renderer's units. Those rows belong to the crossing, not to
    # the baker. The scene's Exclude set is not a row either: it is scene data, and
    # it crosses with the send (``ptk.HandoffManifest.LIGHTMAP``).
    "LIGHTMAP_QUALITY": AttributeSpec(
        key="LIGHTMAP_QUALITY",
        label="Quality",
        kind="choice",
        default=DEFAULTS["LIGHTMAP_QUALITY"],
        # Pinned against blendertk's shipped tiers by test_blender_bridge.
        choices=[
            (
                "Preview",
                "preview",
                "256 px / 128 samples / 2 bounces — fast iteration.",
            ),
            (
                "Mobile",
                "mobile",
                "1024 px / 1024 samples / 4 bounces — the production default.",
            ),
            (
                "Desktop / High",
                "desktop",
                "2048 px / 2048 samples / 6 bounces — hero environments.",
            ),
            (
                "Hero / Production",
                "hero",
                "4096 px / 4096 samples / 8 bounces — a whole environment sharing\n"
                "one material. The figure is the ATLAS size, and one atlas is split\n"
                "between every object in a material group: a 46-piece room on one\n"
                "material gets 1/46th of it each, so an environment needs a tier\n"
                "above per-object intuition.",
            ),
        ],
        tooltip=(
            "Bake quality tier (blendertk's lightmap preset store, denoised).\n"
            "Fills Resolution, Samples and Bounces below -- set any of them and the\n"
            "tier stops applying to that one, as a preset fills the Lightmap Baker\n"
            "panel's dials."
        ),
    ),
    "LIGHTMAP_PACKING": AttributeSpec(
        key="LIGHTMAP_PACKING",
        label="Packing",
        kind="choice",
        default=DEFAULTS["LIGHTMAP_PACKING"],
        choices=[
            (
                "Atlas by Material (shared map)",
                "atlas",
                "One shared EXR per material, each object given an area-weighted\n"
                "rect. A material carries ONE lightmap in any engine, so this is\n"
                "what keeps a 46-piece room from forcing 46 material copies.\n"
                "Instances are first-class: every copy keeps its own rect and its\n"
                "own lighting, bound as Unity's native lightmapScaleOffset.",
            ),
            (
                "Per-Object (one map each)",
                "per_object",
                "Each object gets its own full-resolution map. Self-contained in\n"
                "any engine with no rect binding; more textures.",
            ),
        ],
        tooltip=(
            "How the baked maps are laid out -- the Lightmap Baker panel's Packing\n"
            "combobox, with the same default on both panels.\n\n"
            "The UVs are never edited either way; the choice is made BEFORE baking,\n"
            "since the atlas path plans the layout first and bakes each object at\n"
            "the footprint it will occupy rather than downscaling a full map per\n"
            "object."
        ),
    ),
    "LIGHTMAP_REFLECTION_PROBE": AttributeSpec(
        key="LIGHTMAP_REFLECTION_PROBE",
        label="Reflection Probe",
        kind="bool",
        default=DEFAULTS["LIGHTMAP_REFLECTION_PROBE"],
        inline=True,
        tooltip=(
            "Also capture the room the bake lit as an HDR from one point -- the\n"
            "Lightmap Baker panel's camera switch on Packing. A lightmap holds no\n"
            "reflections, so a baked metal shows only what it reflects: the WebXR\n"
            "preview and the GLB light it from this probe. Cycles renders it as it\n"
            "lit the maps; it comes back beside them as <scene>_Probe.exr and is\n"
            "recorded in this scene, as the Maya bake's own probe is."
        ),
    ),
    "LIGHTMAP_DEVICE": AttributeSpec(
        key="LIGHTMAP_DEVICE",
        label="Processor",
        kind="choice",
        default=DEFAULTS["LIGHTMAP_DEVICE"],
        choices=[
            (
                "Auto",
                "AUTO",
                "Per object: the GPU where it pays, the CPU for small tiles.\n"
                "Every bake op rebuilds its Cycles session, and on the GPU that\n"
                "setup+teardown (~0.35 s/object, measured) outweighs a small\n"
                "tile's render.",
            ),
            ("GPU", "GPU", "Force the GPU for every object."),
            ("CPU", "CPU", "Force the CPU — the fallback when the GPU session fails."),
        ],
        tooltip=(
            "Which processor Cycles bakes on (blendertk TextureBaker's device policy)\n"
            "-- the Lightmap Baker panel's Processor row. A machine setting, not a\n"
            "quality one: no preset stores it."
        ),
    ),
    "LIGHTMAP_RESOLUTION": AttributeSpec(
        key="LIGHTMAP_RESOLUTION",
        label="Resolution",
        kind="choice",
        default=DEFAULTS["LIGHTMAP_RESOLUTION"],
        # The Lightmap Baker panel's own fixed sizes (``LightmapBakerSlots._RESOLUTIONS``),
        # plus a leading row for "leave it to the tier" -- the panel has no such row
        # because a preset there WRITES the dial, which a one-shot headless send cannot.
        choices=[
            ("From Quality preset", 0, "Use the tier's resolution (the default)."),
            ("256", 256, "Preview / fast iteration."),
            ("512", 512, "Between the preview and mobile tiers."),
            ("1024", 1024, "Mobile."),
            ("2048", 2048, "Desktop / high."),
            ("4096", 4096, "Hero — a whole environment on one atlas."),
        ],
        tooltip=(
            "Lightmap size in pixels (square), overriding the Quality tier.\n\n"
            "With Packing set to Atlas by Material this is the ATLAS size, SHARED by\n"
            "every object in a material group — a 46-piece room on one material gets\n"
            "1/46th of it each, so an environment wants a tier above per-object\n"
            "intuition. Per-Object gives each mesh a map this size of its own."
        ),
    ),
    "LIGHTMAP_DENOISE": AttributeSpec(
        key="LIGHTMAP_DENOISE",
        label="Denoise",
        kind="bool",
        default=DEFAULTS["LIGHTMAP_DENOISE"],
        inline=True,
        tooltip=(
            "Run Blender's denoiser (OpenImageDenoise) over each map -- Cycles does\n"
            "not denoise a bake itself. On unless you are chasing what the raw\n"
            "sample count actually gives you: it is what makes the low Samples of\n"
            "the fast tiers usable. The Lightmap Baker panel's Denoise switch."
        ),
    ),
    "LIGHTMAP_SAMPLES": AttributeSpec(
        key="LIGHTMAP_SAMPLES",
        label="Samples",
        kind="int",
        default=DEFAULTS["LIGHTMAP_SAMPLES"],
        minimum=0,
        maximum=8192,
        placeholder="From Quality",
        tooltip=(
            "Cycles path samples per texel, overriding the Quality tier (0 keeps\n"
            "the tier's value).\n\n"
            "These are CYCLES paths, not Arnold AA samples: the Lightmap Baker's\n"
            "Maya twin counts a handful of AA samples, each one squared and each\n"
            "spawning its own GI rays, where this counts every path -- hundreds.\n"
            "A number carried over from that panel bakes far faster and far\n"
            "noisier than it looks."
        ),
    ),
    "LIGHTMAP_ADAPTIVE": AttributeSpec(
        key="LIGHTMAP_ADAPTIVE",
        label="Adaptive",
        kind="bool",
        default=DEFAULTS["LIGHTMAP_ADAPTIVE"],
        inline=True,
        tooltip=(
            "Adaptive Sampling: each texel stops once its noise is low enough, so\n"
            "the flat, lit ones finish early and the shadows take the rest of the\n"
            "Samples. Measured after the denoise every map gets: 32.6 s instead of\n"
            "71.7 s at 1024 samples, for residual noise of 0.37% against 0.26%.\n"
            "Off gives every texel the full budget. The Lightmap Baker panel's\n"
            "Adaptive Sampling switch."
        ),
    ),
    "LIGHTMAP_BOUNCES": AttributeSpec(
        key="LIGHTMAP_BOUNCES",
        label="Bounces",
        kind="int",
        default=DEFAULTS["LIGHTMAP_BOUNCES"],
        minimum=-1,
        maximum=16,
        placeholder="From Quality",
        tooltip=(
            "Diffuse bounces Cycles follows, overriding the Quality tier (the\n"
            "lowest setting keeps the tier's; 0 is direct light only). The biggest\n"
            "quality lever for an interior, and each bounce adds render time.\n\n"
            "These are Cycles bounces, not Arnold's GI depth: measured on one room,\n"
            "Cycles at 4 sits at 0.76x an Arnold depth-2 bake of the same scene,\n"
            "so a number carried over from the Maya panel is not the same light."
        ),
    ),
    # The Lightmap Baker panels' three lighting switches (the Scope field's), one
    # for one and in their order; ``TestBridgeMirrorsTheBlenderBaker`` derives them
    # from the baker's preset keys.
    "INCLUDE_SCENE_LIGHTS": AttributeSpec(
        key="INCLUDE_SCENE_LIGHTS",
        label="Include Scene Lighting",
        kind="bool",
        default=DEFAULTS["INCLUDE_SCENE_LIGHTS"],
        tooltip=(
            "Bake with every light in the scene, wherever it sits — a light outside\n"
            "the send crosses on a null of its own, placed where the light is. Off\n"
            "bakes with only the lights inside the sent hierarchy. The Lightmap Baker\n"
            "panel's Include Scene Lighting, same meaning.\n\n"
            "Needs Include Lights on: with that off, a scene lit by ordinary lights\n"
            "bakes BLACK. The sky dome answers to Include Environment alone."
        ),
    ),
    "INCLUDE_ENVIRONMENT": AttributeSpec(
        key="INCLUDE_ENVIRONMENT",
        label="Include Environment",
        kind="bool",
        default=DEFAULTS["INCLUDE_ENVIRONMENT"],
        tooltip=(
            "Light the bake's world from the scene's Arnold sky dome (aiSkyDomeLight):\n"
            "its HDR image or flat color, at the level Arnold renders it, turned the way\n"
            "the dome is. Off bakes the room's own lights without the world — the\n"
            "Lightmap Baker panel's Include Environment, same meaning.\n\n"
            "An Environment HDRI below wins over the dome. A hidden dome (unless\n"
            "Include Hidden Lights is on), or one whose image is not a latlong\n"
            "panorama, is named in the log and not used."
        ),
    ),
    "INCLUDE_HIDDEN_LIGHTS": AttributeSpec(
        key="INCLUDE_HIDDEN_LIGHTS",
        label="Include Hidden Lights",
        kind="bool",
        default=DEFAULTS["INCLUDE_HIDDEN_LIGHTS"],
        tooltip=(
            "Bake with the hidden lights too — hidden by their own flag or a parent\n"
            "group's — switched on in Blender (the Maya scene is not touched). Off\n"
            "leaves them out, named in the log. The Lightmap Baker panel's Include\n"
            "Hidden Lights, same meaning. A light at intensity 0 lights nothing\n"
            "either way."
        ),
    ),
    "ENVIRONMENT_HDR": AttributeSpec(
        key="ENVIRONMENT_HDR",
        label="Environment HDRI",
        kind="path",
        default=DEFAULTS["ENVIRONMENT_HDR"],
        tooltip=(
            "Equirect .hdr/.exr used as the world light; set, it wins over the scene's\n"
            "own sky dome (Include Environment).\n"
            "A Maya scene lit by StingrayPBS IBL has NO lights to send — its cubemaps are\n"
            "the viewport's — so without this (or real scene lights) the bake is black."
        ),
    ),
    "WORLD_STRENGTH": AttributeSpec(
        key="WORLD_STRENGTH",
        label="World Strength",
        kind="float",
        default=DEFAULTS["WORLD_STRENGTH"],
        minimum=0.0,
        maximum=100.0,
        decimals=2,
        tooltip="Environment multiplier. Keep low when the scene's own lights should dominate.",
    ),
    "SCENE_LIGHT_STRENGTH": AttributeSpec(
        key="SCENE_LIGHT_STRENGTH",
        label="Scene Light Strength",
        kind="float",
        default=DEFAULTS["SCENE_LIGHT_STRENGTH"],
        minimum=0.0,
        maximum=1000.0,
        decimals=3,
        tooltip=(
            "Multiplies the scene's lights in the bake.\n\n"
            "Each light crosses as measured, so the bake matches Maya's render at\n"
            "1.0. Change it to brighten or dim them all together. The bake log\n"
            "lists each light's final power."
        ),
    ),
    "EMISSION_STRENGTH": AttributeSpec(
        key="EMISSION_STRENGTH",
        label="Emission Strength",
        kind="float",
        default=DEFAULTS["EMISSION_STRENGTH"],
        minimum=0.0,
        maximum=1000.0,
        decimals=2,
        tooltip=(
            "Emissive-map strength — an APPEARANCE knob so fixtures read as switched-on.\n"
            "Not the room's light source; use real scene lights / Environment HDRI for\n"
            "that (Lights From Geometry in the Lighting panel builds them from fixture\n"
            "meshes). It is not free, though: emissive surfaces DO light a Cycles bake.\n"
            "Measured on a 61 m² office, the lens supplied ~15% of the room's light at\n"
            "2.0 and ~33% at 6.0 — illumination driven by a texture's exposure, which\n"
            "cannot be aimed or recolored. 1.0 is Arnold's own weight for the map, so\n"
            "the Cycles bake matches Maya's Lightmap Baker; raise the lights instead."
        ),
    ),
    "LIGHTMAP_DIR": AttributeSpec(
        key="LIGHTMAP_DIR",
        label="Lightmap Folder",
        kind="path",
        default=DEFAULTS["LIGHTMAP_DIR"],
        tooltip=(
            "Where the HDR (.exr) lightmaps are written.\n"
            "They come back as textures THIS Maya scene references (and its exporters\n"
            "resolve), so they belong in the project's texture folder.\n"
            "Empty puts each map beside the textures it joins — the folder holding the\n"
            "selection's existing maps — falling back to the project's sourceimages.\n"
            "With Beside Textures on, this folder takes only the objects whose\n"
            "material has no texture folder."
        ),
    ),
    "LIGHTMAP_BESIDE_TEXTURES": AttributeSpec(
        key="LIGHTMAP_BESIDE_TEXTURES",
        label="Beside Textures",
        kind="bool",
        default=DEFAULTS["LIGHTMAP_BESIDE_TEXTURES"],
        inline=True,
        tooltip=(
            "Save each lightmap in the folder its material's texture maps are in,\n"
            "named after that texture set -- the Lightmap Baker panel's Beside\n"
            "Material Textures switch. A map another object in this scene still\n"
            "reads is never written over; the bake takes the next free name."
        ),
    ),
    "LIGHTMAP_AFFIX": AttributeSpec(
        key="LIGHTMAP_AFFIX",
        label="Map Affix",
        kind="affix",
        default=DEFAULTS["LIGHTMAP_AFFIX"],
        tooltip=(
            "Affix on each baked map's filename — the Lightmap Baker panel's name\n"
            "field, so a bridge bake and a native one land on the same convention\n"
            "instead of the bridge hard-coding '_Lightmap'.\n\n"
            "The icon button pins the side when the spelling does not say:\n"
            "<b>Auto</b> -> <b>Suffix</b> -> <b>Prefix</b>. Under Auto a leading '_'\n"
            "('_Lightmap') reads as a suffix and a trailing one ('LM_') as a prefix.\n\n"
            "Under Atlas by Material the affix names the ATLAS, which is derived from\n"
            "the material rather than from any one object."
        ),
    ),
}

