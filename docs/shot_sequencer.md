# Shot Sequencer

A timeline editor for per-shot animation. Shots sit on the ruler's shot lane,
each animated object is a track, and its keys show as clips, as rows of keys, or
as curves in a graph editor. Every edit is undoable (Ctrl+Z), and the scene
stays the source of truth: the sequencer reads it and writes back to it.

The same panel ships in Maya (`mayatk`) and Blender (`blendertk`); the few
differences are listed under [Maya and Blender](#maya-and-blender).

The panel's `?` holds the short form, and links the [Shot Sequencer guide](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_sequencer.md):
what sets it apart, at a glance. This page is the complete reference.

![The Shot Sequencer under the scene it edits](images/shot_sequencer.png)
*Five shots a [Shot Manifest](shot_manifest.md) built from a service sheet, on
one timeline: each object's keys a clip in its shot (the door and latch in A01,
the four screws coming out in turn in B01, the new filter seated in B02), and
each step's narration on a track of its own.*

[Watch the whole demo](images/shot_sequencer.mp4): the sections below each
embed their part of it, recorded from the real panel on a five-shot example.

**Contents:** [Getting started](#getting-started) · [Views](#views) ·
[Shots](#shots) · [Clips and keys](#clips-and-keys) · [Shot edges and
gaps](#shot-edges-and-gaps) · [Graph view](#graph-view) · [Ruler, tracks and
markers](#ruler-tracks-and-markers) · [Keyboard](#keyboard) · [Header
menu](#header-menu)

## Getting started

1. Click **+** beside the shot dropdown to create a shot (or build shots from a
   sheet in the Shot Manifest).
2. Pick a shot in the dropdown, or step with **◄ / ►**. The shot's objects
   load as tracks, the playback range follows it, and the timeline frames it.
3. Drag clips to retime animation; drag a shot's edges on the shot lane (the
   band under the ruler) to resize the shot.

![Five shots on one timeline, the ruler scrubbed, the scope cycled](images/shot_sequencer_overview.gif)
*Five shots a Shot Manifest built from a sheet: the ruler scrubbed while the
scene plays above, Scope set to Current, the arrow stepping to the next shot,
then Scope cycled on through Adjacent back to All.*

## Views

Two buttons beside the shot dropdown choose what is shown:

- **Scope** cycles **Current → Adjacent → All**: the shots on screen.
- **View** cycles **Standard → Compact → Graph**:
  - **Standard** — each object a clip; expand a track (double-click its header)
    for one row per animated attribute, its keys drawn as a small value curve.
  - **Compact** — narrower rows, keys as flat ticks, and a collapsed object's
    keys as ticks along its row's bottom edge.
  - **Graph** — the keys as curves in value space, edited as in Maya's Graph
    Editor (see [Graph view](#graph-view)).

The **Options** box across the top of the track list holds the active view's
own settings, grouped under titles (Standard and Compact: *Display* > *Show
Internal Holds* and *Mark Flat Spans*, which dashes the spans that hold one
value; Graph: see below).

![Two screws' tracks expanded into attribute rows: keys moved, scaled and stepped, the narration moved, Compact view](images/shot_sequencer_tracks.gif)
*In B01, SCREW_1 and SCREW_2 expanded into their opacity, rotateZ, translateZ
and visibility rows. A translateZ key dragged earlier; SCREW_2's rotateZ and
translateZ keys swept with a box and retimed as one with the Shift scale box;
the moved key's tangent handle pulled, bending its curve; a rotateZ key set to
Step from its right-click menu. Then the narration's clip dragged with its waveform, B01 growing to hold
it, and the same rows in Compact.*

## Shots

- **Dropdown** — select a shot. Right-click it for Edit Shot, Generate Next
  Shot, Delete Shot and Delete Shots (Stale / Empty / All). Double-click it to
  edit the name, start, end and description in place.
- **◄ / ►** — previous / next shot. **+** — append a new shot.
- **Shots / Markers** — the box before the dropdown switches it, and ◄ / ►,
  between the shots and the markers (picking a marker moves the playhead to
  it).
- **Shot lane** (the band under the ruler) — right-click a shot for Edit, New
  Shot (before / after), Split Here (or at the current time), Merge (previous /
  next), Move To (re-slot it among the shots), Add Frames, Trim Empty Space
  (leading / trailing) and Delete (the shot, its keys and its frames). The
  selected shot is tinted, with a rule along the top of the lane and ticks at
  its bounds.
- **Ctrl+Shift+Click** anywhere on the timeline switches to the shot under the
  cursor.

![The shot lane's menu: Split Here, Merge, Move To; a clip moved to another shot; a marker noted](images/shot_sequencer_shots.gif)
*B01 split at the pointer and merged back, FILTER's clip sent to the next shot
with Move to Shot, B02 re-slotted first with Move To, then a marker added with
M and its note typed in its menu.*

## Clips and keys

| Gesture | Effect |
|:---|:---|
| Drag a clip | Move its keys in time; later keys ripple |
| Drag a clip's edge | Scale its keys (several selected clips scale as one) |
| Shift+Drag | Cross shot bounds without moving them |
| Ctrl while dragging | Snap to whole frames |
| Shift with keys selected | A scale box: drag an end to retime; Alt scales about the playhead |
| Drag a key's handle | Reshape every selected key's tangent |
| Ctrl / Shift / Alt + handle drag | The grabbed key only / every selected key gets this exact tangent / break the tangent |
| Right-click | Lock / Unlock, Store Keys, Retrieve Stored Keys, Move or Copy to Shot; on a key: tangent types, Break / Unify, the key edits under Edit |

A drag that lands on a frame already carrying keys shows a guide; *Snap to
Keys* in the header menu also pulls the drag onto it.

![Clips dragged and scaled, alone and as a group](images/shot_sequencer_clips.gif)
*In A01, DOOR and LATCH expanded, each clip's curve riding with it. DOOR's clip
dragged past the end of A01: the shot grows and the later shots ripple; Ctrl+Z
puts it back. LATCH's edge dragged to scale its keys, then LATCH and DOOR picked
with Shift+click and scaled as one by an edge drag.*

## Shot edges and gaps

Dragging a shot's edge changes the shot; only Shift retimes its keys:

![A shot's edge dragged plain, with Ctrl and with Shift, then the band moved](images/shot_sequencer_ripple.gif)
*A01's end dragged later: the later shots move as far, with their keys and
narration. With Ctrl the bound moves alone; with Shift the keys of DOOR and
LATCH, open in their rows, squeeze into A01's new span and the later shots
follow. The ruler band moves A01 whole.*

| Gesture | Effect |
|:---|:---|
| Drag an edge | Move the bound; the neighboring shots move with their keys to keep the gaps |
| Ctrl+Drag | Move the bound and no key: the shot grows over the keys beyond it (a neighbor's bound gives way) or shrinks and leaves its keys |
| Shift+Drag | Retime: the shot's keys scale into the new span |
| Alt+Drag | Resize about the shot's center |
| Drag the ruler band | Move the shot with its keys |

A gap's edge belongs to the shot beyond it: drag it to slide that shot, Ctrl
moves that bound only, Shift retimes it. Drag a gap's body to slide the gap;
right-click it to lock it (or lock / unlock every gap). The caps before the
first shot and after the last are those shots' own bounds. *Show Gap
Overlays* in the timeline's menu hides or shows them.

Turn on *Shortcut Overlay* in the header menu to keep this legend in the
timeline's corner, with the group under the pointer lit.

## Graph view

The graph replaces the track rows with curves; the track list becomes a curve
outliner (object > attribute, with a filter). Shot lane, ruler, playhead and
markers stay.

![The Graph view on one shot](images/shot_sequencer_graph.png)
*The Graph view on shot A01: the door's rotateY, picked through the curve
outliner's filter and framed with A, as the door swings open above.*

| Gesture | Effect |
|:---|:---|
| Click / drag a box | Select keys (Shift toggles, Ctrl removes, Ctrl+Shift adds) |
| Click a curve | Select its keys (same modifiers) |
| Drag a key, or Middle-drag | Move in time and value |
| Shift+Drag | Move along the axis the drag starts on |
| Ctrl+Drag | Snap time to whole frames |
| Drag the selection frame's edge / corner | Scale time or value about the far edge / both (Alt: about the center) |
| Double-click a curve | Insert a key there |
| Drag a handle | Reshape the tangent (Alt breaks it; Shift gives every selected key this tangent) |
| Alt+Middle-drag | Pan (Alt+Shift: along one axis) |
| Alt+Right-drag | Zoom each axis (Shift: one) |
| Ctrl+Alt+Drag | Zoom to the box (right to left zooms out) |
| Wheel | Zoom (Ctrl: time only, Shift: value only) |
| A / F | Frame all / the selected keys (none selected: the shot) |
| I / Delete | Key the curves at the playhead / delete the selected keys |
| Ctrl+A | Select every key |

A drag shows its frame, value or scale factor beside the cursor; Escape cancels
it. Right-click for tangent types, Break / Unify, weighting (Maya), pre / post
infinity, Delete Keys, Key at Playhead, framing, and the key edits the track
rows offer (copy / paste, Euler Filter, ...).

The Graph view opens framed on the shot, as F frames it; A frames every key.
Its options (the Options box, or the right-click menu):

- *Display* — **Normalize** (each curve drawn in [-1, 1]), **Show Infinity**
  (the curves past their ends, dashed), **Dim Outside Range** (veil the time
  outside the shots in the scope), **Mark Flat Spans**.
- *Behavior* — **Auto Load Selected** (show the selected objects' curves; off
  pins the display), **Live Update** (show a drag in the scene as it happens,
  before the release commits it).

![Graph view: a shot's curves normalized, then a key moved with Live Update, the frame scaled, a key inserted, a tangent broken](images/shot_sequencer_graph.gif)
*B01's nineteen curves, the filter's and the four screws', then Normalize
draws each in [-1, 1] so every shape reads side by side. Back in A01, the
door's rotateY curve picked through the outliner's filter and framed with A;
with Live Update on, its last key dragged in time and value while the door
swings with it in the viewport; both keys scaled by the selection frame's edge;
a key inserted by double-click and its tangent broken with Alt.*

## Ruler, tracks and markers

- **Ruler** — click or drag to move the playhead, double-click to add a
  marker, wheel to zoom, middle-drag to pan. Double-click the playhead's
  frame badge to type the frame to go to.
- **Transport** — the footer's play controls: start / end of the playback
  range, previous / next key, step a frame, play backwards / forwards.
- **Tracks** — double-click a track header to expand its attribute rows.
  Right-click for Hide, Delete, Reveal in Outliner, Copy Names, the Attribute
  Spreadsheet (Maya) and Show Hidden.
- **Markers** — M, or double-click the ruler, adds one. Drag to move;
  right-click to edit the note, color or style.
- **Audio** — discovered from the scene's audio (see below); Move to Shot
  groups audio with the animation.
- Right-click the ruler, or the tracks clear of any shot, for the timeline's
  own menu (markers and display toggles).

## Keyboard

| Key | Action |
|:---|:---|
| ← / → | Previous / next key |
| Shift+← / → | Step one frame |
| Home / End | Start / end |
| F | Frame the shot (Graph: the selected keys, else the shot) |
| M | Add a marker |
| Ctrl+Z / Ctrl+Shift+Z | Undo / redo |
| Delete | Delete the selected keys, or the selected shot when nothing is selected |
| Ctrl+C / Ctrl+V | Copy the selected keys / paste them at the playhead |
| Escape | Cancel the drag in progress |
| Space (during a box selection) | Move the box instead of growing it |

Header menu > **Shortcuts…** lists and rebinds them.

## Header menu

- **Snap** — the frame interval clip edges snap to (0 = free).
- **Snap to Keys** — pull clip and key drags onto frames that carry keys.
- **Extend to Keys** + **Extend Distance** — grow the current shot to cover
  keys set outside it, within that many frames (never into a neighboring
  shot).
- **Shortcut Overlay** — Off, On, or On Modifier (while Ctrl, Shift or Alt is
  held).
- **Playback Range** — Off, Follows Scope, or Locked to Shot.
- **Track Order** — Visible (objects of the shots on screen) or Global (every
  object, so tracks never reorder between shots).
- **Select Members on Load**, **Frame on Shot Change**, **Playhead to Shot
  Start** — what changing shots also does.
- **Attribute Colors**, **Shortcuts…**, **Shots…** (shot generation, gap and
  editing settings).

Beside the menu, the header's refresh button rebuilds the sequencer from the
scene; collapse and hide fold the panel away.

## Maya and Blender

| | Maya | Blender |
|:---|:---|:---|
| Audio tracks | Maya audio nodes | Sequencer sound strips |
| Tangent types | Maya's (Auto, Spline, Clamped, Linear, Flat, Stepped, Plateau, ...) | Handle types and interpolation modes |
| Weighted tangents | Weighted / Non-Weighted in the graph menu | Always weighted (a handle carries its length) |

## Design rules

For anyone changing the gestures. Keep the legends (`TrackEditor.gestures`,
`GraphEditor.gestures`) and this page true together.

- **A shot's own edge never moves its keys**; only Shift retimes them, and a
  retime scales the content, never the member list. The modifier decides what
  else moves. Plain: the neighbors ripple rigidly, each with its keys and the
  gap after it (a bound change also carries what sits in its own trailing
  gap). Ctrl: nothing else moves; the bound pushes into the neighbor, whose
  facing bound gives way (keeping at least one frame), and an object moving in
  the frames that change hands changes shots with them.
- **A plain grow never claims the keys it passes over** (that is Ctrl's job);
  a plain shrink stops at the shot's content, and a slide stops where its
  content would enter the neighbor.
- **The caps are bounds, not gaps.** Before the first shot and after the last,
  a drag moves that shot's own bound and never slides the shot.
- **Modifiers**: Shift wins over Ctrl. A drag follows them to its release (a
  shot edge, a clip, a gap, a tangent handle alike), so a modifier pressed or
  let go mid-drag switches what the drag does, and the curve under the cursor
  is what commits. Alt stays the tangent break, never a selection toggle. An
  unbroken key's other side swings in the preview as the host will write it.
- **Extend to Keys is one global mode** (the header toggle and its distance,
  -1 for any), never a per-shot menu row or an unbounded button. It acts after
  the membership pass (a freshly keyed object is a member before its keys
  count), as its own undo step, and stays quiet when nothing is in reach. It is
  the one grow that keeps what it reaches: it ripples from the new bound.
  Operations that move content into a shot (Move To Shot) still extend that
  shot implicitly.
