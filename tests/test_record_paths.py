# !/usr/bin/python
# coding=utf-8
"""Which object a delivery's records point at, in Maya.

Two nodes may share a name here, so whoever makes a record states each node's whole
DAG path beside it, and the file's writer gives the id to the object there alone:
none to another of its name where the node was left out of the write. Mirror of
blendertk's ``tests/test_record_paths.py``.
"""

import json
import os
import unittest

import maya.cmds as cmds
import maya.mel as mel
import pythontk as ptk

from base_test import MayaTkTestCase

from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter
from mayatk.env_utils.usd import UsdUtils
from mayatk.mat_utils.render_opacity.render_effects import RenderEffects
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.rig_utils.articulated_rig import ArticulatedRig
from mayatk.rig_utils.shadow_rig import ShadowRig

SR = ptk.SceneRecords


class TestRecordPaths(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts.scoped("mtk_record_paths")
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)
        self.addCleanup(FbxUtils.reset_export)
        self.root, self._files = store.dir_path(), 0
        project = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, project, openWorkspace=True)
        cmds.workspace(self.root, openWorkspace=True)
        cmds.file(new=True, force=True)
        for room in ("RoomA", "RoomB"):
            cmds.group(empty=True, name=room)

    # ---- the scene
    @staticmethod
    def _in(parent, node, name):
        """*node* put under *parent* as *name*, which another may have there too."""
        node = cmds.parent(node, parent)[0] if parent else node
        return cmds.ls(cmds.rename(cmds.ls(node, long=True)[0], name), long=True)[0]

    def _cube(self, parent, name, x=0.0):
        cube = self._in(parent, cmds.polyCube()[0], name)
        cmds.setAttr(f"{cube}.translateX", x)
        return cube

    def _lit(self, parent, name, x=0.0):
        """A cube with the mark a bake leaves."""
        cube = self._cube(parent, name, x)
        cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="lightmap")
        cmds.addAttr(cube, longName="lightmapInfo", dataType="string")
        mark = {"map": "a.exr", "scaleOffset": [1, 1, 0, 0], "uv_set": "lightmap", "uv": 1}
        cmds.setAttr(f"{cube}.lightmapInfo", json.dumps(mark), type="string")
        return cube

    @staticmethod
    def _skin():
        """A leg skinned to the joints ``|Rig|hip|knee``."""
        cmds.select(clear=True)
        hip, knee = (cmds.joint(name=name, position=(0, n, 0)) for n, name in enumerate(("hip", "knee")))
        leg = cmds.polyCylinder(name="leg", height=2)[0]
        cmds.skinCluster(hip, knee, leg, toSelectedBones=True)
        cmds.group(hip, name="Rig")

    @staticmethod
    def _fade(node):
        RenderEffects.create(objects=[node], mode="attribute")
        RenderEffects.key_fade([node], start=5, end=20, direction="in")

    def _group(self, parent, name="chair"):
        """A LOD group of two levels under *parent*."""
        levels = [cmds.polySphere(sx=24 >> n, sy=24 >> n)[0] for n in range(2)]
        group = cmds.createNode("lodGroup")
        for n, level in enumerate(levels):
            self._in(group, level, f"{name}_LOD{n}")
        return self._in(parent, group, name)

    # ---- the file
    def _write(self, *objects, kind="fbx", **tasks):
        """A Scene Exporter write of *objects* (default: every top node)."""
        self._files += 1
        name = f"file{self._files}"
        cameras = {cmds.listRelatives(c, parent=True, fullPath=True)[0] for c in cmds.ls(type="camera")}
        whole = [n for n in cmds.ls(assemblies=True, long=True) if n not in cameras and not n.startswith("|data_")]
        exported = SceneExporter(log_level="ERROR").perform_export(
            export_dir=self.root,
            objects=list(objects) or whole,
            output_name=name,
            tasks={"export_data_node": True, "output_format": kind, **tasks},
        )
        self.assertTrue(exported)
        return os.path.join(self.root, f"{name}.{'usdz' if kind == 'usd' else kind}")

    def _pointed(self, path):
        """``{(record, field, name): the paths of what it points at}``, over the file's
        own names, ``None`` for a name with no id; and the records."""
        if path.endswith(".usdz"):
            records, at = ptk.UsdDelivery.records(path), self._prims(path)
        else:
            records, at = ptk.FbxMedia.records(path), self._models(path)
        found = {}
        for key, payload in records.items():
            spec = SR.by_key(key)
            for entry, field in spec.pointers(payload) if spec else ():
                names, ids = entry[field], entry.get(f"{field}_id")
                self.assertNotIn(f"{field}_path", entry, "the writer takes it off")
                pairs = zip(names, ids or [None] * len(names)) if isinstance(names, list) else [(names, ids)]
                for name, id in pairs:
                    found.setdefault((key, field, name), []).append(at.get(id))
        return {place: sorted(paths, key=str) for place, paths in found.items()}, records

    @staticmethod
    def _models(path):
        with open(path, "rb") as fh:
            _version, roots, _fid, _magic = ptk.FbxMedia._load(fh.read())
        graph = ptk.FbxMedia._model_graph(*(next(r for r in roots if r.name == n) for n in (b"Objects", b"Connections")))
        found = {}
        for uid, model in graph["records"].items():
            block = ptk.FbxMedia._find_properties(model)
            for head in map(ptk.FbxMedia._scalars, block.children if block is not None else ()):
                if head[0] == SR.OBJECT_ID.encode():
                    chain = [uid]
                    while chain[-1] in graph["parent"]:
                        chain.append(graph["parent"][chain[-1]])
                    found[head[4].decode()] = "|" + "|".join(graph["names"][u] for u in reversed(chain))
        return found

    @staticmethod
    def _prims(path):
        from pxr import Usd

        found, stage = {}, Usd.Stage.Open(path)
        for prim in stage.TraverseAll():
            held = {n: prim.GetAttribute(f"userProperties:{n}").Get() for n in (SR.OBJECT_ID, "data_export_joints")}
            found.update({held[SR.OBJECT_ID]: str(prim.GetPath())} if held[SR.OBJECT_ID] else {})
            joints = json.loads(held["data_export_joints"] or "{}")
            found.update({id: f"{prim.GetPath()} {joint}" for id, joint in joints.items()})
        return found

    # ---- the tests
    def test_an_effect_left_out_gives_its_id_to_no_other_of_its_name(self):
        """Bug (2026-12-27): the record of ``|RoomA|fan``, which the write left out,
        gave its id to ``|RoomB|fan``, whose name it shares."""
        self._fade(self._cube("|RoomA", "fan"))
        self._cube("|RoomB", "fan", 3.0)
        place = ("render_effects", "target", "fan")
        for kind, whole in (("fbx", "|RoomA|fan"), ("usd", "/file3/RoomA/fan")):
            with self.subTest(kind):
                left, records = self._pointed(self._write("|RoomB", kind=kind))
                self.assertEqual(set(left.get(place, [None])), {None}, records.get("render_effects"))
                self._files = 2
                both, _records = self._pointed(self._write(kind=kind))
                self.assertEqual(set(both[place]), {whole})

    def test_a_shadows_light_left_out_gives_its_id_to_no_other_of_its_name(self):
        """Bug (2026-12-27): ``|lamp`` was left out, and ``|RoomB|lamp`` took its id."""
        crate = self._cube("|RoomA", "crate")
        ShadowRig.create([crate], light_pos=(5, 10, 5), texture_res=16, source_name="lamp")
        self._in("|RoomB", cmds.spaceLocator()[0], "lamp")
        tops = [n for n in cmds.ls(assemblies=True, long=True) if not cmds.listRelatives(n, shapes=True, type="camera")]
        place = ("shadows", "source", "lamp")
        whole, _records = self._pointed(self._write(*tops))
        self.assertEqual(whole[place], ["|lamp"])
        left, _records = self._pointed(self._write(*(n for n in tops if n != "|lamp")))
        self.assertEqual(left[place], [None])
        (plane,) = (n for (key, field, n) in left if (key, field) == ("shadows", "name"))
        self.assertTrue(left["shadows", "name", plane][0].endswith(f"|{plane}"))
        ((contact, paths),) = ((n, p) for (key, field, n), p in left.items() if (key, field) == ("shadows", "contact"))
        self.assertTrue(paths[0].endswith(f"|{contact}"))

    def test_a_name_a_usd_only_spells_alike_is_not_it(self):
        """Bug (2026-12-28): a USD spells ``ns:lamp`` as ``lamp``, so with the light left out
        ``|lamp``, another node, took its id."""
        crate = self._cube("|RoomA", "crate")
        ShadowRig.create([crate], light_pos=(5, 10, 5), texture_res=16, source_name="lamp")
        cmds.namespace(add="ns")
        cmds.rename("|lamp", "ns:lamp")
        tops = [n for n in cmds.ls(assemblies=True, long=True) if not cmds.listRelatives(n, shapes=True, type="camera")]
        whole, _records = self._pointed(self._write(*tops, kind="usd"))
        self.assertEqual([at for (_key, field, _name), at in whole.items() if field == "source"], [["/file1/ns_lamp"]])
        self._cube(self._in("", cmds.spaceLocator()[0], "lamp"), "bulb")
        tops.append("|lamp")
        left, _records = self._pointed(self._write(*(n for n in tops if n != "|ns:lamp"), kind="usd"))
        self.assertEqual([at for (_key, field, _name), at in left.items() if field == "source"], [[None]])

    def test_objects_a_usd_spells_alike_are_a_prim_each(self):
        """Bug (2026-12-29): mayaUsd wrote ``ns:fan`` and ``ns_fan`` as one prim, one of
        them gone from the file, and the export of the two stopped."""
        for space in ("ns", "n"):
            cmds.namespace(add=space)
        cmds.namespace(add="m", parent="n")
        # Each at its own x, by which its prim is told.
        names = {"ns_fan": (None, 1), "ns:fan": (None, 2), "n_m_cup": ("RoomA", 3), "n:m_cup": ("RoomA", 4), "n:m:cup": ("RoomA", 5)}
        for name, (parent, x) in names.items():
            self._fade(self._cube(parent and f"|{parent}", name, x))
        before = cmds.ls(transforms=True, long=True)
        cmds.select("|ns_fan")
        found, _records = self._pointed(path := self._write(kind="usd"))
        self.assertEqual((cmds.ls(transforms=True, long=True), cmds.ls(selection=True)), (before, ["ns_fan"]))
        from pxr import Usd, UsdGeom

        stage = Usd.Stage.Open(path)
        places = {}
        for (key, field, _name), at in found.items():
            for prim in at if (key, field) == ("render_effects", "target") else ():
                self.assertIsNotNone(prim, found)
                prim = stage.GetPrimAtPath(prim)
                self.assertTrue([p for p in Usd.PrimRange(prim) if p.IsA(UsdGeom.Mesh)], prim)
                places[str(prim.GetPath())] = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(0).ExtractTranslation()[0]
        self.assertEqual(sorted(places.values()), [1, 2, 3, 4, 5], places)
        self.assertEqual({path.count("RoomA") for path, x in places.items() if x > 2}, {1}, places)
        self.assertTrue(next(path for path, x in places.items() if x == 1).endswith("/ns_fan"), places)

    def test_one_object_of_a_namespace_ships(self):
        cmds.delete("RoomA", "RoomB")
        cmds.namespace(add="ns")
        self._fade(self._cube(None, "ns:fan"))
        found, _records = self._pointed(self._write(kind="usd"))
        self.assertEqual(len(found["render_effects", "target", "ns_fan"]), 1, found)

    def test_two_tracks_of_one_name_are_two(self):
        """Bug (2026-12-28): the second node's was dropped for its name, and one left out of
        the write stated its colors for the other."""
        red, green = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]
        for room, color in (("|RoomA", red), ("|RoomB", green)):
            fan = self._cube(room, "fan")
            RenderEffects.create(objects=[fan], channel="highlight")
            for time, value in ((5, 0), (20, 1)):
                cmds.setKeyframe(f"{fan}.highlight", time=time, value=value)
            RenderEffects.set_channel_color([fan], color, channel="highlight")
        place = ("render_effects", "node", "fan")
        for kind, at in (("fbx", "|{}|fan"), ("usd", "/file2/{}/fan")):
            with self.subTest(kind):
                self._files = 0
                alone, records = self._pointed(self._write("|RoomB", kind=kind))
                (track,) = records["render_effects"]["tracks"]
                self.assertEqual([round(c, 3) for c in track["highlight_color"]], green)
                self.assertEqual({curve["target_id"] for curve in records["render_effects"]["curves"]}, {track["node_id"]})
                both, records = self._pointed(self._write(kind=kind))
                self.assertEqual(both[place], [at.format("RoomA"), at.format("RoomB")])
                self.assertEqual(len({track["node_id"] for track in records["render_effects"]["tracks"]}), 2)

    def test_an_instance_is_the_one_object_wherever_it_stands(self):
        """Bug (2026-12-28): its first path alone was stated, so a write of the other had no id."""
        fan = self._cube("|RoomA", "fan")
        self._fade(fan)
        cmds.parent(fan, "|RoomB", addObject=True)
        for kind in ("fbx", "usd"):
            with self.subTest(kind):
                alone, records = self._pointed(self._write("|RoomB", kind=kind))
                (where,) = set(alone["render_effects", "target", "fan"])
                self.assertTrue(str(where).endswith("RoomB/fan" if kind == "usd" else "|RoomB|fan"), records)
                both, records = self._pointed(self._write(kind=kind))
                self.assertEqual(len({curve["target_id"] for curve in records["render_effects"]["curves"]}), 1)
                self.assertNotEqual(both["render_effects", "target", "fan"][0], None)

    def test_a_name_the_fbx_plug_in_decodes(self):
        """What a Blender object's ``fan.001`` is in Maya, the file has as ``fan.001`` again.
        Bug (2026-12-28): it had no id."""
        self._fade(self._cube("|RoomA", "fanFBXASC046001"))
        self._fade(self._cube("|RoomA", "LFBXASC195FBXASC188fter", 3.0))
        found, _records = self._pointed(self._write())
        ends = {path.rpartition("|")[2] for (key, _field, _name), paths in found.items() for path in paths if path}
        self.assertEqual(ends, {"fan.001", "L\u00fcfter"})

    def test_a_record_the_scene_stores_points_too(self):
        """Bug (2026-12-28): what no producer of this write made, a bake's record of before
        or an import's, had no id, and the log said nothing."""
        self._cube("|RoomA", "bolt")
        self._cube("|RoomB", "nut", 3.0)
        lit = {"map": "a.exr", "scaleOffset": [1, 1, 0, 0]}
        entries = [{"name": name, **lit, "hierarchy": [room, name]} for room, name in (("RoomA", "bolt"), ("RoomB", "nut"))]
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": entries}).payload)
        stored = SR.LIGHTMAPS.read_text(DataNodes)
        for kind, at in (("fbx", "|"), ("usd", "/")):
            with self.subTest(kind):
                found, _records = self._pointed(self._write(kind=kind))
                for room, name in (("RoomA", "bolt"), ("RoomB", "nut")):
                    self.assertTrue(str(found["lightmaps", "name", name][0]).endswith(at.join(("", room, name))), found)
        self.assertEqual(SR.LIGHTMAPS.read_text(DataNodes), stored)

    def _carry(self, node, number, **fields):
        """The stored lightmaps entry of *node*, which carries the id a delivery gave it;
        its map says whose it is."""
        cmds.addAttr(node, longName=SR.OBJECT_ID, dataType="string")
        cmds.setAttr(f"{node}.{SR.OBJECT_ID}", f"abc.{number}", type="string")
        *_, name = lineage = node[1:].split("|")
        entry = {"name": name, "scaleOffset": [1, 1, 0, 0], "hierarchy": lineage, "name_id": f"abc.{number}"}
        return {**entry, "map": f"{number}.exr", **fields}

    def _baked(self, path):
        """``{an entry's map: where the object it points at stands}`` of the lightmaps in
        *path*, a USD's under its top prim."""
        usd = path.endswith(".usdz")
        at = {id: "|" + where.split("/", 2)[-1].replace("/", "|") if usd else where for id, where in (self._prims if usd else self._models)(path).items()}
        return {e["map"]: at.get(e.get("name_id")) for e in (ptk.UsdDelivery if usd else ptk.FbxMedia).records(path)["lightmaps"]["objects"]}

    def test_a_delivery_brought_in_beside_an_object_of_the_name(self):
        """Bug (2026-12-28): the record it brought gave its lightmap to the scene's own
        object that stood where the imported one had, and none to that one."""
        entries = [self._carry(self._cube("|RoomA", "fan"), 1), self._carry(self._cube("", "lamp"), 2)]
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": entries}).payload)
        brought = self._write()
        cmds.file(new=True, force=True)
        cmds.group(empty=True, name="RoomA")
        own = {self._cube("|RoomA", "fan"), self._cube("", "lamp")}
        mel.eval("FBXResetImport; FBXImportMode -v add")
        cmds.file(brought, i=True, type="FBX", ignoreVersion=True, mergeNamespacesOnClash=False)
        come = set(cmds.listRelatives(cmds.ls(type="mesh", long=True), parent=True, fullPath=True)) - own
        self.assertEqual(len(come), 2)
        fan, lamp = sorted(come, key=lambda path: path.count("|"), reverse=True)
        for kind in ("fbx", "usd"):
            with self.subTest(kind):
                self.assertEqual(self._baked(self._write(kind=kind)), {"1.exr": fan, "2.exr": lamp})

    def test_a_delivery_brought_in_beside_a_data_node(self):
        """Bug (2026-12-29): File > Import named its data node ``<file>_data_export``, beside
        the scene's own, which nothing knows for one: its records were lost and nothing said
        so. A name a person gave a node of their own stays."""
        entry = self._carry(self._cube("|RoomA", "fan"), 1)
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [entry]}).payload)
        brought = self._write()
        for names in ({"renameAll": True, "renamingPrefix": "kit"}, {"renamingPrefix": "kit"}, {"namespace": "a:b"}):
            with self.subTest(names=names):
                cmds.file(new=True, force=True)
                own = {**self._carry(self._cube("", "wall"), 7), "map": "wall.exr"}
                SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [own]}).payload)
                cmds.spaceLocator(name="my_data_export")
                mel.eval("FBXResetImport; FBXImportMode -v add")
                for _ in range(2):
                    new = cmds.file(brought, i=True, type="FBX", ignoreVersion=True, returnNewNodes=True, **names)
                    self.assertEqual([n for n in new if not cmds.objExists(n)], [], "no name of before is told")
                held = DataNodes.get_export_nodes()
                self.assertEqual((held[0], len(held)), ("|data_export", 3), held)
                self.assertTrue(cmds.objExists("|my_data_export"))
                shipped = self._baked_maps(self._write())
                self.assertEqual(shipped, ["1.exr", "1.exr", "wall.exr"])

    def test_an_import_renames_no_data_node_that_stood_there(self):
        """Bug (2026-12-29): a data node a person set aside under a name of theirs was one of
        the scene's again after any import, its old records shipped with the next export; one
        whose name is locked kept the import's own from its name."""
        entry = self._carry(self._cube("|RoomA", "fan"), 1)
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [entry]}).payload)
        brought = {"FBX": self._write()}
        cmds.file(rename=os.path.join(self.root, "kit.ma"))
        brought["mayaAscii"] = cmds.file(save=True, type="mayaAscii", force=True)
        for kind, path in brought.items():
            with self.subTest(kind=kind):
                cmds.file(new=True, force=True)
                aside = ["|a_data_export", "|old_data_export"]
                for index, name in enumerate([*aside, None]):
                    own = {**self._carry(self._cube("", f"wall{index}"), 7 + index), "map": f"wall{index}.exr"}
                    SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [own]}).payload)
                    if name:
                        cmds.lockNode("|data_export", lock=False, lockName=False)
                        cmds.rename("|data_export", name[1:])
                cmds.lockNode(aside[0], lock=False, lockName=True)
                mel.eval("FBXResetImport; FBXImportMode -v add")
                cmds.file(path, i=True, type=kind, ignoreVersion=True, renamingPrefix="kit")
                self.assertEqual(cmds.ls(*aside, long=True), aside)
                held = DataNodes.get_export_nodes()
                self.assertEqual((held[0], len(held)), ("|data_export", 2), cmds.ls("*data_export*"))
                self.assertEqual(self._baked_maps(self._write()), ["1.exr", "wall2.exr"])

    def _merge(self, path, mode="merge", **kwargs):
        """*path* as File > Import brings it in, in the FBX importer's own default mode."""
        mel.eval(f"FBXResetImport; FBXImportMode -v {mode}")
        cmds.file(path, i=True, type="FBX", ignoreVersion=True, **kwargs)

    def _own(self, map="wall.exr", number=7):
        """A baked object of the scene's own, on the data node of its own."""
        own = {**self._carry(self._cube("", map.split(".")[0]), number), "map": map}
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [own]}).payload)

    def _delivered(self):
        """A delivery with the lightmap ``1.exr``, and a new scene."""
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [self._carry(self._cube("|RoomA", "fan"), 1)]}).payload)
        brought = self._write()
        cmds.file(new=True, force=True)
        return brought

    def test_a_delivery_merged_into_a_scene_leaves_its_data_node_alone(self):
        """Bug (2026-12-29): the FBX importer's default mode, "Add and update animation",
        merges a node into the scene's of its name, so the file's records and keys took the
        place of those on the scene's own data node, and the scene's lightmaps were lost."""
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [self._carry(self._cube("|RoomA", "fan"), 1)]}).payload)
        track = {"attribute": "music", "time": 1}
        cmds.addAttr("|data_export", longName="music", attributeType="double", keyable=True)
        cmds.setKeyframe("|data_export", value=5, **track)
        brought = self._write()
        bad = os.path.join(self.root, "bad.fbx")
        with open(brought, "rb") as whole, open(bad, "wb") as cut:
            cut.write(whole.read()[:9000])
        for mode, path, maps in (
            ("merge", brought, ["1.exr", "wall.exr"]),
            ("exmerge", brought, ["wall.exr"]),  # "Update animation" makes no node
            ("merge", bad, ["wall.exr"]),
        ):
            with self.subTest(mode=mode, path=os.path.basename(path)):
                cmds.file(new=True, force=True)
                self._own()
                cmds.addAttr("|data_export", longName="music", attributeType="double", keyable=True)
                cmds.setKeyframe("|data_export", value=2, **track)
                try:
                    self._merge(path, mode)
                except RuntimeError:
                    self.assertEqual(path, bad)
                self.assertEqual(DataNodes.get_export_nodes()[0], "|data_export")
                self.assertTrue(cmds.lockNode("|data_export", query=True, lockName=True)[0])
                self.assertEqual(cmds.keyframe("|data_export.music", query=True, valueChange=True), [2.0])
                self.assertEqual(self._baked_maps(self._write()), maps)

    def test_a_merge_while_a_namespace_is_current_leaves_it_in_its_own(self):
        """A rename without a leading colon moves a node into the current namespace, where the
        scene's own is no one's; an importer of ours that brings a file into one deletes it."""
        brought = self._delivered()
        for how in ("merge", "ours"):
            with self.subTest(how=how):
                cmds.file(new=True, force=True)
                self._own()
                if how == "ours":
                    FbxUtils.import_scene(brought, namespace="kit")
                else:
                    cmds.namespace(add="work")
                    cmds.namespace(set=":work")
                    self._merge(brought)
                    cmds.namespace(set=":")
                self.assertEqual(self._maps_of("|data_export"), ["wall.exr"], cmds.ls("*data_export*", recursive=True))

    def _maps_of(self, node):
        return [entry["map"] for entry in json.loads(cmds.getAttr(f"{node}.lightmaps"))["objects"]]

    def test_a_merge_leaves_every_data_node_of_the_scene_alone(self):
        """A grouped module's, an earlier import's, and the scene's own where a module that is
        saved from the same template as the scene is referenced: their UUID is one."""
        brought = self._delivered()
        self._own()
        template = os.path.join(self.root, "template.ma")
        cmds.file(rename=template)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(rename=os.path.join(self.root, "shot.ma"))
        cmds.file(template, reference=True, namespace="part")
        earlier, module = cmds.duplicate("|data_export")[0], cmds.duplicate("|data_export")[0]
        module = cmds.parent(module, cmds.group(empty=True, name="Module"))[0]
        below = cmds.parent(cmds.duplicate("|data_export")[0], "|data_export")[0]
        nodes = {"|data_export": ["wall.exr"], "|part:data_export": ["wall.exr"]}
        for node, name in ((earlier, "data_export1"), (module, "data_export"), (below, "data_export")):
            cmds.lockNode(node, lock=False, lockName=False)
            node = cmds.ls(cmds.rename(node, name), long=True)[0]
            nodes[node] = [f"{node.strip('|').replace('|', '_')}.exr"]
            text = cmds.getAttr(f"{node}.lightmaps").replace("wall.exr", nodes[node][0])
            cmds.setAttr(f"{node}.lightmaps", text, type="string")
        own = ["|data_export", "|data_export1", "|data_export|data_export", "|part:data_export"]
        self.assertEqual(sorted(nodes), ["|Module|data_export", *own])
        cmds.lockNode("|data_export1", lock=True)

        def locks():
            return {n: [cmds.lockNode(n, query=True, **{kind: True})[0] for kind in ("lock", "lockName")] for n in nodes}

        before = locks()
        for _ in range(2):
            self._merge(brought)
        self.assertEqual({node: self._maps_of(node) for node in nodes}, nodes, cmds.ls("*data_export*", recursive=True))
        self.assertEqual(locks(), before)
        self.assertEqual([self._maps_of(f"|data_export{number}") for number in (2, 3)], [["1.exr"]] * 2)

    def test_a_scene_file_that_references_a_module_leaves_it(self):
        """What it references at the root bears the data node's name there and cannot be
        renamed: no importer but the FBX one merges, so for another nothing stands aside."""
        self._own("module.exr", 1)
        paths = [os.path.join(self.root, f"{name}.ma") for name in ("module", "set")]
        cmds.file(rename=paths[0])
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        cmds.file(paths[0], reference=True, defaultNamespace=True)
        cmds.file(rename=paths[1])
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        self._own()
        cmds.file(paths[1], i=True, type="mayaAscii", ignoreVersion=True, preserveReferences=True)
        self.assertEqual(self._maps_of("|data_export"), ["wall.exr"], cmds.ls("*data_export*"))

    def test_a_scene_saved_in_the_middle_of_a_merge_opens_whole(self):
        """What a session that crashed in the middle of an import leaves: Maya's own recovery
        file. The node says its name, and what a tool made meanwhile is numbered beside it."""
        self._own()
        for later in (False, True):
            with self.subTest(later=later):
                cmds.lockNode("|data_export", lock=False, lockName=False)
                cmds.rename("|data_export", f"data_export{DataNodes.ASIDE}")
                if later:
                    self._own("later.exr", 9)
                cmds.file(rename=os.path.join(self.root, "recovered.ma"))
                path = cmds.file(save=True, type="mayaAscii", force=True)
                cmds.file(new=True, force=True)
                cmds.file(path, open=True, force=True)
                self.assertEqual(self._maps_of("|data_export"), ["wall.exr"], cmds.ls("*data_export*"))
                self.assertEqual(len(DataNodes.get_export_nodes()), 1 + later)

    def test_a_scene_file_takes_no_data_nodes_name(self):
        """Bug (2026-12-29): every import gave a node that ends as one that stood aside its
        name back, over the scene's own: one of such a recovery file, imported and not
        opened, and one a person named so."""
        self._own("crashed.exr", 9)
        cmds.lockNode("|data_export", lock=False, lockName=False)
        cmds.rename("|data_export", f"data_export{DataNodes.ASIDE}")
        cmds.file(rename=os.path.join(self.root, "recovered.ma"))
        path = cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        self._own()
        persons = [cmds.spaceLocator(name=f"data_export{end}")[0] for end in ("__aside_old", "_x__aside")]
        cmds.file(path, i=True, type="mayaAscii", ignoreVersion=True)
        self.assertEqual([self._maps_of(n) for n in DataNodes.get_export_nodes()], [["wall.exr"], ["crashed.exr"]])
        self.assertEqual(len(cmds.ls(persons)), 2, "a person's stay")

    def test_a_delivery_merged_again_brings_its_new_records(self):
        """An object of an earlier import takes the id of the file merged into it, so that
        file's entry stands and the earlier one's no more. One the scene made has no id to
        take (the importer adds no property to it), so what was baked here stands."""
        fan = self._carry(self._cube("|RoomA", "fan"), 1)
        paths = []
        for number in ("old", "new"):
            SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [{**fan, "map": f"{number}.exr"}]}).payload)
            paths.append(self._write())
        for baked_here in (False, True):
            with self.subTest(baked_here=baked_here):
                cmds.file(new=True, force=True)
                own = [{**self._carry(self._cube("", "wall"), 7), "map": "wall.exr"}]
                if baked_here:
                    cmds.group(empty=True, name="RoomA")
                    here = {**self._carry(self._cube("|RoomA", "fan"), 8), "map": "here.exr"}
                    own.append({key: value for key, value in here.items() if key != "name_id"})
                    cmds.deleteAttr(f"|RoomA|fan.{SR.OBJECT_ID}")
                SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": own}).payload)
                for path, name in zip(paths, ("here", "here") if baked_here else ("old", "new")):
                    self._merge(path)
                    self.assertEqual(self._baked_maps(self._write()), [f"{name}.exr", "wall.exr"])
                self.assertEqual(len(cmds.ls("fan", type="transform")), 1, "updated in place")

    def test_a_merge_with_an_import_within_leaves_it_too(self):
        """One a tool makes as the merge begins, before this module hears of it and after.
        Bug (2026-12-29): the file's name was asked of Maya, which then read one that was
        gone (another name, or a crash); and the one within gave the names back too soon."""
        import maya.api.OpenMaya as om

        brought = self._delivered()
        self._own("kit.exr", 3)
        cmds.file(rename=os.path.join(self.root, "kit.ma"))
        kit = cmds.file(save=True, type="mayaAscii", force=True)
        began = []

        def also(*_args):
            if not began:
                began.append(1)
                cmds.file(kit, i=True, type="mayaAscii", ignoreVersion=True)

        for first in (True, False):
            with self.subTest(first=first):
                cmds.file(new=True, force=True)
                self._own()
                began.clear()
                DataNodes.remove_path_rebase()
                if not first:
                    DataNodes.ensure_path_rebase()
                tool = om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeImport, also)
                try:
                    DataNodes.ensure_path_rebase()
                    self._merge(brought)
                finally:
                    om.MMessage.removeCallback(tool)
                self.assertEqual((began, self._maps_of("|data_export")), ([1], ["wall.exr"]))

    def test_an_import_within_an_import_leaves_it_too(self):
        """Bug (2026-12-29): one a tool made as another began spent what that one had noted."""
        import maya.api.OpenMaya as om

        cmds.file(rename=os.path.join(self.root, "kit.ma"))
        kit = cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [self._carry(self._cube("", "wall"), 7)]}).payload)
        cmds.lockNode("|data_export", lock=False, lockName=False)
        cmds.rename("|data_export", "old_data_export")
        DataNodes.ensure_path_rebase()
        began = []

        def also(*_args):
            if not began:
                began.append(1)
                cmds.file(kit, i=True, type="mayaAscii", ignoreVersion=True)

        tool = om.MSceneMessage.addCallback(om.MSceneMessage.kBeforeImport, also)
        try:
            cmds.file(kit, i=True, type="mayaAscii", ignoreVersion=True)
        finally:
            om.MMessage.removeCallback(tool)
        self.assertEqual((began, cmds.ls("*data_export*", type="transform")), ([1], ["old_data_export"]))

    def _baked_maps(self, path):
        """The map of each lightmaps entry of *path* that points at an object."""
        found = [(e["map"], self._models(path).get(e.get("name_id"))) for e in ptk.FbxMedia.records(path)["lightmaps"]["objects"]]
        self.assertEqual(len({at for _map, at in found if at}), len(found), found)
        return sorted(name for name, _at in found)

    def test_a_delivery_of_names_maya_cannot_hold(self):
        """Blender's ``fan.001``. Bug (2026-12-28): its entry was dropped."""
        entry = self._carry(self._cube("|RoomB", "fanFBXASC046001"), 1, name="fan.001", hierarchy=["RoomB", "fan.001"])
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [entry]}).payload)
        self.assertEqual(self._baked(self._write()), {"1.exr": "|RoomB|fan.001"})
        self.assertEqual(self._baked(self._write(kind="usd")), {"1.exr": "|RoomB|fanFBXASC046001"})

    def test_highlights_of_two_objects_of_one_name(self):
        """Of an older file, whose entries have no id. Bug (2026-12-28): neither had one."""
        self._cube("|RoomA", "lamp")
        self._cube("|RoomB", "lamp")
        self._cube("", "wall", 3.0)
        lamps = [{"name": "lamp", "hierarchy": [room, "lamp"]} for room in ("RoomA", "RoomB")]
        probe = {"map": "p.exr", "position": [0, 0, 0], "box": {"min": [0, 0, 0], "max": [1, 1, 1]}}
        wall = {"name": "wall", "map": "a.exr", "scaleOffset": [1, 1, 0, 0], "hierarchy": ["wall"]}
        record = {"objects": [wall], "probe": {**probe, "highlights": [{"map": "h.exr", "objects": lamps}]}}
        SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make(record).payload)
        for kind, at in (("fbx", "|"), ("usd", "/")):
            with self.subTest(kind):
                found, _records = self._pointed(self._write(kind=kind))
                ends = [str(path).split(at)[-2:] for path in found["lightmaps", "name", "lamp"]]
                self.assertEqual(ends, [["RoomA", "lamp"], ["RoomB", "lamp"]])

    def test_a_usd_of_no_delivery_holds_nothing_of_it(self):
        """A bridge's, or a person's own. Bug (2026-12-28): each prim the write added or moved
        kept a mark in its ``customData``."""
        self._skin()
        self._cube("|Rig|hip|knee", "held")
        from pxr import Usd

        for name, options in (("a.usda", {}), ("b.usda", {"single_root": True}), ("c.usdz", {"single_root": True})):
            with self.subTest(name):
                path = UsdUtils.export(os.path.join(self.root, name), selection_only=False, **options)
                self.assertNotIn("data_export", Usd.Stage.Open(path).Flatten().ExportToString())

    def test_two_lod_groups_of_one_name_have_an_id_each(self):
        """Bug (2026-12-27): two answered to the name, so neither had one."""
        for room in ("|RoomA", "|RoomB"):
            self._group(room)
        found, _records = self._pointed(self._write())
        self.assertEqual(found["lods", "name", "chair"], ["|RoomA|chair", "|RoomB|chair"])
        for level in ("chair_LOD0", "chair_LOD1"):
            self.assertEqual(found["lods", "levels", level], [f"|{room}|chair|{level}" for room in ("RoomA", "RoomB")])
        packed, _records = self._pointed(self._write(kind="usd"))
        self.assertEqual(packed["lods", "name", "chair"], ["/file2/RoomA/chair", "/file2/RoomB/chair"])

    def test_a_baked_object_is_told_from_an_unlit_one_of_its_name(self):
        self._lit("|RoomA", "bolt")
        self._cube("|RoomB", "bolt", 3.0)
        found, records = self._pointed(self._write())
        self.assertEqual(found["lightmaps", "name", "bolt"], ["|RoomA|bolt"])
        self.assertEqual(records["lightmaps"]["objects"][0]["hierarchy"], ["RoomA", "bolt"], "still what readers join on")

    def test_a_rigs_joints_and_the_parts_they_carry(self):
        base, arm = self._cube("|RoomA", "Base"), self._cube("|RoomA", "Arm", 2.0)
        self._cube("|RoomB", "Arm", 5.0)
        hinge = {"link": 1, "parent": 0, "type": "hinge", "position": [1, 0, 0], "aim": [1, 0, 0], "normal": [0, 0, 1]}
        rig = ArticulatedRig.create([base, arm], [hinge], name="arm")
        (joint,), part = cmds.ls(rig.joint(rig.joint_ids()[0]), long=True), cmds.ls("Arm", long=True)
        part = next(p for p in part if p.startswith(joint))
        name = joint.rpartition("|")[2]
        found, _records = self._pointed(self._write())
        self.assertEqual(found["articulation", "name", name], [joint])
        self.assertEqual(found["articulation", "node", "Arm"], [part])
        self.assertNotIn("name_path", rig.record()["joints"][0], "a solver reads none")

    def test_what_hangs_on_a_skins_joint_is_found_beside_its_skeleton(self):
        """Its prim is not where the node is: the exporter says where that was."""
        self._skin()
        self._fade(self._cube("|Rig|hip|knee", "held"))
        self._cube("|Rig", "held", 4.0)
        place = ("render_effects", "target", "held")
        for kind, at in (("fbx", {"|Rig|hip|knee|held"}), ("usd", {"/file2/Rig/held_1"})):
            with self.subTest(kind):
                found, _records = self._pointed(self._write(kind=kind))
                self.assertEqual(set(found[place]), at)

    def test_one_top_node_named_as_its_file_is_the_scenes(self):
        """A USD of several top nodes puts a root above them, of one none: the file
        says which, so ``|fan`` is not taken for ``|file1|fan``."""
        self._fade(self._cube("", "fan"))
        group = cmds.group(empty=True, name="file1")
        self._cube(group, "fan", 3.0)
        found, records = self._pointed(self._write("|file1", kind="usd"))
        self.assertEqual(set(found.get(("render_effects", "target", "fan"), [None])), {None}, records)

    def test_nothing_of_a_path_is_stored_or_told(self):
        """The scene's own carrier, the run's sidecar and what a snapshot holds."""
        self._lit("|RoomA", "bolt")
        self._group("|RoomB")
        from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords

        LightmapRecords.refresh_export_metadata()
        self.assertNotIn("_path", SR.LIGHTMAPS.read_text(DataNodes))
        snapshot = FbxUtils.publish(ptk.ExportContext())
        self.assertIn('"name_path"', snapshot.written["lods"], "what the file's writer is given")
        for spec in (SR.LODS, SR.LIGHTMAPS):
            self.assertNotIn("_path", json.dumps(snapshot.record(spec)))


if __name__ == "__main__":
    unittest.main()
