# !/usr/bin/python
# coding=utf-8
"""Maya's part of the Scene Exporter panel's task and check rows.

The rows are ``ptk.ExportRows``': the ones both hosts' panels show, with their
keys, defaults and choices. Here are Maya's words for them, saying what each
task and check does to a Maya scene, and the rows only Maya has. Presentation
only: the engine mixins never read this module.
"""

from typing import Any, Dict, Tuple

import pythontk as ptk


class _TaskDefinitionsMixin:
    """The panel's rows: ``task_definitions`` / ``check_definitions``."""

    #: What Texture File Type offers, which a run's own choice is held against.
    _texture_file_type_options: Dict[str, Any] = (
        ptk.ExportProfile.texture_file_type_options()
    )

    @property
    def task_definitions(self) -> Dict[str, Dict[str, Any]]:
        """Return the task definitions for the UI (``ptk.ExportRows.tasks``)."""
        return ptk.ExportRows.tasks(*self._task_part())

    @property
    def check_definitions(self) -> Dict[str, Dict[str, Any]]:
        """Return the check definitions for the UI (``ptk.ExportRows.checks``)."""
        return ptk.ExportRows.checks(*self._check_part())

    def _task_part(self) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
        """Maya's part in the task rows: its words for the shared ones, and its own rows.

        Keep the ``TooltipFormat.fmt`` call form and literal arguments: that is what
        ``m3trik/scripts/check_tooltips.py`` statically renders and validates.
        """
        from pythontk import TooltipFormat

        # No Units row: the delivered FBX, USD and GLB are the same whatever the
        # working unit (measured 2026-12-05), so the export runs in the scene's own
        # (``ptk.ExportProfile.RETIRED_UNITS_ROW``). The FBX's own unit is the FBX
        # preset's Units.
        return (
            {
                "export_visible_objects": TooltipFormat.fmt(
                    title="Export Scope",
                    body="Which objects the export set is built from, resolved "
                    "fresh each time you export.",
                    bullets=[
                        "<b>All Scene Objects</b> — every transform and geometry "
                        "node, visible or not.",
                        "<b>All Visible Objects</b> — visible geometry only, "
                        "honoring inherited parent visibility. Templated objects "
                        "are excluded; objects with animated visibility are kept, "
                        "since their animation is baked and ships.",
                        "<b>Selected Objects Only</b> — exactly the current selection.",
                    ],
                    notes=[
                        "The data_export metadata carrier is a hidden helper node, "
                        "not geometry, so <b>Export Scene Data Node</b> is what "
                        "puts it in the set."
                    ],
                ),
                "export_data_node": TooltipFormat.fmt(
                    title="Export Scene Data Node",
                    body="Ship the shared <b>data_export</b> carrier node inside "
                    "the file, whatever its format, carrying whatever metadata "
                    "the scene's subsystems have stamped on it.",
                    bullets=[
                        "Shots writes <b>animation</b> (each shot's clip name, "
                        "description and metadata).",
                        "Audio writes <b>audio</b>.",
                        "Any other producer's channel rides along the same way.",
                    ],
                    notes=[
                        "Off, the file holds no such node and no file only it "
                        "names (lightmaps, shadow maps). Materials, takes and "
                        "whatever else the format states itself stay, so any "
                        "importer builds the same scene. A USD has no takes: "
                        "its shots are then one timeline.",
                        "The carrier is hidden, so the Visible and Selected scopes "
                        "would otherwise drop it.",
                        "Refreshed from the live scene at export; no-op when there "
                        "is no metadata to carry.",
                        "The exporter keeps its own record of what shipped "
                        "(.scene_data.json) in your user settings, never beside "
                        "the export.",
                        "This ships the metadata only — it never changes the "
                        "animation. Every export splits the timeline into the "
                        "takes the shots hold: a shot's own takes, else one "
                        "take named after it.",
                    ],
                ),
                "exclude_hdr": TooltipFormat.fmt(
                    title="Exclude HDR Environment",
                    body="Keep the Arnold HDR environment light (aiSkyDomeLight) "
                    "out of the export set.",
                    notes=[
                        "The skydome is image-based scene lighting, not "
                        "deliverable geometry — under <b>All Scene Objects</b> it "
                        "would otherwise ride into the FBX.",
                        "No-op when the scene has no skydome.",
                    ],
                ),
                # Arms the POST-write pass (``TaskManager.drop_rig_apparatus``), the
                # idiom Verify The Written File rides: the file has to exist before its
                # helpers can be dropped from it.
                "drop_rig_apparatus": TooltipFormat.fmt(
                    title="Exclude Rig Helpers",
                    body="Drop the parts of a rig that only drove the animation — "
                    "controls, IK handles, up-vector locators, driver and proxy "
                    "joints, and the groups holding only those — from the written "
                    "file, whatever its format.",
                    notes=[
                        "The bake has already put their motion on the joints and "
                        "meshes they drove; in the file they draw nothing and "
                        "drive nothing, yet each ships animated, and the GLB "
                        "conversion bakes every one of them at every frame.",
                        "A rig node is kept when anything still needs it: a mesh "
                        "below it, a skin bound to it, scene data on it, or "
                        "scene data that names it, a shadow's light say. A "
                        "scene's own groups and locators are never touched — "
                        "only what a rig's graph names.",
                        "The scene is not changed; only the written file is.",
                    ],
                ),
                # The publish leaves the audio record out (``ExportRun.excluded_records``)
                # and the write turns the FBX plug-in's Audio include off.
                "exclude_audio": TooltipFormat.fmt(
                    title="Exclude Audio",
                    body="Ship no audio: the deliverable carries none of the "
                    "scene's sounds, nor the cues that play them.",
                    notes=[
                        "Leaves the <b>audio</b> record (each sound's cues, clip "
                        "by clip) off the data_export carrier, and with it the "
                        "sound files the FBX embeds for those cues: the FBX and "
                        "the GLB built from it carry none.",
                        "Also turns off the FBX plug-in's own Audio include, "
                        "whatever the FBX preset says: it writes the Time "
                        "Editor's audio clips into the file, by path.",
                        "The scene is not changed: the tracks and their record "
                        "stay for the next export.",
                    ],
                ),
                "lods": TooltipFormat.fmt(
                    title="LODs",
                    body="What the export ships of the scene's LOD groups: a node "
                    "whose children are named &lt;name&gt;_LOD0, _LOD1 … (a Maya "
                    "LOD group named so is one), LOD0 the most detailed.",
                    bullets=[
                        "<b>As Authored</b> — each group ships as one: the FBX "
                        "keeps the names Unity reads and the LOD group Unreal and "
                        "Maya read, the GLB states it in MSFT_lod.",
                        "<b>Most Detailed Only</b> — LOD0 alone: the lower levels "
                        "are left out of the written file. The scene is not "
                        "changed.",
                        "<b>Generate Missing</b> — authored groups as authored, and a "
                        "LOD group made for each mesh with none that can take one "
                        "(see LOD Output).",
                    ],
                    notes=[
                        "Every export lists the groups it finds; a malformed one "
                        "(no LOD0, a gap, levels sharing a node with other nodes) "
                        "is named and ships as plain nodes.",
                        "Maya's Generate LOD Meshes holds levels in LOD_0, LOD_1 "
                        "containers, which Unity does not read: the export names "
                        "them.",
                        "Most Detailed Only keeps LOD0's name, so Unity's "
                        "importer still builds a one-level LOD Group around it, "
                        "which culls it below 1% of the screen height.",
                    ],
                ),
                "lod_write_back": TooltipFormat.fmt(
                    title="LOD Output",
                    body="Whether the LOD groups <b>Generate Missing</b> makes stay "
                    "in the scene.",
                    bullets=[
                        "<b>Export Copies (Scene Untouched)</b> — non-destructive: "
                        "the groups are made for the write and each mesh is put "
                        "back as it was afterwards.",
                        "<b>Scene (In Place)</b> — the groups stay: each mesh is "
                        "&lt;name&gt;_LOD0 under a LOD group &lt;name&gt;, its "
                        "reduced copies beside it, ready to tune. The export runs "
                        "outside undo: remove the groups by hand to go back.",
                    ],
                    notes=[
                        "Generate Missing leaves alone a mesh a scene record names "
                        "(lightmaps, articulation, shadows), a skinned, instanced, "
                        "animated or constrained one, one holding other nodes, and "
                        "one too light for a lower level; each is listed with why.",
                    ],
                ),
                "reassign_duplicate_materials": TooltipFormat.fmt(
                    title="Reassign Duplicate Materials",
                    body="Collapse materials that are genuinely identical onto a "
                    "single keeper and reassign every object using them.",
                    bullets=[
                        "Candidates are grouped by node type and texture set, "
                        "matched on file name — so the same map loaded from two "
                        "folders still groups.",
                        "Each candidate is then verified against its keeper: "
                        "unconnected attribute values, placement and color space "
                        "per texture slot, and texture content (size plus a "
                        "partial hash) whenever the stored paths differ.",
                    ],
                    notes=[
                        "Only verified duplicates are merged — the merge deletes "
                        "what it collapses, so the verification is what makes it "
                        "safe.",
                        "Checked after it runs: a verified duplicate still in the "
                        "export set fails the export.",
                        "Permanent scene change — not reverted after export.",
                    ],
                ),
                "convert_to_relative_paths": TooltipFormat.fmt(
                    title="Convert To Relative Paths",
                    body="Rewrite the export materials' texture paths as "
                    "project-relative paths.",
                    notes=[
                        "Scoped to textures already under <b>sourceimages</b> "
                        "(subfolders included). A texture stored anywhere else "
                        "keeps its absolute path — an external reference is "
                        "usually deliberate, and this task never relocates it. "
                        "The log names any it left alone.",
                        "A relative path only resolves if the file physically "
                        "lives under sourceimages, which is why an external one "
                        "is skipped rather than rewritten: relativizing it would "
                        "point at a file that isn't there and silently break the "
                        "material on import.",
                        "The path edits persist after the export — except when "
                        "<b>Auto Set Workspace</b> switched to the scene's own "
                        "project for the write: a relative path resolves "
                        "against the active project, so the scene then gets "
                        "its own paths back with the workspace.",
                    ],
                ),
                "resolve_invalid_texture_paths": TooltipFormat.fmt(
                    title="Resolve Invalid Texture Paths",
                    body="Rebind broken texture paths by hunting for the missing "
                    "file anywhere under sourceimages, scoped to the materials "
                    "being exported. Committed lightmaps get the same hunt: a "
                    "bake marker whose recorded folder no longer holds its map "
                    "is rewritten to where the map was found, and the FBX "
                    "manifest republished.",
                    notes=[
                        "Rebinding by name is a guess — the original file is gone, "
                        "so nothing can verify content. The hunt is therefore "
                        "gated: the basename must match exactly one file. A unique "
                        "hit is rebound and logged old → new; an ambiguous name is "
                        "reported instead of guessed at.",
                        "&lt;UDIM&gt; / &lt;f&gt; names match by pattern and keep "
                        "their token.",
                        "Lightmap files are never moved — only the marker's "
                        "recorded folder changes. To gather them into the "
                        "project use Texture Path Editor ▸ Find &amp; Copy.",
                        "A rebind is a permanent scene change — not reverted "
                        "after export.",
                        "A path that resolves only in your active project (Auto "
                        "Set Workspace switched to the scene's own for the "
                        "write) is not a broken link: the write reads it from "
                        "there and the scene keeps its own path — nothing is "
                        "changed for good.",
                    ],
                ),
                "texture_write_back": TooltipFormat.fmt(
                    title="Texture Output",
                    body="Whether the texture rows below — the <b>Textures</b> "
                    "template conversion and the <b>Optimize Textures</b> "
                    "pass (its size ceiling included) — modify the scene's "
                    "textures, or leave the scene as it was.",
                    bullets=[
                        "<b>Export Copies (Scene Untouched)</b> — "
                        "non-destructive: processed maps are staged for the "
                        "write (a temp folder when the deliverable embeds "
                        "its media, else <b>textures/</b> beside it), the "
                        "materials read them for the export, and the scene's "
                        "networks and paths are restored afterwards.",
                        "<b>Scene Files (In Place)</b> — permanent: the "
                        "conversion migrates the materials and the "
                        "optimization overwrites the scene's own texture "
                        "files (originals archived beside each texture in an "
                        "<b>original_textures</b> folder). Not reverted after "
                        "export.",
                    ],
                    notes=[
                        "Inert unless a template is selected or Optimize "
                        "Textures is on.",
                    ],
                ),
                "animation_write_back": TooltipFormat.fmt(
                    title="Animation Output",
                    body="Whether the key-editing rows below — <b>Smart Bake</b>, "
                    "<b>Optimize Keys</b>, <b>Tie All Keyframes</b> and "
                    "<b>Snap Keys To Frame</b> — change the scene's animation, "
                    "or leave the scene as it was.",
                    bullets=[
                        "<b>Export Copies (Scene Untouched)</b> — "
                        "non-destructive: the curves are captured first, the "
                        "edits are made and written into the deliverable, and "
                        "the scene's keys are restored afterwards.",
                        "<b>Scene Keys (In Place)</b> — permanent: the "
                        "optimized, snapped, tied and baked curves stay in the "
                        "scene. Not reverted after export.",
                    ],
                    notes=[
                        "Inert unless one of those four rows is on.",
                        "Restores the CONTENT of each curve, so animation "
                        "layers, driven keys and constraints are untouched.",
                    ],
                ),
                "smart_bake": TooltipFormat.fmt(
                    title="Smart Bake",
                    body="Bake the rig's indirect animation — constraints, driven "
                    "keys, expressions, IK, motion paths, blend shapes — down to "
                    "plain keyframes, which is all an FBX can carry.",
                    notes=[
                        "The time range is detected from the drivers themselves.",
                        "Bakes onto an override layer; whether the scene keeps it "
                        "is <b>Animation Output</b>'s call, and by default the "
                        "pre-bake state is restored after the write.",
                        "<b>Optimize Keys</b> also sets the level of the "
                        "optimization pass inside this bake — and <b>Reduce To Extremes</b> "
                        "is the level that suits its per-frame output.",
                    ],
                ),
                "optimize_keys": TooltipFormat.fmt(
                    title="Optimize Keys",
                    body="Remove animation data the deliverable does not need, "
                    "at the chosen level.",
                    bullets=[
                        "<b>OFF</b> — ship every curve and key as authored.",
                        "<b>Static Curves Only</b> — delete curves whose value "
                        "never changes; every surviving curve keeps all of its "
                        "keys. The conservative rung: nothing carrying motion "
                        "is touched.",
                        "<b>Static + Flat Keys</b> — also drop the redundant "
                        "interior keys of a flat run.",
                        "<b>+ Simplify (lossy)</b> — also thin moving curves, "
                        "moving no frame by more than 0.01 degrees or "
                        "centimeters.",
                        "<b>Reduce To Extremes</b> — reduce smooth "
                        "curves to their endpoints, peaks, valleys and hold "
                        "boundaries, with tangents refit to the baked motion. "
                        "The one to reach for after <b>Smart Bake</b>: a "
                        "per-frame bake has no redundant flat keys for the "
                        "other levels to find. It thins a bake, it does not "
                        "reverse one — that is Smart Bake's <b>Unbake</b>.",
                    ],
                    notes=[
                        "Stepped tangents are preserved at every level.",
                        "Also sets the level used inside <b>Smart Bake</b> — "
                        "that pass reaches the baked override-layer curves "
                        "this one cannot.",
                        "Whether the scene keeps this is <b>Animation Output</b>'s "
                        "call; by default the curves are restored after the write.",
                        "<b>Reduce To Extremes</b> rewrites tangents through the API, which "
                        "bypasses Maya's undo queue — so at <b>Animation "
                        "Output: Scene Keys (In Place)</b> it is not reversible "
                        "with Ctrl+Z. At the default it is, because the export's "
                        "own curve snapshot is restored either way.",
                    ],
                ),
                "tie_all_keyframes": TooltipFormat.fmt(
                    title="Tie All Keyframes",
                    body="Insert bookend keys at the first and last keyframe of "
                    "the whole export set, on every channel that is already "
                    "animated, so no animated channel stops short of the range.",
                    notes=[
                        "Checked after it runs: a channel still short of its "
                        "object's own keyed range fails the export. Set-driven-key "
                        "curves are left alone — their key 'times' are driver "
                        "values, not frames.",
                        "Tangents on the neighboring keys are frozen first, so the "
                        "inserted keys do not reshape the curve.",
                        "Whether the scene keeps this is <b>Animation Output</b>'s "
                        "call; by default the curves are restored after the write. "
                        "Kept in place, the insert bypasses Maya's undo queue — "
                        "revert with AnimUtils.untie_keyframes rather than Ctrl+Z.",
                    ],
                ),
                "set_bake_animation_range": TooltipFormat.fmt(
                    title="Bake Range",
                    body="Which frames the FBX bakes — overriding the range "
                    "stored in the FBX preset, whose factory value (1-48) is "
                    "not the scene's anything.",
                    bullets=[
                        "<b>OFF</b> — keep the preset's range.",
                        "<b>Auto (Shots → Keyframes)</b> — the span of the "
                        "shots declared in the <b>Shots</b> panel; a scene "
                        "with no shots falls back to the keyframe extent. "
                        "With shots authored, this is what keeps animation "
                        "outside them out of the deliverable.",
                        "<b>Keyframe Extent</b> — the first and last keyframe "
                        "of the exported objects (start floored, end ceiled).",
                        "<b>Scene Animation Range</b> — the scene's authored "
                        "range, not the playback slider. What an export "
                        "through Maya's own dialog gets by default.",
                    ],
                    notes=[
                        "Applies only when Bake Animation is enabled in the FBX "
                        "export settings; otherwise it is skipped.",
                        "Runs last, so it measures the final state of the "
                        "curves — and every mode is widened to cover the takes "
                        "the shots hold, so no choice here can cut a take short.",
                        "The preset's range is restored after the write.",
                    ],
                ),
                "ignore_groups": TooltipFormat.fmt(
                    title="Exclude Groups",
                    body="Comma-separated name patterns of top-level groups to "
                    "drop from the export set.",
                    notes=[
                        "Example: temp, proxy",
                        "Wildcards: <b>*</b> any run of characters, <b>?</b> a "
                        "single one &mdash; <b>temp*</b> catches temp_01 and "
                        "tempRig, <b>*_proxy</b> catches hull_proxy.",
                        "A pattern with no wildcard matches that exact name.",
                        "Leave empty to skip.",
                        "Matching ignores case unless the <b>Aa</b> button beside "
                        "the field is on.",
                    ],
                ),
            },
            {
                "set_workspace": {
                    "after": "export_data_node",
                    "widget_type": "QCheckBox",
                    "panel": "settings",
                    "setText": "Auto Set Workspace",
                    "setToolTip": TooltipFormat.fmt(
                        title="Auto Set Workspace",
                        body="Derive the workspace from the scene path and point the "
                        "process working directory at it for the FBX write.",
                        notes=[
                            "The FBX plug-in resolves relative texture paths against "
                            "the working directory, not the workspace — without this, "
                            "embedding fails with 'The following texture(s) will not "
                            "be embedded'.",
                            "Both changes are restored after the export.",
                        ],
                    ),
                    "setChecked": True,
                },
                "flatten_sheared_chains": {
                    "after": "animation_write_back",
                    "widget_type": "QCheckBox",
                    "group": "Animation",
                    "setText": "Flatten Sheared Chains",
                    "setToolTip": TooltipFormat.fmt(
                        title="Flatten Sheared Chains",
                        body="Re-anchor joints whose parent-relative transform is "
                        "sheared, so the export can represent them. FBX and glTF "
                        "store animated nodes as translate/rotate/scale \u2014 "
                        "shear is silently dropped and the error compounds down "
                        "a chain.",
                        notes=[
                            "A squash/stretch chain shears with NO authored "
                            "shear: every joint carries the same non-uniform "
                            "world scale, so world matrices look clean while the "
                            "matrices BETWEEN joints skew. Measured: 47% stretch "
                            "put a chain's end 7.5 cm off in the deliverable.",
                            "World-fitted: each flagged node is keyed under its "
                            "nearest clean ancestor with the world matrices "
                            "sampled from the untouched scene, so worlds are "
                            "preserved exactly at every frame.",
                            "Also a node that ignores its parent (inheritsTransform "
                            "off, e.g. a rig's pinned skinned mesh): FBX has no "
                            "such flag, and Maya writes it as though it inherited "
                            "-- production wire looms shipped 118-419 cm off.",
                            "The hierarchy and wiring are restored after the write.",
                            "Checked after it runs: a node it could not re-anchor "
                            "(no clean ancestor, or locked or referenced) fails the "
                            "export, naming its rig — reduce the stretch at the "
                            "source.",
                        ],
                    ),
                    "setChecked": True,
                },
                "conform_shape_names": {
                    "after": "set_bake_animation_range",
                    "widget_type": "QCheckBox",
                    "group": "Hierarchy",
                    "setText": "Fix Mangled Names",
                    "setToolTip": TooltipFormat.fmt(
                        title="Fix Mangled Names",
                        body="Repair scratch and mangled names across the export set — "
                        "transforms and shapes alike — then conform each shape to "
                        "Maya's '&lt;transform&gt;Shape' convention.",
                        bullets=[
                            "Accumulated '__uninst_tmp' scratch tokens",
                            "'__RZTMP' Rizom round-trip suffixes",
                            "'FBXASC###' import escapes",
                            "Runs of three or more underscores",
                        ],
                        notes=[
                            "Checked after it runs: a name it could not repair fails "
                            "the export.",
                            "Permanent scene change — not reverted after export.",
                        ],
                    ),
                    "setChecked": True,
                },
                "repair_orig_shapes": {
                    "after": "conform_shape_names",
                    "widget_type": "QCheckBox",
                    "group": "Hierarchy",
                    "setText": "Fix Orig Shapes",
                    "setToolTip": TooltipFormat.fmt(
                        title="Fix Orig Shapes",
                        body="Keep modeling and deformer history's hidden orig "
                        "shapes out of the FBX, where they put the default "
                        "material — or the wrong geometry — on a mesh.",
                        bullets=[
                            "An orig shape listed ahead of its transform's real "
                            "shape moves behind it; the history stays as it is.",
                            "An orig shape parented under a mesh it does not feed "
                            "is taken off that mesh; its own keeps it.",
                        ],
                        notes=[
                            "Check For Default Materials reports what it could not "
                            "fix (a referenced or locked node).",
                            "Permanent scene change — not reverted after export.",
                        ],
                    ),
                    "setChecked": True,
                },
            },
        )

    def _check_part(self) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
        """Maya's part in the check rows: its words for the shared ones, and its own rows.

        A failed check aborts the export, so each tooltip below leads with what
        makes it fail.  Tooltip authoring rules: see :meth:`_task_part`.
        """
        from pythontk import TooltipFormat

        return (
            {
                "check_referenced_objects": TooltipFormat.fmt(
                    title="Check For Referenced Objects",
                    body="Fails the export when the scene contains file references.",
                    notes=[
                        "Scans the whole scene, not just the export set.",
                        "Import the reference (or remove it) to pass.",
                    ],
                ),
                "check_duplicate_names": TooltipFormat.fmt(
                    title="Check For Duplicate Names",
                    body="Fails the export when two nodes in the export set "
                    "share a short name. The dial is how wide it looks — each "
                    "step includes the one above it.",
                    bullets=[
                        "<b>Locators</b> — attach points and sockets, which "
                        "whatever consumes them downstream matches by name.",
                        "<b>Locators &amp; Joints</b> — adds the skeleton the "
                        "FBX writes as bones; duplicate bone names break "
                        "skinning and retargeting on import.",
                        "<b>Connected &amp; Animated</b> — adds every transform "
                        "with an incoming connection on a transform or "
                        "visibility channel: constraints, keys, drivers, "
                        "expressions, IK. Their names are what the take and "
                        "metadata bindings resolve against.",
                        "<b>All Export Objects</b> — every node in the set, "
                        "plain groups included. The strictest setting: nested "
                        "groups sharing a name are legal in Maya and harmless "
                        "in the FBX, so expect noise.",
                    ],
                    notes=[
                        "Compares short names, so nodes under different parents "
                        "still collide — which is what a consumer matching them "
                        "by name downstream will see.",
                        "<b>OFF</b> disables the check.",
                    ],
                ),
                "check_root_default_transforms": TooltipFormat.fmt(
                    title="Check Root Default Transforms",
                    body="Fails the export when a root group node is not at "
                    "identity — translate and rotate (0, 0, 0), scale (1, 1, 1).",
                    notes=[
                        "A root that was frozen reads identity but still carries "
                        "the consumed transform in its history, which an un-freeze "
                        "downstream would reinstate. Those are reported for "
                        "information and do not fail the check — as the scene "
                        "stands it really is at identity, which is what the "
                        "exporter needs."
                    ],
                ),
                "check_hierarchy_vs_existing_fbx": TooltipFormat.fmt(
                    title="Check Hierarchy vs Existing FBX",
                    body="Fails the export when the hierarchy changed since the "
                    "previous export, the signature of an accidental change. The "
                    "dial is how much of a change passes.",
                    bullets=[
                        "<b>Strict</b> — any node that went missing or appeared "
                        "fails.",
                        "<b>New Nodes Pass</b> — a node that went missing, was "
                        "renamed or moved still fails: an engine that imported the "
                        "previous export (Unity) holds each node by its path, so "
                        "what a built project put on it breaks. A new node passes "
                        "and is listed in the log, unless it takes the name of a "
                        "node that shipped (that name would find two).",
                    ],
                    notes=[
                        "The baseline is recorded on the scene at every export, "
                        "so renaming the Output Filename keeps it; no FBX "
                        "reimport is needed.",
                        "A scene saved as a copy (the source still on disk) "
                        "starts its own baseline at its first export.",
                        "<b>OFF</b> disables the check.",
                    ],
                ),
                "check_hidden_geometry": TooltipFormat.fmt(
                    title="Check For Hidden Geometry",
                    body="Fails the export when geometry in the set is hidden — "
                    "by its own visibility flag or by a display layer.",
                    notes=[
                        "The FBX exporter writes hidden geometry anyway, so this "
                        "check is the only warning you get before it ships.",
                        "Objects with animated visibility are deliberately not "
                        "flagged: the Visible scope includes them on purpose and "
                        "their animation ships with them.",
                    ],
                ),
                "check_overlapping_duplicate_mesh": TooltipFormat.fmt(
                    title="Check For Overlapping Duplicates",
                    body="Fails the export when two meshes occupy the same space — "
                    "typically a duplicate left sitting on top of the original.",
                    notes=[
                        "Matches on world-space bounding box, topology counts, and "
                        "sampled world-space vertex positions, so same-size "
                        "different-shape meshes are not confused for each other."
                    ],
                ),
                "check_objects_below_floor": TooltipFormat.fmt(
                    title="Max Depth Below Floor",
                    body="Fails the export when geometry reaches deeper than this "
                    "below Y=0, in scene units.",
                    notes=[
                        "The default of 0.5 lets a shallow penetration (a tire "
                        "settling into the ground) pass on its own.",
                        "Set to 0 (OFF) to disable.",
                    ],
                ),
                "check_path_length": TooltipFormat.fmt(
                    title="Max Path Length",
                    body="Fails the export when the destination, or any texture "
                    "feeding the export materials, resolves to a path longer than "
                    "this many characters.",
                    notes=[
                        "Over-long paths fail late and opaquely — a write that "
                        "reports success but produced nothing, or a texture the "
                        "FBX plug-in silently cannot embed.",
                        "A path that fits on this machine can still break on one "
                        "without long paths enabled (260 characters).",
                        "Files an importer derives from the export (an FBX's "
                        ".fbm media folder) are longer than the export path "
                        "itself, so leave headroom.",
                        "Set to 0 (OFF) to disable.",
                    ],
                ),
                "check_valid_paths": TooltipFormat.fmt(
                    title="Check For Valid Paths",
                    body="Fails the export when a texture feeding the export "
                    "materials, a committed lightmap, or a scene reference does "
                    "not resolve on disk.",
                    notes=[
                        "Resolves each path twice: the way Maya resolves it, and "
                        "the way the FBX plug-in will locate it at write time.",
                        "Catches what would otherwise surface after the export as "
                        "'The following texture(s) will not be embedded'.",
                        "Lightmaps have no file node — the bake marker records "
                        "the folder it was committed from. A map that folder no "
                        "longer holds is looked for where the GLB conversion "
                        "looks (the project's texture folders, then all of "
                        "sourceimages); found elsewhere it ships and is noted, "
                        "found nowhere it fails the export.",
                        "Textures on objects that will not ship (the HDR skydome, "
                        "file nodes orphaned by the duplicate-material cleanup) "
                        "are not reported.",
                    ],
                ),
                "check_framerate": TooltipFormat.fmt(
                    title="Scene Framerate",
                    body="Fails the export when the scene's time unit is not the "
                    "framerate selected here.",
                    notes=[
                        "Skipped when the scene has no keyframes.",
                        "<b>OFF</b> disables the check.",
                    ],
                ),
            },
            {
                "check_default_materials": {
                    "after": "check_objects_below_floor",
                    "widget_type": "QCheckBox",
                    "group": "Materials & Paths",
                    "setText": "Check For Default Materials",
                    "setToolTip": TooltipFormat.fmt(
                        title="Check For Default Materials",
                        body="Fails the export when a mesh in the export set is on "
                        "Maya's fallback shader (<b>initialShadingGroup</b> / "
                        "lambert1), or on no shading group at all.",
                        notes=[
                            "Such a mesh still exports: it arrives as "
                            "'Default_Material' — untextured, and with no normal "
                            "map — so it renders wrong only in the deliverable.",
                            "Reports per SHAPE, so a per-face assignment that "
                            "leaves part of a mesh on the default is named too.",
                            "An ORIG shape (deformer / modeling history) listed "
                            "ahead of its transform's real shape ships that "
                            "transform on 'Default_Material' in the FBX; Fix Orig "
                            "Shapes repairs it before this check runs.",
                            "Assign a material, or drop the object from the export "
                            "set, to pass.",
                        ],
                    ),
                    "setChecked": True,
                },
                # Not a pipeline check: the pop in ``SceneExporter.perform_export``
                # turns this row into the flag that arms the POST-write pass
                # (:meth:`verify_deliverables`), the same idiom the Texture/Animation
                # Output modes ride. It lives here because it is a check in the
                # user's sense -- and because "Override Checks" should switch it off
                # with the rest -- but it never reaches the task dispatcher, and it
                # is the one entry in this map with no ``check_`` method behind it.
                "verify_deliverables": {
                    "after": "check_framerate",
                    "widget_type": "QCheckBox",
                    "group": "Deliverable (after the write)",
                    "setText": "Verify The Written File",
                    "setToolTip": TooltipFormat.fmt(
                        title="Verify The Written File",
                        body="Re-opens the FBX/GLB that just shipped and runs "
                        "pythontk's file-level gates over the bytes on disk — a "
                        "truncated container, a take the FBX dropped, a shot take "
                        "missing a channel or keyed short of its window (a node "
                        "Unity would play at its rest pose), a NaN that reached an "
                        "accessor, a clip whose span disagrees with its take.",
                        notes=[
                            "Reports only. The file is already written, so a failure "
                            "is logged per gate at ERROR and never unwrites the "
                            "deliverable or flips the export's verdict.",
                            "Off by default because it is the one pass that costs "
                            "time proportional to the FBX rather than the scene "
                            "(seconds and hundreds of MB of heap on a large file); "
                            "arm it for a delivery, not for every iteration.",
                            "Reads the FBX and the GLB independently, so a GLB-only "
                            "export never parses the temp FBX it is about to "
                            "discard.",
                        ],
                    ),
                    "setChecked": False,
                },
            },
        )
