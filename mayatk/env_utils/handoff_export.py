# !/usr/bin/python
# coding=utf-8
"""Maya-side selection + export hooks shared by the hand-off bridge engines.

:class:`MayaExportMixin` supplies the two DCC-specific :class:`pythontk.HandoffBridge`
hooks that every Maya-originating bridge shares -- read the selection and export it
in the request's carrier, FBX or USD -- so the
Blender bridge, the Unity bridge, and any future Maya->X bridge don't each
re-implement them.

:class:`BridgeHost` is the host half of tentacle's shared bridge panels
(``mtk.BridgeHost``; blendertk's mirrors it): a Scope's objects, what a send of them
ships, and where an optional package installs.

Per-bridge specifics (target discovery, delivery, export option tweaks) stay on the
bridge subclass; only the genuinely shared Maya plumbing lives here. ``import
maya.cmds`` is deferred so the engine surface still resolves headlessly; ``FbxUtils``
/ ``UsdUtils`` / ``NodeUtils`` are import-safe without a running Maya.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import maya.cmds as cmds
except ModuleNotFoundError:
    pass

import pythontk as ptk
from pythontk import Payload

from mayatk.node_utils._node_utils import NodeUtils
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.env_utils.usd import UsdUtils


class MayaExportMixin:
    """The Maya producer hooks for hand-off bridges (``_resolve_objects`` + ``_produce``).

    Supplies the two DCC-specific :class:`pythontk.HandoffBridge` steps every
    Maya-originating bridge shares -- read the selection and produce the
    :class:`pythontk.Payload` in the request's carrier (FBX or USD). Bridges needing side artifacts (manifests,
    staged textures) override :meth:`_produce` and call :meth:`_export_payload`
    themselves with a path whose extension names the carrier.
    """

    #: Ship the shared ``data_export`` carrier alongside the exported meshes.
    #:
    #: ``data_export`` is the in-band metadata surface -- lightmap manifests, shots,
    #: audio, emissive groups all stamp string channels onto that one hidden node, and
    #: FBX carries them as user properties. A *selection* export omits it (it is not
    #: under the selected roots), so a bridge whose consumer READS that metadata must
    #: opt in or its deliverable silently arrives bare. Off by default: to a bridge
    #: that only wants geometry (a DCC hand-off) the carrier is a stray empty in the
    #: target's outliner, and it should not pay for a channel it never reads.
    include_data_export: bool = False

    #: ``FbxUtils.STAGERS`` names this bridge's write runs.  A stager mutates
    #: the scene for the write and undoes it after; it produces no record.
    #: None by default: what a stager stages serves one consumer.
    #:
    #: Which RECORDS a hand-off refreshes is not a bridge decision any more:
    #: the export bracket runs with a HANDOFF context, which refreshes exactly
    #: the ``ptk.SceneRecords.Kind.DERIVED`` records (the visibility tracks read the curves
    #: themselves, which an artist edits between one push and the next) and
    #: leaves the authored ones alone -- a producer with nothing to publish
    #: clears its record, and a bridge that merely ships the carrier is not the
    #: authority on a bake the scene's markers no longer describe (measured: a
    #: full refresh wiped a lightmap manifest and previewed the asset unlit).
    export_stagers: Tuple[str, ...] = ()

    #: Embed the textures in the FBX when the request does not say: the
    #: ``EMBED_TEXTURES`` param wins whenever it is given. On where the file
    #: travels alone (the WebXR preview's GLB). A DCC hand-off opts out
    #: (``BlenderBridge``): both scenes are on one machine, so the receiving scene's
    #: materials name the sending scene's own files. Mirror of blendertk's flag of the
    #: same name.
    embed_textures: bool = True

    #: Whether this bridge plays a send that carries no animation on a take
    #: of its own (the WebXR page plays such a file as one clip): its context
    #: then states that take, the playback range (``ExportContext.take_window``),
    #: so the records that count from a take's start (``audio``,
    #: ``render_effects``) state their cues and curves as an animated send's
    #: do. Off by default: a receiver that plays no clip has no take.
    plays_still_take: bool = False

    #: Whether an animated write splits the scene's declared shots into one
    #: FBX take each (:meth:`FbxUtils.apply_takes_from_node`). On where the far
    #: side plays the FBX's takes: the WebXR preview's GLB carries one clip
    #: per take (Unity's sends write through the Scene Exporter, which splits
    #: its own). A DCC hand-off turns it OFF (``BlenderBridge``): every importer
    #: plays ONE take (Maya's the last, Blender's the first stack per object),
    #: the receiver lands the shots from the manifest's ``shots`` section, and
    #: the split only costs -- it bounds the whole take by the shots' union
    #: range, so a key outside every shot never ships. Unsplit, the write is
    #: one take over the scene's animation range. Mirror of blendertk's flag
    #: of the same name.
    split_takes: bool = True

    #: Whether an animated hand-off's take split resamples every curve
    #: (:meth:`FbxUtils.apply_takes`), making each take an exact slice of the
    #: animation. On: the FBX's takes ARE what every far side plays -- the
    #: WebXR preview's GLB is converted from them, one animation per take. Moot without :attr:`split_takes`.
    resample_takes: bool = True

    #: Drop the baked rig's apparatus from the FBX payload after the write
    #: (:meth:`FbxUtils.drop_rig_apparatus` -- what the Scene Exporter's
    #: Exclude Rig Helpers row does to its own FBX). A bridge whose consumer
    #: plays only the baked motion opts in: the GLB route, where each helper is
    #: an animated node the converter bakes at every frame. Off by default: a
    #: DCC hand-off may rebuild the rig from those very nodes, and a bake or
    #: texturing target never receives animation to begin with.
    drop_rig_apparatus: bool = False

    #: Export the scene's animation (and split its declared takes) when the
    #: request does not say: the ``INCLUDE_ANIMATION`` param wins whenever it
    #: is given. A bridge whose consumer plays the FBX's takes and whose panel
    #: offers no animation knob opts in. Off by default, where every DCC hand-off panel
    #: carries the knob. Mirror of blendertk's flag of the same name.
    include_animation: bool = False

    def _export_stagers(self) -> Tuple[str, ...]:
        """:attr:`export_stagers` as a tuple: the stagers this bridge runs.

        Records refresh by kind under a HANDOFF context, so a bridge names only
        stagers here.
        """
        return tuple(self.export_stagers)

    def _handoff_context(
        self,
        transforms: List[str],
        writer: str = "fbx",
        animated: Optional[bool] = None,
    ) -> ptk.ExportContext:
        """The export context of a send of *transforms*: a HANDOFF context
        (only the DERIVED records refresh) scoped to the roots it sends, as
        the Scene Exporter's is -- so its export-scoped records state what it
        ships, not the whole scene, and the bracket puts the scene's own
        copy back after the write (``ptk.ExportSnapshot.restore_scene_wide``).
        An empty send is scoped to nothing it could ship. *writer* is the
        carrier the send writes, which states the records' unit; *animated*
        whether that write carries animation (``ptk.ExportContext.animated``),
        as the write's own settings say (:meth:`_export_fbx`); ``None`` lets
        ``FbxUtils.export_context`` read the writer's settings as they stand.
        A still send of a bridge that plays one take (:attr:`plays_still_take`)
        states it, the playback range."""
        roots = cmds.ls([str(t) for t in transforms], long=True) if transforms else []
        decisions = {} if animated is None else {"animated": bool(animated)}
        ctx = FbxUtils.export_context(
            mode=ptk.ExportContext.HANDOFF,
            writer=writer,
            scope=tuple(roots or ()),
            **decisions,
        )
        if ctx.animated is False and self.plays_still_take:
            ctx.take_window = FbxUtils._take_window(ptk.ExportContext())  # the playback range
        return ctx

    def _includes_animation(self, params: Dict[str, Any]) -> bool:
        """Whether this send carries animation: ``INCLUDE_ANIMATION`` when
        *params* gives it, else :attr:`include_animation`."""
        return bool(params.get("INCLUDE_ANIMATION", self.include_animation))

    def lightmap_search_dirs(self) -> List[str]:
        """Where Maya's map files live now (:class:`pythontk.PreviewBridge` hook).

        Answers the question the FBX's lightmap manifest cannot: it records the
        folder the bake was COMMITTED from, and a project reorganized since (or
        opened on another machine) leaves every EXR lookup missing -- which
        previews as an unlit push and reads as a broken bake. Supplied here, on
        the mixin every Maya-originating bridge already carries, so it is one
        answer rather than one per bridge; the exporter's GLB conversion reaches
        the same :meth:`LightmapRecords.search_dirs` -- the workspace's texture
        folders plus wherever the markers' maps were actually found, so a map
        the walk had to go looking for still reaches a consumer that can only
        join a basename against a list.
        """
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        return LightmapRecords.search_dirs()

    def highlight_lights(self) -> List[Dict[str, Any]]:
        """The lights a GLB build draws into the probe as highlights
        (:class:`pythontk.PreviewBridge` hook): the read the Scene Exporter
        hands its own build (:meth:`LightmapRecords.highlight_lights`), so a
        preview draws the highlights the deliverable does."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        return LightmapRecords.highlight_lights()

    #: What the USD carrier does with an instanced selection. USD leaves Maya FLAT
    #: (``exportInstances`` off -- see :class:`UsdUtils`: the native instancing
    #: collapses material export), so shape sharing does not survive the hop and
    #: the target receives N independent meshes. ``False`` (default) REFUSES the
    #: send with a pointer at FBX, which carries instancing natively: for a scene
    #: hand-off a flat copy is a silent structural loss an artist finds hours later
    #: (what reverted a USD default on 2026-08-02). ``True`` lets it through flat
    #: with a warning -- right for a target that never hands geometry back
    #: (texturing / baking), where every instance wants its own textures anyway.
    usd_flattens_instances: bool = False

    def _resolve_objects(self, objects):
        """Return the transform nodes to export; ``None`` -> current selection."""
        if objects is None:
            objects = cmds.ls(selection=True, long=True) or []
        return NodeUtils.get_transform_node(objects) if objects else []

    def _scene_objects(self) -> List[str]:
        """Every DAG root except Maya's startup cameras (the whole-scene hand-off).

        Used by ``save_as``, where "save the scene as ..." means the scene rather than
        the selection. The four startup cameras are dropped by name-independent query
        (a renamed ``persp`` is still a startup camera) -- they are Maya's viewport
        furniture, not content, and the FBX export excludes cameras anyway; keeping
        them would only make the exported set lie about what is being saved.
        """
        keep = []
        for node in cmds.ls(assemblies=True, long=True) or []:
            shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
            if any(
                cmds.nodeType(shape) == "camera"
                and cmds.camera(shape, query=True, startupCamera=True)
                for shape in shapes
            ):
                continue
            keep.append(node)
        return keep

    @staticmethod
    def _visible_objects() -> List[str]:
        """Transform paths of every CURRENTLY VISIBLE mesh (the Visible Only scope).

        Sibling of :meth:`_scene_objects`, and the same kind of host read: the two
        widening scopes ``uitk.bridge.Parameters.scope_spec`` declares. Static
        because it consults only the scene -- which lets the scope resolver
        (:meth:`BridgeHost.resolve_scope`) call it for panels whose
        bridge has no export mixin at all, so there is one implementation of
        "visible" rather than one per caller.

        Leaf transforms, not DAG roots: a root is only whole-scene's unit because
        the subtree has to travel with it. Here the whole point is that hidden
        members of a visible parent do NOT.
        """
        from mayatk.display_utils._display_utils import DisplayUtils

        # inherit_parent_visibility=True is what actually walks the transform
        # chain and drops hidden geometry (without it the helper returns every
        # renderable shape regardless of visibility).
        # A level hidden only by its LOD group's camera switch counts as
        # visible (the Scene Exporter's rule): the send never depends on
        # where the camera stands.
        shapes = (
            DisplayUtils.get_visible_geometry(
                shapes=True, inherit_parent_visibility=True, consider_lod_visible=True
            )
            or []
        )

        # Expand each shape to ALL its parent paths, not the first: an instanced
        # shape is one node worn by many transforms, and the shape->transform
        # coercion keeps only the first parent -- which would silently drop every
        # instance sibling from the export set (the same trap as
        # NodeUtils.list_transforms' shape dedup). Each path is visibility-checked
        # on its own: one sibling being visible must not smuggle a hidden one in.
        def _path_visible(path: str) -> bool:
            node = str(path)
            while node and node != "|":
                try:
                    if not cmds.getAttr(f"{node}.visibility"):
                        return False
                except Exception:  # noqa: BLE001 -- no visibility attr
                    pass
                node = node.rsplit("|", 1)[0]
            return True

        out: List[str] = []
        for shape in shapes:
            for parent in cmds.listRelatives(
                str(shape), allParents=True, fullPath=True
            ) or [str(shape)]:
                if parent not in out and _path_visible(parent):
                    out.append(parent)
        return out

    def _produce(self, objects, request) -> Payload:
        """Export the selection to a temp payload in the request's carrier."""
        path = self._make_payload_path(self.payload_extension(request))
        self._export_payload(objects, path, request.params)
        return Payload(primary=path)

    def _payload_writers(
        self,
    ) -> Dict[str, Callable[[List[str], str, Dict[str, Any]], None]]:
        """``{carrier: writer(transforms, path, params)}`` -- the Strategy table.

        A new carrier is one entry here plus its writer; a bridge that needs a
        different surface for one carrier overrides the entry, not the dispatch.
        """
        return {"fbx": self._export_fbx, "usd": self._export_usd}

    def _export_payload(
        self, transforms: List[str], path: str, params: Dict[str, Any]
    ) -> None:
        """Export *transforms* to *path* in the carrier its extension names.

        The ONE dispatch, keyed on the extension (:meth:`pythontk.HandoffBridge.carrier_of`)
        rather than the params, so a bridge that builds its own payload path (a
        bake staged under a name its target expects) only has to name it right.

        A transient edit (``ShotStore.transient_edit``): the write stages,
        bakes and puts the scene back, so the Shot Sequencer credits none of
        its key edits to a shot (mirror of blendertk's).
        """
        with ptk.ShotStore.transient_edit():
            self._payload_writers()[self.carrier_of(path)](transforms, path, params)

    def _data_export_carrier(self) -> List[str]:
        """Every ``data_export`` carrier this bridge ships, else ``[]``.

        Never manufactures an EMPTY one: a scene with no in-band metadata gets
        no carrier, because a stray null in the deliverable is worse than an
        absent one. The export bracket's refresh (which ran before this) can
        still bring a carrier into being -- but only by writing a channel, i.e.
        only when the scene turned out to have metadata after all, which is
        the case the rule was never about.
        Always a list -- callers concatenate rather than
        branch, and an assembly legitimately has several; a whole-scene ``save_as``
        already passes every DAG root -- the carriers among them -- and the
        resulting repeat is harmless, since the export realizes the list as a
        Maya selection.
        """
        if not self.include_data_export:
            return []
        from mayatk.node_utils.data_nodes import DataNodes

        # The DERIVED records were made current by the export bracket the
        # writer opened around this call with a HANDOFF context (see
        # :attr:`export_stagers` for why a hand-off refreshes only those).
        #
        # EVERY carrier, not the canonical one: an assembly's referenced modules
        # each publish onto their own ``NS:data_export``, and shipping only the
        # root carrier left a referenced module's whole lightmap manifest out of
        # the deliverable (measured: a selection export of a lit module previewed
        # unlit, its bake sitting one namespace away). ``get_export_nodes``
        # documents why several are safe to ship.
        return DataNodes.get_export_nodes()

    def _fbx_options(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Maya ``FBXExport*`` flags derived from the bridge params.

        The default suits a mesh hand-off to another DCC (smoothing groups on; no
        cameras / lights). Bridges that need a different surface (e.g. tangents)
        override this. Whether the write bakes is not here: that, its range and
        its resampling are :meth:`_write_plan`'s, applied flag-then-range
        (:meth:`FbxUtils.apply_write_plan`) -- a bake flag written among these
        reset the range the take split had just set.
        """
        return {
            "FBXExportSmoothingGroups": True,
            # Pinned like the smoothing groups, and for the same kind of reason:
            # the factory value is OFF, and a normal-mapped asset that ships no
            # TANGENT leaves its tangent basis for the receiver to invent.
            # Receivers disagree -- three.js swaps in a screen-space derivative
            # basis and flips green to compensate, and a baker (Substance,
            # Marmoset) wants the SAME basis the asset was authored against or
            # its bake will not match. blendertk's twin has always set
            # ``use_tspace``.
            "FBXExportTangents": True,
            "FBXExportEmbeddedTextures": bool(
                params.get("EMBED_TEXTURES", self.embed_textures)
            ),
            "FBXExportTriangulate": bool(params.get("TRIANGULATE", False)),
            "FBXExportAnimationOnly": False,
            "FBXExportCameras": False,
            "FBXExportLights": False,
            # Pinned, not inherited: FBX plugin options are STICKY session state and
            # the substance bridge sets this False for its own exports -- without the
            # pin, running that bridge first would silently de-instance every later
            # hand-off (the lightmap round trip depends on instancing surviving).
            "FBXExportInstances": True,
        }

    def _write_plan(self, params: Dict[str, Any]) -> "FbxUtils.WritePlan":
        """This send's :meth:`FbxUtils.write_plan`: an animated hand-off bakes --
        over the union of the declared shots it splits (:attr:`split_takes`),
        else over the scene's animation range -- and a static one does not.

        Decided before the bracket opens, from the takes the scene's shots
        hold (``FbxUtils.declared_takes``); the write
        applies it (:meth:`FbxUtils.apply_write_plan`) and states it
        (``FbxUtils.export(plan=)``).
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        if not self._includes_animation(params):
            return FbxUtils.write_plan(
                bakes=False, reason="the hand-off carries no animation"
            )
        takes = (
            FbxUtils.takes_span(FbxUtils.declared_takes()) if self.split_takes else None
        )
        if takes:
            return FbxUtils.write_plan(
                takes=takes,
                resample_all=self.resample_takes,
                reason="the hand-off splits the declared takes",
            )
        return FbxUtils.write_plan(
            bakes=True,
            reason="the hand-off carries animation",
            span=AnimUtils.scene_animation_range(),
        )

    def _export_fbx(
        self, transforms: List[str], fbx_path: str, params: Dict[str, Any]
    ) -> None:
        """Export *transforms* to *fbx_path*; restore the PRIOR selection afterwards.

        With ``INCLUDE_MATERIALS`` off the shading is taken out of the written
        file (``ptk.FbxMedia.drop_materials``; the FBX exporter has no flag for
        it), so the objects ship as themselves, under the names the scene's
        records join them by. The ``data_export`` carrier (when
        :attr:`include_data_export`) joins the export set.
        """
        # Inside the export bracket, like the Scene Exporter: the stagers
        # (:attr:`export_stagers`) prepare on entry and the DERIVED records are
        # published with a HANDOFF context scoped to what this sends
        # (:meth:`_handoff_context`); the stagers finish on exit, AFTER the
        # file exists -- so the deliverable carries the staged scene and the
        # artist gets the viewport back as it was.
        #
        # Live Maya doesn't always pre-load fbxmaya -- load before exporting.
        FbxUtils.load_plugin()
        # Reset BEFORE anything arms state, so the write starts from the factory
        # baseline and only :meth:`_fbx_options` moves it. Pinning alone is not
        # enough: the plugin's export flags are sticky for the life of the
        # session and the ones this does not name still decide the deliverable's
        # CONTENT -- ``FBXExportReferencedAssetsContent`` settles whether a
        # referenced module ships at all. Without this, whoever exported last
        # decided part of the hand-off, and the same scene pushed twice in one
        # session could carry different geometry -- the preview-vs-deliverable
        # divergence this mixin exists to remove. The Scene Exporter has always
        # done exactly this (``_apply_default_fbx_options``).
        #
        # Here rather than in ``FbxUtils.export``: that is the shared writer,
        # and the Scene Exporter arms its bake range and take split BEFORE
        # calling it -- a reset down there would wipe both. For the same reason
        # this sits ABOVE the ``apply_takes_from_node`` call below, and above
        # the bracket, whose context reads the settings it leaves.
        #
        # Best-effort, like the import twin in the Rizom bridge: a baseline that
        # cannot be established is a worse deliverable, not a failed one, and
        # refusing to export because the plugin would not answer would turn a
        # determinism improvement into an outage.
        try:
            FbxUtils.reset_export()
        except Exception:  # noqa: BLE001
            self.logger.debug("FBX export options not reset.", exc_info=True)
        plan = self._write_plan(params)
        # The Animation include group, pinned to what the send asks: the
        # factory state the reset leaves has it ON, and a static plan only
        # turns the bake off, so a send without animation shipped the scene's
        # curves unbaked in ``Take 001``. With the group off the file holds no
        # take and no curve -- what blendertk's twin writes (``bake_anim``).
        # Best-effort like the reset, but WARNED: a pin that failed ships the
        # old file, and the context below reads the group as it is, so it
        # still states what the file carries. Put back as the reset left it
        # after the write (``finally``), so a static hand-off does not turn
        # animation off for the user's next File > Export.
        wants = self._includes_animation(params)
        baseline = FbxUtils.animation_export_enabled()
        try:
            FbxUtils.set_animation_export(wants)
            pinned = baseline != wants
        except Exception:  # noqa: BLE001
            pinned = False
            self.logger.warning(
                f"FBX Animation include group not set to {wants}: the file "
                "carries what the plug-in's current setting includes.",
                exc_info=True,
            )
        try:
            self._write_fbx(transforms, fbx_path, params, plan)
        finally:
            if pinned:
                FbxUtils.set_animation_export(baseline)

    def _write_fbx(
        self,
        transforms: List[str],
        fbx_path: str,
        params: Dict[str, Any],
        plan: "FbxUtils.WritePlan",
    ) -> None:
        """The write :meth:`_export_fbx` brackets, once the plug-in's options
        state what this send carries."""
        from mayatk.node_utils.data_nodes import DataNodes

        # The context states what THIS write does, read off the settings
        # :meth:`_export_fbx` established and nothing below changes: the
        # Animation include group is sticky session state, and read before the
        # reset it was whatever the last export left -- a preset's "off" made
        # an animated send ship no ``animation`` record (no rate for its GLB).
        # Mirror of blendertk's hand-off, which states its writer's options.
        animated = FbxUtils.animation_export_enabled()
        with FbxUtils.export_prepared(
            self._handoff_context(transforms, animated=animated),
            stagers=self._export_stagers(),
        ):
            options = self._fbx_options(params)
            carrier = self._data_export_carrier()
            # What the USER had selected, captured before the export selects anything.
            # Restoring *transforms* instead would silently hand the artist a different
            # selection whenever the exported set isn't the selection -- an explicit
            # ``send(objects=...)``, and every ``save_as``, which defaults to the whole
            # scene. Mirror of the Blender exporter, which already restores the prior
            # selection.
            prior = cmds.ls(selection=True, long=True) or []

            Path(fbx_path).parent.mkdir(parents=True, exist_ok=True)
            self.logger.info(f"Exporting {len(transforms)} object(s) to {fbx_path}")

            # Guards the TAKE reset in the ``finally`` (not the option reset above)
            # on having ATTEMPTED the split rather than on having armed one:
            # ``apply_takes`` writes sticky MEL state per take, so a raise partway
            # through its loop leaves a partial split armed while the count that
            # would trigger the cleanup was never assigned.
            wants_animation = self._includes_animation(params)
            baked = None
            # A carrier the bake's session record makes is the send's to remove.
            had_internal = DataNodes.get_internal_node(create=False) is not None
            try:
                baked = self._bake_driven(transforms, animated=wants_animation)
                if wants_animation:
                    # Realize the shots the scene DECLARES as named AnimStacks, so
                    # an animated hand-off whose far side plays takes carries
                    # per-shot clips rather than one whole-timeline "Take 001" a
                    # consumer has to slice by hand.
                    #
                    # Here, not in a caller: the session hook that does this for
                    # File > Export is opt-in (``enable_auto_takes`` / a registered
                    # preparer) and nothing installs it headless, so the take split
                    # reached only the Scene Exporter -- which calls it explicitly.
                    # Two writers of the same deliverable disagreeing about whether
                    # shots survive is the divergence this mixin exists to remove:
                    # measured on a 12-shot production assembly, the exporter's GLB
                    # carried 12 clips and the preview's carried one.
                    #
                    # Read, never regenerated: this realizes the takes the scene's
                    # shots hold (``FbxUtils.declared_takes``)
                    # rather than running the producers, so a preview push stays
                    # free of scene side effects. Idempotent alongside the hook --
                    # ``apply_takes`` clears prior take state first.
                    #
                    # Only where the far side plays the takes (:attr:`split_takes`):
                    # a DCC hand-off ships one whole take, and ``apply_takes([])``
                    # still clears a split some earlier write left armed.
                    takes = (
                        FbxUtils.apply_takes_from_node(resample=self.resample_takes)
                        if self.split_takes
                        else FbxUtils.apply_takes(())
                    )
                    if takes:
                        self.logger.info(
                            f"Animation: realized {takes} declared take(s)."
                        )
                    # The plan, flag first and THEN its range: the reset above
                    # left the plugin's factory 1-48, which would ship 48 frames
                    # of any timeline, and a bake flag written after the split's
                    # union range reset it to the whole animation range. NOT
                    # best-effort, unlike the reset: a range that failed to apply
                    # exports the WRONG animation and says nothing. A static send
                    # needs none of it -- the reset left the bake off.
                    FbxUtils.apply_write_plan(plan)
                    self.logger.debug(
                        f"Animation: bake range {plan.range} ({plan.reason})."
                    )
                shaded = bool(params.get("INCLUDE_MATERIALS", True))
                if not shaded:
                    options["FBXExportEmbeddedTextures"] = False  # none to embed
                FbxUtils.export(
                    file_path=fbx_path,
                    objects=list(transforms) + carrier,
                    options=options,
                    selection_only=True,
                    plan=plan,
                )
                if not shaded:
                    ptk.FbxMedia.drop_materials(fbx_path)
                if self.drop_rig_apparatus:
                    FbxUtils.drop_rig_apparatus(
                        fbx_path, list(transforms) + carrier, logger=self.logger
                    )
                if wants_animation and takes:
                    # One take per shot: Maya's whole-timeline take leaves the
                    # file, as it leaves the Scene Exporter's.
                    FbxUtils.drop_undeclared_takes(fbx_path, logger=self.logger)
            finally:
                if baked is not None:
                    self._unbake(baked, drop_carrier=not had_internal)
                if wants_animation:
                    # Take splits and the bake-complex range they set are STICKY
                    # global exporter state: left armed they leak into every later
                    # export this session, including the user's own File > Export.
                    # Idempotent, so running it for a scene that declared no takes
                    # costs one MEL call and clears anything a previous run left.
                    FbxUtils.reset_takes()
                # FbxUtils.export selects what it exports, so put the user's own
                # selection back. Filtered through ``ls`` because a node captured
                # before the export may be gone by now (anything the export chain
                # removed) and
                # ``select`` raises on a missing node -- which would mask the real error
                # when this finally runs on an exception path.
                existing = cmds.ls(prior, long=True) if prior else []
                if existing:
                    cmds.select(existing, replace=True)
                else:
                    cmds.select(clear=True)

    def _bake_driven(self, transforms: List[str], animated: bool = True):
        """Bake onto their own plugs the channels of *transforms* and their
        descendants that the FBX write cannot sample, the nodes a connected
        ``offsetParentMatrix`` places: over the range an *animated* write
        samples, else at the frame a static one is written at. Returns the
        bake's ``SmartBake`` result for :meth:`_unbake`, or None when nothing
        needs it.

        The write samples whatever drives a node's t/r/s plugs (measured, an
        animated write with no bake: a constraint, an expression, an IK chain
        and a blend shape weight a set-driven key drives each read back exact),
        but not what reaches a node any other way: a connected
        ``offsetParentMatrix`` with a constraint or IK upstream is sampled once
        (a stretchy Tube Rig's joints: its animated hose shipped straight), and
        a stretching chain's local compounds its parents' scale (a static send
        of the same bent hose read back 75 off its pose). Only those nodes are
        baked, as the Scene Exporter's Smart Bake task bakes: on an override
        layer, every driver kept, a sheared chain world-fitted, all of it
        restored after the write. A send no matrix drives is not analyzed.

        The bake is the write's scaffolding: it and its restore run outside
        the undo queue, so no undo after a send puts the bake back (each was an
        undo step, and undoing the restore re-applied the bake).
        """
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.core_utils._core_utils import CoreUtils

        nodes = list(transforms) + (
            cmds.listRelatives(transforms, allDescendents=True, fullPath=True) or []
        )
        driven = [
            node
            for node in cmds.ls(nodes, type="transform", long=True) or []
            if any(
                cmds.listConnections(f"{node}.{attr}", source=True, destination=False)
                for attr in SmartBake.MATRIX_ATTRS
            )
        ]
        if not driven:
            return None
        baker = SmartBake(
            objects=driven,
            sample_by=1,
            preserve_outside_keys=True,
            optimize_keys=False,
            bake_blend_shapes=False,
            use_override_layer=True,
            delete_inputs=False,
        )
        with CoreUtils.undo_disabled():
            analysis = baker.analyze()
            if not any(entry.requires_bake for entry in analysis.values()):
                return None
            now = int(round(cmds.currentTime(query=True)))
            result = baker.bake(analysis, time_range=None if animated else (now, now))
        self.logger.info(
            f"{'Animation' if animated else 'Pose'}: {result.baked_count} driven "
            "object(s) baked for the write."
        )
        return result

    def _unbake(self, result, drop_carrier: bool = False) -> None:
        """Put back what :meth:`_bake_driven` baked (its session's restore),
        outside the undo queue as the bake ran; with *drop_carrier* (the send
        found no ``data_internal``), the one the bake's session record made is
        deleted once it holds nothing. Never raises: a restore that fails is
        warned, with the session to restore by hand."""
        from mayatk.anim_utils.smart_bake._smart_bake import SmartBake
        from mayatk.core_utils._core_utils import CoreUtils

        if not result.session_id:
            return
        with CoreUtils.undo_disabled():
            try:
                restored = SmartBake.restore(result.session_id)
            except Exception:  # noqa: BLE001 -- the send is written; say what is left
                restored = None
            if restored is None or not restored.success:
                self.logger.warning(
                    f"The send's bake was not put back: run "
                    f"SmartBake.restore('{result.session_id}') to restore the scene."
                )
            elif drop_carrier:
                self._drop_empty_internal_carrier()

    @staticmethod
    def _drop_empty_internal_carrier() -> None:
        """Delete ``data_internal`` when it holds no value: what a send's bake
        leaves of a carrier it made only for its session record, cleared by the
        restore. Called only for a carrier the send made
        (``DataNodes.discard_if_empty`` keeps a scene's private carrier by
        contract)."""
        from mayatk.node_utils.data_nodes import DataNodes

        node = DataNodes.get_internal_node(create=False)
        values = DataNodes.values(ptk.Scope.PRIVATE).values()
        if node is None or any(value not in ("", None) for value in values):
            return
        cmds.lockNode(node, lock=False, lockName=False)
        cmds.delete(node)

    def _usd_options(
        self, params: Dict[str, Any], transforms: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """``cmds.mayaUSDExport`` flags derived from the bridge params.

        :attr:`UsdUtils.INTERCHANGE_EXPORT_OPTIONS` (the pull route's live-verified
        set, reasons documented there), not a new guess.

        Params map where USD has a native answer and are reported where it has
        none: ``INCLUDE_MATERIALS`` off is ``shadingMode='none'``; ``INCLUDE_LIGHTS``, where the send says it is off,
        filters the light types out (``filterTypes``: each light's shape is
        left out and its transform written as a plain Xform, its children
        kept, the FBX route's null; mayaUsd's ``excludeExportTypes``
        ``Lights`` drops the transform and everything under it, both measured
        on 0.30); ``INCLUDE_ANIMATION`` samples only the frames that
        carry motion (:meth:`UsdUtils.sampling_frame_range` -- ``frameRange`` is a
        direct multiplier on export cost); ``TRIANGULATE`` has no USD export
        flag and is logged as inert rather than silently dropped. A layer names
        the texture files by absolute path: there is nothing to embed. Bridges
        needing a different surface override this.
        """
        options = dict(
            UsdUtils.INTERCHANGE_EXPORT_OPTIONS,
            shadingMode=(
                "useRegistry" if bool(params.get("INCLUDE_MATERIALS", True)) else "none"
            ),
        )
        if not bool(params.get("INCLUDE_LIGHTS", True)):
            from mayatk.core_utils.plugins._plugins import Plugins
            from mayatk.light_utils._light_utils import LightUtils

            # Maya's lights are a ``light``; Arnold's, locators, are named
            # where they exist (mayaUsd warns of a type it does not know).
            arnold = LightUtils.ARNOLD_LIGHT_TYPES if Plugins.is_loaded("mtoa") else ()
            options["filterTypes"] = ["light", *arnold]
        if self._includes_animation(params):
            frame_range = UsdUtils.sampling_frame_range(transforms)
            if frame_range:
                options["frameRange"] = frame_range
        if params.get("TRIANGULATE"):
            self.logger.warning(
                "TRIANGULATE has no USD export flag and is not applied on the USD carrier."
            )
        return options

    def _export_usd(
        self, transforms: List[str], usd_path: str, params: Dict[str, Any]
    ) -> None:
        """Export *transforms* to *usd_path*; restore the PRIOR selection afterwards.

        The USD twin of :meth:`_export_fbx`; ``INCLUDE_MATERIALS`` off exports
        with ``shadingMode='none'``. No ``data_export`` carrier rides it (:meth:`UsdUtils.export`
        leaves every one out): the records travel with the FBX route.

        Refuses an instanced selection unless :attr:`usd_flattens_instances`:
        the export is flat (see :attr:`UsdUtils._DEFAULT_EXPORT_OPTIONS`), so
        every instance would arrive as its own independent mesh -- the silent
        structural loss FBX never has, and the reason the USD carrier stays
        opt-in. The refusal names the shapes and the route that works.
        """
        # Sharing WITHIN the exported hierarchy only (the mirror of the Blender
        # twin's export-set scope): an instance whose siblings stay behind leaves
        # as one mesh, which is no loss. Maya's export-selection ships every
        # descendant, so "within" means under any exported root.
        exported = set(
            cmds.ls(transforms, long=True) or []
        )  # full paths, like the parents
        roots = tuple(f"{t}|" for t in exported)
        instanced: Dict[str, List[str]] = {}
        for shape, parents in self._instanced_shapes(transforms).items():
            inside = [p for p in parents if p in exported or p.startswith(roots)]
            if len(inside) > 1:
                instanced[shape] = inside
        if instanced:
            copies = sum(len(parents) for parents in instanced.values())
            detail = (
                f"{copies} transform(s) share {len(instanced)} instanced shape(s): "
                + ", ".join(sorted(s.split("|")[-1] for s in instanced))
            )
            if not self.usd_flattens_instances:
                raise RuntimeError(
                    "The USD carrier exports FLAT -- instancing would not survive "
                    f"the hand-off ({detail}). Send via FBX, which carries instances "
                    "natively, or un-instance the selection first."
                )
            self.logger.warning(
                f"USD carrier: instancing is flattened for this hand-off ({detail})."
            )

        with FbxUtils.export_prepared(
            self._handoff_context(transforms, writer="usd"),
            stagers=self._export_stagers(),
        ):
            options = self._usd_options(params, transforms)
            prior = cmds.ls(selection=True, long=True) or []

            Path(usd_path).parent.mkdir(parents=True, exist_ok=True)
            self.logger.info(f"Exporting {len(transforms)} object(s) to {usd_path}")
            try:
                UsdUtils.export(
                    file_path=usd_path,
                    objects=list(transforms),
                    options=options,
                    selection_only=True,
                )
            finally:
                existing = cmds.ls(prior, long=True) if prior else []
                if existing:
                    cmds.select(existing, replace=True)
                else:
                    cmds.select(clear=True)

    @staticmethod
    def _instanced_shapes(transforms: List[str]) -> Dict[str, List[str]]:
        """``{shape: [instance transform, ...]}`` for shapes anywhere under
        *transforms* worn more than once -- deduped by the shape's instance GROUP,
        not its path (an instanced shape has one full DAG path PER instance, so
        keying on the path would count one shared wall N times).

        The scan walks DESCENDANTS, because every caller is guarding an export and
        Maya's export-selection ships the whole subtree. ``get_instanced_shapes``
        reads a node's DIRECT child shapes, so a scan of the handed-in transforms
        alone is blind to the common case: select a GROUP of instanced walls and it
        reports nothing, and the flat USD lands as N independent meshes with no
        refusal and no warning. ``save_as`` hits this every time -- it hands DAG
        roots.
        """
        out: Dict[str, List[str]] = {}
        seen: set = set()
        for obj in transforms or []:
            for shape in (
                NodeUtils.get_instanced_shapes(str(obj), descendants=True) or []
            ):
                parents = (
                    cmds.listRelatives(shape, allParents=True, fullPath=True) or []
                )
                key = tuple(sorted(parents))
                if key in seen:
                    continue
                seen.add(key)
                out[shape] = parents
        return out

    #: A transform channel's family: the far side's axis conversion may mix the
    #: channels of one family, never two, so a step frame is carried per family.
    _STEP_FAMILIES = {
        family + axis: family
        for family in ("translate", "rotate", "scale")
        for axis in "XYZ"
    }

    @staticmethod
    def stepped_keys(
        nodes: Optional[List[str]] = None, spell: Optional[Callable] = None
    ) -> Dict[str, Dict[str, List[float]]]:
        """The hand-off manifest's ``stepped_keys`` (``ptk.HandoffManifest.
        STEPPED_KEYS``): ``{node: {channel: [frames]}}``, the keys whose out
        tangent is ``step``.

        FBX carries the key, but Blender's importer makes every key LINEAR, so a
        Maya hold arrived as a ramp to the next key (a production scene's
        SCREWDRIVER steps at 12 and holds to 731; pulled, it moved the whole
        way).  blendertk's ``MayaSceneImport`` makes the listed keys CONSTANT
        again.  *channel* is a transform family (``translate`` / ``rotate`` /
        ``scale``) -- a frame listed only where every animated channel of the
        family keys it with a step -- or a custom attribute's name.  Shared by the
        Blender bridge's send and the pull's conversion template.

        Parameters:
            nodes: The transforms to read (long names); ``None`` -- every one
                in the scene.
            spell: How the far side names a node (default: its leaf).

        Returns:
            The section, ``{}`` when no listed curve steps.
        """
        spell = spell or (lambda name: str(name).split("|")[-1])
        kinds = ("animCurveTL", "animCurveTA", "animCurveTU")
        if nodes is None:
            wanted, curves = None, cmds.ls(type=kinds) or []
        else:
            # The nodes' own curves, not every curve in the scene.
            wanted = set(cmds.ls(nodes, long=True) or [])
            if not wanted:
                return {}
            driving = cmds.listConnections(
                sorted(wanted),
                source=True,
                destination=False,
                type="animCurve",
                skipConversionNodes=True,
            )
            curves = cmds.ls(sorted(set(driving or [])), type=kinds) if driving else []
        # node -> channel -> {attr: (keyed frames, stepped frames)}
        found: Dict[str, Dict[str, Dict[str, tuple]]] = {}
        for crv in curves or []:
            tangents = cmds.keyTangent(crv, query=True, outTangentType=True) or []
            if "step" not in tangents:
                continue
            times = cmds.keyframe(crv, query=True, timeChange=True) or []
            steps = {t for t, tan in zip(times, tangents) if tan == "step"}
            plugs = (
                cmds.listConnections(
                    crv + ".output",
                    source=False,
                    destination=True,
                    plugs=True,
                    skipConversionNodes=True,
                )
                or []
            )
            for plug in plugs:
                node = plug.split(".", 1)[0]
                if not cmds.objectType(node, isAType="transform"):
                    continue
                if wanted is not None and not (
                    set(cmds.ls(node, long=True) or []) & wanted
                ):
                    continue
                try:
                    attr = cmds.attributeName(plug, long=True)
                except Exception:  # an element plug: not a channel
                    continue
                channel = MayaExportMixin._STEP_FAMILIES.get(attr, attr)
                found.setdefault(node, {}).setdefault(channel, {})[attr] = (
                    set(times),
                    steps,
                )
        out: Dict[str, Dict[str, List[float]]] = {}
        for node, channels in found.items():
            for channel, curves in channels.items():
                # The family's channels that step nowhere still veto a frame
                # they key without a step: Blender steps the whole family.
                for attr, family in MayaExportMixin._STEP_FAMILIES.items():
                    if family != channel or attr in curves:
                        continue
                    for crv in (
                        cmds.listConnections(
                            f"{node}.{attr}",
                            source=True,
                            destination=False,
                            type="animCurve",
                            skipConversionNodes=True,
                        )
                        or []
                    ):
                        keyed = cmds.keyframe(crv, query=True, timeChange=True)
                        curves[attr] = (set(keyed or []), set())
                # Blender's importer keys every transform curve of an object
                # at the union of their times, so a family frame is listed
                # only where EVERY animated channel of it (more than one key)
                # keys it with a step: a sibling moving through it unkeyed
                # would get a key there, made CONSTANT, and hold where Maya
                # ramps.  Not listed, a step plays as the ramp it was before
                # the manifest carried steps (BACKLOG 2026-10-12).
                animated = [steps for keyed, steps in curves.values() if len(keyed) > 1]
                frames = sorted(set.intersection(*animated)) if animated else []
                if frames:
                    out.setdefault(spell(node), {})[channel] = frames
        return out


class BridgeHost:
    """What a bridge panel asks of Maya: a Scope's objects, what a send of them
    ships, and where an optional package installs.

    The host half of tentacle's shared bridge panels (``slots/tools/_bridge``),
    reached as ``mtk.BridgeHost``; blendertk's ``BridgeHost`` mirrors it by name
    and signature. Stateless: each call reads the scene it is made in.
    """

    @staticmethod
    def resolve_scope(scope: str, bridge=None) -> List[str]:
        """The objects a ``SCOPE`` word names (``uitk.bridge.Parameters.scope_spec``).

        Mesh shapes and transforms come back as they are; the engines'
        :class:`MayaExportMixin` coerces them to transforms. ``"selected"`` is the
        default AND the fallback for an unknown word: an unrecognized scope must
        never silently widen a send to the whole scene. The precedence is
        :class:`pythontk.HandoffScope`'s; this supplies Maya's scene reads.

        Parameters:
            scope: ``"selected"``, ``"all"`` or ``"visible"``.
            bridge: The panel's engine, or ``None``. Entire Scene asks its
                whole-scene hook first (``MayaExportMixin._scene_objects``: the DAG
                roots minus the startup cameras, the set ``save_as`` ships), so
                group and locator transforms reach the exporter and the hierarchy
                travels -- a mesh-only read re-rooted every child on the far side.
                With no engine, or one whose hook does not answer (an RPC baker's),
                Entire Scene is the scene's meshes.

        Returns:
            The long names in scope.
        """

        def scene_hook():
            hook = getattr(bridge, "_scene_objects", None)
            return hook() if hook is not None else None

        return ptk.HandoffScope.resolve(
            scope,
            selected=lambda: cmds.ls(selection=True, long=True) or [],
            all=(
                scene_hook,
                lambda: cmds.ls(type="mesh", noIntermediate=True, long=True) or [],
            ),
            # The export mixin's static read, with or without an engine: one
            # implementation of "visible".
            visible=lambda: MayaExportMixin._visible_objects(),
        )

    @staticmethod
    def scope_closure(objects, params: Optional[Dict[str, Any]] = None) -> List[str]:
        """What a send of the scoped *objects* ships: the objects as they are.

        Maya's export-selection writes each object's subtree itself, so a scoped
        group ships its group with no closure here (blendertk's mirror adds the
        hierarchy Blender's FBX would otherwise drop).

        Parameters:
            objects: What :meth:`resolve_scope` returned.
            params: The send's parameters (unread here; the mirror reads ``SCOPE``).

        Returns:
            *objects*, as a list.
        """
        return list(objects)

    @staticmethod
    def install_package(spec: str) -> None:
        """Install the pip requirement *spec* where this session imports from.

        Maya's interpreter keeps its user site on ``sys.path``, so uitk's default
        install is the answer: ``pip install --user`` driven through mayapy, never
        ``maya.exe`` (blendertk's mirror installs into Blender's user modules).

        Parameters:
            spec: A requirement, e.g. ``somepackage>=1.0``.
        """
        from uitk import OptionalPackageManager

        OptionalPackageManager.default_install(spec)
