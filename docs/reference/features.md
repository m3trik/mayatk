# mayatk and blendertk features

Every feature of both packages, by package, as the front pages' tables list them. blendertk mirrors mayatk by name, so one row serves both; Hosts says where a feature lives in one only.

**Nav**: [← mayatk](../README.md) · [User guide](../USER_GUIDE.md) · [blendertk](https://github.com/m3trik/blendertk/blob/main/docs/README.md) · [blendertk's user guide](https://github.com/m3trik/blendertk/blob/main/docs/USER_GUIDE.md) · [Structure map](https://github.com/m3trik/blendertk/blob/main/docs/design/structure.md)

A tool's name links to its guide; each guide covers both hosts. Signatures are read live: `api_describe`, or `help()`.

## anim_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Shot Sequencer](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_sequencer.md) | both | Edits shots on one timeline: define, slide, resize, split, merge, pad and respace them, each object's keys rippling with its shot and the gaps held; each edit is one undo step, written back to the scene |
| [Shot Manifest](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_manifest.md) | both | Builds the scene's shots from a procedure's build sheet (a CSV or a Google Sheets link), one per step with its objects, fades and highlights keyed; Build brings them back in line without touching an animator's keys |
| [Shot store and detection](https://github.com/m3trik/tentacle/blob/main/docs/tools/shots.md) | both | The one shot model the sequencer, the manifest and the exporter read, kept in the scene and out of every export; shots found from the animation or from selected keys |
| [Smart Bake](https://github.com/m3trik/tentacle/blob/main/docs/tools/smart_bake.md) | both | Finds what drives each channel (constraints, driven keys, expressions, IK, motion paths; in Blender drivers and driven shape keys too) and bakes only that, over the drivers' own range; Restore takes it back, after a reopen too |
| World-fit bake | Maya | Reparents nodes and keys the transforms that reproduce their sampled world matrices, so a sheared chain exports as plain translate, rotate and scale |
| [Key Stash](https://github.com/m3trik/tentacle/blob/main/docs/tools/key_stash.md) | both | Parks selected keys as named clips outside the working animation, to preview, retrieve or drop later; a stashed clip never reaches an export and survives a reopen |
| [Blendshape Animator](https://github.com/m3trik/tentacle/blob/main/docs/tools/blendshape_animator.md) | both | A morph between two meshes with in-between shapes for custom curve control, edited and finalized for export; Blender rebuilds Maya's in-between interpolation with corrective shape keys |
| Playblast | both | Captures the viewport once and encodes every movie and image sequence from that capture, with the scene's sound; Maya adds native movies and an Arnold render |
| Key scaling | both | Retimes keys uniformly or by speed around one pivot, per object or per group of overlapping motion, split at holds, one undo step |
| Key staggering | both | Offsets each object's animation in sequence or at intervals: a gap, an overlap, a share of the duration, reversed |
| Motion segments | both | Splits each object's keys into runs separated by holds and groups the overlapping runs: the engine behind scaling, staggering and the sequencer's tracks |
| Key cleanup | both | Deletes static curves and redundant flat keys, snaps fractional keys, reduces a per-frame bake to its extremes with refit tangents, unflips rotations |
| Key retiming | both | Moves keys to a frame, opens or closes space, aligns several objects' selected keys on one start, inverts motion |
| Key editing | both | Sets, inserts (the curve unchanged), deletes, selects and offsets keys, adds or strips in-betweens, reads the Graph Editor's selection |
| Tangents and stepped keys | both | Sets key interpolation; Maya reads and restores a key's tangents, Blender steps the last key in a window |
| Bookend keys | both | Keys every animated channel at the playback range's ends so it holds there, and later removes exactly those keys |
| Visibility keys | both | Keys objects visible or hidden at the start or end of their animation (stepped, viewport and render, in Blender) |
| Copy, paste and transfer keys | both | Copies keys or values and pastes them as keys, relative or absolute, or transfers every key from one object to the rest |
| Preview layer | both | Auditions foreign curves or actions through a throwaway layer (an NLA hold in Blender), the object's own animation untouched |
| Key and curve queries | both | The curves that drive objects, key times and ranges, the authored scene range, a driver traced back to the animation that moves it |
| Playhead and range | both | Reads and sets the current frame, fits the playback range to the keys, parses time specs for the key tools |
| Bake to keys | both | Bakes chosen objects' animation to plain keys; Blender also bakes driven shape-key weights |
| Motion check | both | Reads how objects move before a change (`AnimUtils.get_motion_check`) and says after it whether they still do (`AnimUtils.compare_motion`): each object that strays, how far, at which frame, and the key that does it; attributes and the curves themselves on request |
| Curve snapshot | Maya | Stashes the curves driving some objects before a destructive edit and puts them back exactly, names and connections included |
| Animation layers | Maya | Creates, lists and deletes override or additive layers |
| Animation report, hidden objects | Blender | A per-object animation summary as records, CSV or HTML; evaluating objects at any frame though keyed visibility hides them |

## audio_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Audio Clips](https://github.com/m3trik/tentacle/blob/main/docs/tools/audio_clips.md) | both | Places audio files on the timeline as clips: add, rename, replace, key, trim and remove; Maya mixes the tracks into one composite WAV for its single Time Slider slot |
| Audio tracks | both | Maya: each track's keyed on and off events on the scene's data node, with waveforms and batched edits; Blender: sound strips in the Video Sequence Editor |
| Audio segments | both | The spans the Shot Sequencer and the Shot Manifest draw as an audio track |
| Audio compositor | Maya | Keeps Maya's audio nodes in step with the keyed track events, leaving audio nodes you made alone |

## cam_utils

| Feature | Hosts | What it does |
|---|---|---|
| Cameras and views | both | Creates cameras, lists them for a picker, looks through one, switches to a standard view; Maya also groups cameras and makes one from the view |
| Clip planes | both | Sets near and far clip from the scene, or widens them just enough that chosen objects can't clip |
| View snapshot | both | Saves and restores a camera's or viewport's framing, so a framing tool hands back the exact view |
| Viewport navigation | both | Maya-style tumble, dolly, track and roll drags (a modal operator in Blender), and the view aligned to a face |
| View capture | both | An image of the scene as a viewport shows it, with no window, the scene left as it was |
| Per-camera visibility | both | Objects seen by one camera only, or hidden from it; Blender has none, so the sets are kept per camera and re-applied when it changes |

## core_utils

| Feature | Hosts | What it does |
|---|---|---|
| Undo steps | both | A tool's many edits as one named undo step; in Blender, which has no undo groups, one consolidated step that lands even from a Qt panel |
| Live preview | both | A tool shows its result as options change, rolls it back on cancel and keeps it as one undo step on commit |
| [Scene audit](../USER_GUIDE.md#scene-audit) | both | Get Scene Info's game-readiness report: triangles (each instance counted), draw calls, material and texture cost, budgets and a Fix First list, readable by code too |
| Scene units | both | Lengths and angles between the scene's units and a deliverable's, converted by the kind of value read, so a meter export is right in any working unit |
| Auto instancer | both | Turns geometrically identical meshes into instances in one run, each keeping its name, parent and placement |
| Components and normals | both | Component conversion, edge hardness and creases, normal transfer (onto a skinned mesh without unbinding it), extrude, inset, bridge, collapse |
| Mesh cleanup | both | Finds or repairs N-gons, non-manifold geometry, doubles and degenerate faces, with a report |
| Scene repair | both | Fixes what blocks a save or a render: unknown plug-ins and nodes, OCIO settings, missing color spaces (Blender: color spaces) |
| Sheared axes | both | Finds and fixes transforms whose axes aren't perpendicular, measured from the world matrix, so inherited shear is caught |
| Event subscriptions | both | Scene, selection, time and attribute events in one place, cleaned up with their owner and silenced during a scene edit |
| Selection and modes | both | The selection and lead object, a missing target filled from the selection, component (Edit) mode entered and left |
| Restore after a block | both | Selection, current frame or option vars put back after a tool that moves them, without masking the tool's own error |
| Mesh rays | both | Rays cast at the meshes under given nodes, for probe placement and first poses |
| Object ordering | both | Objects sorted by name, hierarchy, axis, distance or volume |
| Undo for OpenMaya edits | Maya | OpenMaya edits (keys, points, DG modifiers) recorded as one ordinary undo step |
| Undo-silent scaffolding | Maya | Temporary work run without landing on the undo stack or flushing it |
| Rename-proof references | Maya | Nodes held across a namespace merge, an import or a clash rename |
| Plug-in loading | Maya | A plug-in loaded by name, without Maya's untrusted-plugin prompt |
| Selection export | Maya | The selection written with its history, channels, constraints, expressions and shaders, whatever an earlier export left those session-wide flags at (one write without history otherwise drops every later FBX's skins) |
| MASH bridge | Maya | A MASH network built on objects, an instancer baked to geometry |
| Maya API access, bounding box | Maya | MFnMesh sets, array conversion, command parameters, MEL globals, meshes matched by geometry; a plain bounding-box value |
| Blender context | Blender | A window or 3D-view context so operators run from a Qt slot, objects unhidden for an operator that refuses them, slot-aware curves, unused data purged |
| Package provisioning | Blender | Pip packages made importable in Blender's Python, installed in its per-version user folder |

## display_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Color ID](https://github.com/m3trik/tentacle/blob/main/docs/tools/color_id.md) | both | Color-codes objects across material, outliner, wireframe and vertex channels, selects by color within a tolerance, resets; one undo step each |
| [Exploded view](https://github.com/m3trik/tentacle/blob/main/docs/tools/exploded_view.md) | both | Pushes objects apart to see inside, each one's position stored on it so it returns exactly, after a reopen too |
| Visibility and isolation | both | Shows and hides objects and tests whether a node truly renders, its parents included; Maya adds new nodes to every isolated viewport, and tells which nodes and components one shows |
| X-ray, wireframe, template | both | Toggled on objects or on everything else, the first object deciding for the group |
| Smooth preview | both | The smooth-mesh preview level, or a Subdivision Surface modifier's in Blender |
| Overlays and shading | both | Component IDs, normals, soft edges, the default-material override, the UV checker and distortion, on every viewport |
| Axes, joints, viewport | both | Local axes; Maya also sets joint display scale and resets Viewport 2.0 |

## edit_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Linear](https://github.com/m3trik/tentacle/blob/main/docs/tools/duplicate_linear.md), [radial](https://github.com/m3trik/tentacle/blob/main/docs/tools/duplicate_radial.md) and [grid](https://github.com/m3trik/tentacle/blob/main/docs/tools/duplicate_grid.md) duplicates | both | Copies along a line with progression curves, around a pivot, or in a 3D grid spaced from the bounding box, previewed live |
| [Mirror](https://github.com/m3trik/tentacle/blob/main/docs/tools/mirror.md), [cut on axis](https://github.com/m3trik/tentacle/blob/main/docs/tools/cut_on_axis.md) | both | Mirrors across an axis, merged, separate or as a live instance; slices meshes along an axis, deleting a side and mirroring the rest; previewed live |
| [Bevel](https://github.com/m3trik/tentacle/blob/main/docs/tools/bevel.md), [bridge](https://github.com/m3trik/tentacle/blob/main/docs/tools/bridge.md) | both | Bevels edges and bridges loops with the host's own tools, previewed live |
| [Curtain](https://github.com/m3trik/tentacle/blob/main/docs/tools/curtain.md) | both | Drapes a pleated curtain from a rail (a curve, edges, locators or a generated rail), with a rig to adjust it |
| [Dynamic pipe](https://github.com/m3trik/tentacle/blob/main/docs/tools/dynamic_pipe.md) | both | A pipe that follows a chain of handles you move |
| Combine and separate | both | Joins meshes (per material too), splits loose parts, groups and ungroups keeping world transforms; skinned meshes stay skinned, and what cannot is named |
| Merge, weld and boolean | both | Merges vertices by tolerance or in pairs, drags one vertex onto another (a modal tool in Blender), detaches, booleans and wedges |
| Straighten topology | both | Takes the twist out of tubes and runs uneven edge lines straight on any mesh of quads, keeping its shape and bends; rounds near-circular loops and evens out their spacing on request |
| Shape check | both | Holds a changed mesh to its original (`Components.compare_shape`): how far it strays and where, faces turned over, parts lost, holes opened or filled |
| Surface check | both | Says whether a changed mesh still carries what its original did besides its shape (`Components.compare_surface`): normals, hard edges, vertex colors and the material of each face, how far off, on which faces and how much of the surface, after an edit, a reduction or a trip through a file |
| Trial | both | For whoever writes a tool: tries it over some fifty awkward scenes (instanced, locked, skinned, hidden, in meters) and names the conditions that break it (`Trial`) |
| Subdivision and reduction | both | Triangulates, quadrangulates, subdivides, turns smooth preview into polygons, decimates and dissolves planar faces |
| [Snap](https://github.com/m3trik/tentacle/blob/main/docs/tools/snap.md) | both | Vertices to the closest target vertex, onto a surface at an offset, or to the grid |
| Overlaps | both | Duplicate overlapping objects and coincident faces, checked against the animation so parked props aren't flagged |
| Selection | both | Select by type, angle, similarity, island or edge path, inverted or constrained; Blender remembers pick order, which it doesn't on its own |
| [Naming](https://github.com/m3trik/tentacle/blob/main/docs/tools/naming.md) | both | Finds, renames and suffixes objects with wildcards, case and character fixes, type and location suffixes |
| Primitives | both | Primitives by category, sized and placed from the selection |
| [LOD groups](https://github.com/m3trik/tentacle/blob/main/docs/tools/lod_groups.md) | both | Reads, groups, generates (each level to a percent or a triangle count, held to a max deviation, its broken parts left out), rebuilds, adds and removes levels, and conforms LODs to the `_LOD0`...`_LODn` names Unity reads; lists a scene's groups and sets their switch heights |
| Convert, delete, symmetry | both | The Convert menu's conversions, delete by what the selection is, modeling symmetry read and set |
| Hotkey macros | both | Viewport, edit, selection and animation toggles bound from a string spec |
| Curves on meshes | both | Maya: a curve from edges; Blender: a curve point hooked to an object |
| Rack builder | Maya | A 19-inch equipment rack (EIA-310) from a spec: bays, rails with mounting holes, the gear, the enclosure |

## env_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Scene Exporter](https://github.com/m3trik/tentacle/blob/main/docs/tools/scene_exporter.md) | both | Exports through tasks and checks: a failed check stops the run before a file is written, what a target needs is changed for the file only and put back, each target a preset |
| FBX, [shots in Unity](shot_export_unity.md) | both | FBX with presets, each shot a named take Unity imports as a clip, media embedded, the scene's records in its user properties; a mesh under a deformer no FBX states plays as blend shapes |
| GLB and USD | both | GLB (from the checked FBX in Maya, Blender's own writer in Blender) and USD, with the same verbs on both hosts |
| [DCC Bridge](https://github.com/m3trik/tentacle/blob/main/docs/tools/dcc_bridge.md) | both | Sends the selection to the other app, writes its native scene with no window, imports its scenes, and carries the rig (rebuilt where it can be), the lights and the scene's settings; Maya also imports glTF with no Blender |
| [WebXR preview](https://github.com/m3trik/pythontk/blob/main/docs/reference/webxr_preview.md) | both | The selection in a browser or headset tab that swaps on each push, built by the exporter's own GLB pipeline |
| Unity bridge | both | The exporter's checked delivery handed to a Unity project through the Unity Scripts app |
| [Hierarchy Sync](https://github.com/m3trik/tentacle/blob/main/docs/tools/hierarchy_sync.md) | both | Diffs a scene against a reference and repairs it: stubs, quarantine, renames, reparents, objects pulled in fresh; a repair or a pull is one undo step |
| Scene-data sidecar | both | Each export's record of what it shipped, kept in a per-user store and never beside the file: the baseline the next export's hierarchy check compares against, the same on both hosts |
| [Reference Manager](https://github.com/m3trik/tentacle/blob/main/docs/tools/reference_manager.md) | both | References (Maya) or linked libraries (Blender) behind one panel: add, remove, convert, import, and the workspace's scene files |
| [Workspaces](https://github.com/m3trik/tentacle/blob/main/docs/tools/workspaces.md) | both | Project folders that serve Maya and Blender alike: found, created, switched and templated, with a map of them all |
| Scene files and settings | both | Unsaved-work checks, open, save, import, recent files; a quick export as FBX, OBJ, GLB, USD or the app's own scene; units, frame rates and ranges as one record the bridges carry |
| Drive the app from outside | both | A fresh Maya or headless Blender launched, code run in it, and only what was launched closed |
| Operation host | both | `pythontk ops` operations run in a fresh mayapy or Blender, saving only what a finished run changed |
| Script console | both | A docked live mirror of the script output; in Blender a native dock that remembers its state |
| Export materials record | both | Every material an export ships, stated as the record its FBX carries |
| Autosave recovery, namespace sandbox | Maya | An autosave traced to its original scene and saved back; a file imported into a disposable namespace for analysis or swapping |
| Maya internals | Maya | Where a MEL proc or Python name lives, MEL globals, Maya's Qt widgets inspected and their state diffed |
| Blender scene files | Blender | Save As with a naming convention; a .blend renamed or trashed with its backup |

## light_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Lightmap Baker](https://github.com/m3trik/tentacle/blob/main/docs/tools/lightmap_baker.md) | both | Real lightmaps (Arnold in Maya, Cycles in Blender) on a second UV set, the material untouched; moving parts left out, only what changed re-baked, a reflection probe captured, each map wired for Unity and the web |
| Lightmap records | both | The markers and manifest a bake leaves, and the files they name repaired, renamed or relocated, each one undo step |
| [Light Rig](https://github.com/m3trik/tentacle/blob/main/docs/tools/light_rig.md) | both | Named light rigs saved, applied, swapped and restored, each light kept in UsdLux's terms so a rig lands as saved in any scene, in either app |
| Light statements | both | Lights read as host-neutral statements, and built from them |
| [HDR Manager](https://github.com/m3trik/tentacle/blob/main/docs/tools/hdr_manager.md) | both | The scene's HDR environment: map, intensity, exposure, rotation, backdrop, resolution |
| Lights from geometry | both | A real area light per light-fixture mesh, yours to edit; Maya re-fits placement and keeps your intensity and color |
| Light queries, light layers | Maya | Which lights actually contribute, Arnold's included; each light of a rig baked alone for look matching |
| Lightmap web export, world lighting | Blender | A bake shipped in Blender's own GLB, its maps embedded; the world's HDRI and ambient, ray visibility, light and emission strength in batch |

## mat_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Game Shader](https://github.com/m3trik/tentacle/blob/main/docs/tools/game_shader.md) | both | A PBR network built from a texture set by map type: StingrayPBS, Standard Surface or OpenPBR in Maya, Principled in Blender, per engine profile |
| [Emissive groups](https://github.com/m3trik/tentacle/blob/main/docs/tools/emissive_groups.md) | both | Keyable glow for a group of faces, which wear a copy of their material made for the group, the base untouched |
| [Render effects](https://github.com/m3trik/tentacle/blob/main/docs/tools/render_effects.md) | both | Keyable opacity and highlight per object, carried to the engines, the authored material never duplicated |
| [Material Converter](https://github.com/m3trik/tentacle/blob/main/docs/tools/mat_converter.md) | both | Scene materials converted to a target workflow (Unity, Unreal, glTF, ...): their maps packed or unpacked to its layout, each material rewired |
| [Texture Path Editor](https://github.com/m3trik/tentacle/blob/main/docs/tools/texture_path_editor.md) | both | Every texture with its path: relocate, respell, find and copy, rename, fix lightmap paths, each one undo step |
| Texture paths | both | Project-relative or absolute paths, staged textures, renamed files (followed by undo in Blender), color spaces set per map type |
| [Shader templates](https://github.com/m3trik/tentacle/blob/main/docs/tools/shader_templates.md) | both | A material's network saved as a named template and rebuilt |
| Materials and duplicates | both | Material queries and assignment, find by material, duplicates merged, unused ones deleted |
| Material reports | both | Each material's texture paths, sizes and formats, as text or HTML |
| Texture Baker | both | Each object's shaded surface baked to a texture (Arnold or Maya's own in Maya, Cycles in Blender) |
| Bake sets | both | The sets the bake tools read (bake source, excluded, isolated), saved with the file |
| Material manifest | both | A material-to-texture map for external tools, read by the same walk the export record uses |
| [Image to Plane](https://github.com/m3trik/tentacle/blob/main/docs/tools/image_to_plane.md) | both | One textured plane per image, sized to its pixel ratio |
| [Marmoset](https://github.com/m3trik/tentacle/blob/main/docs/tools/marmoset_bridge.md) and [Substance](https://github.com/m3trik/tentacle/blob/main/docs/tools/substance_bridge.md) bridges | both | The selection sent with a material manifest to a Toolbag or Painter template, send-to or round trip |
| Arnold preview | Maya | An Arnold network beside a game material, so it previews in Arnold while only the game material exports |
| Shader converter | Maya | A Blinn, Lambert or Phong retyped in place to an exportable PBR shader, textures and assignments kept |
| Material snapshot | Maya | A material captured before a destructive step and restored after it |
| Opacity and normal maps | Maya | Viewport opacity, StingrayPBS opacity graphs, bump turned into normal maps |

## node_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Scene data nodes](data_nodes.md) | both | Tool data kept in the scene: a private record no export carries, and a deliverable record that rides every export |
| [Channels](https://github.com/m3trik/tentacle/blob/main/docs/tools/channels.md) | both | The Channels panel's engine: shared attributes, connections, values, keys, locks and freezes |
| Instances | both | Finds, creates and breaks instances; an instanced shape edited without moving its siblings |
| Node queries | both | Types, parents, children, shapes, sets (collections in Blender), locks, a selection summary |
| Deformer-safe history | Maya | History deleted with every skin and blendShape kept as it was, and an error raised if a block would unbind one |
| Attributes, render nodes | Maya | Attributes created, set, connected, locked and preset; shaders and textures created with their placement and shading group |
| Maya node types on Empties | Blender | An Empty marked as the Maya locator or group it stands for |

## nurbs_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Image Tracer](https://github.com/m3trik/tentacle/blob/main/docs/tools/image_tracer.md) | both | A raster image traced into editable curves, then filled as a mesh or a plane with holes |
| [Curve to Tube](https://github.com/m3trik/tentacle/blob/main/docs/tools/curve_to_tube.md) | both | A circular profile swept along curves, NURBS or polygon, UV-seamed |
| Loft and revolve | both | A surface lofted between curves or loops, profiles revolved about an axis |
| Curve actions | both | The Curves panel's operations; Blender also straightens, bends, curls, rebuilds, extends, projects, cuts and fills |
| Curve measurement and placement | Maya | Lengths and arc lengths, closest CVs, a curve between two objects, objects duplicated along a curve |

## render_utils

| Feature | Hosts | What it does |
|---|---|---|
| Render control | both | Render engines, key settings with named presets, render cameras, a rendered frame; IPR in Maya |

## rig_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Articulated Rig](https://github.com/m3trik/tentacle/blob/main/docs/tools/articulated_rig.md) | both | A prop of rigid parts rigged from how they touch (hinge, swivel, ball, slide), each control keyed in its joint's angle, with an IK end control and a grab tool; edits keep the animation |
| [Tube rig](https://github.com/m3trik/tentacle/blob/main/docs/tools/tube_rig.md) | both | Hoses, cables, pistons and tails rigged by strategy, the rig recorded so it is found after a restart |
| [Shadow rig](https://github.com/m3trik/tentacle/blob/main/docs/tools/shadow_rig.md) | both | The target's projected shadow on a ground plane that follows a light, for Unity and WebXR |
| [Wheel](https://github.com/m3trik/tentacle/blob/main/docs/tools/wheel_rig.md), [telescope](https://github.com/m3trik/tentacle/blob/main/docs/tools/telescope_rig.md) rigs | both | Wheels that roll with their control's travel; segments that telescope between two handles |
| Rig transfer | both | A rig read into a host-neutral graph, rebuilt in the other app where it can be and checked against the source there, the rest baked; nothing that drives the scene is skipped |
| Controls, locators, space switches | both | Control shapes from presets, objects under zeroed locators, switch attributes driving constraints |
| Joints, bones and binding | both | Chains read and inverted, skins rebound keeping weights, Quick Rig or HumanIK (Maya) and Rigify (Blender) |
| Drivers and constraints | Blender | Bone constraints, Spline IK, tracking and child-of constraints and distance drivers, one call each |
| Skinning | Maya | Binding, weight files, copy and mirror, delta mush, and analytic weights along a curve that don't pinch on twist |
| Deformation check | both | Says whether a changed mesh still deforms as its original does (`compare_deform`, on `SkinUtils` in Maya and `RigUtils` in Blender): each vertex held wrong, how far off, and by which joint, without posing anything; frames or poses of your own show what is no weight |
| IK handles | Maya | IK handles and pole vectors, and which handles drive a joint |

## ui_utils

| Feature | Hosts | What it does |
|---|---|---|
| Marking-menu host | both | Starts tentacle's marking menu, its key bound through Blender's keymap or Maya's hotkeys; Maya warns when a shortcut collides |
| Native menus | both | Maya's and Blender's own menus inside the marking menu, Blender's rebuilt live from their own draw code |
| Editors and tools | both | Editors and tools opened by friendly name; Blender docks an editor as Maya docks its Time Slider |
| Cancel with Esc | both | Esc stops a long tool, with progress shown in the host |
| Calculator, icons, style | both | Math and frame conversions, the host's own node icons as Qt icons, one host's look on the other |
| Reveal and log links | both | Objects revealed in the Outliner; clickable links in a tool's report that open, preview, select or reveal |
| [Qt in Blender](https://github.com/m3trik/blendertk/blob/main/docs/USER_GUIDE.md#qt-in-blender) | Blender | A Qt binding installed, a QApplication started and pumped from Blender's loop, refused where a missing platform plug-in would crash Blender |
| Qt dock | Blender | A Qt widget hosted as the body of a real docked Blender area, on Windows |
| UI state | Blender | The editors and overlays you hid, kept hidden across files and sessions |
| Channel Box | Maya | Maya's Channel Box read, selected and hooked |

## uv_utils

| Feature | Hosts | What it does |
|---|---|---|
| [Texture Combine](https://github.com/m3trik/tentacle/blob/main/docs/tools/texture_combine.md) | both | Several materials into one atlas and one material, in place; the scene records what each picture was painted from, so a combine is undone at any time, or painted again into the same layout |
| Texture Transfer | both | Textures moved between UV layouts by texel remap: no rays, no bake |
| Unwrap and unfold | both | Auto-unwrap (hard surface or organic), unfold along seams, cylinder and tube unwraps, with what blocked reported |
| Packing | both | Shells packed into UDIM tiles without re-cutting, under one no-overlap check, as one undo step |
| [Shell layout](https://github.com/m3trik/tentacle/blob/main/docs/tools/shell_xform.md) | both | Orient, align, distribute, gather, randomize, straighten, move, rotate, scale and mirror shells; UDIM tiles and gutters |
| Stacking, pins and seams | both | Shells stacked (by similar shape too) and unstacked, pins set and weighted, seams cut and sewn, hard edges cut |
| Texel density | both | Read and set for a map size |
| Lightmap UVs and UV sets | both | A packed lightmap UV set at channel 1, one that can already be baked through kept as it is; UV sets reordered and cleaned |
| UV check | both | Says whether a layout is sound (`UvUtils.get_uv_check`): faces with no UVs, squeezed to nothing, outside the square or on one another; and whether a changed mesh still has its UVs (`UvUtils.compare_uvs`), each told by face |
| UV layout hand-off, transfer | both | UV layouts applied from another app, the layout exported as an image, UVs copied between meshes of different topology |
| [RizomUV bridge](https://github.com/m3trik/tentacle/blob/main/docs/tools/rizom_bridge.md) | both | Meshes sent to RizomUV or round-tripped headlessly (pack, unwrap, optimize), the UVs brought back |
| UV budget, UV snapshot | Maya | How many maps a set of surfaces needs at what texel density; the UV set backed up before a destructive step |

## xform_utils

| Feature | Hosts | What it does |
|---|---|---|
| Reversible freeze | both | Transforms frozen with the old channels stored, so they unfreeze later, through any number of cycles |
| Rest pose and moving parts | both | The scene posed at rest for a block; the transforms the animation actually moves |
| Pivots | both | Centered, reset, world-aligned, baked and transferred |
| Placement | both | Move, align, aim, match scale, drop to the grid, scale connected edges |
| Rotate order | both | Changed or read; Maya re-solves the keys to keep the animation and can pick the order from it |
| Snap and constraint settings | both | Move, scale and rotate increments; edge, surface and live constraints |
| Measurement | both | Distances, centers, bounding boxes, ordering by distance |
| Matrices | both | Matrix math in either app; Maya also builds matrix-node rigs |
| Pivot watcher | Maya | A live preview refreshed when the user drags the pivot |
