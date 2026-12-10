# Shots in the FBX, and in Unity

How a scene's shots reach a deliverable: one take per shot, and the `animation` record that names each take and
carries what a clip cannot hold. It rides the `data_export` carrier ([data nodes](data_nodes.md)) into every FBX
export.

## The record

| Record | Shape | Read by |
|---|---|---|
| `animation` | `{"version": 3, "shots": [{"clip", "description", "metadata"}, ...], "fps"}` | unitytk's Shots importer, the GLB build and the WebXR preview; each `clip` names a take the FBX writes, one Unity AnimationClip per take |

**One take per shot.** An export splits the timeline into one take per shot, named after it and spanning its range;
a shot holding takes (a sheet's Clip cells split one) ships each under its own name (`A01_1`, `A01_2`). No other take
ships: Maya's whole-timeline `Take 001` leaves a file with shots right after the write
(`FbxUtils.drop_undeclared_takes`). A scene with no shots ships Maya's one whole-timeline take, and its record states
the rate alone (`{"version": 3, "shots": [], "fps"}`); a write that carries no animation ships no record.

**The record holds what a clip cannot.**

- `clip` is the take's name and the join key from an entry to its imported clip. Each name comes from one
  resolution pass, so a take and its entry never disagree.
- `description` and `metadata` are left out when empty. The metadata is the Shot Manifest's alone: the keys its sheet
  writes (`ShotManifest.MANIFEST_METADATA` and the sheet's pass-through columns, handed over by each Build as the
  store's `shipped_metadata`), every value JSON (a value JSON cannot hold ships as its string, warned). The tools' own
  bookkeeping on a shot and its members stay in the scene's store.
- `fps` (required) is the scene's frame rate (the FBX's own time mode), for a format that holds none: a glTF's
  animations are in seconds. Unity reads the FBX's time mode; `ptk.ExportVerifier.check_animation_rate` holds the two
  equal.
- The record states no frames: the takes are the timing. At export the take list is the shot store's
  (`ShotStore.declared_takes`); after the write, the file's own (`ptk.FbxFile.take_windows`).
- A reader refuses an older version (version 1's frame ranges, version 2's index-bound GLB block) with its cure:
  re-export the file.

**Every take is an exact slice of the animation.** Maya's take split restricts each curve to a take's window, which
would leave a shot with no key inside it without a channel and stop a take at its last key. So `FbxUtils.apply_takes`
arms Resample All (`FbxUtils.RESAMPLE_ALL`) for the write, a GLB-only export's intermediate included: every animated
curve is keyed on every frame of the bake range, and each take carries every channel across its window. The Scene
Exporter's *Verify The Written File* fails a file whose takes are not exact slices
(`ptk.ExportVerifier.check_fbx_take_channels`), or that carries a take no shot names (`check_fbx_takes`).

**The shot name is the clip name, verbatim.** `ShotStore.NAME_PATTERN` (`[A-Za-z0-9_]+`, unique among the scene's
shots ignoring case, as Unity joins a shot to its take) is what every carrier keeps unchanged, so the store refuses
any other name (`ShotStore.name_error` gives the reason, shown by every shot-name field). A name an older scene holds
outside the rule is respelled on export, each `old -> new` logged. Descriptions are never refused or rewritten.

**Stale shots ship unless left out.** A shot is stale when every object it names is gone and nothing is keyed inside
its frames. An export ships it like any other (its take holds still) and names it in the log, with an **Open Shots**
link. **Leave Stale Shots Out of Exports** (the *Delete Shots* option box; the store's `drop_stale_shots`, saved with
the scene) leaves them out of the record, the takes and the bake range; clip names are resolved over every shot first,
so the ones that ship keep theirs. **Delete Shots** with its *Stale* scope (`ShotStore.remove_stale_shots`) drops
their records without touching a key. A shot that names no members is never stale: nothing tells it from a hold.

## In the GLB

A GLB is built from the FBX (`ptk.GlbPipeline`). The converter makes each take one glTF animation of the same name,
one per shot in timeline order, and the build carries the record verbatim to `data_export.animation`, its JSON at the
top of the node's `extras` (`MeshConvert.apply_glb_animations`); nothing is bound to a glTF index:

```json
{ "version": 3,
  "shots": [{ "clip": "SHOT_A", "description": "..." },
            { "clip": "SHOT_B", "metadata": { "section": "B" } }],
  "fps": 24.0 }
```

A shot plays the animation its `clip` names, and the clips in turn are the whole sequence. Keyed visibility, fades and
highlights are curves of the `render_effects` record, stated per take, so each plays in its clip. The WebXR preview
reads the record for its clip picker; `MeshConvert.verify_glb` reports the counts.

## In Maya

Every Scene Exporter run publishes the record and adds `data_export` to the export set; so does every hand-off (the
Unity bridge, the WebXR preview), since the record is derived and republished before each write. For any other FBX
export:

```python
from mayatk.anim_utils.shots._shots import ShotStore

ShotStore.active().publish_export_view()   # publish the record now
ShotStore.enable_auto_export()             # or: republish before every FBX export, and apply the takes
```

With the hook on, a File ▸ Export ships one take per shot: its after-export step drops `Take 001`.

**Shots and audio share the hook.** `ShotStore.enable_auto_export` and `AudioClips.enable_auto_export` opt their
records into one `FbxUtils` before-export hook (`FbxUtils.enable_export_producer`), reference-counted and
fault-isolated, run in the records' declared order (`audio` reads `animation`). Both ride the same `data_export`
node. The audio producer cuts each sound into cues per clip (`ptk.AudioUtils.clip_cues`): per shot take, in seconds
from the take's start, with its offset into the sound and its stop, so a sound across a cut stops there and the next
clip plays it on. A shotless scene's one take: Maya's writer declares the playback range whatever the take holds, and
Unity cuts its clip by that window, so after every FBX write the hook or an exporter sees, the take's window is
rewritten to the keys it holds (`ptk.FbxMedia.fit_take_windows`) and the cues are cut again over it. The scene's range
never moves. A write no scene event reaches (the Game Exporter's `FBXExport`) ships the playback range as its window.

## In Unity

unitytk reads the record with no code of yours: install the `com.m3trik.unitytk` package. Its Shots importer
(`ShotsImporter`, gated by the kernel's `Imports.IsDelivery`, the record read through the carrier feature's
`CarrierImport`) writes the entries onto the model root as a `ShotList` component (Add Component ▸ unitytk ▸ Shots)
at every import, joins each shot to every clip cut from its take, and warns when an entry names a clip the file does
not carry. A clip plays in seconds from its shot's start. Unity plays the audio cues from the clip that plays and
writes nothing into it, so the model importer's Events tab stays yours.

Read without unitytk, the record is an FBX user property on the `data_export` GameObject:

```csharp
using UnityEditor;
using UnityEngine;

class ShotRecordPostprocessor : AssetPostprocessor
{
    [System.Serializable] class ShotRec { public string clip, description; }
    [System.Serializable] class ShotMeta { public int version; public ShotRec[] shots; }

    void OnPostprocessGameObjectWithUserProperties(GameObject go, string[] names, object[] values)
    {
        for (int i = 0; i < names.Length; i++)
        {
            if (names[i] != "animation") continue;
            var meta = JsonUtility.FromJson<ShotMeta>((string)values[i]);
            foreach (var s in meta.shots)
                Debug.Log($"[shot] clip={s.clip}  desc={s.description}");
            // Join by take: every clip whose takeName == s.clip, ignoring case.
        }
    }
}
```

The `data_export` GameObject is a hidden, zero-scale carrier: remove it after reading if the scene should not hold it.

## Limits

- **Write binary FBX.** Unity's ASCII FBX reader drops the scene, or truncates the string, once a `data_export`
  property passes about 6 KB, and the `handoff` record alone is past that. The Scene Exporter writes binary whenever
  the carrier ships, even over an ASCII preset.
- **The carrier ships with the export set.** It is a hidden node, so only an export-all picks it up by itself; the
  Scene Exporter's default-on **Export Scene Data Node** task adds it in every mode. Off, the file holds its takes and
  no record. A File ▸ Export Selection ships it only when you select `data_export`.

## Links

- [Data nodes](data_nodes.md): the carriers, and every record's table.
- [Scene Exporter](https://github.com/m3trik/tentacle/blob/main/docs/tools/scene_exporter.md), which publishes the
  record and ships the carrier.
- [The deliverable format](https://github.com/m3trik/pythontk/blob/main/docs/reference/formats/deliverable_format.md#animation):
  the record's fields.
