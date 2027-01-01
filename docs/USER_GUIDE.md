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

## Scene audit

The audit counts rendered and unique triangles (every instance counted), draw calls and each material's texture cost (a GPU estimate), and lists what to fix first, the top contributors, missing textures and leftover UV snapshots. `adaptive=True` budgets each object by its size (the Adaptive, Game Ready profile).

```python
mtk.SceneAnalyzer.run_audit(adaptive=True)                 # the report, in the Script Editor
text = mtk.SceneAnalyzer.format_audit_text(scope="all")    # {section: text}
html = mtk.SceneAnalyzer.format_audit_html(scope="all")    # {section: html}
```

It is the report behind tentacle's Get Scene Info; blendertk's `SceneAnalyzer` gives the same report from a Blender scene.

## Driving Maya from outside

Code run from any Python process gets a new, headless Maya that ends with it, and hands back a value. A session someone has open is never touched:

```python
import pythontk as ptk
from mayatk import MayaSceneFiles

maya = MayaSceneFiles.operation_host()
done = ptk.PythonConsole.run_in(maya, "import maya.cmds as cmds; cmds.ls(type='mesh')", ["C:/in/shot.ma"], host="maya")
print(done.result["value"] if done.ok else done.error)   # the last expression's value, or the traceback
```

What headless Maya cannot do (panels, playblasts, the viewport) runs the same way in a whole Maya, from `MayaWindowSceneFiles.operation_host()`: out of sight on Windows, or on screen with `show=True`.

An external editor reaches your own session through its command ports. In a `userSetup.py`, each Maya opens a pair of its own (7001 for MEL and 7002 for Python, or the next free ones, named in the window title):

```python
from mayatk import CommandPorts

CommandPorts.open_available()
```

## The Blender bridge

`BlenderBridge` sends the selection to a fresh Blender, or writes a `.blend` with no Blender window; `BlenderSceneImport` brings a Blender scene in the other way. A script the bridge runs may name a tool of its own (`# Tool:` in its header): `BlenderLightmapBake` is the lightmap bake's. Each side reads the other's own scene file: Blender a Maya `.ma`, Maya the `.ma` made from a `.blend`, with no FBX between them.

```python
import mayatk as mtk

mtk.BlenderBridge().send()                                # the selection, in a fresh Blender
mtk.BlenderBridge().save_as("C:/out/asset.blend")         # the whole scene as a .blend
mtk.BlenderSceneImport().import_scene("C:/in/shot.blend")
mtk.BlenderLightmapBake().bake()                          # this scene's lightmaps, baked in Blender and wired back
mtk.BlenderBridge().check_trip()                          # what a trip to Blender and back changed, each by kind
```

A `.blend` opens with no Blender on the computer: Blender's own Python module reads it, downloaded once (about 350 MB) by `mtk.BlenderSceneImport().module.fetch()`, which installs no application. Where blendertk is not here, `.toolkit.fetch()` brings it the same way. Where a Blender is installed, that one reads it. Each conversion stands alone: the `.blend` arrives as the scene it is, with nothing kept of a Maya scene it once came from. A scene that already holds work keeps its frame rate, and what comes in keeps its speed, each key at the second it had.

`import_scene("C:/in/prop.glb")` takes a glTF too (`.glb`, `.gltf`), with no Blender: meshes, joints and skins, morph targets, materials with their maps, lights, cameras and levels of detail. Its clips play on one time line; one that keys the same channels differently waits in the Key Stash. One compressed with Draco is refused by name.

An FBX or a USD is Maya's own to read and needs no bridge: `mtk.SceneImport().import_scene("C:/in/prop.fbx")`. `BlenderSceneImport` takes those files too and hands them to it.

From a command line, one file in and one out: `mayapy -m mayatk shot.blend shot.ma` (`BlenderSceneImport().convert_file`). `--rig-mode rig` keeps its rigs as rigs, and `--fetch` downloads what reading it needs and this computer lacks. The File Converter panel lists the same conversion, `.blend` to `.ma`. blendertk has the same [the other way](https://github.com/m3trik/blendertk/blob/main/docs/USER_GUIDE.md#the-maya-bridge).

## Live WebXR preview

`mtk.WebXrPreview().push()` converts the selection to glTF and publishes it to a loopback server, so a tab left open, including one in a PC-tethered headset, swaps to the new version on its next poll. Baked lightmaps and the scene's records ride along. What it builds and what survives the trip: [Live WebXR preview](https://github.com/m3trik/pythontk/blob/main/docs/reference/webxr_preview.md) (pythontk).

## uitk editors

`MayaUiHandler` opens a [uitk](https://github.com/m3trik/uitk) editor (`ui_browser`, `style_editor`, `icon_editor`, `shortcut_editor`, `marking_menu_shortcuts`, `preset_editor`) from a shelf button or a script:

```python
mtk.MayaUiHandler.instance().editors.show("ui_browser")
```

## More building blocks

- `Preview`: uitk's `PreviewController` bound to a Maya scene session. A tool shows its result live, rolls it back on cancel and replays it on commit as one undo step.
- `NamespaceSandbox`: imports the objects you name from a file into a disposable namespace, and cleans it up.
- `HierarchySync`: compares a working scene with a reference and repairs it: creates stubs, quarantines extras, fixes fuzzy renames and reparents.
- `TubeRig`, `WheelRig`, `ShadowRig`: FK, spline-IK or anchor chains from a mesh's centerline, expression-driven wheel rotation, and fake contact shadows.

## Links

- **[Front page](README.md)**: what mayatk is, its packages, and each tool's guide.
- **[blendertk's structure map](https://github.com/m3trik/blendertk/blob/main/docs/design/structure.md)**: each part of this package beside its Blender twin, and what is absent on either side.
- **[Test suite](../tests/README.md)**: how the tests run, in a Maya of their own.
