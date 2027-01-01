# !/usr/bin/python
# coding=utf-8
"""Texture Combine: Maya's half of a combine.

What combines, at what scale, what is recorded and in what order the steps run
is host-free and lives once in pythontk (:class:`pythontk.TextureCombineBase`),
shared with blendertk's twin. :class:`MayaCombineHost` answers what it asks of
the scene. It sits with Texture Combine, the tool above every domain it reads:
the lightmap step reaches ``light_utils``, which ranks above ``uv_utils``.
"""

import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except Exception:  # pragma: no cover - registry / docs tooling without Maya
    cmds = om = None

import numpy as np
import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils._node_utils import NodeUtils
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.uv_utils._uv_pack import _UvPackInternal
from mayatk.uv_utils.texture_transfer import TextureTransfer


class MayaCombineHost(ptk.PureTextureCombineHost):
    """What :class:`pythontk.TextureCombineBase` asks of Maya (a
    :class:`pythontk.TextureCombineHost`).

    A transform is a long name. The Pure default's words (*UV set*, *group*,
    *scene*) are Maya's own, a path names itself, and a material no face wears
    stays in the scene: those keep its answers.
    """

    #: What the scene keeps of its combines (``TextureCombine.RECORDS``).
    SETS = ptk.RecordSpec(
        "texture_combine_sets",
        ptk.Scope.PRIVATE,
        1,
        owner="Texture Combine",
        description=(
            "texture combines: where in its source each spot of their maps was painted "
            "from, the source maps read, the settings and overrides"
        ),
        envelope=False,
        merge=ptk.SceneRecords.Merge.UNION,
        merge_key="id",
    )
    #: Which of its maps this scene wrote: an update writes over no other.
    WRITTEN, DRAWN = ptk.WriterRecord.specs(
        "texture_combine", "Texture Combine", "combined map"
    )
    #: How many UV points one command writes.
    CHUNK = 2000

    # ------------------------------------------------------------ meshes
    def resolve_meshes(self, objects) -> List[str]:
        """Groups expand to the meshes beneath them, components to their
        object, and every instance of a shape found is included."""
        if objects is None:
            objects = cmds.ls(selection=True, long=True, objectsOnly=True) or []
        out: List[str] = []
        for obj in ptk.make_iterable(objects):
            for node in cmds.ls(str(obj), long=True, objectsOnly=True) or []:
                if cmds.nodeType(node) == "mesh":
                    node = (
                        cmds.listRelatives(node, parent=True, fullPath=True) or [node]
                    )[0]
                shapes = (
                    cmds.listRelatives(
                        node, allDescendents=True, type="mesh", fullPath=True, ni=True
                    )
                    or []
                )
                for shape in shapes:
                    for xf in self._parents(shape):
                        if xf not in out:
                            out.append(xf)
        return out

    @staticmethod
    def _parents(shape: str) -> List[str]:
        """Every transform *shape* is instanced under."""
        return cmds.listRelatives(shape, allParents=True, fullPath=True) or []

    def sharing(self, transform: str) -> List[str]:
        shape = NodeUtils.get_shape(transform) if cmds.objExists(transform) else None
        if not shape or cmds.nodeType(shape) != "mesh":
            return []
        return self._parents(shape)

    def keyed(self, key: str) -> List[List[str]]:
        """*key* is a shape's UUID, which an asset referenced twice has twice."""
        shapes = cmds.ls(key, long=True, type="mesh")
        # Asked by a UUID, Maya lists what is kept as another's history too.
        shapes = cmds.ls(shapes, long=True, noIntermediate=True) if shapes else ()
        return [self._parents(shape) for shape in shapes or ()]

    def locked(self, transform: str) -> str:
        """A locked shape takes no material. A locked UV plug, which a locked
        reference gives every shape of it, takes no UVs, some of them unsaid."""
        shape = NodeUtils.get_shape(transform)
        name = CoreUtils.leaf_name(transform)
        if cmds.referenceQuery(shape, isNodeReferenced=True):
            node = cmds.referenceQuery(shape, referenceNode=True)
            if cmds.getAttr(f"{node}.locked"):
                return f"the reference {name} comes from is locked; unlock it to edit its UVs"
        if cmds.lockNode(shape, query=True, lock=True)[0] or cmds.getAttr(
            f"{shape}.uvSet", lock=True
        ):
            return f"the shape of {name} is locked; unlock it to edit its UVs"
        return ""

    def read_mesh(self, transform: str, uv_set: Optional[str] = None) -> Dict[str, Any]:
        fn = TextureTransfer._mesh_fn(transform)
        if uv_set not in fn.getUVSetNames():
            uv_set = TextureTransfer.auto_source_uv_set(transform)
        uvs = self._uvs(fn, uv_set)
        if not len(uvs):
            raise ValueError(f"{CoreUtils.leaf_name(transform)}: no UVs in {uv_set!r}")
        counts, vids = (np.asarray(a, dtype=np.int64) for a in fn.getVertices())
        # Fan triangles per face, over corners -- vertices and UVs alike.
        starts = np.concatenate([[0], np.cumsum(counts)[:-1]])
        ntri = np.maximum(counts - 2, 0)
        face_of_tri = np.repeat(np.arange(len(counts)), ntri)
        k = np.arange(int(ntri.sum())) - np.repeat(np.cumsum(ntri) - ntri, ntri) + 1
        c0 = starts[face_of_tri]
        corners = np.stack([c0, c0 + k, c0 + k + 1], axis=1)
        points = np.asarray(fn.getPoints(om.MSpace.kWorld))[:, :3]
        p = points[vids[corners]]
        names, face_mat = self.face_materials(transform)
        return {
            "uv_set": uv_set,
            "uvs": uvs,
            "uv_ids": TextureTransfer._face_vertex_uv_ids(fn, uv_set),
            "shell_ids": np.asarray(fn.getUvShellsIds(uv_set)[1], dtype=np.int64),
            "tri_corners": corners,
            "tri_face": face_of_tri,
            "tri_area": 0.5
            * np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1),
            "materials": list(names),
            "face_material": np.asarray(face_mat, dtype=np.int64),
        }

    def layout(self, transform: str, uv_set: str):
        fn = TextureTransfer._mesh_fn(transform)
        return self._uvs(fn, uv_set), TextureTransfer._face_vertex_uv_ids(fn, uv_set)

    @staticmethod
    def _uvs(fn: "om.MFnMesh", uv_set: str) -> np.ndarray:
        """``(points, 2)`` float64 coordinates of *uv_set*."""
        us, vs = fn.getUVs(uv_set)
        return np.column_stack([np.asarray(us), np.asarray(vs)]).astype(np.float64)

    def leaf_name(self, node) -> str:
        """No DAG path, no component (``|grp|pCube1.f[0:3]`` -> ``pCube1``)."""
        return CoreUtils.leaf_name(str(node).split(".")[0])

    # ------------------------------------------------- faces and materials
    def read_faces(self, components: Sequence[str]) -> Dict[str, List[int]]:
        out: Dict[str, List[int]] = {}
        if components:  # cmds.ls reads an empty list as "everything"
            for comp in cmds.ls(list(components), long=True, flatten=True) or []:
                node, face, index = comp.partition(".f[")
                if face:
                    out.setdefault(node, []).append(int(index.rstrip("]")))
        return out

    def face_materials(self, transform: str) -> Tuple[List[str], np.ndarray]:
        """Read as Maya draws them: the shading groups' members, which the
        transfer reads, are every face of every instance."""
        drawn = self._drawn(transform)
        if drawn is None:
            return TextureTransfer.face_materials(transform)
        shaders = [TextureTransfer._surface_shader(group) for group in drawn[0]]
        materials = list(dict.fromkeys(filter(None, shaders)))
        ids = [materials.index(shader) if shader else -1 for shader in shaders]
        worn = np.frombuffer(drawn[1], dtype=np.int64)
        return materials, np.array([*ids, -1], dtype=np.int64)[worn]

    def differing(self, transforms) -> Dict[str, Tuple[List[str], np.ndarray]]:
        first = self._drawn(transforms[0])
        return {
            transform: self.face_materials(transform)
            for transform in transforms[1:]
            if first is None or self._drawn(transform) != first
        }

    @staticmethod
    def _drawn(transform: str) -> Optional[Tuple[Tuple[str, ...], bytes]]:
        """The shading groups on *transform*'s faces, and each face's index into
        them (int64, -1 for none), as bytes to compare it by with another
        instance; ``None`` where Maya cannot say: they are half gone, or it draws a
        face that is in none of them with one it was in before."""
        fn = TextureTransfer._mesh_fn(transform)
        try:
            groups, worn = fn.getConnectedShaders(fn.dagPath().instanceNumber())
        except RuntimeError:
            return None
        path, worn = fn.dagPath(), np.asarray(worn, dtype=np.int64)
        for i, group in enumerate(groups):
            holds = om.MFnSet(group).isMember
            if not holds((path, om.MObject.kNullObj)):  # the whole shape
                faces = om.MFnSingleIndexedComponent()
                ids = faces.create(om.MFn.kMeshPolygonComponent)
                faces.addElements(np.flatnonzero(worn == i).tolist())
                if not faces.isEmpty and not holds((path, ids)):
                    return None
        names = [om.MFnDependencyNode(group).name() for group in groups]
        order = {name: i for i, name in enumerate(sorted(set(names)))}
        ids = np.array([*(order[name] for name in names), -1], dtype=np.int64)
        return tuple(order), ids[worn].tobytes()

    def numbered(self) -> Dict[str, str]:
        stamp = TextureTransfer.LAYOUT_STAMP
        stated = cmds.ls(f"*.{stamp}", objectsOnly=True, recursive=True) or []
        said = {node: cmds.getAttr(f"{node}.{stamp}") for node in stated}
        return {node: number for node, number in said.items() if number}

    def readers(self, paths) -> Dict[str, Sequence[str]]:
        found = TextureTransfer._file_readers(paths)
        return {path: sorted(shaders) for path, shaders in found.items() if shaders}

    def wearing(self, materials) -> Dict[str, List[str]]:
        worn = {}
        for material in materials:
            on = [t for t, is_mesh in self._shown(material).items() if is_mesh]
            if on:
                worn[material] = on
        return worn

    @staticmethod
    def _shown(material: str) -> Dict[str, bool]:
        """Whether each transform that wears *material* shows a mesh. What is kept as
        another mesh's history stays in its groups, and shows nothing."""
        shapes = {t: NodeUtils.get_shape(t) for t in sorted(TextureTransfer._wearers(material))}
        return {t: cmds.nodeType(shape) == "mesh" for t, shape in shapes.items() if shape}

    def away(self, materials) -> List[str]:
        """A surface or a subdivision wears it, or a reference that is not loaded: the
        edits it keeps name the shading group its faces are given."""
        edits = " ".join(
            edit
            for node in cmds.ls(type="reference") or []
            if self._unloaded(node)
            for edit in cmds.referenceQuery(node, editStrings=True) or []
        )
        named = set(re.findall(r"[\w:]+", edits))
        return [
            material
            for material in materials
            if not all(self._shown(material).values())
            or named & set(cmds.listConnections(material, type="shadingEngine") or [])
        ]

    @staticmethod
    def _unloaded(node: str) -> bool:
        try:
            return not cmds.referenceQuery(node, isLoaded=True)
        except RuntimeError:  # no file's: the node shared references keep
            return False

    def source_spec(self, material: str) -> Dict[str, Any]:
        """With its UUID, which no other that takes its name has."""
        return {**TextureTransfer.source_spec(material), "uuid": cmds.ls(material, uuid=True)[0]}

    def has_material(self, material: str) -> bool:
        return cmds.objExists(material)

    def same_material(self, source: Mapping[str, Any]) -> bool:
        return source.get("uuid") in (None, *cmds.ls(source["name"], uuid=True))

    def placed(self, material: str) -> List[str]:
        return TextureTransfer._placed_maps([material])

    def kept(self, material: str) -> bool:
        return bool(cmds.lockNode(material, query=True, lock=True)[0])

    def busy(self, path: str) -> bool:
        """Read by a light, a displacement or a volume, or shown by an image plane."""
        key = TextureTransfer._path_key
        planes = [cmds.getAttr(f"{n}.imageName") for n in cmds.ls(type="imagePlane") or []]
        if key(path) in {key(cmds.workspace(expandName=shown)) for shown in planes if shown}:
            return True
        nodes = [node for on in TextureTransfer._file_nodes([path]).values() for node in on]
        fed = cmds.listHistory(nodes, future=True) or [] if nodes else []
        return any(
            token.startswith(("light", "shader/displacement", "shader/volume"))
            for node in fed
            for token in NodeUtils.get_classification_tokens(cmds.nodeType(node))
        )

    def rename_material(self, material: str, name: str) -> str:
        """Its shading group as well: one of the name would number the next one's."""
        groups = cmds.listConnections(material, type="shadingEngine") or []
        now = cmds.rename(material, name)
        if f"{material}SG" in groups:
            cmds.rename(f"{material}SG", f"{now}SG")
        return now

    def delete_material(self, material: str) -> None:
        TextureTransfer._delete_result(material)

    def assign_faces(self, transforms, faces, own=False) -> None:
        """An instance's faces are members of a shading group by its own path, so
        what one wears is never another's, *own* or not."""
        for material, ids in faces.items():
            # A clean-up deletes the shading group no face wears; its shader,
            # kept by the graph around it, gets another.
            groups = cmds.listConnections(material, type="shadingEngine") or [
                MatUtils.create_shading_group(material, name=f"{material}SG")
            ]
            for transform in transforms:
                cmds.sets(
                    _UvPackInternal._component_ranges(transform, ids, kind="f"),
                    edit=True,
                    forceElement=groups[0],
                )

    # ------------------------------------------------------------ the layout
    def write_layout(self, transform, uv_set, layout) -> None:
        """The set current before is current after: it may be another one."""
        new = np.asarray(layout[0], dtype=np.float64)
        current = cmds.polyUVSet(transform, query=True, currentUVSet=True) or []
        cmds.polyUVSet(transform, currentUVSet=True, uvSet=uv_set)
        fn = TextureTransfer._mesh_fn(transform)
        shell_ids = np.asarray(fn.getUvShellsIds(uv_set)[1], dtype=np.int64)
        self._move_points(transform, uv_set, self._uvs(fn, uv_set), new, shell_ids)
        if current and current[0] != uv_set:
            cmds.polyUVSet(transform, currentUVSet=True, uvSet=current[0])

    def _move_points(self, transform: str, uv_set: str, old, new, shell_ids) -> None:
        """Move the points of *uv_set*, the current one, from *old* to *new*:
        shell by shell (undoable ``polyEditUV``), then in bulk those a rigid
        move of their shell did not reach."""
        try:
            _UvPackInternal._apply_shell_transforms(transform, old, new, shell_ids)
        except RuntimeError:  # a shell is another shape now
            pass
        old = self._uvs(TextureTransfer._mesh_fn(transform), uv_set)
        near = 1e-6 * max(1.0, float(np.abs(new).max(initial=0.0)))
        off = np.flatnonzero(np.abs(new - old).max(axis=1) > near)
        if not len(off):
            return
        shape = NodeUtils.get_shape(transform)
        low, high = int(off[0]), int(off[-1]) + 1
        if cmds.listConnections(f"{shape}.inMesh", source=True, destination=False):
            # A point's own plug is read with no history only: here the last
            # edit's node holds the offsets, and takes them all at once.
            cmds.polyEditUV(
                f"{transform}.map[{low}]",
                uValue=float(new[low, 0]),
                vValue=float(new[low, 1]),
                relative=False,
            )
            node = next(
                node
                for node in cmds.listHistory(shape)
                if cmds.nodeType(node) == "polyTweakUV"
                and cmds.getAttr(f"{node}.uvSetName") == uv_set
            )
            plug, held = f"{node}.uvTweak", np.zeros((high, 2))
            for i in cmds.getAttr(plug, multiIndices=True) or []:
                if i < high:
                    held[i] = cmds.getAttr(f"{plug}[{i}]")[0]
            old = self._uvs(TextureTransfer._mesh_fn(transform), uv_set)
            new = held + new[:high] - old[:high]
        else:
            names = cmds.polyUVSet(transform, query=True, allUVSets=True)
            indices = cmds.polyUVSet(transform, query=True, allUVSetsIndices=True)
            plug = f"{shape}.uvSet[{indices[names.index(uv_set)]}].uvSetPoints"
        for start in range(low, high, self.CHUNK):
            end = min(start + self.CHUNK, high)
            cmds.setAttr(f"{plug}[{start}:{end - 1}]", *new[start:end].ravel().tolist())

    # --------------------------------------------------------------- the run
    def undo_chunk(self, name: str):
        return CoreUtils.undo_chunk(name)

    def texture_transfer(self, level: int) -> TextureTransfer:
        return TextureTransfer(log_level=level)

    @classmethod
    def _channel(cls, released: bool) -> "ptk.RecordSpec":
        """The record, on the private ``data_internal`` node (never exported)."""
        return ptk.SceneRecords.TEXTURE_COMBINE if released else cls.SETS

    def load_records(self, released: bool = False) -> Any:
        return self._channel(released).load(DataNodes)

    def save_records(self, data: Any, released: bool = False) -> None:
        self._channel(released).save(DataNodes, data)

    def written(self) -> "ptk.WriterRecord":
        return ptk.WriterRecord(DataNodes, self.WRITTEN, self.DRAWN)

    # ------------------------------------------------------------- lightmaps
    def lightmap_records(self):
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        return LightmapRecords

    def pending_files(self) -> "ptk.PendingFiles":
        return self.lightmap_records()._pending()

    def lightmap_uvs(self, transform: str, uv_set: Optional[str]):
        from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics

        shape = NodeUtils.get_shape(transform)
        uv_set = uv_set or UvDiagnostics.find_lightmap_uv_set(shape)
        # getUVs raises for a set the mesh no longer has.
        if uv_set not in (cmds.polyUVSet(shape, query=True, allUVSets=True) or []):
            return None
        return self._uvs(TextureTransfer._mesh_fn(transform), uv_set)

    def read_lightmap(self, path: str):
        return ptk.ImgUtils.cv2_read(path, -1)  # IMREAD_UNCHANGED

    def write_lightmap(self, staging, crop, source: str) -> Optional[str]:
        """In the source's own format, which holds its pixels exactly."""
        out = staging.path(extension=os.path.splitext(source)[1] or ".exr")
        return out if ptk.ImgUtils.cv2_write(out, crop) else None

    def pack_lightmaps(self, crops, regions, output_dir: str, resolution: int):
        from mayatk.light_utils.lightmap_baker.lightmap_baker import LightmapBaker

        baker = LightmapBaker(resolution=resolution, reflection_probe=False)
        packed = baker.pack_atlas(
            crops, output_dir=output_dir, keep_sources=True, regions=regions
        )
        return packed, baker.commit_lightmap
