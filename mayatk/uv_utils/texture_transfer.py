# !/usr/bin/python
# coding=utf-8
"""Transfer a mesh's textures from one UV layout to another -- no rays, no bake.

Maya adapter over :class:`pythontk.UvTransfer`. The engine does the texel
remap; this module supplies what only the host knows -- the triangle
correspondence between the two layouts (one triangulation, face-vertex UVs on
both sides, so seams and concave faces are handled), which source material
each triangle reads from, the maps (or constants) those materials carry, and
where the results go.

Two forms, one code path:

* **mesh -> mesh** -- a source mesh and a target mesh of identical topology
  (the same model re-unwrapped / re-packed, a material consolidation). Pairing
  is by matching leaf name, else by order. A target COMBINED from several
  sources (Mesh > Combine, then re-unwrapped) reads them all: the sources join
  end to end in the order the combine left them (:meth:`pair_sources`).
* **UV set -> UV set** on ONE mesh (``source=None``, ``source_uv_set=...``).

Outputs are written per target LAYOUT -- the targets' faces grouped by
overlap (:meth:`pythontk.UvTransfer.layout_jobs`), whatever their UV sets are
called or the targets wear -- one image per channel, sampled from whichever
source material each triangle wears (a consolidation reads N source materials
into one atlas; a source that has no map for a channel contributes its
constant). Every map is the same resample. A normal map's XY also turn with
any island the target layout rotates or mirrors
(:meth:`pythontk.UvTransfer.transfer_normals`), read off the two layouts
alone: where a target stands or how it is shaped never enters it, and this is
never a normal-map BAKE -- re-deriving normals from geometry is a ray-cast
baker's job (the Marmoset bridge), a separate operation.

A committed LIGHTMAP is not a material map and travels on its own pass,
:meth:`LightmapRecords.transfer_lightmaps` (built on this module's pairing):
rebound to the same map when the target's lightmap layout is the source's,
resampled into the target's layout otherwise, and committed on the target
either way.

This is deliberately NOT part of the Marmoset bridge: that bridge is a
high->low ray-cast bake. The one thing they share is the diagnosis -- the
bridge warns when its source and target are coincident, because that job
belongs here.
"""

import os
from collections import Counter
from operator import itemgetter
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except Exception:  # pragma: no cover - registry / docs tooling without Maya
    cmds = om = None

import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.mat_utils.mat_manifest import MatManifest
from mayatk.mat_utils.shader_attribute_map import ShaderAttributeMap
from mayatk.mat_utils.shader_converter import ShaderConverter

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None


class _PairingHost(ptk.PureMeshPairingHost):
    """What :class:`pythontk.MeshPairing` asks of Maya's meshes (a
    :class:`pythontk.MeshPairingHost`); a mesh is its transform's name."""

    def topology(self, mesh) -> Tuple["np.ndarray", "np.ndarray", "np.ndarray"]:
        fn = _TextureTransferInternal._mesh_fn(mesh)
        counts, verts = fn.getVertices()
        return counts, verts, np.asarray(fn.getPoints(om.MSpace.kWorld))[:, :3]

    def face_count(self, mesh) -> int:
        return _TextureTransferInternal._mesh_fn(mesh).numPolygons

    def label(self, mesh) -> str:
        """Its leaf name, under as many parents as tell it from another."""
        return next(iter(cmds.ls(mesh) or []), CoreUtils.leaf_name(mesh))

    def pair_by_name(self, targets: Sequence[str], sources: Sequence[str]) -> Dict[str, str]:
        """Target -> source, by the longest matching TAIL of their DAG paths --
        the leaf name, then its parents -- so ``|tgt|chairA|seat_GEO`` pairs
        with ``|src|chairA|seat_GEO``, never ``|src|chairB|seat_GEO``. A
        best match two sources tie for (one leaf under parents that match
        nothing) and no shared leaf at all go by order."""

        def tail(node) -> List[str]:
            return [part for part in str(node).split("|") if part][::-1]

        def shared(a, b) -> int:
            n = 0
            for x, y in zip(tail(a), tail(b)):
                if x != y:
                    break
                n += 1
            return n

        pairs: Dict[str, str] = {}
        rest_t: List[str] = []
        used = set()
        for t in targets:
            scored = [(shared(t, s), s) for s in sources if s not in used]
            best = max((n for n, _s in scored), default=0)
            hits = [s for n, s in scored if n == best]
            if best and len(hits) == 1:
                pairs[t] = hits[0]
                used.add(hits[0])
            else:
                rest_t.append(t)
        rest_s = [s for s in sources if s not in used]
        if len(rest_t) != len(rest_s):
            raise ValueError(
                f"cannot pair {len(rest_t)} target(s) with {len(rest_s)} "
                "source(s): give them matching names or equal counts"
            )
        pairs.update(zip(rest_t, rest_s))
        return pairs

    def mesh(self, given) -> str:
        return str(given)

    def correspondence(self, target, source, **uv_sets) -> Dict[str, Any]:
        return TextureTransfer.correspondence(target, source, **uv_sets)

    def face_materials(self, mesh) -> Tuple[List[str], "np.ndarray"]:
        return TextureTransfer.face_materials(mesh)

    def source_spec(self, material) -> Dict[str, Any]:
        return TextureTransfer.source_spec(material)


class _TextureTransferInternal:
    """Host-side helpers: correspondence, material lookup, IO. A mesh given
    as several is read through ``_parts``, :class:`pythontk.MeshPairing`'s."""

    # ------------------------------------------------------------ meshes
    @staticmethod
    def _mesh_fn(obj) -> "om.MFnMesh":
        shape = NodeUtils.get_shape(obj, no_intermediate=True, full_path=True)
        if not shape:
            raise ValueError(f"{obj!r} has no mesh shape")
        sel = om.MSelectionList()
        sel.add(str(shape))
        return om.MFnMesh(sel.getDagPath(0))

    @staticmethod
    def _face_vertex_uv_ids(mesh: "om.MFnMesh", uv_set: str) -> "np.ndarray":
        """``uv id`` per face-vertex slot (``-1`` where the face has no UVs)."""
        vc, _ = mesh.getVertices()
        uc, uids = mesh.getAssignedUVs(uv_set)
        vc = np.asarray(vc, dtype=np.int64)
        uc = np.asarray(uc, dtype=np.int64)
        total = int(vc.sum())
        out = np.full(total, -1, dtype=np.int64)
        mapped = uc == vc  # a face carries all of its UVs or none
        if not mapped.any():
            return out
        slot_mask = np.repeat(mapped, vc)
        out[slot_mask] = np.asarray(uids, dtype=np.int64)
        return out

    @classmethod
    def auto_source_uv_set(cls, obj) -> str:
        """The UV set *obj*'s materials actually sample their textures through.

        Maya binds a file texture to a UV set per mesh via ``uvLink``; that
        binding is the ground truth for "which layout were these maps painted
        for", so Auto reads it. Falls back to the mesh's current UV set.
        """
        mesh = cls._mesh_fn(obj)
        shape = NodeUtils.get_shape(obj, no_intermediate=True, full_path=True)
        candidates = list(mesh.getUVSetNames())
        if not candidates:
            raise ValueError(f"{CoreUtils.leaf_name(obj)} has no UV sets")
        owners = set(cmds.ls(shape, long=True) or [])
        linked: List[str] = []
        for sg in set(cmds.listConnections(shape, type="shadingEngine") or []):
            mat = cls._surface_shader(sg)
            if not mat:
                continue
            for node in cmds.ls(cmds.listHistory(mat) or [], type="file") or []:
                try:
                    for plug in cmds.uvLink(query=True, texture=node) or []:
                        owner = plug.split(".uvSet[")[0]
                        if (cmds.ls(owner, long=True) or [None])[0] not in owners:
                            continue
                        name = cmds.getAttr(plug)
                        if name in candidates and name not in linked:
                            linked.append(name)
                except Exception:  # noqa: BLE001 -- uvLink is best-effort
                    continue
        return linked[0] if linked else mesh.currentUVSetName()

    @classmethod
    def correspondence(
        cls,
        target,
        source=None,
        *,
        source_uv_set: Optional[str] = None,
        target_uv_set: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Per-triangle ``(src_uv, dst_uv, face)`` for *target* vs *source*.

        Triangulates the TARGET once (``MFnMesh.getTriangleOffsets`` -- Maya's
        own triangulation, indexed by face-vertex slot, so it is purely
        topological) and reads both layouts through it: seams are honored
        because UVs are read per face-vertex, and the same triangulation is
        applied to both meshes so the two arrays correspond row for row.

        *source* may be a tuple of meshes the target was combined from, in
        combine order (:meth:`pair_sources`): their face-vertex slots join end
        to end exactly as the target's do, each read through its own UV set.

        Returns:
            ``{"src_tris": (N,3,2), "dst_tris": (N,3,2), "faces": (N,),
            "dropped": int, "target_uv_set": str}`` -- *dropped* counts
            triangles whose face has no UVs in one of the two sets.
        """
        tgt = cls._mesh_fn(target)
        srcs = (
            [cls._mesh_fn(p) for p in cls._parts(source)]
            if source is not None
            else [tgt]
        )
        if source is not None:
            src_sets = [source_uv_set or s.currentUVSetName() for s in srcs]
            dst_set = target_uv_set or tgt.currentUVSetName()
        else:
            # Same mesh: the SOURCE is whichever set the textures are bound to
            # (that is what "where the maps were painted" means), and the
            # target, when unnamed, is the other set.
            src_set = source_uv_set or cls.auto_source_uv_set(target)
            dst_set = target_uv_set or next(
                (n for n in tgt.getUVSetNames() if n != src_set), src_set
            )
            src_sets = [src_set]
            if src_set == dst_set:
                raise ValueError(
                    "UV set -> UV set transfer needs two different sets "
                    f"(both are {dst_set!r})"
                )
        for src, src_set in zip(srcs, src_sets):
            if src_set not in src.getUVSetNames():
                raise ValueError(f"source has no UV set {src_set!r}")
        if dst_set not in tgt.getUVSetNames():
            raise ValueError(f"target has no UV set {dst_set!r}")

        tc, tfv = tgt.getTriangleOffsets()
        tc = np.asarray(tc, dtype=np.int64)
        tri_fv = np.asarray(tfv, dtype=np.int64).reshape(-1, 3)
        tri_face = np.repeat(np.arange(len(tc), dtype=np.int64), tc)

        dst_slot = cls._face_vertex_uv_ids(tgt, dst_set)
        # Each part's slots and UVs joined end to end; a part's uv ids are
        # offset by the UVs before it (-1, "no UVs", stays -1).
        src_slot, s_uv = [], []
        for src, src_set in zip(srcs, src_sets):
            slot = cls._face_vertex_uv_ids(src, src_set)
            n_prev = sum(map(len, s_uv))
            src_slot.append(np.where(slot >= 0, slot + n_prev, -1))
            su, sv = src.getUVs(src_set)
            s_uv.append(np.stack([np.asarray(su, float), np.asarray(sv, float)], 1))
        src_slot, s_uv = np.concatenate(src_slot), np.concatenate(s_uv)
        if len(src_slot) != len(dst_slot):
            raise ValueError("source and target face-vertex counts differ")
        d_ids = dst_slot[tri_fv]
        s_ids = src_slot[tri_fv]
        ok = (d_ids >= 0).all(axis=1) & (s_ids >= 0).all(axis=1)

        du, dv = tgt.getUVs(dst_set)
        d_uv = np.stack([np.asarray(du, float), np.asarray(dv, float)], axis=1)
        return {
            "src_tris": s_uv[s_ids[ok]],
            "dst_tris": d_uv[d_ids[ok]],
            "faces": tri_face[ok],
            "dropped": int((~ok).sum()),
            "target_uv_set": dst_set,
        }

    # --------------------------------------------------------- materials
    @staticmethod
    def _surface_shader(sg: str) -> Optional[str]:
        con = cmds.listConnections(
            f"{sg}.surfaceShader", source=True, destination=False
        )
        return con[0] if con else None

    @classmethod
    def face_materials(cls, obj) -> Tuple[List[str], "np.ndarray"]:
        """``(materials, per-face index into materials)`` for *obj*.

        *obj* may be a tuple of parts (see :meth:`_parts`): their faces join
        end to end, and a material two parts share is listed once.
        """
        mats: List[str] = []
        per_face = []
        for part in cls._parts(obj):
            part_face = np.full(cls._mesh_fn(part).numPolygons, -1, dtype=np.int64)
            for sg, faces in MatUtils.get_shading_assignments(part).items():
                mat = cls._surface_shader(sg)
                if not mat:
                    continue
                if mat not in mats:
                    mats.append(mat)
                idx = mats.index(mat)
                if faces is None:
                    part_face[:] = idx
                else:
                    part_face[np.asarray(faces, dtype=np.int64)] = idx
            per_face.append(part_face)
        return mats, np.concatenate(per_face)

    @staticmethod
    def material_maps(material: str) -> Dict[str, str]:
        """``{channel: absolute texture path}`` for the material's mapped slots."""
        return dict(MatManifest._process_material(material))

    @classmethod
    def source_spec(cls, material: str) -> Dict[str, Any]:
        """What a transfer reads of *material*, as plain data: its ``name``,
        its ``maps``, the ``constants`` of its unmapped channels, the
        ``scales`` of maps written on another scale than their output is read
        on (a weight-unit specular map, written out as a level), and ``wrap``,
        how its picture goes on past its edge along U and V
        (:attr:`pythontk.UvTransfer.WRAPS`)."""
        specs = {"constants": cls.material_constant, "scales": ShaderAttributeMap.texture_scale}
        read = {
            key: {
                channel: value
                for channel in ptk.UvTransfer.CHANNEL_TOKENS
                for value in [of(material, channel)]
                if value is not None
            }
            for key, of in specs.items()
        }
        return {
            "name": material,
            "maps": cls.material_maps(material),
            **read,
            "wrap": cls._wrap(material),
        }

    @staticmethod
    def _wrap(material: str) -> Tuple[str, str]:
        """How *material*'s picture goes on past its edge along U and V: as the
        file node of its base color says, or of the first channel it has."""
        nodes = MatManifest._channel_file_nodes(material)
        node = nodes.get("baseColor") or next(iter(nodes.values()), None)

        def along(axis: str) -> str:
            if node and not cmds.getAttr(f"{node}.wrap{axis}"):
                return "clamp"
            return "mirror" if node and cmds.getAttr(f"{node}.mirror{axis}") else "repeat"

        return along("U"), along("V")

    @staticmethod
    def _is_surface_shader(node: str) -> bool:
        """Whether *node* is a surface shader, by classification."""
        return any(
            t.startswith("shader/surface")
            for t in NodeUtils.get_classification_tokens(cmds.nodeType(node))
        )

    @classmethod
    def _shaders_named(cls, name: str) -> List[str]:
        """Surface shaders called *name*, by classification.

        Not ``ls(materials=True)``: that lists only what is registered in
        ``defaultShaderList1``, and a production scene carried transfer
        results that were not -- each re-run then stacked ``<name>1``.
        """
        return [n for n in cmds.ls(name) or [] if cls._is_surface_shader(n)]

    @staticmethod
    def _path_key(path: str) -> str:
        """*path* as the filesystem compares it."""
        return os.path.normcase(os.path.abspath(path))

    @classmethod
    def _file_nodes(cls, paths) -> Dict[str, List[str]]:
        """``{path: the file nodes that read it}`` for *paths*. A node is resolved
        only when its file NAME is one's: the scene's other textures cost one
        ``getAttr`` each."""
        wanted = {cls._path_key(p): p for p in paths}
        names = {os.path.basename(k) for k in wanted}
        found: Dict[str, List[str]] = {}
        for node in cmds.ls(type="file") or []:
            raw = cmds.getAttr(f"{node}.fileTextureName") or ""
            if os.path.normcase(os.path.basename(raw)) not in names:
                continue
            resolved = MatUtils._paths_from_file_nodes([node], absolute=True)
            path = wanted.get(cls._path_key(resolved[0])) if resolved else None
            if path is not None:
                found.setdefault(path, []).append(node)
        return found

    @classmethod
    def _file_readers(cls, paths) -> Dict[str, set]:
        """``{path: surface shaders a file node reading it feeds}`` for *paths*
        (an in-place run's candidates, :meth:`_plan_in_place`)."""
        return {
            path: {
                n
                for n in cmds.listHistory(nodes, future=True, pruneDagObjects=True) or []
                if cls._is_surface_shader(n)
            }
            for path, nodes in cls._file_nodes(paths).items()
        }

    @classmethod
    def _wearers(cls, material: str) -> set:
        """Long paths of the transforms *material* is assigned to."""
        return {
            node
            for sg in cmds.listConnections(material, type="shadingEngine") or []
            for node in cls._members(sg)
        }

    @staticmethod
    def _transforms(nodes) -> set:
        """Long paths of the transforms *nodes* name -- transforms, shapes, or
        components of either, however the caller spelled them."""
        out = set()
        for name in {str(member).split(".")[0] for member in nodes}:
            for node in cmds.ls(name, long=True) or []:
                if cmds.nodeType(node) != "transform":
                    node = (
                        cmds.listRelatives(node, parent=True, fullPath=True) or [node]
                    )[0]
                out.add(node)
        return out

    @classmethod
    def _members(cls, sg: str) -> set:
        """Long paths of the transforms with faces in shading group *sg* (a sewn
        shell can leave its UV points there, which show nothing)."""
        held = cmds.sets(sg, query=True) or []
        return cls._transforms([member for member in held if ".map[" not in member])

    @classmethod
    def _owners(cls, jobs: Dict[str, Dict[str, Any]]) -> set:
        """Long paths of the run's targets (its jobs' ``members`` and ``owners``)
        and every instance of their shapes: an instance shares a target's UVs, so it
        IS the target, never a bystander whose look the run would change."""
        members = [m for job in jobs.values() for m in job.get("members") or []]
        targets = cls._transforms(
            [obj for obj, _mat in members]
            + [obj for job in jobs.values() for obj in job.get("owners") or []]
        )
        shapes = (
            cmds.listRelatives(
                list(targets), shapes=True, noIntermediate=True, fullPath=True
            )
            if targets
            else []
        )
        parents = (
            cmds.listRelatives(shapes, allParents=True, fullPath=True) if shapes else []
        )
        return targets | set(cmds.ls(parents or [], long=True) or [])

    @staticmethod
    def _placed_maps(materials: Sequence[str]) -> List[str]:
        """The maps *materials* read through a non-identity placement (tiling,
        offset, rotation, ...): rewritten for the new layout, it would move
        with them -- never rewritten in place."""
        return [
            path
            for mat in materials
            for node in MatManifest._channel_file_nodes(mat).values()
            if not MatUtils._placement_is_identity(node)
            for path in MatUtils._paths_from_file_nodes([node], absolute=True)
        ]

    @staticmethod
    def _uv_set_plug(obj, uv_set: str) -> Optional[str]:
        """``<shape>.uvSet[i].uvSetName`` of *obj*'s set *uv_set*, or None."""
        shape = NodeUtils.get_shape(obj, no_intermediate=True, full_path=True)
        for i in cmds.getAttr(f"{shape}.uvSet", multiIndices=True) or []:
            plug = f"{shape}.uvSet[{i}].uvSetName"
            if cmds.getAttr(plug) == uv_set:
                return plug
        return None

    @classmethod
    def _bind_uv_sets(
        cls, material: str, channels, uv_sets: Optional[Dict[str, str]]
    ) -> None:
        """Sample *material*'s *channels* through the UV set their maps were
        written for, on each target (*uv_sets*, ``{target: set}``). A new file
        texture binds to a mesh's FIRST set whatever is current (measured), so
        a ``map1`` -> ``map2`` result sampled its new maps through ``map1``.
        Channels the run did not write keep the set they read."""
        nodes = {
            node
            for channel, node in MatManifest._channel_file_nodes(material).items()
            if channel in channels
        }
        for target, uv_set in (uv_sets or {}).items():
            plug = cls._uv_set_plug(target, uv_set)
            for node in sorted(nodes) if plug else ():
                cmds.uvLink(make=True, uvSet=plug, texture=node)

    # --------------------------------------------------------- ownership
    #: String attribute naming the output a result material IS -- what finds
    #: it again however it is called now: beside a mesh or group of the
    #: output's name Maya calls it ``<name>1``, and a user may rename it.
    OUTPUT_STAMP = "transferOutput"
    #: String attribute naming the layout a result material shows, where its run gave
    #: one (a job's ``number``): what a texture combine knows its material by.
    LAYOUT_STAMP = "transferLayout"

    @classmethod
    def _stamp(cls, material: str) -> Optional[str]:
        """The output *material* is stamped as, or None."""
        plug = f"{material}.{cls.OUTPUT_STAMP}"
        return cmds.getAttr(plug) if cmds.objExists(plug) else None

    @classmethod
    def _set_stamp(cls, material: str, name: Optional[str], number: str = "") -> None:
        """Stamp *material* as output *name* (:attr:`OUTPUT_STAMP`; ``None`` leaves
        what it says) of the layout *number* (:attr:`LAYOUT_STAMP`; a copy of one that
        shows a layout says so until it is told)."""
        for stamp, value in ((cls.OUTPUT_STAMP, name), (cls.LAYOUT_STAMP, number)):
            stated = cmds.attributeQuery(stamp, node=material, exists=True)
            if value is None or not (value or stated):
                continue
            if not stated:
                cmds.addAttr(material, longName=stamp, dataType="string")
            cmds.setAttr(f"{material}.{stamp}", value, type="string")

    @classmethod
    def _holders(cls, name: str, material_name: str) -> List[str]:
        """What holds output *name*: the surface shaders called
        *material_name* (the name its material takes), and every material
        stamped *name*, whatever it is called now. Stamps compare without case:
        the maps of ``Seat`` and ``seat`` are one file on Windows."""
        stamped = [
            node
            for node in cmds.ls(
                f"*.{cls.OUTPUT_STAMP}", objectsOnly=True, recursive=True
            )
            or []
            if (cls._stamp(node) or "").lower() == name.lower()
        ]
        return list(dict.fromkeys(cls._shaders_named(material_name) + stamped))

    @staticmethod
    def _delete_result(material: str) -> None:
        """Delete *material* with its shading groups."""
        for group in cmds.listConnections(material, type="shadingEngine") or []:
            if cmds.objExists(group):
                cmds.delete(group)
        # An unregistered shader (nothing in defaultShaderList1 holds it) goes WITH its
        # shading group.
        if cmds.objExists(material):
            cmds.delete(material)

    @classmethod
    def _replaceable(cls, material: str, name: str, owners: set) -> bool:
        """Whether *material* is output *name*'s own previous result -- this
        run's to replace: stamped *name*, and worn by nothing outside *owners*
        (the run's targets, long transform paths).

        Anything else keeps the name: a material another object or a source of
        this run wears, the run's own original (a same-mesh run READS it), a locked
        one, and every unstamped material, which may be anyone's.
        """
        stamp = cls._stamp(material)
        return (
            bool(stamp)
            and stamp.lower() == name.lower()
            and not cmds.lockNode(material, query=True, lock=True)[0]
            and not cls._wearers(material) - owners
        )

    @staticmethod
    def new_material_from(material: str) -> str:
        """A fresh, editable shader modeled on *material*.

        A copy, so the new shader keeps *material*'s look for every channel
        the transfer does not write -- its values AND the inputs no texture
        channel owns (a StingrayPBS's IBL cubes: copied without them it renders
        with no ambient light, visibly darker). The channel slots are left
        undriven for the transfer to wire; their old maps belong to another
        layout. Maya's own default shaders (``lambert1`` /
        ``standardSurface1`` -- what geometry with nothing assigned wears, and
        a perfectly ordinary transfer target) are internal nodes that
        ``duplicate`` refuses outright, so those are re-created as a bare node
        of the same type: a default shader is at its default values anyway,
        which is exactly what the bare node has.
        """
        node_type = cmds.nodeType(material)
        if cmds.ls(material, defaultNodes=True):
            return cmds.shadingNode(node_type, asShader=True)
        copy = cmds.duplicate(material, inputConnections=False)[0]
        slots = {
            slot[0]
            for logical in ShaderAttributeMap.logical_channels()
            for slot in [
                ShaderAttributeMap.resolve_live_slot(material, logical, node_type)
            ]
            if slot
        }
        conns = (
            cmds.listConnections(
                material, source=True, destination=False, plugs=True, connections=True
            )
            or []
        )
        for dst, src in zip(conns[::2], conns[1::2]):
            attr = dst.partition(".")[2]
            # A slot is a top-level attribute; the plug may be one of its
            # children (``baseColorR``) or sit on an array element
            # (``inputs[0].color``), whose indexed name attributeQuery rejects.
            names = {attr.split(".")[0].split("[")[0]}
            leaf = attr.split(".")[-1].split("[")[0]
            try:
                names.update(
                    cmds.attributeQuery(leaf, node=material, listParent=True) or []
                )
            except RuntimeError:
                pass
            if names & slots:
                continue
            try:
                cmds.connectAttr(src, f"{copy}.{attr}", force=True)
            except RuntimeError:
                pass  # a plug the copy cannot take (locked, or not on its graph)
        return copy

    @staticmethod
    def material_constant(material: str, channel: str) -> Optional[Tuple[float, ...]]:
        """The channel's scalar/colour value on *material*, or None.

        :meth:`ShaderAttributeMap.read_constant`: None where no attribute holds
        a value (a StingrayPBS sampler, an undriven normal), so a source with
        no map there gets the neutral fill rather than a black AO or a
        (1, 1, 1) "normal"; opacity in opacity terms; and in TEXTURE units, so
        a specular weight of 1.0 fills a specular-level map at its 0.5 -- the
        rewire doubles it back (``ShaderAttributeMap.TEXTURE_GAINS``).
        """
        return ShaderAttributeMap.read_constant(material, channel, texture_units=True)


class TextureTransfer(ptk.LoggingMixin, ptk.MeshPairing, _TextureTransferInternal):
    """Move textures between UV layouts of the same mesh(es) -- see module doc.
    Which mesh a transfer reads for which is :class:`pythontk.MeshPairing`'s."""

    HOST = _PairingHost()

    #: What an assigned material is (``transfer``'s *assign_from*): a copy of
    #: the target's, a copy of the source's, or the target's own, re-used.
    ASSIGN_FROM = ("target", "source", "in_place")

    #: Maya's words for what :meth:`selection_sides` reads -- the selection
    #: ORDER -- and for a mesh's UV channels: what the Texture Combine panel's
    #: Transfer mode says (one panel for both hosts; blendertk's twin speaks of
    #: the active object and UV maps). Keys: ``uv`` (a channel, title case),
    #: ``uv_current`` (the one a mesh reads), ``uv_linked`` (the one its
    #: textures read), ``group`` (what nests meshes), ``instances`` (meshes
    #: sharing the source's UVs), ``first`` / ``last`` (the Source row's two
    #: picks) with ``first_who`` / ``last_who`` (who each names) and
    #: ``pick_first`` / ``pick_last`` (how to make each pick).
    TERMS: Dict[str, str] = {
        "uv": "UV Set",
        "uv_current": "current",
        "uv_linked": "the set the mesh's textures are uvLink-ed to",
        "group": "group",
        "instances": "instances",
        "first": "First Selected Mesh",
        "first_who": "the first-selected object",
        "last": "All But Last Selected",
        "last_who": "the last-selected mesh",
        "pick_first": "Select the source first (a mesh or a group), then the "
        "target(s).",
        "pick_last": "Select the source mesh(es) first, then the target last.",
    }

    def __init__(self, log_level="INFO"):
        super().__init__()
        self.logger.setLevel(log_level)

    # ------------------------------------------------------------ the panel
    # What the Texture Combine panel's Transfer mode asks beside the transfer:
    # the shader types it offers and its reading of the selection.

    @staticmethod
    def shader_types() -> Dict[str, str]:
        """``{assign_shader_type: label}``: the shader types a transfer (or a
        combine) can rebuild its material on, in ``ShaderConverter.TARGETS``
        order. Twin of blendertk's, which has none."""
        return {
            name: ShaderConverter.TARGET_LABELS.get(name, node_type)
            for name, node_type in ShaderConverter.TARGETS.items()
        }

    @staticmethod
    def meshes(objects) -> List[str]:
        """Mesh transforms (long names) under *objects*: groups expand,
        intermediates skip, order kept. Twin of blendertk's (mesh objects and
        their children)."""
        out: List[str] = []
        for o in objects or ():
            for shape in (
                cmds.listRelatives(
                    o, allDescendents=True, type="mesh", fullPath=True, ni=True
                )
                or []
            ):
                xf = cmds.listRelatives(shape, parent=True, fullPath=True)[0]
                if xf not in out:
                    out.append(xf)
        return out

    @classmethod
    def capture_sources(cls) -> List[str]:
        """The selected meshes (groups expanded) as what a caller stores to
        transfer FROM later -- :meth:`selection_sides`'s *stored*: long names.
        Twin of blendertk's (object names)."""
        return cls.meshes(cmds.ls(selection=True, long=True, type="transform") or [])

    @staticmethod
    def live_sources(names) -> List[str]:
        """Those of the stored *names* still in the scene, order kept. Twin of
        blendertk's (which returns the objects)."""
        return [n for n in names or () if cmds.objExists(n)]

    @classmethod
    def selection_sides(
        cls, mode: str = "auto", stored=()
    ) -> Tuple[str, Optional[List[str]], List[str]]:
        """Read the selection into a transfer's sides: ``(mode, source, targets)``.

        Maya's convention is the selection ORDER (``orderedSelection``); each
        side is mesh transforms (:meth:`meshes`: a group gives its meshes):

        * ``"first"`` -- the first-selected object is the source, every other
          selected mesh a target;
        * ``"last"`` -- the last-selected mesh is the target of every other;
        * ``"stored"`` -- the live *stored* meshes are the source, the
          selected meshes not among them the targets;
        * ``"uvset"`` (any other) -- no source: each selected mesh moves its
          textures between its own UV sets;
        * ``"auto"`` -- resolved first (:meth:`auto_source`); a combined target
          it finds stands in for the last-selected mesh.

        Twin of blendertk's, which reads the ACTIVE object instead.

        Parameters:
            mode: The Source row's pick.
            stored: Stored source names (:meth:`capture_sources`); the ones
                gone from the scene are skipped (:meth:`live_sources`).

        Returns:
            ``(mode, source, targets)``: the mode resolved; *source* is
            ``None`` for ``"uvset"``.
        """
        ordered = cmds.ls(orderedSelection=True, long=True, type="transform") or []
        if not ordered:
            ordered = cmds.ls(selection=True, long=True, type="transform") or []
        stored = cls.live_sources(stored)
        if mode == "auto":
            meshes = cls.meshes(ordered)
            mode, target = cls.auto_source(meshes, stored)
            if target is not None:
                ordered = [m for m in meshes if m != target] + [target]
        if mode == "first":
            source = cls.meshes(ordered[:1])
            targets = [m for m in cls.meshes(ordered[1:]) if m not in source]
        elif mode == "last":
            targets = cls.meshes(ordered[-1:])
            source = [m for m in cls.meshes(ordered[:-1]) if m not in targets]
        elif mode == "stored":
            source = stored
            targets = [m for m in cls.meshes(ordered) if m not in source]
        else:
            source, targets = None, cls.meshes(ordered)
        return mode, source, targets

    # -------------------------------------------------------------- main
    def transfer(
        self,
        targets,
        source=None,
        *,
        source_uv_set: Optional[str] = None,
        target_uv_set: Optional[str] = None,
        channels: Optional[Sequence[str]] = None,
        size: Optional[int] = None,
        supersample: int = 2,
        padding: int = -1,
        output_dir: Optional[str] = None,
        name_format: str = "{material}_{channel}",
        output_name: Optional[str] = None,
        normal_convention: Optional[str] = None,
        source_mask_from_uvs: bool = True,
        assign: bool = False,
        assign_prefix: str = "",
        assign_suffix: Optional[str] = None,
        assign_shader_type: Optional[str] = None,
        assign_from: str = "target",
    ) -> Dict[str, Dict[str, str]]:
        """Transfer the source material(s)' maps onto the target UV layout.

        Parameters:
            targets: Target mesh(es) -- the layout being baked TO.
            source: Source mesh(es) of identical topology (paired by leaf
                name, else by order; more sources than targets = targets
                combined from them, see :meth:`pair_sources`), or ``None``
                for a UV-set transfer on the target mesh itself (then
                *source_uv_set* is required).
            source_uv_set / target_uv_set: UV set names; either may be
                omitted (Auto). Mesh -> mesh: each side's current set.
                Same mesh: the source is the set the mesh's textures are
                ``uvLink``-bound to (else its current set -- see
                :meth:`auto_source_uv_set`) and the target is the first
                OTHER set, so a two-set mesh needs neither named.
            channels: Logical channels to transfer (``baseColor``,
                ``roughness``, ``metallic``, ``normal``, ``emission``,
                ``ambientOcclusion``, ``opacity``, ``specular``). Default:
                every channel some source material has a map for.
            size: Output resolution per target material; default = the largest
                source map feeding it (2048 if none). When several texture sets
                consolidate into one layout, a set that lands on a smaller
                share of the target than it owned at source keeps less of its
                detail than that number suggests -- the squeeze is computed and
                named per source by :meth:`pythontk.UvTransfer._auto_size`, so
                raising this (or repacking the layout) is an informed call.
            supersample: See :meth:`pythontk.UvTransfer.build`.
            padding: Gutter in texels; ``-1`` fills all background.
            output_dir: Where the maps go, absolute or relative to the
                scene project's texture folder (see :meth:`resolve_output_dir`).
                Default
                ``<scene project>/sourceimages/uv_transfer``.
            name_format: Filename stem; ``{material}`` / ``{channel}``.
                Ignored when *output_name* is given.
            output_name: Base name for the whole result -- the assigned
                material AND every map wired to it
                (``<output_name>_<Channel>.png``). Without it each output is
                named after the target layout it came from, which is the
                right default for a re-bake in place but not for a deliverable
                the user has a name for. Two layouts cannot share one name
                without overwriting each other's maps, so a run that keeps
                layouts apart appends the layout label to each. Also decides
                what Auto *assign_suffix* does: the user named the material,
                so nothing is appended to it. A name held outside this run --
                by a material another object or a source wears (any material
                the run did not stamp as this output's), or by a map a kept
                material reads -- is never taken: the output, maps and
                material alike, becomes ``<name>_1`` (``_2``, ...), with a
                warning. A re-run replaces its own previous result in place.
            normal_convention: ``"opengl"`` / ``"directx"`` to force one
                convention on every source normal map. Default: each map's own,
                read off its content, then its filename
                (:meth:`pythontk.UvTransfer.normal_convention`); sources that
                disagree are converted to the convention covering most of the
                layout.
            source_mask_from_uvs: Rasterize each source layout to a coverage
                mask and pre-fill the source's gutter from it before
                sampling, so hard-edged source maps cannot fringe.
            assign: Build one material per output, wired to the maps and
                assigned to the target faces. The originals are never
                modified -- unless *assign_from* is ``"in_place"``.
            assign_prefix / assign_suffix: The affix applied to the assigned
                material's name -- the deliverable's *material* naming
                convention (``MAT_hero`` / ``hero_MAT``), which the maps
                deliberately do not follow. Applied idempotently
                (:meth:`pythontk.StrUtils.apply_affix`), so a re-run over a
                previous result does not stack a second copy of it.
                *assign_suffix* is Auto by default (``None``): ``_TRANSFER``
                on the layout-derived name, nothing when *output_name* already
                names the material. Pass ``""`` to force no suffix.
            assign_shader_type: Retype the assigned material -- one of
                :attr:`ShaderConverter.TARGETS` (``"stingray"``,
                ``"standard_surface"``, ``"open_pbr"``). ``None`` (default)
                keeps the target material's own type, which is what a re-bake
                wants; naming one is for the deliverable case, where the target
                may be wearing Maya's default shader and the result has to land
                on the pipeline's. Not with ``assign_from="in_place"`` (a
                retype is a new node): ``ValueError``.
            assign_from: Which material the assigned one is a copy of --
                ``"target"`` (default: the target's own, right for a re-bake)
                or ``"source"``: the source material covering the most of each
                output layout, so the result keeps the look being transferred.
                A target that wears an import placeholder gets the
                placeholder's shader otherwise -- a StingrayPBS source's maps
                on a standardSurface render visibly darker. Either way the copy
                keeps the inputs no channel owns (see
                :meth:`new_material_from`). ``"in_place"``: no copy -- each
                target material is re-used, keeping its name, one output per
                material, and the maps it reads are overwritten where they
                are, in their own format; a channel it has no map for (or one
                it may not rewrite) is written fresh and wired in. It never
                creates, copies or reassigns a material: an output whose
                material cannot be re-used (Maya's default shader, none, one
                another object wears) is skipped and named, and a run with
                nothing to overwrite raises (:meth:`_plan_in_place`). Ctrl+Z
                restores the scene, not the files. Either way the assigned
                material samples the UV set its maps were written for.

        Returns:
            ``{output label: {channel: written path}}`` -- one label per target
            LAYOUT (:meth:`pythontk.UvTransfer.layout_jobs`): every target face
            merges into one output named after the UV set(s) when no islands
            overlap, and overlapping groups stay one output per target
            material. Faces that wear nothing are transferred too.
        """
        jobs = self.transfer_jobs(
            targets,
            source,
            source_uv_set=source_uv_set,
            target_uv_set=target_uv_set,
            assign=assign,
            assign_from=assign_from,
            log=self.logger.info,
            warn=self.logger.warning,
        )
        results = self.run(
            jobs,
            channels=channels,
            size=size,
            supersample=supersample,
            padding=padding,
            output_dir=output_dir,
            name_format=name_format,
            output_name=output_name,
            normal_convention=normal_convention,
            source_mask_from_uvs=source_mask_from_uvs,
            assign=assign,
            assign_prefix=assign_prefix,
            assign_suffix=assign_suffix,
            assign_shader_type=assign_shader_type,
            assign_from=assign_from,
        )
        return dict(zip(results, map(itemgetter("maps"), results.values())))

    def run(
        self,
        jobs: Dict[str, Dict[str, Any]],
        *,
        channels: Optional[Sequence[str]] = None,
        size: Optional[int] = None,
        supersample: int = 2,
        padding: int = -1,
        output_dir: Optional[str] = None,
        name_format: str = "{material}_{channel}",
        output_name: Optional[str] = None,
        normal_convention: Optional[str] = None,
        source_mask_from_uvs: bool = True,
        assign: bool = False,
        assign_prefix: str = "",
        assign_suffix: Optional[str] = None,
        assign_shader_type: Optional[str] = None,
        assign_from: str = "target",
        keep: Sequence[str] = (),
        writable: Optional[Callable[[str], bool]] = None,
        replace: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Write the maps of *jobs* and, with *assign*, give their faces the
        material made of them: what :meth:`transfer` does once it has read its
        jobs off the meshes, for a caller that holds its own.

        Parameters:
            jobs: ``{label: job}`` as :meth:`pythontk.UvTransfer.layout_jobs`
                gives them, their ``members`` and ``uv_sets`` read by
                :meth:`assign_results`. A caller that gives the faces their
                material itself names whose they are in ``owners`` instead of
                ``members``; one that knows which materials to re-use
                (*assign_from* ``"in_place"``) names them in ``in_place``, with the
                ``paths`` to write over. A job's ``number`` is written on its
                material (:attr:`LAYOUT_STAMP`).
            channels / size / ...: As :meth:`transfer`.
            keep: Materials no output replaces though it could: something outside
                the run reads them back. An output one holds the name of is named
                beside it.
            writable: Whether the file at a path may be written over, asked of each
                there is under a name an output would take: it is named beside one
                that may not. ``None``: any may.
            replace: What is done with the material an output takes the place of,
                called with its name: it frees the name. ``None``: it is deleted.

        Returns:
            ``{label: {"material": the one made or re-used (None: none),
            "maps": {channel: written path}}}``.
        """
        if assign_from not in self.ASSIGN_FROM:
            raise ValueError(
                f"assign_from must be one of {self.ASSIGN_FROM}, not {assign_from!r}"
            )
        if assign_from == "in_place" and assign_shader_type:
            raise ValueError(
                "assign_shader_type retypes a copy; assign_from='in_place' "
                "re-uses the target's own material"
            )
        source_specs = [spec for job in jobs.values() for spec in job["sources"]]
        if not any(spec["maps"] for spec in source_specs):
            raise ValueError("no source material carries a texture map to transfer")
        out_dir = self.resolve_output_dir(output_dir)
        in_place = assign and assign_from == "in_place"
        if in_place and not all("in_place" in job for job in jobs.values()):
            # Decided before naming: an output that cannot be overwritten is
            # skipped -- nothing written, nothing assigned -- and said.
            skipped = self._plan_in_place(jobs)
            jobs = {label: job for label, job in jobs.items() if label not in skipped}
            if not jobs:
                raise ValueError(
                    "nothing was overwritten in place: " + "; ".join(skipped.values())
                )
        # An explicit output name renames BOTH halves of the result -- the
        # maps and the material assigned from them -- so the user names the
        # deliverable once instead of hunting for `<target material>_TRANSFER`.
        # Two layouts cannot share one stem without their maps overwriting each
        # other, so a run that kept layouts apart keeps the label as well.
        stem = (
            ptk.StrUtils.sanitize(output_name, preserve_case=True)
            if output_name
            else ""
        )
        # Auto (None): the `_TRANSFER` tag exists to keep a layout-derived
        # name apart from the material it was derived FROM -- an explicit
        # output_name already did that, so it adds nothing there. An affix
        # the caller actually asked for is a naming convention, and applies
        # either way.
        suffix = assign_suffix
        if suffix is None:
            suffix = "" if stem else "_TRANSFER"
        if stem and len(jobs) > 1:
            # A layout is labeled by its target material, which on a re-run
            # is this run's own previous result: name by what it was derived
            # from, or every run stacks another `<stem>_`.
            relabel = ptk.UvTransfer.output_labels(
                list(jobs), stem, prefix=assign_prefix, suffix=suffix
            )
            jobs = {relabel[label]: job for label, job in jobs.items()}
        # Each output's name -- its maps' stem AND its material's core -- is
        # decided here, before anything is written (ptk.UvTransfer.output_names): a name a
        # material outside this run holds is named beside, never taken.
        if stem:
            name_format = "{material}_{channel}"
        owners = self._owners(jobs)

        def holders(name: str, material: str) -> List[Tuple[str, bool]]:
            return [
                (m, m not in keep and self._replaceable(m, name, owners))
                for m in self._holders(name, material)
            ]

        names, replaced = ptk.UvTransfer.output_names(
            jobs,
            stem,
            output_dir=out_dir,
            name_format=name_format,
            prefix=assign_prefix,
            suffix=suffix,
            sources=source_specs,
            holders=holders,
            writable=writable,
            # As the engine writes a file's, so maps and material agree.
            spell=lambda text: ptk.StrUtils.sanitize(text, preserve_case=True).strip("_") or "material",
            warn=self.logger.warning,
        )
        named = {names[label]: job for label, job in jobs.items()}
        written = ptk.UvTransfer.transfer_materials(
            named,
            output_dir=out_dir,
            channels=channels,
            size=size,
            supersample=supersample,
            padding=padding,
            name_format=name_format,
            normal_convention=normal_convention,
            source_mask_from_uvs=source_mask_from_uvs,
            # A map a material this run keeps reads is never written; the maps
            # of the previous results it replaces are rewritten in place (a
            # same-mesh re-run reads its own previous result).
            avoid=[
                path
                for spec in source_specs
                if spec["name"] not in replaced
                for path in spec["maps"].values()
            ],
            log=self.logger.info,
        )
        created: Dict[str, str] = {}
        if assign:
            created = self.assign_results(
                written,
                named,
                prefix=assign_prefix,
                suffix=suffix,
                assign_from=assign_from,
                replace=replace,
            )
            if assign_shader_type and created:
                # Retyped AFTER the maps are wired, not built on the target type
                # from the start: only ShaderConverter knows how to stand up a
                # properly graphed target (a bare shadingNode StingrayPBS has no
                # ShaderFX graph, so its TEX_* attributes do not exist yet), and
                # keeping it here would be a second shader builder.
                #
                # The cost of that order is that the intermediate is a copy of
                # the TARGET's shader type, and MatManifest.restore SKIPS every
                # channel that type has no slot for -- lambert declares no
                # normal/roughness/metallic/AO at all -- so on a legacy target
                # those maps were dropped before the retype could carry them
                # across, and the log still counted them. Re-wire from the
                # ORIGINAL results once the real slots exist.
                retyped = (
                    ShaderConverter.convert(
                        list(created.values()), target=assign_shader_type
                    )
                    or {}
                )
                for name, old_mat in list(created.items()):
                    # convert keys its result by the SOURCE material and maps a
                    # SKIPPED one to None -- already the target type, or no
                    # channel declaration to read. A skip means nothing was
                    # dropped that re-wiring could recover, so leave it alone
                    # rather than reporting a retype that did not happen.
                    new_mat = retyped.get(old_mat)
                    if not new_mat or not cmds.objExists(new_mat):
                        continue
                    created[name] = new_mat
                    # The retype is a NEW node: the stamp crosses with the name.
                    self._set_stamp(new_mat, name, named[name].get("number") or "")
                    channels = written.get(name) or {}
                    if not channels:
                        continue
                    wired = MatManifest.restore(
                        new_mat, {"materials": {new_mat: channels}}
                    )
                    self.logger.info(
                        f"Retyped {new_mat} to {assign_shader_type} "
                        f"({wired} of {len(channels)} map(s) wired)."
                    )
        return {
            label: {"material": created.get(name), "maps": written[name]}
            for label, name in names.items()
        }

    # ----------------------------------------------------------- helpers
    @classmethod
    def default_output_dir(cls) -> str:
        """Where the maps go when the caller names no directory: the scene
        project's texture folder + ``uv_transfer`` (the same folder in both
        DCCs). Never temp: the maps are wired into the scene's materials, and
        a saved scene must not reference a file the temp sweep deletes.

        Raises:
            ValueError: The scene has no project to write into.
        """
        base = cls.output_base_dir()
        if not base:
            raise ValueError(
                "No project to write the transferred maps into; save the scene, "
                "set a project, or name an output folder."
            )
        return os.path.join(base, "uv_transfer").replace("\\", "/")

    @staticmethod
    def output_base_dir() -> Optional[str]:
        """The directory a RELATIVE output entry is resolved against.

        The scene project's texture folder (``DataNodes.scene_source_images_dir``:
        the project the scene is saved in, not merely the active one): the
        conventional home for material-referenced textures, and the base that
        makes a stored setting portable -- it survives the project being moved
        or copied. None when there is no project. Twin of blendertk's.
        """
        from mayatk.node_utils.data_nodes import DataNodes

        return DataNodes.scene_source_images_dir().replace("\\", "/") or None

    @classmethod
    def resolve_output_dir(cls, entry: Optional[str] = None) -> str:
        """The absolute output directory for a user-typed *entry*.

        Blank -> :meth:`default_output_dir`. A rooted path wins outright;
        anything else is a subdirectory of :meth:`output_base_dir`, which is
        the portable spelling a UI should store (its inverse is
        ``ptk.FileUtils.relativize_output_dir``). Falls back to the default
        when a relative entry has no project to resolve against -- a relative
        path handed to ``os.makedirs`` would land against the process CWD,
        which in a DCC is wherever the app was launched from.
        """
        if not (entry or "").strip():
            return cls.default_output_dir()
        resolved = ptk.FileUtils.resolve_output_dir(entry, cls.output_base_dir())
        return resolved or cls.default_output_dir()

    @staticmethod
    def _source_name(job: Dict[str, Any]) -> Optional[str]:
        """Name of the source material covering the most of *job*'s layout
        (:meth:`pythontk.UvTransfer.dominant_source`), or None."""
        idx = ptk.UvTransfer.dominant_source(job)
        return None if idx is None else job["sources"][idx].get("name")

    def _member_faces(self, members: Sequence[Tuple[str, Optional[str]]]) -> List[str]:
        """The faces *members* name -- each ``(object, target material)`` pair's
        faces wearing that material (``None``: wearing nothing), a whole object
        where that is all of it."""
        faces: List[str] = []
        for obj, t_mat in dict.fromkeys(members):
            mats, per_face = self.face_materials(obj)
            if t_mat is not None and t_mat not in mats:
                continue
            ids = np.nonzero(per_face == (mats.index(t_mat) if t_mat else -1))[0]
            if len(ids) == len(per_face):
                faces.append(obj)
            else:
                faces.extend(f"{obj}.f[{int(i)}]" for i in ids)
        return faces

    def _plan_in_place(
        self, jobs: Dict[str, Dict[str, Any]], rewrite: bool = True
    ) -> Dict[str, str]:
        """What each output re-uses (``assign_from="in_place"``), on its job;
        returns the outputs skipped, ``{label: why}``.

        ``in_place``: the target materials the output covers, re-used as they
        are -- only when every one can be. Overwrite target never creates,
        copies or reassigns a material, so an output is SKIPPED (nothing
        written, nothing assigned, a warning naming why) when one is Maya's
        default shader (every unassigned object wears it), none (faces that
        wear nothing), worn outside the targets (an instance of a target IS
        the target, :meth:`_owners`), or in two outputs (its faces lie in
        overlapping layouts).

        ``paths`` (with *rewrite*): ``{channel: [files]}``, the maps the re-used
        materials already read that may be overwritten where they are
        (:meth:`pythontk.UvTransfer.transfer_materials`) -- not one a source
        reads (a same-mesh transfer's own maps survive), a packed map, an
        unwritable format or file, one a material outside them reads
        (:meth:`pythontk.UvTransfer.in_place_paths`), or one read through a
        tiling / offset placement, which would move the new layout with it:
        that channel is written fresh and wired instead.
        """
        owners = self._owners(jobs)
        specs = next(iter(jobs.values()), {}).get("sources") or []
        reads = [path for spec in specs for path in spec["maps"].values()]
        materials = {
            label: list(dict.fromkeys(m for _o, m in job.get("members") or []))
            for label, job in jobs.items()
        }
        outputs = Counter(m for mats in materials.values() for m in mats if m)

        def refusal(mat: Optional[str]) -> Optional[str]:
            if mat is None:
                return "its faces wear no material"
            if cmds.ls(mat, defaultNodes=True):
                return f"{mat} is Maya's default shader"
            outside = sorted(self._wearers(mat) - owners)
            if outside:
                return f"{mat} is also worn by {CoreUtils.leaf_name(outside[0])}"
            if outputs[mat] > 1:
                return f"{mat}'s faces lie in overlapping layouts"
            return None

        skipped: Dict[str, str] = {}
        for label, mats in materials.items():
            why = next((w for w in map(refusal, mats) if w), None)
            if why:
                skipped[label] = why
                self.logger.warning(
                    f"{label} is not overwritten ({why}): nothing is written or "
                    "assigned for it."
                )
        kept = {label: m for label, m in materials.items() if label not in skipped}
        maps = {
            mat: self.material_maps(mat)
            for mats in (kept.values() if rewrite else ())
            for mat in mats
        }
        readers = (
            self._file_readers({p for m in maps.values() for p in m.values()})
            if maps
            else {}
        )
        for label, mats in kept.items():
            job = jobs[label]
            job["in_place"] = mats
            paths, left = (
                ptk.UvTransfer.in_place_paths(
                    {mat: maps[mat] for mat in mats},
                    reads=reads,
                    readers=readers,
                    locked=self._placed_maps(mats),
                )
                if rewrite
                else ({}, [])
            )
            for mat, channel, path, why in left:
                self.logger.warning(
                    f"{mat}.{channel}: {os.path.basename(path)} is left as it "
                    f"is ({why}); a transferred {channel} is wired in fresh."
                )
            job["paths"] = paths
        return skipped

    def assign_results(
        self,
        results: Dict[str, Dict[str, str]],
        jobs: Dict[str, Dict[str, Any]],
        suffix: str = "_TRANSFER",
        base_name: Optional[str] = None,
        prefix: str = "",
        assign_from: str = "target",
        replace: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, str]:
        """One ``<prefix><layout><suffix>`` material per output, on its faces.

        *base_name* replaces the layout-derived name (see ``transfer``'s
        ``output_name``): the material becomes ``<base_name>``, or
        ``<base_name>_<layout>`` when the run produced more than one layout and
        one name cannot cover them. Either way the affixes are applied to the
        result idempotently (:meth:`pythontk.StrUtils.apply_affix`) -- a re-run
        over a previous result does not stack a second copy of them.

        *jobs* carries each output's ``members`` -- ``(object, target material)``
        pairs, the material ``None`` for faces that wore nothing -- so every
        face that was transferred INTO this layout, across objects and across
        the materials the layout merged, lands on the one new material (a job of
        ``owners`` alone has it made and given to no face). It is
        a copy (:meth:`new_material_from`) of the first member's material --
        or, with *assign_from* ``"source"`` (or no member wearing one), of the
        source material covering the most of the layout -- wired to the
        outputs; the originals keep their textures, so a same-mesh UV-set
        transfer cannot clobber itself.

        A material holding the result's name -- called it, or stamped as this
        output (:attr:`OUTPUT_STAMP`) whatever it is called now -- is replaced
        only when it is this output's own previous result (:meth:`_replaceable`:
        stamped, and worn by nothing outside the *jobs*' members). Anything
        else keeps it -- a material another object or a source of the run
        wears, the run's own original, any unstamped one -- and the new one is
        named beside it. :meth:`transfer` names every output past such a holder
        before it writes (:meth:`pythontk.UvTransfer.output_names`), so only a direct call meets
        one here. Every result is stamped with its name.

        *assign_from* ``"in_place"``: an output whose job re-uses target
        materials (``in_place``, :meth:`_plan_in_place` -- planned here on a
        direct call, which has rewritten nothing) wires each of them, as it is,
        to whatever of its maps was not overwritten where it is (its job's
        ``paths``) and reloads the rest. Nothing is copied, renamed, stamped or
        reassigned; an output it cannot re-use is skipped.

        Every result samples the UV set its maps were written for, per target
        (its job's ``uv_sets``, :meth:`_bind_uv_sets`).

        Returns ``{output label: new (or re-used) material}``.
        """
        owners = self._owners(jobs)
        in_place = assign_from == "in_place"
        if in_place and not any("in_place" in job for job in jobs.values()):
            self._plan_in_place(jobs, rewrite=False)
        reusing: List[Tuple[str, Dict[str, str], List[str]]] = []
        # Resolve EVERY output's faces and build every copy -- neither touches
        # an assignment -- before anything is replaced. A replaced material can
        # be one another output's targets wear (on a re-run, the one its own
        # targets wear): resolved after the delete, those faces were found
        # wearing nothing and the shader to copy was gone, so the meshes ended
        # up wearing nothing at all. Building before clearing is also why a
        # copy never reads a node the clear destroyed ("No object(s) to
        # duplicate"); the rename comes after.
        planned: List[Tuple[str, Dict[str, str], str, str, List[str], str]] = []
        for label, channels in results.items():
            job = jobs.get(label, {})
            members = job.get("members") or []
            if channels and in_place:  # re-used, or skipped: never a copy
                if job.get("in_place"):
                    reusing.append((label, channels, job["in_place"]))
                continue
            if not channels or not (members or job.get("owners")):
                continue
            base_mat = next((m for _obj, m in members if m), None)
            if assign_from == "source" or base_mat is None:
                base_mat = self._source_name(jobs[label]) or base_mat
            label_name = ptk.StrUtils.sanitize(label, preserve_case=True)
            if base_name:
                core = base_name if len(jobs) == 1 else f"{base_name}_{label_name}"
            else:
                core = label_name
            new_name = ptk.StrUtils.apply_affix(core, prefix=prefix, suffix=suffix)
            faces = self._member_faces(members)
            planned.append(
                (
                    label,
                    channels,
                    core,
                    new_name,
                    faces,
                    self.new_material_from(base_mat),
                )
            )
        # A copy of a previous result carries its stamp until it is restamped.
        fresh = {new_mat for *_rest, new_mat in planned}
        created: Dict[str, str] = {}
        for label, channels, kept in reusing:
            rewritten = {
                channel: {self._path_key(p) for p in paths}
                for channel, paths in (jobs[label].get("paths") or {}).items()
            }
            for mat in kept:
                maps = self.material_maps(mat)
                wire = {
                    channel: path
                    for channel, path in channels.items()
                    if channel not in maps
                    or self._path_key(maps[channel]) not in rewritten.get(channel, ())
                }
                wired = (
                    MatManifest.restore(mat, {"materials": {mat: wire}}) if wire else 0
                )
                overwritten = len(channels) - len(wire)
                if overwritten:  # the files changed under its file nodes
                    MatUtils.reload_textures(materials=[mat])
                said = (
                    f"Re-used {mat}: {overwritten} map(s) overwritten in place, "
                    f"{wired} wired in fresh"
                )
                if wired < len(wire):
                    self.logger.warning(
                        f"{said}; {cmds.nodeType(mat)} has no slot for the other "
                        f"{len(wire) - wired}."
                    )
                else:
                    self.logger.info(f"{said}.")
                self._bind_uv_sets(mat, channels, jobs[label].get("uv_sets"))
                self._set_stamp(mat, None, jobs[label].get("number") or "")
            created[label] = kept[0]
        for label, channels, core, new_name, faces, new_mat in planned:
            # The previous result goes, and its shading groups with it: the
            # shader they render is being deleted either way, and a surviving
            # `<mat>SG` makes the new one come back uniquified as `<mat>SG1`.
            #
            # Only a SHADER holds the name: a mesh or group may carry it too
            # (the name is the user's, or derived from the source mesh), and
            # the rename below uniquifies past such a namesake -- which is why
            # a result is found again by its stamp, not by its name.
            for old_mat in self._holders(core, new_name):
                if old_mat in fresh:  # another output's copy, not a previous run's
                    continue
                if not self._replaceable(old_mat, core, owners):
                    self.logger.warning(
                        f"{old_mat} is not this output's previous result, so it "
                        "is kept; the result is named beside it."
                    )
                    continue
                (replace or self._delete_result)(old_mat)
            new_mat = cmds.rename(new_mat, new_name)
            self._set_stamp(new_mat, core, jobs[label].get("number") or "")
            # A shading group of the name whose shader is gone (deleted outside
            # this tool) and that holds only these targets is that material's
            # husk: cleared, or the result comes back as `<mat>SG1` beside it.
            husk = f"{new_mat}SG"
            if (
                cmds.ls(husk, type="shadingEngine")
                and not self._surface_shader(husk)
                and self._members(husk) <= self._transforms(faces)
            ):
                cmds.delete(husk)
            wired = MatManifest.restore(new_mat, {"materials": {new_mat: channels}})
            # Keep the `<mat>SG` spelling this tool has always written, rather
            # than the helper's `<mat>_SG` default.
            MatUtils.create_shading_group(
                new_mat, name=f"{new_mat}SG", assign_to=faces or None
            )
            self._bind_uv_sets(new_mat, channels, jobs[label].get("uv_sets"))
            created[label] = new_mat
            # Report what LANDED, not what was written: restore silently skips
            # any channel this shader type has no slot for, and logging
            # len(channels) is how a partial wire ships unnoticed.
            if wired < len(channels):
                self.logger.warning(
                    f"Assigned {new_mat} ({wired} of {len(channels)} map(s) wired; "
                    f"{cmds.nodeType(new_mat)} has no slot for the rest)."
                )
            else:
                self.logger.info(f"Assigned {new_mat} ({wired} map(s)).")
        return created
