# !/usr/bin/python
# coding=utf-8
"""Maya's half of a lightmap bake run in Blender: the tool the bake's script names.

The bridge is the vehicle: it writes the scene, runs ``templates/bake_lightmaps.py``
in a headless Blender and hands back what the run wrote. Everything the bake itself
asks of Maya is here, as the :class:`~pythontk.ScriptTool` that script names in its
header (``# Tool: lightmap``, a row of ``BlenderBridge.TOOLS``):

- :meth:`BlenderLightmapBake.produce` -- what a bake sends: a still of the meshes a
  map can reach, the scene's lights beside them, and what its script is told beside
  the scene (which lights light it, the sky dome as its world, the meshes that get
  no map).
- :meth:`BlenderLightmapBake.land` -- the return (``ptk.LightmapReturn``) wired into
  this scene: each mesh's layout written, each map recorded alongside the existing
  materials, the probe recorded.
- :meth:`BlenderLightmapBake.bake` -- the two as one call.

``import maya.cmds`` is deferred, so resolving the package surface never needs a
running Maya.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pythontk as ptk

from mayatk.env_utils.blender_bridge._blender_bridge import BlenderBridge

__all__ = ["BlenderLightmapBake"]

# The bake's settings, each with its value: what its script is rendered with, and what
# the rows a panel shows for them (``blender_lightmap_parameters``) read as defaults.
# They are here, with no Qt, so a run that has none still knows them; the bridge
# gathers them from its table of tools (``ptk.ScriptTools.defaults``) and states none.
DEFAULTS: Dict[str, Any] = {
    # These ARE blendertk ``LightmapBaker``'s own dials, one for one with its panel
    # (Quality, Packing, Processor, Resolution + Denoise, Samples + Adaptive, Bounces,
    # output dir + Beside Textures, name affix), because the recipe drives that exact
    # baker -- see ``blender_lightmap_parameters.py`` for why the lighting rows beside them are NOT
    # baker settings. Quality is a named preset (``LightmapBaker.preset_store``) and
    # RESOLUTION / SAMPLES / BOUNCES override it -- 0 (-1 for Bounces, where 0 is a
    # real depth) means "use the preset", the headless equivalent of the panel's
    # preset filling its dials.
    # DEVICE "AUTO" is the GPU wherever it pays: every bake op rebuilds its Cycles
    # session, and on the GPU that setup+teardown (~0.35 s/object, measured) outweighs
    # a small tile's render, so tiny bakes go to the CPU (TextureBaker.GPU_MIN_WORK).
    "LIGHTMAP_QUALITY": "mobile",
    "LIGHTMAP_RESOLUTION": 0,
    "LIGHTMAP_SAMPLES": 0,
    "LIGHTMAP_BOUNCES": -1,
    # Cycles' own default, and how every bridge bake ran before the switch existed
    # (a factory scene samples adaptively). blendertk's TextureBaker has the numbers.
    "LIGHTMAP_ADAPTIVE": True,
    # Atlas, as on both Lightmap Baker panels: a material carries ONE lightmap in any
    # engine, and a send is a whole module rather than one selected mesh.
    "LIGHTMAP_PACKING": "atlas",
    # The name the bridge used to hard-code, now the field's default rather than its
    # only value (composite ``affix`` kind: {"text", "mode"}).
    "LIGHTMAP_AFFIX": {"text": "_Lightmap", "mode": "suffix"},
    "LIGHTMAP_DENOISE": True,
    "LIGHTMAP_DEVICE": "AUTO",
    # Off, as on both panels: each map in its material's texture folder is opt-in.
    "LIGHTMAP_BESIDE_TEXTURES": False,
    # On, as on both panels: the bake also captures the room it lit as a reflection
    # probe, which comes home beside the maps and is recorded in this scene.
    "LIGHTMAP_REFLECTION_PROBE": True,
    # The Lightmap Baker panels' three lighting switches, same meaning: every scene
    # light crosses (off: only the lights inside the send), the sky dome by its own
    # switch, and the hidden ones switched on for the bake (off by default).
    "INCLUDE_SCENE_LIGHTS": True,
    "INCLUDE_ENVIRONMENT": True,
    "INCLUDE_HIDDEN_LIGHTS": False,
    "ENVIRONMENT_HDR": "",
    "WORLD_STRENGTH": 0.35,
    # Arnold's weight: ArnoldBridge wires an emissive map at emission 1, so a Cycles
    # bake at 1.0 lights the room as Maya's own baker does (2.0 doubled it).
    "EMISSION_STRENGTH": 1.0,
    "SCENE_LIGHT_STRENGTH": 1.0,
    "LIGHTMAP_DIR": "",
}


class BlenderLightmapBake:
    """The lightmap bake in Blender, on Maya's side: a :class:`~pythontk.ScriptTool`.

    Made for the bridge that runs its script, whose writer and logger it works
    through; ``BlenderLightmapBake()`` makes a bridge of its own::

        mtk.BlenderLightmapBake().bake()                  # this scene, lit
        mtk.BlenderLightmapBake().bake(objects=selection)
    """

    #: The name its script asks for it by (``BlenderBridge.TOOLS``).
    NAME: str = "lightmap"
    #: The script that bakes: ``templates/bake_lightmaps.py``.
    TEMPLATE: str = "bake_lightmaps"
    #: Its settings, each with its value (what a :class:`~pythontk.ScriptTool` may bring).
    DEFAULTS: Mapping[str, Any] = DEFAULTS

    def __init__(self, bridge: Optional[BlenderBridge] = None):
        self.bridge = BlenderBridge() if bridge is None else bridge
        self.logger = self.bridge.logger

    # ------------------------------------------------------------------ its settings
    @classmethod
    def rows(cls) -> Dict[str, Any]:
        """The rows a panel shows for its settings (``blender_lightmap_parameters.PARAMS``).
        Imported on use: a row is uitk's, and the tool imports without it."""
        from mayatk.env_utils.blender_bridge import blender_lightmap_parameters as _rows

        return _rows.PARAMS

    @classmethod
    def tokens(cls, values: Mapping[str, Any]) -> Dict[str, str]:
        """The two tokens its script reads that no row holds: ``LIGHTMAP_PREFIX`` and
        ``LIGHTMAP_SUFFIX``, each as a Python literal. Needs no Qt.

        ``LIGHTMAP_AFFIX`` is a composite (``{"text", "mode"}``) and a row of its kind
        substitutes the SPELLING ALONE -- by design, since most scripts only want the
        string -- so a mode the artist pinned would not survive the crossing and a
        "Prefix" would silently bake as Auto. Resolved here through the same
        ``ptk.StrUtils.split_affix`` the Lightmap Baker panel's field uses, so the two
        spellings of that rule cannot drift; the script receives the answer rather
        than the question. ``suffix`` is the side a spelling that does not say falls
        to: a lightmap follows the texture-set convention (``<object>_Lightmap``).
        """
        if "LIGHTMAP_AFFIX" not in values:
            return {}
        said = values["LIGHTMAP_AFFIX"]
        text, mode = (said.get("text"), said.get("mode")) if isinstance(said, Mapping) else (said, None)
        prefix, suffix = ptk.StrUtils.split_affix(str(text or ""), mode=mode or "auto", default="suffix")
        return {"LIGHTMAP_PREFIX": repr(prefix), "LIGHTMAP_SUFFIX": repr(suffix)}

    # ------------------------------------------------------------------ the tool
    def produce(self, objects: Sequence[str], request) -> Optional["ptk.Payload"]:
        """What a bake sends: a still of what a map can reach (:meth:`_bake_set`), the
        scene's lights beside it where they are asked for, and what the script is told
        beside the scene (:meth:`_bake_sections`). ``None`` where there is nothing to
        bake, said here."""
        objects = self._bake_set(objects, request.params)
        if not objects:
            return None
        asked = self.bridge.merge_params(request.params)
        lit = asked["INCLUDE_LIGHTS"] and asked["INCLUDE_SCENE_LIGHTS"]
        return self.bridge.scene_payload(
            objects,
            request,
            still=True,
            beside=(lambda sent: self._lights_beside(sent)) if lit else None,
            told=lambda sent, reading: self._bake_sections(sent, asked, reading),
        )

    def land(self, result, objects, payload, request):
        """The bake's return leg: the return manifest wired into this scene
        (:meth:`reassemble`), what was wired added to the result as ``reassembled``
        (``{object: map}``). ``request.extras['reassemble']`` opts out, for a bake
        run purely for its maps.

        It stops at committed scene state -- deliberately. Viewing the result is the
        WebXR Preview button's job, and that button already self-feeds off the commit
        (a fresh export carries ``lightmaps``, which ``apply_glb_lightmaps`` binds
        during FBX -> GLB). Chaining a browser push from here would couple a scene
        operation to a network service for no gain: the same click works before the
        bake, after it, and after a manual edit, with one code path.
        """
        if result and result.get("output") and request.get("reassemble", True):
            result["reassembled"] = self.reassemble(result["output"], objects)
        return result

    # ------------------------------------------------------------------ what a bake sends
    def _bake_set(self, objects: Sequence[str], params: Dict[str, Any]) -> List[str]:
        """What of *objects* a bake sends, none where it has nothing to bake (said here,
        as Maya's own baker says it); sets the folder its maps go to in *params*.

        The maps become textures this scene reads, so they may never stay in tracked temp,
        where an age sweep deletes them. A panel hands its widget's "", which means "unset"
        as no key does. They go to the session folder standing in for the folder itself, as
        every Maya bake's do: the files a saved scene reads change only when it is saved
        (``LightmapRecords._stage``; :meth:`_clear_of_strangers` names them against the
        folder itself).
        """
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        folder = params.get("LIGHTMAP_DIR") or self._default_lightmap_dir(objects)
        params["LIGHTMAP_DIR"] = LightmapRecords._pending().folder(folder) if folder else folder
        objects = self._bakeable(objects)
        refusal = self._all_excluded(objects) if objects else "Nothing to bake: all of the send is hidden."
        if refusal:
            self.logger.error(refusal)
            return []
        return objects

    def _lights_beside(self, objects) -> List[str]:
        """The scene's lights outside *objects*, by their shapes alone: Maya then writes each
        with the transforms above it, and nothing else that hangs there."""
        import maya.cmds as cmds

        from mayatk.light_utils._light_utils import LightUtils

        under = tuple(f"{path}|" for path in self._subtree(objects))
        stated = ptk.LightFactors.lights("maya")
        return [s for s in LightUtils.all_lights() if cmds.nodeType(s) in stated and not s.startswith(under)]

    def _bake_sections(self, objects, asked: Mapping[str, Any], reading: "ptk.MaReading") -> Dict[str, Any]:
        """What a bake is told beside the scene: which lights light it, switched on as asked,
        the sky dome as its world, and which meshes get no map."""
        said = ptk.HandoffManifest

        hidden = bool(asked["INCLUDE_HIDDEN_LIGHTS"])
        sections: Dict[str, Any] = {said.LIGHTMAP: self._manifest_lightmap(self._subtree(objects))}
        if asked["INCLUDE_LIGHTS"]:
            sections[said.LIGHTS] = self._contributing_lights(reading.lights(), include_hidden=hidden)
        if asked["INCLUDE_ENVIRONMENT"]:
            sections[said.WORLD] = self._manifest_world(include_hidden=hidden)
        return sections

    def _manifest_lightmap(self, transforms: List[str]) -> Dict[str, Any]:
        """``{"exclude": [...], "claims": {...}}`` -- what the Blender bake must know, each
        node by its long name here: the template has the object made of each.

        * ``exclude``: the sent meshes in the scene's :class:`LightmapExcludeSet`. They
          still cross -- they shadow and bounce light like any mesh in the send -- and the
          template gives them no map, as :meth:`LightmapBaker.bake_targets` does here.
        * ``claims``: :meth:`LightmapRecords.claims`, the file names this scene's markers
          read and who reads them, so the bake never writes over a map an object it is not
          re-baking still reads -- a partial re-bake of a shared texture set, a map beside
          other textures (Beside Material Textures). The factory Blender the bake runs in
          holds no markers, so without this it saw no claims at all.

        Parameters:
            transforms: The sent transforms, descendants included.
        """
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet
        from mayatk.mat_utils.texture_baker import TextureBaker

        excluded = set(LightmapExcludeSet.meshes())
        return {
            "exclude": sorted(mesh for mesh in TextureBaker.resolve_meshes(transforms) if mesh in excluded),
            "claims": {file_name: sorted(readers) for file_name, readers in LightmapRecords.claims().items()},
        }

    def _clear_of_strangers(self, mapping: Dict[str, str]) -> Dict[str, str]:
        """*mapping* with each returned map that waits in the session
        (``LightmapRecords._stage``) moved off a name its home folder holds for
        another scene -- a file there nothing here reads and this scene did not
        write (``LightmapRecords.strangers``' rule). Blender named the maps in
        the session folder, which holds no such file, from the claims alone;
        the save would otherwise put a map over it. Touches no mesh, so the
        return leg runs it while vetting, before any UV is written; a map
        that cannot be moved (the folder unreadable, the file held open) keeps
        its path, warned -- never an error that costs the rest."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        pending = LightmapRecords._pending()
        claims = LightmapRecords.claims()
        writers = LightmapRecords._writers()
        moved: Dict[str, str] = {}
        taken: set = set()
        out: Dict[str, str] = {}
        for obj, path in mapping.items():
            if path not in moved:
                moved[path] = path
                home = pending.home(path)
                key = os.path.basename(home).lower()
                if (
                    pending.holds(path)
                    and os.path.isfile(home)
                    and key not in claims
                    and not LightmapRecords.wrote(key, writers)
                ):
                    folder = os.path.dirname(home)
                    stem, ext = os.path.splitext(os.path.basename(home))
                    try:
                        held = os.listdir(folder) + os.listdir(os.path.dirname(path))
                        free = ptk.FileUtils.unique_path(
                            folder, stem, ext, taken, claims=held + list(claims)
                        )
                        target = pending.stage(free)
                        os.replace(path, target)
                        moved[path] = target
                    except OSError as error:
                        self.logger.warning(
                            f"{os.path.basename(path)}: not moved off another "
                            f"scene's {home!r} ({error}); the next save would "
                            "write over that file."
                        )
            out[obj] = moved[path]
        return out

    def _contributing_lights(
        self, lights: List[Dict[str, Any]], include_hidden: bool = False
    ) -> List[Dict[str, Any]]:
        """*lights* less the ones that cannot light anything, said out loud.

        The BAKE's rule, and only the bake's: a light that is hidden or at
        intensity 0 contributes nothing, so sending it would cost a record and
        buy nothing. It lives here rather than in the reading
        because the same light is authored CONTENT to a scene transfer, which
        reads the same records and must keep it (CHANGELOG 2026-09-17).

        *include_hidden* is the bake's Include Hidden Lights: a hidden light at
        a non-zero power is kept, and crosses switched ON (its ``hidden`` key
        dropped); one at zero power still lights nothing.

        The warning is the load-bearing part: at info it sits below the default
        handler, and a rig whose lights all sit under one hidden group bakes dark
        with the explanation filtered out of the log. Same level, and for the
        same reason, as the hidden-mesh gate in :meth:`_bakeable`.
        """
        transfer = ptk.LightTransfer
        kept = []
        for entry in lights or []:
            if entry.get(transfer.HIDDEN):
                light = entry[transfer.LIGHT]
                power = ptk.LightStatement.level(light.get("intensity", 1.0), light.get("exposure", 0.0))
                if include_hidden and power != 0.0:
                    entry = {k: v for k, v in entry.items() if k != transfer.HIDDEN}
                else:
                    self.logger.warning(
                        "Light %s is hidden or at intensity 0; not sent.",
                        transfer.spelled(entry[transfer.PATH]),
                    )
                    continue
            kept.append(entry)
        return kept

    #: ``aiSkyDomeLight.format`` for a latitude-longitude image: the one panorama
    #: layout a Blender world (an equirect Environment Texture) reads.
    _DOME_LATLONG: int = 2

    def _manifest_world(self, include_hidden: bool = False) -> Optional[Dict[str, Any]]:
        """The scene's sky dome as the bake's world, or None.

        ``{name, hdri | color, strength, center, axis_up}``. A dome is not a light
        OBJECT in Blender -- it is the world, which the bake template lights
        through ``MayaSceneImport.apply_world``, where an explicit Environment
        HDRI still wins. Read scene-wide, unlike the lights: the
        environment surrounds whatever is sent, and
        :meth:`LightUtils.environment_lights` is its one enumeration -- the Arnold
        baker's Include Environment toggle reads the same set.

        - ``hdri``: the file feeding ``color``, resolved the way Maya resolves it
          and checked here, since a missing image would raise on the far side
          minutes into the bake. Untextured, the flat ``color`` travels instead.
        - ``strength``: ``intensity * 2**aiExposure``. A world is radiance on both
          sides, so it maps 1:1, with no wattage anchor.
        - ``center``: the world direction the image's center (latlong u = 0.5)
          faces, in the scene's axes (``axis_up``, its up axis) -- the dome's
          local +Z, measured with kick against a u-ramp. A direction rather than
          a rotation, so the side that owns Blender's panorama convention
          converts it.

        None, having said why, when there is no dome, or the dome is switched off,
        is not a latlong, is fed by something other than an image, or reads an
        image that is not there. *include_hidden* (the bake's Include Hidden
        Lights) takes a hidden dome at a non-zero intensity as on.
        """
        import maya.cmds as cmds

        from mayatk.light_utils._light_utils import LightUtils
        from mayatk.mat_utils._mat_utils import MatUtils

        domes = LightUtils.environment_lights()
        lit = [
            shape
            for shape in domes
            if LightUtils.light_contributes(shape)
            or (include_hidden and LightUtils.exposed_intensity(shape) != 0.0)
        ]
        if not lit:
            if domes:
                self.logger.warning(
                    "Sky dome %s is hidden or at intensity 0; the bake gets no "
                    "world from it.",
                    ", ".join(dome.rsplit("|", 1)[-1] for dome in domes),
                )
            return None
        shape = lit[0]
        transform = (cmds.listRelatives(shape, parent=True, fullPath=True) or [shape])[
            0
        ]
        name = transform.rsplit("|", 1)[-1]
        if len(lit) > 1:
            self.logger.warning(
                "%d sky domes are on; Blender has one world, so the bake's is %s.",
                len(lit),
                name,
            )
        if int(cmds.getAttr(f"{shape}.format")) != self._DOME_LATLONG:
            self.logger.warning(
                "Sky dome %s is not a latlong image, the one panorama layout a "
                "Blender world reads; the bake gets no world from it.",
                name,
            )
            return None

        matrix = cmds.xform(transform, query=True, matrix=True, worldSpace=True)
        length = math.sqrt(sum(v * v for v in matrix[8:11])) or 1.0
        center = [v / length for v in matrix[8:11]]
        # Read off the dome's UP axis (its local Y, the image's up) against the
        # scene's: the record carries only where the center faces, so a roll
        # about that direction keeps ``center`` level while Arnold renders the
        # horizon tilted, and an upside-down dome keeps it level with its sky
        # rendered below.
        up = cmds.upAxis(query=True, axis=True).upper()
        up_length = math.sqrt(sum(v * v for v in matrix[4:7])) or 1.0
        if matrix[4 + "XYZ".index(up)] / up_length < 1.0 - 1e-3:
            self.logger.warning(
                "Sky dome %s is tilted; only its turn about the up axis reaches "
                "the bake.",
                name,
            )
        world: Dict[str, Any] = {
            "name": name,
            "strength": LightUtils.exposed_intensity(shape),
            "center": center,
            "axis_up": up,
        }
        sources = (
            cmds.listConnections(
                f"{shape}.color",
                source=True,
                destination=False,
                skipConversionNodes=True,
            )
            or []
        )
        if not sources:
            world["color"] = list(cmds.getAttr(f"{shape}.color")[0])
            return world
        if cmds.nodeType(sources[0]) != "file":
            self.logger.warning(
                "Sky dome %s is fed by a %s, which a Blender world cannot "
                "rebuild; set Environment HDRI instead.",
                name,
                cmds.nodeType(sources[0]),
            )
            return None
        stored = cmds.getAttr(f"{sources[0]}.fileTextureName")
        path = MatUtils.resolve_path(stored, search=False)
        if not path or not os.path.isfile(path):
            self.logger.warning(
                "Sky dome %s reads %s, which is not there; the bake gets no world "
                "from it.",
                name,
                stored,
            )
            return None
        world["hdri"] = path
        return world

    # ------------------------------------------------------------------ the bake, by name
    def bake(
        self,
        out: Optional[str] = None,
        objects: Optional[List[Any]] = None,
        *,
        environment_hdr: Optional[str] = None,
        quality: Optional[str] = None,
        resolution: Optional[int] = None,
        samples: Optional[int] = None,
        bounces: Optional[int] = None,
        packing: Optional[str] = None,
        scene_lights: Optional[bool] = None,
        light_strength: Optional[float] = None,
        timeout: Optional[float] = None,
        reassemble: bool = True,
        **params: Any,
    ) -> Optional[Dict[str, Any]]:
        """Bake the scene's lightmaps (or *objects*') in a headless Blender; it comes back lit.

        The send-to-bake operation: named convenience over
        :meth:`~pythontk.ScriptLaunchBridge.round_trip` with the ``bake_lightmaps``
        template -- the same file every other hand-off sends. Blocking;
        judged by the written return manifest (the maps + the UV layouts they were baked
        through), which is then consumed rather than kept.

        **It returns scene state, not a deliverable.** Blender owns the lightmap job end
        to end (UV generation, packing, baking, atlasing); on return *reassemble* writes
        the layout onto the Maya meshes and records the maps **alongside the existing
        materials** -- full PBR material and UV0 untouched, lightmap on UV1, undone by the
        same ``revert_lightmap`` the Maya-native bakes use. After that, the bake targets no
        platform: FBX -> Unity and GLB -> web each read the committed state on their own
        (see ``LightmapRecords.commit`` / ``ptk.MeshConvert.apply_glb_lightmaps``).
        The Maya **viewport shows nothing** -- deliberately, since the commit builds no
        file node and leaves the material untouched; the scene gains a lightmap UV set on
        channel 1 and a marker per transform, and the map is inspected on disk or in a
        viewer. To see it lit, click **WebXR Preview** (Rendering panel): a fresh export carries the
        just-committed ``lightmaps``, so that button self-feeds (FBX -> GLB ->
        ``apply_glb_lightmaps`` -> the viewer binds the maps) with no coupling back to
        this operation.

        **Instances are first-class**: every copy is baked separately and its atlas
        rect is committed per TRANSFORM as the engine's ``lightmapScaleOffset``
        binding, so the shared shape keeps one shared unwrap and the scene's
        instancing survives untouched.

        **The scene's lightmap records cross with the send** (the manifest's
        ``ptk.HandoffManifest.LIGHTMAP``): a sent mesh in the Exclude set gets no map but
        stays in the bake's render, as it does in Maya's own baker, and no map is
        written over a file another object in this scene still reads.

        Cycles rather than mayatk's Arnold ``LightmapBaker``: it bakes white-card
        irradiance natively, needs no license, denoises, and runs on the GPU. Pick one
        per project -- the two will not match visually.

        **Lighting: every scene light is used by default** -- the Lightmap Baker
        panels' three switches, same meaning. *scene_lights* (on) brings the Maya
        lights across, each stated in UsdLux's terms through the factor table
        (``ptk.LightFactors``), and bakes with them;
        *light_strength* scales their power. ``INCLUDE_SCENE_LIGHTS``
        (on) sends every light in the scene, wherever it sits; off, only the
        lights inside the sent hierarchy travel, exactly like meshes.
        ``INCLUDE_HIDDEN_LIGHTS`` (off) sends the hidden ones too, switched on. Compose with
        *environment_hdr* freely; left empty, the scene's own Arnold sky dome lights
        the world instead (``INCLUDE_ENVIRONMENT``, on -- see
        :meth:`_manifest_world`). Ambient/volume lights and a StingrayPBS IBL cannot
        come across -- a scene lit only by those needs an HDRI or real lights, and
        says so in the log rather than baking silently black. Turning light-fixture
        GEOMETRY into lights is an authoring step, not a bake option:
        :meth:`mayatk.LightUtils.lights_from_geometry` (a Lighting panel's action)
        builds ordinary scene lights from it, which then cross here like any other.
        See the template's docstring for why an emissive map is deliberately not
        treated as a light source.

        Example::

            mtk.BlenderLightmapBake().bake(
                environment_hdr="O:/hdri/unfinished_office.hdr",
                quality="desktop",
            )

        Parameters:
            out: Where the return manifest is written; a path that does not end as the
                script declares (``.lightmaps.json``) gets that ending appended. ``None``
                derives it (:meth:`default_output_path`) -- the manifest is pipeline
                plumbing, not a deliverable anyone names.
            quality: Preset tier (blendertk's ``LightmapBaker.preset_store``:
                ``preview`` / ``mobile`` / ``desktop`` / ``hero``). *resolution* /
                *samples* / *bounces* override the preset when given. The other
                dials ride *params* by their row keys (``LIGHTMAP_ADAPTIVE``,
                ``LIGHTMAP_DENOISE``, ``LIGHTMAP_BESIDE_TEXTURES``, ...).
            packing: ``"atlas"`` (default -- one shared map per material, each object
                given a rect) or ``"per_object"``. The Lightmap Baker panel's Packing
                dial; atlas is the default here because a send is a whole module.
            scene_lights: Bring the Maya lights across and bake with them
                (default on; every scene light, or the send's alone with
                ``INCLUDE_SCENE_LIGHTS=False`` in *params*). ``False`` for a bake
                lit purely by *environment_hdr*.
            light_strength: Multiplier on the imported lights' power (default 1.0).

        Returns the deliverer result (``output`` / ``duration`` / ``returncode``), with
        ``reassembled`` (``{object: map}``) added when the return leg ran, or ``None`` on
        a handled failure.
        """
        for key, value in (
            ("ENVIRONMENT_HDR", environment_hdr),
            ("LIGHTMAP_QUALITY", quality),
            ("LIGHTMAP_RESOLUTION", resolution),
            ("LIGHTMAP_SAMPLES", samples),
            ("LIGHTMAP_BOUNCES", bounces),
            ("LIGHTMAP_PACKING", packing),
            ("INCLUDE_LIGHTS", scene_lights),
            ("SCENE_LIGHT_STRENGTH", light_strength),
        ):
            if value is not None:
                params.setdefault(key, value)
        # Resolve the export set ONCE and hand the same list to both legs. save_as
        # defaults to the WHOLE SCENE rather than the selection, so leaving this None
        # would export one set and then reassemble against an empty one: every baked
        # object would come back "unmatched" and nothing would be wired in -- silently,
        # since the artifact still lands and the run still reports success. Normalized
        # the same way the send will be, so the return leg holds the transforms it sent.
        objects = self.bridge.export_set(objects)

        params.setdefault("LIGHTMAP_DIR", self._default_lightmap_dir(objects))
        template = self.TEMPLATE
        # The return is one document (``ptk.LightmapReturn``), whose file ends its way:
        # the script writes that file, and the run is judged by it.
        out = (
            self.bridge.default_output_path(template)
            if out is None
            else ptk.Sidecar.path_for(str(out), ptk.LightmapReturn.SPEC)
        )
        if timeout is None:
            # The spec's 600s default would kill a real bake around the 10-minute mark
            # with no artifact written; the template declares its own budget.
            timeout = self.bridge.template_timeout(self.bridge.template_path(template))
        # The return leg is :meth:`land`, which the run calls after the script (its
        # header names this tool), so the panel and this call share one
        # implementation; ``reassemble`` rides the request extras to opt out.
        #
        # ``round_trip``, not ``save_as``: mechanically the same blocking headless run
        # (same spec, same deliverer, same ``out``), but the mode is what the artist is
        # told this operation IS -- the manifest is plumbing that :meth:`land` consumes, and
        # naming the mechanism would send them looking for a deliverable that is
        # deliberately never produced.
        return self.bridge.round_trip(
            objects,
            template=template,
            params=params,
            timeout=timeout,
            out=out,
            reassemble=reassemble,
        )

    @staticmethod
    def _subtree(objects: List[Any]) -> List[str]:
        """*objects* and every transform under them, long names, each once.

        What a send ships: Maya's export-selection carries descendants, so a
        group send is its whole subtree -- the set the manifest describes and a
        lightmap bake renders.
        """
        import maya.cmds as cmds

        seeds = cmds.ls([str(o) for o in objects or []], long=True) or []
        transforms = list(dict.fromkeys(seeds))
        seen = set(transforms)
        for seed in seeds:
            for descendant in (
                cmds.listRelatives(
                    seed, allDescendents=True, type="transform", fullPath=True
                )
                or []
            ):
                if descendant not in seen:
                    seen.add(descendant)
                    transforms.append(descendant)
        return transforms

    def _all_excluded(self, objects: List[Any]) -> Optional[str]:
        """Why a lightmap send has nothing to bake, or ``None``.

        Every mesh in the send in the scene's :class:`LightmapExcludeSet`: the
        bake would render them and give none a map. Maya's own baker refuses the
        same case (``LightmapBaker.bake``).
        """
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet
        from mayatk.mat_utils.texture_baker import TextureBaker

        meshes = TextureBaker.resolve_meshes(self._subtree(objects))
        excluded = set(LightmapExcludeSet.meshes()) if meshes else set()
        if not meshes or any(mesh not in excluded for mesh in meshes):
            return None
        return (
            "Nothing to bake: "
            + (
                "the mesh in the send is"
                if len(meshes) == 1
                else f"all {len(meshes)} meshes in the send are"
            )
            + " in the Exclude set."
        )

    def _bakeable(self, objects: List[Any]) -> List[Any]:
        """*objects* minus the mesh transforms a lightmap could never reach.

        A delivery holds **no geometry** of a hidden mesh: an object hidden by its
        own flag or by an ancestor's arrives in the GLB as a bare node with no mesh
        attached (probed), and in Unity the same. So baking one spends a Cycles bake
        and a share of the atlas on a map with nothing left to bind it to -- the
        applier then reports it as "covers N object(s) not in this export".

        That flag alone, own or inherited: it is all a delivery acts on. Maya's
        FBX exporter writes hidden geometry with full vertex data and marks only
        a hidden node (``Visibility`` 0); a display layer's hiding leaves no
        trace (measured), so a mesh hidden only by its layer ships and has to
        come back lit. Arnold renders none of it, which is why Maya's own baker
        reads :meth:`DisplayUtils.is_visible` and this gate does not.

        Meshes only, and only on the lightmap leg: a plain send-to-Blender
        deliberately carries hidden geometry (the artist may be going there to
        work on it), and lights are gated separately and for a different reason
        (:meth:`_contributing_lights`). Anything
        that is not a mesh transform -- lights, locators, empty groups -- passes
        through untouched.

        Named rather than silent: "my hidden object came back unlit" is exactly
        the question this answers, and an artist who hid something temporarily
        needs to know the bake skipped it.

        Only the meshes in *objects* are filtered here: a hidden mesh under a sent
        GROUP rides the group's export, and the template keeps it out of the render
        and the targets by the hiding it arrives with (``hidden_in_maya``).
        """
        import maya.cmds as cmds

        def ships(node: str) -> bool:
            current = node
            while current:
                if not cmds.getAttr(f"{current}.visibility"):
                    return False
                parents = cmds.listRelatives(current, parent=True, fullPath=True)
                current = parents[0] if parents else None
            return True

        keep, skipped = [], []
        for obj in objects or []:
            node = str(obj)
            # Every read guarded together: a stale DAG path raises out of
            # listRelatives, and this gate exists to save work, never to be the
            # thing that costs someone their bake. Unreadable keeps the object.
            try:
                if not (
                    cmds.listRelatives(node, shapes=True, type="mesh", fullPath=True)
                    or []
                ):
                    keep.append(obj)  # not a mesh transform -- not this gate's business
                    continue
                visible = ships(node)
            except (RuntimeError, ValueError, TypeError):
                keep.append(obj)
                continue
            (keep if visible else skipped).append(obj)
        if skipped:
            # WARNING, not info: the default handler level is WARNING, and this is
            # the bake quietly doing less than the artist asked for. Nothing
            # downstream reports it either -- the object simply comes back unlit --
            # so at info level "why is my object dark" has no answer anywhere.
            self.logger.warning(
                "Skipping %d hidden mesh(es): a hidden object exports no geometry, so "
                "its lightmap would bind to nothing. Unhide to include %s%s.",
                len(skipped),
                ", ".join(sorted(str(o).rsplit("|", 1)[-1] for o in skipped)[:8]),
                " (+more)" if len(skipped) > 8 else "",
            )
        return keep

    @staticmethod
    def _default_lightmap_dir(objects: Optional[List[Any]] = None) -> str:
        """Where the returned HDR lightmaps land: **beside the textures they join**.

        A lightmap is one more map of the set an object already wears, so it belongs in
        the folder the rest of that set lives in -- ``sourceimages/ROOM_ENV/`` next to
        ``ROOM_ENV_Base_color.png``, not loose in ``sourceimages`` where it reads as
        belonging to no set. The directory holding the most of *objects*' textures wins;
        a selection spanning several sets has no single right answer, and the majority is
        the least surprising of them.

        Falls back to the project's ``sourceimages`` when nothing textured is in scope,
        then to the saved scene's own folder (the rare no-workspace case; a scene that was
        never saved gets ``""``). This is the maps' HOME, never a temp folder: these become
        textures **this Maya scene references**. The bake writes them into the session
        folder standing in for it (``LightmapRecords._pending().folder``), as every Maya
        bake does, and the scene's next save moves them here (``LightmapRecords._stage``);
        until then the files the saved scene reads are unchanged.
        """
        import maya.cmds as cmds

        # Deferred, and reaching the module rather than the subpackage: mayatk's
        # subpackage __init__ files are docstring-only (the root registers the surface),
        # so ``from mayatk.mat_utils import MatUtils`` does not resolve. Matches the
        # existing deferred import of the same class in this file.
        from mayatk.mat_utils._mat_utils import MatUtils

        if objects:
            try:
                paths = MatUtils.get_texture_paths(
                    objects=objects, absolute=True, exclude_bundled=True
                )
            except Exception:
                # A texture scan must never block a bake, and every failure mode lands on
                # the same documented answer as "nothing textured is selected" -- the
                # project's sourceimages, which is a correct place for the maps, not a
                # guess. Degrading here loses a nicety, not correctness.
                paths = []
            counts: Dict[str, int] = {}
            for path in paths or []:
                folder = os.path.dirname(str(path))
                if folder and os.path.isdir(folder):
                    counts[folder] = counts.get(folder, 0) + 1
            if counts:
                # Sorted first so a tie breaks on the path, not on scan order.
                return max(sorted(counts), key=counts.get)

        try:
            root = cmds.workspace(query=True, rootDirectory=True) or ""
            rule = cmds.workspace(fileRuleEntry="sourceImages") or "sourceimages"
        except Exception:
            root = rule = ""
        if root:
            return os.path.join(root, rule)
        scene = cmds.file(query=True, sceneName=True) or ""
        return str(Path(scene).parent) if scene else ""

    def _report_bake_lighting(self, lighting: Dict[str, Any]) -> None:
        """Say what actually lit the bake, and warn when the answer is 'nothing'.

        The bake runs in a headless Blender whose stdout the bridge only surfaces when the
        run *fails*. A scene with no lights bakes perfectly successfully to black, so
        without this the most common way this operation goes wrong is also its quietest:
        the artist gets a finished, committed, entirely black lightmap and no reason why.
        Maya's default viewport lighting is the trap -- it lights the viewport, is not a
        scene light, and exports nothing.
        """
        if not lighting:
            return  # older manifest; nothing to report rather than a fabricated summary
        sources = []
        if lighting.get("hdri"):
            sources.append(f"HDRI {lighting['hdri']}")
        if lighting.get("sky_dome"):
            # The scene's own dome, lighting the world where no HDRI was set.
            sources.append(f"sky dome {lighting['sky_dome']}")
        if lighting.get("imported_lights"):
            sources.append(f"{lighting['imported_lights']} imported light(s)")
        if lighting.get("emissive_materials"):
            # A fixture-lit room: no light object crossed, yet the bake is lit.
            sources.append(f"{lighting['emissive_materials']} emissive material(s)")
        self.logger.info(
            "Bake lighting: " + (", ".join(sources) if sources else "NONE")
        )
        for text in lighting.get("warnings") or []:
            self.logger.warning(text)

    def reassemble(
        self, manifest_path: str, objects: Optional[List[Any]] = None
    ) -> Dict[str, str]:
        """Wire a finished Blender bake back into this Maya scene.

        The return leg of :meth:`bake`: Blender owned the whole lightmap job, so
        this writes the layout it produced onto the Maya meshes
        (:meth:`~mayatk.UvUtils.apply_uv_layout`) and then records the maps
        (:meth:`~mayatk.LightmapRecords.commit`) so they sit **alongside the
        existing maps** -- full PBR material and UV0 untouched, lightmap on UV1, undone by
        the same ``revert_lightmap`` the Maya-native bakes use.

        UVs are written first and only objects whose layout actually applied are
        committed: a map recorded against UVs that were rejected (a mesh edited since the
        hand-off) would be sampled through the wrong layout.

        Instances are first-class: the (shared) layout is applied once per shared shape,
        and each instance transform is committed with its own atlas rect
        (``scale_offsets`` -> the engine's ``lightmapScaleOffset`` binding).

        Parameters:
            manifest_path: The return manifest the bake wrote: the document
                ``ptk.LightmapReturn`` declares, read by its template.
            objects: What was sent: a node outside it is never wired.

        Returns ``{object: lightmap_path}`` for what was committed.
        """
        manifest = str(manifest_path)
        data = ptk.Sidecar.read(manifest, ptk.LightmapReturn.SPEC)
        if data.refused:
            # Refuse rather than warn-and-continue: misreading another shape writes WRONG
            # UVs onto the meshes -- strictly worse than doing nothing, and it looks like a
            # bad bake.
            self.logger.error(
                f"{manifest}: {data.refused} Nothing wired back -- the baked maps are "
                "still on disk."
            )
            return {}
        if data.unreadable:
            self.logger.error(f"Unreadable return manifest {manifest}; nothing wired back into Maya.")
            return {}
        if not data.present:
            self.logger.warning(
                f"No return manifest at {manifest}; nothing wired back into Maya."
            )
            return {}

        self._report_bake_lighting(data.get("lighting") or {})

        entries = data.get("objects") or {}
        if not entries:
            self.logger.warning(f"{manifest} names no objects; nothing to wire back.")
            return {}

        layouts = data.get("meshes") or {}  # one per unique mesh: instances share theirs

        import maya.cmds as cmds

        from mayatk.node_utils._node_utils import NodeUtils

        # The manifest names MESH transforms; a whole-scene send hands DAG roots.
        pool = self._subtree(objects or [])

        instanced = self.bridge.instanced_shapes(pool)
        if instanced:
            copies = sum(len(v) for v in instanced.values())
            self.logger.info(
                f"{copies} instanced transform(s) share {len(instanced)} shape(s): "
                "the layout is applied once per shared shape, and each instance "
                "carries its own atlas rect."
            )

        sent = set(pool)
        unmatched = sorted(name for name, entry in entries.items() if entry.get("node") not in sent)
        if unmatched:
            self.logger.warning(
                f"{len(unmatched)} baked object(s) unmatched against the exported "
                f"selection; not wired: {', '.join(unmatched[:5])}"
            )

        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet
        from mayatk.uv_utils._uv_utils import UvUtils

        # Vet each entry BEFORE touching a mesh: an entry that cannot be committed must
        # not leave rewritten UVs behind. A missing map would otherwise give the material
        # a dead texture reference plus a marker claiming the object is lit -- worse than
        # no lightmap, because nothing downstream reports it. An object put in the scene's
        # Exclude set since the send keeps the map it had.
        excluded = set(LightmapExcludeSet.meshes())
        usable: Dict[str, Tuple[str, Any, Optional[List[float]]]] = {}
        returned: Dict[str, Dict[str, Any]] = {}  # each wired object's entry
        for entry in entries.values():
            maya = entry.get("node")
            if maya not in sent:
                continue
            if maya in excluded:
                self.logger.warning(
                    f"{maya}: in the Exclude set; not wired, it keeps the map it had."
                )
                continue
            path, layout = entry.get("map") or "", layouts.get(entry.get("mesh"))
            if not layout:
                self.logger.warning(f"{maya}: no UV layout in the manifest; skipped.")
            elif not os.path.isfile(path):
                self.logger.warning(f"{maya}: lightmap missing at {path!r}; skipped.")
            else:
                usable[maya] = (path, layout, entry.get("rect"))
                returned[maya] = entry
        # Off another scene's file of its name too -- a rename on disk, before
        # any mesh is touched, as the rest of the vetting is.
        homed = self._clear_of_strangers({m: usable[m][0] for m in usable})

        # A LEGACY marker's squeeze (``uvRect``) is still in the UVs, which is why
        # ``commit`` carries its record forward. The layout below REPLACES those UVs,
        # so the record is settled first -- restored and folded into the binding, as
        # every bake does on its way in (lossless, so an entry whose layout is then
        # rejected loses nothing). Carried onto Blender's layout, a later revert or
        # migration would invert a squeeze that is no longer there.
        LightmapRecords.migrate_legacy(list(usable))

        # One UV write per shared shape: instance siblings wear the same shape, so the
        # (identical) layout is applied through one representative and the result fans
        # out to the whole group -- a topology rejection disqualifies every sibling,
        # never a silent subset.
        groups: Dict[str, List[str]] = {}
        for maya in usable:
            shape = NodeUtils.get_shape(maya)
            uid = (cmds.ls(shape, uuid=True) or [maya])[0] if shape else maya
            groups.setdefault(uid, []).append(maya)

        reps = {members[0]: members for members in groups.values()}
        applied = UvUtils.apply_uv_layout(
            {rep: usable[rep][1] for rep in reps}, quiet=True
        )
        wired = [m for rep, members in reps.items() if rep in applied for m in members]
        mapping = {m: homed[m] for m in wired}
        if not mapping:
            # Could be a vetting rejection or a UV failure; both are already logged per
            # object, so point there rather than naming one cause and being wrong.
            self.logger.error(
                "Nothing could be wired back -- see the per-object warnings above. "
                "The baked maps are still on disk; the scene is unchanged."
            )
            return {}

        rects = {m: usable[m][2] for m in wired if usable[m][2]}
        # Where in its atlas each object went, for the bake baseline: what lets
        # a later re-bake of PART of the atlas write back into those cells.
        cells = self._returned_cells({m: returned[m] for m in wired})
        # The maps these objects read before, once nothing reads them, go --
        # the same rule the Maya-native bake applies around its commit.
        with LightmapRecords.superseding(list(mapping)):
            recorded = LightmapRecords.commit(mapping, scale_offsets=rects, cells=cells)
        # Beside Material Textures sends each map to its own texture folder.
        # Named by its home: the session folder it waits in until the save is
        # no place the artist will find it.
        folders = sorted(
            {os.path.dirname(LightmapRecords._home(p)) for p in mapping.values()}
        )
        where = folders[0] if len(folders) == 1 else f"{len(folders)} folders"
        self.logger.info(
            f"Wired {len(recorded)} lightmap(s) for {where} into the scene "
            "alongside the existing maps -- the Lightmap Baker's Revert Selected (its Manage page) undoes it."
        )
        self._commit_returned_probe(data.get("probe"))
        return recorded

    def _returned_cells(self, entries: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """``{maya node: {"cell", "extent", "size", "packing"}}`` from the return
        manifest's entries, for :meth:`LightmapRecords.commit`'s ``cells``.

        The template hands back where in its atlas each object was written; the EXTENT is measured here, on the Maya mesh wearing
        the returned layout (``LightmapBaker._atlas_extent``), because it is what
        a later Maya bake measures against it before writing the cell back in
        place -- Blender's is in its own scene's units. An entry without cells records
        none, said once: a partial re-bake of that atlas then re-packs its whole group,
        as a legacy atlas does.
        """
        from mayatk.light_utils.lightmap_baker.lightmap_baker import LightmapBaker

        cells: Dict[str, Any] = {}
        bare: List[str] = []
        measure = None
        for node, entry in entries.items():
            packing = entry.get("packing")
            if packing == "per_object":
                cells[node] = {"packing": packing, "size": entry.get("size")}
            elif packing == "atlas" and entry.get("cell"):
                if measure is None:
                    measure = LightmapBaker()
                try:
                    extent = [float(v) for v in measure._atlas_extent(node)]
                except Exception as error:  # noqa: BLE001 -- costs the cell only
                    self.logger.debug(f"{node}: atlas extent not read ({error}).")
                    bare.append(node)
                    continue
                cells[node] = {
                    "cell": [float(v) for v in entry["cell"]],
                    "extent": extent,
                    "size": entry.get("size"),
                    "packing": packing,
                }
            else:
                bare.append(node)
        if bare:
            self.logger.info(
                f"{len(bare)} returned lightmap(s) carry no atlas cell (the Blender "
                "side's blendertk returns none): a later re-bake of part of their "
                "atlas re-packs its whole group."
            )
        return cells

    def _commit_returned_probe(self, probe: Optional[Dict[str, Any]]) -> Optional[str]:
        """Record the reflection probe a Blender bake captured, in this scene's space.

        The bake's ``probe`` (the template's ``capture_probe``): the room it lit as an HDR,
        written beside the maps, its capture point and box in centimeters of this scene's
        axes. Then it is what Maya's own bake leaves (``LightmapBaker.bake_probe``):
        ``<scene>_Probe.exr`` beside the maps -- renamed from the Blender scene's name; a
        held file keeps the name it came with -- recorded through
        :meth:`LightmapRecords.commit_probe`, which publishes it in the manifest and sets
        the scene's previous probe file aside.

        Returns:
            The recorded probe's path, or ``None``.
        """
        if not isinstance(probe, dict) or not probe.get("map"):
            return None
        import maya.cmds as cmds
        import maya.api.OpenMaya as om

        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        path = str(probe["map"])
        if not os.path.isfile(path):
            self.logger.warning(f"Reflection probe missing at {path!r}; not recorded.")
            return None
        if str(cmds.upAxis(query=True, axis=True)).lower() != "y":
            self.logger.warning(
                "No reflection probe recorded: the scene is Z-up, and the WebXR "
                "preview and Unity read a probe in Y-up axes."
            )
            return None
        position, *box = [
            [om.MDistance.internalToUI(float(c)) for c in point] for point in (probe["position"], *(probe.get("box") or ()))
        ]
        # Named as Maya's own bake names its probe, beside the maps.
        stem = os.path.splitext(
            os.path.basename(cmds.file(query=True, sceneName=True) or "")
        )[0]
        wanted = f"{stem or 'untitled'}_Probe.exr"
        if os.path.basename(path) != wanted:
            try:
                path = ptk.FileUtils.move_file(
                    path, os.path.dirname(path), new_name=wanted
                )
            except OSError as e:
                self.logger.warning(
                    f"{wanted} is held ({e}); the reflection probe keeps the name "
                    f"{os.path.basename(path)}."
                )
        LightmapRecords.commit_probe(path, position, box or None)
        self.logger.info(
            f"Reflection probe: {os.path.basename(path)} at {[round(c, 2) for c in position]}, recorded in the scene."
        )
        return path
