# Scene Exporter — Export Template Rules

The single source of truth for authoring a Scene Exporter **export template** (by
hand or by handing these rules to an agent). An export template captures the
panel's run configuration — settings, tasks, checks, FBX preset, output format —
under a name, so a project setup is one click away.

Templates are managed from the **Preset** combo, the left one of the two under
the Output Filename — **Refresh** (reload the active template) and **Save** icons,
plus a **menu button** (Rename / Open Folder / Delete for your own templates). The FBX
plug-in preset is a row of the **Settings** combo beside it (and a key inside the
template).

---

## Rule 0 — a Saved template *is* the live schema

Don't hand-write a template from scratch. **Configure the panel exactly how you
want it and click Save** — that produces a complete, valid template listing every
key your build supports with a correct value. To author or edit one (or brief an
agent), **start from a Saved template** and change only the values you care about.

This is what keeps the rules a single source of truth: the format below is the
stable contract; the *keys and their valid values* come from the live panel via
Save — never from a hand-maintained list that can drift.

## Rule 1 — the file is plain JSON

```json
{
  "_meta": { "version": 1 },
  "<setting key>": <value>
}
```

- `_meta` is reserved — leave it as-is.
- Every other entry is `setting key → value`.
- **Unknown keys are ignored**, and **omitted keys keep their current value** — so
  a template may safely set only the settings it cares about. Loading logs one
  short warning when the template doesn't cover some of the panel's settings
  (they keep whatever the previous template or session set) — expected for a
  deliberately minimal template; for a full snapshot it means the template
  predates newer settings and a re-save (Rule 0) will capture them. The
  affected setting keys are listed in the debug log.

## Rule 2 — values match the control's type

| Control | Value in the template | Examples |
|---|---|---|
| Checkbox (most tasks/checks) | `true` / `false` | `"smart_bake": true`, `"check_hidden_geometry": true` |
| **FBX preset** (`cmb000`) | the preset **name** (filename, no extension) | `"cmb000": "unity_animation"` |
| Text field (`ignore_groups`, Exclude ▸ **Groups**) | a string of comma-separated name patterns | `"ignore_groups": "temp, proxy"` |
| Numeric field (`check_texture_file_size` max size in MB) | a number; `0` disables the check | `"check_texture_file_size": 16` |
| Numeric field (`floor_depth`, the **Max Depth Below Floor** check, scene units) | a number; `0` disables the check | `"floor_depth": 0.5` |
| Other dropdowns (units, framerate, output format) | the **option's position** (0-based integer) | `"cmb004": 0`  ← FBX |
| **Texture file type** (`texture_file_type`, a Tasks row) | the option's **label**: `Original`, a container (`PNG` … `HDR`), `KTX2` or `KTX2 + PNG/JPEG`. The container EVERY texture ships in — scene maps and a GLB's embedded copies alike; each destination clamps what it cannot carry (both KTX2 entries ride the GLB only: `KTX2` alone needs a basisu-capable viewer, while `KTX2 + PNG/JPEG` — headless value `"ktx2+fallback"` — adds a PNG/JPEG copy of each map so the GLB also imports into Blender/Unreal; a GLB falls back to PNG for anything glTF cannot embed) | `"texture_file_type": "Original"` |
| **Optimize Textures** (`texture_optimize`, a Tasks row) | the option's **label**: `OFF`, `Optimize` (no resize), `Optimize + Max 512` … `Optimize + Max 8192`, `Optimize + Template Budget` | `"texture_optimize": "Optimize"` |
| **GLB dials** (`secondary_max_size`, `uastc_rdo`, `glb_key_tolerance`) | the option's **label** | `"glb_key_tolerance": "Within 1e-4 (0.1 mm)"` |
| **Texture template** (`cmb005`, a Tasks row) | position of the map-registry workflow; `0` = As Authored | `"cmb005": 0` |
| **Texture Output** / **Animation Output** (`texture_write_back`, `animation_write_back`) | position: `0` Export Copies (scene untouched — the default), `1` in place. Whether the texture rows, and the four key-editing rows, leave their edits in your scene or have them restored after the write | `"animation_write_back": 0` |
| **Bake Range** (`bake_range`, an Animation row) | position: `0` OFF (keep the preset's range), `1` Auto — the declared shots' span, falling back to the keyframe extent when the scene declares none (the default), `2` Keyframe Extent, `3` Scene Animation Range. Every choice is then widened to cover every take the shots declare, so none can ship metadata describing animation the file lacks | `"bake_range": 1` ← Auto |
| **Hierarchy vs Previous** (`check_hierarchy_vs_existing_fbx`, a Checks row) | position: `0` OFF (the default), `1` Strict — any node missing or new fails, what the old checkbox's `true` did (a saved `true` still reads as it), `2` New Nodes Pass — a node gone, renamed or moved fails, a new node passes and is listed as a warning unless it takes the name of a node that shipped | `"check_hierarchy_vs_existing_fbx": 2` ← New Nodes Pass |
| **Optimize Keys** (`optimize_level`, an Animation row) | position: `0` OFF, `1` Static Curves Only, `2` Static + Flat Keys (the default — what the old checkbox did), `3` + Simplify (lossy), `4` Reduce To Extremes (was Unbake). Also sets the level used inside **Smart Bake** | `"optimize_level": 2` |

> Replaced keys: `set_bake_animation_range` and `optimize_keys` were checkboxes
> and are now the `bake_range` and `optimize_level` combos. A template carrying
> either bool trips the uncovered-keys warning rather than restoring `true` as
> combo index 1 — a mode/level you never chose; re-save (Rule 0) to migrate it.
> `cmb006` (GLB-only container) is now `texture_file_type`;
> `glb_optimize_textures` is gone — **Optimize Textures** covers the GLB's
> resolution too; and the old `optimize_textures` checkbox + `texture_max_size`
> dropdown pair is now the single `texture_optimize` combo. A template carrying
> `cmb006` still loads (its value is read as the new dial) and the retired flag
> is ignored; a template carrying the old optimize pair trips the "doesn't
> cover N new panel settings" warning instead of silently dropping its size
> ceiling — re-save (Rule 0) to migrate it.

> `check_objects_below_floor` was a checkbox and is now the `floor_depth`
> spin box (how far geometry may reach below the floor; `0` OFF). A template
> carrying the bool trips the uncovered-keys warning; re-save (Rule 0) to
> migrate it.

> `version` (the Version pattern) and `chk004` (the Timestamp checkbox) are
> retired: the Output Filename spells both itself (`*_v{n:03d}`,
> `*_{date}_{time}`) and, like the output directory, is per-export. A template
> carrying either key loads with that key ignored, and picking it in the panel
> warns and names the spelling that replaces it.

> `txt002` (the RegEx field) is retired: the regex is written into the Output
> Filename itself, `{scene:PATTERN->REPLACEMENT}` (`{scene:_module->}` drops
> `_module`), and the Output Filename is per-export, never templated. The panel
> folds a RegEx it had saved into its Output Filename once, when it opens; a
> template carrying `txt002` loads with that key ignored.

> Retired 2026-10-19: `check_mangled_names`, `check_sheared_local_transforms`,
> `check_duplicate_materials`, `check_untied_keyframes` and
> `check_floating_point_keys` -- each check now runs after its fix row
> (`conform_shape_names`, `flatten_sheared_chains`,
> `reassign_duplicate_materials`, `tie_all_keyframes`, `snap_keys_to_frame`)
> whenever that fix is on; `check_output_writable` runs on every export; and
> `baked_reflections` is gone (the deliverable publishes the lighting recipe's
> own level). A template carrying any of them loads with the key ignored, and
> picking it in the panel says what changed: a check it asked for whose fix
> it leaves off (turn the fix on to keep the check), a fix whose check it left
> off (now checked), a Baked Reflections level other than the recipe's own.

> Most dropdowns are stored by position, not label; the FBX preset, the texture
> file type, Optimize Textures and the GLB dials by label, because their lists are
> built from registries that grow (a position saved before one switched still
> loads). Either way the reliable way to set them is in the panel, then Save
> (Rule 0). (If the positions read as opaque, ask for the "dropdowns by name"
> change — it makes every dropdown value a readable string like `"FBX + GLB"`.)

## Rule 3 — what is *not* templated

Machine/scene-specific fields are deliberately excluded and never saved into a
template: **output directory**, **output name**, and the **log output** pane. Set
those per-export.

---

## Illustrative example

Save your own for the exact, complete key set — this just shows the shape:

```json
{
  "_meta": { "version": 1 },
  "cmb000": "unity_animation",
  "smart_bake": true,
  "optimize_level": 2,
  "bake_range": 1,
  "check_hidden_geometry": true,
  "check_valid_paths": true,
  "cmb004": 0,
  "ignore_groups": "temp"
}
```

## Briefing an agent

> Build a Maya Scene Exporter export template (JSON). I've attached a template I
> Saved from the panel — it lists every valid key for my build. Keep `_meta`
> unchanged. Set checkbox keys to `true`/`false`, set `cmb000` to an FBX preset
> name, set `ignore_groups` to comma-separated group patterns, and leave the
> numeric dropdown keys at the values in the attached file unless I tell you
> otherwise. Omit any key I don't mention. Return the JSON only.
