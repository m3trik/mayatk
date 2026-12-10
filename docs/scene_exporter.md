# Scene Exporter

One press of **Export** takes a scene to its target. Its **Validation Checks**
hold the scene to what a delivery must be, and a failed one stops the run
before anything is written, naming the object. It writes FBX and USD, and GLB,
which Maya does not export itself. What a target needs changed (**Tasks**:
constraints and IK baked to keys, textures packed into the target's layout) is
changed for the file only, on a layer and in staged copies, then put back, so
one authored scene serves several targets, each a saved **Preset**. In an FBX,
each of the scene's takes rides out under its own name, and the scene's
records (its shots, audio cues, materials, effects) ride with them.

The same panel ships in Maya (`mayatk`) and Blender (`blendertk`) over one
engine, pythontk's `SceneExporterBase`; the differences are listed under
[Maya and Blender](#maya-and-blender). The [Shot Manifest](shot_manifest.md)
builds the shots it exports and the [Shot Sequencer](shot_sequencer.md) edits
them.

[Watch the whole demo](images/scene_exporter.mp4): a five-step filter service,
from the shots the Shot Manifest built to the FBX a Unity task is built from.

**Contents:** [Getting started](#getting-started) · [The panel](#the-panel) ·
[The file name](#the-file-name) · [Tasks](#tasks) · [Checks](#checks) ·
[Export](#export) · [What the file carries](#what-the-file-carries) · [How the
scene is protected](#how-the-scene-is-protected) · [Presets](#presets) · [Maya
and Blender](#maya-and-blender) · [Calling it from code](#calling-it-from-code)

## Getting started

1. Open it from the Scene menu: **Export ▸ Scene Exporter**.
2. Set **Output Directory**. Left empty, the file goes beside the saved scene.
3. Set **Output Filename**, or leave it empty for the scene's own name. Hover
   the field to see the file the next export writes.
4. Pick a **Preset**, or check **Settings** (Format first), **Tasks** and
   **Validation Checks**.
5. Press **Export**. The footer shows the run's progress and the log below the
   button shows each step. A check that fails stops the run and asks.

The panel's `?` holds the short form, and links the [Scene Exporter guide](https://github.com/m3trik/tentacle/blob/main/docs/tools/scene_exporter.md): what sets it apart, at a glance. This page is the complete reference.

## The panel

![The panel set up for a target: a versioned file name, FBX + GLB, the target's texture layout, the checks, a preset saved](images/scene_exporter_setup.gif)
*The panel set up for a target: the file name typed with its version token,
Format set to FBX + GLB, Texture Template set to Unity URP Lit (its Output row
and Animation Output both at Export Copies: the scene untouched), the
Validation Checks list, and the whole setup saved as a preset.*

From the top:

- **Output Directory**: where the file goes. Its option box sets or opens the
  folder and lists the last ten.
- **Output Filename**: the file's name, with tokens (see [The file
  name](#the-file-name)). Its option box names the export after an existing
  file (the folder follows that file), clears the field, and lists the last
  ten names.
- **Preset** and **Settings**: the whole panel under a name (see
  [Presets](#presets)), and what is written and from what (below).
- **Tasks** and **Validation Checks**: what runs before the write, each list
  grouped under titles (see [Tasks](#tasks) and [Checks](#checks)).
- **Export**, and **Override Checks** under it. Armed, Override Checks drops
  every check for the next export but one: the output folder must still be
  writable. A successful export disarms it, and it never comes back armed in a
  new session.
- **• • •**: the log. A node named in it is a link that shows the node in the
  Outliner; the run's last lines open its log file and the output folder.
- The footer: the run's progress bar. Hold Esc over the panel to cancel before
  the file is written. It ends on *Export complete*, *Export canceled* or
  *Export aborted — see the log*.

A row that cannot apply to what is chosen is hidden, and keeps its value:
Texture Output shows once Optimize Textures or a Texture Template is set, LOD
Output only for Generate Missing, the GLB-only rows for a GLB format, and FBX
Preset, Bake Range and Verify The Written File hide for USD.

### Settings

| Section | Row | Default | What it sets |
|:---|:---|:---|:---|
| Output | FBX Preset | None | Maya's FBX export preset for the write, its tooltip listing what it decides; the option box opens the preset folder or edits the preset. None resets the FBX plug-in to its factory options, then pins what a deliverable needs (embedded media; a GLB's tangents) |
| | Format | FBX | FBX, GLB, FBX + GLB, or USD |
| | Auto Set Workspace | on | Points the project and the working directory at the scene's own for the write, so the FBX plug-in finds its textures; both go back after |
| Scope | Scope | All Scene Objects | All Scene Objects, All Visible Objects (animated visibility counts as visible), or Selected Objects Only |
| | LODs | As Authored | As Authored, Most Detailed Only (LOD0 alone), or Generate Missing (a LOD group for each mesh that can take one) |
| | LOD Output | Export Copies (Scene Untouched) | Whether the groups Generate Missing makes stay in the scene |
| | Export Scene Data Node | on | Ships the `data_export` node, which carries the scene's records (see [What the file carries](#what-the-file-carries)). Off, the file holds no such node and no file only a record names (lightmaps, shadow maps, a GLB's sounds); what the format states itself stays (materials, takes, presence, an FBX's and a USD's sounds), so any importer builds the same scene. A USD has no takes, so its shots are then one timeline |
| Exclude | Groups | `temp` | Top-level groups to leave out: comma-separated name patterns, wildcards allowed; the option box's **Aa** matches case |
| | HDR Environment | on | Leaves the Arnold skydome out |
| | Rig Helpers | on | Drops the controls, IK handles and driver joints a bake has made redundant from the written file, whatever its format (never from the scene) |
| | Audio | off | Ships no sound: the audio record and the sound files stay out, and the FBX preset's Audio include is turned off. Off, the preset decides the FBX's own audio layer: a Time Editor clip, named by a path beside the file |

## The file name

The **Output Filename** field takes a pattern, and its tooltip lists every
token with its value now and the file the next export writes (*writes →*).

- Empty, or `*`, is the scene's own name. `*` stands for it anywhere else too:
  `WIP_*_export` wraps it; anything else is literal.
- `{scene}` the scene's name, `{folder}` the name of its folder, `{date}`
  (YYYY-MM-DD), `{time}` (HH-MM-SS), `{user}` (the computer's login).
- `{n}` is the next version: one past the highest this name already has in the
  output folder, counted among the files the Format writes. `{n:03d}` pads it
  to three digits, so `*_v{n:03d}` versions every export.
- Any token reshapes its own value with a regular expression,
  `{scene:PATTERN->REPLACEMENT}`: `{scene:_bar.*->}` drops `_bar` and
  everything after it. Leave the replacement empty to delete the match.
- The extension follows Format; one typed into the name is dropped.

## Tasks

Tasks change the scene so the file ships right. Most are staged for the write
and put back after it; the repairs are kept (see [How the scene is
protected](#how-the-scene-is-protected)). The two **Output** rows decide for
their group: *Export Copies (Scene Untouched)*, the default, puts the edits
back; *In Place* keeps them.

| Group | Row | Default | What it does | After the write |
|:---|:---|:---|:---|:---|
| Materials | Reassign Duplicate Materials | on | Merges materials verified identical (values, placement, texture content) onto one | Kept |
| | Convert To Relative Paths | on | Rewrites texture paths under `sourceimages` as project-relative; others are left as they are | Kept, unless Auto Set Workspace switched the project |
| | Resolve Invalid Texture Paths | on | Rebinds a broken texture path to the one file of that name under `sourceimages`; an ambiguous name is reported, not guessed | Kept |
| Textures | Texture Output | Export Copies (Scene Untouched) | Whether the texture rows' edits stay: Scene Files (In Place) keeps them | |
| | Texture Template | As Authored | Converts the materials to a workflow (PBR Metallic/Roughness, Unity URP Lit, Unity HDRP, Unreal Engine, glTF 2.0, Godot, PBR Specular/Glossiness) and checks the result | Per Texture Output |
| | Optimize Textures | OFF | Optimizes each map for its type: Optimize, Optimize + Max 512 to 8192, or Optimize + Template Budget | Per Texture Output |
| | Texture File Type | Original | The container every shipped texture is written in: PNG, JPG, … HDR, KTX2, or KTX2 + PNG/JPEG | |
| | Secondary Map Size | Same As Other Maps | A GLB's lower size ceiling for its packed secondary maps | |
| | KTX2 RDO | OFF | A GLB's KTX2 rate-distortion strength | |
| Animation | Animation Output | Export Copies (Scene Untouched) | Whether the key edits below stay: Scene Keys (In Place) keeps them | |
| | Flatten Sheared Chains | on | Re-anchors joints a sheared parent would distort in the file | Put back |
| | Smart Bake | on | Bakes constraints, IK, driven keys and the like to plain keys on an override layer | Per Animation Output |
| | Optimize Keys | Static + Flat Keys | OFF, Static Curves Only, Static + Flat Keys, + Simplify (lossy), or Reduce To Extremes | Per Animation Output |
| | GLB Key Tolerance | Within 1e-4 (0.1 mm) | How closely a GLB's baked keys follow the curves, with Optimize Keys on | |
| | Tie All Keyframes | on | Bookend keys at the first and last frame | Per Animation Output |
| | Snap Keys To Frame | on | Rounds key times to whole frames | Per Animation Output |
| | Bake Range | Auto (Shots → Keyframes) | The frames the FBX bakes: OFF, Auto (the shots' span, else the keys'), Keyframe Extent, or Scene Animation Range, always widened to cover every take | Put back |
| Hierarchy | Fix Mangled Names | on | Cleans `__uninst_tmp`, `__RZTMP`, `FBXASC###` and runs of underscores, and names each shape after its transform | Kept |
| | Fix Orig Shapes | on | Puts a deformer's hidden orig shape behind the real one, so the file ships the deformed mesh | Kept |

Each fix arms a check of its own that runs after it, so a duplicate material,
a mangled name, a sheared joint, an untied or a fractional key it left behind
fails the export. Every FBX run also splits the shots into takes, with no row
for it (see [What the file carries](#what-the-file-carries)).

## Checks

![An export stopped by a check: the dialog and the log name the shape; fixed, every check passes and the FBX and GLB are written](images/scene_exporter_checks.gif)
*The Validation Checks list, then an export with one screw left on Maya's
default material: the run stops at Check For Default Materials and asks,
naming the shape; Cancel writes nothing, and the log names it too. With the
screw's material assigned, the same press passes every check and writes the
FBX and the GLB.*

| Group | Row | Default | Fails the export when |
|:---|:---|:---|:---|
| General | Check For Referenced Objects | on | The scene holds file references |
| Hierarchy & Naming | Duplicate Names | Locators | Two nodes in the set share a short name: OFF, Locators, Locators & Joints, Connected & Animated, or All Export Objects, each step including the one before |
| | Check Root Default Transforms | on | A root group is not at identity |
| | Hierarchy vs Previous | OFF | The hierarchy changed since the previous export: Strict, or New Nodes Pass (a new node passes and is listed) |
| Geometry | Check For Hidden Geometry | on | Geometry in the set is hidden by its own visibility or a display layer (animated visibility is content, and passes) |
| | Check For Overlapping Duplicates | on | Two meshes occupy the same space |
| | Max Depth Below Floor | 0.5 | Geometry reaches deeper than this below Y=0, in scene units (0 is OFF) |
| Materials & Paths | Check For Default Materials | on | A mesh is on Maya's fallback shader (lambert1) or on none |
| | Max Path Length | this system's limit | The destination or a texture path is longer than this (0 is OFF) |
| | Check For Valid Paths | on | A texture, a lightmap or a reference does not resolve on disk |
| | Max Size (MB) | 16 | A texture is larger than this on disk (0 is OFF) |
| Animation | Framerate | OFF | The scene's frame rate is not the one chosen |
| Deliverable (after the write) | Verify The Written File | off | Opens the file that shipped and checks its bytes: a truncated file, a dropped take, a take keyed short of its window. It reports, and never unwrites the file |

Tasks and checks run as one ordered pipeline: each check runs as soon as the
tasks it reads have run, so a failure stops the run before the later tasks
touch the scene. A failed check asks, in a dialog naming the failure and the
checks still to run:

- **Override All**: write the file, and let every later check through (their
  failures are still logged).
- **Override**: carry on past this check; the next one that fails asks again.
- **Cancel**, also Enter and Esc: stop before anything is written. The log
  names what the run kept (the repairs that had already run).

The banner of an export that went past a failure lists what was overridden. A
run with nobody to ask (a script, a batch) stops on a failed check.

## Export

![The passing run's log: what it changed for the file alone, and put back](images/scene_exporter_export.gif)
*The passing run's log, read for what it did for the file alone: the tools'
metallic and roughness maps packed into one for Unity URP Lit, in staged
copies; the gasket's constraint baked to keys on a layer of its own; eight
takes named for the shots; the FBX, and the GLB converted from it. Then the
lines that say what was put back: the scene's constraint, maps and keys are as
they were.*

A run, in order:

1. The output path is resolved and the FBX preset loaded (or the plug-in
   reset).
2. The tasks and checks run.
3. The scope is selected and written. An FBX is written to a local folder
   first, so a synced output folder never holds a half-finished file.
4. The rig helpers are dropped and every take the shots do not declare is
   removed; for a GLB format, the GLB is converted from that FBX.
5. The finished files are moved into the output folder, a record of what
   shipped is kept in your user settings (never beside the file), and Verify
   The Written File runs if it is on.

The log ends with the **EXPORT SUCCESSFUL** banner: the path, the time, the
tasks run, the checks passed and any overridden. Every run's full detail is
appended to the scene's own log file in your user cache, linked on the run's
last line; a run that ships a GLB adds a link that opens it in the WebXR
preview.

## What the file carries

- **One take per take the shots declare.** A shot is one take named after it;
  a shot the sheet splits into takes ships each under its own name. The
  example's FBX, read back: `A01_1`, `A01_2`, `B01_1` to `B01_5`, `B02`, each
  over its own frames. Maya's whole-timeline `Take 001` is removed. A scene with no shots
  ships one take fitted to its keys. Unity imports each take as a named
  animation clip: [Shot data in the FBX → Unity](shot_export_unity.md).
- **The scene's records**, on the `data_export` node: each a JSON user property
  in the FBX, the same JSON text in a GLB's node `extras`. The example ships
  `animation` (each shot's clip, description and metadata), `materials`,
  `render_effects` (its fades and highlight) and `handoff`; a scene with
  sounds, lightmaps, shadow planes, LOD groups or an
  articulated rig ships those records too. The narration a sheet's Build keyed
  stays out: it plays from the sheet's own files, and the note's `left_out`
  names each line. The format is pythontk's
  [The data a deliverable carries](https://github.com/m3trik/pythontk/blob/main/pythontk/core_utils/engines/scene_export/DELIVERABLE_FORMAT.md),
  and [Scene data nodes](data_nodes.md) says where each record comes from.
- **Each material's own maps.** A delivered file knows a map by its file name,
  so where two folders hold different maps of one name, the second ships as a
  copy named after its folder (`worn_rock_Normal.png`), or numbered where no
  folder tells them apart; the log names each, and your files and paths stay as
  they are. Tiled (UDIM) sets keep their names.
- **The files the records name**: the FBX embeds the sounds its audio cues
  play, each on an audio layer of its take where the cue plays, and the maps its lightmap and shadow records name, under the names the
  records give them. A sound whose file is not found is named in the log and
  left out.
- **GLB** is converted from the same FBX, so it carries the same takes, one
  animation each, the same cameras and the same lights, in glTF's own units (lux and candela); a light with a surface (an area light), which glTF cannot state, is named in the log. An export that wants no lights exports none (the FBX preset's Lights). In the FBX each light is then set from its statement (`FbxUtils.state_lights`), since Maya's FBX writer states a light's intensity alone: its exposure and color temperature reach the file, and a light whose intensity or color is keyed keeps the writer's numbers and is named in the log. **USD** is written by Maya's USD exporter: the FBX preset,
  the take split and the rig-helper pass do not apply to it, and the log says
  so. A rigid prop's joints are written as the hierarchy they are, its parts
  under them, as the FBX has them; a skinned mesh keeps its skeleton, with
  what hangs on a joint beside it.

## How the scene is protected

- Undo is off for the run: the run reverses its own edits, so your next
  Ctrl+Z is still your own. The viewport stops redrawing, and the selection is
  put back.
- Everything staged for the write is put back, last first, however the run
  ends (written, canceled, stopped by a check, or failed): the unit, the
  workspace, the flattened joints, the takes and bake range, and, while their
  Output row is at Export Copies, the bake, the texture and key edits and the
  LOD groups Generate Missing made.
- Kept, as a finished export keeps them: the repairs (Reassign Duplicate
  Materials, Resolve Invalid Texture Paths, Fix Mangled Names, Fix Orig
  Shapes, Convert To Relative Paths as noted) and whatever an Output row sets
  In Place. A stopped run names what it kept; to undo it, revert to the saved
  file.
- The records an export publishes stay on the scene's `data_export` node
  (made on the first export when the scene has none), so the next export and
  the other tools read them.

## Presets

A preset is the whole panel under a name: every Settings, Tasks and Checks
row, and the FBX preset's own options with it, so a preset copied to another
machine brings its FBX preset along. The output folder and file name are never
part of one: they belong to each export.

- **Save** (the disk icon beside the Preset list): type a name, press Enter. The
  same name overwrites.
- Pick a preset from the list to load it. **Refresh** reloads the active one,
  dropping your edits, and an asterisk marks a preset you have changed since.
- **The menu button**: Rename, Open Folder, Delete.

Presets are kept per user and per application (`mayatk/scene_exporter` under
the user config folder, `%LOCALAPPDATA%\uitk` by default); Maya ships none.
Picking a preset saved before a row was retired says what changed. To write
one by hand, or have one written for you, see
[the export template rules](../mayatk/env_utils/scene_exporter/TEMPLATE_RULES.md).

## Maya and Blender

| | Maya | Blender |
|:---|:---|:---|
| FBX Preset | Maya's FBX export presets | JSON option presets; ships `default` and `game_asset` |
| Rows only Maya has | Auto Set Workspace, Flatten Sheared Chains, Fix Mangled Names, Fix Orig Shapes (none has a Blender counterpart), Check For Default Materials (not yet in Blender), Verify The Written File | |
| Units | No row: the delivery is the same size in any working unit, and the FBX's own unit is the FBX preset's | The unit the export runs in: the FBX scales by it, the USD states it |
| Hierarchy vs Previous | Available | Shown, not yet available |
| HDR Environment under All Visible Objects | Hidden (the visible set never holds the skydome) | Shown (it also drops a visible dome mesh) |
| Presets folder | `mayatk/scene_exporter` | `blendertk/scene_exporter` |

## Calling it from code

The panel's button is one call. `perform_export` returns True when the file
was written; `tasks` is exact, so a row it leaves out is off. The panel's
defaults come from its own tables:

```python
import mayatk as mtk

exporter = mtk.SceneExporter(log_level="INFO")
config = exporter.run_config_from_values(exporter.panel_defaults())
config["tasks"]["output_format"] = "fbx"  # or "glb", "fbx_glb", "usd"
written = exporter.perform_export(
    export_dir="D:/deliveries",
    objects=lambda: mtk.SceneExporter.objects_to_export(config["export_mode"]),
    output_name="*_v{n:03d}",
    export_visible=config["export_visible"],
    tasks=config["tasks"],
)
```

With nobody to ask, a failed check stops the run. Pass
`decide_check_failure=handler` to the constructor to answer instead:
`handler(check, messages, remaining)` returns `ptk.TaskFactory.CHECK_OVERRIDE`,
`CHECK_OVERRIDE_ALL` or `CHECK_ABORT`. `progress_callback(current, total,
message)` follows the run; returning False stops it before the write.
