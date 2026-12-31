# !/usr/bin/python
# coding=utf-8
"""Maya under ``ptk.LightmapRecordsBase`` and ``ptk.LightmapBakerBase``: how its scene
keeps a lightmap's marker, and what of it a bake reads."""

import hashlib
import json
import os
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.diagnostics.uv_diag import UvDiagnostics
from mayatk.env_utils._env_utils import EnvUtils
from mayatk.mat_utils._mat_utils import MatUtils
from mayatk.node_utils._node_utils import NodeUtils

if TYPE_CHECKING:
    import numpy as np


class MayaLightmapHost(ptk.PureLightmapHost):
    """What the lightmap records ask of Maya (``ptk.LightmapHost``): a node is a
    transform's long name.

    The marker is a string attribute of the TRANSFORM, which is per instance, so every
    copy of a shared shape can hold its own atlas rect; commits that predate the move
    stamped the shape, and those are read and taken away too.
    """

    UV_SET: str = UvDiagnostics.LIGHTMAP_UV_SET
    MARKER: str = ptk.LightmapRecordsBase.LIGHTMAP_INFO_ATTR

    # ------------------------------------------------------------------ scene
    def store(self):
        from mayatk.node_utils.data_nodes import DataNodes

        return DataNodes

    def publish(self, spec, record, taken_back=()) -> Optional[str]:
        if cmds is None:
            return None
        from mayatk.env_utils.fbx_utils import FbxUtils

        return FbxUtils.publish_authored(
            {spec: record}, taken_back={spec: taken_back}
        ).published(spec)

    def undo_step(self, label: str, own: bool = True):
        """A chunk either way: Maya undoes a script's edits one by one."""
        return CoreUtils.undo_chunk(label)

    def at_rest(self):
        from mayatk.xform_utils._xform_utils import XformUtils

        return XformUtils.at_rest()

    def framed_probe(self, probe, unit=None) -> Tuple[Dict[str, Any], float]:
        """Its axes turned (``Units.upright``): the box's corners, then their min and
        max taken again. Its unit is the one it was committed in, which its numbers
        keep; an older record names none, and is in the working unit."""
        from mayatk.core_utils.units import Units

        out = dict(probe)
        if probe.get("position") is not None:
            out["position"] = Units.upright(list(probe["position"]))
        if probe.get("box"):
            corners = Units.upright([list(corner) for corner in probe["box"]])
            out["box"] = [
                [min(pair) for pair in zip(*corners)],
                [max(pair) for pair in zip(*corners)],
            ]
        return out, probe.get("unit_scale") or Units.metres_per("working")

    # ------------------------------------------------------------------ nodes
    def node(self, obj) -> Optional[str]:
        if cmds is None:
            return None
        transform = NodeUtils.get_transform_node(obj) or obj
        return (cmds.ls(str(transform), long=True) or [None])[0]

    def names(self) -> List[str]:
        return [] if cmds is None else cmds.ls(type="transform", long=True) or []

    def selected(self) -> List[str]:
        return [] if cmds is None else cmds.ls(selection=True, long=True) or []

    def meshes_under(self, objects=None) -> List[str]:
        from mayatk.mat_utils.texture_baker import TextureBaker

        return TextureBaker.resolve_meshes(objects, descendants=True)

    def hierarchy(self, node) -> List[str]:
        """The DAG path, NAMESPACES kept: Maya writes ``NS:leaf`` as the FBX's name for
        the node and a GLB keeps it, so one stripped of its namespace names no object of
        the file."""
        return [part for part in str(node).split("|") if part]

    def beneath(self, items, objects) -> List[str]:
        return list(filter(NodeUtils.at_or_beneath(self._long(objects)), items))

    def referenced(self, items) -> Dict[str, bool]:
        """One ``ls`` for them all: a ``referenceQuery`` each was the cost of every
        claims read. The marker of each can be written, as an edit of its reference."""
        names = sorted({str(n) for n in items if n})
        if cmds is None or not names:
            return {}
        return dict.fromkeys(cmds.ls(names, referencedNodes=True, long=True) or [], True)

    @staticmethod
    def _long(objects: Iterable[Any]) -> List[str]:
        """The long names of *objects*, none for none (``ls([])`` lists the scene)."""
        names = [str(o) for o in objects]
        return (cmds.ls(names, long=True) or []) if names else []

    # ---------------------------------------------------------------- markers
    def _marked_nodes(self, **only: Any) -> Set[str]:
        """The long name of every node that carries a marker, or of those of them *only*
        (``type=``, subtypes included) names.

        One attribute-scoped ``ls`` in place of a query on every transform and mesh: on a
        3k-transform scene the walk costs seconds, this costs milliseconds. Two of its
        flags are load-bearing:

        - ``recursive=True`` -- without it ``*`` matches the current namespace only, so
          every namespaced or REFERENCED marker is silently dropped (measured: 3 of 513
          lost on a probe scene).
        - ``long=True`` -- what the callers compare with. Both listings name a node by its
          first DAG path, so an instanced one compares equal; a short name would be
          ambiguous the moment two groups share a leaf name.
        """
        if cmds is None:
            return set()
        return set(
            cmds.ls(
                f"*.{self.MARKER}", objectsOnly=True, long=True, recursive=True, **only
            )
            or []
        )

    def _holds(self, node: str) -> bool:
        """Whether *node* itself carries a marker."""
        return bool(cmds.attributeQuery(self.MARKER, node=node, exists=True))

    def _text(self, node: str) -> str:
        """The marker on *node* itself, which carries one."""
        return cmds.getAttr(f"{node}.{self.MARKER}") or ""

    def _drop(self, node: str) -> None:
        """Delete the marker on *node* itself. ``RuntimeError`` when it will not go."""
        cmds.deleteAttr(f"{node}.{self.MARKER}")

    def markers(self, objects=None) -> List[Tuple[str, str]]:
        """The two homes only: a marker a script left on a material or a NURBS shape
        names no lightmap an engine could bind. A transform's is read off the node the
        one lookup named: resolving each name again was most of what an export of a
        thousand lightmapped objects took. A legacy shape marker reports under its first
        transform, one marked itself winning over it."""
        if cmds is None:
            return []
        marked = self._marked_nodes(type="transform")
        nodes = set(marked)
        for shape in self._marked_nodes(type="mesh"):  # legacy
            parents = cmds.listRelatives(shape, allParents=True, fullPath=True) or []
            node = parents[0] if parents else shape
            nodes.add((cmds.ls(node, long=True) or [node])[0])
        if objects is not None:
            nodes = self.beneath(nodes, objects)
        return [
            (node, self._text(node) if node in marked else (self.marker(node) or (node, ""))[1])
            for node in sorted(nodes)
        ]

    def marker(self, obj) -> Optional[Tuple[str, str]]:
        """The transform's, which wins when both homes hold one, or the shape's."""
        if cmds is None:
            return None
        for node in (self.node(obj) or str(obj), NodeUtils.get_shape(obj)):
            if node and self._holds(node):
                return node, self._text(node)
        return None

    def write_marker(self, holder, text: str) -> None:
        """``Attributes.set_attributes`` can't be used here: it omits the ``-type
        "string"`` flag, and Maya rejects a string ``setAttr`` without it. A marker on
        the transform takes the shape's away, or the publisher would count both."""
        if not self._holds(holder):
            cmds.addAttr(holder, longName=self.MARKER, dataType="string")
        cmds.setAttr(f"{holder}.{self.MARKER}", text, type="string")
        shape = NodeUtils.get_shape(holder)
        if shape and shape != holder and self._holds(shape):
            try:
                self._drop(shape)
            except RuntimeError:  # a referenced one stays, and the transform's wins
                pass

    def unmark(self, node) -> List[str]:
        """Every home the marker occupies: the transform's, and the one an older release
        left on a shape of it."""
        homes = (self.node(node), *NodeUtils.get_shapes(node, no_intermediate=False))
        cleared: List[str] = []
        for home in dict.fromkeys(filter(None, homes)):
            if not self._holds(home):
                continue
            try:
                self._drop(home)
                cleared.append(home)
            except RuntimeError as e:
                self._logger().warning("Could not clear lightmap marker on %s: %s", home, e)
        return cleared

    @staticmethod
    def _logger():
        """The records' log, which a panel shows."""
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        return LightmapRecords.logger

    # ------------------------------------------------------------- UVs, light
    def uv_sets(self, node) -> Optional[List[str]]:
        shape = NodeUtils.get_shape(node)
        if not shape or cmds.nodeType(shape) != "mesh":
            return None
        return list(dict.fromkeys(cmds.polyUVSet(shape, query=True, allUVSets=True) or []))

    def lightmap_set(self, node) -> Optional[str]:
        shape = NodeUtils.get_shape(node)
        return UvDiagnostics.find_lightmap_uv_set(shape) if shape else None

    def scale_uvs(self, node, uv_set: str, rect: Sequence[float], invert: bool = False) -> None:
        """Through a swap of the current set, which ``polyEditUV`` edits, put back
        after. ``polyUVSet -currentUVSet`` ignores a set the shape lacks, so the set is
        looked for first: measured, a legacy rect inverted over the live lightmap set,
        its bounds from 0..1 to -2..1.8."""
        shape = NodeUtils.get_shape(node)
        if uv_set not in (self.uv_sets(node) or ()):
            raise RuntimeError(f"{shape or node} has no UV set {uv_set!r}")
        sx, sy, ox, oy = (float(v) for v in rect)
        prev = (cmds.polyUVSet(shape, query=True, currentUVSet=True) or [None])[0]
        cmds.polyUVSet(shape, currentUVSet=True, uvSet=uv_set)
        uvs, origin = f"{shape}.map[*]", {"pivotU": 0.0, "pivotV": 0.0}
        try:
            if invert:
                cmds.polyEditUV(uvs, uValue=-ox, vValue=-oy, relative=True)
                cmds.polyEditUV(uvs, scaleU=1.0 / sx, scaleV=1.0 / sy, scale=True, **origin)
            else:
                cmds.polyEditUV(uvs, scaleU=sx, scaleV=sy, scale=True, **origin)
                cmds.polyEditUV(uvs, uValue=ox, vValue=oy, relative=True)
        finally:
            if prev and prev != uv_set:
                cmds.polyUVSet(shape, currentUVSet=True, uvSet=prev)

    def primary_material(self, obj, assigns: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """The shading group most faces of *obj* are in; one assigned to the whole
        object wins outright. *assigns*: ``MatUtils.get_shading_assignments(obj)``, when
        the caller already read it."""
        if assigns is None:
            assigns = MatUtils.get_shading_assignments(obj)
        if not assigns:
            return None
        return max(
            assigns.items(),
            key=lambda kv: float("inf") if kv[1] is None else len(kv[1]),
        )[0]

    def excluded(self) -> Set[str]:
        from mayatk.mat_utils.bake_sets import LightmapExcludeSet

        return set() if cmds is None else set(self._long(LightmapExcludeSet.meshes()))

    def isolated(self) -> List[Tuple[List[str], List[str]]]:
        from mayatk.mat_utils.bake_sets import LightmapIsolateSet

        if cmds is None:
            return []
        groups = [self._long(group) for group in LightmapIsolateSet.groups()]
        return list(zip(groups, LightmapIsolateSet.carried_by(groups)))

    def moving(self, names) -> Set[str]:
        from mayatk.xform_utils._xform_utils import XformUtils

        return set(XformUtils.moving(names))

    def states(self, names) -> Dict[str, Optional[Dict[str, Any]]]:
        from mayatk.xform_utils._xform_utils import XformUtils

        if cmds is None:
            return {}
        with XformUtils.at_rest():  # as the bake rendered it
            return {name: self._state(name) for name in names}

    def _state(self, obj: str) -> Optional[Dict[str, Any]]:
        """*obj*'s state, or ``None`` when it has no mesh.

        Read off the INSTANCE's shape path (an instanced mesh is one node under many
        transforms) through ``MFnMesh`` arrays: the object-space points and face-vertex
        lists (``ptk.BakeBaseline.signature``), the world box of those points under the
        instance's world matrix, and the lightmap UV set's UVs and face-UV lists.
        Moments, not a point hash: a ``.ma`` save keeps ~7 digits, and the baseline
        compares with tolerances that ride it out."""
        import maya.api.OpenMaya as om
        import numpy as np

        from mayatk.display_utils._display_utils import DisplayUtils

        try:
            shape = NodeUtils.get_shape(obj)
            if not shape:
                return None
            path = f"{obj}|{shape.rsplit('|', 1)[-1]}"
            selection = om.MSelectionList()
            selection.add(path)
            mesh = om.MFnMesh(selection.getDagPath(0))
            points = np.array(
                [(p.x, p.y, p.z) for p in mesh.getPoints(om.MSpace.kObject)],
                dtype=np.float64,
            ).reshape(-1, 3)
            counts, indices = mesh.getVertices()
            matrix = [
                float(v) for v in cmds.xform(obj, query=True, matrix=True, worldSpace=True)
            ]
            world = points @ np.array(matrix).reshape(4, 4)[:3, :3] + matrix[12:15]
            uv_set = UvDiagnostics.find_lightmap_uv_set(shape)
            layout = None
            if uv_set:
                us, vs = mesh.getUVs(uv_set)
                uv_counts, uv_ids = mesh.getAssignedUVs(uv_set)
                layout = ptk.BakeBaseline.signature(
                    np.column_stack([np.array(us), np.array(vs)]),
                    np.array(uv_counts),
                    np.array(uv_ids),
                    dims=2,
                )
            assigns = MatUtils.get_shading_assignments(obj) or {}
            materials = json.dumps(
                sorted([str(sg), faces] for sg, faces in assigns.items()),
                separators=(",", ":"),
            )
            return {
                "matrix": matrix,
                "bbox": [world.min(axis=0).tolist(), world.max(axis=0).tolist()]
                if len(world)
                else None,
                "geometry": ptk.BakeBaseline.signature(
                    points, np.array(counts), np.array(indices)
                ),
                "layout": layout,
                "materials": hashlib.blake2b(
                    materials.encode("utf-8"), digest_size=16
                ).hexdigest(),
                "group": self.primary_material(obj, assigns) or "",
                "rendered": bool(DisplayUtils.is_visible(path)),
            }
        except Exception as error:  # a participant unread is gone, never a raise
            self._logger().debug("Lightmap baseline: %s not read (%s).", obj, error)
            return None

    # ------------------------------------------------------------------ files
    def modules(self, node) -> List[str]:
        """The namespaces *node* sits in, the innermost first: a reference is one."""
        names = str(node).rsplit("|", 1)[-1].split(":")[:-1]
        return [":".join(names[:n]) for n in range(len(names), 0, -1)]

    def module_folders(self, module: str) -> Dict[str, str]:
        """Off ITS ``data_internal`` (``NS:data_internal``), where a module baked in its
        own scene records its maps, spelled from the MODULE's project. Creates nothing."""
        if cmds is None:
            return {}
        store, spec = self.store(), ptk.SceneRecords.LIGHTMAP_DIRS
        node = store.carriers_in(module).get(ptk.Scope.PRIVATE)
        plug = f"{node}.{spec.key}" if node else ""
        if not plug or not cmds.objExists(plug):
            return {}
        folders = spec.decode(cmds.getAttr(plug), {})
        if not isinstance(folders, dict):
            return {}
        try:
            module_file = cmds.referenceQuery(node, filename=True, withoutCopyNumber=True)
        except RuntimeError:
            module_file = ""  # imported, not referenced: no file to read it from
        base = store.project_root_of(module_file)
        return {
            str(key): ptk.FileUtils.resolve_portable_path(str(folder), base)
            for key, folder in folders.items()
            if folder
        }

    def resolved(self, folder: str, name: str) -> str:
        """From the scene's own project. A spelling written before that rule was
        relative to the SESSION's, and is read as a texture path is
        (``MatUtils.to_absolute``) when the first reading names no folder."""
        resolved = super().resolved(folder, name)
        if not folder or os.path.isdir(resolved):
            return resolved
        return os.path.dirname(MatUtils.to_absolute(os.path.join(folder, name or "_"))).replace(
            "\\", "/"
        )

    def texture_dirs(self) -> List[str]:
        """The workspace's texture folder and the scene's own folder."""
        return list(EnvUtils.texture_search_dirs())

    def output_dir(self, subdir: str) -> str:
        from mayatk.mat_utils.texture_baker import TextureBaker

        return TextureBaker.default_output_dir(subdir)

    def walk_root(self) -> str:
        return EnvUtils.get_env_info("sourceimages") or ""

    def find_files(self, names, root: str) -> List[str]:
        """The walk every Maya texture tool shares (its skip list, tile tokens)."""
        return MatUtils.find_texture_files(
            filenames=list(names), source_dir=root, recursive=True, quiet=True
        )

    def copy_files(self, sources, folder: str, mode: str, progress=None) -> List[Tuple[str, str]]:
        if not sources:
            return []
        tick = None
        if progress is not None:
            tick = lambda done, total, _name=None: progress(done, total) is not False  # noqa: E731
        return MatUtils.move_texture_files(
            found_files=list(sources),
            new_dir=folder,
            delete_old=mode == "move",
            progress_callback=tick,
        )

    def saved_project(self, target: str) -> Optional[str]:
        return self.store()._rebase_state().get("base")

    def read_map(self, path: str) -> "np.ndarray":
        import numpy as np

        from mayatk.mat_utils.texture_baker import TextureBaker

        img = TextureBaker._read_exr(path)
        if img is None:
            raise ValueError(f"cannot read lightmap {path!r}")
        img = np.asarray(img, dtype=np.float32)
        if img.ndim == 2:
            img = img[..., None]
        return img[..., :3] if img.shape[2] >= 3 else np.repeat(img[..., :1], 3, 2)

    def write_map(self, path: str, texels: "np.ndarray") -> None:
        from mayatk.light_utils.lightmap_baker.lightmap_baker import LightmapBaker

        LightmapBaker._write_lightmap_exr(path, texels)

    # --------------------------------------------------------------- transfer
    def transfer(self):
        from mayatk.uv_utils.texture_transfer import TextureTransfer

        return TextureTransfer

    def give_layout(self, source, uv_set: str, target) -> Optional[str]:
        from mayatk.uv_utils._uv_utils import UvUtils

        layout = UvUtils.export_uv_layout([source], uv_set=uv_set).get(source)
        if not layout:
            return None
        return UvUtils.apply_uv_layout({target: layout}, uv_set=self.UV_SET, quiet=True).get(target)
