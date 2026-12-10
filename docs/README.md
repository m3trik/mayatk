[![License: MIT + Commons Clause](https://img.shields.io/badge/License-MIT%20%2B%20Commons%20Clause-blue.svg)](https://github.com/m3trik/mayatk/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/mayatk.svg)](https://pypi.org/project/mayatk/)
[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Maya](https://img.shields.io/badge/Maya-2025+-orange.svg)](https://www.autodesk.com/products/maya/)
[![Tests](https://img.shields.io/badge/Tests-9780%20passed-brightgreen.svg)](../tests/)
![Platform](https://img.shields.io/badge/Platform-Windows%2C%20Linux-lightgrey.svg)

# mayatk

**A Python toolkit for building production tools in Maya.**

It gives a tool the behaviors `maya.cmds` lacks: OpenMaya edits that undo as one ordinary step, history deleted without unbinding a skin, values converted by the unit they were read in, previews that roll back on cancel, freezes and bakes that come off again, data a scene keeps and its exports carry, and a Maya of its own to drive from outside. On them it covers a production scene from the first polygon to the delivered file: modeling from radial arrays to deformation and traced images; UVs auto-unwrapped, packed and combined into atlases that restore exactly, and textures transferred between UV layouts without a bake; PBR materials built from map sets for each engine; lightmaps, light rigs and HDR worlds; procedural rigs and skinning; audio, cameras, color IDs and exploded views; diagnostics and QA, from a game-readiness audit against budgets to mesh and scene repairs; and export, with round trips to Blender, Unity, Marmoset, Substance, RizomUV and the browser.

Its [shot animation workflow](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_sequencer.md) runs from plan to engine. Shots come from a procedure's [build sheet](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_manifest.md) or from the animation itself, and one timeline edits them as shots, rippling each object's keys with its shot and holding the gaps, the scene's audio alongside. Keys are scaled, staggered, stashed for later and smart-baked onto a layer that comes off again, and each shot exports as a take Unity imports as a [named clip](https://github.com/m3trik/mayatk/blob/main/docs/reference/shot_export_unity.md).

Its [lightmaps](https://github.com/m3trik/tentacle/blob/main/docs/tools/lightmap_baker.md) bake Arnold bounce onto a second UV set with the material untouched, leave moving parts out, re-bake only what an edit changed, and bind themselves in Unity and the WebXR preview. Its [rigs](https://github.com/m3trik/tentacle/blob/main/docs/tools/articulated_rig.md) read a prop's hinges, swivels and slides from how its parts touch, and its skinning weights a chain along a curve so a twist doesn't pinch. Its [exporter](https://github.com/m3trik/tentacle/blob/main/docs/tools/scene_exporter.md) stops a bad delivery before a file is written and carries the scene's records in the FBX and the GLB, and its Blender round trip writes a native `.blend` with no Blender window and brings a Blender scene back with its rig and scene settings.

Each linked guide covers both hosts. Every [tentacle](https://github.com/m3trik/tentacle) tool is built from these parts, so a script can do whatever a panel does, and a tool of your own starts from the same place.

[blendertk](https://github.com/m3trik/blendertk) mirrors its API by name and behavior for Blender, and a [gate](https://github.com/m3trik/tentacle/blob/main/docs/PARITY_SURFACE.md) checks that every call the shared panels make resolves in both. Plain `maya.cmds` and OpenMaya, no PyMEL; Maya 2025 and later.

## What's in it

<!-- map:mayatk -->
<!-- Each package's docstring, written here by m3trik/scripts/sync_doc_blocks.py: edit it there, never here. -->
| Package | What it holds |
|:---|:---|
| `anim_utils` | Keys and curves, the shots system ([Shot Sequencer](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_sequencer.md), [Shot Manifest](https://github.com/m3trik/tentacle/blob/main/docs/tools/shot_manifest.md); [shots in the FBX, and in Unity](https://github.com/m3trik/mayatk/blob/main/docs/reference/shot_export_unity.md)), Smart Bake, Key Stash, blendshape animation, playblast |
| `audio_utils` | Audio clips mixed for the Time Slider's one slot, ffmpeg conversion, timeline-keyed events |
| `cam_utils` | Cameras, clip planes, view snapshots, visibility per camera |
| `core_utils` | Undo steps (OpenMaya edits included), working units, components, `AutoInstancer`, the MASH bridge, the scene audit, live preview |
| `display_utils` | Visibility and isolation, color ID, exploded view, viewport overlays |
| `edit_utils` | `Selection`, naming, primitives, snap, bevel, bridge, mirror, duplicate (linear, radial, grid), curtain rig, rack builder, LODs |
| `env_utils` | [Scene Exporter](https://github.com/m3trik/tentacle/blob/main/docs/tools/scene_exporter.md), FBX and USD, `MayaConnection`, scene files, workspace, namespace sandbox, references, hierarchy sync, the Blender and Unity bridges, the [live WebXR preview](https://github.com/m3trik/pythontk/blob/main/docs/reference/webxr_preview.md) |
| `light_utils` | [Lightmap Baker](https://github.com/m3trik/tentacle/blob/main/docs/tools/lightmap_baker.md), [light rigs](https://github.com/m3trik/tentacle/blob/main/docs/tools/light_rig.md), light layer baker, HDR manager, lights from geometry |
| `mat_utils` | `GameShader`, shader converter, Arnold preview, render effects (per-object opacity and highlight), shader templates, [emissive groups](https://github.com/m3trik/tentacle/blob/main/docs/tools/emissive_groups.md), the Marmoset and Substance bridges |
| `node_utils` | Nodes, attributes, deformer-safe history, the Channels engine, [scene data nodes](https://github.com/m3trik/mayatk/blob/main/docs/reference/data_nodes.md) |
| `nurbs_utils` | NURBS surfaces, `ImageTracer`, curve to tube |
| `render_utils` | Renderer switching and render settings |
| `rig_utils` | Controls, skinning, IK, tube, wheel, telescope and [shadow rigs](https://github.com/m3trik/tentacle/blob/main/docs/tools/shadow_rig.md), the [Articulated Rig](https://github.com/m3trik/tentacle/blob/main/docs/tools/articulated_rig.md) |
| `ui_utils` | `MayaUiHandler`, the marking-menu host, channel box, native menus, hotkey collision check, node icons |
| `uv_utils` | UV tools, [Texture Combine](https://github.com/m3trik/tentacle/blob/main/docs/tools/texture_combine.md) (atlas combine, UV and texture transfer), the RizomUV bridge |
| `xform_utils` | Transforms, reversible freeze, pivots, matrices, pivot watcher |
<!-- /map -->

## Install

<!-- embed:docs/USER_GUIDE.md#quick-start -->
<!-- Embedded from docs/USER_GUIDE.md#quick-start by m3trik/scripts/sync_doc_blocks.py: edit it there, never here. -->
```bash
pip install mayatk
```

Maya 2025 or later (Python 3.11+).
<!-- /embed -->

## For scripts and agents

Every class is at the package root (`mtk.SmartBake`), as are the `*_utils` classes' methods. Over MCP, an agent gets the same API: `api_search` finds a public function by its words, `api_describe` reads it, `maya_python_exec` runs code in a Maya the tooling launched (never one someone has open), and `maya_scene_view` shows the result.

```bash
pip install "pythontk[mcp]" mayatk
claude mcp add ops -- python -m pythontk ops mcp
claude mcp add ops-apply -- python -m pythontk ops mcp --apply
```

Other clients and the command line: the [agent setup](https://github.com/m3trik/m3trik/blob/main/docs/design/AGENT_INSTRUCTIONS.md#elsewhere).

## Links

- **[User guide](https://github.com/m3trik/mayatk/blob/main/docs/USER_GUIDE.md)**: the quick start, and scripting the tools without a guide of their own (Smart Bake, the scene audit, driving Maya from outside, the uitk editors).
- **[Every feature](https://github.com/m3trik/mayatk/blob/main/docs/reference/features.md)**: the whole list for both hosts, by package, with where each feature runs.
- **[blendertk's structure map](https://github.com/m3trik/blendertk/blob/main/docs/design/structure.md)**: each part of this package beside its Blender twin, and what is absent on either side.
- **[Contributing](https://github.com/m3trik/mayatk/blob/main/AGENTS.md)**, the **[changelog](https://github.com/m3trik/mayatk/blob/main/CHANGELOG.md)** and the **[issues](https://github.com/m3trik/mayatk/issues)**.

<!-- diagram:ecosystem/mayatk -->
<!-- Generated by m3trik/scripts/generate_readme_diagrams.py from the workspace's declarations: change those and re-run it, never this block. -->
<p align="center">
<a href="https://github.com/m3trik/m3trik#readme"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/m3trik/m3trik/main/docs/diagrams/ecosystem-mayatk-dark.svg"><source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/m3trik/m3trik/main/docs/diagrams/ecosystem-mayatk-light.svg"><img alt="mayatk (highlighted) in the ecosystem: uitk requires pythontk; unitytk requires pythontk; mayatk requires uitk; blendertk requires uitk; tentacle requires uitk; extapps requires uitk; tentacle installs mayatk as its [maya] extra; tentacle installs blendertk as its [blender] extra; tentacle opens extapps by name (its [apps] extra) and never imports it; mayatk and blendertk share a mirrored API. tentacle and extapps are products, which nothing imports." src="https://raw.githubusercontent.com/m3trik/m3trik/main/docs/diagrams/ecosystem-mayatk-light.svg" width="781"></picture></a>
</p>
<!-- /diagram:ecosystem/mayatk -->

## License

MIT with the [Commons Clause](https://commonsclause.com/): see [LICENSE](https://github.com/m3trik/mayatk/blob/main/LICENSE). Free to use, modify and share, including in paid production work; what it forbids is selling mayatk, or a product or service whose value comes mainly from it. The Blender-side scripts under `env_utils/blender_bridge/templates/` are plain MIT, since code that runs inside Blender must be GPL-compatible.
