# Shot Manifest

A procedure's build sheet, turned into shots. Point the Shot Manifest at the
sheet the steps are written in (a CSV file or a Google Sheets link) and it
builds one shot per step: named after the step, holding its objects, with the
fades and highlights the sheet asks for already keyed. It keeps checking from
then on: when the sheet changes or the scene moves on, **Assess** shows which
steps are missing an object, a key or a shot, and **Build** brings the scene
back in line without touching an animator's keys.

The same panel ships in Maya (`mayatk`) and Blender (`blendertk`) over one
engine, pythontk's `ShotManifest`. The [Shot Sequencer](shot_sequencer.md)
edits the shots it builds, and the [Scene Exporter](scene_exporter.md) carries
each shot to the engine as a [named animation clip](shot_export_unity.md).

![The Shot Manifest under the timeline it built](images/shot_manifest.png)
*A five-step filter service sheet, built: a shot per step on the Shot
Sequencer's timeline, each step's narration keyed at its start, and Assess
flagging the one object the sheet names that the scene does not have yet (B02's
gasket).*

[Watch the whole demo](images/shot_manifest.mp4): a five-step sheet loaded,
assessed and built, its behaviors set, the scene and the sheet moving on, Local
Edits and Export.

**Contents:** [Getting started](#getting-started) · [The sheet](#the-sheet) ·
[Behaviors](#behaviors) · [Assess](#assess) · [Build](#build) · [When the scene
moves on](#when-the-scene-moves-on) · [Local Edits](#local-edits) ·
[Export](#export) · [Without a sheet](#without-a-sheet) · [What it
owns](#what-it-owns)

## Getting started

1. Browse to the sheet in the field at the top (its option box lists the sheets
   read lately), or type its path or paste its web address and press Enter. The
   steps fill the table with their sections, descriptions, objects and
   behaviors. A sheet written in cells is read with the template it is written
   for, and what its own check finds wrong shows on its step at once, with the
   cell and the fix.
2. In the header menu, check each behavior's mode. A behavior the sheet asks
   for by its word (`highlight`, `hide`) starts at **Key**; one a sentence only
   implies starts **Off** until you choose.
3. Click **Assess**. Each row's icon shows its worst issue; hover the row for
   the list.
4. Click **Build**, enabled once Assess finds something a build would change.

The panel's `?` holds the short form and links the [Shot Manifest
guide](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_manifest.md),
what sets it apart at a glance. This page is the complete reference.

![A sheet's path entered, its steps filling the table](images/shot_manifest_load.gif)
*The sheet, then its path entered: five steps fill the table under their
sections, each step's Description the sentence its rows mean, each object's
behaviors chips.*

## The sheet

A sheet is written in the **Linear** or **Interactive** format: a row for each
step itself (its ID, name and narration), then a row for each thing that
happens in it, a word in Action (`highlight`, `show`, `hide`, `use` ...) and
the objects it is about in Target. Every cell holds one kind of thing, and
nothing is read from a sentence. The format is pythontk's [build
sheets](https://github.com/m3trik/pythontk/blob/main/docs/build_sheets.md)
guide; each template ships a starter to copy (`python -m pythontk ops apply
sheet.new out=<file.csv>`).

| Step | Step Name | Voice | Action | Target | With | Clip |
|:---|:---|:---|:---|:---|:---|:---|
| `B01` | Remove the filter | Remove the old filter with the wrench. | | | | |
| | | | `use` | `FILTER` | `WRENCH` | `B01_1` |
| | | | `hide` | `FILTER` | | |

The panel shows each row as the sentence its cells mean ("Selecting LATCH_UPPER
with KEY in hand plays A01_1"). It keys the three words it builds (`highlight`,
`show`, `hide`) and leaves every other word to the tool that builds it. A look
that names its take in Clip is keyed into that take. One that names none
belongs to its step: a Linear sheet, played straight through, has it keyed into
the step's shot; an Interactive one, whose steps wait on the user, leaves it to
the tool that runs the steps, and lists its object in the shot with nothing
keyed on it.

What is wrong with a row is said at its cell, with its fix (`row 2 (Clip): use
needs its Clip: write the take it plays`): the step reads *sheet issue*, the
footer counts such rows as the sheet loads, Build counts the step among those
that need you, and Export's **Sheet Issues** column carries them to the sheet's
owner. No Build resolves one: its fix is the sheet's. A row such as `SECTION B:
Replace the filter` starts a section, as do `INTRO`, `OUTRO` and `QUIZ` rows.

### A sheet of sentences

A sheet written before the format (the screenshot's) is still read by its
sentences: a header row names the columns, then a row per step, and a row with
no step ID adds objects to the step above. The tolerant `default` template
reads:

| Column | Headers it accepts | Holds |
|:---|:---|:---|
| Step | Step, ID, Number | The step ID: `A01.)`, or `A01`, `IN_01`, `B03.5` |
| Step Name | Step Name | The step's name: the Name column |
| Description | Description, Step Contents, Contents, Details | What happens; the behaviors are read from it |
| Assets | Assets, Asset Names, Asset, Objects | The step's objects, one per line |
| Voice | Audio, Voice, Voice Support, VO | Narration (optional) |
| Behaviors | Behaviors, Behavior | Behavior names, when the template reads them from a column (optional) |
| Notes | Notes | Production notes, for people and never read: the step's (optional) |

| Step | Description | Assets |
|:---|:---|:---|
| `SECTION B: Replace the filter` | | |
| `B01.)` | The torque wrench fades in. | `Torque_Wrench` |
| | Remove the cover bolts. The bolts fade out. | `Cover_Bolt_01` ... `Cover_Bolt_06` |
| `B02.)` | Lift off the access cover. | `Access_Cover` |
| `B03.)` | The filter cartridge is highlighted. Pull it out; it fades out. | `Filter_Cartridge` |

### The template and its options

The columns button on the field picks the mapping template and sets its options
for the loaded sheet. Every template offers Behaviors, Match Shots, Shots,
Audio and Row Colors; the `default` template, which reads sentences, adds Step
IDs, Objects, Object Case, Object Names and Auto-fill Missing Assets.

- **Step IDs** (`default`): Auto reads `A01.)` sheets and `A01` / `IN_01`
  sheets alike.
- **Behaviors**: read from the description, the Behaviors column, or the column
  where a row fills it and the description elsewhere.
- **Objects** (`default`): the Assets column, or what the description names by
  a behavior ("Highlight Red Door" lists `Red_Door`); **Object Case** and
  **Object Names** set how such a name is cased and made legal.
- **Match Shots**: by name, or by name and then timeline order, for a scene
  whose shots were named before the sheet existed.
- **Shots**: every step gets a shot, or only a step one of whose rows names a
  clip. A shot is its step: named by the step's ID, holding its narration and
  its takes. A take (a clip cell) is a span inside its step's shot, what one
  row plays and one clip of an export, so a step with two takes is one shot
  holding both. Where takes were cut by hand as shots of their own, Build joins
  a step's take shots into its shot, each take keeping its frames (it leaves
  shots another shot stands between, or a locked one, and says so). A step with
  no shot shows *no shot* in its Start cell, and Build places nothing for it;
  right-click a step to **Mark as No Shot** or **Mark as a Shot** (a Local
  Edit, a redline on the Start cell). A step that already has a shot keeps it.
- **Audio**: the voice column as narration only, a clip name derived per step
  and keyed, or each step's recording, else the narration rendered for its line
  (`narration.render`), keyed at its shot's start, its track in the Shot
  Sequencer. A step that only speaks is as long as its line; a shot shorter
  than its line grows to hold it, as an edge drag in the Shot Sequencer does:
  the shots after it move with their animation and audio, and a take inside it
  stays on its keys.
- **Auto-fill Missing Assets** (`default`): a step the sheet lists no objects
  for takes its shot's members, for Export to hand back to the sheet's owner.
- **Row Colors**: each section its own color, or only the colors you pick from
  a step's right-click swatches (the selected steps take it too).

A template of your own goes in the folder the picker's **Open Folder** opens;
the panel writes the format's reference, `MAPPING_FORMAT.md`, there.

## Behaviors

| Behavior | The sheet says | Build keys |
|:---|:---|:---|
| Show | "... fades in" | The object fading in at the shot's start |
| Hide | "... fades out", "fades away" | The object fading out at the shot's end |
| Highlight | "... is highlighted", "Highlight ..." | A highlight pulsing across the shot |
| Ghost | `ghost` (a row in cells) | The object see-through across the shot, to show what is behind it |
| Set Clip | A clip name (the template's Audio option) | The step's audio clip, from the shot's start |

A ghost keys the object's `opacity` down to the effect recipe's ghost level
(`ghost_opacity`, 0.25), holds it and brings it back, each ramp a fade's
length. It rides the opacity channel, so the delivery carries it wherever a
fade already goes (the GLB's alpha, Unity's Fade) with nothing new to export.
It never reaches 0, so the object stays shown.

The scene's effect recipe, kept in Render Effects, sets the fade lengths and
the highlight's cadence and colors. Show and Hide are one behavior, Visibility,
set two ways (a template joins a behavior the same way, by its `family` and
`variant`). Each behavior has a mode in the header menu:

- **Key**: Build keys it.
- **Marker**: Build keys nothing and puts a marker on the Shot Sequencer's
  timeline where the keys would go, naming the objects, for keying by hand.
  Assess checks the marker is there.
- **Off**: neither keyed nor marked, and not reported by Assess.

Marker and Off take no keys out: a behavior keyed before keeps its keys.

![A chip's menu, a behavior set to Marker, and one added with +](images/shot_manifest_behaviors.gif)
*SCREW_1's Hide chip opens its menu; at Marker, Build keys no Hide, puts one
marker on the timeline naming every object it hides (the four screws and the
filter), and leaves the keys they had. The + gives KEY a Show the sheet does
not ask for.*

The modes are kept with the scene, for its sheet, so whoever builds the scene
builds the same. A scene that keeps none starts each behavior its sheet asks
for by its word at Key (a row in cells is an explicit ask), with the clips its
Audio option gives its steps; your own Marker choice wins over that, and every
other behavior is Off until you choose. A build from code (`ShotManifest.sync`)
starts from the same modes as the panel's Build, and records them with the
scene.

### Helpers a row names

A row of a word that places something (`travel`, `point`, `picture`) can name
the object it happens at in its Settings: `where=VIEW_FRONT`, `where=CAM_B02`.
Where the scene has no object of that name, Build makes it (a camera for a
picture, a locator for a viewpoint or a pointer's tip) under the part it is for
(a viewpoint under the delivery's root), at a first pose found as the scene
stands at the step's shot: a viewpoint on the floor where its eyes see the
part, a picture where the part is seen whole, a pointer's tip beside the part
in free space. It is the one placement every tool uses, so Unity makes its own
helpers by the same rules. It is there to be moved: frame the camera, stand the
viewpoint where the user should be. Build never moves an object that exists, so
your framing stays, and the export carries it to the tool that runs the steps,
which uses it as it stands. A row that names none gets its own, named from what
it says (`CAM_B02_DOOR_GRP`: its kind, step and target), which the tool that
runs the steps finds by the same name. A word turned Off places nothing.

Each such row shows under its step as a row of its own: the helper's name, a
chip with its word, and what it owes: **to place** (Build makes it), **to
check** (a Build placed it and nobody has looked), **can't place** (with why:
its Target is not in the scene, or two rows would share one name). Its chip and
right-click menu hold four actions:

- **Select** selects and frames it, with the scene at its step's first frame;
  move it with the scene's own tools, and save the scene.
- **Use Selected** makes the selected object the row's: a Local Edit, kept with
  the scene. The sheet is never written, so until its row says `where=<that
  object>` the swap is this scene's alone; **Copy the Sheet's Fix** puts the
  words on the clipboard for the sheet's owner, and **Back to the Sheet's**
  drops it.
- **Place Again** places a helper a Build placed anew, as a first Build would;
  a move of it goes. An object you or the sheet chose stands where you put it.
- **Accept** marks a helper looked at where it stands; moving it does the same.

After a Build that placed helpers, the footer says how many are to check, and
**Next to Check** walks them: each press frames the next, and pressing again
accepts the one shown.

### A step's rows

Select a step and its detail lists its sheet rows, each as its sentence, with
its settings and who builds it. What Build makes reads plain: a look keyed or
marked, a helper placed, a state given. What the tool that runs the steps
builds (a button, a pause, a take played, a look the template leaves to it)
reads in a dark blue-gray, never struck through: a struck chip is a behavior
you turned off. Build keys a look as the scene's effect recipe has it, so a row
naming a look of its own (`fade=2`, `color=#FF0000`, `style=steady`) is built
by the tool that runs the steps; on a Linear sheet, where none follows, it is
keyed as the recipe has it, and the row says which of its looks is not keyed.
Header menu > **Rows Built Elsewhere** hides the rows built elsewhere. A Render
Effects page opened from a row edits the scene's fade length and pulse timing,
which every object's next Build follows.

### States a row names

A `set` row (`set | LED | state=amber`) switches an indicator's light by name
as its step starts. Build makes sure the indicator has that state: the emissive
group it wears (Emissive Groups) takes the tool's default states where it has
none (off, green, blue, amber, red; off and on where its emission is a map) and
keeps its own. The export carries them, and the tool that runs the steps
switches by the same names. Build keys nothing for the row. An indicator with
no emissive group is said and left to that tool, which gives a plain emissive
material the same default states.

## Assess

Assess compares the manifest with the scene and writes nothing. A step's icon
is its state, a shape in that state's color: a check when in order, a note
where Build has work (not built, to update), a warning triangle, an error cross
(an object missing from the scene), a pencil for a shot edited by hand, a
padlock for a locked one. The **Status** column says the issue in a few words
("2 not in scene", "not built", "keys missing"), and the tooltip lists every
issue. While results show, they stay current: an edit, the sheet read again, a
hide or a shot edit runs Assess again, and an object an artist adds is found.

The **Build** button counts the steps a build would change, "Build (3)"; its
tooltip gives the plan: the shots it creates and updates, those kept as a hand
left them, locked or without a shot, and the steps waiting on a person (an
object no build can supply). With nothing to build, it says how many steps are
in sync.

![Assess, then Build: five shots on the timeline, one object missing](images/shot_manifest_assess_build.gif)
*Assess gives each step an icon and a status and Build counts five; Build lays
the shots on the Shot Sequencer's timeline, each step's narration keyed at its
start. B02 stays red: the sheet names a GASKET the scene lacks.*

The table's layout and words are the Unity manifest's. Above it:

- **Select**: rows (with issues, unbuilt, all, none), or, in the scene, the
  selected rows' objects, every object the manifest lists, or those it does not
  list.
- **Expand** / **Collapse**: every row, the rows with or without issues, those
  holding objects the sheet does not list, or the selected rows.
- **Hide** / **Show**: the selected steps or their sections, and the steps
  without a shot. **Steps With Nothing to Do** leaves only the rows that need
  something (an issue, a build, a Local Edit, a shot the sheet lacks); a view
  alone, so Assess and Build still take every step.
- **Search**: only the steps matching every word typed (a step's ID, name and
  status, its objects' names and behaviors); a view alone, too.

**Settings**, at the end of the sheet's row, shows in the detail the sheet it
reads and each behavior the steps use, with its mode for every row (Key, Marker
◆, Off) and its eye. **Add Object** in a step's header gives it the object
selected in the scene, then its first behavior (a Local Edit).

Under the table, the selected line shows as an inspector (drag the splitter to
fold it away): its own cells as fields (a step's Name, Description and Notes,
then its status and issues; an object's Object and Notes), each change a Local
Edit with **Sheet's** to go back. Then a component per behavior: its tick (keep
it or take it away here), its state, its menu, what it keys, its row's Notes,
and its look values (fade, opacity, pulses) at the object's level, one of its
own in the redline's color with **Revert** on its right-click. Several object
lines selected show the behaviors they share.

**Notes**, the last column (shown from the header's column menu), are the
sheet's, for people and never read: a step's own and those of its rows that
name no object, an object's those of the rows that name it (a sheet of
sentences gives its step every row's). Double-click any editable cell (a shot
name, Name, Description, an object's name, Notes) to edit it: a Local Edit.

Each object's behaviors are chips in the Behaviors cell, in their state's color
and led by its glyph (a note to build or re-key, a warning, an error, a pencil
where a Local Edit added it; built ones plain), ◆ at Marker, struck through
where off or taken away here. A behavior a sentence only implies starts Off,
its chips struck: right-click one and pick Key or Marker for every row, or set
each type in the header menu's Behaviors. A chip's click shows its behavior
alone below the table; its menu turns it on or off for that object, sets its
type's mode for every row, and opens the page that edits it. A behavior's
several rows on one line (a step's buttons or answers) are one chip, and a
step's own rows (its page, voice and going on) are quiet chips on its line,
built by the tool that runs the steps. Settings gives each behavior an eye that
hides its chips until one needs a look (Advance starts hidden), and **Chip
Labels** sets how much a chip says, from Type Only to Full. A **+** gives the
object a behavior its kind offers, from a checkbox list grouped by kind
(Placard, Interact, Hints, Scene) with a search field.

What a Build keys rides the delivery: each object's behavior in a shot's record
says how it was made (key or marker), and a Unity manifest built from the same
sheet leaves the keyed ones to the delivery (*in the delivery*) and builds the
rest. Used alone, each manifest builds all it can.

Right-click a step to open its shot in the Shot Sequencer or the Shots window,
or an object to show it in the Outliner, copy its name, apply its behaviors
again, or open Render Effects (a narration clip: Audio Clips) on it alone.

The header menu holds the behaviors' modes, **Edits** (see [Local
Edits](#local-edits)), **Long Names** (an object's whole path), and the pages
the manifest builds with: **Colors…**, **Audio Clips…**, **Render Effects…**
(the effect recipe) and **Shots…** (the shared shot settings).

## Build

The first Build lays the shots out in sheet order, each at the length the Shots
settings give, with the gap between them. To place a step yourself, type a
frame into its **Start** or **End** first (double-click the cell); later steps
re-flow. Solid text is a shot's own frame or one you typed; dim italic is where
Build would place a new shot. Right-click an unbuilt step's Start or End for
**Set Start to Current Frame**, **Auto-fill from Gaps** or **Clear Range**.
When the Shots settings detect shots from selected keys, Build and Assess read
the keys selected in the Graph Editor, and say so when none are.

Later Builds update what changed:

- A step with no shot yet gets one in sheet order, after its previous step's
  shot; the shots after it move later with their keys, once you confirm how
  many. Until then Start / End show only frames that hold now; a new shot that
  needs room shows *insert*, its tooltip saying where it lands and how far the
  shots after it move.
- Behaviors an older effect recipe keyed are keyed again, and the keys of
  behaviors the sheet dropped are removed.
- A shot's name, description and members follow the step.

![The gasket added, then a step added to the sheet and inserted](images/shot_manifest_stays_current.gif)
*The gasket added to the scene: Assess finds it and B02 turns green. The sheet
comes back with A02 added: its Start reads insert, Build asks, and the later
shots move with their keys.*

Build never changes a locked shot, nor one edited by hand since its last Build
(renamed, resized, its members or description changed) unless **Edits** in the
header menu is set to **Rebuild Hand-Edited Shots**. It never creates, renames
or removes an object the sheet names, and never removes a shot. What it makes
is its own: the shots, their keys and the channels they key (`opacity`,
`highlight`), the narration's audio nodes, and the
[helpers](#helpers-a-row-names) a placing row names where the scene has none.

A step's right-click menu leads with its own fix, in bold, for that row (or the
selected rows of its kind) alone: **Build** where a Build would change its
shot, **Rebuild from Sheet** where a hand edited it. Either way the shot gets
the sheet's name, description, objects and behaviors and keeps its range, in
one undo step. A locked shot stays, and a step with no shot yet is the Build
button's to place.

## When the scene moves on

Every shot lists its members; a step's shot also shows the members the step
does not list, with no Assess needed. What moves inside an object the step
lists (a group's own node, a part of it) is that object, never *not listed*.

A shot no step pairs with (split off or added in the Shot Sequencer) shows as a
*not in doc* row where the timeline has it. Right-click it to open it, reveal
its members, **Add to the Manifest** (a step of its own), **Pair with Step**
(the shot of a step that has none) or **Remove Shot**, which leaves its keys in
the scene.

**Lock** a step, a selection or a whole section (right-click) when it is final:
Build never changes its shot, and its row takes no edits until you unlock it.

## Local Edits

Revise the manifest without touching the sheet. Double-click a step's name or
description, or an object's name, to edit it; right-click to add a step, hide
steps, move an object to another step, rename every row of one object, or
revert. Edits are kept with the scene and always applied, and Build follows
them. Edited cells read as redlines, italic and lavender (an edit, never a
warning: the step keeps its own mark), their tooltip showing the sheet's value.

- Renaming a built step renames its shot on the next Build, and the clip it
  exports as. Renaming an object changes only which scene object the step
  means; the object itself is never renamed.
- **Edits** (header menu): **Keep All Edits**, **Rebuild Hand-Edited Shots**,
  or **Compare to Original Sheet**, a read-only view of the sheet as delivered.
  **Reset** beside it drops every edit.

![A step renamed, a step locked, the original compared](images/shot_manifest_local_edits.gif)
*A02 renamed in place to A02_CHECK (lavender; its tooltip: Build renames its
shot, and the sheet's A02), A01 locked, then Compare to Original Sheet shows
the sheet as delivered.*

## Export

**Export** previews the manifest as CSV, JSON or Markdown: the rows the table
shows or the selected ones, with Local Edits, frames and status included. Set
the format, rows, object layout and columns and the preview follows; then
**Copy** it or **Save As** a file. It never writes the loaded sheet.

![The export preview: CSV, JSON, Markdown, columns](images/shot_manifest_export.gif)
*The preview opens on CSV, follows JSON and Markdown, and drops the Section and
Status columns as they are unticked.*

## Without a sheet

Leave the field empty and the table shows the scene's own shots with their
descriptions; Assess checks them for missing objects and behaviors. A scene
with no shots yet gets them detected from its animation, using the Shots
settings; refine the ranges, then Build. A scene built from a sheet reopens
checked against that sheet.

## What it owns

These are the rules any change to the Shot Manifest keeps. The sheet owns the
plan, the manifest owns what it generates (shots, their membership, its own
behavior keys, which the shot ledger records as authored), and artists own the
scene's content and their keys. Before adding a feature, ask which side of that
line it writes.

- **It never creates, renames or deletes the objects a sheet names.** A missing
  one is a finding for an artist, never a placeholder. What Build makes is its
  own: shots, keys, the channels and audio nodes they need, and the helpers a
  placing row names where the scene has none.
- **The panel's Build never removes a shot.** The panel builds with
  `remove_missing=False`, so a shot no step pairs with is listed and removed by
  hand. That is the panel's choice: `ShotManifest.sync` and `update` default to
  `remove_missing=True`.
- **It never keys over an animator's keys**, and never guesses which step goes
  with which stretch of time on an unbuilt scene: steps pair through
  `ShotManifest.pair`, and placing steps onto animated regions by order is
  asked first.
- **The sheet is never written.** The user's edits are an overlay,
  `ptk.ManifestEdits`, keyed by the sheet's own IDs and saved with the scene;
  they always apply. A step's ID stays its shot binding, so renaming a step
  renames its shot. A locked step takes no edits, and Build passes it by.
- **Reconcile both ways, with explicit verbs**: Build (manifest to scene), Add
  to the Manifest and Pair with Step (scene to manifest), Export (the manifest
  out, never into the loaded sheet).
- **A showing assessment stays current by itself**: an edit, a sheet read
  again, a hide toggle or a shot edit re-runs it (debounced).
