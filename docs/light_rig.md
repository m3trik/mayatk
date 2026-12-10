# Light Rigs

The panel's `?` holds the short form, and links the [Light Rigs guide](https://github.com/m3trik/tentacle/blob/main/docs/tools/light_rig.md):
what sets it apart, at a glance. This page is the complete reference.

Save the lights in a scene as a named **rig**, swap the scene between rigs, and restore any one of them exactly.
Engine: `ptk.LightRig`, written once and bound to Maya by `mtk.LightRig` ([`light_utils/light_rig.py`](../mayatk/light_utils/light_rig.py): `MayaLightRigHost` and Maya's tables) and to Blender by `btk.LightRig`; panel: tentacle's Light Rigs tool (`slots/tools/light_rig.py` + `ui/tools/light_rig.ui`), opened from its Lighting menu (**Light Rigs**).

## What a rig is

A rig is **the lights under one scene group** (the rig group, e.g. `MOODY_LIGHTS`), plus the **plugs it overrides** on nodes it does not own -- office lights turned off, a material's emission.

- Applying a rig replaces the lights under its group and sets its overrides. The group keeps its parent, so a rig parked under a group the exporter skips (`TEMP`) stays there.
- A light outside the group is never deleted.
- An override wins wherever the rig is applied: on a driven plug (an office's emission fed by its texture's alpha, where the rig was made with it constant) the connection is broken and reported, and **Swap Back** and undo reconnect it. A locked plug is left alone and reported.
- One undo reverts the whole swap.

## The library

Rigs are JSON presets in `ptk.LightRigPayload.library()` (`UserConfig.user_config_root()/light_rigs`, under no package), so every scene, host and tool -- the look match included -- shares one library. An older `mayatk/light_rigs` folder is copied in on first use.

Each rig's sidecar holds its metadata:

| Key | Holds |
|---|---|
| `description` | Free text |
| `parent` | The rig it was saved from |
| `group` | The rig group |
| `lights` | Light count |
| `read_only` | Locked: it cannot be saved over, renamed or deleted |

## The scene record

Which rig each group holds lives in the scene's private `ptk.SceneRecords.LIGHT_RIGS` record (on `data_internal`), never on the group. A node attribute would ride every FBX as a user property. Per group, the record holds:

| Key | Holds |
|---|---|
| `rig` | The rig's name |
| `print` | Its fingerprint when it went in: what *edited since* compares |
| `extras` | The overrides and carried sections it went in with |
| `previous` | The rig the last swap replaced: what **Swap Back** returns to |

The record belongs to its scene, so Swap Back never rebuilds another scene's rig.

## Payload (version 2)

```json
{"version": 2,
 "group": "MOODY_LIGHTS",
 "source": {"host": "maya", "version": "5.4.5", "table": 1},
 "lights": [{"name": "L_KEY", "type": "SphereLight",
             "translate": [0.0, 1.2, 0.8], "rotateXYZ": [-35.0, 0.0, 0.0], "visible": false,
             "intensity": 0.0012, "exposure": 12.0, "color": [1.0, 0.8, 0.6], "normalize": true,
             "radius": 0.05, "shaping:cone:angle": 20.0,
             "attrs": {"maya": {"penumbraAngle": 5}},
             "user_attrs": {"geoLightSource": {"type": "string", "value": "LAMP_A"}}}],
 "existing": {"LIGHT_A_areaLight": {"intensity": 0.0}},
 "materials": {"MAT_ROOM": {"emissive_intensity": 0.05}},
 "fixtures": [{"name": "DESK_LAMP", "mode": "lamp",
               "meshes": ["DESK_LAMP_bulb"], "lamps": {"DESK_LAMP_light": 4.0}}]}
```

- **A light is its statement** (`ptk.LightRigStatement`, a `ptk.LightStatement`): its type and inputs in UsdLux's terms -- intensity in nits through the measured light factor table (`ptk.LightFactors`), color linear Rec.709, sizes in meters, `shaping:cone:angle` the half angle -- read and built by `mtk.LightStatements`, the adapter the Blender bridge uses too. What only Maya states rides `attrs["maya"]`; another host's `attrs` are named in the report and not built.
- **Where it stands**: `translate` in meters, +Y up, `rotateXYZ` in degrees (XYZ order), the light emitting along its local -Z, whatever units and up axis the scene works in. A rig saved in Blender is the same light here.
- **`source`** names the host and renderer version whose adapter wrote the rig, and the factor table's version.
- **`save`** names what a statement does not hold: a light it cannot state is left out, and a light's filters (an `aiGobo`) are not carried.
- **Overrides** (`existing`, `materials`) set plugs by name in Maya's own terms, a length in centimeters and an angle in degrees whatever units the scene works in. A driver an override took over is reconnected in the scene's own units: Maya sizes the unit conversion it inserts from them.
- **Other top-level keys** (`viewer`, ...) are carried through untouched, for the tools that write them.
- **A newer `version`** is refused.
- **`fixtures`** (`ptk.LightRigFixture`): how each light fixture of the scene lights the room, exactly one way -- `glow` (its emission is seen and lights nothing), `emissive` (its emission lights the room) or `lamp` (its lamps light it, each at its intensity). `normalize` turns a mode into `existing` overrides on the fixture's meshes (`aiVisibleInDiffuseReflection` / `aiVisibleInDiffuseTransmission`) and lamps (on at their intensity, or 0); an override the rig names outright wins.
- **An Arnold bridge's emission** overridden by a rig lands on the material the bridge follows (`ArnoldBridge.authored_plug`), what the export ships. Where the rig names that material too, its own value wins and the difference is reported.

**Version 1.** A rig saved before (`"version": 1`: Maya's attributes by name and `pos`/`rot` in centimeters and degrees, or the look-match spelling: `spot`, `cone`, `kelvin`, `aim`...) is upgraded as it is read (`ptk.LightRigPayload.upgrade`), as the host that saved it built it: its `host` key, its light types or its source tool name the host. The upgrade's notice comes first in Apply's report and is logged once; the library file becomes version 2 when the rig is saved. A light the statement cannot hold (a look-match `gobo`, a key no host reads) is left out, and named in the notice; a layer of nothing but such lights is not built.

## API (scripts and agents)

```python
import mayatk as mtk

rig = mtk.LightRig(group="MOODY_LIGHTS")
rig.save("moody_v1", description="first pass")   # the scene's rig -> the library
rig.names()                                       # saved rigs
report = rig.apply("moody_v2")                    # swap; report["skipped"], ["notices"]: left out, noted
rig.compare("moody_v1")                           # what applying it would change, one line each
rig.applied()                                     # ("moody_v2", edited_since)
rig.swap_back()                                   # back to moody_v1; again to toggle
rig.capture()                                     # the scene's rig as a payload
mtk.LightRig.diff(a, b)                           # payload vs payload; orientations compared, not Euler triples
```

`apply` also takes a payload dict (`rig.apply(payload, snapshot=False)` for a build that keeps the current swap-back state).

## Panel

The dropdown is the library: picking a rig only shows it.

| Control | Does |
|---|---|
| **Apply** | Puts the picked rig in the scene |
| **Swap Back** | Returns to the rig that Apply replaced |
| **＋** | Saves the scene's rig (name, description, group) |
| **The menu button** | Rename, duplicate, edit description, lock or unlock, compare with the scene, delete. A double-click renames |

The footer names the rig in the scene and flags it when it has been edited since.
