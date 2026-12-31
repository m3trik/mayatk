# !/usr/bin/python
# coding=utf-8
"""Tests for mayatk.uv_utils.texture_combine (TextureCombine -- in-place combine).

What a combine is, what it records and when it writes over a file is pinned in pythontk
(``test_texture_combine``, ``test_combine_map``); these cover what the Maya adapter adds:
the scene read and written, the materials its results wear, instances, references, and
the lightmap consolidation. The law, **no face shows anything else after a restore**, is
measured here on Maya's own meshes, whatever was done to them since the combine.
"""

import base64
import contextlib
import functools
import json
import os
import random
import unittest
import zlib
from pathlib import Path
from unittest import mock

import numpy as np
import maya.cmds as cmds
import maya.api.OpenMaya as om
import maya.mel as mel
import pythontk as ptk
from PIL import Image

from base_test import MayaTkTestCase
from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
from mayatk.mat_utils.mat_manifest import MatManifest
from mayatk.uv_utils.texture_combine.texture_combine import TextureCombine
from mayatk.uv_utils.texture_transfer import TextureTransfer


class _Case(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        self._artifacts = ptk.TempArtifacts("texture_combine_test", policy="scoped")
        self.addCleanup(self._artifacts.cleanup)
        self.tmp = self._artifacts.dir_path()
        self.out_dir = os.path.join(self.tmp, "out").replace("\\", "/")

    # ------------------------------------------------------------ helpers
    def _image(self, name, rgb, size=32):
        path = os.path.join(self.tmp, name).replace("\\", "/")
        Image.fromarray(np.full((size, size, 3), rgb, np.uint8)).save(path)
        return path

    def _plane(self, name, x=0.0, uv_scale=1.0):
        plane = cmds.polyPlane(name=name, sx=1, sy=1, w=1, h=1, ch=False)[0]
        cmds.move(x, 0, 0, plane)
        if uv_scale != 1.0:
            cmds.polyEditUV(
                f"{plane}.map[*]", scaleU=uv_scale, scaleV=uv_scale, pivotU=0, pivotV=0
            )
        return cmds.ls(plane, long=True)[0]

    def _lambert(self, name, texture):
        mat = cmds.shadingNode("lambert", asShader=True, name=name)
        sg = cmds.sets(
            name=f"{name}SG", renderable=True, noSurfaceShader=True, empty=True
        )
        cmds.connectAttr(f"{mat}.outColor", f"{sg}.surfaceShader")
        f = cmds.shadingNode("file", asTexture=True, name=f"{name}_file")
        cmds.setAttr(f"{f}.fileTextureName", texture, type="string")
        cmds.connectAttr(f"{f}.outColor", f"{mat}.color")
        return mat, sg

    @staticmethod
    def _uvs(obj, uv_set="map1"):
        us, vs = TextureTransfer._mesh_fn(obj).getUVs(uv_set)
        return np.column_stack([np.asarray(us), np.asarray(vs)])

    @staticmethod
    def _corners(obj, uv_set="map1"):
        """The UV at each face corner, however they are numbered."""
        uvs, ids = TextureCombine.HOST.layout(obj, uv_set)
        return uvs[ids]

    def _wears(self, obj):
        """The material each face of *obj* wears."""
        names, worn = TextureTransfer.face_materials(obj)
        return [names[i] if i >= 0 else None for i in worn]

    def _combine(self, objects, **kwargs):
        kwargs.setdefault("map_size", 64)
        kwargs.setdefault("padding", 2)
        kwargs.setdefault("supersample", 1)
        kwargs.setdefault("output_dir", self.out_dir)
        kwargs.setdefault("name", "kit")
        kwargs.setdefault("sizing", "density")
        return TextureCombine().combine(objects, **kwargs)

    @staticmethod
    def _sample(path, uv):
        img = np.asarray(Image.open(path).convert("RGB"), dtype=np.float32)
        h, w = img.shape[:2]
        x = min(w - 1, int(uv[0] * w))
        y = min(h - 1, int((1.0 - uv[1]) * h))
        return img[y, x]

    def _saved(self, name="saved.ma"):
        """Save the scene and open it again."""
        path = os.path.join(self.tmp, name).replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(path, open=True, force=True)
        return path


class TestTheLaw(_Case):
    """No face shows anything else after a restore, on any channel."""

    #: What each channel's picture is made of, beside its material.
    CHANNELS = ("baseColor", "roughness", "metallic", "emission", "normal")
    #: Where all of them say the same: a color, and what turns with its island.
    LEAN = ("baseColor", "normal")
    #: Within this of 255, on each spot of a face.
    NEAR = 24

    def _pattern(self, material, channel, size=256):
        """A smooth picture unlike any other, whose every spot tells where it is."""
        name = f"{material}_{ptk.UvTransfer.CHANNEL_TOKENS[channel]}.png"
        path = os.path.join(self.tmp, name).replace("\\", "/")
        rng = np.random.default_rng(zlib.crc32(name.encode()))
        v, u = np.mgrid[0:size, 0:size] / size * 2 * np.pi
        phase, base = rng.uniform(0, 6, 3), rng.uniform(90, 165, 3)
        image = np.stack([np.sin(u * a + v * b + p) for (a, b), p in zip(((1, 0), (0, 1), (1, 2)), phase)], -1)
        if channel == "normal":
            image = np.dstack([image[..., :2] * 0.4, np.ones((size, size))])
            image = 127.5 + 127.5 * image / np.linalg.norm(image, axis=2, keepdims=True)
        elif channel in ("roughness", "metallic"):
            image = 128 + 80 * image[..., :1].repeat(3, 2)
        else:
            image = base + 80 * image
        Image.fromarray(np.clip(image, 0, 255).astype(np.uint8)).save(path)
        return path

    def _material(self, name, channels):
        shader = cmds.shadingNode("standardSurface", asShader=True, name=name)
        group = cmds.sets(name=f"{name}SG", renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.setAttr(f"{shader}.emission", 1)
        maps = {channel: self._pattern(name, channel) for channel in channels}
        self.assertEqual(MatManifest.restore(name, {"materials": {name: maps}}), len(maps))

    def _zoo(self, channels=CHANNELS):
        """Meshes of three materials: turned, overlapping, folded onto itself, face by
        face, an instance in another, closed ones."""
        for name in ("matA", "matB", "matC"):
            self._material(name, channels)
        rng = np.random.default_rng(5)
        for name, n, side, at, turn, group in (
            ("plain", 4, 0.3, (0.05, 0.05), 0, "matA"),
            ("turned", 4, 0.3, (0.2, 0.15), 20, "matA"),
            ("many", 5, 0.35, (0.1, 0.6), 0, "matB"),
            ("folded", 4, 0.3, (0.5, 0.1), 0, "matB"),
        ):
            obj = cmds.polyPlane(name=name, sx=n, sy=n, w=1, h=1, ch=False)[0]
            points = f"{obj}.map[*]"
            cmds.polyEditUV(points, scaleU=side, scaleV=side, pivotU=0, pivotV=0)
            cmds.polyEditUV(points, angle=turn, pivotU=0, pivotV=0)
            cmds.polyEditUV(points, u=at[0], v=at[1])
            cmds.delete(obj, ch=True)
            cmds.move(2 * rng.random(), 0, 3 * rng.random(), obj)
            cmds.sets(obj, e=True, forceElement=f"{group}SG")
        for face in range(25):
            cmds.sets(f"many.f[{face}]", e=True, forceElement=f"mat{rng.choice(list('ABC'))}SG")
        fn = TextureTransfer._mesh_fn("folded")
        us, vs = fn.getUVs()
        fn.setUVs([0.65 - abs(u - 0.65) for u in us], vs)
        cmds.sets([f"folded.f[{f}]" for f in range(16) if f % 4 > 1], e=True, forceElement="matCSG")
        cmds.instance("many", name="look")
        cmds.sets("|look", e=True, forceElement="matCSG")
        cube = cmds.polyCube(name="cube", ch=False)[0]
        cmds.sets(cube, e=True, forceElement="matCSG")
        ball = cmds.polySphere(name="ball", sx=16, sy=10, ch=False)[0]
        cmds.sets(ball, e=True, forceElement="matASG")
        return cmds.ls("plain", "turned", "many", "folded", "cube", "ball", long=True)

    def _shows(self, obj):
        """``(faces, spots, channels, 3)``: what each face of *obj* shows at spots of its
        largest triangle, a normal map's as the direction in the scene it stands for;
        nan where its material has no picture."""
        read = TextureCombine.HOST.read_mesh(obj)
        tri = np.asarray(read["uv_ids"])[read["tri_corners"]]
        uvs = read["uvs"][tri]
        _counts, verts = TextureTransfer._mesh_fn(obj).getVertices()
        at = np.asarray(TextureTransfer._mesh_fn(obj).getPoints(om.MSpace.kObject))[:, :3]
        at = at[np.asarray(verts)[read["tri_corners"]]]
        order = np.argsort(np.asarray(read["tri_area"]), kind="stable")
        largest = np.zeros(len(read["face_material"]), dtype=int)
        largest[read["tri_face"][order]] = order
        spots = np.array([(1, 1, 1), (3, 1, 1), (1, 3, 1), (1, 1, 3)]) / np.array([[3], [5], [5], [5]])
        out = np.full((len(largest), len(spots), len(self.CHANNELS), 3), np.nan)
        for i, material in enumerate(read["materials"]):
            on = np.flatnonzero(np.asarray(read["face_material"]) == i)
            maps = TextureTransfer.material_maps(material)
            where = np.einsum("sc,tcx->tsx", spots, uvs[largest[on]])
            for c, channel in enumerate(self.CHANNELS):
                if channel not in maps or not len(on):
                    continue
                shown = self._look(maps[channel], where)
                if channel == "normal":
                    edge, step = (np.diff(a[largest[on]], axis=1) for a in (at, uvs))
                    axes = np.linalg.pinv(step) @ edge  # where U and V go on the surface
                    axes /= np.linalg.norm(axes, axis=2, keepdims=True) + 1e-12
                    axes[np.linalg.cond(step) > 100] = 0  # a sliver has none to speak of
                    shown = np.einsum("tsk,tkx->tsx", shown[..., :2] - 127.5, axes)
                out[on, :, c] = shown
        return out

    @staticmethod
    @functools.lru_cache(maxsize=32)
    def _pixels(path, _written):
        return np.asarray(Image.open(path).convert("RGB"))

    @classmethod
    def _look(cls, path, uvs):
        """The picture at *path* read at *uvs*, bilinear, repeating."""
        image = cls._pixels(path, os.stat(path).st_mtime_ns)
        h, w = image.shape[:2]
        at = np.stack([uvs[..., 0] * w - 0.5, (1 - uvs[..., 1]) * h - 0.5], -1)
        low = np.floor(at).astype(int)
        part = at - low
        out = 0.0
        for dx in (0, 1):
            for dy in (0, 1):
                weight = np.abs(1 - dx - part[..., 0]) * np.abs(1 - dy - part[..., 1])
                out = out + weight[..., None] * image[(low[..., 1] + dy) % h, (low[..., 0] + dx) % w]
        return out

    @contextlib.contextmanager
    def _law(self, objects):
        """A block after which no face of *objects* shows anything else."""
        before = {obj: self._shows(obj) for obj in objects}
        yield
        for obj, was in before.items():
            now = self._shows(obj)
            np.testing.assert_array_equal(np.isnan(now), np.isnan(was), obj)
            off = np.nan_to_num(np.abs(now - was)).max(axis=(1, 3))
            worst = {c: off[:, i].max() for i, c in enumerate(self.CHANNELS)}
            self.assertLess(max(worst.values()), self.NEAR, f"{obj}: {worst}")

    def _meshes(self):
        shapes = cmds.ls(type="mesh", long=True, noIntermediate=True)
        return sorted({p for s in shapes for p in cmds.listRelatives(s, allParents=True, fullPath=True)})

    def test_a_combine_an_update_and_a_restore_change_no_face(self):
        objs = self._zoo()
        meshes = self._meshes()
        self.assertEqual(len(meshes), len(objs) + 1)
        before = {obj: (self._corners(obj), self._wears(obj)) for obj in meshes}
        with self._law(meshes):
            result = self._combine(objs, map_size=1024, padding=4, supersample=2)
        self.assertGreater(len(result["results"]), 1)  # the folded one's faces overlap
        self.assertEqual(set(result["maps"]), set(self.CHANNELS))
        for act in ("recombine", "update", "restore"):
            with self._law(meshes):
                getattr(TextureCombine(), act)("kit")
        for obj, (uvs, worn) in before.items():
            np.testing.assert_allclose(self._corners(obj), uvs, atol=1e-5)
            self.assertEqual(self._wears(obj), worn)
        self.assertEqual(TextureCombine.names(), [])

    # ------------------------------------------- what is done to one since
    def _fbx(self):
        cmds.loadPlugin("fbxmaya", quiet=True)
        path = os.path.join(self.tmp, "home.fbx").replace("\\", "/")
        cmds.select("|ball")
        mel.eval(f'FBXExport -f "{path}" -s')
        cmds.delete("|ball")
        mel.eval(f'FBXImport -f "{path}"')

    def _reordered(self):
        """The faces of the cube the other way round, UVs and vertices with them."""
        fn = TextureTransfer._mesh_fn("cube")
        counts, verts = (np.asarray(part) for part in fn.getVertices())
        us, vs = fn.getUVs("map1")
        _counts, ids = (np.asarray(part) for part in fn.getAssignedUVs("map1"))
        corners = np.arange(len(verts)).reshape(-1, 4)[::-1].ravel()
        data = om.MFnMeshData().create()
        made = om.MFnMesh()
        made.create(fn.getPoints(), counts.tolist(), verts[corners].tolist(), us, vs, parent=data)
        made.assignUVs(counts.tolist(), ids[corners].tolist())
        fn.copyInPlace(data)

    def _duplicated_material(self):
        shader = cmds.duplicate(self._wears("|ball")[0], upstreamNodes=True)[0]
        group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True)
        cmds.connectAttr(f"{shader}.outColor", f"{group}.surfaceShader")
        cmds.sets("|ball", e=True, forceElement=group)

    def _separated(self):
        one = cmds.polyUnite("|plain", "|cube", ch=False, name="one")[0]
        cmds.polySeparate(one, ch=False)

    #: ``{what: (how, whether every face goes back)}``
    EDITS = {
        "nothing": (lambda t: None, True),
        "renamed": (lambda t: [cmds.rename(f"|{o}", f"new_{o}") for o in ("ball", "cube")], True),
        "names exchanged": (
            lambda t: [cmds.rename(*p) for p in (("ball", "x"), ("cube", "ball"), ("x", "cube"))],
            True,
        ),
        "duplicated": (lambda t: cmds.duplicate("|ball", name="copy"), True),
        "duplicated, input connected": (lambda t: cmds.polyDuplicateAndConnect("|ball"), True),
        "instance made an object": (
            lambda t: (cmds.duplicate("|look", name="own"), cmds.delete("|look")),
            True,
        ),
        "united": (lambda t: cmds.polyUnite("|plain", "|cube", "|ball", ch=False), True),
        "united with history": (lambda t: cmds.polyUnite("|plain", "|cube"), True),
        "separated": (_separated, True),
        "faces deleted": (lambda t: cmds.delete("|ball.f[20:40]"), True),
        "extruded": (lambda t: cmds.polyExtrudeFacet("|ball.f[20:40]", ltz=0.2, ch=False), None),
        "reduced": (lambda t: cmds.polyReduce("|ball", p=50, ch=False), None),
        "beveled": (lambda t: cmds.polyBevel3("|cube", offset=0.1, segments=2, ch=False), None),
        "smoothed": (lambda t: cmds.polySmooth("|ball", ch=False), None),
        "mirrored": (lambda t: cmds.polyMirrorFace("|ball", ch=False), None),
        "hole closed": (
            lambda t: (cmds.delete("|ball.f[30:33]"), cmds.polyCloseBorder("|ball", ch=False)),
            None,
        ),
        "bridged": (
            lambda t: (
                cmds.delete("|cube.f[0]", "|cube.f[2]"),
                cmds.polyBridgeEdge("|cube", divisions=0, ch=False),
            ),
            None,
        ),
        "triangulated": (lambda t: cmds.polyTriangulate("|ball", ch=False), True),
        "flipped": (lambda t: cmds.polyNormal("|ball", normalMode=0, ch=False), True),
        "reordered": (_reordered, True),
        "vertices merged": (lambda t: cmds.polyMergeVertex("|ball", d=0.2, ch=False), None),
        "moved": (lambda t: cmds.polyEditUV("|ball.map[*]", u=0.1), None),
        "scaled": (
            lambda t: cmds.polyEditUV("|ball.map[*]", su=0.9, sv=0.9, pu=0.5, pv=0.5),
            None,
        ),
        "moved by a tile": (lambda t: cmds.polyEditUV("|ball.map[*]", u=1, v=-2), True),
        "automatic UVs": (lambda t: cmds.polyAutoProjection("|ball.f[*]", ch=False), None),
        "laid out": (lambda t: cmds.polyMultiLayoutUV("|ball", lm=1, sc=1, ps=0.2), None),
        # Without its history, Maya takes the material off faces that were given one by one.
        "sewn": (lambda t: cmds.polyMapSewMove("|ball.e[*]"), None),
        "cut": (lambda t: cmds.polyMapCut("|ball.e[0:60]", ch=False), True),
        "unfolded": (lambda t: cmds.unfold("|ball.map[*]"), None),
        "home from an FBX": (_fbx, True),
        "material duplicated": (_duplicated_material, True),
    }

    def test_whatever_was_done_since_a_restore_changes_no_face(self):
        self._combine(self._zoo(self.LEAN), map_size=1024, padding=4, supersample=1)
        path = self._saved()
        for what, (edit, whole) in self.EDITS.items():
            with self.subTest(what):
                cmds.file(path, open=True, force=True)
                edit(self)
                meshes = self._meshes()
                with self._law(meshes):
                    TextureCombine().restore("kit")
                left = {o for o in meshes for m in self._wears(o) if m and not m.startswith("mat")}
                if whole:
                    self.assertEqual((left, TextureCombine.names()), (set(), []))
                else:
                    self.assertLessEqual(left, {"|ball", "|cube", *self._meshes()} - {"|plain", "|turned"})
                self.assertEqual(bool(left), bool(TextureCombine.names()))
                print(f"  {what}: left {sorted(left)}")

    def test_an_update_after_each_edit_changes_no_face(self):
        """What is left keeps the layout and the picture it shows."""
        self._combine(self._zoo(self.LEAN), map_size=1024, padding=4, supersample=1)
        path = self._saved()
        pictures = {p: Path(p).read_bytes() for p in Path(self.out_dir).glob("*.png")}
        for what in ("moved", "smoothed", "united", "home from an FBX", "material duplicated"):
            with self.subTest(what):
                for file, held in pictures.items():
                    file.write_bytes(held)
                cmds.file(path, open=True, force=True)
                self.EDITS[what][0](self)
                meshes = self._meshes()
                for act in ("update", "restore"):
                    with self._law(meshes):
                        getattr(TextureCombine(), act)("kit")

    # ------------------------------------------------- edits and acts at random
    SEEDS = range(2)

    def _edit(self, rng):
        """One edit of one mesh, or two, picked at random: what it was."""
        obj, other = rng.choice(self._meshes()), rng.choice(self._meshes())
        alone = len(cmds.ls(obj, dag=True, shapes=True, noIntermediate=True, allPaths=True)) == 1
        alone = alone and len(TextureCombine.HOST.sharing(obj)) == 1
        faces = cmds.polyEvaluate(obj, face=True)
        picked = f"{obj}.f[{min(1 + rng.randrange(faces), faces - 1)}:{faces - 1}]"
        held = [m for m in ("matA", "matB", "matC") if cmds.objExists(f"{m}SG")]
        edits = {
            "duplicate": lambda: cmds.duplicate(obj),
            "instance": lambda: cmds.instance(obj),
            "rename": lambda: cmds.rename(obj, f"renamed{rng.randrange(99)}"),
            "delete": lambda: len(self._meshes()) > 4 and cmds.delete(obj),
            "moved": lambda: cmds.polyEditUV(f"{obj}.map[*]", u=0.1),
            "tile": lambda: cmds.polyEditUV(f"{obj}.map[*]", u=1, v=-2),
            "source": lambda: held and cmds.sets(picked, e=True, forceElement=f"{rng.choice(held)}SG"),
        }
        if alone:  # Maya itself loses what an instance wears face by face
            edits.update(
                {
                    "faces deleted": lambda: faces > 4 and cmds.delete(picked),
                    "smoothed": lambda: faces < 300 and cmds.polySmooth(obj, ch=False),
                    "triangulated": lambda: cmds.polyTriangulate(obj, ch=False),
                    "extruded": lambda: cmds.polyExtrudeFacet(picked, ltz=0.1, ch=False),
                    "cut": lambda: cmds.polyMapCut(f"{obj}.e[0:9]", ch=False),
                }
            )
            if other != obj and len(TextureCombine.HOST.sharing(other)) == 1:
                edits["united"] = lambda: cmds.polyUnite(obj, other, ch=False)
        what = rng.choice(sorted(edits))
        edits[what]()
        return f"{what} {obj}"

    def test_whatever_is_done_in_any_order_no_act_changes_what_a_face_shows(self):
        self._combine(self._zoo(self.LEAN), map_size=1024, padding=4, supersample=1)
        path = self._saved()
        pictures = {p: Path(p).read_bytes() for p in Path(self.out_dir).glob("*.png")}
        for seed in self.SEEDS:
            done = []
            with self.subTest(seed=seed, done=done):
                for file, held in pictures.items():
                    file.write_bytes(held)
                cmds.file(path, open=True, force=True)
                rng = random.Random(seed)
                for act in [*rng.choices(("update", "recombine", "restore"), k=4), "restore"]:
                    done += [self._edit(rng), self._edit(rng), act]
                    if not TextureCombine.names():
                        break
                    with self._law(self._meshes()), contextlib.suppress(ValueError):
                        getattr(TextureCombine(log_level="ERROR"), act)("kit")


class TestTextureCombine(_Case):
    def setUp(self):
        super().setUp()
        self.red = self._image("red.png", (255, 0, 0))
        self.blue = self._image("blue.png", (0, 0, 255))

    def _scene(self):
        """Two materials; plane A2 is a stacked copy of A1 (same UVs)."""
        a1, a2 = self._plane("A1", 0), self._plane("A2", 2)
        b = self._plane("B", 4)
        _, sg_a = self._lambert("matA", self.red)
        _, sg_b = self._lambert("matB", self.blue)
        cmds.sets([a1, a2], e=True, forceElement=sg_a)
        cmds.sets(b, e=True, forceElement=sg_b)
        return a1, a2, b

    def _strip(self, name, colors, us=(0.0, 0.3, 0.6, 0.9)):
        """Three quads in a row, one UV island: a face of each of *colors*
        (``"A"`` red, ``"B"`` blue), its columns of points at *us*."""
        obj = cmds.polyPlane(name=name, sx=3, sy=1, w=3, h=1, ch=False)[0]
        for i in range(8):
            cmds.polyEditUV(
                f"{obj}.map[{i}]", u=us[i % 4], v=0.3 * (i // 4), relative=False
            )
        for face, color in enumerate(colors):
            cmds.sets(f"{obj}.f[{face}]", e=True, forceElement=f"mat{color}SG")
        return cmds.ls(obj, long=True)[0]

    def _colors(self, obj):
        """What each face of a strip reads from the map of the material it
        wears, spelled as :meth:`_strip` takes it."""
        fn, uvs, out = TextureTransfer._mesh_fn(obj), self._uvs(obj), ""
        for face, material in enumerate(self._wears(obj)):
            ids = [fn.getPolygonUVid(face, i, "map1") for i in range(4)]
            path = TextureTransfer.material_maps(material)["baseColor"]
            r, _g, b = self._sample(path, uvs[ids].mean(0))
            out += "A" if r > 200 and b < 60 else "B" if b > 200 and r < 60 else "?"
        return out

    # -------------------------------------------------------------- tests
    def test_combine_in_place_one_material_stacks_kept(self):
        a1, a2, b = self._scene()
        sets_before = cmds.polyUVSet(a1, query=True, allUVSets=True)
        result = self._combine([a1, a2, b])

        mats = {TextureTransfer.face_materials(o)[0][0] for o in (a1, a2, b)}
        self.assertEqual(len(mats), 1, mats)
        self.assertEqual(cmds.polyUVSet(a1, query=True, allUVSets=True), sets_before)
        self.assertEqual(len(cmds.ls(type="mesh")), 3)  # nothing duplicated
        ua1, ua2, ub = self._uvs(a1), self._uvs(a2), self._uvs(b)
        np.testing.assert_allclose(ua1, ua2, atol=1e-6)  # the stack stays stacked
        for u in (ua1, ub):
            self.assertTrue((u >= -1e-6).all() and (u <= 1 + 1e-6).all())
        apart = (ua1.max(0) <= ub.min(0) + 1e-6).any() or (
            ub.max(0) <= ua1.min(0) + 1e-6
        ).any()
        self.assertTrue(apart, "the two materials' islands overlap")
        color = result["maps"]["baseColor"]
        self.assertGreater(self._sample(color, ua1.mean(0))[0], 200)  # red
        self.assertGreater(self._sample(color, ub.mean(0))[2], 200)  # blue
        self.assertEqual(TextureCombine.names(), ["kit"])
        self.assertEqual(TextureCombine.owner([b]), "kit")

    def test_restore_is_exact(self):
        a1, a2, b = self._scene()
        before = {o: self._uvs(o).astype(np.float32) for o in (a1, a2, b)}
        self._combine([a1, a2, b])
        restored = TextureCombine().restore("kit")
        self.assertEqual(set(restored), {a1, a2, b})
        for o in (a1, a2, b):
            np.testing.assert_allclose(self._uvs(o), before[o], atol=1e-7)
        self.assertEqual(TextureTransfer.face_materials(a1)[0], ["matA"])
        self.assertEqual(TextureTransfer.face_materials(b)[0], ["matB"])
        self.assertEqual(TextureCombine.names(), [])

    def test_recombine_reads_a_revised_source_into_the_same_layout(self):
        a1, a2, b = self._scene()
        result = self._combine([a1, a2, b])
        layout = self._uvs(a1)
        self.assertEqual(TextureCombine.stale("kit"), [])
        os.utime(self.red, None)
        self._image("red.png", (0, 255, 0))  # the source revised: now green
        self.assertIn(self.red, TextureCombine.stale("kit"))

        again = TextureCombine().recombine("kit")
        np.testing.assert_allclose(self._uvs(a1), layout, atol=1e-7)
        self.assertEqual(again["maps"]["baseColor"], result["maps"]["baseColor"])
        self.assertGreater(
            self._sample(again["maps"]["baseColor"], layout.mean(0))[1], 200
        )
        self.assertEqual(TextureCombine.stale("kit"), [])

    def test_a_source_given_another_map_is_told_from_one_its_name_was_taken_of(self):
        green = self._image("green.png", (0, 255, 0))

        def given():
            node = cmds.listConnections("matB.color", type="file")[0]
            cmds.setAttr(f"{node}.fileTextureName", green, type="string")

        def taken():
            cmds.delete("matB")
            self._lambert("matB", green)

        for act, said in (
            (given, "matB reads other maps than it was combined from: painted from green.png."),
            (taken, "matB is another material, which took the name of the one combined: painted from green.png."),
        ):
            with self.subTest(act.__name__):
                cmds.file(new=True, force=True)
                self._combine(self._scene())
                self._saved()  # the UUID a material has outlives the session
                act()
                engine = TextureCombine()
                with mock.patch.object(engine.logger, "warning") as warned:
                    engine.recombine("kit")
                self.assertEqual([call.args[0] for call in warned.call_args_list], [said])
                self.assertEqual(TextureCombine.stale("kit"), [])

    def test_a_source_map_gone_from_disk_is_not_painted_over(self):
        a1, a2, b = self._scene()
        maps = self._combine([a1, a2, b])["maps"]
        shown = [self._sample(maps["baseColor"], self._uvs(o).mean(0)) for o in (a1, b)]
        packed, held = self._uvs(b), open(maps["baseColor"], "rb").read()
        os.remove(self.blue)
        with self.assertRaisesRegex(ValueError, "matB reads blue.png, not on disk"):
            TextureCombine().update("kit")
        np.testing.assert_array_equal(self._uvs(b), packed)
        self.assertEqual(open(maps["baseColor"], "rb").read(), held)
        again = TextureCombine().recombine("kit")
        self.assertEqual(again["left"], ["matB reads blue.png, not on disk"])
        now = [self._sample(again["maps"]["baseColor"], self._uvs(o).mean(0)) for o in (a1, b)]
        np.testing.assert_allclose(now, shown, atol=2)

    def test_an_atlas_an_image_plane_shows_is_not_painted_over(self):
        a1, a2, b = self._scene()
        path = self._combine([a1, a2, b])["maps"]["baseColor"]
        cmds.imagePlane(fileName=path)
        held = open(path, "rb").read()
        made = TextureCombine().update("kit", padding=9)["maps"]["baseColor"]
        self.assertNotEqual(made, path)
        self.assertEqual(open(path, "rb").read(), held)

    def test_an_atlas_a_light_reads_is_not_painted_over(self):
        a1, a2, b = self._scene()
        path = self._combine([a1, a2, b])["maps"]["baseColor"]
        node = cmds.shadingNode("file", asTexture=True)
        cmds.setAttr(f"{node}.fileTextureName", path, type="string")
        held = open(path, "rb").read()
        light = cmds.ls(cmds.shadingNode("areaLight", asLight=True), dag=True, shapes=True)[0]
        cmds.connectAttr(f"{node}.outColor", f"{light}.color")
        made = TextureCombine().update("kit", padding=9)["maps"]["baseColor"]
        self.assertNotEqual(made, path)
        self.assertEqual(open(path, "rb").read(), held)

    def test_a_tiled_source_is_refused(self):
        a1, a2, b = self._scene()
        node = cmds.ls(cmds.listHistory("matB"), type="file")[0]
        place = cmds.shadingNode("place2dTexture", asUtility=True)
        cmds.connectAttr(f"{place}.repeatUV", f"{node}.repeatUV", force=True)
        cmds.connectAttr(f"{place}.outUV", f"{node}.uvCoord", force=True)
        cmds.setAttr(f"{place}.repeatU", 3)
        packed = self._uvs(b)
        with self.assertRaisesRegex(ValueError, "matB reads blue.png, tiled or moved by a node"):
            self._combine([a1, a2, b])
        np.testing.assert_array_equal(self._uvs(b), packed)
        cmds.setAttr(f"{place}.repeatU", 1)
        self._combine([a1, a2, b])

    def test_an_update_that_fails_leaves_the_set_it_was(self):
        a1, a2, b = self._scene()
        self._combine([a1, a2, b])
        before, packed = TextureCombine.HOST.numbered(), self._uvs(b)
        groups = cmds.ls(type="shadingEngine")
        with mock.patch.object(type(TextureCombine.HOST), "save_records", side_effect=OSError("full")):
            with self.assertRaisesRegex(OSError, "full"):
                TextureCombine().update("kit", padding=9)
        self.assertEqual(TextureCombine.HOST.numbered(), before)
        self.assertEqual(cmds.ls(type="shadingEngine"), groups)
        np.testing.assert_allclose(self._uvs(b), packed, atol=1e-6)
        self.assertEqual([self._wears(o) for o in (a1, a2, b)], [["kit"]] * 3)
        TextureCombine().update("kit", padding=9)
        self.assertEqual((list(TextureCombine.HOST.numbered()), cmds.ls("kit*_replaced*")), (["kit"], []))
        self.assertEqual(TextureCombine().restore("kit"), [a1, a2, b])

    def test_material_row_scales_that_material(self):
        a1, _, b = self._scene()
        self._combine(
            [a1, b], rows=[{"kind": "material", "target": "matB", "scale": 0.5}]
        )
        span_a = np.ptp(self._uvs(a1), axis=0).max()
        span_b = np.ptp(self._uvs(b), axis=0).max()
        self.assertAlmostEqual(span_b / span_a, 0.5, delta=0.02)

    def test_proportional_keeps_a_materials_own_ratios(self):
        a1 = self._plane("A1", 0)
        a2 = self._plane("A2", 2, uv_scale=0.5)  # half the texels, same surface
        b = self._plane("B", 4)
        _, sg_a = self._lambert("matA", self.red)
        _, sg_b = self._lambert("matB", self.blue)
        cmds.sets([a1, a2], e=True, forceElement=sg_a)
        cmds.sets(b, e=True, forceElement=sg_b)
        self._combine([a1, a2, b], sizing="proportional")
        ratio = (
            np.ptp(self._uvs(a2), axis=0).max() / np.ptp(self._uvs(a1), axis=0).max()
        )
        self.assertAlmostEqual(ratio, 0.5, delta=0.02)

    def test_instances_all_receive_the_material(self):
        a1, _, b = self._scene()
        inst = cmds.instance(a1, name="A1_inst")[0]
        inst = cmds.ls(inst, long=True)[0]
        self._combine([a1, b])  # the instance is not picked
        mats = {TextureTransfer.face_materials(o)[0][0] for o in (a1, inst, b)}
        self.assertEqual(len(mats), 1)

    def test_one_undo_takes_an_update_back(self):
        """Restore + re-combine are ONE step: Ctrl+Z returns the combine as it
        was, not the restored originals."""
        a1, _, b = self._scene()
        self._combine([a1, b])
        combined = self._uvs(b)
        TextureCombine().update(
            "kit", rows=[{"kind": "material", "target": "matB", "scale": 0.5}]
        )
        cmds.undo()
        np.testing.assert_allclose(self._uvs(b), combined, atol=1e-6)
        self.assertEqual(TextureCombine.names(), ["kit"])
        # No undo takes back a file: a re-combine writes that layout's maps again.
        maps = TextureCombine().recombine("kit")["maps"]["baseColor"]
        np.testing.assert_allclose(self._uvs(b), combined, atol=1e-6)
        self.assertGreater(self._sample(maps, self._uvs(a1).mean(0))[0], 200)
        self.assertGreater(self._sample(maps, self._uvs(b).mean(0))[2], 200)

    def test_restore_gives_a_source_material_back_its_shading_group(self):
        """A clean-up deletes the shading group no face wears; the faces kept
        the combined material, and nothing said so."""
        a1, _, b = self._scene()
        self._combine([a1, b])
        cmds.delete("matBSG")
        self.assertTrue(cmds.objExists("matB"))
        TextureCombine().restore("kit")
        self.assertEqual(TextureTransfer.face_materials(b)[0], ["matB"])
        self.assertEqual(TextureTransfer.face_materials(a1)[0], ["matA"])

    def test_a_restore_with_the_reference_unloaded_keeps_the_record(self):
        """Its meshes are not in the scene: a restore put nothing back and
        dropped the record of all of them."""
        self._scene()
        cmds.delete("A2")
        path = os.path.join(self.tmp, "kit_ref.ma").replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(path, reference=True, namespace="r")
        meshes = cmds.ls("r:A1", "r:B", long=True)
        before = {o: self._uvs(o).astype(np.float32) for o in meshes}
        self._combine(meshes)
        node = cmds.referenceQuery(path, referenceNode=True)
        cmds.file(unloadReference=node)
        self.assertEqual(TextureCombine().restore("kit"), [])
        self.assertEqual(TextureCombine.names(), ["kit"])
        cmds.file(loadReference=node)
        self.assertEqual(self._wears(meshes[1]), ["kit"])
        self.assertEqual(set(TextureCombine().restore("kit")), set(meshes))
        for o in meshes:
            np.testing.assert_allclose(self._uvs(o), before[o], atol=1e-6)
        self.assertEqual([self._wears(o) for o in meshes], [["r:matA"], ["r:matB"]])
        self.assertEqual(TextureCombine.names(), [])

    def test_a_surface_that_wears_the_material_is_left_and_named(self):
        """A NURBS surface was read as a mesh: every act on the set raised."""
        a1, a2, b = self._scene()
        before = {o: self._uvs(o) for o in (a1, a2, b)}
        path = self._combine([a1, a2, b])["maps"]["baseColor"]
        surface = cmds.ls(cmds.sphere(name="nu", ch=False)[0], long=True)[0]
        cmds.sets(surface, e=True, forceElement=cmds.listConnections("kit", type="shadingEngine")[0])
        engine, said = TextureCombine(), [TextureCombine.ELSEWHERE.format("kit")]
        self.assertEqual(engine.skipped("kit"), said)
        held = open(path, "rb").read()
        made = engine.update("kit", padding=4)
        self.assertEqual(made["left"], said)
        self.assertNotEqual(made["material"], "kit")
        self.assertEqual(open(path, "rb").read(), held)
        self.assertIn(surface, TextureTransfer._wearers("kit"))
        self.assertEqual(set(engine.restore("kit")), {a1, a2, b})
        for o, uvs in before.items():
            np.testing.assert_allclose(self._uvs(o), uvs, atol=1e-6)
        self.assertEqual(TextureCombine.names(), ["kit"])
        cmds.delete(surface)
        engine.restore("kit")
        self.assertEqual(TextureCombine.names(), [])

    def test_a_locked_leftover_is_written_beside(self):
        """Locked, it is the person's to keep: the next combine of its name takes another."""
        a1, a2, b = self._scene()
        path = self._combine([a1, a2, b])["maps"]["baseColor"]
        TextureCombine().restore("kit")
        cmds.lockNode("kit", lock=True)
        held = open(path, "rb").read()
        self.assertNotEqual(self._combine([a1, a2, b])["material"], "kit")
        self.assertEqual(open(path, "rb").read(), held)
        self.assertEqual(cmds.ls("matC*"), [])
        cmds.lockNode("kit", lock=False)

    def test_an_update_of_a_locked_material_is_written_beside_it(self):
        """Refused by Maya halfway, it left the copy the new one was to be made of."""
        a1, a2, b = self._scene()
        path = self._combine([a1, a2, b])["maps"]["baseColor"]
        cmds.lockNode("kit", lock=True)
        held, materials = open(path, "rb").read(), set(cmds.ls(materials=True))
        for padding in (3, 4):
            made = TextureCombine().update("kit", padding=padding)
            self.assertEqual((made["left"], cmds.objExists("kit")), ([], True))
            self.assertEqual(set(cmds.ls(materials=True)) - materials, {made["material"]})
        self.assertEqual(open(path, "rb").read(), held)
        self.assertEqual(set(TextureCombine().restore("kit")), {a1, a2, b})
        self.assertEqual(TextureCombine.names(), [])
        cmds.lockNode("kit", lock=False)

    def test_an_instance_gets_back_the_materials_of_its_own(self):
        """An instance may wear other materials than its shape's first: a
        restore gave it the first's."""
        a1, _, b = self._scene()
        inst = cmds.ls(cmds.instance(a1, name="A1_inst")[0], long=True)[0]
        cmds.sets(inst, e=True, forceElement="matBSG")
        result = self._combine([a1, b])
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual([self._colors(o) for o in (a1, inst)], ["A", "B"])
        TextureCombine().recombine("kit")
        self.assertEqual([self._colors(o) for o in (a1, inst)], ["A", "B"])
        inst = cmds.ls(cmds.parent(inst, cmds.group(empty=True, name="grp")), long=True)[0]
        self.assertEqual(set(TextureCombine().restore("kit")), {a1, inst, b})
        self.assertEqual([self._wears(o) for o in (a1, inst)], [["matA"], ["matB"]])

    def test_an_instance_given_a_material_since_keeps_its_look(self):
        """It shares the UVs a restore moves, and shows its material there: the shape
        is left until the instance shows the combine again, or nothing."""
        a1, _, b = self._scene()
        inst = cmds.ls(cmds.instance(a1, name="A1_inst")[0], long=True)[0]
        self._combine([a1, b])
        gold, group = self._lambert("gold", self.blue)
        cmds.sets(inst, e=True, forceElement=group)
        held = self._uvs(a1)
        [said] = TextureCombine.skipped("kit")
        self.assertIn("A1: 1 of its faces are in one UV island with faces that wear another", said)
        for act in ("recombine", "update", "restore"):
            result = getattr(TextureCombine(), act)("kit")
            self.assertEqual([self._wears(o) for o in (a1, inst)], [["kit"], ["gold"]])
            np.testing.assert_array_equal(self._uvs(a1), held)
        self.assertEqual((result, TextureCombine.names()), ([b], ["kit"]))
        cmds.delete("gold_file")  # it shows no picture any more
        self.assertEqual(TextureCombine().restore("kit"), [a1, inst])
        self.assertEqual([self._wears(o) for o in (a1, inst)], [["matA"], ["gold"]])

    def test_an_asset_referenced_twice_is_two_meshes(self):
        """Its shape has one UUID in both: a combine of one was restored onto
        the other, and a combine of both was refused."""
        self._plane("P")
        self._lambert("matA", self.red)
        cmds.sets("P", e=True, forceElement="matASG")
        path = os.path.join(self.tmp, "asset.ma").replace("\\", "/")
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)

        def refer(*namespaces):
            cmds.file(new=True, force=True)
            for namespace in namespaces:
                cmds.file(path, reference=True, namespace=namespace)
            return [f"|{namespace}:P" for namespace in namespaces]

        one, two = refer("one", "two")
        cmds.polyEditUV(f"{one}.map[*]", scaleU=0.5, scaleV=0.5)
        other, before = self._uvs(one), self._uvs(two)
        self._combine([two])
        self.assertIsNone(TextureCombine.owner([one]))
        self.assertEqual(TextureCombine.members("kit"), [two])
        self.assertEqual(TextureCombine().restore("kit"), [two])
        np.testing.assert_array_equal(self._uvs(one), other)
        np.testing.assert_allclose(self._uvs(two), before, atol=1e-6)
        self.assertEqual([self._wears(o) for o in (one, two)], [["one:matA"], ["two:matA"]])

        # Recorded while it was the only one, then its asset came in again.
        [two] = refer("two")
        self._combine([two])
        cmds.file(path, reference=True, namespace="one")
        self.assertIsNone(TextureCombine.owner([one]))
        self.assertEqual(TextureCombine().restore("kit"), [two])
        self.assertEqual([self._wears(o) for o in (one, two)], [["one:matA"], ["two:matA"]])

        both = refer("one", "two")
        self._combine(both)
        self.assertEqual(TextureCombine.members("kit"), both)
        self.assertEqual(set(TextureCombine().restore("kit")), set(both))
        for obj in both:
            np.testing.assert_allclose(self._uvs(obj), before, atol=1e-6)

    def test_a_set_is_found_again_in_a_referenced_and_an_imported_scene(self):
        """By its picture, as the record stays in the scene that combined it."""
        a1, _, b = self._scene()
        self._combine([a1, b])
        path = self._saved()
        entry = json.loads(json.dumps(TextureCombine.HOST.load_records()))
        for how in ({"reference": True}, {"i": True}):
            with self.subTest(how=how):
                cmds.file(new=True, force=True)
                cmds.file(path, namespace="k", **how)
                self.assertEqual(TextureCombine.members("kit"), [])
                TextureCombine.HOST.save_records(entry)
                there = ["|k:A1", "|k:B"]
                self.assertEqual(TextureCombine.members("kit"), there)
                # Its sources are the other file's, under names of their own: found
                # by the maps they read, never the scene's own of the plain name.
                self._lambert("matA", self._image("green.png", (0, 255, 0)))
                self.assertEqual(TextureCombine.skipped("kit"), [])
                self.assertEqual(TextureCombine().restore("kit"), there)
                self.assertEqual([self._wears(o) for o in there], [["k:matA"], ["k:matB"]])

    def test_a_mesh_of_a_save_older_than_the_updates_is_left_and_named(self):
        """The updates of a scene saved under another name write beside what the older shows."""
        for how in ({"reference": True}, {"i": True}):
            with self.subTest(how=how):
                cmds.file(new=True, force=True)
                a1, _, b = self._scene()
                self._combine([a1, b], output_dir=f"{self.out_dir}/{[*how][0]}")
                older = self._saved("older.ma")
                self._saved("newer.ma")
                for padding in (3, 4):
                    TextureCombine().update("kit", padding=padding)
                cmds.file(older, namespace="old", **how)
                there = ["|old:A1", "|old:B"]
                shown = {o: self._uvs(o) for o in there}
                said = [f"{o[1:]} {TextureCombine.UNSURE.format('old:kit')}" for o in there]
                self.assertEqual(TextureCombine.skipped("kit"), said)
                self.assertEqual(TextureCombine().update("kit")["left"], said)
                self.assertEqual(set(TextureCombine().restore("kit")), {a1, b})
                self.assertEqual(TextureCombine.skipped("kit"), said)
                for o, uvs in shown.items():
                    np.testing.assert_array_equal(self._uvs(o), uvs)
                    self.assertEqual(self._wears(o), ["old:kit"])

    def test_the_layout_is_written_on_the_material_and_nothing_on_a_mesh(self):
        a1, a2, b = self._scene()
        shapes = cmds.listRelatives(a1, a2, b, shapes=True, fullPath=True)
        held = [cmds.listAttr(o, userDefined=True) for o in shapes]
        self._combine([a1, a2, b], assign_shader_type="standard_surface")
        [layout] = TextureCombine.HOST.load_records()[0]["layouts"]
        self.assertEqual(TextureCombine.HOST.numbered(), {"kit": f"{layout['number']}.0"})
        self.assertEqual(cmds.nodeType("kit"), "standardSurface")
        self.assertEqual([cmds.listAttr(o, userDefined=True) for o in shapes], held)
        # A copy of what shows a layout shows none once it is another run's result.
        TextureTransfer(log_level="ERROR").transfer(
            [b], [a1], assign=True, assign_from="source", output_dir=self.out_dir, size=16
        )
        self.assertEqual(set(TextureCombine.HOST.numbered()), {"kit"})

    def test_an_undo_takes_the_materials_and_the_record_back_together(self):
        """Of a combine and of a restore, the scene saved and opened between."""
        a1, _, b = self._scene()
        before = [self._uvs(o).astype(np.float32) for o in (a1, b)]
        self._combine([a1, b])
        cmds.undo()
        self.assertEqual((TextureCombine.names(), TextureCombine.HOST.numbered()), ([], {}))
        cmds.redo()
        self.assertEqual(TextureCombine.members("kit"), [a1, b])
        self._saved()
        packed = [self._uvs(o) for o in (a1, b)]
        self.assertEqual(TextureCombine().restore("kit"), [a1, b])
        self.assertEqual(TextureCombine.names(), [])
        cmds.undo()
        self.assertEqual(TextureCombine.members("kit"), [a1, b])
        for obj, was in zip((a1, b), packed):
            np.testing.assert_allclose(self._uvs(obj), was, atol=1e-6)
        self._saved()
        self.assertEqual(TextureCombine().restore("kit"), [a1, b])
        for obj, was in zip((a1, b), before):
            np.testing.assert_allclose(self._uvs(obj), was, atol=1e-6)

    def test_a_uv_set_renamed_since_is_the_one_restored(self):
        """And one made since under the old name is not written over."""
        a1, _, b = self._scene()
        before = self._corners(b)
        self._combine([a1, b])
        cmds.polyUVSet(b, rename=True, uvSet="map1", newUVSet="packed")
        self.assertEqual(TextureCombine().restore("kit"), [a1, b])
        np.testing.assert_allclose(self._corners(b, "packed"), before, atol=1e-6)

    def test_a_locked_shape_is_refused_before_any_other_is_changed(self):
        """A shape locked, its UVs alone, or by the lock of its reference."""
        said = "the shape of B is locked; unlock it to edit its UVs"

        def lock_node(shape):
            cmds.lockNode(shape, lock=True)
            return lambda: cmds.lockNode(shape, lock=False)

        def lock_uvs(shape):
            cmds.setAttr(f"{shape}.uvSet", lock=True)
            return lambda: cmds.setAttr(f"{shape}.uvSet", lock=False)

        for lock in (lock_node, lock_uvs):
            with self.subTest(lock.__name__):
                cmds.file(new=True, force=True)
                a1, _, b = self._scene()
                shape = cmds.listRelatives(b, shapes=True, fullPath=True)[0]
                held = self._uvs(a1)
                free = lock(shape)
                with self.assertRaisesRegex(ValueError, said):
                    self._combine([a1, b])
                np.testing.assert_array_equal(self._uvs(a1), held)
                self.assertEqual(self._wears(a1), ["matA"])
                self.assertEqual(TextureCombine.names(), [])
                free()
                self._combine([a1, b])
                free = lock(shape)
                self.assertEqual(TextureCombine().skipped("kit"), [said])
                self.assertEqual(TextureCombine().restore("kit"), [a1])
                free()
                self.assertEqual(TextureCombine().restore("kit"), [b])
                self.assertEqual(self._wears(b), ["matB"])

    def test_a_shape_of_a_locked_reference_is_refused(self):
        self._scene()
        path = self._saved("asset.ma")
        cmds.file(new=True, force=True)
        cmds.file(path, reference=True, namespace="r")
        node = cmds.referenceQuery(path, referenceNode=True)
        cmds.file(unloadReference=node)
        cmds.setAttr(f"{node}.locked", True)
        cmds.file(loadReference=node)
        self._scene()
        a1, b = cmds.ls("A1", "r:B", long=True)
        held = self._uvs(a1)
        with self.assertRaisesRegex(
            ValueError, "the reference r:B comes from is locked; unlock it to edit its UVs"
        ):
            self._combine([a1, b])
        np.testing.assert_array_equal(self._uvs(a1), held)
        self.assertEqual(TextureCombine.names(), [])

    def _release(self, reads, name="kit"):
        """The record of the combine just made of *reads*, as released versions wrote it:
        each mesh's originals by its shape's UUID, and nothing said on the material."""
        host = TextureCombine.HOST
        [entry] = [e for e in host.load_records() if e["name"] == name]
        [layout] = entry["layouts"]
        first, meshes = layout["pictures"][0], {}
        for obj, read in reads.items():
            ids = np.asarray(read["uv_ids"], dtype=np.int32)
            counts = np.asarray(TextureTransfer._mesh_fn(obj).getVertices()[0], dtype=np.int32)
            crc = zlib.crc32(ids.tobytes(), zlib.crc32(counts.tobytes()))
            shape = cmds.listRelatives(obj, shapes=True, fullPath=True)[0]
            meshes[cmds.ls(shape, uuid=True)[0]] = {
                "transforms": host.sharing(obj),
                "uv_set": read["uv_set"],
                "fingerprint": [len(counts), len(read["uvs"]), crc],
                "uvs": self._encoded(read["uvs"], np.float32),
                "materials": read["materials"],
                "face_material": self._encoded(read["face_material"], np.int32),
            }
        released = {
            **{k: v for k, v in entry.items() if k not in ("id", "name", "layouts")},
            "schema": 1,
            "settings": {k: v for k, v in layout["settings"].items() if k != "uv_set"},
            "sources": {spec["name"]: spec for spec in layout["sources"]},
            "material": first["material"],
            "maps": first["maps"],
            "meshes": meshes,
        }
        host.save_records([e for e in host.load_records() if e["name"] != name])
        host.save_records({name: released}, released=True)
        for material in host.numbered():
            cmds.deleteAttr(f"{material}.{TextureTransfer.LAYOUT_STAMP}")
        self._saved()

    @staticmethod
    def _encoded(array, dtype):
        raw = np.ascontiguousarray(array, dtype=dtype).tobytes()
        return base64.b64encode(zlib.compress(raw)).decode("ascii")

    def test_a_released_record_is_read_and_goes_back(self):
        for act in ("restore", "update", "recombine"):
            with self.subTest(act):
                cmds.file(new=True, force=True)
                a1, _, b = self._scene()
                inst = cmds.ls(cmds.instance(a1, name="A1_inst")[0], long=True)[0]
                reads = {o: TextureCombine.HOST.read_mesh(o) for o in (a1, b)}
                before = [self._corners(o) for o in (a1, b)]
                self._combine([a1, b], sizing="proportional")
                self._release(reads)
                b = cmds.ls(cmds.rename(b, "Hero"), long=True)[0]
                self.assertEqual(TextureCombine.names(), ["kit"])
                self.assertEqual(TextureCombine.owner([inst]), "kit")
                self.assertEqual(TextureCombine().skipped("kit"), [])
                getattr(TextureCombine(), act)("kit")
                if act != "restore":
                    self.assertEqual([self._colors(o)[0] for o in (a1, inst, b)], ["A", "A", "B"])
                    TextureCombine().restore("kit")
                self.assertFalse(TextureCombine.HOST.load_records(released=True))
                for obj, was in zip((a1, b), before):
                    np.testing.assert_allclose(self._corners(obj), was, atol=1e-6)
                self.assertEqual([self._wears(o)[0] for o in (a1, inst, b)], ["matA", "matA", "matB"])

    def test_a_released_set_whose_meshes_exchanged_names_goes_back_at_once(self):
        """Each to the place its key says: no color tells two places of one print apart."""
        meshes = [self._plane(name, x, 0.4) for x, name in enumerate(("A", "B"))]
        cmds.polyEditUV("B.map[*]", u=0.5, v=0.5)
        cmds.delete(meshes, constructionHistory=True)
        grain = (np.random.default_rng(3).random((64, 64)) > 0.5).astype(np.uint8) * 220
        path = os.path.join(self.tmp, "print.png").replace("\\", "/")
        Image.fromarray(np.dstack([grain] * 3).repeat(4, 0).repeat(4, 1)).save(path)
        cmds.sets(meshes, e=True, forceElement=self._lambert("matA", path)[1])
        before = [self._corners(o) for o in meshes]
        reads = {o: TextureCombine.HOST.read_mesh(o) for o in meshes}
        self._combine(meshes, map_size=256)
        self._release(reads)
        for name, new in (("A", "held"), ("B", "A"), ("held", "B")):
            cmds.rename(name, new)
        self.assertEqual(TextureCombine.skipped("kit"), [])
        self.assertEqual(set(TextureCombine().restore("kit")), {"|A", "|B"})
        for obj, was in zip(("|B", "|A"), before):
            np.testing.assert_allclose(self._corners(obj), was, atol=1e-6)

    def test_what_faces_wear_is_read_as_the_transfer_reads_it(self):
        """From what Maya draws, as the groups' members take too long to list."""
        self._scene()
        strip = self._strip("T", "ABA")
        cmds.instance("T", name="T2")
        cmds.sets("|T2.f[0:1]", e=True, forceElement="initialShadingGroup")
        cmds.instance("T", name="T3")
        cmds.sets("|T3", e=True, forceElement="matBSG")
        bare = self._strip("Bare", "ABB")
        cmds.sets(f"{bare}.f[0]", e=True, remove="matASG")
        empty = self._strip("Empty", "ABB")
        self._lambert("gone", self.red)
        cmds.sets(f"{empty}.f[1]", e=True, forceElement="goneSG")
        cmds.delete("gone")
        host = TextureCombine.HOST
        for drawn in (host._drawn, lambda _transform: None):  # or where Maya cannot say
            with mock.patch.object(type(host), "_drawn", staticmethod(drawn)):
                for obj in (strip, "|T2", "|T3", bare, empty, "|A1"):
                    with self.subTest(obj=obj, drawn=drawn.__name__):
                        names, worn = host.face_materials(obj)
                        self.assertEqual([names[i] if i >= 0 else None for i in worn], self._wears(obj))
                        self.assertEqual(worn.dtype, np.int64)
                self.assertEqual(set(host.differing([strip, "|T2", "|T3"])), {"|T2", "|T3"})

    def test_a_shared_shape_is_read_once_for_all_that_wear_alike(self):
        """Each instance's faces were read out of the shading groups' members:
        a selection of forty dense ones took twenty seconds to look at."""
        a1, _, b = self._scene()
        for i in range(12):
            cmds.instance(a1, name=f"I{i}")
        cmds.sets("|I7", e=True, forceElement="matBSG")
        read = []

        def count(obj, real=TextureCombine.HOST.face_materials):
            read.append(obj)
            return real(obj)

        with mock.patch.object(TextureCombine.HOST, "face_materials", count), mock.patch.object(
            TextureTransfer, "face_materials", side_effect=AssertionError("the groups' members")
        ):
            inputs = TextureCombine().gather([a1, b])
        self.assertEqual(set(read), {a1, "|I7", b})
        shape = next(r for r in inputs.shapes.values() if a1 in r["transforms"])
        self.assertEqual(list(shape["own"]), ["|I7"])

    def test_a_combine_writes_over_no_map_another_set_restores_to(self):
        a1, _, b = self._scene()
        self._combine([a1, b])
        copy = cmds.ls(cmds.duplicate(b, name="Copy")[0], long=True)[0]
        TextureCombine.forget("kit")
        cmds.setAttr("kit.transferLayout", "", type="string")  # a material like any other
        cmds.sets([a1, b], e=True, forceElement="matBSG")
        self._combine([copy], name="second")
        [source] = TextureCombine.entry("second")["sources"]
        held = {path: Path(path).read_bytes() for path in source["maps"].values()}
        self._combine([a1, b])
        self.assertEqual({path: Path(path).read_bytes() for path in held}, held)
        self.assertEqual(self._colors(copy)[0], "B")
        TextureCombine().restore("second")
        self.assertEqual((self._wears(copy), self._colors(copy)[0]), (["kit"], "B"))

    def test_stacked_islands_of_other_materials_are_kept_apart(self):
        """Laid over each other they gave two results of which one was named,
        and Q's first face wore the other. Equal islands still stack."""
        self._scene()
        q, t = self._strip("Q", "ABB"), self._strip("T", "BBB")
        q2 = self._strip("Q2", "ABB")
        result = self._combine([q, q2, t])
        self.assertEqual({w for o in (q, q2, t) for w in self._wears(o)}, {"kit"})
        self.assertEqual(list(result["results"]), ["kit"])
        self.assertEqual([self._colors(o) for o in (q, q2, t)], ["ABB", "ABB", "BBB"])
        np.testing.assert_allclose(self._uvs(q), self._uvs(q2), atol=1e-6)

    def _lightmap_sets(self, *objects):
        for o in objects:
            cmds.polyUVSet(o, copy=True, uvSet="map1", newUVSet="lightmap")
            cmds.polyUVSet(o, currentUVSet=True, uvSet="map1")

    def test_exclusive_lightmap_atlas_is_renamed_to_the_combine(self):
        a1, _, b = self._scene()
        self._lightmap_sets(a1, b)
        atlas = self._image("matA_Lightmap.png", (128, 128, 128), size=16)
        LightmapRecords.commit({a1: atlas, b: atlas}, written=False)
        result = self._combine([a1, b])
        self.assertEqual(result["lightmaps"]["how"], "renamed")
        info = LightmapRecords.lightmap_info(a1)
        self.assertEqual(info["map"], "kit_Lightmap.png")
        self.assertEqual(LightmapRecords.lightmap_info(b)["map"], "kit_Lightmap.png")
        # In the session until the scene is saved (LightmapRecords._stage).
        renamed = os.path.join(self.tmp, "kit_Lightmap.png")
        self.assertTrue(os.path.isfile(LightmapRecords._stage(renamed)))
        self.assertFalse(os.path.isfile(renamed), "nothing in the folder before the save")
        # Outside any project and never written by this scene: the re-bake
        # guard leaves the old file for whoever else may read it.
        self.assertTrue(os.path.isfile(atlas))

    def test_lightmap_shared_with_others_is_not_renamed(self):
        a1, a2, b = self._scene()
        self._lightmap_sets(a1, a2, b)
        atlas = self._image("room_Lightmap.png", (128, 128, 128), size=16)
        LightmapRecords.commit({a1: atlas, a2: atlas}, written=False)
        result = self._combine([a1, b])  # a2 keeps reading the atlas
        self.assertEqual(result["lightmaps"]["how"], "repacked")
        self.assertTrue(os.path.isfile(atlas))
        # a1 moved to the combine's own atlas; b had none, so it is listed.
        moved = LightmapRecords.lightmap_info(a1)
        self.assertTrue(moved["map"].startswith("kit_Lightmap"), moved["map"])
        self.assertTrue(moved.get("path") and os.path.isfile(moved["path"]))
        self.assertEqual(result["lightmaps"]["unbaked"], [b])
        self.assertEqual(LightmapRecords.lightmap_info(a2)["map"], "room_Lightmap.png")

    def test_renamed_atlas_steps_aside_from_a_name_another_object_reads(self):
        a1, a2, b = self._scene()
        self._lightmap_sets(a1, a2, b)
        own = self._image("matA_Lightmap.png", (128, 128, 128), size=16)
        held = self._image("kit_Lightmap.png", (64, 64, 64), size=16)
        LightmapRecords.commit({a1: own, b: own, a2: held}, written=False)
        result = self._combine([a1, b])  # a2 reads kit_Lightmap.png
        self.assertEqual(result["lightmaps"]["how"], "renamed")
        self.assertEqual(result["lightmaps"]["map"], "kit_Lightmap_1.png")
        self.assertEqual(LightmapRecords.lightmap_info(a1)["map"], "kit_Lightmap_1.png")
        self.assertEqual(LightmapRecords.lightmap_info(a2)["map"], "kit_Lightmap.png")

    def test_renamed_atlas_steps_aside_from_another_scenes_map_of_its_name(self):
        """Review 2026-10-24: a file another scene wrote under the combine's
        name -- read by nothing here, so no claim -- was taken over at the
        save (LightmapRecords.strangers)."""
        a1, _, b = self._scene()
        self._lightmap_sets(a1, b)
        own = self._image("matA_Lightmap.png", (128, 128, 128), size=16)
        self._image("kit_Lightmap.png", (64, 64, 64), size=16)  # theirs
        LightmapRecords.commit({a1: own, b: own}, written=False)
        result = self._combine([a1, b])
        self.assertEqual(result["lightmaps"]["how"], "renamed")
        self.assertEqual(result["lightmaps"]["map"], "kit_Lightmap_1.png")
        self.assertEqual(LightmapRecords.lightmap_info(a1)["map"], "kit_Lightmap_1.png")

    def test_lightmaps_gone_from_disk_leave_the_combine_standing(self):
        a1, _, b = self._scene()
        self._lightmap_sets(a1, b)
        one = self._image("one_Lightmap.png", (128, 128, 128), size=16)
        two = self._image("two_Lightmap.png", (64, 64, 64), size=16)
        LightmapRecords.commit({a1: one, b: two}, written=False)
        os.remove(one)
        os.remove(two)
        result = self._combine([a1, b])
        self.assertIsNone(result["lightmaps"]["how"])
        self.assertEqual(TextureCombine.names(), ["kit"])
        self.assertEqual(LightmapRecords.lightmap_info(a1)["map"], "one_Lightmap.png")

    def test_a_lightmap_uv_set_removed_since_the_bake_skips_its_cell(self):
        a1, _, b = self._scene()
        self._lightmap_sets(a1, b)
        one = self._image("one_Lightmap.png", (128, 128, 128), size=16)
        two = self._image("two_Lightmap.png", (64, 64, 64), size=16)
        LightmapRecords.commit({a1: one, b: two}, written=False)
        cmds.polyUVSet(b, delete=True, uvSet="lightmap")
        result = self._combine([a1, b])
        self.assertEqual(result["lightmaps"]["how"], "repacked")
        moved = LightmapRecords.lightmap_info(a1)["map"]
        self.assertTrue(moved.startswith("kit_Lightmap"), moved)
        self.assertEqual(LightmapRecords.lightmap_info(b)["map"], "two_Lightmap.png")


class TestPanelSelection(MayaTkTestCase):
    """What the shared Texture Combine panel (tentacle's
    ``slots/tools/texture_combine.py``, whose own tests are there) asks of the
    host beside the combine: the selection it sets and reads, and a row label."""

    @staticmethod
    def _plane(name, x=0.0):
        plane = cmds.polyPlane(name=name, sx=2, sy=1, w=1, h=1, ch=False)[0]
        cmds.move(x, 0, 0, plane)
        return cmds.ls(plane, long=True)[0]

    def test_select_takes_objects_and_faces_and_counts_what_exists(self):
        a, b = self._plane("selA"), self._plane("selB", 2)
        self.assertEqual(TextureCombine.select([a, "|goneForever"]), 1)
        self.assertEqual(cmds.ls(selection=True, long=True), [a])
        self.assertEqual(TextureCombine.select([f"{b}.f[1]"]), 1)
        self.assertEqual(cmds.ls(selection=True, long=True), [f"{b}.f[1]"])
        # Nothing that exists: the selection stays as it is.
        self.assertEqual(TextureCombine.select(["|goneForever"]), 0)
        self.assertEqual(cmds.ls(selection=True, long=True), [f"{b}.f[1]"])

    def test_selected_faces_reads_faces_or_converts_the_selection(self):
        a = self._plane("sfA")
        cmds.select(f"{a}.f[1]", replace=True)
        self.assertEqual(TextureCombine.selected_faces(), [f"{a}.f[1]"])
        cmds.select(f"{a}.map[0]", replace=True)
        self.assertTrue(TextureCombine.selected_faces()[0].startswith(f"{a}.f["))
        cmds.select(clear=True)
        self.assertEqual(TextureCombine.selected_faces(), [])

    def test_material_faces_names_a_materials_faces_on_each_mesh(self):
        a = self._plane("mfA")
        inputs = ptk.CombineInputs(transforms=[a])
        inputs.shapes["shape"] = {
            "materials": ["matX", "matY"],
            "face_material": np.array([0, 1, 1]),
            "transforms": [a],
        }
        self.assertEqual(TextureCombine.material_faces(inputs, "matY"), [f"{a}.f[1:2]"])
        self.assertEqual(TextureCombine.material_faces(inputs, "other"), [])

    def test_leaf_name_drops_the_path_and_the_component(self):
        self.assertEqual(TextureCombine.leaf_name("|grp|pCube1.f[0:3]"), "pCube1")
        self.assertEqual(TextureCombine.leaf_name("|grp|pCube1"), "pCube1")

    def test_default_name_falls_back_to_the_callers_word(self):
        engine = TextureCombine(log_level="WARNING")
        self.assertEqual(engine.default_name([]), "combined")
        self.assertEqual(engine.default_name([], fallback="transfer"), "transfer")
        self.assertEqual(engine.default_name(["|hero_GRP|hero_body_GEO"]), "hero_body")


class TestTransferSelectionSides(MayaTkTestCase):
    """``TextureTransfer.selection_sides``: Maya's selection ORDER read into the
    Transfer mode's source and targets (the panel's gates and report are
    tentacle's ``test_texture_combine_panel``)."""

    @staticmethod
    def _cube(name, x=0.0):
        cube = cmds.polyCube(name=name)[0]
        cmds.move(x, 0, 0, cube)
        return cmds.ls(cube, long=True)[0]

    def _joined(self):
        """srcA (cube), srcB (sphere) and their combine under ``out``."""
        a = cmds.polyCube(name="srcA")[0]
        b = cmds.polySphere(name="srcB", sx=6, sy=4)[0]
        cmds.move(3, 0, 0, b)
        c = cmds.polyUnite(cmds.duplicate([b, a]), ch=False, name="comb")[0]
        c = cmds.rename(cmds.parent(c, cmds.group(empty=True, name="out"))[0], a)
        return [cmds.ls(n, long=True)[0] for n in (f"|{a}", f"|{b}", c)]

    def test_first_selected_is_the_source_of_every_other(self):
        a, b, c = (self._cube(f"tsFirst{n}", i * 2) for i, n in enumerate("abc"))
        cmds.select([a, b, c], replace=True)
        self.assertEqual(TextureTransfer.selection_sides("first"), ("first", [a], [b, c]))

    def test_last_selected_is_the_target_of_every_other(self):
        a, b, c = self._joined()
        cmds.select([a, b, c], replace=True)
        self.assertEqual(TextureTransfer.selection_sides("last"), ("last", [a, b], [c]))

    def test_auto_finds_the_combined_target_wherever_it_was_picked(self):
        a, b, c = self._joined()
        cmds.select([c, a, b], replace=True)
        self.assertEqual(TextureTransfer.selection_sides(), ("last", [a, b], [c]))

    def test_auto_reads_one_mesh_as_its_own_uv_sets(self):
        a, _, _ = self._joined()
        cmds.select(a, replace=True)
        self.assertEqual(TextureTransfer.selection_sides(), ("uvset", None, [a]))

    def test_auto_falls_back_to_first_selected(self):
        a, b, _ = self._joined()
        cmds.select([b, a], replace=True)
        self.assertEqual(TextureTransfer.selection_sides(), ("first", [b], [a]))

    def test_auto_reads_stored_sources_that_match_the_selection(self):
        a, b, c = self._joined()
        cmds.select(c, replace=True)
        self.assertEqual(
            TextureTransfer.selection_sides("auto", stored=[a, b]),
            ("stored", [a, b], [c]),
        )

    def test_auto_ignores_a_stale_capture_and_a_deleted_one(self):
        a, _, _ = self._joined()
        torus = cmds.ls(cmds.polyTorus()[0], long=True)[0]
        cmds.select(a, replace=True)
        for stored in ([torus], ["|goneForever"]):
            self.assertEqual(
                TextureTransfer.selection_sides("auto", stored=stored),
                ("uvset", None, [a]),
            )

    def test_a_group_gives_its_meshes(self):
        src = cmds.group(empty=True, name="tsKit_ORIG")
        for n in ("pA", "pB"):
            cmds.parent(cmds.polyCube(name=n)[0], src)
        parts = cmds.listRelatives(src, children=True, fullPath=True)
        tgt = self._cube("tsKitTarget", 4)
        cmds.select([src, tgt], replace=True)
        mode, source, targets = TextureTransfer.selection_sides("first")
        self.assertEqual(sorted(source), sorted(parts))
        self.assertEqual(targets, [tgt])

    def test_capture_stores_long_names_and_live_skips_the_deleted(self):
        a, b = self._cube("tsCapA"), self._cube("tsCapB", 2)
        cmds.select([a, b], replace=True)
        names = TextureTransfer.capture_sources()
        self.assertEqual(names, [a, b])
        cmds.delete(b)
        self.assertEqual(TextureTransfer.live_sources(names), [a])

    def test_shader_types_and_terms(self):
        types = TextureTransfer.shader_types()
        self.assertTrue(types)
        self.assertTrue(all(isinstance(v, str) and v for v in types.values()))
        self.assertEqual(TextureTransfer.TERMS["uv"], "UV Set")
        self.assertEqual(TextureTransfer.TERMS["first"], "First Selected Mesh")


class TestTransferRun(MayaTkTestCase):
    """``TextureCombine.run_transfer``: pythontk's ``TransferRun`` over
    ``MayaTransferHost`` (the run's decisions are pinned in pythontk's
    ``test_uv_transfer_run``; the panel's wording in tentacle's)."""

    def test_the_run_reads_the_selection_order_and_moves_the_uvs(self):
        src = cmds.polyCube(name="runSrc", ch=False)[0]
        tgt = cmds.polyCube(name="runTgt", ch=False)[0]
        cmds.select([src, tgt], replace=True)
        result = TextureCombine().run_transfer(source="first", transfer="uvs")
        self.assertIsInstance(result, ptk.TransferResult)
        self.assertIsNone(result.refusal)
        self.assertEqual(
            [(s, t, how) for s, t, how in result.uvs],
            [("|runSrc", "|runTgt", "topology")],
        )

    def test_an_empty_selection_is_a_refusal_not_a_raise(self):
        cmds.select(clear=True)
        result = TextureCombine().run_transfer(source="first", transfer="uvs")
        self.assertEqual(result.refusal, "pick_first")

    def test_the_adapter_answers_the_librarys_operations(self):
        from mayatk.uv_utils.texture_combine._transfer_host import MayaTransferHost

        class Sub(TextureTransfer):
            pass

        cube = cmds.ls(cmds.polyCube(name="hero_GEO", ch=False)[0], long=True)[0]
        host = MayaTransferHost(transfers=Sub)
        self.assertIsInstance(host, ptk.TransferHost)
        self.assertIsInstance(host.texture_transfer(), Sub)
        self.assertFalse(host.has_lightmap(cube))
        self.assertEqual(host.default_name([cube]), "hero")
        self.assertEqual(MayaTransferHost().transfers, TextureTransfer)


if __name__ == "__main__":
    unittest.main()
