# The material readers the Blender-side conversion scripts share (Blender -> Maya pull).
#
# Not a script of its own: ``BlenderSceneImport.render_script`` places this text in
# each conversion template where the template names it, so the FBX and the USD
# scripts hold one text. It uses what the script it is placed in defines (``os``,
# ``_extend_sys_path``).
#
# A material is read by the one walk every reader shares (``pythontk.MaterialWalk``,
# the walk blendertk's ``MatManifest.reading`` runs): this text only LISTS a
# material's nodes and links in Blender's own API, with nothing read into them, and
# hands the listing to the walk. It never loads blendertk's reader -- the target's
# Blender may hold another version of it, or none -- and the listing is held to
# blendertk's by the corpus both are run over (``m3trik/tests/material_corpus``).
import glob

# Tiled-image filename tokens -> the glob that finds their tiles on disk.
# ``<UDIM>`` is Blender's standard (1001-style); ``<UVTILE>`` the u1_v1 style.
_TILE_TOKENS = (("<UDIM>", "[0-9]" * 4), ("<UVTILE>", "u*_v*"))


def _file_on_disk(path):
    """*path* as a file that is on disk, or None.

    UDIM/UVTILE sets resolve to their lowest-numbered existing tile: neither FBX
    nor the manifest's per-file classification has a tiling concept, so one real
    tile (logged as flattened) beats an unresolvable ``<UDIM>`` token that would
    otherwise surface as a misleading "packed or needs relinking" warning.
    """
    if not path:
        return None
    path = os.path.abspath(path)
    for token, pattern in _TILE_TOKENS:
        if token in path:
            # glob.escape the literal parts only -- the path itself may hold
            # glob-special chars ([ ] * ?); the token survives escaping intact.
            tiles = sorted(glob.glob(glob.escape(path).replace(token, pattern)))
            if tiles:
                print("tiled image flattened to its first tile: " + tiles[0])
                return tiles[0]
            return None
    return path if os.path.isfile(path) else None


def _image_path(bpy, image):
    """*image*'s own path, absolute (a tile set's keeps its token), or None."""
    if image is None:
        return None
    try:
        path = bpy.path.abspath(image.filepath, library=image.library)
    except Exception:
        return None
    return os.path.abspath(path) if path else None


def _resolved_image_file(bpy, image):
    """Absolute on-disk path of *image*, or None (missing / generated; an image
    stored in the file is written out before this runs, ``_unpack_images``)."""
    return _file_on_disk(_image_path(bpy, image))


def _maya_openable(path):
    """*path* in a form Maya can open, or *path* itself.

    Maya reads file paths through the SYSTEM ANSI code page: an image in a
    project folder it cannot hold (Cyrillic on cp1252) became a file node
    reading "proj ???/..." with outSize 0. pythontk's
    ``AppLauncher.ansi_safe_path`` swaps such folders for their 8.3 names; where
    pythontk is not importable the path passes unchanged.
    """
    if not path:
        return path
    _extend_sys_path()
    try:
        from pythontk.core_utils.app_launcher import AppLauncher
    except Exception:  # noqa: BLE001 -- degrade, never fail the conversion
        return path
    return AppLauncher.ansi_safe_path(path)


def _node_tree(mat):
    """The node tree *mat* renders through, or None.

    Dependency-free copy of blendertk's ``MatUtils.get_node_tree`` read.
    ``use_nodes`` is deprecated on Blender 5.x (pinned True; reading it warns)
    and gone in 6.0 (reading raises): where the RNA no longer declares it live
    the tree is always used, and on 4.x a tree with nodes off renders nothing.
    """
    if mat is None:
        return None
    tree = getattr(mat, "node_tree", None)
    rna = getattr(mat, "bl_rna", None)
    prop = rna.properties.get("use_nodes") if rna is not None else None
    if prop is None or getattr(prop, "is_deprecated", False):
        return tree
    return tree if tree is not None and mat.use_nodes else None


def _material_files(bpy, mat):
    """(files, image_node_count) -- every image-texture file feeding *mat*.

    Free-form walk of the whole node tree (node groups included), matching the
    Maya-side history walk: the manifest carries EVERYTHING; classification into
    map types happens Maya-side via the shared filename taxonomy.
    """
    files = []
    node_count = 0

    def walk(tree, seen):
        nonlocal node_count
        if tree is None or tree in seen:
            return
        seen.add(tree)
        for node in tree.nodes:
            if node.bl_idname == "ShaderNodeTexImage":
                if node.image is not None:
                    node_count += 1
                path = _maya_openable(_resolved_image_file(bpy, node.image))
                if path and path not in files:
                    files.append(path)
            elif node.bl_idname == "ShaderNodeGroup":
                walk(node.node_tree, seen)

    walk(_node_tree(mat), set())
    return files, node_count


# Blender's node types in the walk's terms (``pythontk.MaterialWalk.graph``): what
# each is, and its sockets' identifiers by the walk's names. A copy of blendertk's
# ``MatManifest.NODE_TABLE``, held equal under test (the corpus run).
_NODE_TABLE = {
    "ShaderNodeTexImage": {
        "kind": "image",
        "outputs": {"Color": "rgb", "Alpha": "a"},
        # Read as data, not as color: what tells an occlusion multiplied into
        # Base Color from the color image beside it.
        "data": {"by": "colorspace", "when": {"Non-Color": True}},
    },
    "ShaderNodeSeparateColor": {
        "kind": {"by": "mode", "when": {"RGB": "separate"}},
        "inputs": {"Color": "in"},
        "outputs": {"Red": "r", "Green": "g", "Blue": "b"},
    },
    "ShaderNodeSeparateRGB": {
        "kind": "separate",
        "inputs": {"Image": "in"},
        "outputs": {"R": "r", "G": "g", "B": "b"},
    },
    "ShaderNodeSeparateXYZ": {
        "kind": "separate",
        "inputs": {"Vector": "in"},
        "outputs": {"X": "r", "Y": "g", "Z": "b"},
    },
    "ShaderNodeInvert": {
        "kind": {"by": "Fac", "when": {"1.0": "invert"}},
        "inputs": {"Color": "in"},
        "outputs": {"Color": "out"},
    },
    "ShaderNodeNormalMap": {
        "kind": "normal_map",
        "inputs": {"Color": "in"},
        "outputs": {"Normal": "out"},
    },
    "ShaderNodeBump": {
        "kind": "bump",
        "inputs": {"Height": "in", "Normal": "normal"},
        "outputs": {"Normal": "out"},
    },
    "ShaderNodeMix": {
        "kind": {"by": "blend_type", "when": {"MIX": "mix", "MULTIPLY": "multiply"}},
        "inputs": {
            "Factor_Float": "factor",
            "Factor_Vector": "factor",
            "A_Float": "a",
            "B_Float": "b",
            "A_Vector": "a",
            "B_Vector": "b",
            "A_Color": "a",
            "B_Color": "b",
        },
        "outputs": {"Result_Float": "out", "Result_Vector": "out", "Result_Color": "out"},
        # What its color inputs hold: the color under an occlusion multiplied
        # into Base Color is the base color's value.
        "values": {"A_Color": "a", "B_Color": "b"},
    },
    "ShaderNodeMixRGB": {
        "kind": {"by": "blend_type", "when": {"MIX": "mix", "MULTIPLY": "multiply"}},
        "inputs": {"Fac": "factor", "Color1": "a", "Color2": "b"},
        "outputs": {"Color": "out"},
        "values": {"Color1": "a", "Color2": "b"},
    },
    "ShaderNodeMath": {
        "kind": {"by": "operation", "when": {"MULTIPLY": "mix", "GREATER_THAN": "mix"}},
        "inputs": {"Value": "a", "Value_001": "b"},
        "outputs": {"Value": "out"},
    },
    "NodeReroute": {"kind": "pass", "inputs": {"Input": "in"}, "outputs": {"Output": "out"}},
    "ShaderNodeGamma": {"kind": "pass", "inputs": {"Color": "in"}, "outputs": {"Color": "out"}},
    "ShaderNodeBrightContrast": {"kind": "pass", "inputs": {"Color": "in"}, "outputs": {"Color": "out"}},
    "ShaderNodeHueSaturation": {"kind": "pass", "inputs": {"Color": "in"}, "outputs": {"Color": "out"}},
    "ShaderNodeRGBCurve": {"kind": "pass", "inputs": {"Color": "in"}, "outputs": {"Color": "out"}},
    "ShaderNodeValToRGB": {
        "kind": "pass",
        "inputs": {"Fac": "in"},
        "outputs": {"Color": "out", "Alpha": "out"},
    },
    "ShaderNodeClamp": {"kind": "pass", "inputs": {"Value": "in"}, "outputs": {"Result": "out"}},
    "ShaderNodeMapRange": {"kind": "pass", "inputs": {"Value": "in"}, "outputs": {"Result": "out"}},
    "NodeGroupInput": {"kind": "group_input"},
    "NodeGroupOutput": {"kind": "group_output"},
    "ShaderNodeBsdfPrincipled": {
        "kind": "shader",
        "inputs": {
            "Base Color": "baseColor",
            "Emission Color": "emission",
            "Emission": "emission",
            "Roughness": "roughness",
            "Metallic": "metallic",
            "Alpha": "opacity",
            "Normal": "normal",
            "Specular IOR Level": "specularWeight",
            "Specular": "specularWeight",
            "Diffuse Roughness": "diffuseRoughness",
            "Specular Tint": "specular",
            "Anisotropic": "anisotropy",
            "Transmission Weight": "transmission",
            "Subsurface Weight": "subsurface",
            "Subsurface Scale": "subsurfaceRadius",
            "Coat Weight": "coat",
            "Coat Tint": "coatColor",
            "Coat Roughness": "coatRoughness",
            "Coat Normal": "coatNormal",
            "Sheen Weight": "sheen",
            "Sheen Tint": "sheenColor",
            "Sheen Roughness": "sheenRoughness",
        },
        # The sockets that hold the values a reading states beside its maps
        # (its ``props``), by each value's name; the specular level is half of
        # OpenPBR's weight.
        "values": {
            "Base Color": "base_color",
            "Metallic": "metallic",
            "Roughness": "roughness",
            "Emission Color": "emission_color",
            "Emission": "emission_color",
            "Alpha": "opacity",
            "Transmission Weight": "transmission",
            "Specular IOR Level": {"name": "specular_weight", "scale": 2.0},
            "Specular": {"name": "specular_weight", "scale": 2.0},
            "Specular Tint": "specular_color",
            "Coat Weight": "coat_weight",
            "Coat Tint": "coat_color",
            "Coat Roughness": "coat_roughness",
            "Emission Strength": "emission_weight",
            "IOR": "specular_ior",
            "Coat IOR": "coat_ior",
        },
    },
}

# How deep a group in a group is listed (blendertk's capture stops there too).
_GROUP_DEPTH = 6


def _material_document(bpy, tree, depth=0):
    """*tree* listed as the walk's capture form (a ``pythontk.MaterialGraph``
    document that kept its files): each node by its name and type, with the
    choices it holds (its enum settings) and what its unlinked inputs hold (a
    number, or a color's or a vector's numbers), an image by its own path, its
    tiles and the color space it is read in, a group by its own tree; each link
    by the identifiers of the sockets it joins.

    A plain listing: what a node IS, and which of its sockets is which, is the
    table's (``_NODE_TABLE``) and the walk's to say.
    """
    nodes = []
    for node in tree.nodes:
        entry = {"id": node.name, "type": node.bl_idname}
        settings = {}
        for prop in getattr(getattr(node, "bl_rna", None), "properties", ()):
            if prop.type == "ENUM" and not prop.is_enum_flag:
                try:
                    settings[prop.identifier] = getattr(node, prop.identifier)
                except Exception:  # noqa: BLE001 -- a setting this Blender cannot read here
                    pass
        if settings:
            entry["settings"] = settings
        values = {}
        for socket in node.inputs:
            if socket.is_linked or not getattr(socket, "enabled", True):
                continue
            held = getattr(socket, "default_value", None)
            if isinstance(held, (int, float)):
                values[socket.identifier] = held
            elif held is not None and not isinstance(held, str):
                try:  # a color's or a vector's numbers
                    values[socket.identifier] = [float(part) for part in held]
                except (TypeError, ValueError):
                    pass
        if values:
            entry["values"] = values
        image = getattr(node, "image", None)
        if node.bl_idname == "ShaderNodeTexImage" and image is not None:
            listed = {}
            path = _image_path(bpy, image)
            if path:
                listed["file"] = path
            if getattr(image, "source", "") == "TILED":
                listed["tiles"] = [tile.number for tile in image.tiles]
            listed["colorspace"] = image.colorspace_settings.name
            entry["image"] = listed
        inner = getattr(node, "node_tree", None)
        if inner is not None and depth < _GROUP_DEPTH:
            entry["tree"] = _material_document(bpy, inner, depth + 1)
        nodes.append(entry)
    links = [
        {
            "source": link.from_node.name,
            "output": link.from_socket.identifier,
            "target": link.to_node.name,
            "input": link.to_socket.identifier,
        }
        for link in tree.links
    ]
    return {"nodes": nodes, "links": links}


def _material_reading(bpy, mat):
    """*mat* as a ``pythontk.MaterialReading``'s mapping: each image by the
    channel of its Principled BSDF it drives and how it reaches it, what no one
    image drives, and the values the shader holds beside them (its ``props``).
    None where it renders through no tree, or pythontk -- the
    parent's own, on ``EXTRA_SYS_PATH`` -- cannot be imported (printed)."""
    tree = _node_tree(mat)
    if tree is None:
        return None
    _extend_sys_path()
    try:
        from pythontk import MaterialWalk
    except Exception as error:  # noqa: BLE001 -- degrade, never fail the conversion
        print("materials: pythontk unavailable ({}); no channel is stated.".format(error))
        return None
    shader = next(
        (n.name for n in tree.nodes if n.bl_idname == "ShaderNodeBsdfPrincipled"), None
    )
    if shader is None:
        return MaterialWalk.read({"nodes": [], "links": []}, name=mat.name)
    graph = MaterialWalk.graph(_material_document(bpy, tree), _NODE_TABLE, shader=shader)
    return MaterialWalk.read(graph, name=mat.name)


def _material_entry(bpy, mat, files, objects, images=None):
    """*mat*'s manifest entry: its reading and what binds it
    (``pythontk.MaterialReading.entry``; *images*, its count of image nodes,
    is that method's: images the entry states none of are said there).

    Each map is stated by the channel it drives and how it reaches it (the
    output read, an inversion), its file spelled as ``_material_files`` spells
    one (on disk, a tile set by its first tile, in a form Maya opens); a map
    whose image is not on disk is left out, and said in ``unread``. ``files``
    are the images no map states: the Maya side places each by its name.

    Where the material cannot be read (pythontk is not importable) the entry is
    its files alone, all placed by name.
    """
    reading = _material_reading(bpy, mat)
    if not reading:
        return {
            "name": mat.name,
            "family": "pbr",
            "maps": [],
            "files": files,
            "objects": objects,
            "shader_type": "principled_bsdf",
        }
    from pythontk import MaterialReading

    return MaterialReading.entry(
        reading,
        files=files,
        spell=lambda path: _maya_openable(_file_on_disk(path)),
        objects=objects,
        shader_type="principled_bsdf",
        images=images,
    )


def collect_texture_manifest(bpy):
    """Manifest entries for every material on an exportable object that
    states something, plus the full list of scene-material names (returned as
    a pair).

    One entry per material (Blender shares material datablocks natively -- the
    Maya-side memoization problem cannot arise here); ``objects`` merges every
    user so the Maya side has an object-level fallback when the FBX importer
    renames materials. A material with no image is an entry of its values (its
    Principled BSDF's, ``props``: a carrier's own material model holds a color
    and little else); one with no image and no value to state is skipped, and
    the carrier's material stands. A material whose images are all off disk
    has an entry with no file that says so in ``unread`` (a stated map's by
    its channel, the rest in one line: ``MaterialReading.entry``), so the
    Maya side warns BY NAME.
    """
    entries = []
    by_material = {}
    # EVERY material name on an exportable object, textured or not. The Maya
    # side excludes these exact spellings from its rename-on-clash suffix
    # match: an untextured "Mat2" alongside textured "Mat" must never be
    # claimed as "Mat renamed to Mat2".
    scene_materials = []
    # The ACTIVE scene's objects only -- the FBX exporter exports exactly that
    # set, and bpy.data.objects would drag in other scenes / unlinked objects,
    # producing entries nothing Maya-side can ever match.
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            mat = slot.material
            if mat is None:
                continue
            if mat.name not in scene_materials:
                scene_materials.append(mat.name)
            if mat.name in by_material:
                entry = by_material[mat.name]
                if obj.name not in entry["objects"]:
                    entry["objects"].append(obj.name)
                continue
            files, image_nodes = _material_files(bpy, mat)
            entry = _material_entry(bpy, mat, files, [obj.name], images=image_nodes)
            if image_nodes == 0 and not entry.get("props"):
                continue  # nothing to state: the carrier's material stands
            by_material[mat.name] = entry
            entries.append(entry)
            print(
                "manifest: {} ({} texture file(s) resolved of {} image node(s), {} value(s))".format(
                    mat.name, len(files), image_nodes, len(entry.get("props") or ())
                )
            )
    return entries, scene_materials
