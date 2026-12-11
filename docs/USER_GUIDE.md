# mayatk user guide

Installing mayatk, calling it from a script, and the tools that have no guide of their own.

## Quick start

```bash
pip install mayatk
```

Maya 2025 or later (Python 3.11+).

## Calling it

```python
import mayatk as mtk

@mtk.undoable                                  # one undo step
def tidy(objects):
    with mtk.Units.working_as("cm", "deg"):   # whatever units the scene works in
        mtk.freeze_transforms(objects)
```

Every class is at the package root, and so are the `*_utils` classes' methods: `mtk.freeze_transforms` is `mtk.XformUtils.freeze_transforms`, and the class-qualified form never collides. Find any public name with `python -m pythontk ops run api.search "query=<words>"`, or `api_search` over MCP (the [agent setup](https://github.com/m3trik/m3trik/blob/main/docs/design/AGENT_INSTRUCTIONS.md#elsewhere)).

## Smart Bake

`SmartBake` finds what drives each channel (constraints, set-driven keys, expressions, IK, an `offsetParentMatrix` network) and bakes only those, onto an override layer, leaving keyed channels alone. The time range comes from the drivers' own animation. The scene keeps a record of the bake, so it can be taken back even after the scene is saved and reopened.

```python
result = mtk.SmartBake(optimize_keys=True).execute()   # every DAG transform; objects=[...] narrows it
mtk.SmartBake.restore()                                # the drivers resume
```

## Scene audit

The audit counts rendered and unique triangles (every instance counted), draw calls and each material's texture cost (a GPU estimate), and lists what to fix first, the top contributors, missing textures and leftover UV snapshots. `adaptive=True` budgets each object by its size (the Adaptive, Game Ready profile).

```python
mtk.SceneAnalyzer.run_audit(adaptive=True)                 # the report, in the Script Editor
text = mtk.SceneAnalyzer.format_audit_text(scope="all")    # {section: text}
html = mtk.SceneAnalyzer.format_audit_html(scope="all")    # {section: html}
```

It is the report behind tentacle's Get Scene Info; blendertk's `SceneAnalyzer` gives the same report from a Blender scene.

## Driving Maya from outside

`MayaConnection` launches and runs a Maya from any Python process:

```python
from mayatk import MayaConnection

conn = MayaConnection.get_instance()
conn.connect()                      # launches a new Maya on a free port
conn.execute("import maya.cmds as cmds; cmds.polySphere()")   # runs in that Maya, not yours
```

By default every `connect()` launches a new instance, so a session someone has open is never touched.

## Live WebXR preview

`mtk.WebXrPreview().push()` converts the selection to glTF and publishes it to a loopback server, so a tab left open, including one in a PC-tethered headset, swaps to the new version on its next poll. Baked lightmaps and the scene's records ride along. What it builds and what survives the trip: [Live WebXR preview](https://github.com/m3trik/pythontk/blob/main/docs/reference/webxr_preview.md) (pythontk).

## uitk editors

`MayaUiHandler` opens a [uitk](https://github.com/m3trik/uitk) editor (`ui_browser`, `style_editor`, `icon_editor`, `shortcut_editor`, `global_shortcuts`, `preset_editor`) from a shelf button or a script:

```python
mtk.MayaUiHandler.instance().editors.show("ui_browser")
```

## More building blocks

- `Preview`: uitk's `PreviewController` bound to a Maya scene session. A tool shows its result live, rolls it back on cancel and replays it on commit as one undo step.
- `NamespaceSandbox`: imports files into disposable namespaces for analysis or object swapping, and cleans them up.
- `HierarchySync`: compares a working scene with a reference and repairs it: creates stubs, quarantines extras, fixes fuzzy renames and reparents.
- `TubeRig`, `WheelRig`, `ShadowRig`: FK, spline-IK or anchor chains from a mesh's centerline, expression-driven wheel rotation, and fake contact shadows.

## Links

- **[Front page](README.md)**: what mayatk is, its packages, and each tool's guide.
- **[blendertk's structure map](https://github.com/m3trik/blendertk/blob/main/docs/design/structure.md)**: each part of this package beside its Blender twin, and what is absent on either side.
- **[Test suite](../tests/README.md)**: how the tests run, in a Maya of their own.
