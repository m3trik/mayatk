# What the Blender-side conversion scripts read of a scene and do to it, whatever the
# carrier (Blender -> Maya pull).
#
# Not a script of its own: ``BlenderSceneImport.render_script`` places this text in
# each conversion template where the template names it, so the FBX and the USD
# scripts hold one text. It uses what the script it is placed in defines (its
# imports, its run's values).

# glTF containers the conversion opens by IMPORT rather than by open_mainfile.
_GLTF_EXTENSIONS = (".glb", ".gltf")
# Blender file_format -> the extension its saved file must carry. A glTF's images
# are named without one ("Image_0"), and image.save() picks the encoder from the
# extension, so guessing wrong writes a PNG called .jpg that Maya then misreads.
_IMAGE_EXTENSIONS = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "JPEG2000": ".jp2",
    "TARGA": ".tga",
    "TARGA_RAW": ".tga",
    "TIFF": ".tif",
    "OPEN_EXR": ".exr",
    "OPEN_EXR_MULTILAYER": ".exr",
    "HDR": ".hdr",
    "BMP": ".bmp",
    "WEBP": ".webp",
}
# Image formats Maya cannot read (a file node pointed at one reports 0 x 0); an
# unpacked image in one is written as PNG instead.
_MAYA_UNREADABLE_FORMATS = ("WEBP",)
# Principled inputs whose upstream image identifies the map. Both the pre-4.x and
# 4.x+ emission spellings are listed; only the one this Blender has will resolve.
_PBR_SOCKETS = (
    "Base Color",
    "Metallic",
    "Roughness",
    "Normal",
    "Emission Color",
    "Emission",
    "Alpha",
)
# Read off the "glTF Material Output" node group instead of the Principled BSDF --
# see _classified_names.
_GLTF_OUTPUT_SOCKETS = ("Occlusion",)


def collect_empties(bpy):
    """``[{name, display_type}, ...]`` for the scene's Empties (node-type sidecar).

    Neither carrier says what an Empty was. Off an FBX every null becomes a Maya
    locator, and the children-based repair alone demotes EVERY parent to a plain
    group -- including locators that legitimately parent geometry. Off a USD layer
    every Empty is a SHAPELESS transform, so a point marker needs its locator shape
    back. The display type carries the author's intent (non-default = deliberate
    marker -> a locator); a ``maya_node_type`` custom property (stamped
    on round-tripped scenes) overrides both. Mirror of
    ``btk.MayaBridge._manifest_empties`` (the send direction's collector).
    """
    empties = []
    for obj in bpy.context.scene.objects:
        if obj.type != "EMPTY":
            continue
        entry = {"name": obj.name, "display_type": obj.empty_display_type}
        node_type = obj.get("maya_node_type")
        if node_type:
            entry["maya_node_type"] = str(node_type)
        empties.append(entry)
    return empties


def _image_filename(image, taken, classified=None):
    """A unique, filesystem-safe filename for *image* inside TEX_DIR.

    *classified* is the map-type-bearing stem from _classified_names when the image
    feeds a recognized PBR socket; it is what makes the file classifiable on the
    Maya side. Falling back to the datablock name is deliberate rather than fatal --
    an unrecognized socket then behaves exactly like an oddly-named .blend texture.

    Datablock names are not filenames (a glTF's are often "Image_0", and Blender
    de-duplicates with a ".001" suffix that reads as an extension), and two
    datablocks can collide once sanitized -- so the extension comes from the
    ENCODER and uniqueness is enforced here rather than trusted.
    """
    if classified:
        # Already a stem by construction -- never splitext it. A Blender material
        # named "Mat.001" (the norm for any duplicate) would otherwise have its
        # whole map suffix read as an extension: "Mat.001_Base_Color" -> stem
        # "Mat", written as "Mat.png", which classifies as NOTHING on the Maya
        # side -- silently undoing the rename this function exists to perform.
        stem, ext = classified, ""
    else:
        stem, ext = os.path.splitext(os.path.basename(image.name or "image"))
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", stem).strip("._") or "image"
    # The encoder decides, never the name: a glTF names images freely (WebP
    # lightmaps shipped as "x_Lightmap.png"), and a reader trusts the extension.
    ext = _IMAGE_EXTENSIONS.get(image.file_format) or (
        ext if ext.lower() in _IMAGE_EXTENSIONS.values() else ".png"
    )
    name, n = stem + ext, 1
    while name.lower() in taken:
        name, n = "%s_%d%s" % (stem, n, ext), n + 1
    taken.add(name.lower())
    return name


def _images_feeding(socket, seen=None):
    """Every image datablock upstream of *socket* (through Separate Color, Normal
    Map, Mix, node groups -- whatever the glTF importer wired in between)."""
    found, seen = [], set() if seen is None else seen
    for link in getattr(socket, "links", ()) or ():
        node = link.from_node
        if node in seen:
            continue
        seen.add(node)
        if node.bl_idname == "ShaderNodeTexImage":
            if node.image is not None and node.image not in found:
                found.append(node.image)
            continue
        for inp in node.inputs:
            for image in _images_feeding(inp, seen):
                if image not in found:
                    found.append(image)
    return found


def _map_suffix(sockets):
    """The canonical map-type name for an image feeding *sockets*, or None.

    This is the whole reason the unpack renames rather than reusing datablock
    names: the Maya side classifies a manifest file by FILENAME (the shared
    ptk.MapFactory taxonomy), and a glTF's images are named "Image_0" -- they
    would classify as nothing and every PBR slot would be left empty, which is
    an untextured material with no warning at all. The socket a texture feeds is
    the authoritative signal, and it is only available HERE, in the node tree.
    """
    if "Base Color" in sockets:
        return "Base_Color"
    # ANY two of occlusion/roughness/metallic sharing one image is an ORM: its
    # canonical layout (R=AO, G=Roughness, B=Metallic) is exactly glTF's packing,
    # so this covers occlusionRoughnessMetallic and the metallicRoughness-only
    # and occlusionRoughness subsets alike, without naming a channel that is
    # there after one that is not.
    if len(sockets & {"Metallic", "Roughness", "Occlusion"}) > 1:
        return "ORM"
    if "Metallic" in sockets:
        return "Metallic"
    if "Roughness" in sockets:
        return "Roughness"
    if "Occlusion" in sockets:
        return "Ambient_Occlusion"
    if "Normal" in sockets:
        return "Normal_OpenGL"  # glTF normals are OpenGL-convention by spec
    if sockets & {"Emission Color", "Emission"}:
        return "Emissive"
    if "Alpha" in sockets:
        return "Opacity"
    return None


def _classified_names(bpy):
    """``{image: "<material>_<Map_Type>"}`` for every image on a recognized socket.

    First claim wins when two materials share an image, and it HAS to: an image
    datablock carries exactly one filepath, so one file is all that can be written
    for it. Materials sharing an image in the same role (the norm) all resolve to
    the same map type either way; the pathological cross-role case (base color in
    one material, roughness in another) is unrepresentable, not merely unhandled.
    """
    names, roles = {}, {}

    def claim(mat_name, socket, role):
        if socket is None:
            return
        for image in _images_feeding(socket):
            roles.setdefault((mat_name, image), set()).add(role)

    for mat in bpy.data.materials:
        tree = getattr(mat, "node_tree", None)
        if tree is None:
            continue
        for node in tree.nodes:
            if node.bl_idname == "ShaderNodeBsdfPrincipled":
                for socket_name in _PBR_SOCKETS:
                    claim(mat.name, node.inputs.get(socket_name), socket_name)
            elif node.bl_idname == "ShaderNodeGroup":
                # Occlusion never reaches the Principled BSDF: the glTF importer
                # hangs it off a "glTF Material Output" group, so a walk of
                # Principled inputs alone is BLIND to a separate AO texture.
                # Blender's own exporter merges occlusion into the roughness
                # image (verified on 5.1), but Substance / Maya glTF exporters
                # ship a standalone one, and it would arrive unclassified.
                if (getattr(node.node_tree, "name", "") or "").startswith("glTF"):
                    for socket_name in _GLTF_OUTPUT_SOCKETS:
                        claim(mat.name, node.inputs.get(socket_name), socket_name)
    for (mat_name, image), sockets in roles.items():
        suffix = _map_suffix(sockets)
        if suffix and image not in names:
            names[image] = "%s_%s" % (mat_name, suffix)
    return names


def _unpack_images(bpy, missing_only=False):
    """Write every PACKED image to TEX_DIR and repoint its datablock at the file.

    Load-bearing for a glTF source: the container holds its images, so without this
    every one of them resolves to no on-disk file -- the FBX route would write a
    file-less texture manifest (a NAMED warning and gray materials on the Maya side)
    and the USD route's KEEP texture mode would reference nothing. A .blend's
    images point at files already, all but one stored in it whose own file is not
    on disk: *missing_only* writes those alone.

    Each file is named for the MAP TYPE its socket implies (see _map_suffix), not for
    the datablock -- the Maya-side rebuild classifies by filename, and "Image_0" is
    not a classification. An image feeding no recognized socket keeps its datablock
    name and degrades exactly as an oddly-named .blend texture already does.

    TEX_DIR is a persistent, source-keyed dir the Maya side owns (BlenderSceneImport
    ._texture_dir), deliberately NOT the conversion scratch: the intermediate is
    promoted into a cache slot and outlives that scratch, so textures written beside
    it would be swept out from under the payload referencing them.

    Best-effort per image -- one unwritable datablock degrades to the existing
    file-less-entry warning instead of failing the whole conversion.
    """
    if not TEX_DIR:
        return
    os.makedirs(TEX_DIR, exist_ok=True)
    classified = _classified_names(bpy)
    taken, saved = set(), 0
    for image in bpy.data.images:
        if image.packed_file is None:
            continue
        if missing_only and _resolved_image_file(bpy, image):
            continue
        if image.file_format in _MAYA_UNREADABLE_FORMATS:
            # Re-encoded on save (measured on 5.1): a glTF's WebP map written as
            # WebP is a file node reading 0 x 0 on the Maya side.
            image.file_format = "PNG"
        path = os.path.join(
            TEX_DIR, _image_filename(image, taken, classified.get(image))
        )
        try:
            image.filepath_raw = path
            # Unconditional: this runs only on a conversion cache MISS (a full
            # Blender launch), so skipping a write that "looks done" saves nothing
            # measurable and would silently adopt a truncated file left by a
            # killed or half-failed earlier run.
            image.save()
            saved += 1
            print("  unpacked %r -> %s" % (image.name, os.path.basename(path)))
        except Exception as e:
            print("could not unpack image %r: %s" % (image.name, e))
    print("unpacked %d packed image(s) to %s" % (saved, TEX_DIR))


def _import_gltf(bpy):
    """Import SRC_PATH, tolerant of the importer's home moving between versions.

    ``import_scene.gltf`` is the long-standing spelling; Blender's newer file
    handlers register importers under ``wm.*``, so the ``wm.gltf_import`` fallback
    keeps a rename from breaking the pull -- the same per-version tolerance the
    export call applies to its kwargs.
    """
    missing = []
    for name, op in (
        ("import_scene.gltf", getattr(bpy.ops.import_scene, "gltf", None)),
        ("wm.gltf_import", getattr(bpy.ops.wm, "gltf_import", None)),
    ):
        if op is None:
            continue
        try:
            op(filepath=SRC_PATH)
            return
        except Exception as e:
            # Only an UNREGISTERED spelling moves on to the next one. A registered
            # importer that refuses the file has said why, and that reason is the
            # error -- trying the other spelling would bury it under "could not
            # be found" (measured: KHR_texture_basisu, reported three times over).
            if "could not be found" not in str(e):
                raise RuntimeError(re.sub(r"^Error:\s*", "", str(e).strip())) from None
            missing.append(name)
    raise RuntimeError(
        "no glTF importer in this Blender (tried %s)" % ", ".join(missing or ["none"])
    )


def _drop_material_extras(bpy):
    """Remove the custom properties the glTF importer copies onto MATERIALS from
    their ``extras``.

    Blender's FBX exporter writes a material's custom properties, and Maya's FBX
    importer cannot place one of them: it errors per property per mesh
    ("setAttr: No object matches name: ...|<material>.fromFBX" -- 56 lines for one
    FBX2glTF deliverable, every material of which carries ``extras.fromFBX``). They
    describe the file the glTF was converted FROM, not the scene. Object extras
    stay: those land as attributes.
    """
    dropped = 0
    for mat in bpy.data.materials:
        for key in list(mat.keys()):
            del mat[key]
            dropped += 1
    if dropped:
        print("dropped %d glTF material extra(s)" % dropped)


def open_source(bpy):
    """Load SRC_PATH into the conversion session.

    A .blend REPLACES the session (``open_mainfile``). A glTF is *imported* into it,
    so the factory startup scene is emptied first -- ``--factory-startup`` still
    loads the default cube/camera/light, which would otherwise ride the intermediate
    straight into the user's Maya scene. Nothing downstream can tell the two source
    kinds apart after this.
    """
    if os.path.splitext(SRC_PATH)[1].lower() not in _GLTF_EXTENSIONS:
        bpy.ops.wm.open_mainfile(filepath=SRC_PATH, load_ui=False)
        # An image stored in the .blend with no file on disk would cross as
        # nothing: no reader of the manifest can open it.
        _unpack_images(bpy, missing_only=True)
        return
    bpy.ops.wm.read_factory_settings(use_empty=True)
    _import_gltf(bpy)
    _drop_material_extras(bpy)
    _unpack_images(bpy)


def _sanitize_prim_name(name):
    """Mirror of Blender's USD prim-name rewrite (probe-verified on 5.1): every
    char outside ``[A-Za-z0-9_]`` becomes ``_``, and a leading digit is PREFIXED
    with ``_`` -- unlike ``TfMakeValidIdentifier``, which would REPLACE it. The
    sidecar must record what the exporter actually writes, so match the DCC,
    not Tf. Keep identical to the blendertk twin.
    """
    if not name:
        return "_"
    name = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if name[0].isdigit():
        name = "_" + name
    return name


def _has_active_modifier(ob):
    """Whether *ob* carries an active modifier, which leaves it out of its
    linked duplicates' instance set. One that reshapes it (an Array, a Mirror)
    makes the exporter write it a mesh of its own; an Armature deforms it per
    object, and one shared Maya shape carries one deformation under every
    instance. A copy of blendertk's ``MayaBridge._has_active_modifier``, held
    to it by a test."""
    return any(mod.show_viewport or mod.show_render for mod in ob.modifiers)


def collect_instance_groups(bpy):
    """Blender linked duplicates -> ``[[sanitized prim names sharing one mesh], ...]``.

    The mirror of the Maya-side collector. The export is flat (see
    ``use_instancing``), so the sharing relationship travels as data and
    ``_apply_instance_manifest`` rebuilds real Maya instances from it -- without
    this, a .blend whose props are linked duplicates arrives as N independent
    shapes and the scene's memory profile is wrong (the FBX route preserves it
    for free, so USD has to match that to be a usable alternative).

    Names are recorded SANITIZED -- what the exporter writes as prim names --
    so the Maya side matches them 1:1 (``Chair.001`` exports as ``Chair_001``;
    raw names would silently miss). Two objects whose names sanitize to the
    SAME prim name are renamed apart unpredictably by the exporter
    (``a_b``/``a_b_001``, probe-verified), so a collision touching a recorded
    member fails the export loudly rather than shipping a sidecar that cannot
    match.

    Recorded, never inferred: matching by geometry would also fuse
    coincidentally-identical meshes, making an edit to one silently change
    another. And recorded only where the mesh is shared as it is: an object
    with an active modifier is left out (``_has_active_modifier``), since the
    replay gives every member the master's one shape.

    Each group is SORTED. ``scene.objects`` iterates in insertion order, so the same
    scene converted twice recorded its members in different orders -- which made the
    sidecar unreproducible and, on the FBX route, handed the replay a different
    "first" member each time (measured: one hop listed ``ASSET_001`` first and the
    next ``ASSET_001_001``). The replay picks its own master regardless, but a
    deterministic sidecar is what makes two conversions comparable at all.
    """
    sanitized = {}
    for ob in bpy.context.scene.objects:
        sanitized.setdefault(_sanitize_prim_name(ob.name), []).append(ob.name)

    groups = {}
    for ob in bpy.context.scene.objects:
        if ob.type != "MESH" or ob.data is None:
            continue
        if _has_active_modifier(ob):
            continue
        groups.setdefault(ob.data.name, []).append(ob.name)
    recorded = [names for names in groups.values() if len(names) > 1]

    colliding = {}
    for names in recorded:
        for name in names:
            key = _sanitize_prim_name(name)
            if len(sanitized[key]) > 1:
                colliding[key] = sanitized[key]
    if colliding:
        raise RuntimeError(
            "Object names collide after USD prim sanitization -- the exporter "
            "renames them apart unpredictably, so their linked duplicates could "
            "not be matched on the Maya side. Rename to distinct prim-safe "
            "names or pull via FBX: "
            + "; ".join("{} <- {}".format(k, v) for k, v in sorted(colliding.items()))
        )
    return [sorted(_sanitize_prim_name(n) for n in names) for names in recorded]


def _action_fcurves(action, slot=None):
    """The fcurves of *action* -- *slot*'s own when given, else every slot's -- on
    any Blender.

    Dependency-free copy of ``btk.CoreUtils._slot_fcurves`` (pinned by AST
    identity): 4.4+ actions are layered and 5.x drops the flat ``action.fcurves``
    entirely, so keys live in per-slot channelbags (read first: on 4.4-5.0 the flat
    list is a FIRST-slot proxy). Pass the object's
    ``action_slot``: one action can drive several objects through slots, and a
    slot-blind read hands each of them every other object's curves.
    """
    layers = getattr(action, "layers", None)
    if not layers:
        legacy = getattr(action, "fcurves", None)
        return list(legacy) if legacy is not None else []
    out = []
    for layer in layers:
        for strip in layer.strips:
            if slot is not None:
                cb = strip.channelbag(slot)
                if cb is not None:
                    out.extend(cb.fcurves)
            else:
                out.extend(fc for cb in strip.channelbags for fc in cb.fcurves)
    return out


def collect_visibility(bpy):
    """``{object name: [[frame, visibility], ...]}`` -- the manifest's ``visibility``
    section, in MAYA's convention (``1`` = visible).

    Neither Blender exporter carries a show/hide. The FBX one bakes only Lcl
    Translation / Rotation / Scaling: measured on a production module, 54 objects
    carried ``hide_viewport`` keys and every one arrived in Maya static -- 39 of them
    with no animation whatsoever, which is how the loss first read. The USD one
    writes no visibility samples for them either: the same module's USD return leg
    delivered 83 show/hide-only objects static and not one visibility curve
    (2026-09-21). These are the plug and failed-component toggles, i.e. the content
    of the module.

    The mirror of the send direction, which puts Maya's baked ``.visibility`` in this
    same section for ``btk.MayaSceneImport`` to replay as ``hide_*`` keys: same
    section, same value convention, opposite direction. ``hide_viewport`` is
    preferred over ``hide_render`` because the send direction writes both from one
    Maya plug and it is the one the artist sees.

    What an ancestor already says is left OUT. Maya inherits visibility down the DAG
    and Blender's ``hide_*`` does not, so the send direction BAKES an ancestor's
    show/hide onto every descendant to make the scene look right there. Writing those
    copies back would key in Maya what Maya derives for itself, and the next send
    would bake one level deeper again: measured, the module's animated-object count
    went 65 -> 85 in a single round trip, which is a fixed-point failure that
    compounds. A track identical to the nearest keyed ancestor's is therefore
    dropped -- 44 of this module's 54 -- leaving the ~10 an artist actually authored,
    and the evaluated result is unchanged because Maya re-derives the rest.

    Collected before the export touches the scene -- on the FBX route before
    ``stand_in_dropped_objects``, which renames an object the exporter would drop and
    gives its name to the Empty that ships instead: the keys then travel under the
    name the payload really carries.
    """
    tracks = {}
    for obj in bpy.context.scene.objects:
        data = getattr(obj, "animation_data", None)
        action = getattr(data, "action", None)
        if action is None:
            continue
        slot = getattr(data, "action_slot", None)
        curves = {fc.data_path: fc for fc in _action_fcurves(action, slot)}
        fcurve = curves.get("hide_viewport") or curves.get("hide_render")
        if fcurve is None:
            continue
        keys = sorted(
            # Blender hides on TRUE; Maya's .visibility shows on 1.
            (float(key.co[0]), 0.0 if key.co[1] else 1.0)
            for key in fcurve.keyframe_points
        )
        if keys:
            tracks[obj.name] = keys

    def inherited(obj):
        """The nearest ancestor's track -- what Maya applies to *obj* on its own."""
        parent = obj.parent
        while parent is not None:
            if parent.name in tracks:
                return tracks[parent.name]
            parent = parent.parent
        return None

    visibility = {}
    for obj in bpy.context.scene.objects:
        keys = tracks.get(obj.name)
        if not keys or inherited(obj) == keys:
            continue
        visibility[obj.name] = [[frame, value] for frame, value in keys]
    if visibility:
        print(
            "visibility keys for {} object(s) written to the manifest.".format(
                len(visibility)
            )
        )
    return visibility


def hidden_objects(bpy):
    """The objects the screen does not show: the monitor toggle
    (``hide_viewport``), the view layer's eye, or a collection that is hidden --
    what Maya's ``visibility`` off means. Dependency-free copy of
    ``btk.UsdUtils.hidden_objects`` (pinned equal)."""
    out = []
    for o in bpy.data.objects:
        try:
            hidden = o.hide_viewport or o.hide_get() or not o.visible_get()
        except RuntimeError:  # not in the view layer: only the toggle is its own
            hidden = o.hide_viewport
        if hidden:
            out.append(o)
    return out


def hide_is_animated(obj):
    """True when *obj*'s show/hide is keyed: its keys travel in the manifest's
    ``visibility`` section (``collect_visibility``), so it is not stated hidden as
    well. That would pin an object the keys switch, and a child whose track the
    collector drops because an ancestor already says it would stay hidden in Maya
    for good, whatever that ancestor's keys do."""
    data = getattr(obj, "animation_data", None)
    action = getattr(data, "action", None)
    if action is None:
        return False
    return any(
        fc.data_path in ("hide_viewport", "hide_render")
        for fc in _action_fcurves(action, getattr(data, "action_slot", None))
    )


def state_hidden(bpy, visibility):
    """Put every object the screen does not show in *visibility* (``{name: 0}``, the
    manifest's section) and then show them all, for the writer; return how many.

    Neither exporter can write a hidden object where it stands. Blender does not
    evaluate one that nothing shown depends on, so its world matrix is the
    identity's: the FBX writer put it at the world's origin and keyed the way back
    from a parent that moves (a hidden part under a sliding carriage, 116 cm off in
    Maya). The USD writer leaves it out. And each says "hidden" for the monitor
    toggle alone, where the eye and a hidden collection hide as much (measured on
    5.1: both arrived visible). What a collection taken out of the view layer holds
    neither writes at all. A keyed show/hide is muted for the same reason: an
    object is not evaluated on the frames its keys hide it.

    This Blender is disposable: nothing is put back.
    """
    hidden = [
        o
        for o in hidden_objects(bpy)
        # The data nodes are hidden on every side, by the toolkit that makes them.
        if re.sub(r"\.\d+$", "", o.name) not in ("data_export", "data_internal") and not hide_is_animated(o)
    ]
    for obj in hidden:
        visibility[obj.name] = 0
    for obj in bpy.data.objects:  # first: shown again, such a collection would appear
        if obj.instance_collection is not None and obj.instance_collection.hide_viewport:
            obj.instance_type = "NONE"
    for collection in bpy.data.collections:
        collection.hide_viewport = False
        collection.hide_render = False
    layers = [bpy.context.view_layer.layer_collection]
    while layers:
        layer = layers.pop()
        layer.exclude = False
        layer.hide_viewport = False
        layers.extend(layer.children)
    bpy.context.view_layer.update()  # what came back into it takes its own eye below
    for obj in bpy.data.objects:
        data = obj.animation_data
        curves = list(getattr(data, "drivers", None) or ())
        if getattr(data, "action", None) is not None:
            curves += _action_fcurves(data.action, getattr(data, "action_slot", None))
        for curve in curves:
            if curve.data_path in ("hide_viewport", "hide_render"):
                curve.mute = True
        obj.hide_viewport = False
        obj.hide_render = False
        try:
            obj.hide_set(False)
        except RuntimeError:  # in another scene
            pass
    bpy.context.view_layer.update()
    if hidden:
        print("{} hidden object(s) stated in the manifest.".format(len(hidden)))
    return len(hidden)


def scene_settings(bpy):
    """The scene's time setup -- the manifest's ``scene`` section, the one part
    of a scene neither intermediate round-trips whole (FBX carries the fps, USD
    the sampled range). Keys mirror ``btk.scene_settings`` / ``mtk.scene_settings``:
    ``fps``, the playback range the timeline plays (``frame_start``/``frame_end``
    -- the preview range when enabled, else the scene range), the full animation
    range (``anim_start``/``anim_end`` = the scene range) and ``frame_current``.
    Dependency-free copy of ``btk.EnvUtils.scene_settings`` (the send direction's
    in-process reader).
    """
    scene = bpy.context.scene
    render = scene.render
    anim = (scene.frame_start, scene.frame_end)
    playback = (
        (scene.frame_preview_start, scene.frame_preview_end)
        if scene.use_preview_range
        else anim
    )
    return {
        "fps": render.fps / (render.fps_base or 1.0),
        "frame_start": playback[0],
        "frame_end": playback[1],
        "anim_start": anim[0],
        "anim_end": anim[1],
        "frame_current": scene.frame_current,
    }


def _reads_time(bpy):
    """Whether anything in the scene changes with the frame: Blender's own answer,
    the data-blocks its dependency graph re-evaluates when only the frame moves (a
    keyed channel, a driver that reads the frame, a simulation, a cache, a modifier
    that runs on time). A constraint, a driver between two properties and an
    armature with no key are not among them: where nothing reads time each holds
    one pose, and the scene crosses as a still, however long its playback range.

    The mirror of the rule blendertk's Maya half applies (its ``_reads_time``).
    Measured on a skinned rig with no key:
    the FBX bake keyed every bone, 90 curves on 10 joints in Maya. It steps one
    frame and returns: this scene is a throwaway process, never saved. A graph
    that cannot be asked counts as moving.
    """
    scene = bpy.context.scene
    here = scene.frame_current
    seen = []

    def note(_scene, depsgraph=None):
        seen.append(len(depsgraph.updates) if depsgraph is not None else 1)

    scene.frame_set(here)  # current before the step that is measured
    bpy.app.handlers.frame_change_post.append(note)
    try:
        scene.frame_set(here + 1)
    finally:
        bpy.app.handlers.frame_change_post.remove(note)
        scene.frame_set(here)
    return not seen or any(seen)


def _extend_sys_path():
    """Make blendertk/pythontk importable here (Blender ignores PYTHONPATH)."""
    for entry in reversed(EXTRA_SYS_PATH or []):
        if entry and entry not in sys.path:
            sys.path.insert(0, entry)


def scene_data_sections(bpy, spell):
    """The scene's portable records as manifest sections (``shots``,
    ``records``), or ``{}``.

    Neither carrier has a place for a shot, an emissive group's membership or
    any other tool record, so they cross as data and ``mtk.BlenderSceneImport``
    lands them 1:1. blendertk writes them (``DataNodes.transfer_sections`` over
    ``pythontk.RecordTransfer``), names spelled by *spell* as the carrier will
    write them -- an optional toolkit import, guarded like this script's
    pythontk ones and the mayapy twins' mayatk pre-passes:
    without blendertk nothing is carried, and a printed line says so.
    """
    _extend_sys_path()
    try:
        from blendertk.node_utils.data_nodes import DataNodes
    except Exception as error:  # noqa: BLE001 -- degrade, never fail the conversion
        print("scene data: blendertk unavailable ({}); not carried.".format(error))
        return {}
    try:
        # A scene baked before the lightmap folder moved off the markers still
        # carries it ON them (2026-09-23): lift it into the private record
        # first -- the markers ride this conversion's carrier, and the record is
        # what crosses (shipped absolute from this scene's own project). The
        # scene is this conversion's throwaway copy, so the lift is never saved.
        from blendertk.light_utils.lightmap_baker.lightmap_records import (
            LightmapRecords,
        )

        LightmapRecords.migrate_folder_hints()
    except Exception:  # noqa: BLE001 -- degrade: the maps are still searched for
        print("scene data: legacy lightmap folders not lifted:")
        traceback.print_exc()
    try:
        return DataNodes.transfer_sections(spell=spell) or {}
    except Exception:  # noqa: BLE001
        print("scene data: could not read the scene's records; not carried:")
        traceback.print_exc()
        return {}


def lights_section(**route):
    """The scene's lights as statements (the sidecar's ``lights``), or ``None``.

    Each carrier writes a light in its exporter's own conversion, which Maya's
    importer reads back off by a factor; blendertk states each light once
    (``LightStatements.entries``), keyed to its path as the carrier writes it.
    *route* says how: the FBX route keys the object names ``sanitize_names``
    made and sends each light's aim and roll in Blender's world axes, since
    Maya's importer reconciles a light's axis (``aim=True``); the USD route
    keys the prim path ``export_usd`` writes (``path=``), and the USD keeps the
    rotation. Read before the export, which clears the hide flags a hidden
    light's entry states. An optional toolkit import like
    ``scene_data_sections``': without blendertk no light is stated, and a
    printed line says so.
    """
    _extend_sys_path()
    try:
        from blendertk.light_utils.light_statements import LightStatements
    except Exception as error:  # noqa: BLE001 -- degrade, never fail the conversion
        print("lights: blendertk unavailable ({}); not stated.".format(error))
        return None
    try:
        entries, notices = LightStatements.entries(**route)
    except Exception:  # noqa: BLE001
        print("lights: could not state the scene's lights; not carried:")
        traceback.print_exc()
        return None
    for notice in notices:
        print("lights: " + notice)
    return entries or None


def _transfer_rig(bpy, frames):
    """Rig mode (schema 15.2): extract the RigGraph, plan it against the
    CONSUMER's capability (``RIG_CAPABILITY``, sent into this template) and
    sample the built records' targets so the consumer can verify what it builds.
    Returns the manifest's ``rig`` section, or ``{}`` when blendertk is
    unavailable -- printed, never silent. No source-side bake: both Blender
    exporters sample the EVALUATED scene, so what the plan leaves to the bake
    already arrives as keys. Kept dependency-free and IDENTICAL between the FBX
    and USD templates (guarded)."""
    import json

    if not RIG_CAPABILITY:
        print("rig: no consumer capability was sent; nothing to plan against.")
        return {}
    _extend_sys_path()
    try:
        from blendertk.rig_utils.rig_graph_extract import RigGraphExtractor
        from pythontk import RigCapability, RigGraph, RigPlanner
    except Exception as error:
        print(
            "rig: blendertk unavailable ({}); rig logic is not carried.".format(error)
        )
        return {}
    try:
        data = RigGraphExtractor().extract()
        graph = RigGraph.from_dict(data)
        plan = RigPlanner.plan(
            graph, RigCapability.from_dict(json.loads(RIG_CAPABILITY))
        )
    except Exception:
        print("rig: extraction or planning failed; rig logic is not carried.")
        traceback.print_exc()
        return {}
    coverage = graph.coverage()
    print(
        "rig: {} record(s); {} to build, {} node(s) to bake, {} unaccounted driver(s).".format(
            len(data["records"]),
            len(plan.build),
            len(plan.bake),
            coverage["unaccounted"],
        )
    )
    verify_frames = sorted(
        {
            f
            for rid in plan.build
            for f in (plan.verify.get(rid, {}).get("frames") or [])
        }
    )
    if not verify_frames:
        verify_frames = (
            [frames[0], frames[-1]] if frames else [bpy.context.scene.frame_current]
        )
    targets = sorted({i for rid in plan.build for i in graph.record(rid).target_ids()})
    path_of = {n["id"]: n.get("path") for n in data["nodes"]}
    scene = bpy.context.scene
    current = scene.frame_current
    samples = {}
    # A hidden object is not evaluated (its matrix freezes), and rig internals
    # are routinely hidden: sample inside the reveal-and-mute-hide-keys scope.
    sampled = [_world_object(bpy, path_of.get(i))[0] for i in targets]
    try:
        from blendertk.anim_utils._anim_utils import AnimUtils

        with AnimUtils.evaluable_override([o for o in sampled if o is not None]):
            for frame in verify_frames:
                scene.frame_set(int(round(frame)))
                for node_id in targets:
                    point = _world_point(bpy, path_of.get(node_id))
                    if point is not None:
                        samples.setdefault(node_id, {})[str(frame)] = point
    finally:
        scene.frame_set(current)
    return {
        "graph": data,
        "plan": plan.to_dict(),
        "coverage": coverage,
        "verify_samples": samples,
    }


def _world_object(bpy, path):
    """``(object, bone name)`` for the extractor's node *path* -- an object
    name, or ``armature:bone`` -- or ``(None, "")`` when it is gone."""
    if not path:
        return None, ""
    obj = bpy.data.objects.get(path)
    if obj is not None:
        return obj, ""
    name, _sep, bone = path.rpartition(":")
    return bpy.data.objects.get(name), bone


def _world_point(bpy, path):
    """World position of the extractor's node *path* (an object's origin, or a
    pose bone's head), or ``None`` when it is gone."""
    obj, bone = _world_object(bpy, path)
    if obj is None:
        return None
    matrix = obj.matrix_world
    if bone:
        pose_bone = obj.pose.bones.get(bone) if obj.pose else None
        if pose_bone is None:
            return None
        matrix = matrix @ pose_bone.matrix
    return [float(v) for v in matrix.translation]


def _progress(done, total, text):
    """A ``pythontk.ProgressRelay`` marker line, flushed so the parent's footer sees it
    while the conversion runs. Spelled out: the marker protocol needs no import."""
    print("::progress:: {}/{} {}".format(done, total, text), flush=True)


def _exit(code):
    """Leave with an honest status. ``pythontk.ProcessExit`` when importable (it skips
    DLL detach, where a DCC's teardown can fault and file a crash report), else
    ``os._exit`` -- which still beats Blender's exit-0-after-a-script-error default."""
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        from pythontk.core_utils.process_exit import ProcessExit
    except Exception:  # noqa: BLE001 -- the exit must never raise
        os._exit(code)
    ProcessExit.hard_exit(code)


def _withhold(artifact):
    """Remove *artifact* and its sidecar after a failed run: whatever it left
    behind must never pass as the conversion.

    Success is judged by the artifact, and an exporter can fail AFTER opening its
    file -- Maya's USD exporter writes a layer before it refuses a scene
    (measured: a root-level joint), so the partial payload passed, the non-zero exit was
    tolerated as a teardown crash, and the caller reported a missing sidecar in
    place of the exporter's own message. A payload whose sidecar failed is as
    wrong: it imports without what the sidecar rebuilds."""
    for path in (artifact, artifact + ".manifest.json"):
        try:
            os.remove(path)
        except OSError:
            pass
