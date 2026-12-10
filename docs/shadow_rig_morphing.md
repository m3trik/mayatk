# Shadow Rig — a source-responsive rig type (design review)

The **Projected** rig draws one silhouette — the target's geometry projected
onto the ground through the source — and re-places that texture live through
the projection model (anchor, bearing, reach, perspective growth, fade). The
*shape* is exact only for the direction it was drawn from: a light that swings
round the object keeps stretching the old outline, and only **Recalculate
Silhouette** redraws it. This doc reviews how a second rig type — shipped as
**Horizon** in the panel's `Rig:` combo, listed as *Morphing* while it was
planned — can follow a moving light at runtime, in Unity and in the WebXR
viewer, without a re-render. It weighs the proposal (an SDF atlas the engine
blends) against the alternatives and ends with the plan of record and the
contracts the three sides are built against.

Owners: pythontk (the bake), mayatk / blendertk (`rig_utils/shadow_rig/`,
the engine and panel), unitytk (`Features/ShadowPlane/`: `Model/ShadowPlaneModel.cs`, `Runtime/ShadowPlane.cs`), pythontk's WebXR
viewer (`net_utils/preview/viewer.html`). The projected rig's physics lives in
`pythontk.ShadowProjection`; everything below reuses it.

**Revision 2.** Two pipeline claims are corrected against the code (Unity
binds an embedded texture as a sub-asset whose import settings cannot be
pinned; the viewer already rebinds disguised data textures from a manifest).
The recommendation moves from a plain horizon map to a **coverage-aware**
one: the plain map interpolates elevation but *crossfades* azimuth, which
ghosts thin members — exactly what R3 forbids. The patch-versus-quad question
is settled (the projected rig's own quad, placed by the engine). The bake is
reformulated on two height fields and its cost is measured, not estimated.

**Revision 3.** The review becomes a plan of record: every open call is
adopted with its recommended default, the phases carry acceptance
criteria mapped to R1–R8, and the current state of multi-object,
atlas and instancing support is recorded so the first phase is
unambiguous.

## Requirements

| # | Requirement | Why |
|:--|:--|:--|
| R1 | Rides the existing export routes unchanged in kind: FBX → Unity (template importer, embedded textures, the `shadows` channel on the `data_export` carrier) and FBX → GLB → WebXR (FBX2glTF + scene sidecar, the viewer shim). | The rig exists for engines that cannot afford real-time shadows; a bespoke export path defeats it. |
| R2 | The outline follows the light at **runtime** — a light the engine animates or the user drags — not only the DCC animation. | Baking a direction only replays the DCC; the point is response. |
| R3 | No ghosting: no double exposure at any light position, and no pop when the light crosses a sample boundary. | A crossfade of two silhouettes is a double exposure, not an intermediate shape. |
| R4 | Penumbra from the source's size (an area light's plate, the sun's half-degree disc). | The projected rig already draws it; a live rig cannot lose it. |
| R5 | Mobile-cheap: one plane, a few texture fetches, no second draw of the target, and a texture budget a headset can hold for tens of props. | WebXR on a headset. |
| R6 | Degrades gracefully: an engine without the custom shader shows the projected silhouette. | Every viewer that opens the GLB. |
| R7 | The DCC shows the artist something true. | The panel is the authoring surface. |
| R8 | Bake time in seconds, not minutes, at the panel's resolutions. | Preview refreshes on every option change. |

## What the routes carry today

- **Texture**: the silhouette PNG is the plane material's base-color texture, so *Embed Textures* ships it in the FBX and the GLB sidecar's base-color / alpha-mode sections rebuild the material for the viewer. Unity's import binds an embedded texture to the created material as a **sub-asset**; the template importer looks the record's texture up in the project by name, falls back to that bound sub-asset, and rewires the material to a pipeline-correct unlit-transparent shader (`ConfigureUnlitTransparent`: URP / HDRP / built-in). Import settings can be pinned only on a **loose** PNG, and only on its first import: `OnPreprocessTexture` recognizes the `_shadow` stem and sets alpha-is-transparency, sRGB and mipmaps. A sub-asset gets Unity's defaults (sRGB, platform compression) with no hook.
- **Records**: `shadows` on the `data_export` carrier — v1 was `{name, texture, intensity}` per plane, v2 added what an engine needs to place the plane itself, and v3 (below) gives every plane its horizon map and its fade's terms; records join to nodes by name, like the lightmap channel, and a reader refuses a version it does not know (re-export).
- **Animation**: a baked plane's placement rides as transform keys (a reader with `follow_source` re-places it from the source and contact instead). The fade is no animation: the record states its terms (`intensity`, `falloff_power`, `fade_height`, `source_ramp`) and every reader evaluates it each frame (`ShadowProjection.fade`); the plane's material previews it in the DCC (its `<plane>_fade` node, composed over the plane's own `opacity`, which stays the authored value), so no take keys it and no shadow plane rides `render_effects`.
- **The source**: a locator or a real light. A real light exports on the FBX route; on the GLB route its node keeps its name and transform (the light itself rides a child, `<node>_light`, turned to glTF's axis), and a locator is a plain node on both. Either way the engine has the source's transform at runtime, by name — nothing about the light needs baking.
- **The media precedent**: the lightmap web export ships its maps in no glTF slot at all: the `lightmaps` record rides the GLB's `data_export` node as it stands and each file it names rides as the bufferView named by that file, its bytes stated by the view (`SceneRecords.GLB_MEDIA`: an HDR map as 8-bit sRGB with its `scale`), which the viewer decodes and binds at load. On the Unity side the lightmap arrives as a file the FBX embeds, imported as a lightmap. A data texture no material samples can ride the same transport.
- **Multiple objects, atlas, instances**: the selection is always one
  combined plane per source, there is no atlas, and every plane is its
  own mesh — see *Plan of record* below.

## Options

| | A · Projected (today) | B · View atlas (nearest, or crossfade) | C · SDF atlas morph (the proposal) | D · Horizon map, coverage-aware | E · Runtime projection of a proxy | F · Engine shadows | G · Height-field ray march |
|:--|:--|:--|:--|:--|:--|:--|:--|
| Shape at an unsampled azimuth | stretched build-time outline | nearest view pops every 360°/N; crossfade double-exposes | SDF lerp morphs wide shapes, pinches thin ones | **exact lateral edges** (the bin stores where the occluder is); far edge lerped between bins | exact | exact | exact |
| Thin members (legs, rails) | as drawn, build direction only | pop or double exposure | pinch between views | exact while one member per bin per texel; adaptive K | exact | exact | exact at height-field resolution |
| Elevation | model stretch (approximate) | needs elevation rings | rings, or the model stretch | **continuous** — the map is the elevation function | exact | exact | exact |
| Positional (perspective) light | model factors | one direction per shadow | one direction per shadow + model factors | **per texel** | exact | exact | exact |
| Penumbra | baked blur | baked blur, blended | shader widens the edge by row (a height proxy) | **physical**: the source's disc against the blocked rectangle, elevation and azimuth | multi-draw or blur pass | soft shadow maps | blocker-distance heuristic, or extra rays |
| Any number of lights from one bake | no — one texture per source direction | yes (per target) | yes | yes | yes | yes | yes |
| Texture per prop (RGBA8 in VRAM) | 1 × R² (64–256 KB) | N × R² alpha (N = 16: 1 MB at 256²) | as B | K × R² (K = 16: 1 MB at 128², 4 MB at 256²) | none (a proxy mesh) | none | two height fields (8–32 KB) |
| Shader cost / pixel | 1 fetch | 1–2 fetches | 2–3 fetches + lerp + smoothstep | 2 fetches + ~30 ALU | a second draw + stencil, blur for softness | depth pass + PCF | 12–24 fetches (a march) |
| Bake cost | 1 raster (70 ms) | N rasters | N rasters + distance transform | two height fields + a reduction: **0.7 s at 256²** (measured, below) | none | none | the same height fields (ms) |
| Rigid runtime motion of the target | keys, or the model port | keys + model port | keys + model port | **object-space** — moves with it | exact | exact | object-space |
| Deforming targets | no | no | no | no | **yes** | yes | no |
| Fallback without the shader | itself | one view | the projected silhouette | the projected silhouette | the projected silhouette | n/a | the projected silhouette |

**B** fails R3 as a crossfade; as *nearest view with a short crossfade* it is
the cheapest thing that follows the light at all — one atlas of views, one
fetch, a brief double exposure every 360°/N — and stays on the table only if
the maintainer accepts that pop. **F** is the honest baseline: on desktop
Unity a shadow-casting light beats every baked option; the rig is for WebXR,
mobile and unlit scenes. **E** is the only option that handles a *deforming*
target, and is right for one; for a static prop it re-draws the mesh every
frame to produce a hard-edged shadow that still needs a blur pass — the cost
the plane rig exists to avoid. **G** marches the two height fields D's bake
already produces: exact in every direction at 6–12× D's shader cost, so it is
the escalation for a prop D's reference test rejects (railings, wire chairs,
foliage), not the default. **C** is dominated by D: the same K, a worse answer
in azimuth, and no way to express where within a view's bin the shape sits.

### Why a plain horizon map is not enough

A horizon map stores, per ground texel and per azimuth bin, the elevation
interval the occluder blocks. Between bins the shader blends the two
neighboring intervals. That blend is right in **elevation** — the far edge of
a box's shadow lengthens and shortens smoothly as the light rises and falls —
but in **azimuth** it is a crossfade. Take a thin pole and a light half way
between bins k and k+1: the texels that see the pole in bin k get its
interval at weight ½, the texels that see it in bin k+1 likewise, and the
texels along the true bearing get nothing from either. With the bake sampling
a ray per bin that is two faint ghost lines along the bin directions; with a
bake taking the whole wedge it is two fans at half alpha. Either is a double
exposure — R3 — and the fix is not a larger K: two chair legs 0.4 m apart
subtend 22.5° at one meter, so K = 16 merges them from a meter out and K = 64
from four.

The missing information is *where within the bin the occluder sits*. Store it.

### D — the coverage-aware horizon map

Per ground texel `t` and per azimuth bin `k` of K, four 8-bit values:

- `φa, φb` — the occluder's **azimuth extent** within the bin as seen from
  `t` (the bin's 22.5° at 0.09° steps). This is exact geometry, not a sample:
  the lateral edges of the shadow come out where the light's bearing enters
  and leaves `[φa, φb]`, so a thin pole casts one line on the true bearing.
- `lo, hi` — the **elevation interval** the occluder blocks along the ray at
  the coverage's center `(φa + φb)/2` (0° to 90° at 0.35° steps): `[0, θ]`
  outside a grounded footprint, `[θ, 90°]` under an overhang, `[θ1, θ2]` for
  a slab seen edge-on. Sampled on the coverage center rather than the bin
  center so it always lands on the occluder.

The shader, per pixel (fragment and source in the target's frame):

```
L      = sourcePos - fragPos                  (or -sourceDir for a sun)
e, φ   = elevation and bearing of L;  ρ = angular radius of the source
                                        (asin(size / 2 / |L|), or the sun's 0.27°)
k      = bin containing φ;  A = tile(k, uv);  B = tile(k ± 1, on the side of A's
                                        coverage centre that φ lies, uv)
covφ   = overlap([φ-ρ, φ+ρ], [A.φa, A.φb] ∪ B's) / 2ρ       -- the lateral penumbra
t      = (φ - A.mid) / (B.mid - A.mid),  mid = (φa + φb) / 2  -- φ between the two samples
lohi   = both non-empty ? lerp(A.lohi, B.lohi, t)  : the non-empty one   -- hold, never fade
cove   = overlap([e-ρ, e+ρ], lohi) / 2ρ                      -- the far-edge penumbra
alpha  = intensity · covφ · cove
```

Two fetches and about thirty ALU. An empty bin is all zeros (`φa = φb`,
`lo = hi`): an *overlap* of zero, never a smoothstep that leaks. Tiles are
sampled bilinear with the UV clamped to the tile's inner half texel, no
mipmaps, so filtering never crosses into a neighboring bin. The interval is
continuous across footprint and overhang edges — outside a grounded box it
tends to `[0, 90°]` at the wall and under it is `[0, 90°]`; outside a table
top `[atan(h/d_far), atan((h+t)/d_near)]` closes to `[atan(h/d_far), 90°]`
at the edge, which is what it is beneath — so bilinear
filtering is safe, and at the outer silhouette the all-zero empty code blends
an interval down to nothing over one texel: a soft edge where the penumbra
already is. Elevation near the zenith is stable: every bin agrees at 90°.

What one interval per bin cannot say: two members at *different azimuths in
the same bin* (two legs from a meter away at K = 16) merge into their hull —
one wider, correctly placed shadow instead of two — and two blocking layers
with a gap on the *same* ray (a lamp's base and its shade, a stool's footrest
ring) over-block the gap. Tables, chairs, sofas and shelves with solid sides
are one contiguous interval per ray and come out exact. A jump in `hi`
between neighboring bins (a chair's seat in one bin, its back in the next)
is lerped across the bin: a beveled corner instead of a step. All of these
are bounded by K, and the reference test below measures them per prop.

**Bake — two height fields, not a triangle sweep.** Rasterize the target
from above and from below into `z_top` and `z_bot` over its footprint (a
z-buffer variant of the rasterizer's triangle fill; 32² to 64²). Then, per
texel: the coverage `[φa, φb]` per bin from the footprint outline's angular
extremes within the wedge, and `[lo, hi]` by marching the coverage-center ray
through the two fields (`hi = max atan(z_top / d)`, `lo = min atan(z_bot /
d)`). Measured on a chair-sized 32² footprint at K = 16, dense per-texel
reduction over the whole footprint, numpy 2.4, one desktop:

| Texels | Naive dense | Distance-adaptive pooling, bin skipping | + 8 numpy threads |
|:--|--:|--:|--:|
| 128² | 3.6 s | 0.63 s | **0.27 s** |
| 256² | 22 s | 2.1 s | **0.73 s** |
| 256², 64² footprint | — | — | 2.7 s |

83 % of (texel, bin) pairs are empty — a far texel sees the whole prop in two
or three bins — so skipping the bins a texel chunk never touches and pooling
the height fields conservatively (max `z_top`, min `z_bot`) for far texels is
what turns 22 s into under a second. The coverage is never pooled: it comes
from the footprint's outline pixels (about a hundred for a 32² mask), so the
shadow's lateral edges keep the mask's resolution at any distance; the ray
march for `[lo, hi]` visits fewer samples than the measured wedge pass. The
bake is cached by a hash of the
target's geometry and runs on Create, Rebuild and Recalculate — never on a
preview toggle (R8).

**Patch parametrization.** The map must cover the reach cap (`radius +
maxStretch × height`: 5.7 m for a 0.9 m chair at the default 6), and a
uniform square over that is 4.5 cm texels at 256² — coarsest exactly where
the shadow is sharpest. A **log-polar** patch around the contact (bearing
around the object × log-distance) puts the texels where the contact is: 256
× 128 texels from an eighth of the footprint radius to the reach cap gives
1.2 cm at 0.3 m, 4 cm at 1 m, 12 cm at 3 m and 23 cm at the cap — half the
texel count of 256², and the far field is where the penumbra is widest
anyway. (The inner ring must sit well inside the footprint: a leg's shadow
crosses the ground under a chair, and a texel inside `r_min` clamps to the
ring — measured, half a pole's shadow was lost at half the radius.)
The bearing axis wraps, so the bake writes a duplicated seam column and the
shader takes `fract` of the bearing. The uniform square with a lower
`maxStretch` for the type is the simpler alternative; the mapping lives in
two functions shared by the bake and the shader either way.

**Encoding and size.** One RGBA8 tile per bin, K tiles per rig, in a
lossless PNG; PNG lands at roughly half the raw size on these smooth fields.
The alpha channel is *data* — the import flags below keep it so.

**Reference and oracle.** A numpy `alpha(texel, light)` of the map is the
reference every shader is pinned to. Its own oracle is `rasterize_shadow` at
random source positions (70 ms per direction for 2 000 triangles at 256²,
measured): at bin-center bearings the umbra must match within a texel; at
random bearings the test *reports* the fraction of texels that disagree and
the far-edge error, and asserts the bound. That same number drives an
**adaptive K**: bake at 16, measure, double while the error exceeds the
threshold — a prop-shaped default instead of a global one.

## Recommendation

*Superseded on 2026-09-05: G shipped as the representation (measured in *The horizon map* under *Contracts*). The reasoning below is kept as the record of why D was tried first.*

Build the shared plumbing first and choose the representation second — the
choice then costs a bake and a shader, not a pipeline. Recommended
representation: **D, the coverage-aware horizon map**. It answers R2–R5 with
the physics rather than with sampling density, its bake is measured under a
second at 256², and the one thing it cannot express (two members in a bin) is
bounded by K and measured per prop. **G** is the documented escalation for
props that fail that measurement; it marches the same two height fields, so
it costs a shader, not a bake. **B** as nearest-view is the cheap fallback if
a pop is acceptable. **C** is retired: dominated on every row.

### The plumbing (shared by every runtime rig)

1. **The stamp.** A `shadowRigType` attribute on the plane (`projected`
   today) that `from_plane` reads, so every Utility action dispatches to the
   right engine per rig.
2. **Transport and binding are two things.** The second texture rides the
   DCC material's *emission* slot at weight 0 — that is what makes Embed
   Textures ship it in the FBX and FBX2glTF carry it as the GLB's
   `emissiveTexture`. Binding is by record, not by slot: the DCC also writes
   the PNG to disk and the Scene Exporter embeds it in the FBX as a named file
   (as it does lightmaps), the Unity importer extracts it, finds
   it by the record's name and pins its import settings on first import by a
   `_horizon` stem (sRGB **off**, alpha-is-transparency **off**, no mipmaps,
   clamp, uncompressed or a measured format), and on the GLB route a manifest
   entry — the `lightmaps` shape, on `shadows` — tells the viewer
   which material's `emissiveMap` is a map, to set `NoColorSpace`, no
   mipmaps and clamp, and to clear the slot. The projected silhouette stays in
   base color, which is the fallback (R6). Two constraints: the plane's GLB
   material must stay a PBR material (three.js drops `emissiveTexture` for
   `KHR_materials_unlit`; this pipeline never writes it), and the embedded
   sub-asset copy is never the one bound, because its settings cannot be
   pinned.
3. **`shadows` v2**: per record `type`, `source` (the node the
   engine reads the light from), `source_type` (`point` / `directional`),
   `source_size` in world units or `source_angle`, `follow_source`, the
   projection-model inputs (`contact`, `radius`, `height`, `max_stretch`),
   the atlas rect, and a representation block (`horizon`: K, tile size and
   grid, patch mapping and its parameters in the target's frame, the
   encoding's version and empty code). Version-gated the way the readers
   already are.
4. **The engine places the quad from the source, for both rigs.** A port of
   `ShadowProjection.model` and `ShadowModel.placement` (under a hundred
   lines in C# and in the shim) turns the source's object-space position or
   direction into the quad's transform per frame. That alone upgrades every
   existing **projected** rig: its direction and length follow a runtime
   light, and only its outline stays build-time. The DCC bake of the plane's
   keys and fade stays as the fallback (R6) and as the record of the
   authored animation; `follow_source` decides which wins when both exist.
5. **Shaders**: a URP / HDRP / built-in variant beside the unlit fallback,
   and a `ShaderMaterial` in the viewer shim, both fed the same uniforms so
   the numpy reference pins them.

### The DCC side

- The panel's `Rig:` combo dispatches through `ShadowRigSlots.RIG_BUILDERS`
  (tentacle's `slots/tools/shadow_rig.py`);
  the new type is one row plus one item.
- The horizon rig **is the projected rig plus a stamp and a second
  texture**: the same tight bearing-aligned quad the expression already
  places, the same contact and source links, keys, Bake, Restore, Delete,
  Apply Source and Rebuild. Recalculate re-rasters the silhouette (fallback
  and preview) and re-bakes the map only when what it is baked from changed
  (`ShadowHorizon.bake_key`: the targets in the contact's frame, the ground,
  the size and spans), so a prop carried whole with its contact keeps it.
- Preview, v1: the projected silhouette — exact at the current source
  position after Recalculate, which is what the artist keys anyway. v2: a
  live preview shader (Maya: an `.ogsfx` for VP2 Core Profile, a `.fx` for
  DirectX 11; Blender: a `gpu.shader.create_from_info` viewport overlay) so
  the viewport shows the runtime look. Neither DCC can do it in a node graph
  — the occupancy mask needs a bitwise test and an integer texel fetch, and
  ShaderFX and EEVEE nodes have neither.
- One bake serves any number of sources: a target lit by three lights has
  three planes reading one map.

### Atlasing and instancing (both types)

Yes to both, in two levels, on the lightmap baker's pattern
(`LightmapBaker.pack_atlas`: one atlas per material, an area-weighted,
gutter-inset, texel-snapped rect per object — per *instance* — carried as a
per-instance `scaleOffset` binding and applied at sample time, Unity
`lightmapScaleOffset` / glTF `KHR_texture_transform`; the packer is pythontk
`ImgUtils.compute_atlas_layout`, a squarified treemap, with
`atlas_pixel_rects` / `inset_atlas_rects` / `snap_atlas_rects` /
`assemble_atlas`).

Two properties make the shadow rigs a better fit than most: the plane is
already a **unit quad** whose transform does all the placement, so every
shadow plane can be an instance of one mesh; and a rig's tile is a fixed
N × N square whatever its canvas aspect (the canvas rect is in world units and
is absorbed by the plane's scale), so **Recalculate rewrites a tile in place
and never repacks**. A horizon map's block of K tiles packs the same way, one
block per rig.

- **Level 1 — shared atlas.** One atlas texture and one material per rig type
  per scene (or per shadow set the panel builds together). A tile rect per rig
  is stamped on the plane (`atlasRect`) and written into `shadows` v2
  (`atlas: {texture, rect}`). Each DCC plane keeps its own four UVs pointing
  at its tile, so every fallback viewer renders correctly with no transform
  at all; the material count drops to one per type and draw calls batch by
  material (Unity's SRP batcher / static batching; the viewer merges by
  material). This level is independent of the representation choice and
  pays off for the Projected rig alone: it can land first.
- **Level 2 — instanced.** The planes share one mesh (Maya `instance`,
  Blender linked mesh data). The tile rect rides as a per-plane custom
  attribute and in the metadata, and the engine applies it per instance:
  Unity through a `MaterialPropertyBlock` (`_ShadowST`, the
  `lightmapScaleOffset` idea on our own instancing-enabled shader) so all
  shadows of a type draw in one call; the viewer through an `InstancedMesh`
  with a per-instance rect attribute the shim builds from the nodes sharing
  the plane mesh. glTF cannot carry a per-node texture transform on a shared
  material, so the rect lives in the node's `extras`, and a viewer without the
  shim would show the whole atlas on every instance: Level 2 is an **export
  option** for controller-equipped targets, Level 1 the default and the
  fallback.
- **Budget.** Fifty props at 256² tiles is one 2048² atlas for the Projected
  rig. A horizon block is K tiles, so fifty props at K = 8 and 128² are 26 MB
  of RGBA8 — the horizon rig is for the props whose outline matters (an
  L-shaped sofa, a chair the light circles), the projected rig with runtime
  placement is the bulk option. The packer reports the atlas size before
  anything is baked, as the baker's does.
- **Panel.** An `Atlas:` option (Off / Shared / Instanced) beside the rig
  type, and a **Pack Atlas** Utility action that packs or repacks every rig of
  a type — the mirror of the baker's `pack_atlas`.

## Sampling and budgets

| Knob | Default | Range | Note |
|:--|:--|:--|:--|
| Azimuth bins K (D) | 16 (22.5°), adaptive | 8–64 | Doubled while the reference error exceeds the threshold; K tiles, so VRAM doubles with it |
| Tile resolution | 256 × 128 log-polar, or 256² | 128–512 | Same combo as the projected rig's texture resolution |
| Patch mapping | log-polar, half the footprint radius → the reach cap | uniform square | Uniform needs a lower `maxStretch` for the type |
| Source angular radius | from `source_size` / distance, or `source_angle` | — | 0.27° for the sun; sets both penumbrae |
| Views (B / C, ring) | 16 at the build elevation | 8–16 | Plus 3 elevation rings (15°, 40°, 70°) for a hemisphere: 36–48 |

| Texture per prop (RGBA8, raw) | Size |
|:--|--:|
| Projected, 256² (alpha-only R8) | 256 KB (64 KB) |
| Horizon, K = 8, 128² | 0.5 MB |
| Horizon, K = 16, 128² | 1 MB |
| Horizon, K = 16, 256 × 128 log-polar | 2 MB |
| Horizon, K = 16, 256² | 4 MB |
| Horizon, K = 32, 128² | 2 MB |

## Plan of record

**Status, 2026-09-05: every phase is built and verified, and the horizon rig's map is the height-field march (option G).** The coverage map (D) measured 7-22 % against the exact projection on furniture and was replaced on 2026-09-05 (the section *The horizon map* under *Contracts*); the DCC viewport previews and all three engine pins run the one shared body. Earlier: pythontk carries the bake and the reference (`ShadowHorizon`, `HeightFieldMap`, `ImgUtils.rasterize_height_spans`) and the packer (`ShadowAtlas`); mayatk builds both rig types, per-object planes and the shared atlases, and publishes `shadows` v2; unitytk ships `ShadowPlane.shader` and a runtime controller that places the quad from the source node; pythontk's `MeshConvert.apply_glb_shadows` and the packaged `shadow_rig` viewer script do the same on the GLB route. Phase 6's previews shipped on 2026-09-04; the height-field march, planned as an escalation for a prop family that failed the bound, became the representation itself the day after, once the furniture fixtures were measured.

Revision 3 adopts the recommended answer for every call the review left open.
Each is an attribute, an option or a constant, so any of them can be flipped
later without touching the phases.

| Call | Adopted | Where it lives |
|:--|:--|:--|
| Representation | Coverage-aware horizon map | `pythontk.ShadowHorizon` |
| Bins | K = 32 (measured: 16 doubles the error at every tile size), doubled to 64 while the tolerant reference error exceeds 5 % | `ShadowHorizon.DEFAULT_BINS`, `bake_adaptive` |
| Patch mapping | Log-polar, an eighth of the footprint radius → the reach cap; a 256 × 64 tile (64 radial rows score within half a point of 128; 256 bearing columns keep a 5 cm pole's shadow at 3 m at alpha 0.81 where 128 smear it to 0.30) over a 128-pixel footprint (a 5 cm leg stays 5 cm; 32 pixels made it 13 cm) | `ShadowHorizon.range_for`, `DEFAULT_SIZE`, `DEFAULT_FOOTPRINT`, `HeightFieldMap.uv` |
| Mobile texture format | RGBA8 uncompressed, pinned per platform the way the lightmap importer pins its formats; block formats only after the reference test measures them | `ShadowPlaneImporter.OnPreprocessTexture`, `_horizon` stem |
| Carrier | The `shadows` record by name on the `data_export` carrier, its maps embedded in the FBX; on the GLB route the record verbatim on the `data_export` node and each file it names as media (`SceneRecords.GLB_MEDIA`), resolved by name | DCC `export_record`, `ShadowPlaneImporter`, `MeshConvert.apply_glb_shadows`, the viewer's `shadow_rig` |
| Runtime placement | `followSource` on the plane, default on: the engine places the quad from the source when the record names one and the node exists, else the baked keys play | plane attribute → record `follow_source` |
| Planes per selection | `Combined` (today's behavior) or `Per object` | panel `Planes:` combo, `ShadowRig.create_per_object` |
| Atlas | `Shared` when two or more planes of a type exist, `Off` below that, `Instanced` as an export option | panel `Atlas:` combo, `ShadowRig.pack_atlas` |
| Label | *Horizon* — shipped; the combo listed it as *Morphing* while planned | `RIG_BUILDERS` |

### Multiple objects, atlas, instances — both types

Today the selection is always **one combined plane per source**: `create`
takes a list of targets and rasterizes them together, `create_for_sources`
fans that out over sources, the `Include Children` box only widens what is
rasterized. There is **no atlas** — every rig writes its own PNG and its own
material — and every plane is its own `polyPlane` / mesh datablock. Per-object
planes, the shared atlas and instancing are phase 1 below, and they are one
mechanism for both rig types: a rig's tile is a fixed square (the projected
rig's canvas is absorbed by the plane's scale; the horizon rig's map is
object-space and never touches the quad's UVs), so a horizon rig packs a
block of K tiles the way a projected rig packs one.

- **Per object**: one rig per selected transform, each with its own contact,
  quad, tile and record; a table with props on it stays a Combined rig.
  Per object × per source is N × M planes.
- **Combined is one rigid caster** (2026-10-10): one map, one anchor, so its
  contact hangs on what moves EVERY target -- their lowest common ancestor
  (a group they share; the table the props hang under; a single target
  itself), else the rig's own `_shadow_grp` at the world origin, which ships
  with the plane. It hung under the first target, so the set's frame
  followed one member. Each render stamps a digest of every target's
  matrix in the contact's frame (`silhouetteLayout`): a member moved on its own is stale
  (the source's bearing in the contact's frame never moved, so it never
  was), and Recalculate / Follow Source re-fit -- the contact back on the
  set's base, the bounding cylinder re-measured -- before re-drawing and
  re-baking. At runtime the engines move only the contact, so `create`
  warns about members keyed to move on their own: those want Per object.
  (Overlapping Per object shadows of one source still darken twice where
  they overlap: each plane blends on its own.)
- **Shared atlas** (Level 1): one atlas PNG and one material per rig type per
  scene. The projected tile is addressed by the plane's own UVs, so it is
  fallback-safe; the horizon block by a per-plane rect the shader reads.
  Recalculate rewrites a tile in place, delete clears it, and the packer
  repacks only when a rig is added.
- **Instanced** (Level 2): the planes share one mesh (Maya `instance`,
  Blender linked mesh data) and the per-plane rect rides a custom attribute
  and the record, applied per instance by the engine (`MaterialPropertyBlock`;
  `InstancedMesh`). An export option, because a viewer without the shim shows
  the whole atlas on each instance.

### Phases

Each phase ships on its own and lands behind the previous one's tests.

1. **Per-object planes, shared atlas, instances — projected rig.** mayatk /
   blendertk `shadow_rig.py` and `.ui` (`Planes:` and `Atlas:` combos, a
   **Pack Atlas** Utility action) on pythontk's existing atlas helpers;
   `shadows` v2 `atlas`; the Unity importer rewires once per shared
   material; nothing in the viewer for Level 1. Tests: N props → N rigs, one
   material and one atlas per type; Recalculate rewrites its tile and leaves
   every other tile's bytes unchanged; delete clears the tile; the FBX and
   GLB integration harnesses show N planes with the right tiles; parity
   sweep clean. Meets R1 and R6 unchanged; fifty planes are one 2048² PNG.
2. **Runtime plumbing — both rigs.** The `shadowRigType` stamp; record v2
   (`type`, `source`, `source_type`, `source_size` / `source_angle`,
   `follow_source`, `contact`, `radius`, `height`, `max_stretch`, `atlas`);
   the model port — `ShadowPlane` gains a runtime `Update` (it was
   import-time only) and the shim a per-frame placement — from
   `ShadowProjection.model` and `ShadowModel.placement`; the carrier — the
   importer's `_horizon` pinning and the viewer's manifest rebind (since
   v3: the record read by name, its maps decoded off their media). Tests:
   an FBX carrying a `_horizon`-stem PNG in its emission slot imports with
   the pinned flags and the viewer reads it back off the material as
   `NoColorSpace`, so the carrier is proven before anything depends on it;
   after the
   source moves at runtime the quad's transform matches `placement` within
   1e-3 in the Unity test project and the viewer harness; without the
   controller the plane stays where the keys put it. Meets R2 for placement,
   R6, R1 — and every existing projected rig follows a runtime light.
3. **`pythontk.ShadowHorizon`.** `ShadowHorizon.bake(meshes, contact,
   radius, height, *, up=1, bins=16, size=256, mapping="logpolar",
   max_stretch=None, adaptive=True, threshold=0.02) -> HeightFieldMap`;
   `HeightFieldMap.alpha(points, light=None, *, direction=None, source_size=0.0,
   source_angle=None)` — the numpy reference; `HeightFieldMap.to_rgba()` /
   `from_rgba(pixels, params)`; `ImgUtils.rasterize_height_fields(meshes,
   size, *, up)` for the top and bottom z-buffers, beside `rasterize_shadow`.
   Tests in `test_shadow_horizon.py`, on box, table, chair and thin-pole
   fixtures: bin-center umbra within one texel of `rasterize_shadow`; random
   bearings disagree on at most 2 % of shadow texels for the box and table
   and 5 % for the chair at its adaptive K; the pole casts one shadow on the
   true bearing at every tested bearing; far-edge error at most two texels;
   penumbra width within 0.35° plus one texel of the projected penumbra;
   the chair bakes in at most 3 s at 256 × 128 on 8 threads; output bytes
   are hash-stable. Meets R3, R4, R8 in the reference.
4. **The Horizon rig in both DCCs.** `create(..., rig_type="horizon")` bakes
   on Create, Rebuild and Recalculate behind a geometry-hash cache, writes
   `<name>_horizon.png` beside the silhouette, binds it to the emission slot
   at weight 0 and writes the `horizon` block; `RIG_BUILDERS["Horizon"]`; the
   preview is the silhouette. Tests: Maya engine and panel, Blender, parity
   0 untriaged; a second Recalculate without a geometry change does not
   re-bake. Meets R7 (first version) and R1.
5. **Engine shaders.** *Shipped as* Unity `ShadowPlane.shader` — one
   legacy-CG SubShader, no `LightMode` tag and no pipeline includes, which
   covers Built-in **and** URP's `SRPDefaultUnlit` pass; HDRP keeps the
   importer's `HDRP/Unlit` rewire and so renders the silhouette (see Risks).
   The controller sets the source, frame, tile rect, bins and mapping per
   frame through a `MaterialPropertyBlock`, instanced for Level 2; the
   viewer gets a `ShaderMaterial` and an `InstancedMesh` for Level 2. Tests:
   rendered engine pixels against `HeightFieldMap.alpha` in both engines (the
   numbers are under *Engines* below); a fifty-prop atlas at K = 8 and 128²
   at most 26 MB. Meets R2–R5 in the engines.
6. **Preview shaders; G on demand.** A Maya `.ogsfx` (and a `.fx` for
   DirectX 11) and a Blender `gpu.shader.create_from_info` overlay for the
   runtime look (R7 second version), both assembling the shared body at run
   time; the height-field march as a second shader on the same data if a prop
   family fails phase 3's bound. **Not** EEVEE material nodes: they have no
   bitwise test and no integer texel fetch, so the occupancy mask cannot be
   read in a node graph at all.

### Criteria coverage

| Criterion | Met by | Proven by |
|:--|:--|:--|
| R1 · routes unchanged | phases 1–2: record v2, emission transport, loose PNG | the FBX and GLB integration harnesses, extended |
| R2 · runtime response | phase 2 (placement), phase 5 (outline) | source moved at runtime; transform and pixels against the reference |
| R3 · no ghosting | coverage per bin; hold, never fade | the random-bearing bound and the thin-pole fixture |
| R4 · penumbra | the disc's overlap in both axes | the penumbra-width test |
| R5 · mobile | two fetches and about thirty ALU; the VRAM table | a static shader-cost count; the fifty-prop assertion |
| R6 · fallback | silhouette in base color; the baked keys | the controller-less import test |
| R7 · DCC truth | silhouette preview, then the viewport shader | the panel tests |
| R8 · bake time | 0.73 s at 256², measured | the 3 s bake test |

## Contracts (implementation)

What the code maps showed changes three things above: the transport needs no
material slot (both routes already bind **loose files by name** — the Unity
importer searches the project for the record's texture, and the GLB
conversion carries each file the record names into the file as media, the
lightmap precedent); planes keep **their own material** in the file — the
DCC keeps per-plane shaders sharing one atlas texture, and the engines
consolidate and instance from the records (since v3 no fade rides a
material: every reader evaluates it, so planes sharing a map batch
whatever their fades); and the
DCC never instances planes — instancing is an engine-side optimization
derived from the records, so R6 stays intact. Everything below is what the
three work streams (pythontk + DCCs, Unity, viewer) build against.

### `shadows` v4

*2026-12-05.* Version 4 states every length in meters, +Y up, with no
`unit_scale`: the source ramp is `ShadowRecord.SOURCE_RAMP` (1 cm) and the
quad's lift over its ground `ShadowRecord.GROUND_LIFT` (0.1 mm), whatever
unit the rig was built in. A version 3 record is refused: re-export. A Z-up
scene is refused at build (the rig reads height along Y).

*2026-11-07 (v3).* One layout, two containers: the GLB carries this record as it
stands (the index-bound v2 block retired; on its `data_export` node since
2026-12-05), every file it
names riding as the bufferView of that name (`SceneRecords.GLB_MEDIA`). A
version 2 record is refused: re-export.

```json
{"version": 4,
 "planes": [{
   "name": "Box_shadow", "intensity": 1.0,
   "source": "shadow_source", "source_type": "point" | "directional",
   "source_size": 0.0, "source_angle": 0.0, "follow_source": true,
   "contact": "Box_contact_loc", "ground": 0.0,
   "radius": 0.014142, "height": 0.02, "max_stretch": 6.0,
   "falloff_power": 1.2, "fade_height": 0.04, "source_ramp": 0.01,
   "canvas": [-1.0, 1.0, -0.5, 0.5],
   "horizon": {"texture": "shadow_atlas_horizon.png", "size": 128, "spans": 2,
               "bounds": [-0.03, 0.03, -0.015, 0.015], "height_scale": 0.025,
               "frame_a": [1, 0, 0], "frame_b": [0, 0, 1], "rect": [sx, sy, ox, oy]},
   "silhouette": {"texture": "Box_shadow.png", "draw": true,
                  "atlas": {"texture": "shadow_atlas_projected.png", "rect": [sx, sy, ox, oy]}}}]}
```

- **Every plane carries its horizon map** (`horizon`, required), whatever its
  rig type: both producers bake it at create, and the record's producer
  bakes one a plane lacks (and, in an export, re-bakes one whose bake key
  changed); a plane that cannot be baked (its targets gone) is
  left out with a warning. A reader without the silhouette marches the
  horizon.
- **The silhouette is an extension** (`silhouette`, read by the GLB's readers
  alone, so unitytk's generated types omit it): the plane's own PNG, its
  atlas tile when packed, and `draw` -- the rig's type, which
  leaves the record: a **Projected** rig draws its silhouette (`draw: true`),
  a **Horizon** rig marches its map and keeps the silhouette as the fallback
  (`draw: false`).
- Lengths (`source_size`, `ground`, `radius`, `height`, `fade_height`,
  `source_ramp`, `horizon.bounds`, `horizon.height_scale`) are meters (v3
  stated DCC units beside a `unit_scale`). Node fields are leaf names, joined the way
  the records already join. `source_angle` is the angular *diameter* in
  radians (a sun: 0.0093). `canvas` is the stamp the expression reads --
  `[u0, u1, w0, w1]`: the far edge in top-disk radii from where the head
  lands, the near edge as a fraction of that far edge (so the anchor, a
  grounded target's feet, keeps its place in the texture), the sides as
  fractions of the width (`ShadowModel.rect`). It is the plane's, beside
  `max_stretch`, never the silhouette's: it decides where every reader
  places a following plane, so a reader without the silhouette (Unity) has
  it too -- placed by the default `(-1, 1, -0.5, 0.5)`, its quad cut off the
  penumbra a soft source spreads past it.
- The **model** an engine evaluates per frame is `ShadowProjection.model`
  with `contact` = the contact node's world position, `light` = the source
  node's world position (or `direction` = the way a directional source
  shines, written as its far point), `ground`, `radius`, `height`,
  `max_stretch`, then `ShadowModel.placement(canvas)` → the quad's center,
  extent along the bearing, extent across; yaw = `atan2(bearing.x,
  bearing.z)` as the Maya expression writes it. The placement applies only
  while `follow_source` and both nodes resolve; otherwise the imported keys
  play.
- **The fade** is `ShadowProjection.fade`, which every reader evaluates each
  frame from the same terms (no producer keys it, so no shadow plane rides
  `render_effects`), in meters:
  `fade = clamp(intensity / max(0.001, stretch^falloff_power) * clamp((L.y -
  C.y) / source_ramp, 0, 1) * clamp(1 - max(0, C.y - ground) / max(0.001,
  fade_height), 0, 1), 0, 1)` with `stretch = max(1, length / max(1e-4,
  2 radius))` and `length` the model's. The plane draws at `alpha = shadow *
  fade`, never past `intensity`; one whose source or contact does not
  resolve draws at `intensity`. The source-height ramp spans the plane's
  `source_ramp` -- the ramp its producer's preview has, **one unit of the
  rig**, in the record's unit: a Maya centimeter rig states 1 written in
  centimeters and 0.01 written in meters (the Scene Exporter can switch the
  working unit; the expression keeps its rig's), a Blender rig 1. A record
  that ramped over its own unit faded a centimeter rig exported in meters a
  hundred times slower than its preview. The 1e-4 and 0.001 floors are
  guards, in meters as the model's are; `source_ramp` is over 0. Both producers' live
  previews (Maya's expression, blendertk's material driver) are written from
  the same stamps and measured equal to it within 1e-6 at every frame (Maya
  3.4e-8, Blender 1.3e-7); the conformance cases
  (`Conformance.cases("shadow_projection")`) carry the fade, so a reader
  port is held to it.
- Atlas rects are the lightmap convention: `[scaleX, scaleY, offsetX,
  offsetY]`, `uv' = uv * scale + offset`, origin bottom-left, in both
  containers.

### The horizon map

*Replaced on 2026-09-05.* The first horizon map was the coverage-aware,
log-polar, two-layer map described under *Options* (D). Measured against the
exact projection on a 192-pixel canvas at three lights it disagreed 3 % on a
box, 7 % on a table, 8 % on a chair (20 % under a grazing light), 14 % on a
lamp, 19 % on a stool with stretchers and 22 % on an arch -- thin members'
shadows drawn as bin-quantized combs, a seat over a stretcher filled solid
(one interval per column per layer cannot hold two), a lintel's shadow smeared
across bins. Those were the representation, not defects, so the rig now ships
option **G**: a **height-field map** the shader **marches**. The same canvas:
1, 2, 2, 1.6, 2.8 and 5 %, at a bake of 0.03-0.06 s (was 2-5 s) and a
128 x 512 texture (was 1024 x 512). Encoding-1 maps are refused by every
reader -- the silhouette fallback stands -- and nothing decodes them any more.

- **Frame**: unchanged -- the contact node's local frame, origin at the node,
  up its local Y as exported, `frame_a` / `frame_b` in **FBX/glTF axes**
  (Maya `b = (0,0,1)`, Blender `b = (0,0,-1)`; its exporter maps local +Y to
  FBX -Z; that exporter turns only ROOT nodes upright, so a Blender contact
  arrives in its own Z-up frame and every consumer reads it through the turn
  back, +90 deg about X, told from the plane's quad lying in its local X/Y --
  unitytk `ZUpFrameAxes`, the viewer's `Z_UP_FRAME`). The bake runs in a
  **rigid** copy of that frame (axes normalized):
  the contact locator hangs under the target (or the targets' common
  parent) and inherits its scale,
  while every consumer normalizes the axes -- measured, a target scaled x2
  baked a 1 m map of a 2 m cube before this.
- **Footprint** (`horizon.bounds = [a0, a1, b0, b1]`, frame units): the
  target's horizontal extent padded by `ShadowHorizon.DEFAULT_PADDING` (10 %
  of the larger of the horizontal extent and the HEIGHT, each side; it was
  the extent alone until 2026-10-10), rasterized at `horizon.size` pixels per
  side (`S`, a power of two: 128 default, 256 the adaptive ladder's next
  rung). The march runs only inside it, so the padding is also how far a
  penumbra can reach sideways past the prop's outline -- and a penumbra's
  reach grows with the height the shadow falls from: padded by its width, a
  5 cm pole's was cut at 5 mm and drew a quarter of its shadow too light.
- **Columns**: per pixel up to `horizon.spans` (`K`, default 2) solid
  vertical spans `[lo, hi]`, heights above the ground plane -- the surface
  crossings at the pixel center, sorted and paired by the faces' orientation
  (a closed mesh enters and leaves, whatever its winding; a duplicate crossing
  from a shared edge is a duplicate), so a seat over a stretcher keeps
  daylight between them; a column with more spans merges its smallest gaps
  first; triangle edges are splatted at half-pixel steps as one hull span
  where the fill missed, so a member thinner than a pixel still registers. A
  face below the ground is clamped to it: a box cut by the ground is solid
  from the ground up.
- **Penumbra data**: per pixel the Euclidean distance to the nearest solid
  column (pixels) and that column's hull; per solid pixel the **interior**
  distance to the nearest empty one (`HeightFieldMap.interior`, the inner
  penumbra's sideways turn); and, for the shader, a **pyramid** over the
  columns -- per level the hull of a cell *and its eight neighbors* (an
  empty pixel's nearest column can sit in the next cell over) and the cell's
  least distance, zero exactly when it holds a column.
- **Channels** (one RGBA8 image, `S` tall and `S x (K + 2)` wide; row 0 of
  every tile is the frame's `b0` edge -- data, never flipped;
  `horizon.height_scale` is the height a 16-bit channel value of 65535
  stands for): span tile `k` (`0 <= k < K`): `R, G` the 16-bit `lo` (high
  byte, low byte), `B, A` the 16-bit `hi`; all zero = no span (`hi == 0` is
  the flag: a span that never rises above the ground is dropped at bake).
  Aux tile `K`: `R, G` the 16-bit distance in 1/64 pixel, `B` the nearest
  column's hull top and `A` its bottom (8-bit over `height_scale`). Pyramid
  tile `K + 1`: level `l` (`1 .. log2 S`) occupies `S >> l` rows from row
  `S - (S >> (l - 1))` and as many columns; `R` the dilated hull's bottom
  and `G` its top (8-bit, `G == 0` = nothing near), `B, A` the cell's least
  distance; the levels fill the tile's left half, and its right half holds
  the interior field, 8-bit in 1/4 pixel: texel `(S/2 + x/2, y/2)` carries
  the four pixels it covers as `R` (even `x`, even `y`), `G` (odd, even), `B`
  (even, odd), `A` (odd, odd), and texel `(S/2, S/2)` the marker `(83, 72, 1,
  165)` that says so. A map baked before the field has zeros there: it
  still reads, with the inner penumbra from heights alone, so the layout,
  the encoding and the record did not change. The record states the
  layout and nothing a reader derives (`ShadowHorizon.record`): no
  representation, encoding or level count -- the pyramid's levels are
  `log2 horizon.size`, and the height-field representation and this
  encoding are the record version's. `horizon.rect` is the block's rect
  inside the type atlas -- the block's **exact** rect, never gutter-inset,
  since the shader addresses texels through it. Every texel is **fetched**
  (`texelFetch` / `Load`), no mipmaps, never sRGB-decoded -- Maya's OpenGL
  path decodes any 8-bit texture a `GLSLShader` samples, so its preview binds
  a 16-bit promotion of the map (the preview table).
- **Shader** (per fragment, in the contact frame; the fragment's height
  replaced by the ground plane's; `L` = source - fragment, or `-direction`;
  `rho` = the source's angular radius, `asin(size / 2 / |L|)` or
  `angle / 2`; `c` = the cosine of the ray's elevation). Angles are true
  angles at the fragment: the ray runs `t / c` to a point `t` out, so a
  height gap `h` subtends `h c^2 / t` and a lateral one `l c / t`. The
  answer is the share of the source's DISC the prop hides -- the circular
  segment `disc(s) = (acos s - s sqrt(1 - s^2)) / pi` of a signed angle `s`
  over `rho`, `1/2` on the hard edge:

```
d = L.horizontal / |L.horizontal|;  slope = L.up / |L.horizontal|   (t runs along d, frame units)
clip [tEnter, tExit] to the footprint;  level = log2 S;  clearance = inf;  rise = side = 0
while t < tExit:
  cell = the level's cell at o + d t;  te = its exit;  h0, h1 = slope t, slope te
  level > 0: read the cell: a column inside (distance 0) -> descend iff gap([h0, h1], dilated hull) <= rho te / c^2
                                                            (skipped while the hull lies ABOVE the ray: rise = inf)
                            empty                       -> descend iff (distance - 1.5) pixel <= rho te / c
             else skip it: t = te
  level = 0: rise = max(rise, max over the spans topping the ray (hi_k >= h0) of (hi_k - h0) c^2 / tmid)
             a span k with gap([h0, h1], [lo_k, hi_k]) == 0 -> blocked:
                   side = max(side, (interior - 0.5) pixel c / tmid)   (the interior field BILINEARLY
                   at the ray's midpoint; no field: side = inf)
             else, while never blocked: clearance = min(clearance, gap c^2 / tmid) on a solid pixel, or
                   hypot(lateral c, vertical c^2) / tmid on an empty one (the distance field and the nearest
                   hull BILINEARLY at the midpoint; lateral = (distance - 0.5) pixel, vertical = gap([h0, h1], hull))
             blocked and min(rise, side) >= rho -> stop (the disc is hidden whole);  t = te
  after a cell, climb as far as the boundary just crossed is aligned
alpha = opacity (rho > 0 ? disc(blocked ? -min(rise, side) / rho : clearance / rho) : blocked)
```

  So the penumbra straddles the hard edge, half out and half in, and a
  member thinner than the penumbra keeps no umbra: its shadow grays out with
  distance. A blocked ray's depth is the least turn that frees it: up, over
  every span above it ANYWHERE along the walk (tilting up only moves where a
  ray meets a thin seat, so the seat's thickness is no escape), or sideways
  out of the deepest column it crosses (the interior distance, which also
  finds a slab's nearest edge); a column cell skipped above the ray needs a
  turn over `rho` to rise past, so the skip and the exact walk agree.
  *Replaced on 2026-10-10:* the ramp was `1 - clearance / rho`, outward from
  the hard edge only, with angles as gap over the HORIZONTAL distance -- 1/c
  too large sideways and 1/c^2 too large vertically. Measured against the
  disc-integrated hard shadow on the same map (`test_shadow_horizon`
  `test_the_penumbra_matches_the_area_light_integral`; a box and a chair, a
  6 deg source at 30 and 65 deg): mean error over the penumbra band 0.18-0.31
  (old) against 0.05-0.09, the band 2-8x too narrow under the high source
  (old) against within a quarter; total darkness 4-24 % over (old) against
  within 2 % on solid props (a pole: +10-30 %, a single ray's edge model
  reading each side of a thin member as a half-plane).

  This is **one text, not a specification**: it is
  `pythontk/geo_utils/shadow_horizon.glsl`, which every engine and both DCCs
  run (see *The shared shader body* below), and `HeightFieldMap.alpha` beside
  it is the numeric oracle they are pinned to -- the exact walk over every
  level-0 pixel the ray crosses (Amanatides-Woo), which the skipped cells can
  never change: a cell is skipped only when no pixel in it could block the
  ray or come within the margin. Edit the `.glsl` and the `.py` together;
  edit a mirror and `sync_shadow_shaders.py --check` fails.

  Measured (`test_shadow_horizon.TestMeasure`, one-texel-tolerant
  disagreement with the exact projection, `samples = 6`, `size = 192`): box,
  table, chair and stool 0.00 %, arch 0.2 % (raw 1.1 / 2.2 / 1.8 / 2.3 /
  4.8 %, edge registration on thin shadows); 7-16 traversal steps per ray on
  average, p98 32-106, against 300-550 for a plain half-pixel march (the
  centered penumbra, 2026-10-10: 22 on average, p98 98, on the chair under a
  3 deg source -- the penumbra is 2-8x wider, and a blocked ray walks on
  until it is buried `rho` deep). Two
  things the measurements taught: 8-bit heights cost the arch and the lamp
  one to two points, so heights are 16-bit; and a per-pixel lateral distance
  made the penumbra jump a quarter of its width when a boundary-hugging ray
  landed one pixel over in the GPU's float32 (0.21 against 0.07 at one
  viewer sample), so the distance field is read bilinearly at the ray's
  midpoint. A line-for-line Python port of the traversal agrees with the
  reference to 1e-9 on the viewer's fixture; the GPU pins are the engine
  tests.

### Real-time cost and the horizon cache (2026-10-10)

The rig exists for engines that cannot afford real-time shadows (R5), so its
cost was measured against one: a three.js page (the viewer's three 0.169) at
one 2048-pixel Quest-class eye on an Intel Iris Xe, a room of 16 chairs
(shadow planes on 16-19 % of the screen) and one shadow filling a third of it,
against a `DirectionalLight` with a 2048 PCF-soft shadow map
(`pythontk/tests/temp_tests/_shadow_gpu_bench.py`, scratch; same-page A/B, the
median of interleaved rounds, ms a frame over no shadows):

| | room | one shadow up close |
|:--|--:|--:|
| PCF shadow map | +2.7-3.0 | +3.0-3.8 |
| projected rig (one fetch a pixel) | +0.3 | +0.1 |
| horizon march per pixel, the outward ramp | +4.1-7.5 | +5.9 |
| horizon march per pixel, the centered penumbra | +10-17 | +11-19 |
| horizon cache, a target and a render per plane, all re-marched each frame | +8-13 | +1.0 |
| **horizon cache, one atlas, one pass, all re-marched each frame** | **+3.4** | **+0.6-1.1** |
| horizon cache, the light still | +0.3 | +0.3 |

Marched per pixel the horizon rig is no real-time option: 1.5-6x a shadow
map, doubled again by a headset's second eye. So the engines CACHE it: a
plane's shadow is marched over its own UVs into its rect of ONE R8 atlas (a
texel per three map pixels, a 256-texel slot per plane, a one-texel gutter,
sampled half a texel in) and the plane samples that -- one bilinear fetch a
pixel, the projected rig's cost, and one march for both eyes. A plane
re-marches only when its placement, the source or the ground moves in the
CONTACT's frame (a turntable spin, or a prop carried with its own light,
re-marches nothing), every due plane in one pass (a render target switch is a
tile flush on a mobile GPU; one per plane had cost four times the march),
within a per-frame texel budget (65536, about seven chair-sized planes), the
stalest first; a plane the budget defers keeps the placement it was marched
at, so its image and its position never disagree. Viewer:
`shadow_rig.js` (`session.cache`, `session.cacheStats`); Unity:
`ShadowPlaneCache` with the shader's `SHADOWPLANECACHE` pass, the atlas bound
globally (`_ShadowCache`) so the shared material stays instanced, per plane
`_CacheRect` / `_Cached` (`ShadowPlane.cacheShadow`). The DCC
previews march per pixel: a viewport is not the budget. Pinned:
`test_shadow_web` (the cached pole against the reference: mean 0.026, worst
0.23 at the pole's needle-sharp foot where the slot caps; a still light and a
turntable spin re-march nothing, a moved source once) and
`test_shadow_plane_runtime_integration` `test_05b`; the per-pixel parity pins
turn the cache off.

### The projected map and the atlas

- The silhouette PNG is unchanged (top row = the light-side edge). A plane's
  UVs stay the polyPlane / quad defaults **remapped into its atlas rect**
  when packed, so a fallback viewer renders the tile with no transform. The
  DCC material per plane keeps its own shader and opacity chain and points
  its file node at the atlas PNG.
- `ShadowAtlas` (pythontk): equal-size square tiles in a grid, one atlas PNG
  per rig type per scene (`shadow_atlas_projected.png`,
  `shadow_atlas_horizon.png`), a gutter of 2 texels inset with
  `inset_atlas_rects`, rects published through `snap_atlas_rects`;
  `write_tile` rewrites one tile in place (Recalculate never repacks);
  `pack` repacks when a rig is added or removed. Mixed tile sizes take the
  largest cell.
- **Panel**: `Planes:` (Combined / Per object), `Atlas:` (Auto / Off / On)
  where Auto packs once two rigs of a type exist, and a **Pack Atlas**
  Utility action. Instancing has no DCC option: the engines instance planes
  that share a type and an atlas.

### Engines

- **Unity**: `ShadowPlaneImporter` rewires every plane of a model to one
  shared material per rig type on the package's `ShadowPlane.shader` (a
  legacy CG unlit-transparent shader with `multi_compile_instancing`, so it
  renders in Built-in and URP; HDRP keeps today's `HDRP/Unlit` rewire and
  the silhouette), pins the `_horizon` PNG (sRGB off, alpha-is-transparency
  off, no mipmaps, clamp, RGBA32 per platform) and swaps each plane's mesh
  for the first plane's so GPU instancing batches them. `ShadowPlane`
  gains the runtime: it resolves the source and contact by name, evaluates
  the model in `LateUpdate`, places the transform, and writes the per-plane
  block (`_Rect`, `_Mode`, `_Intensity`, `_HorizonRect`, `_HorizonParams`,
  `_HorizonRange`, `_MaxStretch`, and the frame as `_Origin` / `_AxisA` /
  `_AxisB` / `_AxisUp` with `_Source` / `_SourceRadius`);
  `RenderOpacityController` keeps writing `_BaseColor.a` into the same
  block. The horizon evaluation itself is `ShadowPlaneHorizon.hlsl`, a
  generated mirror that rides the controller through the deployer's
  longest-stem rule.
- **Viewer**: a Python pass `MeshConvert.apply_glb_shadows(edit,
  search_dirs)` in `fbx_to_glb` carries the v3 `shadows` record as it stands
  to the GLB's `data_export.shadows` (one layout, two containers) and rides
  every file it names -- each plane's `horizon.texture`,
  `silhouette.texture` and `silhouette.atlas.texture` -- as the bufferView
  named by that file (`SceneRecords.GLB_MEDIA`), its bytes as they are, the
  FBX's own embedded copies found first. Nothing is bound by index. The
  packaged feature `net_utils/preview/features/shadow_rig/shadow_rig.js`
  (pythontk; a built-in `PreviewServer` script, its model in `model.js`
  beside it) reads it on `load`, resolves each plane, source and contact by
  name (the `lightmaps` record's rule, `kernel/resolve.js`), decodes each map
  off its view (the horizon map as data: no mipmaps, clamped), builds one
  `ShaderMaterial` per plane -- the silhouette where `silhouette.draw` and the
  file holds it, else the horizon march, else the silhouette as the fallback,
  in one shader (`uMode`) -- merges silhouette planes that share an atlas into
  an `InstancedMesh` with per-instance rect and opacity attributes, and on
  `frame` places each following plane from the model and draws every plane at
  its shadow times `ShadowProjection.fade`, evaluated from the placement (a
  plane whose source or contact does not resolve draws at `intensity`).
  Textures it creates are excluded from `disposeModel` the way
  `scene.environment` is.
### The shared shader body — one text, every consumer

`pythontk/geo_utils/shadow_horizon.glsl` **is** the evaluation above. There
is no second implementation of it: the WebXR viewer's GLSL and Unity's HLSL
are generated mirrors of that one file, spliced between markers by
`m3trik/scripts/sync_shadow_shaders.py` (`--check` is the drift gate,
`pythontk/tests/test_sync_shadow_shaders.py` the suite pin), and Maya and
Blender assemble it at run time from `ShadowHorizon.shader_source(language)`.

The split is by capability, not by taste: a consumer that **is** a Python
process when it needs the shader assembles it and carries nothing; one that
is not — a browser, a Unity project — carries a mirror. That is
CODE_STANDARD §6's sanctioned duplicate, invoked exactly twice.

Three things stay per-engine because they cannot be anything else:

| Per-engine | Why |
|:--|:--|
| `SH_Fetch(col, row, xi, yi)` | glTF's top-left texture origin, Unity's **two** row flips (tile grid *and* `Load`) and Maya's own convention are irreducible. The body computes the grid cell and never a texture address. |
| the uniform block | three-in-one instancing props, `ShaderMaterial` uniforms, `.ogsfx` blocks and Blender push constants have nothing in common but their values. |
| the language prologue | `#define SH_HLSL` swaps `vec3`/`float3`, `mix`/`lerp` and `atan`/`atan2`. A *language*, never an engine — `shader_source("unity")` raises. |

The frame reaches the shader as an **origin and three world-space axes**
(`ShAlpha(g, worldPos, origin, axisA, axisB, axisUp, source, sourceSize)`),
not a world-to-contact matrix: every binding is then a `vec3`, which a Maya
`.ogsfx` uniform, a Blender push constant and a Unity instanced property are
all proven to carry, and Unity's instancing buffer loses fifteen floats per
plane. `source.w` picks position (1) or the direction the source **shines**
(0); `sourceSize` carries **full** widths, halved in the shader and nowhere
else.

Two rules the shared body enforces that the shipped shaders each broke
differently:

- **The fragment is projected onto the ground plane before `L` is formed.**
  The bake marches from height 0, while every rig lifts its plane by
  `GROUND_LIFT` — so forming `L` from the fragment measures against a plane
  the map was never baked on. The body replaces the height with the map's
  `ground`, exactly as `HeightFieldMap.alpha` does.
- **The coverage integral walks the whole three-bin window** (`k − 1`, `k`,
  `k + 1` — 48 sub-bins). The viewer's GLSL inspected three sub-bins, which
  clipped any penumbra wider than that.

### The DCC previews (phase 6)

Both DCCs show a **Horizon** rig's shadow the way the engines will -- R7 met
for the horizon type -- from the same `shadow_horizon.glsl` body, assembled at
run time by `ShadowHorizon.shader_source()` behind a per-DCC host prologue.
Same name (`ShadowPreview`: `attach` / `detach` / `toggle` /
`prepare_for_export`, the panel's **Live Horizon Preview** box), same
behavior, a different mechanism where the DCCs leave no choice:

| | Maya (`mayatk/rig_utils/shadow_rig/shadow_preview.py`) | Blender (`blendertk/rig_utils/shadow_rig/shadow_preview.py`) |
|:--|:--|:--|
| Mechanism | a hardware **material**: `dx11Shader` + `.fx` on DirectX 11, `GLSLShader` + `.ogsfx` on OpenGL Core Profile, the effect written beside the horizon PNG so a saved scene rebinds it; legacy OpenGL (Pixel Shader 4) refused with the message that says so. Both bind the map's **16-bit promotion** (`<map>_preview16.png`, written beside it, refreshed after a re-bake): VP2's OpenGL path sRGB-decodes any 8-bit texture a `GLSLShader` samples -- Raw color space, color management and `MayaGammaCorrection` change nothing (measured: R came back as the piecewise sRGB decode of its byte, A untouched) -- and a 16-bit texture has no sRGB format to decode | a `gpu.shader.create_from_info` **overlay** in a `SpaceView3D` `POST_VIEW` handler (EEVEE nodes cannot bit-test a data map); the plane hidden while it stands in; refused headless, where the GPU module has no backend |
| What it borrows | the plane's shading-group *membership* only -- the real network stays wired and `_plane_shading_groups` reads the snapshot, so the silhouette's file node, the opacity chain and the export record are the same with it on | the plane's viewport visibility only; nothing the record reads |
| The frame | `O` / `A` / `B` / `Up` driven live by `decomposeMatrix` + `vectorProduct` nodes off the contact's world matrix; up is the contact's `+Y` | the contact's **local** frame (`X`, `Y`, up `Z` -- not the record's exporter-axes `HORIZON_FRAME`) through `matrix_world`, refilled per draw |
| Export | the `"shadow_preview"` stager (`FbxUtils.register_export_stager`) detaches every preview before any producer runs and re-attaches it after the write; the `shadows` producer publishes the record from the real materials | the same `"shadow_preview"` stager (blendertk's `FbxUtils.register_export_stager`) stands the overlay down for the write and back up after it; the same producer publishes |
| Verified, drawn | `tests/shadow_preview_device_check.py`: one **fresh** GUI Maya per device via `MAYA_VP2_DEVICE_OVERRIDE`, playblast alpha vs `HeightFieldMap.alpha` on 8474 pixels -- **DirectX 11 and OpenGL Core Profile: mean \|d\| 0.0000, p98 0.000, 0.00 % over 0.05**, 33 of 33 checks each -- the traversal and the reference agree to the pixel (before the 16-bit texture, OpenGL sRGB-decoded the 8-bit map and drew only part of it) | `tests/shadow_preview_gui_check.py` (windowed): 16132 pixels in display space (overlays blend in linear light, the viewport encodes) -- **mean \|d\| 0.0012, p98 0.004, 0.00 % over 0.05**, umbra 1.016 x the reference's |
| Verified, headless | `tests/test_shadow_preview.py` (19): the device classifier, both effect texts, the accessor guard, the export stager, the 16-bit promotion, delete / rebuild / recalculate carrying a standing preview | `tests/test_shadow_preview.py` (12): the frame math, the uniform block, the refusal, the export stager |

Facts each of these cost a launch to learn: Maya's `texelFetch` / `Load`
reads the PNG **top-down** on both devices (Unity's `Load` is the other way
round), an `.ogsfx` sampler needs explicit `TEXTURE_MIN/MAG_FILTER` or the
texture is incomplete, a Blender `GPUUniformBuf` must outlive `batch.draw`
(a freed one samples as zeros -- a running overlay that drew nothing), and a
Blender overlay is read back through the viewport's display transform.

- **Reference**: `HeightFieldMap.alpha(points, light, ...)` in pythontk is the
  oracle both engine shaders are pinned to — really pinned, as of
  2026-09-03, and by rendered pixels rather than by inspection:

  | Engine | Harness | Measured against `HeightFieldMap.alpha` |
  |:--|:--|:--|
  | GLSL, positional | headless Edge through Playwright, the real `viewer.html` (`pythontk/tests/test_shadow_web.py`) | 48 ground points — 22 in shadow, 18 in the penumbra — worst \|shader − reference\| **0.0138** |
  | GLSL, directional | same | 54 points — 34 in shadow, 29 in the penumbra — worst **0.0189** |
  | HLSL (Unity) | Unity batch-mode render (`unitytk/tests/test_shadow_plane_runtime_integration.py`) | 7143 rendered pixels, 1306 in shadow: mean \|d\| **0.0008** (point source) / **0.0002** (disc), p98 0.002 |

  A directional source is its own row because it is its own evaluation: one
  bearing and one elevation for the whole plane instead of a per-fragment
  pair, and a `w = 0` uniform the shader negates — a sign error there is
  invisible to every positional test. Nothing rendered that path before; the
  viewer's directional coverage was the *projected* rig's placement, and
  Unity's horizon tests are all positional. Its fixture must also sit **off**
  a bin center: a directional source gives every fragment the same `s` at
  once, so a centered bearing puts `s` at exactly 0.5 — a dead tie in `side`
  and a boundary in `floor(s · 16)`, decided by whether the GPU's float32
  `atan2` lands a hair either side of numpy's float64.

  Until then this section claimed a pin neither test provided. The viewer's
  compared against a hand-written analytic pole answer at `delta = 0.1`, and
  Unity's against `HorizonFixture` — a numpy transcription of
  `ShadowPlane.shader` itself, so it pinned the shader to a copy of the
  shader. That transcription is deleted; its *bake* half stays, because a map
  with two runs per bin and a floating disc is a fixture worth having, and it
  now feeds `HeightFieldMap.from_rgba`. The viewer's analytic answer stays too,
  demoted to a **second** assertion: the reference is checked against the
  closed form in the same pass, so a wrong reference cannot pass by agreement
  alone.

### Follow Source, Softness, the preview at commit (2026-09-06)

Three reports from use, one cause each, fixed in both DCCs (`ShadowRig` +
the panel; blendertk mirrors every name):

| Report | Cause | Now |
|:--|:--|:--|
| *"the projected rig has no way to reproject when the source moves; toggling Preview fixes the angle"* | the expression re-places the **plane** live (measured: `rotateY` −90 → 180 across a 90° source move), but the **drawn shape** is one direction's projection and only *Recalculate Silhouette* redrew it | **Follow Source** (panel box, on by default; `ShadowRig.auto_recalculate(on)`): an attribute-changed callback on every rig's source and its ancestors (Maya, via `ScriptJobManager.add_om_callback`; Blender: a `DepsgraphUpdated` subscription comparing world matrices) queues one deferred `recalculate_stale()` per idle, which redraws the planes whose source moved past `AUTO_RECALCULATE_DEG` (2°) **or** `AUTO_RECALCULATE_DISTANCE` (10 % in or out along the same bearing — perspective growth, which the bearing test alone missed; the raster now stamps `silhouetteDistance` beside the bearing). 0.1 s at 512 px, 0.4 s at 1024, so a dragged light re-projects as the drag settles. Scene-open aware; `create` / `set_source` watch their source. |
| *"we need a shadow softening adjust"* | the penumbra came only from a source's physical size (an area light's plate, an Arnold radius or angle) — a locator was always sharp and nothing in the panel said so | **Softness** (panel spinbox; `set_source_softness` / `source_softness` / `source_size`): `shadowSoftness` on the **source** — the diameter the shadow gives it in world units, degrees for a directional light — overriding the physical size, so every rig the source lights, the Maya preview (bound live off the plane's `sourceSize` stamp), Unity and the viewer (the record's `source_size` / `source_angle`) share one penumbra. The box shows the named source's effective size and Recalculates the planes it lights on edit. |
| *"the horizon rig acts the same as the projected one; it never morphs"* | without its live preview a horizon plane shows the silhouette fallback — by design indistinguishable from a projected plane — and the preview was a second, opt-in toggle | a committed **Horizon** rig attaches its preview at once where the device compiles it (`_preview_new_horizon`); the box mirrors what stands and turns it off. The morph itself was already right (both device checks move the source between shots). |

Verified: Maya headless 45 (`test_shadow_rig`: Softness on a locator draws
the area-light penumbra, degrees for a sun, the record carries it; Follow
Source queues one pass per set, an ancestor's move too, distance-only moves
re-render), Maya GUI 33 (`test_shadow_rig_panel`: the boxes, the commit
attaches the preview), Blender 268 (`test_shadow_rig`, the same checks over
the depsgraph event), and live in a fresh GUI Maya
(`tests/temp_tests/_follow_source_gui_probe.py`, two command-port round trips
so the deferred pass gets a real idle): a 90 deg source move restamped the
bearing and rewrote the PNG on its own, Softness 1.5 landed on the plane, the
record and the preview's live uniform, and the committed Horizon plane's
playblast moved its shadow from one side of the frame to the other as the
source crossed over (mean pixel difference 14.5 of 255). The pass queues at
plain idle priority: a lowest-priority idle never came while the port held
the session. Note for tests: mayapy runs `evalDeferred` at once and a
`--background` Blender never services its timer — count passes, or read the
queued flag, rather than wait for an idle that never comes.

### The feet, the target, Reproject, and a Softness box that settles (2026-09-07)

Four reports from use, fixed in both DCCs (blendertk mirrors every name):

| Report | Cause | Now |
|:--|:--|:--|
| *"the projected rig moves away from the bottom of the mesh, where the shadow should always meet"* | the canvas stamp pinned the canvas's **back edge** in footprint radii and the far edge on the projected head, so the drawn feet inside the texture slid forward with the far edge as the source lowered (measured: 2.2 units ahead of a 2 m box's feet at a 20° source drawn from 60°). The first fix of this gap (a length-fraction stamp → base/top radii) had pinned the wrong point. | `ShadowModel.rect` / `fractions` stamp the near edge **as a fraction of the far edge**, so the anchor keeps its place in the texture at every light height; the far edge still lands on the projected head. The Maya expression, the Blender drivers, `ShadowPlane.cs` and the viewer's `placement` are one line each, pinned to the model by the DCC parity tests, the Unity batch pass and `test_shadow_web`. Cost: the part behind the feet stretches with the reach — it bridges the moves between two renders, which Follow Source now bounds. |
| *"there is still no way to reset the projection"* | Follow Source watched the **source** only: a prop carried or turned under a fixed light went stale without a re-render (the bearing stamp was a world direction, blind to a turned target), and the only manual re-render sat in the collapsed Utility group | Follow Source watches the **targets** and their ancestors too (Maya: the same attribute-changed callback; Blender: the same matrix compare, skipped while the timeline plays or scrubs — the first update after re-projects the pose it stopped at); the bearing is stamped **in the contact's frame**, so a turned target reads as stale. **Reproject** (the refresh icon on Source Name's option box; `reproject_sources`) re-renders every plane the named source(s) light from where the source and the target are now — the manual form, and the one for a geometry edit Follow Source does not watch. |
| *"the spinbox should wait until I'm done adjusting"* | `widget.debounce` (uitk) restarted on every signal, but nothing told it the user was still on the value — an arrow held down or a half-typed number fired the slot on every pause | uitk `SlotWrapper` holds a debounced call while the widget reports `adjusting`; the spin boxes (`SpinBoxAdjustingMixin`) report it while a mouse button is held on the box or a typed edit is uncommitted. `debounce` can be declared in the `.ui` as a dynamic property; the Softness box carries `debounce=400` and `keyboardTracking=false` in both twins. |
| *"Source From Selection belongs in the source field's option box"* | a full-width button | `txt_source` is a uitk `LineEdit` whose option box holds the pick icon (Source From Selection, `source_from_selection`) and the refresh icon (Reproject); `b004` is gone from both twins (parity sweep clean). |

Verified: pythontk `test_shadow_projection` 25 (the anchor's fraction is
invariant under the light's height and the base factor), `test_shadow_web`
30 (the viewer pin), Unity batch 5 (the C# pin), Maya headless
`test_shadow_rig` 45 (the drawn feet under the box's feet as the source
lowers; a target's move and turn fire and re-render), Maya GUI
`test_shadow_rig_panel` 35 (the option-box actions, Reproject, the settling
Softness box), Blender `test_shadow_rig` 276, uitk `test_switchboard` /
`test_double_spin_box` (the hold, the `.ui` property, `adjusting`), and a
live probe in a fresh GUI Maya (`tests/temp_tests/_follow_source_gui_probe.py`):
a target carried and turned under the light re-projects through the real
idle loop, and the drawn feet sit on the contact afterwards.

### Intensity, Ground Y, and a static fade that ships (2026-10-15)

| Asked | Was | Now |
|:---|:---|:---|
| *"the shadow looks soft in Maya but way too heavy in WebXR"* (a production scene, BODY_shadow, links broken on purpose) | the plane's fade held a static 0.836 that only a fade TRACK carries, and a held value writes none, so the GLB arrived at alpha 1.0: solid black | `MaterialRecords._opacity_factor` reads an opacity's scalar part (a constant, or texture alpha x a scalar through a `multiplyDivide`) into the `materials` record's `baseColorFactor[3]`, which the GLB build applies (`MeshConvert.apply_glb_materials`). Since shadows v3 a shadow plane's fade is no track: every reader evaluates it from the record's terms, capped by its intensity |
| *"an overall transparency param"* | `shadowIntensity` worked only through a live expression | **Intensity** (panel; `ShadowRig.set_intensity`): a live rig takes the stamp, a baked or unlinked plane's own fade is rescaled by new / old (its shape kept) |
| *"a Y offset adjust, since sometimes the floor is not at Y 0"* | `groundHeight` was an attribute edit, live rigs only | **Ground Y** (panel; `ShadowRig.set_ground_height`): live, the stamp; a held height laid on the floor (absolute: the stamp may be stale); keys shifted by the difference |

Measured in the real viewer (headless Edge, the exported GLB with the
factor written): three.js blends in display space, so the darkest pixel is
exactly `1 - alpha` (0.158 at 0.836, 0.395 at 0.6, 0.545 at 0.45). Maya's
VP2 blends in linear, so the same 0.836 drew about 0.5 there: **one opacity
reads about twice as dark in WebXR as in the viewport.** BODY_shadow ships
at intensity 0.54 (opacity 0.45).

## Risks

- Two members in one bin merge into their hull; two layers on one ray
  over-block the gap; a jump in height between bins bevels. Bounded by K,
  measured per prop by the reference test, escalated to G when a prop family
  needs it.
- The data map must survive both importers as data: Unity pins flags only on
  a loose file's first import, and the sub-asset copy cannot be pinned; the
  viewer must rebind from the manifest before anything samples. The phase-2
  integration tests are the guard, and the lightmap carrier is the precedent.
- Platform texture compression on mobile is off by policy until measured; the
  VRAM table is what that policy costs.
- A deforming target is out of scope for every baked type; the doc says so,
  and option E is the answer when it is needed.
