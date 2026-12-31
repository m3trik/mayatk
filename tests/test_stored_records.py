# !/usr/bin/python
# coding=utf-8
"""What a scene's stored records are to a write, in Maya.

A delivery opened again holds the records of its bakes and rigs and none of the
marks they are made from. A write states them (``ptk.ExportSnapshot.compose``):
what each tool says now, then what stands of every data node's, the scene's own
first, joined by node. It never edits one. Added: 2026-12-26
"""

import contextlib
import json
import os
import shutil
import unittest
from unittest import mock

import maya.cmds as cmds
import pythontk as ptk

from base_test import MayaTkTestCase

from mayatk.env_utils._env_utils import EnvUtils
from mayatk.env_utils.fbx_utils import FbxUtils
from mayatk.env_utils.handoff_export import MayaExportMixin
from mayatk.env_utils.reference_manager._reference_manager import ReferenceManager
from mayatk.env_utils.scene_exporter._scene_exporter import SceneExporter
from mayatk.light_utils.lightmap_baker.lightmap_records import LightmapRecords
from mayatk.mat_utils.render_opacity.render_effects import RenderEffects
from mayatk.node_utils.data_nodes import DataNodes
from mayatk.rig_utils.articulated_rig import ArticulatedRig
from mayatk.rig_utils.shadow_rig import ShadowRig

SR, SCENE = ptk.SceneRecords, ptk.Scope.DELIVERABLE


class _Bridge(MayaExportMixin, ptk.HandoffBridge):
    include_data_export = True


class _Case(MayaTkTestCase):
    def setUp(self):
        super().setUp()
        store = ptk.TempArtifacts.scoped("mtk_stored_records")
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)
        self.addCleanup(FbxUtils.reset_export)
        self.root, self._files = store.dir_path(), 0
        project = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, project, openWorkspace=True)
        os.makedirs(os.path.join(self.root, "project", "sourceimages"))
        cmds.workspace(os.path.join(self.root, "project"), openWorkspace=True)
        cmds.workspace(fileRule=("sourceImages", "sourceimages"))
        cmds.file(new=True, force=True)
        cmds.undoInfo(state=True, infinity=True)

    # ---- the scene
    def _lit(self, name, texture="", parent=None, x=0.0):
        """A cube with the mark a bake of *texture* leaves."""
        cube = cmds.polyCube(name=name)[0]
        if parent:
            cube = cmds.parent(cube, parent)[0]
        cube = cmds.ls(cube, long=True)[0]
        cmds.setAttr(f"{cube}.translateX", x)
        if texture:
            cmds.polyUVSet(cube, copy=True, uvSet="map1", newUVSet="lightmap")
            cmds.addAttr(cube, longName="lightmapInfo", dataType="string")
            mark = {"map": texture, "scaleOffset": [1, 1, 0, 0], "uv_set": "lightmap", "uv": 1}
            cmds.setAttr(f"{cube}.lightmapInfo", json.dumps(mark), type="string")
        return cube

    def _reopened(self, *cubes):
        """Publish the marks of *cubes* and take them off: what a delivery opened
        again holds, in place."""
        LightmapRecords.refresh_export_metadata()
        for cube in cubes:
            cmds.deleteAttr(f"{cube}.lightmapInfo")

    def _save(self, name):
        path = os.path.join(self.root, name)
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        return path

    def _module(self, name, *objects, own=True):
        """A saved scene of *objects*, ``(name, texture)``, holding their records."""
        cubes = [self._lit(leaf, texture) for leaf, texture in objects]
        self._reopened(*cubes)
        path = self._save(name)
        cmds.file(new=True, force=True)
        return path

    def _delivery(self, *objects):
        """A delivered FBX of *objects*."""
        for name, texture in objects:
            self._lit(name, texture)
        LightmapRecords.refresh_export_metadata()
        path = self._exporter()
        cmds.file(new=True, force=True)
        return path

    def _stores(self, private=True):
        """Every text on every data node of the scene, a module's too."""
        names = ("data_export*", *(("data_internal*",) if private else ()))
        found = {}
        for node in cmds.ls(*names, *(f"*:{n}" for n in names), long=True, recursive=True) or []:
            for name in cmds.listAttr(node, userDefined=True) or []:
                text = cmds.getAttr(f"{node}.{name}", type=True) == "string"
                value = cmds.getAttr(f"{node}.{name}") if text else ""
                if value:
                    found[f"{node}.{name}"] = value
        return found

    # ---- the routes
    def _path(self, extension="fbx"):
        self._files += 1
        return os.path.join(self.root, f"file{self._files}.{extension}")

    @staticmethod
    def _tops():
        return [
            node
            for node in cmds.ls(assemblies=True, long=True)
            if not cmds.listRelatives(node, shapes=True, type="camera") and "data_export" not in node
        ]

    def _handoff(self, objects=None):
        path = self._path()
        _Bridge()._export_payload(objects or self._tops(), path, {"INCLUDE_ANIMATION": False})
        return path

    def _exporter(self, objects=None, extension="fbx", **tasks):
        self._files += 1
        name = f"file{self._files}"
        SceneExporter(log_level="ERROR").perform_export(
            export_dir=self.root,
            objects=objects or self._tops(),
            output_name=name,
            tasks={"export_data_node": True, "output_format": extension, **tasks},
        )
        return os.path.join(self.root, f"{name}.{extension}")

    def _file_export(self, objects=None):
        FbxUtils.enable_auto_takes()  # the session hook
        self.addCleanup(FbxUtils.disable_auto_takes)
        path, held = self._path(), DataNodes.get_export_node(create=False)
        if objects:
            cmds.select([*objects, *([held] if held else [])], replace=True)
        kind = {"exportSelected": True} if objects else {"exportAll": True}
        cmds.file(path, force=True, options="v=0;", type="FBX export", **kind)
        return path

    def _export_scene(self, objects=None):
        path = self._path()
        held = DataNodes.get_export_node(create=False)
        if objects:
            cmds.select([*objects, *([held] if held else [])], replace=True)
        EnvUtils.export_scene(path, "fbx", selection_only=bool(objects))
        return path

    def _routes(self):
        return {
            "hand-off": self._handoff,
            "Scene Exporter": self._exporter,
            "File > Export": self._file_export,
            "Export Scene": self._export_scene,
        }

    def _stated(self, path, spec=SR.LIGHTMAPS):
        """The payload the one data node of the file states of *spec*, held to be on
        one alone; without the ids, which are new in every file."""
        rows = ptk.FbxFile.load(path).user_properties(spec.key, named=True)
        self.assertLessEqual(len(rows), 1, "one record on one data node")
        return spec.without_ids(spec.decode(rows[0][1])) if rows else None

    def _maps(self, path):
        """``{object: map}`` of the lightmaps the file states."""
        payload = self._stated(path) or {}
        maps = {o["name"]: o["map"] for o in payload.get("objects", [])}
        self.assertLessEqual(set(maps), set(ptk.FbxFile.load(path).object_names("Model")), "each a node of it")
        return maps

    def _written(self, objects=None):
        """``(route, file)`` of each route writing *objects*, and the scene held
        the same after each."""
        files = []
        for name, route in self._routes().items():
            before = self._stores(private=False)
            files.append((name, route(objects)))
            self.assertEqual(self._stores(private=False), before, (name, "a write edits no record"))
        return files



class TestAModuleBroughtIn(_Case):
    """Its data node stands beside the scene's own, or is merged into it: every file
    states both. The first export deleted the module's, or the merge dropped it."""

    OWN, MODULE = ("Mine", "mine.exr"), ("Crate", "crate.exr")

    def _own(self):
        self._lit(*self.OWN, x=5.0)
        LightmapRecords.refresh_export_metadata()

    def _ships_both(self, module="Crate"):
        for _ in range(2):
            for route, path in self._written():
                with self.subTest(route=route):
                    maps = {name.rsplit(":", 1)[-1]: texture for name, texture in self._maps(path).items()}
                    self.assertEqual(maps, dict([self.OWN, self.MODULE]))

    def test_a_delivery_by_file_import(self):
        path = self._delivery(self.MODULE)
        self._own()
        cmds.file(path, i=True, type="FBX", mergeNamespacesOnClash=False, namespace="MOD")
        self._ships_both()

    def test_a_delivery_by_our_import(self):
        path = self._delivery(self.MODULE)
        self._own()
        FbxUtils.import_scene(path)
        self._ships_both()

    def test_a_scene_file_by_import(self):
        path = self._module("module.ma", self.MODULE)
        self._own()
        cmds.file(path, i=True, type="mayaAscii", mergeNamespacesOnClash=False, namespace="MOD")
        self._ships_both()

    def test_a_reference(self):
        path = self._module("module.ma", self.MODULE)
        self._own()
        cmds.file(path, reference=True, namespace="MOD")
        self._ships_both()

    def test_a_reference_imported_and_merged(self):
        path = self._module("module.ma", self.MODULE)
        self._own()
        cmds.file(path, reference=True, namespace="MOD")
        ReferenceManager().import_references()
        self.assertEqual(len(DataNodes.get_export_nodes()), 1)
        self._ships_both()

    def test_a_reference_made_local_under_the_names_it_gets(self):
        """Grouped, and one of its names the scene's own already: each entry follows its
        object, whatever the import called it."""
        cubes = [self._lit("Mine", "theirs.exr", parent=cmds.group(empty=True, name="Kit")), self._lit("Crate", "crate.exr")]
        self._reopened(*cubes)
        path = self._save("module.ma")
        for mode in ("remove", "keep", "root"):
            cmds.file(new=True, force=True)
            self._own()
            cmds.file(path, reference=True, namespace="MOD")
            ReferenceManager().import_references(namespace_mode=mode)
            self.assertEqual(len(DataNodes.get_export_nodes()), 1)
            (kit,) = cmds.ls("Kit", "MOD:Kit", long=True)
            (theirs,), (crate,) = cmds.listRelatives(kit, fullPath=True), cmds.ls("Crate", "MOD:Crate", long=True)
            for node, texture in (("|Mine", "mine.exr"), (theirs, "theirs.exr"), (crate, "crate.exr")):
                with self.subTest(mode=mode, node=node):
                    payload = self._stated(self._exporter([node])) or {}
                    self.assertEqual([o["map"] for o in payload.get("objects", [])], [texture])

    def test_two_of_one_name_made_local_beside_a_third(self):
        """The one at the top is numbered, the grouped one keeps its name: each entry
        by its whole path."""
        cubes = [self._lit("Mine", "grouped.exr", parent=cmds.group(empty=True, name="Kit")), self._lit("Mine", "top.exr")]
        self._reopened(*cubes)
        path = self._save("module.ma")
        cmds.file(new=True, force=True)
        self._own()
        cmds.file(path, reference=True, namespace="MOD")
        ReferenceManager().import_references(namespace_mode="remove")
        (grouped,) = cmds.listRelatives("Kit", fullPath=True)
        (top,) = set(cmds.ls("|Mine*", type="transform")) - {"|Mine", "Mine"}
        for node, texture in ((grouped, "grouped.exr"), (top, "top.exr"), ("|Mine", "mine.exr")):
            with self.subTest(node=node):
                objects = self._stated(self._exporter([node]))["objects"]
                self.assertEqual([o["map"] for o in objects], [texture])

    def test_a_record_that_names_a_node_alone_made_local(self):
        """A shadow plane's says no path: grouped, its entry has the
        name the import gave the plane, and nothing before it."""
        (plane,) = cmds.parent(self._lit("Mine"), cmds.group(empty=True, name="Kit"))
        entry = {"name": plane, "intensity": 0.25, "source": "", "source_type": "point", "source_size": 0.1, "source_angle": 0.0, "contact": ""}
        DataNodes.write(SCENE, SR.SHADOWS.key, SR.SHADOWS.make({"planes": [entry]}).text)
        path = self._save("module.ma")
        cmds.file(new=True, force=True)
        cmds.file(path, reference=True, namespace="MOD")
        ReferenceManager().import_references(namespace_mode="keep")
        planes = (self._stated(self._exporter(), SR.SHADOWS) or {}).get("planes", [])
        self.assertEqual([(p["name"], p["intensity"]) for p in planes], [("MOD:Mine", 0.25)])

    def test_a_referenced_rig_is_stated_once(self):
        """By the names its file has, of the reference it came by: two of one file hold
        the same nodes, by the same ids."""
        base, arm = self._lit("Base"), self._lit("Arm", x=2.0)
        hinge = {"link": 1, "parent": 0, "type": "hinge", "position": [1, 0, 0], "aim": [1, 0, 0], "normal": [0, 0, 1]}
        rig = ArticulatedRig.create([base, arm], [hinge], name="lamp")
        joint = rig.record()["joints"][0]["name"]
        path = self._save("module.ma")
        cmds.file(new=True, force=True)
        for spaces in (("A",), ("A", "B")):
            cmds.file(path, reference=True, namespace=spaces[-1])
            file = self._exporter()
            rigs = self._stated(file, SR.ARTICULATION)["rigs"]
            stated = sorted((r["joints"][0]["name"], *(g["node"] for g in r["grab"])) for r in rigs)
            with self.subTest(references=len(spaces)):
                self.assertEqual(stated, [(f"{s}:{joint}", f"{s}:Arm") for s in spaces])
                self.assertLessEqual({n for names in stated for n in names}, set(ptk.FbxFile.load(file).object_names("Model")))

    def test_an_object_renamed_right_after_the_import(self):
        """Nothing of ours ran in between: the import itself says which node is meant."""
        delivery, module = self._delivery(self.MODULE), self._module("module.ma", self.MODULE)
        for route, bring in {
            "import_scene": lambda: FbxUtils.import_scene(delivery),
            "File > Import": lambda: cmds.file(delivery, i=True, type="FBX"),
            "a scene file": lambda: cmds.file(module, i=True, namespace="MOD", mergeNamespacesOnClash=False),
        }.items():
            cmds.file(new=True, force=True)
            bring()
            (crate,) = cmds.ls("Crate", "MOD:Crate", long=True)
            cmds.rename(crate, "Barrel")
            with self.subTest(route=route):
                self.assertEqual(self._maps(self._exporter()), {"Barrel": "crate.exr"})
                path = self._save("renamed.ma")
                cmds.file(path, open=True, force=True)
                self.assertEqual(self._maps(self._exporter()), {"Barrel": "crate.exr"}, "saved and opened")

    def test_a_namespace_taken_off_right_after_the_import(self):
        path = self._module("module.ma", self.OWN)
        self._own()
        cmds.file(path, i=True, namespace="MOD", mergeNamespacesOnClash=False)
        cmds.namespace(removeNamespace="MOD", mergeNamespaceWithRoot=True)
        self.assertEqual(set(self._maps(self._exporter())), {"Mine", "Mine1"})

    def test_one_module_brought_in_twice_grouped(self):
        path = self._module("module.ma", self.MODULE)
        for group in ("First", "Second"):
            cmds.file(path, i=True, groupReference=True, groupName=group)
        for only in ("|First", "|Second"):
            payload = self._stated(self._exporter([only]))
            self.assertEqual([o["hierarchy"][0] for o in payload["objects"]], [only[1:]])

    def test_two_deliveries_and_no_record_of_its_own(self):
        first, second = self._delivery(self.OWN), self._delivery(self.MODULE)
        FbxUtils.import_scene(first)
        FbxUtils.import_scene(second)
        self._ships_both()

    def test_one_delivery_twice_is_two(self):
        """Each import of ours has a stamp of its own, on its objects and in its lists."""
        path = self._delivery(self.MODULE)
        for _ in range(2):
            FbxUtils.import_scene(path)
        lists = [json.loads(c.values[SR.LIGHTMAPS.key])["objects"] for c in DataNodes.carriers() if c.values]
        ids = [entry["name_id"] for entries in lists for entry in entries]
        self.assertEqual(len({id.partition(".")[0] for id in ids}), 2, ids)
        self.assertEqual([len(DataNodes.nodes_carrying()[id]) for id in ids], [1, 1])
        for route, path in self._written():
            with self.subTest(route=route):
                self.assertEqual(self._maps(path), dict.fromkeys(("Crate", "Crate1"), "crate.exr"))

    def _stated_by(self, act):
        """The maps the next file states once *act* ran on a scene with nothing in it."""
        cmds.file(new=True, force=True)
        act()
        return self._maps(self._exporter())

    def test_a_delivery_of_the_release_before(self):
        """The viewer and the engine refuse its records, a scene never does: they are its
        from the import on. Bug (2026-12-29): the next file held none, and a bake of
        another object wrote over them."""
        path = self._delivery(self.MODULE)
        with open(path, "r+b") as file:
            now, old = (f'"version": {v}, "objects"'.encode() for v in (SR.LIGHTMAPS.version, 4))
            data = file.read()
            self.assertIn(now, data)
            file.seek(0)
            file.write(data.replace(now, old))
        for route, bring in {
            "import_scene": lambda: FbxUtils.import_scene(path),
            "File > Import": lambda: cmds.file(path, i=True, type="FBX"),
        }.items():
            with self.subTest(route=route):
                self.assertEqual(self._stated_by(bring), dict([self.MODULE]))
                self._own()
                self.assertEqual(self._maps(self._exporter()), dict([self.OWN, self.MODULE]), "another baked")

    def test_a_scene_file_that_references_a_delivery(self):
        """What it references is that file's: no edit on it, so a bake made there since is
        seen. Bug (2026-12-29): the import wrote its new stamp on the module's nodes and
        whole lists, as reference edits."""
        delivery = self._delivery(self.MODULE)
        FbxUtils.import_scene(delivery)
        module = self._save("module.ma")
        cmds.file(new=True, force=True)
        self._own()
        cmds.file(module, reference=True, namespace="MOD")
        shot = self._save("shot.ma")
        cmds.file(new=True, force=True)
        EnvUtils.import_scene_file(shot)
        edits = [e for r in cmds.file(query=True, reference=True) for e in cmds.referenceQuery(r, editStrings=True)]
        self.assertEqual([e for e in edits if "setAttr" in e], [])
        self._ships_both()
        work = self._save("work.ma")
        self._baked_again(module)
        cmds.file(work, open=True, force=True)
        self.assertEqual(self._maps(self._exporter()), {"Mine": "mine.exr", "MOD:Crate": "again.exr"})

    @staticmethod
    def _baked_again(module):
        """Another map in the records of the scene file *module*."""
        cmds.file(module, open=True, force=True)
        plug = f"{DataNodes.get_export_node(create=False)}.{SR.LIGHTMAPS.key}"
        cmds.setAttr(plug, cmds.getAttr(plug).replace("crate.exr", "again.exr"), type="string")
        cmds.file(save=True, force=True)

    def test_a_scene_file_referenced_and_brought_in_as_well(self):
        """What came in is its own: a later bake in the file it came from is not its. Bug
        (2026-12-29): it kept that file's stamp, so that file's list spoke for it too."""
        FbxUtils.import_scene(self._delivery(self.MODULE))
        module = self._save("module.ma")
        cmds.file(new=True, force=True)
        self._own()
        cmds.file(module, reference=True, namespace="MOD")
        EnvUtils.import_scene_file(module)
        work = self._save("work.ma")
        self._baked_again(module)
        cmds.file(work, open=True, force=True)
        ships = {"Mine": "mine.exr", "Crate": "crate.exr", "MOD:Crate": "again.exr"}
        self.assertEqual(self._maps(self._exporter()), ships)

    def test_an_undo_after_our_import_takes_no_id_back(self):
        """Bug (2026-12-29): each id was a step of its own, so one Ctrl+Z left an object
        and its list apart, and the next file held no lightmap of it."""
        delivery = self._delivery(self.MODULE)
        FbxUtils.import_scene(delivery)
        module = self._save("module.ma")
        for route, bring in {
            "import_scene": lambda: FbxUtils.import_scene(delivery),
            "import_scene_file": lambda: EnvUtils.import_scene_file(module),
        }.items():
            cmds.file(new=True, force=True)
            bring()
            with contextlib.suppress(RuntimeError):  # there is nothing to undo
                cmds.undo()
            with self.subTest(route=route):
                self.assertEqual(self._maps(self._exporter()), dict([self.MODULE]))

    def test_a_scene_file_with_an_id_no_one_may_write(self):
        """Bug (2026-12-29): the new stamp stopped at the locked one, and the lists and the
        objects written before it said two."""
        path = self._delivery(self.OWN, self.MODULE)
        FbxUtils.import_scene(path)
        module = self._save("module.ma")
        for name in ("Mine", "Crate"):
            cmds.file(module, open=True, force=True)
            cmds.setAttr(f"{name}.{SR.OBJECT_ID}", lock=True)
            locked = self._save("locked.ma")
            with self.subTest(locked=name), self.assertLogs("pythontk", "WARNING") as said:
                self.assertEqual(self._stated_by(lambda: EnvUtils.import_scene_file(locked)), dict([self.OWN, self.MODULE]))
            self.assertIn(f"{name}.{SR.OBJECT_ID}", said.output[0])

    def test_a_grouped_modules_record_ships(self):
        """Grouped by hand, its data node with it."""
        path = self._module("module.ma", self.MODULE)
        self._own()
        cmds.file(path, i=True, type="mayaAscii", mergeNamespacesOnClash=False, namespace="MOD")
        group = cmds.group("MOD:Crate", "MOD:data_export", name="Module")
        self.assertTrue(group)
        self._ships_both()

    def test_a_module_deleted_ships_nothing(self):
        path = self._module("module.ma", self.MODULE)
        self._own()
        cmds.file(path, i=True, type="mayaAscii", mergeNamespacesOnClash=False, namespace="MOD")
        cmds.delete("MOD:Crate")
        for route, path in self._written():
            with self.subTest(route=route):
                self.assertEqual(self._maps(path), dict([self.OWN]))


class TestAWriteChangesNoStore(_Case):
    """A cancel in the restore that ended a write lost what it had not put back."""

    def setUp(self):
        super().setUp()
        cubes = [self._lit(name, f"{name.lower()}.exr") for name in ("Wall", "Floor", "Roof")]
        self._reopened(*cubes)
        self.scene = self._save("scene.ma")

    def _steps(self, stack, stop=None):
        """Count each step of a write that could change a store or ends one, and
        cancel at the *stop*-th: before it, and after it."""
        taken = []

        def step(name):
            taken.append(name)
            if len(taken) == stop:
                raise KeyboardInterrupt(name)

        def watched(owner, name):
            real = getattr(owner, name)

            def run(*args, **kwargs):
                step(f"before {name}")
                result = real(*args, **kwargs)
                step(f"after {name}")
                return result

            stack.enter_context(mock.patch.object(owner, name, run))

        for name in ("write", "remove", "write_module", "ensure_export", "ensure_internal"):
            watched(DataNodes, name)
        for name in ("stage", "publish", "finish_write", "end_export"):
            watched(FbxUtils, name)
        watched(ptk.FbxMedia, "state_records")
        return taken

    def test_a_cancel_at_any_step_leaves_every_store_as_it_was(self):
        for name, route in self._routes().items():
            objects = ["|Wall"]
            cmds.file(self.scene, open=True, force=True)
            with contextlib.ExitStack() as stack:
                steps = self._steps(stack)
                self.assertEqual(self._maps(route(objects)), {"Wall": "wall.exr"}, name)
            after = self._stores()  # with what the route keeps for itself, a baseline
            self.assertGreater(len(steps), 4, name)
            for stop in range(1, len(steps) + 1):
                cmds.file(self.scene, open=True, force=True)
                before = self._stores()
                with self.subTest(route=name, step=steps[stop - 1], stop=stop), contextlib.ExitStack() as stack:
                    self._steps(stack, stop)
                    with contextlib.suppress(BaseException):
                        route(objects)
                now = self._stores()
                changed = {k for k in {*before, *now} if before.get(k) != now.get(k)}
                self.assertFalse([k for k in changed if "data_export" in k], (name, steps[stop - 1]))
                self.assertFalse([k for k in changed if now.get(k) != after.get(k)], (name, steps[stop - 1]))
                if steps[stop - 1] != "before end_export":
                    self.assertEqual(int(FbxUtils._export_depth), 0, (name, steps[stop - 1]))
                FbxUtils.end_export()  # the one a cancel before it left open


class TestANodeThatIsGone(_Case):
    """Its entry is left out of a file and stays in the scene, for an undo that brings
    the node back. An export, or a save, dropped it for good."""

    def setUp(self):
        super().setUp()
        self._reopened(self._lit("Wall", "wall.exr"), self._lit("Floor", "floor.exr"))

    def _undone(self, name):
        for _ in range(12):
            if cmds.objExists(name):
                return
            cmds.undo()
        self.fail(f"no undo brought {name} back")

    def _acts(self):
        return {**self._routes(), "a save": lambda: self._save("gone.ma")}

    def test_deleted_then_written_then_undone(self):
        for name, act in self._acts().items():
            with self.subTest(act=name):
                cmds.delete("Wall")
                path = act()
                if name != "a save":
                    self.assertEqual(self._maps(path), {"Floor": "floor.exr"})
                self._undone("Wall")
                self.assertEqual(self._maps(self._exporter()), {"Wall": "wall.exr", "Floor": "floor.exr"})

    def test_renamed_then_written_then_undone(self):
        for name, act in self._acts().items():
            with self.subTest(act=name):
                cmds.rename("Wall", "Wand")
                path = act()
                if name != "a save":
                    self.assertEqual(self._maps(path), {"Wand": "wall.exr", "Floor": "floor.exr"})
                self._undone("Wall")
                self.assertEqual(self._maps(self._exporter()), {"Wall": "wall.exr", "Floor": "floor.exr"})

    def test_a_node_made_since_under_the_name_inherits_nothing(self):
        cmds.delete("Wall")
        self._lit("Wall")
        self.assertEqual(self._maps(self._exporter()), {"Floor": "floor.exr"})
        path = self._save("another.ma")
        cmds.file(path, open=True, force=True)
        self.assertFalse(cmds.file(query=True, modified=True), "opening edits nothing")
        self.assertEqual(self._maps(self._exporter()), {"Floor": "floor.exr"}, "saved and opened again")

    def test_an_unloaded_reference_keeps_its_entry(self):
        """Two references of one module, and one with a renaming prefix."""
        cmds.file(new=True, force=True)
        module = self._module("module.ma", ("Crate", "crate.exr"))
        for options in ({"namespace": "N1"}, {"namespace": "N2"}, {"renamingPrefix": "mod"}):
            with self.subTest(**options):
                cmds.file(new=True, force=True)
                cmds.file(module, reference=True, namespace="N0")
                cmds.file(module, reference=True, **options)
                crate = next(n for n in cmds.ls("*Crate", "*:Crate", type="transform") if not n.startswith("N0"))
                # The scene's own record of it, as a bake of the assembly leaves it.
                entry = {"name": crate, "map": "own.exr", "scaleOffset": [1, 1, 0, 0]}
                SR.LIGHTMAPS.save(DataNodes, SR.LIGHTMAPS.make({"objects": [entry]}).payload)
                self.assertEqual(self._maps(self._exporter())[crate], "own.exr")
                node = cmds.referenceQuery(crate, referenceNode=True)
                cmds.file(unloadReference=node)
                self.assertEqual(self._maps(self._handoff()), {"N0:Crate": "crate.exr"})
                self._save("assembly.ma")
                cmds.file(loadReference=node)
                self.assertEqual(self._maps(self._exporter())[crate], "own.exr")


class TestAnObjectAnArtistCopied(_Case):
    """A copy carries the id of what it is made of, and is that object: a delivery's record
    of the one is the other's. Bug (2026-12-29): it was the first object's alone, so with
    that deleted it was gone for good."""

    def _bring(self, *paths):
        cmds.file(new=True, force=True)
        for path in paths:
            FbxUtils.import_scene(path)
        cmds.flushUndo()

    def _meant(self, path, spec=SR.LIGHTMAPS, field="name"):
        """The objects of the file each entry of it points at, by the ids they carry."""
        at = {}
        for name, id in ptk.FbxFile.load(path).user_properties(SR.OBJECT_ID, named=True):
            at.setdefault(id.decode(), []).append(name)
        held = spec.pointers(ptk.FbxMedia.records(path).get(spec.key) or {})
        return sorted(sorted(at.get(entry.get(field + spec.ID), ())) for entry, of in held if of == field)

    def _back(self, uuid):
        """Undo until the scene has the node of *uuid* again."""
        for _ in range(20):
            if cmds.ls(uuid):
                return
            cmds.undo()
        self.fail("no undo brought it back")

    def test_beside_its_original_and_with_that_deleted(self):
        path = self._delivery(("fan", "fan.exr"))
        for route, bring in {
            "import_scene": lambda: self._bring(path),
            "File > Import": lambda: cmds.file(path, i=True, type="FBX"),
        }.items():
            for saved in (False, True):
                with self.subTest(route=route, saved=saved):
                    cmds.file(new=True, force=True)
                    bring()
                    for name in ("c1", "c2"):
                        cmds.duplicate("fan", name=name)
                    self.assertEqual(self._meant(self._exporter()), [["c1"], ["c2"], ["fan"]], "an entry of each, for each has an id")
                    (fan,) = cmds.ls("fan", uuid=True)
                    cmds.delete("fan")
                    if saved:
                        self._save("copies.ma")
                    self._lit("fan", x=9.0)  # another object of the old name
                    self.assertEqual(self._meant(self._exporter()), [["c1"], ["c2"]])
                    self._back(fan)
                    self.assertEqual(self._meant(self._exporter()), [["c1"], ["c2"], ["fan"]], "undone")
                    self._save("undone.ma")
                    cmds.file(os.path.join(self.root, "undone.ma"), open=True, force=True)
                    self.assertEqual(self._meant(self._exporter()), [["c1"], ["c2"], ["fan"]], "saved and opened")

    def test_of_a_delivery_that_is_here_twice(self):
        path = self._delivery(("fan", "fan.exr"))
        self._bring(path, path)
        cmds.duplicate("fan", name="copy")
        self.assertEqual(self._meant(self._exporter()), [["copy"], ["fan"], ["fan1"]])
        cmds.delete("fan")
        self.assertEqual(self._meant(self._exporter()), [["copy"], ["fan1"]])

    def test_out_of_the_namespace_it_was_referenced_in(self):
        path = self._delivery(("fan", "fan.exr"))
        self._bring(path)
        module = self._save("module.ma")
        cmds.file(new=True, force=True)
        cmds.file(module, reference=True, namespace="M")
        cmds.rename(cmds.duplicate("M:fan")[0], ":copy")
        self.assertEqual(self._meant(self._exporter()), [["M:fan"], ["copy"]])
        shot = self._save("shot.ma")
        cmds.file(new=True, force=True)
        EnvUtils.import_scene_file(shot)
        self.assertEqual(self._meant(self._exporter()), [["M:fan"], ["copy"]], "its list is the module's still")

    def test_out_of_a_reference_that_is_not_loaded(self):
        """Bug (2026-12-29): the import gave the copy a stamp of its own, for nothing in the
        scene held the old one, and the reference loaded again spoke for it no more."""
        self._bring(self._delivery(("fan", "fan.exr")))
        module = self._save("module.ma")
        cmds.file(new=True, force=True)
        cmds.file(module, reference=True, namespace="M")
        cmds.rename(cmds.duplicate("M:fan")[0], ":copy")
        cmds.file(unloadReference=cmds.referenceQuery("M:fan", referenceNode=True))
        shot = self._save("shot.ma")
        cmds.file(new=True, force=True)
        EnvUtils.import_scene_file(shot)
        for path in cmds.file(query=True, reference=True):
            cmds.file(loadReference=cmds.referenceQuery(path, referenceNode=True))
        self.assertEqual(self._meant(self._exporter()), [["M:fan"], ["copy"]])

    def test_a_fade_no_copy_was_given(self):
        """One id on both left it out of the file: no id told the one that fades."""
        self._bring(self._delivery(("fan", "fan.exr")))
        cmds.duplicate("fan", name="copy")
        RenderEffects.create(objects=["fan"], mode="attribute")
        RenderEffects.key_fade(["fan"], start=5, end=20, direction="in")
        path = self._exporter()
        self.assertEqual(self._meant(path), [["copy"], ["fan"]])
        self.assertEqual(self._meant(path, SR.VISIBILITY, "target"), [["fan"]])

    def test_a_chain_copied_whole(self):
        """Its levels by the group each is under, whichever computes the record."""
        group = cmds.createNode("lodGroup")
        for n in range(2):
            level = self._lit(f"fan_LOD{n}", "fan.exr")
            cmds.polySmooth(level, divisions=1 - n)
            cmds.parent(level, group)
        cmds.rename(group, "fan")
        LightmapRecords.refresh_export_metadata()
        self._bring(self._exporter())
        cmds.duplicate("fan", name="copy")
        path = self._exporter()
        self.assertEqual([at for each in self._meant(path, SR.LODS) for at in each], ["copy", "fan"])
        levels = {f"fan_LOD{n}" for n in range(2)}
        self.assertEqual(self._meant(path), sorted([level] for level in levels for _ in range(2)), "a map of each")
        held = ptk.FbxMedia.records(path)
        lit = [entry["name_id"] for entry in held["lightmaps"]["objects"]]
        self.assertEqual(sorted(id for group in held["lods"]["groups"] for id in group["levels_id"]), sorted(lit), "the group's own")
        cmds.delete("fan")
        path = self._exporter()
        self.assertEqual((self._meant(path, SR.LODS), self._meant(path)), ([["copy"]], [[level] for level in sorted(levels)]))


class TestAFileStatesWhatItShips(_Case):
    def test_another_object_of_the_name_is_not_it(self):
        """The record names its objects by their paths; an unbaked twin sent alone
        shipped the other one's lightmap."""
        a, b = (cmds.group(empty=True, name=name) for name in "AB")
        body = self._lit("Body", "body.exr", parent=a)
        self._lit("Body", parent=b)
        self._reopened(body)
        for route, path in self._written(["|B"]):
            with self.subTest(route=route):
                self.assertEqual(self._maps(path), {})
        for route, path in self._written(["|A"]):
            with self.subTest(route=route):
                self.assertEqual(self._maps(path), {"Body": "body.exr"})

    def test_export_scene_in_a_session_no_tool_was_used_in(self):
        """Nothing had put the session's export hook in place, so the file held the data
        nodes as they stood: a module's whole, and a record of a node that was gone."""
        module = self._module("module.ma", ("Crate", "crate.exr"))
        self._reopened(self._lit("Wall", "wall.exr"), self._lit("Floor", "floor.exr"))
        cmds.file(module, reference=True, namespace="MOD")
        cmds.delete("Floor")
        with contextlib.ExitStack() as stack:
            stack.callback(FbxUtils._sync_auto_export_hook)
            for name, none in (("_session_producers", set()), ("_session_stagers", {}), ("_explicit_auto_takes", False)):
                stack.enter_context(mock.patch.object(FbxUtils, name, none))
            FbxUtils._sync_auto_export_hook()
            self.assertFalse(FbxUtils.is_auto_takes_enabled())
            path = self._export_scene()
            self.assertFalse(FbxUtils.is_auto_takes_enabled(), "the session's File > Export is as it was")
        self.assertEqual(self._maps(path), {"Wall": "wall.exr", "MOD:Crate": "crate.exr"})

    def test_a_references_data_node_never_ships_whole(self):
        """It went past the narrowing, a task's exclusion and a tool's refusal."""
        module = self._module("module.ma", ("Crate", "crate.exr"), ("Lid", "lid.exr"))
        cmds.file(module, reference=True, namespace="MOD")
        audio = SR.AUDIO.make({"events": [{"track": "voice", "clip": "a", "start": 0.0}]})
        cmds.addAttr("MOD:data_export", longName=SR.AUDIO.key, dataType="string")
        cmds.setAttr(f"MOD:data_export.{SR.AUDIO.key}", audio.text, type="string")
        self._lit("Mine", "mine.exr")
        LightmapRecords.refresh_export_metadata()
        for route, path in self._written(["|MOD:Crate", "|Mine"]):
            with self.subTest(route=route):
                self.assertEqual(self._maps(path), {"MOD:Crate": "crate.exr", "Mine": "mine.exr"})
                owners = {n for n, _v in ptk.FbxFile.load(path).user_properties(SR.LIGHTMAPS.key, named=True)}
                self.assertEqual(owners, {"data_export"})
                self.assertIsNone(self._stated(path, SR.AUDIO), "derived: the scene's producers' alone")

    def test_a_reparented_object_is_stated_where_it_stands(self):
        self._reopened(self._lit("Wall", "wall.exr"))
        cmds.group("Wall", name="Room")
        (entry,) = self._stated(self._exporter())["objects"]
        self.assertEqual(entry.get("hierarchy", ["Room", "Wall"]), ["Room", "Wall"])


class TestADeliveredPlane(_Case):
    """A delivery opened again has the plane, its stamps and its images, and no rig:
    what the rig was, and every length, is in the stored entry. A write states that
    one, with the images as the plane reads them now."""

    #: What differs between two hosts' stamps of one plane: every length.
    LENGTHS = ("sourceSize", "groundHeight", "footprintRadius", "objectHeight", "fadeHeight")
    EXTENT = ptk.ShadowRecord.HORIZON_EXTENT

    def _project(self, name):
        os.makedirs(os.path.join(self.root, name, "sourceimages"), exist_ok=True)
        cmds.file(new=True, force=True)
        cmds.workspace(os.path.join(self.root, name), openWorkspace=True)
        cmds.workspace(fileRule=("sourceImages", "sourceimages"))

    def _rigs(self, *names, pack=False):
        for x, name in enumerate(names):
            cube = cmds.polyCube(name=name, width=1 + x, height=2)[0]
            cmds.move(x * 6, 1, 0, cube)
            ShadowRig.create(cube, texture_res=32, rig_type="horizon", horizon_size=16, horizon_spans=2)
        if pack:
            ShadowRig.pack_atlas()

    def _deliver(self, *names, pack=False):
        """The file of a scene of rigs of *names*, and what it states, opened again in
        a project of its own."""
        self._project(f"rigs{self._files}")
        self._rigs(*names, pack=pack)
        path = self._exporter()
        stated = self._planes(path)
        self._open(path)
        return path, stated

    def _open(self, path):
        self._project(f"next{self._files}")
        FbxUtils.import_scene(path)
        self.assertFalse(cmds.ls(type="expression"), "no rig comes with it")

    def _planes(self, path, route="Scene Exporter"):
        """``{plane: entry}`` the file states, each image it names held to be in the
        Scene Exporter's; the other routes leave the maps to what sends the file."""
        entries = (self._stated(path, SR.SHADOWS) or {}).get("planes", [])
        if route == "Scene Exporter":
            held = {media["name"] for media in ptk.FbxMedia.embedded(path)}
            self.assertFalse({e[b]["texture"] for e in entries for b in ("horizon", "silhouette")} - held)
        return {entry["name"]: entry for entry in entries}

    @staticmethod
    def _numbers(entries):
        """*entries* without what an image is called."""
        out = {}
        for name, entry in entries.items():
            entry = out[name] = json.loads(json.dumps(entry))
            for block in (entry["horizon"], entry["silhouette"], entry["silhouette"].get("atlas") or {}):
                block.pop("texture", None)
        return out

    def _ships(self, expected):
        """Every route states *expected*, whatever the images are called."""
        for route, path in self._written():
            with self.subTest(route=route):
                self.assertEqual(self._numbers(self._planes(path, route)), self._numbers(expected))

    def test_it_ships_as_it_was_delivered(self):
        _path, stated = self._deliver("Box")
        self.assertTrue(stated["Box_shadow"]["source"])
        self.assertNotIn(SR.SHADOWS.key, FbxUtils.publish().noted, "no rig to bake its map again from")
        self._ships(stated)

    def test_the_stamps_of_another_host_are_not_read_as_this_ones(self):
        """Blender's are in meters and its frame is turned: read as Maya's, the shadow
        shrank a hundred times and flipped."""
        _path, stated = self._deliver("Box")
        for name in (*self.LENGTHS, *self.EXTENT):
            value = cmds.getAttr(f"Box_shadow.{name}")
            cmds.setAttr(f"Box_shadow.{name}", value / 100.0)
        self._ships(stated)

    def test_a_dial_turned_since_ships(self):
        _path, stated = self._deliver("Box")
        cmds.setAttr("Box_shadow.shadowIntensity", 0.25)
        cmds.setAttr("Box_shadow.fadeHeight", cmds.getAttr("Box_shadow.fadeHeight") * 2)
        entry = stated["Box_shadow"]
        entry.update(intensity=0.25, fade_height=entry["fade_height"] * 2)
        for route, path in self._written():
            with self.subTest(route=route):
                shipped, wanted = (self._numbers(each)["Box_shadow"] for each in (self._planes(path, route), stated))
                self.assertAlmostEqual(shipped.pop("fade_height"), wanted.pop("fade_height"), places=6)
                self.assertEqual(shipped, wanted)

    def test_a_missing_image_drops_nothing(self):
        """The file then states a map it does not hold, as it did when delivered."""
        _path, stated = self._deliver("Box")
        for _root, _dirs, names in os.walk(cmds.workspace(query=True, rootDirectory=True)):
            for name in names:
                if name.lower().endswith(".png"):
                    os.remove(os.path.join(_root, name))
        for name, route in self._routes().items():
            with self.subTest(route=name):
                (entry,) = self._stated(route(), SR.SHADOWS)["planes"]
                self.assertEqual(self._numbers({"Box_shadow": entry}), self._numbers(stated))

    def test_packed_and_unpacked_since(self):
        _path, stated = self._deliver("Box", "Cone")
        apart = self._numbers(stated)
        ShadowRig.pack_atlas()
        for route, path in self._written():
            with self.subTest(route=route):
                packed = self._planes(path, route)
                self.assertEqual(len({e["horizon"]["texture"] for e in packed.values()}), 1, "one atlas")
                rects = [tuple(e["horizon"]["rect"]) for e in packed.values()]
                self.assertEqual(len(set(rects)), 2)
                for name, entry in self._numbers(packed).items():
                    entry["horizon"].pop("rect"), entry["silhouette"].pop("atlas")
                    was = json.loads(json.dumps(apart[name]))
                    was["horizon"].pop("rect", None), was["silhouette"].pop("atlas", None)
                    self.assertEqual(entry, was)
        ShadowRig.unpack_atlas()
        self._ships(stated)

    def test_a_packed_delivery_unpacked_since(self):
        _path, stated = self._deliver("Box", "Cone", pack=True)
        self._ships(stated)
        ShadowRig.unpack_atlas()
        for entry in stated.values():
            entry["silhouette"].pop("atlas")
        self._ships(stated)  # no map of its own came with it: its tile of the one that did

    def test_another_image_put_on_the_material_by_hand(self):
        _path, stated = self._deliver("Box")
        texture = ShadowRig._plane_texture_node("Box_shadow")
        was = ShadowRig._plane_texture_path("Box_shadow")
        mine = os.path.join(os.path.dirname(was), "mine.png")  # beside its horizon map, which is looked for there
        shutil.copyfile(was, mine)
        cmds.setAttr(f"{texture}.fileTextureName", mine, type="string")
        for route, path in self._written():
            with self.subTest(route=route):
                entry = self._planes(path, route)["Box_shadow"]
                self.assertEqual(entry["silhouette"]["texture"], "mine.png")
                self.assertEqual(entry["horizon"], stated["Box_shadow"]["horizon"])

    def test_a_plane_with_no_stored_entry_states_its_stamps(self):
        self._deliver("Box")
        SR.SHADOWS.clear(DataNodes)
        for route, path in self._written():
            with self.subTest(route=route):
                entry = self._planes(path, route)["Box_shadow"]
                self.assertEqual(entry["source"], "")
                self.assertIn("horizon", entry)

    def test_a_copy_of_the_plane_and_of_its_light(self):
        """Copied in a group with its light each plane has its own; beside another light no
        tree tells which, so the file says neither. Added: 2026-12-29"""
        self._deliver("Box")
        plane = cmds.ls("Box_shadow", long=True)[0]
        source = self._planes(self._exporter())["Box_shadow"]["source"]
        self.assertTrue(source)
        room = cmds.group(plane, source, name="Room")
        cmds.duplicate(room, name="Room1")

        def pointed():
            path = self._exporter()
            file, at = ptk.FbxFile.load(path), {}
            for name, id in file.user_properties(SR.OBJECT_ID, named=True):
                at.setdefault(id.decode(), []).append(name)
            planes = ptk.FbxMedia.records(path)["shadows"]["planes"]
            return [(len(at[e["name_id"]]), len(at.get(e.get("source_id"), ()))) for e in planes]

        self.assertEqual(pointed(), [(1, 1)] * 2, "each plane's light the one of its room")
        cmds.delete("Room")
        self.assertEqual(pointed(), [(1, 1)])
        cmds.duplicate(f"|Room1|{source}")
        self.assertEqual(pointed(), [(1, 0)])

    def test_two_deliveries_of_one_name(self):
        """Bug: a plane without its rig took the stored entry and the contact of its name:
        of two deliveries' planes both the last one's. Fixed: 2026-12-29"""
        paths = [self._deliver("Box")[0]]
        self._project("wider")
        cube = cmds.polyCube(name="Box", width=3, height=4)[0]
        ShadowRig.create(cube, texture_res=32, rig_type="horizon", horizon_size=16, horizon_spans=2)
        paths.append(self._exporter())
        stated = [self._numbers(self._planes(path))["Box_shadow"] for path in paths]
        self.assertNotEqual(stated[0]["height"], stated[1]["height"])
        self._project("both")
        for path in paths:
            FbxUtils.import_scene(path)
        path = self._exporter()
        file = ptk.FbxFile.load(path)
        tops = {id.decode(): at.strip("|").split("|")[0] for at, id in file.user_properties(SR.OBJECT_ID, named=True, paths=True)}
        entries = self._stated(path, SR.SHADOWS)["planes"]
        records = ptk.FbxMedia.records(path)["shadows"]["planes"]
        self.assertEqual(
            {tops[e["name_id"]]: tops.get(e.get("contact_id")) for e in records},
            {"Box_shadow_grp": "Box", "Box_shadow_grp1": "Box1"},
        )
        shipped = {tops[r["name_id"]]: self._numbers({"": e})[""] for r, e in zip(records, entries)}
        self.assertEqual(shipped["Box_shadow_grp"], stated[0])
        self.assertEqual({**shipped["Box_shadow_grp1"], "source": ""}, {**stated[1], "source": ""})

    def test_a_third_and_a_fourth_trip(self):
        """Bug: a referenced rig's map is staged under a name of its own: the delivery's
        record says that name, its stamp the first one. Opened again and exported, the
        map was left out."""
        self._project("module")
        self._rigs("Box")
        module = self._save("module/rig.ma")
        self._project("assembly")
        cmds.file(module, reference=True, namespace="REF")
        cmds.setAttr("REF:Box.scaleX", 1.5)  # its map is another one here
        path = self._exporter()
        first = self._planes(path)
        self.assertEqual(len(first), 1)
        for _trip in range(3):
            self._open(path)
            path = self._exporter()
            self.assertEqual(self._numbers(self._planes(path)), self._numbers(first))


if __name__ == "__main__":
    unittest.main()
