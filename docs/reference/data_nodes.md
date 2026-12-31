# Scene data nodes (`DataNodes`)

Every piece of scene-wide metadata a tool keeps -- the shot store, a lightmap
manifest, the keyed render effects -- is a **scene record**: one JSON string,
declared once, stored on one of two carrier nodes. A **private** record stays
in the scene; a **deliverable** record rides every export.

| Part | Where | What it decides |
|---|---|---|
| **The declaration** | `ptk.SceneRecords` ([`scene_records.py`](https://github.com/m3trik/pythontk/blob/main/pythontk/core_utils/engines/scene_export/scene_records.py)) | a record's key, scope, version, kind, owner, readers and description -- once, for both DCCs, the GLB build and the Unity importers; a private record only its own tool reads is declared on that tool's class instead (`DataNodes.OWNERS`) |
| **The store** | `mtk.DataNodes` (this page) / `btk.DataNodes` ([Blender](https://github.com/m3trik/blendertk/blob/main/docs/reference/data_nodes.md)) | where a record's text lives -- strings only |
| **The producers** | `FbxUtils.PRODUCERS` (one row per deliverable per DCC) | how a deliverable is computed from the live scene -- returned, never written |

Encoding, the version envelope, tolerant decoding and clear-on-empty belong to
the record (`RecordSpec.load` / `save` / `make`), so the two DCC stores cannot
diverge on semantics. Nothing outside a record's declaration spells its key.

```python
import pythontk as ptk
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.node_utils.data_nodes import DataNodes

ptk.SceneRecords.LIGHTMAPS.load(DataNodes)             # payload dict, or None
ptk.SceneRecords.LIGHTMAPS.save(DataNodes, payload)    # falsy payload CLEARS
FbxUtils.publish_authored({ptk.SceneRecords.LIGHTMAPS: payload})  # + handoff
```

## The two nodes

```text
data_internal              network node, name locked            PRIVATE -- never exported
├─ <record key>            string attr: the record's JSON       one per private record
├─ audio_clip_<track_id>   enum attr "off:on", keyed            Audio Clips' authoring curves
└─ keepAlive               message attr <- time1.message        hidden from values() / dump()

data_export                transform, name + channels locked,   DELIVERABLE -- rides every export
│                          hidden in the Outliner
├─ data_exportShape        locator, zero scale (never drawn)
└─ <record key>            string attr: the record's JSON       one per deliverable record
```

- **A record is one string attribute named exactly for its key.** An
  *enveloped* record -- every deliverable, plus `lightmap_probe` and
  `lightmap_bake_state` -- is a JSON object whose `version` comes first; a
  *bare* one is its payload as-is (a mapping or a list), versioned by its
  declaration alone.
- **Clearing keeps the attribute, empty** (`""` reads as absent), and a clear
  never creates a node. `remove` deletes the attribute (what `migrate` does to
  an old key).
- **A reader reads one version.** `RecordSpec.load` ignores a newer version
  than it knows (warned); the deliverable readers (Unity, the GLB build)
  refuse any version but the declared one -- the file is re-exported.
- **The other attributes are not records**: `read` skips them; `values` and
  `dump` include them.

Both nodes are created on demand **outside the undo queue** (a tool's undo
would otherwise delete the carrier with every record written since).
`keepAlive` is a permanent input: Maya deletes a `network` node whose only
input's source goes, and every record with it. Names are locked, nodes are not; `ensure_export` heals a plain
`data_export` to the full protection set, so *Optimize Scene Size* never
deletes it. The scene's carrier is the root-level `data_export`: one under a
group is a grouped module's own, as a referenced module keeps its own
`NS:data_export`, and the store never adopts, writes over or deletes either --
a scene with only a module's makes its own at the root
(`ptk.SceneStoreBase.is_scene_carrier`). `get_export_nodes()` returns every
carrier, one an import left under a number (`data_export1`) included, and a file
states what all of them hold on one `data_export`, the scene's own entries first;
a module's carrier itself is in no file (`ptk.FbxMedia.state_records`).

## What each record holds

<!-- Generated from `ptk.SceneRecords.describe()` by
`m3trik/scripts/sync_scene_records.py`: edit the declaration, never these
tables. -->
*Version* `(bare)`: no envelope. *Kind*: every write produces every record
afresh; of an `authored` one, which its tool also publishes, what the scene has
stored stands where nothing states otherwise
([How records are written](#how-records-are-written)); a `transient` one exists
for one write and is cleared after it. *Reads*: the records its producer reads.
*Crosses*: what another scene's copy becomes beside this one's
([Crossing into another scene](#crossing-into-another-scene)). Every
deliverable's fields, in the FBX and the GLB:
[`deliverable_format.md`](https://github.com/m3trik/pythontk/blob/main/docs/reference/formats/deliverable_format.md).

<!-- scene-records:begin -->
**`data_export`** -- the deliverable records:

| Record | Version | Kind | Owner | Reads | Read by | GLB block | Holds |
|---|---|---|---|---|---|---|---|
| `materials` | 2 | derived, transient | Export | `lightmaps` | unity, glb | -- | every material as glTF 2.0 states it, literally: a glTF document of the file's materials, textures, images (by file name) and samplers -- metal and roughness packed into one image, KHR_texture_transform, KHR_materials_unlit and KHR_materials_emissive_strength |
| `animation` | 3 | derived | Shots | -- | unity, glb, verifier, usd | v3 | shot definitions -- per shot its clip name, the name of the file's take for it, and what a clip cannot hold: its description and its metadata -- and the scene's frame rate (a scene that animates and declares no shot states the rate alone); the clip name is the join key to the imported animation clip |
| `audio` | 3 | derived | Audio Clips | `animation` | unity, glb, usd | v3 | the scene's sounds cut into cues per clip: each the sound (the delivered audio file's name), when it starts and stops in seconds from the clip's start, and where in the sound it starts |
| `lightmaps` | 5 | authored | Lightmap Baker | -- | unity, glb | v5 | per-object baked-lightmap records: map file name, scaleOffset, and the object's scene hierarchy; and the bake's reflection probe, when it captured one -- its HDR's file name, capture point and projection box -- with the bake's lights drawn in, the image without them, and copies of it for groups of receivers |
| `shadows` | 5 | authored | Shadow Rig | -- | unity, glb | v5 | shadow planes: per plane its node name, the source and contact it follows, its horizon map, the projection model's constants and its fade's terms, and its projected silhouette (an extension) |
| `lods` | 2 | derived | LODs | -- | unity | -- | LOD groups: per group its node name, its level nodes (LOD0, the most detailed, first) and each level's switch height, a fraction of the screen's height, the last the cull |
| `articulation` | 3 | authored | Articulated Rig | -- | unity, glb | v3 | articulated rigs: per rig its joints (node name, parent joint, rest translate and rotation, the anchor frame its channels turn and slide in, rotate order, channels with limits and grab weights) and the parts a hand grabs, each with the joint it rides -- in meters |
| `render_effects` | 4 | derived | Render Effects | `animation` | unity, glb, verifier, usd | v4 | each animated render effect's curve per take -- a node's 'visibility', 'opacity' and 'highlight', a material's 'emission' and tint -- and the settings they scale: a highlight's color stops 'highlight_color' and 'highlight_color_dim', a material's emission color, strength, tint and named states |
| `rendering` | 1 | derived | Export | -- | glb, unity | v1 | the lighting the scene was approved under, by section: the reference viewer's recipe with the export's choices over it |
| `handoff` | 4 | derived | Export | -- | glb | -- | the note: what the file is, the approved scene part by part, each record it holds by name and size, and what was left out |

**`data_internal`** -- the private records:

| Record | Version | Owner | Crosses | Holds |
|---|---|---|---|---|
| `shot_store` | 1 (bare) | Shots | domain merge, hand-off | the shot store's full app state: its shots (id, name, start, end, objects, metadata, locked, description), the hidden and pinned objects, markers, locked gaps, the manifest's edits and the panel's settings |
| `key_stash` | 1 (bare) | Key Stash | domain merge | the clip manifest of parked keys: per clip its id, label, objects, parked curves, source shot and metadata |
| `smart_bake_sessions` | 2 (bare) | SmartBake | unites | LIFO stack of bake-session restore manifests, oldest first, each under its 'id': what the bake replaced, to put it back |
| `hierarchy_baseline` | 1 (bare) | Hierarchy check | keeps its own | the export hierarchy baseline (a HierarchyBaseline record): the exported node paths, their hash and count, and the scene file that recorded them |
| `emissive_registry` | 2 (bare) | Emissive Groups | unites, hand-off | what crosses a hand-off for the emissive groups: per group copy its group, base material, emission strength and emission keys (the held ones' frames), and its named states, tint and tint keys where it has them (the old tool's slot registry, version 1, is converted and removed) |
| `render_effects_bindings` | 1 (bare) | Render Effects | unites | legacy, Maya only: the bindings the retired viewport material mode left, per material channel its object and the authored values -- read to restore them, then cleared |
| `texture_combine` | 1 (bare) | Texture Combine | unites | texture combines by name: per mesh its original UVs and face materials, the source maps read, the settings and overrides |
| `light_rigs` | 1 (bare) | Light Rigs | unites | light rigs by group: the rig applied, its fingerprint, the plugs it overrides and the rig a swap replaced |
| `audio_file_map` | 1 (bare) | Audio Clips | unites | track id to audio file path |
| `lightmap_dirs` | 1 (bare) | Lightmap Baker | unites, hand-off | lightmap file name to the folder it was written to |
| `lightmap_writers` | 1 (bare) | Lightmap Baker | unites, hand-off | lightmap file name to the scene file that wrote it |
| `lightmap_probe` | 1 | Lightmap Baker | keeps its own | the reflection probe the lightmap bake captured: file name, capture point, projection box and unit_scale |
| `lightmap_bake_state` | 1 | Lightmap Baker | keeps its own | per object the state its lightmap was baked against (transform, bounds, geometry and UV fingerprints, material, atlas cell) and the lighting each bake saw (a BakeBaseline record) |
| `saved_from` | 1 (bare) | Scene records | keeps its own | the scene files this one was saved from under another name, as long as a record names them as the writer of a file |
| `held_records` | 1 (bare) | Scene conversion | keeps its own, hand-off | what another application's tools keep for this scene alone, by application and record key, each the text its own scene stored: read by nothing here, given back when the scene goes home |
<!-- scene-records:end -->

## What an export carries

### FBX

| In the file | What |
|---|---|
| the `data_export` node | each non-empty deliverable record as a string user property (its JSON). `handoff` is stamped last, from what the node then holds, so it describes the rest; `materials` exists for that write alone |
| each object a record points at | its id in this file (`data_export_id`, a string user property), which the record's entry holds beside the name (`ptk.RecordSpec.pointers`). New with every write and never in the scene; `data_export` holds the stamp they share. In a GLB it is a node's `extras`, in a USD the prim's `userProperties:` |
| each keyed render effect | a curve per take in the `render_effects` record (`ptk.SceneRecords.TRANSPORT`): a node's visibility, opacity and highlight, a material's emission and tint. Nothing is staged in the scene for it; a keyed visibility also rides as FBX's own `Visibility` curve |
| every take an importer would drop | a constant `Lcl Translation` curve on `data_export`, at its rest, over the take's window (`ptk.FbxMedia.hold_takes`): an importer makes no clip of a take that keys no transform, so a shot that only fades, glows or plays a sound would reach an engine as nothing |
| embedded media | every file a record names: material maps, lightmaps, the reflection probe and its highlight copies, shadow maps, each audio cue's sound file |

Never carried: `data_internal` (a `network` node never serializes into an
FBX, and a transform an import left under that name leaves the written file:
`ptk.FbxMedia.drop_private`). The Scene Exporter and hand-offs narrow the `export_scoped` records
(`materials`, `lightmaps`, `shadows`) to the nodes the write carries. The records
are composed for the file and put in it (`ptk.FbxMedia.state_records`, on the one
`data_export` it has or is given): no write creates, changes or removes a carrier
of the scene, so a run stopped at any point leaves the scene as it was.

**The finishing passes.** The Scene Exporter and the Unity bridge run
`FbxUtils.finish_deliverable` (`ptk.MeshConvert.finish_fbx_deliverable`) on
the written file: embed the media above, give an instance whose pivots differ
from its siblings' a mesh of its own, drop StingrayPBS's environment maps,
drop each baked object's `lightmapInfo` marker (its `lightmaps` entry states
it whole) and the carrier's empty channels, and restate `handoff`. A plain
**File ▸ Export** runs none of them: it ships the markers and the empty
channels, and embeds nothing a record names.

### GLB

A GLB is built from the FBX (`ptk.GlbPipeline`: the Scene Exporter's GLB
output, the WebXR preview). Each record rides the same `data_export` node it
rides in the FBX, its JSON text at the top of the node's `extras` (a stock
importer, Blender's, brings it in as a custom property), or is restated in
glTF's own terms; the converter's notes leave (`MeshConvert.strip_fbx_records`)
-- the file states each thing once:

| Record | In the GLB |
|---|---|
| `animation` | one animation per take, so per shot, named after it (the FBX's takes, converted as they stand), and `data_export.animation`: the record itself, verbatim -- every shot as it states it, whatever clips the file holds, joined to its animation by name, and the scene's `fps` |
| `materials` | the glTF materials themselves |
| `lightmaps` | `data_export.lightmaps`, the record itself, verbatim (its probe drawn with the bake's lights, as the FBX's), and each file it names -- each map, the probe, its highlight copies -- as the bufferView named by that file (`SceneRecords.GLB_MEDIA`); no material slot carries a map |
| `shadows` | `data_export.shadows`, the record itself, verbatim, and each file it names -- each plane's horizon map, its silhouette, the silhouette atlas -- as the bufferView named by that file (`SceneRecords.GLB_MEDIA`); nothing bound by index |
| `articulation` | `data_export.articulation`, the record itself, verbatim: each joint and part by the id its node carries |
| `render_effects` | `data_export.render_effects`, the record itself, and per clip from its curves: a STEP `scale` for presence (visibility, and opacity at 0), `KHR_animation_pointer` for opacity, highlight and a material's emission |
| `rendering` | `data_export.rendering`, the record itself, restated as the GLB's records use it (a lightmapped setting only where it holds lightmaps) |
| `handoff` | `asset.extras.handoff`, the note at the head of the file, in the GLB's addresses |
| `audio` | `data_export.audio`, the record itself, verbatim, and each sound its cues play as the bufferView named by its file (`SceneRecords.GLB_MEDIA`), the record's `media` digests restated from them |

### USD

The Scene Exporter's USD output is one `.usdz` package, its textures and
sounds inside. Each record is JSON text on the `data_export` prim, in the
attribute `userProperties:<key>` (the namespace hosts show as custom
properties), and the note is the root layer's `customLayerData.handoff`. What
USD states in its own terms is written so as well (a shot's frames are the
stage's time codes); the USD column of `deliverable_format.md` says what each
record carries there.

Nothing rides beside any file. The Scene Exporter keeps its own record of each
export -- the hierarchy it checks the next one against and a `data_export`
snapshot -- in a per-user store (`ptk.SceneDataSidecarBase`): the exporter's
history, never part of the deliverable.

### Getting the records into a file

A write composes the records and states them on a data node the file is given; the
scene's own is only read. Which files state them:

1. **Scene Exporter** (recommended; the Unity bridge runs it) -- the default-on
   *Export Scene Data Node* task publishes the records, in every export mode. A
   run whose records cannot be published stops, says why, and writes no file, as a
   hand-off does.
   Turned off, the finished file lets go of every carrier and of the files only
   a record names, and its note says so; what the records state in the format's
   own terms stays.
2. **A hand-off whose consumer reads the records** -- `MayaExportMixin`'s
   `include_data_export`: on for `WebXrPreview`, off by default; a send that holds
   the data node states them too. A send with animation is written at the first
   frame, as the Scene Exporter's file is, so the two state the same shadows; one
   without is written at the current frame.
3. **File ▸ Export All**, and an **Export Selection** that has `data_export` in it.
   One without it states no record, and a warning names the tools whose records the
   file lacks.

## How records are written

**A producer returns; a file is composed, a tool's publish is stored.** Each
`PRODUCERS` row names a classmethod that reads the scene and returns the record --
or `None`, and then a file states none (deleting the last shot must not leave its
takes riding into the next export): `animation` `ShotStore.produce_export_records`, `audio`
`AudioClips`, `render_effects` `RenderEffects`, `shadows` `ShadowRig`,
`articulation` `ArticulatedRig`, `lightmaps` `LightmapRecords`, `lods`
`LodUtils`, `materials` `MaterialRecords` (each
`export_record(ctx)`). `ptk.ExportSnapshot.assemble` orders them by `after`
and hands each the `ptk.ExportContext` -- the exporter's decisions as inputs
(`rendering`, `scope`), and, through
`ctx.record(spec, DataNodes)`, what the producers before it returned. A write
composes its records from them (`compose`), `handoff` last, and stores nothing; a
tool's own publish stores its record, and `handoff` again (`commit`).

**What is stored stands.** Every write runs every producer, whichever tool
writes. A delivery opened again holds its records and none of the marks its
tools left in the scene it came from, so an entry of `lightmaps`, `shadows` or
`articulation` that no producer states ships as stored while its node is
still the scene's: this scene's own first, then what a module's data node states
(a reference's `NS:data_export`, one an import left), each object once. A shadow
plane without its rig is stated as it was delivered, with its dials and its images
as they are now. An entry ships no more when:

- its tool takes it back (a revert, a rig removed: `publish_authored(...,
  taken_back={spec: nodes})`), which removes it from the scene;
- its node is deleted, or another node takes its name. The entry stays in the
  scene, so an undo that brings the node back brings its record; the tool's next
  publish drops it, in that publish's own undo step;
- the write leaves it out: an excluded record, one a producer refuses for that
  write (`ctx.withhold`), or one of a version that says something else (a scene's
  is read from `RecordSpec.stored` on; a file's in its own version alone).

A renamed node keeps its entry, which ships under the new name. The store knows
the nodes a record names by UUID from when it was stored, the scene opened or a
file was imported, and a save writes that into the records (an entry named as its
node is now; one whose node is gone marked `gone`, so a node made later under the
name is not taken for it). An entry an imported module keeps on its own data node
moves to the scene's own record when its node was renamed. A save drops nothing,
and opening a scene edits nothing. A scene saved in a session without mayatk has no
such note: opened again, an entry joins the node of its name, as in a scene that was
never opened here.

So a lightmap marker deleted by hand keeps its lightmap until the baker reverts
it.

| Path | Call | Refreshes |
|---|---|---|
| Scene Exporter | the *Export Scene Data Node* task: `FbxUtils.publish(ctx)` with the run's decisions, the row on or off (a headless run that names no such task publishes once before the write) | every record |
| Any FBX export | the export hook, there for each Export Scene, and for every other write once a tool that publishes is in use: authoring a shot, an audio track or an articulated rig, and the shadow preview, opt in (`FbxUtils.enable_export_producer`; `ShotStore` / `AudioClips.disable_auto_export()` opts out) | every record, for an FBX that holds the data node; a scene file or another format is written as the scene stands |
| Hand-off bridge | `FbxUtils.export_prepared(export_context(scope=...), stagers=...)` | every record |
| Authoring time | `FbxUtils.publish_authored({spec: payload})` from the tool | the tool's own records |

**Stagers** change the scene for a write and undo it after; they produce no
record. `FbxUtils.STAGERS` holds the known ones. A shadow preview
(`shadow_preview`) stands down for every write, whatever stagers a call names
(`FbxUtils.DISPLAY_STAGERS`), File > Export included once the tools' UI has
started: which planes wear one is read off the scene, so one saved with a
preview on ships its own material. One row has nothing to put back: an old
marker's folder (`lightmap_folder_hints`) moves to the scene's private record
once, a referenced file's marker left as it is. No stager touches an old shadow
rig: the keys of its fade ship as they are, beside the `shadows` record an
engine reads instead. A tool adds its own stager for the session with
`register_export_stager(name, prepare, finish)`. The Scene Exporter stages the
display and session stagers before it reads the scene and the others from its
publishing task (`FbxUtils.stage`, each finish a deferred restore), so its
export set, its checks and its tasks see what the write will; the write's
bracket stages again and finishes after -- so every `prepare` and `finish` is
idempotent, and every phase keeps the selection. A stager notes a thing before
it changes it: a finish a cancel stopped runs once more, for the rest.
A `publish` with no write around it (an imported module's records merged)
prepares the display and session stagers and finishes those it prepared.

**Old keys migrate once.** A renamed record names its earlier keys
(`RecordSpec.renamed_from`), and retired deliverables are listed in
`ptk.SceneRecords.RETIRED`; `DataNodes.migrate()` moves the one and removes the
other in every commit and when a scene opens (`kAfterOpen`: installed by
`MayaUiHandler`, or in mayapy and batch by the private carrier's first touch).
No reader reads an old key.

**Paths and writer stamps.** A `paths` record (`audio_file_map`,
`lightmap_dirs`, `lightmap_writers`, the Shadow Rig's `shadow_writers`, Texture
Combine's `texture_combine_writers`, the baseline's `scene`) spells each path
relative to the scene file's project (`DataNodes.project_root()`; absolute
only on another drive or while unsaved), re-spelled by every route that moves
it (a save elsewhere or a copy: `install_path_rebase`; a hand-off; a module
merge). A Save As copy carries every record verbatim, so a record that must
tell the copy from its source stamps its writer (`RecordSpec.stamps`,
`DataNodes.writer_stamp()`) and asks `DataNodes.written_here(stamp)`; a first
save stamps every `""` with the file it writes. A writer that is gone reads as
the scene renamed, except one a Save As left behind: the save notes that file in
`saved_from`, so archiving the old version gives the new one none of its files.

**Files written since the last save.** The same save hook, after the
re-spelling, commits `ptk.PendingFiles`: a tool that writes files the saved
scene reads (the [Lightmap Baker](https://github.com/m3trik/tentacle/blob/main/docs/tools/lightmap_baker.md))
writes them to a session folder, and the save of the open scene moves the ones
it still reads home -- a Save As whose source is still on disk without
writing over a file the source reads. An autosave or a `.ma` export is a copy
and commits nothing; an open or a new scene (`kAfterOpen` / `kAfterNew`) drops
them. A tool whose scene must read one path through every undo (the Shadow Rig)
writes a new file straight to its home and notes it (`PendingFiles.add_new`): until
a save, an autosave, an export or a hand-off may name it, a redraw writes over it. It
stays there when the scene is closed unsaved.

## Crossing into another scene

A record also declares what it becomes when another scene's copy arrives
beside this scene's (`RecordSpec.merge`, `portable`) -- one engine,
`ptk.RecordTransfer`, whatever the route:

| Route | Entry point | What happens |
|---|---|---|
| A referenced module is imported | Reference Manager *Unlink and Import* (`ReferenceManager.import_references(scene_data=...)`) | The module's carriers merge into this scene's (`DataNodes.merge_carriers`) or go (`discard_carriers`). The panel asks only when a merge would keep something (`merge_plan(...).is_empty`): **Yes** merges, **No** drops, **Cancel** leaves the reference linked. Names are respelled to where the import put each node. |
| A file is imported | Maya's own *File > Import*, `FbxUtils.import_scene` | The file's carrier stands beside this scene's under a number (`data_export1`), with the entries of the objects it brought; a write reads both. The FBX importer's default mode merges by name, so this scene's data nodes bear another name while the file comes in (`install_path_rebase`). `FBXImport` typed in MEL announces no import: there the file's records replace this scene's. |
| A `.blend` is brought in | the Blender bridge's scene import (`BlenderSceneImport`) | Into an empty scene its carriers are the scene's own. Into a filled one the entries of `data_export` join this scene's by the names their objects landed under (`merge_carriers`), and the private records land through the hand-off's rules, below. |
| A DCC hand-off | the Blender bridge's *Include Scene Data* (`INCLUDE_SCENE_DATA`) | Every `portable` record rides the sidecar -- the shot store under `shots`, the rest under `records` (`DataNodes.transfer_sections`) -- and lands through the same rules (`receive_sections`). |

The rules, by *Crosses*:

- **re-derived** (every deliverable): the next write states it afresh from the
  merged scene. Of `lightmaps`, `shadows` and `articulation`, the entries whose
  objects this scene's own copy says nothing of join it, respelled; a carrier left
  in place keeps its own, and a write reads both.
- **keeps its own**: it describes its own scene; the other copy is dropped.
- **unites**: entries combine by identity, this scene's winning a collision; a
  LIFO stack keeps this scene's newest on top.
- **domain merge**: a codec in `ptk.SceneRecords.CODECS` -- the shot store
  renumbers incoming shots (a clashing name arrives numbered), the key stash
  gives parked clips fresh ids and follows their shots.

Each crossing returns a `ptk.TransferContext` whose `notes` are logged:
nothing is renamed or dropped silently. What a record keeps **beside** itself
belongs to its DCC owner, a row in `DataNodes.OWNERS` (shot store, key stash,
SmartBake sessions, emissive registry) whose optional hooks the engine calls:
`transfer_out` / `transfer_in` (the emissive groups send each copy's group,
base material, strength and emission keys: an interchange file carries the
materials and their faces, never their tags or the material animation),
`merge_carrier` / `discard_carrier` (a discarded stash's parked curves are
deleted). The carrier's non-record attributes -- an audio track's keyed enum
-- move to this scene's carrier with their curves.

## Adding a record

1. **Declare it** in `ptk.SceneRecords`: key, scope, version, owner, a one-line
   description, `kind` (`derived` if computed from curves an artist edits
   between pushes), `after` and `consumers`. A private record only its own tool
   reads goes on the tool's class: a `RECORDS` tuple, and one `DataNodes.OWNERS`
   row per DCC naming the class (`SubstanceEngine`: the mesh last sent to
   Painter). It is kept up, merged and handed over the same.
2. **Deliverable?** Write a pure `export_record(cls, ctx)` -- read the scene,
   return `spec.make(payload)` or `None` -- add one `FbxUtils.PRODUCERS` row
   per DCC, and publish at authoring time with `FbxUtils.publish_authored`.
3. **Private?** `spec.load(DataNodes)` / `spec.save(DataNodes, payload)` is the
   whole API. Declare its crossing: `merge` (`UNION` / `CODEC` / `OWN`),
   `merge_key` for a list, `respell=False` for a payload naming no scene node,
   `portable=True` to ride a hand-off, `paths=True` for path values. State kept
   beside it? One `DataNodes.OWNERS` row per DCC.
4. **Read by Unity?** Add `"unity"` to `consumers`, then, in unitytk (its
   [feature guide](https://github.com/m3trik/unitytk/blob/main/docs/design/feature.md)):
   the record's key on its line in `Core/UnitytkRecords.cs`, naming the importer
   that reads it (`// channel → <Importer>`); the importer's gate is the kernel's
   one (`Imports.IsDelivery(assetPath)`), and past it the feature acts when its
   record is present. An FBX's record arrives as a user property on the
   `data_export` GameObject; a GLB's or a USDZ's is read from the file itself --
   see [unitytk's package README](https://github.com/m3trik/unitytk/blob/main/com.m3trik.unitytk/README.md).
5. Run `python m3trik/scripts/sync_scene_records.py`: these tables,
   `deliverable_format.md`, the generated JS and C# readers, and the gates
   (Unity's channels, the two DCCs' producer tables).

## The API

`api.describe` gives each signature.

| Member | Purpose |
|---|---|
| `ptk.SceneRecords.<RECORD>` | the declaration (`key`, `scope`, `version`, `kind`); `load`, `save`, `make`, `is_present`, `clear` |
| `FbxUtils.publish_authored` | commit records in hand (authoring time), `handoff` restamped; no stager runs |
| `FbxUtils.publish` | run every producer once and compose the records for the file a write makes, the scene only read (an authoring context stores them instead); returns the `ptk.ExportSnapshot` |
| `FbxUtils.export_context` | a context with this scene's provenance; decisions `rendering`, `scope` |
| `FbxUtils.export_prepared`, `stage` | the bracket: stage, publish, finish after the block; `stage` alone runs every `prepare` now |
| `FbxUtils.enable_export_producer`, `register_export_stager` | the session opt-ins |
| `FbxUtils.finish_deliverable` | the finishing passes on a written FBX |
| `DataNodes.read`, `write`, `remove`, `values` | the store contract (`ptk.SceneStoreBase`), per scope; an empty text clears and never creates |
| `DataNodes.dump`, `format_dump`, `dump_export_nodes` | what the two carriers hold, by carrier; every deliverable carrier, by node |
| `DataNodes.ensure_internal`, `ensure_export` | get or create each node (idempotent, healing) |
| `DataNodes.get_internal_node`, `get_export_node`, `get_export_nodes` | resolve a carrier (`create=False`: never create); the plural is for shipping |
| `DataNodes.transfer_sections`, `receive_sections` | the portable records as hand-off sections, and landing them |
| `DataNodes.carriers_in`, `merge_plan`, `merge_carriers`, `discard_carriers` | another scene's carriers: find them, preview a merge, merge or drop them |
| `DataNodes.project_root`, `rebase_paths`, `install_path_rebase`, `writer_stamp`, `written_here` | path spelling and writer stamps |
| `DataNodes.OWNERS` | record key to the DCC class keeping state beside it (its crossing hooks), or declaring it (`RECORDS`) |
| `DataNodes.records` | every record the scene keeps: the library's, then the ones its owners declare |

Older carriers heal on their own: pre-`DataNodes` audio carriers and the single-enum `audio_trigger` schema migrate
through `mayatk.audio_utils.migrate.Migrate.migrate_legacy_triggers`; a record stored as a `mirror_attr` proxy pair is healed
on its next write (a plain attribute replaces it), clear or remove (both dropped).

## Links

- [Shots to Unity](shot_export_unity.md): the clip-name join, the C# reader, and how the clips share a take with audio.
- [The deliverable format](https://github.com/m3trik/pythontk/blob/main/docs/reference/formats/deliverable_format.md): every
  deliverable record's fields, in each file.
- [blendertk's data nodes](https://github.com/m3trik/blendertk/blob/main/docs/reference/data_nodes.md): what differs
  in Blender.
