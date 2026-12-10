# !/usr/bin/python
# coding=utf-8
"""Shadow Rig engine — a projected-shadow rig for engine export.

:class:`ShadowRig` builds a ground plane carrying the targets' projected
shadow and drives it to follow the source; its live viewport overlay is
:class:`~mayatk.rig_utils.shadow_rig.shadow_preview.ShadowPreview`. The panel
is tentacle's (``slots/tools/shadow_rig.py``).
"""

import os
import hashlib
import math

import numpy as np

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om2
except ImportError:
    pass
import pythontk as ptk

# From this package:
from mayatk import NodeUtils
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.units import Units
from mayatk.display_utils._display_utils import DisplayUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils.attributes._attributes import Attributes


class ShadowRig(ptk.LoggingMixin):
    """Projected shadow for engine export (Unity, WebXR).

    A single quad plane on the ground carrying the target's shadow as a PNG
    texture. The shadow is the target's geometry projected onto the ground
    through the source — the real thing, not a side view: an overhead source
    draws the footprint, a low sun the long stretched shape, a near lamp the
    perspective-grown head, and a source with a size (an area light, the
    sun's half-degree disc) a penumbra that widens away from the contact.
    The projection lives in ``pythontk.ShadowProjection``; the DCC supplies
    the geometry and the source, and writes the PNG.

    Between rasterizations the plane follows the projection's *model* — the
    shadow of the target's bounding cylinder, a handful of ratios an
    expression evaluates per frame — so its direction, reach, perspective
    growth and slide (a target leaving the ground) track the source and the
    target live. The canvas the PNG was drawn into is stamped on the plane as
    fractions of that model, which is what re-places it at any light
    position with a grounded target's feet kept under the silhouette's;
    **Follow Source** (:meth:`auto_recalculate`) re-renders the PNG as soon
    as the silhouette itself has gone stale -- the source, or the target
    under it, moved past :attr:`AUTO_RECALCULATE_DEG` -- and **Recalculate
    Silhouette** / **Reproject** do it by hand (a rig is reported stale at
    export past :attr:`_STALE_BEARING_DEG`). The plane's transform channels
    bake to keyframes for FBX; its fade is never keyed -- every reader
    evaluates it from the record (``ptk.ShadowProjection.fade``).

    Sources: any transform (the rig reads its world position) — a locator, a
    point/spot/area light — or a ``directionalLight``, whose *direction*
    (world -Z) is projected along instead of a position, the way a sun works.

    Opacity: the source-size penumbra is in the PNG; the fade
    (``ptk.ShadowProjection.fade``, from the stamps the record publishes)
    lightens a shadow as it elongates (``falloffPower``), kills it when the
    source drops below the target, and fades a target rising off the ground
    (``fadeHeight``). The expression writes it to the plane's material (its
    ``<plane>_fade`` node, :attr:`FADE_SUFFIX`), composed over the plane's
    own ``opacity`` (the RenderOpacity preset, the authored value, 1 unless
    an artist animates it): the viewport's preview of what every reader
    evaluates, on nothing the exporter reads -- driving the plane's
    ``opacity``, the preview was baked into every take a write makes.

    Material: ``standardSurface`` with the silhouette in ``baseColor`` (black
    RGB, silhouette in alpha) and ``file alpha x opacity x fade`` into the
    shader's opacity — the one wiring VP2 renders per pixel (the StingrayPBS graphs
    can't preview the fade; measured 2026-09-02).

    Workflow for Unity:
    1. Create shadow with ShadowRig.create()
    2. Export through the Scene Exporter — its smart-bake task bakes the
       expression non-destructively, and the rig publishes a
       ``shadows`` channel on the ``data_export`` carrier
       (produced fresh at export time: ``FbxUtils.PRODUCERS``). For
       File > Export, the Game Exporter and the bridges, bake first with
       ShadowRig.bake() (or the panel's Bake to Keyframes button).
    3. In Unity: with an importer of the record installed, the
       import is automatic (unlit-transparent material bound to the
       silhouette, shadow casting/receiving + probes off). The silhouette
       PNG is an ordinary material texture, so Embed Textures ships it.
    4. WebXR / GLB: the sidecar's base-colour and alpha-mode sections carry
       the silhouette and the blend mode, and its unlit section marks the
       material ``KHR_materials_unlit`` (lit, the environment's specular
       made a shadow brighter than its floor); the record rides the GLB
       as it stands, every plane's horizon map with it.

    A shadow that no longer moves (its links broken on purpose) becomes a
    plain textured plane with :meth:`detach_planes` -- one unlit
    ``surfaceShader`` and one PNG, nothing of the rig left to export.

    Re-attaching: :meth:`for_node` / :meth:`from_plane` rebuild an instance
    from the stamps on an existing plane (the plane, its group, a target, the
    source, or any support node resolves it), for :meth:`set_source`,
    :meth:`rebuild`, :meth:`unbake_planes`, :meth:`refresh_silhouette` and
    :meth:`delete_rigs` — the panel's Utility section.
    """

    MODES = ("orbit",)
    DEFAULT_SOURCE_NAME = "shadow_source"
    #: Where a new source stands when there is nothing to measure (:meth:`source_position`).
    DEFAULT_SOURCE_POSITION = (5, 10, 5)
    # The RenderOpacity preset's attr: the plane's authored opacity, which the
    # material multiplies the silhouette by (with the preview fade).
    OPACITY_ATTR = "opacity"
    #: The material node the expression writes the preview fade to: a
    #: ``multDoubleLinear``, ``input1`` the plane's authored ``opacity``,
    #: ``input2`` the fade, its output the silhouette's multiplier. A preview
    #: on the material, never on the plane: what drives an attribute the
    #: exporter reads ships baked in every take (measured, 2026-11-08: the
    #: plane's ``opacity`` keyed in the shot and the shotless take alike),
    #: and every reader fades the plane itself from the record.
    FADE_SUFFIX = "_fade"
    # The transform channels the expression drives (and bake() keys). The fade
    # is never keyed: every reader evaluates it from the record (shadows v3).
    BAKE_CHANNELS = (
        "translateX",
        "translateY",
        "translateZ",
        "rotateY",
        "scaleX",
        "scaleZ",
    )
    # Multi message attr on the plane linking every support node this rig
    # created — delete_rigs' rename-proof teardown manifest.
    _MEMBER_ATTR = "shadowRigMembers"
    # The working unit the plane's expression was made in: the unit of every
    # length stamp (groundHeight, objectHeight, footprintRadius, sourceSize) --
    # an expression keeps the units it was made in. See :meth:`rig_unit`.
    _UNIT_ATTR = "shadowRigUnit"
    # Message links from the plane to what the rig was built FROM — the
    # rename-proof handles refresh_silhouette needs once the Python instance
    # (and, after a bake, the decomposeMatrix connections) are gone.
    _TARGETS_ATTR = "shadowRigTargets"
    _SOURCE_ATTR = "shadowRigSource"
    # The unit 3D direction (source -> contact; a directional light's own
    # direction) the silhouette was rasterized from, in the contact's own
    # frame, so a moved source -- or a target turned or carried under it --
    # reads as stale (at export, and to Follow Source).
    _BEARING_ATTRS = ("silhouetteBearingX", "silhouetteBearingY", "silhouetteBearingZ")
    # The canvas the PNG covers (pythontk ShadowProjection.fractions): its
    # far edge in projected-head radii from where the head lands, its near
    # edge as a fraction of that far edge, its sides as fractions of the
    # width — what the expression re-places the plane from at any light
    # position, the anchor (a grounded target's feet) keeping its place in
    # the texture.
    _CANVAS_ATTRS = ("canvasU0", "canvasU1", "canvasW0", "canvasW1")
    _RECURSIVE_ATTR = "silhouetteRecursive"
    _STALE_BEARING_DEG = 10.0
    # The stale test's second yardstick: how far the source sat from the
    # contact when the silhouette was drawn (0 for a directional source). A
    # positional source moved in or out along the same bearing changes the
    # drawn shape too (perspective growth), and the bearing alone misses it.
    _DISTANCE_ATTR = "silhouetteDistance"
    # The third: each target's world matrix in the contact's frame when the
    # silhouette was drawn (a digest). A Combined rig is one rigid caster -- one
    # map, one anchor -- so a member moved on its own changes what it draws
    # while the source's bearing in the contact's frame does not move at all.
    _LAYOUT_ATTR = "silhouetteLayout"
    #: Follow Source (:meth:`auto_recalculate`) re-renders a silhouette once
    #: its source has moved this far: degrees of bearing, or this fraction of
    #: its distance -- tight enough to read as live, loose enough that a
    #: nudge does not rewrite the PNG.
    AUTO_RECALCULATE_DEG = 2.0
    AUTO_RECALCULATE_DISTANCE = 0.1
    #: Softness, on a SOURCE transform (the panel's Softness control): the
    #: diameter the shadow gives the source, in world units -- for a
    #: directional light its angular diameter in DEGREES -- overriding the
    #: light's own physical size (:meth:`source_size`). Absent = physical.
    SOFTNESS_ATTR = "shadowSoftness"
    # Follow Source's state: the ScriptJobManager owner its callbacks hang
    # off, the transforms already watched (long names), and whether a
    # deferred re-render is queued (one per idle, however many attribute
    # sets a drag produces).
    _AUTO_OWNER = "ShadowRig.auto_recalculate"
    # The per-node callbacks under their own owner, so a re-arm (a scene
    # opened) drops the ones on nodes that no longer exist instead of
    # piling new ones on top.
    _AUTO_NODES_OWNER = "ShadowRig.auto_recalculate.nodes"
    _auto_on = False
    _auto_pending = False
    _auto_watched: set = set()
    # The plane mesh is built at unit size, so a baked scale reads as the
    # canvas extent in world units.
    PLANE_SIZE = 1.0

    #: Rig types, in the order the panel lists them -- the record's
    #: (``ptk.ShadowRecord.RIG_TYPES``). ``projected`` draws one
    #: silhouette the expression re-places; ``horizon`` adds a height-field
    #: map (``pythontk.ShadowHorizon``) the engine marches per frame so the
    #: outline follows a runtime light — see
    #: ``pythontk/docs/reference/formats/shadow_planes.md``.
    RIG_TYPES = ptk.ShadowRecord.RIG_TYPES
    _TYPE_ATTR = "shadowRigType"
    #: The engine places the quad from the source node at runtime while this
    #: is on; off leaves the imported keys alone.
    FOLLOW_ATTR = "followSource"
    #: Silhouette atlas stamps: the atlas PNG's basename and the plane's inset
    #: rect in it (``scaleX, scaleY, offsetX, offsetY``, bottom-left origin).
    _ATLAS_TEX_ATTR = "atlasTexture"
    _ATLAS_RECT_ATTRS = ("atlasScaleX", "atlasScaleY", "atlasOffsetX", "atlasOffsetY")
    #: Horizon map stamps (the record's ``horizon`` block).
    _HORIZON_TEX_ATTR = "horizonTexture"
    _HORIZON_INT_ATTRS = ("horizonSize", "horizonSpans", "horizonLevels")
    # The footprint the map covers, in the contact's frame, and the height a
    # 16-bit channel value of 65535 stands for: the map's own scale, apart
    # from the plane's live ``maxStretch`` (a placement cap the user can
    # retune afterwards without a re-bake).
    _HORIZON_FLOAT_ATTRS = (
        "horizonBoundsA0",
        "horizonBoundsA1",
        "horizonBoundsB0",
        "horizonBoundsB1",
        "horizonHeightScale",
    )
    _HORIZON_RECT_ATTRS = (
        "horizonScaleX",
        "horizonScaleY",
        "horizonOffsetX",
        "horizonOffsetY",
    )
    _HORIZON_HASH_ATTR = "horizonHash"
    #: The atlas the horizon block was packed into (the record's
    #: ``horizon.texture`` while packed) and the per-plane silhouette PNG a
    #: packed plane's file node no longer names.
    _HORIZON_ATLAS_ATTR = "horizonAtlas"
    _SILHOUETTE_ATTR = "silhouetteTexture"
    #: Each packed tile's pixel rect (row0, row1, col0, col1): Recalculate
    #: rewrites the texels in place without a repack.
    _ATLAS_PIXEL_ATTRS = ("atlasRow0", "atlasRow1", "atlasCol0", "atlasCol1")
    _HORIZON_PIXEL_ATTRS = ("horizonRow0", "horizonRow1", "horizonCol0", "horizonCol1")
    #: The map's bearing frame in FBX / glTF axes: Maya's contact-local +X
    #: and +Z (the contract's ``frame_a`` / ``frame_b``).
    HORIZON_FRAME = ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0))
    #: The ``shadows`` schema this producer writes -- stamped by the
    #: ``ptk.SceneRecords.SHADOWS`` declaration, never spelled here.
    METADATA_VERSION = ptk.SceneRecords.SHADOWS.version
    #: Atlas PNG per rig type, beside the silhouettes in ``sourceimages``.
    ATLAS_BASENAMES = {
        "projected": "shadow_atlas_projected.png",
        "horizon": "shadow_atlas_horizon.png",
    }

    def __init__(
        self,
        targets=None,
        light=None,
        ground_height=0.0,
        mode="orbit",
        source_name=None,
        name_base=None,
    ):
        # Accept single target or list of targets
        if targets is None:
            self.targets = []
        elif isinstance(targets, (list, tuple)):
            self.targets = [str(t) for t in targets]
        else:
            self.targets = [str(targets)]

        self.light = str(light) if light else None
        self.shadow_plane = None
        self.contact_locator = None
        self.ground_height = float(ground_height)
        self.shader = None
        self.opacity_mult = None
        self.fade_node = None
        self.texture_path = None
        self.group = None
        self.plane_size = self.PLANE_SIZE
        self.object_height = 0.0
        self.footprint_radius = 0.0
        self.canvas = None  # (u0, u1, w0, w1) fractions, once rasterized
        self.mode = self._resolve_mode(mode)
        self.rig_type = self.RIG_TYPES[0]
        self.horizon_path = None  # the horizon map PNG, once baked

        if name_base is not None:
            # Re-attaching to an existing rig (refresh_silhouette): the base is
            # the plane's own and must not be uniquified against itself.
            self._name_base = str(name_base)
            return

        # For naming, use first target or "combined" — uniquified against
        # existing rigs: every rig node/texture is named off this base, and a
        # collision (two multi-target "combined" rigs, or re-creating a
        # target's rig) would delete the older rig's decomposeMatrix nodes
        # out from under its expression and overwrite its silhouette PNG.
        # short_name strips DAG path + namespace: '|' is illegal in the name
        # flag (duplicate leaf names force path-qualified targets) and ':' in
        # the texture filename silently writes an NTFS alternate data stream.
        base = (
            CoreUtils.short_name(self.targets[0])
            if len(self.targets) == 1
            else "combined"
        )
        # One plane per source: a non-default source joins the base so two
        # sources on one target get distinct nodes and PNGs, while the
        # default keeps every existing name (Box_shadow, Box_shadow.png).
        source_leaf = CoreUtils.short_name(source_name) if source_name else ""
        if source_leaf and source_leaf != self.DEFAULT_SOURCE_NAME:
            base = f"{base}_{source_leaf}"
        i, unique = 0, base
        while cmds.objExists(f"{unique}_shadow_grp"):
            i += 1
            unique = f"{base}{i}"
        self._name_base = unique

    @classmethod
    def _resolve_mode(cls, mode):
        """The live mode for *mode*: one of :attr:`MODES`, else ``"orbit"``."""
        mode = str(mode or "orbit").lower()
        return mode if mode in cls.MODES else "orbit"

    # ------------------------------------------------------------- measure
    def _world_bbox(self):
        """``exactWorldBoundingBox`` over the targets' MESH geometry only.

        Helper shapes parented under a target — this rig's own contact
        locator, most notably — must not pollute the measurement (the
        locator sits at min-Y, so including it inflates ``objectHeight``
        by its display size). Mirrors blendertk's empty-skipping bounds.
        """
        return self._mesh_bounds(self.targets)

    @staticmethod
    def _mesh_bounds(targets):
        """:meth:`_world_bbox` for *targets*: their mesh geometry's
        ``exactWorldBoundingBox`` (six floats), intermediate shapes left out."""
        shapes = []
        for t in targets:
            shapes += cmds.ls(t, type="mesh") or []  # target may BE a shape
            shapes += cmds.listRelatives(t, ad=True, type="mesh", fullPath=True) or []
        # Intermediate (Orig) shapes hold pre-deformation geometry — a skinned
        # target posed away from bind pose would union its bind pose into the
        # measurement, skewing objectHeight / plane size / center.
        shapes = cmds.ls(shapes, noIntermediate=True) or []
        if not shapes:
            return cmds.exactWorldBoundingBox(targets)
        return cmds.exactWorldBoundingBox(shapes)

    @staticmethod
    def has_mesh_geometry(node, recursive=True):
        """Does *node* carry (or, with *recursive*, contain) mesh geometry a
        shadow can be cast from? False for lights, locators, empty groups."""
        node = str(node)
        if not cmds.objExists(node):
            return False
        if cmds.ls(node, type="mesh", noIntermediate=True):
            return True
        if cmds.listRelatives(node, shapes=True, type="mesh", noIntermediate=True):
            return True
        if recursive and cmds.listRelatives(node, ad=True, type="mesh"):
            return True
        return False

    def _contact_parent(self):
        """Where the contact hangs: on what moves EVERY target with it -- the
        targets' lowest common ancestor (a group they share, or the target
        the others hang under; a single target itself) -- or None when they
        share nothing, and :meth:`create` puts it in the rig's own group at
        the world origin. Under the first target, the set's frame followed
        one member of it."""
        paths = [
            cmds.ls(t, long=True)[0] for t in self.targets if cmds.ls(t, long=True)
        ]
        if not paths:
            return None
        common = []
        for level in zip(*(p.strip("|").split("|") for p in paths)):
            if len(set(level)) != 1:
                break
            common.append(level[0])
        node = "|" + "|".join(common) if common else None
        if node and not cmds.objectType(node, isAType="transform"):
            # a shape target: its transform
            node = (cmds.listRelatives(node, parent=True, fullPath=True) or [None])[0]
        return node

    def create_contact_locator(self):
        """Create a locator at the lowest point of the combined objects to act
        as the shadow anchor, hung on :meth:`_contact_parent`."""
        bbox = self._world_bbox()
        # BBox is [xmin, ymin, zmin, xmax, ymax, zmax]
        center_x = (bbox[0] + bbox[3]) / 2.0
        min_y = bbox[1]
        center_z = (bbox[2] + bbox[5]) / 2.0

        self.contact_locator = cmds.spaceLocator(name=f"{self._name_base}_contact_loc")[
            0
        ]
        cmds.setAttr(
            f"{self.contact_locator}.translate",
            center_x,
            min_y,
            center_z,
            type="double3",
        )
        cmds.setAttr(
            f"{self.contact_locator}.localScale", 0.2, 0.2, 0.2, type="double3"
        )

        parent = self._contact_parent()
        if parent:
            self.contact_locator = cmds.parent(self.contact_locator, parent)[0]
        return self.contact_locator

    def _independent_movers(self):
        """The targets keyed to move relative to the contact: a key on the
        target's transform, or on an ancestor below the contact's parent.
        A Combined rig's map and anchor follow the contact alone, so at
        runtime their shadows stay where they were drawn."""
        parent = cmds.listRelatives(self.contact_locator, parent=True, fullPath=True)
        stop = parent[0] if parent else ""
        channels = ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz")
        movers = []
        for target in self.targets:
            node = (cmds.ls(target, long=True) or [""])[0]
            while node and node != stop and not stop.startswith(node + "|"):
                if cmds.keyframe(
                    node, attribute=channels, query=True, keyframeCount=True
                ):
                    movers.append(target)
                    break
                node = node.rsplit("|", 1)[0]
        return movers

    # -------------------------------------------------------------- source
    @classmethod
    def ensure_source(cls, source_name=DEFAULT_SOURCE_NAME, position=None, targets=None):
        """The transform named *source_name*, created as a locator if absent:
        at *position*, else above *targets* (:meth:`source_position`), else at
        :attr:`DEFAULT_SOURCE_POSITION`. An existing source is never moved.

        Any transform is a valid source — the rig reads its world position —
        so a light (e.g. one built by ``LightUtils.lights_from_geometry``)
        resolves here as-is; a ``directionalLight`` is projected along its
        direction instead. A path-qualified or namespaced name resolves the
        same way, and a light SHAPE's name resolves to its transform. The
        panel calls this at preview enable, OUTSIDE the preview contract, so
        a source the user then positions survives every refresh and the
        commit replay (built inside the contract it was deleted and
        recreated at the default position on each).

        Raises:
            ValueError: the name is taken by a non-transform (a shader, a
                set...) — the build would fail deep in the expression.
        """
        source_name = str(source_name or cls.DEFAULT_SOURCE_NAME)
        if cmds.objExists(source_name):
            existing = cmds.ls(source_name, transforms=True, long=True)
            if not existing:
                shapes = cmds.ls(source_name, shapes=True, long=True) or []
                parents = (
                    cmds.listRelatives(shapes[0], parent=True, fullPath=True)
                    if shapes
                    else None
                )
                if parents:
                    return parents[0]
                raise ValueError(
                    f"Existing node '{source_name}' is not a transform — "
                    "choose a different shadow-source name."
                )
            if len(existing) > 1:
                cls.logger.warning(
                    f"Ambiguous shadow source '{source_name}' matched "
                    f"{len(existing)} transforms; using {existing[0]}."
                )
            return existing[0]

        if position is None:
            position = cls.source_position(targets) if targets else cls.DEFAULT_SOURCE_POSITION
        light = cmds.spaceLocator(name=source_name)[0]
        cmds.setAttr(
            f"{light}.translate",
            position[0],
            position[1],
            position[2],
            type="double3",
        )
        cmds.setAttr(f"{light}.localScale", 1, 1, 1, type="double3")
        # Yellow color
        shapes = NodeUtils.get_shapes(light, no_intermediate=False)
        if shapes:
            shape = shapes[0]
            cmds.setAttr(f"{shape}.overrideEnabled", True)
            cmds.setAttr(f"{shape}.overrideColor", 17)
        # Created OUTSIDE any Preview contract (see above), so the Preview's
        # own isolation pass never sees it: a user in "view selected" would
        # get an invisible source to position. No-op unless a panel isolates.
        DisplayUtils.add_to_isolation_set(light)
        return light

    @classmethod
    def source_position(cls, objects, sources=None, recursive=True) -> tuple:
        """Where a new source stands for *objects*: above the shadow casters
        among them (:meth:`shadow_targets`, as Preview builds from: a component
        picks its object, a light or locator is left out), measured as a rig
        measures them (:meth:`_mesh_bounds`), at a key light's angle and as far
        out as they are large (``ptk.ShadowProjection.default_source``; Y up,
        as the rig reads height). :attr:`DEFAULT_SOURCE_POSITION` where nothing
        casts.

        Parameters:
            objects: A selection: objects, their shapes or components.
            sources: The source names a selection may hold (never casters).
            recursive: Whether a group's descendants cast (Include Children).
        """
        try:
            from mayatk.core_utils.preview import OperationError
        except ImportError:  # no Qt (a bare batch): shadow_targets cannot run either
            return cls.DEFAULT_SOURCE_POSITION
        try:
            targets = cls.shadow_targets(CoreUtils.as_strings(objects or []), sources, recursive)
            box = cls._mesh_bounds(targets)
            return ptk.ShadowProjection.default_source(box[:3], box[3:], up=1)
        except (OperationError, ValueError):
            return cls.DEFAULT_SOURCE_POSITION

    def get_or_create_shadow_source(
        self, position=None, source_name=DEFAULT_SOURCE_NAME
    ):
        """Bind this rig to :meth:`ensure_source`'s transform for *source_name*.

        Args:
            position: Initial position if creating new; ``None``: above the
                rig's targets (:meth:`source_position`).
            source_name: Name for the shadow source locator.
        """
        existed = cmds.objExists(str(source_name or self.DEFAULT_SOURCE_NAME))
        self.light = self.ensure_source(source_name, position, targets=self.targets)
        if existed:
            self.logger.info(f"Using existing shadow source: {self.light}")
        return self.light

    @staticmethod
    def _source_shape(source):
        """The source's light shape (long name) or None for a plain transform."""
        if not source or not cmds.objExists(source):
            return None
        shapes = cmds.listRelatives(
            source, shapes=True, fullPath=True, noIntermediate=True
        )
        for shape in shapes or []:
            if "light" in cmds.nodeType(shape, inherited=True):
                return shape
        return None

    @classmethod
    def source_is_directional(cls, source):
        """Is *source* projected along its direction (a ``directionalLight``)
        rather than from its position?"""
        shape = cls._source_shape(source)
        return bool(shape) and cmds.nodeType(shape) == "directionalLight"

    def _source_ray(self):
        """``(position, direction)`` of the source in world space — one of the
        two is None: a directional light shines along its world -Z axis, any
        other transform casts from where it sits."""
        if not self.light or not cmds.objExists(self.light):
            raise ValueError("The shadow source is missing.")
        if self.source_is_directional(self.light):
            m = cmds.xform(self.light, q=True, ws=True, matrix=True)
            d = np.array([-m[8], -m[9], -m[10]], dtype=float)
            n = np.linalg.norm(d)
            return None, tuple(d / n if n > 1e-12 else (0.0, -1.0, 0.0))
        return tuple(cmds.xform(self.light, q=True, ws=True, t=True)), None

    @classmethod
    def source_size(cls, source):
        """The size the shadow gives *source*, the penumbra's cause: its
        Softness when set (:attr:`SOFTNESS_ATTR`; degrees become radians for
        a directional light), else its physical size -- an area light's world
        diameter (its 2x2 local plate x world scale), a point/spot light's
        Arnold radius x2, a directional light's Arnold angle in radians; 0
        (sharp) for a locator or a light without one."""
        if not source or not cmds.objExists(source):
            return 0.0
        directional = cls.source_is_directional(source)
        softness = cls.source_softness(source)
        if softness is not None:
            return math.radians(softness) if directional else softness
        shape = cls._source_shape(source)
        if not shape:
            return 0.0
        kind = cmds.nodeType(shape)
        if kind == "areaLight":
            from mayatk.light_utils._light_utils import LightUtils

            m = cmds.xform(source, q=True, ws=True, matrix=True)
            sx = math.sqrt(m[0] ** 2 + m[1] ** 2 + m[2] ** 2)
            sy = math.sqrt(m[4] ** 2 + m[5] ** 2 + m[6] ** 2)
            # The 2x2 plate is in Maya's internal unit; the rig works in the
            # working one.
            plate = LightUtils.AREA_LOCAL_SIZE * 0.5 * (sx + sy)
            return Units.convert(plate, "internal", "working")
        if kind == "directionalLight":
            if cmds.attributeQuery("aiAngle", node=shape, exists=True):
                return math.radians(cmds.getAttr(f"{shape}.aiAngle"))
            return 0.0
        if cmds.attributeQuery("aiRadius", node=shape, exists=True):
            # A plain float Arnold reads in the internal unit.
            radius = cmds.getAttr(f"{shape}.aiRadius")
            return 2.0 * Units.convert(radius, "internal", "working")
        return 0.0

    def _source_size(self):
        return self.source_size(self.light)

    @classmethod
    def source_softness(cls, source):
        """The Softness set on *source* -- world units, degrees for a
        directional light -- or None when it carries none (its physical
        size applies)."""
        if not source or not cmds.objExists(source):
            return None
        if not cmds.attributeQuery(cls.SOFTNESS_ATTR, node=source, exists=True):
            return None
        return max(float(cmds.getAttr(f"{source}.{cls.SOFTNESS_ATTR}")), 0.0)

    @classmethod
    def set_source_softness(cls, source, value):
        """Give *source* a Softness (added on first use; 0 = sharp) and
        return the shadow planes it lights, in no order -- the ones to
        Recalculate so their penumbra and stamps follow.

        Raises:
            ValueError: *source* is not a transform in the scene.
        """
        if not source or not cmds.objExists(source):
            raise ValueError(f"Shadow source not found: {source!r}")
        if not cmds.attributeQuery(cls.SOFTNESS_ATTR, node=source, exists=True):
            cmds.addAttr(source, ln=cls.SOFTNESS_ATTR, at="double", min=0.0, dv=0.0)
        cmds.setAttr(f"{source}.{cls.SOFTNESS_ATTR}", max(float(value), 0.0))
        return cls.planes_lit_by(source)

    @classmethod
    def planes_lit_by(cls, source):
        """The shadow planes whose stamped source is *source*."""
        wanted = cmds.ls(source, long=True)
        if not wanted:
            return []
        planes = []
        for plane in cls.find_shadow_planes():
            _, linked = cls._rig_links(plane)
            if linked and cmds.ls(linked, long=True) == wanted:
                planes.append(plane)
        return planes

    # ------------------------------------------------- the panel's readings
    @classmethod
    def find_source(cls, name):
        """The existing source named *name* -- its transform's long name (a
        light shape's name resolves to its transform) -- or None: nothing by
        that name yet (:meth:`ensure_source` creates one). Mirrored by
        blendertk's, which returns the object."""
        name = str(name or "")
        if not name or not cmds.objExists(name):
            return None
        found = cmds.ls(name, transforms=True, long=True)
        if found:
            return found[0]
        shapes = cmds.ls(name, shapes=True, long=True) or []
        parents = (
            cmds.listRelatives(shapes[0], parent=True, fullPath=True) if shapes else None
        )
        return parents[0] if parents else None

    @classmethod
    def shadow_targets(cls, objects, sources=None, recursive=True):
        """The shadow casters among *objects* -- what a build of them casts
        from: mesh-bearing transforms that are not one of the *sources* (a
        light or locator in a selection is the source, never a target); a
        component picks its object. What tentacle's Shadow Rig panel builds
        from.

        Parameters:
            objects (list): Nodes -- a selection's transforms, shapes or
                components.
            sources (list/None): The source names; default
                :attr:`DEFAULT_SOURCE_NAME`.
            recursive (bool): A group counts by its descendant meshes (the
                panel's Include Children).

        Returns:
            list: The targets' long names, in order.

        Raises:
            OperationError: Nothing in *objects* can cast a shadow; its causes
                say why (mayatk's Preview shows them).
        """
        from mayatk.core_utils.preview import OperationError

        names = [str(s) for s in (sources or [cls.DEFAULT_SOURCE_NAME])]
        source_nodes = set()
        for name in names:
            if cmds.objExists(name):
                source_nodes.update(cmds.ls(name, long=True) or [])
        # a component picks its object
        nodes = [str(obj).split(".")[0] for obj in objects or []]
        targets, rejected = [], []
        for node in nodes:
            long = (cmds.ls(node, long=True) or [node])[0]
            if long in source_nodes or cls.source_is_directional(node):
                continue
            if cls.has_mesh_geometry(node, recursive):
                if long not in targets:
                    targets.append(long)
            else:
                rejected.append(CoreUtils.leaf_name(node))
        if targets:
            return targets
        causes = []
        if rejected:
            causes.append(
                "Not mesh geometry: "
                + ", ".join(rejected[:6])
                + (" ..." if len(rejected) > 6 else "")
            )
        if nodes and all(
            (cmds.ls(n, long=True) or [None])[0] in source_nodes for n in nodes
        ):
            causes.append(
                "The selection is the shadow source itself -- select the "
                "mesh(es) that cast the shadow."
            )
        if not recursive:
            causes.append(
                "Include Children is off: a group only counts when its "
                "descendant meshes are included."
            )
        raise OperationError(
            "Select the mesh(es) to cast a shadow from.",
            causes=causes,
            title="No shadow targets",
        )

    @staticmethod
    def source_selection():
        """The selection read as shadow sources (the panel's Source From
        Selection): ``(names, fixtures)``. Selected faces are a fixture -- a
        luminaire whose real area light should be the source
        (``LightUtils.lights_from_geometry`` builds it): they come back as
        *fixtures*, with no names. Otherwise *names* are the selected
        transforms in the order picked, long names (a light's shape picks its
        transform). Mirrored by blendertk's, where a mesh in Edit Mode is the
        fixture."""
        sel = cmds.ls(selection=True, long=True) or []
        faces = (
            cmds.filterExpand(*sel, selectionMask=34, expand=True) if sel else None
        ) or []
        if faces:
            return [], faces
        transforms = cmds.ls(sel, transforms=True, long=True) or []
        for shape in cmds.ls(sel, shapes=True, long=True) or []:
            transforms += cmds.listRelatives(shape, parent=True, fullPath=True) or []
        return list(dict.fromkeys(transforms)), []

    @classmethod
    def delete_orphaned_textures(cls, paths):
        """Delete each of *paths* -- a shadow plane's own silhouette or
        horizon PNG -- that no shadow plane in the scene uses any more: what a
        discarded preview pass, or one a later pass renamed, leaves on disk.
        A path a plane still uses and a missing one are left, and so is a
        locked one, named in a warning. Mirrored by blendertk's.

        A stored ``fileTextureName`` may be project-relative (a saved and
        reopened scene), so a plane's is read as Maya resolves it
        (:meth:`MatUtils.resolve_path`, no repair search) and compared as the
        filesystem names it (``ptk.FileUtils.remove_files``' *keep*).

        Returns:
            list: The paths removed.
        """
        live = [
            MatUtils.resolve_path(t, search=False) or t
            for plane in cls.find_shadow_planes()
            for t in (cls._plane_texture_path(plane), cls._plane_horizon_path(plane))
            if t
        ]
        return ptk.FileUtils.remove_files(
            paths or [], warn=cls.logger.warning, keep=live
        )

    # --------------------------------------------------------------- plane
    def _ensure_plane_attr(self, ln, dv, min_val=None, max_val=None, keyable=True):
        """Add a double attr to the shadow plane if it doesn't exist yet
        (double: the canvas fractions and measured constants must round-trip
        exactly between the stamps and the rig instance)."""
        if not cmds.attributeQuery(ln, node=self.shadow_plane, exists=True):
            kwargs = {"ln": ln, "at": "double", "dv": dv, "k": keyable}
            if min_val is not None:
                kwargs["min"] = min_val
            if max_val is not None:
                kwargs["max"] = max_val
            cmds.addAttr(self.shadow_plane, **kwargs)

    def _measure_targets(self):
        """Stamp ``object_height`` / ``footprint_radius`` from the targets'
        world bounds (the bounding cylinder the model projects)."""
        bbox = self._world_bbox()
        self.object_height = max(bbox[4] - bbox[1], 0.001)
        self.footprint_radius = max(
            0.5 * math.hypot(bbox[3] - bbox[0], bbox[5] - bbox[2]), 0.001
        )
        return bbox

    def create_shadow_plane(self):
        """Create the unit quad for the shadow with the keyable shadow attrs
        and the measured constants the expression reads."""
        if not self.targets:
            raise ValueError("Target object(s) required")

        bbox = self._measure_targets()
        self.plane_size = self.PLANE_SIZE
        self.shadow_plane = cmds.polyPlane(
            name=f"{self._name_base}_shadow",
            width=self.plane_size,
            height=self.plane_size,
            sx=1,
            sy=1,
            axis=(0, 1, 0),
        )[0]

        # Art-direction attrs (keyable) + measured constants the expression reads.
        self._ensure_plane_attr("shadowIntensity", 1.0, 0.0, 1.0)
        self._ensure_plane_attr("falloffPower", 1.2, 0.0, 5.0)
        # Cap on the shadow's reach, in object heights (a sun at 9.5 deg).
        self._ensure_plane_attr(
            "maxStretch", ptk.ShadowProjection.DEFAULT_MAX_STRETCH, 0.0, 20.0
        )
        # Rise above the ground at which the shadow has fully faded out.
        self._ensure_plane_attr("fadeHeight", max(2.0 * self.object_height, 0.001), 0.0)
        # World Y of the ground the shadow lies on — an attr rather than a
        # literal in the expression, so a raised floor is a post-create edit.
        self._ensure_plane_attr("groundHeight", self.ground_height, keyable=False)
        self._ensure_plane_attr("basePlaneSize", self.plane_size, keyable=False)
        self._ensure_plane_attr("objectHeight", self.object_height, keyable=False)
        self._ensure_plane_attr("footprintRadius", self.footprint_radius, keyable=False)
        # Canvas fractions (stamped by the rasterizer) and the raster bearing.
        for attr, dv in zip(self._CANVAS_ATTRS, (-1.0, 1.0, -0.5, 0.5)):
            self._ensure_plane_attr(attr, dv, keyable=False)
        for attr in self._BEARING_ATTRS:
            self._ensure_plane_attr(attr, 0.0, keyable=False)
        self._ensure_plane_attr(self._DISTANCE_ATTR, 0.0, keyable=False)
        self._ensure_plane_attr("sourceSize", 0.0, keyable=False)
        if not cmds.attributeQuery(
            self._RECURSIVE_ATTR, node=self.shadow_plane, exists=True
        ):
            cmds.addAttr(self.shadow_plane, ln=self._RECURSIVE_ATTR, at="bool", dv=True)
        # The rig type (the record's ``silhouette.draw``) and the
        # runtime-placement flag.
        if not cmds.attributeQuery(
            self._TYPE_ATTR, node=self.shadow_plane, exists=True
        ):
            cmds.addAttr(self.shadow_plane, ln=self._TYPE_ATTR, dt="string")
        cmds.setAttr(
            f"{self.shadow_plane}.{self._TYPE_ATTR}", self.rig_type, type="string"
        )
        if not cmds.attributeQuery(
            self.FOLLOW_ATTR, node=self.shadow_plane, exists=True
        ):
            cmds.addAttr(
                self.shadow_plane, ln=self.FOLLOW_ATTR, at="bool", dv=True, k=True
            )
        # The fade channel: the RenderOpacity preset (0-1, keyable) so the
        # name and range match what Unity's importer and the visibility
        # producer already read.
        Attributes.apply_preset(self.OPACITY_ATTR, [self.shadow_plane])
        # Measured constants are always restamped to this build's values.
        cmds.setAttr(f"{self.shadow_plane}.groundHeight", self.ground_height)
        cmds.setAttr(f"{self.shadow_plane}.basePlaneSize", self.plane_size)
        cmds.setAttr(f"{self.shadow_plane}.objectHeight", self.object_height)
        cmds.setAttr(f"{self.shadow_plane}.footprintRadius", self.footprint_radius)

        # Keep plane centered - pivot at center, vertices centered around origin
        # The expression handles positioning based on light direction
        cmds.xform(self.shadow_plane, pivots=[0, 0, 0], objectSpace=True)

        # Position at combined targets center
        center_x = (bbox[0] + bbox[3]) / 2.0
        center_z = (bbox[2] + bbox[5]) / 2.0
        cmds.setAttr(
            f"{self.shadow_plane}.translate",
            center_x,
            self.ground_height + self._ground_lift(Units.working()),
            center_z,
            type="double3",
        )

        return self.shadow_plane

    def _gather_world_meshes(self, recursive=True):
        """``[(points, tris)]`` world-space arrays for every target mesh shape.

        Walks transforms first so instanced shapes yield one path per parent
        (otherwise listRelatives dedupes by node and we miss instance copies).
        """
        shapes = []
        for target in self.targets:
            if recursive:
                transforms = [target] + (
                    cmds.listRelatives(target, ad=True, type="transform", fullPath=True)
                    or []
                )
            else:
                transforms = [target]

            target_shapes = []
            for tx in transforms:
                # noIntermediate: an Orig shape holds pre-deformation geometry
                # — rasterizing it draws the bind pose into the silhouette of
                # a posed/skinned target (mirrors _world_bbox's filter).
                tx_shapes = (
                    cmds.listRelatives(
                        tx,
                        shapes=True,
                        type="mesh",
                        fullPath=True,
                        noIntermediate=True,
                    )
                    or []
                )
                target_shapes.extend(tx_shapes)

            if not target_shapes:
                direct_shapes = NodeUtils.get_shapes(target, no_intermediate=True)
                if direct_shapes:
                    target_shapes = direct_shapes

            shapes.extend(target_shapes)

        meshes = []
        for shape in shapes:
            try:
                sel_list = om2.MSelectionList()
                sel_list.add(str(shape))
                fn_mesh = om2.MFnMesh(sel_list.getDagPath(0))
                points = fn_mesh.getPoints(om2.MSpace.kWorld)
                _, tri_verts = fn_mesh.getTriangles()
                pts = np.array([[p.x, p.y, p.z] for p in points], dtype=float)
                tris = np.array(tri_verts, dtype=np.int64).reshape(-1, 3)
                if len(pts) and len(tris):
                    meshes.append((pts, tris))
            except Exception as e:
                self.logger.warning(f"Could not process shape {shape}: {e}")
        return meshes

    # ---------------------------------------------------------- silhouette
    def _source_distance(self):
        """The source's distance from the contact; 0 for a directional one
        (parallel rays: distance means nothing to the drawn shape)."""
        position, direction = self._source_ray()
        if direction is not None:
            return 0.0
        c = np.array(self._contact_point(), dtype=float)
        return float(np.linalg.norm(c - np.array(position, dtype=float)))

    def _stamp_bearing(self, bearing, recursive):
        """Record the unit 3D direction the silhouette was rasterized from
        (source -> contact; a directional light's own direction; in the
        contact's frame), the source's distance, and the descendant flag."""
        if not self.shadow_plane or not cmds.objExists(self.shadow_plane):
            return
        for attr, value in zip(self._BEARING_ATTRS, bearing):
            if cmds.attributeQuery(attr, node=self.shadow_plane, exists=True):
                cmds.setAttr(f"{self.shadow_plane}.{attr}", float(value))
        if cmds.attributeQuery(
            self._DISTANCE_ATTR, node=self.shadow_plane, exists=True
        ):
            cmds.setAttr(
                f"{self.shadow_plane}.{self._DISTANCE_ATTR}", self._source_distance()
            )
        if cmds.attributeQuery(
            self._RECURSIVE_ATTR, node=self.shadow_plane, exists=True
        ):
            cmds.setAttr(f"{self.shadow_plane}.{self._RECURSIVE_ATTR}", bool(recursive))

    #: |det| of the contact frame's axes below which nothing can be measured in
    #: it: a uniform scale under ~1e-4 (Blender keeps a zero scale, Maya clamps
    #: it to 1e-12; either way the offsets in the frame are noise).
    _DEGENERATE_FRAME = 1e-12

    def _layout(self):
        """A digest of each target's world matrix in the contact's frame, to
        1e-4: what the silhouette and the map were drawn of
        (:attr:`_LAYOUT_ATTR`). A digest rather than the matrices: the stamp
        rides the plane into the FBX, and a set of forty members would stamp
        six kilobytes of floats. ``""`` while the contact is scaled to nothing
        (a set popping in from scale 0): Maya clamps the zero to 1e-12
        (measured, 2025), which leaves the frame invertible but every offset in
        it float noise, so the layout is unknowable -- the stale check runs from
        Follow Source's callback and must neither raise nor cry "moved"."""
        frame = self._contact_frame()
        if abs(np.linalg.det(frame[:3, :3])) < self._DEGENERATE_FRAME:
            return ""
        inverse = np.linalg.inv(frame)
        digest = hashlib.md5()
        for target in self.targets:
            if not cmds.objExists(target):
                return "missing"
            world = np.array(
                cmds.xform(target, query=True, matrix=True, worldSpace=True),
                dtype=float,
            ).reshape(4, 4)
            # + 0.0: a -0.0 that rounds from noise must not read as a move
            digest.update((np.round(world @ inverse, 4) + 0.0).tobytes())
        return digest.hexdigest()

    def _stamp_layout(self):
        if self.shadow_plane and cmds.objExists(self.shadow_plane):
            self._ensure_string_attr(
                self.shadow_plane, self._LAYOUT_ATTR, self._layout()
            )

    def _layout_moved(self):
        """Has a target moved relative to the contact since the silhouette was
        drawn -- a member of a Combined rig carried on its own (a set moved
        whole carries its contact along: nothing moved)? False for a plane
        stamped before the layout was, and while the layout is unknowable
        (:meth:`_layout`'s ``""``)."""
        stamped = self._plane_attr(self.shadow_plane, self._LAYOUT_ATTR, "")
        if not stamped:
            return False
        current = self._layout()
        return bool(current) and stamped != current

    def _refit_layout(self):
        """A Combined rig whose members moved apart: the contact back on the
        set's base, the bounding cylinder re-measured and restamped, so the
        one frame and the one model describe the set as it stands."""
        bbox = self._measure_targets()
        base = ((bbox[0] + bbox[3]) / 2.0, bbox[1], (bbox[2] + bbox[5]) / 2.0)
        if self.contact_locator and cmds.objExists(self.contact_locator):
            try:
                cmds.xform(self.contact_locator, worldSpace=True, translation=base)
            except RuntimeError as error:  # locked or driven: the user's call
                self.logger.warning(
                    f"{self.contact_locator}: not moved to the set's new base: {error}"
                )
        for attr, value in (
            ("objectHeight", self.object_height),
            ("footprintRadius", self.footprint_radius),
        ):
            if cmds.attributeQuery(attr, node=self.shadow_plane, exists=True):
                cmds.setAttr(f"{self.shadow_plane}.{attr}", value)

    def _stamp_canvas(self, fractions, source_size):
        """Record the canvas fractions the PNG covers (the expression re-places
        the plane from them) and the source size drawn into it."""
        self.canvas = tuple(float(f) for f in fractions)
        if not self.shadow_plane or not cmds.objExists(self.shadow_plane):
            return
        for attr, value in zip(self._CANVAS_ATTRS, self.canvas):
            if cmds.attributeQuery(attr, node=self.shadow_plane, exists=True):
                cmds.setAttr(f"{self.shadow_plane}.{attr}", value)
        if cmds.attributeQuery("sourceSize", node=self.shadow_plane, exists=True):
            cmds.setAttr(f"{self.shadow_plane}.sourceSize", float(source_size))

    def _contact_point(self):
        """The contact locator's world position (the model's base centre), or
        the measured footprint centre on the targets' underside before the
        locator exists."""
        if self.contact_locator and cmds.objExists(self.contact_locator):
            return tuple(cmds.xform(self.contact_locator, q=True, ws=True, t=True))
        bbox = self._world_bbox()
        return ((bbox[0] + bbox[3]) / 2.0, bbox[1], (bbox[2] + bbox[5]) / 2.0)

    def _max_stretch(self):
        """The plane's ``maxStretch`` (the reach cap, in object heights)."""
        if self.shadow_plane and cmds.attributeQuery(
            "maxStretch", node=self.shadow_plane, exists=True
        ):
            return cmds.getAttr(f"{self.shadow_plane}.maxStretch")
        return ptk.ShadowProjection.DEFAULT_MAX_STRETCH

    def current_model(self):
        """The projection model at the source's CURRENT position, for the
        stamped measurements — what the expression evaluates right now."""
        position, direction = self._source_ray()
        return ptk.ShadowProjection.model(
            self._contact_point(),
            position,
            self.ground_height,
            self.footprint_radius,
            self.object_height,
            up=1,
            direction=direction,
            max_stretch=self._max_stretch(),
        )

    def _current_bearing(self):
        """Unit 3D direction from the source to the contact (a directional
        light: its direction), in the contact's own frame — the stale
        check's yardstick. The contact rides under the target, so a target
        turned or carried to another bearing under the source reads as a
        moved source: the silhouette is one direction's projection of the
        target, whichever end moved."""
        position, direction = self._source_ray()
        if direction is not None:
            world = np.array(direction, dtype=float)
        else:
            c = np.array(self._contact_point(), dtype=float)
            world = c - np.array(position, dtype=float)
        n = float(np.linalg.norm(world))
        if n <= 1e-9:
            return (0.0, -1.0, 0.0)
        # Row-vector convention: world = local @ R, so local = R @ world.
        local = self._rigid_contact_frame()[:3, :3] @ (world / n)
        return tuple(float(v) for v in local)

    def create_silhouette_texture(
        self,
        size=512,
        *,
        recursive=True,
        uniform_alpha=True,
        falloff_power=0.8,
        vertical_weight=0.3,
        blur_amount=1.0,
        path=None,
        refit=True,
        source_size=None,
    ):
        """Rasterize the targets' shadow — their geometry projected onto the
        ground through the source — via ``pythontk.ImgUtils.rasterize_shadow``.

        Args:
            size: Texture resolution. The silhouette is always the projection
                through the source (an overhead source draws the footprint, a
                low one the stretched shape).
            recursive: If True, include descendant meshes (e.g. for groups/locators).
            uniform_alpha: Physically flat shadow (default). False adds the
                stylised contact falloff — alpha fading from the footprint to
                the tip — shaped by ``falloff_power`` / ``vertical_weight``.
            blur_amount: Edge anti-aliasing (pixels). The penumbra a sized
                source draws is separate and physical (see ``source_size``).
            path: Write here instead of ``<scene project texture folder>/<base>_shadow.png``
                (:meth:`default_texture_dir`)
                — :meth:`refresh_silhouette` overwrites a rig's existing file
                in place so the file node and the engine join key stay valid.
            refit: Fit the canvas to the projected shadow and restamp the
                plane's canvas fractions (a live rig). False draws into the
                canvas the stamped fractions denote at the source's current
                position — a baked plane, whose keys already place it there.
            source_size: The source's diameter (world units; a directional
                light's angular diameter in radians) for the penumbra; None
                reads it off the source (:meth:`_source_size`).
        """
        from PIL import Image

        if path:
            self.texture_path = str(path)
            os.makedirs(os.path.dirname(self.texture_path) or ".", exist_ok=True)
        else:
            output_dir = self.default_texture_dir()
            os.makedirs(output_dir, exist_ok=True)
            # Never over another scene's file of the name (_free_path).
            self.texture_path = self._free_path(
                output_dir, f"{self._name_base}_shadow.png", owners=[self.shadow_plane]
            )

        # Forward slashes: the form Maya writes back to a file node, so the
        # rig's own path compares equal to the node's and the exporter's
        # path tasks see one spelling.
        self.texture_path = self.texture_path.replace("\\", "/")

        # World points are in Maya's internal unit; the source, the contact and
        # the stamps the raster places them against are in the working one.
        factor = Units.convert(1.0, "internal", "working")
        meshes = [
            (pts * factor, tris) for pts, tris in self._gather_world_meshes(recursive)
        ]
        if not meshes:
            raise ValueError("No mesh geometry found on the target(s).")
        if not self.object_height or not self.footprint_radius:
            self._measure_targets()

        position, direction = self._source_ray()
        if source_size is None:
            source_size = self._source_size()
        canvas = None
        if not refit and self.canvas is not None:
            canvas = self.current_model().rect(self.canvas)

        # The canvas is measured in the frame the EXPRESSION places the plane
        # in — the contact locator and the stamped constants — not one the
        # raster would re-derive from the meshes (a rotated target moves the
        # two apart).
        rgba, raster = ptk.ImgUtils.rasterize_shadow(
            meshes,
            position,
            self.ground_height,
            size=size,
            up=1,
            direction=direction,
            source_size=source_size,
            max_stretch=self._max_stretch(),
            canvas=canvas,
            contact=self._contact_point(),
            radius=self.footprint_radius,
            height=self.object_height,
            uniform_alpha=uniform_alpha,
            falloff_power=falloff_power,
            vertical_weight=vertical_weight,
            blur_amount=blur_amount,
        )
        Image.fromarray(rgba, "RGBA").save(self.texture_path)
        # A refresh that does not refit drew into the canvas the plane's
        # stamp denotes; keep that stamp rather than the raster's round trip
        # of it, which a collapsed canvas (a source below the head) cannot
        # re-derive.
        keep = self.canvas if (not refit and self.canvas is not None) else None
        self._stamp_canvas(keep or raster.fractions, source_size)
        self._stamp_bearing(self._current_bearing(), recursive)
        self._stamp_layout()

        self.logger.info(
            f"Created silhouette texture: {self.texture_path} "
            f"(reach {raster.model.reach:.3f}, penumbra {raster.penumbra:.3f})"
        )
        return self.texture_path

    # ------------------------------------------------------------ material
    def create_material(
        self, shader_type="standard", stingray_opacity_mode="transparent"
    ):
        """Create material with the silhouette texture.

        Parameters:
            shader_type: ``"standard"`` (standardSurface — the default: VP2
                renders the silhouette AND the fade per pixel, the FBX carries
                the PNG as a real texture, Unity rewires it on import) or
                ``"stingray"`` (StingrayPBS; retired — its transparent graph
                shows the silhouette only through the colour map's alpha and
                cannot preview the fade at all; kept so a scene whose plane carries a
                StingrayPBS still rebuilds (decided 2026-09-23)).
            stingray_opacity_mode: When ``shader_type="stingray"``:
                ``"transparent"`` (alpha blend) or ``"masked"`` (alpha test).

        Material properties:
        - Base color: the silhouette file (black RGB; alpha = silhouette)
        - Opacity: file alpha x the plane's authored ``opacity`` x the
          expression's preview fade (:attr:`FADE_SUFFIX`)
        - No specular / metalness (a shadow reflects nothing)
        """
        if not self.texture_path:
            raise ValueError("Texture not created yet")

        # Shared file/place2d setup
        file_node = cmds.shadingNode(
            "file", asTexture=True, name=f"{self.shadow_plane}_tex"
        )
        cmds.setAttr(f"{file_node}.fileTextureName", self.texture_path, type="string")
        place2d = cmds.shadingNode(
            "place2dTexture", asUtility=True, name=f"{self.shadow_plane}_place2d"
        )
        cmds.connectAttr(f"{place2d}.outUV", f"{file_node}.uv")
        cmds.connectAttr(f"{place2d}.outUvFilterSize", f"{file_node}.uvFilterSize")

        # file alpha (per pixel) x the plane's opacity x the preview fade (the
        # expression writes the fade node) -> the shader's opacity.
        self.opacity_mult = cmds.shadingNode(
            "multiplyDivide",
            asUtility=True,
            name=f"{self.shadow_plane}_opacity_mult",
        )
        for chan in ("X", "Y", "Z"):
            cmds.connectAttr(
                f"{file_node}.outAlpha", f"{self.opacity_mult}.input1{chan}"
            )
        self._ensure_fade_node()

        if shader_type == "stingray":
            self.logger.warning(
                "shader_type='stingray' is retired for the shadow rig: the "
                "transparent graph ignores its scalar opacity while the colour "
                "map's alpha is in use, so the fade never previews. Building it "
                "with the silhouette as the colour map; prefer 'standard'."
            )
            # Always load a graph — a bare StingrayPBS node exposes none of
            # the attrs (base_color/use_opacity_map/etc.).
            self.shader = MatUtils.create_stingray_shader(
                f"{self.shadow_plane}_mat",
                opacity_mode=stingray_opacity_mode,
            )
            cmds.setAttr(f"{self.shader}.base_color", 0, 0, 0, type="double3")
            if cmds.attributeQuery("metallic", node=self.shader, exists=True):
                cmds.setAttr(f"{self.shader}.metallic", 0)
            if cmds.attributeQuery("roughness", node=self.shader, exists=True):
                cmds.setAttr(f"{self.shader}.roughness", 1)
            # The only per-pixel opacity either graph has is the colour map's
            # alpha: ``use_opacity_map`` is a SOURCE SELECTOR (1 = colour
            # alpha) on both, so the silhouette reads through it on the
            # masked graph too — a per-child ``TEX_mask_map`` wire would
            # leave that sampler unbound and cut every fragment.
            cmds.connectAttr(
                f"{file_node}.outColor", f"{self.shader}.TEX_color_map", force=True
            )
            cmds.setAttr(f"{self.shader}.use_color_map", 1)
            cmds.setAttr(f"{self.shader}.use_opacity_map", 1)
            if cmds.attributeQuery("opacity", node=self.shader, exists=True):
                # Inert while the colour alpha is selected (measured), kept
                # so the fade multiplier stays wired the way the standard
                # path is.
                cmds.connectAttr(
                    f"{self.opacity_mult}.outputX",
                    f"{self.shader}.opacity",
                    force=True,
                )
        else:
            self.shader = cmds.shadingNode(
                "standardSurface", asShader=True, name=f"{self.shadow_plane}_mat"
            )
            # The silhouette IS the base colour (black RGB, alpha silhouette):
            # a real texture slot, so the FBX exporter writes it as a Texture
            # object (measured: 1 texture object, no stock IBL cubes) and the
            # scene sidecar's base-colour reader finds it by its slot.
            cmds.connectAttr(
                f"{file_node}.outColor", f"{self.shader}.baseColor", force=True
            )
            cmds.setAttr(f"{self.shader}.specular", 0)
            cmds.setAttr(f"{self.shader}.metalness", 0)
            cmds.setAttr(f"{self.shader}.specularRoughness", 1)
            cmds.connectAttr(f"{self.opacity_mult}.output", f"{self.shader}.opacity")
            self.logger.info("Created standardSurface material")

        sg = cmds.sets(
            renderable=True, noSurfaceShader=True, empty=True, name=f"{self.shader}_SG"
        )
        cmds.connectAttr(f"{self.shader}.outColor", f"{sg}.surfaceShader")
        cmds.sets(self.shadow_plane, fe=sg)

        return self.shader

    # ---------------------------------------------------------- expression
    def setup_expression(self):
        """(Re)create the expression that places the plane from the source
        and the contact — the projection model, evaluated per frame."""
        contact = self.contact_locator if self.contact_locator else self.targets[0]
        contact_dm = self._make_world_decompose(contact, "contact")
        if self.source_is_directional(self.light):
            stale = f"{self._name_base}_light_dm"
            if cmds.objExists(stale):
                cmds.delete(stale)
            light_vp = self._make_world_direction(self.light, "light")
            prologue = self._expr_directional(light_vp, contact_dm)
        else:
            stale = f"{self._name_base}_light_vp"
            if cmds.objExists(stale):
                cmds.delete(stale)
            light_dm = self._make_world_decompose(self.light, "light")
            prologue = self._expr_positional(light_dm, contact_dm)
        self._ensure_fade_node()
        self._build_expression(prologue + self._expr_model() + self._expr_opacity())

    def _make_world_decompose(self, node, suffix):
        """A ``decomposeMatrix`` on ``node.worldMatrix`` — world position even
        when the node is parented/grouped (raw ``.translate`` is local)."""
        name = f"{self._name_base}_{suffix}_dm"
        if cmds.objExists(name):
            cmds.delete(name)
        dm = cmds.createNode("decomposeMatrix", name=name)
        cmds.connectAttr(f"{node}.worldMatrix[0]", f"{dm}.inputMatrix")
        return dm

    def _make_world_direction(self, node, suffix):
        """A ``vectorProduct`` giving *node*'s world -Z axis (a light's
        emission direction), normalized — the ray a directional source
        projects along."""
        name = f"{self._name_base}_{suffix}_vp"
        if cmds.objExists(name):
            cmds.delete(name)
        vp = cmds.createNode("vectorProduct", name=name)
        cmds.setAttr(f"{vp}.operation", 3)  # vector x matrix
        cmds.setAttr(f"{vp}.input1", 0, 0, -1, type="double3")
        cmds.setAttr(f"{vp}.normalizeOutput", 1)
        cmds.connectAttr(f"{node}.worldMatrix[0]", f"{vp}.matrix")
        return vp

    def _expr_contact(self, contact_dm):
        return f"""
// Contact (the footprint centre on the target's underside) and the constants
// stamped on the plane — pythontk ShadowProjection.model, evaluated live.
float $Cx = {contact_dm}.outputTranslateX;
float $Cy = {contact_dm}.outputTranslateY;
float $Cz = {contact_dm}.outputTranslateZ;
float $Gy = {self.shadow_plane}.groundHeight;
float $objH = {self.shadow_plane}.objectHeight;
float $r = {self.shadow_plane}.footprintRadius;
float $lim = {self.shadow_plane}.maxStretch;
float $size = {self.shadow_plane}.basePlaneSize;
"""

    def _expr_positional(self, light_dm, contact_dm):
        """Prologue for a positional source: its world position is the ray origin."""
        return (
            self._expr_contact(contact_dm)
            + f"""
// A positional source: the rays fan out from where it sits.
float $Lx = {light_dm}.outputTranslateX;
float $Ly = {light_dm}.outputTranslateY;
float $Lz = {light_dm}.outputTranslateZ;
"""
        )

    def _expr_directional(self, light_vp, contact_dm):
        """Prologue for a directional source: written as a point a long way
        back along its direction, so the one model body serves both."""
        return (
            self._expr_contact(contact_dm)
            + f"""
// A directional source (world -Z of the light): a point far back along the
// ray through the contact — parallel rays, the same body as a positional one.
float $far = {ptk.ShadowProjection.FAR_FACTOR:.1f} * max($objH, 2.0 * $r);
float $Lx = $Cx - {light_vp}.outputX * $far;
float $Ly = $Cy - {light_vp}.outputY * $far;
float $Lz = $Cz - {light_vp}.outputZ * $far;
"""
        )

    def _expr_model(self):
        """The model body: bearing, the base/top projection factors, the
        anchor, and the canvas placed from the stamped fractions (far edge
        on the projected head, the anchor at its stamped fraction)."""
        u0, u1, w0, w1 = self._CANVAS_ATTRS
        return f"""
// Bearing u: horizontal, away from the light (+Z when directly overhead);
// w across it (the plane's local +X).
float $dx = $Cx - $Lx;
float $dz = $Cz - $Lz;
float $dist = sqrt($dx * $dx + $dz * $dz);
float $ux = ($dist > 1e-6) ? $dx / $dist : 0.0;
float $uz = ($dist > 1e-6) ? $dz / $dist : 1.0;
float $wx = $uz;
float $wz = -$ux;

// Projection factors of the bounding cylinder's base and top disks,
// k = (L - G) / (L - disk height); the reach is capped at maxStretch heights.
float $kmax = 1.0 + $lim;
float $kb = clamp(0.0, $kmax, ($Ly - $Gy) / max(1e-4, $Ly - $Cy));
float $ktCap = min($kmax, $kb + $lim * $objH / max($dist, 1e-6));
float $kt = clamp(0.0, $ktCap, ($Ly - $Gy) / max(1e-4, $Ly - $Cy - $objH));
float $reach = max(0.0, $dist * ($kt - $kb));
float $base = $r * $kb;
float $top = $r * $kt;
float $len = $reach + $base + $top;
float $wid = 2.0 * $r * max($kt, $kb);

// Anchor: where the base centre lands on the ground (slides as the target rises).
float $Sx = $Lx + $dx * $kb;
float $Sz = $Lz + $dz * $kb;

// The canvas the PNG covers (stamped at raster time): its far edge in
// projected-head radii from where the head lands, its near edge as a
// fraction of that far edge — so the anchor keeps its place in the texture
// and a grounded target's feet stay under the silhouette's feet.
float $u0 = {self.shadow_plane}.{u0};
float $u1 = {self.shadow_plane}.{u1};
float $w0 = {self.shadow_plane}.{w0};
float $w1 = {self.shadow_plane}.{w1};
float $uHi = max(0.0, $reach + $u1 * $top);
float $uLo = $u0 * $uHi;
float $cu = 0.5 * ($uLo + $uHi);
float $cw = 0.5 * ($w0 + $w1) * $wid;

{self.shadow_plane}.translateX = $Sx + $ux * $cu + $wx * $cw;
{self.shadow_plane}.translateZ = $Sz + $uz * $cu + $wz * $cw;
{self.shadow_plane}.translateY = $Gy + {self._ground_lift(Units.working())!r};
{self.shadow_plane}.rotateY = rad_to_deg(atan2($ux, $uz));
{self.shadow_plane}.scaleZ = max(1e-4, ($uHi - $uLo) / $size);
{self.shadow_plane}.scaleX = max(1e-4, ($w1 - $w0) * $wid / $size);
"""

    def _expr_opacity(self):
        """Expression epilogue: the fade = elongation falloff x light-height
        fade x rise fade (target leaving the ground), written to the
        material's fade node (:meth:`_fade_plug`) -- the viewport's preview,
        never the plane's own ``opacity``, which the exporter reads."""
        return f"""
// Opacity: a shadow lightens as it elongates past its footprint (more
// penumbra, more fill light), vanishes when the source drops below the
// target (ramping in over the record's source_ramp, in the rig's unit), and
// fades as the target rises off the ground.
float $intensity = {self.shadow_plane}.shadowIntensity;
float $power = {self.shadow_plane}.falloffPower;
float $fadeH = {self.shadow_plane}.fadeHeight;

float $stretch = max(1.0, $len / max(1e-4, 2.0 * $r));
float $distOpacity = $intensity / max(0.001, pow($stretch, $power));
float $heightFade = clamp(0.0, 1.0, ($Ly - $Cy) / {self._source_ramp(Units.working())!r});
float $riseFade = clamp(0.0, 1.0, 1.0 - max(0.0, $Cy - $Gy) / max(0.001, $fadeH));

{self._fade_plug(self.shadow_plane)} = clamp(0.0, 1.0, $distOpacity * $heightFade * $riseFade);
"""

    def _build_expression(self, body):
        """(Re)create the plane's expression node from the mode body."""
        expr_name = f"{self.shadow_plane}_expr"
        if cmds.objExists(expr_name):
            cmds.delete(expr_name)
        cmds.expression(name=expr_name, string=body, alwaysEvaluate=True)
        self._ensure_string_attr(self.shadow_plane, self._UNIT_ATTR, Units.working())

    # ------------------------------------------------------------------ bake
    def bake(self, start=None, end=None):
        """Bake this rig's driven channels to keyframes and remove the live
        expression (FBX-ready). See :meth:`bake_planes`."""
        return self.bake_planes([self.shadow_plane], start=start, end=end)

    @classmethod
    def _fade_node(cls, plane):
        """The plane's preview fade node (:attr:`FADE_SUFFIX`): the
        ``multDoubleLinear`` its authored ``opacity`` feeds; None for a rig
        built before it (its expression drives ``opacity`` itself)."""
        plug = f"{plane}.{cls.OPACITY_ATTR}"
        if not cmds.objExists(plug):
            return None
        for node in (
            cmds.listConnections(
                plug, source=False, destination=True, type="multDoubleLinear"
            )
            or []
        ):
            if node.endswith(cls.FADE_SUFFIX):
                return node
        return None

    @classmethod
    def _fade_plug(cls, plane):
        """The plug the plane's viewport fade lives on: its fade node's
        ``input2`` -- else (a rig built before the node, a version 2 bake's
        keyed fade) the plane's ``opacity``. Keys on the ``opacity`` of a
        plane with a fade node are the artist's, never the fade."""
        node = cls._fade_node(plane)
        return f"{node}.input2" if node else f"{plane}.{cls.OPACITY_ATTR}"

    @classmethod
    def viewport_fade(cls, plane):
        """The fade the plane's material draws now: its authored ``opacity``
        times the preview fade (its fade node's output); the plane's
        ``opacity`` for a rig built before the node."""
        node = cls._fade_node(plane)
        if node:
            return float(cmds.getAttr(f"{node}.output"))
        return float(cls._plane_attr(plane, cls.OPACITY_ATTR, 1.0))

    def _ensure_fade_node(self):
        """Give the material its preview fade node (:attr:`FADE_SUFFIX`),
        between the plane's ``opacity`` and the silhouette's multiplier, if
        it has none: a rig built before it is moved over as its expression
        is rebuilt -- the plane's ``opacity`` is the authored value again (1,
        unless keyed), its last preview value the fade's."""
        if not (self.shadow_plane and self.opacity_mult):
            return None
        node = self._fade_node(self.shadow_plane)
        if node:
            self.fade_node = node
            return node
        own = f"{self.shadow_plane}.{self.OPACITY_ATTR}"
        drawn = float(cmds.getAttr(own)) if cmds.objExists(own) else 1.0
        sources = cmds.listConnections(own, source=True, destination=False) or []
        node = cmds.shadingNode(
            "multDoubleLinear",
            asUtility=True,
            name=f"{CoreUtils.leaf_name(self.shadow_plane)}{self.FADE_SUFFIX}",
        )
        cmds.connectAttr(own, f"{node}.input1")
        cmds.setAttr(f"{node}.input2", drawn)
        for chan in ("X", "Y", "Z"):
            cmds.connectAttr(
                f"{node}.output", f"{self.opacity_mult}.input2{chan}", force=True
            )
        # Without the node the plane's opacity was never authored: the old
        # expression drove it, or a bake held the fade on it -- the authored
        # value is the neutral one. Keys left on it stay: a version 2 bake's
        # are cleared before this runs, any other are the artist's.
        if any(cmds.nodeType(s) == "expression" for s in sources):
            cmds.disconnectAttr(
                cmds.listConnections(own, source=True, destination=False, plugs=True)[0],
                own,
            )
        if not cmds.getAttr(own, lock=True) and not cmds.listConnections(
            own, source=True, destination=False
        ):
            cmds.setAttr(own, 1.0)
        self.fade_node = node
        return node

    @classmethod
    def _write_planes(cls):
        """The shadow planes the write in progress ships: its scope's
        (``FbxUtils.write_context``), every plane for a write of the whole
        scene. None outside a write, or before it knows its scope (a writer
        that stages before it publishes): its publish (:meth:`export_record`)
        and the bracket's re-stage after it reach them then. What the export
        stages and the record's producer change, so a plane the write leaves
        out is never touched."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        ctx = FbxUtils.write_context()
        if ctx is None:
            return []
        if ctx.scope is None:
            return cls.find_shadow_planes()
        return cls.find_shadow_planes(ctx.scope) if ctx.scope else []

    @classmethod
    def stage_preview_fade(cls):
        """The ``shadow_preview_fade`` export stage (``FbxUtils.STAGERS``):
        :meth:`retire_preview_fade` on the planes the write ships
        (:meth:`_write_planes`), never on one it leaves out.

        Returns:
            The planes moved over.
        """
        planes = cls._write_planes()
        return cls.retire_preview_fade(planes) if planes else []

    @classmethod
    def stage_v2_fade(cls):
        """The ``shadow_v2_fade`` export stage (``FbxUtils.STAGERS``):
        :meth:`retire_v2_fade` on the planes the write ships
        (:meth:`_write_planes`), never on one it leaves out.

        Returns:
            The planes stripped.
        """
        planes = cls._write_planes()
        return cls.retire_v2_fade(planes) if planes else []

    @classmethod
    def retire_preview_fade(cls, planes=None, *, ctx=None):
        """Move a live plane whose expression still drives its ``opacity``
        (a rig built before the fade node) onto it: the fade node made, the
        expression rebuilt to write the fade there, the plane's ``opacity``
        the authored value again -- so no write bakes the preview into its
        takes. One undo step; idempotent, so every export stages it on the
        planes it ships (:meth:`stage_preview_fade`) and the record's producer
        runs it again and says it once (*ctx*).

        Returns:
            The planes moved over.
        """
        moved = []
        for plane in cls.find_shadow_planes(planes):
            if not cls.plane_is_live(plane) or cmds.referenceQuery(
                plane, isNodeReferenced=True
            ):
                continue
            own = f"{plane}.{cls.OPACITY_ATTR}"
            drivers = cmds.listConnections(own, source=True, destination=False) or []
            if not any(cmds.nodeType(d) == "expression" for d in drivers):
                continue
            rig = cls.from_plane(plane)
            if rig is None or not rig.opacity_mult or not (
                rig.light and cmds.objExists(rig.light)
            ):
                continue
            with CoreUtils.undo_chunk("Move Shadow Preview Fade"):
                with Units.working_as(linear=cls.rig_unit(plane), angle=None):
                    rig._relink_drivers(rig._ensure_fade_node)
                    rig._relink_drivers(rig.setup_expression)
            uuid = (cmds.ls(plane, uuid=True) or [str(plane)])[0]
            cls._RETIRED[uuid] = (
                f"{CoreUtils.leaf_name(plane)}: its preview fade moved off the "
                "plane's opacity onto its material, so no take keys it -- every "
                "reader evaluates the fade from the shadows record."
            )
            moved.append(plane)
        if ctx is not None:
            for plane in cls.find_shadow_planes(planes):
                text = cls._RETIRED.pop((cmds.ls(plane, uuid=True) or [""])[0], None)
                if text:
                    cls._note_once(ctx, "preview_fade", plane, text)
        return moved

    @staticmethod
    def _live_rig_nodes(plane):
        """``(expressions, driver nodes)`` currently driving ``plane`` — the
        decomposeMatrix / vectorProduct nodes feeding its expression.

        Resolved via connections, not by name — robust to path-qualified
        plane names and suffixed expr nodes. Both sets are empty once baked.
        """
        # Inputs on the plane's own channels only: the member manifest links
        # the expression by message as well, and a rig whose expression drives
        # nothing (links broken by hand) read as live through it.
        pairs = (
            cmds.listConnections(
                plane,
                source=True,
                destination=False,
                type="expression",
                connections=True,
            )
            or []
        )
        exprs = {
            src
            for dst, src in zip(pairs[::2], pairs[1::2])
            if dst.rpartition(".")[2].split("[")[0] != ShadowRig._MEMBER_ATTR
        }
        drivers = set()
        for expr in exprs:
            for kind in ("decomposeMatrix", "vectorProduct"):
                drivers.update(
                    cmds.listConnections(
                        expr, source=True, destination=False, type=kind
                    )
                    or []
                )
        return exprs, drivers

    @classmethod
    def plane_is_live(cls, plane):
        """Does *plane* still carry its expression (not baked)?"""
        return bool(cls._live_rig_nodes(plane)[0])

    @classmethod
    def plane_is_baked(cls, plane):
        """Does *plane* carry baked keys on its driven channels?"""
        return any(
            cmds.listConnections(
                f"{plane}.{ch}", source=True, destination=False, type="animCurve"
            )
            for ch in cls.BAKE_CHANNELS
            if cmds.attributeQuery(ch, node=plane, exists=True)
        )

    @staticmethod
    def _unroll_rotation(plane):
        """Euler-filter the baked ``rotateY`` so a light crossing behind the
        target leaves a continuous curve, not a -180 -> +180 jump that key
        optimisation would smear into a spin (``atan2`` wraps there)."""
        plug = f"{plane}.rotateY"
        if not cmds.listConnections(
            plug, source=True, destination=False, type="animCurve"
        ):
            return
        try:
            cmds.filterCurve(plug, filter="euler")
        except RuntimeError:
            pass  # a flat curve has nothing to unroll

    # ------------------------------------------------------------------ export metadata
    @staticmethod
    def _plane_shading_groups(plane):
        """The shading groups of the plane's REAL material.

        The live membership, unless a horizon preview stands in for it
        (:class:`~mayatk.rig_utils.shadow_rig.shadow_preview.ShadowPreview` swaps only
        the membership and snapshots the real one) -- then the snapshot's.
        Every accessor that walks the network goes through here, so a plane
        wearing a preview still reports its silhouette, its opacity chain and
        its shader type: without this the export record published
        ``"texture": ""`` and the R6 fallback silently vanished.
        """
        from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

        snapshot = ShadowPreview.restore_snapshot(plane)
        if snapshot:
            return [sg for sg in snapshot if cmds.objExists(sg)]
        groups = []
        for shape in cmds.listRelatives(plane, shapes=True, fullPath=True) or []:
            for sg in cmds.listConnections(shape, type="shadingEngine") or []:
                if sg not in groups:
                    groups.append(sg)
        return groups

    @classmethod
    def _plane_texture_node(cls, plane):
        """The file node holding the plane's silhouette (SSoT; survives
        retexturing).

        Walks the opacity plugs first (standardSurface ``.opacity`` via the
        ``*_opacity_mult`` multiplyDivide, or the retired stingray
        ``.opacity``), then the colour slots (``baseColor`` /
        ``TEX_color_map``) that carry the same file — never the whole
        network: ``listHistory`` doesn't traverse a ShaderFX (StingrayPBS)
        node's inputs, and its loaded graph carries three stock IBL preset
        file nodes a material-wide search would wrongly match.
        """
        for sg in cls._plane_shading_groups(plane):
            shaders = cmds.listConnections(f"{sg}.surfaceShader", source=True) or []
            for shader in shaders:
                queue = [
                    src
                    for attr in ("opacity", "baseColor", "TEX_color_map")
                    if cmds.attributeQuery(attr, node=shader, exists=True)
                    for src in (
                        cmds.listConnections(
                            f"{shader}.{attr}", source=True, destination=False
                        )
                        or []
                    )
                ]
                seen = set()
                while queue:
                    node = queue.pop(0)
                    if node in seen:
                        continue
                    seen.add(node)
                    if cmds.nodeType(node) == "file":
                        return node
                    # The fade attr feeds the multiplier from the plane's
                    # transform: never walk back through the plane itself.
                    if cmds.nodeType(node) == "transform":
                        continue
                    queue += (
                        cmds.listConnections(node, source=True, destination=False) or []
                    )
        return None

    @classmethod
    def _plane_bound_path(cls, plane):
        """The absolute path of the map the plane's file node names (a packed
        plane's: the atlas), or None. A scene opened from a ``.ma`` hands back
        a project-relative ``fileTextureName`` as stored (a live set
        absolutizes it), and every reader opens, writes or deletes the file, so
        it is resolved as Maya resolves it (:meth:`MatUtils.to_absolute`)."""
        node = cls._plane_texture_node(plane)
        raw = cmds.getAttr(f"{node}.fileTextureName") if node else None
        return MatUtils.to_absolute(raw) if raw else None

    @classmethod
    def _plane_texture_path(cls, plane):
        """Full path of the plane's OWN silhouette PNG (see
        :meth:`_plane_texture_node`). A packed plane's file node names the
        atlas; its tile stays beside it under the stamped ``silhouetteTexture``
        name, which is what Recalculate rewrites and the record carries."""
        bound = cls._plane_bound_path(plane)
        own = cls._plane_attr(plane, cls._SILHOUETTE_ATTR, "")
        if own and cls.plane_is_atlased(plane):
            folder = os.path.dirname(bound) if bound else cls.default_texture_dir()
            return os.path.join(folder, own).replace("\\", "/")
        return bound

    @classmethod
    def _plane_shading(cls, plane):
        """``(shader, opacity multiplyDivide)`` of the plane's REAL material
        (see :meth:`_plane_shading_groups`), or Nones."""
        for sg in cls._plane_shading_groups(plane):
            shaders = cmds.listConnections(f"{sg}.surfaceShader", source=True) or []
            for shader in shaders:
                mult = None
                if cmds.attributeQuery("opacity", node=shader, exists=True):
                    sources = (
                        cmds.listConnections(
                            f"{shader}.opacity", source=True, destination=False
                        )
                        or []
                    )
                    mult = next(
                        (n for n in sources if cmds.nodeType(n) == "multiplyDivide"),
                        None,
                    )
                return shader, mult
        return None, None

    @classmethod
    def _rig_links(cls, plane):
        """``(targets, source)`` the plane was built from, via the stamped
        message links; ``([], None)`` for rigs built before the stamps."""
        targets = []
        if cmds.attributeQuery(cls._TARGETS_ATTR, node=plane, exists=True):
            targets = (
                cmds.listConnections(
                    f"{plane}.{cls._TARGETS_ATTR}", source=True, destination=False
                )
                or []
            )
            targets = cmds.ls(targets, long=True) or []
        source = None
        if cmds.attributeQuery(cls._SOURCE_ATTR, node=plane, exists=True):
            found = (
                cmds.listConnections(
                    f"{plane}.{cls._SOURCE_ATTR}", source=True, destination=False
                )
                or []
            )
            source = (cmds.ls(found, long=True) or [None])[0]
        return targets, source

    @classmethod
    def _unlinked_reason(cls, plane):
        """Why :meth:`from_plane` finds no rig for *plane*: it was built before
        the links were stamped, or what they link is gone."""
        if not cmds.attributeQuery(cls._TARGETS_ATTR, node=plane, exists=True):
            return "it was built before the target/source stamps"
        targets, _source = cls._rig_links(plane)
        return "its targets are gone" if not targets else "its source is gone"

    def _stamp_rig_links(self):
        """Link the plane to its targets and source by message — the handles
        :meth:`refresh_silhouette` and the stale-bearing check need after the
        Python instance is gone (and, once baked, after the decomposeMatrix
        connections are). Message links survive renames and reparenting."""
        plane = self.shadow_plane
        if not cmds.attributeQuery(self._TARGETS_ATTR, node=plane, exists=True):
            cmds.addAttr(
                plane,
                ln=self._TARGETS_ATTR,
                at="message",
                multi=True,
                indexMatters=False,
            )
        if not cmds.attributeQuery(self._SOURCE_ATTR, node=plane, exists=True):
            cmds.addAttr(plane, ln=self._SOURCE_ATTR, at="message")
        linked = set(
            cmds.ls(
                cmds.listConnections(
                    f"{plane}.{self._TARGETS_ATTR}", source=True, destination=False
                )
                or [],
                long=True,
            )
            or []
        )
        for target in self.targets:
            if not cmds.objExists(target):
                continue
            if (cmds.ls(target, long=True) or [target])[0] in linked:
                continue
            cmds.connectAttr(
                f"{target}.message",
                f"{plane}.{self._TARGETS_ATTR}",
                nextAvailable=True,
                force=True,
            )
        if self.light and cmds.objExists(self.light):
            cmds.connectAttr(
                f"{self.light}.message", f"{plane}.{self._SOURCE_ATTR}", force=True
            )

    # ------------------------------------------------------------ re-attach
    @classmethod
    def from_plane(cls, plane):
        """A rig instance re-attached to an existing *plane* via its stamps,
        or None when the plane predates the target/source links (nothing to
        recompute from).

        Resolves what the panel's Utility actions need: the targets and the
        source, the contact locator and group, the shading nodes, the texture
        path, and the measured constants / canvas fractions the expression
        reads — so :meth:`set_source`, :meth:`setup_expression`,
        :meth:`refresh_silhouette` and :meth:`rebuild` work on a rig built in
        an earlier session, baked or live.
        """
        targets, source = cls._rig_links(plane)
        if not targets or not source:
            return None
        leaf = CoreUtils.leaf_name(plane)
        base = leaf[: -len("_shadow")] if leaf.endswith("_shadow") else leaf
        rig = cls(targets, light=source, name_base=base)
        rig.shadow_plane = plane
        for attr, field in (
            ("groundHeight", "ground_height"),
            ("objectHeight", "object_height"),
            ("footprintRadius", "footprint_radius"),
            ("basePlaneSize", "plane_size"),
        ):
            if cmds.attributeQuery(attr, node=plane, exists=True):
                setattr(rig, field, cmds.getAttr(f"{plane}.{attr}"))
        if not rig.footprint_radius:
            rig._measure_targets()  # a plane stamped before the model attrs
        if all(
            cmds.attributeQuery(a, node=plane, exists=True) for a in cls._CANVAS_ATTRS
        ):
            rig.canvas = tuple(cmds.getAttr(f"{plane}.{a}") for a in cls._CANVAS_ATTRS)
        parent = cmds.listRelatives(plane, parent=True, fullPath=True)
        if parent and CoreUtils.leaf_name(parent[0]).endswith("_shadow_grp"):
            rig.group = parent[0]
        rig.contact_locator = cls._plane_contact(plane)
        rig.shader, rig.opacity_mult = cls._plane_shading(plane)
        rig.fade_node = cls._fade_node(plane)
        rig.texture_path = cls._plane_texture_path(plane)
        rig.rig_type = cls.plane_type(plane)
        rig.horizon_path = cls._plane_horizon_path(plane)
        return rig

    @classmethod
    def planes_for_nodes(cls, nodes):
        """Shadow planes the given nodes touch: the planes themselves (or
        their ``*_shadow_grp``), plus every plane whose stamped links lead
        back to a node — a target, the source (its transform or light shape),
        the contact locator, a shading node."""
        planes = cls.find_shadow_planes(nodes)
        seen = set(cmds.ls(planes, long=True) or [])
        link_attrs = (cls._TARGETS_ATTR, cls._SOURCE_ATTR, cls._MEMBER_ATTR)
        pool = []
        for node in cmds.ls([str(n) for n in nodes or []], long=True) or []:
            pool.append(node)
            if cmds.ls(node, shapes=True):
                pool += cmds.listRelatives(node, parent=True, fullPath=True) or []
        for node in dict.fromkeys(pool):
            plugs = (
                cmds.listConnections(
                    f"{node}.message", source=False, destination=True, plugs=True
                )
                or []
            )
            for plug in plugs:
                owner, _, attr = plug.partition(".")
                if attr.split("[")[0] not in link_attrs:
                    continue
                long = (cmds.ls(owner, long=True) or [owner])[0]
                if long in seen:
                    continue
                if cmds.attributeQuery("basePlaneSize", node=long, exists=True):
                    seen.add(long)
                    planes.append(owner)
        return planes

    @classmethod
    def for_node(cls, node):
        """The rig *node* belongs to (a plane, its group, a target, the
        source, a support node), re-attached via :meth:`from_plane`; None
        when it belongs to none (or the rig predates the stamps)."""
        for plane in cls.planes_for_nodes([node]):
            rig = cls.from_plane(plane)
            if rig is not None:
                return rig
        return None

    @classmethod
    def for_nodes(cls, nodes):
        """Distinct rigs the *nodes* touch (see :meth:`for_node`)."""
        rigs = []
        for plane in cls.planes_for_nodes(nodes):
            rig = cls.from_plane(plane)
            if rig is not None:
                rigs.append(rig)
        return rigs

    def _relink_drivers(self, build):
        """Run *build* (which creates driver/expression nodes) and stamp what
        it created onto the teardown manifest."""
        pre = set(cmds.ls(long=True))
        build()
        self._link_members(set(cmds.ls(long=True)) - pre)

    def set_source(self, source_name, position=None, size=None):
        """Re-point this rig at another source — an existing transform or
        light, or a locator to create at *position* — and re-render its
        silhouette from there. A baked plane has its expression restored
        first (its keys described the old source).

        Returns:
            The source transform now linked.
        """
        # *position* is the caller's, in the working unit; the rig's own edit
        # runs in its unit (:meth:`rig_unit`): the expression it rebuilds
        # stamps the unit it is made in, over stamps in the rig's.
        self.light = self.ensure_source(source_name, position, targets=self.targets)
        unit = self.rig_unit(self.shadow_plane) if self.shadow_plane else None
        with Units.working_as(linear=unit, angle=None):
            if self.shadow_plane and self.plane_is_baked(self.shadow_plane):
                self._clear_baked_keys(self.shadow_plane)
            self._stamp_rig_links()
            self._relink_drivers(self.setup_expression)
        self.refresh_silhouette([self.shadow_plane], size=size, refit=True)
        self._watch_nodes([self.light])
        return self.light

    @classmethod
    def _clear_baked_keys(cls, plane):
        """Delete the bake's keys on the driven channels
        (:attr:`BAKE_CHANNELS`) so an expression can drive the plane again,
        and a version 2 bake's fade (:meth:`_v2_fade_curves`). Every other
        key is the artist's and stays: an ``opacity`` or ``visibility`` they
        animated."""
        for ch in cls.BAKE_CHANNELS:
            if not cmds.attributeQuery(ch, node=plane, exists=True):
                continue
            curves = cmds.listConnections(
                f"{plane}.{ch}", source=True, destination=False, type="animCurve"
            )
            if curves:
                cmds.delete(curves)
        cls._drop_v2_fade(plane)

    @classmethod
    def _v2_fade_curves(cls, plane):
        """A version 2 bake's fade on *plane*: the curves keying its
        ``opacity`` and the ``visibility`` mirrored from it; ``[]`` when it
        has none. Only a plane with no fade node (:meth:`_fade_node`) can
        hold one -- every rig since builds the node, a v2 bake never had it
        -- so keys on a plane with the node are the artist's."""
        if cls._fade_node(plane) is not None:
            return []
        keyed = {
            ch: cmds.listConnections(
                f"{plane}.{ch}", source=True, destination=False, type="animCurve"
            )
            or []
            for ch in (cls.OPACITY_ATTR, "visibility")
            if cmds.attributeQuery(ch, node=plane, exists=True)
        }
        if not keyed.get(cls.OPACITY_ATTR):
            return []
        return sorted({c for curves in keyed.values() for c in curves})

    @classmethod
    def _drop_v2_fade(cls, plane):
        """Delete a version 2 bake's fade (:meth:`_v2_fade_curves`) and show
        the plane its visibility keys hid. True when there was one."""
        curves = cls._v2_fade_curves(plane)
        if not curves:
            return False
        cmds.delete(curves)
        if not cmds.getAttr(f"{plane}.visibility", lock=True):
            cmds.setAttr(f"{plane}.visibility", True)
        return True

    @classmethod
    def unbake_planes(cls, planes=None):
        """Restore the live expression on baked shadow planes — the reverse
        of :meth:`bake_planes`, so a rig exported earlier can be edited again
        (move the source, change the ground, re-bake). Works off the stamped
        links; a plane that predates them is skipped with a warning.

        Args:
            planes: Shadow plane transform(s); None restores every baked
                plane in the scene.

        Returns:
            The list of planes whose expression was restored.
        """
        restored = []
        for plane in cls.find_shadow_planes(planes):
            with Units.working_as(linear=cls.rig_unit(plane), angle=None):
                if cls.plane_is_live(plane):
                    continue
                rig = cls.from_plane(plane)
                if rig is None:
                    cls.logger.warning(
                        f"{plane}: {cls._unlinked_reason(plane)}, so its expression "
                        "is not restored."
                    )
                    continue
                if not (rig.light and cmds.objExists(rig.light)):
                    cls.logger.warning(f"{plane}: its source is gone; set a new one first.")
                    continue
                cls._clear_baked_keys(plane)
                rig._relink_drivers(rig.setup_expression)
                restored.append(plane)
        if restored:
            cls.refresh_export_metadata()
        return restored

    @classmethod
    def rebuild(cls, plane, texture_res=None, recursive=None, shader_type=None):
        """Tear a rig down and build it again from its own stamps — the same
        targets, source and ground — with the target's CURRENT geometry and,
        optionally, a new resolution / descendant rule / shader. The name
        base is kept, so the engine join key (``<name>_shadow``) survives.

        Returns:
            The new :class:`ShadowRig`, or None when *plane* predates the
            stamps or its targets / source are gone.
        """
        with Units.working_as(linear=cls.rig_unit(plane), angle=None):
            rig = cls.from_plane(plane)
            if rig is None:
                cls.logger.warning(
                    f"{plane}: {cls._unlinked_reason(plane)}; cannot rebuild."
                )
                return None
            if recursive is None:
                recursive = True
                if cmds.attributeQuery(cls._RECURSIVE_ATTR, node=plane, exists=True):
                    recursive = bool(cmds.getAttr(f"{plane}.{cls._RECURSIVE_ATTR}"))
            if texture_res is None:
                texture_res = cls._texture_size(rig.texture_path) or 512
            if shader_type is None:
                shader_type = (
                    "stingray"
                    if rig.shader and cmds.nodeType(rig.shader) == "StingrayPBS"
                    else "standard"
                )
            targets = [t for t in rig.targets if cmds.objExists(t)]
            source = rig.light
            if not targets or not (source and cmds.objExists(source)):
                cls.logger.warning(
                    f"{plane}: its targets or source are gone; cannot rebuild."
                )
                return None
            ground = rig.ground_height
            rig_type = rig.rig_type
            horizon = cls._horizon_params(plane)
            atlased = cls.plane_is_atlased(plane)
            from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

            previewed = ShadowPreview.is_attached(plane)
            # The maps only this plane reads are held aside: the new maps take
            # their names, where each Rebuild wrote <name>_1, _2... beside
            # them and left them on disk, and a failed build puts them back.
            with ptk.FileUtils.held_aside(cls._own_maps(plane)):
                cls.delete_rigs([plane])
                rebuilt = cls.create(
                    targets,
                    texture_res=texture_res,
                    source_name=source,
                    recursive=recursive,
                    ground_height=ground,
                    shader_type=shader_type,
                    rig_type=rig_type,
                    horizon_size=horizon.get("size"),
                    horizon_spans=horizon.get("spans"),
                )
            if atlased:
                # The rig left its atlas on delete; a rebuilt rig rejoins it.
                cls.pack_atlas([rebuilt.shadow_plane])
            if previewed and rebuilt.rig_type == "horizon":
                # Display state follows the rig: the delete stood the preview
                # down, the rebuilt plane gets it back.
                cls._reattach_preview(rebuilt.shadow_plane)
            return rebuilt

    @classmethod
    def _own_maps(cls, plane):
        """The maps *plane* reads that no other plane does: its silhouette and
        horizon map, unless a duplicated rig shares one. Mirror of blendertk's."""

        def maps(each):
            paths = (cls._plane_texture_path(each), cls._plane_horizon_path(each))
            return [p for p in paths if p]

        def key(path):
            return os.path.normcase(os.path.abspath(path))

        me = cmds.ls(plane, long=True)
        others = {
            key(p)
            for each in cls.find_shadow_planes()
            if cmds.ls(each, long=True) != me
            for p in maps(each)
        }
        return [p for p in maps(plane) if key(p) not in others]

    @staticmethod
    def _texture_size(path):
        """Pixel width of the PNG at *path*, or None."""
        if not path or not os.path.exists(path):
            return None
        try:
            from PIL import Image

            with Image.open(path) as img:
                return img.size[0]
        except OSError:
            return None

    @classmethod
    def _stamped_bearing(cls, plane):
        """The unit direction stamped at raster time, or None for a pre-stamp rig."""
        if not all(
            cmds.attributeQuery(a, node=plane, exists=True) for a in cls._BEARING_ATTRS
        ):
            return None
        return tuple(cmds.getAttr(f"{plane}.{a}") for a in cls._BEARING_ATTRS)

    @classmethod
    def silhouette_is_stale(cls, plane, *, degrees=None, distance=None):
        """Has the source moved past *degrees* (default
        :attr:`_STALE_BEARING_DEG`) from the direction the plane's silhouette
        was rasterized from -- a target turned or carried under the source
        counts the same, the direction being measured in the contact's frame
        -- or, with *distance*, in or out by more than that fraction of the
        distance it was drawn at (a positional source only)? False when
        unknowable (a rig built before the stamps, or a missing source).
        Measured in the rig's unit (:meth:`rig_unit`), as its stamps are."""
        with Units.working_as(linear=cls.rig_unit(plane), angle=None):
            rig = cls.from_plane(plane)
            stamped = cls._stamped_bearing(plane)
            if rig is None or stamped is None:
                return False
            if not (rig.light and cmds.objExists(rig.light)):
                return False
            if rig._layout_moved():
                return True  # a member of a Combined rig carried on its own
            if float(np.linalg.norm(stamped)) < 1e-6:
                return True  # never rasterized against a source
            turned = ptk.MathUtils.get_angle_from_two_vectors(
                rig._current_bearing(), stamped
            )
            limit = cls._STALE_BEARING_DEG if degrees is None else float(degrees)
            if math.degrees(turned) > limit:
                return True
            if distance is None:
                return False
            was = float(cls._plane_attr(plane, cls._DISTANCE_ATTR, 0.0) or 0.0)
            if was <= 1e-9:
                return False  # directional, or stamped before the distance was
            return abs(rig._source_distance() - was) / was > float(distance)

    # ------------------------------------------------------- follow source
    @classmethod
    def auto_recalculate(cls, on=True):
        """Follow Source: re-render a silhouette as soon as its source -- or
        its target -- has moved past :attr:`AUTO_RECALCULATE_DEG` /
        :attr:`AUTO_RECALCULATE_DISTANCE` (the panel's Follow Source box).

        The expression already re-places the plane live; what goes stale is
        the drawn shape, which is one direction's projection of the target,
        so either end moving counts. An attribute-changed callback on every
        rig's source and targets (and their ancestors: a light under a
        moving group moves too) queues ONE deferred pass per idle, which
        Recalculates the stale planes -- 0.1 s at 512 px, so a dragged light
        or prop re-projects as the drag settles. Scene-wide and scene-open
        aware; :meth:`create` and :meth:`set_source` watch their nodes. Off
        unsubscribes everything.
        """
        from mayatk.core_utils.script_job_manager import ScriptJobManager

        mgr = ScriptJobManager.instance()
        mgr.unsubscribe_all(cls._AUTO_OWNER)
        mgr.unsubscribe_all(cls._AUTO_NODES_OWNER)
        cls._auto_watched = set()
        cls._auto_on = bool(on)
        if not cls._auto_on:
            return
        for event in ("SceneOpened", "NewSceneOpened"):
            mgr.subscribe(event, cls._rearm_auto_recalculate, owner=cls._AUTO_OWNER)
        cls._rearm_auto_recalculate()

    @classmethod
    def auto_recalculate_enabled(cls):
        """Is Follow Source on?"""
        return bool(cls._auto_on)

    @classmethod
    def _rearm_auto_recalculate(cls):
        """Watch the source and the targets of every rig in the scene (a
        scene just opened brings its own; a new one none)."""
        from mayatk.core_utils.script_job_manager import ScriptJobManager

        ScriptJobManager.instance().unsubscribe_all(cls._AUTO_NODES_OWNER)
        cls._auto_watched = set()
        if not cls._auto_on:
            return
        for plane in cls.find_shadow_planes():
            targets, source = cls._rig_links(plane)
            cls._watch_nodes([source, *targets])

    @classmethod
    def _watch_nodes(cls, nodes):
        """An attribute-changed callback on each of *nodes* -- a rig's
        source and its targets: either end of the projection moving goes
        stale -- and on their ancestor transforms (a light under a moving
        group moves too), once per node, while Follow Source is on."""
        if not cls._auto_on:
            return
        import maya.api.OpenMaya as om
        from mayatk.core_utils.script_job_manager import ScriptJobManager

        mgr = ScriptJobManager.instance()
        for node in nodes:
            found = cmds.ls(node, long=True) if node else []
            if not found:
                continue
            path = found[0]
            chain = [path]
            while path.count("|") > 1:
                path = path.rsplit("|", 1)[0]
                chain.append(path)
            for name in chain:
                if name in cls._auto_watched:
                    continue
                sel = om.MSelectionList()
                sel.add(name)
                token = mgr.add_om_callback(
                    om.MNodeMessage.addAttributeChangedCallback,
                    sel.getDependNode(0),
                    cls._on_node_changed,
                    owner=cls._AUTO_NODES_OWNER,
                )
                if token is not None:
                    cls._auto_watched.add(name)

    @classmethod
    def _on_node_changed(cls, msg, plug, other_plug, client_data):
        """The callback: an attribute SET on a watched node (a source, a
        target, or an ancestor of either) queues one deferred
        :meth:`recalculate_stale` (the check itself decides whether
        anything moved far enough)."""
        import maya.api.OpenMaya as om

        if not (msg & om.MNodeMessage.kAttributeSet):
            return
        if cls._auto_pending or not cls._auto_on:
            return
        cls._auto_pending = True
        # Plain idle priority: the pending flag already folds a drag's sets
        # into one pass, and a lowest-priority idle can starve while a
        # command port or a scrub keeps Maya busy (measured: never ran).
        cmds.evalDeferred(cls._auto_fire)

    @classmethod
    def _auto_fire(cls):
        cls._auto_pending = False
        if cls._auto_on:
            cls.recalculate_stale()

    @classmethod
    def recalculate_stale(cls, planes=None):
        """Recalculate the silhouettes (of *planes*, default all) whose
        source or target moved past the Follow Source thresholds; the rest
        are left alone. Returns the planes re-rendered."""
        stale = [
            p
            for p in cls.find_shadow_planes(planes)
            if cls.silhouette_is_stale(
                p,
                degrees=cls.AUTO_RECALCULATE_DEG,
                distance=cls.AUTO_RECALCULATE_DISTANCE,
            )
        ]
        if not stale:
            return []
        cmds.undoInfo(openChunk=True, chunkName="Shadow Rig: Follow Source")
        try:
            return cls.refresh_silhouette(stale)
        finally:
            cmds.undoInfo(closeChunk=True)

    @classmethod
    def _reattach_preview(cls, plane):
        """Put a standing horizon preview back on *plane* after its map or
        the plane itself was rebuilt. A refusal (no viewport here, or the
        map gone) is a warning, never an error: the rig's own operation
        already succeeded and display state must not undo it."""
        from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

        try:
            ShadowPreview.attach(plane)
        except ValueError as error:
            cls.logger.warning(
                f"{plane}: the horizon preview was not restored: {error}"
            )

    @classmethod
    def refresh_silhouette(cls, planes=None, size=None, refit=None):
        """Re-rasterize shadow planes' silhouettes from their source's CURRENT
        position, overwriting each plane's PNG in place.

        The Recalculate action: a source that was moved after the build (or
        one created at the default position and positioned later) leaves the
        silhouette rendered from a position that no longer holds. Works off
        the stamped target/source links, so it needs no Python instance.

        Args:
            planes: Shadow plane transform(s); None refreshes every plane in
                the scene that carries the stamps.
            size: Texture resolution; None keeps each plane's current size.
            refit: Fit the canvas to the new projection and restamp the plane
                (its expression re-places it). None = yes for a live rig, no
                for a baked one — its keys already place the plane, so the
                PNG is drawn into the canvas those keys describe.

        Returns:
            The list of planes whose silhouette was rewritten.
        """
        from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

        refreshed = []
        for plane in cls.find_shadow_planes(planes):
            with Units.working_as(linear=cls.rig_unit(plane), angle=None):
                rig = cls.from_plane(plane)
                if rig is None:
                    cls.logger.warning(
                        f"{plane}: {cls._unlinked_reason(plane)}, so its silhouette "
                        "is not recalculated."
                    )
                    continue
                node = cls._plane_texture_node(plane)
                # The plane's OWN tile, never the atlas its file node names while
                # packed: the raster overwrites this file and the tile is then
                # copied into the atlas in place.
                path = rig.texture_path
                packed = cls._packed_tile_size(plane)
                if packed and size and size != packed:
                    cls.logger.warning(
                        f"{plane}: packed in the shadow atlas at {packed} px, so it is "
                        f"drawn at {packed} px, not {size}; to change its size, unpack "
                        "it, recalculate, and pack it again."
                    )
                res = packed or size or cls._texture_size(path) or 512
                recursive = True
                if cmds.attributeQuery(cls._RECURSIVE_ATTR, node=plane, exists=True):
                    recursive = bool(cmds.getAttr(f"{plane}.{cls._RECURSIVE_ATTR}"))
                fit = cls.plane_is_live(plane) if refit is None else bool(refit)
                if fit and rig._layout_moved():
                    rig._refit_layout()
                rig.create_silhouette_texture(
                    size=res, recursive=recursive, path=path, refit=fit
                )
                bound = rig.texture_path
                if cls.plane_is_atlased(plane):
                    # The tile is rewritten in place; the plane keeps sampling
                    # the atlas, so nothing else repacks.
                    bound = cls._write_atlas_tile(plane, "projected")
                if cls._horizon_params(plane):
                    # Every rig's map depends on the geometry, not the source:
                    # re-bake only when what it is baked from changed since.
                    params = cls._horizon_params(plane)
                    rig.bake_horizon(
                        size=params.get("size"),
                        spans=params.get("spans"),
                        only_if_changed=True,
                    )
                    if cls._plane_attr(plane, cls._HORIZON_ATLAS_ATTR, ""):
                        cls._write_atlas_tile(plane, "horizon")
                    if ShadowPreview.is_attached(plane):
                        # The preview samples the map through its own texture
                        # node: rebind it (attach is idempotent) or it keeps
                        # showing the map the re-bake just replaced.
                        cls._reattach_preview(plane)
                if node and bound:
                    # VP2 caches by path and ignores a set to the same value:
                    # clear, then set, so the rewritten file is actually reloaded.
                    cmds.setAttr(f"{node}.fileTextureName", "", type="string")
                    cmds.setAttr(f"{node}.fileTextureName", bound, type="string")
                refreshed.append(plane)
        if refreshed:
            cls.refresh_export_metadata()
        return refreshed

    @classmethod
    def export_record(cls, ctx):
        """The ``shadows`` record for this scene, or ``None`` when it
        has no shadow planes -- the ``ptk.SceneRecords.SHADOWS`` producer
        (``FbxUtils.PRODUCERS``).  It reads the planes' stamps, and writes one
        kind of file: every plane carries its horizon map, so a plane with
        none has it baked here, and an export re-bakes one whose targets'
        geometry changed (:meth:`bake_horizon_maps`).  A plane that still has
        none (its targets gone) is left out, and one whose map could not be
        re-baked ships the map it has: each said once a session in the
        export's report (``ctx.note``).  A live plane's preview fade is moved
        off its ``opacity`` and a version 2 bake's fade keys are stripped
        first, each said once in the report (:meth:`retire_preview_fade`,
        :meth:`retire_v2_fade`).  The payload joins
        Unity-side by GameObject name:

        ``{"version": 4, "planes": [...]}``, every length in meters, +Y up

        with one :meth:`plane_record` per plane (the ``version`` is stamped by
        the declaration).  Warns about planes whose silhouette was rasterized
        from a bearing the source has since left (Recalculate fixes it; a
        silhouette is never rewritten here — an export must not redraw the
        project's textures behind the user).

        Parameters:
            ctx (ptk.ExportContext): The export's decisions: its ``scope``
                (a scoped export names the export set's planes alone -- the
                record is ``export_scoped``: a plane it leaves out would ship
                its silhouette with nothing to bind it to) and ``mode``; its
                report takes the notes.

        Returns:
            ptk.Record | None: The record, or ``None`` when there is no plane
            (the publisher then clears the channel).
        """
        if ctx.scope is not None and not ctx.scope:
            return None  # find_shadow_planes reads an empty scope as the scene
        planes = cls.find_shadow_planes(ctx.scope)
        if not planes:
            return None
        # The retirements change the scene: on the planes this write ships
        # alone (:meth:`_write_planes`) -- never in an authoring publish, nor
        # in the snapshot's whole-scene pass, which must leave the scene as
        # the scoped run did.
        shipped = set(cls._write_planes()) if ctx.mode != ctx.AUTHORING else set()
        staged = [p for p in planes if p in shipped]
        if staged:
            cls.retire_preview_fade(staged, ctx=ctx)
            cls.retire_v2_fade(staged, ctx=ctx)
        cls.bake_horizon_maps(planes, missing_only=ctx.mode == ctx.AUTHORING, ctx=ctx)
        records = []
        stale = []
        for plane in planes:
            record = cls.plane_record(plane)
            if "horizon" not in record:
                cls._note_once(ctx, "left_out", plane, cls._left_out_note(plane))
                continue
            records.append(record)
            if cls.silhouette_is_stale(plane):
                stale.append(CoreUtils.leaf_name(plane))
        if not records:
            return None
        if stale:
            cls.logger.warning(
                "Shadow silhouette rasterized from a bearing the source has since "
                f"left: {', '.join(stale)}. Press Recalculate Silhouette (or "
                "ShadowRig.refresh_silhouette) before exporting."
            )
        return ptk.SceneRecords.SHADOWS.make({"planes": records})

    @classmethod
    def _left_out_note(cls, plane, cause=None):
        """What an export says of *plane*, left out of the shadows record with
        no horizon map: why none was baked (*cause*, the bake's own error)
        and what to do."""
        failed = f": {cause}" if cause else ""
        if cmds.referenceQuery(plane, isNodeReferenced=True):
            why = (
                f"(it is referenced, and none could be baked here{failed}). Bake "
                "its map in its source file."
            )
        else:
            why = (
                f"(none could be baked{failed}). Rebuild the rig, or Detach it "
                "into a plain plane."
            )
        return (
            "Left out of the shadows record, with no horizon map: "
            f"{CoreUtils.leaf_name(plane)} {why}"
        )

    @classmethod
    def refresh_export_metadata(cls):
        """Republish the ``shadows`` channel on the ``data_export``
        carrier from the scene's shadow planes.

        The authoring-time publish of :meth:`export_record`, committed through
        ``FbxUtils.publish_authored`` (an export pipeline runs the producer
        itself: ``FbxUtils.PRODUCERS``).  Clears the channel when the scene
        has no shadow planes (no empty carrier left behind).

        Returns:
            The published JSON string, or None when cleared.
        """
        from mayatk.env_utils.fbx_utils import FbxUtils

        ctx = ptk.ExportContext(mode=ptk.ExportContext.AUTHORING)
        record = cls.export_record(ctx)
        for note in ctx.notes:  # an authoring publish's report is the log
            cls.logger.warning(note)
        # What the commit stored; one it refused is said there, left as stored.
        return FbxUtils.publish_authored({ptk.SceneRecords.SHADOWS: record}).published(
            ptk.SceneRecords.SHADOWS
        )

    @staticmethod
    def unit_scale():
        """Meters per working unit now: what turns a point read in the
        working unit (``xform -t``) into the record's meters
        (:meth:`plane_fade`). The record's own lengths are meters, each stamp
        converted from its rig's unit (:meth:`rig_unit`)."""
        return Units.metres_per("working")

    @staticmethod
    def _ground_lift(unit):
        """How far over its ground the quad sits, in *unit* (a rig's): the
        record's ``ptk.ShadowRecord.GROUND_LIFT`` (meters), which every
        reader lifts by."""
        return ptk.ShadowRecord.GROUND_LIFT / Units.metres_per(unit)

    @staticmethod
    def _source_ramp(unit):
        """The source's rise over the contact the preview's fade ramps in
        over, in *unit* (a rig's): the record's
        ``ptk.ShadowRecord.SOURCE_RAMP`` (meters), which every reader ramps
        over."""
        return ptk.ShadowRecord.SOURCE_RAMP / Units.metres_per(unit)

    @classmethod
    def rig_unit(cls, plane):
        """The unit *plane*'s length stamps are in: the working unit its
        expression was made in -- an expression keeps the units it was made in
        (measured), so a rig built in centimetres stays in centimetres in a
        scene later switched to metres, the Scene Exporter's own switch
        included. Stamped (:attr:`_UNIT_ATTR`) since 2026-10-17; an older rig's
        is read off its expression, which takes its world inputs through a
        ``unitConversion`` in any unit but the centimetre; a baked one with no
        stamp is taken as centimetres, Maya's default."""
        stamped = cls._plane_attr(plane, cls._UNIT_ATTR, "")
        if stamped:
            return str(stamped)
        exprs, _drivers = cls._live_rig_nodes(plane)
        for expr in exprs:
            for conversion in (
                cmds.listConnections(
                    expr, source=True, destination=False, type="unitConversion"
                )
                or []
            ):
                factor = float(cmds.getAttr(f"{conversion}.conversionFactor") or 0.0)
                if factor <= 0.0:
                    continue
                metres = Units.INTERNAL_M / factor  # internal -> the rig's unit
                for name in ptk.MathUtils.LENGTH_UNIT_FACTORS:
                    if math.isclose(Units.metres_per(name), metres, rel_tol=1e-6):
                        return name
        return "cm"

    @classmethod
    def _plane_attr(cls, plane, name, default=None):
        """A stamped attr's value, or *default* when the plane lacks it."""
        if cmds.attributeQuery(name, node=plane, exists=True):
            return cmds.getAttr(f"{plane}.{name}")
        return default

    @classmethod
    def plane_record(cls, plane):
        """One plane's ``shadows`` v4 record (the engine contract in
        ``pythontk/docs/reference/formats/shadow_planes.md``), every length in meters: the
        join key, the source and contact nodes the engine reads at runtime,
        the projection model's inputs and the canvas it places, the fade's
        terms (the source's ramp ``ptk.ShadowRecord.SOURCE_RAMP``, which the
        preview ramps over too), the horizon map, and the silhouette (its
        image, atlas tile and whether a reader draws it: the rig's type). Works off the stamps, so it needs no Python instance and
        survives a rig built in an earlier session.  One entry of the scene
        record :meth:`export_record` produces; a plane not yet baked has no
        ``horizon``, which :meth:`export_record` bakes first."""
        attr = cls._plane_attr
        tex = cls._plane_texture_path(plane)
        _, source = cls._rig_links(plane)
        contact = cls._plane_contact(plane)
        directional = bool(source) and cls.source_is_directional(source)
        size = float(attr(plane, "sourceSize", 0.0) or 0.0)
        # The stamps' unit (the rig's) -> the record's meters, to the
        # nanometer: a centimeter rig keeps the precision its stamps have.
        factor = Units.metres_per(cls.rig_unit(plane))

        def metres(value):
            return round(float(value) * factor, 9)

        height = float(attr(plane, "objectHeight", 0.0))
        record = {
            "name": CoreUtils.leaf_name(plane),
            "intensity": round(float(attr(plane, "shadowIntensity", 1.0)), 4),
            "source": CoreUtils.leaf_name(source) if source else "",
            "source_type": "directional" if directional else "point",
            "source_size": 0.0 if directional else metres(size),
            "source_angle": round(size, 6) if directional else 0.0,
            "follow_source": bool(attr(plane, cls.FOLLOW_ATTR, True)),
            "contact": CoreUtils.leaf_name(contact) if contact else "",
            "ground": metres(attr(plane, "groundHeight", 0.0)),
            "radius": metres(attr(plane, "footprintRadius", 0.0)),
            "height": metres(height),
            "max_stretch": round(
                float(
                    attr(plane, "maxStretch", ptk.ShadowProjection.DEFAULT_MAX_STRETCH)
                ),
                6,
            ),
            "falloff_power": round(
                float(
                    attr(
                        plane, "falloffPower", ptk.ShadowProjection.DEFAULT_FALLOFF_POWER
                    )
                ),
                6,
            ),
            "fade_height": metres(attr(plane, "fadeHeight", 2.0 * height)),
            # The preview ramps the source in over it too (the expression).
            "source_ramp": ptk.ShadowRecord.SOURCE_RAMP,
        }
        record["canvas"] = [
            round(float(attr(plane, a, d)), 6)
            for a, d in zip(cls._CANVAS_ATTRS, ptk.ShadowConformance.CANVAS)
        ]
        horizon = cls._horizon_params(plane)
        if horizon:
            record["horizon"] = horizon
        silhouette = ptk.ShadowRecord.silhouette(
            tex,
            cls.plane_type(plane) == "projected",
            atlas=attr(plane, cls._ATLAS_TEX_ATTR, ""),
            atlas_rect=cls._read_rect(plane, cls._ATLAS_RECT_ATTRS),
        )
        if silhouette:
            record["silhouette"] = silhouette
        return record

    @classmethod
    def plane_fade(cls, plane):
        """The fade *plane* draws at the current frame, as every reader
        evaluates it (``ptk.ShadowRecord.fade`` over :meth:`plane_record`):
        its source and contact where they stand now; its intensity when
        either is gone."""
        _, source = cls._rig_links(plane)
        contact = cls._plane_contact(plane)
        record = cls.plane_record(plane)
        if not (source and contact and cmds.objExists(source)):
            return ptk.ShadowRecord.fade(record, cls.unit_scale())
        light = direction = None
        if record["source_type"] == "directional":
            m = cmds.xform(source, q=True, ws=True, matrix=True)
            direction = (-m[8], -m[9], -m[10])  # a directional light's -Z
        else:
            light = cmds.xform(source, q=True, ws=True, t=True)
        where = cmds.xform(contact, q=True, ws=True, t=True)
        return ptk.ShadowRecord.fade(
            record, cls.unit_scale(), where, light, direction=direction
        )

    # ---------------------------------------------------------------- rig type
    @classmethod
    def plane_type(cls, plane):
        """The rig type stamped on *plane* (``projected`` for a rig built
        before the stamp existed): an authoring choice, which the record
        states as its silhouette's ``draw``."""
        value = cls._plane_attr(plane, cls._TYPE_ATTR, "") or cls.RIG_TYPES[0]
        return value if value in cls.RIG_TYPES else cls.RIG_TYPES[0]

    @classmethod
    def _plane_contact(cls, plane):
        """The rig's contact locator — from the members manifest (rename-
        proof) or, for a rig stamped before it, by name."""
        if cmds.attributeQuery(cls._MEMBER_ATTR, node=plane, exists=True):
            for node in (
                cmds.listConnections(
                    f"{plane}.{cls._MEMBER_ATTR}", source=True, destination=False
                )
                or []
            ):
                # A conversion node a deletion in this command left is still
                # listed (measured: an expression deleted by a bake) -- skip it.
                if not cmds.objExists(node):
                    continue
                if cmds.nodeType(node) == "transform" and CoreUtils.leaf_name(
                    node
                ).endswith("_contact_loc"):
                    return (cmds.ls(node, long=True) or [node])[0]
        leaf = CoreUtils.leaf_name(plane)
        base = leaf[: -len("_shadow")] if leaf.endswith("_shadow") else leaf
        candidate = f"{base}_contact_loc"
        if cmds.objExists(candidate):
            return (cmds.ls(candidate, long=True) or [candidate])[0]
        return None

    @classmethod
    def _ensure_string_attr(cls, plane, name, value=None):
        if not cmds.attributeQuery(name, node=plane, exists=True):
            cmds.addAttr(plane, ln=name, dt="string")
        if value is not None:
            cmds.setAttr(f"{plane}.{name}", str(value), type="string")

    @classmethod
    def _ensure_int_attr(cls, plane, name, value):
        if not cmds.attributeQuery(name, node=plane, exists=True):
            cmds.addAttr(plane, ln=name, at="long", dv=int(value))
        cmds.setAttr(f"{plane}.{name}", int(value))

    @classmethod
    def _read_rect(cls, plane, attrs):
        """A stamped ``(scaleX, scaleY, offsetX, offsetY)`` rect, identity
        when unstamped."""
        return [
            round(float(cls._plane_attr(plane, a, d)), 6)
            for a, d in zip(attrs, (1.0, 1.0, 0.0, 0.0))
        ]

    @classmethod
    def _stamp_rect(cls, plane, attrs, rect):
        for name, value in zip(attrs, rect):
            if not cmds.attributeQuery(name, node=plane, exists=True):
                cmds.addAttr(plane, ln=name, at="double", dv=float(value))
            cmds.setAttr(f"{plane}.{name}", float(value))

    @classmethod
    def _stamp_pixel_rect(cls, plane, attrs, rect):
        for name, value in zip(attrs, rect):
            cls._ensure_int_attr(plane, name, value)

    # ------------------------------------------------------------- horizon map
    def _recursive_flag(self):
        if not self.shadow_plane:
            return True
        return bool(self._plane_attr(self.shadow_plane, self._RECURSIVE_ATTR, True))

    def _contact_frame(self):
        """The contact locator's world matrix (row-vector convention) — the
        horizon map's frame: origin at the contact, axes the target's own."""
        node = self.contact_locator or self.targets[0]
        matrix = cmds.xform(node, query=True, matrix=True, worldSpace=True)
        return np.array(matrix, dtype=float).reshape(4, 4)

    def _rigid_contact_frame(self):
        """:meth:`_contact_frame` with the scale taken out: the axes (the
        matrix's rows) normalised, the origin kept. The contact locator is
        parented under the target and inherits its scale, while every
        consumer of the map -- the previews, Unity, the viewer -- normalises
        the frame's axes; a map baked in the scaled frame read heights and
        distances divided by that scale (measured: a target scaled x2 in Y
        baked a 1 m map of a 2 m cube)."""
        frame = self._contact_frame()
        rigid = frame.copy()
        for i in range(3):
            length = float(np.linalg.norm(frame[i, :3]))
            if length > 1e-12:
                rigid[i, :3] = frame[i, :3] / length
        return rigid

    def horizon_output_path(self):
        """``<base>_horizon.png`` beside the silhouette, or its first free
        ``_<k>`` spelling (:meth:`_free_path`): never another scene's map."""
        if self.texture_path:
            folder = os.path.dirname(self.texture_path)
        else:
            folder = self.default_texture_dir()
        return self._free_path(
            folder, f"{self._name_base}_horizon.png", owners=[self.shadow_plane]
        )

    def bake_horizon(self, size=None, spans=None, path=None, *, only_if_changed=False):
        """Bake the target's height-field shadow map
        (``pythontk.ShadowHorizon``) in the contact locator's frame and write
        it beside the silhouette as ``<base>_horizon.png``; stamps the
        record's ``horizon`` block. Every rig type carries one (shadows v3):
        the engine marches the map per frame from the source node, so the
        outline follows a runtime light; the rig's type only says whether a
        reader draws the silhouette instead (``projected``) or keeps it as the
        fallback (``horizon``).

        The frame is the contact's, which is what lets a prop rotated (or
        moved) at runtime carry its shadow — the engine reads the same node's
        matrix. Its up axis is taken to be the ground's normal, exactly as
        the projection model takes the world's: a target tilted off the
        vertical is out of scope for both, since the plane itself is placed
        on the world ground.

        Parameters:
            size, spans: Footprint pixels per side and solid spans per
                column; ``ShadowHorizon``'s measured defaults when None.
            path: Write here instead of beside the silhouette.
            only_if_changed: Skip the bake when its key
                (``ShadowHorizon.bake_key``: the target in the contact's
                frame, the ground, the size and spans) matches the stamped
                one (Recalculate).

        Returns:
            The PNG path.
        """
        from PIL import Image

        meshes = self._gather_world_meshes(self._recursive_flag())
        if not meshes:
            raise ValueError("No mesh geometry found on the target(s).")
        inverse = np.linalg.inv(self._rigid_contact_frame())
        local = []
        for pts, tris in meshes:
            hom = np.hstack([pts, np.ones((len(pts), 1))]) @ inverse
            local.append((hom[:, :3], tris))
        # The frame and the points are in Maya's internal unit, and so is the
        # map (the record's horizon block); the contact and the ground stamp
        # are in the working one.
        contact = self._contact_point()
        ground = Units.convert(
            [contact[0], self.ground_height, contact[2]], "working", "internal"
        )
        ground_pt = np.array([*ground, 1.0]) @ inverse
        bake = {
            "ground": float(ground_pt[1]),
            "up": 1,
            "size": int(size or ptk.ShadowHorizon.DEFAULT_SIZE),
            "spans": int(spans or ptk.ShadowHorizon.DEFAULT_SPANS),
        }
        digest = ptk.ShadowHorizon.bake_key(local, **bake)
        plane = self.shadow_plane
        current = self._plane_attr(plane, self._HORIZON_HASH_ATTR, "")
        if (
            only_if_changed
            and current == digest
            and self.horizon_path
            and os.path.exists(self.horizon_path)
        ):
            return self.horizon_path
        hmap = ptk.ShadowHorizon.bake(local, **bake)
        # A re-bake writes over the rig's own map, wherever its name landed.
        own = self._plane_horizon_path(plane) if plane else None
        self.horizon_path = str(path or own or self.horizon_output_path())
        self.horizon_path = self.horizon_path.replace("\\", "/")
        os.makedirs(os.path.dirname(self.horizon_path) or ".", exist_ok=True)
        Image.fromarray(hmap.to_rgba(), "RGBA").save(self.horizon_path)
        self._ensure_string_attr(
            plane, self._HORIZON_TEX_ATTR, os.path.basename(self.horizon_path)
        )
        for name, value in zip(
            self._HORIZON_INT_ATTRS, (hmap.size, hmap.spans, hmap.levels)
        ):
            self._ensure_int_attr(plane, name, value)
        for name, value in zip(
            self._HORIZON_FLOAT_ATTRS, (*hmap.bounds, hmap.height_scale)
        ):
            self._ensure_plane_attr(name, float(value), keyable=False)
            cmds.setAttr(f"{plane}.{name}", float(value))
        if not cmds.attributeQuery(
            self._HORIZON_RECT_ATTRS[0], node=plane, exists=True
        ):
            self._stamp_rect(plane, self._HORIZON_RECT_ATTRS, (1.0, 1.0, 0.0, 0.0))
        self._ensure_string_attr(plane, self._HORIZON_HASH_ATTR, digest)
        self.logger.info(
            f"Baked horizon map: {self.horizon_path} ({hmap.size} px footprint, "
            f"{hmap.spans} spans)"
        )
        return self.horizon_path

    @classmethod
    def bake_horizon_maps(cls, planes=None, *, missing_only=False, ctx=None):
        """Bake the horizon map of each of *planes* that has none -- and,
        unless *missing_only*, re-bake one whose inputs changed since (the
        stamped ``ShadowHorizon.bake_key``: ``bake_horizon(only_if_changed=True)``),
        each in its rig's own unit. A packed plane's atlas tile is rewritten
        in place.

        Every plane carries its map (shadows v3), so :meth:`export_record`
        runs this first; a bake is ~0.05 s. A plane whose map cannot be
        re-baked (its targets gone) keeps the map it has, said once a session
        in *ctx*'s report; one with none is named in a warning outside an
        export (an export names it as left out).

        Parameters:
            planes: Shadow plane transform(s); None = every plane.
            missing_only: Bake only the planes with no map on disk (an
                authoring-time publish), skipping the geometry hash.
            ctx (ptk.ExportContext): The export whose report takes the
                notes; ``None`` warns instead.

        Returns:
            The planes whose map was (re)written.
        """
        baked = []
        for plane in cls.find_shadow_planes(planes):
            params = cls._horizon_params(plane)
            path = cls._plane_horizon_path(plane)
            has_map = bool(params) and bool(path) and os.path.exists(path)
            if missing_only and has_map:
                continue
            before = cls._plane_attr(plane, cls._HORIZON_HASH_ATTR, "")
            try:
                with Units.working_as(linear=cls.rig_unit(plane), angle=None):
                    rig = cls.from_plane(plane)
                    if rig is None:
                        raise ValueError(cls._unlinked_reason(plane))
                    rig.bake_horizon(
                        size=params.get("size"),
                        spans=params.get("spans"),
                        only_if_changed=has_map,
                    )
            except (ValueError, RuntimeError, OSError) as error:
                leaf = CoreUtils.leaf_name(plane)
                if has_map:
                    cls._note_once(
                        ctx,
                        "rebake",
                        plane,
                        f"{leaf}: its horizon map could not be re-baked ({error}); "
                        "it ships the map of its last bake, which may not match "
                        "its targets.",
                    )
                elif ctx is None:
                    cls.logger.warning(f"{leaf}: no horizon map baked: {error}")
                else:
                    # Said here, with its cause: the record leaves the plane
                    # out, and its own note (once a session) could only guess.
                    note = cls._left_out_note(plane, error)
                    cls._note_once(ctx, "left_out", plane, note)
                continue
            if not has_map or cls._plane_attr(plane, cls._HORIZON_HASH_ATTR, "") != before:
                if cls._plane_attr(plane, cls._HORIZON_ATLAS_ATTR, ""):
                    cls._write_atlas_tile(plane, "horizon")
                baked.append(plane)
        return baked

    @classmethod
    def _plane_horizon_path(cls, plane):
        """The plane's own horizon PNG (beside its silhouette), or None."""
        name = cls._plane_attr(plane, cls._HORIZON_TEX_ATTR, "")
        if not name:
            return None
        tex = cls._plane_texture_path(plane)
        folder = os.path.dirname(tex) if tex else cls.default_texture_dir()
        return os.path.join(folder, name).replace("\\", "/")

    @classmethod
    def _horizon_params(cls, plane):
        """The record's ``horizon`` block from the stamps, whatever the rig's
        type; ``{}`` for a rig not baked yet."""
        if not cls._plane_attr(plane, cls._HORIZON_TEX_ATTR, ""):
            return {}
        ints = [int(cls._plane_attr(plane, a, 0) or 0) for a in cls._HORIZON_INT_ATTRS]
        floats = [
            float(cls._plane_attr(plane, a, 0.0) or 0.0)
            for a in cls._HORIZON_FLOAT_ATTRS
        ]
        atlas = cls._plane_attr(plane, cls._HORIZON_ATLAS_ATTR, "")
        return ptk.ShadowHorizon.record(
            texture=atlas or cls._plane_attr(plane, cls._HORIZON_TEX_ATTR, ""),
            size=ints[0],
            spans=ints[1],
            # Baked in Maya's internal unit (:meth:`bake_horizon`); the
            # record states meters.
            bounds=Units.convert(floats[:4], "internal", "m"),
            height_scale=Units.convert(floats[4], "internal", "m"),
            frame_a=cls.HORIZON_FRAME[0],
            frame_b=cls.HORIZON_FRAME[1],
            rect=cls._read_rect(plane, cls._HORIZON_RECT_ATTRS),
        )

    # ------------------------------------------------------------------- atlas
    @classmethod
    def plane_is_atlased(cls, plane):
        """True while the plane samples the shared silhouette atlas."""
        return bool(cls._plane_attr(plane, cls._ATLAS_TEX_ATTR, ""))

    @classmethod
    def _atlased_planes(cls):
        """Every plane still sampling an atlas (silhouette or horizon)."""
        return [
            p
            for p in cls.find_shadow_planes()
            if any(cls._packed_in(p, kind) for kind in cls.RIG_TYPES)
        ]

    @classmethod
    def _packed_in(cls, plane, kind):
        """Is *plane* currently sampling the *kind* atlas?"""
        attr = cls._ATLAS_TEX_ATTR if kind == "projected" else cls._HORIZON_ATLAS_ATTR
        return bool(cls._plane_attr(plane, attr, ""))

    @classmethod
    def _clear_atlas_stamps(cls, plane, kind):
        """Take *plane* out of the *kind* atlas: identity rect, and for the
        silhouette its own UVs and file node back."""
        if kind == "projected":
            own = cls._plane_texture_path(plane)
            cls._set_plane_uvs(plane, (1.0, 1.0, 0.0, 0.0))
            cls._ensure_string_attr(plane, cls._ATLAS_TEX_ATTR, "")
            cls._stamp_rect(plane, cls._ATLAS_RECT_ATTRS, (1.0, 1.0, 0.0, 0.0))
            cls._rebind_file_node(plane, own)
        else:
            cls._ensure_string_attr(plane, cls._HORIZON_ATLAS_ATTR, "")
            cls._stamp_rect(plane, cls._HORIZON_RECT_ATTRS, (1.0, 1.0, 0.0, 0.0))

    @classmethod
    def _repack_atlased(cls, previous):
        """Rewrite the atlases from the planes that are still packed — after a
        rig is deleted or unpacked — and remove each of *previous* (this
        scene's atlases before the change, :meth:`_sampled_atlases`) that
        nothing samples any more. Only ever this scene's own: a project's
        scenes share its texture folder, and the fixed atlas name this once
        removed was as likely another scene's."""
        atlased = cls._atlased_planes()
        out = cls.pack_atlas(atlased) if atlased else {}
        ptk.FileUtils.remove_files(
            (path for kind, path in previous.items() if kind not in out),
            warn=cls.logger.warning,
        )
        return out

    @classmethod
    def _sampled_atlases(cls):
        """``{kind: path}`` -- the atlas of each kind this scene's planes
        sample now (one per kind: :meth:`pack_atlas` packs them together)."""
        out = {}
        for plane in cls._atlased_planes():
            for kind in cls.RIG_TYPES:
                attr = cls._HORIZON_ATLAS_ATTR
                if kind == "projected":
                    attr = cls._ATLAS_TEX_ATTR
                name = cls._plane_attr(plane, attr, "")
                if name and kind not in out:
                    tex = cls._plane_texture_path(plane)
                    folder = os.path.dirname(tex) if tex else cls.default_texture_dir()
                    out[kind] = os.path.join(folder, name).replace("\\", "/")
        return out

    @classmethod
    def _free_path(cls, folder, file_name, owners=()):
        """``<folder>/<file_name>``, or the first ``<stem>_<k>`` spelling a
        new map may take: never a file another of this scene's planes reads,
        nor one on disk that none of them reads. A project's scenes share its
        texture folder, so such a file is another scene's for all this one
        can tell: writing over it replaced that scene's shadow, and a cleanup
        then deleted it. ``ptk.FileDependencies.free_path`` with no writer
        record, so a file this scene stopped reading is passed over too; the
        references are this host's. Mirror of blendertk's.

        Parameters:
            folder: The folder the map goes in.
            file_name: The name it takes when free (``Box_shadow.png``).
            owners: The planes this write replaces the maps of: a name only
                they read stays theirs to overwrite (Recalculate).
        """

        def key(plane):
            return (cmds.ls(plane, long=True) or [plane])[0]

        refs = []
        for plane in cls.find_shadow_planes():
            bound = cls._plane_bound_path(plane)
            own = (cls._plane_texture_path(plane), cls._plane_horizon_path(plane))
            for path in (bound, *own):
                if path:
                    refs.append((key(plane), path))
        refs.extend(("", path) for path in cls._sampled_atlases().values())
        return ptk.FileDependencies.free_path(
            folder, file_name, refs, [key(p) for p in owners if p]
        )

    @staticmethod
    def default_texture_dir() -> str:
        """Where a rig's maps go when no path names one: the open SCENE's
        project texture folder (``DataNodes.scene_source_images_dir``) -- the
        project the scene is saved in, not merely the active one, which a
        scene opened from elsewhere does not share. Mirror of blendertk's.

        Raises:
            ValueError: The scene has no project to write into.
        """
        from mayatk.node_utils.data_nodes import DataNodes

        folder = DataNodes.scene_source_images_dir()
        if not folder:
            raise ValueError(
                "ShadowRig: the scene has no project to write its maps into; "
                "save the scene or set a project."
            )
        return folder.replace("\\", "/")

    @classmethod
    def _atlas_path(cls, kind, folder=None, sampled=None):
        """The *kind* atlas a pack writes: the one this scene's planes sample
        (*sampled*: :meth:`_sampled_atlases`, read now when None), else the
        first free spelling of :attr:`ATLAS_BASENAMES` in *folder*
        (:meth:`_free_path`) -- never another scene's atlas."""
        sampled = cls._sampled_atlases() if sampled is None else sampled
        if sampled.get(kind):
            return sampled[kind]
        folder = folder or cls.default_texture_dir()
        return cls._free_path(folder, cls.ATLAS_BASENAMES[kind])

    @classmethod
    def _set_plane_uvs(cls, plane, rect):
        """Remap the quad's unit UVs into *rect* (undoing the rect they were
        last remapped into), so a fallback viewer samples the tile with no
        transform at all."""
        prev = (
            cls._read_rect(plane, cls._ATLAS_RECT_ATTRS)
            if cls.plane_is_atlased(plane)
            else [1.0, 1.0, 0.0, 0.0]
        )
        count = cmds.polyEvaluate(plane, uvcoord=True)
        for i in range(int(count)):
            u, v = cmds.polyEditUV(f"{plane}.map[{i}]", query=True)
            unit_u = round((u - prev[2]) / prev[0]) if prev[0] else 0
            unit_v = round((v - prev[3]) / prev[1]) if prev[1] else 0
            cmds.polyEditUV(
                f"{plane}.map[{i}]",
                relative=False,
                uValue=rect[2] + unit_u * rect[0],
                vValue=rect[3] + unit_v * rect[1],
            )

    @classmethod
    def _rebind_file_node(cls, plane, path):
        node = cls._plane_texture_node(plane)
        if node and path:
            # VP2 caches by path and ignores a set to the same value.
            cmds.setAttr(f"{node}.fileTextureName", "", type="string")
            cmds.setAttr(f"{node}.fileTextureName", path, type="string")

    @classmethod
    def pack_atlas(cls, planes=None, *, gutter=None):
        """Pack the scene's shadow tiles into one atlas per kind — every
        plane's silhouette into ``shadow_atlas_projected.png`` and every
        horizon rig's map block into ``shadow_atlas_horizon.png`` — beside
        the tiles in ``sourceimages``.

        A packed plane keeps its own PNG (Recalculate rewrites the tile in
        place through :meth:`_write_atlas_tile`), has its quad UVs remapped
        into its inset rect and its file node pointed at the atlas, and
        carries the rect in its record (``atlas`` / ``horizon.rect``) so the
        engines batch and instance planes that share a type. Any plane
        already packed is repacked with *planes* — the atlas is one file, and
        a partial repack would move rects out from under the others.

        Parameters:
            planes: The planes to pack (all when None).
            gutter: Texels inset on every side of a published rect
                (``ShadowAtlas.GUTTER`` when None).

        Returns:
            ``{kind: atlas path}`` for the kinds that packed anything.
        """
        from PIL import Image

        gutter = ptk.ShadowAtlas.GUTTER if gutter is None else int(gutter)
        # None = every plane; an explicit empty sequence = none of them (the
        # repack paths pass exactly the planes that must stay packed).
        wanted = set(cls.find_shadow_planes(planes) if planes or planes is None else [])
        wanted |= set(cls._atlased_planes())
        planes = sorted(wanted)
        # Read before an orphan's stamps clear: this scene's atlases are the
        # files a repack rewrites, or removes when nothing is left in one.
        sampled = cls._sampled_atlases()
        out = {}
        for kind in cls.RIG_TYPES:
            members, orphans = [], []
            for plane in planes:
                if kind == "projected":
                    tex = cls._plane_texture_path(plane)
                elif cls.plane_type(plane) == "horizon":
                    tex = cls._plane_horizon_path(plane)
                else:
                    tex = None
                if tex and os.path.exists(tex):
                    members.append((plane, tex))
                elif cls._packed_in(plane, kind):
                    # Its tile is gone (deleted, or the rig came from another
                    # project): leaving the stamps would aim its UVs at a rect
                    # the repack hands to a different plane — a shadow wearing
                    # someone else's shape. Drop it out of the atlas instead.
                    orphans.append(plane)
            for plane in orphans:
                cls._clear_atlas_stamps(plane, kind)
                cls.logger.warning(
                    f"{CoreUtils.leaf_name(plane)}: its "
                    f"{'silhouette' if kind == 'projected' else 'horizon map'} PNG is "
                    "missing, so it was dropped from the atlas — Recalculate "
                    "Silhouette rewrites it, then Pack Atlas re-joins it."
                )
            if not members:
                # Only this scene's own atlas goes: a free name is one nothing
                # on disk holds.
                ptk.FileUtils.remove_files(
                    [sampled.get(kind)], warn=cls.logger.warning
                )
                continue
            atlas_path = cls._atlas_path(
                kind, os.path.dirname(members[0][1]), sampled=sampled
            )
            tiles = {
                CoreUtils.leaf_name(p): np.asarray(Image.open(t).convert("RGBA"))
                for p, t in members
            }
            # A horizon map is addressed by TEXEL (the shader fetches, never
            # filters), so its published rect is the block's exact rect: the
            # gutter inset that protects a silhouette's bilinear taps would
            # shift every texel address by the inset.
            atlas, rects, pixel_rects = ptk.ShadowAtlas.pack(
                tiles, gutter=0 if kind == "horizon" else gutter
            )
            Image.fromarray(atlas, "RGBA").save(atlas_path)
            base = os.path.basename(atlas_path)
            for plane, tex in members:
                name = CoreUtils.leaf_name(plane)
                if kind == "projected":
                    cls._set_plane_uvs(plane, rects[name])
                    cls._ensure_string_attr(
                        plane, cls._SILHOUETTE_ATTR, os.path.basename(tex)
                    )
                    cls._ensure_string_attr(plane, cls._ATLAS_TEX_ATTR, base)
                    cls._stamp_rect(plane, cls._ATLAS_RECT_ATTRS, rects[name])
                    cls._stamp_pixel_rect(
                        plane, cls._ATLAS_PIXEL_ATTRS, pixel_rects[name]
                    )
                    cls._rebind_file_node(plane, atlas_path)
                else:
                    cls._ensure_string_attr(plane, cls._HORIZON_ATLAS_ATTR, base)
                    cls._stamp_rect(plane, cls._HORIZON_RECT_ATTRS, rects[name])
                    cls._stamp_pixel_rect(
                        plane, cls._HORIZON_PIXEL_ATTRS, pixel_rects[name]
                    )
            out[kind] = atlas_path
        if planes:
            cls.refresh_export_metadata()
        return out

    @classmethod
    def unpack_atlas(cls, planes=None):
        """Undo :meth:`pack_atlas` for *planes* (all when None): unit UVs,
        the file node back on the plane's own PNG, the rect stamps cleared.
        Returns the planes that were unpacked."""
        done = []
        previous = cls._sampled_atlases()
        for plane in cls.find_shadow_planes(planes):
            touched = False
            for kind in cls.RIG_TYPES:
                if cls._packed_in(plane, kind):
                    cls._clear_atlas_stamps(plane, kind)
                    touched = True
            if touched:
                done.append(plane)
        if done:
            # The survivors' atlas is rewritten without the leavers.
            cls._repack_atlased(previous)
            cls.refresh_export_metadata()
        return done

    @classmethod
    def _packed_tile_size(cls, plane):
        """The silhouette's packed width in pixels while *plane* samples the
        atlas (a tile is square), else None: a Recalculate draws at it, since
        the tile is rewritten in place into its rect."""
        if not cls.plane_is_atlased(plane):
            return None
        _row0, _row1, col0, col1 = (
            int(cls._plane_attr(plane, a, 0) or 0) for a in cls._ATLAS_PIXEL_ATTRS
        )
        return (col1 - col0) or None

    @classmethod
    def _write_atlas_tile(cls, plane, kind):
        """Rewrite one packed tile in place from the plane's own PNG and
        return the atlas path (no repack: the rect is the stamped one). With
        the PNG or the atlas gone from disk it cannot, and says so: the plane
        keeps showing the atlas as it was."""
        from PIL import Image

        if kind == "projected":
            tex, attrs, atlas_name = (
                cls._plane_texture_path(plane),
                cls._ATLAS_PIXEL_ATTRS,
                cls._plane_attr(plane, cls._ATLAS_TEX_ATTR, ""),
            )
        else:
            tex, attrs, atlas_name = (
                cls._plane_horizon_path(plane),
                cls._HORIZON_PIXEL_ATTRS,
                cls._plane_attr(plane, cls._HORIZON_ATLAS_ATTR, ""),
            )
        if not (tex and atlas_name):
            return None
        atlas_path = os.path.join(os.path.dirname(tex), atlas_name).replace("\\", "/")
        missing = [path for path in (tex, atlas_path) if not os.path.exists(path)]
        if missing:
            cls.logger.warning(
                f"{CoreUtils.leaf_name(plane)}: its packed tile was not rewritten, "
                f"{ptk.StrUtils.listed(missing)} missing; the plane shows the atlas "
                "as it was. Pack Atlas rebuilds it."
            )
            return None
        rect = tuple(int(cls._plane_attr(plane, a, 0) or 0) for a in attrs)
        atlas = np.asarray(Image.open(atlas_path).convert("RGBA")).copy()
        tile = np.asarray(Image.open(tex).convert("RGBA"))
        ptk.ShadowAtlas.write_tile(atlas, rect, tile)
        Image.fromarray(atlas, "RGBA").save(atlas_path)
        return atlas_path

    @classmethod
    def find_shadow_planes(cls, nodes=None):
        """Shadow planes = transforms carrying the stamped ``basePlaneSize``
        attr. ``nodes`` limits the search (their descendants included, so a
        selected ``*_shadow_grp`` finds its plane); None scans the scene."""
        if nodes:
            # Selections can carry non-DAG nodes (shaders, sets) — filter to
            # transforms before walking descendants.
            pool = cmds.ls([str(n) for n in nodes], transforms=True) or []
            if pool:
                # fullPath: bare leaf names are ambiguous under duplicate
                # transform names and crash attributeQuery; ls() normalizes
                # back to shortest-unique (matching the scene-scan branch).
                kids = (
                    cmds.listRelatives(pool, ad=True, type="transform", fullPath=True)
                    or []
                )
                pool = cmds.ls(pool + kids) or []
        else:
            pool = cmds.ls(type="transform") or []
        return [
            n
            for n in dict.fromkeys(pool)
            if cmds.attributeQuery("basePlaneSize", node=n, exists=True)
        ]

    @classmethod
    def bake_planes(cls, planes=None, start=None, end=None):
        """Bake shadow planes' expression-driven channels to keyframes and
        delete the live rig nodes (expression + driver nodes) so the result
        exports cleanly to FBX.

        Keys the transform channels and euler-unrolls the baked ``rotateY``.
        The fade is not keyed: every reader evaluates it from the record
        (``ptk.ShadowProjection.fade``), so the plane takes no part in the
        ``render_effects`` record. The baked plane's viewport fade holds at
        its intensity (the fade's ceiling); Unbake restores the live preview.

        Args:
            planes: Shadow plane transform(s); None bakes every shadow plane
                in the scene that still has a live expression.
            start/end: Frame range; defaults to the playback range.

        Returns:
            The list of planes that were baked.
        """
        planes = cls.find_shadow_planes(planes)
        if start is None:
            start = cmds.playbackOptions(q=True, min=True)
        if end is None:
            end = cmds.playbackOptions(q=True, max=True)

        live = []  # (plane, rig nodes to delete after the bake)
        for plane in planes:
            if cmds.referenceQuery(plane, isNodeReferenced=True):
                # A referenced rig's expression can't be deleted from here —
                # bake in the source file instead of half-baking this one.
                cls.logger.warning(f"Skipping referenced shadow plane: {plane}")
                continue
            exprs, drivers = cls._live_rig_nodes(plane)
            if not exprs:
                continue  # already baked / hand-keyed
            live.append((plane, exprs | drivers))
        if not live:
            return []

        # ONE bakeResults over every live plane's plugs — simulation=True
        # replays the whole timeline, so baking per-plane would cost one
        # full playback per rig.
        plugs = [
            f"{plane}.{ch}"
            for plane, _ in live
            for ch in cls.BAKE_CHANNELS
            if cmds.attributeQuery(ch, node=plane, exists=True)
        ]
        cmds.bakeResults(
            plugs,
            time=(start, end),
            simulation=True,
            sampleBy=1,
            disableImplicitControl=True,
            preserveOutsideKeys=False,
        )
        for _, nodes in live:
            for node in nodes:
                if cmds.objExists(node):
                    cmds.delete(node)
        baked = [plane for plane, _ in live]
        for plane in baked:
            cls._unroll_rotation(plane)
            cls._hold_fade(plane)
        cls.refresh_export_metadata()
        return baked

    #: What this session already said of a plane, ``(kind, node uuid)``: an
    #: authoring publish runs on every dial change, so a lasting condition is
    #: told once (:meth:`_note_once`).
    _NOTED = set()
    #: Planes whose version 2 fade keys an export stage stripped, by uuid, to
    #: the sentence that says so: told by the record's producer, whose report
    #: the write keeps (a stage runs before the report starts).
    _RETIRED = {}

    @classmethod
    def _note_once(cls, ctx, kind, plane, text):
        """Say *text* once a session for *plane* and *kind*: in *ctx*'s
        report, or as a warning outside an export."""
        key = (kind, (cmds.ls(plane, uuid=True) or [str(plane)])[0])
        if key in cls._NOTED:
            return
        cls._NOTED.add(key)
        if ctx is not None:
            ctx.note(text)
        else:
            cls.logger.warning(text)

    @classmethod
    def retire_v2_fade(cls, planes=None, *, ctx=None):
        """Strip a version 2 bake's fade from baked shadow planes (no
        expression left): the keyed ``opacity`` and the visibility keys
        mirrored from it. Under v3 every
        reader evaluates the fade from the record, so those keys would ship
        it twice (a ``render_effects`` track beside it); the plane is given
        its fade node, its ``opacity`` the authored value again, and its
        viewport fade holds at its intensity, as a v3 bake's does
        (:meth:`_hold_fade`). Only a plane with no fade node holds such keys
        (:meth:`_v2_fade_curves`): an ``opacity`` or ``visibility`` keyed on
        any other is the artist's and stays. One undo step; idempotent, so
        every export stages it on the planes it ships (:meth:`stage_v2_fade`)
        before any record is produced, and the record's producer says it
        once (*ctx*).

        Parameters:
            planes: Shadow plane transform(s); None = every plane.
            ctx (ptk.ExportContext): The report the strip is told in;
                ``None`` keeps it for the next export's.

        Returns:
            The planes stripped.
        """
        retired = []
        for plane in cls.find_shadow_planes(planes):
            if cls.plane_is_live(plane) or cmds.referenceQuery(
                plane, isNodeReferenced=True
            ):
                continue  # a bake deletes the expression; a live fade is its own
            if not cls._v2_fade_curves(plane):
                continue  # none, or the artist's keys on a plane with a fade node
            with CoreUtils.undo_chunk("Retire Shadow Fade Keys"):
                cls._drop_v2_fade(plane)
                cls._hold_fade(plane)  # on its new fade node: opacity authored again
            uuid = (cmds.ls(plane, uuid=True) or [str(plane)])[0]
            cls._RETIRED[uuid] = (
                f"{CoreUtils.leaf_name(plane)}: its fade keys (a version 2 bake's "
                "opacity and visibility keys) were removed -- every reader "
                "evaluates the fade from the shadows record."
            )
            retired.append(plane)
        if ctx is not None:  # what this or an earlier stage stripped, told once
            for plane in cls.find_shadow_planes(planes):
                text = cls._RETIRED.pop((cmds.ls(plane, uuid=True) or [""])[0], None)
                if text:
                    cls._note_once(ctx, "v2_fade", plane, text)
        return retired

    @classmethod
    def _hold_fade(cls, plane):
        """The viewport fade of a plane no expression drives: its intensity,
        the fade's ceiling (:meth:`bake_planes`), held where the preview
        draws it (:meth:`_fade_plug`) -- on the material's fade node, made
        first for a plane built before it (:meth:`_ensure_fade_node`), so the
        hold never lands on the plane's ``opacity``, which the exporter
        reads as authored."""
        if cls._fade_node(plane) is None:
            rig = cls.from_plane(plane)
            if rig is not None and rig.opacity_mult:
                rig._relink_drivers(rig._ensure_fade_node)
        plug = cls._fade_plug(plane)
        if not cmds.objExists(plug) or cmds.listConnections(
            plug, source=True, destination=False
        ):
            return
        held = float(cls._plane_attr(plane, "shadowIntensity", 1.0))
        cmds.setAttr(plug, min(1.0, max(0.0, held)))

    # ------------------------------------------------------------------ delete
    def delete(self, delete_textures=False):
        """Delete this rig completely. See :meth:`delete_rigs`."""
        return self.delete_rigs([self.shadow_plane], delete_textures=delete_textures)

    @classmethod
    def delete_rigs(cls, planes=None, delete_textures=False):
        """Tear down shadow rig(s) completely — live or baked.

        Removes, per plane: the plane and its enclosing ``*_shadow_grp``
        (when it holds nothing but the plane and its contact), the expression
        and driver nodes, the whole shading network (shader, SG,
        file/place2d/opacity nodes — via the ``shadowRigMembers`` manifest
        stamped at create), and the contact locator, under the targets'
        parent or, for targets sharing none, in the group. The targets and the
        shared shadow-source locator are left untouched; the ``shadows``
        channel is republished afterwards.

        Rigs built before the manifest existed still lose the plane, group,
        contact locator (found by its name) and any live expression/driver
        nodes (resolved via connections); their shading network is left
        assigned-but-orphaned.

        Args:
            planes: Shadow plane transform(s); None deletes every shadow
                rig in the scene.
            delete_textures: Also remove the silhouette PNG from disk.

        Returns:
            The list of planes that were deleted.
        """
        from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

        planes = cls.find_shadow_planes(planes)
        deleted = []
        repack = False
        previous = cls._sampled_atlases()
        maps = []  # the deleted rigs' own PNGs (delete_textures)
        for plane in planes:
            if cmds.referenceQuery(plane, isNodeReferenced=True):
                # Referenced nodes can't be deleted from here — tear the rig
                # down in its source file.
                cls.logger.warning(f"Skipping referenced shadow plane: {plane}")
                continue
            # A live preview's nodes are not in the manifest (display state,
            # never rig content): stand it down first or they outlive the rig.
            if ShadowPreview.is_attached(plane):
                ShadowPreview.detach(plane)
            doomed = set()
            # The stamped manifest (rename-proof; includes the shading
            # network and the ShaderFX graph's stock file nodes).
            if cmds.attributeQuery(cls._MEMBER_ATTR, node=plane, exists=True):
                doomed.update(
                    cmds.listConnections(
                        f"{plane}.{cls._MEMBER_ATTR}",
                        source=True,
                        destination=False,
                    )
                    or []
                )
            # Live rig nodes via connections (covers pre-manifest rigs).
            exprs, drivers = cls._live_rig_nodes(plane)
            doomed |= exprs | drivers
            # Its contact: a manifest member, unless it hangs in the rig's own
            # group (targets sharing no parent), a subtree the manifest skips.
            contact = cls._plane_contact(plane)
            if contact:
                doomed.add(contact)

            if delete_textures:
                maps += [cls._plane_texture_path(plane), cls._plane_horizon_path(plane)]
            # An atlased rig leaves its tile behind; the survivors repack below.
            atlased = cls.plane_is_atlased(plane)
            # The enclosing group — only when named like ours and holding
            # nothing but this plane and its contact (never a user's own
            # parent group).
            root = plane
            parent = cmds.listRelatives(plane, parent=True, fullPath=True)
            if parent and CoreUtils.leaf_name(parent[0]).endswith("_shadow_grp"):
                kids = cmds.listRelatives(parent[0], children=True, fullPath=True)
                if set(kids or []) <= set(cmds.ls(plane, long=True)) | {contact}:
                    root = parent[0]
            for node in [root] + sorted(doomed):
                if node and cmds.objExists(node):
                    cmds.delete(node)
            deleted.append(plane)
            repack = repack or atlased
        if maps:
            # A PNG a surviving plane still reads (a duplicated rig shares
            # its maps) stays, and one held open stays, named; the node
            # teardown has happened.
            read = [
                p
                for plane in cls.find_shadow_planes()
                for p in (
                    cls._plane_texture_path(plane),
                    cls._plane_horizon_path(plane),
                )
            ]
            ptk.FileUtils.remove_files(maps, warn=cls.logger.warning, keep=read)
        if repack:
            cls._repack_atlased(previous)
        if deleted:
            cls.refresh_export_metadata()
        return deleted

    @classmethod
    def plane_materials(cls, planes=None):
        """The shaders shadow *planes* wear (every plane when None), once each.

        The REAL material, a horizon preview's stand-in looked through
        (:meth:`_plane_shading`). What an exporter asks to shade unlit.
        """
        found = (cls._plane_shading(p)[0] for p in cls.find_shadow_planes(planes))
        return [m for m in dict.fromkeys(found) if m]

    @classmethod
    def set_intensity(cls, planes, value):
        """Overall darkness of *planes*' shadows, 0-1: the ``shadowIntensity``
        dial (the record's ``intensity``).

        A live rig's expression multiplies it into the fade. A plane it no
        longer drives -- baked, or its links broken on purpose -- holds its
        viewport fade itself, already holding the old intensity, so that fade
        is rescaled by new / old (a v2 bake's fade keys keep their shape).
        Every reader caps the fade it evaluates by the published intensity.

        Returns:
            The planes changed.
        """
        value = min(1.0, max(0.0, float(value)))

        def rescale(plane, old, value, how):
            plug = cls._fade_plug(plane)
            if how == "keys":
                if old > 1e-6:
                    cmds.scaleKey(plug, valueScale=value / old, valuePivot=0.0)
                else:  # nothing left to scale: the dial is the fade
                    cmds.keyframe(plug, edit=True, absolute=True, valueChange=value)
            elif how is None:
                current = cmds.getAttr(plug)
                cmds.setAttr(
                    plug, min(1.0, current * value / old) if old > 1e-6 else value
                )

        return cls._retune(
            planes,
            "shadowIntensity",
            value,
            cls._fade_plug,
            rescale,
            "Shadow Intensity",
        )

    @classmethod
    def set_ground_height(cls, planes, value):
        """World Y of the floor under *planes*: the ``groundHeight`` stamp (the
        record's ``ground``) a live expression lays the plane on, plus the
        record's lift (:meth:`_ground_lift`) -- for a floor that is not at 0.

        A plane the expression no longer drives is laid on it too: a held
        ``translateY`` is set to the floor plus the offset (the stamp may be
        stale on a plane moved by hand), keyed ones shift by the difference
        (they were baked from the old stamp).

        *value* is in the working unit; each plane takes it in its own rig's
        unit (:meth:`rig_unit`), the one its stamps and expression are in.

        Returns:
            The planes changed.
        """
        value = float(value)

        def move(plane, old, value, how):
            plug = f"{plane}.translateY"
            if how == "keys":
                cmds.keyframe(plug, edit=True, relative=True, valueChange=value - old)
            elif how is None:
                cmds.setAttr(plug, value + cls._ground_lift(cls.rig_unit(plane)))

        return cls._retune(
            planes,
            "groundHeight",
            value,
            "translateY",
            move,
            "Shadow Ground Height",
            length=True,
        )

    @classmethod
    def _retune(cls, planes, stamp, value, channel, carry, label, length=False):
        """Set *stamp* to *value* on every shadow plane in *planes*, and hand
        what a live expression would have done with it to ``carry(plane, old,
        value, how)`` -- *how* is ``"keys"`` (an animCurve drives *channel*, an
        attribute of the plane or ``channel(plane) -> plug``),
        ``"driven"`` (anything else does: the expression reads the stamp
        itself) or None (it holds a value of its own). One undo step;
        republishes the export record.

        A *length* is in the working unit: each plane takes it converted to
        its rig's unit (:meth:`rig_unit`), and its edit runs in that unit
        (``Units.working_as``), so a stamp written after the user switched
        units is still in the unit its expression and the record read it in.
        """
        changed = []
        with CoreUtils.undo_chunk(label):
            for plane in cls.find_shadow_planes(planes):
                plug = f"{plane}.{stamp}"
                if not cmds.objExists(plug):
                    continue
                unit = cls.rig_unit(plane) if length else None
                new = Units.convert(value, "working", unit) if length else value
                with Units.working_as(linear=unit, angle=None):
                    old = float(cmds.getAttr(plug))
                    cmds.setAttr(plug, new)
                    drivers = (
                        cmds.listConnections(
                            channel(plane) if callable(channel) else f"{plane}.{channel}",
                            source=True,
                            destination=False,
                            skipConversionNodes=True,
                        )
                        or []
                    )
                    if not drivers:
                        how = None
                    elif cmds.nodeType(drivers[0]).startswith("animCurve"):
                        how = "keys"
                    else:
                        how = "driven"
                    carry(plane, old, new, how)
                changed.append(plane)
            if changed:
                cls.refresh_export_metadata()
        return changed

    @classmethod
    def _rig_attr_names(cls):
        """Every attribute the rig stamps on a plane, by name."""
        from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

        names = {
            "shadowIntensity",
            "falloffPower",
            "maxStretch",
            "fadeHeight",
            "groundHeight",
            "basePlaneSize",
            "objectHeight",
            "footprintRadius",
            "sourceSize",
            ShadowPreview.SHADER_ATTR,
            ShadowPreview.RESTORE_ATTR,
        }
        for key, value in vars(cls).items():
            if key.endswith("_ATTR") and isinstance(value, str):
                names.add(value)
            elif key.endswith("_ATTRS") and isinstance(value, tuple):
                names.update(v for v in value if isinstance(v, str))
        return names

    @classmethod
    def detach_planes(cls, planes=None, suffix="_plane"):
        """Turn shadow rig(s) into plain textured planes: no rig, nothing extra.

        For a shadow that stays where it is (a static prop's, its links broken
        on purpose): what exports is a quad, one unlit material and one PNG.
        Per plane --

        * the silhouette is written to ``<silhouette><suffix>.png`` beside it
          with the plane's CURRENT fade multiplied into its alpha -- its live
          one (:meth:`viewport_fade`), the value the rig's material computed
          per frame, or for a baked plane (its fade held at its intensity) the
          fade every reader evaluates there (:meth:`plane_fade`);
        * the material becomes a ``surfaceShader`` (Maya's unlit model:
          colour and transparency from that PNG), which the GLB writes
          ``KHR_materials_unlit`` (``MaterialRecords``' unlit family) and the FBX
          carries as a plain textured material;
        * the expression, its drivers, the contact locator and the old shading
          network go (the ``shadowRigMembers`` manifest), and so does every
          attribute the rig stamped -- the plane is no longer a shadow plane,
          so no tool re-places, re-renders or exports it as one.

        The plane keeps its transform where the rig left it, and any keys on
        its transform channels; the opacity keys go with the fade. An atlased
        plane is unpacked first, so its UVs span its own PNG. One undo step;
        the ``shadows`` channel is republished after.

        Parameters:
            planes: Shadow plane transform(s), or anything that resolves one
                (:meth:`find_shadow_planes`); ``None`` detaches every rig.
            suffix: Appended to the silhouette's file stem for the new PNG.

        Returns:
            ``{plane: png path}`` for each plane detached.
        """
        from PIL import Image

        from mayatk.rig_utils.shadow_rig.shadow_preview import ShadowPreview

        planes = [
            p
            for p in cls.find_shadow_planes(planes)
            if not cmds.referenceQuery(p, isNodeReferenced=True)
        ]
        done = {}
        if not planes:
            return done
        with CoreUtils.undo_chunk("Detach Shadow Planes"):
            atlased = [p for p in planes if cls.plane_is_atlased(p)]
            if atlased:
                cls.unpack_atlas(atlased)
            for plane in planes:
                if ShadowPreview.is_attached(plane):
                    ShadowPreview.detach(plane)
                source = cls._plane_texture_path(plane)
                if not source or not os.path.isfile(source):
                    cls.logger.warning(
                        f"Not detached: {plane} has no silhouette on disk "
                        f"({source or 'no file node'})."
                    )
                    continue
                fade = (
                    cls.viewport_fade(plane)
                    if cls.plane_is_live(plane)
                    else cls.plane_fade(plane)
                )
                stem, _ext = os.path.splitext(source)
                path = f"{stem}{suffix}.png"
                with Image.open(source) as image:
                    rgba = image.convert("RGBA")
                alpha = rgba.getchannel("A").point(
                    lambda a: int(round(a * max(0.0, min(1.0, fade))))
                )
                rgba.putalpha(alpha)
                rgba.save(path)

                # The quad's construction history is in the manifest, and
                # deleting a creation node takes its mesh: bake it in first.
                cmds.delete(plane, constructionHistory=True)
                doomed = set()
                if cmds.attributeQuery(cls._MEMBER_ATTR, node=plane, exists=True):
                    doomed.update(
                        cmds.listConnections(
                            f"{plane}.{cls._MEMBER_ATTR}",
                            source=True,
                            destination=False,
                        )
                        or []
                    )
                exprs, drivers = cls._live_rig_nodes(plane)
                doomed |= exprs | drivers
                doomed.update(cls._plane_shading_groups(plane))
                shader = cls._plane_shading(plane)[0]
                if shader:
                    doomed.add(shader)
                # Plugs a deleted expression fed keep their last value; the
                # stamps go before the nodes so no dangling input is left.
                for attr in sorted(cls._rig_attr_names()):
                    if cmds.attributeQuery(attr, node=plane, exists=True):
                        plug = f"{plane}.{attr}"
                        # Its keys (a baked fade) would outlive it, orphaned.
                        doomed.update(
                            cmds.listConnections(
                                plug, source=True, destination=False, type="animCurve"
                            )
                            or []
                        )
                        cmds.setAttr(plug, lock=False)
                        cmds.deleteAttr(plug)
                for node in sorted(doomed):
                    if cmds.objExists(node) and node != plane:
                        cmds.delete(node)
                cls._assign_unlit_texture(plane, path)
                done[plane] = path
            if done:
                cls.refresh_export_metadata()
        if done:
            cls.logger.info(
                f"Detached {len(done)} shadow plane(s) to textured planes: "
                + ", ".join(CoreUtils.leaf_name(p) for p in done)
            )
        return done

    @staticmethod
    def _assign_unlit_texture(plane, path):
        """Give *plane* a fresh ``surfaceShader`` showing *path* (colour + alpha)."""
        leaf = CoreUtils.leaf_name(plane)
        file_node, _place2d = MatUtils.create_file_node(path, name=leaf)
        shader = cmds.shadingNode("surfaceShader", asShader=True, name=f"{leaf}_mat")
        cmds.connectAttr(f"{file_node}.outColor", f"{shader}.outColor")
        cmds.connectAttr(f"{file_node}.outTransparency", f"{shader}.outTransparency")
        MatUtils.create_shading_group(shader, assign_to=plane)
        return shader

    def _link_members(self, new_nodes):
        """Stamp the build's support nodes onto the plane as a multi message
        attr — :meth:`delete_rigs`' rename-proof teardown manifest.

        ``new_nodes`` is the created-node set diff captured around the build
        (long names). The plane's and source's subtrees are excluded: the
        plane/group are the deletion roots, and the source locator is shared
        across rigs by design. Everything else — contact locator, expression,
        driver nodes, the whole shading network (including the ShaderFX
        graph's stock file nodes) — is linked.
        """
        if not cmds.attributeQuery(
            self._MEMBER_ATTR, node=self.shadow_plane, exists=True
        ):
            cmds.addAttr(
                self.shadow_plane,
                ln=self._MEMBER_ATTR,
                at="message",
                multi=True,
                indexMatters=False,
            )
        roots = cmds.ls(
            [n for n in (self.shadow_plane, self.group, self.light) if n],
            long=True,
        )
        subtree_prefixes = tuple(f"{r}|" for r in roots)
        for node in sorted(new_nodes):
            if not cmds.objExists(node):
                continue
            if node in roots or node.startswith(subtree_prefixes):
                continue
            cmds.connectAttr(
                f"{node}.message",
                f"{self.shadow_plane}.{self._MEMBER_ATTR}",
                nextAvailable=True,
                force=True,
            )

    @classmethod
    def create(
        cls,
        targets,
        light_pos=None,
        texture_res=512,
        *,
        source_name=DEFAULT_SOURCE_NAME,
        recursive=True,
        mode="orbit",
        ground_height=0.0,
        shader_type="standard",
        rig_type="projected",
        horizon_size=None,
        horizon_spans=None,
    ):
        """Create a projected shadow for engine export.

        Args:
            targets: Object(s) to cast shadow from. Can be a single object
                     or a list of objects for a combined shadow.
            rig_type: ``"projected"`` (default: a reader draws the
                silhouette) or ``"horizon"`` (it marches the horizon map,
                the silhouette its fallback). Either bakes the target's
                horizon map (:meth:`bake_horizon`), which every plane
                carries so the engine can follow a runtime light.
            horizon_size, horizon_spans: The horizon map's footprint pixels
                per side and solid spans per column;
                ``pythontk.ShadowHorizon``'s measured defaults when None.
            light_pos: Initial position for a source locator this call creates;
                ``None``: above the targets (:meth:`source_position`).
            texture_res: Resolution of silhouette texture, which is always the
                  projection through the source.
            source_name: The shadow source — any existing transform's name
                         (a light included; a ``directionalLight`` projects
                         along its direction), or the name of a locator to
                         create at ``light_pos``. Reuse a name to share one
                         source; one plane is built per source, so call
                         :meth:`create_for_sources` for several.
            recursive: If True, include descendant meshes in shadow.
            mode: ``"orbit"`` (the plane rotates to face away from the light),
                  the only mode; any other value builds as orbit.
            ground_height: World Y of the ground plane the shadow lies on
                (editable afterwards on the plane's ``groundHeight`` attr).
            shader_type: ``"standard"`` (default) or the retired ``"stingray"``
                (see :meth:`create_material`).

        Returns:
            ShadowRig instance

        Raises:
            ValueError: An unknown *rig_type*, or a Z-up scene (the rig reads
                height along Y, and its record states +Y up).

        Note: a failed build rolls itself back — every node created up to
        the failure (including a source locator this call created) and any
        half-written texture are removed before the exception re-raises.
        """
        if rig_type not in cls.RIG_TYPES:
            raise ValueError(f"rig_type {rig_type!r} is not one of {cls.RIG_TYPES}.")
        if str(cmds.upAxis(query=True, axis=True)).lower() != "y":
            # The rig reads height along Y, and its record states +Y up.
            raise ValueError(
                "No shadow rig: the scene is Z up, and the rig builds its plane "
                "on a Y-up ground. Set the scene's up axis to Y (Preferences > "
                "Settings > World Coordinate System) and build it again."
            )
        shadow = cls(
            targets=targets,
            mode=mode,
            ground_height=ground_height,
            source_name=source_name,
        )
        shadow.rig_type = rig_type
        pre = set(cmds.ls(long=True))
        try:
            shadow.get_or_create_shadow_source(
                position=light_pos, source_name=source_name
            )
            shadow.create_contact_locator()
            shadow.create_shadow_plane()
            shadow.create_silhouette_texture(texture_res, recursive=recursive)
            shadow.create_material(shader_type=shader_type)
            shadow.setup_expression()
            # Follow Source, when it is on: either end of the projection.
            shadow._watch_nodes([shadow.light, *shadow.targets])
            # Every rig carries its horizon map (shadows v3). A Horizon rig
            # draws it, so its failed bake fails the build; a Projected one
            # draws its silhouette and is built without it, warned (an export
            # bakes it, or names the plane it leaves out).
            try:
                shadow.bake_horizon(size=horizon_size, spans=horizon_spans)
            except (ValueError, RuntimeError, OSError) as error:
                if rig_type == "horizon":
                    raise
                shadow.logger.warning(
                    f"{CoreUtils.leaf_name(shadow.shadow_plane)}: no horizon map "
                    f"baked ({error}); an export bakes one, or leaves the plane "
                    "out of the shadows record."
                )

            shadow.group = cmds.group(
                empty=True, name=f"{shadow._name_base}_shadow_grp"
            )
            # Re-capture: parenting can path-qualify the name under a collision
            # (same lesson as Controls.create — the stale ref stops resolving).
            shadow.shadow_plane = cmds.parent(shadow.shadow_plane, shadow.group)[0]
            # Targets sharing no parent: the contact hangs in the rig's own
            # group (at the world origin), so it ships with the plane.
            if not cmds.listRelatives(shadow.contact_locator, parent=True):
                shadow.contact_locator = cmds.parent(
                    shadow.contact_locator, shadow.group
                )[0]

            # Stamp the rig's support nodes onto the plane (delete_rigs'
            # teardown manifest) BEFORE the metadata refresh — the data_export
            # carrier is shared and must never enter the manifest.
            shadow._link_members(set(cmds.ls(long=True)) - pre)
            shadow._stamp_rig_links()
        except Exception:
            # Roll back the partial build — a failed create() must not leave
            # orphan nodes (or a half-written texture) behind.
            for node in set(cmds.ls(long=True)) - pre:
                if cmds.objExists(node):  # cascade deletions invalidate paths
                    try:
                        cmds.delete(node)
                    except (RuntimeError, ValueError):
                        pass
            ptk.FileUtils.remove_files(
                (shadow.texture_path, shadow.horizon_path), warn=cls.logger.warning
            )
            raise

        # A rig built while a viewport is isolated must land visible: a
        # Utility Rebuild or a script runs outside the Preview, whose own
        # isolation pass covers only the passes it drives. Idempotent, and a
        # no-op unless a panel has Isolate Select on.
        DisplayUtils.add_to_isolation_set(
            [shadow.group, shadow.shadow_plane, shadow.contact_locator]
        )

        # Publish the engine hand-off record onto the data_export carrier (an
        # export pipeline re-produces it at export time: FbxUtils.PRODUCERS).
        cls.refresh_export_metadata()

        movers = shadow._independent_movers() if len(shadow.targets) > 1 else []
        if movers:
            shadow.logger.warning(
                f"{', '.join(CoreUtils.leaf_name(m) for m in movers)} move on their "
                "own (keyed): a Combined shadow is one rigid caster -- its map and "
                "anchor follow the contact -- so at runtime their shadows stay where "
                "they were drawn. Use Planes: Per object for props that move "
                "independently."
            )
        target_names = ", ".join(str(t) for t in shadow.targets)
        shadow.logger.success(
            f"Shadow rig for {target_names} ({shadow.mode}) — plane "
            f"{shadow.shadow_plane}, source {shadow.light}, "
            f"texture {shadow.texture_path}"
        )
        return shadow

    @classmethod
    def create_for_sources(cls, targets, sources, **kwargs):
        """One shadow rig per source — N lights cast N shadows.

        Each source gets its own plane, expression, and silhouette PNG (the
        projection differs per source), named ``<target>_<source>_shadow``
        for any source but the default ``shadow_source`` (which keeps the
        plain ``<target>_shadow``). ``kwargs`` pass through to :meth:`create`.

        Args:
            targets: Object(s) to cast shadow from.
            sources: Source transform names (existing transforms, lights
                included, or locator names to create).

        Returns:
            The list of ShadowRig instances, in ``sources`` order.
        """
        names = [str(s) for s in ptk.make_iterable(sources) if str(s).strip()]
        if not names:
            names = [cls.DEFAULT_SOURCE_NAME]
        kwargs.pop("source_name", None)
        return [cls.create(targets, source_name=name, **kwargs) for name in names]

    @classmethod
    def create_horizon_for_sources(cls, targets, sources, **kwargs):
        """:meth:`create_for_sources` for the ``horizon`` rig type."""
        kwargs["rig_type"] = "horizon"
        return cls.create_for_sources(targets, sources, **kwargs)

    @classmethod
    def create_per_object(cls, targets, sources, **kwargs):
        """One rig per target per source — the panel's *Per object* planes.

        Each transform gets its own contact, quad, tile and record (a table
        with props on it is a *Combined* rig instead); ``kwargs`` pass through
        to :meth:`create`. Returns the rigs, targets-major.
        """
        rigs = []
        for target in ptk.make_iterable(targets):
            rigs.extend(cls.create_for_sources([target], sources, **kwargs))
        return rigs


if __name__ == "__main__":
    sel = cmds.ls(selection=True) or []
    if not sel:
        print("Select object(s) first.")
    else:
        ShadowRig.create(sel)
